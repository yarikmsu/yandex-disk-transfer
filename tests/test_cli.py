import csv
import dataclasses
import errno
import json
import unicodedata
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import make_yfile
from ydisk import choices, cli, drive_cmd, library, paths, video, zone
from ydisk.inventory import read_files_csv, write_files_csv
from ydisk.library import LibItem
from ydisk.matching import Match, write_decisions, write_matches
from ydisk.state import Ledger
from ydisk.yandex import YandexError

T = datetime(2019, 5, 28, 11, 33, 21)
CAMERA_NEW = make_yfile(path="Фотокамера/new.jpg", md5="n", size=3000)
CAMERA_SAME = make_yfile(path="Фотокамера/same.jpg", md5="s", size=1000)
DOC = make_yfile(path="Документы/a.pdf", md5="d", size=500, kind="other", capture=None)
DOC_COPY_OF_PHOTO = make_yfile(path="Документы/same.jpg", md5="s", size=1000)


class FakeClient:
    def __init__(self, files=(), error_after=None, info=None):
        self.files, self.error_after = list(files), error_after
        self.info = info or {"used_space": 40 * 10**9, "total_space": 50 * 10**9, "photounlim_size": 12 * 10**9}

    def list_area(self, area):
        for n, f in enumerate(self.files):
            if self.error_after is not None and n == self.error_after:
                raise YandexError("Yandex rejected the token in .env")
            yield f

    def disk_info(self):
        return self.info


@pytest.fixture
def out(tmp_path):
    return tmp_path / "out"


def run(out, *args):
    return cli.main(["--out", str(out), *args])


def test_list_writes_csv_and_prints_totals(out, monkeypatch, capsys):
    monkeypatch.setattr(cli, "make_client", lambda env: FakeClient([CAMERA_NEW, DOC]))
    assert run(out, "list") == 0
    assert read_files_csv(out / "yandex/files.csv") == [CAMERA_NEW, DOC]
    printed = capsys.readouterr().out
    assert "Фотокамера" in printed and "Документы" in printed


def test_list_stops_at_two_files_whose_names_differ_only_in_how_letters_are_encoded(out, monkeypatch, capsys):
    # One uploaded from an old Mac (ё as е plus a mark, NFD), one from Windows (NFC): ydisk would keep only one
    tree = "Фотокамера/Ёлка.jpg"
    mac = make_yfile(path=unicodedata.normalize("NFD", tree), md5="m", size=100)
    windows = make_yfile(path=unicodedata.normalize("NFC", tree), md5="w", size=200)
    write_files_csv(out / "yandex/files.csv", [DOC])
    monkeypatch.setattr(cli, "make_client", lambda env: FakeClient([mac, windows, DOC]))
    assert run(out, "list") == 1
    assert read_files_csv(out / "yandex/files.csv") == [DOC]
    err = capsys.readouterr().err
    assert f"{tree} (2 files)" in err and "Rename" in err


def test_list_marks_a_file_changed_on_yandex_after_it_was_copied(out, monkeypatch, capsys):
    # iCloud Drive keeps the older version, so no run may say everything is in iCloud
    write_files_csv(out / "yandex/files.csv", [DOC])
    Ledger(out / "state.csv").record(DOC.key, "copied")
    monkeypatch.setattr(cli, "make_client", lambda env: FakeClient([dataclasses.replace(DOC, md5="d2", size=600)]))
    assert run(out, "list") == 0
    assert "1 files changed on Yandex Disk after they were brought over" in capsys.readouterr().out
    assert Ledger(out / "state.csv").status(DOC.key) == "changed"
    assert run(out, "status") == 0
    assert "1 items have not been brought over yet" in capsys.readouterr().out


def test_list_says_nothing_when_no_file_changed(out, monkeypatch, capsys):
    write_files_csv(out / "yandex/files.csv", [DOC])
    Ledger(out / "state.csv").record(DOC.key, "copied")
    monkeypatch.setattr(cli, "make_client", lambda env: FakeClient([DOC]))
    assert run(out, "list") == 0
    assert "changed" not in capsys.readouterr().out and Ledger(out / "state.csv").status(DOC.key) == "copied"


@pytest.mark.parametrize("previous", ["not,a,list\n1,2,3\n",
                                      "area,path,size,md5,kind,capture\ndisk,Документы/a.pdf\n"])  # a row cut short
def test_list_replaces_a_previous_file_list_it_cannot_read(out, monkeypatch, capsys, previous):
    # list is what rebuilds it; only telling which files changed has to do without it
    (out / "yandex").mkdir(parents=True)
    (out / "yandex/files.csv").write_text(previous, encoding="utf-8")
    monkeypatch.setattr(cli, "make_client", lambda env: FakeClient([DOC]))
    assert run(out, "list") == 0
    assert read_files_csv(out / "yandex/files.csv") == [DOC]
    assert "can't tell which files changed" in capsys.readouterr().err


def test_listing_error_keeps_previous_csv(out, monkeypatch, capsys):
    write_files_csv(out / "yandex/files.csv", [DOC])
    monkeypatch.setattr(cli, "make_client", lambda env: FakeClient([CAMERA_NEW, DOC], error_after=1))
    assert run(out, "list") == 1
    assert read_files_csv(out / "yandex/files.csv") == [DOC]
    assert "token" in capsys.readouterr().err


def test_status_warns_of_unlimited_uploads_the_list_could_not_include(out, monkeypatch, capsys):
    # Yandex's API can't list the Unlimited area, so "everything listed" says nothing about it
    monkeypatch.setattr(cli, "make_client", lambda env: FakeClient([]))
    assert run(out, "list") == 0
    assert run(out, "status") == 0
    printed = capsys.readouterr().out
    assert "Everything listed is now in iCloud" in printed
    assert "12.0 GB of unlimited photo uploads" in printed and "Don't delete the Yandex account" in printed


def test_status_drops_the_warning_once_a_list_finds_no_unlimited_uploads(out, monkeypatch, capsys):
    # They were moved into a normal folder, so the new list has them
    assert run_with(out, monkeypatch, FakeClient([]), "list") == 0
    none_left = {"used_space": 52 * 10**9, "total_space": 60 * 10**9, "photounlim_size": 0}
    assert run_with(out, monkeypatch, FakeClient([], info=none_left), "list") == 0
    capsys.readouterr()
    assert run(out, "status") == 0
    assert "unlimited" not in capsys.readouterr().out


def test_list_stops_when_yandex_does_not_say_how_much_is_in_unlimited(out, monkeypatch, capsys):
    write_files_csv(out / "yandex/files.csv", [DOC])
    client = FakeClient([CAMERA_NEW, DOC])
    def no_answer():
        raise YandexError("Network problem talking to Yandex. Run ./ydisk list again.")
    client.disk_info = no_answer
    assert run_with(out, monkeypatch, client, "list") == 1
    assert read_files_csv(out / "yandex/files.csv") == [DOC]
    assert "Network problem" in capsys.readouterr().err


def run_with(out, monkeypatch, client, *args):
    monkeypatch.setattr(cli, "make_client", lambda env: client)
    return run(out, *args)


def test_match_without_list_says_run_list(out, capsys):
    assert run(out, "match") == 1
    assert "./ydisk list" in capsys.readouterr().err


def _prepare_match(out, monkeypatch):
    write_files_csv(out / "yandex/files.csv", [CAMERA_NEW, CAMERA_SAME, DOC, DOC_COPY_OF_PHOTO])
    monkeypatch.setattr(library, "load_library", lambda: [LibItem("L", T, 1000, "F", "photo")])


def test_match_writes_outputs_and_summary(out, monkeypatch, capsys):
    _prepare_match(out, monkeypatch)
    assert run(out, "match", "--icloud-free", "1.5T") == 0
    statuses = {r["key"]: r["status"] for r in csv.DictReader((out / "photos/matches.csv").open(encoding="utf-8"))}
    assert statuses == {CAMERA_NEW.key: "uncertain", CAMERA_SAME.key: "identical"}
    summary = json.loads((out / "summary.json").read_text())
    assert summary == {
        "photos_new_bytes": 0,
        "drive_bytes": DOC.size + DOC_COPY_OF_PHOTO.size,
        "icloud_free": 1_500_000_000_000,
        "arrived_when_measured": 0,
        "counts": {"uncertain": 1, "identical": 1},
        "camera_folders": [],
        "uncertain_in_photos": [],
        "drive_held": [],
    }
    cross = list(csv.DictReader((out / "cross_duplicates.csv").open(encoding="utf-8")))
    assert [(r["camera"], r["other"]) for r in cross] == [(CAMERA_SAME.key, DOC_COPY_OF_PHOTO.key)]
    assert "fits" in capsys.readouterr().out


