"""Legacy debug step logger shim delegating to structured AuditLogger."""

from __future__ import annotations

from .audit_log import get_audit_logger


def log_step(message: str) -> None:
    """Emit a validator/internal debug step through the structured audit logger."""
    get_audit_logger().log_debug("validator", message)
