# Yandex Disk to iCloud

Moves a Yandex Disk account to Apple's iCloud on a Mac:

- camera photos and videos (the `Фотокамера` folder) go into the **iCloud Photos
  gallery**, skipping everything the gallery already has;
- every other folder goes to **iCloud Drive** as files, in `iCloud Drive/Yandex Disk/`,
  with the same folder layout, and so do the files in camera folders that Photos can't take,
  such as archives and Photoshop files.

Nothing on Yandex Disk is ever changed or deleted, and nothing already in Photos or
iCloud Drive is overwritten. Each step writes CSV reports to `out/` and does a dry run
until you add `--apply`.

The project follows the layout of
[yandex-music-transfer](https://github.com/yarikmsu/yandex-music-transfer): small
steps, a report to review between them, and nothing changed until you ask.

## Why it works this way

- **Photos.app, not icloud.com.** Photos imported into Photos.app on a Mac with iCloud
  Photos turned on sync to every device. Photos also stores a fingerprint for every
  item, even ones kept only in iCloud, so the tool can check for duplicates against
  your whole library before importing anything.
- **Yandex renames camera uploads** to their capture time (`2019-05-28 14-33-21.JPG`), so
  file names can't be compared with the iPhone's `IMG_1234.HEIC`. The tool compares
  capture time and exact byte size instead.
- **Yandex's capture times are often off by whole hours.** It converts them to UTC as if
  every photo were taken in Moscow, so a photo taken elsewhere can appear several hours away
  from the same photo in your library, plus a half or quarter hour in places such as India or
  Nepal. Exact size plus a whole-hour shift usually counts as the same photo. For shifted RAW
  files or half- and quarter-hour offsets, the fingerprint check after download decides.
  In a real test this found 85% of the camera files already in iCloud, against 56% when
  matching times exactly. See [docs/spike-findings.md](docs/spike-findings.md).
- **Original dates are kept for files without one inside.** Screenshots and copies saved
  by editing apps carry no capture date, and Photos then dates them by the file itself:
  the download time. Before importing, the tool sets each file's date to the capture time
  in its name (Yandex's `2019-05-28 14-33-21`, Dropbox's `2019-05-28 14.33.21` or an Android
  camera's `IMG_20190528_143321`), or else Yandex's capture time, read as Moscow time. An
  old camera's AVI video keeps its capture time in a part of the file neither Yandex nor
  Photos reads, so the tool reads it there. A file with no date anywhere, such as a panorama
  stitched from `IMG_4072`–`IMG_4074`, gets the capture time of the photo numbered closest
  to it in its event folder (cameras number photos and videos with one counter), or noon
  of the date in the folder's name (`2014.06.21`, `2019-05-28`, `21.06.2014`); a folder named
  only by month or year (`Пляж 08.2003`, `2013.04`, `2004`, `2002-2003`) gives its first day.
  A dash after a year reads as a range, not a month: `2009-10` is 2009. Those files are
  imported last, once the photos they are dated by are in Photos; while a closer-numbered
  photo is still to come, say because its download failed, the file waits and stays
  `undated`, since a date stays once imported. It waits one run: if that photo fails again
  on the next run, the file is dated by the next clue instead. A file with none of these
  clues stays on Yandex Disk as `dateless` instead of appearing under the import day, until you
  give it a date with `./ydisk date` (see step 7). If you imported files with an older version, fix them with
  `osxphotos timewarp --uuid <uuid> --date YYYY-MM-DD --time HH:MM:SS`. Open Photos first and
  wait until it shows your library: if osxphotos has to start Photos itself, Photos can hang.
- **Photos placed in the wrong time zone are listed.** A photo from an old camera, or from an
  old iPhone with no GPS time, holds only the local time it was taken, and Photos places it in
  the time zone of the Mac it is imported on, hours away from the photos taken with it. The
  tool doesn't change the file (Photos' copy would then differ from Yandex's, and duplicates are
  found by exactly that), nor Photos' database. After `photos --apply` it lists each such photo
  that a photo with a known zone, taken within a day of it, says was elsewhere: one in your
  library with a location, or one of the same batch, a phone's HEIC among them. The list is in
  `out/photos/zones-to-fix.csv`, and the run prints, for each zone, a command such as
  `uv run osxphotos timewarp --uuid-from-file out/photos/zone+0400.txt --timezone +04:00 --match-time`,
  which moves those photos there and keeps the time they show. osxphotos then writes into the
  Photos database itself and warns that this may damage the library, so back it up first. A
  photo moved drops off the list on the next run. For photos imported earlier, if you know the
  zone you were in on some days, run
  `./ydisk photo-zones --from 2019-05-25 --through 2019-05-28 --timezone Asia/Tokyo`
  (with `--out` for another account). It lists the photos ydisk imported for that account, not
  videos or other items in your library, that have no location and that Photos shows at this
  Mac's offset on those days. The list is in `out/photos/previous-zones/`, and it prints the
  timewarp command for them. Review the CSV and back up Photos before running that command; a
  photo moved drops off this list too.
- **Every download is checked** against the MD5 Yandex reports. During Yandex's October
  2026 incident some files arrived truncated or corrupted. A damaged file is never imported;
  it is marked `failed` and retried on the next run.
- **Photos is restarted now and then.** While the screen is off or locked, every change to an
  album leaves a thread stuck inside Photos, and at about 64 Photos stops answering. So the
  tool imports each chunk of up to 50 files without albums, adds them to their albums in one
  call per album, and quits and reopens Photos after 40 album changes. Photos already imported
  but not yet in their albums are marked `unfiled`, so if Photos still stops answering, or the
  run is stopped with Ctrl-C, they stay marked, and
  the next run adds them to their albums before importing anything else. A file is marked
  `importing` while Photos has it, so if a run stops or fails right there and the next run, or a
  `match` before it, finds the file in your library, it goes into its albums too, in case that
  run put it there. If the file changed on Yandex Disk since, the version that run handed to
  Photos goes into its albums once a run finds an item with its fingerprint in your library.

## Requirements

- macOS with Homebrew, Photos.app with iCloud Photos turned on, and iCloud Drive turned on
- Enough free iCloud storage for what will be added (the dry run tells you how much)
- Terminal with Full Disk Access (System Settings → Privacy & Security), so it can read
  the Photos library

## Steps

1. **Install.** `bash install.sh` installs uv and the Python dependencies and creates `.env`.
2. **Get a Yandex token.** Open https://yandex.ru/dev/disk/poligon/, click
   «Получить OAuth-токен», allow access, and paste the token (it starts with `y0_`) into
   `.env` as `YANDEX_TOKEN=...`. Don't paste it anywhere else.
3. **Check.** `./ydisk check` confirms the token, the Photos library, iCloud Photos and
   iCloud Drive, and says what to fix. It also names the Yandex account the token is for.
   In Photos → Settings → General, under Importing, turn on **Copy items to the Photos
   library**, so Photos stores its own copy of each file and uploads it to iCloud.
   The Polygon page makes the token for whoever is signed in to Yandex in that browser, so
   on a shared Mac make sure it is the Disk you mean to move.
4. **List.** `./ydisk list` writes `out/yandex/files.csv` and prints the size of each
   top-level folder. Even a large Disk takes only minutes. If two names on the Disk look the
   same but encode their letters differently (an old Mac writes ё as е plus a mark), it
   stops and names them: rename all but one of each on Yandex Disk, then list again.
   Photos in Yandex's Unlimited area can't be listed (see "Unlimited photo uploads" below):
   `list` saves how much is there, and while that isn't zero, `photos`, `drive` and `status`
   end by saying so.
5. **Match.** `./ydisk match --icloud-free 1.5T` (use your free iCloud space) compares
   the camera files with your library and writes:
   - `out/photos/matches.csv`: every camera file with its status and the reason
   - `out/photos/uncertain.csv`: the files the tool won't import without you; step 6 goes through them
   - `out/cross_duplicates.csv`: files that are both in the camera folder and elsewhere
   - `out/summary.json`: what will be added and whether it fits in iCloud

   Camera photos in another top-level folder, such as `DSLR`, are copied to
   iCloud Drive as files unless you add `--camera-folder DSLR` (repeat it for more
   folders). The choice is remembered, and every later command treats that folder like
   `Фотокамера`; files already copied from it to iCloud Drive are imported as well. A folder
   you add later joins the ones from before, and `match` prints them all. To stop treating one
   as a camera folder, delete its name from `camera_folders` in `out/summary.json`, then run
   `match` again.

   The free iCloud space is remembered until more files reach iCloud. Run `match` after that and
   it asks for `--icloud-free` again, with the space free now.
6. **Review.** `./ydisk review` opens a page on your Mac that shows each uncertain file next
   to the library item it may be, most alike first. It leaves out files ydisk already brought
   into Photos, such as a video imported as an MP4 copy, which `match` finds smaller than the
   file on Yandex, and files you left on Yandex Disk with `./ydisk ignore`. A file changed on
   Yandex since the last `match` waits for the next one, so that you decide about its new
   version; then it is shown again, even one already in Photos. Press `D` if your library already has
   it, `I` to import it, or check a whole screen and press `Shift`+`D`, which leaves out pairs
   that could not be compared or aren't fully in view, including any partly under the bar at
   the top. A file missing from your library can only be imported. Files
   whose checksum matches the library's original on your Mac are marked as duplicates for you.
   Decisions are saved as you make them in `out/photos/uncertain-reviewed.csv`, so you can stop
   at any time; you can also edit that file by hand (the `decision` column: `duplicate`,
   `import`, or blank), but save it as CSV UTF-8 and close it in any spreadsheet app first.
   A decision holds for the library item it was made against: if a later `match` compares the
   file with another item, the file is undecided again. Press `Ctrl-C` when you finish. The
   first run fetches the previews from Yandex, about 80 files a minute.
7. **Photos.** `./ydisk photos` shows what would be imported. Then try
   `./ydisk photos --apply --limit 20`, find the items in Photos (album
   **From Yandex Disk**; `--limit` counts files handled, so some of the 20 may be skipped as
   duplicates), and when they look right run `./ydisk photos --apply`.
   The first import asks for permission to control Photos; allow it.
   A file in a subfolder of a camera folder also goes into an album named after that
   subfolder, inside a Photos folder named after the camera folder: `Фотокамера/Скалы/…`
   lands in album **Скалы** in folder **Фотокамера**.

   Photos refuses videos macOS can't play, such as old camera AVIs someone re-encoded to
   XviD; they are marked `unplayable` and stay on Yandex. To bring MP4 copies of them in,
   install ffmpeg (`brew install ffmpeg`) and run `./ydisk photos --apply --convert-videos`.
   Each copy keeps the video's own date (from its name or an AVI's date chunk);
   without one it is dated like a panorama (see "Original dates are kept" above).

   To leave a camera file on Yandex Disk, such as one you deleted from Photos on purpose, run
   `./ydisk ignore "Фотокамера/IMG_0001.JPG"` (give several paths at once if you like; `--undo`
   brings one back). `photos` then never imports it, it needs no room in iCloud, and the end of
   each run names it apart from what is left to do. `ignore` also takes a file iCloud Drive won't
   sync (see "After you finish"), so that it stops counting as left to do; it refuses any other
   file for iCloud Drive. To give a `dateless` file the date Photos
   should show, run `./ydisk date "Фотокамера/scan.jpg" 2005-03-13` (shown at noon) or
   `"2005-03-13 14:30"`; the next `photos --apply` imports it with that date. Photos goes by a date
   inside a file before its own, so this only dates files with none inside; an ignored file needs
   `ignore --undo` first. Both are saved in `out/photos/choices.csv`, one `key,ignore` or
   `key,2005-03-13 12:00:00` per line, if you edit it by hand.
