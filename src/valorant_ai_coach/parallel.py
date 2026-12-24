"""Side-by-side work whose results come back in their original order."""

from __future__ import annotations

import os
from collections import deque
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextvars import copy_context


def default_workers() -> int:
    return max(1, min(4, os.cpu_count() or 1))


def in_order[T, R](
    run: Callable[[T], R], items: Iterable[T], workers: int,
) -> Iterator[R]:
    """``run`` of every item, in the order of ``items``; an error surfaces at its item.

    One worker runs each item only when its result is asked for. More workers run in
    threads and stay a few items ahead, so ``run`` may then depend on nothing but its item.
    """
    if workers <= 1:
        for item in items:
            yield run(item)
        return
    waiting: deque[Future[R]] = deque()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        try:
            for item in items:
                # The copied context keeps stage timing and log fields in the threads.
                waiting.append(pool.submit(copy_context().run, run, item))
                if len(waiting) >= 2 * workers:
                    yield waiting.popleft().result()
            while waiting:
                yield waiting.popleft().result()
        finally:
            for future in waiting:
                future.cancel()
