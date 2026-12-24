"""Sandboxes API (client.sandboxes) and the Sandbox handle, sync and async.

Mirrors js/sdk-js src/api/sandboxes.test.ts: every request goes through the
real client._request, over a fake requests / aiohttp that answers from a queue.
"""

import base64
import inspect
import json
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from urllib.parse import quote, urlencode

import pytest

import inferencesh.client as client_mod
from inferencesh import (
    APIError,
    AsyncInference,
    AsyncSandbox,
    CommandError,
    Inference,
    Result,
    Sandbox,
    SandboxError,
)
import inferencesh.api.sandboxes as sandboxes_mod
import inferencesh.sandbox as sandbox_mod
from inferencesh.api.sandboxes import AsyncSandboxesAPI, SandboxesAPI
from inferencesh.computer_use import AnthropicComputer, AsyncAnthropicComputer, action_for
from inferencesh.sandbox import image_bytes

BASE = "https://api.test"


# --------------- a fake wire for requests and aiohttp ---------------

class Reply:
    def __init__(self, status: int = 200, body: Any = None, *, raw: Optional[bytes] = None,
                 reason: str = "OK") -> None:
        self.status = status
        self.reason = reason
        self.raw = raw if raw is not None else (b"" if body is None else json.dumps(body).encode())


class Wire:
    """Answers each request with the next queued Reply and records it."""

    def __init__(self) -> None:
        self.replies: List[Reply] = []
        self.calls: List[Dict[str, Any]] = []

    def json(self, body: Any, status: int = 200) -> None:
        self.replies.append(Reply(status, body))

    def ok(self, data: Any) -> None:
        self.json({"success": True, "data": data})

    def bytes(self, raw: bytes) -> None:
        self.replies.append(Reply(200, raw=raw))

    def status(self, status: int, reason: str = "") -> None:
        self.replies.append(Reply(status, raw=b"", reason=reason))

    def take(self, method: str, url: str, params: Any, body: Any) -> Reply:
        if params:
            url = f"{url}?{urlencode(params, quote_via=quote)}"
        self.calls.append({"method": method.upper(), "url": url, "body": body})
        assert self.replies, f"unexpected request {method} {url}"
        return self.replies.pop(0)

    def urls(self) -> List[str]:
        return [c["url"] for c in self.calls]


class SyncResp:
    def __init__(self, r: Reply) -> None:
        self.status_code = r.status
        self.ok = 200 <= r.status < 300
        self.reason = r.reason
        self.content = r.raw
        self.text = r.raw.decode("utf-8", errors="replace")


class FakeRequests:
    def __init__(self, wire: Wire) -> None:
        self.wire = wire

    def request(self, method, url, params=None, data=None, headers=None, stream=False,
                timeout=None):
        return SyncResp(self.wire.take(method, url, params, json.loads(data) if data else None))

    def put(self, url, data=None, headers=None):
        return SyncResp(self.wire.take("PUT", url, None, data))

    def get(self, url, timeout=None):
        return SyncResp(self.wire.take("GET", url, None, None))


class AsyncResp:
    def __init__(self, r: Reply) -> None:
        self.status = r.status
        self.ok = 200 <= r.status < 300
        self.reason = r.reason
        self._raw = r.raw

    async def text(self):
        return self._raw.decode("utf-8", errors="replace")

    async def read(self):
        return self._raw

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None


class FakeSession:
    def __init__(self, wire: Wire) -> None:
        self.wire = wire

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    def request(self, method, url, params=None, json=None, headers=None):
        return AsyncResp(self.wire.take(method, url, params, json))

    def put(self, url, data=None, headers=None):
        return AsyncResp(self.wire.take("PUT", url, None, data))

    def get(self, url):
        return AsyncResp(self.wire.take("GET", url, None, None))


class FakeAiohttp:
    def __init__(self, wire: Wire) -> None:
        self.wire = wire

    def ClientTimeout(self, total=None):  # noqa: N802 - aiohttp's name
        return total

    def ClientSession(self, timeout=None):  # noqa: N802 - aiohttp's name
        return FakeSession(self.wire)


@pytest.fixture
def wire(monkeypatch) -> Wire:
    w = Wire()
    monkeypatch.setattr(client_mod, "_require_requests", lambda: FakeRequests(w))

    async def require_aiohttp():
        return FakeAiohttp(w)

    monkeypatch.setattr(client_mod, "_require_aiohttp", require_aiohttp)
    monkeypatch.setattr(Sandbox, "poll_interval", 0)
    monkeypatch.setattr(AsyncSandbox, "poll_interval", 0)
    monkeypatch.setattr(sandboxes_mod, "_POLL_FIRST", 0)
    monkeypatch.setattr(sandboxes_mod, "_POLL_MAX", 0)
    return w


