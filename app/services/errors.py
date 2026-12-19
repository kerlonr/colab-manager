from __future__ import annotations


class PresetNotFoundError(Exception):
    """Raised when a requested preset ID does not exist."""


class SessionNotFoundError(Exception):
    """Raised when a requested session does not exist."""


class SessionConflictError(Exception):
    """Raised when a session operation conflicts with current state."""


class PortConflictError(SessionConflictError):
    """Raised when the requested local proxy port is already bound."""


class SessionProvisionError(Exception):
    """Raised when provisioning, bootstrap, tunneling, or healthcheck fails."""

    def __init__(self, message: str, *, failed_stage: str | None = None) -> None:
        super().__init__(message)
        self.failed_stage = failed_stage


class SessionTimeoutError(Exception):
    """Raised when waiting for a session to become ready times out."""


class SessionStopError(Exception):
    """Raised when stopping a Colab session fails and termination is unconfirmed."""
