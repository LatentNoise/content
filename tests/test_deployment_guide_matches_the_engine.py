"""The operator's guide must not promise behaviour the engine does not have.

`docs/operations/deployment.md` is the one document a self-hoster reads before
exposing an instance, and two of its claims had been false for months — not
vaguely out of date, but the opposite of what the code does:

- **"The `content` image auto-updates yt-dlp at build time (`yt-dlp -U`)"**,
  with *"rebuild regularly to keep up with YouTube's changes"*. The base is
  pinned by digest and `YTDLP_SELF_UPDATE` has defaulted to `false` since the
  pin became real, so rebuilding reproduces the pinned version. An operator
  following that advice rebuilds, gets the same yt-dlp, and keeps meeting the
  `No video formats found` the paragraph warns about. The sibling document
  `ytdlp-base-image.md` carries a section titled *"yt-dlp does not self-update
  at build time"*, so the two guides in one folder contradicted each other.

- **"The REST API is open by design (no authentication in V1)"**, closing with
  *"the API provides no auth of its own"*. `CONTENT_AUTH_MODE=token` has existed
  since 0.8.0 (ADR 0030/0033) and 0.8.6 is what finally forwarded it through
  compose, so the engine ships exactly the door the guide says it does not have.
  The reading cost is asymmetric and that is why it is worth a guard: the
  sentence sends someone to build a reverse proxy they may not need, and it tells
  nobody that the default mode makes every caller the owner of everything.

Neither is catchable by reading the code, and neither moves the suite — which is
why the claims survived every night that ran it. These guards derive both sides
from source instead, in the shape the other root guards use.

Standard library only, deliberately: the root suite runs in the plain test venv.
"""

from __future__ import annotations

import pathlib
import re

REPO = pathlib.Path(__file__).resolve().parents[1]
DOCKERFILE = REPO / "apps" / "backend" / "Dockerfile"
CONFIG = REPO / "apps" / "backend" / "content" / "config.py"
DEPLOYMENT_GUIDE = REPO / "docs" / "operations" / "deployment.md"

# Release notes are a record of what shipped on a given day, not a description
# of the tree. A claim that was true for 0.6.0 stays in 0.6.0's notes.
HISTORICAL = ("releases",)

SELF_UPDATE_FLAG = "YTDLP_SELF_UPDATE"
# `yt-dlp -U` and the `-U` long form, as a command rather than as prose.
_SELF_UPDATE_CALL = re.compile(r"yt-dlp\s+(?:-U|--update)\b")


def _living_docs() -> list[pathlib.Path]:
    return [
        path
        for path in sorted((REPO / "docs").rglob("*.md"))
        if not any(part in HISTORICAL for part in path.relative_to(REPO / "docs").parts)
    ] + [REPO / "README.md", REPO / ".env.example"]


def test_the_self_update_flag_is_still_off_by_default():
    """Pins what the guides now assert. Flip the default and the docs lie the
    other way round — this is where you find out."""
    default = re.search(
        rf"^ARG\s+{SELF_UPDATE_FLAG}=(\S+)\s*$",
        DOCKERFILE.read_text(encoding="utf-8"),
        re.MULTILINE,
    )
    assert default, (
        f"{SELF_UPDATE_FLAG} is no longer a build arg of the backend image — "
        "this guard, and every doc that explains the pin, is stale"
    )
    assert default.group(1) == "false", (
        f"{SELF_UPDATE_FLAG} now defaults to {default.group(1)!r}. The image "
        "would fetch yt-dlp at build time again, which is what made the pin "
        "decoration — and docs/operations/deployment.md and "
        "ytdlp-base-image.md both state that it is off. Update them together."
    )


def test_a_document_promising_a_build_time_update_names_the_flag_that_gates_it():
    """The deployment guide's case: it described `yt-dlp -U` as what the image
    does, and never mentioned the flag that has been switching it off."""
    offenders = [
        str(path.relative_to(REPO))
        for path in _living_docs()
        if path.is_file()
        for text in [path.read_text(encoding="utf-8")]
        if _SELF_UPDATE_CALL.search(text) and SELF_UPDATE_FLAG not in text
    ]
    assert not offenders, (
        "these documents describe yt-dlp updating itself at build time without "
        f"naming {SELF_UPDATE_FLAG}, the build arg that defaults to false and "
        "makes it not happen. Say which it is, or say that a rebuild reproduces "
        f"the pin: {offenders}"
    )


def test_the_engine_still_has_a_door_of_its_own():
    """Stale guard for the one below."""
    config = CONFIG.read_text(encoding="utf-8")
    assert 'os.getenv("CONTENT_AUTH_MODE")' in config, (
        "the engine no longer reads CONTENT_AUTH_MODE — if authentication moved "
        "or went away, the guard below is stale"
    )
    assert '"token"' in config, (
        "CONTENT_AUTH_MODE no longer accepts 'token' — the deployment guide's "
        "two-mode table is stale"
    )


def test_the_deployment_guide_names_the_engines_own_door():
    """`CONTENT_AUTH_MODE` is the setting that decides who may call the API, so
    the document read before exposing an instance has to name it. It did not,
    and instead told the reader the API has no auth of its own."""
    guide = DEPLOYMENT_GUIDE.read_text(encoding="utf-8")
    assert "CONTENT_AUTH_MODE" in guide, (
        "docs/operations/deployment.md never names CONTENT_AUTH_MODE, the one "
        "setting that decides whether a caller needs a credential. A guide to "
        "exposing an instance that omits it leaves the reader with the "
        "permissive default and no idea there is another one."
    )
