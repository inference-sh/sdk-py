from inferencesh.models.response import Response
import json
from unittest.mock import MagicMock

import pytest

from inferencesh import Inference, AsyncInference, TaskStatus
from inferencesh.client import StreamManager
from inferencesh.models.errors import APIError, RequirementsNotMetError, TaskCancelled, TaskFailed


class DummyResponse:
    def __init__(self, status_code=200, json_data=None, text=None, lines=None):
        self.status_code = status_code
        self._json_data = json_data if json_data is not None else {}
        # Auto-generate text from json_data if not provided
        self.text = text if text is not None else json.dumps(self._json_data)
        self._lines = lines or []
        self.raw = None  # For SSE raw mode

    @property
    def ok(self):
        return 200 <= self.status_code < 300

    def json(self):
        return self._json_data

    def raise_for_status(self):
        if not self.ok:
            raise RuntimeError(f"HTTP error {self.status_code}")

    def iter_lines(self, decode_unicode=False, chunk_size=None):
        for line in self._lines:
            yield line

    def close(self):
        pass


@pytest.fixture(autouse=True)
def patch_requests(monkeypatch):
    calls = []

    def fake_request(method, url, params=None, data=None, headers=None, stream=False, timeout=None):
        calls.append({
            "method": method,
            "url": url,
            "params": params,
            "data": data,
            "headers": headers,
            "stream": stream,
            "timeout": timeout,
        })

        # Create task
        if url.endswith("/apps/run") and method.upper() == "POST":
            body = json.loads(data)
            return DummyResponse(json_data={
                "id": "task_123",
                "status": 1,
                "input": body.get("input"),
            })

        # Get task
        if "/tasks/task_123" in url and method.upper() == "GET" and not url.endswith("/stream"):
            return DummyResponse(json_data={
                "id": "task_123",
                "status": 7,  # RUNNING
                "input": {"text": "hello"},
            })

        # NDJSON stream
        if url.endswith("/tasks/task_123/stream") and stream:
            # Send a completed event as NDJSON (one JSON object per line)
            event_payload = json.dumps({
                "id": "task_123",
                "status": 10,  # COMPLETED
                "output": {"ok": True},
                "logs": ["done"],
            })
            lines = [
                event_payload,
            ]
            return DummyResponse(status_code=200, lines=lines)

        # Cancel
        if url.endswith("/tasks/task_123/cancel") and method.upper() == "POST":
            return DummyResponse(status_code=204, json_data=None)

        # Files create
        if url.endswith("/files") and method.upper() == "POST":
            upload_url = "https://upload.example.com/file"
            return DummyResponse(json_data=[
                {
                    "id": "file_1",
                    "uri": "https://cloud.inference.sh/u/user/file_1.png",
                    "upload_url": upload_url,
                }
            ])

        return DummyResponse()

    class FakeRequestsModule:
        def __init__(self):
            self.put_calls = []

        def request(self, *args, **kwargs):
            return fake_request(*args, **kwargs)

        def put(self, url, data=None, headers=None):
            self.put_calls.append({"url": url, "size": len(data or b"")})
            return DummyResponse(status_code=200)

    fake_requests = FakeRequestsModule()

    def require_requests():
        return fake_requests

    # Patch internal loader
    from inferencesh import client as client_mod
    monkeypatch.setattr(client_mod, "_require_requests", require_requests)

    yield fake_requests


def test_process_input_uploads_base64_string(monkeypatch, patch_requests):
    """Long valid base64 strings in input are uploaded and replaced with URIs."""
    import base64

    client = Inference(api_key="test")
    payload = base64.b64encode(b"hello world data").decode("ascii")

    task = client.run({
        "app": "some/app",
        "input": {"blob": payload},
    }, wait=False)

    assert task["input"]["blob"].startswith("https://cloud.inference.sh/")
    assert len(patch_requests.put_calls) == 1


def test_process_input_uploads_data_uri(monkeypatch, patch_requests):
    """data: URIs in input are uploaded and replaced with URIs."""
    client = Inference(api_key="test")
    data_uri = "data:text/plain;base64,aGVsbG8="

    task = client.run({
        "app": "some/app",
        "input": {"doc": data_uri},
    }, wait=False)

    assert task["input"]["doc"].startswith("https://cloud.inference.sh/")
    assert len(patch_requests.put_calls) == 1


def test_short_strings_are_not_treated_as_base64(monkeypatch, patch_requests):
    """Plain short strings must not trigger spurious file uploads."""
    client = Inference(api_key="test")

    task = client.run({
        "app": "some/app",
        "input": {"label": "hello"},
    }, wait=False)

    assert task["input"]["label"] == "hello"
    assert patch_requests.put_calls == []


def test_headers_omit_api_version():
    """V3 is the default — no X-API-Version header should be sent."""
    client = Inference(api_key="test")
    assert "X-API-Version" not in client._headers()


def test_async_headers_omit_api_version():
    """Async client should also omit X-API-Version for V3 default."""
    client = AsyncInference(api_key="test")
    assert "X-API-Version" not in client._headers()


def test_run_raises_api_error_with_rfc9457_detail(monkeypatch):
    """HTTP errors use RFC 9457 problem+json detail field."""
    import inferencesh.client as client_mod

    class FakeRequestsModule:
        def request(self, method, url, params=None, data=None, headers=None, stream=False, timeout=None):
            if url.endswith("/apps/run") and method.upper() == "POST":
                return DummyResponse(
                    status_code=500,
                    json_data={"detail": "model overloaded", "title": "Server Error"},
                )
            return DummyResponse()

    monkeypatch.setattr(client_mod, "_require_requests", lambda: FakeRequestsModule())

    client = Inference(api_key="test")
    with pytest.raises(APIError) as exc_info:
        client.run({"app": "some/app", "input": {}}, wait=False)

    assert exc_info.value.status_code == 500
    assert exc_info.value.message == "model overloaded"


def test_run_api_error_prefers_detail_over_title(monkeypatch):
    """detail takes precedence over title in problem+json payloads."""
    import inferencesh.client as client_mod

    class FakeRequestsModule:
        def request(self, method, url, params=None, data=None, headers=None, stream=False, timeout=None):
            if url.endswith("/apps/run") and method.upper() == "POST":
                return DummyResponse(
                    status_code=403,
                    json_data={"title": "Forbidden", "detail": "quota exceeded"},
                )
            return DummyResponse()

    monkeypatch.setattr(client_mod, "_require_requests", lambda: FakeRequestsModule())

    client = Inference(api_key="test")
    with pytest.raises(APIError) as exc_info:
        client.run({"app": "some/app", "input": {}}, wait=False)

    assert exc_info.value.message == "quota exceeded"


def test_run_api_error_falls_back_to_title_without_detail(monkeypatch):
    """title is used when detail is absent (RFC 9457 minimum)."""
    import inferencesh.client as client_mod

    class FakeRequestsModule:
        def request(self, method, url, params=None, data=None, headers=None, stream=False, timeout=None):
            if url.endswith("/apps/run") and method.upper() == "POST":
                return DummyResponse(status_code=404, json_data={"title": "Not Found"})
            return DummyResponse()

    monkeypatch.setattr(client_mod, "_require_requests", lambda: FakeRequestsModule())

    client = Inference(api_key="test")
    with pytest.raises(APIError) as exc_info:
        client.run({"app": "some/app", "input": {}}, wait=False)

    assert exc_info.value.message == "Not Found"


def test_run_api_error_falls_back_to_message_without_detail_or_title(monkeypatch):
    """Legacy error bodies may expose only message when detail/title are absent."""
    import inferencesh.client as client_mod

    class FakeRequestsModule:
        def request(self, method, url, params=None, data=None, headers=None, stream=False, timeout=None):
            if url.endswith("/apps/run") and method.upper() == "POST":
                return DummyResponse(status_code=400, json_data={"message": "invalid app ref"})
            return DummyResponse()

    monkeypatch.setattr(client_mod, "_require_requests", lambda: FakeRequestsModule())

    client = Inference(api_key="test")
    with pytest.raises(APIError) as exc_info:
        client.run({"app": "some/app", "input": {}}, wait=False)

    assert exc_info.value.message == "invalid app ref"


def test_run_raises_requirements_not_met_on_412(monkeypatch, patch_requests):
    """412 with errors array must raise RequirementsNotMetError (not APIError)."""
    import inferencesh.client as client_mod

    class FakeRequestsModule:
        def request(self, method, url, params=None, data=None, headers=None, stream=False, timeout=None):
            if url.endswith("/apps/run") and method.upper() == "POST":
                return DummyResponse(
                    status_code=412,
                    json_data={
                        "errors": [
                            {
                                "type": "secret",
                                "key": "API_KEY",
                                "message": "Missing API_KEY",
                            },
                        ],
                    },
                )
            return DummyResponse()

    monkeypatch.setattr(client_mod, "_require_requests", lambda: FakeRequestsModule())

    client = Inference(api_key="test")
    with pytest.raises(RequirementsNotMetError) as exc_info:
        client.run({"app": "some/app", "input": {}}, wait=False)

    assert exc_info.value.status_code == 412
    assert exc_info.value.errors[0].key == "API_KEY"


