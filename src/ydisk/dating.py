"""When a file with no capture time inside it was taken, judged by the photos next to it."""

import bisect
import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Iterable

from ydisk.inventory import YFile
from ydisk.library import LibItem
from ydisk.matching import name_key

# Cameras number photos and videos with one counter: IMG_4180.JPG, MVI_4181.AVI, IMG_4182.JPG.
# Only letters then 4+ digits is a counter: not the 1 of 1.jpg, nor the _1 of a copy IMG_4182_1.jpg
FILE_NUMBER = re.compile(r"[A-Za-z]_?(\d{4,})")
# Event folders like "2014.06.21 Аквапарк", "2019-05-28 Picnic", or day first "21.06.2014 Аквапарк"
FOLDER_DATE = re.compile(r"(?<!\d)((?:19|20)\d{2})([.\-_])(\d{2})\2(\d{2})(?!\d)")
FOLDER_DATE_DAY_FIRST = re.compile(r"(?<!\d)(\d{1,2})([.\-_])(\d{1,2})\2((?:19|20)\d{2})(?!\d)")
# Folders of older photos often name less: "Пляж 08.2003", "2013.04-05 Ремонт", "Дача 2005",
# "2002-2003" (its first year). Only a dot marks a month after a year: "2009-10" is as often a range
FOLDER_MONTH = re.compile(r"(?<!\d)(0[1-9]|1[0-2])\.((?:19|20)\d{2})(?!\d)")
FOLDER_MONTH_YEAR_FIRST = re.compile(r"(?<!\d)((?:19|20)\d{2})\.(0[1-9]|1[0-2])(?!\d)")
# Not one joined to a Latin letter: 1920x1080, Canon 2000D, Nikon D2000. "Лето 2005г" is a year
FOLDER_YEAR = re.compile(r"(?<![\dA-Za-z×])((?:19|20)\d{2})(?![\dA-Za-z×])")
# How far in time the photo whose zone a photo with none takes may be: a trip can cross a zone a day
ZONE_REACH = timedelta(days=1)


def _name(f: YFile) -> str:
    return f.local_path.rsplit("/", 1)[-1]


def _number(f: YFile) -> int | None:
    numbers = FILE_NUMBER.findall(_name(f))  # a panorama IMG_4072-IMG_4074 counts as its last shot
    return int(numbers[-1]) if numbers else None


def _event(f: YFile) -> str:
    """The folder its event album comes from: DSLR/2012 Зайцы for DSLR/2012 Зайцы/Originals/x.jpg."""
    parts = f.local_path.split("/")
    return "/".join(parts[:2]) if len(parts) > 2 else parts[0]


def _plausible(day: tuple[int, int, int]) -> bool:
    """A day that exists and has come: not 2010.31.12 with day and month swapped, nor a size like 2048."""
    try:
        return datetime(*day) <= datetime.now()
    except ValueError:
        return False


def _days_in(name: str) -> Iterable[tuple[int, int, int]]:
    """Every day a folder's name may give, best first: a whole date, then a month or a year, as its first day."""
    for date in FOLDER_DATE.finditer(name):
        yield int(date[1]), int(date[3]), int(date[4])
    for date in FOLDER_DATE_DAY_FIRST.finditer(name):
        yield int(date[4]), int(date[3]), int(date[1])
    for month in FOLDER_MONTH.finditer(name):
        yield int(month[2]), int(month[1]), 1
    for month in FOLDER_MONTH_YEAR_FIRST.finditer(name):
        yield int(month[1]), int(month[2]), 1
    for year in FOLDER_YEAR.finditer(name):
        yield int(year[1]), 1, 1


def _day_in(name: str) -> tuple[int, int, int] | None:
    """The day a folder's name gives, or the first day of the month or year it names. A date that
    doesn't exist, such as 2010.31.12, gives its year."""
    return next((day for day in _days_in(name) if _plausible(day)), None)


def _folder_day(event: str) -> tuple[int, int, int] | None:
    """The day the event folder's name gives, else the camera folder's: a year in a camera folder's
    name, as in Canon 2010/2012 Зайцы, says when that folder was started, not when this was taken."""
    for name in reversed(event.split("/")):
        if day := _day_in(name):
            return day
    return None


class Neighbours:
    """The listed photos and the library, indexed once for a whole pass: looking through every file
    and library item again for each file to date took minutes before the first download."""

    def __init__(self, files: Iterable[YFile], library: Iterable[LibItem]):
        self._captures = {(name_key(item.name), item.size): item.capture for item in library}
        self._numbered: dict[str, list[tuple[int, YFile]]] = defaultdict(list)  # event folder → in listed order
        for p in files:
            if p.kind == "photo" and (number := _number(p)) is not None:
                self._numbered[_event(p)].append((number, p))

    def _closest_first(self, f: YFile) -> list[YFile]:
        """The numbered photos in its event folder, closest number first; none if it has no number itself."""
        if (number := _number(f)) is None:
            return []
        photos = sorted(self._numbered.get(_event(f), []), key=lambda pair: abs(pair[0] - number))
        return [p for _, p in photos]

    @staticmethod
    def _in_library_as(p: YFile) -> tuple[str, int]:
        return name_key(_name(p)), p.size

    def waits_for(self, f: YFile, awaited: set[str]) -> bool:
        """Whether a photo numbered closer than any Photos has is still to come (its key is in `awaited`):
        dating `f` now would give it a worse date, and a date stays once imported."""
        for p in self._closest_first(f):
            if self._in_library_as(p) in self._captures:
                return False
            if p.key in awaited:
                return True
        return False

    def taken_near(self, f: YFile) -> datetime | None:
        """Naive UTC capture time for a file with none of its own: that of the closest-numbered photo in
        its event folder that Photos has (same name and size), else noon of the day the folder's name gives."""
        for p in self._closest_first(f):
            if capture := self._captures.get(self._in_library_as(p)):
                return capture
        if day := _folder_day(_event(f)):
            noon = datetime(*day, 12)  # this Mac's time zone, as Photos will show it
            return noon.astimezone(timezone.utc).replace(tzinfo=None)
        return None


class Zones:
    """The time zones of photos whose zone is known, by the local time they were taken: a photo with none
    takes that of the one taken nearest to it, as both were likely taken in one place (see photos_cmd)."""

    def __init__(self, library: Iterable[LibItem]):
        self._taken = sorted((item.capture + timedelta(seconds=item.located_offset), item.located_offset)
                             for item in library if item.located_offset is not None)

    def add(self, local: datetime, offset: int) -> None:
        bisect.insort(self._taken, (local, offset))

    def offset_near(self, local: datetime) -> int | None:
        """The offset of the photo taken nearest to `local`, or None if none is within ZONE_REACH."""
        at = bisect.bisect_left(self._taken, (local,))
        near = [self._taken[n] for n in (at - 1, at) if 0 <= n < len(self._taken)]
        if not near:
            return None
        taken, offset = min(near, key=lambda pair: abs(pair[0] - local))
        return offset if abs(taken - local) <= ZONE_REACH else None
