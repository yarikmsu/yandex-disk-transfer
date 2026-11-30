import csv
import unicodedata
from datetime import datetime, timedelta

import pytest

from conftest import make_yfile
from ydisk.library import LibItem
from ydisk.matching import (ReviewFileError, cross_duplicates, match_camera, read_decisions, read_matches,
                            write_decisions, write_matches)

T = datetime(2019, 5, 28, 11, 33, 21)


def yf(capture, size, md5="m", **kw):
    return make_yfile(capture=capture, size=size, md5=md5, **kw)


def li(capture, size, uuid="L", kind="photo", name=""):
    return LibItem(uuid, capture, size, "F", kind, name)


def status_of(file, library):
    [match] = match_camera([file], library)
    return match.status


def test_identical_same_time_same_size():
    assert status_of(yf(T, 1000), [li(T, 1000)]) == "identical"


def test_identical_when_shifted_by_whole_hours():
    assert status_of(yf(T, 1000), [li(T + timedelta(hours=10), 1000)]) == "identical"
    assert status_of(yf(T, 1000), [li(T - timedelta(hours=3, seconds=1), 1000)]) == "identical"


@pytest.mark.parametrize("minutes", [-150, 30, 165, 390])
def test_same_size_at_a_half_or_quarter_hour_shift_is_left_to_the_fingerprint(minutes):
    # India (+5:30), Iran (+3:30), Nepal (+5:45) and Adelaide (+9:30) are not whole hours off Moscow time,
    # so their photos are downloaded and the fingerprint check finds them instead of a review
    assert status_of(yf(T, 1000), [li(T + timedelta(minutes=minutes), 1000)]) == "new"


def test_two_raw_frames_of_one_size_a_part_hour_apart_are_not_identical():
    # An uncompressed RAW has the same size in every frame, and at quarter-hour steps one shoot
    # holds frames that far apart: skipped, this one would never come over
    shot = datetime(2019, 5, 28, 11, 33, 21)
    other_frame = li(datetime(2019, 5, 28, 12, 18, 22), 20_165_632, name="P1000001.RW2")
    assert status_of(yf(shot, 20_165_632, path="DSLR/P1000123.RW2"), [other_frame]) == "new"


@pytest.mark.parametrize("hours", [-2, 1, 6])
def test_same_size_raw_whole_hour_shift_is_left_to_the_fingerprint(hours):
    raw = yf(T, 20_000_000, path="DSLR/Frame02.DNG")
    other_frame = li(T + timedelta(hours=hours), raw.size, name="Frame01.DNG")
    different_size = li(T, raw.size + 1, uuid="OTHER", name="Frame02.JPG")
    [match] = match_camera([raw], [other_frame, different_size])
    assert match.status == "new" and "fingerprint" in match.reason
    assert status_of(raw, [other_frame, li(T, raw.size, uuid="EXACT")]) == "identical"


def test_a_whole_hour_shift_is_identical_beside_a_part_hour_one():
    library = [li(T + timedelta(minutes=30), 1000, uuid="HALF"), li(T + timedelta(hours=3), 1000, uuid="WHOLE")]
    [m] = match_camera([yf(T, 1000)], library)
    assert (m.status, m.lib_uuid) == ("identical", "WHOLE")


def test_reason_names_a_part_hour_shift():
    [m] = match_camera([yf(T, 1000)], [li(T - timedelta(hours=2, minutes=30), 1000)])
    assert m.reason == "same size, time shifted -2 h 30 min; the fingerprint check after download decides"


def test_another_size_at_a_part_hour_shift_is_new_not_uncertain():
    # A busy day has some photo near every quarter hour; only a whole-hour shift is worth a review
    assert status_of(yf(T, 1000), [li(T + timedelta(hours=2, minutes=30), 2000)]) == "new"
    assert status_of(yf(T, 1000), [li(T + timedelta(hours=2), 2000)]) == "uncertain"


def test_not_identical_when_shifted_off_the_quarter_hour():
    assert status_of(yf(T, 1000), [li(T + timedelta(minutes=20), 1000)]) == "uncertain"


