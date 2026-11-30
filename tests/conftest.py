import io
import json
import socket
import urllib.error
from datetime import datetime

import pytest

from ydisk import library, paths
from ydisk.inventory import YFile, use_camera_folders, use_given_dates


@pytest.fixture(autouse=True)
def icloud_drive_of_its_own(monkeypatch, tmp_path_factory):
    # Else match and status would look at this Mac's own iCloud Drive; a test that needs one sets its own
    monkeypatch.setattr(paths, "ICLOUD_DRIVE", tmp_path_factory.mktemp("CloudDocs"))


@pytest.fixture(autouse=True)
def default_camera_folders():
    yield
    use_camera_folders([])
    use_given_dates({})


@pytest.fixture(autouse=True)
def fresh_photos_launch(monkeypatch):
    monkeypatch.setattr(library, "_album_changes", 0)


@pytest.fixture(autouse=True)
def lookups_put_back(monkeypatch):
    # A YandexClient made without an opener forces IPv4 for Yandex's hosts for the whole process;
    # left so, every test after it would run with that lookup
    monkeypatch.setattr(socket, "getaddrinfo", socket.getaddrinfo)


class FakeOpener:
    """Stands in for urlopen: `handler(url)` returns a dict (JSON), bytes, or an exception to raise."""

    def __init__(self, handler):
        self.handler = handler
        self.requests = []

    def __call__(self, request, timeout=None):
        url = request if isinstance(request, str) else request.full_url
        self.requests.append(request)
        result = self.handler(url)
        if isinstance(result, Exception):
            raise result
        body = json.dumps(result).encode() if isinstance(result, dict) else result
        return io.BytesIO(body)


def http_error(code: int, body: bytes = b"{}") -> urllib.error.HTTPError:
    return urllib.error.HTTPError("https://x", code, "err", {}, io.BytesIO(body))


def make_yfile(**overrides) -> YFile:
    fields = dict(
        area="disk",
        path="Фотокамера/2019-05-28 14-33-21.JPG",
        size=1000,
        md5="m1",
        kind="photo",
        capture=datetime(2019, 5, 28, 11, 33, 21),
    )
    fields.update(overrides)
    return YFile(**fields)


def make_jpeg(path, exif=None, gps=None):
    """A 1-pixel JPEG written by macOS itself, with these EXIF and GPS properties."""
    import Quartz
    from Foundation import NSURL
    context = Quartz.CGBitmapContextCreate(None, 1, 1, 8, 4, Quartz.CGColorSpaceCreateDeviceRGB(),
                                           Quartz.kCGImageAlphaPremultipliedLast)
    dest = Quartz.CGImageDestinationCreateWithURL(NSURL.fileURLWithPath_(str(path)), "public.jpeg", 1, None)
    props = {}
    if exif:
        props[Quartz.kCGImagePropertyExifDictionary] = exif
    if gps:
        props[Quartz.kCGImagePropertyGPSDictionary] = gps
    Quartz.CGImageDestinationAddImage(dest, Quartz.CGBitmapContextCreateImage(context), props or None)
    Quartz.CGImageDestinationFinalize(dest)
    return path
