"""Read-only client for the Yandex Disk REST API. It only ever sends GET requests."""

import contextlib
import hashlib
import http.client
import json
import os
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections import deque
from pathlib import Path
from typing import Callable, Iterator

from ydisk.inventory import YFile, capture_from_exif, kind_of

API = "https://cloud-api.yandex.net/v1/disk"
POLIGON = "https://yandex.ru/dev/disk/poligon/"
TIMEOUT = 60
RETRIES = 3
# Network failures worth another try; Yandex is flaky during its October 2026 incident
TRANSIENT = (urllib.error.URLError, http.client.HTTPException, OSError, ValueError)
CHUNK = 1 << 20
YANDEX_HOSTS = (".yandex.net", ".yandex.ru")
NO_CHECKSUM = "Yandex has no checksum for it, so a download could not be checked"


class YandexError(Exception):
    pass


class ChecksumError(YandexError):
    pass


def _token_may_go_to(url: str) -> bool:
    parts = urllib.parse.urlparse(url)
    return parts.scheme == "https" and (parts.hostname or "").endswith(YANDEX_HOSTS)


class TokenStaysOnYandex(urllib.request.HTTPRedirectHandler):
    """urllib copies every header to the redirected request, the token included."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected and not _token_may_go_to(newurl):
            redirected.remove_header("Authorization")
        return redirected


def get_token(env_path: Path = Path(".env")) -> str:
    """Also reads a line written for a shell, `export YANDEX_TOKEN="..."`, and a file starting with a BOM."""
    if env_path.exists():
        for line in env_path.read_text(encoding="utf-8-sig").splitlines():
            line = line.strip().removeprefix("export ").lstrip()
            if line.startswith("YANDEX_TOKEN="):
                token = line.split("=", 1)[1].strip()
                if len(token) >= 2 and token[0] == token[-1] and token[0] in "\"'":
                    token = token[1:-1].strip()
                if token and token != "paste_here":
                    return token
    raise YandexError(
        f"No Yandex token in {env_path}. Copy env.example to {env_path} and paste a token from {POLIGON}"
    )


def _reason(e: urllib.error.HTTPError) -> str:
    """The plain-text reason Yandex's download server gives, e.g. that the file's storage is unreadable."""
    try:
        text = e.read(200).decode("utf-8", "replace").strip()
    except OSError:
        return ""
    return f": {text}" if text and not text.startswith(("{", "<")) else ""


def _on_this_mac(f: YFile, action: Callable, *args, **kwargs):
    """`action(*args)` on a file on this Mac. Its OSError, such as a full disk, is no network problem, so
    it isn't retried: each try would download the whole file again."""
    try:
        return action(*args, **kwargs)
    except OSError as e:
        raise YandexError(f"{f.path}: could not save it on this Mac ({e})") from e


def _write_all(out, data: bytes) -> None:
    """An unbuffered file may take only part of what it is given."""
    view = memoryview(data)
    while view:
        view = view[out.write(view):]


def _advice(code: int) -> str:
    """What to do about an HTTP error from the API. Only a server error or a busy Yandex passes with time."""
    if code == 404:
        return "It is no longer there: deleted or moved on Yandex Disk. Run ./ydisk list and ./ydisk match again."
    if code == 403:
        return ("Yandex refused access: check the account on the Yandex Disk website, "
                "since retrying won't help until that changes.")
    return "Run the command again later."


def ipv4_for_yandex(getaddrinfo: Callable) -> Callable:
    """IPv6 to Yandex times out on some networks, so resolve Yandex hosts to IPv4 only."""

    def lookup(host, port, family=0, *args, **kwargs):
        if isinstance(host, str) and host.endswith(YANDEX_HOSTS):
            family = socket.AF_INET
        return getaddrinfo(host, port, family, *args, **kwargs)

    lookup.ipv4_for_yandex = True
    return lookup


def _install_ipv4_lookup() -> None:
    if not getattr(socket.getaddrinfo, "ipv4_for_yandex", False):
        socket.getaddrinfo = ipv4_for_yandex(socket.getaddrinfo)


