"""Credential host binding, secret-send interrupts, and staff view (v0.44.0 / go-models v0.8.218).

Pins egress host rules on credentials and secrets, expanded SecretSend approval payloads,
SetupAction.or alternates, AuthMethod key checks, and new scopes/error codes clients must
handle without silent typegen drift.
"""

from typing import Dict, List, Optional, get_type_hints

from inferencesh.types import (
    AlwaysAllowOptionDTO,
    AlwaysAllowOptionsDTO,
    AuthMethod,
    AuthMethodKeyCheck,
    CreateFormRequest,
    CredentialConfigDTO,
    CredentialConnectRequest,
    CredentialConnectResponse,
    CredentialDTO,
    CredentialHosts,
    CredentialMethodDTO,
    EgressGrantReason,
    EngineCapability,
    ErrorCode,
    FormDTO,
    InterruptResourceType,
    NotificationType,
    Scope,
    SecretCreateRequest,
    SecretRequirement,
    SecretFieldConfig,
    SecretSendDTO,
    SecretUpdateRequest,
    SetupAction,
    StaffViewAvailableMeta,
    UpdateFormRequest,
)


def test_credential_hosts_shape_sign_and_bot_hosts():
    hints = get_type_hints(CredentialHosts)
    assert hints["hosts"] == List[str]
    assert hints["sign"] == Dict[str, List[str]]
    assert hints["bot"] == List[str]

    hosts: CredentialHosts = {
        "hosts": ["api.slack.com"],
        "sign": {"sigv4": [".amazonaws.com"]},
        "bot": ["hooks.slack.com"],
    }
    assert hosts["sign"]["sigv4"][0].startswith(".")


def test_credential_connect_carries_vault_hosts_and_connect_scopes():
    connect_hints = get_type_hints(CredentialConnectRequest)
    assert connect_hints["vault_id"] is str
    assert connect_hints["hosts"] == Optional[CredentialHosts]

    response_hints = get_type_hints(CredentialConnectResponse)
    assert response_hints["scopes"] == List[str]

    req: CredentialConnectRequest = {
        "provider": "github",
        "vault_id": "vault_team",
        "hosts": {"hosts": [".github.com"]},
    }
    assert req["vault_id"] == "vault_team"


def test_secret_create_update_and_requirement_host_suggestions():
    create_hints = get_type_hints(SecretCreateRequest)
    assert create_hints["hosts"] == List[str]

    update_hints = get_type_hints(SecretUpdateRequest)
    assert update_hints["hosts"] == Optional[List[str]]

    req_hints = get_type_hints(SecretRequirement)
    assert req_hints["hosts"] == List[str]

    suggestion: SecretRequirement = {
        "key": "OPENAI_API_KEY",
        "hosts": ["api.openai.com", ".openai.com"],
    }
    assert len(suggestion["hosts"]) == 2


def test_credential_config_methods_and_personal_app():
    hints = get_type_hints(CredentialConfigDTO)
    assert hints["personal_app"] is bool
    assert hints["methods"] == List[CredentialMethodDTO]

    method_hints = get_type_hints(CredentialMethodDTO)
    assert method_hints["type"] is str
    assert method_hints["fields"] == List[SecretFieldConfig]
    assert method_hints["instructions"] is str


def test_credential_dto_hosts_and_scopes_unconfirmed():
    hints = get_type_hints(CredentialDTO)
    assert hints["scopes_unconfirmed"] is bool
    assert hints["hosts"] == Optional[CredentialHosts]


def test_auth_method_key_check_on_method():
    check_hints = get_type_hints(AuthMethodKeyCheck)
    for field in ("url", "method", "ok", "error", "name", "bot_scopes", "metadata"):
        assert field in check_hints

    method_hints = get_type_hints(AuthMethod)
    assert method_hints["key_check"] == Optional[AuthMethodKeyCheck]
    assert method_hints["instructions"] is str


def test_always_allow_deny_options_and_secret_send_expansion():
    opts_hints = get_type_hints(AlwaysAllowOptionsDTO)
    assert opts_hints["deny_options"] == List[AlwaysAllowOptionDTO]

    send_hints = get_type_hints(SecretSendDTO)
    for field in (
        "subject",
        "subject_name",
        "task_id",
        "sandbox_id",
        "secret",
        "declared_by_app",
    ):
        assert field in send_hints

    payload: SecretSendDTO = {
        "subject": "sandbox:sbx_1",
        "subject_name": "dev-box",
        "secret": "credential:slack",
        "host": "hooks.slack.com",
        "secrets": ["credential:slack"],
        "declared_by_app": True,
    }
    assert payload["declared_by_app"] is True


def test_setup_action_typed_dict_supports_or_alternate():
    hints = get_type_hints(SetupAction)
    assert "or" in hints

    primary: SetupAction = {
        "type": "connect",
        "provider": "slack",
        "or": {
            "type": "add_secret",
            "provider": "slack",
            "secrets": ["SLACK_BOT_TOKEN"],
        },
    }
    assert primary["or"]["type"] == "add_secret"


def test_staff_view_available_error_and_meta():
    assert ErrorCode.STAFF_VIEW_AVAILABLE.value == "staff_view_available"
    members = list(ErrorCode)
    other_idx = members.index(ErrorCode.IN_OTHER_WORKSPACE)
    staff_idx = members.index(ErrorCode.STAFF_VIEW_AVAILABLE)
    assert staff_idx == other_idx + 1

    meta_hints = get_type_hints(StaffViewAvailableMeta)
    assert meta_hints["team_id"] is str


def test_approvals_read_scope_follows_write():
    assert Scope.APPROVALS_READ.value == "approvals:read"
    members = list(Scope)
    write_idx = members.index(Scope.APPROVALS_WRITE)
    read_idx = members.index(Scope.APPROVALS_READ)
    assert read_idx == write_idx + 1


def test_egress_rules_changed_and_host_any_capabilities():
    assert EgressGrantReason.RULES_CHANGED.value == "rules_changed"
    assert EngineCapability.EGRESS_HOST_ANY.value == "egress_host_any"


def test_secret_send_interrupt_resource_type():
    assert (
        InterruptResourceType.INTERRUPT_RESOURCE_SECRET_SEND.value == "secret_send"
    )


def test_form_owner_notification_toggles():
    dto_hints = get_type_hints(FormDTO)
    assert dto_hints["notify_on_submission"] is bool
    assert dto_hints["weekly_digest"] is bool

    create_hints = get_type_hints(CreateFormRequest)
    assert create_hints["notify_on_submission"] is bool
    assert create_hints["weekly_digest"] is bool

    update_hints = get_type_hints(UpdateFormRequest)
    assert update_hints["notify_on_submission"] == Optional[bool]
    assert update_hints["weekly_digest"] == Optional[bool]


def test_notification_types_for_forms_and_approvals():
    assert NotificationType.FORM_SUBMISSION.value == "form_submission"
    assert NotificationType.FORM_DIGEST.value == "form_digest"
    assert NotificationType.APPROVAL_REQUEST.value == "approval_request"
    assert NotificationType.PAYMENT_INCOMPLETE.value == "payment_incomplete"