def test_run_raises_requirements_not_met_with_add_secret_action(monkeypatch, patch_requests):
    """412 add_secret actions must survive client.run parsing for setup UIs."""
    import inferencesh.client as client_mod

    class FakeRequestsModule:
        def request(self, method, url, params=None, data=None, headers=None, stream=False, timeout=None):
            if url.endswith("/apps/run") and method.upper() == "POST":
                return DummyResponse(
                    status_code=412,
                    json_data={
                        "errors": [
                            {
                                "type": "secret",
                                "key": "acme",
                                "message": "Add Acme API keys",
                                "action": {
                                    "type": "add_secret",
                                    "provider": "acme",
                                    "secrets": ["ACME_API_KEY", "ACME_ORG_ID"],
                                    "provider_website": "https://acme.example",
                                    "instructions": "Create a key in the Acme dashboard.",
                                },
                            },
                        ],
                    },
                )
            return DummyResponse()

    monkeypatch.setattr(client_mod, "_require_requests", lambda: FakeRequestsModule())

    client = Inference(api_key="test")
    with pytest.raises(RequirementsNotMetError) as exc_info:
        client.run({"app": "some/app", "input": {}}, wait=False)

    action = exc_info.value.errors[0].action
    assert action is not None
    assert action.secrets == ["ACME_API_KEY", "ACME_ORG_ID"]
    assert action.provider_website == "https://acme.example"
    assert "Acme dashboard" in action.instructions


def test_run_raises_requirements_not_met_with_setup_action_or_alternate(
    monkeypatch, patch_requests,
):
    """412 payloads may offer connect or an add_secret alternate via action.or."""
    import inferencesh.client as client_mod

    class FakeRequestsModule:
        def request(self, method, url, params=None, data=None, headers=None, stream=False, timeout=None):
            if url.endswith("/apps/run") and method.upper() == "POST":
                return DummyResponse(
                    status_code=412,
                    json_data={
                        "errors": [
                            {
                                "type": "credential",
                                "key": "slack",
                                "message": "Connect Slack or paste a bot token",
                                "action": {
                                    "type": "connect",
                                    "provider": "slack",
                                    "or": {
                                        "type": "add_secret",
                                        "provider": "slack",
                                        "secrets": ["SLACK_BOT_TOKEN"],
                                    },
                                },
                            },
                        ],
                    },
                )
            return DummyResponse()

    monkeypatch.setattr(client_mod, "_require_requests", lambda: FakeRequestsModule())

    client = Inference(api_key="test")
    with pytest.raises(RequirementsNotMetError) as exc_info:
        client.run({"app": "some/app", "input": {}}, wait=False)

    action = exc_info.value.errors[0].action
    assert action is not None
    assert action.type == "connect"
    assert action.or_ is not None
    assert action.or_.type == "add_secret"
    assert action.or_.secrets == ["SLACK_BOT_TOKEN"]


def test_run_wait_false(tmp_path):
    """Test run() with wait=False returns task info immediately."""
    client = Inference(api_key="test")

    # run(wait=False) should return task info without waiting
    task = client.run({
        "app": "some/app",
        "input": {"text": "hello"},
        "worker_selection_mode": "private",
    }, wait=False)

    assert task["id"] == "task_123"
    assert task["status"] == 1  # RECEIVED


def test_run_wait_true(tmp_path):
    """Test run() with wait=True (default) waits for completion."""
    client = Inference(api_key="test")

    # run() with default wait=True should wait for completion
    result = client.run({
        "app": "some/app",
        "input": {"text": "hello"},
        "worker_selection_mode": "private",
    })

    assert result["id"] == "task_123"
    assert result["output"] == {"ok": True}
    assert result["logs"] == ["done"]
    assert result["status"] == TaskStatus.COMPLETED


def test_run_stream(tmp_path):
    """Test run() with stream=True returns iterator of updates."""
    client = Inference(api_key="test")

    updates = []
    for update in client.run({
        "app": "some/app",
        "input": {"text": "hello"},
        "worker_selection_mode": "private",
    }, stream=True):
        updates.append(update)
        if update.get("status") == TaskStatus.COMPLETED:
            break

    assert len(updates) >= 1
    final = updates[-1]
    assert final["id"] == "task_123"
    assert final["output"] == {"ok": True}
    assert final["status"] == TaskStatus.COMPLETED


def test_get_task(tmp_path):
    """Test get_task() returns current task state."""
    client = Inference(api_key="test")

    resp = client.get_task("task_123")

    assert resp.data["id"] == "task_123"
    assert resp.data["status"] == 7  # RUNNING


def test_cancel(tmp_path):
    """Test cancel() cancels a task."""
    client = Inference(api_key="test")

    # Should not raise
    client.cancel("task_123")


def test_stream_task(tmp_path):
    """Test stream_task() returns TaskStream for existing task."""
    client = Inference(api_key="test")

    with client.stream_task("task_123") as stream:
        updates = []
        for update in stream:
            updates.append(update)
            if update.get("status") == TaskStatus.COMPLETED:
                break

    assert len(updates) >= 1
    assert stream.result is not None
    assert stream.result["output"] == {"ok": True}


def test_stream_reconnects_on_premature_close(monkeypatch, tmp_path):
    """Test that TaskStream reconnects when stream ends without a terminal event."""
    client = Inference(api_key="test")

    call_count = 0
    original_stream_updates = client._stream_updates

    def fake_stream_updates(task_id, task):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            # First call: yield a RUNNING update then end (simulating dropped connection)
            yield {"id": task_id, "status": 7, "output": None, "created_at": "", "updated_at": "", "input": None, "logs": None}
            return  # stream ends without terminal event
        else:
            # Second call: yield COMPLETED
            yield from original_stream_updates(task_id, task)

    monkeypatch.setattr(client, "_stream_updates", fake_stream_updates)

    with client.run({"app": "some/app", "input": {"text": "hello"}}, stream=True) as stream:
        updates = list(stream)

    assert call_count == 2, f"Expected 2 stream attempts, got {call_count}"
    assert stream.result is not None
    assert stream.result["output"] == {"ok": True}
    # Should have gotten the RUNNING update from attempt 1 + COMPLETED from attempt 2
    assert len(updates) == 2
    assert updates[0]["status"] == 7
    assert updates[1]["status"] == TaskStatus.COMPLETED


def test_stream_no_reconnect_when_disabled(monkeypatch, tmp_path):
    """Test that TaskStream does NOT reconnect when auto_reconnect=False."""
    client = Inference(api_key="test")

    call_count = 0

    def fake_stream_updates(task_id, task):
        nonlocal call_count
        call_count += 1
        # Always yield only a RUNNING update and end
        yield {"id": task_id, "status": 7, "output": None, "created_at": "", "updated_at": "", "input": None, "logs": None}

    monkeypatch.setattr(client, "_stream_updates", fake_stream_updates)

    with client.run({"app": "some/app", "input": {"text": "hello"}}, stream=True, auto_reconnect=False) as stream:
        updates = list(stream)

    assert call_count == 1, "Should not reconnect when auto_reconnect=False"
    assert stream.result is None
    assert len(updates) == 1


def test_stream_reconnects_on_connection_error(monkeypatch, tmp_path):
    """Test that TaskStream reconnects on ConnectionError."""
    client = Inference(api_key="test")

    call_count = 0
    original_stream_updates = client._stream_updates

    def fake_stream_updates(task_id, task):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            raise ConnectionError("connection reset by peer")
        else:
            yield from original_stream_updates(task_id, task)

    monkeypatch.setattr(client, "_stream_updates", fake_stream_updates)

    with client.run({"app": "some/app", "input": {"text": "hello"}}, stream=True, reconnect_delay_ms=0) as stream:
        list(stream)

    assert call_count == 2
    assert stream.result is not None
    assert stream.result["output"] == {"ok": True}


def test_stream_reconciles_via_get_when_no_terminal_event(monkeypatch):
    """TaskStream GET-reconciles when the NDJSON stream ends without a terminal event."""
    client = Inference(api_key="test")

    def fake_stream_updates(task_id, task):
        yield {"id": task_id, "status": 7, "output": None}

    monkeypatch.setattr(client, "_stream_updates", fake_stream_updates)
    monkeypatch.setattr(
        client,
        "get_task",
        lambda tid: Response({
            "id": tid,
            "status": TaskStatus.COMPLETED,
            "output": {"reconciled": True},
}),
    )

    with client.run({"app": "some/app", "input": {}}, stream=True, auto_reconnect=False) as stream:
        updates = list(stream)

    assert stream.result is not None
    assert stream.result["output"] == {"reconciled": True}
    assert updates[-1]["status"] == TaskStatus.COMPLETED


