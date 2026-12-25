"""Sandbox handle: request a sandbox and run things on it in a few lines.

Example:
    ```python
    from inferencesh import Sandbox

    with Sandbox.create(name="build", vcpus=2, memory_mib=4096) as sb:  # stops on exit
        r = sb.run("python3 -c 'print(1+1)'")
        print(r.stdout, r.exit_code, r.ok)
        sb.files.write("/work/a.py", "print('hi')")
        p = sb.run("python3 /work/a.py", background=True)
        for chunk in p.output():
            print(chunk.stream, chunk.text, end="")
    ```

Built on the id-based ``client.sandboxes`` (``SandboxesAPI``); the same shape
as the JS SDK's ``Sandbox``.
"""

from __future__ import annotations

import asyncio
import base64
import codecs
import math
import os
import secrets
import string
import time
from dataclasses import dataclass, field
from typing import (
    Any,
    AsyncIterator,
    Awaitable,
    Callable,
    Dict,
    Iterator,
    List,
    Literal,
    Mapping,
    Optional,
    Protocol,
    Sequence,
    NoReturn,
    Tuple,
    TypeVar,
    Union,
    overload,
    TYPE_CHECKING,
)

from .api.sandboxes import (
    AsyncSandboxesAPI,
    SandboxesAPI,
    SandboxError,
    _run_finished,
)
from .models.errors import APIError
from .types import AppGPUResource, DesktopAction, FilterOperator, SandboxDesiredState, SandboxStatus

if TYPE_CHECKING:
    from .client import Inference, AsyncInference

__all__ = [
    "Sandbox",
    "AsyncSandbox",
    "SandboxFiles",
    "AsyncSandboxFiles",
    "SandboxCredentials",
    "AsyncSandboxCredentials",
    "Process",
    "AsyncProcess",
    "Result",
    "OutputChunk",
    "SandboxError",
    "CommandError",
]

T = TypeVar("T")

#: A string runs through ``sh -c``; a list runs as given (program, then args).
Command = Union[str, Sequence[str]]
Env = Union[Mapping[str, str], Sequence[str]]
Content = Union[bytes, bytearray, memoryview, str]
#: A login as create takes it: a provider slug, or ``{"slug": ..., "mode": "ask"}``.
Credential = Union[str, Mapping[str, Any]]


class _GPUFields(Protocol):
    """An object with ``AppGPUResource``'s fields as attributes; unset (None) ones are left out."""

    @property
    def count(self) -> Optional[int]: ...


#: GPUs as create takes them (see ``Sandbox.create``): a count, an ``AppGPUResource``
#: mapping, or an object with its fields as attributes.
GPURequest = Union[int, AppGPUResource, _GPUFields]
#: Anything that carries the sandboxes API: a client, or the API itself.
SandboxClient = Union["Inference", SandboxesAPI]
AsyncSandboxClient = Union["AsyncInference", AsyncSandboxesAPI]

#: Seconds create, start and run wait for the sandbox to be ready.
READY_TIMEOUT = 300.0

# How long a foreground run is followed for the last MiB of each stream;
# past it, the handle reads its whole output once it ends.
_RUN_WAIT = 60

# A command that makes an empty file (storage takes no empty upload).
_TOUCH = 'mkdir -p "$(dirname "$1")" && : > "$1"'


@dataclass
class Result:
    """A finished command."""

    stdout: str
    stderr: str
    #: The command's exit code; -1 when it was killed or never ran.
    exit_code: int
    #: It exited 0.
    ok: bool
    #: It was killed for running past ``timeout``.
    timed_out: bool
    #: The run as the API reports it.
    run: Dict[str, Any] = field(default_factory=dict)

    def check(self) -> "Result":
        """Raise ``CommandError`` unless ``ok``; return the result otherwise."""
        if not self.ok:
            raise CommandError(self)
        return self


class CommandError(SandboxError):
    """A command that did not exit 0, raised by ``Result.check``."""

    def __init__(self, result: Result) -> None:
        status = result.run.get("status")
        if result.timed_out:
            how = "timed out"
        elif status == "exited":
            how = f"exited with code {result.exit_code}"
        else:
            how = f"was {status}"
        tail = "\n".join(result.stderr.strip().split("\n")[-5:])
        super().__init__(f"command {how}" + (f": {tail}" if tail else ""))
        self.result = result


@dataclass
class OutputChunk:
    """One piece of a background command's output, in the order it was written."""

    stream: str  # "stdout" or "stderr"
    text: str


# --------------- shared helpers ---------------

_env_sync: Optional[SandboxesAPI] = None
_env_async: Optional[AsyncSandboxesAPI] = None


def _env_settings() -> Dict[str, Any]:
    """INFERENCE_API_KEY and, if set, INFERENCE_API_BASE_URL."""
    from .client import API_KEY_ENV

    api_key = os.environ.get(API_KEY_ENV)
    if not api_key:
        raise SandboxError(
            f"set {API_KEY_ENV}, or pass a client: Sandbox.create(..., client=client)"
        )
    return {"api_key": api_key, "base_url": os.environ.get("INFERENCE_API_BASE_URL") or None}


