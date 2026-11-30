"""ydisk drive: copy everything Photos doesn't take into iCloud Drive, never overwriting."""

import csv
import errno
import hashlib
import os
import re
import shutil
import stat
import sys
import threading
import unicodedata
import uuid
from itertools import takewhile
from pathlib import Path

from ydisk import paths, space
from ydisk.parallel import run_parallel
from ydisk.inventory import YFile, read_files_csv
from ydisk.report import end_of_run, load_summary, with_review
from ydisk.state import CHANGED, Ledger

DOWNLOAD_WORKERS = 6
PROGRESS_EVERY = 24  # files
_conflicts_lock = threading.Lock()  # recorded from several download threads


def _md5_of(path: Path) -> str:
    digest = hashlib.md5()
    with path.open("rb") as f:
        while chunk := f.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def _note_conflict(out: Path, f: YFile, dest: Path) -> None:
    conflicts = out / "drive/conflicts.csv"
    conflicts.parent.mkdir(parents=True, exist_ok=True)
    with _conflicts_lock:
        new_file = not conflicts.exists()
        with conflicts.open("a", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh)
            if new_file:
                writer.writerow(["key", "existing_file"])
            writer.writerow([f.key, str(dest)])


def _place(tmp: Path, dest: Path) -> None:
    """Puts tmp at dest only if nothing is there; raises FileExistsError otherwise. APFS is
    case-insensitive, so Report.pdf and report.pdf from Yandex collide here instead of mixing."""
    try:
        os.link(tmp, dest)
    except OSError as e:
        if e.errno != errno.EXDEV:
            raise
        # Different volume: copy beside dest first, so a copy that dies leaves no half-written file under its name
        part = dest.with_name(f".{uuid.uuid4().hex}.part")
        try:
            with tmp.open("rb") as src, part.open("xb") as copy:
                shutil.copyfileobj(src, copy)
            os.link(part, dest)
        finally:
            part.unlink(missing_ok=True)


def _in_the_way(root: Path, dest: Path) -> Path | None:
    """A folder where dest goes, or a file where a folder on its path goes. The Mac's disk ignores letter
    case, so Yandex's file Docs/Photos and folder Docs/photos can't both be copied."""
    if dest.is_dir():
        return dest
    return next((p for p in takewhile(lambda p: p != root, dest.parents) if p.is_file()), None)


def _settle_existing(out: Path, f: YFile, root: Path, dest: Path, md5: str, ledger: Ledger) -> None:
    blocker = _in_the_way(root, dest)
    if not blocker and _md5_of(dest) == md5:
        ledger.record(f.key, "exists")
    else:
        ledger.record(f.key, "conflict", str(blocker or dest))
        _note_conflict(out, f, blocker or dest)


def _place_taken(f: YFile, root: Path) -> bool:
    dest = root / f.local_path
    return dest.exists() or _in_the_way(root, dest) is not None


def _known_conflict(f: YFile, root: Path, ledger: Ledger) -> bool:
    """Reported on an earlier run and the other file is still there. Hashing it again could download it
    from iCloud and add another report row; once moved away, the file is copied like any other."""
    return ledger.status(f.key) == "conflict" and _place_taken(f, root)


def _held(f: YFile, root: Path, ledger: Ledger) -> bool:
    """Another file holds its place, and drive never overwrites: a conflict, or one changed on Yandex
    after it was copied."""
    return ledger.status(f.key) in ("conflict", CHANGED) and _place_taken(f, root)


def space_to_copy(files: list[YFile], root: Path | None, ledger: Ledger) -> tuple[int, list[str]]:
    """The iCloud Drive space that copying `files` into `root` still takes, and the keys of the files left
    out of it as held (see _held). With `root` unknown, none is. run_drive counts one again once its
    place is free (see _with_places_freed)."""
    to_copy = [f for f in files if f.for_drive and not paths.drive_exclusion(f.local_path) and not ledger.done(f.key)]
    held = [f for f in to_copy if root and _held(f, root, ledger)]
    return sum(f.size for f in to_copy) - sum(f.size for f in held), [f.key for f in held]


def _with_places_freed(summary: dict, files: list[YFile], root: Path, ledger: Ledger) -> dict:
    """The summary, plus the files match left out of the space needed whose place is free since, as once
    the other file is moved away, or in another folder given since: this run copies them. Whatever their
    status now: one whose compare with the other file failed is still no copy while that file is there."""
    held = set(summary.get("drive_held", ()))
    freed = sum(f.size for f in files if f.key in held and not paths.drive_exclusion(f.local_path)
                and not ledger.done(f.key) and not _place_taken(f, root))
    return {**summary, "drive_bytes": summary["drive_bytes"] + freed} if freed else summary


