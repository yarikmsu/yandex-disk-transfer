import errno
import hashlib
import io
import json
import socket
import threading
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from conftest import FakeOpener, http_error, make_yfile
from ydisk import yandex
from ydisk.yandex import ChecksumError, YandexClient, YandexError, get_token, ipv4_for_yandex


def test_get_token_reads_env(tmp_path):
    env = tmp_path / ".env"
    env.write_text("# comment\nYANDEX_TOKEN=y0_abc\n")
    assert get_token(env) == "y0_abc"


@pytest.mark.parametrize("content", [
    'YANDEX_TOKEN="y0_abc"\n',
    "YANDEX_TOKEN='y0_abc'\n",
    "export YANDEX_TOKEN=y0_abc\n",  # written like a shell file
    "﻿YANDEX_TOKEN=y0_abc\n",  # TextEdit and some Windows editors start a file with a BOM
])
def test_get_token_reads_the_token_however_the_line_is_written(tmp_path, content):
    # A quote sent as part of the token would be refused, and the message would ask for a new one
    env = tmp_path / ".env"
    env.write_text(content, encoding="utf-8")
    assert get_token(env) == "y0_abc"


@pytest.mark.parametrize("content", [None, "YANDEX_TOKEN=paste_here\n", "OTHER=1\n"])
def test_get_token_missing_says_how_to_fix(tmp_path, content):
    env = tmp_path / ".env"
    if content is not None:
        env.write_text(content)
    with pytest.raises(YandexError, match="poligon"):
        get_token(env)


def _item(path, type_="file", size=3, md5="m", exif=None):
    name = path.rsplit("/", 1)[-1]
    return {"name": name, "path": "disk:/" + path, "type": type_, "size": size, "md5": md5, "exif": exif or {}}


def _listing(url):
    q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    path, offset = q["path"][0], int(q.get("offset", ["0"])[0])
    pages = {
        ("disk:/", 0): ([_item("Фотокамера", "dir")], 2),
        ("disk:/", 1): ([_item("Документы", "dir")], 2),
        ("disk:/Фотокамера", 0): ([_item("Фотокамера/2019-05-28 14-33-21.JPG", exif={"date_time": "2019-05-28T11:33:21+00:00"})], 3),
        ("disk:/Фотокамера", 1): ([_item("Фотокамера/sub", "dir")], 3),
        ("disk:/Фотокамера", 2): ([_item("Фотокамера/x.mov")], 3),
        ("disk:/Фотокамера/sub", 0): ([_item("Фотокамера/sub/a.heic")], 1),
        ("disk:/Документы", 0): ([_item("Документы/a.pdf")], 1),
    }
    items, total = pages[(path, offset)]
    return {"_embedded": {"items": items, "total": total, "limit": 1}}


def test_list_area_walks_folders_and_pages():
    opener = FakeOpener(_listing)
    files = list(YandexClient("T", opener=opener, page_size=1).list_area("disk"))
    assert sorted(f.path for f in files) == [
        "Документы/a.pdf", "Фотокамера/2019-05-28 14-33-21.JPG", "Фотокамера/sub/a.heic", "Фотокамера/x.mov",
    ]
    assert all(r.get_method() == "GET" for r in opener.requests)
    assert all(r.get_header("Authorization") == "OAuth T" for r in opener.requests)


def test_listing_misses_nothing_when_yandex_sends_fewer_items_than_asked():
    # _listing answers one item per page; skipping ahead by the page size asked for would miss half
    files = list(YandexClient("T", opener=FakeOpener(_listing), page_size=2).list_area("disk"))
    assert len(files) == 4


def test_listing_stops_at_an_empty_page():
    page = {"_embedded": {"items": [], "total": 5, "limit": 1000}}
    assert list(YandexClient("T", opener=FakeOpener(lambda url: page)).list_area("disk")) == []


def test_list_area_sets_capture_kind_and_md5():
    files = {f.path: f for f in YandexClient("T", opener=FakeOpener(_listing), page_size=1).list_area("disk")}
    photo = files["Фотокамера/2019-05-28 14-33-21.JPG"]
    assert (photo.capture, photo.kind, photo.md5, photo.size) == (datetime(2019, 5, 28, 11, 33, 21), "photo", "m", 3)
    assert files["Фотокамера/x.mov"].kind == "video" and files["Фотокамера/x.mov"].capture is None


def test_unauthorized_mentions_token():
    with pytest.raises(YandexError, match="token"):
        list(YandexClient("T", opener=FakeOpener(lambda url: http_error(401))).list_area("disk"))