def test_stream_reconcile_raises_on_failed_task(monkeypatch):
    """GET reconciliation must surface FAILED tasks as RuntimeError."""
    client = Inference(api_key="test")

    def fake_stream_updates(task_id, task):
        yield {"id": task_id, "status": 7}

    monkeypatch.setattr(client, "_stream_updates", fake_stream_updates)
    monkeypatch.setattr(
        client,
        "get_task",
        lambda tid: Response({"id": tid, "status": TaskStatus.FAILED, "error": "GPU OOM"}),
    )

    with pytest.raises(RuntimeError, match="GPU OOM"):
        with client.run({"app": "some/app", "input": {}}, stream=True, auto_reconnect=False) as stream:
            list(stream)


def test_stream_reconcile_raises_on_cancelled_task(monkeypatch):
    """GET reconciliation must surface CANCELLED tasks as RuntimeError."""
    client = Inference(api_key="test")

    def fake_stream_updates(task_id, task):
        yield {"id": task_id, "status": 7}

    monkeypatch.setattr(client, "_stream_updates", fake_stream_updates)
    monkeypatch.setattr(
        client,
        "get_task",
        lambda tid: Response({"id": tid, "status": TaskStatus.CANCELLED},)
    )

    with pytest.raises(RuntimeError, match="Task cancelled"):
        with client.run({"app": "some/app", "input": {}}, stream=True, auto_reconnect=False) as stream:
            list(stream)


def test_stream_reconcile_cancelled_task_keeps_output(monkeypatch):
    """A task cancelled after its app returned ends CANCELLED with the result as output;
    TaskCancelled carries that task so the output stays reachable."""
    client = Inference(api_key="test")

    def fake_stream_updates(task_id, task):
        yield {"id": task_id, "status": 7}

    monkeypatch.setattr(client, "_stream_updates", fake_stream_updates)
    monkeypatch.setattr(
        client,
        "get_task",
        lambda tid: Response({
            "id": tid,
            "status": TaskStatus.CANCELLED,
            "output": {"partial": True},
        }),
    )

    with pytest.raises(TaskCancelled, match="Task cancelled") as exc_info:
        with client.run(
            {"app": "some/app", "input": {}}, stream=True, auto_reconnect=False,
        ) as stream:
            list(stream)

    assert exc_info.value.task["id"] == "task_123"
    assert exc_info.value.task["status"] == TaskStatus.CANCELLED
    assert exc_info.value.task["output"] == {"partial": True}
    assert stream.error is exc_info.value
    assert stream.result is None


def test_stream_reconcile_raises_on_rejected_task(monkeypatch):
    """GET reconciliation must surface REJECTED admission failures as RuntimeError."""
    client = Inference(api_key="test")

    def fake_stream_updates(task_id, task):
        yield {"id": task_id, "status": 7}

    monkeypatch.setattr(client, "_stream_updates", fake_stream_updates)
    monkeypatch.setattr(
        client,
        "get_task",
        lambda tid: Response({
            "id": tid,
            "status": TaskStatus.REJECTED,
            "error": "insufficient balance",
        }),
    )

    with pytest.raises(RuntimeError, match="Task rejected: insufficient balance"):
        with client.run({"app": "some/app", "input": {}}, stream=True, auto_reconnect=False) as stream:
            list(stream)


def test_wait_for_completion_reconciles_via_get_when_stream_ends_without_terminal(monkeypatch):
    """wait_for_completion GET-reconciles when the stream ends without a terminal event."""
    client = Inference(api_key="test")

    def fake_stream_updates(task_id, task):
        yield {"id": task_id, "status": 7}

    monkeypatch.setattr(client, "_stream_updates", fake_stream_updates)
    monkeypatch.setattr(
        client,
        "get_task",
        lambda tid: Response({
            "id": tid,
            "status": TaskStatus.COMPLETED,
            "output": {"reconciled": True},
}),
    )

    result = client.wait_for_completion("task_123")

    assert result["status"] == TaskStatus.COMPLETED
    assert result["output"] == {"reconciled": True}


def test_wait_for_completion_raises_timeout_when_task_stays_non_terminal(monkeypatch):
    """wait_for_completion raises TimeoutError when GET still shows a non-terminal task."""
    client = Inference(api_key="test")

    def fake_stream_updates(task_id, task):
        yield {"id": task_id, "status": 7}

    monkeypatch.setattr(client, "_stream_updates", fake_stream_updates)
    monkeypatch.setattr(
        client,
        "get_task",
        lambda tid: Response({"id": tid, "status": TaskStatus.RUNNING},)
    )

    with pytest.raises(TimeoutError, match="did not complete within"):
        client.wait_for_completion("task_123", timeout=0)


def test_wait_for_completion_timeout_still_returns_completed_task_from_get(monkeypatch):
    """On timeout expiry, a terminal GET result is returned instead of TimeoutError."""
    client = Inference(api_key="test")

    def fake_stream_updates(task_id, task):
        yield {"id": task_id, "status": 7}

    monkeypatch.setattr(client, "_stream_updates", fake_stream_updates)
    monkeypatch.setattr(
        client,
        "get_task",
        lambda tid: Response({
            "id": tid,
            "status": TaskStatus.COMPLETED,
            "output": {"late": True},
}),
    )

    result = client.wait_for_completion("task_123", timeout=0)

    assert result["output"] == {"late": True}


def test_wait_for_completion_raises_on_failed_stream_event(monkeypatch):
    """wait_for_completion must surface FAILED stream events immediately."""
    client = Inference(api_key="test")

    def fake_stream_updates(task_id, task):
        yield {"id": task_id, "status": TaskStatus.FAILED, "error": "GPU OOM"}

    monkeypatch.setattr(client, "_stream_updates", fake_stream_updates)

    with pytest.raises(RuntimeError, match="GPU OOM"):
        client.wait_for_completion("task_123")


def test_wait_for_completion_raises_on_cancelled_stream_event(monkeypatch):
    """wait_for_completion must surface CANCELLED stream events immediately."""
    client = Inference(api_key="test")

    def fake_stream_updates(task_id, task):
        yield {"id": task_id, "status": TaskStatus.CANCELLED, "output": {"partial": True}}

    monkeypatch.setattr(client, "_stream_updates", fake_stream_updates)

    with pytest.raises(TaskCancelled, match="Task cancelled") as exc_info:
        client.wait_for_completion("task_123")

    assert exc_info.value.task["output"] == {"partial": True}


def test_wait_for_completion_get_reconcile_raises_on_cancelled_task(monkeypatch):
    """GET reconciliation after stream end raises TaskCancelled carrying the task;
    output is None when the app returned nothing."""
    client = Inference(api_key="test")

    def fake_stream_updates(task_id, task):
        yield {"id": task_id, "status": 7}

    monkeypatch.setattr(client, "_stream_updates", fake_stream_updates)
    monkeypatch.setattr(
        client,
        "get_task",
        lambda tid: Response({"id": tid, "status": TaskStatus.CANCELLED, "output": None}),
    )

    with pytest.raises(TaskCancelled, match="Task cancelled") as exc_info:
        client.wait_for_completion("task_123")

    assert exc_info.value.task["id"] == "task_123"
    assert exc_info.value.task["output"] is None


def test_run_cancelled_via_stream_event_raises_task_cancelled_with_output(monkeypatch):
    """run(wait=True) surfaces a CANCELLED NDJSON event as TaskCancelled with the
    stripped task (output included), through _process_stream_event."""
    client = Inference(api_key="test")
    original_request = client._request

    def fake_request(method, url, **kwargs):
        if url.endswith("/stream"):
            return DummyResponse(lines=[
                json.dumps({"id": "task_123", "status": TaskStatus.RUNNING}),
                json.dumps({
                    "id": "task_123",
                    "status": TaskStatus.CANCELLED,
                    "output": {"partial": True},
                    "worker_id": "w-1",
                }),
            ])
        return original_request(method, url, **kwargs)

    monkeypatch.setattr(client, "_request", fake_request)

    with pytest.raises(TaskCancelled, match="task cancelled") as exc_info:
        client.run({"app": "some/app", "input": {}})

    assert exc_info.value.task["output"] == {"partial": True}
    assert exc_info.value.task["status"] == TaskStatus.CANCELLED
    assert "worker_id" not in exc_info.value.task