def test_identical_records_library_uuid():
    [match] = match_camera([yf(T, 1000)], [li(T, 1000, uuid="ABC")])
    assert match.lib_uuid == "ABC"


def test_not_identical_beyond_fourteen_hours():
    assert status_of(yf(T, 1000), [li(T + timedelta(hours=15), 1000)]) == "uncertain"


def test_uncertain_same_time_other_size():
    assert status_of(yf(T, 1000), [li(T, 2000)]) == "uncertain"


def test_uncertain_shifted_time_other_size():
    assert status_of(yf(T, 1000), [li(T + timedelta(hours=4, seconds=2), 2000)]) == "uncertain"


def test_uncertain_same_size_at_unrelated_time():
    assert status_of(yf(datetime(1970, 1, 1), 1000), [li(T, 1000)]) == "uncertain"


def test_new_when_nothing_near():
    assert status_of(yf(T, 1000), [li(T + timedelta(seconds=30), 2000)]) == "new"
    assert status_of(yf(T, 1000), []) == "new"


def test_new_when_no_capture_time_and_no_same_name_and_size():
    assert status_of(yf(None, 1000, path="DSLR/Туман/IMG_3603.JPG"), [li(T, 2000, name="IMG_3603.JPG")]) == "new"


def test_identical_when_no_capture_time_but_same_name_and_size():
    [m] = match_camera([yf(None, 1000, path="DSLR/Туман/IMG_3603.JPG")], [li(T, 1000, uuid="ABC", name="img_3603.jpg")])
    assert (m.status, m.lib_uuid) == ("identical", "ABC")


def test_no_capture_time_same_size_other_name_is_new():
    # The download is fingerprinted before import, which still catches a renamed exact copy
    assert status_of(yf(None, 1000, path="DSLR/IMG_0001.JPG"), [li(T, 1000, name="IMG_0002.JPG")]) == "new"


def test_unreadable_when_not_photo_or_video_without_capture_time():
    [m] = match_camera([yf(None, 1000, path="Фотокамера/order.pdf", kind="other")], [])
    assert (m.status, m.reason) == ("unreadable", "not a photo or video")


def test_unreadable_when_not_photo_or_video():
    assert status_of(yf(T, 1000, path="Фотокамера/notes.txt", kind="other"), []) == "unreadable"


def test_duplicate_in_yandex_keeps_disk_copy():
    a = make_yfile(area="photounlim", path="x.jpg", md5="M")
    b = make_yfile(path="Фотокамера/x.jpg", md5="M")
    assert [m.status for m in match_camera([a, b], [])] == ["duplicate-in-yandex", "new"]


def test_a_file_photos_cannot_take_never_hides_its_photo_twin():
    # The same bytes under another extension sort first; the photo must still reach Photos
    other = make_yfile(path="Фотокамера/Backup/IMG_1.dat", md5="M", kind="other")
    photo = make_yfile(path="Фотокамера/IMG_1.JPG", md5="M")
    assert [m.status for m in match_camera([other, photo], [])] == ["unreadable", "new"]


def test_md5_twins_keep_the_copy_in_an_event_folder():
    # Only that copy goes into an album, though the root copy sorts first by name
    root_copy = make_yfile(path="Фотокамера/2019-05-28 14-33-21.JPG", md5="M")
    event_copy = make_yfile(path="Фотокамера/Отпуск/IMG_1.JPG", md5="M")
    assert [m.status for m in match_camera([event_copy, root_copy], [])] == ["new", "duplicate-in-yandex"]


def test_md5_twins_keep_a_dated_copy_over_one_in_an_album():
    # A wrong date stays once imported, while an album can be filled by hand
    root_copy = make_yfile(path="Фотокамера/2019-05-28 14-33-21.PNG", md5="M", capture=None)
    event_copy = make_yfile(path="Фотокамера/Отпуск/Скрин.PNG", md5="M", capture=None)
    assert [m.status for m in match_camera([event_copy, root_copy], [])] == ["duplicate-in-yandex", "new"]


