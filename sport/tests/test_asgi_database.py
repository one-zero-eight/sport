import asyncio

import httpx
import pytest
from asgiref.sync import sync_to_async
from django.conf import settings
from django.db import connection, connections
from django.db.backends.signals import connection_created
from django.test import Client, override_settings
from django.urls import path

from accounts.models import User
from config.asgi import application
from config.urls import urlpatterns as project_urlpatterns

pytestmark = pytest.mark.django_db(transaction=True)


def failing_view(request):
    User.objects.count()
    raise RuntimeError("Expected test failure")


# The project's URLs are needed by base.html, which every error page extends.
urlpatterns = [path("failing/", failing_view), *project_urlpatterns]
handler404 = "sport.views.errors.handler404"
handler500 = "sport.views.errors.handler500"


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


@override_settings(
    ROOT_URLCONF=__name__,
    # No collectstatic manifest in tests; the error pages still render base.html.
    STORAGES={**settings.STORAGES, "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"}},
)
def test_authenticated_error_pages_release_connections_from_exception_threads(observed_connections):
    # base.html reads user, so each error page loads the session and the user.
    client = Client()
    client.force_login(User.objects.create_user(email="error-pages@example.test"))
    cookies = {settings.SESSION_COOKIE_NAME: client.cookies[settings.SESSION_COOKIE_NAME].value}
    connections.close_all()

    async def exercise():
        transport = httpx.ASGITransport(app=application, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url=f"http://{settings.ALLOWED_HOSTS[0]}") as http:
            # More concurrent error pages than pool connections, repeatedly.
            for _ in range(4):
                responses = await asyncio.gather(
                    *(http.get("/missing/" if index % 2 else "/failing/", cookies=cookies) for index in range(8))
                )
                assert [response.status_code for response in responses] == [500, 404] * 4
                assert "this page does not exist" in responses[1].text

    asyncio.run(exercise())
    assert_connections_released(observed_connections)


def test_default_executor_returns_connections_after_each_call(observed_connections):
    async def exercise():
        from config.database import use_database_closing_executor

        use_database_closing_executor()
        query = sync_to_async(User.objects.count, thread_sensitive=False)
        for _ in range(4):
            await asyncio.gather(*(query() for _ in range(8)))

    connections.close_all()
    asyncio.run(exercise())
    assert_connections_released(observed_connections)
