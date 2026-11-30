from datetime import datetime, timezone

import pytest

from conftest import make_yfile
from ydisk import dating
from ydisk.dating import Neighbours
from ydisk.library import LibItem


def taken_near(f, files, library):
    return Neighbours(files, library).taken_near(f)


def waits_for(f, files, library, awaited):
    return Neighbours(files, library).waits_for(f, awaited)

EVENT = "Compact/2014.06.21 Аквапарк"
VIDEO = make_yfile(path=f"{EVENT}/mvi_4181_.avi", size=500, kind="video", capture=None)


def photo(name, size=100, folder=EVENT):
    return make_yfile(path=f"{folder}/{name}", size=size, capture=None)


def in_library(f, capture):
    return LibItem(f"U-{f.path}", capture, f.size, None, "photo", f.path.rsplit("/", 1)[-1])


def test_waits_for_a_closer_photo_still_on_its_way():
    closer, farther = photo("IMG_4182.JPG"), photo("IMG_4148.JPG")
    library = [in_library(farther, datetime(2014, 6, 21, 8))]
    assert waits_for(VIDEO, [closer, farther], library, {closer.key})


def test_does_not_wait_for_a_photo_farther_than_one_photos_has():
    closer, farther = photo("IMG_4182.JPG"), photo("IMG_4148.JPG")
    library = [in_library(closer, datetime(2014, 6, 21, 9))]
    assert not waits_for(VIDEO, [closer, farther], library, {farther.key})


def test_does_not_wait_when_nothing_is_on_its_way():
    assert not waits_for(VIDEO, [photo("IMG_4182.JPG")], [], set())


def test_a_file_with_no_number_never_waits():
    unnumbered = photo("panorama.jpg")
    assert not waits_for(unnumbered, [photo("IMG_4182.JPG")], [], {photo("IMG_4182.JPG").key})


def test_taken_near_uses_the_closest_numbered_photo_in_the_same_folder():
    # Cameras number photos and videos with one counter, so IMG_4182 was taken right after MVI_4181
    near, far = photo("IMG_4182.JPG"), photo("IMG_4148.JPG")
    library = [in_library(near, datetime(2014, 6, 21, 9, 12)), in_library(far, datetime(2014, 6, 21, 8, 0))]
    assert taken_near(VIDEO, [far, near, VIDEO], library) == datetime(2014, 6, 21, 9, 12)


def test_taken_near_skips_photos_photos_does_not_have():
    missing, next_one = photo("IMG_4180.JPG"), photo("IMG_4188.JPG")
    assert taken_near(VIDEO, [missing, next_one], [in_library(next_one, datetime(2014, 6, 21, 9, 30))]) == datetime(2014, 6, 21, 9, 30)


def test_taken_near_needs_the_same_name_and_size():
    same_name = photo("IMG_4182.JPG", size=100)
    other_copy = LibItem("U", datetime(2015, 1, 1), 999, None, "photo", "IMG_4182.JPG")  # another camera's IMG_4182
    assert taken_near(VIDEO, [same_name], [other_copy]) == datetime(2014, 6, 21, 12).astimezone(timezone.utc).replace(tzinfo=None)


def test_taken_near_ignores_other_folders():
    elsewhere = photo("IMG_4182.JPG", folder="Compact/2014.01.03 Каток")
    library = [in_library(elsewhere, datetime(2014, 1, 3, 10))]
    assert taken_near(VIDEO, [elsewhere], library) == datetime(2014, 6, 21, 12).astimezone(timezone.utc).replace(tzinfo=None)


def test_taken_near_falls_back_to_noon_of_the_folders_date():
    assert taken_near(VIDEO, [], []) == datetime(2014, 6, 21, 12).astimezone(timezone.utc).replace(tzinfo=None)


def _noon(year, month, day):
    return datetime(year, month, day, 12).astimezone(timezone.utc).replace(tzinfo=None)


def test_taken_near_reads_a_year_in_the_folder_name():
    # Folders of scanned prints often name only a year
    assert taken_near(photo("File0001.jpg", folder="Old photos/Дача 2005"), [], []) == _noon(2005, 1, 1)


def test_taken_near_reads_the_first_year_of_a_range():
    assert taken_near(photo("File0001.jpg", folder="Old photos/2002-2003"), [], []) == _noon(2002, 1, 1)


def test_taken_near_reads_a_month_and_year_in_the_folder_name():
    assert taken_near(photo("File0042_2.jpg", folder="Old photos/Пляж 08.2003"), [], []) == _noon(2003, 8, 1)


@pytest.mark.parametrize("folder, day", [
    ("DSLR/2019-05-28 Picnic", (2019, 5, 28)),
    ("DSLR/2019_05_28 Picnic", (2019, 5, 28)),
    ("Compact/21.06.2014 Аквапарк", (2014, 6, 21)),  # the Russian order, day first
    ("Compact/2013.04-05 Ремонт", (2013, 4, 1)),  # a year and month, then the month it ended
])
def test_taken_near_reads_other_ways_of_writing_a_date(folder, day):
    assert taken_near(photo("pano.jpg", folder=folder), [], []) == _noon(*day)


