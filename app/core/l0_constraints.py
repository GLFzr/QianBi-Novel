# -*- coding: utf-8 -*-
"""0.21.0 确定性 L0 硬约束与长程状态账本（G6 / Q3 / Q6 / Q7 / P5）。

纯标准库模块（零 app-top 依赖，严守 dep_graph 分层纪律）：
1. forbidden_zones 与 核心硬事实冻结表/法证级细节冻结表 检查（补齐 A17 反向盲区）
2. 结构化角色硬属性卡（性别/亲属称谓/左右伤残/生死）检查（根治 B1 变她、B5 左右耳横跳）
3. 题材核心词白名单检查（防止 B3 科幻词全 0、B2/B4 核心词蒸发）
4. 金手指数值余额账本 `追踪/金手指账本.json`（防无余额连刮、停机、超上限）
5. 核心势力/角色/冲突节点出场兑现表 `追踪/出场兑现表.json`（防无碑会/顾青棠蒸发）
6. 跨书命名去重池（防 5/5 主角带「砚」、陆/韩/顾同质复读）
"""
from __future__ import annotations

import json
import os
import re

# ---------- 跨书高频雷同姓名黑名单（Q3） ----------
OVERUSED_NAMES = (
    "沈砚", "顾砚", "沈砚舟", "陆行舟", "陆慎言", "陆照微",
    "韩槐", "韩三", "韩素", "顾青棠", "顾婉卿", "陆鸣岐",
)

DIVERSE_SURNAMES = (
    "周", "陈", "许", "宋", "程", "江", "梁", "谭", "郑", "薛",
    "陶", "杜", "谢", "孟", "贺", "秦", "魏", "曹", "严", "裴",
    "纪", "宁", "温", "邵", "廖", "方", "丁", "徐", "朱", "崔",
)

DIVERSE_GIVEN = (
    "明远", "知白", "长风", "青崖", "望舒", "承安", "归舟", "晚照",
    "思齐", "闻钟", "怀瑾", "疏影", "景行", "牧野", "逢春", "听澜",
    "照夜", "衡之", "渡川", "折柳", "临江", "松鹤", "澄明", "星辞",
)

# ---------- 题材核心词最小特征表（Q6） ----------
GENRE_CORE_WORDS = {
    "科幻": ("终端", "数据", "信号", "芯片", "网络", "算法", "舱", "阵列", "模块", "协议", "系统", "算力"),
    "玄幻": ("灵气", "修为", "境界", "功法", "丹", "宗门", "符", "法器", "神识", "灵石", "气血", "真气"),
    "仙侠": ("灵根", "道心", "法宝", "阵法", "丹药", "筑基", "金丹", "元婴", "飞剑", "宗门", "坊市", "法坛"),
    "悬疑": ("线索", "证据", "证人", "尸", "口供", "时间线", "现场", "动机", "嫌疑", "痕迹", "物证", "案"),
    "权谋": ("朝堂", "奏折", "兵权", "世家", "封地", "党争", "门生", "诏书", "盐铁", "密探", "粮饷", "太子"),
}

_PUNCT_FORBIDDEN_MAP = (
    ("破折号", ("——", "—", "--")),
    ("省略号", ("……", "...")),
    ("感叹号", ("！", "!")),
    ("问号", ("？", "?")),
    ("引号", ("“", "”", "\"")),
)

_FROZEN_HEAD_RE = re.compile(
    r"^#{1,4}\s*(?:核心硬事实冻结表|法证级细节冻结表|细节冻结表|冻结表)")
_HEADING_RE = re.compile(r"^#{1,4}\s+")


def _read_json(path: str, default):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, type(default)) else default
    except (OSError, ValueError):
        return default


def _write_json(path: str, data) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)


# ---------- 1. forbidden_zones + 核心硬事实冻结表检查（G6） ----------

