"""What the surfaces call must exist, on the real client and on the fake.

This guard rail exists because of a bug the rest of the suite could not see.
The three UIs talk to `content_sdk.compat.ContentClient`; four methods they
call — `whoami`, `api_keys`, `create_api_key`, `revoke_api_key` — were only on
the *typed* client, so every one of those calls raised `AttributeError` in
production. The Console's Access tab had never worked, and the sign-in banner
read the failure as "the engine is unreachable" and drew nothing at all.

Every UI test passed throughout, because `FakeContentClient` implemented all
four. **A fake more capable than the thing it stands for turns a whole suite
green over a broken product**, and no amount of behavioural testing catches it:
the fake is what the tests exercise.

So this compares three surfaces against each other — what the apps call, what
the real client offers, what the fake offers — and fails on any gap. It is
mechanical on purpose: the danger was never writing a method, it was forgetting
one.

And because the list of *where* a surface calls its client is itself written by
hand, that list is checked against the code too: a caller nobody scans reads
exactly like a caller with nothing to find.
"""

import re
from pathlib import Path

import pytest
from content_sdk.compat import ContentClient

REPO = Path(__file__).resolve().parents[2]

SDK = REPO / "packages" / "python-sdk" / "content_sdk"

# Where a surface can call its client: the three apps, plus the shared helpers
# in the SDK that take a client and call it on the apps' behalf.
CALLERS = [
    REPO / "apps" / "web-studio" / "app.py",
    REPO / "apps" / "web-admin" / "app.py",
    REPO / "apps" / "web-hometube" / "app.py",
    SDK / "signin.py",
    SDK / "legal.py",
    SDK / "notifications.py",
    SDK / "quota.py",
    SDK / "uploads.py",
]

CALL = re.compile(r"\bclient\.([a-z_][a-z0-9_]*)\s*\(")

# A `client.verb()` in these two is a docstring example of the **typed** client
# (`content_sdk.ContentClient`), not a call a surface makes through the compat
# one — `generate`, `get_capabilities` and `upload_file` are typed-only verbs
# and would fail the guard for being exactly what they are supposed to be.
NOT_A_SURFACE_CALLER = {
    "__init__.py": "usage examples for the typed client, not surface calls",
    "client.py": "the typed client's own docstrings",
}


def _called() -> set[str]:
    names: set[str] = set()
    for path in CALLERS:
        if path.exists():
            names |= set(CALL.findall(path.read_text()))
    return names


def _method_names(cls) -> set[str]:
    return {name for name in dir(cls) if not name.startswith("_")}


def test_the_surfaces_call_nothing_the_client_does_not_have():
    missing = sorted(_called() - _method_names(ContentClient))
    assert not missing, (
        f"the UIs call {missing} on content_sdk.compat.ContentClient, "
        "which does not define them — every such call raises AttributeError "
        "in production while the tests pass against the fake"
    )


def test_the_fake_is_never_more_capable_than_the_real_client():
    """The half that would have caught the original bug.

    A fake that answers a call the real client cannot make is a test suite
    reporting on a product that does not exist.
    """
    from conftest import FakeContentClient

    # The fake's own bookkeeping, not a client method: the harness records
    # every instance so a test can assert how a surface built it.
    harness_only = {"instances"}

    extra = sorted(
        _method_names(FakeContentClient) - _method_names(ContentClient) - harness_only
    )
    assert not extra, (
        f"FakeContentClient offers {extra}, which the real client does not. "
        "Either add them to content_sdk.compat.ContentClient or drop them "
        "from the fake — a fake ahead of the client hides a broken surface"
    )


def test_every_sdk_helper_that_calls_a_client_is_actually_scanned():
    """The guard above is only worth the completeness of its caller list.

    `CALLERS` is written by hand, and a hand-written list of "everything that
    calls a client" is the same shape of thing as the hand-written client this
    file exists to police — it drifts by omission, silently, and a file nobody
    scans is indistinguishable from a file with nothing to find. It had already
    drifted: `quota.py` calls `client.usage()` on the sidebar's behalf and was
    absent, so the one test standing between the surfaces and an
    `AttributeError` in production was not reading it. Nothing was broken by it
    — `usage` happens to exist on the compat client — which is precisely why it
    could sit there unnoticed.

    So the list is checked against the code rather than trusted: every SDK
    module that calls a client is scanned, or is named here with its reason.
    """
    callers = {path.name for path in CALLERS}
    helpers = {
        path.name
        for path in sorted(SDK.rglob("*.py"))
        if CALL.search(path.read_text(encoding="utf-8"))
    }
    unscanned = sorted(helpers - callers - set(NOT_A_SURFACE_CALLER))
    assert not unscanned, (
        f"{unscanned} call a client but are not in CALLERS, so "
        "test_the_surfaces_call_nothing_the_client_does_not_have never reads "
        "them — add them to CALLERS, or to NOT_A_SURFACE_CALLER with a reason"
    )


def test_every_exemption_still_names_a_real_file():
    """A stale exemption is how the next unscanned caller gets waved through."""
    for name in NOT_A_SURFACE_CALLER:
        path = SDK / name
        assert path.exists(), f"{name} is exempted but no longer exists"
        assert CALL.search(path.read_text(encoding="utf-8")), (
            f"{name} no longer calls a client; drop its exemption"
        )


@pytest.mark.parametrize(
    "name", ["whoami", "api_keys", "create_api_key", "revoke_api_key"]
)
def test_the_four_that_were_missing(name):
    """Named one by one, so the regression reads as itself in a failure."""
    assert hasattr(ContentClient, name)


def test_the_sidebars_usage_call_exists():
    """`quota.py` renders the quota sidebar in all three surfaces through this
    one verb, and it was the call the caller list had stopped reading."""
    assert hasattr(ContentClient, "usage")