def test_unauthorized_names_the_env_file_the_token_came_from():
    # With several accounts, fixing .env would replace another account's working token
    client = YandexClient("T", opener=FakeOpener(lambda url: http_error(401)), env=Path(".env.disk3"))
    with pytest.raises(YandexError, match=r"token in \.env\.disk3"):
        client.disk_info()


def test_missing_token_says_to_fill_in_the_env_file_given(tmp_path):
    with pytest.raises(YandexError, match=r"env\.example to .*\.env\.disk2"):
        get_token(tmp_path / ".env.disk2")


def _download_handler(body):
    def handler(url):
        if "resources/download" in url:
            return {"href": "https://downloader.disk.yandex.ru/file"}
        return body
    return handler


def test_download_verifies_md5(tmp_path):
    f = make_yfile(md5=hashlib.md5(b"abc").hexdigest(), size=3)
    YandexClient("T", opener=FakeOpener(_download_handler(b"abc"))).download(f, tmp_path / "x.jpg")
    assert (tmp_path / "x.jpg").read_bytes() == b"abc"


def test_download_keeps_a_name_as_long_as_the_mac_allows(tmp_path):
    # 255 characters is the most macOS takes in a name; a name for the part file can't add to it
    name = "я" * 251 + ".jpg"
    f = make_yfile(md5=hashlib.md5(b"abc").hexdigest(), size=3)
    YandexClient("T", opener=FakeOpener(_download_handler(b"abc")), sleep=lambda s: None).download(f, tmp_path / name)
    assert (tmp_path / name).read_bytes() == b"abc"


def test_download_md5_mismatch_raises_and_leaves_no_file(tmp_path):
    f = make_yfile(md5="0" * 32, size=3)
    with pytest.raises(ChecksumError):
        YandexClient("T", opener=FakeOpener(_download_handler(b"abc"))).download(f, tmp_path / "x.jpg")
    assert list(tmp_path.iterdir()) == []


def _no_md5_in_the_listing(md5_now):
    """Yandex's answers when the listing gave no md5: `md5_now` is what it says about the file alone."""
    requests = []

    def handler(url):
        requests.append(url)
        if "resources/download" in url:
            return {"href": "https://downloader.disk.yandex.ru/file"}
        if "fields=md5" in url:
            return {"md5": md5_now} if md5_now else {}
        return b"abc"

    return handler, requests


def test_download_without_a_listed_md5_checks_the_one_yandex_has_now(tmp_path):
    handler, _ = _no_md5_in_the_listing(hashlib.md5(b"abc").hexdigest())
    YandexClient("T", opener=FakeOpener(handler)).download(make_yfile(md5="", size=3), tmp_path / "x.jpg")
    assert (tmp_path / "x.jpg").read_bytes() == b"abc"


def test_download_without_a_listed_md5_still_finds_damage(tmp_path):
    handler, _ = _no_md5_in_the_listing("0" * 32)
    with pytest.raises(ChecksumError):
        YandexClient("T", opener=FakeOpener(handler)).download(make_yfile(md5="", size=3), tmp_path / "x.jpg")


def test_file_yandex_has_no_md5_for_is_not_downloaded(tmp_path):
    # A download that can't be checked could bring a damaged copy into iCloud
    handler, requests = _no_md5_in_the_listing(None)
    with pytest.raises(YandexError, match="no checksum") as stopped:
        YandexClient("T", opener=FakeOpener(handler)).download(make_yfile(md5="", size=3), tmp_path / "x.jpg")
    assert not isinstance(stopped.value, ChecksumError)
    assert not any("downloader" in url or "resources/download" in url for url in requests)
    assert list(tmp_path.iterdir()) == []


def test_download_stops_between_chunks_once_told(tmp_path):
    body = b"x" * (yandex.CHUNK * 3)
    f = make_yfile(md5=hashlib.md5(body).hexdigest(), size=len(body))

    class ToldToStop(io.BytesIO):
        def read(self, n=-1):
            client.stop_downloads()  # Ctrl-C while the first chunk is on its way
            return super().read(n)

    def opener(request, timeout=None):
        if "resources/download" in request.full_url:
            return io.BytesIO(json.dumps({"href": "https://downloader.disk.yandex.ru/file"}).encode())
        return ToldToStop(body)

    client = YandexClient("T", opener=opener)
    with pytest.raises(YandexError, match="stopped"):
        client.download(f, tmp_path / "x.jpg")
    assert list(tmp_path.iterdir()) == []