8. **iCloud Drive.** `./ydisk drive`, then `./ydisk drive --apply --limit 20`, check the
   files in Finder → iCloud Drive → Yandex Disk, then `./ydisk drive --apply`.
9. **Status.** `./ydisk status` shows what is done and what is left. It also asks iCloud whether it has
   uploaded the files `drive` copied (this downloads nothing), and lists any it hasn't in
   `out/drive/not-uploaded.csv`, alongside files excluded from sync that you haven't ignored. Files
   you renamed or moved in iCloud Drive are listed there too, since status can't find them to check.
   Only status says "Everything listed is now in iCloud": once files are copied to iCloud Drive,
   `drive` and `photos` end with "Everything listed is copied" instead.

Every run ends by saying how many of the files in the current list are still only on Yandex
Disk. Don't delete anything from Yandex until that list is reviewed.

## How duplicates are decided

| Status | Rule | What happens |
|---|---|---|
| `duplicate-in-yandex` | Same MD5 as another photo or video on Yandex | One copy is kept |
| `identical` | A library item has the exact same byte size at the same capture time. For other formats than RAW, a capture time a whole number of hours away (up to ±14 h) also counts | Skipped, never downloaded |
| `identical` (after download) | The downloaded file's Photos fingerprint matches a library item, or osxphotos reports it as a duplicate | Not imported; download deleted |
| `uncertain` | A library item has a different size (a JPG copy of a HEIC, an edited photo, a burst) at the same time or whole hours away, or an item with the exact same size exists at another time (a broken camera clock) | **Skipped** until you decide with `./ydisk review`; listed in `uncertain.csv` |
| `new` | Nothing like it in the library | Imported |
| `new` (shifted time) | A library item has the exact same byte size a half or quarter hour more than whole hours away, as in India or Nepal. RAW frames also get this check at whole-hour offsets because different frames can have one size | Downloaded, then skipped if its fingerprint is in the library and imported if not. match counts it as needing iCloud space |
| `identical` (no date) | Yandex reports no capture date (common for DSLR folders), and a library item has the same file name and exact byte size | Skipped, never downloaded |
| `new` (no date) | Yandex reports no capture date, and no library item has the same name and size | Imported; the fingerprint check after download still catches a renamed copy |
| `unreadable` | Not a photo or video, such as a `.rar` or `.psd` | Not imported; `./ydisk drive` copies it to iCloud Drive with the other files |
| `unplayable` (after download) | A video macOS can't play, such as an AVI re-encoded to XviD; Photos refuses these | Not imported and not downloaded again; listed in `out/state.csv`. `--convert-videos` imports an MP4 copy instead; one ffmpeg can't convert either keeps its error there and is not downloaded again, unless a full disk stopped it |
| `dateless` (after download) | No date inside, in its folder's name, or on the photos numbered next to it | Not imported, since Photos would show it under the import day; listed in `out/state.csv`. Give it a date with `./ydisk date` (step 7), or put a year in its folder's name on Yandex Disk and run `list`, `match` and `photos` again |

