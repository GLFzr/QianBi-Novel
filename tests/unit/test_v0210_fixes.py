# -*- coding: utf-8 -*-
"""0.21.0 长程破局版核心修复回归测试

覆盖：
1. _pick_opening_beat / _opening_identity_brief / opening_score 元泄漏与长段惩罚
2. ledger_view 跨轮重放不误报 tracking_missing（仍抓真缺记账）
3. satisfaction._BEAT_LINE_RE 兼容「- 爽点：」
4. canon_audit 引文验真（拦张冠李戴）+ adoptions 防洗白/去重/候选落盘
5. memory 伏笔单格压紧 + 追踪防截断守卫 + 时间线章号当日数检测 + upsert 脏条目拦截
6. style_anchor 过滤系统方括号/时间戳污染
7. gates 防复读失控熔断（book03 ch040）+ 卫生四查（重段/泄漏/微动作/重名）
8. stages._record_hook_ledger + _carry_block 端到端往返 + 复读失控隔离至 废弃/
9. plot_stall 四信号停滞检测 + extract_volume_counts 兼容最终卷
10. app.__version__ == "0.21.0" 与 gen_budget 新默认值
"""
import json
import os
import sys
import types

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

import app as app_pkg  # noqa: E402
from app import config as cfg_mod, project as pj  # noqa: E402
from app.core import (canon_audit, gates, ledger_view, memory,  # noqa: E402
                      opening_score, orchestrator, plot_stall,
                      satisfaction, stages, style_anchor)
from app.core.chapter_directive import ChapterDirective  # noqa: E402


def test_version_and_budget_defaults():
    assert app_pkg.__version__ == "0.21.0"
    gb = cfg_mod.DEFAULT_CONFIG["writing"]["gen_budget"]
    assert gb == orchestrator.GEN_BUDGET_DEFAULTS
    assert gb["max_total_tokens"] == 262144
    assert gb["max_single_tokens"] == 65536
    assert cfg_mod.DEFAULT_CONFIG["writing"]["opening_bestof"] == 0
    assert cfg_mod.DEFAULT_CONFIG["gates"]["canon_auto_adopt"] is False


def test_opening_beat_skips_timestamp_and_score_penalizes_leaks(tmp_path):
    outline = (
        "### 第 1 章：雨后的遗物箱\n"
        "- 头部时间戳：本案第1日，雨后上午\n"
        "- 字数目标：2000 字\n"
        "- 阶段位置：开篇期\n"
        "- 章首钩子：门外有人敲了两下，递来一只封好的木箱。\n"
        "- 核心事件：主角验收木箱。\n"
    )
    beat = stages._pick_opening_beat(outline)
    assert "头部时间戳" not in beat and "本案第1日" not in beat
    assert "敲了两下" in beat

    proj = pj.create_project(str(tmp_path), "开篇测试")
    pj.write_file(os.path.join(proj, "设定", "题材定位.md"),
                  "## 主角设定\n- 姓名：周明\n- 性别：男\n- 年龄：28\n")
    brief = stages._opening_identity_brief(proj, outline)
    assert "周明" in brief and "男" in brief

    clean = "门栓晃了两下，周明却发现门缝里夹着半张湿票。「谁在外面？」"
    polluted = "本案第1日，08:46，[摘要级记忆消耗：19%]" + "长句叙述。" * 35
    assert opening_score.score(clean) > opening_score.score(polluted)


def test_ledger_view_no_false_tracking_missing_across_rounds():
    ledger_view.reset()
    try:
        ledger_view.set_project("/tmp/bookA")
        # 模拟上一进程已完成第 3 章（含 tracking）并被 rebuild() 回放
        ledger_view.rebuild({"ch": 3, "phase": "prose", "proj": "/tmp/bookA", "in": 100, "out": 50})
        ledger_view.rebuild({"ch": 3, "phase": "tracking", "proj": "/tmp/bookA", "in": 80, "out": 40})
        hits = ledger_view.observe({"ch": 4, "phase": "prose", "proj": "/tmp/bookA", "in": 100, "out": 50})
        assert not any(h["rule"] == "tracking_missing" for h in hits), hits

        # 但本进程内第 4 章没记账就翻到第 5 章，必须照常告警！
        hits2 = ledger_view.observe({"ch": 5, "phase": "prose", "proj": "/tmp/bookA", "in": 100, "out": 50})
        assert any(h["rule"] == "tracking_missing" and h["ch"] == 4 for h in hits2), hits2

        # 回放的第 8 章确无任何记账相位行时，同样要告警！
        ledger_view.rebuild({"ch": 8, "phase": "prose", "proj": "/tmp/bookA", "in": 100, "out": 50})
        hits3 = ledger_view.observe({"ch": 9, "phase": "prose", "proj": "/tmp/bookA", "in": 100, "out": 50})
        assert any(h["rule"] == "tracking_missing" and h["ch"] == 8 for h in hits3), hits3
    finally:
        ledger_view.reset()


