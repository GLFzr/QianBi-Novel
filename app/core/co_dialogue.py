# -*- coding: utf-8 -*-
"""共写档对话机制：转写管理 + 交接块唯一生成者 + 一次性对话/总结 worker

- DialogueWorker：每轮用户输入启动一次（QThread，不常驻不阻塞 UI），
  user 消息 = 角色提示词 + 上一环节交接块(≤800) + 本阶段参考块 + 对话转写(≤4k) + 本轮输入。
- SummarizeWorker：阶段「确定」时对已收敛讨论做一次总结定稿调用，
  输出 = 产物正文 + 文末固定小节「→ 下阶段交接」（3-6 条关键事实 + 开放问题，≤800 字）。
- build_handoff：交接小节的唯一生成者（解析 Summarize 输出并落 state['cw']['handoff']）。
"""
import os
import re

from PySide6.QtCore import QThread, Signal

from .. import project, prompts
from ..llm import ModelRouter, clean_llm_output
from ..slots import SLOT_HELPER, SLOT_REVIEW, SLOT_WRITING
from ..wb import worldbook_text
from . import memory, state as st
from .shared_prefix import project_header, chapter_header
from .state_card import build_state_card

TRANSCRIPT_MAX = 4000   # 对话转写截断上限（最近 ≤4k 字）
HANDOFF_MAX = 800       # 交接块上限
STATE_CARD_ENABLED = True   # 卡9-P2：状态卡注入开关（默认开；False=逐字回退旧装配，留作字节对照）
STATE_CARD_BUDGET = 4096    # 状态卡字节预算（≈1365 汉字，与参考块既有 1200/1500 字符切片同档；
                            # 超限裁剪逻辑在 state_card 内置：P5→P1 整项丢弃，P0 永不丢）


# ---------- 对话转写管理 ----------

def transcript_append(state: dict, stage: str, role: str, text: str, nums=None,
                      mode: str = None):
    """追加一条转写（role: user / agent）并落盘

    nums：这条消息对应哪几章细纲。细纲按批生成，点该批那条回执要把右侧面板
    切回这一批（即使后面又生成了更新的批次）。
    mode：发送模式（discuss/compose）——N-10：转写与真机同构，演示不再无声丢弃。
    """
    cw = st.ensure_cw(state)
    items = cw.setdefault("transcript", {}).setdefault(stage, [])
    item = {"role": role, "text": text}
    if mode:
        item["mode"] = mode
    if nums:
        item["nums"] = [int(n) for n in nums]
    items.append(item)
    cw["transcript"][stage] = items


def transcript_text(state: dict, stage: str, max_chars: int = TRANSCRIPT_MAX) -> str:
    """拼装某阶段转写为文本（最近 ≤max_chars 字，截断保尾）"""
    items = st.ensure_cw(state).get("transcript", {}).get(stage) or []
    parts = []
    for it in items:
        role = "作者" if it.get("role") == "user" else "Agent"
        parts.append(f"{role}：{it.get('text', '')}")
    text = "\n\n".join(parts)
    if len(text) > max_chars:
        prefix = "…（较早讨论已截断）\n\n"
        text = prefix + text[-(max_chars - len(prefix)):]
    return text


# ---------- 交接块（唯一生成者）----------

def build_handoff(stage: str, summary_text: str):
    """解析 Summarize 输出 → (产物正文, 交接小节)

    以固定小节「→ 下阶段交接」为界：前半=产物正文，后半=交接块（≤800 字）。
    模型漏输出小节时：产物=全文，交接=空（调用方记日志，不阻塞落盘）。
    """
    text = (summary_text or "").strip()
    idx = text.rfind(prompts.HANDOFF_MARKER)
    if idx < 0:
        return text, ""
    product = text[:idx].rstrip()
    handoff = text[idx + len(prompts.HANDOFF_MARKER):].strip()
    if len(handoff) > HANDOFF_MAX:
        handoff = handoff[:HANDOFF_MAX] + "…（截断）"
    return product, handoff


def cap_discuss_reply(text: str, cap: int = 320) -> str:
    """讨论模式的回复保险丝：模型不守 ≤200 字约束时，bridge 侧截断并注明。

    截断只在**超出**时发生；在最近一个句号/问号/叹号处收口，避免切半句。
    （真机验证 P0-1：发两三个字收七百字——提示词约束之外再加一道机器闸。）
    """
    t = (text or "").strip()
    if len(t) <= cap:
        return t
    cut = t[:cap]
    for i in range(len(cut) - 1, max(len(cut) - 60, 0), -1):
        if cut[i - 1] in "。！？!?…":
            cut = cut[:i]
            break
    return cut.rstrip() + "\n\n……（讨论模式回复过长已截断；要完整草案请切「撰写」或点「生成草案」）"


