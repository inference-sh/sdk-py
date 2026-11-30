"""Agent requirements API + credential mode on sandboxes (api-v1600 / f78dc46).

Agents declare credentials on the version config; GET /agents/{id}/requirements
returns merged slugs with provenance and check status. CredentialRequirement.mode
controls when a sandbox receives a login (auto vs ask). SandboxCredential is now
the same type as CredentialRequirement.
"""

from typing import List, get_type_hints

from inferencesh.types import (
    AgentConfigInput,
    AgentRequirement,
    AgentRequirementsResponse,
    AgentRequirementSource,
    AgentRequirementSourceKind,
    AgentRequirementStatus,
    CredentialRequirement,
    EngineCapability,
    RequirementError,
    RequirementType,
    SandboxCredential,
    SandboxCredentialMode,
)


def test_agent_requirement_source_kind_wire_values():
    assert AgentRequirementSourceKind.AGENT_REQUIREMENT_FROM_AGENT.value == "agent"
    assert AgentRequirementSourceKind.AGENT_REQUIREMENT_FROM_APP.value == "app"
    assert AgentRequirementSourceKind.AGENT_REQUIREMENT_FROM_MCP.value == "mcp"
    assert AgentRequirementSourceKind.AGENT_REQUIREMENT_FROM_HTTP.value == "http"


def test_agent_requirement_status_includes_not_given():
    assert AgentRequirementStatus.AGENT_REQUIREMENT_CONNECTED.value == "connected"
    assert AgentRequirementStatus.AGENT_REQUIREMENT_MISSING.value == "missing"
    assert (
        AgentRequirementStatus.AGENT_REQUIREMENT_MISSING_SCOPES.value == "missing_scopes"
    )
    assert AgentRequirementStatus.AGENT_REQUIREMENT_UNKNOWN.value == "unknown"
    assert AgentRequirementStatus.AGENT_REQUIREMENT_NOT_GIVEN.value == "not_given"


def test_credential_requirement_mode_sandbox_timing():
    hints = get_type_hints(CredentialRequirement)
    assert hints["mode"] is SandboxCredentialMode

    assert SandboxCredentialMode.SANDBOX_CREDENTIAL_AUTO.value == "auto"
    assert SandboxCredentialMode.SANDBOX_CREDENTIAL_ASK.value == "ask"

    auto: CredentialRequirement = {"slug": "anthropic", "mode": SandboxCredentialMode.SANDBOX_CREDENTIAL_AUTO}
    ask: CredentialRequirement = {"slug": "slack", "mode": SandboxCredentialMode.SANDBOX_CREDENTIAL_ASK}
    assert auto["mode"] == SandboxCredentialMode.SANDBOX_CREDENTIAL_AUTO
    assert ask["mode"] == SandboxCredentialMode.SANDBOX_CREDENTIAL_ASK


def test_sandbox_credential_alias_matches_credential_requirement():
    assert SandboxCredential is CredentialRequirement

    cred: SandboxCredential = {
        "slug": "github",
        "optional": False,
        "mode": SandboxCredentialMode.SANDBOX_CREDENTIAL_AUTO,
    }
    assert cred["slug"] == "github"


def test_agent_requirements_response_carries_merged_sources_and_errors():
    hints = get_type_hints(AgentConfigInput)
    assert hints["credentials"] == List[CredentialRequirement]

    response_hints = get_type_hints(AgentRequirementsResponse)
    assert response_hints["requirements"] == List[AgentRequirement]

    source: AgentRequirementSource = {
        "kind": AgentRequirementSourceKind.AGENT_REQUIREMENT_FROM_APP,
        "name": "acme/calendar",
        "tool": "lookup_event",
        "not_given": False,
    }
    error: RequirementError = {
        "type": RequirementType.CREDENTIAL,
        "key": "google.calendar",
        "message": "Connect Google Calendar",
    }
    requirement: AgentRequirement = {
        "requirement": {
            "slug": "google.calendar",
            "mode": SandboxCredentialMode.SANDBOX_CREDENTIAL_ASK,
        },
        "from": [source],
        "status": AgentRequirementStatus.AGENT_REQUIREMENT_MISSING,
        "errors": [error],
    }
    payload: AgentRequirementsResponse = {
        "agent_id": "agt_01",
        "version_id": "ver_01",
        "satisfied": False,
        "requirements": [requirement],
    }
    assert payload["requirements"][0]["from"][0]["kind"] is AgentRequirementSourceKind.AGENT_REQUIREMENT_FROM_APP
    assert payload["requirements"][0]["errors"][0]["key"] == "google.calendar"


def test_engine_egress_capabilities_wire_values():
    assert EngineCapability.EGRESS_FORMS.value == "egress_forms"
    assert EngineCapability.EGRESS_H2.value == "egress_h2"
    assert EngineCapability.EGRESS_HOST_SUFFIX.value == "egress_host_suffix"

    members = list(EngineCapability)
    task_env_idx = members.index(EngineCapability.TASK_ENV)
    forms_idx = members.index(EngineCapability.EGRESS_FORMS)
    assert forms_idx == task_env_idx + 1