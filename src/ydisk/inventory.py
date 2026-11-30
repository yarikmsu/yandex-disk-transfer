"""The list of files on Yandex Disk, as written to out/yandex/files.csv."""

import csv
import os
import re
import unicodedata
from dataclasses import dataclass, fields
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable
from zoneinfo import ZoneInfo

CAMERA_FOLDERS = ("Фотокамера", "Camera Uploads")
# With the camera RAW files Photos takes: Canon, Olympus, Panasonic, Fujifilm, Pentax, Samsung, Nikon
RAW_EXTENSIONS = {"dng", "nef", "nrw", "cr2", "cr3", "crw", "arw", "orf", "rw2", "raf", "pef", "srw"}
PHOTO_EXTENSIONS = RAW_EXTENSIONS | {"jpg", "jpeg", "heic", "heif", "png", "gif", "tif", "tiff", "webp"}
# Those macOS can't play, such as a camcorder's MTS, are converted with --convert-videos
VIDEO_EXTENSIONS = {"mov", "mp4", "m4v", "3gp", "avi", "mkv", "mts", "m2ts", "mpg", "mpeg"}
# Names that give the capture time as the phone showed it: Yandex's camera uploads (2019-05-28 14-33-21),
# Dropbox's (2019-05-28 14.33.21) and Android cameras' (IMG_20190528_143321). Not a Pixel's
# PXL_20190528_143321123, nor Zoom's GMT20210315-091530, both in UTC. Years from 1900, as in folder names
DATED_NAMES = (
    re.compile(r"(?P<y>(?:19|20)\d{2})-(?P<mo>\d{2})-(?P<d>\d{2}) (?P<h>\d{2})(?P<sep>[-.])(?P<mi>\d{2})(?P=sep)(?P<s>\d{2})"),
    re.compile(r"(?<!\d)(?P<y>(?:19|20)\d{2})(?P<mo>\d{2})(?P<d>\d{2})_(?P<h>\d{2})(?P<mi>\d{2})(?P<s>\d{2})(?!\d)"),
)
YANDEX_ZONE = ZoneInfo("Europe/Moscow")  # the zone Yandex assumes when it converts capture times to UTC
# How cameras write an AVI's capture time: Canon "SAT SEP 18 16:27:05 2010", others "2004:07:22 15:08:19".
# Canon's names are English on every camera, so they are not read with strptime's %b, which follows
# the Mac's language once osxphotos is imported.
CANON_AVI_DATE = re.compile(r"[A-Za-z]{3} +([A-Za-z]{3}) +(\d{1,2}) +(\d{1,2}:\d{2}:\d{2}) +(\d{4})")
MONTHS = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")
_camera_folders = set(CAMERA_FOLDERS)
_given_dates: dict[str, datetime] = {}


def use_camera_folders(extra: Iterable[str]) -> None:
    """Top-level folders that hold camera files besides the usual ones, such as a DSLR's.
    Set once per run from `match --camera-folder`, so every command agrees on them."""
    global _camera_folders
    _camera_folders = set(CAMERA_FOLDERS) | set(extra)


def use_given_dates(dates: dict[str, datetime]) -> None:
    """Key → the date Photos should show, given with `./ydisk date`. Set once per run, like the camera folders."""
    global _given_dates
    _given_dates = dict(dates)


@dataclass(frozen=True)
class YFile:
    area: str  # "disk" or "photounlim"
    path: str  # inside the area, spelled exactly as Yandex stores it, no leading slash
    size: int
    md5: str
    kind: str  # "photo", "video" or "other"
    capture: datetime | None  # naive UTC, as Yandex reports it

    @property
    def local_path(self) -> str:
        """NFC spelling, for keys and files on the Mac. API calls need `path` as Yandex spells it."""
        return unicodedata.normalize("NFC", self.path)

    @property
    def key(self) -> str:
        return f"{self.area}:{self.local_path}"

    @property
    def shown_time(self) -> datetime | None:
        """Naive local capture time: as given by hand, else as the file name or the phone showed it."""
        if given := _given_dates.get(self.key):
            return given
        name = self.local_path.rsplit("/", 1)[-1]
        for dated in filter(None, (pattern.search(name) for pattern in DATED_NAMES)):
            try:
                when = datetime(*(int(dated[part]) for part in ("y", "mo", "d", "h", "mi", "s")))
            except ValueError:  # a date that doesn't exist, such as 2019-02-30, is no date
                continue
            if when <= datetime.now():  # nor is one still to come
                return when
        if self.capture is None:
            return None
        return self.capture.replace(tzinfo=timezone.utc).astimezone(YANDEX_ZONE).replace(tzinfo=None)

    @property
    def is_camera(self) -> bool:
        return self.area == "photounlim" or self.local_path.split("/", 1)[0] in _camera_folders

    @property
    def album(self) -> str | None:
        """A subfolder of a camera folder is an event its owner named, so it becomes an album, inside
        a Photos folder named after the camera folder: DSLR/2011 Туман/Stitch/x.jpg → DSLR/2011 Туман."""
        parts = self.local_path.split("/")
        return "/".join(parts[:2]) if self.area == "disk" and self.is_camera and len(parts) > 2 else None

    @property
    def for_drive(self) -> bool:
        """Copied to iCloud Drive: everything outside the camera folders, and the files in them that
        Photos can't take, such as archives and Photoshop files."""
        return self.area == "disk" and (not self.is_camera or self.kind == "other")


def kind_of(name: str) -> str:
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if ext in PHOTO_EXTENSIONS:
        return "photo"
    if ext in VIDEO_EXTENSIONS:
        return "video"
    return "other"


def capture_from_exif(value: str | None) -> datetime | None:
    """Yandex's exif.date_time is UTC, but computed with an assumed time zone."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


def avi_capture(path: Path) -> datetime | None:
    """Naive local capture time from the IDIT chunk an old camera writes near the start of an AVI.
    Neither Yandex nor Photos reads it."""
    with path.open("rb") as f:
        head = f.read(1 << 16)
    start = head.find(b"IDIT")
    if start < 0:
        return None
    size = int.from_bytes(head[start + 4:start + 8], "little")
    text = head[start + 8:start + 8 + size].decode("ascii", "ignore").strip("\x00 \r\n")
    if (canon := CANON_AVI_DATE.fullmatch(text)) and (month := canon[1].upper()) in MONTHS:
        text = f"{canon[4]}:{MONTHS.index(month) + 1:02d}:{int(canon[2]):02d} {canon[3]}"
    try:
        return datetime.strptime(text, "%Y:%m:%d %H:%M:%S")
    except ValueError:
        return None


_COLUMNS = [f.name for f in fields(YFile)]


def write_files_csv(path: Path, files: Iterable[YFile]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(_COLUMNS)
        for y in files:
            writer.writerow([y.area, y.path, y.size, y.md5, y.kind, y.capture.isoformat() if y.capture else ""])
    os.replace(tmp, path)


def read_files_csv(path: Path) -> list[YFile]:
    with path.open(newline="", encoding="utf-8") as f:
        return [
            YFile(
                area=row["area"],
                path=row["path"],
                size=int(row["size"]),
                md5=row["md5"],
                kind=row["kind"],
                capture=datetime.fromisoformat(row["capture"]) if row["capture"] else None,
            )
            for row in csv.DictReader(f)
        ]