def extract_prose_reply(reply: str) -> str:
    """共写正文提取（C1 落稿契约）：从 agent 回复中剥出正文本身。

    优先级：① `<<<正文>>>…<<<正文完>>>` 包裹（提示词强约定的格式）；
    ② 回退：自 `## 第N章`/`# 第N章` 标题起，到交接小节/「正文完」/「待确认」为止。
    供「提取正文到编辑器」动作使用——开场白与元话语不许混进存盘正文。
    """
    text = (reply or "").strip()
    m = re.search(r"<<<正文>>>\s*(.*?)\s*<<<正文完>>>", text, re.S)
    if m:
        return m.group(1).strip()
    start = re.search(r"^(#{1,2}\s*第[一二三四五六七八九十百千\d]+章.*)$", text, re.M)
    if not start:
        return text
    body = text[start.start():]
    cut_at = None
    for marker in ("→ 下阶段交接", "正文完。", "正文完", "待确认：", "---\n\n正文完"):
        idx = body.find(marker)
        if idx > 0 and (cut_at is None or idx < cut_at):
            cut_at = idx
    if cut_at:
        body = body[:cut_at]
    return body.rstrip().rstrip("-").rstrip()


def prev_handoff(state: dict, stage: str) -> str:
    """上一阶段交接块（下一 Agent 的唯一上文来源）；无则占位"""
    order = st.CW_STAGE_ORDER
    try:
        i = order.index(stage)
    except ValueError:
        return "（无交接块）"
    if i <= 0:
        return "（第一个阶段，无上一环节交接块）"
    prev = order[i - 1]
    h = st.ensure_cw(state).get("handoff", {}).get(prev, "")
    if not h:
        return "（上一阶段尚未确定，暂无交接块——按参考块与转写继续）"
    return h


def store_handoff(state: dict, stage: str, handoff: str):
    st.ensure_cw(state).setdefault("handoff", {})[stage] = (handoff or "")[:HANDOFF_MAX]


# ---------- 参考块（本阶段只注入的上下文）----------

def _grow(preset_id: str, field: str) -> str:
    """grow_* 参考块（M2：仅共写档阶段 Agent 读取，不进 genre_block）"""
    try:
        from .. import presets as genre_presets
        return genre_presets.grow_block(preset_id, field)
    except Exception:
        return "（该预设未提供此参考）"


def _state_card_block(proj: str, num: int) -> str:
    """七栏续写状态卡块（卡9-P2 消费）：build_state_card 生成，按预算注入参考块。

    开关 STATE_CARD_ENABLED=False 时返回空串=逐字回退旧装配（字节对照位）；
    生成失败 fail-open 为空串，绝不因状态卡挡住对话主链路。
    """
    if not STATE_CARD_ENABLED:
        return ""
    try:
        # S6a：project 模块经参数注入（state_card 不再上探 app-top）
        card = (build_state_card(proj, num, budget=STATE_CARD_BUDGET,
                                 proj_io=project) or "").strip()
    except Exception:  # noqa: BLE001
        return ""
    return "【续写状态卡】\n%s" % card if card else ""


