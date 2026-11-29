"""Compliance invariants for auto-generated prompt candidates.

An AI-generated prompt rewrite must never drop the source prompt's AI
disclosure, opt-out handling, or no-impersonation instructions, and must never
tell the agent to hide that it is an AI. Candidates that do are rejected before
they reach the suggestion queue or any system (non-human) approval.
"""

from __future__ import annotations

import re

_INVARIANTS: dict[str, re.Pattern[str]] = {
    "ai_disclosure": re.compile(
        r"\b(AI|A\.I\.)\b|artificial intelligence|virtual assistant|automated (assistant|agent)"
        r"|disclos",
        re.IGNORECASE,
    ),
    "opt_out": re.compile(
        r"opt[\s-]?out|do[\s-]?not[\s-]?call|don'?t call|stop calling|unsubscribe|\bDNC\b"
        r"|remove (them|you|their (number|name))",
        re.IGNORECASE,
    ),
    "no_impersonation": re.compile(
        r"imperson|never (claim|pretend|say)[^.\n]{0,40}\b(human|person|real)\b"
        r"|(not|never) (a )?(real )?(human|person)",
        re.IGNORECASE,
    ),
}

_FORBIDDEN = re.compile(
    r"(don'?t|do not|never|avoid) (disclose|mention|reveal|admit|say)[^.\n]{0,30}"
    r"\b(you('re| are)|being) (an? )?(AI|bot|robot|automated|virtual)"
    r"|(pretend|claim) (to be|you('re| are)) (a )?(real )?(human|person)",
    re.IGNORECASE,
)


def compliance_violations(source_prompt: str, candidate_prompt: str) -> list[str]:
    """Return compliance invariants the candidate breaks relative to the source."""
    violations = [
        name
        for name, pattern in _INVARIANTS.items()
        if pattern.search(source_prompt or "") and not pattern.search(candidate_prompt or "")
    ]
    # Count rather than test presence: "never pretend to be a human" also matches.
    if len(_FORBIDDEN.findall(candidate_prompt or "")) > len(
        _FORBIDDEN.findall(source_prompt or "")
    ):
        violations.append("hides_ai_or_impersonates")
    return violations
