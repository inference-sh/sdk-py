"""Sandboxes API - namespaced sandbox operations, by id.

A sandbox is a box on one of our engines that runs belt and connects back as
a remote. The owner sets what it should be (running, stopped, deleted);
start, stop and delete answer at once and the status follows.

``inferencesh.Sandbox`` is the handle built on this layer.
"""

from __future__ import annotations

import asyncio
import base64
import os
import time
from typing import Any, Dict, List, Literal, Optional, TypeVar, Union, TYPE_CHECKING
from typing import TypedDict
from urllib.parse import quote

from ..models.errors import APIError
from ..models.response import Response
from ..types import (
    AddSandboxGrantsRequest,
    CreateSandboxRequest,
    UpdateSandboxRequest,
    CursorListRequest,
    DesktopAction,
    SandboxCredential,
    SandboxDTO,
    SandboxFileTransferDTO,
    SandboxGrantRequestBody,
    SandboxStatus,
)

if TYPE_CHECKING:
    from ..client import Inference, AsyncInference
    from .files import FilesAPI, AsyncFilesAPI

T = TypeVar("T")


def _stop_body(force: bool, keep_disk: Optional[bool]) -> Optional[Dict[str, Any]]:
    """The stop body: none for a plain (draining) stop; "force" to stop at
    once, "keep_disk" when given to set whether this and later stops keep the disk."""
    body: Dict[str, Any] = {}
    if force:
        body["force"] = True
    if keep_disk is not None:
        body["keep_disk"] = keep_disk
    return body or None


# TODO(models): use the generated types once the models release carries them
# (go/models has ExecRunDTO; the SDK output does not yet).

class SandboxExecRun(TypedDict, total=False):
    """One command run on a remote (the API's ExecRunDTO, the fields read here)."""

    id: str
    status: Literal["queued", "pending", "running", "exited", "killed", "denied"]
    exit_code: Optional[int]
    timed_out: bool
    error: Optional[str]
    # The seq of the last output chunk kept.
    last_seq: int
    # The run printed more than its output budget; the chunks past it were not kept.
    output_truncated: bool


class SandboxExecOutput(TypedDict, total=False):
    """One chunk of a run's output (the API's ExecRunOutputDTO)."""

    id: str
    exec_run_id: str
    # Chunks are numbered from 1, in the order the command wrote them.
    seq: int
    stream: Literal["stdout", "stderr"]
    # The bytes, base64.
    data: str
    created_at: str


class SandboxExecResult(TypedDict):
    """The result of ``exec``: the run, and the last MiB of each stream.

    ``done`` is False when the command was still running when the wait ran
    out; it keeps running, and stdout and stderr are its output so far. It is
    read from ``run["status"]``.
    """

    run: SandboxExecRun
    done: bool
    stdout: str
    stderr: str


class SandboxError(RuntimeError):
    """Any failure of the sandbox handle (``Sandbox``), and the checks of this
    API (not running, no remote yet). This API's HTTP refusals stay
    ``APIError``; the handle wraps them, keeping it as ``__cause__``.

    Attributes:
        status_code: The HTTP status, when the API refused the call.
    """

    def __init__(self, message: str, *, status_code: Optional[int] = None) -> None:
        super().__init__(message)
        self.status_code = status_code


#: A run's statuses once it has finished.
EXEC_RUN_FINISHED = frozenset({"exited", "killed", "denied"})

#: How much of each stream ``exec`` returns: the last MiB, cut on a character boundary.
EXEC_OUTPUT_MAX = 1 << 20

#: The most chunks one ``exec_output`` call answers; a shorter page is the last.
EXEC_OUTPUT_PAGE = 2000

# Following a run: the first poll after this many seconds, each next one
# twice as late, up to _POLL_MAX.
_POLL_FIRST = 0.25
_POLL_MAX = 2.0

# How long an import or export may take, end to end: the box's command ends
# itself well before. Also the request timeout of the import and export
# calls, which an older API answers only once the bytes have moved, and of
# the download.
_TRANSFER_TIMEOUT = 15 * 60


def _q(value: str) -> str:
    return quote(value, safe="")


def _files_path(sandbox_id: str) -> str:
    return f"/sandboxes/{_q(sandbox_id)}/files"


def _grants_path(sandbox_id: str) -> str:
    return f"/sandboxes/{_q(sandbox_id)}/grants"


def _check_wait(wait: Any) -> float:
    if isinstance(wait, bool) or not isinstance(wait, (int, float)) or not wait > 0:
        raise ValueError(f"wait_seconds is seconds above 0, not {wait!r}")
    return float(wait)


