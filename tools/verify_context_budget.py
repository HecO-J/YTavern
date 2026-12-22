"""Run with python -B -m tools.verify_context_budget. Synthetic data only, no network."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
from statistics import mean
from tempfile import TemporaryDirectory
from time import perf_counter

from backend.core.config_defaults import DEFAULT_CONFIG
from backend.memory.manager import MemoryManager
from backend.prompt.composer import compose_prompt
from backend.prompt.context_budget import estimate_input, fit_request, history_row_limit
from backend.prompt.living_memory import LivingMemoryContext
from backend.prompt.world_info import WorldInfoEngine
from backend.services.sleep_scheduler import _fragment, recent_prompt_window
from backend.storage.db import TavernDB


NOW = datetime(2030, 6, 1, 16, tzinfo=timezone.utc)
POLICIES = {"old_limits": dict(max_window_turns=40, max_window_tokens=10000, max_context_tokens=32000),
            "new_limits": DEFAULT_CONFIG["memory_settings"]}


def row(role, n, length):
    text = (f"第{n:04d}次" + ("问" if role == "user" else "答") * length)[:length]
    return dict(role=role, source="chat", raw_content=text, display_text=text, created_at=NOW.isoformat())


def trace(settings, question=30, answer=90, turns=240):
    """Hold card, bridge length, activity and estimator fixed. Vary only window policy."""
    rows, costs, lengths, original_tokens, prefixes = [], [], [], [], []
    cuts = 0
    previous, common_tokens = [], 0
    world = WorldInfoEngine([])
    card = {"data": {"name": "小舟", "description": "角色设定" * 375}}
    for i in range(1, turns + 1):
        rows.append(row("user", i, question))
        recent = recent_prompt_window(rows, settings)
        bridge = (f"此前第{cuts}段" + "衔接" * 90)[:180] if cuts else ""
        context = LivingMemoryContext(now=NOW, bridge_text=bridge)

        def render(history, song, plugin):
            return compose_prompt(card, {}, {}, world, None, history, [], [], living_memory=context,
                                  tts_engine="text", last_interaction_iso=NOW.isoformat())

        compiled, report = fit_request(render, recent, "", lambda: "", "", settings["max_context_tokens"], 1.)
        costs.append(report["estimated_input"])
        common = []
        for prior, current in zip(previous, compiled.messages):
            if prior != current:
                break
            common.append(current)
        if common:
            common_tokens += estimate_input(common)
        previous = compiled.messages
        lengths.append(report["retained_user_messages"] - 1)
        original_tokens.append(compiled.token_breakdown["l3"])
        prefixes.append(compiled.static_prefix_sha256)
        rows.append(row("assistant", i, answer))
        segment = _fragment(rows, settings, "window")
        if segment:
            assert segment[-1]["role"] == "assistant"
            rows = rows[len(segment):]
            cuts += 1
    assert max(costs) <= settings["max_context_tokens"]
    return dict(rounds=turns, cuts=cuts, mean_input=round(mean(costs)), peak_input=max(costs),
                mean_l3=round(mean(original_tokens)), max_previous_pairs=max(lengths),
                prefix_changes=sum(a != b for a, b in zip(prefixes, prefixes[1:])),
                adjacent_equal_prefix_pct=round(100 * common_tokens / sum(costs), 1),
                last_120_mean=round(mean(costs[-120:])), input_sum=sum(costs))


def archive(rounds=36500):
    """Two years at fifty turns per day. Test a cold DB with no model or embedding calls."""
    with TemporaryDirectory() as folder:
        db = TavernDB(Path(folder) / "synthetic.db")
        db.create_session("s", "b", character_id="sample")
        stamp = NOW.isoformat()
        with db.connect() as conn:
            conn.executemany("""INSERT INTO messages (id,session_id,branch_id,seq,role,created_at,updated_at)
                VALUES (?, 's', 'b', ?, ?, ?, ?)""",
                ((str(i), i, "assistant" if i % 2 else "user", stamp, stamp) for i in range(2 * rounds)))
            conn.executemany("""INSERT INTO swipes (id,message_id,swipe_index,raw_content,display_text,created_at)
                VALUES (?, ?, 0, ?, ?, ?)""",
                ((str(i), str(i), "往事" * 30, "往事" * 30, stamp) for i in range(2 * rounds)))
            conn.commit()
        memory = MemoryManager(db)
        try:
            settings = POLICIES["new_limits"]
            limit = history_row_limit(settings, True) + 1
            start = perf_counter()
            recent, counts = memory.prompt_history("s", "b", limit=limit)
            elapsed_ms = round((perf_counter() - start) * 1000, 1)
            assert counts["messages"] == rounds * 2 and len(recent) == min(limit, rounds * 2)
            assert recent[-1]["seq"] == rounds * 2 - 1
            visible = recent_prompt_window(recent, settings)
            assert len(visible) <= 2 * settings["max_window_turns"] and visible[0]["role"] == "user"
            return dict(messages=counts["messages"], loaded_bodies=len(recent), read_ms=elapsed_ms,
                        retained_pairs=len(visible) // 2)
        finally:
            memory.retriever_v2.close()


if __name__ == "__main__":
    report = {label: {name: trace(settings, q, a) for name, settings in POLICIES.items()}
              for label, q, a in (("short_30_90", 30, 90), ("long_100_172", 100, 172))}
    report["archive"] = archive()
    print(json.dumps(report, ensure_ascii=False, indent=2))