osxphotos can match a video by name and size if the source is unchanged and has no `import`
decision. Older name-and-size verdicts on edited files are checked again.

Items that are only in shared albums, and items whose files are stored outside the Photos
library, don't count as part of your library. If osxphotos skips a file as a duplicate of one of
them, the file stays on Yandex Disk as `failed`, with the reason in `out/state.csv`.

## Disk space

Photos are imported in batches of up to 5 GB. A batch needs about twice its size for a
moment: the download, then the copy Photos makes in its library. With `--convert-videos`
each video needs about three times its size: the download, its MP4, and Photos' copy of the
MP4. The download is deleted once the import is confirmed. The tool always keeps 15 GB of the disk free. If `--out` is on
another disk, it keeps 15 GB free on both: the downloads land on that disk, but Photos and
iCloud Drive keep their copies on their own.

Photos with "Optimize Mac Storage" frees the space of uploaded originals only when the
disk is nearly full, so the free space the tool sees shrinks with every import, even
though Finder counts that space as available. A run may stop with "Photos is still
uploading". **That is a normal place to stop.** Leave Photos open until it has uploaded,
then run the same command again; it continues where it stopped. If it says "Not
enough free disk space", free up space on the Mac and run it again. A run stopped with
Ctrl-C or an error says it too, for the files it had passed over by then. A file too big for
the space left is passed over, so the smaller files after it still come over first.

