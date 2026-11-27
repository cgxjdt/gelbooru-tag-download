# -*- coding: utf-8 -*-
"""下载与断点续传测试。

部分用例用本地 HTTP 服务器（只监听 127.0.0.1），CI 里也能跑；
不访问外网、不读用户数据。
"""
import importlib.util
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("gbdl", ROOT / "gelbooru_tag_dl.py")
gb = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gb)

BODY = bytes(range(256)) * 800          # 204,800 字节


class _Handler(BaseHTTPRequestHandler):
    """支持 Range；路径里带 no-range 的故意忽略 Range（模拟不支持的服务器）。"""

    def do_GET(self):
        rng = self.headers.get("Range")
        if rng and rng.startswith("bytes=") and "no-range" not in self.path:
            start = int(rng.split("=", 1)[1].split("-")[0])
            body = BODY[start:]
            self.send_response(206)
            self.send_header("Content-Range",
                             "bytes %d-%d/%d" % (start, len(BODY) - 1, len(BODY)))
        else:
            body = BODY
            self.send_response(200)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


@pytest.fixture()
def server():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    yield "http://127.0.0.1:%d" % srv.server_address[1]
    srv.shutdown()
    srv.server_close()


def _new_tag_dir(tmp_path, name="tag"):
    d = tmp_path / name
    d.mkdir(parents=True, exist_ok=True)
    gb._DIR_ID_CACHE.clear()
    return d


def test_全新下载(tmp_path, server):
    out = _new_tag_dir(tmp_path)
    f = gb.Fetcher("", "", speed="fast4")
    try:
        res, nb = gb.download_one(
            f, {"id": 1, "file_url": server + "/a.jpg", "tags": ""}, out)
    finally:
        f.close()
    assert res == "ok" and nb == len(BODY)
    assert (out / "1.jpg").read_bytes() == BODY
    assert not (out / "1.jpg.part").exists()


def test_断点续传从一半接着下(tmp_path, server):
    out = _new_tag_dir(tmp_path)
    (out / "2.jpg.part").write_bytes(BODY[:50000])       # 上次下到 5 万字节
    f = gb.Fetcher("", "", speed="fast4")
    try:
        res, nb = gb.download_one(
            f, {"id": 2, "file_url": server + "/b.jpg", "tags": ""}, out)
    finally:
        f.close()
    assert res == "ok"
    assert nb == len(BODY) - 50000                        # 只传了剩下的部分
    assert (out / "2.jpg").read_bytes() == BODY           # 内容完整
    assert not (out / "2.jpg.part").exists()


def test_服务器不支持Range时从头写(tmp_path, server):
    out = _new_tag_dir(tmp_path)
    (out / "3.jpg.part").write_bytes(BODY[:50000])
    f = gb.Fetcher("", "", speed="fast4")
    try:
        res, nb = gb.download_one(
            f, {"id": 3, "file_url": server + "/no-range.jpg", "tags": ""}, out)
    finally:
        f.close()
    assert res == "ok" and nb == len(BODY)                # 整份重下
    assert (out / "3.jpg").read_bytes() == BODY


def test_网络中断保留part(tmp_path, monkeypatch):
    out = _new_tag_dir(tmp_path)
    (out / "4.jpg.part").write_bytes(b"\xff\xd8\xff\xe0" + b"x" * 20000)

    class Boom:
        def get_raw(self, url, stream=False, headers=None):
            raise ConnectionError("网断了")

    res, nb = gb.download_one(Boom(), {"id": 4, "file_url": "http://x/4.jpg"}, out)
    assert res == "fail" and nb == 0
    assert (out / "4.jpg.part").exists()                   # 断点必须留着


def test_返回网页时判失败但保留part(tmp_path):
    out = _new_tag_dir(tmp_path)
    (out / "5.jpg.part").write_bytes(b"\x00" * 5000)

    class Resp:
        status_code = 200
        headers = {"content-type": "text/html; charset=utf-8"}

        def close(self):
            pass

        def iter_content(self, n):
            yield b"<!DOCTYPE html><html>blocked</html>"

    class Fake:
        def get_raw(self, url, stream=False, headers=None):
            return Resp()

    res, _ = gb.download_one(Fake(), {"id": 5, "file_url": "http://x/5.jpg"}, out)
    assert res == "fail"
    # 被临时拦截（返回网页）不该把已有的断点删掉 —— 下次照样能接着下；
    # 如果 .part 本身就是网页，会在下次续传时被头部检查拦下来
    assert (out / "5.jpg.part").exists()


def test_清单已有ID则跳过不联网(tmp_path):
    out = _new_tag_dir(tmp_path)
    (out / "6.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"y" * 2000)

    class Never:
        def get_raw(self, *a, **k):
            raise AssertionError("不该发起请求")

    res, _ = gb.download_one(Never(), {"id": 6, "file_url": "http://x/6.jpg"}, out)
    assert res == "skip"
