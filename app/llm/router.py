# -*- coding: utf-8 -*-
"""任务槽位路由：写作槽 / 辅助槽 / 审校槽 → 各自连接对应的 LLMClient"""
from ..slots import SLOT_LABELS, SLOT_ORDER, slot_connection
from . import local as local_ep
from .client import LLMClient


class ModelRouter:
    """按槽位分发 LLMClient；共享底层配置，调用统计聚合"""

    def __init__(self, cfg: dict, stage_params: dict = None, payload_defaults: dict = None):
        self.cfg = cfg
        # 预设覆盖层两层：全书采样基线打底 + 阶段参数表 {phase: {参数: 值}} 压顶
        self.stage_params = dict(stage_params or {})
        self.payload_defaults = dict(payload_defaults or {})
        self._clients = {}

    def client(self, slot: str) -> LLMClient:
        if slot not in self._clients:
            conn = slot_connection(self.cfg, slot)
            if not conn:
                from .client import LLMError
                raise LLMError(f"槽位 {SLOT_LABELS.get(slot, slot)} 未绑定任何连接")
            llm_cfg = self.cfg.get("llm", {})
            self._clients[slot] = LLMClient.from_connection(
                conn,
                max_retries=llm_cfg.get("max_retries", 2),
                backoff_base=llm_cfg.get("backoff_base", 2.0),
                slot=slot,   # 用量统计维度（插件）
                payload_defaults=self.payload_defaults,
                stage_params=self.stage_params,
            )
        return self._clients[slot]

    def set_preset_params(self, stage_params: dict = None, payload_defaults: dict = None):
        """换预设/下一章生效入口：两层覆盖整表重绑（原地改写会让并发读看到半个表）"""
        self.stage_params = dict(stage_params or {})
        self.payload_defaults = dict(payload_defaults or {})
        for client in self._clients.values():
            client.stage_params = self.stage_params
            client.payload_defaults = self.payload_defaults

    def invalidate(self):
        """配置变更后调用，丢弃缓存客户端"""
        self._clients.clear()

    def slot_model_name(self, slot: str) -> str:
        conn = slot_connection(self.cfg, slot)
        return conn.get("model", "") if conn else ""

    def slot_display(self, slot: str) -> str:
        conn = slot_connection(self.cfg, slot)
        if not conn:
            return "未配置"
        return f"{conn.get('name', '')} · {conn.get('model', '')}"

    def any_api_key_missing(self) -> bool:
        """任一已绑定连接（含 stage_params 直指连接）的 api_key 为空（本地回环接口除外）"""
        checked = list(SLOT_ORDER)
        for _ph, _cfg in (self.stage_params or {}).items():
            if isinstance(_cfg, dict) and _cfg.get("slot"):
                s = str(_cfg["slot"])
                if s not in checked:
                    checked.append(s)
        for slot in checked:
            conn = slot_connection(self.cfg, slot)
            if not conn:
                return True
            if local_ep.needs_api_key(conn):
                return True
        return False

    def total_tokens(self) -> int:
        return sum(c.total_prompt_tokens + c.total_completion_tokens for c in self._clients.values())

    def estimate_cost(self) -> float:
        """粗估成本（元）：免费通道计 0，其余按 DeepSeek 官方价位加权"""
        cost = 0.0
        for client in self._clients.values():
            model = (client.model or "").lower()
            conn = slot_connection(self.cfg, getattr(client, "slot", "")) or {}
            if conn.get("is_free") or any(tok in model for tok in ("-free", ":free", "/free", "opencode/free", "free-tier")):
                continue
            if "flash" in model or "mini" in model:
                in_rate, out_rate = 1.0, 2.0  # 元/百万 tokens 量级
            else:
                in_rate, out_rate = 2.0, 8.0
            cost += client.total_prompt_tokens / 1e6 * in_rate
            cost += client.total_completion_tokens / 1e6 * out_rate
        return cost
