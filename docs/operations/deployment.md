# Deployment

The accepted state of the deployment. Single-host, Docker Compose, four
services: the engine and the console always run, the download UIs are selected
by `COMPOSE_PROFILES` in `.env` (both by default).

Two equivalent compose files describe it: the repository root's
`docker-compose.yml` (with `build:` blocks, for clones) and
[`deploy/docker-compose.yml`](../../deploy/docker-compose.yml) — its
build-free twin for installs from the published images, no source tree
needed (the README's quick start). `tests/test_deploy_compose.py` keeps
them in lockstep.

## Container user and mounted state

The engine image starts as root, adopts the directories mounted into it, then
drops to the unprivileged `content` user (uid 1000) before running anything —
`docker compose exec content ps` shows the engine as `content`.

That startup step exists because Docker creates a missing bind-mount source
directory as `root:root`, which made a first `docker compose up -d` in an
empty folder fail with *"container content is unhealthy"* on Linux (v0.3.1).
`/data` is always adopted. The delivery library is adopted **only when it is
empty**: an existing library keeps its ownership, since rewriting the
ownership of an operator's media collection would be worse than the failure it
would avoid.

If delivery fails on a library owned by another user, the simple remedy is to
point `CONTENT_DELIVERY_DIR_HOST` at a directory you own.

Setting `user:` on the `content` service to match the library's uid/gid also
works, but **not on its own**: the startup step above only runs as root, so a
container started with an explicit `user:` never adopts `/data` either. On a
fresh install that leaves the engine unable to create its database — it exits
with `sqlite3.OperationalError: attempt to write a readonly database` and the
container never becomes healthy. If you take that route, pre-create the data
directory with the same ownership:

```bash
mkdir -p data && sudo chown 1026:1026 data     # the uid/gid you set in `user:`
```

Which is the manual step the adoption logic exists to spare you, so prefer the
first remedy unless the library's ownership is genuinely immovable.

## Topology

| Service | Role | Host port | Runs | Base |
| --- | --- | --- | --- | --- |
| `content` | The `/api/v1` API + the embedded worker (ADR 0007) | `${CONTENT_PORT:-8010}` → 8000 | always | `jauderho/yt-dlp` (yt-dlp + ffmpeg, + deno for the YouTube challenge) |
| `hometube` | HomeTube — the YouTube UI (a pure API client) | `${HOMETUBE_PORT:-8501}` → 8501 | `hometube` in `COMPOSE_PROFILES` | `python:3.12-slim` + `content-sdk` |
| `studio` | Content Studio — the general UI | `${STUDIO_PORT:-8502}` → 8501 | `studio` in `COMPOSE_PROFILES` | same |
| `console` | Content Console — the operations console | `${CONSOLE_PORT:-8503}` → 8501 | always | same |

The UIs reach the backend over the compose network (`http://content:8000`,
`CONTENT_API_URL`) through the SDK (`content_sdk`); the artifacts' **download
links** point at the host port
(`CONTENT_PUBLIC_API_URL=http://localhost:${CONTENT_PORT}`) because it is the
browser that follows them. Each UI waits for `content` to be *healthy*.

```bash
docker compose up -d --build              # everything in COMPOSE_PROFILES (.env):
                                          # engine + console + both UIs by default
docker compose up -d --build content      # the backend alone
```

### Image sizes, and why they are what they are

| Image | Size | What dominates it |
| --- | --- | --- |
| `content` (engine) | ~640 MB | the `jauderho/yt-dlp` base (yt-dlp, ffmpeg, deno and their Python deps: `curl_cffi` 36 MB, Pillow 20 MB, `Cryptodome` 7 MB) plus Typst at 46 MB. Content's own additions — FastAPI, uvicorn, pydantic, ReportLab — are about 12 MB. |
| the three UIs | ~700 MB each | Streamlit's dependency tree: **pyarrow 140 MB, pandas 75 MB, numpy 66 MB, pydeck 23 MB**. The app itself is one file. |

The counter-intuitive part is real: a thin Streamlit client is *bigger* than the
engine that carries yt-dlp, ffmpeg and a typesetter.

What is deliberately not done: pyarrow, pandas and numpy are **hard
dependencies of Streamlit**, not choices. HomeTube and Studio never touch a
dataframe and could in principle run without them, but Content Console does
(`st.dataframe`), Streamlit imports pandas on paths beyond the dataframe API,
and uninstalling a framework's own dependencies to save space is the kind of
cleverness that fails at runtime rather than at build time. The ~215 MB stays.

What is done, because it is free: the UI images install with `--no-compile` and
set `PYTHONDONTWRITEBYTECODE`, which keeps ~98 MB of `.pyc` out of the layers we
own (the interpreter compiles on first import instead — once, in a server that
runs for days). The backend image already did this. Note that deleting files
that come from a *base* layer — pip, for instance — reclaims nothing, because
the base layer still carries them.

### Prebuilt images, or a local build

Every version tag publishes four multi-arch images (amd64 + arm64) to GHCR:

```text
ghcr.io/latentnoise/content            the engine
ghcr.io/latentnoise/content-hometube   HomeTube
ghcr.io/latentnoise/content-studio     Content Studio
ghcr.io/latentnoise/content-console    Content Console
```

Compose names them, so nothing has to be built:

```bash
docker compose pull        # fetch the published images
docker compose up -d       # start, no build step
```

Tags follow the release: `0.1.0`, `0.1`, `0` and `latest` (a pre-release gets
its exact tag only). Pin one with `CONTENT_VERSION=0.1.0` in `.env`. Keeping
`--build` instead is always valid — the `build:` sections stay, so a clone
builds from source without touching the registry.

The same command is also the update path: after changing code or pulling a new
version, it rebuilds images from the tree and recreates only the containers
whose image changed (`make docker-update` wraps it, with orphan cleanup, and
prints what is running). Data in `./data` is a bind mount and survives.

Which download UIs start is **one line in `.env`**, no compose flags to learn:
`COMPOSE_PROFILES=hometube,studio` (the `.env.example` default),
`COMPOSE_PROFILES=hometube`, or `COMPOSE_PROFILES=studio`. The engine and the
console are not listed there because they always run.

## Configuration (a root `.env`, not versioned)

| Variable | Default | Role |
| --- | --- | --- |
| **🔌 Services & ports** | | |
| `COMPOSE_PROFILES` | `hometube,studio` | Which download UIs start (`hometube`, `studio`, or both); the engine and the console always run |
| `CONTENT_PORT` / `HOMETUBE_PORT` / `STUDIO_PORT` / `CONSOLE_PORT` | 8010 / 8501 / 8502 / 8503 | Host ports |
| `CONTENT_MAX_CONCURRENT_JOBS` | 2 | Worker concurrency |
| `CONTENT_COLLECTION_MEMBER_CONCURRENCY` | 2 | Playlist members downloading at once **within one job** — a politeness bound toward the provider, not a throughput dial; 1 = strictly sequential. It multiplies with `CONTENT_MAX_CONCURRENT_JOBS`: the defaults allow up to 4 simultaneous downloads from one host |
| `CONTENT_STEP_TIMEOUT_SECONDS` | 3600 | Per-step timeout |
| **🌐 Network & access** | | |
| `CONTENT_ALLOW_PRIVATE_NETWORKS` | false | SSRF guard (URLs pointing at private IPs) |
| `CONTENT_CORS_ORIGINS` | — | Allowed browser origins (CORS). Empty = no CORS header; curl/SDK/scripts are **never** affected |
| `CONTENT_CREDENTIALS` | — | `id=path` (cookies), see below |
| **📦 Storage & delivery** | | |
| `CONTENT_DELIVERY_DIR` | `<data>/delivery` | The root of the delivery media library (see below) |
| `CONTENT_DELIVERY_DEFAULT` | `false` (compose: `true`) | Deliver **every** artifact into the library by default (ADR 0018); a request can refuse with `delivery.mode: "none"` |
| `CONTENT_TMP_ROOT` | `<data>/tmp` | The root of disposable files ([storage.md](../storage.md)) |
| `CONTENT_CACHE_ROOT` | `<data>/cache` | The cache root (reserved) |
| `CONTENT_CACHE_ENABLED` | `false` (compose: `true`) | URL JSON cache + video reuse ([storage.md](../storage.md), ADR 0010) |
| `CONTENT_ANALYSIS_TTL_HOURS` | `72` | How long a URL analysis is cached (3 days) |
| `CONTENT_UPLOADS_ROOT` | `<data>/uploads` | Where client uploads land (ADR 0020) |
| `CONTENT_MAX_UPLOAD_BYTES` | 2 GiB | Per-upload ceiling, counted while streaming rather than trusted from the header |
| `CONTENT_UPLOADS_TOTAL_BYTES` | 20 GiB | Quota for the whole upload store |
| `CONTENT_UPLOAD_TTL_HOURS` | `24` | Expiry, from an upload's last use |
| **🗣️ Language preferences** | | |
| `CONTENT_LANGUAGE_PRIMARY` | — | The language this installation speaks. Ordered first (after the original voice) and pre-selected in the UIs, for **audio and subtitles** |
| `CONTENT_LANGUAGES_SECONDARIES` | — | Secondary languages `en,es` — offered and pre-selected after the primary (audio + subtitles) |
| `CONTENT_VO_FIRST` | `true` | Original voice ahead of the primary language in the track order |
| `CONTENT_LANGUAGE_PRIMARY_INCLUDED_IN_SUBTITLES` | `true` (`.env.example`: `false`) | Whether the primary language is pre-checked among subtitles too. `false` excludes **only** the primary — the secondaries keep pre-filling, because someone fluent in `fr` does not need `fr` subtitles but wants the `en` ones |
| `CONTENT_UI_LANGUAGE` | `en` | The language the **interface** is written in (`en` or `fr`) — read by the UI containers, never by the engine. See below |
| **🧠 Providers & LLM runners** | | |
| `CONTENT_YTDLP_EXTRA_ARGS` | — | The operator's yt-dlp args (trusted), added to every call |
| `CONTENT_OLLAMA_URL` / `_MODEL` | host / auto | The **local** LLM for `summary`, `translation` and derived `chapters`. Empty model = the first installed one, resolved deterministically and recorded in provenance |
| `CONTENT_OLLAMA_MAX_CONTEXT` | `32768` | Ceiling on the context window the engine asks Ollama for. The window is sized per request from the prompt; this bounds it, because the memory is the daemon's. Ollama does not degrade gracefully past its window — it keeps **half** of it, so a prompt 2% too long loses 50% of the source. Raising this extends how long a recording can be summarised whole, at the cost of RAM where Ollama runs. Below `4096` the engine normally keeps that as a floor — a smaller window than the daemon would have chosen anyway buys nothing and clips short prompts — but it never raises the figure above the one set here: a ceiling under the floor is honoured as the ceiling. `0` hands the choice back to the daemon |
| `CONTENT_SPEECH_URL` | — | The **speech service** for transcription from audio: an OpenAI-audio-API server (the bundled `speech` profile / `speech.enabled`, speaches). Activates transcript/summary **from audio**. Served only on a **private network** — a public host is reported unavailable, never sent audio |
| `CONTENT_SPEECH_STT_MODEL` | `Systran/faster-whisper-small` | The transcription model the speech service must have installed; until it is, transcription reads as unavailable, not broken |
| `CONTENT_SPEECH_API_KEY` | — | Sent as a bearer token, if the speech service requires one |
| `CONTENT_WHISPER_MODEL` | `small` | In-process faster-whisper model, for a **non-container** install with the `[stt]` extra. The published image cannot carry it (Alpine) — use `CONTENT_SPEECH_URL` there |
| `CONTENT_ANTHROPIC_API_KEY` / `_MODEL` | — / `claude-sonnet-5` | The Anthropic **cloud** LLM for `summary`, `translation` and `chapters` (a key = active; excluded if `privacy.allow_cloud_providers:false`) |
| `CONTENT_OPENAI_API_KEY` / `_MODEL` | — / `gpt-4o-mini` | The OpenAI **cloud** LLM, same three operations |
| **📕 PDF rendering** | | |
| `CONTENT_PDF_RENDERER` | `auto` | Which PDF implementation runs: `auto` (Typst when healthy, else ReportLab), `typst`, or `reportlab`. A pinned renderer that is unusable fails the request rather than downgrading silently |
| `CONTENT_TYPST_BINARY` | `typst` | The Typst executable |
| `CONTENT_PDF_TEMPLATE` | `default` | Server-side template **name** (never a path or template source) |
| `CONTENT_PDF_MISSING_GLYPHS` | `replace` | What to do about characters no available font can draw: `replace` (substitute a visible placeholder), `error` (refuse the step), `warn` (render unchanged). Never silent — see [pdf-rendering.md](pdf-rendering.md) |
| `CONTENT_PDF_FONT` | *(empty)* | A TrueType font file or directory for `pdf` output, consulted when the text needs characters the built-in faces cannot draw. The image ships DejaVu (Latin, Greek, Cyrillic — **not** CJK). Characters no available font covers are handled per `CONTENT_PDF_MISSING_GLYPHS` |
| **⚖️ Licence & notifications** | | |
| `CONTENT_SOURCE_URL` | upstream repo | Where this deployment's source can be read, shown to its users |
| `CONTENT_RELEASE_CHECK_URL` | — | Release API polled for a newer version (empty = the banner is off) |
| `CONTENT_RELEASE_PAGE_URL` | — | Page the release notification links to |
| `CONTENT_RELEASE_CHECK_TTL_HOURS` | `6` | How long a release lookup is cached |
| `CONTENT_YTDLP_MAX_AGE_DAYS` | `0` (off) | Opt-in: age at which yt-dlp is flagged stale in the UIs |
| `CONTENT_UI_STATE_DIR` | *(temp dir)* | Where a UI remembers dismissed notifications |

### Language preferences, and the one that is not about the media

A worked example of the four language variables together — what a given source
ends up showing — is in
[HomeTube's README](../../apps/web-hometube/README.md#language-preferences-by-example).

`CONTENT_UI_LANGUAGE` answers a different question from those four: not which
tracks a file carries, but which language the **page** is written in. It changes
nothing about what gets produced, and it is only a default — a picker in the
sidebar overrides it per person, and `?lang=fr` on the address sets it for that
session, so a link can carry the language. A region tag (`fr-CH`) resolves to
`fr`; a value no build knows falls back to English rather than refusing to
start. Today it reaches **HomeTube** and **Studio**; the Console is still
English-only, and the shipped compose file deliberately does not pass it
there — a half-translated page reads worse than an English one.

## Delivery (the destination folder)

The delivery library is **where finished files end up for the user**. In the
compose deployment (`CONTENT_DELIVERY_DEFAULT=true`, ADR 0018) every artifact
is copied there automatically, under the name the engine computed from the
video/page itself (`display_filename`, ADR 0017) — no request field needed. A
request can refine (`delivery.folder`, `delivery.filename` as the family base
name) or refuse (`delivery.mode: "none"`); each artifact records where its
copy landed (`delivered_path`, relative to the root). With the policy off (the
bare-engine default), only explicit `delivery` intent is honored.

The host mount is **configurable**: `CONTENT_DELIVERY_DIR_HOST` (default
`./playground/output`, formerly HomeTube's `VIDEOS_FOLDER_DOCKER_HOST`) →
`/output` inside the container. Point it at your media library (NAS, homelab):
`GET /api/v1/folders` lists its existing subdirectories and the UIs offer them as
destinations.

## Direct API access

The REST API is **reachable by design**: any HTTP client — curl, the SDK, a
script, another service — always reaches the backend directly, with no mandatory
detour through the SDK or a UI. What *reachable* costs you depends on one
setting, `CONTENT_AUTH_MODE` (ADR 0030), and the default is the permissive one:

| `CONTENT_AUTH_MODE` | Who may call | |
| --- | --- | --- |
| `none` *(default)* | anyone who can reach the port | No credential is asked for and every request belongs to one implicit owner, `local` — the self-hosted contract of ADR 0024. **This is an unauthenticated API: whoever reaches it is the owner of everything on it.** |
| `token` | a valid credential, or nobody | Every route that touches user data answers **401** without one. Two carriers, one identity: a `Bearer` **API key** (minted with `POST /api/v1/auth/keys`, shown once) for a program, a **session cookie** for a browser (the sign-in door, ADR 0033). What stays open is the routes that report facts about the *installation* and hold nobody's data — `/api/v1/health`, `/system`, `/catalog`, `/config`, `/notifications`, `POST /capabilities` — plus the sign-in door itself, which has to run before anyone is known. |

So an instance exposed beyond the local network has two ways to stop being open,
and they compose: turn the engine's own door on, and/or put an authenticating
reverse proxy in front (see below). The door is the one that gives each person
their own jobs, artifacts and quota; the proxy is the one that works without a
mailer. ⚠️ `CONTENT_AUTH_MODE=token` needs a reachable mailer before you set it,
or nobody can sign in — read the *Signing in* block of `.env.example` first.

Neither mode is affected by the other guards, which never block access itself:
SSRF (`ALLOW_PRIVATE_NETWORKS`) only concerns *source* URLs,
`ALLOWED_INPUT_ROOTS` only `file` sources.

**Uploads sharpen the default mode.** `POST /api/v1/uploads` (ADR 0020) is the
first endpoint that lets a caller write bytes to the engine's disk: before it,
the worst an unauthenticated stranger on your network could do was make the
engine *fetch* something; now they can make it *store* something.
`MAX_UPLOAD_BYTES`, `UPLOADS_TOTAL_BYTES` and the TTL bound how much, and upload
ids are random enough that enumeration is impractical — but an id is identity,
not authorization: in `none` mode anyone who can reach the API can upload, and
anyone holding an id can reference it. Treat it as one more reason to close the
instance, either way above.

The one special case, and it is orthogonal to both modes: a **JavaScript client
in a browser** on another origin needs CORS — opt-in through
`CONTENT_CORS_ORIGINS` (disabled by default, which also blocks drive-by requests
from arbitrary sites).

## Cookies / authentication

The repository ships a **`config/` folder mounted read-only at `/config`** in
the backend container — the one place for external runtime files (cookies
today; another site's cookies or a custom PDF font tomorrow). Nothing in it is
ever committed or baked into an image. Full walkthrough:
[`config/README.md`](../../config/README.md).

The `youtube` credential is **declared by default** (`CONTENT_CREDENTIALS` in
`.env.example` and the compose fallback): cookies are all but required for
reliable YouTube in Docker, so instead of hiding the feature, the UIs flag
the missing file — with instructions — until it exists. The whole recipe:

1. Export a Netscape `cookies.txt` from a signed-in browser and save it as
   `config/youtube_cookies.txt` (the engine reads it at `/config/…`, the
   container side of the mount). From a clone,
   `make cookies FILE=~/Downloads/cookies.txt` does the copy — it checks the
   file looks like a Netscape export, keeps any previous one as
   `.previous`, and prints the next step.
2. `make docker-update`.

HomeTube's "🍪 Cookie Management" then shows "✅ ready" with the file's path
and last-refresh time; the Console's credentials card does the same. A
declared-but-missing file shows a "file not found" state instead of failing
silently at job time. `GET /api/v1/config` reports each credential's id,
path, presence and last-modified time — never the file's contents. Several
credentials: comma-separated `id=path` pairs; set the variable **empty** to
turn the feature off (the compose default only applies when it is unset).

The backend **copies** the cookie file to a writable location before passing it
to yt-dlp: yt-dlp rewrites the cookie jar on exit, so a `:ro` mount would cause
an error. The mount therefore stays read-only and your export is never
modified.

### When a download fails for want of cookies

Cookies expire, and an export made months ago stops working without
announcing itself. yt-dlp answers with "Sign in to confirm you're not a
bot", "This video is private" or an age-restriction refusal; Content
classifies those as `bot_detection` or `authentication_required` and — this is
the part worth knowing — **says which of three situations it is in**, in the
failure message on the step (and in the analysis error, if the URL fails
before a job even starts):

| Situation | What the message says |
| --- | --- |
| No credential configured at all | How to export a `cookies.txt` and point `CONTENT_CREDENTIALS` at it |
| A credential declared, but its file is not readable | That the download **ran anonymously**, and where the file was expected |
| Cookies were used and still refused | That they have most likely expired — export them again |

The middle row is the quiet one: `prepare_cookies` returns nothing when the
declared file is absent, so the attempt proceeds without cookies and fails
looking like an ordinary refusal. The UIs flag that state before you launch;
the message now says it at failure time too, which is what an API, CLI or MCP
caller sees. The analysis error also carries `details.cookies` as
`none | missing | used`, so a client can react without reading prose.

## yt-dlp freshness (important)

YouTube quickly breaks old versions of yt-dlp (the "n" challenge, signature
updates), and the base provides a JS runtime (deno) to solve the challenge. A
stale yt-dlp shows up as `analysis_failed` / `No video formats found`.

**The image does not update yt-dlp on its own, and rebuilding does not make it
newer.** The base is pinned to an exact release *and* its digest, and
`YTDLP_SELF_UPDATE` defaults to `false`, so `docker compose build content`
reproduces the version the pin names rather than fetching today's. That is
deliberate — an unconditional `yt-dlp -U` made the pin decoration, and a
regression could be neither reproduced nor attributed. The full policy, the
detection loop and the maintainer's bump procedure are
[`ytdlp-base-image.md`](ytdlp-base-image.md).

What an operator can do about freshness:

| | |
| --- | --- |
| Take whatever upstream published today, giving up reproducibility | `docker compose build content --build-arg YTDLP_SELF_UPDATE=true` |
| Follow a moving tag, which is what compose does by default | `docker compose pull && docker compose up -d`. A daily workflow rebuilds the current release on the newest upstream base whenever one appears and re-points `latest`, `X.Y` and `X` at it, so a `latest` instance is at most a day behind yt-dlp. `X.Y.Z` is never touched: pin it to stay on exactly what shipped |
| Be told when the one you run is ageing | `CONTENT_YTDLP_MAX_AGE_DAYS=<n>` makes the UIs warn past `<n>` days; off (`0`) by default, because age alone cannot tell "stale" from "the newest release, which happens to be weeks old" |

## Speech-to-text (optional)

Two runners implement `audio.transcribe`. Once either is available it
**automatically** activates the `transcript.from_audio` / `summary.from_audio`
variants (sources without subtitles, podcasts) — the catalog does not change, only
the inventory of implementations does (ADR 0013 R2/R7).

**The speech service — the one to use with containers.** A server beside the
engine that speaks the OpenAI audio API: [speaches](https://github.com/speaches-ai/speaches),
which does speech-to-text *and* text-to-speech in one container.

- Docker Compose: `docker compose --profile speech up -d`, then
  `CONTENT_SPEECH_URL=http://speech:8000` in `.env`.
- Helm: `speech.enabled: true` — the chart deploys it, downloads the models on
  first start, and wires `CONTENT_SPEECH_URL` by itself.
- Anything else that speaks the OpenAI audio API works, **on a private network**:
  audio is personal data, and the engine reports a public endpoint as unavailable
  rather than send recordings off the installation.

Measured on 2026-09-16: ~420 MiB idle with no model loaded; a loaded Whisper
`small` (int8) adds ~1 GiB and transcribes ~5× faster than real time on 2 CPU
cores. Models unload after a quiet spell (`SPEECH_MODEL_TTL`, 300 s).

**In-process faster-whisper — non-container installs only.** `pip install -e
".[stt]"` and `CONTENT_WHISPER_MODEL`. ⚠️ **`CONTENT_INSTALL_STT=true` does not
work with the published image**: it is Alpine, `ctranslate2` and `av` publish no
musl wheels, and the build ends in `ResolutionImpossible`. When both runners are
available, the speech service wins.

## Licence & source visibility

Content is source-available under **FSL-1.1-ALv2**. You may run it, modified or
not, at home or inside your organisation, and **nothing obliges you to publish
your changes or to offer anyone the source** — the AGPL §13 obligation that this
mechanism once discharged no longer applies.

The mechanism stays anyway, because a source-available project that hides its
source is worth less than one that shows it:

- `GET /api/v1/system` returns `license` and `source_url`;
- each UI shows `FSL-1.1-ALv2 · Source code` in its sidebar, using whatever the
  backend reports.

**If you deploy a modified Content, set `CONTENT_SOURCE_URL` to your own
repository.** It defaults to upstream, which is correct only for an unmodified
deployment — leaving it unchanged on a fork points your users at source that is
not the software they are running, and misinforms them. Setting it to empty
shows no link at all, which is honest; pointing it at someone else's source is
not. The UIs never hard-code the link precisely so this stays under the
operator's control.

## Notifications

The UIs show a dismissible banner at the top, driven by
`GET /api/v1/notifications`. The backend decides what is worth saying — it is
the only side that knows its own version and the version of the tools it runs —
and the UIs only render it.

There is one exception to "the backend decides", because it is the one fact
only a client can observe:

- **UI and backend versions differ.** At launch (once per browser session) each
  UI compares its own version against the backend's (`GET /api/v1/system`). A
  difference means a torn deployment — one image was updated and the other was
  not — and the banner says which side is behind and how to fix it
  (`docker compose pull`, then `up -d`). No variable, no outbound call; silent
  when the backend does not report a version.

The two things the backend can say:

- **A newer release is available.** Opt-in: set `CONTENT_RELEASE_CHECK_URL` to a
  release API (GitHub's `/releases/latest` and Forgejo's
  `/api/v1/repos/{owner}/{repo}/releases/latest` both answer the `tag_name`
  shape this expects) and `CONTENT_RELEASE_PAGE_URL` to the page the banner
  links to. Empty URL = no outbound call at all. Only **major/minor** releases
  notify; a patch bump stays silent so the banner keeps its meaning. The lookup
  is cached for `CONTENT_RELEASE_CHECK_TTL_HOURS`, so rendering a page never
  turns into an HTTP call.
- **yt-dlp is out of date.** Opt-in: set `CONTENT_YTDLP_MAX_AGE_DAYS` to a
  number of days (0, the default, keeps it silent). YouTube breaks old builds
  quickly and the symptom is an opaque `analysis_failed` / "No video formats
  found" — but age alone cannot tell "stale" from "newest available": the
  image pins the latest upstream release, which may itself be weeks old, so a
  default-on check would greet every fresh install with an unactionable
  warning. Upstream freshness is tracked on the maintainer's side (a weekly
  check files an issue — see
  [ytdlp-base-image.md](ytdlp-base-image.md)); users hear about it through
  Content releases. Enable the age check if you rebuild rarely and want the
  local reminder (see *yt-dlp freshness*).

The check is **failure-silent by contract**: an unreachable, slow, rate-limited
or malformed release endpoint produces no notification and no error — the page
renders exactly as it would without the feature.

Dismissals are remembered per installation in `CONTENT_UI_STATE_DIR` (a
directory under the system temp root by default) and are keyed by the target
version, so dismissing one release does not silence the next.

## Health & data

- Healthchecks: `content` on `/api/v1/health`, each Streamlit UI on
  `/_stcore/health`.
- **What `/api/v1/health` actually proves.** It pings the database and checks
  that the data directory is writable, answering `200 {"status":"ok","checks":…}`
  or `503 {"status":"degraded", …}` naming what failed. It stays green when
  ffmpeg, yt-dlp, Typst or an LLM are missing: those decide which *capabilities*
  resolve, which `/api/v1/capabilities` reports per source. "Not installed" and
  "broken" are different answers, and only the second should take a container
  out of rotation.
- **The UI healthchecks are liveness only.** A UI whose `CONTENT_API_URL` is
  unreachable still reports healthy and renders "Back-end unreachable at …",
  which is the most useful thing it can do; restarting it would not fix the
  engine. Compose already gates their startup on `content` being healthy
  (`depends_on: condition: service_healthy`). See D-47.
- Data persisted in `./data` (SQLite + artifacts + analysis cache). The database
  and the file storage **share this volume**, because the plan lives as a file
  snapshot beside the row that references it — separating them would let the two
  drift apart.
