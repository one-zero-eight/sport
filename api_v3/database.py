"""Django database connections for FastAPI requests.

Django connections belong to the thread that opened them. FastAPI normally runs
sync endpoints and dependencies in arbitrary AnyIO worker threads, so a pooled
connection opened there is not returned when the request ends, and is lost for
good when the worker thread retires.

Run each request like Django's own ASGI handler does instead: all sync work of a
request uses one dedicated thread, and that thread's connections are closed when
the request finishes.
"""

from contextvars import ContextVar
from functools import wraps
from inspect import iscoroutinefunction

from anyio import CancelScope
from asgiref.sync import ThreadSensitiveContext, sync_to_async
from django.db import connections
from fastapi import APIRouter
from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute

_request_has_database_context: ContextVar[bool] = ContextVar("request_has_database_context", default=False)


class DjangoDatabaseMiddleware:
    """Give each HTTP request a dedicated thread for Django and close its connections."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async with ThreadSensitiveContext():
            token = _request_has_database_context.set(True)
            try:
                await self.app(scope, receive, send)
            finally:
                _request_has_database_context.reset(token)
                # Runs in the request thread (thread_sensitive=True), also after
                # errors or cancellation, before the context shuts it down.
                with CancelScope(shield=True):
                    await sync_to_async(connections.close_all)()


def require_database_context() -> None:
    if not _request_has_database_context.get():
        raise RuntimeError("DjangoDatabaseMiddleware must wrap FastAPI routes that use Django")


def reject_sync_dependencies(dependant: Dependant, path: str) -> None:
    for dependency in dependant.dependencies:
        if dependency.call is not None and not (dependency.is_coroutine_callable or dependency.is_async_gen_callable):
            name = getattr(dependency.call, "__qualname__", repr(dependency.call))
            raise TypeError(
                f"{path}: dependency {name} is synchronous. FastAPI runs sync dependencies in its "
                "thread pool, which leaks Django database connections. Make it async and use the "
                "async ORM, which runs in the request thread."
            )
        reject_sync_dependencies(dependency, path)


def run_in_request_thread(function):
    """Run a sync endpoint in the request's Django thread; check async endpoints use one."""
    if iscoroutinefunction(function):

        @wraps(function)
        async def async_endpoint(*args, **kwargs):
            require_database_context()
            return await function(*args, **kwargs)

        return async_endpoint

    run = sync_to_async(function, thread_sensitive=True)

    @wraps(function)
    async def sync_endpoint(*args, **kwargs):
        require_database_context()
        return await run(*args, **kwargs)

    return sync_endpoint


class DatabaseAPIRoute(APIRoute):
    def get_route_handler(self):
        reject_sync_dependencies(self.dependant, self.path)
        # The endpoint becomes async, so FastAPI also validates the response in
        # the event loop: lazy ORM access there fails loudly instead of leaking.
        self.dependant.call = run_in_request_thread(self.endpoint)
        for name in ("is_coroutine_callable", "is_gen_callable", "is_async_gen_callable"):
            self.dependant.__dict__.pop(name, None)
        return super().get_route_handler()


class DatabaseAPIRouter(APIRouter):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, route_class=DatabaseAPIRoute, **kwargs)
