import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import make_jpeg
from ydisk import library
from ydisk.library import (ImportResult, LibItem, Taken, icloud_photos_on, import_files, show_in_photos, to_lib_item,
                           to_review_item, upload_backlog)


def fake_photo(**overrides):
    fields = dict(
        uuid="U",
        date=datetime(2021, 5, 14, 16, 40, 12, 425000, tzinfo=timezone(timedelta(hours=3))),
        original_filesize=3051234,
        original_filename="IMG_0001.HEIC",
        fingerprint="F",
        ismovie=False,
        shared=False,
        isreference=False,
        iscloudasset=True,
        incloud=True,
        location=(None, None),
        tzname=None,
    )
    fields.update(overrides)
    return SimpleNamespace(**fields)


def test_to_lib_item_uses_utc():
    assert to_lib_item(fake_photo()) == LibItem("U", datetime(2021, 5, 14, 13, 40, 12), 3051234, "F", "photo", "IMG_0001.HEIC",
                                               offset=3 * 3600)


def test_to_lib_item_marks_videos():
    assert to_lib_item(fake_photo(ismovie=True)).kind == "video"


def test_to_lib_item_skips_shared_and_undated():
    assert to_lib_item(fake_photo(shared=True)) is None
    assert to_lib_item(fake_photo(date=None)) is None


def test_upload_backlog_counts_cloud_assets_not_yet_uploaded():
    photos = [fake_photo(), fake_photo(incloud=False), fake_photo(iscloudasset=False, incloud=False)]
    assert upload_backlog(photos) == 1


def test_icloud_photos_on():
    assert icloud_photos_on([fake_photo(iscloudasset=False), fake_photo()])
    assert not icloud_photos_on([fake_photo(iscloudasset=False)])


def test_icloud_photos_cannot_be_told_from_an_empty_library():
    # A new Mac, or a library made to move everything into: nothing in it is an iCloud asset yet
    assert icloud_photos_on([]) is None


@pytest.mark.parametrize("last, expected", [
    ("/Volumes/Photos/Photos Library.photoslibrary", Path("/Volumes/Photos/Photos Library.photoslibrary")),
    (None, Path.home() / "Pictures"),  # Photos never opened: it makes the library there
])
def test_library_path_is_the_library_photos_opened_last(monkeypatch, last, expected):
    import osxphotos.utils

    monkeypatch.setattr(osxphotos.utils, "get_last_library_path", lambda: last)
    assert library.library_path() == expected


def _run_writing(records, returncode=0):
    calls = []

    def run(args, **kwargs):
        calls.append(args)
        report = Path(args[args.index("--report") + 1])
        report.write_text(json.dumps(records))
        return SimpleNamespace(returncode=returncode, stdout="", stderr="boom")

    return run, calls


def test_import_files_parses_report(tmp_path):
    a, b, c = tmp_path / "a.jpg", tmp_path / "b.jpg", tmp_path / "c.jpg"
    run, calls = _run_writing([
        {"filepath": str(a), "uuid": "UA", "imported": True, "error": False, "skipped": False, "duplicate_of": ""},
        {"filepath": str(b), "uuid": "", "imported": False, "error": False, "skipped": True, "duplicate_of": "UX"},
        {"filepath": str(c), "uuid": "", "imported": False, "error": True, "skipped": False, "duplicate_of": ""},
    ])
    result = import_files([a, b, c], tmp_path / "r.json", run=run)
    assert result == {a: ImportResult("imported", "UA"), b: ImportResult("duplicate", "UX"), c: ImportResult("error", "")}
    args = calls[0]
    assert args[:4] == [sys.executable, "-m", "ydisk.osxphotos_run", "import"] and "--skip-dups" in args
    assert "--album" not in args  # added afterwards, one call per album: see add_to_albums


def test_import_files_missing_row_is_error(tmp_path):
    a = tmp_path / "a.jpg"
    run, _ = _run_writing([])
    assert import_files([a], tmp_path / "r.json", run=run) == {a: ImportResult("error", "")}


def test_import_files_raises_on_failure(tmp_path):
    run, _ = _run_writing([], returncode=1)
    with pytest.raises(RuntimeError, match="boom"):
        import_files([tmp_path / "a.jpg"], tmp_path / "r.json", run=run)


