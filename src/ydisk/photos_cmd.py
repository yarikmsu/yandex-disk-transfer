"""ydisk photos: bring the camera files Photos doesn't have yet into it, batch by batch."""

import os
import shutil
import sys
from collections import defaultdict
from datetime import datetime, timezone
from functools import partial
from pathlib import Path

from ydisk import choices, dating, space, zone
from ydisk.parallel import run_parallel
from ydisk.inventory import YFile, avi_capture, read_files_csv
from ydisk.report import current_matches, end_of_run, load_summary, with_review
from ydisk.state import DOWNLOAD_FAILED, IMPORTING, OLDER_IMPORT_FILED, Ledger

MAX_UPLOAD_BACKLOG = 1000
DOWNLOAD_WORKERS = 6
IMPORT_CHUNK = 50
SECOND_PASS = ("undated", "dateless", "unplayable")
IMPORT_FAILED = "osxphotos import failed"
NOT_FOUND_AFTER_IMPORT = "not found in Photos after import"
# Photos' "Copy items to the Photos library" is off: its item points at the download, deleted with the batch,
# and isn't in iCloud. Such an item doesn't count as having the file, whether imported or osxphotos's duplicate
LINKED_ONLY = "Photos only links to the download instead of storing a copy"
LINKED_NOTE = ("Photos did not store {} files: it only links to their downloads, which ydisk has deleted, so they "
               "are not in iCloud. In Photos → Settings → General, under Importing, turn on Copy items to the "
               "Photos library if it is off, then run the same command again.")
IMPORT_FAILURES = (IMPORT_FAILED, NOT_FOUND_AFTER_IMPORT, LINKED_ONLY)
MAY_BE_IN_PHOTOS = "an import that stopped may have put it in Photos; "
DELETED_BEFORE_FILING = "deleted in Photos before it was added to its albums; the next run imports it again"
# ffmpeg read the whole download and refused it: downloading it again would only fail again
CONVERSION_FAILED = "converting it to MP4 failed: "


class PhotosOnlyLinks(RuntimeError):
    """Photos kept only a link to a file it just imported: the setting holds for every file, so each later
    import would leave one more item without its file in Photos."""


def _own_capture(path: Path, f: YFile) -> datetime | None:
    """Naive local capture time from the name or Yandex's capture date, or from an AVI's IDIT chunk."""
    return f.shown_time or (avi_capture(path) if path.suffix.lower() == ".avi" else None)


def _date_by_capture(path: Path, f: YFile) -> None:
    """Photos dates a file with no date it can read (screenshots, edited copies, old cameras' AVIs)
    by the file's own date, which would otherwise be the download time."""
    if shown := _own_capture(path, f):
        stamp = shown.timestamp()  # naive, so in this Mac's time zone: Photos shows it unchanged
        os.utime(path, (stamp, stamp))


def _download_all(client, batch: list[YFile], batch_dir: Path, ledger: Ledger) -> dict[Path, YFile]:
    """Downloads in parallel; each file gets its own folder so its name reaches Photos unchanged."""
    targets = {}
    for n, f in enumerate(batch):
        folder = batch_dir / str(n)
        folder.mkdir(parents=True, exist_ok=True)
        targets[folder / f.path.rsplit("/", 1)[-1]] = f

    def fetch(item):
        dest, f = item
        try:
            client.download(f, dest)
            _date_by_capture(dest, f)
            return dest, f, None
        except Exception as e:  # one bad file must not throw away the rest of the batch
            return dest, f, str(e)

    downloaded = {}
    for dest, f, error in run_parallel(fetch, targets.items(), DOWNLOAD_WORKERS, on_stop=client.stop_downloads):
        if error:
            # The last row shows why it failed, and keeps that an earlier import may have put it in Photos.
            # A file of the second pass waits for it again, as the first pass can't date it, and its row
            # says the download failed: the end message counts it as failed, not by its status
            status = ledger.status(f.key)
            if waits := status in SECOND_PASS:
                error = DOWNLOAD_FAILED + error
            ledger.record(f.key, status if waits else "failed",
                          MAY_BE_IN_PHOTOS + error if _import_may_have_run(f.key, ledger) else error)
        else:
            downloaded[dest] = f
    return downloaded


