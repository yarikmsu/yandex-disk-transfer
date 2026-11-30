"""The Photos library, read and imported into through osxphotos."""

import json
import subprocess
import sys
import time
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, NamedTuple

ALBUM = "From Yandex Disk"
# osxphotos run by this Python, so it works without the venv on PATH (see osxphotos_run.py)
OSXPHOTOS = [sys.executable, "-m", "ydisk.osxphotos_run"]
ALBUM_CHANGES_PER_LAUNCH = 40
PICTURE_SUFFIXES = {".jpeg", ".jpg", ".png"}
_album_changes = 0


@dataclass(frozen=True)
class LibItem:
    uuid: str
    capture: datetime  # naive UTC
    size: int
    fingerprint: str | None
    kind: str  # "photo" or "video"
    name: str = ""  # original file name
    # Seconds east of UTC of its time zone, for an item with a location: Photos took that zone from where
    # it was taken. Without one, it may only be the zone of the Mac it was imported on; and an item
    # Photos has no zone name for has none at all, though its offset reads as UTC
    located_offset: int | None = None
    offset: int | None = None  # seconds east of UTC that Photos shows it at, whatever it came from
    located: bool = False


@dataclass(frozen=True)
class ReviewItem:
    uuid: str
    name: str  # original file name
    shown: str  # the date Photos shows, in the item's own time zone
    size: int
    thumbnail: Path | None  # the largest picture of it Photos keeps on this Mac
    original: Path | None  # None if it is only in iCloud


class ImportResult(NamedTuple):
    status: str  # "imported", "duplicate" or "error"
    uuid: str  # the new item, or the library item it duplicates


def to_lib_item(photo) -> LibItem | None:
    # Items only in shared albums are someone else's photos, not the owner's library. A referenced
    # item's file is outside the library and not in iCloud, so it can't stand for having the photo
    if photo.shared or photo.isreference or photo.date is None:
        return None
    located = photo.location[0] is not None
    return LibItem(
        uuid=photo.uuid,
        capture=photo.date.astimezone(timezone.utc).replace(tzinfo=None, microsecond=0),
        size=photo.original_filesize,
        fingerprint=photo.fingerprint,
        kind="video" if photo.ismovie else "photo",
        name=photo.original_filename or "",
        located_offset=int(photo.date.utcoffset().total_seconds()) if located and photo.tzname else None,
        offset=int(photo.date.utcoffset().total_seconds()),
        located=located,
    )


def to_review_item(photo) -> ReviewItem:
    pictures = (Path(p) for p in photo.path_derivatives)
    original = Path(photo.path) if photo.path else None
    return ReviewItem(
        uuid=photo.uuid,
        name=photo.original_filename or "",
        shown=f"{photo.date:%Y-%m-%d %H:%M:%S}" if photo.date else "",
        size=photo.original_filesize,
        thumbnail=next((p for p in pictures if p.suffix.lower() in PICTURE_SUFFIXES and p.exists()), None),
        original=original if original and original.exists() else None,
    )


def review_items(uuids: list[str]) -> dict[str, ReviewItem]:
    import osxphotos

    return {photo.uuid: to_review_item(photo) for photo in osxphotos.PhotosDB().photos(uuid=uuids)}


def _all_photos() -> list:
    import osxphotos  # slow to import; only load it when the library is needed

    return osxphotos.PhotosDB().photos(intrash=False)


def library_path() -> Path:
    """The library imports go into: the one Photos opened last, as PhotosDB reads."""
    from osxphotos.utils import get_last_library_path

    return Path(get_last_library_path() or Path.home() / "Pictures")


def load_library() -> list[LibItem]:
    return [item for item in map(to_lib_item, _all_photos()) if item]


def upload_backlog(photos: Iterable | None = None) -> int:
    photos = _all_photos() if photos is None else photos
    return sum(1 for p in photos if p.iscloudasset and not p.incloud and not p.shared)


def icloud_photos_on(photos: Iterable | None = None) -> bool | None:
    """Whether the library keeps its items in iCloud; None for an empty one, which can't tell."""
    photos = list(_all_photos() if photos is None else photos)
    return any(p.iscloudasset for p in photos) if photos else None


def playable(path: Path) -> bool:
    """Photos refuses a video macOS can't decode, such as an old camera's AVI re-encoded to XviD."""
    import AVFoundation
    from Foundation import NSURL

    return bool(AVFoundation.AVURLAsset.URLAssetWithURL_options_(NSURL.fileURLWithPath_(str(path)), None).isPlayable())


