import csv
import errno
import hashlib
import json
import os
import sys
import threading
import unicodedata
from pathlib import Path

import pytest

from conftest import make_yfile
from ydisk import choices, drive_cmd
from ydisk.drive_cmd import run_drive
from ydisk.inventory import write_files_csv
from ydisk.matching import Match, write_decisions, write_matches
from ydisk.space import GB
from ydisk.state import Ledger
from ydisk.yandex import ChecksumError


def md5(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


DOC = make_yfile(path="Документы/отчёт (1).pdf", md5=md5(b"doc"), size=3, kind="other", capture=None)
BOOK = make_yfile(path="Books/a.epub", md5=md5(b"book"), size=4, kind="other", capture=None)
PHOTO = make_yfile(path="Фотокамера/a.jpg", md5=md5(b"photo"), size=5)
CONTENT = {DOC.key: b"doc", BOOK.key: b"book", PHOTO.key: b"photo"}


class FakeClient:
    def __init__(self, failing=()):
        self.failing, self.downloads, self.stopped = set(failing), [], False

    def download(self, f, dest):
        self.downloads.append(f.key)
        if f.key in self.failing:
            raise ChecksumError("checksum")
        dest.write_bytes(CONTENT[f.key])

    def checksum(self, f):
        return f.md5 or md5(CONTENT[f.key])  # what Yandex says when asked about the file alone

    def stop_downloads(self):
        self.stopped = True


@pytest.fixture
def out(tmp_path):
    o = tmp_path / "out"
    write_files_csv(o / "yandex/files.csv", [DOC, BOOK, PHOTO])
    (o / "summary.json").write_text(json.dumps({"photos_new_bytes": 0, "drive_bytes": 7, "icloud_free": 10**12, "counts": {}}))
    return o


@pytest.fixture
def root(tmp_path):
    drive = tmp_path / "CloudDocs"
    drive.mkdir()
    return drive / "Yandex Disk"


def go(out, root, apply=True, client=None, disk_free=lambda p: (1000 * GB, 500 * GB), limit=None):
    client = client or FakeClient()
    rc = run_drive(out, apply, client, Ledger(out / "state.csv"), root=root, limit=limit, disk_free=disk_free)
    return rc, client, Ledger(out / "state.csv")


def test_copies_mirroring_path(out, root):
    rc, _, ledger = go(out, root)
    assert rc == 0
    assert (root / "Документы/отчёт (1).pdf").read_bytes() == b"doc"
    assert (root / "Books/a.epub").read_bytes() == b"book"
    assert ledger.status(DOC.key) == "copied"


def test_camera_files_are_not_copied(out, root):
    _, client, _ = go(out, root)
    assert PHOTO.key not in client.downloads and not (root / "Фотокамера").exists()


@pytest.mark.parametrize("path", ["Projects/app.NoSync/notes.txt", "Projects/archive.nosync", "Projects/THUMBS.DB"])
def test_drive_leaves_sync_excluded_files_on_yandex(out, root, capsys, path):
    f = make_yfile(path=path, md5="m", kind="other", capture=None)
    write_files_csv(out / "yandex/files.csv", [f, DOC])
    assert drive_cmd.space_to_copy([f, DOC], root, Ledger(out / "state.csv")) == (DOC.size, [])
    rc, client, ledger = go(out, root, limit=1)
    assert rc == 0 and client.downloads == [DOC.key]
    assert ledger.status(f.key) == "excluded"
    assert not (root / f.local_path).exists()
    printed = capsys.readouterr().out
    assert "still only on Yandex Disk (excluded: 1)" in printed and "./ydisk ignore PATH" in printed
    go(out, root)  # a run again adds no row for it
    assert (out / "state.csv").read_text(encoding="utf-8").count(f.key) == 1


def test_drive_names_an_ignored_file_icloud_drive_wont_sync_apart(out, root, capsys):
    f = make_yfile(path="Projects/Thumbs.db", md5="m", kind="other", capture=None)
    write_files_csv(out / "yandex/files.csv", [f, DOC])
    choices.write_choices(out, {f.key: choices.IGNORE})
    assert go(out, root)[0] == 0
    printed = capsys.readouterr().out
    assert "except 1 files you chose to leave on Yandex Disk" in printed and "excluded" not in printed


ARCHIVE = make_yfile(path="Фотокамера/2007 Отпуск.rar", md5=md5(b"rar"), size=3, kind="other", capture=None)


def _only_archive(out):
    from ydisk.matching import Match, write_matches
    CONTENT[ARCHIVE.key] = b"rar"
    write_files_csv(out / "yandex/files.csv", [ARCHIVE])
    write_matches(out / "photos", [Match(ARCHIVE, "unreadable", "not a photo or video")])


def test_camera_folder_files_photos_cannot_take_are_copied(out, root):
    # Camera folders hold archives, Photoshop files and notes too; Photos takes none of them
    _only_archive(out)
    _, _, ledger = go(out, root)
    assert (root / "Фотокамера/2007 Отпуск.rar").read_bytes() == b"rar" and ledger.status(ARCHIVE.key) == "copied"


def test_camera_folder_files_photos_cannot_take_are_left_until_copied(out, root, capsys):
    _only_archive(out)
    go(out, root, apply=False)
    assert "1 items have not been brought over yet" in capsys.readouterr().out
    go(out, root)
    # Only status, which reads iCloud's upload flags, can say it is in iCloud
    printed = capsys.readouterr().out
    assert "Everything listed is copied" in printed and "now in iCloud" not in printed


def test_dry_run_changes_nothing(out, root, capsys):
    rc, client, _ = go(out, root, apply=False)
    assert rc == 0 and client.downloads == [] and not root.exists()
    assert "Nothing was changed" in capsys.readouterr().out


def test_same_content_existing_is_skipped(out, root):
    (root / "Books").mkdir(parents=True)
    (root / "Books/a.epub").write_bytes(b"book")
    _, client, ledger = go(out, root)
    assert BOOK.key not in client.downloads and ledger.status(BOOK.key) == "exists"


def test_existing_copy_of_a_file_listed_without_a_checksum_is_checked_by_yandexs(out, root):
    # The listing can leave the md5 out; an empty one matched no file, so every copy was a conflict
    bare = make_yfile(path="Books/b.epub", md5="", size=4, kind="other", capture=None)
    CONTENT[bare.key] = b"book"
    write_files_csv(out / "yandex/files.csv", [bare])
    (root / "Books").mkdir(parents=True)
    (root / "Books/b.epub").write_bytes(b"book")
    _, client, ledger = go(out, root)
    assert ledger.status(bare.key) == "exists" and bare.key not in client.downloads


def test_different_existing_is_never_overwritten(out, root):
    (root / "Books").mkdir(parents=True)
    (root / "Books/a.epub").write_bytes(b"old")
    _, client, ledger = go(out, root)
    assert (root / "Books/a.epub").read_bytes() == b"old" and ledger.status(BOOK.key) == "conflict"
    rows = list(csv.DictReader((out / "drive/conflicts.csv").open(encoding="utf-8")))
    assert [r["key"] for r in rows] == [BOOK.key]


def test_existing_dest_with_nfd_name_is_detected(out, root):
    nfd = root / unicodedata.normalize("NFD", "Документы/отчёт (1).pdf")
    nfd.parent.mkdir(parents=True)
    nfd.write_bytes(b"doc")
    _, client, ledger = go(out, root)
    assert DOC.key not in client.downloads and ledger.status(DOC.key) == "exists"


def test_failed_download_is_recorded(out, root):
    _, _, ledger = go(out, root, client=FakeClient(failing={DOC.key}))
    assert ledger.status(DOC.key) == "failed" and not (root / "Документы/отчёт (1).pdf").exists()


def test_done_items_are_skipped_on_rerun(out, root):
    go(out, root)
    _, client, _ = go(out, root)
    assert client.downloads == []


def test_stops_before_disk_fills(out, root, capsys):
    _, client, _ = go(out, root, disk_free=lambda p: (100 * GB, 15 * GB))
    assert client.downloads == [] and "Not enough free disk space" in capsys.readouterr().out


def test_copies_the_files_that_fit_before_stopping_for_space(out, root, monkeypatch, capsys):
    # One at a time: unlike a real disk, this one doesn't count a download until it is in iCloud Drive
    import ydisk.drive_cmd as drive_cmd
    monkeypatch.setattr(drive_cmd, "DOWNLOAD_WORKERS", 1)

    def free(path):  # room for DOC (3 bytes) but then not for BOOK (4)
        used = sum(p.stat().st_size for p in root.rglob("*") if p.is_file()) if root.exists() else 0
        return 100 * GB, 15 * GB + 5 - used

    _, client, ledger = go(out, root, disk_free=free)
    assert ledger.status(DOC.key) == "copied" and BOOK.key not in client.downloads
    assert "Not enough free disk space" in capsys.readouterr().out


def test_a_slow_download_does_not_hold_back_the_files_after_it(out, root, monkeypatch):
    # At Yandex's slowest one large video takes hours; the other downloads go on meanwhile
    import ydisk.drive_cmd as drive_cmd
    monkeypatch.setattr(drive_cmd, "DOWNLOAD_WORKERS", 2)
    files = [make_yfile(path=f"Docs/{n:02d}.txt", md5=md5(b"t"), size=1, kind="other", capture=None) for n in range(30)]
    write_files_csv(out / "yandex/files.csv", files)
    last_done, waited = threading.Event(), []

    class SlowFirst(FakeClient):
        def download(self, f, dest):
            if f.key == files[0].key:
                waited.append(last_done.wait(timeout=2))
            dest.write_bytes(b"t")
            if f.key == files[-1].key:
                last_done.set()

    go(out, root, client=SlowFirst())
    assert waited == [True]


def test_a_big_disk_keeps_the_same_reserve(out, root):
    # macOS frees uploaded Photos originals only when the disk is nearly full; 10% of a big disk never is
    _, client, _ = go(out, root, disk_free=lambda p: (500 * GB, 40 * GB))
    assert client.downloads != []


@pytest.mark.parametrize("same_disk", [True, False])
@pytest.mark.parametrize("full", ["icloud drive", "out"])
def test_stops_when_either_disk_is_full_though_the_other_is_not(out, root, monkeypatch, capsys, same_disk, full):
    # With --out on another disk the downloads land there, but iCloud Drive keeps its files on the Mac's disk
    monkeypatch.setattr(drive_cmd, "_same_disk", lambda *_: same_disk)
    full_disk = out if full == "out" else root.parent
    _, client, _ = go(out, root, disk_free=lambda p: (100 * GB, 15 * GB) if p == full_disk else (2000 * GB, 1000 * GB))
    assert client.downloads == [] and "Not enough free disk space" in capsys.readouterr().out


def test_icloud_drive_missing(out, tmp_path, capsys):
    rc, client, _ = go(out, tmp_path / "nowhere/Yandex Disk")
    assert rc == 1 and client.downloads == [] and "iCloud Drive is not turned on" in capsys.readouterr().err


def test_apply_refuses_when_icloud_too_small(out, root, capsys):
    (out / "summary.json").write_text(json.dumps({"photos_new_bytes": 0, "drive_bytes": 7, "icloud_free": 1, "counts": {}}))
    rc, client, _ = go(out, root)
    assert rc == 1 and client.downloads == []


def test_limit_caps_items(out, root):
    _, client, _ = go(out, root, limit=1)
    assert len(client.downloads) == 1


def test_final_message_includes_uncertain_photos(out, root, capsys):
    from ydisk.matching import Match, write_matches
    write_matches(out / "photos", [Match(PHOTO, "uncertain", "why")])
    go(out, root)
    printed = capsys.readouterr().out
    assert "uncertain: 1" in printed and "Everything listed" not in printed


def test_does_not_claim_done_while_files_remain(out, root, capsys):
    go(out, root, apply=False)
    printed = capsys.readouterr().out
    # two drive files, and the camera photo that was never matched, which only match can move along
    assert "Everything" not in printed and "2 items have not been brought over yet" in printed
    assert "1 camera files are new or changed since the last match. Run ./ydisk match" in printed


def test_reports_photos_still_to_import(out, root, capsys):
    from ydisk.matching import Match, write_matches
    write_matches(out / "photos", [Match(PHOTO, "new", "")])
    go(out, root)
    printed = capsys.readouterr().out
    assert "Everything" not in printed and "1 items have not been brought over yet" in printed


def _case_case(out):
    upper = make_yfile(path="Docs/Report.pdf", md5=md5(b"UPPER"), size=5, kind="other", capture=None)
    lower = make_yfile(path="Docs/report.pdf", md5=md5(b"lower"), size=5, kind="other", capture=None)
    CONTENT[upper.key], CONTENT[lower.key] = b"UPPER", b"lower"
    write_files_csv(out / "yandex/files.csv", [upper, lower])
    return upper, lower


def test_case_collision_never_mixes_or_overwrites(out, root):
    upper, lower = _case_case(out)
    _, _, ledger = go(out, root)
    statuses = sorted([ledger.status(upper.key), ledger.status(lower.key)])
    assert statuses == ["conflict", "copied"]
    [placed] = list((root / "Docs").iterdir())
    assert placed.read_bytes() in (b"UPPER", b"lower")


def test_a_file_and_a_folder_spelled_alike_in_one_listing_never_fail(out, root):
    # Copied side by side, either can get its name first
    file = make_yfile(path="Docs/Photos", md5=md5(b"file"), size=4, kind="other", capture=None)
    inside = make_yfile(path="Docs/photos/a.txt", md5=md5(b"in"), size=2, kind="other", capture=None)
    CONTENT[file.key], CONTENT[inside.key] = b"file", b"in"
    write_files_csv(out / "yandex/files.csv", [file, inside])
    _, _, ledger = go(out, root)
    assert sorted([ledger.status(file.key), ledger.status(inside.key)]) == ["conflict", "copied"]


def test_existing_part_file_is_untouched(out, root):
    (root / "Books").mkdir(parents=True)
    (root / "Books/a.epub.part").write_bytes(b"someone else's download")
    go(out, root)
    assert (root / "Books/a.epub.part").read_bytes() == b"someone else's download"
    assert (root / "Books/a.epub").read_bytes() == b"book"


class ExplodingClient(FakeClient):
    def download(self, f, dest):
        if f.key == DOC.key:
            raise OSError("File name too long")
        super().download(f, dest)


def test_unexpected_download_error_is_failed_not_crash(out, root, capsys):
    rc, _, ledger = go(out, root, client=ExplodingClient())
    assert rc == 0 and ledger.status(DOC.key) == "failed" and ledger.status(BOOK.key) == "copied"
    assert "Do not delete your Yandex Disk" in capsys.readouterr().out


class InterruptingClient(FakeClient):
    def download(self, f, dest):
        self.downloads.append(f.key)
        raise KeyboardInterrupt


def test_ctrl_c_cancels_queued_copies(out, root, monkeypatch):
    import ydisk.drive_cmd as drive_cmd
    monkeypatch.setattr(drive_cmd, "DOWNLOAD_WORKERS", 1)
    rc, client, _ = go(out, root, client=InterruptingClient())
    assert rc == 130 and len(client.downloads) == 1
    assert client.stopped  # the downloads already running give up too


def test_ctrl_c_still_reports_files_passed_over_for_space(out, root, monkeypatch, capsys):
    monkeypatch.setattr(drive_cmd, "DOWNLOAD_WORKERS", 1)
    big = make_yfile(path="Books/large.epub", size=40 * GB, kind="other")
    write_files_csv(out / "yandex/files.csv", [big, DOC])
    rc, client, _ = go(out, root, client=InterruptingClient(), disk_free=lambda p: (100 * GB, 20 * GB))
    assert rc == 130 and client.downloads == [DOC.key]
    assert "Not enough free disk space for 1 files" in capsys.readouterr().out


def test_apply_counts_files_marked_import_in_the_space_check(out, root, capsys):
    write_matches(out / "photos", [Match(PHOTO, "uncertain", "why", "L")])
    write_decisions(out, {PHOTO.key: "import"})
    (out / "summary.json").write_text(json.dumps({"photos_new_bytes": 0, "drive_bytes": 7, "icloud_free": 10, "counts": {}}))
    rc, client, _ = go(out, root)
    assert rc == 1 and client.downloads == [] and "short" in capsys.readouterr().err


def test_unreadable_destination_fails_only_that_file(out, root, capsys):
    (root / "Books").mkdir(parents=True)
    (root / "Books/a.epub").write_bytes(b"old")
    (root / "Books/a.epub").chmod(0)
    rc, _, ledger = go(out, root)
    assert rc == 0 and ledger.status(BOOK.key) == "failed" and ledger.status(DOC.key) == "copied"
    assert "Do not delete your Yandex Disk" in capsys.readouterr().out


@pytest.mark.parametrize("in_the_way", ["Books/a.epub", "Books"], ids=["a folder where it goes", "a file where its folder goes"])
def test_a_file_and_a_folder_spelled_alike_are_a_conflict(out, root, in_the_way):
    # The Mac's disk ignores letter case, so Yandex's file Docs/Photos and folder Docs/photos collide.
    # Neither can ever be copied, so trying again on every run would not help
    blocker = root / in_the_way
    if in_the_way == "Books":
        root.mkdir()
        blocker.write_bytes(b"a file")
    else:
        blocker.mkdir(parents=True)
    _, _, ledger = go(out, root)
    assert ledger.status(BOOK.key) == "conflict" and ledger.status(DOC.key) == "copied"
    rows = list(csv.DictReader((out / "drive/conflicts.csv").open(encoding="utf-8")))
    assert [(r["key"], r["existing_file"]) for r in rows] == [(BOOK.key, str(blocker))]
    _, client, _ = go(out, root)
    assert client.downloads == [] and len(list(csv.reader((out / "drive/conflicts.csv").open()))) == 2


def _with_conflict(root):
    (root / "Books").mkdir(parents=True)
    (root / "Books/a.epub").write_bytes(b"old")


def test_known_conflict_is_not_hashed_or_reported_again(out, root, monkeypatch, capsys):
    # Reading an iCloud file can download it again, and each run would add another report row
    import ydisk.drive_cmd as drive_cmd
    _with_conflict(root)
    go(out, root)
    monkeypatch.setattr(drive_cmd, "_md5_of", lambda path: pytest.fail("hashed again"))
    capsys.readouterr()
    go(out, root, apply=False)
    assert "0 files to copy" in capsys.readouterr().out
    _, client, ledger = go(out, root)
    assert client.downloads == [] and ledger.status(BOOK.key) == "conflict"
    assert len(list(csv.DictReader((out / "drive/conflicts.csv").open(encoding="utf-8")))) == 1


def test_conflict_is_copied_once_the_other_file_is_moved_away(out, root):
    _with_conflict(root)
    go(out, root)
    (root / "Books/a.epub").rename(root / "Books/mine.epub")
    _, _, ledger = go(out, root)
    assert ledger.status(BOOK.key) == "copied" and (root / "Books/a.epub").read_bytes() == b"book"


def test_conflicts_report_gets_one_header_from_many_threads(out, tmp_path):
    from ydisk.drive_cmd import _note_conflict
    conflicts = out / "drive/conflicts.csv"
    for _ in range(30):
        conflicts.unlink(missing_ok=True)
        start = threading.Barrier(6)

        def note():
            start.wait()
            _note_conflict(out, DOC, tmp_path / "x")

        threads = [threading.Thread(target=note) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        rows = list(csv.reader(conflicts.open(encoding="utf-8")))
        assert sum(row[0] == "key" for row in rows) == 1 and len(rows) == 7


def _other_volume(monkeypatch):
    """os.link refuses to link the download into iCloud Drive, as when --out is on another volume."""
    import ydisk.drive_cmd as drive_cmd
    real_link = os.link

    def link(src, dest):
        if "drive/tmp" in str(src):
            raise OSError(errno.EXDEV, "Cross-device link")
        real_link(src, dest)

    monkeypatch.setattr(drive_cmd.os, "link", link)


def test_copy_from_another_volume_lands_whole(out, root, monkeypatch):
    _other_volume(monkeypatch)
    _, _, ledger = go(out, root)
    assert ledger.status(BOOK.key) == "copied" and sorted(p.name for p in (root / "Books").iterdir()) == ["a.epub"]
    assert (root / "Books/a.epub").read_bytes() == b"book"


def test_copy_from_another_volume_never_overwrites(out, root, monkeypatch):
    _other_volume(monkeypatch)
    real_exists = Path.exists
    (root / "Books").mkdir(parents=True)
    monkeypatch.setattr(Path, "exists", lambda p: False if p.name == "a.epub" else real_exists(p))  # lost the race
    (root / "Books/a.epub").write_bytes(b"old")
    _, _, ledger = go(out, root)
    assert ledger.status(BOOK.key) == "conflict" and (root / "Books/a.epub").read_bytes() == b"old"


def test_copy_that_dies_midway_leaves_nothing_in_icloud_drive(out, root, monkeypatch):
    _other_volume(monkeypatch)

    def dies(src, dest):
        dest.write(b"half")
        raise OSError("Input/output error")

    monkeypatch.setattr("shutil.copyfileobj", dies)
    _, _, ledger = go(out, root)
    assert ledger.status(BOOK.key) == "failed" and list((root / "Books").iterdir()) == []


def test_the_copies_a_power_loss_leaves_are_listed_and_kept(out, root, monkeypatch):
    _other_volume(monkeypatch)
    parts = []

    def dies(src, copy):
        parts.append(Path(copy.name))
        raise OSError("Input/output error")

    monkeypatch.setattr("shutil.copyfileobj", dies)
    go(out, root)
    for part in parts:  # as a power loss leaves them: the finally in _place never runs
        part.write_bytes(b"half")
    drive_cmd.report_staging_leftovers(out, [DOC, BOOK, PHOTO], root)
    with (out / "drive/staging-leftovers.csv").open(encoding="utf-8") as stream:
        listed = [row["relative_path"] for row in csv.DictReader(stream)]
    assert len(parts) == 2 and sorted(listed) == sorted(str(part.relative_to(root)) for part in parts)
    assert all(part.read_bytes() == b"half" for part in parts)


def test_drive_before_list_says_what_to_run(out, root, capsys):
    (out / "yandex/files.csv").unlink()
    rc, client, _ = go(out, root)
    assert rc == 1 and client.downloads == [] and "./ydisk list" in capsys.readouterr().err


def test_limit_of_zero_copies_nothing(out, root):
    _, client, _ = go(out, root, limit=0)
    assert client.downloads == []


def test_final_message_ignores_ledger_rows_for_files_no_longer_listed(out, root, capsys):
    write_files_csv(out / "yandex/files.csv", [DOC, BOOK])
    Ledger(out / "state.csv").record("disk:gone.pdf", "failed", "HTTP 404")
    go(out, root)
    assert "Everything listed is copied" in capsys.readouterr().out


def test_downloads_a_killed_run_left_are_cleared_before_copying(out, root):
    # A power loss during six multi-GB downloads left them there, and the space check counts them
    leftovers = [out / "drive/tmp/0f3c9d2e7a1b4c5d8e9f0a1b2c3d4e5f", out / "drive/tmp/.9a8b7c6d5e4f3a2b1c0d9e8f7a6b5c4d.part"]
    for path in leftovers:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"half a download")
    go(out, root, apply=False)
    assert all(path.exists() for path in leftovers)  # a dry run changes nothing
    _, _, ledger = go(out, root)
    assert not any(path.exists() for path in leftovers) and ledger.status(BOOK.key) == "copied"


def test_a_file_changed_on_yandex_after_it_was_copied_is_reported_not_overwritten(out, root, capsys, monkeypatch):
    # list marks it changed; the older version in iCloud Drive stays, and the new one is a conflict
    note = make_yfile(path="Books/note.txt", md5=md5(b"v1"), size=2, kind="other", capture=None)
    monkeypatch.setitem(CONTENT, note.key, b"v1")  # put back after the test, for the tests after it
    write_files_csv(out / "yandex/files.csv", [note])
    go(out, root)
    edited = make_yfile(path="Books/note.txt", md5=md5(b"v2"), size=2, kind="other", capture=None)
    monkeypatch.setitem(CONTENT, note.key, b"v2")
    Ledger(out / "state.csv").mark_changed({note.key: note.md5}, {note.key: edited.md5})
    write_files_csv(out / "yandex/files.csv", [edited])
    capsys.readouterr()
    _, _, ledger = go(out, root)
    assert (root / "Books/note.txt").read_bytes() == b"v1" and ledger.status(note.key) == "conflict"
    assert "still only on Yandex Disk (conflict: 1)" in capsys.readouterr().out


def test_a_file_too_big_for_the_disk_does_not_hold_back_the_others(out, root, monkeypatch, capsys):
    # Else every run would stop at it, and no file after it would ever be copied
    import ydisk.drive_cmd as drive_cmd
    monkeypatch.setattr(drive_cmd, "DOWNLOAD_WORKERS", 1)
    big = make_yfile(path="Видео/big.mkv", md5=md5(b"big"), size=40 * GB, kind="other", capture=None)
    write_files_csv(out / "yandex/files.csv", [big, DOC, BOOK])
    _, client, ledger = go(out, root, disk_free=lambda p: (100 * GB, 50 * GB))
    assert big.key not in client.downloads and ledger.status(BOOK.key) == "copied"
    assert "Not enough free disk space for 1 files" in capsys.readouterr().out


def test_a_big_file_with_an_older_copy_in_its_place_needs_no_disk_space(out, root, capsys):
    # Changed on Yandex after it was copied: it is checked against that copy, never downloaded
    big = make_yfile(path="Видео/big.mkv", md5=md5(b"big v2"), size=40 * GB, kind="other", capture=None)
    write_files_csv(out / "yandex/files.csv", [big])
    (root / "Видео").mkdir(parents=True)
    (root / "Видео/big.mkv").write_bytes(b"big v1")
    Ledger(out / "state.csv").record(big.key, "changed")
    _, client, ledger = go(out, root, disk_free=lambda p: (100 * GB, 50 * GB))
    assert ledger.status(big.key) == "conflict" and client.downloads == []
    assert "Not enough free disk space" not in capsys.readouterr().out

def test_a_file_in_its_place_that_icloud_keeps_off_the_mac_needs_room_to_be_compared(out, root, capsys):
    # Reading it brings it back onto the disk. Moved off the Mac it keeps its size, but no blocks, as here
    big = make_yfile(path="Видео/big.mkv", md5=md5(b"big v2"), size=40 * GB, kind="other", capture=None)
    write_files_csv(out / "yandex/files.csv", [big])
    (root / "Видео").mkdir(parents=True)
    with (root / "Видео/big.mkv").open("wb") as f:
        f.truncate(40 * GB)
    Ledger(out / "state.csv").record(big.key, "changed")
    _, client, ledger = go(out, root, disk_free=lambda p: (100 * GB, 50 * GB))
    assert ledger.status(big.key) == "changed" and client.downloads == []
    assert "Not enough free disk space for 1 files" in capsys.readouterr().out

@pytest.mark.parametrize("moved_away", [True, False])
# failed: comparing it with the older copy failed once, as when iCloud could not bring that copy back
@pytest.mark.parametrize("status", ["conflict", "failed"])
def test_a_file_match_left_out_of_the_space_needed_counts_once_its_place_is_free(out, root, capsys, moved_away,
                                                                                  status):
    # Its older copy was moved away, as conflicts.csv invites, so drive would copy it now
    big = make_yfile(path="Видео/big.mkv", md5=md5(b"big"), size=40 * GB, kind="other", capture=None)
    write_files_csv(out / "yandex/files.csv", [big])
    Ledger(out / "state.csv").record(big.key, status, str(root / big.local_path))
    if not moved_away:
        (root / "Видео").mkdir(parents=True)
        (root / "Видео/big.mkv").write_bytes(b"other")
    (out / "summary.json").write_text(json.dumps({"photos_new_bytes": 0, "drive_bytes": 0, "drive_held": [big.key],
                                                  "icloud_free": 10 * GB, "counts": {}}))
    rc, client, _ = go(out, root)
    assert client.downloads == []
    assert (rc == 1 and "Not enough iCloud space" in capsys.readouterr().err) == moved_away


def test_the_room_counts_a_running_download_once():
    # Its bytes on the disk already lower the free space, so only the rest of it is still to come
    from ydisk.drive_cmd import _Room
    from ydisk.space import SAFETY_MARGIN
    downloaded = [0]
    room = _Room(lambda: SAFETY_MARGIN + 25 - downloaded[0], lambda: downloaded[0])
    assert room.take(10)
    downloaded[0] = 10  # all of it, not yet placed in iCloud Drive
    assert room.take(10)
    assert not room.take(10)


def test_a_finished_download_leaves_the_folder_as_it_gives_back_its_room(tmp_path):
    # Cleared before, the free space would show its copy in iCloud Drive while its size still counted
    # as to come, and a file starting in between would be refused for room it has
    from ydisk.drive_cmd import _Room, _bytes_in
    from ydisk.space import SAFETY_MARGIN
    free = [SAFETY_MARGIN + 15]
    room = _Room(lambda: free[0], lambda: _bytes_in(tmp_path))
    assert room.take(10)
    download = tmp_path / "0f3c9d2e"
    download.write_bytes(b"x" * 10)  # then placed in iCloud Drive, which keeps those bytes on the disk
    free[0] -= 10
    room.give_back(10, download)
    assert not download.exists() and room.take(5)


def test_no_download_is_left_in_the_folder(out, root):
    go(out, root, client=FakeClient(failing=[BOOK.key]))
    assert list((out / "drive/tmp").iterdir()) == []


def test_bytes_in_adds_up_the_running_downloads(tmp_path):
    from ydisk.drive_cmd import _bytes_in
    assert _bytes_in(tmp_path / "not yet made") == 0
    (tmp_path / "0f3c9d2e").write_bytes(b"123")
    (tmp_path / ".9a8b7c6d.part").write_bytes(b"45")
    assert _bytes_in(tmp_path) == 5


def test_downloads_to_another_disk_keep_their_full_size_reserved_at_destination():
    from ydisk.space import SAFETY_MARGIN

    downloaded = [0]
    room = drive_cmd._Room(lambda: SAFETY_MARGIN + 50 - downloaded[0], lambda: downloaded[0],
                           lambda: SAFETY_MARGIN + 15)
    assert room.take(10)
    downloaded[0] = 10
    assert not room.take(10)
    assert room.short_at == SAFETY_MARGIN + 15


def test_downloads_on_another_disk_only_reserve_unwritten_bytes_there(out, root, monkeypatch):
    from ydisk.space import SAFETY_MARGIN

    first_written, second_started = threading.Event(), threading.Event()
    room_needed = drive_cmd._room_needed
    monkeypatch.setattr(drive_cmd, "_same_disk", lambda *_: False)

    def need(f, root):
        if f == BOOK:
            assert first_written.wait(2)
        return room_needed(f, root)

    monkeypatch.setattr(drive_cmd, "_room_needed", need)

    class OverlappingDownloads(FakeClient):
        def download(self, f, dest):
            super().download(f, dest)
            if f == DOC:
                first_written.set()
                second_started.wait(2)
            else:
                second_started.set()

    def free(path):
        used = drive_cmd._bytes_in(out / "drive/tmp") if path == out else 0
        return 100 * GB, SAFETY_MARGIN + DOC.size + BOOK.size - used

    _, client, ledger = go(out, root, client=OverlappingDownloads(), disk_free=free)
    assert client.downloads == [DOC.key, BOOK.key]
    assert ledger.status(DOC.key) == ledger.status(BOOK.key) == "copied"


@pytest.mark.skipif(sys.platform != "darwin", reason="reads macOS's own iCloud flags")
def test_icloud_never_uploads_a_file_outside_icloud_drive(tmp_path):
    # Read from macOS itself, as status reads each copied file's: one iCloud doesn't sync is never uploaded
    (tmp_path / "Thumbs.db").write_bytes(b"x")
    assert drive_cmd.upload_problem(tmp_path / "Thumbs.db") == drive_cmd.NEVER_UPLOADED


def test_not_uploaded_lists_the_copied_files_icloud_lacks(tmp_path, monkeypatch):
    uploaded = make_yfile(path="Books/b.epub", md5="b", kind="other", capture=None)
    moved_away = make_yfile(path="Books/c.epub", md5="c", kind="other", capture=None)
    in_photos = make_yfile(path="Books/cover.jpg", md5="j", capture=None)  # before a camera folder was taken back
    ledger = Ledger(tmp_path / "state.csv")
    for f in (DOC, BOOK, uploaded, moved_away, PHOTO, in_photos):
        ledger.record(f.key, "exists" if f is BOOK else "imported" if f is in_photos else "copied")
    for f in (DOC, BOOK, uploaded, PHOTO):
        (tmp_path / "root" / f.local_path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / "root" / f.local_path).write_bytes(b"x")
    # Every file but `uploaded` is still to upload: a camera file and one Photos has must not be listed all the same
    problems = {DOC.local_path: drive_cmd.NEVER_UPLOADED, uploaded.local_path: None}
    monkeypatch.setattr(drive_cmd, "upload_problem", lambda path: problems.get(
        path.relative_to(tmp_path / "root").as_posix(), drive_cmd.NOT_UPLOADED_YET))
    found = drive_cmd.not_uploaded([DOC, BOOK, uploaded, moved_away, PHOTO, in_photos], tmp_path / "root", ledger)
    assert found == [(DOC, drive_cmd.NEVER_UPLOADED), (BOOK, drive_cmd.NOT_UPLOADED_YET),
                     (moved_away, drive_cmd.NOT_THERE)]


def _flags(monkeypatch, root, flags):
    """Stands in for macOS's iCloud flags: {(path under root, flag): value}, None for any other."""
    monkeypatch.setattr(drive_cmd, "_flag", lambda path, key: flags.get((path.relative_to(root).as_posix(), key)))


def test_a_file_in_a_package_is_uploaded_with_its_package(tmp_path, monkeypatch):
    # iCloud uploads a package such as Trip.rtfd as one item: the files inside never read as uploaded
    note = make_yfile(path="Notes/Trip.rtfd/TXT.rtf", md5="n", kind="other", capture=None)
    root = tmp_path / "root"
    (root / note.local_path).parent.mkdir(parents=True)
    (root / note.local_path).write_bytes(b"x")
    ledger = Ledger(tmp_path / "state.csv")
    ledger.record(note.key, "copied")
    inside = {("Notes/Trip.rtfd/TXT.rtf", "NSURLIsUbiquitousItemKey"): True,
              ("Notes/Trip.rtfd", "NSURLIsPackageKey"): True, ("Notes/Trip.rtfd", "NSURLIsUbiquitousItemKey"): True}
    _flags(monkeypatch, root, {**inside, ("Notes/Trip.rtfd", "NSURLUbiquitousItemIsUploadedKey"): True})
    assert drive_cmd.not_uploaded([note], root, ledger) == []
    _flags(monkeypatch, root, inside)
    assert drive_cmd.not_uploaded([note], root, ledger) == [(note, drive_cmd.NOT_UPLOADED_YET)]


def test_upload_problem_names_icloud_s_upload_error(tmp_path, monkeypatch):
    class Full:
        def localizedDescription(self):
            return "Not enough iCloud storage"

    _flags(monkeypatch, tmp_path, {("a.pdf", "NSURLIsUbiquitousItemKey"): True,
                                   ("a.pdf", "NSURLUbiquitousItemUploadingErrorKey"): Full()})
    assert drive_cmd.upload_problem(tmp_path / "a.pdf") == "upload failed: Not enough iCloud storage"
