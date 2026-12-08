"""The message every run ends with, so nobody deletes Yandex while files exist only there."""

import json
import os
from collections import Counter
from pathlib import Path

from ydisk.choices import CHOICES_CSV, ignored
from ydisk.inventory import YFile, read_files_csv
from ydisk.matching import REVIEW_STATUSES, read_decisions, read_matches, uncertain_rows
from ydisk.paths import drive_exclusion
from ydisk.space import human
from ydisk.state import DOWNLOAD_FAILED, Ledger

REMAINING_STATUSES = ("uncertain", "unplayable", "dateless", "failed", "conflict", "excluded")
UNLIMITED_JSON = "yandex/unlimited.json"


def _listed(out: Path) -> list[YFile]:
    files_csv = out / "yandex/files.csv"
    return read_files_csv(files_csv) if files_csv.exists() else []


def _changed_since_match(row: dict, f: YFile) -> bool:
    """Whether a camera file changed on Yandex after the match `row` is from. A verdict that Photos has
    it was about its old version, imported or not. Without both checksums, as in a row from before match
    saved them or a listing where Yandex left one out, only a change of size shows (see Ledger.mark_changed)."""
    if row.get("md5") and f.md5:
        return row["md5"] != f.md5
    return int(row["size"]) != f.size


def current_matches(out: Path, listed: list[YFile]) -> list[dict]:
    """The last match's rows, with the review applied, of only the files it still holds for. One about a
    file changed on Yandex since waits for the next match: its new version may be in Photos, or need
    review and room in iCloud. A row about a file no longer listed is kept, to show match is out of date."""
    by_key = {f.key: f for f in listed}
    return [row for row in read_matches(out) if not ((f := by_key.get(row["key"])) and _changed_since_match(row, f))]


def _current_matches(out: Path) -> tuple[list[YFile], dict[str, dict]]:
    """The listed files, and the last match's row per file that still holds (see current_matches)."""
    listed = _listed(out)
    return listed, {row["key"]: row for row in current_matches(out, listed)}


def awaits_review(row: dict, ledger: Ledger) -> bool:
    """Whether a match row is a camera photo that match skipped for review and Photos lacks; it stays only on
    Yandex whatever command ran. review shows these. One already imported is in Photos all the same: a video
    imported as an MP4 is smaller than its own copy. One changed on Yandex since is not, by the ledger (see
    Ledger.mark_changed), so its new version is reviewed."""
    return row["status"] in REVIEW_STATUSES and not ledger.in_photos(row["key"])


def review_rows(out: Path, ledger: Ledger) -> tuple[list[dict], list[dict]]:
    """The last match's rows of listed files that wait for review (see awaits_review), decided or not, so a
    decision can be changed, but not those left on Yandex by choice: the end message doesn't count them
    either. Split into the rows review shows, and those of files changed on Yandex since that match, which
    wait for the next one: a decision would be about the old version, and it drops it (see read_decisions)."""
    listed = {f.key: f for f in _listed(out)}
    chosen = ignored(out)
    shown, changed = [], []
    for row in uncertain_rows(out):
        if (f := listed.get(row["key"])) and row["key"] not in chosen and awaits_review(row, ledger):
            (changed if _changed_since_match(row, f) else shown).append(row)
    return shown, changed


def review_counts(rows: dict[str, dict], ledger: Ledger) -> Counter:
    """The rows that wait for review (see awaits_review), by status."""
    return Counter(row["status"] for row in rows.values() if awaits_review(row, ledger))


def _to_bring_over(listed: list[YFile], rows: dict[str, dict]) -> list[YFile]:
    """Listed files a command still handles: those for iCloud Drive, and camera files the last match
    found new. Of the other camera files Photos has some, the review marked some duplicates, and the
    rest match hasn't seen as they are now (see unmatched_count)."""
    return [f for f in listed if f.for_drive or rows.get(f.key, {}).get("status") == "new"]


def unmatched_count(listed: list[YFile], rows: dict[str, dict]) -> int:
    """Camera files listed after the last match, or changed on Yandex since. photos imports only what
    match found new, so running it again never brings them over; match has to look at them first."""
    return sum(1 for f in listed if not f.for_drive and f.key not in rows)


def _shown_status(ledger: Ledger, f: YFile) -> str | None:
    """The last status, as the end-of-run message counts it. A file with no date of its own whose download
    failed in the second pass counts as failed: no date was looked for, so the advice for a missing one
    would mislead. An unplayable video keeps its status: its advice names the command that tries it again.
    A file for iCloud Drive that iCloud excludes from sync counts as excluded, even one copied by an older ydisk."""
    if f.for_drive and drive_exclusion(f.local_path):
        return "excluded"
    status = ledger.status(f.key)
    if status == "excluded":  # this file may now go to Photos after its folder was marked as a camera folder
        return None
    return "failed" if status in ("undated", "dateless") and DOWNLOAD_FAILED in ledger.detail(f.key) else status