def _import_may_have_run(key: str, ledger: Ledger) -> bool:
    """Whether Photos may hold this file from an earlier run that stopped before recording it."""
    status, detail = ledger.status(key), ledger.detail(key)
    if status == IMPORTING:
        return True
    if status in SECOND_PASS:
        return detail.startswith(MAY_BE_IN_PHOTOS)
    return status == "failed" and detail.startswith((*IMPORT_FAILURES, MAY_BE_IN_PHOTOS))


def _record_identical(f: YFile, uuid: str, how: str, ran_before: bool, ledger: Ledger) -> None:
    """The library has this file. If an earlier import may have put it there, it never reached its
    albums, so it is filed like any other import; otherwise it is an older photo, left where it is."""
    if ran_before:
        ledger.record(f.key, "unfiled", uuid)
    else:
        ledger.record(f.key, "identical", how)


def _import_chunk(out: Path, chunk: dict[Path, YFile], album: str | None, lib, ledger: Ledger,
                  attempt_fingerprints: dict[str, str], linked: set[str], *, skip_dups: bool) -> None:
    """Adds to `linked` the keys of files Photos only links to (see LINKED_ONLY), and raises PhotosOnlyLinks
    if one of them was imported just now."""
    report = out / "photos/reports" / f"batch-{datetime.now():%Y%m%d-%H%M%S-%f}.json"
    report.parent.mkdir(parents=True, exist_ok=True)
    ran_before = {f.key for f in chunk.values() if _import_may_have_run(f.key, ledger)}
    for f in chunk.values():  # first, so that being stopped at any point below leaves a trace
        ledger.record(f.key, IMPORTING, attempt_fingerprints.get(f.key, ""))
    try:
        results = lib.import_files(list(chunk), report, skip_dups=skip_dups)
    except Exception as e:
        first_line = (str(e).splitlines() or [""])[0]
        detail = first_line if first_line.startswith(IMPORT_FAILED) else f"{IMPORT_FAILED}: {first_line}"
        for f in chunk.values():
            ledger.record(f.key, "failed", detail)
        return
    # Both kinds must be the owner's own: osxphotos can also call a shared item the duplicate
    known = [r.uuid for r in results.values() if r.status in ("imported", "duplicate")]
    confirmed = lib.existing_uuids(known) if known else set()
    unstored = [uuid for uuid in known if uuid not in confirmed]
    links = lib.referenced_uuids(unstored) if unstored else set()
    imported = []
    for path, f in chunk.items():
        result = results[path]
        if result.uuid in links:
            ledger.record(f.key, "failed", LINKED_ONLY)
            linked.add(f.key)
        elif result.status == "duplicate" and result.uuid in confirmed:
            _record_identical(f, result.uuid, f"osxphotos duplicate of {result.uuid}", f.key in ran_before, ledger)
        elif result.status == "duplicate":
            ledger.record(f.key, "failed", f"osxphotos skipped it as a duplicate of {result.uuid}, which is not stored in your library")
        elif result.status == "imported" and result.uuid in confirmed:
            # Unfiled until it is in its albums: stopped anywhere from here on, the next run only files it
            ledger.record(f.key, "unfiled", result.uuid)
            imported.append((f.key, result.uuid))
        else:
            ledger.record(f.key, "failed", NOT_FOUND_AFTER_IMPORT)
    if imported:
        lib.add_to_albums([uuid for _, uuid in imported], album)
        for key, uuid in imported:
            ledger.record(key, "imported", uuid)
    # osxphotos's duplicate may be a link an earlier run left; a new import as a link shows the setting is off now
    if any(r.status == "imported" and r.uuid in links for r in results.values()):
        raise PhotosOnlyLinks("Stopped: Photos would only link to the other files too.")


def _matches(out: Path, files: list[YFile] | None = None) -> list[dict]:
    """The last match's verdicts that still hold (see report.current_matches); `files`: the listed ones."""
    return current_matches(out, read_files_csv(out / "yandex/files.csv") if files is None else files)


