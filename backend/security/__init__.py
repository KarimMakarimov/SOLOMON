"""Security services: filesystem sandbox and permission policy (approvals: roadmap 3.4)."""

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
