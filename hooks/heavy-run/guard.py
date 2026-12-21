"""Shared Codex and Claude Code PreToolUse guard. Never execute the input."""
import ast
import fcntl
import json
import os
import re
import stat
import sys
import time
import warnings
from dataclasses import dataclass, field
from enum import IntEnum
from pathlib import Path

if __name__ == "__main__":
    # Isolated Python omits the script directory.
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import sizing


class Scope(IntEnum):
    DIRECT = 0
    MICRO = 1
    SMALL = 2
    LIGHT = SMALL
    MEDIUM = 3
    LARGE = 4
    XLARGE = 5
    XXLARGE = 6
    HEAVY = XXLARGE


def tiers(plan: sizing.Plan) -> tuple[dict[Scope, str], dict[Scope, str], dict[str, Scope]]:
    """Limits and runners of existing tiers. Every ladder, legacy and dropped name stays a wrapper."""
    scopes = {name: Scope(index) for index, (name, *_) in enumerate(sizing.LADDER, 1)}
    limits = {scopes[name]: sizing.human(mib) for name, (mib, _) in plan.profiles.items()}
    runners = {scopes[name]: name for name in plan.profiles}
    wrappers = {name: scopes[plan.aliases.get(name, name)] for name in (*scopes, *sizing.LEGACY)}
    return limits, runners, wrappers


try:
    PLAN = sizing.load()
except (OSError, ValueError):
    # A damaged host file must never break every shell command.
    PLAN = sizing.derive(sizing.REFERENCE)
LIMITS, RUNNERS, WRAPPERS = tiers(PLAN)


def retry(scope: Scope) -> str:
    scope = min(s for s in RUNNERS if s >= scope)
    runner = RUNNERS[scope]
    return (
        f'This job needs a {LIMITS[scope]}, zero-swap scope. Use '
        f'"$HOME/.local/bin/{runner}" once before the outer command, replacing any '
        f'other job wrapper. For a pipeline use "$HOME/.local/bin/{runner}" '
        "bash -o pipefail -c '...'. If busy, wait. If the user bus is blocked, "
        "request approval for the wrapped command. Never retry without the limit. "
        "After OOM check for partial writes before retrying."
    )

# Keep quoted arguments together, including multiline shell programs. A here-doc
# is input to its declaring command, never a new series of shell commands.
TOKEN = re.compile(r"""
    (?P<comment>\#[^\n]*) |
    (?P<redirect>\d*(?:<<<|<<-?|>>?|<)[&]?) |
    (?P<separator>[\n;|&()]) |
    (?P<word>(?:[^\s;|&()<>'"\\]|\\.|'[^']*'|"(?:[^"\\]|\\.)*")+)
""", re.VERBOSE | re.DOTALL)
QUOTED = re.compile(r"""'[^']*'|"(?:[^"\\]|\\.)*"|\\.""", re.DOTALL)


def unquote(match: re.Match[str]) -> str:
    """Remove shell quoting in chunks, even for long pasted scripts."""
    token = match.group()
    if token[0] == "\\":
        return token[1:]
    if token[0] == '"':
        return re.sub(r'\\(["\\$`])', r'\1', token[1:-1])
    return token[1:-1]


@dataclass
class Command:
    args: list[str] = field(default_factory=list)
    stdin: str | None = None
    literal_stdin: bool = False


def commands(source: str) -> list[Command]:
    source = source.replace("\\\n", "")
    parts = [Command()]
    pending: list[tuple[Command, str, bool]] = []
    pos, redirect = 0, ""
    while match := TOKEN.search(source, pos):
        pos = match.end()
        token = match.group()
        if match.lastgroup == "separator":
            if token == "\n":
                for owner, end, strip_tabs in pending:
                    prefix = r"^\t*" if strip_tabs else "^"
                    stop = re.compile(prefix + re.escape(end) + r"$", re.MULTILINE).search(source, pos)
                    owner.stdin = source[pos:stop.start() if stop else None]
                    pos = stop.end() if stop else len(source)
                pending.clear()
            if parts[-1].args:
                parts.append(Command())
            redirect = ""
        elif match.lastgroup == "redirect":
            redirect = token.lstrip("0123456789")
        elif match.lastgroup == "word":
            word = QUOTED.sub(unquote, token)
            if redirect in ("<<", "<<-"):
                pending.append((parts[-1], word, redirect == "<<-"))
                parts[-1].literal_stdin = token in {f"'{word}'", f'"{word}"'}
            elif redirect == "<<<":
                parts[-1].stdin = word
                parts[-1].literal_stdin = False
            elif not redirect:
                parts[-1].args.append(word)
            redirect = ""
    return [part for part in parts if part.args]


def printed_spec_lookup(stmt: ast.stmt) -> bool:
    """Dotted names can import a parent package, so only accept literal top-level names."""
    match stmt:
        case ast.Expr(value=ast.Call(func=ast.Name(id="print"), keywords=[], args=[
            ast.Call(func=ast.Name(id="find_spec"), keywords=[], args=[ast.Constant(value=name)])
        ])):
            return isinstance(name, str) and name.isidentifier()
    return False


