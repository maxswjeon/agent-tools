"""Memory tier routing. Commands are hook data only."""
import re
import shlex
import tempfile
import unittest
from pathlib import Path

import guard


def inline(source: str) -> str:
    return "python -c " + shlex.quote(source)


class RoutingTest(unittest.TestCase):
    def test_literal_regex_preserves_sqlite_tier(self) -> None:
        prefix = ("import sqlite3, pathlib, re, json\n"
                  "path = pathlib.Path.home() / 'example.db'\n"
                  "db = sqlite3.connect(path)\ndb.execute('pragma query_only=on')\n")
        for flag in ("", ", re.I", ", re.IGNORECASE"):
            body = (prefix + f"rx = re.compile('apple|pear'{flag})\n"
                    "for row in db.execute('select fruit from basket'):\n"
                    "    if rx.search(row[0]): print(row[0])")
            cmd = "python3 - <<'PY'\n" + body + "\nPY"
            self.assertEqual(self.route(cmd), "medium-run")
            self.assertEqual(self.route("small-run " + cmd), "medium-run")
            self.assertEqual(self.route("medium-run " + cmd), "direct")
            self.assertEqual(self.route("medium-run " + cmd + "\npython train.py"), "2xlarge-run")

    def test_regex_cannot_exempt_dynamic_or_unbounded_work(self) -> None:
        safe = "rx = re.compile('apple|pear', re.I)"
        for source in (
            "rx = compile('1', 'a', 'eval')", "rx = other.compile('x')", "rx = re.compile(pattern)",
            "rx = re.compile('x' * n)", "rx = re.compile('x', flags)", "rx = re.compile('a{10000000}')",
            "rx = re.compile('" + 'x' * 513 + "')", "rx = re.compile('x', re.I, extra)",
            "rx = re.compile('x', flags=re.I)", "re = other; " + safe, "import json as re; " + safe,
            "re.compile = something; " + safe, "setattr(re, 'compile', fn); " + safe,
            "globals().update(bindings); " + safe, "for re in modules: " + safe,
            "def f(re): " + safe, "rx = [re.compile(p) for p in patterns]",
            "from re import compile; compile('x')", "import re as alias; alias.compile('x')",
            safe + "; import torch", safe + "; exec(body)", safe + "; x = cur.fetchall()",
            safe + "; import sys; print(sys.stdin.read())", safe + "; print(2**100000000)",
            safe + "; other.compile('x')", safe + "; import subprocess",
        ):
            with self.subTest(source=source):
                self.assertEqual(self.route("medium-run " + inline("import re, sqlite3\n" + source)), "2xlarge-run")
        self.assertEqual(self.route("medium-run " + inline(safe)), "2xlarge-run")

    def test_top_level_module_probes_match_qualified_lookup(self) -> None:
        prefix = "from importlib.util import find_spec; "
        probe = inline(prefix + "print(find_spec('json')); print(find_spec('missing_module'))")
        self.assertEqual(self.route(probe), "direct")
        self.assertEqual(self.route("medium-run bash -c " + shlex.quote(probe + " && echo done")), "direct")
        self.assertEqual(self.route(probe + " && python train.py"), "2xlarge-run")
        for source in (
            prefix + "print(find_spec('pkg.child'))", prefix + "print(find_spec(name))",
            prefix + "print(find_spec(input()))", prefix + "print(find_spec('json')); import torch",
            prefix + "print(find_spec('json')); print(open('data').read())",
            prefix + "find_spec = other; print(find_spec('json'))",
            "from importlib.util import find_spec as probe; print(probe('json'))",
            "from other import find_spec; print(find_spec('json'))",
        ):
            with self.subTest(source=source):
                self.assertEqual(self.route(inline(source)), "2xlarge-run")

    def test_literal_products_only_need_micro(self) -> None:
        for source in ("print(7 * 8 / 4, 2 * 3 / 5, 3 * 9 / 2)", "print(9 * 12)"):
            command = inline(source)
            self.assertEqual(self.route(command), "micro-run")
            self.assertEqual(self.route("echo ready && micro-run " + command), "direct")
            self.assertEqual(self.route("micro-run " + command + " && python train.py"), "2xlarge-run")

    def test_literal_products_do_not_exempt_other_work(self) -> None:
        for source in ("print('x' * 500)", "print([0] * 500)", "print(x * 3)", "print(3 * 4, f())",
                       "print(3 * 4, end='')", "print(3 * 4); print(0)", "print(3 * 4)" + " " * 1024,
                       "for i in range(5): print(3 * 4)", "print(3 * 4, open('file').read())"):
            with self.subTest(source=source):
                self.assertEqual(self.route("micro-run " + inline(source)), "small-run")
        for source in ("print(3 * 1000000)", "print(3 * 4, 2**9999999)", "print(3 * 4, input())",
                       "print(3 * 4, 'x' * 99999999)", "print(3 * 4); import numpy"):
            with self.subTest(source=source):
                self.assertEqual(self.route("micro-run " + inline(source)), "2xlarge-run")

    def test_small_scalar_math_loops_still_need_a_wrapper(self) -> None:
        for source in (
            ("import math\nfor a,b in [(-1.5,-4.0),(-3.0,-2.5)]:\n"
             "    y = 10**(a/10) + 10**(b/10)\n    print('level', math.log10(y))"),
            ("import math as m\nfor f in [1/3, 0.25, 0.1]:\n"
             "    x = m.pi / (1 + f)\n    y = 3 / m.tan(x)\n"
             "    print([z for r in (y, y / 2**0.5) for z in (r, r*m.tan(x)**2)], m.cos(x)**2)"),
        ):
            with self.subTest(source=source):
                command = inline(source)
                self.assertEqual(self.route(command), "small-run")
                self.assertEqual(self.route("micro-run " + command), "small-run")
                self.assertEqual(self.route("small-run " + command), "direct")
                self.assertEqual(self.route("small-run " + command + " && python train.py"), "2xlarge-run")

    def test_scalar_powers_do_not_exempt_dynamic_or_large_work(self) -> None:
        for expr in (
            "10**100000000", "10**x", "10**(input()/10)", "2**(x/10)",
            "value**2", "make_value()**2", "math.cos(x)**x", "math.cos(x)**100000000",
            "other.cos(x)**2", "math.factorial(12345)**2", "10**(x/10), 'x' * 999999",
            "math.tan(x)**2, [x]*999999", "2**0.5, x << 40", "2**0.5, open('data').read()",
            "2**0.5, 1000000 * x", "2**0.5, math.cos(x, bad=1)",
            "2**0.5, [a for a in range(1000000)]", "2**0.5, __import__('os')",
        ):
            with self.subTest(expr=expr):
                self.assertEqual(self.route("small-run " + inline(
                    f"import math\nfor x in [1,2]: print({expr})")), "2xlarge-run")
        for source in (
            "for x in values: print(10**(x/10))",
            "for x in [1,2]:\n    x=x*x\n    print(10**(x/10))",
            "for x in [1,2]: print([v for v in [2**0.5]*999999])",
            "for x in [1,2]: print([2**0.5 for y in [1,2,3,4,5,6,7,8,9] for z in [1,2,3,4]])",
            "for x in [1,2]: print(2**0.5, (lambda: 0)())",
            "math=other\nfor x in [1,2]: print(math.cos(x)**2)",
            "class X:\n    def __pow__(self,n): return n\nfor x in [X()]: print(x**2)",
            "for x in [1,2]: print(2**0.5, '%1000000000d' % x)",
            "for x in [1,2]: print(2**0.5, x)\nimport numpy",
        ):
            with self.subTest(source=source):
                self.assertEqual(self.route("small-run " + inline("import math\n" + source)), "2xlarge-run")

    def test_binary_unit_divisors_keep_the_arithmetic_tier(self) -> None:
        simple = inline("from datetime import datetime; print(3145728 / 2**20, 2048 / 2**30)")
        summary = ("python - <<'PY'\nunit = 2**30\nxs = [1, 2, 3]\nx, y = 2, 3\n"
                   "print('%.2f' % (sum(xs) / unit), 2 * 3 / unit, 1 / 2**20)\nPY")
        for command, expected in [(simple, "micro-run"), (summary, "small-run")]:
            with self.subTest(command=command):
                self.assertEqual(self.route(command), expected)
                self.assertEqual(self.route(expected + " " + command), "direct")
                self.assertEqual(self.route("echo ready && " + command), expected)
                self.assertEqual(self.route("python train.py && " + command), "2xlarge-run")

    def test_unit_division_does_not_exempt_allocations_or_dynamic_input(self) -> None:
        for source in (
            "print('x' * 2**30)", "print(2**30 / 4)", "print(1 / 2**30000000)",
            "print(1 / 2**exponent)", "print(1 / (1 << 30))", "print(1 / 2**20, 'x' * 10**11)",
            "scale = 2**30; print(1 / scale); print('x' * scale)",
            "scale = 2**30; print(1 / scale); print(globals()['scale'])",
            "scale = 2**30; print(1 / scale); scale = 1", "scale = 2**30; print(scale)",
            "print(1 / (scale := 2**30))", "print(1 / 2**10)", "print(1 / 2**30, 'x' * (99999 * 99999))",
            "print('%1000000000d' % 1, 1 / 2**30)", "print(1 / 2**20, [1] * 999999)",
            "import sys; print(len(sys.stdin.read()) / 2**20)", "print(eval('1') / 2**20)",
            "import numpy as np; print(np.zeros(1).size / 2**20)",
            "print(len(open('unknown').read()) / 2**30)", "print(bytearray(10**9), 1 / 2**30)",
        ):
            with self.subTest(source=source):
                self.assertEqual(self.route(inline(source)), "2xlarge-run")

    def route(self, command: str, cwd: str | None = None) -> str:
        event = {"hook_event_name": "PreToolUse", "tool_name": "Bash",
                 "tool_input": {"command": command}, "cwd": cwd}
        response = guard.decision(event)
        if response is None:
            return "direct"
        output = response["hookSpecificOutput"]
        self.assertEqual(output["permissionDecision"], "deny")
        self.assertNotIn("updatedInput", output)
        reason = output["permissionDecisionReason"]
        self.assertNotIn("PRIVATE_TEXT", reason)
        limits = {
            "micro-run": "256 MiB",
            "small-run": "1 GiB",
            "medium-run": "4 GiB",
            "large-run": "8 GiB",
            "xlarge-run": "16 GiB",
            "2xlarge-run": "24 GiB",
        }
        match = re.search(r'\.local/bin/([^"/]+)', reason)
        if match is None:
            self.fail(f"missing wrapper path in {reason!r}")
        runner = match.group(1)
        self.assertIn(runner, limits)
        self.assertIn(f'"$HOME/.local/bin/{runner}"', reason)
        self.assertIn(limits[runner], reason)
        return runner

    def test_light(self) -> None:
        for command in [
            inline('import json; d=json.load(open("data.json")); print([k for k in d])'),
            inline('from pathlib import Path; p=Path("a"); p.write_text(p.read_text().upper())'),
            "python - <<'PY'\nfor x in range(10): print(x)\nPY",
            "python -m json.tool file.json",
        ]:
            with self.subTest(command=command):
                self.assertEqual(self.route(command), "small-run")
                self.assertEqual(self.route('"$HOME/.local/bin/light-run" ' + command), "direct")
                self.assertEqual(self.route("heavy-run " + command), "direct")

    def test_heavy(self) -> None:
        for command in [
            inline("import numpy as np; print(np.zeros(2))"), inline("from torch import nn"),
            inline("import pandas as pd; print(pd.read_csv('x'))"),
            inline('import sys,json; print(json.load(sys.stdin))'),
            inline("import sys; print(sys.stdin.read())"),
            inline("print('x' * 10**11)"), inline("print(list(range(100000000)))"),
            inline("import subprocess; subprocess.run(['build'])"),
            inline('exec(open("x").read())'),
            inline('from sys import stdin; print(stdin.read())'),
            inline('import sqlite3, torch; print(torch.__version__)'),
            "python batch.py", "python -m trainer", "python -", "pnpm build", "pytest",
        ]:
            with self.subTest(command=command):
                self.assertEqual(self.route(command), "2xlarge-run")
                self.assertEqual(self.route("light-run " + command), "2xlarge-run")
                self.assertEqual(self.route("heavy-run " + command), "direct")

    def test_parallel_tiers(self) -> None:
        groups = {
            "micro-run": [
                inline('import re; print(re.sub("x", "y", "PRIVATE_TEXT"))'),
                "uv run python -c 'import json; print(json.dumps([1,2]))'",
            ],
            "small-run": [inline('print(open("a").read().upper())')],
            "medium-run": [
                inline('import sqlite3; db=sqlite3.connect(":memory:")'),
                inline('from pathlib import Path; print(list(Path(".").rglob("*")))'),
                inline('for path in paths: print(open(path).read())'),
                inline('print(open("a").read(),open("b").read())'),
            ],
            "large-run": [],
            "xlarge-run": [],
            "2xlarge-run": ["python -m trainer", "pytest", "pnpm build"],
        }
        for index, (name, commands) in enumerate(groups.items()):
            for command in commands:
                with self.subTest(command=command):
                    self.assertEqual(self.route(command), name)
                    for i, runner in enumerate(groups):
                        expected = name if i < index else "direct"
                        self.assertEqual(self.route(runner + " " + command), expected)
                        pipeline = " bash -o pipefail -c " + shlex.quote(command + " | cat")
                        self.assertEqual(self.route(runner + pipeline), expected)

    def test_explicit_bounded_script(self) -> None:
        self.assertEqual(self.route("python3 -I scan.py"), "2xlarge-run")
        self.assertEqual(self.route("light-run python3 -I scan.py"), "2xlarge-run")
        self.assertEqual(self.route("medium-run python3 -I scan.py"), "direct")
        self.assertEqual(self.route("large-run python3 -I scan.py"), "direct")
        self.assertEqual(self.route("xlarge-run python3 -I scan.py"), "direct")
        self.assertEqual(self.route("medium-run python3 -I scan.py && python train.py"), "2xlarge-run")
        self.assertEqual(self.route("large-run python -c 'import torch'"), "2xlarge-run")

    def test_reviewed_script_isolation_and_bytecode_flags(self) -> None:
        for flags in ("-I -B", "-B -I", "-IB", "-BI"):
            script = f"/usr/bin/python3 {flags} scan.py"
            with self.subTest(flags=flags):
                for runner in ("medium-run", "large-run", "xlarge-run"):
                    self.assertEqual(self.route(f"{runner} {script}"), "direct")
                for prefix in ("", "micro-run ", "small-run "):
                    self.assertEqual(self.route(prefix + script), "2xlarge-run")
                self.assertEqual(self.route("medium-run bash -c " + shlex.quote(script)), "2xlarge-run")
                self.assertEqual(self.route(f"medium-run {script} && python train.py"), "2xlarge-run")
        for args in ("-IBc 'import torch' scan.py", "-IB -m trainer scan.py", "-BI -", "-IB scan.txt"):
            self.assertEqual(self.route(f"medium-run python3 {args}"), "2xlarge-run")

    def test_legacy_aliases_and_canonical_names(self) -> None:
        self.assertEqual(
            guard.WRAPPERS,
            {
                "micro-run": guard.Scope.MICRO,
                "small-run": guard.Scope.SMALL,
                "light-run": guard.Scope.SMALL,
                "medium-run": guard.Scope.MEDIUM,
                "large-run": guard.Scope.LARGE,
                "xlarge-run": guard.Scope.XLARGE,
                "2xlarge-run": guard.Scope.XXLARGE,
                "heavy-run": guard.Scope.XXLARGE,
            },
        )
        light = inline('print(open("a").read().upper())')
        heavy = "pnpm build"
        self.assertEqual(self.route("light-run " + light), "direct")
        self.assertEqual(self.route("small-run " + light), "direct")
        self.assertEqual(self.route("heavy-run " + heavy), "direct")
        self.assertEqual(self.route("2xlarge-run " + heavy), "direct")
        self.assertEqual(self.route("large-run " + heavy), "2xlarge-run")
        self.assertEqual(self.route("xlarge-run " + heavy), "2xlarge-run")

    def test_pipeline_and_nested_shell(self) -> None:
        light = inline('import json; print(json.load(open("input.json")).keys())')
        for command in [light + " | cat", "echo ok && " + light]:
            nested = "bash -o pipefail -c " + shlex.quote(command)
            self.assertEqual(self.route(nested), "small-run")
            self.assertEqual(self.route("light-run " + nested), "direct")
        for command in [light + " && python train.py", "pnpm build | " + light]:
            self.assertEqual(self.route(command), "2xlarge-run")
            self.assertEqual(self.route("light-run bash -c " + shlex.quote(command)), "2xlarge-run")
        self.assertEqual(self.route("light-run " + light + " && " + light), "small-run")
        self.assertEqual(self.route("light-run " + light + " | python train.py"), "2xlarge-run")
        self.assertEqual(self.route("echo light-run && " + light), "small-run")

    def test_local_queries_and_edits(self) -> None:
        with tempfile.TemporaryDirectory() as cwd:
            path = Path(cwd) / "file"
            path.write_text('{"a":[1]}')
            query = inline('import json; print(json.load(open("file"))["a"])')
            micro = inline("import json; print(json.dumps([1]))")
            mixed = f"cd {shlex.quote(cwd)} && {query} && {micro}"
            self.assertEqual(self.route(mixed, cwd), "small-run")
            self.assertEqual(self.route("light-run bash -o pipefail -c " + shlex.quote(mixed), cwd), "direct")
            self.assertEqual(self.route(micro + " | cat", cwd), "micro-run")
            for source in [
                'import json; d=json.load(open("file")); print(d["a"][0])',
                'import json; from pathlib import Path; d=json.loads(Path("file").read_text()); print(len(d))',
                'import json; print(json.load(open("file")).get("a", ""))',
                's=open("file").read(); print(len(s), s[:100])',
                'p="file"; s=open(p).read(); i=s.index("a"); open(p,"w").write(s[:i]+"b"+s[i+1:])',
            ]:
                with self.subTest(source=source):
                    self.assertEqual(self.route(inline(source), cwd), "direct")
                    self.assertNotEqual(self.route(inline(source)), "direct")
                    path.write_bytes(b"x" * (256*1024+1))
                    self.assertNotEqual(self.route(inline(source), cwd), "direct")
                    path.write_text('{"a":[1]}')
            for source in [
                'import json; print(json.load(open("file"),object_hook=exec))',
                'import json; print(json.load(open("file"))["a"]*99999999)',
                's=open("file").read(); open("other","w").write(s[:1]+"x"+s[1:])',
                's=open("file").read(); print(s[:4097])',
            ]:
                self.assertNotEqual(self.route(inline(source), cwd), "direct")