def extract_frozen_facts(outline: str) -> list:
    """从细纲抽出「核心硬事实冻结表 / 法证级细节冻结表」里的事实条（[{key, value}]）"""
    lines = (outline or "").splitlines()
    in_sec = False
    facts = []
    for raw in lines:
        s = raw.strip()
        if _FROZEN_HEAD_RE.match(s):
            in_sec = True
            continue
        if in_sec and _HEADING_RE.match(s):
            break
        if not in_sec or not s:
            continue
        if s.startswith("|") and s.endswith("|"):
            cells = [c.strip() for c in s.strip("|").split("|")]
            if len(cells) >= 2 and not set(s.replace("|", "").strip()) <= {"-", ":", " "}:
                if cells[0].strip("* ") not in ("字段", "锚点", "项", "项目", "细节", "类别", "冻结项", "核心硬事实"):
                    facts.append({"key": cells[0].strip("* "), "value": cells[1].strip("* ")})
            continue
        m = re.match(r"^[-*]\s*([^：:]{1,24})[：:]\s*(.+)$", s)
        if m:
            facts.append({"key": m.group(1).strip(), "value": m.group(2).strip()})
    return facts


def check_forbidden_zones(forbidden_zones: list, prose: str) -> list:
    """确定性检查 forbidden_zones（标点禁令 + 词句禁令 + 角色名禁令）"""
    body = prose or ""
    if not forbidden_zones or not body:
        return []
    hits = []
    for raw in forbidden_zones:
        rule = str(raw or "").strip()
        if not rule:
            continue
        # 标点类禁令（如「不得出现破折号或省略号」）
        if re.search(r"不得出现|禁止出现|禁用|不许出现|严禁", rule):
            matched_punct = False
            for label, tokens in _PUNCT_FORBIDDEN_MAP:
                if label in rule:
                    matched_punct = True
                    for tok in tokens:
                        if tok in body:
                            hits.append({
                                "rule": "forbidden-punct",
                                "level": "fail",
                                "message": f"违背本章禁区「{rule}」：正文检出禁用{label}「{tok}」",
                                "quote": _excerpt_around(body, tok),
                            })
                            break
            if matched_punct:
                continue
        # 引号词句禁令
        quoted = re.findall(r"[「“\"']([^」”\"']{2,20})[」”\"']", rule)
        for tok in quoted:
            if tok in body:
                hits.append({
                    "rule": "forbidden-term",
                    "level": "fail",
                    "message": f"违背本章禁区「{rule}」：正文检出禁用词「{tok}」",
                    "quote": _excerpt_around(body, tok),
                })
        # 裸短名词禁令（无动词句式时才当词条 grep，避免误报整句）
        if not quoted and 2 <= len(rule) <= 8 and not re.search(r"[，。；、：:不得禁止严禁不许提前]", rule):
            if rule in body:
                hits.append({
                    "rule": "forbidden-term",
                    "level": "advisory",
                    "message": f"疑似命中本章禁区词「{rule}」",
                    "quote": _excerpt_around(body, rule),
                })
    return hits


def _medium_conflict(value: str, prose: str) -> str:
    """常见媒介/载体替换冲突（针对 A17 样本「白色信封/邮戳」→主载体被换成电子邮件）"""
    if any(k in value for k in ("信封", "邮戳", "纸信", "手写信")):
        email_n = prose.count("邮件") + prose.count("发件IP") + prose.count("已发送文件夹")
        paper_n = prose.count("信封") + prose.count("邮戳")
        if email_n >= 2 and email_n > paper_n:
            return f"冻结载体为实体信件/信封（出现 {paper_n} 次），正文主载体疑似被替换成电子邮件（出现 {email_n} 次）"
    return ""


def check_frozen_facts(outline: str, prose: str, known_entities: list = None) -> list:
    """确定性检查冻结表锚点是否缺失/载体替换/明显专名漂移"""
    facts = extract_frozen_facts(outline)
    body = prose or ""
    if not facts or not body:
        return []
    hits = []
    for f in facts:
        k, v = f["key"], f["value"]
        mc = _medium_conflict(v, body)
        if mc:
            hits.append({
                "rule": "frozen-medium-conflict",
                "level": "fail",
                "message": f"冻结项「{k}={v}」：{mc}",
                "quote": "",
            })
            continue
        # 仅抽取高区分度短名词/数字锚（避免把长描述句切成垃圾 6 字片段）
        anchors = [t for t in re.findall(r"[\u4e00-\u9fff]{2,4}|\d+(?::\d+)?", v)
                   if t not in ("不得", "必须", "保持", "出现", "一致", "无", "暂无", "白色", "黑色", "只能", "不能", "没有")]
        if len(v) <= 18 and anchors and not any(a in body for a in anchors[:4]):
            hits.append({
                "rule": "frozen-anchor-missing",
                "level": "advisory",
                "message": f"冻结项「{k}={v}」未检出任一关键锚点（{'/'.join(anchors[:4])}）",
                "quote": "",
            })
    if known_entities:
        hits.extend(check_name_drift(body, known_entities))
    return hits


