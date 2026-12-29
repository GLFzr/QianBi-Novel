# -*- coding: utf-8 -*-
"""0.21.0 全量修复回归测试：覆盖 G2/G3/G6/G7/Q4/Q5/Q6/Q7/Q8/T1/T4/T5/P1-P5/S1/S3/C4/C5/E2/E5/D-4。"""
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


def test_slots_resolves_direct_conn_id():
    from app.slots import slot_connection
    cfg = {
        "connections": [
            {"id": "c-write", "model": "m-write"},
            {"id": "c-review", "model": "m-review"},
        ],
        "slots": {"writing": "c-write", "helper": "c-write", "review": "c-write"},
    }
    assert slot_connection(cfg, "c-review")["model"] == "m-review"
    assert slot_connection(cfg, "nonexistent")["model"] == "m-write"


def test_free_model_zero_cost_and_budget_profiles():
    from app.core import ledger_view as lv, model_policy as mp
    assert mp.is_free_model("hy4-flash-free") is True
    assert mp.is_free_model("deepseek-chat") is False
    assert lv.cost_of("hy4-flash-free", 500_000, 200_000) == 0.0
    assert lv.cost_of("deepseek-chat", 1_000_000, 0) > 0
    assert mp.budget_profile_name("hy4-flash-free") == "free_verbose"
    assert mp.budget_profile_name("deepseek-reasoner") == "reasoning"
    assert mp.budget_profile_name("deepseek-chat") == "standard"


def test_security_audit_error_detection():
    from app.llm.client import _is_security_audit_fail, LLMError
    assert _is_security_audit_fail(400, "[security_audit_fail] 违规内容暂停输出") is True
    assert _is_security_audit_fail(400, "invalid max_tokens") is False
    e = LLMError("blocked", retryable=False, security_audit=True)
    assert e.security_audit is True and e.retryable is False


def test_fallback_switch_event_logged(tmp_path):
    from app.core import model_policy as mp
    mp.record_fallback_switch(str(tmp_path), 12, "hy4-flash-free", "hungerg-free", "timeout")
    p = tmp_path / "追踪" / "session_events.jsonl"
    assert p.exists()
    row = json.loads(p.read_text(encoding="utf-8").strip())
    assert row["event"] == "fallback_model_switch" and row["to_model"] == "hungerg-free"


def test_l0_constraints_forbidden_frozen_attrs_gf_payout(tmp_path):
    from app.core import l0_constraints as l0c
    proj = str(tmp_path)
    # forbidden punct
    hits = l0c.check_forbidden_zones(["不得出现破折号"], "他沉默了——没有说话。")
    assert hits and hits[0]["rule"] == "forbidden-punct"
    # frozen medium conflict
    outline = "### 核心硬事实冻结表\n- 信件：白色信封，邮戳江城\n"
    fhits = l0c.check_frozen_facts(outline, "他打开电子邮件，查了发件IP。")
    assert any(h["rule"] == "frozen-medium-conflict" for h in fhits)
    # name drift
    dhits = l0c.check_name_drift("陆沅看着窗外。陆笙低声说：“走吧。”", ["陆沅"])
    assert any(h["rule"] == "name-drift-suspect" for h in dhits)
    # hard attrs gender + side
    l0c.upsert_hard_attr(proj, "沈砚", gender="男", side_marks={"耳伤": "左耳"})
    ahits = l0c.check_hard_attrs(proj, "沈砚抬起头，她冷笑一声。沈砚摸了摸右耳。")
    rules = {h["rule"] for h in ahits}
    assert "hard-attr-gender" in rules and "hard-attr-side" in rules
    assert "沈砚" in l0c.render_hard_attrs_block(proj)
    # genre words
    ghits = l0c.check_genre_core_words("科幻悬疑", "他坐在桌前看空白的表格。" * 80)
    assert ghits and ghits[0]["rule"] == "genre-word-missing"
    # goldfinger ledger
    r1 = l0c.record_goldfinger_event(proj, 1, 5, "init", level=1, cap=10)
    assert r1["balance"] == 5 and not r1["warnings"]
    r2 = l0c.record_goldfinger_event(proj, 2, -8, "overdraft")
    assert r2["warnings"]
    assert "金手指余额账本" in l0c.render_goldfinger_block(proj)
    # entity payout
    ov = l0c.update_entity_payout(proj, 20, "这一章里什么都没提", ["无碑会"])
    assert ov and ov[0][0] == "无碑会"
    assert "无碑会" in l0c.render_overdue_entity_directive(proj, 20)
    # diverse names
    names = l0c.suggest_diverse_names(count=4)
    assert len(names) == 4 and all("砚" not in n for n in names)


def test_contracts_validators_and_quality_dims(tmp_path):
    from app.core import contracts as ct
    assert ct.validate_core_setting("太短了")["status"] == "DEGRADED"
    good_set = "主角 金手指 消耗 限制 反噬 成长 授权自创 核心冲突 角色 势力"
    assert ct.validate_core_setting(good_set)["ok"] is True
    bad_out = "第1卷（共30章）\n第2卷（共30章）\n"
    assert ct.validate_volume_outline(bad_out, total_words_wan=30, chapter_words=3000)["status"] == "DEGRADED"
    assert ct.validate_chapter_plan_math(30, 3000, 100)["ok"] is True
    assert ct.validate_chapter_plan_math(30, 3000, 150)["ok"] is False
    assert ct.validate_outline_budget("场景一 500字，场景二 500字", 2000)
    assert ct.repeat_ratio_limit_for_genre("权谋") > ct.repeat_ratio_limit_for_genre("悬疑")
    assert ct.title_matches_outline("第005章 旧案", "旧案") is True
    assert ct.has_chapter_nodes_for_range("### 第1章\n...", 1, 2) is True
    assert "轻量分章卡" in ct.unit_chapter_card_hint(11, 15)
    assert ct.mark_downstream_stale(str(tmp_path), 10, "改设定")
    qd = ct.quality_dimensions_advisory("他沉默看着桌子。" * 120)
    assert qd["notes"]


