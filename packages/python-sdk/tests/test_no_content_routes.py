"""The routes that answer 204, across all three clients.

Four operations in the contract succeed with **no body at all**: signing out,
revoking a key, deleting an upload and deleting a job. The transport's `get`
and `post` helpers end in `.json()`, so a method that reaches one of these
through them raises `JSONDecodeError` on success — *after* the engine has
already done the thing. `request` is the helper that returns the response
without reading it, and it is what these four must use.

That is not a hypothetical: `sign_out` was written against `post` on all three
clients. The three siblings are DELETEs, which were written against `request`
from the start, so the rule held everywhere the author looked — the only 204
route reached by POST is the one that broke.

The handler here returns exactly what the engine returns (`204`, empty body),
so a method that regains a parsing wrapper fails here rather than in somebody's
program.
"""

from __future__ import annotations

import httpx
import pytest
from content_sdk import ContentClient
from content_sdk.aio import AsyncContentClient
from content_sdk.compat import ContentClient as CompatClient


def _no_content(seen: list[tuple[str, str]]):
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        return httpx.Response(204)

    return handler


def _typed(seen) -> ContentClient:
    return ContentClient(
        "http://engine.test",
        http_client=httpx.Client(transport=httpx.MockTransport(_no_content(seen))),
    )


# --- the typed sync client ---------------------------------------------------


@pytest.mark.parametrize(
    ("call", "expected"),
    [
        (lambda c: c.sign_out(), ("POST", "/api/v1/auth/logout")),
        (lambda c: c.revoke_api_key("key_1"), ("DELETE", "/api/v1/auth/keys/key_1")),
        (lambda c: c.delete_upload("up_1"), ("DELETE", "/api/v1/uploads/up_1")),
        (lambda c: c.delete_job("job_1"), ("DELETE", "/api/v1/jobs/job_1")),
    ],
)
def test_a_204_succeeds_and_returns_nothing(call, expected):
    seen: list[tuple[str, str]] = []
    client = _typed(seen)
    assert call(client) is None
    assert seen == [expected]


# --- the compat client the three Streamlit surfaces go through ----------------


def test_compat_sign_out_succeeds_on_a_204():
    seen: list[tuple[str, str]] = []
    client = CompatClient("http://engine.test")
    client._t._client = httpx.Client(transport=httpx.MockTransport(_no_content(seen)))
    assert client.sign_out() is None
    assert seen == [("POST", "/api/v1/auth/logout")]


def test_compat_revoke_api_key_succeeds_on_a_204():
    seen: list[tuple[str, str]] = []
    client = CompatClient("http://engine.test")
    client._t._client = httpx.Client(transport=httpx.MockTransport(_no_content(seen)))
    assert client.revoke_api_key("key_1") is None
    assert seen == [("DELETE", "/api/v1/auth/keys/key_1")]


# --- the async client ---------------------------------------------------------


@pytest.mark.asyncio
async def test_the_async_client_signs_out_on_a_204():
    seen: list[tuple[str, str]] = []
    client = AsyncContentClient(
        "http://engine.test",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(_no_content(seen))),
    )
    assert await client.sign_out() is None
    assert seen == [("POST", "/api/v1/auth/logout")]


# --- the guard that keeps the rule after this fix ------------------------------


def test_logout_is_never_reached_through_a_body_parsing_helper():
    """Read as text, because the defect is a wrapper choice, not a behaviour.

    The three tests above would also catch it, but only while they exist for
    that client; this one states the rule itself. `/auth/logout` is the
    contract's one 204 route reached by POST, so `_t.post("/auth/logout")` is
    wrong in any of the three modules, and this fails the moment it is written.
    """
    from pathlib import Path

    sdk = Path(__file__).resolve().parents[1] / "content_sdk"
    offenders = [
        f"{module}:{number}: {line.strip()}"
        for module in ("client.py", "aio.py", "compat.py")
        for number, line in enumerate((sdk / module).read_text().splitlines(), start=1)
        if '_t.post("/auth/logout"' in line.replace(" ", "")
        or "_t.post('/auth/logout'" in line.replace(" ", "")
    ]
    assert offenders == [], (
        "a 204 route must use `request`, which does not read the body: "
        + "; ".join(offenders)
    )
