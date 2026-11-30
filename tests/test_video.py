from datetime import datetime
from types import SimpleNamespace

import pytest

from ydisk.video import convert, convert_args


def test_convert_args_write_the_capture_time_where_photos_reads_it():
    args = convert_args("ffmpeg", "in.avi", "out.mp4", datetime(2014, 6, 21, 9, 12, 34))
    assert args[0] == "ffmpeg" and args[-1] == "out.mp4" and "creation_time=2014-06-21T09:12:34Z" in args
    assert "creation_time" not in " ".join(convert_args("ffmpeg", "in.avi", "out.mp4", None))


def test_convert_raises_with_ffmpegs_complaint():
    def run(args, **kwargs):
        return SimpleNamespace(returncode=1, stderr="in.avi: Invalid data found when processing input\nmore")

    with pytest.raises(RuntimeError, match="ffmpeg: in.avi: Invalid data found"):
        convert("ffmpeg", "in.avi", "out.mp4", None, run=run)


def _ffmpeg_exits(returncode, stderr=""):
    def run(args, **kwargs):
        return SimpleNamespace(returncode=returncode, stderr=stderr)
    return run


def test_convert_stopped_by_a_full_disk_is_an_os_error():
    # Tried again on the next run, unlike a video ffmpeg can't read
    stderr = "[mp4 @ 0x7f8] av_interleaved_write_frame(): No space left on device\nError writing trailer"
    with pytest.raises(OSError, match="No space left on device"):
        convert("ffmpeg", "in.avi", "out.mp4", None, run=_ffmpeg_exits(1, stderr))


def test_convert_killed_by_a_signal_is_an_os_error():
    with pytest.raises(OSError, match="signal 9"):
        convert("ffmpeg", "in.avi", "out.mp4", None, run=_ffmpeg_exits(-9))
