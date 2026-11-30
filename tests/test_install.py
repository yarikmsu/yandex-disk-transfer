"""install.sh, with brew, uv and the ydisk command replaced by stand-ins."""

import os
import platform
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

# Reads --env like ydisk does: a path relative to the folder it runs in, .env if not given
FAKE_YDISK = """#!/usr/bin/env bash
env=.env
while [ $# -gt 0 ]; do [ "$1" = --env ] && env=$2; shift; done
if [ -f "$env" ]; then echo "token file found"; else echo "No Yandex token in $env"; fi
"""


@pytest.mark.skipif(platform.system() != "Darwin", reason="install.sh runs on macOS only")
def test_install_finds_the_token_it_set_up_when_run_from_another_folder(tmp_path):
    base, bin_dir, elsewhere = tmp_path / "ydisk", tmp_path / "bin", tmp_path / "home"
    for folder in (base, bin_dir, elsewhere):
        folder.mkdir()
    shutil.copy(ROOT / "install.sh", base)
    shutil.copy(ROOT / "env.example", base)
    (base / ".env").write_text("YANDEX_TOKEN=y0_abc\n")
    for name, script in [("ydisk", FAKE_YDISK), ("brew", "#!/bin/sh\n"), ("uv", "#!/bin/sh\n")]:
        path = (base if name == "ydisk" else bin_dir) / name
        path.write_text(script)
        path.chmod(0o755)
    ran = subprocess.run(["bash", str(base / "install.sh")], cwd=elsewhere, capture_output=True, text=True,
                         env={**os.environ, "PATH": f"{bin_dir}:/usr/bin:/bin"}, timeout=30)
    assert ran.returncode == 0, ran.stderr
    assert ran.stdout.strip() == "token file found"
