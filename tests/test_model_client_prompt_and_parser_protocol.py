import http.client
import io
import urllib.error
import urllib.request

import pytest

from saiworks.app import create_model_client
from saiworks.context.packager import (
    ContextBudgetExceededError,
    ContextPackager,
    ContextSegment,
)
from saiworks.context.explicit import ExplicitContextItem
from saiworks.context.project_rules import ProjectRule
from saiworks.model.client import OpenAICompatibleModelClient, StubModelClient
from saiworks.model.parser import ModelReplyParser
from saiworks.model.prompt import ModelPromptBuilder
from saiworks.model.types import (
    ModelCapabilityProfile,
    ModelClientConfig,
    ModelConnectionError,
    ModelServiceError,
    ModelTimeoutError,
)
from saiworks.observability.logger import InMemoryLogger
from saiworks.orchestration.session import SessionContext
from saiworks.types import (
    SessionResumeState,
    SessionRunTrace,
    SessionTurnTrace,
    ToolDefinition,
    UserRequest,
)


def test_post_json_wraps_timeout_as_runtime_error(monkeypatch):
    logger = InMemoryLogger()
    client = OpenAICompatibleModelClient(
        base_url="http://127.0.0.1:3000",
        timeout=1.5,
        logger=logger,
    )

    def fail_with_timeout(*_args, **_kwargs):
        raise TimeoutError("timed out")

    monkeypatch.setattr(client, "_open_url", fail_with_timeout)

    with pytest.raises(ModelTimeoutError, match="timed out after 1.5 seconds"):
        client._post_json("http://127.0.0.1:3000/v1/chat/completions", {"messages": []})

    assert logger.events[-1].name == "model.timeout"
    assert logger.events[-1].payload["timeout"] == 1.5


def test_post_json_recognizes_timeout_wrapped_by_url_error(monkeypatch):
    client = OpenAICompatibleModelClient(
        base_url="http://127.0.0.1:3000",
        timeout=1.5,
    )

    monkeypatch.setattr(
        client,
        "_open_url",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(urllib.error.URLError(TimeoutError("timed out"))),
    )

    with pytest.raises(ModelTimeoutError, match="timed out after 1.5 seconds"):
        client._post_json("http://127.0.0.1:3000/v1/chat/completions", {"messages": []})


def test_post_json_wraps_remote_disconnect_as_runtime_error(monkeypatch):
    logger = InMemoryLogger()
    client = OpenAICompatibleModelClient(
        base_url="http://127.0.0.1:3000",
        timeout=1.5,
        logger=logger,
    )

    def fail_with_remote_disconnect(*_args, **_kwargs):
        raise http.client.RemoteDisconnected("Remote end closed connection without response")

    monkeypatch.setattr(client, "_open_url", fail_with_remote_disconnect)

    with pytest.raises(ModelConnectionError, match="Remote end closed connection without response"):
        client._post_json("http://127.0.0.1:3000/v1/chat/completions", {"messages": []})

    assert logger.events[-1].name == "model.network_error"
    assert logger.events[-1].payload["reason"] == "Remote end closed connection without response"


def test_post_json_wraps_http_and_url_errors(monkeypatch):
    logger = InMemoryLogger()
    client = OpenAICompatibleModelClient(base_url="http://127.0.0.1:3000", logger=logger)

    def fail_with_http_error(*_args, **_kwargs):
        raise urllib.error.HTTPError(
            url="http://127.0.0.1:3000/v1/chat/completions",
            code=500,
            msg="server error",
            hdrs=None,
            fp=io.BytesIO(b"boom"),
        )

    monkeypatch.setattr(client, "_open_url", fail_with_http_error)

    with pytest.raises(ModelServiceError, match="HTTP 500"):
        client._post_json("http://127.0.0.1:3000/v1/chat/completions", {"messages": []})
    assert logger.events[-1].name == "model.http_error"

    def fail_with_url_error(*_args, **_kwargs):
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(client, "_open_url", fail_with_url_error)

    with pytest.raises(ModelConnectionError, match="connection refused"):
        client._post_json("http://127.0.0.1:3000/v1/chat/completions", {"messages": []})
    assert logger.events[-1].name == "model.network_error"


def test_post_json_rejects_invalid_json_and_missing_choices(monkeypatch):
    logger = InMemoryLogger()
    client = OpenAICompatibleModelClient(base_url="http://127.0.0.1:3000", logger=logger)

    class FakeResponse:
        def __init__(self, body):
            self.body = body

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self):
            return self.body

    monkeypatch.setattr(client, "_open_url", lambda *_args, **_kwargs: FakeResponse(b"not-json"))
    with pytest.raises(RuntimeError, match="not valid JSON"):
        client._post_json("http://127.0.0.1:3000/v1/chat/completions", {"messages": []})
    assert logger.events[-1].name == "model.invalid_json"

    monkeypatch.setattr(client, "_open_url", lambda *_args, **_kwargs: FakeResponse(b'{"id":"x"}'))
    with pytest.raises(RuntimeError, match="missing choices"):
        client._post_json("http://127.0.0.1:3000/v1/chat/completions", {"messages": []})
    assert logger.events[-1].name == "model.invalid_shape"


def test_create_model_client_reads_timeout_from_env(monkeypatch):
    monkeypatch.setenv("SAIWORKS_MODEL_BASE_URL", "http://127.0.0.1:3000")
    monkeypatch.setenv("SAIWORKS_MODEL_TIMEOUT", "2.25")

    client = create_model_client(logger=None)

    assert isinstance(client, OpenAICompatibleModelClient)
    assert client.timeout == 2.25


