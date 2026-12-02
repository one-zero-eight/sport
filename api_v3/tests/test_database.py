import asyncio
import datetime as dtm
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Annotated

import httpx
import pytest
from asgiref.sync import sync_to_async
from django.db import connection, connections, transaction
from django.db.backends.signals import connection_created
from fastapi import Depends, FastAPI, HTTPException
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from accounts.models import User
from api_v3.app import app
from api_v3.database import DatabaseAPIRoute, DatabaseAPIRouter, DjangoDatabaseMiddleware
from config.authentication import InNoHassleAccounts, innohassle_settings
from sport.models import Semester

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def observed_connections():
    observed = []

    def record(sender, connection, **kwargs):
        observed.append(connection)

    connection_created.connect(record, weak=False)
    yield observed
    connection_created.disconnect(record)


def assert_connections_released(observed):
    connections.close_all()  # The test thread's own connection only.
    assert observed
    assert all(database.connection is None for database in observed)
    stats = connection.pool.get_stats()
    assert stats["pool_available"] == stats["pool_size"]
    assert stats["requests_waiting"] == 0


def database_app(router):
    application = FastAPI()
    application.router.route_class = DatabaseAPIRoute
    application.add_middleware(DjangoDatabaseMiddleware)
    application.include_router(router)
    return application


def test_every_api_route_runs_in_the_request_database_thread():
    routes = [route for route in app.routes if isinstance(route, APIRoute)]
    assert routes
    assert all(isinstance(route, DatabaseAPIRoute) for route in routes)
    assert any(middleware.cls is DjangoDatabaseMiddleware for middleware in app.user_middleware)
    assert app.openapi()["paths"]["/semesters"]["get"]["operationId"]


def test_dependencies_and_endpoint_share_one_request_thread_and_release_it(observed_connections):
    router = DatabaseAPIRouter()

    async def current_user_count():
        # Async ORM and sync_to_async calls run in the request's Django thread.
        return await sync_to_async(threading.get_ident)(), await User.objects.acount()

    @router.get("/query")
    def query(dependency: Annotated[tuple[int, int], Depends(current_user_count)], mode: int = 0):
        dependency_thread, _ = dependency
        assert dependency_thread == threading.get_ident()
        User.objects.count()
        if mode == 1:
            raise HTTPException(409, "Rejected after a query")
        if mode == 2:
            with transaction.atomic():
                User.objects.create_user(email="rolled-back@example.test")
                raise RuntimeError("Unexpected failure during a transaction")
        return {"thread": threading.get_ident()}

    connections.close_all()
    with TestClient(database_app(router), raise_server_exceptions=False) as client:

        def request(index):
            mode = [0, 1, 2, "invalid"][index % 4]
            response = client.get("/query", params={"mode": mode})
            assert response.status_code == [200, 409, 500, 422][index % 4], response.text
            return response.json().get("thread") if response.status_code == 200 else None

        with ThreadPoolExecutor(max_workers=8) as workers:
            threads = [thread for thread in workers.map(request, range(48)) if thread]
    # Each request had its own short-lived thread, not a pooled AnyIO worker.
    assert len(threads) == 12
    assert_connections_released(observed_connections)
    assert not User.objects.filter(email="rolled-back@example.test").exists()


def test_real_auth_and_routes_do_not_exhaust_the_pool(monkeypatch, observed_connections):
    user = User.objects.create_user(email="pool-user@example.test")
    Semester.objects.create(name="Pool test", start=dtm.date(2026, 8, 24), end=dtm.date(2026, 12, 31))
    username = getattr(user, User.USERNAME_FIELD)
    monkeypatch.setattr(
        InNoHassleAccounts,
        "decode_jwt",
        staticmethod(
            lambda token: {
                innohassle_settings["USERNAME_CLAIM"]: username if token == "valid" else "missing@example.test"
            }
        ),
    )
    assert not app.dependency_overrides  # Exercise the actual async auth dependency.
    connections.close_all()
    with TestClient(app) as client:

        def request(index):
            token = "valid" if index % 3 else "unknown-user"
            path = "/users/me" if index % 2 else "/semesters"
            response = client.get(path, headers={"Authorization": f"Bearer {token}"})
            assert response.status_code == (200 if token == "valid" else 401), response.text

        with ThreadPoolExecutor(max_workers=12) as workers:
            list(workers.map(request, range(72)))
    assert_connections_released(observed_connections)


def test_cancelled_request_releases_connection_after_sync_work_finishes(observed_connections):
    router = DatabaseAPIRouter()
    started = threading.Event()

    @router.get("/slow")
    def slow():
        User.objects.count()
        started.set()
        threading.Event().wait(0.3)
        return {}

    application = database_app(router)

    async def exercise():
        async def receive():
            await asyncio.sleep(10)
            return {"type": "http.disconnect"}

        async def send(message):
            return None

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/slow",
            "raw_path": b"/slow",
            "query_string": b"",
            "root_path": "",
            "headers": [],
            "client": ("127.0.0.1", 1),
            "server": ("test", 80),
        }
        task = asyncio.create_task(application(scope, receive, send))
        await asyncio.to_thread(started.wait, 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    connections.close_all()
    asyncio.run(exercise())
    assert_connections_released(observed_connections)


def test_sync_dependencies_are_rejected_when_the_route_is_registered():
    router = DatabaseAPIRouter()

    def sync_dependency():
        return User.objects.count()

    with pytest.raises(TypeError, match="sync_dependency is synchronous"):

        @router.get("/sync-dependency")
        def endpoint(count: Annotated[int, Depends(sync_dependency)]):
            return count


def test_routes_require_the_database_middleware():
    application = FastAPI()
    application.router.route_class = DatabaseAPIRoute

    @application.get("/query")
    def query():
        return {}

    with TestClient(application) as client, pytest.raises(RuntimeError, match="DjangoDatabaseMiddleware"):
        client.get("/query")


def test_async_endpoints_use_the_request_thread_and_release_connections(observed_connections):
    router = DatabaseAPIRouter()

    @router.get("/async")
    async def query(fail: bool = False):
        total = await User.objects.acount()
        if fail:
            raise HTTPException(409, "Rejected after an async query")
        return {"total": total}

    application = database_app(router)

    async def exercise():
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            responses = await asyncio.gather(
                *(client.get("/async", params={"fail": index % 2 == 0}) for index in range(24))
            )
            assert [response.status_code for response in responses] == [409, 200] * 12

    connections.close_all()
    asyncio.run(exercise())
    assert_connections_released(observed_connections)
