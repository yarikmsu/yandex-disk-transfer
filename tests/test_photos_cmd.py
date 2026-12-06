import csv
import dataclasses
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import make_yfile
from ydisk import cli, library
from ydisk.choices import write_choices
from ydisk.inventory import use_camera_folders, use_given_dates, write_files_csv
from ydisk.library import ImportResult, LibItem, Taken, import_files
from ydisk.matching import Match, write_decisions, write_matches
from ydisk.photos_cmd import run_photos
from ydisk.report import end_of_run
from ydisk.space import GB
from ydisk.state import Ledger
from ydisk.yandex import ChecksumError

T = datetime(2019, 5, 28, 11, 33, 21)
A = make_yfile(path="Фотокамера/a.jpg", md5="a", size=100)
B = make_yfile(path="Фотокамера/Скалы/b.jpg", md5="b", size=100)
UNSURE = make_yfile(path="Фотокамера/u.jpg", md5="u", size=100)


class FakeClient:
    def __init__(self, failing=()):
        self.failing, self.downloads, self.stopped = set(failing), [], False

    def download(self, f, dest):
        self.downloads.append(f.key)
        if f.key in self.failing:
            raise ChecksumError(f"{f.path}: checksum")
        dest.write_bytes(f.md5.encode())

    def stop_downloads(self):
        self.stopped = True


class FakeLib:
    """Photos with fingerprint = file content; import assigns UUID-<name>."""

    def __init__(self, fingerprints=(), backlog=0, confirm=True, import_status=None, unplayable=(), library=(),
                 undated=(), taken=None, referenced=()):
        self.fingerprints, self.backlog, self.confirm = set(fingerprints), backlog, confirm
        self.referenced = {f"UUID-{name}" for name in referenced}  # imports Photos only links to
        self.taken = taken or {}  # file name → Taken
        self.unplayable, self.library, self.library_loads = set(unplayable), list(library), 0
        self.undated = set(undated)
        self.import_status, self.import_calls = import_status or {}, []
        self.file_times, self.album_calls = {}, []
        self.opened = 0

    def open_photos(self):
        self.opened += 1

    def library_path(self):
        return Path("/Photos Library.photoslibrary")

    def load_library(self):
        self.library_loads += 1
        return [LibItem(f"L{n}", T, 1, fp, "photo") for n, fp in enumerate(self.fingerprints)] + self.library

    def upload_backlog(self):
        return self.backlog

    def fingerprint_file(self, path):
        return "fp-" + path.read_text()

    def playable(self, path):
        return path.name not in self.unplayable

    def has_capture_date(self, path):
        return path.name not in self.undated

    def read_taken(self, path):
        return self.taken.get(path.name, Taken(None, None, False))

    def import_files(self, paths, report, *, skip_dups=True):
        self.import_calls.append([p.name for p in paths])
        self.file_times.update({p.name: datetime.fromtimestamp(p.stat().st_mtime) for p in paths})
        return {p: self.import_status.get(p.name, ImportResult("imported", f"UUID-{p.name}")) for p in paths}

    def existing_uuids(self, uuids):
        return set(uuids) - self.referenced if self.confirm else set()

    def referenced_uuids(self, uuids):
        return set(uuids) & self.referenced

    def add_to_albums(self, uuids, album=None):
        self.album_calls.append((sorted(uuids), album))


@pytest.fixture
def out(tmp_path):
    o = tmp_path / "out"
    write_files_csv(o / "yandex/files.csv", [A, B, UNSURE])
    write_matches(o / "photos", [Match(A, "new", ""), Match(B, "new", ""), Match(UNSURE, "uncertain", "why")])
    (o / "summary.json").write_text(json.dumps({"photos_new_bytes": 200, "drive_bytes": 0, "icloud_free": 10**12, "counts": {}}))
    return o


def plenty(path):
    return 1000 * GB, 500 * GB


def go(out, apply=True, client=None, lib=None, limit=None, disk_free=plenty, convert=None):
    client, lib = client or FakeClient(), lib or FakeLib()
    ledger = Ledger(out / "state.csv")
    rc = run_photos(out, apply, client, lib, ledger, limit=limit, disk_free=disk_free, convert=convert)
    return rc, client, lib, Ledger(out / "state.csv")


def test_dry_run_changes_nothing(out, capsys):
    rc, client, lib, _ = go(out, apply=False)
    assert rc == 0 and client.downloads == [] and lib.import_calls == [] and not (out / "state.csv").exists()
    assert "Nothing was changed" in capsys.readouterr().out


def test_apply_refuses_without_icloud_free(out, capsys):
    (out / "summary.json").write_text(json.dumps({"photos_new_bytes": 200, "drive_bytes": 0, "icloud_free": None, "counts": {}}))
    rc, client, _, _ = go(out)
    assert rc == 1 and client.downloads == [] and "--icloud-free" in capsys.readouterr().err


def test_apply_refuses_when_icloud_too_small(out, capsys):
    (out / "summary.json").write_text(json.dumps({"photos_new_bytes": 200, "drive_bytes": 50, "icloud_free": 100, "counts": {}}))
    rc, client, _, _ = go(out)
    assert rc == 1 and client.downloads == [] and "short" in capsys.readouterr().err


def test_apply_imports_new_and_records_uuid(out):
    rc, client, lib, ledger = go(out)
    assert rc == 0 and sorted(client.downloads) == sorted([A.key, B.key])
    assert ledger.status(A.key) == "imported" and ledger.status(B.key) == "imported"
    assert sorted(lib.import_calls) == [["a.jpg"], ["b.jpg"]]
    assert not any((out / "photos/batch").rglob("*.jpg"))


def test_camera_subfolder_becomes_an_album(out):
    # Фотокамера/Скалы/b.jpg goes into album Скалы inside Photos folder Фотокамера
    _, _, lib, _ = go(out)
    assert lib.album_calls == [(["UUID-a.jpg"], None), (["UUID-b.jpg"], "Фотокамера/Скалы")]


def test_deeper_subfolders_join_their_event_album(out):
    pano = make_yfile(path="DSLR/2012 Закат/Stitch/IMG_4076.JPG", md5="p", size=100, capture=None)
    use_camera_folders(["DSLR"])
    write_files_csv(out / "yandex/files.csv", [pano])
    write_matches(out / "photos", [Match(pano, "new", "")])
    _, _, lib, _ = go(out)
    assert lib.album_calls == [(["UUID-IMG_4076.JPG"], "DSLR/2012 Закат")]


def test_a_chunk_goes_into_its_albums_in_one_call(out):
    # Photos leaks a thread per album change while the screen is off, so never one call per photo
    c = make_yfile(path="Фотокамера/Скалы/c.jpg", md5="c", size=100)
    write_files_csv(out / "yandex/files.csv", [B, c])
    write_matches(out / "photos", [Match(B, "new", ""), Match(c, "new", "")])
    _, _, lib, _ = go(out)
    assert lib.album_calls == [(["UUID-b.jpg", "UUID-c.jpg"], "Фотокамера/Скалы")]


def test_only_confirmed_imports_go_into_albums(out):
    lib = FakeLib(import_status={"a.jpg": ImportResult("duplicate", "OLD"), "b.jpg": ImportResult("error", "")})
    go(out, lib=lib)
    assert lib.album_calls == []


class AlbumsTimeOut(FakeLib):
    def add_to_albums(self, uuids, album=None):
        raise RuntimeError("Photos did not respond. Open Photos, allow your terminal to control it, then run again.")


def test_album_failure_stops_the_run_but_keeps_the_imports(out, capsys):
    rc, _, lib, ledger = go(out, lib=AlbumsTimeOut())
    assert rc == 1 and lib.import_calls == [["a.jpg"]] and ledger.done(A.key)
    assert "Photos did not respond" in capsys.readouterr().err


def test_photos_left_out_of_their_albums_are_filed_on_the_next_run(out):
    go(out, lib=AlbumsTimeOut())
    _, client, lib, ledger = go(out)
    assert lib.album_calls == [(["UUID-a.jpg"], None), (["UUID-b.jpg"], "Фотокамера/Скалы")]
    assert ledger.status(A.key) == "imported" and A.key not in client.downloads


class CtrlCOnceAIsWritten(Ledger):
    """Ctrl-C right after Photos' answer for a.jpg is written, before a.jpg is added to its albums."""

    def record(self, key, status, detail=""):
        super().record(key, status, detail)
        if detail == "UUID-a.jpg":
            raise KeyboardInterrupt


def test_ctrl_c_while_writing_import_results_still_files_the_photos_next_run(out):
    lib = FakeLib()
    rc = run_photos(out, True, FakeClient(), lib, CtrlCOnceAIsWritten(out / "state.csv"), disk_free=plenty)
    assert rc == 130 and lib.album_calls == []
    _, client, lib, ledger = go(out)
    assert (["UUID-a.jpg"], None) in lib.album_calls and A.key not in client.downloads
    assert ledger.status(A.key) == "imported"


class DeletedA(FakeLib):
    """a.jpg was deleted in Photos: it is gone from the library, and adding it to an album fails."""

    def existing_uuids(self, uuids):
        return set(uuids) - {"UUID-a.jpg"}

    def add_to_albums(self, uuids, album=None):
        if "UUID-a.jpg" in uuids:
            raise RuntimeError("Adding 1 photos to album From Yandex Disk failed (Invalid photo id). Photos did not respond.")
        super().add_to_albums(uuids, album)


def test_photo_deleted_in_photos_before_it_reached_its_albums_does_not_stop_later_runs(out):
    go(out, lib=AlbumsTimeOut())
    rc, _, _, ledger = go(out, lib=DeletedA())
    assert rc == 0 and ledger.status(B.key) == "imported"
    assert ledger.status(A.key) == "failed" and not ledger.done(A.key)
    _, client, _, ledger = go(out)  # it is still only on Yandex, so it is imported again
    assert A.key in client.downloads and ledger.status(A.key) == "imported"


