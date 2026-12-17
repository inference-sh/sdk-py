"""Contract guards for scope-grant wire types (models v0.8.232)."""

from typing import get_type_hints

from inferencesh.types import (
    ApiKeyScopeGrantRequest,
    DeviceAuthDenyRequest,
    DeviceAuthDenyResponse,
    DeviceAuthPollResponse,
    ErrorCode,
    OAuthAuthorizeInfoResponse,
    ScopeGrantRequest,
    ScopeGrantResponse,
    ScopeRefusedMeta,
    StepUpAction,
)


def test_error_code_nothing_to_grant_wire_value():
    assert ErrorCode.NOTHING_TO_GRANT.value == "nothing_to_grant"


def test_step_up_scope_grant_wire_values():
    assert StepUpAction.STEP_UP_SCOPE_GRANT_APPROVE.value == "scope_grant_approve"
    assert StepUpAction.STEP_UP_API_KEY_SCOPE_GRANT.value == "apikey_scope_grant"


def test_scope_grant_request_response_fields():
    assert "scopes" in get_type_hints(ScopeGrantRequest)
    assert {
        "user_code", "device_code", "poll_url", "approve_url",
        "expires_in", "interval", "requested_scopes",
    } <= set(get_type_hints(ScopeGrantResponse))
    assert "add" in get_type_hints(ApiKeyScopeGrantRequest)


def test_deny_and_poll_fields():
    assert "code" in get_type_hints(DeviceAuthDenyRequest)
    assert "denied" in get_type_hints(DeviceAuthDenyResponse)
    assert "granted_scopes" in get_type_hints(DeviceAuthPollResponse)


def test_scope_refused_meta_and_oauth_info_fields():
    hints = get_type_hints(ScopeRefusedMeta)
    assert "required_scope" in hints and "api_key_id" in hints
    assert "already_granted" in get_type_hints(OAuthAuthorizeInfoResponse)
