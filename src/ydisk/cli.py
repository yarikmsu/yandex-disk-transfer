"""Command line: ydisk check | list | match | review | photos | drive | status | photo-zones | ignore | date."""

import argparse
import csv
import json
import os
import sys
import unicodedata
from collections import Counter, defaultdict
from datetime import date as calendar_date
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ydisk import library, paths, review, video, zone
from ydisk.choices import (CHOICES_CSV, IGNORE, WHEN_FORMAT, ChoicesError, given_dates, ignored, parse_when,
                           read_choices, write_choices)
from ydisk.drive_cmd import (NOT_THERE, DriveFolderError, drive_folder, folder_name_problem, not_uploaded,
                             report_staging_leftovers, run_drive, space_to_copy)
from ydisk.inventory import (CAMERA_FOLDERS, YFile, read_files_csv, use_camera_folders, use_given_dates,
                             write_files_csv)
from ydisk.matching import ReviewFileError, cross_duplicates, match_camera, read_matches, write_matches
from ydisk.report import (NOT_UPLOADED_CSV, SummaryError, current_matches, end_of_run, load_summary,
                          save_unlimited_size, with_review)
from ydisk.photos_cmd import run_photos
from ydisk.space import human, parse_size
from ydisk.state import CHANGED, CHANGED_SINCE_MATCH, Ledger
from ydisk.yandex import YandexClient, YandexError, get_token


def make_client(env: Path) -> YandexClient:
    return YandexClient(get_token(env), env=env)


def cmd_check(args) -> int:
    problems = 0
    try:
        info = make_client(args.env).disk_info()
        login = info.get("user", {}).get("login", "unknown")
        print(f"OK   Yandex token works for account {login} "
              f"({human(info['used_space'])} of {human(info['total_space'])} used)")
        if info.get("photounlim_size"):
            print(f"NOTE {human(info['photounlim_size'])} of unlimited uploads cannot be reached by this tool (see README)")
    except YandexError as e:
        print(f"FIX  {e}")
        problems += 1
    try:
        print(f"OK   Photos library readable ({len(library.load_library())} items)")
        if (on := library.icloud_photos_on()) is None:
            print("NOTE The library is empty, so it can't show whether iCloud Photos is on. "
                  "Make sure it is: Photos → Settings → iCloud")
        elif not on:
            print("FIX  Turn on iCloud Photos: Photos → Settings → iCloud")
            problems += 1
    except Exception as e:
        print(f"FIX  Photos library not readable ({e}); give Terminal Full Disk Access in System Settings")
        problems += 1
    if paths.ICLOUD_DRIVE.is_dir():
        print("OK   iCloud Drive is on")
    else:
        print("FIX  iCloud Drive is not turned on for this Mac: System Settings → Apple Account → iCloud")
        problems += 1
    return 1 if problems else 0


def _spelled_alike(files) -> dict[str, int]:
    """Paths that more than one file has once their letters are encoded alike (NFC), with how many have it.
    ydisk knows a file by that spelling, and the Mac can't keep two such names in one folder either."""
    counts = Counter(f.local_path for f in files)
    return {path: n for path, n in counts.items() if n > 1}


def _mark_changed(out: Path, files) -> None:
    """Before the new list replaces the old one, which holds the checksums of what was brought over.
    Stopped in between, the next list compares the same two lists again."""
    files_csv = out / "yandex/files.csv"
    if not files_csv.exists():
        return
    try:
        before = {f.key: f.md5 for f in read_files_csv(files_csv)}
    except Exception as e:  # e.g. edited by hand, whatever is wrong with it: list is what rebuilds it
        print(f"Could not read the previous file list {files_csv} ({e!r}), so ydisk can't tell which files changed "
              f"on Yandex Disk after they were brought over. The new list replaces it.", file=sys.stderr)
        return
    if changed := Ledger(out / "state.csv").mark_changed(before, {f.key: f.md5 for f in files}):
        print(f"{len(changed)} files changed on Yandex Disk after they were brought over, so iCloud has an older "
              f"version; {out / 'state.csv'} lists them as changed. Run match, photos and drive again. drive never "
              f"overwrites a file, so it lists those in iCloud Drive in {out / 'drive/conflicts.csv'}.")