# Why a file status lists in not-uploaded.csv. Each also reads as a heading for a count of them
NEVER_UPLOADED = "never uploaded by iCloud"
NOT_UPLOADED_YET = "not uploaded yet"
UPLOAD_FAILED = "upload failed"  # followed by iCloud's error
NOT_THERE = "not where it was copied"
COPIED_STATUSES = ("copied", "exists")


def _flag(path: Path, key: str):
    """One of macOS's flags for a file, such as NSURLUbiquitousItemIsUploadedKey. Reading it downloads nothing."""
    from Foundation import NSURL

    ok, value, _ = NSURL.fileURLWithPath_(str(path)).getResourceValue_forKey_error_(None, key, None)
    return value if ok else None


def upload_problem(path: Path) -> str | None:
    """Why iCloud doesn't have this file or folder in iCloud Drive yet, or None once it has uploaded it.
    iCloud never uploads some files, such as those in a *.nosync folder, and in real runs it kept a
    Thumbs.db on the Mac only, with no error."""
    if _flag(path, "NSURLUbiquitousItemIsUploadedKey"):
        return None
    if not _flag(path, "NSURLIsUbiquitousItemKey") or _flag(path, "NSURLUbiquitousItemIsExcludedFromSyncKey"):
        return NEVER_UPLOADED
    if error := _flag(path, "NSURLUbiquitousItemUploadingErrorKey"):
        return f"{UPLOAD_FAILED}: {error.localizedDescription()}"
    return NOT_UPLOADED_YET


def _package_of(place: Path, root: Path) -> Path | None:
    """The outermost package folder in `root` holding `place`, such as Trip.rtfd: iCloud uploads a package
    as one item, so the files inside never read as uploaded."""
    for folder in reversed(place.relative_to(root).parents[:-1]):  # from the top, without root itself
        if _flag(root / folder, "NSURLIsPackageKey"):
            return root / folder
    return None


def not_uploaded(files: list[YFile], root: Path, ledger: Ledger) -> list[tuple[YFile, str]]:
    """Sync-excluded files and files drive copied or found in `root` that iCloud may not have, with why.
    One no longer there is NOT_THERE: renamed or moved in iCloud Drive, or copied into a folder given before."""
    found = []
    for f in files:
        if not f.for_drive:
            continue
        if why := paths.drive_exclusion(f.local_path):
            found.append((f, why))
            continue
        if ledger.status(f.key) not in COPIED_STATUSES:
            continue
        place = root / f.local_path
        if not place.is_file():
            why = NOT_THERE
        elif (why := upload_problem(place)) and (package := _package_of(place, root)):
            why = upload_problem(package)  # looked up only for a file not uploaded: the rest cost nothing more
        if why:
            found.append((f, why))
    return found


def _drive_folders(files: list[YFile], root: Path) -> list[Path]:
    """The folders in `root` that `files` go to, each once: the Mac's disk ignores letter case, so
    Yandex's Docs and docs are one folder there. One not made yet, or unreadable, is left out."""
    found = {}
    for folder in sorted({root / Path(f.local_path).parent for f in files if f.for_drive}):
        try:
            st = folder.stat()
        except OSError:
            continue
        found.setdefault((st.st_dev, st.st_ino), folder)
    return list(found.values())


def report_staging_leftovers(out: Path, files: list[YFile], root: Path) -> None:
    """List possible leftovers from cross-volume copies (see _place) in the current destination folders.
    Only listed: a file of another app could have such a name, so the user decides what to do with them."""
    leftovers = sorted(part.relative_to(root)
                       for folder in _drive_folders(files, root) for part in folder.glob(".*.part")
                       if re.fullmatch(r"\.[0-9a-f]{32}\.part", part.name) and part.is_file(follow_symlinks=False))
    report = out / "drive/staging-leftovers.csv"
    if not leftovers and not report.exists():
        return
    report.parent.mkdir(parents=True, exist_ok=True)
    tmp = report.with_suffix(".tmp")
    with tmp.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        writer.writerow(["relative_path"])
        writer.writerows([path] for path in leftovers)
    os.replace(tmp, report)
    if leftovers:
        print(f"iCloud Drive: {len(leftovers)} possible incomplete copies listed in {report}. "
              "Check the list after any active drive run ends.")


class DriveFolderError(Exception):
    pass


def folder_name_problem(name: str) -> str | None:
    """Why `name` can't be this account's folder in iCloud Drive, or None. It must be one folder right in
    iCloud Drive: run_drive tells whether iCloud Drive is on by the folder it is in. A space at either end,
    or a character that shows as nothing, looks like none, so one run typed without it would copy into
    another folder. And iCloud keeps a folder named *.nosync on this Mac only."""
    if name in ("", ".", "..") or "/" in name or name != name.strip() or not name.isprintable():
        return "is not one folder name, such as 'Yandex Disk 2'"
    if name.casefold().endswith(".nosync"):
        return "ends in .nosync, so iCloud would never upload what is in it"
    return None


