"""How long match spends comparing camera files with the library.

Made-up data the size of a large Disk: 30,000 camera files and 60,000 library items, one item every
97 seconds over two months, with every third file in the library under a shifted time.

    uv run python benchmarks/match_camera.py
"""

import time
from datetime import datetime, timedelta

from ydisk.inventory import YFile
from ydisk.library import LibItem
from ydisk.matching import match_camera

FILES, LIBRARY = 30_000, 60_000
START = datetime(2018, 1, 1)


def made_up_disk():
    library = [LibItem(f"U{n}", START + timedelta(seconds=97 * n), 2_000_000 + n, None, "photo", f"IMG_{n}.HEIC")
               for n in range(LIBRARY)]
    files = []
    for n in range(FILES):
        shift = timedelta(hours=3) if n % 3 == 0 else timedelta()
        capture = START + timedelta(seconds=97 * n) - shift
        files.append(YFile("disk", f"Фотокамера/{capture:%Y-%m-%d %H-%M-%S}-{n}.JPG", 2_000_000 + n, f"m{n}",
                           "photo", capture))
    return files, library


def main() -> None:
    files, library = made_up_disk()
    started = time.perf_counter()
    matches = match_camera(files, library)
    elapsed = time.perf_counter() - started
    identical = sum(m.status == "identical" for m in matches)
    print(f"match_camera: {elapsed:.2f} s for {FILES:,} files against {LIBRARY:,} items ({identical:,} identical)")


if __name__ == "__main__":
    main()
