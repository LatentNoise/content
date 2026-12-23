"""Two workflows file yt-dlp issues, and they must not share a dedupe key.

The watcher (`ytdlp-base-check.yml`) dedupes on its label *alone*: it takes the
first open issue carrying `ytdlp-base-update` and edits it. It cannot do better,
because its title names the available version, so the title moves every time
upstream does and can never identify the thread it is meant to update. That
makes the label its exclusive property.

The daily refresh (`ytdlp-refresh.yml`) also files an issue — a different
finding, that the released tree no longer *builds* on the offered base — and it
dedupes by title, which is stable. For a while both used `ytdlp-base-update`,
and the consequence arrived on 2026-12-21: at 13:34 the refresh opened #107
("v0.8.5 cannot be rebuilt on the current yt-dlp base"); at 15:13 the watcher
picked it up as the newest issue under the shared label and renamed it to
"yt-dlp 2026.12.12 available (pinned: 2026.08.19)", replacing the body. The
GitHub event log on #107 records the rename.

Three things broke at once. The refresh's finding vanished for a day. The
refresh's next run could no longer match its own title, so it opened #108
instead of editing. And #100 — the watcher's genuine thread since October — was
no longer the newest, so it stopped being updated and became the permanent
duplicate that the workflow's own header comment promises never to create.

This guard closes the class: the day someone gives a third workflow the
watcher's label, or points the refresh back at it, a red test says so.

Standard library only, deliberately: the root suite runs in the plain test venv,
which carries no YAML parser.
"""

from __future__ import annotations

import pathlib
import re

WORKFLOWS = pathlib.Path(__file__).resolve().parents[1] / ".github/workflows"

WATCHER = WORKFLOWS / "ytdlp-base-check.yml"
REFRESH = WORKFLOWS / "ytdlp-refresh.yml"

# `LABEL="…"` as the workflows assign it, plus any label handed straight to the
# gh CLI, so a rewrite that drops the variable is still seen.
_LABEL_ASSIGNED = re.compile(r'^\s*LABEL="([^"]+)"', re.MULTILINE)
_LABEL_FLAG = re.compile(r'--label\s+"?([A-Za-z0-9][\w.-]*)"?')


def _labels_filed_by(workflow: pathlib.Path) -> set[str]:
    text = workflow.read_text(encoding="utf-8")
    labels = set(_LABEL_ASSIGNED.findall(text))
    # `--label "$LABEL"` resolves to the assignment above; anything literal is
    # a label this workflow files under in its own right.
    labels |= {m for m in _LABEL_FLAG.findall(text) if not m.startswith("$")}
    return labels


def test_both_workflows_are_still_there_filing_issues():
    """If a rename silently empties this test, it stops guarding anything."""
    for workflow in (WATCHER, REFRESH):
        assert workflow.is_file(), f"{workflow.name} is gone — this guard is stale"
        assert _labels_filed_by(workflow), f"{workflow.name} files under no label"


def test_the_watcher_owns_its_label_alone():
    """The #107 case: a shared label means the watcher rewrites the other's issue."""
    shared = _labels_filed_by(WATCHER) & _labels_filed_by(REFRESH)
    assert not shared, (
        "ytdlp-base-check.yml dedupes on its label alone, so it adopts and "
        f"rewrites any other issue carrying it. Shared with ytdlp-refresh.yml: "
        f"{sorted(shared)}"
    )


def test_the_watcher_still_dedupes_on_the_label_it_owns():
    """The premise of the test above: label-only dedupe is why exclusivity matters."""
    text = WATCHER.read_text(encoding="utf-8")
    assert 'LABEL="ytdlp-base-update"' in text
    assert "gh issue list --state open --label" in text
    # Its lookup must not be narrowed by title: the title carries the version.
    assert "in:title" not in text


def test_the_refresh_dedupes_by_title_under_its_own_label():
    """Its title is stable, so title+label is what keeps #108 from recurring."""
    text = REFRESH.read_text(encoding="utf-8")
    assert 'LABEL="ytdlp-refresh-blocked"' in text
    assert "in:title" in text
