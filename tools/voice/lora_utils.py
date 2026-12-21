# -*- coding: utf-8 -*-
"""零外部依赖的纯 PyTorch LoRA 注入、开关、保存与加载工具。

兼容 bf16/fp16 冻结基座 + fp32 LoRA 可训练权重，支持关闭时与原生基座逐 bit 一致。
"""
from __future__ import annotations

import math
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import torch
import torch.nn as nn
import torch.nn.functional as F


class LoRALinear(nn.Module):
    """包装已有 nn.Linear 的 LoRA 适配层。"""

    def __init__(
        self,
        base_layer: nn.Linear,
        r: int = 16,
        alpha: float = 32.0,
        dropout: float = 0.05,
    ) -> None:
        super().__init__()
        if not isinstance(base_layer, nn.Linear):
            raise TypeError(f"LoRALinear 仅支持包装 nn.Linear，收到 {type(base_layer)}")
        if r <= 0:
            raise ValueError(f"LoRA rank r 必须为正整数，收到 {r}")

        self.base = base_layer
        self.base.weight.requires_grad_(False)
        if self.base.bias is not None:
            self.base.bias.requires_grad_(False)

        self.r = int(r)
        self.alpha = float(alpha)
        self.dropout_p = float(dropout)
        self.scaling = self.alpha / float(self.r)
        self.scale: float = 1.0
        self._merged_scale: float = 1.0
        self.enabled = True
        self.merged = False
        self._base_weight_backup: Optional[torch.Tensor] = None

        device = self.base.weight.device
        self.dropout = nn.Dropout(self.dropout_p) if self.dropout_p > 0.0 else nn.Identity()
        self.lora_A = nn.Parameter(
            torch.empty(self.r, self.base.in_features, device=device, dtype=torch.float32)
        )
        self.lora_B = nn.Parameter(
            torch.zeros(self.base.out_features, self.r, device=device, dtype=torch.float32)
        )
        nn.init.kaiming_uniform_(self.lora_A, a=math.sqrt(5))
        nn.init.zeros_(self.lora_B)
        self.train(bool(base_layer.training))

    @property
    def in_features(self) -> int:
        return self.base.in_features

    @property
    def out_features(self) -> int:
        return self.base.out_features

    @property
    def weight(self) -> torch.Tensor:
        return self.base.weight

    @property
    def bias(self) -> Optional[torch.Tensor]:
        return self.base.bias

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        base_out = F.linear(x, self.base.weight, self.base.bias)
        if not self.enabled or self.merged or self.scale == 0.0:
            return base_out
        x_in = self.dropout(x)
        if x_in.dtype != self.lora_A.dtype:
            x_in = x_in.to(dtype=self.lora_A.dtype)
        delta = F.linear(F.linear(x_in, self.lora_A), self.lora_B) * (self.scaling * self.scale)
        if delta.dtype != base_out.dtype:
            delta = delta.to(dtype=base_out.dtype)
        return base_out + delta

    @torch.no_grad()
    def merge(self, *, keep_exact_backup: bool = False) -> None:
        if self.merged:
            return
        if keep_exact_backup and self._base_weight_backup is None:
            self._base_weight_backup = self.base.weight.detach().to(device="cpu", copy=True)
        delta_w = (self.lora_B @ self.lora_A) * (self.scaling * self.scale)
        merged_w = (self.base.weight.data.float() + delta_w.to(device=self.base.weight.device, dtype=torch.float32)).to(
            dtype=self.base.weight.dtype
        )
        self.base.weight.data.copy_(merged_w)
        self._merged_scale = self.scale
        self.merged = True

    @torch.no_grad()
    def unmerge(self) -> None:
        if not self.merged:
            return
        if self._base_weight_backup is not None:
            self.base.weight.data.copy_(
                self._base_weight_backup.to(device=self.base.weight.device, dtype=self.base.weight.dtype)
            )
        else:
            delta_w = (self.lora_B @ self.lora_A) * (self.scaling * self._merged_scale)
            self.base.weight.data.sub_(delta_w.to(device=self.base.weight.device, dtype=self.base.weight.dtype))
        self.merged = False


def _matches_target(full_name: str, targets: Sequence[str]) -> bool:
    for suffix in targets:
        if full_name == suffix or full_name.endswith("." + suffix):
            return True
    return False


def _resolve_parent_and_key(root: nn.Module, path: str) -> Tuple[nn.Module, str]:
    parts = path.split(".")
    parent = root
    for part in parts[:-1]:
        parent = parent._modules[part]
    return parent, parts[-1]


def inject_lora(
    root: nn.Module,
    target_suffixes: Sequence[str],
    *,
    r: int = 16,
    alpha: float = 32.0,
    dropout: float = 0.05,
    freeze_base: bool = True,
) -> List[str]:
    """将匹配的 nn.Linear 替换为 LoRALinear 并返回注入路径列表。"""
    if freeze_base:
        for param in root.parameters():
            param.requires_grad_(False)

    to_replace: List[Tuple[str, nn.Linear]] = []
    skip_prefixes: List[str] = []
    for name, module in root.named_modules():
        if isinstance(module, LoRALinear):
            skip_prefixes.append(name + ".")
            continue
        if any(name.startswith(pref) for pref in skip_prefixes):
            continue
        if isinstance(module, nn.Linear) and _matches_target(name, target_suffixes):
            to_replace.append((name, module))

    injected: List[str] = []
    for name, linear in to_replace:
        parent, child_key = _resolve_parent_and_key(root, name)
        wrapped = LoRALinear(linear, r=r, alpha=alpha, dropout=dropout)
        parent._modules[child_key] = wrapped
        injected.append(name)

    return injected


