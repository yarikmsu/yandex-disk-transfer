# Yandex Disk API findings (October 2026)

Measured on a real account with unlimited uploads and a large iCloud Photos
library. These facts shaped the code; recheck them if Yandex changes its API.

## Access

- rclone's built-in Yandex OAuth app gets `410 GoneError` on every listing and
  download since mid-October 2026; `GET /v1/disk` still answers. Same for
  WebDAV. See rclone issue #10067.
- A token from Yandex's API Polygon (`https://yandex.ru/dev/disk/poligon/`,
  "Получить OAuth-токен") lists and downloads normally. The tool reads it from
  `.env` (`YANDEX_TOKEN=`); rclone is not used.
- IPv6 connections to Yandex time out on some networks while IPv4 works. The
  client resolves Yandex hosts to IPv4 only.

## Unlimited uploads (`photounlim:`)

- `GET /v1/disk` reports `photounlim_size`, but
  `/resources?path=photounlim:/` answers `400 DiskAreaDoesNotExistsError`,
  and `/resources/files` and `/resources/last-uploaded` list only `disk:`
  files (rechecked in November 2026). During the incident the web UI's
  Photo section showed nothing at all. Another project's notes say WebDAV
  doesn't expose it either; that wasn't tried here.
- The only documented way out is moving the files into a normal folder,
  which counts against the storage quota. The tool does not handle this area.

## Camera folder (`disk:/Фотокамера`)

- Every file has `md5`, `sha256`, `size`, `media_type` and
  `exif.date_time`.
- Names are the capture time in local time (`2019-05-28 14-33-21.JPG`).
  `exif.date_time` is UTC, converted by Yandex with an assumed time zone,
  so it is often off by whole hours for photos taken outside Moscow time.
  A few names carry broken camera clocks (such as 1970).
- Live Photos are not stored as photo + video pairs (almost no base name had
  two extensions), so the tool does not pair them.

## Matching against Photos

Share of a real camera folder's files, rounded:

| Rule | identical | uncertain | new |
|---|---|---|---|
| exact size + exact UTC second | 56% | 11% | 34% |
| exact size + time equal or off by whole hours (±14 h, ±2 s) | 85% | 7% | 7% |

The second rule is the one implemented. Files whose exact size exists in the
library only at an unrelated time (broken camera clocks) count as uncertain,
not new.

## Downloads

- `GET /resources/download` returns an `href` on `downloader.disk.yandex.ru`
  in about 1 s.
- Throughput was 0.1–0.3 MB/s per stream. In a sample of six files, one
  timed out and one arrived with a wrong MD5, so every download is verified
  and failures are retried on the next run.
