# -*- coding: utf-8 -*-
"""记忆层 L1：章节摘要链 + 全局摘要（结构化追踪文件的读写辅助）"""
import os
import re

from .. import project


def chapter_summaries_path(proj: str) -> str:
    return os.path.join(proj, "追踪", "章节摘要.md")


def global_summary_path(proj: str) -> str:
    return os.path.join(proj, "追踪", "全局摘要.md")


def read_global_summary(proj: str) -> str:
    text = project.read_file(global_summary_path(proj))
    # 剥掉模板头
    text = re.sub(r"^# 全局摘要.*?\n\n", "", text, flags=re.S).strip()
    text = re.sub(r"^>.*?\n\n", "", text, flags=re.S).strip()
    if text in ("", "（尚未开始）"):
        return ""
    return text


def write_global_summary(proj: str, summary: str):
    project.write_file(global_summary_path(proj),
                       f"# 全局摘要\n\n> 每章定稿后滚动更新，是全书记忆的锚点。\n\n{summary.strip()}\n")


def append_chapter_summary(proj: str, num: int, title: str, summary: str):
    """按章号 upsert 一句话摘要，保持链有序"""
    path = chapter_summaries_path(proj)
    lines = project.read_file(path).splitlines()
    entries = {}   # num -> line
    header = []
    for line in lines:
        m = re.match(r"^-\s*第(\d+)章", line.strip())
        if m:
            entries[int(m.group(1))] = None  # 占位，后面重建
        elif not entries and line.strip():
            header.append(line)
    # 重新读已有条目
    for line in lines:
        m = re.match(r"^-\s*第(\d+)章[《\s](.*?)》(?:：|:)\s*(.+)$", line.strip())
        if m:
            entries[int(m.group(1))] = (m.group(2).strip(), m.group(3).strip())
    entries[num] = (title, summary.strip())
    if not header:
        header = ["# 章节摘要链", "", "> 每章一句话摘要，按章号追加。", ""]
    body = []
    for n, v in sorted(entries.items()):
        if isinstance(v, tuple) and (v[0] or v[1]):
            body.append(f"- 第{n}章《{v[0]}》：{v[1]}")
    project.write_file(path, "\n".join(header + body) + "\n")


def read_recent_summaries(proj: str, before_num: int, n: int = 3) -> str:
    """读 before_num 之前最近 n 章的摘要，拼成上下文文本"""
    path = chapter_summaries_path(proj)
    entries = []
    for line in project.read_file(path).splitlines():
        m = re.match(r"^-\s*第(\d+)章[《\s](.*?)》(?:：|:)\s*(.+)$", line.strip())
        if m:
            entries.append((int(m.group(1)), m.group(2).strip(), m.group(3).strip()))
    recent = [e for e in entries if e[0] < before_num][-n:]
    if not recent:
        return ""
    return "\n".join(f"第{n_}章《{t}》：{s}" for n_, t, s in recent)


def unfished_foreshadows(proj: str, limit: int = 2000) -> str:
    """未回收伏笔节选（卡2/T3：按到期紧迫度排序，超期排最前带【超期N章】前缀）

    结构化读取 `追踪/伏笔.md` 表格（tracking_store.parse_foreshadow_md——人工
    编辑与反哺 diff 两条写路径的共同可见面），空表回退 sidecar 真源；按
    foreshadow_urgency 排序（超期降序 → 临期升序 → 无窗口 → 远期），超期条目
    加【超期N章】前缀、无窗口条目加【无回收窗口】前缀。签名不变，四个消费方
    （细纲批/正文前缀/cw 参考块/卷会话）自动受益。已回收与已失效条目一律过滤。
    结构化解析失败时回退旧的裸文本行过滤（fail-open）。
    """
    try:
        from . import tracking_store
        rows = tracking_store.parse_foreshadow_md(
            project.read_file(project.get_tracking_path(proj, "伏笔")))
        if not rows:
            rows = tracking_store.load_foreshadow(proj).get("rows") or []
        try:
            chapters = project.list_chapters(proj)
            cur = max((c[0] for c in chapters), default=0)
        except Exception:  # noqa: BLE001
            cur = None
        ranked = tracking_store.foreshadow_urgency({"rows": rows}, cur)
    except Exception:  # noqa: BLE001
        return _unfished_foreshadows_raw(proj, limit)
    if not ranked:
        return ""
    lines = ["| 伏笔 | 类别 | 埋设章节 | 状态 | 计划回收 | 备注 |",
             "|------|------|----------|------|----------|------|"]
    for row, tag in ranked:
        name = str(row.get("伏笔") or "")
        if tag.startswith("超期"):
            name = "【%s】%s" % (tag, name)
        elif tag == "无窗口":
            name = "【无回收窗口】%s" % name
        cells = [name] + [str(row.get(k) or "") for k in
                          ("类别", "埋设章节", "状态", "计划回收", "备注")]
        cells = [c.replace("\n", " ").replace("|", "｜") for c in cells]
        lines.append("| " + " | ".join(cells) + " |")
    out = "\n".join(lines)
    return out[:limit] if out else ""


