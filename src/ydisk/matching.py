"""Decides, for each camera file on Yandex, whether the Photos library already has it.

Yandex converts capture times to UTC with an assumed time zone, so the same photo
can sit hours away from the library's time: whole hours, or a half or quarter hour
more for zones such as India's. Exact byte size plus a whole-hour shift normally counts as
the same photo. A part-hour shift or a shifted RAW file can require a fingerprint check
after download.

Some files have no capture time from Yandex (DSLR folders uploaded as plain files). For
those only the same file name and exact size counts as the same photo; the rest are new,
and their downloads are still fingerprinted against the library before import.
"""

import csv
import io
import os
import unicodedata
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from ydisk.inventory import RAW_EXTENSIONS, YFile
from ydisk.library import LibItem

MAX_SHIFT_HOURS = 14
SHIFT_STEP_MINUTES = 15  # time zones are whole hours apart, or a half or quarter hour more
TOLERANCE_SECONDS = 2
REVIEW_STATUSES = ("uncertain",)  # what waits for a decision; an unreadable file goes to iCloud Drive
REVIEWED_CSV = "photos/uncertain-reviewed.csv"
REVIEWED_STATUS = {"duplicate": "identical", "import": "new"}
_AREA_ORDER = {"disk": 0, "photounlim": 1}


class ReviewFileError(Exception):
    pass


@dataclass(frozen=True)
class Match:
    file: YFile
    status: str  # duplicate-in-yandex, identical, uncertain, new, unreadable
    reason: str
    lib_uuid: str = ""


def _shift_minutes(file_time: datetime, lib_time: datetime) -> int | None:
    """The time zone shift between the two times, in minutes, or None if they don't line up."""
    delta = (lib_time - file_time).total_seconds()
    minutes = round(delta / (SHIFT_STEP_MINUTES * 60)) * SHIFT_STEP_MINUTES
    if abs(minutes) <= MAX_SHIFT_HOURS * 60 and abs(delta - minutes * 60) <= TOLERANCE_SECONDS:
        return minutes
    return None


def _shift_text(minutes: int) -> str:
    hours, rest = divmod(abs(minutes), 60)
    return f"{'-' if minutes < 0 else '+'}{hours} h" + (f" {rest} min" if rest else "")


def _mb(size: int) -> str:
    return f"{size / 1e6:.1f} MB"


def name_key(name: str) -> str:
    return unicodedata.normalize("NFC", name).casefold()


_EPOCH = datetime(1970, 1, 1)
# Where a shifted copy of a capture time can be, in minutes from it: each zone, and a minute to either side
_NEAR_MINUTES = [zone + minute
                 for zone in range(-MAX_SHIFT_HOURS * 60, MAX_SHIFT_HOURS * 60 + 1, SHIFT_STEP_MINUTES)
                 for minute in (-1, 0, 1)]


def _minute(t: datetime) -> int:
    """The minute a time falls in, as a number: a lookup per zone is then only an addition."""
    return (t - _EPOCH) // timedelta(minutes=1)


class _Index:
    def __init__(self, library: list[LibItem]):
        self.by_size = defaultdict(list)
        self.by_minute = defaultdict(list)
        self.by_name_size = {}
        for item in library:
            self.by_size[item.size].append(item)
            self.by_minute[_minute(item.capture)].append(item)
            self.by_name_size[(name_key(item.name), item.size)] = item

    def near(self, t: datetime) -> list[tuple[LibItem, int]]:
        found = {}
        at = _minute(t)
        for offset in _NEAR_MINUTES:
            for item in self.by_minute.get(at + offset, ()):
                shift = _shift_minutes(t, item.capture)
                if shift is not None:
                    found[item.uuid] = (item, shift)
        return list(found.values())


def _classify_undated(f: YFile, index: _Index) -> Match:
    name = f.local_path.rsplit("/", 1)[-1]
    if item := index.by_name_size.get((name_key(name), f.size)):
        return Match(f, "identical", "no capture date; same name and size", item.uuid)
    return Match(f, "new", "no capture date; no library item with the same name and size")


