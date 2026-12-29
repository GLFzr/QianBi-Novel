# -*- coding: utf-8 -*-
"""0.21.0 D-7：本地一键离线门禁脚本（快速集；传 --full 加跑 40 支探针舰队）。

汇总离线全套门禁：
1. pytest tests/unit
2. 18 支 CI 根目录测试
3. scripts/check_docs.py
4. tests/probe_prompt_baseline.py
5. tests/probe_qml_compile.py
6. scripts/dep_graph.py (SCC == 0)

任一门禁非零即整体返回 1，并打印清晰汇总表。
"""
from __future__ import annotations

import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT_TESTS = [
    "tests/test_5ch_mock.py", "tests/test_audit_in_session.py",
    "tests/test_bench_queue.py", "tests/test_chapter_session.py",
    "tests/test_cisc_merge.py", "tests/test_offpeak_gate.py",
    "tests/test_phase_flags.py", "tests/test_planted_defects.py",
    "tests/test_prefix_lint.py", "tests/test_preset_v2.py",
    "tests/test_prompt_chapter_header.py", "tests/test_quality.py",
    "tests/test_review_v2.py", "tests/test_s4_static_freeze.py",
    "tests/test_scene_cards.py", "tests/test_span_edit.py",
    "tests/test_usage_reasoning.py", "tests/test_volume_session.py",
]


def _run(name: str, cmd: list[str], extra_env: dict = None, timeout: int = 300) -> int:
    env = dict(os.environ)
    env.setdefault("QT_QPA_PLATFORM", "offscreen")
    env.setdefault("PYTHONUTF8", "1")
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    if extra_env:
        env.update(extra_env)
    print(f"\n=== [{name}] {' '.join(cmd)} ===")
    proc = subprocess.run(cmd, cwd=ROOT, env=env, timeout=timeout)
    print(f"--- [{name}] rc={proc.returncode} ---")
    return proc.returncode


def main() -> int:
    py = sys.executable
    steps = [
        ("unit", [py, "-m", "pytest", "tests/unit", "-q", "--tb=short"]),
        ("root_tests", [py, "-m", "pytest", *ROOT_TESTS, "-q", "--tb=short"]),
        ("check_docs", [py, "scripts/check_docs.py"]),
        ("prompt_baseline", [py, "tests/probe_prompt_baseline.py"]),
        ("qml_compile", [py, "tests/probe_qml_compile.py"]),
        ("dep_graph", [py, "scripts/dep_graph.py"]),
    ]
    results = []
    for name, cmd in steps:
        rc = _run(name, cmd)
        results.append((name, rc))
    print("\n================ CI_LOCAL SUMMARY ================")
    failed = 0
    for name, rc in results:
        mark = "PASS" if rc == 0 else "FAIL"
        print(f"  {mark:4s}  {name:18s} rc={rc}")
        if rc != 0:
            failed += 1
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