def test_wait_for_completion_raises_on_rejected_stream_event(monkeypatch):
    """wait_for_completion must surface REJECTED stream events immediately."""
    client = Inference(api_key="test")

    def fake_stream_updates(task_id, task):
        yield {"id": task_id, "status": TaskStatus.REJECTED, "error": "no payment method"}

    monkeypatch.setattr(client, "_stream_updates", fake_stream_updates)

    with pytest.raises(RuntimeError, match="Task rejected: no payment method"):
        client.wait_for_completion("task_123")


def test_wait_for_completion_get_reconcile_raises_on_rejected_task(monkeypatch):
    """GET reconciliation after stream end must raise on REJECTED tasks."""
    client = Inference(api_key="test")

    def fake_stream_updates(task_id, task):
        yield {"id": task_id, "status": 7}

    monkeypatch.setattr(client, "_stream_updates", fake_stream_updates)
    monkeypatch.setattr(
        client,
        "get_task",
        lambda tid: Response({"id": tid, "status": TaskStatus.REJECTED}),
    )

    with pytest.raises(RuntimeError, match="Task rejected"):
        client.wait_for_completion("task_123")


def test_wait_for_completion_get_reconcile_raises_on_failed_task(monkeypatch):
    """GET reconciliation after stream end must raise on FAILED tasks."""
    client = Inference(api_key="test")

    def fake_stream_updates(task_id, task):
        yield {"id": task_id, "status": 7}

    monkeypatch.setattr(client, "_stream_updates", fake_stream_updates)
    monkeypatch.setattr(
        client,
        "get_task",
        lambda tid: Response({"id": tid, "status": TaskStatus.FAILED, "error": "worker crashed"},)
    )

    with pytest.raises(TaskFailed, match="worker crashed") as exc_info:
        client.wait_for_completion("task_123")

    assert exc_info.value.task["error"] == "worker crashed"
    assert exc_info.value.task["status"] == TaskStatus.FAILED


def test_stream_manager_routes_partial_data_to_on_partial_data():
    """StreamManager dispatches {data, fields} envelopes to on_partial_data."""
    partial_calls = []
    data_calls = []

    def create_source():
        return [
            {"data": {"x": 1}, "fields": ["x"]},
            {"plain": True},
        ]

    mgr = StreamManager(
        create_event_source=create_source,
        auto_reconnect=False,
        on_partial_data=lambda data, fields: partial_calls.append((data, fields)),
        on_data=lambda data: data_calls.append(data),
    )
    mgr.connect()

    assert partial_calls == [({"x": 1}, ["x"])]
    assert data_calls == [{"plain": True}]


def test_stream_manager_partial_envelope_falls_back_to_on_data():
    """Without on_partial_data, StreamManager passes unwrapped data to on_data."""
    data_calls = []

    mgr = StreamManager(
        create_event_source=lambda: [{"data": {"x": 1}, "fields": ["x"]}],
        auto_reconnect=False,
        on_data=lambda data: data_calls.append(data),
    )
    mgr.connect()

    assert data_calls == [{"x": 1}]


def test_iter_ndjson_unwraps_partial_data_envelope():
    """NDJSON partial updates with data/fields envelope are unwrapped before yielding."""
    client = Inference(api_key="test")
    inner = {"id": "task_123", "status": 7, "output": {"partial": True}}
    line = json.dumps({"data": inner, "fields": ["output"]})
    resp = DummyResponse(status_code=200, lines=[line])

    assert list(client._iter_ndjson(resp)) == [inner]


def test_iter_ndjson_yields_delta_events_unchanged():
    """Delta NDJSON lines must pass through for apply_delta_event consumers."""
    client = Inference(api_key="test")
    delta_evt = {"event": "delta", "data": {"delta": {"response": "x"}, "seq": 1}}
    resp = DummyResponse(status_code=200, lines=[json.dumps(delta_evt)])

    assert list(client._iter_ndjson(resp)) == [delta_evt]


def test_stream_updates_applies_delta_events_and_merges_into_completion(monkeypatch):
    """Task streams accumulate DeltaEvent payloads and merge into the terminal output."""
    from inferencesh import client as client_mod

    stream_lines = [
        json.dumps({"event": "delta", "data": {"delta": {"response": "Hel"}, "seq": 1}}),
        json.dumps({"event": "delta", "data": {"delta": {"response": "lo"}, "seq": 2}}),
        json.dumps({"id": "task_123", "status": TaskStatus.COMPLETED, "output": {}}),
    ]

    class StreamFakeRequests:
        def request(self, method, url, **kwargs):
            if "/tasks/task_123/stream" in url and kwargs.get("stream"):
                return DummyResponse(status_code=200, lines=stream_lines)
            if "/tasks/task_123" in url and method.upper() == "GET" and "/stream" not in url:
                return DummyResponse(json_data={"id": "task_123", "status": TaskStatus.RUNNING})
            return DummyResponse()

        def put(self, *args, **kwargs):
            return DummyResponse(status_code=200)

    monkeypatch.setattr(client_mod, "_require_requests", lambda: StreamFakeRequests())

    client = Inference(api_key="test")
    task = {"id": "task_123", "status": TaskStatus.RUNNING}
    updates = list(client._stream_updates("task_123", task))

    assert updates[0]["_delta"] is True
    assert updates[0]["output"]["response"] == "Hel"
    assert updates[1]["_delta"] is True
    assert updates[1]["output"]["response"] == "Hello"
    assert updates[-1]["status"] == TaskStatus.COMPLETED
    assert updates[-1]["output"]["response"] == "Hello"


@pytest.mark.asyncio
async def test_async_stream_updates_applies_delta_events_and_merges_into_completion(monkeypatch):
    """Async task streams must mirror sync delta accumulation and terminal merge."""
    import inferencesh.client as client_mod

    stream_lines = [
        json.dumps({"event": "delta", "data": {"delta": {"response": "Hel"}, "seq": 1}}),
        json.dumps({"event": "delta", "data": {"delta": {"response": "lo"}, "seq": 2}}),
        json.dumps({"id": "task_async_delta", "status": TaskStatus.COMPLETED, "output": {}}),
    ]

    class DeltaStreamSession(MockClientSession):
        def _get_response(self, method, url, kwargs):
            if url.endswith("/tasks/task_async_delta/stream") and method.upper() == "GET":
                encoded = [f"{line}\n".encode() for line in stream_lines]
                return MockAsyncResponse(status=200, lines=encoded)
            if "/tasks/task_async_delta" in url and method.upper() == "GET":
                return MockAsyncResponse(json_data={
                    "id": "task_async_delta",
                    "status": TaskStatus.RUNNING,
                })
            return super()._get_response(method, url, kwargs)

    mock_aiohttp = MagicMock()
    mock_aiohttp.ClientTimeout = MagicMock(return_value=MagicMock())
    mock_aiohttp.ClientSession = lambda **kwargs: DeltaStreamSession({})

    async def require_aiohttp():
        return mock_aiohttp

    monkeypatch.setattr(client_mod, "_require_aiohttp", require_aiohttp)

    client = AsyncInference(api_key="test")
    client._base_url = "https://api.example.com"
    task = {"id": "task_async_delta", "status": TaskStatus.RUNNING}
    updates = [u async for u in client._stream_updates("task_async_delta", task)]

    assert updates[0]["_delta"] is True
    assert updates[0]["output"]["response"] == "Hel"
    assert updates[1]["_delta"] is True
    assert updates[1]["output"]["response"] == "Hello"
    assert updates[-1]["status"] == TaskStatus.COMPLETED
    assert updates[-1]["output"]["response"] == "Hello"


def test_upload_and_recursive_input(monkeypatch, tmp_path, patch_requests):
    """Test that local file paths in input are uploaded and replaced with URIs."""
    # Create a small file
    file_path = tmp_path / "image.png"
    file_path.write_bytes(b"PNGDATA")

    client = Inference(api_key="test")

    # Input contains a local path - should be uploaded and replaced by uri before /run
    # Use wait=False to get just the task info back
    task = client.run({
        "app": "some/app",
        "input": {"image": str(file_path)},
        "worker_selection_mode": "private",
    }, wait=False)

    # The mocked /run echoes input; ensure it is not the raw path anymore (upload replaced it)
    assert task["input"]["image"] != str(file_path)
    assert task["input"]["image"].startswith("https://cloud.inference.sh/")


def test_upload_file_from_bytes(tmp_path, patch_requests):
    """Test upload_file() with bytes data."""
    client = Inference(api_key="test")

    file_obj = client.upload_file(b"PNGDATA")

    assert file_obj["id"] == "file_1"
    assert file_obj["uri"] == "https://cloud.inference.sh/u/user/file_1.png"
    assert len(patch_requests.put_calls) == 1
    assert patch_requests.put_calls[0]["size"] == 7  # len(b"PNGDATA")