def test_download_retries_transient_errors(tmp_path):
    calls = []

    def flaky(url):
        if "resources/download" in url:
            return {"href": "https://downloader.disk.yandex.ru/file"}
        calls.append(url)
        return urllib.error.URLError("timed out") if len(calls) < 3 else b"abc"

    f = make_yfile(md5=hashlib.md5(b"abc").hexdigest(), size=3)
    YandexClient("T", opener=FakeOpener(flaky), sleep=lambda s: None).download(f, tmp_path / "x.jpg")
    assert len(calls) == 3


def test_download_gives_up_after_retries(tmp_path):
    f = make_yfile(md5=hashlib.md5(b"abc").hexdigest(), size=3)
    client = YandexClient("T", opener=FakeOpener(_download_handler(http_error(500))), sleep=lambda s: None)
    with pytest.raises(YandexError):
        client.download(f, tmp_path / "x.jpg")
    assert list(tmp_path.iterdir()) == []


def test_download_failure_says_why_yandex_refused(tmp_path):
    # Since the October 2026 incident some files sit on storage Yandex can't read
    refusal = http_error(500, b"file IO failure: LRC groups are unavailable in the local route table")
    client = YandexClient("T", opener=FakeOpener(_download_handler(refusal)), sleep=lambda s: None)
    with pytest.raises(YandexError, match="HTTP 500: file IO failure: LRC groups are unavailable"):
        client.download(make_yfile(md5="0" * 32, size=3), tmp_path / "x.jpg")


def test_ipv4_for_yandex_filters_only_yandex_hosts():
    seen = []

    def fake_getaddrinfo(host, port, family=0, *args, **kwargs):
        seen.append((host, family))
        return []

    lookup = ipv4_for_yandex(fake_getaddrinfo)
    lookup("cloud-api.yandex.net", 443)
    lookup("downloader.disk.yandex.ru", 443)
    lookup("example.com", 443)
    assert seen == [("cloud-api.yandex.net", socket.AF_INET), ("downloader.disk.yandex.ru", socket.AF_INET), ("example.com", 0)]


def test_download_uses_yandex_spelling_of_path(tmp_path):
    import unicodedata
    nfd = unicodedata.normalize("NFD", "Документы/Счёт за май.pdf")
    seen = []

    def handler(url):
        if "resources/download" in url:
            seen.append(urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["path"][0])
            return {"href": "https://downloader.disk.yandex.ru/file"}
        return b"abc"

    f = make_yfile(path=nfd, md5=hashlib.md5(b"abc").hexdigest(), size=3)
    YandexClient("T", opener=FakeOpener(handler)).download(f, tmp_path / "x.pdf")
    assert seen == ["disk:/" + nfd]


def test_download_wraps_unexpected_network_errors(tmp_path):
    import http.client
    f = make_yfile(md5=hashlib.md5(b"abc").hexdigest(), size=3)
    client = YandexClient("T", opener=FakeOpener(_download_handler(http.client.IncompleteRead(b"ab"))), sleep=lambda s: None)
    with pytest.raises(YandexError):
        client.download(f, tmp_path / "x.jpg")
    assert list(tmp_path.iterdir()) == []


def test_listing_retries_transient_errors():
    calls = []

    def flaky(url):
        calls.append(url)
        return http_error(503) if len(calls) == 1 else _listing(url)

    files = list(YandexClient("T", opener=FakeOpener(flaky), page_size=1, sleep=lambda s: None).list_area("disk"))
    assert len(files) == 4


def test_listing_network_failure_becomes_yandex_error():
    client = YandexClient("T", opener=FakeOpener(lambda url: urllib.error.URLError("no route")), sleep=lambda s: None)
    with pytest.raises(YandexError, match="again"):
        list(client.list_area("disk"))


def _preview_opener(href="https://downloader.disk.yandex.ru/preview/abc", body=b"jpeg"):
    def handler(url):
        return {"preview": href, "name": "a.jpg"} if url.startswith("https://cloud-api") else body
    return FakeOpener(handler)


def test_preview_asks_for_the_size_and_sends_the_token_to_yandex():
    opener = _preview_opener()
    client = YandexClient("T", opener=opener, sleep=lambda s: None)
    assert client.preview(make_yfile(path="Фотокамера/a.jpg"), "L") == b"jpeg"
    query = urllib.parse.parse_qs(urllib.parse.urlparse(opener.requests[0].full_url).query)
    assert query["path"] == ["disk:/Фотокамера/a.jpg"] and query["preview_size"] == ["L"]
    assert opener.requests[1].get_header("Authorization") == "OAuth T"
    assert all(r.get_method() == "GET" for r in opener.requests)


def test_preview_never_sends_the_token_to_another_host():
    opener = _preview_opener(href="https://example.com/preview/abc")
    with pytest.raises(YandexError):
        YandexClient("T", opener=opener, sleep=lambda s: None).preview(make_yfile(), "L")
    assert len(opener.requests) == 1


