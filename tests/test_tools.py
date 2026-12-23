"""Tests for the tool builder fluent API."""

import json

import pytest

from inferencesh.tools import (
    tool,
    app_tool,
    agent_tool,
    webhook_tool,
    http_tool,
    call_tool,
    mcp_tool,
    internal_tools,
    string,
    number,
    integer,
    boolean,
    enum_of,
    obj,
    array,
    optional,
)
from inferencesh.types import ToolType


class TestSchemaHelpers:
    """Tests for schema helper functions."""

    def test_string_without_description(self):
        schema = string()
        assert schema == {"type": "string"}

    def test_string_with_description(self):
        schema = string("User name")
        assert schema == {"type": "string", "description": "User name"}

    def test_number(self):
        assert number() == {"type": "number"}
        assert number("Temperature") == {"type": "number", "description": "Temperature"}

    def test_integer(self):
        assert integer() == {"type": "integer"}
        assert integer("Age") == {"type": "integer", "description": "Age"}

    def test_boolean(self):
        assert boolean() == {"type": "boolean"}
        assert boolean("Is active") == {"type": "boolean", "description": "Is active"}

    def test_enum_of(self):
        schema = enum_of(["low", "medium", "high"])
        assert schema == {"type": "string", "enum": ["low", "medium", "high"]}

    def test_enum_of_with_description(self):
        schema = enum_of(["a", "b"], "Priority level")
        assert schema == {"type": "string", "enum": ["a", "b"], "description": "Priority level"}

    def test_obj(self):
        schema = obj({
            "name": string("Name"),
            "age": integer("Age"),
        })
        assert schema == {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Name"},
                "age": {"type": "integer", "description": "Age"},
            },
        }

    def test_obj_with_description(self):
        schema = obj({"x": number()}, "Coordinates")
        assert schema["description"] == "Coordinates"

    def test_array(self):
        schema = array(string("Tag"))
        assert schema == {
            "type": "array",
            "items": {"type": "string", "description": "Tag"},
        }

    def test_array_with_description(self):
        schema = array(integer(), "List of IDs")
        assert schema == {
            "type": "array",
            "items": {"type": "integer"},
            "description": "List of IDs",
        }

    def test_optional(self):
        schema = optional(string("Optional field"))
        assert schema == {"type": "string", "description": "Optional field", "optional": True}

    def test_optional_preserves_properties(self):
        schema = optional(enum_of(["a", "b"], "Choice"))
        assert schema["enum"] == ["a", "b"]
        assert schema["optional"] is True


class TestClientToolBuilder:
    """Tests for client tool builder."""

    def test_minimal_tool(self):
        t = tool("my_tool").build()
        assert t["name"] == "my_tool"
        assert t["display_name"] == "my_tool"
        assert t["description"] == ""
        assert t["type"] == "client"
        assert t["client"]["input_schema"] == {
            "type": "object",
            "properties": {},
            "required": [],
        }

    def test_tool_with_description(self):
        t = tool("greet").describe("Says hello").build()
        assert t["description"] == "Says hello"

    def test_tool_with_display_name(self):
        t = tool("get_data").display("Get Data").build()
        assert t["display_name"] == "Get Data"

    def test_tool_with_parameters(self):
        t = (
            tool("add")
            .param("a", number("First number"))
            .param("b", number("Second number"))
            .build()
        )

        assert t["client"]["input_schema"] == {
            "type": "object",
            "properties": {
                "a": {"type": "number", "description": "First number"},
                "b": {"type": "number", "description": "Second number"},
            },
            "required": ["a", "b"],
        }

    def test_optional_parameters(self):
        t = (
            tool("search")
            .param("query", string("Search query"))
            .param("limit", optional(integer("Max results")))
            .build()
        )

        assert t["client"]["input_schema"]["required"] == ["query"]
        assert "limit" in t["client"]["input_schema"]["properties"]

    def test_tool_require_approval_defaults_false(self):
        t = tool("safe").build()
        assert t["require_approval"] is False

    def test_tool_with_require_approval(self):
        t = tool("dangerous").require_approval().build()
        assert t["require_approval"] is True

    def test_display_name_method(self):
        t = tool("my_tool").display_name("My Tool").build()
        assert t["display_name"] == "My Tool"

    def test_handler_returns_schema_and_callable(self):
        def handle(args):
            return f"ok:{args['x']}"

        client_tool = tool("echo").param("x", string()).handler(handle)
        assert client_tool["schema"]["name"] == "echo"
        assert client_tool["handler"] is handle
        assert client_tool["handler"]({"x": "1"}) == "ok:1"

    def test_nested_object_parameters(self):
        t = (
            tool("create_user")
            .param("user", obj({
                "name": string("Name"),
                "email": string("Email"),
            }, "User data"))
            .build()
        )

        schema = t["client"]["input_schema"]
        assert schema["properties"]["user"]["type"] == "object"
        assert "name" in schema["properties"]["user"]["properties"]
        assert "email" in schema["properties"]["user"]["properties"]
        assert schema["properties"]["user"]["required"] == ["name", "email"]

    def test_nested_object_required_with_optional_fields(self):
        t = (
            tool("update_user")
            .param("user", obj({
                "name": string("Name"),
                "bio": optional(string("Bio")),
            }))
            .build()
        )

        user_prop = t["client"]["input_schema"]["properties"]["user"]
        assert user_prop["required"] == ["name"]
        # optional key should be stripped from nested properties
        assert "optional" not in user_prop["properties"]["bio"]

    def test_array_parameters(self):
        t = (
            tool("process_items")
            .param("items", array(string("Item"), "List of items"))
            .build()
        )

        assert t["client"]["input_schema"]["properties"]["items"]["type"] == "array"
        assert t["client"]["input_schema"]["properties"]["items"]["items"]["type"] == "string"