def test_upload_file_from_path(tmp_path, patch_requests):
    """Test upload_file() with file path."""
    file_path = tmp_path / "test.txt"
    file_path.write_bytes(b"hello world")

    client = Inference(api_key="test")

    file_obj = client.upload_file(str(file_path))

    assert file_obj["id"] == "file_1"
    assert file_obj["uri"] == "https://cloud.inference.sh/u/user/file_1.png"
    assert len(patch_requests.put_calls) == 1
    assert patch_requests.put_calls[0]["size"] == 11  # len(b"hello world")


def test_upload_file_deletes_record_when_storage_put_fails(monkeypatch):
    """A failed storage PUT must drop the empty file record (v0.46 upload cleanup)."""
    import inferencesh.client as client_mod

    api_calls = []

    def fake_request(method, url, params=None, data=None, headers=None, stream=False, timeout=None):
        api_calls.append((method.upper(), url))
        if url.endswith("/files") and method.upper() == "POST":
            return DummyResponse(json_data=[
                {"id": "file_1", "upload_url": "https://upload.example.com/file"},
            ])
        if url.endswith("/files/file_1") and method.upper() == "DELETE":
            return DummyResponse(status_code=204, json_data=None)
        return DummyResponse()

    class FakeRequestsModule:
        def request(self, *args, **kwargs):
            return fake_request(*args, **kwargs)

        def put(self, url, data=None, headers=None):
            resp = DummyResponse(status_code=403, text="Forbidden")
            resp.reason = "Forbidden"
            return resp

    monkeypatch.setattr(client_mod, "_require_requests", lambda: FakeRequestsModule())

    client = Inference(api_key="test")
    with pytest.raises(RuntimeError, match="Failed to upload file content: Forbidden"):
        client.upload_file(b"PNGDATA")

    assert ("DELETE", "https://api.inference.sh/files/file_1") in api_calls


def test_files_delete_via_namespace(monkeypatch):
    """files.delete issues DELETE /files/{id}."""
    import inferencesh.client as client_mod

    deleted = []

    def fake_request(method, url, params=None, data=None, headers=None, stream=False, timeout=None):
        if method.upper() == "DELETE" and url.endswith("/files/my-file"):
            deleted.append(url)
            return DummyResponse(status_code=204, json_data=None)
        return DummyResponse()

    class FakeRequestsModule:
        def request(self, *args, **kwargs):
            return fake_request(*args, **kwargs)

        def put(self, url, data=None, headers=None):
            return DummyResponse(status_code=200)

    monkeypatch.setattr(client_mod, "_require_requests", lambda: FakeRequestsModule())

    client = Inference(api_key="test")
    resp = client.files.delete("my-file")

    assert deleted == ["https://api.inference.sh/files/my-file"]
    assert resp.data is None


def test_held_request_problem_body_raises_api_error(monkeypatch):
    """A 200 whose body is RFC 9457 problem+json must raise APIError (exec wait, import/export)."""
    import inferencesh.client as client_mod

    class FakeRequestsModule:
        def request(self, method, url, params=None, data=None, headers=None, stream=False, timeout=None):
            return DummyResponse(
                status_code=200,
                json_data={
                    "type": "https://inference.sh/problems/internal",
                    "title": "Internal",
                    "status": 500,
                    "detail": "held request failed",
                },
            )

        def put(self, url, data=None, headers=None):
            return DummyResponse(status_code=200)

    monkeypatch.setattr(client_mod, "_require_requests", lambda: FakeRequestsModule())

    client = Inference(api_key="test")
    with pytest.raises(APIError, match="HTTP 500: held request failed") as info:
        client._request("get", "/held")

    assert info.value.status_code == 500


def test_task_status_enum():
    """Test TaskStatus enum values."""
    assert TaskStatus.RECEIVED == 1
    assert TaskStatus.QUEUED == 2
    assert TaskStatus.DISPATCHED == 3
    assert TaskStatus.PREPARING == 4
    assert TaskStatus.SERVING == 5
    assert TaskStatus.SETTING_UP == 6
    assert TaskStatus.RUNNING == 7
    assert TaskStatus.CANCELLING == 8
    assert TaskStatus.UPLOADING == 9
    assert TaskStatus.COMPLETED == 10
    assert TaskStatus.FAILED == 11
    assert TaskStatus.CANCELLED == 12
    assert TaskStatus.REJECTED == 13


# ==================== Async Tests ====================

class MockAsyncResponse:
    """Mock aiohttp response for async tests."""
    def __init__(self, json_data=None, status=200, lines=None):
        self._json_data = json_data if json_data is not None else {}
        self.status = status
        self._lines = lines or []
        self.content_type = "application/json"

    @property
    def ok(self):
        return 200 <= self.status < 300

    async def text(self):
        return json.dumps(self._json_data)

    async def json(self):
        return self._json_data

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    @property
    def content(self):
        """Async iterator for SSE lines."""
        return MockAsyncIterator(self._lines)


class MockAsyncIterator:
    """Mock async iterator for SSE content."""
    def __init__(self, lines):
        self._lines = iter(lines)

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            return next(self._lines)
        except StopIteration:
            raise StopAsyncIteration


class MockClientSession:
    """Mock aiohttp.ClientSession."""
    def __init__(self, responses):
        self._responses = responses

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    def request(self, method, url, **kwargs):
        return self._get_response(method, url, kwargs)

    def get(self, url, **kwargs):
        return self._get_response("GET", url, kwargs)

    def post(self, url, **kwargs):
        return self._get_response("POST", url, kwargs)

    def put(self, url, **kwargs):
        return self._get_response("PUT", url, kwargs)

    def _get_response(self, method, url, kwargs):
        # Create task
        if url.endswith("/apps/run") and method.upper() == "POST":
            data = kwargs.get("json", {})
            return MockAsyncResponse(json_data={
                "id": "task_async_123",
                "status": 1,
                "input": data.get("input"),
            })

        # Get task
        if "/tasks/task_async_123" in url and method.upper() == "GET" and not url.endswith("/stream"):
            return MockAsyncResponse(json_data={
                "id": "task_async_123",
                "status": 7,  # RUNNING
                "input": {"text": "hello"},
            })

        # NDJSON stream
        if url.endswith("/tasks/task_async_123/stream") and method.upper() == "GET":
            event_payload = json.dumps({
                "id": "task_async_123",
                "status": 10,  # COMPLETED
                "output": {"async_ok": True},
                "logs": ["async_done"],
            })
            lines = [
                f"{event_payload}\n".encode(),
            ]
            return MockAsyncResponse(status=200, lines=lines)

        # Cancel
        if url.endswith("/tasks/task_async_123/cancel") and method.upper() == "POST":
            return MockAsyncResponse(json_data=None, status=204)

        # Files create
        if url.endswith("/files") and method.upper() == "POST":
            return MockAsyncResponse(json_data=[
                {
                    "id": "file_async_1",
                    "uri": "https://cloud.inference.sh/u/user/file_async_1.png",
                    "upload_url": "https://upload.example.com/async_file",
                }
            ])

        # File upload PUT
        if method.upper() == "PUT":
            return MockAsyncResponse(status=200)

        return MockAsyncResponse()


@pytest.fixture
def patch_aiohttp(monkeypatch):
    """Patch aiohttp for async tests."""
    mock_aiohttp = MagicMock()
    mock_aiohttp.ClientTimeout = MagicMock(return_value=MagicMock())
    mock_aiohttp.ClientSession = lambda **kwargs: MockClientSession({})

    async def require_aiohttp():
        return mock_aiohttp

    from inferencesh import client as client_mod
    monkeypatch.setattr(client_mod, "_require_aiohttp", require_aiohttp)

    return mock_aiohttp


def _async_failing_run_response(status, json_data):
    """Build a mock aiohttp response for /apps/run failures."""

    class FailingResponse:
        def __init__(self):
            self.status = status
            self.content_type = "application/json"

        @property
        def ok(self):
            return False

        async def text(self):
            return json.dumps(json_data)

        async def json(self):
            return json.loads(await self.text())

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

    class FailingClientSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        def request(self, method, url, **kwargs):
            if url.endswith("/apps/run"):
                return FailingResponse()
            return MockAsyncResponse()

    return FailingClientSession


@pytest.mark.asyncio
async def test_async_run_raises_api_error_with_rfc9457_detail(monkeypatch):
    """Async HTTP errors must parse RFC 9457 problem+json detail like sync."""
    import inferencesh.client as client_mod

    mock_aiohttp = MagicMock()
    mock_aiohttp.ClientTimeout = MagicMock(return_value=MagicMock())
    mock_aiohttp.ClientSession = lambda **kwargs: _async_failing_run_response(
        500, {"detail": "model overloaded", "title": "Server Error"},
    )()

    async def require_aiohttp():
        return mock_aiohttp

    monkeypatch.setattr(client_mod, "_require_aiohttp", require_aiohttp)

    client = AsyncInference(api_key="test")
    with pytest.raises(APIError) as exc_info:
        await client.run({"app": "some/app", "input": {}}, wait=False)

    assert exc_info.value.status_code == 500
    assert exc_info.value.message == "model overloaded"