def test_preview_never_sends_the_token_without_https():
    opener = _preview_opener(href="http://downloader.disk.yandex.ru/preview/abc")
    with pytest.raises(YandexError):
        YandexClient("T", opener=opener, sleep=lambda s: None).preview(make_yfile(), "L")
    assert len(opener.requests) == 1


def _redirected_request(target):
    """What urllib would send next, for a request with the token answered by a redirect to `target`."""
    request = urllib.request.Request("https://downloader.disk.yandex.ru/a", headers={"Authorization": "OAuth T"})
    return yandex.TokenStaysOnYandex().redirect_request(request, None, 302, "Found", {}, target)


@pytest.mark.parametrize("target", ["https://example.com/a", "https://evilyandex.ru/a", "http://downloader.disk.yandex.ru/a"])
def test_redirect_away_from_yandex_https_drops_the_token(target):
    assert _redirected_request(target).get_header("Authorization") is None


def test_redirect_within_yandex_keeps_the_token():
    assert _redirected_request("https://s1.storage.yandex.net/a").get_header("Authorization") == "OAuth T"


def test_real_client_drops_the_token_when_a_redirect_leaves_yandex():
    seen = []

    class Redirecting(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            seen.append((self.path, self.headers.get("Authorization")))
            self.send_response(302 if self.path == "/first" else 200)
            self.send_header("Location", "/second")
            self.send_header("Content-Length", "0")
            self.end_headers()

    httpd = HTTPServer(("127.0.0.1", 0), Redirecting)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        request = urllib.request.Request(f"http://127.0.0.1:{httpd.server_address[1]}/first",
                                         headers={"Authorization": "OAuth T"})
        YandexClient("T")._open(request, timeout=5).close()
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert seen == [("/first", "OAuth T"), ("/second", None)]


def test_file_without_a_preview_raises():
    opener = FakeOpener(lambda url: {"name": "a.jpg"})
    with pytest.raises(YandexError, match="no preview"):
        YandexClient("T", opener=opener, sleep=lambda s: None).preview(make_yfile(), "L")


def test_preview_from_offline_storage_raises_without_retrying():
    calls = []

    def handler(url):
        if url.startswith("https://cloud-api"):
            return {"preview": "https://downloader.disk.yandex.ru/preview/abc"}
        calls.append(url)
        return http_error(434)

    with pytest.raises(YandexError, match="434"):
        YandexClient("T", opener=FakeOpener(handler), sleep=lambda s: None).preview(make_yfile(), "L")
    assert len(calls) == 1


def test_preview_retries_a_server_error():
    answers = [http_error(500), b"jpeg"]

    def handler(url):
        return {"preview": "https://downloader.disk.yandex.ru/preview/abc"} if url.startswith("https://cloud-api") else answers.pop(0)

    assert YandexClient("T", opener=FakeOpener(handler), sleep=lambda s: None).preview(make_yfile(), "L") == b"jpeg"


def test_a_file_deleted_on_yandex_says_to_list_again_not_to_wait(tmp_path):
    # Deleted since the last list: running the same command later fails the same way
    client = YandexClient("T", opener=FakeOpener(lambda url: http_error(404)), sleep=lambda s: None)
    with pytest.raises(YandexError, match=r"HTTP 404 for /resources/download\. .*\./ydisk list") as e:
        client.download(make_yfile(md5="m"), tmp_path / "x.jpg")
    assert "again later" not in str(e.value)


def test_access_refused_by_yandex_is_not_put_down_to_a_bad_moment():
    client = YandexClient("T", opener=FakeOpener(lambda url: http_error(403)), sleep=lambda s: None)
    with pytest.raises(YandexError, match="HTTP 403.*website") as e:
        client.disk_info()
    assert "again later" not in str(e.value)


def test_a_folder_gone_during_list_is_not_said_to_be_gone_since_the_last_list():
    client = YandexClient("T", opener=FakeOpener(lambda url: http_error(404)), sleep=lambda s: None)
    with pytest.raises(YandexError, match=r"HTTP 404 for /resources\. .*\./ydisk list") as e:
        list(client.list_area("disk"))
    assert "since the last list" not in str(e.value)


def test_a_full_disk_is_not_retried_as_a_network_problem(tmp_path, monkeypatch):
    # Each try downloads the whole file again, which at Yandex's slowest takes hours
    downloads = []

    def handler(url):
        if "resources/download" in url:
            return {"href": "https://downloader.disk.yandex.ru/file"}
        downloads.append(url)
        return b"abc"

    class FullDisk(io.BytesIO):
        def write(self, data):
            raise OSError(errno.ENOSPC, "No space left on device")

    real_open = Path.open
    monkeypatch.setattr(Path, "open", lambda self, mode="r", *a, **kw:
                        FullDisk() if self.name.endswith(".part") else real_open(self, mode, *a, **kw))
    f = make_yfile(md5=hashlib.md5(b"abc").hexdigest(), size=3)
    with pytest.raises(YandexError, match="No space left on device"):
        YandexClient("T", opener=FakeOpener(handler), sleep=lambda s: None).download(f, tmp_path / "x.jpg")
    assert len(downloads) == 1


class FailsOnClose(io.BytesIO):
    """A file on a network disk that reports a failed write only when it is closed."""

    def close(self):
        if not self.closed:
            super().close()
            raise OSError(errno.EIO, "Input/output error")

def test_a_save_error_reported_only_when_the_file_is_closed_is_not_retried(tmp_path, monkeypatch):
    # A disk on the network may report a failed write only then
    downloads = []

    def handler(url):
        if "resources/download" in url:
            return {"href": "https://downloader.disk.yandex.ru/file"}
        downloads.append(url)
        return b"abc"

    real_open = Path.open
    monkeypatch.setattr(Path, "open", lambda self, mode="r", *a, **kw:
                        FailsOnClose() if self.name.endswith(".part") else real_open(self, mode, *a, **kw))
    f = make_yfile(md5=hashlib.md5(b"abc").hexdigest(), size=3)
    with pytest.raises(YandexError, match="could not save it on this Mac"):
        YandexClient("T", opener=FakeOpener(handler), sleep=lambda s: None).download(f, tmp_path / "x.jpg")
    assert len(downloads) == 1

def test_a_network_error_is_retried_though_closing_the_file_fails_too(tmp_path, monkeypatch):
    # The broken download is what failed: put down to the disk, it would never be tried again
    tries = []

    def handler(url):
        if "resources/download" in url:
            return {"href": "https://downloader.disk.yandex.ru/file"}
        tries.append(url)
        return ConnectionResetError(54, "Connection reset by peer") if len(tries) == 1 else b"abc"

    parts = []
    real_open = Path.open

    def part_open(self, mode="r", *a, **kw):
        if self.name.endswith(".part"):
            parts.append(self)
            if len(parts) == 1:
                return FailsOnClose()
        return real_open(self, mode, *a, **kw)

    monkeypatch.setattr(Path, "open", part_open)
    f = make_yfile(md5=hashlib.md5(b"abc").hexdigest(), size=3)
    YandexClient("T", opener=FakeOpener(handler), sleep=lambda s: None).download(f, tmp_path / "x.jpg")
    assert (tmp_path / "x.jpg").read_bytes() == b"abc" and len(tries) == 2

def test_a_download_is_written_whole_when_the_disk_takes_a_little_at_a_time(tmp_path, monkeypatch):
    # Written straight to the disk, so nothing is left to fail when the file is closed
    class ShortWrites(io.FileIO):
        def write(self, data):
            return super().write(bytes(data)[:2])

    real_open = Path.open
    monkeypatch.setattr(Path, "open", lambda self, mode="r", *a, **kw:
                        ShortWrites(str(self), "wb") if self.name.endswith(".part") else real_open(self, mode, *a, **kw))
    f = make_yfile(md5=hashlib.md5(b"abcde").hexdigest(), size=5)
    YandexClient("T", opener=FakeOpener(_download_handler(b"abcde"))).download(f, tmp_path / "x.jpg")
    assert (tmp_path / "x.jpg").read_bytes() == b"abcde"


def test_preview_gives_up_once_stopped():
    # Ctrl-C during review, while a preview waits to try again after a server error: no other try
    previews = []

    def handler(url):
        if url.startswith("https://cloud-api"):
            return {"preview": "https://downloader.disk.yandex.ru/preview/abc"}
        previews.append(url)
        return http_error(500)

    client = YandexClient("T", opener=FakeOpener(handler), sleep=lambda s: client.stop_downloads())
    with pytest.raises(YandexError, match="preview stopped"):
        client.preview(make_yfile(), "L")
    assert len(previews) == 1


def test_no_request_goes_to_yandex_once_stopped():
    # Ctrl-C: a request about to be retried after a timeout must give up instead
    requests = []
    client = YandexClient("T", opener=FakeOpener(lambda url: requests.append(url) or {}), sleep=lambda s: None)
    client.stop_downloads()
    with pytest.raises(YandexError, match="stopped"):
        client.disk_info()
    assert requests == []
