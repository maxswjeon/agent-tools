"""Read cgroup v2 usage for the one shared user pool. All sizes are bytes."""
from __future__ import annotations

import math
import os
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

MIB = 1024 ** 2
GIB = 1024 * MIB
HIGH = 34 * GIB
MAX = 38 * GIB
START_SECONDS = 2
HEAVY = 24 * GIB
HEAVY_START = 16 * GIB
MODERATE_START = 20 * GIB
CALM_PSI = 1.0
MODERATE_PSI = 3.0
POLICY = "cache-aware-v2"
RESERVE = 4 * GIB
CGROUP = Path("/sys/fs/cgroup")
CONFIG = Path(__file__).with_name("pool-name")
UNIT = """[Unit]
Description=Shared memory limit for bounded shell jobs

[Slice]
MemoryAccounting=yes
MemoryHigh=34G
MemoryMax=38G
MemorySwapMax=0
"""


def pool_name(parent: str) -> str:
    if not re.fullmatch(r"app(?:-[A-Za-z0-9_]+)*\.slice", parent):
        raise ValueError("expected app.slice or a child of app.slice")
    return parent.removesuffix(".slice") + "-heavy_run.slice"


def pool_path(name: str) -> Path:
    if name != pool_name(name.removesuffix("-heavy_run.slice") + ".slice"):
        raise ValueError("invalid shared slice name")
    path = CGROUP / "user.slice" / f"user-{os.getuid()}.slice" / f"user@{os.getuid()}.service"
    parts = name.removesuffix(".slice").split("-")
    for i in range(1, len(parts) + 1):
        path /= "-".join(parts[:i]) + ".slice"
    return path


def control(*args: str) -> None:
    subprocess.run(["systemctl", "--user", *args], check=True, timeout=4,
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)


def number(file: Path) -> int:
    value = int(file.read_text().strip())
    if value < 0:
        raise ValueError(f"invalid {file.name}")
    return value


def verify(path: Path) -> None:
    for key, wanted in (("memory.high", HIGH), ("memory.max", MAX), ("memory.swap.max", 0),
                        ("memory.oom.group", 0)):
        if number(path / key) != wanted:
            raise ValueError(f"unexpected {path.name}/{key}")


def compatible(path: Path, caller: str) -> bool:
    """Never leave a different constrained slice to obtain the shared budget."""
    if not caller.startswith("/") or ".." in Path(caller).parts:
        return False
    current = CGROUP / caller.lstrip("/")
    if current.is_relative_to(path):
        return False
    for parent in current.parents:
        if parent == CGROUP or parent in path.parents:
            return True
        if parent.name.endswith(".slice"):
            for key in ("memory.max", "memory.high", "memory.swap.max"):
                if (parent / key).read_text().strip() != "max":
                    return False
    return False


def open_pool() -> Path | None:
    if not CONFIG.exists():
        return None
    path = pool_path(CONFIG.read_text().strip())
    caller = Path("/proc/self/cgroup").read_text().strip().removeprefix("0::")
    if not compatible(path, caller):
        return None
    if not path.is_dir():
        control("start", path.name)
    verify(path)
    return path


def pressure(file: Path) -> float:
    value = float(next((line.split()[1].removeprefix("avg10=")
                        for line in file.read_text().splitlines() if line.startswith("some ")), "nan"))
    if not math.isfinite(value) or not 0 <= value <= 100:
        raise ValueError("invalid memory pressure")
    return value


def bridge_path(pool: Path) -> Path:
    return pool / (pool.stem + "-drain.slice")


def bridge_limit(path: Path, limit: int) -> bool:
    """Reserve the full legacy budget outside a temporary child of the pool.

    Only increase limits on a populated child. Never reclaim from an existing
    job to make room. The ordinary pool keeps its fixed 34/38 GiB boundaries.
    """
    if not 0 < limit <= MAX:
        return False
    if not path.exists():
        control("start", path.name)
    previous = (path / "memory.max").read_text().strip()
    if previous != str(limit):
        if (previous == "max" or int(previous) > limit) and "populated 1" in (path / "cgroup.events").read_text():
            return False
        control("set-property", "--runtime", path.name, f"MemoryMax={limit}")
    return number(path / "memory.max") == limit


