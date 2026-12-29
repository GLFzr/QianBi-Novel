# -*- coding: utf-8 -*-
"""0.21.0 模型画像预算、免费模型定价与兜底切换留痕（C2 / C4 / C5 / S3）。

纯标准库模块（零 app-top 依赖）：
- is_free_model / is_unpriced_model：消除免费/未知模型按 (2.0, 8.0) 假计费（A10）
- budget_profile_for_model：按非推理 / 推理 / 免费 verbose 模型分档预算（A9/A12）
- record_fallback_switch：兜底模型切换必写追踪日志与事件流（S3）
"""
from __future__ import annotations

import datetime
import json
import os

# 已知免费通道后缀/特征
_FREE_MARKERS = ("-free", ":free", "/free", "opencode/free", "free-tier")
# 推理/高思考输出模型特征
_REASONING_MARKERS = ("hy4", "r1", "reasoner", "thinking", "o1-", "o3-", "qwq", "longcat")

# 分档默认预算（calls / total_tokens / single_tokens / minutes）
BUDGET_PROFILES = {
    "standard": {
        "max_calls": 24,
        "max_total_tokens": 180000,
        "max_single_tokens": 32768,
        "max_minutes": 40,
    },
    "reasoning": {
        "max_calls": 32,
        "max_total_tokens": 262144,
        "max_single_tokens": 65536,
        "max_minutes": 60,
    },
    "free_verbose": {
        "max_calls": 40,
        "max_total_tokens": 393216,
        "max_single_tokens": 98304,
        "max_minutes": 90,
    },
}


def is_free_model(model: str, conn: dict = None) -> bool:
    """判定模型/连接是否属于免费通道（免触发假 chapter_cost_over）"""
    if isinstance(conn, dict) and conn.get("is_free"):
        return True
    m = str(model or "").strip().lower()
    if not m:
        return False
    return any(tok in m for tok in _FREE_MARKERS)


def budget_profile_name(model: str, conn: dict = None) -> str:
    m = str(model or "").strip().lower()
    if is_free_model(m, conn) and any(k in m for k in _REASONING_MARKERS):
        return "free_verbose"
    if any(k in m for k in _REASONING_MARKERS):
        return "reasoning"
    return "standard"


def budget_for_model(model: str, user_limits: dict = None, conn: dict = None) -> dict:
    """组合模型画像默认档与用户显式覆写（用户显式正值或 0 优先）"""
    prof = dict(BUDGET_PROFILES[budget_profile_name(model, conn)])
    if isinstance(user_limits, dict):
        for k, v in user_limits.items():
            if k in prof and v is not None:
                prof[k] = v
    return prof


def record_fallback_switch(proj: str, ch: int, from_model: str,
                           to_model: str, reason: str) -> dict:
    """S3：兜底模型切换必须落盘至 `追踪/session_events.jsonl`（不再静默隐身）"""
    ev = {
        "ts": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "event": "fallback_model_switch",
        "ch": int(ch or 0),
        "from_model": str(from_model or ""),
        "to_model": str(to_model or ""),
        "reason": str(reason or "")[:160],
    }
    if proj:
        path = os.path.join(proj, "追踪", "session_events.jsonl")
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "a", encoding="utf-8", newline="\n") as f:
                f.write(json.dumps(ev, ensure_ascii=False) + "\n")
        except OSError as _oe:
            __import__("logging").getLogger("qianbi.core").warning(
                "fallback_model_switch 落盘失败：%s", _oe)
    return ev
