"""Progress ledger in out/state.csv: one appended row per decision, the last row per key wins. But an
older-import-filed row only says an older version went into its albums: the file's status stays."""

import csv
import os
import threading
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Iterable

# "unfiled": in Photos, but the run stopped before adding it to its albums; the next run does that
IN_PHOTOS_STATUSES = {"imported", "unfiled", "identical"}
DONE_STATUSES = IN_PHOTOS_STATUSES | {"copied", "exists"}
# Where a file with this status took iCloud space
ARRIVED_IN = {"imported": "Photos", "unfiled": "Photos", "copied": "iCloud Drive"}
CHANGED = "changed"
CHANGED_DETAIL = "changed on Yandex Disk after it was brought over; iCloud has the older version"
CHANGED_SINCE_MATCH = "changed on Yandex Disk since the last match; Photos may have the older version"
IMPORTING = "importing"  # handed to Photos, not yet known to be in it; the detail is its fingerprint
OLDER_IMPORT_FILED = "older-import-filed"
# In the detail of a file that keeps waiting for the second pass, though its download there failed
DOWNLOAD_FAILED = "its download failed: "


def _whole_rows(data: bytes) -> tuple[list[list[str]], int]:
    """The rows of a ledger file, and where the whole ones end. Every row ends with a newline, so one
    that doesn't was cut off while being written, e.g. by a power loss. Only the last row can be: even
    cut off inside quotes, csv reads the rest of the file into it. A newline alone can't tell where it
    starts, as an error message in a row can take several lines."""
    end = 0

    def lines():
        nonlocal end
        for line in data.splitlines(keepends=True):
            end += len(line)  # csv takes only the lines of the row it reads next
            yield line.decode("utf-8", errors="replace")  # only a cut-off row can end inside a letter

    rows, whole, last_starts = [], 0, 0
    for row in csv.reader(lines()):
        if data[end - 1:end] != b"\n":
            break
        rows.append(row)
        last_starts, whole = whole, end
    # Cut just after a line break inside an error message, the last row ends with a newline too, but
    # lacks the fields after it: the time is written last
    if whole == len(data) and len(rows) > 1 and len(rows[-1]) < len(rows[0]):
        rows.pop()
        whole = last_starts
    return rows, whole


