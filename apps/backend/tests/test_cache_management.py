"""Cache inspection + purge for the console (prompt 02): list cached analyses
and drop them (DB rows + durable JSON files), never touching delivered artifacts.
"""

from fastapi.testclient import TestClient

from content.analysis.cache import AnalysisJsonCache
from content.api.app import create_app
from content.processors.transcript import TranscriptProcessor
from content.providers.base import ProviderRegistry
from content.storage.roots import shared_roots
from tests.conftest import FakeProvider


def test_store_lists_and_purges_analyses(store):
    store.save_analysis(
        "ana_1", "k1", {"resource": {"title": "A", "resource_type": "video"}}
    )
    store.save_analysis(
        "ana_2", "k2", {"resource": {"title": "B", "resource_type": "audio"}}
    )
    listed = store.list_analyses()
    assert {a["resource_key"] for a in listed} == {"k1", "k2"}
    assert {a["title"] for a in listed} == {"A", "B"}
    assert {a["resource_type"] for a in listed} == {"video", "audio"}

    assert store.purge_analyses() == 2
    assert store.list_analyses() == []


def test_cache_endpoints(settings, store):
    store.save_analysis("ana_1", "k1", {"resource": {"title": "Cached"}})
    app = create_app(
        settings,
        store=store,
        providers=ProviderRegistry(
            [FakeProvider()], processors=[TranscriptProcessor()]
        ),
        start_worker=False,
    )
    with TestClient(app) as client:
        body = client.get("/api/v1/cache").json()
        assert body["analyses"][0]["title"] == "Cached"
        assert "enabled" in body and "ttl_hours" in body

        purged = client.post("/api/v1/cache/purge").json()
        assert purged["purged_analyses"] == 1
        assert client.get("/api/v1/cache").json()["analyses"] == []


def test_purge_removes_the_files_the_writer_wrote(settings, store):
    """The purge's *file* half, which `purged_analyses` says nothing about.

    The route and `AnalysisService` are two components that must agree on one
    directory, and the only thing that proves they do is writing through the
    writer's locator and purging through the route. Before this test the body
    of `AnalysisJsonCache.purge` was never executed with a file present: the
    endpoint returned `purged_files: 0` and the assertion stopped at the rows,
    so a purge that looked in the wrong place read exactly like a purge with
    nothing to do.
    """
    written = AnalysisJsonCache(shared_roots(settings).cache, ttl_hours=1)
    written.save("url:https://example.com/a", {"resource": {"title": "A"}})
    written.save("url:https://example.com/b", {"resource": {"title": "B"}})
    assert written.exists("url:https://example.com/a")

    app = create_app(
        settings,
        store=store,
        providers=ProviderRegistry(
            [FakeProvider()], processors=[TranscriptProcessor()]
        ),
        start_worker=False,
    )
    with TestClient(app) as client:
        purged = client.post("/api/v1/cache/purge").json()

    assert purged["purged_files"] == 2
    assert not written.exists("url:https://example.com/a")
    assert not written.exists("url:https://example.com/b")


def test_purge_is_harmless_when_nothing_was_ever_cached(settings, store):
    """`cache/` need not exist (docs/storage.md) — the cache is off in V1, so
    this is the *normal* installation, and it must not answer with a 500."""
    app = create_app(
        settings,
        store=store,
        providers=ProviderRegistry(
            [FakeProvider()], processors=[TranscriptProcessor()]
        ),
        start_worker=False,
    )
    with TestClient(app) as client:
        purged = client.post("/api/v1/cache/purge").json()
    assert purged == {"purged_analyses": 0, "purged_files": 0}
