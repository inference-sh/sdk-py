# inferencesh — python sdk for ai inference api

[![PyPI version](https://badge.fury.io/py/inferencesh.svg)](https://pypi.org/project/inferencesh/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
[![Python](https://img.shields.io/badge/Python-3.8+-blue.svg)](https://www.python.org/)

official python sdk for [inference.sh](https://inference.sh) — the ai agent runtime for serverless ai inference.

run ai models, build ai agents, and deploy generative ai applications. access models including flux, stable diffusion, llms (claude, gpt, gemini), video generation (veo, seedance), and more.

## installation

```bash
pip install inferencesh
```

## authentication

`inference()`, `async_inference()`, `Inference` and `AsyncInference` take `api_key=...`. Without it they read the `INFERENCE_API_KEY` environment variable, and raise `ValueError` if neither is set.

```bash
export INFERENCE_API_KEY="your-api-key"
```

```python
from inferencesh import inference

client = inference()  # uses INFERENCE_API_KEY
```

## client api

The `Inference` client exposes namespaced APIs:

| Property | Purpose |
|----------|---------|
| `client.tasks` | Run and manage tasks |
| `client.files` | Upload files |
| `client.agents` | Create agents (`agents.create()` is the same as `agent()` without per-chat context) |
| `client.sessions` | List, inspect, and end sessions; use `client.session()` for a context manager |

`client.run()` and `client.upload_file()` remain supported as legacy aliases for `client.tasks.run()` and `client.files.upload()`.

## client usage

```python
from inferencesh import inference, TaskStatus

# Create client
client = inference(api_key="your-api-key")

# Simple synchronous usage - waits for completion by default
result = client.tasks.run({
    "app": "your-app",
    "input": {"key": "value"},
    "infra": "cloud"
})

print(f"Task ID: {result.get('id')}")
print(f"Output: {result.get('output')}")
```

### with setup parameters

Setup parameters configure the app instance (e.g., model selection). Workers with matching setup are "warm" and skip the setup phase:

```python
result = client.tasks.run({
    "app": "your-app",
    "setup": {"model": "schnell"},  # Setup parameters
    "input": {"prompt": "hello"}
})
```

### run options

```python
# Wait for completion (default behavior)
result = client.tasks.run(params)  # wait=True is default

# Return immediately without waiting
task = client.tasks.run(params, wait=False)
task_id = task["id"]  # Use this to check status later

# Stream updates as they happen
from inferencesh import parse_status, is_terminal_status

for update in client.tasks.run(params, stream=True):
    status = parse_status(update.get("status"))
    print(f"Status: {status.name if status else 'unknown'}")
    if status == TaskStatus.COMPLETED:
        print(f"Output: {update.get('output')}")
```

### task management

```python
# Get current task state
task = client.tasks.get(task_id).data
print(f"Status: {TaskStatus(task['status']).name}")

# Cancel a running task
client.tasks.cancel(task_id)

# Wait for a task to complete
result = client.tasks.wait_for_completion(task_id)

# Stream updates for an existing task
with client.tasks.stream(task_id) as stream:
    for update in stream:
        if parse_status(update.get("status")) == TaskStatus.COMPLETED:
            print(f"Result: {update.get('output')}")
            break
        if is_terminal_status(update.get("status")):
            break

# Access final result after streaming
print(f"Final result: {stream.result}")
```

### task status values

Task statuses are integer enums. Streaming responses may return either integers or lowercase strings (for example `"running"`).

```python
from inferencesh import TaskStatus

TaskStatus.RECEIVED    # 1 - Task received by server
TaskStatus.QUEUED      # 2 - Task queued for processing
TaskStatus.DISPATCHED  # 3 - Task dispatched to a worker
TaskStatus.PREPARING   # 4 - Worker preparing environment
TaskStatus.SERVING     # 5 - Model being loaded
TaskStatus.SETTING_UP  # 6 - Task setup in progress
TaskStatus.RUNNING     # 7 - Task actively running
TaskStatus.CANCELLING  # 8 - Cancellation in progress
TaskStatus.UPLOADING   # 9 - Uploading results
TaskStatus.COMPLETED   # 10 - Task completed successfully
TaskStatus.FAILED      # 11 - Task failed
TaskStatus.CANCELLED   # 12 - Task was cancelled
```

### status helpers

Use these helpers when handling streamed task or agent message updates:

```python
from inferencesh import parse_status, is_terminal_status, is_message_ready, TaskStatus

# Tasks: parse int or string status values
status = parse_status(update.get("status"))  # TaskStatus or None
if status == TaskStatus.COMPLETED:
    ...

# Tasks: check for a terminal task state (completed, failed, cancelled)
if is_terminal_status(update.get("status")):
    ...

# Agent chat: check if a message has finished streaming
if is_message_ready(message.get("status")):  # ready, failed, or cancelled
    ...
```

`is_terminal_status()` is for **task** statuses. For **chat message** statuses, use `is_message_ready()` instead.

### sessions (stateful execution)

Sessions allow you to maintain state across multiple task invocations. The worker stays warm between calls, preserving loaded models and in-memory state.

```python
# Start a new session
result = client.tasks.run({
    "app": "my-stateful-app",
    "input": {"prompt": "hello"},
    "session": "new"
})

session_id = result.get("session_id")
print(f"Session ID: {session_id}")

# Continue the session with another call
result2 = client.tasks.run({
    "app": "my-stateful-app",
    "input": {"prompt": "remember what I said?"},
    "session": session_id
})
```

#### session context manager

For multi-step workflows, use `client.session()` to create a session and call app functions by name. The session ends automatically when the context exits.

```python
# Optional kwargs for the initial run: input, function (default "run")
with client.session("my-stateful-app@abc123", input={"prompt": "hello"}) as session:
    # First argument is the app function name; second is input data
    session.call("process", {"step": 1})
    session.call("process", {"step": 2}, wait=False)  # same options as client.run()

    # Stream updates for a session call
    for update in session.call("run", {"prompt": "..."}, stream=True):
        print(update.get("status"))
    print(session.session_id)
```

`session.call()` forwards to `client.run()` with the session ID pinned, so it accepts the same keyword arguments: `wait`, `stream`, `auto_reconnect`, and related streaming options. With the default `wait=True`, it returns the completed task dict; with `wait=False`, task info; with `stream=True`, an iterator of status updates (same as `client.run()`).

On the handle itself you can also call `session.info()`, `session.keepalive()`, and `session.end()` without going through `client.sessions`.

#### session management

```python
info = client.sessions.get(session_id)
sessions = client.sessions.list()
client.sessions.keepalive(session_id)  # extend idle timeout without a task call
client.sessions.end(session_id)
```

#### custom session timeout

By default, sessions expire after 60 seconds of inactivity. You can customize this with `session_timeout` (1-3600 seconds):

```python
# Create a session with 5-minute idle timeout
result = client.tasks.run({
    "app": "my-stateful-app",
    "input": {"prompt": "hello"},
    "session": "new",
    "session_timeout": 300  # 5 minutes
})

# Session stays alive for 5 minutes after each call
```

**Notes:**
- `session_timeout` is only valid when `session: "new"`
- Minimum timeout: 1 second
- Maximum timeout: 3600 seconds (1 hour)
- Each successful call resets the idle timer

For complete session documentation including error handling, best practices, and advanced patterns, see the [Sessions Developer Guide](https://inference.sh/docs/extend/sessions).

### file upload

```python
from inferencesh import UploadFileOptions

# Upload from file path
file_obj = client.files.upload("/path/to/image.png")
print(f"URI: {file_obj['uri']}")

# Upload from bytes
file_obj = client.files.upload(
    b"raw bytes data",
    UploadFileOptions(
        filename="data.bin",
        content_type="application/octet-stream"
    )
)

# Upload with options
file_obj = client.files.upload(
    "/path/to/image.png",
    UploadFileOptions(
        filename="custom_name.png",
        content_type="image/png",
        public=True  # Make publicly accessible
    )
)
```

Note: Files in task input are automatically uploaded. You only need `files.upload()` for manual uploads.

## agent chat

Chat with AI agents using `client.agents.create()` or `client.agent()`. Both return the same `Agent` instance; use `client.agent()` when you need per-chat **context** variables (see below).

### using a template agent

Use an existing agent from your workspace by its `namespace/name@shortid`:

```python
from inferencesh import inference, is_message_ready

client = inference(api_key="your-api-key")

# Create agent from template
agent = client.agents.create("my-org/assistant@abc123")

# Send a message with streaming
def on_message(msg):
    content = msg.get("content", [])
    for c in content:
        if c.get("type") == "text" and c.get("text"):
            print(c["text"], end="", flush=True)

response = agent.send_message("Hello!", on_message=on_message)
print(f"\nChat ID: {agent.chat_id}")

# Or stream manually and stop when the message is ready
for message in agent.stream_messages():
    on_message(message)
    if is_message_ready(message.get("status")):
        break
```

### creating an ad-hoc agent

Create agents on-the-fly without saving to your workspace:

```python
from inferencesh import inference, tool, string

client = inference(api_key="your-api-key")

# Define a client tool (handler runs in your process)
weather_tool = (
    tool("get_weather")
    .describe("Get current weather")
    .param("city", string("City name"))
    .handler(lambda args: '{"temp": 72, "conditions": "sunny"}')
)

# Create ad-hoc agent (AgentConfig dict; export: from inferencesh import AgentConfig)
agent = client.agents.create({
    "core_app": {"ref": "infsh/claude-sonnet-4@abc123"},
    "system_prompt": "You are a helpful assistant.",
    "tools": [weather_tool],
})

def on_tool_call(call):
    print(f"[Tool: {call.name}]")
    # Tools with handlers are auto-executed

response = agent.send_message(
    "What's the weather in Paris?",
    on_message=on_message,
    on_tool_call=on_tool_call,
)
```

### file attachments

Attach files to a message with the `files` argument (bytes or base64/data URI strings). Each item is uploaded via `agent.upload_file()` before the message is sent:

```python
# Raw bytes
agent.send_message("Summarize this", files=[b"file contents"])

# Data URI (content type parsed from the URI)
agent.send_message("Analyze image", files=["data:image/png;base64,iVBORw0KGgo="])
```

Upload separately when you need the `FileRef` (for example, to reuse the same file across messages):

```python
ref = agent.upload_file(b"notes", filename="notes.txt")
# ref["uri"], ref["filename"], ref["content_type"], ref["size"]
```

`agent.upload_file()` accepts bytes, base64 strings, or `data:<mime>;base64,...` URIs. It is separate from `client.files.upload()`, which also accepts local file paths.

### structured output with `run()`

When the agent uses a finish tool, `agent.run(text)` sends a message, waits for completion, and returns the parsed `chat.output`. Returns `None` if the agent finished without calling the finish tool:

```python
result = agent.run("Extract entities from the text above")
if result is not None:
    print(result)
```

### per-chat context variables

Pass context when creating an agent with `client.agent()` (the `context` argument is not available on `client.agents.create()`). Values are available in HTTP/call tool URL templates as `{{context.KEY}}`:

```python
from inferencesh import call_tool

agent = client.agent(
    "my-org/assistant@abc123",
    context={"tenant_id": "acme", "user_id": "42"},
)

# call_tool URL can reference context, e.g.:
# https://api.example.com/users/{{context.user_id}}/data
lookup = (
    call_tool("fetch_user", "https://api.example.com/users/{{context.user_id}}")
    .auth(bearer="API_TOKEN")
    .describe("Fetch user profile")
    .build()
)
```

### tool builder

Define tools with the fluent API (`tool`, `app_tool`, `agent_tool`, `call_tool`, `mcp_tool`, `webhook_tool`):

```python
from inferencesh import (
    tool, app_tool, agent_tool, call_tool, mcp_tool,
    string, optional, boolean,
)

# Client tool (runs in your code)
search = (
    tool("search")
    .describe("Search files")
    .param("pattern", string("Glob pattern"))
    .build()
)

# App tool (runs another inference app)
generate = (
    app_tool("generate", "infsh/flux-schnell@latest")
    .describe("Generate an image")
    .param("prompt", string("Image description"))
    .function("generate")          # multi-function apps
    .session_enabled()             # agent can pass session IDs
    .require_approval()            # human-in-the-loop
    .build()
)

# HTTP tool with auth (call_tool is an alias for http_tool)
notify = (
    call_tool("notify", "https://api.example.com/notify")
    .method("POST")
    .auth(api_key="MY_API_KEY")
    .header("X-Tenant", "{{context.tenant_id}}")
    .param("message", string("Notification body"))
    .build()
)

# MCP tool: the server by slug; each call signs in with the runner's own
# login to the provider the server declares
web_search = (
    mcp_tool("web_search", tool_name="search", server="exa")
    .describe("Search the web via the exa MCP server")
    .build()
)
```

See the [Tool Builder reference](https://inference.sh/docs/api/agent-tools) for schema helpers and more examples.

### lifecycle hooks

Use `lifecycle_hook()` to attach hooks to agent events. Hooks can call a webhook or delegate to another agent as a task:

```python
from inferencesh import inference, lifecycle_hook, HookEvent

client = inference(api_key="your-api-key")

agent = client.agents.create({
    "core_app": {"ref": "anthropic/claude-sonnet-5-5@abc"},
    "hooks": [
        lifecycle_hook(HookEvent.TURN_START)
            .webhook("https://example.com/on-turn")
            .timeout(10)
            .build(),
        lifecycle_hook(HookEvent.TOOL_CALL)
            .task("my-org/approval-agent")
            .async_(True)
            .build(),
    ],
})
```

### queued messages

`send_message` automatically queues when the agent is busy processing a previous message. Queued messages appear with a `queued` status until the agent picks them up.

To cancel a queued message before it is processed:

```python
client.chats.cancel_message(message_id)
```

### generated tool types

The fluent tool builder produces JSON Schema objects. For lower-level typing (parsing LLM tool calls or building `Tool` / `ToolParameters` dicts by hand), import enums from `inferencesh.types`:

| Enum | Purpose | Members |
|------|---------|---------|
| `ToolCallType` | Discriminator on tool calls and tool definitions | `TOOL_TYPE_FUNCTION` (`"function"`) |
| `ToolParamType` | JSON Schema parameter types in `ToolParameters` | `OBJECT`, `STRING`, `INTEGER`, `NUMBER`, `BOOLEAN`, `ARRAY`, `NULL` |

```python
from inferencesh.types import ToolCallType, ToolParamType

# Tool / ToolCall wire format
assert ToolCallType.TOOL_TYPE_FUNCTION.value == "function"

# Parameter schema (matches JSON Schema "type" strings)
assert ToolParamType.STRING.value == "string"
```

`ToolParamType` is separate from `ToolCallType`. Parameter types such as `"string"` and `"object"` belong on `ToolParamType`, not on `ToolCallType`.

Package exports (`Tool`, `ToolCall`, `ToolParameters`, and related TypedDicts) are available from `inferencesh`; import `ToolCallType` and `ToolParamType` from `inferencesh.types` when you need the enums.

### credential and instance enums

Workspace API responses use generated enums in `inferencesh.types`:

```python
from inferencesh.types import (
    CredentialProvider,
    CredentialType,
    CredentialStatus,
    InstanceStatus,
)

CredentialProvider.SLACK       # "slack"
CredentialType.O_AUTH      # "oauth"
CredentialStatus.CONNECTED     # "connected"

InstanceStatus.CREATING         # "creating"
InstanceStatus.PENDING_PROVIDER # "pending_provider"
InstanceStatus.ACTIVE           # "active"
InstanceStatus.ERROR            # "error"
```

`CredentialProvider` includes `google`, `slack`, `notion`, `github`, `discord`, `gcp`, and others. `InstanceStatus` covers the full lifecycle from `creating` through `deleted`.

### requirements errors (HTTP 412)

When an app is missing secrets, credentials, or scopes, `client.tasks.run()` raises `RequirementsNotMetError`:

```python
from inferencesh import RequirementsNotMetError

try:
    result = client.tasks.run({"app": "my-app", "input": {...}})
except RequirementsNotMetError as e:
    for err in e.errors:
        print(f"{err.type}: {err.key} — {err.message}")
```

### cancelled and failed tasks

`run()`, `wait_for_completion()` and task streams raise `TaskCancelled` when the task ends cancelled and `TaskFailed` when it ends failed. Both subclass `RuntimeError` and carry the final task as `.task`. A cancelled task keeps the app's result as `output` if the app returned before it was stopped (that result is billed); `output` is `None` when nothing was returned.

```python
from inferencesh import TaskCancelled, TaskFailed

try:
    result = client.tasks.run({"app": "my-app", "input": {...}})
except TaskCancelled as e:
    partial = e.task.get("output")  # the result the app returned before cancel, or None
except TaskFailed as e:
    print(f"failed: {e} ({e.task.get('error')})")
```

### agent methods

| Method | Description |
|--------|-------------|
| `send_message(text, files=None, ...)` | Send a message; optional `files` list (bytes or base64/data URI strings) |
| `run(text, ...)` | Send a message and return `chat.output` from the finish tool (or `None`) |
| `upload_file(data, filename=None)` | Upload bytes, base64, or a data URI; returns a `FileRef` |
| `get_chat(chat_id=None)` | Get chat history |
| `stop_chat(chat_id=None)` | Stop current generation |
| `submit_tool_result(tool_id, result_or_action)` | Submit result for a client tool (string or {action, form_data}) |
| `stream_messages(chat_id=None, ...)` | Stream message updates |
| `stream_chat(chat_id=None, ...)` | Stream chat updates |
| `reset()` | Start a new conversation |

### async agent

```python
from inferencesh import async_inference

client = async_inference(api_key="your-api-key")
agent = client.agents.create("my-org/assistant@abc123")

response = await agent.send_message("Hello!")

# Same helpers as sync: files on send_message, upload_file, run() for finish-tool output
output = await agent.run("Return structured data")
```

## async client

```python
from inferencesh import async_inference, TaskStatus

async def main():
    client = async_inference(api_key="your-api-key")

    # Simple usage - wait for completion
    result = await client.tasks.run({
        "app": "your-app",
        "input": {"key": "value"},
        "infra": "cloud"
    })
    print(f"Output: {result.get('output')}")

    # Return immediately without waiting
    task = await client.tasks.run(params, wait=False)

    # Stream updates
    from inferencesh import parse_status

    async for update in await client.tasks.run(params, stream=True):
        if parse_status(update.get("status")) == TaskStatus.COMPLETED:
            print(f"Output: {update.get('output')}")

    # Task management
    task = await client.tasks.get(task_id)
    await client.tasks.cancel(task_id)
    result = await client.tasks.wait_for_completion(task_id)

    # Stream existing task
    async with client.tasks.stream(task_id) as stream:
        async for update in stream:
            print(f"Update: {update}")

    # Stateful session (async) — session() is async, so await before the context manager
    async with await client.session("my-app@abc123", input={"start": True}) as session:
        await session.call("step", {"x": 1})
        async for update in await session.call("run", {"prompt": "..."}, stream=True):
            print(update.get("status"))
```

### stream functions (live sockets)

A stream function keeps a socket open with its caller for the life of the task: frames go both ways until the caller closes or the app returns. `client.live` starts the task and dials its socket; the run response carries where to dial (`task["socket"]`). The socket needs the async extra: `pip install inferencesh[async]`.

```python
from inferencesh import async_inference

async def main():
    client = async_inference(api_key="your-api-key")

    task, session = await client.live(
        {"app": "infsh/voice-loop", "function": "stream", "input": {"effect": "robot"}},
        on_state=lambda state, end: print(state),  # connecting → waiting → live → ended
    )

    await session.send(mic_frame)           # bytes: one item of the input's binary live field
    await session.send({"effect": "echo"})  # dict: change an ordinary input while it runs

    async for frame in session:             # what the app sends
        if isinstance(frame, bytes):        # an item of the output's binary live field
            speaker.write(frame)
        else:                               # a partial output object, e.g. {"frames": 120}
            print(frame)

    await session.close()                   # the function returns and the task completes
    print(await session.ended)              # LiveEnd(code=1000, reason="done", by_caller=True, task_ended=False)
```

The session is `waiting` until the app's first frame (a cold start can take a minute) and gives up if the task ends before then. It dials again with a fresh credential when the relay restarts under it. `await client.sockets.open(task_or_id)` reconnects to a running task's socket. Callbacks (`on_binary`, `on_patch`) take frames instead of the iterator when you prefer them.

What a function's socket carries is in its schemas: a live field is `{"type": "array", "format": "stream", "items": ...}`. `split_live_schema(schema)` separates the ordinary fields (the request body) from the live ones, and `pcm_format(field.media)` reads the sample rate of a PCM audio field. The app side of the same convention is `Stream[...]` on the input and output models (see "creating an app").

#### progress from a stream function

On the app side a stream function may also be an async generator. Each yield is a progress snapshot of the task's output: it replaces the task's `output` and reaches clients as a task update (SSE `/tasks/{id}/stream`, `stream=True`), not over the socket — the socket carries the live fields. Yield cumulative snapshots; the last yield is the result, so `output_meta` goes there, and a generator that ends without yielding fails the task (`NoOutput`).

```python
from typing import AsyncGenerator
from inferencesh import BaseApp, BaseAppInput, BaseAppOutput, Live, OutputMeta, PCM16, Socket, Stream

class DictateInput(BaseAppInput):
    audio: Stream[PCM16(16000)]              # mic frames arrive over the socket

class DictateOutput(BaseAppOutput):
    text: str = ""
    partial: bool = True

class App(BaseApp):
    async def dictate(self, input_data: DictateInput, socket: Socket) -> AsyncGenerator[DictateOutput, None]:
        live = Live(socket, input_data, DictateOutput)
        window = bytearray()
        async for update in live:
            if update.field == "audio":
                window += update.value
                if len(window) >= 32000:                             # one second of 16 kHz s16le
                    yield DictateOutput(text=self.transcribe(window))  # the transcript so far
        yield DictateOutput(text=self.transcribe(window), partial=False,
                            output_meta=OutputMeta(inputs=[], outputs=[]))
```

The caller closing the socket ends the `async for`, so the final yield goes after the loop. Both channels can be used at once: `await live.send(text=...)` pushes a partial over the socket for the lowest latency, while the yields build the transcript the task stores.

#### frames dropped when the app falls behind

Binary frames are perishable media, so the kernel keeps at most 256 of them queued for the app (about five seconds of 20 ms audio) and drops the oldest when the app reads slower than the caller sends: latency stays bounded instead of growing for ever. Text frames — commands and patches — are never dropped. `socket.dropped` counts the binary frames lost so far, and setting `socket.binary_backlog = None` turns dropping off when every frame matters (a file sent in chunks).

## sandboxes

a sandbox is a box on inference.sh engines you run commands on. `Sandbox` is the handle:

```python
from inferencesh import Sandbox  # reads INFERENCE_API_KEY

with Sandbox.create(name="build", vcpus=2, memory_mib=4096) as sb:  # waits until ready; stops on exit
    r = sb.run("python3 -c 'print(1+1)'")
    print(r.stdout, r.stderr, r.exit_code, r.ok)
    r.check()  # raises CommandError unless it exited 0

    sb.files.write("/work/a.py", "print('hi')")  # str | bytes
    sb.files.read_text("/work/a.py")  # read() returns bytes
    sb.files.list("/work")
    sb.files.delete("/work/a.py")

    p = sb.run("npm run dev", background=True, cwd="/work")
    for chunk in p.output():  # OutputChunk(stream, text), until it ends
        print(chunk.text, end="")
    p.kill()
    done = p.wait()  # Result with the whole output
```

- `sb.run(cmd, cwd=, env=, timeout=, stdin=, background=)`: a string runs through `sh -c`, a list (`["ls", "-la"]`) runs as given. `timeout` is seconds. It waits for the sandbox to be ready first.
- `Sandbox.get("build")` finds one by id, remote id or name; `Sandbox.list()` returns all of yours.
- `sb.stop()`, `sb.start()`, `sb.delete()`, `sb.refresh()`; `sb.id`, `sb.name`, `sb.status`, `sb.info`.
- `sb.stop()` lets running commands finish, for up to 2 minutes, and refuses new ones meanwhile; `sb.stop(force=True)` stops at once, ending them. Leaving the `with` block is a plain stop. `client.sandboxes.stop(id, force=True)` is the same call.
- `Sandbox.create(desktop=True)` boots the desktop image (Xfce, Chromium, noVNC on port 6080). `Sandbox.create(gpu=1)` gives it one whole nvidia GPU; `gpu={"count": 1, "vram": 24 << 30, "type": "any"}` asks as an app does (vram in bytes, 0 any; type `nvidia` or `any`). A GPU sandbox boots the GPU image (the desktop with the NVIDIA userspace and Blender), desktop asked or not, and cannot pause: idle past its timeout it is stopped.
- `Sandbox.create(keep=True)` is not stopped when the `with` block exits. Without `with`, call `sb.stop()` yourself.
- Failures raise `SandboxError` (`status_code` when the API refused); `CommandError` carries the `Result`.
- With an explicit client, pass `client=`: `Sandbox.create(name="build", client=client)`, `Sandbox.get("build", client=client)`.
- logins (egress grants): `Sandbox.create(credentials=[{"slug": "github-app"}])` gives them at create. on a sandbox made already, the owner calls `sb.credentials.add("github-app", {"slug": "gcp", "mode": "ask"})` (the shape create takes; a running box gets them without a restart), `sb.credentials.list()` and `sb.credentials.revoke("gcp")`. inside the box, with its own token, `sb.credentials.request("gcp")` asks the owner; it never grants, and the answer carries `interrupt_id` while the owner decides.
- async: `async with await AsyncSandbox.create(name="build") as sb: r = await sb.run("ls")`; `async for chunk in p.output()`.

the id-based layer is `client.sandboxes` (`list`, `get`, `create`, `start`, `stop`, `delete`, `exec`, `start_exec`, `get_exec`, `exec_output`, `kill_exec`, `list_files`, `delete_file`, `import_file`, `export_file`, `read_file`, `read_text_file`, `write_file`, `list_grants`, `add_grants`, `revoke_grant`, `request_grant`, `limits`), returning the API's records. `exec` starts the command and polls its run (`get_exec`, `exec_output`) until it ends or `wait_seconds` pass; `import_file` and `export_file` (and so `write_file` and `read_file`) poll the run that moves the bytes and raise `SandboxError` with its stderr unless it exits 0:

```python
client = inference()
sb = client.sandboxes.create({"name": "dev", "vcpus": 2}).data
res = client.sandboxes.exec(sb["id"], "uname", args=["-a"], wait_seconds=30)  # runs as given, no shell
print(res["done"], res["run"]["exit_code"], res["stdout"])  # the last MiB of each stream
client.sandboxes.write_file(sb["id"], "/work/a.txt", "hello")  # through file storage
print(client.sandboxes.limits().data["limits"])
```

## file handling

the `File` class provides a standardized way to handle files in the inference.sh ecosystem:

```python
from inferencesh import File

# Basic file creation
file = File(path="/path/to/file.png")

# File with explicit metadata
file = File(
    path="/path/to/file.png",
    content_type="image/png",
    filename="custom_name.png",
    size=1024  # in bytes
)

# Create from path (automatically populates metadata)
file = File.from_path("/path/to/file.png")

# Check if file exists
exists = file.exists()

# Access file metadata
print(file.content_type)  # automatically detected if not specified
print(file.size)       # file size in bytes
print(file.filename)   # basename of the file

# Refresh metadata (useful if file has changed)
file.refresh_metadata()
```

the `File` class automatically handles:
- mime type detection
- file size calculation
- filename extraction from path
- file existence checking

## creating an app

to create an inference app, inherit from `BaseApp` and define your input/output types:

```python
from inferencesh import BaseApp, BaseAppInput, BaseAppOutput, File

class AppInput(BaseAppInput):
    image: str  # URL or file path to image
    mask: str   # URL or file path to mask

class AppOutput(BaseAppOutput):
    image: File

class MyApp(BaseApp):
    async def setup(self):
        # Initialize your model here
        pass

    async def run(self, app_input: AppInput) -> AppOutput:
        # Process input and return output
        result_path = "/tmp/result.png"
        return AppOutput(image=File(path=result_path))

    async def unload(self):
        # Clean up resources
        pass
```

Input and output models inherit from `BaseAppInput` / `BaseAppOutput` (Pydantic v2). The runtime may pass a `Metadata` object (with `app_id`, `worker_id`, and extra fields) to app methods. JSON schemas preserve field definition order for the app store UI.

app lifecycle has three main methods:
- `setup()`: called when the app starts, use it to initialize models
- `run()`: called for each inference request
- `unload()`: called when shutting down, use it to free resources

### per-function credentials and annotations

`@function` declares what one function needs and how it behaves. Discovery writes it to the function's entry in `functions_schema.json` at deploy.

```python
from inferencesh import BaseApp, function

class App(BaseApp):
    @function(
        credentials=[{"key": "google.calendar.events"}],
        annotations={"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True},
    )
    async def create_event(self, input_data: CreateEventInput) -> CreateEventOutput: ...
```

- `credentials`: entries shaped like `inf.yml` `credentials:` entries (`CredentialRequirement`). Each must be covered by the app-wide list in `inf.yml`. A function without `credentials` gets the whole app-wide list.
- `annotations`: MCP tool hints (`ToolAnnotations`: `title`, `readOnlyHint`, `destructiveHint`, `idempotentHint`, `openWorldHint`). Hints only; nothing automatic trusts them for an unverified namespace.
- Malformed declarations (unknown keys, wrong types, an empty `credentials` list) raise at import time. The decorator returns the method unchanged, so stream and generator functions keep working.

## development

`src/inferencesh/types.py` and `src/inferencesh/llm_types_gen.py` are generated by gotypegen from the API's types. Don't edit them by hand; regenerate them with the API's `make types` (go/api [`internal/models/gen/README.md`](https://github.com/inference-sh/api/blob/dev/internal/models/gen/README.md)).

## releasing

Release from `dev`:

```bash
make patch     # or minor / major
make release
```

- `make patch|minor|major` (`scripts/bump.sh`) bumps `version` in `pyproject.toml`, refreshes the editable install in `.venv` so the package metadata reports the new version, commits, and tags `vX.Y.Z` at HEAD. The current version is read from `pyproject.toml`, never from a tag.
- `make release` refuses to run off `dev` or when HEAD is not tagged with the package version. It pushes `dev` and the tag, opens a `dev` → `main` PR, retries `git push origin HEAD:main` every 15 s for up to 10 minutes until the PR's required checks pass, then runs `gh release create --generate-notes`.

The published release starts `.github/workflows/publish.yml`: build tools from the hash-locked `.github/requirements-build.txt`, `python -m build --no-isolation`, and upload to PyPI with trusted publishing (OIDC, `id-token: write`; `skip-existing` on re-runs). The same job builds `maku-alias/` (the `maku` distribution, a `maku` module re-exporting `inferencesh`, pinned to the same version) and publishes it once the `maku` project exists on PyPI or the repository variable `MAKU_PYPI` is `enabled`; until then it skips with a notice.

`make publish` uploads `dist/` with twine by hand, outside CI.

## resources

- [documentation](https://inference.sh/docs) — getting started guides and api reference
- [blog](https://inference.sh/blog) — tutorials on ai agents, image generation, and more
- [app store](https://app.inference.sh) — browse ai models
- [discord](https://discord.gg/inference) — community support
- [github](https://github.com/inference-sh) — open source projects

## license

MIT © [inference.sh](https://inference.sh)