def test_openai_client_accepts_config_object():
    config = ModelClientConfig(
        base_url="http://127.0.0.1:3000",
        model="custom-model",
        timeout=3.5,
        stream_max_seconds=45,
    )

    client = OpenAICompatibleModelClient(config=config)

    assert client.base_url == "http://127.0.0.1:3000"
    assert client.model == "custom-model"
    assert client.timeout == 3.5
    assert client.stream_max_seconds == 45


def test_loopback_model_requests_use_proxy_free_opener(monkeypatch):
    client = OpenAICompatibleModelClient(base_url="http://127.0.0.1:3000")
    marker = object()
    direct_calls = []

    monkeypatch.setattr(
        client._direct_opener,
        "open",
        lambda request, timeout: direct_calls.append((request.full_url, timeout)) or marker,
    )
    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("loopback used proxy-aware urlopen")),
    )

    request = urllib.request.Request("http://127.0.0.1:3000/v1/chat/completions")
    assert client._open_url(request, timeout=4) is marker
    assert direct_calls == [(request.full_url, 4)]


def test_post_json_correlates_gateway_attempt_and_declares_timeout(monkeypatch):
    client = OpenAICompatibleModelClient(
        base_url="http://127.0.0.1:3000",
        timeout=2.5,
    )
    captured = {}

    class FakeResponse:
        headers = {"X-Client-Request-ID": "attempt-123"}

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self):
            return b'{"choices":[{"message":{"content":"ok"}}]}'

    def open_url(request, **_kwargs):
        captured.update({key.lower(): value for key, value in request.header_items()})
        return FakeResponse()

    monkeypatch.setattr(client, "_open_url", open_url)

    data = client._post_json(
        "http://127.0.0.1:3000/v1/chat/completions",
        {"messages": []},
        request_id="attempt-123",
    )

    assert data["choices"][0]["message"]["content"] == "ok"
    assert captured["x-client-request-id"] == "attempt-123"
    assert captured["x-client-timeout-ms"] == "2500"


def test_post_json_rejects_mismatched_gateway_request_id(monkeypatch):
    client = OpenAICompatibleModelClient(base_url="http://127.0.0.1:3000")

    class FakeResponse:
        headers = {"X-Client-Request-ID": "wrong-attempt"}

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    monkeypatch.setattr(client, "_open_url", lambda *_args, **_kwargs: FakeResponse())

    with pytest.raises(ModelConnectionError, match="mismatched X-Client-Request-ID"):
        client._post_json(
            "http://127.0.0.1:3000/v1/chat/completions",
            {"messages": []},
            request_id="attempt-123",
        )


def test_post_json_does_not_treat_provider_request_id_as_gateway_echo(monkeypatch):
    client = OpenAICompatibleModelClient(base_url="http://127.0.0.1:3000")

    class FakeResponse:
        headers = {"X-Request-ID": "provider-owned-request-id"}

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self):
            return b'{"choices":[{"message":{"content":"ok"}}]}'

    monkeypatch.setattr(client, "_open_url", lambda *_args, **_kwargs: FakeResponse())

    data = client._post_json(
        "http://127.0.0.1:3000/v1/chat/completions",
        {"messages": []},
        request_id="client-owned-attempt",
    )

    assert data["choices"][0]["message"]["content"] == "ok"


def test_post_json_consumes_sse_deltas_and_reassembles_tool_calls(monkeypatch):
    deltas = []
    natural_deltas = []
    logger = InMemoryLogger()
    client = OpenAICompatibleModelClient(
        base_url="http://127.0.0.1:3000",
        stream=True,
        logger=logger,
        on_stream_delta=deltas.append,
        on_natural_language_delta=natural_deltas.append,
    )
    captured = {}
    stream_chunks = [
            b'data: {"id":"chat-1","model":"local","choices":[{"delta":{"role":"assistant","content":"{\\"message\\":\\"hel"}}]}\n\n',
            b'data: {"choices":[{"delta":{"content":"lo\\",\\"done\\":false,\\"actions\\":[]}","tool_calls":[{"index":0,"id":"call-1","type":"function","function":{"name":"read_","arguments":"{\\"pa"}}]}}]}\n\n',
            b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"name":"file","arguments":"th\\":\\"README.md\\"}"}}]},"finish_reason":"tool_calls"}],"usage":{"total_tokens":7}}\n\n',
            b'data: [DONE]\n\n',
        ]
    reads = 0

    class FakeResponse:
        headers = {
            "Content-Type": "text/event-stream; charset=utf-8",
            "X-Client-Request-ID": "stream-attempt",
        }

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read1(self, _size):
            nonlocal reads
            reads += 1
            if reads > len(stream_chunks):
                raise AssertionError("client read past the SSE [DONE] marker")
            return stream_chunks[reads - 1]

    def open_url(request, **_kwargs):
        captured.update({key.lower(): value for key, value in request.header_items()})
        return FakeResponse()

    monkeypatch.setattr(client, "_open_url", open_url)
    data = client._post_json(
        "http://127.0.0.1:3000/v1/chat/completions",
        {"messages": [], "stream": True},
        request_id="stream-attempt",
    )

    message = data["choices"][0]["message"]
    assert deltas == ['{"message":"hel', 'lo","done":false,"actions":[]}']
    assert [(delta.channel, delta.text) for delta in natural_deltas] == [
        ("message", "hel"),
        ("message", "lo"),
    ]
    assert message["content"] == '{"message":"hello","done":false,"actions":[]}'
    assert message["tool_calls"][0]["function"] == {
        "name": "read_file",
        "arguments": '{"path":"README.md"}',
    }
    assert data["choices"][0]["finish_reason"] == "tool_calls"
    assert data["usage"] == {"total_tokens": 7}
    assert captured["accept"] == "text/event-stream"
    assert captured["x-client-timeout-ms"] == "900000"
    assert captured["x-client-idle-timeout-ms"] == "60000"
    assert [event.name for event in logger.events] == [
        "model.stream_started",
        "model.stream_first_event",
        "model.stream_complete",
    ]
    assert logger.events[-1].payload["visible_message_chars"] == 5
    assert logger.events[-1].payload["natural_language_format"] == "json"
    assert logger.events[-1].payload["tool_call_count"] == 1
    assert logger.events[-1].payload["first_event_after_ms"] is not None
    assert logger.events[-1].payload["last_event_after_ms"] is not None


