# -*- coding: utf-8 -*-
"""CosyVoice 3 (LLM / Flow DiT) 本地 LoRA 正式训练脚本。

特点：
1. 纯 PyTorch + BF16 + Gradient Checkpointing，单卡 8 GB 显存低耗稳定训练；
2. LLM 支持 60% 配对零样本输入 + 40% 单句输入，贴合真实参考音配音分布；
3. 验证前钩子严格仅在 training=True 生效，验证集含 epoch-0 基线对比并自动保存最佳 LoRA。
"""
from __future__ import annotations

import argparse
import functools
import json
import math
import os
import random
import shutil
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import torch

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))
import backend  # Resolve legacy environment settings before choosing the runtime.

RUNTIME_DIR = ROOT_DIR / (os.environ.get("YTAVERN_COSYVOICE_RUNTIME") or ".runtime/voice")
UPSTREAM_DIR = RUNTIME_DIR / "upstream"
MATCHA_DIR = UPSTREAM_DIR / "third_party" / "Matcha-TTS"
MODEL_DIR = RUNTIME_DIR / "models" / "Fun-CosyVoice3-0.5B-2512"

LLM_LORA_TARGETS = ("q_proj", "k_proj", "v_proj", "o_proj", "gate_proj", "up_proj", "down_proj")
FLOW_LORA_TARGETS = ("attn.to_q", "attn.to_k", "attn.to_v", "attn.to_out.0", "ff.ff.0.0", "ff.ff.2")


def build_cosyvoice3_llm_inputs_targets(
    sos_emb: torch.Tensor,
    task_id_emb: torch.Tensor,
    instruct_emb: torch.Tensor,
    text_emb: torch.Tensor,
    speech_token: torch.Tensor,
    speech_emb: torch.Tensor,
    eos_token: int,
    ignore_id: int = -1,
    prompt_text_emb: Optional[torch.Tensor] = None,
    prompt_speech_emb: Optional[torch.Tensor] = None,
) -> Tuple[torch.Tensor, torch.Tensor]:
    """构造单条自监督或成对零样本 CosyVoice3LM unistream 训练序列与标签。

    所有输入 embedding 为二维张量 (L, D)；返回值分别为 (T, D) 与 (T,)。
    """
    if sos_emb.ndim != 2 or task_id_emb.ndim != 2:
        raise ValueError("sos_emb 与 task_id_emb 需为 (1, D) 二维张量")

    has_prompt = prompt_text_emb is not None and prompt_speech_emb is not None
    if (prompt_text_emb is None) != (prompt_speech_emb is None):
        raise ValueError("prompt_text_emb 与 prompt_speech_emb 必须同时提供或同时为空")

    li = int(instruct_emb.size(0))
    lt = int(text_emb.size(0))
    if has_prompt:
        assert prompt_text_emb is not None and prompt_speech_emb is not None
        lpt = int(prompt_text_emb.size(0))
        lps = int(prompt_speech_emb.size(0))
        lm_input = torch.cat(
            [sos_emb, instruct_emb, prompt_text_emb, text_emb, task_id_emb, prompt_speech_emb, speech_emb],
            dim=0,
        )
        ignore_len = 1 + li + lpt + lt + lps
    else:
        lm_input = torch.cat(
            [sos_emb, instruct_emb, text_emb, task_id_emb, speech_emb],
            dim=0,
        )
        ignore_len = 1 + li + lt

    target_list = [ignore_id] * ignore_len + speech_token.detach().cpu().tolist() + [int(eos_token)]
    lm_target = torch.tensor(target_list, dtype=torch.long, device=lm_input.device)
    assert lm_input.size(0) == lm_target.size(0), (
        f"LLM 输入与目标序列长度不一致：{lm_input.size(0)} != {lm_target.size(0)}"
    )
    return lm_input, lm_target


def _cosine_warmup_lr(step_idx: int, total_steps: int, base_lr: float, min_lr: float, warmup_ratio: float = 0.05) -> float:
    total = max(1, total_steps)
    warmup = max(1, int(round(total * warmup_ratio)))
    if step_idx < warmup:
        return base_lr * float(step_idx + 1) / float(warmup)
    if total <= warmup:
        return base_lr
    progress = float(step_idx - warmup) / float(max(1, total - warmup))
    progress = min(1.0, max(0.0, progress))
    cosine = 0.5 * (1.0 + math.cos(math.pi * progress))
    return min_lr + (base_lr - min_lr) * cosine