def _unfiled_found_by_match(out: Path, ledger: Ledger) -> None:
    """Marks unfiled a file that an import that stopped may have put in Photos, once a later `match`
    found it there: it is no longer new, so no import would put it in its albums."""
    for m in _matches(out):
        if m["status"] == "identical" and m["lib_uuid"] and _import_may_have_run(m["key"], ledger):
            ledger.record(m["key"], "unfiled", m["lib_uuid"])


def _file_unfiled(out: Path, lib, ledger: Ledger) -> None:
    """Adds photos imported on a run that stopped before adding them to their albums. One deleted in
    Photos since can't be added, and would stop every run, so it goes back to the files to import."""
    if not (unfiled := ledger.details("unfiled")):
        return
    files = {f.key: f for f in read_files_csv(out / "yandex/files.csv")}
    unfiled = {key: uuid for key, uuid in unfiled.items() if key in files}
    in_library = lib.existing_uuids(list(unfiled.values())) if unfiled else set()
    by_album = defaultdict(list)
    for key, uuid in unfiled.items():
        if uuid in in_library:
            by_album[files[key].album].append((key, uuid))
        else:
            ledger.record(key, "failed", DELETED_BEFORE_FILING)
    for album, items in by_album.items():
        lib.open_photos()
        lib.add_to_albums([uuid for _, uuid in items], album)
        for key, uuid in items:
            ledger.record(key, "imported", uuid)


def _file_older_imports(out: Path, lib, ledger: Ledger, fingerprints: dict[str, str]) -> None:
    """Adds to its albums the version of a changed file that a stopped import may have put in Photos,
    found by the fingerprint saved when it was handed over. Its new version is imported as usual."""
    if not (older := ledger.older_imports()):
        return
    files = {f.key: f for f in read_files_csv(out / "yandex/files.csv") if not f.for_drive}
    by_album = defaultdict(list)
    for key, fingerprint in older:
        if key in files and (uuid := fingerprints.get(fingerprint)):
            by_album[files[key].album].append((key, fingerprint, uuid))
    for album, items in by_album.items():
        lib.open_photos()
        lib.add_to_albums(list(dict.fromkeys(uuid for _, _, uuid in items)), album)
        for key, fingerprint, _ in items:
            ledger.record(key, OLDER_IMPORT_FILED, fingerprint)


def _undated(path: Path, f: YFile, lib) -> bool:
    """Photos would date it by the download: no date in its name, nor one inside the file."""
    if _own_capture(path, f):
        return False
    return not lib.has_capture_date(path)


def _dated_near(f: YFile, taken, ledger: Ledger) -> datetime | None:
    """`taken(f)`, or None, recorded as dateless: Photos would show it under the import day."""
    if when := taken(f):
        return when
    ledger.record(f.key, "dateless", "no date inside, in its folder's name, or on the photos next to it")
    return None


def _importable(path: Path, f: YFile, lib, ledger: Ledger, taken=None, convert=None) -> Path | None:
    """What to give Photos for a download: itself, or an MP4 made from a video macOS can't play.
    None, recorded in the ledger, if Photos would take nothing, or the file has no date and waits for
    the second pass, where `taken(f)` dates it by the photos next to it, or nothing dates it there either."""
    if f.kind == "video" and not lib.playable(path):
        own = _own_capture(path, f)
        if not (convert and (own or taken)):  # one with no date of its own waits for the second pass
            ledger.record(f.key, "unplayable", "macOS can't play this video, so Photos won't import it")
            return None
        when = own.astimezone(timezone.utc).replace(tzinfo=None) if own else _dated_near(f, taken, ledger)
        if when is None:
            return None
        # A folder of its own: clip.MP4 → clip.mp4 would overwrite the download on a case-insensitive disk
        mp4 = path.parent / "mp4" / path.with_suffix(".mp4").name
        mp4.parent.mkdir(exist_ok=True)
        try:
            convert(path, mp4, when)
        except RuntimeError as e:  # ffmpeg can't convert this video
            ledger.record(f.key, "unplayable", f"{CONVERSION_FAILED}{e}")
            return None
        except OSError as e:  # the Mac stopped it, e.g. a full disk: tried again on the next run
            ledger.record(f.key, "unplayable", str(e))
            return None
        return mp4
    if _undated(path, f, lib):
        if not taken:
            ledger.record(f.key, "undated", "no capture date inside; waits for the photos next to it")
            return None
        if (when := _dated_near(f, taken, ledger)) is None:
            return None
        stamp = when.replace(tzinfo=timezone.utc).timestamp()
        os.utime(path, (stamp, stamp))
    return path


