# -*- coding: utf-8 -*-
"""宏观推进防死锁检测与破局指令（0.21.0；纯本地，零 LLM，fail-open）

依据 0.20.5 五本长篇（B1-B5，869 章 / 177 万字）实测：
五种不同题材 100% 塌缩成「本案第 4 日台面公文模拟器」——
- B4 第 160-223 章（64 章）停在第 4 日申末三刻后，`候核` 3,047 次；
- B5 第 100-196 章（~100 章）停在第 4 日辰初至辰正后，`照录` 1,507 次；
- B1 150 章挤在 2 天内，18 个单元蒸发 ~16 个；
- B2 `无碑会` 0 次，B3 19 个科幻词 0 次，邻章 4-gram Jaccard 从 Q1 到 Q4 飙升 +32%~+125%。

本模块在细纲/正文前只读检测四类停滞信号：
1. adj_4gJ 连续 ≥2 对 ≥0.065（高密度局部复读）；
2. 公文/核验词密度近 3 章均值 ≥8 次/章（表格拉锯替代剧情动作）；
3. 时间锚点停滞（连续 ≥4 章停留在同一日/时段）；
4. 核心势力/角色长期缺席（第 15 章起，核心设定中的主要势力/角色连续 ≥15 章零出现）。

命中任意信号 → 输出紧凑的【防停滞破局指令】注入下一章细纲/正文（未命中返回空串，零开销）。
"""
import json
import os
import re

from .. import project

_CN_RE = re.compile(r"[\u4e00-\u9fff]")
_OFFICE_WORDS = ("待核", "候核", "照录", "旁注", "空栏", "不代签", "姓名栏",
                 "复核人栏", "说明栏", "正押", "副执", "签收字段", "另格", "不认名")
_DAY_RE = re.compile(r"第\s*([一二三四五六七八九十百千万\d]+)\s*日")
_VOL_HEAD_RE = re.compile(
    r"^#{1,3}\s*(?:第[一二三四五六七八九十百千\d]+卷|最终卷|尾卷|终卷).*$", re.M)
_VOL_RANGE_RE = re.compile(r"第?\s*(\d+)\s*[-–—~至]\s*(\d+)\s*章")
_VOL_COUNT_RE = re.compile(r"(\d+)\s*章")


def _char_4grams(text: str) -> set:
    clean = "".join(_CN_RE.findall(text or ""))
    if len(clean) < 4:
        return set()
    return {clean[i:i + 4] for i in range(len(clean) - 3)}


def _jaccard(a: set, b: set) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def extract_volume_counts(outline_text: str) -> list:
    """解析大纲卷级标题与章数（0.21.0：兼容无编号的「最终卷」，修复旧正则漏算）。

    返回 [(标题, 章数)]；无法解析章数的卷记 0。
    """
    out = []
    for m in _VOL_HEAD_RE.finditer(outline_text or ""):
        head = m.group(0).strip()
        mr = _VOL_RANGE_RE.search(head)
        mc = _VOL_COUNT_RE.search(head)
        if mr:
            cnt = max(0, int(mr.group(2)) - int(mr.group(1)) + 1)
        elif mc:
            cnt = int(mc.group(1))
        else:
            cnt = 0
        out.append((head, cnt))
    return out


def _core_named_entities(proj: str, cap: int = 10) -> list:
    """从 设定/题材定位.md 的「主要势力表 / 主要角色表」抽核心专名（2-8 字，去占位）。"""
    core = project.read_file(os.path.join(proj, "设定", "题材定位.md"))
    if not core:
        return []
    names, seen = [], set()
    for sec in ("主要势力表", "主要角色表"):
        m = re.search(rf"##\s*{sec}(.*?)(?=\n##\s|\Z)", core, re.S)
        if not m:
            continue
        for ln in m.group(1).splitlines():
            raw = ln.strip()
            if not raw:
                continue
            # 0.21.0 P1：真实语料（B1-B4）角色/势力表多为 Markdown 表格，解析首列而非整行跳过
            if raw.startswith("|") and raw.endswith("|"):
                if set(raw.replace("|", "").strip()) <= {"-", ":", " "}:
                    continue
                cells = [c.strip().strip("*") for c in raw.strip("|").split("|")]
                cand = cells[0] if cells else ""
                if not cand or cand in ("名称", "姓名", "势力", "势力名", "角色", "角色名", "项目", "定位", "身份", "无"):
                    continue
            else:
                s = raw.lstrip("-*• ").strip()
                if not s or s.startswith(("（", "(", "名称", "姓名")):
                    continue
                cand = re.split(r"[：:（(｜|/／—–]", s)[0].strip().strip("*")
            # 过滤字段名与过短/过长文本
            if cand in ("名称", "姓名", "身份", "定位", "关系沿革", "无") or not (2 <= len(cand) <= 8):
                continue
            if not _CN_RE.search(cand) or cand in seen:
                continue
            seen.add(cand)
            names.append(cand)
            if len(names) >= cap:
                return names
    return names