def metadata_probe(tree: ast.Module) -> bool:
    match tree.body:
        case [ast.ImportFrom(module="importlib.util", level=0, names=[
            ast.alias(name="find_spec", asname=None)
        ]), *probes] if probes and all(printed_spec_lookup(stmt) for stmt in probes):
            return True
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            names = [node.module or ""] if isinstance(node, ast.ImportFrom) else [a.name for a in node.names]
            if any(name.split(".")[0] not in sys.stdlib_module_names for name in names):
                return False
        elif isinstance(node, ast.Call):
            if ast.unparse(node.func) not in {
                "print", "len", "type", "str", "repr", "getattr", "dir",
                "os.getcwd", "os.cpu_count", "platform.python_version", "platform.platform",
                "importlib.util.find_spec", "importlib.metadata.version", "shutil.which",
                "Path", "pathlib.Path", "Path.cwd", "pathlib.Path.cwd",
            }:
                return False
        elif not isinstance(node, (
            ast.Module, ast.alias, ast.Expr, ast.Constant, ast.Name, ast.Load,
            ast.Attribute, ast.Subscript, ast.Slice, ast.List, ast.Tuple, ast.Dict,
            ast.BinOp, ast.Add, ast.Sub, ast.UnaryOp, ast.UAdd, ast.USub, ast.keyword,
        )):
            return False
    return True


MAX_INPUT = 256 * 1024
MAX_TEXT = 4 * 1024 * 1024
MAX_SAMPLE = 4096
LOCAL_FS = {"ext2", "ext3", "ext4", "xfs", "btrfs", "zfs", "f2fs", "tmpfs", "overlay"}
NUMBER = object()  # An observed value must never be used as a literal read or replace count.
METADATA = object()
JSON_VALUE = object()


def local_file_size(path: str, cwd: str) -> int | None:
    """Inspect mount types and metadata only, without following symlinks."""
    target = Path(cwd) / path
    try:
        mounts = {}
        with open("/proc/self/mountinfo", encoding="utf-8", errors="surrogateescape") as info:
            for line in info:
                fields, kind = line.split(" - ", 1)
                point = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), fields.split()[4])
                mounts[point] = kind.split()[0]
        if "/" not in mounts:
            return None
        for entry in (*reversed(target.parents), target):
            if str(entry) in mounts and mounts[str(entry)] not in LOCAL_FS:
                return None
            meta = entry.lstat()
            if stat.S_ISLNK(meta.st_mode):
                return None
            if entry == target and stat.S_ISREG(meta.st_mode):
                return meta.st_size
        return None
    except (OSError, ValueError, IndexError):
        return None


@dataclass(frozen=True)
class File:
    path: str
    mode: str


@dataclass(frozen=True)
class Text:
    limit: int
    changed: bool = False


