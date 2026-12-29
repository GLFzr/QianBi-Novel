# -*- coding: utf-8 -*-
"""流水线各阶段实现：核心设定 / 全书大纲 / 章节细纲 / 章节微循环

每个 stage 是同步函数，由 orchestrator 在工作线程中顺序调度。
ctx 约定属性：
  proj: 项目路径
  router: ModelRouter
  cfg: 应用配置
  log(level, msg): 日志回调
  step(num, step_key): 微循环步骤回调
  checkpoint(): 暂停/停止检查点（在每次 LLM 调用前后调用）
"""
import hashlib
import json
import logging
import os
import re
from contextlib import contextmanager as _contextmanager
from dataclasses import dataclass, field

from ..slots import SLOT_HELPER, SLOT_REVIEW, SLOT_WRITING, slot_connection
from .. import project, prompts, deslop, mustscan, wb
from ..wb import worldbook_anchors, worldbook_text
from ..llm import clean_llm_output
from ..llm.client import LLMError  # 0.20.4：扩写失败降级（不杀章）
from ..prompts import bridge_codes, scene_cards
from . import deslop_metrics, gates, memory, scan, state as st, tracking_store, versions  # S6a：度量层下沉 core
from . import rewrite_gate  # Q2-b（0.20.4）：改写净增益闸
from . import style_anchor, opening_score, hook_carry  # W3/W4（0.20.4）
from .chapter_directive import (FIELD_ORDER as _CD_FIELD_ORDER,       # A1（0.20.3）章纲合同
                                parse_directive as _parse_directive,
                                to_prompt_block as _to_prompt_block,
                                validate_directive as _validate_directive)
from .satisfaction import outline_directive as _satisfaction_outline_directive
from .satisfaction import prose_beat_block as _satisfaction_prose_block
from .satisfaction import ledger_row as _sat_ledger_row
from .satisfaction import apply_payoff_verdict as _sat_apply_payoff
from .satisfaction import record_chapter as _sat_record_chapter
from .shared_prefix import chapter_header, project_header
from .. import presets as genre_presets


class StageError(Exception):
    pass


class PipelineStopped(Exception):
    """用户停止流水线时抛出"""
    pass


# 阶段标识：预设 stage_params 的键 + 章级配置快照的 phase 字段（双端同名，勿改字面量）
PHASE_CORE_SETTING = "core_setting"
PHASE_VOLUME_OUTLINE = "volume_outline"
PHASE_WORLDBOOK = "worldbook"
PHASE_OUTLINE = "outline"
PHASE_PROSE = "prose"
PHASE_ENRICH = "enrich"
PHASE_TRIM = "trim"
PHASE_DESLOP = "deslop"
PHASE_REVIEW = "review"
PHASE_ROOT_CAUSE = "root_cause"
PHASE_REVIEW_FIX = "review_fix"
PHASE_TRACKING = "tracking"
PHASE_CH_SUMMARY = "chapter_summary"
PHASE_G_SUMMARY = "global_summary"
PHASE_CANON_AUDIT = "canon_audit"
PHASE_CANON_AUDIT_REVIEW = "canon_audit_review"   # W-7：级联终审（此前相位表点不到，档位写死）


def _wb_rg_blocks(proj: str, cfg: dict, num: int = 0) -> tuple:
    """世界书/正则注入块内核（proj/cfg 版，供流水线与共写两条调用链共用）

    语义按设置 writing.regex_semantics：logic=逻辑约束规则集（默认）/ regex=字面正则样本。
    num 下传给装配内核（app/wb.py）：本章锚点决定条目激活优先级，近章登记条目升档。
    第三项是装配元信息（activated/dropped/budget）——章级配置快照（P2）的唯一来源。
    """
    sem = cfg.get("writing", {}).get("regex_semantics", "logic")
    meta = wb.assemble(proj, num=num, budget=2000,
                       anchors=worldbook_anchors(proj, num))
    return (meta["text"], project.regex_block(proj, sem), meta)


def _worldbook_regex_blocks(ctx, num: int = 0) -> tuple:
    """ctx 薄封装（方案 §4.1：.format 注入 + 空串回退占位）"""
    return _wb_rg_blocks(ctx.proj, ctx.cfg, num)


def _compose_guidance(guidance: str, cfg: dict) -> str:
    """重写指导 + 全局写作偏好（文风/禁忌/节奏）合成注入正文 prompt

    全局偏好来自 设置→写作偏好，独立保存、注入所有章节，作者不改代码就能调全书文风。
    """
    w = cfg.get("writing", {})
    parts = []
    if (guidance or "").strip():
        parts.append(guidance.strip())
    prefs = []
    if (w.get("style_pref") or "").strip():
        prefs.append(f"文风：{w['style_pref'].strip()}")
    if (w.get("taboos") or "").strip():
        prefs.append(f"禁忌（绝不出现）：{w['taboos'].strip()}")
    if (w.get("pace_pref") or "").strip():
        prefs.append(f"节奏：{w['pace_pref'].strip()}")
    if prefs:
        parts.append("【全局写作偏好（每章必须遵守）】\n" + "\n".join(prefs))
    return "\n\n".join(parts) if parts else "无特殊指导"

# ---- 动态口头禅黑名单（封禁式去味的"禁A生B"打地鼠解法：统计实际高频词限量）----

_TIC_LEXICON = [
    "指腹", "攥", "没说话", "顿了顿", "指节发白", "台灯", "眯起眼", "深吸一口气",
    "勾起", "眸", "睫毛", "喉咙", "后颈", "指节", "垂下眼", "颔首", "挑眉", "咬了咬牙",
    "心中一凛", "呼吸一滞", "眼皮跳了跳", "抱着手臂", "捏了捏眉心",
]


def _genre_block(proj: str, stage: str = "prose") -> str:
    """项目当前题材预设 → 注入正文/细纲 prompt（从 pipeline_state 现读，切换后下一章生效）

    Args:
        stage: v2 分环节特化键（core_setting/outline/unit_outline/prose/worldbook/review）
               无效或空 → 走 v1 genre_block 全量注入（向后兼容）
    """
    try:
        pid = st.load_state(proj).get("genre_preset", "")
    except Exception:
        pid = ""
    if not pid:
        return "（本书未启用题材预设，按通用网文规范写作）"
    if stage and stage in st.STAGE_KEY_SET:
        try:
            return genre_presets.genre_block_for(pid, stage)
        except Exception:
            pass
    # 兜底：v1 全量注入
    try:
        return genre_presets.genre_block(pid)
    except Exception:
        return "（本书未启用题材预设，按通用网文规范写作）"


def _genre_review_extra(proj: str) -> str:
    """题材预设的审校专项附加项（双端同名符号，改动须同步）

    W0c 前 TUI 的终审装配引用了本函数却未定义——每次审校都抛 NameError。
    v1 的 review_extra 与 v2 的 stage_hints.review 都写在这张预设上，共用同一个槽，
    否则后者只能在设置页里看着，永远进不了审校 prompt。
    """
    try:
        pid = st.load_state(proj).get("genre_preset", "")
        parts = [x for x in (genre_presets.review_extra(pid),
                             genre_presets.stage_hint(pid, "review")) if x]
        return "\n\n".join(parts) or "（无题材专项检查）"
    except Exception:
        return "（无题材专项检查）"


def _preset_id(proj: str) -> str:
    """项目当前题材预设 id；state 读不到就按「无预设」处理

    参数档是锦上添花，不能让一次 state 异常把整条流水线拖停。
    """
    if not proj:
        return ""
    try:
        return st.load_state(proj).get("genre_preset", "") or ""
    except Exception:
        return ""


# 内置机械相位表（体验轮 B1'）：不需要发散思考的调用关思考、收 max_tokens。
# 合并语义：genre 预设显式配置同相位时压过内置（setdefault，尊重预设作者）；
# 创作相位（prose/outline/review）不内置——思考档位留给 genre/连接配置。
BUILTIN_PHASE_PARAMS = {
    # outline：细纲排期是结构化设计任务，low 档推理足够（v4 默认 high 是 outline
    # 38k 输出/笔的主因）；档位由能力对照验证兜底，genre 显式配置可压过。
    # W-02：DeepSeek 只在思考模式下接受 reasoning_effort——只写 effort 不写 thinking
    # 会让整条降档配置空转（请求体既无 thinking 也无 effort，outline 照跑默认高思考）。
    # 补 thinking:enabled 才能让 low 档真正下发；不支持该参数的网关由 _downgrade 剥除兜底。
    "outline":         {"thinking": "enabled", "reasoning_effort": "low"},
    # 0.21.0：tracking 抬升至 16384，配合防截断守卫杜绝 B3 类五文件腰斩覆写
    "tracking":        {"thinking": "disabled", "max_tokens": 16384},
    "chapter_summary": {"thinking": "disabled", "max_tokens": 2048},
    "global_summary":  {"thinking": "disabled", "max_tokens": 2048},
    "deslop":          {"thinking": "disabled", "max_tokens": 16384},
    "enrich":          {"thinking": "disabled", "max_tokens": 16384},
    # 0.21.0：清算预扫改默认关思考（B1-B5 实测 hy4-flash-free 在 enabled+8192 下
    # 几乎每章被思考吃光触发 finish_reason=length 空重试，累计 455 次 / 白耗 ~48s/章；
    # 预设显式声明 thinking:enabled 可覆盖回思考模式）。
    "canon_audit":     {"thinking": "disabled", "max_tokens": 8192},
    # 审校=六维对照检查表任务（埋雷实测 disabled 召回 4/4 vs high 3/4、引文全真、
    # 假阳性 0；单票 5.2k→0.6k tok、82s→5.4s）。跨章对账由清算（pro 严格档）把守。
    # 需要更强审校时预设显式覆盖：{"review": {"thinking": "enabled", "reasoning_effort": "high"}}
    "review":          {"thinking": "disabled"},
}


def preset_param_layers(proj: str) -> dict:
    """预设喂给路由的两层参数覆盖（ModelRouter kwargs）：一次 state 读取取全

    阶段档随「下一章生效」重绑；采样基线与它同源于同一个预设，不单独走第二条链。
    内置机械相位表在此合并：genre 显式配置同相位时压过内置表。
    """
    pid = _preset_id(proj)
    sp = genre_presets.stage_params(pid)
    for ph, kv in BUILTIN_PHASE_PARAMS.items():
        tgt = sp.setdefault(ph, {})
        for k, v in kv.items():
            tgt.setdefault(k, v)     # 键级 setdefault：genre 显式键优先，内置只补缺
    return {"stage_params": sp,
            "payload_defaults": genre_presets.sampling(pid)}


def _author_note(proj: str) -> str:
    """预设「作者按」→ 正文 prompt 近端注入（SillyTavern Author's Note 语义）"""
    return genre_presets.author_note(_preset_id(proj)) or "（本章无作者按）"


def _total_chapters(proj: str, chapter_words: int) -> int:
    """计划总章数（场景卡轴变体用）；未规划返回 0——轴按章号照样轮转，不造假值"""
    try:
        total = int(st.load_state(proj).get("total_chapters", 0) or 0)
    except Exception:
        total = 0
    if not total:
        try:
            total = project.planned_chapters(proj, chapter_words)
        except Exception:
            total = 0
    return total


def _tic_blacklist(proj: str, last_n: int = 10) -> str:
    """写作/去味 prompt 的「红线」段：本地统计的过量口头禅 + 预设声明的题材专属限量

    两段同属「写时就要避开」，合在一处注入；题材段走这个槽而不是题材块，
    是因为扩写/压缩/去味改写三张模板只有本槽、没有题材块。
    """
    chapters = project.list_chapters(proj)[-last_n:]
    if chapters:
        text = "".join(project.read_file(p2) for _n, _m, p2 in chapters)
        hits = []
        per_chapter = len(chapters)
        for word in _TIC_LEXICON:
            cnt = text.count(word)
            if cnt >= max(4, per_chapter * 0.8):
                hits.append(f"{word}（近期{cnt}次）")
        if hits:
            measured = "以下词近期已过量，本章每词最多出现1次：" + "、".join(hits)
        else:
            measured = "（近期无过量口头禅）"
    else:
        measured = "（样本不足，暂无）"
    genre = genre_presets.deslop_extra(_preset_id(proj))
    if not genre:
        return measured
    return measured + "\n题材专属限量（本书腔调配额，超出即算 AI 味）：" + genre


def _high_freq_new_trigrams(original: str, rewritten: str,
                            min_count: int = 3, max_out: int = 8) -> list:
    """改写稿相对原稿「新增」的高频 3-gram（净出现 ≥min_count 次）→ 防复用黑名单。

    C23/卡7 替换防复用：改写模型常把同一口癖片段一轮内复读多遍（原稿里没有的
    3-gram 在改写稿里出现 ≥3 次）。命中片段追加进下一轮去味 prompt 的 tic_blacklist
    （会话级不落盘）。空白不计入（中文 3-gram 语义），按净增次数降序取前 max_out 个。
    """
    def _counts(text: str) -> dict:
        t = re.sub(r"\s+", "", text or "")
        c = {}
        for i in range(len(t) - 2):
            g = t[i:i + 3]
            c[g] = c.get(g, 0) + 1
        return c
    base = _counts(original)
    hits = [(n - base.get(g, 0), g) for g, n in _counts(rewritten).items()]
    hits = [(n, g) for n, g in hits if n >= min_count]
    hits.sort(reverse=True)
    return [g for _n, g in hits[:max_out]]


# 契约段前言：四张重写模板共用，单点措辞（分散抄四份必然互相漂）
_MUST_POLICY = (
    "优先级：作者显式指令 > 本节 must 契约 > 世界书 > 本章细纲 > 题材预设。\n"
    "改写时**不得为凑下列规则改动字数或删掉本章信息增量**；某条契约在现有正文里"
    "本就没有落点时，保持现状并在结尾用一句话说明，不要自行绕开，"
    "也不要新增主线事件去补。"
)


def _must_block(proj: str, cfg: dict = None) -> str:
    """扩写/压缩/去味/局部改写四张模板的近端契约段（与 _tic_blacklist 同侧）

    这四张模板只有本槽、没有题材块，也从不带契约——而它们全在整章/整段重写正文：
    为凑字数新写的句子、为压缩删掉的段落，都可能悄悄破掉 must 规则，只能等终审
    概率性地抓。这里把 must 条直接送到改写的现场。

    全量注入不截断：静默丢规则正是本机制要防的事故。max_chars 只作病态输入兜底，
    且过滤路径是整行取舍 + 显式声明漏了几条，不会给模型半句残规则。
    """
    sem = ((cfg or {}).get("writing", {}) or {}).get("regex_semantics", "logic")
    return _MUST_POLICY + "\n" + project.regex_block(proj, sem, 8000, levels=("must",))


def _used_setpieces(proj: str) -> str:
    """从追踪/上下文 提取已用名场面清单"""
    ctx = project.read_file(project.get_tracking_path(proj, "上下文"))
    if "已用名场面" in ctx:
        start = ctx.find("已用名场面")
        return ctx[start:start + 300]
    return "（暂无名场面登记——本章若出现全书级大意象，属首次使用）"


def _roster(proj: str) -> str:
    """核心设定的主要角色表（花名册基准，追踪更新不得丢角色）"""
    core = project.read_file(os.path.join(proj, "设定", "题材定位.md"))
    m = re.search(r"##\s*主要角色表(.*?)(?=\n##\s|\Z)", core, re.S)
    return m.group(1).strip()[:1500] if m else "（设定中未找到主要角色表）"


def _unit_contract(proj: str, start: int) -> str:
    """从大纲抽取覆盖当前章节区间的单元段落（对账基准）"""
    outline = project.read_file(os.path.join(proj, "大纲", "大纲.md"))
    if not outline:
        return "（无大纲）"
    blocks = re.split(r"\n(?=##\s)", outline)
    hit = [b for b in blocks if re.search(rf"第\s*{start}\s*章|{start}\s*[-—~]\s*\d+\s*章|\d+\s*[-—~]\s*{start}\s*章", b)]
    text = "\n\n".join(hit)[:1200] if hit else outline[:1200]
    return text + "\n（若以上单元含承诺事件，本批细纲必须逐章对账）"


# ============ 章级配置快照（P2）：这章吃了什么，全部留在 正文/.annotations/第N.json ============
#
# 质量飞轮的口径是「用户人工点赞」，前提是点赞时能说清这一章的生成条件；
# state.json 由多线程读写且要背 500 章的体量，所以快照进标注仓、不进 state。

def begin_gen_trace(ctx):
    """开一章的生成轨迹（orchestrator 在每章起点调用；重复调用即重置）"""
    ctx.gen_trace = []
    ctx.gen_worldbooks = {}


def _trace(ctx):
    """取轨迹容器：ctx 没配合（共写/探针替身）就返回 None，调用方静默跳过"""
    tr = getattr(ctx, "gen_trace", None)
    return tr if isinstance(tr, list) else None


def _record_call(ctx, phase: str, slot: str, client, prompt: str):
    """记一次实际发生的调用：模型/槽/相位 + prompt 指纹 + 真实下发的采样"""
    tr = _trace(ctx)
    if tr is None:
        return
    tr.append({"phase": phase or "", "slot": slot,
               "model": getattr(client, "model", "") or "",
               "prompt_hash": hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:16],
               "sampling": dict(getattr(client, "last_sampling", None) or {}),
               "degraded": bool(getattr(client, "last_degraded", False))})


def _record_worldbook(ctx, phase: str, meta):
    """记本章某个装配点吃了哪些世界书条目（activated 带触发原因与内容哈希）"""
    if _trace(ctx) is None or not isinstance(meta, dict):
        return
    ctx.gen_worldbooks[phase] = {
        "budget": meta.get("budget", 0),
        "activated": [{"id": a.get("id", ""), "name": a.get("name", ""),
                       "why": a.get("why", ""), "hash": a.get("hash", "")}
                      for a in meta.get("activated") or [] if a.get("kind") != "prose"],
        "dropped": [d.get("name", "") for d in meta.get("dropped") or []],
    }


def write_gen_config(ctx, num: int) -> dict:
    """汇总本章轨迹 → 落标注仓（返回快照本身；写失败只记日志，绝不断流水线）"""
    layers = preset_param_layers(getattr(ctx, "proj", ""))
    cfg = {"ts": st._now_str(), "num": num,
           "preset": _preset_id(getattr(ctx, "proj", "")),
           "stage_params": layers["stage_params"], "sampling": layers["payload_defaults"],
           "worldbook": getattr(ctx, "gen_worldbooks", {}) or {},
           "calls": list(getattr(ctx, "gen_trace", None) or [])}
    try:
        project.set_chapter_gen_config(ctx.proj, num, cfg)
    except Exception as e:  # noqa: BLE001
        ctx.log("warn", f"第 {num} 章生成配置快照写入失败（不影响正文）：{e}")
    return cfg


def _stream(ctx, slot: str, prompt: str, label: str = "", *, phase: str = "") -> str:
    """流式 LLM 调用：增量实时转发到 UI（ctx.stream_chunk），返回完整文本

    label 非空时先通知 UI 阶段切换（清空流式区并显示阶段标签），
    实现"人和 AI 一起读"的全程流式创作视图。

    phase 是阶段标识（PHASE_*），供预设 stage_params 选档与章级配置快照使用；
    它不进 HTTP 请求体，只影响采样参数解析。
    """
    if label:
        ctx.stream_stage(label)
    # 阶段选槽：预设 stage_params[phase].slot 覆盖默认槽（如「正文走写作槽、审校走强模型槽」）
    slot = genre_presets.stage_slot(_preset_id(getattr(ctx, "proj", "")), phase) or slot
    def on_chunk(c):
        ctx.stream_chunk(c)
    def on_reasoning(r):
        ctx.stream_reasoning(r)
        # T4.3 M1：带槽位上下文增量 → Agent Console 分组留存（缺方法时静默降级，兼容旧 ctx）
        st_thinking = getattr(ctx, "stream_thinking", None)
        if callable(st_thinking):
            st_thinking(slot, r)
    client = ctx.router.client(slot)
    # 停止请求要能打断「本次」流式，而不是等它跑完才在下一个 checkpoint 生效：
    # 干净章最近的 checkpoint 在正文落盘之后，中间还白烧一轮多票审校。
    # 旧 ctx 桩（测试 FakeCtx）无此属性 → 恒 False，行为与改动前一致。
    _abort = (lambda: bool(getattr(ctx, "stopped", False)))
    # C44 连接级流式开关：连接 dict 带 "stream": False 的模型（如不支持流式的
    # stealth 系）走 chat() 非流式一次性返回——整段作为单 chunk 供给控制台。
    if not getattr(client, "stream_enabled", True):
        text = clean_llm_output(client.chat(prompt, phase=phase))
        ctx.stream_chunk(text)
        _record_call(ctx, phase, slot, client, prompt)
        # 非流式无法中途打断：返回后再按停止标记收口（与流式 abort 语义对齐）
        if _abort():
            raise PipelineStopped()
        return text
    text = clean_llm_output(client.chat_stream(
        prompt, on_chunk=on_chunk, on_reasoning=on_reasoning, phase=phase,
        abort=_abort))
    _record_call(ctx, phase, slot, client, prompt)
    if getattr(client, "last_aborted", False):
        raise PipelineStopped()
    return text


# ---- 章会话辅助（v0.19）：同章阶段共享 system 前缀与正文历史；关闭时回退单轮 ----

def _session_usable(session) -> bool:
    return session is not None and getattr(session, "enabled", False)


def _save_session_checkpoint(ctx, session, where: str = "") -> None:
    """W-3 章内里程碑落盘（append-only，只写新行）。

    改造前整章只在定稿后 save 一次 ⇒ 崩在章中＝整卷栈停在上一章末尾，
    下一章起的全部历史都要重打；现在崩点最多回退到一个里程碑，续跑时
    open_chapter 的同章重入会把本章半截尝试截掉（不留双份正文）。"""
    if not (_session_usable(session) and hasattr(session, "save")):
        return
    try:
        session.save()
    except Exception as e:  # noqa: BLE001
        ctx.log("warn", f"卷会话消息栈落盘失败（不阻断{'·' + where if where else ''}）：{e}")


def _session_seed(session, prose_text: str):
    """会话栈尚无正文（断点续跑等场景）时先播种，保证历史前缀完整。"""
    if _session_usable(session) and session.turn_count() == 0 and prose_text:
        session.restart_with_prose(prose_text)
    return session


def _review_round_cap(gates_cfg: dict) -> int:
    """审校修复环轮数上限（N-06）：出厂 3，配置真实生效，地板 1。

    旧实现出厂 1 + 读取点地板 max(...,3)，配置任何 <3 的值都被永久吃掉；
    现出厂改 3、地板改 1——缺省行为不变（3），配置 1 ⇒ 上限 1。"""
    try:
        return max(1, int((gates_cfg or {}).get("review_max_rounds", 3)))
    except (TypeError, ValueError):
        return 3


def _split_merged_summary(raw: str) -> tuple:
    """A11 合并摘要解析：按【章摘要】/【全局摘要】标记切分。章摘要取标记间的
    第一个非空行；任一节缺失/顺序颠倒返回空串（调用方回退旧路径或沿用旧值）。"""
    text = (raw or "").strip()
    m_ch = text.find("【章摘要】")
    m_g = text.find("【全局摘要】")
    if m_ch == -1 or m_g == -1 or m_g < m_ch:
        return "", ""
    ch_lines = [ln.strip() for ln in
                text[m_ch + len("【章摘要】"):m_g].strip().splitlines() if ln.strip()]
    ch = ch_lines[0] if ch_lines else ""
    g = text[m_g + len("【全局摘要】"):].strip()
    return ch, g


def _merge_context_delta(existing: str, patch: dict) -> str | None:
    """A10 上下文增量合并（纯函数）：context_adds 追加去重、context_updates 按
    match 片段定位整行替换（首行标题不参与）；无增量字段返回 None（调用方回退
    旧版 context 全量替换路径）。既有行一律不丢。"""
    adds = [str(x).strip() for x in (patch.get("context_adds") or []) if str(x).strip()]
    updates = [u for u in (patch.get("context_updates") or [])
               if isinstance(u, dict) and str(u.get("match") or "").strip()
               and str(u.get("new_line") or "").strip()]
    if not adds and not updates:
        return None
    lines = (existing or "").splitlines()
    n_upd = 0
    for u in updates:
        match = str(u.get("match")).strip()
        for i, ln in enumerate(lines):
            if i > 0 and match in ln:
                lines[i] = str(u.get("new_line")).strip()
                n_upd += 1
                break
    n_add = 0
    for add in adds:
        if add not in lines:
            lines.append(add)
            n_add += 1
    return "\n".join(lines).rstrip("\n") + "\n"


def _review_fast_path_eligible(gates: dict, remaining: int, v2: dict) -> bool:
    """PASS 快速道判据（纯函数，A6 生效断言的单测面）：首票全维 pass 且零阻塞、
    非空转票、副本票余量 ≥2 → 免投副本票。gates.review_pass_fast 缺省开（产品）；
    bench 侧 _mk_cfg 曾显式关（--fast-path 才开），v16 stack gates 显式 true。"""
    return (bool((gates or {}).get("review_pass_fast", True))
            and remaining >= 2
            and not v2.get("unstructured")          # 空转票不是 PASS，别借快速道把审校关掉
            and v2.get("verdict") in ("PASS", "PASS_WITH_NOTES")
            and not (v2.get("summary") or {}).get("fail")
            and not v2.get("blocking"))


def _session_ask(ctx, session, slot: str, prompt: str, label: str = "", *,
                 phase: str = "", temperature=None, stream=True):
    """章会话追加轮调用：镜像 _stream 的槽位路由/阶段标签/流式回显/中止语义。"""
    if label:
        ctx.stream_stage(label)
    resolved = genre_presets.stage_slot(_preset_id(getattr(ctx, "proj", "")), phase) or slot
    client = ctx.router.client(resolved)
    _abort = (lambda: bool(getattr(ctx, "stopped", False)))
    text = session.ask(
        prompt,
        client=client,
        on_chunk=ctx.stream_chunk if stream else None,
        on_reasoning=ctx.stream_reasoning,
        phase=phase, temperature=temperature, abort=_abort,
        postprocess=clean_llm_output)
    _record_call(ctx, phase, resolved, client, prompt)
    if getattr(client, "last_aborted", False):
        raise PipelineStopped()
    return text


# ============ 相位旗标与 span 改写器（v0.20 成本战役 E1.1/O2/E4.1）============

def _phase_param(ctx, phase: str, key: str, default=None):
    """读相位旗标（router.stage_params[phase][key]）——预设旗标经 presets.stage_params
    校验透传，内置机械相位表不设旗标。router 无该相位/键时返回 default。"""
    sp = getattr(getattr(ctx, "router", None), "stage_params", None) or {}
    return (sp.get(phase) or {}).get(key, default)


_MISSING = object()


@_contextmanager
def _stage_param_override(ctx, phase: str, **kv):
    """临时覆盖 router.stage_params[phase] 的若干键（退出恢复原值）。

    用途：调整四的紧凑票回退重投（max_tokens 1400）。router 的 stage_params 是
    与全部客户端共享的同一 dict——原位改键客户端立即看到；仅在单线程窗口内使用
    （副本票并发开始前），退出时逐键恢复。"""
    sp = getattr(getattr(ctx, "router", None), "stage_params", None)
    if not isinstance(sp, dict) or not kv:
        yield
        return
    layer = dict(sp.get(phase) or {})
    saved = {k: layer.get(k, _MISSING) for k in kv}
    layer.update(kv)
    sp[phase] = layer
    try:
        yield
    finally:
        restored = dict(sp.get(phase) or {})
        for k, v in saved.items():
            if v is _MISSING:
                restored.pop(k, None)
            else:
                restored[k] = v
        sp[phase] = restored


def _chap_cm(ctx) -> bool:
    """v14：corpus_mode 生效条件——corpus_head 与 head_rebuild 同时开启（语料库在
    系统里是引用行的前提）。任一未开则章头保持原字节。"""
    w = ((getattr(ctx, "cfg", None) or {}).get("writing", {}) or {})
    return bool(w.get("corpus_head", False)) and bool(w.get("head_rebuild", False))


def _chap_header(ctx, proj: str, num: int, volume_mode: bool = False) -> str:
    """chapter_header 的 ctx 感知封装：corpus_head+head_rebuild 时章头退化为
    引用行版（corpus_mode），否则逐字节走原路径。"""
    return chapter_header(proj, num, volume_mode=volume_mode, corpus_mode=_chap_cm(ctx))


def _pace_seconds(cfgw: dict, boundary: str = "", default_seconds: int = 0) -> int:
    """节拍时长解析（纯函数）：pace_boundaries[boundary] ＞ session_pace_seconds ＞ default。"""
    seconds = default_seconds
    g = (cfgw or {}).get("session_pace_seconds")
    if g is not None:
        try:
            seconds = int(g)
        except (TypeError, ValueError):
            pass
    if boundary:
        b = ((cfgw or {}).get("pace_boundaries") or {}).get(boundary)
        if b is not None:
            try:
                seconds = int(b)
            except (TypeError, ValueError):
                pass
    return max(0, seconds)


def _pace_after_long_call(ctx, session, default_seconds: int = 0,
                          boundary: str = "") -> None:
    """S5/调整二：长生成后的注册窗口节拍——给服务端缓存单元注册留时间。

    时长取 `_pace_seconds`（边界细粒度＞全局＞缺省）。缺省全空＝0（关闭），
    既有配置行为不变；仅会话启用时生效；休眠可被 ctx.stopped 打断。
    """
    try:
        cfgw = (ctx.cfg.get("writing", {}) or {})
    except AttributeError:
        cfgw = {}
    seconds = _pace_seconds(cfgw, boundary, default_seconds)
    if seconds <= 0 or not _session_usable(session):
        return
    import time as _time
    _end = _time.monotonic() + seconds
    while _time.monotonic() < _end:
        if bool(getattr(ctx, "stopped", False)):
            return
        _time.sleep(0.5)


def _merge_audit_effort_low(stage_params) -> bool:
    """调整三（writing.audit_effort_low）：canon_audit 层原位合并 reasoning_effort=low。

    客户端与 router 共享同一 stage_params dict——原位改键当章即生效；pro 终审
    自建显式档位（canon_audit_review）不受影响。已 low 则幂等返回 False；
    thinking 未显式配置时补 enabled（effort 仅思考模式生效，W-7）。"""
    if not isinstance(stage_params, dict):
        return False
    if (stage_params.get("canon_audit") or {}).get("reasoning_effort") == "low":
        return False
    layer = dict(stage_params.get("canon_audit") or {})
    layer.setdefault("thinking", "enabled")
    layer["reasoning_effort"] = "low"
    stage_params["canon_audit"] = layer
    return True


def _apply_volume_effort(ctx, proj: str, num: int) -> None:
    """调整三：卷内 reasoning_effort 统一（writing.volume_effort，缺省空=关闭）。

    - 设了档位 → 写入三个会话槽位客户端的实例 effort（最弱层：显式实参/预设
      stage_params 仍可按相位覆盖——机械相位的显式降档不受影响）；
    - 档位与卷号钉进 pipeline_state：同卷内改档 → 拒绝并沿用钉住值（Think Max
      的 system 前端注入会打死冻结头，卷界才允许切换）；
    - 关闭（空串）时零动作——请求体与改造前逐字节一致。
    """
    try:
        effort = str(((ctx.cfg or {}).get("writing", {}) or {})
                     .get("volume_effort", "") or "").strip().lower()
    except AttributeError:
        effort = ""
    if effort not in ("low", "high", "max"):
        if effort:
            ctx.log("warn", f"volume_effort={effort!r} 非法（仅 low/high/max），忽略")
        return
    volume = 0
    try:
        from .volume_session import resolve_volume_number
        volume = resolve_volume_number(proj, num)
    except Exception:  # noqa: BLE001
        pass
    try:
        state = st.load_state(proj)
        pinned = str(state.get("volume_effort", "") or "")
        pinned_vol = int(state.get("volume_effort_vol", 0) or 0)
        if pinned and pinned_vol == volume and pinned != effort:
            ctx.log("warn", f"卷 {volume} effort 已钉住 {pinned}，拒绝中途改为 {effort}"
                            f"（卷内统一纪律，卷界才可切换）")
            effort = pinned
        for slot in (SLOT_WRITING, SLOT_REVIEW, SLOT_HELPER):
            try:
                ctx.router.client(slot).reasoning_effort = effort
            except Exception:  # noqa: BLE001
                continue
        if pinned != effort or pinned_vol != volume:
            state["volume_effort"] = effort
            state["volume_effort_vol"] = volume
            st.save_state(proj, state)
        ctx.log("info", f"第 {num} 章 卷 effort 统一为 {effort}（volume_effort，卷 {volume}）")
    except Exception as e:  # noqa: BLE001
        ctx.log("warn", f"volume_effort 应用失败（不阻断）：{e}")


# ============ S4 指令库前置（成本优化方案 v3 §3/S4；仅卷会话模式触达）============

# S4-c：追踪卷会话轮的冗余节引用行——{character_state}/{foreshadow_table}/
# {timeline}/{old_context}/{worldbook} 五节与本章开幕轮/会话历史逐字重复，
# 卷会话模式下替换为本行；{roster}（花名册）是追踪的功能性输入，保留。
TRACKING_SESSION_REF = "（角色状态/伏笔/时间线以本章开幕轮共享上下文为准，本步输出其增量更新）"


def _volume_prose_opening_values(*, num: int, word_target: int, next_brief: str,
                                 user_guidance: str, user_ideas: str,
                                 used_setpieces: str, craft_block: str,
                                 author_note: str, tic_blacklist: str) -> str:
    """S4-a：卷会话开幕轮的「本章动态值」段。

    PROSE 指令体已模板化冻结进卷会话 system（volume_session.volume_system_text），
    开幕轮只携带 chapter_header（volume_mode，S4-b）+ 逐章动态值 + 一行指令库
    执行指针。条目名与 prose_instruction_library 的引用行逐名对应——指令库说
    「以开幕轮给定的 X 为准」，这里就提供 X；静态部分一字不重复（重复即烧 miss）。
    """
    return "\n".join([
        "## 本章动态值（逐章变化；写作指令与固定红线见系统「写作指令库」，不在此重复）",
        f"- 本章章号：第 {num} 章",
        f"- 字数目标：{word_target} 字",
        f"- 下一章预告：{next_brief}",
        f"- 用户补充指导：{user_guidance}",
        f"- 用户创作想法：{user_ideas}",
        f"- 名场面不复用清单：{used_setpieces}",
        f"- 本章工艺路线：{craft_block}",
        f"- 作者按：{author_note}",
        "- 口头禅黑名单：",
        tic_blacklist,
        "",
        "按写作指令库执行本章写作。",
    ])


