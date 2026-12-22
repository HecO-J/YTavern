"""A bounded filter graph over the living retriever's already eligible picks.

Indices refer to the original ordered picks, so merging branches cannot
duplicate, invent or promote memories. A comparison pair is one indivisible pick.
"""
from __future__ import annotations

from backend.core.config_defaults import DEFAULT_RECALL_FLOW
from backend.core.recall_policy import plan_recall_flow


def validate_recall_flow(flow: dict) -> dict:
    """Validate drafts and saved settings by the exact same rules as execution."""
    plan_recall_flow(flow)
    return flow


def _filter(node, rows, items):
    kind, value = node["type"], node.get("value")
    if node.get("disabled"):
        return rows
    if kind == "limit":
        return rows[:value]
    if kind == "kind":
        return [i for i in rows if items[i]["source_type"] == value]
    if kind == "score":
        return [i for i in rows if items[i]["final_score"] >= value / 100]
    if kind == "category":
        return [i for i in rows if items[i]["category"] == value]
    return rows


def apply_recall_flow(flow: dict, items: list[dict]) -> tuple[list[int], dict]:
    """Return the final indices and a replayable explanation without copying text per step."""
    rows = list(range(len(items)))
    # Common path: preserve the ranker's original order and retry semantics.
    if flow == DEFAULT_RECALL_FLOW:
        return rows, {"items": items, "steps": [
            {"id": "in", "input": rows, "output": rows},
            {"id": "out", "input": rows, "output": rows},
        ]}
    nodes, parents, order = plan_recall_flow(flow)
    outputs, steps = {}, []
    for key in order:
        incoming = rows if key == "in" else sorted({i for prev in parents[key] for i in outputs[prev]})
        outputs[key] = _filter(nodes[key], incoming, items)
        steps.append({"id": key, "input": incoming, "output": outputs[key]})
    return outputs["out"], {"items": items, "steps": steps}