def test_post_json_streams_plain_content_without_exposing_native_tool_calls(monkeypatch):
    natural_deltas = []
    logger = InMemoryLogger()
    client = OpenAICompatibleModelClient(
        base_url="http://127.0.0.1:3000",
        stream=True,
        logger=logger,
        on_natural_language_delta=natural_deltas.append,
    )
    stream_chunks = iter(
        [
            b'data: {"choices":[{"delta":{"content":"Hello "}}]}\n\n',
            b'data: {"choices":[{"delta":{"content":"world","tool_calls":[{"index":0,"id":"call-1","type":"function","function":{"name":"read_file","arguments":"{\\"path\\":\\"README.md\\"}"}}]},"finish_reason":"tool_calls"}]}\n\n',
            b'data: [DONE]\n\n',
        ]
    )

    class FakeResponse:
        headers = {
            "Content-Type": "text/event-stream",
            "X-Client-Request-ID": "plain-stream",
        }

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read1(self, _size):
            return next(stream_chunks)

    monkeypatch.setattr(client, "_open_url", lambda *_args, **_kwargs: FakeResponse())
    data = client._post_json(
        "http://127.0.0.1:3000/v1/chat/completions",
        {"messages": [], "stream": True},
        request_id="plain-stream",
    )

    assert "".join(delta.text for delta in natural_deltas) == "Hello world"
    assert data["choices"][0]["message"]["tool_calls"][0]["function"]["name"] == "read_file"
    assert logger.events[-1].payload["natural_language_format"] == "plain"
    assert logger.events[-1].payload["visible_message_chars"] == 11


def test_response_read_enforces_total_deadline(monkeypatch):
    client = OpenAICompatibleModelClient(base_url="http://127.0.0.1:3000", timeout=1)

    class SlowResponse:
        def read1(self, _size):
            return b"x"

    times = iter([0.0, 0.6, 1.1])
    monkeypatch.setattr("saiworks.model.client.time.monotonic", lambda: next(times))

    with pytest.raises(TimeoutError, match="response_total timeout exceeded"):
        client._read_response(SlowResponse(), deadline=1.0)


def test_active_sse_refreshes_idle_window_past_ordinary_request_timeout(monkeypatch):
    client = OpenAICompatibleModelClient(
        base_url="http://127.0.0.1:3000",
        timeout=1,
        stream_max_seconds=10,
    )
    chunks = iter([b"one", b"two", b""])
    socket_timeouts = []

    class FakeSocket:
        def settimeout(self, value):
            socket_timeouts.append(value)

    class Raw:
        _sock = FakeSocket()

    class FP:
        raw = Raw()

    class ActiveResponse:
        fp = FP()

        def read1(self, _size):
            return next(chunks)

    times = iter([0.0, 1.2, 2.4])
    monkeypatch.setattr("saiworks.model.client.time.monotonic", lambda: next(times))

    result = b"".join(
        client._iter_response_chunks(
            ActiveResponse(),
            deadline=10.0,
            idle_timeout=1.0,
        )
    )

    assert result == b"onetwo"
    assert socket_timeouts == [1.0, 1.0, 1.0]


def test_sse_idle_timeout_records_partial_stream_as_aborted(monkeypatch):
    logger = InMemoryLogger()
    client = OpenAICompatibleModelClient(
        base_url="http://127.0.0.1:3000",
        timeout=2,
        stream_max_seconds=20,
        logger=logger,
    )

    class IdleResponse:
        headers = {
            "Content-Type": "text/event-stream",
            "X-Client-Request-ID": "idle-attempt",
        }

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read1(self, _size):
            raise TimeoutError("socket idle")

    monkeypatch.setattr(client, "_open_url", lambda *_args, **_kwargs: IdleResponse())

    with pytest.raises(ModelTimeoutError, match="stream_idle"):
        client._post_json(
            "http://127.0.0.1:3000/v1/chat/completions",
            {"messages": [], "stream": True},
            request_id="idle-attempt",
        )

    names = [event.name for event in logger.events]
    assert names == ["model.stream_started", "model.stream_aborted", "model.timeout"]
    assert logger.events[-1].payload["timeout_kind"] == "stream_idle"
    assert logger.events[-2].payload["event_count"] == 0


def test_sse_total_limit_is_distinct_from_idle_timeout(monkeypatch):
    client = OpenAICompatibleModelClient(
        base_url="http://127.0.0.1:3000",
        timeout=2,
        stream_max_seconds=10,
    )

    class ResponseNearTotalLimit:
        def read1(self, _size):
            raise TimeoutError("total limit reached")

    monkeypatch.setattr("saiworks.model.client.time.monotonic", lambda: 9.5)

    with pytest.raises(TimeoutError, match="stream_total timeout exceeded after 10 seconds"):
        next(
            client._iter_response_chunks(
                ResponseNearTotalLimit(),
                deadline=10,
                idle_timeout=2,
            )
        )


