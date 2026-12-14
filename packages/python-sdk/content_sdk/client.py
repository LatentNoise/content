"""The synchronous Content client — the official way to speak to the engine.

Wraps every `/api/v1` endpoint, returns natural Python objects, and maps errors
to typed exceptions. `analyze/get_capabilities/generate` accept **either** an
`analysis_id`/`Analysis` **or** inline sources (ADR 0014).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Self

from ._transport import (
    DEFAULT_TIMEOUT,
    RetryConfig,
    SyncTransport,
    resolve_api_key,
    resolve_base_url,
)
from .errors import NotFound
from .models import (
    SCHEMA_VERSION,
    AnalysisData,
    ArtifactData,
    CapabilitiesData,
    Event,
    JobData,
    upload_source,
)
from .resources import Analysis, Job

# Accepts an Analysis, an analysis_id string, a single source dict, or a list of
# source dicts — resolved to the request fragment the API expects.
SourceInput = "Analysis | str | dict[str, Any] | list[dict[str, Any]]"


def _sources_list(sources: Any) -> list[dict[str, Any]]:
    return [sources] if isinstance(sources, dict) else list(sources)


def _usable_filename(candidate: str) -> str:
    """The basename of *candidate*, or `""` when it cannot name a file.

    Taking the basename is what keeps a name the *engine* chose from steering
    where the *caller's* file lands: `../../etc/passwd` becomes `passwd`. But
    `Path(name).name` answers `""` for `"."` and `"/"`, and an empty final
    component is not a refusal — `directory / ""` **is** `directory`, so the
    caller's "put it in here" silently became "write over here itself", and the
    sibling `.part` file then landed outside the directory they named. So an
    unusable basename is reported as unusable and the caller falls back.
    """
    name = Path(candidate).name
    return "" if name in ("", ".", "..") else name


def _source_body(target: Any) -> dict[str, Any]:
    """Map a target to the `sources` XOR `analysis_id` request fragment."""
    if isinstance(target, Analysis):
        return {"analysis_id": target.id}
    if isinstance(target, str):
        return {"analysis_id": target}
    return {"sources": _sources_list(target)}


class ContentClient:
    def __init__(
        self,
        base_url: str | None = None,
        *,
        timeout: float = DEFAULT_TIMEOUT,
        retry: RetryConfig | None = None,
        http_client=None,
        api_key: str | None = None,
        headers_provider=None,
    ):
        # No key is the correct state against a self-hosted engine, which asks
        # for none. The same code reaches a hosted one by finding a key in
        # CONTENT_API_KEY — so a script moves between the two by changing its
        # environment, not its imports.
        self._t = SyncTransport(
            resolve_base_url(base_url),
            timeout,
            retry or RetryConfig(),
            client=http_client,
            api_key=resolve_api_key(api_key),
            # Resolved per request, never stored: see SyncTransport.
            headers_provider=headers_provider,
        )

    @property
    def base_url(self) -> str:
        return self._t.base_url

    def close(self) -> None:
        self._t.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # --- system / observability ------------------------------------------------

    def health(self) -> dict[str, Any]:
        return self._t.get("/health")

    def system(self) -> dict[str, Any]:
        return self._t.get("/system")

    def config(self) -> dict[str, Any]:
        return self._t.get("/config")

    def catalog(self) -> dict[str, Any]:
        return self._t.get("/catalog")

    def storage(self) -> dict[str, Any]:
        """What the CURRENT owner occupies. Bytes, not paths."""
        return self._t.get("/storage")

    def usage(self) -> dict[str, Any]:
        """Where the current owner stands against this installation's limits.

        The counterpart of being refusable: a limit someone cannot watch
        themselves approach is a trap rather than a rule, so a surface that can
        show a quota wall can also show the approach to it. `allowed: null`
        means the limit is not set here.
        """
        return self._t.get("/usage")

    def operator_storage(self) -> dict[str, Any]:
        """Disk usage across the whole installation. Operator-only, and it
        reports the server's own paths — which is why it is."""
        return self._t.get("/operator/storage")

    def cache(self) -> dict[str, Any]:
        return self._t.get("/cache")

    def purge_cache(self) -> dict[str, Any]:
        return self._t.post("/cache/purge")

    def notifications(self) -> list[dict[str, Any]]:
        """What the instance wants to tell its operator (a newer release, a
        stale yt-dlp). The engine decides what is worth saying; see
        ``content_sdk.notifications`` for the UI-side helpers."""
        return self._t.get("/notifications").get("notifications", [])

    def folders(self) -> list[str]:
        return self._t.get("/folders").get("folders", [])

    # --- API keys (ADR 0030 decision 6, ADR 0033) --------------------------------

    def create_api_key(self, name: str) -> dict[str, Any]:
        """Mint a named key for a program.

        **The secret is in the returned ``key`` field and nowhere else.** Only
        its fingerprint is stored server-side, so nothing — not this client,
        not the operator — can read it back afterwards. Save it now or mint
        another.
        """
        return self._t.post("/auth/keys", {"name": name})

    def api_keys(self) -> list[dict[str, Any]]:
        """The keys of the current owner: name, created, last used. Never the
        key, because the engine does not have it either."""
        return self._t.get("/auth/keys")

    def revoke_api_key(self, key_id: str) -> None:
        self._t.request("DELETE", f"/auth/keys/{key_id}")

    def sign_out(self) -> None:
        """End this session on the engine. A key is revoked, not signed out:
        this is the browser's verb.

        `request`, not `post`: the engine answers **204 with no body** and
        `post` parses one, so this raised `JSONDecodeError` *after* the session
        had already been revoked. The three sibling 204 routes are all DELETEs
        and were written against `request` from the start; this is the only one
        reached by POST, which is how it kept the parsing wrapper.
        """
        self._t.request("POST", "/auth/logout")

    def last_request(self, source_ref: str) -> dict[str, Any] | None:
        """What this person last asked for this source (ADR 0039): the request
        they submitted, when, and that job's state if it still exists. None when
        nothing was asked yet. ``source_ref`` comes from an analysis."""
        try:
            return self._t.get("/last-request", params={"source_ref": source_ref})
        except NotFound:
            return None

    def whoami(self) -> dict[str, Any]:
        """Who this client is to the engine. On a self-hosted instance that is
        the single implicit user, with no account behind it."""
        return self._t.get("/auth/me")

    # --- uploads (ADR 0020) ------------------------------------------------------

    def upload(self, path: Path | str, *, media_type: str = "") -> dict[str, Any]:
        """Send a local file to the engine and return its upload record."""
        return self._t.post_file("/uploads", Path(path), media_type=media_type)

    def upload_file(
        self, path: Path | str, *, id: str = "main", media_type: str = ""
    ) -> dict[str, Any]:
        """Upload a local file and return a **source ready to use**.

        The ergonomic path, and the one callers should reach for:

            source = client.upload_file("~/report.pdf")
            analysis = client.analyze(source)

        The upload id never has to be handled by hand. Note the direction: this
        sends bytes *to* the engine, which is the only way a file on your
        machine becomes usable by an engine running somewhere else.
        """
        record = self.upload(path, media_type=media_type)
        return upload_source(record["upload_id"], id=id)

    def upload_bytes(
        self, filename: str, data: bytes, media_type: str = ""
    ) -> dict[str, Any]:
        """Upload bytes that were never a file on disk — what a browser upload
        arriving through a web UI actually is."""
        return self._t.post_bytes("/uploads", filename, data, media_type)

    def get_upload(self, upload_id: str) -> dict[str, Any]:
        return self._t.get(f"/uploads/{upload_id}")

    def delete_upload(self, upload_id: str) -> None:
        self._t.request("DELETE", f"/uploads/{upload_id}")

    # --- analysis / capabilities -----------------------------------------------

    def analyze(self, sources: Any) -> Analysis:
        data = self._t.post("/analyses", {"sources": _sources_list(sources)})
        return Analysis(AnalysisData.model_validate(data), self)

    def get_analysis(self, analysis_id: str) -> Analysis:
        data = self._t.get(f"/analyses/{analysis_id}")
        return Analysis(AnalysisData.model_validate(data), self)

    def get_capabilities(
        self, target: Any, constraints: dict[str, Any] | None = None
    ) -> CapabilitiesData:
        body = _source_body(target)
        if constraints:
            body["constraints"] = constraints
        data = self._t.post("/capabilities", body)
        return CapabilitiesData.model_validate(data)

    def generate(
        self,
        target: Any,
        outputs: Any,
        *,
        preferences: dict[str, Any] | None = None,
        constraints: dict[str, Any] | None = None,
        execution: dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> Job:
        body: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "outputs": [outputs] if isinstance(outputs, dict) else list(outputs),
            **_source_body(target),
        }
        for key, value in (
            ("preferences", preferences),
            ("constraints", constraints),
            ("execution", execution),
            ("metadata", metadata),
        ):
            if value:
                body[key] = value
        # Retry POST /jobs only when the caller made it idempotent (refinement 4).
        idempotent = bool(execution and execution.get("idempotency_key"))
        data = self._t.post("/jobs", body, idempotent=idempotent)
        return Job(JobData.model_validate(data), self)

    def submit(self, request: dict[str, Any]) -> Job:
        """Submit a pre-built GenerationRequest (raw contract dict) — the escape
        hatch for full control; `generate()` is the ergonomic path."""
        idempotent = bool((request.get("execution") or {}).get("idempotency_key"))
        data = self._t.post("/jobs", request, idempotent=idempotent)
        return Job(JobData.model_validate(data), self)

    # --- jobs -------------------------------------------------------------------

    def list_jobs(self, *, status: str | None = None, limit: int = 30) -> list[JobData]:
        params: dict[str, Any] = {"limit": limit}
        if status:
            params["status"] = status
        rows = self._t.get("/jobs", params=params)
        return [JobData.model_validate(r) for r in rows]

    def get_job(self, job_id: str) -> Job:
        return Job(JobData.model_validate(self._t.get(f"/jobs/{job_id}")), self)

    def cancel(self, job_id: str) -> dict[str, Any]:
        return self._t.post(f"/jobs/{job_id}/cancel")

    def retry(self, job_id: str) -> Job:
        return Job(JobData.model_validate(self._t.post(f"/jobs/{job_id}/retry")), self)

    def delete_job(self, job_id: str, *, delivered: bool = False) -> None:
        """Delete one of your jobs and free what it holds.

        The other half of a storage quota: without a way to delete, someone who
        reaches the ceiling can never do anything again.

        `delivered=True` also removes the copies the job put in the library —
        off by default, because that library is a human's, and a request about a
        job should not quietly take a film out of somebody's collection.

        Raises `Conflict` (409) while the job is still running: cancel it first,
        which is a different verb with a different meaning.
        """
        self._t.request("DELETE", f"/jobs/{job_id}", params={"delivered": delivered})

    def events(self, job_id: str, after_sequence: int = 0) -> list[Event]:
        rows = self._t.get(
            f"/jobs/{job_id}/events", params={"after_sequence": after_sequence}
        )
        return [Event.model_validate(r) for r in rows]

    def stream_events(self, job_id: str, after_sequence: int = 0):
        """Yield a job's events as they happen, instead of asking repeatedly.

        The engine keeps the same replayable journal `events()` reads, so this
        is the live view of it: pass `after_sequence` to resume, and the
        generator returns when the job is terminal (the server sends an
        explicit `stream.end`).

        Yields dicts — `{"sequence", "type", "data"}` — rather than `Event`
        models, because the stream carries what changed and not the full
        record; `events()` remains the way to fetch those.
        """
        stream = self._t.stream_sse(
            f"/jobs/{job_id}/events/stream", params={"after_sequence": after_sequence}
        )
        for raw in stream:
            if raw["type"] == "stream.end":
                return
            try:
                data = json.loads(raw["data"]) if raw["data"] else {}
            except ValueError:
                data = {"raw": raw["data"]}
            yield {
                "sequence": int(raw["id"]) if (raw["id"] or "").isdigit() else 0,
                "type": raw["type"],
                "data": data,
            }

    def logs(self, job_id: str, tail: int = 400) -> dict[str, Any]:
        return self._t.get(f"/jobs/{job_id}/logs", params={"tail": tail})

    # --- artifacts --------------------------------------------------------------

    def artifacts(self, job_id: str) -> list[ArtifactData]:
        rows = self._t.get(f"/jobs/{job_id}/artifacts")
        return [ArtifactData.model_validate(r) for r in rows]

    def get_artifact(self, artifact_id: str) -> ArtifactData:
        return ArtifactData.model_validate(self._t.get(f"/artifacts/{artifact_id}"))

    def artifact_bytes(self, artifact_id: str) -> bytes:
        return self._t.content(f"/artifacts/{artifact_id}/content")

    def download_artifact(self, artifact_id: str, destination: Path | str) -> Path:
        """Save an artifact to a local file, streaming it.

        ``destination`` may be a directory — the artifact's display name is
        used inside it — or an explicit file path. Returns the path written.

        This is the counterpart to delivery: delivery puts a copy in the
        *engine's* library, this puts one on the *caller's* machine, which for
        a remote engine is otherwise a manual scp.
        """
        target = Path(destination)
        if target.is_dir():
            artifact = self.get_artifact(artifact_id)
            # The display name first — it is the one a person recognises — then
            # the technical name, which is id-based and always present. Each is
            # reduced to a basename the engine cannot use to choose a path.
            name = _usable_filename(artifact.display_filename) or _usable_filename(
                artifact.filename
            )
            if not name:
                raise ValueError(
                    f"artifact {artifact_id} carries no usable filename "
                    f"(display_filename={artifact.display_filename!r}, "
                    f"filename={artifact.filename!r}); name the destination file "
                    "explicitly instead of passing a directory."
                )
            target = target / name
        self._t.stream_to(f"/artifacts/{artifact_id}/content", target)
        return target
