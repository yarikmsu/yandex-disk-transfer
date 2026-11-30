"""Parallel downloads that stop promptly on Ctrl-C."""

import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Iterable, Iterator


class Cancelled(Exception):
    pass


def run_parallel(fn: Callable, items: Iterable, workers: int, on_stop: Callable | None = None) -> Iterator:
    """Like ThreadPoolExecutor.map, but an interrupt cancels queued items instead of waiting for the
    whole batch to download. The items already running are waited for, after `on_stop()` tells them
    to give up: at Yandex's slowest a single download can take hours."""
    stop = threading.Event()

    def guarded(item):
        if stop.is_set():
            raise Cancelled
        try:
            return fn(item)
        except BaseException as e:
            if not isinstance(e, Exception):  # an interrupt, not an ordinary error
                stop.set()
            raise

    pool = ThreadPoolExecutor(workers)
    futures = [pool.submit(guarded, item) for item in items]
    try:
        for future in futures:
            yield future.result()
    except BaseException:
        stop.set()
        if on_stop:
            on_stop()
        pool.shutdown(wait=True, cancel_futures=True)
        raise
    pool.shutdown(wait=True)