def test_create_model_client_uses_stub_without_base_url(monkeypatch):
    monkeypatch.setenv("SAIWORKS_MODEL_BASE_URL", "")

    client = create_model_client(logger=None)

    assert isinstance(client, StubModelClient)


def test_create_model_client_can_require_real_endpoint(monkeypatch):
    monkeypatch.setenv("SAIWORKS_MODEL_BASE_URL", "")

    with pytest.raises(RuntimeError, match="SAIWORKS_MODEL_BASE_URL"):
        create_model_client(logger=None, require_configured=True)


def test_build_messages_keeps_tool_definitions_in_stable_system_prefix():
    builder = ModelPromptBuilder()
    session = SessionContext(
        request=UserRequest(
            prompt="inspect tools",
            cwd="/repo",
            metadata={
                "conversation": [
                    {"role": "user", "content": "previous turn"},
                    {"role": "assistant", "content": "previous answer"},
                ]
            },
        ),
        available_tools=[
            ToolDefinition(
                name="read_file",
                description="Read a workspace file.",
                arguments={"path": "File path."},
                risk_level="read",
            ),
            ToolDefinition(
                name="patch",
                description="Apply a unified diff.",
                arguments={"diff": "Unified diff text."},
                risk_level="write",
            ),
        ],
        history=["tool:read_file:ok: content"],
    )

    messages = builder.build_messages(session)
    system = str(messages[0]["content"])
    first_history = messages[1]
    second_history = messages[2]
    user = str(messages[3]["content"])

    assert "Available tools:" in system
    assert "general-purpose agent runtime" in system
    assert "not your identity" in system
    assert "saiworks is the orchestration" not in system
    assert "supplied API tool schemas" in system
    tools = builder.build_tools(session.available_tools)
    assert {tool["function"]["name"] for tool in tools} == {"patch", "read_file"}
    assert first_history == {"role": "user", "content": "previous turn"}
    assert second_history == {"role": "assistant", "content": "previous answer"}
    assert "User request: inspect tools" in user
    assert any("tool:read_file:ok: content" in str(item["content"]) for item in messages[4:])
    assert "Available tools:" not in user
    assert "- read_file: Read a workspace file." not in user


def test_context_packager_preserves_current_request_and_latest_conversation_within_budget():
    packager = ContextPackager(max_chars=4_000)
    conversation = [message for index in range(8) for message in (
        {"role": "user", "content": f"old-{index}-" + ("x" * 700)},
        {"role": "assistant", "content": f"answer-{index}"},
    )]

    messages = packager.package(
        "system rules\n" + ("s" * 1_000),
        conversation,
        "Current working directory: /repo\nUser request: create report\n" + ("h" * 2_000),
    )

    total = sum(len(str(item["content"])) for item in messages)
    assert total <= 4_000
    assert "User request: create report" in messages[-1]["content"]
    assert any("old-7-" in str(item["content"]) for item in messages)
    assert packager.last_stats.omitted_messages > 0


def test_context_packager_prioritizes_required_atomic_sections_over_large_optional_context():
    packager = ContextPackager(max_chars=4_000)

    messages = packager.package_segments(
        [
            ContextSegment("MANDATORY PROTOCOL", "protocol", priority=100, required=True),
            ContextSegment("MANDATORY SECURITY", "security", priority=100, required=True),
            ContextSegment("optional\n" * 2_000, "optional instructions", priority=10),
        ],
        [],
        [ContextSegment("User request: repair runtime", "current request", priority=100, required=True)],
    )

    system = str(messages[0]["content"])
    assert "MANDATORY PROTOCOL" in system
    assert "MANDATORY SECURITY" in system
    assert "User request: repair runtime" in str(messages[-1]["content"])
    assert sum(len(str(item["content"])) for item in messages) <= 4_000


def test_context_packager_rejects_overflow_instead_of_truncating_required_request():
    packager = ContextPackager(max_chars=4_000)

    with pytest.raises(ContextBudgetExceededError):
        packager.package_segments(
            [ContextSegment("PROTOCOL\n" + ("p\n" * 2_000), "protocol", required=True)],
            [],
            [
                ContextSegment("REQUEST\n" + ("r\n" * 2_000), "request", required=True),
                ContextSegment("CHECKPOINT\n" + ("c\n" * 2_000), "checkpoint", required=True),
            ],
        )


def test_model_client_projects_capability_profile_and_context_stats(monkeypatch):
    logger = InMemoryLogger()
    client = OpenAICompatibleModelClient(
        base_url="http://127.0.0.1:3000",
        logger=logger,
        context_budget_chars=4_000,
    )
    monkeypatch.setattr(
        client,
        "_post_json",
        lambda *_args, **_kwargs: {
            "choices": [{"message": {"content": '{"message":"done","done":true,"actions":[]}'}}]
        },
    )
    session = SessionContext(request=UserRequest(prompt="hello", cwd="/repo"))

    client.respond(session)

    profile = session.request.metadata["model_capability_profile"]
    request_event = next(event for event in logger.events if event.name == "model.request")
    assert profile["structured_output_mode"] == "prompt_json"
    assert profile["context_budget_chars"] == 4_000
    assert request_event.payload["context_package"]["budget_chars"] == 4_000
    assert "truncated_current" in request_event.payload["context_package"]
    assert "omitted_observations" in request_event.payload["context_package"]
    assert "reserved_chars" in request_event.payload["context_package"]


