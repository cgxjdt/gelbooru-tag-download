# -*- coding: utf-8 -*-
"""纯函数与本地状态的单元测试。

原则：不联网、不碰用户目录、不依赖终端 —— CI 里要能稳定跑过。
主脚本是单文件，这里用 importlib 按路径加载。
"""
import importlib.util
import json
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("gbdl", ROOT / "gelbooru_tag_dl.py")
gb = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gb)


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    """每个用例都从干净状态开始。"""
    gb.set_blacklist([])
    gb._UI.update(tty=False, color=False, clear=False, verbose=False, keys=False)
    monkeypatch.setattr(gb, "_TERM_COLS", [0.0, 40])
    yield


# ── 文件名 ──────────────────────────────────────────────────
def test_safe_name_替换非法字符():
    assert gb.safe_name("a/b c") == "a_b_c"
    assert gb.safe_name("dressed_shadow_(meme)") == "dressed_shadow_(meme)"
    assert gb.safe_name("  .x.  ") == "x"
    assert gb.safe_name("") == "unknown"
    assert len(gb.safe_name("x" * 200)) == 80


def test_id_of_三种命名都能认():
    assert gb.id_of("14833493.jpg") == 14833493
    assert gb.id_of("14833493_a1b2c3.jpg") == 14833493
    assert gb.id_of("spy_x_family_14833493.jpg") == 14833493
    assert gb.id_of("not_an_id.jpg") is None
    assert gb.id_of("14833493.jpg.part") is None


def test_human_单位换算():
    assert gb.human(500) == "500B"
    assert gb.human(1024) == "1.0KB"
    assert gb.human(1024 ** 3) == "1.0GB"


# ── 查询与黑名单 ────────────────────────────────────────────
def test_build_query_组合条件():
    gb.set_blacklist([])
    assert gb.build_query("blue_archive") == "blue_archive"
    assert gb.build_query("x", 10) == "x score:>=10"
    assert gb.build_query("x", None, ["general"]) == "x rating:general"
    assert gb.build_query("x", None, ["general", "safe"]) == "x {rating:general ~ rating:safe}"
    assert gb.build_query("x", None, None, ["-yaoi"]) == "x -yaoi"
    assert gb.build_query("x", media="animated") == "x animated"
    assert gb.build_query("x", media="image") == "x -animated"


def test_黑名单规范化与剥离():
    gb.set_blacklist([" -Futa ", "futa", " Yaoi "])
    assert gb.blacklist_terms() == ["-futa", "-yaoi"]
    q = gb.build_query("x")
    assert q == "x -futa -yaoi"
    assert gb.strip_blacklist(q) == "x"
    assert gb.strip_blacklist("x -futa") == "x"
    # 剥掉再补回去，语义要一致
    assert gb.merge_blacklist(gb.strip_blacklist(q)) == q


def test_strip_blacklist_保留用户自己的排除项():
    gb.set_blacklist(["futa"])
    assert gb.strip_blacklist("x -yaoi -futa") == "x -yaoi"


# ── 短码与校验点 ────────────────────────────────────────────
def test_make_checkpoints_首尾加中间():
    ids = list(range(1, 101))
    cps = gb.make_checkpoints(ids, k=5)
    assert len(cps) == 5
    assert cps[0] == 1 and cps[-1] == 100
    assert cps == sorted(cps)
    assert gb.make_checkpoints([]) == []
    assert gb.make_checkpoints([7]) == [7]


def test_code_letter_两档与三档():
    assert gb.code_letter(1) == "a"
    assert gb.code_letter(5000) == "a"
    assert gb.code_letter(5001) == "A"
    assert gb.code_letter(40000, three_tier=True) == "c"
    assert gb.code_letter(1000, three_tier=True) == "a"


def test_parse_codes_单号区间全选():
    codes = ["a1", "a2", "a3", "A1"]
    assert gb.parse_codes("a1", codes) == ([0], True)
    assert gb.parse_codes("a1 a3", codes) == ([0, 2], True)
    assert gb.parse_codes("a1-a3", codes) == ([0, 1, 2], True)
    assert gb.parse_codes("a1，A1", codes) == ([0, 3], True)   # 中文逗号也认
    assert gb.parse_codes("all", codes) == ([0, 1, 2, 3], True)