def iter_lora_modules(root: nn.Module) -> Iterable[Tuple[str, LoRALinear]]:
    for name, module in root.named_modules():
        if isinstance(module, LoRALinear):
            yield name, module


def set_lora_enabled(root: nn.Module, enabled: bool) -> int:
    count = 0
    for _, module in iter_lora_modules(root):
        if not enabled and module.merged:
            module.unmerge()
        module.enabled = bool(enabled)
        count += 1
    return count


def set_lora_scale(root: nn.Module, scale: float) -> int:
    """设置全部 LoRA 层的推理缩放系数（必要时先解除 merge，保证生效）。"""
    scale_val = float(scale)
    count = 0
    for _, module in iter_lora_modules(root):
        if module.merged:
            module.unmerge()
        module.scale = scale_val
        count += 1
    return count


def merge_lora(root: nn.Module, *, keep_exact_backup: bool = False) -> int:
    count = 0
    for _, module in iter_lora_modules(root):
        module.merge(keep_exact_backup=keep_exact_backup)
        count += 1
    return count


def unmerge_lora(root: nn.Module) -> int:
    count = 0
    for _, module in iter_lora_modules(root):
        module.unmerge()
        count += 1
    return count


def lora_parameters(root: nn.Module) -> List[nn.Parameter]:
    params: List[nn.Parameter] = []
    for _, module in iter_lora_modules(root):
        params.append(module.lora_A)
        params.append(module.lora_B)
    return params


def count_parameters(root: nn.Module) -> Dict[str, Any]:
    total = sum(p.numel() for p in root.parameters())
    trainable = sum(p.numel() for p in root.parameters() if p.requires_grad)
    lora_num = sum(p.numel() for p in lora_parameters(root))
    return {
        "total": int(total),
        "trainable": int(trainable),
        "lora": int(lora_num),
        "trainable_ratio_pct": round((trainable / max(1, total)) * 100.0, 4),
    }


def lora_state_dict(root: nn.Module) -> Dict[str, torch.Tensor]:
    state: Dict[str, torch.Tensor] = {}
    for name, module in iter_lora_modules(root):
        state[f"{name}.lora_A"] = module.lora_A.detach().cpu().float().clone()
        state[f"{name}.lora_B"] = module.lora_B.detach().cpu().float().clone()
    return state


def save_lora(
    root: nn.Module,
    path: Path | str,
    metadata: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    modules = list(iter_lora_modules(root))
    if not modules:
        raise RuntimeError("模型中未找到任何 LoRALinear 层，无法保存 LoRA 权重。")

    first = modules[0][1]
    payload: Dict[str, Any] = {
        "format": "ytavern_cosyvoice3_lora_v1",
        "r": first.r,
        "alpha": first.alpha,
        "dropout": first.dropout_p,
        "target_modules": [name for name, _ in modules],
        "state_dict": lora_state_dict(root),
        "metadata": dict(metadata or {}),
    }
    torch.save(payload, str(path))
    return {
        "path": str(path),
        "size_bytes": path.stat().st_size,
        "num_modules": len(modules),
        "r": first.r,
        "alpha": first.alpha,
    }


def load_lora(
    root: nn.Module,
    path: Path | str,
    *,
    strict: bool = True,
    enabled: bool = True,
    scale: float = 1.0,
) -> Dict[str, Any]:
    path = Path(path)
    payload = torch.load(str(path), map_location="cpu", weights_only=True)
    target_modules: List[str] = list(payload["target_modules"])
    r = int(payload["r"])
    alpha = float(payload["alpha"])
    dropout = float(payload.get("dropout", 0.0))
    state_dict: Dict[str, torch.Tensor] = payload["state_dict"]
    scale_val = float(scale)

    existing = dict(iter_lora_modules(root))
    missing_wrap = [name for name in target_modules if name not in existing]
    if missing_wrap:
        injected = inject_lora(
            root,
            missing_wrap,
            r=r,
            alpha=alpha,
            dropout=dropout,
            freeze_base=False,
        )
        if strict and len(injected) != len(missing_wrap):
            missing = sorted(set(missing_wrap) - set(injected))
            raise RuntimeError(f"加载 LoRA 时有目标模块未在模型中找到：{missing[:8]}")

    existing = dict(iter_lora_modules(root))
    loaded = 0
    for name in target_modules:
        if name not in existing:
            if strict:
                raise RuntimeError(f"模型中缺少已注入的 LoRA 模块：{name}")
            continue
        mod = existing[name]
        if mod.r != r:
            raise RuntimeError(f"模块 {name} 的已有 rank={mod.r} 与权重 rank={r} 不一致，无法原地覆盖")
        if mod.merged:
            mod.unmerge()
        mod.alpha = alpha
        mod.scaling = alpha / float(r)
        mod.scale = scale_val
        a_key = f"{name}.lora_A"
        b_key = f"{name}.lora_B"
        device = mod.base.weight.device
        mod.lora_A.data.copy_(state_dict[a_key].to(device=device, dtype=torch.float32))
        mod.lora_B.data.copy_(state_dict[b_key].to(device=device, dtype=torch.float32))
        mod.enabled = bool(enabled)
        mod.train(bool(mod.base.training))
        loaded += 1

    return {
        "path": str(path),
        "loaded_modules": loaded,
        "r": r,
        "alpha": alpha,
        "scale": scale_val,
        "metadata": payload.get("metadata", {}),
    }