def _placed_in_this_macs_zone(to_import: list[tuple[Path, YFile]], lib, zones: dating.Zones) -> dict[str, int]:
    """The photos Photos will place in this Mac's zone, though a photo taken within a day of them was in
    another (see zone): key → that zone's offset. Those of this batch count too, a phone's HEIC among them:
    taken together on a trip, they come in together."""
    taken = {f.key: lib.read_taken(path) for path, f in to_import if f.kind == "photo"}
    for t in taken.values():
        if t.local and t.offset is not None:
            zones.add(t.local, t.offset)
    placed = {}
    for key, t in taken.items():
        if t.local and t.offset is None and not t.located:
            near = zones.offset_near(t.local)
            if near is not None and near != zone.mac_offset(t.local):
                placed[key] = near
    return placed


def _import_batch(out: Path, downloaded: dict[Path, YFile], lib, fingerprints: dict[str, str], ledger: Ledger,
                  zones: dating.Zones, reviewed_imports: set[str], linked: set[str], taken=None, convert=None) -> None:
    groups = defaultdict(list)  # each chunk goes into one album and uses one duplicate rule
    attempt_fingerprints = {}
    for download, f in downloaded.items():
        ran_before = _import_may_have_run(f.key, ledger)
        if (path := _importable(download, f, lib, ledger, taken, convert)) is None:
            # Set aside for the second pass, it keeps the trace, so a copy found there is filed like an import
            if ran_before and (status := ledger.status(f.key)) in SECOND_PASS:
                ledger.record(f.key, status, MAY_BE_IN_PHOTOS + ledger.detail(f.key))
            continue
        fingerprint = lib.fingerprint_file(path)
        if uuid := fingerprints.get(fingerprint):
            _record_identical(f, uuid, "fingerprint", ran_before, ledger)
        else:
            # Photos stores fingerprints for photos. Keep the filename/size fallback for videos
            # Photos may have no fingerprint for, unless we know to import a different version, or that
            # Photos only had a link to it last time: the fallback would find that link again
            skip_dups = (f.kind == "video" and f.key not in reviewed_imports and not ledger.edited(f.key)
                         and ledger.detail(f.key) != LINKED_ONLY)
            groups[f.album, skip_dups].append((path, f))
            if fingerprint:
                attempt_fingerprints[f.key] = fingerprint
    placed = _placed_in_this_macs_zone([pair for pairs in groups.values() for pair in pairs], lib, zones)
    try:
        # Once Photos stops answering it refuses every later chunk, so stop the run instead (RuntimeError).
        # The same when it only links to the files it imports (PhotosOnlyLinks)
        for (album, skip_dups), to_import in groups.items():
            for start in range(0, len(to_import), IMPORT_CHUNK):
                lib.open_photos()
                _import_chunk(out, dict(to_import[start:start + IMPORT_CHUNK]), album, lib, ledger,
                              attempt_fingerprints, linked, skip_dups=skip_dups)
    finally:  # those imported before it stopped too
        zone.remember(out, {key: (ledger.detail(key), offset) for key, offset in placed.items()
                            if ledger.status(key) in ("unfiled", "imported")})


def _worth_downloading(f: YFile, taken, waiting, ledger: Ledger) -> bool:
    """Second pass: not while a closer photo to date it by is still to come, nor again while nothing dates it."""
    if f.shown_time:
        return True
    if waiting(f):
        return False
    return ledger.status(f.key) != "dateless" or taken(f) is not None


