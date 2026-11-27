#!/data/data/com.termux/files/usr/bin/bash
#=============================================================
#  Gelbooru 标签下载器 · Termux 一键安装（安卓）
#-------------------------------------------------------------
#  用法：把本文件和 gelbooru_tag_dl.py 放同一目录，然后
#        bash termux_setup.sh
#  装完后，任何时候敲  gbdl  就能启动。
#
#  可以重复运行，不会弄坏已有的东西。
#=============================================================

set -e

GREEN='\033[1;32m'; YELLOW='\033[1;33m'; CYAN='\033[1;36m'; NC='\033[0m'
say()  { echo -e "${GREEN}==>${NC} $1"; }
warn() { echo -e "${YELLOW}  !!${NC} $1"; }
info() { echo -e "${CYAN}   ->${NC} $1"; }

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
SRC="$SCRIPT_DIR/gelbooru_tag_dl.py"

if [ ! -f "$SRC" ]; then
    echo "找不到 gelbooru_tag_dl.py"
    echo "请把 termux_setup.sh 和 gelbooru_tag_dl.py 放在同一个目录里，再重跑。"
    exit 1
fi

# 找到真正的 python 命令
PY=""
for c in python3 python; do
    if command -v "$c" >/dev/null 2>&1; then PY="$c"; break; fi
done

echo
say "① 检查 / 安装 Python"
if [ -z "$PY" ]; then
    info "没找到 Python，正在安装（约 1~2 分钟）"
    pkg update -y
    pkg install -y python python-pip termux-tools
    for c in python3 python; do
        if command -v "$c" >/dev/null 2>&1; then PY="$c"; break; fi
    done
fi
if [ -z "$PY" ]; then
    echo "Python 装不上。请手动执行：pkg install python  然后再跑本脚本。"
    exit 1
fi
info "用这个 Python：$PY（$(command -v $PY)）"

echo
say "② 检查 / 安装 requests 库"
if "$PY" -c "import requests" >/dev/null 2>&1; then
    info "requests 已经装好了，跳过"
else
    info "正在安装 requests…"
    # 新版 Termux 的 pip 会拦住系统级安装，所以准备三种办法依次试
    ok=0
    # 办法一：pkg 源里直接装
    if pkg install -y python-requests >/dev/null 2>&1 && \
       "$PY" -c "import requests" >/dev/null 2>&1; then
        ok=1; info "用 pkg 装好了"
    fi
    # 办法二：pip 加 --break-system-packages
    if [ "$ok" = "0" ]; then
        if "$PY" -m pip install requests --break-system-packages \
              -i https://pypi.tuna.tsinghua.edu.cn/simple >/dev/null 2>&1 && \
           "$PY" -c "import requests" >/dev/null 2>&1; then
            ok=1; info "用 pip 装好了"
        fi
    fi
    # 办法三：普通 pip（装到用户目录）
    if [ "$ok" = "0" ]; then
        "$PY" -m pip install --user requests \
              -i https://pypi.tuna.tsinghua.edu.cn/simple || true
        "$PY" -c "import requests" >/dev/null 2>&1 && ok=1 && info "用 pip --user 装好了"
    fi
    if [ "$ok" = "0" ]; then
        warn "requests 没装上。请手动跑这两条试试："
        echo "     pkg install python-requests"
        echo "     $PY -m pip install requests --break-system-packages"
        echo "  装好后再重跑本脚本。"
        exit 1
    fi
fi

echo
say "③ 申请手机存储权限"
if [ ! -d "$HOME/storage/shared" ]; then
    echo "  → 手机上会弹出权限框，请点「允许 / Allow」"
    echo "  → 如果没弹框，去 系统设置 → 应用管理 → Termux → 权限 → 存储 → 允许"
    termux-setup-storage
    sleep 3
fi
if [ ! -d "$HOME/storage/shared" ]; then
    warn "没检测到 ~/storage/shared，存储权限可能没给。"
    warn "请到 系统设置 → 应用管理 → Termux → 权限 里打开「存储」，然后重跑本脚本。"
    exit 1
fi
info "存储权限 OK"

echo
say "④ 安装主程序"
mkdir -p "$HOME/bin"
cp "$SRC" "$HOME/bin/gelbooru_tag_dl.py"
chmod +x "$HOME/bin/gelbooru_tag_dl.py"
info "已装到 $HOME/bin/gelbooru_tag_dl.py"

# 目标文件夹：/storage/emulated/0/Gelbooru
SAVE_DIR="$HOME/storage/shared/Gelbooru"
mkdir -p "$SAVE_DIR"
info "下载目录已就绪：$SAVE_DIR"

echo
say "⑤ 创建快捷命令 gbdl"
cat > "$HOME/bin/gbdl" <<EOF
#!/data/data/com.termux/files/usr/bin/bash
# 自动生成的启动器。锁唤醒锁，防止息屏后被系统杀后台。
command -v termux-wake-lock >/dev/null 2>&1 && termux-wake-lock

$PY "\$HOME/bin/gelbooru_tag_dl.py" "\$@"
CODE=\$?

command -v termux-wake-unlock >/dev/null 2>&1 && termux-wake-unlock
exit \$CODE
EOF
chmod +x "$HOME/bin/gbdl"
info "已生成 $HOME/bin/gbdl"

# 让 ~/bin 进 PATH（bash / zsh 都写一遍，避免重复添加）
for rc in "$HOME/.bashrc" "$HOME/.zshrc" "$HOME/.profile"; do
    touch "$rc"
    grep -q 'HOME/bin' "$rc" 2>/dev/null || \
        echo 'export PATH="$HOME/bin:$PATH"' >> "$rc"
done
export PATH="$HOME/bin:$PATH"

echo
say "⑥ 验证"
if "$PY" -c "import requests,sys; print('requests OK')" 2>/dev/null; then
    info "依赖检查通过"
else
    warn "依赖检查没过，重跑本脚本试试"
fi
if command -v gbdl >/dev/null 2>&1; then
    info "gbdl 命令已就绪"
else
    warn "gbdl 还没生效，重开一个 Termux 窗口就好"
fi

echo
say "⑦ 安装完成 🎉"
echo
echo -e "   启动下载器，以后永远只敲这一条："
echo -e "      ${CYAN}gbdl${NC}"
echo
echo -e "   图片保存位置：${CYAN}/storage/emulated/0/Gelbooru/${NC}"
echo "                  （手机「文件管理 → 内部存储」就能看到，相册里也能刷到）"
echo
warn "三个必须注意的点："
echo "   1. 长时间下载前，从手机顶部下拉通知栏，"
echo "      找到 Termux 的常驻通知，点一下「Acquire wakelock」（获取唤醒锁）。"
echo "      不然息屏几分钟后系统会直接把下载进程杀掉。"
echo "      （用 gbdl 启动的话已自动处理，但不保证所有机型都生效）"
echo
echo "   2. 建议连着 WiFi 跑。视频文件动辄几十 MB，用流量会很烧。"
echo
echo "   3. 如果你要挂 VPN 才能上 Gelbooru："
echo "      Termux 是命令行程序，不认安卓的系统代理，"
echo "      必须在 Clash 里开「TUN 模式」才能生效。"
echo "      开法：Clash Meta → 设置 → 覆写 → 启用 TUN → 堆栈选 mixed"
echo "      弄完在菜单里选「4) 网络诊断」体检一下。"
echo
echo "   现在直接敲  gbdl  就能开始。"
echo