def bounded_inline(tree: ast.Module, cwd: str | None) -> bool:
    """Recognize a small subset of Python, tracking sizes without evaluating code."""
    if len(tree.body) > 48:
        return False
    bindings: dict[str, object] = {}
    imported: set[str] = set()
    read_path = write_path = None
    reads = 0
    handles = 0
    query = json_read = False

    def require(ok: bool) -> None:
        if not ok:
            raise ValueError

    def value(node: ast.expr) -> object:
        nonlocal read_path, write_path, reads, handles, query, json_read
        if isinstance(node, ast.Constant) and type(node.value) in (int, str):
            return node.value
        if isinstance(node, ast.Name):
            return bindings[node.id]
        if isinstance(node, ast.Subscript):
            source = value(node.value)
            if source is JSON_VALUE:
                require(type(value(node.slice)) in (str, int))
                return JSON_VALUE
            if not isinstance(source, Text) or not isinstance(node.slice, ast.Slice):
                raise TypeError
            require(node.slice.step is None)
            start = value(node.slice.lower) if node.slice.lower else 0
            stop = value(node.slice.upper) if node.slice.upper else NUMBER
            require(all(type(i) is int or i is NUMBER for i in (start, stop)))
            limit = source.limit
            if type(start) is int and type(stop) is int and start >= 0 and stop >= 0:
                limit = min(limit, max(0, stop - start))
            query = True
            return Text(limit, source.changed)
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Sub)):
            left, right = value(node.left), value(node.right)
            if all(type(i) is int or i is NUMBER for i in (left, right)):
                return NUMBER
            require(isinstance(node.op, ast.Add))
            if isinstance(left, str) and isinstance(right, str):
                require(len(left) + len(right) <= 8192)
                return left + right
            if not isinstance(left, (Text, str)) or not isinstance(right, (Text, str)):
                raise TypeError
            limit = sum(len(i) if isinstance(i, str) else i.limit for i in (left, right))
            require(limit <= MAX_TEXT)
            return Text(limit, changed=True)
        if isinstance(node, ast.Compare) and len(node.ops) == 1:
            a, b = value(node.left), value(node.comparators[0])
            require((isinstance(a, str) and isinstance(b, Text) and isinstance(node.ops[0], (ast.In, ast.NotIn)))
                    or ((a is NUMBER or type(a) is int) and (b is NUMBER or type(b) is int)))
            return True
        if isinstance(node, ast.Attribute):
            if "sys" in imported and ast.unparse(node) in {"sys.version", "sys.version_info", "sys.executable"}:
                return METADATA
            require(node.attr in {"st_size", "st_mtime", "st_mode"} and value(node.value) is METADATA)
            return NUMBER
        if not isinstance(node, ast.Call):
            raise TypeError
        args = [value(a) for a in node.args]
        for kw in node.keywords:
            require(kw.arg == "encoding" and value(kw.value) in ("utf-8", "utf8", "UTF-8"))
        func = ast.unparse(node.func)
        if func in {"json.load", "json.loads"}:
            require("json" in imported and len(args) == 1 and not node.keywords and not json_read)
            source = args[0]
            if func == "json.load":
                if not isinstance(source, File) or source.mode not in {"r", "rt", "rb"}:
                    raise TypeError
                require(not reads)
                handles -= 1
                reads += 1
                read_path = source.path
            else:
                require(isinstance(source, Text) and not source.changed and read_path is not None)
            json_read = True
            return JSON_VALUE
        if func in {"os.getcwd", "platform.python_version", "Path.cwd", "pathlib.Path.cwd"}:
            require(func.split(".")[0] in imported and not args and not node.keywords)
            return METADATA
        if func == "print":
            require(all(not isinstance(arg, Text) or arg.limit <= MAX_SAMPLE for arg in args))
            return None
        if func == "len":
            require(len(args) == 1 and (isinstance(args[0], (Text, str)) or args[0] is JSON_VALUE))
            if isinstance(args[0], Text):
                query = True
            return NUMBER
        if func in {"open", "Path", "pathlib.Path"}:
            require(1 <= len(args) <= 2 and isinstance(args[0], str) and bool(args[0]))
            if func != "open":
                require(func.split(".")[0] in imported and len(args) == 1)
                return File(str(args[0]), "path")
            require(len(args) == 1 or args[1] in ("r", "rt", "rb", "w", "wt"))
            handles += 1
            return File(str(args[0]), str(args[1]) if len(args) == 2 else "r")
        if func in {"os.stat", "os.path.exists", "os.path.isfile", "os.path.isdir", "os.path.getsize"}:
            require("os" in imported and len(args) == 1 and isinstance(args[0], (str, File)))
            return METADATA if func == "os.stat" else NUMBER
        if not isinstance(node.func, ast.Attribute):
            raise TypeError
        op = node.func.attr
        if func in ("sys.stdin.read", "sys.stdin.readline", "sys.stdin.buffer.read"):
            require("sys" in imported)
            obj: object = File("", "stdin")
        else:
            obj = value(node.func.value)
        if obj is JSON_VALUE:
            require(op == "get" and 1 <= len(args) <= 2 and all(type(i) in (int, str) for i in args))
            return JSON_VALUE
        if isinstance(obj, File):
            if obj.mode not in {"path", "stdin"}:
                handles -= 1
            if obj.mode == "path" and op in ("exists", "is_file", "is_dir", "stat"):
                require(not args)
                return METADATA if op == "stat" else True
            if (obj.mode in ("r", "rb", "rt", "stdin") and op in ("read", "readline")) or (
                obj.mode == "path" and op == "read_text"
            ):
                reads += 1
                require(reads == 1 and write_path is None)
                if args:
                    size, = args
                    if type(size) is not int or op == "read_text" or not 0 <= size <= MAX_SAMPLE:
                        raise ValueError
                    return Text(size)
                require(obj.mode not in ("stdin", "rb") and op != "readline")
                read_path = obj.path
                return Text(MAX_INPUT)
            require((obj.mode, op) in {("path", "write_text"), ("w", "write"), ("wt", "write")})
            require(len(args) == 1 and isinstance(args[0], Text) and args[0].changed)
            require(write_path is None and read_path == obj.path)
            write_path = obj.path
            return None
        if not isinstance(obj, Text):
            raise TypeError
        if op == "count" and len(args) == 1 and isinstance(args[0], str):
            return NUMBER
        if op in {"index", "find", "rindex", "rfind"}:
            require(1 <= len(args) <= 3 and type(args[0]) is str)
            require(all(type(i) is int or i is NUMBER for i in args[1:]))
            return NUMBER
        require(op == "replace" and len(args) in (2, 3))
        old, new = args[:2]
        if not isinstance(old, str) or not old or not isinstance(new, str):
            raise ValueError
        count = obj.limit // len(old)
        if len(args) == 3:
            n = args[2]
            if type(n) is not int or n < 0:
                raise ValueError
            count = min(count, n)
        limit = obj.limit + max(0, len(new) - len(old)) * count
        require(limit <= MAX_TEXT)
        return Text(limit, changed=True)

    try:
        for s in tree.body:
            if isinstance(s, ast.Import):
                for alias in s.names:
                    require(alias.name in {"sys", "os", "pathlib", "platform", "json"} and alias.asname is None)
                    imported.add(alias.name)
            elif isinstance(s, ast.ImportFrom):
                require(s.module == "pathlib" and not s.level and len(s.names) == 1)
                require(s.names[0].name == "Path" and s.names[0].asname is None)
                imported.add("Path")
            elif isinstance(s, ast.Assign) and len(s.targets) == 1 and isinstance(s.targets[0], ast.Name):
                name = s.targets[0].id
                require(name not in {"open", "Path", "pathlib", "sys", "os", "platform", "print", "len", "json"})
                bindings[name] = value(s.value)
            elif isinstance(s, ast.Assert):
                value(s.test)
                if s.msg:
                    value(s.msg)
            elif isinstance(s, ast.Expr):
                value(s.value)
            else:
                return False
        if handles:
            return False
        if read_path is None:
            return True
        if not cwd or (write_path != read_path and not ((query or json_read) and write_path is None)):
            return False
        target = Path(cwd) / read_path
        if target.anchor != "/" or ".." in target.parts or len(target.parts) < 2:
            return False
        if target.parts[1] in {"proc", "sys", "dev", "run"}:
            return False
        size = local_file_size(read_path, cwd)
        return size is not None and 0 <= size <= MAX_INPUT
    except (KeyError, ValueError, RecursionError, TypeError):
        return False