def compose_reference_block(proj: str, stage: str, preset_id: str = "",
                            focus_chapter: int = 0) -> str:
    """各阶段参考块：上一环节产物 + grow_* 参考 + 世界书/正则（M2 注入）

    focus_chapter（仅 prose 阶段）：用户当前打开/选中的章号；0 = 沿用旧行为
    （next_chapter_num，即追加下一章）。
    卡9-P2：prose 分支尾部追加七栏状态卡（STATE_CARD_ENABLED，超预算由
    state_card 内置优先级裁剪），追踪台账真相与手工切片并存，关位逐字回退。
    """
    def rd(*rel):
        return project.read_file(os.path.join(proj, *rel))

    if stage == st.STAGE_CW_CORE:
        info = project.read_idea_info(proj)
        base = (f"【选题信息】题材：{info['genre'] or '（不限）'} · 平台：{info['platform']} · "
                f"预计 {info['total_words_wan']} 万字\n灵感：{info['idea'] or '（无）'}")
        canon = project.canon_digest(proj, 800)
        if canon:
            base += "\n\n" + canon + "\n（核心设定不得与上述禁则冲突。）"
        return base + "\n\n" + _grow(preset_id, "grow_core_template")
    if stage == st.STAGE_CW_OUTLINE:
        core = rd("设定", "题材定位.md")[:4000]
        canon = project.canon_digest(proj, 800)
        base = (f"【核心设定（已确定）】\n{core or '（尚未确定，先请作者确定设定）'}\n\n")
        if canon:
            base += canon + "\n\n（大纲剧情不得与禁则冲突，并按单元安排原作专名出场。）\n\n"
        return base + _grow(preset_id, "grow_outline_template")
    if stage == st.STAGE_CW_WORLDBOOK:
        core = rd("设定", "题材定位.md")[:2000] or "（无）"
        outline = rd("大纲", "大纲.md")[:2000] or "（无）"
        wb = worldbook_text(proj, 1500)
        rg = project.regex_block(proj, "logic", 1200)
        return (f"【核心设定摘要】\n{core}\n\n【全书大纲摘要】\n{outline}\n\n"
                f"【现有世界书】\n{wb}\n\n【现有正则】\n{rg}\n\n"
                + _grow(preset_id, "grow_worldbook_direction") + "\n\n"
                + _grow(preset_id, "grow_regex_direction"))
    if stage == st.STAGE_CW_UNIT:
        outline = rd("大纲", "大纲.md")[:2000] or "（无）"
        wb = worldbook_text(proj, 1200)
        rg = project.regex_block(proj, "logic", 1000)
        return (f"【全书大纲摘要】\n{outline}\n\n【世界书摘要】\n{wb}\n\n【正则约束】\n{rg}\n\n"
                + _grow(preset_id, "grow_unit_logic"))
    if stage == st.STAGE_CW_PROSE:
        chapters = project.list_chapters(proj)
        num = int(focus_chapter) if int(focus_chapter or 0) > 0 else project.next_chapter_num(proj)
        by_num = {n: p for n, _name, p in chapters}
        outline = rd("大纲", f"细纲_第{num:03d}章.md") or "（本章细纲尚未生成）"
        wb = worldbook_text(proj, 1200, num=num)
        rg = project.regex_block(proj, "logic", 1000)
        prev_nums = [n for n in by_num if n < num]
        next_nums = [n for n in by_num if n > num]
        prev_ending = "（本章为第一章）"
        if prev_nums:
            prev_ending = project.read_file(by_num[max(prev_nums)])[-500:]
        next_opening = "（本章之后暂无已写章节）"
        if next_nums:
            next_opening = project.read_file(by_num[min(next_nums)])[:500]
        own = by_num.get(num, "")
        own_text = project.read_file(own) if own else ""
        if own_text.strip():
            status = f"已有草稿（约 {project.count_chars(own_text)} 字），按作者意见修改或续写"
        else:
            status = ("尚未写成。作者要求写作时，请依据上一章结尾、下一章开头与本章细纲"
                      "补写完整正文，注意与前后章无缝衔接")
        char_state = project.read_file(project.get_tracking_path(proj, "角色状态"))[:1500] or "（无）"
        foreshadows = memory.unfished_foreshadows(proj, limit=1200) or "（暂无待回收伏笔）"
        recent = memory.read_recent_summaries(proj, num, n=3) or "（无更前章节摘要）"
        base = (f"【焦点章节】锚定第 {num} 章（用户在编辑器打开的章；若与作者本轮所指不同，以作者为准并提醒）\n\n"
                f"【本章细纲】\n{outline}\n\n【世界书摘要】\n{wb}\n\n【正则约束】\n{rg}\n\n"
                f"【must 级自检】落笔前逐条核对上面 level=must 的规则：每条写出「本章落点」，"
                f"给不出落点又与本章事件冲突的，先向作者提出确认，不得自行绕开或改写规则；"
                f"世界书登记的实体身份/声口同样按条核对，不得当陌生人重新介绍\n\n"
                f"【角色状态】\n{char_state}\n\n【未回收伏笔】\n{foreshadows}\n\n"
                f"【前文摘要】\n{recent}\n\n"
                f"【上一章结尾】\n{prev_ending}\n\n【下一章开头】\n{next_opening}\n\n"
                f"【本章现状】{status}")
        card = _state_card_block(proj, num)
        return base + ("\n\n" + card if card else "")
    return "（本阶段无参考块）"


def _preset_id(proj: str) -> str:
    """项目当前预设（共写档 preset 优先，回退 genre_preset）"""
    state = st.load_state(proj)
    cw = st.ensure_cw(state)
    return cw.get("preset") or state.get("genre_preset") or ""


# ---------- 一次性对话 worker ----------

def dialogue_slot(stage: str, mode: str) -> str:
    """(共写阶段, 回应模式) → 本次 LLM 调用实际消费的槽位

    讨论模式（除世界书）走辅助槽（快、便宜——「发两三个字等半天」的一半代价
    在槽位选错上）；其余走该阶段职责槽（CO_ROLES）。DialogueWorker.run、
    SummarizeWorker.run 与 bridge 的起跑前拦截（QW-A5）共用——单一事实源防漂移。
    """
    role = prompts.CO_ROLES.get(stage) or {}
    if mode == "discuss" and stage != st.STAGE_CW_WORLDBOOK:
        return SLOT_HELPER
    return role.get("slot") or SLOT_HELPER