def test_md5_twins_keep_the_copy_already_in_photos():
    # Imported by a run that kept twins in another order: keeping the other would count it as new again
    root_copy = make_yfile(path="Фотокамера/IMG_1.PNG", md5="M", capture=None)
    event_copy = make_yfile(path="Фотокамера/Отпуск/Скрин.PNG", md5="M", capture=None)
    library = [li(T, root_copy.size, name="IMG_1.PNG")]
    ms = match_camera([event_copy, root_copy], library, in_photos={root_copy.key})
    assert [m.status for m in ms] == ["duplicate-in-yandex", "identical"]


def test_results_keep_input_order():
    files = [yf(T, 1, md5="a", path="Фотокамера/b.jpg"), yf(T, 2, md5="b", path="Фотокамера/a.jpg")]
    assert [m.file for m in match_camera(files, [])] == files


def test_burst_same_second_one_identical_one_uncertain():
    ms = match_camera([yf(T, 1000, md5="a", path="Фотокамера/1.jpg"), yf(T, 1500, md5="b", path="Фотокамера/2.jpg")], [li(T, 1000)])
    assert [m.status for m in ms] == ["identical", "uncertain"]


def test_reason_explains_uncertain():
    [m] = match_camera([yf(T, 2_100_000)], [li(T, 4_000_000, kind="video")])
    assert "video" in m.reason and "4.0 MB" in m.reason


def test_cross_duplicates():
    cam = make_yfile(path="Фотокамера/x.jpg", md5="M")
    doc = make_yfile(path="Документы/x.jpg", md5="M", kind="photo")
    other = make_yfile(path="Документы/y.pdf", md5="N", kind="other")
    assert cross_duplicates([cam, doc, other]) == [(cam, doc)]


def test_write_matches(tmp_path):
    files = [yf(T, 1000, md5="a", path="Фотокамера/1.jpg"), yf(T, 1500, md5="b", path="Фотокамера/2.jpg"), yf(None, 1, md5="c", path="Фотокамера/3.pdf", kind="other")]
    ms = match_camera(files, [li(T, 1000)])
    write_matches(tmp_path, ms)
    rows = list(csv.DictReader((tmp_path / "matches.csv").open(encoding="utf-8")))
    assert [r["status"] for r in rows] == ["identical", "uncertain", "unreadable"]
    assert set(rows[0]) == {"key", "status", "reason", "lib_uuid", "size", "capture", "md5"}
    assert rows[0]["md5"] == "a"  # the version of the file its verdict is about
    # An unreadable file (.psd, .rar) needs no decision: drive copies it to iCloud Drive
    review = list(csv.DictReader((tmp_path / "uncertain.csv").open(encoding="utf-8")))
    assert [r["status"] for r in review] == ["uncertain"]


def test_write_matches_leaves_the_last_files_whole_when_the_disk_fills(tmp_path, monkeypatch):
    files = [yf(T, 1000, md5="a", path="Фотокамера/1.jpg"), yf(T, 1500, md5="b", path="Фотокамера/2.jpg")]
    write_matches(tmp_path, match_camera(files, [li(T, 1000)]))
    before = (tmp_path / "matches.csv").read_bytes()
    real_writer = csv.writer

    class FillsUp:
        """A csv writer on a disk that fills up after the header."""

        def __init__(self, f):
            self.writer, self.rows = real_writer(f), 0

        def writerow(self, row):
            if self.rows:
                raise OSError(28, "No space left on device")
            self.rows += 1
            self.writer.writerow(row)

    monkeypatch.setattr(csv, "writer", FillsUp)
    with pytest.raises(OSError):
        write_matches(tmp_path, match_camera(files, []))
    assert (tmp_path / "matches.csv").read_bytes() == before


REVIEW_FILES = [yf(T, 1500, md5="a", path="Фотокамера/1.jpg"),yf(T, 1600, md5="b", path="Фотокамера/2.jpg"),
                yf(T, 1700, md5="c", path="Фотокамера/3.jpg")]