HEAVY_MODULES = {
    "asyncio", "concurrent", "ctypes", "importlib", "multiprocessing",
    "pickle", "runpy", "subprocess", "urllib",
}
MEDIUM_MODULES = {"bz2", "gzip", "lzma", "sqlite3", "tarfile", "zipfile"}
MEDIUM_CALLS = {"glob", "iglob", "rglob", "walk", "scandir", "listdir", "iterdir", "readlines"}
HEAVY_CALLS = {
    "eval", "exec", "compile", "__import__", "import_module", "system", "popen", "Popen",
    "spawn", "fetchall", "load_model", "read_csv", "read_parquet", "input",
}


def call_name(node: ast.Call) -> str:
    if isinstance(node.func, ast.Name):
        return node.func.id
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    return ""


def binary_unit_divisors(tree: ast.Module) -> set[ast.expr]:
    """Recognize MiB and GiB divisors in short arithmetic summaries."""
    calls = {"print", "round", "len", "sum", "set", "min", "max", "datetime", "total_seconds"}
    divisors: set[ast.expr] = set()
    named: dict[str, ast.expr] = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.ImportFrom) and stmt.module == "datetime" and not stmt.level:
            calls.update(alias.asname or alias.name for alias in stmt.names if alias.name == "datetime")
        elif isinstance(stmt, ast.Import) and all(alias.name == "datetime" for alias in stmt.names):
            continue
        elif isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
            target = stmt.targets[0]
            if isinstance(target, ast.Name):
                named[target.id] = stmt.value
            elif not isinstance(target, ast.Tuple) or not all(isinstance(t, ast.Name) for t in target.elts):
                return set()
        elif not isinstance(stmt, ast.Expr):
            return set()
    uses: dict[str, list[ast.Name]] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.NamedExpr, ast.comprehension, ast.Lambda, ast.Subscript, ast.JoinedStr)):
            return set()
        if isinstance(node, ast.Call) and call_name(node) not in calls:
            return set()
        # Repetition and arbitrary format widths can allocate large strings.
        if (isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mult)
                and not all(isinstance(x, ast.Constant) and type(x.value) in (int, float)
                            for x in (node.left, node.right))):
            return set()
        if (isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod)
                and (not isinstance(node.left, ast.Constant) or not isinstance(node.left.value, str)
                     or re.search(r"\d{4}|\*", node.left.value))):
            return set()
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            divisors.add(node.right)
        if isinstance(node, ast.Name) and node.id in named:
            uses.setdefault(node.id, []).append(node)
    for name, refs in uses.items():
        loads = [ref for ref in refs if isinstance(ref.ctx, ast.Load)]
        if loads and len(loads) + 1 == len(refs) and all(ref in divisors for ref in loads):
            divisors.add(named[name])
    return {n for n in divisors if isinstance(n, ast.BinOp) and isinstance(n.op, ast.Pow)
            and isinstance(n.left, ast.Constant) and type(n.left.value) is int and n.left.value == 2
            and isinstance(n.right, ast.Constant) and type(n.right.value) is int and n.right.value in (20, 30)}


def bounded_math_loop(tree: ast.Module) -> bool:
    """Recognize short numeric loops without evaluating any expression."""
    if not tree.body or not isinstance(tree.body[0], ast.Import):
        return False
    imports = tree.body[0].names
    if len(imports) != 1 or imports[0].name != "math":
        return False
    module = imports[0].asname or "math"
    widths: dict[str, int] = {}
    iterations = 1

    def scalar(node: ast.expr) -> int:
        # Bound integer growth in bits. True division and math calls return floats.
        if isinstance(node, ast.Constant) and type(node.value) in (int, float):
            return node.value.bit_length() if type(node.value) is int else 64
        if isinstance(node, ast.Name):
            return widths[node.id]
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            return scalar(node.operand)
        if isinstance(node, (ast.Call, ast.Attribute)):
            attr = node.func if isinstance(node, ast.Call) else node
            if not (isinstance(attr, ast.Attribute) and isinstance(attr.value, ast.Name)
                    and attr.value.id == module):
                raise ValueError
            if isinstance(node, ast.Attribute) and attr.attr == "pi":
                return 64
            if (isinstance(node, ast.Call) and len(node.args) == 1 and not node.keywords
                    and attr.attr in {"sin", "cos", "tan", "sqrt", "degrees", "log10"}):
                scalar(node.args[0])
                return 64
        if isinstance(node, ast.BinOp):
            left, right = node.left, node.right
            a, b = scalar(left), scalar(right)
            if isinstance(node.op, (ast.Add, ast.Sub)):
                return max(a, b) + 1
            if isinstance(node.op, ast.Mult):
                return a + b
            if isinstance(node.op, ast.Div):
                return 64
            if isinstance(node.op, ast.Pow):
                if (isinstance(left, ast.Constant) and left.value == 10
                        and isinstance(right, ast.BinOp) and isinstance(right.op, ast.Div)):
                    return 64
                if isinstance(right, ast.Constant) and (
                    (right.value == 0.5 and isinstance(left, ast.Constant) and left.value == 2)
                    or (right.value == 2 and isinstance(left, ast.Call))
                ):
                    return 64
        raise ValueError

    def bind(target: ast.expr, width: int) -> None:
        # Single assignment prevents an integer from growing across iterations.
        if (not isinstance(target, ast.Name) or target.id in widths
                or target.id in {module, "print"} or width > 4096):
            raise ValueError
        widths[target.id] = width

    def loop(target: ast.expr, seq: ast.expr) -> None:
        nonlocal iterations
        if not isinstance(seq, (ast.List, ast.Tuple)) or not seq.elts:
            raise ValueError
        iterations *= len(seq.elts)
        if iterations > 64:
            raise ValueError
        if isinstance(target, ast.Tuple):
            rows = [row.elts for row in seq.elts if isinstance(row, ast.Tuple)
                    and len(row.elts) == len(target.elts)]
            if len(rows) != len(seq.elts):
                raise ValueError
            bounds = [max(map(scalar, column)) for column in zip(*rows)]
            for name, bound in zip(target.elts, bounds):
                bind(name, bound)
        else:
            bind(target, max(map(scalar, seq.elts)))

    def statements(body: list[ast.stmt]) -> None:
        for stmt in body:
            if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
                bind(stmt.targets[0], scalar(stmt.value))
            elif isinstance(stmt, ast.For) and not stmt.orelse:
                loop(stmt.target, stmt.iter)
                statements(stmt.body)
            elif (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call)
                  and isinstance(stmt.value.func, ast.Name) and stmt.value.func.id == "print"
                  and not stmt.value.keywords):
                for arg in stmt.value.args:
                    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                        continue
                    if isinstance(arg, ast.ListComp):
                        outer = widths.copy()
                        for gen in arg.generators:
                            if gen.ifs or gen.is_async:
                                raise ValueError
                            loop(gen.target, gen.iter)
                        scalar(arg.elt)
                        widths.clear()
                        widths.update(outer)
                    else:
                        scalar(arg)
            else:
                raise ValueError
    try:
        statements(tree.body[1:])
        return iterations > 1 and module != "print"
    except (KeyError, ValueError):
        return False