def listed_counts(bring_over: list[YFile], rows: dict[str, dict], ledger: Ledger) -> Counter:
    """What the end-of-run message counts. A ledger row can outlive what it is about: renaming a folder
    on Yandex gives its files new keys, and a file that failed may be found in Photos by a later match.
    Nothing retries either, so their old rows would warn forever."""
    shown = Counter(status for f in bring_over if (status := _shown_status(ledger, f)))
    return shown + review_counts(rows, ledger)


def save_unlimited_size(out: Path, size: int) -> None:
    """What Yandex's Unlimited area held when list ran. The API can't list that area, so without this the
    end message would call the move done while photos are still there."""
    path = out / UNLIMITED_JSON
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps({"photounlim_size": size}))
    os.replace(tmp, path)


def _unlimited_note(out: Path) -> str:
    """Nothing when the last list found the area empty, or was made by a ydisk that didn't save it."""
    path = out / UNLIMITED_JSON
    size = json.loads(path.read_text(encoding="utf-8"))["photounlim_size"] if path.exists() else 0
    if not size:
        return ""
    return (f"\nYandex also keeps {human(size)} of unlimited photo uploads, which ydisk can't list. Don't delete "
            f"the Yandex account until they are moved out and brought over (see \"Unlimited photo uploads\" "
            f"in the README).")


class SummaryError(Exception):
    pass


def load_summary(out: Path) -> dict:
    """What the last match saved, or nothing before the first. The README tells people to remove a
    camera folder from it by hand, so a mistake there is explained instead of stopping with a traceback."""
    path = out / "summary.json"
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))  # an editor may have saved it with a BOM
    except json.JSONDecodeError as e:
        raise SummaryError(f"{path} has a mistake ({e}). Fix it there, then run this again. A comma after "
                           f"the last item of a list is a common one.") from e


def with_review(summary: dict, out: Path, ledger: Ledger) -> dict:
    """The summary as of the last `match`, plus the files marked import since, which need iCloud space too,
    less the new ones left on Yandex by choice, which photos never imports. Like the rest of the summary they
    are counted as of that match: one imported since still needs room from the free space measured then. A
    summary from before match saved that goes by the ledger."""
    if not summary:
        return summary
    decisions, rows = read_decisions(out), uncertain_rows(out)
    saved = summary.get("uncertain_in_photos")
    in_photos = set(saved) if saved is not None else {row["key"] for row in rows if ledger.in_photos(row["key"])}
    marked = sum(int(row["size"]) for row in rows
                 if decisions.get(row["key"]) == "import" and row["key"] not in in_photos)
    chosen = ignored(out)  # one marked import is new by now too, so it comes off what was just added
    left = sum(int(row["size"]) for row in read_matches(out) if row["status"] == "new" and row["key"] in chosen
               and row["key"] not in in_photos and not ledger.in_photos(row["key"]))
    return {**summary, "photos_new_bytes": summary["photos_new_bytes"] + marked - left}


def pending_count(bring_over: list[YFile], ledger: Ledger) -> int:
    """Files not handled yet: new camera files not imported, and files for iCloud Drive not yet copied."""
    pending = 0
    for f in bring_over:
        if _shown_status(ledger, f) not in REMAINING_STATUSES:
            pending += not (ledger.done(f.key) if f.for_drive else ledger.in_photos(f.key))
    return pending


NOT_UPLOADED_CSV = "drive/not-uploaded.csv"


def _only_on_yandex(f: YFile, rows: dict[str, dict], ledger: Ledger) -> bool:
    """Whether an ignored file is only on Yandex Disk: a camera file Photos doesn't have, by the ledger or the
    last match, or a file iCloud Drive won't sync, even one an older ydisk copied."""
    if f.for_drive:
        return drive_exclusion(f.local_path) is not None
    return (not ledger.in_photos(f.key)
            and rows.get(f.key, {}).get("status") not in ("identical", "duplicate-in-yandex", "unreadable"))


def left_by_choice(out: Path, listed: list[YFile], rows: dict[str, dict], ledger: Ledger) -> set[str]:
    """Keys of the files `./ydisk ignore` left on Yandex Disk that are only there (see _only_on_yandex)."""
    chosen = ignored(out)
    return {f.key for f in listed if f.key in chosen and _only_on_yandex(f, rows, ledger)}


def end_of_run(out: Path, ledger: Ledger, not_uploaded: int | None = None, not_there: int = 0) -> str:
    """The message photos, drive and status end with. Only status reads what iCloud has uploaded (see
    drive_cmd.not_uploaded), and gives `not_uploaded` and `not_there`. Files left on Yandex by choice are
    named apart: no command brings them over, so counting them as to do would never end."""
    listed, rows = _current_matches(out)
    chosen = ignored(out)
    left = left_by_choice(out, listed, rows, ledger)
    listed = [f for f in listed if f.key not in chosen]
    keys = {f.key for f in listed}  # review shows listed files only, so a file deleted on Yandex isn't counted
    rows = {key: row for key, row in rows.items() if key in keys}
    bring_over = _to_bring_over(listed, rows)
    return final_message(listed_counts(bring_over, rows, ledger), out / "photos/uncertain.csv",
                         out / "drive/conflicts.csv", pending_count(bring_over, ledger), unmatched_count(listed, rows),
                         not_uploaded, not_there, out / NOT_UPLOADED_CSV, ignored=len(left),
                         choices_csv=out / CHOICES_CSV) + _unlimited_note(out)