def _batches(out: Path, pending: list[YFile], client, lib, ledger: Ledger, disk_free,
             files: list[YFile] | None = None, convert=None,
             failed_before: frozenset[str] = frozenset(), *, reviewed_imports: set[str],
             no_room: set[YFile], linked: set[str]) -> bool:
    """Downloads and imports `pending`. Adds files that did not fit to `no_room`, and the keys of those
    Photos only links to to `linked`, even if interrupted.
    Returns whether it stopped early for the upload backlog.
    Given all `files` (the second pass), files with no date are dated by the photos next to them.
    With `convert` videos macOS can't play are converted, in the first pass only with a date of their own.
    A file waits for a photo next to it that failed for one run, not for one that failed before this run
    too (`failed_before`): some fail on every run, and it would wait forever."""
    library = lib.load_library()
    fingerprints = {item.fingerprint: item.uuid for item in library if item.fingerprint}
    if files is None:
        _file_older_imports(out, lib, ledger, fingerprints)
    zone.forget_fixed(out, library)
    zones = dating.Zones(library)
    taken = None
    if files is not None:
        neighbours = dating.Neighbours(files, library)
        taken = neighbours.taken_near
        waiting = partial(neighbours.waits_for, awaited=set(_still_new(out, ledger, files)) - failed_before)
        pending = [f for f in pending if _worth_downloading(f, taken, waiting, ledger)]
    batch_dir = out / "photos/batch"
    shutil.rmtree(batch_dir, ignore_errors=True)  # left by a killed run, it would take the room measured below
    photos_disk = lib.library_path()
    free = None
    try:
        while pending:
            backlog = lib.upload_backlog()
            free = space.least_free(disk_free, out, photos_disk)
            if backlog > MAX_UPLOAD_BACKLOG:
                print(f"Photos is still uploading {backlog} items to iCloud. Leave Photos open and run this again later.")
                return True
            if not (batch := space.next_batch(pending, free, converting=convert is not None)):
                break
            print(f"Batch of {len(batch)} files ({space.human(sum(f.size for f in batch))}), {len(pending)} left")
            in_batch = set(batch)  # a file with no room is passed over
            pending = [f for f in pending if f not in in_batch]
            try:
                downloaded = _download_all(client, batch, batch_dir, ledger)
                _import_batch(out, downloaded, lib, fingerprints, ledger, zones, reviewed_imports, linked, taken,
                              convert)
            finally:
                shutil.rmtree(batch_dir, ignore_errors=True)
    finally:
        if free is not None:
            no_room.update(f for f in pending if not space.has_room(f, free, convert is not None))
    return False


def _still_new(out: Path, ledger: Ledger, files: list[YFile]) -> list[str]:
    """Keys of the new camera files Photos doesn't have, of the listed `files`, but those left on Yandex by
    choice. Files that wait for the second pass (see _import_all), or did until they changed on Yandex, aren't
    among them, so they aren't downloaded twice and can't wait for each other."""
    ignored = choices.ignored(out)
    return [m["key"] for m in _matches(out, files)
            if m["status"] == "new" and not ledger.in_photos(m["key"]) and ledger.status(m["key"]) not in SECOND_PASS
            and ledger.status_before_change(m["key"]) not in SECOND_PASS
            and m["key"] not in ignored]


def _pending(out: Path, ledger: Ledger) -> list[YFile] | None:
    """New camera files not yet done, or None (with a message) if list and match are out of step."""
    if not (out / "photos/matches.csv").exists():
        print("No matches yet. Run ./ydisk match first.", file=sys.stderr)
        return None
    listed = read_files_csv(out / "yandex/files.csv")
    files = {f.key: f for f in listed}
    new_keys = _still_new(out, ledger, listed)
    if any(key not in files for key in new_keys):
        print("The file list changed since the last match. Run ./ydisk match again.", file=sys.stderr)
        return None
    return [files[key] for key in new_keys]


def _second_pass(out: Path, ledger: Ledger, convert) -> list[YFile]:
    """Files with no date of their own, and with `convert` videos macOS can't play that ffmpeg hasn't refused."""
    statuses = SECOND_PASS if convert else ("undated", "dateless")
    # By its current match: since it began waiting, it may have been marked a duplicate or found in the library
    files = read_files_csv(out / "yandex/files.csv")
    ignored = choices.ignored(out)
    # One that changed on Yandex while waiting is tried here, even an unplayable video without `convert`:
    # macOS may play its new version
    keys = {m["key"] for m in _matches(out, files) if m["status"] == "new"
            and (ledger.status(m["key"]) in statuses or ledger.status_before_change(m["key"]) in SECOND_PASS)
            and CONVERSION_FAILED not in ledger.detail(m["key"])  # after MAY_BE_IN_PHOTOS too
            and m["key"] not in ignored}
    return [f for f in files if f.key in keys]