def literal_products(tree: ast.Module) -> bool:
    """Only a single print of small integer products and ratios. Never evaluate it."""
    if len(tree.body) != 1 or not isinstance(tree.body[0], ast.Expr):
        return False
    call = tree.body[0].value
    if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
            and call.func.id == "print" and not call.keywords):
        return False
    for arg in call.args:
        for node in ast.walk(arg):
            if isinstance(node, ast.Constant) and type(node.value) is int and 0 <= node.value < 1_000_000:
                continue
            if not isinstance(node, (ast.BinOp, ast.Mult, ast.Div)):
                return False
    return True


def literal_regex(tree: ast.Module, call: ast.Call) -> bool:
    """Recognize a fixed stdlib pattern without running or compiling it."""
    if not (isinstance(call.func, ast.Attribute) and call.func.attr == "compile"
            and isinstance(call.func.value, ast.Name) and call.func.value.id == "re"
            and not call.keywords and 1 <= len(call.args) <= 2):
        return False
    pattern = call.args[0]
    if not (isinstance(pattern, ast.Constant) and isinstance(pattern.value, str)
            and len(pattern.value) <= 512 and "{" not in pattern.value):
        return False
    if len(call.args) == 2:
        flag = call.args[1]
        if not (isinstance(flag, ast.Attribute) and flag.attr in {"I", "IGNORECASE"}
                and isinstance(flag.value, ast.Name) and flag.value.id == "re"):
            return False
    # Only a top-level assignment after plain imports and simple database
    # setup. Do not guess at the identity of a shadowed module or method.
    imported = False
    for stmt in tree.body:
        if isinstance(stmt, ast.Import) and all(a.asname is None for a in stmt.names):
            imported |= any(a.name == "re" for a in stmt.names)
            continue
        if (isinstance(stmt, ast.Assign) and len(stmt.targets) == 1
                and isinstance(stmt.targets[0], ast.Name) and stmt.targets[0].id != "re"):
            if stmt.value is call:
                return imported
        elif not isinstance(stmt, ast.Expr):
            return False
        for node in ast.walk(stmt.value):
            if isinstance(node, ast.Name) and node.id == "re":
                return False
            if isinstance(node, ast.Call) and call_name(node) not in {"home", "connect", "execute"}:
                return False
    return False


def limited_inline(tree: ast.Module, length: int) -> Scope:
    """Choose a minimum scope. Larger jobs may always request more memory."""
    scope = Scope.MICRO if length <= 4096 else Scope.LIGHT
    inputs = 0
    divisors = None
    math_loop = False
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            if isinstance(node, ast.ImportFrom) and node.module == "sys" and any(
                a.name in {"stdin", "__stdin__", "*"} for a in node.names
            ):
                return Scope.HEAVY
            modules = [node.module or ""] if isinstance(node, ast.ImportFrom) else [a.name for a in node.names]
            for name in modules:
                root = name.split(".")[0]
                if root in HEAVY_MODULES or root not in sys.stdlib_module_names:
                    return Scope.HEAVY
                if root in MEDIUM_MODULES:
                    scope = Scope.MEDIUM
        if isinstance(node, ast.Attribute) and node.attr in {"stdin", "__stdin__"}:
            return Scope.HEAVY
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.LShift):
            return Scope.HEAVY
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Pow):
            if divisors is None:
                divisors = binary_unit_divisors(tree) if length <= 4096 else set()
            if node not in divisors and not math_loop:
                math_loop = length <= 1024 and bounded_math_loop(tree)
                if not math_loop:
                    return Scope.HEAVY
        if isinstance(node, (ast.For, ast.AsyncFor, ast.While, ast.ListComp, ast.SetComp,
                             ast.DictComp, ast.GeneratorExp)):
            scope = max(scope, Scope.LIGHT)
            if any(isinstance(n, ast.Call) and call_name(n) in {"open", "read_text", "read_bytes"}
                   for n in ast.walk(node)):
                scope = Scope.MEDIUM
        if isinstance(node, ast.Call):
            op = call_name(node)
            if op == "compile" and literal_regex(tree, node):
                scope = Scope.MEDIUM
                continue
            if not op or op in HEAVY_CALLS:
                return Scope.HEAVY
            if op in MEDIUM_CALLS:
                scope = Scope.MEDIUM
            if op in {"open", "read", "readline", "read_text", "read_bytes", "load",
                      "write", "write_text", "write_bytes", "range", "bytes", "bytearray"}:
                scope = max(scope, Scope.LIGHT)
            if op in {"read", "read_bytes", "read_text", "load"}:
                inputs += 1
                if inputs > 1:
                    scope = Scope.MEDIUM
            if op in {"range", "bytes", "bytearray"} and any(
                isinstance(a, ast.Constant) and type(a.value) is int and a.value >= 1_000_000
                for a in node.args
            ):
                return Scope.HEAVY
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mult):
            scope = max(scope, Scope.LIGHT)
            if any(isinstance(a, ast.Constant) and type(a.value) is int and a.value >= 1_000_000
                   for a in (node.left, node.right)):
                return Scope.HEAVY
    return scope