def cmd_list(args) -> int:
    try:
        client = make_client(args.env)
        unlimited = client.disk_info().get("photounlim_size", 0)
        files = list(client.list_area("disk"))
    except YandexError as e:
        print(f"{e}\nNothing was written; the previous list is unchanged.", file=sys.stderr)
        return 1
    if alike := _spelled_alike(files):
        print("These names are on Yandex Disk more than once, with their letters encoded differently "
              "(such as ё written as е plus a mark). They look the same, so ydisk can't tell them apart:", file=sys.stderr)
        for path, n in sorted(alike.items()):
            print(f"  {path} ({n} files)", file=sys.stderr)
        print("Rename all but one of each on Yandex Disk, then run ./ydisk list again.\n"
              "Nothing was written; the previous list is unchanged.", file=sys.stderr)
        return 1
    _mark_changed(args.out, files)
    write_files_csv(args.out / "yandex/files.csv", files)
    save_unlimited_size(args.out, unlimited)
    totals = defaultdict(lambda: [0, 0])
    for f in files:
        top = f.path.split("/", 1)[0] if "/" in f.path else "(top level)"
        totals[top][0] += 1
        totals[top][1] += f.size
    for top, (count, size) in sorted(totals.items(), key=lambda kv: -kv[1][1]):
        print(f"{human(size):>9}  {count:>6} files  {top}")
    print(f"{human(sum(f.size for f in files)):>9}  {len(files):>6} files  in total")
    return 0


def _write_summary(out: Path, summary: dict) -> None:
    """Whole or not at all: every command reads it first, so a cut-off one would stop them all."""
    path = out / "summary.json"
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(summary, indent=2))
    os.replace(tmp, path)


def _write_cross_duplicates(out: Path, files) -> None:
    with (out / "cross_duplicates.csv").open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["camera", "other"])
        writer.writerows((cam.key, other.key) for cam, other in cross_duplicates(files))


def _camera_folders(args, files) -> list[str] | None:
    """The extra camera folders remembered from the last match, and any given now; None if one given
    doesn't exist. Given ones add to the remembered: one left out would quietly go to iCloud Drive as files."""
    remembered = load_summary(args.out).get("camera_folders", [])
    if args.camera_folder is None:
        return remembered
    tops = {f.local_path.split("/", 1)[0] for f in files}
    names = [unicodedata.normalize("NFC", name) for name in args.camera_folder]  # spelled as local_path is
    if missing := [name for name in names if name not in tops]:
        print(f"No top-level folder {', '.join(missing)} on Yandex Disk; check the spelling (case matters).", file=sys.stderr)
        return None
    return list(dict.fromkeys(remembered + names))


def _icloud_free_now(given: int | None, previous: dict, ledger: Ledger) -> dict:
    """Free iCloud space for the summary. A remembered figure holds only until more files reach iCloud:
    the space needed leaves those files out, so comparing it with the old figure would hide what they took."""
    arrived = ledger.arrived()
    if given is not None:
        return {"icloud_free": given, "arrived_when_measured": arrived}
    if previous.get("arrived_when_measured", 0) == arrived:
        return {"icloud_free": previous.get("icloud_free"), "arrived_when_measured": arrived}
    return {"icloud_free": None, "arrived_when_measured": arrived}


def _drive_root(out: Path) -> Path | None:
    """The folder drive copies into, for the iCloud space it still needs; None if folder.txt is damaged.
    That doesn't stop match: drive --drive-folder, which mends it, may need the free iCloud space match saves."""
    try:
        return paths.ICLOUD_DRIVE / drive_folder(out, None)
    except DriveFolderError as e:
        print(f"{e} Until then, every file not copied yet counts in the iCloud space needed.", file=sys.stderr)
        return None


def _mark_edited_since_match(out: Path, camera, ledger: Ledger) -> None:
    """Records as changed a camera file whose checksum is not the one the last match compared. list marks
    only the files brought over, but one that match found in Photos has its older version there too."""
    compared = {row["key"]: row.get("md5") for row in read_matches(out)}
    for f in camera:
        if (f.md5 and compared.get(f.key) and compared[f.key] != f.md5
                and (not ledger.edited(f.key) or ledger.has_import_fingerprint(f.key))):
            ledger.record(f.key, CHANGED, CHANGED_SINCE_MATCH)