def _poll_delays():
    """Seconds to sleep before each next read of a run: backing off to _POLL_MAX."""
    delay = _POLL_FIRST
    while True:
        yield delay
        delay = min(delay * 2, _POLL_MAX)


def _next_delay(delays: Any, deadline: Optional[float]) -> Optional[float]:
    """The next sleep, cut to the deadline; None once it has passed."""
    delay = next(delays)
    if deadline is None:
        return delay
    left = deadline - time.monotonic()
    return min(delay, left) if left > 0 else None


class _Tails:
    """The last EXEC_OUTPUT_MAX bytes of each stream, fed page by page."""

    def __init__(self) -> None:
        self._bufs: Dict[str, bytearray] = {"stdout": bytearray(), "stderr": bytearray()}
        #: The seq of the last chunk fed; the next page is read after it.
        self.after = 0

    def feed(self, chunks: List[Any]) -> None:
        # A few bytes past the tail, so text() can tell where its cut lands.
        keep = EXEC_OUTPUT_MAX + 3
        for c in chunks:
            self.after = max(self.after, c.get("seq", 0))
            buf = self._bufs.setdefault(c.get("stream", "stdout"), bytearray())
            buf += base64.b64decode(c.get("data") or "")
            if len(buf) > keep:
                del buf[: len(buf) - keep]

    def text(self, stream: str) -> str:
        buf = bytes(self._bufs.get(stream, b""))
        if len(buf) > EXEC_OUTPUT_MAX:
            buf = buf[len(buf) - EXEC_OUTPUT_MAX:]
            # Drop the continuation bytes of a character cut at the start.
            start = 0
            while start < min(len(buf), 3) and buf[start] & 0xC0 == 0x80:
                start += 1
            buf = buf[start:]
        return buf.decode("utf-8", errors="replace")


def _last_page(page: List[Any]) -> bool:
    return len(page) < EXEC_OUTPUT_PAGE


def _exec_body(
    command: str,
    args: Optional[List[str]],
    cwd: Optional[str],
    env: Optional[List[str]],
    timeout_ms: Optional[int],
    stdin: Optional[str] = None,
) -> Dict[str, Any]:
    body = {
        "command": command,
        "args": args,
        "cwd": cwd,
        "env": env,
        "timeout_ms": timeout_ms,
        "stdin": stdin,
    }
    return {k: v for k, v in body.items() if v is not None}


def _run_finished(run: Any) -> bool:
    return run.get("status") in EXEC_RUN_FINISHED


def _exec_result(run: SandboxExecRun, tails: Optional[_Tails]) -> SandboxExecResult:
    return {
        "run": run,
        "done": _run_finished(run),
        "stdout": tails.text("stdout") if tails else "",
        "stderr": tails.text("stderr") if tails else "",
    }


def _run_ok(run: Any) -> bool:
    return run.get("status") == "exited" and run.get("exit_code") == 0


def _transfer_run(t: Any, what: str, path: str) -> Optional[SandboxExecRun]:
    """The run moving a transfer's bytes, or None when the answer is the
    finished transfer: an export of an empty file, or an API that answers
    only once the bytes have moved. A finished one carries its file."""
    if not isinstance(t, dict):
        raise SandboxError(f"the {what} of {path} answered no transfer")
    run = t.get("run")
    if run:
        return run
    if not t.get("file"):
        # An older API's failure past its 200: a problem body.
        detail = t.get("detail") or t.get("title")
        tail = f": {detail}" if isinstance(detail, str) and detail else ""
        raise SandboxError(f"the {what} of {path} answered no file{tail}")
    return None


def _unfinished_transfer(what: str, path: str, run: Any) -> SandboxError:
    return SandboxError(
        f"the {what} of {path} is still {run.get('status')} after {_TRANSFER_TIMEOUT}s"
        f" (run {run.get('id')})"
    )


def _failed_transfer(what: str, path: str, run: Any, stderr: str) -> SandboxError:
    status = run.get("status")
    how = f"exited with code {run.get('exit_code')}" if status == "exited" else f"was {status}"
    reason = stderr.strip()
    tail = f": {reason}" if reason else ""
    return SandboxError(f"the {what} of {path} failed: its run {how}{tail}")


def _settled(t: SandboxFileTransferDTO, run: Optional[SandboxExecRun]) -> SandboxFileTransferDTO:
    return {**t, "run": run} if run is not None else t  # type: ignore[typeddict-unknown-key]


def _remote_gone(err: Exception) -> bool:
    return isinstance(err, APIError) and err.status_code in (404, 409)