def test_uncertain_items_are_never_downloaded(out):
    _, client, _, _ = go(out)
    assert UNSURE.key not in client.downloads


def test_rerun_after_crash_skips_imported_by_fingerprint(out):
    # A was imported but the ledger row was lost: the library already has its fingerprint
    rc, _, lib, ledger = go(out, lib=FakeLib(fingerprints={"fp-a"}))
    assert ledger.status(A.key) == "identical" and lib.import_calls == [["b.jpg"]]


def test_duplicate_reported_by_osxphotos_is_identical(out):
    lib = FakeLib(import_status={"a.jpg": ImportResult("duplicate", "OLD")})
    _, _, _, ledger = go(out, lib=lib)
    assert ledger.status(A.key) == "identical"


def test_import_not_confirmed_is_failed(out):
    _, _, _, ledger = go(out, lib=FakeLib(confirm=False))
    assert ledger.status(A.key) == "failed"


def test_import_not_found_does_not_blame_the_photos_setting(out, capsys):
    _, _, _, ledger = go(out, lib=FakeLib(confirm=False))
    assert ledger.detail(A.key) == "not found in Photos after import"
    assert "Copy items" not in capsys.readouterr().out


def test_import_photos_only_links_to_stops_the_run_and_is_explained_once(out, monkeypatch, capsys):
    # With "Copy items to the Photos library" off, Photos keeps a link to the download, deleted after the batch.
    # The setting holds for every file: each later import would leave one more item without its file
    import ydisk.photos_cmd as photos_cmd
    monkeypatch.setattr(photos_cmd, "IMPORT_CHUNK", 1)
    rc, _, lib, ledger = go(out, lib=FakeLib(referenced={"a.jpg", "b.jpg"}))
    assert rc == 1 and lib.import_calls == [["a.jpg"]]
    assert ledger.status(A.key) == "failed" and not ledger.done(A.key) and not ledger.done(B.key)
    assert ledger.detail(A.key) == "Photos only links to the download instead of storing a copy"
    assert lib.album_calls == []
    printed = capsys.readouterr()
    assert printed.out.count("Copy items to the Photos library") == 1 and "Photos did not store 1 files" in printed.out
    assert "Stopped" in printed.err


def test_import_photos_only_links_to_in_the_second_pass_stops_the_run_too(with_pano, capsys):
    undated = {"IMG_4072-IMG_4074.jpg"}  # the second pass imports it, after a.jpg
    rc, _, lib, _ = go(with_pano, lib=FakeLib(undated=undated, referenced=undated))
    assert rc == 1 and lib.import_calls == [["a.jpg"], ["IMG_4072-IMG_4074.jpg"]]
    assert "Stopped" in capsys.readouterr().err


