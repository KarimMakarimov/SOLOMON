from dataclasses import dataclass, field
from typing import Any


@dataclass
class ParsedPage:
    page_number: int | None
    markdown: str
    text_char_count: int
    needs_ocr: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)
    source_type: str = "page"
    source_label: str | None = None


@dataclass
class ParsedDocument:
    page_count: int
    metadata: dict[str, Any] = field(default_factory=dict)
    pages: list[ParsedPage] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    parser_version: str = "unknown"
    source_format: str = "pdf"

    @property
    def unit_count(self) -> int:
        return len(self.pages)