def test_match_keeps_the_last_summary_whole_when_the_disk_fills(out, monkeypatch):
    # Every command reads summary.json first, so a cut-off one would stop them all
    _prepare_match(out, monkeypatch)
    assert run(out, "match", "--icloud-free", "1.5T") == 0
    before = (out / "summary.json").read_text()

    def fills_up(path, text, *args, **kwargs):
        with path.open("w") as f:
            f.write(text[:10])
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(Path, "write_text", fills_up)
    with pytest.raises(OSError):
        run(out, "match", "--icloud-free", "1.0T")
    assert (out / "summary.json").read_text() == before
    assert run(out, "status") == 0


@pytest.mark.parametrize("command", ["status", "drive"])
def test_a_mistake_in_summary_json_edited_by_hand_is_explained(out, capsys, command):
    # The README says to remove a camera folder there by hand; a comma left after the last one is easy
    write_files_csv(out / "yandex/files.csv", [DOC])
    (out / "summary.json").write_text('{"camera_folders": ["DSLR",]}')
    assert run(out, command) == 1
    err = capsys.readouterr().err
    assert str(out / "summary.json") in err and "comma" in err


def test_summary_json_saved_with_a_bom_is_read(out, capsys):
    # Some editors start a UTF-8 file with a BOM; the README asks people to edit this one by hand
    write_files_csv(out / "yandex/files.csv", [DOC])
    (out / "summary.json").write_text('﻿{"camera_folders": ["DSLR"]}', encoding="utf-8")
    assert run(out, "status") == 0


def test_an_uncertain_file_already_in_photos_is_not_counted_as_left(out, capsys):
    # A video imported as an MP4 copy is matched as uncertain afterwards: smaller, at the same time
    clip = make_yfile(path="Фотокамера/clip.mts", md5="v", size=3000, kind="video")
    write_files_csv(out / "yandex/files.csv", [clip])
    write_matches(out / "photos", [Match(clip, "uncertain", "time shifted +0 h", "UUID-clip.mp4")])
    Ledger(out / "state.csv").record(clip.key, "imported", "UUID-clip.mp4")
    assert run(out, "status") == 0
    assert "Everything listed is now in iCloud" in capsys.readouterr().out


def test_match_counts_new_bytes(out, monkeypatch):
    write_files_csv(out / "yandex/files.csv", [CAMERA_NEW])
    monkeypatch.setattr(library, "load_library", lambda: [])
    assert run(out, "match") == 0
    assert json.loads((out / "summary.json").read_text())["photos_new_bytes"] == CAMERA_NEW.size


def test_match_counts_camera_folder_files_photos_cannot_take_for_icloud_drive(out, monkeypatch):
    notes = make_yfile(path="Фотокамера/notes.txt", md5="t", size=70, kind="other", capture=None)
    write_files_csv(out / "yandex/files.csv", [CAMERA_NEW, notes])
    monkeypatch.setattr(library, "load_library", lambda: [])
    assert run(out, "match") == 0
    assert json.loads((out / "summary.json").read_text())["drive_bytes"] == notes.size


def test_match_leaves_out_what_is_already_in_icloud(out, monkeypatch):
    # The free iCloud space given on a later match already reflects them
    from ydisk.state import Ledger
    write_files_csv(out / "yandex/files.csv", [CAMERA_NEW, DOC, DOC_COPY_OF_PHOTO])
    monkeypatch.setattr(library, "load_library", lambda: [])
    ledger = Ledger(out / "state.csv")
    ledger.record(CAMERA_NEW.key, "imported", "U")  # e.g. a video imported as an MP4 copy, so still "new"
    ledger.record(DOC.key, "copied")
    run(out, "match")
    summary = json.loads((out / "summary.json").read_text())
    assert summary["photos_new_bytes"] == 0 and summary["drive_bytes"] == DOC_COPY_OF_PHOTO.size


def test_match_keeps_previous_icloud_free(out, monkeypatch):
    _prepare_match(out, monkeypatch)
    run(out, "match", "--icloud-free", "200G")
    run(out, "match")
    assert json.loads((out / "summary.json").read_text())["icloud_free"] == 200 * 10**9


DSLR = make_yfile(path="DSLR/2011 Туман/IMG_3603.JPG", md5="r", size=4000, capture=None)


def _prepare_dslr(out, monkeypatch):
    write_files_csv(out / "yandex/files.csv", [DSLR, DOC])
    monkeypatch.setattr(library, "load_library", lambda: [])


def test_match_camera_folder_treats_its_files_as_camera_files(out, monkeypatch):
    _prepare_dslr(out, monkeypatch)
    assert run(out, "match", "--camera-folder", "DSLR") == 0
    statuses = {r["key"]: r["status"] for r in csv.DictReader((out / "photos/matches.csv").open(encoding="utf-8"))}
    summary = json.loads((out / "summary.json").read_text())
    assert statuses == {DSLR.key: "new"}
    assert summary["camera_folders"] == ["DSLR"] and summary["drive_bytes"] == DOC.size


def test_match_remembers_camera_folder(out, monkeypatch):
    _prepare_dslr(out, monkeypatch)
    run(out, "match", "--camera-folder", "DSLR")
    run(out, "match")
    assert json.loads((out / "summary.json").read_text())["camera_folders"] == ["DSLR"]


def test_match_camera_folder_adds_to_the_remembered_ones(out, monkeypatch, capsys):
    # Else DSLR, given only the first time, would quietly go to iCloud Drive as files
    nikon = make_yfile(path="Nikon/DSC_0001.JPG", md5="k", size=200, capture=None)
    write_files_csv(out / "yandex/files.csv", [DSLR, nikon, DOC])
    monkeypatch.setattr(library, "load_library", lambda: [])
    run(out, "match", "--camera-folder", "DSLR")
    run(out, "match", "--camera-folder", "Nikon")
    summary = json.loads((out / "summary.json").read_text())
    assert summary["camera_folders"] == ["DSLR", "Nikon"] and summary["drive_bytes"] == DOC.size
    capsys.readouterr()
    run(out, "match", "--camera-folder", "DSLR")  # given again, it is listed once
    assert json.loads((out / "summary.json").read_text())["camera_folders"] == ["DSLR", "Nikon"]
    assert "Camera folders: Фотокамера, Camera Uploads, DSLR, Nikon" in capsys.readouterr().out


def test_later_commands_use_the_remembered_camera_folder(out, monkeypatch, capsys):
    # Otherwise ./ydisk drive would copy the DSLR photos to iCloud Drive as files
    _prepare_dslr(out, monkeypatch)
    run(out, "match", "--camera-folder", "DSLR")
    capsys.readouterr()
    assert run(out, "status") == 0
    printed = capsys.readouterr().out
    assert "Photos: 1 items left" in printed and "iCloud Drive: 1 files left" in printed


def test_match_camera_folder_takes_a_name_however_its_letters_are_spelled(out, monkeypatch):
    # A name copied from a folder a Mac uploaded can spell ё as е plus a combining mark (NFD)
    hares = make_yfile(path="Зайцы/IMG_0001.JPG", md5="o", size=100, capture=None)
    write_files_csv(out / "yandex/files.csv", [hares])
    monkeypatch.setattr(library, "load_library", lambda: [])
    assert run(out, "match", "--camera-folder", unicodedata.normalize("NFD", "Зайцы")) == 0
    assert json.loads((out / "summary.json").read_text())["camera_folders"] == ["Зайцы"]


def test_match_rejects_unknown_camera_folder(out, monkeypatch, capsys):
    _prepare_dslr(out, monkeypatch)
    assert run(out, "match", "--camera-folder", "MyCamera") == 1
    assert "MyCamera" in capsys.readouterr().err and not (out / "summary.json").exists()


def test_match_reports_when_it_does_not_fit(out, monkeypatch, capsys):
    _prepare_match(out, monkeypatch)
    run(out, "match", "--icloud-free", "1K")
    assert "does not fit" in capsys.readouterr().out


