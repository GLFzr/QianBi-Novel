# -*- coding: utf-8 -*-
"""0.21.0 分环节 L0 契约校验、上游返工标记与题材分级判据（P1 / P2 / P3 / G7）。

对应 docs/分环节产物契约与验收标准_v1.md：
- P2 核心设定 `题材定位.md`：八节结构/金手指四条款/授权自创清单
- P3 全书大纲 `大纲.md`：总字数与卷章数 ±5% 数学对账 + 卷契约六字段
- P4 章数规划：章数 × 章字数 = 总字数 ±5%
- P5 章节细纲：必填字段 + 伏笔回收窗口 + 预算偏差
- P1 轻量单元分章卡：从大纲抽出或生成提示用的简洁结构
- P3 标题归一比对 + 上游变更受影响下游章标记
- G7 题材分级 M3 跨章 3-gram 阈值 + D7/D9/D10 节奏/对白/长线期待量化提示
"""
from __future__ import annotations

import json
import os
import re

from . import plot_stall

# ---------- G7 题材分级 M3 跨章复现阈值（A16：权谋 1.74 > 玄幻 1.51 > 悬疑 1.37） ----------
GENRE_REPEAT_RATIO_LIMITS = {
    "悬疑": 1.45,
    "科幻": 1.45,
    "都市": 1.50,
    "玄幻": 1.60,
    "仙侠": 1.60,
    "权谋": 1.80,
    "历史": 1.80,
}
DEFAULT_REPEAT_RATIO_LIMIT = 1.50


def repeat_ratio_limit_for_genre(genre: str) -> float:
    g = str(genre or "")
    for k, lim in GENRE_REPEAT_RATIO_LIMITS.items():
        if k in g:
            return lim
    return DEFAULT_REPEAT_RATIO_LIMIT


# ---------- P2 A2 核心设定契约 ----------

_GF_CLAUSES = ("消耗", "限制", "反噬", "成长")


def validate_core_setting(text: str) -> dict:
    """校验 P2 核心设定（题材定位.md）L0 契约"""
    body = (text or "").strip()
    missing = []
    if not body:
        return {"ok": False, "missing": ["全文为空"], "status": "FAIL"}
    if not re.search(r"金手指|能力|外挂|系统|底牌|核心机制", body):
        missing.append("金手指/核心机制条款")
    else:
        absent_clauses = [c for c in _GF_CLAUSES if c not in body]
        if len(absent_clauses) >= 3:
            missing.append("金手指四条款(" + "/".join(absent_clauses) + ")")
    if not re.search(r"授权自创|允许自创|自创清单|自由发挥边界", body):
        missing.append("授权自创清单")
    if not re.search(r"冲突|矛盾|阻碍|对手", body):
        missing.append("核心冲突")
    if not re.search(r"角色|人物|主角|配角", body):
        missing.append("角色设定表")
    if not re.search(r"势力|阵营|组织|门派|公司|机构", body):
        missing.append("势力/组织表")
    return {
        "ok": len(missing) == 0,
        "missing": missing,
        "status": "PASS" if not missing else "DEGRADED",
    }


# ---------- P3 A3 全书大纲契约 ----------

_VOL_REQUIRED_FIELDS = ("功能", "阶段", "契约", "储备", "单元", "事件")


def validate_volume_outline(text: str, total_words_wan: int = 0,
                            chapter_words: int = 3000) -> dict:
    """校验 P3 全书大纲（大纲.md）：数学对账 ±5% + 卷契约要素 + 卷章连续"""
    body = (text or "").strip()
    missing = []
    if not body:
        return {"ok": False, "missing": ["大纲为空"], "status": "FAIL"}
    vols = plot_stall.extract_volume_counts(body)
    if not vols:
        missing.append("可识别的卷章数规划")
    vol_sum = sum((v[1] if isinstance(v, tuple) else int(v)) for v in vols) if vols else 0
    if total_words_wan and chapter_words and vol_sum:
        expected_ch = round(total_words_wan * 10000 / chapter_words)
        if expected_ch > 0:
            drift = abs(vol_sum - expected_ch) / expected_ch
            if drift > 0.05:
                missing.append(f"卷章总和({vol_sum})与目标章数({expected_ch})偏差 {drift:.1%} > 5%")
    absent_fields = [f for f in _VOL_REQUIRED_FIELDS if f not in body]
    if len(absent_fields) >= 3:
        missing.append("卷契约关键字段(" + "/".join(absent_fields) + ")")
    return {
        "ok": len(missing) == 0,
        "missing": missing,
        "vol_counts": vols,
        "status": "PASS" if not missing else "DEGRADED",
    }


# ---------- P4 A4 章数规划契约 ----------

def validate_chapter_plan_math(total_words_wan: int, chapter_words: int,
                               total_chapters: int) -> dict:
    """校验 P4 章数规划：章数 × 章字数 = 总字数 ±5%"""
    if not (total_words_wan and chapter_words and total_chapters):
        return {"ok": True, "missing": [], "status": "PASS"}
    target = total_words_wan * 10000
    actual = chapter_words * total_chapters
    drift = abs(actual - target) / max(1, target)
    ok = drift <= 0.05
    return {
        "ok": ok,
        "drift": round(drift, 4),
        "missing": [] if ok else [f"章数({total_chapters})×章字数({chapter_words})={actual} 偏离目标 {target}（{drift:.1%}）"],
        "status": "PASS" if ok else "FAIL",
    }


