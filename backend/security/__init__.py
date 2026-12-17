"""Security services: filesystem sandbox (more to come: permissions, approvals)."""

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