Files copied to iCloud Drive stay on the Mac until uploaded. The tool never deletes them
to make room, since deleting a file in iCloud Drive deletes it from iCloud. To compare a file
already in iCloud Drive with the one on Yandex, `drive` reads it; one that iCloud moved off
the Mac comes back onto it first, so it needs room as a download does.

## Unlimited photo uploads (Безлимит)

Photos uploaded under Yandex's unlimited photo plan live in a separate area that the
Yandex API does not expose: `photounlim:` answers `DiskAreaDoesNotExistsError`, and the
API's list of all files leaves them out. `./ydisk check` shows how much you have there.
While that area isn't empty, don't delete the Yandex account, even when ydisk says
everything listed is in iCloud. To bring them over:

1. Get enough Yandex storage for them (Yandex 360 sometimes offers a first month cheaply).
2. Move them into a normal folder, for example `Фотокамера/Безлимит` (new photos from it
   then go into album **Безлимит**, as in step 7 above). Guides by other users say the
   Yandex Disk website does it: Фото → ⋯ → «Безлимит», select photos (up to 500 at a
   time), move. This step hasn't been tried with ydisk.
3. Run `./ydisk list` and `./ydisk match --icloud-free <free space now>`. `match` changes
   nothing: it shows how many of the moved photos iCloud Photos already has. Then
   `./ydisk photos --apply` imports only the rest, and unsure ones wait for `./ydisk review`.