class Ledger:
    def __init__(self, path: Path):
        self.path = path
        self._status: dict[str, str] = {}
        self._detail: dict[str, str] = {}
        # (key, where, times it changed before), from every row, not just the last
        self._arrivals: set[tuple[str, str, int]] = set()
        self._changes: Counter = Counter()
        self._edited: set[str] = set()  # see edited
        self._import_fingerprints: dict[str, str] = {}
        self._older_imports: dict[tuple[str, str], int] = {}  # (key, fingerprint) → version
        self._before_change: dict[str, str] = {}
        self._lock = threading.Lock()  # drive records from several download threads
        self._cut_at: int | None = None  # where the whole rows end, if a cut-off row follows them
        if path.exists():
            data = path.read_bytes()
            rows, whole = _whole_rows(data)
            for values in rows[1:]:  # after the header
                row = dict(zip(rows[0], values))
                if row.get("time"):  # written last: an older ydisk closed a cut-off row with a newline
                    key, status, detail = row["key"], row["status"], row["detail"]
                    # Older versions accepted edited files by name and size alone.
                    if status == "identical" and key in self._edited and detail.startswith("osxphotos duplicate of "):
                        status, detail = "failed", "edited file needs verification after an older osxphotos duplicate result"
                    self._remember(key, status, detail)
            if whole < len(data):
                self._cut_at = whole

    def _remember(self, key: str, status: str, detail: str) -> None:
        if status == OLDER_IMPORT_FILED:
            if (version := self._older_imports.pop((key, detail), None)) is not None:
                self._arrivals.add((key, "Photos", version))
            return  # filing an older version doesn't change the current file's status
        previous = self._status.get(key)
        if status == CHANGED and previous and previous != CHANGED:
            self._before_change[key] = previous
        elif status not in (CHANGED, "failed"):
            self._before_change.pop(key, None)
        self._status[key] = status
        self._detail[key] = detail
        if status == CHANGED:  # its new version takes iCloud space again
            if fingerprint := self._import_fingerprints.pop(key, None):
                self._older_imports[key, fingerprint] = self._changes[key]
            self._changes[key] += 1
            self._edited.add(key)
        elif status in IN_PHOTOS_STATUSES:
            self._edited.discard(key)
            self._import_fingerprints.pop(key, None)
        elif status == IMPORTING and detail:
            self._import_fingerprints[key] = detail
        if where := ARRIVED_IN.get(status):
            self._arrivals.add((key, where, self._changes[key]))

    def record(self, key: str, status: str, detail: str = "") -> None:
        with self._lock:
            if self._cut_at is not None:  # else this row would join the cut-off one and be lost with it
                os.truncate(self.path, self._cut_at)
                self._cut_at = None
            # Also when empty: created, but the power went off before its header reached the disk
            new_file = not self.path.exists() or self.path.stat().st_size == 0
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", newline="", encoding="utf-8") as f:
                writer = csv.writer(f)
                if new_file:
                    writer.writerow(["key", "status", "detail", "time"])
                writer.writerow([key, status, detail, datetime.now().isoformat(timespec="seconds")])
                f.flush()
                os.fsync(f.fileno())  # survive a crash right after an import
            self._remember(key, status, detail)

    def status(self, key: str) -> str | None:
        return self._status.get(key)

    def detail(self, key: str) -> str:
        return self._detail.get(key, "")

    def details(self, status: str) -> dict[str, str]:
        """Key → detail of every entry whose last status is `status`."""
        return {key: self._detail[key] for key, s in self._status.items() if s == status}

    def done(self, key: str) -> bool:
        return self._status.get(key) in DONE_STATUSES

    def mark_changed(self, before: dict[str, str], after: dict[str, str]) -> list[str]:
        """Keys of the done files whose checksum changed from the `before` listing to the `after` one,
        recorded as changed. A file was done against the listing then current, and a download must match
        its listing's checksum, so the old one is what iCloud has. Without both checksums it can't tell.
        An unfiled photo is marked too, though its older version then stays out of its albums in Photos:
        left as it is, it would be filed as done, and its new version would never come over."""
        changed = [key for key, md5 in after.items()
                   if md5 and before.get(key) and before[key] != md5 and self.done(key)]
        for key in changed:
            self.record(key, CHANGED, CHANGED_DETAIL)
        return changed

    def edited(self, key: str) -> bool:
        """Changed on Yandex since it was brought over or matched, with its new version not yet in Photos.
        Unlike the status, which the next row replaces, such as a failed download of that new version."""
        return key in self._edited

    def has_import_fingerprint(self, key: str) -> bool:
        return key in self._import_fingerprints

    def older_imports(self) -> list[tuple[str, str]]:
        """Keys and fingerprints of unfinished imports whose Yandex files have since changed."""
        return list(self._older_imports)

    def status_before_change(self, key: str) -> str | None:
        """Its status before it was last marked changed, while its new version is not yet downloaded:
        still changed, or failed to download. A failed import ends it, as an importing row comes first."""
        return self._before_change.get(key)

    def in_photos(self, key: str) -> bool:
        """A copy in iCloud Drive is done, but Photos still lacks it if its folder became a camera folder later."""
        return self._status.get(key) in IN_PHOTOS_STATUSES

    def counts(self, keys: Iterable[str] | None = None) -> Counter:
        """Last status per key, of only `keys` if given."""
        if keys is None:
            return Counter(self._status.values())
        return Counter(self._status[key] for key in keys if key in self._status)

    def arrived(self) -> int:
        """Times a file took iCloud space so far, at most once in Photos and once in iCloud Drive per version
        of it. By the last status alone, a copied file imported later, or one that failed later, would hide one."""
        return len(self._arrivals)