def _set_optimizer_lr(optimizer: torch.optim.Optimizer, lr: float) -> None:
    for group in optimizer.param_groups:
        group["lr"] = lr


def _setup_upstream_runtime(runtime_dir: Path = RUNTIME_DIR) -> None:
    os.environ.pop("onnx_path", None)
    if str(ROOT_DIR) not in sys.path:
        sys.path.insert(0, str(ROOT_DIR))
    if str(Path(__file__).resolve().parent) not in sys.path:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
    from backend.voice.cosyvoice3 import configure_offline_caches  # noqa: E402

    rt_dir = Path(runtime_dir).resolve()
    up_dir = rt_dir / "upstream"
    ma_dir = up_dir / "third_party" / "Matcha-TTS"
    configure_offline_caches(rt_dir)
    for p in (str(ma_dir), str(up_dir)):
        if p not in sys.path:
            sys.path.insert(0, p)


def _resolve_model_dir(args: argparse.Namespace) -> Path:
    custom = getattr(args, "model_dir", None)
    if custom:
        return Path(custom).resolve()
    rt_dir = Path(getattr(args, "runtime_dir", RUNTIME_DIR)).resolve()
    return rt_dir / "models" / "Fun-CosyVoice3-0.5B-2512"


def _pair_prompts_for_val(train_items: List[Dict[str, Any]], val_items: List[Dict[str, Any]]) -> Dict[str, Optional[Dict[str, Any]]]:
    """为每条验证样本固定匹配一条 3.5~5.5s 同人参考音频，确保跨 epoch 可比。"""
    pool = sorted(
        [x for x in train_items if 3.5 <= float(x["dur_s"]) <= 5.5],
        key=lambda x: x["id"],
    )
    if not pool:
        pool = sorted(train_items, key=lambda x: x["id"])

    mapping: Dict[str, Optional[Dict[str, Any]]] = {}
    for idx, v in enumerate(val_items):
        chosen = None
        v_tok = int(v["speech_token"].numel())
        for off in range(len(pool)):
            cand = pool[(idx * 7 + off) % len(pool)]
            if cand["id"] != v["id"] and (v_tok + int(cand["speech_token"].numel())) <= 400:
                chosen = cand
                break
        mapping[v["id"]] = chosen
    return mapping


