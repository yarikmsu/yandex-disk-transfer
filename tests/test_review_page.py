"""The review page in a real browser: headless Chrome with an empty profile, the server's answers faked."""

import json
import re
import subprocess
from pathlib import Path

import pytest

from ydisk.review import PAGE

CHROME = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
pytestmark = pytest.mark.skipif(not CHROME.exists(), reason="needs Google Chrome")

ROWS = [{"n": n, "key": f"disk:Фотокамера/{n}.jpg", "name": f"{n}.jpg", "shown": "2019-05-28 11:33", "size": 100,
         "folder": "Фотокамера", "kind": "photo", "distance": 2, "decision": "", "has_preview": False,
         "has_thumbnail": False, "can_show": False, "yandex_url": "https://disk.yandex.ru",
         "library": {"name": f"{n}.jpg", "shown": "2019-05-28 11:33", "size": 100}} for n in range(2)]

FAKE_SERVER = """<script>
window.decided = [];
window.fetch = async (path, options) => {
  if (path === "decide") decided.push(...JSON.parse(options.body).keys);
  return new Response(path === "rows" ? JSON.stringify(%s) : "{}");
};
</script>
"""

# Scrolls the first card `under` pixels under the sticky header, presses Shift+D, and reports
PRESS_SHIFT_D = """<script>
addEventListener("load", () => setTimeout(async () => {
  document.body.append(Object.assign(document.createElement("div"), { style: "height: 3000px" }));
  const header = document.querySelector("header").getBoundingClientRect().bottom;
  scrollBy(0, document.querySelector(".card").getBoundingClientRect().top - header + %d);
  const box = document.querySelector(".card").getBoundingClientRect();
  document.dispatchEvent(new KeyboardEvent("keydown", { key: "D", code: "KeyD", shiftKey: true }));
  await new Promise(done => setTimeout(done, 50));
  const result = { decided, top: box.top, bottom: box.bottom, header, height: innerHeight };
  document.body.append(Object.assign(document.createElement("pre"), { id: "result", textContent: JSON.stringify(result) }));
}, 300));
</script>
"""


def press_shift_d(tmp_path, under: int, height: int) -> dict:
    page = PAGE.read_text(encoding="utf-8").replace("<script>", FAKE_SERVER % json.dumps(ROWS) + "<script>", 1)
    page = page.replace("</body>", PRESS_SHIFT_D % under + "</body>")
    (tmp_path / "page.html").write_text(page, encoding="utf-8")
    dom = subprocess.run(
        [str(CHROME), "--headless=new", "--disable-gpu", "--no-first-run", "--no-default-browser-check",
         f"--user-data-dir={tmp_path / 'profile'}", f"--window-size=1000,{height}", "--virtual-time-budget=5000",
         "--dump-dom", (tmp_path / "page.html").as_uri()],
        capture_output=True, text=True, timeout=60, check=True).stdout
    return json.loads(re.search(r'<pre id="result">(.*?)</pre>', dom).group(1).replace("&quot;", '"'))


def test_shift_d_marks_the_pairs_fully_in_the_window(tmp_path):
    result = press_shift_d(tmp_path, under=-10, height=900)
    assert result["top"] > result["header"] and result["bottom"] <= result["height"]
    assert result["decided"] == [row["key"] for row in ROWS]


def test_shift_d_leaves_out_pairs_partly_under_the_header(tmp_path):
    # Their names and the top of their pictures are hidden, so nobody has fully seen them
    result = press_shift_d(tmp_path, under=20, height=900)
    assert 0 <= result["top"] < result["header"] and result["bottom"] <= result["height"]
    assert result["decided"] == []
