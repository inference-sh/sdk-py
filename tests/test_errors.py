"""Tests for structured API error types."""

from inferencesh.models.errors import (
    APIError,
    RequirementError,
    RequirementsNotMetError,
    SessionEndedError,
    SessionExpiredError,
    SessionNotFoundError,
    SetupAction,
    WorkerLostError,
)
from inferencesh.types import ErrorCode


class TestSetupAction:
    def test_from_dict_none(self):
        assert SetupAction.from_dict(None) is None

    def test_from_dict_parses_fields(self):
        action = SetupAction.from_dict({
            "type": "connect",
            "provider": "github",
            "scopes": ["repo:read"],
        })
        assert action.type == "connect"
        assert action.provider == "github"
        assert action.scopes == ["repo:read"]

    def test_from_dict_parses_provider_name_and_scope_descriptions(self):
        """412 setup actions include UI labels from latest API payloads."""
        action = SetupAction.from_dict({
            "type": "add_scopes",
            "provider": "google",
            "provider_name": "Google Workspace",
            "scopes": ["https://www.googleapis.com/auth/drive.readonly"],
            "scope_descriptions": {
                "https://www.googleapis.com/auth/drive.readonly": "Read files in Google Drive",
            },
        })
        assert action.provider_name == "Google Workspace"
        assert action.scope_descriptions["https://www.googleapis.com/auth/drive.readonly"].startswith(
            "Read files"
        )


    def test_from_dict_parses_secrets_provider_website_and_instructions(self):
        """add_secret actions in 412 payloads carry the keys, the logo site and how-to text."""
        action = SetupAction.from_dict({
            "type": "add_secret",
            "provider": "acme",
            "secrets": ["ACME_API_KEY", "ACME_ORG_ID"],
            "provider_website": "https://acme.example",
            "instructions": "Create a key at [Acme](https://acme.example/keys).",
        })
        assert action.secrets == ["ACME_API_KEY", "ACME_ORG_ID"]
        assert action.provider_website == "https://acme.example"
        assert action.instructions == "Create a key at [Acme](https://acme.example/keys)."

    def test_from_dict_parses_or_alternate_setup_action(self):
        """Slack requirements may offer connect or pasting a bot token (SetupAction.or)."""
        action = SetupAction.from_dict({
            "type": "connect",
            "provider": "slack",
            "provider_name": "Slack",
            "or": {
                "type": "add_secret",
                "provider": "slack",
                "secrets": ["SLACK_BOT_TOKEN"],
                "instructions": "Paste a bot token from the Slack app settings.",
            },
        })
        assert action.type == "connect"
        assert action.provider == "slack"
        assert action.or_ is not None
        assert action.or_.type == "add_secret"
        assert action.or_.secrets == ["SLACK_BOT_TOKEN"]
        assert action.or_.instructions.startswith("Paste a bot token")

class TestRequirementError:
    def test_from_dict_with_nested_action(self):
        err = RequirementError.from_dict({
            "type": "credential",
            "key": "github",
            "message": "Connect GitHub",
            "action": {"type": "connect", "provider": "github"},
        })
        assert err.type == "credential"
        assert err.key == "github"
        assert err.message == "Connect GitHub"
        assert err.action is not None
        assert err.action.provider == "github"

    def test_from_dict_propagates_setup_action_ui_fields(self):
        """RequirementError must preserve provider_name and scope_descriptions from 412 payloads."""
        err = RequirementError.from_dict({
            "type": "scope",
            "key": "drive.readonly",
            "message": "Grant Google Drive read scope",
            "action": {
                "type": "add_scopes",
                "provider": "google",
                "provider_name": "Google Workspace",
                "scopes": ["https://www.googleapis.com/auth/drive.readonly"],
                "scope_descriptions": {
                    "https://www.googleapis.com/auth/drive.readonly": "Read files in Google Drive",
                },
            },
        })
        assert err.action is not None
        assert err.action.provider_name == "Google Workspace"
        assert err.action.scope_descriptions["https://www.googleapis.com/auth/drive.readonly"].startswith(
            "Read files"
        )

    def test_from_dict_propagates_add_secret_setup_action_fields(self):
        """RequirementError nesting must keep secret keys, provider site and how-to copy."""
        err = RequirementError.from_dict({
            "type": "secret",
            "key": "acme",
            "message": "Add Acme API keys",
            "action": {
                "type": "add_secret",
                "provider": "acme",
                "secrets": ["ACME_API_KEY", "ACME_ORG_ID"],
                "provider_website": "https://acme.example",
                "instructions": "Create a key at [Acme](https://acme.example/keys).",
            },
        })
        assert err.action is not None
        assert err.action.secrets == ["ACME_API_KEY", "ACME_ORG_ID"]
        assert err.action.provider_website == "https://acme.example"
        assert err.action.instructions.startswith("Create a key")