def _all_done(counts: Counter, not_uploaded: int | None, not_there: int, uploads_csv: Path | None,
              ignored: int, choices_csv: Path | None) -> str:
    """A file copied to iCloud Drive is on this Mac, not yet in iCloud: only status checks it was uploaded."""
    left = []
    if ignored:
        left.append(f"{ignored} files you chose to leave on Yandex Disk ({choices_csv})")
    if not_there:
        left.append(f"{not_there} copied files status couldn't find where they were copied ({uploads_csv}): "
                    f"check that you moved or renamed them in iCloud Drive")
    done, after = "Everything listed is now in iCloud", ""
    if not_uploaded is None and (counts["copied"] or counts["exists"]):
        done = "Everything listed is copied"
        after = ", but iCloud may not have uploaded every file in iCloud Drive yet: ./ydisk status checks that"
    except_ = f", except {' and '.join(left)}" if left else ""
    return f"{done}{except_}{after}. Yandex Disk was not changed."


def final_message(counts: Counter, uncertain_csv: Path, conflicts_csv: Path | None = None, pending: int = 0,
                  unmatched: int = 0, not_uploaded: int | None = None, not_there: int = 0,
                  uploads_csv: Path | None = None, ignored: int = 0, choices_csv: Path | None = None) -> str:
    """`not_uploaded`, `not_there`: copied files status found iCloud lacks, or not where they were copied,
    both listed in `uploads_csv`. `not_uploaded` is None when nothing was checked. `ignored`: files left on
    Yandex Disk by choice, listed in `choices_csv`."""
    remaining = sum(counts[s] for s in REMAINING_STATUSES)
    if not remaining and not pending and not unmatched and not not_uploaded:
        return _all_done(counts, not_uploaded, not_there, uploads_csv, ignored, choices_csv)
    lines = []
    if unmatched:
        lines.append(f"{unmatched} camera files are new or changed since the last match. "
                     f"Run ./ydisk match, then ./ydisk photos --apply.")
    if pending:
        lines.append(f"{pending} items have not been brought over yet. Run the commands again to continue.")
    if not_uploaded:
        lines.append(f"{not_uploaded} files copied to iCloud Drive are not in iCloud yet ({uploads_csv}). Keep "
                     f"this Mac on and online until they upload. iCloud never uploads those listed as never uploaded "
                     f"by iCloud: copy such a file into iCloud Drive under another name if you need it.")
    if not_there:
        lines.append(f"{not_there} copied files are no longer where they were copied in iCloud Drive, so status "
                     f"couldn't check them ({uploads_csv}). Check that you moved or renamed them.")
    if remaining:
        parts = ", ".join(f"{s}: {counts[s]}" for s in REMAINING_STATUSES if counts[s])
        lines.append(f"{remaining} items are still only on Yandex Disk ({parts}).")
    if counts["uncertain"]:
        lines.append(f"Review them with ./ydisk review (they are listed in {uncertain_csv}).")
    if counts["unplayable"]:
        lines.append("Unplayable items are videos macOS can't play, so Photos won't take them; state.csv lists them, "
                     "with the error for any that could not be downloaded or converted.")
        lines.append("To import them as MP4, install ffmpeg (brew install ffmpeg) and run ./ydisk photos --apply --convert-videos.")
    if counts["dateless"]:
        lines.append("Dateless items have no date inside, in their folder's name, or on the photos next to them, so "
                     "Photos would show them under the import day; state.csv lists them. Give one the date Photos "
                     "should show with ./ydisk date PATH 2005-03-13, or put a year in their folder's name on Yandex "
                     "Disk (such as Пляж 2006), then run ./ydisk list, match and photos again. ./ydisk ignore PATH "
                     "leaves one on Yandex Disk.")
    if counts["failed"]:
        lines.append("Failed items are retried when you run the same command again.")
    if counts["conflict"] and conflicts_csv:
        lines.append(f"Files that differ from ones already in iCloud Drive are listed in {conflicts_csv}.")
    if counts["excluded"]:
        lines.append(f"iCloud Drive excludes Thumbs.db and paths with a name ending in .nosync. "
                     f"Run ./ydisk status to list these files in {uploads_csv}. Copy one you need into iCloud "
                     f"Drive under a name iCloud syncs; ./ydisk ignore PATH then leaves it on Yandex Disk.")
    if ignored:
        lines.append(f"{ignored} files you chose to leave on Yandex Disk are listed in {choices_csv}.")
    lines.append("Do not delete your Yandex Disk until you have reviewed them.")
    return "\n".join(lines)
