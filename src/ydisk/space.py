"""Disk and iCloud space: sizes, the safety margin, and how much to download at once."""

import re
import shutil
from pathlib import Path

from ydisk.inventory import YFile

GB = 10**9
_UNITS = {"": 1, "k": 10**3, "m": 10**6, "g": GB, "t": 10**12}


def parse_size(text: str) -> int:
    match = re.fullmatch(r"\s*(\d+(?:\.\d*)?|\.\d+)\s*([kmgt]?)b?\s*", text.lower())  # one dot at most
    if not match:
        raise ValueError(f"Not a size: {text!r} (examples: 1.5T, 500G)")
    return int(float(match.group(1)) * _UNITS[match.group(2)])


def human(n: int) -> str:
    if n >= 10**12:
        return f"{n / 10**12:.1f} TB"
    if n >= GB:
        return f"{n / GB:.1f} GB"
    return f"{n / 10**6:.1f} MB"


# Not a share of the disk: macOS frees uploaded Photos originals only when the disk is nearly full,
# so 10% of a big disk stayed empty and stopped every run
SAFETY_MARGIN = 15 * GB


def disk_free(path: Path) -> tuple[int, int]:
    usage = shutil.disk_usage(path)
    return usage.total, usage.free


def least_free(disk_free, *paths: Path) -> int:
    """Free space on the fullest disk of these. With --out on another disk the downloads land there,
    while Photos and iCloud Drive keep their copies on their own disk."""
    return min(disk_free(path)[1] for path in paths)


def _room(f: YFile, converting: bool) -> int:
    """A file needs room twice: the download, then the copy Photos makes in its library. A video
    converted to MP4 needs it three times, as all of a batch's MP4s are made before its first import.
    Which videos macOS can't play shows only once downloaded, so every video counts three times.
    In real runs the MP4s came to 0.73 of their videos' size, and none was over 5 MB bigger than its video."""
    return f.size * (3 if converting and f.kind == "video" else 2)


def has_room(f: YFile, free: int, converting: bool = False) -> bool:
    """Whether the disk has room for the file on its own, keeping the reserve."""
    return _room(f, converting) <= free - SAFETY_MARGIN


def next_batch(pending: list[YFile], free: int, cap: int = 5 * GB, converting: bool = False) -> list[YFile]:
    """Files for the next batch: up to `cap` of downloads, with room for all their copies. A file with no
    room even on its own is passed over, or it would stop every run before the files after it."""
    usable = free - SAFETY_MARGIN
    fitting = [f for f in pending if has_room(f, free, converting)]
    batch, size, room = [], 0, 0
    for f in fitting:
        if size + f.size > cap or room + _room(f, converting) > usable:
            break
        batch.append(f)
        size += f.size
        room += _room(f, converting)
    return batch or fitting[:1]  # a file bigger than the cap goes on its own


def fits_icloud(needed: int, icloud_free: int) -> bool:
    return needed <= icloud_free


def icloud_refusal(summary: dict) -> str | None:
    """Why --apply must not run, judged from out/summary.json, or None if it may."""
    if not summary:
        return "No summary yet. Run ./ydisk match first."
    free = summary.get("icloud_free")
    if free is None:
        return "Free iCloud space unknown. Run ./ydisk match --icloud-free <your free iCloud space>, e.g. 1.5T"
    needed = summary["photos_new_bytes"] + summary["drive_bytes"]
    if not fits_icloud(needed, free):
        return f"Not enough iCloud space: {human(needed - free)} short. Free up iCloud space or buy more."
    return None


def space_stop_message(free: int | None, left: int | None = None) -> str:
    """`free` is None when the disk couldn't be measured, e.g. one unplugged since."""
    what = "the next batch" if left is None else f"{left} files"
    measured = "" if free is None else f"{human(free)} free, "
    return (
        f"Not enough free disk space for {what} ({measured}"
        f"{human(SAFETY_MARGIN)} kept in reserve). Free up space on this Mac, then run this again."
    )