# ============ A8 开幕轮密度压缩（cost.a8_opening_compress，缺省关；L5-A1）============
#
# 台账背景：S4 已把 PROSE 指令库前置 system（s4_static_freeze/head_rebuild 模式下
# 开幕轮只剩动态值），但在**未开 S4 的会话路径**（章会话缺省路径 / S1 卷会话），
# 开幕轮仍整份重发 PROSE 模板体——其中 {style_discipline}/{regex_block}/
# {worldbook_block} 三个槽位与 system 前缀（全局写作纪律/正则契约全文/世界书·常驻
# 条目）逐字或信息级重复：每章开幕全价 miss 各付一次。A8 把这三个槽位收敛为短
# 引用（S4 冻结做法延伸到开幕轮正文区），并让卷会话开幕的章头跳过与历史逐字重复
# 的三节（最近章节摘要/上一章结尾/上一章开头——S4-b volume_mode 同款语义延伸到
# 未开 S4 的卷会话）。章级动态变量（细纲/状态/时间线/伏笔/动态值）全部保留。
#
# 边界（诚实声明，写入测试与报告）：
# - 台账 -5~8k tok/章 的估计来自 S4 立项时的开幕轮全量口径；S4 落地后其中指令体
#   大头已由 s4_static_freeze 兑现，细纲引用化属 A12 已否证项（近场保留，不再动）
#   ——A8 在不违反 A12、不与 S4 重复的前提下，剩余可去重空间以装配字节实测为准；
# - 只作用会话路径（system 里确实有前缀可引用）；单轮路径无「开幕轮」概念，不动；
# - S4/head_rebuild 模式的开幕轮已是压缩形态，本开关在该模式下无额外效果（no-op）。

# 引用行措辞与 S4 指令库的替身句同款（volume_session._LIBRARY_REPLACEMENTS 先例）
_A8_STYLE_REF = "（全局写作纪律以系统「全局写作纪律」节为准，逐条执行，此处不重复）"
_A8_REGEX_REF = ("（正则约束以系统「正则契约（must 全文 · 违反即硬伤）」节为准，"
                 "逐条执行，此处不重复）")
_A8_WB_REF = ("（世界书事实基准以系统「世界书·常驻条目」节为准；余额/道具/伤势等"
              "流水状态以「上一章结尾」与【角色状态】为准）")


def _a8_compress_enabled(cfg: dict) -> bool:
    """A8 开关读取：cost.a8_opening_compress（缺省 False，独立 A/B 开关）。"""
    return bool(((cfg or {}).get("cost", {}) or {}).get("a8_opening_compress", False))


def _a8_opening_prose_kw(prose_kw: dict) -> dict:
    """A8 生效时的开幕轮 kwargs：三个与 system 前缀重复的指令性槽位 → 短引用。

    纯函数、返回新 dict（不改调用方）；这是装配层字节差的唯一来源，单测直接
    钉住它（off 时调用方根本不进来，prose_kw 原样）。
    """
    return dict(prose_kw,
                style_discipline=_A8_STYLE_REF,
                regex_block=_A8_REGEX_REF,
                worldbook_block=_A8_WB_REF)


def _dyn_directives(ctx, phase: str) -> str:
    """预设旗标 → prompt 尾部动态指令块（E1.2/O2）。

    L1/s1 的 budget forcing 证据：把目标长度显式写进 prompt 能实际改变输出与思考
    长度。未配置任何旗标时返回空串——**基线请求体逐字节不变**（变量隔离纪律，
    对照实验的公共前提）。放尾部是缓存纪律：动态内容永远殿后（shared_prefix 三定律）。
    """
    lines = []
    lb = _phase_param(ctx, phase, "length_budget")
    if lb:
        lines.append(f"- 输出总长硬上限：约 {lb} 字。超出上限即视为任务失败，"
                     "先收束场景再收尾，宁少勿超。")
    tb = _phase_param(ctx, phase, "think_budget")
    if tb:
        lines.append(f"- 思考预算：总思考量控制在约 {tb} tokens 内，按当前证据直接给结论，"
                     "不要反复重推已确定的点。")
    struct = _phase_param(ctx, phase, "output_structure")
    if struct == "scene_card":
        lines.append("- 输出结构：正文之前先输出「本章场景卡」（每场景一行："
                     "地点｜在场人物｜事件推进｜章末钩子归属），场景卡之后空一行直接输出正文；"
                     "场景卡不算正文字数。")
    if not lines:
        return ""
    return "\n\n## 输出预算与结构（预设硬约束，优先级高于常规写法取舍）\n" + "\n".join(lines)


def _use_session(ctx, session, slot: str, phase: str) -> bool:
    """本相位是否走章会话栈（E4.1 的 N2 红线守卫）。

    会话栈的历史前缀属于「栈基座模型」的缓存域：某相位经 stage_params.slot 外迁到
    异构网关（qwen/doubao 等）时，整栈重发=逐 token 全价 miss（缓存按模型索引清零，
    ProjectDiscovery 实测 7% 命中的翻车路径）。此时该相位降级为无栈单发——显式喂
    所需文本（stateless），栈内其余相位不动。"""
    if not _session_usable(session):
        return False
    resolved = genre_presets.stage_slot(_preset_id(getattr(ctx, "proj", "")), phase) or slot
    if resolved == slot:
        return True
    c_ext = ctx.router.client(resolved)
    c_base = ctx.router.client(slot)
    return (c_ext.base_url, c_ext.model) == (c_base.base_url, c_base.model)


def _rewrite_gate_on(ctx) -> bool:
    return bool((((ctx.cfg or {}).get("writing") or {}).get("rewrite_gate", True)))


def _rewrite_tick(ctx):
    """Q2-d：章内改写调用计数（chapter_microcycle 章入口清零）。"""
    ctx._rewrite_used = int(getattr(ctx, "_rewrite_used", 0)) + 1


def _rewrite_budget_exhausted(ctx, phase, num) -> bool:
    w = (ctx.cfg or {}).get("writing", {}) or {}
    cap = max(0, int(w.get("rewrite_budget", 6)))
    used = int(getattr(ctx, "_rewrite_used", 0))
    if used < cap:
        return False
    # 超预算：不再发起新改写——保留原稿（fail-safe），留痕+转人工
    if not getattr(ctx, "_rewrite_budget_logged", False):
        ctx._rewrite_budget_logged = True
        ctx.log("error", f"第 {num} 章改写预算耗尽（{used}/{cap} 发，phase={phase}）——"
                        "后续改写全部保留原稿，已标记转人工")
        try:
            from .volume_session import record_event as _rec
            _rec(ctx.proj, "rewrite_budget_exhausted", ch=int(num or 0),
                 used=used, cap=cap)
        except Exception:  # noqa: BLE001
            pass
        try:
            st.mark_chapter_need_human(ctx.proj, st.load_state(ctx.proj), int(num or 0))
        except Exception:  # noqa: BLE001
            pass
    return True


def _report_accounting_failure(ctx, num, kind, err) -> None:
    """记账相位失败的落账出口（台账异常的唯一写通道 report_anomaly）。

    日志由调用点就地打（N-36 纪律：except 处理器必须自己出声，护栏只看 AST 看得见的
    log 调用）；本函数只负责把异常写进 anomalies + session_events。
    「不阻断」的意思是别打断本章定稿，不是别告诉任何人——09-26 T3-1 与 10-09 深审
    是同一条事故链：49 章长跑里「追踪更新失败（不阻断）」出现 41 次，anomalies 里
    一条记账异常都没有，界面全程显示正常。

    ctx 入参口径（10-14 断链①）：与调用点同源，供后续按项目归属扩展；当前落账仍走
    ledger_view 的 _alert_proj（orchestrator.run 启动时登记），故本函数不读 ctx。
    """
    try:
        from . import ledger_view
        ledger_view.report_anomaly(
            "accounting_call_failed", "error", ch=int(num or 0),
            msg=f"第 {num} 章 {kind}失败：{str(err)[:160]}", phase=str(kind))
    except Exception:  # noqa: BLE001
        # 告警是观测件，绝不反过来打断记账；此处不打 log 以免与调用点重复
        pass


def _accounting_tally(ctx, num, results: dict) -> None:
    """本章记账结算：尝试过的相位全失败 → 标待修 + error 异常，绝不静默定稿。

    results 值口径：True=写成功；False=尝试且失败；None/缺键=本就没尝试
    （相位被关掉或前置条件不满足）。只按「尝试过」的判，否则关掉某个相位＝人人待修。
    """
    attempted = [k for k, v in (results or {}).items() if v is not None]
    if not attempted or any(results.get(k) for k in attempted):
        return
    ctx.log("error", f"第 {num} 章尝试的 {len(attempted)} 个记账相位全部失败"
                    f"（{'、'.join(sorted(attempted))}）——正文已定稿但台账零新增，已标待修")
    try:
        from . import state as st
        st.mark_chapter_need_human(ctx.proj, st.load_state(ctx.proj), int(num or 0))
    except Exception as e:  # noqa: BLE001
        ctx.log("warn", f"第 {num} 章待修标记写入失败：{e}")
    try:
        from . import ledger_view
        ledger_view.report_anomaly(
            "accounting_all_failed", "error", ch=int(num or 0),
            msg=f"第 {num} 章记账相位全部失败：{'、'.join(sorted(attempted))}")
    except Exception:  # noqa: BLE001
        pass


def _rewrite_adopt(ctx, phase, num, prose, rewritten, session=None, t_turn=0):
    """Q2-b：改写净增益闸——GATED_PHASES 与 GROWTH_PHASES 的改写稿过 rewrite_gate 才放行。

    拒收=回退原稿+会话截断（改写轮不留在历史）+留痕（rewrite_rejected 事件）。
    增造型相位（enrich）跳过尺寸预算判据，质量判据照常。
    其余相位 / 空稿 / 零编辑原样透传（各调用方既有守卫语义不变）。"""
    allow_growth = phase in rewrite_gate.GROWTH_PHASES
    if (phase not in rewrite_gate.GATED_PHASES and not allow_growth) \
            or not _rewrite_gate_on(ctx):
        return rewritten
    if not (rewritten or "").strip() or rewritten == prose:
        return rewritten
    ok, reasons = rewrite_gate.gate_rewrite(prose, rewritten, proj=ctx.proj,
                                            allow_growth=allow_growth)
    if ok:
        return rewritten
    if session is not None:
        try:
            session.rollback_to(t_turn)
        except Exception:  # noqa: BLE001
            pass
    try:
        from .volume_session import record_event as _rec
        _rec(ctx.proj, "rewrite_rejected", ch=int(num or 0), phase=phase,
             reason="；".join(reasons)[:200])
    except Exception:  # noqa: BLE001
        pass
    ctx.log("warn", f"第 {num} 章 {phase} 改写稿净增益闸拒收"
                    f"（{'；'.join(reasons)}），保留原稿")
    return prose


def _rewrite_phase(ctx, session, slot: str, phase: str, template: str, kw: dict,
                   *, prose: str, label: str = "", stream: bool = True,
                   temperature=None, strip_static: str = "",
                   strip_replacement: str = "", num: int = 0) -> str:
    """修订类相位统一入口（deslop/trim/enrich/review_fix 四相位共用）。

    strip_static（调整一，instruction_in_head）：静态指令段已在卷级冻结头时，
    会话轮剥掉同段换一行指针——会话/单轮路径不受影响（单轮路径没有冻结头）。
    剥不干净（模板版式变了）出声告警并保留全文——静默重复计价比报错更糟。

    stage_params[phase].output_mode == "span" 时先走 span 路径：
      标注正文 → 模型回 JSON 编辑列表 → apply_spans 合并 → 会话内固化合成轮
      （user=标注稿请求，assistant=合并后全文——历史里"最近一条章正文消息"
      仍指向最新正文，后续相位的 {prose} 历史引用语义不变）；
    span 输出畸形/空/无变化 → 回退全量路径重试一次（E1.1 kill criteria），
    全量路径即改造前的 session/stream 双分支，语义逐字保留。

    返回改写后全文；完全失败返回空串（调用方既有守卫接管）。
    """
    use_sess = _use_session(ctx, session, slot, phase)
    # Q2-b/Q2-d（0.20.4）：净增益闸只作用于毁稿高危相位；预算耗尽即不再发起新改写
    _gated_phase = (phase in rewrite_gate.GATED_PHASES and _rewrite_gate_on(ctx))
    if _gated_phase and _rewrite_budget_exhausted(ctx, phase, num):
        return prose
    if _phase_param(ctx, phase, "output_mode") == "span" and prose.strip():
        from . import span_edit
        t_before = session.turn_count() if use_sess else 0
        _rewrite_tick(ctx)   # Q2-d：span 尝试本身就是一发真实调用
        kw_span = dict(kw)
        kw_span["prose"] = span_edit.annotate(prose)
        try:
            if use_sess:
                req = prompts.session_turn_text(template, prose_sentinel="").format(**kw_span) \
                    + "\n\n" + span_edit.OUTPUT_CONTRACT
                client = ctx.router.client(
                    genre_presets.stage_slot(_preset_id(ctx.proj), phase) or slot)
                ctx.last_prompt = req
                _snap_prompt(ctx, phase)   # E1：修订相位最终装配 prompt 快照
                raw = clean_llm_output(client.chat_turn(
                    session.snapshot() + [{"role": "user", "content": req}],
                    on_chunk=ctx.stream_chunk, phase=phase,
                    temperature=temperature,
                    abort=(lambda: bool(getattr(ctx, "stopped", False)))))
                if getattr(client, "last_aborted", False):
                    raise PipelineStopped()
                _record_call(ctx, phase, slot, client, req)
            else:
                req = template.format(**kw_span) + "\n\n" + span_edit.OUTPUT_CONTRACT
                ctx.last_prompt = req
                _snap_prompt(ctx, phase)   # E1：修订相位最终装配 prompt 快照
                raw = clean_llm_output(_stream(ctx, slot, req, label=label,
                                               phase=phase))
            spans = span_edit.parse_spans(raw)
            merged = span_edit.apply_spans(prose, spans)
            if merged.strip() and merged != prose:
                if use_sess:
                    session.commit_turn(req, merged)
                try:
                    stats = span_edit.span_stats(prose, spans)
                    ctx.log("info", f"span 修订生效：{stats['ops']}，"
                                    f"点名 {len(stats['paras_touched'])}/{stats['total_paras']} 段")
                except Exception:
                    pass
                span_edit.record_event(ctx.proj, phase, "merged")
                return _rewrite_adopt(ctx, phase, num, prose, merged,
                                      session=session, t_turn=t_before)
            if merged == prose:
                span_edit.record_event(ctx.proj, phase, "zero_edit")
                return prose   # 模型认为无需改动：零编辑是合法结论，不算失败
            span_edit.record_event(ctx.proj, phase, "fallback", "empty_merge")
            ctx.log("warn", "span 合并结果为空，回退全量模式重试")
        except PipelineStopped:
            raise
        except Exception as e:  # noqa: BLE001
            if use_sess:
                session.rollback_to(t_before)   # span 尝试未固化，栈保持原状
            span_edit.record_event(ctx.proj, phase, "fallback", str(e))
            ctx.log("warn", f"span 输出无效（{e}），回退全量模式重试")
    # —— 全量路径（改造前原语义）——
    _rewrite_tick(ctx)   # Q2-d：全量改写一发
    prompt = template.format(**kw)
    ctx.last_prompt = prompt
    _snap_prompt(ctx, phase)   # E1：修订相位最终装配 prompt 快照（会话路径随后被 turn_text 覆盖）
    if use_sess:
        _session_seed(session, prose)
        turn_text = prompts.session_turn_text(template).format(**kw)
        if strip_static:
            if strip_static in turn_text:
                turn_text = turn_text.replace(
                    strip_static, strip_replacement or "（本段规则见系统卷级冻结指令，不重复）", 1)
            else:
                ctx.log("warn", f"{label or phase} 会话轮未匹配到静态指令段（模板变了？），本轮保留全文指令")
        ctx.last_prompt = turn_text
        _snap_prompt(ctx, phase)   # E1：会话轮为最终装配形态（最新一份）
        t_full = session.turn_count()
        out = _session_ask(ctx, session, slot, turn_text, label=label,
                           phase=phase, stream=stream, temperature=temperature)
        return _rewrite_adopt(ctx, phase, num, prose, out,
                              session=session, t_turn=t_full)
    out = _stream(ctx, slot, prompt, label=label, phase=phase)
    return _rewrite_adopt(ctx, phase, num, prose, out)


# ============ 阶段①：核心设定 ============

# ---- 调整五：deslop 定点修复（writing.deslop_pinned，缺省关）----
DESLOP_PINNED_MAX_PARAS = 2      # 命中段上限（旧定点档）：超过即回退整章重写
DESLOP_PINNED_MAX_GROW = 0.25    # 替换后全文长度变化上限，超过即回退

# ---- Q2-c（0.20.4）去味卡片制：游蜂修改卡同构 ----
# 卡级验收（三查）：①违规词必须消失（命中 tic 不在新段）②防搬运（新段不得含
# 其他段 ≥16 字原文片段——堆料/复读的卡级形态）③段长带宽（0.3×~2.5×，卡级
# 松界）。坏卡处置：定向返工一次（附违规原文+修法，DOC 爬升制）→ 仍坏则剔除
# 该卡保留原段并留痕（rewrite_card 事件），好卡照常采纳——不再整章全弃。
DESLOP_CARD_MAX_PARAS = 6         # 卡片制命中段上限（writing.deslop_cards，缺省开）
DESLOP_CARD_TRANSPORT_CHARS = 16  # 防搬运窗口：与其他段重复 ≥16 字即判搬运

_PINNED_LINE_RE = re.compile(r"^\s*⟦P(\d{1,4})⟧\s*(.+)$", re.M)


def _findings_para_map(prose: str, findings: list) -> dict:
    """finding（带 start/end 偏移）→ 段号映射（段号口径与 span_edit.annotate 一致：
    非空行按出现顺序从 1 编号）。偏移越界/缺 start 的 finding 忽略。"""
    lines = (prose or "").split("\n")
    starts, off, k, line_para = [], 0, 0, []
    for ln in lines:
        starts.append(off)
        off += len(ln) + 1
        if ln.strip():
            k += 1
        line_para.append(k)
    out = {}
    for f in findings:
        s = getattr(f, "start", None)
        if not isinstance(s, int) or s < 0 or s >= len(prose):
            continue
        lo, hi = 0, len(starts) - 1
        while lo < hi:   # 二分：最后一个 start <= s 的行
            mid = (lo + hi + 1) // 2
            if starts[mid] <= s:
                lo = mid
            else:
                hi = mid - 1
        para = line_para[lo]
        if para:
            out.setdefault(para, []).append(f)
    return out


def _parse_pinned_output(raw: str) -> list:
    """定点修复回复 → span 编辑列表（⟦Pnn⟧ 替换段全文）；同段多行取最后一行"""
    spans = {}
    for m in _PINNED_LINE_RE.finditer(raw or ""):
        spans[int(m.group(1))] = m.group(2).strip()
    return [{"op": "replace", "para": p, "text": t} for p, t in spans.items()]


def _card_violations(span: dict, para_map: dict, para_text: dict) -> list:
    """Q2-c 卡级三查：违规词消失 / 防搬运 / 段长带宽。返回违规原因列表（空=好卡）。"""
    p, new = int(span["para"]), span["text"] or ""
    reasons = []
    for f in para_map.get(p, []):
        tic = str(getattr(f, "text", "") or "").strip()
        if tic and tic in new:
            reasons.append(f"违规词未消失（{tic[:20]}）")
    others = "\n".join(t for k, t in para_text.items() if k != p)
    win = DESLOP_CARD_TRANSPORT_CHARS
    for i in range(max(0, len(new) - win)):
        if new[i:i + win] in others:
            reasons.append(f"搬运他段原文（…{new[i:i + win][:20]}…）")
            break
    orig = para_text.get(p, "")
    if orig and (len(new) < len(orig) * 0.3 or len(new) > len(orig) * 2.5):
        reasons.append(f"段长越带 {len(orig)}→{len(new)}")
    return reasons


def _deslop_pinned_rewrite(ctx, session, prose: str, blocking: list,
                           advisory: list, num: int) -> str:
    """去味改写卡（Q2-c，0.20.4 升级旧定点修复）。

    命中段 ≤上限（卡片制 6 / 旧档 2）时只让模型输出替换段全文。卡级三查
    （_card_violations）逐卡验收：好卡采纳、坏卡定向返工一次（附违规原文+修法，
    DOC 爬升制）、仍坏剔除留痕保留原段——不再整章全弃。全部卡坏/不适定返回 ""
    （调用方回退整章重写），失败轮一律 rollback 不留史。"""
    from . import span_edit
    if not _session_usable(session):
        return ""
    w_cfg = (ctx.cfg or {}).get("writing", {}) or {}
    cards_on = bool(w_cfg.get("deslop_cards", True))
    cap = DESLOP_CARD_MAX_PARAS if cards_on else DESLOP_PINNED_MAX_PARAS
    para_map = _findings_para_map(prose, list(blocking) + list(advisory))
    paras = sorted(para_map)
    if not paras or len(paras) > cap:
        return ""
    para_text, k = {}, 0
    for ln in prose.split("\n"):
        if ln.strip():
            k += 1
            para_text[k] = ln
    findings_lines, para_block = [], []
    for p in paras:
        para_block.append("⟦P%02d⟧ %s" % (p, para_text.get(p, "")))
        for f in para_map[p]:
            findings_lines.append("- [%s] %s（命中：%s）"
                                  % (getattr(f, "level", "?"), getattr(f, "message", ""),
                                     str(getattr(f, "text", ""))[:40]))
    kw = dict(findings="\n".join(findings_lines) or "（见各段行首标记）",
              para_block="\n".join(para_block),
              tic_blacklist=_tic_blacklist(ctx.proj),
              must_block=_must_block(ctx.proj, ctx.cfg))
    req = ("（作用域：仅依据系统设定基准与本会话中的章正文消息执行本步；"
           "本步为定点修复，只处理下方点名的段落。）\n\n" +
           prompts.DESLOP_PINNED_PROMPT.format(**kw))
    t_before = session.turn_count()
    try:
        ctx.last_prompt = req
        _snap_prompt(ctx, PHASE_DESLOP, num)   # E1：定点修复轮最终装配 prompt 快照
        _rewrite_tick(ctx)   # Q2-d：卡轮也是真实改写调用
        raw = _session_ask(ctx, session, SLOT_WRITING, req,
                           label=f"去味定点修复 第{num}章", phase=PHASE_DESLOP, stream=True)
        spans = _parse_pinned_output(raw)
        if not spans:
            span_edit.record_event(ctx.proj, "deslop", "pinned_fallback", "no_spans")
            session.rollback_to(t_before)
            return ""
        # ---- Q2-c 卡级验收：坏卡返工一次 → 仍坏剔除留痕 ----
        bad = {}
        for sp in spans:
            v = _card_violations(sp, para_map, para_text)
            if v:
                bad[int(sp["para"])] = v
        if bad and cards_on:
            # 定向返工（DOC 爬升制第 2 级：附违规原文 + 明确修法）
            rework_lines = []
            for sp in spans:
                p = int(sp["para"])
                if p in bad:
                    rework_lines.append(
                        "⟦P%02d⟧ 原段：%s\n  上一稿（不合格）：%s\n  不合格原因：%s\n"
                        "  修法：保留原段情节与信息，重写本段消除上述问题；"
                        "禁止搬运本章其他段落文字。" % (
                            p, para_text.get(p, ""), sp["text"],
                            "；".join(bad[p])[:120]))
                else:
                    rework_lines.append("⟦P%02d⟧ %s" % (p, para_text.get(p, "")))
            req2 = (req + "\n\n【返工卡】以下段落上一稿不合格，仅重写这些段：\n"
                    + "\n".join(rework_lines))
            _rewrite_tick(ctx)
            raw2 = _session_ask(ctx, session, SLOT_WRITING, req2,
                                label=f"去味卡片返工 第{num}章", phase=PHASE_DESLOP,
                                stream=True)
            spans2 = {int(sp["para"]): sp for sp in _parse_pinned_output(raw2)}
            keep = []
            for sp in spans:
                p = int(sp["para"])
                if p in bad and p in spans2:
                    v2 = _card_violations(spans2[p], para_map, para_text)
                    if not v2:
                        keep.append(spans2[p])   # 返工成功
                        span_edit.record_event(ctx.proj, "deslop", "card_reworked",
                                               f"para={p}")
                        continue
                    span_edit.record_event(
                        ctx.proj, "deslop", "card_dropped",
                        f"para={p} reasons={'；'.join(v2)[:120]}")
                    continue   # 剔除：保留原段
                if p not in bad:
                    keep.append(sp)
            spans = keep
            if not spans:
                span_edit.record_event(ctx.proj, "deslop", "pinned_fallback",
                                       "all_cards_bad")
                session.rollback_to(t_before)
                return ""
        merged = span_edit.apply_spans(prose, spans)
        if not merged.strip() or merged == prose:
            span_edit.record_event(ctx.proj, "deslop", "pinned_fallback", "empty_merge")
            session.rollback_to(t_before)
            return ""
        if abs(len(merged) - len(prose)) > DESLOP_PINNED_MAX_GROW * max(len(prose), 1):
            span_edit.record_event(ctx.proj, "deslop", "pinned_fallback", "grow_over_25pct")
            session.rollback_to(t_before)
            return ""
        session.commit_turn(req, merged)   # 固化合成轮：「最近一条章正文消息」仍指向最新正文
        # Q2-b 补接（2026-10-09 审查）：卡片合并稿同样必须过净增益闸——
        # 拒收回落到 ""，由调用方按既有语义处置（不静默采纳更差的稿）。
        adopted = _rewrite_adopt(ctx, PHASE_DESLOP, num, prose, merged,
                                 session=session, t_turn=t_before)
        if adopted == prose:
            span_edit.record_event(ctx.proj, "deslop", "pinned_fallback", "gate_reject")
            return ""
        span_edit.record_event(ctx.proj, "deslop", "pinned", "paras=%s" % paras)
        return adopted
    except PipelineStopped:
        raise
    except Exception as e:  # noqa: BLE001
        try:
            session.rollback_to(t_before)
        except Exception:  # noqa: BLE001
            pass
        span_edit.record_event(ctx.proj, "deslop", "pinned_fallback", str(e)[:120])
        ctx.log("warn", f"去味定点修复失败（{e}），回退整章重写")
        return ""


def stage_core_setting(ctx) -> str:
    ctx.log("info", "阶段① 生成核心设定…")
    info = project.read_idea_info(ctx.proj)
    if not info["idea"]:
        raise StageError("选题信息缺失（设定/选题信息.md），请先立项")
    ctx.checkpoint()
    prompt = prompts.CORE_SETTING_PROMPT.format(
        project_header=project_header(ctx.proj),
        book_name=os.path.basename(ctx.proj),
        genre=info["genre"] or "（不限）",
        platform=info["platform"],
        idea=info["idea"],
        emotion="（由你根据题材推荐）",
        total_words=info.get("total_words_wan", 0) or 100,
        genre_block=_genre_block(ctx.proj, "core_setting"),
    )
    # 同人禁则（方案 D3）：拆解底册存在时，前期阶段也带着禁则走，不等到世界书阶段
    canon = project.canon_digest(ctx.proj, 800)
    if canon:
        prompt += "\n\n" + canon + "\n（核心设定不得与上述禁则冲突。）"
    # G1 门携带的想法（带想法继续/回退重拟）注入（v1.2 接线）
    g1_carry = ctx.consume_gate_idea()
    if g1_carry:
        prompt += f"\n\n作者对核心设定的想法（务必吸收）：\n{g1_carry}"
    ctx.last_prompt = prompt
    result = _stream(ctx, SLOT_WRITING, prompt, label="核心设定",
                     phase=PHASE_CORE_SETTING)
    if not result:
        raise StageError("核心设定生成失败：模型返回为空")
    # 0.21.0 P2：核心设定 L0 契约检验（缺项告警并打标 DEGRADED，绝不静默放行）
    from . import contracts as _contracts
    _c_chk = _contracts.validate_core_setting(result)
    if not _c_chk["ok"]:
        ctx.log("warn", f"核心设定契约 DEGRADED：缺项 {'；'.join(_c_chk['missing'])}")
    path = os.path.join(ctx.proj, "设定", "题材定位.md")
    project.write_file(path, result)
    ctx.log("ok", f"核心设定已生成 → 设定/题材定位.md（契约={_c_chk['status']}）")
    return result


# ============ 阶段②：全书大纲 ============

def stage_volume_outline(ctx, total_words_wan: int = 0) -> str:
    ctx.log("info", "阶段② 生成全书大纲…")
    core_setting = project.read_file(os.path.join(ctx.proj, "设定", "题材定位.md"))
    if not core_setting:
        raise StageError("缺少核心设定（设定/题材定位.md）")
    # 设定截断：max 思考下输入过长 + 推理会把输出预算吃光，超长设定只取关键前半段
    core_setting = core_setting[:4000]
    if not total_words_wan:
        total_words_wan = project.read_idea_info(ctx.proj).get("total_words_wan", 0) or 100
    chapter_words = ctx.cfg.get("writing", {}).get("chapter_word_target", 3000)
    ctx.checkpoint()
    prompt = prompts.VOLUME_OUTLINE_PROMPT.format(
        project_header=project_header(ctx.proj),
        core_setting=core_setting,
        total_words=total_words_wan,
        chapter_words=chapter_words,
        genre_block=_genre_block(ctx.proj, "outline"),
    )
    # 同人禁则（方案 D3）：大纲剧情不得与禁则冲突，并按单元安排原作专名出场
    canon_o = project.canon_digest(ctx.proj, 800)
    if canon_o:
        prompt += "\n\n" + canon_o + "\n（大纲剧情不得与禁则冲突，并按单元安排原作专名出场。）"
    ctx.last_prompt = prompt
    # L1-18：G1「带想法继续」的想法注入大纲阶段（兑现门语义：想法跟着下一阶段走）
    outline_carry = ctx.consume_gate_idea()
    if outline_carry:
        prompt += "\n\n作者对全书大纲的想法（务必吸收）：\n\n" + outline_carry
    result = _stream(ctx, SLOT_WRITING, prompt, label="全书大纲",
                     phase=PHASE_VOLUME_OUTLINE)
    if not result:
        raise StageError("全书大纲生成失败：模型返回为空")
    # 0.21.0 P2：全书大纲 L0 契约检验（数学对账 ±5% + 卷契约字段）
    from . import contracts as _contracts
    _o_chk = _contracts.validate_volume_outline(result, total_words_wan, chapter_words)
    if not _o_chk["ok"]:
        ctx.log("warn", f"全书大纲契约 DEGRADED：{'；'.join(_o_chk['missing'])}")
    project.write_file(os.path.join(ctx.proj, "大纲", "大纲.md"), result)
    ctx.log("ok", f"全书大纲已生成（按 {total_words_wan} 万字规划，契约={_o_chk['status']}）")
    return result


def stage_worldbook_gen(ctx) -> str:
    """阶段②.5 世界书首版（自动档）：核心设定+大纲 → 四节登记表。

    仅在 设定/世界书.md 缺失/为空时由 orchestrator 调用；失败不阻断流水线
    （共写/手动路径仍可后续建书）。
    """
    ctx.log("info", "阶段②.5 生成世界书首版…")
    proj = ctx.proj
    core_setting = project.read_file(os.path.join(proj, "设定", "题材定位.md"))[:2500]
    outline = project.read_file(os.path.join(proj, "大纲", "大纲.md"))[:3000]
    if not core_setting.strip() and not outline.strip():
        ctx.log("warn", "核心设定与大纲均为空，跳过世界书首版生成")
        return ""
    try:
        ctx.checkpoint()
        prompt = prompts.WORLDBOOK_GEN_PROMPT.format(
            core_setting=core_setting or "（未提供）",
            outline=outline or "（未提供）",
            genre_block=_genre_block(proj, "worldbook"),
        )
        ctx.last_prompt = prompt
        result = _stream(ctx, SLOT_HELPER, prompt, label="世界书首版",
                         phase=PHASE_WORLDBOOK)
        doc = (result or "").strip()
        if not doc:
            ctx.log("warn", "世界书首版生成失败：模型返回为空（不阻断）")
            return ""
        # 正则段独立落盘（与共写确认路径同口径）：否则自动档书 regex_rules 恒空
        doc, regex_part = project.split_worldbook_product(doc)
        if not doc.startswith("#"):
            doc = "## 世界书\n\n" + doc
        project.write_file(os.path.join(proj, project.WORLDBOOK_PATH), doc + "\n")
        regex_path = os.path.join(proj, project.REGEX_PATH)
        if regex_part and not (project.read_file(regex_path) or "").strip():
            project.write_file(regex_path, regex_part + "\n")
        ctx.log("ok", "世界书首版已生成（可在设定目录人工修订，反哺会持续追加登记）")
        return doc
    except PipelineStopped:
        raise
    except Exception as e:  # noqa: BLE001
        ctx.log("warn", f"世界书首版生成失败（不阻断）：{e}")
        return ""


# ============ 阶段③：章节细纲（分块 + 断点续传）============

def stage_chapter_outlines(ctx, start: int, end: int) -> list:
    """生成 [start, end] 章细纲，返回 [(num, title, content)]；已有细纲的章节跳过

    整批失败时拆半递归重试，单章仍失败则记录日志跳过（不阻断后续章）。
    """
    chapter_words = ctx.cfg.get("writing", {}).get("chapter_word_target", 3000)
    existing = {n for n, _ in project.list_outlines(ctx.proj)}
    todo = [n for n in range(start, end + 1) if n not in existing]
    if not todo:
        return []
    start, end = todo[0], todo[-1]
    ctx.log("info", f"阶段③ 生成第 {start}-{end} 章细纲…")

    wb_block, rg_block, wb_meta = _worldbook_regex_blocks(ctx, start)
    _record_worldbook(ctx, PHASE_OUTLINE, wb_meta)

    core_setting = project.read_file(os.path.join(ctx.proj, "设定", "题材定位.md"))
    if not core_setting:
        parts = []
        for sub in ["关系.md", "题材定位.md"]:
            c = project.read_file(os.path.join(ctx.proj, "设定", sub))
            if c:
                parts.append(c)
        core_setting = "\n\n".join(parts)[:3000] or "（未提供）"
    volume_outline = project.read_file(os.path.join(ctx.proj, "大纲", "大纲.md"))[:4000] or "（未提供）"
    if not volume_outline.strip() or volume_outline == "（未提供）":
        raise StageError("缺少全书大纲（大纲/大纲.md）")

    nearby = []
    for n, p in project.list_outlines(ctx.proj):
        if start - 2 <= n <= end + 2:
            nearby.append(project.read_file(p)[:800])
    nearby_text = "\n\n".join(nearby) if nearby else "（无相邻细纲）"

    # 场景承接锚点：上一章「实际写出来的结尾」（细纲只看摘要会丢章末钩子，导致剧情断裂）
    # 统一锚定：取小于批首章的最近存在章（非线性安全——补写中间单元时不再误报第一章）
    prev_ending_text, _style = prev_chapter_pack(ctx.proj, start, tail=500)
    previous_ending = prev_ending_text or "（本章为第一章，无上一章结尾）"
    # 待回收伏笔（细纲层排期，防"回收：未定"无限堆积）
    foreshadows = memory.unfished_foreshadows(ctx.proj) or "（暂无待回收伏笔）"

    outlines = _generate_outline_batch(ctx, todo, chapter_words,
                                       core_setting, volume_outline, nearby_text,
                                       previous_ending, foreshadows,
                                       wb_block, rg_block,
                                       carry_idea=ctx.consume_gate_idea())
    saved = []
    for num, title, content in outlines:
        if num in existing:
            continue
        project.write_file(project.get_outline_path(ctx.proj, num), content)
        saved.append((num, title, content))
    if not saved:
        raise StageError("细纲生成失败：批次全部失败（详见日志）")
    ctx.log("ok", f"细纲已生成 {len(saved)} 章：{[s[0] for s in saved]}")
    # C14/卡2-T3 伏笔到期引擎：细纲批后独立校验（fail-open）——每条超期伏笔必须在本
    # 批某章「伏笔推进」段出现「回收」或「改期：新窗口+理由」，否则 warn + 事件告警。
    # 定位是证据供给（fail候选交审校终裁），不是独立裁决者：只出声、绝不阻断批次返回；
    # 伏笔表缺失/无超期 → 恒空（旧书字节不变）。
    if saved:
        try:
            from .l0_checks import foreshadow_findings as _foreshadow_findings
            _fs = _foreshadow_findings(ctx.proj, saved, saved[0][0])
            if _fs:
                for _f in _fs:
                    ctx.log("warn", "伏笔到期 L0（细纲批）：%s" % _f["text"])
                try:
                    from .volume_session import record_event as _rec
                    _rec(ctx.proj, "foreshadow_overdue", ch=int(saved[0][0]),
                         count=len(_fs),
                         names="、".join(str(_f.get("quote") or "")[:20] for _f in _fs[:5]))
                except Exception as _re:  # noqa: BLE001
                    ctx.log("warn", f"第 {num} 章 记录 runaway_repeat 事件失败：{_re}")
        except Exception as _e:  # noqa: BLE001
            ctx.log("warn", f"伏笔到期 L0 校验失败（fail-open，不阻断）：{_e}")
    return saved