class TestAppToolBuilder:
    """Tests for app tool builder."""

    def test_creates_app_tool(self):
        t = (
            app_tool("generate", "infsh/flux@v1.0")
            .describe("Generate image")
            .build()
        )

        assert t["type"] == "app"
        assert t["app"] == {"ref": "infsh/flux@v1.0"}
        assert t["description"] == "Generate image"

    def test_app_tool_with_latest_version(self):
        t = app_tool("browse", "my-org/browser@latest").build()
        assert t["app"] == {"ref": "my-org/browser@latest"}

    def test_app_tool_with_function(self):
        t = app_tool("upscale", "infsh/sdxl@v1").function("upscale").build()
        assert t["app"] == {"ref": "infsh/sdxl@v1", "function": "upscale"}

    def test_app_tool_with_session_enabled(self):
        t = app_tool("browser", "infsh/browser-use@v1").session_enabled().build()
        assert t["app"] == {"ref": "infsh/browser-use@v1", "session_enabled": True}

    def test_app_tool_with_all_options(self):
        t = (
            app_tool("chat", "infsh/chatbot@v1")
            .function("stream")
            .session_enabled()
            .setup({"api_key": "secret"})
            .input({"temperature": 0.7})
            .build()
        )
        assert t["app"] == {
            "ref": "infsh/chatbot@v1",
            "function": "stream",
            "session_enabled": True,
            "setup": {"api_key": "secret"},
            "input": {"temperature": 0.7},
        }

    def test_app_tool_with_parameters(self):
        t = (
            app_tool("fetch", "infsh/fetch@v1")
            .param("url", string("URL to fetch"))
            .build()
        )

        assert t["name"] == "fetch"

    def test_app_tool_with_setup(self):
        t = (
            app_tool("transcribe", "infsh/whisper@latest")
            .describe("Transcribe audio")
            .setup({"model": "large-v3", "language": "auto"})
            .build()
        )

        assert t["app"] == {"ref": "infsh/whisper@latest", "setup": {"model": "large-v3", "language": "auto"}}

    def test_app_tool_with_input(self):
        t = (
            app_tool("transcribe", "infsh/whisper@latest")
            .input({"timestamps": True, "format": "srt"})
            .build()
        )

        assert t["app"] == {"ref": "infsh/whisper@latest", "input": {"timestamps": True, "format": "srt"}}

    def test_app_tool_with_setup_and_input(self):
        t = (
            app_tool("transcribe", "infsh/whisper@latest")
            .describe("Transcribe audio to text")
            .setup({"model": "large-v3"})
            .input({"timestamps": True})
            .build()
        )

        assert t["app"]["ref"] == "infsh/whisper@latest"
        assert t["app"]["setup"] == {"model": "large-v3"}
        assert t["app"]["input"] == {"timestamps": True}


