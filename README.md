# gbdl · Gelbooru 标签下载器（Termux / 安卓）

[![CI](https://github.com/cgxjdt/gelbooru-tag-download/actions/workflows/ci.yml/badge.svg)](https://github.com/cgxjdt/gelbooru-tag-download/actions/workflows/ci.yml)

> 按标签把 Gelbooru 上的图片和视频批量存到手机：断点续传、不重复下载、不会把站刷崩。
> 单文件、零第三方依赖（只要 `requests`）、手机 Termux 里一行命令启动。

```bash
gbdl          # 打开菜单，剩下按提示选
```

---

## 界面预览

| 主菜单 | 下载进度 |
|:---:|:---:|
| ![主菜单](docs/screenshots/menu.svg) | ![下载进度](docs/screenshots/progress.svg) |

> 两张图都是**由真实终端输出重排版生成**的（不是手绘 mockup），示例目录为 `Gelbooru-demo`。
> 手机上 40 列左右会显示成这样：主菜单清屏重绘、顶部常驻当前目录与速度档；下载时只刷一行进度，窄屏自动降级不折行。

## 它解决什么问题

Gelbooru 上一个画师可能有几千张图，网页端只能一页页手点。这个脚本：

- **按标签建文件夹**，图 + 视频混装（jpg/png/gif/webp/mp4/webm…）
- **断了能续**：断网、息屏被杀、手动 Ctrl+C，下次从断点继续
- **下过的不会再下**：清单记账，跳过已下载的 ID（清单记着就算下过，磁盘删了也不会重下）
- **不会把站弄卡**：默认 3 秒 1 请求（官方额度的 1/30），被限流自动降速、自动退避
- **清单会自己备份**：每次保存清单顺手存一份到隐藏目录，误删/写坏能捞回来

## 功能一览

| 功能 | 入口 | 说明 |
|---|---|---|
| 下载标签 | 菜单 1 | 首次全量；自动跳过已有 |
| 补新 | 菜单 2 | 只下画师新发的那几张（日常最常用） |
| 补旧 | 菜单 3 | 大标签往更早的历史补，可限量 |
| 补漏 | 菜单 4 | 找出清单与磁盘之间的"洞"补上 |
| 扫老图 | 菜单 5 | 复查有没有漏下的 |
| 重试失败的 | 菜单 6 | 只补失败队列里的那几个 |
| 强制补回 | 菜单 7 | 误删后的图重新下载 |
| 状态 / 设置 | 菜单 8 | 保存目录、速度、代理、账号、备份、删除、导出、改名… |
| 网络体检 | `gbdl --diagnose` | 逐步试直连 / 代理，告诉你卡在哪 |
| 并发下载 | `--workers N` | 只并行文件下载，清单维护仍单线程 |
| 标签黑名单 | 设置 12 | 全局屏蔽不想要的标签，所有查询统一生效 |

## 环境要求

| 项 | 要求 |
|---|---|
| 系统 | Android（Termux，建议从 F-Droid 安装） |
| Python | 3.8+ |
| 依赖 | `requests`（安装脚本会自动装） |
| 网络 | 能访问 `gelbooru.com`；多数地区需要代理，**Termux 不认系统代理，需开 TUN 模式** |
| 账号 | Gelbooru 账号的 `User ID`（纯数字）+ `API Key` |

## 安装

把 `gelbooru_tag_dl.py` 和 `termux_setup.sh` 放进 `/storage/emulated/0/Gelbooru/`，Termux 里：

```bash
termux-setup-storage          # 弹权限框点允许
cd ~/storage/shared/Gelbooru
bash termux_setup.sh
```

看到 `⑦ 安装完成 🎉` 就好了，以后只敲 `gbdl`。

## 用法

### 菜单（推荐）

```bash
gbdl
```

第一次会让你填 User ID / API Key（之后记住）。完整步骤见 **[使用说明.md](使用说明.md)**（新手向，带故障排查表）。

### 命令行

```bash
gbdl -t blue_archive                    # 下载某个标签
gbdl -t blue_archive --dry-run          # 只统计数量，不下载
gbdl -t blue_archive --workers 3        # 3 线程并发（约 2~3 倍）
gbdl -t blue_archive --mode older       # 往更早的历史补
gbdl -t touhou --sort-by score --max-files 2000
gbdl --status                           # 查看各标签状态（不联网）
gbdl --diagnose                         # 网络体检
```

常用开关：

| 开关 | 作用 |
|---|---|
| `--speed {safe,normal,fast2,fast3,fast4}` | 请求间隔，默认 `safe` |
| `--workers N` | 并发下载线程，默认 1（建议 2–4，上限 8） |
| `-v/--verbose` | 逐个文件打印详情（默认只刷一行进度） |
| `--keys` | 单键模式：菜单按一个键就执行，不用回车 |
| `--no-pause` | 关掉「按回车继续」，不停顿地跑完 |
| 断点续传（默认开启） | 半截的 `.part` 会用 HTTP Range 接着下，不再整张重来 |
| `--no-color` / `NO_COLOR=1` | 关颜色 |
| `--no-clear` | 不清屏，保留滚动历史 |
| `--max-files N` | 每个标签最多下多少 |
| `--min-score N` | 只下评分 ≥ N 的 |
| `--media {all,image,animated}` | 只要图片 / 只要视频动图 |

## 工作原理（三句话）

1. 用 **API**（`gelbooru.com/index.php?page=dapi&s=post&q=index`）按标签翻页拿帖子列表，每页 100 条。
2. 图片本身从 **CDN**（`img*.gelbooru.com`）下载 —— 这条链路不占 API 额度，也不需要带 key。
3. 每下完一张把 ID 记进 `tag_manifest.json`（原子写 + 自动备份），下次据此跳过。

## 性能与限额

- 默认速度档只用到官方限额的约 **1/30**（社区普遍认为认证后上限在 10 请求/秒左右，站点会主动限流）。
- 真实瓶颈通常是网络延迟：挂代理时单请求十几秒很常见，此时并发比调速度档有效得多。

| 场景（21876 张，单请求约 12 秒） | 预计耗时 |
|---|---|
| 单线程 | 约 70 小时 |
| `--workers 3` | 约 15 小时（实测约 2.5 倍） |

请**不要**：把速度开到最快长期挂、同时开多个窗口跑同一目录（有进程锁会拦，但别硬绕）、用多账号轮换。

## 界面

- 有终端时才有颜色和清屏；重定向到文件自动变纯文本（方便 `grep`）。
- 下载只刷一行进度：`142/21876 [########....] 24% 1.4MB/s ETA 12分`，窄屏会自动降级、不折行。

## 项目结构

```
gelbooru_tag_dl.py            主程序（单文件，全部逻辑）
termux_setup.sh               Termux 一键安装器（生成 gbdl 命令）
使用说明.md                    新手向手册（安装 / 首次使用 / 故障排查）
使用说明-详细版.md              详细参考（清单格式、备份机制、全部设置项）
docs/screenshots/             界面截图（由真实终端输出生成）
LICENSE
```

## 文档

- **[使用说明.md](使用说明.md)** — 从装 Termux 开始，一步一步（含"出问题了怎么办"查表）
- **[使用说明-详细版.md](使用说明-详细版.md)** — 每个功能、每个设置项的细节

## 常见问题

**Q：一直卡在"连不上 Gelbooru"？**
A：① 确认代理已连接；② **Clash 类工具必须开 TUN 模式**（设置 → 覆写 → 启用 TUN，堆栈 mixed），因为 Termux 不读系统代理；③ 跑 `gbdl --diagnose` 看它卡在哪一步。

**Q：`API 返回 401`？**
A：User ID（纯数字）和 API Key 填反或抄错。设置 → 账号 重填。

**Q：命中 0？**
A：标签拼错或多词没用下划线（`blue_archive` 而不是 `blue archive`）。浏览器搜一下，照抄地址栏 `tags=` 后面的。

**Q：图和网页显示的数量不一致？**
A：网页上的数字是缓存的；以清单数为准。

**Q：能不能不装 Termux？**
A：这是 Python 脚本，需要 Python 运行时；Termux 是安卓上最省事的方式。理论上也能在电脑上跑（`python gelbooru_tag_dl.py`），默认目录会回退到当前目录下的 `Gelbooru/`。

## 免责声明

- 本项目**不含任何媒体文件**，只是下载工具；下载什么、怎么用，由使用者自行负责。
- 与 Gelbooru 官方无关，未获其背书。请遵守站点条款与当地法律，尊重画师与版权方。
- 默认限速已经很保守，但仍请注意不要对站点造成压力。
- 本工具由 **AI 辅助生成**并在真机（Termux / Android）上测试过；不提供任何担保。

## 开发

```bash
python -m pip install requests pytest
python -m pytest -q          # 纯函数与本地状态测试，不联网
```

CI 每次 push 会跑：语法编译、单元测试、`--help` 冒烟、`ruff` 静态检查（未定义名/未使用导入）、以及「脚本里没有硬编码凭据」的扫描。

## 授权

[MIT](LICENSE)

---

<sub>English: A single-file, dependency-light Gelbooru tag downloader for Android/Termux — tag-based folders, resumable downloads, manifest-backed dedup, conservative rate limiting, and an optional concurrent download mode. See `使用说明.md` (Chinese, beginner-oriented) for setup. MIT licensed. Not affiliated with Gelbooru.</sub>
