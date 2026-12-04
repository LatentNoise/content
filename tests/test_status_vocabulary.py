"""Every status the engine can emit must have a look and a word in the SDK.

All three Streamlit UIs render a job's **steps** through the same two helpers
they render the job itself with — `content_sdk.status.display` for the icon and
`job_label` for the wording — and `content.domain.job` carries **two**
vocabularies: `JobStatus` (nine words) and `StepStatus`, which has three a job
never wears, `pending`, `ready` and `skipped`.

`JOB_STATUS_DISPLAY` carried the nine. So a step in any of the other three fell
through to `UNKNOWN_STATUS_DISPLAY` — the entry whose own comment says it is
*"what to show for a status this build has never heard of"* — and `job_label`
fell through to the raw contract word, which on a French installation is the
only English left on the page. The worst of the three is `skipped`: it is the
normal outcome of an optional step under `best_effort` and the reason a job
comes back `partially_succeeded`, and it looked exactly like a step that had
simply not started yet.

Neither side could see the gap: the domain does not know a renderer exists, and
the renderer's table is a flat literal with nothing tying it to the Literals it
serves. So the guard checks **both directions** — a status with no entry is a
hole in the interface, and an entry for no status is a label kept past a
rename.

Standard library only, and both sides are read as text rather than imported:
the root suite is a repository-coherence suite and must not depend on the
backend or the SDK being importable (`tests/test_contract_error_codes.py`
states the same rule for the same reason).
"""

from __future__ import annotations

import ast
import pathlib

REPO = pathlib.Path(__file__).resolve().parents[1]
DOMAIN = REPO / "apps" / "backend" / "content" / "domain" / "job.py"
STATUS = REPO / "packages" / "python-sdk" / "content_sdk" / "status.py"
LOCALES = REPO / "packages" / "python-sdk" / "content_sdk" / "locales"

#: `job_label` builds its key as `f"status.job.{status}"`, so the prefix is the
#: contract between that function and the catalogues.
KEY_PREFIX = "status.job."


def _module(path: pathlib.Path) -> ast.Module:
    assert path.is_file(), f"{path} is gone — the repository layout moved"
    return ast.parse(path.read_text(encoding="utf-8"))


def _assignments(path: pathlib.Path) -> dict[str, ast.expr]:
    """`name -> value node` for every top-level assignment, annotated or not."""
    found: dict[str, ast.expr] = {}
    for node in _module(path).body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            if node.value is not None:
                found[node.target.id] = node.value
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and node.value is not None:
                    found[target.id] = node.value
    return found


def _literal_members(path: pathlib.Path, name: str) -> set[str]:
    """The strings of a `Name = Literal["a", "b"]` alias."""
    node = _assignments(path).get(name)
    assert isinstance(node, ast.Subscript), f"{name} is no longer a Literal alias"
    members = ast.literal_eval(node.slice)
    return set(members if isinstance(members, tuple) else (members,))


def _dict_keys(path: pathlib.Path, name: str) -> set[str]:
    node = _assignments(path).get(name)
    assert isinstance(node, ast.Dict), f"{name} is no longer a dict literal"
    return {ast.literal_eval(key) for key in node.keys if key is not None}


def _catalogue_keys(language: str) -> set[str]:
    return _dict_keys(LOCALES / f"{language}.py", "TRANSLATIONS")


def _engine_statuses() -> set[str]:
    """Both vocabularies, because both reach the same two helpers."""
    return _literal_members(DOMAIN, "JobStatus") | _literal_members(
        DOMAIN, "StepStatus"
    )


def test_the_engine_still_publishes_two_vocabularies():
    """The premise of every assertion below, pinned so it cannot go silent.

    If the two Literals ever merge, the rest of this file still passes while
    testing something smaller than it claims to.
    """
    job = _literal_members(DOMAIN, "JobStatus")
    step = _literal_members(DOMAIN, "StepStatus")
    assert step - job == {"pending", "ready", "skipped"}
    assert job - step == {
        "created",
        "validating",
        "planning",
        "queued",
        "partially_succeeded",
    }


def test_every_status_has_a_look():
    """A status with no entry renders through the "never heard of it" fallback."""
    missing = _engine_statuses() - _dict_keys(STATUS, "JOB_STATUS_DISPLAY")
    assert not missing, (
        "no JOB_STATUS_DISPLAY entry, so these render as an unknown status: "
        f"{sorted(missing)}"
    )


def test_every_status_has_a_word_in_every_language():
    """`job_label` falls back to the raw contract word, which is not a label.

    English and French are checked separately rather than through
    `test_i18n.py`'s drift test: that one proves the two catalogues agree, and
    two catalogues can agree on a hole.
    """
    for language in ("en", "fr"):
        catalogue = _catalogue_keys(language)
        missing = {
            status
            for status in _engine_statuses()
            if f"{KEY_PREFIX}{status}" not in catalogue
        }
        assert not missing, (
            f"{language} has no {KEY_PREFIX}* entry for {sorted(missing)}, "
            "so a surface shows the raw contract word"
        )


def test_nothing_is_rendered_for_a_status_the_engine_cannot_emit():
    """The other direction: an entry kept past a rename is a dead promise."""
    statuses = _engine_statuses()
    stale_display = _dict_keys(STATUS, "JOB_STATUS_DISPLAY") - statuses
    assert not stale_display, (
        f"JOB_STATUS_DISPLAY renders statuses the engine cannot emit: "
        f"{sorted(stale_display)}"
    )
    for language in ("en", "fr"):
        labelled = {
            key.removeprefix(KEY_PREFIX)
            for key in _catalogue_keys(language)
            if key.startswith(KEY_PREFIX)
        }
        stale_labels = labelled - statuses
        assert not stale_labels, (
            f"{language} labels statuses the engine cannot emit: {sorted(stale_labels)}"
        )