def test_import_files_matches_absolute_report_paths(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "out/b/0").mkdir(parents=True)
    rel = Path("out/b/0/a.jpg")
    rel.write_bytes(b"x")
    calls = []

    def run(args, **kwargs):
        calls.append(args)
        Path(args[args.index("--report") + 1]).write_text(json.dumps([
            {"filepath": str(rel.resolve()), "uuid": "UA", "imported": True, "error": False, "skipped": False, "duplicate_of": ""}
        ]))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    assert import_files([rel], Path("out/r.json"), run=run) == {rel: ImportResult("imported", "UA")}
    assert str(rel.resolve()) in calls[0]


def test_confirmed_uuids_excludes_referenced_and_shared_items():
    from ydisk.library import confirmed_uuids
    photos = [SimpleNamespace(uuid="A", isreference=False, shared=False),
              SimpleNamespace(uuid="B", isreference=True, shared=False),
              SimpleNamespace(uuid="C", isreference=False, shared=True)]
    assert confirmed_uuids(photos) == {"A"}


def test_referenced_uuids_finds_items_photos_only_links_to(monkeypatch):
    import osxphotos
    photos = [SimpleNamespace(uuid="A", isreference=False), SimpleNamespace(uuid="B", isreference=True)]

    class PhotosDB:
        def photos(self, uuid):
            return [p for p in photos if p.uuid in uuid]

    monkeypatch.setattr(osxphotos, "PhotosDB", PhotosDB)
    assert library.referenced_uuids(["A", "B"]) == {"B"}


def test_to_lib_item_skips_items_stored_outside_the_library():
    # Its file is somewhere else and isn't in iCloud, so it doesn't count as having the photo
    assert to_lib_item(fake_photo(isreference=True)) is None


def test_upload_backlog_ignores_shared_album_items():
    # Shared-album items report incloud=False forever; they are not waiting to upload
    photos = [fake_photo(shared=True, incloud=False), fake_photo(incloud=False)]
    assert upload_backlog(photos) == 1


def test_open_photos_launches_app_and_waits():
    from ydisk.library import open_photos
    calls = []
    open_photos(run=lambda args, **kw: calls.append(args) or SimpleNamespace(returncode=0))
    assert calls[0] == ["open", "-g", "-a", "Photos"] and calls[1][0] == "osascript"


def test_open_photos_gives_up_quickly_on_a_hung_photos():
    # AppleScript's default two-minute wait per attempt would stall for 24 minutes
    from ydisk.library import open_photos
    calls = []
    with pytest.raises(RuntimeError, match="did not respond"):
        open_photos(run=lambda args, **kw: calls.append(args) or SimpleNamespace(returncode=1), sleep=lambda s: None)
    assert "with timeout of 20 seconds" in " ".join(calls[1])


def test_osxphotos_runs_without_photoscript_killing_photos(monkeypatch):
    # On a timed-out call photoscript kills Photos and relaunches it from AppleScript, and the
    # relaunched Photos gets stuck before loading its library: one slow moment stopped whole runs
    import osxphotos.__main__
    from photoscript.script_loader import RUNSCRIPT_CONFIG
    from ydisk import osxphotos_run
    seen = []
    monkeypatch.setitem(RUNSCRIPT_CONFIG, "retry_enabled", True)
    monkeypatch.setattr(osxphotos.__main__, "cli_main", lambda: seen.append(RUNSCRIPT_CONFIG["retry_enabled"]) or 0)
    assert osxphotos_run.main() == 0 and seen == [False]


def test_add_to_albums_adds_all_photos_in_one_call_per_album():
    calls = []
    library.add_to_albums(["U1", "U2"], "DSLR/2011 Туман", add=lambda name, uuids: calls.append((name, uuids)))
    assert calls == [("From Yandex Disk", ["U1", "U2"]), ("DSLR/2011 Туман", ["U1", "U2"])]
    assert library._album_changes == 2


def test_add_to_albums_failure_says_photos_did_not_respond():
    def broken(name, uuids):
        raise Exception("Photos got an error: AppleEvent timed out. (-1712)")
    with pytest.raises(RuntimeError, match="did not respond"):
        library.add_to_albums(["U1"], add=broken)