# ---------- P5 B1 细纲契约（补充预算偏差检查） ----------

def validate_outline_budget(outline_text: str, target_words: int) -> list:
    """检查细纲中若明写各场景/拍段字数预算，其合计偏差是否 >15%"""
    if not outline_text or not target_words:
        return []
    nums = [int(n) for n in re.findall(r"(?:约|预算|字数)?\s*(\d{3,4})\s*字", outline_text)]
    # 排除整章目标自身（单值或等于目标）
    parts = [n for n in nums if 100 <= n < target_words * 0.9]
    if len(parts) < 2:
        return []
    total = sum(parts)
    drift = abs(total - target_words) / max(1, target_words)
    if drift > 0.15:
        return [f"细纲分段字数预算合计 {total} 字，偏离目标 {target_words} 字（{drift:.1%} > 15%）"]
    return []


# ---------- P1 轻量单元分章卡 ----------

def has_chapter_nodes_for_range(outline_text: str, start: int, end: int) -> bool:
    """检查大纲里 [start, end] 范围内是否覆盖有 `### 第N章` 轻量分章节点"""
    hits = {int(m) for m in re.findall(r"###\s*第\s*(\d+)\s*章", outline_text or "")}
    return any(n in hits for n in range(start, end + 1))


def unit_chapter_card_hint(start: int, end: int) -> str:
    """P1 提示：要求卷 2+ 细纲生成前先内联简洁单元分章卡并控制细纲瘦身"""
    return (
        f"\n\n【单元轻量分章卡 & 瘦身约束（0.21.0）】\n"
        f"- 若大纲未列出第 {start}-{end} 章逐章节点，先用每章 2–3 行拟定"
        f"「时间｜地点｜核心事件｜推进目标｜出场人物｜爽点类型」。\n"
        f"- 单章细纲控制在 600–800 字以内：重点写「本章必须推进到什么新局面」，"
        f"禁止堆砌超过 800 字的禁令列表。"
    )


# ---------- P3 标题归一比对 & 受影响下游章标脏 ----------

def normalize_title(title: str) -> str:
    t = str(title or "").strip()
    t = re.sub(r"^#*\s*第\s*\d+\s*章[：:_\s\-]*", "", t)
    t = re.sub(r"\.md$", "", t, flags=re.I)
    t = re.sub(r"[\s《》「」『』“”\"'，。、：:！!？?·\-_]+", "", t)
    return t.lower()


def title_matches_outline(outline_title: str, prose_title: str) -> bool:
    a, b = normalize_title(outline_title), normalize_title(prose_title)
    if not a or not b:
        return True
    return a == b or a in b or b in a


def mark_downstream_stale(proj: str, from_chapter: int, reason: str) -> list:
    """P3 上游修订后标记受影响下游章（供 UI 提醒作者复审，不自动静默重跑烧钱）"""
    path = os.path.join(proj, "追踪", "待复审下游.json")
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = {"version": 1, "items": []}
    item = {"from_chapter": int(from_chapter), "reason": str(reason or "")[:120]}
    data.setdefault("items", []).append(item)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    return data["items"]


# ---------- G7 D7/D9/D10 量化质量顾问（补充六维所缺三维） ----------

def quality_dimensions_advisory(prose: str, outline: str = "") -> dict:
    """零 LLM 量化评估 D7 节奏 / D9 对白 / D10 长线期待（advisory）"""
    body = prose or ""
    paras = [p.strip() for p in body.splitlines() if p.strip() and not p.strip().startswith("#")]
    chars = sum(len(p) for p in paras) or 1
    dlg_chars = sum(len(m) for m in re.findall(r"[“「][^”」]*[”」]", body))
    dlg_char_ratio = round(dlg_chars / chars, 3)
    avg_plen = round(chars / max(1, len(paras)), 1)
    notes = []
    if len(paras) < 18 or avg_plen > 85:
        notes.append(f"D7节奏：段落偏少/偏长（{len(paras)} 段，均段 {avg_plen} 字，建议 40–65 字）")
    if dlg_char_ratio < 0.12 and chars >= 800:
        notes.append(f"D9对白：对白字符占比偏低（{dlg_char_ratio:.1%}），建议增加冲突性对话")
    if dlg_char_ratio > 0.65:
        notes.append(f"D9对白：对白占比过高（{dlg_char_ratio:.1%}），注意补充动作与场景描写")
    if outline and not re.search(r"伏笔|悬念|未闭合|下一章|倒计时", outline):
        notes.append("D10长线期待：细纲缺伏笔/未闭合问题钩连")
    return {
        "para_count": len(paras),
        "avg_para_len": avg_plen,
        "dialogue_char_ratio": dlg_char_ratio,
        "notes": notes,
    }
