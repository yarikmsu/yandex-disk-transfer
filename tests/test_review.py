import csv
import dataclasses
import errno
import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest
from PIL import Image

from conftest import make_yfile
from ydisk import review
from ydisk.choices import write_choices
from ydisk.inventory import write_files_csv
from ydisk.library import ReviewItem
from ydisk.matching import Match, read_decisions, write_decisions, write_matches
from ydisk.state import Ledger
from ydisk.yandex import YandexError

A = make_yfile(path="Фотокамера/Пляж/a.jpg", md5="aaaa", size=4)
B = make_yfile(path="Фотокамера/b.jpg", md5="bbbb", size=5)
C = make_yfile(path="Фотокамера/c.jpg", md5="cccc", size=6)
NEW = make_yfile(path="Фотокамера/n.jpg", md5="nnnn", size=7)
MD5_OF_AAAA_BYTES = "74b87337454200d4d33f80c4663dc5e5"  # echo -n aaaa | md5


def gradient(path: Path, reverse=False, size=(90, 80)) -> Path:
    image = Image.new("L", size)
    for x in range(size[0]):
        for y in range(size[1]):
            shade = x * 255 // (size[0] - 1)
            image.putpixel((x, y), 255 - shade if reverse else shade)
    image.save(path, "JPEG", quality=95)
    return path


class FakeClient:
    def __init__(self, previews=None, failing=()):
        self.previews, self.failing, self.calls = previews or {}, set(failing), []
        self.stopped = False

    def stop_downloads(self):
        self.stopped = True

    def preview(self, f, size):
        self.calls.append(f.key)
        if f.key in self.failing:
            raise YandexError("HTTP 434")
        return self.previews.get(f.key, b"not a picture")


def lib_item(uuid, thumbnail=None, original=None, name="IMG.HEIC", size=99):
    return ReviewItem(uuid, name, "2007-07-20 02:00:00", size, thumbnail, original)


class FakeLib:
    def __init__(self, items=None):
        self.items, self.shown = items or {}, []

    def review_items(self, uuids):
        return {uuid: item for uuid, item in self.items.items() if uuid in uuids}

    def show_in_photos(self, uuid):
        self.shown.append(uuid)


@pytest.fixture
def out(tmp_path):
    o = tmp_path / "out"
    write_files_csv(o / "yandex/files.csv", [A, B, C, NEW])
    write_matches(o / "photos", [Match(A, "uncertain", "ra", "UA"), Match(B, "uncertain", "rb", "UB"),
                                 Match(C, "uncertain", "rc", "UC"), Match(NEW, "new", "")])
    return o


def test_distance_of_a_picture_to_itself_at_another_size_is_small(tmp_path):
    assert review.distance(gradient(tmp_path / "a.jpg"), gradient(tmp_path / "b.jpg", size=(180, 160))) <= 2


def test_distance_of_opposite_pictures_is_the_maximum(tmp_path):
    assert review.distance(gradient(tmp_path / "a.jpg"), gradient(tmp_path / "b.jpg", reverse=True)) == 64


def test_distance_of_an_unreadable_or_missing_picture_is_none(tmp_path):
    bad = tmp_path / "bad.jpg"
    bad.write_bytes(b"not a picture")
    good = gradient(tmp_path / "a.jpg")
    assert review.distance(bad, good) is None
    assert review.distance(good, None) is None


def test_load_rows_takes_only_uncertain_files(out):
    rows = review.load_rows(out, FakeLib())
    assert [row.file.key for row in rows] == [A.key, B.key, C.key]
    assert rows[0].reason == "ra"
    assert rows[0].lib is None  # no such item in the library any more


def test_load_rows_leaves_out_a_file_left_on_yandex_by_choice(out):
    # ./ydisk ignore: no command brings it over, and the end message doesn't ask to review it
    write_choices(out, {B.key: "ignore"})
    assert [row.file.key for row in review.load_rows(out, FakeLib())] == [A.key, C.key]


def test_load_rows_leaves_out_a_file_changed_on_yandex_since_the_last_match(out):
    # A decision would be about its old version, and the next match would drop it
    write_files_csv(out / "yandex/files.csv", [dataclasses.replace(A, md5="a2"), B, C, NEW])
    assert [row.file.key for row in review.load_rows(out, FakeLib())] == [B.key, C.key]