@pytest.mark.asyncio
async def test_async_run_api_error_falls_back_to_title_without_detail(monkeypatch):
    """Async client uses title when detail is absent (RFC 9457 minimum)."""
    import inferencesh.client as client_mod

    mock_aiohttp = MagicMock()
    mock_aiohttp.ClientTimeout = MagicMock(return_value=MagicMock())
    mock_aiohttp.ClientSession = lambda **kwargs: _async_failing_run_response(
        404, {"title": "Not Found"},
    )()

    async def require_aiohttp():
        return mock_aiohttp

    monkeypatch.setattr(client_mod, "_require_aiohttp", require_aiohttp)

    client = AsyncInference(api_key="test")
    with pytest.raises(APIError) as exc_info:
        await client.run({"app": "some/app", "input": {}}, wait=False)

    assert exc_info.value.message == "Not Found"


@pytest.mark.asyncio
async def test_async_run_api_error_prefers_detail_over_title(monkeypatch):
    """Async client must prefer detail over title, matching sync RFC 9457 parsing."""
    import inferencesh.client as client_mod

    mock_aiohttp = MagicMock()
    mock_aiohttp.ClientTimeout = MagicMock(return_value=MagicMock())
    mock_aiohttp.ClientSession = lambda **kwargs: _async_failing_run_response(
        403, {"title": "Forbidden", "detail": "quota exceeded"},
    )()

    async def require_aiohttp():
        return mock_aiohttp

    monkeypatch.setattr(client_mod, "_require_aiohttp", require_aiohttp)

    client = AsyncInference(api_key="test")
    with pytest.raises(APIError) as exc_info:
        await client.run({"app": "some/app", "input": {}}, wait=False)

    assert exc_info.value.message == "quota exceeded"


@pytest.mark.asyncio
async def test_async_run_api_error_falls_back_to_message_without_detail_or_title(monkeypatch):
    """Async client must fall back to message when detail/title are absent."""
    import inferencesh.client as client_mod

    mock_aiohttp = MagicMock()
    mock_aiohttp.ClientTimeout = MagicMock(return_value=MagicMock())
    mock_aiohttp.ClientSession = lambda **kwargs: _async_failing_run_response(
        400, {"message": "invalid app ref"},
    )()

    async def require_aiohttp():
        return mock_aiohttp

    monkeypatch.setattr(client_mod, "_require_aiohttp", require_aiohttp)

    client = AsyncInference(api_key="test")
    with pytest.raises(APIError) as exc_info:
        await client.run({"app": "some/app", "input": {}}, wait=False)

    assert exc_info.value.message == "invalid app ref"


@pytest.mark.asyncio
async def test_async_run_raises_requirements_not_met_on_412(monkeypatch):
    """Async 412 with errors array must raise RequirementsNotMetError."""
    import inferencesh.client as client_mod

    class FailingResponse:
        def __init__(self):
            self.status = 412
            self.content_type = "application/json"

        @property
        def ok(self):
            return False

        async def text(self):
            return json.dumps({
                "errors": [{"type": "secret", "key": "API_KEY", "message": "Missing API_KEY"}],
            })

        async def json(self):
            return json.loads(await self.text())

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

    class FailingClientSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        def request(self, method, url, **kwargs):
            if url.endswith("/apps/run"):
                return FailingResponse()
            return MockAsyncResponse()

    mock_aiohttp = MagicMock()
    mock_aiohttp.ClientTimeout = MagicMock(return_value=MagicMock())
    mock_aiohttp.ClientSession = lambda **kwargs: FailingClientSession()

    async def require_aiohttp():
        return mock_aiohttp

    monkeypatch.setattr(client_mod, "_require_aiohttp", require_aiohttp)

    client = AsyncInference(api_key="test")
    with pytest.raises(RequirementsNotMetError) as exc_info:
        await client.run({"app": "some/app", "input": {}}, wait=False)

    assert exc_info.value.errors[0].key == "API_KEY"


@pytest.mark.asyncio
async def test_async_run_raises_requirements_not_met_with_add_secret_action(monkeypatch):
    """Async client.run must preserve add_secret setup metadata from 412 payloads."""
    import inferencesh.client as client_mod

    class FailingResponse:
        def __init__(self):
            self.status = 412
            self.content_type = "application/json"

        @property
        def ok(self):
            return False

        async def text(self):
            return json.dumps({
                "errors": [
                    {
                        "type": "secret",
                        "key": "acme",
                        "message": "Add Acme API keys",
                        "action": {
                            "type": "add_secret",
                            "provider": "acme",
                            "secrets": ["ACME_API_KEY"],
                            "provider_website": "https://acme.example",
                            "instructions": "Create a key in the Acme dashboard.",
                        },
                    },
                ],
            })

        async def json(self):
            return json.loads(await self.text())

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

    class FailingClientSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        def request(self, method, url, **kwargs):
            if url.endswith("/apps/run"):
                return FailingResponse()
            return MockAsyncResponse()

    mock_aiohttp = MagicMock()
    mock_aiohttp.ClientTimeout = MagicMock(return_value=MagicMock())
    mock_aiohttp.ClientSession = lambda **kwargs: FailingClientSession()

    async def require_aiohttp():
        return mock_aiohttp

    monkeypatch.setattr(client_mod, "_require_aiohttp", require_aiohttp)

    client = AsyncInference(api_key="test")
    with pytest.raises(RequirementsNotMetError) as exc_info:
        await client.run({"app": "some/app", "input": {}}, wait=False)

    action = exc_info.value.errors[0].action
    assert action is not None
    assert action.secrets == ["ACME_API_KEY"]
    assert action.provider_website == "https://acme.example"


@pytest.mark.asyncio
async def test_async_run_wait_false(patch_aiohttp):
    """Test async run() with wait=False returns task info immediately."""
    client = AsyncInference(api_key="test")

    task = await client.run({
        "app": "some/app",
        "input": {"text": "hello"},
    }, wait=False)

    assert task["id"] == "task_async_123"
    assert task["status"] == 1  # RECEIVED


@pytest.mark.asyncio
async def test_async_run_wait_true(patch_aiohttp):
    """Test async run() with wait=True (default) waits for completion."""
    client = AsyncInference(api_key="test")

    result = await client.run({
        "app": "some/app",
        "input": {"text": "hello"},
    })

    assert result["id"] == "task_async_123"
    assert result["output"] == {"async_ok": True}
    assert result["status"] == TaskStatus.COMPLETED


@pytest.mark.asyncio
async def test_async_run_stream(patch_aiohttp):
    """Test async run() with stream=True returns async iterator."""
    client = AsyncInference(api_key="test")

    updates = []
    async for update in await client.run({
        "app": "some/app",
        "input": {"text": "hello"},
    }, stream=True):
        updates.append(update)
        if update.get("status") == TaskStatus.COMPLETED:
            break

    assert len(updates) >= 1
    final = updates[-1]
    assert final["id"] == "task_async_123"
    assert final["output"] == {"async_ok": True}
    assert final["status"] == TaskStatus.COMPLETED


@pytest.mark.asyncio
async def test_async_get_task(patch_aiohttp):
    """Test async get_task() returns current task state."""
    client = AsyncInference(api_key="test")

    resp = await client.get_task("task_async_123")

    assert resp.data["id"] == "task_async_123"
    assert resp.data["status"] == 7  # RUNNING


@pytest.mark.asyncio
async def test_async_cancel(patch_aiohttp):
    """Test async cancel() cancels a task."""
    client = AsyncInference(api_key="test")

    # Should not raise
    await client.cancel("task_async_123")


@pytest.mark.asyncio
async def test_async_stream_reconciles_via_get_when_no_terminal_event(monkeypatch, patch_aiohttp):
    """AsyncTaskStream GET-reconciles when the NDJSON stream ends without a terminal event."""
    client = AsyncInference(api_key="test")

    async def fake_stream_updates(task_id, task):
        yield {"id": task_id, "status": 7, "output": None}

    async def fake_get_task(tid):
        return Response({
            "id": tid,
            "status": TaskStatus.COMPLETED,
            "output": {"reconciled": True},
        })

    monkeypatch.setattr(client, "_stream_updates", fake_stream_updates)
    monkeypatch.setattr(client, "get_task", fake_get_task)

    async with await client.run({"app": "some/app", "input": {}}, stream=True, auto_reconnect=False) as stream:
        updates = [update async for update in stream]

    assert stream.result is not None
    assert stream.result["output"] == {"reconciled": True}
    assert updates[-1]["status"] == TaskStatus.COMPLETED