def _same_folder(a: str, b: str) -> bool:
    """The Mac's disk ignores letter case and how letters such as й are encoded."""
    return unicodedata.normalize("NFC", a).casefold() == unicodedata.normalize("NFC", b).casefold()


def _remembered_folder(out: Path) -> str | None:
    """Checked like a given one: an empty file, left by a power loss, would mean the top of iCloud Drive."""
    path = out / "drive/folder.txt"
    if not path.exists():
        return None
    advice = ("Write there the name of this account's folder in iCloud Drive, such as Yandex Disk 2, "
              "or give it with ./ydisk drive --apply --drive-folder, then run this again.")
    try:
        name = path.read_text(encoding="utf-8-sig").removesuffix("\n")  # an editor may have added a BOM
    except UnicodeDecodeError as e:
        raise DriveFolderError(f"{path} is not saved as UTF-8 text. {advice}") from e
    if problem := folder_name_problem(name):
        raise DriveFolderError(f"{path} holds {name!r}, which {problem}. {advice}")
    return name


def drive_folder(out: Path, given: str | None) -> str:
    """The folder in iCloud Drive this account copies into: the one given, else the one remembered (see
    _remember_folder). Given, a damaged remembered one doesn't matter: the run replaces it."""
    return given or _remembered_folder(out) or paths.DRIVE_FOLDER


def _remember_folder(out: Path, folder: str, ledger: Ledger) -> None:
    """Remembers the folder a run with --apply is given, so one run without it can't put this account's
    files in another account's folder. Only once the run is sure to start: a refused one changes nothing."""
    try:
        current = _remembered_folder(out) or paths.DRIVE_FOLDER
    except DriveFolderError:
        current = None  # what it held can't tell where the files already copied are
    if current is not None and _same_folder(current, folder):
        return
    done = ledger.counts()
    if current is not None and (copied := done["copied"] + done["exists"]):
        print(f"{copied} files already copied stay in iCloud Drive/{current}, and they are not copied again. "
              f"From now on files are copied into iCloud Drive/{folder}.", file=sys.stderr)
    remembered = out / "drive/folder.txt"
    remembered.parent.mkdir(parents=True, exist_ok=True)
    tmp = remembered.with_name(remembered.name + ".tmp")
    tmp.write_text(folder + "\n", encoding="utf-8")
    os.replace(tmp, remembered)


def _tmp_folder(out: Path) -> Path:
    """Downloads go here, outside iCloud Drive, so a half-written file never lands (or syncs) there."""
    return out / "drive/tmp"


def _copy_one(out: Path, f: YFile, root: Path, client, ledger: Ledger, tmp: Path) -> None:
    """Downloads to `tmp`, which the caller clears (see _Room.give_back)."""
    dest = root / f.local_path
    try:
        md5 = client.checksum(f)  # the listing's, else asked for: an empty one would match no file
        if dest.exists() or _in_the_way(root, dest):
            _settle_existing(out, f, root, dest, md5, ledger)
            return
        tmp.parent.mkdir(parents=True, exist_ok=True)
        client.download(f, tmp)
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            _place(tmp, dest)
            ledger.record(f.key, "copied")
        except (FileExistsError, NotADirectoryError):  # since looked at, by another file of this run
            _settle_existing(out, f, root, dest, md5, ledger)
    except Exception as e:  # one bad file must not stop the others
        ledger.record(f.key, "failed", str(e))


def _room_needed(f: YFile, root: Path) -> int:
    """The disk space copying `f` takes: its download, or, with another file in its place, what iCloud
    would bring back onto the Mac to compare that file. One it moved off the Mac keeps its size, but no blocks."""
    try:
        there = (root / f.local_path).stat()
    except NotADirectoryError:  # a file where a folder on its path goes: nothing to compare
        return 0
    except OSError:  # nothing there, or what _copy_one reports
        return f.size
    if stat.S_ISDIR(there.st_mode):
        return 0
    return max(0, there.st_size - there.st_blocks * 512)


