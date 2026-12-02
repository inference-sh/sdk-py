"""Payment declined errors and agent vault binding (go/models v0.8.220 / v0.45.0).

Saved-card charges that the bank rejects surface as payment_declined (400), not
402 payment_method_required. Agents may pin a team vault so runs take logins from
that vault instead of the runner's own.
"""

from typing import Optional, get_type_hints

from inferencesh.models.errors import APIError
from inferencesh.types import AgentConfigInput, AgentVersionDTO, ErrorCode


def test_payment_declined_error_wire_value():
    assert ErrorCode.PAYMENT_DECLINED.value == "payment_declined"
    assert ErrorCode.PAYMENT_DECLINED == "payment_declined"
    assert "PAYMENT_DECLINED" in ErrorCode.__members__


def test_payment_declined_follows_payment_method_required_in_enum():
    """Billing-related codes stay adjacent for client switch tables."""
    members = list(ErrorCode)
    method_idx = members.index(ErrorCode.PAYMENT_METHOD_REQUIRED)
    declined_idx = members.index(ErrorCode.PAYMENT_DECLINED)
    assert declined_idx == method_idx + 1


def test_api_error_code_reads_payment_declined_from_problem_json():
    body = (
        '{"type":"https://api.inference.sh/errors/payment_declined",'
        '"status":400,"detail":"card declined"}'
    )
    err = APIError(400, "card declined", response_body=body)
    assert err.code == ErrorCode.PAYMENT_DECLINED


def test_agent_config_input_vault_optional_team_scoped():
    hints = get_type_hints(AgentConfigInput)
    assert hints["vault"] == Optional[str]

    config: AgentConfigInput = {
        "name": "support-bot",
        "vault": "vault_01TEAM",
    }
    assert config["vault"] == "vault_01TEAM"

    without_vault: AgentConfigInput = {"name": "ephemeral"}
    assert "vault" not in without_vault


def test_agent_version_dto_vault_published_shape():
    hints = get_type_hints(AgentVersionDTO)
    assert hints["vault"] == Optional[str]

    version: AgentVersionDTO = {
        "id": "ver_agent_vault",
        "vault": "vault_01TEAM",
    }
    assert version["vault"] == "vault_01TEAM"