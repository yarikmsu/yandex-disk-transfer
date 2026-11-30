"""Choices made by hand, in out/photos/choices.csv: leave a camera file, or a file iCloud Drive won't sync,
on Yandex Disk (`./ydisk ignore`), or give a camera file with no date inside the date Photos should show
(`./ydisk date`). Kept in a file of their own, like the review's decisions, so no later list, match or
ledger row can erase them."""

import csv
import os
from datetime import date, datetime
from pathlib import Path

CHOICES_CSV = "photos/choices.csv"
IGNORE = "ignore"
WHEN_FORMAT = "%Y-%m-%d %H:%M:%S"
WHEN_ADVICE = 'Give it as Photos should show it, such as 2005-03-13 (shown at noon) or "2005-03-13 14:30".'


class ChoicesError(Exception):
    pass


def parse_when(text: str) -> datetime:
    """The date and time Photos should show, naive, in this Mac's time zone as Photos shows a file's own
    date. A day alone is its noon, like a day in a folder's name. From 1900, as dates in names are: an
    earlier year is a typo, and year 1 couldn't be set as a file's date. ValueError if it can't be one."""
    text = text.strip()
    try:
        day = date.fromisoformat(text)
        when = datetime(day.year, day.month, day.day, 12)
    except ValueError:
        try:
            when = datetime.fromisoformat(text)
        except ValueError:
            raise ValueError(f"Can't read {text!r} as a date. {WHEN_ADVICE}") from None
    if when.tzinfo is not None:
        raise ValueError(f"{text!r} has a time zone. {WHEN_ADVICE}")
    if when.year < 1900:
        raise ValueError(f"{text!r} is before 1900. {WHEN_ADVICE}")
    if when > datetime.now():
        raise ValueError(f"{text!r} has not come yet. {WHEN_ADVICE}")
    return when


def read_choices(out: Path) -> dict[str, str]:
    """Key → "ignore" or a date as WHEN_FORMAT writes it. Every command reads it first, so a line it can't
    use is explained, and the only fix it can name is in the file: ignore and date can't run either."""
    path = out / CHOICES_CSV
    if not path.exists():
        return {}
    with path.open(newline="", encoding="utf-8-sig") as f:  # an editor may have saved it with a BOM
        lines = list(csv.reader(f))
    choices = {}
    for values in lines[1:]:  # after the header
        if not values:
            continue
        if not _is_choice(values):
            raise ChoicesError(f"{path} has a line that is not a choice: {','.join(values)}. Fix it there or delete "
                               f"that line, then run this again. Each line is a key from state.csv, a comma, and "
                               f"ignore or a date such as 2005-03-13 12:00:00.")
        choices[values[0]] = values[1]
    return choices


def _is_choice(values: list[str]) -> bool:
    if len(values) != 2 or not values[0]:
        return False
    try:
        return values[1] == IGNORE or parse_when(values[1]) is not None
    except ValueError:
        return False


def write_choices(out: Path, choices: dict[str, str]) -> None:
    path = out / CHOICES_CSV
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")  # every command reads it first, so a cut-off one would stop them all
    with tmp.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["key", "choice"])
        writer.writerows(sorted(choices.items()))
    os.replace(tmp, path)


def ignored(out: Path) -> set[str]:
    return {key for key, choice in read_choices(out).items() if choice == IGNORE}


def given_dates(out: Path) -> dict[str, datetime]:
    return {key: parse_when(choice) for key, choice in read_choices(out).items() if choice != IGNORE}