class DialogueWorker(QThread):
    """每轮用户输入 → 独立 worker：流式回传增量，完成即退出（不进 orchestrator）"""
    chunk = Signal(str)
    reasoning = Signal(str)
    done = Signal(str)
    error = Signal(str)

    def __init__(self, cfg: dict, proj: str, stage: str, user_text: str,
                 router=None, parent=None, focus_chapter: int = 0,
                 mode: str = "discuss"):
        super().__init__(parent)
        self.cfg = cfg
        self.proj = proj
        self.stage = stage
        self.user_text = user_text
        self.mode = mode if mode in ("discuss", "compose") else "discuss"
        self.router = router or ModelRouter(cfg)
        self.focus_chapter = int(focus_chapter or 0)
        self.last_prompt = ""
        self.result_text = ""

    def run(self):
        try:
            role = prompts.CO_ROLES.get(self.stage)
            if not role:
                self.error.emit(f"未知共写阶段：{self.stage}")
                return
            state = st.load_state(self.proj)
            prompt = prompts.CO_DIALOGUE_PROMPT.format(
                role_desc=role["role"],
                mode_block=prompts.mode_block_for(self.stage, self.mode, self.user_text),
                project_header=project_header(self.proj),
                agent_name=role["agent"],
                stage_label=st.CW_STAGE_LABELS.get(self.stage, self.stage),
                handoff=prev_handoff(state, self.stage),
                reference_block=compose_reference_block(self.proj, self.stage, _preset_id(self.proj),
                                                        focus_chapter=self.focus_chapter),
                transcript=transcript_text(state, self.stage),
                user_message=self.user_text,
            )
            self.last_prompt = prompt
            # 槽位单一事实源（dialogue_slot）：讨论走辅助槽（快、便宜），
            # 撰写/世界书走本阶段职责槽
            slot = dialogue_slot(self.stage, self.mode)
            text = clean_llm_output(self.router.client(slot).chat_stream(
                prompt, on_chunk=self.chunk.emit, on_reasoning=self.reasoning.emit))
            if not text.strip():
                self.error.emit("模型返回为空，请重试")
                return
            self.result_text = text
            self.done.emit(text)
        except Exception as e:  # noqa: BLE001
            self.error.emit(str(e))


# ---------- 确定按钮：总结定稿 worker ----------