def legacy_limit(name: str, data: dict[str, str], nominal: int, current: int) -> int:
    """Credit a lower live cap only while the manager and kernel agree."""
    path = Path(data.get("ControlGroup", ""))
    if (data.get("ActiveState") != "active" or not path.is_absolute()
            or ".." in path.parts or path.name != name):
        return nominal
    scope = CGROUP / path.relative_to("/")
    try:
        limit = number(scope / "memory.max")
        configured = int(data["MemoryMax"])
        if (limit == configured and 0 < limit and current <= limit
                and number(scope / "memory.swap.max") == 0):
            return limit
        return max(nominal, limit, configured)
    except (OSError, KeyError, ValueError):
        return nominal


def legacy_memory(units: dict[str, int]) -> tuple[int, int]:
    """Read hard reservations and pressure separately, without caching scope names."""
    if not units:
        return 0, 0
    result = subprocess.run(
        ["systemctl", "--user", "show",
         "--property=Id,ActiveState,ControlGroup,MemoryCurrent,MemoryMax", *units],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=4, check=False,
    )
    if result.returncode:
        return sum(units.values()), sum(units.values())
    limits = units.copy()
    usage = units.copy()
    for block in result.stdout.split("\n\n"):
        data = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
        name, current = data.get("Id", ""), data.get("MemoryCurrent", "")
        if name in units and current.isdecimal() and int(current) < 2**64 - 1:
            usage[name] = int(current)
            limits[name] = legacy_limit(name, data, units[name], usage[name])
    return sum(limits.values()), sum(usage.values())


def host_room() -> int:
    available = next(line for line in Path("/proc/meminfo").read_text().splitlines()
                     if line.startswith("MemAvailable:"))
    return max(0, int(available.split()[1]) * 1024 - RESERVE)


def cache_credit(path: Path, current: int, psi: float, *, idle: bool = False) -> int:
    """Estimate a portion of clean, inactive disk cache. No slab or shmem."""
    if psi >= MODERATE_PSI:
        return 0
    try:
        stat = dict(line.split() for line in (path / "memory.stat").read_text().splitlines())
        inactive, file, shared, dirty, writeback = (
            int(stat[key]) for key in ("inactive_file", "file", "shmem", "file_dirty", "file_writeback"))
        protected = max(number(path / "memory.min"), number(path / "memory.low"))
    except (OSError, ValueError, KeyError):
        return 0
    if min(inactive, file, shared, dirty, writeback) < 0:
        return 0
    # shmem is on the anon LRU. Bound the file LRU by non-shared file
    # bytes, then leave at least the group's protection out of the estimate.
    clean = max(0, min(inactive, file - shared, current) - dirty - writeback)
    credit = clean // 2 if psi < CALM_PSI else min(4 * GIB, clean // 4)
    if idle and psi < CALM_PSI:
        # Completed scans can leave many GiB of clean cache, with no live
        # working set in the pool. Keep half or 4 GiB, whichever is smaller.
        credit = max(credit, clean - RESERVE)
    return min(credit, max(0, clean - protected))


def unpopulated(pool: Path) -> bool:
    try:
        events = (pool / "cgroup.events").read_text().splitlines()
    except (OSError, ValueError):
        return False
    return [line for line in events if line.startswith("populated")] == ["populated 0"]


@dataclass(frozen=True)
class Headroom:
    host: int
    psi: float
    high: int | None = None
    hard: int | None = None
    credit: int = 0
    peak_safe: bool = True
    hard_credit: int = 0

    @property
    def room(self) -> int:
        soft = self.host if self.high is None else self.high + self.credit
        hard = self.host if self.hard is None else self.hard + self.hard_credit
        return max(0, min(self.host, soft, hard))