def _unfished_foreshadows_raw(proj: str, limit: int) -> str:
    """旧路径兜底：伏笔表缺表头/非标准格式时按裸文本行过滤已回收（V2.1 前行为）"""
    text = project.read_file(project.get_tracking_path(proj, "伏笔"))
    if not text.strip():
        return ""
    kept = []
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("|") and "---" not in s:
            cells = [c.strip() for c in s.strip("|").split("|")]
            if len(cells) >= 4 and cells[0] != "伏笔" and (
                    "已回收" in cells[3] or cells[3] == "回收"):
                continue
        kept.append(line)
    out = "\n".join(kept).strip()
    return out[:limit] if out else ""


# ---------- 剧情反哺写回层（共写/补章的新实体·新规则·伏笔变动 → 世界书/伏笔表） ----------

_SECTION_RE = re.compile(r"^===\s*(.+?)\s*===\s*$")
_NO_CONTENT = {"无", "- 无", "（无）", "(无)", "（暂无）", "暂无", "无变动"}
_BACKFLOW_NOTE = "> 本分区由千笔自动维护（剧情反哺登记）；可人工修订条目，请勿删除本标题。"


def _split_sections(text: str) -> dict:
    """按 ===段名=== 切分模型输出 → {段名: 段正文}（段名去空格）"""
    sections, cur, buf = {}, None, []
    for line in (text or "").splitlines():
        m = _SECTION_RE.match(line.strip())
        if m:
            if cur is not None:
                sections[cur] = "\n".join(buf).strip()
            cur, buf = m.group(1).replace(" ", ""), []
        elif cur is not None:
            buf.append(line)
    if cur is not None:
        sections[cur] = "\n".join(buf).strip()
    return sections


def _clean_lines(body: str) -> list:
    """段正文 → 去项目符号的有效行（跳过空行与「无」占位）"""
    out = []
    for line in (body or "").splitlines():
        s = line.strip().lstrip("-•*·").strip()
        if not s or s in _NO_CONTENT:
            continue
        out.append(s)
    return out


def _norm_name(s: str) -> str:
    return re.sub(r"\s+", "", (s or "")).strip("《》「」“”\"'")


def _parse_entity_lines(body: str) -> list:
    """新实体段 → [(名称, 类别, 描述)]；名称｜类别｜描述，缺描述的纯垃圾行丢弃"""
    out = []
    for s in _clean_lines(body):
        parts = [p.strip() for p in re.split(r"[｜|]", s)]
        if len(parts) >= 3 and parts[0] and parts[2]:
            out.append((parts[0], parts[1] or "未分类", parts[2]))
        elif len(parts) == 2 and parts[0] and parts[1]:
            out.append((parts[0], "未分类", parts[1]))
    return out


def _parse_rule_lines(body: str) -> list:
    """新规则段 → [(名称, 描述)]；允许整行即规则（无名以全行为名）"""
    out = []
    for s in _clean_lines(body):
        parts = [p.strip() for p in re.split(r"[｜|]", s, maxsplit=1)]
        if parts[0]:
            out.append((parts[0], parts[1].strip() if len(parts) > 1 else ""))
    return out


def _parse_evolution_lines(body: str) -> list:
    """实体演进段 → [(名称, 字段, 旧值→新值)]；名称｜字段｜变化，缺名称的行丢弃"""
    out = []
    for s in _clean_lines(body):
        parts = [p.strip() for p in re.split(r"[｜|]", s)]
        if len(parts) >= 3 and parts[0] and parts[1] and parts[2]:
            out.append((parts[0], parts[1], "→".join(p for p in parts[2:] if p)))
        elif len(parts) == 2 and parts[0] and parts[1]:
            out.append((parts[0], "状态", parts[1]))
    return out