class FindsTheLinkByNameAndSize(FakeLib):
    """Photos stores copies now, but osxphotos --skip-dups finds the link an earlier import left by name and size."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.referenced = {"LINK"}

    def import_files(self, paths, report, *, skip_dups=True):
        if skip_dups:
            return {p: ImportResult("duplicate", "LINK") for p in paths}
        return super().import_files(paths, report, skip_dups=skip_dups)


CLIP = make_yfile(path="Фотокамера/clip.mov", md5="c", size=100, kind="video")


def _files_only_clip(out):
    write_files_csv(out / "yandex/files.csv", [CLIP])
    write_matches(out / "photos", [Match(CLIP, "new", "")])


def test_video_photos_only_linked_to_is_imported_once_photos_stores_copies(out):
    _files_only_clip(out)
    go(out, lib=FakeLib(referenced={"clip.mov"}))
    _, _, lib, ledger = go(out, lib=FindsTheLinkByNameAndSize())
    assert ledger.status(CLIP.key) == "imported" and lib.album_calls == [(["UUID-clip.mov"], None)]


def test_video_found_as_a_duplicate_of_an_old_link_does_not_stop_the_run(out, monkeypatch):
    # Photos stores copies now: only an earlier run's link, found by name and size, isn't stored
    import ydisk.photos_cmd as photos_cmd
    monkeypatch.setattr(photos_cmd, "IMPORT_CHUNK", 1)
    write_files_csv(out / "yandex/files.csv", [CLIP, A])
    write_matches(out / "photos", [Match(CLIP, "new", ""), Match(A, "new", "")])
    rc, _, lib, ledger = go(out, lib=FindsTheLinkByNameAndSize())
    assert rc == 0 and ledger.status(A.key) == "imported"
    assert ledger.detail(CLIP.key) == "Photos only links to the download instead of storing a copy"


def test_video_found_as_a_duplicate_of_a_link_is_explained_when_the_run_stops_after_it(out, monkeypatch, capsys):
    import ydisk.photos_cmd as photos_cmd
    monkeypatch.setattr(photos_cmd, "IMPORT_CHUNK", 1)
    write_files_csv(out / "yandex/files.csv", [CLIP, A])
    write_matches(out / "photos", [Match(CLIP, "new", ""), Match(A, "new", "")])
    rc, _, _, _ = go(out, lib=StopsAfterAnOldLink("a.jpg"))
    assert rc == 130 and "Photos did not store 1 files" in capsys.readouterr().out


def test_video_found_as_a_duplicate_of_a_link_is_imported_on_the_next_run(out, capsys):
    # A failed download in between replaced the detail that said Photos only had a link
    _files_only_clip(out)
    go(out, lib=FakeLib(referenced={"clip.mov"}))
    go(out, client=FakeClient(failing={CLIP.key}))
    capsys.readouterr()
    _, _, _, ledger = go(out, lib=FindsTheLinkByNameAndSize())
    assert ledger.detail(CLIP.key) == "Photos only links to the download instead of storing a copy"
    assert "Photos did not store 1 files" in capsys.readouterr().out
    _, _, lib, ledger = go(out, lib=FindsTheLinkByNameAndSize())
    assert ledger.status(CLIP.key) == "imported" and lib.album_calls == [(["UUID-clip.mov"], None)]


def test_failed_download_is_recorded_and_retried(out):
    _, _, lib, ledger = go(out, client=FakeClient(failing={A.key}))
    assert ledger.status(A.key) == "failed" and lib.import_calls == [["b.jpg"]]
    _, client, _, ledger = go(out)
    assert client.downloads == [A.key] and ledger.status(A.key) == "imported"


def test_done_items_are_skipped_on_rerun(out):
    go(out)
    _, client, lib, _ = go(out)
    assert client.downloads == [] and lib.import_calls == []


def test_stops_on_upload_backlog(out, capsys):
    rc, client, _, _ = go(out, lib=FakeLib(backlog=1001))
    assert client.downloads == [] and "still uploading 1001 items" in capsys.readouterr().out


def test_stops_when_no_space(out, capsys):
    rc, client, _, _ = go(out, disk_free=lambda p: (100 * GB, 15 * GB))
    assert client.downloads == [] and "Not enough free disk space" in capsys.readouterr().out


def test_a_big_disk_keeps_the_same_reserve(out):
    _, client, _, _ = go(out, disk_free=lambda p: (500 * GB, 40 * GB))
    assert client.downloads != []


def test_stops_when_the_photos_library_disk_is_full_though_out_is_not(out, capsys):
    # With --out on another disk the downloads land there, but Photos keeps its copies on its own disk
    rc, client, _, _ = go(out, disk_free=lambda p: (2000 * GB, 1000 * GB) if p == out else (100 * GB, 15 * GB))
    assert client.downloads == [] and "Not enough free disk space" in capsys.readouterr().out


def test_downloads_left_by_a_killed_run_do_not_hold_the_room_for_the_next(out):
    # Closing the terminal mid-batch skips clearing it; up to a batch of downloads stays behind
    leftover = out / "photos/batch/0/MVI_0001.MOV"
    leftover.parent.mkdir(parents=True)
    leftover.write_bytes(b"x")

    def free(path):
        return (100 * GB, 15 * GB) if leftover.exists() else (100 * GB, 50 * GB)

    _, client, _, ledger = go(out, disk_free=free)
    assert set(client.downloads) == {A.key, B.key} and ledger.status(A.key) == "imported"


def test_limit_caps_items(out):
    _, client, _, _ = go(out, limit=1)
    assert len(client.downloads) == 1


def test_always_ends_with_final_message(out, capsys):
    go(out)
    assert capsys.readouterr().out.rstrip().endswith("Do not delete your Yandex Disk until you have reviewed them.")


def test_does_not_claim_done_while_new_items_remain(out, capsys):
    write_files_csv(out / "yandex/files.csv", [A, B])
    write_matches(out / "photos", [Match(A, "new", ""), Match(B, "new", "")])
    go(out, apply=False)
    printed = capsys.readouterr().out
    assert "Everything" not in printed and "2 items have not been brought over yet" in printed


def test_does_not_claim_done_when_stopped_early(out, capsys):
    write_matches(out / "photos", [Match(A, "new", ""), Match(B, "new", "")])
    go(out, lib=FakeLib(backlog=5000))
    assert "Everything" not in capsys.readouterr().out


class ExplodingClient(FakeClient):
    def download(self, f, dest):
        self.downloads.append(f.key)
        if f.key == A.key:
            raise OSError("No space left on device")
        dest.write_bytes(f.md5.encode())


def test_unexpected_download_error_is_failed_not_crash(out, capsys):
    rc, _, lib, ledger = go(out, client=ExplodingClient())
    assert rc == 0 and ledger.status(A.key) == "failed" and ledger.status(B.key) == "imported"
    assert "Do not delete your Yandex Disk" in capsys.readouterr().out


def test_refuses_when_matches_are_stale(out, capsys):
    write_files_csv(out / "yandex/files.csv", [B, UNSURE])  # list rerun; A gone, match not rerun
    rc, client, _, _ = go(out)
    assert rc == 1 and client.downloads == [] and "./ydisk match" in capsys.readouterr().err


def test_without_match_says_run_match(tmp_path, capsys):
    o = tmp_path / "out"
    write_files_csv(o / "yandex/files.csv", [A])
    rc = run_photos(o, False, FakeClient(), FakeLib(), Ledger(o / "state.csv"))
    assert rc == 1 and "./ydisk match" in capsys.readouterr().err


def test_apply_opens_photos_before_importing(out):
    _, _, lib, _ = go(out)
    assert lib.opened == 3  # before downloading, and again before each import (a.jpg and Скалы/b.jpg)


def test_dry_run_does_not_open_photos(out):
    _, _, lib, _ = go(out, apply=False)
    assert lib.opened == 0


class SilentPhotos(FakeLib):
    def open_photos(self):
        raise RuntimeError("Photos did not respond. Open Photos, allow your terminal to control it, then run again.")


def test_photos_not_responding_is_explained(out, capsys):
    rc, client, _, _ = go(out, lib=SilentPhotos())
    printed = capsys.readouterr()
    assert rc == 1 and client.downloads == [] and "Photos did not respond" in printed.err
    assert "Do not delete your Yandex Disk" in printed.out


class InterruptingClient(FakeClient):
    def download(self, f, dest):
        self.downloads.append(f.key)
        if f.key == A.key:
            raise KeyboardInterrupt
        dest.write_bytes(f.md5.encode())


def test_ctrl_c_cancels_queued_downloads(out, monkeypatch, capsys):
    import ydisk.photos_cmd as photos_cmd
    monkeypatch.setattr(photos_cmd, "DOWNLOAD_WORKERS", 1)
    rc, client, lib, _ = go(out, client=InterruptingClient())
    assert rc == 130 and client.downloads == [A.key] and lib.import_calls == []
    assert client.stopped  # the downloads already running give up too
    assert "Stopped" in capsys.readouterr().out


def test_imports_in_small_chunks(out, monkeypatch):
    import ydisk.photos_cmd as photos_cmd
    monkeypatch.setattr(photos_cmd, "IMPORT_CHUNK", 1)
    _, _, lib, ledger = go(out)
    assert lib.import_calls == [["a.jpg"], ["b.jpg"]]
    assert ledger.status(A.key) == "imported" and ledger.status(B.key) == "imported"


class FailingFirstChunk(FakeLib):
    def import_files(self, paths, report, *, skip_dups=True):
        self.import_calls.append([p.name for p in paths])
        self.file_times.update({p.name: datetime.fromtimestamp(p.stat().st_mtime) for p in paths})
        if len(self.import_calls) == 1:
            raise RuntimeError("osxphotos import failed: AppleEvent timed out")
        return {p: ImportResult("imported", f"UUID-{p.name}") for p in paths}


def test_a_failed_chunk_does_not_fail_the_rest(out, monkeypatch):
    import ydisk.photos_cmd as photos_cmd
    monkeypatch.setattr(photos_cmd, "IMPORT_CHUNK", 1)
    _, _, _, ledger = go(out, lib=FailingFirstChunk())
    assert ledger.status(A.key) == "failed" and ledger.status(B.key) == "imported"


def test_files_reach_photos_dated_by_capture_time(out):
    # Files with no date inside them are dated by Photos from the file itself, not the download time
    _, _, lib, _ = go(out)
    assert lib.file_times["a.jpg"] == A.shown_time


class PhotosHangsAfterFirstImport(FakeLib):
    def open_photos(self):
        if self.import_calls:
            raise RuntimeError("Photos did not respond. Open Photos, allow your terminal to control it, then run again.")


def test_run_stops_when_photos_stops_answering_between_chunks(out, monkeypatch, capsys):
    # A hung Photos refuses every later chunk; failing them one by one wasted hours
    import ydisk.photos_cmd as photos_cmd
    monkeypatch.setattr(photos_cmd, "IMPORT_CHUNK", 1)
    rc, _, lib, ledger = go(out, lib=PhotosHangsAfterFirstImport())
    assert rc == 1 and lib.import_calls == [["a.jpg"]] and "Photos did not respond" in capsys.readouterr().err
    assert ledger.status(A.key) == "imported" and ledger.status(B.key) is None


XVID = make_yfile(path="Compact/2014.06.21 Аквапарк/mvi_4181_.avi", md5="x", size=100, kind="video", capture=None)


@pytest.fixture
def with_video(out):
    use_camera_folders(["Compact"])
    write_files_csv(out / "yandex/files.csv", [A, XVID])
    write_matches(out / "photos", [Match(A, "new", ""), Match(XVID, "new", "")])
    return out


def test_video_macos_cannot_play_is_not_sent_to_photos(with_video):
    # Photos refuses it anyway; as "failed" it would be downloaded again on every run
    _, _, lib, ledger = go(with_video, lib=FakeLib(unplayable={"mvi_4181_.avi"}))
    assert ledger.status(XVID.key) == "unplayable" and lib.import_calls == [["a.jpg"]]


def test_unplayable_video_is_not_downloaded_again(with_video):
    refused = {"mvi_4181_.avi": ImportResult("error", "")}  # what Photos answers for it
    go(with_video, lib=FakeLib(unplayable={"mvi_4181_.avi"}, import_status=refused))
    _, client, _, _ = go(with_video)
    assert client.downloads == []


def test_avi_reaches_photos_dated_by_its_idit_chunk(out):
    # Old cameras write the capture time into the AVI itself, where Photos doesn't look
    avi = make_yfile(path="Фотокамера/MVI_3331.AVI", size=100, kind="video", capture=None,
                     md5="AVI LISTIDIT\x1a\x00\x00\x00SAT SEP 18 16:27:05 2010\n\x00")
    write_files_csv(out / "yandex/files.csv", [avi])
    write_matches(out / "photos", [Match(avi, "new", "")])
    _, _, lib, _ = go(out)
    assert lib.file_times["MVI_3331.AVI"] == datetime(2010, 9, 18, 16, 27, 5)


class FakeConverter:
    def __init__(self, error=None):
        self.calls, self.error = [], error

    def __call__(self, src, dest, taken):
        self.calls.append((src.name, dest.name, taken))
        if self.error:
            raise RuntimeError(self.error)
        dest.write_bytes(src.read_bytes() + b"-mp4")


def test_converted_video_goes_into_its_event_album(with_video):
    _, _, lib, ledger = go(with_video, lib=FakeLib(unplayable={"mvi_4181_.avi"}), convert=FakeConverter())
    assert ledger.status(XVID.key) == "imported"
    assert (["UUID-mvi_4181_.mp4"], "Compact/2014.06.21 Аквапарк") in lib.album_calls


def test_converting_leaves_room_on_the_disk_for_the_mp4(with_video, capsys):
    # 250 bytes over the reserve: two copies of the 100-byte video fit, three don't
    rc, client, _, _ = go(with_video, lib=FakeLib(unplayable={"mvi_4181_.avi"}), convert=FakeConverter(),
                          disk_free=lambda p: (100 * GB, 15 * GB + 250))
    assert XVID.key not in client.downloads and "Not enough free disk space" in capsys.readouterr().out


def test_videos_are_converted_after_the_photos_are_in(with_video):
    # A converted video is dated by the photos next to it, so they must be in the library first
    lib = FakeLib(unplayable={"mvi_4181_.avi"})
    go(with_video, lib=lib, convert=FakeConverter())
    assert lib.import_calls == [["a.jpg"], ["mvi_4181_.mp4"]] and lib.library_loads == 2


def test_converted_video_is_dated_by_the_nearest_photo(with_video):
    near = make_yfile(path="Compact/2014.06.21 Аквапарк/IMG_4182.JPG", md5="n", size=100, capture=None)
    write_files_csv(with_video / "yandex/files.csv", [A, XVID, near])
    taken = datetime(2014, 6, 21, 9, 12)
    lib = FakeLib(unplayable={"mvi_4181_.avi"}, library=[LibItem("N", taken, 100, None, "photo", "IMG_4182.JPG")])
    converter = FakeConverter()
    go(with_video, lib=lib, convert=converter)
    assert converter.calls == [("mvi_4181_.avi", "mvi_4181_.mp4", taken)]


def test_converted_video_keeps_its_own_date(out):
    # Its IDIT chunk knows when it was taken, even with no dated photo or folder name around it
    avi = make_yfile(path="Фотокамера/MVI_3331.AVI", size=100, kind="video", capture=None,
                     md5="AVI LISTIDIT\x1a\x00\x00\x00SAT SEP 18 16:27:05 2010\n\x00")
    write_files_csv(out / "yandex/files.csv", [avi])
    write_matches(out / "photos", [Match(avi, "new", "")])
    converter = FakeConverter()
    go(out, lib=FakeLib(unplayable={"MVI_3331.AVI"}), convert=converter)
    taken = datetime(2010, 9, 18, 16, 27, 5).astimezone(timezone.utc).replace(tzinfo=None)
    assert converter.calls == [("MVI_3331.AVI", "MVI_3331.mp4", taken)]


def test_converting_an_mp4_does_not_overwrite_the_download(out):
    # clip.MP4 and clip.mp4 are one file on the Mac's case-insensitive disk
    clip = make_yfile(path="Фотокамера/2019-05-28 14-33-21.MP4", md5="c", size=100, kind="video", capture=None)
    write_files_csv(out / "yandex/files.csv", [clip])
    write_matches(out / "photos", [Match(clip, "new", "")])
    paths = []

    def convert(src, dest, taken):
        paths.append((str(src).lower(), str(dest).lower()))
        dest.write_bytes(b"mp4")

    _, _, lib, _ = go(out, lib=FakeLib(unplayable={"2019-05-28 14-33-21.MP4"}), convert=convert)
    assert len(paths) == 1 and paths[0][0] != paths[0][1]
    assert lib.import_calls == [["2019-05-28 14-33-21.mp4"]]


def test_failed_conversion_leaves_the_video_unplayable(with_video):
    converter = FakeConverter(error="ffmpeg: Invalid data found when processing input")
    _, _, lib, ledger = go(with_video, lib=FakeLib(unplayable={"mvi_4181_.avi"}), convert=converter)
    assert ledger.status(XVID.key) == "unplayable" and lib.import_calls == [["a.jpg"]]


def test_a_video_ffmpeg_could_not_convert_is_not_downloaded_again(with_video):
    # It would only fail again, after hours of downloading a large AVI
    converter = FakeConverter(error="ffmpeg: Invalid data found when processing input")
    go(with_video, lib=FakeLib(unplayable={"mvi_4181_.avi"}), convert=converter)
    _, client, _, ledger = go(with_video, lib=FakeLib(unplayable={"mvi_4181_.avi"}), convert=converter)
    assert client.downloads == [] and ledger.status(XVID.key) == "unplayable"
    assert "Invalid data found" in ledger.detail(XVID.key)


def test_a_conversion_the_mac_stopped_is_tried_again(with_video):
    def disk_full(src, dest, taken):
        raise OSError(28, "No space left on device")

    go(with_video, lib=FakeLib(unplayable={"mvi_4181_.avi"}), convert=disk_full)
    _, client, _, ledger = go(with_video, lib=FakeLib(unplayable={"mvi_4181_.avi"}), convert=FakeConverter())
    assert client.downloads == [XVID.key] and ledger.status(XVID.key) == "imported"


def test_unplayable_videos_from_earlier_runs_are_converted(with_video):
    go(with_video, lib=FakeLib(unplayable={"mvi_4181_.avi"}))
    _, client, _, ledger = go(with_video, lib=FakeLib(unplayable={"mvi_4181_.avi"}), convert=FakeConverter())
    assert client.downloads == [XVID.key] and ledger.status(XVID.key) == "imported"


def test_dry_run_counts_videos_to_convert(with_video, capsys):
    go(with_video, lib=FakeLib(unplayable={"mvi_4181_.avi"}))
    go(with_video, apply=False, convert=FakeConverter())
    assert "1 items to import" in capsys.readouterr().out.split("Nothing was changed")[-2]


EVENT = "DSLR/2015.09.10-11 Зайцы"
PANO = make_yfile(path=f"{EVENT}/IMG_4072-IMG_4074.jpg", md5="p", size=100, capture=None)
SOURCE = make_yfile(path=f"{EVENT}/Originals/IMG_4074.JPG", md5="s", size=200, capture=None)


@pytest.fixture
def with_pano(out):
    use_camera_folders(["DSLR"])
    write_files_csv(out / "yandex/files.csv", [A, PANO, SOURCE])
    write_matches(out / "photos", [Match(A, "new", ""), Match(PANO, "new", "")])
    return out


def test_photo_without_a_date_is_dated_by_the_nearest_photo(with_pano):
    taken = datetime(2015, 9, 10, 19, 41, 37)  # naive UTC, as Photos reports it
    lib = FakeLib(undated={"IMG_4072-IMG_4074.jpg"}, library=[LibItem("S", taken, 200, None, "photo", "IMG_4074.JPG")])
    _, _, lib, ledger = go(with_pano, lib=lib)
    assert ledger.status(PANO.key) == "imported"
    assert lib.file_times["IMG_4072-IMG_4074.jpg"] == taken.replace(tzinfo=timezone.utc).astimezone().replace(tzinfo=None)


def test_photo_without_a_date_waits_until_the_photos_next_to_it_are_in(with_pano):
    lib = FakeLib(undated={"IMG_4072-IMG_4074.jpg"})
    go(with_pano, lib=lib)
    assert lib.import_calls == [["a.jpg"], ["IMG_4072-IMG_4074.jpg"]] and lib.library_loads == 2


@pytest.mark.parametrize("convert_video", [False, True])
@pytest.mark.parametrize("failed_download", [False, True])
def test_edited_files_waiting_for_second_pass_download_once(out, convert_video, failed_download):
    from ydisk.cli import _mark_edited_since_match

    f = XVID if convert_video else PANO
    use_camera_folders([f.local_path.split("/")[0]])
    write_matches(out / "photos", [Match(f, "new", "")])
    ledger = Ledger(out / "state.csv")
    ledger.record(f.key, "unplayable" if convert_video else "undated")
    edited = dataclasses.replace(f, md5="edited")
    write_files_csv(out / "yandex/files.csv", [edited])
    _mark_edited_since_match(out, [edited], ledger)
    write_matches(out / "photos", [Match(edited, "new", "")])

    name = f.local_path.rsplit("/", 1)[-1]
    lib = FakeLib(unplayable={name}) if convert_video else FakeLib(undated={name})
    converter = FakeConverter() if convert_video else None
    if failed_download:
        _, client, _, ledger = go(out, client=FakeClient(failing={f.key}), lib=lib, convert=converter)
        assert client.downloads == [f.key] and ledger.status(f.key) == "failed"
    _, client, _, ledger = go(out, lib=lib, convert=converter)
    assert client.downloads == [f.key]
    assert ledger.status(f.key) == "imported"


@pytest.mark.parametrize("dated_inside", [False, True])
def test_edited_dateless_photo_downloads_once(out, dated_inside):
    # The first pass can't date its new version either, so the second pass would download it again
    write_matches(out / "photos", [Match(STRAY, "new", "")])
    ledger = Ledger(out / "state.csv")
    ledger.record(STRAY.key, "dateless", "no date anywhere")
    edited = dataclasses.replace(STRAY, md5="edited")
    write_files_csv(out / "yandex/files.csv", [edited])
    cli._mark_edited_since_match(out, [edited], ledger)
    write_matches(out / "photos", [Match(edited, "new", "")])

    _, client, _, ledger = go(out, lib=FakeLib() if dated_inside else FakeLib(undated={"scan.jpg"}))
    assert client.downloads == [STRAY.key]
    assert ledger.status(STRAY.key) == ("imported" if dated_inside else "dateless")


def test_photo_with_a_dated_name_is_not_held_back(out):
    # Its date comes from the Yandex name (screenshots carry none inside)
    lib = FakeLib(undated={"a.jpg", "b.jpg"})
    go(out, lib=lib)
    assert lib.import_calls == [["a.jpg"], ["b.jpg"]] and lib.library_loads == 1


STRAY = make_yfile(path="Фотокамера/scan.jpg", md5="z", size=100, capture=None)


@pytest.fixture
def with_stray(out):
    write_files_csv(out / "yandex/files.csv", [STRAY])
    write_matches(out / "photos", [Match(STRAY, "new", "")])
    return out


def test_photo_without_any_date_clue_stays_on_yandex(with_stray, capsys):
    # Photos would date it by the download
    _, _, lib, ledger = go(with_stray, lib=FakeLib(undated={"scan.jpg"}))
    assert ledger.status(STRAY.key) == "dateless" and lib.import_calls == []
    printed = capsys.readouterr().out
    assert "(dateless: 1)" in printed and "not been brought over" not in printed


def test_dry_run_leaves_out_a_file_nothing_dates_yet(with_stray, capsys):
    # --apply doesn't download it again, so counting it promised an import on every run
    Ledger(with_stray / "state.csv").record(STRAY.key, "dateless", "no date anywhere")
    go(with_stray, apply=False)
    assert "0 items to import" in capsys.readouterr().out


def test_dry_run_counts_a_file_a_photo_brought_in_by_the_same_run_dates(with_pano, capsys):
    write_matches(with_pano / "photos", [Match(A, "new", ""), Match(PANO, "new", ""), Match(SOURCE, "new", "")])
    Ledger(with_pano / "state.csv").record(PANO.key, "dateless", "no date anywhere")
    go(with_pano, apply=False)
    assert "3 items to import" in capsys.readouterr().out


def test_video_without_any_date_clue_is_not_converted(out):
    clip = make_yfile(path="Фотокамера/clip.avi", md5="c", size=100, kind="video", capture=None)
    write_files_csv(out / "yandex/files.csv", [clip])
    write_matches(out / "photos", [Match(clip, "new", "")])
    converter = FakeConverter()
    _, _, _, ledger = go(out, lib=FakeLib(unplayable={"clip.avi"}), convert=converter)
    assert ledger.status(clip.key) == "dateless" and converter.calls == []


def test_file_marked_import_is_downloaded_and_imported(out):
    write_decisions(out, {UNSURE.key: "import"})
    _, client, _, ledger = go(out)
    assert UNSURE.key in client.downloads
    assert ledger.status(UNSURE.key) == "imported"


def test_import_still_skips_an_exact_copy_by_fingerprint(out):
    write_decisions(out, {UNSURE.key: "import"})
    _, _, _, ledger = go(out, lib=FakeLib(fingerprints={"fp-u"}))
    assert ledger.status(UNSURE.key) == "identical"


@pytest.mark.parametrize("suffix, reviewed, edited, expected", [
    ("jpg", True, True, "imported"),
    ("dng", False, False, "imported"),
    ("mov", True, False, "imported"),
    ("mov", False, True, "imported"),
    ("mov", False, False, "identical"),
])
def test_import_of_a_different_file_with_the_same_name_and_size(out, suffix, reviewed, edited, expected):
    new = make_yfile(path=f"Фотокамера/frame.{suffix}", md5="new", size=100,
                     kind="video" if suffix == "mov" else "photo")
    write_files_csv(out / "yandex/files.csv", [new])
    write_matches(out / "photos", [Match(new, "uncertain" if reviewed else "new", "same size", "OLD")])
    if reviewed:
        write_decisions(out, {new.key: "import"})
    if edited:
        Ledger(out / "state.csv").record(new.key, "changed")

    class SameNameAndSize(FakeLib):
        def import_files(self, paths, report, **options):
            def run(args, **kwargs):
                skipped = "--skip-dups" in args
                report.write_text(json.dumps([{
                    "filepath": str(paths[0]), "skipped": skipped, "duplicate_of": "OLD",
                    "imported": not skipped, "uuid": "NEW" if not skipped else "",
                }]))
                return SimpleNamespace(returncode=0)

            return import_files(paths, report, run=run, **options)

    _, _, lib, ledger = go(out, lib=SameNameAndSize(fingerprints={"fp-old"}))
    assert ledger.status(new.key) == expected
    assert lib.album_calls == ([(["NEW"], None)] if expected == "imported" else [])


def test_retries_an_edited_photo_that_an_older_run_skipped_by_name_and_size(out):
    write_decisions(out, {UNSURE.key: "import"})
    old = Ledger(out / "state.csv")
    old.record(UNSURE.key, "changed")
    old.record(UNSURE.key, "identical", "osxphotos duplicate of OLD")

    _, client, _, ledger = go(out, lib=FakeLib(fingerprints={"fp-older"}))
    assert UNSURE.key in client.downloads
    assert ledger.status(UNSURE.key) == "imported"


def test_file_marked_duplicate_is_not_downloaded_and_no_longer_reported(out, capsys):
    write_decisions(out, {UNSURE.key: "duplicate"})
    _, client, _, _ = go(out)
    assert UNSURE.key not in client.downloads
    assert "uncertain" not in capsys.readouterr().out


def _room_for_only_what_match_found(out, **saved):
    summary = {"photos_new_bytes": 200, "drive_bytes": 0, "icloud_free": 250, "counts": {}, **saved}
    (out / "summary.json").write_text(json.dumps(summary))


def test_apply_counts_files_marked_import_in_the_space_check(out, capsys):
    _room_for_only_what_match_found(out)
    write_decisions(out, {UNSURE.key: "import"})
    rc, client, _, _ = go(out)
    assert rc == 1 and client.downloads == [] and "short" in capsys.readouterr().err


def test_space_check_skips_files_marked_import_that_were_in_icloud_when_match_ran(out):
    _room_for_only_what_match_found(out, uncertain_in_photos=[UNSURE.key])
    write_decisions(out, {UNSURE.key: "import"})
    Ledger(out / "state.csv").record(UNSURE.key, "imported", "U")
    assert go(out)[0] == 0


def test_space_check_counts_files_marked_import_that_reached_icloud_after_match(out, capsys):
    # The free space given to match doesn't reflect the room they took since
    _room_for_only_what_match_found(out, uncertain_in_photos=[])
    write_decisions(out, {UNSURE.key: "import"})
    Ledger(out / "state.csv").record(UNSURE.key, "imported", "U")
    rc, client, _, _ = go(out)
    assert rc == 1 and client.downloads == [] and "short" in capsys.readouterr().err


def test_space_check_goes_by_the_ledger_with_a_summary_from_before_match_saved_that(out):
    _room_for_only_what_match_found(out)
    write_decisions(out, {UNSURE.key: "import"})
    Ledger(out / "state.csv").record(UNSURE.key, "imported", "U")
    assert go(out)[0] == 0


class SharedTwin(FakeLib):
    def existing_uuids(self, uuids):
        return set(uuids) - {"SHARED"}


def test_duplicate_of_an_item_not_stored_in_the_library_stays_on_yandex(out):
    # osxphotos also counts someone else's shared photo, which is not the owner's copy
    lib = SharedTwin(import_status={"a.jpg": ImportResult("duplicate", "SHARED")})
    _, _, _, ledger = go(out, lib=lib)
    assert ledger.status(A.key) == "failed" and not ledger.done(A.key)


def test_second_pass_skips_a_video_marked_duplicate_since(with_video):
    write_matches(with_video / "photos", [Match(A, "new", ""), Match(XVID, "uncertain", "why", "L")])
    write_decisions(with_video, {XVID.key: "import"})
    go(with_video, lib=FakeLib(unplayable={"mvi_4181_.avi"}))
    assert Ledger(with_video / "state.csv").status(XVID.key) == "unplayable"
    write_decisions(with_video, {XVID.key: "duplicate"})
    converter = FakeConverter()
    _, client, _, _ = go(with_video, convert=converter)
    assert client.downloads == [] and converter.calls == []


def test_limit_leaves_no_room_for_the_second_pass_when_the_first_uses_it(with_pano):
    Ledger(with_pano / "state.csv").record(PANO.key, "undated")
    _, client, _, _ = go(with_pano, limit=1, lib=FakeLib(undated={"IMG_4072-IMG_4074.jpg"}))
    assert client.downloads == [A.key]


def test_limit_counts_both_passes_together(with_pano):
    other = make_yfile(path=f"{EVENT}/IMG_3312.jpg", md5="o", size=100, capture=None)
    write_files_csv(with_pano / "yandex/files.csv", [A, PANO, other])
    write_matches(with_pano / "photos", [Match(A, "new", ""), Match(PANO, "new", ""), Match(other, "new", "")])
    ledger = Ledger(with_pano / "state.csv")
    ledger.record(PANO.key, "undated")
    ledger.record(other.key, "undated")
    _, client, _, _ = go(with_pano, limit=2, lib=FakeLib(undated={"IMG_4072-IMG_4074.jpg", "IMG_3312.jpg"}))
    assert len(client.downloads) == 2


def test_limit_of_zero_handles_nothing(out):
    _, client, lib, _ = go(out, limit=0)
    assert client.downloads == [] and lib.import_calls == []


def test_photo_without_a_date_waits_while_the_photo_next_to_it_failed(with_pano):
    # Dated now, it would get a worse date than the failed photo gives, and the date is permanent
    write_matches(with_pano / "photos", [Match(A, "new", ""), Match(PANO, "new", ""), Match(SOURCE, "new", "")])
    client = FakeClient(failing={SOURCE.key})
    _, _, lib, ledger = go(with_pano, client=client, lib=FakeLib(undated={"IMG_4072-IMG_4074.jpg"}))
    assert ledger.status(PANO.key) == "undated" and client.downloads.count(PANO.key) == 1
    assert ["IMG_4072-IMG_4074.jpg"] not in lib.import_calls


def test_photo_without_a_date_waits_for_a_failed_photo_next_to_it_one_run_only(with_pano, capsys):
    # Some photos fail on every run: waiting for one forever would leave this one only on Yandex
    write_matches(with_pano / "photos", [Match(A, "new", ""), Match(PANO, "new", ""), Match(SOURCE, "new", "")])
    undated = {"IMG_4072-IMG_4074.jpg"}
    go(with_pano, client=FakeClient(failing={SOURCE.key}), lib=FakeLib(undated=undated))
    capsys.readouterr()
    _, _, lib, ledger = go(with_pano, client=FakeClient(failing={SOURCE.key}), lib=FakeLib(undated=undated))
    assert ledger.status(PANO.key) == "imported"
    assert lib.file_times["IMG_4072-IMG_4074.jpg"] == datetime(2015, 9, 10, 12)  # by its folder's name
    assert "not been brought over" not in capsys.readouterr().out


class StopsInsideImport(FakeLib):
    def __init__(self, error, **kw):
        super().__init__(**kw)
        self.error = error

    def import_files(self, paths, report, *, skip_dups=True):
        raise self.error


class StopsAfterImport(FakeLib):
    def existing_uuids(self, uuids):
        raise RuntimeError("Photos did not respond.")


def _files_only_a(out):
    write_files_csv(out / "yandex/files.csv", [A])
    write_matches(out / "photos", [Match(A, "new", "")])


@pytest.mark.parametrize("first_run", [
    pytest.param(lambda: StopsInsideImport(KeyboardInterrupt()), id="ctrl-c during the import"),
    pytest.param(lambda: StopsInsideImport(RuntimeError("osxphotos import failed: timed out")), id="import reports failure"),
    pytest.param(StopsAfterImport, id="stopped before it was recorded"),
    pytest.param(lambda: FakeLib(confirm=False), id="not found after import"),
])
def test_photo_a_stopped_import_left_in_photos_still_reaches_its_albums(out, first_run):
    _files_only_a(out)
    go(out, lib=first_run())
    _, _, lib, ledger = go(out, lib=FakeLib(fingerprints={"fp-a"}))
    assert ledger.status(A.key) == "imported" and lib.album_calls == [(["L0"], None)] and lib.import_calls == []


@pytest.mark.parametrize("first_run", [
    pytest.param(lambda: StopsInsideImport(KeyboardInterrupt()), id="ctrl-c during the import"),
    pytest.param(lambda: StopsInsideImport(RuntimeError("osxphotos import failed: timed out")), id="import reports failure"),
])
def test_photo_a_stopped_import_left_in_photos_reaches_its_albums_after_a_new_match(out, first_run):
    # match now finds it in the library, so it is no longer new, and no import would file it
    _files_only_a(out)
    go(out, lib=first_run())
    write_matches(out / "photos", [Match(A, "identical", "same size, time shifted +3 h", "L0")])
    _, client, lib, ledger = go(out, lib=FakeLib(fingerprints={"fp-a"}))
    assert ledger.status(A.key) == "imported" and lib.album_calls == [(["L0"], None)]
    assert client.downloads == [] and lib.import_calls == []


@pytest.mark.parametrize("error", [KeyboardInterrupt(), RuntimeError("timed out")])
def test_stopped_import_files_older_version_after_match_sees_an_edit(out, monkeypatch, error):
    write_files_csv(out / "yandex/files.csv", [B])
    write_matches(out / "photos", [Match(B, "new", "")])
    go(out, lib=StopsInsideImport(error))
    if isinstance(error, RuntimeError):
        # The next download fails too, leaving the import trace in its failure detail.
        go(out, client=FakeClient(failing={B.key}))

    edited = dataclasses.replace(B, md5="new-b")
    write_files_csv(out / "yandex/files.csv", [edited])
    previous = LibItem("OLD", B.capture, B.size, "fp-b", "photo", "b.jpg")
    monkeypatch.setattr(library, "load_library", lambda: [previous])
    assert cli.main(["--out", str(out), "match", "--icloud-free", "1T"]) == 0

    _, client, lib, ledger = go(out, lib=FakeLib(library=[previous]))
    assert lib.album_calls == [(["OLD"], B.album)]
    assert client.downloads == [] and ledger.status(B.key) == "changed" and ledger.edited(B.key)
    _, _, lib, _ = go(out, lib=FakeLib(library=[previous]))
    assert lib.album_calls == []


def test_stopped_import_of_an_edited_file_files_that_version_after_another_edit(out, monkeypatch):
    write_files_csv(out / "yandex/files.csv", [B])
    write_matches(out / "photos", [Match(B, "new", "")])
    go(out, lib=StopsInsideImport(KeyboardInterrupt()))  # never reached Photos
    monkeypatch.setattr(library, "load_library", lambda: [])
    write_files_csv(out / "yandex/files.csv", [dataclasses.replace(B, md5="v1")])
    assert cli.main(["--out", str(out), "match", "--icloud-free", "1T"]) == 0
    go(out, lib=StopsInsideImport(KeyboardInterrupt()))  # the edited version is still edited while it imports

    write_files_csv(out / "yandex/files.csv", [dataclasses.replace(B, md5="v2")])
    first_edit = LibItem("V1", B.capture, B.size, "fp-v1", "photo", "b.jpg")
    monkeypatch.setattr(library, "load_library", lambda: [first_edit])
    assert cli.main(["--out", str(out), "match", "--icloud-free", "1T"]) == 0
    _, _, lib, _ = go(out, lib=FakeLib(library=[first_edit]))
    assert lib.album_calls == [(["V1"], B.album)]


def test_older_version_photos_never_got_leaves_photos_closed_once_nothing_is_left(out, monkeypatch):
    # The stopped import never reached Photos, so no run can file that version; with nothing to import,
    # opening Photos for it on every run would only fail a run when Photos doesn't answer
    write_files_csv(out / "yandex/files.csv", [B])
    write_matches(out / "photos", [Match(B, "new", "")])
    go(out, lib=StopsInsideImport(KeyboardInterrupt()))
    write_files_csv(out / "yandex/files.csv", [dataclasses.replace(B, md5="new-b")])
    monkeypatch.setattr(library, "load_library", lambda: [])
    assert cli.main(["--out", str(out), "match", "--icloud-free", "1T"]) == 0
    assert go(out)[3].status(B.key) == "imported"

    _, _, lib, _ = go(out)
    assert lib.opened == 0 and lib.album_calls == []


def test_photo_match_finds_in_photos_with_no_import_before_stays_out_of_albums(out):
    _files_only_a(out)
    go(out, client=FakeClient(failing={A.key}))  # only the download failed
    write_matches(out / "photos", [Match(A, "identical", "same size, time shifted +3 h", "L0")])
    _, _, lib, _ = go(out, lib=FakeLib(fingerprints={"fp-a"}))
    assert lib.album_calls == []


def test_duplicate_reported_after_a_stopped_import_reaches_its_albums(out):
    _files_only_a(out)
    go(out, lib=StopsAfterImport())
    _, _, lib, ledger = go(out, lib=FakeLib(import_status={"a.jpg": ImportResult("duplicate", "OLD")}))
    assert ledger.status(A.key) == "imported" and lib.album_calls == [(["OLD"], None)]


class StopsImporting(FakeLib):
    """Ctrl-C while Photos imports the file named `name`."""

    def __init__(self, name, **kw):
        super().__init__(**kw)
        self.name = name

    def import_files(self, paths, report, *, skip_dups=True):
        if any(p.name == self.name for p in paths):
            raise KeyboardInterrupt
        return super().import_files(paths, report, skip_dups=skip_dups)


class StopsAfterAnOldLink(StopsImporting, FindsTheLinkByNameAndSize):
    """Ctrl-C while Photos imports `name`, after osxphotos took a video for a duplicate of an earlier run's link."""


