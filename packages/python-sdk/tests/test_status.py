"""`content_sdk.status` — the status vocabulary the three UIs share.

The module existed with no test module of its own: `capability_display`,
`job_label` and the ranking branch of `better_status` were executed by nothing
in the repository, in either the SDK's suite or `make test-ui`. That is how the
step half of `JOB_STATUS_DISPLAY` stayed missing — a table serving two
vocabularies with only one of them covered.

The cross-boundary half of the invariant (every status the *engine* can emit
has an entry here) lives in `tests/test_status_vocabulary.py`: the SDK must not
import the backend, so the guard that compares the two sides belongs to the
root suite. What is checked here is this module's own behaviour.
"""

from __future__ import annotations

import pytest
from content_sdk import i18n, status

# `content.domain.job.StepStatus` minus `JobStatus` — written out rather than
# imported, because the SDK must not depend on the engine (ADR 0015). The root
# suite is what keeps this list honest against the domain.
STEP_ONLY_STATUSES = ("pending", "ready", "skipped")


@pytest.fixture
def french(monkeypatch):
    monkeypatch.setattr(i18n, "current_language", lambda: "fr")


@pytest.mark.parametrize("value", STEP_ONLY_STATUSES)
def test_a_step_status_is_rendered_from_the_table_and_not_from_the_fallback(value):
    """The defect: all three UIs call `display` on a step's status.

    The invariant is that the **lookup hits**, not that the tuple is unique —
    `pending` deliberately shares `created`'s look, which is itself the
    fallback's grey dot. What was wrong is that nothing was looked up at all,
    which is also what made the word untranslated.
    """
    assert value in status.JOB_STATUS_DISPLAY
    assert status.display(value) == status.JOB_STATUS_DISPLAY[value]


def test_a_skipped_step_does_not_look_like_a_step_that_has_not_started():
    """The one of the three that had to gain its own icon.

    `skipped` is the normal outcome of an optional step under `best_effort`;
    reading it as "not started yet" is the wrong answer for a job that has
    already finished.
    """
    assert status.display("skipped") != status.display("pending")
    assert status.display("skipped") != status.display("cancelled")


def test_a_step_twin_looks_like_its_job_state():
    """`pending`/`ready` are deliberately not new looks — the module's rule is
    that one state does not change appearance between surfaces, and these are
    the same waiting as `created`/`queued`."""
    assert status.display("pending") == status.display("created")
    assert status.display("ready") == status.display("queued")


@pytest.mark.parametrize("value", STEP_ONLY_STATUSES)
def test_a_step_status_is_translated_like_every_other(value, french):
    label = status.job_label(value)
    assert label != value, f"{value} reaches a French page as the English word"


def test_job_label_translates_and_keeps_the_contract_word_out_of_sight(french):
    assert status.job_label("running") == "en cours"
    assert status.job_label("skipped") == "ignorée"


def test_job_label_falls_through_to_the_raw_status_for_an_unknown_one():
    """docs/contract.md §9: new values are additive, so a client must render a
    status it has never heard of rather than hide it."""
    assert status.job_label("restoring") == "restoring"
    assert status.job_label("") == ""


def test_display_never_raises_on_an_unfamiliar_status():
    assert status.display("restoring") == status.UNKNOWN_STATUS_DISPLAY
    assert status.capability_display("transmuted") == status.UNKNOWN_STATUS_DISPLAY


@pytest.mark.parametrize("value", sorted(status.CAPABILITY_STATUS_DISPLAY))
def test_every_capability_status_has_its_own_look(value):
    icon, colour = status.capability_display(value)
    assert (icon, colour) != status.UNKNOWN_STATUS_DISPLAY or value == "unknown"


def test_capability_and_job_vocabularies_stay_distinct():
    """ "derivable" is not "succeeded" — the module says so, and the two tables
    are the reason it stays true."""
    assert status.capability_display("derivable") != status.display("succeeded")


@pytest.mark.parametrize(
    ("current", "candidate", "expected"),
    [
        (None, "unavailable", "unavailable"),
        ("unavailable", "available", "available"),
        ("available", "unavailable", "available"),
        ("derivable", "available", "available"),
        ("available", "derivable", "available"),
        ("restricted", "unknown", "unknown"),
        # A status outside the table ranks 0: it never wins, and it never
        # erases one that did.
        ("derivable", "transmuted", "derivable"),
        (None, "transmuted", "transmuted"),
    ],
)
def test_better_status_folds_a_list_down_to_its_strongest(current, candidate, expected):
    assert status.better_status(current, candidate) == expected


def test_producible_includes_unknown_on_purpose():
    """The engine could not decide before execution; the honest answer is to
    let the attempt happen rather than hide the option."""
    assert status.is_producible("unknown")
    assert status.is_producible("available")
    assert not status.is_producible("restricted")
    assert not status.is_producible("unavailable")


@pytest.mark.parametrize(
    ("iso", "expected"),
    [
        (None, "—"),
        ("", "—"),
        ("not a date", "not a date"),
    ],
)
def test_ago_answers_without_raising_on_what_it_cannot_read(iso, expected):
    assert status.ago(iso) == expected


def test_ago_reads_the_four_scales_and_accepts_a_naive_timestamp():
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)

    def fmt(**delta):
        return status.ago((now - timedelta(**delta)).isoformat())

    assert fmt(seconds=5) == "5s ago"
    assert fmt(minutes=5) == "5m ago"
    assert fmt(hours=5) == "5.0h ago"
    assert fmt(days=5) == "5.0d ago"
    # `Z` and a naive timestamp both mean UTC — the engine emits the first and
    # a hand-written value can be the second.
    assert status.ago(now.strftime("%Y-%m-%dT%H:%M:%SZ")).endswith("s ago")
    assert status.ago(now.replace(tzinfo=None).isoformat()).endswith("s ago")