def parse_backflow(text: str) -> dict:
    """解析 MEMORY_BACKFLOW_PROMPT 输出（七段），缺段→空值，永不抛异常。

    Returns:
        {"entities": [(名, 类别, 描述)], "rules": [(名, 描述)],
         "evolutions": [(名, 字段, 旧值→新值)], "revelations": [(名, 描述)],
         "foreshadow_adds": [(伏笔, 类别, 计划回收)], "foreshadow_payoffs": [文本],
         "deviations": [文本], "summary": 首行文本}
    """
    empty = {"entities": [], "rules": [], "evolutions": [], "revelations": [],
             "foreshadow_adds": [], "foreshadow_payoffs": [],
             "deviations": [], "summary": ""}
    try:
        secs = _split_sections(text)
        adds, payoffs = [], []
        for s in _clean_lines(secs.get("伏笔变动", "")):
            parts = [p.strip() for p in re.split(r"[｜|]", s)]
            head = parts[0].strip("[]【】:： ").strip()
            if head.startswith("新增") or head.startswith("埋设"):
                if len(parts) >= 2 and parts[1]:
                    adds.append((parts[1],
                                 parts[2] if len(parts) > 2 and parts[2] else "未分类",
                                 parts[3] if len(parts) > 3 and parts[3] else "待定"))
            elif head.startswith("回收"):
                rest = "｜".join(p for p in parts[1:] if p)
                if rest:
                    payoffs.append(rest)
        summary = ""
        for s in _clean_lines(secs.get("一句话摘要", "")):
            summary = s
            break
        return {"entities": _parse_entity_lines(secs.get("新实体", "")),
                "rules": _parse_rule_lines(secs.get("新规则", "")),
                "evolutions": _parse_evolution_lines(secs.get("实体演进", "")),
                "revelations": _parse_rule_lines(secs.get("世界观揭示", "")),
                "foreshadow_adds": adds,
                "foreshadow_payoffs": payoffs,
                "deviations": _clean_lines(secs.get("偏离点", "")),
                "summary": summary}
    except Exception:  # noqa: BLE001
        return empty


def parse_entity_rules(text: str) -> tuple:
    """从任意 ===段=== 输出中提取新实体/新规则（自动档⑤复用，零新增 LLM）"""
    try:
        secs = _split_sections(text)
        return (_parse_entity_lines(secs.get("新实体", "")),
                _parse_rule_lines(secs.get("新规则", "")))
    except Exception:  # noqa: BLE001
        return [], []


def parse_evolution_reveals(text: str) -> tuple:
    """从任意 ===段=== 输出中提取实体演进/世界观揭示（自动档复用，零新增 LLM）"""
    try:
        secs = _split_sections(text)
        return (_parse_evolution_lines(secs.get("实体演进", "")),
                _parse_rule_lines(secs.get("世界观揭示", "")))
    except Exception:  # noqa: BLE001
        return [], []


def _split_worldbook_section(doc: str) -> tuple:
    """世界书全文 → (分区前文本, 追加分区文本|None, 分区后文本)。分区到下一个二级标题或文末。"""
    heading = project.WORLDBOOK_BACKFLOW_HEADING
    lines = doc.splitlines()
    start = None
    for i, ln in enumerate(lines):
        if ln.strip() == heading:
            start = i
            break
    if start is None:
        return doc, None, ""
    end = len(lines)
    for j in range(start + 1, len(lines)):
        if re.match(r"^##\s+[^#]", lines[j]):
            end = j
            break
    return "\n".join(lines[:start]), "\n".join(lines[start:end]), "\n".join(lines[end:])


_ENTRY_RE = re.compile(r"^-\s*\*\*(.+?)\*\*（(.*?)）[：:]\s*(.*)$")
_FIRST_SEEN_RE = re.compile(r"｜\s*首见第(\d+)章")
PROPOSAL_PATH = "设定/世界书_修正提案.md"
_PROPOSAL_HEADER = ("# 世界书修正提案\n\n"
                    "> 由千笔自动登记（疑似世界书条目过时/登记错误）。本文件**不会自动并入世界书**，请人工核对后处理。\n")


def _decompose_entry(line: str):
    """追加分区条目行 → (名称, 类别, 描述, 首见章号|None)；非条目行 None"""
    m = _ENTRY_RE.match(line.strip())
    if not m:
        return None
    rest = m.group(3)
    fs = _FIRST_SEEN_RE.search(rest)
    desc = _FIRST_SEEN_RE.sub("", rest).rstrip(" ｜|").strip()
    return m.group(1).strip(), m.group(2).strip(), desc, (fs.group(1) if fs else None)