def test_photo_without_a_date_a_stopped_import_left_in_photos_reaches_its_albums(with_pano):
    # The next run's first pass sets it aside again, which must not hide that it may be in Photos
    undated = {"IMG_4072-IMG_4074.jpg"}
    go(with_pano, lib=StopsImporting("IMG_4072-IMG_4074.jpg", undated=undated))
    _, _, lib, ledger = go(with_pano, lib=FakeLib(undated=undated, fingerprints={"fp-p"}))
    assert ledger.status(PANO.key) == "imported" and lib.import_calls == []
    assert lib.album_calls == [(["L0"], EVENT)]


def test_converted_video_a_stopped_import_left_in_photos_reaches_its_albums(with_video):
    unplayable = {"mvi_4181_.avi"}
    go(with_video, lib=StopsImporting("mvi_4181_.mp4", unplayable=unplayable), convert=FakeConverter())
    lib = FakeLib(unplayable=unplayable, fingerprints={"fp-x-mp4"})
    _, _, lib, ledger = go(with_video, lib=lib, convert=FakeConverter())
    assert ledger.status(XVID.key) == "imported" and lib.import_calls == []
    assert lib.album_calls == [(["L0"], "Compact/2014.06.21 Аквапарк")]


def test_a_video_ffmpeg_refused_after_a_stopped_import_is_not_downloaded_again(with_video):
    # Its detail then starts with the note that it may be in Photos, before ffmpeg's error
    unplayable = {"mvi_4181_.avi"}
    go(with_video, lib=StopsImporting("mvi_4181_.mp4", unplayable=unplayable), convert=FakeConverter())
    refuses = FakeConverter(error="ffmpeg: Invalid data found when processing input")
    go(with_video, lib=FakeLib(unplayable=unplayable), convert=refuses)
    _, client, _, ledger = go(with_video, lib=FakeLib(unplayable=unplayable), convert=refuses)
    assert client.downloads == [] and "Invalid data found" in ledger.detail(XVID.key)