def _matched_for_review(out):
    write_matches(out / "photos", match_camera(REVIEW_FILES, [li(T, 1000)]))


def _statuses(out):
    return {r["key"]: r["status"] for r in read_matches(out)}


def test_read_matches_applies_decisions(tmp_path):
    _matched_for_review(tmp_path)
    write_decisions(tmp_path, {"disk:Фотокамера/1.jpg": "duplicate", "disk:Фотокамера/2.jpg": "import"})
    assert _statuses(tmp_path) == {"disk:Фотокамера/1.jpg": "identical", "disk:Фотокамера/2.jpg": "new",
                                   "disk:Фотокамера/3.jpg": "uncertain"}


def test_decisions_survive_a_new_match(tmp_path):
    _matched_for_review(tmp_path)
    write_decisions(tmp_path, {"disk:Фотокамера/2.jpg": "import"})
    _matched_for_review(tmp_path)
    assert _statuses(tmp_path)["disk:Фотокамера/2.jpg"] == "new"


def test_decision_never_changes_a_file_that_is_no_longer_uncertain(tmp_path):
    _matched_for_review(tmp_path)
    write_decisions(tmp_path, {"disk:Фотокамера/1.jpg": "import"})
    write_matches(tmp_path / "photos", match_camera(REVIEW_FILES, [li(T, 1500)]))  # now in the library
    assert _statuses(tmp_path)["disk:Фотокамера/1.jpg"] == "identical"


def test_read_decisions_accepts_a_file_saved_by_a_spreadsheet(tmp_path):
    (tmp_path / "photos").mkdir()
    (tmp_path / "photos/uncertain-reviewed.csv").write_bytes(
        "﻿key,status,decision\r\ndisk:a.jpg,uncertain, Import \r\ndisk:b.jpg,uncertain,DUPLICATE\r\n".encode())
    assert read_decisions(tmp_path) == {"disk:a.jpg": "import", "disk:b.jpg": "duplicate"}


def test_read_decisions_ignores_blanks_typos_and_a_missing_column(tmp_path):
    (tmp_path / "photos").mkdir()
    path = tmp_path / "photos/uncertain-reviewed.csv"
    path.write_text("key,decision\ndisk:a.jpg,\ndisk:b.jpg,dup\n", encoding="utf-8")
    assert read_decisions(tmp_path) == {}
    path.write_text("key,status\ndisk:a.jpg,uncertain\n", encoding="utf-8")
    assert read_decisions(tmp_path) == {}


def test_read_decisions_matches_a_key_saved_in_decomposed_unicode(tmp_path):
    (tmp_path / "photos").mkdir()
    decomposed = unicodedata.normalize("NFD", "disk:Й.jpg")
    (tmp_path / "photos/uncertain-reviewed.csv").write_text(f"key,decision\n{decomposed},import\n", encoding="utf-8")
    assert read_decisions(tmp_path) == {"disk:Й.jpg": "import"}


def test_decision_about_another_library_item_no_longer_applies(tmp_path):
    _matched_for_review(tmp_path)
    write_decisions(tmp_path, {"disk:Фотокамера/1.jpg": "duplicate", "disk:Фотокамера/2.jpg": "import"})
    write_matches(tmp_path / "photos", match_camera(REVIEW_FILES, [li(T, 1000, uuid="OTHER")]))
    assert read_decisions(tmp_path) == {}
    assert set(_statuses(tmp_path).values()) == {"uncertain"}


def test_decision_about_an_older_version_of_the_file_no_longer_applies(tmp_path):
    # Edited on Yandex since, "duplicate" would keep its new version out of Photos for good
    _matched_for_review(tmp_path)
    write_decisions(tmp_path, {"disk:Фотокамера/1.jpg": "duplicate", "disk:Фотокамера/2.jpg": "import"})
    edited = [yf(T, 1500, md5="a2", path="Фотокамера/1.jpg"), *REVIEW_FILES[1:]]
    write_matches(tmp_path / "photos", match_camera(edited, [li(T, 1000)]))
    assert read_decisions(tmp_path) == {"disk:Фотокамера/2.jpg": "import"}