@pytest.mark.asyncio
async def test_async_stream_reconcile_raises_on_failed_task(monkeypatch, patch_aiohttp):
    """AsyncTaskStream GET reconciliation must surface FAILED tasks as RuntimeError."""
    client = AsyncInference(api_key="test")

    async def fake_stream_updates(task_id, task):
        yield {"id": task_id, "status": 7}

    async def fake_get_task(tid):
        return Response({"id": tid, "status": TaskStatus.FAILED, "error": "GPU OOM"})

    monkeypatch.setattr(client, "_stream_updates", fake_stream_updates)
    monkeypatch.setattr(client, "get_task", fake_get_task)

    with pytest.raises(RuntimeError, match="GPU OOM"):
        async with await client.run(
            {"app": "some/app", "input": {}}, stream=True, auto_reconnect=False,
        ) as stream:
            async for _ in stream:
                pass


@pytest.mark.asyncio
async def test_async_stream_reconcile_raises_on_cancelled_task(monkeypatch, patch_aiohttp):
    """AsyncTaskStream GET reconciliation must surface CANCELLED tasks as RuntimeError."""
    client = AsyncInference(api_key="test")

    async def fake_stream_updates(task_id, task):
        yield {"id": task_id, "status": 7}

    async def fake_get_task(tid):
        return Response({
            "id": tid,
            "status": TaskStatus.CANCELLED,
            "output": {"partial": True},
        })

    monkeypatch.setattr(client, "_stream_updates", fake_stream_updates)
    monkeypatch.setattr(client, "get_task", fake_get_task)

    with pytest.raises(TaskCancelled, match="Task cancelled") as exc_info:
        async with await client.run(
            {"app": "some/app", "input": {}}, stream=True, auto_reconnect=False,
        ) as stream:
            async for _ in stream:
                pass

    assert exc_info.value.task["output"] == {"partial": True}


@pytest.mark.asyncio
async def test_async_wait_for_completion_raises_task_cancelled_with_output(
    monkeypatch, patch_aiohttp,
):
    """Async wait_for_completion raises TaskCancelled carrying the cancelled task's output."""
    client = AsyncInference(api_key="test")

    async def fake_stream_updates(task_id, task):
        yield {"id": task_id, "status": 7}

    async def fake_get_task(tid):
        return Response({
            "id": tid,
            "status": TaskStatus.CANCELLED,
            "output": {"partial": True},
        })

    monkeypatch.setattr(client, "_stream_updates", fake_stream_updates)
    monkeypatch.setattr(client, "get_task", fake_get_task)

    with pytest.raises(TaskCancelled, match="Task cancelled") as exc_info:
        await client.wait_for_completion("task_async_123")

    assert exc_info.value.task["output"] == {"partial": True}


@pytest.mark.asyncio
async def test_async_stream_reconcile_raises_on_rejected_task(monkeypatch, patch_aiohttp):
    """AsyncTaskStream GET reconciliation must surface REJECTED tasks as RuntimeError."""
    client = AsyncInference(api_key="test")

    async def fake_stream_updates(task_id, task):
        yield {"id": task_id, "status": 7}

    async def fake_get_task(tid):
        return Response({
            "id": tid,
            "status": TaskStatus.REJECTED,
            "error": "admission refused",
        })

    monkeypatch.setattr(client, "_stream_updates", fake_stream_updates)
    monkeypatch.setattr(client, "get_task", fake_get_task)

    with pytest.raises(RuntimeError, match="Task rejected: admission refused"):
        async with await client.run(
            {"app": "some/app", "input": {}}, stream=True, auto_reconnect=False,
        ) as stream:
            async for _ in stream:
                pass


@pytest.mark.asyncio
async def test_async_wait_for_completion_raises_on_rejected_stream_event(monkeypatch, patch_aiohttp):
    """Async wait_for_completion must surface REJECTED stream events immediately."""
    client = AsyncInference(api_key="test")

    async def fake_stream_updates(task_id, task):
        yield {"id": task_id, "status": TaskStatus.REJECTED, "error": "no balance"}

    monkeypatch.setattr(client, "_stream_updates", fake_stream_updates)

    with pytest.raises(RuntimeError, match="Task rejected: no balance"):
        await client.wait_for_completion("task_async_123")


@pytest.mark.asyncio
async def test_async_wait_for_completion_reconciles_via_get_when_stream_ends_without_terminal(
    monkeypatch, patch_aiohttp,
):
    """Async wait_for_completion GET-reconciles when the stream ends without a terminal event."""
    client = AsyncInference(api_key="test")

    async def fake_stream_updates(task_id, task):
        yield {"id": task_id, "status": 7}

    async def fake_get_task(tid):
        return Response({
            "id": tid,
            "status": TaskStatus.COMPLETED,
            "output": {"reconciled": True},
        })

    monkeypatch.setattr(client, "_stream_updates", fake_stream_updates)
    monkeypatch.setattr(client, "get_task", fake_get_task)

    result = await client.wait_for_completion("task_async_123")

    assert result["status"] == TaskStatus.COMPLETED
    assert result["output"] == {"reconciled": True}


@pytest.mark.asyncio
async def test_async_wait_for_completion_raises_timeout_when_task_stays_non_terminal(
    monkeypatch, patch_aiohttp,
):
    """Async wait_for_completion raises TimeoutError when GET still shows a non-terminal task."""
    client = AsyncInference(api_key="test")

    async def fake_stream_updates(task_id, task):
        yield {"id": task_id, "status": 7}

    async def fake_get_task(tid):
        return Response({"id": tid, "status": TaskStatus.RUNNING})

    monkeypatch.setattr(client, "_stream_updates", fake_stream_updates)
    monkeypatch.setattr(client, "get_task", fake_get_task)

    with pytest.raises(TimeoutError, match="did not complete within"):
        await client.wait_for_completion("task_async_123", timeout=0)


@pytest.mark.asyncio
async def test_async_wait_for_completion_raises_on_failed_stream_event(monkeypatch, patch_aiohttp):
    """Async wait_for_completion must surface FAILED stream events immediately."""
    client = AsyncInference(api_key="test")

    async def fake_stream_updates(task_id, task):
        yield {"id": task_id, "status": TaskStatus.FAILED, "error": "GPU OOM"}

    monkeypatch.setattr(client, "_stream_updates", fake_stream_updates)

    with pytest.raises(RuntimeError, match="GPU OOM"):
        await client.wait_for_completion("task_async_123")


@pytest.mark.asyncio
async def test_async_stream_task(patch_aiohttp):
    """Test async stream_task() returns AsyncTaskStream."""
    client = AsyncInference(api_key="test")

    async with client.stream_task("task_async_123") as stream:
        updates = []
        async for update in stream:
            updates.append(update)
            if update.get("status") == TaskStatus.COMPLETED:
                break

    assert len(updates) >= 1
    assert stream.result is not None
    assert stream.result["output"] == {"async_ok": True}


# ==================== Namespaced API Tests ====================

def test_tasks_namespace():
    """Test that client.tasks namespace exists with expected methods."""
    client = Inference(api_key="test")

    assert hasattr(client, 'tasks')
    assert hasattr(client.tasks, 'run')
    assert hasattr(client.tasks, 'get')
    assert hasattr(client.tasks, 'cancel')
    assert hasattr(client.tasks, 'stream')
    assert hasattr(client.tasks, 'wait_for_completion')


def test_files_namespace():
    """Test that client.files namespace exists with expected methods."""
    client = Inference(api_key="test")

    assert hasattr(client, 'files')
    assert hasattr(client.files, 'upload')


def test_agents_namespace():
    """Test that client.agents namespace exists with expected methods."""
    client = Inference(api_key="test")

    assert hasattr(client, 'agents')
    assert hasattr(client.agents, 'create')


def test_tasks_run_via_namespace(tmp_path):
    """Test client.tasks.run() works like client.run()."""
    client = Inference(api_key="test")

    # Both should work the same way
    task = client.tasks.run({
        "app": "some/app",
        "input": {"text": "hello"},
    }, wait=False)

    assert task["id"] == "task_123"
    assert task["status"] == 1


def test_tasks_get_via_namespace(tmp_path):
    """Test client.tasks.get() works like client.get_task()."""
    client = Inference(api_key="test")

    resp = client.tasks.get("task_123")

    assert resp.data["id"] == "task_123"
    assert resp.data["status"] == 7


def test_tasks_cancel_via_namespace(tmp_path):
    """Test client.tasks.cancel() works like client.cancel()."""
    client = Inference(api_key="test")

    # Should not raise
    client.tasks.cancel("task_123")


def test_tasks_wait_for_completion(tmp_path):
    """tasks.wait_for_completion() should return the completed task payload."""
    client = Inference(api_key="test")

    result = client.tasks.wait_for_completion("task_123")

    assert result["id"] == "task_123"
    assert result["status"] == TaskStatus.COMPLETED
    assert result["output"] == {"ok": True}


