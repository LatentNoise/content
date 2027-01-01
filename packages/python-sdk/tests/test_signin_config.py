"""`GET /config` is read once per browser session, and a silence is not an answer.

A Streamlit script re-runs top to bottom on every click. `signin` draws two
things from the engine's `/config` document — the public address every link the
visitor follows is built on, and the sibling surfaces the sidebar offers — so
without a session cache each interaction with any widget costs a round-trip for
a document that cannot change while somebody is looking at the page.

Two surfaces also need one more of its fields (the credential kinds HomeTube and
Studio offer), and before this they fetched the whole document a *second* time
per rerun to get it. One cache, read by everybody, is the rule the two siblings
`legal._source_offer_once` and `notifications._backend_version` already state in
their own docstrings.

The half that is a defect rather than a cost: a backend that did not answer must
not be cached. One still starting when the page first loaded would otherwise be
treated as an engine that declares no public address for the whole session — and
that is precisely the state `public_api_url` exists to prevent, since the
fallback is the surface's own setting, which once sent public visitors to a LAN
name nobody outside the house could reach.
"""

from content_sdk import signin


class ConfigClient:
    """A client that remembers how often its `/config` was asked."""

    def __init__(self, payload=None, error: Exception | None = None):
        self._payload = payload
        self._error = error
        self.calls = 0

    def config(self):
        self.calls += 1
        if self._error:
            raise self._error
        return self._payload


def _document() -> dict:
    return {
        "credentials": ["youtube"],
        "public_api_url": "https://api.public.test",
        "surfaces": [{"kind": "studio", "title": "Content Studio", "url": "http://s"}],
    }


def test_the_document_is_fetched_once_per_session():
    client = ConfigClient(_document())
    state: dict = {}
    first = signin._config_once(client, state)
    for _ in range(9):
        assert signin._config_once(client, state) == first
    assert first["public_api_url"] == "https://api.public.test"
    assert client.calls == 1


def test_every_field_stays_available_from_the_one_fetch():
    """The whole document is kept, not the two fields this module happens to
    read: the second fetch Studio and HomeTube used to pay for was for
    `credentials`, which sits in the same response."""
    client = ConfigClient(_document())
    state: dict = {}
    config = signin._config_once(client, state)
    assert config.get("credentials") == ["youtube"]
    assert signin._config_once(client, state).get("credentials") == ["youtube"]
    assert client.calls == 1


def test_an_engine_that_declares_nothing_is_cached_too():
    """An empty document is an answer. Caching only the non-empty ones would
    leave exactly those instances paying a round-trip per click."""
    client = ConfigClient({})
    state: dict = {}
    assert signin._config_once(client, state) == {}
    assert signin._config_once(client, state) == {}
    assert client.calls == 1


def test_a_backend_that_did_not_answer_is_retried_on_the_next_rerun():
    """The defect this file was written for: a backend still starting when the
    page first loaded must get another chance, rather than being taken to
    declare no public address and no sibling surfaces for the whole session."""
    client = ConfigClient(error=RuntimeError("down"))
    state: dict = {}
    assert signin._config_once(client, state) == {}
    assert signin._config_once(client, state) == {}
    assert client.calls == 2
    assert state == {}


def test_a_backend_that_recovers_is_then_cached():
    client = ConfigClient(error=RuntimeError("down"))
    state: dict = {}
    signin._config_once(client, state)
    client._error = None
    client._payload = _document()
    assert signin._config_once(client, state)["public_api_url"] == (
        "https://api.public.test"
    )
    assert signin._config_once(client, state)["credentials"] == ["youtube"]
    # One refusal, one answer, then the cache: the third call asks nothing.
    assert client.calls == 2


def test_a_nonsense_answer_is_not_cached():
    """`config()` answering a string is not an engine that declared nothing."""
    client = ConfigClient("not a dict")
    state: dict = {}
    assert signin._config_once(client, state) == {}
    signin._config_once(client, state)
    assert client.calls == 2


def test_an_engine_that_did_not_answer_leaves_the_surfaces_own_address():
    """`public_api_url` degrades to the surface's setting — and, because the
    silence is not cached, stops degrading the moment the engine answers."""
    client = ConfigClient(error=RuntimeError("down"))
    state: dict = {}
    facts = {
        "public_api_url": str(
            signin._config_once(client, state).get("public_api_url") or ""
        )
    }
    assert facts["public_api_url"] == ""
    client._error = None
    client._payload = _document()
    assert (
        signin._config_once(client, state)["public_api_url"]
        == "https://api.public.test"
    )
