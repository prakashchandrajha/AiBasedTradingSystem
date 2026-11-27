"""Token-budgeted context pack assembly for GitTool v3.

Assembles SIC v2 symbolic contracts into budget-sized context packs with a
degradation ladder that tells the agent exactly what was dropped and how to
re-fetch it.
"""
from __future__ import annotations

from typing import Any


def estimate_tokens(text: str) -> int:
    """Estimate token count for a string.

    Tries tiktoken if available; falls back to a conservative 3.5 chars/token
    heuristic with a 10 percent safety margin.
    """
    try:
        import tiktoken  # type: ignore
        enc = tiktoken.get_encoding("cl100k_base")
        return len(enc.encode(text))
    except Exception:
        return int(len(text) / 3.5 * 1.1) + 1


def pack_context(
    symbol: str,
    contract: str,
    callers: list[dict[str, Any]],
    callees: list[dict[str, Any]],
    tests: list[dict[str, Any]],
    memories: list[str],
    budget: int = 800,
    expand: str | None = None,
) -> dict[str, Any]:
    """Assemble a token-budgeted context pack.

    Sections are packed in priority order:
      L0: SIC v2 contract (signature, pre/post, invariants, effects)
      L1: Direct callers
      L2: Callee signatures
      L3: Covering tests
      L4: Memory recalls
      L5: Symbol body (not yet implemented)

    When over budget, drops sections from the bottom and truncates lists to
    top-N ranked by relevance. Returns `omitted` entries so the agent knows
    exactly what it can expand with `gittool context --expand <section>`.
    """
    used = 0
    degraded = False
    omitted: list[dict[str, Any]] = []

    packed: dict[str, Any] = {
        "symbol": symbol,
        "contract": {},
        "callers": [],
        "callees": [],
        "tests": [],
        "memories": [],
    }

    # L0: SIC v2 contract - always included if it fits
    contract_tokens = estimate_tokens(contract)
    if used + contract_tokens <= budget:
        packed["contract"] = {"text": contract, "tokens": contract_tokens}
        used += contract_tokens
    else:
        degraded = True
        omitted.append({
            "section": "contract",
            "tokens": contract_tokens,
            "expand_cmd": f"gittool context {symbol} --expand contract",
        })

    # L1: Direct callers
    caller_text = "\n".join(
        f"{c.get('caller', '?')} at {c.get('path', '?')}:{c.get('line', '?')}"
        for c in callers
    )
    caller_tokens = estimate_tokens(caller_text)
    if used + caller_tokens <= budget:
        packed["callers"] = callers
        used += caller_tokens
    else:
        degraded = True
        # Truncate callers to fit remaining budget
        remaining = budget - used
        if remaining > 50:
            top_n = max(1, remaining // 40)
            packed["callers"] = callers[:top_n]
            used += estimate_tokens("\n".join(
                f"{c.get('caller', '?')} at {c.get('path', '?')}:{c.get('line', '?')}"
                for c in callers[:top_n]
            ))
            omitted.append({
                "section": "callers",
                "total": len(callers),
                "returned": top_n,
                "expand_cmd": f"gittool context {symbol} --expand callers",
            })
        else:
            omitted.append({
                "section": "callers",
                "total": len(callers),
                "expand_cmd": f"gittool context {symbol} --expand callers",
            })

    # L2: Callee signatures
    callee_text = "\n".join(
        f"{c.get('callee', '?')} -> {c.get('sig', '?')}" for c in callees
    )
    callee_tokens = estimate_tokens(callee_text)
    if used + callee_tokens <= budget:
        packed["callees"] = callees
        used += callee_tokens
    else:
        degraded = True
        remaining = budget - used
        if remaining > 50:
            top_n = max(1, remaining // 40)
            packed["callees"] = callees[:top_n]
            used += estimate_tokens("\n".join(
                f"{c.get('callee', '?')} -> {c.get('sig', '?')}" for c in callees[:top_n]
            ))
            omitted.append({
                "section": "callees",
                "total": len(callees),
                "returned": top_n,
                "expand_cmd": f"gittool context {symbol} --expand callees",
            })
        else:
            omitted.append({
                "section": "callees",
                "total": len(callees),
                "expand_cmd": f"gittool context {symbol} --expand callees",
            })

    # L3: Covering tests
    test_text = "\n".join(t.get("test_id", "?") for t in tests)
    test_tokens = estimate_tokens(test_text)
    if used + test_tokens <= budget:
        packed["tests"] = tests
        used += test_tokens
    else:
        degraded = True
        remaining = budget - used
        if remaining > 50:
            top_n = max(1, remaining // 40)
            packed["tests"] = tests[:top_n]
            used += estimate_tokens("\n".join(
                t.get("test_id", "?") for t in tests[:top_n]
            ))
            omitted.append({
                "section": "tests",
                "total": len(tests),
                "returned": top_n,
                "expand_cmd": f"gittool context {symbol} --expand tests",
            })
        else:
            omitted.append({
                "section": "tests",
                "total": len(tests),
                "expand_cmd": f"gittool context {symbol} --expand tests",
            })

    # L4: Memory recalls
    mem_text = "\n".join(memories)
    mem_tokens = estimate_tokens(mem_text)
    if used + mem_tokens <= budget:
        packed["memories"] = memories
        used += mem_tokens
    else:
        degraded = True
        remaining = budget - used
        if remaining > 50:
            top_n = max(1, remaining // 40)
            packed["memories"] = memories[:top_n]
            used += estimate_tokens("\n".join(memories[:top_n]))
            omitted.append({
                "section": "memories",
                "total": len(memories),
                "returned": top_n,
                "expand_cmd": f"gittool context {symbol} --expand memory",
            })
        else:
            omitted.append({
                "section": "memories",
                "total": len(memories),
                "expand_cmd": f"gittool context {symbol} --expand memory",
            })

    return {
        "packed": packed,
        "budget": {"used": used, "limit": budget, "degraded": degraded},
        "omitted": omitted,
    }