def test_failed_download_does_not_forget_an_import_that_may_have_run(out):
    _files_only_a(out)
    go(out, lib=StopsInsideImport(RuntimeError("osxphotos import failed: timed out")))
    go(out, client=FakeClient(failing={A.key}))
    _, _, lib, ledger = go(out, lib=FakeLib(fingerprints={"fp-a"}))
    assert ledger.status(A.key) == "imported" and lib.album_calls == [(["L0"], None)]


def test_copy_found_after_only_a_failed_download_is_left_out_of_albums(out):
    # Nothing was imported, so the library's copy is an older photo
    _files_only_a(out)
    go(out, client=FakeClient(failing={A.key}))
    _, _, lib, ledger = go(out, lib=FakeLib(fingerprints={"fp-a"}))
    assert ledger.status(A.key) == "identical" and lib.album_calls == []


def test_a_run_that_stopped_inside_an_import_is_not_called_finished(out, capsys):
    _files_only_a(out)
    go(out, lib=StopsInsideImport(KeyboardInterrupt()))
    assert "Everything" not in capsys.readouterr().out


def test_final_message_ignores_ledger_rows_for_files_no_longer_listed(out, capsys):
    # Renaming a folder on Yandex, as the dateless message advises, gives its files new keys
    write_files_csv(out / "yandex/files.csv", [A, B])
    write_matches(out / "photos", [Match(A, "new", ""), Match(B, "new", "")])
    Ledger(out / "state.csv").record("disk:Фотокамера/old name/x.jpg", "dateless", "why")
    go(out)
    assert "Everything listed is now in iCloud" in capsys.readouterr().out


