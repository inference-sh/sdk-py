"""
Tool Builder - Fluent API for defining agent tools
"""

from typing import Any, Awaitable, Callable, Dict, List, Optional, TypedDict, TypeVar, Union, cast
from .types import (
    AgentTool,
    AppToolConfig,
    HookToolConfig,
    HTTPToolConfig,
    InternalToolsConfig,
    LifecycleHookConfig,
    MCPToolConfig,
    BuiltinHook,
    HookEvent,
    HookHandlerType,
    ToolAuthConfig,
    ToolAuthType,
    ToolType,
)


# =============================================================================
# Client Tool Types
# =============================================================================

# Handler function for client tools (sync or async)
ClientToolHandler = Callable[[Dict[str, Any]], Union[str, Awaitable[str]]]


class ClientTool(TypedDict):
    """Client tool with schema and handler bundled together."""
    schema: AgentTool
    handler: ClientToolHandler


# =============================================================================
# Schema Builders
# =============================================================================

def string(description: Optional[str] = None) -> Dict[str, Any]:
    """String parameter."""
    schema: Dict[str, Any] = {"type": "string"}
    if description:
        schema["description"] = description
    return schema


def number(description: Optional[str] = None) -> Dict[str, Any]:
    """Number parameter."""
    schema: Dict[str, Any] = {"type": "number"}
    if description:
        schema["description"] = description
    return schema


def integer(description: Optional[str] = None) -> Dict[str, Any]:
    """Integer parameter."""
    schema: Dict[str, Any] = {"type": "integer"}
    if description:
        schema["description"] = description
    return schema


def boolean(description: Optional[str] = None) -> Dict[str, Any]:
    """Boolean parameter."""
    schema: Dict[str, Any] = {"type": "boolean"}
    if description:
        schema["description"] = description
    return schema


def enum_of(values: List[str], description: Optional[str] = None) -> Dict[str, Any]:
    """String enum parameter."""
    schema: Dict[str, Any] = {"type": "string", "enum": values}
    if description:
        schema["description"] = description
    return schema


def array(items: Dict[str, Any], description: Optional[str] = None) -> Dict[str, Any]:
    """Array parameter."""
    schema: Dict[str, Any] = {"type": "array", "items": items}
    if description:
        schema["description"] = description
    return schema


def obj(properties: Dict[str, Dict[str, Any]], description: Optional[str] = None) -> Dict[str, Any]:
    """Object parameter."""
    schema: Dict[str, Any] = {"type": "object", "properties": properties}
    if description:
        schema["description"] = description
    return schema


def optional(schema: Dict[str, Any]) -> Dict[str, Any]:
    """Mark schema as optional."""
    return {**schema, "optional": True}


# =============================================================================
# JSON Schema Generator
# =============================================================================

