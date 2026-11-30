"""ydisk review: a page on this Mac showing each uncertain file next to the library item it may be."""

import contextlib
import hashlib
import json
import mimetypes
import secrets
import sys
import threading
import webbrowser
from collections import Counter
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote

from PIL import Image

from ydisk.inventory import YFile, read_files_csv
from ydisk.library import ReviewItem
from ydisk.matching import REVIEWED_STATUS, ReviewFileError, read_decisions, write_decisions
from ydisk.parallel import run_parallel
from ydisk.report import review_rows
from ydisk.state import Ledger
from ydisk.yandex import YandexError

PREVIEW_SIZE = "L"
PREVIEW_WORKERS = 6
HASH_SIZE = 8
PAGE = Path(__file__).with_name("review_page.html")


@dataclass(frozen=True)
class Row:
    file: YFile
    reason: str
    lib: ReviewItem | None  # None if the library no longer has the item


@dataclass(frozen=True)
class Pair:
    row: Row
    distance: int | None  # how differently the two pictures look, 0 to 64; None if one is missing


def load_rows(out: Path, lib) -> list[Row]:
    """The uncertain files to review now (see report.review_rows). A decision about one left out stays in
    the review file."""
    matches, _ = review_rows(out, Ledger(out / "state.csv"))
    if not matches:
        return []
    files = {f.key: f for f in read_files_csv(out / "yandex/files.csv")}
    items = lib.review_items([m["lib_uuid"] for m in matches])
    return [Row(files[m["key"]], m["reason"], items.get(m["lib_uuid"])) for m in matches]


def _same_bytes(file: YFile, original: Path) -> bool:
    if original.stat().st_size != file.size:
        return False
    with original.open("rb") as f:
        return hashlib.file_digest(f, "md5").hexdigest() == file.md5


def settle_exact_copies(out: Path, rows: list[Row]) -> int:
    """Marks a file as a duplicate when the library's original on this Mac has the same checksum.
    A different checksum proves nothing (an edited copy differs too), and the user's own decision stays."""
    decisions = read_decisions(out)
    copies = [row.file.key for row in rows if row.file.key not in decisions
              and row.lib and row.lib.original and _same_bytes(row.file, row.lib.original)]
    if copies:
        write_decisions(out, decisions | dict.fromkeys(copies, "duplicate"))
    return len(copies)


def preview_path(out: Path, f: YFile) -> Path:
    """One per version: an edited file's old picture beside its own older version in Photos would look alike."""
    version = f"{f.key}\0{f.md5}".encode()
    return out / "photos/review" / f"{hashlib.sha256(version).hexdigest()}.jpg"


def fetch_previews(client, rows: list[Row], out: Path) -> int:
    """Fetches the previews not yet on this Mac, keeping each as it arrives, so a stopped run resumes.
    Returns how many Yandex would not give; they are tried again on the next run, as are those this Mac
    could not save, such as on a full disk."""
    missing = [row.file for row in rows if not preview_path(out, row.file).exists()]

    def fetch(f: YFile) -> str:
        try:
            data = client.preview(f, PREVIEW_SIZE)
        except YandexError:
            return "refused"
        path = preview_path(out, f)
        tmp = path.with_suffix(".tmp")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_bytes(data)
            tmp.replace(path)
        except OSError:
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)  # part of it may be there, on a disk that is full
            return "unsaved"
        return "fetched"

    if missing:
        print(f"Fetching {len(missing)} previews from Yandex. If you stop now, the next run continues.")
    outcomes = Counter()
    for n, outcome in enumerate(run_parallel(fetch, missing, PREVIEW_WORKERS, on_stop=client.stop_downloads), 1):
        outcomes[outcome] += 1
        if n % 50 == 0:
            print(f"  {n} of {len(missing)}", flush=True)
    if outcomes["unsaved"]:
        print(f"{outcomes['unsaved']} previews could not be saved on this Mac; free up disk space, then run "
              f"./ydisk review again.")
    return outcomes["refused"]