def _classify(f: YFile, index: _Index) -> Match:
    if f.kind == "other":
        return Match(f, "unreadable", "not a photo or video")
    if f.capture is None:
        return _classify_undated(f, index)
    near = index.near(f.capture)
    same_size_near = [(item, shift) for item, shift in near if item.size == f.size]
    raw = f.kind == "photo" and f.path.rsplit(".", 1)[-1].casefold() in RAW_EXTENSIONS
    for item, shift in same_size_near:
        if shift == 0 or (not raw and shift % 60 == 0):
            return Match(f, "identical", f"same size, time shifted {_shift_text(shift)}", item.uuid)
    # Another size only at a whole-hour shift: a busy day has some photo near every quarter hour
    raw_whole_hour = raw and any(shift % 60 == 0 for _, shift in same_size_near)
    if not raw_whole_hour and (whole_hours := [(item, shift) for item, shift in near if shift % 60 == 0]):
        item, shift = min(whole_hours, key=lambda pair: abs(pair[1]))
        return Match(
            f, "uncertain",
            f"time shifted {_shift_text(shift)}; library has {_mb(item.size)} {item.kind}, "
            f"Yandex has {_mb(f.size)} {f.kind}",
            item.uuid,
        )
    # Uncompressed RAW frames can share a size across a whole shoot. Download the shifted file
    # and compare its fingerprint to decide whether it is the same frame.
    if same_size_near:
        return Match(f, "new", f"same size, time shifted {_shift_text(same_size_near[0][1])}; "
                               f"the fingerprint check after download decides")
    if same_size := index.by_size.get(f.size):
        item = same_size[0]
        return Match(f, "uncertain", f"same size as a library {item.kind} from {item.capture:%Y-%m-%d}", item.uuid)
    return Match(f, "new", "nothing in the library near this time")


def _keep_first(f: YFile) -> tuple:
    """Of files with the same checksum the first is imported. One with a date of its own comes first, as
    a wrong date stays once imported, then one in an event folder, as only that copy goes into its album."""
    return _AREA_ORDER.get(f.area, 9), f.shown_time is None, f.album is None, f.path


def _classify_changed(f: YFile, index: _Index) -> Match:
    """A file changed on Yandex since it was brought over. An edit can keep the size, so the library
    item at its time and size may be its own older version: someone looks at the two side by side."""
    m = _classify(f, index)
    if m.status != "identical":
        return m
    return Match(f, "uncertain", f"changed on Yandex since it was brought over; {m.reason}", m.lib_uuid)


def match_camera(files: list[YFile], library: list[LibItem], in_photos: set[str] | frozenset[str] = frozenset(),
                 changed: set[str] | frozenset[str] = frozenset()) -> list[Match]:
    """`in_photos`: keys of the files the ledger has in Photos. Of twins, one of those is kept before
    _keep_first's choice: a run that kept another twin imported it, and keeping this one would import it again.
    `changed`: keys the ledger has as changed on Yandex (see _classify_changed)."""
    index = _Index(library)
    kept_md5 = set()
    results = {}
    for f in sorted(files, key=lambda f: (f.key not in in_photos, *_keep_first(f))):
        classify = _classify_changed if f.key in changed else _classify
        # drive copies a file Photos can't take whatever its twins, so it must not stand in for a photo
        if f.kind == "other":
            results[f.key] = classify(f, index)
            continue
        if f.md5 and f.md5 in kept_md5:
            results[f.key] = Match(f, "duplicate-in-yandex", "same checksum as another Yandex file")
            continue
        kept_md5.add(f.md5)
        results[f.key] = classify(f, index)
    return [results[f.key] for f in files]


def cross_duplicates(files: list[YFile]) -> list[tuple[YFile, YFile]]:
    camera = {f.md5: f for f in files if f.is_camera and f.md5}
    return [(camera[f.md5], f) for f in files if not f.is_camera and f.md5 in camera]


# md5: the verdict is about this version of the file (see report._changed_since_match)
_COLUMNS = ["key", "status", "reason", "lib_uuid", "size", "capture", "md5"]