def _would_follow(out: Path, ledger: Ledger, convert, lib) -> list[YFile]:
    """The second pass a run with --apply would import, if the first pass's downloads go well: a file
    waiting for a photo the first pass brings in follows it, and one nothing dates yet stays out."""
    if not (later := _second_pass(out, ledger, convert)):
        return []
    files = read_files_csv(out / "yandex/files.csv")
    neighbours = dating.Neighbours(files, lib.load_library())
    awaited = set(_still_new(out, ledger, files))

    def never_waits(f: YFile) -> bool:
        return False

    return [f for f in later if neighbours.waits_for(f, awaited)
            or _worth_downloading(f, neighbours.taken_near, never_waits, ledger)]


def _room_left(limit: int | None, first_pass: list[YFile]) -> int | None:
    """`--limit` covers both passes together."""
    return None if limit is None else limit - len(first_pass)


def _import_all(out: Path, pending: list[YFile], client, lib, ledger: Ledger, limit, disk_free, convert) -> None:
    if pending:
        lib.open_photos()
    _unfiled_found_by_match(out, ledger)
    _file_unfiled(out, lib, ledger)
    failed_before = frozenset(ledger.details("failed"))
    reviewed_imports = {m["key"] for m in _matches(out) if m["reason"] == "reviewed: import"}
    no_room, linked = set(), set()
    try:
        stopped = _batches(out, pending, client, lib, ledger, disk_free, convert=convert,
                           reviewed_imports=reviewed_imports, no_room=no_room, linked=linked)
        # They are dated by the photos next to them, so they wait until those are in Photos. Files with no
        # room don't hold them back: the second pass may have room for its smaller ones
        if not stopped and (later := _second_pass(out, ledger, convert)[:_room_left(limit, pending)]):
            _batches(out, later, client, lib, ledger, disk_free, read_files_csv(out / "yandex/files.csv"),
                     convert, failed_before, reviewed_imports=reviewed_imports, no_room=no_room, linked=linked)
        _file_unfiled(out, lib, ledger)
        for line in zone.report(out):
            print(line)
    finally:  # once for both passes, and also when either one stopped early or failed
        if linked:
            print(LINKED_NOTE.format(len(linked)))
        if no_room:
            try:  # a disk gone since, e.g. unplugged, must not hide why the run stopped
                free = space.least_free(disk_free, out, lib.library_path())
            except OSError:
                free = None
            print(space.space_stop_message(free, len(no_room)))


def run_photos(out: Path, apply: bool, client, lib, ledger: Ledger, limit: int | None = None,
               disk_free=space.disk_free, convert=None) -> int:
    """`convert(src, dest, taken)` makes an MP4 of a video macOS can't play (see video.converter);
    without it such videos stay on Yandex Disk as unplayable."""
    pending = _pending(out, ledger)
    if pending is None:
        return 1
    pending = pending[:limit]
    rc = 0
    if not apply:
        to_import = pending + _would_follow(out, ledger, convert, lib)[:_room_left(limit, pending)]
        print(f"{len(to_import)} items to import ({space.human(sum(f.size for f in to_import))}).")
        print("Nothing was changed. Run with --apply to import.")
    elif refusal := space.icloud_refusal(with_review(load_summary(out), out, ledger)):
        print(refusal, file=sys.stderr)
        return 1
    else:
        try:
            _import_all(out, pending, client, lib, ledger, limit, disk_free, convert)
        except KeyboardInterrupt:
            print("Stopped. Run again to continue.")
            rc = 130
        except RuntimeError as e:  # Photos not answering, or only linking to imports (PhotosOnlyLinks)
            print(e, file=sys.stderr)
            rc = 1
    print(end_of_run(out, ledger))
    return rc