def test_camera_files_listed_since_the_last_match_are_sent_to_match(out, capsys):
    # photos imports only what match found new, so running it again would never bring these over
    later = make_yfile(path="Фотокамера/c.jpg", md5="c", size=100)
    write_files_csv(out / "yandex/files.csv", [A, B, UNSURE, later])
    go(out)
    printed = capsys.readouterr().out
    assert "1 camera files are new or changed since the last match. Run ./ydisk match" in printed
    assert "Run the commands again" not in printed and "Everything" not in printed


def test_final_message_ignores_old_failures_of_files_no_longer_to_bring_over(out, capsys):
    # Failed in an earlier run, then found in Photos by the next match: nothing retries it, nor needs to
    write_files_csv(out / "yandex/files.csv", [A, B])
    write_matches(out / "photos", [Match(A, "new", ""), Match(B, "identical", "")])
    Ledger(out / "state.csv").record(B.key, "failed", "checksum")
    go(out)
    assert "Everything listed is now in iCloud" in capsys.readouterr().out


def test_dateless_photo_is_downloaded_again_only_once_something_can_date_it(out):
    undated = make_yfile(path="Фотокамера/IMG_0005.JPG", md5="d", size=100, capture=None)
    near = make_yfile(path="Фотокамера/IMG_0006.JPG", md5="n", size=100, capture=None)
    write_files_csv(out / "yandex/files.csv", [undated, near])
    write_matches(out / "photos", [Match(undated, "new", "")])
    lib_undated = {"IMG_0005.JPG"}
    go(out, lib=FakeLib(undated=lib_undated))
    _, client, _, ledger = go(out, lib=FakeLib(undated=lib_undated))
    assert client.downloads == [] and ledger.status(undated.key) == "dateless"
    in_photos = [LibItem("N", T, 100, None, "photo", "IMG_0006.JPG")]
    _, client, _, ledger = go(out, lib=FakeLib(undated=lib_undated, library=in_photos))
    assert client.downloads == [undated.key] and ledger.status(undated.key) == "imported"