def _carry_block(proj: str, num: int) -> str:
    """Q4-a/Q4-d（0.20.4）：承接义务块——上一章钩型+内容+应答义务+钩型轮换。

    数据源=追踪/钩子账本.json（缺账本/首章 → 空串，fail-open）。三测 S2 实证：
    上一章钩子被本章应答率 1/6、钩型 5/7 同型——账本早有数据，缺的就是这条
    注入回路（计划 §一 P1-4）。"""
    from .history_compaction import _read_hook_rows
    rows = [r for r in _read_hook_rows(proj)
            if isinstance(r, dict) and r.get("position", "章尾") == "章尾"]
    by_num = {}
    for r in rows:
        try:
            by_num[int(r.get("num") or 0)] = r
        except (TypeError, ValueError):
            continue
    parts = []
    prev = by_num.get(num - 1) if num > 1 else None
    if prev:
        htype = str(prev.get("type") or prev.get("hook_type") or "").strip()
        summary = str(prev.get("summary") or prev.get("hook") or "").strip()[:100]
        parts.append(
            "\n【承接义务】上一章章末钩型：「%s」；钩子内容：%s。\n"
            "本章前三分之一必须兑现或实质推进该钩子（正面回应/反转/代价落地均可）；"
            "禁止在章首复述上一章情节。" % (htype or "（未登记）",
                                            summary or "（见上一章结尾）"))
    ty1 = str((by_num.get(num - 1) or {}).get("type") or "").strip()
    ty2 = str((by_num.get(num - 2) or {}).get("type") or "").strip()
    if ty1 and ty1 == ty2:
        parts.append(f"\n【钩型轮换】上两章钩型均为「{ty1}」——本章章末钩子必须换型"
                     "（七型词表任选其异）。")
    return "".join(parts)