def test_satisfaction_parses_real_outline_payoff_field():
    outline = "### 第 1 章\n- 爽点：职业判断小占优，当场逼出封箱程序。\n"
    # 引擎侧保持严格不注入，账本侧兜底读取真实「- 爽点：」行
    assert satisfaction.beat_of_outline(outline) == ""
    assert "职业判断小占优" in satisfaction.ledger_beat_of_outline(outline)
    row = satisfaction.ledger_row(1, outline, {"writing": {}})
    assert row and row["beats_declared"]
    # 显式「本章无节拍」优先于「- 爽点：」
    outline_gap = "### 第 2 章\n- 爽点：铺垫。\n- 本章爽点节拍：本章无节拍（低压承接）\n"
    assert satisfaction.ledger_row(2, outline_gap, {"writing": {}})["beats_declared"] == []
    # 「无显性爽点」视为无节拍
    outline_none = "### 第 3 章\n- 爽点：无显性爽点，功能是过渡。\n"
    assert satisfaction.ledger_beat_of_outline(outline_none) == ""
    # 兼容原实验字段
    outline2 = "### 第 4 章\n- 本章爽点节拍：亮出底牌压场。\n"
    assert "亮出底牌压场" in satisfaction.beat_of_outline(outline2)


def test_canon_audit_quote_verify_and_adoption_anti_laundering(tmp_path):
    prose = "韩素的纸夹扣住提交人栏，姜栀把外侧轻响压成一段断续节拍。"
    assert canon_audit._verify_quote_in_prose("姜栀把外侧轻响压成一段断续节拍", prose) is True
    assert canon_audit._verify_quote_in_prose("韩素把外侧轻响压成一段断续节拍", prose) is False

    viols = [{"quote": "司库抽齿记新规", "why": "底册无此条", "canon_ref": "底册无此条"}]
    raw_adopts = [
        {"name": "阿槐", "cat": "人物", "desc": "常驻配角"},               # 已有，应去重
        {"name": "司库抽齿记", "cat": "制度", "desc": "新制度"},          # 在 violations 中，禁洗白
        {"name": "代管规则｜截断", "cat": "制度", "desc": "残缺…"},       # 脏条目
        {"name": "青铜验符", "cat": "物品", "desc": "刻有暗纹的验符"},    # 合法新条目
    ]
    kept, dropped = canon_audit._filter_adoptions(
        str(tmp_path), raw_adopts, viols, known_text="主要角色：阿槐、顾砚")
    assert [x["name"] for x in kept] == ["青铜验符"]
    assert dropped == 3

    proj = pj.create_project(str(tmp_path), "候选测试")
    canon_audit._save_adoption_candidates(proj, 5, kept)
    cand_path = os.path.join(proj, "追踪", "待收编候选.json")
    data = json.load(open(cand_path, encoding="utf-8"))
    assert len(data["items"]) == 1 and data["items"][0]["name"] == "青铜验符"


def test_memory_tracking_guards_and_timeline_check():
    long_md = "| 伏笔 | 备注 |\n|---|---|\n| 铁钥 | " + "追加记录" * 80 + " |\n"
    clamped = memory.clamp_foreshadow_md(long_md, max_cell=80)
    row = clamped.splitlines()[-1]
    assert len(row.split("|")[2].strip()) <= 80

    ok, why = memory.tracking_write_ok("历史" * 400, "| 故事内时间 | 章节 | 事件 |\n| 第143章 | 罗闻", "时间线")
    assert not ok and "未闭合" in why

    ok2, why2 = memory.tracking_write_ok("旧内容。" * 250, "短截断", "上下文")
    assert not ok2 and "骤降" in why2

    ok3, _ = memory.tracking_write_ok("| a | b |\n", "| a | b |\n| 第2日 | 2 | 出城 |\n", "时间线")
    assert ok3

    assert memory.detect_timeline_chapter_as_day("本案第81日至第127章", 127)
    assert memory.detect_timeline_chapter_as_day("第4日午后……第128日拂晓", 128)
    assert memory.detect_timeline_chapter_as_day("第4日午后……第5日清晨", 6) == ""


def test_style_anchor_filters_metadata_pollution(tmp_path):
    proj = pj.create_project(str(tmp_path), "基准净化")
    body = "# 第1章 凌晨\n\n[摘要级记忆消耗：19%]\n\n本案第1日，00:46。\n\n周明推开铁门，冷风顺着门缝扑进来。"
    pj.write_file(pj.get_chapter_path(proj, 1, "凌晨"), body)
    style_anchor.backfill_from_chapter(proj, 1)
    text = style_anchor.anchor_text(proj)
    assert "摘要级记忆消耗" not in text and "本案第1日" not in text
    assert "周明推开铁门" in text