class TestAgentToolBuilder:
    """Tests for agent tool builder."""

    def test_creates_agent_tool(self):
        t = (
            agent_tool("research", "acme/researcher@v2")
            .describe("Research a topic")
            .build()
        )

        assert t["type"] == "agent"
        assert t["agent"] == {"ref": "acme/researcher@v2"}

    def test_agent_tool_with_display_and_approval(self):
        t = (
            agent_tool("coder", "infsh/code-agent@latest")
            .display("Code Assistant")
            .require_approval()
            .build()
        )

        assert t["display_name"] == "Code Assistant"
        assert t["require_approval"] is True


class TestWebhookToolBuilder:
    """Tests for webhook tool builder."""

    def test_creates_webhook_tool(self):
        t = (
            webhook_tool("notify", "https://api.example.com/webhook")
            .describe("Send notification")
            .build()
        )

        assert t["type"] == "hook"
        assert t["hook"]["url"] == "https://api.example.com/webhook"
        assert t["description"] == "Send notification"

    def test_webhook_with_secret(self):
        t = (
            webhook_tool("slack", "https://hooks.slack.com/services/xxx")
            .secret("SLACK_SECRET")
            .build()
        )

        assert t["hook"]["secret"] == "SLACK_SECRET"

    def test_webhook_generates_input_schema(self):
        t = (
            webhook_tool("send", "https://api.example.com")
            .param("message", string("Message"))
            .param("priority", optional(enum_of(["low", "high"])))
            .build()
        )

        assert t["hook"]["input_schema"] == {
            "type": "object",
            "properties": {
                "message": {"type": "string", "description": "Message"},
                "priority": {"type": "string", "enum": ["low", "high"]},
            },
            "required": ["message"],
        }


class TestHTTPToolBuilder:
    """Tests for HTTP / call tool builders."""

    def test_creates_http_tool(self):
        t = (
            http_tool("fetch_data", "https://api.example.com/data")
            .describe("Fetch remote data")
            .build()
        )

        assert t["type"] == ToolType.HTTP
        assert t["http"]["url"] == "https://api.example.com/data"
        assert t["description"] == "Fetch remote data"
        assert t["http"]["method"] is None  # POST is omitted

    def test_call_tool_is_http_builder_alias(self):
        t_http = http_tool("x", "https://example.com").build()
        t_call = call_tool("x", "https://example.com").build()
        assert t_call == t_http

    def test_non_post_method(self):
        t = http_tool("read", "https://api.example.com").method("GET").build()
        assert t["http"]["method"] == "GET"

    def test_credential_auth_is_provider_only(self):
        """Credential auth uses the runner's own login; there is no connection pin (INF-1012)."""
        t = http_tool("gh", "https://api.github.com/user").auth(credential="github").build()
        auth = t["http"]["auth"]
        assert json.loads(json.dumps(auth)) == {"type": "credential", "provider": "github"}
        assert "credential_id" not in auth

    def test_credential_auth_rejects_credential_id(self):
        with pytest.raises(TypeError, match="credential_id"):
            http_tool("gh", "https://api.github.com/user").auth(
                credential="github", credential_id="cred-42"
            )

    def test_http_auth_rejects_integration_keyword_aliases(self):
        with pytest.raises(TypeError, match="integration"):
            http_tool("gh", "https://api.github.com/user").auth(
                integration="github",
                integration_id="int-42",
            )

    def test_api_key_auth(self):
        t = http_tool("svc", "https://api.example.com").auth(api_key="MY_KEY").build()
        assert t["http"]["auth"] == {
            "type": "api_key",
            "secret": "MY_KEY",
            "header": "X-API-Key",
        }

    def test_bearer_auth(self):
        t = http_tool("svc", "https://api.example.com").auth(bearer="TOKEN").build()
        assert t["http"]["auth"] == {"type": "bearer", "secret": "TOKEN"}

    @pytest.mark.parametrize(
        "builder, expected_auth",
        [
            (
                lambda: http_tool("gh", "https://api.github.com/user").auth(credential="github"),
                {"type": "credential", "provider": "github"},
            ),
            (
                lambda: http_tool("svc", "https://api.example.com").auth(api_key="MY_KEY"),
                {"type": "api_key", "secret": "MY_KEY", "header": "X-API-Key"},
            ),
            (
                lambda: http_tool("svc", "https://api.example.com").auth(bearer="TOKEN"),
                {"type": "bearer", "secret": "TOKEN"},
            ),
        ],
    )
    def test_http_auth_serializes_with_tool_auth_type_enums(self, builder, expected_auth):
        """HTTPToolBuilder stores ToolAuthType enums; wire JSON must stay string-typed."""
        auth = builder().build()["http"]["auth"]
        assert auth == expected_auth
        assert json.loads(json.dumps(auth)) == expected_auth

    def test_static_headers_and_params(self):
        t = (
            http_tool("notify", "https://api.example.com/hook")
            .header("X-Custom", "value")
            .param("message", string("Message body"))
            .build()
        )

        assert t["http"]["headers"] == {"X-Custom": "value"}
        assert t["http"]["input_schema"]["required"] == ["message"]