def _to_json_schema(params: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    """Convert params dict to JSON Schema."""
    properties: Dict[str, Any] = {}
    required: List[str] = []

    for key, schema in params.items():
        prop = {k: v for k, v in schema.items() if k != "optional"}
        # Recurse into nested object properties
        if prop.get("type") == "object" and "properties" in prop:
            nested = _to_json_schema(prop["properties"])
            prop["properties"] = nested["properties"]
            if nested["required"]:
                prop["required"] = nested["required"]
        properties[key] = prop
        if not schema.get("optional"):
            required.append(key)

    return {"type": "object", "properties": properties, "required": required}


# =============================================================================
# Tool Builders
# =============================================================================

_TB = TypeVar("_TB", bound="_ToolBuilder")


class _ToolBuilder:
    """Base tool builder."""

    def __init__(self, name: str):
        self._name = name
        self._description = ""
        self._display_name: Optional[str] = None
        self._params: Dict[str, Dict[str, Any]] = {}
        self._require_approval = False

    def describe(self: _TB, description: str) -> _TB:
        """Set description."""
        self._description = description
        return self

    def display(self: _TB, name: str) -> _TB:
        """Set display name (deprecated, use display_name instead)."""
        self._display_name = name
        return self

    def display_name(self: _TB, name: str) -> _TB:
        """Set display name."""
        self._display_name = name
        return self

    def param(self: _TB, name: str, schema: Dict[str, Any]) -> _TB:
        """Add a parameter."""
        self._params[name] = schema
        return self

    def require_approval(self: _TB) -> _TB:
        """Require human approval (HIL)."""
        self._require_approval = True
        return self


class ClientToolBuilder(_ToolBuilder):
    """Builder for client tools."""

    def build(self) -> AgentTool:
        """Build schema only (use .handler() to include handler)."""
        return {
            "name": self._name,
            "display_name": self._display_name or self._name,
            "description": self._description,
            "type": ToolType.CLIENT,
            "require_approval": self._require_approval,
            "client": {"input_schema": _to_json_schema(self._params)},
        }

    def handler(self, fn: ClientToolHandler) -> ClientTool:
        """Define handler and return ClientTool (schema + handler)."""
        return {
            "schema": self.build(),
            "handler": fn,
        }


class AppToolBuilder(_ToolBuilder):
    """Builder for app tools."""

    def __init__(self, name: str, app_ref: str):
        super().__init__(name)
        self._app_ref = app_ref
        self._setup_values: Optional[Dict[str, Any]] = None
        self._input_values: Optional[Dict[str, Any]] = None
        self._function_name: Optional[str] = None
        self._session_enabled_value = False

    def setup(self, values: Dict[str, Any]) -> "AppToolBuilder":
        """Set one-time setup values (hidden from agent, passed on every call)."""
        self._setup_values = values
        return self

    def input(self, values: Dict[str, Any]) -> "AppToolBuilder":
        """Set default input values (agent can override these)."""
        self._input_values = values
        return self

    def function(self, name: str) -> "AppToolBuilder":
        """Set which function to call on multi-function apps."""
        self._function_name = name
        return self

    def session_enabled(self) -> "AppToolBuilder":
        """Enable session support (agent can pass session parameter and sees session_id in output)."""
        self._session_enabled_value = True
        return self

    def build(self) -> AgentTool:
        app_config: Dict[str, Any] = {
            "ref": self._app_ref,
        }
        if self._function_name:
            app_config["function"] = self._function_name
        if self._session_enabled_value:
            app_config["session_enabled"] = True
        if self._setup_values:
            app_config["setup"] = self._setup_values
        if self._input_values:
            app_config["input"] = self._input_values

        return {
            "name": self._name,
            "display_name": self._display_name or self._name,
            "description": self._description,
            "type": ToolType.APP,
            "require_approval": self._require_approval,
            "app": cast(AppToolConfig, app_config),
        }


class AgentToolBuilder(_ToolBuilder):
    """Builder for agent tools (sub-agents)."""

    def __init__(self, name: str, agent_ref: str):
        super().__init__(name)
        self._agent_ref = agent_ref

    def build(self) -> AgentTool:
        return {
            "name": self._name,
            "display_name": self._display_name or self._name,
            "description": self._description,
            "type": ToolType.AGENT,
            "require_approval": self._require_approval,
            "agent": {"ref": self._agent_ref},
        }


class WebhookToolBuilder(_ToolBuilder):
    """Builder for webhook tools."""

    def __init__(self, name: str, url: str):
        super().__init__(name)
        self._url = url
        self._secret: Optional[str] = None

    def secret(self, key: str) -> "WebhookToolBuilder":
        """Set webhook secret."""
        self._secret = key
        return self

    def build(self) -> AgentTool:
        return {
            "name": self._name,
            "display_name": self._display_name or self._name,
            "description": self._description,
            "type": ToolType.HOOK,
            "require_approval": self._require_approval,
            "hook": cast(HookToolConfig, {
                "url": self._url,
                "secret": self._secret,
                "input_schema": _to_json_schema(self._params),
            }),
        }


class HTTPToolBuilder(_ToolBuilder):
    """Builder for HTTP tools with credential injection."""

    def __init__(self, name: str, url: str):
        super().__init__(name)
        self._url = url
        self._method = "POST"
        self._auth: Optional[ToolAuthConfig] = None
        self._headers: Dict[str, str] = {}

    def method(self, m: str) -> "HTTPToolBuilder":
        """Set HTTP method (GET, POST, PUT, PATCH, DELETE)."""
        self._method = m
        return self

    def auth(self, *, credential: Optional[str] = None,
             api_key: Optional[str] = None, bearer: Optional[str] = None,
             header: Optional[str] = None) -> "HTTPToolBuilder":
        """Set authentication.

        credential sends the access token of the runner's own login to that
        provider, resolved at run time; api_key / bearer send a vault secret.
        """
        if credential:
            self._auth = {"type": ToolAuthType.CREDENTIAL, "provider": credential}
        elif api_key:
            self._auth = {"type": ToolAuthType.API_KEY, "secret": api_key, "header": header or "X-API-Key"}
        elif bearer:
            self._auth = {"type": ToolAuthType.BEARER, "secret": bearer}
        return self

    def header(self, name: str, value: str) -> "HTTPToolBuilder":
        """Add a static header. Use ${{secrets.NAME}} for secret references."""
        self._headers[name] = value
        return self

    def build(self) -> AgentTool:
        result: AgentTool = {
            "name": self._name,
            "display_name": self._display_name or self._name,
            "description": self._description,
            "type": ToolType.HTTP,
            "require_approval": self._require_approval,
            "http": cast(HTTPToolConfig, {
                "url": self._url,
                "method": self._method if self._method != "POST" else None,
                "auth": self._auth,
                "headers": self._headers or None,
                "input_schema": _to_json_schema(self._params),
            }),
        }
        return result


# =============================================================================
# Public API
# =============================================================================

def tool(name: str) -> ClientToolBuilder:
    """Create a client tool (executed by SDK consumer)."""
    return ClientToolBuilder(name)


def app_tool(name: str, app_ref: str) -> AppToolBuilder:
    """Create an app tool (runs another inference app)."""
    return AppToolBuilder(name, app_ref)


def agent_tool(name: str, agent_ref: str) -> AgentToolBuilder:
    """Create an agent tool (delegates to sub-agent)."""
    return AgentToolBuilder(name, agent_ref)


def webhook_tool(name: str, url: str) -> WebhookToolBuilder:
    """Create a webhook tool (calls external URL). Legacy — prefer http_tool for new code."""
    return WebhookToolBuilder(name, url)


def http_tool(name: str, url: str) -> HTTPToolBuilder:
    """Create an HTTP tool with credential injection."""
    return HTTPToolBuilder(name, url)


def call_tool(name: str, url: str) -> HTTPToolBuilder:
    """Create a call tool — makes authenticated HTTP requests. Preferred name for http_tool."""
    return HTTPToolBuilder(name, url)


class MCPToolBuilder(_ToolBuilder):
    """Builder for MCP tools: a tool of an MCP server, named by its slug."""

    def __init__(
        self,
        name: str,
        *,
        server: Optional[str] = None,
        tool_name: Optional[str] = None,
    ):
        super().__init__(name)
        if not server:
            raise ValueError("mcp_tool needs server= (the MCP server's slug, e.g. server=\"exa\")")
        if not tool_name:
            raise ValueError("mcp_tool needs tool_name= (the tool to call on the MCP server)")
        self._server = server
        self._tool_name = tool_name

    def build(self) -> AgentTool:
        mcp: MCPToolConfig = {"server": self._server, "tool_name": self._tool_name}
        return {
            "name": self._name,
            "display_name": self._display_name or self._name,
            "description": self._description,
            "type": ToolType.MCP,
            "require_approval": self._require_approval,
            "mcp": mcp,
        }


def mcp_tool(
    name: str,
    *,
    server: Optional[str] = None,
    tool_name: Optional[str] = None,
) -> MCPToolBuilder:
    """Create an MCP tool: ``tool_name`` on the MCP server ``server`` (its slug).

    Both are required keywords. Each call signs in with the runner's own
    login to the provider the server declares, resolved at run time.
    """
    return MCPToolBuilder(name, server=server, tool_name=tool_name)


# =============================================================================
# Internal Tools Builder
# =============================================================================

class InternalToolsBuilder:
    """Builder for internal tools configuration."""

    def __init__(self):
        self._config: InternalToolsConfig = {}

    def plan(self, enabled: bool = True) -> "InternalToolsBuilder":
        """Enable plan tools (Create, Update, Load)."""
        self._config["plan"] = enabled
        return self

    def memory(self, enabled: bool = True) -> "InternalToolsBuilder":
        """Enable memory tools (Set, Get, GetAll)."""
        self._config["memory"] = enabled
        return self

    def widget(self, enabled: bool = True) -> "InternalToolsBuilder":
        """Enable widget tools (UI, HTML) - top-level only."""
        self._config["widget"] = enabled
        return self

    def finish(self, enabled: bool = True) -> "InternalToolsBuilder":
        """Enable finish tool - sub-agents only."""
        self._config["finish"] = enabled
        return self

    def skills(self, enabled: bool = True) -> "InternalToolsBuilder":
        """Enable skill_get for the skills configured on the agent (on by default)."""
        self._config["skills"] = enabled
        return self

    def meta(self, enabled: bool = True) -> "InternalToolsBuilder":
        """Enable meta tools (search_tools, list_tools, execute_tool)."""
        self._config["meta"] = enabled
        return self

    def artifact(self, enabled: bool = True) -> "InternalToolsBuilder":
        """Enable artifact tools (publish shareable HTML/Markdown pages)."""
        self._config["artifact"] = enabled
        return self

    def agent(self, enabled: bool = True) -> "InternalToolsBuilder":
        """Enable the agent tool (run a copy of this agent on a side task)."""
        self._config["agent"] = enabled
        return self

    def remote(self, enabled: bool = True) -> "InternalToolsBuilder":
        """Enable remote tools (run commands on the user's connected remotes)."""
        self._config["remote"] = enabled
        return self

    def knowledge(self, enabled: bool = True) -> "InternalToolsBuilder":
        """Enable knowledge tools (search, read, save and delete the user's skills and knowledge entries)."""
        self._config["knowledge"] = enabled
        return self

    def wait(self, enabled: bool = True) -> "InternalToolsBuilder":
        """Enable the wait tool (pause a run until a deadline or external signal).

        Opt-in; not included in all().
        """
        self._config["wait"] = enabled
        return self

    def credentials(self, enabled: bool = True) -> "InternalToolsBuilder":
        """Enable credentials_search and credentials_ask (opt-in).

        The agent can see which logins the person running it has and prompt
        them to connect a provider.
        """
        self._config["credentials"] = enabled
        return self

    def jobs(self, enabled: bool = True) -> "InternalToolsBuilder":
        """Set background jobs, on by default; jobs(False) turns them off.

        The agent's agent tools, app tools and remote_exec take a background
        argument, and it gets job_list, job_output, job_message and job_stop.
        """
        self._config["jobs"] = enabled
        return self

    def view(self, enabled: bool = True) -> "InternalToolsBuilder":
        """Set view_files, on by default; view(False) turns it off.

        The agent looks at images, PDFs and text files it has the URL of.
        Offered only when its model takes images or files.
        """
        self._config["view"] = enabled
        return self

    def all(self) -> "InternalToolsBuilder":
        """Enable all internal tools."""
        self._config["plan"] = True
        self._config["memory"] = True
        self._config["widget"] = True
        self._config["finish"] = True
        return self

    def none(self) -> "InternalToolsBuilder":
        """Disable all internal tools."""
        self._config["plan"] = False
        self._config["memory"] = False
        self._config["widget"] = False
        self._config["finish"] = False
        return self

    def build(self) -> InternalToolsConfig:
        return self._config


def internal_tools() -> InternalToolsBuilder:
    """Create internal tools configuration."""
    return InternalToolsBuilder()


# =============================================================================
# Lifecycle Hook Builder
# =============================================================================

class LifecycleHookBuilder:
    """Builder for lifecycle hook configurations."""

    def __init__(self, event: HookEvent):
        self._event = event
        self._type: Optional[HookHandlerType] = None
        self._handler: Optional[str] = None
        self._async: Optional[bool] = None
        self._timeout: Optional[int] = None

    def webhook(self, url: str) -> "LifecycleHookBuilder":
        """Set hook type to webhook with the given URL."""
        self._type = HookHandlerType.HOOK_HANDLER_WEBHOOK
        self._handler = url
        return self

    def task(self, agent_ref: str) -> "LifecycleHookBuilder":
        """Set hook type to task with the given agent ref."""
        self._type = HookHandlerType.HOOK_HANDLER_TASK
        self._handler = agent_ref
        return self

    def builtin(self, name: BuiltinHook) -> "LifecycleHookBuilder":
        """Set hook type to a builtin the platform runs itself (e.g. suggest)."""
        self._type = HookHandlerType.HOOK_HANDLER_BUILTIN
        self._handler = name.value if isinstance(name, BuiltinHook) else name
        return self

    def async_(self, enabled: bool = True) -> "LifecycleHookBuilder":
        """Set whether the hook runs asynchronously."""
        self._async = enabled
        return self

    def timeout(self, seconds: int) -> "LifecycleHookBuilder":
        """Set hook timeout in seconds."""
        self._timeout = seconds
        return self

    def build(self) -> LifecycleHookConfig:
        """Build the lifecycle hook configuration."""
        config: LifecycleHookConfig = {"event": self._event}
        if self._type is not None:
            config["type"] = self._type
        if self._handler is not None:
            config["handler"] = self._handler
        if self._async is not None:
            config["async"] = self._async
        if self._timeout is not None:
            config["timeout"] = self._timeout
        return config


def lifecycle_hook(event: HookEvent) -> LifecycleHookBuilder:
    """Create a lifecycle hook configuration."""
    return LifecycleHookBuilder(event)


def learning_hooks(suggest: bool = False, learn: bool = False) -> List[LifecycleHookConfig]:
    """The built-in learning hooks, attached to the events each one runs on.

    suggest: before each turn, add the team's matching skills, knowledge and apps to context.
    learn: every 10th user turn and before compaction, save reusable knowledge from the
        conversation to the team's registry, deduplicated. Runs on the agent's own model, and
        only for chats by the agent's owning team.
    """
    hooks: List[LifecycleHookConfig] = []
    if suggest:
        hooks.append(lifecycle_hook(HookEvent.TURN_START).builtin(BuiltinHook.SUGGEST).build())
    if learn:
        for event in (HookEvent.AGENT_COMPLETE, HookEvent.PRE_COMPACT):
            hooks.append(lifecycle_hook(event).builtin(BuiltinHook.EXTRACT).build())
    return hooks