def cmd_match(args) -> int:
    files_csv = args.out / "yandex/files.csv"
    if not files_csv.exists():
        print("No file list yet. Run ./ydisk list first.", file=sys.stderr)
        return 1
    try:
        given_free = parse_size(args.icloud_free) if args.icloud_free else None
    except ValueError as e:
        print(e, file=sys.stderr)
        return 1
    files = read_files_csv(files_csv)
    if (camera_folders := _camera_folders(args, files)) is None:
        return 1
    use_camera_folders(camera_folders)
    ledger = Ledger(args.out / "state.csv")  # what is already in iCloud no longer needs room there
    camera = [f for f in files if f.is_camera]
    # Drive files keep their copy or conflict history from list and drive.
    _mark_edited_since_match(args.out, (f for f in camera if not f.for_drive), ledger)
    in_photos = {f.key for f in camera if ledger.in_photos(f.key)}
    edited = {f.key for f in camera if ledger.edited(f.key)}
    matches = match_camera(camera, library.load_library(), in_photos, edited)
    drive_bytes, drive_held = space_to_copy(files, _drive_root(args.out), ledger)
    summary = {
        "photos_new_bytes": sum(m.file.size for m in matches if m.status == "new" and not ledger.in_photos(m.file.key)),
        "drive_bytes": drive_bytes,
        **_icloud_free_now(given_free, load_summary(args.out), ledger),
        "counts": dict(Counter(m.status for m in matches)),
        "camera_folders": camera_folders,
        # Files marked import later count against icloud_free unless they were already in it (see with_review)
        "uncertain_in_photos": [m.file.key for m in matches if m.status == "uncertain" and ledger.in_photos(m.file.key)],
        "drive_held": drive_held,  # left out of drive_bytes until their place is free (see run_drive)
    }
    # Only now: one that stops midway leaves the last match's files, which go together, as they were
    write_matches(args.out / "photos", matches)
    _write_cross_duplicates(args.out, files)
    _write_summary(args.out, summary)
    _print_match_summary(args.out, with_review(summary, args.out, ledger))
    return 0


def _print_match_summary(out: Path, summary: dict) -> None:
    print(f"Camera folders: {', '.join(CAMERA_FOLDERS + tuple(summary['camera_folders']))}")
    for status, count in sorted(summary["counts"].items()):
        print(f"{count:>7}  {status}")
    needed = summary["photos_new_bytes"] + summary["drive_bytes"]
    print(f"To add: {human(summary['photos_new_bytes'])} to Photos, {human(summary['drive_bytes'])} to iCloud Drive")
    free = summary["icloud_free"]
    if free is None:
        print("iCloud space unknown: run again with --icloud-free <free space>, e.g. --icloud-free 1.5T")
    elif needed <= free:
        print(f"It fits: {human(free)} free in iCloud")
    else:
        print(f"It does not fit: {human(needed - free)} short in iCloud")
    print(f"Run ./ydisk review to decide about the uncertain files ({out / 'photos/uncertain.csv'}) before importing.")


def _check_uploads(out: Path, files, ledger: Ledger, left: set[str]) -> tuple[int | None, int]:
    """Count copied files waiting for upload and files missing from their destination. Those and paths that
    iCloud excludes are listed in not-uploaded.csv, but not `left`, which iCloud lacks on purpose. The first
    count is None when status can't check it."""
    path = out / NOT_UPLOADED_CSV
    try:
        root = paths.ICLOUD_DRIVE / drive_folder(out, None)
    except DriveFolderError as e:
        print(f"{e} Until then, status can't check what iCloud has uploaded.", file=sys.stderr)
        path.unlink(missing_ok=True)  # what it lists may be out of date
        return None, 0
    found = not_uploaded([f for f in files if f.key not in left], root, ledger)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("w", newline="", encoding="utf-8") as fh:  # rewritten, so none is left from an earlier status
        writer = csv.writer(fh)
        writer.writerow(["key", "why"])
        writer.writerows((f.key, why) for f, why in found)
    os.replace(tmp, path)
    report_staging_leftovers(out, files, root)
    kinds = Counter(why.partition(": ")[0] for _, why in found)  # upload errors count as one kind
    for kind, n in kinds.most_common():
        label = "files" if kind == paths.SYNC_EXCLUDED else "copied files"
        print(f"iCloud Drive: {n} {label}: {kind}")
    return len(found) - kinds[NOT_THERE] - kinds[paths.SYNC_EXCLUDED], kinds[NOT_THERE]


