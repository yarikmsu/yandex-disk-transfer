import pytest

from conftest import make_yfile
from ydisk.space import GB, fits_icloud, human, next_batch, parse_size, space_stop_message


def test_parse_size():
    assert parse_size("1.5T") == 1_500_000_000_000
    assert parse_size("500G") == 500 * GB
    assert parse_size("64GB") == 64 * GB
    assert parse_size("750 mb") == 750_000_000


@pytest.mark.parametrize("text", ["lots", "1.5.T", ".", "1.2.3T"])
def test_parse_size_rejects_garbage_with_examples(text):
    with pytest.raises(ValueError, match="Not a size.*examples: 1.5T, 500G"):
        parse_size(text)


def test_parse_size_takes_a_size_without_a_leading_zero():
    assert parse_size(".5T") == 500 * GB


def test_human():
    assert human(8_490_000_000) == "8.5 GB"
    assert human(1_500_000_000_000) == "1.5 TB"
    assert human(512_000) == "0.5 MB"


def test_next_batch_respects_margin_and_half_free():
    files = [make_yfile(size=2 * GB, md5=str(i), path=f"Фотокамера/{i}.jpg") for i in range(5)]
    assert len(next_batch(files, free=25 * GB, cap=5 * GB)) == 2  # (25-15)//2 = 5 GB
    assert next_batch(files, free=15 * GB) == []


def test_next_batch_caps_size():
    files = [make_yfile(size=GB, md5=str(i), path=f"Фотокамера/{i}.jpg") for i in range(10)]
    assert len(next_batch(files, free=90 * GB, cap=5 * GB)) == 5


def test_next_batch_single_big_file():
    big = make_yfile(size=6 * GB)
    assert next_batch([big], free=40 * GB, cap=5 * GB) == [big]
    assert next_batch([big], free=20 * GB, cap=5 * GB) == []


def _two_gb(kind, suffix):
    return [make_yfile(size=2 * GB, kind=kind, md5=str(i), path=f"Фотокамера/{i}.{suffix}") for i in range(5)]


def test_next_batch_leaves_room_for_the_mp4s_of_videos_it_converts():
    # All of a batch's MP4s are made before its first import: the download, the MP4, Photos' copy
    videos = _two_gb("video", "avi")
    assert len(next_batch(videos, free=27 * GB, cap=10 * GB)) == 3  # 12 GB usable, 4 GB each
    assert len(next_batch(videos, free=27 * GB, cap=10 * GB, converting=True)) == 2  # 6 GB each


def test_next_batch_plans_two_copies_of_a_photo_even_when_converting():
    assert len(next_batch(_two_gb("photo", "jpg"), free=27 * GB, cap=10 * GB, converting=True)) == 3


def test_next_batch_single_big_video_needs_room_for_its_mp4():
    big = make_yfile(size=6 * GB, kind="video", path="Фотокамера/big.avi")
    assert next_batch([big], free=30 * GB) == [big]
    assert next_batch([big], free=30 * GB, converting=True) == []


def test_fits_icloud():
    assert fits_icloud(10 * GB, 11 * GB)
    assert not fits_icloud(10 * GB, 9 * GB)


def test_next_batch_passes_over_a_file_with_no_room_even_alone():
    # Else every run would stop at it, and no file after it would ever come over
    big = make_yfile(size=30 * GB, kind="video", path="Фотокамера/big.mov", md5="big")
    small = [make_yfile(size=GB, md5=str(i), path=f"Фотокамера/{i}.jpg") for i in range(3)]
    assert next_batch([big, *small], free=50 * GB) == small


def test_the_no_room_note_leaves_out_a_free_amount_it_could_not_measure():
    # A disk unplugged since can't be measured, and a made-up amount would mislead
    assert space_stop_message(None, 2) == ("Not enough free disk space for 2 files (15.0 GB kept in reserve). "
                                           "Free up space on this Mac, then run this again.")