def _picture_hash(path: Path) -> int:
    """A difference hash: which of each two neighbouring pixels of a tiny grey copy is darker.
    Unlike a checksum it stays nearly the same for another size or compression of a picture."""
    with Image.open(path) as image:
        pixels = image.convert("L").resize((HASH_SIZE + 1, HASH_SIZE), Image.Resampling.LANCZOS).tobytes()
    bits = 0
    for y in range(HASH_SIZE):
        for x in range(HASH_SIZE):
            at = y * (HASH_SIZE + 1) + x
            bits = bits << 1 | (pixels[at] < pixels[at + 1])
    return bits


def distance(a: Path | None, b: Path | None) -> int | None:
    if a is None or b is None:
        return None
    try:
        return (_picture_hash(a) ^ _picture_hash(b)).bit_count()
    except (OSError, ValueError, SyntaxError):  # Pillow's errors for a broken or unknown picture
        return None


def pairs(out: Path, rows: list[Row]) -> list[Pair]:
    """Most alike first, so a screen of near-identical pairs can be checked and marked at once."""
    def pair(row: Row) -> Pair:
        preview = preview_path(out, row.file)
        return Pair(row, distance(preview if preview.exists() else None, row.lib.thumbnail if row.lib else None))

    return sorted(map(pair, rows), key=lambda p: (p.distance is None, p.distance or 0))


def _yandex_url(f: YFile) -> str:
    folder = f.path.rsplit("/", 1)[0] if "/" in f.path else ""
    return (f"https://disk.yandex.ru/client/disk/{quote(folder)}"
            f"?idApp=client&dialog=slider&idDialog={quote(f'/disk/{f.path}', safe='')}")


class ReviewServer(ThreadingHTTPServer):
    """Holds the page's state. The address has a secret in it, so no web site open in the browser
    can read these photos or send decisions to it."""

    daemon_threads = True

    def __init__(self, out: Path, review_pairs: list[Pair], lib):
        super().__init__(("127.0.0.1", 0), _Handler)
        self.out, self.pairs, self.lib = out, review_pairs, lib
        self.secret = secrets.token_urlsafe(16)
        self.keys = {pair.row.file.key for pair in review_pairs}
        self.not_in_library = {pair.row.file.key for pair in review_pairs if pair.row.lib is None}
        self.lock = threading.Lock()

    @property
    def page_url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}/{self.secret}/"

    def row_json(self, n: int, pair: Pair, decisions: dict[str, str]) -> dict:
        f, item = pair.row.file, pair.row.lib
        folder, _, name = f.local_path.rpartition("/")
        return {
            "n": n, "key": f.key, "name": name, "folder": folder, "kind": f.kind, "reason": pair.row.reason,
            "size": f.size, "shown": f"{f.shown_time:%Y-%m-%d %H:%M:%S}" if f.shown_time else "",
            "library": {"name": item.name, "shown": item.shown, "size": item.size} if item else None,
            "has_preview": preview_path(self.out, f).exists(), "has_thumbnail": bool(item and item.thumbnail),
            "can_show": item is not None, "distance": pair.distance, "yandex_url": _yandex_url(f),
            "decision": decisions.get(f.key, ""),
        }

    def decide(self, keys, decision) -> bool:
        if not isinstance(keys, list) or not keys or not self.keys.issuperset(keys):
            return False
        if decision != "" and decision not in REVIEWED_STATUS:
            return False
        if decision == "duplicate" and self.not_in_library.intersection(keys):
            return False  # it would be skipped with its only copy on Yandex
        with self.lock:
            decisions = read_decisions(self.out)  # the file may have been edited by hand since
            for key in keys:
                if decision:
                    decisions[key] = decision
                else:
                    decisions.pop(key, None)
            write_decisions(self.out, decisions)
        return True

    def handle_error(self, request, client_address) -> None:
        """A browser closes connections for pictures it no longer needs; that is no error."""
        if not isinstance(sys.exc_info()[1], ConnectionError):
            super().handle_error(request, client_address)