def _running_remote(sandbox_id: str, sandbox: SandboxDTO) -> str:
    status = sandbox.get("status")
    if status != SandboxStatus.RUNNING:
        raise SandboxError(f"sandbox {sandbox_id} is {status}, not running; start it first")
    remote_id = sandbox.get("remote_id")
    if not remote_id:
        raise SandboxError(f"sandbox {sandbox_id} has no remote yet; wait until it is running")
    return remote_id


def _upload_name(path: str) -> str:
    return os.path.basename(path) or "file"


def _content_bytes(path: str, content: Union[bytes, bytearray, memoryview, str]) -> bytes:
    data = content.encode("utf-8") if isinstance(content, str) else bytes(content)
    if not data:
        raise ValueError(f"{path}: an empty file is not uploaded; make it with exec('touch')")
    return data


def _require_files(files: Optional[T], method: str, cls_name: str) -> T:
    # Without it the storage copy could not be made or deleted after.
    if files is None:
        raise SandboxError(
            f"{method} needs the files API: use the client's sandboxes, not a bare {cls_name}"
        )
    return files


def _transfer_file_id(t: SandboxFileTransferDTO) -> Optional[str]:
    """The id of the storage copy a transfer made."""
    return (t.get("file") or {}).get("id")


def _download_url(t: SandboxFileTransferDTO, path: str) -> str:
    url = t.get("download_url")
    if not url:
        raise SandboxError(f"the export of {path} returned no download URL")
    return url


def _discard(files: "FilesAPI", file_id: Optional[str]) -> None:
    """Delete a storage copy, best effort."""
    if file_id:
        try:
            files.delete(file_id)
        except Exception:
            pass


async def _adiscard(files: "AsyncFilesAPI", file_id: Optional[str]) -> None:
    """See _discard."""
    if file_id:
        try:
            await files.delete(file_id)
        except Exception:
            pass


def _download(url: str, path: str) -> bytes:
    from ..client import _require_requests

    resp = _require_requests().get(url, timeout=_TRANSFER_TIMEOUT)
    if not resp.ok:
        raise SandboxError(f"downloading {path} from storage: HTTP {resp.status_code}")
    return resp.content