def test_run_review_says_a_changed_file_waits_for_the_next_match(out, capsys):
    write_files_csv(out / "yandex/files.csv", [dataclasses.replace(A, md5="a2"), B, C, NEW])
    client = FakeClient()
    assert review.run_review(out, client, FakeLib(), serve=lambda httpd: None, open_page=lambda url: None) == 0
    assert sorted(client.calls) == sorted([B.key, C.key])
    assert "1 files to review changed on Yandex Disk since the last match" in capsys.readouterr().out


def test_run_review_with_only_changed_files_does_not_call_them_certain(out, capsys):
    write_files_csv(out / "yandex/files.csv", [dataclasses.replace(f, md5=f.md5 + "2") for f in (A, B, C)] + [NEW])
    served = []
    assert review.run_review(out, FakeClient(), FakeLib(), serve=served.append, open_page=served.append) == 0
    printed = capsys.readouterr().out
    assert served == [] and "3 files to review changed on Yandex Disk since the last match" in printed
    assert "no file is uncertain" not in printed


def test_review_skips_a_video_already_in_photos_as_an_mp4(out, capsys):
    clip = make_yfile(path="Фотокамера/clip.mts", md5="video", size=900, kind="video")
    write_files_csv(out / "yandex/files.csv", [clip, B])
    write_matches(out / "photos", [Match(clip, "uncertain", "Photos has a smaller copy", "MP4"),
                                 Match(B, "uncertain", "review", "UB")])
    Ledger(out / "state.csv").record(clip.key, "imported", "MP4")
    write_decisions(out, {clip.key: "import"})
    client = FakeClient()
    saved = []

    def serve(httpd):
        saved.extend([httpd.decide([clip.key], "duplicate"), httpd.decide([B.key], "import")])

    assert review.run_review(out, client, FakeLib(), serve=serve, open_page=lambda url: None) == 0
    assert client.calls == [B.key]
    assert saved == [False, True]  # the page can't change the hidden file's decision
    assert "1 of 1 decided" in capsys.readouterr().out
    assert read_decisions(out) == {clip.key: "import", B.key: "import"}  # saving B kept it


@pytest.mark.parametrize("after_the_edit", [[], [("failed", "HTTP 500")]])
def test_review_shows_a_file_in_photos_that_changed_on_yandex_since(out, after_the_edit):
    # Its new version is not in Photos, also once a download of it failed
    ledger = Ledger(out / "state.csv")
    ledger.record(A.key, "imported", "UA")
    assert ledger.mark_changed({A.key: "old"}, {A.key: A.md5}) == [A.key]
    for status, detail in after_the_edit:
        ledger.record(A.key, status, detail)
    assert [row.file.key for row in review.load_rows(out, FakeLib())] == [A.key, B.key, C.key]


def match_a_by_its_bytes(out):
    """a.jpg listed and matched with the checksum of b"aaaa", the bytes a library original is given."""
    a = make_yfile(path="Фотокамера/Пляж/a.jpg", md5=MD5_OF_AAAA_BYTES, size=4)
    write_files_csv(out / "yandex/files.csv", [a, B, C, NEW])
    write_matches(out / "photos", [Match(a, "uncertain", "ra", "UA"), Match(B, "uncertain", "rb", "UB"),
                                   Match(C, "uncertain", "rc", "UC"), Match(NEW, "new", "")])


def test_exact_copy_is_settled_as_duplicate(out, tmp_path):
    original = tmp_path / "original.jpg"
    original.write_bytes(b"aaaa")
    match_a_by_its_bytes(out)
    rows = review.load_rows(out, FakeLib({"UA": lib_item("UA", original=original)}))
    assert review.settle_exact_copies(out, rows) == 1
    assert read_decisions(out) == {A.key: "duplicate"}


def test_same_size_with_other_contents_is_not_settled(out, tmp_path):
    original = tmp_path / "original.jpg"
    original.write_bytes(b"zzzz")
    rows = review.load_rows(out, FakeLib({"UA": lib_item("UA", original=original)}))
    assert review.settle_exact_copies(out, rows) == 0
    assert read_decisions(out) == {}