def test_taken_near_reads_a_dash_after_a_year_as_a_range_not_a_month():
    # "2009-10" is the school year 2009-2010 as often as October 2009
    assert taken_near(photo("1.jpg", folder="Old photos/2009-10 Школа"), [], []) == _noon(2009, 1, 1)


def test_taken_near_falls_back_to_the_year_of_a_date_that_does_not_exist():
    # Day and month swapped; datetime() would raise and stop the whole run
    assert taken_near(photo("1.jpg", folder="Compact/2010.31.12 Новый год"), [], []) == _noon(2010, 1, 1)


@pytest.mark.parametrize("folder, day", [
    ("Canon 2010/2012 Зайцы", (2012, 1, 1)),
    ("Фото 2010.01.01/Дача 2005", (2005, 1, 1)),  # an exact date there doesn't win either
])
def test_taken_near_goes_by_the_event_folder_before_the_camera_folder(folder, day):
    # A camera folder's name says when it was started; the event folder inside it says when this was
    assert taken_near(photo("pano.jpg", folder=folder), [], []) == _noon(*day)


def test_taken_near_falls_back_to_the_camera_folders_name():
    assert taken_near(photo("pano.jpg", folder="Canon 2010/Зайцы"), [], []) == _noon(2010, 1, 1)


@pytest.mark.parametrize("folder", [
    "Compact/Панорама 360",
    "Compact/Обои 1920x1080",  # a screen size
    "Canon 2000D",  # a camera model
    "Nikon D2000",
    "Compact/Pano 2048px",
    "Compact/Поездка 2099",  # still to come, so not when anything was taken
])
def test_taken_near_ignores_numbers_that_are_not_years(folder):
    # A date stays once imported, so a wrong one is worse than none
    assert taken_near(photo("1.jpg", folder=folder), [], []) is None


def test_taken_near_reads_a_year_with_the_russian_word_for_year_after_it():
    assert taken_near(photo("1.jpg", folder="Old photos/Лето 2005г"), [], []) == _noon(2005, 1, 1)


def test_taken_near_is_none_without_any_clue():
    assert taken_near(make_yfile(path="Видео/clip.avi", kind="video", capture=None), [], []) is None


def test_taken_near_dates_a_name_without_a_camera_counter_by_its_folder():
    # Someone named these 1.jpg, 2.jpg...; the _1 of a friend's copy IMG_3507_1.jpg is not a counter either
    event = "Compact/2007.03.04-12 Встреча"
    plain = photo("1.jpg", folder=f"{event}/с телефона")
    copy = photo("IMG_3507_1.jpg", folder=f"{event}/фото друга")
    library = [in_library(copy, datetime(2006, 3, 11, 10, 40))]
    assert taken_near(plain, [plain, copy], library) == datetime(2007, 3, 4, 12).astimezone(timezone.utc).replace(tzinfo=None)


def test_taken_near_reads_the_counter_of_a_numbered_copy():
    copy, original, other = photo("IMG_4182_1.jpg"), photo("IMG_4182.JPG"), photo("2.jpg")
    library = [in_library(original, datetime(2014, 6, 21, 9, 12)), in_library(other, datetime(2014, 6, 21, 18))]
    assert taken_near(copy, [copy, original, other], library) == datetime(2014, 6, 21, 9, 12)


def test_taken_near_searches_the_whole_event_folder():
    # A stitched panorama sits in the event folder, the photos it was made from in Originals/
    event = "DSLR/2015.09.10-11 Зайцы"
    pano = photo("IMG_4072-IMG_4074.jpg", folder=event)
    source = photo("IMG_4074.JPG", folder=f"{event}/Originals")
    assert taken_near(pano, [pano, source], [in_library(source, datetime(2015, 9, 10, 19, 41, 37))]) == datetime(2015, 9, 10, 19, 41, 37)


def test_zones_give_the_zone_of_the_located_photo_taken_nearest():
    library = [LibItem("M", datetime(2012, 11, 13, 18), 1, None, "photo", "IMG_1.JPG", located_offset=4 * 3600),
               LibItem("P", datetime(2012, 11, 15, 5), 1, None, "photo", "IMG_2.JPG", located_offset=-5 * 3600),
               # No location: its zone may only be the one of the Mac it was imported on
               LibItem("N", datetime(2012, 11, 14, 9), 1, None, "photo", "IMG_3.JPG")]
    zones = dating.Zones(library)
    assert zones.offset_near(datetime(2012, 11, 14, 2, 20)) == 4 * 3600  # 22:00 local the day before
    assert zones.offset_near(datetime(2012, 11, 14, 20)) == -5 * 3600  # midnight local the day after
    assert zones.offset_near(datetime(2012, 11, 17)) is None  # more than a day from either
    zones.add(datetime(2012, 11, 16, 12), 2 * 3600)
    assert zones.offset_near(datetime(2012, 11, 17)) == 2 * 3600
