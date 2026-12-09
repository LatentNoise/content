"""The two streaming paths, which no suite executed until now.

`stream_sse` carries live progress (the CLI's and MCP's `follow`) and
`stream_to` carries every artifact a caller brings to their own machine. Both
are the SDK's longest-lived operations and both were unwitnessed: measured
together, `packages/python-sdk/tests` and `make test-ui` reached neither
`_transport.py` 226-252 nor 269-289. A parser and a file writer are exactly the
code that does not survive being unobserved.

The SSE frames below are **the engine's own**, copied from the generator in
`apps/backend/content/api/app.py` (`job_events_stream`): `id`/`event`/`data`
for an event, `: keep-alive` for the idle tick, and `event: stream.end` with a
`data: {}` to close. That coupling is the point — the parser skipping
keep-alives and the server emitting them are two files that must agree, and
nothing else in the repository makes them.
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from content_sdk import ContentClient, NotFound, TransportError
from content_sdk._transport import RetryConfig, SyncTransport


class Chunks(httpx.SyncByteStream):
    """A response body delivered in caller-chosen pieces, so a frame can be
    split mid-line the way a real socket splits it."""

    def __init__(self, parts: list[bytes]):
        self.parts = parts

    def __iter__(self):
        yield from self.parts


def transport(handler, *, retries: int = 0) -> SyncTransport:
    return SyncTransport(
        "http://engine",
        5.0,
        RetryConfig(retries=retries, backoff=0.0),
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )


def sse(body: str | Chunks) -> SyncTransport:
    kwargs = {"stream": body} if isinstance(body, Chunks) else {"text": body}
    return transport(
        lambda request: httpx.Response(
            200, headers={"content-type": "text/event-stream"}, **kwargs
        )
    )


# --- the parser, against the frames the engine actually emits -------------------


def test_the_engines_own_frames_parse_into_events():
    body = (
        'id: 1\nevent: job.started\ndata: {"job_id": "job_1"}\n\n'
        'id: 2\nevent: step.progress\ndata: {"percent": 50}\n\n'
        "event: stream.end\ndata: {}\n\n"
    )
    assert list(sse(body).stream_sse("/jobs/job_1/events/stream")) == [
        {"id": "1", "type": "job.started", "data": '{"job_id": "job_1"}'},
        {"id": "2", "type": "step.progress", "data": '{"percent": 50}'},
        {"id": None, "type": "stream.end", "data": "{}"},
    ]


def test_the_idle_keep_alive_is_skipped_and_not_reported_as_an_event():
    """The engine sends `: keep-alive` every 15 quiet seconds. A parser that
    read it as a frame would hand the caller an event per tick of a job that
    is doing nothing visible."""
    body = 'id: 1\ndata: {"a": 1}\n\n' + ": keep-alive\n\n" * 3 + "id: 2\ndata: x\n\n"
    events = list(sse(body).stream_sse("/x"))
    assert [e["id"] for e in events] == ["1", "2"]


def test_an_event_without_its_own_type_is_a_message():
    (event,) = list(sse("data: plain\n\n").stream_sse("/x"))
    assert (event["type"], event["id"], event["data"]) == ("message", None, "plain")


def test_a_frame_split_across_chunks_is_still_one_event():
    """The read boundary is the network's choice, not the server's."""
    parts = [b"id: 1\nevent: job.st", b'arted\ndata: {"a":', b" 1}\n", b"\n"]
    (event,) = list(sse(Chunks(parts)).stream_sse("/x"))
    assert event == {"id": "1", "type": "job.started", "data": '{"a": 1}'}


def test_crlf_terminators_parse_like_bare_newlines():
    """Allowed by the SSE grammar, and what a proxy in the path may produce."""
    (event,) = list(sse("id: 1\r\nevent: e\r\ndata: v\r\n\r\n").stream_sse("/x"))
    assert event == {"id": "1", "type": "e", "data": "v"}


def test_multiline_data_rejoins_with_newlines_and_keeps_inner_colons():
    body = "event: e\ndata: first: one\ndata: second\n\n"
    (event,) = list(sse(body).stream_sse("/x"))
    assert event["data"] == "first: one\nsecond"


def test_exactly_one_space_after_the_colon_is_removed():
    """`data:  x` means a value of ` x`; eating every space would corrupt it."""
    (event,) = list(sse("data:  indented\n\n").stream_sse("/x"))
    assert event["data"] == " indented"


def test_a_refusal_on_a_stream_is_raised_as_its_typed_error():
    """A streamed response has no body until asked, so the error body has to be
    read before it can be mapped — otherwise a 404 arrives as an empty one."""
    t = transport(
        lambda request: httpx.Response(
            404, json={"error": {"code": "not_found", "message": "no such job"}}
        )
    )
    with pytest.raises(NotFound, match="no such job"):
        list(t.stream_sse("/jobs/nope/events/stream"))


def test_a_stream_is_never_retried_even_on_5xx():
    """The retry policy covers requests that can be replayed whole. Re-opening
    a stream would replay events the caller has already been handed."""
    attempts = []

    def handler(request):
        attempts.append(1)
        return httpx.Response(503, json={"error": {"code": "unavailable"}})

    with pytest.raises(Exception):
        list(transport(handler, retries=2).stream_sse("/x"))
    assert len(attempts) == 1


# --- what the client builds on top of it ---------------------------------------


def client_for(handler) -> ContentClient:
    return ContentClient(
        base_url="http://engine",
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )


def event_stream(body: str) -> ContentClient:
    return client_for(
        lambda request: httpx.Response(
            200, text=body, headers={"content-type": "text/event-stream"}
        )
    )


def test_stream_events_decodes_the_payload_and_takes_the_sequence_from_the_id():
    body = (
        'id: 7\nevent: step.progress\ndata: {"percent": 40}\n\n'
        "event: stream.end\ndata: {}\n\n"
    )
    assert list(event_stream(body).stream_events("job_1")) == [
        {"sequence": 7, "type": "step.progress", "data": {"percent": 40}}
    ]


def test_stream_events_returns_at_stream_end_and_drops_nothing_before_it():
    body = (
        "id: 1\nevent: a\ndata: {}\n\n"
        "event: stream.end\ndata: {}\n\n"
        "id: 99\nevent: never\ndata: {}\n\n"
    )
    seen = list(event_stream(body).stream_events("job_1"))
    assert [e["type"] for e in seen] == ["a"]


def test_a_payload_that_is_not_json_is_handed_over_raw_rather_than_raising():
    body = "id: 1\nevent: note\ndata: not json\n\nevent: stream.end\ndata: {}\n\n"
    (event,) = list(event_stream(body).stream_events("job_1"))
    assert event["data"] == {"raw": "not json"}


def test_an_event_with_no_id_gets_sequence_zero_rather_than_a_crash():
    body = "event: note\ndata: {}\n\nevent: stream.end\ndata: {}\n\n"
    (event,) = list(event_stream(body).stream_events("job_1"))
    assert event["sequence"] == 0


# --- the file writer -----------------------------------------------------------


def bytes_at(path: str, payload: bytes, *, status: int = 200):
    def handler(request):
        if status != 200:
            return httpx.Response(
                status, json={"error": {"code": "not_found", "message": "gone"}}
            )
        return httpx.Response(200, content=payload)

    return handler


def test_the_body_lands_in_the_destination_and_the_byte_count_is_returned(tmp_path):
    t = transport(bytes_at("/x", b"a" * 5000))
    destination = tmp_path / "video.mp4"
    assert t.stream_to("/x", destination) == 5000
    assert destination.read_bytes() == b"a" * 5000


def test_no_part_file_survives_a_completed_transfer(tmp_path):
    """The `.part` is an implementation detail; finding one afterwards means a
    caller has to know about it."""
    transport(bytes_at("/x", b"ok")).stream_to("/x", tmp_path / "a.bin")
    assert sorted(p.name for p in tmp_path.iterdir()) == ["a.bin"]


def test_missing_parent_directories_are_created(tmp_path):
    destination = tmp_path / "deep" / "deeper" / "a.bin"
    transport(bytes_at("/x", b"ok")).stream_to("/x", destination)
    assert destination.read_bytes() == b"ok"


def test_a_refused_download_leaves_nothing_behind(tmp_path):
    t = transport(bytes_at("/x", b"", status=404))
    with pytest.raises(NotFound):
        t.stream_to("/x", tmp_path / "a.bin")
    assert list(tmp_path.iterdir()) == []


def test_a_broken_connection_leaves_no_part_and_spares_an_existing_file(tmp_path):
    """Half a film is worse than no film, and the file already on disk is the
    one the caller still has."""
    destination = tmp_path / "a.bin"
    destination.write_bytes(b"the previous, complete copy")

    def dies(request):
        raise httpx.ReadError("connection reset")

    with pytest.raises(TransportError):
        transport(dies).stream_to("/x", destination)
    assert destination.read_bytes() == b"the previous, complete copy"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["a.bin"]


def test_a_directory_is_refused_before_any_byte_is_transferred(tmp_path):
    """`stream_to` writes one file. Handed a directory it used to write the
    `.part` *next to* it — outside the directory named — and then fail on the
    rename, leaving the stray behind."""
    requested = []

    def handler(request):
        requested.append(request.url.path)
        return httpx.Response(200, content=b"payload")

    with pytest.raises(ValueError, match="is a directory"):
        transport(handler).stream_to("/x", tmp_path)
    assert requested == []
    assert list(tmp_path.parent.glob(f"{tmp_path.name}.part")) == []


# --- the name the engine supplies, when the caller names a directory -----------


def artifact_api(display_filename: str, filename: str = "art_1_video.mp4"):
    def handler(request):
        if request.url.path.endswith("/content"):
            return httpx.Response(200, content=b"PAYLOAD")
        return httpx.Response(
            200,
            json={
                "id": "art_1",
                "job_id": "job_1",
                "type": "video",
                "filename": filename,
                "display_filename": display_filename,
                "size_bytes": 7,
            },
        )

    return handler


@pytest.mark.parametrize("hostile", ["../../etc/passwd", "/etc/passwd", "a/b/c.mp4"])
def test_a_name_carrying_a_path_is_reduced_to_its_last_component(tmp_path, hostile):
    written = client_for(artifact_api(hostile)).download_artifact("art_1", tmp_path)
    assert written.parent == tmp_path
    assert written.name == Path(hostile).name


@pytest.mark.parametrize("unusable", [".", "..", "/", "./"])
def test_a_name_that_cannot_name_a_file_falls_back_to_the_technical_one(
    tmp_path, unusable
):
    """`Path(".").name` is `""`, and `directory / ""` **is** the directory — so
    an unusable basename used to turn "put it in here" into "write over here",
    landing the `.part` outside the directory the caller chose. The engine's
    id-based `filename` is always present, so it is what answers."""
    written = client_for(artifact_api(unusable)).download_artifact("art_1", tmp_path)
    assert written == tmp_path / "art_1_video.mp4"
    assert written.read_bytes() == b"PAYLOAD"
    assert list(tmp_path.parent.glob(f"{tmp_path.name}.part")) == []


def test_an_artifact_with_no_usable_name_at_all_is_refused_by_name(tmp_path):
    """Nothing is invented and nothing is written: the caller is told to name
    the file, which is the only answer that cannot surprise them."""
    client = client_for(artifact_api(".", filename=""))
    with pytest.raises(ValueError, match="no usable filename"):
        client.download_artifact("art_1", tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_an_explicit_file_path_is_used_verbatim_and_asks_the_engine_nothing(tmp_path):
    """Naming the file is also how a caller avoids the extra `GET /artifacts/id`
    the directory form needs."""
    paths = []

    def handler(request):
        paths.append(request.url.path)
        return httpx.Response(200, content=b"PAYLOAD")

    written = client_for(handler).download_artifact("art_1", tmp_path / "mine.mp4")
    assert written == tmp_path / "mine.mp4"
    assert paths == ["/api/v1/artifacts/art_1/content"]


# --- the in-memory multipart upload, also unexecuted until now -----------------


def test_post_bytes_sends_one_multipart_file_part_with_the_given_name():
    seen = {}

    def handler(request):
        seen["content_type"] = request.headers.get("content-type", "")
        seen["body"] = bytes(request.content)
        return httpx.Response(200, json={"upload_id": "up_1"})

    result = transport(handler).post_bytes("/uploads", "clip.mp4", b"DATA", "video/mp4")
    assert result == {"upload_id": "up_1"}
    assert seen["content_type"].startswith("multipart/form-data")
    assert b'name="file"; filename="clip.mp4"' in seen["body"]
    assert b"Content-Type: video/mp4" in seen["body"]
    assert b"DATA" in seen["body"]
