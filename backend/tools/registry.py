"""Registry of the tools the agent is allowed to call."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from jsonschema import Draft202012Validator

from .spec import ToolSpec


class ToolRegistry:
    """Ordered allowlist of tools. Only registered tools can be executed."""

    def __init__(self, specs: Iterable[ToolSpec] = ()) -> None:
        self._specs: dict[str, ToolSpec] = {}
        self._validators: dict[str, Draft202012Validator] = {}
        for spec in specs:
            self.register(spec)

    def register(self, spec: ToolSpec) -> None:
        if not isinstance(spec, ToolSpec):
            raise TypeError("Only ToolSpec instances can be registered.")
        if spec.name in self._specs:
            raise ValueError(f"Tool {spec.name!r} is already registered.")

        # Reject malformed schemas at start-up rather than at call time.
        Draft202012Validator.check_schema(spec.input_schema)

        self._specs[spec.name] = spec
        self._validators[spec.name] = Draft202012Validator(spec.input_schema)

    def get(self, name: str) -> ToolSpec | None:
        return self._specs.get(name)

    def validator(self, name: str) -> Draft202012Validator:
        return self._validators[name]

    def names(self) -> list[str]:
        return list(self._specs)

    def specs(self) -> list[ToolSpec]:
        return list(self._specs.values())

    def openai_schemas(self) -> list[dict[str, Any]]:
        return [spec.to_openai_schema() for spec in self._specs.values()]

    def __contains__(self, name: object) -> bool:
        return name in self._specs

    def __len__(self) -> int:
        return len(self._specs)
