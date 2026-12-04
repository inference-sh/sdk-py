"""OAuth token_params, staff admin windows, and payment_due (go/models v0.8.221).

Provider catalogs now declare per-grant_type token body fields (Basecamp's
type=web_server on code exchange). Staff browser sessions expose when the
admin action window ends separately from platform power. Billing notifications
gain payment_due for open invoices.
"""

from typing import Dict, Optional, get_type_hints

from inferencesh.types import (
    AdminElevationStatus,
    AuthMethod,
    AuthMethodKind,
    NotificationType,
    StepUpAction,
)


def test_admin_elevation_status_exposes_admin_action_until():
    hints = get_type_hints(AdminElevationStatus)
    assert hints["admin_action_until"] == Optional[str]
    assert hints["admin_power_until"] == Optional[str]

    status: AdminElevationStatus = {
        "admin_power": True,
        "admin_power_until": "2026-12-04T14:00:00Z",
        "admin_action_until": "2026-12-04T14:15:00Z",
    }
    assert status["admin_action_until"].endswith("Z")


def test_auth_method_declares_token_params_by_grant_type():
    hints = get_type_hints(AuthMethod)
    assert hints["token_params"] == Dict[str, Dict[str, str]]
    assert hints["extra_authorize_params"] == Dict[str, str]

    method: AuthMethod = {
        "kind": AuthMethodKind.AUTH_METHOD_O_AUTH2,
        "token_params": {
            "authorization_code": {"type": "web_server"},
            "refresh_token": {"type": "refresh"},
        },
    }
    assert method["token_params"]["authorization_code"]["type"] == "web_server"


def test_notification_type_payment_due_wire_value():
    assert NotificationType.PAYMENT_DUE.value == "payment_due"
    assert NotificationType.PAYMENT_DUE == "payment_due"

    members = list(NotificationType)
    trial_idx = members.index(NotificationType.SUBSCRIPTION_TRIAL_ENDING)
    due_idx = members.index(NotificationType.PAYMENT_DUE)
    welcome_idx = members.index(NotificationType.WELCOME)
    assert due_idx == trial_idx + 1
    assert welcome_idx == due_idx + 1


def test_billing_notification_types_include_payment_due_with_payment_outcomes():
    billing = {
        NotificationType.PAYMENT_SUCCESS.value,
        NotificationType.PAYMENT_FAILED.value,
        NotificationType.PAYMENT_INCOMPLETE.value,
        NotificationType.PAYMENT_DUE.value,
        NotificationType.SUBSCRIPTION_PAYMENT_FAILED.value,
    }
    assert "payment_due" in billing


def test_step_up_admin_window_actions_keep_wire_values():
    assert StepUpAction.STEP_UP_ADMIN_SESSION.value == "admin_session"
    assert StepUpAction.STEP_UP_ADMIN_SENSITIVE.value == "admin_sensitive"
    assert StepUpAction.STEP_UP_ADMIN_ELEVATION_APPROVE.value == "admin_elevation_approve"