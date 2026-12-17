"""Security services: filesystem sandbox, permission policy, approval gates, audit trail and secret redaction."""

from .workspace import (
    Area,
    Workspace,
    WorkspaceEntry,
    WorkspaceError,
    WorkspaceErrorCode,
    split_relative_path,
)

__all__ = [
    "Area",
    "Workspace",
    "WorkspaceEntry",
    "WorkspaceError",
    "WorkspaceErrorCode",
    "split_relative_path",
]