def test_video_with_its_own_date_is_converted_without_a_second_download(out):
    avi = make_yfile(path="Фотокамера/MVI_3331.AVI", size=100, kind="video", capture=None,
                     md5="AVI LISTIDIT\x1a\x00\x00\x00SAT SEP 18 16:27:05 2010\n\x00")
    write_files_csv(out / "yandex/files.csv", [avi])
    write_matches(out / "photos", [Match(avi, "new", "")])
    _, client, _, ledger = go(out, lib=FakeLib(unplayable={"MVI_3331.AVI"}), convert=FakeConverter())
    assert client.downloads == [avi.key] and ledger.status(avi.key) == "imported"


def test_file_copied_to_icloud_drive_before_its_folder_became_a_camera_folder_is_imported(out, capsys):
    Ledger(out / "state.csv").record(A.key, "copied")
    go(out, apply=False)
    assert "2 items to import" in capsys.readouterr().out
    _, client, _, ledger = go(out)
    assert A.key in client.downloads and ledger.status(A.key) == "imported"


BIG = make_yfile(path="Фотокамера/big.mov", md5="big", size=30 * GB, kind="video")


def test_a_file_too_big_for_the_disk_does_not_hold_back_the_others(out, capsys):
    # 50 GB free: a 30 GB video needs 60 GB with Photos' copy, and would stop every run before the rest
    write_files_csv(out / "yandex/files.csv", [BIG, A, B])
    write_matches(out / "photos", [Match(BIG, "new", ""), Match(A, "new", ""), Match(B, "new", "")])
    _, client, _, ledger = go(out, disk_free=lambda p: (100 * GB, 50 * GB))
    assert sorted(client.downloads) == sorted([A.key, B.key]) and ledger.status(B.key) == "imported"
    assert "Not enough free disk space for 1 files" in capsys.readouterr().out


def test_the_second_pass_runs_though_a_first_pass_file_did_not_fit(out):
    pano = make_yfile(path="Фотокамера/2014.06.21 Пляж/pano.jpg", md5="p", size=100, capture=None)
    write_files_csv(out / "yandex/files.csv", [BIG, pano])
    write_matches(out / "photos", [Match(BIG, "new", ""), Match(pano, "new", "")])
    Ledger(out / "state.csv").record(pano.key, "undated", "no capture date inside; waits for the photos next to it")
    _, _, _, ledger = go(out, lib=FakeLib(undated={"pano.jpg"}), disk_free=lambda p: (100 * GB, 50 * GB))
    assert ledger.status(pano.key) == "imported"


class FallsBehind(FakeLib):
    """Photos' upload backlog grows past the limit after the first time it is asked."""

    def upload_backlog(self):
        backlog, self.backlog = self.backlog, 5000
        return backlog


class StopsAnswering(FakeLib):
    """Photos answers when first opened, and not after."""

    def open_photos(self):
        super().open_photos()
        if self.opened > 1:
            raise RuntimeError("Photos is not answering")


def _big_video_and_a_pano(out):
    pano = make_yfile(path="Фотокамера/2014.06.21 Пляж/pano.jpg", md5="p", size=100, capture=None)
    write_files_csv(out / "yandex/files.csv", [BIG, pano])
    write_matches(out / "photos", [Match(BIG, "new", ""), Match(pano, "new", "")])
    Ledger(out / "state.csv").record(pano.key, "undated", "no capture date inside; waits for the photos next to it")


@pytest.mark.parametrize("photos, exit_code", [(StopsAnswering, 1), (lambda: StopsInsideImport(KeyboardInterrupt()), 130)])
def test_first_pass_interruption_reports_files_already_passed_over_for_space(out, photos, exit_code, capsys):
    write_files_csv(out / "yandex/files.csv", [BIG, A])
    write_matches(out / "photos", [Match(BIG, "new", ""), Match(A, "new", "")])
    rc, client, _, _ = go(out, lib=photos(), disk_free=lambda p: (100 * GB, 50 * GB))
    assert rc == exit_code and client.downloads == [A.key]
    assert "Not enough free disk space for 1 files" in capsys.readouterr().out


@pytest.mark.parametrize("photos", [FallsBehind, StopsAnswering])
def test_a_second_pass_that_stops_early_still_says_a_file_had_no_room(out, photos, capsys):
    # Stopped for the upload backlog or by Photos, the run must still say the video needs disk space
    _big_video_and_a_pano(out)
    go(out, lib=photos(undated={"pano.jpg"}), disk_free=lambda p: (100 * GB, 50 * GB))
    assert "Not enough free disk space for 1 files" in capsys.readouterr().out


def test_a_run_short_of_disk_space_says_so_once(out, capsys):
    # Both passes may leave files; two messages with two counts read like two problems
    big_pano = make_yfile(path="Фотокамера/2014.06.21 Пляж/pano.tif", md5="t", size=30 * GB, capture=None)
    write_files_csv(out / "yandex/files.csv", [BIG, big_pano])
    write_matches(out / "photos", [Match(BIG, "new", ""), Match(big_pano, "new", "")])
    Ledger(out / "state.csv").record(big_pano.key, "undated", "no capture date inside; waits for the photos next to it")
    go(out, lib=FakeLib(undated={"pano.tif"}), disk_free=lambda p: (100 * GB, 50 * GB))
    printed = capsys.readouterr().out
    assert printed.count("Not enough free disk space") == 1 and "for 2 files" in printed


class UnpluggedDisk:
    """Disks with 50 GB free that are gone after `answers` answers, as if unplugged near the end of the run."""

    def __init__(self, answers):
        self.answers, self.asked_after_gone = answers, 0

    def __call__(self, path):
        if self.answers == 0:
            self.asked_after_gone += 1
            raise FileNotFoundError(2, "No such file or directory", str(path))
        self.answers -= 1
        return 100 * GB, 50 * GB


@pytest.mark.parametrize("photos, said, exit_code", [
    (StopsAnswering, "Photos is not answering", 1),
    (lambda: StopsInsideImport(KeyboardInterrupt()), "Stopped. Run again to continue.", 130)])
def test_a_disk_gone_by_the_end_does_not_hide_why_the_run_stopped(out, photos, said, exit_code, capsys):
    # Measuring again for the note on files with no room can fail too, on a disk unplugged or failing by
    # then: that error must not replace the one that stopped the run
    write_files_csv(out / "yandex/files.csv", [BIG, A])
    write_matches(out / "photos", [Match(BIG, "new", ""), Match(A, "new", "")])
    disk = UnpluggedDisk(answers=2)  # both disks, once, for the batch that stops the run
    rc, _, _, _ = go(out, lib=photos(), disk_free=disk)
    captured = capsys.readouterr()
    assert rc == exit_code and said in captured.out + captured.err and disk.asked_after_gone
    assert "Not enough free disk space for 1 files" in captured.out and " free, " not in captured.out


def test_a_disk_gone_by_the_end_still_ends_with_the_end_message(out, capsys):
    write_files_csv(out / "yandex/files.csv", [BIG, A])
    write_matches(out / "photos", [Match(BIG, "new", ""), Match(A, "new", "")])
    disk = UnpluggedDisk(answers=4)  # both disks, twice: the batch with A, then none for the video
    rc, _, _, ledger = go(out, disk_free=disk)
    printed = capsys.readouterr().out
    assert rc == 0 and ledger.status(A.key) == "imported" and disk.asked_after_gone and " free, " not in printed
    assert "Not enough free disk space for 1 files" in printed and printed.endswith(end_of_run(out, ledger) + "\n")


def test_a_failed_download_after_a_failed_import_shows_its_reason_and_keeps_the_trace(out):
    # The last row is where people look for the reason, and the failed import may have put it in Photos
    Ledger(out / "state.csv").record(A.key, "failed", "osxphotos import failed: Connection is invalid")
    _, _, _, ledger = go(out, client=FakeClient(failing={A.key}))
    assert ledger.status(A.key) == "failed" and ledger.detail(A.key).endswith("Фотокамера/a.jpg: checksum")
    _, _, lib, ledger = go(out, lib=FakeLib(fingerprints={"fp-a"}))  # it was in Photos after all
    assert ledger.status(A.key) == "imported" and (["L0"], None) in lib.album_calls


def test_a_second_pass_file_whose_download_fails_waits_for_the_second_pass_again(out, capsys):
    # The first pass can't date it: it would be downloaded there, and again in the second pass
    pano = make_yfile(path="Фотокамера/2014.06.21 Пляж/pano.jpg", md5="p", size=100, capture=None)
    write_files_csv(out / "yandex/files.csv", [pano])
    write_matches(out / "photos", [Match(pano, "new", "")])
    Ledger(out / "state.csv").record(pano.key, "undated", "no capture date inside; waits for the photos next to it")
    _, _, _, ledger = go(out, client=FakeClient(failing={pano.key}), lib=FakeLib(undated={"pano.jpg"}))
    assert ledger.status(pano.key) == "undated" and ledger.detail(pano.key).endswith("pano.jpg: checksum")
    assert "(failed: 1)" in capsys.readouterr().out  # no date was looked for, so it is not dateless either
    _, client, _, ledger = go(out, lib=FakeLib(undated={"pano.jpg"}))
    assert client.downloads == [pano.key] and ledger.status(pano.key) == "imported"