def inline_scope(code: str | None, cwd: str | None = None, literal: bool = False) -> Scope:
    if code is None or len(code) > 32768:
        return Scope.HEAVY
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            warnings.simplefilter("ignore", DeprecationWarning)
            tree = ast.parse(code)
        if len(code) <= 1024 and metadata_probe(tree):
            return Scope.DIRECT
        # A quoted here-doc delimiter disables shell expansion throughout its body.
        if not literal and ("$" in code or "`" in code):
            return Scope.HEAVY
        if len(code) <= 8192 and bounded_inline(tree, cwd):
            return Scope.DIRECT
        if len(code) <= 1024 and literal_products(tree):
            return Scope.MICRO
        return limited_inline(tree, len(code))
    except (SyntaxError, ValueError, RecursionError):
        return Scope.HEAVY


def full_tests(args: list[str]) -> bool:
    selectors = {"-k", "-t", "--testNamePattern", "--version", "--help", "-h"}
    if any(arg in selectors for arg in args):
        return False
    # A suite can take a .ts config or a .py options file without targeting a test.
    files = [
        arg for i, arg in enumerate(args)
        if not arg.startswith("-") and not any(c in arg for c in "*?[")
        and (i == 0 or args[i - 1] not in {"-c", "--config", "--setupFiles", "--project"})
        and re.search(r"\.(?:py|[cm]?[jt]sx?)(?:::.*)?$", arg)
    ]
    return len(files) != 1


def python_job(args: list[str], command: Command, cwd: str | None = None) -> Scope:
    while args:
        opt, *args = args
        if opt in ("--version", "-V", "-VV", "--help", "-h"):
            return Scope.DIRECT
        if inline := re.fullmatch(r"-[BIOSquv]*c(.*)", opt, re.DOTALL):
            return inline_scope(inline[1] or (args[0] if args else None), cwd)
        if opt.startswith("-m"):
            module = opt[2:] or (args.pop(0) if args else "")
            if module in ("pytest", "unittest"):
                if (module == "unittest" and args[:1] != ["discover"]
                        and any(a.startswith(("tests.", "test_")) for a in args)):
                    return Scope.DIRECT
                return Scope.HEAVY if full_tests(args) else Scope.DIRECT
            if module == "json.tool" and args and not args[0].startswith("-"):
                return Scope.LIGHT
            return Scope.DIRECT if module in {
                "pip", "venv", "ruff", "mypy", "py_compile", "compileall",
                "platform", "site", "http.server", "pydoc",
            } else Scope.HEAVY
        if opt == "-":
            break
        if not opt.startswith("-") or opt == "--":
            return Scope.HEAVY
        if opt in ("-W", "-X") and args:
            args.pop(0)
    return inline_scope(command.stdin, cwd, command.literal_stdin)


def skip_options(args: list[str], with_value: set[str]) -> list[str]:
    while args and args[0].startswith("-"):
        flag = args[0]
        args = args[2 if flag in with_value else 1:]
        if flag == "--":
            break
    return args


def python_file(args: list[str]) -> bool:
    if not args or not re.fullmatch(r"(?:python|pypy)(?:\d+(?:\.\d+)?t?)?", os.path.basename(args[0])):
        return False
    for arg in args[1:]:
        if arg not in {"-B", "-I", "-u", "-s", "-S", "-Bu", "-IB", "-BI"}:
            return not arg.startswith("-") and arg.endswith(".py")
    return False


