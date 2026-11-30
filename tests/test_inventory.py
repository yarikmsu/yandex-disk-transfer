import locale
import unicodedata
from datetime import datetime

import pytest

from conftest import make_yfile
from ydisk.inventory import (avi_capture, capture_from_exif, kind_of, read_files_csv, use_camera_folders,
                             use_given_dates, write_files_csv)

# The start of a Canon PowerShot AVI: its capture time sits in an IDIT chunk, 26 bytes long
CANON_AVI = b"RIFF\x00\x00\x00\x00AVI LIST\x00\x00\x00\x00hdrlIDIT\x1a\x00\x00\x00SAT SEP 18 16:27:05 2010\n\x00LIST"


def test_kind_of():
    assert kind_of("a.HEIC") == "photo" and kind_of("b.jpeg") == "photo" and kind_of("c.NEF") == "photo"
    assert kind_of("d.MOV") == "video" and kind_of("e.mp4") == "video"
    assert kind_of("f.pdf") == "other" and kind_of("noext") == "other"


@pytest.mark.parametrize("name", ["IMG_0001.CR3", "a.crw", "P1.ORF", "P1.RW2", "DSCF1.RAF", "IMGP1.PEF", "S1.SRW", "D1.NRW"])
def test_camera_raw_files_photos_takes_are_photos(name):
    # As "other" they would go to iCloud Drive instead of Photos, with no word about it
    assert kind_of(name) == "photo"


@pytest.mark.parametrize("name", ["00001.MTS", "00001.m2ts", "MOV001.MPG", "clip.mpeg"])
def test_camcorder_videos_are_videos(name):
    # Like an AVI, one macOS can't play is converted with --convert-videos
    assert kind_of(name) == "video"


def test_capture_from_exif_is_naive_utc():
    assert capture_from_exif("2019-05-28T11:33:21+00:00") == datetime(2019, 5, 28, 11, 33, 21)
    assert capture_from_exif("2019-05-28T14:33:21+03:00") == datetime(2019, 5, 28, 11, 33, 21)


def test_capture_from_exif_rejects_missing_or_garbage():
    assert capture_from_exif(None) is None
    assert capture_from_exif("garbage") is None


def test_is_camera():
    assert make_yfile(path="Фотокамера/x.jpg").is_camera
    assert make_yfile(path="Фотокамера/Скалы/x.jpg").is_camera
    assert make_yfile(path="Camera Uploads/x.jpg").is_camera
    assert not make_yfile(path="Документы/x.pdf").is_camera
    assert not make_yfile(path="Фотокамера.txt").is_camera


def test_extra_camera_folders_add_to_the_default_ones():
    use_camera_folders(["DSLR"])
    assert make_yfile(path="DSLR/2011 Туман/IMG_3603.JPG").is_camera
    assert make_yfile(path="Фотокамера/x.jpg").is_camera
    assert not make_yfile(path="Документы/x.pdf").is_camera


def test_extra_camera_folders_are_replaced_not_accumulated():
    use_camera_folders(["DSLR"])
    use_camera_folders([])
    assert not make_yfile(path="DSLR/IMG_3603.JPG").is_camera


def test_key():
    assert make_yfile(path="Документы/a.pdf").key == "disk:Документы/a.pdf"


def test_paths_are_nfc(tmp_path):
    nfd = unicodedata.normalize("NFD", "Документы/отчёт (1).pdf")
    write_files_csv(tmp_path / "f.csv", [make_yfile(path=nfd)])
    [back] = read_files_csv(tmp_path / "f.csv")
    assert back.path == nfd and back.key == "disk:" + unicodedata.normalize("NFC", nfd)


def test_csv_round_trip(tmp_path):
    files = [make_yfile(), make_yfile(path="Фотокамера/b.mov", kind="video", capture=None)]
    write_files_csv(tmp_path / "f.csv", files)
    assert read_files_csv(tmp_path / "f.csv") == files


def test_write_is_atomic(tmp_path):
    target = tmp_path / "f.csv"
    write_files_csv(target, [make_yfile()])
    assert [p.name for p in tmp_path.iterdir()] == ["f.csv"]


def test_key_is_nfc_but_path_keeps_yandex_spelling():
    nfd = unicodedata.normalize("NFD", "Документы/Счёт за май.pdf")
    f = make_yfile(path=nfd)
    assert f.path == nfd
    assert f.key == "disk:" + unicodedata.normalize("NFC", nfd)
    assert f.local_path == unicodedata.normalize("NFC", nfd)


def test_shown_time_comes_from_a_dated_camera_name():
    f = make_yfile(path="Фотокамера/2016-03-08 11-22-33.PNG", capture=datetime(2016, 3, 8, 8, 22, 33))
    assert f.shown_time == datetime(2016, 3, 8, 11, 22, 33)


def test_shown_time_comes_from_a_name_with_dots_in_the_time():
    # How Dropbox named camera uploads; one moved to Yandex as a plain file has no capture time there
    f = make_yfile(path="Фотокамера/Тир/2014-04-19 16.05.31.jpg", capture=None)
    assert f.shown_time == datetime(2014, 4, 19, 16, 5, 31)


@pytest.mark.parametrize("name", ["IMG_20170923_081544.jpg", "VID_20170923_081544.mp4", "20170923_081544.jpg",
                                  "IMG_20170923_081544_1.jpg"])