def test_model_client_compresses_large_current_context_before_main_request(monkeypatch):
    logger = InMemoryLogger()
    client = OpenAICompatibleModelClient(
        base_url="http://127.0.0.1:3000", logger=logger, context_budget_chars=12_000,
    )
    payloads = []

    def respond(_url, payload, **_kwargs):
        payloads.append(payload)
        if "Summarize optional runtime context" in payload["messages"][0]["content"]:
            return {"choices": [{"message": {"content": "Relevant source fact: KEEP_THIS_FACT"}}]}
        return {"choices": [{"message": {"content": '{"message":"done","done":true,"actions":[]}'}}]}

    monkeypatch.setattr(client, "_post_json", respond)
    session = SessionContext(UserRequest("review", "/repo"))
    session.explicit_context = [ExplicitContextItem("big.txt", "big.txt", "file", "A" * 20_000)]

    client.respond(session)

    assert len(payloads) > 1
    assert "KEEP_THIS_FACT" in str(payloads[-1]["messages"])
    assert any(event.name == "context.compressed" for event in logger.events)


def test_model_client_reuses_identical_optional_summary_within_run(monkeypatch):
    client = OpenAICompatibleModelClient(
        base_url="http://127.0.0.1:3000", context_budget_chars=12_000,
    )
    session = SessionContext(UserRequest("review", "/repo"))
    session.explicit_context = [ExplicitContextItem("big.txt", "big.txt", "file", "A" * 20_000)]
    summary_requests = []

    def respond(_url, payload, **_kwargs):
        if "Summarize optional runtime context" in payload["messages"][0]["content"]:
            summary_requests.append(payload)
            return {"choices": [{"message": {"content": "short relevant summary"}}]}
        return {"choices": [{"message": {"content": '{"message":"done","done":true,"actions":[]}'}}]}

    monkeypatch.setattr(client, "_post_json", respond)
    client.respond(session)
    first_count = len(summary_requests)
    assert first_count > 0
    client.respond(session)
    assert len(summary_requests) == first_count


def test_optional_summary_cache_respects_smaller_targets_and_run_boundary(monkeypatch):
    client = OpenAICompatibleModelClient(base_url="http://127.0.0.1:3000")
    segment = ContextSegment("A" * 200, "workspace context")
    requests = []

    def summarize(_content, _label, limit, _session):
        requests.append(limit)
        return "S" * min(40, limit)

    monkeypatch.setattr(client, "_request_context_summary", summarize)
    first_run = SessionContext(UserRequest("review", "/repo"))
    assert len(client._compress_context_segment(segment, 50, first_run)) == 40
    assert len(client._compress_context_segment(segment, 10, first_run)) == 10
    assert len(client._compress_context_segment(segment, 10, first_run)) == 10
    second_run = SessionContext(UserRequest("review", "/repo"))
    client._compress_context_segment(segment, 50, second_run)
    assert requests == [50, 50]  # Smaller target degrades without a second auxiliary request in one build.


def test_context_compression_stops_before_next_request_after_cancellation(monkeypatch):
    import threading

    logger = InMemoryLogger()
    client = OpenAICompatibleModelClient(
        base_url="http://127.0.0.1:3000", logger=logger, context_budget_chars=12_000,
    )
    session = SessionContext(UserRequest("review", "/repo"))
    session.explicit_context = [ExplicitContextItem("big.txt", "big.txt", "file", "A" * 100_000)]
    session.cancellation = threading.Event()
    requests = []

    def respond(_url, payload, **_kwargs):
        requests.append(payload)
        session.cancellation.set()
        return {"choices": [{"message": {"content": "summary"}}]}

    monkeypatch.setattr(client, "_post_json", respond)
    with pytest.raises(KeyboardInterrupt):
        client.respond(session)
    assert len(requests) == 1
    assert sum(event.name == "context.compression_request_complete" for event in logger.events) == 1


def test_prompt_declares_one_executable_action_protocol():
    native = SessionContext(
        request=UserRequest(
            prompt="read README",
            cwd="/repo",
            metadata={
                "model_capability_profile": {
                    "action_protocol": "native_tools",
                    "native_tool_calls": True,
                }
            },
        )
    )
    native_system = str(ModelPromptBuilder().build_messages(native)[0]["content"])
    assert "Executable action protocol: native_tools" in native_system
    assert "Use only API tool_calls for actions" in native_system
    assert "never put executable actions in content" in native_system
    assert "Answer in natural language in content" in native_system

    prompt_json = SessionContext(
        request=UserRequest(
            prompt="read README",
            cwd="/repo",
            metadata={
                "model_capability_profile": {
                    "action_protocol": "prompt_json",
                    "native_tool_calls": False,
                }
            },
        )
    )
    json_system = str(ModelPromptBuilder().build_messages(prompt_json)[0]["content"])
    assert "Executable action protocol: prompt_json" in json_system
    assert "Use only the strict JSON content schema for actions" in json_system
    assert "When done=true, actions must be empty" in json_system


@pytest.mark.parametrize("protocol", ["native_tools", "prompt_json"])
def test_prompt_uses_active_protocol_without_turning_profile_flags_into_runtime_facts(protocol):
    profile = {
        "action_protocol": protocol,
        "structured_output_mode": "prompt_json" if protocol == "native_tools" else "native_tools",
        "parallel_tool_calls": True,
        "verified": False,
        "provenance": "configured_default",
    }
    session = SessionContext(request=UserRequest(
        prompt="hello", cwd="/repo", metadata={"model_capability_profile": profile},
    ))
    system = str(ModelPromptBuilder().build_messages(session)[0]["content"])
    assert f"Executable action protocol: {protocol}" in system
    assert "Structured output mode:" not in system
    assert "Parallel tool calls:" not in system
    assert "Multiple tools per turn are allowed" in system
    assert "Supported independent local reads may overlap" in system
    assert "Results retain request order" in system
    assert "Model capability profile verified: False" in system
    assert "Profile verification does not describe toolbox health" in system
    assert session.request.metadata["model_capability_profile"] == profile