def _clock_stall_run(proj: str, num: int) -> int:
    """连续多少章停在同一故事日（读 追踪/连续性台账.json 的 时间 数组，fail-open）。"""
    path = os.path.join(proj, "追踪", "连续性台账.json")
    try:
        with open(path, encoding="utf-8") as f:
            entries = (json.load(f) or {}).get("时间") or []
    except Exception as _ce:  # noqa: BLE001
        __import__("logging").getLogger("qianbi.core").debug("停滞时钟读取失败：%s", _ce)
        return 0
    recent = []
    for e in entries:
        if not isinstance(e, dict):
            continue
        try:
            ch = int(e.get("ch") or 0)
        except (TypeError, ValueError):
            continue
        if 0 < ch < num:
            recent.append((ch, str(e.get("day") or "")))
    recent.sort()
    days = []
    for _ch, txt in recent[-8:]:
        m = _DAY_RE.search(txt)
        days.append(m.group(1) if m else txt.strip()[:8])
    if not days:
        return 0
    last = days[-1]
    if not last:
        return 0
    run = 0
    for d in reversed(days):
        if d == last:
            run += 1
        else:
            break
    return run


def assess_stall(proj: str, num: int, window: int = 5,
                 entity_gap: int = 15) -> dict:
    """评估第 num 章前是否已出现长程剧情停滞。纯只读，永不抛错。"""
    empty = {"stalled": False, "reasons": [], "adj_4gj": 0.0,
             "adj_high_run": 0, "office_density": 0.0,
             "same_day_run": 0, "missing_entities": [], "directive_block": ""}
    if num <= 3 or not proj:
        return empty
    try:
        chapters = [(n, p) for n, _t, p in project.list_chapters(proj) if n < num]
        chapters.sort()
        recent = chapters[-window:]
        texts = [(n, project.read_file(p)) for n, p in recent]
        # 1) 相邻章 4-gram Jaccard
        j_list = []
        prev_g = None
        for _n, txt in texts:
            g = _char_4grams(txt)
            if prev_g is not None:
                j_list.append(_jaccard(prev_g, g))
            prev_g = g
        adj_mean = sum(j_list) / len(j_list) if j_list else 0.0
        high_run = 0
        for v in reversed(j_list):
            if v >= 0.065:
                high_run += 1
            else:
                break
        # 2) 公文/核验词密度（近 3 章均值）
        last3 = texts[-3:]
        off_counts = [sum(txt.count(w) for w in _OFFICE_WORDS) for _n, txt in last3]
        off_mean = sum(off_counts) / len(off_counts) if off_counts else 0.0
        # 3) 时钟停滞
        same_day_run = _clock_stall_run(proj, num)
        # 4) 核心势力/角色长期缺席
        missing_ent = []
        if num >= entity_gap + 1 and len(chapters) >= entity_gap:
            blob = "\n".join(project.read_file(p) for _n, p in chapters[-entity_gap:])
            for name in _core_named_entities(proj):
                if name not in blob:
                    missing_ent.append(name)

        reasons = []
        if high_run >= 2:
            reasons.append(f"邻章 4-gram 重复连续 {high_run} 对 ≥0.065（均值 {adj_mean:.3f}）")
        if off_mean >= 8.0:
            reasons.append(f"公文/核验词近 3 章均值 {off_mean:.1f} 次/章（陷入表格拉锯）")
        if same_day_run >= (6 if num <= 10 else 4):
            reasons.append(f"故事时钟连续 {same_day_run} 章停在同一日")
        if missing_ent:
            reasons.append(f"核心角色/势力连续 {entity_gap} 章未出场：{'、'.join(missing_ent[:4])}")

        stalled = bool(reasons)
        directive = ""
        if stalled:
            acts = [
                "本章必须**推动故事时钟向前**（换时段/次日/转场），禁止原地停留在上一章同一张桌子或门缝；",
                "本章必须引入**新的物理行动或外部场景变化**，兑现一次实质进展/冲突升级（禁止连续「拒签/留空/另格/待核」循环）；",
                "让主角主动动用或承受一次核心能力（金手指）的真实代价/效果，不要为守边界而长期停用；",
            ]
            if missing_ent:
                acts.append(f"优先安排长期缺席的核心角色/势力登场或正面介入：{'、'.join(missing_ent[:3])}。")
            directive = (
                "\n【防停滞破局指令（系统自动监测到剧情停滞）】\n"
                + "监测依据：" + "；".join(reasons) + "\n"
                + "\n".join(f"- {a}" for a in acts) + "\n"
            )
        return {
            "stalled": stalled,
            "reasons": reasons,
            "adj_4gj": round(adj_mean, 4),
            "adj_high_run": high_run,
            "office_density": round(off_mean, 1),
            "same_day_run": same_day_run,
            "missing_entities": missing_ent,
            "directive_block": directive,
        }
    except Exception as _ae:  # noqa: BLE001
        __import__("logging").getLogger("qianbi.core").debug("停滞评估失败：%s", _ae)
        return empty