def check_name_drift(prose: str, known_entities: list) -> list:
    """检查同姓氏单字变异（陆沅→陆笙）与 2 字已知名前缀扩写孤例（林晚→林晚棠）"""
    body = prose or ""
    clean = [str(n).strip() for n in (known_entities or []) if len(str(n).strip()) == 2]
    if not clean or not body:
        return []
    known_set = set(clean) | {str(n).strip() for n in (known_entities or []) if len(str(n).strip()) >= 2}
    by_surname: dict[str, list[str]] = {}
    for n in clean:
        by_surname.setdefault(n[0], []).append(n)
    hits = []
    seen_cands = set()
    # 1) 已知 2 字角色名前缀扩写为 3 字孤例（如「林晚」→「林晚棠」）
    for n in clean:
        for m in re.finditer(re.escape(n) + r"([\u4e00-\u9fff])(?=[，。！？；：、\s“”」』说道问答看站坐死前])", body):
            cand = n + m.group(1)
            if cand in known_set or m.group(1) in "的了着过在向对说笑哭问叫看站坐走停手眼脸头心口声身没不也又就都还只却":
                continue
            if body.count(cand) == 1 and cand not in seen_cands:
                seen_cands.add(cand)
                hits.append({
                    "rule": "name-drift-suspect",
                    "level": "advisory",
                    "message": f"疑似专名扩写漂移：「{cand}」（已知角色：{n}）",
                    "quote": _excerpt_around(body, cand),
                })
    # 2) 同姓 2 字孤例（紧邻动词或亲属称谓后/逗号前，捕获「你姐姐陆笙，死前」）
    for surname, names in by_surname.items():
        present = [n for n in names if body.count(n) >= 1]
        if not present:
            continue
        pat = re.compile(
            rf"(?:(?<![\u4e00-\u9fff])|(?<=姐姐)|(?<=妹妹)|(?<=哥哥)|(?<=弟弟))"
            rf"({re.escape(surname)}[\u4e00-\u9fff])"
            rf"(?=(?:说|道|问|答|看|站|坐|笑|冷|低声|开口|皱眉|伸手|，|,))")
        for cand in sorted(set(pat.findall(body))):
            if cand in known_set or cand in seen_cands:
                continue
            if body.count(cand) == 1 and cand[1] not in "着了过里上下来去出进的得地":
                seen_cands.add(cand)
                hits.append({
                    "rule": "name-drift-suspect",
                    "level": "advisory",
                    "message": f"疑似专名漂移：「{cand}」（同姓已知角色：{'/'.join(present)}）",
                    "quote": _excerpt_around(body, cand),
                })
    return hits


def _excerpt_around(text: str, needle: str, pad: int = 16) -> str:
    pos = text.find(needle)
    if pos < 0:
        return ""
    return text[max(0, pos - pad):pos + len(needle) + pad].replace("\n", " ")


# ---------- 2. 角色硬属性卡（性别 / 左右伤病 / 生死）（Q6） ----------

def _attr_path(proj: str) -> str:
    return os.path.join(proj, "追踪", "角色硬属性.json")


def load_hard_attrs(proj: str) -> dict:
    return _read_json(_attr_path(proj), {"version": 1, "characters": {}})


def upsert_hard_attr(proj: str, name: str, *, gender: str = "",
                     side_marks: dict = None, alive: bool | None = None,
                     relations: dict = None) -> dict:
    data = load_hard_attrs(proj)
    chars = data.setdefault("characters", {})
    rec = chars.setdefault(name, {"gender": "", "side_marks": {}, "alive": True, "relations": {}})
    if gender in ("男", "女"):
        rec["gender"] = gender
    if isinstance(side_marks, dict):
        rec.setdefault("side_marks", {}).update({k: v for k, v in side_marks.items() if k and v})
    if alive is not None:
        rec["alive"] = bool(alive)
    if isinstance(relations, dict):
        rec.setdefault("relations", {}).update(relations)
    _write_json(_attr_path(proj), data)
    return rec