def _beat_budget_block(outline: str, chapter_words: int) -> str:
    """Q2-a（0.20.4）：拍段字数预算块——细纲 N 拍 → 每拍约 W/N 字均衡展开。

    AgentWrite/Scene-Beats 思想：字数达标从「写后补救」前移到「写前预算」。
    细纲无拍段（无 `- ` 行）→ 空串（fail-open，装配字节不变）。"""
    n = len([ln for ln in (outline or "").splitlines()
             if ln.strip().startswith("-")])
    if n < 2 or not chapter_words:
        return ""
    per = max(120, chapter_words // n)
    return (f"\n【拍段字数预算】本章目标约 {chapter_words} 字；细纲共 {n} 拍，"
            f"每拍约 {per} 字均衡展开——禁止前松后凑，禁止末拍堆对话凑字。")


def _pick_opening_beat(outline: str) -> str:
    """0.21.0：从细纲挑真实开篇首拍，绝不误抓「- 头部时间戳：本案第X日」。"""
    lines = [ln.strip() for ln in (outline or "").splitlines() if ln.strip().startswith("-")]
    for key in ("章首钩子", "起因", "推进节点", "核心事件"):
        for ln in lines:
            if key in ln[:10]:
                val = ln.split("：", 1)[-1].split(":", 1)[-1].strip()
                if val and not val.startswith(("无", "（无")):
                    return val[:200]
    skip = ("头部时间戳", "字数目标", "阶段位置", "章节定位", "预算合计", "时间锚点")
    for ln in lines:
        if not any(k in ln[:10] for k in skip):
            return ln[:200]
    return ""


def _opening_identity_brief(proj: str, outline: str) -> str:
    """0.21.0：给可选章首择优补齐主角身份与冻结边界（防性别反转/空间穿模）。"""
    parts = []
    core = project.read_file(os.path.join(proj, "设定", "题材定位.md")) if proj else ""
    m = re.search(r"##\s*主角设定(.*?)(?=\n##\s|\Z)", core, re.S)
    if m:
        parts.append("主角设定：" + "；".join(
            ln.strip().lstrip("-* ").strip() for ln in m.group(1).splitlines()[:4] if ln.strip()))
    mf = re.search(r"-\s*(?:核心硬事实冻结表|法证级细节冻结表|本章禁区|本章禁止提前释放)[：:]?(.*?)(?=\n####|\n-\s*[^\s|]+?[：:]|\Z)",
                   outline or "", re.S)
    if mf:
        parts.append("本章冻结/禁区：" + mf.group(1).strip()[:240])
    return "\n".join(parts)[:450]


def _opening_bestof_block(ctx, proj, num, outline, n_open):
    """Q4-e（0.20.4；0.21.0 修复后默认关闭，手动开 n_open>=2 时走安全模板）：
    - 修正 _first_beat：优先取章首钩子/起因/核心事件，不再误抓「头部时间戳」；
    - 注入主角身份与冻结边界，杜绝 13 章男主变「她」与首段空间穿模；
    - 目标 60-160 字自然开篇（禁止 300-500 字剧透大段与「本案/主线第X日」元词）；
    - 去掉「必须原样不得改写」硬锁，允许正文衔接微调。"""
    if n_open < 2:
        return ""
    try:
        _ptail = (memory.prev_chapter_pack(proj, num)[0] or "")[-300:]
        _first_beat = _pick_opening_beat(outline)
        _id_brief = _opening_identity_brief(proj, outline)
        _oc = []
        for _i in range(n_open):
            _rewrite_tick(ctx)
            _oprompt = ("你是网文写手。只写本章正文开头的自然起笔（60-160 字，可分 1-2 小段），"
                        "直接输出正文——不要标题、不要解释、不要剧透本章结果。\n"
                        "要求：切入具体场景与动作，与上一章物理现场衔接；禁止天气开场、"
                        "禁止回顾上一章、禁止「本案第X日/主线第X日」元标记、禁止「不是…而是…」。\n"
                        f"{_id_brief}\n"
                        f"上一章结尾：{_ptail or '（本书第一章）'}\n"
                        f"本章开篇线索：{_first_beat or (outline or '')[:160]}")
            _raw = clean_llm_output(_stream(
                ctx, SLOT_WRITING, _oprompt,
                label=f"章首候选{_i + 1} 第{num}章", phase="opening"))
            if _raw.strip():
                _oc.append(_raw.strip()[:260])
        if not _oc:
            return ""
        _best = _oc[opening_score.best_of(_oc, _ptail)]
        ctx.log("ok", f"第 {num} 章 章首择优：{len(_oc)} 候选 → 选"
                      f" {opening_score.score(_best, _ptail)} 分")
        return ("\n【参考章首】以下开头可作为本章起笔（如与冻结事实或人物性别冲突，以设定与细纲为准微调）：\n"
                + _best + "\n")
    except PipelineStopped:
        raise
    except Exception as _e:  # noqa: BLE001
        ctx.log("warn", f"第 {num} 章 章首择优失败（跳过，直入正文相位）：{_e}")
        return ""


def _enrich_para_rewrite(ctx, session, prose: str, gap: int, num: int,
                         chapter_words: int) -> str:
    """Q2-a（0.20.4）：段落级扩写——废除「整章不足→整章重写」的行业不存在形态。

    定位最单薄段落（叙事段按长度升序取前 K 段），卡式调用逐段增厚（情节不变
    约束），卡级验收（防搬运/段长带宽/总增益）。失败返回 ""（调用方跳出扩写环，
    字数不足走既有「降级建议」路径——绝不回退整章重写）。"""
    if not _session_usable(session) or gap < 150:
        return ""
    from . import span_edit
    # 段号一律走 span_edit 的编号空间（非空行从 1 连续），不能用 split 的行号：
    # apply_spans 按段号解释 para，行号口径会把本段的增厚稿写到别的段上。
    all_paras = span_edit.numbered_paras(prose)
    paras = [(n, ln) for n, ln in all_paras
             if not ln.lstrip().startswith("#")
             and not ln.lstrip().startswith("⟦")]
    if not paras:
        return ""
    k = max(1, min(3, int(gap // 350) or 1))
    thin = sorted(paras, key=lambda t: len(t[1]))[:k]
    per_para = max(200, gap // max(len(thin), 1))
    para_block = "\n".join("⟦P%02d⟧ %s" % (p, ln) for p, ln in thin)
    kw = dict(chapter_num=num, actual=project.count_chars(prose),
              target=chapter_words, gap=gap, per_para=per_para,
              para_block=para_block,
              project_header=project_header(ctx.proj),
              chapter_header=_chap_header(ctx, ctx.proj, num))
    req = ("（作用域：仅依据系统设定基准与本会话中的章正文消息执行本步；"
           "本步为段落级增厚，只处理下方点名的段落。）\n\n" +
           prompts.ENRICH_PARA_PROMPT.format(**kw))
    t_before = session.turn_count()
    try:
        ctx.last_prompt = req
        _snap_prompt(ctx, PHASE_ENRICH, num)
        _rewrite_tick(ctx)
        raw = _session_ask(ctx, session, SLOT_WRITING, req,
                           label=f"段落级扩写 第{num}章", phase=PHASE_ENRICH,
                           stream=True)
        spans = _parse_pinned_output(raw)
        if not spans:
            session.rollback_to(t_before)
            return ""
        keep, added = [], 0
        others = "\n".join(ln for ln in prose.split("\n"))
        for sp in spans:
            p, new = int(sp["para"]), sp["text"] or ""
            orig = next((ln for q, ln in thin if q == p), "")
            if not orig:
                continue
            win = DESLOP_CARD_TRANSPORT_CHARS
            others_wo = "\n".join(t for q, t in all_paras if q != p)
            transport = any(new[i:i + win] in others_wo
                            for i in range(max(0, len(new) - win)))
            hi = len(orig) + int(per_para * 1.8)
            if transport or len(new) < len(orig) * 0.8 or len(new) > hi:
                span_edit.record_event(ctx.proj, "enrich_para", "card_bad",
                                       f"para={p}")
                continue
            keep.append(sp)
            added += len(new) - len(orig)
            span_edit.record_event(ctx.proj, "enrich_para", "card_ok",
                                   f"para={p} +{len(new) - len(orig)}")
        if not keep or added < gap * 0.35:
            session.rollback_to(t_before)
            span_edit.record_event(ctx.proj, "enrich_para", "gain_short",
                                   f"added={added} gap={gap}")
            return ""
        merged = span_edit.apply_spans(prose, keep)
        if not merged.strip() or merged == prose:
            session.rollback_to(t_before)
            return ""
        session.commit_turn(req, merged)
        # Q2-b 补接（2026-10-09 审查）：增厚稿也要过净增益闸（增造型判据集：
        # 不新增阻断 / 不复读堆料 / 角色在场）。拒收→回落到 ""，由调用方走
        # 既有「字数不足降级为建议」出口，绝不静默采纳复读堆料的稿。
        adopted = _rewrite_adopt(ctx, PHASE_ENRICH, num, prose, merged,
                                 session=session, t_turn=t_before)
        if adopted == prose:
            span_edit.record_event(ctx.proj, "enrich_para", "gate_rejected",
                                   f"added={added}")
            return ""
        ctx.log("ok", f"第 {num} 章 段落级扩写：{len(keep)} 段增厚 +{added} 字"
                      f"（缺口 {gap}）")
        return adopted
    except PipelineStopped:
        raise
    except Exception as e:  # noqa: BLE001
        try:
            session.rollback_to(t_before)
        except Exception:  # noqa: BLE001
            pass
        span_edit.record_event(ctx.proj, "enrich_para", "error", str(e)[:120])
        return ""


def _generate_outline_batch(ctx, todo: list, chapter_words: int,
                            core_setting: str, volume_outline: str,
                            nearby_text: str, previous_ending: str = "",
                            foreshadows: str = "",
                            wb_block_text: str = "", rg_block_text: str = "",
                            carry_idea: str = "") -> list:
    """一次调用生成一批细纲；解析失败或调用失败 → 拆半递归；单章失败跳过

    todo: 待生成章号列表（有序）。返回 [(num, title, content)]，失败章不在其中。
    carry_idea: 门携带想法由调用方取一次后显式传入——拆半递归每一半都带
    （P2-3 评估修复：原先递归内各自 consume，只有首半批能拿到想法）。
    """
    if not todo:
        return []
    start, end = todo[0], todo[-1]
    ctx.checkpoint()
    # 记忆锚：长篇细纲的主线进度锚点（全局摘要 + 近期章节摘要 + 角色状态），防后段卷细纲漂移
    global_summary = memory.read_global_summary(ctx.proj) or "（全书尚未开始）"
    recent_summaries = _sanitize_chapter_refs(
        memory.read_recent_summaries(ctx.proj, start, n=3)) or "（无更前章节摘要）"
    character_states = project.read_file(project.get_tracking_path(ctx.proj, "角色状态"))[:1500] \
        or "（暂无）"
    # 0.21.0：宏观防停滞破局检测 + P1 轻量分章卡 + P5 势力/角色出场兑现提醒
    from . import plot_stall as _plot_stall
    from . import contracts as _contracts
    from . import l0_constraints as _l0c
    _stall = _plot_stall.assess_stall(ctx.proj, start)
    if _stall.get("stalled"):
        ctx.log("warn", f"第 {start}-{end} 章细纲前监测到剧情停滞：{'；'.join(_stall['reasons'])}")
    _extra_outline_blocks = _stall.get("directive_block", "")
    if not _contracts.has_chapter_nodes_for_range(volume_outline, start, end):
        _extra_outline_blocks += _contracts.unit_chapter_card_hint(start, end)
    _extra_outline_blocks += _l0c.render_overdue_entity_directive(ctx.proj, start)
    _extra_outline_blocks += _hook_rotation_directive(ctx.proj, start)
    prompt = prompts.CHAPTER_OUTLINE_PROMPT.format(
        project_header=project_header(ctx.proj),
        volume_outline=volume_outline,
        nearby_outlines=nearby_text,
        core_setting_brief=core_setting[:2500],
        global_summary=global_summary,
        recent_summaries=recent_summaries,
        character_states=character_states,
        start_chapter=start,
        end_chapter=end,
        count=end - start + 1,
        chapter_words=chapter_words,
        chapter_words_max=int(chapter_words * 1.1),
        previous_ending=previous_ending or "（无）",
        foreshadows=foreshadows or "（无）",
        unit_contract=_unit_contract(ctx.proj, start),
        genre_block=_genre_block(ctx.proj, "unit_outline"),
        worldbook_block=wb_block_text,
        regex_block=rg_block_text,
        user_directive=carry_idea or "（无）",
    # B1（writing.satisfaction_engine，缺省关）：爽点引擎开时细纲携带「本章爽点节拍」
    # 三拍字段指令；关时为空串，装配字节与 0.19.x 逐字节一致。
    ) + _satisfaction_outline_directive(ctx.cfg) + _extra_outline_blocks + _dyn_directives(ctx, PHASE_OUTLINE)
    ctx.last_prompt = prompt  # 失败现场 dump 用
    try:
        result = _stream(ctx, SLOT_HELPER, prompt, label="细纲",
                         phase=PHASE_OUTLINE)
        outlines = parse_outlines(result)
        valid = [o for o in outlines if o[0] in todo]
        if not valid:
            raise StageError(
                f"细纲解析失败：模型输出 {len(result)} 字，无法按格式解析出目标章"
                f"（已解析 {[o[0] for o in outlines]}，待生成 {todo}）")
        covered = {o[0] for o in valid}
        missing = [n for n in todo if n not in covered]
        if missing:
            # 部分返回治理（v17 前期成本研究·分量 3）：大批次下模型「合法但只回
            # 一部分」（P5 实测 24 章只回 14）不抛异常，原逻辑静默接受 → 缺失章
            # 在跑次尾段回退更贵的会话内生成。对缺失子集拆半递归补齐；递归天然
            # 有界（缺失集严格缩小，单章失败走上方 warn+跳过）。
            ctx.log("warn", f"细纲批仅返回 {len(valid)}/{len(todo)} 章"
                            f"（缺 {missing[0]}-{missing[-1]}），拆半补齐缺失章…")
            extra = _generate_outline_batch(ctx, missing, chapter_words,
                                            core_setting, volume_outline,
                                            nearby_text, previous_ending,
                                            foreshadows, wb_block_text,
                                            rg_block_text, carry_idea)
            seen = covered
            for o in extra:
                if o[0] not in seen:
                    valid.append(o)
                    seen.add(o[0])
        return valid
    except PipelineStopped:
        raise   # 用户点停止 ≠ 批次失败：吞掉它就会报红 + 落一份假的失败现场
    except Exception as e:
        if len(todo) == 1:
            ctx.log("warn", f"第 {start} 章细纲生成失败：{e}（已跳过，下次运行自动补）")
            return []
        ctx.log("warn", f"第 {start}-{end} 章细纲批失败：{e}，拆半重试…")
        mid = len(todo) // 2
        left = _generate_outline_batch(ctx, todo[:mid], chapter_words,
                                       core_setting, volume_outline, nearby_text,
                                       previous_ending, foreshadows,
                                       wb_block_text, rg_block_text, carry_idea)
        right = _generate_outline_batch(ctx, todo[mid:], chapter_words,
                                        core_setting, volume_outline, nearby_text,
                                        previous_ending, foreshadows,
                                        wb_block_text, rg_block_text, carry_idea)
        return left + right


def _outline_materials(ctx, num: int) -> dict:
    """outline_in_session 用：单章细纲批材料装配（与 stage_chapter_outlines 同源口径，
    不改动其既有路径——那里服务 orchestrator/prepare 的批量生成）。"""
    chapter_words = ctx.cfg.get("writing", {}).get("chapter_word_target", 3000)
    wb_block, rg_block, wb_meta = _worldbook_regex_blocks(ctx, num)
    _record_worldbook(ctx, PHASE_OUTLINE, wb_meta)
    core_setting = project.read_file(os.path.join(ctx.proj, "设定", "题材定位.md"))
    if not core_setting:
        parts = []
        for sub in ["关系.md", "题材定位.md"]:
            c = project.read_file(os.path.join(ctx.proj, "设定", sub))
            if c:
                parts.append(c)
        core_setting = "\n\n".join(parts)[:3000] or "（未提供）"
    volume_outline = project.read_file(os.path.join(ctx.proj, "大纲", "大纲.md"))[:4000] or "（未提供）"
    if not volume_outline.strip() or volume_outline == "（未提供）":
        raise StageError("缺少全书大纲（大纲/大纲.md）")
    nearby = []
    for n, p in project.list_outlines(ctx.proj):
        if num - 2 <= n <= num + 2:
            nearby.append(project.read_file(p)[:800])
    nearby_text = "\n\n".join(nearby) if nearby else "（无相邻细纲）"
    prev_ending_text, _style = prev_chapter_pack(ctx.proj, num, tail=500)
    previous_ending = prev_ending_text or "（本章为第一章，无上一章结尾）"
    foreshadows = memory.unfished_foreshadows(ctx.proj) or "（暂无待回收伏笔）"
    return dict(chapter_words=chapter_words, core_setting=core_setting,
                volume_outline=volume_outline, nearby_text=nearby_text,
                previous_ending=previous_ending, foreshadows=foreshadows,
                wb_block=wb_block, rg_block=rg_block)


def _ensure_outline_in_session(ctx, session, num: int) -> bool:
    """调整三延伸（writing.outline_in_session，缺省关）：本章细纲缺失时把生成轮
    挂进本章会话（pre-opening）——细纲调用从「独立单发全额 miss」变为骑冻结头
    （头部命中价复读），且细纲文本进入会话历史供后续相位引用。成功返回 True。"""
    try:
        mats = _outline_materials(ctx, num)
        prompt = prompts.CHAPTER_OUTLINE_PROMPT.format(
            project_header="",
            volume_outline=mats["volume_outline"],
            nearby_outlines=mats["nearby_text"],
            core_setting_brief=mats["core_setting"][:2500],
            global_summary=memory.read_global_summary(ctx.proj) or "（全书尚未开始）",
            recent_summaries=_sanitize_chapter_refs(
                memory.read_recent_summaries(ctx.proj, num, n=3)) or "（无更前章节摘要）",
            character_states=project.read_file(
                project.get_tracking_path(ctx.proj, "角色状态"))[:1500] or "（暂无）",
            start_chapter=num,
            end_chapter=num,
            count=1,
            chapter_words=mats["chapter_words"],
            chapter_words_max=int(mats["chapter_words"] * 1.1),
            previous_ending=mats["previous_ending"] or "（无）",
            foreshadows=mats["foreshadows"] or "（无）",
            unit_contract=_unit_contract(ctx.proj, num),
            genre_block=_genre_block(ctx.proj, "unit_outline"),
            worldbook_block=mats["wb_block"],
            regex_block=mats["rg_block"],
            user_directive=ctx.consume_gate_idea() or "（无）",
        # B1（writing.satisfaction_engine，缺省关）：会话内细纲同样携带节拍字段指令
        ) + _satisfaction_outline_directive(ctx.cfg) + _dyn_directives(ctx, PHASE_OUTLINE)
        turn = ("（作用域：仅依据系统设定基准与本会话历史生成本章细纲；"
                "全书前缀/卷纲/细纲快照已在系统与历史中，不重复注入。）\n\n" + prompt.strip())
        ctx.last_prompt = turn
        ctx.checkpoint()
        result = _session_ask(ctx, session, SLOT_HELPER, turn,
                              label=f"细纲 第{num}章（会话内）", phase=PHASE_OUTLINE)
        outlines = [o for o in parse_outlines(result) if o[0] == num]
        if not outlines:
            ctx.log("warn", f"第 {num} 章会话内细纲解析失败，回退独立生成")
            return False
        _num, _title, content = outlines[0]
        project.write_file(project.get_outline_path(ctx.proj, num), content)
        ctx.log("ok", f"第 {num} 章细纲已在会话内生成（骑冻结头，miss 仅材料）")
        return True
    except PipelineStopped:
        raise
    except Exception as e:  # noqa: BLE001
        ctx.log("warn", f"第 {num} 章会话内细纲失败（回退独立路径）：{e}")
        return False


def parse_outlines(text: str) -> list:
    """按 ===第N章=== 分隔符解析细纲；兼容带空格/变体分隔符与 markdown 标题格式"""
    result = []
    # 主格式：===第N章===
    parts = re.split(r"===\s*第\s*(\d+)\s*章\s*===", text or "")
    if len(parts) >= 3:
        for i in range(1, len(parts) - 1, 2):
            num = int(parts[i])
            content = parts[i + 1].strip()
            result.append((num, _outline_title(content, num), content))
        return result
    # 降级格式：## / ### 第N章：标题（无 === 分隔符时）
    chunks = re.split(r"^#{1,4}\s*第\s*(\d+)\s*章[\s:：]*", text or "", flags=re.M)
    if len(chunks) >= 3:
        for i in range(1, len(chunks) - 1, 2):
            num = int(chunks[i])
            content = chunks[i + 1].strip()
            result.append((num, _outline_title(content, num), content))
    return result


def _outline_title(content: str, num: int) -> str:
    m = re.search(r"###\s*第\s*\d+\s*章[：:]\s*(.+)", content)
    if m:
        return m.group(1).strip()
    m = re.search(r"^#+\s*第\s*\d+\s*章[：: ]*\s*(.+)", content, re.M)
    if m:
        return m.group(1).strip()
    return ""


# ============ 阶段④：章节微循环（每章 6 步）============

# 「第N章」引用清洗与上一章锚点已上移到 memory 层（shared_prefix 复用同源实现）
_sanitize_chapter_refs = memory.sanitize_chapter_refs
prev_chapter_pack = memory.prev_chapter_pack


def _outline_word_target(proj: str, num: int, default: int) -> int:
    """正文目标字数：委托 gates.chapter_word_target（细纲优先 + 50% 幻觉防御）"""
    return gates.chapter_word_target(proj, num, default)


def _archive_inner_rollback(ctx, proj: str, num: int, gate_key: str, prose: str):
    """内侧门回退数据安全（plan_step_gates_v1 §4）：将被丢弃的正文快照归档"""
    import datetime
    if not prose:
        return
    ts = datetime.datetime.now().strftime("%m%d_%H%M%S")
    d = os.path.join(proj, "pipeline_debug", "rollback", f"{gate_key}_ch{num}_{ts}")
    try:
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "正文.md"), "w", encoding="utf-8") as f:
            f.write(prose)
        ctx.log("info", f"{gate_key} 回退快照已归档：{os.path.basename(d)}")
    except Exception as e:  # noqa: BLE001
        ctx.log("warn", f"{gate_key} 回退快照归档失败（不阻断）：{e}")


def _store_inner_gate_idea(ctx, proj: str, num: int, gate_key: str, idea: str):
    """内侧门带的想法落 pending_guidance（下次重写本章时经 G5L 指导通道注入）"""
    state = st.load_state(proj)
    prev = (state.get("pending_guidance") or {}).get(str(num), "")
    combined = (prev + "\n" if prev else "") + f"[{gate_key}] {idea}"
    st.set_guidance(proj, state, num, combined)
    ctx.log("info", f"{gate_key} 想法已登记（重写本章时注入）：{idea[:60]}")


def _acquire_volume_session(ctx, proj: str, num: int, static_freeze: bool = False,
                            compaction: bool = False):
    """S1 卷级会话栈（writing.volume_session，v3 §2）：按卷取/建 VolumeSession。

    生命周期挂在 ctx（orchestrator.run）持有的按卷缓存上：每次连跑一个实例集，
    卷内各章在同一实例上 open_chapter 累积跨章历史；进程重启后首次取用时从
    项目/会话/卷N_messages.jsonl 恢复（消息逐字节一致 → 服务端前缀缓存继续
    有效）。ctx 无缓存表（旁路调用方）/客户端不支持 chat_turn → 返回 None，
    本章回退单轮路径。flag 关闭时本函数不被触达（行为逐字节不变）。

    static_freeze（writing.s4_static_freeze，S4 指令库前置的独立 A/B 开关，默认
    关）：开启时 system = 全书冻结前缀 + PROSE 指令库（volume_system_text）；
    关闭时 system 仍只含全书前缀——S1 行为逐字节不变（test_volume_session 的
    旗标开字节锁钉住的正是这份请求体）。
    """
    cache = getattr(ctx, "volume_sessions", None)
    if not isinstance(cache, dict):
        return None
    try:
        from .volume_session import (VolumeSession, resolve_volume_number,
                                     volume_messages_path, volume_system_text)
        vol = resolve_volume_number(proj, num)
        sess = cache.get(vol)
        if sess is None:
            probe = ctx.router.client(SLOT_HELPER)
            if not callable(getattr(probe, "chat_turn", None)):
                return None
            # S4-a：指令库开启时 system = 全书冻结前缀 + PROSE 指令库（模板化
            # 冻结版）——指令体不再随每章开幕轮重发（prose 首轮 miss 的大头）；
            # 关闭时与 S1 逐字节一致。旧栈 system 失配 → load 拒绝，按全新栈继续
            # （缓存域切换本就该全灭一次）。
            system_text = (volume_system_text(proj) if static_freeze
                           else project_header(proj))
            # V1-③（writing.review_in_system，缺省关）：审校静态指令尾段一次性进
            # system——每章审校轮只带动态块，指令体不再随章数在历史里累积
            # （T 轮实测审校轮指令体 4.6k chars/章逐章重发）。旧行为逐字节不变。
            if bool((ctx.cfg or {}).get("writing", {}).get("review_in_system", False)):
                _rt = prompts.review_static_tail()
                if _rt:
                    system_text = system_text + "\n\n" + _rt
            # 压缩开时接最新一代栈（卷V_cK），关时 gen 恒 0 = 文件名与行为逐字节不变
            gen = _live_stack_gen(proj, vol) if compaction else 0
            sess = VolumeSession(probe, system_text=system_text,
                                 volume=vol, proj=proj, gen=gen)
            path = volume_messages_path(proj, vol, gen)
            if os.path.exists(path):
                if sess.load(path):
                    ctx.log("info", f"卷 {vol} 会话已从盘恢复（{sess.turn_count()} 轮，"
                                    f"历史前缀缓存继续有效）")
                else:
                    r = dict(getattr(sess, "reject", None) or {})
                    turns = int(r.get("turns") or 0)
                    tok = int(r.get("tok") or 0)
                    ctx.log("warn", f"卷 {vol} 会话恢复失败（{r.get('event') or '未知原因'}）"
                                    f"：丢弃 {turns} 轮 / 约 {tok:,} tok 历史，"
                                    f"本章起按全新栈继续，每次调用全量 miss 重发 "
                                    f"≈¥{float(r.get('cost') or 0):.4f}")
            cache[vol] = sess
            ctx.log("info", f"第 {num} 章 卷会话已启用（卷 {vol}：跨章共享历史，"
                            f"章头入开幕轮）")
        return sess
    except Exception as e:  # noqa: BLE001
        # W-3：不静默。无会话比空栈更贵（每个相位都重发整条双层前缀），且这种
        # 降级会一路跑完整本书——fd7b8fe 就是缺一个导出符号导致 v7_long13 整卷无会话。
        try:
            from .volume_session import record_event
            record_event(proj, "acquire_failed", chapter=num,
                         err=f"{type(e).__name__}: {e}"[:160])
        except Exception:  # noqa: BLE001
            pass
        try:
            ctx.log("warn", f"卷级会话不可用（{type(e).__name__}: {e}），"
                            f"第 {num} 章按无会话继续（每相位重发整条前缀）")
        except Exception:
            pass
        return None


def _live_stack_gen(proj: str, vol: int) -> int:
    """盘上该卷最新的会话栈代次：接力压缩会另起 卷V_cK 新栈（旧栈留盘作证据），
    崩溃续跑必须接最新那一代，否则会把压缩前的长历史又续上（writing.compaction
    关时恒 0 = 改造前的文件名与字节）。"""
    best = 0
    d = os.path.join(proj, "会话")
    if not os.path.isdir(d):
        return 0
    pat = re.compile(r"^卷%d_c(\d+)_messages\.jsonl$" % int(vol))
    for fn in os.listdir(d):
        m = pat.match(fn)
        if m:
            best = max(best, int(m.group(1)))
    return best


def _bk_session(ctx, session):
    """Q1-c（0.20.4）：记账相位（tracking/章·全局摘要/canon_audit）脱离卷会话。

    实测 E2：ch7 记账单发 179k 入 / 473 tok 出——记账只需要章文本+账本材料，
    骑卷会话纯粹吃膨胀栈（成本与劣化双输）。writing.bookkeeping_off_session
    缺省 True=脱离（返回 None → 既有独立单发路径接管，字节行为与无会话一致）；
    显式 False 回到骑会话旧路径（deepseek 同网关前缀命中的成本档）。"""
    if session is None:
        return None
    try:
        w = (ctx.cfg or {}).get("writing", {})
    except AttributeError:
        w = {}
    return None if w.get("bookkeeping_off_session", True) else session


def _compaction_step(ctx, proj: str, num: int, session):
    """长程压缩 §4.3「接力压缩」接线（writing.compaction，0.20.4 起默认开）。

    触发（§6.2 卷界 / 输入越阈 / 手动）时：把本卷历史折叠成装配式交接块（零 LLM
    调用），另起一代会话栈——system 逐字节沿用旧栈（它就是新前缀的共享段），
    交接块作为新栈首个开幕轮的前置段给一次，此后随历史永久命中。
    旧栈文件不删不改：压缩前后对照与 T2 A/B 的证据都在盘上。

    返回 (session, preface)；旗标关闭时调用方根本不触达本函数。
    """
    from . import history_compaction as hc
    cfg = ctx.cfg or {}
    if session is None:
        return session, ""
    # V1-a：covered 取本卷与上一卷落盘块的 to_chapter 最大值——卷界场景覆盖块
    # 落在上一卷文件里，只查本卷会算成 0、守卫失效（T2 实测 ch25 二次点火根源之一）
    _d_cur = hc.load_handoff(proj, session.volume) or {}
    _d_prev = hc.load_handoff(proj, session.volume - 1) if session.volume > 1 else {}
    covered = max(int(_d_cur.get("to_chapter") or 0), int(_d_prev.get("to_chapter") or 0))
    trig = hc.should_compact(proj, num, cfg=cfg, volume=session.volume)
    if trig.fire and covered < num - 1:
        # V1-b：被顶替规模按旧栈实测计（ha 口径）——不再用单章正文那把失真的尺子
        from .history_compaction import han_tokens as _han
        _msgs = getattr(session, "_messages", None) or []
        replaced_hint = _han("\n".join(str(m.get("content") or "") for m in _msgs))
        ob = hc.opening_block(proj, num, cfg=cfg, volume=session.volume,
                              replaced_hint=replaced_hint)
        if not ob.contributed:
            ctx.log("info", f"第 {num} 章 压缩触发（{trig.reason}）但装配拒绝："
                            f"{ob.reason}——沿用当前会话（fail-open）")
            return session, ""
        from .volume_session import VolumeSession
        probe = ctx.router.client(SLOT_HELPER)
        new = VolumeSession(probe, system_text=session.system_text,
                            volume=session.volume, proj=proj, gen=session.gen + 1)
        cache = getattr(ctx, "volume_sessions", None)
        if isinstance(cache, dict):
            cache[session.volume] = new
        new._handoff = ob.text
        ctx.log("ok", f"第 {num} 章 接力压缩（{trig.reason}）：交接块 {ob.tokens} tok "
                      f"顶替逐字历史 {ob.replaced_tokens} tok（压缩比 "
                      f"{100 * (1 - ob.shrink_ratio):.0f}%），另起会话栈 "
                      f"卷{new.volume}_c{new.gen}")
        session = new
    preface = getattr(session, "_handoff", "") or ""
    if preface:
        session._handoff = ""      # 只给一次：新栈开幕轮之后它进入历史、永久命中
    return session, preface


# ---- A1/E1（0.20.3）章纲合同与 prompt 快照的模块级助手 ----

def _directive_contract_block(directive) -> str:
    """A1：ChapterDirective → 正文轮合同块；None / 零识别字段 → 空串。

    空串纪律：legacy 自由版式细纲（无任何合同字段命中）装配字节逐字不变，
    只有大纲已合同化的书才多出这一块（probe 漂移只发生在合同化细纲上）。
    """
    if directive is None:
        return ""
    if not any(getattr(directive, f, None) for f in _CD_FIELD_ORDER):
        return ""
    return "\n\n" + _to_prompt_block(directive)


def _cover_nodes_diagnosis(directive) -> tuple:
    """0.20.5：把 must_cover_nodes 分成「可机械判定」与「不可机械判定」两堆。

    可判定 = 节点按 |｜/／ 能切出 ≥2 个要素（"主体 | 动作 | 结果"），逐要素子串命中。
    不可判定 = 抽象功能标签（如"遗物现场显见误判"），正文永远不会逐字出现——
    0.20.4 实测这类节点 100% 未命中，制造了整本书的假拒收（L30/L60 每章一条）。
    返回 (splittable, unsplittable)。
    """
    split, unsplit = [], []
    for node in (getattr(directive, "must_cover_nodes", None) or []):
        s = str(node or "").strip()
        if not s:
            continue
        parts = [p.strip() for p in re.split(r"[|｜/／]", s) if len(p.strip()) >= 2]
        (split if len(parts) >= 2 else unsplit).append((s, parts))
    return split, unsplit


def _missing_cover_nodes(directive, prose: str) -> list:
    """A2 大纲覆盖对照（确定性，零 LLM）：只判「可机械判定」的节点。

    节点「主体 | 动作/变化 | 对象/结果」按 |｜/／ 切要件，长度≥2 的要件全部
    在正文出现才算覆盖；**切不出 ≥2 个要件的抽象标签不再参与拒收**（0.20.5），
    改由调用方以建议形式记录。返回缺失节点原文清单（保序）。
    """
    if directive is None:
        return []
    text = prose or ""
    split, _unsplit = _cover_nodes_diagnosis(directive)
    missing = []
    for s, need in split:
        if not all(p in text for p in need):
            missing.append(s)
    return missing


def _coverage_finding(missing: list) -> str:
    """A2：缺失节点清单 → 合成阻塞票（进既有 REJECT 修复环，findings 可消费）。"""
    listed = "；".join("「%s」" % m[:60] for m in missing[:4])
    return ("[大纲覆盖] 必须覆盖节点缺失 %d 项：%s——正文未命中节点要件，"
            "须在本章正文补演该节点（缺失清单见上，逐项兑现）"
            % (len(missing), listed))


def _snap_prompt(ctx, kind: str, num: int = 0) -> None:
    """E1 prompt 快照接口：kind → 最终装配 prompt（ctx.prompt_snapshots，内存最新一份）。

    ctx.prompt_snapshots 由 chapter_microcycle 章入口清零（ctx 是跨章单例，
    同 ctx.review_v2 清零纪律）；配置 debug.prompt_snapshot_dir 时同步落盘
    <章号三位>_<kind>.md（默认 off）。全程 fail-open，绝不阻断流水线。
    """
    try:
        snaps = getattr(ctx, "prompt_snapshots", None)
        if not isinstance(snaps, dict):
            snaps = {}
            ctx.prompt_snapshots = snaps
        snaps[kind] = getattr(ctx, "last_prompt", "") or ""
        d = ((getattr(ctx, "cfg", None) or {}).get("debug", {}) or {}) \
            .get("prompt_snapshot_dir") or ""
        if d:
            n = int(num or getattr(ctx, "prompt_snapshot_ch", 0) or 0)
            os.makedirs(d, exist_ok=True)
            with open(os.path.join(d, "%03d_%s.md" % (n, kind)), "w",
                      encoding="utf-8") as f:
                f.write(snaps[kind])
    except Exception:  # noqa: BLE001
        pass


@dataclass
class _MicroCycle:
    """C11：chapter_microcycle 七阶段（_mc_assemble→…→_mc_finalize）共享上下文。

    字段名 = 原函数局部名（w4 §1.2 切缝清单的跨段超集，AST 实测 23 个跨段
    共享局部变量 + guidance/ideas 漏斗进 draft 段 + ctx/num 基础设施）；
    chapter_microcycle 退化为顺序编排器，函数签名与返回值不变（调用点零改动）。
    """
    ctx: object                    # 流水线上下文（log/step/gate/checkpoint/router/cfg…）
    num: int
    guidance: str
    ideas: list
    proj: str
    session: object                # 章会话/卷会话/None（缺省单轮路径）
    _comp_preface: str             # 长程压缩交接块（只给开幕轮一次）
    _w_cfg: dict                   # ctx.cfg 的 writing 节
    _s4_freeze: bool               # writing.s4_static_freeze
    chapter_words: int
    gates_cfg: dict
    tolerance: float
    max_deslop_rounds: int
    gr: object                     # gates.GateResult
    outline: str
    outline_fp: str
    resume_at: str                 # 章内断点（_ORDER 之一；""=从头）
    saved_votes: list
    resume_prose: str
    draft_rel: str
    # —— 以下字段由各阶段顺序写入 ——
    draft_extra_ideas: list = field(default_factory=list)
    next_brief: str = ""
    prose: str = ""
    blocking: list = field(default_factory=list)
    advisory: list = field(default_factory=list)
    deslop_extra_text: str = ""
    skip_scan_deslop: bool = False
    word_overflow: bool = False   # C17 G1 字数断路器：True=跳过 scan/deslop/review 直转人工
    runaway_repeat: bool = False  # 0.21.0 防复读失控熔断：True=隔离至 废弃/ 不污染 正文/
    sat_row: dict = None          # C33 爽点节奏账本：本章行（assemble 立据→finalize 落账）
    directive: object = None      # A1（0.20.3）章纲合同实例（assemble 解析→draft 注入/review 消费）
    directive_missing: list = field(default_factory=list)   # A1 必填缺失 fail 候选清单

    def _mc_assemble(self) -> None:
        """① 上下文组装（G4 门：回退=改材料后重新组装读盘，T4.1 内侧门）+ 断点恢复"""
        ctx = self.ctx
        num = self.num
        proj = self.proj
        session = self.session
        _w_cfg = self._w_cfg
        resume_at = self.resume_at
        resume_prose = self.resume_prose
        saved_votes = self.saved_votes
        draft_rel = self.draft_rel
        outline_fp = self.outline_fp
        chapter_words = self.chapter_words
        self.draft_extra_ideas = []
        while resume_at == "" and True:
            ctx.step(num, st.STEP_ASSEMBLE)
            outline_path = project.get_outline_path(proj, num)
            self.outline = _sanitize_chapter_refs(project.read_file(outline_path))
            if not self.outline:
                raise StageError(f"第 {num} 章细纲不存在")

            next_outline = project.read_file(project.get_outline_path(proj, num + 1))
            self.next_brief = _sanitize_chapter_refs(next_outline[:600]) if next_outline else "（本章为当前最后一章细纲）"
            core_setting = (project.read_file(os.path.join(proj, "设定", "题材定位.md"))[:1500]
                            or "（未提供）")
            # 章级上下文（全局摘要/近章摘要/角色状态/时间线/伏笔/上一章结尾与文风样本）
            # 已统一收敛到 chapter_header（八节，两层前缀的第二层），不再散装注入——
            # 截断取各消费方上限最大值，信息只增不减。
            ctx.log("info", f"第 {num} 章 上下文组装完成（核心设定 + 八节章级共享段（含细纲/摘要/状态/伏笔/上一章锚点））")
            # 决策门 G4：素材组装后（软门：默认轻提示）；outline_pregen 冻结期改话术
            _g4_freeze = bool(_w_cfg.get("outline_pregen", False))
            g4_idea = ctx.gate("G4", f"材料就绪：细纲 + 章级共享段（摘要/状态/伏笔/上一章锚点）（草稿目标 {chapter_words} 字）"
                               + ("【细纲已预生成冻结：运行中不改细纲，修改留到卷界检查点】" if _g4_freeze else ""),
                               chapter=num)
            if g4_idea is None:
                g4_idea = ctx.consume_gate_idea()   # 回退想法就地消费，防串章
                ctx.log("warn", "G4 回退：重新组装（" + ("细纲已冻结，仅重读" if _g4_freeze else "可趁隙修改设定/细纲/追踪文件") + "）")
                continue
            if g4_idea:
                self.draft_extra_ideas.append(g4_idea)   # 带想法继续 → 注入草稿 user_ideas
            break

        if resume_at:
            # 断点续跑：草稿已在盘上（正文/.drafts），跳过组装与草稿生成。
            # 审校修复 prompt 仍需要 core_setting——本地重读
            core_setting = (project.read_file(os.path.join(proj, "设定", "题材定位.md"))[:1500]
                            or "（未提供）")
            self.prose = resume_prose
            st.save_chapter_step(proj, num, step_done="enrich",
                                 draft_path=draft_rel, votes=saved_votes,
                                 outline_fp=outline_fp)
            ctx.log("ok", f"第 {num} 章 已从断点恢复草稿（{project.count_chars(self.prose)} 字）")

        # S1 卷会话断点续跑：卷栈逐章落盘，崩在中途=盘上栈只到上一章末尾——本章
        # 开幕轮与正文都缺。先把盘上草稿播种进下一次会话调用（语义同章会话恢复的
        # restart_with_prose，只是不清 1..N-1 章历史），防「最近一条章正文消息」
        # 仍指向上章正文导致后续相位审错对象。
        if resume_at and _session_usable(session) and hasattr(session, "seed_prose") \
                and getattr(session, "current_chapter", 0) != num:
            session.seed_prose(self.prose, chapter_num=num)
            ctx.log("info", f"第 {num} 章 卷会话断点续跑：草稿已播种（下次会话调用并入历史）")

        # A1（0.20.3）章纲合同挂点：细纲 → ChapterDirective（宽容解析，畸形不炸）
        # + 必填校验。缺字段清单 = fail 候选（G4 warn 风格：只出声不阻断不落库），
        # 实例存 mc 供正文合同块注入（_mc_draft）与 A2 覆盖对照（_mc_review）消费；
        # while 循环之后解析 = G4 回退重读细纲后拿到的是最终版（断点续跑路径
        # self.outline 来自 chapter_microcycle 的指纹读取，同样覆盖）。
        self.directive = None
        self.directive_missing = []
        try:
            self.directive = _parse_directive(self.outline or "", num)
            self.directive_missing = _validate_directive(self.directive)
        except Exception as e:  # noqa: BLE001
            self.directive = None
            self.directive_missing = []
            ctx.log("warn", f"第 {num} 章 细纲合同解析失败（不阻断）：{e}")
        if self.directive_missing:
            ctx.log("warn", f"第 {num} 章 细纲合同校验：缺必填字段 "
                            f"{', '.join(self.directive_missing)}"
                            f"（fail 候选，不阻断——大纲即法律的机器抓手）")
        # Q4-b（0.20.4）：承接断链标记——cbn/cen 双缺（解析成功的合同书才判；
        # 旧式细纲书 fail-open）。动作=error 警告+need_human 标记（仅 0.23 模板书），
        # 不斩流程——承接质量的真闸是 _carry_block 注入与对偶检测两层闭环。
        if self.directive is not None \
                and {"cbn", "cen"} <= set(self.directive_missing or []):
            self.directive_gap = ["cbn", "cen"]
            ctx.log("error", f"第 {num} 章细纲缺承接关键字段 cbn/cen"
                             "（承接断链标记——建议补细纲）")
            if bool(_w_cfg.get("directive_intercept", True)) and any(
                    k in (self.outline or "") for k in ("CBN", "CEN", "章末问题", "承接")):
                try:
                    st.mark_chapter_need_human(proj, st.load_state(proj), num)
                except Exception as _re:  # noqa: BLE001
                    ctx.log("warn", f"第 {num} 章 记录 runaway_repeat 事件失败：{_re}")
        else:
            self.directive_gap = []

        # C33（writing.satisfaction_ledger_enabled，缺省 on）：细纲批解析处读 declared——
        # 本章账本行在此立据（类型/强度/声明拍段），finalize 落账。账本是记录+核对，
        # 不改装配路径；off → None 全链路惰性（读写与 L0 注入均不发生）。
        try:
            self.sat_row = _sat_ledger_row(num, self.outline, ctx.cfg)
        except Exception as e:  # noqa: BLE001
            self.sat_row = None
            ctx.log("warn", f"第 {num} 章 爽点账本立据失败（不阻断）：{e}")

    def _mc_draft(self) -> None:
        """② 草稿生成（世界书块+阶段指导消费+会话/单轮正文轮；断点续跑时整段跳过）"""
        if self.resume_at != "":
            return
        ctx = self.ctx
        num = self.num
        proj = self.proj
        session = self.session
        _comp_preface = self._comp_preface
        _s4_freeze = self._s4_freeze
        _w_cfg = self._w_cfg
        outline = self.outline
        next_brief = self.next_brief
        draft_extra_ideas = self.draft_extra_ideas
        ideas = self.ideas
        guidance = self.guidance
        chapter_words = self.chapter_words
        ctx.step(num, st.STEP_DRAFT)
        ctx.checkpoint()
        # 0.21.0：章首 best-of-N 择优默认关闭（0=关）；手动配 2/3 时走新版安全模板
        _opening_prefix = (_opening_bestof_block(
            ctx, proj, num, outline,
            int(_w_cfg.get("opening_bestof", 0) or 0))
            if self.resume_at == "" else "")
        wb_block, rg_block, wb_meta = _worldbook_regex_blocks(ctx, num)
        _record_worldbook(ctx, PHASE_PROSE, wb_meta)
        # 阶段重生成时 bridge 写入的「阶段指导」：消费即删，拼进本章写作指导
        sg_path = os.path.join(proj, "追踪", "阶段指导.md")
        stage_guidance = project.read_file(sg_path).strip()
        if stage_guidance:
            guidance = f"{guidance}\n{stage_guidance}".strip() if guidance else stage_guidance
            try:
                os.remove(sg_path)
            except OSError:
                pass
        # C43（writing.bridge_codes_enabled，缺省关）：桥段码优先路由——开时
        # craft_block 按细纲「- 桥段：」码行直路由场景卡并追加打法卡；关时
        # 装配字节与现状逐字一致（变量隔离纪律）。
        scene_cards.set_bridge_codes_enabled(bridge_codes.enabled_from_cfg(ctx.cfg))
        prose_kw = {
            "chapter_num": num,
            "next_chapter_brief": next_brief,
            "user_guidance": _compose_guidance(guidance, ctx.cfg),
            "user_ideas": chr(10).join(f"- {t}" for t in ((ideas or []) + draft_extra_ideas)) or "（无）",
            "word_target": chapter_words,
            "tic_blacklist": _tic_blacklist(proj),
            "used_setpieces": _used_setpieces(proj),
            "project_header": project_header(proj),
            "chapter_header": _chap_header(ctx, proj, num),
            "style_discipline": prompts.STYLE_DISCIPLINE,
            "worldbook_block": wb_block,
            "regex_block": rg_block,
            "craft_block": scene_cards.craft_block(num, _total_chapters(proj, chapter_words), outline),
            "author_note": _author_note(proj),
        }
        _prose_directives = _dyn_directives(ctx, PHASE_PROSE)   # E1.2/O2（未配置=空串）
        # Q2-a（0.20.4）：拍段字数预算——细纲 N 拍均分目标字数（写前预算替代写后补救）
        _budget_block = _beat_budget_block(outline, chapter_words)
        # Q4-a/Q4-d：承接义务块（上一章钩子应答 + 钩型轮换）
        _carry = _carry_block(proj, num)
        # 0.21.0：宏观防停滞破局指令 + 角色硬属性锁 + 金手指余额账本（未建账则返回空串，零漂移）
        _hard_prefix_ext = ""
        try:
            from . import l0_constraints as _l0c
            _hard_prefix_ext = "\n\n".join(
                b for b in (_l0c.render_hard_attrs_block(proj),
                            _l0c.render_goldfinger_block(proj)) if b)
        except Exception as _he:  # noqa: BLE001
            _hard_prefix_ext = ""
            ctx.log("warn", f"第 {num} 章 硬属性/金手指块装配失败（不阻断）：{_he}")
        _stall_forced = False
        try:
            from . import plot_stall as _plot_stall
            _ps = _plot_stall.assess_stall(proj, num)
            if _ps.get("stalled"):
                _stall_forced = True
                _carry = _carry + _ps.get("directive_block", "")
                ctx.log("warn", f"第 {num} 章 防停滞破局触发：{'；'.join(_ps['reasons'])}")
        except Exception as _e:  # noqa: BLE001
            ctx.log("warn", f"第 {num} 章 防停滞检测失败（不阻断）：{_e}")
        if _hard_prefix_ext:
            _carry = (_carry + "\n\n" + _hard_prefix_ext) if _carry else _hard_prefix_ext
        # W3（0.20.4）文风纪律块：指纹+全书统计镜像+文风锚（末位纪律——动笔前
        # 最后读入的是正文语态样本）；书未建基准/章数<2 时为空串（fail-open）。
        try:
            _style_block = style_anchor.assembly_block(proj)
        except Exception as _e:  # noqa: BLE001
            _style_block = ""
            ctx.log("warn", f"文风纪律块装配失败（本章无末位锚）：{_e}")
        # B1（writing.satisfaction_engine，缺省关）：本章细纲携带真实节拍时，正文轮
        # 注入「三拍必须兑现」指令块；无节拍章/引擎关闭 = 空串（装配字节不变）。
        _beat_block = (_satisfaction_prose_block(outline)
                       if bool(_w_cfg.get("satisfaction_engine", False)) else "")
        # A1（0.20.3）：细纲合同块注入——directive 有已识别字段时经 to_prompt_block
        # 渲染，与 _beat_block 同一挂点纪律（S4/会话/单轮三分支逐字同注入位）；
        # 零识别字段 = 空串（legacy 书装配字节不变）。注入位现状读点：状态卡/
        # compose_reference_block 只在共写链（co_dialogue）消费，流水线内正文轮
        # 的共享上下文挂点即此处。
        _directive_block = _directive_contract_block(getattr(self, "directive", None))
        # A8（cost.a8_opening_compress，缺省关）：开幕轮密度压缩——只作用于会话路径
        # （开幕轮与 system 前缀重复的指令性槽位收敛为短引用）；关时逐字节不变。
        # Q1-d（0.20.4）：装配可观测——写前体检（各注入块字节数）
        if _budget_block or _carry or _style_block:
            ctx.log("info", f"第 {num} 章 装配体检：拍段预算 {len(_budget_block)}B "
                            f"承接 {len(_carry)}B 合同 {len(_directive_block)}B "
                            f"文风 {len(_style_block)}B")
        _a8_on = _a8_compress_enabled(ctx.cfg)
        if _session_usable(session):
            # 章会话：正文写作是本会话首轮，回复固化为章正文轮。
            # S1 卷会话：本轮同时是「本章开幕轮」——开幕声明 + 章头并入同一
            # user 轮（system 只含全书冻结前缀；章头逐卷只 miss 一次，此后
            # 永久命中）。开幕声明显式锚定「本章正文以本次回复为准」。
            if (_s4_freeze or _w_cfg.get("head_rebuild", False)) \
                    and hasattr(session, "open_chapter"):
                # head_rebuild：指令库已在冻结头里（获取分支构造），开幕同样走
                # S4 组合（动态值 + 八节），否则指令体会双重出现。
                # S4（v3 §3 指令库前置）：PROSE 指令体已模板化冻结进卷会话
                # system（volume_system_text），开幕轮只带本章共享上下文
                # （volume_mode 八节去三节，S4-b）+ 逐章动态值 + 一行指令库
                # 执行指针。S1 卷会话/章会话/单轮走 else，请求体逐字节不变。
                turn_text = _volume_prose_opening_values(
                    num=num, word_target=chapter_words, next_brief=next_brief,
                    user_guidance=prose_kw["user_guidance"],
                    user_ideas=prose_kw["user_ideas"],
                    used_setpieces=prose_kw["used_setpieces"],
                    craft_block=prose_kw["craft_block"],
                    author_note=prose_kw["author_note"],
                    tic_blacklist=prose_kw["tic_blacklist"]) + _beat_block + _budget_block + _carry + _directive_block + _prose_directives + _style_block + _opening_prefix
                turn_text = session.open_chapter(
                    chapter_header(proj, num,
                                   volume_mode=not _w_cfg.get("head_rebuild", False),
                                   corpus_mode=_chap_cm(ctx)),
                    turn_text,
                    chapter_num=num, preface=_comp_preface)
            else:
                if _a8_on:
                    # A8：与 system 前缀重复的指令性槽位（纪律/正则/世界书常驻）
                    # 收敛为短引用；卷会话（跨章历史已含前情正文）章头再跳三节。
                    prose_kw = _a8_opening_prose_kw(prose_kw)
                turn_text = prompts.session_turn_text(prompts.PROSE_WRITING_PROMPT).format(**prose_kw) \
                    + _beat_block + _budget_block + _carry + _directive_block + _prose_directives + _style_block + _opening_prefix
                if hasattr(session, "open_chapter"):
                    turn_text = session.open_chapter(
                        _chap_header(ctx, proj, num, volume_mode=_a8_on), turn_text,
                        chapter_num=num,
                        preface=_comp_preface)
            ctx.last_prompt = turn_text
            _snap_prompt(ctx, PHASE_PROSE, num)   # E1：草稿轮最终装配 prompt 快照
            self.prose = _session_ask(ctx, session, SLOT_WRITING, turn_text,
                                      label=f"草稿 第{num}章", phase=PHASE_PROSE)
        else:
            prompt = prompts.PROSE_WRITING_PROMPT.format(**prose_kw) + _beat_block + _budget_block + _carry + _directive_block + _prose_directives + _style_block + _opening_prefix
            ctx.last_prompt = prompt
            _snap_prompt(ctx, PHASE_PROSE, num)   # E1：草稿轮最终装配 prompt 快照
            self.prose = _stream(ctx, SLOT_WRITING, prompt, label=f"草稿 第{num}章",
                                 phase=PHASE_PROSE)
        if not self.prose.strip():
            raise StageError(f"第 {num} 章草稿生成失败：模型返回为空")
        actual = project.count_chars(self.prose)
        ctx.log("ok", f"第 {num} 章 草稿完成：{actual} 字（目标 {chapter_words}）")

    def _mc_word_gate(self) -> None:
        """字数闸门：不足自动扩写（enrich 多轮）/超标压缩（trim）+ 断点保存（方案 H）"""
        ctx = self.ctx
        num = self.num
        proj = self.proj
        session = self.session
        chapter_words = self.chapter_words
        gates_cfg = self.gates_cfg
        tolerance = self.tolerance
        _w_cfg = self._w_cfg
        if self.resume_at == "":
            # ---- 字数闸门：不足自动扩写（最多 word_enrich_rounds 轮，真机缺陷④收紧）/ 超标自动压缩一次 ----
            max_enrich_rounds = max(1, int(gates_cfg.get("word_enrich_rounds", 2)))
            low_ok, high_ok, actual = gates.check_word_bounds(self.prose, chapter_words, tolerance)
            # S5 注册窗口节拍：正文是长生成（130s+），紧随其后的快调用会在前轮输出单元
            # 注册完成前发车，吃全价 miss（S1 实测 enrich 12.7k miss/笔）。在会话模式下
            # 等一个注册窗口再发（本地扫描/断点保存已消耗一部分窗口）。
            _pace_after_long_call(ctx, session, boundary="prose_tail")
            enrich_rounds = 0
            _enrich_tail = bool(_w_cfg.get("enrich_tail", False))
            # Q2-a（0.20.4）：段落级扩写缺省开（enrich_para=True）——废除「整章不足→
            # 整章重写」的行业不存在形态；显式 enrich_tail 优先，enrich_para=False 走旧路。
            _enrich_para = (bool(_w_cfg.get("enrich_para", True))
                            and not _enrich_tail)
            while not low_ok and enrich_rounds < max_enrich_rounds:
                enrich_rounds += 1
                ctx.step(num, st.STEP_ENRICH)
                ctx.log("warn", f"第 {num} 章 字数不足（{actual} / 目标 {chapter_words}），自动扩写（第 {enrich_rounds} 轮）…")
                ctx.checkpoint()
                if _enrich_para:
                    # 段落级增厚优先——只扩最薄几段（情节不变），失败即止
                    # （走「降级建议」，不回退整章重写——那是堆料的温床）。
                    gap = max(chapter_words - actual, 200)
                    rewritten = _enrich_para_rewrite(ctx, session, self.prose,
                                                     gap, num, chapter_words)
                    if rewritten.strip() and project.count_chars(rewritten) >= actual:
                        self.prose = rewritten
                    else:
                        ctx.log("warn", f"第 {num} 章 段落级扩写未达标"
                                        f"（缺口 {gap} 字），停止扩写——字数不足"
                                        "降级为建议（请人工扩写或调高目标）")
                        break
                    low_ok, high_ok, actual = gates.check_word_bounds(
                        self.prose, chapter_words, tolerance)
                    continue
                # V7（writing.enrich_tail，缺省关）：补尾式扩写——只续写缺口（400-600 字），
                # 输出∝缺口；旧全量重写每轮输出整章且模型对「扩写」天然保守（每轮只加
                # 300-400 字、常需 2 轮）。续写完成后把「完整正文」固化进会话，保持
                # 「最近一条章正文消息」语义不变。
                if _enrich_tail:
                    gap = max(chapter_words - actual, 200)
                    tail_kw = dict(chapter_num=num, actual=actual, target=chapter_words,
                                   gap=gap,
                                   ending=self.prose[-400:],
                                   tic_blacklist=_tic_blacklist(proj),
                                   must_block=_must_block(proj, ctx.cfg),
                                   chapter_header=_chap_header(ctx, proj, num),
                                   project_header=project_header(proj))
                    _slot = genre_presets.stage_slot(_preset_id(proj), PHASE_ENRICH) or SLOT_WRITING
                    req = prompts.ENRICH_TAIL_PROMPT.format(**tail_kw)
                    ctx.last_prompt = req
                    # A4（v16 总案 5.3 定案）：tail 分支原设计单发直调（12 笔 in 中位 9k
                    # 独立单发签名）——补齐接线：会话可用时补尾作为会话追加轮（前缀命中
                    # 价），成功后废轮回滚、固化合并稿轮（「最近一条章正文消息」语义不变，
                    # 免正文双份）。会话不可用回退独立单发（原路径）。
                    t_tail = session.turn_count() if _session_usable(session) else None
                    try:
                        if t_tail is not None:
                            cont = _session_ask(ctx, session, SLOT_WRITING, req,
                                                label=f"字数补尾（会话轮）第 {enrich_rounds} 轮",
                                                phase=PHASE_ENRICH)
                        else:
                            cont = clean_llm_output(ctx.router.client(_slot).chat(
                                req, phase=PHASE_ENRICH))
                    except PipelineStopped:
                        raise
                    except LLMError as _e:
                        # 0.20.4 实测修正：扩写调用失败（如 OpenCode space-bunny 对
                        # 特定章尾内容的确定性 400 上游拒绝）不得杀章——字数不足本就
                        # 有「降级为建议」出口，异常路径汇入同一出口（保留原稿继续）。
                        ctx.log("warn", f"第 {num} 章 扩写调用失败（{_e}）——"
                                        "字数不足降级为建议，保留原稿继续")
                        break
                    cont = (cont or "").strip()
                    if cont and len(cont) >= gap * 0.35:
                        self.prose = self.prose.rstrip("\n") + "\n\n" + cont
                        if _session_usable(session):
                            try:
                                if t_tail is not None:
                                    session.rollback_to(t_tail)   # 补尾轮由合并稿轮替代
                                session.commit_turn(
                                    f"（字数补尾第 {enrich_rounds} 轮已并入，以下为并入后的完整本章正文）",
                                    self.prose)
                            except Exception:  # noqa: BLE001
                                pass
                    else:
                        ctx.log("warn", f"补尾产出过短（{len(cont)} 字），本轮回退全量扩写")
                        enrich_full_kw = dict(chapter_num=num, actual=actual,
                                              target=chapter_words, prose=self.prose,
                                              tic_blacklist=_tic_blacklist(proj),
                                              must_block=_must_block(proj, ctx.cfg),
                                              chapter_header=_chap_header(ctx, proj, num),
                                              project_header=project_header(proj))
                        rewritten = _rewrite_phase(ctx, session, SLOT_WRITING, PHASE_ENRICH,
                                                   prompts.ENRICH_PROMPT, enrich_full_kw,
                                                   prose=self.prose,
                                                   label=f"扩写(全量) 第{enrich_rounds}轮", num=num)
                        if rewritten.strip() and project.count_chars(rewritten) >= actual:
                            self.prose = rewritten
                    low_ok, high_ok, actual = gates.check_word_bounds(self.prose, chapter_words, tolerance)
                    continue
                enrich_kw = dict(chapter_num=num, actual=actual,
                                 target=chapter_words, prose=self.prose,
                                 tic_blacklist=_tic_blacklist(proj),
                                 must_block=_must_block(proj, ctx.cfg),
                                 chapter_header=_chap_header(ctx, proj, num),
                                 project_header=project_header(proj))
                rewritten = _rewrite_phase(ctx, session, SLOT_WRITING, PHASE_ENRICH,
                                           prompts.ENRICH_PROMPT, enrich_kw, prose=self.prose,
                                           label=f"扩写 第{enrich_rounds}轮", num=num)
                # 扩写稿健全性守卫：返回为空或比原稿更短 → 丢弃本轮结果（防越写越少）
                if rewritten.strip() and project.count_chars(rewritten) >= actual:
                    self.prose = rewritten
                low_ok, high_ok, actual = gates.check_word_bounds(self.prose, chapter_words, tolerance)
            if enrich_rounds:
                ctx.log("ok" if low_ok else "warn",
                        f"扩写后 {actual} 字" + ("，达标" if low_ok
                                                else f"，{enrich_rounds} 轮后仍不足，标记不阻断"))
            # C17/卡8-G1 字数预算断路器：首稿字数 > 目标×(1+容差)×N（writing.
            # word_overflow_breaker，出厂 3，可配；0/负值=关）→ 不进压缩/去味/审校：
            # 无效稿不得进闸门链烧 token（T3-1 病一「章章 10 倍稿」的止血保险丝）。
            # 直转 need_human + record 带 word_overflow；strict 策略经 resolve_failed
            # → auto_pause。断路即 return：trim 循环与本段尾部的断点保存一并跳过
            # （不把无效稿落成续跑断点）。
            # 0.21.0：防复读失控熔断（根治 book03 ch040 36K 字/789 段仅 23 唯一段事故）
            _is_runaway, _uniq_p, _tot_p, _uniq_r = gates.runaway_repeat_check(self.prose)
            if _is_runaway:
                ctx.log("error", f"第 {num} 章 防复读失控熔断：段落唯一率 {_uniq_r:.1%}"
                                 f"（{_uniq_p}/{_tot_p}）< 70%，隔离至 废弃/ 不写入正文")
                try:
                    from .volume_session import record_event as _rec
                    _rec(proj, "runaway_repeat", ch=int(num), uniq=_uniq_p,
                         total=_tot_p, ratio=_uniq_r)
                except Exception as _re:  # noqa: BLE001
                    ctx.log("warn", f"第 {num} 章 记录 runaway_repeat 事件失败：{_re}")
                try:
                    st.mark_chapter_need_human(proj, st.load_state(proj), num)
                except Exception as e:  # noqa: BLE001
                    ctx.log("warn", f"第 {num} 章 标记转人工失败（{e}）：下一轮会再次拦截本章")
                gates.resolve_failed(ctx, f"第 {num} 章疑似复读失控（唯一段比例 {_uniq_r:.1%}）", self.gr)
                self.word_overflow = True
                self.runaway_repeat = True
                return
            _breaker_n = _w_cfg.get("word_overflow_breaker", 3)
            try:
                _breaker_n = float(_breaker_n)
            except (TypeError, ValueError):
                _breaker_n = 3.0
            _breaker_cap = int(chapter_words * (1 + tolerance) * _breaker_n) \
                if _breaker_n and _breaker_n > 0 else 0
            if _breaker_cap and actual > _breaker_cap:
                ctx.log("error", f"第 {num} 章 G1 字数断路器：首稿 {actual} 字 > 断路器上限 "
                                 f"{_breaker_cap} 字（目标 {chapter_words}×(1+{tolerance:.0%})×"
                                 f"{_breaker_n:g}），跳过压缩/去味/审校直转人工（word_overflow）")
                try:
                    from .volume_session import record_event as _rec
                    _rec(proj, "word_overflow", ch=int(num), actual=int(actual),
                         target=int(chapter_words))
                except Exception as _re:  # noqa: BLE001
                    ctx.log("warn", f"第 {num} 章 记录 runaway_repeat 事件失败：{_re}")
                try:
                    st.mark_chapter_need_human(proj, st.load_state(proj), num)
                except Exception as e:  # noqa: BLE001
                    ctx.log("warn", f"第 {num} 章 标记转人工失败（{e}）：下一轮会再次拦截本章")
                gates.resolve_failed(ctx, f"第 {num} 章字数严重超标（{actual} 字 > 断路器上限 "
                                          f"{_breaker_cap} 字）", self.gr)
                self.word_overflow = True
                return
            # A13（v16 总案 5.3）：超标通道不再被扩写轮豁免——ch26 实测 enrich 后 3291 字
            # （超标 65%）无 trim 直进审校。trim 后仍超 ≥15% 允许一次二次压缩；仍不达
            # 打标观测（A9：trim ≥2 次的章是细纲预算行质量的观测样本）。
            trim_rounds = 0
            while not high_ok and trim_rounds < 2:
                trim_rounds += 1
                ctx.step(num, st.STEP_ENRICH)
                ctx.log("warn", f"第 {num} 章 字数超标（{actual} > 目标 {chapter_words}×{1 + tolerance:.0%}），"
                                + ("二次压缩…" if trim_rounds == 2 else "自动压缩…"))
                ctx.checkpoint()
                pre_prose, pre_actual = self.prose, actual
                cut_pct = max(5, int(100 * (1 - chapter_words * (1 + tolerance) / max(actual, 1))))
                t_trim = session.turn_count() if _session_usable(session) else 0
                trim_kw = dict(chapter_num=num, actual=actual, target=chapter_words,
                               cut_pct=cut_pct, prose=self.prose,
                               tic_blacklist=_tic_blacklist(proj),
                               must_block=_must_block(proj, ctx.cfg),
                               chapter_header=_chap_header(ctx, proj, num),
                               project_header=project_header(proj))
                rewritten = _rewrite_phase(ctx, session, SLOT_WRITING, PHASE_TRIM,
                                           prompts.TRIM_PROMPT, trim_kw, prose=self.prose,
                                           label="压缩" if trim_rounds == 1 else "压缩(二次)", num=num)
                new_low, new_high, new_actual = gates.check_word_bounds(
                    rewritten, chapter_words, tolerance)
                # C17 G1 最低压缩量守卫：压缩量 < 应压缩量（pre_actual×cut_pct%）的一半
                # 视为本轮失败，拒绝采纳——对照：扩写环有「越写越少即弃」守卫、审校修复环
                # 有「未改善即弃」，唯独 trim 是无条件采纳。空压缩稿同拒（原实现会把正文
                # 清空后按 high_ok 通过=空白章）。拒绝=回退原稿，该轮作废按 trim_over 打标。
                _expect_cut = pre_actual * cut_pct / 100.0
                if not rewritten.strip() or pre_actual - new_actual < _expect_cut / 2.0:
                    self.prose = pre_prose
                    low_ok, high_ok, actual = gates.check_word_bounds(
                        self.prose, chapter_words, tolerance)
                    if _session_usable(session):
                        session.rollback_to(t_trim)   # 压缩稿被否决 → 历史截断回压缩前
                    _why = "空稿" if not rewritten.strip() \
                        else f"压缩量 {max(pre_actual - new_actual, 0)} < 应压缩 {_expect_cut:.0f} 字的一半"
                    ctx.log("warn", f"第 {num} 章 压缩稿拒绝采纳（{_why}），已回退原稿"
                                    f"（{pre_actual} 字）")
                else:
                    self.prose = rewritten
                    low_ok, high_ok, actual = new_low, new_high, new_actual
                if not low_ok and actual < chapter_words * 0.6 and pre_actual <= chapter_words * 1.5:
                    # 压缩过度删减（低于下限带且 <60% 目标）且原稿未严重超标（≤150%）→
                    # 回退原稿，防章节被压残。0.23 二测实弹：qwen span 压缩把 2572 字压到
                    # 45 字——旧条件 `not high_ok` 恒假（high_ok 语义=未超上限，压残稿
                    # 必然"未超上限"），守卫从未生效，压残稿直接被"达标"收货。
                    self.prose, actual = pre_prose, pre_actual
                    low_ok, high_ok, _ = gates.check_word_bounds(
                        self.prose, chapter_words, tolerance)
                    if _session_usable(session):
                        session.rollback_to(t_trim)   # 压缩稿被否决 → 历史截断回压缩前
                    ctx.log("warn", f"压缩过度删减（{actual} 字低于下限带且 <60% 目标），"
                                    f"已回退原稿（{pre_actual} 字），打标 trim_over 交观测")
                    try:
                        from .volume_session import record_event as _rec
                        _rec(proj, "trim_over", ch=int(num), actual=int(actual))
                    except Exception:  # noqa: BLE001
                        pass
                    break   # 回退后再压只会重蹈：结束压缩循环，打标交人工/观测
                # 0.21.0 Q8：下限带过冲保护（防 2382→1660 类轻度过度压缩跌破下限带）
                _tl_ok, _tl_why = gates.trim_lower_bound_ok(pre_prose, self.prose, chapter_words, tolerance)
                if not _tl_ok:
                    self.prose, actual = pre_prose, pre_actual
                    low_ok, high_ok, _ = gates.check_word_bounds(
                        self.prose, chapter_words, tolerance)
                    if _session_usable(session):
                        session.rollback_to(t_trim)
                    ctx.log("warn", f"第 {num} 章 {_tl_why}，已回退压缩前稿件")
                    break
                if high_ok and low_ok:
                    ctx.log("ok", f"压缩后 {actual} 字，达标")
                elif not low_ok:
                    ctx.log("warn", f"压缩后 {actual} 字，低于下限带（目标 {chapter_words} "
                                    f"×{1 - tolerance:.0%}），不判达标")
                else:
                    try:
                        from .volume_session import record_event as _rec
                        _rec(proj, "trim_over", ch=int(num), actual=int(actual))
                    except Exception:  # noqa: BLE001
                        pass
                    # C17：trim_over 打标从 warn 升 error（压缩链到头仍未收敛=预算行质量
                    # 事故，与「字数不足 warn 不阻断」分居两个严重级）
                    ctx.log("error", f"压缩 {trim_rounds} 轮后仍超标（{actual} 字），打标观测（trim_over）")
        # 断点保存（方案 H）：草稿即文件——此后扫描/去味/审校/定稿任何位置停止，
        # 重启都从盘上这份草稿继续，不再整章重写
        project.write_file(project.chapter_draft_path(proj, num), self.prose)
        st.save_chapter_step(proj, num, step_done="enrich",
                             draft_path=self.draft_rel, votes=self.saved_votes, outline_fp=self.outline_fp)
        # W-3 里程碑①：与草稿同步把卷栈落一次盘（此后崩在扫描/去味/审校都不用重打整卷）
        _save_session_checkpoint(ctx, session, "enrich 后")

    def _mc_scan(self) -> None:
        """③ AI 味本地扫描（零成本）+ ③.5 决策门 G6（回退=阻断降建议、跳过去味）"""
        ctx = self.ctx
        num = self.num
        max_deslop_rounds = self.max_deslop_rounds
        gr = self.gr
        self.skip_scan_deslop = self.resume_at in ("deslop", "review", "finalize")
        self.blocking, self.advisory = ([], []) if self.skip_scan_deslop else ([], [])
        ctx.step(num, st.STEP_SCAN)
        self.blocking, self.advisory = ([], []) if self.skip_scan_deslop \
            else gates.scan_deslop(self.prose, proj=self.proj)   # P4/C1b：书级白名单接线
        gr.blocking_findings, gr.advisory_findings = self.blocking, self.advisory
        # 卡6S：改前基线度量读数（纯本地零 token，随章记录落盘；去味收尾会覆盖为定稿读数）
        try:
            gr.metrics = deslop_metrics.compute_metrics(
                self.prose, list(self.blocking) + list(self.advisory))
        except Exception:  # noqa: BLE001
            gr.metrics = {}
        ctx.log("info", "第 %d 章 本地扫描：阻断 %d 处 / 建议 %d 处%s"
                % (num, len(self.blocking), len(self.advisory), "（断点续跑：跳过扫描与去味）" if self.skip_scan_deslop else ""))

        # ---- ③.5 决策门 G6：扫描完成后（T4.1 内侧门；回退=保留原稿跳过去味）----
        self.deslop_extra_text = ""
        g6_idea = ""
        if not self.skip_scan_deslop:
            g6_idea = ctx.gate("G6", f"AI 味扫描完成：阻断 {len(self.blocking)} / 建议 {len(self.advisory)}"
                                 f"（下一步去味改写，最多 {max_deslop_rounds} 轮）", chapter=num)
        if g6_idea is None:
            g6_idea = ctx.consume_gate_idea()   # 回退想法就地消费，防串章
            ctx.log("warn", f"G6 回退：保留原稿继续（{len(self.blocking)} 处阻断按人工裁决保留，跳过去味）")
            self.advisory = self.advisory + self.blocking
            self.blocking = []
            gr.blocking_findings, gr.advisory_findings = self.blocking, self.advisory
        elif g6_idea:
            self.deslop_extra_text = f"\n【人工补充要求（G6 想法）】{g6_idea}"

    def _mc_deslop(self) -> None:
        """④ 去味改写（仅阻断级触发，≤max_deslop_rounds 轮）+ ④.4 决策门 G7（回退=还原去味前文本）"""
        ctx = self.ctx
        num = self.num
        proj = self.proj
        session = self.session
        _w_cfg = self._w_cfg
        max_deslop_rounds = self.max_deslop_rounds
        skip_scan_deslop = self.skip_scan_deslop
        deslop_extra_text = self.deslop_extra_text
        gr = self.gr
        pre_deslop_prose = self.prose   # G7 回退还原点
        pre_deslop_turns = session.turn_count() if _session_usable(session) else 0
        rounds = 0
        # C23/卡7 must 机器复扫闭环：带 pattern 的 must 规则集进循环前取一次（章内不变；
        # scan_proj 同款过滤，只省每轮重复读盘）。空集=双复扫整体跳过——零 must 规则的
        # 书零开销、prompt 字节不变；规则读盘异常视同空集（fail-open，不致回退风暴）。
        try:
            _must_rules = [r for r in project.regex_rules(proj, "logic")
                           if (r.get("level") or "") == "must"
                           and (r.get("pattern") or "").strip()]
        except Exception as _e:  # noqa: BLE001
            _must_rules = []
            ctx.log("info", f"must 复扫规则读取失败（按无 must 规则跳过双复扫）：{_e}")
        _must_new_total = 0   # 复扫累计「本轮改写新引入」的违规数（卡6S guard 出口）
        _round_tics = []      # 3-gram 防复用黑名单（会话级不落盘，只进去味 prompt）
        # 调整五（writing.deslop_pinned，缺省关）：命中段 ≤2 处走定点修复——只输出
        # 替换段全文（无 JSON 编辑列表），本地拼回；不适定自动回退整章重写。
        # Q2-c（0.20.4）：去味卡片制缺省开（deslop_cards=True → 走卡路径，上限 6 段）；
        # 旧定点档 deslop_pinned 显式开时同路径（上限 2）。两者都关 = 整章重写旧路径。
        _deslop_pinned_on = (bool(_w_cfg.get("deslop_pinned", False))
                             or bool(_w_cfg.get("deslop_cards", True)))
        # 调整一（writing.instruction_in_head）：去味改写原则段已在卷级冻结头时，
        # 整章重写轮剥掉同段（定点修复模板自身不带该段，无需瘦身）。
        _deslop_strip = prompts.deslop_static_rules() \
            if (bool(_w_cfg.get("instruction_in_head", False)) and not _deslop_pinned_on) else ""
        while self.blocking and rounds < max_deslop_rounds:
            rounds += 1
            ctx.step(num, st.STEP_DESLOP)
            ctx.log("warn", f"第 {num} 章 阻断 {len(self.blocking)} 处 → 去味改写（第 {rounds} 轮）…")
            ctx.checkpoint()
            pre_round_prose = self.prose
            t_round = session.turn_count() if _session_usable(session) else 0
            rewritten = ""
            if _deslop_pinned_on:
                rewritten = _deslop_pinned_rewrite(ctx, session, self.prose, self.blocking, self.advisory, num)
            if not rewritten:
                findings_text = deslop.findings_to_prompt_text(self.blocking + self.advisory) + deslop_extra_text
                _tic_txt = _tic_blacklist(proj)
                if _round_tics:
                    _tic_txt += ("\n改写防复用（上一轮产出中高频复现的片段，本轮不得再次复用，"
                                 "换句法或干脆弃用）：" + "、".join(_round_tics))
                deslop_kw = dict(findings=findings_text, prose=self.prose,
                                 tic_blacklist=_tic_txt,
                                 must_block=_must_block(proj, ctx.cfg),
                                 chapter_header=_chap_header(ctx, proj, num),
                                 project_header=project_header(proj))
                try:
                    rewritten = _rewrite_phase(ctx, session, SLOT_WRITING, PHASE_DESLOP,
                                               prompts.DESLOP_REWRITE_PROMPT, deslop_kw, prose=self.prose,
                                               label=f"去味改写 第{rounds}轮",
                                               strip_static=_deslop_strip,
                                               strip_replacement="（改写原则见系统「去味改写规则」"
                                                                 "（卷级冻结），本步照常执行。）", num=num)
                except PipelineStopped:
                    raise
                except LLMError as _e:
                    # 0.20.4 实测修正：去味调用失败（通道上游对含正文请求的间歇 400）
                    # 不得杀章——保留原稿、阻断照留、走既有「待修」出口。
                    ctx.log("warn", f"第 {num} 章 去味调用失败（{_e}）——保留原稿"
                                    "继续（阻断转待修）")
                    rewritten = ""
            if rewritten.strip() and _must_rules:
                # C23 采纳前双复扫（卡7）：deslop 规则复扫在下方 scan_deslop，这里补
                # must 契约指纹复扫——改写稿「新引入」must 违规 = 本轮改写更糟（trim
                # 最低压缩量守卫同哲学），拒绝采纳：回退本轮、烧掉一个轮次并入
                # max_deslop_rounds 熔断（不另起自动重试环，与 ±20% 字数纪律不拉扯）。
                _must_before = mustscan.violation_keys(
                    mustscan.check_patterns(pre_round_prose, _must_rules))
                _must_after = mustscan.violation_keys(
                    mustscan.check_patterns(rewritten, _must_rules))
                _new_breaches = _must_after - _must_before
                if _new_breaches:
                    _must_new_total += len(_new_breaches)
                    if _session_usable(session):
                        session.rollback_to(t_round)   # 改写稿被否决 → 历史不留坏正文轮
                    try:
                        from .volume_session import record_event as _rec
                        _rec(proj, "rewrite_retry", ch=int(num), round=rounds,
                             new_must=len(_new_breaches))
                    except Exception:  # noqa: BLE001
                        pass
                    ctx.log("warn", f"第 {num} 章 must 新增违规 {len(_new_breaches)} 条"
                                    f"（去味第 {rounds} 轮改写稿拒绝采纳，回退本轮，"
                                    f"剩余轮次 {max_deslop_rounds - rounds}）")
                    _round_tics = list(dict.fromkeys(
                        _round_tics + _high_freq_new_trigrams(pre_round_prose, rewritten)))
                    self.blocking, self.advisory = gates.scan_deslop(self.prose, proj=proj)
                    gr.blocking_findings, gr.advisory_findings = self.blocking, self.advisory
                    continue
            # 0.23 二测阻断修复：改写稿长度骤减守卫（与 bridge 修复稿健全性守卫同哲学）——
            # qwen 去味改写把 2239 字换成 35 字被直接采纳（原守卫只查非空）。改写稿
            # < max(300, 原稿×50%) = 毁稿式重写：拒绝采纳回退本轮（烧轮次，不另起重试）。
            _min_keep = max(300, int(len(pre_round_prose) * 0.5))
            if rewritten.strip() and len(rewritten) < _min_keep:
                if _session_usable(session):
                    session.rollback_to(t_round)
                try:
                    from .volume_session import record_event as _rec
                    _rec(proj, "rewrite_retry", ch=int(num), round=rounds, new_must=0)
                except Exception as _re:  # noqa: BLE001
                    ctx.log("warn", f"第 {num} 章 记录 runaway_repeat 事件失败：{_re}")
                ctx.log("warn", f"第 {num} 章 改写稿长度骤减（{len(pre_round_prose)}→"
                                f"{len(rewritten)} 字，低于保全下限 {_min_keep}），"
                                f"拒绝采纳回退本轮（剩余轮次 {max_deslop_rounds - rounds}）")
                _round_tics = list(dict.fromkeys(
                    _round_tics + _high_freq_new_trigrams(pre_round_prose, rewritten)))
                self.blocking, self.advisory = gates.scan_deslop(self.prose, proj=proj)
                gr.blocking_findings, gr.advisory_findings = self.blocking, self.advisory
                continue
            if rewritten.strip():
                self.prose = rewritten
                _round_tics = list(dict.fromkeys(
                    _round_tics + _high_freq_new_trigrams(pre_round_prose, rewritten)))
            elif _session_usable(session):
                session.rollback_to(t_round)   # 空改写稿不采纳 → 历史不留坏正文轮
            self.blocking, self.advisory = gates.scan_deslop(self.prose, proj=proj)
            gr.blocking_findings, gr.advisory_findings = self.blocking, self.advisory
        gr.deslop_rounds_used = rounds
        if self.blocking:
            gates.resolve_failed(ctx, f"第 {num} 章去味未通过（{len(self.blocking)} 处阻断）", gr)
        else:
            gr.final_status = "pass"
            if rounds:
                ctx.log("ok", f"第 {num} 章 去味完成，复扫通过")

        # ---- ④.4 决策门 G7：去味完成后（T4.1 内侧门；回退=保留原稿=还原去味前文本）----
        g7_idea = "" if skip_scan_deslop else ctx.gate("G7", f"去味改写完成：{rounds} 轮 · 复扫{'通过' if not self.blocking else f'仍 {len(self.blocking)} 处阻断'}"
                                 f"（当前 {project.count_chars(self.prose)} 字，下一步审校）", chapter=num)
        if g7_idea is None:
            g7_idea = ctx.consume_gate_idea()   # 回退想法就地消费，防串章
            ctx.log("warn", "G7 回退：保留去味前原稿继续")
            if rounds and self.prose != pre_deslop_prose:
                _archive_inner_rollback(ctx, proj, num, "G7", self.prose)   # 去味稿归档
                self.prose = pre_deslop_prose                                # 还原原稿
                if _session_usable(session):
                    session.rollback_to(pre_deslop_turns)   # 历史截断回去味前，正文消息与实际一致
                # C23 对账断言：还原原稿语义下 must_after ⊆ must_before 恒成立——
                # 违背即复扫/回退链有 bug，出声告警交人工（不阻断，fail-open）。
                if _must_rules:
                    try:
                        _mk_pre = mustscan.violation_keys(
                            mustscan.check_patterns(pre_deslop_prose, _must_rules))
                        _mk_now = mustscan.violation_keys(
                            mustscan.check_patterns(self.prose, _must_rules))
                        if not _mk_now <= _mk_pre:
                            ctx.log("warn", f"G7 对账异常：还原后 must 违规集合不是原稿子集"
                                            f"（新增 {len(_mk_now - _mk_pre)} 条）——请人工复核正则规则")
                    except Exception:  # noqa: BLE001
                        pass
                self.blocking, self.advisory = gates.scan_deslop(self.prose, proj=proj)
                gr.blocking_findings, gr.advisory_findings = self.blocking, self.advisory
                gr.deslop_rounds_used = 0
            if self.blocking:
                ctx.log("warn", f"G7：原稿 {len(self.blocking)} 处阻断按人工裁决保留（降级为建议）")
                gr.advisory_findings = gr.advisory_findings + self.blocking
                gr.blocking_findings = self.blocking = []
                gr.final_status = "pass"   # 人工裁决保留原稿 = 本步通过
        elif g7_idea:
            _store_inner_gate_idea(ctx, proj, num, "G7", g7_idea)

        # 卡6S/卡7：去味收尾度量读数（覆盖 _mc_scan 的改前基线，随章记录落盘可横向
        # 对比改写前后）+ guard 护栏读数（字数保持率/段落变化/must 新增违规累计）。
        try:
            gr.metrics = deslop_metrics.compute_metrics(
                self.prose, list(self.blocking) + list(self.advisory))
            _guard = deslop_metrics.compute_guard(pre_deslop_prose, self.prose,
                                                  new_must_violations=_must_new_total)
            if isinstance(gr.metrics.get("guard"), dict):
                gr.metrics["guard"].update(_guard)
            else:
                gr.metrics["guard"] = _guard
        except Exception:  # noqa: BLE001
            pass

    def _mc_review(self) -> None:
        """④.5 审校（v2 6 维，投票/修复环/断点补票）+ W-3 里程碑② + ④.9 决策门 G8（回退=还原审校前文本）"""
        ctx = self.ctx
        num = self.num
        proj = self.proj
        session = self.session
        resume_at = self.resume_at
        saved_votes = self.saved_votes
        draft_rel = self.draft_rel
        outline_fp = self.outline_fp
        gates_cfg = self.gates_cfg
        gr = self.gr
        # 断点续跑（方案 H）：停在审校中途时，已投票数从 chapter_step 恢复，只补投剩余的票
        skip_review = resume_at in ("review", "finalize")
        verdict_review, blocking_review, review_ran = "", [], False
        pre_review_prose = self.prose   # G8 回退还原点
        review_enabled = gates_cfg.get("review_enabled", True)
        post_review_turns = session.turn_count() if _session_usable(session) else 0
        review_mode = str(gates_cfg.get("review_mode") or "auto").strip().lower()
        manual_review = review_enabled and review_mode == "manual"
        if manual_review:
            review_ran = not skip_review
            if skip_review:
                ctx.log("info", f"第 {num} 章 断点续跑：审校已完成，跳过（进入定稿）")
            else:
                ctx.stream_stage(f"人工审校 第{num}章")
                blocking_review, advisory_review, verdict_review, self.prose = _author_review_entry(
                    ctx, num, self.prose,
                    pre_review_prose=pre_review_prose, session=session,
                    post_review_turns=post_review_turns, gr=gr, gates_cfg=gates_cfg)
                post_review_turns = session.turn_count() if _session_usable(session) else 0
        elif review_enabled and slot_connection(ctx.cfg, SLOT_REVIEW):
            # resume="review" = 审校与 G8 都已走完 → 一并跳过，不二次问门
            review_ran = not skip_review
            if skip_review:
                ctx.log("info", f"第 {num} 章 断点续跑：审校已完成，跳过（进入定稿）")
            else:
                ctx.stream_stage(f"审校 第{num}章")
                blocking_review, advisory_review, verdict_review = _chapter_review(
                    ctx, num, self.prose, done_votes=saved_votes, session=session,
                    vote_saver=lambda pl: st.save_chapter_step(
                        proj, num, step_done="deslop", draft_path=draft_rel, votes=pl,
                        outline_fp=outline_fp))
                post_review_turns = session.turn_count() if _session_usable(session) else 0
                gr.review_blocking = blocking_review

            def _demote_word_block():
                """全 [字数] 阻塞 → 降级建议：修复 prompt 有 ±5% 纪律扩不了字数，强修只会原地打转（#37 教训）"""
                nonlocal blocking_review, advisory_review, verdict_review
                ctx.log("warn", f"第 {num} 章 字数不足（{blocking_review[0]}）：字数问题不走修复环，降级为建议"
                                "（请手动扩写或调高扩写轮数）")
                advisory_review = list(advisory_review) + [str(b) for b in blocking_review]
                try:
                    st.save_review_findings(proj, st.load_state(proj), num, "PASS_WITH_NOTES",
                                            [{"dim": "D_PLOT", "level": "marginal", "text": str(b),
                                              "quote": "", "root_layer": "ROOT_PROSE", "line": ""}
                                             for b in blocking_review],
                                            [], advisory_review)
                except Exception as e:  # noqa: BLE001
                    ctx.log("warn", f"第 {num} 章 带保留通过结论落盘失败（{e}）：待修汇总可能缺此章")
                blocking_review, verdict_review = [], "PASS_WITH_NOTES"
                gr.review_blocking = []   # 0.20.5：判定口径唯一——降级后档案同步清零

            if blocking_review and all(str(b).startswith("[字数]") for b in blocking_review):
                _demote_word_block()
            # A2（0.20.3）大纲覆盖拒收：directive.must_cover_nodes 对照正文（确定性
            # 零 LLM）。缺失≥1 → 合成一条阻塞票（带缺失清单）走既有 REJECT 修复环：
            # findings 进 REVIEW_FIX、verdict 记 REJECT、连续拒收受 review_max_rounds
            # 既有上限约束（不另起环）；修复后仍缺 → 走既有「轮尽标 human +
            # resolve_failed」收口。人工审校/断点跳审路径不在此列（人工裁决优先）。
            # 0.21.0（A2 终判收口）：B5 ch135/136 实测表明带 `|` 的长节点字面 AND
            # 同样造成高误报及 review_findings.json 与 history/md 状态撕裂；统一降为 advisory，
            # 仅记录建议不合成硬阻塞票（与 0.20.5 抽象节点处理一致）。
            _split_nodes, _unsplit_nodes = _cover_nodes_diagnosis(getattr(self, "directive", None))
            if _unsplit_nodes:
                ctx.log("info", f"第 {num} 章 大纲覆盖：{len(_unsplit_nodes)} 个抽象节点"
                                f"不可机械判定，降为建议（例：{_unsplit_nodes[0][0][:30]}）")
            _cov_missing = _missing_cover_nodes(getattr(self, "directive", None), self.prose)
            if _cov_missing:
                _cov_note = _coverage_finding(_cov_missing)
                advisory_review = list(advisory_review) + [_cov_note]
                ctx.log("info", f"第 {num} 章 大纲覆盖建议：{len(_cov_missing)} 个节点未逐字命中"
                                f"（首项：{_cov_missing[0][:40]}），仅记建议不阻断")
            review_rounds = 0
            # v2 反馈环触发：verdict == REJECT/REJECT-HARD 且未达轮数熔断（N-06：上限由配置真实生效，地板 1）
            max_review_rounds = _review_round_cap(gates_cfg)
            while blocking_review and review_rounds < max_review_rounds:
                if all(str(b).startswith("[字数]") for b in blocking_review):
                    _demote_word_block()
                    break
                review_rounds += 1
                prev_n = len(blocking_review)
                ctx.step(num, st.STEP_REVIEW)
                ctx.log("warn",
                        f"第 {num} 章 6 维审校 {verdict_review} → 修复（第 {review_rounds} 轮，上限 {max_review_rounds} 轮）· 阻塞 {prev_n} 处")
                ctx.checkpoint()
                # v2 反馈环：若 REJECT 且 review_rounds >= 2 → 调 ROOT_CAUSE_PROMPT 重新生成问题列表
                if verdict_review in ("REJECT", "REJECT-HARD") and review_rounds >= 2:
                    try:
                        issues = (getattr(ctx, "review_v2", None)
                                  or parse_final_review_v2(ctx.review_raw or "")).get("items", [])
                        anchors = prompts.build_upstream_anchors(proj, num)
                        issues_brief = prompts.build_issues_brief(issues)
                        root_prompt = prompts.ROOT_CAUSE_PROMPT.format(
                            issues_brief=issues_brief,
                            upstream_anchors=anchors,
                        )
                        ctx.last_prompt = root_prompt
                        _snap_prompt(ctx, PHASE_ROOT_CAUSE, num)   # E1：根因溯源轮快照
                        root_result = clean_llm_output(
                            ctx.router.client(SLOT_REVIEW).chat_stream(
                                root_prompt, on_chunk=ctx.stream_chunk,
                                temperature=gates_cfg.get("review_temperature", 0.2),
                                phase=PHASE_ROOT_CAUSE
                            )
                        )
                        # 记录根因
                        try:
                            st.append_review_chain(proj, st.load_state(proj), num,
                                                   issues, [root_result[:200]],
                                                   verdict_review, review_rounds)
                        except Exception as e:  # noqa: BLE001
                            ctx.log("warn", f"第 {num} 章 根因链落盘失败（{e}）：「详见 review_chain」不成立")
                        ctx.log("info", f"第 {num} 章 根因溯源完成（{len(issues)} issue · 详见 review_chain）")
                    except Exception as e:
                        ctx.log("warn", f"第 {num} 章 根因溯源失败：{e}")
                # 普通修改（v1 REVIEW_FIX_PROMPT + worst_segment_quotes）
                fix_kwargs = dict(chapter_num=num, findings="\n".join(blocking_review), prose=self.prose,
                                  project_header=project_header(proj),
                                  chapter_header=_chap_header(ctx, proj, num))
                t_fix = session.turn_count() if _session_usable(session) else 0
                rewritten = _rewrite_phase(ctx, session, SLOT_REVIEW, PHASE_REVIEW_FIX,
                                           prompts.REVIEW_FIX_PROMPT, fix_kwargs, prose=self.prose,
                                           label=f"审校修改 第{review_rounds}轮", num=num)
                # 修复稿健全性守卫（真机缺陷修复：模型可能返回 ===REVISIONS=== 修订计划
                # 而非改后正文；采纳会把整章替换成指令清单，且空文本复检阻塞更少被误判改善）
                looks_like_plan = rewritten.lstrip().startswith("===")
                too_short = len(rewritten.strip()) < max(300, int(len(self.prose) * 0.5))
                if not rewritten.strip() or looks_like_plan or too_short:
                    if _session_usable(session):
                        session.rollback_to(t_fix)   # 修复稿被否决 → 历史截断，正文消息不指向废稿
                    ctx.log("warn", f"第 {num} 章 审校修复返回非正文"
                                    f"（{'空' if not rewritten.strip() else '修订计划' if looks_like_plan else '长度骤减'}），保留原稿")
                    break
                # 回滚保护：修复后复扫，未改善（阻塞不减反增）则保留原稿
                # 复扫只投 review_votes_recheck 票（默认 1）控成本——修复环内不做全量投票
                new_blocking, new_advisory, new_verdict = _chapter_review(
                    ctx, num, rewritten, session=session,
                    votes=max(1, int(gates_cfg.get("review_votes_recheck", 1))))
                # 0.21.0：覆盖节点改为建议口径，修复环不再用字面 AND 合成阻塞票
                _cov_missing2 = _missing_cover_nodes(getattr(self, "directive", None), rewritten)
                if _cov_missing2:
                    new_advisory = list(new_advisory) + [_coverage_finding(_cov_missing2)]
                if len(new_blocking) < prev_n:
                    self.prose = rewritten
                    blocking_review, advisory_review, verdict_review = new_blocking, new_advisory, new_verdict
                    gr.review_blocking = new_blocking
                else:
                    if _session_usable(session):
                        session.rollback_to(t_fix)   # 修复稿未改善被否决 → 同步截断修复稿与复检轮
                    ctx.log("warn", f"第 {num} 章 审校修复未改善（{prev_n}→{len(new_blocking)} 处），保留原稿")
                    blocking_review = new_blocking
                    gr.review_blocking = new_blocking
                    break
            gr.review_rounds_used = review_rounds
            # 0.20.5：唯一真相源——档案里的阻塞数一律以最终 blocking_review 为准。
            # 0.20.4 实测：字数降级后 blocking_review=[] 而 gr.review_blocking 仍留 1 条，
            # 导致「PASS(fail=0)」与「review_blocking=1 / needs_fix」并存（L30 ch1）。
            gr.review_blocking = list(blocking_review)
            if blocking_review:
                # 3 次不收敛 → 标 human
                if review_rounds >= max_review_rounds:
                    try:
                        st.mark_chapter_need_human(proj, st.load_state(proj), num)
                        ctx.log("warn",
                                f"第 {num} 章 审校 {review_rounds} 轮后仍 {len(blocking_review)} 处阻塞 → 标 chapter_need_human，跳过本轮")
                    except Exception as e:  # noqa: BLE001
                        ctx.log("error", f"第 {num} 章 标记转人工失败（{e}）：下一轮会再次拦截本章")
                else:
                    ctx.log("warn", f"第 {num} 章 审校 {review_rounds} 轮后仍有 {len(blocking_review)} 处阻塞")
                gates.resolve_failed(ctx, f"第 {num} 章审校未通过（{len(blocking_review)} 处阻塞）", gr)
                _save_review_findings(proj, num, blocking_review, verdict=verdict_review)
            elif review_rounds:
                _save_review_findings(proj, num, [], verdict=verdict_review)
                ctx.log("ok", f"第 {num} 章 审校通过（复检 {review_rounds} 轮 · verdict={verdict_review}）")
            else:
                _save_review_findings(proj, num, [], verdict=verdict_review or "PASS")
                ctx.log("ok", f"第 {num} 章 审校通过（verdict={verdict_review or 'PASS'}）")
        else:
            ctx.log("info", "审校已跳过（未启用或审校槽未绑定连接）")

        # W-3 里程碑②：审校与修复环的轮次先落盘（G8 若要回退，rollback_to 自己会重写持久层）
        _save_session_checkpoint(ctx, session, "审校后")

        # ---- ④.9 决策门 G8：审校完成后（T4.1 内侧门；回退=保留原稿=还原审校前文本）----
        # 人工审校模式下 G8 门已由人工审校循环承担，不再二次弹门
        if review_ran and not manual_review:
            g8_idea = ctx.gate("G8", f"审校完成：verdict {verdict_review or 'PASS'} · 阻塞 {len(blocking_review)} 处"
                                     f"（下一步定稿落库，G9 仍会把关）", chapter=num)
            if g8_idea is None:
                g8_idea = ctx.consume_gate_idea()   # 回退想法就地消费，防串章
                ctx.log("warn", "G8 回退：保留审校前原稿继续")
                if self.prose != pre_review_prose:
                    _archive_inner_rollback(ctx, proj, num, "G8", self.prose)   # 审校修改稿归档
                    self.prose = pre_review_prose                                # 还原原稿
                if _session_usable(session):
                    # 历史截回「首轮审校票固化后」：修复稿轮次作废，正文消息与还原稿一致
                    session.rollback_to(post_review_turns)
                if blocking_review:
                    ctx.log("warn", f"G8：{len(blocking_review)} 处审校阻塞按人工裁决保留（定稿照常进行，G9 把关）")
                    gr.review_blocking = []
                    gr.final_status = "pass"
            elif g8_idea:
                _store_inner_gate_idea(ctx, proj, num, "G8", g8_idea)

    def _mc_finalize(self) -> dict:
        """⑤ 定稿落库：正文+版本快照+追踪四文件+摘要链+设定清算+语料滚动+断点收尾。返回章节记录"""
        ctx = self.ctx
        num = self.num
        proj = self.proj
        # Q1-c（0.20.4）：本段全部是记账相位——统一脱离卷会话（膨胀栈不再拖累记账；
        # 独立单发路径既有字节行为接管）。草稿/改写相位的 self.session 不受影响。
        session = _bk_session(ctx, self.session)
        _w_cfg = self._w_cfg
        gr = self.gr
        prose = self.prose   # 本段只读（定稿不改写正文），局部别名保持段体逐字
        # 断链②（10-14 深审）：正文卫生——写盘/版本快照/追踪之前先剥掉章标题之前的
        # 模型自述块（实测第 3/5/6 章首行是「这是一个针对…去AI味改写」类工程语），
        # 再跑生成退化检测。清洗后的文本即本章的规范正文，全部下游（落库/追踪/摘要/
        # 字数/钩子）看到的是同一份。
        _clean, _meta_stripped = gates.strip_meta_preamble(prose)
        if _meta_stripped:
            _cut = len(prose) - len(_clean)
            ctx.log("warn", f"第 {num} 章 正文卫生：剥除章标题前的模型自述 {_cut} 字")
            try:
                from . import ledger_view
                ledger_view.report_anomaly(
                    "meta_preamble_stripped", "warn", ch=int(num),
                    msg=f"第 {num} 章定稿剥除模型自述 {_cut} 字（写盘前）")
            except Exception as e:  # noqa: BLE001
                ctx.log("warn", f"第 {num} 章 正文卫生落账失败（不阻断）：{e}")
            prose = _clean
        for _deg in gates.degeneration_findings(prose):
            ctx.log("warn", f"第 {num} 章 生成退化信号[{_deg.rule}]：{_deg.message}")
            if _deg.rule == "degeneration-metaleak":
                # 清洗只处理「章标题之前的自述块」；正文中段仍出现工程语 ⇒ 必须落账
                try:
                    from . import ledger_view
                    ledger_view.report_anomaly(
                        "degeneration_metaleak", "warn", ch=int(num),
                        msg=f"第 {num} 章定稿仍含元泄漏：{_deg.message[:120]}")
                except Exception as e:  # noqa: BLE001
                    ctx.log("warn", f"第 {num} 章 元泄漏落账失败（不阻断）：{e}")
        # 记账相位结果（True=写成功 / False=尝试且失败 / 缺键=没尝试）；
        # 段末由 _accounting_tally 结算——见 10-09 深审断链①。
        _acct = {}
        # ---- ⑤ 定稿落库：正文 + 追踪四文件 + 摘要链 ----
        ctx.step(num, st.STEP_FINALIZE)
        title = ""
        m = re.search(r"^#+\s*第\s*\d+\s*章[：: ]*\s*(.+)", prose, re.M)
        if m:
            title = m.group(1).strip()
        # 0.21.0：防复读失控稿直接隔离至 废弃/，绝不污染 正文/ 或触发追踪/摘要写回
        if self.runaway_repeat:
            _qpath = os.path.join(proj, "废弃", f"第{num:03d}章_复读失控.md")
            project.write_file(_qpath, prose)
            ctx.log("warn", f"第 {num} 章 复读失控稿已隔离 → 废弃/第{num:03d}章_复读失控.md")
            gr.word_actual = project.count_chars(prose)
            st.clear_chapter_step(proj, num)
            record = {"num": num, "title": title, **gr.to_record(),
                      "word_overflow": True, "runaway_repeat": True}
            return record
        # 0.21.0 Q4/Q5：自动剥除章内逐字重复长段与提示词泄漏行、拆分超长砖墙段、重名章自动去重
        prose, _hyg_actions = gates.hygiene_auto_clean(prose)
        if _hyg_actions:
            ctx.log("warn", f"第 {num} 章 正文自动清洗 {len(_hyg_actions)} 处：{'；'.join(_hyg_actions[:4])}")
        prose, _split_n = gates.split_brick_wall_paragraphs(prose)
        if _split_n:
            ctx.log("info", f"第 {num} 章 长砖墙切分：新增 {_split_n} 个自然段断点")
        title, _title_renamed = gates.disambiguate_dup_title(proj, num, title)
        if _title_renamed:
            prose = gates.rewrite_heading_title(prose, num, title)
            ctx.log("warn", f"第 {num} 章 检测到跨章重名，已同步消歧文件名与正文标题为「{title}」")
        # 0.21.0：独立卫生观测（章内重复长段/提示词泄漏/身体微动作密集/重名章）
        for _hyg in gates.hygiene_findings(prose, proj=proj, num=num, title=title):
            ctx.log("warn", f"第 {num} 章 卫生提示[{_hyg.rule}]：{_hyg.message}")
        for _rnote in gates.check_paragraph_rhythm(prose):
            ctx.log("info", f"第 {num} 章 节奏提示：{_rnote}")
        # 0.21.0 G6/Q6/Q8/G7：确定性 L0 禁区/冻结表/硬属性/题材核心词/字数双带/三维顾问
        try:
            from . import l0_constraints as _l0c, contracts as _contracts
            _dir = getattr(self, "directive", None)
            _fz = getattr(_dir, "forbidden_zones", None) or []
            _ents = getattr(_dir, "key_entities", None) or []
            _l0_hits = (_l0c.check_forbidden_zones(_fz, prose)
                        + _l0c.check_frozen_facts(getattr(self, "outline", ""), prose, _ents)
                        + _l0c.check_hard_attrs(proj, prose))
            _genre = project.read_idea_info(proj).get("genre", "")
            _l0_hits += _l0c.check_genre_core_words(_genre, prose)
            for _lh in _l0_hits:
                ctx.log("warn" if _lh["level"] != "fail" else "error",
                        f"第 {num} 章 L0约束[{_lh['rule']}]：{_lh['message']}")
            if _ents:
                _l0c.update_entity_payout(proj, num, prose, _ents)
            _wdb = gates.check_word_double_band(prose, self.chapter_words)
            if _wdb["status"] != "ok":
                ctx.log("info", f"第 {num} 章 字数双带[{_wdb['status']}]：{_wdb['message']}")
            _qd = _contracts.quality_dimensions_advisory(prose, getattr(self, "outline", ""))
            for _qn in _qd.get("notes") or []:
                ctx.log("info", f"第 {num} 章 质量顾问：{_qn}")
        except Exception as _l0e:  # noqa: BLE001
            ctx.log("warn", f"第 {num} 章 L0 约束检查失败（不阻断）：{_l0e}")
        chapter_path = project.get_chapter_path(proj, num, title)
        # 保存驱动版本体系：定稿落库归档（重写场景归档旧正文；首版则存 v1=定稿）
        old_text = project.read_file(chapter_path)
        if not versions.list_versions(proj, num):
            # 首版：定稿内容本身即 v1（AI 的"保存"动作）
            versions.snapshot(proj, num, prose, versions.SOURCE_FINALIZE)
        elif old_text and old_text != prose:
            versions.snapshot(proj, num, old_text, versions.SOURCE_REREWRITE)
            # B4（0.20.3）伏笔推进回补接线（WA4 补链）：章重写（旧稿在场且内容
            # 有变）时撤销本章按旧稿登记的伏笔推进——后续章已接续推进/已回收的
            # 不动状态，该章 advances 日志清零使重定稿可重登记（幂等键释放）。
            try:
                _rolled = tracking_store.rollback_foreshadow_advances(proj, num)
                if _rolled:
                    ctx.log("info", f"第 {num} 章 重写回补：撤销伏笔推进 {len(_rolled)} 条"
                                    f"（{'、'.join(_rolled[:5])}）")
            except Exception as e:  # noqa: BLE001
                ctx.log("warn", f"第 {num} 章 伏笔推进回补失败（不阻断）：{e}")
        project.write_file(chapter_path, prose)

        # 追踪四文件
        ctx.checkpoint()
        try:
            tracking = _update_tracking(ctx, num, prose, session=session)
            applied = [k for k in tracking.keys()]
            _acct["tracking"] = True
            ctx.log("ok", f"追踪文件已更新：{', '.join(applied) if applied else '（无变化）'}")
        except PipelineStopped:
            # 停止请求在定稿收尾中到达：正文已落库，保留本记录，返回后由调度层停止
            ctx.log("info", f"第 {num} 章已落库，停止请求在收尾中到达，记录保留")
        except Exception as e:
            _acct["tracking"] = False
            ctx.log("error", f"第 {num} 章 追踪更新失败（不阻断定稿，已落异常账）：{e}")
            _report_accounting_failure(ctx, num, "追踪更新", e)

        # ---- C42（卡9 P1）：事实账本入账（追踪落账区，fail-open）——有抽取结果
        # （ctx.fact_extraction，抽取闸门属后续卡）则两级锚定逐条入账（strict→归一化，
        # 锚定失败逐条拒收不连坐），无则整段跳过；账本是独立 追踪/事实账本.jsonl，
        # 绝不进 state（worker 丢失窗口，卡9 裁决）。
        try:
            from . import fact_ledger
            _fl = fact_ledger.ingest_from_extraction(
                proj, num, getattr(ctx, "fact_extraction", None), prose)
            if _fl:
                ctx.log("info", f"第 {num} 章 事实账本入账：保留 {_fl['kept']}"
                                f"（strict {_fl['strict']} · 归一化 {_fl['norm']}）· "
                                f"拒收 {_fl['rejected']}——详见 追踪/事实账本.jsonl")
        except Exception as e:  # noqa: BLE001
            ctx.log("warn", f"事实账本入账失败（不阻断）：{e}")

        # ---- C42（卡9 P3）：写后维护四查（追踪落账区，fail-open）——确定性四查
        # （角色/伏笔/弧线/读者认知）→ 待确认卡片落 sidecar 追踪/维护四查_第NNN章.json：
        # 不自动写库、不占 cw["report"] 单槽（state.py 三共抢教训）。
        try:
            from . import maintenance
            # S6a：project 模块经参数注入（maintenance 不再上探 app-top）
            _mt = maintenance.run_checks(proj, num, proj_io=project)
            if _mt:
                ctx.log("info", f"第 {num} 章 写后维护四查：待确认卡 "
                                f"{len(_mt.get('cards') or [])} 张——"
                                f"详见 追踪/维护四查_第{num:03d}.json")
        except Exception as e:  # noqa: BLE001
            ctx.log("warn", f"写后维护四查失败（不阻断）：{e}")

        # C33（writing.satisfaction_ledger_enabled，缺省 on）：本章记录落账——declared
        # 已在 _mc_assemble 立据，此处以审校 B_PAYOFF 维（六维 ===B_PAYOFF===，经
        # _chapter_review 存于 ctx.review_v2.items）回写 delivered：B_PAYOFF 无 fail=
        # 兑现（拷贝 declared）、有 fail=未兑现（计空头支票欠账）；未审/无 B_PAYOFF
        # 证据（人工审校/字数预检拦截）→ 保持 None，不评不计欠账。纯本地零 LLM。
        if self.sat_row is not None:
            try:
                _sat_apply_payoff(self.sat_row,
                                  (getattr(ctx, "review_v2", None) or {}).get("items"))
                _sat_record_chapter(proj, self.sat_row)
                _dlv = self.sat_row.get("beats_delivered")
                _dlv_txt = "未审" if _dlv is None else ("兑现" if _dlv else "未兑现")
                ctx.log("info", f"第 {num} 章 爽点账本已落账（类型 {self.sat_row.get('类型') or '无'}"
                                f" · {_dlv_txt}）")
            except Exception as e:  # noqa: BLE001
                ctx.log("warn", f"第 {num} 章 爽点账本落账失败（不阻断）：{e}")

        # 章节摘要 + 全局摘要链
        ctx.checkpoint()
        try:
            # 头 2000 + 尾 800：模板要求「结尾落点」，只喂开头会让超标章的结尾缺席
            if len(prose) > 3000:
                excerpt = prose[:2000] + "\n…（中段省略）…\n" + prose[-800:]
            else:
                excerpt = prose[:3000]
            _every = max(1, int(((ctx.cfg or {}).get("writing", {}) or {})
                                .get("summary_every", 1)))
            _global_due = not (_every > 1 and num % _every != 0)
            _merged = (bool(((ctx.cfg or {}).get("writing", {}) or {}).get("summary_merged", False))
                       and _global_due)
            new_global = ""
            if _merged:
                # A11（v16 总案）：章摘要+全局摘要一次调用——少一次大请求＝少一次冷击
                # 抽奖。会话轮剥 prose 换历史引用（prose_sentinel）；【全局摘要】节缺失
                # 或解析失败回退两段式旧路径（fail-open）。
                old_global = memory.read_global_summary(proj)
                merged_kw = dict(chapter_num=num, title=title or f"第{num}章",
                                 prose_excerpt=excerpt,
                                 old_summary=old_global or "（全书刚开始）",
                                 project_header=project_header(proj),
                                 chapter_header=_chap_header(ctx, proj, num))
                merged_prompt = prompts.CHAPTER_AND_GLOBAL_SUMMARY_PROMPT.format(**merged_kw)
                ctx.last_prompt = merged_prompt
                _snap_prompt(ctx, PHASE_CH_SUMMARY, num)   # E1：摘要轮快照（合并路径）
                if _use_session(ctx, session, SLOT_HELPER, PHASE_CH_SUMMARY):
                    _session_seed(session, prose)
                    turn_text = prompts.session_turn_text(
                        prompts.CHAPTER_AND_GLOBAL_SUMMARY_PROMPT,
                        prose_sentinel="{prose_excerpt}").format(**merged_kw)
                    ctx.last_prompt = turn_text
                    _snap_prompt(ctx, PHASE_CH_SUMMARY, num)   # E1：会话轮为最终装配形态
                    _raw_m = _session_ask(ctx, session, SLOT_HELPER, turn_text,
                                          phase=PHASE_CH_SUMMARY, stream=False)
                else:
                    _raw_m = clean_llm_output(ctx.router.client(SLOT_HELPER).chat(
                        merged_prompt, phase=PHASE_CH_SUMMARY))
                chapter_summary, new_global = _split_merged_summary(_raw_m)
                if not chapter_summary:
                    new_global = ""
                    ctx.log("warn", f"第 {num} 章 合并摘要解析失败，回退两段式旧路径")
            if not _merged or not chapter_summary:
                summary_prompt = prompts.CHAPTER_SUMMARY_PROMPT.format(
                    chapter_num=num, title=title or f"第{num}章",
                    prose_excerpt=excerpt, project_header=project_header(proj),
                    chapter_header=_chap_header(ctx, proj, num))
                ctx.last_prompt = summary_prompt
                _snap_prompt(ctx, PHASE_CH_SUMMARY, num)   # E1：摘要轮快照（两段式路径）
                if _use_session(ctx, session, SLOT_HELPER, PHASE_CH_SUMMARY):
                    _session_seed(session, prose)
                    turn_text = prompts.session_turn_text(
                        prompts.CHAPTER_SUMMARY_PROMPT, prose_sentinel="{prose_excerpt}").format(
                        chapter_num=num, title=title or f"第{num}章", prose_excerpt=excerpt,
                        project_header=project_header(proj), chapter_header=_chap_header(ctx, proj, num))
                    ctx.last_prompt = turn_text
                    _snap_prompt(ctx, PHASE_CH_SUMMARY, num)   # E1：会话轮为最终装配形态
                    chapter_summary = _session_ask(ctx, session, SLOT_HELPER, turn_text,
                                                   phase=PHASE_CH_SUMMARY, stream=False
                                                   ).splitlines()[0].strip()
                else:
                    chapter_summary = clean_llm_output(ctx.router.client(SLOT_HELPER).chat(
                        summary_prompt, phase=PHASE_CH_SUMMARY)).splitlines()[0].strip()
            if chapter_summary:
                memory.append_chapter_summary(proj, num, title or f"第{num}章", chapter_summary)
                # V7（writing.summary_every，缺省 1=每章重算）：全局摘要降频——非重算章
                # 沿用旧摘要（滞后至多 N-1 章，消费方为章头快照，可容忍）。
                if not _global_due:
                    ctx.log("info", f"第 {num} 章 全局摘要降频跳过（每 {_every} 章重算一次）")
                elif _merged:
                    # A11 合并路径：全局摘要已随上一次调用产出
                    if new_global.strip():
                        memory.write_global_summary(proj, new_global)
                        ctx.log("ok", f"摘要链已更新（合并调用：章 {len(chapter_summary)} 字 + "
                                      f"全局 {len(new_global)} 字）")
                    else:
                        ctx.log("warn", f"第 {num} 章 合并调用缺【全局摘要】节，本章全局摘要沿用旧值")
                else:
                    old_global = memory.read_global_summary(proj)
                    ctx.checkpoint()
                    global_prompt = prompts.GLOBAL_SUMMARY_PROMPT.format(
                        old_summary=old_global or "（全书刚开始）",
                        chapter_num=num, chapter_summary=chapter_summary,
                        chapter_header=_chap_header(ctx, proj, num),
                        project_header=project_header(proj))
                    ctx.last_prompt = global_prompt
                    _snap_prompt(ctx, PHASE_G_SUMMARY, num)   # E1：全局摘要轮快照
                    if _use_session(ctx, session, SLOT_HELPER, PHASE_G_SUMMARY):
                        # W-2 ②-c：既有全局摘要＝上一章本相位自己的回复，多半已逐字节固化在
                        # 栈里（t3b 实测 ~2.4k han 字/章、类内重复率 95%）。**可证才替换**：
                        # 判定命中才换引用行，否则与改造前逐字相同（崩溃续跑/无历史时必然走这条）
                        _old_g = old_global or "（全书刚开始）"
                        if old_global and getattr(session, "has_history", None) \
                                and session.has_history(old_global):
                            _old_g = ("【＝本会话历史中最近一条全局摘要（既有内容已在其中），"
                                      "在它基础上更新，不要要求重新输出旧摘要】")
                        turn_text = prompts.session_turn_text(prompts.GLOBAL_SUMMARY_PROMPT).format(
                            old_summary=_old_g,
                            chapter_num=num, chapter_summary=chapter_summary,
                            chapter_header=_chap_header(ctx, proj, num), project_header=project_header(proj))
                        ctx.last_prompt = turn_text
                        _snap_prompt(ctx, PHASE_G_SUMMARY, num)   # E1：会话轮为最终装配形态
                        new_global = _session_ask(ctx, session, SLOT_HELPER, turn_text,
                                                  phase=PHASE_G_SUMMARY, stream=False)
                    else:
                        new_global = clean_llm_output(ctx.router.client(SLOT_HELPER).chat(
                            global_prompt, phase=PHASE_G_SUMMARY))
                    if new_global.strip():
                        memory.write_global_summary(proj, new_global)
                    _acct["chapter_summary"] = True
                    ctx.log("ok", f"摘要链已更新（全局摘要 {len(new_global)} 字）")
        except PipelineStopped:
            ctx.log("info", f"第 {num} 章摘要链更新被停止请求中断（不影响已落库正文与记录）")
        except Exception as e:
            _acct["chapter_summary"] = False
            ctx.log("error", f"第 {num} 章 摘要链更新失败（不阻断定稿，已落异常账）：{e}")
            _report_accounting_failure(ctx, num, "摘要链更新", e)

        # ---- 设定清算（方案 D1）：本章自创设定三分类对账（不阻断，产物落追踪/）----
        try:
            from .canon_audit import audit_chapter
            # v10 audit 鲸鱼修复（深化计划 §8）：审校票的缓存单元注册需要写延迟窗——
            # 13/13 章实测清算首笔在审校末票（hit 99%）后 2-5 秒只记到头部（-65~-81pp）。
            # 调整二：迁移为 pace_boundaries 边界配置（review_audit），未配置回退全局值。
            _pace_after_long_call(ctx, session, boundary="review_audit")
            audit = audit_chapter(proj, num, prose, ctx.cfg, ctx.router, session=session)
            v = audit.get("violations") or []
            hard = [x for x in v if x.get("severity") == "硬伤"]
            adopt = audit.get("adoptions") or []
            if audit.get("failed"):
                ctx.log("warn", f"第 {num} 章 设定清算执行失败（{str(audit.get('error', ''))[:60]}）——"
                                f"本章未对账，勿当作已通过；可用「世界观对账」重跑")
            elif v or adopt:
                ctx.log("warn", f"第 {num} 章 设定清算：违反 {len(v)}（硬伤 {len(hard)}）· "
                                f"可收编自创 {len(adopt)}——详见 追踪/设定清算_第{num:03d}.json")
            else:
                ctx.log("ok", f"第 {num} 章 设定清算：无越界")
            _acct["canon_audit"] = not bool(audit.get("failed"))
        except Exception as e:
            _acct["canon_audit"] = False
            ctx.log("error", f"第 {num} 章 设定清算失败（不阻断定稿，已落异常账）：{e}")
            _report_accounting_failure(ctx, num, "设定清算", e)

        # 记账结算（10-09 深审断链①）：尝试过的相位全失败 → 标待修 + 落异常账，
        # 不再让「追踪失败 41 次、anomalies 一条没有」这种事重演。
        _accounting_tally(ctx, num, _acct)

        # ---- v15（writing.corpus_roll）：章末滚动语料快照（追加式+前缀守卫）----
        # 本章正文+摘要行追加进语料快照，下一章头部构建自然读到——头部从
        # 第 2 章起每章增长（不再等卷界）。摘要行随滚（方向 B2）。
        # v16 A2：book_stream 开启时追加进书级语料流（跨卷同一文件）。
        if bool(_w_cfg.get("corpus_roll", False)) and prose.strip():
            try:
                _summ = memory.read_recent_summaries(proj, num + 1, n=1)
                if bool(_w_cfg.get("book_stream", False)):
                    from .volume_session import roll_book_stream_chapter
                    rolled = roll_book_stream_chapter(proj, num, title or f"第{num}章",
                                                      prose, _summ)
                else:
                    from .volume_session import roll_corpus_snapshot, \
                        resolve_volume_number as _rvn2
                    rolled = roll_corpus_snapshot(proj, _rvn2(proj, num), num,
                                                  title or f"第{num}章", prose, _summ)
                if not rolled:
                    ctx.log("warn", f"第 {num} 章 语料滚动被前缀守卫拒绝（violated），"
                                    f"下一章头部退化为上次快照")
            except Exception as e:  # noqa: BLE001
                ctx.log("warn", f"语料滚动失败（不阻断）：{e}")

        # 断点收尾（方案 H）：本章全流程完成，清除章内断点（带章号，L1-02 守卫）
        st.clear_chapter_step(proj, num)
        # S1 卷会话：逐章 append-only 落盘（v3 §2.4）——崩溃恢复后消息逐字节一致，
        # 服务端前缀缓存继续有效（不重放、不重新 miss）。
        _save_session_checkpoint(ctx, session, "定稿后")
        gr.word_actual = project.count_chars(prose)
        # Q4-c（0.20.4）：成品对偶检测——本章开头 500 字 vs 上一章钩子 → 应答
        # 判定落 sidecar（true/partial/false；S2 口径复算与下章承接义务的数据源）。
        try:
            hook_carry.record_answer(
                proj, num, hook_carry.detect(
                    prose[:500], hook_carry._prev_hook_text(proj, num - 1)))
        except Exception as _e:  # noqa: BLE001
            ctx.log("warn", f"Q4-c 应答检测未落账（不影响本章定稿）：{_e}")
        # 0.21.0：补齐 追踪/钩子账本.json 写入方（此前 16/16 本缺失，导致 _carry_block 恒 0B）
        try:
            _record_hook_ledger(proj, num, getattr(self, "directive", None), prose)
        except Exception as _e:  # noqa: BLE001
            ctx.log("warn", f"第 {num} 章 钩子账本落账失败（不阻断）：{_e}")
        # W3-a（0.20.4）：首章定稿回填文风校准段（幂等，供后续章末位锚）。
        if num == 1:
            try:
                if style_anchor.backfill_from_chapter(proj, 1):
                    ctx.log("ok", "文风校准段回填生效：第 1 章钩子段+高张力段"
                                  "作后续章末位锚")
            except Exception as _e:  # noqa: BLE001
                ctx.log("warn", f"文风校准段回填失败（后续章无末位锚）：{_e}")
        # 0.21.0 T5/V2 修复：本章定稿收敛（无审校阻塞且无失控/超限）→ 自动清除旧「需人工」标记
        if not gr.review_blocking and not self.word_overflow and not self.runaway_repeat:
            try:
                _s_cur = st.load_state(proj)
                if st.clear_chapter_need_human(proj, _s_cur, num):
                    ctx.log("ok", f"第 {num} 章 已收敛定稿，自动清除「需人工」标记")
            except Exception as _ce:  # noqa: BLE001
                ctx.log("warn", f"第 {num} 章 清除需人工标记失败（不阻断）：{_ce}")
        record = {"num": num, "title": title, **gr.to_record()}
        if self.word_overflow:   # C17 G1：断路章的记录显式携带 word_overflow（台账/告警消费）
            record["word_overflow"] = True
        return record


def chapter_microcycle(ctx, num: int, guidance: str = "", ideas: list = None) -> dict:
    """上下文组装→草稿→字数闸门→AI味扫描→去味→定稿落库。返回章节记录"""
    # Q2-d（0.20.4）：章内改写预算计数器清零（断点续跑重入本章也重新计）
    ctx._rewrite_used = 0
    ctx._rewrite_budget_logged = False

    # V2 审计（中危）：ctx 是 Orchestrator 跨章单例，review_v2 只在审校段赋值、
    # 无重置——断路/人工/字数拦截章的 finalize 会吃到上一章 B_PAYOFF 裁决，
    # 误记「兑现/空头支票」。章入口强制清零。
    ctx.review_v2 = None
    # E1（0.20.3）prompt 快照：ctx 跨章单例同纪律，章入口清零（内存只留本章
    # 最新一份 kind→prompt）；prompt_snapshot_ch 供修订相位快照落盘取章号。
    ctx.prompt_snapshots = {}
    ctx.prompt_snapshot_ch = int(num)
    proj = ctx.proj
    # 用量行归属章号：T 轮的逐章曲线一直靠"prose 每章恰一次"反推，就是缺这一格
    from .. import usage as _usage
    _usage.set_chapter(num)
    chapter_words = _outline_word_target(
        proj, num, ctx.cfg.get("writing", {}).get("chapter_word_target", 3000))
    gates_cfg = ctx.cfg.get("gates", {})
    tolerance = gates_cfg.get("word_tolerance", 0.1)
    max_deslop_rounds = gates_cfg.get("deslop_max_rounds", 2)
    gr = gates.GateResult()
    gr.word_target = chapter_words

    # ---- 章会话（v0.19）：system=双层稳定前缀，正文与后续阶段作为追加轮次。
    # 关闭（writing.chapter_session=false）或客户端不支持 chat_turn 时回退单轮路径。
    # S1 卷级会话栈（writing.volume_session，默认关，v3 §2）：开启时跨章复用一个
    # VolumeSession（system 只含 project_header，章头挪到每章开幕轮）；flag 关闭
    # 时走下方原分支，请求体与改造前逐字节一致（A/B 对照的公共前提）。
    # S4 指令库前置（writing.s4_static_freeze，默认关，v3 §3）：挂在本旗标下的
    # 独立 A/B 步——卷会话开 + 本旗标开才生效（system 入指令库/开幕轮瘦身/
    # 追踪轮引用行）；卷会话开 + 本旗标关 = S1 请求体逐字节不变。
    _w_cfg = (ctx.cfg or {}).get("writing", {})
    _s4_freeze = bool(_w_cfg.get("s4_static_freeze", False))
    # 长程压缩（writing.compaction，默认关，长程压缩文档 §6.2）：只在卷会话之上
    # 加一步「历史折叠成交接块 + 另起会话栈」，关闭时下方 _compaction_step 不触达。
    _compaction = bool(_w_cfg.get("compaction", True))   # 0.20.4 Q1-a：默认开（质量标定）
    # 缺省无会话：纯单轮路径（旧客户端/配置全关），后续 _session_usable(None) 兜底
    session = None
    _comp_preface = ""
    # 调整三（writing.audit_effort_low，缺省关）：清算属对照检查任务（V4 报告
    # High/Max 差距只在 HLE/Apex 难题），预扫降 effort=low 砍推理输出。
    if bool(_w_cfg.get("audit_effort_low", False)):
        if _merge_audit_effort_low(getattr(getattr(ctx, "router", None), "stage_params", None)):
            ctx.log("info", f"第 {num} 章 清算降档：canon_audit effort=low（audit_effort_low）")
    # 调整三（writing.volume_effort，缺省空=关）：卷内 effort 统一——防 Think Max
    # 档的 system 前端注入打死冻结头。落到连接实例层（最弱层，显式 stage_params
    # 仍可按相位覆盖）；档位写入 state，同卷内拒绝变更（卷界才允许切换）。
    _apply_volume_effort(ctx, proj, num)
    # L4（writing.head_rebuild，缺省关，深化计划 v2 §1）：每章重建——system=冻结
    # 稳定头（volume_system_text：全书前缀+PROSE 指令库，卷内逐字节一致→按 E0 实测
    # 连续命中），只挂本章轮次，跨章历史不入栈（有界上下文）。E0 判据：hit 随前缀
    # 长度连续增长、无 32k 台阶（看板 2026-09-10 00:30 条）。每章 fresh 实例 +
    # persist=False（不落盘；W-8 turn_cleaned 事件仪器仍工作）。优先级高于
    # volume_session/chapter_session；compaction 在此模式下无意义（栈不过章）。
    if _w_cfg.get("head_rebuild", False):
        try:
            probe = ctx.router.client(SLOT_HELPER)
            if callable(getattr(probe, "chat_turn", None)):
                from .volume_session import (VolumeSession, volume_system_text,
                                             head_rebuild_system_text,
                                             resolve_volume_number as _rvn)
                # 头 v2（深化计划 §1-L4）：卷首冻结快照（设定底册/世界书/卷纲）并入
                # 稳定头——头越大，综合命中率越高（每章 ~9 次调用全部命中头）。
                # v16 A2 book_stream：书级单一追加流替代卷首快照+卷语料库二件套
                # （世界书不入头；语料流居 system 末位，卷界零塌陷）。
                _head = head_rebuild_system_text(
                    proj, _rvn(proj, num),
                    review_in_system=bool(_w_cfg.get("review_in_system", False)),
                    review_tail=prompts.review_static_tail(),
                    instruction_in_head=bool(_w_cfg.get("instruction_in_head", False)),
                    corpus_head=bool(_w_cfg.get("corpus_head", False)),
                    book_stream=bool(_w_cfg.get("book_stream", False)))
                session = VolumeSession(probe, system_text=_head,
                                        volume=_rvn(proj, num), proj=proj,
                                        persist=False,
                                        commit_raw=bool(_w_cfg.get("commit_raw", False)))
                ctx.log("info", f"第 {num} 章 L4 每章重建：system=冻结稳定头"
                                f"（{len(_head)} chars），跨章历史不入栈")
        except Exception:
            session = None
    elif _w_cfg.get("volume_session", False):
        session = _acquire_volume_session(ctx, proj, num, static_freeze=_s4_freeze,
                                          compaction=_compaction)
        if _compaction and session is not None:
            session, _comp_preface = _compaction_step(ctx, proj, num, session)
    elif _w_cfg.get("chapter_session", True):
        try:
            probe = ctx.router.client(SLOT_HELPER)
            if callable(getattr(probe, "chat_turn", None)):
                from .chapter_session import ChapterSession
                session = ChapterSession(
                    probe, system_text=f"{project_header(proj)}\n\n{_chap_header(ctx, proj, num)}")
                ctx.log("info", f"第 {num} 章 章会话已启用（同章阶段共享前缀与正文历史）")
        except Exception:
            session = None

    # ---- 步骤级断点（方案 H）：草稿即文件，停在哪从哪继续 ----
    # 恢复语义：重跑被打断的那一步，之前完成的步骤全部保留
    # （草稿文件在盘、已投审校票持久化）——不再「停一次全章白写」。
    _ORDER = ["assemble", "draft", "enrich", "scan", "deslop", "review", "finalize"]
    import hashlib
    # 断点在草稿之后时，后续步骤（去味/审校）仍需要的材料本地重读（零成本）；
    # 同时细纲内容是指纹——细纲重生成后旧断点作废
    outline = _sanitize_chapter_refs(project.read_file(project.get_outline_path(proj, num)))
    # 调整三延伸（writing.outline_in_session，缺省关）：细纲缺失且语料头会话可用时，
    # 生成轮挂进本章会话（pre-opening）骑冻结头——独立单发每章全额 miss 的出路。
    if not (outline or "").strip() and bool(_w_cfg.get("outline_in_session", False)) \
            and bool(_w_cfg.get("head_rebuild", False)) and _session_usable(session):
        if _ensure_outline_in_session(ctx, session, num):
            outline = _sanitize_chapter_refs(
                project.read_file(project.get_outline_path(proj, num)))
    outline_fp = hashlib.sha1((outline or "").encode("utf-8")).hexdigest()[:12]
    saved_cs = st.get_chapter_step(proj)
    resume_at = ""
    saved_votes: list = []
    if saved_cs.get("num") == num and saved_cs.get("step_done") in _ORDER:
        if saved_cs.get("outline_fp", "") != outline_fp:
            # 无指纹的旧格式断点同样不可信（无法证明它属于当前细纲）
            ctx.log("warn", f"第 {num} 章 章内断点作废：细纲与断点记录不一致，按新细纲全量重写")
            saved_cs = {}
        if saved_cs.get("num") == num and saved_cs.get("step_done") in _ORDER:
            resume_at = saved_cs["step_done"]
            saved_votes = list(saved_cs.get("votes") or [])
            ctx.log("info", f"第 {num} 章 断点续跑：已完成至 {resume_at}（审校票 {len(saved_votes)} 张保留），从断点继续")
    resume_prose = ""
    if resume_at:
        resume_prose = project.read_file(project.chapter_draft_path(proj, num))
        if not resume_prose.strip():
            ctx.log("warn", "断点草稿文件丢失，本章从头重写")
            resume_at = ""
    draft_rel = os.path.relpath(project.chapter_draft_path(proj, num), proj)
    # 细纲预算闸门（迭代②）：细纲「预算合计：约 X—Y 字」优先于全局目标，
    # 正文超预算上限 15% 在字数闸门处自然触发压缩/扩写
    m_budget = re.search(r"预算合计[：:]\s*约?\s*(\d+)\s*[—\-～~]\s*(\d+)", outline or "")
    if m_budget:
        chapter_words = (int(m_budget.group(1)) + int(m_budget.group(2))) // 2
        gr.word_target = chapter_words

    # C11：前奏（配置/会话/断点判定）就绪 → 装七阶段共享上下文，顺序编排
    mc = _MicroCycle(ctx=ctx, num=num, guidance=guidance, ideas=ideas,
                     proj=proj, session=session, _comp_preface=_comp_preface,
                     _w_cfg=_w_cfg, _s4_freeze=_s4_freeze,
                     chapter_words=chapter_words, gates_cfg=gates_cfg,
                     tolerance=tolerance, max_deslop_rounds=max_deslop_rounds,
                     gr=gr, outline=outline, outline_fp=outline_fp,
                     resume_at=resume_at, saved_votes=saved_votes,
                     resume_prose=resume_prose, draft_rel=draft_rel)
    mc._mc_assemble()
    mc._mc_draft()
    mc._mc_word_gate()
    if not mc.word_overflow:   # C17 G1 字数断路器：无效稿不进扫描/去味/审校链
        mc._mc_scan()
        mc._mc_deslop()
        mc._mc_review()
    return mc._mc_finalize()


# ============ 审校（v1 一致性检查 + v2 6 维最终审核）============

def review_l0_block(proj: str, num: int, prose: str, cfg: dict = None) -> str:
    """L0 确定性预检组装（流水线/修复复审/共写审校三注入点共用）

    专名/跨章复读/数值账/章末弱钩/题材禁词 → 格式化注入审校 prompt；
    再接本书正则 must 的确定性命中（app/mustscan）。后者是契约违规的
    第二层处置：不另起一个自动重试环（那会和 ±20% 字数纪律互相拉扯出振荡），
    直接交给既有审校反馈环——它带着全量上下文改，且本就有三轮熔断。

    cfg：应用配置透传（V5 爽点账本开关门控——S6a 参数注入，l0_checks 不再
    上探 app-top 读 config；缺省 None＝开关缺省 on）。
    """
    prev = project.nearest_chapter_before(proj, num)
    prev_prose = (project.read_file(prev[2]) if prev else "") or ""
    ledger_text = "\n".join([
        worldbook_text(proj, 1500, num=num),
        project.read_file(project.get_tracking_path(proj, "角色状态")) or "",
    ])
    genre = (project.read_idea_info(proj) or {}).get("genre", "") or ""
    forbidden = [] if any(k in genre for k in ("修仙", "仙侠", "玄幻")) else scan.GENERIC_FORBIDDEN
    block = scan.format_scan_block(scan.scan_chapter(
        prose, prev_prose, roster=worldbook_anchors(proj, 0),
        ledger_text=ledger_text, forbidden_words=forbidden))
    must_fs = mustscan.scan_proj(proj, prose)
    if must_fs:
        block += "\n\n【正则 must 契约·本地确定性命中】\n" + mustscan.format_must_findings(must_fs)
    # V5（深度研究 §5）：账本对照——爽点兑现/钟点复现/禁止释放三探测器 + 状态在场
    # 清单（证据供给）。确定性正则，fail-open，绝不阻断。
    from .l0_checks import build_v5_block
    _v5 = build_v5_block(
        proj, num, prose, cfg=cfg,
        read_outline=lambda: project.read_file(project.get_outline_path(proj, num)),
        read_states=lambda: project.read_file(project.get_tracking_path(proj, "角色状态")))
    if _v5:
        block += "\n\n" + _v5
    # C14/卡2-T3：伏笔到期并列注入（与 build_v5_block 并列）——本章细纲「伏笔推进」段
    # 既无「回收」也无「改期：新窗口+理由」的超期伏笔 → fail候选交审校终裁。
    # 证据在场才检查（伏笔表缺失/无超期 → 恒空，旧书字节不变），fail-open 绝不阻断。
    try:
        from .l0_checks import foreshadow_findings as _foreshadow_findings
        _ffs = _foreshadow_findings(
            proj, [project.read_file(project.get_outline_path(proj, num))], num)
        if _ffs:
            block += ("\n\n【伏笔到期对照·第%d章（程序确定性预检，逐条裁决，不得无视）】\n" % num
                      + "\n".join("- [%s|%s] %s" % (f["level"], f["check"], f["text"])
                                  for f in _ffs[:6]))
    except Exception:  # noqa: BLE001
        pass
    return block


def build_final_review_prompt(proj: str, cfg: dict, num: int, prose: str,
                              template: str = None) -> str:
    """组装 6 维终审 prompt（**唯一装配点**：流水线/共写查验/复审共用）

    共写侧原先自带一份同构 .format，两处的 budget/anchors 传参极易漂移；
    收敛后新增注入项只需改这里（回归由 tests/probe_prompt_baseline.py 兜底）。
    template（调整四）：传 prompts.FINAL_REVIEW_COMPACT 走紧凑票协议，注入项相同。
    """
    wb_block, rg_block, _meta = _wb_rg_blocks(proj, cfg, num)
    # corpus_mode（v14）：本函数无 ctx，直接从 cfg 读门控（corpus_head+head_rebuild）
    _w = (cfg or {}).get("writing", {}) or {}
    _cm = bool(_w.get("corpus_head", False)) and bool(_w.get("head_rebuild", False))
    # 上下文事实（核心设定/全局摘要/角色状态/伏笔/时间线/细纲）由双层前缀统一承载，
    # 此处只注入审校专属的激活条目/正则/题材专项/本地预检/正文
    return (template or prompts.FINAL_REVIEW_PROMPT).format(
        project_header=project_header(proj),
        chapter_header=chapter_header(proj, num, corpus_mode=_cm),
        prose=prose[:6000],
        worldbook_block=wb_block,
        regex_block=rg_block,
        genre_review_extra=_genre_review_extra(proj),
        l0_findings=review_l0_block(proj, num, prose, cfg),
    )


def _build_final_review_prompt(ctx, num: int, prose: str) -> str:
    """ctx 薄封装（流水线调用）"""
    return build_final_review_prompt(ctx.proj, ctx.cfg, num, prose)


_LEVEL_STRICT = {"fail": 2, "marginal": 1, "pass": 0}

# CISC 置信权重（E3.2，arXiv:2502.06233：置信加权投票在路径数 -40% 后仍胜普通 SC）
_VOTE_WEIGHTS = {"high": 1.0, "medium": 0.6, "low": 0.3}


def merge_review_votes(parsed_list: list) -> dict:
    """多轮独立审校结果聚合（P5）：每维多数票，平票从严。

    - fail（阻塞）需 ≥2 票（不足票数的 fail 维降 marginal 并进 advisory）；k=1 时 quorum=1
    - 每维合并为一条代表条目（阻塞项跨票去重合并）
    - summary/verdict 全部重算（丢弃单票声明的判决）
    - **CISC 置信加权**（E3.2）：所有票都带 confidence（parse_final_review_v2 从
      ===CONFIDENCE=== 行解析）时切换加权制——每维等级按票权计分（high 1.0/medium
      0.6/low 0.3），得分最高者为合并等级（平票从严）；fail 维阻塞线=加权分 ≥1.0
      （≈两票 high，或 high+medium+low），不足降级 marginal 进 advisory。
      任一票缺 confidence → 整体回退多数票制（向后兼容，断点续跑混票也安全）。
    """
    k = len(parsed_list)
    quorum = 2 if k >= 2 else 1
    confs = [str(v.get("confidence") or "").strip().lower() for v in parsed_list]
    weights = ([_VOTE_WEIGHTS[c] for c in confs]
               if parsed_list and all(c in _VOTE_WEIGHTS for c in confs) else None)
    dim_items = {}    # dim -> [item, ...]（跨票）
    dim_levels = {}   # dim -> [level, ...]
    order = []
    for parsed in parsed_list:
        for it in parsed.get("items", []):
            d = it.get("dim")
            lvl = it.get("level")
            if not d or lvl not in _LEVEL_STRICT:
                continue
            if d not in dim_items:
                dim_items[d] = []
                dim_levels[d] = []
                order.append(d)
            dim_items[d].append(it)
            dim_levels[d].append(lvl)
    items, blocking, advisory = [], [], []
    summary = {"pass": 0, "marginal": 0, "fail": 0}
    for d in order:
        levels = dim_levels[d]
        scores = {}
        if weights:
            for lvl, w in zip(levels, weights):
                scores[lvl] = scores.get(lvl, 0.0) + w
            top = max(scores.values())
            cands = [lvl for lvl, sc in scores.items() if abs(sc - top) < 1e-9]
        else:
            counts = {}
            for lvl in levels:
                counts[lvl] = counts.get(lvl, 0) + 1
            scores = {lvl: float(c) for lvl, c in counts.items()}
            top = max(counts.values())
            cands = [lvl for lvl, c in counts.items() if c == top]
        merged_lvl = max(cands, key=lambda x: _LEVEL_STRICT[x])   # 平票从严
        cand_items = dim_items[d]
        if merged_lvl == "fail":
            if weights:
                fail_votes = scores.get("fail", 0.0)
                fail_ok = fail_votes >= 1.0
                votes_txt = "w%.1f/%d" % (fail_votes, k)
                demote_prefix = "[票权不足降级 %s] " % votes_txt
            else:
                fail_votes = int(scores.get("fail", 0.0))
                fail_ok = fail_votes >= quorum
                votes_txt = f"{fail_votes}/{k}"
                demote_prefix = f"[票数不足降级 {votes_txt}] "
            fail_items = [it for it in cand_items if it.get("level") == "fail"]
            if fail_ok:
                # 阻塞项跨票去重合并（引证或文首 30 字为键）
                seen, merged_texts = set(), []
                for it in fail_items:
                    key = (it.get("quote") or "").strip() or it.get("text", "")[:30]
                    if key in seen:
                        continue
                    seen.add(key)
                    merged_texts.append(it.get("text", ""))
                rep = fail_items[0]
                item = {"dim": d, "level": "fail",
                        "text": " ｜ ".join(t for t in merged_texts if t),
                        "quote": rep.get("quote", ""),
                        "root_layer": rep.get("root_layer", "ROOT_PROSE"),
                        "line": "", "votes": votes_txt}
                items.append(item)
                blocking.append(item["text"])
                summary["fail"] += 1
            else:
                rep = fail_items[0] if fail_items else cand_items[0]
                item = {"dim": d, "level": "marginal",
                        "text": demote_prefix + rep.get("text", ""),
                        "quote": rep.get("quote", ""),
                        "root_layer": rep.get("root_layer", ""),
                        "line": "", "votes": votes_txt}
                items.append(item)
                advisory.append(item["text"])
                summary["marginal"] += 1
        elif merged_lvl == "marginal":
            marg_items = [it for it in cand_items if it.get("level") == "marginal"]
            rep = marg_items[0] if marg_items else cand_items[0]
            item = {"dim": d, "level": "marginal", "text": rep.get("text", ""),
                    "quote": rep.get("quote", ""),
                    "root_layer": rep.get("root_layer", ""), "line": "",
                    "votes": f"{scores.get('marginal', 0):g}/{k}"}
            items.append(item)
            advisory.append(item["text"])
            summary["marginal"] += 1
        else:
            summary["pass"] += 1
    verdict = compute_verdict(summary, items, "")   # 丢弃单票声明，按聚合计数重算
    return {"verdict": verdict, "items": items, "blocking": blocking,
            "advisory": advisory, "summary": summary, "vote_count": k,
            "vote_mode": "confidence_weighted" if weights else "majority"}


def _votes_identical(a: dict, b: dict) -> bool:
    """两票是否完全一致（早停判据：维度等级全同且判决相同）"""
    if (a.get("verdict") or "") != (b.get("verdict") or ""):
        return False
    la = {it.get("dim"): it.get("level") for it in a.get("items", [])}
    lb = {it.get("dim"): it.get("level") for it in b.get("items", [])}
    return la == lb


REVIEW_PROTOCOL_MARKS = ("===A_GOLDEN_OPEN===", "===B_PAYOFF===", "===C_FINGER===",
                         "===D_PLOT===", "===E_CHARACTER===", "===F_HOOK===",
                         "===VERDICT===")


def review_vote_structured(raw: str) -> bool:
    """审校票是否真按协议产出。

    一条协议标记都没有＝模型在整章回声（或网关吞了格式），**不能**当成"审过、没问题"——
    2026-09-09 的 v7_long13 就是 11/11 空转、0 findings、verdict 恒 PASS、修复环 0 次。"""
    return any(m in (raw or "") for m in REVIEW_PROTOCOL_MARKS)


def _record_vote_fingerprints(proj: str, num: int, raws: list, parsed_list: list) -> None:
    """W-6 前置仪器：**不装仪器不许降票**。

    审校是 `review_temperature=0.2` + `thinking:disabled` + TEMP_LOCKED_PHASES ⇒ 三票近乎
    确定性；代码注释里的"票间必不同构"只在思考模式下成立。但票原文从不落盘，
    于是"3 票里有多少是真独立信息"根本量不出来，而降票（k=3→1）省的是最贵的钱。
    这里逐票落指纹：sha1 + 六维等级向量 + fail/marginal 计数 + 是否整章回声 + 是否未产出协议，
    追加到 项目/追踪/vote_fingerprints.jsonl（cost_bench 聚合成 metrics["vote_iso"]）。
    纯观测件：任何失败静默，绝不影响主流水线。"""
    try:
        import datetime as _dt
        import hashlib
        import json as _json
        import os as _os
        path = _os.path.join(proj, "追踪", "vote_fingerprints.jsonl")
        _os.makedirs(_os.path.dirname(path), exist_ok=True)
        for i, raw in enumerate(raws):
            v2 = parsed_list[i] if i < len(parsed_list) and isinstance(parsed_list[i], dict) else {}
            levels, fails, marg = {}, 0, 0
            for it in (v2.get("items") or []):
                if not isinstance(it, dict):
                    continue
                dim = str(it.get("dim") or "?")
                lvl = str(it.get("level") or "")
                levels[dim[:24]] = lvl[:9]
                if lvl == "fail":
                    fails += 1
                elif lvl == "marginal":
                    marg += 1
            txt = raw or ""
            rec = {"ts": _dt.datetime.now().strftime("%H:%M:%S"),
                   "ch": int(num or 0), "i": i + 1,
                   "sha1": hashlib.sha1(txt.encode("utf-8")).hexdigest()[:12],
                   "han": sum(1 for c in txt if "一" <= c <= "鿿"),
                   "levels": levels, "fail": fails, "marginal": marg,
                   "echo": txt.lstrip().startswith("# 第"),
                   "unstructured": bool(v2.get("unstructured"))}
            with open(path, "a", encoding="utf-8") as f:
                f.write(_json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass


def review_with_votes(ctx, num: int, prose: str, votes: int,
                      done_votes: list = None, vote_saver=None, session=None) -> dict:
    """k 次独立审校投票（P5）：温度治理 + 引证验真后按维聚合。

    投票调度（v0.19 缓存版）：首票单发（流式回显）→ 其余票并行。首票把审校
    prompt（含两层前缀+本章正文）写进 DeepSeek 前缀缓存，并行票全量命中——
    旧「前两票并行」方案因缓存写竞态烧掉两份全价 miss；两阶段墙钟不变。
    v4 thinking 模式下 temperature 无效、票间必不同构，早停判据（票完全一致）
    名存实亡，已移除。
    章会话（session 生效时）：首票经会话追加轮（正文引用历史），其余票以
    首票请求的快照并行重采样，仅首票轮次固化。
    断点续跑（方案 H）：done_votes 为已完成的票（章内断点恢复），只补投差额；
    vote_saver 在每票落袋时被调用（持久化到 chapter_step，停止不丢票）。
    返回聚合后的 v2 结构；ctx.review_raw 记录第 1 张新票原始输出。
    """
    votes = max(1, int(votes))
    gates_cfg = ctx.cfg.get("gates", {})
    temp = gates_cfg.get("review_temperature", 0.2)
    use_sess = _session_usable(session)
    if use_sess:
        _session_seed(session, prose)
    wb_block, rg_block, _wbmeta = _wb_rg_blocks(ctx.proj, ctx.cfg, num)
    kw = dict(
        project_header=project_header(ctx.proj),
        chapter_header=_chap_header(ctx, ctx.proj, num),
        prose=prose,
        worldbook_block=wb_block,
        regex_block=rg_block,
        genre_review_extra=_genre_review_extra(ctx.proj),
        l0_findings=review_l0_block(ctx.proj, num, prose, ctx.cfg),
    )
    # 调整四（writing.review_compact，缺省关）：票输出走紧凑 JSON 协议——
    # rubric 前缀与长文版逐字节共用，只换输出协议；解析失败自动回退长文重投。
    _compact_on = bool((ctx.cfg or {}).get("writing", {}).get("review_compact", False))
    _review_template = prompts.FINAL_REVIEW_COMPACT if _compact_on else prompts.FINAL_REVIEW_PROMPT
    prompt = _build_final_review_prompt(ctx, num, prose) if not _compact_on \
        else build_final_review_prompt(ctx.proj, ctx.cfg, num, prose, template=_review_template)
    turn_text = prompts.session_turn_text(_review_template).format(**kw) if use_sess else ""
    if use_sess and bool((ctx.cfg or {}).get("writing", {}).get("review_in_system", False)):
        # V1-③：rubric 已随会话 system 载入（_acquire_volume_session），审校轮剥掉它；
        # **输出协议必须留在近场**——2026-09-09 v7_long13 实测：整条尾段一起搬进 system 后
        # 审校轮只剩 394 字、零协议标记，11/11 整章回声 → 0 findings → verdict 恒 PASS。
        _rubric = prompts.review_static_tail()
        _proto = prompts.review_compact_protocol() if _compact_on \
            else prompts.review_output_protocol()
        _full = _rubric + _proto
        if _full and turn_text.endswith(_full):
            turn_text = (turn_text[:-len(_full)].rstrip("\n")
                         + ("\n\n" + _proto if _proto else ""))
    ctx.last_prompt = turn_text or prompt
    # 副本票基线快照：必须在首票固化**之前**取（否则副本栈里带着首票回复，
    # 变成"审过一次再重审"而非独立重采样）
    replica_base = session.snapshot() if use_sess else None

    # E3.2 CISC 置信票：gates.review_confidence_vote 开启时票尾追加 ===CONFIDENCE=== 行，
    # merge_review_votes 检测到全票带置信度即切换加权制（任一票缺失→回退多数票制）
    _vote_base_extra = ""
    if bool(gates_cfg.get("review_confidence_vote", False)):
        _vote_base_extra += (
            "\n\n===CONFIDENCE===\n"
            "输出最后追加一行：===CONFIDENCE=== high|medium|low"
            "（对本次审校整体判断的置信度：每条 fail 都核到真实原文引证才给 high；"
            "拿不准的判据较多给 low）。")

    def _vote_extra(vote_idx: int) -> str:
        """每票附加段：shuffle_dims 旗标按票序随机化六维检查顺序——LLM-as-judge 的
        首位偏置消除（MT-Bench 系证据），零成本；种子=(章号,票号) 可重放。"""
        if not _phase_param(ctx, PHASE_REVIEW, "shuffle_dims"):
            return _vote_base_extra
        import random
        order = list(_DIM_MAP.values())
        random.Random((int(num), int(vote_idx))).shuffle(order)
        return _vote_base_extra + (
            "\n\n（本次投票建议按以下顺序逐维检查，六维全部输出、不得缺维："
            + "、".join(order) + "）")

    def _parse(raw: str) -> dict:
        parsed = parse_compact_review_json(raw, prose) if _compact_on else None
        if parsed is not None:
            v2 = verify_review_quotes(prose, parsed)
            v2["unstructured"] = False
            return v2
        v2 = verify_review_quotes(prose, parse_final_review_v2(raw))
        if not v2["verdict"]:   # v1 兜底
            fb, fa = parse_review_findings(raw)
            v2["blocking"] = v2["blocking"] or fb
            v2["advisory"] = v2["advisory"] or fa
        v2["unstructured"] = not review_vote_structured(raw)
        return v2

    parsed_list = [dict(v) for v in (done_votes or [])][:votes]
    remaining = votes - len(parsed_list)
    if remaining <= 0:
        return merge_review_votes(parsed_list) if len(parsed_list) > 1 else (parsed_list[0] if parsed_list else {})
    raws = []
    _review_slot = genre_presets.stage_slot(_preset_id(getattr(ctx, "proj", "")), PHASE_REVIEW) or SLOT_REVIEW

    _RETRY_PROTOCOL = ("\n\n（重申：上一条回复没有按协议输出。必须逐维输出 "
                       "===A_GOLDEN_OPEN=== … ===F_HOOK=== 六段，再输出 ===VERDICT===/===ITEMS===/===END===，"
                       "不得复述正文。）")

    def _cast_solo(extra: str = "", *, text: str = None) -> tuple:
        """首票：单发流式（写前缀缓存 / 会话固化首票轮）；text 可覆写轮文本
        （调整四：紧凑票失败回退长文格式重投时传入长文版轮文本）"""
        body = (turn_text if use_sess else prompt) if text is None else text
        body = body + _vote_extra(1) + extra
        if use_sess:
            raw = _session_ask(ctx, session, SLOT_REVIEW, body,
                               label=f"审校投票 第{num}章", phase=PHASE_REVIEW,
                               temperature=temp)
        else:
            client = ctx.router.client(_review_slot)
            raw = clean_llm_output(client.chat_stream(
                body, on_chunk=ctx.stream_chunk, temperature=temp, phase=PHASE_REVIEW))
        return raw, _parse(raw)

    def _cast_replica(vote_idx: int = 2) -> tuple:
        """副本票：以首票请求快照并行重采样（输出不计入会话正史）"""
        if use_sess:
            msgs = replica_base + [{"role": "user", "content": turn_text + _vote_extra(vote_idx)}]
            client = ctx.router.client(_review_slot)
            raw = clean_llm_output(client.chat_turn(msgs, temperature=temp, phase=PHASE_REVIEW))
        else:
            client = ctx.router.client(_review_slot)
            raw = clean_llm_output(client.chat_stream(
                prompt + _vote_extra(vote_idx), temperature=temp, phase=PHASE_REVIEW))
        return raw, _parse(raw)

    def _collect(replicas: int):
        """副本票并发下发——墙钟≈最慢一票"""
        if replicas <= 0:
            return
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=replicas) as ex:
            futs = [ex.submit(_cast_replica, len(parsed_list) + j + 1)
                    for j in range(replicas)]
            for f in futs:
                raw, v2 = f.result()
                raws.append(raw)
                parsed_list.append(v2)
                if vote_saver:
                    try:
                        vote_saver(parsed_list)
                    except Exception:
                        pass
                try:
                    ctx.log("info", f"第 {num} 章 审校第 {len(parsed_list)}/{votes} 票："
                                    f"{v2['verdict'] or '格式未识别'}（fail={v2['summary']['fail']}）")
                except Exception:
                    pass

    raw, v2 = _cast_solo()
    if v2.get("unstructured"):
        if _compact_on:
            # 调整四回退：紧凑票没按协议产出 → 长文格式重投一次（max_tokens 1400，
            # 会话轮同步换回长文版——协议段在近场才有效，V1-③ 教训）。仍失败走
            # 下方既有「未审」分支，绝不静默当 PASS。
            ctx.log("warn", f"第 {num} 章 紧凑票未按 JSON 协议产出 → 回退长文格式重投…")
            _long_prompt = build_final_review_prompt(ctx.proj, ctx.cfg, num, prose)
            with _stage_param_override(ctx, PHASE_REVIEW, max_tokens=1400):
                raw, v2 = _cast_solo(
                    text=(prompts.session_turn_text(prompts.FINAL_REVIEW_PROMPT).format(**kw)
                          if use_sess else _long_prompt))
            if v2.get("unstructured"):
                ctx.log("warn", f"第 {num} 章 长文重投后仍无协议段：本章按「未审」处理，不放行 PASS")
        else:
            # 空转票重投一次（带协议重申）。不重投就等于把"模型没按格式答"当成"这章没问题"。
            ctx.log("warn", f"第 {num} 章 审校首票未产出协议段（疑似整章回声）→ 重申格式重投…")
            raw, v2 = _cast_solo(_RETRY_PROTOCOL)
            if v2.get("unstructured"):
                ctx.log("warn", f"第 {num} 章 审校重投后仍无协议段：本章按「未审」处理，不放行 PASS")
    raws.append(raw)
    parsed_list.append(v2)
    if vote_saver:
        try:
            vote_saver(parsed_list)
        except Exception:
            pass
    try:
        ctx.log("info", f"第 {num} 章 审校第 {len(parsed_list)}/{votes} 票："
                        f"{v2['verdict'] or '格式未识别'}（fail={v2['summary']['fail']}）")
    except Exception:
        pass
    # PASS 快速道（gates.review_pass_fast，v0.19 默认开）：首票全维 pass 且零
    # 阻塞 → 免投副本票（省 2/3 审校输出）。与 P5 合并语义兼容：quorum 只对
    # fail 收紧（不足票数的 fail 降级），单票 PASS 在合并函数里本就成立。
    # A6（v16 总案 5.2）：判据抽纯函数 _review_fast_path_eligible——v15 bench
    # 满投 3 票是 _mk_cfg 把旗标显式关了（误诊），判据链本身逻辑正确。
    _fast = _review_fast_path_eligible(ctx.cfg.get("gates") or {}, remaining, v2)
    if _fast:
        try:
            ctx.log("info", f"第 {num} 章 PASS 快速道：首票全维通过零阻塞，免投 {remaining - 1} 张副本票")
        except Exception:
            pass
    else:
        # 调整二（pace_boundaries["vote_replicas"]）：首票回复的缓存单元需要注册
        # 窗口——副本票立即发车会把首票输出整体按 miss 重读（v12/v13 review miss
        # 的主要成分）。缺省 0 不改变既有行为。
        _pace_after_long_call(ctx, session, boundary="vote_replicas")
        _collect(remaining - 1)
    if vote_saver:
        try:
            vote_saver(parsed_list)
        except Exception:
            pass
    merged = merge_review_votes(parsed_list) if len(parsed_list) > 1 else parsed_list[0]
    if merged is not None and parsed_list and all(v.get("unstructured") for v in parsed_list):
        # 全部票都没产出协议段 ⇒ 「未审」，不是「没问题」。verdict 清空交上层按失败处理，
        # 绝不允许留成 PASS（v7_long13 的 11/11 空转就是这样被静默吞掉的）。
        merged = dict(merged)
        merged["unreviewed"] = True
        merged["verdict"] = ""
        merged["unstructured_votes"] = len(parsed_list)
    ctx.review_raw = raws[0] if raws else ""
    # W-6 前置仪器：逐票落指纹（同构率明天才量得出来；不装仪器不许降票）
    _record_vote_fingerprints(ctx.proj, num, raws, parsed_list)
    # A2 双轨裁决：【世界书修正】条目（正文自洽而世界书条目疑过时）→ 登记修正提案
    try:
        n_proposed = memory.propose_worldbook_corrections(ctx.proj, num, merged.get("items", []))
        if n_proposed:
            ctx.log("warn", f"第 {num} 章 审校登记 {n_proposed} 条世界书修正提案"
                            f" → {memory.PROPOSAL_PATH}（人工核对后并入，不自动改世界书）")
    except Exception:
        pass
    return merged


def _author_review_entry(ctx, num: int, prose: str, *,
                         pre_review_prose: str = None, session=None,
                         post_review_turns: int = 0, gr=None,
                         gates_cfg: dict = None) -> tuple:
    """人工审校循环（gates.review_mode=manual）：作者在 G8 门里当审校。

    - 留空 = 放行（verdict AUTHOR_PASS，零审校 LLM 调用）
    - 填阻断问题（每行一条）→ agent 按 REVIEW_FIX 修复 → 作者复验，循环至放行/回退
    - 回退（gate 返回 None）= 保留人工审校开始前的原稿（与自动 G8 同语义）
    返回 (blocking, advisory, verdict, prose)——prose 可能在修复后更新。
    """
    proj = ctx.proj
    gates_cfg = gates_cfg or {}
    gr = gr if gr is not None else gates.GateResult()
    pre = prose if pre_review_prose is None else pre_review_prose
    # H-5：gate_preset=off（出厂默认）+ 人工审校 = 组合非法——ctx.gate("G8")
    # 会被门预置自动放行返回空串 ⇒ 循环首轮就落一条伪「作者已放行」、六维
    # 审校零执行。明确拒绝并指路，转人工，绝不静默造凭据
    if not getattr(ctx, "gate_enabled", lambda k: True)("G8"):
        ctx.log("error",
                f"第 {num} 章 人工审校与门预置组合非法：决策门不含 G8（出厂 gate_preset=off）。"
                "两条路：①设置→决策门 勾上 G8；②审校模式改回 auto。本章转人工，不落「作者已放行」")
        try:
            st.mark_chapter_need_human(proj, st.load_state(proj), num)
        except Exception:  # noqa: BLE001
            ctx.log("warn", f"第 {num} 章 转人工标记写入失败")
        return [], [], "", prose
    _wc_items, _wc_blocking, _wc_verdict = gates.word_count_precheck(proj, num, prose, ctx.cfg)
    wc_note = f"（字数提示：{_wc_blocking[0]}）" if _wc_verdict else ""
    manual_rounds = 0
    blocking_review: list = []
    advisory_review: list = []
    verdict_review = "AUTHOR_PASS"
    while True:
        issues = ctx.gate("G8", f"人工审校 第{num}章{wc_note}：输入**阻断级**问题，每行一条；留空 = 通过",
                          chapter=num)
        if issues is None:
            # 作者选择回退：与自动 G8 同语义——保留人工审校开始前的原稿
            if prose != pre:
                _archive_inner_rollback(ctx, proj, num, "G8", prose)
                prose = pre
            if _session_usable(session):
                session.rollback_to(post_review_turns)
            blocking_review, gr.review_blocking = [], []
            ctx.log("warn", f"第 {num} 章 人工审校回退：保留原稿继续")
            break
        lines = [ln.strip(" -·") for ln in str(issues).splitlines() if ln.strip(" -·")]
        if not lines:
            blocking_review, advisory_review, verdict_review = [], [], "AUTHOR_PASS"
            gr.review_blocking = []
            try:
                st.save_review_findings(proj, st.load_state(proj), num, "AUTHOR_PASS", [], [], [])
            except Exception as e:  # noqa: BLE001
                ctx.log("warn", f"第 {num} 章 放行结论落盘失败（{e}）：本轮放行不会被记住，下次仍会拦")
            ctx.log("ok", f"第 {num} 章 人工审校通过（作者放行）")
            break
        if not slot_connection(ctx.cfg, SLOT_REVIEW):
            ctx.log("warn", f"第 {num} 章 人工审校填了 {len(lines)} 条问题，但审校槽未绑定连接，无法自动修复")
            blocking_review, gr.review_blocking = lines, lines
            gates.resolve_failed(ctx, f"第 {num} 章人工审校问题无法修复（审校槽未绑定连接）", gr)
            break
        blocking_review = lines
        gr.review_blocking = blocking_review
        manual_rounds += 1
        try:
            st.save_review_findings(
                proj, st.load_state(proj), num, "AUTHOR_ISSUES",
                [{"dim": "D_PLOT", "level": "fail", "text": t, "quote": "",
                  "root_layer": "ROOT_AUTHOR", "line": ""} for t in lines],
                lines, [])
        except Exception:
            pass
        ctx.log("warn", f"第 {num} 章 人工审校 {len(lines)} 条阻断 → AI 修复（第 {manual_rounds} 轮）")
        t_fix = session.turn_count() if _session_usable(session) else 0
        fix_kwargs = dict(chapter_num=num, findings=chr(10).join(lines), prose=prose,
                          project_header=project_header(proj),
                          chapter_header=_chap_header(ctx, proj, num))
        rewritten = _rewrite_phase(ctx, session, SLOT_REVIEW, PHASE_REVIEW_FIX,
                                   prompts.REVIEW_FIX_PROMPT, fix_kwargs, prose=prose,
                                   label=f"人工审校修复 第{manual_rounds}轮", num=num)
        # 修复稿健全性守卫（与自动修复环同款）
        looks_like_plan = rewritten.lstrip().startswith("===")
        too_short = len(rewritten.strip()) < max(300, int(len(prose) * 0.5))
        if rewritten.strip() and not looks_like_plan and not too_short:
            prose = rewritten
        else:
            ctx.log("warn", f"第 {num} 章 人工审校修复返回非正文，保留原稿（问题清单仍生效，可回退或继续填）")
        _cap = _review_round_cap(gates_cfg)
        if manual_rounds >= _cap:
            ctx.log("warn", f"第 {num} 章 人工审校修复已达 {manual_rounds} 轮上限（上限 {_cap} 轮，N-06 配置生效），请最终裁决")
    return blocking_review, advisory_review, verdict_review, prose


def _chapter_review(ctx, num: int, prose: str, votes: int = None,
                    done_votes: list = None, vote_saver=None, session=None) -> tuple:
    """v2 6 维最终审核（多轮投票 + 引证验真；用 FINAL_REVIEW_PROMPT）

    Args:
        votes: 投票数；None=取 gates.review_votes（默认 3）；修复环复扫传
               gates.review_votes_recheck（默认 1）控成本

    Returns:
        (blocking, advisory, verdict) 三元组
        - blocking: 阻断级 issue 列表（兼容 v1 解析）
        - advisory: 建议级 issue 列表
        - verdict: PASS / PASS_WITH_NOTES / REJECT / REJECT-HARD / ''（解析失败）

    v1 fallback: 若 LLM 没按 v2 格式输出（含 ===VERDICT=== 段）→ 自动回退 v1 解析
    """
    proj = ctx.proj
    # 调整二（pace_boundaries["deslop_review"]）：去味/扩写轮刚写入的缓存单元在
    # 首票发车前需要注册窗口——v12 实测 review miss/章 19.8k 中相当部分是写延迟。
    _pace_after_long_call(ctx, session, boundary="deslop_review")
    # 字数预检（本地，零 LLM）：短章直接 REJECT，不花审校调用
    wc_items, wc_blocking, wc_verdict = gates.word_count_precheck(proj, num, prose, ctx.cfg)
    if wc_verdict:
        ctx.log("warn", f"第 {num} 章 字数预检未过：{wc_blocking[0]}（跳过审校 LLM）")
        try:
            st.save_review_findings(proj, st.load_state(proj), num,
                                    wc_verdict, wc_items, wc_blocking, [])
        except Exception:
            pass
        return wc_blocking, [], wc_verdict
    if votes is None:
        votes = max(1, int(ctx.cfg.get("gates", {}).get("review_votes", 3)))
    try:
        v2 = review_with_votes(ctx, num, prose, votes,
                           done_votes=done_votes, vote_saver=vote_saver, session=session)
    except PipelineStopped:
        # A-7：用户停止不是审校失败——吞掉会把「停止」记成「审校通过」再定稿落库
        raise
    except Exception as e:
        # A-7/C-2：审校异常不许回空票（空票=假 PASS：上游按 verdict==""+无阻断
        # 当「审校通过」定稿）。转人工留名，绝不静默造凭据
        ctx.log("warn", f"第 {num} 章 6 维审校调用失败（{e}）→ 本章转人工，不按审校通过处理")
        try:
            st.mark_chapter_need_human(proj, st.load_state(proj), num)
        except Exception:
            ctx.log("warn", f"第 {num} 章 转人工标记写入失败（见上一条日志）")
        return [], [], ""
    ctx.review_v2 = v2   # 根因溯源复用验真后的 items，不重解析原始输出
    if v2.get("unreviewed"):
        # 审校没按协议产出（网关吞格式/整章回声/旗标改动）——留名字，不许静默当"无问题"
        ctx.log("warn", f"第 {num} 章 6 维审校未产出协议段（{v2.get('unstructured_votes')} 票空转）"
                        f"→ 本章标记需人工，不按审校通过处理")
        try:
            st.mark_chapter_need_human(proj, st.load_state(proj), num)
        except Exception:
            pass
        return [], [], ""
    if v2["verdict"]:
        # 落盘 v2 结果
        try:
            st.save_review_findings(proj, st.load_state(proj), num,
                                    v2["verdict"], v2["items"],
                                    v2["blocking"], v2["advisory"])
        except Exception:
            pass
        return v2["blocking"], v2["advisory"], v2["verdict"]
    # fallback: v1 解析
    blocking, advisory = parse_review_findings(ctx.review_raw or "")
    return blocking, advisory, ""


def parse_review_findings(text: str) -> tuple:
    """v1 解析（===BLOCKING=== / ===ADVISORY=== 两段），返回 (blocking, advisory) 文本列表"""
    blocking, advisory = [], []
    section = None
    for line in (text or "").splitlines():
        line = line.strip()
        if line.startswith("===BLOCKING==="):
            section = "blocking"
            continue
        if line.startswith("===ADVISORY==="):
            section = "advisory"
            continue
        if not line:
            continue
        if line in ("无", "- 无", "（无）", "-无"):
            continue
        item = line.lstrip("-•* ").strip()
        if not item:
            continue
        if section == "blocking":
            blocking.append(item)
        elif section == "advisory":
            advisory.append(item)
    return blocking, advisory


# ---- v2 6 维最终审核解析 ----

_DIM_MAP = {
    "===A_GOLDEN_OPEN===": "A_GOLDEN_OPEN",
    "===B_PAYOFF===": "B_PAYOFF",
    "===C_FINGER===": "C_FINGER",
    "===D_PLOT===": "D_PLOT",
    "===E_CHARACTER===": "E_CHARACTER",
    "===F_HOOK===": "F_HOOK",
}


_HARD_ROOTS = ("ROOT_CORE", "ROOT_GLOBAL_SUMMARY", "ROOT_OUTLINE",
               "ROOT_OUTLINE_UNIT", "ROOT_WORLDBOOK", "ROOT_REGEX")


def compute_verdict(summary: dict, items: list, declared: str = "") -> str:
    """审校判决计算（纯函数；单次审校与多轮投票聚合共用）

    0.21.0 G2 修复：计数门禁权威优先于模型显式声明——模型写 `===VERDICT=== PASS`
    绝不能覆盖已统计出的 `fail>=1`；模型声明只允许收紧（如 fail=0 时自判 REJECT）
    或在计数缺席时兜底。REJECT/REJECT-HARD 再做硬根因升级。
    """
    dec = (declared or "").strip().upper()
    if dec not in ("PASS", "PASS_WITH_NOTES", "REJECT", "REJECT-HARD"):
        dec = ""
    fail_n = int((summary or {}).get("fail", 0) or 0)
    marg_n = int((summary or {}).get("marginal", 0) or 0)
    unjudged_n = int((summary or {}).get("unjudged", 0) or 0)
    if fail_n >= 2:
        verdict = "REJECT"
    elif fail_n == 1:
        # 若模型声明更严（REJECT/REJECT-HARD），尊重从严；否则至少 PASS_WITH_NOTES，禁洗白 PASS
        verdict = dec if dec in ("REJECT", "REJECT-HARD") else "PASS_WITH_NOTES"
    elif dec in ("REJECT", "REJECT-HARD", "PASS_WITH_NOTES"):
        verdict = dec
    elif unjudged_n > 0:
        # 0.21.0 P0：弃权/无证据 ≠ PASS（宁可落改进档复核，绝不静默通过）
        verdict = "PASS_WITH_NOTES"
    elif marg_n >= 2:
        verdict = "PASS_WITH_NOTES"
    else:
        verdict = "PASS"
    if verdict in ("REJECT", "REJECT-HARD"):
        for it in items or ():
            if it.get("level") == "fail" and it.get("root_layer") in _HARD_ROOTS:
                verdict = "REJECT-HARD"
                break
    return verdict


def verify_review_quotes(prose: str, parsed: dict) -> dict:
    """引证验真（P1）：逐条用代码核验【原文引证】是否真在正文里

    编造/记错的引证（验真失败）= 该条作废 → fail 降 marginal 并加前缀；
    降级后重算 summary/blocking/advisory/verdict（原判决可能建立在假引证上）。
    空引证条目不在此处理（修复环另有回收/降级策略）。返回 mutated parsed。
    """
    changed = False
    for it in parsed.get("items", []):
        q = (it.get("quote") or "").strip()
        if not q:
            continue
        ok, _reason = scan.verify_quote(prose, q)
        it["quote_verified"] = ok
        if not ok and it.get("level") == "fail":
            it["level"] = "marginal"
            it["text"] = "[引证未验真] " + it.get("text", "")
            changed = True
    if changed:
        summary = {"pass": 0, "marginal": 0, "fail": 0}
        blocking, advisory = [], []
        for it in parsed.get("items", []):
            lvl = it.get("level")
            if lvl in summary:
                summary[lvl] += 1
            if lvl == "fail":
                blocking.append(it.get("text", ""))
            elif lvl == "marginal":
                advisory.append(it.get("text", ""))
        parsed["summary"] = summary
        parsed["blocking"] = blocking
        parsed["advisory"] = advisory
        # 原判决基于假引证，丢弃显式声明按计数门禁重算
        parsed["verdict"] = compute_verdict(summary, parsed.get("items", []), "")
    return parsed


# ---- 调整四：紧凑票解析（writing.review_compact，缺省关）----

_QUOTE_REF_RE = re.compile(r"^段(\d{1,4})句(\d{1,4})$")
_SENT_SPLIT_RE = re.compile(r"(?<=[。！？；])")


def resolve_quote_ref(prose: str, quote_ref: str) -> str:
    """「段N句M」→ 原文片段（段号口径与 span_edit.annotate 一致：非空行含标题行）。

    定位不到（段/句越界、格式不符）返回空串——由 verify_review_quotes 的既有
    纪律接管（空引证不作废条目，但 fail 失去逐字证据）。"""
    m = _QUOTE_REF_RE.match(str(quote_ref or "").strip())
    if not m:
        return ""
    n, k = int(m.group(1)), int(m.group(2))
    paras = [ln.strip() for ln in (prose or "").split("\n") if ln.strip()]
    if not (1 <= n <= len(paras)):
        return ""
    sents = [s.strip() for s in _SENT_SPLIT_RE.split(paras[n - 1]) if s.strip()]
    if not (1 <= k <= len(sents)):
        return ""
    return sents[k - 1]


_COMPACT_VALID_LEVELS = ("pass", "marginal", "fail", "unjudged")
_COMPACT_ROOTS_OK = ("ROOT_CORE", "ROOT_GLOBAL_SUMMARY", "ROOT_OUTLINE",
                     "ROOT_OUTLINE_UNIT", "ROOT_WORLDBOOK", "ROOT_REGEX", "ROOT_PROSE")


def parse_compact_review_json(raw: str, prose: str) -> dict | None:
    """紧凑票 JSON → 既有 v2 结构（字段映射，验真/聚合/修复环零改动）。

    非 JSON / 六维不全 / 维度名或 score 非法 / 缺 verdict → None（调用方回退
    长文解析并触发长文格式重投——schema 过刚时的软着陆）。"""
    text = (raw or "").strip()
    if text.startswith("```"):
        lines = text.split("\n")
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    l, r = text.find("{"), text.rfind("}")
    if l < 0 or r <= l:
        return None
    try:
        data = json.loads(text[l:r + 1])
    except ValueError:
        return None
    dims = data.get("dimensions") if isinstance(data, dict) else None
    if not isinstance(dims, list) or not dims:
        return None
    dim_names = set(_DIM_MAP.values())
    items, blocking, advisory = [], [], []
    summary = {"pass": 0, "marginal": 0, "fail": 0}
    seen = set()
    for d in dims:
        if not isinstance(d, dict):
            return None
        name = str(d.get("dim", "")).strip().upper()
        level = str(d.get("score", "")).strip().lower()
        if name not in dim_names or level not in _COMPACT_VALID_LEVELS or name in seen:
            return None
        seen.add(name)
        root = str(d.get("root", "")).strip().upper()
        text_one = str(d.get("one_line", "")).strip()
        quote = resolve_quote_ref(prose, d.get("quote_ref"))
        items.append({
            "dim": name, "level": level, "text": text_one,
            "quote": quote, "quote_ref": str(d.get("quote_ref", "")).strip(),
            "quote_unresolved": not quote and bool(str(d.get("quote_ref", "")).strip()),
            "root_layer": root if root in _COMPACT_ROOTS_OK
                          else ("ROOT_PROSE" if level == "fail" else ""),
            "line": "",
        })
        if level == "fail":
            blocking.append(text_one)
            summary["fail"] += 1
        elif level == "marginal":
            advisory.append(text_one)
            summary["marginal"] += 1
        elif level == "unjudged":
            advisory.append(f"[UNJUDGED] {text_one}")
            summary["unjudged"] = summary.get("unjudged", 0) + 1
        else:
            summary["pass"] += 1
    if seen != dim_names:
        return None   # 协议：六维缺一视为评审无效 → 回退长文重投
    declared = str(data.get("verdict", "")).strip().upper()
    if declared not in ("PASS", "PASS_WITH_NOTES", "REJECT", "REJECT-HARD"):
        return None
    confidence = str(data.get("confidence", "")).strip().lower()
    if confidence not in ("high", "medium", "low"):
        confidence = ""
    return {
        "verdict": compute_verdict(summary, items, declared),
        "items": items,
        "blocking": blocking,
        "advisory": advisory,
        "summary": summary,
        "confidence": confidence,
        "compact": True,
    }


def parse_final_review_v2(text: str) -> dict:
    """v2 6 维解析 FINAL_REVIEW_PROMPT 输出。

    Returns:
        {
            "verdict": "PASS" | "PASS_WITH_NOTES" | "REJECT" | "REJECT-HARD" | "",
            "items": [
                {"dim": "A_GOLDEN_OPEN", "level": "pass|marginal|fail", "text": "...",
                 "quote": "...", "root_layer": "ROOT_PROSE|...", "line": "..."}, ...
            ],
            "blocking": [issue_text, ...],   # fail 维度的 text
            "advisory": [issue_text, ...],   # marginal 维度的 text
            "summary": {"pass": N, "marginal": M, "fail": K},
        }
    """
    text = text or ""
    items = []
    blocking = []
    advisory = []
    summary = {"pass": 0, "marginal": 0, "fail": 0}
    verdict = ""

    # 阶段 1：解析 6 维 ===X_xxx=== 段
    cur_dim = None
    cur_level = None
    cur_text_parts = []
    cur_quote = ""
    cur_root = ""

    def _flush():
        nonlocal cur_dim, cur_level, cur_text_parts, cur_quote, cur_root
        if cur_dim and cur_level:
            text_joined = " ".join(cur_text_parts).strip()
            items.append({
                "dim": cur_dim,
                "level": cur_level,
                "text": text_joined,
                "quote": cur_quote,
                "root_layer": cur_root or ("ROOT_PROSE" if cur_level == "fail" else ""),
                "line": "",  # 行号定位（暂未启用）
            })
            if cur_level == "fail":
                blocking.append(text_joined)
                summary["fail"] += 1
            elif cur_level == "marginal":
                advisory.append(text_joined)
                summary["marginal"] += 1
            elif cur_level == "pass":
                summary["pass"] += 1
            elif cur_level == "unjudged":
                summary["unjudged"] = summary.get("unjudged", 0) + 1
                advisory.append(f"[UNJUDGED] {text_joined}")
        cur_dim = None
        cur_level = None
        cur_text_parts = []
        cur_quote = ""
        cur_root = ""

    for line in text.splitlines():
        raw = line.rstrip()
        stripped = raw.strip()
        # 6 维标记行
        matched_dim = None
        for marker, dim_name in _DIM_MAP.items():
            if stripped.startswith(marker):
                matched_dim = dim_name
                break
        if matched_dim:
            _flush()  # 上一维结束
            cur_dim = matched_dim
            rest = stripped
            for marker in _DIM_MAP:
                rest = rest.replace(marker, "").strip()
            # rest 形如 "[pass/marginal/fail] + 1 句理由 + 【原文引证："..."】 + → root: ..."
            # 真机缺陷③根因：prompt 规定 [fail] 括号式，旧实现只认裸词 " fail "，括号式全部漏判
            cur_level = ""
            m_lvl = re.match(r"[\[\(]?\s*(pass|marginal|fail|unjudged)\s*[\]\)]?", rest, re.I)
            if m_lvl:
                cur_level = m_lvl.group(1).lower()
                rest = rest[m_lvl.end():].strip()
            cur_text_parts = [rest]
            # 抽引证
            if "【原文引证：" in rest:
                q = rest.split("【原文引证：", 1)[1]
                if "】" in q:
                    cur_quote = q.split("】")[0].strip('"').strip()
            # 抽根因
            if "→ root:" in rest or "→ root " in rest:
                r = re.search(r"→\s*root[:\s]+(ROOT_\w+)", rest)
                if r:
                    cur_root = r.group(1)
            continue
        # ===WORST_QUOTES=== / ===TOTAL=== / ===END=== 触发 flush
        if stripped.startswith("===WORST_QUOTES===") or \
           stripped.startswith("===TOTAL===") or \
           stripped.startswith("===END==="):
            _flush()
            continue
        # 追加到当前维度（多行场景：→ root: ROOT_xxx 在后续行）
        if cur_dim is not None:
            cur_text_parts.append(raw)
            # 顺带扫后续行的根因标记
            if not cur_root:
                m = re.search(r"→\s*root[:\s]+(ROOT_\w+)", raw)
                if m:
                    cur_root = m.group(1)
            # 顺带扫后续行的原文引证（真实评审引证常落在维度标记行之后数行）
            if not cur_quote and "【原文引证：" in raw:
                q = raw.split("【原文引证：", 1)[1]
                if "】" in q:
                    cur_quote = q.split("】")[0].strip('"').strip()
    _flush()  # 末尾

    # 阶段 2：解析 verdict（===VERDICT=== 段 → 正文关键词 → 计数门禁 + 硬伤升级）
    declared = ""
    m = re.search(r"===VERDICT===\s*\n?\s*(\w+)", text)
    if m:
        declared = m.group(1).strip().upper()
    if declared not in ("PASS", "PASS_WITH_NOTES", "REJECT", "REJECT-HARD"):
        declared = ""
        up = text.upper()
        for v in ("REJECT-HARD", "REJECT", "PASS_WITH_NOTES"):
            if v in up:
                declared = v
                break
    verdict = compute_verdict(summary, items, declared)

    # ===CONFIDENCE=== 置信度行（E3.2 CISC：gates.review_confidence_vote 开启时
    # prompt 要求票尾追加；merge_review_votes 据此加权）。缺省空串＝票无置信度。
    confidence = ""
    m_conf = re.search(r"===CONFIDENCE===\s*\n?\s*(high|medium|low)\b", text, re.I)
    if m_conf:
        confidence = m_conf.group(1).lower()

    # 阶段 3：verdict 与 findings 一致性兜底（真机缺陷③）。
    # 模型可能用 markdown 写维度（### A_GOLDEN_OPEN：fail …）导致 ===X=== 协议段
    # 全部缺失、blocking 为空——修复轮与 G8 失去抓手。两级兜底：
    #   a) markdown/自由格式维度行扫描：维度名后跟 fail/marginal → 补解析 items
    #   b) 仍为空 → 从总评段合成一条 blocking（标注「未结构化」，保证不静默丢失）
    if verdict in ("REJECT", "REJECT-HARD") and not blocking:
        for line in text.splitlines():
            s = line.strip()
            if not s or s.startswith("==="):
                continue
            for dim_name in _DIM_MAP.values():
                m = re.search(rf"{dim_name}\s*[:：\-—\]]*\s*\[?(fail|marginal)\]?", s, re.I)
                if m:
                    level = m.group(1).lower()
                    issue_text = s[m.end():].strip(" ：:—-") or f"{dim_name} {level}"
                    items.append({"dim": dim_name, "level": level, "text": issue_text[:200],
                                  "quote": "", "root_layer": "ROOT_PROSE" if level == "fail" else "",
                                  "line": ""})
                    if level == "fail":
                        blocking.append(issue_text[:200])
                        summary["fail"] += 1
                    else:
                        advisory.append(issue_text[:200])
                        summary["marginal"] += 1
                    break
    if verdict in ("REJECT", "REJECT-HARD") and not blocking:
        m = re.search(r"===VERDICT===[^\n]*\n(.{0,400})", text, re.S)
        gist = (m.group(1) if m else text[:300]).strip()
        gist = re.sub(r"\s+", " ", gist)[:200]
        blocking.append(f"[未结构化评审] {gist or '评审否决但未给出结构化问题，请人工复核'}")
        summary["fail"] += 1

    return {
        "verdict": verdict,
        "items": items,
        "blocking": blocking,
        "advisory": advisory,
        "summary": summary,
        "confidence": confidence,
    }


def _record_hook_ledger(proj: str, num: int, directive, prose: str) -> bool:
    """0.21.0：写入 追踪/钩子账本.json（幂等按章覆盖），复活 _carry_block 承接义务链。"""
    import json as _json
    path = os.path.join(proj, "追踪", "钩子账本.json")
    hook_type = str(getattr(directive, "hook_type", "") or "").strip() if directive else ""
    summary = ""
    if directive:
        summary = str(getattr(directive, "chapter_end_open_question", "") or "").strip()
        if not summary:
            summary = str(getattr(directive, "cen", "") or "").strip()
    if not summary and prose:
        paras = [ln.strip() for ln in prose.splitlines() if ln.strip() and not ln.strip().startswith("#")]
        if paras:
            summary = paras[-1][:120]
    if not summary:
        return False
    rows = []
    if os.path.exists(path):
        try:
            raw = _json.load(open(path, encoding="utf-8"))
            rows = raw.get("rows", []) if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
        except (OSError, ValueError):
            rows = []
    rows = [r for r in rows if not (isinstance(r, dict) and int(r.get("num") or 0) == int(num))]
    rows.append({"num": int(num), "position": "章尾", "type": hook_type,
                 "summary": summary[:160]})
    rows.sort(key=lambda r: int(r.get("num") or 0) if isinstance(r, dict) else 0)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        _json.dump({"version": 1, "rows": rows}, f, ensure_ascii=False, indent=2)
    return True


def _save_review_findings(proj: str, num: int, findings: list,
                          verdict: str = "", source: str = "review"):
    """0.21.0 G3：统一经 canon_audit.save_review_findings_all 写 JSON+MD 单一权威源"""
    try:
        from .canon_audit import save_review_findings_all
        save_review_findings_all(proj, num, findings, verdict=verdict, source=source)
    except Exception as e:  # noqa: BLE001
        logging.getLogger("qianbi.stages").warning(
            "第 %s 章 审校发现落盘失败：%s", num, e)


TRACKING_DELTA_RECONCILE = 10   # V2：每 10 章一次全量对账（防增量漂移）


def _tracking_delta_on(ctx, num: int) -> bool:
    """V2 增量台账开关（0.21.0 T1 默认开启）：writing.tracking_delta 开且非对账章"""
    return bool(((ctx.cfg or {}).get("writing", {}) or {}).get("tracking_delta", True))         and num % TRACKING_DELTA_RECONCILE != 0


def _update_tracking(ctx, num: int, prose: str, session=None) -> dict:
    if _tracking_delta_on(ctx, num):
        try:
            return _update_tracking_delta(ctx, num, prose, session)
        except Exception:  # noqa: BLE001
            # 可靠性红线（深度研究 §4）：delta 解析/合并失败 → 回退全量重述，
            # 绝不把增量碎片当全文写盘。多花一次调用只发生在失败章。
            logging.getLogger("qianbi.stages").warning(
                "第 %s 章 增量台账失败，回退全量模式", num, exc_info=True)
    return _update_tracking_full(ctx, num, prose, session)


def _update_tracking_full(ctx, num: int, prose: str, session=None) -> dict:
    proj = ctx.proj
    prompt = prompts.TRACKING_UPDATE_PROMPT.format(
        chapter_num=num,
        roster=_roster(proj),
        prose=prose[:6000],
        character_state=project.read_file(project.get_tracking_path(proj, "角色状态"))[:2000],
        foreshadow_table=project.read_file(project.get_tracking_path(proj, "伏笔"))[:2000],
        timeline=project.read_file(project.get_tracking_path(proj, "时间线"))[:1500],
        old_context=project.read_file(project.get_tracking_path(proj, "上下文"))[:1500]
        or "（尚无写作上下文）",
        worldbook=worldbook_text(proj, max_chars=2500, num=num) or "（世界书为空）",
        project_header=project_header(proj),
        chapter_header=_chap_header(ctx, proj, num),
    )
    ctx.last_prompt = prompt
    if _use_session(ctx, session, SLOT_HELPER, PHASE_TRACKING):
        _session_seed(session, prose)
        _s4_freeze = bool(((ctx.cfg or {}).get("writing", {}) or {})
                          .get("s4_static_freeze", False)) \
            or bool(((ctx.cfg or {}).get("writing", {}) or {})
                    .get("head_rebuild", False))
        if _s4_freeze and hasattr(session, "open_chapter"):
            # S4-c（卷会话）：{character_state}/{foreshadow_table}/{timeline}/
            # {old_context}/{worldbook} 五节与本章开幕轮/会话历史逐字重复 →
            # 短引用行（TRACKING_SESSION_REF）；{roster} 花名册是追踪的功能性
            # 输入，保留。S1 卷会话/章会话走 else，请求体逐字节不变。
            turn_text = prompts.session_turn_text(prompts.TRACKING_UPDATE_PROMPT).format(
                chapter_num=num,
                roster=_roster(proj), prose=prose,
                character_state=TRACKING_SESSION_REF,
                foreshadow_table=TRACKING_SESSION_REF,
                timeline=TRACKING_SESSION_REF,
                old_context=TRACKING_SESSION_REF,
                worldbook=TRACKING_SESSION_REF,
                project_header=project_header(proj),
                chapter_header=_chap_header(ctx, proj, num))
        else:
            turn_text = prompts.session_turn_text(prompts.TRACKING_UPDATE_PROMPT).format(
                chapter_num=num,
                roster=_roster(proj), prose=prose,
                character_state=project.read_file(project.get_tracking_path(proj, "角色状态"))[:2000],
                foreshadow_table=project.read_file(project.get_tracking_path(proj, "伏笔"))[:2000],
                timeline=project.read_file(project.get_tracking_path(proj, "时间线"))[:1500],
                old_context=project.read_file(project.get_tracking_path(proj, "上下文"))[:1500]
                or "（尚无写作上下文）",
                worldbook=worldbook_text(proj, max_chars=2500, num=num) or "（世界书为空）",
                project_header=project_header(proj),
                chapter_header=_chap_header(ctx, proj, num))
        ctx.last_prompt = turn_text
        result = _session_ask(ctx, session, SLOT_HELPER, turn_text,
                              phase=PHASE_TRACKING, stream=False)
    else:
        result = clean_llm_output(ctx.router.client(SLOT_HELPER).chat(prompt,
                                                        phase=PHASE_TRACKING))
    updates = parse_tracking_updates(result)
    # 反哺自动档⑤：同一次输出里的新实体/新规则/实体演进/世界观揭示 → 回写世界书（零新增 LLM）
    try:
        entities, rules = memory.parse_entity_rules(result)
        evolutions, reveals = memory.parse_evolution_reveals(result)
        if entities or rules or evolutions or reveals:
            memory.upsert_worldbook_entries(proj, num, entities, rules,
                                            evolutions, reveals)
    except Exception:  # noqa: BLE001
        logging.getLogger("qianbi.stages").exception("追踪反哺回写失败（第 %s 章）", num)
    applied = {}
    for name, content in updates.items():
        path = project.get_tracking_path(proj, name)
        prev_state = project.read_file(path)
        # 0.21.0：伏笔单格长度压紧，防止单格膨至 1,592 字挤爆输出上限截断时间线
        if name == "伏笔":
            content = memory.clamp_foreshadow_md(content, max_cell=120)
        # C3 幽灵数字校验：角色状态更新中的数字必须能在正文/既有状态中找到出处
        if name == "角色状态":
            content = _verify_tracking_numbers(prose, prev_state, content)
        # 0.21.0：写入前完整性守卫——拒绝腰斩表格/骤降残稿覆盖旧档（根治 B3 静默毁档）
        _ok, _why = memory.tracking_write_ok(prev_state, content, name)
        if not _ok:
            ctx.log("error", f"第 {num} 章 追踪完整性守卫拒写[{name}]：{_why}（保留旧档）")
            try:
                from . import ledger_view
                ledger_view.report_anomaly(
                    "tracking_truncated", "error", ch=int(num),
                    dedup_key=f"tracking_truncated:{num}:{name}",
                    msg=f"第 {num} 章追踪文件[{name}]疑似截断被拒写：{_why}")
            except Exception as _ae:  # noqa: BLE001
                ctx.log("warn", f"第 {num} 章 截断告警落账失败：{_ae}")
            continue
        if name == "时间线":
            _tl_warn = memory.detect_timeline_chapter_as_day(content, num)
            if _tl_warn:
                ctx.log("warn", f"第 {num} 章 时间线异常提示：{_tl_warn}")
        if name == "上下文":
            project.write_file(path, f"# 写作上下文\n\n{content}\n")
        else:
            project.write_file(path, content)
        # 0.21.0：伏笔.md 合法写入时同步结构化 追踪/伏笔表.json（不再恒为 30B 空表）
        if name == "伏笔":
            try:
                _parsed_fb = tracking_store.parse_foreshadow_md(content)
                if _parsed_fb:
                    tracking_store.apply_foreshadow_upserts(proj, _parsed_fb)
            except Exception as _fe:  # noqa: BLE001
                ctx.log("warn", f"第 {num} 章 伏笔表.json 同步失败（不阻断）：{_fe}")
        applied[name] = content
    return applied


_NUM_RE = re.compile(r"\d+(?:\.\d+)?")
_NUM_CTX_RE = re.compile(
    r"(?:余额|剩余|当前|现存|已消耗|已用|还有|仅剩|共|总)\s*[为是：:至]?\s*(\d+(?:\.\d+)?)")


def _verify_tracking_numbers(prose: str, prev_state: str, content: str) -> str:
    """校验角色状态更新中的数字：必须在正文原文或既有状态中出现过，否则标注存疑"""
    prose_nums = set(_NUM_RE.findall(prose or ""))
    prev_nums = set(_NUM_RE.findall(prev_state or ""))
    known = prose_nums | prev_nums
    suspicious = []
    for num in _NUM_CTX_RE.findall(content or ""):
        if num not in known:
            suspicious.append(num)
    if suspicious:
        flag = ("\n\n> ⚠️ 数字校验：以下数值（%s）未在正文原文或既有状态中出现，"
                "疑似推算/编造，请人工核对后修正。" % "、".join(sorted(set(suspicious))))
        content = (content or "") + flag
        logging.getLogger("qianbi.stages").warning(
            "追踪数字校验：角色状态出现幽灵数字 %s（本章 %s）", sorted(set(suspicious)), len(prose_nums))
    return content


def parse_tracking_updates(text: str) -> dict:
    updates = {}
    mapping = {"角色状态": "角色状态", "伏笔": "伏笔", "时间线": "时间线", "上下文": "上下文"}
    parts = re.split(r"===\s*([^=\n]+?)\s*===", text or "")
    for i in range(1, len(parts) - 1, 2):
        key = mapping.get(parts[i].strip())
        if key:
            content = parts[i + 1].strip()
            if content and content != "无变化":
                updates[key] = content
    return updates


def _extract_json_block(text: str) -> dict:
    """从回复中提取第一个平衡的 JSON 对象（```json 围栏或裸对象均可）"""
    import json as _json
    t = text or ""
    fence = t.find("```json")
    if fence >= 0:
        t = t[fence + 7:]
    start = t.find("{")
    if start < 0:
        raise ValueError("无 JSON 对象")
    dec = _json.JSONDecoder()
    obj, _ = dec.raw_decode(t[start:])
    if not isinstance(obj, dict):
        raise ValueError("JSON 非对象")
    return obj


def _cast_checklist(proj: str, num: int, outline: str) -> str:
    """本章出场角色清单（V2.1 完整性自检的输入）：sidecar/花名册中名字出现在
    细纲里的角色 + 提示补检正文新角色"""
    from .tracking_store import load_characters
    chars = load_characters(proj)
    names = list(chars.get("order") or chars.get("characters", {}).keys())
    hit = [n for n in names if n and n in (outline or "")]
    out = "、".join(hit[:12]) if hit else "（花名册角色均未在细纲点名——请按正文实际出场判断）"
    return out + "——逐个自检五字段与状态记录，有变化才出条目；正文新角色走 new。"


def _timeline_recent(proj: str, n: int = 2) -> str:
    """时间线最近 n 行数据行（供补丁器对齐格式，不含全表）"""
    rows = []
    for line in (project.read_file(project.get_tracking_path(proj, "时间线")) or "").splitlines():
        t = line.strip()
        if t.startswith("|") and t.endswith("|") \
                and not set(t.replace("|", "").strip()) <= {"-", ":", " "} \
                and not t.startswith("| 故事内时间"):
            rows.append(t)
    return "\n".join(rows[-n:]) or "（时间线尚空）"


def _update_tracking_delta(ctx, num: int, prose: str, session=None) -> dict:
    """V2.1 增量台账（writing.tracking_delta，缺省关）：JSON 补丁协议。

    LLM 只输出本章变更（键控 upsert + 追加记录行），本地由 tracking_store
    键控合并进 sidecar 并渲染派生 markdown 视图——输出量绑定「本章出场实体数」
    而非章数（根除照抄膨胀：V6 实测 13 章从 1.3k 涨到 8192 截顶）。
    解析失败 → 旧 markdown 增量 → 全量重述（三层回退）。"""
    proj = ctx.proj
    from . import tracking_store
    outline = project.read_file(project.get_outline_path(proj, num))
    kw = dict(
        chapter_num=num,
        prose=prose,
        character_table=tracking_store.character_brief_table(proj),
        cast_checklist=_cast_checklist(proj, num, outline),
        foreshadow_table=tracking_store.render_foreshadow_md(proj)[:1200],
        timeline_recent=_timeline_recent(proj),
        old_context=project.read_file(project.get_tracking_path(proj, "上下文"))[:1200]
        or "（尚无写作上下文）",
        worldbook=worldbook_text(proj, max_chars=2500, num=num) or "（世界书为空）",
        roster=_roster(proj),
        project_header=project_header(proj),
        chapter_header=_chap_header(ctx, proj, num),
    )
    if _use_session(ctx, session, SLOT_HELPER, PHASE_TRACKING):
        _session_seed(session, prose)
        turn_text = prompts.session_turn_text(prompts.TRACKING_PATCH_PROMPT).format(**kw)
        # 调整一（writing.instruction_in_head）：输出 schema 与硬规则已在卷级冻结头
        # （通用措辞版），会话轮从协议标记处截断只留材料槽——剥不到则保留全文。
        if bool(((ctx.cfg or {}).get("writing", {}) or {}).get("instruction_in_head", False)):
            _i = turn_text.find(prompts.TRACKING_OUTPUT_MARKER)
            if _i > 0:
                turn_text = (turn_text[:_i].rstrip("\n") + "\n\n"
                             "（输出 JSON schema 与硬规则见系统「追踪补丁协议」"
                             "（卷级冻结）；本步照常执行，仍严格输出唯一一个 json 代码块。）")
            else:
                logging.getLogger("qianbi.stages").warning(
                    "第 %s 章追踪轮未匹配到输出协议标记（模板变了？），本轮保留全文指令", num)
        ctx.last_prompt = turn_text
        result = _session_ask(ctx, session, SLOT_HELPER, turn_text,
                              phase=PHASE_TRACKING, stream=False)
    else:
        prompt = prompts.TRACKING_PATCH_PROMPT.format(**kw)
        ctx.last_prompt = prompt
        result = clean_llm_output(ctx.router.client(SLOT_HELPER).chat(
            prompt, phase=PHASE_TRACKING))
    patch = _extract_json_block(result)

    # ---- 应用补丁（键控合并 + 派生视图渲染）----
    applied = []
    ch = patch.get("characters") or {}
    changed = tracking_store.apply_character_updates(
        proj, num, ch.get("updates") or [], ch.get("records") or [], ch.get("new") or [])
    if changed:
        project.write_file(project.get_tracking_path(proj, "角色状态"),
                           tracking_store.render_characters_md(proj))
        applied.append("角色状态(%d)" % len(changed))
    fs = (patch.get("foreshadow") or {}).get("upserts") or []
    fs_changed = tracking_store.apply_foreshadow_upserts(proj, fs)
    if fs_changed:
        project.write_file(project.get_tracking_path(proj, "伏笔"),
                           tracking_store.render_foreshadow_md(proj))
        applied.append("伏笔(%d)" % len(fs_changed))
    tl_rows = (patch.get("timeline") or {}).get("rows") or []
    if tl_rows:
        existing_tl = project.read_file(project.get_tracking_path(proj, "时间线"))
        _tl_mono_err = tracking_store.detect_timeline_monotonic_error(existing_tl, tl_rows, num)
        if _tl_mono_err:
            ctx.log("warn", f"第 {num} 章 时间线单调校验拦截：{_tl_mono_err}（拒绝异常行写入）")
        else:
            delta_md = ("| 故事内时间 | 章节 | 事件 |\n|---|---|---|\n" + "\n".join(
                "| %s | %s | %s |" % (r.get("故事内时间", ""), r.get("章节", "第%d章" % num),
                                      r.get("事件", "")) for r in tl_rows))
            from .memory import merge_table_rows
            merged, _ch = merge_table_rows(existing_tl, delta_md, key_col=-1)
            _tl_ok, _tl_why = memory.tracking_write_ok(existing_tl, merged, "时间线")
            if not _tl_ok:
                ctx.log("error", f"第 {num} 章 增量时间线守卫拒写：{_tl_why}")
            else:
                project.write_file(project.get_tracking_path(proj, "时间线"), merged)
                applied.append("时间线(%d)" % len(tl_rows))
    try:
        _arc = tracking_store.compact_and_archive_foreshadow(proj)
        if _arc.get("archived_now"):
            # 0.21.0 P0：归档后同步重渲染 追踪/伏笔.md，杜绝 ch10 全量对账复活已归档条目
            project.write_file(project.get_tracking_path(proj, "伏笔"),
                               tracking_store.render_foreshadow_md(proj))
            applied.append("伏笔归档(%d)" % _arc["archived_now"])
    except Exception as _ae:  # noqa: BLE001
        ctx.log("warn", f"第 {num} 章 伏笔归档失败（不阻断）：{_ae}")
    # A10（v16 总案）：上下文增量合并——context_adds/context_updates 只写本章变化，
    # 不再让模型全量复述上下文文件（实测 4.9k out/章的大头）；模型若仍输出旧版
    # context 全文字段则按旧路径全量替换（向后兼容）。
    _ctx_path = project.get_tracking_path(proj, "上下文")
    _prev_ctx = project.read_file(_ctx_path)
    _ctx_merged = _merge_context_delta(_prev_ctx, patch)
    if _ctx_merged is not None:
        _cok, _cwhy = memory.tracking_write_ok(_prev_ctx, _ctx_merged, "上下文")
        if _cok:
            project.write_file(_ctx_path, _ctx_merged)
            applied.append("上下文(增量)")
        else:
            ctx.log("error", f"第 {num} 章 增量上下文守卫拒写：{_cwhy}")
    else:
        ctx_text = str(patch.get("context") or "").strip()
        if ctx_text:
            _new_ctx = f"# 写作上下文\n\n{ctx_text}\n"
            _cok, _cwhy = memory.tracking_write_ok(_prev_ctx, _new_ctx, "上下文")
            if _cok:
                project.write_file(_ctx_path, _new_ctx)
                applied.append("上下文")
            else:
                ctx.log("error", f"第 {num} 章 增量上下文守卫拒写：{_cwhy}")

    # ---- 世界书反哺（JSON 数组适配旧解析器，零新增 LLM）----
    wb = patch.get("worldbook") or {}
    _sec = ""
    if wb.get("new_entities"):
        _sec += "===新实体===\n" + "\n".join("｜".join(str(x) for x in r) for r in wb["new_entities"]) + "\n"
    if wb.get("new_rules"):
        _sec += "===新规则===\n" + "\n".join("｜".join(str(x) for x in r) for r in wb["new_rules"]) + "\n"
    if wb.get("evolutions"):
        _sec += "===实体演进===\n" + "\n".join("｜".join(str(x) for x in r) for r in wb["evolutions"]) + "\n"
    if wb.get("reveals"):
        _sec += "===世界观揭示===\n" + "\n".join("｜".join(str(x) for x in r) for r in wb["reveals"]) + "\n"
    if _sec:
        try:
            entities, rules = memory.parse_entity_rules(_sec)
            evolutions, reveals = memory.parse_evolution_reveals(_sec)
            if entities or rules or evolutions or reveals:
                memory.upsert_worldbook_entries(proj, num, entities, rules,
                                                evolutions, reveals)
        except Exception:  # noqa: BLE001
            logging.getLogger("qianbi.stages").exception("追踪反哺回写失败（第 %s 章）", num)

    ctx.log("info", f"第 {num} 章 增量台账(JSON补丁)：{', '.join(applied) or '零变更'}")
    return {"applied": applied}


# ---------- 0.21.0 钩型轮换指令（Q10）与缺账自愈补跑（T6） ----------

def _hook_rotation_directive(proj: str, start: int) -> str:
    """读取最近已登记钩型，若连续 2 章相同则注入轮换指令（Q10）"""
    import json as _json
    path = os.path.join(proj, "追踪", "钩子账本.json")
    try:
        with open(path, encoding="utf-8") as f:
            data = _json.load(f)
        rows = data.get("rows") if isinstance(data, dict) else []
        recent = [str(r.get("type") or r.get("hook_type") or "").strip() for r in (rows or [])
                  if isinstance(r, dict) and int(r.get("num") or r.get("ch") or 0) < int(start)
                  and str(r.get("type") or r.get("hook_type") or "").strip()]
        if len(recent) >= 2 and recent[-1] == recent[-2]:
            return (f"\n\n【钩型轮换约束】最近两章均使用「{recent[-1]}」钩型，"
                    f"第 {start} 章起请强制切换为其他钩型（如信息缺口/反差悬念/利益倒挂/关系突变）。")
    except (OSError, ValueError) as _he:
        logging.getLogger("qianbi.stages").debug("钩子账本读取失败（忽略轮换约束）：%s", _he)
    return ""


def set_usage_chapter(num: int) -> None:
    """复用 stages→usage 既有依赖边同步用量章号，避免上层模块新增反向导入。"""
    from .. import usage as _usage_mod
    _usage_mod.set_chapter(num)


def backfill_chapter_accounting(ctx, num: int) -> bool:
    """0.21.0 T6：为「正文已在盘、但追踪/摘要记账缺失」的历史章补跑记账（不重写正文）。"""
    proj = ctx.proj
    prose = ""
    title = ""
    for n, fn, p in project.list_chapters(proj):
        if n == num:
            prose = project.read_file(p)
            title = re.sub(r"\.md$", "", fn or "")
            title = re.sub(r"^第\s*\d+\s*章[_\s：:·-]*", "", title)
            break
    if not prose.strip():
        return False
    ok = False
    set_usage_chapter(num)
    try:
        _res = _update_tracking(ctx, num, prose, session=None)
        if isinstance(_res, dict) and (_res.get("applied") or any(
                k not in ("applied",) for k in _res)):
            ok = True
    except Exception as e:  # noqa: BLE001
        ctx.log("warn", f"第 {num} 章 补账[追踪]失败：{e}")
    try:
        excerpt = (prose[:2000] + "\n…\n" + prose[-800:]) if len(prose) > 3000 else prose[:3000]
        sp = prompts.CHAPTER_SUMMARY_PROMPT.format(
            chapter_num=num, title=title or f"第{num}章", prose_excerpt=excerpt,
            project_header=project_header(proj), chapter_header=_chap_header(ctx, proj, num))
        _raw_s = clean_llm_output(ctx.router.client(SLOT_HELPER).chat(
            sp, phase=PHASE_CH_SUMMARY))
        _lines = _raw_s.splitlines()
        summ = _lines[0].strip() if _lines else ""
        if summ:
            memory.append_chapter_summary(proj, num, title or f"第{num}章", summ)
            ok = True
    except Exception as e:  # noqa: BLE001
        ctx.log("warn", f"第 {num} 章 补账[摘要]失败：{e}")
    return ok