def command_scope(command: Command, depth: int, cwd: str | None = None) -> Scope:
    args = command.args
    while args:
        exe, *args = args
        name = os.path.basename(exe)
        if re.match(r"^[A-Za-z_]\w*=", exe) or exe in {"if", "then", "do", "elif", "else", "{", "!"}:
            continue
        if name == "command" and args and args[0] in {"-v", "-V"}:
            return Scope.DIRECT
        if name in {"command", "exec", "env", "time", "nice", "sudo", "nohup", "xargs"}:
            args = skip_options(args, {"-u", "-C", "-n", "-P", "-I", "-o", "--chdir"})
            continue
        if name == "timeout":
            args = skip_options(args, {"-s", "-k", "--signal", "--kill-after"})[1:]
            continue
        if name == "uv":
            args = skip_options(args, {"--project", "--directory"})
            if args[:1] != ["run"]:
                return Scope.DIRECT
            if args[1:2] in (["-m"], ["--module"]):
                return python_job(["-m", *args[2:]], command)
            args = skip_options(args[1:], {"--with", "--python", "--project", "--directory", "--group", "-p"})
            if args and args[0].endswith(".py"):
                return Scope.HEAVY
            continue
        if name in {"poetry", "pipenv"} and args[:1] == ["run"]:
            args = args[1:]
            continue
        if name in {"sh", "bash", "dash", "zsh"}:
            while args and args[0].startswith("-"):
                option, *args = args
                if "c" in option[1:] and not option.startswith("--") and args:
                    return required_scope(args[0], depth + 1)
                if option in {"-o", "-O", "--rcfile", "--init-file"}:
                    args = args[1:]
            return required_scope(command.stdin, depth + 1) if command.stdin else Scope.DIRECT
        if name == "auto-run":
            # The launcher rechecks argv and metadata, defaulting to 2xlarge-run.
            return Scope.DIRECT
        if name in WRAPPERS:
            available = WRAPPERS[name]
            if available == Scope.XXLARGE:
                return Scope.DIRECT
            # An explicit medium, large or xlarge choice is suitable for a
            # reviewed Python file of known size. Unknown files still default
            # to 2xlarge-run when they are not wrapped.
            if available in {Scope.MEDIUM, Scope.LARGE, Scope.XLARGE} and python_file(args):
                return Scope.DIRECT
            if depth >= 8:
                return Scope.HEAVY
            inner = Command(args, command.stdin, command.literal_stdin)
            scope = command_scope(inner, depth + 1)
            return scope if scope > available else Scope.DIRECT
        if re.fullmatch(r"(?:python|pypy)(?:\d+(?:\.\d+)?t?)?", name):
            # Wrappers can change directory before launching Python.
            if command.args[0] != exe and command.args[:3] != ["uv", "run", exe]:
                cwd = None
            return python_job(args, command, cwd)
        if name in {"pytest", "py.test", "vitest", "jest"}:
            return Scope.HEAVY if full_tests(args) else Scope.DIRECT
        if name in {"torchrun", "accelerate", "deepspeed", "llama-cli"}:
            return Scope.DIRECT if any(a in ("--help", "--version", "-h") for a in args) else Scope.HEAVY
        if name in {"pnpm", "npm", "yarn", "bun", "npx", "turbo", "cargo", "go", "nx", "playwright"}:
            values = {"--filter", "-F", "-C", "--dir", "--workspace", "--prefix"}
            if name == "npm":
                values.add("-w")
            args = skip_options(args, values)
            if args and args[0] in {"run", "run-script", "exec", "x", "dlx"}:
                args = skip_options(args[1:], set())
            if not args:
                return Scope.DIRECT
            task, *args = args
            if task in {"vitest", "jest", "test", "check:test"} or task.startswith("test:"):
                return Scope.HEAVY if full_tests(args) else Scope.DIRECT
            if task in {"turbo", "nx", "vite", "next", "tsc", "python", "pytest", "playwright"}:
                args.insert(0, task)
                continue
            return Scope.HEAVY if task == "build" or task.startswith("build:") else Scope.DIRECT
        if name in {"make", "ninja"}:
            build = not args or any(a in ("all", "build") or a.startswith("-j") for a in args)
            return Scope.HEAVY if build else Scope.DIRECT
        if name in {"vite", "next", "cmake"}:
            return Scope.HEAVY if args[:1] in (["build"], ["--build"]) else Scope.DIRECT
        if name == "tsc":
            return Scope.HEAVY if "-b" in args or "--build" in args else Scope.DIRECT
        return Scope.DIRECT
    return Scope.DIRECT


def default_scope(source: str, depth: int, cwd: str | None) -> Scope:
    if depth >= 8:
        return Scope.HEAVY
    parts = commands(source)
    if "\\\n" in source:
        cwd = None
    # A retry inside bash -c loses the outer cwd. For a mixed command, a
    # file check that passed here can require a light slot on that retry.
    check_retry = cwd is not None and len(parts) > 1
    # Only the first command has a known cwd. A literal absolute cd with &&
    # also establishes the next command's cwd, even if more commands follow.
    next_cwd = None
    if cwd and len(parts) > 1 and re.match(
        r"""^\s*cd[ \t]+(?:--[ \t]+)?(?:/[\w./@+-]*|'/[^'\n]*'|"/[^"$`\\\n]*")[ \t]*&&""", source
    ):
        next_cwd = parts[0].args[-1]
    scope = Scope.DIRECT
    for cmd in parts:
        scope = max(scope, command_scope(cmd, depth, cwd))
        if scope == Scope.HEAVY:
            break
        cwd, next_cwd = next_cwd, None
    if check_retry and scope == Scope.MICRO:
        return max(scope, required_scope(source, depth, None))
    return scope


# Never use the general tokenizer to grant an exception. It intentionally
# discards redirects, comments and separators when classifying ordinary jobs.
SIMPLE_JOB = re.compile(
    r"""[ \t]*(?P<cd>cd[ \t]+(?:--[ \t]+)?(?P<dir>/[\w./@+-]+)[ \t]*&&[ \t]*)?"""
    r"""(?:(?P<wrapper>(?:"\$HOME/\.local/bin/[\w-]+-run"|[\w./~-]+-run))[ \t]+)?"""
    r"""(?P<job>(?:pnpm|(?:[\w./@+-]+/)?(?:(?:python|pypy)(?:\d+(?:\.\d+)?t?)?|pytest)|cargo|uv)"""
    r"""(?:[ \t]+(?:[\w@./=+:-]+|'[\w@./=+:-]+'|"[\w@./=+:-]+"|'test_?\*\.py'|"test_?\*\.py"))*)[ \t]*"""
)
AUTO = '"$HOME/.local/bin/auto-run"'