## Several Yandex accounts

To move more than one Yandex account, give each its own token file and its own `out`
folder, and pass both before the command name, on every command:

```
cp env.example .env.disk2 && chmod 600 .env.disk2
./ydisk --env .env.disk2 --out out/disk2 check
./ydisk --env .env.disk2 --out out/disk2 list
```

Sign in to that account in the browser before you get its token on the Polygon page, paste
the token into `.env.disk2`, and check that `check` names that account. Never let two
accounts share an `out` folder: progress is kept by file path, so the second account's `list`
would replace the first one's file list, and a file with the same path on both Disks would
count as done.

Every account copies into `iCloud Drive/Yandex Disk/` unless you give `drive` a folder of its
own. There, a file at the same path on both Disks is copied once: if the two differ, the
second account's file is listed in `conflicts.csv` and stays only on Yandex. To keep the
accounts apart, give `--drive-folder` on that account's first `drive --apply` run. It is
remembered in its `out` folder (`out/disk2/drive/folder.txt`), so the runs after it need only
`--env` and `--out`. A dry run with it only shows where it would copy, and a run refused for
too little iCloud space doesn't remember it either. A name ending in `.nosync` is refused, as
iCloud never uploads such a folder:

```
./ydisk --env .env.disk2 --out out/disk2 drive --apply --drive-folder "Yandex Disk 2"
```

Giving another folder later leaves the files already copied where they are, so that account
is then split across two folders. If `folder.txt` gets damaged, `drive` stops and says how to
mend it, and until then `match` counts every file not copied yet in the iCloud space needed.

## Yandex access in October 2026

Since mid-October 2026, after an incident at Yandex's data centers, rclone's Yandex login
gets `410 GoneError` for every file, and the Yandex website warns that some files may not
open or download. A token from the Yandex Polygon page still works, which is why this
tool asks for one. Downloads are slow (0.1–0.3 MB/s per connection), so the tool
downloads six files at a time. Expect some `failed` items; run the command again later
to retry them.