def has_capture_date(path: Path) -> bool:
    """Whether Photos finds when a photo or video was taken inside the file; otherwise it uses the
    file's own date. Stitched panoramas and some edited copies have none."""
    import Quartz
    from Foundation import NSURL

    url = NSURL.fileURLWithPath_(str(path))
    source = Quartz.CGImageSourceCreateWithURL(url, None)
    if source is not None and Quartz.CGImageSourceGetCount(source):
        exif = (Quartz.CGImageSourceCopyPropertiesAtIndex(source, 0, None) or {}).get(
            Quartz.kCGImagePropertyExifDictionary) or {}
        return bool(exif.get("DateTimeOriginal") or exif.get("DateTimeDigitized"))
    import AVFoundation

    return AVFoundation.AVURLAsset.URLAssetWithURL_options_(url, None).creationDate() is not None


ZONE_STEP_MINUTES = 15  # time zones are whole hours apart, or a half or quarter hour more
GPS_LAG_SECONDS = 180  # an old iPhone's GPS time can be that of a fix a little before


def _offset_by_gps(local: datetime, gps: dict) -> int | None:
    """The zone offset a GPS time (UTC) gives a local capture time; None if they aren't a zone's step apart."""
    try:
        utc = datetime.strptime(f"{gps['DateStamp']} {str(gps['TimeStamp']).split('.')[0]}", "%Y:%m:%d %H:%M:%S")
    except (KeyError, ValueError):
        return None
    seconds = (local - utc).total_seconds()
    step = ZONE_STEP_MINUTES * 60
    offset = round(seconds / step) * step
    return offset if abs(offset) <= 14 * 3600 and abs(seconds - offset) <= GPS_LAG_SECONDS else None


class Taken(NamedTuple):
    local: datetime | None  # as the camera showed it
    offset: int | None  # of that time from UTC in seconds, from the EXIF zone or else the GPS time
    located: bool  # GPS coordinates: Photos takes the zone from where it was taken


def read_taken(path: Path) -> Taken:
    """When a photo was taken, and in which zone. Photos places a photo with no zone and no location in
    this Mac's zone."""
    import Quartz
    from Foundation import NSURL

    source = Quartz.CGImageSourceCreateWithURL(NSURL.fileURLWithPath_(str(path)), None)
    if source is None or not Quartz.CGImageSourceGetCount(source):
        return Taken(None, None, False)
    props = Quartz.CGImageSourceCopyPropertiesAtIndex(source, 0, None) or {}
    exif = props.get(Quartz.kCGImagePropertyExifDictionary) or {}
    gps = props.get(Quartz.kCGImagePropertyGPSDictionary) or {}
    located = "Latitude" in gps and "Longitude" in gps
    try:
        local = datetime.strptime(str(exif.get("DateTimeOriginal")), "%Y:%m:%d %H:%M:%S")
    except ValueError:
        return Taken(None, None, located)
    if zone := exif.get("OffsetTimeOriginal") or exif.get("OffsetTime"):
        try:
            offset = datetime.strptime(str(zone), "%z").utcoffset()
        except ValueError:
            offset = None
        if offset is not None:
            return Taken(local, int(offset / timedelta(seconds=1)), located)
    return Taken(local, _offset_by_gps(local, gps), located)


def fingerprint_file(path: Path) -> str | None:
    try:
        from osxphotos.fingerprint import fingerprint

        return fingerprint(str(path))
    except Exception:
        return None


# A hung Photos would otherwise hold each check for AppleScript's default two minutes
PHOTOS_ANSWERS = 'with timeout of 20 seconds\ntell application "Photos" to count of media items\nend timeout'


PHOTOS_QUIT = 'with timeout of 60 seconds\nif application "Photos" is running then tell application "Photos" to quit\nend timeout'
PHOTOS_STUCK = (
    "Photos did not respond. Quit Photos (Force Quit if it is stuck), open it, wait until it shows "
    "your library, allow your terminal to control it if asked, then run again."
)


def _quit_photos(run, sleep, attempts: int = 30) -> None:
    if run(["osascript", "-e", PHOTOS_QUIT], capture_output=True).returncode == 0:
        for _ in range(attempts):
            if run(["pgrep", "-x", "Photos"], capture_output=True).returncode != 0:
                return
            sleep(1)
    raise RuntimeError(PHOTOS_STUCK)