def test_check_reports_each_problem(out, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(cli, "make_client", lambda env: FakeClient())
    monkeypatch.setattr(library, "load_library", lambda: [])
    monkeypatch.setattr(library, "icloud_photos_on", lambda photos=None: False)
    monkeypatch.setattr(paths, "ICLOUD_DRIVE", tmp_path / "missing")
    assert run(out, "check") == 1
    printed = capsys.readouterr().out
    assert "iCloud Photos" in printed and "iCloud Drive" in printed and "unlimited" in printed


def test_check_passes_an_empty_library_with_a_note(out, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(cli, "make_client", lambda env: FakeClient())
    monkeypatch.setattr(library, "load_library", lambda: [])
    monkeypatch.setattr(library, "icloud_photos_on", lambda photos=None: None)
    monkeypatch.setattr(paths, "ICLOUD_DRIVE", tmp_path)
    assert run(out, "check") == 0
    printed = capsys.readouterr().out
    assert "NOTE" in printed and "Photos → Settings → iCloud" in printed and "FIX" not in printed


def test_client_knows_which_env_file_its_token_came_from(tmp_path, monkeypatch):
    env = tmp_path / ".env.disk2"
    env.write_text("YANDEX_TOKEN=y0_abc\n")
    monkeypatch.setattr(cli, "YandexClient", lambda token, env: (token, env))
    assert cli.make_client(env) == ("y0_abc", env)


def test_check_names_the_yandex_account(out, monkeypatch, tmp_path, capsys):
    # The Polygon page makes a token for whoever is signed in to Yandex in the browser
    info = {"used_space": 5 * 10**9, "total_space": 11 * 10**9, "user": {"login": "someone-else"}}
    monkeypatch.setattr(cli, "make_client", lambda env: FakeClient(info=info))
    monkeypatch.setattr(library, "load_library", lambda: [])
    monkeypatch.setattr(library, "icloud_photos_on", lambda photos=None: True)
    monkeypatch.setattr(paths, "ICLOUD_DRIVE", tmp_path)
    assert run(out, "check") == 0
    assert "account someone-else" in capsys.readouterr().out


def test_check_bad_token(out, monkeypatch, capsys):
    def broken(env):
        raise YandexError("No Yandex token in .env")

    monkeypatch.setattr(cli, "make_client", broken)
    monkeypatch.setattr(library, "load_library", lambda: [])
    monkeypatch.setattr(library, "icloud_photos_on", lambda photos=None: True)
    assert run(out, "check") == 1
    assert "No Yandex token" in capsys.readouterr().out


def _record_photos_runs(monkeypatch):
    calls = []
    monkeypatch.setattr(cli, "make_client", lambda env: "client")
    monkeypatch.setattr(cli, "run_photos", lambda out_, apply, client, lib, ledger, limit=None, convert=None:
                        calls.append((apply, client, lib, limit, convert)) or 0)
    return calls


def test_photos_command_wiring(out, monkeypatch):
    calls = _record_photos_runs(monkeypatch)
    assert run(out, "photos") == 0 and run(out, "photos", "--apply", "--limit", "20") == 0
    assert calls == [(False, None, library, None, None), (True, "client", library, 20, None)]


def test_photos_convert_videos_uses_ffmpeg(out, monkeypatch):
    calls = _record_photos_runs(monkeypatch)
    monkeypatch.setattr(video, "converter", lambda: "ffmpeg converter")
    assert run(out, "photos", "--apply", "--convert-videos") == 0
    assert calls == [(True, "client", library, None, "ffmpeg converter")]


def test_photos_convert_videos_without_ffmpeg_says_how_to_get_it(out, monkeypatch, capsys):
    calls = _record_photos_runs(monkeypatch)
    monkeypatch.setattr(video, "converter", lambda: None)
    assert run(out, "photos", "--apply", "--convert-videos") == 1
    assert calls == [] and "brew install ffmpeg" in capsys.readouterr().err


def test_drive_command_wiring(out, monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(paths, "ICLOUD_DRIVE", tmp_path)
    monkeypatch.setattr(cli, "make_client", lambda env: "client")
    monkeypatch.setattr(cli, "run_drive", lambda out_, apply, client, ledger, root, limit=None, remember=None:
                        calls.append((apply, client, root, limit, remember)) or 0)
    assert run(out, "drive") == 0
    assert run(out, "drive", "--apply", "--limit", "5", "--drive-folder", "Yandex Disk 2") == 0
    assert calls == [(False, None, tmp_path / "Yandex Disk", None, None),
                     (True, "client", tmp_path / "Yandex Disk 2", 5, "Yandex Disk 2")]


# A space at either end looks like none, so one run typed without it would copy into another folder;
# so do a zero-width space and a byte order mark
@pytest.mark.parametrize("name", ["", " ", "Yandex Disk/2", "..", ".", " Yandex Disk 2", "Yandex Disk 2 ",
                                  "Yandex​Disk 2", "﻿Yandex Disk 2"])
def test_drive_folder_is_one_folder_in_icloud_drive(out, name, capsys):
    with pytest.raises(SystemExit):
        run(out, "drive", "--drive-folder", name)
    assert "one folder name" in capsys.readouterr().err


@pytest.fixture
def drive_roots(out, monkeypatch, tmp_path):
    """The folder each drive run was given to copy into. The runs are real, with nothing to copy."""
    roots = []
    write_files_csv(out / "yandex/files.csv", [])
    (out / "summary.json").write_text(json.dumps({"photos_new_bytes": 0, "drive_bytes": 0, "icloud_free": 10**12}))
    monkeypatch.setattr(paths, "ICLOUD_DRIVE", tmp_path)
    monkeypatch.setattr(cli, "make_client", lambda env: SimpleNamespace(stop_downloads=lambda: None))
    real_run = cli.run_drive
    monkeypatch.setattr(cli, "run_drive",
                        lambda *args, root, **kwargs: roots.append(root) or real_run(*args, root=root, **kwargs))
    return roots


def test_the_drive_folder_is_remembered_for_later_runs(out, drive_roots, tmp_path):
    # Another Yandex account may have files at the same paths; a folder of its own keeps them apart
    assert run(out, "drive", "--apply", "--drive-folder", "Yandex Disk 2") == 0
    assert run(out, "drive", "--apply") == 0  # one run without it would mix the accounts
    assert drive_roots == [tmp_path / "Yandex Disk 2"] * 2


def test_a_drive_run_that_is_refused_does_not_remember_the_drive_folder(out, drive_roots, tmp_path, capsys):
    # It changed nothing, so the next run copies where the one before it did
    (out / "summary.json").write_text(json.dumps({"photos_new_bytes": 0, "drive_bytes": 10, "icloud_free": 5}))
    assert run(out, "drive", "--apply", "--drive-folder", "Yandex Disk 2") == 1
    assert "Not enough iCloud space" in capsys.readouterr().err
    assert run(out, "drive") == 0
    assert drive_roots[-1] == tmp_path / "Yandex Disk"


def test_a_dry_run_does_not_remember_the_drive_folder(out, drive_roots, tmp_path):
    # It says nothing was changed: trying a name, then copying without it, copies where the README says
    assert run(out, "drive", "--drive-folder", "Test") == 0
    assert run(out, "drive", "--apply") == 0
    assert drive_roots == [tmp_path / "Test", tmp_path / "Yandex Disk"]


@pytest.mark.parametrize("saved", ["", " \n", "Yandex Disk/2\n", "..\n", "Yandex Disk 2 \n", "Yandex.nosync\n"])
def test_a_remembered_drive_folder_that_is_no_folder_name_stops_drive(out, drive_roots, saved, capsys):
    # Empty after a power loss, or edited by hand: it must not mean the top of iCloud Drive, or another folder
    (out / "drive").mkdir(parents=True)
    (out / "drive/folder.txt").write_text(saved, encoding="utf-8")
    assert run(out, "drive", "--apply") == 1
    assert drive_roots == [] and str(out / "drive/folder.txt") in capsys.readouterr().err


@pytest.mark.parametrize("saved", ["Yandex Disk 2\r\n".encode(), "﻿Yandex Disk 2\n".encode()])
def test_a_remembered_drive_folder_saved_by_another_editor_is_read(out, drive_roots, tmp_path, saved):
    # A byte order mark is invisible: kept, it would copy into a folder that only looks like this one
    (out / "drive").mkdir(parents=True)
    (out / "drive/folder.txt").write_bytes(saved)
    assert run(out, "drive") == 0
    assert drive_roots == [tmp_path / "Yandex Disk 2"]


def test_a_remembered_drive_folder_in_another_encoding_stops_drive_with_a_message(out, drive_roots, capsys):
    (out / "drive").mkdir(parents=True)
    (out / "drive/folder.txt").write_bytes("Яндекс Диск\n".encode("cp1251"))
    assert run(out, "drive", "--apply") == 1
    assert drive_roots == [] and str(out / "drive/folder.txt") in capsys.readouterr().err


def test_a_given_drive_folder_replaces_a_damaged_remembered_one(out, drive_roots, tmp_path):
    # As the message about it says: giving the folder must be enough, without editing the file
    (out / "drive").mkdir(parents=True)
    (out / "drive/folder.txt").write_text("", encoding="utf-8")  # left by a power loss
    assert run(out, "drive", "--apply", "--drive-folder", "Yandex Disk 2") == 0
    assert run(out, "drive", "--apply") == 0
    assert drive_roots == [tmp_path / "Yandex Disk 2"] * 2


def test_changing_the_drive_folder_after_copying_says_the_copies_stay(out, drive_roots, tmp_path, capsys):
    assert run(out, "drive", "--apply", "--drive-folder", "Yandex Disk 2") == 0
    assert capsys.readouterr().err == ""  # nothing was copied yet
    Ledger(out / "state.csv").record(DOC.key, "copied")
    assert run(out, "drive", "--apply", "--drive-folder", "Yandex Disk 3") == 0
    assert "1 files already copied stay in iCloud Drive/Yandex Disk 2" in capsys.readouterr().err
    assert drive_roots[-1] == tmp_path / "Yandex Disk 3"


def test_a_drive_folder_given_in_other_letter_case_is_the_same_folder(out, drive_roots, capsys):
    # The Mac's disk ignores letter case, so the files already copied are in it
    assert run(out, "drive", "--apply", "--drive-folder", "Yandex Disk 2") == 0
    Ledger(out / "state.csv").record(DOC.key, "copied")
    assert run(out, "drive", "--apply", "--drive-folder", "yandex disk 2") == 0
    assert "stay in iCloud Drive" not in capsys.readouterr().err
    assert (out / "drive/folder.txt").read_text(encoding="utf-8") == "Yandex Disk 2\n"


def test_status_prints_counts_and_final_message(out, capsys):
    from ydisk.state import Ledger
    write_files_csv(out / "yandex/files.csv", [CAMERA_NEW, CAMERA_SAME, DOC])
    write_matches(out / "photos", [Match(CAMERA_NEW, "new", ""), Match(CAMERA_SAME, "uncertain", "why")])
    Ledger(out / "state.csv").record(DOC.key, "copied")
    assert run(out, "status") == 0
    printed = capsys.readouterr().out
    assert "copied" in printed
    assert "Photos: 1 items left" in printed and "iCloud Drive: 0 files left" in printed
    assert "uncertain: 1" in printed


def test_photo_zones_reports_previously_imported_unlocated_photos_in_the_date_range(out, monkeypatch, capsys):
    tracked = Ledger(out / "state.csv")
    for key, uuid in (("disk:frame-a.jpg", "A"), ("disk:frame-b.jpg", "B"), ("disk:frame-c.jpg", "C")):
        tracked.record(key, "imported", uuid)
    tokyo = 9 * 3600
    photos = [LibItem("A", datetime(2019, 5, 27, 22), 1, None, "photo", offset=tokyo),
              LibItem("B", datetime(2019, 5, 28, 22), 1, None, "photo", offset=tokyo),
              LibItem("C", datetime(2019, 5, 28, 5), 1, None, "photo", offset=tokyo, located=True),
              LibItem("UNTRACKED", datetime(2019, 5, 28, 5), 1, None, "photo", offset=tokyo)]
    monkeypatch.setattr(library, "open_photos", lambda: None)
    monkeypatch.setattr(library, "load_library", lambda: photos)
    monkeypatch.setattr(zone, "mac_offset", lambda when: tokyo)
    assert run(out, "photo-zones", "--from", "2019-05-28", "--through", "2019-05-28",
               "--timezone", "Europe/Moscow") == 0
    reports = out / "photos/previous-zones"
    with next(reports.glob("*.csv")).open(encoding="utf-8") as stream:
        rows = list(csv.DictReader(stream))
    assert [row["uuid"] for row in rows] == ["A"]
    assert next(reports.glob("*.txt")).read_text() == "A\n"
    assert "--timezone Europe/Moscow --match-time" in capsys.readouterr().out


def test_photo_zones_help_says_which_photos_it_lists(capsys, monkeypatch):
    monkeypatch.setenv("PYTHON_COLORS", "0")  # Python 3.14's argparse colors command names when FORCE_COLOR is set
    with pytest.raises(SystemExit):
        cli.main(["--help"])
    text = " ".join(capsys.readouterr().out.split())
    assert ("photo-zones list photos ydisk imported, with no location, that Photos shows at this Mac's offset "
            "on the given days") in text


def test_status_counts_camera_folder_files_photos_cannot_take_as_icloud_drive_files(out, capsys):
    archive = make_yfile(path="Фотокамера/2007 Отпуск.rar", md5="r", size=70, kind="other", capture=None)
    write_files_csv(out / "yandex/files.csv", [archive])
    assert run(out, "status") == 0
    assert "iCloud Drive: 1 files left" in capsys.readouterr().out


def _copied_into_icloud_drive(out, f):
    write_files_csv(out / "yandex/files.csv", [f])
    Ledger(out / "state.csv").record(f.key, "copied")
    place = paths.ICLOUD_DRIVE / "Yandex Disk" / f.local_path
    place.parent.mkdir(parents=True)
    place.write_bytes(b"x")


def test_status_lists_copied_files_icloud_has_not_uploaded(out, monkeypatch, capsys):
    # On this Mac only, with no upload error, so it would count as done
    _copied_into_icloud_drive(out, DOC)
    monkeypatch.setattr(drive_cmd, "upload_problem", lambda path: drive_cmd.NEVER_UPLOADED)
    assert run(out, "status") == 0
    printed = capsys.readouterr().out
    assert "iCloud Drive: 1 copied files: never uploaded by iCloud" in printed
    line = next(line for line in printed.splitlines() if "1 files copied to iCloud Drive are not in iCloud yet" in line)
    assert "Thumbs.db" not in line  # drive never copies one: status counts it as excluded
    assert "Everything listed is now in iCloud" not in printed and "Do not delete your Yandex Disk" in printed
    with (out / "drive/not-uploaded.csv").open(encoding="utf-8") as f:
        assert list(csv.DictReader(f)) == [{"key": DOC.key, "why": drive_cmd.NEVER_UPLOADED}]


def test_status_reports_possible_leftover_drive_copies(out, capsys):
    write_files_csv(out / "yandex/files.csv", [DOC])
    directory = paths.ICLOUD_DRIVE / paths.DRIVE_FOLDER / Path(DOC.local_path).parent
    directory.mkdir(parents=True)
    part = directory / ("." + "ab" * 16 + ".part")
    part.write_bytes(b"partial")
    (directory / ".other.part").write_bytes(b"other")

    assert run(out, "status") == 0
    assert "1 possible incomplete copies" in capsys.readouterr().out
    with (out / "drive/staging-leftovers.csv").open(encoding="utf-8") as stream:
        assert list(csv.DictReader(stream)) == [{"relative_path": str(Path(DOC.local_path).parent / part.name)}]
    assert part.read_bytes() == b"partial"


def test_status_lists_a_leftover_once_when_yandex_folders_differ_only_in_letter_case(out, capsys):
    # The Mac's disk ignores letter case, so Yandex's Docs and docs are one folder in iCloud Drive
    upper = make_yfile(path="Docs/a.pdf", md5="a", size=1, kind="other", capture=None)
    lower = make_yfile(path="docs/b.pdf", md5="b", size=1, kind="other", capture=None)
    write_files_csv(out / "yandex/files.csv", [upper, lower])
    directory = paths.ICLOUD_DRIVE / paths.DRIVE_FOLDER / "Docs"
    directory.mkdir(parents=True)
    (directory / ("." + "cd" * 16 + ".part")).write_bytes(b"partial")

    assert run(out, "status") == 0
    assert "1 possible incomplete copies" in capsys.readouterr().out
    with (out / "drive/staging-leftovers.csv").open(encoding="utf-8") as stream:
        assert len(list(csv.DictReader(stream))) == 1


def test_status_says_everything_is_in_icloud_once_icloud_drive_has_uploaded_it(out, monkeypatch, capsys):
    _copied_into_icloud_drive(out, DOC)
    monkeypatch.setattr(drive_cmd, "upload_problem", lambda path: None)
    assert run(out, "status") == 0
    assert "Everything listed is now in iCloud" in capsys.readouterr().out
    with (out / "drive/not-uploaded.csv").open(encoding="utf-8") as f:
        assert list(csv.DictReader(f)) == []  # not one left from an earlier status


def test_status_reports_sync_excluded_files_even_if_previously_copied(out, monkeypatch, capsys):
    f = make_yfile(path="Projects/app.nosync/notes.txt", md5="m", kind="other", capture=None)
    _copied_into_icloud_drive(out, f)
    monkeypatch.setattr(drive_cmd, "upload_problem", lambda path: None)
    assert run(out, "status") == 0
    printed = capsys.readouterr().out
    assert "still only on Yandex Disk (excluded: 1)" in printed
    assert "Everything listed is now in iCloud" not in printed and "Keep this Mac on" not in printed
    with (out / "drive/not-uploaded.csv").open(encoding="utf-8") as stream:
        rows = list(csv.DictReader(stream))
    assert len(rows) == 1 and rows[0]["key"] == f.key and ".nosync" in rows[0]["why"]


def test_status_names_copied_files_no_longer_where_they_were_copied(out, monkeypatch, capsys):
    # Renamed in iCloud Drive, as people do: iCloud has it, but status can't tell
    _copied_into_icloud_drive(out, DOC)
    place = paths.ICLOUD_DRIVE / "Yandex Disk" / DOC.local_path
    place.rename(place.with_name("renamed.pdf"))
    monkeypatch.setattr(drive_cmd, "upload_problem", lambda path: None)
    assert run(out, "status") == 0
    printed = capsys.readouterr().out
    assert "iCloud Drive: 1 copied files: not where it was copied" in printed
    assert "except 1 copied files status couldn't find where they were copied" in printed
    with (out / "drive/not-uploaded.csv").open(encoding="utf-8") as f:
        assert list(csv.DictReader(f)) == [{"key": DOC.key, "why": drive_cmd.NOT_THERE}]


def test_status_does_not_claim_done_when_it_cannot_check_the_uploads(out, monkeypatch, capsys):
    # A damaged folder.txt hides where the files were copied: nothing checked is not all uploaded
    _copied_into_icloud_drive(out, DOC)
    (out / "drive").mkdir(exist_ok=True)
    (out / "drive/not-uploaded.csv").write_text("key,why\ndisk:old.pdf,not uploaded yet\n", encoding="utf-8")
    (out / "drive/folder.txt").write_text("\n", encoding="utf-8")
    monkeypatch.setattr(drive_cmd, "upload_problem", lambda path: None)
    assert run(out, "status") == 0
    captured = capsys.readouterr()
    assert "status can't check what iCloud has uploaded" in captured.err
    assert "now in iCloud" not in captured.out and "./ydisk status checks that" in captured.out
    assert not (out / "drive/not-uploaded.csv").exists()  # what it listed may be out of date


def test_status_without_list(out, capsys):
    assert run(out, "status") == 1
    assert "./ydisk list" in capsys.readouterr().err


def test_list_network_error_has_message(out, monkeypatch, capsys):
    class Broken(FakeClient):
        def list_area(self, area):
            raise YandexError("Network problem talking to Yandex. Run ./ydisk list again.")
            yield
    monkeypatch.setattr(cli, "make_client", lambda env: Broken())
    assert run(out, "list") == 1 and "again" in capsys.readouterr().err


def test_match_rejects_bad_icloud_free(out, monkeypatch, capsys):
    _prepare_match(out, monkeypatch)
    assert run(out, "match", "--icloud-free", "lots") == 1
    assert "1.5T" in capsys.readouterr().err


def test_status_counts_a_file_marked_import_as_left_to_do(out, capsys):
    write_files_csv(out / "yandex/files.csv", [CAMERA_NEW, CAMERA_SAME])
    write_matches(out / "photos", [Match(CAMERA_NEW, "uncertain", "why"), Match(CAMERA_SAME, "uncertain", "why")])
    write_decisions(out, {CAMERA_NEW.key: "import", CAMERA_SAME.key: "duplicate"})
    assert run(out, "status") == 0
    printed = capsys.readouterr().out
    assert "Photos: 1 items left" in printed
    assert "uncertain" not in printed


def test_review_without_a_match_says_run_match(out, capsys):
    assert run(out, "review") == 1
    assert "./ydisk match" in capsys.readouterr().err


def test_review_with_a_bad_token_explains_and_stops(out, monkeypatch, capsys):
    write_files_csv(out / "yandex/files.csv", [CAMERA_NEW])
    write_matches(out / "photos", [Match(CAMERA_NEW, "uncertain", "why")])
    def no_token(env):
        raise YandexError("No Yandex token in .env")
    monkeypatch.setattr(cli, "make_client", no_token)
    assert run(out, "review") == 1
    assert "token" in capsys.readouterr().err


def _uncertain_file(out):
    write_files_csv(out / "yandex/files.csv", [CAMERA_NEW])
    write_matches(out / "photos", [Match(CAMERA_NEW, "uncertain", "why", "L")])


def test_review_goes_on_when_the_account_check_fails(out, monkeypatch, capsys):
    _uncertain_file(out)
    client = FakeClient()
    def no_answer():
        raise YandexError("Network problem talking to Yandex")
    client.disk_info = no_answer
    monkeypatch.setattr(cli, "make_client", lambda env: client)
    monkeypatch.setattr(cli.review, "run_review", lambda out, client, lib: 0)
    assert run(out, "review") == 0
    assert "Network problem" in capsys.readouterr().err


def test_review_file_that_cannot_be_read_is_explained_not_a_traceback(out, capsys):
    _uncertain_file(out)
    (out / "photos/uncertain-reviewed.csv").write_bytes("key,decision\ndisk:Фото.jpg,import\n".encode("cp1251"))
    assert run(out, "status") == 1
    assert "UTF-8" in capsys.readouterr().err


def _in_icloud_since(out, key):
    from ydisk.state import Ledger
    Ledger(out / "state.csv").record(key, "imported", "U")


def test_match_forgets_icloud_free_once_more_files_reached_icloud(out, monkeypatch, capsys):
    # Needed space leaves those files out, so comparing it with the old figure would hide what they took
    _prepare_match(out, monkeypatch)
    run(out, "match", "--icloud-free", "200G")
    _in_icloud_since(out, DOC.key)
    capsys.readouterr()
    run(out, "match")
    assert json.loads((out / "summary.json").read_text())["icloud_free"] is None
    assert "--icloud-free" in capsys.readouterr().out


def test_match_keeps_icloud_free_given_after_those_files_arrived(out, monkeypatch):
    _prepare_match(out, monkeypatch)
    _in_icloud_since(out, DOC.key)
    run(out, "match", "--icloud-free", "200G")
    run(out, "match")
    assert json.loads((out / "summary.json").read_text())["icloud_free"] == 200 * 10**9


def test_match_saves_which_uncertain_files_were_already_in_photos(out, monkeypatch):
    # One marked import and imported after this match still needs room from the free space measured now
    _prepare_match(out, monkeypatch)
    _in_icloud_since(out, CAMERA_NEW.key)
    run(out, "match")
    assert json.loads((out / "summary.json").read_text())["uncertain_in_photos"] == [CAMERA_NEW.key]


def test_match_forgets_icloud_free_once_a_copied_file_reached_photos_too(out, monkeypatch):
    # Its last status goes from copied to imported, but it took room again
    from ydisk.state import Ledger
    _prepare_match(out, monkeypatch)
    Ledger(out / "state.csv").record(CAMERA_NEW.key, "copied")
    run(out, "match", "--icloud-free", "200G")
    _in_icloud_since(out, CAMERA_NEW.key)
    run(out, "match")
    assert json.loads((out / "summary.json").read_text())["icloud_free"] is None


def test_match_forgets_icloud_free_saved_before_it_was_tracked(out, monkeypatch):
    _prepare_match(out, monkeypatch)
    (out / "summary.json").write_text(json.dumps({"icloud_free": 200 * 10**9}))
    _in_icloud_since(out, DOC.key)
    run(out, "match")
    assert json.loads((out / "summary.json").read_text())["icloud_free"] is None


def test_match_counts_a_file_copied_before_its_folder_became_a_camera_folder(out, monkeypatch):
    from ydisk.state import Ledger
    write_files_csv(out / "yandex/files.csv", [CAMERA_NEW])
    monkeypatch.setattr(library, "load_library", lambda: [])
    Ledger(out / "state.csv").record(CAMERA_NEW.key, "copied")
    run(out, "match")
    assert json.loads((out / "summary.json").read_text())["photos_new_bytes"] == CAMERA_NEW.size


def test_status_ignores_ledger_rows_for_files_no_longer_listed(out, capsys):
    from ydisk.state import Ledger
    write_files_csv(out / "yandex/files.csv", [DOC])
    ledger = Ledger(out / "state.csv")
    ledger.record(DOC.key, "copied")
    ledger.record("disk:deleted on Yandex.jpg", "failed", "HTTP 404")
    assert run(out, "status") == 0
    printed = capsys.readouterr().out
    assert "failed" not in printed and "Everything listed is now in iCloud" in printed


def test_status_does_not_count_an_uncertain_file_deleted_on_yandex_since_the_match(out, capsys):
    # review shows only listed files, so counting it would send the user to a review with nothing in it
    write_files_csv(out / "yandex/files.csv", [DOC])
    write_matches(out / "photos", [Match(CAMERA_SAME, "uncertain", "why")])
    Ledger(out / "state.csv").record(DOC.key, "copied")
    assert run(out, "status") == 0
    printed = capsys.readouterr().out
    assert "uncertain" not in printed and "Everything listed is now in iCloud" in printed


def test_match_counts_files_marked_import_as_needing_room(out, monkeypatch, capsys):
    write_files_csv(out / "yandex/files.csv", [CAMERA_NEW])
    monkeypatch.setattr(library, "load_library", lambda: [LibItem("L", CAMERA_NEW.capture, 1000, "F", "photo")])
    assert run(out, "match", "--icloud-free", "2000") == 0
    capsys.readouterr()
    write_decisions(out, {CAMERA_NEW.key: "import"})
    assert run(out, "match") == 0
    assert "does not fit" in capsys.readouterr().out


@pytest.mark.parametrize("command", ["photos", "drive"])
def test_limit_refuses_a_negative_number(out, tmp_path, command, capsys):
    # As a slice bound, --limit -5 (a typo for 5) meant all but the last 5 files
    with pytest.raises(SystemExit) as stopped:
        cli.main(["--out", str(out), "--env", str(tmp_path / "no.env"), command, "--apply", "--limit", "-5"])
    assert stopped.value.code == 2 and "0 or more" in capsys.readouterr().err


def _edit_on_yandex(out, monkeypatch, edited):
    monkeypatch.setattr(cli, "make_client", lambda env: FakeClient([edited]))
    assert run(out, "list") == 0


def test_a_photo_changed_after_it_was_imported_is_sent_to_match(out, monkeypatch, capsys):
    # The last match found it in Photos, but that was its old version; its new one is only on Yandex
    write_files_csv(out / "yandex/files.csv", [CAMERA_SAME])
    write_matches(out / "photos", [Match(CAMERA_SAME, "identical", "same size, time shifted +0 h")])
    Ledger(out / "state.csv").record(CAMERA_SAME.key, "imported", "UUID-1")
    edited = dataclasses.replace(CAMERA_SAME, md5="s2", size=1200)
    _edit_on_yandex(out, monkeypatch, edited)
    run(out, "status")
    printed = capsys.readouterr().out
    assert "Everything listed" not in printed and "1 camera files are new or changed since the last match" in printed
    write_matches(out / "photos", [Match(edited, "new", "")])  # match looks at it again
    run(out, "status")
    printed = capsys.readouterr().out
    assert "changed since the last match" not in printed and "1 items have not been brought over yet" in printed


def test_a_photo_changed_after_match_found_it_in_photos_is_sent_to_match(out, monkeypatch, capsys):
    # Never downloaded, so the ledger has no row for it; an edit can keep the size, but not the checksum
    write_files_csv(out / "yandex/files.csv", [CAMERA_SAME])
    write_matches(out / "photos", [Match(CAMERA_SAME, "identical", "same size, time shifted +0 h")])
    _edit_on_yandex(out, monkeypatch, dataclasses.replace(CAMERA_SAME, md5="s2"))
    run(out, "status")
    printed = capsys.readouterr().out
    assert "Everything listed" not in printed and "1 camera files are new or changed since the last match" in printed


def test_a_match_from_before_checksums_were_saved_shows_a_change_of_size(out, capsys):
    (out / "photos").mkdir(parents=True)
    with (out / "photos/matches.csv").open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["key", "status", "reason", "lib_uuid", "size", "capture"])
        writer.writerow([CAMERA_SAME.key, "identical", "same size, time shifted +0 h", "L", 1000, ""])
        writer.writerow([CAMERA_NEW.key, "identical", "same size, time shifted +0 h", "L2", 3000, ""])
    write_files_csv(out / "yandex/files.csv", [dataclasses.replace(CAMERA_SAME, md5="s2", size=1200), CAMERA_NEW])
    run(out, "status")
    assert "1 camera files are new or changed since the last match" in capsys.readouterr().out


def test_status_does_not_count_a_photo_changed_since_the_match_as_left_for_photos(out, capsys):
    # photos waits for the next match to look at it, so it is not among the items photos brings over
    write_files_csv(out / "yandex/files.csv", [dataclasses.replace(CAMERA_NEW, md5="n2")])
    write_matches(out / "photos", [Match(CAMERA_NEW, "new", "")])
    run(out, "status")
    assert "Photos: 0 items left" in capsys.readouterr().out


def test_match_leaves_out_of_the_space_needed_files_drive_will_not_copy(out, monkeypatch, tmp_path):
    # drive never overwrites: it lists them in conflicts.csv, until the file in their place is moved away
    monkeypatch.setattr(paths, "ICLOUD_DRIVE", tmp_path / "CloudDocs")
    _prepare_match(out, monkeypatch)
    ledger = Ledger(out / "state.csv")
    ledger.record(DOC.key, "changed")  # copied, then changed on Yandex
    ledger.record(DOC_COPY_OF_PHOTO.key, "conflict")
    for f in (DOC, DOC_COPY_OF_PHOTO):
        place = tmp_path / "CloudDocs/Yandex Disk" / f.local_path
        place.parent.mkdir(parents=True, exist_ok=True)
        place.write_bytes(b"older")
    assert run(out, "match", "--icloud-free", "1T") == 0
    summary = json.loads((out / "summary.json").read_text())
    assert summary["drive_bytes"] == 0 and summary["drive_held"] == [DOC.key, DOC_COPY_OF_PHOTO.key]
    (tmp_path / "CloudDocs/Yandex Disk" / DOC.local_path).unlink()
    assert run(out, "match", "--icloud-free", "1T") == 0
    summary = json.loads((out / "summary.json").read_text())
    assert summary["drive_bytes"] == DOC.size and summary["drive_held"] == [DOC_COPY_OF_PHOTO.key]


def test_match_keeps_a_drive_conflict_when_a_nonphoto_camera_file_changes(out, monkeypatch):
    archive = make_yfile(path="Фотокамера/notes.txt", md5="older", kind="other", capture=None)
    write_files_csv(out / "yandex/files.csv", [archive])
    place = paths.ICLOUD_DRIVE / paths.DRIVE_FOLDER / archive.local_path
    place.parent.mkdir(parents=True)
    place.write_bytes(b"different")
    monkeypatch.setattr(library, "load_library", lambda: [])
    client = SimpleNamespace(checksum=lambda f: f.md5, stop_downloads=lambda: None)
    monkeypatch.setattr(cli, "make_client", lambda env: client)
    assert run(out, "match", "--icloud-free", "1T") == 0
    assert run(out, "drive", "--apply") == 0

    write_files_csv(out / "yandex/files.csv", [dataclasses.replace(archive, md5="newer")])
    assert run(out, "match", "--icloud-free", "1T") == 0
    monkeypatch.setattr(drive_cmd, "_md5_of", lambda path: pytest.fail("iCloud file was hashed again"))
    assert run(out, "drive", "--apply") == 0
    assert Ledger(out / "state.csv").status(archive.key) == "conflict"
    with (out / "drive/conflicts.csv").open(encoding="utf-8") as stream:
        assert [row["key"] for row in csv.DictReader(stream)] == [archive.key]


def test_match_keeps_the_twin_already_in_photos(out, monkeypatch):
    # A run before the twin order changed imported the root copy; keeping the other would bring it again
    imported = make_yfile(path="Фотокамера/IMG_1.PNG", md5="M", size=700, capture=None)
    in_event = make_yfile(path="Фотокамера/Отпуск/Скрин.PNG", md5="M", size=700, capture=None)
    write_files_csv(out / "yandex/files.csv", [imported, in_event])
    Ledger(out / "state.csv").record(imported.key, "imported", "UUID-1")
    monkeypatch.setattr(library, "load_library", lambda: [LibItem("UUID-1", T, 700, "F", "photo", "IMG_1.PNG")])
    assert run(out, "match", "--icloud-free", "1T") == 0
    statuses = {r["key"]: r["status"] for r in csv.DictReader((out / "photos/matches.csv").open(encoding="utf-8"))}
    assert statuses == {imported.key: "identical", in_event.key: "duplicate-in-yandex"}
    assert json.loads((out / "summary.json").read_text())["photos_new_bytes"] == 0


def test_match_sends_a_photo_edited_on_yandex_after_its_import_to_review(out, monkeypatch, capsys):
    # The edit kept the size, so its own older version in Photos is at its time and size
    write_files_csv(out / "yandex/files.csv", [CAMERA_SAME])
    Ledger(out / "state.csv").record(CAMERA_SAME.key, "imported", "UUID-1")
    _edit_on_yandex(out, monkeypatch, dataclasses.replace(CAMERA_SAME, md5="s2"))
    monkeypatch.setattr(library, "load_library", lambda: [LibItem("UUID-1", T, 1000, "F", "photo")])
    assert run(out, "match", "--icloud-free", "1T") == 0
    statuses = {r["key"]: r["status"] for r in csv.DictReader((out / "photos/matches.csv").open(encoding="utf-8"))}
    assert statuses == {CAMERA_SAME.key: "uncertain"}
    capsys.readouterr()
    run(out, "status")
    assert "Everything listed" not in capsys.readouterr().out


def test_match_with_a_damaged_remembered_drive_folder_counts_every_file_left_to_copy(out, monkeypatch, tmp_path,
                                                                                    capsys):
    # Stopping would send people to drive --drive-folder, which may send them back here for the free
    # iCloud space. Without the folder, which files have another file in their place is unknown
    monkeypatch.setattr(paths, "ICLOUD_DRIVE", tmp_path / "CloudDocs")
    _prepare_match(out, monkeypatch)
    Ledger(out / "state.csv").record(DOC.key, "conflict")
    place = tmp_path / "CloudDocs/Yandex Disk" / DOC.local_path
    place.parent.mkdir(parents=True)
    place.write_bytes(b"other")
    (out / "drive").mkdir(parents=True)
    (out / "drive/folder.txt").write_text("", encoding="utf-8")  # left by a power loss
    assert run(out, "match", "--icloud-free", "1T") == 0
    assert str(out / "drive/folder.txt") in capsys.readouterr().err
    assert json.loads((out / "summary.json").read_text())["drive_bytes"] == DOC.size + DOC_COPY_OF_PHOTO.size


def test_a_match_that_stops_leaves_the_files_of_the_last_one_as_they_were(out, monkeypatch):
    # Else photos would import what the new one found, checking iCloud space with the last one's numbers
    _prepare_match(out, monkeypatch)
    assert run(out, "match", "--icloud-free", "1T") == 0
    before = (out / "photos/matches.csv").read_text(encoding="utf-8")
    monkeypatch.setattr(library, "load_library", lambda: [])  # CAMERA_SAME would be new now

    def no_access(*args):  # macOS may refuse Terminal access to iCloud Drive
        raise PermissionError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(cli, "space_to_copy", no_access)
    with pytest.raises(PermissionError):
        run(out, "match", "--icloud-free", "1T")
    assert (out / "photos/matches.csv").read_text(encoding="utf-8") == before


@pytest.mark.parametrize("matched, listed, size, changed", [
    ("n", "", 3000, False),  # Yandex sometimes lists a file without its checksum
    ("", "n", 3000, False),
    ("", "n", 1200, True),  # its size still shows a change
])
def test_a_checksum_missing_from_a_listing_is_no_change(out, capsys, matched, listed, size, changed):
    write_files_csv(out / "yandex/files.csv", [dataclasses.replace(CAMERA_NEW, md5=listed, size=size)])
    write_matches(out / "photos", [Match(dataclasses.replace(CAMERA_NEW, md5=matched), "new", "")])
    run(out, "status")
    assert ("changed since the last match" in capsys.readouterr().out) == changed


def _match_statuses(out):
    return {r["key"]: r["status"] for r in csv.DictReader((out / "photos/matches.csv").open(encoding="utf-8"))}


def test_match_keeps_sending_an_edited_photo_to_review_after_its_download_failed(out, monkeypatch):
    write_files_csv(out / "yandex/files.csv", [CAMERA_SAME])
    Ledger(out / "state.csv").record(CAMERA_SAME.key, "imported", "UUID-1")
    _edit_on_yandex(out, monkeypatch, dataclasses.replace(CAMERA_SAME, md5="s2"))
    monkeypatch.setattr(library, "load_library", lambda: [LibItem("UUID-1", T, 1000, "F", "photo")])
    assert run(out, "match", "--icloud-free", "1T") == 0
    Ledger(out / "state.csv").record(CAMERA_SAME.key, "failed", "HTTP 500")  # marked import, then this
    assert run(out, "match", "--icloud-free", "1T") == 0
    assert _match_statuses(out) == {CAMERA_SAME.key: "uncertain"}


@pytest.mark.parametrize("matches_after_the_edit", [1, 2])
def test_match_sends_a_photo_it_found_in_photos_then_edited_on_yandex_to_review(out, monkeypatch,
                                                                              matches_after_the_edit):
    # Never downloaded, so list had no ledger row to mark; the edit kept the size
    _prepare_match(out, monkeypatch)
    assert run(out, "match", "--icloud-free", "1T") == 0
    _edit_on_yandex(out, monkeypatch, dataclasses.replace(CAMERA_SAME, md5="s2"))
    for _ in range(matches_after_the_edit):
        assert run(out, "match", "--icloud-free", "1T") == 0
    assert _match_statuses(out) == {CAMERA_SAME.key: "uncertain"}


@pytest.mark.parametrize("name", ["Yandex.nosync", "Yandex Disk.NoSync"])
def test_a_drive_folder_icloud_never_uploads_is_refused(out, name, capsys):
    # iCloud Drive keeps a folder whose name ends in .nosync on this Mac only
    with pytest.raises(SystemExit):
        run(out, "drive", "--drive-folder", name)
    assert ".nosync" in capsys.readouterr().err


def test_ignore_leaves_camera_files_on_yandex_until_undone(out, capsys):
    write_files_csv(out / "yandex/files.csv", [CAMERA_NEW, CAMERA_SAME])
    write_matches(out / "photos", [Match(CAMERA_NEW, "new", ""), Match(CAMERA_SAME, "new", "")])
    # Pasted from state.csv, or with a slash in front, it is the same file
    assert run(out, "ignore", CAMERA_NEW.path, "/" + CAMERA_SAME.path) == 0
    assert choices.ignored(out) == {CAMERA_NEW.key, CAMERA_SAME.key}
    assert run(out, "status") == 0
    printed = capsys.readouterr().out
    assert "Photos: 0 items left" in printed and "except 2 files you chose to leave on Yandex Disk" in printed
    assert run(out, "ignore", "--undo", CAMERA_SAME.key) == 0
    assert choices.ignored(out) == {CAMERA_NEW.key}


def test_ignore_saves_nothing_if_one_path_is_wrong(out, capsys):
    write_files_csv(out / "yandex/files.csv", [CAMERA_NEW, CAMERA_SAME, DOC])
    Ledger(out / "state.csv").record(CAMERA_SAME.key, "imported", "UUID")
    for path, why in (("Фотокамера/missing.jpg", "not in the file list"), (DOC.path, "iCloud Drive"),
                      (CAMERA_SAME.path, "already in Photos")):
        assert run(out, "ignore", CAMERA_NEW.path, path) == 1
        assert why in capsys.readouterr().err
    assert choices.read_choices(out) == {}


STRAY = make_yfile(path="Фотокамера/scan.jpg", md5="z", size=100, capture=None)


def test_date_gives_a_photo_the_date_photos_shows(out, capsys):
    write_files_csv(out / "yandex/files.csv", [STRAY])
    assert run(out, "date", STRAY.path, "2005-03-13") == 0
    assert choices.given_dates(out) == {STRAY.key: datetime(2005, 3, 13, 12)}
    assert run(out, "status") == 0
    assert STRAY.shown_time == datetime(2005, 3, 13, 12)  # every command reads them first, photos among them
    assert run(out, "date", "--undo", STRAY.path) == 0
    assert choices.read_choices(out) == {}


def test_date_saves_nothing_without_a_date_it_can_take(out, capsys):
    write_files_csv(out / "yandex/files.csv", [STRAY])
    assert run(out, "date", STRAY.path, "13.03.2005") == 1
    assert "2005-03-13" in capsys.readouterr().err
    assert run(out, "date", STRAY.path) == 1
    assert run(out, "date", "Фотокамера/missing.jpg", "2005-03-13") == 1
    assert choices.read_choices(out) == {}



def test_ignore_takes_a_file_of_yandex_s_unlimited_area(out):
    # As state.csv writes its key; list finds none today, as the API doesn't open that area
    unlimited = make_yfile(area="photounlim", path="IMG_0001.JPG", md5="u", size=100)
    write_files_csv(out / "yandex/files.csv", [unlimited])
    write_matches(out / "photos", [Match(unlimited, "new", "")])
    assert run(out, "ignore", "photounlim:/IMG_0001.JPG") == 0
    assert choices.ignored(out) == {unlimited.key}


def test_ignore_counts_each_file_it_leaves_once(out, capsys):
    write_files_csv(out / "yandex/files.csv", [CAMERA_NEW])
    assert run(out, "ignore", CAMERA_NEW.path, "/" + CAMERA_NEW.path) == 0
    assert "1 files stay on Yandex Disk" in capsys.readouterr().out
    assert run(out, "ignore", CAMERA_NEW.path) == 0
    assert "already stay on Yandex Disk" in capsys.readouterr().out


def test_ignored_files_need_no_room_in_icloud(out, monkeypatch, capsys):
    # Left on Yandex so the rest fits: photos --apply would refuse to start for files it never imports
    write_files_csv(out / "yandex/files.csv", [CAMERA_NEW])
    monkeypatch.setattr(library, "load_library", lambda: [])
    assert run(out, "match", "--icloud-free", "2000") == 0
    assert "does not fit" in capsys.readouterr().out
    assert run(out, "ignore", CAMERA_NEW.path) == 0
    assert run(out, "match") == 0
    assert "does not fit" not in capsys.readouterr().out


def test_ignore_and_date_refuse_a_file_the_last_match_found_in_photos(out, capsys):
    # photos won't import it, so neither choice would change anything
    write_files_csv(out / "yandex/files.csv", [CAMERA_NEW, CAMERA_SAME])
    write_matches(out / "photos", [Match(CAMERA_NEW, "identical", "same name and size", "UUID"),
                                   Match(CAMERA_SAME, "duplicate-in-yandex", "same checksum as another Yandex file")])
    for args, why in ((("ignore", CAMERA_NEW.path), "already in Photos"),
                      (("date", CAMERA_NEW.path, "2005-03-13"), "already in Photos"),
                      (("ignore", CAMERA_SAME.path), "copy of another file on Yandex Disk")):
        assert run(out, *args) == 1
        assert why in capsys.readouterr().err
    assert choices.read_choices(out) == {}


def test_date_tells_what_imports_the_file(out, capsys):
    write_files_csv(out / "yandex/files.csv", [STRAY])
    assert run(out, "date", STRAY.path, "2005-03-13") == 0  # listed since the last match
    assert "Run ./ydisk match, then ./ydisk photos --apply" in capsys.readouterr().out
    write_matches(out / "photos", [Match(STRAY, "uncertain", "time shifted +0 h", "UUID")])
    assert run(out, "date", STRAY.path, "2005-03-13") == 0
    printed = capsys.readouterr().out
    assert "./ydisk review" in printed and "photos --apply to import it" not in printed


def test_date_leaves_an_ignored_file_ignored(out, capsys):
    # Else the photo left on Yandex on purpose would come back into Photos with no word
    write_files_csv(out / "yandex/files.csv", [STRAY])
    write_matches(out / "photos", [Match(STRAY, "new", "")])
    assert run(out, "ignore", STRAY.path) == 0
    assert run(out, "date", STRAY.path, "2005-03-13") == 1
    assert "./ydisk ignore --undo" in capsys.readouterr().err and choices.ignored(out) == {STRAY.key}


def test_status_counts_ignored_files_apart(out, capsys):
    # Not under their last status: a dateless count would contradict the end message
    write_files_csv(out / "yandex/files.csv", [STRAY])
    write_matches(out / "photos", [Match(STRAY, "new", "")])
    Ledger(out / "state.csv").record(STRAY.key, "dateless", "no date anywhere")
    assert run(out, "ignore", STRAY.path) == 0
    capsys.readouterr()
    assert run(out, "status") == 0
    printed = capsys.readouterr().out
    assert "      1  ignored" in printed and "1  dateless" not in printed


NOT_SYNCED = make_yfile(path="Projects/app.nosync/notes.txt", md5="m", size=10, kind="other", capture=None)


def test_ignore_takes_a_file_icloud_drive_wont_sync(out, capsys):
    # drive never copies one, so without this an account holding one is never done
    write_files_csv(out / "yandex/files.csv", [NOT_SYNCED])
    assert run(out, "ignore", NOT_SYNCED.path) == 0
    assert choices.ignored(out) == {NOT_SYNCED.key}
    assert "1 files stay on Yandex Disk" in capsys.readouterr().out


def test_status_counts_an_ignored_file_icloud_drive_wont_sync_as_left_by_choice(out, capsys):
    write_files_csv(out / "yandex/files.csv", [NOT_SYNCED])
    choices.write_choices(out, {NOT_SYNCED.key: choices.IGNORE})
    assert run(out, "status") == 0
    printed = capsys.readouterr().out
    assert "      1  ignored" in printed and "excluded" not in printed
    assert "Everything listed is now in iCloud, except 1 files you chose to leave on Yandex Disk" in printed
    with (out / "drive/not-uploaded.csv").open(encoding="utf-8") as stream:
        assert list(csv.DictReader(stream)) == []


def test_status_still_lists_leftover_copies_beside_an_ignored_file_icloud_drive_wont_sync(out, capsys):
    # An older ydisk copied such files, so a crash could leave a part copy in a folder holding no other
    thumbs = make_yfile(path="Old/Thumbs.db", md5="t", size=10, kind="other", capture=None)
    write_files_csv(out / "yandex/files.csv", [thumbs])
    choices.write_choices(out, {thumbs.key: choices.IGNORE})
    directory = paths.ICLOUD_DRIVE / paths.DRIVE_FOLDER / "Old"
    directory.mkdir(parents=True)
    (directory / ("." + "ef" * 16 + ".part")).write_bytes(b"partial")
    assert run(out, "status") == 0
    assert "1 possible incomplete copies" in capsys.readouterr().out


def test_date_refuses_a_file_icloud_drive_wont_sync(out, capsys):
    # Photos never gets it, so a date would change nothing
    write_files_csv(out / "yandex/files.csv", [NOT_SYNCED])
    assert run(out, "date", NOT_SYNCED.path, "2005-03-13") == 1
    assert "iCloud Drive" in capsys.readouterr().err and choices.read_choices(out) == {}