def select_training_and_val_items(
    all_samples: List[Dict[str, Any]],
    *,
    subset_key: str = "",
    default_filter_key: str = "",
    raw_dry_repeat: int = 1,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    """筛选 train/val 子集；仅对 train 做 raw_dry 重复过采样，绝不混入或重复 val。"""
    filter_key = subset_key.strip() or default_filter_key.strip()
    if filter_key:
        filtered = [s for s in all_samples if bool(s.get(filter_key, False))]
    else:
        filtered = list(all_samples)

    train_unique = [s for s in filtered if s["split"] == "train"]
    val_items = [s for s in filtered if s["split"] == "val"]

    repeat = max(1, int(raw_dry_repeat))
    train_epoch_pool = list(train_unique)
    if repeat > 1:
        raw_items = [s for s in train_unique if s.get("source") == "raw_dry"]
        for _ in range(repeat - 1):
            train_epoch_pool.extend(raw_items)
    return train_unique, train_epoch_pool, val_items


def select_clean_prompt_pool(
    train_unique: List[Dict[str, Any]],
    clean_prompt_p10: Optional[float],
    min_pool: int = 20,
) -> List[Dict[str, Any]]:
    """优先挑选静音底噪足够低的训练样本作为成对零样本参考音池（不足阈值时自动回退）。"""
    if clean_prompt_p10 is None:
        return list(train_unique)
    clean_pool = [
        s
        for s in train_unique
        if s.get("p10_db") is not None and float(s["p10_db"]) <= float(clean_prompt_p10)
    ]
    if len(clean_pool) >= min_pool:
        return clean_pool
    return list(train_unique)


def _compute_llm_loss(
    llm_mod: Any,
    sample: Dict[str, Any],
    device: torch.device,
    ignore_id: int,
    th_accuracy_fn: Any,
    prompt_sample: Optional[Dict[str, Any]] = None,
) -> Tuple[torch.Tensor, torch.Tensor]:
    sos_emb = llm_mod.speech_embedding.weight[llm_mod.sos].reshape(1, -1)
    task_id_emb = llm_mod.speech_embedding.weight[llm_mod.task_id].reshape(1, -1)

    instruct_emb = llm_mod.llm.model.model.embed_tokens(sample["instruct_token"].to(device))
    text_emb = llm_mod.llm.model.model.embed_tokens(sample["text_token"].to(device))
    speech_tok = sample["speech_token"].to(device)
    speech_emb = llm_mod.speech_embedding(speech_tok)

    p_text_emb = None
    p_speech_emb = None
    if prompt_sample is not None:
        p_text_emb = llm_mod.llm.model.model.embed_tokens(prompt_sample["text_token"].to(device))
        p_speech_emb = llm_mod.speech_embedding(prompt_sample["speech_token"].to(device))

    lm_input, lm_target = build_cosyvoice3_llm_inputs_targets(
        sos_emb=sos_emb,
        task_id_emb=task_id_emb,
        instruct_emb=instruct_emb,
        text_emb=text_emb,
        speech_token=speech_tok,
        speech_emb=speech_emb,
        eos_token=int(llm_mod.eos_token),
        ignore_id=ignore_id,
        prompt_text_emb=p_text_emb,
        prompt_speech_emb=p_speech_emb,
    )
    lm_input_b = lm_input.unsqueeze(0)
    lm_len_b = torch.tensor([lm_input.size(0)], dtype=torch.int32, device=device)
    lm_target_b = lm_target.unsqueeze(0)

    lm_output, _ = llm_mod.llm(lm_input_b, lm_len_b)
    logits = llm_mod.llm_decoder(lm_output)
    loss = llm_mod.criterion_ce(logits, lm_target_b)
    acc = th_accuracy_fn(logits.view(-1, llm_mod.llm_decoder.out_features), lm_target_b, ignore_label=ignore_id)
    return loss, acc


@torch.no_grad()
def _eval_llm(
    llm_mod: Any,
    val_items: List[Dict[str, Any]],
    val_prompts: Dict[str, Optional[Dict[str, Any]]],
    device: torch.device,
    ignore_id: int,
    th_accuracy_fn: Any,
) -> Dict[str, float]:
    llm_mod.eval()
    single_losses: List[float] = []
    paired_losses: List[float] = []
    paired_accs: List[float] = []

    for v in val_items:
        with torch.amp.autocast("cuda", dtype=torch.bfloat16):
            l_single, _ = _compute_llm_loss(llm_mod, v, device, ignore_id, th_accuracy_fn, prompt_sample=None)
            l_pair, a_pair = _compute_llm_loss(
                llm_mod, v, device, ignore_id, th_accuracy_fn, prompt_sample=val_prompts.get(v["id"])
            )
        single_losses.append(float(l_single.detach().cpu()))
        paired_losses.append(float(l_pair.detach().cpu()))
        paired_accs.append(float(a_pair.detach().cpu()))

    llm_mod.train()
    return {
        "val_loss_single": round(sum(single_losses) / max(1, len(single_losses)), 5),
        "val_loss_paired": round(sum(paired_losses) / max(1, len(paired_losses)), 5),
        "val_acc_paired": round(sum(paired_accs) / max(1, len(paired_accs)), 5),
    }


def train_llm(args: argparse.Namespace) -> None:
    _setup_upstream_runtime(args.runtime_dir)
    model_dir = _resolve_model_dir(args)
    speaker_id = (getattr(args, "speaker_id", "") or "").strip()
    from cosyvoice.utils.common import IGNORE_ID, th_accuracy
    from hyperpyyaml import load_hyperpyyaml
    from lora_utils import count_parameters, inject_lora, lora_parameters, save_lora

    out_dir: Path = args.out_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    all_samples: List[Dict[str, Any]] = torch.load(str(args.dataset_pt), map_location="cpu", weights_only=True)
    train_unique, train_epoch_pool, val_items = select_training_and_val_items(
        all_samples,
        subset_key=args.subset_key,
        default_filter_key="",
        raw_dry_repeat=args.raw_dry_repeat,
    )
    if not train_unique or not val_items:
        raise RuntimeError(f"LLM 训练集或验证集为空：train={len(train_unique)}, val={len(val_items)}")
    by_id_list = select_clean_prompt_pool(train_unique, args.clean_prompt_p10)

    yaml_path = model_dir / "cosyvoice3.yaml"
    with yaml_path.open("r", encoding="utf-8") as f:
        configs = load_hyperpyyaml(
            f,
            overrides={
                "qwen_pretrain_path": str(model_dir / "CosyVoice-BlankEN"),
                "flow": None,
                "hift": None,
                "hifigan": None,
            },
        )
    llm = configs["llm"]
    sd = torch.load(str(model_dir / "llm.pt"), map_location="cpu", weights_only=True)
    missing, unexpected = llm.load_state_dict(sd, strict=False)
    del sd
    if missing:
        raise RuntimeError(f"llm.pt 存在缺失权重：{missing}")

    device = torch.device("cuda")
    llm = llm.to(device=device, dtype=torch.bfloat16)
    injected = inject_lora(
        llm.llm.model,
        LLM_LORA_TARGETS,
        r=args.r,
        alpha=args.alpha,
        dropout=args.dropout,
        freeze_base=True,
    )
    for name, p in llm.named_parameters():
        if "lora_" not in name:
            p.requires_grad_(False)

    llm.llm.model.config.use_cache = False
    llm.llm.model.gradient_checkpointing_enable(gradient_checkpointing_kwargs={"use_reentrant": False})

    def _ensure_grad_prehook(mod: torch.nn.Module, hook_args: Any, hook_kwargs: Any):
        if mod.training and "inputs_embeds" in hook_kwargs and hook_kwargs["inputs_embeds"] is not None:
            if not hook_kwargs["inputs_embeds"].requires_grad:
                hook_kwargs["inputs_embeds"] = hook_kwargs["inputs_embeds"].detach().requires_grad_(True)
        return hook_args, hook_kwargs

    hook_handle = llm.llm.model.register_forward_pre_hook(_ensure_grad_prehook, with_kwargs=True)
    param_stats = count_parameters(llm)
    trainable_params = lora_parameters(llm)
    print(f"[llm] injected={len(injected)}, trainable={param_stats['trainable']} ({param_stats['trainable_ratio_pct']}%), "
          f"train_unique={len(train_unique)}, epoch_steps={len(train_epoch_pool)}, prompt_pool={len(by_id_list)}, "
          f"val={len(val_items)}", flush=True)

    val_prompts = _pair_prompts_for_val(train_unique, val_items)
    random.seed(args.seed)
    torch.manual_seed(args.seed)
    torch.cuda.manual_seed_all(args.seed)

    # Epoch-0 基线验证
    torch.cuda.reset_peak_memory_stats()
    base_val = _eval_llm(llm, val_items, val_prompts, device, IGNORE_ID, th_accuracy)
    print(f"[llm][epoch 0 baseline] val_loss_paired={base_val['val_loss_paired']:.4f}, "
          f"val_loss_single={base_val['val_loss_single']:.4f}, val_acc_paired={base_val['val_acc_paired']:.4f}", flush=True)

    optimizer = torch.optim.AdamW(trainable_params, lr=args.lr, weight_decay=0.02)
    steps_per_epoch = math.ceil(len(train_epoch_pool) / args.grad_accum)
    total_opt_steps = max(1, args.epochs * steps_per_epoch)
    opt_step_idx = 0

    best_trained_val = float("inf")
    best_epoch = 0
    best_ckpt = out_dir / "llm_lora_best.pt"
    epochs_log: List[Dict[str, Any]] = [
        {"epoch": 0, "train_loss": None, "train_acc": None, **base_val, "epoch_sec": 0.0, "is_best": False}
    ]
    t_total_start = time.perf_counter()

    rng = random.Random(args.seed)

    for epoch in range(1, args.epochs + 1):
        epoch_items = list(train_epoch_pool)
        rng.shuffle(epoch_items)
        llm.train()
        optimizer.zero_grad(set_to_none=True)

        running_loss = 0.0
        running_acc = 0.0
        pair_used = 0
        micro_in_accum = 0
        t_ep = time.perf_counter()
        lr_now = _cosine_warmup_lr(opt_step_idx, total_opt_steps, args.lr, args.min_lr)
        _set_optimizer_lr(optimizer, lr_now)

        for step_idx, s in enumerate(epoch_items, start=1):
            prompt_cand: Optional[Dict[str, Any]] = None
            if rng.random() < 0.60:
                s_tok = int(s["speech_token"].numel())
                for _ in range(12):
                    cand = rng.choice(by_id_list)
                    if cand["id"] != s["id"] and (s_tok + int(cand["speech_token"].numel())) <= 380:
                        prompt_cand = cand
                        pair_used += 1
                        break

            with torch.amp.autocast("cuda", dtype=torch.bfloat16):
                loss, acc = _compute_llm_loss(llm, s, device, IGNORE_ID, th_accuracy, prompt_sample=prompt_cand)

            if not torch.isfinite(loss):
                raise RuntimeError(f"LLM 训练出现非有限 loss (epoch={epoch}, step={step_idx})：{loss}")

            running_loss += float(loss.detach().cpu())
            running_acc += float(acc.detach().cpu())

            # 计算当前累积组实际长度用于正确缩放梯度
            group_start = ((step_idx - 1) // args.grad_accum) * args.grad_accum
            group_len = min(args.grad_accum, len(epoch_items) - group_start)
            (loss / float(group_len)).backward()
            micro_in_accum += 1

            if micro_in_accum == group_len:
                torch.nn.utils.clip_grad_norm_(trainable_params, 1.0)
                optimizer.step()
                optimizer.zero_grad(set_to_none=True)
                micro_in_accum = 0
                opt_step_idx += 1
                lr_now = _cosine_warmup_lr(min(opt_step_idx, total_opt_steps - 1), total_opt_steps, args.lr, args.min_lr)
                _set_optimizer_lr(optimizer, lr_now)

            if step_idx % 100 == 0 or step_idx == len(epoch_items):
                peak_mb = torch.cuda.max_memory_reserved() / (1024 ** 2)
                print(
                    f"[llm][ep {epoch}/{args.epochs}][step {step_idx}/{len(epoch_items)}] "
                    f"avg_loss={running_loss / step_idx:.4f}, lr={lr_now:.2e}, peak_vram={peak_mb:.1f}MB, "
                    f"elapsed={time.perf_counter() - t_ep:.1f}s",
                    flush=True,
                )

        ep_sec = time.perf_counter() - t_ep
        val_metrics = _eval_llm(llm, val_items, val_prompts, device, IGNORE_ID, th_accuracy)
        train_loss_avg = round(running_loss / len(epoch_items), 5)
        train_acc_avg = round(running_acc / len(epoch_items), 5)

        ep_ckpt = out_dir / f"llm_lora_ep{epoch:02d}.pt"
        save_lora(
            llm.llm.model,
            ep_ckpt,
            metadata={
                "component": "llm",
                "speaker_id": speaker_id,
                "base_model": model_dir.name,
                "epoch": epoch,
                "train_loss": train_loss_avg,
                **val_metrics,
            },
        )

        is_best = val_metrics["val_loss_paired"] < best_trained_val
        if is_best:
            best_trained_val = val_metrics["val_loss_paired"]
            best_epoch = epoch
            shutil.copy2(ep_ckpt, best_ckpt)

        epochs_log.append({
            "epoch": epoch,
            "train_loss": train_loss_avg,
            "train_acc": train_acc_avg,
            "paired_ratio": round(pair_used / len(epoch_items), 3),
            **val_metrics,
            "epoch_sec": round(ep_sec, 1),
            "ckpt_path": str(ep_ckpt),
            "is_best": is_best,
        })
        print(
            f"[llm][epoch {epoch} summary] train_loss={train_loss_avg:.4f}, "
            f"val_loss_paired={val_metrics['val_loss_paired']:.4f}, val_loss_single={val_metrics['val_loss_single']:.4f}, "
            f"val_acc={val_metrics['val_acc_paired']:.4f}, sec={ep_sec:.1f}s, best={is_best}",
            flush=True,
        )

    hook_handle.remove()
    peak_alloc_mb = round(torch.cuda.max_memory_allocated() / (1024 ** 2), 1)
    peak_reserved_mb = round(torch.cuda.max_memory_reserved() / (1024 ** 2), 1)
    improved_over_ep0 = bool(best_trained_val < base_val["val_loss_paired"])

    report = {
        "component": "llm",
        "speaker_id": speaker_id,
        "base_model": model_dir.name,
        "trained_at": time.strftime("%Y-%m-%dT%H:%M:%S+08:00"),
        "dataset_pt": str(args.dataset_pt),
        "train_count": len(train_unique),
        "epoch_steps": len(train_epoch_pool),
        "prompt_pool_count": len(by_id_list),
        "val_count": len(val_items),
        "lora_config": {"r": args.r, "alpha": args.alpha, "dropout": args.dropout, "targets": list(LLM_LORA_TARGETS)},
        "train_config": {
            "epochs": args.epochs,
            "lr": args.lr,
            "min_lr": args.min_lr,
            "grad_accum": args.grad_accum,
            "seed": args.seed,
            "subset_key": args.subset_key,
            "raw_dry_repeat": args.raw_dry_repeat,
            "clean_prompt_p10": args.clean_prompt_p10,
            "actual_steps_per_epoch": len(train_epoch_pool),
        },
        "param_stats": param_stats,
        "epoch0_baseline": base_val,
        "best_epoch": best_epoch,
        "best_val_loss_paired": round(best_trained_val, 5),
        "improved_over_epoch0": improved_over_ep0,
        "best_ckpt": str(best_ckpt),
        "peak_allocated_mb": peak_alloc_mb,
        "peak_reserved_mb": peak_reserved_mb,
        "total_train_sec": round(time.perf_counter() - t_total_start, 1),
        "unexpected_keys_ignored": len(unexpected),
        "epochs": epochs_log,
    }
    log_path = out_dir / "llm_train_log.json"
    log_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[llm][done] best_ep={best_epoch}, improved_over_ep0={improved_over_ep0}, log={log_path}", flush=True)


def _make_flow_batch(s: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "speech_token": s["speech_token"].unsqueeze(0),
        "speech_token_len": torch.tensor([int(s["speech_token"].numel())], dtype=torch.int32),
        "speech_feat": s["speech_feat"].unsqueeze(0).to(dtype=torch.float32),
        "speech_feat_len": torch.tensor([int(s["speech_feat"].shape[0])], dtype=torch.int32),
        "embedding": s["embedding"].unsqueeze(0),
    }


@torch.no_grad()
def _eval_flow(
    flow_mod: Any,
    val_items: List[Dict[str, Any]],
    device: torch.device,
    passes: int = 3,
) -> Dict[str, float]:
    flow_mod.eval()
    random.seed(12345)
    torch.manual_seed(12345)
    torch.cuda.manual_seed_all(12345)

    losses: List[float] = []
    for _ in range(passes):
        for v in val_items:
            batch = _make_flow_batch(v)
            with torch.amp.autocast("cuda", dtype=torch.bfloat16):
                out = flow_mod(batch, device)
                loss = out["loss"]
            losses.append(float(loss.detach().cpu()))

    flow_mod.train()
    return {
        "val_loss": round(sum(losses) / max(1, len(losses)), 5),
        "val_draws": len(losses),
    }


def train_flow(args: argparse.Namespace) -> None:
    _setup_upstream_runtime(args.runtime_dir)
    model_dir = _resolve_model_dir(args)
    speaker_id = (getattr(args, "speaker_id", "") or "").strip()
    from hyperpyyaml import load_hyperpyyaml
    from lora_utils import count_parameters, inject_lora, lora_parameters, save_lora

    out_dir: Path = args.out_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    all_samples: List[Dict[str, Any]] = torch.load(str(args.dataset_pt), map_location="cpu", weights_only=True)
    train_unique, train_epoch_pool, val_items = select_training_and_val_items(
        all_samples,
        subset_key=args.subset_key,
        default_filter_key="flow_clean",
        raw_dry_repeat=args.raw_dry_repeat,
    )
    if not train_unique or not val_items:
        raise RuntimeError(f"Flow 训练集或验证集为空：train={len(train_unique)}, val={len(val_items)}")

    yaml_path = model_dir / "cosyvoice3.yaml"
    with yaml_path.open("r", encoding="utf-8") as f:
        configs = load_hyperpyyaml(
            f,
            overrides={
                "qwen_pretrain_path": str(model_dir / "CosyVoice-BlankEN"),
                "llm": None,
                "hift": None,
                "hifigan": None,
            },
        )
    flow = configs["flow"]
    sd = torch.load(str(model_dir / "flow.pt"), map_location="cpu", weights_only=True)
    missing, unexpected = flow.load_state_dict(sd, strict=False)
    del sd
    if missing:
        raise RuntimeError(f"flow.pt 存在缺失权重：{missing}")

    device = torch.device("cuda")
    flow = flow.to(device=device, dtype=torch.bfloat16)

    estimator = flow.decoder.estimator
    injected = inject_lora(
        estimator,
        FLOW_LORA_TARGETS,
        r=args.r,
        alpha=args.alpha,
        dropout=args.dropout,
        freeze_base=True,
    )
    for name, p in flow.named_parameters():
        if "lora_" not in name:
            p.requires_grad_(False)

    # 严格仅在 estimator.training=True 时设置 requires_grad 与开启 checkpoint，保证验证阶段零干扰
    def _first_block_prehook(mod: torch.nn.Module, hook_args: Any):
        if estimator.training and hook_args and not hook_args[0].requires_grad:
            return (hook_args[0].detach().requires_grad_(True), *hook_args[1:])
        return hook_args

    first_block_hook = estimator.transformer_blocks[0].register_forward_pre_hook(_first_block_prehook)
    orig_forwards = []
    for block in estimator.transformer_blocks:
        orig_fwd = block.forward
        orig_forwards.append((block, orig_fwd))

        @functools.wraps(orig_fwd)
        def _ckpt_fwd(x, t, mask=None, rope=None, _fn=orig_fwd, _est=estimator):
            if _est.training and torch.is_grad_enabled():
                return torch.utils.checkpoint.checkpoint(_fn, x, t, mask, rope, use_reentrant=False)
            return _fn(x, t, mask, rope)

        block.forward = _ckpt_fwd

    param_stats = count_parameters(flow)
    trainable_params = lora_parameters(flow)
    print(f"[flow] injected={len(injected)}, trainable={param_stats['trainable']} ({param_stats['trainable_ratio_pct']}%), "
          f"train_unique={len(train_unique)}, epoch_steps={len(train_epoch_pool)}, val={len(val_items)}", flush=True)

    torch.cuda.reset_peak_memory_stats()
    base_val = _eval_flow(flow, val_items, device, passes=3)
    print(f"[flow][epoch 0 baseline] val_loss={base_val['val_loss']:.5f} ({base_val['val_draws']} draws)", flush=True)

    optimizer = torch.optim.AdamW(trainable_params, lr=args.lr, weight_decay=0.01)
    steps_per_epoch = math.ceil(len(train_epoch_pool) / args.grad_accum)
    total_opt_steps = max(1, args.epochs * steps_per_epoch)
    opt_step_idx = 0

    best_trained_val = float("inf")
    best_epoch = 0
    best_ckpt = out_dir / "flow_lora_best.pt"
    epochs_log: List[Dict[str, Any]] = [
        {"epoch": 0, "train_loss": None, **base_val, "epoch_sec": 0.0, "is_best": False}
    ]
    t_total_start = time.perf_counter()

    # 训练前锁定随机种子（与验证固定种子分离）
    rng = random.Random(args.seed)
    torch.manual_seed(args.seed)
    torch.cuda.manual_seed_all(args.seed)

    for epoch in range(1, args.epochs + 1):
        # 每次从验证退出后重置为本轮确定性训练随机流
        random.seed(args.seed + epoch * 97)
        torch.manual_seed(args.seed + epoch * 97)
        torch.cuda.manual_seed_all(args.seed + epoch * 97)

        epoch_items = list(train_epoch_pool)
        rng.shuffle(epoch_items)
        flow.train()
        optimizer.zero_grad(set_to_none=True)

        running_loss = 0.0
        micro_in_accum = 0
        t_ep = time.perf_counter()
        lr_now = _cosine_warmup_lr(opt_step_idx, total_opt_steps, args.lr, args.min_lr)
        _set_optimizer_lr(optimizer, lr_now)

        for step_idx, s in enumerate(epoch_items, start=1):
            batch = _make_flow_batch(s)
            with torch.amp.autocast("cuda", dtype=torch.bfloat16):
                out = flow(batch, device)
                loss = out["loss"]

            if not torch.isfinite(loss):
                raise RuntimeError(f"Flow 训练出现非有限 loss (epoch={epoch}, step={step_idx})：{loss}")

            running_loss += float(loss.detach().cpu())
            group_start = ((step_idx - 1) // args.grad_accum) * args.grad_accum
            group_len = min(args.grad_accum, len(epoch_items) - group_start)
            (loss / float(group_len)).backward()
            micro_in_accum += 1

            if micro_in_accum == group_len:
                torch.nn.utils.clip_grad_norm_(trainable_params, 1.0)
                optimizer.step()
                optimizer.zero_grad(set_to_none=True)
                micro_in_accum = 0
                opt_step_idx += 1
                lr_now = _cosine_warmup_lr(min(opt_step_idx, total_opt_steps - 1), total_opt_steps, args.lr, args.min_lr)
                _set_optimizer_lr(optimizer, lr_now)

            if step_idx % 100 == 0 or step_idx == len(epoch_items):
                peak_mb = torch.cuda.max_memory_reserved() / (1024 ** 2)
                print(
                    f"[flow][ep {epoch}/{args.epochs}][step {step_idx}/{len(epoch_items)}] "
                    f"avg_loss={running_loss / step_idx:.5f}, lr={lr_now:.2e}, peak_vram={peak_mb:.1f}MB, "
                    f"elapsed={time.perf_counter() - t_ep:.1f}s",
                    flush=True,
                )

        ep_sec = time.perf_counter() - t_ep
        val_metrics = _eval_flow(flow, val_items, device, passes=3)
        train_loss_avg = round(running_loss / len(epoch_items), 5)

        ep_ckpt = out_dir / f"flow_lora_ep{epoch:02d}.pt"
        save_lora(
            estimator,
            ep_ckpt,
            metadata={
                "component": "flow_dit",
                "speaker_id": speaker_id,
                "base_model": model_dir.name,
                "epoch": epoch,
                "train_loss": train_loss_avg,
                **val_metrics,
            },
        )

        is_best = val_metrics["val_loss"] < best_trained_val
        if is_best:
            best_trained_val = val_metrics["val_loss"]
            best_epoch = epoch
            shutil.copy2(ep_ckpt, best_ckpt)

        epochs_log.append({
            "epoch": epoch,
            "train_loss": train_loss_avg,
            **val_metrics,
            "epoch_sec": round(ep_sec, 1),
            "ckpt_path": str(ep_ckpt),
            "is_best": is_best,
        })
        print(
            f"[flow][epoch {epoch} summary] train_loss={train_loss_avg:.5f}, "
            f"val_loss={val_metrics['val_loss']:.5f}, sec={ep_sec:.1f}s, best={is_best}",
            flush=True,
        )

    first_block_hook.remove()
    for block, orig_fwd in orig_forwards:
        block.forward = orig_fwd

    peak_alloc_mb = round(torch.cuda.max_memory_allocated() / (1024 ** 2), 1)
    peak_reserved_mb = round(torch.cuda.max_memory_reserved() / (1024 ** 2), 1)
    improved_over_ep0 = bool(best_trained_val < base_val["val_loss"])

    report = {
        "component": "flow",
        "speaker_id": speaker_id,
        "base_model": model_dir.name,
        "trained_at": time.strftime("%Y-%m-%dT%H:%M:%S+08:00"),
        "dataset_pt": str(args.dataset_pt),
        "train_count": len(train_unique),
        "epoch_steps": len(train_epoch_pool),
        "val_count": len(val_items),
        "lora_config": {"r": args.r, "alpha": args.alpha, "dropout": args.dropout, "targets": list(FLOW_LORA_TARGETS)},
        "train_config": {
            "epochs": args.epochs,
            "lr": args.lr,
            "min_lr": args.min_lr,
            "grad_accum": args.grad_accum,
            "seed": args.seed,
            "subset_key": args.subset_key or "flow_clean",
            "raw_dry_repeat": args.raw_dry_repeat,
            "clean_prompt_p10": args.clean_prompt_p10,
            "actual_steps_per_epoch": len(train_epoch_pool),
        },
        "param_stats": param_stats,
        "epoch0_baseline": base_val,
        "best_epoch": best_epoch,
        "best_val_loss": round(best_trained_val, 5),
        "improved_over_epoch0": improved_over_ep0,
        "best_ckpt": str(best_ckpt),
        "peak_allocated_mb": peak_alloc_mb,
        "peak_reserved_mb": peak_reserved_mb,
        "total_train_sec": round(time.perf_counter() - t_total_start, 1),
        "unexpected_keys_ignored": len(unexpected),
        "epochs": epochs_log,
    }
    log_path = out_dir / "flow_train_log.json"
    log_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[flow][done] best_ep={best_epoch}, improved_over_ep0={improved_over_ep0}, log={log_path}", flush=True)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--component", choices=("llm", "flow"), required=True)
    parser.add_argument("--dataset-pt", type=Path, required=True)
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--runtime-dir", type=Path, default=RUNTIME_DIR)
    parser.add_argument("--model-dir", type=Path, default=None)
    parser.add_argument("--speaker-id", type=str, default="")
    parser.add_argument("--epochs", type=int, default=6)
    parser.add_argument("--lr", type=float, default=8e-5)
    parser.add_argument("--min-lr", type=float, default=1e-5)
    parser.add_argument("--grad-accum", type=int, default=8)
    parser.add_argument("--r", type=int, default=16)
    parser.add_argument("--alpha", type=float, default=32.0)
    parser.add_argument("--dropout", type=float, default=0.08)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--subset-key", type=str, default="")
    parser.add_argument("--raw-dry-repeat", type=int, default=1)
    parser.add_argument("--clean-prompt-p10", type=float, default=None)
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    if args.component == "llm":
        train_llm(args)
    else:
        train_flow(args)


if __name__ == "__main__":
    main()
