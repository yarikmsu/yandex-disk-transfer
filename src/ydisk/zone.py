"""Photos placed in this Mac's time zone that were taken elsewhere, and the command that moves them.

Photos places a photo with no zone inside and no location (an old camera's, or an old iPhone's with no GPS
time) in the zone of the Mac it is imported on, hours away from the photos taken with it. ydisk doesn't write
a zone into the file: Photos' copy would then differ from Yandex's, and duplicates are found by exactly that.
Nor does it change Photos' database itself. It lists them, by the zone of a photo taken near them (see
photos_cmd), for osxphotos timewarp, which does change the database, once its owner has a backup.
Photos ydisk imported before it made that list seldom have such a photo near them, so those can be listed
by a zone their owner gives for some days instead (report_previous).
"""

import csv
import os
import shlex
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Iterable
from zoneinfo import ZoneInfo

from ydisk.library import LibItem

ZONES_CSV = "photos/zones-to-fix.csv"


def mac_offset(local: datetime) -> int:
    """This Mac's offset from UTC at a local time."""
    return int(local.astimezone().utcoffset().total_seconds())


def offset_text(offset: int) -> str:
    """Seconds east of UTC as EXIF and osxphotos spell an offset: +04:00, -03:30."""
    hours, minutes = divmod(abs(offset) // 60, 60)
    return f"{'-' if offset < 0 else '+'}{hours:02d}:{minutes:02d}"


def _read(out: Path) -> dict[str, tuple[str, int]]:
    path = out / ZONES_CSV
    if not path.exists():
        return {}
    with path.open(newline="", encoding="utf-8") as f:
        return {row["key"]: (row["uuid"], int(datetime.strptime(row["zone"], "%z").utcoffset().total_seconds()))
                for row in csv.DictReader(f)}


def _write(out: Path, rows: dict[str, tuple[str, int]]) -> None:
    path = out / ZONES_CSV
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["key", "uuid", "zone"])
        writer.writerows((key, uuid, offset_text(offset)) for key, (uuid, offset) in sorted(rows.items()))
    os.replace(tmp, path)


def remember(out: Path, found: dict[str, tuple[str, int]]) -> None:
    """Adds photos just imported into this Mac's zone: key → (their UUID in Photos, the offset to move them to)."""
    if found:
        _write(out, _read(out) | found)


def forget_fixed(out: Path, library: Iterable[LibItem]) -> None:
    """Drops the photos Photos now shows in the zone they belong to, moved with timewarp since, and those
    no longer in Photos."""
    if not (rows := _read(out)):
        return
    offsets = {item.uuid: item.offset for item in library}
    _write(out, {key: (uuid, offset) for key, (uuid, offset) in rows.items()
                 if uuid in offsets and offsets[uuid] != offset})


def _zone_file(out: Path, offset: int) -> Path:
    return out / f"photos/zone{offset_text(offset).replace(':', '')}.txt"


def _write_uuids(path: Path, uuids: Iterable[str]) -> None:
    """Writes a UUID list for osxphotos timewarp whole or not at all: osxphotos takes an empty list as the
    entire library, and a cut-off one moves only some of the photos."""
    if not (uuids := list(uuids)):
        raise ValueError(f"no UUIDs to write to {path}")
    tmp = path.with_name(path.name + ".tmp")
    try:
        with tmp.open("w", encoding="utf-8") as f:
            f.writelines(f"{uuid}\n" for uuid in uuids)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def report(out: Path) -> list[str]:
    """Writes the UUIDs of each zone's photos to a file of their own, and says how to move them; nothing
    once none is left. A zone's file is removed once none of its photos is left."""
    by_zone: dict[int, list[str]] = {}
    for uuid, offset in _read(out).values():
        by_zone.setdefault(offset, []).append(uuid)
    for old in (out / "photos").glob("zone[+-]*.txt"):
        old.unlink()
    if not by_zone:
        return []
    lines = [f"{sum(map(len, by_zone.values()))} photos have no time zone inside, so Photos placed them in this "
             f"Mac's zone, though photos taken within a day of them were elsewhere ({out / ZONES_CSV}). To move "
             f"them to that zone, keeping the time they show, back up your Photos library, then run in this "
             f"folder (osxphotos changes Photos' database directly):"]
    for offset, uuids in sorted(by_zone.items()):
        path = _zone_file(out, offset)
        _write_uuids(path, sorted(uuids))
        lines.append(f"  uv run osxphotos timewarp --uuid-from-file {path} --timezone {offset_text(offset)} "
                     f"--match-time")
    return lines


def report_previous(out: Path, imported: dict[str, str], library: Iterable[LibItem],
                    start: date, end: date, target: ZoneInfo) -> list[str]:
    """List tracked photos in the Mac's zone without a location for a user-selected date range."""
    items = {item.uuid: item for item in library if item.kind == "photo" and not item.located}
    rows = []
    for key, uuid in sorted(imported.items()):
        if (item := items.get(uuid)) is None or item.offset is None:
            continue
        shown = item.capture + timedelta(seconds=item.offset)
        if not start <= shown.date() <= end or item.offset != mac_offset(shown):
            continue
        desired = int(shown.replace(tzinfo=target).utcoffset().total_seconds())
        if desired != item.offset:
            rows.append((key, uuid, shown.isoformat(sep=" "), offset_text(item.offset), offset_text(desired)))

    which = (f"ydisk imported from the account in {out}, with no location, that Photos shows at this Mac's "
             f"offset, not {target.key}'s, from {start} through {end}")
    directory = out / "photos/previous-zones"
    name = f"{start}-{end}-{target.key.replace('/', '_')}"
    csv_path, uuid_path = directory / f"{name}.csv", directory / f"{name}.txt"
    if not rows:
        uuid_path.unlink(missing_ok=True)
        csv_path.unlink(missing_ok=True)
        return [f"Found no photos {which}."]
    directory.mkdir(parents=True, exist_ok=True)
    with csv_path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        writer.writerow(["key", "uuid", "shown_time", "current_offset", "target_offset"])
        writer.writerows(rows)
    uuids = dict.fromkeys(row[1] for row in rows)  # identical files in two Yandex folders are one photo
    _write_uuids(uuid_path, uuids)
    command = shlex.join(["uv", "run", "osxphotos", "timewarp", "--uuid-from-file", str(uuid_path),
                          "--timezone", target.key, "--match-time"])
    photos = "photo" if len(uuids) == 1 else "photos"
    return [f"Found {len(uuids)} {photos} {which}. Review them in {csv_path}. Back up your Photos library before "
            "running this command to change their time zone while keeping the displayed time.", command]