def headroom(pool: Path) -> Headroom:
    host = host_room()
    psi = max(pressure(Path("/proc/pressure/memory")), pressure(pool / "memory.pressure"))
    ancestors = []
    for parent in pool.parents:
        if parent == CGROUP:
            break
        high = (parent / "memory.high").read_text().strip()
        hard = (parent / "memory.max").read_text().strip()
        if high != "max" or hard != "max":
            psi = max(psi, pressure(parent / "memory.pressure"))
            ancestors.append((parent, high, hard, number(parent / "memory.current")))
    soft_rooms, adjusted, hard_rooms, adjusted_hard = [], [], [], []
    peak_safe = True
    for parent, high, hard, current in ancestors:
        # At or above memory.high the kernel is already throttling this group.
        credit = 0
        if (high == "max" and psi < CALM_PSI) or (high != "max" and current < int(high)):
            credit = cache_credit(parent, current, psi)
        if high != "max":
            margin = int(high) - current
            soft_rooms.append(margin)
            adjusted.append(margin + credit)
        if hard != "max":
            free = int(hard) - current
            hard_rooms.append(free)
            # Only rely on reclaim at a hard boundary with low pressure and
            # a real margin for bursts. Use the same cache once per boundary.
            adjusted_hard.append(free + (credit if psi < CALM_PSI and free >= RESERVE else 0))
            if free < HEAVY and credit < HEAVY - free:
                peak_safe = False
    # A parent includes its descendants' cache. Never sum their credits.
    gain = min(adjusted) - min(soft_rooms) if adjusted else 0
    hard_gain = min(adjusted_hard) - min(hard_rooms) if adjusted_hard else 0
    return Headroom(host, psi, min(soft_rooms, default=None), min(hard_rooms, default=None),
                    gain, peak_safe, hard_gain)


@dataclass(frozen=True)
class Usage:
    current: int
    pending: int
    outside: int
    nominal: int
    room: int
    psi: float
    outside_current: int | None = None
    bridge: bool = False
    limits: Headroom | None = None
    unseen: int = 0
    pool_credit: int = 0

    def start_charge(self, request: int) -> int:
        if (request == HEAVY and not self.outside and not self.pending and self.psi < MODERATE_PSI
                and self.limits and self.limits.peak_safe and self.limits.host >= request):
            return HEAVY_START if self.psi < CALM_PSI else MODERATE_START
        return request

    def reason(self, request: int) -> str:
        if self.psi >= 5:
            return "memory pressure"
        start = self.start_charge(request)
        if self.pending + start > self.room:
            return "host or ancestor headroom"
        # Old, unmovable jobs retain their full limits. Only a separate,
        # verified child limit can safely lend unused capacity within the rest.
        working = self.current - self.pool_credit
        total = working + self.pending + request
        reserved = total + self.outside if self.bridge else self.nominal + request
        if self.outside and reserved > MAX:
            return "legacy reservations"
        other = self.outside if self.outside_current is None else self.outside_current
        if total + other > MAX and start < request:
            return "공용 한도 38 GiB 초과"
        if working + self.pending + start + other > HIGH:
            return "34 GiB admission threshold"
        return ""


def sample(pool: Path, busy: set[str], caps: dict[str, int], directory: Path,
           active: set[str]) -> Usage:
    legacy: dict[str, int] = {}
    unseen = 0
    pending = 0
    child = bridge_path(pool)
    bridge = True
    now = time.monotonic()
    for unit in busy:
        cap = caps[unit] * MIB
        scope = child / unit
        if not scope.exists():
            scope = pool / unit
        try:
            current = number(scope / "memory.current")
        except FileNotFoundError:
            # Also protects an inherited lock during the systemd launch gap.
            if unit in active:
                legacy[unit] = cap
            else:
                unseen += cap
                bridge = False
            continue
        if scope.parent != child:
            bridge = False
        with (directory / f"{unit}.lock").open("rb") as stream:
            stamp = stream.read(64)
        if not stamp or now - float(stamp) < START_SECONDS:
            pending += max(0, cap - current)
    current = number(pool / "memory.current")
    limits = headroom(pool)
    # Lock-only requests have no reliable MemoryCurrent yet. They can consume
    # headroom at both the host and the ancestor before our request starts.
    reserved, observed = legacy_memory(legacy)
    nominal = sum(caps[u] for u in busy if u not in legacy) * MIB + reserved
    pool_credit = 0
    if limits.psi < CALM_PSI and current < HIGH and not (pending or legacy or unseen):
        pool_credit = cache_credit(pool, current, limits.psi, idle=not busy and unpopulated(pool))
    return Usage(current, pending, reserved + unseen, nominal,
                 max(0, limits.room - unseen), limits.psi, observed + unseen, bridge and bool(legacy),
                 limits, unseen, pool_credit)