def test_tasks_stream_via_namespace(tmp_path):
    """tasks.stream() delegates to client.stream_task()."""
    client = Inference(api_key="test")

    with client.tasks.stream("task_123") as stream:
        updates = list(stream)

    assert len(updates) >= 1
    assert updates[-1]["status"] == TaskStatus.COMPLETED


def test_run_wait_false_strips_internal_fields(monkeypatch, patch_requests):
    """run(wait=False) must not leak internal task fields to callers."""
    import inferencesh.client as client_mod

    class FakeRequestsModule:
        def request(self, method, url, params=None, data=None, headers=None, stream=False, timeout=None):
            if url.endswith("/apps/run") and method.upper() == "POST":
                return DummyResponse(json_data={
                    "id": "task_123",
                    "status": 1,
                    "input": {"text": "hello"},
                    "worker_id": "internal-worker",
                    "trace_id": "trace-secret",
                })
            return DummyResponse()

        def put(self, url, data=None, headers=None):
            return DummyResponse(status_code=200)

    monkeypatch.setattr(client_mod, "_require_requests", lambda: FakeRequestsModule())

    client = Inference(api_key="test")
    task = client.run({"app": "some/app", "input": {"text": "hello"}}, wait=False)

    assert task["id"] == "task_123"
    assert "worker_id" not in task
    assert "trace_id" not in task


def test_files_upload_via_namespace(tmp_path, patch_requests):
    """Test client.files.upload() works like client.upload_file()."""
    client = Inference(api_key="test")

    file_obj = client.files.upload(b"PNGDATA")

    assert file_obj["id"] == "file_1"
    assert file_obj["uri"] == "https://cloud.inference.sh/u/user/file_1.png"


# ==================== Async Namespaced API Tests ====================

def test_async_tasks_namespace():
    """Test that async client.tasks namespace exists with expected methods."""
    client = AsyncInference(api_key="test")

    assert hasattr(client, 'tasks')
    assert hasattr(client.tasks, 'run')
    assert hasattr(client.tasks, 'get')
    assert hasattr(client.tasks, 'cancel')
    assert hasattr(client.tasks, 'stream')
    assert hasattr(client.tasks, 'wait_for_completion')


def test_async_files_namespace():
    """Test that async client.files namespace exists with expected methods."""
    client = AsyncInference(api_key="test")

    assert hasattr(client, 'files')
    assert hasattr(client.files, 'upload')


def test_async_agents_namespace():
    """Test that async client.agents namespace exists with expected methods."""
    client = AsyncInference(api_key="test")

    assert hasattr(client, 'agents')
    assert hasattr(client.agents, 'create')


@pytest.mark.asyncio
async def test_async_tasks_run_via_namespace(patch_aiohttp):
    """Test async client.tasks.run() works like client.run()."""
    client = AsyncInference(api_key="test")

    task = await client.tasks.run({
        "app": "some/app",
        "input": {"text": "hello"},
    }, wait=False)

    assert task["id"] == "task_async_123"
    assert task["status"] == 1


@pytest.mark.asyncio
async def test_async_tasks_get_via_namespace(patch_aiohttp):
    """Test async client.tasks.get() works like client.get_task()."""
    client = AsyncInference(api_key="test")

    resp = await client.tasks.get("task_async_123")

    assert resp.data["id"] == "task_async_123"
    assert resp.data["status"] == 7


@pytest.mark.asyncio
async def test_async_tasks_cancel_via_namespace(patch_aiohttp):
    """Test async client.tasks.cancel() works like client.cancel()."""
    client = AsyncInference(api_key="test")

    # Should not raise
    await client.tasks.cancel("task_async_123")


@pytest.mark.asyncio
async def test_async_tasks_wait_for_completion(patch_aiohttp):
    """Async tasks.wait_for_completion() should return the completed task payload."""
    client = AsyncInference(api_key="test")

    result = await client.tasks.wait_for_completion("task_async_123")

    assert result["id"] == "task_async_123"
    assert result["status"] == TaskStatus.COMPLETED
    assert result["output"] == {"async_ok": True}


@pytest.mark.asyncio
async def test_async_tasks_stream_via_namespace(patch_aiohttp):
    """Async tasks.stream() delegates to client.stream_task()."""
    client = AsyncInference(api_key="test")

    async with client.tasks.stream("task_async_123") as stream:
        updates = []
        async for update in stream:
            updates.append(update)

    assert len(updates) >= 1
    assert updates[-1]["status"] == TaskStatus.COMPLETED


@pytest.mark.asyncio
async def test_async_files_upload_via_namespace(patch_aiohttp):
    """Async client.files.upload() works like client.upload_file()."""
    client = AsyncInference(api_key="test")

    file_obj = await client.files.upload(b"PNGDATA")

    assert file_obj["id"] == "file_async_1"
    assert file_obj["uri"] == "https://cloud.inference.sh/u/user/file_async_1.png"


@pytest.mark.asyncio
async def test_async_upload_file_from_path(tmp_path, patch_aiohttp):
    """Async upload_file() reads bytes from an existing filesystem path."""
    pytest.importorskip("aiofiles")
    file_path = tmp_path / "test.txt"
    file_path.write_bytes(b"hello world")

    client = AsyncInference(api_key="test")
    file_obj = await client.upload_file(str(file_path))

    assert file_obj["id"] == "file_async_1"
    assert file_obj["uri"] == "https://cloud.inference.sh/u/user/file_async_1.png"


@pytest.mark.asyncio
async def test_async_upload_file_deletes_record_when_storage_put_fails(monkeypatch):
    """Async client drops the file record when the storage PUT fails."""
    import inferencesh.client as client_mod

    api_calls = []

    class FailingPutResponse:
        status = 403
        reason = "Forbidden"

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

    class MockSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        def request(self, method, url, **kwargs):
            api_calls.append((method.upper(), url))
            if url.endswith("/files") and method.upper() == "POST":
                return MockAsyncResponse(json_data=[
                    {"id": "file_async_1", "upload_url": "https://upload.example.com/async_file"},
                ])
            if url.endswith("/files/file_async_1") and method.upper() == "DELETE":
                return MockAsyncResponse(status=204, json_data=None)
            return MockAsyncResponse()

        def put(self, url, **kwargs):
            return FailingPutResponse()

    class MockAiohttp:
        ClientTimeout = MagicMock(return_value=MagicMock())

        def ClientSession(self, timeout=None):
            return MockSession()

    async def require_aiohttp():
        return MockAiohttp()

    monkeypatch.setattr(client_mod, "_require_aiohttp", require_aiohttp)

    client = AsyncInference(api_key="test")
    with pytest.raises(RuntimeError, match="Failed to upload file content"):
        await client.upload_file(b"PNGDATA")

    assert ("DELETE", "https://api.inference.sh/files/file_async_1") in api_calls


@pytest.mark.asyncio
async def test_async_files_delete_via_namespace(monkeypatch):
    """Async files.delete issues DELETE /files/{id}."""
    import inferencesh.client as client_mod

    deleted = []

    class MockSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        def request(self, method, url, **kwargs):
            if method.upper() == "DELETE" and url.endswith("/files/my-file"):
                deleted.append(url)
                return MockAsyncResponse(status=204, json_data=None)
            return MockAsyncResponse()

    class MockAiohttp:
        ClientTimeout = MagicMock(return_value=MagicMock())

        def ClientSession(self, timeout=None):
            return MockSession()

    async def require_aiohttp():
        return MockAiohttp()

    monkeypatch.setattr(client_mod, "_require_aiohttp", require_aiohttp)

    client = AsyncInference(api_key="test")
    resp = await client.files.delete("my-file")

    assert deleted == ["https://api.inference.sh/files/my-file"]
    assert resp.data is None


@pytest.mark.asyncio
async def test_async_held_request_problem_body_raises_api_error(monkeypatch):
    """Async _request treats a problem body under HTTP 200 like a refused response."""
    import inferencesh.client as client_mod

    class MockSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        def request(self, method, url, **kwargs):
            return MockAsyncResponse(json_data={
                "type": "https://inference.sh/problems/internal",
                "title": "Internal",
                "status": 500,
                "detail": "held request failed",
            })

    class MockAiohttp:
        ClientTimeout = MagicMock(return_value=MagicMock())

        def ClientSession(self, timeout=None):
            return MockSession()

    async def require_aiohttp():
        return MockAiohttp()

    monkeypatch.setattr(client_mod, "_require_aiohttp", require_aiohttp)

    client = AsyncInference(api_key="test")
    with pytest.raises(APIError, match="HTTP 500: held request failed") as info:
        await client._request("get", "/held")

    assert info.value.status_code == 500
