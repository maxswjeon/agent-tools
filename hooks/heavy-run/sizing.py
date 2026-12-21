"""Derive the shared pool and job profiles from host RAM and swap. All sizes are MiB."""
from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path

# (name, MiB, unit base, slot cap). Unit bases keep legacy scope names and locks.
LADDER = (
    ("micro-run", 256, "micro-job", 8),
    ("small-run", 1024, "light-job", 4),
    ("medium-run", 4096, "medium-job", 4),
    ("large-run", 8192, "large-job", 4),
    ("xlarge-run", 16384, "xlarge-job", 4),
    ("2xlarge-run", 24576, "heavy-job", 4),
)
LEGACY = {"light-run": "small-run", "heavy-run": "2xlarge-run"}
FILE = Path(__file__).with_name("host-memory.json")
KEYS = ("ram_mib", "zram_mib", "disk_swap_mib")


@dataclass(frozen=True)
class Host:
    ram: int
    zram: int = 0
    disk: int = 0


REFERENCE = Host(ram=71946744 // 1024, zram=33554428 // 1024, disk=0)


@dataclass(frozen=True)
class Plan:
    high: int
    max: int
    reserve: int
    heavy: int
    heavy_start: int
    moderate_start: int
    profiles: dict[str, tuple[int, int]]
    aliases: dict[str, str]


def derive(host: Host) -> Plan:
    # zram swap pages live in RAM. Assume 4.5:1 compression (4.52x measured over 90 days).
    usable = host.ram - host.zram * 2 // 9
    # host.disk is read but unused: the pool and every job scope run with MemorySwapMax=0.
    pool = usable * 5 // 8 // 1024 * 1024
    # Below 4 GiB the 2xlarge size would reach the pool's high threshold.
    if pool < 4096:
        raise ValueError(f"host too small: {host.ram} MiB RAM and {host.zram} MiB zram "
                         f"leave a {pool} MiB pool, below the 4096 MiB minimum")
    heavy = min(24576, pool * 2 // 3 // 1024 * 1024)
    profiles: dict[str, tuple[int, int]] = {}
    for name, mib, _, cap in LADDER:
        if name == "2xlarge-run":
            mib = heavy
        elif mib >= heavy:
            continue
        profiles[name] = (mib, min(cap, max(1, math.floor(math.sqrt(2 * pool / mib) + 0.5))))
    # Only tiers at or above heavy are dropped, so 2xlarge-run is the closest remaining tier.
    dropped = {name: "2xlarge-run" for name, *_ in LADDER if name not in profiles}
    aliases = {name: dropped.get(target, target) for name, target in LEGACY.items()} | dropped
    return Plan(pool - min(4096, max(1024, pool // 8)), pool, min(4096, max(1024, host.ram // 16)),
                heavy, heavy * 2 // 3, heavy * 5 // 6, profiles, aliases)


def detect(meminfo: Path = Path("/proc/meminfo"), swaps: Path = Path("/proc/swaps")) -> Host:
    total = next((int(line.split()[1]) for line in meminfo.read_text().splitlines()
                  if line.startswith("MemTotal:")), None)
    if total is None:
        raise ValueError(f"no MemTotal in {meminfo}")
    zram = disk = 0
    for line in swaps.read_text().splitlines()[1:]:
        if line.strip():
            device, _, size, *_ = line.split()
            if Path(device).name.startswith("zram"):
                zram += int(size)
            else:
                disk += int(size)
    return Host(total // 1024, zram // 1024, disk // 1024)


def inputs(host: Host) -> dict[str, int]:
    return dict(zip(KEYS, (host.ram, host.zram, host.disk)))


def load(path: Path = FILE) -> Plan:
    """Without saved inputs keep the reference plan, so existing installs never resize."""
    try:
        with path.open("rb") as stream:
            data = json.loads(stream.read(4096))
    except FileNotFoundError:
        return derive(REFERENCE)
    except (ValueError, RecursionError) as error:
        raise ValueError(f"invalid {path}") from error
    if (not isinstance(data, dict) or set(data) != set(KEYS)
            or not all(type(value) is int and 0 <= value < 2**40 for value in data.values())):
        raise ValueError(f"invalid {path}")
    return derive(Host(*(data[key] for key in KEYS)))


def limit(mib: int) -> str:
    return f"{mib // 1024}G" if mib % 1024 == 0 else f"{mib}M"


def human(mib: int) -> str:
    return f"{mib // 1024} GiB" if mib % 1024 == 0 else f"{mib} MiB"