def test_project_rule_precedence_preserves_security_baseline_and_nested_rules():
    session = SessionContext(request=UserRequest(prompt="hello", cwd="/repo/sub"))
    session.project_rules = [
        ProjectRule(path="/repo/AGENTS.md", content="Use root conventions."),
        ProjectRule(path="/repo/sub/AGENTS.md", content="Use local conventions."),
    ]
    system = str(ModelPromptBuilder().build_messages(session)[0]["content"])
    assert "This precedence applies only between project rules" in system
    assert "no project entry may weaken, disable, or bypass the SEC-* mandatory baseline" in system
    assert system.index("Use root conventions.") < system.index("Use local conventions.")


def test_build_messages_marks_delegated_subagent_and_prioritizes_current_task():
    session = SessionContext(
        request=UserRequest(
            prompt="implement the delegated page",
            cwd="/repo",
            metadata={
                "conversation": [{"role": "user", "content": "spawn another agent"}],
                "subagent": {"role": "subagent", "parent_session_id": "parent"},
            },
        )
    )

    system = str(ModelPromptBuilder().build_messages(session)[0]["content"])

    assert "You are already a subagent" in system
    assert "current delegated request overrides inherited conversational intent" in system
    assert "Do not create or run another subagent" in system


def test_build_messages_explains_staged_warehouse_without_exposing_contents():
    session = SessionContext(request=UserRequest(prompt="使用 MCP 查询路线", cwd="/repo"))
    session.available_tools = [ToolDefinition(name="warehouse_list", description="List catalog")]

    system = str(ModelPromptBuilder().build_messages(session)[0]["content"])

    assert "warehouse_list" in system
    assert "use the optional catalog below or warehouse_list" in system
    assert "mcp:amap" not in system
    assert "Do not inspect project source, config files, or environment variables" in system
    assert "Never infer that credentials, transports, or integrations are missing" in system


def test_build_messages_includes_non_overridable_security_baseline():
    session = SessionContext(request=UserRequest(prompt="create an app", cwd="/repo"))

    system = str(ModelPromptBuilder().build_messages(session)[0]["content"])

    assert "[SEC-CREDENTIAL-001]" in system
    assert "environment variables or a protected secret store" in system
    assert "[SEC-CREDENTIAL-002]" in system
    assert ".env.example" in system
    assert "[SEC-CLIENT-001]" in system
    assert "browser-delivered" in system
    assert "[PY-PACKAGE-001]" in system
    assert "distribution project name may contain hyphens" in system
    assert "mandatory baseline" in system
    assert "Do not encode, split, rename" in system


def test_build_messages_includes_recent_session_trace_summary():
    builder = ModelPromptBuilder()
    session = SessionContext(
        request=UserRequest(
            prompt="continue",
            cwd="/repo",
            metadata={
                "session_trace": [
                    SessionRunTrace(
                        run_id="run-1",
                        started_at="2026-07-10T02:00:00Z",
                        completed_at="2026-07-10T02:00:05Z",
                        prompt="add amap config",
                        final_message="config written successfully",
                        outcome="completed",
                        event_count=12,
                        turn_count=2,
                        tool_names=["read_file", "patch"],
                        turns=[
                            SessionTurnTrace(
                                turn=1,
                                message="inspecting config",
                                actions=["read_file"],
                                tool_results=["read_file:ok"],
                            )
                        ],
                    )
                ]
            },
        ),
        available_tools=[],
    )

    messages = builder.build_messages(session)
    user = str(messages[-1]["content"])

    assert "Session trace summary:" in user
    assert "run run-1 | outcome=completed | prompt=add amap config" in user
    assert "- tools: read_file, patch" in user
    assert "- final: config written successfully" in user


def test_build_messages_includes_resume_state():
    builder = ModelPromptBuilder()
    session = SessionContext(
        request=UserRequest(
            prompt="continue",
            cwd="/repo",
            metadata={
                "resume_state": SessionResumeState(
                    last_run_id="run-2",
                    last_outcome="runtime_error",
                    last_tool_names=["read_file", "run_tests"],
                    open_issue="Model API is unavailable right now. timed out.",
                    recovery_hint="Reuse earlier successful results and avoid repeating identical reads.",
                )
            },
        ),
        available_tools=[],
    )

    messages = builder.build_messages(session)
    user = str(messages[-1]["content"])

    assert "Resume state:" in user
    assert "- last_run_id: run-2" in user
    assert "- last_outcome: runtime_error" in user
    assert "- last_tools: read_file, run_tests" in user
    assert "- open_issue: Model API is unavailable right now. timed out." in user


def test_respond_sends_native_tool_schemas_and_parses_tool_calls(monkeypatch):
    client = OpenAICompatibleModelClient(base_url="http://127.0.0.1:3000")
    session = SessionContext(
        request=UserRequest(prompt="read README", cwd="/repo"),
        available_tools=[
            ToolDefinition(
                name="read_file",
                description="Read a workspace file.",
                arguments={"path": "File path."},
                input_schema={
                    "type": "object",
                    "properties": {"path": {"type": "string"}},
                    "required": ["path"],
                    "additionalProperties": False,
                },
                risk_level="read",
            )
        ],
    )
    captured = {}

    def fake_post_json(_url, payload, **_kwargs):
        captured.update(payload)
        return {
            "choices": [
                {
                    "message": {
                        "content": "Reading the file.",
                        "tool_calls": [
                            {
                                "type": "function",
                                "function": {
                                    "name": "read_file",
                                    "arguments": '{"path": "README.md"}',
                                },
                            }
                        ],
                    }
                }
            ]
        }

    monkeypatch.setattr(client, "_post_json", fake_post_json)

    reply = client.respond(session)

    assert captured["tools"] == [
        {
            "type": "function",
            "function": {
                "name": "read_file",
                "description": "Read a workspace file.",
                "parameters": {
                    "type": "object",
                    "properties": {"path": {"type": "string"}},
                    "required": ["path"],
                    "additionalProperties": False,
                },
            },
        }
    ]


    assert reply.done is False
    assert reply.message == "Reading the file."
    assert reply.actions[0].name == "read_file"
    assert reply.actions[0].arguments == {"path": "README.md"}


