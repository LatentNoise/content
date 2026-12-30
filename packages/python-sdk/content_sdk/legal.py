"""The licence and the source link, shown to the people using an instance.

Content is source-available under FSL-1.1-ALv2. Unlike the AGPL this footer once
discharged, the licence imposes no duty to offer anyone the source — the link is
kept because a source-available project that hides its source is worth less than
one that shows it. Someone who can see what an instance runs can audit it, and
that is the point of publishing the code at all.

The link is whatever the *backend* reports (`GET /api/v1/system` → `source_url`,
configured by `CONTENT_SOURCE_URL`), never a constant compiled into the UI. That
distinction is the whole point: an operator running a fork points the setting at
their own source, and their users get a link that is actually true. Hard-coding
upstream here would make every modified deployment tell its users something
false.

Shared through the SDK for the same reason the notification bar is (D-21): three
UIs, one implementation.
"""

from __future__ import annotations

from typing import Any

from content_sdk.i18n import t

__all__ = ["render_streamlit_footer", "source_offer"]

_LICENSE = "FSL-1.1-ALv2"
_SOURCE_OFFER_KEY = "_content_source_offer"


def _system(client: Any) -> dict | None:
    """What the instance reports about itself, or ``None`` if it did not answer.

    Separated from `source_offer` so the footer can tell "the backend said it
    has no source URL" from "the backend said nothing" — the first is a cacheable
    answer, the second must be retried.
    """
    try:
        system = client.system()
    except Exception:  # noqa: BLE001 - the footer must never break a page
        return None
    return system if isinstance(system, dict) else None


def _offer_from(system: dict | None) -> tuple[str, str]:
    if system is None:
        return _LICENSE, ""
    return str(system.get("license") or _LICENSE), str(system.get("source_url") or "")


def source_offer(client: Any) -> tuple[str, str]:
    """``(licence, source_url)`` as reported by the instance.

    Falls back to ``(FSL-1.1-ALv2, "")`` when the backend is unreachable or
    predates the field: a missing link is a degraded footer, never a broken page.
    """
    return _offer_from(_system(client))


def _source_offer_once(client: Any, session_state) -> tuple[str, str]:
    """``source_offer`` resolved once per browser session.

    A Streamlit script re-runs top to bottom on every click and the footer is
    drawn on every run, so without this each interaction with *any* widget —
    ticking an output, switching a source type — costs a `/system` round-trip
    before the page redraws, for a licence and a link that cannot change while
    somebody is looking at the page. Same reasoning and same session-scoped
    shape as `signin._engine_facts` and `notifications._backend_version`, which
    is also what keeps the three surfaces consistent.

    A backend that did not answer is *not* cached: one that was still starting
    when the page first loaded gets another chance on the next rerun, instead of
    showing the bare fallback licence for the rest of the session.
    """
    cached = session_state.get(_SOURCE_OFFER_KEY)
    if isinstance(cached, tuple) and len(cached) == 2:
        return cached
    system = _system(client)
    offer = _offer_from(system)
    if system is not None:
        session_state[_SOURCE_OFFER_KEY] = offer
    return offer


def render_streamlit_footer(client: Any) -> None:
    """Render the licence + source link. Call it inside `st.sidebar`."""
    import streamlit as st  # lazy: only Streamlit consumers pay for this

    license_id, url = _source_offer_once(client, st.session_state)
    if url:
        st.caption(f"{license_id} · [{t('legal.source_code')}]({url})")
    else:
        # No URL configured: still state the licence rather than say nothing.
        st.caption(license_id)