def test_shown_time_comes_from_an_android_cameras_name(name):
    assert make_yfile(path=f"Фотокамера/{name}", capture=None).shown_time == datetime(2017, 9, 23, 8, 15, 44)


@pytest.mark.parametrize("name", ["2014-04-19 16.05-31.jpg", "PXL_20170923_081544123.jpg", "IMG_201709230_81544.jpg",
                                  "IMG_20170923_0815.jpg"])
def test_shown_time_ignores_names_that_only_look_dated(name):
    # Mixed separators; a Pixel's name, with milliseconds, is in UTC; digits in other groups
    assert make_yfile(path=f"Фотокамера/{name}", capture=None).shown_time is None


@pytest.mark.parametrize("name", ["2014-04-19 16.05.31.jpg", "IMG_20140419_160531.jpg"])
def test_shown_time_takes_the_name_over_yandexs_capture_time(name):
    # Moscow was UTC+4 then, so Yandex's capture time reads an hour from the name, which Photos agrees with
    f = make_yfile(path=f"Фотокамера/{name}", capture=datetime(2014, 4, 19, 11, 5, 31))
    assert f.shown_time == datetime(2014, 4, 19, 16, 5, 31)


@pytest.mark.parametrize("name", ["IMG_20170230_081544.jpg", "IMG_20991231_235959.jpg", "IMG_00010101_000000.jpg",
                                  "0001-01-01 00-00-00.jpg", "1899-12-31 23.59.59.jpg"])
def test_shown_time_ignores_a_name_date_that_cannot_be_right(name):
    # One that doesn't exist, hasn't come yet, or is before 1900, the bound folder dates have too;
    # year 1 would also break setting the file's date
    assert make_yfile(path=f"Фотокамера/{name}", capture=None).shown_time is None
    with_capture = make_yfile(path=f"Фотокамера/{name}", capture=datetime(2017, 2, 28, 5, 15, 44))
    assert with_capture.shown_time == datetime(2017, 2, 28, 8, 15, 44)


def test_a_date_given_by_hand_comes_before_any_other():
    dated = make_yfile(path="Фотокамера/2016-03-08 11-22-33.PNG")
    use_given_dates({dated.key: datetime(2005, 3, 13, 12)})
    assert dated.shown_time == datetime(2005, 3, 13, 12)
    assert make_yfile(path="Фотокамера/scan.PNG", capture=None).shown_time is None


def test_shown_time_without_dated_name_undoes_yandex_moscow_conversion():
    # Moscow was UTC+4 in 2013
    f = make_yfile(path="Фотокамера/IMG_0001.PNG", capture=datetime(2013, 11, 17, 10, 5, 51))
    assert f.shown_time == datetime(2013, 11, 17, 14, 5, 51)


def test_shown_time_is_none_without_capture():
    assert make_yfile(path="Фотокамера/IMG_0001.PNG", capture=None).shown_time is None


def test_shown_time_ignores_a_name_with_a_date_that_does_not_exist():
    assert make_yfile(path="Фотокамера/2019-02-30 12-00-00.jpg", capture=None).shown_time is None
    with_capture = make_yfile(path="Фотокамера/2019-02-30 12-00-00.jpg", capture=datetime(2019, 3, 1, 9))
    assert with_capture.shown_time == datetime(2019, 3, 1, 12)


def test_avi_capture_reads_the_cameras_idit_chunk(tmp_path):
    (tmp_path / "MVI_3331.AVI").write_bytes(CANON_AVI)
    assert avi_capture(tmp_path / "MVI_3331.AVI") == datetime(2010, 9, 18, 16, 27, 5)


@pytest.fixture
def mac_set_to_russian():
    # Importing osxphotos switches the program to the Mac's language, so dates are read in it
    saved = locale.setlocale(locale.LC_TIME)
    try:
        locale.setlocale(locale.LC_TIME, "ru_RU.UTF-8")
    except locale.Error:
        pytest.skip("this Mac has no Russian locale")
    yield
    locale.setlocale(locale.LC_TIME, saved)


def test_avi_capture_reads_the_cameras_english_date_on_a_mac_set_to_russian(tmp_path, mac_set_to_russian):
    (tmp_path / "MVI_3331.AVI").write_bytes(CANON_AVI)
    assert avi_capture(tmp_path / "MVI_3331.AVI") == datetime(2010, 9, 18, 16, 27, 5)


def test_avi_capture_reads_numeric_idit_dates(tmp_path):
    (tmp_path / "DSCN0001.AVI").write_bytes(b"RIFF\x00\x00\x00\x00AVI IDIT\x14\x00\x00\x002004:07:22 15:08:19\x00")
    assert avi_capture(tmp_path / "DSCN0001.AVI") == datetime(2004, 7, 22, 15, 8, 19)


def test_avi_capture_is_none_without_a_readable_date(tmp_path):
    (tmp_path / "reencoded.avi").write_bytes(b"RIFF\x00\x00\x00\x00AVI LIST\x00\x00\x00\x00hdrlavih")
    (tmp_path / "garbled.avi").write_bytes(b"RIFF\x00\x00\x00\x00AVI IDIT\x05\x00\x00\x00hello")
    assert avi_capture(tmp_path / "reencoded.avi") is None and avi_capture(tmp_path / "garbled.avi") is None