class SandboxesAPI:
    """Synchronous Sandboxes API.

    Example:
        ```python
        client = inference(api_key="...")

        sb = client.sandboxes.create({"name": "dev", "vcpus": 2}).data
        res = client.sandboxes.exec(sb["id"], "uname", args=["-a"])
        print(res["stdout"])
        client.sandboxes.write_file(sb["id"], "/work/a.txt", "hello")
        client.sandboxes.stop(sb["id"])
        ```
    """

    def __init__(self, client: "Inference", files: Optional["FilesAPI"] = None) -> None:
        self._client = client
        # files uploads and deletes the storage copy write_file and read_file move bytes through.
        self._files = files
        # Each sandbox's remote id, as exec last found it.
        self._remote_ids: Dict[str, str] = {}

    def list(self, params: Optional[CursorListRequest] = None) -> Response:
        """List the caller's sandboxes with cursor-based pagination.

        Returns:
            Response wrapping a CursorListResponse of SandboxDTO
        """
        return self._client._request("post", "/sandboxes/list", data=params)  # type: ignore

    def get(self, sandbox_id: str) -> Response:
        """Get a sandbox by ID (Response wrapping a SandboxDTO)."""
        return self._client._request("get", f"/sandboxes/{sandbox_id}")

    def create(self, data: CreateSandboxRequest) -> Response:
        """Create a sandbox. Sizes left out take the defaults; it starts on its own."""
        return self._client._request("post", "/sandboxes", data=data)  # type: ignore[arg-type]

    def update(self, sandbox_id: str, data: UpdateSandboxRequest) -> Response:
        """Change a sandbox's settings (PATCH): the fields given change, the rest
        stay. ``keep_disk=False`` on a stopped sandbox drops the disk it keeps."""
        return self._client._request("patch", f"/sandboxes/{sandbox_id}", data=data)  # type: ignore[arg-type]

    def start(self, sandbox_id: str) -> Response:
        """Start a stopped sandbox. It boots on its kept disk if it has one, else
        a new one from the image; its remote is the same."""
        return self._client._request("post", f"/sandboxes/{sandbox_id}/start")

    def stop(self, sandbox_id: str, force: bool = False, keep_disk: Optional[bool] = None) -> Response:
        """Stop a sandbox. The record and its remote stay.

        A plain stop lets running commands finish, for up to 2 minutes, and
        refuses new ones meanwhile. ``force=True`` stops it at once, ending them.
        ``keep_disk`` sets whether this and later stops keep the disk (left out,
        the sandbox's setting holds).
        """
        self._remote_ids.pop(sandbox_id, None)
        return self._client._request("post", f"/sandboxes/{sandbox_id}/stop", data=_stop_body(force, keep_disk))

    def delete(self, sandbox_id: str) -> Response:
        """Stop a sandbox, then remove the record and its remote."""
        self._remote_ids.pop(sandbox_id, None)
        return self._client._request("delete", f"/sandboxes/{sandbox_id}")

    def exec(
        self,
        sandbox_id: str,
        command: str,
        *,
        args: Optional[List[str]] = None,
        cwd: Optional[str] = None,
        env: Optional[List[str]] = None,
        timeout_ms: Optional[int] = None,
        stdin: Optional[str] = None,
        wait_seconds: int = 60,
    ) -> SandboxExecResult:
        """Run a command on a running sandbox and wait for it.

        The command runs as given, not through a shell. It is started, then
        followed (``get_exec``, ``exec_output``) until it ends or
        ``wait_seconds`` pass.

        Args:
            sandbox_id: The sandbox
            command: The program to run
            args: Its arguments
            cwd: The directory to run it in
            env: KEY=VALUE entries
            timeout_ms: Kill the command after this long
            stdin: Written to the command's standard input, which is then closed
            wait_seconds: How long to wait for it to finish, in seconds (default 60)

        Returns:
            The run with the last MiB of stdout and stderr; ``done`` is False
            when it is still running.
        """
        deadline = time.monotonic() + _check_wait(wait_seconds)
        body = _exec_body(command, args, cwd, env, timeout_ms, stdin)
        return self._finish(self._dispatch(sandbox_id, body).data, deadline)

    def start_exec(
        self,
        sandbox_id: str,
        command: str,
        *,
        args: Optional[List[str]] = None,
        cwd: Optional[str] = None,
        env: Optional[List[str]] = None,
        timeout_ms: Optional[int] = None,
        stdin: Optional[str] = None,
    ) -> SandboxExecRun:
        """Start a command on a running sandbox and return its run at once.
        Follow it with ``get_exec`` and ``exec_output``; end it with ``kill_exec``."""
        body = _exec_body(command, args, cwd, env, timeout_ms, stdin)
        return self._dispatch(sandbox_id, body).data

    def get_exec(self, run_id: str) -> SandboxExecRun:
        """A run by its id: its status and, once it has ended, its exit code."""
        return self._client._request("get", f"/execs/{_q(run_id)}").data

    def exec_output(self, run_id: str, after_seq: int = 0) -> List[SandboxExecOutput]:
        """A run's output chunks after seq ``after_seq`` (0 for all), in order,
        at most 2000 per call."""
        res = self._client._request(
            "get", f"/execs/{_q(run_id)}/output", params={"after_seq": after_seq}
        )
        return res.data or []

    def kill_exec(self, run_id: str) -> None:
        """Kill a running command."""
        self._client._request("post", f"/execs/{_q(run_id)}/signal")

    def _follow(self, run: SandboxExecRun, deadline: Optional[float]) -> SandboxExecRun:
        """Read the run until it has finished or the deadline (monotonic) passed."""
        delays = _poll_delays()
        while not _run_finished(run):
            delay = _next_delay(delays, deadline)
            if delay is None:
                break
            time.sleep(delay)
            run = self.get_exec(run["id"])
        return run

    def _finish(
        self, run: SandboxExecRun, deadline: Optional[float], partial: bool = True
    ) -> SandboxExecResult:
        """Follow a started run until it ends or the deadline passes; then its
        output (an unfinished run's only when ``partial``)."""
        run = self._follow(run, deadline)
        read = partial or _run_finished(run)
        return _exec_result(run, self._tails(run["id"]) if read else None)

    def _tails(self, run_id: str) -> _Tails:
        """The last MiB of each of the run's streams, page by page."""
        tails = _Tails()
        while True:
            page = self.exec_output(run_id, tails.after)
            tails.feed(page)
            if _last_page(page):
                return tails

    def _remember_remote(self, sandbox_id: str, remote_id: str) -> None:
        """Keep a remote id the caller already read, so the next exec does not look it up."""
        self._remote_ids[sandbox_id] = remote_id

    def _dispatch(self, sandbox_id: str, body: Dict[str, Any]) -> Response:
        """POST the exec to the sandbox's remote; it answers the run at once."""
        def run(remote_id: str) -> Response:
            return self._client._request("post", f"/remotes/{_q(remote_id)}/execs", data=body)

        cached = self._remote_ids.get(sandbox_id)
        if cached:
            try:
                return run(cached)
            except Exception as err:
                # The remote went away or is not connected: look the sandbox up again.
                if not _remote_gone(err):
                    raise
                self._remote_ids.pop(sandbox_id, None)
        return run(self._remote_id(sandbox_id))

    def _remote_id(self, sandbox_id: str) -> str:
        """The remote of a running sandbox, looked up and kept for the next exec."""
        remote_id = _running_remote(sandbox_id, self.get(sandbox_id).data)
        self._remote_ids[sandbox_id] = remote_id
        return remote_id

    def list_files(self, sandbox_id: str, path: str) -> Response:
        """List the directory at an absolute path on a running sandbox.

        Returns:
            Response wrapping a list of SandboxFileEntry
        """
        return self._client._request("get", _files_path(sandbox_id), params={"path": path})

    def delete_file(self, sandbox_id: str, path: str) -> None:
        """Delete a file (not a directory) on a running sandbox."""
        self._client._request("delete", _files_path(sandbox_id), params={"path": path})

    def import_file(self, sandbox_id: str, path: str, file_id: str) -> SandboxFileTransferDTO:
        """Have a running sandbox download a platform file (see ``files.upload``)
        to an absolute path. The bytes go from storage to the box directly.

        Returns once they have: the call answers with the run moving them,
        which is followed until it exits 0. A run that does not raises
        ``SandboxError`` with the reason it printed.
        """
        t = self._transfer("import", sandbox_id, {"path": path, "file_id": file_id})
        run = self._await_transfer("import", path, _transfer_run(t, "import", path))
        return self._settle("import", path, t, run)

    def export_file(self, sandbox_id: str, path: str) -> SandboxFileTransferDTO:
        """Have a running sandbox upload the file at an absolute path into a new
        platform file of yours; ``download_url`` fetches it for 15 minutes from
        the call. Returns once the upload is done; see ``import_file``."""
        t = self._transfer("export", sandbox_id, {"path": path})
        run = self._await_transfer("export", path, _transfer_run(t, "export", path))
        return self._settle("export", path, t, run)

    def _transfer(self, what: str, sandbox_id: str, body: Dict[str, Any]) -> SandboxFileTransferDTO:
        res = self._client._request(
            "post", f"{_files_path(sandbox_id)}/{what}", data=body, timeout=_TRANSFER_TIMEOUT
        )
        return res.data

    def _await_transfer(
        self, what: str, path: str, run: Optional[SandboxExecRun]
    ) -> Optional[SandboxExecRun]:
        """Follow a transfer's run until it ends (None: there is none to follow).
        Raises when it could not tell that the run ended."""
        if run is None:
            return None
        run = self._follow(run, time.monotonic() + _TRANSFER_TIMEOUT)
        if not _run_finished(run):
            raise _unfinished_transfer(what, path, run)
        return run

    def _settle(
        self, what: str, path: str, t: SandboxFileTransferDTO, run: Optional[SandboxExecRun]
    ) -> SandboxFileTransferDTO:
        """The transfer with its ended run; raises when the run did not exit 0."""
        if run is not None and not _run_ok(run):
            raise _failed_transfer(what, path, run, self._tails(run["id"]).text("stderr"))
        return _settled(t, run)

    def read_file(self, sandbox_id: str, path: str) -> bytes:
        """Read a file from a running sandbox. It goes through your file
        storage (an export, then a download once it is done); the storage
        copy is deleted after."""
        files = _require_files(self._files, "read_file", "SandboxesAPI")
        t = self._transfer("export", sandbox_id, {"path": path})
        # Until the run has ended the upload may still land: the copy stays.
        run = self._await_transfer("export", path, _transfer_run(t, "export", path))
        try:
            self._settle("export", path, t, run)
            return _download(_download_url(t, path), path)
        finally:
            _discard(files, _transfer_file_id(t))

    def read_text_file(self, sandbox_id: str, path: str) -> str:
        """Read a UTF-8 text file from a running sandbox; a leading BOM is kept."""
        return self.read_file(sandbox_id, path).decode("utf-8", errors="replace")

    def write_file(
        self,
        sandbox_id: str,
        path: str,
        content: Union[bytes, bytearray, memoryview, str],
    ) -> SandboxFileTransferDTO:
        """Write a file on a running sandbox, making its directory.

        It goes through your file storage (an upload, then an import), so it
        can be as large as one upload; the storage copy is deleted after.
        Storage takes no empty upload: make an empty file with ``exec`` (``touch``).
        """
        files = _require_files(self._files, "write_file", "SandboxesAPI")
        data = _content_bytes(path, content)
        from ..client import UploadFileOptions

        file = files.upload(data, UploadFileOptions(filename=_upload_name(path)))
        try:
            t = self._transfer("import", sandbox_id, {"path": path, "file_id": file["id"]})
            run = _transfer_run(t, "import", path)
        except BaseException:
            _discard(files, file["id"])
            raise
        # The box reads the copy until its run has ended: it is deleted only then.
        run = self._await_transfer("import", path, run)
        try:
            return self._settle("import", path, t, run)
        finally:
            _discard(files, file["id"])

    def list_grants(self, sandbox_id: str) -> Response:
        """The sandbox's logins (its egress grants).

        Returns:
            Response wrapping a list of EgressGrantDTO: each provider, its mode
            and state; an asked grant carries ``interrupt_id``, the owner's open ask.
        """
        return self._client._request("get", _grants_path(sandbox_id))

    def add_grants(self, sandbox_id: str, credentials: List[SandboxCredential]) -> Response:
        """Add logins to a sandbox made already, in the shape create takes
        (``[{"slug": "github-app", "mode": "ask"}]``). Owner only. A running box
        gets them without a restart. Response wraps the grants of them."""
        return self._client._request("post", _grants_path(sandbox_id), data=AddSandboxGrantsRequest(credentials=credentials))

    def revoke_grant(self, sandbox_id: str, provider: str) -> Response:
        """Take a provider's login (its slug) away from a sandbox. Owner only.
        Response wraps the ended grant."""
        return self._client._request("delete", f"{_grants_path(sandbox_id)}/{_q(provider)}")

    def request_grant(self, sandbox_id: str, provider: str) -> Response:
        """Ask the sandbox's owner for a provider's login.

        Only with the sandbox's own token (from inside the box); it never
        grants. Response wraps the grant: allowed when the box has the login
        already, asked (with ``interrupt_id``) while the owner decides. Asking
        again while an ask is open answers the same one.
        """
        return self._client._request("post", f"{_grants_path(sandbox_id)}/requests", data=SandboxGrantRequestBody(provider=provider))

    def desktop_act(self, sandbox_id: str, action: DesktopAction) -> Response:
        """Do one action on a sandbox's desktop (computer use): a screenshot,
        the pointer, the keyboard. Coordinates are screenshot pixels. Returns
        once it is done; Response wraps a DesktopResult, whose ``screenshot``
        carries the JPEG in ``data`` (base64) when one was taken."""
        return self._client._request("post", f"/sandboxes/{_q(sandbox_id)}/desktop/actions", data=action)

    def limits(self) -> Response:
        """What the team may run now, and the sizes one sandbox may ask for.

        Returns:
            Response wrapping a SandboxLimitsDTO: ``limits`` (``sandboxes`` and
            every sandbox_* limit, each a ResourceUsage) and the size ranges.
        """
        return self._client._request("get", "/sandboxes/limits")