def cmd_status(args) -> int:
    files_csv = args.out / "yandex/files.csv"
    if not files_csv.exists():
        print("Nothing to report yet. Run ./ydisk list first.", file=sys.stderr)
        return 1
    files = {f.key: f for f in read_files_csv(files_csv)}
    ledger = Ledger(args.out / "state.csv")
    chosen = ignored(args.out)
    excluded = {f.key for f in files.values() if f.for_drive and paths.drive_exclusion(f.local_path)}
    left = excluded & chosen  # left on Yandex Disk by choice: counted as ignored only
    counts = ledger.counts(key for key in files if key not in chosen and key not in excluded
                           and ledger.status(key) != "excluded")
    counts["excluded"] = len(excluded - left)
    counts["ignored"] = len(chosen & files.keys())
    for status, count in sorted(counts.items()):
        if count:
            print(f"{count:>7}  {status}")
    new_keys = [r["key"] for r in current_matches(args.out, list(files.values()))
                if r["status"] == "new" and r["key"] not in chosen]
    photos_left = [files[k] for k in new_keys if k in files and not ledger.in_photos(k)]
    drive_left = [f for f in files.values() if f.for_drive and f.key not in excluded and not ledger.done(f.key)]
    print(f"Photos: {len(photos_left)} items left ({human(sum(f.size for f in photos_left))})")
    print(f"iCloud Drive: {len(drive_left)} files left ({human(sum(f.size for f in drive_left))})")
    print(end_of_run(args.out, ledger, *_check_uploads(args.out, list(files.values()), ledger, left)))
    return 0


def cmd_photo_zones(args) -> int:
    if args.start > args.end:
        print("--from must be on or before --through.", file=sys.stderr)
        return 1
    try:
        target = ZoneInfo(args.timezone)
    except (ValueError, ZoneInfoNotFoundError):
        print(f"Unknown time zone {args.timezone!r}. Use an IANA name such as Europe/Moscow.", file=sys.stderr)
        return 1
    ledger = Ledger(args.out / "state.csv")
    imported = ledger.details("imported") | ledger.details("unfiled")
    photos = []
    if imported:
        try:
            library.open_photos()
            photos = library.load_library()
        except (OSError, RuntimeError) as error:
            print(error, file=sys.stderr)
            return 1
    for line in zone.report_previous(args.out, imported, photos, args.start, args.end, target):
        print(line)
    return 0


def _key_of(text: str) -> str:
    """A path as Yandex Disk shows it, or a key as state.csv does (disk: or photounlim:); with a slash in front too."""
    text = unicodedata.normalize("NFC", text)
    area, colon, path = text.partition(":")
    if not (colon and area in ("disk", "photounlim")):
        area, path = "disk", text
    return f"{area}:{path.lstrip('/')}"


# Statuses of the last match for which photos imports another file, or none, so a choice would change nothing
IMPORTED_OTHERWISE = {"identical": "is already in Photos (the last match found it there)",
                      "duplicate-in-yandex": "is a copy of another file on Yandex Disk, which photos imports instead: "
                                             "choose for that one"}


def _camera_files(out: Path, texts: list[str], unsynced_too: bool = False) -> list[tuple[YFile, str | None]] | None:
    """The listed camera files Photos doesn't have yet that `texts` name, each with its status by the last
    match (None if listed since); None, with why, if any isn't one. `unsynced_too` takes files iCloud Drive
    won't sync as well (status None): drive never copies them, so only a choice can count them done."""
    files_csv = out / "yandex/files.csv"
    if not files_csv.exists():
        print("No file list yet. Run ./ydisk list first.", file=sys.stderr)
        return None
    files = read_files_csv(files_csv)
    listed = {f.key: f for f in files}
    statuses = {row["key"]: row["status"] for row in current_matches(out, files)}
    ledger = Ledger(out / "state.csv")
    chosen, problems = [], []
    for text in texts:
        if (f := listed.get(_key_of(text))) is None:
            problems.append(f"{text} is not in the file list. Copy its path from state.csv or Yandex Disk, such as "
                            f"Фотокамера/IMG_0001.JPG, or run ./ydisk list if it is new.")
        elif f.for_drive and unsynced_too and paths.drive_exclusion(f.local_path):
            chosen.append((f, None))
        elif f.for_drive and unsynced_too:
            problems.append(f"{text} goes to iCloud Drive, which syncs it: this is for camera files, and for "
                            f"files iCloud Drive won't sync (Thumbs.db, names ending in .nosync).")
        elif f.for_drive:
            problems.append(f"{text} goes to iCloud Drive, not Photos: this is for camera files.")
        elif ledger.in_photos(f.key):
            problems.append(f"{text} is already in Photos.")
        elif why := IMPORTED_OTHERWISE.get(status := statuses.get(f.key)):
            problems.append(f"{text} {why}.")
        else:
            chosen.append((f, status))
    for problem in problems:
        print(problem, file=sys.stderr)
    if problems:
        print("Nothing was saved.", file=sys.stderr)
        return None
    return chosen