def test_a_decision_holds_when_a_later_listing_has_no_checksum_for_the_file(tmp_path):
    # Yandex sometimes lists a file without one: that is no other version of it
    _matched_for_review(tmp_path)
    write_decisions(tmp_path, {"disk:Фотокамера/1.jpg": "duplicate"})
    no_checksum = [yf(T, 1500, md5="", path="Фотокамера/1.jpg"), *REVIEW_FILES[1:]]
    write_matches(tmp_path / "photos", match_camera(no_checksum, [li(T, 1000)]))
    assert read_decisions(tmp_path) == {"disk:Фотокамера/1.jpg": "duplicate"}

def test_a_decision_no_longer_holds_when_a_listing_without_a_checksum_shows_another_size(tmp_path):
    # Edited on Yandex: without the checksum, the size is what shows it
    _matched_for_review(tmp_path)
    write_decisions(tmp_path, {"disk:Фотокамера/1.jpg": "duplicate"})
    edited = [yf(T, 1700, md5="", path="Фотокамера/1.jpg"), *REVIEW_FILES[1:]]
    write_matches(tmp_path / "photos", match_camera(edited, [li(T, 1000)]))
    assert read_decisions(tmp_path) == {}

@pytest.mark.parametrize("separator", [";", "\t"])
def test_read_decisions_accepts_a_spreadsheets_other_separators(tmp_path, separator):
    (tmp_path / "photos").mkdir()
    (tmp_path / "photos/uncertain-reviewed.csv").write_text(
        f"key{separator}decision\ndisk:a,b.jpg{separator}import\n", encoding="utf-8")
    assert read_decisions(tmp_path) == {"disk:a,b.jpg": "import"}


def test_read_decisions_names_a_file_that_is_not_utf8(tmp_path):
    (tmp_path / "photos").mkdir()
    (tmp_path / "photos/uncertain-reviewed.csv").write_bytes("key,decision\ndisk:Фото.jpg,import\n".encode("cp1251"))
    with pytest.raises(ReviewFileError, match="uncertain-reviewed.csv.*UTF-8"):
        read_decisions(tmp_path)


def test_read_decisions_names_a_file_without_a_key_column(tmp_path):
    (tmp_path / "photos").mkdir()
    (tmp_path / "photos/uncertain-reviewed.csv").write_text("file,decision\ndisk:a.jpg,import\n", encoding="utf-8")
    with pytest.raises(ReviewFileError, match="uncertain-reviewed.csv.*key"):
        read_decisions(tmp_path)


def test_write_decisions_lists_every_uncertain_file_for_editing_by_hand(tmp_path):
    _matched_for_review(tmp_path)
    write_decisions(tmp_path, {"disk:Фотокамера/2.jpg": "import"})
    rows = list(csv.DictReader((tmp_path / "photos/uncertain-reviewed.csv").open(encoding="utf-8")))
    assert [(r["key"], r["decision"]) for r in rows] == [
        ("disk:Фотокамера/1.jpg", ""), ("disk:Фотокамера/2.jpg", "import"), ("disk:Фотокамера/3.jpg", "")]
    assert rows[0]["size"] == "1500" and rows[0]["lib_uuid"] == "L"


def test_read_matches_without_a_match_is_empty(tmp_path):
    assert read_matches(tmp_path) == []


@pytest.mark.parametrize("file, item", [
    (yf(T, 1000), li(T, 1000)),
    (yf(None, 700, path="Фотокамера/IMG_1.PNG"), li(T, 700, name="IMG_1.PNG")),
])
def test_a_file_changed_on_yandex_since_it_arrived_is_reviewed_beside_the_library_item(file, item):
    # An edit can keep the size, so the item at its time and size may be its own older version
    [match] = match_camera([file], [item], changed={file.key})
    assert (match.status, match.lib_uuid) == ("uncertain", "L") and "changed on Yandex" in match.reason
