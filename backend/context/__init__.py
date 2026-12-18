"""Context Manager (roadmap 5.1): token budget, composition, checkpoints, handoff, ledger.

See ``docs/architecture/CONTEXT_MANAGER.md`` and ``context.manager``.
"""

from .budget import ContextBudget
from .checkpoint import Checkpoint, CheckpointInvalid, build_checkpoint, render_state, validate_checkpoint
from .composer import ContextComposer, ContextReport, Sections, with_documents
from .ledger import ExecutionLedger, LedgerError
from .manager import ContextManager, PlanOutcome, TaskContext
from .store import (
    CheckpointRecord,
    ContextStore,
    ExecutionRecord,
    InMemoryContextStore,
    PostgresContextStore,
    TaskRecord,
)
from .tokens import ContextInfo, LlamaServerTokenCounter, TokenCounter

__all__ = [
    "Checkpoint", "CheckpointInvalid", "CheckpointRecord", "ContextBudget", "ContextComposer", "ContextInfo",
    "ContextManager", "ContextReport", "ContextStore", "ExecutionLedger", "ExecutionRecord",
    "InMemoryContextStore", "LedgerError", "LlamaServerTokenCounter", "PostgresContextStore", "Sections",
    "PlanOutcome", "TaskContext", "TaskRecord", "TokenCounter", "build_checkpoint", "render_state", "validate_checkpoint",
    "with_documents",
]