def test_gates_runaway_and_hygiene_checks(tmp_path):
    loop_text = "\n\n".join(["窑口外更鼓声又响了一下，他攥紧焦纸往门外退。"] * 20)
    is_run, uniq, total, ratio = gates.runaway_repeat_check(loop_text)
    assert is_run is True and uniq == 1 and total == 20 and ratio < 0.7

    normal = "\n\n".join(f"第{i}段描写不同的动作与对话细节，完全不重复推进剧情。" for i in range(12))
    assert gates.runaway_repeat_check(normal)[0] is False

    proj = pj.create_project(str(tmp_path), "卫生测试")
    pj.write_file(pj.get_chapter_path(proj, 1, "香线偏牌"), "# 第1章 香线偏牌\n\n内容。")
    dirty = (
        "本案第4日，她低头看着指尖、指节、掌心，又捏住指尖、指节、掌心。\n"
        "这一整段文字超过了二十个字，并且在本章中完全一字不差地出现了两次。\n"
        "回写日志只吐记录，不回答，不选择，不表达意志。\n"
        "这一整段文字超过了二十个字，并且在本章中完全一字不差地出现了两次。\n"
    )
    rules = {f.rule for f in gates.hygiene_findings(dirty, proj=proj, num=2, title="香线偏牌")}
    assert {"hygiene-dup-para", "hygiene-prompt-leak", "hygiene-body-tic", "hygiene-dup-title"} <= rules


def test_hook_ledger_roundtrip_and_carry_block(tmp_path):
    proj = pj.create_project(str(tmp_path), "钩子测试")
    d = ChapterDirective(hook_type="悬念", chapter_end_open_question="门外的铜铃为何在无风时响起？")
    assert stages._record_hook_ledger(proj, 1, d, "正文结尾。") is True
    carry = stages._carry_block(proj, 2)
    assert "承接义务" in carry and "悬念" in carry and "铜铃" in carry


def test_plot_stall_detection_and_final_volume_count(tmp_path):
    outline = (
        "### 第一卷：起局（1-20章）\n"
        "### 第二卷：暗潮（21-130章）\n"
        "### 最终卷：归岸（约4万字，20章）\n"
    )
    vols = plot_stall.extract_volume_counts(outline)
    assert sum(c for _h, c in vols) == 150

    proj = pj.create_project(str(tmp_path), "停滞测试")
    pj.write_file(os.path.join(proj, "设定", "题材定位.md"),
                  "## 主要势力表\n- 无碑会：隐秘反对势力\n")
    repeated = ("待核 候核 照录 旁注 空栏 不代签 姓名栏 复核人栏 说明栏。\n" * 6)
    for n in range(1, 5):
        pj.write_file(pj.get_chapter_path(proj, n, f"案{n}"), f"# 第{n}章\n\n{repeated}")
    canon_audit.apply_ledger_updates(proj, 1, {"时间": "第4日申末"})
    canon_audit.apply_ledger_updates(proj, 2, {"时间": "第4日申末"})
    canon_audit.apply_ledger_updates(proj, 3, {"时间": "第4日申末"})
    canon_audit.apply_ledger_updates(proj, 4, {"时间": "第4日申末"})
    res = plot_stall.assess_stall(proj, 5)
    assert res["stalled"] is True
    assert "防停滞破局指令" in res["directive_block"]
    assert res["same_day_run"] == 4
    assert res["office_density"] >= 8.0


def test_runaway_repeat_quarantined_in_finalize(tmp_path):
    proj = pj.create_project(str(tmp_path), "隔离测试")
    pj.write_file(pj.get_outline_path(proj, 1), "### 第1章 失控\n- 目标：测试隔离\n")
    loop = "# 第1章 失控\n\n" + "\n\n".join(["重复长段测试内容一直循环出现不停止。"] * 18)

    class _Client:
        def chat_stream(self, *_a, **_kw):
            return loop

        def chat(self, *_a, **_kw):
            return ""

    class _Ctx:
        def __init__(self):
            self.proj = proj
            self.cfg = {"gates": {"review_enabled": False}, "writing": {"chapter_word_target": 600}}
            self.router = types.SimpleNamespace(client=lambda _s: _Client())
            self.logs = []
            self.prompt_snapshots = {}
            self.last_prompt = ""
            self.review_raw = ""
            self.gen_trace = []
            self.gen_worldbooks = {}

        def gate(self, *_a, **_kw):
            return ""

        def consume_gate_idea(self):
            return ""

        def checkpoint(self):
            pass

        def step(self, *_a):
            pass

        def log(self, level, msg):
            self.logs.append(f"{level}|{msg}")

        def stream_chunk(self, _t):
            pass

        def stream_stage(self, _t):
            pass

        def auto_pause(self, reason):
            self.logs.append(f"pause|{reason}")

    ctx = _Ctx()
    rec = stages.chapter_microcycle(ctx, 1)
    assert rec.get("runaway_repeat") is True and rec.get("status") == "needs_fix"
    assert pj.list_chapters(proj) == [], "复读失控稿不得写入 正文/"
    assert os.path.isfile(os.path.join(proj, "废弃", "第001章_复读失控.md"))