def classify(source: str, depth: int, cwd: str | None, *, evidence: dict | None = None) -> tuple[Scope, str | None]:
    """A rewrite is possible only for a single literal, unwrapped job."""
    if depth == 0 and cwd and len(source) <= 4096 and (match := SIMPLE_JOB.fullmatch(source)):
        wrapper = os.path.basename((match["wrapper"] or "").strip('"'))
        job = match["job"]
        args = [arg.strip("'\"") for arg in job.split()]
        if (not wrapper or wrapper in WRAPPERS) and command_scope(Command(args), 0) == Scope.HEAVY:
            from measured_jobs import measured_runner

            runner = measured_runner(args, match["dir"] or cwd)
            if runner:
                if evidence is not None:
                    evidence["measured"] = True
                scope = WRAPPERS[runner]
                if wrapper:
                    return (Scope.DIRECT if WRAPPERS[wrapper] >= scope else scope), None
                return scope, f'{match["cd"] or ""}{AUTO} {job}'
    return default_scope(source, depth, cwd), None


def required_scope(source: str, depth: int = 0, cwd: str | None = None) -> Scope:
    return classify(source, depth, cwd)[0]


def blocked(source: str, depth: int = 0, cwd: str | None = None) -> bool:
    return required_scope(source, depth, cwd) != Scope.DIRECT


def record_block(source: str, scope: Scope, measured: bool) -> None:
    """Record numeric scope evidence only. A missed sample never changes the decision."""
    try:
        from run_profiles import runtime_dir

        directory = runtime_dir()
        directory.mkdir(mode=0o700, exist_ok=True)
        parent = directory.lstat()
        if not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.getuid() or parent.st_mode & 0o077:
            return
        parts = commands(source)
        outer = -1
        if len(parts) == 1:
            outer = int(WRAPPERS.get(os.path.basename(parts[0].args[0]), Scope.DIRECT))
        row = {"time": int(time.time()), "policy": 7, "required": int(scope), "outer": outer, "measured": measured}
        if (outer in (Scope.MEDIUM, Scope.LARGE, Scope.XLARGE) and scope == Scope.XXLARGE
                and len(parts[0].args) > 1):
            row["via_shell"] = os.path.basename(parts[0].args[1]) in {"sh", "bash", "dash", "zsh"}
        data = (json.dumps(row) + "\n").encode()
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(directory / "guard-blocks.jsonl", flags, 0o600), "ab", buffering=0) as stream:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            meta = os.fstat(stream.fileno())
            if (not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.getuid()
                    or meta.st_nlink != 1 or meta.st_mode & 0o077):
                return
            if meta.st_size + len(data) > 1024**2:
                stream.truncate(0)
            stream.write(data)
    except (OSError, ValueError):
        pass


def decision(event: dict, *, record: bool = False) -> dict | None:
    if event.get("tool_name") != "Bash" or event.get("hook_event_name") != "PreToolUse":
        return None
    tool = event.get("tool_input", {})
    source = tool.get("command")
    cwd = tool.get("workdir", tool.get("cwd", event.get("cwd")))
    if not isinstance(cwd, str) or not os.path.isabs(cwd):
        cwd = None
    if not isinstance(source, str):
        return None
    evidence = {"measured": False}
    scope, rewritten = classify(source, 0, cwd, evidence=evidence)
    if rewritten:
        # Codex requires "allow" for a rewrite. Claude interprets "allow" as
        # approval, so never send it to Claude or an unidentified client.
        updated = {"hookEventName": "PreToolUse", "updatedInput": {**tool, "command": rewritten}}
        transcript = event.get("transcript_path")
        if (event.get("turn_id") and isinstance(transcript, str)
                and os.path.basename(transcript).startswith("rollout-")
                and str(event.get("tool_use_id", "")).startswith("call_")):
            return {"hookSpecificOutput": {**updated, "permissionDecision": "allow"}}
        if (str(event.get("tool_use_id", "")).startswith("toolu_")
                and event.get("permission_mode") in ("default", "acceptEdits", "dontAsk", "bypassPermissions")):
            return {"hookSpecificOutput": updated}
        # Auto mode can discard a rewrite. Require a wrapped retry there.
    if scope != Scope.DIRECT:
        if record:
            record_block(source, scope, evidence["measured"])
        message = retry(scope)
        if (scope == Scope.XXLARGE and not evidence["measured"] and len(source) <= 4096
                and (match := SIMPLE_JOB.fullmatch(source))
                and python_file([arg.strip("'\"") for arg in match["job"].split()])):
            message += " For a standalone Python file, review the code, inputs and peak working set first."
            sizes = [LIMITS[s].removesuffix(" GiB") for s in (Scope.MEDIUM, Scope.LARGE, Scope.XLARGE) if s in LIMITS]
            if sizes:
                choice = " or ".join(filter(None, (", ".join(sizes[:-1]), sizes[-1])))
                message += (f" If bounded under the workspace rules, choose {choice} GiB without asking for a "
                            "memory exception.")
            message += f" Keep {LIMITS[Scope.XXLARGE]} for unknown or large work. Never downsize to skip a wait."
        return {"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": message,
        }}
    return None


if __name__ == "__main__":
    event = json.load(sys.stdin)
    result = decision(event, record=bool(event.get("session_id") and event.get("tool_use_id")))
    if result is not None:
        print(json.dumps(result))