def _undo(out: Path, texts: list[str], what: str, is_it) -> int:
    choices = read_choices(out)
    keys = {text: _key_of(text) for text in texts}
    for text, key in keys.items():
        if not is_it(choices.get(key)):
            print(f"{text} had no {what} saved.")
    write_choices(out, {key: choice for key, choice in choices.items()
                        if not (key in keys.values() and is_it(choice))})
    return 0


def cmd_ignore(args) -> int:
    if args.undo:
        return _undo(args.out, args.paths, "choice to leave it on Yandex Disk", lambda choice: choice == IGNORE)
    if (files := _camera_files(args.out, args.paths, unsynced_too=True)) is None:
        return 1
    choices = read_choices(args.out)
    new = {f.key for f, _ in files if choices.get(f.key) != IGNORE}  # a path given twice is one file
    if not new:
        print("They already stay on Yandex Disk.")
        return 0
    write_choices(args.out, choices | {key: IGNORE for key in new})
    print(f"{len(new)} files stay on Yandex Disk: ydisk won't bring them over, and the end of each run names "
          f"them apart ({args.out / CHOICES_CSV} lists them). To undo it for one: ./ydisk ignore --undo PATH")
    return 0


def cmd_date(args) -> int:
    if args.undo:
        if args.when:
            print("--undo takes only the path.", file=sys.stderr)
            return 1
        return _undo(args.out, [args.path], "date", lambda choice: choice not in (None, IGNORE))
    try:
        when = parse_when(args.when or "")
    except ValueError as e:
        print(e, file=sys.stderr)
        return 1
    if (files := _camera_files(args.out, [args.path])) is None:
        return 1
    [(f, status)] = files
    choices = read_choices(args.out)
    if choices.get(f.key) == IGNORE:  # a date would bring back into Photos a file left out on purpose
        print(f"{args.path} is to stay on Yandex Disk. To import it with this date, first run "
              f"./ydisk ignore --undo {args.path}. Nothing was saved.", file=sys.stderr)
        return 1
    write_choices(args.out, choices | {f.key: when.strftime(WHEN_FORMAT)})
    then = {None: "Run ./ydisk match, then ./ydisk photos --apply to import it.",
            "uncertain": "It waits for review: mark it import with ./ydisk review, then run ./ydisk photos --apply."}
    print(f"Photos will show {args.path} on {when:%Y-%m-%d %H:%M}, unless the file has a date inside, which Photos "
          f"goes by. {then.get(status, 'Run ./ydisk photos --apply to import it.')}")
    return 0


def cmd_review(args) -> int:
    if not (args.out / "photos/matches.csv").exists():
        print("No matches yet. Run ./ydisk match first.", file=sys.stderr)
        return 1
    try:
        client = make_client(args.env)
    except YandexError as e:
        print(e, file=sys.stderr)
        return 1
    try:
        print(f"Yandex account: {client.disk_info().get('user', {}).get('login', 'unknown')}")
    except YandexError as e:  # the previews already on this Mac are enough to review
        print(f"Could not check the Yandex account: {e}", file=sys.stderr)
    return review.run_review(args.out, client, library)


def _client_for_apply(args):
    """Dry runs need no token; --apply does."""
    return make_client(args.env) if args.apply else None


def cmd_photos(args) -> int:
    convert = None
    if args.convert_videos and (convert := video.converter()) is None:
        print("--convert-videos needs ffmpeg. Install it with: brew install ffmpeg", file=sys.stderr)
        return 1
    try:
        client = _client_for_apply(args)
    except YandexError as e:
        print(e, file=sys.stderr)
        return 1
    return run_photos(args.out, args.apply, client, library, Ledger(args.out / "state.csv"), limit=args.limit,
                      convert=convert)


