"""How long drive takes to copy files when a few of them download much slower than the rest.

Made-up downloads: 96 files, one in every 24 taking 1 s and the others 0.05 s, as a large video
among documents does at Yandex's slowest speeds. Six files download at a time.

    uv run python benchmarks/drive_slots.py
"""

import contextlib
import io
import tempfile
import time
from pathlib import Path

from ydisk import drive_cmd
from ydisk.inventory import YFile
from ydisk.space import GB
from ydisk.state import Ledger

FILES, SLOW_EVERY, SLOW, FAST = 96, 24, 1.0, 0.05


class SlowYandex:
    def checksum(self, f):
        return f.md5

    def download(self, f, dest):
        time.sleep(SLOW if int(f.md5) % SLOW_EVERY == 0 else FAST)
        dest.write_bytes(b"x")

    def stop_downloads(self):
        pass


def main() -> None:
    files = [YFile("disk", f"Docs/{n:03d}.pdf", 1, str(n), "other", None) for n in range(FILES)]
    with tempfile.TemporaryDirectory() as tmp:
        out, root = Path(tmp) / "out", Path(tmp) / "CloudDocs/Yandex Disk"
        root.parent.mkdir(parents=True)
        ledger = Ledger(out / "state.csv")
        started = time.perf_counter()
        with contextlib.redirect_stdout(io.StringIO()):
            drive_cmd._copy_all(out, files, root, SlowYandex(), ledger, lambda path: (1000 * GB, 500 * GB))
        took = time.perf_counter() - started
        copied = ledger.counts()["copied"]
    busy = (FILES // SLOW_EVERY * SLOW + (FILES - FILES // SLOW_EVERY) * FAST) / took
    print(f"{copied} files copied in {took:.2f} s, {busy:.1f} of {drive_cmd.DOWNLOAD_WORKERS} downloads busy on average")


if __name__ == "__main__":
    main()
