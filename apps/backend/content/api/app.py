"""FastAPI application: the /api/v1 surface of the public contract.

Dependencies are injectable (store, providers, worker) so tests run hermetic
apps with fake providers — the pattern proven by HomeTube's create_app().
Run with::

    uvicorn content.api.app:app --host 0.0.0.0 --port 8000
"""

import asyncio
import json
import os
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from fastapi import (
    Depends,
    FastAPI,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
)
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import (
    FileResponse,
    JSONResponse,
    RedirectResponse,
    StreamingResponse,
)
from pydantic import BaseModel, ConfigDict, Field

from content import __version__
from content.analysis.cache import AnalysisJsonCache
from content.analysis.service import (
    AnalysisExpired,
    AnalysisNotFound,
    AnalysisService,
)
from content.api.auth import Identity, Operator
from content.api.auth_routes import build_auth_router, build_session_router
from content.application import quotas, retention
from content.application.collections import attach_collection_runner
from content.application.submit import submit_generation
from content.application.uploads import sweep_expired_uploads
from content.capabilities.facts import facts_from_analysis
from content.capabilities.inventory import describe_architecture
from content.capabilities.policy import (
    RequestConstraints,
    effective_policy,
    instance_policy_from_settings,
)
from content.capabilities.resolver import CapabilityResolver
from content.config import (
    ContentSettings,
    describe_environment,
    quota_wall_of,
    settings_from_env,
    surfaces_of,
)
from content.domain import errors as codes
from content.domain.capability import ResolvedCapability
from content.domain.errors import RequestRejected, ValidationIssue
from content.domain.job import JOB_TERMINAL
from content.domain.request import GenerationRequest, SourceDescriptor
from content.execution.executor import JobExecutor
from content.execution.worker import JobQueue
from content.mail import build_mailer
from content.naming.engine import suggest_base_name
from content.naming.sanitize import sanitize_filename
from content.notifications import build_notifications
from content.persistence.store import Store, new_id
from content.planning.transformations import build_registry
from content.processors.chapters import ChaptersProcessor
from content.processors.pdf import ReportLabPdfProcessor, TypstPdfProcessor
from content.processors.synced_audio import SyncedAudioProcessor
from content.processors.transcript import TranscriptProcessor
from content.providers.base import ProviderRegistry
from content.providers.cloud_llm import CloudSummarizer
from content.providers.documents import DocumentProvider
from content.providers.ffmpeg import FfmpegProvider
from content.providers.ollama import OllamaProvider
from content.providers.speech import SpeechProcessor
from content.providers.webpage import WebPageProvider
from content.providers.whisper import WhisperProcessor
from content.providers.ytdlp import YtDlpProvider
from content.storage.layout import (
    DeliveryStore,
    JobStorage,
    UploadStore,
    UploadTooLarge,
    delivery_root_for,
)
from content.storage.migrate_layout import migrate_layout
from content.storage.paths import owner_storage_report, storage_report
from content.storage.roots import owner_roots, shared_roots, validate_layout


class AnalysisRequest(BaseModel):
    sources: list[SourceDescriptor] = Field(min_length=1)


class CapabilityConstraints(BaseModel):
    """Optional per-request overlay — may only restrict instance policies (R4)."""

    allow_cloud_providers: bool | None = None


class CapabilitiesRequest(BaseModel):
    """Inputs given **either** inline as ``sources`` **or** by reference to an
    addressable analysis via ``analysis_id`` — exactly one (ADR 0014)."""

    model_config = ConfigDict(
        json_schema_extra={
            "oneOf": [{"required": ["sources"]}, {"required": ["analysis_id"]}]
        }
    )

    analysis_id: str | None = Field(default=None, min_length=1)
    sources: list[SourceDescriptor] | None = Field(default=None, min_length=1)
    constraints: CapabilityConstraints | None = None


class SourceCapabilities(BaseModel):
    """The resolved public capabilities for one analyzed source (ADR 0013)."""

    source_id: str
    resource_type: str
    title: str
    # The base name the naming engine would give this source's artifacts
    # (ADR 0017) — a UI prefills its filename field with this editable
    # proposal instead of re-implementing the display profile client-side.
    suggested_filename: str = ""
    capabilities: list[ResolvedCapability]


class CapabilitiesResponse(BaseModel):
    analysis_id: str
    sources: list[SourceCapabilities]


class JobSubmitted(BaseModel):
    job_id: str
    status: str
    warnings: list[ValidationIssue] = Field(default_factory=list)


def _http_status_for(result_phase: str, error_codes: set[str]) -> int:
    if codes.IDEMPOTENCY_CONFLICT in error_codes:
        return 409
    return 422


def _public_path(loc: tuple, body: object) -> str:
    """Pydantic's `loc` as a path that actually addresses the submitted body.

    Two things have to be removed. `"body"` is a FastAPI artefact. Worse, a
    tagged union inserts the *discriminator value* as a segment, so a bad
    container on a video output came back as
    `outputs[0].video.options.container` — a path with no counterpart in the
    JSON the client sent, which is the opposite of useful in an error message.

    Rather than special-casing the known unions, each segment is walked against
    the real body and dropped when it does not exist there. That stays correct
    for whatever unions the contract grows later.
    """
    parts: list[str] = []
    cursor = body
    for segment in loc:
        if segment == "body":
            continue
        if isinstance(cursor, dict) and isinstance(segment, str):
            if segment not in cursor:
                continue  # a discriminator tag, not a key the client sent
            cursor = cursor[segment]
        elif isinstance(cursor, list) and isinstance(segment, int):
            cursor = cursor[segment] if segment < len(cursor) else None
        else:
            cursor = None  # cannot verify further; keep reporting what is left
        if isinstance(segment, int):
            parts.append(f"[{segment}]")
        else:
            parts.append(f".{segment}" if parts else str(segment))
    return "".join(parts)