class _Room:
    """The free space the download threads share. A file takes the room it needs (see _room_needed)
    before it starts and gives it back once done, when the disk's free space shows it. What the running
    downloads have written so far (`downloaded()`) shows there already, so only the rest of them is still
    to come. With separate disks, the destination needs room for each whole file in flight. A file
    that doesn't fit is left for a later run, and a smaller one after it may still start."""

    def __init__(self, free, downloaded, destination_free=None):
        self._free, self._downloaded = free, downloaded
        self._destination_free = destination_free
        self._taken, self._lock = 0, threading.Lock()
        self.left = 0  # files that didn't fit
        self.short_at: int | None = None  # the free space when a file first didn't fit

    def take(self, size: int) -> bool:
        with self._lock:
            still_to_write = max(0, self._taken - self._downloaded())
            free = self._free()
            available = free - still_to_write
            if self._destination_free is not None:
                destination_free = self._destination_free()
                if destination_free - self._taken < available:
                    free, available = destination_free, destination_free - self._taken
            if available - size < space.SAFETY_MARGIN:
                self.left += 1
                self.short_at = free if self.short_at is None else self.short_at
                return False
            self._taken += size
            return True

    def give_back(self, size: int, download: Path) -> None:
        """Its download leaves the folder at the same moment: in between, the free space would count the
        file twice, placed in iCloud Drive and still to come."""
        with self._lock:
            self._taken -= size
            download.unlink(missing_ok=True)


def _bytes_in(folder: Path) -> int:
    """What the running downloads have written so far: they all write into this folder."""
    try:
        entries = list(os.scandir(folder))
    except FileNotFoundError:
        return 0
    total = 0
    for entry in entries:
        try:
            total += entry.stat().st_size
        except FileNotFoundError:  # a download that just finished and was cleared
            pass
    return total


def _same_disk(a: Path, b: Path) -> bool:
    return a.stat().st_dev == b.stat().st_dev


def _copy_all(out: Path, pending: list[YFile], root: Path, client, ledger: Ledger, disk_free) -> None:
    """Each file starts as soon as a download is free: at Yandex's slowest one large file takes hours.
    iCloud Drive keeps files on the Mac until uploaded, and deleting them would delete them from
    iCloud, so a file starts only while the disks keep their reserve with it."""
    tmp = _tmp_folder(out)
    tmp.mkdir(parents=True, exist_ok=True)
    if _same_disk(tmp, root.parent):  # root itself may not exist yet
        room = _Room(lambda: space.least_free(disk_free, out, root.parent), lambda: _bytes_in(tmp))
    else:
        room = _Room(lambda: disk_free(out)[1], lambda: _bytes_in(tmp), lambda: disk_free(root.parent)[1])

    def copy(numbered: tuple[int, YFile]) -> None:
        n, f = numbered
        needed = _room_needed(f, root)
        if needed and not room.take(needed):
            return
        download = tmp / uuid.uuid4().hex
        try:
            if n % PROGRESS_EVERY == 0:
                print(f"Copying, {len(pending) - n} files left")
            _copy_one(out, f, root, client, ledger, download)
        finally:
            room.give_back(needed, download)

    try:
        list(run_parallel(copy, enumerate(pending), DOWNLOAD_WORKERS, on_stop=client.stop_downloads))
    finally:
        if room.left:
            print(space.space_stop_message(room.short_at, room.left))


def run_drive(out: Path, apply: bool, client, ledger: Ledger, root: Path | None = None,
              limit: int | None = None, disk_free=space.disk_free, remember: str | None = None) -> int:
    """`remember`: the folder --drive-folder gave, `root`'s name, remembered once copying starts."""
    root = root or paths.ICLOUD_DRIVE / paths.DRIVE_FOLDER
    if not root.parent.is_dir():
        print("iCloud Drive is not turned on for this Mac.", file=sys.stderr)
        return 1
    if not (out / "yandex/files.csv").exists():
        print("No file list yet. Run ./ydisk list first.", file=sys.stderr)
        return 1
    files = [f for f in read_files_csv(out / "yandex/files.csv") if f.for_drive]
    excluded = {f.key: why for f in files if (why := paths.drive_exclusion(f.local_path))}
    pending = [f for f in files if f.key not in excluded and not ledger.done(f.key)
               and not _known_conflict(f, root, ledger)]
    pending = pending[:limit]
    rc = 0
    if not apply:
        print(f"{len(pending)} files to copy to {root} ({space.human(sum(f.size for f in pending))}).")
        print("Nothing was changed. Run with --apply to copy.")
    else:
        summary = _with_places_freed(with_review(load_summary(out), out, ledger), files, root, ledger)
        if refusal := space.icloud_refusal(summary):
            print(refusal, file=sys.stderr)
            return 1
        if remember:
            _remember_folder(out, remember, ledger)
        for key, why in excluded.items():
            if not ledger.done(key) and ledger.status(key) != "excluded":
                ledger.record(key, "excluded", why)
        # A run killed midway, or a power loss, leaves its downloads, which the space check would count
        shutil.rmtree(_tmp_folder(out), ignore_errors=True)
        try:
            _copy_all(out, pending, root, client, ledger, disk_free)
        except KeyboardInterrupt:
            print("Stopped. Run again to continue.")
            rc = 130
    print(end_of_run(out, ledger))
    return rc