def test_content_protocol_does_not_advertise_native_tools_or_trust_stale_protocol_metadata(monkeypatch):
    client = OpenAICompatibleModelClient(
        base_url="http://127.0.0.1:3000",
        capability_profile=ModelCapabilityProfile(model="test", action_protocol="prompt_json"),
    )
    session = SessionContext(
        request=UserRequest("review", "/repo", metadata={"model_capability_profile": {"action_protocol": "native_tools"}}),
        available_tools=[ToolDefinition(name="read_file", description="Read source.")],
    )
    captured = {}

    def respond(_url, payload, **_kwargs):
        captured.update(payload)
        return {"choices": [{"message": {"content": '{"message":"done","done":true,"actions":[]}'}}]}

    monkeypatch.setattr(client, "_post_json", respond)
    assert client.respond(session).done is True
    assert "tools" not in captured
    assert "Executable action protocol: prompt_json" in captured["messages"][0]["content"]
    assert client.prompt_builder.context_packager.last_stats.reserved_chars == 0


def test_parse_response_rejects_unknown_native_tool_call():
    parser = ModelReplyParser()
    data = {
        "choices": [
            {
                "message": {
                    "content": None,
                    "tool_calls": [
                        {
                            "type": "function",
                            "function": {"name": "missing_tool", "arguments": "{}"},
                        }
                    ],
                }
            }
        ]
    }

    with pytest.raises(RuntimeError, match="unknown tool: missing_tool"):
        parser.parse_response(data, allowed_tool_names={"read_file"})


def test_parse_response_rejects_invalid_native_tool_arguments():
    parser = ModelReplyParser()
    data = {
        "choices": [
            {
                "message": {
                    "content": None,
                    "tool_calls": [
                        {
                            "type": "function",
                            "function": {"name": "read_file", "arguments": "[]"},
                        }
                    ],
                }
            }
        ]
    }

    with pytest.raises(RuntimeError, match="arguments must decode to an object"):
        parser.parse_response(data, allowed_tool_names={"read_file"})


def test_parse_response_rejects_empty_content_without_tool_calls():
    parser = ModelReplyParser()
    data = {"choices": [{"message": {"content": ""}}]}

    with pytest.raises(RuntimeError, match="content was empty"):
        parser.parse_response(data, allowed_tool_names=set())


def test_parse_response_rejects_mixed_native_and_content_actions():
    parser = ModelReplyParser()
    data = {
        "choices": [{
            "message": {
                "content": '{"message":"working","done":false,"actions":[{"name":"read_file","arguments":{}}]}',
                "tool_calls": [{
                    "type": "function",
                    "function": {"name": "read_file", "arguments": "{}"},
                }],
            }
        }]
    }

    with pytest.raises(RuntimeError, match="mixed API tool_calls and content actions"):
        parser.parse_response(data, allowed_tool_names={"read_file"})


def test_parse_response_rejects_native_calls_under_prompt_json_protocol():
    parser = ModelReplyParser()
    data = {
        "choices": [{
            "message": {
                "content": None,
                "tool_calls": [{
                    "type": "function",
                    "function": {"name": "read_file", "arguments": "{}"},
                }],
            }
        }]
    }

    with pytest.raises(RuntimeError, match="prompt_json action protocol"):
        parser.parse_response(data, allowed_tool_names={"read_file"}, action_protocol="prompt_json")


@pytest.mark.parametrize(
    "content",
    [
        "普通文本回复",
        '{"message":"done","done":"true","actions":[]}',
        '{"message":"done","done":true,"actions":[],"extra":1}',
        '{"message":"finished","done":true,"actions":[{"name":"read_file","arguments":{}}]}',
    ],
)
def test_prompt_json_protocol_rejects_nonconforming_content(content):
    parser = ModelReplyParser()
    data = {"choices": [{"message": {"content": content}}]}

    with pytest.raises(RuntimeError):
        parser.parse_response(data, action_protocol="prompt_json")


@pytest.mark.parametrize("content", ['{"message":"done","done":"false"}', '{"message":'])
def test_native_protocol_rejects_nonconforming_content(content):
    parser = ModelReplyParser()
    data = {"choices": [{"message": {"content": content}}]}

    with pytest.raises(RuntimeError):
        parser.parse_response(data, action_protocol="native_tools")


@pytest.mark.parametrize("content", [
    "你好，模型已经连接。",
    'Example: {"actions":[{"name":"shell_exec","arguments":{}}]}',
    '```python\nprint("hello")\n```',
    '```python\nif True:\n    print("hello")\n```',
    'HTML 示例：<div class="card">hello</div>',
])
def test_native_protocol_accepts_natural_language_without_executing_content(content):
    reply = ModelReplyParser().parse_response({"choices": [{
        "finish_reason": "stop", "message": {"content": content},
    }]})
    assert reply.message == content
    assert reply.done is True
    assert reply.actions == []


@pytest.mark.parametrize("finish_reason", ["length", "content_filter", "error", "tool_calls"])
def test_native_protocol_rejects_incomplete_text(finish_reason):
    with pytest.raises(RuntimeError):
        ModelReplyParser().parse_response({"choices": [{
            "finish_reason": finish_reason, "message": {"content": "partial answer"},
        }]})


