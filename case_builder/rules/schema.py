"""Minimal 4-field project rule schema for writer & judge customization."""
from __future__ import annotations

from typing import List, Literal

from pydantic import Field

from ..utils import LLMBaseModel


class RuleCondition(LLMBaseModel):
    """AND-combined matching condition for a ProjectRule."""

    ext: List[str] = Field(default_factory=list)
    regex: str = ""
    scope: str = "*"

    def is_empty_for_shared(self) -> bool:
        """Shared rules must declare at least `ext` or `regex` to avoid cross-stack pollution."""
        has_ext = any(str(e or "").strip() for e in self.ext)
        has_regex = bool((self.regex or "").strip())
        return not has_ext and not has_regex


class ProjectRule(LLMBaseModel):
    """Flat 4-field rule: id / role / when / text."""

    id: str
    role: Literal["writer", "judge"]
    when: RuleCondition = Field(default_factory=RuleCondition)
    text: str = ""