class AsyncSandboxesAPI:
    """Asynchronous Sandboxes API.

    Example:
        ```python
        client = async_inference(api_key="...")

        sb = (await client.sandboxes.create({"name": "dev"})).data
        res = await client.sandboxes.exec(sb["id"], "ls", args=["-la"])
        ```
    """

    def __init__(self, client: "AsyncInference", files: Optional["AsyncFilesAPI"] = None) -> None:
        self._client = client
        self._files = files
        self._remote_ids: Dict[str, str] = {}

    async def list(self, params: Optional[CursorListRequest] = None) -> Response:
        """See SandboxesAPI.list."""
        return await self._client._request("post", "/sandboxes/list", data=params)  # type: ignore

    async def get(self, sandbox_id: str) -> Response:
        """See SandboxesAPI.get."""
        return await self._client._request("get", f"/sandboxes/{sandbox_id}")

    async def create(self, data: CreateSandboxRequest) -> Response:
        """See SandboxesAPI.create."""
        return await self._client._request("post", "/sandboxes", data=data)  # type: ignore

    async def update(self, sandbox_id: str, data: UpdateSandboxRequest) -> Response:
        """See SandboxesAPI.update."""
        return await self._client._request("patch", f"/sandboxes/{sandbox_id}", data=data)  # type: ignore[arg-type]

    async def start(self, sandbox_id: str) -> Response:
        """See SandboxesAPI.start."""
        return await self._client._request("post", f"/sandboxes/{sandbox_id}/start")

    async def stop(self, sandbox_id: str, force: bool = False, keep_disk: Optional[bool] = None) -> Response:
        """See SandboxesAPI.stop."""
        self._remote_ids.pop(sandbox_id, None)
        return await self._client._request("post", f"/sandboxes/{sandbox_id}/stop", data=_stop_body(force, keep_disk))

    async def delete(self, sandbox_id: str) -> Response:
        """See SandboxesAPI.delete."""
        self._remote_ids.pop(sandbox_id, None)
        return await self._client._request("delete", f"/sandboxes/{sandbox_id}")

    async def exec(
        self,
        sandbox_id: str,
        command: str,
        *,
        args: Optional[List[str]] = None,
        cwd: Optional[str] = None,
        env: Optional[List[str]] = None,
        timeout_ms: Optional[int] = None,
        stdin: Optional[str] = None,
        wait_seconds: int = 60,
    ) -> SandboxExecResult:
        """See SandboxesAPI.exec."""
        deadline = time.monotonic() + _check_wait(wait_seconds)
        body = _exec_body(command, args, cwd, env, timeout_ms, stdin)
        return await self._finish((await self._dispatch(sandbox_id, body)).data, deadline)

    async def start_exec(
        self,
        sandbox_id: str,
        command: str,
        *,
        args: Optional[List[str]] = None,
        cwd: Optional[str] = None,
        env: Optional[List[str]] = None,
        timeout_ms: Optional[int] = None,
        stdin: Optional[str] = None,
    ) -> SandboxExecRun:
        """See SandboxesAPI.start_exec."""
        body = _exec_body(command, args, cwd, env, timeout_ms, stdin)
        return (await self._dispatch(sandbox_id, body)).data

    async def get_exec(self, run_id: str) -> SandboxExecRun:
        """See SandboxesAPI.get_exec."""
        return (await self._client._request("get", f"/execs/{_q(run_id)}")).data

    async def exec_output(self, run_id: str, after_seq: int = 0) -> List[SandboxExecOutput]:
        """See SandboxesAPI.exec_output."""
        res = await self._client._request(
            "get", f"/execs/{_q(run_id)}/output", params={"after_seq": after_seq}
        )
        return res.data or []

    async def kill_exec(self, run_id: str) -> None:
        """See SandboxesAPI.kill_exec."""
        await self._client._request("post", f"/execs/{_q(run_id)}/signal")

    async def _follow(self, run: SandboxExecRun, deadline: Optional[float]) -> SandboxExecRun:
        """See SandboxesAPI._follow."""
        delays = _poll_delays()
        while not _run_finished(run):
            delay = _next_delay(delays, deadline)
            if delay is None:
                break
            await asyncio.sleep(delay)
            run = await self.get_exec(run["id"])
        return run

    async def _finish(
        self, run: SandboxExecRun, deadline: Optional[float], partial: bool = True
    ) -> SandboxExecResult:
        """See SandboxesAPI._finish."""
        run = await self._follow(run, deadline)
        read = partial or _run_finished(run)
        return _exec_result(run, await self._tails(run["id"]) if read else None)

    async def _tails(self, run_id: str) -> _Tails:
        """See SandboxesAPI._tails."""
        tails = _Tails()
        while True:
            page = await self.exec_output(run_id, tails.after)
            tails.feed(page)
            if _last_page(page):
                return tails

    def _remember_remote(self, sandbox_id: str, remote_id: str) -> None:
        self._remote_ids[sandbox_id] = remote_id

    async def _dispatch(self, sandbox_id: str, body: Dict[str, Any]) -> Response:
        async def run(remote_id: str) -> Response:
            return await self._client._request(
                "post", f"/remotes/{_q(remote_id)}/execs", data=body
            )

        cached = self._remote_ids.get(sandbox_id)
        if cached:
            try:
                return await run(cached)
            except Exception as err:
                if not _remote_gone(err):
                    raise
                self._remote_ids.pop(sandbox_id, None)
        return await run(await self._remote_id(sandbox_id))

    async def _remote_id(self, sandbox_id: str) -> str:
        remote_id = _running_remote(sandbox_id, (await self.get(sandbox_id)).data)
        self._remote_ids[sandbox_id] = remote_id
        return remote_id

    async def list_files(self, sandbox_id: str, path: str) -> Response:
        """See SandboxesAPI.list_files."""
        return await self._client._request("get", _files_path(sandbox_id), params={"path": path})

    async def delete_file(self, sandbox_id: str, path: str) -> None:
        """See SandboxesAPI.delete_file."""
        await self._client._request("delete", _files_path(sandbox_id), params={"path": path})

    async def import_file(self, sandbox_id: str, path: str, file_id: str) -> SandboxFileTransferDTO:
        """See SandboxesAPI.import_file."""
        t = await self._transfer("import", sandbox_id, {"path": path, "file_id": file_id})
        run = await self._await_transfer("import", path, _transfer_run(t, "import", path))
        return await self._settle("import", path, t, run)

    async def export_file(self, sandbox_id: str, path: str) -> SandboxFileTransferDTO:
        """See SandboxesAPI.export_file."""
        t = await self._transfer("export", sandbox_id, {"path": path})
        run = await self._await_transfer("export", path, _transfer_run(t, "export", path))
        return await self._settle("export", path, t, run)

    async def _transfer(
        self, what: str, sandbox_id: str, body: Dict[str, Any]
    ) -> SandboxFileTransferDTO:
        res = await self._client._request(
            "post", f"{_files_path(sandbox_id)}/{what}", data=body, timeout=_TRANSFER_TIMEOUT
        )
        return res.data

    async def _await_transfer(
        self, what: str, path: str, run: Optional[SandboxExecRun]
    ) -> Optional[SandboxExecRun]:
        """See SandboxesAPI._await_transfer."""
        if run is None:
            return None
        run = await self._follow(run, time.monotonic() + _TRANSFER_TIMEOUT)
        if not _run_finished(run):
            raise _unfinished_transfer(what, path, run)
        return run

    async def _settle(
        self, what: str, path: str, t: SandboxFileTransferDTO, run: Optional[SandboxExecRun]
    ) -> SandboxFileTransferDTO:
        """See SandboxesAPI._settle."""
        if run is not None and not _run_ok(run):
            stderr = (await self._tails(run["id"])).text("stderr")
            raise _failed_transfer(what, path, run, stderr)
        return _settled(t, run)

    async def read_file(self, sandbox_id: str, path: str) -> bytes:
        """See SandboxesAPI.read_file."""
        files = _require_files(self._files, "read_file", "AsyncSandboxesAPI")
        t = await self._transfer("export", sandbox_id, {"path": path})
        run = await self._await_transfer("export", path, _transfer_run(t, "export", path))
        try:
            await self._settle("export", path, t, run)
            return await _aio_download(_download_url(t, path), path)
        finally:
            await _adiscard(files, _transfer_file_id(t))

    async def read_text_file(self, sandbox_id: str, path: str) -> str:
        """See SandboxesAPI.read_text_file."""
        return (await self.read_file(sandbox_id, path)).decode("utf-8", errors="replace")

    async def write_file(
        self,
        sandbox_id: str,
        path: str,
        content: Union[bytes, bytearray, memoryview, str],
    ) -> SandboxFileTransferDTO:
        """See SandboxesAPI.write_file."""
        files = _require_files(self._files, "write_file", "AsyncSandboxesAPI")
        data = _content_bytes(path, content)
        from ..client import UploadFileOptions

        file = await files.upload(data, UploadFileOptions(filename=_upload_name(path)))
        try:
            t = await self._transfer("import", sandbox_id, {"path": path, "file_id": file["id"]})
            run = _transfer_run(t, "import", path)
        except BaseException:
            await _adiscard(files, file["id"])
            raise
        run = await self._await_transfer("import", path, run)
        try:
            return await self._settle("import", path, t, run)
        finally:
            await _adiscard(files, file["id"])

    async def list_grants(self, sandbox_id: str) -> Response:
        """See SandboxesAPI.list_grants."""
        return await self._client._request("get", _grants_path(sandbox_id))

    async def add_grants(self, sandbox_id: str, credentials: List[SandboxCredential]) -> Response:
        """See SandboxesAPI.add_grants."""
        return await self._client._request("post", _grants_path(sandbox_id), data=AddSandboxGrantsRequest(credentials=credentials))

    async def revoke_grant(self, sandbox_id: str, provider: str) -> Response:
        """See SandboxesAPI.revoke_grant."""
        return await self._client._request("delete", f"{_grants_path(sandbox_id)}/{_q(provider)}")

    async def request_grant(self, sandbox_id: str, provider: str) -> Response:
        """See SandboxesAPI.request_grant."""
        return await self._client._request(
            "post", f"{_grants_path(sandbox_id)}/requests", data=SandboxGrantRequestBody(provider=provider)
        )

    async def desktop_act(self, sandbox_id: str, action: DesktopAction) -> Response:
        """See SandboxesAPI.desktop_act."""
        return await self._client._request("post", f"/sandboxes/{_q(sandbox_id)}/desktop/actions", data=action)

    async def limits(self) -> Response:
        """See SandboxesAPI.limits."""
        return await self._client._request("get", "/sandboxes/limits")


async def _aio_download(url: str, path: str) -> bytes:
    from ..client import _require_aiohttp

    aiohttp = await _require_aiohttp()
    timeout_cfg = aiohttp.ClientTimeout(total=_TRANSFER_TIMEOUT)
    async with aiohttp.ClientSession(timeout=timeout_cfg) as session:
        async with session.get(url) as resp:
            if resp.status // 100 != 2:
                raise SandboxError(f"downloading {path} from storage: HTTP {resp.status}")
            return await resp.read()
