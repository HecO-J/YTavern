"""Built-in service templates. A service identity never comes from a model name."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Tuple

from backend.core.security import url_origin
from backend.llm.contracts import VendorGroup


@dataclass(frozen=True)
class VendorSpec:
    id: str
    name: str
    group: VendorGroup
    protocol: str
    default_base_url: str
    requires_key: bool
    key_console_url: str = ""
    trusted_origins: Tuple[str, ...] = ()
    dialect: str = ""
    supported_dialects: Tuple[Dict[str, str], ...] = ()
    default_models: Tuple[Dict[str, Any], ...] = ()
    models_path: str = ""
    chat_path: str = ""
    responses_path: str = ""
    sticky_session_header: str = ""
    description: str = ""


SUPPORTED_DIALECTS: Tuple[Dict[str, str], ...] = tuple(
    {"id": key, "label": label} for key, label in (
        ("standard", "标准兼容"), ("deepseek", "DeepSeek"), ("openai", "OpenAI"),
        ("qwen", "通义千问"), ("doubao", "豆包"), ("kimi", "Kimi"), ("zhipu", "智谱 GLM"),
        ("minimax", "MiniMax"), ("xai", "xAI Grok"), ("openrouter", "OpenRouter"),
        ("siliconflow", "硅基流动"), ("vllm", "vLLM"),
    )
)


def _model(mid: str, name: str, mode: str = "auto") -> Dict[str, Any]:
    # Capabilities live in the catalog. Copying them here would create stale overrides on save.
    return {"id": mid, "name": name, "thinking_mode": mode, "enabled": True}


def _vendor(
    key: str, name: str, group: VendorGroup, url: str, description: str, console: str = "",
    *, protocol: str = "openai_compat", dialect: str = "", requires_key: bool = True,
    models: Tuple[Dict[str, Any], ...] = (),
) -> VendorSpec:
    return VendorSpec(
        id=key, name=name, group=group, protocol=protocol, default_base_url=url,
        requires_key=requires_key, key_console_url=console,
        trusted_origins=("://".join(url_origin(url)),) if url else (),
        dialect=dialect or key, supported_dialects=SUPPORTED_DIALECTS if key == "custom" else (),
        default_models=models, description=description,
    )


VENDOR_SPECS: Dict[str, VendorSpec] = {spec.id: spec for spec in (
    _vendor("deepseek", "DeepSeek 官方", "domestic", "https://api.deepseek.com",
            "支持按模型调整思考强度。", "https://platform.deepseek.com/api_keys",
            models=(_model("deepseek-flash", "DeepSeek-V4.1-Flash (1M)"),
                    _model("deepseek-v4-pro", "DeepSeek-V4-Pro"))),
    _vendor("qwen", "阿里通义千问 DashScope", "domestic", "https://dashscope.aliyuncs.com/compatible-mode/v1",
            "阿里云百炼兼容接口，可设置思考预算。", "https://bailian.console.aliyun.com/",
            models=(_model("qwen-plus", "Qwen Plus"), _model("qwen-flash", "Qwen Flash"))),
    _vendor("doubao", "火山方舟 豆包", "domestic", "https://ark.cn-beijing.volces.com/api/v3",
            "可填写模型名或方舟接入点 ID。", "https://console.volcengine.com/ark"),
    _vendor("kimi", "月之暗面 Kimi", "domestic", "https://api.moonshot.cn/v1",
            "按系列处理思考与固定采样参数。", "https://platform.moonshot.cn/console/api-keys",
            models=(_model("kimi-k2.6", "Kimi K2.6"),)),
    _vendor("zhipu", "智谱 GLM", "domestic", "https://open.bigmodel.cn/api/paas/v4",
            "支持智谱开放平台与 Coding 接口。", "https://open.bigmodel.cn/usercenter/proj-mgmt/apikeys",
            models=(_model("glm-5", "GLM-5"), _model("glm-4.5", "GLM-4.5"))),
    _vendor("minimax", "MiniMax", "domestic", "https://api.minimaxi.com/v1",
            "MiniMax 开放平台兼容接口。", "https://platform.minimaxi.com/user-center/basic-information/interface-key",
            models=(_model("MiniMax-M2", "MiniMax M2"),)),
    _vendor("openai", "OpenAI", "global", "https://api.openai.com/v1",
            "支持 Chat Completions 与 Responses。", "https://platform.openai.com/api-keys",
            models=(_model("gpt-4o-mini", "GPT-4o mini", "tag_fallback"), _model("gpt-5", "GPT-5"))),
    _vendor("anthropic", "Anthropic Claude", "global", "https://api.anthropic.com",
            "Claude Messages 原生接口，支持显式缓存。", "https://console.anthropic.com/settings/keys",
            protocol="anthropic", models=(_model("claude-sonnet-4-5", "Claude Sonnet 4.5"),
                                          _model("claude-sonnet-4-6", "Claude Sonnet 4.6"))),
    _vendor("gemini", "Google Gemini", "global", "https://generativelanguage.googleapis.com/v1beta",
            "Gemini 原生接口，单独计算输入上限。", "https://aistudio.google.com/apikey",
            protocol="gemini", models=(_model("gemini-2.5-flash", "Gemini 2.5 Flash"),)),
    _vendor("xai", "xAI Grok", "global", "https://api.x.ai/v1",
            "Grok 系列兼容接口。", "https://console.x.ai/", models=(_model("grok-4", "Grok 4"),)),
    _vendor("openrouter", "OpenRouter", "aggregate_local", "https://openrouter.ai/api/v1",
            "模型能力以路由平台的目录为准。", "https://openrouter.ai/settings/keys"),
    _vendor("siliconflow", "SiliconFlow (硅基流动)", "aggregate_local", "https://api.siliconflow.cn/v1",
            "思考预算与正文上限分开计算。", "https://cloud.siliconflow.cn/account/ak"),
    _vendor("ollama", "Ollama (本地部署)", "aggregate_local", "http://127.0.0.1:11434/v1",
            "从本机 Ollama 读取已安装的模型。", requires_key=False, dialect="standard"),
    _vendor("lmstudio", "LM Studio (本地部署)", "aggregate_local", "http://127.0.0.1:1234/v1",
            "连接 LM Studio 本地服务。", requires_key=False, dialect="standard"),
    _vendor("vllm", "vLLM (本地部署)", "aggregate_local", "http://127.0.0.1:8000/v1",
            "通过聊天模板控制思考开关。", requires_key=False),
    _vendor("custom", "自定义兼容网关", "custom", "",
            "填写网关地址，可选用上游支持的厂商方言。", dialect="standard"),
)}


def get_vendor_spec(vendor_or_template: str) -> Optional[VendorSpec]:
    key = str(vendor_or_template or "").strip().lower()
    return VENDOR_SPECS.get("deepseek" if key == "deepseek-official" else key)


def resolve_vendor_id(provider: Mapping[str, Any]) -> str:
    for field in ("vendor", "template", "id"):
        spec = get_vendor_spec(provider.get(field, ""))
        if spec:
            return spec.id
    protocol = provider.get("protocol") or provider.get("provider_type")
    if protocol in ("anthropic", "gemini", "openai_responses"):
        return "openai" if protocol == "openai_responses" else protocol
    if provider.get("vendor_dialect") or provider.get("dialect"):
        # Older ConnectionProfiles can have a dialect but still carry the default base URL.
        return "custom"
    origin = "://".join(url_origin(provider.get("base_url", "")))
    return next((spec.id for spec in VENDOR_SPECS.values() if origin in spec.trusted_origins), "custom")


def resolve_dialect_id(provider: Mapping[str, Any]) -> str:
    spec = VENDOR_SPECS[resolve_vendor_id(provider)]
    selected = str(provider.get("vendor_dialect") or provider.get("dialect") or "").strip().lower()
    if any(selected == option["id"] for option in spec.supported_dialects):
        return selected
    return spec.dialect


def list_vendor_templates() -> List[Dict[str, Any]]:
    return [
        {
            "template": spec.id, "vendor": spec.id, "group": spec.group, "name": spec.name,
            "protocol": spec.protocol, "base_url": spec.default_base_url, "requires_key": spec.requires_key,
            "default_models": deepcopy(list(spec.default_models)), "dialect": spec.dialect,
            "dialects": deepcopy(list(spec.supported_dialects)), "key_console_url": spec.key_console_url,
            "description": spec.description,
        }
        for spec in VENDOR_SPECS.values()
    ]