class TestMCPToolBuilder:
    """Tests for MCP connector tool builder."""

    def test_mcp_tool_wire_shape_is_server_and_tool_name(self):
        tool_def = mcp_tool("web_search", tool_name="search", server="exa").build()
        wire = json.loads(json.dumps(tool_def))
        assert wire["type"] == "mcp"
        assert wire["mcp"] == {"server": "exa", "tool_name": "search"}

    def test_creates_mcp_tool(self):
        t = (
            mcp_tool("web_search", tool_name="search", server="exa")
            .describe("Search the web via MCP")
            .build()
        )

        assert t["type"] == ToolType.MCP
        assert t["type"].value == "mcp"
        assert t["mcp"] == {"server": "exa", "tool_name": "search"}
        assert t["description"] == "Search the web via MCP"

    def test_mcp_tool_rejects_credential_id(self):
        with pytest.raises(TypeError, match="credential_id"):
            mcp_tool("web_search", tool_name="search", server="exa", credential_id="cred-42")

    def test_mcp_tool_rejects_positional_form(self):
        with pytest.raises(TypeError):
            mcp_tool("web_search", "cred-42", "search")
        with pytest.raises(TypeError):
            mcp_tool("web_search", "exa")

    def test_mcp_tool_rejects_integration_id_keyword(self):
        with pytest.raises(TypeError, match="integration_id"):
            mcp_tool("web_search", integration_id="int-abc", tool_name="search", server="exa")

    def test_mcp_tool_requires_server_and_tool_name(self):
        with pytest.raises(ValueError, match="server"):
            mcp_tool("web_search", tool_name="search")
        with pytest.raises(ValueError, match="server"):
            mcp_tool("web_search", tool_name="search", server="")
        with pytest.raises(ValueError, match="tool_name"):
            mcp_tool("web_search", server="exa")

    def test_mcp_tool_with_display_and_approval(self):
        t = (
            mcp_tool("run_query", server="db-mcp", tool_name="query")
            .display("Run Query")
            .require_approval()
            .build()
        )

        assert t["display_name"] == "Run Query"
        assert t["require_approval"] is True