class Clock:
    """A fake monotonic clock that the API's sleeps advance."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: List[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds

    async def asleep(self, seconds: float) -> None:
        self.sleep(seconds)


@pytest.fixture
def clock(wire, monkeypatch) -> Clock:
    """The real backoff (0.25 s doubling to 2 s), on a fake clock."""
    c = Clock()
    monkeypatch.setattr(sandboxes_mod, "_POLL_FIRST", 0.25)
    monkeypatch.setattr(sandboxes_mod, "_POLL_MAX", 2.0)
    fake_time = SimpleNamespace(monotonic=c.monotonic, sleep=c.sleep)
    monkeypatch.setattr(sandboxes_mod, "time", fake_time)
    monkeypatch.setattr(sandboxes_mod, "asyncio", SimpleNamespace(sleep=c.asleep))
    return c


@pytest.fixture(params=["sync", "async"])
def mode(request) -> str:
    return request.param


def make_client(mode: str):
    cls = Inference if mode == "sync" else AsyncInference
    return cls(api_key="k", base_url=BASE)


async def call(value: Any) -> Any:
    """The value, awaited when the async client returned a coroutine."""
    return await value if inspect.isawaitable(value) else value


async def collect(it: Any) -> List[Any]:
    if hasattr(it, "__aiter__"):
        return [x async for x in it]
    return list(it)


def api(mode: str):
    return make_client(mode).sandboxes


def bare(mode: str):
    c = make_client(mode)
    return SandboxesAPI(c) if mode == "sync" else AsyncSandboxesAPI(c)


RUNNING = {"id": "sb1", "remote_id": "rm1", "status": "running"}


# --------------- SandboxesAPI: records ---------------

async def test_list_posts_sandboxes_list(wire, mode):
    page = {"items": [{"id": "sb-1", "name": "dev"}], "next_cursor": "c2", "has_next": True}
    wire.json(page)
    res = await call(api(mode).list({"limit": 1}))
    assert res.data == page
    assert wire.calls == [{"method": "POST", "url": f"{BASE}/sandboxes/list", "body": {"limit": 1}}]


async def test_get(wire, mode):
    wire.json({"id": "sb-1", "name": "dev"})
    res = await call(api(mode).get("sb-1"))
    assert res.data == {"id": "sb-1", "name": "dev"}
    assert wire.calls[0]["method"] == "GET"
    assert wire.calls[0]["url"] == f"{BASE}/sandboxes/sb-1"


async def test_create(wire, mode):
    wire.json({"id": "sb-new", "name": "dev"})
    req = {"name": "dev", "vcpus": 4, "credentials": [{"slug": "github-app", "mode": "ask"}]}
    await call(api(mode).create(req))  # type: ignore[arg-type]
    assert wire.calls == [{"method": "POST", "url": f"{BASE}/sandboxes", "body": req}]


@pytest.mark.parametrize("method", ["start", "stop"])
async def test_start_stop(wire, mode, method):
    wire.json({"id": "sb-1", "desired_state": "running" if method == "start" else "stopped"})
    await call(getattr(api(mode), method)("sb-1"))
    assert wire.calls[0]["method"] == "POST"
    assert wire.calls[0]["url"] == f"{BASE}/sandboxes/sb-1/{method}"


async def test_stop_sends_force_only_when_asked(wire, mode):
    wire.json({"id": "sb-1", "desired_state": "stopped"})
    await call(api(mode).stop("sb-1"))
    wire.json({"id": "sb-1", "desired_state": "stopped"})
    await call(api(mode).stop("sb-1", force=True))
    assert wire.calls == [
        {"method": "POST", "url": f"{BASE}/sandboxes/sb-1/stop", "body": None},
        {"method": "POST", "url": f"{BASE}/sandboxes/sb-1/stop", "body": {"force": True}},
    ]


async def test_stop_sends_keep_disk_when_given(wire, mode):
    wire.json({"id": "sb-1", "desired_state": "stopped"})
    await call(api(mode).stop("sb-1", keep_disk=False))
    wire.json({"id": "sb-1", "desired_state": "stopped"})
    await call(api(mode).stop("sb-1", force=True, keep_disk=True))
    assert wire.calls == [
        {"method": "POST", "url": f"{BASE}/sandboxes/sb-1/stop", "body": {"keep_disk": False}},
        {"method": "POST", "url": f"{BASE}/sandboxes/sb-1/stop", "body": {"force": True, "keep_disk": True}},
    ]


async def test_update_patches(wire, mode):
    wire.json({"id": "sb-1", "keep_disk": True})
    await call(api(mode).update("sb-1", {"keep_disk": True}))
    assert wire.calls == [{"method": "PATCH", "url": f"{BASE}/sandboxes/sb-1", "body": {"keep_disk": True}}]


async def test_delete(wire, mode):
    wire.status(204)
    await call(api(mode).delete("sb-1"))
    assert wire.calls[0]["method"] == "DELETE"
    assert wire.calls[0]["url"] == f"{BASE}/sandboxes/sb-1"


# --------------- exec ---------------

def b64(text: str) -> str:
    return base64.b64encode(text.encode()).decode()


def out(seq: int, text: str, stream: str = "stdout") -> Dict[str, Any]:
    return {"seq": seq, "stream": stream, "data": b64(text)}


def ran(wire: Wire, run: Optional[Dict[str, Any]] = None, chunks: Optional[List[Any]] = None):
    """A dispatch that answers a run already ended, then its output."""
    wire.ok(run or {"id": "ex1", "status": "exited", "exit_code": 0})
    wire.ok(chunks or [])


# The dispatch answers the run at once (no wait is sent); exec follows it.
async def test_exec_starts_the_run_then_follows_it(wire, mode):
    wire.ok(RUNNING)
    wire.ok({"id": "ex1", "status": "pending"})
    wire.ok({"id": "ex1", "status": "running"})
    wire.ok({"id": "ex1", "status": "exited", "exit_code": 0})
    wire.ok([out(1, "hi\n"), out(2, "warn", "stderr")])
    res = await call(api(mode).exec("sb1", "echo", args=["hi"], wait_seconds=30, timeout_ms=5000))
    assert res == {"run": {"id": "ex1", "status": "exited", "exit_code": 0}, "done": True,
                   "stdout": "hi\n", "stderr": "warn"}
    assert wire.calls[1] == {
        "method": "POST",
        "url": f"{BASE}/remotes/rm1/execs",
        "body": {"command": "echo", "args": ["hi"], "timeout_ms": 5000},
    }
    assert wire.urls()[2:] == [f"{BASE}/execs/ex1", f"{BASE}/execs/ex1",
                               f"{BASE}/execs/ex1/output?after_seq=0"]


async def test_start_exec_dispatches_without_a_wait_and_sends_stdin(wire, mode):
    wire.ok(RUNNING)
    wire.ok({"id": "ex1", "status": "pending"})
    run = await call(api(mode).start_exec("sb1", "cat", stdin="hello"))
    assert run["id"] == "ex1"
    assert wire.calls[1] == {"method": "POST", "url": f"{BASE}/remotes/rm1/execs",
                             "body": {"command": "cat", "stdin": "hello"}}


async def test_get_exec_exec_output_and_kill_exec(wire, mode):
    sandboxes = api(mode)
    wire.ok({"id": "ex1", "status": "exited", "exit_code": 0})
    wire.ok([{"id": "o3", "exec_run_id": "ex1", "seq": 3, "stream": "stdout", "data": "aGk="}])
    wire.ok(None)
    wire.json({"ok": True})
    assert (await call(sandboxes.get_exec("ex1")))["exit_code"] == 0
    assert (await call(sandboxes.exec_output("ex1", 2)))[0]["seq"] == 3
    assert await call(sandboxes.exec_output("ex1")) == []
    await call(sandboxes.kill_exec("ex1"))
    assert wire.urls() == [f"{BASE}/execs/ex1", f"{BASE}/execs/ex1/output?after_seq=2",
                           f"{BASE}/execs/ex1/output?after_seq=0", f"{BASE}/execs/ex1/signal"]
    assert wire.calls[3]["method"] == "POST"


async def test_exec_polls_backing_off_to_2_seconds(wire, clock, mode):
    wire.ok(RUNNING)
    wire.ok({"id": "ex1", "status": "queued"})
    for _ in range(5):
        wire.ok({"id": "ex1", "status": "running"})
    wire.ok({"id": "ex1", "status": "killed"})
    wire.ok([])
    res = await call(api(mode).exec("sb1", "make"))
    assert res["done"] is True
    assert clock.sleeps == [0.25, 0.5, 1.0, 2.0, 2.0, 2.0]


# Past wait_seconds the run keeps going: exec answers it unfinished, with its output so far.
async def test_exec_returns_an_unfinished_run_at_the_deadline(wire, clock, mode):
    wire.ok(RUNNING)
    wire.ok({"id": "ex1", "status": "pending"})
    for _ in range(3):
        wire.ok({"id": "ex1", "status": "running"})
    wire.ok([out(1, "so far")])
    res = await call(api(mode).exec("sb1", "sleep", args=["999"], wait_seconds=1))
    assert (res["done"], res["stdout"]) == (False, "so far")
    assert clock.sleeps == [0.25, 0.5, 0.25]


async def test_exec_does_not_poll_a_run_that_already_ended(wire, mode):
    wire.ok(RUNNING)
    ran(wire, {"id": "ex1", "status": "denied"})
    res = await call(api(mode).exec("sb1", "rm", args=["-rf", "/"]))
    assert res["done"] is True
    assert wire.urls()[2:] == [f"{BASE}/execs/ex1/output?after_seq=0"]


async def test_exec_reads_output_until_a_short_page(wire, mode, monkeypatch):
    monkeypatch.setattr(sandboxes_mod, "EXEC_OUTPUT_PAGE", 2)
    wire.ok(RUNNING)
    wire.ok({"id": "ex1", "status": "exited", "exit_code": 0})
    wire.ok([out(1, "a"), out(2, "b")])
    wire.ok([out(3, "c"), out(4, "d")])
    wire.ok([out(5, "e")])
    res = await call(api(mode).exec("sb1", "ls"))
    assert res["stdout"] == "abcde"
    assert wire.urls()[2:] == [f"{BASE}/execs/ex1/output?after_seq={n}" for n in (0, 2, 4)]


# The last EXEC_OUTPUT_MAX bytes, cut on a character boundary.
async def test_exec_keeps_the_last_mib_of_each_stream(wire, mode, monkeypatch):
    monkeypatch.setattr(sandboxes_mod, "EXEC_OUTPUT_MAX", 4)
    wire.ok(RUNNING)
    ran(wire, chunks=[out(1, "€"), out(2, "€"), out(3, "abcdefgh", "stderr")])
    res = await call(api(mode).exec("sb1", "ls"))
    assert (res["stdout"], res["stderr"]) == ("€", "efgh")


@pytest.mark.parametrize("wait_seconds", [0, -1, True, "5", None])
async def test_exec_refuses_wait_seconds_before_any_request(wire, mode, wait_seconds):
    with pytest.raises(ValueError):
        await call(api(mode).exec("sb1", "ls", wait_seconds=wait_seconds))
    assert wire.calls == []


# A 200 is the answer, whatever its body: no request is held to answer 200 early.
@pytest.mark.parametrize("body", [
    {"status": "running", "title": "x"},
    {"status": 500},
    {"type": "about:blank", "title": "Internal", "status": 500, "detail": "x"},
])
async def test_a_200_body_is_returned_as_it_is(wire, mode, body):
    wire.json(body)
    assert (await call(make_client(mode)._request("get", "/x"))).data == body


async def test_exec_keeps_the_remote_id(wire, mode):
    sandboxes = api(mode)
    wire.ok(RUNNING)
    ran(wire, {"id": "ex1", "status": "exited"})
    ran(wire, {"id": "ex2", "status": "killed"})
    await call(sandboxes.exec("sb1", "true"))
    assert (await call(sandboxes.exec("sb1", "true")))["done"] is True
    assert len(wire.calls) == 5
    assert wire.calls[3]["url"] == f"{BASE}/remotes/rm1/execs"


@pytest.mark.parametrize("status", [404, 409])
async def test_exec_looks_the_remote_up_again_once(wire, mode, status):
    sandboxes = api(mode)
    wire.ok(RUNNING)
    ran(wire, {"id": "ex1", "status": "exited"})
    await call(sandboxes.exec("sb1", "true"))
    wire.json({"title": "gone", "status": status, "detail": "remote gone"}, status=status)
    wire.ok({"id": "sb1", "remote_id": "rm2", "status": "running"})
    ran(wire, {"id": "ex2", "status": "exited"}, [out(1, "ok")])
    assert (await call(sandboxes.exec("sb1", "true")))["stdout"] == "ok"
    assert wire.calls[4]["url"] == f"{BASE}/sandboxes/sb1"
    assert wire.calls[5]["url"] == f"{BASE}/remotes/rm2/execs"


async def test_stop_forgets_the_remote_id(wire, mode):
    sandboxes = api(mode)
    wire.ok(RUNNING)
    ran(wire, {"id": "ex1", "status": "exited"})
    await call(sandboxes.exec("sb1", "true"))
    wire.ok({"id": "sb1"})
    await call(sandboxes.stop("sb1"))
    wire.ok({"id": "sb1", "status": "stopped", "remote_id": "rm1"})
    with pytest.raises(SandboxError, match="stopped, not running"):
        await call(sandboxes.exec("sb1", "true"))


async def test_exec_refuses_a_sandbox_that_is_not_running(wire, mode):
    wire.ok({"id": "sb1", "status": "stopped", "remote_id": "rm1"})
    with pytest.raises(SandboxError, match="stopped, not running"):
        await call(api(mode).exec("sb1", "ls"))
    assert len(wire.calls) == 1


async def test_exec_refuses_a_sandbox_with_no_remote(wire, mode):
    wire.ok({"id": "sb1", "status": "running"})
    with pytest.raises(SandboxError, match="no remote yet"):
        await call(api(mode).exec("sb1", "ls"))


# --------------- files ---------------

async def test_list_files_escapes_the_path(wire, mode):
    wire.ok([{"name": "a b", "kind": "file", "size": 1, "mode": "644"}])
    res = await call(api(mode).list_files("sb1", "/home/user/a b"))
    assert res.data[0]["name"] == "a b"
    assert wire.calls[0]["url"] == f"{BASE}/sandboxes/sb1/files?path=%2Fhome%2Fuser%2Fa%20b"


EXPORTED = {"path": "/bin/x", "file": {"id": "f1", "size": 4},
            "download_url": "https://store.test/f1?sig=1"}


# The API answers the export with its run; the download waits until it exited 0.
async def test_read_file_follows_the_export_run_downloads_then_deletes_the_copy(wire, mode):
    wire.ok({**EXPORTED, "run": {"id": "ex9", "status": "pending"}})
    wire.ok({"id": "ex9", "status": "running"})
    wire.ok({"id": "ex9", "status": "exited", "exit_code": 0})
    wire.bytes(bytes([0, 255, 10, 128]))
    wire.ok(None)
    got = await call(api(mode).read_file("sb1", "/bin/x"))
    assert got == bytes([0, 255, 10, 128])
    assert wire.calls[0] == {"method": "POST", "url": f"{BASE}/sandboxes/sb1/files/export",
                             "body": {"path": "/bin/x"}}
    assert [(c["method"], c["url"]) for c in wire.calls[1:]] == [
        ("GET", f"{BASE}/execs/ex9"), ("GET", f"{BASE}/execs/ex9"),
        ("GET", "https://store.test/f1?sig=1"), ("DELETE", f"{BASE}/files/f1"),
    ]


# An API that holds the request answers the finished transfer, with no run.
async def test_read_file_takes_a_finished_export_as_it_is(wire, mode):
    wire.ok(EXPORTED)
    wire.bytes(b"done")
    wire.ok(None)
    assert await call(api(mode).read_file("sb1", "/bin/x")) == b"done"
    assert [c["method"] for c in wire.calls] == ["POST", "GET", "DELETE"]


async def test_export_file_returns_the_transfer_with_its_ended_run(wire, mode):
    wire.ok({**EXPORTED, "run": {"id": "ex9", "status": "queued"}})
    wire.ok({"id": "ex9", "status": "exited", "exit_code": 0})
    t = await call(api(mode).export_file("sb1", "/bin/x"))
    assert t == {**EXPORTED, "run": {"id": "ex9", "status": "exited", "exit_code": 0}}


# An empty file has nothing to upload: the export answers it stored, with no run.
async def test_an_empty_export_has_no_run_and_is_done(wire, mode):
    empty = {"path": "/e", "file": {"id": "f2", "size": 0}, "download_url": "https://store.test/f2"}
    wire.ok(empty)
    assert await call(api(mode).export_file("sb1", "/e")) == empty
    assert len(wire.calls) == 1


async def test_read_text_file_keeps_a_bom(wire, mode):
    wire.ok({"path": "/a.txt", "file": {"id": "f1", "size": 8},
             "download_url": "https://store.test/f1"})
    wire.bytes("\ufeffhéllo".encode("utf-8"))
    wire.ok(None)
    assert await call(api(mode).read_text_file("sb1", "/a.txt")) == "\ufeffhéllo"


async def test_a_refused_read_raises_the_api_message(wire, mode):
    wire.json({"error": {"code": "not_found", "message": "no such path: /nope"}}, status=404)
    with pytest.raises(APIError, match="no such path"):
        await call(api(mode).read_file("sb1", "/nope"))


# The run's stderr says why; nothing is downloaded, and the copy is deleted.
async def test_a_failed_export_run_raises_its_stderr_and_downloads_nothing(wire, mode):
    wire.ok({**EXPORTED, "path": "/a", "run": {"id": "ex9", "status": "pending"}})
    wire.ok({"id": "ex9", "status": "exited", "exit_code": 25})
    wire.ok([out(1, "/a changed size during the transfer; try again\n", "stderr")])
    wire.ok(None)
    with pytest.raises(SandboxError, match="the export of /a failed: its run exited with code 25: "
                                           "/a changed size during the transfer"):
        await call(api(mode).read_file("sb1", "/a"))
    assert [(c["method"], c["url"]) for c in wire.calls[1:]] == [
        ("GET", f"{BASE}/execs/ex9"), ("GET", f"{BASE}/execs/ex9/output?after_seq=0"),
        ("DELETE", f"{BASE}/files/f1"),
    ]


async def test_a_killed_transfer_run_says_so(wire, mode):
    wire.ok({**EXPORTED, "run": {"id": "ex9", "status": "killed"}})
    wire.ok([])
    with pytest.raises(SandboxError, match="the export of /bin/x failed: its run was killed$"):
        await call(api(mode).export_file("sb1", "/bin/x"))


# An older API failed a held transfer past its 200: a body with no run and no file.
async def test_a_transfer_answer_with_no_run_and_no_file_raises(wire, mode):
    wire.json({"type": "about:blank", "title": "Conflict", "status": 409,
               "detail": "/a changed size during the transfer; try again"})
    with pytest.raises(SandboxError, match="the export of /a answered no file: /a changed size"):
        await call(api(mode).export_file("sb1", "/a"))


async def test_a_transfer_still_running_after_15_minutes_raises(wire, clock, mode):
    wire.ok({**EXPORTED, "run": {"id": "ex9", "status": "running"}})
    for _ in range(460):
        wire.ok({"id": "ex9", "status": "running"})
    with pytest.raises(SandboxError, match="the export of /bin/x is still running after 900s"):
        await call(api(mode).export_file("sb1", "/bin/x"))
    assert sum(clock.sleeps) == 900


UPLOADED = [{"id": "f9", "upload_url": "https://store.test/put/f9"}]


async def test_write_file_uploads_imports_then_deletes_the_storage_copy(wire, mode):
    wire.ok(UPLOADED)
    wire.status(200, "OK")
    wire.ok({"path": "/tmp/a", "file": {"id": "f9", "size": 3}})
    wire.ok(None)
    got = await call(api(mode).write_file("sb1", "/tmp/a", bytes([1, 2, 3])))
    assert got == {"path": "/tmp/a", "file": {"id": "f9", "size": 3}}
    created = wire.calls[0]["body"]["files"][0]
    assert created["filename"] == "a"
    assert created["size"] == 3
    assert wire.calls[1]["method"] == "PUT"
    assert wire.calls[1]["url"] == "https://store.test/put/f9"
    assert wire.calls[1]["body"] == bytes([1, 2, 3])
    assert wire.calls[2] == {"method": "POST", "url": f"{BASE}/sandboxes/sb1/files/import",
                             "body": {"path": "/tmp/a", "file_id": "f9"}}
    assert wire.calls[3]["method"] == "DELETE"
    assert wire.calls[3]["url"] == f"{BASE}/files/f9"


# The box downloads the copy while the import run goes: it is deleted once the run ended.
async def test_write_file_deletes_the_copy_only_after_the_import_run_ended(wire, mode):
    wire.ok(UPLOADED)
    wire.status(200, "OK")
    wire.ok({"path": "/tmp/a", "file": {"id": "f9", "size": 3},
             "run": {"id": "ex7", "status": "pending"}})
    wire.ok({"id": "ex7", "status": "running"})
    wire.ok({"id": "ex7", "status": "exited", "exit_code": 0})
    wire.ok(None)
    got = await call(api(mode).write_file("sb1", "/tmp/a", "abc"))
    assert got["run"] == {"id": "ex7", "status": "exited", "exit_code": 0}
    assert [(c["method"], c["url"]) for c in wire.calls[3:]] == [
        ("GET", f"{BASE}/execs/ex7"), ("GET", f"{BASE}/execs/ex7"),
        ("DELETE", f"{BASE}/files/f9"),
    ]


async def test_write_file_raises_a_failed_import_run_and_deletes_the_copy(wire, mode):
    wire.ok(UPLOADED)
    wire.status(200, "OK")
    wire.ok({"path": "/tmp/a", "file": {"id": "f9"}, "run": {"id": "ex7", "status": "pending"}})
    wire.ok({"id": "ex7", "status": "exited", "exit_code": 22})
    wire.ok([out(1, "/tmp/a is a directory\n", "stderr")])
    wire.ok(None)
    with pytest.raises(SandboxError, match="the import of /tmp/a failed: its run exited with code "
                                           "22: /tmp/a is a directory"):
        await call(api(mode).write_file("sb1", "/tmp/a", "hi"))
    assert wire.calls[-1]["url"] == f"{BASE}/files/f9"


# Not knowing whether the run ended, the copy stays: the box may still be reading it.
async def test_write_file_keeps_the_copy_when_following_the_run_fails(wire, mode):
    wire.ok(UPLOADED)
    wire.status(200, "OK")
    wire.ok({"path": "/tmp/a", "file": {"id": "f9"}, "run": {"id": "ex7", "status": "pending"}})
    wire.json({"title": "Bad Gateway", "status": 502, "detail": "upstream"}, status=502)
    with pytest.raises(APIError, match="upstream"):
        await call(api(mode).write_file("sb1", "/tmp/a", "hi"))
    assert "DELETE" not in [c["method"] for c in wire.calls]


async def test_write_file_deletes_the_storage_copy_when_the_import_fails(wire, mode):
    wire.ok(UPLOADED)
    wire.status(200, "OK")
    message = "the sandbox is not running; start it first"
    wire.json({"error": {"code": "conflict", "message": message}}, status=409)
    wire.ok(None)
    with pytest.raises(APIError, match="not running"):
        await call(api(mode).write_file("sb1", "/tmp/a", "hi"))
    assert wire.calls[1]["body"] == b"hi"
    assert wire.calls[3]["url"] == f"{BASE}/files/f9"


async def test_write_file_deletes_the_copy_when_the_import_answers_no_file(wire, mode):
    wire.ok(UPLOADED)
    wire.status(200, "OK")
    wire.json({"title": "Bad Gateway", "status": 502, "detail": "could not download"})
    wire.ok(None)
    with pytest.raises(SandboxError, match="the import of /tmp/a answered no file"):
        await call(api(mode).write_file("sb1", "/tmp/a", "hi"))
    assert wire.calls[3]["url"] == f"{BASE}/files/f9"


async def test_upload_deletes_the_file_record_when_the_put_fails(wire, mode):
    wire.ok([{"id": "f9", "upload_url": "https://store.test/put/f9"}])
    wire.status(403, "Forbidden")
    wire.ok(None)
    with pytest.raises(RuntimeError, match="Forbidden"):
        await call(api(mode).write_file("sb1", "/tmp/a", "hi"))
    assert len(wire.calls) == 3
    assert wire.calls[2]["method"] == "DELETE"
    assert wire.calls[2]["url"] == f"{BASE}/files/f9"


# The export's storage copy could not be deleted after: nothing is sent.
async def test_read_file_on_a_bare_api_refuses_before_exporting(wire, mode):
    with pytest.raises(SandboxError, match="needs the files API"):
        await call(bare(mode).read_file("sb1", "/etc/hosts"))
    assert wire.calls == []


async def test_write_file_refuses_an_empty_file_before_sending(wire, mode):
    with pytest.raises(ValueError):
        await call(api(mode).write_file("sb1", "/tmp/empty", ""))
    assert wire.calls == []


async def test_delete_file(wire, mode):
    wire.ok(None)
    await call(api(mode).delete_file("sb1", "/tmp/a"))
    assert wire.calls[0]["method"] == "DELETE"
    assert wire.calls[0]["url"] == f"{BASE}/sandboxes/sb1/files?path=%2Ftmp%2Fa"


async def test_limits(wire, mode):
    wire.ok({
        "limits": [
            {"resource": "sandbox_vcpus", "label": "vCPUs", "type": "limit", "usage": 2, "limit": 0,
             "unlimited": True, "enabled": True, "mode": "block"},
            {"resource": "sandboxes", "label": "Sandboxes", "type": "limit", "usage": 1, "limit": 5,
             "unlimited": False, "enabled": True, "mode": "block"},
        ],
        "vcpus_per_sandbox": {"default": 2, "max": 8},
    })
    res = await call(api(mode).limits())
    by = {lim["resource"]: lim for lim in res.data["limits"]}
    assert by["sandboxes"]["limit"] == 5
    assert by["sandbox_vcpus"]["unlimited"] is True
    assert wire.calls[0]["url"] == f"{BASE}/sandboxes/limits"


GRANT = {"id": "g1", "provider": "github-app", "mode": "ask", "state": "asked", "interrupt_id": "int1"}


async def test_list_grants(wire, mode):
    wire.ok([GRANT])
    res = await call(api(mode).list_grants("sb1"))
    assert res.data == [GRANT]
    assert wire.calls == [{"method": "GET", "url": f"{BASE}/sandboxes/sb1/grants", "body": None}]


async def test_add_grants_sends_the_credentials_create_takes(wire, mode):
    wire.ok([GRANT])
    await call(api(mode).add_grants("sb1", [{"slug": "github-app", "mode": "ask"}]))  # type: ignore[list-item]
    assert wire.calls == [{
        "method": "POST",
        "url": f"{BASE}/sandboxes/sb1/grants",
        "body": {"credentials": [{"slug": "github-app", "mode": "ask"}]},
    }]


async def test_revoke_grant(wire, mode):
    wire.ok({**GRANT, "state": "revoked"})
    res = await call(api(mode).revoke_grant("sb1", "github-app"))
    assert res.data["state"] == "revoked"
    assert wire.calls[0]["method"] == "DELETE"
    assert wire.calls[0]["url"] == f"{BASE}/sandboxes/sb1/grants/github-app"


async def test_request_grant(wire, mode):
    wire.ok(GRANT)
    res = await call(api(mode).request_grant("sb1", "gcp"))
    assert res.data["interrupt_id"] == "int1"
    assert wire.calls == [{"method": "POST", "url": f"{BASE}/sandboxes/sb1/grants/requests",
                           "body": {"provider": "gcp"}}]


# --------------- the Sandbox handle ---------------
# Mirrors js/sdk-js src/api/sandbox.test.ts.

def handle_cls(mode: str):
    return Sandbox if mode == "sync" else AsyncSandbox


async def created(wire: Wire, mode: str, **kw: Any):
    wire.ok({**RUNNING, "name": "build"})
    sb = await call(handle_cls(mode).create(name="build", client=make_client(mode), **kw))
    wire.calls.clear()
    return sb




async def test_create_waits_until_it_runs_with_its_remote(wire, mode):
    wire.ok({"id": "sb1", "name": "build", "status": "pending"})
    wire.ok({"id": "sb1", "name": "build", "status": "starting"})
    wire.ok({**RUNNING, "name": "build"})
    sb = await call(handle_cls(mode).create(name="build", vcpus=2, memory_mib=4096,
                                            client=make_client(mode)))
    assert (sb.id, sb.name, sb.status, sb.remote_id) == ("sb1", "build", "running", "rm1")
    assert wire.calls[0]["body"] == {"name": "build", "vcpus": 2, "memory_mib": 4096}
    assert wire.urls()[1:] == [f"{BASE}/sandboxes/sb1", f"{BASE}/sandboxes/sb1"]


async def test_create_names_the_sandbox_and_sends_no_handle_options(wire, mode):
    wire.ok(RUNNING)
    await call(handle_cls(mode).create(keep=True, timeout=5, client=make_client(mode)))
    body = wire.calls[0]["body"]
    assert list(body) == ["name"]
    assert body["name"].startswith("sandbox-") and len(body["name"]) == len("sandbox-") + 8


_GPU_ASK = {"count": 1, "vram": 24 << 30, "type": "any"}


@pytest.mark.parametrize("kw, sent", [
    ({"gpu": 2}, {"gpu": {"count": 2}}),
    ({"gpu": _GPU_ASK}, {"gpu": _GPU_ASK}),
    ({"gpu": SimpleNamespace(count=1, vram=0, type="nvidia")},
     {"gpu": {"count": 1, "vram": 0, "type": "nvidia"}}),
    ({"desktop": True}, {"image": "desktop"}),
])
async def test_create_sends_gpu_and_desktop(wire, mode, kw, sent):
    wire.ok(RUNNING)
    await call(handle_cls(mode).create(name="r", client=make_client(mode), **kw))
    assert wire.calls[0]["body"] == {"name": "r", **sent}


@pytest.mark.parametrize("kw, sent", [
    # an object's unset (None) attributes are left out of the body
    ({"gpu": SimpleNamespace(count=1, vram=None, type=None)}, {"gpu": {"count": 1}}),
    # a mapping is copied through as given
    ({"gpu": {"count": 3}}, {"gpu": {"count": 3}}),
    # desktop=False and no gpu add nothing
    ({"desktop": False}, {}),
    # an explicit image field wins over desktop=True
    ({"desktop": True, "image": "custom"}, {"image": "custom"}),
    # gpu and desktop travel together
    ({"gpu": 1, "desktop": True}, {"gpu": {"count": 1}, "image": "desktop"}),
])
async def test_create_gpu_and_desktop_edge_cases(wire, mode, kw, sent):
    wire.ok(RUNNING)
    await call(handle_cls(mode).create(name="r", client=make_client(mode), **kw))
    assert wire.calls[0]["body"] == {"name": "r", **sent}


async def test_create_wait_false_returns_without_polling(wire, mode):
    wire.ok({"id": "sb1", "status": "pending"})
    sb = await call(handle_cls(mode).create(wait=False, client=make_client(mode)))
    assert sb.status == "pending"
    assert len(wire.calls) == 1


async def test_a_sandbox_that_fails_raises_its_reason_and_is_stopped(wire, mode):
    wire.ok({"id": "sb1", "name": "x", "status": "pending"})
    wire.ok({"id": "sb1", "name": "x", "status": "failed", "status_reason": "no capacity"})
    wire.ok({"id": "sb1", "status": "stopped"})
    with pytest.raises(SandboxError, match="no capacity"):
        await call(handle_cls(mode).create(name="x", client=make_client(mode)))
    assert wire.calls[-1]["url"] == f"{BASE}/sandboxes/sb1/stop"


async def test_an_api_refusal_is_a_sandbox_error_carrying_the_status(wire, mode):
    wire.json({"title": "Payment Required", "status": 402, "detail": "no credit"}, status=402)
    with pytest.raises(SandboxError, match="creating the sandbox: HTTP 402: no credit") as info:
        await call(handle_cls(mode).create(client=make_client(mode)))
    assert info.value.status_code == 402
    assert isinstance(info.value.__cause__, APIError)


async def test_uses_inference_api_key_without_a_client(wire, mode, monkeypatch):
    monkeypatch.setenv("INFERENCE_API_KEY", "env-key")
    monkeypatch.setenv("INFERENCE_API_BASE_URL", BASE)
    monkeypatch.setattr(sandbox_mod, "_env_sync", None)
    monkeypatch.setattr(sandbox_mod, "_env_async", None)
    wire.ok(RUNNING)
    sb = await call(handle_cls(mode).get("sb1"))
    assert sb.id == "sb1"
    assert wire.calls[0]["url"] == f"{BASE}/sandboxes/sb1"


def test_without_a_key_or_client_says_so(monkeypatch):
    monkeypatch.delenv("INFERENCE_API_KEY", raising=False)
    monkeypatch.setattr(sandbox_mod, "_env_sync", None)
    with pytest.raises(SandboxError, match="INFERENCE_API_KEY"):
        Sandbox.get("sb1")


async def test_get_by_id(wire, mode):
    wire.ok({**RUNNING, "name": "build"})
    sb = await call(handle_cls(mode).get("sb1", client=make_client(mode)))
    assert sb.id == "sb1"


async def test_takes_a_sandboxes_api_as_the_client(wire, mode):
    wire.ok(RUNNING)
    sb = await call(handle_cls(mode).get("sb1", client=make_client(mode).sandboxes))
    assert sb.id == "sb1"


NOT_FOUND = {"title": "Not Found", "status": 404, "detail": "not found"}


def filtered(field_name: str, ref: str) -> Dict[str, Any]:
    return {"limit": 100, "filters": [{"field": field_name, "operator": "eq", "value": ref}]}


async def test_get_falls_back_to_the_name(wire, mode):
    wire.json(NOT_FOUND, status=404)
    wire.ok({"items": [{**RUNNING, "name": "build"}], "has_next": False})
    sb = await call(handle_cls(mode).get("build", client=make_client(mode)))
    assert sb.id == "sb1"
    assert wire.calls[1] == {"method": "POST", "url": f"{BASE}/sandboxes/list",
                             "body": filtered("name", "build")}


async def test_get_then_falls_back_to_the_remote_id(wire, mode):
    wire.json(NOT_FOUND, status=404)
    wire.ok({"items": [], "has_next": False})
    wire.ok({"items": [RUNNING], "has_next": False})
    sb = await call(handle_cls(mode).get("rm1", client=make_client(mode)))
    assert sb.id == "sb1"
    assert wire.calls[2]["body"] == filtered("remote_id", "rm1")


async def test_get_refuses_a_name_two_sandboxes_share(wire, mode):
    wire.json(NOT_FOUND, status=404)
    wire.ok({"items": [{"id": "a", "name": "dup"}, {"id": "b", "name": "dup"}]})
    with pytest.raises(SandboxError, match="2 sandboxes are named dup; use an id: a, b"):
        await call(handle_cls(mode).get("dup", client=make_client(mode)))


async def test_get_a_miss_is_a_sandbox_error(wire, mode):
    wire.json(NOT_FOUND, status=404)
    wire.ok({"items": []})
    wire.json({"title": "Bad Request", "status": 400, "detail": "unknown field"}, status=400)
    with pytest.raises(SandboxError, match="no sandbox with id, remote id or name nope") as info:
        await call(handle_cls(mode).get("nope", client=make_client(mode)))
    assert info.value.status_code == 404


async def test_list_reads_every_page(wire, mode):
    wire.ok({"items": [{"id": "sb1"}], "next_cursor": "c2", "has_next": True})
    wire.ok({"items": [{"id": "sb2"}], "has_next": False})
    sbs = await call(handle_cls(mode).list(client=make_client(mode)))
    assert [s.id for s in sbs] == ["sb1", "sb2"]
    assert [c["body"] for c in wire.calls] == [{"cursor": ""}, {"cursor": "c2"}]


async def test_run_takes_a_string_through_sh_and_waits(wire, mode):
    sb = await created(wire, mode)
    wire.ok({"id": "ex1", "status": "pending"})
    wire.ok({"id": "ex1", "status": "exited", "exit_code": 0})
    wire.ok([out(1, "2\n")])
    r = await call(sb.run("python -c 'print(1+1)'", cwd="/work", env={"CI": "1"}, timeout=1.5,
                          stdin="x"))
    assert isinstance(r, Result)
    assert (r.stdout, r.stderr, r.exit_code, r.ok, r.timed_out) == ("2\n", "", 0, True, False)
    assert r.check() is r
    assert wire.calls[0] == {
        "method": "POST",
        "url": f"{BASE}/remotes/rm1/execs",
        "body": {"command": "sh", "args": ["-c", "python -c 'print(1+1)'"], "cwd": "/work",
                 "env": ["CI=1"], "stdin": "x", "timeout_ms": 1500},
    }
    assert wire.urls()[1:] == [f"{BASE}/execs/ex1", f"{BASE}/execs/ex1/output?after_seq=0"]


async def test_run_takes_a_list_as_given(wire, mode):
    sb = await created(wire, mode)
    ran(wire)
    await call(sb.run(["ls", "-la"]))
    assert wire.calls[0]["body"] == {"command": "ls", "args": ["-la"]}


@pytest.mark.parametrize("timeout", [0, -1])
async def test_run_refuses_a_timeout_that_is_not_above_0(wire, mode, timeout):
    sb = await created(wire, mode)
    with pytest.raises(SandboxError, match="timeout is seconds above 0"):
        await call(sb.run("ls", timeout=timeout))
    assert wire.calls == []


async def test_a_failing_command_check_raises_command_error_with_the_result(wire, mode):
    sb = await created(wire, mode)
    ran(wire, {"id": "ex1", "status": "exited", "exit_code": 2},
        [out(1, "a\nb\nc\nd\ne\nf\nboom\n", "stderr")])
    r = await call(sb.run("false"))
    assert (r.ok, r.exit_code) == (False, 2)
    with pytest.raises(CommandError, match="command exited with code 2: c\nd\ne\nf\nboom") as info:
        r.check()
    assert info.value.result is r
    assert isinstance(info.value, SandboxError)


async def test_a_killed_command_has_exit_code_minus_1(wire, mode):
    sb = await created(wire, mode)
    ran(wire, {"id": "ex1", "status": "killed", "timed_out": True})
    r = await call(sb.run("sleep 9", timeout=1))
    assert (r.exit_code, r.ok, r.timed_out) == (-1, False, True)
    with pytest.raises(CommandError, match="command timed out"):
        r.check()


# Past _RUN_WAIT the handle reads the whole output once the run ends, not the last MiB.
async def test_run_follows_a_command_that_outlives_the_wait(wire, mode, monkeypatch):
    monkeypatch.setattr(sandbox_mod, "_RUN_WAIT", 0)
    sb = await created(wire, mode)
    wire.ok({"id": "ex1", "status": "running"})
    wire.ok({"id": "ex1", "status": "running"})
    wire.ok({"id": "ex1", "status": "exited", "exit_code": 0})
    wire.ok([{"seq": 1, "stream": "stdout", "data": b64("all ")},
             {"seq": 2, "stream": "stderr", "data": b64("warn")}])
    wire.ok([{"seq": 3, "stream": "stdout", "data": b64("of it")}])
    wire.ok([])
    r = await call(sb.run("make"))
    assert (r.stdout, r.stderr, r.ok) == ("all of it", "warn", True)
    assert wire.urls() == [
        f"{BASE}/remotes/rm1/execs", f"{BASE}/execs/ex1", f"{BASE}/execs/ex1",
        f"{BASE}/execs/ex1/output?after_seq=0", f"{BASE}/execs/ex1/output?after_seq=2",
        f"{BASE}/execs/ex1/output?after_seq=3",
    ]


async def test_run_waits_for_a_sandbox_that_is_still_starting(wire, mode):
    wire.ok({"id": "sb1", "status": "starting"})
    sb = await call(handle_cls(mode).get("sb1", client=make_client(mode)))
    wire.ok({"id": "sb1", "status": "starting"})
    wire.ok(RUNNING)
    ran(wire)
    assert (await call(sb.run("true"))).ok
    assert wire.calls[-2]["url"] == f"{BASE}/remotes/rm1/execs"


async def test_run_retries_while_the_remote_is_still_connecting(wire, mode):
    sb = await created(wire, mode)
    conflict = {"title": "Conflict", "status": 409, "detail": "the remote is not connected"}
    wire.json(conflict, status=409)
    wire.ok(RUNNING)  # the API's own look-up after the kept remote's 409
    wire.json(conflict, status=409)
    wire.ok(RUNNING)  # the handle's refresh
    ran(wire, chunks=[out(1, "ok")])
    assert (await call(sb.run("true"))).stdout == "ok"
    sandbox_reads = [c for c in wire.calls
                     if c["method"] == "GET" and c["url"] == f"{BASE}/sandboxes/sb1"]
    assert len(sandbox_reads) == 2


async def test_run_refuses_a_stopped_sandbox(wire, mode):
    wire.ok({"id": "sb1", "name": "dev", "status": "stopped", "desired_state": "stopped"})
    sb = await call(handle_cls(mode).get("sb1", client=make_client(mode)))
    wire.ok({"id": "sb1", "name": "dev", "status": "stopped", "desired_state": "stopped"})
    with pytest.raises(SandboxError, match="sandbox dev is stopped; start\\(\\) starts it"):
        await call(sb.run("ls"))


async def background(wire: Wire, mode: str):
    sb = await created(wire, mode)
    wire.ok({"id": "ex1", "status": "pending"})
    p = await call(sb.run("npm run dev", background=True))
    wire.calls.clear()
    return p


async def test_background_starts_without_waiting_and_returns_a_process(wire, mode):
    sb = await created(wire, mode)
    wire.ok({"id": "ex1", "status": "pending"})
    p = await call(sb.run("npm run dev", background=True))
    assert p.id == "ex1"
    assert wire.calls[0]["url"] == f"{BASE}/remotes/rm1/execs"


async def test_output_streams_in_order_until_the_run_ends(wire, mode):
    p = await background(wire, mode)
    euro = "€".encode()
    first = base64.b64encode(b"ready " + euro[:1]).decode()
    wire.ok([{"seq": 1, "stream": "stdout", "data": first}])
    wire.ok([])
    wire.ok({"id": "ex1", "status": "running"})
    wire.ok([{"seq": 2, "stream": "stdout", "data": base64.b64encode(euro[1:] + b"\n").decode()},
             {"seq": 3, "stream": "stderr", "data": b64("warn\n")}])
    wire.ok([])
    wire.ok({"id": "ex1", "status": "killed"})
    wire.ok([{"seq": 4, "stream": "stdout", "data": b64("bye")}])
    chunks = await collect(p.output())
    assert [(c.stream, c.text) for c in chunks] == [
        ("stdout", "ready "), ("stdout", "€\n"), ("stderr", "warn\n"), ("stdout", "bye"),
    ]
    assert wire.urls() == [
        f"{BASE}/execs/ex1/output?after_seq=0", f"{BASE}/execs/ex1/output?after_seq=1",
        f"{BASE}/execs/ex1", f"{BASE}/execs/ex1/output?after_seq=1",
        f"{BASE}/execs/ex1/output?after_seq=3", f"{BASE}/execs/ex1",
        f"{BASE}/execs/ex1/output?after_seq=3",
    ]


async def test_kill_signals_the_run(wire, mode):
    p = await background(wire, mode)
    wire.json({"ok": True})
    await call(p.kill())
    assert wire.calls == [{"method": "POST", "url": f"{BASE}/execs/ex1/signal", "body": None}]


async def test_wait_returns_the_result(wire, mode):
    p = await background(wire, mode)
    wire.ok({"id": "ex1", "status": "running"})
    wire.ok({"id": "ex1", "status": "killed"})
    wire.ok([{"seq": 1, "stream": "stdout", "data": b64("bye")}])
    wire.ok([])
    r = await call(p.wait())
    assert (r.stdout, r.exit_code, r.ok) == ("bye", -1, False)


async def test_background_wait_joins_output_from_several_pages(wire, mode):
    """Process.wait / AsyncProcess._collect must fold every output page before joining."""
    p = await background(wire, mode)
    wire.ok({"id": "ex1", "status": "running"})
    wire.ok({"id": "ex1", "status": "exited", "exit_code": 0})
    wire.ok([{"seq": 1, "stream": "stdout", "data": b64("line1\n")},
             {"seq": 2, "stream": "stderr", "data": b64("err")}])
    wire.ok([{"seq": 3, "stream": "stdout", "data": b64(" line2")}])
    wire.ok([])
    r = await call(p.wait())
    assert (r.stdout, r.stderr, r.ok) == ("line1\n line2", "err", True)


async def test_files_write_text_through_storage(wire, mode):
    sb = await created(wire, mode)
    wire.ok([{"id": "f9", "upload_url": "https://store.test/put/f9"}])
    wire.status(200)
    wire.ok({"path": "/work/a.py", "file": {"id": "f9", "size": 11}})
    wire.ok(None)
    assert await call(sb.files.write("/work/a.py", "print('hi')")) is None
    assert wire.calls[1]["body"] == b"print('hi')"
    assert wire.calls[2]["url"] == f"{BASE}/sandboxes/sb1/files/import"


async def test_files_write_an_empty_file_with_a_command(wire, mode):
    sb = await created(wire, mode)
    ran(wire)
    await call(sb.files.write("/work/empty", ""))
    assert wire.calls[:1] == [{
        "method": "POST",
        "url": f"{BASE}/remotes/rm1/execs",
        "body": {"command": "sh", "args": ["-c", 'mkdir -p "$(dirname "$1")" && : > "$1"', "sh",
                                           "/work/empty"]},
    }]


async def test_files_read_bytes_and_text(wire, mode):
    sb = await created(wire, mode)
    for _ in range(2):
        wire.ok({"path": "/a", "file": {"id": "f1"}, "download_url": "https://store.test/f1"})
        wire.bytes("héllo".encode())
        wire.ok(None)
    assert await call(sb.files.read("/a")) == "héllo".encode()
    assert await call(sb.files.read_text("/a")) == "héllo"


async def test_files_list_and_delete(wire, mode):
    sb = await created(wire, mode)
    wire.ok([{"name": "a.py", "kind": "file", "size": 11, "mode": "644"}])
    assert (await call(sb.files.list("/work")))[0]["name"] == "a.py"
    wire.ok(None)
    await call(sb.files.delete("/work/a.py"))
    assert wire.calls[-1]["method"] == "DELETE"
    assert wire.calls[-1]["url"] == f"{BASE}/sandboxes/sb1/files?path=%2Fwork%2Fa.py"


async def test_files_a_refused_read_is_a_sandbox_error(wire, mode):
    sb = await created(wire, mode)
    wire.json({"title": "Not Found", "status": 404, "detail": "no such path: /nope"}, status=404)
    with pytest.raises(SandboxError, match="reading /nope: HTTP 404: no such path") as info:
        await call(sb.files.read("/nope"))
    assert info.value.status_code == 404


async def test_stop_start_waits_refresh_delete(wire, mode):
    sb = await created(wire, mode)
    wire.ok({"id": "sb1", "status": "stopping"})
    await call(sb.stop())
    assert sb.status == "stopping"
    wire.ok({"id": "sb1", "status": "pending", "desired_state": "running"})
    wire.ok(RUNNING)
    await call(sb.start())
    assert sb.status == "running"
    wire.ok({**RUNNING, "name": "renamed"})
    assert (await call(sb.refresh())).name == "renamed"
    wire.status(204)
    await call(sb.delete())
    assert [(c["method"], c["url"]) for c in wire.calls] == [
        ("POST", f"{BASE}/sandboxes/sb1/stop"),
        ("POST", f"{BASE}/sandboxes/sb1/start"),
        ("GET", f"{BASE}/sandboxes/sb1"),
        ("GET", f"{BASE}/sandboxes/sb1"),
        ("DELETE", f"{BASE}/sandboxes/sb1"),
    ]


async def test_handle_stop_force_and_exit_is_a_plain_stop(wire, mode):
    sb = await created(wire, mode)
    wire.ok({"id": "sb1", "status": "stopping"})
    await call(sb.stop(force=True))
    wire.ok({"id": "sb1", "status": "stopping"})
    await enter_exit(sb)
    assert [(c["url"], c["body"]) for c in wire.calls[-2:]] == [
        (f"{BASE}/sandboxes/sb1/stop", {"force": True}),
        (f"{BASE}/sandboxes/sb1/stop", None),
    ]


async def test_handle_stop_passes_keep_disk_through(wire, mode):
    sb = await created(wire, mode)
    wire.ok({"id": "sb1", "status": "stopping"})
    await call(sb.stop(keep_disk=False))
    wire.ok({"id": "sb1", "status": "stopping"})
    await call(sb.stop(force=True, keep_disk=True))
    assert [(c["url"], c["body"]) for c in wire.calls[-2:]] == [
        (f"{BASE}/sandboxes/sb1/stop", {"keep_disk": False}),
        (f"{BASE}/sandboxes/sb1/stop", {"force": True, "keep_disk": True}),
    ]

async def enter_exit(sb: Any, body=None):
    if isinstance(sb, Sandbox):
        with sb:
            if body:
                body()
    else:
        async with sb:
            if body:
                body()


async def test_context_exit_stops_it(wire, mode):
    sb = await created(wire, mode)
    wire.ok({"id": "sb1", "status": "stopping"})
    await enter_exit(sb)
    assert wire.calls[-1]["url"] == f"{BASE}/sandboxes/sb1/stop"
    assert sb.status == "stopping"


async def test_context_exit_stops_a_got_handle_too(wire, mode):
    wire.ok(RUNNING)
    sb = await call(handle_cls(mode).get("sb1", client=make_client(mode)))
    wire.ok({"id": "sb1", "status": "stopping"})
    await enter_exit(sb)
    assert wire.calls[-1]["url"] == f"{BASE}/sandboxes/sb1/stop"


async def test_keep_leaves_it_running(wire, mode):
    sb = await created(wire, mode, keep=True)
    await enter_exit(sb)
    assert wire.calls == []


async def test_a_deleted_sandbox_is_not_stopped_on_exit(wire, mode):
    sb = await created(wire, mode)
    wire.status(204)
    await call(sb.delete())
    await enter_exit(sb)
    assert len(wire.calls) == 1


async def test_context_exit_keeps_the_body_error_when_stop_fails(wire, mode):
    sb = await created(wire, mode)

    def body():
        wire.json({"title": "x", "status": 500, "detail": "stop failed"}, status=500)
        raise KeyError("body")

    with pytest.raises(KeyError):
        await enter_exit(sb, body)


async def test_async_with_await_create(wire):
    wire.ok(RUNNING)
    async with await AsyncSandbox.create(client=make_client("async")) as sb:
        ran(wire)
        assert (await sb.run("true")).ok
        wire.ok({"id": "sb1", "status": "stopping"})
    assert wire.calls[-1]["url"] == f"{BASE}/sandboxes/sb1/stop"


def test_client_wires_sandboxes_with_files():
    c = Inference(api_key="k")
    assert isinstance(c.sandboxes, SandboxesAPI)
    assert c.sandboxes._files is c.files
    ac = AsyncInference(api_key="k")
    assert isinstance(ac.sandboxes, AsyncSandboxesAPI)
    assert ac.sandboxes._files is ac.files


# --------------- sb.credentials ---------------

async def test_credentials_list(wire, mode):
    sb = await created(wire, mode)
    wire.ok([GRANT])
    assert await call(sb.credentials.list()) == [GRANT]
    assert (wire.calls[0]["method"], wire.calls[0]["url"]) == ("GET", f"{BASE}/sandboxes/sb1/grants")


async def test_credentials_add_takes_slugs_and_dicts(wire, mode):
    sb = await created(wire, mode)
    wire.ok([GRANT])
    await call(sb.credentials.add("github-app", {"slug": "gcp", "mode": "ask"}))
    assert wire.calls == [{
        "method": "POST",
        "url": f"{BASE}/sandboxes/sb1/grants",
        "body": {"credentials": [{"slug": "github-app"}, {"slug": "gcp", "mode": "ask"}]},
    }]


async def test_credentials_add_nothing_is_refused_before_any_request(wire, mode):
    sb = await created(wire, mode)
    with pytest.raises(SandboxError, match="add needs a login"):
        await call(sb.credentials.add())
    assert wire.calls == []


async def test_credentials_revoke_and_request(wire, mode):
    sb = await created(wire, mode)
    wire.ok({**GRANT, "state": "revoked"})
    assert (await call(sb.credentials.revoke("github-app")))["state"] == "revoked"
    wire.ok({**GRANT, "provider": "gcp"})
    assert (await call(sb.credentials.request("gcp")))["interrupt_id"] == "int1"
    assert [(c["method"], c["url"], c["body"]) for c in wire.calls] == [
        ("DELETE", f"{BASE}/sandboxes/sb1/grants/github-app", None),
        ("POST", f"{BASE}/sandboxes/sb1/grants/requests", {"provider": "gcp"}),
    ]


async def test_credentials_a_refusal_is_a_sandbox_error(wire, mode):
    sb = await created(wire, mode)
    wire.json({"title": "Forbidden", "status": 403, "detail": "only the owner adds logins"}, status=403)
    with pytest.raises(SandboxError, match="adding logins: HTTP 403") as info:
        await call(sb.credentials.add("gcp"))
    assert info.value.status_code == 403


# --------------- sb.desktop and the computer-use driver ---------------

SHOT = {"screen": {"w": 1920, "h": 1080}, "image": {"w": 1280, "h": 720}, "cursor": {"x": 5, "y": 6},
        "screenshot": {"w": 1280, "h": 720, "size": 4, "content_type": "image/jpeg", "data": "anBlZw=="}}


async def test_desktop_screenshot_and_act(wire, mode):
    sb = await created(wire, mode)
    wire.ok(SHOT)
    res = await call(sb.desktop.screenshot(region={"x": 0, "y": 0, "w": 10, "h": 10}))
    assert image_bytes(res) == b"jpeg"
    wire.ok({k: v for k, v in SHOT.items() if k != "screenshot"})
    await call(sb.desktop.act(kind="click", x=640, y=360, count=2))
    assert [(c["method"], c["url"], c["body"]) for c in wire.calls] == [
        ("POST", f"{BASE}/sandboxes/sb1/desktop/actions", {"kind": "screenshot", "region": {"x": 0, "y": 0, "w": 10, "h": 10}}),
        ("POST", f"{BASE}/sandboxes/sb1/desktop/actions", {"kind": "click", "x": 640, "y": 360, "count": 2}),
    ]


async def test_desktop_act_needs_a_kind(wire, mode):
    sb = await created(wire, mode)
    with pytest.raises(SandboxError, match="needs a kind"):
        await call(sb.desktop.act(x=1))
    assert wire.calls == []


def test_anthropic_actions_map_onto_desktop_actions():
    cases = {
        "double_click": ({"action": "double_click", "coordinate": [10, 20], "text": "shift"},
                         {"kind": "click", "button": "left", "count": 2, "x": 10, "y": 20, "keys": "shift", "screenshot": True}),
        "drag": ({"action": "left_click_drag", "start_coordinate": [1, 2], "coordinate": [3, 4]},
                 {"kind": "drag", "x": 1, "y": 2, "to_x": 3, "to_y": 4, "screenshot": True}),
        "scroll": ({"action": "scroll", "coordinate": [5, 5], "scroll_direction": "up", "scroll_amount": 2},
                   {"kind": "scroll", "x": 5, "y": 5, "direction": "up", "amount": 2, "screenshot": True}),
        "hold": ({"action": "hold_key", "text": "shift", "duration": 1.5}, {"kind": "key", "keys": "shift", "hold_ms": 1500, "screenshot": True}),
        "zoom": ({"action": "zoom", "region": [10, 10, 110, 60]}, {"kind": "screenshot", "region": {"x": 10, "y": 10, "w": 100, "h": 50}}),
    }
    for name, (tool_input, want) in cases.items():
        got, pause = action_for(tool_input)
        assert got == want, name
        assert pause == 0
    assert action_for({"action": "wait", "duration": 2}) == ({"kind": "screenshot"}, 2.0)
    with pytest.raises(SandboxError):
        action_for({"action": "teleport"})


async def test_anthropic_computer_returns_text_and_image(wire, mode):
    sb = await created(wire, mode)
    computer = (AsyncAnthropicComputer if mode == "async" else AnthropicComputer)(sb)
    wire.ok(SHOT)
    blocks = await call(computer.run({"action": "left_click", "coordinate": [640, 360]}))
    assert blocks[1] == {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": "anBlZw=="}}
    assert "anBlZw" not in blocks[0]["text"]
    assert wire.calls[0]["body"] == {"kind": "click", "button": "left", "count": 1, "x": 640, "y": 360, "screenshot": True}
