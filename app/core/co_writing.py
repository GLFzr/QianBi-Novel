# -*- coding: utf-8 -*-
"""共写档交互状态机（主线程驱动；对话/总结调用由 bridge 经 co_dialogue worker 执行）

- 六阶段：创建项目 → 核心设定 → 剧情总大纲 → 世界书与正则 → 单元细纲 → 正文写作
- 确认 = 总结定稿落盘 + 状态机前进；打回 = 级联失效下游产物并归档 + 阶段回退；
  reopen = 世界书回看软切（不级联删除，重确定后返回原阶段）。
- 与自动档完全隔离：只写 state['cw']，绝不碰 state['stage']。
"""
import datetime
import os
import re
import shutil

from .. import project
from . import state as st
from .co_dialogue import prev_handoff, transcript_text

logger = __import__("logging").getLogger("qianbi.core")

# 追踪文件里以表格记登的两份（伏笔表/时间线）：表头+分隔行之后仍有非空行才算登记
_TRACK_TABLE_FILES = ("伏笔.md", "时间线.md")

# ---- 软开局子态常量（cw['soft']；语义见 CoWriting.soft_card_step docstring）----
SOFT_OFF = ""            # 未武装/已消费——零行为
SOFT_STEP1 = "s1"        # 示例立项卡（创建项目阶段）
SOFT_STEP2 = "s2"        # 示范讨论卡（剧情总纲阶段，草案生成后一次）
SOFT_HANDOFF = "hand"    # 交还卡片（第一章锁定后）
SOFT_DONE = "done"       # 已消费（跳过/手改/交还完成/项目关闭）——不再触发

# 示例值本地写死随版本走（方案 §5：不做云下发）。灵感与示范追问文案取自
# w3_onboarding §2 站⑤/方案 v1 §3.3 定稿文案。
SOFT_EXAMPLE_IDEA = ("小城旧书铺的店员发现，被写上批注的旧书三天后都会应验批注内容"
                     "——他开始用批注帮人改命，直到一本写着自己名字的书出现")
SOFT_EXAMPLE_REPLY = "第二章的反派动机再落地一点，别只用台词交代"

# 逐字段旁注（key, 标签, 这栏在定什么/填坏了会怎样——方案 §3.2）
SOFT_FIELD_NOTES = (
    ("genre", "题材", "决定提示词特化，选错了随时可换"),
    ("platform", "平台", "影响字数与节奏习惯，可随时改"),
    ("words", "目标字数", "决定细纲批次与节奏预算，填坏了不会坏稿"),
    ("idea", "一句话点子", "Agent 立项的第一粒种子，越具体越好"),
)


def _read_lines(path: str) -> list:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.readlines()
    except OSError:
        return []


def tracking_has_entries(proj: str) -> bool:
    """追踪文件是否有真登记（CW-G7 确认卡判据；模板骨架不算）。

    伏笔表/时间线：跳过表头与分隔行，其后任一行存在非空单元格即算；
    角色状态：存在一条非标题/非引语提示的正文行即算。读不了 = 没登记。
    """
    track_dir = os.path.join(proj, "追踪")
    for name in _TRACK_TABLE_FILES:
        rows = [ln for ln in _read_lines(os.path.join(track_dir, name))
                if ln.strip().startswith("|")]
        for ln in rows[2:]:
            cells = [c.strip() for c in ln.strip().strip("|").split("|")]
            if any(cells):
                return True
    for ln in _read_lines(os.path.join(track_dir, "角色状态.md")):
        t = ln.strip()
        if t and not t.startswith(("#", ">", "|")):
            return True
    return False