def open_photos(run=subprocess.run, attempts: int = 12, sleep=time.sleep) -> None:
    """Imports fail with "Connection is invalid" unless Photos is running and has loaded its
    library, so start it in the background and wait until it answers. After many album changes
    Photos is quit first, which frees the threads they left stuck (see add_to_albums)."""
    global _album_changes
    if _album_changes >= ALBUM_CHANGES_PER_LAUNCH:
        _quit_photos(run, sleep)
        _album_changes = 0
    run(["open", "-g", "-a", "Photos"], capture_output=True)
    for _ in range(attempts):
        if run(["osascript", "-e", PHOTOS_ANSWERS], capture_output=True).returncode == 0:
            return
        sleep(5)
    raise RuntimeError(PHOTOS_STUCK)


def show_in_photos(uuid: str, run=subprocess.run) -> None:
    open_photos(run=run)  # an AppleEvent that launches Photos can deadlock it
    script = f'with timeout of 20 seconds\ntell application "Photos"\nactivate\nspotlight media item id "{uuid}/L0/001"\nend tell\nend timeout'
    done = run(["osascript", "-e", script], capture_output=True, text=True)
    if done.returncode != 0:
        raise RuntimeError(f"Photos could not show it: {done.stderr.strip()}")


def _add_to_album(name: str, uuids: list[str]) -> None:
    import photoscript
    from osxphotos.photosalbum import PhotosAlbum
    from photoscript.script_loader import configure_run_script

    configure_run_script(retry_enabled=False)  # never kill Photos on a slow call (see osxphotos_run.py)
    PhotosAlbum(name, split_folder="/").album.add([photoscript.Photo(uuid) for uuid in uuids])


def add_to_albums(uuids: list[str], album: str | None = None, add=_add_to_album) -> None:
    """Adds the photos to ALBUM and, if given, to album `Folder/Album`, in one call per album.
    While Photos can't draw (screen off or locked) every album change leaves one of its threads
    stuck, and at about 64 Photos stops answering, so it must never be one call per photo."""
    global _album_changes
    for name in (ALBUM, album) if album else (ALBUM,):
        try:
            add(name, uuids)
        except Exception as e:
            raise RuntimeError(f"Adding {len(uuids)} photos to album {name} failed ({e}). {PHOTOS_STUCK}") from e
        _album_changes += 1


def confirmed_uuids(photos: Iterable) -> set[str]:
    # A referenced item points at our download folder, which gets deleted, and isn't stored in iCloud.
    # osxphotos's duplicate check also finds shared items, which are someone else's copy
    return {p.uuid for p in photos if not p.isreference and not p.shared}


def existing_uuids(uuids: list[str]) -> set[str]:
    import osxphotos

    return confirmed_uuids(osxphotos.PhotosDB().photos(uuid=uuids))


def referenced_uuids(uuids: list[str]) -> set[str]:
    """Those Photos only links to, leaving the file where it was: its setting "Copy items to the Photos
    library" (Settings → General, under Importing) is off."""
    import osxphotos

    return {p.uuid for p in osxphotos.PhotosDB().photos(uuid=uuids) if p.isreference}


def _same_file_key(path: Path | str) -> str:
    """osxphotos reports resolved absolute paths; compare on that form."""
    return unicodedata.normalize("NFC", str(Path(path).resolve()))


def import_files(paths: list[Path], report: Path, run=subprocess.run, *, skip_dups: bool = True) -> dict[Path, ImportResult]:
    """Imports without albums: osxphotos --album changes an album once per photo (see add_to_albums)."""
    absolute = [str(p.resolve()) for p in paths]
    args = [*OSXPHOTOS, "import"]
    if skip_dups:
        args.append("--skip-dups")
    args.extend(["--report", str(report.resolve()), *absolute])
    done = run(args, capture_output=True, text=True)
    if done.returncode != 0:
        raise RuntimeError(f"osxphotos import failed: {done.stderr.strip()}")
    rows = {_same_file_key(r["filepath"]): r for r in json.loads(report.read_text())}
    results = {}
    for path in paths:
        row = rows.get(_same_file_key(path))
        if row and row.get("imported") and row.get("uuid"):
            results[path] = ImportResult("imported", row["uuid"])
        elif row and row.get("skipped") and row.get("duplicate_of"):
            results[path] = ImportResult("duplicate", row["duplicate_of"])
        else:
            results[path] = ImportResult("error", "")
    return results