def cmd_drive(args) -> int:
    try:
        client = _client_for_apply(args)
    except YandexError as e:
        print(e, file=sys.stderr)
        return 1
    folder = drive_folder(args.out, args.drive_folder)
    return run_drive(args.out, args.apply, client, Ledger(args.out / "state.csv"), root=paths.ICLOUD_DRIVE / folder,
                     limit=args.limit, remember=args.drive_folder)


def _count(text: str) -> int:
    """A number of items: a negative one, as a slice bound, would mean all but that many."""
    try:
        n = int(text)
    except ValueError:
        n = -1
    if n < 0:
        raise argparse.ArgumentTypeError(f"{text} is not a number of items; give 0 or more")
    return n


def _folder_name(text: str) -> str:
    if problem := folder_name_problem(text):
        raise argparse.ArgumentTypeError(f"{text!r} {problem}")
    return text


def _add_apply_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--apply", action="store_true", help="make the changes (default: dry run)")
    parser.add_argument("--limit", type=_count, help="handle at most this many items")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ydisk", description=__doc__)
    parser.add_argument("--out", type=Path, default=Path("out"), help="output folder (default: out)")
    parser.add_argument("--env", type=Path, default=Path(".env"), help="file with YANDEX_TOKEN (default: .env)")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check", help="check the token, Photos and iCloud Drive").set_defaults(func=cmd_check)
    sub.add_parser("list", help="list every file on Yandex Disk").set_defaults(func=cmd_list)
    match = sub.add_parser("match", help="find which camera files Photos already has")
    match.add_argument("--icloud-free", help="free iCloud space, e.g. 1.5T or 200G")
    match.add_argument("--camera-folder", action="append",
                       help="another top-level folder of camera photos, e.g. a DSLR's; repeat for more. "
                            "Added to the ones remembered from before")
    match.set_defaults(func=cmd_match)
    sub.add_parser("review", help="decide about the uncertain files on a local page").set_defaults(func=cmd_review)
    photos = sub.add_parser("photos", help="import new camera files into Photos")
    _add_apply_options(photos)
    photos.add_argument("--convert-videos", action="store_true",
                        help="import videos macOS can't play as MP4 copies (needs ffmpeg)")
    photos.set_defaults(func=cmd_photos)
    drive = sub.add_parser("drive", help="copy the other folders to iCloud Drive")
    _add_apply_options(drive)
    drive.add_argument("--drive-folder", type=_folder_name,
                       help=f"the folder in iCloud Drive to copy into (default: {paths.DRIVE_FOLDER}); "
                            "give each Yandex account its own. Remembered for later runs")
    drive.set_defaults(func=cmd_drive)
    sub.add_parser("status", help="what is done, what is left").set_defaults(func=cmd_status)
    zones = sub.add_parser("photo-zones", help="list photos ydisk imported, with no location, that Photos shows "
                                               "at this Mac's offset on the given days")
    zones.add_argument("--from", dest="start", type=calendar_date.fromisoformat, metavar="YYYY-MM-DD", required=True)
    zones.add_argument("--through", dest="end", type=calendar_date.fromisoformat, metavar="YYYY-MM-DD", required=True)
    zones.add_argument("--timezone", required=True, help="IANA time zone, for example Europe/Moscow")
    zones.set_defaults(func=cmd_photo_zones)
    ignore = sub.add_parser("ignore", help="leave camera files, or files iCloud Drive won't sync, on Yandex Disk")
    ignore.add_argument("paths", nargs="+", metavar="PATH", help="as on Yandex Disk, e.g. Фотокамера/IMG_0001.JPG")
    ignore.add_argument("--undo", action="store_true", help="count them as left to do again")
    ignore.set_defaults(func=cmd_ignore)
    date = sub.add_parser("date", help="give a camera file with no date inside the date Photos should show")
    date.add_argument("path", metavar="PATH", help="as on Yandex Disk, e.g. Фотокамера/scan.jpg")
    date.add_argument("when", nargs="?", metavar="WHEN", help='2005-03-13 (shown at noon) or "2005-03-13 14:30"')
    date.add_argument("--undo", action="store_true", help="forget the date given")
    date.set_defaults(func=cmd_date)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        use_camera_folders(load_summary(args.out).get("camera_folders", []))
        use_given_dates(given_dates(args.out))
        return args.func(args)
    except (ChoicesError, DriveFolderError, ReviewFileError, SummaryError) as e:
        print(e, file=sys.stderr)
        return 1