class TestRequirementsNotMetError:
    def test_from_response_builds_errors(self):
        exc = RequirementsNotMetError.from_response({
            "errors": [
                {
                    "type": "secret",
                    "key": "OPENAI_API_KEY",
                    "message": "Add OPENAI_API_KEY",
                },
            ],
        })
        assert exc.status_code == 412
        assert len(exc.errors) == 1
        assert exc.errors[0].key == "OPENAI_API_KEY"
        assert str(exc) == "Add OPENAI_API_KEY"

    def test_from_response_preserves_add_secret_setup_action(self):
        """412 app-run payloads expose add_secret metadata on nested requirement errors."""
        exc = RequirementsNotMetError.from_response({
            "errors": [
                {
                    "type": "secret",
                    "key": "acme",
                    "message": "Add Acme API keys",
                    "action": {
                        "type": "add_secret",
                        "provider": "acme",
                        "secrets": ["ACME_API_KEY"],
                        "provider_website": "https://acme.example",
                        "instructions": "Sign up and copy your API key.",
                    },
                },
            ],
        })
        action = exc.errors[0].action
        assert action is not None
        assert action.type == "add_secret"
        assert action.secrets == ["ACME_API_KEY"]
        assert action.provider_website == "https://acme.example"
        assert action.instructions == "Sign up and copy your API key."

    def test_empty_errors_uses_default_message(self):
        exc = RequirementsNotMetError([], status_code=412)
        assert str(exc) == "requirements not met"

    def test_repr_includes_errors(self):
        err = RequirementError.from_dict({
            "type": "secret",
            "key": "KEY",
            "message": "missing",
        })
        exc = RequirementsNotMetError([err])
        assert "RequirementsNotMetError" in repr(exc)
        assert "KEY" in repr(exc)


class TestSessionErrors:
    def test_session_not_found_repr(self):
        err = SessionNotFoundError("sess_x")
        assert err.status_code == 404
        assert err.session_id == "sess_x"
        assert "sess_x" in repr(err)

    def test_session_expired_repr(self):
        err = SessionExpiredError("sess_y")
        assert err.status_code == 410
        assert repr(err) == "SessionExpiredError(session_id='sess_y')"

    def test_session_ended_repr(self):
        err = SessionEndedError("sess_z")
        assert err.status_code == 410
        assert repr(err) == "SessionEndedError(session_id='sess_z')"

    def test_worker_lost_repr(self):
        err = WorkerLostError("sess_w")
        assert err.status_code == 500
        assert repr(err) == "WorkerLostError(session_id='sess_w')"


def test_api_error_repr():
    err = APIError(500, "internal error", response_body='{"detail":"boom"}')
    assert err.status_code == 500
    assert "internal error" in repr(err)


def test_api_error_code_from_problem_type():
    from inferencesh.types import ErrorCode

    body = '{"type":"https://api.inference.sh/errors/requires_sign_in","status":403,"detail":"sign in"}'
    err = APIError(403, "sign in", response_body=body)
    assert err.code == ErrorCode.REQUIRES_SIGN_IN


def test_api_error_code_legacy_and_absent():
    assert APIError(400, "x", response_body='{"error":{"code":"validation_error"}}').code == "validation_error"
    assert APIError(500, "x", response_body='{"type":"about:blank"}').code is None
    assert APIError(500, "x", response_body="not json").code is None
    assert APIError(500, "x").code is None


class TestScopeErrorCodes:
    def test_error_codes_for_sign_in_scope_and_admin_elevation(self):
        assert ErrorCode.REQUIRES_SIGN_IN.value == "requires_sign_in"
        assert ErrorCode.INSUFFICIENT_SCOPE.value == "insufficient_scope"
        assert ErrorCode.ADMIN_SCOPES_NOT_APPROVED.value == "admin_scopes_not_approved"
        assert ErrorCode.ADMIN_SESSION_REQUIRED.value == "admin_session_required"
        assert ErrorCode.BROWSER_SESSION_REQUIRED.value == "browser_session_required"

    def test_api_error_code_reads_insufficient_scope_from_problem_json(self):
        body = (
            '{"type":"https://api.inference.sh/errors/insufficient_scope",'
            '"status":403,"detail":"missing scope","meta":{"required_scope":"approvals:write"}}'
        )
        err = APIError(403, "missing scope", response_body=body)
        assert err.code == ErrorCode.INSUFFICIENT_SCOPE