def check_hard_attrs(proj: str, prose: str) -> list:
    """检查正文是否违背角色硬属性卡（如男主写成「她」、左耳伤写成右耳伤）"""
    data = load_hard_attrs(proj)
    chars = data.get("characters") or {}
    body = prose or ""
    if not chars or not body:
        return []
    hits = []
    for name, rec in chars.items():
        if not name or name not in body:
            continue
        gender = rec.get("gender", "")
        if gender in ("男", "女"):
            wrong_pron = "她" if gender == "男" else "他"
            # 同一小句/紧邻 12 字内「名字…错代词」（避开引号内对话指代他人）
            for m in re.finditer(re.escape(name) + r"[^。！？；\n「“”\"']{0,10}" + wrong_pron, body):
                seg = m.group(0)
                if ("看" in seg or "问" in seg or "对" in seg or "叫" in seg or "替" in seg):
                    continue
                hits.append({
                    "rule": "hard-attr-gender",
                    "level": "fail",
                    "message": f"角色「{name}」设定为{gender}性，疑似错用代词「{wrong_pron}」",
                    "quote": _excerpt_around(body, seg),
                })
                break
        # 左右侧伤残/特征（如 side_marks={"耳伤": "左耳"}）
        for mark, side in (rec.get("side_marks") or {}).items():
            if side not in ("左", "右") and not str(side).startswith(("左", "右")):
                continue
            want = "左" if str(side).startswith("左") else "右"
            opp = "右" if want == "左" else "左"
            part = str(side)[1:] or mark
            if part and (opp + part) in body:
                # 仅在角色名出现在附近 60 字内时报告
                for m in re.finditer(re.escape(opp + part), body):
                    win = body[max(0, m.start() - 40):m.end() + 20]
                    if name in win:
                        hits.append({
                            "rule": "hard-attr-side",
                            "level": "fail",
                            "message": f"角色「{name}」特征「{mark}」锁定为{want}{part}，正文附近出现「{opp}{part}」",
                            "quote": win.replace("\n", " "),
                        })
                        break
    return hits


def render_hard_attrs_block(proj: str) -> str:
    """稳定前置块：将角色硬属性卡渲染为极简约束文本（空则返空串）"""
    chars = (load_hard_attrs(proj).get("characters") or {})
    if not chars:
        return ""
    lines = ["【角色硬属性锁（绝对不得违背）】"]
    for name, rec in sorted(chars.items()):
        parts = []
        if rec.get("gender"):
            parts.append(f"性别={rec['gender']}")
        if rec.get("alive") is False:
            parts.append("状态=已故")
        for mk, sd in sorted((rec.get("side_marks") or {}).items()):
            parts.append(f"{mk}={sd}")
        if parts:
            lines.append(f"- {name}：{'；'.join(parts)}")
    return "\n".join(lines) if len(lines) > 1 else ""


# ---------- 3. 题材核心词校验（Q6） ----------

def check_genre_core_words(genre: str, prose: str) -> list:
    """检测章节是否完全丢失所属题材基础意象词（advisory）"""
    g = str(genre or "")
    body = prose or ""
    if not g or len(body) < 600:
        return []
    for key, words in GENRE_CORE_WORDS.items():
        if key in g:
            if not any(w in body for w in words):
                return [{
                    "rule": "genre-word-missing",
                    "level": "advisory",
                    "message": f"题材「{g}」本章未检出任一基础题材词（示例：{'/'.join(words[:6])}）",
                    "quote": "",
                }]
            break
    return []


# ---------- 4. 金手指数值余额账本（Q7） ----------

def _gf_path(proj: str) -> str:
    return os.path.join(proj, "追踪", "金手指账本.json")


def load_goldfinger_ledger(proj: str) -> dict:
    return _read_json(_gf_path(proj), {
        "version": 1, "name": "", "level": 1, "balance": 0.0,
        "cap": 0.0, "cooldown_until": 0, "history": [],
    })