def test_gates_clean_trim_and_rhythm(tmp_path):
    from app.core import gates
    assert gates.trim_lower_bound_ok("字" * 2382, "字" * 1660, 2000, 0.1)[0] is False
    assert gates.trim_lower_bound_ok("字" * 2382, "字" * 1950, 2000, 0.1)[0] is True
    dup_p = "这是一段足够长的逐字重复测试段落内容用来验证自动去重。"
    cleaned, acts = gates.hygiene_auto_clean(f"# 第1章\n\n{dup_p}\n\n{dup_p}\n\n本案第4日")
    assert cleaned.count(dup_p) == 1 and "本案第4日" not in cleaned and len(acts) == 2
    wall = "他走进房间看了看四周觉得一切都很不对劲。" * 12
    split_txt, cnt = gates.split_brick_wall_paragraphs(wall, max_len=120)
    assert cnt >= 1 and "\n\n" in split_txt
    assert gates.check_paragraph_rhythm(wall)


def test_state_clear_need_human_and_review_stamp(tmp_path):
    from app.core import state as st
    proj = str(tmp_path)
    s = st.load_state(proj)
    st.mark_chapter_need_human(proj, s, 5)
    assert st.is_chapter_need_human(st.load_state(proj), 5) is True
    assert st.clear_chapter_need_human(proj, st.load_state(proj), 5) is True
    assert st.is_chapter_need_human(st.load_state(proj), 5) is False
    entry = st.stamp_review_version(proj, st.load_state(proj), 5, "abcdef1234567890xx", "PASS")
    assert entry["prose_sha"] == "abcdef1234567890"


def test_tracking_store_monotonic_and_archive(tmp_path):
    from app.core import tracking_store as ts
    proj = str(tmp_path)
    err1 = ts.detect_timeline_monotonic_error("| 第5日 | 第10章 | 事件 |", [{"故事内时间": "第3日"}], 11)
    assert "倒退" in err1
    err2 = ts.detect_timeline_monotonic_error("| 第4日 | 第20章 | 事件 |", [{"故事内时间": "第128日"}], 128)
    assert "章号" in err2
    ts.apply_foreshadow_upserts(proj, [
        {"伏笔": "旧线索", "状态": "已回收"},
        {"伏笔": "活线索", "状态": "推进中"},
    ])
    res = ts.compact_and_archive_foreshadow(proj)
    assert res["archived_now"] == 1 and res["active"] == 1


def test_canon_audit_unified_findings_and_ref_check(tmp_path):
    from app.core import canon_audit as ca
    assert ca.canon_ref_resolvable("青铜门", "世界书：青铜门只在子时开启") is True
    assert ca.canon_ref_resolvable("虚空神殿", "世界书：青铜门只在子时开启") is False
    ca.save_review_findings_all(str(tmp_path), 7, ["问题A"], verdict="REJECT", source="review")
    j = json.loads((tmp_path / "pipeline_debug" / "review_findings.json").read_text(encoding="utf-8"))
    md = (tmp_path / "pipeline_debug" / "review_findings.md").read_text(encoding="utf-8")
    assert j["chapters"]["7"]["blocking_count"] == 1 and "问题A" in md


def test_co_writing_d1_helpers_and_supervisor_conclusion(tmp_path):
    from app.core import co_writing as cw, co_dialogue as cd, state as st
    assert cw.scoped_prose_transcript_key(3) == "cw_prose_ch3"
    s = {}
    assert cw.set_cw_turn_mode(s, "write") == "write"
    assert cw.get_cw_turn_mode(s) == "write"
    assert cw.set_cw_turn_mode(s, "bogus") == "discuss"
    f = tmp_path / "ch1.md"
    f.write_text("v1", encoding="utf-8")
    r1 = cw.external_file_changed(str(f), 0.0)
    f.write_text("v2 changed", encoding="utf-8")
    r2 = cw.external_file_changed(str(f), r1["mtime"], r1["sha"])
    assert r2["changed"] is True
    assert cd.supervisor_report_has_conclusion("===CONCLUSION=== 通过") is True
    assert cd.parse_supervisor_report("===CONCLUSION=== 需调整（缺钩子）")[0] is True


def test_planted_defects_rotation_has_active_ids():
    from tests.planted_defects import load_defects, check_rotation
    data = load_defects()
    active = data["rotation"]["active_ids"]
    assert len(active) >= 12
    rot = check_rotation(active, rounds=2)
    assert len(rot) >= 1


def test_default_config_v0210_full_switches():
    from app import config as cfg_mod
    w = cfg_mod.DEFAULT_CONFIG["writing"]
    assert w["tracking_delta"] is True
    assert w["auto_blurb"] is True
    assert w["opening_bestof"] == 0
    assert cfg_mod.DEFAULT_CONFIG["gates"]["canon_auto_adopt"] is False