def _append_worldbook_proposals(proj: str, num: int, lines: list):
    """修正提案追加落盘（只写提案文件，不动世界书本体）"""
    path = os.path.join(proj, PROPOSAL_PATH)
    doc = project.read_file(path)
    if not doc.strip():
        doc = _PROPOSAL_HEADER
    block = f"\n## 第{num}章\n" + "\n".join(lines) + "\n"
    project.write_file(path, doc.rstrip("\n") + "\n" + block)


_CORRECTION_MARK_RE = re.compile(r"[【\[]\s*世界书修正\s*[】\]]")


def propose_worldbook_corrections(proj: str, num: int, items: list) -> int:
    """审校双轨裁决登记：带【世界书修正】标记的条目 = 正文自洽而世界书条目疑过时

    只追加 设定/世界书_修正提案.md（人工核对后手动并入），不改世界书本体、
    不改变该条目在审校中的 marginal 定性。返回登记条数。
    """
    lines = []
    for it in items or []:
        if not isinstance(it, dict):
            continue
        text = (it.get("text") or "").strip()
        if text and _CORRECTION_MARK_RE.search(text):
            lines.append(f"- [审校修正] {text}")
    if lines:
        _append_worldbook_proposals(proj, num, lines)
    return len(lines)


def read_worldbook_additional(proj: str) -> str:
    """只取世界书「追加登记」分区正文（不含标题与提示行），无分区→空串"""
    doc = project.read_file(os.path.join(proj, project.WORLDBOOK_PATH))
    _, section, _ = _split_worldbook_section(doc)
    if not section:
        return ""
    body = "\n".join(section.splitlines()[1:]).strip()
    return re.sub(r"^>.*$", "", body, flags=re.M).strip()


