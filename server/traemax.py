"""Trae Max Mode 请求级注入（is_max_mode）。

背景（2026-12-10 实测）：dsh-connect-trae 插件通过 Trae 自己的
`model_extra_config.v2_max_mode_enabled` 请求字段启用 Max 档；
aiwork 的 payload 层对 OpenAI 协议**原样透传** `is_max_mode` 字段
（其源码注释明确：请求直传 is_max_mode，payload 增补不删未知字段，可存活到上游）。
本模块把这招复制到管理端网关：Trae 平台的请求在转发前自动注入
`is_max_mode: true`，客户端无需使用 `-max` 后缀、无需改模型名。

实测证据：`deepseek-v4.1-flash` 直传 `is_max_mode: true` +
266,702 prompt tokens → HTTP 200（aiwork 日志 max_mode_injected=false，
说明字段是客户端直传走到上游的，不是 aiwork 注入）。

名单只列**逐个实测 200** 的 Trae 模型（2026-12-10 批量小请求探测）；
表外不注入——未知字段不冒进。
"""

from __future__ import annotations

# 2026-12-10 逐个 probe=200 的模型（全部 Trae 池模型；qoder 专属不在内）
MAX_MODE_MODELS = frozenset({
    "deepseek-v4-pro-official",
    "deepseek-v4.1-flash",
    "glm-5.3",
    "glm-5.3-flash",
    "glm-5.3-flashx",
    "kimi-k3",
    "minimax-m3",
    "minimax-m3.1-flash",
    "minimax-m4",
    "mimo-v2.6-flash",
    "mimo-v2.6-pro",
    "qwen3.8-flash",
    "qwen3.8-max",
    "step-5-preview",
    "doubao-seed-2.1-pro",
    "doubao-seed-2.1-turbo",
    "doubao-seed-code",
    "doubao-seed-evolving",
})


def _normalized(model: object) -> str:
    """去 cn:/global: 前缀、小写（**不剥 -max**：qwen3.8-max 是真模型名）。"""
    m = str(model or "").strip().lower()
    if m.startswith("cn:"):
        m = m[3:]
    elif m.startswith("global:"):
        m = m[7:]
    return m


def supports(model: object) -> bool:
    """先按整名判（qwen3.8-max 是真模型名），再按去 -max 后的基名判
    （glm-5.3-max 这类模型名变体）。"""
    m = _normalized(model)
    if m in MAX_MODE_MODELS:
        return True
    if m.endswith("-max") and m[:-4] in MAX_MODE_MODELS:
        return True
    return False


def inject(body: dict) -> bool:
    """给 Trae 请求体注入 is_max_mode=true（客户端已显式给值时不覆盖）。"""
    if not isinstance(body, dict):
        return False
    if body.get("is_max_mode") is not None:
        return False
    if not supports(body.get("model")):
        return False
    body["is_max_mode"] = True
    return True
