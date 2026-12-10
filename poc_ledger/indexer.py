from __future__ import annotations

import re
from typing import List

from .schema import MethodNodeSummary, ProbeHit

_PROBE_PATTERNS = {
    "async_dispatch": re.compile(
        r"\b(submit|execute|publishEvent|sendAsync|enqueue|offer|schedule|@Async)\b"
    ),
    "state_transition": re.compile(
        r"\b(setStatus|updateStatus|updateState|sendEvent|transit|fire|Status\.\w+|State\.\w+)\b"
    ),
    "strategy_dispatch": re.compile(
        r"\b(getStrategy|getHandler|getProcessor|resolveStrategy|Factory|Resolver|Registry)\b"
    ),
    "side_effect_guard": re.compile(
        r"\b(tryLock|lock|@Transactional|afterCommit|deleteBy|removeBy|insert|updateBy)\b"
    ),
}

_BRANCH_RE = re.compile(r"\b(if|else\s+if|switch|case|throw|catch)\b")
_DTO_CLASS_RE = re.compile(
    r"(Dto|DTO|Vo|VO|Req|Resp|Request|Response|Param|Entity|Po|PO)$"
)


def is_thin_wrapper_method(code_lines: List[str]) -> bool:
    """Return True when a depth=0 entry method is just a thin delegating wrapper."""
    body_lines = [
        ln.strip()
        for ln in code_lines
        if ln.strip()
        and not ln.strip().startswith(("@", "//", "/*", "*", "}"))
    ]
    if len(body_lines) > 8:
        return False
    branch_hits = sum(len(_BRANCH_RE.findall(ln)) for ln in body_lines)
    return branch_hits == 0


def scan_method_node(
    symbol: str,
    file_path: str,
    start_line: int,
    code_lines: List[str],
    depth: int,
    node_kind: str = "method",
) -> MethodNodeSummary:
    """Scan a method/class snippet for indirect control-flow probes and noise flags."""
    is_exec = node_kind != "class" and not bool(_DTO_CLASS_RE.search(symbol))
    probes: List[ProbeHit] = []
    branch_count = 0

    for offset, raw_line in enumerate(code_lines):
        line_no = start_line + offset
        branch_count += len(_BRANCH_RE.findall(raw_line))
        for kind, pat in _PROBE_PATTERNS.items():
            if pat.search(raw_line):
                probes.append(
                    ProbeHit(
                        kind=kind,  # type: ignore[arg-type]
                        file_path=file_path,
                        line=line_no,
                        symbol=symbol,
                        clue=raw_line.strip()[:120],
                    )
                )

    return MethodNodeSummary(
        symbol=symbol,
        file_path=file_path,
        start_line=start_line,
        end_line=start_line + max(len(code_lines) - 1, 0),
        depth=depth,
        is_executable=is_exec,
        is_thin_wrapper=(depth == 0 and is_exec and is_thin_wrapper_method(code_lines)),
        branch_count=branch_count,
        probes=probes,
    )