class CoWriting:
    """共写档状态机：纯状态与文件逻辑，可脱离 Qt 单测"""

    def __init__(self, proj: str):
        self.proj = proj

    # ---------- 状态读取 ----------

    def load(self) -> dict:
        state = st.load_state(self.proj)
        st.ensure_cw(state)
        return state

    def save(self, state: dict):
        st.save_state(self.proj, state)

    def stage_index(self, key: str) -> int:
        try:
            return st.CW_STAGE_ORDER.index(key)
        except ValueError:
            return 0

    def is_cw(self, state: dict = None) -> bool:
        state = state or self.load()
        return st.ensure_cw(state).get("mode") == "cw"

    def current_agent(self, state: dict = None) -> str:
        state = state or self.load()
        stage = st.ensure_cw(state).get("stage", st.STAGE_CW_PROJECT)
        if stage == st.STAGE_CW_PROJECT:
            return "创建项目（表单）"
        from .. import prompts
        role = prompts.CO_ROLES.get(stage)
        return role["agent"] if role else stage

    def stage_summary(self, state: dict) -> dict:
        """当前阶段：阶段key/标签/产物文件/可回退/可回看世界书/是否回看中"""
        cw = st.ensure_cw(state)
        stage = cw.get("stage", st.STAGE_CW_PROJECT)
        return {
            "key": stage,
            "label": st.CW_STAGE_LABELS.get(stage, stage),
            "index": self.stage_index(stage),
            "products": list(st.CW_STAGE_PRODUCTS.get(stage, [])),
            "rollbackable": stage != st.STAGE_CW_PROJECT,
            "canReopen": stage in st.CW_REOPEN_SOURCES,
            "reopening": bool(cw.get("reopening")),
        }

    # ---------- 档位迁移（受控切换：仅阶段空闲时可切，由 bridge 守卫）----------

    def migrate_mode(self, state: dict, to_cw: bool) -> dict:
        """cw ↔ 自动档切换：mode 粘性写 state['cw']['mode']；进共写档时推断续跑阶段"""
        cw = st.ensure_cw(state)
        was_cw = cw.get("mode") == "cw"
        cw["mode"] = "cw" if to_cw else "auto"
        if to_cw and not was_cw:
            cw["stage"] = self._resume_stage()
            cw["reopening"] = ""
        return cw

    def _resume_stage(self) -> str:
        """旧项目进入共写档：按产物存在性推断首个未完成阶段"""
        for stage in st.CW_STAGE_ORDER:
            if stage == st.STAGE_CW_PROSE:
                return stage
            rels = st.CW_STAGE_PRODUCTS.get(stage, [])
            if not all(os.path.isfile(os.path.join(self.proj, r)) for r in rels):
                return stage
        return st.STAGE_CW_PROSE

    # ---------- 确认（总结定稿后推进；product 落盘由 bridge 完成）----------

    def advance(self, state: dict) -> str:
        """状态机前进一格；cw_prose 为终态不前进"""
        cw = st.ensure_cw(state)
        cur = cw.get("stage", st.STAGE_CW_PROJECT)
        nxt = st.CW_NEXT.get(cur, cur)
        if nxt != cur:
            cw["stage"] = nxt
        return nxt

    def confirm_reopen_return(self, state: dict) -> str:
        """回看回边重确定：写回世界书/正则后返回原阶段"""
        cw = st.ensure_cw(state)
        ret = cw.get("reopening", "")
        cw["reopening"] = ""
        if ret:
            cw["stage"] = ret
        return ret

    # ---------- 打回（级联失效下游产物 + 归档）----------

    def preview_rollback(self, state: dict, stage_key: str = None) -> dict:
        """打回预演（CW-G7 确认卡数据源）：零删除、零写入、零 state 变更。

        返回 {stage, label, files, count, locked, tracking_nonempty}：
        - files/count：级联矩阵命中且盘上存在的产物（确认后将失效归档的清单）；
        - locked：全书已锁定章名单（打回不回滚锁定终稿，但确认卡必须点名）；
        - tracking_nonempty：追踪文件是否有真登记（同样不回滚，须提前告知）。
        """
        cw = st.ensure_cw(state)
        stage = stage_key or cw.get("stage", st.STAGE_CW_PROJECT)
        patterns = st.CW_ROLLBACK_CASCADE.get(stage, [])
        files = [p for p in self._resolve_patterns(patterns) if os.path.isfile(p)]
        locked = [n for n, _name, _p in project.list_chapters(self.proj)
                  if project.is_chapter_locked(self.proj, n)]
        return {
            "stage": stage,
            "label": st.CW_STAGE_LABELS.get(stage, stage),
            "files": files,
            "count": len(files),
            "locked": locked,
            "tracking_nonempty": tracking_has_entries(self.proj),
        }

    def rollback(self, state: dict, stage_key: str = None) -> dict:
        """打回指定阶段（缺省=当前阶段）：级联失效下游产物并归档，阶段回退到该阶段"""
        cw = st.ensure_cw(state)
        stage = stage_key or cw.get("stage", st.STAGE_CW_PROJECT)
        patterns = st.CW_ROLLBACK_CASCADE.get(stage, [])
        archived = self._invalidate(stage, patterns)
        cw["stage"] = stage
        cw["reopening"] = ""
        # 下游交接块随产物失效（交接有唯一属主，产物没了交接即作废）
        idx = self.stage_index(stage)
        for k in st.CW_STAGE_ORDER[idx:]:
            cw.get("handoff", {}).pop(k, None)
        # CW-G7：被删细纲对应章的 supervised/auto_fix 痕属下游——产物没了，
        # 「已比对/已自动改写过」的账就不能再挂着（否则下次确定会被旧痕放行）
        cleared = self._clear_downstream_marks(cw, archived)
        return {"archived": archived, "cleared_marks": cleared}

    @staticmethod
    def _clear_downstream_marks(cw: dict, archived: list) -> list:
        """清除归档细纲对应章的 supervised/auto_fix 键；返回被清章号"""
        nums = set()
        for p in archived:
            m = re.search(r"细纲_第(\d+)章\.md$", os.path.basename(p))
            if m:
                nums.add(int(m.group(1)))
        if not nums:
            return []
        for key in ("supervised", "auto_fix"):
            marks = cw.get(key)
            if isinstance(marks, dict):
                cw[key] = {k: v for k, v in marks.items()
                           if not str(k).isdigit() or int(k) not in nums}
        return sorted(nums)

    def _invalidate(self, stage: str, patterns: list) -> list:
        if not patterns:
            return []
        roll_dir = os.path.join(self.proj, "pipeline_debug", "rollback",
                                f"cw_{stage}_{datetime.datetime.now().strftime('%m%d_%H%M%S')}")
        removed = []
        try:
            os.makedirs(roll_dir, exist_ok=True)
            for p in self._resolve_patterns(patterns):
                if not os.path.isfile(p):
                    continue
                try:
                    shutil.copy2(p, os.path.join(roll_dir, os.path.basename(p)))
                    os.remove(p)
                    removed.append(p)
                except OSError as e:
                    logger.warning("打回归档失败 %s: %s", p, e)
        except OSError as e:
            logger.warning("打回目录创建失败: %s", e)
        return removed

    def _resolve_patterns(self, patterns: list) -> list:
        """解析失效模式：精确相对路径（设定/世界书.md）或 大纲 目录前缀（细纲_）"""
        files = []
        for pat in patterns:
            if pat.startswith("细纲_"):
                d = os.path.join(self.proj, "大纲")
                if os.path.isdir(d):
                    files.extend(os.path.join(d, n) for n in os.listdir(d)
                                 if n.startswith(pat) and n.endswith(".md"))
            else:
                files.append(os.path.join(self.proj, pat))
        return files

    # ---------- 世界书回看回边（reopen 软切：不级联删除）----------

    def reopen(self, state: dict, target: str = st.STAGE_CW_WORLDBOOK) -> str:
        """软切到目标阶段（保留下游转写与已锁定产物）；返回目标阶段 key"""
        cw = st.ensure_cw(state)
        if target not in st.CW_STAGE_ORDER or cw.get("stage") not in st.CW_REOPEN_SOURCES:
            return ""
        cw["reopening"] = cw.get("stage", "")
        cw["stage"] = target
        return target

    def can_reopen(self, state: dict) -> bool:
        cw = st.ensure_cw(state)
        return cw.get("stage") in st.CW_REOPEN_SOURCES

    # ---------- 交接与对话快照（供 bridge/QML）----------

    def handoff_text(self, state: dict, stage: str = None) -> str:
        stage = stage or st.ensure_cw(state).get("stage")
        return prev_handoff(state, stage)

    def transcript(self, state: dict, stage: str = None) -> list:
        stage = stage or st.ensure_cw(state).get("stage")
        return list(st.ensure_cw(state).get("transcript", {}).get(stage, []))

    def transcript_tail(self, state: dict, stage: str = None, max_chars: int = 4000) -> str:
        stage = stage or st.ensure_cw(state).get("stage")
        return transcript_text(state, stage, max_chars)

    # ---------- 单元细纲（M3：滚动批次 ±10 章）----------

    def unit(self, state: dict) -> dict:
        return dict(st.ensure_cw(state).get("unit", {}) or {})

    def set_unit(self, state: dict, start: int, target_end: int, topic: str) -> dict:
        """登记单元范围/主题（±10 章由批次生成时校验）"""
        u = st.ensure_cw(state).setdefault("unit", {})
        u["start"] = max(1, int(start or 0))
        u["target_end"] = max(0, int(target_end or 0))
        u["topic"] = (topic or "").strip()
        return u

    def next_outline_batch(self, state: dict, batch_size: int = 5) -> list:
        """滚动批次：已写正文下一章起（或单元起始章），取下一批缺失细纲的章

        ±10 章约束：批次完结章 ≤ 单元目标完结章 + 10；未设单元时不限。
        """
        unit = st.ensure_cw(state).get("unit", {}) or {}
        start = max(1, int(unit.get("start") or 0))
        n = max(start, project.next_chapter_num(self.proj))
        existing = {n2 for n2, _ in project.list_outlines(self.proj)}
        while n in existing:
            n += 1
        target_end = int(unit.get("target_end") or 0)
        limit = (target_end + 10) if target_end else n + batch_size * 8
        batch = []
        for k in range(batch_size):
            if n + k > limit:
                break
            batch.append(n + k)
        return batch

    # ---------- 软开局（OB-M1：示例代填 → 示范讨论 → 交还卡片；方案 v1 全量）----------
    #
    # cw['soft'] 子态机（与六阶段机正交，只随其自然舞台露卡）：
    #   ""    未武装/已消费——零行为（旧项目无此键同此，回归面=0）
    #   s1    示例立项卡（创建项目阶段）
    #   s2    示范讨论卡（剧情总纲阶段，Agent 出过草案后一次性出现）
    #   hand  交还卡片（第一章锁定后；示例代填已全部退场，只剩收官仪式）
    #   done  已消费（跳过/手改/交还完成/项目关闭）——永不再触发
    #
    # 红线（方案 §4）：不写 writing.run_mode（R17）；代填带 [示例] 留痕；不进演示
    # 硬隔离也不借演示内容；每个代填步可跳过；无 Key 只允许走到卡片为止。

    def soft_state(self, state: dict) -> str:
        return str(st.ensure_cw(state).get("soft") or "")

    def soft_arm(self, state: dict) -> bool:
        """武装软开局（仅新建项目时由 bridge 调）：共写档才生效。返回是否武装。"""
        cw = st.ensure_cw(state)
        if cw.get("mode") != "cw":
            return False
        if cw.get("soft"):
            return False   # 已表态过，绝不重投（方案 §5：不对存量补投）
        cw["soft"] = SOFT_STEP1
        return True

    def soft_consume(self, state: dict, final: str = SOFT_DONE,
                     only_active: bool = False) -> str:
        """消费软开局（三退出/项目关闭）。only_active=True 时仅活动态才消费。

        返回消费后的子态（未消费返回原态）——调用方据此决定是否刷 UI。
        """
        cw = st.ensure_cw(state)
        cur = str(cw.get("soft") or "")
        if only_active and cur not in (SOFT_STEP1, SOFT_STEP2, SOFT_HANDOFF):
            return cur
        cw["soft"] = final
        return final

    def soft_card_step(self, state: dict) -> str:
        """当前该露出的软开局卡片步（""=无卡片）。

        卡片只在其自然舞台出现：s1→创建项目阶段；s2→剧情总纲阶段且 Agent 已
        出过话（草案/回复在场）；hand→已锁定章存在（交还卡片常驻到三选一表态）。
        阶段不匹配一律 ""——卡片永不把用户堵死在路上（零死路）。
        """
        cw = st.ensure_cw(state)
        soft = str(cw.get("soft") or "")
        stage = cw.get("stage", st.STAGE_CW_PROJECT)
        if soft == SOFT_STEP1:
            return SOFT_STEP1 if stage == st.STAGE_CW_PROJECT else SOFT_OFF
        if soft == SOFT_STEP2:
            if stage != st.STAGE_CW_OUTLINE:
                return SOFT_OFF
            has_agent_reply = any(it.get("role") == "agent"
                                  for it in (cw.get("transcript", {}).get(stage) or []))
            return SOFT_STEP2 if has_agent_reply else SOFT_OFF
        if soft == SOFT_HANDOFF:
            locked = [n for n, _nm, _p in project.list_chapters(self.proj)
                      if project.is_chapter_locked(self.proj, n)]
            return SOFT_HANDOFF if locked else SOFT_OFF
        return SOFT_OFF


