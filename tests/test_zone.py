import resource
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from ydisk import zone
from ydisk.library import LibItem


def _item(uuid, offset):
    return LibItem(uuid, datetime(2012, 11, 13, 22), 1, None, "photo", "IMG_1.JPG", offset=offset)


def test_offset_text_is_as_exif_and_osxphotos_write_it():
    assert [zone.offset_text(s) for s in (4 * 3600, -(3 * 3600 + 1800), 5 * 3600 + 2700, 0)] == [
        "+04:00", "-03:30", "+05:45", "+00:00"]


def test_photos_to_move_are_listed_one_file_per_zone(tmp_path):
    # timewarp moves one zone's photos at a time, by their UUIDs in Photos
    zone.remember(tmp_path, {"disk:a.jpg": ("UUID-a", 4 * 3600), "disk:b.jpg": ("UUID-b", 4 * 3600)})
    zone.remember(tmp_path, {"disk:c.jpg": ("UUID-c", -(3 * 3600 + 1800))})  # a later batch adds to it
    text = "\n".join(zone.report(tmp_path))
    assert (tmp_path / "photos/zone+0400.txt").read_text().split() == ["UUID-a", "UUID-b"]
    assert (tmp_path / "photos/zone-0330.txt").read_text().split() == ["UUID-c"]
    assert "3 photos have no time zone inside" in text and "back up your Photos library" in text
    assert (f"uv run osxphotos timewarp --uuid-from-file {tmp_path / 'photos/zone+0400.txt'} --timezone +04:00 "
            f"--match-time") in text


def test_photos_moved_since_or_gone_from_photos_are_forgotten(tmp_path):
    zone.remember(tmp_path, {"disk:a.jpg": ("UUID-a", 4 * 3600), "disk:b.jpg": ("UUID-b", 4 * 3600),
                             "disk:c.jpg": ("UUID-c", 4 * 3600)})
    # a was moved with timewarp, b is still in this Mac's zone, c was deleted in Photos
    zone.forget_fixed(tmp_path, [_item("UUID-a", 4 * 3600), _item("UUID-b", -5 * 3600)])
    zone.report(tmp_path)
    assert (tmp_path / "photos/zone+0400.txt").read_text().split() == ["UUID-b"]


def test_nothing_is_reported_once_every_photo_is_moved(tmp_path):
    assert zone.report(tmp_path) == []
    zone.remember(tmp_path, {"disk:a.jpg": ("UUID-a", 4 * 3600)})
    zone.report(tmp_path)
    zone.forget_fixed(tmp_path, [_item("UUID-a", 4 * 3600)])
    assert zone.report(tmp_path) == [] and not (tmp_path / "photos/zone+0400.txt").exists()


def test_a_zone_list_cut_off_by_a_full_disk_is_not_left_behind(tmp_path):
    # osxphotos takes an empty list as the whole library, and a cut-off one moves only some photos
    zone.remember(tmp_path, {"disk:a.jpg": ("11111111-1111-4111-8111-111111111111", 4 * 3600),
                             "disk:b.jpg": ("22222222-2222-4222-8222-222222222222", 4 * 3600)})
    # A file size limit stops the write part way through the second line, as a full disk would (Python
    # ignores the signal it sends, so the write fails with an error instead)
    limits = resource.getrlimit(resource.RLIMIT_FSIZE)
    resource.setrlimit(resource.RLIMIT_FSIZE, (40, limits[1]))
    try:
        with pytest.raises(OSError):
            zone.report(tmp_path)
    finally:
        resource.setrlimit(resource.RLIMIT_FSIZE, limits)
    assert sorted(path.name for path in (tmp_path / "photos").iterdir()) == ["zones-to-fix.csv"]


def test_an_empty_uuid_list_is_never_written(tmp_path):
    # osxphotos would take it for every photo in the library
    with pytest.raises(ValueError):
        zone._write_uuids(tmp_path / "zone+0400.txt", [])
    assert list(tmp_path.iterdir()) == []


def test_previous_report_publishes_the_uuid_list_atomically(tmp_path, monkeypatch):
    tokyo = 9 * 3600
    monkeypatch.setattr(zone, "mac_offset", lambda when: tokyo)
    day = date(2012, 11, 14)
    target = ZoneInfo("Europe/Moscow")
    first = _item("11111111-1111-4111-8111-111111111111", tokyo)
    second = _item("22222222-2222-4222-8222-222222222222", tokyo)
    zone.report_previous(tmp_path, {"disk:a.jpg": first.uuid}, [first], day, day, target)
    published = next((tmp_path / "photos/previous-zones").glob("*.txt"))

    replace = zone.os.replace
    updates = []

    def check_publication(temp, dest):
        if Path(dest) == published:
            assert published.read_text() == first.uuid + "\n"
            updates.append(Path(temp).read_text())
        replace(temp, dest)

    monkeypatch.setattr(zone.os, "replace", check_publication)
    zone.report_previous(tmp_path, {"disk:b.jpg": second.uuid}, [second], day, day, target)
    assert updates == [second.uuid + "\n"]
    assert published.read_text() == second.uuid + "\n"


def test_previous_report_says_which_photos_it_looked_for(tmp_path, monkeypatch):
    tokyo = 9 * 3600
    monkeypatch.setattr(zone, "mac_offset", lambda when: tokyo)
    day = date(2012, 11, 14)
    photo, target = _item("11111111-1111-4111-8111-111111111111", tokyo), ZoneInfo("Europe/Moscow")
    found = zone.report_previous(tmp_path, {"disk:a.jpg": photo.uuid}, [photo], day, day, target)
    none = zone.report_previous(tmp_path, {}, [photo], day, day, target)
    for text in (found[0], none[0]):  # names the account: with --out, each one has a folder of its own
        assert (f"ydisk imported from the account in {tmp_path}, with no location," in text
                and "this Mac's offset, not Europe/Moscow's, from 2012-11-14 through 2012-11-14" in text)


def test_previous_report_says_photo_for_one(tmp_path, monkeypatch):
    tokyo = 9 * 3600
    monkeypatch.setattr(zone, "mac_offset", lambda when: tokyo)
    day = date(2012, 11, 14)
    photo = _item("11111111-1111-4111-8111-111111111111", tokyo)
    lines = zone.report_previous(tmp_path, {"disk:a.jpg": photo.uuid}, [photo], day, day, ZoneInfo("Europe/Moscow"))
    assert lines[0].startswith("Found 1 photo ydisk imported")


def test_previous_report_counts_photos_not_yandex_files(tmp_path, monkeypatch):
    # identical files in two Yandex folders are one photo in Photos, and timewarp moves it once
    tokyo = 9 * 3600
    monkeypatch.setattr(zone, "mac_offset", lambda when: tokyo)
    day = date(2012, 11, 14)
    first, second = (_item(f"{n}1111111-1111-4111-8111-111111111111", tokyo) for n in (1, 2))
    imported = {"disk:a.jpg": first.uuid, "disk:copy/a.jpg": first.uuid, "disk:b.jpg": second.uuid}
    lines = zone.report_previous(tmp_path, imported, [first, second], day, day, ZoneInfo("Europe/Moscow"))
    assert lines[0].startswith("Found 2 photos ydisk imported")