class _Handler(BaseHTTPRequestHandler):
    server: ReviewServer

    def log_message(self, *args) -> None:
        pass

    def _route(self) -> str | None:
        prefix = f"/{self.server.secret}/"
        return self.path.removeprefix(prefix) if self.path.startswith(prefix) else None

    def _send(self, body: bytes, kind: str, status: int = 200) -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store" if kind == "application/json" else "max-age=3600")
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, value, status: int = 200) -> None:
        self._send(json.dumps(value).encode(), "application/json", status)

    def _not_found(self) -> None:
        self._send(b"Not found", "text/plain", 404)

    def _pair(self, text: str) -> tuple[int, Pair] | None:
        if text.isdecimal() and int(text) < len(self.server.pairs):
            return int(text), self.server.pairs[int(text)]
        return None

    def _picture(self, route: str) -> Path | None:
        side, _, number = route.partition("/")
        if not (found := self._pair(number)):
            return None
        row = found[1].row
        path = preview_path(self.server.out, row.file) if side == "yandex" else row.lib.thumbnail if side == "library" and row.lib else None
        return path if path and path.exists() else None

    def _send_rows(self) -> None:
        try:
            decisions = read_decisions(self.server.out)
        except ReviewFileError as e:
            self._send_json({"error": str(e)}, 409)
            return
        self._send_json([self.server.row_json(n, pair, decisions) for n, pair in enumerate(self.server.pairs)])

    def do_GET(self) -> None:
        route = self._route()
        if route is None:
            self._not_found()
        elif route == "":
            self._send(PAGE.read_bytes(), "text/html; charset=utf-8")
        elif route == "rows":
            self._send_rows()
        elif path := self._picture(route):
            self._send(path.read_bytes(), mimetypes.guess_type(path.name)[0] or "image/jpeg")
        else:
            self._not_found()

    def _body(self) -> dict | None:
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
        except ValueError:
            return None
        return body if isinstance(body, dict) else None

    def _show(self, n) -> None:
        found = self._pair(str(n))
        if not found or not found[1].row.lib:
            self._send_json({"shown": False, "error": "The library no longer has this item"})
            return
        try:
            self.server.lib.show_in_photos(found[1].row.lib.uuid)
            self._send_json({"shown": True})
        except RuntimeError as e:
            self._send_json({"shown": False, "error": str(e)})

    def _decide(self, body: dict) -> None:
        try:
            if self.server.decide(body.get("keys"), body.get("decision")):
                self._send_json({"saved": len(body["keys"])})
            else:
                self._send_json({"error": "bad request"}, 400)
        except ReviewFileError as e:
            self._send_json({"error": str(e)}, 409)

    def do_POST(self) -> None:
        route = self._route()
        body = self._body() if route in ("decide", "show") else None
        if route not in ("decide", "show"):
            self._not_found()
        elif body is None:
            self._send_json({"error": "bad request"}, 400)
        elif route == "show":
            self._show(body.get("n"))
        else:
            self._decide(body)


def make_server(out: Path, review_pairs: list[Pair], lib) -> ReviewServer:
    return ReviewServer(out, review_pairs, lib)


def _serve(httpd: ReviewServer) -> None:
    httpd.serve_forever()


def run_review(out: Path, client, lib, serve=_serve, open_page=webbrowser.open) -> int:
    _, changed = review_rows(out, Ledger(out / "state.csv"))
    if changed:
        print(f"{len(changed)} files to review changed on Yandex Disk since the last match. Run ./ydisk match, "
              f"then ./ydisk review again to see them.")
    if not (rows := load_rows(out, lib)):
        print("Nothing else to review." if changed else "Nothing to review: no file is uncertain.")
        return 0
    settled = settle_exact_copies(out, rows)
    if settled:
        print(f"{settled} files are exact copies of library originals; marked as duplicates.")
    try:
        failed = fetch_previews(client, rows, out)
    except KeyboardInterrupt:
        print("Stopped. Run ./ydisk review again to continue.")
        return 130
    if failed == len(rows):
        print("Yandex gave no previews. Check that the token belongs to this account (see --env and --out).")
    elif failed:
        print(f"{failed} previews are not available; those pairs show the library side only.")
    print("Comparing pictures...", flush=True)
    httpd = make_server(out, pairs(out, rows), lib)
    print(f"Review page: {httpd.page_url}\nDecisions are saved as you make them. Press Ctrl-C here when you finish.")
    open_page(httpd.page_url)
    try:
        serve(httpd)
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    decisions = read_decisions(out)
    decided = sum(row.file.key in decisions for row in rows)
    print(f"{decided} of {len(rows)} decided. Run ./ydisk photos --apply to import the files marked import.")
    return 0
