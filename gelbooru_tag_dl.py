#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Gelbooru 标签下载器  v3  ·  安全优先版
==================================================
按任意 tag 建文件夹，图片 + 视频混装，速率调到极保守。

【最省事用法 —— 不带任何参数，进向导】
    python gelbooru_tag_dl.py

【命令行用法】
    python gelbooru_tag_dl.py -t asanagi
    python gelbooru_tag_dl.py -t kantoku -t yoneyama_mai
    python gelbooru_tag_dl.py -f tags.txt
    python gelbooru_tag_dl.py -t asanagi --dry-run      # 先看数量

默认行为（都为你调好了，一般不用改）：
  · 保存到 /storage/emulated/0/Gelbooru/<tag名>/
  · 图片和视频混装在同一文件夹
  · 极保守速率（约 3 秒 1 次请求），几乎不会被封号
  · 中断后重跑自动跳过已下载的文件
"""

import argparse
import atexit
import hashlib
import json
import os
import random
import re
import shutil
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import urlparse

try:
    import fcntl                      # 进程锁，Linux 都有
except ImportError:
    fcntl = None                      # 极少数环境没有，锁就自动失效

try:
    import requests
except ImportError:
    sys.exit("缺少依赖，请先执行： pip install requests")

API_URL = "https://gelbooru.com/index.php"
CONFIG_FILE = Path.home() / ".gelbooru_dl.json"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
PAGE_SIZE = 100
SKIP_LOG_MAX = 12        # 跳过原因最多打印几行，超了就汇总

IMG_EXT = {".jpg", ".jpeg", ".png", ".bmp", ".webp", ".avif"}
VID_EXT = {".webm", ".mp4", ".gif", ".apng", ".zip", ".avi", ".mov",
           ".mkv", ".m4v", ".mpg", ".mpeg"}
ALL_EXT = IMG_EXT | VID_EXT

# 速率档位：safe 是给"绝对不想被封号"的人用的
# 延迟越小越快。名字直接带上速率，选的时候一眼能看懂。
# 你的 API 限额是 10 次/秒，连最快档也只用到 4/10。
SPEED = {
    "safe":   {"delay": 3.0,  "jitter": 0.35, "rest_every": 20,  "rest": (15, 45),
               "label": "安全  约 3 秒 1 个"},
    "normal": {"delay": 1.0,  "jitter": 0.30, "rest_every": 50,  "rest": (5, 15),
               "label": "普通  约 1 秒 1 个"},
    "fast2":  {"delay": 0.5,  "jitter": 0.20, "rest_every": 100, "rest": (3, 8),
               "label": "快    约 2 个每秒"},
    "fast3":  {"delay": 0.33, "jitter": 0.15, "rest_every": 150, "rest": (3, 8),
               "label": "很快  约 3 个每秒"},
    "fast4":  {"delay": 0.25, "jitter": 0.12, "rest_every": 200, "rest": (3, 8),
               "label": "最快  约 4 个每秒（容易触发限流）"},
}
# 触发限流时自动降一档（从快往安全退）
SPEED_LADDER = ["fast4", "fast3", "fast2", "normal", "safe"]

# 安卓上这些字符不能做文件夹名
BAD_CHARS = '<>:"/\\|?*'


# --------------------------------------------------------------------------- #
def log(msg=""):
    print(msg, flush=True)


def safe_name(s, maxlen=80):
    """tag -> 合法的文件夹名。"""
    out = "".join("_" if c in BAD_CHARS or c.isspace() else c for c in s)
    out = "".join(c for c in out if c.isalnum() or c in "-_.()[]{}~!@#$%^&+='")
    out = out.strip(" ._")
    return (out[:maxlen] or "unknown")


def human(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1024
    return f"{n:.1f}GB"


def is_animated(post, url):
    ext = os.path.splitext(urlparse(url).path)[1].lower()
    if ext in VID_EXT:
        return True
    if ext in IMG_EXT:
        return False
    tags = set(post.get("tags", "").split())
    return bool(tags & {"animated", "animated_gif", "webm", "ugoira", "video", "apng"})


def default_out_dir():
    """Termux 上自动指向手机的共享存储根目录。"""
    shared = Path.home() / "storage" / "shared"
    if shared.is_dir():
        return str(shared / "Gelbooru")
    return str(Path.cwd() / "Gelbooru")


# --------------------------------------------------------------------------- #
def load_config():
    if CONFIG_FILE.exists():
        try:
            c = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            # 配置被写坏了（比如变成 [1,2,3] 这种列表）后面 cfg.get() 直接崩，
            # 而且报错看不懂。不是字典就当没配过。
            if isinstance(c, dict):
                return c
        except Exception:
            pass
    return {}


def _lock_path(out_dir=None):
    """锁文件放家目录，不放 SD 卡。

    /storage/emulated/0 是 FUSE 文件系统，flock 在上面可能不生效。
    家目录是真 ext4，锁一定可靠。名字里带 out_dir 的指纹，
    换目录跑不会互相挡。
    """
    key = ""
    if out_dir:
        try:
            key = hashlib.md5(str(out_dir).encode("utf-8")).hexdigest()[:8]
        except Exception:
            key = ""
    return Path.home() / (".gbdl_%s.lock" % key if key else ".gbdl.lock")


_LOCK_FH = None        # 持有锁的文件句柄，进程活着它就活着


def release_lock():
    """放锁。正常退出调一下；被强杀时内核自动放，不用清残留。"""
    global _LOCK_FH
    if _LOCK_FH is None:
        return
    try:
        import fcntl as _f
        _f.flock(_LOCK_FH.fileno(), _f.LOCK_UN)
    except Exception:
        pass
    try:
        _LOCK_FH.close()
    except Exception:
        pass
    _LOCK_FH = None


# 正常退出时主动放锁（被强杀时内核也会放，这里只是让路径明确）
atexit.register(release_lock)


def acquire_lock_or_die(out_dir=None, why="下载"):
    """只允许一个 gbdl 在跑下载/导出/改名。

    为什么必须锁：清单是整文件覆盖写。两个进程同时下同一个标签，
    后写的会吃掉先写的，丢掉的 ID 清单里没记录 ——
    以后补新、补漏都认为「下过了」，那张图就永远补不回来。

    用 flock 而不是 pid 文件：进程被强杀/软件关掉时，
    flock 由内核自动释放，不会留下「假装在跑」的残留。

    返回 True 拿到了；False 表示用户选择退出。
    """
    global _LOCK_FH
    if _LOCK_FH is not None:
        return True                       # 本次进程已经锁过（嵌套调用）
    if fcntl is None:
        return True                       # 环境不支持就跳过，不拦你

    p = _lock_path(out_dir)
    try:
        fh = open(p, "a+")
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (BlockingIOError, OSError):
        try:
            fh.close()
        except Exception:
            pass
        info = ""
        try:
            info = p.read_text(encoding="utf-8").strip()
        except Exception:
            pass
        log("")
        for _l in wrap_disp("⚠ 已经有一个 gbdl 在跑了%s"
                            % (("（%s）" % info) if info else "")):
            log(_l)
        for _l in wrap_disp("两个同时跑会互相覆盖清单，丢掉的 ID 以后补不回来。"):
            log(_l)
        c = menu("怎么办？", [("退出（推荐）", "quit"),
                              ("不管，强行继续（后果自负）", "force")],
                 default="1", allow_back=True)
        if c == "force":
            return True
        return False
    except Exception:
        return True                       # 锁本身出问题也别拦着干活

    try:
        fh.seek(0)
        fh.truncate()
        fh.write("PID %d，%s 启动" % (os.getpid(),
                                      time.strftime("%H:%M")))
        fh.flush()
    except Exception:
        pass
    _LOCK_FH = fh
    return True


def save_config(cfg):
    try:
        CONFIG_FILE.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            CONFIG_FILE.chmod(0o600)
        except Exception:
            pass
    except Exception as e:
        log(f"[警告] 配置保存失败：{e}")


# --------------------------------------------------------------------------- #
class FetchGiveUp(Exception):
    """单个 URL 重试到上限仍然失败。抛出去让上层记一笔继续跑。"""


def _looks_like_auth_error(r):
    """403 到底是「凭据不对」还是「被限流/被 CF 拦」。

    同一个 403 之前有两种相反处理：get() 当限流无限重试，
    wait_for_network() 当 Key 错直接退出。这里统一按响应体判别。
    """
    try:
        body = (r.text or "")[:4000].lower()
    except Exception:
        return False
    for k in ("api key", "api_key", "user id", "user_id",
              "unauthorized", "authentication", "invalid key"):
        if k in body:
            return True
    return False


def _looks_like_text(head):
    """下载到的头几个字节像不像 HTML/JSON 错误页。

    CDN 偶尔回 200 + 一页 HTML，旧逻辑只看「≥1024 字节」就当成图片入账，
    清单记下这个 ID 后再也不会重下 —— 一张永久黑洞。
    """
    if not head:
        return False
    h = head[:64].lstrip()
    if h[:1] in (b"<", b"{"):
        return True
    sample = head[:32]
    printable = sum(1 for b in sample if 32 <= b < 127 or b in (9, 10, 13))
    return printable / max(1, len(sample)) > 0.9


class Fetcher:
    """自适应降速 + 定期休息。宁可慢，绝不冒险。

    断网策略：无限耐心重试。退避从 10 秒起步，逐次翻倍，
    最长单次等待 600 秒（10 分钟）。网络一恢复就自动接着跑。

    并发（--workers > 1）：多线程共用同一个节奏锁，请求间隔按**整体**算，
    不会因为线程变多而变密。
    """

    MAX_TRIES = 20                    # 单个 URL 连续失败上限

    def __init__(self, api_key, user_id, speed="safe", proxy=None, timeout=60,
                 max_delay=30.0, net_wait_cap=600):
        if speed not in SPEED:
            raise SystemExit("未知速度档 %r，可选：%s"
                             % (speed, " / ".join(SPEED)))
        # 凭据为空就干脆别带这两个参数。
        # 之前不管有没有配置都塞进去，没配就变成 api_key=&user_id= —— 服务器
        # 把空值当成「提供了但无效」，直接 401，连匿名请求都发不出去。
        # 不带参数时至少还能走匿名（站点允许的话），跟 curl 的行为一致。
        self.base_params = {}
        if api_key and user_id:
            self.base_params = {"api_key": api_key, "user_id": user_id}
        self.speed_name = speed
        self.cfg = SPEED[speed]
        self.downgrades = 0                  # 被限流后降过几档
        self.delay = self.cfg["delay"]       # 会被限流时永久调大
        self.max_delay = max_delay
        self.timeout = timeout
        self.net_wait_cap = net_wait_cap
        self.proxy = proxy
        self.session = self._new_session()
        self.limited = 0
        self.net_drops = 0
        self.cool_until = 0.0
        self.reqs = 0
        self.bytes_got = 0
        self.start = time.time()
        self.base_delay = self.cfg["delay"]   # 降速后的回归基准
        self._pace = threading.Lock()         # 全局节奏锁
        self._stat = threading.Lock()         # 计数器锁
        self._tls = threading.local()         # 每线程一个 Session
        self._ok_streak = 0

    def _new_session(self):
        s = requests.Session()
        s.headers.update({"User-Agent": UA, "Referer": "https://gelbooru.com/"})
        if self.proxy:
            s.proxies.update({"http": self.proxy, "https": self.proxy})
        return s

    def _session(self):
        """当前线程的 Session —— requests.Session 不是线程安全的。"""
        s = getattr(self._tls, "session", None)
        if s is None:
            if threading.current_thread() is threading.main_thread():
                s = self.session
            else:
                s = self._new_session()
            self._tls.session = s
        return s

    def _wait(self):
        with self._pace:
            wait = max(0.0, self.cool_until - time.time())
            base = self.delay * (1 + random.uniform(-1, 1) * self.cfg["jitter"])
            wait += max(0.05, base)
            if wait > 0:
                time.sleep(wait)
            with self._stat:
                self.reqs += 1
                reqs = self.reqs
            # 定期长休息，模拟人的节奏
            if self.cfg["rest_every"] and reqs % self.cfg["rest_every"] == 0:
                lo, hi = self.cfg["rest"]
                nap = random.uniform(lo, hi)
                log(f"    ☕ 已请求 {reqs} 次，休息 {nap:.0f} 秒（正常现象，防封号设计）")
                time.sleep(nap)

    def _net_backoff(self, tries, err=""):
        """网络断了：耐心等待，翻倍退避，最长 net_wait_cap 秒。永不放弃。"""
        self.net_drops += 1
        wait = min(self.net_wait_cap, 10 * (2 ** min(tries - 1, 6)))
        wait += random.uniform(0, min(30, wait * 0.2))
        mm = f"{wait/60:.1f}分" if wait >= 90 else f"{wait:.0f}秒"
        msg = (f"    ⚠ 网络不通（{err}）。等 {mm} 再试 —— 第 {tries} 次"
               f"（累计断线 {self.net_drops} 次）")
        if tries == 1:
            msg += "\n      如果是 VPN 掉了，去把它重新连上，脚本会自动继续。"
        log(msg)
        time.sleep(wait)

    _AUTH_MSG = ("\n✗ API 返回 {code} —— API Key 或 User ID 不对。\n"
                 "  User ID 必须是纯数字，不是用户名。\n"
                 "  想重新填？执行：rm ~/.gelbooru_dl.json 然后重跑。")

    def get(self, url, params=None, stream=False, headers=None):
        """走 API：带上 api_key / user_id。"""
        p = dict(self.base_params)
        if params:
            p.update(params)
        return self._fetch(url, p, stream, headers=headers)

    def get_raw(self, url, stream=False, headers=None):
        """走 CDN 直链：**不带**凭据。

        图片主机不认 api_key，带上只会让凭据出现在图片服务器的日志
        （以及代理/VPN 的日志）里，白白扩大暴露面。
        """
        return self._fetch(url, {}, stream, headers=headers)

    def _on_success(self):
        with self._stat:
            self._ok_streak += 1
            streak = self._ok_streak
        # 连续顺利 20 次，把之前被限流抬高的间隔往回松一格
        if streak % 20 == 0 and self.delay > self.base_delay:
            self.delay = max(self.base_delay, self.delay * 0.85)

    def _on_limited(self, code, tries):
        with self._stat:
            self.limited += 1
            self.delay = min(self.max_delay, self.delay * 2)
            wait = min(300, (2 ** tries) * (1 + random.random()))
            self.cool_until = time.time() + wait
            extra = ""
            if self.speed_name in SPEED_LADDER:
                i = SPEED_LADDER.index(self.speed_name)
                if i + 1 < len(SPEED_LADDER):
                    nxt = SPEED_LADDER[i + 1]
                    self.speed_name = nxt
                    self.cfg = SPEED[nxt]
                    self.delay = self.cfg["delay"]
                    self.base_delay = self.delay
                    self.downgrades += 1
                    extra = (f"，速度降到「{self.cfg['label']}」"
                             f"（第 {self.downgrades} 次降档）")
            log(f"    ⚠ HTTP {code} 被限流。自动降速到 {self.delay:.1f}s，"
                f"冷却 {wait:.0f}s（累计 {self.limited} 次）{extra}")

    def _fetch(self, url, params, stream, headers=None):
        tries = 0
        while True:
            self._wait()
            tries += 1
            try:
                r = self._session().get(url, params=params, headers=headers,
                                        timeout=self.timeout, stream=stream)
            except requests.RequestException as e:
                if tries >= self.MAX_TRIES:
                    raise FetchGiveUp("%s 连续 %d 次连不上"
                                      % (type(e).__name__, tries))
                self._net_backoff(tries, type(e).__name__)
                continue

            if r.status_code in (200, 206):
                self._on_success()
                return r

            if r.status_code in (400, 401) or (
                    r.status_code == 403 and _looks_like_auth_error(r)):
                raise SystemExit(self._AUTH_MSG.format(code=r.status_code))

            if r.status_code in (403, 429) or 500 <= r.status_code < 600:
                if tries >= self.MAX_TRIES:
                    raise FetchGiveUp("HTTP %d 连续 %d 次"
                                      % (r.status_code, tries))
                self._on_limited(r.status_code, tries)
                continue

            r.raise_for_status()
            return r

    def wait_for_network(self, rounds=2):
        """开跑前先探一下网络（同时验证 API Key 对不对）。

        rounds: 试几轮，每轮间隔 20 秒。
        返回 True  = 通了
        返回 False = 网络不通（该问用户是不是要配代理了）
        抛 SystemExit = API Key 填错了，这个必须立刻告诉用户，不能傻等
        """
        params = dict(self.base_params)
        params.update({"page": "dapi", "s": "post", "q": "index",
                       "json": "1", "limit": 1, "tags": "1girl"})
        for i in range(rounds):
            try:
                r = self.session.get(API_URL, params=params, timeout=self.timeout)
                if r.status_code == 200:
                    return True
                if r.status_code in (400, 401) or (
                        r.status_code == 403 and _looks_like_auth_error(r)):
                    raise SystemExit(self._AUTH_MSG.format(code=r.status_code))
                log(f"    ⚠ 服务器返回 {r.status_code}，等 20 秒再试…")
            except requests.RequestException as e:
                if i == 0:
                    log(f"    ⚠ 连不上 Gelbooru（{type(e).__name__}）")
                    log("      检查下：① VPN 开了吗 ② 节点能用吗")
                    # 没配凭据时别只让人查网络 —— 站点现在多数要登录，
                    # 空凭据同样会失败，得把这条路也点出来
                    if not self.base_params:
                        log("      ③ 还没填 API Key？现在站点多半要求登录，")
                        log("         去 设置 → 账号 填上再来")
                else:
                    log("    ⚠ 还是连不上，再等 20 秒…")
            if i < rounds - 1:
                time.sleep(20)
        return False

    def wait_forever(self):
        """正式开跑前的等待：网络不通就一直等（VPN 掉了也能自愈）。

        但如果是 API Key 错了，立刻退出，绝不干等。
        """
        n = 0
        while not self.wait_for_network(rounds=1):
            n += 1
            wait = min(600, 60 * n)
            log(f"    ⌛ 网络还没通，{wait//60} 分钟后再试（第 {n} 轮）")
            log("      如果是 VPN 掉了，连上就行，脚本会自己继续，不用重跑。")
            time.sleep(wait)

    def fetch_posts(self, tags, pid=0):
        params = {"page": "dapi", "s": "post", "q": "index", "json": "1",
                  "limit": PAGE_SIZE, "pid": pid, "tags": tags}
        r = self.get(API_URL, params=params)
        try:
            data = r.json()
        except ValueError:
            log("    ⚠ 返回的不是 JSON（可能被拦截），跳过本页")
            return []
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            posts = data.get("post")
            if posts is None:
                return [data] if "id" in data else []
            if isinstance(posts, dict):
                return [posts]
            if isinstance(posts, list):
                return posts
        return []

    def total_count(self, tags):
        params = {"page": "dapi", "s": "post", "q": "index", "json": "1",
                  "limit": 1, "pid": 0, "tags": tags}
        try:
            r = self.get(API_URL, params=params)
            data = r.json()
            if isinstance(data, dict) and "@attributes" in data:
                return int(data["@attributes"].get("count", -1))
        except Exception:
            pass
        return -1

    def close(self):
        try:
            self.session.close()
        except Exception:
            pass
        s = getattr(self._tls, "session", None)
        if s is not None and s is not self.session:
            try:
                s.close()
            except Exception:
                pass


# --------------------------------------------------------------------------- #
# ── 全局标签黑名单 ────────────────────────────────────────
# 存配置文件，任何标签下载时都自动跳过。
# 关键：必须在【所有】查询里统一生效（下载、补漏、补新、核对、抽样）。
# 只在下载时生效会让补漏认为「站点有 22132，你只有 21000」→
# 永远差那 N 张、待办永久挂着，而实际只是被黑名单过滤了。
_BLACKLIST = []


def set_blacklist(tags):
    """设置全局黑名单（main 启动时调一次）。"""
    global _BLACKLIST
    _BLACKLIST = norm_blacklist(tags)


def norm_blacklist(tags):
    """规范化：去掉负号/空格/空项，转小写，去重保序。

    用户可能填 "-futa" 或 "Futa" 或 " futa ， xxx "，都能收。
    """
    out, seen = [], set()
    for t in (tags or []):
        t = str(t).strip().lstrip("-").strip().lower()
        if t and t not in seen:
            seen.add(t)
            out.append(t)
    return out


def blacklist_terms():
    """黑名单转成查询用的 -tag 列表。"""
    return [f"-{t}" for t in _BLACKLIST]


def build_query(tag, min_score=None, ratings=None, extra=None, media="all"):
    parts = [tag]
    if media == "animated":
        parts.append("animated")
    elif media == "image":
        parts.append("-animated")
    if ratings:
        if len(ratings) == 1:
            parts.append(f"rating:{ratings[0]}")
        else:
            # 官方文档的 OR 写法是 {a ~ b ~ c}，波浪号两边带空格
            parts.append("{" + " ~ ".join(f"rating:{r}" for r in ratings) + "}")
    if min_score is not None:
        parts.append(f"score:>={min_score}")
    if extra:
        parts.extend(extra)
    # 全局黑名单放最后，且去重（临时排除里填了同一个就不重复加）
    for t in blacklist_terms():
        if t not in parts:
            parts.append(t)
    return " ".join(parts)


def target_url(post):
    return post.get("file_url") or post.get("sample_url") or ""


def file_path_for(post, out_dir):
    pid = post.get("id")
    url = target_url(post)
    ext = os.path.splitext(urlparse(url).path)[1].lower()
    if ext not in ALL_EXT:
        ext = ".jpg"
    # 就用纯 ID 命名：看到喜欢的图，直接拿文件名去 G 站
    # gelbooru.com/index.php?page=post&s=view&id=<ID> 看标签找类似的
    return out_dir / f"{pid}{ext}"


def _content_range_total(v):
    """从 "bytes 100-199/1000" 里取**总长度**；拿不到（"*"）返回 None。"""
    try:
        total = str(v).rsplit("/", 1)[1].strip()
        return int(total) if total.isdigit() else None
    except Exception:
        return None


def _head_of(path, n=64):
    """读文件开头几个字节 —— 续传时要拿已有内容做"是不是网页"的判定。"""
    try:
        with open(path, "rb") as f:
            return f.read(n)
    except OSError:
        return b""


def download_one(fetcher, post, out_dir, min_bytes=1024, allow_resume=True):
    """下载一个文件；支持从 .part 续传。

    续传流程：
      1. 有 .part 且非空 → 发 `Range: bytes=<已有字节>-`
      2. 服务器回 206 → 追加写（真续传）
      3. 服务器回 200 → 说明不支持 Range，只能从头写（清空重来）
      4. 回 416 → .part 比远端文件还大（文件换了/损坏），丢掉重下一次
    网络中断时**保留** .part，下次接着下 —— 这正是省流量的地方。
    """
    pid = post.get("id")
    url = target_url(post)
    if not url:
        return "fail", 0
    dest = file_path_for(post, out_dir)
    if dest.exists() and dest.stat().st_size >= min_bytes:
        return "skip", 0
    # 同一个 ID 可能被下成不同扩展名（file_url 和 sample_url 后缀不一样），
    # 只查 dest.exists() 会存出两份同 ID 的文件。
    if _exists_any(out_dir, pid):
        return "skip", 0
    tmp = dest.with_suffix(dest.suffix + ".part")
    try:
        # 目录被文件管理器删掉、或 SD 卡重挂之后，单独补建一下，
        # 不然接下来的每一张都会 FileNotFoundError（旧版就是这么整批失败的）
        Path(out_dir).mkdir(parents=True, exist_ok=True)
    except Exception:
        pass

    have = 0
    if allow_resume:
        try:
            if tmp.exists():
                have = tmp.stat().st_size
        except OSError:
            have = 0
    headers = {"Range": "bytes=%d-" % have} if have > 0 else None

    try:
        # 下载走 CDN 直链：不带 api_key（那边不认，只会把凭据写进日志）
        r = fetcher.get_raw(url, stream=True, headers=headers)
        ctype = (r.headers.get("content-type") or "").lower()
        if ctype.startswith("text/") or "html" in ctype or "json" in ctype:
            r.close()
            log(f"    ⚠ id={pid} 返回的是网页不是文件（{ctype}），跳过")
            LAST_ERRORS[pid] = "返回网页"
            return "fail", 0
        if have and r.status_code == 206:
            total = _content_range_total(r.headers.get("content-range"))
            if total is not None and total <= have:
                # 远端文件变小了（换过文件），已有的 .part 作废
                tmp.unlink(missing_ok=True)
                return download_one(fetcher, post, out_dir, min_bytes,
                                    allow_resume=False)
            log(f"    ↻ 续传 id={pid}：从 {human(have)} 接着下")
            mode = "ab"
        else:
            if have:
                log(f"    ↳ id={pid} 服务器不支持续传，从头下载")
            have = 0
            mode = "wb"
        written = 0
        head = _head_of(tmp) if have else b""
        with open(tmp, mode) as f:
            for chunk in r.iter_content(1 << 16):
                if chunk:
                    if not head:
                        head = chunk[:64]
                    f.write(chunk)
                    written += len(chunk)
        total_bytes = have + written
        if total_bytes < min_bytes:
            tmp.unlink(missing_ok=True)
            log(f"    ⚠ 文件过小({total_bytes}B)，丢弃")
            LAST_ERRORS[pid] = "文件过小"
            return "fail", 0
        # 200 + HTML 错误页常常 >1KB，只看大小会把错误页当图片永久入账
        if _looks_like_text(head):
            tmp.unlink(missing_ok=True)
            log(f"    ⚠ id={pid} 内容像网页/JSON，丢弃")
            LAST_ERRORS[pid] = "内容异常"
            return "fail", 0
        tmp.replace(dest)
        try:
            ent = _DIR_ID_CACHE.get(str(out_dir))
            if ent and pid is not None:
                ent[1].add(int(pid))       # 增量更新，不用重扫整个目录
        except Exception:
            pass
        return "ok", written
    except FetchGiveUp:
        # 保留 .part：下次还能接着下
        LAST_ERRORS[pid] = "重试到上限"
        return "fail", 0
    except requests.HTTPError as e:
        code = getattr(getattr(e, "response", None), "status_code", 0)
        if have and code == 416:
            # .part 比远端文件还长（文件被换过）：丢掉，从头来一次
            try:
                tmp.unlink()
            except OSError:
                pass
            if allow_resume:
                return download_one(fetcher, post, out_dir, min_bytes,
                                    allow_resume=False)
        log(f"    ✗ 失败 HTTP {code} id={pid}")
        LAST_ERRORS[pid] = "HTTP %s" % code
        return "fail", 0
    except Exception as e:
        # 网络中断：**不删** .part，下次续传
        log(f"    ✗ 失败 {type(e).__name__}: {e}")
        LAST_ERRORS[pid] = type(e).__name__
        return "fail", 0


def load_state(state_file, query):
    """读断点。查询条件变了（换了过滤参数）就作废，避免跳错位置。"""
    if not state_file.exists():
        return None, []
    try:
        d = json.loads(state_file.read_text(encoding="utf-8"))
        if (strip_blacklist(d.get("query") or "")
                != strip_blacklist(query or "")):
            return None, []
        return d.get("cursor"), d.get("failed", [])
    except Exception:
        return None, []


def merge_blacklist(query):
    """把全局黑名单补进一个已有查询（缺哪个补哪个）。

    补新时用的是清单里记录的**原始**查询，那时候可能还没配黑名单，
    于是会继续下到本该排除的图。这里把排除项补上。

    为什么安全：排除项只从结果里**减去**，不改变匹配集合的边界，
    所以不会让清单作废。追加别的过滤器（比如评分≥10）就不行 ——
    那会改变命中集合，清单里的 ID 对不上，只能全量重扫。
    """
    if not _BLACKLIST:
        return query
    parts = query.split()
    add = [t for t in blacklist_terms() if t not in parts]
    if not add:
        return query
    return (query + " " + " ".join(add)).strip()


def strip_blacklist(query):
    """把黑名单项从查询里剥掉，得到「用户本来的查询」。

    清单里只存这个版本：黑名单是随时会改的个人偏好，
    写进清单的话，改一个词就让所有标签的清单全部对不上 → 整站重扫。
    """
    if not query:
        return ""
    if not _BLACKLIST:
        return query
    terms = set(blacklist_terms())
    return " ".join(t for t in query.split() if t not in terms)


def iter_tag(fetcher, tag, out_dir, args):
    """按阶段分发：增量更新 / 全量校验 / 全量下载。"""
    query = build_query(tag, args.min_score, args.ratings, args.exclude, args.media)
    # 给 load_manifest 用的查询条件。补新时会跟 fetch 用的 query 分开 ——
    # 见下面 inherit_query 分支的说明。
    q_manifest = strip_blacklist(query)

    # 补新模式：改用清单里记录的原始查询条件。
    # 不然当初下载时设过过滤（比如评分≥10），补新时 query 对不上，
    # 清单会作废导致全量重扫 —— 那就不是「补新」了，慢几十倍。
    if getattr(args, "inherit_query", False):
        m0 = load_manifest(out_dir, None, any_query=True)
        if m0 and m0.get("query"):
            query = m0["query"]
            # 黑名单补进去，避免老标签补新时又下到排除的图。
            # 但清单匹配必须用**原始** query —— 用改过的去 load_manifest
            # 会匹配不上，manifest 变 None，直接退化成全量重扫。
            q_manifest = strip_blacklist(m0["query"])
            merged = merge_blacklist(query)
            if merged != query:
                log("  （已把黑名单补进这次的查询：%s）"
                    % " ".join(t for t in merged.split()
                               if t not in query.split()))
                query = merged

    ui_clear()
    log(hr("="))
    log(c("■ 标签：%s" % tag, "title"))
    log(hr("="))
    total = fetcher.total_count(query)
    try:
        args._total = total if total > 0 else None   # 给进度条算百分比
    except Exception:
        pass
    if total >= 0:
        log(f"查询条件：{query}")
        log(f"命中：约 {total} 个文件")
        if total == 0:
            log("⚠ 命中 0 —— 大概率是 tag 拼错了，请去 Gelbooru 核对后重来。\n")
            return 0, 0, 0

    out_dir.mkdir(parents=True, exist_ok=True)
    state_file = out_dir / ".dl_state.json"

    fresh = getattr(args, "fresh", False)
    verify = getattr(args, "verify", False)
    mode = getattr(args, "mode", None)          # newer / older / oldest / all
    # 用 q_manifest（补新时是清单里记录的原始条件）去匹配，
    # 不能用加了黑名单的 query —— 匹配不上会退化成全量重扫。
    manifest = None if fresh else load_manifest(out_dir, q_manifest)

    # 子函数（_incremental/_older/...）保存清单时也要用原始条件，
    # 挂到 args 上带过去 —— 不然黑名单会被写死进清单。
    args._manifest_query = q_manifest

    # 重试之前失败的（按 ID 直接下，不重扫列表）
    if getattr(args, "mode", None) == "retry":
        m = load_manifest(out_dir, None, any_query=True) or {
            "tag": tag, "query": query, "ids": [], "count": 0,
            "checkpoints": []}
        return _retry_failed(fetcher, tag, out_dir, args, m)

    # 按评分从高到低下（要主动选才会走，默认仍是从最新开始）
    if getattr(args, "sort_by", "id") == "score":
        if manifest is None:
            manifest = {"tag": tag, "query": query, "ids": [],
                        "count": 0, "min_id": None, "max_id": None,
                        "checkpoints": [], "complete": False}
        return _top_scored(fetcher, tag, query, out_dir, args, manifest)

    # 强制补回：显式下令才补，把「压缩传走了」和「手滑删了」的决定权还给你
    if getattr(args, "redownload", False):
        if not manifest:
            log("\n⚠ 这个标签还没有清单，无从补起。先用正常模式下载一次。")
            return 0, 0, 0
        return _redownload(fetcher, tag, query, out_dir, args, manifest)

    # 关键：只有「完整跑完过一轮」的清单才能走增量。
    # 上次中断的话清单不完整，必须走断点续传补完，否则中间没下到的会永久漏掉。
    complete = bool(manifest and manifest.get("complete"))

    # 显式指定了模式，优先服从
    if mode == "older" and manifest:
        return _older(fetcher, tag, query, out_dir, args, manifest, state_file)
    if mode == "gaps" and manifest:
        return _fill_gaps(fetcher, tag, query, out_dir, args, manifest,
                          state_file)
    if mode == "oldest":
        return _oldest(fetcher, tag, query, out_dir, args, manifest, state_file)
    if mode == "all" or fresh:
        return _full(fetcher, tag, query, out_dir, args, state_file,
                     manifest=None if fresh else manifest)
    if mode == "newer" and manifest:
        return _incremental(fetcher, tag, query, out_dir, args, manifest, state_file)

    if manifest and not complete:
        if verify:
            log("  ⚠ 这个标签上次没下完，先补完再校验（忽略 --verify）")
        return _full(fetcher, tag, query, out_dir, args, state_file,
                     manifest=manifest)
    if manifest and not verify:
        return _incremental(fetcher, tag, query, out_dir, args, manifest, state_file)
    if manifest and verify:
        return _verify(fetcher, tag, query, out_dir, args, manifest, state_file)
    # 没清单（首次）→ 全量下载
    return _full(fetcher, tag, query, out_dir, args, state_file)


def _ids_cache(manifest):
    """清单里 ID 的运行时索引（set），只活在内存里，不落盘。

    为什么要它：清单几十万 ID 时，list 的 `x in ids` 是 O(n)，
    每下一张都要判一次，越到后面越慢。set 是 O(1)，一次建好反复用。
    """
    cache = manifest.get("_ids_set")
    ids = manifest.get("ids")
    if cache is None or (ids is not None and len(cache) != len(ids)):
        cache = set(ids) if ids is not None else set()
        manifest["_ids_set"] = cache
    return cache


def known_ids(manifest):
    """清单里记着的「已经下载过」的全部 ID。

    规则很简单：**记着就是下过，磁盘上有没有无所谓。**
    磁盘上没有 = 你压缩上传后删掉了，属于正常情况。
    """
    if not manifest:
        return set()
    ids = manifest.get("ids")
    if ids is None:
        # 兼容早期版本：local + archived 合起来就是全部
        ids = list(manifest.get("local", [])) + list(manifest.get("archived", []))
        return set(ids)
    # 直接返回运行时索引本身：调用方全都只做 in 判断（已逐个核对过），
    # 每次调用复制一份的话，50 万 ID 的标签每页都要复制 50 万个元素。
    return _ids_cache(manifest)


def add_known_id(manifest, pid):
    """把一个 ID 记进清单（幂等）。"""
    if manifest is None:
        return
    ids = manifest.get("ids")
    if ids is None:
        ids = list(known_ids(manifest))       # 兼容旧清单
        manifest["ids"] = ids
    cache = _ids_cache(manifest)
    if pid not in cache:
        cache.add(pid)
        ids.append(pid)


def _ok_line(n, kind, pid, nb, total_bytes, el):
    """下载成功那一行。

    带上「实际速率」—— 档位标称的是节流等待，不是真实速度。
    真跑起来瓶颈几乎总是在网速（走 VPN 更明显），
    不把实测速率打出来，用户会以为档位设了没生效。
    """
    cols = term_cols()
    mins = el / 60.0
    core = "  " + c("\u2713", "ok") + f" [{n}] {kind} id={pid} {human(nb)}"
    # 从最详细往最简试，第一个放得下的就用。
    # 累计流量优先保留 —— 一眼能看到下了多少、还要多久，
    # 比实测速率有用（速率会随节点忽高忽低，看着反而更乱）。
    for tail in (
        f"  累计 {human(total_bytes)} {mins:.0f}分",
        f"  累计 {human(total_bytes)}",
        f"  {mins:.0f}分",
        "",
    ):
        line = core + tail
        if disp_width(line) <= cols:
            return line
    return core


def _download_batch(fetcher, posts, out_dir, args, manifest, archived,
                    failed_ids, t0, base=0, on_progress=None):
    """下载一批帖子，同时维护清单。

    核心规则：清单里有的 ID 一律跳过，不管磁盘上在不在。
    磁盘上没有说明你已经压缩上传了，那是你的事，脚本不再下第二遍。

    返回 (ok, skip, fail, n_ani, n_archived, processed)
    processed = 实际处理到的帖子 ID（用于记录游标位置）
    """
    ok = skip = fail = n_ani = n_arch = 0
    processed = []
    shown = 0                 # 跳过原因最多打印这么多行，免得刷屏
    known = known_ids(manifest)
    workers = max(1, min(8, int(getattr(args, "workers", 1) or 1)))
    last_flush = [time.time()]

    def tick():
        """刷新节流：按时间，不按条数。网快时每 10 条刷一次会把 SD 卡写爆。"""
        if on_progress and time.time() - last_flush[0] >= 20:
            last_flush[0] = time.time()
            on_progress()

    total = getattr(args, "_total", None)
    show_bar = bool(_UI["tty"] and not _UI["verbose"])

    def paint():
        if show_bar:
            w = term_cols()
            # 先裁纯文本，再上色 —— 顺序反了就会被裁成 "…"
            txt = clip_disp(progress_text(base + ok + skip + fail, total,
                                          fetcher.bytes_got,
                                          time.time() - t0, cols=w),
                            max(8, w - 1))
            progress_write(c(txt, "dim"))

    def record(pid, ani, res, nb):
        nonlocal ok, skip, fail, n_ani, shown
        if res == "ok":
            ok += 1
            n_ani += ani
            fetcher.bytes_got += nb
            add_known_id(manifest, pid)
            LAST_ERRORS.pop(pid, None)
            kind = "视频" if ani else "图片"
            if show_bar:
                paint()          # 只刷那一行，不再逐个文件刷历史
            else:
                log(_ok_line(base + ok, kind, pid, nb, fetcher.bytes_got,
                             time.time() - t0))
        elif res == "skip":
            skip += 1
            add_known_id(manifest, pid)
            if show_bar:
                paint()
            elif shown < SKIP_LOG_MAX:
                log(f"  ○ 磁盘已有 id={pid}，补进清单")
                shown += 1
        else:
            fail += 1
            failed_ids.append(pid)
            if show_bar:
                progress_end()   # 先把进度行收掉，别让报错跟它挤一行

    # ① 先分类：清单命中 / 预览 / 真正要下的
    todo = []
    for p in posts:
        pid = p.get("id")
        if pid is None:
            continue
        pid = int(pid)
        want, ani = should_download(p, args)
        if not want:
            continue

        # 清单里记着 = 下过了，跳过（不查磁盘）
        if pid in known:
            skip += 1
            processed.append(pid)
            if shown < SKIP_LOG_MAX:
                why = "以前下过"
                try:
                    if not file_path_for(p, out_dir).exists():
                        why = "清单记着但磁盘没有（你删过）"
                except Exception:
                    pass
                log(f"  ○ 清单已有 id={pid}，跳过（{why}）")
                shown += 1
            elif shown == SKIP_LOG_MAX:
                log("  ○ ……后面的都是清单已有，不再逐个打印")
                shown += 1
            continue

        if args.dry_run:
            ok += 1
            n_ani += ani
            continue

        todo.append((p, pid, ani))
        if args.max_files and ok + skip + len(todo) >= args.max_files:
            break

    # ② 执行（并发时清单维护仍留在主线程，避免两个线程同时改 ids）
    def _keep(pid, res):
        # 只要真的走到了这一步，就算处理过（失败也记，避免下次还卡在这）
        if res != "fail" or getattr(args, "mode", None) != "oldest":
            processed.append(pid)

    if todo and workers > 1:
        log(f"    ↻ 并发下载 {len(todo)} 个文件（{workers} 线程）")
        with ThreadPoolExecutor(max_workers=workers) as ex:
            futs = {ex.submit(download_one, fetcher, p, out_dir): (pid, ani)
                    for p, pid, ani in todo}
            for fut in as_completed(futs):
                pid, ani = futs[fut]
                try:
                    res, nb = fut.result()
                except FetchGiveUp:
                    res, nb = "fail", 0
                except Exception as e:
                    LAST_ERRORS[pid] = type(e).__name__
                    res, nb = "fail", 0
                record(pid, ani, res, nb)
                _keep(pid, res)
                tick()
    else:
        for p, pid, ani in todo:
            try:
                res, nb = download_one(fetcher, p, out_dir)
            except FetchGiveUp:
                res, nb = "fail", 0
            record(pid, ani, res, nb)
            _keep(pid, res)
            tick()
    if show_bar:
        progress_end()
    return ok, skip, fail, n_ani, n_arch, processed


def _redownload(fetcher, tag, query, out_dir, args, manifest):
    """强制补回：清单记着、但磁盘上没有的，全部重新下。

    平时默认不补 —— 因为磁盘上没文件通常是「你压缩传云盘后删了」，
    属于正常情况。只有你显式下 --redownload 才补（手滑误删时用）。

    特点：
    - 一个选项搞定，不用指定数量，全部补
    - 从新到旧，随时可中断，下次接着补
    - 清单一个字不改（它们本来就记着），所以补完下次跑还是跳过
    """
    known = known_ids(manifest)
    on_disk = set()
    for f in media_files(out_dir):
        pid = id_of(f.name)
        if pid is not None:
            on_disk.add(pid)
    missing = sorted(known - on_disk, reverse=True)      # 从新到旧

    log("◆ 强制补回（--redownload）")
    log(f"  清单记着 {len(known)} 个")
    log(f"  磁盘上有 {len(on_disk)} 个")
    log(f"  缺失     {len(missing)} 个")
    if on_disk - known:
        log(f"  （另有 {len(on_disk - known)} 个磁盘文件不在清单里，先不管）")

    t0 = time.time()
    if not missing:
        log("\n  ✓ 磁盘和清单对得上，没有缺失的。")
        return _report(0, 0, 0, 0, out_dir, fetcher, t0)

    if args.dry_run:
        log(f"\n  [预览模式] 会补回这 {len(missing)} 个（从新到旧）：")
        for pid in missing[:10]:
            log(f"    {pid}")
        if len(missing) > 10:
            log(f"    … 还有 {len(missing) - 10} 个")
        log("\n  确认要补？去掉 --dry-run 再跑一次。")
        return _report(0, 0, 0, 0, out_dir, fetcher, t0)

    log(f"\n  预计 {_fmt_hours(len(missing) * 2, speed=getattr(args, 'speed', None))}（按「{speed_label(getattr(args, 'speed', None))}」档，每个 2 次请求：查信息 + 下载）。")
    log("  从新到旧补。想停随时停，下次接着补。")

    ok = fail = n_ani = 0
    failed_ids = []
    for i, pid in enumerate(missing, 1):
        posts = fetcher.fetch_posts(f"id:{pid}")
        if not posts:
            log(f"  ✗ [{i}/{len(missing)}] id={pid} 线上已经没有了，跳过")
            fail += 1
            continue
        p = posts[0]
        want, ani = should_download(p, args)
        if not want:
            continue
        res, nb = download_one(fetcher, p, out_dir)
        if res == "ok":
            ok += 1
            n_ani += ani
            fetcher.bytes_got += nb
            kind = "视频" if ani else "图片"
            log(f"  ✓ [{i}/{len(missing)}] {kind} id={pid} {human(nb)}")
        elif res == "skip":
            ok += 1
        else:
            fail += 1
            failed_ids.append(pid)

    if failed_ids:
        log(f"\n  ⚠ 有 {len(failed_ids)} 个没补成功，下次再跑 --redownload 会重试。")
    log("\n  清单没有改动（本来就记着这些 ID）。")
    _stash_failures(out_dir, tag, failed_ids)
    return _report(ok, 0, fail, n_ani, out_dir, fetcher, t0)


def _drop_state(state_file):
    """删掉断点文件。

    它只在「意外中断」时才该留着。正常跑完一轮必须删 ——
    不删的话待办列表会一直显示「中途中断」，其实早就下完了。
    """
    if state_file is None:
        return
    try:
        Path(state_file).unlink()
    except Exception:
        pass


def _incremental(fetcher, tag, query, out_dir, args, manifest, state_file):
    """阶段 A：只拉比上次最大 ID 更新的帖子。

    这是省时的大头——713 张的 tag 从 40 分钟降到半分钟。
    """
    max_id = manifest.get("max_id")
    known = known_ids(manifest)
    arch = set()
    log(f"↻ 清单记着 {len(known)} 个已下载")
    log(f"  上次最大 ID = {max_id}")
    if manifest.get("checkpoints"):
        cp = manifest["checkpoints"]
        log(f"  校验点：{cp[0]} … {cp[-1]}（共 {len(cp)} 个）")

    log(f"\n  正在拉取 ID > {max_id} 的新帖…")
    t0 = time.time()

    ok = skip = fail = n_ani = n_arch = 0
    failed_ids = []
    seen_any = False
    newest = manifest.get("max_id") or 0
    orig_max_id = max_id          # 本次开始前的游标，中断时要还原成它
    reached_end = False
    truncated = False             # 被 --max-files 截断
    pages = 0

    # 流式：拉一页立刻下这一页，不用等列表全拉完。
    # 大标签（几万新帖）如果先拉全量，会干等几小时一张图都没下。
    for page_posts, lo, hi, done in iter_posts_paged(
            fetcher, query, "desc", since=max_id, max_pages=args.max_pages):
        seen_any = True
        pages += 1
        newest = max(newest, hi)
        o, s, f, a, ar, _p = _download_batch(
            fetcher, page_posts, out_dir, args, manifest, arch, failed_ids,
            t0, base=ok)
        ok += o; skip += s; fail += f; n_ani += a; n_arch += ar
        # 每页都存一次清单 —— 中断时已下的都算数，不白跑
        if not args.dry_run:
            # 先按已下载 ID 收敛（它内部会把 max_id 设成「已下载的最大 ID」）
            _finalize_manifest(manifest, tag, query,
                                    manifest_query=getattr(args, "_manifest_query", None))
            # 只有**整段翻完**才把 max_id 推到最新。
            # 中途中断时若提前推到最新，下一次补新只查 id:>max_id，
            # 中间那些「扫到了但还没下」的就永远够不着了 ——
            # 表面显示「没有新内容」，实际漏着一大段。
            # 保持原值的话，下次会重新扫这段：已下的自动跳过，没下的才补。
            if done:
                manifest["max_id"] = max(manifest.get("max_id", 0), newest)
            else:
                manifest["max_id"] = orig_max_id if orig_max_id else manifest.get("max_id")
            save_manifest(out_dir, manifest)
        if args.max_files and ok + skip >= args.max_files:
            truncated = True
            break
        if done:
            reached_end = True
            break

    # 最后一页正好满 100 条时 done 不会置位（还得再翻一次才知道后面没了），
    # 而那次空翻页循环体不执行 —— 光看 done 会误判成「没翻完」。
    # 所以循环自然耗尽（没被截断、页数也没用尽）也算到头。
    if not truncated and not reached_end and seen_any and pages < args.max_pages:
        reached_end = True

    if not seen_any:
        log("  ✓ 没有新内容，这个标签是最新的。")
        manifest["updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
        save_manifest(out_dir, manifest)
        _drop_state(state_file)
        return _report(0, 0, 0, 0, out_dir, fetcher, t0)

    if not args.dry_run:
        # 只有整段翻完才把游标推进到最新。
        # desc 是「从最新往回拉」，中断时下掉的正好是最新那几页，
        # 若这时把 max_id 推到最新，下次只查 id:>max_id，
        # 中间没下到的那批就永远够不着了（表面显示「没有新内容」）。
        # 中断就还原成进入时的游标：下次重扫这段，已下的自动跳过。
        _finalize_manifest(manifest, tag, query,
                                    manifest_query=getattr(args, "_manifest_query", None))
        if reached_end:
            manifest["max_id"] = max(manifest.get("max_id", 0), newest)
            manifest["newest_complete"] = True
        else:
            manifest["max_id"] = orig_max_id if orig_max_id else manifest.get("max_id")
            manifest["newest_complete"] = False
            log(f"  · 还没扫完，下次补新会从 ID {orig_max_id} 之后重扫"
                "（已下的自动跳过）")
        save_manifest(out_dir, manifest)
    _stash_failures(out_dir, tag, failed_ids)
    _drop_state(state_file)
    return _report(ok, skip, fail, n_ani, out_dir, fetcher, t0)


def _finalize_manifest(manifest, tag, query, min_score=None, manifest_query=None):
    """统一整理清单：所有已下载 ID 收敛到 `ids` 一个字段。

    不再区分 local / archived —— 反正规则就一条：
    记在 ids 里的就是下过的，永远不再下第二遍。
    """
    allids = sorted(known_ids(manifest))
    manifest["ids"] = allids
    manifest["count"] = len(allids)
    manifest["min_id"] = allids[0] if allids else None
    manifest["max_id"] = allids[-1] if allids else manifest.get("max_id")
    manifest["checkpoints"] = make_checkpoints(allids)
    manifest["updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
    manifest["tag"] = tag
    # 补新时 query 是「清单原始条件 + 黑名单」，存回清单要存原始的 ——
    # 不然黑名单会被永久烙进清单，以后从黑名单里删掉也放不开。
    manifest["query"] = manifest_query if manifest_query is not None else query
    # 记住这次的评分下限，下次沿用（用户直接回车就行）
    if min_score is not None:
        manifest["min_score"] = min_score
    # 清掉旧字段，避免以后读混
    manifest.pop("local", None)
    manifest.pop("archived", None)
    return manifest


def _older(fetcher, tag, query, out_dir, args, manifest, state_file):
    """模式 B：往更早的方向继续 —— 补齐历史。

    十几万张的大标签（比如碧蓝档案）主要靠这个模式：
    先下最新的一批，之后想继续就往回推，每次下多少可控。
    """
    known = known_ids(manifest)
    arch = set()
    loc = known
    min_id = manifest.get("min_id")
    total_have = len(loc | arch)
    limit = getattr(args, "max_files", None)

    log("◆ 继续往更早的方向下（older）")
    log(f"  已下载 {total_have} 个" + (f"（已归档 {len(arch)}）" if arch else ""))
    if min_id:
        log(f"  目前最早的一张 ID = {min_id}")
    log(f"  {'本次最多下 ' + str(limit) + ' 个' if limit else '下完为止'}")

    if not min_id:
        log("  ⚠ 清单里没有最早 ID，改用全量下载。")
        return _full(fetcher, tag, query, out_dir, args, state_file,
                     manifest=manifest)

    log(f"\n  正在拉取 ID < {min_id} 的更旧内容…")
    t0 = time.time()

    ok = skip = fail = n_ani = n_arch = 0
    failed_ids = []
    seen_any = False
    reached_end = False
    oldest_hit = None

    # 流式：拉一页下一页。大标签往回补时，
    # 先拉全量会干等几小时才见第一张图，中途断了还全丢。
    for page_posts, lo, hi, done in iter_posts_paged(
            fetcher, query, "desc", until=min_id,
            max_items=limit, max_pages=args.max_pages):
        seen_any = True
        oldest_hit = lo if oldest_hit is None else min(oldest_hit, lo)
        o, s, f, a, ar, _p = _download_batch(
            fetcher, page_posts, out_dir, args, manifest, arch, failed_ids,
            t0, base=ok)
        ok += o; skip += s; fail += f; n_ani += a; n_arch += ar
        if not args.dry_run:
            _finalize_manifest(manifest, tag, query,
                                    manifest_query=getattr(args, "_manifest_query", None))
            save_manifest(out_dir, manifest)
        if args.max_files and ok + skip >= args.max_files:
            break
        if done:
            reached_end = True
            break

    if not seen_any:
        log("\n  ✓ 已经到头了，这个标签的历史部分下完了。")
        manifest["oldest_complete"] = True
        manifest["updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
        save_manifest(out_dir, manifest)
        return _report(0, 0, 0, 0, out_dir, fetcher, t0)

    if oldest_hit is not None:
        log(f"  本次最早到 ID = {oldest_hit}")

    # 判断是不是真的到头了：拿到的数量少于要下的上限，说明后面没了
    if not reached_end:
        reached_end = (limit is None) or (ok + skip < limit)
    if not args.dry_run:
        if reached_end:
            manifest["oldest_complete"] = True
            manifest.pop("capped", None)   # 历史补到底了，限量标记作废
            log("  ✓ 历史部分已全部下完")
        else:
            manifest["oldest_complete"] = False
            log("  · 还没到头，下次用 --mode older 继续往回下")
        _finalize_manifest(manifest, tag, query,
                                    manifest_query=getattr(args, "_manifest_query", None))
        save_manifest(out_dir, manifest)
    _stash_failures(out_dir, tag, failed_ids)
    _drop_state(state_file)
    return _report(ok, skip, fail, n_ani, out_dir, fetcher, t0)


def _fill_gaps(fetcher, tag, query, out_dir, args, manifest, state_file):
    """模式 D：补漏。

    从已下载的最早那张（min_id）开始，按时间正序往新推，
    **遇到下过的跳过，只补中间漏掉的**。

    为什么需要它：
      你最初下了 1~10000（当时全站就这么多）
      三天后站上 3 万张，你按「最新」补，从 30000 往回下了 1 万张
      → 20001~30000 有了，但 10001~20000 永远漏了

    所以：min_id 到 max_id 这个区间里，凡是清单没有的，全补上。
    """
    known = known_ids(manifest)
    lo = manifest.get("min_id")
    hi = manifest.get("max_id")
    if not lo or not hi:
        log("\n  ⚠ 这个标签还没有下载记录，无从补漏。先用正常模式下一次。")
        return _report(0, 0, 0, 0, out_dir, fetcher, time.time())

    # 从上次补漏的进度接着走（第一次就从 min_id 开始）
    start = manifest.get("gap_pos") or (lo - 1)
    if start >= hi:
        log(f"\n  ✓ 已扫到最新端（{hi}），没有漏的了。")
        manifest["gap_pos"] = None
        save_manifest(out_dir, manifest)
        return _report(0, 0, 0, 0, out_dir, fetcher, time.time())

    log("\n◆ 补漏模式（--mode gaps）")
    log(f"  扫描区间：ID {start+1} … {hi}")
    log(f"  已下载 {len(known)} 个，遇到会跳过，只补缺的")
    # 请求数按「区间内帖子数」算，不是 ID 跨度 ——
    # 每页返回的是 100 个匹配的帖子，ID 稀疏的区间翻几页就到底了。
    # 用区间真实计数比用已下载数准：洞大的时候（比如只下了两小段）
    # 已下载数远小于区间帖子数，按已下载算会明显偏小。
    try:
        span_n = fetcher.total_count(f"{query} id:>={start+1} id:<={hi}")
    except Exception:
        span_n = -1
    if span_n and span_n > 0:
        est_pages = span_n // PAGE_SIZE + 1
    else:
        est_pages = len(known) // PAGE_SIZE + 1      # 查不到就退回旧算法
    log(f"  列表约 {est_pages} 次请求（区间内约 "
        f"{span_n if span_n and span_n > 0 else len(known)} 个，只扫列表）")

    t0 = time.time()
    ok = skip = fail = n_ani = n_arch = 0
    failed_ids = []
    gap_pos = start
    scanned = 0
    limit = getattr(args, "max_files", None)

    for page_posts, plo, phi, done in iter_posts_paged(
            fetcher, query, "asc", since=start, until=hi + 1,
            max_pages=args.max_pages):
        scanned += len(page_posts)
        todo = [p for p in page_posts
                if p.get("id") is not None and int(p["id"]) not in known]
        if todo:
            o, s, f, a, ar, _p = _download_batch(
                fetcher, todo, out_dir, args, manifest, set(), failed_ids,
                t0, base=ok)
            ok += o; skip += s; fail += f; n_ani += a; n_arch += ar
            known = known_ids(manifest)     # 下载后清单变了，刷新
        gap_pos = max(gap_pos, phi)
        if not args.dry_run:
            manifest["gap_pos"] = gap_pos
            _finalize_manifest(manifest, tag, query,
                                    manifest_query=getattr(args, "_manifest_query", None))
            save_manifest(out_dir, manifest)
        if limit and ok >= limit:
            break
        if done or phi >= hi:
            break

    if not args.dry_run:
        if gap_pos >= hi:
            manifest["gap_pos"] = None
            log("\n  ✓ 已扫完整段，没有漏的了。")
        else:
            manifest["gap_pos"] = gap_pos
            log(f"\n  · 本次扫到 ID {gap_pos}，下次可继续补漏")
        _finalize_manifest(manifest, tag, query,
                                    manifest_query=getattr(args, "_manifest_query", None))
        save_manifest(out_dir, manifest)
    log(f"  共扫 {scanned} 条，补下 {ok} 个")
    _stash_failures(out_dir, tag, failed_ids)
    return _report(ok, skip, fail, n_ani, out_dir, fetcher, t0)


def _oldest(fetcher, tag, query, out_dir, args, manifest=None, state_file=None):
    """模式 C：从最早的一张开始，一路往新的方向下。

    用 sort:id:asc 实现（Gelbooru 官方支持）。
    适合想按时间正序收藏的场景。
    """
    if manifest is None:
        manifest = {"tag": tag, "query": query, "ids": [],
                    "count": 0, "min_id": None, "max_id": None,
                    "checkpoints": [], "complete": False,
                    "newest_complete": False, "oldest_complete": False}
    arch = set()
    limit = getattr(args, "max_files", None)

    # 正序模式用自己的进度字段，跟 descending 那套互不干扰
    start = manifest.get("asc_pos")
    if start is None and manifest.get("oldest_complete") and manifest.get("max_id"):
        # 历史部分下完了，从已有内容之后接着往新走
        start = manifest.get("max_id")

    log("◆ 从最早的开始往新的方向下（oldest，sort:id:asc）")
    if start:
        log(f"  已下到 ID = {start}，从那之后继续")
    else:
        log("  从最早的一张开始")
    log(f"  {'本次最多下 ' + str(limit) + ' 个' if limit else '下完为止'}")

    log("\n  正在从最早处开始拉取…")
    t0 = time.time()

    ok = skip = fail = n_ani = n_arch = 0
    failed_ids = []
    seen_any = False
    reached_end = False
    asc_pos = manifest.get("asc_pos") or 0
    first_id = last_id = None

    # 流式：拉一页下一页
    for page_posts, lo, hi, done in iter_posts_paged(
            fetcher, query, "asc", since=start,
            max_items=limit, max_pages=args.max_pages):
        seen_any = True
        first_id = lo if first_id is None else min(first_id, lo)
        last_id = hi if last_id is None else max(last_id, hi)
        o, s, f, a, ar, proc = _download_batch(
            fetcher, page_posts, out_dir, args, manifest, arch, failed_ids,
            t0, base=ok)
        ok += o; skip += s; fail += f; n_ani += a; n_arch += ar
        # 正序进度用「实际处理到哪」，不是「拉到了哪」，
        # 否则被 --max-files 截断时中间那批会永久跳过。
        if proc:
            asc_pos = max(asc_pos, max(proc))
        if not args.dry_run:
            manifest["asc_pos"] = asc_pos
            _finalize_manifest(manifest, tag, query,
                                    manifest_query=getattr(args, "_manifest_query", None))
            save_manifest(out_dir, manifest)
        if args.max_files and ok + skip >= args.max_files:
            break
        if done:
            reached_end = True
            break

    if not seen_any:
        log("\n  ✓ 没有内容了。")
        manifest["updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
        save_manifest(out_dir, manifest)
        return _report(0, 0, 0, 0, out_dir, fetcher, t0)

    log(f"  ID 范围 {first_id} … {last_id}")

    if not reached_end:
        reached_end = (limit is None) or (ok + skip < limit)
    if not args.dry_run:
        manifest["oldest_complete"] = True
        manifest["complete"] = bool(reached_end)
        manifest["asc_pos"] = asc_pos
        if reached_end:
            manifest["newest_complete"] = True
            log("  ✓ 已顺着下到最新，这个标签下齐了")
        else:
            log(f"  · 正序进度到 ID {asc_pos}，下次用 --mode oldest 继续")
        _finalize_manifest(manifest, tag, query,
                                    manifest_query=getattr(args, "_manifest_query", None))
        save_manifest(out_dir, manifest)
    _stash_failures(out_dir, tag, failed_ids)
    _drop_state(state_file)
    return _report(ok, skip, fail, n_ani, out_dir, fetcher, t0)


def _top_scored(fetcher, tag, query, out_dir, args, manifest):
    """按评分从高到低下 N 个（--sort-by score）。

    只适合限量的场景 —— 大标签想先收精品时用。
    默认行为仍然是「从最新开始下」，这个模式要你主动选才会走。
    """
    limit = getattr(args, "max_files", None) or 2000
    known = known_ids(manifest)
    log("◆ 按评分从高到低下（sort:score:desc）")
    log(f"  清单记着 {len(known)} 个已下载，这些会跳过")
    log(f"  本次最多 {limit} 个")

    t0 = time.time()
    ok = skip = fail = n_ani = n_arch = 0
    failed_ids = []
    scores = []

    for page_posts in iter_top_scored(fetcher, query, limit):
        todo = []
        for p in page_posts:
            pid = p.get("id")
            if pid is None:
                continue
            pid = int(pid)
            if pid in known:
                continue
            todo.append(p)
        if not todo:
            if ok + skip >= limit:
                break
            continue
        o, s, f, a, ar, _p = _download_batch(
            fetcher, todo, out_dir, args, manifest, set(), failed_ids,
            t0, base=ok)
        ok += o; skip += s; fail += f; n_ani += a; n_arch += ar
        for p in todo:
            sc = p.get("score")
            if sc is not None:
                try:
                    scores.append(int(sc))
                except (TypeError, ValueError):
                    pass
        if not args.dry_run:
            _finalize_manifest(manifest, tag, query,
                                    manifest_query=getattr(args, "_manifest_query", None))
            save_manifest(out_dir, manifest)
        if ok + skip >= limit:
            break

    if scores:
        log(f"\n  本次下载内容的评分范围：{min(scores)} … {max(scores)}"
            f"（平均 {sum(scores)/len(scores):.1f}）")
    if not args.dry_run:
        _finalize_manifest(manifest, tag, query,
                                    manifest_query=getattr(args, "_manifest_query", None))
        save_manifest(out_dir, manifest)
    _stash_failures(out_dir, tag, failed_ids)
    # 评分排序模式不写断点文件，没有 state_file 可删
    return _report(ok, skip, fail, n_ani, out_dir, fetcher, t0)


def _verify(fetcher, tag, query, out_dir, args, manifest, state_file):
    """阶段 B：全量比对。只拉列表不下载，找出清单里漏掉的。

    用途：① 怀疑旧图被补打了这个标签 ② 怀疑误删了文件想补回来
    """
    known = known_ids(manifest)
    log("◆ 全量校验模式（--verify）")
    log(f"  清单记着 {len(known)} 个已下载")
    log("\n  边拉列表边比对，发现缺的就立刻补下…")

    t0 = time.time()
    ok = skip = fail = n_ani = n_arch = 0
    failed_ids = []
    site_ids = set()
    missing_total = 0

    # 流式：拉一页就比对一页，缺的直接下掉。
    # 老做法是先拉完全部列表（百万级要几小时，期间一张图没下，断了还得重来）
    for page_posts, lo, hi, done in iter_posts_paged(
            fetcher, query, "desc", max_pages=args.max_pages):
        todo = []
        for p in page_posts:
            pid = p.get("id")
            if pid is None:
                continue
            pid = int(pid)
            site_ids.add(pid)
            # 清单里有的就算磁盘上找不到也跳过 ——
            # 磁盘上没有只可能是你压缩上传后删了，那是你的安排，不是遗漏
            if pid not in known:
                missing_total += 1
                todo.append(p)
        if todo:
            o, s, f, a, ar, _p = _download_batch(
                fetcher, todo, out_dir, args, manifest, set(), failed_ids,
                t0, base=ok)
            ok += o; skip += s; fail += f; n_ani += a; n_arch += ar
            if not args.dry_run:
                _finalize_manifest(manifest, tag, query,
                                    manifest_query=getattr(args, "_manifest_query", None))
                save_manifest(out_dir, manifest)
        if args.max_files and ok + skip >= args.max_files:
            break
        if done:
            break

    gone_ids = known - site_ids             # 清单有、线上没了 → 被删了

    log("\n  比对结果：")
    log(f"    线上共 {len(site_ids)} 个（耗时 {(time.time()-t0)/60:.1f} 分钟）")
    log(f"    清单里没有的（新帖/补标签）：{missing_total} 个")
    log(f"    线上已删除的（可忽略）    ：{len(gone_ids)} 个")
    log(f"    已下过的（不会再下）      ：{len(known)} 个")

    if missing_total == 0:
        log("\n  ✓ 没有遗漏，清单是完整的。")

    if not args.dry_run and site_ids:
        manifest["max_id"] = max(site_ids)
        manifest["min_id"] = min(site_ids)
        _finalize_manifest(manifest, tag, query,
                                    manifest_query=getattr(args, "_manifest_query", None))
        save_manifest(out_dir, manifest)
    _stash_failures(out_dir, tag, failed_ids)
    _drop_state(state_file)
    return _report(ok, skip, fail, n_ani, out_dir, fetcher, t0)


_DIR_ID_CACHE = {}          # 目录 → (取用时间, 本地已有 ID 集合)


def _local_ids(out_dir, ttl=5.0):
    """目录里已有文件的 ID 集合（缓存 5 秒）。

    为什么缓存：每下一张都要判断「这个 ID 是不是已经有别的扩展名了」，
    6503 个文件的目录若每次都 iterdir，就是 O(n²) 次 FUSE 调用。
    """
    key = str(out_dir)
    now = time.time()
    ent = _DIR_ID_CACHE.get(key)
    if ent and now - ent[0] < ttl:
        return ent[1]
    ids = set()
    try:
        for f in Path(out_dir).iterdir():
            if f.name.endswith(".part") or not f.is_file():
                continue
            i = id_of(f.name)
            if i is not None:
                ids.add(i)
    except Exception:
        pass
    _DIR_ID_CACHE[key] = (now, ids)
    return ids


def _exists_any(out_dir, pid):
    """该 ID 的文件在不在本地（不管扩展名、不管新旧命名）。"""
    try:
        return pid in _local_ids(out_dir)
    except Exception:
        return False


# --------------------------------------------------------------------------- #
# 归档 —— 打包进云盘，删掉本地原图，下次不再重复下载
# --------------------------------------------------------------------------- #
def media_files(out_dir):
    """列出目录里所有图片/视频（跳过隐藏文件、.part 半成品）。

    zip 要小心：G 站的 ugoira（Pixiv 那套动图）就是 zip 包，属于正经下载物；
    但你压缩传云盘时也可能自己打 zip 留在目录里，那个不该算。
    区分办法：看文件名是不是 ID 开头（ugoira 是，你的归档包不是）。
    """
    out = []
    for f in sorted(out_dir.iterdir()):
        if f.name.startswith(".") or not f.is_file():
            continue
        if f.suffix.lower() == ".part":
            continue
        if f.suffix.lower() == ".zip":
            if id_of(f.name) is None:
                continue                       # 不是 ID 命名 → 当是你自己的压缩包
            out.append(f)
            continue
        if f.suffix.lower() in ALL_EXT:
            out.append(f)
    return out


def id_of(fname):
    """从文件名提取帖子 ID。

    三种都能认：
      14833493.jpg              -> 14833493   （纯 ID，现在新下的）
      14833493_a1b2c3d4e5.jpg   -> 14833493   （老格式，带 md5）
      spy_x_family_14833493.jpg -> 14833493   （导出前改的名，标签在前）

    为什么要认第三种：导出功能会把文件改成「标签_ID」，改名后到移走
    之间这段时间，这些文件还在原标签文件夹里。id_of 不认的话，
    查看状态、补漏这些会集体把它当无主文件。
    """
    stem = os.path.splitext(fname)[0]      # 先去扩展名，不然 "123.jpg" 不 isdigit
    head = stem.split("_")[0]
    if head.isdigit():
        return int(head)
    if "_" in stem:
        tail = stem.split("_")[-1]
        if tail.isdigit():
            return int(tail)               # 标签_ID 格式
    return None


def show_status(root):
    """显示各标签的下载状态。

    「已下载」= 清单里记着的数（不管磁盘上还在不在）
    「磁盘上」= 文件夹里实际有多少张（你压缩传走删掉的，这里就少）
    """
    root = Path(root)
    if not root.exists():
        log(f"目录不存在：{root}")
        return
    dirs = [d for d in sorted(root.iterdir())
            if d.is_dir() and not d.name.startswith(".")]
    if not dirs:
        log(f"{root} 下还没有任何标签文件夹")
        return

    # 表格按屏幕宽度自适应：宽屏才带「最新ID」，窄屏只留最有用的三列。
    # 列宽一律用 pad_disp（按显示宽度补空格）—— 用 %-20s 的话
    # 中文按字符数算、实际占两列，列会错位。
    cols = term_cols()
    num_w = 6                      # 放下 448649 这种数
    rows = []
    show_id = cols >= 72
    show_prog = cols >= 46
    id_w = 10 if show_id else 0
    # 进度列：屏宽够就写全，不够就退化成两三个字
    def _prog(p):
        if not show_prog:
            return ""
        if cols >= 62:
            return p
        return {"最新端✓ 待补旧": "待补旧"}.get(p, p[:3])
    for d in dirs:
        mfile = d / MANIFEST_NAME
        known, maxid, prog = 0, "-", ""
        m = None
        if mfile.exists():
            try:
                m = json.loads(mfile.read_text(encoding="utf-8"))
                known = len(known_ids(m))
                maxid = m.get("max_id") or "-"
            except Exception:
                pass
        on_disk = len(media_files(d))
        if m is None:
            if on_disk == 0 and not any(f.suffix == ".zip" for f in d.iterdir()):
                continue
            prog = "无清单"
        else:
            dn, do = m.get("newest_complete"), m.get("oldest_complete")
            if dn and do:
                prog = "已下齐"
            elif dn:
                prog = "最新端✓ 待补旧"
            elif do:
                prog = f"正序到{m.get('asc_pos') or '-'}"
            else:
                prog = "未下完"
        rows.append((d.name, known, on_disk, _prog(prog), str(maxid)))

    progs = [r[3] for r in rows if r[3]]
    prog_w = max([disp_width(p) for p in progs] or [0])
    prog_w = max(prog_w, disp_width("进度"))
    fixed = (num_w + 1) * 2 + (prog_w + 2 if show_prog else 0) \
        + (id_w + 1 if show_id else 0)
    tag_w = max(8, min(24, cols - 2 - fixed))

    log("")
    head = (pad_disp("标签", tag_w) + " " + pad_disp("已下载", num_w, "right")
            + " " + pad_disp("磁盘上", num_w, "right"))
    if show_prog:
        head += "  " + pad_disp("进度", prog_w)
    if show_id:
        head += " " + pad_disp("最新ID", id_w, "right")
    log(head)
    log(hr())
    tot_k = tot_d = 0
    for name, known, on_disk, prog, maxid in rows:
        line = (pad_disp(name[:tag_w], tag_w) + " "
                + pad_disp(str(known), num_w, "right") + " "
                + pad_disp(str(on_disk), num_w, "right"))
        if show_prog:
            line += "  " + pad_disp(prog, prog_w)
        if show_id:
            line += " " + pad_disp(maxid, id_w, "right")
        log(line)
        tot_k += known
        tot_d += on_disk
    log(hr())
    log(pad_disp("合计", tag_w) + " " + pad_disp(str(tot_k), num_w, "right")
        + " " + pad_disp(str(tot_d), num_w, "right"))
    if not show_id:
        for _l in wrap_disp("（窄屏省了「最新ID」列，横屏会自动显示）"):
            log(_l)
    log(f"\n目录：{root.resolve()}")
    if tot_k > tot_d:
        for _l in wrap_disp(
                f"（少 {tot_k - tot_d} 个：压缩传走删掉的，不重下）"):
            log(_l)
    log("")
    for _l in wrap_disp("提示：待补旧的标签用「补旧」继续；"
                        "已下齐的用「补新」增量即可。"):
        log(_l)

    # 已忽略的标签不在这里恢复了 —— 入口挪到主菜单（有忽略时才显示），
    # 不然查看状态被塞进设置后，这些标签就再没地方捞回来了
    n_ig = len(scan_ignored(root))
    if n_ig:
        log(f"\n（有 {n_ig} 个标签被你选过「先不下了」，"
            "回主菜单可以恢复）")


def scan_ignored(root):
    """扫出被标成 ignored 的标签（选过「先不下了」的）。

    这些标签数据都还在，只是从待办列表里藏起来了。
    """
    root = Path(root)
    ign = []
    if not root.exists():
        return ign
    for d in sorted(root.iterdir()):
        if not d.is_dir():
            continue
        # 备份目录（.manifest_backup）不是标签，别当标签扫进去
        if d.name.startswith("."):
            continue
        try:
            if load_task(d).get("state") != "ignored":
                continue
        except Exception:
            continue
        have = 0
        try:
            mf = d / MANIFEST_NAME
            if mf.exists():
                have = len(known_ids(json.loads(mf.read_text(encoding="utf-8"))))
        except Exception:
            pass
        ign.append((d.name, have))
    return ign


def ignored_wizard(root):
    """恢复被忽略的标签 —— 主菜单入口（有忽略的才显示）。

    跟其他向导保持一致：短码选择，支持区间和全选。
    """
    root = Path(root)
    ign = scan_ignored(root)
    if not ign:
        log("\n  没有被忽略的标签。")
        pause()
        return HOME

    ui_clear()
    log(hr())
    log("   恢复已忽略的")
    log(hr())
    log("\n  这些标签你选过「先不下了」（数据都还在）：\n")
    ign = sort_by_tier(ign, lambda x: x[1])
    _codes = codes_for([h for _, h in ign])
    for (name, have), _c in zip(ign, _codes):
        log(list_line(_c, name, "已下 %d 个" % have))
    log("\n  怎么选：")
    log("    a1 A2      选第 1 个和第 2 个")
    log("    a1-a5      连续选 5 个")
    log("    all        全部恢复")
    log("    0          回主菜单")

    raw = (ask_nav("恢复哪些？") or "").strip()
    if raw in (BACK, HOME) or raw == "0":
        return HOME
    idx, okp = parse_codes(raw, _codes,
                             [n for n, _ in ign])
    if not okp:
        log("  ⚠ 没看懂。要填短码，比如 a1 或 a1-a5")
        pause()
        return HOME
    if not idx:
        log("  ⚠ 没选中任何标签")
        pause()
        return HOME

    done = []
    for x in idx:
        nm = ign[x][0]
        try:
            tt = load_task(root / nm)
            tt.pop("state", None)
            save_task(root / nm, nm, tt)
            done.append(nm)
        except Exception as e:
            log(f"  ✗ 「{nm}」恢复失败：{e}")
    if done:
        log(f"\n  ✓ 已恢复 {len(done)} 个：{', '.join(done)}")
        log("    下次打开会出现在待办里。")
    pause()
    return HOME


def _full(fetcher, tag, query, out_dir, args, state_file, manifest=None):
    """阶段 C：全量下载（首次，或 --fresh 强制重来，或上次中断后补完）。

    带断点续传：中断后从断点继续，不重复扫描。
    跑完才会把清单标记为 complete，之后才能走增量模式。
    """
    if manifest is None:
        manifest = {"tag": tag, "query": query, "ids": [],
                    "count": 0, "min_id": None, "max_id": None,
                    "checkpoints": [], "complete": False,
                    "newest_complete": False, "oldest_complete": False}
    manifest["complete"] = False          # 跑完之前一律标记不完整
    manifest["newest_complete"] = False   # 默认从最新端开始下
    manifest["tag"] = tag
    manifest["query"] = query
    manifest.setdefault("ids", [])
    if getattr(args, "fresh", False):
        manifest["ids"] = []

    cursor, prev_failed = (None, []) if getattr(args, "fresh", False) \
        else load_state(state_file, query)
    if cursor:
        have = len([f for f in out_dir.iterdir() if not f.name.startswith(".")])
        log(f"↻ 发现上次进度（已存 {have} 个文件），从断点继续，不重复扫描。")
        log("  （想从头重来：运行时加 --fresh）")

    seen = set()
    ok = skip = fail = n_ani = 0
    failed_ids = list(prev_failed)
    pages = 0
    t0 = time.time()

    def flush():
        _save(state_file, cursor, seen, query, failed_ids)
        if not args.dry_run:
            ids = sorted(known_ids(manifest))
            manifest["count"] = len(ids)
            if ids:
                manifest["max_id"] = ids[-1]
                manifest["min_id"] = ids[0]
                manifest["checkpoints"] = make_checkpoints(ids)
            manifest["updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
            save_manifest(out_dir, manifest)

    try:
        while pages < args.max_pages:
            tags = query if cursor is None else f"{query} id:<{cursor}"
            posts = fetcher.fetch_posts(tags)
            pages += 1
            if not posts:
                break

            ids = []
            for p in posts:
                pid = p.get("id")
                if pid is None:
                    continue
                pid = int(pid)
                ids.append(pid)
                if pid in seen:
                    continue
                seen.add(pid)

            def prog():
                flush()

            o, s, f, a, _, _p = _download_batch(
                fetcher, [p for p in posts
                          if p.get("id") is not None and int(p["id"]) in seen],
                out_dir, args, manifest, set(), failed_ids, t0, base=ok,
                on_progress=prog)
            ok += o; skip += s; fail += f; n_ani += a

            if args.max_files and ok + skip >= args.max_files:
                # 不能直接 return —— 后面还要补漏、标记清单状态。
                # 用 break 跳出翻页循环，让统一的收尾逻辑处理。
                log(f"已到 --max-files {args.max_files}，停止。")
                break

            if not ids:
                break
            new_cursor = min(ids)
            if cursor is not None and new_cursor >= cursor:
                break
            cursor = new_cursor
            if len(posts) < PAGE_SIZE:
                break
            if pages % 10 == 0:
                log(f"  … 已扫描 {len(seen)} 条 / 下载 {ok} / 跳过 {skip}")
                flush()
    except KeyboardInterrupt:
        log("\n[已中断] 进度已保存。")
        log("  下次重跑会从断点继续，已下载的文件不会重复。")
        flush()
        return _report(ok, skip, fail, n_ani, out_dir, fetcher, t0)

    # ── 补漏：上次失败的再试一遍 ──
    if failed_ids and not args.dry_run:
        uniq = sorted(set(failed_ids))
        log(f"\n  补漏：重试 {len(uniq)} 个上次失败的文件…")
        still = []
        for pid in uniq:
            posts = fetcher.fetch_posts(f"id:{pid}")
            if not posts:
                still.append(pid)
                continue
            res, nb = download_one(fetcher, posts[0], out_dir)
            if res == "ok":
                ok += 1
                fail = max(0, fail - 1)
                fetcher.bytes_got += nb
                add_known_id(manifest, pid)
                log(f"  ✓ 补漏成功 id={pid} {human(nb)}")
            else:
                still.append(pid)
        failed_ids = still
        if still:
            log(f"  仍有 {len(still)} 个没成功，下次重跑会再试。")

    # 只有整轮跑完（没被中断、没被数量上限截断）才标记完整
    truncated = bool(getattr(args, "max_files", None)) and \
        (ok + skip >= getattr(args, "max_files"))
    if not still_leftover(failed_ids) and not truncated:
        manifest["complete"] = True
        manifest["newest_complete"] = True
        manifest["oldest_complete"] = True
        manifest.pop("capped", None)      # 全量下完了，限量标记作废
        log("  ✓ 已完整跑完一轮，清单标记为完整（下次可走增量）")
    elif truncated:
        # 被 --max-files 截断了：只下了最新的一段，老的还没碰
        manifest["complete"] = False
        manifest["newest_complete"] = True
        manifest["oldest_complete"] = False
        # 自己设的上限、也确实下够了 —— 这是「我只要这么多」，
        # 不是意外中断，所以记一笔，待办列表里就不再提醒了。
        manifest["capped"] = True
        log(f"  · 本次只下了最新的一批（上限 {args.max_files}），"
            "历史部分还没下")
        log("    下次想继续往更早的方向下：  --mode older")
    else:
        log("  ⚠ 还有失败的没补上，清单先不标记完整，下次会继续补")
    flush()
    # 正常跑完一轮就删掉断点文件 —— 它只在「意外中断」时才该留着。
    # 不删的话待办列表会一直显示「中途中断」，其实是被数量上限正常截断的。
    try:
        state_file.unlink()
    except Exception:
        pass
    _stash_failures(out_dir, tag, failed_ids)
    return _report(ok, skip, fail, n_ani, out_dir, fetcher, t0)


def still_leftover(failed_ids):
    return bool(failed_ids)


TASK_NAME = ".task.json"
TASK_DONE = "done"


def save_task(out_dir, tag, task):
    """把这次的任务参数存到单独的 .task.json。

    为什么不塞进清单：清单是「下过哪些 ID」，混进去容易互相干扰，
    单独放一个文件更干净，读起来也快。

    为什么要这个：之前续传只能记住评分下限，记不住「下多少个」和
    「按什么排序」。你选了「按评分下 2000 个」，中断后续传就变回按 ID 了。
    """
    d = Path(out_dir)
    try:
        d.mkdir(parents=True, exist_ok=True)
    except Exception:
        return
    task = dict(task or {})
    task["tag"] = tag
    task["updated"] = time.strftime("%Y-%m-%d %H:%M")
    try:
        (d / TASK_NAME).write_text(
            json.dumps(task, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def load_task(out_dir):
    """读任务参数。"""
    f = Path(out_dir) / TASK_NAME
    if not f.exists():
        return {}
    try:
        return json.loads(f.read_text(encoding="utf-8")) or {}
    except Exception:
        return {}


def clear_task(out_dir, tag, reason="done"):
    """任务做完（或你选了「不下了」）就标记掉，不再提醒。"""
    t = load_task(out_dir)
    if not t:
        # 以前这里直接 return —— 结果标签没有 .task.json 时（比如很早
        # 以前下的、或手动建的目录），选「折叠」什么都没发生：
        # 状态没记下来，主菜单照样提醒，u 里也捞不回来。
        # 现在补一个最小任务，保证折叠一定生效、也一定能恢复。
        t = {"tag": tag, "mode": "download"}
    t["tag"] = t.get("tag") or tag
    t["state"] = reason
    t["updated"] = time.strftime("%Y-%m-%d %H:%M")
    try:
        (Path(out_dir) / TASK_NAME).write_text(
            json.dumps(t, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


# 待办/续传列表里的「这件事是什么」短名。
# 手机上屏幕窄，写「补最新发布的」会折行，所以统一用两三个字。
MODE_SHORT = {
    "newer":  "补新",
    "older":  "补旧",
    "gaps":   "补漏",
    "rescan": "扫老图",
    "oldest": "正序",
    "retry":  "重试",
    "all":    "全量",
    # 主菜单用的键名跟清单里存的不一样，两个都得认，
    # 不然会直接把英文 update / download 打在列表上
    "update":   "补新",
    "download": "下载",
    "redl":     "补回",
}


def mode_short(t):
    """任务类型 → 短名。没记着（首次下载）就显示「下载」。"""
    m = (t or {}).get("mode") or ""
    return MODE_SHORT.get(m, "下载")


def goal_reached(manifest, mode):
    """这次任务的目标达成了吗？

    为什么不能一律看 complete：
      complete = 「从最新到最老整轮下到底」，只有全量下载才会 True。
      补新只追最新端，跑完后 newest_complete=True、但历史还有几十万张没下
      → complete 永远是 False → 待办列表一直显示「补新·还没下完」，
        明明这次的活干完了，却永远消不掉（真 bug）。

    各模式的目标本来就不一样，得分别判定：
      补新   → 追到最新端就算完（历史没下完是另一件事，归「补旧」管）
      补旧   → 补到最老端就算完
      补漏   → 中间那段扫完就算完
      扫老图/重试/补回 → 一次性动作，跑完就完
      下载/全量 → 两头都到头才算完
    """
    m = (mode or "").lower()
    if m in ("newer", "update"):
        return bool(manifest.get("newest_complete"))
    if m == "older":
        return bool(manifest.get("oldest_complete"))
    if m == "gaps":
        # gap_pos 为 None = 中间那段扫完了（没扫完会记着断点位置）
        return manifest.get("gap_pos") is None
    if m in ("rescan", "retry", "redl"):
        return True
    # 自己设了数量上限、也下够了 —— 这次的活干完了，别再挂待办。
    # 剩下的历史部分走「补旧」入口照样能下，只是不再天天提醒。
    if manifest.get("capped"):
        return True
    return bool(manifest.get("complete"))


# 状态说明也压成两三个字，跟 mode 拼成「补新·中断」这种一行放得下的形式
WHY_SHORT = {
    "中途中断": "中断",
    "还没下完": "未完",
    "上次没轮到": "待下",
    "整轮没跑完": "未完",
    "只下了最新一批，历史没下": "缺旧",
    "只下了较早一批，最新端没下": "缺新",
    "有断点文件": "中断",
}

# 短状态 → 完整说法。屏幕够宽时用完整版，窄了才退回 WHY_SHORT。
WHY_FULL = {
    "中断": "中途中断",
    "未完": "还没下完",
    "待下": "上次没轮到",
    "缺旧": "缺历史",
    "缺新": "缺最新",
}


def why_short(why):
    """长状态说明 → 短名。

    没在表里的（比如「扫到 1234 条时中断」）按关键词兜底，
    不然主菜单那行会被撑到折行 —— 细节进待办列表看就行。
    """
    if not why:
        return ""
    if why in WHY_SHORT:
        return WHY_SHORT[why]
    for kw, short in (("中断", "中断"), ("没跑完", "未完"),
                      ("没下完", "未完"), ("历史", "缺旧"),
                      ("最新", "缺新")):
        if kw in why:
            return short
    return why[:3]


_TERM_COLS = [0.0, 40]      # [取用时间, 列数]


def term_cols():
    """终端一行能放几列。拿不到就按手机竖屏 40 列算。

    缓存 3 秒：菜单一次要渲染上百行，每行都去问一次终端纯属浪费。
    """
    now = time.time()
    if _TERM_COLS[0] and now - _TERM_COLS[0] < 3.0:
        return _TERM_COLS[1]
    try:
        cols = max(30, shutil.get_terminal_size().columns)
    except Exception:
        cols = 40
    _TERM_COLS[0], _TERM_COLS[1] = now, cols
    return cols


def disp_width(s):
    """中文占两列，终端就是按这个算换行的。

    坑：不是所有 ord>127 的字符都占两列 ——
    「·」（U+00B7，Latin-1 补充区）在终端里只占 1 列，
    按 2 列算的话，每行会高估 1 列，54 列的屏上就会莫名折行。
    「─」「中」这些才是真·两列。
    """
    w = 0
    for c in s:
        o = ord(c)
        if o < 0x80 or 0xA0 <= o <= 0xFF:
            w += 1          # ASCII 和 Latin-1 补充（·、°这类）
        else:
            w += 2          # 中文、制表符、全角符号
    return w


def opt_rows(items, indent=2, gap=2, cols=None):
    """把「1) xxx」「2) xxx」这些选项按屏幕宽度排成几行。

    以前是直接拼成一整行 —— 在 54 列的手机屏上会超出，
    终端从**中间**断开，「3) 这次先不下」被挤到下一行，看着像排版坏了。
    现在改成一项一项往里塞，塞不下就换行，保证每个选项都完整。
    单项本身就比一行还宽的（比如带长括号说明的），单独占一行，
    让它自然折行，而不是跟别的选项挤在一起。
    """
    cols = cols or term_cols()
    pad = " " * indent
    rows, cur = [], ""
    for it in items:
        piece = it if not cur else " " * gap + it
        if not cur or disp_width(pad + cur + piece) <= cols:
            cur += piece
        else:
            rows.append(pad + cur)
            cur = it
    if cur:
        rows.append(pad + cur)
    return rows


def split_tail_paren(s):
    """把「正文（说明）」拆成 (正文, "（说明）")。

    只认**末尾**那一段括号 —— 中间的括号不动，拆了反而更碎。
    从后往前配对扫，所以「（a（b））」这种嵌套也认得。
    整句就是一个大括号时返回 (s, "")，拆了没意义。
    """
    if not (s.endswith("）") or s.endswith(")")):
        return s, ""
    depth = 0
    for i in range(len(s) - 1, -1, -1):
        c = s[i]
        if c in "）)":
            depth += 1
        elif c in "（(":
            depth -= 1
            if depth == 0:
                main = s[:i].rstrip()
                return (main, s[i:]) if main else (s, "")
    return s, ""


def opt_lines(key, label, value="", indent=2, cols=None):
    """外壳：统一去掉行尾空格（折行断点上会留下，看着像没贴紧）。"""
    return [r.rstrip() for r in
            _opt_lines_raw(key, label, value=value, indent=indent, cols=cols)]


def _opt_lines_raw(key, label, value="", indent=2, cols=None):
    """渲染一个菜单选项，放不下就把后半截整体挪到第二行。

    以前是整行拼好再打印，超出屏幕时终端从**中间**硬断 ——
    「（不再提醒，主菜单按 u 可恢复）」被撕成两半，读都读不通。
    现在按这个顺序让位：
      ① 一行放得下 → 原样一行
      ② 带了当前值的（设置菜单那种）→ 值整体挪到第二行
      ③ 末尾有括号说明的 → 括号整体挪到第二行
    挪下去的那行跟正文左对齐，括号保持完整的一块。
    """
    cols = cols or term_cols()
    head = " " * indent + f"{key}) "
    inner = " " * len(head)          # 第二行的缩进，对齐到正文起始列
    full = head + label + ("    " + value if value else "")

    if disp_width(full) <= cols:
        return [full]
    # 名称列是补齐到固定宽度的（设置菜单），值挪到第二行后
    # 第一行末尾会留一串空格 —— 看着像没贴紧，统一去掉
    label = label.rstrip()

    out = []
    if value:
        # 有当前值：标题一行，值一行（值自己还可能再折）
        first = head + label
        out.extend(wrap_disp(label, indent=len(head), cols=cols)
                   if disp_width(first) > cols else [first])
        out.extend(wrap_disp(value, indent=len(head), cols=cols))
        return out

    main, paren = split_tail_paren(label)
    if paren:
        first = head + main
        out.extend(wrap_disp(main, indent=len(head), cols=cols)
                   if disp_width(first) > cols else [first])
        out.extend(wrap_disp(paren, indent=len(head), cols=cols)
                   if disp_width(inner + paren) > cols
                   else [inner + paren])
        return out

    # 没有可拆的位置，整段折行（不在中途撕开）
    return wrap_disp(label, indent=len(head), cols=cols) or [head + label]


def log_opt(key, label, value="", indent=2):
    """opt_lines 的便捷版，直接打印出来。"""
    for r in opt_lines(key, label, value=value, indent=indent):
        log(r)


def pad_disp(s, w, align="left"):
    """按**显示宽度**填充，不是按字符个数。

    坑：%-20s 这种写法数的是字符数，但中文一个字占两列。
    拿它排版中文表头就会错位 ——「标签」按 2 个字符算、实际占 4 列，
    后面的列全跟着歪。这里按 disp_width 补空格，中文西文混排才对齐。
    """
    pad = max(0, w - disp_width(s))
    return s + " " * pad if align == "left" else " " * pad + s


def clip_disp(s, w):
    """按**显示宽度**截断，超出的部分用 … 收尾。

    标签名没边没沿（多词标签 dressed_shadow_(meme) 就有 22 列），
    写死宽度排版时一超就把整行顶出屏幕。
    """
    if disp_width(s) <= w:
        return s
    if w <= 1:
        return "…"[:w]
    out = ""
    for ch in s:
        if disp_width(out + ch) > w - 1:
            break
        out += ch
    return out + "…"


def box_top(label, indent=2):
    """框线上边：┌─ 标题 ────────，右边那串 ─ 按屏幕宽度补齐。

    以前写死 18 个 ─（占 36 列），加上标题就冲到 60 多列，
    在 54 列的手机屏上每条框线都折成两行，看着像排版坏了。
    """
    cols = term_cols()
    head = " " * indent + "┌─ " + label + " "
    # 「─」也是全角、占 2 列，所以个数要再除以 2 ——
    # 不然右边那串会撑到两倍宽，框线自己反倒成了超宽行
    room = max(1, (cols - disp_width(head)) // 2)
    return head + "─" * room


def box_bottom(indent=2):
    """框线下边，宽度铺满。"""
    return " " * indent + "└" + "─" * max(2, (term_cols() - indent - 1) // 2)


KEEP_BEFORE = "）)，。、；：！？」』”’%）]"

def wrap_disp(s, indent=2, cols=None):
    """把一长句按显示宽度折成几行，不在中途硬撕。

    中文没有空格，不能按 word 拆 —— 就按显示宽度一刀一刀切，
    切出来的行都保证 <= cols。

    但纯按宽度切会把「）」「，」这类标点孤零零甩到下一行开头，
    读着很别扭。所以碰到这些字符时，把前一个字一起挪下去，
    保证标点永远跟着它前面的内容走。
    """
    cols = cols or term_cols()
    width = cols - indent
    if width < 12:
        return [" " * indent + s]
    pad = " " * indent
    out, cur = [], ""
    for i, ch in enumerate(s):
        nxt = s[i + 1] if i + 1 < len(s) else ""
        if disp_width(cur) + disp_width(ch) > width:
            if (ch in KEEP_BEFORE or nxt in KEEP_BEFORE) and len(cur) >= 2:
                # 别让标点独占下一行行首：前一个字符跟着一起下去。
                # 前瞻一位是为了「…可恢|复）」这种情况 ——
                # 光看当前字「复」不知道后面跟着「）」，照样会把它甩下去
                out.append(pad + cur[:-1])
                cur = cur[-1] + ch
                continue
            out.append(pad + cur)
            cur = ""
        cur += ch
    if cur:
        out.append(pad + cur)
    return out or [pad]


def hr(ch="─"):
    """一条刚好铺满屏幕的分隔线。

    坑：以前到处写 "─" * 52，但「─」占 2 列 ——
    52 个就是 104 列宽，在 54 列的手机屏上每条都折成两行，
    看着像排版坏了。所以按实际列数算字符个数。

    再留 1 列余量：正好铺满时，部分终端会把光标挤到下一行，
    看起来凭空多出一个空行。宁可短一丁点。
    """
    n = max(8, term_cols() // (2 if ord(ch) > 127 else 1) - 1)
    return ch * n


# ── UI：颜色 / 清屏 / 单行进度 ────────────────────────────────
# 三条原则：
#   ① 只有 TTY 才上颜色和清屏 —— 重定向到文件时自动退回纯文本
#   ② 下载进度压成一行原地刷新，不再往屏幕上刷几百行历史
#   ③ 只给成功/失败/警告/标题上色，正文保持原色，避免花屏
_UI = {"tty": False, "color": False, "clear": False,
       "verbose": False, "keys": False, "pause": True, "ctx": {}}

_ROLE = {"ok": "32", "err": "31", "warn": "33",
         "title": "36", "dim": "90", "acc": "35"}


def ui_init(no_color=False, no_clear=False, verbose=False, keys=False,
            pause=True):
    """在 main() 里调一次。非 TTY 自动退化（日志/管道场景不画花）。"""
    try:
        _UI["tty"] = bool(sys.stdout.isatty())
    except Exception:
        _UI["tty"] = False
    _UI["color"] = bool(_UI["tty"] and not no_color
                        and not os.environ.get("NO_COLOR"))
    _UI["clear"] = bool(_UI["tty"] and not no_clear)
    _UI["verbose"] = bool(verbose)
    # 单键模式：只做单字符选项，遇到输入法异常会自动退回行模式
    _UI["keys"] = bool(keys and _UI["tty"])
    # 关掉「按回车继续」：输出会被下一屏冲掉，适合不在乎中间过程的人
    _UI["pause"] = bool(pause)


def c(text, role=""):
    """给一段文字上色。没开颜色或角色未知就原样返回。"""
    code = _ROLE.get(role)
    if not (_UI["color"] and code):
        return text
    return "\033[%sm%s\033[0m" % (code, text)


def _read_key():
    """读一个按键（cbreak，无需回车）。读不到返回 None。

    只在真终端里用；某些输入法/软键盘会吞字符或一次送多个字节，
    读到 None 时调用方会退回行模式，不会把人卡死。
    """
    if not (_UI["tty"] and _UI["keys"]):
        return None
    try:
        if not sys.stdin.isatty():
            return None
        import termios
        import tty
        fd = sys.stdin.fileno()
        old = termios.tcgetattr(fd)
        try:
            tty.setcbreak(fd)
            return sys.stdin.read(1)
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old)
    except Exception:
        return None


def ui_clear():
    """清屏。非 TTY 时什么都不做 —— 日志要保持完整。"""
    if _UI["clear"]:
        sys.stdout.write("\033[H\033[2J")
        sys.stdout.flush()


def ui_set_ctx(out=None, cfg=None, workers=1):
    """顶部状态栏要显示的内容。"""
    _UI["ctx"] = {"out": str(out or ""),
                  "speed": (cfg or {}).get("speed", "safe"),
                  "workers": int(workers or 1)}


def ui_ctx_line():
    """把家目录缩成 ~，手机上少占几列。"""
    ctx = _UI["ctx"]
    if not ctx:
        return ""
    out = ctx.get("out") or ""
    try:
        home = str(Path.home())
        if home and out.startswith(home):
            out = "~" + out[len(home):]
    except Exception:
        pass
    return "%s · %s · workers %d" % (out, ctx.get("speed", ""),
                                     ctx.get("workers", 1))


def _bar(frac, width):
    """ASCII 进度条：不用 █/░ —— 那两个字符在部分终端宽度不一致，
    会和 disp_width 的估算打架，把整行顶乱。"""
    width = max(4, int(width))
    filled = int(round(max(0.0, min(1.0, frac)) * width))
    return "[" + "#" * filled + "." * (width - filled) + "]"


def _dur(sec):
    if sec is None or sec != sec:
        return "?"
    sec = max(0, int(sec))
    if sec < 60:
        return "%d秒" % max(1, sec)
    if sec < 3600:
        return "%d分" % (sec // 60)
    if sec < 86400:
        return "%d时%d分" % (sec // 3600, sec % 3600 // 60)
    return "%d天%d时" % (sec // 86400, sec % 86400 // 3600)


def progress_text(done, total, nbytes, elapsed, fail=0, cols=None):
    """下载进度那一行。

    做法：先把「除进度条以外的部分」拼好，剩下的列数才给进度条，
    拼完再按实际显示宽度校验一次 —— 保证任何屏宽都不折行
    （折行之后 \r 只回退一行，屏幕会一行行往上堆）。
    """
    # 宽度由调用方传进来，保证「算宽度」和「裁剪」用的是同一个值。
    # 之前两处各调一次 term_cols()，缓存抖动时一个拿到 60、一个拿到 58，
    # 结果 ETA 尾巴被裁成 "…"（实测踩过）。
    # 目标宽度 = 屏宽 - 1（留最后一列，避免终端自动折行）
    cols = max(20, (cols or term_cols()) - 1)
    rate = (nbytes / elapsed) if elapsed > 0.5 else 0
    rate_s = "%s/s" % human(int(rate))
    head = "%d/%s" % (done, total if total else "?")
    if not total or total <= 0:
        for cand in ("%s  %s  %s 失败" % (head, rate_s, fail) if fail
                     else "%s  %s" % (head, rate_s),
                     "%s  %s" % (head, rate_s),
                     rate_s):
            if disp_width(cand) <= cols:
                return cand
        return rate_s
    pct = done * 100.0 / total
    pct_s = ("%.1f%%" % pct) if pct < 10 else ("%d%%" % int(pct))
    eta = elapsed / done * max(0, total - done) if done > 0 else None
    eta_s = "ETA " + _dur(eta)
    fail_s = " %d 失败" % fail if fail else ""
    # ① 全信息：条 + 百分比 + 速率 + ETA
    tail = "  %s  %s  %s%s" % (pct_s, rate_s, eta_s, fail_s)
    # _bar 自带一对中括号（再占 2 列），所以这里要减 3 而不是 1
    room = cols - disp_width(head) - disp_width(tail) - 3
    if room >= 4:
        return "%s %s%s" % (head, _bar(pct / 100.0, min(24, room)), tail)
    # ② 去掉速率/ETA，只留条 + 百分比
    tail = "  %s" % pct_s
    room = cols - disp_width(head) - disp_width(tail) - 3
    if room >= 4:
        return "%s %s%s" % (head, _bar(pct / 100.0, min(20, room)), tail)
    # ③ 窄屏：条和 ETA 都放弃
    for cand in ("%s  %s  %s" % (head, pct_s, eta_s),
                 "%s  %s" % (head, pct_s),
                 pct_s):
        if disp_width(cand) <= cols:
            return cand
    return pct_s


def progress_write(text):
    """原地刷新一行。非 TTY 返回 False，让调用方改走逐行输出。

    传进来的必须是「已按显示宽度裁好的**纯文本**」：带 \\033[..m 的串
    不能直接量宽度（转义字符会被算成可见列），上色后再裁就会把
    末尾裁成 "…"（这个坑实测踩过两次）。
    """
    if not _UI["tty"]:
        return False
    sys.stdout.write("\r" + text + "\033[K")
    sys.stdout.flush()
    return True


def progress_end():
    if _UI["tty"]:
        sys.stdout.write("\n")
        sys.stdout.flush()


def ui_main_header(cfg):
    """主菜单抬头：标题 + 一行上下文。"""
    ui_clear()
    log(hr("="))
    log("   " + c("Gelbooru 下载器", "title")
        + c("   图片 + 视频 全收 · 安全优先", "dim"))
    line = ui_ctx_line()
    if line:
        log("   " + c(line, "dim"))
    log(hr("="))


def pick_pending_layout(rows, cols=None):
    """整个待办列表统一用一档排版。

    不能每行各算各的 —— 那样同一列里会出现
    「这行显示完整、那行被压缩」的参差感，反而更难受。
    所以先拿全部行去试，找「所有行都放得下」的最宽那一档。
    rows 每项：(name, have, mode, why_short)
    """
    cols = cols or term_cols()
    lead = 7  # "    a) " 前缀的宽度
    for tagw, numfmt, use_full in ((20, "已下 %d 张", True),
                                   (18, "已下 %d 张", True),
                                   (14, "%d张", True),   # 标签全名 + 状态全称
                                   (14, "%d张", False),
                                   (10, "%d张", False),
                                   (8, "%d张", False)):
        ok = True
        for name, have, mode, why in rows:
            w = WHY_FULL.get(why, why) if use_full else why
            # 翻译要在算宽度**之前**做：download 是 8 列，「下载」只有 4 列，
            # 拿英文去算会把档位压窄，中文实际放得下却用了紧凑档
            tail = MODE_SHORT.get(mode, mode or "") + ("·" + w if w else "")
            body = "%-*s %s  %s" % (tagw, name[:tagw], numfmt % have, tail)
            if lead + disp_width(body) > cols:
                ok = False
                break
        if ok:
            return (tagw, numfmt, use_full)
    return (10, "%d张", False)


def pending_line(key, name, have, mode, why="", layout=None):
    """待办里的一行。**按终端宽度自适应**，不写死一个猜测值。

    宽屏（横屏 / 字号调小）显示完整：

        a) blue_archive     已下 829 张  补新·中途中断

    窄屏（竖屏）自动收紧，尽量一行放下：

        a) blue_archive   829张  补新·中断

    实在放不下也不会硬砍到看不懂 —— 宁可让终端折行，
    也不把标签名截成认不出的样子。
    思路是「从宽到窄试三种排版，第一个放得下的就用」；
    也可以由 pick_pending_layout 先给整个列表定好一档再传进来（layout），
    避免同一列里宽窄不一。
    key 传空字符串就不带字母编号（主菜单的提示行用）。
    """
    prefix = ("    %s) " % key) if key else "     "
    full = WHY_FULL.get(why, why)
    # 调用方传进来的是清单里存的原始值（download / update …），
    # 这里统一翻成中文；认不出的才原样显示
    mode = MODE_SHORT.get(mode, mode or "")
    if layout is None:
        pl = disp_width(prefix)
        for tagw, numfmt, w in ((20, "已下 %d 张", full),
                                (14, "%d张", why),
                                (10, "%d张", why),
                                (8, "%d张", why)):
            tail = mode + ("·" + w if w else "")
            body = "%-*s %s  %s" % (tagw, name[:tagw], numfmt % have, tail)
            if pl + disp_width(body) <= term_cols():
                break
        return prefix + body
    tagw, numfmt, use_full = layout
    w = full if use_full else why
    tail = mode + ("·" + w if w else "")
    return prefix + "%-*s %s  %s" % (tagw, name[:tagw], numfmt % have, tail)


def _task_line(t):
    """把任务参数写成一行人话。"""
    if not t:
        return ""
    bits = []
    cap = t.get("cap")
    if cap:
        bits.append(f"目标 {cap} 个")
    else:
        bits.append("不限量")
    if t.get("sort") == "score":
        bits.append("按评分")
    if t.get("min_score") is not None:
        bits.append(f"评分≥{t['min_score']}")
    mode = t.get("mode")
    if mode and mode != "newer":
        # 统一走 MODE_SHORT —— 这里要是自己写一份映射，
        # download / update / rescan 就会漏掉，直接把英文打在列表上
        bits.append(mode_short(t))
    return " · ".join(bits)


# --------------------------------------------------------------------------- #
# 批量任务队列 —— 一次选了多个标签时，记住「还剩哪几个没轮到」
# --------------------------------------------------------------------------- #
#
# 为什么需要：主循环是 for tag in args.tags 顺序跑的，
# 第一个标签跑到一半 Ctrl+C（或切后台被杀），整个程序就退出了 ——
# 剩下的标签**一次都不会被执行**，而它们既没有 .dl_state.json、
# 清单又是 complete=True，所以连待办里都不显示，等于凭空消失。
#
# 队列文件记下这批还没跑到的标签，中断后重进能在待办里看到它们。

BATCH_QUEUE = ".batch_queue.json"


def save_batch_queue(root, tags, info=None):
    """开跑前把整批标签记下来。单标签不用记（.dl_state.json 够了）。"""
    root = Path(root)
    try:
        root.mkdir(parents=True, exist_ok=True)
        (root / BATCH_QUEUE).write_text(json.dumps({
            "tags": [safe_name(t) for t in tags],
            "mode": (info or {}).get("mode") or "",
            "min_score": (info or {}).get("min_score"),
            "speed": (info or {}).get("speed") or "safe",
            "started": time.time(),
        }, ensure_ascii=False))
    except Exception:
        pass


def pop_batch_queue(root, tag):
    """跑完（或中断）一个，就从队列里划掉一个。"""
    root = Path(root)
    qf = root / BATCH_QUEUE
    if not qf.exists():
        return
    try:
        q = json.loads(qf.read_text(encoding="utf-8"))
        tags = [t for t in q.get("tags", []) if t != safe_name(tag)]
        if tags:
            q["tags"] = tags
            qf.write_text(json.dumps(q, ensure_ascii=False))
        else:
            qf.unlink()
    except Exception:
        pass


def clear_batch_queue(root):
    """整批跑完，队列作废。"""
    try:
        qf = Path(root) / BATCH_QUEUE
        if qf.exists():
            qf.unlink()
    except Exception:
        pass


def load_batch_queue(root):
    """读出还没轮到的标签。没有就返回 None。"""
    try:
        qf = Path(root) / BATCH_QUEUE
        if not qf.exists():
            return None
        q = json.loads(qf.read_text(encoding="utf-8"))
        if not q.get("tags"):
            return None
        return q
    except Exception:
        return None


def load_pending(root):
    """列出所有「没下完」的标签，带上任务参数。"""
    root = Path(root)
    out = []
    if not root.exists():
        return out
    for d in sorted(root.iterdir()):
        if not d.is_dir():
            continue
        # 备份目录（.manifest_backup）不是标签，别当标签扫进去
        if d.name.startswith("."):
            continue
        mf = d / MANIFEST_NAME
        if not mf.exists():
            continue
        try:
            m = json.loads(mf.read_text(encoding="utf-8"))
        except Exception:
            continue
        # 残留清理：以前的版本跑完没删 .dl_state.json，
        # 导致一直显示「中途中断」。清单已标完整 = 早就下完了，顺手清掉。
        st0 = d / ".dl_state.json"
        if st0.exists():
            try:
                if m.get("complete"):
                    st0.unlink()
            except Exception:
                pass

        # 做完的 / 你选了「不下了」的，不再提醒
        t = load_task(d)
        if t.get("state") in (TASK_DONE, "ignored"):
            continue
        # 补旧(older)和查漏(gaps)不进待办 —— 那是你主动发起的一次性动作，
        # 一次几小时，进了待办会把列表占死几个月。
        # 想继续就再走一次「补旧」入口，它会从断点接着走。
        if (t.get("mode") or "") in ("older", "gaps"):
            continue
        have = len(known_ids(m))
        st = d / ".dl_state.json"
        if st.exists():
            why = "中途中断"
            unfinished = True
        else:
            why = ""
            unfinished = False
        # 按「这次任务的目标」判断，不能一律看 complete：
        # 补新跑完后 newest_complete=True（历史没下完归补旧管），
        # 若这里还看 complete，补新做完也会一直挂在待办里消不掉。
        if not goal_reached(m, t.get("mode")):
            unfinished = True
            if not why:
                why = "还没下完"
        if not unfinished:
            continue
        out.append((d.name, have, why, mode_short(t)))

    # 批量队列：上次中断时还没轮到的标签，也得进待办
    # 不然它们既没有 .dl_state.json、清单又是 complete=True，
    # 就彻底消失不见了 —— 连个提醒都没有。
    q = load_batch_queue(root)
    if q:
        # 补旧/补漏是一次性动作，不占待办（跟上面保持一致）
        if (q.get("mode") or "") not in ("older", "gaps", "rescan"):
            seen = {n for n, _, _, _ in out}
            for name in q.get("tags", []):
                if name in seen:
                    continue
                d = root / name
                try:
                    t = load_task(d)
                    if t.get("state") in (TASK_DONE, "ignored"):
                        continue
                    have = 0
                    mf = d / MANIFEST_NAME
                    if mf.exists():
                        have = len(known_ids(json.loads(
                            mf.read_text(encoding="utf-8"))))
                except Exception:
                    t, have = {}, 0
                # 队列里记的 mode 是一次批量发起时的方式（补新/下载…）
                out.append((name, have, "上次没轮到",
                            mode_short(q)))
    return out


def build_resume_args(cfg, tags):
    """按 .task.json 里记的参数直接开下，不再问一遍。

    数量、排序、评分下限都沿用上次的 ——
    你选了「按评分下 2000 个」，续传就还是按评分下 2000 个。
    """
    out = cfg.get("out_dir") or default_out_dir()
    root = Path(out)

    class A:
        pass
    args = A()
    args.tags = list(tags)
    args.out = out
    args.api_key, args.user_id = cfg.get("api_key", ""), cfg.get("user_id", "")
    args.media = "all"
    args.ratings = None
    args.exclude = []
    args.only = []
    args.speed = cfg.get("speed", "safe")
    args.delay = None
    args.proxy = cfg.get("proxy", "") or None
    args.fresh = False
    args.mode = None
    args.max_files = None
    args.max_pages = 20000
    args.incremental = False
    args.dry_run = False
    args.tags_file = None
    args.redownload = False
    args.verify = False
    args.status = False
    args.diagnose = False
    args.inherit_query = True
    args.min_score = None
    args.sort_by = "id"
    args.plan = {}

    for t in tags:
        td = load_task(root / t)
        mode = td.get("mode")
        cap = td.get("cap")
        sort = td.get("sort") or "id"
        ms = td.get("min_score")
        args.plan[t] = (mode, cap, sort)
        # 评分下限：任务里记了就用，没记就从清单读
        # （不然查询条件对不上，清单会作废导致全量重扫）
        if ms is None:
            mf = root / t / MANIFEST_NAME
            try:
                if mf.exists():
                    ms = (json.loads(mf.read_text(encoding="utf-8"))
                          or {}).get("min_score")
            except Exception:
                pass
        if ms is not None and args.min_score is None:
            args.min_score = ms
    return args


# 标签大小分档（按已下载数）—— 所有界面统一用这一套
# 大标签一次几小时，不该被默认项带着跑，也不该占死小标签的编号
SMALL_MAX = 5000        # ≤5000   → 小标签
GAP_BIG_MIN = 30000     # >30000  → 大标签（中间是中标签）
PENDING_BIG_MIN = SMALL_MAX
# 短码字母：三档界面 a小/b中/c大；两档界面 a小/A大
# （待办、补新、补旧、扫老图、补回都是两档，只有补漏是三档）


def ask_resume(root):
    """打开时先看有没有没做完的，问下不下。

    分成两区：
      a1 a2 a3… = 小标签（断了可以续，几分钟到一小时）
      A1 A2 A3… = 大标签（长期提醒，不着急，一般要筛选后再下）

    默认只下小标签 —— 不然回车一下就把大标签也开了，跑几小时。
    """
    pend = load_pending(root)
    if not pend:
        return None

    small = [x for x in pend if x[1] < PENDING_BIG_MIN]
    big = [x for x in pend if x[1] >= PENDING_BIG_MIN]
    small.sort(key=lambda x: x[1])
    big.sort(key=lambda x: -x[1])

    ui_clear()
    log(hr())
    log("   有没下完的")
    log(hr())

    # 小写 a = 小标签，大写 A = 中/大标签；数字从 1 起，不设上限
    cmap, shown = {}, []
    # 整列统一档位：先按最宽那一行定，免得行与行之间宽窄不一
    lay = pick_pending_layout(
        [(n, h, m, why_short(w)) for n, h, w, m in pend])
    # 大标签在上、小标签在下 —— 跟其它列表一个顺序（别的地方也是 A 在上）
    if big:
        log("\n  中/大标签（>5000 个）：")
        for i, (name, have, why, mode) in enumerate(big, 1):
            code = "A%d" % i
            cmap[code] = name
            shown.append(code)
            log(pending_line(code, name, have, mode, why_short(why), lay))
    if small:
        log("\n  小标签（≤5000 个）：")
        for i, (name, have, why, mode) in enumerate(small, 1):
            code = "a%d" % i
            cmap[code] = name
            shown.append(code)
            log(pending_line(code, name, have, mode, why_short(why), lay))

    # 选项按屏幕宽度自动分行 —— 写死成一整行的话，
    # 54 列的屏上终端会从中间断开，看着像排版坏了
    # 每个选项单独一行：合并排版虽然省行数，但在窄屏上容易把
    # 长选项（比如带括号说明的「折叠」）从中间撕开，看着比多两行还难受。
    log("")
    for _k, _o in (("1", "只下小标签（%d 个）" % len(small)),
                   ("2", "全部下（%d 个）" % len(pend)),
                   ("3", "这次先不下"),
                   ("4", "折叠（不再提醒，主菜单按 u 可恢复）")):
        log_opt(_k, _o)
    log("  填短码挑着下，比如 a1 A2；直接回车 = 只下小标签")

    while True:
        raw = (ask_nav("下哪些？") or "").strip()
        if raw in (BACK, HOME):
            return HOME
        if raw == "" or raw == "1":
            if not small:
                log("  ⚠ 没有小标签。想下大标签的话填短码，比如 A1")
                continue
            return [n for n, _, _, _ in small]
        if raw == "2":
            return [n for n, _, _, _ in pend]
        if raw == "3":
            return "SKIP"
        if raw == "4":
            for name, _, _, _ in pend:
                clear_task(Path(root) / name, name, "ignored")
            log("\n  好，这些先折叠起来，不再提醒。")
            log("  想恢复的话：回主菜单，按 u")
            pause()
            return "SKIP"

        # 短码：a1 / A2 / a1-a3 / 混着填都行
        idxs, okp = parse_codes(raw, shown)
        if not okp or not idxs:
            rng = []
            if small:
                rng.append("a1~a%d" % len(small))
            if big:
                rng.append("A1~A%d" % len(big))
            log("  ⚠ 没认出来。可填：" + "  ".join(rng)
                + "（区间也行，比如 a1-a3）")
            continue
        return list(dict.fromkeys(cmap[shown[i]] for i in idxs))


def rename_to_id(root, dry_run=False, tags=None):
    """把旧格式 ID_md5.ext 统一改成纯 ID.ext。

    tags：只改这几个标签（None = 全部标签）。跟「改名为 标签_ID」合并到
    同一入口后，改名可以只挑几个标签做，不用每次全盘扫。

    为什么要这个：文件名现在就是 G 站帖子 ID，方便拿去搜同标签的图。
    已经下过的旧文件还是 ID_md5 格式，看着不统一。

    安全性：
    - 只改「ID_xxx.ext」这种，其他乱七八糟的文件名不动
    - 目标名已存在就跳过（不会覆盖）
    - .part 半成品跳过
    - 隐藏文件（清单、任务文件）跳过
    - 默认先预览，确认了才真改

    注意：图片视频动画**全都改**，不区分格式 —— 视频、GIF、
    ugoira(zip) 也一样，看到喜欢的直接拿 ID 去 G 站搜就行。
    """
    root = Path(root)
    _only = set(tags) if tags else None
    if not root.exists():
        log(f"  ⚠ 目录不存在：{root}")
        return 0, 0, []
    renamed = skipped = 0
    problems = []
    for d in sorted(root.iterdir()):
        if not d.is_dir():
            continue
        # 备份目录（.manifest_backup）不是标签，别当标签扫进去
        if d.name.startswith("."):
            continue
        if _only is not None and d.name not in _only:
            continue                           # 只改选中的标签
        for f in sorted(d.iterdir()):
            if not f.is_file() or f.name.startswith("."):
                continue
            if f.suffix.lower() == ".part":
                continue
            pid = id_of(f.name)
            if pid is None:
                continue                       # 名字不是 ID 开头，不动
            target = d / f"{pid}{f.suffix}"
            if f.name == target.name:
                continue                       # 已经是纯 ID 了
            if "_" not in f.stem:
                continue                       # 不是 ID_xxx 格式，不动
            if target.exists():
                # 新旧两份都在：删掉旧的那个，留纯 ID 的
                try:
                    if not dry_run:
                        f.unlink()
                    renamed += 1
                except Exception as e:
                    problems.append((f.name, str(e)))
                continue
            try:
                if not dry_run:
                    f.rename(target)
                renamed += 1
            except Exception as e:
                skipped += 1
                problems.append((f.name, str(e)))
    return renamed, skipped, problems


# --------------------------------------------------------------------------- #
# 存档清单 —— 区分「已归档到云盘」和「没下完」，避免重复下载
# --------------------------------------------------------------------------- #


# --------------------------------------------------------------------------- #


# --------------------------------------------------------------------------- #
# 导航：b = 上一步，q = 回主菜单。用哨兵值在步骤之间传递。
# --------------------------------------------------------------------------- #


# ─────────────────────────────────────────────────────────────
# 导出：改成「标签_ID」+ 搬到临时文件夹，为压缩上传做准备
# ─────────────────────────────────────────────────────────────


def _rename_pick_and_go(root, do_rename, what):
    """改名向导的公共后半段：挑标签 → 预览 → 确认 → 改。

    两种改名（标签_ID / 纯 ID）只是 do_rename 不同，挑标签和确认这套
    流程完全一样，所以抽出来共用，避免改一处漏一处。
    """
    # 先问范围：全部标签 还是 挑几个。挑的话才进短码列表
    sc = menu("\n改哪些标签？", [("全部标签", "all"), ("挑几个", "pick"),
                                  ("返回设置", "back")], default="1")
    if sc in (BACK, HOME) or sc == "back":
        return
    if sc == "all":
        # 走 scan_tags，跟「挑几个」同一套口径：没清单的文件夹不算标签
        picked = [t[0] for t in scan_tags(root)]
        if not picked:
            log("\n  还没有任何标签（没有清单的文件夹不算）。")
            pause()
            return
        total = sum(1 for t in picked
                    for f in (root / t).iterdir()
                    if f.is_file() and not f.name.startswith("."))
        log("\n  共 %d 个标签、%d 个文件。" % (len(picked), total))
    else:
        r = _pick_tags_ui(root, "改名", "")
        if r in ("HOME", "BACK") or r is None:
            return
        picked = r[0]

    n, skip, probs = 0, 0, []
    for t in picked:
        a, b, cc = do_rename(root, [t], dry_run=True)
        n += a; skip += b; probs += cc
    if n == 0:
        log("")
        for _l in wrap_disp("这些标签的文件已经都是 %s 格式了，不用改。" % what):
            log(_l)
        pause()
        return

    ui_clear()
    log(hr())
    log("  会把 %d 个文件改成 %s 格式" % (n, what))
    log(hr())
    if skip:
        log("  （有 %d 个会跳过：目标名已存在或认不出 ID）" % skip)
    for _l in wrap_disp("只改文件名，不移动、不删除、不改内容。"):
        log(_l)
    v = (ask_nav("确定改？填 y 才改，别的都算取消", "") or "").strip().lower()
    if v not in ("y", "yes"):
        log("\n  已取消，什么都没动。")
        pause()
        return
    # 真动手之前才上锁 —— 前面选格式挑标签那阵子不占着锁
    if not acquire_lock_or_die(root, why="改名"):
        log("\n  已取消，什么都没动。")
        pause()
        return
    n2, skip2, probs2 = do_rename(root, picked, dry_run=False)
    log("\n  ✓ 改了 %d 个" % n2)
    if probs2:
        log("  ⚠ %d 个没改成：" % len(probs2))
        for nm, err in probs2[:5]:
            log("     %s  %s" % (nm, err))
    pause()


def rename_file_wizard(cfg):
    """设置里的「改文件名」—— 标签_ID / 纯 ID 两种格式共用入口。

    原来分两个菜单项（统一文件名为 ID、改名为 标签_ID），其实都是改文件名，
    而且两者互为反向：1) 加标签前缀，2) 把前缀和 md5 尾巴都去掉。
    合成一项更好找，也少占一个编号。
    """
    out = cfg.get("out_dir") or default_out_dir()
    root = Path(out)
    ui_clear()
    log(hr())
    log("   改文件名")
    log(hr())
    log("\n  1) 改成 标签_ID")
    for _l in wrap_disp("14833493.jpg → spy_x_family_14833493.jpg", indent=5):
        log(_l)
    for _l in wrap_disp("导出平铺到一个文件夹时，一眼看出属于哪个标签",
                        indent=5):
        log(_l)
    log("\n  2) 改成 纯 ID")
    for _l in wrap_disp("spy_x_family_14833493.jpg → 14833493.jpg", indent=5):
        log(_l)
    for _l in wrap_disp("把标签前缀和 md5 尾巴都去掉（跟 1) 互为反向）",
                        indent=5):
        log(_l)
    log("")
    c = menu("改成哪种？", [("改成 标签_ID", "tag"), ("改成 纯 ID", "id"),
                            ("返回设置", "back")], default="1")
    if c in (BACK, HOME) or c == "back":
        return

    if c == "tag":
        for _l in wrap_disp("⚠ 改完脚本照样能认（标签_ID 也能读出 ID），"
                            "但你自己手动操作时要注意别再按数字排序。"):
            log(_l)
        log("")
        do_rename = (lambda r, ps, dry_run=False:
                     rename_to_tag_id(r, ps, dry_run=dry_run))
        what = "「标签_ID」"
    else:
        for _l in wrap_disp("文件名就是 G 站帖子 ID，拿去 "
                            "gelbooru.com/index.php?page=post&s=view&id=<文件名> "
                            "能看到完整标签，顺着找类似的。"):
            log(_l)
        log("")
        do_rename = (lambda r, ps, dry_run=False:
                     rename_to_id(r, dry_run=dry_run, tags=ps))
        what = "纯 ID"

    _rename_pick_and_go(root, do_rename, what)


# --------------------------------------------------------------------------- #
# 存档清单 —— 区分「已归档到云盘」和「没下完」，避免重复下载
# --------------------------------------------------------------------------- #


# --------------------------------------------------------------------------- #


# --------------------------------------------------------------------------- #
# 导航：b = 上一步，q = 回主菜单。用哨兵值在步骤之间传递。
# --------------------------------------------------------------------------- #


# ─────────────────────────────────────────────────────────────
# 导出：改成「标签_ID」+ 搬到临时文件夹，为压缩上传做准备
# ─────────────────────────────────────────────────────────────


def find_resumable(root):
    """找出没下完的标签（上次关掉软件中断的）。

    两种都算没下完：
      1. 有 .dl_state.json   —— 下载过程中断了
      2. 清单里 complete 是 False —— 整轮没跑完

    返回 [(标签名, 已下载数, 状态说明, 任务类型短名), ...]
    """
    root = Path(root)
    if not root.exists():
        return []
    out = []
    for d in sorted(root.iterdir()):
        if not d.is_dir():
            continue
        # 备份目录（.manifest_backup）不是标签，别当标签扫进去
        if d.name.startswith("."):
            continue
        state = d / ".dl_state.json"
        mfile = d / MANIFEST_NAME
        have = 0
        why = ""
        unfinished = False
        # 任务参数提前读 —— 判断「目标达成没」和过滤都要用
        _t = load_task(d)

        if state.exists():
            try:
                s = json.loads(state.read_text(encoding="utf-8"))
                scanned = s.get("scanned", 0)
                why = f"扫到 {scanned} 条时中断"
                unfinished = True
            except Exception:
                why = "有断点文件"
                unfinished = True

        if mfile.exists():
            try:
                m = json.loads(mfile.read_text(encoding="utf-8"))
                have = len(known_ids(m))
                # 同样按任务目标判断：补新做完就从待办消失，
                # 不能因为它历史没下完（complete=False）就一直挂着。
                if not goal_reached(m, _t.get("mode")):
                    unfinished = True
                    dn = m.get("newest_complete")
                    do = m.get("oldest_complete")
                    if dn and not do:
                        why = "只下了最新一批，历史没下"
                    elif not dn and do:
                        why = "只下了较早一批，最新端没下"
                    elif not why:
                        why = "整轮没跑完"
            except Exception:
                pass
        else:
            have = len(media_files(d))

        if unfinished and have > 0:
            # 做完的 / 你选了「不下了」的，不再提醒。
            # 之前这里漏了这句 —— 主菜单顶部用的是本函数，
            # 而 load_pending 有过滤、本函数没有，
            # 于是按了「折叠」之后顶部照样冒出来，等于折叠白按。
            if _t.get("state") in (TASK_DONE, "ignored"):
                continue
            out.append((d.name, have, why, mode_short(_t)))
    return out


def _save(state_file, cursor, seen, query, failed=None):
    """保存断点。同时记下查询条件——条件变了就自动作废，防止跳错位置。"""
    try:
        state_file.write_text(json.dumps({
            "cursor": cursor,
            "scanned": len(seen),
            "query": query,
            "failed": (failed or [])[-500:],     # 最多记 500 个，防文件膨胀
        }, ensure_ascii=False))
    except Exception:
        pass


# --------------------------------------------------------------------------- #
# 存档清单 —— 区分「已归档到云盘」和「没下完」，避免重复下载
# --------------------------------------------------------------------------- #
MANIFEST_NAME = "tag_manifest.json"


def load_manifest(out_dir, query, any_query=False):
    """读清单。查询条件变了就作废（过滤条件不同的话，ID 集合对不上）。

    any_query=True：不管查询条件，直接读（补新时用，好拿到原始 query）。
    """
    f = out_dir / MANIFEST_NAME
    if not f.exists():
        return None
    try:
        m = json.loads(f.read_text(encoding="utf-8"))
        # 老清单的 query 里带着黑名单项；比对时两边都剥掉黑名单，
        # 这样改黑名单不会让历史清单作废（老清单也照样能匹配上）。
        if not any_query and (strip_blacklist(m.get("query") or "")
                              != strip_blacklist(query or "")):
            return None
        # 兼容旧清单：local/archived 合并进 ids
        if "ids" not in m:
            m["ids"] = sorted(set(m.get("local", [])) | set(m.get("archived", [])))
        return m
    except Exception:
        return None


# 自动备份：每份清单在根目录留最近 N 份历史，误删/写坏能捞回来
BACKUP_DIRNAME = ".manifest_backup"
# 每个标签留几份备份。
# 为什么是 2 而不是 1：备份的写入顺序是「先写新的 → 再删旧的」。
# 只留 1 份的话，万一写新文件时断电/进程被杀，
# 新文件是坏的、旧的已经被删 —— 就真没救了。
# 留 2 份 = 最新 + 次新，损坏一份还有另一份兜底。
# 想改成 1 份就把下面的数字改掉（不推荐）。
BACKUP_KEEP = 2           # 每个标签留几份


_BACKUP_ROOT = None   # 自定义备份根目录，None = 用默认位置


def set_backup_root(p):
    """设置自定义备份根目录（启动时从配置读一次）。"""
    global _BACKUP_ROOT
    _BACKUP_ROOT = str(p).strip() if p else None


# 没在设置里指定时，按顺序找这些候选目录，谁先存在且能写就用谁。
# 用户自己建好了备份夹的话，不用进设置填路径，脚本直接认出来。
BACKUP_CANDIDATES = (
    ".gelbooru_manifest_backup",      # 隐藏，躲开清理软件
    "gelbooru_manifest_backup",       # 不隐藏，好找
    "Gelbooru_manifest_backup",
)


def _usable_dir(p):
    """目录存在且能写（不存在的不算 —— 不替用户乱建）。"""
    try:
        p = Path(p)
        if not p.is_dir():
            return False
        t = p / ".write_test"
        t.write_text("x", encoding="utf-8")
        t.unlink()
        return True
    except Exception:
        return False


def auto_detect_backup_root(save_dir):
    """自动找用户可能已经建好的备份目录。

    只看保存目录旁边和它的上一级（手机存储根目录）。
    找到就返回路径，没找到返回 None（继续用默认位置）。
    """
    save = Path(save_dir)
    for base in (save, save.parent):
        for name in BACKUP_CANDIDATES:
            cand = base / name
            if cand == save:
                continue
            if _usable_dir(cand):
                return str(cand)
    return None


def backup_root_for(save_dir):
    """备份根目录：保存目录下的 .manifest_backup，或自定义位置。

    不放标签目录里 —— 手滑删标签文件夹时备份跟着一起没了。
    自定义位置建不了（权限变了）就自动退回默认位置。
    """
    if _BACKUP_ROOT:
        try:
            root = Path(_BACKUP_ROOT)
            root.mkdir(parents=True, exist_ok=True)
            return root
        except Exception:
            pass
    return Path(save_dir) / BACKUP_DIRNAME


def backup_dir_for(out_dir):
    """某个标签的备份目录（out_dir 是标签目录）。"""
    out_dir = Path(out_dir)
    return backup_root_for(out_dir.parent) / out_dir.name


def _manifest_fingerprint(m):
    """清单的"指纹" —— 用来判断有没有真的变化。

    下载时 save_manifest 每页都要调一次，内容没变就别备份，
    不然几分钟就攒出上百份一模一样的文件。
    """
    try:
        # 别用 known_ids —— 它会顺手往清单里塞运行时索引 _ids_set（是个 set），
        # 之后 json.dumps 直接抛「set 不能序列化」，备份就静默失败了
        ids = m.get("ids")
        n = len(ids) if ids is not None else len(m.get("local", []) or [])
        return "%d:%s:%s" % (n, m.get("max_id"), m.get("min_id"))
    except Exception:
        return ""


def backup_manifest(out_dir, m, force=False):
    """把当前清单存一份备份（内容有变化才存）。

    静默执行：备份失败绝不能影响正常下载，所以一律吞掉异常。
    """
    try:
        out_dir = Path(out_dir)
        bdir = backup_dir_for(out_dir)
        fp = _manifest_fingerprint(m)

        # 跟最新一份比，一样就不重复存
        if not force and bdir.exists():
            olds = sorted(bdir.glob("*.json"))
            if olds:
                try:
                    last = json.loads(olds[-1].read_text(encoding="utf-8"))
                    if _manifest_fingerprint(last) == fp:
                        return False
                except Exception:
                    pass

        bdir.mkdir(parents=True, exist_ok=True)
        ts = time.strftime("%Y%m%d_%H%M%S")
        stem = "%s_%s" % (MANIFEST_NAME.replace(".json", ""), ts)
        # 一秒内改多次时文件名会撞车，加个序号，不然会被覆盖成一份
        f, k = bdir / (stem + ".json"), 1
        while f.exists() and k < 100:
            f = bdir / ("%s_%d.json" % (stem, k))
            k += 1
        # 备份用紧凑格式：44 万个 ID 的清单能省好几 MB
        # 运行时索引不落盘（set 不能序列化，落了会让备份整个失败）
        m = {k: v for k, v in m.items() if k != "_ids_set"}
        f.write_text(json.dumps(m, ensure_ascii=False,
                                separators=(",", ":")), encoding="utf-8")

        # 只留最近 N 份。按文件时间排，别按文件名 ——
        # 同一秒内连存几次时文件名会带 _1 _2 后缀，
        # 按名字排会把新写的排到中间，结果留下的不是最新的两份
        def _mtime(p):
            try:
                return p.stat().st_mtime
            except Exception:
                return 0.0
        olds = sorted(bdir.glob("*.json"), key=_mtime)
        for old in olds[:-BACKUP_KEEP]:
            try:
                old.unlink()
            except Exception:
                pass
        return True
    except Exception:
        return False


def list_backups(out_dir):
    """列出某标签的备份，新的在前。返回 [(路径, 时间, ID数)]"""
    out_dir = Path(out_dir)
    bdir = backup_dir_for(out_dir)
    if not bdir.exists():
        return []
    out = []
    for f in sorted(bdir.glob("*.json"), reverse=True):
        n = 0
        try:
            n = len(known_ids(json.loads(f.read_text(encoding="utf-8"))))
        except Exception:
            pass
        out.append((f, f.stat().st_mtime, n))
    return out


def scan_orphan_backups(root):
    """备份里有、但标签文件夹已经没了的（误删整个文件夹后的残留）。

    手动删文件夹不会删备份（备份在另一个目录），于是：
      清单恢复里找不到它（只扫现有文件夹）→ 想捞回来没法捞
      主菜单还可能一直提示「有备份可恢复」→ 点进去又是个空壳
    所以这里单独扫出来：恢复能救回来，删除能彻底清掉。

    返回 [(标签名, 备份份数, 最新那份的ID数), ...]
    """
    root = Path(root)
    broot = backup_root_for(root)
    if not broot.exists():
        return []
    out = []
    for d in sorted(broot.iterdir()):
        if not d.is_dir():
            continue
        tag_dir = root / d.name
        # 文件夹还在、清单也还在 → 正常标签，不是残留
        if tag_dir.is_dir() and (tag_dir / MANIFEST_NAME).exists():
            continue
        bks = list_backups(tag_dir)          # 内部就是 broot/d.name
        if bks:
            out.append((d.name, len(bks), bks[0][2]))   # bks 新的在前
    return out


def wipe_orphan_backup(root, name):
    """删掉某个残留备份（标签文件夹已经没了，只剩备份）。"""
    bdir = backup_root_for(Path(root)) / name
    try:
        if bdir.exists():
            shutil.rmtree(bdir, ignore_errors=True)
    except Exception:
        pass
    return not bdir.exists()


def save_manifest(out_dir, m):
    f = Path(out_dir) / MANIFEST_NAME
    # 运行时索引不落盘（set 也不能 JSON 序列化）
    m = {k: v for k, v in m.items() if k != "_ids_set"}
    try:
        # 紧凑写法：不带缩进能省 30% 体积（100 万 ID：9.4MB → 6.6MB）
        data = json.dumps(m, ensure_ascii=False, separators=(",", ":"))
        # 原子写：先写临时文件，再 os.replace 替换。
        # 直接 write_text 的话，写到一半软件被关掉，清单会截断成坏 JSON，
        # 22132 个 ID 全丢 → 下次认为从没下过 → 全量重下。
        # 换成替换后，要么还是完整的旧清单，要么就是完整的新清单，没有中间态。
        tmp = f.with_name(f.name + ".tmp")
        tmp.write_text(data, encoding="utf-8")
        os.replace(str(tmp), str(f))
    except FileNotFoundError:
        # 目录被删了：补建后重试一次。手机上有文件管理器删文件夹、
        # SD 卡重挂这类情况，不该让整批任务就此报废。
        try:
            Path(out_dir).mkdir(parents=True, exist_ok=True)
            tmp = f.with_name(f.name + ".tmp")
            tmp.write_text(data, encoding="utf-8")
            os.replace(str(tmp), str(f))
        except Exception as e:
            log(f"  [警告] 清单保存失败：{e}")
            return
    except Exception as e:
        log(f"  [警告] 清单保存失败：{e}")
        return
    # 存完顺手备份一份（失败也不吭声，不能打扰下载）
    backup_manifest(out_dir, m)


def manifest_is_broken(out_dir):
    """清单是不是坏了/没了。坏了返回 True，能救返回备份列表。"""
    f = Path(out_dir) / MANIFEST_NAME
    if not f.exists():
        return True
    try:
        m = json.loads(f.read_text(encoding="utf-8"))
        if not isinstance(m, dict):
            return True
        return not known_ids(m)
    except Exception:
        return True


def make_checkpoints(sorted_ids, k=5):
    """从已下载的 ID 里挑几个校验点（首尾 + 中间均匀采样）。"""
    if not sorted_ids:
        return []
    n = len(sorted_ids)
    if n <= k:
        return sorted_ids
    idx = [0, n - 1] + [int(n * i / (k - 1)) for i in range(1, k - 1)]
    return sorted(set(sorted_ids[i] for i in idx))


def _dir_query(query, direction, cursor):
    """按方向拼装查询串。

    desc（默认）：从新到旧，游标用 id:<
    asc         ：从旧到新，游标用 id:> ，需要 sort:id:asc
    """
    if direction == "asc":
        base = f"{query} sort:id:asc"
        return base if cursor is None else f"{base} id:>{cursor}"
    return query if cursor is None else f"{query} id:<{cursor}"


def iter_top_scored(fetcher, query, max_items, max_pages=20000):
    """按评分从高到低翻页（sort:score:desc，官方支持）。

    注意：这个排序下 id 游标没意义，只能用 pid 翻页。
    所以只适合「下评分最高的 N 张」这种限量的场景，不适合全量遍历。

    ⚠ Gelbooru 硬限制：limit * pid > 20000 就报错。
      limit=100 → pid 最大 200 → 最多只能拿到 20100 条。
      所以这里主动封顶，并在到顶时明确告诉用户，不静默截断。
    """
    seen = set()
    got = 0
    # pid 上限 = 20000 // PAGE_SIZE（官方深度限制）
    hard_cap = 20000 // PAGE_SIZE
    pages = min(max_pages, hard_cap + 1)
    for pid_page in range(pages):
        posts = fetcher.fetch_posts(f"{query} sort:score:desc", pid=pid_page)
        if not posts:
            return
        batch = []
        for p in posts:
            i = p.get("id")
            if i is None:
                continue
            i = int(i)
            if i in seen:
                continue
            seen.add(i)
            batch.append(p)
        if not batch:
            return
        yield batch
        got += len(batch)
        if max_items and got >= max_items:
            return
        if len(posts) < PAGE_SIZE:
            return

    # 循环跑完还没 return = 撞到官方上限了
    if max_items is None or got < (max_items or 0):
        log(f"\n  ⚠ 已到 Gelbooru 的深度上限（pid={hard_cap}，最多 {hard_cap * PAGE_SIZE + PAGE_SIZE} 条）")
        log("    这是站点硬限制，不是脚本问题，也不是网络问题。")
        log("    想下更多 → 改用「从最新开始下」或「补旧」，那两种不受此限制。")


def fetch_posts_paged(fetcher, query, direction="desc", since=None,
                      until=None, max_pages=20000, max_items=None):
    """按方向翻页拉帖子列表（只拉列表，不下载文件）。

    direction: desc=从新到旧  asc=从旧到新
    since    : 只要 id > since 的（asc 时作起点）
    until    : 只要 id < until 的（desc 时作起点）
    max_items: 最多拉多少条（控制大标签的成本）

    成本极低：一次请求拿 100 条。
    """
    q = query
    if since is not None:
        q = f"{q} id:>{since}"
    if until is not None:
        q = f"{q} id:<{until}"

    posts_all, cursor, pages, seen = [], None, 0, set()
    while pages < max_pages:
        tags = _dir_query(q, direction, cursor)
        posts = fetcher.fetch_posts(tags)
        pages += 1
        if not posts:
            break
        batch = []
        for p in posts:
            pid = p.get("id")
            if pid is None:
                continue
            pid = int(pid)
            if pid in seen:
                continue
            seen.add(pid)
            posts_all.append(p)
            batch.append(pid)
        if not batch:
            break
        # 游标推进方向要跟排序方向一致
        new_cursor = max(batch) if direction == "asc" else min(batch)
        if cursor is not None and (
                (direction == "asc" and new_cursor <= cursor) or
                (direction == "desc" and new_cursor >= cursor)):
            break
        cursor = new_cursor
        if len(posts) < PAGE_SIZE:
            break
        if max_items and len(posts_all) >= max_items:
            break
    return posts_all


def iter_posts_paged(fetcher, query, direction="desc", since=None,
                     until=None, max_pages=20000, max_items=None,
                     seen=None):
    """流式翻页生成器：**拉一页就 yield 一页**，不等全部拉完。

    跟 fetch_posts_paged 的区别：
      fetch_posts_paged —— 先把全部列表拉进内存（大标签要几小时，且期间一张图都没下）
      iter_posts_paged  —— 拉一页立刻交出去，调用方马上下这一页

    大标签（东方project 这种百万级）必须用这个，否则：
      · 前面几小时干等着，屏幕上什么都不动
      · 中途一断，列表全丢，下次从头再来

    yield (本页帖子, 本页最小ID, 本页最大ID, 是否到头)
    """
    q = query
    if since is not None:
        q = f"{q} id:>{since}"
    if until is not None:
        q = f"{q} id:<{until}"

    seen = set() if seen is None else seen
    cursor, pages, total = None, 0, 0
    while pages < max_pages:
        tags = _dir_query(q, direction, cursor)
        posts = fetcher.fetch_posts(tags)
        pages += 1
        if not posts:
            return
        batch = []
        for p in posts:
            pid = p.get("id")
            if pid is None:
                continue
            pid = int(pid)
            if pid in seen:
                continue
            seen.add(pid)
            batch.append(pid)
        if not batch:
            return
        new_cursor = max(batch) if direction == "asc" else min(batch)
        if cursor is not None and (
                (direction == "asc" and new_cursor <= cursor) or
                (direction == "desc" and new_cursor >= cursor)):
            return
        cursor = new_cursor
        total += len(batch)
        # 到头的判断：本页不满 = 后面没有了
        done = len(posts) < PAGE_SIZE
        yield posts, min(batch), max(batch), done
        if done:
            return
        if max_items and total >= max_items:
            return


def should_download(post, args):
    """按过滤条件判断要不要下这一条。"""
    if args.only:
        # 每条帖子只需要建一次 set（原来每个 only 词都重建一次）
        tags_set = set(post.get("tags", "").split())
        if not all(t in tags_set for t in args.only):
            return False, False
    url = target_url(post)
    ani = is_animated(post, url)
    if args.media == "animated" and not ani:
        return False, ani
    if args.media == "image" and ani:
        return False, ani
    return True, ani


def _report(ok, skip, fail, n_ani, out_dir, fetcher, t0):
    el = (time.time() - t0) / 60
    log("\n" + c("\u2714 完成", "ok")
        + f" —— 新下载 {ok} 个（视频 {n_ani}）| 跳过 {skip} | 失败 {fail}")
    log(f"  用时 {el:.1f} 分钟 | 流量 {human(fetcher.bytes_got)} | 请求 {fetcher.reqs} 次")
    log(f"  目录 {out_dir}")
    if fetcher.limited:
        log(f"  ⚠ 期间被限流 {fetcher.limited} 次（已自动降速处理，不影响账号安全）")
    return ok, skip, fail


# --------------------------------------------------------------------------- #
def ask(prompt, default=""):
    tip = f"\n   （直接回车 = {default}）" if default else ""
    try:
        v = input(f"\n▸ {prompt}{tip}\n  > ").strip()
    except EOFError:
        return default
    return v or default


# --------------------------------------------------------------------------- #
# 导航：b = 上一步，q = 回主菜单。用哨兵值在步骤之间传递。
# --------------------------------------------------------------------------- #
BACK = "\x00BACK\x00"
HOME = "\x00HOME\x00"
NAV_HINT = "  （b = 上一步，q = 回主菜单）"


def nav(v):
    """把输入转成导航信号。b/BACK → BACK，q/QUIT → HOME，否则原样返回。"""
    s = (v or "").strip().lower()
    if s in ("b", "back", "后退", "..", "<"):
        return BACK
    if s in ("q", "quit", "退出", "exit"):
        return HOME
    return v


SPEED_MENU = [
        ("safe",   "安全    约 3 秒 1 个"),
        ("normal", "普通    约 1 秒 1 个"),
        ("fast2",  "快      约 2 个每秒"),
        ("fast3",  "很快    约 3 个每秒"),
        ("fast4",  "最快    约 4 个每秒（容易限流）"),
    ]
# 常驻档位，菜单里标出来方便一眼找到
SPEED_FAVE = "fast2"


def speed_lines():
    """速度菜单的每一行。

    以前这里还带「1000 张约 X 分钟」，后来删了 ——
    走 VPN 时节点时快时慢，同一个档位两次能差好几倍，
    那个数字基本是瞎猜，反而让人拿它当预期。
    现在只说清「发请求的间隔」这一层，实际快慢交给实测。
    """
    _fave = "  \u2190 \u5e38\u7528"
    return [(label + _fave) if key == SPEED_FAVE else label
            for key, label in SPEED_MENU]


def choose_speed(cur, title="选速度"):
    """速度菜单。编号只出现一次，默认项用文字说明，不再右边列一遍数字。"""
    log("")
    # 选完档会立刻同步全局 —— 不然同一个脚本里，
    # 速度菜单按新档显示、下载向导还按旧档估算，会让人以为改了没生效
    set_cur_speed(cur)
    for _l in wrap_disp(f"{title}（都有随机抖动，"
                        "每 20~200 次请求会休息一会儿）"):
        log(_l.strip())
    # 必须说清楚：档位管的是「请求之间的等待」，不是下载有多快。
    # 不说的话用户会按字面理解成「每秒真能下 3 张」，
    # 结果实测只有十几张每分钟，以为脚本坏了。
    for _l in wrap_disp("下面只是「发请求的间隔」，防封号用的。"
                        "实际快慢主要看网速 —— 图片要真传下来，"
                        "走 VPN 时通常比这个慢得多。"):
        log(_l.strip())
    log("")
    keys = [k for k, _ in SPEED_MENU]
    for i, line in enumerate(speed_lines(), 1):
        log(f"  {i}) {line}")
    cur = cur if cur in keys else "safe"
    cur_label = dict(SPEED_MENU)[cur].split("约")[0].strip()
    log(f"\n  回车 = {cur_label}（当前设置）")
    while True:
        v = (ask_nav("选哪个") or "").strip()
        if v in (BACK, HOME):
            return v
        if v == "":
            return cur
        if v.isdigit() and 1 <= int(v) <= len(keys):
            k = keys[int(v) - 1]
            set_cur_speed(k)
            # 选完马上给个直观的量级：光看「1000 张 8 分钟」还得自己乘。
            # 用短名（「快」而不是「快  约 2 个每秒」），不然一行塞不下
            for n in (1000, 10000, 100000):
                log(f"     {n//1000:>3}千张  {_fmt_hours(n, speed=k)}")
            return k
        log(f"  ⚠ 请填 1~{len(keys)}")


def ask_nav(prompt, default=""):
    """带导航的输入：用户可填 b 后退、q 回主菜单。"""
    tip = f"\n   （直接回车 = {default}）" if default else ""
    try:
        v = input(f"\n▸ {prompt}{tip}{NAV_HINT}\n  > ").strip()
    except EOFError:
        return HOME
    if v == "" and default == "":
        return ""          # 允许空输入（表示"跳过"）
    return nav(v or default)


def menu(prompt, options, default="1", allow_back=True, print_opts=True):
    """通用菜单。

    options 支持两种写法：
      [(显示文字, 返回值), ...]       → 自动编号 1,2,3...
      [(按键, 显示文字, 返回值), ...]  → 用指定的按键（比如 0 退出）

    print_opts=False 时**不打印选项**，给那些自己手写选项、
    想在每行后面带上当前值的地方用（比如设置菜单）。
    不然就会打印两遍，看着像 123456123456。

    返回选中的值，或 BACK / HOME。
    """
    idx = {}
    for opt in options:
        if len(opt) == 2:
            label, val = opt
            key = str(len(idx) + 1)
        else:
            key, label, val = opt
        idx[str(key)] = val
        if print_opts:
            # 走 opt_lines：一行放不下就把括号说明整体挪到第二行，
            # 不再让终端从中间硬撕
            log_opt(key, label)
    keys = "/".join(idx.keys())
    single = _UI["keys"] and _UI["tty"]
    while True:
        if single:
            # 单键模式：按一下就执行，不用回车
            sys.stdout.write(f"\n▸ {prompt}（回车 = {default}，q 退出）")
            sys.stdout.write("\n  > ")
            sys.stdout.flush()
            k = _read_key()
            if k is None:            # 读不到键 → 本次退回行模式
                single = False
                continue
            if k == "\x03":
                raise KeyboardInterrupt
            if k in ("\r", "\n"):
                v = default
            elif k in ("q", "Q"):
                v = HOME
            elif k in ("b", "B"):
                v = BACK
            else:
                v = k
            sys.stdout.write((k if k not in ("\r", "\n") else "回车") + "\n")
            sys.stdout.flush()
        else:
            try:
                v = input(f"\n▸ {prompt}（直接回车 = {default}）"
                          f"{NAV_HINT}\n  > ").strip()
            except EOFError:
                return HOME
        if v == "":
            v = default
        if single and v not in idx and v not in (BACK, HOME):
            log(f"  ⚠ 没有这个键，请按 {keys}")
            continue
        nv = nav(v)
        if nv is BACK:
            return BACK if allow_back else HOME
        if nv is HOME:
            return HOME
        if nv in idx:
            return idx[nv]
        log(f"  ⚠ 没有这个选项，请填 {keys}")


def pause():
    """等一下，让用户看清屏幕再回菜单。

    非 TTY（重定向/日志）直接跳过 —— 否则会把 input() 的报错刷进日志。
    """
    if not _UI["tty"] or not _UI["pause"]:
        return
    if _UI["keys"]:
        sys.stdout.write(c("\n  …按任意键继续", "dim"))
        sys.stdout.flush()
        _read_key()
        sys.stdout.write("\n")
        sys.stdout.flush()
        return
    try:
        input(c("\n  …按回车继续", "dim"))
    except EOFError:
        pass


def diagnose(cfg):
    """网络体检：一步步试出到底卡在哪，尤其是 Clash 的用法问题。"""
    log("\n" + hr("="))
    log("   网络体检 —— 找出连不上 Gelbooru 的原因")
    log(hr("="))

    def probe(label, proxy=None, timeout=25):
        s = requests.Session()
        s.headers.update({"User-Agent": UA})
        if proxy:
            s.proxies.update({"http": proxy, "https": proxy})
        t0 = time.time()
        try:
            r = s.get(API_URL,
                      params={"page": "dapi", "s": "post", "q": "index",
                              "json": "1", "limit": 1, "tags": "1girl"},
                      timeout=timeout)
            ms = (time.time() - t0) * 1000
            if r.status_code == 200:
                try:
                    d = r.json()
                    n = d.get("@attributes", {}).get("count", "?") if isinstance(d, dict) else "?"
                    log(f"  ✓ {label}\n      通了！耗时 {ms:.0f}ms，API 可用（样本数 {n}）")
                except ValueError:
                    log(f"  ✗ {label}\n      返回了 {r.status_code} 但不是 JSON，可能被中间页拦截")
                return True
            log(f"  ✗ {label}\n      HTTP {r.status_code}")
        except requests.RequestException as e:
            log(f"  ✗ {label}\n      {type(e).__name__}: {str(e)[:90]}")
        return False

    saved = cfg.get("proxy", "")
    results = {}

    log("\n[1/4] 直连（不走任何代理）")
    results["direct"] = probe("直连")
    if results["direct"]:
        log("\n" + hr("="))
        log("   结论")
        log(hr("="))
        log("\n  ✅ 直连就能通 —— 不用配代理，直接跑 gbdl 就行。\n")
        if saved:
            cfg.pop("proxy", None)
            save_config(cfg)
            log("  （顺手清掉了之前存的代理设置）\n")
        return

    log("\n[2/4] 走 Clash 默认端口 7890（http://127.0.0.1:7890）")
    results["p7890"] = probe("Clash 7890", "http://127.0.0.1:7890")

    log("\n[3/4] 走 Clash 备用端口 7891（http://127.0.0.1:7891）")
    results["p7891"] = probe("Clash 7891", "http://127.0.0.1:7891")

    log("\n[4/4] 走你之前保存的代理" + (f"（{saved}）" if saved else "（没存过，跳过）"))
    results["saved"] = probe("已保存的代理", saved or None) if saved else False

    log("\n" + hr("="))
    log("   结论")
    log(hr("="))

    if results["direct"]:
        log("\n  直连就能通 —— 不用配代理，直接跑 gbdl 就行。\n")
        return
    for key, port in (("p7890", "7890"), ("p7891", "7891")):
        if results[key]:
            addr = f"http://127.0.0.1:{port}"
            cfg["proxy"] = addr
            save_config(cfg)
            log(f"\n  ✅ 走 {addr} 能通。已经帮你记住了，直接跑 gbdl 就行。\n")
            return
    if results["saved"]:
        log(f"\n  ✅ 用你保存的代理 {saved} 能通，直接跑 gbdl 就行。\n")
        return

    log("\n  全都不通。按顺序排查：\n")
    log("  ── 情况 A：你用的是 Clash Meta（CMFA）────────────")
    log("  1. 打开 Clash Meta → 设置（Settings）→ 覆写（Override）")
    log("  2. 找到「启用 TUN」(Enable TUN)，打开它")
    log("     → 这一步最关键。Termux 是命令行程序，不认系统代理，")
    log("       只有 TUN 模式能在网络层接管它的流量。")
    log("  3. TUN 堆栈（stack）选 mixed（兼容性最好）")
    log("  4. 回到主页，把节点选好，确认 VPN 已连接（通知栏有钥匙图标）")
    log("  5. 重跑本诊断：  gbdl --diagnose")
    log("")
    log("  如果 TUN 开了还是不行，可能是「分应用代理」把 Termux 排除了：")
    log("  Clash Meta → 设置 → 应用分流的模式 → 确认 Termux 在代理列表里")
    log("")
    log("  ── 情况 B：Clash 里没开 TUN，也不想开 ──────────")
    log("  那就手动告诉脚本走代理端口。先确认 Clash 的端口号：")
    log("  Clash Meta → 设置 → 找到「混合端口 / mixed-port」")
    log("  （默认一般是 7890）")
    log("  然后这样跑：")
    log("     gbdl --proxy http://127.0.0.1:7890")
    log("")
    log("  ── 情况 C：确认下手机本身能不能上 ───────────────")
    log("  用手机浏览器打开 gelbooru.com，看能打开吗。")
    log("  打不开就是节点/VPN 本身的问题，跟脚本无关。")
    log("")
    log("  ── 情况 D：小米 / MIUI 特有 ────────────────────")
    log("  MIUI 的省电策略会掐断 Termux 的后台网络。")
    log("  设置 → 应用设置 → 应用管理 → Termux → 省电策略 → 无限制")
    log("")


def _ask_resume(tag, site_total, m, is_first, speed=None):
    """检测到这个标签之前下过时，问用户想怎么继续。

    返回 (tag, mode, max_files)
    """
    spd = speed
    known = known_ids(m)
    loc, arch = known, set()
    have = len(loc | arch)
    min_id, max_id = m.get("min_id"), m.get("max_id")
    done_new = m.get("newest_complete")
    done_old = m.get("oldest_complete")
    updated = m.get("updated", "未知时间")

    finished = bool(done_old and done_new)
    log("\n" + box_top(f"「{tag}」之前下载过"))
    log(f"  │  已下载 {have} 个" +
        (f"（本地 {len(loc)} / 已归档 {len(arch)}）" if arch else ""))
    if min_id and max_id:
        log(f"  │  ID 范围  {min_id} … {max_id}")
    if finished:
        log(f"  │  站上共 {site_total} 个  →  已全部下齐")
    else:
        log(f"  │  站上共 {site_total} 个，还差约 {max(0, site_total - have)} 个")
    log(f"  │  上次更新 {updated}")
    if finished:
        log("  │  状态：已下齐（历史 + 最新都到底了）")
    elif done_new:
        log("  │  状态：只下了最新的一批，更旧的还没下")
    elif done_old:
        log("  │  状态：下了较早的一批，最新端还没下")
    log(box_bottom())

    opts = []
    if not (done_old and done_new):
        opts.append((f"补最新的（{max_id} 之后新发的）    几秒就好", "newer"))
        if not done_old:
            opts.append(("补更早的（补齐历史）              大标签推荐", "older"))
        opts.append(("补高评分的（按分数从高到低）", "score"))
        opts.append(("补漏（把中间断掉的补上）", "gaps"))
        opts.append(("从最早的一张开始，正序往下", "oldest"))
    else:
        opts.append((f"补最新的（{max_id} 之后新发的）    几秒就好", "newer"))
        opts.append(("补高评分的（按分数从高到低）", "score"))
        opts.append(("补漏（把中间断掉的补上）", "gaps"))
    opts.append(("全量重扫（最慢，一般不用）", "all"))
    opts.append(("跳过这个标签", "skip"))

    pick = menu(f"「{tag}」想怎么继续？", opts, default="1")
    if pick in (BACK, HOME):
        return pick

    if pick == "skip":
        log(f"  · 跳过「{tag}」")
        return None
    if pick == "newer":
        return (tag, "newer", None, "id")
    if pick == "all":
        return (tag, "all", None, "id")
    if pick == "gaps":
        log(f"  · 会从已下载的最早一张（{min_id}）往新扫，"
            "遇到下过的跳过，只补缺的")
        return (tag, "gaps", None, "id")
    if pick == "score":
        cap = None
        raw = ask_nav("下多少个？（直接回车 = 2000 个）", "2000")
        if raw in (BACK, HOME):
            return raw
        if raw.isdigit() and int(raw) > 0:
            cap = int(raw)
        else:
            cap = 2000
        log(f"  · 按评分从高到低下 {cap} 个（{_fmt_hours(cap, speed=spd)}）")
        return (tag, None, cap, "score")

    # older / oldest 要问下多少个 —— 十几万的标签不限制会跑几天
    raw = ask_nav("这次下多少个？（直接回车 = 不限，下完为止）\n"
                  f"  建议先填 2000~5000 试试，{_fmt_hours(2000, speed=spd)}~{_fmt_hours(5000, speed=spd)}", "")
    if raw in (BACK, HOME):
        return raw          # 交回调用方处理导航
    cap = None
    if raw.isdigit() and int(raw) > 0:
        cap = int(raw)
        log(f"  · 本次最多 {cap} 个，{_fmt_hours(cap, speed=spd)}")
    else:
        remain = max(0, site_total - have)
        log(f"  · 不限量，还剩约 {remain} 个（{_fmt_hours(remain, speed=spd)}）")
    return (tag, pick, cap, "id")


def ensure_credentials(cfg):
    """确认有 API Key。第一次用会引导填写，之后自动记住。"""
    key, uid = cfg.get("api_key", ""), cfg.get("user_id", "")
    if key and uid:
        return True
    log("\n◆ 第一次用，需要填 API Key 和 User ID")
    log("  拿法：浏览器登录 gelbooru.com → 点头像 → My Account")
    log("        → Options → 拉到页面最底部 → API Access Credentials")
    log("  注意：User ID 是纯数字，不是用户名")
    uid = ask("① User ID（纯数字）", uid)
    key = ask("② API Key", key)
    if not key or not uid:
        log("\n  ⚠ 两项都不能为空。")
        return False
    if not uid.isdigit():
        log(f"\n  ⚠ User ID 必须是纯数字，你填的是「{uid}」")
        log("    那串字母数字混合的是 API Key，别填反了。")
        return False
    cfg["api_key"], cfg["user_id"] = key, uid
    save_config(cfg)
    log("  ✓ 已记住，下次不用再填")
    return True


def diag_manifest(cfg, name=None):
    """清单诊断：磁盘和清单对不对得上，孤儿文件是哪来的。

    注意：本地算不出「漏没漏下」——
    Gelbooru 的 ID 是全站共用的连续编号，同一个标签的图 ID 很稀疏
    （blue_archive 44 万张摊在几千万 ID 里，密度只有几个百分点）。
    所以两个已下载 ID 之间的空档，绝大多数是别的标签的图，不是漏的。
    要确认只能联网查 —— 用主菜单「补漏」。

    本地能确定的只有两件事：
      1. 磁盘有、清单没有（孤儿文件）—— 补旧时会补记，不是漏下
      2. 清单有、磁盘没有 —— 你删过或传走了，不会被重下
    """
    out = cfg.get("out_dir") or default_out_dir()
    root = Path(out)
    if not root.exists():
        log("\n  目录不存在：%s" % out)
        pause()
        return

    if name:
        d = root / name
        if not (d / MANIFEST_NAME).exists():
            log("\n  %s 没有清单，先下载一次才有。" % name)
            pause()
            return
        dirs = [d]
    else:
        dirs = [d for d in sorted(root.iterdir())
                if d.is_dir() and (d / MANIFEST_NAME).exists()]

    if not dirs:
        log("\n  还没有任何标签的清单。")
        pause()
        return

    EXT = (".jpg", ".png", ".gif", ".webm", ".mp4", ".jpeg")
    for d in dirs:
        try:
            m = json.loads((d / MANIFEST_NAME).read_text(encoding="utf-8"))
        except Exception as e:
            log("\n  %s 清单读不了：%s" % (d.name, e))
            continue
        ids = sorted(m.get("ids") or [])
        ui_clear()
        log(hr())
        log("  %s" % d.name)
        log(hr())
        if not ids:
            log("  清单是空的。")
            continue

        lo, hi = ids[0], ids[-1]
        span = hi - lo + 1
        dens = len(ids) * 100.0 / span if span else 100.0
        log(f"  清单      {len(ids)} 个")
        log(f"  ID 范围   {lo} … {hi}（跨度 {span}）")
        log(f"  ID 密度   {dens:.1f}%   ← 不是 100% 很正常，"
            "空档基本都是别的标签的图")

        # 收集磁盘文件
        files = []
        try:
            for f in d.iterdir():
                if f.suffix.lower() in EXT:
                    try:
                        files.append((int(f.stem), f))
                    except Exception:
                        pass
        except Exception:
            pass
        disk = set(i for i, _ in files)
        log(f"  磁盘文件  {len(files)} 个")

        idset = set(ids)
        extra = sorted(disk - idset)      # 孤儿：磁盘有，清单没记
        miss = sorted(idset - disk)       # 清单记着，磁盘没有

        if extra:
            log(f"\n  磁盘有但清单没有  {len(extra)} 个")
            log("  " + hr())
            log("  这些文件已经在你手机上了，不是漏下。")
            log("  补旧/下载撞到它们会打印「磁盘已有」并补进清单。")
            log("")
            before = within = after = 0
            for i in extra[:12]:
                f = dict(files)[i]
                try:
                    sz = f.stat().st_size
                except Exception:
                    sz = 0
                if i < lo:
                    where = "比清单最早还老 → 补旧会补记"
                    before += 1
                elif i > hi:
                    where = "比清单最新还新 → 补新会补记"
                    after += 1
                else:
                    where = "在清单区间内 → 补漏会补记"
                    within += 1
                log(f"    id={i}  {human(sz):>9}  {where}")
            if len(extra) > 12:
                log(f"    ……还有 {len(extra) - 12} 个，不逐个列了")
            if before or within or after:
                log(f"\n    小结：老的 {before} / 区间内 {within} / 新的 {after}")
        else:
            log("\n  磁盘有但清单没有  0 个   ✓ 磁盘和清单一致")

        if miss:
            log(f"\n  清单有但磁盘没有  {len(miss)} 个")
            if len(miss) <= 10:
                log(f"    {miss}")
            log("    这些是你删过或压缩传走的，不会被重新下载。")
        else:
            log("\n  清单有但磁盘没有  0 个   ✓ 都在")

        if not extra and not miss:
            log("\n  ✓ 磁盘和清单完全一致。")
        log("")
        log("  想确认有没有真漏下 → 回主菜单用「补漏」（联网查）")

    pause()


def _ask_backup_root(cfg, out):
    """改备份放在哪。默认在保存目录旁边，可以改到别处。"""
    cur = cfg.get("backup_dir", "")
    default_pos = backup_root_for(out)
    log("\n  备份放在哪？")
    log(f"  默认：{default_pos}")
    log("  想换地方就填绝对路径，比如：")
    log(f"    {Path(out).parent / 'gelbooru_manifest_backup'}")
    for _l in wrap_disp("（名字带 gelbooru 好认；不想被文件管理器显示，"
                        "开头加个点）"):
        log(_l)
    v = ask_nav("备份目录（回车 = 用默认位置）", cur)
    if v in (BACK, HOME):
        return
    v = (v or "").strip()
    if not v or v.upper() == "NONE":
        cfg.pop("backup_dir", None)
        save_config(cfg)
        set_backup_root(None)
        log(f"  ✓ 已改回默认位置：{default_pos}")
        pause()
        return
    try:
        p = Path(v)
        # 归一化：~/storage/shared 是 /storage/emulated/0 的软链接，
        # 同一个目录两种写法会被当成两个地方，迁移判断跟着失效
        try:
            rp = Path(os.path.realpath(str(p)))
            if str(rp) and str(rp) != str(p):
                p = rp
        except Exception:
            pass
        p.mkdir(parents=True, exist_ok=True)
        t = p / ".write_test"
        t.write_text("x", encoding="utf-8")
        t.unlink()
    except Exception as e:
        log(f"  ⚠ 这个目录建不了或不能写：{e}")
        log("  （有些机型不给在存储根目录建文件夹，换一个地方试试）")
        pause()
        return
    cfg["backup_dir"] = str(p)
    save_config(cfg)
    set_backup_root(str(p))
    log(f"  ✓ 备份位置已改为 {p}")
    for _l in wrap_disp("想给所有老标签补一份备份：设置 → 9) 备份全部清单"):
        log(_l)
    pause()


def backup_all_wizard(cfg):
    """给所有标签的清单立刻各存一份备份。

    为什么需要它：备份平时是「下载时才顺手存」的，
    所以很久没动过的老标签一直没备份。这个功能不联网、不改清单，
    把那些「只有清单、没有备份」的标签一次性补齐。
    """
    out = cfg.get("out_dir") or default_out_dir()
    root = Path(out)
    ui_clear()
    log(hr())
    log("   备份全部清单")
    log(hr())

    if not root.exists():
        log(f"\n  ⚠ 目录不存在：{out}")
        pause()
        return

    dirs = [d for d in sorted(root.iterdir())
            if d.is_dir() and not d.name.startswith(".")]
    if not dirs:
        log("\n  还没有任何标签文件夹。")
        pause()
        return

    log(f"\n  共 {len(dirs)} 个标签，逐个备份（不联网，几秒钟）：\n")

    done = skip = fail = 0
    for d in dirs:
        m = load_manifest(d, None, any_query=True)
        ids = known_ids(m) if m else set()
        if not ids:
            log(f"     {d.name}  —— 跳过（没有清单或清单是空的）")
            skip += 1
            continue
        before = len(list_backups(d))
        # force=True：就算跟上一份一模一样也存，
        # 因为用户点这个就是要「现在立刻有一份」
        ok = backup_manifest(d, m, force=True)
        after = len(list_backups(d))
        if ok or after > before:
            log(f"     {d.name}  —— 已备份（{len(ids)} 个 ID）")
            done += 1
        else:
            log(f"     {d.name}  —— 备份失败")
            fail += 1

    log(f"\n  ✓ 备份 {done} 个，跳过 {skip} 个"
        + (f"，失败 {fail} 个" if fail else ""))
    log(f"  备份位置：{backup_root_for(root)}")
    pause()


def _dir_size(p):
    """文件夹总大小（字节）。删不动的文件就跳过，别卡住。"""
    t = 0
    try:
        for f in Path(p).rglob("*"):
            try:
                if f.is_file():
                    t += f.stat().st_size
            except OSError:
                pass
    except OSError:
        pass
    return t


def _sz(b):
    """字节数 → 好读的体积。"""
    if b >= 1024 ** 3:
        return "%.1fGB" % (b / 1024 ** 3)
    if b >= 1024 ** 2:
        return "%.0fMB" % (b / 1024 ** 2)
    if b >= 1024:
        return "%.0fKB" % (b / 1024)
    return "%dB" % b


def _pick_tags(raw, names, codes):
    """解析「删哪些」的输入。

    两种写法混着用都行：
        a1 A2            短码
        blue_archive     标签名
        a1 blue_archive  混着写
    空格 / 中文逗号 / 英文逗号都能分隔。
    区间（a1-a5）只认短码，因为标签名里可能带横杠。

    标签名精确匹配优先于短码 —— 万一真有个标签就叫 a1，
    也不会被当成短码给选错。
    """
    # 短码区分大小写：a1 是小标签，A1 是大标签，
    # 都转小写的话 A1 会撞上 a1，把「大标签」选成「小标签」（真出过这个错）。
    # 所以先精确匹配；精确找不到，才允许大小写不敏感，
    # 而且只有唯一匹配时才认（a1/A1 同时存在就是歧义，不猜）。
    by_code = {}
    for i, c in enumerate(codes):
        by_code.setdefault(c, i)
    loose = {}
    for i, c in enumerate(codes):
        k = c.lower()
        if k in loose and loose[k] != i:
            loose[k] = None          # 有歧义
        else:
            loose.setdefault(k, i)

    def _code_idx(tok):
        if tok in by_code:
            return by_code[tok]
        j = loose.get(tok.lower())
        return j if j is not None else None

    picked, bad = [], []
    for tok in re.split(r"[\s,，]+", (raw or "").strip()):
        if not tok:
            continue
        # 区间：a1-a5（同一字母段内连续）
        m = re.match(r"^([A-Za-z])(\d+)-\1(\d+)$", tok) or \
            re.match(r"^([A-Za-z])(\d+)-([A-Za-z])(\d+)$", tok)
        if m:
            g = m.groups()
            if len(g) == 3:
                L, a, b = g[0], int(g[1]), int(g[2])
            else:
                L, a, b = g[0], int(g[1]), int(g[3])
            if a > b:
                a, b = b, a
            hit = False
            for i in range(a, b + 1):
                j = _code_idx("%s%d" % (L, i))
                if j is not None and names[j] not in picked:
                    picked.append(names[j])
                    hit = True
            if not hit:
                bad.append(tok)
            continue
        if tok in names:                       # 标签名优先
            if tok not in picked:
                picked.append(tok)
        else:                                  # 再按短码
            j = _code_idx(tok)
            if j is not None:
                nm = names[j]
                if nm not in picked:
                    picked.append(nm)
            else:
                bad.append(tok)
    return picked, bad


def _wipe_tag(d, scope):
    """按 scope 清掉一个标签的东西。

        all       整个文件夹（图片+清单+task）+ 备份
        manifest  只清清单 + task + 备份，图片留着
        media     只清图片视频，清单 + task + 备份留着

    返回 (成功与否, 说明)
    """
    d = Path(d)
    if scope == "all":
        # 备份先删，再删文件夹 ——
        # 反过来的话中途失败会留下「有备份可恢复」的悬空状态
        try:
            bdir = backup_dir_for(d)
            if bdir.exists():
                shutil.rmtree(bdir, ignore_errors=True)
        except Exception:
            pass
        shutil.rmtree(d, ignore_errors=True)
        return (not d.exists()), "已删除"

    if scope == "manifest":
        try:
            bdir = backup_dir_for(d)
            if bdir.exists():
                shutil.rmtree(bdir, ignore_errors=True)
        except Exception:
            pass
        for f in (MANIFEST_NAME, TASK_NAME):
            try:
                (d / f).unlink()
            except OSError:
                pass
        # 清单没了才算成（图片还在，文件夹当然不能删）
        return (not (d / MANIFEST_NAME).exists()), "清单已删，图片留着"

    # media：只删图片视频，别的都留
    n = 0
    try:
        for f in sorted(d.rglob("*")):
            try:
                if f.is_file() and f.suffix.lower() in ALL_EXT:
                    f.unlink()
                    n += 1
            except OSError:
                pass
    except OSError:
        pass
    left = _count_media(d)
    return (left == 0), "删了 %d 个文件，清单留着" % n


def _count_media(d):
    """文件夹里还剩几个图片/视频文件。"""
    n = 0
    try:
        for f in Path(d).rglob("*"):
            try:
                if f.is_file() and f.suffix.lower() in ALL_EXT:
                    n += 1
            except OSError:
                pass
    except OSError:
        pass
    return n


def delete_tags_wizard(cfg):
    """删掉不想要的标签：图片 + 清单 + 备份，一次清干净。

    为什么不手动删文件夹就行：备份在另一个目录里，
    手动删完标签，主菜单会一直提示「有备份可以恢复」——
    点恢复反而更糟：清单回来了，但图没了，下次下载全被跳过。
    所以这里两个地方一起删。
    """
    out = cfg.get("out_dir") or default_out_dir()
    root = Path(out)
    ui_clear()
    log(hr())
    log("   删除标签")
    log(hr())

    tags = scan_tags(root)
    # 文件夹整个被删掉的：图没了但备份还在，也列出来好清干净
    orphans = scan_orphan_backups(root)
    orphan_names = {nm for nm, _, _ in orphans}
    for nm, _nb, nid in orphans:
        tags.append((nm, 0, None))
    if not tags:
        log("\n  还没有任何标签（没有清单的文件夹不算）。")
        pause()
        return
    # 大标签整块在上、小标签在下 —— 交错的话 a1/A1 看着乱还容易选错
    # 档内再按张数从多到少：整列读下来就是从大到小，好找
    tags = sorted(tags, key=lambda t: -t[1])
    tags = sort_by_tier(tags, lambda t: t[1])

    for _l in wrap_disp("不想要的标签可以在这里清掉，图片和清单可以分开选。"):
        log(_l)
    log("")

    names = [t[0] for t in tags]
    counts = [t[1] for t in tags]
    codes = codes_for(counts)          # 两档：小 a1… 大 A1…
    sizes = {}
    for nm in names:
        sizes[nm] = _dir_size(root / nm)

    for nm, c, code in zip(names, counts, codes):
        tail = "%d张 %s" % (c, _sz(sizes[nm]))
        if nm in orphan_names:
            tail = "只剩备份"
        # 2(前导) + 4(短码) + 1(分隔) + tail，剩下的才给标签名
        _w = max(8, min(26, term_cols() - 7 - disp_width(tail)))
        log("  %s%s %s" % (pad_disp(code, 4), pad_disp(nm[:_w], _w), tail))

    if orphans:
        for _l in wrap_disp("「只剩备份」= 文件夹整个被删过，图片已经没了，"
                            "但备份里还留着清单 —— 删掉它才算彻底清干净。"):
            log(_l)

    for _l in wrap_disp("填短码或标签名，多个用空格分开。"):
        log(_l)
    for _l in wrap_disp("比如：a1 A2 或 blue_archive ebifurya"):
        log(_l)
    raw = ask_nav("删哪些？")
    if raw in (BACK, HOME) or not raw:
        return HOME if raw == HOME else None

    picked, bad = _pick_tags(raw, names, codes)
    if bad:
        log("  ⚠ 没认出来：%s" % " ".join(bad[:5]))
    if not picked:
        log("\n  ⚠ 没选中任何标签。")
        pause()
        return

    tot_n = sum(counts[names.index(n)] for n in picked)
    tot_b = sum(sizes[n] for n in picked)
    ui_clear()
    log(hr())
    log("  选中 %d 个标签（共 %d 张，%s）：" % (len(picked), tot_n, _sz(tot_b)))
    for n in picked:
        _t = "%d张 %s" % (counts[names.index(n)], _sz(sizes[n]))
        # 标签名按剩余宽度截 —— 33 个字符的长名字会把窄屏撑破
        _w2 = max(8, min(40, term_cols() - 7 - disp_width(_t)))
        log("     %s %s" % (pad_disp(n[:_w2], _w2), _t))
    log(hr())

    # 图片和清单是两件事：有人想彻底删干净，有人只想腾空间（图还在云盘里）
    _sc = menu("删到什么程度？",
               [("全删：图片+清单+备份，彻底不要了", "all"),
                ("只删清单，图片留着（脚本忘掉这个标签）", "manifest"),
                ("只删图片，清单留着（腾空间，以后不重复下）", "media")],
               default="1", allow_back=True, print_opts=True)
    if _sc in (BACK, HOME):
        return HOME if _sc == HOME else None
    if _sc not in ("all", "manifest", "media"):
        _sc = "all"

    if _sc == "all":
        for _l in wrap_disp("图片、清单、备份一起清，删了就没了。"):
            log(_l)
    elif _sc == "manifest":
        for _l in wrap_disp("图片会留在原文件夹，但脚本不再记得下过这些图。"):
            log(_l)
        for _l in wrap_disp("以后再下这个标签会从头重下（可能重复）。"):
            log(_l)
    else:
        for _l in wrap_disp("只删图片视频，清单留着 —— 腾出 %s，"
                            "以后不会重复下载。" % _sz(tot_b)):
            log(_l)

    v = (ask_nav("确定删？填 y 才删，别的都算取消", "") or "").strip().lower()
    if v not in ("y", "yes"):
        log("\n  已取消，什么都没动。")
        pause()
        return

    ok = fail = 0
    for nm in picked:
        if nm in orphan_names:
            # 图早就没了，只剩备份 —— 清掉备份就算完
            if _sc == "media":
                good, note = True, "本来就没图，跳过"
            else:
                good, note = wipe_orphan_backup(root, nm), "残留备份已清"
        else:
            good, note = _wipe_tag(root / nm, _sc)
        if good:
            log("     %s  —— %s" % (nm, note))
            ok += 1
        else:
            log("     %s  —— 没删干净（可能有文件被占用）" % nm)
            fail += 1

    log("\n  ✓ 处理 %d 个" % ok + (f"，失败 {fail} 个" if fail else ""))
    pause()


# ─────────────────────────────────────────────────────────────
# 导出：改成「标签_ID」+ 搬到临时文件夹，为压缩上传做准备
# ─────────────────────────────────────────────────────────────

EXPORT_STATE = ".export_state.json"


def _exp_state_path(root):
    return Path(root) / EXPORT_STATE


def export_load(root):
    f = _exp_state_path(root)
    if not f.exists():
        return {}
    try:
        return json.loads(f.read_text(encoding="utf-8")) or {}
    except Exception:
        return {}


def export_save(root, st):
    try:
        _exp_state_path(root).write_text(
            json.dumps(st, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def export_clear(root):
    try:
        _exp_state_path(root).unlink()
    except OSError:
        pass


def rename_to_tag_id(root, picked, dry_run=False):
    """把选中的标签里的文件改名为「标签_ID.ext」。

    为什么要改：导出后所有标签的图平铺在一个文件夹，光看一串数字
    分不清这张属于哪个标签。加上标签前缀，一眼就知道。

    安全性（跟统一文件名为 ID 那套一致）：
    - 只改能认出 ID 的文件，认不出的不动
    - 目标名已存在就跳过（不覆盖）
    - .part 半成品、隐藏文件（清单）跳过
    - 默认先预览
    """
    root = Path(root)
    renamed = skipped = 0
    problems = []
    for tag in picked:
        d = root / tag
        if not d.is_dir():
            continue
        for f in sorted(d.iterdir()):
            try:
                if not f.is_file() or f.name.startswith("."):
                    continue
                if f.suffix.lower() == ".part":
                    continue
                if f.suffix.lower() not in ALL_EXT and f.suffix.lower() != ".zip":
                    continue
                pid = id_of(f.name)
                if pid is None:
                    continue
                target = d / ("%s_%d%s" % (tag, pid, f.suffix))
                if f.name == target.name:
                    continue                      # 已经是这个名了
                if target.exists():
                    skipped += 1                  # 不覆盖，留着让你自己看
                    continue
                if not dry_run:
                    f.rename(target)
                renamed += 1
            except Exception as e:
                skipped += 1
                problems.append((f.name, str(e)))
    return renamed, skipped, problems


def _pick_tags_ui(root, title, tip):
    """列出标签让你用 aA 短码挑，返回 (选中的标签名列表, 全部名, 码, 数量, 体积)。"""
    tags = scan_tags(root)
    if not tags:
        log("\n  还没有任何标签（没有清单的文件夹不算）。")
        pause()
        return None
    # 大标签整块在上、小标签在下 —— 交错的话 a1/A1 看着乱还容易选错
    # 档内再按张数从多到少：整列读下来就是从大到小，好找
    tags = sorted(tags, key=lambda t: -t[1])
    tags = sort_by_tier(tags, lambda t: t[1])
    names = [t[0] for t in tags]
    counts = [t[1] for t in tags]
    codes = codes_for(counts)
    sizes = {}
    for nm in names:
        sizes[nm] = _dir_size(root / nm)
    for nm, c, code in zip(names, counts, codes):
        tail = "%d张 %s" % (c, _sz(sizes[nm]))
        _w = max(8, min(26, term_cols() - 7 - disp_width(tail)))
        log("  %s%s %s" % (pad_disp(code, 4), pad_disp(nm[:_w], _w), tail))
    for _l in wrap_disp("填短码或标签名，多个用空格分开（比如 a1 A2）。"
                        "直接回车 = 全选。"):
        log(_l)
    raw = ask_nav("选哪些？")
    if raw is HOME:
        return "HOME"
    if raw is BACK:
        return "BACK"
    if not (raw or "").strip():
        picked = list(names)
    else:
        picked, bad = _pick_tags(raw, names, codes)
        if bad:
            log("  ⚠ 没认出来：%s" % " ".join(bad[:5]))
    if not picked:
        log("\n  ⚠ 没选中任何标签。")
        pause()
        return None
    return picked, names, counts, codes, sizes


def _write_batch_info(folder, picked, real_counts, id_ranges, total_b,
                      batch="", done=False):
    """写「本批说明.txt」+ 每个标签的 ID 清单。"""
    folder = Path(folder)
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except Exception:
        return
    lines = []
    if batch:
        lines.append("批次：%s" % batch)
    lines.append("导出时间：%s" % time.strftime("%Y-%m-%d %H:%M"))
    lines.append("共 %d 个标签，%d 张，%s"
                 % (len(picked), sum(real_counts.values()), _sz(total_b)))
    lines.append("状态：%s" % ("全部完成" if done else "没导完（下次进来接着导）"))
    lines.append("")
    lines.append("文件名格式：标签_原ID.后缀")
    lines.append("排列：按标签实际文件数从小到大；标签内 ID 从大到小")
    lines.append("（相册按默认「新→旧」查看就是这个顺序）")
    lines.append("")
    lines.append("%s  %s  %s  %s" % (pad_disp("标签", 24), pad_disp("数量", 8),
                                     pad_disp("体积", 10), "ID 范围"))
    for t in picked:
        lo, hi = id_ranges.get(t) or (0, 0)
        lines.append("%s  %s  %s  %s"
                     % (pad_disp(t[:24], 24),
                        pad_disp(str(real_counts.get(t, 0)), 8),
                        pad_disp(_sz(_dir_size_for(t)), 10),
                        "%d~%d" % (lo, hi)))
    lines.append("")
    lines.append("每个标签的完整 ID 在同名 txt 里。")
    try:
        (folder / "本批说明.txt").write_text(
            "\n".join(lines), encoding="utf-8")
    except Exception:
        pass


_dir_size_for_cache = {}


def _dir_size_for(tag):
    return _dir_size_for_cache.get(tag, 0)


def _append_index(parent, batch, picked, real_counts, total_b):
    """往上级目录的「总索引.txt」追加一行。

    批次多了以后，想找某张图在哪个批次，先看这个文件就不用
    一个个点开每期的说明。也顺便防止同一个标签被传两遍。
    同名批次只留最新一条。
    """
    try:
        f = Path(parent) / "总索引.txt"
        line = "%s\t%s\t%d标签\t%d张\t%s" % (
            batch, time.strftime("%Y-%m-%d %H:%M"), len(picked),
            sum(real_counts.values()), _sz(total_b))
        old = []
        if f.exists():
            for l in f.read_text(encoding="utf-8", errors="ignore").splitlines():
                if l.strip():
                    old.append(l)
        # 同名批次原地替换，不加到末尾 —— 否则重导一次，
        # 第五期就跑到第六期后面去了，看着像顺序乱了
        hit = False
        out = []
        for l in old:
            if l.split("\t")[0] == batch:
                out.append(line); hit = True
            else:
                out.append(l)
        if not hit:
            out.append(line)
        f.write_text("\n".join(out) + "\n", encoding="utf-8")
    except Exception:
        pass


def do_export_move(root, dst, order, state, id_lists):
    """真正搬文件。

    ★ 顺序是反着写入的 ★
      目标（相册降序看到）：标签 数量少→多，标签内 ID 大→小
      => 写入必须：        标签 数量多→少，标签内 ID 小→大
    因为降序是从 mtime 最大的开始显示，写入顺序跟显示顺序正好相反。

    进度不额外记录：源文件夹剩几个就是还剩几个。
    中断后重开，扫一眼源目录就知道从哪继续，不存在「进度跟实际对不上」。
    """
    root = Path(root)
    dst = Path(dst)
    try:
        dst.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    # 时间戳接着目标文件夹里最大的继续 —— 保证跨次续传仍然严格递增
    try:
        have = [os.path.getmtime(dst / f) for f in os.listdir(dst)
                if (dst / f).is_file()]
    except OSError:
        have = []
    t0 = (max(have) if have else time.time())
    moved = skipped = 0
    problems = []
    for tag in order:                       # order 已经是「多→少」
        d = root / tag
        if not d.is_dir():
            continue
        files = []
        try:
            for f in sorted(d.iterdir()):
                if not f.is_file() or f.name.startswith("."):
                    continue
                if f.suffix.lower() == ".part":
                    continue
                if f.suffix.lower() not in ALL_EXT and f.suffix.lower() != ".zip":
                    continue
                pid = id_of(f.name)
                if pid is None:
                    continue
                files.append((pid, f))
        except OSError:
            continue
        files.sort(key=lambda x: x[0])      # ★ ID 小→大
        for pid, f in files:
            try:
                newname = "%s_%d%s" % (tag, pid, f.suffix)
                target = dst / newname
                if target.exists():
                    skipped += 1
                    continue
                try:
                    os.rename(str(f), str(target))   # 同分区 rename，原子
                except OSError:
                    shutil.move(str(f), str(target))  # 跨分区才真搬
                t0 += 1
                try:
                    os.utime(str(target), (t0, t0))
                except OSError:
                    pass
                moved += 1
            except Exception as e:
                skipped += 1
                problems.append((f.name, str(e)))
    return moved, skipped, problems


def export_wizard(cfg):
    """导出（移动）到临时文件夹，为压缩上传做准备。"""
    out = cfg.get("out_dir") or default_out_dir()
    root = Path(out)

    # 搬 5 万次文件名时，如果同时有个下载在动同一个标签文件夹，文件名会打架
    if not acquire_lock_or_die(root, why="导出"):
        return

    ui_clear()
    log(hr())
    log("   导出到临时文件夹")
    log(hr())
    for _l in wrap_disp("把选中的标签搬到临时文件夹，文件名统一成「标签_ID」，"
                        "你压缩上传、然后删掉就行。"):
        log(_l)
    for _l in wrap_disp("搬走后原标签文件夹只剩清单，脚本不会重复下载这些图。"):
        log(_l)

    # 上次没导完？
    st = export_load(root)
    if st and st.get("dst"):
        log("")
        for _l in wrap_disp("⚠ 上次「%s」没导完，还剩一些没搬。"
                            % st.get("batch", "")):
            log(_l)
        c = menu("怎么办？",
                 [("接着导完（推荐）", "resume"),
                  ("放弃上次的记录（已搬走的不会自己回来）", "drop")],
                 default="1", allow_back=True)
        if c is HOME:
            return HOME
        if c is BACK or c is None:
            return
        if c == "drop":
            export_clear(root)
            st = {}
            log("  已清除记录。")

    if st and st.get("dst"):
        dst = Path(st["dst"])
        batch = st.get("batch", "")
        picked = st.get("tags") or []
        order = st.get("order") or []
        for _l in wrap_disp("接着上次：%s" % st.get("batch", "")):
            log(_l)
    else:
        # ① 填文件夹名
        parent = cfg.get("export_dir") or str(Path(out).parent / "1上传")
        for _l in wrap_disp("临时文件夹建在哪？直接回车用这个："):
            log(_l)
        for _l in wrap_disp(parent):
            log(_l)
        v = ask_nav("上级目录", parent)
        if v in (BACK, HOME):
            return HOME if v is HOME else None
        parent = (v or "").strip() or parent
        cfg["export_dir"] = parent
        save_config(cfg)
        v = ask_nav("这批叫什么（文件夹名）")
        if v in (BACK, HOME):
            return HOME if v is HOME else None
        batch = (v or "").strip()
        if not batch:
            log("  ⚠ 没填名字。")
            pause()
            return
        dst = Path(parent) / batch
        # 先建出来：后面扫几万张要点时间，文件夹在那儿你就知道进行到哪了
        try:
            dst.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            log("  ⚠ 这个目录建不了：%s" % e)
            pause()
            return
        for _l in wrap_disp("已建好：%s" % dst):
            log(_l)

        # 要不要记进总索引（试导的时候可以关掉，免得把测试批次混进真索引）
        _def_idx = cfg.get("export_index", True)
        for _l in wrap_disp("导完后把这一批记进 总索引.txt 吗？"
                            "（试导/测试就填 n，不污染真索引）"):
            log(_l)
        v = ask_nav("记不记？直接回车=%s，填 n 不记"
                    % ("记" if _def_idx else "不记"), "")
        if v in (BACK, HOME):
            return HOME if v is HOME else None
        _s = (v or "").strip().lower()
        want_index = False if _s in ("n", "no") else _def_idx
        cfg["export_index"] = want_index
        save_config(cfg)

        # ② 选标签
        log("")
        r = _pick_tags_ui(root, "导出", "")
        if r in ("HOME", "BACK") or r is None:
            return
        picked = r[0]
        # ③ 按实际文件数升序，然后反着写（多→少）
        real = {}
        for t in picked:
            real[t] = _count_media(root / t)
        asc = sorted(picked, key=lambda t: real[t])
        order = list(reversed(asc))
        st = {"batch": batch, "dst": str(dst), "tags": picked,
              "order": order, "info_done": False, "want_index": want_index,
              "started": time.strftime("%Y-%m-%d %H:%M")}

    # 统计
    # 首次：从源目录扫，顺手存快照。
    # 续传：用上次的快照 —— 源目录已经搬走一部分了，现扫会少算，
    #       说明文件里就会出现「说明写 22132 张、清单只有 300 行」这种对不上。
    real_counts = {}
    id_ranges = {}
    total_b = 0
    snap = st.get("snap")
    if snap:
        real_counts = dict(snap.get("counts") or {})
        id_ranges = {k: tuple(v)
                     for k, v in (snap.get("ranges") or {}).items()}
        total_b = snap.get("total_b", 0)
        for t in picked:
            _dir_size_for_cache[t] = (snap.get("sizes") or {}).get(t, 0)
    else:
        for t in picked:
            cnt = _count_media(root / t)
            real_counts[t] = cnt
            b = _dir_size(root / t)
            total_b += b
            _dir_size_for_cache[t] = b
            ids = []
            try:
                for f in sorted((root / t).iterdir()):
                    if f.is_file() and not f.name.startswith("."):
                        pid = id_of(f.name)
                        if pid is not None:
                            ids.append(pid)
            except OSError:
                pass
            id_ranges[t] = (min(ids), max(ids)) if ids else (0, 0)
        st["snap"] = {
            "counts": real_counts,
            "ranges": {k: list(v) for k, v in id_ranges.items()},
            "sizes": {t: _dir_size_for_cache.get(t, 0) for t in picked},
            "total_b": total_b,
        }

    ui_clear()
    log(hr())
    log("  导出确认")
    log(hr())
    for _l in wrap_disp("搬到：%s" % dst):
        log(_l)
    for _l in wrap_disp("%d 个标签，%d 张，%s" % (len(picked),
                                                 sum(real_counts.values()),
                                                 _sz(total_b)), indent=2):
        log(_l)
    log("")
    for t in sorted(picked, key=lambda x: real_counts[x]):
        _t = "%d张 %s" % (real_counts[t], _sz(_dir_size_for(t)))
        _w2 = max(8, min(40, term_cols() - 7 - disp_width(_t)))
        log("     %s %s" % (pad_disp(t[:_w2], _w2), _t))
    log("")
    for _l in wrap_disp("移动后原文件夹只剩清单。已导过的不会重复导，"
                        "中断了下次进来可以接着导。"):
        log(_l)
    v = (ask_nav("确定开始？填 y 才开始，别的都算取消", "") or "").strip().lower()
    if v not in ("y", "yes"):
        log("\n  已取消，什么都没动。")
        pause()
        return

    try:
        dst.mkdir(parents=True, exist_ok=True)
    except Exception as e:
        log("  ⚠ 这个目录建不了：%s" % e)
        pause()
        return

    # 清单放上级目录，跟批次文件夹并列。
    # 打包时只选「第五期」这一层，清单就不会被打进 100GB 的包里，
    # 可以单独传（几十 KB），以后查这批有啥不用拖大包。
    info_dir = dst.parent / ("%s_说明清单" % batch)

    # ★ ID 清单必须在搬之前写 ★
    # 这时候源目录还是完整的。搬完再扫源目录就只剩空气了，
    # 中断一次清单就会残缺（说明写 22132 张、清单只有 300 行）。
    if not st.get("ids_done"):
        try:
            info_dir.mkdir(parents=True, exist_ok=True)
            for t in picked:
                ids = []
                try:
                    for f in sorted((root / t).iterdir()):
                        if f.is_file() and not f.name.startswith("."):
                            pid = id_of(f.name)
                            if pid is not None:
                                ids.append(pid)
                except OSError:
                    pass
                if ids:
                    ids.sort()
                    (info_dir / ("%s.txt" % t)).write_text(
                        "\n".join(str(i) for i in ids), encoding="utf-8")
            st["ids_done"] = True
        except Exception as e:
            log("  ⚠ ID 清单没写成：%s" % e)
    export_save(root, st)

    log("")
    for _l in wrap_disp("开始搬…可以挂机，关掉软件下次进来能接着导。"):
        log(_l)
    moved, skipped, probs = do_export_move(root, dst, order, st, None)
    log("\n  ✓ 搬了 %d 个" % moved)
    if skipped:
        log("  （跳过 %d 个：目标已存在或认不出 ID）" % skipped)
    if probs:
        log("  ⚠ %d 个没搬成：" % len(probs))
        for nm, err in probs[:5]:
            log("     %s  %s" % (nm, err))

    left = sum(_count_media(root / t) for t in picked)
    done = (left == 0)
    # 说明.txt 每次都重写 —— 状态会变（进行中 → 全部完成）
    try:
        info_dir.mkdir(parents=True, exist_ok=True)
        _write_batch_info(info_dir, sorted(picked,
                                           key=lambda x: real_counts[x]),
                          real_counts, id_ranges, total_b,
                          batch=batch, done=done)
        for _l in wrap_disp("说明和 ID 清单写在：%s" % info_dir):
            log(_l)
    except Exception as e:
        log("  ⚠ 说明没写成：%s" % e)

    if done:
        if st.get("want_index", True):
            _append_index(dst.parent, batch, picked, real_counts, total_b)
            for _l in wrap_disp("已记进 总索引.txt"):
                log("  " + _l.strip())
        else:
            for _l in wrap_disp("（这一批没记进总索引）"):
                log("  " + _l.strip())
        export_clear(root)
        for _l in wrap_disp("✓ 全部导完了"):
            log("\n  " + _l.strip())
    else:
        st["left"] = left
        export_save(root, st)
        for _l in wrap_disp("还剩 %d 张没导（下次进来可以接着导）" % left):
            log(_l)
    pause()


def blacklist_wizard(cfg):
    """标签黑名单：任何标签下载时都自动跳过这些。"""
    while True:
        bl = norm_blacklist(cfg.get("blacklist") or [])
        ui_clear()
        log(hr())
        log("   标签黑名单")
        log(hr())
        if bl:
            log(f"\n  当前有 {len(bl)} 个，任何标签下载时都会自动跳过：\n")
            for i, t in enumerate(bl, 1):
                log_opt(str(i), t)
        else:
            for _l in wrap_disp("现在是空的。加了之后，以后下任何标签都会"
                                "自动跳过这些标签的图（原则性的过滤）。"):
                log(_l)
        for _l in wrap_disp("想知道站上某个标签一共有多少张？进「下载标签」，"
                            "核对时会显示总数 —— 那个数也会扣掉黑名单。"):
            log(_l)

        c = menu("怎么办？",
                 [("添加标签", "add"), ("删除标签", "del"),
                  ("清空", "clear"), ("返回设置", "back")],
                 default="4", allow_back=False)
        if c is HOME or c == "back":
            return

        if c == "add":
            log("\n  多个用逗号隔开。比如：futa,yaoi")
            v = ask_nav("要屏蔽哪些标签？")
            if v in (BACK, HOME):
                continue
            add = norm_blacklist(str(v).replace("，", ",").split(","))
            if not add:
                log("  ⚠ 没填东西")
                continue
            new_bl = bl + [t for t in add if t not in bl]
            dup = [t for t in add if t in bl]
            cfg["blacklist"] = new_bl
            save_config(cfg)
            set_blacklist(new_bl)
            log(f"  ✓ 已加 {len(add) - len(dup)} 个"
                + (f"，{len(dup)} 个本来就有" if dup else ""))
            log(f"    现在共 {len(new_bl)} 个")

        elif c == "del":
            if not bl:
                log("  \u26a0 现在是空的，没得删")
                continue
            log("\n  填序号或标签名，多个用逗号隔开。")
            v = ask_nav("删掉哪些？")
            if v in (BACK, HOME):
                continue
            for tok in str(v).replace("，", ",").split(","):
                tok = tok.strip().lower()
                if not tok:
                    continue
                if tok.isdigit():
                    i = int(tok)
                    if 1 <= i <= len(bl):
                        bl.pop(i - 1)
                    else:
                        log(f"  \u26a0 没有第 {i} 个")
                elif tok in bl:
                    bl.remove(tok)
                else:
                    log(f"  \u26a0 黑名单里没有「{tok}」")
            cfg["blacklist"] = bl
            save_config(cfg)
            set_blacklist(bl)
            log(f"  ✓ 现在剩 {len(bl)} 个")

        elif c == "clear":
            if not bl:
                continue
            v = ask_nav(f"确定清空这 {len(bl)} 个？填 y 确认", "")
            if v.strip().lower() != "y":
                log("  \u2192 没改")
                continue
            cfg["blacklist"] = []
            save_config(cfg)
            set_blacklist([])
            log("  ✓ 已清空")


def suggest_multiword(tags, i, fetcher):
    """第 i 个片段查不到时，试试它跟后面几段是不是一个多词标签。

    Gelbooru 的多词标签用【下划线】连接（dressed_shadow_(meme)）。
    而脚本按空格切分标签，所以用户照着网页复制过来就会散成好几段，
    每段单独查都是 0 —— 看着像"这个标签下不了"。

    从 i 开始向后逐段合并查询，第一个有结果的就返回。
    """
    best = None
    for j in range(i + 1, len(tags)):
        merged = "_".join(tags[i:j + 1])
        try:
            n = fetcher.total_count(build_query(merged, None, None, None, "all"))
        except Exception:
            break
        if n > 0:
            best = (merged, n, j)      # 记下最靠后的成功合并，贪心取最长
    return best


def settings_menu(cfg):
    """设置：保存目录 / 速度 / 代理 / 账号。"""
    while True:
        out = cfg.get("out_dir") or default_out_dir()
        sp = cfg.get("speed", "safe")
        px = cfg.get("proxy", "")
        uid = cfg.get("user_id", "")
        ui_clear()
        log(hr())
        log("   设置")
        log(hr())
        # 都走 log_opt：放得下就一行，放不下就把后半截（当前值 / 括号说明）
        # 整体挪到第二行，不让终端从中间撕开
        # 「名称」列按显示宽度补齐，后面那列当前值才对得齐
        # （中文占两列，用 %-10s 那种按字符数补的写法会歪）
        _w = 12
        _bn = len(norm_blacklist(cfg.get("blacklist") or []))
        # 一张表同时管「显示」和「派发」。
        # 之前是两份列表（log_opt 一份、menu 元组一份）靠人工对齐，
        # 加一项忘改另一处，选「11 删除标签」就可能派发到别的动作。
        rows = [
            ("1", "保存目录", "out", out),
            ("2", "下载速度", "speed", dict(SPEED_MENU).get(sp, sp)),
            ("3", "代理地址", "proxy", px or "（未设置，直连）"),
            ("4", "账号", "acct", f"User ID = {uid or '（未设置）'}"),
            ("5", "网络诊断（连不上时用它）", "diag", ""),
            ("6", "清单诊断（查清单有没有洞）", "mdiag", ""),
            ("7", "清单恢复（误删了从备份捞回）", "restore", ""),
            ("8", "备份全部清单（立刻给每个标签存一份）", "bkall", ""),
            ("9", "备份位置", "bkroot",
             cfg.get("backup_dir") or "默认（在保存目录旁边）"),
            ("10", "查看状态（已下载 / 磁盘上还剩多少）", "status", ""),
            ("11", "删除标签（图片+清单+备份一起清）", "del", ""),
            ("12", "标签黑名单", "bl",
             f"已屏蔽 {_bn} 个" if _bn else "（未设置）"),
            ("13", "改文件名（标签_ID 或 纯 ID）", "renf", ""),
            ("14", "导出到临时文件夹（移动，打包上传用）", "exp", ""),
            ("16", "单键模式", "keys",
             "开（按键即选）" if _UI["keys"] else "关（要按回车）"),
            ("17", "暂停提示", "pause",
             "开（每屏停一下）" if _UI["pause"] else "关（不打断）"),
            ("18", "返回主菜单", "back", ""),
        ]
        for _k, _lbl, _act, _val in rows:
            if _val:
                log_opt(_k, pad_disp(_lbl, _w), _val)
            else:
                log_opt(_k, _lbl)
        c = menu("改哪一项？",
                 [(k, lbl, act) for k, lbl, act, _v in rows],
                 default="18", allow_back=False, print_opts=False)
        if c is HOME or c == "back":
            return

        if c == "keys":
            cfg["keys"] = not bool(cfg.get("keys"))
            _UI["keys"] = bool(cfg["keys"] and _UI["tty"])
            save_config(cfg)
            log("  ✓ 单键模式已" + ("开启：菜单按一下键就执行"
                                   if _UI["keys"] else "关闭：改回按回车"))

        elif c == "pause":
            cfg["pause"] = not bool(cfg.get("pause", True))
            _UI["pause"] = bool(cfg["pause"])
            save_config(cfg)
            log("  ✓ 暂停提示已" + ("开启" if _UI["pause"]
                                   else "关闭：不再每屏停一下"))

        elif c == "del":
            delete_tags_wizard(cfg)

        elif c == "bl":
            blacklist_wizard(cfg)

        elif c == "renf":
            rename_file_wizard(cfg)

        elif c == "exp":
            r = export_wizard(cfg)
            if r is HOME:
                return HOME

        elif c == "out":
            v = ask_nav("图片存到哪？", out)
            if v in (BACK, HOME):
                continue
            v = v.strip() or out
            try:
                Path(v).mkdir(parents=True, exist_ok=True)
            except Exception as e:
                log(f"  ⚠ 这个目录建不了：{e}")
                continue
            cfg["out_dir"] = v
            save_config(cfg)
            log(f"  ✓ 已改为 {v}")

        elif c == "speed":
            v = choose_speed(sp)
            if v in (BACK, HOME):
                continue
            cfg["speed"] = v
            save_config(cfg)
            log(f"  ✓ 已改为 {dict(SPEED_MENU)[v]}")

        elif c == "proxy":
            log("\n  一般不用填。只有 Termux 连不上、但浏览器能上时才需要。")
            log("  Clash 默认填 http://127.0.0.1:7890")
            v = ask_nav("代理地址（直接回车 = 清空，直连）", px)
            if v in (BACK, HOME):
                continue
            cfg["proxy"] = "" if v.upper() == "NONE" else v
            save_config(cfg)
            log(f"  ✓ 已改为 {cfg['proxy'] or '直连'}")

        elif c == "acct":
            log("\n  User ID 是纯数字，API Key 是字母数字长串。")
            v = ask_nav("User ID", uid)
            if v in (BACK, HOME):
                continue
            k = ask_nav("API Key", cfg.get("api_key", ""))
            if k in (BACK, HOME):
                continue
            if not v.isdigit():
                log("  ⚠ User ID 必须是纯数字，没改。")
                continue
            cfg["user_id"], cfg["api_key"] = v, k
            save_config(cfg)
            log("  ✓ 已更新账号")

        elif c == "mdiag":
            log("\n  诊断哪个标签？直接回车 = 全部扫一遍")
            v = ask_nav("标签名", "")
            if v in (BACK, HOME):
                continue
            diag_manifest(cfg, v.strip() or None)

        elif c == "diag":
            diagnose(cfg)
            pause()

        elif c == "restore":
            restore_manifest_wizard(cfg)

        elif c == "bkall":
            backup_all_wizard(cfg)

        elif c == "bkroot":
            _ask_backup_root(cfg, out)

        elif c == "status":
            show_status(cfg.get("out_dir") or default_out_dir())
            pause()


def scan_broken_manifests(root):
    """扫出「清单没了或坏了、但有备份可救」的标签。

    返回 [(目录, 备份数)]
    """
    root = Path(root)
    out = []
    if not root.exists():
        return out
    for d in sorted(root.iterdir()):
        if not d.is_dir() or d.name.startswith("."):
            continue
        if not manifest_is_broken(d):
            continue
        n = len(list_backups(d))
        if n:
            out.append((d, n))
    return out


def restore_manifest_wizard(cfg):
    """清单恢复：误删 / 写坏了，从自动备份里捞回来。"""
    out = cfg.get("out_dir") or default_out_dir()
    root = Path(out)

    broken = scan_broken_manifests(root)
    # 没坏的也列出来 —— 可能想回滚到之前的版本
    all_bk = []
    if root.exists():
        for d in sorted(root.iterdir()):
            if d.is_dir() and not d.name.startswith("."):
                bks = list_backups(d)
                if bks:
                    all_bk.append((d, bks))
    # 文件夹整个被删掉的：备份还在，但没地方可恢复 ——
    # 恢复时会自动把标签文件夹建回来
    orphans = scan_orphan_backups(root)
    for nm, _nb, _nid in orphans:
        all_bk.append((root / nm, list_backups(root / nm)))

    if not all_bk:
        log("\n  还没有任何清单备份。")
        log("  （下载时会自动备份，跑一次就有了）")
        pause()
        return

    if broken:
        log("\n  ⚠ 这些标签的清单没了 / 坏了，但有备份：")
        for d, n in broken:
            log("     %s  —— 有 %d 份备份" % (d.name, n))

    ui_clear()
    log(hr())
    log("   清单恢复")
    log(hr())
    log("\n  有备份的标签：\n")
    _orphan_names = {nm for nm, _, _ in orphans}
    _codes = codes_for([0] * len(all_bk))
    for (d, bks), _c in zip(all_bk, _codes):
        if d.name in _orphan_names:
            tag = "（文件夹没了）"
        else:
            tag = "（已损坏）" if any(d is b[0] for b in broken) else ""
        log(list_line(_c, d.name, "%d 份 %s" % (len(bks), tag)))

    raw = (ask_nav("\n恢复哪个？填短码，直接回车 = 回设置") or "").strip()
    if raw in (BACK, HOME) or not raw:
        return
    idx, okp = parse_codes(raw, _codes,
                             [d.name for d, _ in all_bk])
    if not okp or not idx:
        log("  ⚠ 没看懂。要填短码，比如 a1")
        pause()
        return

    for x in idx:
        d, bks = all_bk[x]
        ui_clear()
        log(hr())
        log("  %s" % d.name)
        log(hr())
        cur = 0
        try:
            mf = d / MANIFEST_NAME
            if mf.exists():
                cur = len(known_ids(json.loads(mf.read_text(encoding="utf-8"))))
        except Exception:
            pass
        log(f"  现在清单：{cur} 个 ID" if cur else "  现在清单：没了 / 读不了")
        log("\n  可恢复的备份（新的在前）：\n")
        for j, (f, mt, n) in enumerate(bks, 1):
            log("  %d) %s   %d 个 ID   %s"
                % (j, time.strftime("%m-%d %H:%M:%S", time.localtime(mt)),
                   n, human(f.stat().st_size)))
        v = (ask_nav("恢复哪份？（1 = 最新，直接回车跳过）") or "").strip()
        if not v or v in (BACK, HOME):
            continue
        if not v.isdigit() or not (1 <= int(v) <= len(bks)):
            log("  ⚠ 请填 1~%d 的数字" % len(bks))
            continue
        src = bks[int(v) - 1][0]
        try:
            m = json.loads(src.read_text(encoding="utf-8"))
            # 标签文件夹整个被删过 —— 先建回来，不然清单没地方落
            if not d.exists():
                d.mkdir(parents=True, exist_ok=True)
                log(f"  · 标签文件夹没了，已重建：{d.name}")
            # 坏清单先另存一份，别直接覆盖掉
            mf = d / MANIFEST_NAME
            if mf.exists():
                try:
                    mf.rename(d / (MANIFEST_NAME + ".broken"))
                    log(f"  · 旧的坏清单已另存为 {MANIFEST_NAME}.broken")
                except Exception:
                    pass
            save_manifest(d, m)
            log(f"  ✓ 已恢复，清单现在 {len(known_ids(m))} 个 ID")
        except Exception as e:
            log(f"  ✗ 恢复失败：{e}")
    pause()


def download_wizard(cfg, redownload=False, preset_tags=None,
                    skip_tag_step=False, quick=False):
    """分步向导：标签 → 方向 → 过滤 → 速度 → 确认。

    用步骤状态机实现，所以每一步都能 b 退回上一步，不用重头再来。
    preset_tags  ：预先填好的标签（"继续没下完的"用这个）
    skip_tag_step：True 时第 1 步直接显示已选标签（还能 b 回去改）
    quick        ：续传用。第 1 步回车后直接开下，不再问方向/过滤/速度
                   —— 那些上次都设过了，重复问一遍纯属折磨
    返回：构造好的 args（交给 main 执行）／ HOME（用户要回主菜单）
    """
    key, uid = cfg.get("api_key", ""), cfg.get("user_id", "")
    out = cfg.get("out_dir") or default_out_dir()
    proxy = cfg.get("proxy", "") or None
    TOTAL = 5

    st = {"tags": list(preset_tags or []), "plan": {}, "chosen": [],
          "min_score": None, "score_map": {}, "excl": "", "only": "",
          "speed": cfg.get("speed", "safe")}

    def hdr(n, title):
        ui_clear()
        log(hr())
        log(f"   {'强制补回' if redownload else '下载'}向导  "
            f"[{n}/{TOTAL}] {title}")
        log(hr())

    step = 1
    first_round = True
    while True:
        # ══════════ 第 1 步：标签 ══════════
        if step == 1:
            hdr(1, "标签")
            if skip_tag_step and first_round and st["tags"]:
                # 从「继续没下完的」进来的：直接确认，b 就能改
                log(f"  接着下这些：{' '.join(st['tags'])}")
                v = ask_nav("回车继续，或重新填标签（b 可返回主菜单）",
                            default=" ".join(st["tags"]))
                if v is HOME:
                    return HOME
                if v is BACK:
                    return HOME          # 第 1 步的后退 = 回主菜单
                first_round = False
                tags = v.split()
                if not tags:
                    log("  ⚠ 至少要填一个标签")
                    continue
                st["tags"] = tags
                if quick:
                    # 续传：直接开下。方向留给 iter_tag 按清单状态自己判断，
                    # 评分下限从清单读（不然查询条件对上不了，会退化成全量重扫）
                    for t in tags:
                        st["chosen"].append((t, None, None, "id"))
                        mf = Path(out) / safe_name(t) / MANIFEST_NAME
                        try:
                            if mf.exists():
                                mm = json.loads(
                                    mf.read_text(encoding="utf-8"))
                                if mm.get("min_score") is not None:
                                    # 按标签各记各的，别让一个值套给所有
                                    st["score_map"][t] = mm["min_score"]
                        except Exception:
                            pass
                    break
                step = 2
                continue
            for _l in wrap_disp("多个用空格隔开。画师名、角色名、通用标签都行。"):
                log("  " + _l.strip())
            log("  示例：  asanagi")
            log("  示例：  asanagi kantoku yoneyama_mai")
            for _l in wrap_disp("⚠ 标签本身带空格的（网页上显示成两个词），"
                                "要用下划线连起来："
                                "dressed shadow (meme) → dressed_shadow_(meme)"):
                log("  " + _l.strip())
            v = ask_nav("想下载哪些标签？")
            if v is HOME or v is BACK:
                return HOME
            tags = v.split()
            if not tags:
                log("  ⚠ 至少要填一个标签")
                continue
            st["tags"] = tags
            step = 2
            continue

        # ══════════ 第 2 步：核对 + 方向 ══════════
        if step == 2:
            hdr(2, "核对标签 · 选择方向")
            log("  正在测试能不能连上 Gelbooru…")
            ok = False
            for attempt in range(3):
                f = Fetcher(key, uid, speed="normal", proxy=proxy)
                try:
                    if f.wait_for_network():
                        log("  ✓ 连上了")
                        ok = True
                        break
                finally:
                    f.close()
                if attempt < 2:
                    log("\n  ✗ 连不上。常见原因：")
                    log("    1. Clash 没开，或者节点挂了")
                    log("    2. Clash 开了「分应用代理」但没勾 Termux")
                    log("    3. Clash 的 TUN 模式没开（Termux 不认系统代理）")
                    pv = ask_nav("  填 Clash 代理地址后重试\n"
                                 "    Clash 默认填 http://127.0.0.1:7890",
                                 cfg.get("proxy", ""))
                    if pv is BACK or pv is HOME:
                        break
                    proxy = pv or None
                    cfg["proxy"] = pv
                    save_config(cfg)
            if not ok:
                log("\n  还是连不上。先确认浏览器能打开 gelbooru.com，再回来重试。")
                c = menu("怎么办？", [("重试", "retry"), ("改代理地址", "proxy"),
                                      ("回主菜单", "home")], default="3")
                if c == "retry":
                    continue
                if c == "proxy":
                    pv = ask_nav("代理地址", cfg.get("proxy", ""))
                    if pv not in (BACK, HOME):
                        proxy = pv or None
                        cfg["proxy"] = pv
                        save_config(cfg)
                    continue
                return HOME

            log("\n◆ 正在核对标签…")
            _nbl = len(norm_blacklist(cfg.get("blacklist") or []))
            if _nbl:
                for _l in wrap_disp(f"（已按黑名单过滤 {_nbl} 个标签，"
                                    "下面的数量是扣过的）"):
                    log("  " + _l.strip())
            fetcher = Fetcher(key, uid, speed=cfg.get("speed", "safe"),
                              proxy=proxy)
            chosen, go = [], None
            try:
                for _ti, t in enumerate(st["tags"]):
                    q = build_query(t, None, None, None, "all")
                    n = fetcher.total_count(q)
                    mark = "✓" if n > 0 else "✗"
                    log(f"  {mark} {t:<30} 命中 {n if n >= 0 else '未知'} 个")
                    if n == 0:
                        # 多词标签被空格拆散了？能拼出有结果的就直接换成它。
                        # 原来要按 u 确认，后来改自动：这一段单独查本来就是 0，
                        # 换掉没有任何损失，问一句反而多一步。
                        _sg = suggest_multiword(st["tags"], _ti, fetcher)
                        if _sg:
                            _mg, _mn, _mj = _sg
                            st["tags"] = (st["tags"][:_ti] + [_mg]
                                          + st["tags"][_mj + 1:])
                            for _l in wrap_disp(
                                    f"↳「{t}」没结果，已自动换成多词标签"
                                    f"「{_mg}」（{_mn} 个）。空格隔开的是多个标签，"
                                    "标签自身的空格要写成下划线。",
                                    indent=6):
                                log(_l)
                            go = "recheck"
                            break
                        for _l in wrap_disp(f"⚠ 「{t}」没有结果，已跳过。"
                                            "去 Gelbooru 核对拼写。",
                                            indent=6):
                            log(_l)
                        continue
                    if redownload:
                        chosen.append((t, None, None, "id"))
                        continue
                    m = load_manifest(Path(out) / safe_name(t), q)
                    if m and known_ids(m):
                        picked = _ask_resume(t, n, m, len(chosen) == 0,
                                             speed=st.get("speed"))
                        if picked is HOME:
                            go = "home"
                            break
                        if picked is BACK:
                            go = "back"
                            break
                        if picked is None:
                            continue
                        chosen.append(_norm_plan(picked))
                    else:
                        # 第一次下这个标签。数量大的要问下上限，
                        # 不然东方project 这种百万级的会跑到天荒地老。
                        picked = _ask_limit(t, n, speed=st.get("speed"))
                        if picked is HOME:
                            go = "home"
                            break
                        if picked is BACK:
                            go = "back"
                            break
                        chosen.append(_norm_plan(picked))
            finally:
                fetcher.close()

            if go == "home":
                return HOME
            if go == "back":
                continue
            if go == "recheck":
                continue          # 标签列表被改过了，重新核对一遍
            if not chosen:
                log("\n  ⚠ 没有可下载的标签。")
                c = menu("怎么办？", [("重新填标签", "again"),
                                      ("回主菜单", "home")], default="1")
                if c is HOME or c == "home":
                    return HOME
                step = 1
                continue
            st["chosen"] = chosen
            step = 3
            continue

        # ══════════ 第 3 步：过滤 ══════════
        if step == 3:
            hdr(3, "过滤条件（可以全部跳过）")
            # 先看一个标签的评分分布，再让人选 —— 不然不知道该填 10 还是 100
            # 每个标签的评分下限各存各的 —— 热门和小众标签的分数
            # 完全不是一个量级，一个值套所有标签会误伤
            _sm = dict(st.get("score_map") or {})

            _use = menu("要不要按评分过滤？",
                        [("不过滤（推荐，直接回车）", "no"),
                         ("要过滤，逐个标签填", "yes")],
                        default="1", allow_back=True, print_opts=True)
            if _use is HOME:
                return HOME
            if _use is BACK:
                step = 2
                continue

            if _use != "yes":
                _sm = {}
                st["score_map"] = {}
                st["min_score"] = None
            else:
                for _l in wrap_disp("填了评分，下次再下这个标签会自动沿用，"
                                    "想改随时能改。"):
                    log(_l)
                _i = 0
                while _i < len(st["tags"]):
                    _t = st["tags"][_i]
                    _prev = _sm.get(_t)
                    if _prev is None:
                        _d0 = Path(out) / safe_name(_t)
                        _m0 = load_manifest(_d0, None, any_query=True)
                        if _m0 and _m0.get("min_score") is not None:
                            _prev = _m0["min_score"]
                    try:
                        fq = Fetcher(key, uid, speed="normal", proxy=proxy)
                        try:
                            ms = ask_min_score(
                                fq, build_query(_t, None, None, None, "all"),
                                _t, _prev)
                        finally:
                            fq.close()
                    except Exception:
                        ms = _prev
                    if ms is HOME:
                        return HOME
                    if ms is BACK:
                        # 退回上一个标签；第一个就按 b 才回第 2 步
                        if _i == 0:
                            step = 2
                            break
                        _i -= 1
                        continue
                    if ms is not None:
                        _sm[_t] = ms
                    _i += 1
                else:
                    st["score_map"] = _sm
                    # 全局值取第一个（队列/命令行回退用）
                    st["min_score"] = next(
                        (_sm[t] for t in st["tags"] if t in _sm), None)
                if step == 2:
                    continue

            ex = ask_nav("排除哪些标签？逗号分隔\n  常用：monochrome,comic,sketch", "")
            if ex is HOME:
                return HOME
            if ex is BACK:
                continue          # 退回评分那一问
            st["excl"] = ex

            on = ask_nav("必须包含哪些标签？逗号分隔\n  常用：1girl,solo", "")
            if on is HOME:
                return HOME
            if on is BACK:
                step = 3
                continue

            sp = choose_speed(st["speed"])
            if sp is HOME:
                return HOME
            if sp is BACK:
                step = 3
                continue
            st["speed"] = sp
            cfg["speed"] = sp
            save_config(cfg)
            step = 5
            continue

        # ══════════ 第 5 步：确认 ══════════
        if step == 5:
            hdr(5, "确认")
            sp = st["speed"]
            est = SPEED[sp]["delay"] + 0.4
            log(f"  操作：{'强制补回' if redownload else '下载'}")
            log(f"  标签：{', '.join(t for t, _, _, _ in st['chosen'])}")
            log(f"  目录：{out}")
            log(f"  速度：约 {est:.1f} 秒 1 个")
            _sm = st.get("score_map") or {}
            if len(_sm) == 1:
                log(f"  评分：≥ {list(_sm.values())[0]}")
            elif len(_sm) > 1:
                log("  评分：")
                for _t in st["tags"]:
                    if _t in _sm:
                        log(f"     {_t}  ≥ {_sm[_t]}")
            if st["excl"].strip():
                log(f"  排除：{st['excl']}")
            if st["only"].strip():
                log(f"  必须包含：{st['only']}")
            for _l in wrap_disp("▸ 想停：按 音量减 + C，"
                               "已下载的文件会保留，下次接着下。"):
                log("  " + _l.strip())
            for _l in wrap_disp("▸ VPN 断了不用管，脚本会自己等着，"
                               "你连上它自动继续。"):
                log("  " + _l.strip())
            c = menu("开始吗？", [("开始", "go"), ("上一步（改速度）", "back"),
                                  ("回主菜单", "home")], default="1")
            if c is HOME or c == "home":
                return HOME
            if c is BACK or c == "back":
                step = 4
                continue
            break

    class A:
        pass
    args = A()
    args.tags = [t for t, _, _, _ in st["chosen"]]
    args.out = out
    args.plan = {t: (mode, cap, sort) for t, mode, cap, sort in st["chosen"]}
    args.api_key, args.user_id = key, uid
    args.media = "all"
    args.min_score = st["min_score"]
    args.score_map = dict(st.get("score_map") or {})
    args.ratings = None
    args.exclude = [f"-{t.strip()}" for t in st["excl"].split(",") if t.strip()]
    args.only = [t.strip() for t in st["only"].split(",") if t.strip()]
    args.speed = st["speed"]
    args.delay = None
    args.proxy = proxy
    args.fresh = False
    args.mode = None
    args.max_files = None
    args.max_pages = 20000
    args.incremental = False
    args.dry_run = False
    args.tags_file = None
    args.redownload = redownload
    # 排序：取第一个标签的选择作默认值（main 里会按每个标签的 plan 各自覆盖）
    sorts = [s for _, _, _, s in st["chosen"] if s]
    args.sort_by = sorts[0] if sorts else "id"
    args.verify = False
    args.status = False
    args.diagnose = False
    return args


def scan_tags(root):
    """扫描出所有「可以补新」的标签（有清单、且下过东西的文件夹）。

    返回 [(标签名, 已下载数, 最新ID), ...]，按名称排序，好找。
    """
    root = Path(root)
    if not root.exists():
        return []
    out = []
    for d in sorted(root.iterdir()):
        if not d.is_dir():
            continue
        # 备份目录（.manifest_backup）不是标签，别当标签扫进去
        if d.name.startswith("."):
            continue
        mf = d / MANIFEST_NAME
        if not mf.exists():
            continue
        try:
            m = json.loads(mf.read_text(encoding="utf-8"))
            n = len(known_ids(m))
            if n > 0:
                out.append((d.name, n, m.get("max_id")))
        except Exception:
            pass
    return out


def scan_older_tags(root):
    """列出可以补旧的标签（还没下到最老端的）。"""
    root = Path(root)
    out = []
    if not root.exists():
        return out
    for d in sorted(root.iterdir()):
        if not d.is_dir():
            continue
        # 备份目录（.manifest_backup）不是标签，别当标签扫进去
        if d.name.startswith("."):
            continue
        mf = d / MANIFEST_NAME
        if not mf.exists():
            continue
        try:
            m = json.loads(mf.read_text(encoding="utf-8"))
        except Exception:
            continue
        have = len(known_ids(m))
        oldest_done = m.get("oldest_complete")
        out.append((d.name, have, bool(oldest_done), _task_line(load_task(d))))
    return out


def redownload_wizard(cfg):
    """强制补回：按标签选，把删掉的图补回来。

    改成列表选择而不是手输标签名 —— 顺便能看出「哪些真删了多少」。
    """
    key, uid = cfg.get("api_key", ""), cfg.get("user_id", "")
    out = cfg.get("out_dir") or default_out_dir()
    proxy = cfg.get("proxy", "") or None
    root = Path(out)

    cands = []
    if root.exists():
        for d in sorted(root.iterdir()):
            if not d.is_dir():
                continue
            # 备份目录（.manifest_backup）不是标签，别当标签扫进去
            if d.name.startswith("."):
                continue
            mf = d / MANIFEST_NAME
            if not mf.exists():
                continue
            try:
                m = json.loads(mf.read_text(encoding="utf-8"))
            except Exception:
                continue
            known = len(known_ids(m))
            if not known:
                continue
            on_d = sum(1 for f in media_files(d) if id_of(f.name) is not None)
            cands.append((d.name, known, on_d))
    # 缺得多的排前面
    cands.sort(key=lambda x: -(x[1] - x[2]))
    cands = [c for c in cands if c[1] > c[2]]

    if not cands:
        log("\n  没有需要补回的（所有标签磁盘上都是齐的）。")
        pause()
        return HOME

    ui_clear()
    log(hr())
    log("   强制补回（误删的图重新下）")
    log(hr())
    log("\n  这些标签有图被删掉了：\n")
    cands = sort_by_tier(cands, lambda c: c[1])
    _codes = codes_for([c[1] for c in cands])
    for (name, known, on_d), _c in zip(cands, _codes):
        log(list_line(_c, name,
                    "已下载 %d / 磁盘上 %d → 缺 %d 个"
                    % (known, on_d, known - on_d)))
    log("\n  a1 A2     补第 1 个和第 2 个")
    log("  a1-a5     连续补 5 个")
    log("  all / 回车  全部补回")
    log("  0         回主菜单")

    raw = (ask_nav("补回哪些？") or "").strip()
    if raw in (BACK, HOME) or raw == "0":
        return HOME
    if raw in ("", "all", "ALL"):
        chosen = [c[0] for c in cands]
    else:
        # 用短码而不是纯数字：数字会被逐字符拆，
        # 而且以前「填 1 = 全部」的规则在这里会误伤（想补第 1 个结果全补了）
        idx, okp = parse_codes(raw, _codes,
                                 [c[0] for c in cands])
        if not okp or not idx:
            log("  ⚠ 没看懂。要填短码，比如 a1 或 a1-a5")
            pause()
            return HOME
        chosen = [cands[i][0] for i in idx]

    log("\n  正在测试能否连上 Gelbooru…")
    f = Fetcher(key, uid, speed="normal", proxy=proxy)
    try:
        if not f.wait_for_network():
            log("\n  ✗ 连不上。去「网络诊断」看看，或者换个节点。")
            pause()
            return HOME
    finally:
        f.close()
    log("  ✓ 连上了\n")

    class A:
        pass
    args = A()
    args.tags = chosen
    args.out = out
    args.plan = {}
    args.api_key, args.user_id = key, uid
    args.media = "all"
    args.min_score = None
    args.ratings = None
    args.exclude = []
    args.only = []
    args.speed = cfg.get("speed", "safe")
    args.delay = None
    args.proxy = proxy
    args.fresh = False
    args.mode = None
    args.max_files = None
    args.max_pages = 20000
    args.incremental = False
    args.dry_run = False
    args.tags_file = None
    args.redownload = True
    args.sort_by = "id"
    args.inherit_query = True
    args.verify = False
    args.status = False
    args.diagnose = False
    return args


def fmt_hms(n, speed=None):
    """按「当前速度档」把请求数/张数换算成人能读的时间。

    各处提示统一用它 —— 不然同一个标签在补新显示 30 分钟、
    在下载向导显示 2 小时，会让人怀疑。

    n 可以是「请求数」也可以是「要下的张数」——
    因为 1 张图就是 1 次请求，两者等价。
    """
    secs = n * sec_per_req(speed)
    if secs < 60:
        return "%d 秒" % max(1, round(secs))
    if secs < 3600:
        return "%.0f 分钟" % (secs / 60)
    return "%.1f 小时" % (secs / 3600)


def code_letter(cnt, three_tier=False):
    """已下载数 → 短码字母。

    三档（补漏）：a 小 / b 中 / c 大
    两档（其它）：a 小 / A 大
    """
    try:
        c = int(cnt)
    except (TypeError, ValueError):
        return "b" if three_tier else "A"
    if c <= SMALL_MAX:
        return "a"
    if three_tier:
        return "b" if c <= GAP_BIG_MIN else "c"
    return "A"


def sort_by_tier(rows, key, three_tier=False):
    """按档位重排：大 → 中 → 小。档内**保持调用方给的顺序**。

    为什么要这个：codes_for 是按传入顺序编号的。列表要是按标签名
    （或缺口大小之类）排，a1 / A1 会交错出现 —— 短码看着乱，
    还容易选错档。分组后大标签整块在上、小标签整块在下，
    档内编号也跟着连续。

    档内不改顺序：调用方多半已经按缺口、数量之类排过了，那是有意义的
    （比如「强制补回」按缺口降序），分组不该把它打乱。
    sorted 是稳定排序，所以档内原顺序天然保留。
    """
    def rank(r):
        try:
            L = code_letter(key(r), three_tier)
        except Exception:
            L = "a"
        if three_tier:
            return {"c": 0, "b": 1, "a": 2}.get(L, 1)
        return {"A": 0, "a": 1}.get(L, 1)
    try:
        return sorted(rows, key=rank)
    except Exception:
        return list(rows)


def codes_for(counts, three_tier=False):
    """按显示顺序给列表编短码。counts = [已下载数, ...]

    同档位各从 1 起数，所以序号在档内连续。
    数字不卡 99：超过就是 a100、a101，档位含义不变，只是多输一位。
    """
    out, n = [], {}
    for c in counts:
        L = code_letter(c, three_tier)
        n[L] = n.get(L, 0) + 1
        out.append("%s%d" % (L, n[L]))
    return out


def parse_codes(raw, codes, names=None):
    """解析短码输入，支持：

        a1 A2      单个，空格分隔
        a1,A2      逗号分隔（中文逗号也认）
        a1-a5      连续区间
        a1-a5,A2   混合
        all / 全部  全选

    codes 是与列表平行的短码（['a1','A1',...]）。
    names 是与列表平行的标签名 —— 传了就也能直接填标签名
    （提示写的是「填短码或标签名」，得真的认才行）。
    区间（a1-a5）只认短码：标签名里可能带横杠。

    兼容旧调用直接传个数（int）—— 退化成 a1..aN。

    返回 (索引列表 0-based, 是否合法)。
    """
    if isinstance(codes, int):        # 旧调用传的是个数
        codes = ["a%d" % i for i in range(1, codes + 1)]
    raw = (raw or "").strip().replace("，", ",")
    if not raw:
        return [], True
    if raw.lower() in ("all", "全部", "*"):
        # 注意括号：写成 list(range(...), True) 会当成 list(可迭代, 无)
        # → TypeError「list expected at most 1 argument」，填 all 直接崩
        return (list(range(len(codes))), True)

    # 大小写有意义：a 是小标签，A 是中/大标签，不能统一转小写
    pos = {}
    for i, c in enumerate(codes):
        pos.setdefault(c, i)
    # 标签名也建个索引。精确匹配、不做大小写折叠 ——
    # 免得真有个标签叫 a1 时被短码抢走
    npos = {}
    if names:
        for i, nm in enumerate(names):
            if nm:
                npos.setdefault(str(nm), i)

    picked, seen = [], set()
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part[1:]:           # 区间 a1-a5（只认短码）
            a, _, b = part.partition("-")
            ia, ib = pos.get(a.strip()), pos.get(b.strip())
            if ia is None or ib is None or ia > ib:
                return [], False
            for x in range(ia, ib + 1):
                if x not in seen:
                    seen.add(x)
                    picked.append(x)
            continue
        for tok in part.split():      # 单个 a1 A2，或标签名
            tok = tok.strip()
            ix = pos.get(tok)
            if ix is None:
                ix = npos.get(tok)    # 短码没命中，再按标签名找
            if ix is None:
                return [], False
            if ix not in seen:
                seen.add(ix)
                picked.append(ix)
    return picked, True

# 补漏：按「已下载数量」分三档，方便挑着扫
# 阈值就是已下载的 ID 个数（不是站上总数）
# 直接复用上面统一定义的 SMALL_MAX / GAP_BIG_MIN，别在这儿另起一套
GAP_SMALL_MAX = SMALL_MAX


def gap_tag_rows(root):
    """补漏用的标签列表。

    返回 [(标签名, 已下载数, ID跨度, 预估请求数), ...]

    为什么要算「ID 跨度」：
      补漏是**翻整个 min_id…max_id 区间**，不是只翻缺的那几张。
      所以耗时取决于跨度，跟已下载多少关系不大 ——
      一个只下了 800 张的标签，如果 ID 是散着分布的，
      跨度可能有 1 万，扫起来比下了 5000 张的还慢。
      这个数字必须摆出来，不然会误判。
    """
    root = Path(root)
    rows = []
    if not root.exists():
        return rows
    for d in sorted(root.iterdir()):
        if not d.is_dir() or d.name.startswith("."):
            continue
        mf = d / MANIFEST_NAME
        if not mf.exists():
            continue
        try:
            m = json.loads(mf.read_text(encoding="utf-8"))
            n = len(known_ids(m))
            if n <= 0:
                continue
            lo, hi = m.get("min_id"), m.get("max_id")
            span = (int(hi) - int(lo)) if (lo and hi and hi > lo) else 0
            # 请求数 = 区间内帖子数 / 100（不是 ID 跨度 / 100！）
            # 已下载数是帖子数的下限，所以这是保守估计
            rows.append((d.name, n, span, n // 100 + 1))
        except Exception:
            pass
    return rows


def list_line(code, name, tail, cols=None):
    """通用列表行：编号 + 标签名 + 尾巴（数字/状态那些）。

    标签名宽度**按剩余空间算**，不是写死 26 / 28 ——
    写死的话，尾巴一长（比如「已下载 1000 / 磁盘上 800 → 缺 200 个」）
    整行就冲到 70 多列，手机上折得没法看。
    宁可把标签名截短，也不让整行折行。
    """
    cols = cols or term_cols()
    lead = 2 + max(4, len(str(code))) + 1   # "  1a  "
    # 尾巴特别长时（比如「已下载 448649 / 磁盘上 0 → 缺 448649 个」有 40 列），
    # 光靠截标签名到 8 列还是会超 —— 所以下限放到 6，
    # 极端情况宁可标签名只剩 6 个字符，也别让整行被终端从中间撕开。
    name_w = max(6, min(28, cols - lead - disp_width(tail) - 1))
    return "  %-4s %-*s %s" % (code, name_w, name[:name_w], tail)


def pick_gap_layout(rows, cols=None):
    """补漏列表用哪一档排版 —— 跟待办一样，整列统一，不各行其是。

    rows 每项：(name, cnt, est)
    """
    cols = cols or term_cols()
    lead = 6  # "  2a  " 前缀
    # 「⚠慢」里 ⚠ 也占 2 列，加前置空格共 6 列，得预留够
    for tagw, numfmt, reqfmt in ((20, "已下 %d 张", "约 %d 次请求"),
                                 (18, "已下 %d 张", "约 %d 次"),
                                 (14, "%d张", "约 %d 次"),
                                 (10, "%d张", "%d次")):
        ok = True
        for row in rows:
            name, cnt, est = row[0], row[1], row[2]
            warn = row[3] if len(row) > 3 else ""
            body = "%-*s %s  %s" % (tagw, name[:tagw],
                                    numfmt % cnt, reqfmt % est)
            w = disp_width(body) + (2 + disp_width(warn) if warn else 0)
            if lead + w > cols:
                ok = False
                break
        if ok:
            return (tagw, numfmt, reqfmt)
    return (10, "%d张", "%d次")


def gap_line(code, name, cnt, est, warn="", layout=None):
    """补漏列表的一行。**按终端宽度自适应**。

        2a  blue_archive      已下 829 张  约 9 次请求
        2a  blue_archive      829张  约 9 次
        2a  blue_arch         829张  9次

    同样是「从宽到窄试」，layout 由 pick_gap_layout 统一给。
    """
    if layout is None:
        layout = pick_gap_layout([(name, cnt, est)])
    tagw, numfmt, reqfmt = layout
    body = "%-*s %s  %s" % (tagw, name[:tagw], numfmt % cnt, reqfmt % est)
    return "  %-4s %s%s" % (code, body, ("  " + warn) if warn else "")


def fill_gaps_wizard(cfg):
    """补漏：扫 min_id … max_id 之间有没有洞。

    什么情况会有洞：
      你先下了 1~10000（当时全站就这么多）
      后来站上 3 万张，你按「最新」补，从 30000 往回下了 1 万张
      → 20001~30000 有了，但 10001~20000 这段**两头都够不着**，永远漏了

    补新只管 max_id 右边，补旧只管 min_id 左边，
    **这一段只有补漏能补**。
    """
    key, uid = cfg.get("api_key", ""), cfg.get("user_id", "")
    out = cfg.get("out_dir") or default_out_dir()
    proxy = cfg.get("proxy", "") or None
    sp = cfg.get("speed", "safe")

    all_tags = scan_tags(out)
    if not all_tags:
        log("\n  还没有下载过任何标签，先去「下载标签」下一个吧。")
        pause()
        return HOME

    ui_clear()
    log(hr())
    log("   补漏")
    log(hr())
    log("")
    # 先探一次网络：不然选了半天标签，才发现根本连不上
    _f0 = Fetcher(key, uid, speed=sp, proxy=proxy)
    try:
        if not _f0.wait_for_network():
            log("\n  ✗ 连不上。去主菜单「网络诊断」看看，或者换个节点。")
            pause()
            return HOME
    finally:
        _f0.close()
    for _l in wrap_disp("补的是「已下载区间中间」缺掉的部分"
                        "（两头都够不着的那种）"):
        log(_l)
    log("")
    log(f"  共 {len(all_tags)} 个标签（读的本地清单，不联网）\n")

    rows = gap_tag_rows(out)
    if not rows:
        log("\n  还没有可补漏的标签。")
        pause()
        return HOME

    # 按已下载数分三档
    g_small = [r for r in rows if r[1] <= GAP_SMALL_MAX]
    g_mid   = [r for r in rows if GAP_SMALL_MAX < r[1] <= GAP_BIG_MIN]
    g_big   = [r for r in rows if r[1] > GAP_BIG_MIN]
    for g in (g_small, g_mid, g_big):
        g.sort(key=lambda x: -x[1])

    groups, order = {}, []
    # 大 → 中 → 小：跟其它列表一致（A 在上、a 在下）
    for gid, lst in ((4, g_big), (3, g_mid), (2, g_small)):
        if lst:
            groups[gid] = [r[0] for r in lst]
            order.append((gid, lst))
    tag_of = {r[0]: r for r in rows}

    # 小标签 a1 a2…，中标签 b1 b2…，大标签 c1 c2…
    # 字母 = 档位，数字不设上限：不再有「每组只显示 26 个、
    # 多出来的静默丢掉」的问题
    lay = pick_gap_layout([(r[0], r[1], r[3], "⚠慢" if r[3] >= 30 else "")
                           for r in rows])
    _n = {}
    code_map, all_codes = {}, []
    for gid, lst in order:
        title = ("小标签（≤5000 个）" if gid == 2 else
                 "中标签（5000~3 万）" if gid == 3 else "大标签（>3 万）")
        log("\n  %s —— %d 个：" % (title, len(lst)))
        L = "a" if gid == 2 else ("b" if gid == 3 else "c")
        for (name, cnt, span, est) in lst:
            _n[L] = _n.get(L, 0) + 1
            code = "%s%d" % (L, _n[L])
            code_map[code] = name
            all_codes.append(code)
            warn = "⚠慢" if est >= 30 else ""
            log(gap_line(code, name, cnt, est, warn, lay))

    tot_est = sum(r[3] for r in rows)
    # 窄屏放不下「约 N 次请求」就只写耗时 —— 别让选项行被撕成两半
    _wide = term_cols() >= 52
    if _wide:
        log("\n  1) 全部扫（%d 个，约 %d 次请求，约 %s）"
            % (len(rows), tot_est, fmt_hms(tot_est, sp)))
    else:
        log("\n  1) 全部扫（%d 个，约 %s）" % (len(rows), fmt_hms(tot_est, sp)))
    for gid, lst in order:
        e = sum(r[3] for r in lst)
        gname = {2: "小标签", 3: "中标签", 4: "大标签"}[gid]
        if _wide:
            log("  %d) 只扫%s（%d 个，约 %d 次请求，约 %s）"
                % (gid, gname, len(lst), e, fmt_hms(e, sp)))
        else:
            log("  %d) 只扫%s（%d 个，约 %s）"
                % (gid, gname, len(lst), fmt_hms(e, sp)))
    log("\n  也可以直接填短码，混着选：")
    log("    a1 b2       小标签第 1 个 + 中标签第 2 个")
    log("    a1-a5       小标签前 5 个")
    log("    all / 回车   全部")
    log("    0           回主菜单")

    raw = (ask_nav("补哪些？") or "").strip()
    if raw in (BACK, HOME) or raw == "0":
        return HOME

    if raw in ("", "1", "all", "ALL", "全部"):
        chosen = [r[0] for r in rows]
    elif raw in ("2", "3", "4"):          # 数字 = 整组
        chosen = list(groups.get(int(raw), []))
        if not chosen:
            log("  ⚠ 这组是空的")
            pause()
            return HOME
    else:
        idx, okp = parse_codes(raw, all_codes,
                                 [code_map[c] for c in all_codes])
        if not okp:
            log("  ⚠ 有没认出来的，只扫了认出来的那几个")
        if not idx:
            log("  ⚠ 没选中任何标签")
            pause()
            return HOME
        chosen = [code_map[all_codes[i]] for i in idx]

    sel_est = sum(tag_of[n][3] for n in chosen if n in tag_of)
    if sel_est >= 50 or len(chosen) >= 10:
        log(f"\n  ⚠ 要扫 {len(chosen)} 个标签：")
        log(f"     · 约 {sel_est} 次列表请求（约 {fmt_hms(sel_est, sp)}）")
        log("     · 列表翻页只要几秒，时间主要花在下载补回的图上")
        log("\n  确定吗？回车 = 取消，输 y 继续")
        c = ask_nav("", "")
        if str(c).strip().lower() not in ("y", "yes"):
            log("  已取消。")
            pause()
            return HOME

    log(f"\n  正在扫 {len(chosen)} 个标签…"
        f"（约 {len(chosen)*0.5:.0f} 秒，只数个数不下载）\n")

    f = Fetcher(key, uid, speed=sp, proxy=proxy)
    found = []
    n_clean = 0
    try:
        if not f.wait_for_network():
            log("\n  ✗ 连不上。去主菜单「网络诊断」看看。")
            pause()
            return HOME
        for name in chosen:
            mf = Path(out) / name / MANIFEST_NAME
            query, lo, hi, known_n = name, None, None, 0
            try:
                if mf.exists():
                    m = json.loads(mf.read_text(encoding="utf-8"))
                    query = m.get("query") or name
                    lo, hi = m.get("min_id"), m.get("max_id")
                    known_n = len(known_ids(m))
            except Exception:
                pass
            if not lo or not hi or hi <= lo:
                log(f"     {name[:26]:<28} 跳过（区间太小）")
                continue
            # 数一下这个区间里站上到底有多少，减去已下载的就是洞
            q = " ".join(str(query).split() +
                         [f"id:>={lo}", f"id:<={hi}"])
            try:
                total = f.total_count(q)
            except Exception:
                total = None
            if total is None:
                log(f"     {name[:26]:<28} 没查到（网络问题？）")
                continue
            miss = int(total) - known_n
            if miss > 0:
                log(f"     {name[:26]:<28} 中间缺 {miss} 张")
                found.append((name, miss, int(total)))
            else:
                n_clean += 1
    finally:
        f.close()

    if n_clean:
        log(f"     （其余 {n_clean} 个中间没洞）")
    if not found:
        log("\n  ✓ 中间都没缺，没有洞。\n")
        pause()
        return HOME

    tot = sum(c for _, c, _t in found)
    # 列表请求数 = 区间内帖子总数 / 100（total 是站上查到的准确数）
    pages = sum(t // 100 + 1 for _n, _c, t in found)
    ui_clear()
    log(hr())
    log(f"   发现 {len(found)} 个标签中间有洞，合计 {tot} 张")
    log(hr())
    for name, c, t in found:
        log(f"     {name[:28]:<30} 缺 {c} 张（区间内共 {t} 张）")
    log(f"\n  列表约 {pages} 次请求（约 {fmt_hms(pages, sp)}）"
        f" + 下载 {tot} 张（每个 1 次，约 {fmt_hms(tot, sp)}）")
    log(f"  合计约 {fmt_hms(pages + tot, sp)}（按「{speed_label(sp)}」档估算）")
    # 这个「缺」是用站上计数 − 已下载 算的，
    # 而站上计数包含已删除的帖子（官方行为），所以经常虚高
    log("\n  ⚠ 「缺多少」是用「站上计数 − 已下载」算的。")
    log("    站上计数**包含已删除的帖子**（删了的图仍被计数，但搜不出来），")
    log("    所以实际能补回来的常常比这个数少，甚至一个都补不到 —— 正常。")

    raw2 = (ask_nav("\n  下多少？（回车=全下，填数字=每个标签限量，0=先不下）") or "").strip()
    if raw2 in (BACK, HOME) or raw2 == "0":
        log("  先不下。洞还在，下次补漏还能查到。")
        pause()
        return HOME
    cap = None
    if raw2.isdigit():
        cap = int(raw2) if int(raw2) > 0 else None

    log(f"\n  将对这 {len(found)} 个标签补中间的洞：")
    for n, _c, _t in found:
        log(f"     · {n}")

    class A:
        pass
    args = A()
    args.tags = [n for n, _c, _t in found]
    args.out = out
    # mode=gaps 才是「补中间」，older 是往更早
    args.plan = {n: ("gaps", cap, "id") for n in args.tags}
    args.api_key, args.user_id = key, uid
    args.media = "all"
    args.min_score = None
    args.ratings = None
    args.exclude = []
    args.only = []
    args.speed = sp
    args.delay = None
    args.proxy = proxy
    args.fresh = False
    args.mode = "gaps"
    args.max_files = cap
    args.max_pages = 20000
    args.incremental = False
    args.dry_run = False
    args.tags_file = None
    args.redownload = False
    args.sort_by = "id"
    args.inherit_query = True
    args.verify = False
    args.status = False
    args.diagnose = False
    return args


def rescan_tag_rows(root):
    """扫老图用的标签列表 —— **只列已下到最老端的**。

    为什么要过滤：
      扫老图查的是「比你最老的还老的所有图」。
      对**没下完**的标签，这个数字 = 整个标签剩下的部分 ——
      实测 blue_archive 只下了 829 张、站上 44 万张，
      扫老图会报「+448649 张」，一回车就开下 44 万张（1.5TB）。

      那不是漏，是还没下，归「补旧」管。

    返回 (入选, 被排除的数量)
    """
    root = Path(root)
    rows, skipped = [], 0
    if not root.exists():
        return rows, skipped
    for d in sorted(root.iterdir()):
        if not d.is_dir() or d.name.startswith("."):
            continue
        mf = d / MANIFEST_NAME
        if not mf.exists():
            continue
        try:
            m = json.loads(mf.read_text(encoding="utf-8"))
            n = len(known_ids(m))
            if n <= 0:
                continue
            # 关键：只收「已下到最老端」的
            if not m.get("oldest_complete"):
                skipped += 1
                continue
            rows.append((d.name, n))
        except Exception:
            pass
    return rows, skipped


def rescan_older_wizard(cfg):
    """扫老图：查「已下完的标签」有没有被管理员补上更早的图。

    跟补旧的区别：
      补旧   → 没下到最老端的，继续往回补
      扫老图 → 已经标了下完的，怀疑被补了老标签，重查一遍

    为什么需要：管理员给老帖补标签时，那些帖 ID 比 min_id 还小，
    补新（只看 id>max_id）和补漏（只看 min_id…max_id 之间）都抓不到。
    """
    key, uid = cfg.get("api_key", ""), cfg.get("user_id", "")
    out = cfg.get("out_dir") or default_out_dir()
    proxy = cfg.get("proxy", "") or None
    sp = cfg.get("speed", "safe")

    all_tags, n_skipped = rescan_tag_rows(out)
    if not all_tags:
        if n_skipped:
            log("\n  还没有「已下到最老端」的标签。")
            log(f"  你那 {n_skipped} 个标签都还没下完，那是「补旧」的活，")
            log("  不是扫老图 —— 扫老图只复查已经下完的。")
        else:
            log("\n  还没有下载过任何标签，先去「下载标签」下一个吧。")
        pause()
        return HOME

    ui_clear()
    log(hr())
    log("   扫老图")
    log(hr())
    log("\n  只复查「已下到最老端」的标签 —— 查有没有被补上更早的图\n")
    log(f"  共 {len(all_tags)} 个（读的本地清单，不联网）")
    if n_skipped:
        log(f"  （另有 {n_skipped} 个还没下完 → 归「补旧」管，不在这里列）")

    # 按已下载数排：大的排前面。管理员补标签，大标签命中概率高
    rows = sorted(all_tags, key=lambda x: -x[1])
    rows = sort_by_tier(rows, lambda r: r[1])
    _codes = codes_for([c for _, c in rows])
    for (name, cnt), _c in zip(rows, _codes):
        log(list_line(_c, name, "已下 %d 个" % cnt))

    log("\n  怎么选：")
    log("    a1 A2      选第 1 个和第 2 个")
    log("    a1-a5      连续选 5 个")
    log("    a1-a5,A2   混着也行")
    log("    all        全部")
    log("    0          回主菜单")

    raw = (ask_nav("扫哪些？") or "").strip()
    if raw in (BACK, HOME) or raw == "0":
        return HOME

    idx, okp = parse_codes(raw, _codes,
                             [r[0] for r in rows])
    if not okp:
        log("  ⚠ 没看懂。要填短码，比如 a1 或 a1-a5")
        pause()
        return HOME
    if not idx:
        log("  ⚠ 没选中任何标签")
        pause()
        return HOME

    chosen = [rows[i][0] for i in idx]
    is_all = len(chosen) == len(rows)

    # 全选带警告 —— 100 个标签全扫就是 100 次请求，还可能扫出几万张
    if is_all and len(chosen) > 10:
        log(f"\n  ⚠ 要扫全部 {len(chosen)} 个标签：")
        log(f"     · 请求 {len(chosen)} 次（约 {len(chosen)*0.5:.0f} 秒）")
        log("     · 万一有大标签被补了几万张老图，下起来要好几小时")
        log("\n  确定全扫吗？回车 = 取消，输 y 继续")
        c = ask_nav("", "")
        if str(c).strip().lower() not in ("y", "yes"):
            log("  已取消。")
            pause()
            return HOME

    log(f"\n  正在扫 {len(chosen)} 个标签…"
        f"（约 {len(chosen)*0.5:.0f} 秒，只查数量不下载）\n")

    f = Fetcher(key, uid, speed=sp, proxy=proxy)
    found = []
    n_clean = 0
    try:
        if not f.wait_for_network():
            log("\n  ✗ 连不上。去主菜单「网络诊断」看看。")
            pause()
            return HOME
        for name in chosen:
            mf = Path(out) / name / MANIFEST_NAME
            query = name
            min_id = None
            try:
                if mf.exists():
                    m = json.loads(mf.read_text(encoding="utf-8"))
                    query = m.get("query") or name
                    min_id = m.get("min_id")
            except Exception:
                pass
            if not min_id:
                log(f"     {name[:26]:<28} 跳过（没有下载记录）")
                continue
            # 查「比已下最小的还早」的有多少
            q = " ".join(str(query).split() + [f"id:<{min_id}"])
            try:
                c = f.total_count(q)
            except Exception:
                c = None
            if c is None:
                log(f"     {name[:26]:<28} 没查到（网络问题？）")
            elif c > 0:
                log(f"     {name[:26]:<28} +{c} 张更早的图")
                found.append((name, int(c)))
            else:
                # 没发现的就不逐行刷了 —— 100 个标签会刷屏
                n_clean += 1
    finally:
        f.close()

    if n_clean:
        log(f"     （其余 {n_clean} 个没有新发现）")
    if not found:
        log("\n  ✓ 都没有更早的新图，没漏。\n")
        pause()
        return HOME

    tot = sum(c for _, c in found)
    ui_clear()
    log(hr())
    log(f"   发现 {len(found)} 个标签有更早的图，合计 {tot} 张")
    log(hr())
    for name, c in found:
        flag = "   ⚠ 异常多" if c >= 10000 else ""
        log(f"     {name[:28]:<30} +{c} 张{flag}")
    log(f"\n  约 {fmt_hms(tot, sp)}（按「{speed_label(sp)}」档估算）")

    # 扫老图本该只查出「零星几张被补标签的老图」。
    # 要是冒出几千几万张，八成是这标签其实没下完、清单标记不准 ——
    # 这时全下就是灾难（实测 44 万张 ≈ 1.5TB），必须拦一道。
    if tot >= 1000:
        log("\n  ⚠⚠ 注意：这个数太大了，不像「漏了几张」，")
        log("     更像是这个标签其实还没下完（清单标记为已下完，但实际不是）。")
        log(f"     全下要下 {tot} 张，按 3MB/张算约 {tot*3/1024/1024:.2f} TB。")
        log("\n     建议：先填一个限量（比如 100）试试，确认是真漏再说。")
        log("     或者去「补旧」那边看看 —— 那才是补没下完的正路。")

    raw2 = (ask_nav("\n  下多少？（回车=全下，填数字=每个标签限量，0=先不下）") or "").strip()
    if raw2 in (BACK, HOME) or raw2 == "0":
        log("  先不下。这些图还在清单外，下次扫还能查到。")
        pause()
        return HOME
    cap = None
    if raw2.isdigit():
        cap = int(raw2) if int(raw2) > 0 else None

    log(f"\n  将对这 {len(found)} 个标签补更早的图：")
    for n, _ in found:
        log(f"     · {n}")

    class A:
        pass
    args = A()
    args.tags = [n for n, _ in found]
    args.out = out
    args.plan = {n: ("older", cap, "id") for n in args.tags}
    args.api_key, args.user_id = key, uid
    args.media = "all"
    args.min_score = None
    args.ratings = None
    args.exclude = []
    args.only = []
    args.speed = sp
    args.delay = None
    args.proxy = proxy
    args.fresh = False
    args.mode = "older"
    args.max_files = cap
    args.max_pages = 20000
    args.incremental = False
    args.dry_run = False
    args.tags_file = None
    args.redownload = False
    args.sort_by = "id"
    args.inherit_query = True
    args.verify = False
    args.status = False
    args.diagnose = False
    return args


def older_wizard(cfg):
    """补旧：往更早的方向继续下。

    跟「补新」刻意做成不对称的：
      补新几秒完事 → 可以给「全部」
      补旧几小时起 → **不给「全部」**，必须选，免得一开跑几天
    """
    key, uid = cfg.get("api_key", ""), cfg.get("user_id", "")
    out = cfg.get("out_dir") or default_out_dir()
    proxy = cfg.get("proxy", "") or None

    cands = scan_older_tags(out)
    cands = [(n, h, t) for n, h, done, t in cands if not done]
    if not cands:
        log("\n  没有可以补旧的标签（都下到最老端了）。")
        pause()
        return HOME

    ui_clear()
    log(hr())
    log("   补旧")
    log(hr())
    log("\n  可以补旧的标签：\n")
    cands = sort_by_tier(cands, lambda c: c[1])
    _codes = codes_for([c[1] for c in cands])
    for (name, have, task), _c in zip(cands, _codes):
        extra = ("  [%s]" % task) if task else ""
        log(list_line(_c, name, "已下 %d 个%s" % (have, extra)))
    log("\n  怎么选：")
    log("    a1 A2      选第 1 个和第 2 个")
    log("    a1-a5      连续选 5 个")
    for _l in wrap_disp("all        全部（补旧一次几小时，全开会跑很久）",
                        indent=4):
        log(_l)
    log("    0          回主菜单")

    raw = (ask_nav("补哪些？") or "").strip()
    if raw in (BACK, HOME) or raw == "0":
        return HOME
    # 用短码而不是纯数字：100 个标签时 "13" 会被拆成「第1和第3」
    idx, okp = parse_codes(raw, _codes,
                             [c[0] for c in cands])
    if not okp:
        log("  ⚠ 没看懂。要填短码，比如 a1 或 a1-a5")
        pause()
        return HOME
    if not idx:
        log("  ⚠ 没选中任何标签")
        pause()
        return HOME
    chosen = [cands[i][0] for i in idx]
    if len(chosen) == len(cands) and len(cands) > 3:
        log(f"\n  ⚠ 要补全部 {len(cands)} 个标签，补旧一次几小时，"
            "全开可能跑很久")
        log("  确定吗？回车 = 取消，输 y 继续")
        c = ask_nav("", "")
        if str(c).strip().lower() not in ("y", "yes"):
            log("  已取消。")
            pause()
            return HOME

    # ---- 筛选条件：显示上次设的，能改 ----
    # 补旧没有筛选基本没法用：100 万的标签往回补，拿到的多是低分老图。
    prev_score = None
    prev_exc = prev_only = ""
    if len(chosen) == 1:
        mf0 = Path(out) / chosen[0] / MANIFEST_NAME
        try:
            if mf0.exists():
                m0 = json.loads(mf0.read_text(encoding="utf-8"))
                prev_score = m0.get("min_score")
                q0 = (m0.get("query") or "").split()
                prev_exc = ",".join(t[1:] for t in q0 if t.startswith("-"))
                prev_only = ",".join(
                    t for t in q0
                    if t != chosen[0] and not t.startswith("-")
                    and not t.startswith(("score:", "sort:", "rating:", "id:"))
                    and ":" not in t)
        except Exception:
            pass

    ui_clear()
    log(hr())
    log("   筛选条件（直接回车 = 沿用上次）")
    log(hr())
    if prev_score is not None or prev_exc or prev_only:
        log(f"\n  上次用的：评分≥{prev_score if prev_score is not None else '不限'}"
            f"  排除[{prev_exc or '无'}]  必须包含[{prev_only or '无'}]")

    # 先看分布再选：老图投票少，分数普遍比新图低，不看一下容易设错
    if len(chosen) == 1:
        log("\n  正在抽样看看这个标签的评分分布…")
        f0 = Fetcher(key, uid, speed="normal", proxy=proxy)
        try:
            # 补旧往老方向走，所以抽最老那部分，才跟实际要下的对得上
            dist = sample_score_dist(f0, chosen[0], oldest=True)
        finally:
            f0.close()
        if dist and dist.get("n"):
            log(f"\n  抽样 {dist['n']} 个（较老那部分）：最高 {dist.get('max')}  "
                f"最低 {dist.get('min')}  中位 {dist.get('median')}")
            for th in (100, 50, 20, 5, 0):
                pct = dist.get("pct", {}).get(th)
                if pct is not None:
                    log(f"    ≥{th:<4} 约 {pct}%")

    cur_s = "" if prev_score is None else str(prev_score)
    raw = (ask_nav("只要评分 ≥ 多少？", cur_s) or "").strip()
    if raw in (BACK, HOME):
        return HOME
    min_score = prev_score
    if raw == "":
        pass                                   # 回车 = 沿用
    elif raw.lower() in ("n", "none", "无", "不限"):
        min_score = None
    elif raw.lstrip("-").isdigit():
        min_score = int(raw)
    else:
        log("  ⚠ 没看懂，继续用上次的")

    raw = (ask_nav("排除哪些标签？（逗号分隔）", prev_exc) or "").strip()
    if raw in (BACK, HOME):
        return HOME
    if raw.lower() in ("n", "none", "无"):
        exclude = []
    elif raw:
        exclude = [x.strip() for x in raw.replace("，", ",").split(",")
                   if x.strip()]
    else:
        exclude = [x.strip() for x in prev_exc.split(",") if x.strip()]

    raw = (ask_nav("必须包含哪些标签？（逗号分隔）", prev_only) or "").strip()
    if raw in (BACK, HOME):
        return HOME
    if raw.lower() in ("n", "none", "无"):
        only = []
    elif raw:
        only = [x.strip() for x in raw.replace("，", ",").split(",") if x.strip()]
    else:
        only = [x.strip() for x in prev_only.split(",") if x.strip()]

    # 注意：这里原本印了「补哪种 1)/2)」却从不读取，输入的 1/2 会被
    # 下面的 choose_speed 吃掉、选错速度。补漏已独立成主菜单 4，删掉。
    log("\n  （中间缺的那段用主菜单「补漏」补，本向导只往更早推）")
    sp = choose_speed(cfg.get("speed", "safe"))
    if sp in (BACK, HOME):
        return HOME

    cap = None
    raw2 = (ask_nav("下多少个？（直接回车 = 不限，补到最老端或你手动停）", "")
            or "").strip()
    if raw2 in (BACK, HOME):
        return HOME
    if raw2.isdigit() and int(raw2) > 0:
        cap = int(raw2)

    log("\n  正在测试能否连上 Gelbooru…")
    f = Fetcher(key, uid, speed="normal", proxy=proxy)
    try:
        if not f.wait_for_network():
            log("\n  ✗ 连不上。去「网络诊断」看看，或者换个节点。")
            pause()
            return HOME
    finally:
        f.close()
    log("  ✓ 连上了\n")

    class A:
        pass
    args = A()
    args.tags = chosen
    args.out = out
    mk = "older"          # 补旧向导固定走「往更早补」
    args.plan = {t: (mk, cap, "id") for t in chosen}
    args.api_key, args.user_id = key, uid
    args.media = "all"
    args.min_score = min_score
    args.ratings = None
    args.exclude = exclude
    args.only = only
    args.speed = sp
    args.delay = None
    args.proxy = proxy
    args.fresh = False
    args.mode = mk
    args.max_files = cap
    args.max_pages = 20000
    args.incremental = False
    args.dry_run = False
    args.tags_file = None
    args.redownload = False
    args.sort_by = "id"
    args.inherit_query = True
    args.verify = False
    args.status = False
    args.diagnose = False
    return args


def retry_failed_wizard(cfg):
    """重试之前下载失败的。

    不需要重扫整个标签 —— 已经把失败的 ID 记下来了，
    这里直接按 ID 重新查、重新下。每个约 2 次请求。
    """
    key, uid = cfg.get("api_key", ""), cfg.get("user_id", "")
    out = cfg.get("out_dir") or default_out_dir()
    proxy = cfg.get("proxy", "") or None

    found = scan_all_failed(out)
    if not found:
        log("\n  暂时没有下载失败的记录。")
        for _l in wrap_disp("（大标签跑几小时偶尔会有几个失败的，"
                            "到时候这里就列出了）"):
            log(_l)
        pause()
        return HOME

    total = sum(n for _, n, _ in found)
    ui_clear()
    log(hr())
    log("   重试失败的")
    log(hr())
    log(f"\n  有 {len(found)} 个标签共 {total} 个没下成功：\n")
    for i, (name, n, last) in enumerate(found, 1):
        log(f"   {i:>2}) {name[:26]:<28} {n:>4} 个   最近 {last}")

    log(f"\n  直接回车 = 全部重试（{total} 个，约 {total * 2} 次请求）")
    log("  只重试某几个，填编号，如 1,3")
    log("  也可以打标签名，空格隔开")

    v = ask_nav("重试哪些？")
    if v is BACK or v is HOME:
        return v

    raw = (v or "").strip()
    if raw == "" or raw.lower() in ("a", "all", "全部"):
        chosen = [n for n, _, _ in found]
    else:
        chosen = []
        for part in raw.replace("，", ",").split(","):
            pp = part.strip()
            if pp.isdigit():
                i = int(pp)
                if 1 <= i <= len(found):
                    chosen.append(found[i - 1][0])
        if not chosen:
            names = raw.split()
            chosen = [n for n, _, _ in found if n in names]
        if not chosen:
            log("  ⚠ 没匹配到任何标签。")
            pause()
            return HOME

    log("\n  正在测试能否连上 Gelbooru…")
    f = Fetcher(key, uid, speed="normal", proxy=proxy)
    try:
        if not f.wait_for_network():
            log("\n  ✗ 连不上。去「网络诊断」看看，或者换个节点。")
            pause()
            return HOME
    finally:
        f.close()
    log("  ✓ 连上了\n")

    class A:
        pass
    args = A()
    args.tags = chosen
    args.out = out
    args.plan = {}
    args.api_key, args.user_id = key, uid
    args.media = "all"
    args.min_score = None
    args.ratings = None
    args.exclude = []
    args.only = []
    args.speed = cfg.get("speed", "safe")
    args.delay = None
    args.proxy = proxy
    args.fresh = False
    args.mode = "retry"
    args.max_files = None
    args.max_pages = 20000
    args.incremental = False
    args.dry_run = False
    args.tags_file = None
    args.redownload = False
    args.sort_by = "id"
    args.inherit_query = True
    args.verify = False
    args.status = False
    args.diagnose = False
    return args


def _retry_failed(fetcher, tag, out_dir, args, manifest):
    """按 ID 重新下载失败队列里的文件。"""
    items = load_failed(out_dir)
    if not items:
        log("\n  ✓ 这个标签没有失败记录。")
        return _report(0, 0, 0, 0, out_dir, fetcher, time.time())

    log(f"\n◆ 重试失败的（{tag}）")
    log(f"  队列里 {len(items)} 个")

    t0 = time.time()
    ok = skip = fail = n_ani = 0
    still = []
    limit = getattr(args, "max_files", None)

    for it in items:
        pid = int(it["id"])
        tries = int(it.get("tries", 1))
        if tries >= 5:
            log(f"  · id={pid} 已失败 {tries} 次，先跳过"
                "（可能原帖已删除，可在文件夹里手动删掉这条）")
            still.append(it)
            continue
        # 按 ID 重新查帖子信息（URL 可能变，别信旧的）
        posts = fetcher.fetch_posts(f"id:{pid}")
        if not posts:
            log(f"  ✗ id={pid} 查不到了（可能已被删除）")
            it["tries"] = tries + 1
            it["last"] = time.strftime("%Y-%m-%d %H:%M")
            it["err"] = "查不到该帖"
            still.append(it)
            continue
        p = posts[0]
        res, nb = download_one(fetcher, p, out_dir)
        if res == "ok":
            ok += 1
            if is_animated(p, target_url(p)):
                n_ani += 1
            fetcher.bytes_got += nb
            add_known_id(manifest, pid)
            log(f"  ✓ id={pid} 补回成功")
        elif res == "skip":
            skip += 1
            add_known_id(manifest, pid)
        else:
            fail += 1
            it["tries"] = tries + 1
            it["last"] = time.strftime("%Y-%m-%d %H:%M")
            it["err"] = LAST_ERRORS.get(pid, "")
            still.append(it)
        if limit and ok + skip >= limit:
            break

    save_failed(out_dir, tag, still)
    _finalize_manifest(manifest, tag, manifest.get("query", tag))
    save_manifest(out_dir, manifest)
    if ok:
        log(f"\n  ✓ 补回 {ok} 个" + (f"，还剩 {len(still)} 个" if still else "，队列已清空"))
    elif still:
        log(f"\n  ⚠ 这次还是没成功，{len(still)} 个留在队列里，下次可以再试")
    return _report(ok, skip, fail, n_ani, out_dir, fetcher, t0)


# 新增超过多少张，就单独列出来让你点头（按 2 个每秒算，约 1 小时）
UPDATE_BIG = 5000
# 标签数超过这个就只查大标签（省请求），想全查可以输 A
UPDATE_FULL_SCAN_MAX = 20
# 标签多的时候（> 20 个），只预检已下载超过这么多的
# 注意：这是「保护阈值」，不是分档阈值 —— 别跟 GAP_BIG_MIN(3万) 统一。
# 预检过的才知道新增多少，才能触发「让你点头 + 默认限量」；
# 跳过预检的会归到 unknown 组，跟小标签一起不限量直补。
# 所以这里宁可保守（多查几个），省下的那点请求不值当赌上几小时。
UPDATE_PRECHECK_MIN = 20000


def count_new(fetcher, tag, max_id, query=None):
    """查这个标签新增了多少张（1 次请求，不下载任何图片）。

    max_id 是清单里记的最大 ID，比它大的就是新发的。
    """
    q = " ".join((query or tag).split() + [f"id:>{max_id}" if max_id else "id:>0"])
    try:
        c = fetcher.total_count(q)      # 1 次请求，不下载任何图片
        if c is None or c < 0:
            return None
        return int(c)
    except Exception:
        return None


def precheck_updates(fetcher, root, tags, only_big_names=None):
    """预扫描：每个标签查一次新增多少。

    返回 [(标签名, 已下载, 新增数)]，新增数查不到是 None。
    """
    out = []
    for name, n, max_id in tags:
        if only_big_names is not None and name not in only_big_names:
            out.append((name, n, None))
            continue
        mf = Path(root) / name / MANIFEST_NAME
        query = None
        try:
            if mf.exists():
                query = (json.loads(mf.read_text(encoding="utf-8"))
                         or {}).get("query")
        except Exception:
            pass
        out.append((name, n, count_new(fetcher, name, max_id, query)))
    return out


def update_wizard(cfg):
    """补新：给已下载的标签拉最新发布的图。

    分两步：
      1) 预扫描 —— 每个标签查 1 次「新增了多少」（不下载图片）
      2) 分类   —— 新增超过 5000 的单独列出来，让你点头才下
                   （不然一个大标签攒了几千张，闷头下就是几小时）

    不用输标签名 —— 直接扫目录，列出来选。
    """
    key, uid = cfg.get("api_key", ""), cfg.get("user_id", "")
    out = cfg.get("out_dir") or default_out_dir()
    proxy = cfg.get("proxy", "") or None
    sp = cfg.get("speed", "safe")          # 后面 Fetcher 和 args 都要用
    set_cur_speed(sp)

    tags = scan_tags(out)
    if not tags:
        log("\n  还没有下载过任何标签，先去「下载标签」下一个吧。")
        pause()
        return HOME

    # ---- 决定查哪些：标签少就全查，多了只查大标签 ----
    big_names = {n for n, cnt, _ in tags if cnt > UPDATE_PRECHECK_MIN}
    if len(tags) <= UPDATE_FULL_SCAN_MAX:
        only = None                                  # 全查
        todo = len(tags)
    else:
        only = big_names
        todo = max(1, len(big_names))
    est = todo * 0.5
    ui_clear()
    log(hr())
    log("   补新 —— 给已下载的标签补上最新发布的图")
    log(hr())
    if only is None:
        log(f"\n  正在查看 {len(tags)} 个标签各有多少新图…"
            f"（约 {est:.0f} 秒，不下载）")
    else:
        log(f"\n  共 {len(tags)} 个标签，先看其中 {todo} 个大标签"
            f"（约 {est:.0f} 秒）")
        log("  剩下的都是小标签，新图不多，一会儿一起补完。")

    f = Fetcher(key, uid, speed=sp, proxy=proxy)
    try:
        if not f.wait_for_network():
            log("\n  ✗ 连不上。去主菜单「网络诊断」看看，或者换个节点。")
            pause()
            return HOME
        rows = precheck_updates(f, out, tags, only)
    finally:
        f.close()

    # 小批量 vs 大批量
    # 关键：0 张的单独拎出来。不然 8 个 0 张的 + 1 个 1 张的 = "9 个"，
    # 看着像要补 9 张，其实只有 1 张。
    zero = [(n, cnt, k) for n, cnt, k in rows
            if k is not None and k == 0]
    small = [(n, cnt, k) for n, cnt, k in rows
             if k is not None and 0 < k < UPDATE_BIG]
    unknown = [(n, cnt, k) for n, cnt, k in rows if k is None]
    big = [(n, cnt, k) for n, cnt, k in rows
           if k is not None and k >= UPDATE_BIG]
    small.sort(key=lambda x: -x[2])
    unknown.sort(key=lambda x: -x[1])
    big.sort(key=lambda x: -x[2])

    # 预估按「当前速度档」算，跟别处保持一致 ——
    # 不然同一个标签在补新里显示 30 分钟、在下载向导里显示 2 小时，会让人怀疑。
    def _hms(n):
        secs = n * sec_per_req(sp)
        if secs < 60:
            return f"{secs:.0f}秒"
        if secs < 3600:
            return f"{secs/60:.0f}分钟"
        return f"{secs/3600:.1f}小时"

    ui_clear()
    log(hr())
    log("   补新")
    log(hr())
    # 一个新增都没有 —— 连清单都不用列
    if not small and not unknown and not big:
        log(f"\n  {len(zero)} 个标签都没有新图，全是最新的。\n")
        pause()
        return HOME

    idx_small, idx_big = [], []
    # 短码统一：小标签 a1 a2…，新图很多的大标签 A1 A2…
    # 字母区分档位，数字不设上限（不再有「第 27 个显示成 [ 」的问题）
    code_small, code_big = [], []
    _n_s, _n_b = 0, 0
    if small:
        tot = sum(k for _, _, k in small)
        log(f"\n  新图不多的（{len(small)} 个，合计 {tot} 张，约 {_hms(tot)}）：\n")
        for n, cnt, k in small:
            _n_s += 1
            code = "a%d" % _n_s
            # 标签名按剩余空间截：写死 28 的话，
            # 加上「+60 张（已下载 50）」会冲到 55 列，54 列的屏上折行
            _tail = f"+{k} 张（已下载 {cnt}）"
            _w = max(8, min(28, term_cols() - 10 - disp_width(_tail) - 1))
            log(f"  {pad_disp(code, 4)}{pad_disp(n[:_w], _w)} {_tail}")
            code_small.append(code)
            idx_small.append(n)
    if unknown:
        log(f"\n  没查的（{len(unknown)} 个，都是小标签，估计不多）：\n")
        for n, cnt, _ in unknown:
            _n_s += 1
            code = "a%d" % _n_s
            _tail = f"已下载 {cnt}"
            _w = max(8, min(28, term_cols() - 10 - disp_width(_tail) - 1))
            log(f"  {pad_disp(code, 4)}{pad_disp(n[:_w], _w)} {_tail}")
            code_small.append(code)
            idx_small.append(n)
    if zero:
        log(f"\n  （另外 {len(zero)} 个标签没有新图，已跳过）")
    if big:
        log(f"\n  ⚠ 新图很多的（{len(big)} 个，需要你点头才下）：\n")
        for n, cnt, k in big:
            _n_b += 1
            code = "A%d" % _n_b
            _tail = f"+{k} 张 约 {_hms(k)}（已下载 {cnt}）"
            _w = max(8, min(24, term_cols() - 10 - disp_width(_tail) - 1))
            log(f"  {pad_disp(code, 4)}{pad_disp(n[:_w], _w)} {_tail}")
            code_big.append(code)
            idx_big.append(n)

    if not big:
        tot_all = sum(k for _, _, k in small)
        # 始终让你确认 —— 哪怕只有 1 张，也别替你做主
        log(f"\n  直接回车 = 全部补（{len(idx_small)} 个，合计 "
            f"{tot_all} 张，约 {_hms(tot_all)}）")
        if code_small:
            log("  也可以填短码挑着补，比如 a1 或 a1-a3"
                f"（可用 {code_small[0]}~{code_small[-1]}）")
        log_opt("0", "回主菜单（先不补）")
        raw = (ask_nav("补哪些？") or "").strip()
        chosen = idx_small
        cap = None
        if raw in (BACK, HOME) or raw == "0":
            return HOME
        if raw and raw.lower() not in ("a", "all", "全部"):
            # 用短码解析，不再逐字符拆数字 ——
            # 不然填 "13" 会被当成「第 1 个和第 3 个」
            _i, _ok = parse_codes(raw, code_small, idx_small)
            if not _ok:
                log("  ⚠ 有没认出来的，只补了认出来的那几个")
            picked = [idx_small[i] for i in _i if i < len(idx_small)]
            if picked:
                chosen = list(dict.fromkeys(picked))
        if not chosen:
            log("  ⚠ 没选中任何标签")
            pause()
            return HOME
    else:
        tot_s = sum(k for _, _, k in small)
        log("\n  怎么补？")
        log_opt("1", f"只补新图不多的（{len(idx_small)} 个，约 {_hms(tot_s)}）")
        log_opt("2", "新图不多的 + 我挑几个大标签")
        log_opt("3", "全部补（含新图很多的）")
        log_opt("0", "回主菜单")
        raw = (ask_nav("选一项") or "").strip()
        if raw in (BACK, HOME) or raw == "0":
            return HOME
        if raw == "1" or raw == "":
            chosen = idx_small
            cap = None
            if not chosen:
                log("\n  没有新图不多的标签。")
                pause()
                return HOME
        elif raw == "2":
            chosen = list(idx_small)
            raw2 = (ask_nav("要哪几个大标签？填短码，如 A1 A2",
                            "") or "").strip()
            if raw2 in (BACK, HOME):
                return HOME
            _i2, _ok2 = parse_codes(raw2, code_big, idx_big)
            if not _ok2:
                log("  ⚠ 有没认出来的，只补了认出来的那几个")
            picked = [idx_big[i] for i in _i2 if i < len(idx_big)]
            if not picked:
                log("  ⚠ 没选中大标签")
                pause()
                return HOME
            chosen += list(dict.fromkeys(picked))
            cap = None
            raw3 = (ask_nav(
                f"这 {len(picked)} 个大标签各下多少？（回车=2000，0=不限）",
                "2000") or "").strip()
            if raw3 in (BACK, HOME):
                return HOME
            if raw3.isdigit():
                cap = int(raw3) if int(raw3) > 0 else None
        elif raw == "3":
            chosen = idx_small + idx_big
            cap = None
            raw3 = (ask_nav(
                "大标签各下多少？（回车=2000，0=不限）", "2000") or "").strip()
            if raw3 in (BACK, HOME):
                return HOME
            if raw3.isdigit():
                cap = int(raw3) if int(raw3) > 0 else None
        else:
            log("  ⚠ 没看懂")
            pause()
            return HOME

    if not chosen:
        log("\n  没有要补的。")
        pause()
        return HOME

    # 按「新图从少到多」排执行顺序 —— 少的先下
    # 好处：一个标签下到一半想走（或断网），已经完成的是**完整的那几个**，
    #       而不是卡在最大的那个上、后面一堆小的一次都没轮到。
    # 新图数未知的（小标签，没预扫）排最前，它们本来也就几张。
    _kmap = {n: k for n, _c, k in rows}
    def _ord(n):
        k = _kmap.get(n)
        return -1 if k is None else int(k)   # 未知排最前，其余按张数升序
    chosen = list(dict.fromkeys(chosen))     # 去重，保序
    chosen.sort(key=_ord)

    log(f"\n  将对这 {len(chosen)} 个标签补新（新图少的排前面）：")
    for t in chosen:
        _k = _kmap.get(t)
        _s = (f"+{_k} 张" if _k is not None else "数量未知")
        log(f"     · {t[:34]:<36} {_s}")

    class A:
        pass
    args = A()
    args.tags = chosen
    args.out = out
    # 补新 = 每个标签都走 newer（只拉 ID > max_id 的新帖）
    args.plan = {t: ("newer", cap if t in idx_big else None, "id")
                 for t in chosen}
    args.api_key, args.user_id = key, uid
    args.media = "all"
    args.min_score = None          # main 里会按每个标签的清单各自套用
    args.ratings = None
    args.exclude = []
    args.only = []
    args.speed = sp
    args.delay = None
    args.proxy = proxy
    args.fresh = False
    args.mode = "newer"
    args.max_files = cap
    args.max_pages = 20000
    args.incremental = False
    args.dry_run = False
    args.tags_file = None
    args.redownload = False
    args.sort_by = "id"
    args.inherit_query = True        # 用清单里原始的查询条件，保证走增量
    args.verify = False
    args.status = False
    args.diagnose = False
    return args


def _norm_plan(picked):
    """把各种来源的 plan 统一成 4 元组 (tag, mode, cap, sort_by)。

    兼容老的 3 元组写法，省得每处调用都要改。
    """
    if not isinstance(picked, tuple):
        return picked
    if len(picked) == 4:
        return picked
    if len(picked) == 3:
        t, mode, cap = picked
        return (t, mode, cap, "id")
    return picked


def _resume_flow(cfg, pending_names):
    """「继续没下完的」流程：先选要续哪个，再进向导。"""
    if len(pending_names) == 1:
        return download_wizard(cfg, preset_tags=pending_names,
                               skip_tag_step=True, quick=True)

    log("\n  ⏸ 有这些没下完：")
    opts = [(n, n) for n in pending_names]
    opts.append((f"全部一起下（{len(pending_names)} 个）", "ALL"))
    pick = menu("想续哪个？", opts, default="1")
    if pick in (BACK, HOME):
        return HOME
    tags = pending_names if pick == "ALL" else [pick]
    return download_wizard(cfg, preset_tags=tags, skip_tag_step=True,
                           quick=True)


def sample_score_dist(fetcher, query, samples=500, oldest=False):
    """抽一批帖子看评分分布。

    为什么要这个：评分这东西跨标签没法比 ——
    小标签 3 个人投票可能就 15 分，大热门 200 人投票才 30 分。
    不先看看分布，你根本不知道该填 ≥10 还是 ≥100。

    代价：约 5 次请求（500 条），几秒钟。
    """
    vals = []
    try:
        for page_posts, lo, hi, done in iter_posts_paged(
                fetcher, query, "asc" if oldest else "desc", max_pages=6):
            for p in page_posts:
                s = p.get("score")
                if s is None:
                    continue
                try:
                    vals.append(int(s))
                except (TypeError, ValueError):
                    pass
            if len(vals) >= samples or done:
                break
    except Exception:
        return None
    if len(vals) < 20:
        return None
    vals.sort()
    n = len(vals)
    # 直接算各档的实际占比（样本在手，不用分位点估算，更准）
    above = {}
    for th in (200, 100, 50, 20, 5, 0):
        c = sum(1 for v in vals if v >= th)
        above[th] = round(c * 100 / n)
    return {
        "n": n,
        "max": vals[-1],
        "min": vals[0],
        "median": vals[n // 2],
        "p90": vals[int(n * 0.9)],
        "p75": vals[int(n * 0.75)],
        "p50": vals[n // 2],
        "p25": vals[int(n * 0.25)],
        "above": above,
    }


def _pct_above(dist, threshold):
    """>= threshold 的比例（直接查统计结果，没有就现算）。"""
    if not dist:
        return 0
    a = dist.get("above")
    if isinstance(a, dict) and threshold in a:
        return a[threshold]
    # 没预先算过的阈值：用分位点粗估
    if threshold > dist.get("max", 0):
        return 1
    for k, label in (("p25", 75), ("p50", 50), ("p75", 25), ("p90", 10)):
        v = dist.get(k)
        if v is not None and threshold <= v:
            return label
    return 1


def ask_min_score(fetcher, query, tag, saved=None):
    """问评分下限，先给分布让人有数。

    saved：上次设过的值（存在清单里）。每次都问一遍，
    但默认值用上次的，直接回车就沿用。
    """
    dist = sample_score_dist(fetcher, query)

    log("\n" + box_top(f"「{tag}」的评分分布"))
    if dist:
        log(f"  │  抽样 {dist['n']} 个："
            f"最高 {dist['max']}  最低 {dist['min']}  中位 {dist['median']}")
        for th in (200, 100, 50, 20, 5, 0):
            p = _pct_above(dist, th)
            if p and p >= 1:
                log(f"  │    ≥{th:<4} 约 {p}%")
    else:
        log("  │  （样本太少，跳过统计）")
    log(box_bottom())
    log("\n  ⚠ 提醒：G 站评分每天才更新一次，且官方论坛承认")
    for _l in wrap_disp("「某些题材会被自动打负分」，"
                        "所以它只是参考，不是质量标准。", indent=5):
        log(_l)

    default = str(saved) if saved is not None else ""
    hint = f"（上次是 ≥{saved}，直接回车沿用）" if saved is not None \
        else "（直接回车 = 不限制）"
    while True:
        raw = ask_nav(f"只要评分 ≥ 多少？{hint}", default)
        if raw in (BACK, HOME):
            return raw
        raw = (raw or "").strip()
        if raw == "":
            return saved
        if raw.lstrip("-").isdigit():
            return int(raw)
        log("  ⚠ 请填数字，比如 50")


FAILED_NAME = ".failed.json"
# 最近一次失败的原因，按 ID 记（download_one 里写，批量结束时并进队列）
LAST_ERRORS = {}


def load_failed(out_dir):
    """读这个标签的失败队列。"""
    f = Path(out_dir) / FAILED_NAME
    if not f.exists():
        return []
    try:
        d = json.loads(f.read_text(encoding="utf-8"))
        items = d.get("items") if isinstance(d, dict) else d
        return [x for x in (items or [])
                if isinstance(x, dict) and x.get("id") is not None]
    except Exception:
        return []


def save_failed(out_dir, tag, items):
    """存失败队列。空了就删文件，不留一堆空的。"""
    f = Path(out_dir) / FAILED_NAME
    if not items:
        try:
            f.unlink()
        except Exception:
            pass
        return
    try:
        f.write_text(json.dumps(
            {"tag": tag, "updated": time.strftime("%Y-%m-%d %H:%M:%S"),
             "items": items}, ensure_ascii=False, indent=1),
            encoding="utf-8")
    except Exception:
        pass


def merge_failed(out_dir, tag, new_ids, err_map=None):
    """把这次失败的并进队列（同一 ID 累加次数，不重复占位置）。"""
    items = load_failed(out_dir)
    idx = {int(x["id"]): x for x in items}
    now = time.strftime("%Y-%m-%d %H:%M")
    for pid in new_ids:
        pid = int(pid)
        if pid in idx:
            idx[pid]["tries"] = int(idx[pid].get("tries", 1)) + 1
        else:
            idx[pid] = {"id": pid, "tries": 1}
        idx[pid]["last"] = now
        if err_map and pid in err_map and err_map[pid]:
            idx[pid]["err"] = str(err_map[pid])[:60]
    save_failed(out_dir, tag, sorted(idx.values(),
                                     key=lambda x: -int(x["id"])))
    return len(idx)


def scan_all_failed(root):
    """扫所有标签的失败队列，返回 [(标签名, 失败个数, 最早一次)]。"""
    root = Path(root)
    if not root.exists():
        return []
    out = []
    for d in sorted(root.iterdir()):
        if not d.is_dir():
            continue
        # 备份目录（.manifest_backup）不是标签，别当标签扫进去
        if d.name.startswith("."):
            continue
        items = load_failed(d)
        if items:
            out.append((d.name, len(items), items[0].get("last", "")))
    return out


def _stash_failures(out_dir, tag, failed_ids, fetched_posts=None):
    """批量结束后，把失败的 ID 存进队列（持久化，下次能单独重试）。

    之前这些 ID 只在内存里，会话一结束就没了 ——
    而且它们没进清单，--redownload 也补不回来，只能重扫整个标签。
    """
    if not failed_ids:
        save_failed(out_dir, tag, load_failed(out_dir))   # 没新的失败，保持原样
        return 0
    err = {int(k): v for k, v in LAST_ERRORS.items() if k is not None}
    n = merge_failed(out_dir, tag, failed_ids, err)
    LAST_ERRORS.clear()
    if n:
        log(f"\n  ⚠ 有 {n} 个没下成功，已记在失败队列里。")
        log("    下次主菜单选「重试失败的」就能单独补，不用重扫。")
    return n


# 预估基准：按「当前速度档」算，而不是写死一个数字。
# 每个请求的耗时 = 每次等待（delay）+ 均摊的定期休息（rest 均值 / rest_every）
# 再留 10% 余量给随机抖动。
EST_SEC_PER_ITEM = 0.55          # 兼容旧引用（≈ fast2 档）


# 当前速度档（main 启动时按配置设进来）。
# 为什么要这个：有些地方调用估算函数时忘了传 speed，
# 一不留神就全按安全档算 —— 明明设了快档，显示的时间却慢 8 倍。
# 有了全局兜底，漏传的地方至少会跟着当前档走，不会差得离谱。
_CUR_SPEED = None


def set_cur_speed(s):
    """记下当前速度档，给漏传 speed 的估算当兜底。"""
    global _CUR_SPEED
    if s in SPEED:
        _CUR_SPEED = s


def _pick_speed(speed):
    """speed → 有效档位名。优先用传进来的，其次当前档，最后 safe。"""
    if speed in SPEED:
        return speed
    if _CUR_SPEED in SPEED:
        return _CUR_SPEED
    return "safe"


def sec_per_req(speed=None):
    """当前速度档下，平均每个请求要几秒。

    一个请求 = 一次列表翻页，或一次图片下载。
    所以「N 次请求」「N 张图」都能直接乘它。
    """
    name = _pick_speed(speed)
    c = SPEED[name]
    rest_avg = sum(c["rest"]) / 2.0
    per = c["delay"] + (rest_avg / c["rest_every"] if c["rest_every"] else 0)
    return per * 1.1


def speed_label(speed=None):
    """速度档的中文名，给提示文案标注用。"""
    name = _pick_speed(speed)
    return SPEED[name]["label"]


def speed_short(speed=None):
    """档位的短名（只要「快」「安全」，不要后面的「约 2 个每秒」）。

    嵌进句子里时用这个 —— 长名塞进「按「快    约 2 个每秒」档估算」
    会把一行撑到 60 列，手机上折得乱七八糟。
    """
    name = _pick_speed(speed)
    return SPEED[name]["label"].split("约")[0].strip()


def _fmt_hours(n, per=None, speed=None):
    """把文件数换成大概耗时，给个直观感受。"""
    per = sec_per_req(speed) if per is None else per
    sec = n * per
    if sec < 3600:
        return f"约 {sec/60:.0f} 分钟"
    h = sec / 3600
    if h < 48:
        return f"约 {h:.1f} 小时"
    return f"约 {h/24:.1f} 天"


def _ask_limit(tag, site_total, is_first=True, speed=None):
    """问「这次下多少个」。

    大标签不限制会跑到天荒地老，所以这里给出耗时估算让人有个数。
    返回 (tag, mode, cap) / BACK / HOME
    """
    spd = speed
    label = "这个标签第一次下" if is_first else f"「{tag}」"
    log("\n" + box_top(label))
    if site_total > 0:
        log(f"  │  站上共 {site_total:,} 个")
        log(f"  │  全部下完 {_fmt_hours(site_total, speed=spd)}")
        # 标明按哪个档算的 —— 换档后时间会变，不写清楚会让人以为是估错了
        log(f"  │  （按「{speed_short(spd)}」档估算）")
    log(box_bottom())

    # 一万以内不用问，直接下完（一万也就 9 小时，挂着跑就行）
    if 0 < site_total <= 10000:
        log(f"  · 共 {site_total:,} 个，直接全部下完（{_fmt_hours(site_total, speed=spd)}）")
        return (tag, None, None, "id")

    # 先问按什么顺序 —— 默认从最新开始（用户明确要求），评分优先是可选的
    log("\n  按什么顺序下？")
    log("    （大标签的话，「评分最高」往往比「最新」更值得收）")
    order = menu("选顺序", [("从最新开始下（默认）", "id"),
                             ("按评分从高到低下", "score")],
                 default="1", allow_back=True)
    if order in (BACK, HOME):
        return order

    opts = []
    if site_total > 100000:
        opts.append((f"先下 2000 个试试（{_fmt_hours(2000, speed=spd)}）", 2000))
        opts.append((f"下 5000 个（{_fmt_hours(5000, speed=spd)}）", 5000))
        opts.append((f"下 10000 个（{_fmt_hours(10000, speed=spd)}）", 10000))
    elif site_total > 30000:
        opts.append((f"先下 2000 个（{_fmt_hours(2000, speed=spd)}）", 2000))
        opts.append((f"下 5000 个（{_fmt_hours(5000, speed=spd)}）", 5000))
    else:
        opts.append((f"先下一半（{site_total//2:,} 个，"
                     f"{_fmt_hours(site_total//2, speed=spd)}）", site_total // 2))
    opts.append(("不限，一直下到下完为止", None))
    opts.append(("自己填个数", "custom"))

    pick = menu("这次下多少个？（下次可以继续下）", opts, default="1")
    if pick in (BACK, HOME):
        return pick

    if pick == "custom":
        while True:
            raw = ask_nav("填个数（纯数字）", "2000")
            if raw in (BACK, HOME):
                return raw
            if raw.isdigit() and int(raw) > 0:
                cap = int(raw)
                log(f"  · 本次最多 {cap} 个，{_fmt_hours(cap, speed=spd)}")
                return (tag, None, cap, order)
            log("  ⚠ 请填纯数字，比如 3000")
            continue

    if pick is None:
        log(f"  · 不限量，{_fmt_hours(site_total, speed=spd)}。中途可随时停，下次接着下。")
    else:
        log(f"  · 本次最多 {pick} 个，{_fmt_hours(pick, speed=spd)}")
    return (tag, None, pick, order)


def interactive(cfg):
    """主菜单。所有功能都能从这里进，不用记命令。"""
    ui_main_header(cfg)

    if not ensure_credentials(cfg):
        return None

    asked_resume = False      # 「没下完的」只在刚打开时问一次，之后不再烦

    while True:
        out = cfg.get("out_dir") or default_out_dir()
        ui_set_ctx(out, cfg, cfg.get("workers", 1))

        # 刚打开时先看有没有没下完的，问一句下不下（只问第一次）
        if not asked_resume:
            asked_resume = True
            try:
                r = ask_resume(out)
            except Exception:
                r = None
            if r and r not in (HOME, "SKIP"):
                return build_resume_args(cfg, r)

        ui_clear()
        log(hr())
        log("   " + c("主菜单", "title"))
        log("   " + c(ui_ctx_line(), "dim"))
        log(hr())

        # 有没下完的标签，先提醒一下，让人选是接着下还是换个标签
        pending = find_resumable(out)
        if pending:
            log("\n  ⏸ 有没下完的：")
            _pl = pick_pending_layout(
                [(n, h, m, why_short(w)) for n, h, w, m in pending[:5]])
            for name, have, why, mode in pending[:5]:
                log(pending_line("", name, have, mode, why_short(why), _pl))
            if len(pending) > 5:
                log(f"     … 还有 {len(pending)-5} 个")

        # 清单坏了/没了但能救 —— 早说比晚说强，不然等下完了才发现白下
        try:
            bk_broken = scan_broken_manifests(out)
        except Exception:
            bk_broken = []
        if bk_broken:
            log("\n  ⚠ 有清单坏了或没了，但有备份可以恢复：")
            for d, n in bk_broken[:3]:
                log("     %s  —— 有 %d 份备份" % (d.name, n))
            log("     去「设置 → 清单恢复」捞回来")

        log(f"\n  当前目录：{out}")

        n_fail = sum(n for _, n, _ in scan_all_failed(out))
        # 统一文件名、网络诊断挪进设置里了 —— 这俩是低频操作，
        # 挂在下载入口旁边反而把主菜单撑长
        # 三个"往回找"的功能按扫描区间排：更早 / 中间 / 复查
        opts = [("1", "下载标签", "dl"),
                ("2", "补新（已有标签补最新发布的）", "update"),
                ("3", "补旧（补历史部分，往更早下）", "older"),
                ("4", "补漏（补中间缺的）", "gaps"),
                ("5", "扫老图（复查有没有漏下的）", "rescan"),
                ("6", f"重试失败的（{n_fail} 个）" if n_fail else "重试失败的", "retry"),
                ("7", "强制补回（误删的图重新下）", "redl"),
                ("8", "设置", "set"),
                ("0", "退出", "exit")]
        # 「已忽略的」只有这里有入口 —— 没有的话这一项不显示，不占版面
        # 用字母键 u 而不是数字：数字位留给以后新增的功能
        n_ign = len(scan_ignored(out))
        if n_ign:
            opts.insert(-1, ("u",
                             f"恢复已忽略的（{n_ign} 个）", "unignore"))
        # 有多少个没下完就写几个 —— 之前写的是 pending[0][0]（第一个标签名），
        # 有多个时会让人误以为 r 只能续那一个
        default = "1"
        if pending:
            n_p = len(pending)
            label = (f"继续没下完的（{n_p} 个）" if n_p > 1
                     else f"继续没下完的（{pending[0][0]}）")
            opts.insert(1, ("r", label, "resume"))
            default = "r"          # 有没下完的，直接回车就续上

        act = menu("选一项", opts, default=default, allow_back=False)

        if act == "resume":
            # 直接把没下完的标签塞进向导，省得再输一遍
            st_tags = [n for n, _, _, _ in pending]
            res = _resume_flow(cfg, st_tags)
            if res is HOME or res is None:
                continue
            return res

        if act is HOME or act == "exit":
            log("\n  再见 👋")
            return None

        if act == "older":
            res = older_wizard(cfg)
            if res is HOME or res is None:
                continue
            return res          # 不 return 会掉进下面的下载向导，死循环

        if act == "gaps":
            res = fill_gaps_wizard(cfg)
            if res is HOME or res is None:
                continue
            return res


        if act == "rescan":
            res = rescan_older_wizard(cfg)
            if res is HOME or res is None:
                continue
            return res

        if act == "update":
            res = update_wizard(cfg)
            if res is HOME or res is None:
                continue
            return res

        if act == "retry":
            res = retry_failed_wizard(cfg)
            if res is HOME or res is None:
                continue
            return res

        if act == "set":
            settings_menu(cfg)
            continue

        if act == "unignore":
            ignored_wizard(out)
            continue

        # 强制补回：改成按标签列表选，能看出每个标签缺多少
        if act == "redl":
            res = redownload_wizard(cfg)
            if res is HOME or res is None:
                continue
            return res

        # 下载：向导自己处理后退，返回 args 就开跑
        res = download_wizard(cfg, redownload=(act == "redl"))
        if res is HOME or res is None:
            continue             # 回主菜单
        return res

# --------------------------------------------------------------------------- #
def build_argparser():
    ap = argparse.ArgumentParser(
        description="Gelbooru 标签下载器（图片+视频混装 · 安全优先）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="不带任何参数运行 → 进入向导模式，手机上最省事。",
    )
    ap.add_argument("-t", "--tag", action="append", default=[], dest="tags",
                    help="标签，可重复传；画师名/角色名/通用标签都行")
    ap.add_argument("-f", "--tags-file", help="标签列表文件，一行一个（# 开头为注释）")
    ap.add_argument("-k", "--api-key", default=os.getenv("GELBOORU_API_KEY"))
    ap.add_argument("-u", "--user-id", default=os.getenv("GELBOORU_USER_ID"))
    ap.add_argument("--save-cred", action="store_true", help="把凭据存到本地，以后免填")
    ap.add_argument("-o", "--out", default=None, help=f"保存根目录，默认 {default_out_dir()}")
    ap.add_argument("--media", choices=["all", "image", "animated"], default="all",
                    help="all=全部(默认) / image=只要图片 / animated=只要视频动图")
    ap.add_argument("--min-score", type=int)
    ap.add_argument("--rating", choices=["general", "safe", "sensitive",
                                         "questionable", "explicit"],
                    action="append", dest="ratings")
    ap.add_argument("-x", "--exclude", default="", help="排除标签，逗号分隔")
    ap.add_argument("--only", default="", help="必须包含的标签，逗号分隔")
    ap.add_argument("--speed", choices=["safe", "normal", "fast2",
                                        "fast3", "fast4"], default="safe",
                    help="速率档位，默认 safe（最安全）")
    ap.add_argument("--delay", type=float, help="手动指定间隔秒数，覆盖 --speed")
    ap.add_argument("--proxy")
    ap.add_argument("--max-files", type=int, help="每个标签最多下多少个")
    ap.add_argument("--workers", type=int, default=1,
                    help="并发下载线程数，默认 1（保守）；2~4 可明显加速。"
                         "只并行文件下载，清单维护仍是单线程")
    ap.add_argument("--max-pages", type=int, default=20000)
    ap.add_argument("--incremental", action="store_true")
    ap.add_argument("--fresh", action="store_true",
                    help="忽略断点，从头重新扫描（默认是从上次断点继续）")
    ap.add_argument("--dry-run", action="store_true", help="只统计不下载")
    ap.add_argument("--sort-by", choices=["id", "score"], default="id",
                    help="id=按时间从新到旧(默认) / score=按评分从高到低")
    ap.add_argument("--mode", choices=["newer", "older", "oldest", "gaps",
                                       "retry", "all"],
                    help="下载方向：newer=只下新帖(默认) / older=往更早补 / "
                         "oldest=从最早开始下 / all=全量重扫")
    ap.add_argument("--rename-id", action="store_true",
                    help="把已下载的文件统一改成纯 ID 命名（不重新下载）")
    ap.add_argument("--redownload", action="store_true",
                    help="强制补回：清单记着但磁盘上没有的，全部重新下载（误删时用）")
    ap.add_argument("--verify", action="store_true",
                    help="全量校验：只拉列表比对，补回清单里漏掉的（不重复下载）")
    ap.add_argument("--no-pause", action="store_true",
                    help="关掉「按回车继续」，一屏接一屏直接跑（中间输出会一闪而过）")
    ap.add_argument("--keys", action="store_true",
                    help="单键模式：菜单按一下键就执行，不用回车（手机上有用）")
    ap.add_argument("--no-color", action="store_true",
                    help="关掉颜色（重定向到文件时自动关，无需指定）")
    ap.add_argument("--no-clear", action="store_true",
                    help="不停清屏（想保留滚动历史时用）")
    ap.add_argument("-v", "--verbose", action="store_true",
                    help="逐个文件打印详情（默认只显示一行进度）")
    ap.add_argument("--status", action="store_true",
                    help="查看各标签的存档状态（不用联网）")
    ap.add_argument("--diagnose", action="store_true",
                    help="网络体检：一步步试出连不上的原因，不用填 API Key")
    return ap


def main():
    cfg = load_config() or {}
    if not cfg.get("backup_dir"):
        # 没手动指定过 —— 看看用户是不是自己建好了备份夹
        detected = auto_detect_backup_root(
            cfg.get("out_dir") or default_out_dir())
        if detected:
            cfg["backup_dir"] = detected
            try:
                save_config(cfg)
            except Exception:
                pass
    set_backup_root(cfg.get("backup_dir"))
    # 全局黑名单在这装填，菜单和命令行都走这一行。
    # 原来只写在命令行分支里，菜单启动（gbdl 不带参数）时 _BLACKLIST 是空的，
    # 进设置里看过一次黑名单才生效 —— 重启后直接下载就不带 -排除项了。
    set_blacklist(cfg.get("blacklist") or [])

    if len(sys.argv) == 1:
        ui_init(keys=bool(cfg.get("keys")),
                pause=bool(cfg.get("pause", True)))
        args = interactive(cfg)
        # 向导可能返回 None（比如没配凭据就退出了）。
        # 不管它的话下一行 args.speed 会直接崩，看得人一头雾水。
        if args in (None, HOME) or not hasattr(args, "speed"):
            return
    else:
        ap = build_argparser()
        args = ap.parse_args()
        ui_init(getattr(args, "no_color", False),
                getattr(args, "no_clear", False),
                getattr(args, "verbose", False),
                getattr(args, "keys", False) or bool(cfg.get("keys")),
                not getattr(args, "no_pause", False)
                and bool(cfg.get("pause", True)))
        if args.diagnose:
            diagnose(cfg)
            return

        root_default = cfg.get("out_dir") or default_out_dir()

        # 查看状态：不用联网，也不用 API Key
        if args.status:
            show_status(args.out or root_default)
            return

        if args.tags_file:
            p = Path(args.tags_file)
            if not p.exists():
                sys.exit(f"找不到标签文件：{p}")
            for line in p.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line and not line.startswith("#"):
                    args.tags.append(line)
        if not args.tags:
            sys.exit("请至少给一个标签：-t xxx 或 -f tags.txt")
        args.api_key = args.api_key or cfg.get("api_key")
        args.user_id = args.user_id or cfg.get("user_id")
        if not args.api_key or not args.user_id:
            sys.exit("缺少 API Key / User ID。最简单：不带任何参数直接运行，进向导。")
        if args.out is None:
            args.out = cfg.get("out_dir") or default_out_dir()
        if not args.proxy:
            args.proxy = cfg.get("proxy") or None   # 沿用向导里配好的代理
        args.exclude = [f"-{t.strip()}" for t in args.exclude.split(",") if t.strip()]
        args.only = [t.strip() for t in args.only.split(",") if t.strip()]
        if args.save_cred:
            cfg["api_key"], cfg["user_id"] = args.api_key, args.user_id
            save_config(cfg)
            log(f"凭据已保存到 {CONFIG_FILE}")

    if getattr(args, "delay", None):     # --delay 手动覆盖档位
        SPEED[args.speed]["delay"] = args.delay
    if not getattr(args, "delay", None) and len(sys.argv) == 1:
        args.speed = cfg.get("speed", "safe")   # 向导里选的档位
    # 记下当前档，给漏传 speed 的估算当兜底
    set_cur_speed(getattr(args, "speed", None))
    # 并发数：命令行 > 配置 > 1。上限 8，别把 CDN 当自己的带宽用。
    args.workers = max(1, min(8, int(getattr(args, "workers", None)
                                    or cfg.get("workers") or 1)))

    root = Path(args.out)

    # 纯改名：不涉及网络，改完就退出
    if getattr(args, "rename_id", False):
        n, skip, probs = rename_to_id(root, dry_run=False)
        log(f"\n  ✓ 改名完成：{n} 个")
        if probs:
            log(f"  ⚠ {len(probs)} 个没改成")
            for nm, err in probs[:10]:
                log(f"     {nm}  {err}")
        return None

    root.mkdir(parents=True, exist_ok=True)
    try:
        _free = shutil.disk_usage(str(root)).free
        if _free < 512 * 1024 * 1024:
            log(f"  ⚠ 剩余空间只剩 {human(_free)} —— 先清点空间再跑，")
            log("    否则会下到一半开始每张都失败（旧版是不吭声地一直跑）。")
    except Exception:
        pass
    # 真正开下之前上锁：看状态、诊断、备份这些只读操作不锁，
    # 你边下载边开个会话看状态不受影响。
    if not acquire_lock_or_die(root, why="下载"):
        return None
    fetcher = Fetcher(args.api_key, args.user_id, speed=args.speed,
                      proxy=getattr(args, "proxy", None))
    summary = []
    try:
        # 开跑前先确认网络通；不通就一直等（VPN 掉了也能自愈）
        fetcher.wait_forever()
        plan = getattr(args, "plan", None) or {}
        # 一次选了多个标签 → 记进队列。
        # 中途 Ctrl+C 时，剩下没轮到的会在待办里显示，不会凭空消失。
        _batch = [t.strip() for t in args.tags if t.strip()]
        if len(_batch) > 1:
            save_batch_queue(root, _batch, {
                "mode": getattr(args, "mode", None),
                "min_score": getattr(args, "min_score", None),
                "speed": getattr(args, "speed", "safe"),
            })
        for tag in args.tags:
            tag = tag.strip()
            if not tag:
                continue
            # 向导里给这个标签单独选了方向/数量，就临时套用
            mode, cap, sort = plan.get(tag, (None, None, None))
            saved_mode, saved_cap, saved_sort = \
                args.mode, args.max_files, getattr(args, "sort_by", "id")
            # 开下前记下这次的任务参数，中断后能照原样续
            # （数量、排序、评分下限都记，不然续传会变回默认按 ID）
            _tdir = root / safe_name(tag)
            save_task(_tdir, tag, {
                "mode": mode or getattr(args, "mode", None),
                "cap": cap if cap is not None else getattr(args, "max_files", None),
                "sort": sort or getattr(args, "sort_by", "id"),
                "min_score": getattr(args, "min_score", None),
                "speed": getattr(args, "speed", "safe"),
            })
            # 补新/再次下载：沿用清单里记的评分下限，
            # 否则查询条件对不上，清单会作废导致全量重扫
            saved_ms = args.min_score
            # 向导里给这个标签单独填过 → 用它；否则退回清单/全局值
            _sm = getattr(args, "score_map", None) or {}
            if tag in _sm:
                args.min_score = _sm[tag]
            else:
                _mf = root / safe_name(tag) / MANIFEST_NAME
                if _mf.exists():
                    try:
                        _m = json.loads(_mf.read_text(encoding="utf-8"))
                        if _m.get("min_score") is not None:
                            args.min_score = _m["min_score"]
                    except Exception:
                        pass
            if mode:
                args.mode = mode
            if sort:
                args.sort_by = sort
            if cap is not None:
                args.max_files = cap
            elif mode in ("older", "oldest") and saved_cap:
                pass                      # 命令行也限了量就沿用
            elif mode in ("older", "oldest"):
                args.max_files = None     # 没限量就别让旧值干扰
            try:
                try:
                    ok, skip, fail = iter_tag(fetcher, tag, root / safe_name(tag),
                                              args)
                except KeyboardInterrupt:
                    # 用户中断：这一个已经有 .dl_state.json 记着了，
                    # 从队列划掉，把**后面没轮到的**留着下次提醒。
                    pop_batch_queue(root, tag)
                    raise
                # 正常跑完，从队列划掉
                pop_batch_queue(root, tag)
                # 记下评分下限，下次再下这个标签时自动沿用
                mf = root / safe_name(tag) / MANIFEST_NAME
                if mf.exists():
                    try:
                        mm = json.loads(mf.read_text(encoding="utf-8"))
                        _finalize_manifest(mm, tag, mm.get("query", tag),
                                           getattr(args, "min_score", None))
                        save_manifest(root / safe_name(tag), mm)
                        # 这次的目标达成了就把待办清掉，不再提醒。
                        # 之前只看 complete —— 补新跑完后 newest_complete
                        # 虽是 True，但历史没下完导致 complete 仍为 False，
                        # 于是补明明做完了却一直挂在待办里（真 bug）。
                        if goal_reached(mm, mode or getattr(args, "mode",
                                                            None)):
                            clear_task(root / safe_name(tag), tag, TASK_DONE)
                    except Exception:
                        pass
            finally:
                args.mode, args.max_files = saved_mode, saved_cap
                args.sort_by = saved_sort
                args.min_score = saved_ms
            summary.append((tag, ok, skip, fail))
        # 整批跑完，队列作废
        clear_batch_queue(root)
    finally:
        fetcher.close()

    log("\n" + hr("="))
    log("  全部完成")
    log(hr("="))
    tot = [0, 0, 0]
    # 标签名没边没沿（dressed_shadow_(meme) 这种多词标签就 22 列），
    # 写死 28 会把整行顶出屏幕 —— 按可用宽度算，超了就截断
    # 右侧固定部分实占 36 列（含中文），加左边 2 格缩进 = 38
    _tw = max(8, min(28, term_cols() - 39))
    for tag, ok, skip, fail in summary:
        _nm = clip_disp(safe_name(tag), _tw)
        log("  " + pad_disp(_nm, _tw)
            + f" 下载 {ok:>5} | 跳过 {skip:>5} | 失败 {fail:>4}")
        tot[0] += ok; tot[1] += skip; tot[2] += fail
    log("  " + pad_disp("── 合计", _tw)
        + f" 下载 {tot[0]:>5} | 跳过 {tot[1]:>5} | 失败 {tot[2]:>4}")
    log(f"\n  总流量 {human(fetcher.bytes_got)} | 请求 {fetcher.reqs} 次")
    log(f"  保存位置：{root.resolve()}")


if __name__ == "__main__":
    main()