def test_settling_keeps_the_users_own_decision(out, tmp_path):
    original = tmp_path / "original.jpg"
    original.write_bytes(b"aaaa")
    match_a_by_its_bytes(out)
    write_decisions(out, {A.key: "import", B.key: "duplicate"})
    rows = review.load_rows(out, FakeLib({"UA": lib_item("UA", original=original)}))
    assert review.settle_exact_copies(out, rows) == 0
    assert read_decisions(out) == {A.key: "import", B.key: "duplicate"}


def test_fetch_previews_counts_failures_and_keeps_what_arrived(out):
    rows = review.load_rows(out, FakeLib())
    client = FakeClient({A.key: b"a", C.key: b"c"}, failing={B.key})
    assert review.fetch_previews(client, rows, out) == 1
    assert review.preview_path(out, rows[0].file).read_bytes() == b"a"
    assert not review.preview_path(out, rows[1].file).exists()


def test_fetch_previews_does_not_fetch_twice_but_retries_failures(out):
    rows = review.load_rows(out, FakeLib())
    review.fetch_previews(FakeClient(failing={B.key}), rows, out)
    second = FakeClient()
    assert review.fetch_previews(second, rows, out) == 0
    assert second.calls == [B.key]


def test_a_file_edited_on_yandex_since_its_preview_was_fetched_gets_a_new_one(out):
    # Its old picture beside its own older version in Photos would look like a duplicate
    review.fetch_previews(FakeClient(), review.load_rows(out, FakeLib()), out)
    edited = dataclasses.replace(A, md5="a2")
    write_files_csv(out / "yandex/files.csv", [edited, B, C, NEW])
    write_matches(out / "photos", [Match(edited, "uncertain", "ra", "UA"), Match(B, "uncertain", "rb", "UB"),
                                   Match(C, "uncertain", "rc", "UC")])
    second = FakeClient()
    assert review.fetch_previews(second, review.load_rows(out, FakeLib()), out) == 0
    assert second.calls == [A.key]

def test_pairs_most_alike_come_first_and_unknown_last(out, tmp_path):
    thumb = gradient(tmp_path / "thumb.jpg")
    rows = review.load_rows(out, FakeLib({"UA": lib_item("UA", thumb), "UB": lib_item("UB", thumb), "UC": lib_item("UC", thumb)}))
    review.preview_path(out, A).parent.mkdir(parents=True, exist_ok=True)
    gradient(review.preview_path(out, A), reverse=True)  # the opposite picture
    gradient(review.preview_path(out, B))  # the same picture; C has no preview
    assert [pair.row.file.key for pair in review.pairs(out, rows)] == [B.key, A.key, C.key]


# The page's server, run for real on a free port

@pytest.fixture
def server(out, tmp_path):
    thumb = gradient(tmp_path / "thumb.jpg")
    original = tmp_path / "original.jpg"
    original.write_bytes(b"secret original")
    lib = FakeLib({"UA": lib_item("UA", thumb), "UB": lib_item("UB", original=original)})
    rows = review.load_rows(out, lib)
    review.preview_path(out, A).parent.mkdir(parents=True, exist_ok=True)
    review.preview_path(out, A).write_bytes(b"yandex preview")
    httpd = review.make_server(out, review.pairs(out, rows), lib)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield httpd, lib, out
    httpd.shutdown()
    httpd.server_close()


def _get(httpd, path):
    with urllib.request.urlopen(httpd.page_url + path, timeout=5) as response:
        return response.read(), response.headers.get("Content-Type")


def _post(httpd, path, body):
    request = urllib.request.Request(httpd.page_url + path, json.dumps(body).encode(), method="POST")
    with urllib.request.urlopen(request, timeout=5) as response:
        return json.load(response)


def _row_for(httpd, name):
    return next(r for r in json.loads(_get(httpd, "rows")[0]) if r["name"] == name)


def test_server_listens_only_on_this_mac(server):
    assert server[0].page_url.startswith("http://127.0.0.1:")


def test_page_needs_the_secret_in_its_address(server):
    httpd, _, _ = server
    for path in ("/", "/rows", "/wrong/rows"):
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(f"http://127.0.0.1:{httpd.server_address[1]}{path}", timeout=5)
        assert e.value.code == 404


def test_saving_needs_the_secret_too(server):
    httpd, _, out = server
    request = urllib.request.Request(f"http://127.0.0.1:{httpd.server_address[1]}/decide",
                                     json.dumps({"keys": [A.key], "decision": "import"}).encode(), method="POST")
    with pytest.raises(urllib.error.HTTPError):
        urllib.request.urlopen(request, timeout=5)
    assert read_decisions(out) == {}