def _sandboxes_of(client: Optional[SandboxClient]) -> SandboxesAPI:
    global _env_sync
    if client is None:
        if _env_sync is None:
            from .client import Inference

            _env_sync = Inference(**_env_settings()).sandboxes
        return _env_sync
    return client if isinstance(client, SandboxesAPI) else client.sandboxes


def _async_sandboxes_of(client: Optional[AsyncSandboxClient]) -> AsyncSandboxesAPI:
    global _env_async
    if client is None:
        if _env_async is None:
            from .client import AsyncInference

            _env_async = AsyncInference(**_env_settings()).sandboxes
        return _env_async
    return client if isinstance(client, AsyncSandboxesAPI) else client.sandboxes


def _wrap(err: Exception, what: str) -> SandboxError:
    """An API failure as a SandboxError; one that already is stays."""
    if isinstance(err, SandboxError):
        return err
    if isinstance(err, APIError):
        return SandboxError(f"{what}: {err}", status_code=err.status_code)
    return SandboxError(f"{what}: {err}")


def _reraise(err: Exception, what: str) -> NoReturn:
    """Raise err as a SandboxError, chained to it unless it already is one."""
    wrapped = _wrap(err, what)
    if wrapped is err:
        raise err
    raise wrapped from err


def _call(what: str, fn: Callable[[], T]) -> T:
    try:
        return fn()
    except Exception as err:
        _reraise(err, what)


async def _acall(what: str, aw: Awaitable[T]) -> T:
    try:
        return await aw
    except Exception as err:
        _reraise(err, what)


def _random_suffix() -> str:
    alphabet = string.ascii_lowercase + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(8))


def _exec_kwargs(
    command: Command,
    cwd: Optional[str],
    env: Optional[Env],
    timeout: Optional[float],
    stdin: Optional[Union[str, bytes]],
) -> Dict[str, Any]:
    if isinstance(command, str):
        argv = ["sh", "-c", command]
    else:
        argv = [str(a) for a in command]
        if not argv:
            raise SandboxError("run needs a command")
    if timeout is not None and not timeout > 0:
        raise SandboxError(f"timeout is seconds above 0, not {timeout}")
    env_list: Optional[List[str]]
    if isinstance(env, Mapping):
        env_list = [f"{k}={v}" for k, v in env.items()]
    else:
        env_list = list(env) if env is not None else None
    return {
        "args": argv[1:],
        "cwd": cwd,
        "env": env_list,
        "stdin": stdin.decode("utf-8") if isinstance(stdin, bytes) else stdin,
        "timeout_ms": math.ceil(timeout * 1000) if timeout is not None else None,
        "command": argv[0],
    }


def _make_result(run: Any, stdout: str, stderr: str) -> Result:
    exit_code = run.get("exit_code")
    exited = run.get("status") == "exited"
    code = exit_code if exited and isinstance(exit_code, int) else -1
    return Result(
        stdout=stdout,
        stderr=stderr,
        exit_code=code,
        ok=exited and code == 0,
        timed_out=run.get("timed_out") is True,
        run=dict(run),
    )


class _OutputDecoder:
    """A run's chunks as text per stream, keeping a character split across chunks whole."""

    def __init__(self) -> None:
        self._decoders: Dict[str, Any] = {}
        #: The seq of the last chunk fed; the next page is read after it.
        self.after = 0

    def feed(self, chunks: List[Any]) -> List[OutputChunk]:
        """A page of chunks decoded in order."""
        out = []
        for c in chunks:
            self.after = max(self.after, c.get("seq", 0))
            out.append(self.decode(c))
        return out

    def decode(self, chunk: Any) -> OutputChunk:
        stream = chunk.get("stream", "stdout")
        dec = self._decoders.get(stream)
        if dec is None:
            dec = self._decoders[stream] = codecs.getincrementaldecoder("utf-8")(errors="replace")
        return OutputChunk(stream, dec.decode(base64.b64decode(chunk.get("data") or "")))


class _Texts:
    """Output pieces per stream, joined once at the end."""

    def __init__(self) -> None:
        self._parts: Dict[str, List[str]] = {"stdout": [], "stderr": []}

    def add(self, pieces: List[OutputChunk]) -> None:
        for piece in pieces:
            self._parts.setdefault(piece.stream, []).append(piece.text)

    def joined(self) -> Tuple[str, str]:
        return "".join(self._parts["stdout"]), "".join(self._parts["stderr"])


def _list_request(field_name: str, ref: str) -> Any:
    filt = {"field": field_name, "operator": FilterOperator.OP_EQUAL, "value": ref}
    return {"limit": 100, "filters": [filt]}