class YandexClient:
    def __init__(self, token: str, opener: Callable | None = None, page_size: int = 1000, sleep=time.sleep,
                 env: Path = Path(".env")):
        """`env` is the file the token came from, named when Yandex rejects it."""
        if opener is None:
            _install_ipv4_lookup()
            opener = urllib.request.build_opener(TokenStaysOnYandex).open
        self._token = token
        self._env = env
        self._stopping = threading.Event()  # set once, on Ctrl-C, which ends the run
        self._open = opener
        self._page_size = page_size
        self._sleep = sleep

    def _get_json(self, endpoint: str, **query) -> dict:
        url = f"{API}{endpoint}?{urllib.parse.urlencode(query)}" if query else API + endpoint
        request = urllib.request.Request(url, headers={"Authorization": f"OAuth {self._token}"})
        for attempt in range(RETRIES):
            if self._stopping.is_set():
                raise YandexError(f"{endpoint}: stopped")
            try:
                with self._open(request, timeout=TIMEOUT) as response:
                    return json.load(response)
            except urllib.error.HTTPError as e:
                if e.code == 401:
                    raise YandexError(f"Yandex rejected the token in {self._env}; get a new one at {POLIGON}") from e
                if (e.code < 500 and e.code != 429) or attempt == RETRIES - 1:
                    raise YandexError(f"Yandex answered HTTP {e.code} for {endpoint}. {_advice(e.code)}") from e
            except TRANSIENT as e:
                if attempt == RETRIES - 1:
                    raise YandexError(f"Network problem talking to Yandex ({e}). Run the command again.") from e
            self._sleep(2 ** (attempt + 1))

    def disk_info(self) -> dict:
        return self._get_json("")

    def list_area(self, area: str) -> Iterator[YFile]:
        prefix = f"{area}:/"
        folders = deque([prefix])
        while folders:
            folder = folders.popleft()
            offset, total = 0, None
            while total is None or offset < total:
                page = self._get_json(
                    "/resources", path=folder, limit=self._page_size, offset=offset
                )["_embedded"]
                total = page["total"]
                if not page["items"]:  # past the end, should the total be off
                    break
                offset += len(page["items"])  # Yandex may send fewer than asked for
                for item in page["items"]:
                    if item["type"] == "dir":
                        folders.append(item["path"])
                    else:
                        yield YFile(
                            area=area,
                            path=item["path"].removeprefix(prefix),
                            size=item["size"],
                            md5=item.get("md5") or "",
                            kind=kind_of(item["name"]),
                            capture=capture_from_exif((item.get("exif") or {}).get("date_time")),
                        )

    def preview(self, f: YFile, size: str) -> bytes:
        """A small JPEG of the file. Unlike a download link, a preview link only answers with the token,
        so it goes over HTTPS to Yandex's own hosts only. Yandex can't make one while the file's storage is offline."""
        href = self._get_json("/resources", path=f"{f.area}:/{f.path}", fields="preview", preview_size=size).get("preview")
        if not href:
            raise YandexError(f"{f.path}: no preview")
        if not _token_may_go_to(href):
            raise YandexError(f"{f.path}: preview is at an unexpected address")
        request = urllib.request.Request(href, headers={"Authorization": f"OAuth {self._token}"})
        for attempt in range(RETRIES):
            if self._stopping.is_set():
                raise YandexError(f"{f.path}: preview stopped")
            try:
                with self._open(request, timeout=TIMEOUT) as response:
                    return response.read()
            except urllib.error.HTTPError as e:
                if (e.code < 500 and e.code != 429) or attempt == RETRIES - 1:
                    raise YandexError(f"{f.path}: preview HTTP {e.code}") from e
            except TRANSIENT as e:
                if attempt == RETRIES - 1:
                    raise YandexError(f"{f.path}: {e}") from e
            self._sleep(2 ** (attempt + 1))

    def stop_downloads(self) -> None:
        """Makes every running download give up at its next chunk, and every request to Yandex before its
        next try, from any thread."""
        self._stopping.set()

    def checksum(self, f: YFile) -> str:
        """Yandex's MD5 of the file. If the listing gave none, Yandex is asked about the file alone;
        without one a download can't be checked, and a damaged copy could reach iCloud, so none is made."""
        if f.md5:
            return f.md5
        if md5 := self._get_json("/resources", path=f"{f.area}:/{f.path}", fields="md5").get("md5"):
            return md5
        raise YandexError(f"{f.path}: {NO_CHECKSUM}")

    def download(self, f: YFile, dest: Path) -> None:
        """Downloads to dest, verifying the MD5 Yandex reports. Retries transient errors."""
        md5 = self.checksum(f)
        for attempt in range(RETRIES):
            try:
                self._download_once(f, md5, dest)
                return
            except YandexError:
                raise
            except urllib.error.HTTPError as e:
                if (e.code < 500 and e.code != 429) or attempt == RETRIES - 1:
                    raise YandexError(f"{f.path}: HTTP {e.code}{_reason(e)}") from e
            except TRANSIENT as e:
                if attempt == RETRIES - 1:
                    raise YandexError(f"{f.path}: {e}") from e
            self._sleep(2 ** (attempt + 1))

    def _download_once(self, f: YFile, md5: str, dest: Path) -> None:
        href = self._get_json("/resources/download", path=f"{f.area}:/{f.path}")["href"]
        # Not dest's name plus .part: a name of 251-255 characters would go past macOS's 255
        part = dest.with_name(f".{uuid.uuid4().hex}.part")
        digest = hashlib.md5()
        try:
            out = _on_this_mac(f, part.open, "wb", buffering=0)  # unbuffered: nothing is left to write on close
            try:
                with self._open(urllib.request.Request(href), timeout=TIMEOUT) as response:
                    while chunk := response.read(CHUNK):
                        if self._stopping.is_set():
                            raise YandexError(f"{f.path}: download stopped")
                        digest.update(chunk)
                        _on_this_mac(f, _write_all, out, chunk)
            except BaseException:
                with contextlib.suppress(OSError):  # what stopped the download is what to report
                    out.close()
                raise
            _on_this_mac(f, out.close)  # a disk on the network may report a failed write only now
            if digest.hexdigest() != md5:
                raise ChecksumError(f"{f.path}: downloaded file does not match Yandex's checksum")
            _on_this_mac(f, os.replace, part, dest)
        finally:
            part.unlink(missing_ok=True)