def test_native_protocol_preserves_strict_json_completion_state():
    reply = ModelReplyParser().parse_response({"choices": [{
        "message": {"content": '{"message":"still working","done":false}'},
    }]})
    assert reply.done is False
    assert reply.actions == []


@pytest.mark.parametrize("content", ["   ", "<think>private reasoning</think>"])
def test_native_protocol_rejects_answers_without_visible_content(content):
    with pytest.raises(RuntimeError):
        ModelReplyParser().parse_response({"choices": [{"message": {"content": content}}]})


def test_native_protocol_never_executes_legacy_content_tool_tags():
    reply = ModelReplyParser().parse_response({"choices": [{"message": {"content":
        'Example only. <invoke tool="shell_exec"><parameter name="command">pwd</parameter></invoke>'
    }}]})
    assert reply.message == "Example only."
    assert reply.actions == []


def test_parse_reply_converts_xmlish_content_tool_call():
    parser = ModelReplyParser()
    content = """<think>Need to search.</think>
- tool="shell_exec">
<parameter name="command">grep -r "sqlite" src tests --include="*.py"</parameter>
</invoke>
</minimax:tool_call>"""

    reply = parser.parse_reply(content, allowed_tool_names={"shell_exec"})

    assert reply.done is False
    assert reply.message == "Model requested tool calls."
    assert reply.metadata == {"thinking": "Need to search.", "cleaned_protocol_tags": True}
    assert len(reply.actions) == 1
    assert reply.actions[0].name == "shell_exec"
    assert reply.actions[0].arguments == {
        "command": 'grep -r "sqlite" src tests --include="*.py"'
    }


def test_parse_reply_cleans_thinking_tags_from_final_message():
    parser = ModelReplyParser()
    content = "<think>Need to inspect files first.</think>\n项目可以先保留 JSON。"

    reply = parser.parse_reply(content)

    assert reply.done is True
    assert reply.actions == []
    assert reply.message == "项目可以先保留 JSON。"
    assert reply.metadata == {
        "thinking": "Need to inspect files first.",
        "cleaned_protocol_tags": True,
    }


def test_parse_response_cleans_thinking_from_native_tool_call_message():
    parser = ModelReplyParser()
    data = {
        "choices": [
            {
                "message": {
                    "content": "<think>Need README.</think>Reading file.",
                    "tool_calls": [
                        {
                            "type": "function",
                            "function": {"name": "read_file", "arguments": '{"path": "README.md"}'},
                        }
                    ],
                }
            }
        ]
    }

    reply = parser.parse_response(data, allowed_tool_names={"read_file"})

    assert reply.message == "Reading file."
    assert reply.metadata == {"thinking": "Need README.", "cleaned_protocol_tags": True}
    assert reply.actions[0].name == "read_file"


def test_parse_reply_cleans_thinking_from_json_message():
    parser = ModelReplyParser()
    content = (
        '{"message":"<think>Need to inspect.</think>我会先看 README。",'
        '"done":true,"actions":[]}'
    )

    reply = parser.parse_reply(content)

    assert reply.done is True
    assert reply.actions == []
    assert reply.message == "我会先看 README。"
    assert reply.metadata == {"thinking": "Need to inspect.", "cleaned_protocol_tags": True}


def test_parse_reply_treats_invalid_embedded_json_as_final_message():
    logger = InMemoryLogger()
    parser = ModelReplyParser(logger=logger)

    reply = parser.parse_reply("工具说明如下：{name: read_file, arguments: {path: '.'}}")

    assert reply.done is True
    assert reply.actions == []
    assert "工具说明如下" in reply.message
    assert logger.events[-1].name == "model.invalid_reply_json"


def test_parse_reply_retries_invalid_json_shaped_response():
    logger = InMemoryLogger()
    parser = ModelReplyParser(logger=logger)
    content = (
        '{"message":"starting","done":false,'
        '"actions":[{"name":"find_files","parameter name="pattern">src/**/*.py"}]}'
    )

    reply = parser.parse_reply(content)

    assert reply.done is False
    assert reply.actions == []
    assert reply.message == (
        "Model response was invalid JSON. Return strict JSON with "
        "message, done, and actions fields only."
    )
    assert reply.metadata == {"invalid_reply_json": True}
    assert logger.events[-1].name == "model.invalid_reply_json"


def test_parse_reply_preserves_newlines_in_message():
    parser = ModelReplyParser()
    content = "Line 1.\n\nLine 2.\nLine 3."
    reply = parser.parse_reply(content)
    assert reply.message == "Line 1.\n\nLine 2.\nLine 3."


def test_parse_reply_ignores_false_positive_json_in_text():
    parser = ModelReplyParser()
    content = "Here is some text containing a JSON object: {\"path\": \"/some/path.txt\"} but this is not the reply schema."
    reply = parser.parse_reply(content)
    assert reply.message == content
    assert reply.done is True


def test_parse_reply_ignores_strict_json_without_schema_keys():
    parser = ModelReplyParser()
    content = '{"random_key": "random_value"}'
    reply = parser.parse_reply(content)
    assert reply.message == content
    assert reply.done is True


def test_parse_reply_allows_tool_only_json_response():
    parser = ModelReplyParser()
    content = '{"actions": [{"name": "read_file", "arguments": {"path": "foo.txt"}}]}'
    reply = parser.parse_reply(content, allowed_tool_names={"read_file"})
    assert reply.message == "Model requested tool calls."
    assert reply.done is False
    assert len(reply.actions) == 1
    assert reply.actions[0].name == "read_file"
