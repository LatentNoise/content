"""The backend image must build on a base that ships no package manager.

On 2026-12-20 the upstream base (`jauderho/yt-dlp`) began deleting `apk-tools`
as the last step of its own build. The Dockerfile here called `apk add` twice,
so from that day every build answered `apk: not found` (exit 127) — on any pin
newer than the one in the file, and on the released tree the daily refresh
rebuilds, which is how `latest` stopped receiving a fresher yt-dlp and why
issue #108 could only be closed by a release.

`make validate` saw none of it, and could not have: nothing in the hermetic
suite builds an image, and CI builds one only on a tag. The first place this
would have failed is the release itself.

The fix borrows a statically linked apk from a pinned Alpine stage, through a
bind mount, for the one step that installs packages. These guards keep that
shape from eroding the way it was lost: one convenient `RUN apk add …` further
down the file builds perfectly on a base that still has apk, and breaks on the
next one that does not.

They are static, like `test_container_permissions.py`. The real behaviour is
verified by building the image, which is too slow for this suite.

Standard library only, deliberately: the root suite runs in the plain test venv.
"""

from __future__ import annotations

import pathlib
import re

DOCKERFILE = (
    pathlib.Path(__file__).resolve().parents[1] / "apps" / "backend" / "Dockerfile"
)

# `apk` as a command being run, not as a word in a path or a package name
# (`/etc/apk`, `apk-tools-static`, `/sbin/apk.static`).
_APK_CALL = re.compile(
    r"(?<![\w./-])apk\s+(?:--[\w-]+\s+)*(?:add|del|fix|update|upgrade)\b"
)
_HEREDOC = re.compile(r"<<-?\s*['\"]?(\w+)['\"]?")
_BORROWED = re.compile(
    r"--mount=type=bind,from=apk,source=/sbin/apk\.static,target=(\S+)"
)


def _instructions(text: str) -> list[tuple[str, str]]:
    """Each instruction as (KEYWORD, full text), continuations and heredocs included."""
    lines = text.splitlines()
    found: list[tuple[str, str]] = []
    i = 0
    while i < len(lines):
        stripped = lines[i].strip()
        if not stripped or stripped.startswith("#"):
            i += 1
            continue
        body = [lines[i]]
        while body[-1].rstrip().endswith("\\") and i + 1 < len(lines):
            i += 1
            body.append(lines[i])
        heredoc = _HEREDOC.search(body[0])
        if heredoc:
            while i + 1 < len(lines):
                i += 1
                body.append(lines[i])
                if lines[i].strip() == heredoc.group(1):
                    break
        found.append((stripped.split(None, 1)[0].upper(), "\n".join(body)))
        i += 1
    return found


def _stages(text: str) -> list[tuple[str, list[tuple[str, str]]]]:
    """The build stages in order, as (FROM line, the instructions that follow it)."""
    stages: list[tuple[str, list[tuple[str, str]]]] = []
    for keyword, body in _instructions(text):
        if keyword == "FROM":
            stages.append((body, []))
        elif stages:
            stages[-1][1].append((keyword, body))
    return stages


def _calls_apk(body: str) -> bool:
    code = "\n".join(
        line for line in body.splitlines() if not line.strip().startswith("#")
    )
    return bool(_APK_CALL.search(code))


def _final_stage() -> tuple[str, list[tuple[str, str]]]:
    return _stages(DOCKERFILE.read_text(encoding="utf-8"))[-1]


def test_the_image_is_still_built_on_the_ytdlp_base_and_still_installs_from_alpine():
    """If the file is reshaped so that nothing below applies, say so."""
    origin, instructions = _final_stage()
    assert "jauderho/yt-dlp:" in origin, (
        f"the final stage is no longer the yt-dlp base ({origin!r}) — "
        "this guard is stale"
    )
    assert any(
        keyword == "RUN" and _calls_apk(body) for keyword, body in instructions
    ), "the final stage installs nothing with apk any more — this guard is stale"


def test_every_apk_call_on_the_base_brings_its_own_apk():
    """The #108 case: a bare `apk add` only works while the base ships apk."""
    _, instructions = _final_stage()
    bare = [
        body.splitlines()[0]
        for keyword, body in instructions
        if keyword == "RUN" and _calls_apk(body) and not _BORROWED.search(body)
    ]
    assert not bare, (
        "these steps call an apk the base no longer ships (upstream removes it "
        "since 2026-12-20). Mount the static one from the `apk` stage: "
        "RUN --mount=type=bind,from=apk,source=/sbin/apk.static,target=/sbin/apk … "
        f"— offending: {bare}"
    )


def test_the_borrowed_apk_is_the_one_the_step_runs():
    """Mounted somewhere off PATH, `apk add` would look for the base's again."""
    _, instructions = _final_stage()
    targets = {
        match.group(1)
        for keyword, body in instructions
        if keyword == "RUN"
        for match in [_BORROWED.search(body)]
        if match
    }
    assert targets == {"/sbin/apk"}, (
        "the static apk must be mounted as /sbin/apk, the name the step calls; "
        f"got {targets}"
    )


def test_the_package_manager_is_borrowed_never_shipped():
    """Copying it in would undo, in our image, the hardening the base just did."""
    _, instructions = _final_stage()
    copied = [
        body.splitlines()[0]
        for keyword, body in instructions
        if keyword in ("COPY", "ADD") and re.search(r"--from=apk\b", body)
    ]
    assert not copied, f"apk must not be copied into the final image: {copied}"
    assert not any(
        keyword == "RUN" and re.search(r"\bapk-tools\b(?!-static)", body)
        for keyword, body in instructions
    ), "apk-tools must not be reinstalled into the final image"


def test_the_stage_that_supplies_apk_is_pinned_like_the_base():
    """A floating `alpine:latest` would be the one unpinned input of the build."""
    stages = _stages(DOCKERFILE.read_text(encoding="utf-8"))
    supplying = [
        (origin, instructions)
        for origin, instructions in stages
        if re.search(r"\bAS\s+apk\s*$", origin, re.IGNORECASE)
    ]
    assert len(supplying) == 1, "exactly one stage must be named `apk`"
    origin, instructions = supplying[0]
    assert re.search(
        r"^FROM\s+alpine:[\w.]+@sha256:[0-9a-f]{64}\s+AS\s+apk$", origin
    ), f"the apk stage must be an Alpine pinned by version and digest; got {origin!r}"
    assert any(
        keyword == "RUN" and "apk-tools-static" in body
        for keyword, body in instructions
    ), "the apk stage must install apk-tools-static — that is all it is for"
