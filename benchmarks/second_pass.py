"""How long the second pass spends dating files with no date of their own, before its first download.

Made-up data the size of a large Disk: 30,000 listed files in 60 event folders, 30,000 library items,
and 200 files to date. Each is asked about twice, as photos does: whether to wait, then when it was taken.

    uv run python benchmarks/second_pass.py
"""

import time
from datetime import datetime, timedelta

from ydisk import dating
from ydisk.inventory import YFile
from ydisk.library import LibItem

EVENTS, PER_EVENT, TO_DATE = 60, 500, 200


def made_up_disk():
    files, library = [], []
    for e in range(EVENTS):
        for n in range(PER_EVENT):
            name = f"IMG_{e * PER_EVENT + n:05d}.JPG"
            f = YFile("disk", f"DSLR/2012.07.{e % 28 + 1:02d} Event {e}/{name}", 1000 + n, f"m{e}-{n}", "photo", None)
            files.append(f)
            library.append(LibItem(f"U{e}-{n}", datetime(2012, 7, 1) + timedelta(minutes=e * PER_EVENT + n),
                                   f.size, None, "photo", name))
    to_date = [YFile("disk", f"DSLR/2012.07.01 Event {k % EVENTS}/IMG_{k % EVENTS * PER_EVENT + 7:05d}-pano.jpg",
                     5000 + k, f"p{k}", "photo", None) for k in range(TO_DATE)]
    return files + to_date, library, to_date


def main() -> None:
    files, library, to_date = made_up_disk()
    started = time.perf_counter()
    if hasattr(dating, "Neighbours"):  # indexed once per pass
        neighbours = dating.Neighbours(files, library)
        for f in to_date:
            neighbours.waits_for(f, set())
            neighbours.taken_near(f)
    else:  # each question looked through every file and library item again
        for f in to_date:
            dating.waits_for(f, files, library, set())
            dating.taken_near(f, files, library)
    took = time.perf_counter() - started
    print(f"{len(to_date)} files dated in {took:.2f} s, {took / len(to_date) * 1000:.1f} ms each "
          f"({len(files)} listed files, {len(library)} library items)")


if __name__ == "__main__":
    main()