def upsert_worldbook_entries(proj: str, num: int, entities: list, rules: list,
                             evolutions: list = None, revelations: list = None) -> dict:
    """新实体/新规则/演进幂等写入世界书「追加登记」分区（只动该分区，其余逐字节不动）。

    - 新实体/新规则/世界观揭示：分区内同名（归一化）→ 原位更新描述，保留「首见第N章」；
      名称在分区外世界书全文已出现 → 跳过（不算新东西）
    - 实体演进：实体已在「追加登记」→ 描述原位合并（保留旧描述与首见，追加
      「第N章 字段 旧→新」）；实体只在分区外（人工区）→ 写入修正提案文件，不强改
    - 写时重读文件，防与人工编辑竞写

    Returns: {"added": n, "updated": n, "skipped": n, "evolved": n, "proposed": n}
    """
    result = {"added": 0, "updated": 0, "skipped": 0, "evolved": 0, "proposed": 0}
    batch, seen = [], set()
    for name, cat, desc in (entities or []):
        key = _norm_name(name)
        # 0.21.0：拦截过短/截断残句/含竖线脏条目（如 B2 截断规则进追加登记）
        if name and desc and len(key) >= 2 and len(name.strip()) <= 24 \
                and "｜" not in name and "|" not in name \
                and not name.strip().endswith("…") and not desc.strip().endswith("…") \
                and key not in seen:
            seen.add(key)
            batch.append((name.strip(), (cat or "未分类").strip(),
                          " ".join(desc.split())))
    for name, desc in (rules or []):
        key = _norm_name(name)
        if name and len(key) >= 2 and len(name.strip()) <= 30 \
                and "｜" not in name and "|" not in name \
                and not name.strip().endswith("…") and not (desc or "").strip().endswith("…") \
                and key not in seen:
            seen.add(key)
            batch.append((name.strip(), "规则", " ".join((desc or "").split())))
    for name, desc in (revelations or []):
        key = _norm_name(name)
        if name and desc and len(key) >= 2 and len(name.strip()) <= 30 \
                and "｜" not in name and "|" not in name \
                and not name.strip().endswith("…") and not desc.strip().endswith("…") \
                and key not in seen:
            seen.add(key)
            batch.append((name.strip(), "世界观", " ".join(desc.split())))
    evos, evos_seen = [], set()
    for name, field, change in (evolutions or []):
        key = _norm_name(name)
        if name and field and change and len(key) >= 2 and len(name.strip()) <= 30 \
                and "｜" not in name and "|" not in name \
                and not name.strip().endswith("…") and not change.strip().endswith("…") \
                and (key, field) not in evos_seen:
            evos_seen.add((key, field))
            evos.append((name.strip(), field.strip(), " ".join(change.split())))
    if not batch and not evos:
        return result

    path = os.path.join(proj, project.WORLDBOOK_PATH)
    doc = project.read_file(path)   # 写时重读
    prefix, section, suffix = _split_worldbook_section(doc)
    heading = project.WORLDBOOK_BACKFLOW_HEADING
    if section is None:
        sec_lines = [heading, "", _BACKFLOW_NOTE, ""]
    else:
        sec_lines = section.splitlines()
    outside_norm = _norm_name(prefix + "\n" + suffix)

    existing = {}   # name_norm -> 分区内行号
    for i, ln in enumerate(sec_lines):
        m = _ENTRY_RE.match(ln.strip())
        if m:
            existing[_norm_name(m.group(1))] = i

    for name, cat, desc in batch:
        key = _norm_name(name)
        if key in existing:
            i = existing[key]
            m = _ENTRY_RE.match(sec_lines[i].strip())
            fs = _FIRST_SEEN_RE.search(m.group(3)) if m else None
            first = f"第{fs.group(1)}章" if fs else f"第{num}章"
            sec_lines[i] = f"- **{name}**（{cat}）：{desc} ｜ 首见{first}"
            result["updated"] += 1
        elif key in outside_norm:
            result["skipped"] += 1
        else:
            sec_lines.append(f"- **{name}**（{cat}）：{desc} ｜ 首见第{num}章")
            existing[key] = len(sec_lines) - 1
            result["added"] += 1

    proposals = []
    for name, field, change in evos:
        key = _norm_name(name)
        if key in existing:
            de = _decompose_entry(sec_lines[existing[key]])
            if not de:
                result["skipped"] += 1
                continue
            old_name, cat0, desc0, first_n = de
            evo_note = f"第{num}章 {field} {change}"
            new_desc = f"{desc0}；{evo_note}" if desc0 else evo_note
            first = f"第{first_n}章" if first_n else f"第{num}章"
            sec_lines[existing[key]] = (
                f"- **{old_name}**（{cat0}）：{new_desc} ｜ 首见{first}")
            result["evolved"] += 1
        elif key in outside_norm:
            proposals.append(
                f"- [实体演进] {name}｜{field}｜{change}（正文自洽，疑似世界书原条目过时）")
        else:
            result["skipped"] += 1

    if proposals:
        _append_worldbook_proposals(proj, num, proposals)
        result["proposed"] = len(proposals)
    if result["added"] == 0 and result["updated"] == 0 and result["evolved"] == 0:
        return result
    new_doc = prefix
    if new_doc and not new_doc.endswith("\n"):
        new_doc += "\n"
    new_doc += "\n".join(sec_lines)
    if suffix:
        new_doc += "\n" + suffix
    project.write_file(path, new_doc + "\n")
    return result


_FORESHADOW_HEADER = ("| 伏笔 | 类别 | 埋设章节 | 状态 | 计划回收 | 备注 |\n"
                      "|------|------|----------|------|----------|------|")


def _foreshadow_match(cell_norm: str, text_norm: str) -> bool:
    return bool(cell_norm and text_norm and
                (cell_norm in text_norm or text_norm in cell_norm))