def _reject_duplicate_source_ids(sources) -> None:
    seen: set[str] = set()
    for index, source in enumerate(sources):
        if source.id in seen:
            raise HTTPException(
                status_code=422,
                detail={
                    "valid": False,
                    "errors": [
                        {
                            "code": codes.DUPLICATE_ID,
                            "path": f"sources[{index}].id",
                            "message": f"Duplicate id '{source.id}' in sources.",
                        }
                    ],
                },
            )
        seen.add(source.id)


def _xor_source_input_error(code: str, message: str) -> HTTPException:
    return HTTPException(
        status_code=422,
        detail={
            "valid": False,
            "errors": [{"code": code, "path": "sources", "message": message}],
        },
    )


def _resolve_source_input(
    owner_id: str,
    sources: list[SourceDescriptor] | None,
    analysis_id: str | None,
    analysis_service: "AnalysisService",
) -> list[SourceDescriptor]:
    """Enforce the `sources` XOR `analysis_id` rule (ADR 0014) with stable codes,
    and resolve an `analysis_id` to its stored sources. Shared by /capabilities
    and /jobs so both accept the two input shapes identically."""
    if sources is not None and analysis_id is not None:
        raise _xor_source_input_error(
            codes.SOURCES_AND_ANALYSIS_ID_CONFLICT,
            "Provide exactly one of 'sources' or 'analysis_id', not both.",
        )
    if sources is None and analysis_id is None:
        raise _xor_source_input_error(
            codes.SOURCES_OR_ANALYSIS_ID_REQUIRED,
            "Provide exactly one of 'sources' or 'analysis_id'.",
        )
    if analysis_id is not None:
        try:
            return analysis_service.sources_for_analysis(owner_id, analysis_id)
        except AnalysisNotFound as exc:
            raise HTTPException(
                status_code=404,
                detail={"code": codes.ANALYSIS_NOT_FOUND, "message": str(exc)},
            ) from exc
        except AnalysisExpired as exc:
            raise HTTPException(
                status_code=410,
                detail={"code": codes.ANALYSIS_EXPIRED, "message": str(exc)},
            ) from exc
    return list(sources)


def _drain_upload(uploads, upload_id: str, filename: str, source, settings) -> dict:
    """Copy an uploaded file to the upload store, enforcing the size limit.

    ``source`` is Starlette's `UploadFile.file` — a spooled temporary file, so
    the read side is ordinary blocking I/O and this runs in a worker thread to
    keep the event loop free while a large upload lands.

    Honest about what the limit does: Starlette has already buffered the body
    (to memory, then to a temp file past its threshold) before this runs, so
    the check bounds what the engine *stores*, not what it receives. Refusing
    earlier means a middleware reading Content-Length and the raw stream; worth
    doing before this is exposed to anything untrusted, and out of scope here.
    """
    return uploads.write_stream(
        upload_id,
        filename,
        iter(lambda: source.read(1024 * 256), b""),
        limit=settings.max_upload_bytes,
    )


def _upload_view(row: dict) -> dict:
    """The public shape of an upload. Never the stored path: the id is the
    address, and a filesystem path would leak the layout and invite clients to
    build their own."""
    return {
        "upload_id": row["id"],
        "filename": row["filename"],
        "media_type": row["media_type"],
        "size_bytes": row["size_bytes"],
        "sha256": row["sha256"],
        "created_at": row["created_at"],
    }