def record_goldfinger_event(proj: str, ch: int, delta: float,
                            note: str = "", level: int | None = None,
                            cap: float | None = None) -> dict:
    """记录金手指消耗/恢复/升级，并做非负余额与上限校验"""
    data = load_goldfinger_ledger(proj)
    warnings = []
    if cap is not None:
        data["cap"] = float(cap)
    new_bal = float(data.get("balance", 0.0)) + float(delta)
    if new_bal < 0:
        warnings.append(f"金手指余额透支（{data.get('balance', 0.0)} + {delta} = {new_bal} < 0）")
    if data.get("cap", 0.0) > 0 and new_bal > data["cap"]:
        warnings.append(f"金手指余额超上限（{new_bal} > {data['cap']}）")
        new_bal = float(data["cap"])
    data["balance"] = round(new_bal, 4)
    if level is not None:
        if level < int(data.get("level", 1)):
            warnings.append(f"金手指等级回退（{data.get('level')} → {level}）")
        data["level"] = int(level)
    data.setdefault("history", []).append({
        "ch": int(ch), "delta": float(delta), "balance": data["balance"],
        "note": str(note or "")[:80], "warnings": warnings,
    })
    if len(data["history"]) > 200:
        data["history"] = data["history"][-200:]
    _write_json(_gf_path(proj), data)
    return {"balance": data["balance"], "level": data["level"], "warnings": warnings}


def render_goldfinger_block(proj: str) -> str:
    data = load_goldfinger_ledger(proj)
    if not data.get("name") and not data.get("history"):
        return ""
    return (f"【金手指余额账本】名称={data.get('name') or '未命名'}；"
            f"等级={data.get('level', 1)}；当前余额={data.get('balance', 0)}"
            + (f"/{data['cap']}" if data.get("cap") else ""))


# ---------- 5. 核心势力/角色出场兑现表（P5） ----------

def _payout_path(proj: str) -> str:
    return os.path.join(proj, "追踪", "出场兑现表.json")


def load_entity_payout(proj: str) -> dict:
    return _read_json(_payout_path(proj), {"version": 1, "entities": {}})


def update_entity_payout(proj: str, ch: int, prose: str, must_entities: list = None) -> list:
    """登记核心势力/主要配角的最近出场章号，返回逾期未出场列表（≥15 章）"""
    data = load_entity_payout(proj)
    ents = data.setdefault("entities", {})
    for name in must_entities or []:
        n = str(name).strip()
        if n and n not in ents:
            ents[n] = {"last_seen": 0, "count": 0}
    body = prose or ""
    for n, info in ents.items():
        if n and n in body:
            info["last_seen"] = int(ch)
            info["count"] = int(info.get("count", 0)) + 1
    _write_json(_payout_path(proj), data)
    return overdue_entities(data, ch)


def overdue_entities(data_or_proj, ch: int, max_gap: int = 15) -> list:
    data = load_entity_payout(data_or_proj) if isinstance(data_or_proj, str) else (data_or_proj or {})
    out = []
    for name, info in sorted((data.get("entities") or {}).items()):
        last = int(info.get("last_seen", 0))
        if int(ch) - last >= max_gap:
            out.append((name, last))
    return out


def render_overdue_entity_directive(proj: str, ch: int, max_gap: int = 15) -> str:
    ov = overdue_entities(proj, ch, max_gap=max_gap)
    if not ov:
        return ""
    items = "、".join(f"{n}(距上次{ch - last}章)" for n, last in ov[:5])
    return (f"\n\n【核心势力/角色出场兑现提醒】以下要素已超过 {max_gap} 章未出现："
            f"{items}。请在本批细纲中安排自然出场或冲突推进，严禁长期蒸发。")


# ---------- 6. 跨书命名去重建议（Q3） ----------

def suggest_diverse_names(used_names: set = None, count: int = 4) -> list:
    """按避开高频雷同池返回候选姓名列表（确定性顺序过滤）"""
    used = set(used_names or ()) | set(OVERUSED_NAMES)
    out = []
    for i, sur in enumerate(DIVERSE_SURNAMES):
        for j in range(2):
            cand = sur + DIVERSE_GIVEN[(i * 3 + j) % len(DIVERSE_GIVEN)]
            if cand not in used and not any(u in cand for u in ("砚",)):
                out.append(cand)
                used.add(cand)
                if len(out) >= count:
                    return out
    return out