def test_page_is_served(server):
    body, kind = _get(server[0], "")
    assert kind.startswith("text/html") and b"<title>" in body


def test_rows_describe_both_sides_of_a_pair(server):
    row = _row_for(server[0], "a.jpg")
    assert row["folder"] == "Фотокамера/Пляж"
    assert row["reason"] == "ra"
    assert row["size"] == 4
    assert row["shown"] == "2019-05-28 14:33:21"  # the capture time, in Yandex's assumed zone
    assert row["library"] == {"name": "IMG.HEIC", "shown": "2007-07-20 02:00:00", "size": 99}
    assert row["has_preview"] is True and row["has_thumbnail"] is True
    assert row["decision"] == ""


def test_row_for_a_missing_library_item_or_preview_says_so(server):
    row = _row_for(server[0], "c.jpg")
    assert row["library"] is None and row["has_preview"] is False and row["has_thumbnail"] is False


def test_pictures_are_served_by_row_number(server):
    httpd = server[0]
    row = _row_for(httpd, "a.jpg")
    assert _get(httpd, f"yandex/{row['n']}") == (b"yandex preview", "image/jpeg")
    assert _get(httpd, f"library/{row['n']}")[1] == "image/jpeg"


@pytest.mark.parametrize("path", ["yandex/99", "library/99", "yandex/x", "yandex/-1", "library/../../etc/passwd"])
def test_only_pictures_of_listed_rows_are_served(server, path):
    with pytest.raises(urllib.error.HTTPError) as e:
        _get(server[0], path)
    assert e.value.code == 404


def test_library_original_is_never_served_as_a_thumbnail(server):
    httpd = server[0]
    row = _row_for(httpd, "b.jpg")
    with pytest.raises(urllib.error.HTTPError):
        _get(httpd, f"library/{row['n']}")


def test_decide_saves_to_the_review_file(server):
    httpd, _, out = server
    assert _post(httpd, "decide", {"keys": [A.key, B.key], "decision": "duplicate"}) == {"saved": 2}
    assert read_decisions(out) == {A.key: "duplicate", B.key: "duplicate"}
    assert _row_for(httpd, "a.jpg")["decision"] == "duplicate"
    rows = list(csv.DictReader((out / "photos/uncertain-reviewed.csv").open(encoding="utf-8")))
    assert len(rows) == 3


def test_decide_with_blank_clears_a_decision(server):
    httpd, _, out = server
    _post(httpd, "decide", {"keys": [A.key], "decision": "import"})
    _post(httpd, "decide", {"keys": [A.key], "decision": ""})
    assert read_decisions(out) == {}


@pytest.mark.parametrize("body", [{"keys": [A.key], "decision": "keep"}, {"keys": ["disk:unlisted.jpg"], "decision": "import"},
                                  {"keys": A.key, "decision": "import"}, {"decision": "import"}])
def test_decide_refuses_what_is_not_a_decision_on_a_listed_file(server, body):
    httpd, _, out = server
    with pytest.raises(urllib.error.HTTPError) as e:
        _post(httpd, "decide", body)
    assert e.value.code == 400
    assert read_decisions(out) == {}


def test_file_missing_from_the_library_cannot_be_a_duplicate(server):
    httpd, _, out = server
    with pytest.raises(urllib.error.HTTPError) as e:
        _post(httpd, "decide", {"keys": [A.key, C.key], "decision": "duplicate"})  # the library has no UC
    assert e.value.code == 400
    assert read_decisions(out) == {}


def test_file_missing_from_the_library_can_still_be_imported(server):
    httpd, _, out = server
    assert _post(httpd, "decide", {"keys": [C.key], "decision": "import"}) == {"saved": 1}
    assert read_decisions(out) == {C.key: "import"}


def test_deciding_keeps_an_edit_made_by_hand_while_the_page_is_open(server):
    httpd, _, out = server
    write_decisions(out, {B.key: "import"})
    _post(httpd, "decide", {"keys": [A.key], "decision": "duplicate"})
    assert read_decisions(out) == {A.key: "duplicate", B.key: "import"}
    assert _row_for(httpd, "b.jpg")["decision"] == "import"


