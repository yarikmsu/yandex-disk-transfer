"""Videos Photos refuses, converted to MP4 with ffmpeg."""

import errno
import os
import shutil
import subprocess
from datetime import datetime
from functools import partial
from typing import Callable


def convert_args(ffmpeg: str, src, dest, taken: datetime | None) -> list[str]:
    args = [ffmpeg, "-nostdin", "-loglevel", "error", "-y", "-i", str(src), "-map", "0:v:0", "-map", "0:a:0?",
            "-c:v", "libx264", "-crf", "18", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k",
            "-movflags", "+faststart"]
    if taken:
        # Photos dates a video by this; com.apple.quicktime.creationdate written by ffmpeg is ignored
        args += ["-metadata", f"creation_time={taken:%Y-%m-%dT%H:%M:%S}Z"]
    return args + [str(dest)]


def convert(ffmpeg: str, src, dest, taken: datetime | None, run=subprocess.run) -> None:
    """RuntimeError if ffmpeg can't convert the video; OSError if the Mac stopped it (a full disk,
    or killed), which is worth trying again."""
    done = run(convert_args(ffmpeg, src, dest, taken), capture_output=True, text=True)
    if done.returncode == 0:
        return
    if done.returncode < 0:
        raise OSError(f"ffmpeg was stopped by signal {-done.returncode}")
    if (full := os.strerror(errno.ENOSPC)) in done.stderr:
        raise OSError(errno.ENOSPC, f"ffmpeg: {full}")
    raise RuntimeError(f"ffmpeg: {(done.stderr.strip().splitlines() or ['failed'])[0]}")


def converter() -> Callable | None:
    """convert(src, dest, taken) using the ffmpeg on PATH, or None if there is none."""
    ffmpeg = shutil.which("ffmpeg")
    return partial(convert, ffmpeg) if ffmpeg else None