Some files fail again and again with `HTTP 500: file IO failure: LRC groups are unavailable in
the local route table`. Yandex still lists them, but the storage holding their contents is
offline, and their previews can't be fetched either. In late October 2026 this was about one
photo in twenty. They stay `failed` in `out/state.csv`;
run the same command again from time to time, in case Yandex brings that storage back.
Yandex brought most of it back over the following weeks: by late November 2026 nearly all
such files had come through.

## Running it again

Run the same commands again to retry what failed: `./ydisk photos --apply` (with
`--convert-videos` if you used it), then `./ydisk drive --apply`. Files already done are
skipped. Once a day is enough: a second run straight after the first usually finds
nothing new, while files that fail for weeks can come through on a later day. Run
`./ydisk list` and `./ydisk match` again only after you add, change or delete files on Yandex Disk.
A file changed after it was brought over is marked `changed` by `list`, since iCloud has the
older version: `match` compares a camera file with your library again, and `drive --apply`
lists a file in iCloud Drive in `out/drive/conflicts.csv` instead of overwriting the older one.
An edit can keep a photo's time and size, so until its new version is in Photos, `match` leaves
an edited photo at the same time and size as a library item (maybe its own older version) for
you to review, instead of calling it `identical`. So it does for a photo it found in your
library before, without bringing it over.
Until `match` runs again, `photos` leaves a camera file changed since the last match alone, and
the end of each run counts it as not matched yet, whether it was imported or found in your
library. A review decision about its older version no longer holds.

The reason a file failed is in the last row for it in `out/state.csv`, not counting an
`older-import-filed` row: that one says an older version a stopped import left in Photos went
into its albums.

| Reason | What it means |
|---|---|
| `LRC groups are unavailable in the local route table` | The storage holding the file is offline (see above). Keep retrying |
| `data is unrecoverable` | Despite the wording, not final: in real runs every such file downloaded on a later day. Keep retrying |
| `downloaded file does not match Yandex's checksum` | The download arrived damaged and was thrown away. Keep retrying; such files usually come through a day later |
| `could not save it on this Mac (…)` | The download could not be written on this Mac, most often because the disk is full; the text in brackets says why. It is not tried again in the same run, since each try would download the whole file again. Free up space, then run the command again |
| `Yandex has no checksum for it` | Without one a damaged download can't be told from a good one, so the file wasn't downloaded. Keep retrying; if it never changes, download the file from the Yandex website and open it to check it |
| `Yandex answered HTTP 404 for /resources/download` | The file was deleted on Yandex Disk after the last `list`, so retrying won't help. Run `./ydisk list` and `./ydisk match` again so it is no longer counted |
| `Yandex answered HTTP 403` | Yandex refused access to the file or to the account. Retrying won't help until that changes, so check the account and the file on the Yandex Disk website |
| `not found in Photos after import` | Photos took the file but didn't add it. If this happens every time, the file itself is damaged: download it from the Yandex website and try to open it |
| `Photos only links to the download instead of storing a copy` | **Copy items to the Photos library** is off (Photos → Settings → General, under Importing), so Photos kept only a link to the download, which the tool then deleted, and nothing went to iCloud. The run stops right after that import (Photos gets up to 50 files at a time), so the files after it don't end up the same way, and the end of the run says so once. Turn the setting on and run the command again. A video osxphotos took for a duplicate of such a link gets this reason too, without stopping the run, and the next run imports it. The link stays in Photos without its file; delete it there if you like |
| `deleted in Photos before it was added to its albums` | A run stopped before filing the photo, and it was deleted in Photos since. It is still only on Yandex Disk, so the next run imports it again. If you meant to delete it, delete it again after that run |
| `its download failed: …` | A file waiting for the photos next to it, or for `--convert-videos`, keeps its status (`undated`, `dateless` or `unplayable`). The end of the run counts an `undated` or `dateless` one as failed, and an `unplayable` one as unplayable, since `--convert-videos` is what tries it again. The reason after it is one of those above |