class TestInternalToolsBuilder:
    """Tests for internal tools builder."""

    def test_empty_config_by_default(self):
        config = internal_tools().build()
        assert config == {}

    def test_enable_plan(self):
        config = internal_tools().plan().build()
        assert config == {"plan": True}

    def test_enable_memory(self):
        config = internal_tools().memory().build()
        assert config == {"memory": True}

    def test_enable_widget(self):
        config = internal_tools().widget().build()
        assert config == {"widget": True}

    def test_enable_finish(self):
        config = internal_tools().finish().build()
        assert config == {"finish": True}

    def test_opt_in_categories(self):
        config = internal_tools().meta().artifact().agent().remote().knowledge().skills(False).build()
        assert config == {
            "meta": True, "artifact": True, "agent": True,
            "remote": True, "knowledge": True, "skills": False,
        }

    def test_all_leaves_opt_in_categories_unset(self):
        config = internal_tools().all().build()
        assert "knowledge" not in config and "agent" not in config

    def test_skills_enabled_by_default_when_called(self):
        config = internal_tools().skills().build()
        assert config == {"skills": True}

    def test_none_does_not_touch_opt_in_categories(self):
        """none() only clears legacy flags; meta/agent/knowledge stay server-default unless set."""
        config = internal_tools().meta().knowledge().none().build()
        assert config == {
            "plan": False,
            "memory": False,
            "widget": False,
            "finish": False,
            "meta": True,
            "knowledge": True,
        }

    def test_chain_multiple_enables(self):
        config = internal_tools().plan().memory().widget().build()
        assert config == {"plan": True, "memory": True, "widget": True}

    def test_all_enables_everything(self):
        config = internal_tools().all().build()
        assert config == {"plan": True, "memory": True, "widget": True, "finish": True}

    def test_builder_does_not_surface_deprecated_host_context(self):
        """host_context is ignored by the platform; SDK must not offer a toggle."""
        assert not hasattr(internal_tools(), "host_context")
        config = internal_tools().all().build()
        assert "host_context" not in config

    def test_none_disables_everything(self):
        config = internal_tools().none().build()
        assert config == {"plan": False, "memory": False, "widget": False, "finish": False}

    def test_explicit_disable(self):
        config = internal_tools().plan(False).memory(True).build()
        assert config == {"plan": False, "memory": True}

    def test_enable_wait(self):
        config = internal_tools().wait().build()
        assert config == {"wait": True}

    def test_disable_wait(self):
        config = internal_tools().wait(False).build()
        assert config == {"wait": False}

    def test_enable_credentials(self):
        config = internal_tools().credentials().build()
        assert config == {"credentials": True}

    def test_disable_credentials(self):
        config = internal_tools().credentials(False).build()
        assert config == {"credentials": False}

    def test_enable_jobs(self):
        config = internal_tools().jobs().build()
        assert config == {"jobs": True}

    def test_disable_jobs(self):
        config = internal_tools().jobs(False).build()
        assert config == {"jobs": False}

    def test_view(self):
        assert internal_tools().view().build() == {"view": True}
        assert internal_tools().view(False).build() == {"view": False}
        assert "view" not in internal_tools().all().build()
        assert internal_tools().view().none().build()["view"] is True

    def test_all_and_none_leave_jobs_unset(self):
        assert "jobs" not in internal_tools().all().build()
        assert internal_tools().jobs().none().build()["jobs"] is True

    def test_all_and_none_leave_wait_and_credentials_unset(self):
        assert "wait" not in internal_tools().all().build()
        assert "credentials" not in internal_tools().none().build()
        config = internal_tools().wait().credentials().none().build()
        assert config["wait"] is True and config["credentials"] is True


class TestFluentAPIChaining:
    """Tests for full fluent API chains."""

    def test_full_fluent_chain(self):
        t = (
            tool("complex")
            .display("Complex Tool")
            .describe("A complex tool with many params")
            .param("name", string("Name"))
            .param("count", integer("Count"))
            .param("options", optional(obj({
                "verbose": boolean("Verbose mode"),
                "tags": array(string("Tag")),
            })))
            .require_approval()
            .build()
        )

        assert t["name"] == "complex"
        assert t["display_name"] == "Complex Tool"
        assert t["description"] == "A complex tool with many params"
        assert t["require_approval"] is True
        assert t["client"]["input_schema"]["required"] == ["name", "count"]


class TestLearningHooks:
    """Builtin hooks and the learning_hooks helper."""

    def test_builtin_handler(self):
        from inferencesh.tools import lifecycle_hook
        from inferencesh.types import BuiltinHook, HookEvent

        config = lifecycle_hook(HookEvent.TURN_START).builtin(BuiltinHook.SUGGEST).build()
        assert config == {"event": HookEvent.TURN_START, "type": "builtin", "handler": "suggest"}

    def test_learning_hooks_off_by_default(self):
        from inferencesh.tools import learning_hooks

        assert learning_hooks() == []

    def test_learning_hooks_attach_each_builtin_to_its_events(self):
        from inferencesh.tools import learning_hooks

        hooks = learning_hooks(suggest=True, learn=True)
        assert [(h["event"], h["handler"]) for h in hooks] == [
            ("agent.turn_start", "suggest"),
            ("agent.complete", "extract"),
            ("agent.pre_compact", "extract"),
        ]

    def test_learning_hooks_suggest_only(self):
        from inferencesh.tools import learning_hooks

        hooks = learning_hooks(suggest=True)
        assert len(hooks) == 1
        assert hooks[0]["event"] == "agent.turn_start"
        assert hooks[0]["handler"] == "suggest"

    def test_learning_hooks_learn_only(self):
        from inferencesh.tools import learning_hooks

        hooks = learning_hooks(learn=True)
        assert len(hooks) == 2
        assert all(h["handler"] == "extract" for h in hooks)