def apply_foreshadow_diff(proj: str, num: int, adds: list, payoffs: list) -> dict:
    """伏笔表增量补丁：新增去重；回收只命中既有未回收行（无命中不臆造）。

    adds: [(伏笔文本, 类别, 计划回收)]；payoffs: [回收描述文本]
    Returns: {"added": n, "payoff": n, "skipped": n}
    """
    result = {"added": 0, "payoff": 0, "skipped": 0}
    if not adds and not payoffs:
        return result
    path = project.get_tracking_path(proj, "伏笔")
    lines = project.read_file(path).splitlines()

    table_rows = []   # (行号, cells)
    header_idx, last_table_idx = None, None
    for i, ln in enumerate(lines):
        s = ln.strip()
        if not s.startswith("|"):
            continue
        last_table_idx = i
        if "---" in s:
            continue
        cells = [c.strip() for c in s.strip("|").split("|")]
        if cells and cells[0] == "伏笔":
            header_idx = i
            continue
        if len(cells) >= 4:
            table_rows.append((i, cells))

    new_rows, added_norms = [], []
    for text, cat, planned in (adds or []):
        text = (text or "").replace("\n", " ").replace("|", "｜").strip()
        if not text:
            continue
        t_norm = _norm_name(text)
        dup = any(_foreshadow_match(_norm_name(cells[0]), t_norm)
                  for _, cells in table_rows) or any(
            _foreshadow_match(n, t_norm) for n in added_norms)
        if dup:
            result["skipped"] += 1
            continue
        new_rows.append(f"| {text} | {(cat or '未分类').strip()} | 第{num}章 | 新设 "
                        f"| {(planned or '待定').strip()} | 反哺登记 |")
        added_norms.append(t_norm)
        result["added"] += 1

    for pay in (payoffs or []):
        p_norm = _norm_name(pay)
        hit = None
        for i, cells in table_rows:
            if "已回收" in cells[3] or cells[3] == "回收":
                continue
            if _foreshadow_match(_norm_name(cells[0]), p_norm):
                hit = (i, cells)
                break
        if not hit:
            result["skipped"] += 1
            continue
        i, cells = hit
        cells[3] = "已回收"
        while len(cells) < 6:
            cells.append("")
        note = f"第{num}章回收（反哺）"
        cells[5] = (cells[5] + "；" + note) if cells[5] else note
        lines[i] = "| " + " | ".join(cells) + " |"
        result["payoff"] += 1

    if result["added"] == 0 and result["payoff"] == 0:
        return result
    if new_rows:
        if header_idx is None:
            insert = (last_table_idx + 1) if last_table_idx is not None else len(lines)
            lines[insert:insert] = _FORESHADOW_HEADER.splitlines() + new_rows
        else:
            lines[last_table_idx + 1:last_table_idx + 1] = new_rows
    project.write_file(path, "\n".join(lines) + "\n")
    return result


def sanitize_chapter_refs(text: str) -> str:
    """清洗注入上下文的非正文字段里的「第N章」引用（真机硬伤修复）。

    章节号会从细纲标题/章间摘要漏进正文台词（真机实例：角色说出
    「第5章回溯中看到的画面」）。注入 prompt 前剥离行首章标题与句中
    「第N章」标记，剧情指称不受影响。
    （原 stages._sanitize_chapter_refs，移到本层供 shared_prefix 复用）
    """
    if not text:
        return text
    lines = []
    for ln in text.splitlines():
        ln = re.sub(r"^#{0,6}\s*第\s*\d+\s*章\s*[：:。]?\s*", "", ln)
        ln = re.sub(r"第\s*\d+\s*章(?=[^\d])", "", ln)
        lines.append(ln)
    return "\n".join(lines).strip()


def prev_chapter_pack(proj: str, num: int, tail: int = 800) -> tuple:
    """上一章统一锚点：(结尾文本, 开头文风样本)，取小于本章的最近存在章。

    非线性安全——重写/补写中间章时不再因「磁盘最后一章 != num-1」丢失衔接锚点。
    无更前章或空文返回 ("", "")，占位文案由调用方按场景给。
    （原 stages.prev_chapter_pack，移到本层供 shared_prefix 复用）
    """
    prev = project.nearest_chapter_before(proj, num)
    if not prev:
        return "", ""
    text = project.read_file(prev[2]) or ""
    if not text.strip():
        return "", ""
    ending = text[-tail:] if len(text) > tail else text
    body_start = text.find("\n")   # 文风样本跳过标题行
    sample = text[body_start + 1:body_start + 501] if body_start > 0 else text[:500]
    return ending, sample.strip()


# ==================== V2 台账增量合并（writing.tracking_delta） ====================
# 研究依据：《深度研究_下一代上下文架构_v1.md》§4——Anthropic memory tool 式增量
# 更新（str_replace 语义）实测省 84% 输入 token；可靠性红线（aider）：diff 必须
# 结构化解析 + 锚点不匹配即回退，绝不静默写坏文件。

_SECTION_HEAD = "## "


def split_named_sections(text: str) -> "dict[str, str]":
    """把 `## 角色名` 小节结构的 markdown 拆成 OrderedDict[名, 小节全文]（保持顺序）"""
    import re as _re
    out: dict = {}
    cur, buf = None, []
    for line in (text or "").splitlines():
        m = _re.match(r"^##\s+(.+?)\s*$", line)
        if m and not line.startswith("###"):
            if cur is not None:
                out[cur] = "\n".join(buf).strip("\n")
            cur, buf = m.group(1).strip(), [line]
        elif cur is not None:
            buf.append(line)
    if cur is not None:
        out[cur] = "\n".join(buf).strip("\n")
    return out


