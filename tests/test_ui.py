# -*- coding: utf-8 -*-
"""界面层测试：单键选择、颜色开关、宽度降级。

不依赖真实终端：把 _UI 状态打开，再把 _read_key 换成「假按键」。
"""
import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("gbdl", ROOT / "gelbooru_tag_dl.py")
gb = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gb)


@pytest.fixture()
def keys_on(monkeypatch):
    gb._UI.update(tty=True, keys=True, color=False)
    yield
    gb._UI.update(tty=False, keys=False)


def _feed(monkeypatch, chars):
    it = iter(chars)
    monkeypatch.setattr(gb, "_read_key", lambda: next(it, None))


def test_单键直接选中(keys_on, monkeypatch):
    _feed(monkeypatch, ["3"])
    opts = [("第一项", "a"), ("第二项", "b"), ("第三项", "c")]
    assert gb.menu("选一个", opts) == "c"


def test_回车取默认值(keys_on, monkeypatch):
    _feed(monkeypatch, ["\n"])
    opts = [("第一项", "a"), ("第二项", "b")]
    assert gb.menu("选一个", opts, default="2") == "b"


def test_q退出_b返回(keys_on, monkeypatch):
    _feed(monkeypatch, ["q"])
    assert gb.menu("选一个", [("一项", "a")]) is gb.HOME
    _feed(monkeypatch, ["b"])
    assert gb.menu("选一个", [("一项", "a")]) is gb.BACK
    _feed(monkeypatch, ["b"])
    assert gb.menu("选一个", [("一项", "a")], allow_back=False) is gb.HOME


def test_按错键会重问(keys_on, monkeypatch):
    _feed(monkeypatch, ["9", "2"])
    opts = [("第一项", "a"), ("第二项", "b")]
    assert gb.menu("选一个", opts) == "b"


def test_读不到键就退回行模式(keys_on, monkeypatch):
    """输入法吞字符时不能把人卡死：应该回落到 input()。"""
    monkeypatch.setattr(gb, "_read_key", lambda: None)
    monkeypatch.setattr("builtins.input", lambda prompt="": "2")
    opts = [("第一项", "a"), ("第二项", "b")]
    assert gb.menu("选一个", opts) == "b"


def test_非终端不启用单键():
    gb._UI.update(tty=False, keys=True)
    # 没有终端时 _read_key 直接返回 None，菜单走 input()
    assert gb._read_key() is None


def test_颜色开关():
    gb._UI["color"] = True
    assert gb.c("失败", "err") == "\033[31m失败\033[0m"
    gb._UI["color"] = False
    assert gb.c("失败", "err") == "失败"
    assert gb.c("x", "不存在的角色") == "x"


# ── 设置里的两个开关 + 暂停可关 ──────────────────────────────
def test_暂停可以整体关掉(monkeypatch):
    gb._UI.update(tty=True, pause=False)
    monkeypatch.setattr("builtins.input",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("关掉暂停后不该再等输入")))
    gb.pause()          # 不该抛异常、也不该读输入


def test_设置在菜单里切换单键模式(monkeypatch):
    cfg = {"keys": False, "pause": True}
    gb._UI.update(tty=True, keys=False, pause=True)
    replies = iter(["keys", "back"])          # 先按「单键模式」，再返回
    monkeypatch.setattr(gb, "menu", lambda *a, **k: next(replies, "back"))
    monkeypatch.setattr(gb, "save_config", lambda c: None)
    monkeypatch.setattr(gb, "log", lambda *a, **k: None)   # 别往测试输出里刷
    gb.settings_menu(cfg)
    assert cfg["keys"] is True
    assert gb._UI["keys"] is True


def test_设置在菜单里关暂停提示(monkeypatch):
    cfg = {"keys": False, "pause": True}
    gb._UI.update(tty=True, keys=False, pause=True)
    replies = iter(["pause", "back"])
    monkeypatch.setattr(gb, "menu", lambda *a, **k: next(replies, "back"))
    monkeypatch.setattr(gb, "save_config", lambda c: None)
    monkeypatch.setattr(gb, "log", lambda *a, **k: None)
    gb.settings_menu(cfg)
    assert cfg["pause"] is False
    assert gb._UI["pause"] is False
