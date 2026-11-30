import threading

import pytest

from ydisk.parallel import run_parallel


def test_an_interrupt_tells_the_work_already_running_to_stop():
    # A download at 0.1 MB/s can run for hours; only waiting for it would leave Ctrl-C with no effect
    told, started, woken = threading.Event(), threading.Event(), []

    def work(item):
        if item == "long download":
            started.set()
            woken.append(told.wait(timeout=5))
        else:
            started.wait(timeout=5)
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        list(run_parallel(work, ["ctrl-c", "long download"], workers=2, on_stop=told.set))
    assert woken == [True]