def _photos_app(quits=True):
    """Fake subprocess.run for Photos: osascript answers, Photos exits once asked to quit."""
    calls, state = [], {"running": True}

    def run(args, **kwargs):
        calls.append(args)
        if args[0] == "pgrep":
            return SimpleNamespace(returncode=0 if state["running"] else 1)
        if "quit" in " ".join(args):
            state["running"] = not quits
            return SimpleNamespace(returncode=0 if quits else 1)
        return SimpleNamespace(returncode=0)

    return run, calls


def test_photos_is_restarted_after_many_album_changes(monkeypatch):
    # Each album change leaves a thread stuck in Photos while it can't draw (screen off); at about
    # 64 Photos stops answering, and quitting it frees them
    monkeypatch.setattr(library, "_album_changes", library.ALBUM_CHANGES_PER_LAUNCH)
    run, calls = _photos_app()
    library.open_photos(run=run, sleep=lambda s: None)
    quit_at = next(n for n, c in enumerate(calls) if "quit" in " ".join(c))
    assert quit_at < calls.index(["open", "-g", "-a", "Photos"]) and library._album_changes == 0


def test_photos_is_not_restarted_below_the_limit(monkeypatch):
    monkeypatch.setattr(library, "_album_changes", library.ALBUM_CHANGES_PER_LAUNCH - 1)
    run, calls = _photos_app()
    library.open_photos(run=run, sleep=lambda s: None)
    assert not any("quit" in " ".join(c) for c in calls)


def test_restart_stops_the_run_when_photos_will_not_quit(monkeypatch):
    monkeypatch.setattr(library, "_album_changes", library.ALBUM_CHANGES_PER_LAUNCH)
    run, _ = _photos_app(quits=False)
    with pytest.raises(RuntimeError, match="did not respond"):
        library.open_photos(run=run, sleep=lambda s: None)


def test_playable_rejects_a_file_macos_cannot_decode(tmp_path):
    (tmp_path / "x.avi").write_bytes(b"RIFF\x00\x00\x00\x00AVI not really a video")
    assert library.playable(tmp_path / "x.avi") is False


def test_has_capture_date_reads_the_cameras_exif_date(tmp_path):
    shot = make_jpeg(tmp_path / "IMG_4076.JPG", {"DateTimeOriginal": "2016:11:05 10:26:51"})
    assert library.has_capture_date(shot) is True


def test_has_capture_date_is_false_for_a_stitched_panorama(tmp_path):
    # Stitching software writes no date, so Photos would date the panorama by the download
    assert library.has_capture_date(make_jpeg(tmp_path / "IMG_4076-IMG_4078.jpg")) is False


def test_has_capture_date_is_false_for_a_file_it_cannot_read(tmp_path):
    (tmp_path / "x.avi").write_bytes(b"RIFF\x00\x00\x00\x00AVI not really a video")
    assert library.has_capture_date(tmp_path / "x.avi") is False


def _review_photo(**overrides):
    return fake_photo(path=None, path_derivatives=[], **overrides)


def test_review_item_shows_the_date_as_photos_does(tmp_path):
    # 2:00 at UTC+3 is still the day before in UTC, which is how the reports store it
    taken = datetime(2007, 7, 20, 2, 0, 0, tzinfo=timezone(timedelta(hours=3)))
    item = to_review_item(_review_photo(date=taken))
    assert item.shown == "2007-07-20 02:00:00"


def test_review_item_has_no_paths_for_a_photo_only_in_icloud():
    item = to_review_item(_review_photo())
    assert (item.thumbnail, item.original, item.name, item.size) == (None, None, "IMG_0001.HEIC", 3051234)


def test_review_item_takes_the_largest_picture_that_exists(tmp_path):
    (tmp_path / "small.jpeg").touch()
    (tmp_path / "frame.mov").touch()
    photo = fake_photo(path=None, path_derivatives=[str(tmp_path / "gone.jpeg"), str(tmp_path / "frame.mov"),
                                                    str(tmp_path / "small.jpeg")])
    assert to_review_item(photo).thumbnail == tmp_path / "small.jpeg"


def test_review_item_ignores_an_original_that_is_not_on_this_mac(tmp_path):
    (tmp_path / "here.jpg").touch()
    assert to_review_item(fake_photo(path=str(tmp_path / "gone.jpg"), path_derivatives=[])).original is None
    assert to_review_item(fake_photo(path=str(tmp_path / "here.jpg"), path_derivatives=[])).original == tmp_path / "here.jpg"


