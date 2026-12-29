# -*- coding: utf-8 -*-
"""DemoDirector 共写引导链路回归测试（Issue #4）

覆盖三个根因：
1. cw_switch 在出厂默认已是 cw 档时死等 cwModeChanged（手动与 auto_mode 两条路）；
2. _enter_cw_stage() 未同步 b._cw_view 导致 CwDialogueDock.viewIsCurrent 为 False
   （输入框/发送按钮全灰）；cw_confirm() 推进阶段同样需同步 _cw_view；
3. cw_submit() 回归（d90f1f6 误删 state = b._cw.load()）导致 cw_send/cw_write_send
   必抛 NameError。
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

from app import project  # noqa: E402
from app.core import co_dialogue, state as st  # noqa: E402
from app.core.co_writing import CoWriting  # noqa: E402
from app.ui.demo_director import DemoDirector  # noqa: E402
from app.ui.demo_pack import DemoPack  # noqa: E402


class _Sig:
    def __init__(self):
        self.calls = []

    def emit(self, *args):
        self.calls.append(args)


class _FakeBridge:
    """够 DemoDirector 跑完 cw_switch → cw_confirm 的最小真桥替身（真实 CoWriting + 真项目目录）"""

    def __init__(self, proj: str, run_mode: str = "cw"):
        self.proj = proj
        self._mode = run_mode
        self._cw = CoWriting(proj)
        self._cw_view = st.STAGE_CW_PROJECT
        self._cw_mode = "discuss"
        self._cw_reply = ""
        self._busy = False
        self.cfg = {"general": {}}
        self.set_mode_calls = []
        self.console_logs = []
        self.sync_calls = 0

        self.demoCoach = _Sig()
        self.demoAction = _Sig()
        self.demoNav = _Sig()
        self.cwModeChanged = _Sig()
        self.cwStageChanged = _Sig()
        self.generalChanged = _Sig()
        self.toast = _Sig()

    def runMode(self) -> str:
        return self._mode

    def setRunMode(self, mode: str):
        self.set_mode_calls.append(mode)
        if mode == self._mode:
            return
        self._mode = mode
        self._cw_view = self._get_cw_stage_key()
        self.cwModeChanged.emit()

    def _get_cw_stage_key(self) -> str:
        return st.ensure_cw(st.load_state(self.proj)).get("stage", st.STAGE_CW_PROJECT)

    def _cw_save_state(self, state: dict):
        st.save_state(self.proj, state)

    def _cw_sync_messages(self):
        self.sync_calls += 1

    def _console_log(self, role: str, text: str):
        self.console_logs.append((role, text))

    def _set_cw_busy(self, v: bool):
        self._busy = bool(v)

    def _on_cw_done(self, text: str):
        if self._cw_mode == "discuss":
            text = co_dialogue.cap_discuss_reply(text)
        stage = self._get_cw_stage_key()
        state = self._cw.load()
        co_dialogue.transcript_append(state, stage, "agent", text)
        self._cw_save_state(state)
        self._cw_reply = ""
        self._cw_sync_messages()

    def defaultBooksRoot(self) -> str:
        return os.path.dirname(self.proj)


def _step_index(pack: DemoPack, step_id: str) -> int:
    for i, s in enumerate(pack.steps):
        if s.get("id") == step_id:
            return i
    raise AssertionError(f"script.json 缺少步骤 {step_id}")


def _make_director(tmp_path, run_mode: str = "cw", auto_mode: bool = False):
    proj = project.create_project(str(tmp_path), "演示测试书")
    state = st.load_state(proj)
    cw = st.ensure_cw(state)
    cw["mode"] = run_mode
    cw["stage"] = st.STAGE_CW_PROJECT
    st.save_state(proj, state)

    bridge = _FakeBridge(proj, run_mode=run_mode)
    pack = DemoPack.load()
    assert pack is not None
    director = DemoDirector.__new__(DemoDirector)
    director.bridge = bridge
    director.pack = pack
    director.step_idx = -1
    director.cw_turn_idx = 0
    director.demo_book_path = ""
    director._win = None
    director._shot_dir = ""
    director._shot_n = 0
    director.auto_mode = auto_mode

    class _InstantTimer:
        def __init__(self):
            self.started = []

        def stop(self):
            pass

        def start(self, ms):
            self.started.append(ms)

    class _InstantReplayer:
        @staticmethod
        def op_wait(_ms):
            return ("wait", _ms)

        @staticmethod
        def op_stream(text, _chars, _ms):
            return [("stream", text)]

        @staticmethod
        def play(_tl, on_done=None):
            if on_done:
                on_done()

    director._auto_timer = _InstantTimer()
    director._replayer = _InstantReplayer()
    bridge.cwModeChanged.emit = _make_cw_emitter(bridge, director)
    return director, bridge, pack, proj


def _make_cw_emitter(bridge: _FakeBridge, director: DemoDirector):
    orig_calls = bridge.cwModeChanged.calls

    def _emit(*args):
        orig_calls.append(args)
        director.on_cw_mode_changed()

    return _emit


def test_cw_switch_advances_immediately_when_already_cw(tmp_path):
    """新装默认已是 cw 档：进入 cw_switch 不再死等 cwModeChanged，且视图同步到 cw_core"""
    director, bridge, pack, proj = _make_director(tmp_path, run_mode="cw")
    director.step_idx = _step_index(pack, "cw_switch") - 1
    director._advance()

    assert director.step.get("id") == "cw_fill"
    assert bridge._get_cw_stage_key() == st.STAGE_CW_CORE
    assert bridge._cw_view == st.STAGE_CW_CORE
    assert bridge.cwModeChanged.calls == []
    assert bridge.cwStageChanged.calls


def test_cw_switch_waits_then_advances_on_auto_to_cw(tmp_path):
    """空书架 auto 档起步：进入 cw_switch 等待切换，真实切到 cw 后先对齐视图再进 cw_fill"""
    director, bridge, pack, proj = _make_director(tmp_path, run_mode="auto")
    director.step_idx = _step_index(pack, "cw_switch") - 1
    director._advance()

    assert director.step.get("id") == "cw_switch"
    assert bridge._get_cw_stage_key() == st.STAGE_CW_PROJECT

    # 切到共写时记录 fill_seq 发出瞬间的视图状态
    seen_stage = []
    orig_action_emit = bridge.demoAction.emit
    bridge.demoAction.emit = lambda payload: (
        seen_stage.append((bridge._get_cw_stage_key(), bridge._cw_view)),
        orig_action_emit(payload),
    )

    bridge.setRunMode("cw")

    assert director.step.get("id") == "cw_fill"
    assert bridge._get_cw_stage_key() == st.STAGE_CW_CORE
    assert bridge._cw_view == st.STAGE_CW_CORE
    assert seen_stage == [(st.STAGE_CW_CORE, st.STAGE_CW_CORE)]


def test_auto_fire_on_cw_switch_when_already_cw(tmp_path):
    """auto_mode 下直接调用 _auto_fire() 遇到已是 cw 档也不卡死"""
    director, bridge, pack, _proj = _make_director(tmp_path, run_mode="cw", auto_mode=True)
    director.step_idx = _step_index(pack, "cw_switch")

    director._auto_fire()

    assert director.step.get("id") == "cw_fill"
    assert bridge.set_mode_calls == []
    assert bridge._cw_view == st.STAGE_CW_CORE


def test_enter_cw_stage_realigns_drifted_view_without_cw_mode_signal(tmp_path):
    """cw.stage 已在 cw_core 但 _cw_view 滞留在 cw_project 时，只对齐视图且不发 cwModeChanged"""
    director, bridge, _pack, proj = _make_director(tmp_path, run_mode="cw")
    state = st.load_state(proj)
    st.ensure_cw(state)["stage"] = st.STAGE_CW_CORE
    st.save_state(proj, state)
    bridge._cw_view = st.STAGE_CW_PROJECT

    director._enter_cw_stage()

    assert bridge._cw_view == st.STAGE_CW_CORE
    assert bridge.cwStageChanged.calls
    assert bridge.cwModeChanged.calls == []


def test_cw_send_write_send_and_confirm_flow_end_to_end(tmp_path):
    """完整走完 cw_send → cw_write_send → cw_confirm：无 NameError、转写含 mode、阶段与视图一致"""
    director, bridge, pack, proj = _make_director(tmp_path, run_mode="cw")
    director.step_idx = _step_index(pack, "cw_switch") - 1
    director._advance()
    assert director.step.get("id") == "cw_fill"

    # cw_fill → cw_send
    director.step_done("fill_seq_done")
    assert director.step.get("id") == "cw_send"

    # 空文本不推进
    assert director.cw_submit("   ", "discuss") is False
    assert director.step.get("id") == "cw_send"

    # 第一轮发送（cw_send）
    assert director.cw_submit("预言必须付出等价代价", "discuss") is True
    assert director.step.get("id") == "cw_write_fill"
    items = st.ensure_cw(st.load_state(proj))["transcript"][st.STAGE_CW_CORE]
    assert items[0]["role"] == "user"
    assert items[0]["text"] == "预言必须付出等价代价"
    assert items[0]["mode"] == "discuss"
    assert items[1]["role"] == "agent"
    assert not bridge._busy

    # cw_write_fill → cw_write_send
    director.step_done("fill_seq_done")
    assert director.step.get("id") == "cw_write_send"

    # 第二轮发送（cw_write_send）
    assert director.cw_submit("按这个思路继续写", "compose") is True
    assert director.step.get("id") == "cw_confirm"
    items = st.ensure_cw(st.load_state(proj))["transcript"][st.STAGE_CW_CORE]
    assert items[2]["role"] == "user"
    assert items[2]["mode"] == "compose"
    assert items[3]["role"] == "agent"

    # 非 cw_submit 步骤调用返回 False
    assert director.cw_submit("不应接收", "discuss") is False

    # 确认推进到下一阶段，且 _cw_view 同步更新
    assert director.cw_confirm() is True
    assert director.step.get("id") == "finish_nav"
    expected_next = st.CW_STAGE_ORDER[st.CW_STAGE_ORDER.index(st.STAGE_CW_CORE) + 1]
    assert bridge._get_cw_stage_key() == expected_next
    assert bridge._cw_view == expected_next