# ── 下载内容判别 ────────────────────────────────────────────
def test_looks_like_text_识别网页与图片():
    assert gb._looks_like_text(b"<!DOCTYPE html><html>") is True
    assert gb._looks_like_text(b'{"error":"blocked"}') is True
    assert gb._looks_like_text(b"\xff\xd8\xff\xe0\x00\x10JFIF") is False
    assert gb._looks_like_text(b"\x89PNG\r\n\x1a\n") is False
    assert gb._looks_like_text(b"PK\x03\x04zip") is False
    assert gb._looks_like_text(b"") is False


# ── 进度条 ──────────────────────────────────────────────────
def test_bar_长度与填充():
    b = gb._bar(0.5, 10)
    assert len(b) == 12 and b.startswith("[") and b.endswith("]")
    assert b.count("#") == 5
    assert gb._bar(0.0, 8).count("#") == 0
    assert gb._bar(1.0, 8).count("#") == 8
    assert gb._bar(2.0, 8).count("#") == 8      # 超界夹住


@pytest.mark.parametrize("width", [21, 24, 30, 34, 40, 45, 50, 56, 58, 60, 80, 120])
def test_progress_text_不超宽(width):
    """任意屏宽下，进度行都不能超过「列宽-1」，否则终端会折行、
    折行后 \\r 只回退一行，屏幕就一行行往上堆。"""
    for done, total, nbytes, el in (
        (1, 50, 9_000, 3),
        (142, 21876, 12_300_000, 3600),
        (7000, 21876, 900_000_000, 7200),
        (29, 30, 20_000_000, 29),
    ):
        t = gb.progress_text(done, total, nbytes, el, cols=width)
        assert gb.disp_width(t) <= width - 1, (width, t)


def test_progress_text_没有总数也能显示():
    t = gb.progress_text(9, None, 5_000_000, 120, cols=60)
    assert "9/?" in t and gb.disp_width(t) <= 59


def test_dur_刻度():
    assert gb._dur(3) == "3秒"
    assert gb._dur(90) == "1分"
    assert gb._dur(3700) == "1时1分"
    assert gb._dur(200000) == "2天7时"


# ── 清单与断点 ──────────────────────────────────────────────
def test_manifest_保存读取与备份(tmp_path, monkeypatch):
    monkeypatch.setattr(gb, "_BACKUP_ROOT", str(tmp_path / "bk"))
    tag = tmp_path / "lib" / "demo_tag"
    tag.mkdir(parents=True)
    m = {"tag": "demo_tag", "query": "demo_tag", "ids": [3, 1, 2],
         "count": 3, "complete": True}
    gb.save_manifest(tag, m)

    raw = json.loads((tag / "tag_manifest.json").read_text(encoding="utf-8"))
    assert raw["ids"] == [3, 1, 2] and raw["count"] == 3
    assert "_ids_set" not in raw          # 运行时索引不能落盘

    back = gb.load_manifest(tag, "demo_tag")
    assert back and back["ids"] == [3, 1, 2]
    # 查询条件不一致 → 清单作废
    assert gb.load_manifest(tag, "other_query") is None
    # 备份存在且只有一份（内容没变不重复存）
    bdir = Path(gb.backup_dir_for(tag))
    assert len(list(bdir.glob("*.json"))) == 1


def test_manifest_备份只留两份(tmp_path, monkeypatch):
    monkeypatch.setattr(gb, "_BACKUP_ROOT", str(tmp_path / "bk"))
    tag = tmp_path / "lib" / "t"
    tag.mkdir(parents=True)
    for i in range(5):
        gb.save_manifest(tag, {"tag": "t", "query": "t",
                               "ids": list(range(i + 1)), "count": i + 1})
        time.sleep(0.01)
    bdir = Path(gb.backup_dir_for(tag))
    assert len(list(bdir.glob("*.json"))) <= gb.BACKUP_KEEP


def test_load_state_忽略黑名单差异(tmp_path):
    gb.set_blacklist(["futa"])
    sf = tmp_path / ".dl_state.json"
    gb._save(sf, 12345, [1, 2, 3], "x -futa", [7])
    cursor, failed = gb.load_state(sf, "x")          # 不带黑名单也要能匹配
    assert cursor == 12345 and failed == [7]
    # 换了别的过滤条件 → 断点作废
    assert gb.load_state(sf, "x score:>=10") == (None, [])


# ── 参数校验 ────────────────────────────────────────────────
def test_未知速度档要报错():
    with pytest.raises(SystemExit):
        gb.Fetcher("k", "1", speed="fast")     # 曾经是个"假档位"


def test_空凭据不带参数():
    f = gb.Fetcher("", "", speed="safe")
    assert f.base_params == {}
    f.close()