def test_a_review_file_that_cannot_be_read_is_explained_and_left_alone(server):
    httpd, _, out = server
    path = out / "photos/uncertain-reviewed.csv"
    path.write_bytes("key,decision\ndisk:Фото.jpg,import\n".encode("cp1251"))
    before = path.read_bytes()
    for send in (lambda: _post(httpd, "decide", {"keys": [A.key], "decision": "import"}), lambda: _get(httpd, "rows")):
        with pytest.raises(urllib.error.HTTPError) as e:
            send()
        assert e.value.code == 409 and "UTF-8" in json.load(e.value)["error"]
    assert path.read_bytes() == before


@pytest.mark.parametrize("dropped", [BrokenPipeError(), ConnectionResetError()])
def test_browser_dropping_a_connection_prints_nothing(server, capsys, dropped):
    try:
        raise dropped
    except ConnectionError:
        server[0].handle_error(None, ("127.0.0.1", 1))
    assert capsys.readouterr().err == ""


def test_other_server_errors_are_still_printed(server, capsys):
    try:
        raise KeyError("a bug")
    except KeyError:
        server[0].handle_error(None, ("127.0.0.1", 1))
    assert "a bug" in capsys.readouterr().err


def test_show_opens_the_library_item_of_that_row(server):
    httpd, lib, _ = server
    row = _row_for(httpd, "a.jpg")
    assert _post(httpd, "show", {"n": row["n"]}) == {"shown": True}
    assert lib.shown == ["UA"]


def test_show_explains_when_photos_refuses(server):
    httpd, lib, _ = server
    lib.show_in_photos = lambda uuid: (_ for _ in ()).throw(RuntimeError("Photos did not respond"))
    row = _row_for(httpd, "a.jpg")
    assert _post(httpd, "show", {"n": row["n"]}) == {"shown": False, "error": "Photos did not respond"}


def test_run_review_with_nothing_uncertain_says_so(tmp_path, capsys):
    o = tmp_path / "out"
    write_files_csv(o / "yandex/files.csv", [NEW])
    write_matches(o / "photos", [Match(NEW, "new", "")])
    assert review.run_review(o, FakeClient(), FakeLib()) == 0
    assert "Nothing to review" in capsys.readouterr().out


def test_run_review_warns_when_no_preview_arrived(out, capsys):
    client = FakeClient(failing={A.key, B.key, C.key})
    assert review.run_review(out, client, FakeLib(), serve=lambda httpd: None, open_page=lambda url: None) == 0
    assert "--env" in capsys.readouterr().out


def test_run_review_opens_the_page_and_settles_copies_first(out, tmp_path, capsys):
    original = tmp_path / "original.jpg"
    original.write_bytes(b"aaaa")
    match_a_by_its_bytes(out)
    opened = []
    rc = review.run_review(out, FakeClient(), FakeLib({"UA": lib_item("UA", original=original)}),
                           serve=lambda httpd: None, open_page=opened.append)
    assert rc == 0
    assert read_decisions(out) == {A.key: "duplicate"}
    assert opened and opened[0].startswith("http://127.0.0.1:")
    assert "1 " in capsys.readouterr().out


def test_a_preview_this_mac_cannot_save_is_put_down_to_the_disk_not_the_token(out, monkeypatch, capsys):
    # The disk filled up: the review still opens with the previews that are here
    rows = review.load_rows(out, FakeLib())
    real_write = Path.write_bytes

    def full_disk(self, data):
        if self.suffix == ".tmp":
            real_write(self, data[:1])  # part of it reached the disk
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_write(self, data)

    monkeypatch.setattr(Path, "write_bytes", full_disk)
    assert review.fetch_previews(FakeClient(), rows, out) == 0  # what Yandex would not give
    assert f"{len(rows)} previews could not be saved on this Mac" in capsys.readouterr().out
    assert not list((out / "photos/review").glob("*.tmp"))


def test_ctrl_c_tells_the_running_preview_requests_to_give_up(out):
    rows = review.load_rows(out, FakeLib())

    class Interrupted(FakeClient):
        def preview(self, f, size):
            raise KeyboardInterrupt

    client = Interrupted()
    with pytest.raises(KeyboardInterrupt):
        review.fetch_previews(client, rows, out)
    assert client.stopped
