import asyncio
from concurrent.futures import ThreadPoolExecutor
from weakref import WeakSet

from django.db import connections

_loops_with_database_executor: WeakSet[asyncio.AbstractEventLoop] = WeakSet()


def _close_connections_after(function, /, *args, **kwargs):
    try:
        return function(*args, **kwargs)
    finally:
        connections.close_all()


class DatabaseClosingThreadPoolExecutor(ThreadPoolExecutor):
    """An event loop's default executor that returns Django connections after each call.

    Django runs work with sync_to_async(thread_sensitive=False) in this executor,
    notably exception responses (error pages, Sentry user data). Its threads are
    long-lived and never see request_finished, so a connection opened there would
    otherwise stay checked out of the pool forever.
    """

    def submit(self, function, /, *args, **kwargs):
        return super().submit(_close_connections_after, function, *args, **kwargs)


def use_database_closing_executor() -> None:
    loop = asyncio.get_running_loop()
    if loop in _loops_with_database_executor:
        return
    loop.set_default_executor(DatabaseClosingThreadPoolExecutor(thread_name_prefix="asyncio"))
    _loops_with_database_executor.add(loop)
