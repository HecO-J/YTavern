"""Strict schema and execution order for the global recall policy.

Remain independent of the memory runtime so configuration reads never load
the embedding libraries, including in setup and update utilities.
"""
from __future__ import annotations

from graphlib import CycleError, TopologicalSorter
import re


def _check_node(node: dict) -> None:
    if not isinstance(node, dict) or not isinstance(node.get("id"), str):
        raise ValueError("召回节点缺少标识。")
    key, kind = node["id"], node.get("type")
    if key in ("in", "out"):
        if set(node) != {"id", "type"} or kind != ("source" if key == "in" else "sink"):
            raise ValueError("记忆来源与本轮入口不可修改。")
        return
    if (not re.fullmatch(r"n[1-9][0-9]{0,5}", key)
            or node.keys() - {"id", "type", "value", "disabled"}
            or not isinstance(node.get("disabled", False), bool)):
        raise ValueError("请检查召回节点标识和开关。")
    value = node.get("value")
    if kind == "limit" and type(value) is int and 1 <= value <= 3:
        return
    if kind == "score" and type(value) is int and 0 <= value <= 100:
        return
    if kind == "kind" and value in ("live", "seed"):
        return
    if kind == "category" and value in ("core_fact", "milestone", "one_off_event", "background_fact", "inside_joke"):
        return
    raise ValueError("请检查召回节点类型与取值。")


def plan_recall_flow(flow: dict) -> tuple[dict, dict, tuple]:
    if not isinstance(flow, dict) or set(flow) != {"nodes", "edges"}:
        raise ValueError("召回流程应包含节点和连线。")
    nodes, edges = flow["nodes"], flow["edges"]
    if not isinstance(nodes, list) or not 2 <= len(nodes) <= 8:
        raise ValueError("召回流程需要 2 到 8 个节点。")
    if not isinstance(edges, list) or not 1 <= len(edges) <= 2 * len(nodes) - 3:
        raise ValueError("请检查召回流程的连线数量。")
    by_id = {}
    for node in nodes:
        _check_node(node)
        by_id[node["id"]] = node
    if len(by_id) != len(nodes) or not {"in", "out"} <= by_id.keys():
        raise ValueError("节点标识重复，或缺少记忆来源、本轮入口。")
    parents = {key: [] for key in by_id}
    connected = set()
    for edge in edges:
        if (not isinstance(edge, list) or len(edge) != 2
                or not all(isinstance(k, str) and k in by_id for k in edge)):
            raise ValueError("连线必须指向现有节点。")
        src, dst = edge
        if src == "out" or dst == "in" or src in parents[dst] or (dst != "out" and parents[dst]):
            raise ValueError("请检查连线方向，只有本轮入口可以合并多个分支。")
        connected.add(src)
        parents[dst].append(src)
    if connected != by_id.keys() - {"out"} or any(not row for k, row in parents.items() if k != "in"):
        raise ValueError("每个节点都要接入从记忆来源到本轮入口的路径。")
    try:
        order = tuple(TopologicalSorter(parents).static_order())
    except CycleError as exc:
        raise ValueError("召回流程不能形成循环。") from exc
    return by_id, parents, order