def test_a_video_whose_download_fails_while_converting_keeps_the_advice_that_tries_it_again(out, capsys):
    # A run without --convert-videos doesn't try it: counted as failed, the end message would say it is retried
    clip = make_yfile(path="Фотокамера/clip.avi", md5="c", size=100, kind="video", capture=None)
    write_files_csv(out / "yandex/files.csv", [clip])
    write_matches(out / "photos", [Match(clip, "new", "")])
    Ledger(out / "state.csv").record(clip.key, "unplayable", "macOS can't play this video, so Photos won't import it")
    _, client, _, ledger = go(out, client=FakeClient(failing={clip.key}), convert=lambda src, dest, when: None)
    assert client.downloads == [clip.key] and ledger.status(clip.key) == "unplayable"  # waits for the second pass
    capsys.readouterr()
    _, client, _, _ = go(out)
    printed = capsys.readouterr().out
    assert client.downloads == [] and "(unplayable: 1)" in printed and "--convert-videos" in printed
    assert "could not be downloaded" in printed  # state.csv has why: the download, not ffmpeg


def test_a_run_stopped_for_the_upload_backlog_still_says_a_file_had_no_room(out, capsys):
    # The first batch passed over the video; the backlog stopped the run before it came to the end
    write_files_csv(out / "yandex/files.csv", [BIG, A, B])
    write_matches(out / "photos", [Match(BIG, "new", ""), Match(A, "new", ""), Match(B, "new", "")])
    _, client, _, _ = go(out, lib=FallsBehind(), disk_free=lambda p: (100 * GB, 50 * GB))
    printed = capsys.readouterr().out
    assert sorted(client.downloads) == sorted([A.key, B.key]) and "still uploading" in printed
    assert "Not enough free disk space for 1 files" in printed


def test_a_photo_changed_on_yandex_since_the_match_waits_for_the_next_match(out, capsys):
    # The verdict was about its old version: the new one may be in Photos, or need review and iCloud space
    write_files_csv(out / "yandex/files.csv", [dataclasses.replace(A, md5="a2", size=150), B, UNSURE])
    _, client, _, _ = go(out)
    assert client.downloads == [B.key]
    assert "1 camera files are new or changed since the last match" in capsys.readouterr().out


def test_a_photo_marked_import_and_changed_since_waits_for_the_next_match(out):
    write_decisions(out, {UNSURE.key: "import"})
    write_files_csv(out / "yandex/files.csv", [A, B, dataclasses.replace(UNSURE, md5="u2")])
    _, client, _, _ = go(out)
    assert sorted(client.downloads) == sorted([A.key, B.key])


def test_a_second_pass_file_changed_since_the_match_waits_for_the_next_match(out):
    pano = make_yfile(path="Фотокамера/2014.06.21 Пляж/pano.jpg", md5="p", size=100, capture=None)
    write_files_csv(out / "yandex/files.csv", [dataclasses.replace(pano, md5="p2")])
    write_matches(out / "photos", [Match(pano, "new", "")])
    Ledger(out / "state.csv").record(pano.key, "undated", "no capture date inside; waits for the photos next to it")
    _, client, _, _ = go(out, lib=FakeLib(undated={"pano.jpg"}))
    assert client.downloads == []


def test_photos_leaves_an_ignored_file_on_yandex(out, capsys):
    write_choices(out, {A.key: "ignore"})
    go(out, apply=False)
    assert "1 items to import" in capsys.readouterr().out
    _, client, _, ledger = go(out)
    assert client.downloads == [B.key] and ledger.status(A.key) is None
    printed = capsys.readouterr().out
    assert "1 files you chose to leave on Yandex Disk" in printed and "(uncertain: 1)" in printed
    assert "not been brought over" not in printed


def test_an_ignored_dateless_photo_is_not_tried_again(out, capsys):
    # Its folder's name was renamed to give a year since, which would date it
    stray = make_yfile(path="Фотокамера/2006 Сканы/scan.jpg", md5="z", size=100, capture=None)
    write_files_csv(out / "yandex/files.csv", [stray])
    write_matches(out / "photos", [Match(stray, "new", "")])
    Ledger(out / "state.csv").record(stray.key, "dateless", "no date anywhere")
    write_choices(out, {stray.key: "ignore"})
    _, client, _, _ = go(out, lib=FakeLib(undated={"scan.jpg"}))
    assert client.downloads == []
    assert "(dateless: 1)" not in capsys.readouterr().out


def test_a_dateless_photo_given_a_date_is_imported_with_it(with_stray):
    Ledger(with_stray / "state.csv").record(STRAY.key, "dateless", "no date anywhere")
    use_given_dates({STRAY.key: datetime(2005, 3, 13, 12)})  # as every command reads them (see cli.main)
    _, client, lib, ledger = go(with_stray, lib=FakeLib(undated={"scan.jpg"}))
    assert client.downloads == [STRAY.key] and ledger.status(STRAY.key) == "imported"
    assert lib.file_times["scan.jpg"] == datetime(2005, 3, 13, 12)


NO_ZONE = datetime(2012, 11, 13, 14, 20, 42)  # as an old camera wrote it: local time, no zone, no location
# Taken an hour before it, in Moscow: Photos had its zone from where it was taken
MOSCOW = LibItem("M", datetime(2012, 11, 13, 9), 1, None, "photo", "IMG_1.JPG", located_offset=4 * 3600,
                 offset=4 * 3600)


@pytest.fixture
def mac_in():
    """Sets this Mac's time zone, which Photos places a photo with no zone in."""
    saved = os.environ.get("TZ")

    def put(name):
        os.environ["TZ"] = name
        time.tzset()

    yield put
    if saved is None:
        os.environ.pop("TZ", None)
    else:
        os.environ["TZ"] = saved
    time.tzset()


def _zones_to_fix(out):
    path = out / "photos/zones-to-fix.csv"
    if not path.exists():
        return []
    with path.open(encoding="utf-8") as f:
        return list(csv.DictReader(f))


def test_a_photo_photos_places_in_this_macs_zone_is_listed_for_timewarp(out, mac_in, capsys):
    # Taken in Moscow, imported on a Mac in Tokyo: Photos puts it 5 hours from the photos taken with it
    mac_in("Asia/Tokyo")
    _, _, _, ledger = go(out, lib=FakeLib(library=[MOSCOW], taken={"a.jpg": Taken(NO_ZONE, None, False)}))
    assert ledger.status(A.key) == "imported"
    assert _zones_to_fix(out) == [{"key": A.key, "uuid": "UUID-a.jpg", "zone": "+04:00"}]
    printed = capsys.readouterr().out
    assert "1 photos have no time zone inside" in printed and "--timezone +04:00 --match-time" in printed


def test_a_photo_of_the_same_batch_gives_its_zone_a_phones_heic_too(out, mac_in):
    # Taken together on a trip, they come in together: the library doesn't have the phone's photo yet
    mac_in("Asia/Tokyo")
    phone = make_yfile(path="Фотокамера/IMG_0002.HEIC", md5="h", size=100)
    write_files_csv(out / "yandex/files.csv", [A, phone])
    write_matches(out / "photos", [Match(A, "new", ""), Match(phone, "new", "")])
    lib = FakeLib(library=[MOSCOW], taken={"a.jpg": Taken(NO_ZONE, None, False),
                                           "IMG_0002.HEIC": Taken(NO_ZONE.replace(minute=50), 7 * 3600, True)})
    go(out, lib=lib)
    assert [row["zone"] for row in _zones_to_fix(out)] == ["+07:00"]


@pytest.mark.parametrize("mac, taken, library", [
    ("Asia/Tokyo", Taken(NO_ZONE, None, False), [dataclasses.replace(MOSCOW, capture=datetime(2012, 11, 11))]),
    ("Asia/Tokyo", Taken(NO_ZONE, None, True), [MOSCOW]),  # Photos takes its zone from where it was taken
    ("Europe/Moscow", Taken(NO_ZONE, None, False), [MOSCOW]),  # this Mac's zone is the one it belongs in
])
def test_a_photo_photos_places_in_its_own_zone_is_not_listed(out, mac_in, capsys, mac, taken, library):
    mac_in(mac)
    _, _, _, ledger = go(out, lib=FakeLib(library=library, taken={"a.jpg": taken}))
    assert ledger.status(A.key) == "imported" and _zones_to_fix(out) == []
    assert "no time zone inside" not in capsys.readouterr().out


def test_a_photo_already_in_photos_is_not_listed(out, mac_in):
    # Not imported by this run: the copy in Photos may have come with its zone
    mac_in("Asia/Tokyo")
    _, _, _, ledger = go(out, lib=FakeLib(fingerprints={"fp-a"}, library=[MOSCOW],
                                          taken={"a.jpg": Taken(NO_ZONE, None, False)}))
    assert ledger.status(A.key) == "identical" and _zones_to_fix(out) == []


def test_a_photo_moved_with_timewarp_since_is_no_longer_listed(out, mac_in, capsys):
    mac_in("Asia/Tokyo")
    go(out, lib=FakeLib(library=[MOSCOW], taken={"a.jpg": Taken(NO_ZONE, None, False)}))
    capsys.readouterr()
    moved = LibItem("UUID-a.jpg", datetime(2012, 11, 13, 10, 20, 42), 100, "fp-a", "photo", "a.jpg", offset=4 * 3600)
    go(out, lib=FakeLib(library=[MOSCOW, moved]))
    assert _zones_to_fix(out) == [] and "no time zone inside" not in capsys.readouterr().out


def test_a_photo_whose_import_failed_is_not_listed(out, mac_in):
    # It has no UUID in Photos to move; the next run that imports it lists it
    mac_in("Asia/Tokyo")
    lib = FakeLib(library=[MOSCOW], taken={"a.jpg": Taken(NO_ZONE, None, False)}, confirm=False,
                  import_status={"a.jpg": ImportResult("duplicate", "UUID-shared")})
    _, _, _, ledger = go(out, lib=lib)
    assert ledger.status(A.key) == "failed" and _zones_to_fix(out) == []