def merge_named_sections(existing: str, delta: str) -> tuple:
    """角色状态合并：delta 里的 `## 角色名` 小节逐字替换既有同名小节，新角色追加尾部。

    返回 (merged, changed_names)；delta 为空/无小节 → (existing, [])。既有文件
    无小节结构（首章模板）→ delta 小节整体追加（首次落册的合法路径，模板头保留）——
    V6 冒烟发现：拒绝空 base 会让新角色永远进不了台账。"""
    base = split_named_sections(existing)
    delta_secs = split_named_sections(delta)
    if not delta_secs:
        return existing, []
    if not base:
        appended_text = "\n\n".join(delta_secs[n] for n in delta_secs)
        merged = (existing or "").rstrip("\n") + "\n\n" + appended_text + "\n"
        return merged, list(delta_secs.keys())
    changed = [n for n in delta_secs if n in base]
    lines = (existing or "").splitlines()
    out, i = [], 0
    replaced = set()
    while i < len(lines):
        m = None
        import re as _re
        m = _re.match(r"^##\s+(.+?)\s*$", lines[i])
        name = m.group(1).strip() if (m and not lines[i].startswith("###")) else None
        if name is not None and name in delta_secs:
            out.append(delta_secs[name])
            replaced.add(name)
            # 跳过既有小节体
            i += 1
            while i < len(lines):
                m2 = _re.match(r"^##\s+(.+?)\s*$", lines[i])
                if m2 and not lines[i].startswith("###"):
                    break
                i += 1
            continue
        out.append(lines[i])
        i += 1
    appended = [n for n in delta_secs if n not in base]
    if appended:
        out.append("\n\n" + "\n\n".join(delta_secs[n] for n in appended))
    merged = "\n".join(out).strip("\n") + "\n"
    return merged, sorted(replaced) + appended


def _table_rows(text: str) -> tuple:
    """markdown 表格 → (header_line, rows[list[list[str]]])；无表 → ([], [])"""
    rows, header = [], None
    for line in (text or "").splitlines():
        t = line.strip()
        if t.startswith("|") and t.endswith("|"):
            if set(t.replace("|", "").strip()) <= {"-", ":", " "}:
                continue
            if header is None:
                header = t
                continue
            rows.append([c.strip() for c in t.strip("|").split("|")])
    return header or "", rows


def merge_table_rows(existing: str, delta: str, key_col: int = 0) -> tuple:
    """表格合并（伏笔按首列键替换、时间线按整行键去重追加）。

    key_col=-1 表示按整行去重追加（时间线）；否则按 key_col 列值替换同名行。
    返回 (merged, changed_rows)；delta 无表 → (existing, [])。"""
    d_header, d_rows = _table_rows(delta)
    if not d_header or not d_rows:
        return existing, []
    e_header, e_rows = _table_rows(existing)
    if not e_header:
        # 既有文件无表：用 delta 的表头 + 全部行起表（保住既有表格外内容）
        pre = existing.rstrip("\n") + "\n\n" if (existing or "").strip() else ""
        merged = pre + d_header + "\n|" + "---|" * max(1, len(d_rows[0])) + "\n" + \
            "\n".join("| " + " | ".join(r) + " |" for r in d_rows) + "\n"
        return merged, d_rows
    if key_col < 0:
        seen = {tuple(r) for r in e_rows}
        fresh = [r for r in d_rows if tuple(r) not in seen]
        if not fresh:
            return existing, []
        body = "\n".join("| " + " | ".join(r) + " |" for r in fresh)
        return existing.rstrip("\n") + "\n" + body + "\n", fresh
    dmap = {r[key_col] if key_col < len(r) else "": r for r in d_rows}
    merged_rows, changed = [], []
    for r in e_rows:
        key = r[key_col] if key_col < len(r) else ""
        if key in dmap:
            merged_rows.append(dmap.pop(key))
            changed.append(key)
        else:
            merged_rows.append(r)
    appended = list(dmap.values())
    merged_rows.extend(appended)
    body = "\n".join("| " + " | ".join(r) + " |" for r in merged_rows)
    pre = (existing or "").split("\n")
    # 保留既有表头与分隔行，替换数据行
    out, skipped_sep = [], False
    for ln in pre:
        t = ln.strip()
        if t.startswith("|") and t.endswith("|"):
            if not skipped_sep and set(t.replace("|", "").strip()) <= {"-", ":", " "}:
                out.append(ln)
                skipped_sep = True
                continue
            continue   # 旧数据行丢弃（已被 merged_rows 替代）
        out.append(ln)
    merged = "\n".join(out).rstrip("\n") + "\n" + body + "\n"
    return merged, changed + [r[key_col] if key_col < len(r) else "" for r in appended]


