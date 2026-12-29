# -*- coding: utf-8 -*-
"""0.21.0 D-5：版本一致性守卫（__init__.py / CHANGELOG.md / latest.json schema）。"""
import json
import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _ver_tuple(v: str) -> tuple:
    return tuple(int(x) for x in re.findall(r"\d+", v)[:3])


def test_init_version_matches_changelog_top():
    from app import __version__
    ch = open(os.path.join(ROOT, "CHANGELOG.md"), encoding="utf-8").read()
    m = re.search(r"^#{1,2}\s+\[?v?(\d+\.\d+\.\d+)\]?", ch, re.M)
    assert m, "CHANGELOG.md 缺少版本标题"
    assert m.group(1) == __version__, (
        f"版本漂移：app.__version__={__version__} vs CHANGELOG 顶节={m.group(1)}")


def test_latest_json_valid_and_not_ahead():
    from app import __version__
    data = json.load(open(os.path.join(ROOT, "latest.json"), encoding="utf-8"))
    assert data.get("version") and data.get("sig") and data.get("url")
    assert _ver_tuple(data["version"]) <= _ver_tuple(__version__), (
        f"latest.json 版本 {data['version']} 超前源码版本 {__version__}")