"Imported" in `out/state.csv` means the file is in Photos on this Mac. Photos then uploads it
to iCloud in the background, and the bottom of the Library view shows how many items are
still to go. That upload can stall for hours and then finish on its own, so keep Photos
open and wait a day before restarting the Mac.

## Safety

- The Yandex client only sends GET requests.
- The Polygon token gives full access to your Disk. It is read from `.env`, which is
  git-ignored and readable only by you, and it is sent only to Yandex, over HTTPS, even if
  Yandex redirects a request elsewhere.
- `out/` holds your file list, progress and review previews and is git-ignored.
- The review page is served only to this Mac, at an address with a random secret in it, and the
  token stays in the tool.
- The only files the tool deletes are its own temporary ones: downloads in `out/photos/batch/`
  and `out/drive/tmp/`, and the hidden `.part` copy it makes beside a file in iCloud Drive when
  `--out` is on another volume. A crash or power loss during that copy leaves it there, named
  like `.3f9a…c21e.part` (32 letters and digits). Another app could name a file so too, so the
  tool never deletes one: `status` lists them in `out/drive/staging-leftovers.csv`, by their
  path in this account's folder in iCloud Drive. The next `drive --apply` puts the file itself in
  place if it isn't there yet. A `status` run while `drive` copies may also list a copy still in
  progress, so once no `drive` run is going, run `status` again; you can then delete what it lists
  in Finder (`Cmd`+`Shift`+`.` shows hidden files).

## After you finish

1. Finish `./ydisk review` and look through `out/drive/conflicts.csv`, if any. It lists the
   files not copied because iCloud Drive already has a different file, or a folder, with that
   name. The Mac ignores letter case, so `Photos` and `photos` are the same name there.
   `drive` leaves `Thumbs.db` and any path with a name ending in `.nosync` on Yandex Disk, and
   `./ydisk status` lists them in `out/drive/not-uploaded.csv`. If you need them in iCloud Drive,
   copy them under a name iCloud will sync. They count as still only on Yandex Disk until you run
   `./ydisk ignore PATH` for each one (copied or not needed); the end of each run then names them
   apart, with the camera files you chose to leave there.
2. Revoke the token: id.yandex.ru → Безопасность (Security) → apps, remove the Polygon
   app. Put `paste_here` back into `.env`.
3. Only then consider deleting anything from Yandex Disk, by hand.

## Adapting it

The decisions live in small modules, each with its own tests in `tests/`:

| Module | What it decides |
|---|---|
| `inventory.py` | What a Yandex file is: kind, camera folder or not, capture time |
| `yandex.py` | Talking to Yandex: listing, verified downloads, retries, IPv4 |
| `library.py` | Reading the Photos library and importing via osxphotos |
| `osxphotos_run.py` | osxphotos without its habit of killing Photos when a call times out |
| `matching.py` | The duplicate rules in the table above, and how review decisions change them |
| `choices.py` | Files left on Yandex Disk by choice, and dates given by hand |
| `review.py`, `review_page.html` | The review page: comparing pictures, saving decisions |
| `video.py` | Converting videos Photos refuses to MP4 |
| `zone.py` | Listing photos Photos placed in this Mac's time zone, for osxphotos timewarp |
| `dating.py` | Dating a file with no date of its own by the photos next to it |
| `space.py` | Batch size, safety margin, the iCloud fit check |
| `state.py` | The progress ledger in `out/state.csv` that makes reruns safe |
| `report.py` | The end-of-run message |
| `photos_cmd.py`, `drive_cmd.py` | The two commands that change things |
| `cli.py` | The commands and their options |

Run the tests with `uv run pytest`. GitHub Actions also runs them on a macOS runner for every
pull request and every push to `main` (`.github/workflows/tests.yml`).
