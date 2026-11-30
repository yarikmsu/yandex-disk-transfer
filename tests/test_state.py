import threading
from collections import Counter
from pathlib import Path

import pytest

from ydisk.report import final_message
from ydisk.state import Ledger


def test_threads_starting_a_new_ledger_write_one_header(tmp_path):
    # drive records from six download threads; a second header would read back as a row
    both_checked = threading.Barrier(2, timeout=0.5)

    class CheckedTogether(type(tmp_path)):
        def exists(self, **kwargs):
            answer = super().exists(**kwargs)
            try:
                both_checked.wait()  # neither thread writes until both have looked
            except threading.BrokenBarrierError:
                pass
            return answer

    ledger = Ledger(CheckedTogether(tmp_path / "s.csv"))
    both_checked.reset()
    threads = [threading.Thread(target=ledger.record, args=(f"disk:{n}", "copied")) for n in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert (tmp_path / "s.csv").read_text().count("key,status") == 1


def test_ledger_last_row_wins_and_survives_reload(tmp_path):
    ledger = Ledger(tmp_path / "s.csv")
    ledger.record("disk:a", "failed", "timeout")
    ledger.record("disk:a", "imported", "UUID")
    reloaded = Ledger(tmp_path / "s.csv")
    assert reloaded.status("disk:a") == "imported" and reloaded.done("disk:a")


def test_ledger_unknown_and_failed_are_not_done(tmp_path):
    ledger = Ledger(tmp_path / "s.csv")
    ledger.record("disk:a", "failed")
    assert not ledger.done("disk:a") and ledger.status("disk:b") is None and not ledger.done("disk:b")


def test_ledger_counts_last_status_per_key(tmp_path):
    ledger = Ledger(tmp_path / "s.csv")
    for key, status in [("a", "failed"), ("a", "imported"), ("b", "identical"), ("c", "failed")]:
        ledger.record(key, status)
    assert ledger.counts() == Counter(imported=1, identical=1, failed=1)


def test_ledger_counts_only_the_keys_asked_about(tmp_path):
    ledger = Ledger(tmp_path / "s.csv")
    ledger.record("a", "failed")
    ledger.record("b", "imported")
    assert ledger.counts({"b", "never recorded"}) == Counter(imported=1)


def test_a_copy_in_icloud_drive_is_done_but_not_in_photos(tmp_path):
    ledger = Ledger(tmp_path / "s.csv")
    ledger.record("a", "copied")
    ledger.record("b", "imported")
    assert ledger.done("a") and not ledger.in_photos("a") and ledger.in_photos("b")


def test_arrived_grows_when_a_file_in_icloud_drive_reaches_photos_too(tmp_path):
    # Its folder became a camera folder: it now takes room twice
    ledger = Ledger(tmp_path / "s.csv")
    ledger.record("disk:DSLR/a.jpg", "copied")
    ledger.record("disk:DSLR/a.jpg", "imported", "U")
    assert ledger.arrived() == 2 and Ledger(tmp_path / "s.csv").arrived() == 2


def test_arrived_never_drops_when_a_file_that_arrived_fails_later(tmp_path):
    ledger = Ledger(tmp_path / "s.csv")
    ledger.record("disk:DSLR/a.jpg", "copied")
    ledger.record("disk:DSLR/a.jpg", "failed", "checksum")
    ledger.record("disk:Фотокамера/b.jpg", "imported", "U")
    assert ledger.arrived() == 2


def test_arrived_counts_a_photo_once_when_it_reaches_its_albums(tmp_path):
    ledger = Ledger(tmp_path / "s.csv")
    ledger.record("disk:Фотокамера/b.jpg", "unfiled", "U")
    ledger.record("disk:Фотокамера/b.jpg", "imported", "U")
    assert ledger.arrived() == 1


def _cut_off_by_a_power_loss(path):
    # The Mac lost power while the second row was being written
    path.write_bytes(b"key,status,detail,time\r\ndisk:a,importing,,2026-11-26T10:00:00\r\ndisk:a,unfiled,UUI")


def test_a_row_cut_off_by_a_power_loss_is_ignored(tmp_path):
    _cut_off_by_a_power_loss(tmp_path / "s.csv")
    ledger = Ledger(tmp_path / "s.csv")
    assert ledger.status("disk:a") == "importing" and ledger.detail("disk:a") == ""


def test_the_row_after_a_cut_off_one_is_kept(tmp_path):
    _cut_off_by_a_power_loss(tmp_path / "s.csv")
    Ledger(tmp_path / "s.csv").record("disk:b", "imported", "U")
    reloaded = Ledger(tmp_path / "s.csv")
    assert reloaded.status("disk:b") == "imported" and reloaded.status("disk:a") == "importing"


HEADER_AND_A_ROW = b"key,status,detail,time\r\ndisk:a,importing,,2026-11-26T10:00:00\r\n"


@pytest.mark.parametrize("cut_off", [
    b'"disk:Trip, 20',  # inside the quotes around a key with a comma
    b'disk:b,failed,"HTTP 500\r\nInternal',  # inside an error message of several lines
    b'disk:b,failed,"HTTP 500: line one\n',  # just after a line break in one: it ends with a newline too
    "disk:Фото".encode()[:-1],  # inside a letter
], ids=["in quotes", "in a detail of several lines", "after a line break in a detail", "in a letter"])
def test_the_rows_after_one_cut_off_anywhere_are_kept(tmp_path, cut_off):
    (tmp_path / "s.csv").write_bytes(HEADER_AND_A_ROW + cut_off)
    Ledger(tmp_path / "s.csv").record("disk:c", "imported", "U")
    Ledger(tmp_path / "s.csv").record("disk:d", "copied")
    reloaded = Ledger(tmp_path / "s.csv")
    assert [reloaded.status(k) for k in ("disk:a", "disk:c", "disk:d")] == ["importing", "imported", "copied"]


@pytest.mark.parametrize("left", [b"", b"key,sta"], ids=["empty", "header cut off"])
def test_a_ledger_cut_off_before_its_first_row_starts_again(tmp_path, left):
    # Created, then the power went off before its first row reached the disk
    (tmp_path / "s.csv").write_bytes(left)
    Ledger(tmp_path / "s.csv").record("disk:a", "copied")
    Ledger(tmp_path / "s.csv").record("disk:b", "imported", "U")
    reloaded = Ledger(tmp_path / "s.csv")
    assert reloaded.status("disk:a") == "copied" and reloaded.status("disk:b") == "imported"


def test_reading_a_cut_off_ledger_leaves_the_file_as_it_is(tmp_path):
    # status only reads; the cut-off row is cut away only when a row follows it
    (tmp_path / "s.csv").write_bytes(HEADER_AND_A_ROW + b'"disk:Trip, 20')
    Ledger(tmp_path / "s.csv")
    assert (tmp_path / "s.csv").read_bytes() == HEADER_AND_A_ROW + b'"disk:Trip, 20'


def test_ledger_keeps_commas_and_cyrillic(tmp_path):
    Ledger(tmp_path / "s.csv").record("disk:Документы/a, b.pdf", "copied")
    assert Ledger(tmp_path / "s.csv").done("disk:Документы/a, b.pdf")


def test_final_message_warns_when_items_remain():
    message = final_message(Counter(imported=5, uncertain=3, failed=2), Path("out/photos/uncertain.csv"))
    assert message == (
        "5 items are still only on Yandex Disk (uncertain: 3, failed: 2).\n"
        "Review them with ./ydisk review (they are listed in out/photos/uncertain.csv).\n"
        "Failed items are retried when you run the same command again.\n"
        "Do not delete your Yandex Disk until you have reviewed them."
    )


def test_final_message_all_done():
    assert final_message(Counter(imported=5, identical=2), Path("x")) == (
        "Everything listed is now in iCloud. Yandex Disk was not changed."
    )


def test_final_message_counts_conflicts():
    message = final_message(Counter(conflict=2), Path("out/photos/uncertain.csv"))
    assert message.startswith("2 items are still only on Yandex Disk") and "conflict: 2" in message


def test_final_message_never_claims_done_while_items_are_pending():
    message = final_message(Counter(imported=1), Path("out/photos/uncertain.csv"), pending=3)
    assert "Everything" not in message
    assert "3 items have not been brought over yet" in message and "Do not delete your Yandex Disk" in message


def test_final_message_points_failed_items_to_rerun():
    message = final_message(Counter(failed=2), Path("out/photos/uncertain.csv"))
    assert "Review them in" not in message and "run the same command again" in message


def test_final_message_explains_dateless_photos():
    message = final_message(Counter(imported=1, dateless=2), Path("out/photos/uncertain.csv"))
    assert message.startswith("2 items are still only on Yandex Disk (dateless: 2).")
    assert "year" in message and "retried" not in message and "Review them in" not in message


def test_final_message_explains_unplayable_videos():
    message = final_message(Counter(imported=1, unplayable=2), Path("out/photos/uncertain.csv"))
    assert message.startswith("2 items are still only on Yandex Disk (unplayable: 2).")
    assert "macOS can't play" in message and "Review them in" not in message and "retried" not in message
    assert "brew install ffmpeg" in message and "--convert-videos" in message


def test_a_done_file_with_another_checksum_now_is_marked_changed(tmp_path):
    # What iCloud has is the older version, so it must no longer count as done
    ledger = Ledger(tmp_path / "s.csv")
    ledger.record("disk:a.pdf", "copied")
    ledger.record("disk:b.jpg", "imported", "UUID-b")
    assert ledger.mark_changed({"disk:a.pdf": "old", "disk:b.jpg": "b"}, {"disk:a.pdf": "new", "disk:b.jpg": "b"}) == ["disk:a.pdf"]
    reread = Ledger(tmp_path / "s.csv")
    assert reread.status("disk:a.pdf") == "changed" and not reread.done("disk:a.pdf") and reread.done("disk:b.jpg")


def test_only_done_files_with_both_checksums_known_are_marked_changed(tmp_path):
    ledger = Ledger(tmp_path / "s.csv")
    for key in ("disk:no-old.pdf", "disk:no-new.pdf"):
        ledger.record(key, "copied")
    ledger.record("disk:failed.pdf", "failed", "x")  # retried anyway, with the new checksum
    before = {"disk:no-new.pdf": "old", "disk:failed.pdf": "old", "disk:no-old.pdf": ""}
    after = {"disk:no-old.pdf": "new", "disk:no-new.pdf": "", "disk:failed.pdf": "new", "disk:not-listed.pdf": "x"}
    assert ledger.mark_changed(before, after) == []


def test_a_changed_file_brought_over_again_is_a_new_arrival(tmp_path):
    # Else a free iCloud space measured before its new version took room would still pass for current
    ledger = Ledger(tmp_path / "s.csv")
    ledger.record("disk:a.mov", "imported", "UUID-a")
    ledger.mark_changed({"disk:a.mov": "old"}, {"disk:a.mov": "new"})
    ledger.record("disk:a.mov", "imported", "UUID-a2")
    assert ledger.arrived() == 2 and Ledger(tmp_path / "s.csv").arrived() == 2


def test_an_edit_is_remembered_until_its_new_version_is_in_photos(tmp_path):
    # A download of the new version that failed must not let the older one in Photos pass for it
    ledger = Ledger(tmp_path / "s.csv")
    ledger.record("disk:a.jpg", "imported", "UUID-a")
    ledger.mark_changed({"disk:a.jpg": "old"}, {"disk:a.jpg": "new"})
    ledger.record("disk:a.jpg", "failed", "HTTP 500")
    assert ledger.edited("disk:a.jpg") and Ledger(tmp_path / "s.csv").edited("disk:a.jpg")
    ledger.record("disk:a.jpg", "imported", "UUID-a2")
    assert not ledger.edited("disk:a.jpg") and not ledger.edited("disk:other.jpg")


def test_final_message_never_claims_done_while_icloud_drive_has_files_not_uploaded():
    message = final_message(Counter(copied=3), Path("out/photos/uncertain.csv"), not_uploaded=2,
                            uploads_csv=Path("out/drive/not-uploaded.csv"))
    assert "Everything" not in message and "Do not delete your Yandex Disk" in message
    assert "2 files copied to iCloud Drive are not in iCloud yet (out/drive/not-uploaded.csv)" in message


def test_final_message_leaves_it_to_status_to_say_icloud_drive_files_are_in_icloud():
    # Copied into iCloud Drive on this Mac is not uploaded yet; only status reads iCloud's upload flags
    assert final_message(Counter(copied=3, imported=1), Path("x")) == (
        "Everything listed is copied, but iCloud may not have uploaded every file in iCloud Drive yet: "
        "./ydisk status checks that. Yandex Disk was not changed.")
    assert final_message(Counter(copied=3), Path("x"), not_uploaded=0) == (
        "Everything listed is now in iCloud. Yandex Disk was not changed.")


def test_final_message_names_copied_files_status_could_not_find():
    # Moved or renamed in iCloud Drive, as people do, or copied into a folder given before
    listed = Path("out/drive/not-uploaded.csv")
    assert final_message(Counter(copied=3), Path("x"), not_uploaded=0, not_there=1, uploads_csv=listed) == (
        "Everything listed is now in iCloud, except 1 copied files status couldn't find where they were copied "
        "(out/drive/not-uploaded.csv): check that you moved or renamed them in iCloud Drive. "
        "Yandex Disk was not changed.")
    message = final_message(Counter(copied=3, failed=1), Path("x"), not_uploaded=0, not_there=2, uploads_csv=listed)
    assert ("2 copied files are no longer where they were copied in iCloud Drive, so status couldn't check them "
            "(out/drive/not-uploaded.csv). Check that you moved or renamed them.") in message


def test_final_message_names_files_left_on_yandex_by_choice():
    message = final_message(Counter(imported=1), Path("x"), ignored=3, choices_csv=Path("out/photos/choices.csv"))
    assert message == ("Everything listed is now in iCloud, except 3 files you chose to leave on Yandex Disk "
                       "(out/photos/choices.csv). Yandex Disk was not changed.")


def test_final_message_tells_how_to_date_a_dateless_photo():
    message = final_message(Counter(dateless=1), Path("x"))
    assert "./ydisk date" in message and "./ydisk ignore" in message


def test_final_message_names_files_left_by_choice_beside_copies_unchecked_or_not_found():
    # Both kinds of exception in one sentence, whichever command printed it
    choices_csv, uploads_csv = Path("out/photos/choices.csv"), Path("out/drive/not-uploaded.csv")
    assert final_message(Counter(copied=2), Path("x"), ignored=3, choices_csv=choices_csv) == (
        "Everything listed is copied, except 3 files you chose to leave on Yandex Disk (out/photos/choices.csv), "
        "but iCloud may not have uploaded every file in iCloud Drive yet: ./ydisk status checks that. "
        "Yandex Disk was not changed.")
    assert final_message(Counter(copied=2), Path("x"), not_uploaded=0, not_there=1, uploads_csv=uploads_csv,
                         ignored=3, choices_csv=choices_csv) == (
        "Everything listed is now in iCloud, except 3 files you chose to leave on Yandex Disk (out/photos/choices.csv) "
        "and 1 copied files status couldn't find where they were copied (out/drive/not-uploaded.csv): check that you "
        "moved or renamed them in iCloud Drive. Yandex Disk was not changed.")