def _pick(field_name: str, ref: str, items: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    hits = [s for s in items if s.get(field_name) == ref]
    if len(hits) > 1:
        ids = ", ".join(s.get("id", "") for s in hits)
        raise SandboxError(f"{len(hits)} sandboxes are named {ref}; use an id: {ids}")
    return hits[0] if hits else None


def _not_found(ref: str) -> SandboxError:
    return SandboxError(f"no sandbox with id, remote id or name {ref}", status_code=404)


def _gpu_request(gpu: GPURequest) -> Dict[str, Any]:
    """The create body's ``gpu``, an ``AppGPUResource``."""
    if isinstance(gpu, int):
        return {"count": gpu}
    if isinstance(gpu, Mapping):
        return dict(gpu)
    attrs = {k: getattr(gpu, k, None) for k in AppGPUResource.__annotations__}
    return {k: v for k, v in attrs.items() if v is not None}


def _create_request(
    name: Optional[str],
    fields: Dict[str, Any],
    gpu: Optional[GPURequest] = None,
    desktop: bool = False,
) -> Any:
    own = {"image": "desktop" if desktop else None, "gpu": None if gpu is None else _gpu_request(gpu)}
    req = {k: v for k, v in {**own, **fields}.items() if v is not None}
    req["name"] = name if name is not None else f"sandbox-{_random_suffix()}"
    return req


def _stuck(d: Dict[str, Any], label: str) -> Optional[str]:
    """Why waiting on the sandbox is pointless, or None."""
    status = d.get("status")
    if status == SandboxStatus.FAILED:
        return f"sandbox {label} failed: {d.get('status_reason') or 'no reason given'}"
    if (
        status in (SandboxStatus.STOPPED, SandboxStatus.STOPPING)
        and d.get("desired_state") != SandboxDesiredState.SANDBOX_DESIRED_RUNNING
    ):
        return f"sandbox {label} is {status}; start() starts it"
    return None


class _SandboxBase:
    """What Sandbox and AsyncSandbox share: the record as last read."""

    def __init__(self, api: Any, dto: Dict[str, Any], keep: bool) -> None:
        self._api = api
        self._dto = dto
        self._keep = keep

    @property
    def id(self) -> str:
        return self._dto["id"]

    @property
    def name(self) -> Optional[str]:
        return self._dto.get("name")

    @property
    def status(self) -> Optional[str]:
        """The status as last read; ``refresh()`` reads it again."""
        return self._dto.get("status")

    @property
    def remote_id(self) -> Optional[str]:
        return self._dto.get("remote_id") or None

    @property
    def info(self) -> Dict[str, Any]:
        """The sandbox record (SandboxDTO) as last read."""
        return self._dto

    def _is_ready(self) -> bool:
        return self.status == SandboxStatus.RUNNING and bool(self.remote_id)

    def _not_ready(self, timeout: float, deadline: float) -> Optional[str]:
        """Why to stop waiting for the sandbox, or None to keep waiting."""
        reason = _stuck(self._dto, str(self.name))
        if reason is None and time.monotonic() >= deadline:
            reason = f"sandbox {self.name} not ready after {timeout}s (status {self.status})"
        return reason

    def __repr__(self) -> str:
        return f"{type(self).__name__}(id={self.id!r}, name={self.name!r}, status={self.status!r})"


# --------------- sync ---------------

class Process:
    """A command running in the background: follow its output, kill it, or wait for it."""

    def __init__(self, api: SandboxesAPI, run_id: str) -> None:
        self._api = api
        #: The run's id.
        self.id = run_id

    def _output(self, after: int) -> List[Any]:
        return _call("reading output", lambda: self._api.exec_output(self.id, after))

    def _run(self) -> Any:
        return _call("reading the run", lambda: self._api.get_exec(self.id))

    def output(self) -> Iterator[OutputChunk]:
        """Its stdout and stderr as written, from the start, until it ends.
        Each call reads from the start again."""
        decoder = _OutputDecoder()
        while True:
            chunks = self._output(decoder.after)
            yield from (out for out in decoder.feed(chunks) if out.text)
            if chunks:
                continue
            if _run_finished(self._run()):
                # Chunks written just before it ended may land after the empty read.
                yield from (out for out in decoder.feed(self._output(decoder.after)) if out.text)
                return
            time.sleep(Sandbox.poll_interval)

    def kill(self) -> None:
        """Kill the command."""
        _call("killing the command", lambda: self._api.kill_exec(self.id))

    def wait(self) -> Result:
        """Wait for it to end and return its whole output."""
        run = self._run()
        while not _run_finished(run):
            time.sleep(Sandbox.poll_interval)
            run = self._run()
        stdout, stderr = self._collect()
        return _make_result(run, stdout, stderr)

    def _collect(self) -> Tuple[str, str]:
        """Its whole kept output, page by page."""
        decoder = _OutputDecoder()
        texts = _Texts()
        while True:
            chunks = self._output(decoder.after)
            if not chunks:
                return texts.joined()
            texts.add(decoder.feed(chunks))


class SandboxFiles:
    """Files on a running sandbox (``sb.files``). Paths are absolute."""

    def __init__(self, sandbox: "Sandbox", api: SandboxesAPI) -> None:
        self._sb = sandbox
        self._api = api

    def read(self, path: str) -> bytes:
        """The file's bytes."""
        self._sb.ready()
        return _call(f"reading {path}", lambda: self._api.read_file(self._sb.id, path))

    def read_text(self, path: str) -> str:
        """The file as UTF-8 text."""
        self._sb.ready()
        return _call(f"reading {path}", lambda: self._api.read_text_file(self._sb.id, path))

    def write(self, path: str, content: Content) -> None:
        """Write the file, making its directory. A str is written as UTF-8."""
        self._sb.ready()
        if len(content) == 0:
            # Storage takes no empty upload: make the empty file on the box.
            self._sb.run(["sh", "-c", _TOUCH, "sh", path]).check()
            return
        _call(f"writing {path}", lambda: self._api.write_file(self._sb.id, path, content))

    def list(self, path: str) -> List[Dict[str, Any]]:
        """The entries of a directory (name, kind, size, mode, modified_at)."""
        self._sb.ready()
        return _call(f"listing {path}", lambda: self._api.list_files(self._sb.id, path).data or [])

    def delete(self, path: str) -> None:
        """Delete a file (not a directory)."""
        self._sb.ready()
        _call(f"deleting {path}", lambda: self._api.delete_file(self._sb.id, path))


def _credential_list(credentials: Sequence[Credential]) -> List[Dict[str, Any]]:
    out = [{"slug": c} if isinstance(c, str) else dict(c) for c in credentials]
    if not out:
        raise SandboxError('add needs a login: a provider slug or {"slug": ..., "mode": ...}')
    return out


class SandboxCredentials:
    """The sandbox's logins, its egress grants (``sb.credentials``).

    The owner adds and revokes them; the box itself can only ask for one
    (``request``). None of these wait for the sandbox to run.
    """

    def __init__(self, sandbox: "Sandbox", api: SandboxesAPI) -> None:
        self._sb = sandbox
        self._api = api

    def list(self) -> List[Dict[str, Any]]:
        """Every grant: provider, mode, state; an asked one carries ``interrupt_id``."""
        return _call("listing logins", lambda: self._api.list_grants(self._sb.id).data or [])

    def add(self, *credentials: Credential) -> List[Dict[str, Any]]:
        """Add logins, in the shape create takes: a provider slug, or
        ``{"slug": ..., "mode": "ask"}`` (given on first use, once approved).
        A running box gets them without a restart. Owner only."""
        creds = _credential_list(credentials)
        return _call("adding logins", lambda: self._api.add_grants(self._sb.id, creds).data or [])  # type: ignore[arg-type]

    def revoke(self, provider: str) -> Dict[str, Any]:
        """Take a provider's login away from the sandbox. Owner only."""
        return _call(f"revoking {provider}", lambda: self._api.revoke_grant(self._sb.id, provider).data)

    def request(self, provider: str) -> Dict[str, Any]:
        """Ask the owner for a provider's login. Works only with the sandbox's
        own token (inside the box); it never grants. The answer is asked (with
        ``interrupt_id``) while the owner decides, allowed if the box has it."""
        return _call(f"requesting {provider}", lambda: self._api.request_grant(self._sb.id, provider).data)


class SandboxDesktop:
    """The sandbox's desktop (``sb.desktop``): see it and drive it.

    Coordinates are pixels of the screenshot: the screen scaled so its long
    side is at most 1280, or ``max_side``; pass the same ``max_side`` on every
    call. A desktop sandbox's desktop starts on the first action; a paused
    sandbox is resumed. Each call returns a DesktopResult: ``screen`` and
    ``image`` sizes, ``cursor``, and ``screenshot`` (its JPEG base64 in
    ``data``) when one was taken; ``image_bytes`` decodes it.
    """

    def __init__(self, sandbox: "Sandbox", api: SandboxesAPI) -> None:
        self._sb = sandbox
        self._api = api

    def act(self, action: Optional[DesktopAction] = None, **fields: Any) -> Dict[str, Any]:
        """Do one action: ``act(kind="click", x=640, y=360)``, or a DesktopAction
        dict. ``screenshot=True`` also returns the screen after it."""
        body = _desktop_action(action, fields)
        return _call(f"desktop {body.get('kind')}", lambda: self._api.desktop_act(self._sb.id, body).data)

    def screenshot(self, *, region: Optional[Dict[str, int]] = None, max_side: Optional[int] = None) -> Dict[str, Any]:
        """Take a screenshot, of ``region`` (x, y, w, h in screenshot pixels) when set."""
        return self.act(kind="screenshot", region=region, max_side=max_side)


def _desktop_action(action: Optional[DesktopAction], fields: Dict[str, Any]) -> Dict[str, Any]:
    body: Dict[str, Any] = dict(action or {})
    body.update({k: v for k, v in fields.items() if v is not None})
    if not body.get("kind"):
        raise SandboxError("a desktop action needs a kind: screenshot, move, click, down, up, drag, scroll, type or key")
    return body


def image_bytes(result: Dict[str, Any]) -> Optional[bytes]:
    """The screenshot a desktop action returned, as JPEG bytes; None without one."""
    shot = (result or {}).get("screenshot") or {}
    data = shot.get("data")
    return base64.b64decode(data) if data else None


class Sandbox(_SandboxBase):
    """A sandbox: a box on our engines you run commands on.

    Make one with ``Sandbox.create``, find one with ``Sandbox.get`` or
    ``Sandbox.list``. Without a client these use INFERENCE_API_KEY (and
    INFERENCE_API_BASE_URL if set). ``with`` stops it on exit unless it was
    created with ``keep=True``.
    """

    #: How often status and output are polled, in seconds.
    poll_interval = 1.0

    _api: SandboxesAPI

    def __init__(self, api: SandboxesAPI, dto: Dict[str, Any], keep: bool = False) -> None:
        super().__init__(api, dto, keep)
        #: Files on the sandbox.
        self.files = SandboxFiles(self, api)
        #: The sandbox's logins: list, add, revoke, request.
        self.credentials = SandboxCredentials(self, api)
        #: The sandbox's desktop: screenshot, act.
        self.desktop = SandboxDesktop(self, api)

    @classmethod
    def create(
        cls,
        name: Optional[str] = None,
        *,
        vcpus: Optional[int] = None,
        memory_mib: Optional[int] = None,
        disk_mib: Optional[int] = None,
        gpu: Optional[GPURequest] = None,
        desktop: bool = False,
        keep: bool = False,
        wait: bool = True,
        timeout: float = READY_TIMEOUT,
        client: Optional[SandboxClient] = None,
        **fields: Any,
    ) -> "Sandbox":
        """Create a sandbox and wait until commands can run on it.

        Args:
            name: Its name; ``sandbox-<random>`` when left out.
            vcpus, memory_mib, disk_mib: Its sizes; left out take the defaults.
            gpu: Whole GPUs passed through: a count of nvidia GPUs, or
                ``{"count": ..., "vram": ..., "type": ...}`` as an app asks for
                its own (vram in bytes, 0 any; type "nvidia" or "any"), as a
                mapping or an object. A GPU sandbox boots the GPU image (the
                desktop with the NVIDIA userspace and Blender) and cannot pause.
            desktop: Boot the desktop image (Xfce, Chromium, noVNC on port 6080).
            keep: Leave it running when ``with`` exits.
            wait: Wait until it runs and has its remote (default).
            timeout: Seconds to wait for it to be ready.
            client: An ``Inference`` client or its ``sandboxes``; default from the environment.
            **fields: Any other CreateSandboxRequest field (idle_timeout_seconds,
                credentials, infra, from_snapshot_id, api_scopes).
        """
        api = _sandboxes_of(client)
        sizes = {"vcpus": vcpus, "memory_mib": memory_mib, "disk_mib": disk_mib}
        req = _create_request(name, {**sizes, **fields}, gpu, desktop)
        dto = _call("creating the sandbox", lambda: api.create(req).data)
        sb = cls(api, dto, keep)
        if wait:
            try:
                sb.ready(timeout)
            except Exception:
                if not keep:
                    try:
                        sb.stop()
                    except Exception:
                        pass
                raise
        return sb

    @classmethod
    def get(cls, ref: str, *, client: Optional[SandboxClient] = None) -> "Sandbox":
        """A sandbox by its id, its remote id or its name. It is not started or waited for."""
        api = _sandboxes_of(client)
        try:
            return cls(api, api.get(ref).data)
        except APIError as err:
            if err.status_code not in (404, 400):
                raise _wrap(err, f"getting sandbox {ref}") from err
        for field_name in ("name", "remote_id"):
            try:
                page = api.list(_list_request(field_name, ref)).data or {}
            except Exception as err:
                if field_name == "remote_id":
                    break  # a list that cannot filter by remote: ref is no remote id it knows
                raise _wrap(err, f"finding sandbox {ref}") from err
            hit = _pick(field_name, ref, page.get("items") or [])
            if hit is not None:
                return cls(api, hit)
        raise _not_found(ref)

    @classmethod
    def list(
        cls, params: Optional[Dict[str, Any]] = None, *, client: Optional[SandboxClient] = None
    ) -> List["Sandbox"]:
        """Your sandboxes, every page."""
        api = _sandboxes_of(client)
        base = dict(params or {})
        out: List[Sandbox] = []
        cursor = base.get("cursor", "")
        while True:
            req: Any = {**base, "cursor": cursor}
            page = _call("listing sandboxes", lambda: api.list(req).data or {})
            out.extend(cls(api, dto) for dto in page.get("items") or [])
            nxt = page.get("next_cursor")
            if not page.get("has_next") or not nxt or nxt == cursor:
                return out
            cursor = nxt

    def refresh(self) -> "Sandbox":
        """Read the sandbox again."""
        self._dto = _call(f"reading sandbox {self.id}", lambda: self._api.get(self.id).data)
        return self

    def ready(self, timeout: float = READY_TIMEOUT) -> "Sandbox":
        """Wait until the sandbox runs and has its remote. Returns at once when
        the last read says so; run waits on its own."""
        if self._is_ready():
            return self
        return self._await_ready(timeout, refreshed=False)

    def _await_ready(self, timeout: float, *, refreshed: bool) -> "Sandbox":
        """Poll until ready; ``refreshed`` skips the first read (the record was just read)."""
        deadline = time.monotonic() + timeout
        while True:
            if not refreshed:
                self.refresh()
            refreshed = False
            if self._is_ready():
                return self
            reason = self._not_ready(timeout, deadline)
            if reason:
                raise SandboxError(reason)
            time.sleep(Sandbox.poll_interval)

    @overload
    def run(
        self, command: Command, *, cwd: Optional[str] = ..., env: Optional[Env] = ...,
        timeout: Optional[float] = ..., stdin: Optional[Union[str, bytes]] = ...,
        background: Literal[False] = ...,
    ) -> Result: ...

    @overload
    def run(
        self, command: Command, *, cwd: Optional[str] = ..., env: Optional[Env] = ...,
        timeout: Optional[float] = ..., stdin: Optional[Union[str, bytes]] = ...,
        background: Literal[True],
    ) -> Process: ...

    def run(
        self,
        command: Command,
        *,
        cwd: Optional[str] = None,
        env: Optional[Env] = None,
        timeout: Optional[float] = None,
        stdin: Optional[Union[str, bytes]] = None,
        background: bool = False,
    ) -> Union[Result, Process]:
        """Run a command and wait for it.

        Args:
            command: A string runs through ``sh -c``; a list runs as given.
            cwd: Working directory on the sandbox.
            env: Environment variables (a dict, or KEY=VALUE entries).
            timeout: Kill the command after this many seconds.
            stdin: Written to the command's standard input, which is then closed.
            background: Return a ``Process`` at once instead of waiting.
        """
        kw = _exec_kwargs(command, cwd, env, timeout, stdin)
        run = self._dispatch(lambda: self._api.start_exec(self.id, **kw))
        if background:
            return Process(self._api, run["id"])
        deadline = time.monotonic() + _RUN_WAIT
        done = _call("running the command", lambda: self._api._finish(run, deadline, False))
        if done["done"]:
            return _make_result(done["run"], done["stdout"], done["stderr"])
        return Process(self._api, run["id"]).wait()

    def _dispatch(self, fn: Callable[[], T]) -> T:
        """Dispatch, waiting for the sandbox first and again while its remote connects."""
        self.ready()
        deadline = time.monotonic() + READY_TIMEOUT
        while True:
            self._api._remember_remote(self.id, self.remote_id or "")
            try:
                return fn()
            except Exception as err:
                # 409: the remote is not connected yet (a box just started) or went away.
                retry = isinstance(err, APIError) and err.status_code == 409
                if not retry or time.monotonic() >= deadline:
                    _reraise(err, "running the command")
            time.sleep(Sandbox.poll_interval)
            self.refresh()
            self._await_ready(READY_TIMEOUT, refreshed=True)

    def start(self, *, wait: bool = True, timeout: float = READY_TIMEOUT) -> "Sandbox":
        """Start a stopped sandbox and wait until it is ready (``wait=False`` returns at once)."""
        self._dto = _call(f"starting sandbox {self.id}", lambda: self._api.start(self.id).data)
        if wait:
            self.ready(timeout)
        return self

    def stop(self, force: bool = False, keep_disk: Optional[bool] = None) -> "Sandbox":
        """Stop the sandbox. The record stays; ``start()`` runs it again.

        Running commands finish first, for up to 2 minutes; ``force=True``
        stops it at once, ending them. ``keep_disk`` sets whether this and later
        stops keep the disk (left out, the sandbox's setting holds).
        """
        self._dto = _call(f"stopping sandbox {self.id}", lambda: self._api.stop(self.id, force=force, keep_disk=keep_disk).data)
        return self

    def delete(self) -> None:
        """Stop the sandbox and remove it."""
        _call(f"deleting sandbox {self.id}", lambda: self._api.delete(self.id))
        self._keep = True  # nothing left to stop on exit

    def __enter__(self) -> "Sandbox":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._keep:
            return
        try:
            self.stop()
        except Exception:
            # The body's error is the one to see.
            if exc_type is None:
                raise


# --------------- async ---------------

class AsyncProcess:
    """A command running in the background (``await sb.run(..., background=True)``)."""

    def __init__(self, api: AsyncSandboxesAPI, run_id: str) -> None:
        self._api = api
        self.id = run_id

    async def _output(self, after: int) -> List[Any]:
        return await _acall("reading output", self._api.exec_output(self.id, after))

    async def _run(self) -> Any:
        return await _acall("reading the run", self._api.get_exec(self.id))

    async def output(self) -> AsyncIterator[OutputChunk]:
        """See Process.output."""
        decoder = _OutputDecoder()
        while True:
            chunks = await self._output(decoder.after)
            for out in decoder.feed(chunks):
                if out.text:
                    yield out
            if chunks:
                continue
            if _run_finished(await self._run()):
                for out in decoder.feed(await self._output(decoder.after)):
                    if out.text:
                        yield out
                return
            await asyncio.sleep(AsyncSandbox.poll_interval)

    async def kill(self) -> None:
        """Kill the command."""
        await _acall("killing the command", self._api.kill_exec(self.id))

    async def wait(self) -> Result:
        """Wait for it to end and return its whole output."""
        run = await self._run()
        while not _run_finished(run):
            await asyncio.sleep(AsyncSandbox.poll_interval)
            run = await self._run()
        stdout, stderr = await self._collect()
        return _make_result(run, stdout, stderr)

    async def _collect(self) -> Tuple[str, str]:
        """See Process._collect."""
        decoder = _OutputDecoder()
        texts = _Texts()
        while True:
            chunks = await self._output(decoder.after)
            if not chunks:
                return texts.joined()
            texts.add(decoder.feed(chunks))


class AsyncSandboxFiles:
    """Files on a running sandbox (``sb.files``). Paths are absolute."""

    def __init__(self, sandbox: "AsyncSandbox", api: AsyncSandboxesAPI) -> None:
        self._sb = sandbox
        self._api = api

    async def read(self, path: str) -> bytes:
        await self._sb.ready()
        return await _acall(f"reading {path}", self._api.read_file(self._sb.id, path))

    async def read_text(self, path: str) -> str:
        await self._sb.ready()
        return await _acall(f"reading {path}", self._api.read_text_file(self._sb.id, path))

    async def write(self, path: str, content: Content) -> None:
        await self._sb.ready()
        if len(content) == 0:
            (await self._sb.run(["sh", "-c", _TOUCH, "sh", path])).check()
            return
        await _acall(f"writing {path}", self._api.write_file(self._sb.id, path, content))

    async def list(self, path: str) -> List[Dict[str, Any]]:
        await self._sb.ready()
        res = await _acall(f"listing {path}", self._api.list_files(self._sb.id, path))
        return res.data or []

    async def delete(self, path: str) -> None:
        await self._sb.ready()
        await _acall(f"deleting {path}", self._api.delete_file(self._sb.id, path))


class AsyncSandboxCredentials:
    """See SandboxCredentials."""

    def __init__(self, sandbox: "AsyncSandbox", api: AsyncSandboxesAPI) -> None:
        self._sb = sandbox
        self._api = api

    async def list(self) -> List[Dict[str, Any]]:
        res = await _acall("listing logins", self._api.list_grants(self._sb.id))
        return res.data or []

    async def add(self, *credentials: Credential) -> List[Dict[str, Any]]:
        creds = _credential_list(credentials)
        res = await _acall("adding logins", self._api.add_grants(self._sb.id, creds))  # type: ignore[arg-type]
        return res.data or []

    async def revoke(self, provider: str) -> Dict[str, Any]:
        res = await _acall(f"revoking {provider}", self._api.revoke_grant(self._sb.id, provider))
        return res.data

    async def request(self, provider: str) -> Dict[str, Any]:
        res = await _acall(f"requesting {provider}", self._api.request_grant(self._sb.id, provider))
        return res.data


class AsyncSandboxDesktop:
    """Async ``SandboxDesktop``."""

    def __init__(self, sandbox: "AsyncSandbox", api: AsyncSandboxesAPI) -> None:
        self._sb = sandbox
        self._api = api

    async def act(self, action: Optional[DesktopAction] = None, **fields: Any) -> Dict[str, Any]:
        body = _desktop_action(action, fields)
        res = await _acall(f"desktop {body.get('kind')}", self._api.desktop_act(self._sb.id, body))
        return res.data

    async def screenshot(self, *, region: Optional[Dict[str, int]] = None, max_side: Optional[int] = None) -> Dict[str, Any]:
        return await self.act(kind="screenshot", region=region, max_side=max_side)


class AsyncSandbox(_SandboxBase):
    """Async ``Sandbox``: ``async with await AsyncSandbox.create(...) as sb``."""

    poll_interval = 1.0

    _api: AsyncSandboxesAPI

    def __init__(self, api: AsyncSandboxesAPI, dto: Dict[str, Any], keep: bool = False) -> None:
        super().__init__(api, dto, keep)
        self.files = AsyncSandboxFiles(self, api)
        self.credentials = AsyncSandboxCredentials(self, api)
        self.desktop = AsyncSandboxDesktop(self, api)

    @classmethod
    async def create(
        cls,
        name: Optional[str] = None,
        *,
        vcpus: Optional[int] = None,
        memory_mib: Optional[int] = None,
        disk_mib: Optional[int] = None,
        gpu: Optional[GPURequest] = None,
        desktop: bool = False,
        keep: bool = False,
        wait: bool = True,
        timeout: float = READY_TIMEOUT,
        client: Optional[AsyncSandboxClient] = None,
        **fields: Any,
    ) -> "AsyncSandbox":
        """See Sandbox.create."""
        api = _async_sandboxes_of(client)
        sizes = {"vcpus": vcpus, "memory_mib": memory_mib, "disk_mib": disk_mib}
        req = _create_request(name, {**sizes, **fields}, gpu, desktop)
        res = await _acall("creating the sandbox", api.create(req))
        sb = cls(api, res.data, keep)
        if wait:
            try:
                await sb.ready(timeout)
            except Exception:
                if not keep:
                    try:
                        await sb.stop()
                    except Exception:
                        pass
                raise
        return sb

    @classmethod
    async def get(
        cls, ref: str, *, client: Optional[AsyncSandboxClient] = None
    ) -> "AsyncSandbox":
        """See Sandbox.get."""
        api = _async_sandboxes_of(client)
        try:
            return cls(api, (await api.get(ref)).data)
        except APIError as err:
            if err.status_code not in (404, 400):
                raise _wrap(err, f"getting sandbox {ref}") from err
        for field_name in ("name", "remote_id"):
            try:
                res = await api.list(_list_request(field_name, ref))
            except Exception as err:
                if field_name == "remote_id":
                    break
                raise _wrap(err, f"finding sandbox {ref}") from err
            hit = _pick(field_name, ref, (res.data or {}).get("items") or [])
            if hit is not None:
                return cls(api, hit)
        raise _not_found(ref)

    @classmethod
    async def list(
        cls,
        params: Optional[Dict[str, Any]] = None,
        *,
        client: Optional[AsyncSandboxClient] = None,
    ) -> List["AsyncSandbox"]:
        """See Sandbox.list."""
        api = _async_sandboxes_of(client)
        base = dict(params or {})
        out: List[AsyncSandbox] = []
        cursor = base.get("cursor", "")
        while True:
            req: Any = {**base, "cursor": cursor}
            res = await _acall("listing sandboxes", api.list(req))
            page = res.data or {}
            out.extend(cls(api, dto) for dto in page.get("items") or [])
            nxt = page.get("next_cursor")
            if not page.get("has_next") or not nxt or nxt == cursor:
                return out
            cursor = nxt

    async def refresh(self) -> "AsyncSandbox":
        """See Sandbox.refresh."""
        res = await _acall(f"reading sandbox {self.id}", self._api.get(self.id))
        self._dto = res.data
        return self

    async def ready(self, timeout: float = READY_TIMEOUT) -> "AsyncSandbox":
        """See Sandbox.ready."""
        if self._is_ready():
            return self
        return await self._await_ready(timeout, refreshed=False)

    async def _await_ready(self, timeout: float, *, refreshed: bool) -> "AsyncSandbox":
        """See Sandbox._await_ready."""
        deadline = time.monotonic() + timeout
        while True:
            if not refreshed:
                await self.refresh()
            refreshed = False
            if self._is_ready():
                return self
            reason = self._not_ready(timeout, deadline)
            if reason:
                raise SandboxError(reason)
            await asyncio.sleep(AsyncSandbox.poll_interval)

    @overload
    async def run(
        self, command: Command, *, cwd: Optional[str] = ..., env: Optional[Env] = ...,
        timeout: Optional[float] = ..., stdin: Optional[Union[str, bytes]] = ...,
        background: Literal[False] = ...,
    ) -> Result: ...

    @overload
    async def run(
        self, command: Command, *, cwd: Optional[str] = ..., env: Optional[Env] = ...,
        timeout: Optional[float] = ..., stdin: Optional[Union[str, bytes]] = ...,
        background: Literal[True],
    ) -> AsyncProcess: ...

    async def run(
        self,
        command: Command,
        *,
        cwd: Optional[str] = None,
        env: Optional[Env] = None,
        timeout: Optional[float] = None,
        stdin: Optional[Union[str, bytes]] = None,
        background: bool = False,
    ) -> Union[Result, AsyncProcess]:
        """See Sandbox.run; ``background`` returns an ``AsyncProcess``."""
        kw = _exec_kwargs(command, cwd, env, timeout, stdin)
        run = await self._dispatch(lambda: self._api.start_exec(self.id, **kw))
        if background:
            return AsyncProcess(self._api, run["id"])
        deadline = time.monotonic() + _RUN_WAIT
        done = await _acall("running the command", self._api._finish(run, deadline, False))
        if done["done"]:
            return _make_result(done["run"], done["stdout"], done["stderr"])
        return await AsyncProcess(self._api, run["id"]).wait()

    async def _dispatch(self, fn: Callable[[], Awaitable[T]]) -> T:
        await self.ready()
        deadline = time.monotonic() + READY_TIMEOUT
        while True:
            self._api._remember_remote(self.id, self.remote_id or "")
            try:
                return await fn()
            except Exception as err:
                retry = isinstance(err, APIError) and err.status_code == 409
                if not retry or time.monotonic() >= deadline:
                    _reraise(err, "running the command")
            await asyncio.sleep(AsyncSandbox.poll_interval)
            await self.refresh()
            await self._await_ready(READY_TIMEOUT, refreshed=True)

    async def start(self, *, wait: bool = True, timeout: float = READY_TIMEOUT) -> "AsyncSandbox":
        res = await _acall(f"starting sandbox {self.id}", self._api.start(self.id))
        self._dto = res.data
        if wait:
            await self.ready(timeout)
        return self

    async def stop(self, force: bool = False, keep_disk: Optional[bool] = None) -> "AsyncSandbox":
        res = await _acall(f"stopping sandbox {self.id}", self._api.stop(self.id, force=force, keep_disk=keep_disk))
        self._dto = res.data
        return self

    async def delete(self) -> None:
        await _acall(f"deleting sandbox {self.id}", self._api.delete(self.id))
        self._keep = True

    async def __aenter__(self) -> "AsyncSandbox":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        if self._keep:
            return
        try:
            await self.stop()
        except Exception:
            if exc_type is None:
                raise
