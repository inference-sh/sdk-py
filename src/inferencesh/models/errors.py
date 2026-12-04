"""Error types for the inference.sh SDK.

These mirror the Go types in the API:
- RequirementsNotMetError
- RequirementError
- SetupAction
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Dict, List, Optional


@dataclass
class SetupAction:
    """Actionable info for resolving a missing requirement.

    Mirrors Go struct:
        type SetupAction struct {
            Type     string   `json:"type"`               // "add_secret" | "connect" | "add_scopes"
            Provider string   `json:"provider,omitempty"` // For credential actions
            Scopes   []string `json:"scopes,omitempty"`   // Scopes to request
            ...
            Secrets         []string `json:"secrets,omitempty"`
            ProviderWebsite string   `json:"provider_website,omitempty"`
            Instructions    string   `json:"instructions,omitempty"`
        }
    """
    type: str  # "add_secret" | "connect" | "add_scopes"
    provider: Optional[str] = None  # For credential actions
    provider_name: Optional[str] = None  # Human-readable provider label for UIs
    scopes: Optional[List[str]] = None  # Scopes to request
    scope_descriptions: Optional[Dict[str, str]] = None  # Scope URL -> description
    secrets: Optional[List[str]] = None  # Keys to supply for add_secret; saved against provider
    provider_website: Optional[str] = None  # Logo source for a provider the platform does not list
    instructions: Optional[str] = None  # How to get what the provider asks for (markdown)
    or_: Optional['SetupAction'] = None  # Alternate way to meet the requirement (Slack bot token)

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]]) -> Optional['SetupAction']:
        if not data:
            return None
        return cls(
            type=data.get("type", ""),
            provider=data.get("provider"),
            provider_name=data.get("provider_name"),
            scopes=data.get("scopes"),
            scope_descriptions=data.get("scope_descriptions"),
            secrets=data.get("secrets"),
            provider_website=data.get("provider_website"),
            instructions=data.get("instructions"),
            or_=cls.from_dict(data.get("or")),
        )


@dataclass
class RequirementError:
    """A single missing requirement with actionable info.

    Mirrors Go struct:
        type RequirementError struct {
            Type    string       `json:"type"`    // "secret" | "credential" | "scope"
            Key     string       `json:"key"`     // The requirement key that's missing
            Message string       `json:"message"` // Human-readable error message
            Action  *SetupAction `json:"action,omitempty"`
        }
    """
    type: str  # "secret" | "credential" | "scope"
    key: str  # The requirement key that's missing
    message: str  # Human-readable error message
    action: Optional[SetupAction] = None

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> 'RequirementError':
        return cls(
            type=data.get("type", ""),
            key=data.get("key", ""),
            message=data.get("message", ""),
            action=SetupAction.from_dict(data.get("action")),
        )


class RequirementsNotMetError(Exception):
    """Error raised when app requirements (secrets, credentials, scopes) are not met.

    This is raised for HTTP 412 responses that contain structured requirement errors.

    Mirrors Go struct:
        type RequirementsNotMetError struct {
            Errors []RequirementError
        }

    Attributes:
        errors: List of RequirementError objects describing what's missing
        status_code: HTTP status code (412)

    Example:
        ```python
        try:
            task = client.run(params)
        except RequirementsNotMetError as e:
            for err in e.errors:
                print(f"Missing {err.type}: {err.key}")
                if err.action:
                    print(f"  Fix: {err.action.type}")
        ```
    """
    def __init__(self, errors: List[RequirementError], status_code: int = 412):
        self.errors = errors
        self.status_code = status_code
        message = errors[0].message if errors else "requirements not met"
        super().__init__(message)

    @classmethod
    def from_response(cls, data: Dict[str, Any], status_code: int = 412) -> 'RequirementsNotMetError':
        """Create from API response data."""
        errors_data = data.get("errors", [])
        errors = [RequirementError.from_dict(e) for e in errors_data]
        return cls(errors, status_code)

    def __repr__(self) -> str:
        return f"RequirementsNotMetError(errors={self.errors!r})"


class APIError(Exception):
    """General API error with HTTP status and response details.

    Attributes:
        status_code: HTTP status code
        message: Error message
        response_body: Raw response body (if available)
    """
    def __init__(self, status_code: int, message: str, response_body: Optional[str] = None):
        self.status_code = status_code
        self.message = message
        self.response_body = response_body
        super().__init__(f"HTTP {status_code}: {message}")

    @property
    def code(self) -> Optional[str]:
        """The API's error code (an ``ErrorCode`` value such as
        ``"requires_sign_in"``), read from the problem+json ``type``
        (".../errors/<code>") or a legacy ``error.code``; None when the
        body carries neither."""
        try:
            body = json.loads(self.response_body) if self.response_body else None
        except (TypeError, ValueError):
            return None
        if not isinstance(body, dict):
            return None
        problem_type = body.get("type")
        if isinstance(problem_type, str) and "/errors/" in problem_type:
            return problem_type.rsplit("/errors/", 1)[-1] or None
        error = body.get("error")
        if isinstance(error, dict) and isinstance(error.get("code"), str):
            return error["code"]
        return None

    def __repr__(self) -> str:
        return f"APIError(status_code={self.status_code}, message={self.message!r})"


# Terminal task errors

class TaskCancelled(RuntimeError):
    """Raised when a waited-on task ends cancelled.

    A cancelled task may still carry a result: if the app returned before
    it was stopped, the API keeps that result on the task as ``output``
    (and bills it) and the task still ends ``cancelled``. ``task`` is the
    final task dict, so the output stays reachable after the raise.
    ``task["output"]`` is None when the app returned nothing.

    Subclasses ``RuntimeError`` so existing ``except RuntimeError`` handlers
    keep working.

    Example:
        ```python
        try:
            result = client.run(params)
        except TaskCancelled as e:
            partial = e.task.get("output")  # None if nothing was returned
        ```
    """
    def __init__(self, task: Dict[str, Any], message: str = "Task cancelled"):
        self.task = task
        super().__init__(message)

    def __repr__(self) -> str:
        return f"TaskCancelled(task_id={self.task.get('id')!r})"


class TaskFailed(RuntimeError):
    """Raised when a waited-on task ends failed.

    ``task`` is the final task dict; ``task["error"]`` carries the failure
    reason when the API supplied one. Subclasses ``RuntimeError`` so existing
    ``except RuntimeError`` handlers keep working.
    """
    def __init__(self, task: Dict[str, Any], message: Optional[str] = None):
        self.task = task
        super().__init__(message or task.get("error") or "Task failed")

    def __repr__(self) -> str:
        return f"TaskFailed(task_id={self.task.get('id')!r}, message={str(self)!r})"


# Session-specific errors

class SessionError(APIError):
    """Base class for session-related errors."""
    pass


class SessionNotFoundError(SessionError):
    """Raised when a session doesn't exist (404 SESSION_NOT_FOUND).

    Example:
        ```python
        try:
            client.sessions.get("sess_invalid")
        except SessionNotFoundError:
            print("Session not found")
        ```
    """
    def __init__(self, session_id: str, response_body: Optional[str] = None):
        self.session_id = session_id
        super().__init__(404, f"Session not found: {session_id}", response_body)

    def __repr__(self) -> str:
        return f"SessionNotFoundError(session_id={self.session_id!r})"


class SessionExpiredError(SessionError):
    """Raised when a session has expired (410 SESSION_EXPIRED).

    Sessions expire after an idle timeout (default: 5 minutes).

    Example:
        ```python
        try:
            result = client.run({..., "session": session_id})
        except SessionExpiredError:
            # Create new session
            result = client.run({..., "session": "new"})
        ```
    """
    def __init__(self, session_id: str, response_body: Optional[str] = None):
        self.session_id = session_id
        super().__init__(410, f"Session expired: {session_id}", response_body)

    def __repr__(self) -> str:
        return f"SessionExpiredError(session_id={self.session_id!r})"


class SessionEndedError(SessionError):
    """Raised when a session was explicitly ended (410 SESSION_ENDED).

    Example:
        ```python
        try:
            result = client.run({..., "session": session_id})
        except SessionEndedError:
            # Create new session
            result = client.run({..., "session": "new"})
        ```
    """
    def __init__(self, session_id: str, response_body: Optional[str] = None):
        self.session_id = session_id
        super().__init__(410, f"Session ended: {session_id}", response_body)

    def __repr__(self) -> str:
        return f"SessionEndedError(session_id={self.session_id!r})"


class WorkerLostError(SessionError):
    """Raised when the worker assigned to a session is lost.

    This can happen if the worker crashes or is terminated unexpectedly.

    Example:
        ```python
        try:
            result = client.run({..., "session": session_id})
        except WorkerLostError:
            # Worker crashed, create new session
            result = client.run({..., "session": "new"})
        ```
    """
    def __init__(self, session_id: str, response_body: Optional[str] = None):
        self.session_id = session_id
        super().__init__(500, f"Worker lost for session: {session_id}", response_body)

    def __repr__(self) -> str:
        return f"WorkerLostError(session_id={self.session_id!r})"
