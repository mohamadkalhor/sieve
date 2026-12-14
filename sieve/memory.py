"""How much memory this process holds, for `/v1/status` (review M4).

The service runs under a systemd memory cap, and reaching it once stopped
everything answering for twenty-two minutes. The cap can only be set with care
if the figure is visible, so status reports the process's resident size and its
peak, and, under systemd, the unit's own count and limit from its cgroup. Any
figure the machine does not offer is None; nothing here raises.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

PROC_STATUS = Path("/proc/self/status")
PROC_CGROUP = Path("/proc/self/cgroup")
CGROUP_ROOT = Path("/sys/fs/cgroup")
MIB = 1024 * 1024


def _status_kib(field: str, text: str) -> int | None:
    for line in text.splitlines():
        if line.startswith(field + ":"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                return int(parts[1])
    return None


def _mib(raw: int | None) -> int | None:
    return None if raw is None else round(raw / MIB)


def _cgroup_dir(cgroup_text: str, root: Path) -> Path | None:
    # cgroup v2 has one line, "0::/system.slice/sieve.service".
    for line in cgroup_text.splitlines():
        if line.startswith("0::"):
            return root / line[3:].lstrip("/")
    return None


def _read_int(path: Path) -> int | None:
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return int(raw) if raw.isdigit() else None


def snapshot(
    proc_status: Path = PROC_STATUS,
    proc_cgroup: Path = PROC_CGROUP,
    cgroup_root: Path = CGROUP_ROOT,
) -> dict[str, Any]:
    """Memory in MiB: `rss`, `peak` (this process), `unit`, `unit_peak`, `limit`."""
    out: dict[str, Any] = {
        "rss": None,
        "peak": None,
        "unit": None,
        "unit_peak": None,
        "limit": None,
    }
    try:
        text = proc_status.read_text(encoding="utf-8")
    except OSError:
        text = ""
    rss, peak = _status_kib("VmRSS", text), _status_kib("VmHWM", text)
    out["rss"] = None if rss is None else round(rss / 1024)
    out["peak"] = None if peak is None else round(peak / 1024)
    try:
        directory = _cgroup_dir(proc_cgroup.read_text(encoding="utf-8"), cgroup_root)
    except OSError:
        directory = None
    if directory is not None and directory != cgroup_root:
        out["unit"] = _mib(_read_int(directory / "memory.current"))
        out["unit_peak"] = _mib(_read_int(directory / "memory.peak"))
        out["limit"] = _mib(_read_int(directory / "memory.max"))  # "max" reads as None
    return out