def _write(path: Path, matches: list[Match]) -> None:
    tmp = path.with_name(path.name + ".tmp")  # a cut-off file would break photos, drive and status
    with tmp.open("w", newline="", encoding="utf-8") as out:
        writer = csv.writer(out)
        writer.writerow(_COLUMNS)
        for m in matches:
            capture = m.file.capture.isoformat() if m.file.capture else ""
            writer.writerow([m.file.key, m.status, m.reason, m.lib_uuid, m.file.size, capture, m.file.md5])
    os.replace(tmp, path)


def write_matches(directory: Path, matches: list[Match]) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    _write(directory / "matches.csv", matches)
    _write(directory / "uncertain.csv", [m for m in matches if m.status in REVIEW_STATUSES])


def _raw_matches(out: Path) -> list[dict]:
    path = out / "photos/matches.csv"
    if not path.exists():
        return []
    with path.open(newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def uncertain_rows(out: Path) -> list[dict]:
    """The files `match` left for review, whatever has been decided about them."""
    return [row for row in _raw_matches(out) if row["status"] == "uncertain"]


def _review_file_rows(path: Path) -> list[dict]:
    """The review file's rows. A spreadsheet may have saved it with a BOM, CRLF, and semicolons or tabs."""
    advice = "Save it from your spreadsheet as CSV UTF-8, then run this again."
    try:
        text = path.read_bytes().decode("utf-8-sig")
        separator = max(",;\t", key=text.partition("\n")[0].count)
        rows = list(csv.DictReader(io.StringIO(text, newline=""), delimiter=separator))
    except (UnicodeDecodeError, csv.Error) as e:
        raise ReviewFileError(f"Can't read {path}: it is not a UTF-8 CSV file. {advice}") from e
    if rows and "key" not in rows[0]:
        raise ReviewFileError(f"Can't read {path}: it has no key column. {advice}")
    return rows


def _decided_about(saved: dict, compared: dict | None) -> bool:
    """Whether a review file row is about the library item and the version of the file that the last
    match compared. A file saved before a column was there holds for any. Without both checksums, as
    when Yandex left one out of a listing, only a change of size shows (see report._changed_since_match)."""
    if not compared:
        return True

    def differs(column: str) -> bool:
        ours, theirs = (saved.get(column) or "").strip(), (compared.get(column) or "").strip()
        return bool(ours and theirs and ours != theirs)

    both_checksums = (saved.get("md5") or "").strip() and compared.get("md5")
    return not differs("lib_uuid") and not differs("md5" if both_checksums else "size")


def read_decisions(out: Path) -> dict[str, str]:
    """Key → decision from the review file. A decision holds only for the library item it was made
    against, and for that version of the file: if a new `match` compares the file with another item,
    or the file changed on Yandex since, the file is undecided again."""
    path = out / REVIEWED_CSV
    if not path.exists():
        return {}
    compared = {row["key"]: row for row in uncertain_rows(out)}
    decisions = {}
    for row in _review_file_rows(path):
        key = unicodedata.normalize("NFC", row["key"] or "")
        decision = (row.get("decision") or "").strip().lower()
        if decision in REVIEWED_STATUS and _decided_about(row, compared.get(key)):
            decisions[key] = decision
    return decisions


def write_decisions(out: Path, decisions: dict[str, str]) -> None:
    path = out / REVIEWED_CSV
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, [*_COLUMNS, "decision"])
        writer.writeheader()
        writer.writerows({**row, "decision": decisions.get(row["key"], "")} for row in uncertain_rows(out))
    os.replace(tmp, path)


def read_matches(out: Path) -> list[dict]:
    """matches.csv with the review applied. Decisions stay in their own file, so `match` can't erase
    them, and they only ever change a file that is still uncertain."""
    decisions = read_decisions(out)
    rows = _raw_matches(out)
    for row in rows:
        if row["status"] == "uncertain" and (decision := decisions.get(row["key"])):
            row["status"] = REVIEWED_STATUS[decision]
            row["reason"] = f"reviewed: {decision}"
    return rows