class SummarizeWorker(QThread):
    """阶段「确定」：对已收敛对话做一次总结调用（不是新开讨论）"""
    done = Signal(str)
    error = Signal(str)

    def __init__(self, cfg: dict, proj: str, stage: str, router=None, parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self.proj = proj
        self.stage = stage
        self.router = router or ModelRouter(cfg)
        self.last_prompt = ""
        self.result_text = ""

    def run(self):
        try:
            state = st.load_state(self.proj)
            structure = prompts.CO_PRODUCT_STRUCTURES.get(self.stage, "（按该阶段常规产物结构总结）")
            prompt = prompts.CO_SUMMARIZE_PROMPT.format(
                stage_label=st.CW_STAGE_LABELS.get(self.stage, self.stage),
                product_structure=structure,
                project_header=project_header(self.proj),
                transcript=transcript_text(state, self.stage),
            )
            self.last_prompt = prompt
            slot = dialogue_slot(self.stage, "compose")   # 总结走本阶段职责槽
            text = clean_llm_output(self.router.client(slot).chat(prompt))
            if not text.strip():
                self.error.emit("总结为空，请先在对话区把关键决策聊清楚再点确定")
                return
            self.result_text = text
            self.done.emit(text)
        except Exception as e:  # noqa: BLE001
            self.error.emit(str(e))


# ---------- M4：读改揣摩（保存后有变 → review 槽读一遍改动，揣摩意图）----------

class ReadbackWorker(QThread):
    """读改揣摩：通读用户改动 → 对话区简短输出理解（复用 review 槽）"""
    done = Signal(str)
    error = Signal(str)

    def __init__(self, cfg: dict, proj: str, num: int, old_text: str, new_text: str,
                 router=None, parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self.proj = proj
        self.num = num
        self.old_text = old_text or ""
        self.new_text = new_text or ""
        self.router = router or ModelRouter(cfg)
        self.last_prompt = ""
        self.result_text = ""

    def run(self):
        # WP-27：章号上下文——本 worker 的 LLM 调用记录带此章号
        from .. import dialogue_log
        dialogue_log.set_chapter(getattr(self, "num", 0))
        from ..core import versions as ver_mod
        try:
            diffs = ver_mod.diff_texts(self.old_text, self.new_text)
            diff_text = "\n".join(f"{'-' if d.get('op') == 'del' else '+'} {d.get('text', '')}"
                                  for d in diffs if d.get("op") in ("del", "add"))[:2000] or "（无）"
            diff_summary = (f"改动 {len(diffs)} 处；删除 {sum(len(d.get('text','')) for d in diffs if d.get('op')=='del')} 字，"
                            f"新增 {sum(len(d.get('text','')) for d in diffs if d.get('op')=='add')} 字")
            outline = project.read_file(project.get_outline_path(self.proj, self.num))[:600] \
                or "（无本章细纲）"
            prompt = prompts.CO_READBACK_PROMPT.format(
                chapter_num=self.num,
                diff_summary=diff_summary,
                diff_text=diff_text or "（无行级差异）",
                chapter_text=self.new_text[:1500],
                chapter_outline=outline,
            )
            self.last_prompt = prompt
            text = clean_llm_output(self.router.client(SLOT_REVIEW).chat(prompt))
            if not text.strip():
                self.error.emit("读改返回为空，请重试")
                return
            self.result_text = text
            self.done.emit(text)
        except Exception as e:  # noqa: BLE001
            self.error.emit(str(e))


# ---------- M5：主 Agent（Supervisor）——每章定稿前衔接比对报告（复用 review 槽）----------

class SupervisorWorker(QThread):
    """主 Agent 触发点①：每章定稿前衔接比对（上章结尾↔本章↔下章细纲）

    只出报告（进对话区报告区），绝不产正文；上下文 ≤6k 字。
    """
    done = Signal(str)
    error = Signal(str)

    def __init__(self, cfg: dict, proj: str, num: int, router=None, parent=None,
                 chapter_text: str = ""):
        super().__init__(parent)
        self.cfg = cfg
        self.proj = proj
        self.num = num
        # 编辑器工作副本优先：定稿时正文可能尚未落盘，只读磁盘会拿到旧稿/空稿
        self.chapter_text_override = (chapter_text or "").strip()
        self.router = router or ModelRouter(cfg)
        self.last_prompt = ""
        self.result_text = ""

    def run(self):
        # WP-27：章号上下文——本 worker 的 LLM 调用记录带此章号
        from .. import dialogue_log
        dialogue_log.set_chapter(getattr(self, "num", 0))
        from . import memory
        try:
            prev_ending = "（本章为第一章）"
            # 补写/重写中间章时，上一章 = 小于本章的最近存在章（不是磁盘最后一章）
            prev = project.nearest_chapter_before(self.proj, self.num)
            if prev:
                prev_ending = project.read_file(prev[2])[-800:]
            chapter_outline = project.read_file(project.get_outline_path(self.proj, self.num))[:1000] \
                or "（无本章细纲）"
            if self.chapter_text_override:
                chapter_text = self.chapter_text_override[:3000]
            else:
                chapter_text = project.read_file(project.get_chapter_path(self.proj, self.num))[:3000]
                if not chapter_text.strip():
                    chapter_text = ""
            next_brief = project.read_file(project.get_outline_path(self.proj, self.num + 1))[:600] \
                or "（本章为当前最后一章细纲）"
            prompt = prompts.CO_SUPERVISOR_PROMPT.format(
                chapter_num=self.num,
                global_summary=(memory.read_global_summary(self.proj) or "（尚未开始）")[:800],
                previous_ending=prev_ending,
                chapter_outline=chapter_outline,
                chapter_text=chapter_text or "（本章正文尚在工作副本中）",
                next_outline_brief=next_brief,
                worldbook_block=worldbook_text(self.proj, 1200, num=self.num),
                regex_block=project.regex_block(self.proj, "logic", 1000),
            )
            self.last_prompt = prompt
            text = clean_llm_output(self.router.client(SLOT_REVIEW).chat(prompt))
            if not text.strip():
                self.error.emit("主 Agent 报告为空，请重试")
                return
            self.result_text = text
            self.done.emit(text)
        except Exception as e:  # noqa: BLE001
            self.error.emit(str(e))


def _extract_conclusion_value(text: str) -> str:
    """提取 `- 结论：` 或 `===CONCLUSION===` 对应的结论值（兼容同行与下一非空行）。"""
    lines = (text or "").splitlines()
    for i, line in enumerate(lines):
        s = line.strip()
        m = re.match(r"^(?:[-*]?\s*结论[：:]|===CONCLUSION===)\s*(.*)$", s)
        if m:
            val = m.group(1).strip()
            if val:
                return val
            for nxt in lines[i + 1:]:
                t = nxt.strip()
                if t:
                    return "" if t.startswith(("===", "#")) else t
            return ""
    return ""


def _verdict_needs_fix(verdict: str) -> bool:
    """严格语义：不通过/需调整优先判定为 True；「无需调整」先归一化避免误伤。"""
    v = (verdict or "").strip().replace("无需调整", "").replace("不需要调整", "")
    if not v:
        return True
    if any(bad in v for bad in ("不通过", "未通过", "需调整", "需要调整", "退回", "拒绝")):
        return True
    return not ("通过" in v and "部分" not in v and "基本" not in v)


def parse_supervisor_report(text: str) -> tuple:
    """解析主 Agent 报告 → (needs_fix, directive)（派活契约，纯函数）"""
    val = _extract_conclusion_value(text)
    needs_fix = _verdict_needs_fix(val) if val else False
    directive = ""
    lines = (text or "").splitlines()
    for i, line in enumerate(lines):
        s = line.strip()
        m = re.match(r"^[-*]?\s*【改写指令】[：:]?\s*(.*)$", s)
        if m:
            parts = [m.group(1).strip()]
            for nxt in lines[i + 1:]:
                t = nxt.strip()
                if not t or t.startswith(("-", "*", "#")):
                    break
                parts.append(t)
            directive = " ".join(p for p in parts if p).strip()
    return needs_fix, directive


def supervisor_report_has_conclusion(text: str) -> bool:
    """报告里有没有可识别且非空的结论值（兼容 `- 结论：` / `===CONCLUSION===` 及换行写法）"""
    return bool(_extract_conclusion_value(text))


# ---------- M3：章细纲滚动生成（确定单元后，helper 槽，≈200 字/章）----------

class OutlineBatchWorker(QThread):
    """滚动生成下一批 5 章细纲并落盘 大纲/细纲_第N章.md"""
    done = Signal(list)      # [(num, title, content)]
    error = Signal(str)

    def __init__(self, cfg: dict, proj: str, batch: list, unit: dict,
                 router=None, parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self.proj = proj
        self.batch = list(batch or [])
        self.unit = dict(unit or {})
        self.router = router or ModelRouter(cfg)
        self.last_prompt = ""
        self.result = []
        self.written = []   # CW-G5：本 worker 实际落盘的章号（半提交对账清单）

    def run(self):
        from . import stages as stages_mod
        from .. import presets as genre_presets
        try:
            if not self.batch:
                self.error.emit("本批为空（细纲可能已全部生成）")
                return
            state = st.load_state(self.proj)
            nearby = []
            for n, p in project.list_outlines(self.proj):
                if self.batch[0] - 2 <= n <= self.batch[-1] + 2:
                    nearby.append(project.read_file(p)[:400])
            prev_ending = "（本章为第一章）"
            # 统一锚定：取小于批首章的最近存在章（补写中间单元时不再误报第一章）
            prev = project.nearest_chapter_before(self.proj, self.batch[0])
            if prev:
                prev_ending = project.read_file(prev[2])[-400:]
            prompt = prompts.CO_UNIT_OUTLINE_PROMPT.format(
                unit_block=prompts.unit_text(self.unit),
                handoff=prev_handoff(state, st.STAGE_CW_UNIT),
                worldbook_block=worldbook_text(self.proj, 1500, num=self.batch[0]),
                regex_block=project.regex_block(self.proj, "logic", 1200),
                genre_block=genre_presets.genre_block(state.get("genre_preset", "")),
                nearby_outlines="\n\n".join(nearby) or "（无相邻细纲）",
                previous_ending=prev_ending,
                start=self.batch[0], end=self.batch[-1], count=len(self.batch),
            )
            self.last_prompt = prompt
            text = clean_llm_output(self.router.client(SLOT_HELPER)
                                    .chat_stream(prompt, on_chunk=lambda c: None))
            outlines = stages_mod.parse_outlines(text)
            valid = [o for o in outlines if o[0] in self.batch]
            for num, _title, content in valid:
                project.write_file(project.get_outline_path(self.proj, num), content)
                self.written.append(int(num))   # CW-G5：半提交对账清单（先落盘后回执）
            self.result = valid
            if not valid:
                self.error.emit(f"细纲解析失败：未能按格式解析出目标章 {self.batch}")
                return
            self.done.emit(valid)
        except Exception as e:  # noqa: BLE001
            self.error.emit(str(e))


# ---------- M3：确定细纲 = Agent 重读校验（衔接/世界书/正则/单元范围）----------

class ReviewOutlinesWorker(QThread):
    """重读用户修改后的细纲并校验衔接，输出 BLOCKING/ADVISORY 两段"""
    done = Signal(str)
    error = Signal(str)

    def __init__(self, cfg: dict, proj: str, nums: list, unit: dict,
                 router=None, parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self.proj = proj
        self.nums = list(nums or [])
        self.unit = dict(unit or {})
        self.router = router or ModelRouter(cfg)
        self.last_prompt = ""
        self.result_text = ""

    def run(self):
        try:
            state = st.load_state(self.proj)
            parts = []
            for n in self.nums:
                c = project.read_file(project.get_outline_path(self.proj, n))
                if c:
                    parts.append(f"===第{n}章===\n{c}")
            outlines = "\n\n".join(parts) or "（无细纲）"
            prev_ending = "（本章为第一章）"
            # 统一锚定：取小于首批章的最近存在章（重写中间章细纲时不再误报第一章）
            prev = project.nearest_chapter_before(self.proj, (self.nums or [1])[0])
            if prev:
                prev_ending = project.read_file(prev[2])[-400:]
            prompt = prompts.CO_OUTLINE_REVIEW_PROMPT.format(
                outlines=outlines,
                worldbook_block=worldbook_text(self.proj, 1500,
                                                        num=(self.nums or [1])[0]),
                regex_block=project.regex_block(self.proj, "logic", 1200),
                previous_ending=prev_ending,
                unit_block=prompts.unit_text(self.unit),
            )
            self.last_prompt = prompt
            text = clean_llm_output(self.router.client(SLOT_HELPER).chat(prompt))
            if not text.strip():
                self.error.emit("校验返回为空，请重试")
                return
            self.result_text = text
            self.done.emit(text)
        except Exception as e:  # noqa: BLE001
            self.error.emit(str(e))


# ---------- M6：共写档手动查验（去AI味 / 六维审校）----------

class CwProseCheckWorker(QThread):
    """共写档手动查验：去AI味改写（writing 槽）/ 六维审校（review 槽）

    读 bridge 传入的编辑器工作副本；与流水线微循环同款 prompt 装配
    （DESLOP_REWRITE_PROMPT / FINAL_REVIEW_PROMPT），结果不落盘：
    - deslop：done 携带改写后文本（零改动时携带原文），前后扫描计数存属性；
      卡6S：before/after 各调 deslop_metrics.compute_metrics，完整指标
      （aid/by_rule/rhythm/connectivity/special）存 before_metrics/after_metrics，
      after 侧 guard 组由 compute_guard 回填（字数保持率/段落差），供对比消费。
    - review：done 携带原始报告文本（bridge 侧解析并登记，复用待修汇总/一键修复）。
    """
    chunk = Signal(str)
    done = Signal(str)
    error = Signal(str)

    def __init__(self, cfg: dict, proj: str, num: int, text: str, mode: str = "deslop",
                 router=None, parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self.proj = proj
        self.num = num
        self.text = text or ""
        self.mode = mode
        self.router = router or ModelRouter(cfg)
        self.last_prompt = ""
        self.result_text = ""
        self.changed = False
        self.before_counts = (0, 0)   # (blocking, advisory)
        self.after_counts = (0, 0)
        self.before_metrics = None    # 卡6S：改写前完整指标（deslop_metrics.compute_metrics）
        self.after_metrics = None     # 卡6S：改写后完整指标（guard 组由 compute_guard 回填）

    def run(self):
        # WP-27：章号上下文——本 worker 的 LLM 调用记录带此章号
        from .. import dialogue_log
        dialogue_log.set_chapter(getattr(self, "num", 0))
        try:
            if self.mode == "deslop":
                self._run_deslop()
            else:
                self._run_review()
        except Exception as e:  # noqa: BLE001
            self.error.emit(str(e))

    def _run_deslop(self):
        from .. import deslop
        from . import deslop_metrics   # S6a：度量层下沉 core（原 app-top 上探边拆除）
        from . import gates
        from . import stages as stages_mod
        blocking, advisory = gates.scan_deslop(self.text)
        self.before_counts = (len(blocking), len(advisory))
        # 卡6S：改写前完整指标（纯本地零 token）
        self.before_metrics = deslop_metrics.compute_metrics(self.text, blocking + advisory)
        if not blocking and not advisory:
            self.changed = False
            self.result_text = self.text
            self.after_metrics = dict(self.before_metrics)
            self.after_metrics["guard"] = deslop_metrics.compute_guard(self.text, self.text)
            self.done.emit(self.text)
            return
        outline = project.read_file(project.get_outline_path(self.proj, self.num))[:600] \
            or "（无本章细纲）"
        prompt = prompts.DESLOP_REWRITE_PROMPT.format(
            findings=deslop.findings_to_prompt_text(blocking + advisory),
            prose=self.text,
            tic_blacklist=stages_mod._tic_blacklist(self.proj),
            must_block=stages_mod._must_block(self.proj, self.cfg),
            project_header=project_header(self.proj),
            chapter_header=chapter_header(self.proj, self.num),
        )
        self.last_prompt = prompt
        rewritten = clean_llm_output(self.router.client(SLOT_WRITING)
                                     .chat_stream(prompt, on_chunk=self.chunk.emit))
        if self.isInterruptionRequested():
            return
        if not rewritten.strip():
            self.error.emit("去味改写返回为空，请重试")
            return
        b2, a2 = gates.scan_deslop(rewritten)
        self.changed = True
        self.after_counts = (len(b2), len(a2))
        # 卡6S：改写后完整指标；guard 组回填改前↔改后对照（字数保持率/段落差）
        self.after_metrics = deslop_metrics.compute_metrics(rewritten, b2 + a2)
        self.after_metrics["guard"] = deslop_metrics.compute_guard(self.text, rewritten)
        self.result_text = rewritten
        self.done.emit(rewritten)

    def _run_review(self):
        from . import gates
        from . import memory
        from . import stages as stages_mod
        # 字数预检（本地，零 LLM）：短章直接拼 v2 规范报告短路，不花审校槽
        _items, blocking, verdict = gates.word_count_precheck(
            self.proj, self.num, self.text, self.cfg)
        if verdict:
            report = (f"===VERDICT===\n{verdict}\n\n"
                      f"===D_PLOT=== fail {blocking[0]} → root: ROOT_PROSE\n")
            self.last_prompt = ""
            self.result_text = report
            self.done.emit(report)
            return
        prompt = stages_mod.build_final_review_prompt(self.proj, self.cfg, self.num, self.text)
        self.last_prompt = prompt
        result = clean_llm_output(self.router.client(SLOT_REVIEW)
                                  .chat_stream(prompt, on_chunk=self.chunk.emit,
                                               temperature=self.cfg.get("gates", {})
                                               .get("review_temperature", 0.2)))
        if self.isInterruptionRequested():
            return
        if not result.strip():
            self.error.emit("审校返回为空，请重试")
            return
        self.result_text = result
        self.done.emit(result)


# ---------- 剧情反哺 worker：定稿正文 → 新实体/新规则/伏笔变动 回写设定档案 ----------

class MemoryBackflowWorker(QThread):
    """反哺提取与回写（helper 槽，单章一次调用）

    流程：MEMORY_BACKFLOW_PROMPT → parse_backflow → 世界书「追加登记」/伏笔表补丁/
    一句话摘要链 → mark_backflowed 登记。LLM 返回后、落盘前检查中断请求，
    中断则一个字节都不写。done(num, 报告)，error(num, 消息)。
    """
    done = Signal(int, str)
    error = Signal(int, str)

    def __init__(self, cfg: dict, proj: str, num: int, prose: str,
                 router=None, parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self.proj = proj
        self.num = int(num)
        self.prose = prose or ""
        self.router = router or ModelRouter(cfg)
        self.last_prompt = ""
        self.result_text = ""
        self.report = ""

    def run(self):
        # WP-27：章号上下文——本 worker 的 LLM 调用记录带此章号
        from .. import dialogue_log
        dialogue_log.set_chapter(getattr(self, "num", 0))
        try:
            self._run_backflow()
        except Exception as e:  # noqa: BLE001
            self.error.emit(self.num, str(e))

    def _chapter_title(self) -> str:
        for n, name, path in project.list_chapters(self.proj):
            if n != self.num:
                continue
            for line in project.read_file(path).splitlines():
                s = line.strip()
                if s.startswith("# "):
                    return s[2:].strip() or f"第{self.num}章"
            base = re.sub(r"\.md$", "", name)
            base = re.sub(r"^第\d+章[_\s]*", "", base)
            return base or f"第{self.num}章"
        return f"第{self.num}章"

    def _run_backflow(self):
        from . import stages as stages_mod
        prompt = prompts.MEMORY_BACKFLOW_PROMPT.format(
            chapter_num=self.num,
            prose=self.prose[:8000],
            worldbook=worldbook_text(self.proj, 2500, num=self.num) or "（世界书为空）",
            roster=stages_mod._roster(self.proj),
            character_state=project.read_file(
                project.get_tracking_path(self.proj, "角色状态"))[:2000] or "（暂无）",
            foreshadows=project.read_file(
                project.get_tracking_path(self.proj, "伏笔"))[:2000] or "（暂无）",
            outline=project.read_file(
                project.get_outline_path(self.proj, self.num))[:1200] or "（无本章细纲）",
        )
        self.last_prompt = prompt
        result = clean_llm_output(self.router.client(SLOT_HELPER).chat(prompt))
        if self.isInterruptionRequested():
            return
        if not result.strip():
            self.error.emit(self.num, "反哺提取返回为空，请重试")
            return
        self.result_text = result
        parsed = memory.parse_backflow(result)

        wb = memory.upsert_worldbook_entries(
            self.proj, self.num, parsed["entities"], parsed["rules"],
            parsed["evolutions"], parsed["revelations"])
        fs = memory.apply_foreshadow_diff(
            self.proj, self.num, parsed["foreshadow_adds"], parsed["foreshadow_payoffs"])
        if parsed["summary"]:
            memory.append_chapter_summary(self.proj, self.num,
                                          self._chapter_title(), parsed["summary"])

        parts = [f"反哺 第{self.num}章："]
        parts.append(f"世界书 新增{wb['added']}·更新{wb['updated']}·演进{wb['evolved']}·跳过{wb['skipped']}")
        if wb["proposed"]:
            parts.append(f"修正提案{wb['proposed']}（见 设定/世界书_修正提案.md）")
        parts.append(f"伏笔 新增{fs['added']}·回收{fs['payoff']}·跳过{fs['skipped']}")
        if parsed["summary"]:
            parts.append("摘要已入链")
        report = "；".join(parts)
        if parsed["deviations"]:
            report += "\n偏离点（%d 条，需人工核对）：\n" % len(parsed["deviations"])
            report += "\n".join("- " + d for d in parsed["deviations"][:10])
        self.report = report
        st.mark_backflowed(self.proj, st.load_state(self.proj), self.num, report)
        # C42/P1（卡9）：反哺落账后同步校验事实账本 freshness——对接 CW-G6
        # backflow_is_fresh 的「锁定⇒账本行必须存在」对账前置。抽取闸门未接入
        # 时本章无账本行为预期态：只在报告尾附提示，不判失败（fail-open）。
        # （S6a：正文路径在此解析后传入——fact_ledger 参数注入，不再自探 project）
        try:
            from . import fact_ledger
            if st.backflow_is_fresh(self.proj, st.load_state(self.proj), self.num):
                _chap = next((p for c, _n, p in project.list_chapters(self.proj)
                              if c == self.num), "")
                if not fact_ledger.ledger_is_fresh(self.proj, self.num,
                                                   chapter_path=_chap):
                    self.report += (f"\n事实账本：第{self.num}章暂无新鲜账本行"
                                    f"（抽取闸门接入前为预期态，CW-G6 对账项）")
        except Exception:  # noqa: BLE001
            pass
        self.done.emit(self.num, report)