def test_show_in_photos_opens_photos_before_asking_it_for_the_item():
    calls = []

    def run(args, **kwargs):
        calls.append(args)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    show_in_photos("ABC-123", run=run)
    assert calls[0][:2] == ["open", "-g"]
    assert any("ABC-123/L0/001" in part for part in calls[-1])


def test_show_in_photos_reports_a_refusal():
    def run(args, **kwargs):
        failed = args[0] == "osascript" and any("spotlight" in part for part in args)
        return SimpleNamespace(returncode=1 if failed else 0, stdout="", stderr="no such item")

    with pytest.raises(RuntimeError, match="no such item"):
        show_in_photos("ABC-123", run=run)


def test_to_lib_item_keeps_the_zone_of_an_item_with_a_location():
    # Photos took that zone from where it was taken; one without a location may only have this Mac's zone
    assert to_lib_item(fake_photo(location=(55.75, 37.62), tzname="Europe/Moscow")).located_offset == 3 * 3600
    assert to_lib_item(fake_photo(tzname="Europe/Moscow")).located_offset is None


def test_to_lib_item_ignores_the_zone_of_an_item_photos_has_none_for():
    # In real runs such items, located or not, had no zone name, and their offset read as UTC
    utc = datetime(2016, 8, 19, 13, 40, 12, tzinfo=timezone.utc)
    assert to_lib_item(fake_photo(date=utc, location=(55.75, 37.62), tzname=None)).located_offset is None


def test_read_taken_gives_the_local_time_and_its_zone(tmp_path):
    shot = make_jpeg(tmp_path / "a.jpg", {"DateTimeOriginal": "2012:11:14 02:20:42", "OffsetTimeOriginal": "+04:00"})
    assert library.read_taken(shot) == Taken(datetime(2012, 11, 14, 2, 20, 42), 4 * 3600, located=False)


def test_read_taken_takes_the_zone_from_the_gps_time(tmp_path):
    # An old iPhone wrote no zone, but its GPS time is UTC, give or take a little
    shot = make_jpeg(tmp_path / "a.jpg", {"DateTimeOriginal": "2012:11:14 02:20:42"},
                     {"DateStamp": "2012:11:13", "TimeStamp": "22:19:58.25"})
    assert library.read_taken(shot) == Taken(datetime(2012, 11, 14, 2, 20, 42), 4 * 3600, located=False)


def test_read_taken_of_a_photo_with_no_zone(tmp_path):
    assert library.read_taken(make_jpeg(tmp_path / "a.jpg", {"DateTimeOriginal": "2012:11:14 02:20:42"})) == Taken(
        datetime(2012, 11, 14, 2, 20, 42), None, located=False)
    # A GPS time from a stale fix, far from any time zone's step, says nothing
    stale = make_jpeg(tmp_path / "b.jpg", {"DateTimeOriginal": "2012:11:14 02:20:42"},
                      {"DateStamp": "2012:11:13", "TimeStamp": "21:57:10.00"})
    assert library.read_taken(stale).offset is None
    assert library.read_taken(make_jpeg(tmp_path / "c.jpg")) == Taken(None, None, located=False)
    (tmp_path / "x.avi").write_bytes(b"RIFF\x00\x00\x00\x00AVI not really a video")
    assert library.read_taken(tmp_path / "x.avi") == Taken(None, None, located=False)


def test_read_taken_knows_a_photo_photos_places_by_its_location(tmp_path):
    # With coordinates but no GPS time or zone, as some cameras and edited copies write: Photos takes
    # the zone from where it was taken, so it isn't one placed in this Mac's zone
    shot = make_jpeg(tmp_path / "a.jpg", {"DateTimeOriginal": "2012:11:14 02:20:42"},
                     {"Latitude": 55.75, "LatitudeRef": "N", "Longitude": 37.62, "LongitudeRef": "E"})
    assert library.read_taken(shot) == Taken(datetime(2012, 11, 14, 2, 20, 42), None, located=True)


def test_to_lib_item_keeps_every_items_offset():
    # So a photo moved to its zone with timewarp since is known to be: located or not, with a zone name or not
    assert to_lib_item(fake_photo()).offset == 3 * 3600