# ---------- 0.21.0 Discussion #1 核心底座（E5） ----------

def scoped_prose_transcript_key(chapter_num: int) -> str:
    """按章隔离的共写讨论转写键（cw_prose_chN），避免跨章讨论污染当前章"""
    try:
        n = 1 if isinstance(chapter_num, bool) else int(chapter_num or 1)
    except (TypeError, ValueError):
        n = 1
    return f"{st.STAGE_CW_PROSE}_ch{max(1, n)}"


def set_cw_turn_mode(state: dict, mode: str) -> str:
    """显式执行态：discuss（只讨论不改稿） / write（允许写改稿）；脏值回落 discuss"""
    cw = st.ensure_cw(state)
    norm = "write" if str(mode or "").strip().lower() == "write" else "discuss"
    cw["turn_mode"] = norm
    return norm


def get_cw_turn_mode(state: dict) -> str:
    return "write" if st.ensure_cw(state).get("turn_mode") == "write" else "discuss"


def external_file_changed(path: str, known_mtime: float, known_sha: str = "") -> dict:
    """检测磁盘 `.md` 文件是否被外部编辑器修改，供共写端提示重载而不覆盖手改"""
    import hashlib
    if not path or not os.path.isfile(path):
        return {"changed": False, "mtime": 0.0, "sha": ""}
    try:
        mt = os.path.getmtime(path)
        with open(path, "rb") as f:
            sha = hashlib.sha256(f.read()).hexdigest()[:16]
    except OSError:
        return {"changed": False, "mtime": known_mtime, "sha": known_sha}
    changed = (bool(known_sha) and sha != known_sha) or (
        not known_sha and known_mtime > 0 and abs(mt - known_mtime) > 0.001)
    return {"changed": bool(changed), "mtime": mt, "sha": sha}