def create_app(
    settings: ContentSettings | None = None,
    *,
    store: Store | None = None,
    providers: ProviderRegistry | None = None,
    start_worker: bool | None = None,
    mailer=None,
) -> FastAPI:
    settings = settings or settings_from_env()
    # None means "ask the configuration"; an explicit argument still wins, so
    # a test can pin the behaviour whatever the environment says.
    if start_worker is None:
        start_worker = settings.worker_enabled
    store = store or Store(settings.db_path)
    if providers is None:
        summarizers: list = [
            OllamaProvider(
                settings.ollama_url,
                settings.ollama_model,
                settings.ollama_max_context,
            )
        ]
        if settings.anthropic_api_key:
            summarizers.append(
                CloudSummarizer(
                    "anthropic", settings.anthropic_api_key, settings.anthropic_model
                )
            )
        if settings.openai_api_key:
            summarizers.append(
                CloudSummarizer(
                    "openai", settings.openai_api_key, settings.openai_model
                )
            )
        providers = ProviderRegistry(
            # Order here is irrelevant: precedence comes from each provider's
            # analysis_priority, so yt-dlp always gets a URL first.
            [
                YtDlpProvider(),
                FfmpegProvider(),
                DocumentProvider(),
                WebPageProvider(),
            ],
            processors=[
                TranscriptProcessor(),
                ChaptersProcessor(),
                WhisperProcessor(settings.whisper_model),
                # The other audio.transcribe: a speech service next to the
                # engine. It wins when configured ("speech" < "whisper").
                SpeechProcessor(
                    settings.speech_url,
                    settings.speech_stt_model,
                    settings.speech_api_key,
                ),
                # Both implementations of document.render_pdf are registered;
                # the planner picks one per job and records it in the plan.
                TypstPdfProcessor(
                    settings.typst_binary, settings.pdf_font, settings.pdf_template
                ),
                ReportLabPdfProcessor(settings.pdf_font),
                SyncedAudioProcessor(),
                *summarizers,
            ],
        )
    # Identity is resolved once, here, and injected into every route that
    # touches user data. `owner` below is a FastAPI dependency: adding a route
    # without it is what tests/test_route_ownership.py refuses to let happen.
    identity = Identity(settings.auth_mode, store=store, settings=settings)
    owner = Depends(identity)
    # Operating the machine is a privilege on top of being a user, not a
    # separate credential: same sign-in, one extra capability.
    operator = Depends(Operator(identity, store))
    analysis_service = AnalysisService(store, providers, settings)
    # A collection orchestrates the canonical pipeline for its members
    # (ADR 0019), so its runner needs the analysis service and the very
    # registry it joins — hence attached here rather than constructed above.
    attach_collection_runner(providers, analysis_service, settings)
    capability_resolver = CapabilityResolver(build_registry(providers), providers)
    executor = JobExecutor(store, settings, providers)

    def _housekeeping() -> dict:
        """One chore per sweep tick: expired uploads, old jobs, dead credentials.

        Retention runs here rather than on its own timer because it is the same
        kind of work — unattended, failure-tolerant, and irrelevant to latency.
        A second loop would be a second thing to reason about for no gain.

        Each chore reports only when it did something, so a quiet tick stays
        one short line in the log rather than three zeroes.
        """
        swept = sweep_expired_uploads(store, settings)
        reclaimed = retention.sweep_all(store=store, settings=settings)
        if reclaimed.get("jobs"):
            swept = {**swept, "retention": reclaimed}
        credentials_swept = retention.sweep_expired_credentials(store=store)
        if credentials_swept.get("rows"):
            swept = {**swept, "credentials": credentials_swept}
        return swept

    # Housekeeping runs beside the queue: uploads nobody referenced within
    # their TTL are collected, which ADR 0020 promised and 0.5.0 did not do.
    queue = JobQueue(
        store,
        executor.execute,
        settings.max_concurrent_jobs,
        sweeper=lambda: _housekeeping(),
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        # Filing existing work into the configured layout runs before the first
        # request and before the worker claims anything: no job may be executed
        # while its directory is mid-move. Idempotent, so this stays on every
        # start (ADR 0037).
        validate_layout(settings)
        migrate_layout(settings, store)
        if start_worker:
            await queue.start()
        try:
            yield
        finally:
            if start_worker:
                await queue.stop()

    app = FastAPI(title="Content API", version=__version__, lifespan=lifespan)
    # Every client — curl, the SDK, scripts — can always reach the backend
    # directly; whether it is asked for a credential is CONTENT_AUTH_MODE
    # (`none` asks for nothing, `token` answers 401 — see api/auth.py). CORS is
    # the one browser-specific gate and is orthogonal to the mode: it stays OFF
    # unless the operator opts in with explicit origins
    # (CONTENT_CORS_ORIGINS), which also keeps drive-by browser requests from
    # arbitrary websites blocked by default.
    if settings.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=list(settings.cors_origins),
            allow_methods=["*"],
            allow_headers=["*"],
        )
    app.state.store = store
    app.state.settings = settings
    app.state.executor = executor
    # The sweep tick, reachable so a test can run the chore the queue runs
    # rather than re-listing its parts. Nothing could reach it before, which is
    # how two of its chores came to be written, tested and never called: the
    # test that claimed housekeeping cleared spent sign-in links was calling
    # the store directly, so it passed with the wiring absent.
    app.state.housekeeping = _housekeeping

    @app.exception_handler(RequestValidationError)
    def _one_validation_shape(_request: Request, exc: RequestValidationError):
        """One 422 body, not two (D-09).

        Pydantic rejects a malformed body with its own `[{type, loc, msg, …}]`
        list, while everything the engine rejects uses
        `{valid, errors: [{code, path, message}]}`. A client had to parse two
        formats to handle one status code — and could only tell them apart by
        looking. Schema failures are translated into the contract's shape, with
        Pydantic's own text preserved as the human message.
        """
        errors = []
        for error in exc.errors():
            errors.append(
                {
                    "code": codes.SCHEMA_VIOLATION,
                    "path": _public_path(error.get("loc", ()), exc.body),
                    "message": error.get("msg", "Invalid value."),
                    "details": {"type": error.get("type", "")},
                }
            )
        return JSONResponse(
            status_code=422,
            content={"detail": {"valid": False, "phase": "schema", "errors": errors}},
        )

    @app.get("/", include_in_schema=False)
    def root() -> RedirectResponse:
        # The backend has no UI of its own — the API is the product. Land on the
        # interactive contract docs (Swagger). Operations UI = apps/web-admin.
        return RedirectResponse(url="/docs")

    @app.get("/api/v1/health", tags=["system"])
    def health(response: Response) -> dict:
        """Liveness, plus the two failures that make the engine unusable.

        This used to be a static 200, which turned the container healthcheck
        into a formality: an unmounted volume or an unreadable database still
        reported "ok", and an orchestrator kept routing work to an engine that
        could not accept a single job. A healthcheck that cannot fail is worse
        than none, because it is believed.

        Deliberately NOT checked: ffmpeg, yt-dlp, Typst, an LLM daemon. Those
        decide which *capabilities* resolve, and `/api/v1/capabilities` already
        reports that honestly per source. An engine that can still read a page
        and render a PDF is not unhealthy because nobody installed Whisper —
        "not installed" and "broken" are different answers.

        Stays cheap: it runs every 30 seconds, so it is one indexless read and
        one permission check, never a write or an integrity scan.
        """
        checks: dict[str, str] = {}
        try:
            store.ping()
            checks["database"] = "ok"
        except Exception as exc:  # noqa: BLE001 - any failure here is unhealthy
            checks["database"] = f"unreachable: {exc}"

        data_dir = settings.data_dir
        if data_dir.is_dir() and os.access(data_dir, os.W_OK):
            checks["data_dir"] = "ok"
        else:
            checks["data_dir"] = f"not writable: {data_dir}"

        healthy = all(value == "ok" for value in checks.values())
        if not healthy:
            response.status_code = 503
        return {
            "status": "ok" if healthy else "degraded",
            "version": __version__,
            "checks": checks,
        }

    @app.get("/api/v1/system", tags=["system"])
    def system() -> dict:
        """Instance observability for the admin console: version, effective
        settings (no secrets), and the installed provider/processor inventory."""
        return {
            "version": __version__,
            # What this deployment runs under, and where its source can be read.
            "license": "FSL-1.1-ALv2",
            "source_url": settings.source_url,
            "cache_enabled": settings.cache_enabled,
            "analysis_ttl_hours": settings.analysis_ttl_hours,
            "max_concurrent_jobs": settings.max_concurrent_jobs,
            "credentials": sorted(settings.credentials),
            "credentials_info": _credentials_info(settings),
            "language": {
                "primary": settings.language_primary,
                "secondaries": list(settings.languages_secondaries),
                "vo_first": settings.vo_first,
                "primary_include_subtitles": settings.primary_include_subtitles,
            },
            "runners": providers.describe(),
            "environment": describe_environment(settings),
            "paths": {
                "data_dir": str(settings.data_dir),
                "delivery_dir": str(
                    settings.delivery_dir or settings.data_dir / "delivery"
                ),
                "tmp_dir": str(settings.tmp_dir or settings.data_dir / "tmp"),
                "cache_dir": str(settings.cache_dir or settings.data_dir / "cache"),
                "allowed_input_roots": [str(p) for p in settings.allowed_input_roots],
            },
        }

    @app.get("/api/v1/notifications", tags=["system"])
    def notifications() -> dict:
        """What the instance wants to tell its operator: a newer release, a
        stale yt-dlp (D-20). Data, never markup — the UIs render it and add
        their own dismissal. Failure-silent: an unreachable release endpoint
        yields an empty list, never an error."""
        return {"notifications": build_notifications(settings, providers)}

    @app.get("/api/v1/catalog", tags=["system"])
    def catalog() -> dict:
        """The engine's architecture (ADR 0013) for the console: the public
        capability catalog, the internal operations, and which implementations
        are installed/available. Read-only observability."""
        return describe_architecture(providers)

    @app.get("/api/v1/storage", tags=["system"])
    def storage(owner_id: str = owner) -> dict:
        """What **you** occupy: your jobs, your uploads, your delivered files.

        It used to report the whole installation, which was the right answer
        when an instance had one user and the wrong one the moment it had two —
        it published the server's own paths to anybody who asked. The
        installation-wide view moved to `/api/v1/operator/storage`.

        Paths are absent on purpose: an owner needs to know how much they hold,
        never where the machine keeps it.
        """
        return owner_storage_report(settings, owner_id)

    @app.delete("/api/v1/jobs/{job_id}", tags=["jobs"], status_code=204)
    def delete_job(
        job_id: str, delivered: bool = False, owner_id: str = owner
    ) -> Response:
        """Delete one of your jobs and free what it holds.

        Without this, a storage quota is a dead end: someone who reaches the
        ceiling can never do anything again. Deleting is the other half of
        limiting.

        `delivered=true` also removes the copies this job put in the library.
        It is **off by default**, because `/output` is a library a human
        organises — files there have been renamed, filed into folders, added to
        playlists — and a delete request about a job should not quietly take a
        film out of somebody's collection.

        A running job is refused rather than deleted from under itself: cancel
        it first, which is a different verb with a different meaning.
        """
        job = store.get_job(owner_id, job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="job not found")
        if job["status"] not in JOB_TERMINAL:
            raise HTTPException(
                status_code=409,
                detail=(f"job is {job['status']}; cancel it first, then delete it."),
            )
        retention.delete_job(
            owner_id,
            job_id,
            store=store,
            settings=settings,
            include_delivered=delivered,
        )
        return Response(status_code=204)

    @app.get("/api/v1/usage", tags=["system"])
    def usage(owner_id: str = owner) -> dict:
        """Where you stand against this installation's limits.

        Every limit a person can be refused on must be one they can watch
        themselves approach — otherwise the rule is a trap. `allowed: null`
        means that limit is not set here.
        """
        return quotas.describe(
            owner_id, store, settings, is_operator=store.is_operator(owner_id)
        )

    @app.get("/api/v1/operator/storage", tags=["operator"])
    def operator_storage(owner_id: str = operator) -> dict:
        """Disk usage per storage family across the whole installation."""
        return storage_report(settings)

    @app.get("/api/v1/cache", tags=["operator"])
    def cache_list(owner_id: str = operator) -> dict:
        """Cached analyses (newest first) + status.

        Operator-only, and not owner-filtered, because the cache belongs to
        nobody: it holds facts about public resources (a page's title, a
        video's duration), deliberately shared so two people analysing the same
        URL pay for it once (ADR 0030). Sharing it is the point; showing its
        contents to everyone is not.
        """
        return {
            "enabled": settings.cache_enabled,
            "ttl_hours": settings.analysis_ttl_hours,
            "analyses": store.list_analyses(limit=100),
        }

    @app.post("/api/v1/cache/purge", tags=["operator"])
    def cache_purge(owner_id: str = operator) -> dict:
        """Drop all cached analyses (DB rows + durable JSON files). Delivered
        artifacts are never touched.

        Operator-only for a blunter reason than reading it: this takes a
        decision on behalf of every user of the installation.
        """
        purged_rows = store.purge_analyses()
        # `shared_roots`, not a second derivation of the same path: the writer
        # (`AnalysisService`) locates this cache that way, so a purge that
        # computes the directory by hand is a purge that can come to look
        # somewhere the writer never wrote. The two expressions agree today —
        # which is exactly how long that kind of pair agrees for.
        purged_files = AnalysisJsonCache(
            shared_roots(settings).cache, settings.analysis_ttl_hours
        ).purge()
        return {"purged_analyses": purged_rows, "purged_files": purged_files}

    @app.get("/api/v1/config", tags=["system"])
    def get_config() -> dict:
        """Client-facing configuration. Credentials are reported as ids plus
        file *metadata* (path, presence, last-modified) so a user can see that
        their cookies are wired and fresh — the secret **content** never leaves
        the server (INV-009)."""
        return {
            "credentials": sorted(settings.credentials),
            "credentials_info": _credentials_info(settings),
            # The other places a visitor can go: what lets a surface offer
            # its siblings without each deployment naming every other one.
            "surfaces": surfaces_of(settings),
            # Where a BROWSER reaches this engine. A surface builds its sign-in,
            # sign-out and documentation links from this, rather than from an
            # address of its own that can disagree with the one in the email.
            "public_api_url": settings.public_base_url,
            "language": {
                "primary": settings.language_primary,
                "secondaries": list(settings.languages_secondaries),
                "vo_first": settings.vo_first,
                "primary_include_subtitles": settings.primary_include_subtitles,
            },
            # ADR 0018: whether artifacts are delivered into the library by
            # default, so a client can show the effective destination before
            # submitting instead of guessing.
            "delivery": {"by_default": settings.delivery_default},
            # What a refused person may be offered. Empty throughout unless the
            # operator configured something, and a surface reading empties
            # shows the engine's plain refusal — the engine's own messages stay
            # neutral, and the offer is never one of them.
            "quota_wall": quota_wall_of(settings),
            # ADR 0023. The same argument as `uploads` below: how long the
            # bytes survive is not something a caller on somebody else's
            # machine should have to take on trust. 0 = kept until deleted.
            "retention": {"days": settings.retention_days},
            # ADR 0020. A client that uploads bytes is entitled to know what
            # happens to them: how long they are kept and how much it may send.
            # Without this the policy exists only in the operator's .env, and a
            # caller sending a file to somebody else's machine has to take the
            # retention on trust — the one part of a remote engine that should
            # never be implicit.
            "uploads": {
                "ttl_hours": settings.upload_ttl_hours,
                "expire_from": "last_use",
                "max_bytes": settings.max_upload_bytes,
                "total_bytes": settings.uploads_total_bytes,
            },
        }

    @app.get("/api/v1/folders", tags=["system"])
    def list_folders(owner_id: str = owner) -> dict:
        """Existing sub-folders of this caller's delivery library, so a client
        can offer them as destination choices. The empty string denotes the
        root itself.

        Under `per_owner` this is the caller's own subtree, which is why the
        route resolves an owner instead of describing the installation. Under
        `off` there is no library, so the list is empty.
        """
        root = delivery_root_for(settings, owner_id)
        if root is None:
            return {"folders": []}
        folders = [""] + DeliveryStore(root).list_folders()
        return {"folders": folders}

    # --- uploads (ADR 0020) ------------------------------------------------------

    @app.post("/api/v1/uploads", tags=["uploads"], status_code=201)
    async def create_upload(file: UploadFile, owner_id: str = owner) -> dict:
        """Store bytes a client supplied, and return the id that references them.

        The one endpoint that lets a caller write to the engine's disk, so the
        limits are enforced here rather than trusted: the size is counted while
        streaming (never read from Content-Length), the quota is checked before
        accepting, and the file only becomes addressable once it is complete.
        The stored path is deliberately absent from the response — the id is
        the address.
        """
        uploads = UploadStore(owner_roots(settings, owner_id).uploads)
        if settings.uploads_total_bytes:
            # The installation-wide ceiling counts every owner's uploads, not
            # only this caller's: it protects the disk the engine runs on.
            used = sum(
                UploadStore(owner_roots(settings, other).uploads).total_bytes()
                for other in {*store.owners_with_uploads(), owner_id}
            )
            if used >= settings.uploads_total_bytes:
                raise HTTPException(
                    status_code=507,
                    detail={
                        "code": "upload_quota_exceeded",
                        "message": (
                            f"the upload store holds {used} bytes, at or over the "
                            f"{settings.uploads_total_bytes}-byte quota"
                        ),
                    },
                )
        upload_id = new_id("upl")
        filename = file.filename or "upload"

        try:
            written = await asyncio.to_thread(
                _drain_upload, uploads, upload_id, filename, file.file, settings
            )
        except UploadTooLarge as exc:
            raise HTTPException(
                status_code=413,
                detail={
                    "code": "upload_too_large",
                    "message": str(exc),
                    "limit_bytes": exc.limit,
                },
            ) from exc
        record = {
            "id": upload_id,
            "filename": sanitize_filename(filename),
            # The client's declared type is recorded, never trusted: what a
            # file *is* comes from analysis, exactly as for any other source.
            "media_type": file.content_type or "",
            "size_bytes": written["size_bytes"],
            "sha256": written["sha256"],
            "path": written["path"],
        }
        store.register_upload(owner_id, record)
        return _upload_view(store.get_upload(owner_id, upload_id))

    @app.get("/api/v1/uploads/{upload_id}", tags=["uploads"])
    def get_upload(upload_id: str, owner_id: str = owner) -> dict:
        row = store.get_upload(owner_id, upload_id)
        if row is None:
            raise HTTPException(
                status_code=404,
                detail={"code": "not_found", "message": f"no upload {upload_id}"},
            )
        return _upload_view(row)

    @app.delete("/api/v1/uploads/{upload_id}", tags=["uploads"], status_code=204)
    def delete_upload(upload_id: str, owner_id: str = owner) -> Response:
        """Remove an upload before its TTL. Idempotent: deleting an unknown id
        succeeds, since the caller's intent — that it be gone — already holds."""
        row = store.get_upload(owner_id, upload_id)
        if row is not None:
            UploadStore(owner_roots(settings, owner_id).uploads).remove(upload_id)
            store.delete_upload(owner_id, upload_id)
        return Response(status_code=204)

    # --- analyses --------------------------------------------------------------

    @app.post("/api/v1/analyses", tags=["analyses"])
    def create_analysis(body: AnalysisRequest, owner_id: str = owner) -> dict:
        _reject_duplicate_source_ids(body.sources)
        try:
            analysis = analysis_service.analyze_sources(owner_id, list(body.sources))
        except RequestRejected as exc:
            raise HTTPException(status_code=422, detail=exc.result.model_dump())
        return analysis.model_dump(mode="json")

    @app.get("/api/v1/analyses/{analysis_id}", tags=["analyses"])
    def get_analysis(analysis_id: str, owner_id: str = owner) -> dict:
        """Fetch a previously produced analysis by id (ADR 0014). A safe read:
        it never re-runs analysis. 404 if unknown, 410 if the record or its
        referenced facts have expired."""
        try:
            analysis = analysis_service.get_analysis(owner_id, analysis_id)
        except AnalysisNotFound as exc:
            raise HTTPException(
                status_code=404,
                detail={"code": codes.ANALYSIS_NOT_FOUND, "message": str(exc)},
            ) from exc
        except AnalysisExpired as exc:
            raise HTTPException(
                status_code=410,
                detail={"code": codes.ANALYSIS_EXPIRED, "message": str(exc)},
            ) from exc
        return analysis.model_dump(mode="json")

    # --- capabilities ----------------------------------------------------------

    @app.post(
        "/api/v1/capabilities",
        response_model=CapabilitiesResponse,
        tags=["capabilities"],
    )
    def resolve_capabilities(
        body: CapabilitiesRequest, owner_id: str = owner
    ) -> CapabilitiesResponse:
        """Resolve, per source, the public capabilities the engine can offer —
        the single feed a dynamic UI renders from (ADR 0013). Analysis stays a
        separate concern; availability is recomputed here against the live
        installation and the effective policy (instance ∩ request constraints).

        Accepts either inline ``sources`` or an ``analysis_id`` (ADR 0014)."""
        sources = _resolve_source_input(
            owner_id, body.sources, body.analysis_id, analysis_service
        )
        _reject_duplicate_source_ids(sources)
        try:
            analysis = analysis_service.analyze_sources(owner_id, list(sources))
        except RequestRejected as exc:
            raise HTTPException(status_code=422, detail=exc.result.model_dump())
        overlay = RequestConstraints(
            allow_cloud_providers=(
                body.constraints.allow_cloud_providers if body.constraints else None
            )
        )
        policy = effective_policy(instance_policy_from_settings(settings), overlay)
        return CapabilitiesResponse(
            analysis_id=analysis.analysis_id,
            sources=[
                SourceCapabilities(
                    source_id=entry.source_id,
                    resource_type=entry.resource.resource_type,
                    title=entry.resource.title,
                    suggested_filename=suggest_base_name(entry.resource),
                    capabilities=capability_resolver.resolve(
                        facts_from_analysis(entry), policy
                    ),
                )
                for entry in analysis.sources
            ],
        )

    # --- jobs ------------------------------------------------------------------

    @app.post(
        "/api/v1/jobs", response_model=JobSubmitted, status_code=201, tags=["jobs"]
    )
    def submit_job(
        request: GenerationRequest, response: Response, owner_id: str = owner
    ) -> JobSubmitted:
        # Accept sources XOR analysis_id (ADR 0014); resolve to concrete sources
        # so the pipeline (validation → planning) is unchanged downstream.
        sources = _resolve_source_input(
            owner_id, request.sources, request.analysis_id, analysis_service
        )
        if request.analysis_id is not None:
            request = request.model_copy(
                update={"sources": sources, "analysis_id": None}
            )
        try:
            result = submit_generation(
                owner_id,
                request.model_dump(mode="json", exclude_unset=True),
                request,
                store=store,
                settings=settings,
                providers=providers,
                analysis_service=analysis_service,
            )
        except RequestRejected as exc:
            error_codes = {issue.code for issue in exc.result.errors}
            raise HTTPException(
                status_code=_http_status_for(exc.result.phase, error_codes),
                detail=exc.result.model_dump(),
            )
        if not result.created:
            # Idempotent replay: same key, same body — the existing job.
            response.status_code = 200
        return JobSubmitted(
            job_id=result.job_id, status=result.status, warnings=result.warnings
        )

    @app.get("/api/v1/last-request", tags=["jobs"])
    def last_request(source_ref: str, owner_id: str = owner) -> dict:
        """What this person last asked for this source (ADR 0039).

        `source_ref` comes from an analysis. The answer is the normalized request
        they submitted — outputs, options, delivery folder and name — with when,
        and the state of that job if it still exists. Another owner's request is
        not found rather than forbidden, like every owner-scoped read.
        """
        entry = store.last_request(owner_id, source_ref)
        if entry is None:
            raise HTTPException(
                status_code=404,
                detail={
                    "code": "last_request_not_found",
                    "message": "Nothing was asked for this source yet.",
                },
            )
        job = store.get_job(owner_id, entry["job_id"])
        return {
            "source_ref": entry["source_ref"],
            "title": entry["title"],
            "requested_at": entry["requested_at"],
            "request": entry["request"],
            "job": (
                {
                    "job_id": job["id"],
                    "status": job["status"],
                    "finished_at": job.get("finished_at"),
                }
                if job
                else None
            ),
        }

    @app.get("/api/v1/jobs", tags=["jobs"])
    def list_jobs(
        status: str | None = Query(None),
        limit: int = Query(200, le=1000),
        owner_id: str = owner,
    ) -> list[dict]:
        rows = store.list_jobs(owner_id, status=status, limit=limit)
        # Human labels (first artifact's display name + count), one query for
        # the whole page: rows become recognizable without a per-job fetch.
        labels = store.artifact_labels(owner_id, [row["id"] for row in rows])
        views = []
        for row in rows:
            view = _job_view(row)
            view.update(labels.get(row["id"], {}))
            views.append(view)
        return views

    def _step_labels(owner_id: str, job_id: str) -> dict[str, dict]:
        """Human context per step, from the plan snapshot.

        A collection step's params carry the member's title and ordinal
        ("3/6 · Trapped by plates…"); the step table deliberately stores only
        execution state, so the presentation join happens here — once, for
        every client — instead of each UI re-deriving titles from slugs.
        """
        path = (
            JobStorage.from_settings(settings, owner_id, job_id).snapshots / "plan.json"
        )
        try:
            plan = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            return {}
        labels: dict[str, dict] = {}
        for step in plan.get("steps") or []:
            params = step.get("params") or {}
            context = {
                key: params[key]
                for key in ("item_title", "member_index", "member_total")
                if params.get(key) is not None
            }
            if context:
                labels[step.get("id", "")] = context
        return labels

    @app.get("/api/v1/jobs/{job_id}", tags=["jobs"])
    def get_job(job_id: str, owner_id: str = owner) -> dict:
        row = store.get_job(owner_id, job_id)
        if row is None:
            raise HTTPException(status_code=404, detail="job not found")
        view = _job_view(row)
        view.update(store.artifact_labels(owner_id, [job_id]).get(job_id, {}))
        steps = store.list_steps(owner_id, job_id)
        labels = _step_labels(owner_id, job_id)
        for step in steps:
            step.update(labels.get(step["step_id"], {}))
        view["steps"] = steps
        return view

    @app.post("/api/v1/jobs/{job_id}/cancel", tags=["jobs"])
    def cancel_job(job_id: str, owner_id: str = owner) -> dict:
        if store.get_job(owner_id, job_id) is None:
            raise HTTPException(status_code=404, detail="job not found")
        store.request_cancel(owner_id, job_id)
        return {"job_id": job_id, "cancel_requested": True}

    @app.post(
        "/api/v1/jobs/{job_id}/retry",
        response_model=JobSubmitted,
        status_code=201,
        tags=["jobs"],
    )
    def retry_job(job_id: str, owner_id: str = owner) -> JobSubmitted:
        """A retry is a NEW job re-running the same normalized request
        (fresh analysis + plan); terminal jobs are never resurrected."""
        row = store.get_job(owner_id, job_id)
        if row is None:
            raise HTTPException(status_code=404, detail="job not found")
        if row["status"] not in JOB_TERMINAL:
            raise HTTPException(
                status_code=409,
                detail=f"job is '{row['status']}'; only terminal jobs can be retried",
            )
        payload = dict(row["request"])
        # The original key belongs to the original intent; a retried job never
        # carries it (a partially_succeeded original may still hold it).
        payload["execution"] = {
            **payload.get("execution", {}),
            "idempotency_key": None,
        }
        request = GenerationRequest.model_validate(payload)
        try:
            result = submit_generation(
                owner_id,
                payload,
                request,
                store=store,
                settings=settings,
                providers=providers,
                analysis_service=analysis_service,
                retry_of=job_id,
            )
        except RequestRejected as exc:
            raise HTTPException(status_code=422, detail=exc.result.model_dump())
        return JobSubmitted(
            job_id=result.job_id, status=result.status, warnings=result.warnings
        )

    @app.get("/api/v1/jobs/{job_id}/events", tags=["jobs"])
    def job_events(
        job_id: str, after_sequence: int = Query(0, ge=0), owner_id: str = owner
    ) -> list[dict]:
        if store.get_job(owner_id, job_id) is None:
            raise HTTPException(status_code=404, detail="job not found")
        return store.list_events(owner_id, job_id, after_sequence=after_sequence)

    @app.get("/api/v1/jobs/{job_id}/events/stream", tags=["jobs"])
    async def job_events_stream(
        job_id: str,
        request: Request,
        after_sequence: int = Query(0, ge=0),
        owner_id: str = owner,
    ) -> StreamingResponse:
        """Server-Sent Events over the persisted, replayable event log.
        Supports resuming via `Last-Event-ID` (or `after_sequence`); ends with
        an explicit `stream.end` event once the job is terminal."""
        if store.get_job(owner_id, job_id) is None:
            raise HTTPException(status_code=404, detail="job not found")
        last_event_id = request.headers.get("last-event-id", "")
        if last_event_id.isdigit():
            after_sequence = max(after_sequence, int(last_event_id))

        async def generate():
            last = after_sequence
            idle_seconds = 0.0
            while True:
                events = await asyncio.to_thread(
                    store.list_events, owner_id, job_id, last
                )
                for event in events:
                    last = event["sequence"]
                    payload = json.dumps(event["data"])
                    yield (
                        f"id: {event['sequence']}\n"
                        f"event: {event['type']}\n"
                        f"data: {payload}\n\n"
                    )
                job = await asyncio.to_thread(store.get_job, owner_id, job_id)
                if not events and job["status"] in JOB_TERMINAL:
                    yield "event: stream.end\ndata: {}\n\n"
                    return
                if await request.is_disconnected():
                    return
                if events:
                    idle_seconds = 0.0
                else:
                    idle_seconds += 0.5
                    if idle_seconds >= 15.0:
                        idle_seconds = 0.0
                        yield ": keep-alive\n\n"
                await asyncio.sleep(0.5)

        return StreamingResponse(
            generate(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.get("/api/v1/jobs/{job_id}/artifacts", tags=["artifacts"])
    def job_artifacts(job_id: str, owner_id: str = owner) -> list[dict]:
        if store.get_job(owner_id, job_id) is None:
            raise HTTPException(status_code=404, detail="job not found")
        return store.list_artifacts(owner_id, job_id)

    @app.get("/api/v1/jobs/{job_id}/logs", tags=["jobs"])
    def job_logs(
        job_id: str, tail: int = Query(400, ge=1, le=5000), owner_id: str = owner
    ) -> dict:
        """Per-step stdout/stderr logs for the admin console. Reads only from the
        job's own logs/ directory; each stream is tail-truncated."""
        if store.get_job(owner_id, job_id) is None:
            raise HTTPException(status_code=404, detail="job not found")
        logs_dir = JobStorage.from_settings(settings, owner_id, job_id).logs
        result: dict[str, dict] = {}
        if logs_dir.is_dir():
            for path in sorted(logs_dir.glob("*.log")):
                # filenames are "<step>.<stream>.log", backend-generated.
                parts = path.name.rsplit(".", 2)
                if len(parts) != 3:
                    continue
                step_id, stream, _ = parts
                try:
                    lines = path.read_text(errors="replace").splitlines()
                except OSError:
                    continue
                entry = result.setdefault(step_id, {})
                entry[stream] = "\n".join(lines[-tail:])
        return {"job_id": job_id, "logs": result}

    # --- artifacts -------------------------------------------------------------

    @app.get("/api/v1/artifacts/{artifact_id}", tags=["artifacts"])
    def get_artifact(artifact_id: str, owner_id: str = owner) -> dict:
        artifact = store.get_artifact(owner_id, artifact_id)
        if artifact is None:
            raise HTTPException(status_code=404, detail="artifact not found")
        return artifact

    @app.get("/api/v1/artifacts/{artifact_id}/content", tags=["artifacts"])
    def artifact_content(artifact_id: str, owner_id: str = owner) -> FileResponse:
        artifact = store.get_artifact(owner_id, artifact_id)
        if artifact is None:
            raise HTTPException(status_code=404, detail="artifact not found")
        path = (
            JobStorage.from_settings(settings, owner_id, artifact["job_id"]).artifacts
            / artifact["filename"]
        )
        if not path.is_file():
            # Two different facts, and a caller can act on the difference: an
            # expired artifact means "ask again and it will be produced", a
            # missing one means something went wrong here.
            if artifact.get("content_removed_at"):
                raise HTTPException(
                    status_code=410,
                    detail={
                        "code": "artifact_content_expired",
                        "message": (
                            "This artifact's content was removed by retention on "
                            f"{artifact['content_removed_at'][:10]}. Its record is "
                            "kept; submit the request again to produce it anew."
                        ),
                    },
                )
            raise HTTPException(status_code=410, detail="artifact content is gone")
        return FileResponse(
            path,
            media_type=artifact["media_type"] or "application/octet-stream",
            # The user-facing name (ADR 0017); artifacts registered before the
            # naming engine fall back to their technical name.
            filename=artifact.get("display_filename") or artifact["filename"],
        )

    # The sign-in door (ADR 0033). Two routers rather than one, because the
    # first runs *before* anyone is known and the second runs after: keeping
    # them apart is what keeps the ownership guard-rail readable.
    mailer = mailer or build_mailer(settings)
    app.include_router(build_auth_router(settings, store, mailer), tags=["auth"])
    app.include_router(build_session_router(settings, store, owner), tags=["auth"])

    return app


def _credentials_info(settings) -> list[dict]:
    """Credential *metadata* for the UIs: is the cookie file there, and when
    was it last refreshed. Paths and mtimes are operator-facing facts (the
    console shows every other deployment path already); the file's content is
    the secret and never leaves the server (INV-009). Stat failures degrade to
    ``exists: false`` — a dangling declaration is precisely what this makes
    visible."""
    infos = []
    for cred_id, path in sorted(settings.credentials.items()):
        entry = {
            "id": cred_id,
            "path": str(path),
            "exists": False,
            "size_bytes": None,
            "updated_at": None,
        }
        try:
            stat = os.stat(str(path))
            entry.update(
                exists=True,
                size_bytes=stat.st_size,
                updated_at=datetime.fromtimestamp(
                    stat.st_mtime, tz=timezone.utc
                ).isoformat(),
            )
        except OSError:
            pass
        infos.append(entry)
    return infos


def _job_view(row: dict) -> dict:
    return {
        "job_id": row["id"],
        "status": row["status"],
        "plan_id": row["plan_id"],
        "failure_policy": row["failure_policy"],
        "retry_of": row.get("retry_of", ""),
        "error": row["error"],
        "cancel_requested": row["cancel_requested"],
        "created_at": row["created_at"],
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
        "request": row.get("request"),
    }


# Lazily-built module-level app for `uvicorn content.api.app:app` (PEP 562):
# importing this module in tests has no filesystem side effects.
_app = None


def __getattr__(name: str):
    global _app
    if name == "app":
        if _app is None:
            _app = create_app()
        return _app
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