# ---------- 0.21.0 追踪写入完整性守卫（根治 B3 时间线/伏笔/上下文腰斩覆写） ----------

def clamp_foreshadow_md(md: str, max_cell: int = 120) -> str:
    """限制伏笔表单个单元格长度，防止单格无限拼接至 1,592 字挤爆输出上限（兼容转义 \\| 与 max_cell 保护）。"""
    cap = max(4, int(max_cell or 120))
    out = []
    for line in (md or "").splitlines():
        s = line.strip()
        if s.startswith("|") and s.endswith("|") and not (set(s.replace("|", "").strip()) <= {"-", ":", " "}):
            cells = [c.strip() for c in re.split(r"(?<!\\)\|", s.strip("|"))]
            clamped = [c if len(c) <= cap else c[:cap - 1] + "…" for c in cells]
            out.append("| " + " | ".join(clamped) + " |")
        else:
            out.append(line)
    return "\n".join(out) + ("\n" if (md or "").endswith("\n") else "")


def tracking_write_ok(prev: str, new: str, name: str) -> tuple:
    """校验待落盘追踪文件是否被输出上限腰斩/异常骤降（堵死闭合短表与残缺尾竖线绕过）。"""
    n_txt = (new or "").strip()
    if not n_txt:
        return False, f"{name} 新内容为空"
    p_len = len((prev or "").strip())
    n_len = len(n_txt)
    lines = [ln.strip() for ln in n_txt.splitlines() if ln.strip()]
    last_line = lines[-1]
    is_sep = bool(set(last_line.replace("|", "").strip()) <= {"-", ":", " "})
    truncated_row = (name in ("伏笔", "时间线")
                     and last_line.startswith("|")
                     and not last_line.endswith("|")
                     and not is_sep)
    # 0.21.0 P1：检查表格列数残缺（截断在 `|` 分隔符上，如 `| 第1日 | 第1章 |`）
    if name in ("伏笔", "时间线") and last_line.startswith("|") and last_line.endswith("|") and not is_sep:
        hdr_cols = 0
        for ln in lines:
            if ln.startswith("|") and ln.endswith("|") and not (set(ln.replace("|", "").strip()) <= {"-", ":", " "}):
                hdr_cols = len(re.split(r"(?<!\\)\|", ln.strip("|")))
                break
        cur_cols = len(re.split(r"(?<!\\)\|", last_line.strip("|")))
        if hdr_cols >= 3 and cur_cols < hdr_cols:
            return False, f"{name} 末行表格列数残缺（{cur_cols}/{hdr_cols}，疑似截断在竖线处）"
    # 0.21.0 P1：闭合短表或骤降 >55%（即便末字是句号/竖线）一律拦截
    severe_drop = (p_len > 600 and n_len < int(p_len * 0.45))
    abrupt_cut = (last_line in ("-", "*", "•", "|")
                  or (p_len > 600 and n_len < int(p_len * 0.55)
                      and last_line[-1] not in "。！？!?…”』」】|）)*`"))
    if truncated_row:
        return False, f"{name} 末行表格未闭合（疑似输出截断）：{last_line[:40]}"
    if severe_drop:
        return False, f"{name} 体积骤降超过 55%（{p_len}→{n_len} 字，拒绝覆盖旧档）"
    if abrupt_cut:
        return False, f"{name} 体积骤降 {p_len}→{n_len} 字且末行未闭合（疑似输出截断）"
    return True, ""


def detect_timeline_chapter_as_day(timeline_md: str, num: int) -> str:
    """检测时间线中把「章号当成天数」的典型污染（如 B2 `第81日至第127章` / 第4日→第128日）。"""
    txt = timeline_md or ""
    m_mix = re.search(r"第\s*\d+\s*日至第?\s*\d+\s*章", txt)
    if m_mix:
        return f"混用日数与章号：「{m_mix.group(0)}」"
    days = [int(d) for d in re.findall(r"第\s*(\d+)\s*日", txt)]
    for i in range(1, len(days)):
        if days[i] - days[i - 1] >= 10 and int(num or 0) >= 20 and abs(days[i] - int(num)) <= 3:
            return f"日数疑似跳变至章号：第{days[i - 1]}日 → 第{days[i]}日（当前第{num}章）"
    return ""
