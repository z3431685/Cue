#!/bin/bash
# Cue v2.1 飞牛 fnOS 原生离线套件 (.fpk) 幂等一键打包脚本
# 用法：
#   ./build_fpk.sh                  # 本地极速构建（约 1~2 秒，零网络依赖）
#   ./build_fpk.sh --remote-fnpack  # 通过增量 rsync 同步到飞牛真机调用官方 fnpack build 打包
set -Eeuo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
CINEBRIDGE_SRC="$REPO_ROOT/cinebridge"
DIST_DIR="$REPO_ROOT/dist"
WHEELS_DIR="$SCRIPT_DIR/wheels"
BOOTSTRAP_DIR="$SCRIPT_DIR/bootstrap"
TEMPLATE_DIR="$SCRIPT_DIR/template"

export COPYFILE_DISABLE=1

MODE="local"
REMOTE_HOST="fnos"
for arg in "$@"; do
    case "$arg" in
        --remote-fnpack) MODE="remote" ;;
        --host=*) REMOTE_HOST="${arg#--host=}" ;;
        -h|--help)
            echo "用法: $0 [--remote-fnpack] [--host=fnos]"
            exit 0
            ;;
        *)
            echo "未知参数: $arg" >&2
            exit 1
            ;;
    esac
done

[ -d "$CINEBRIDGE_SRC" ] || { echo "错误：未找到源码目录 $CINEBRIDGE_SRC" >&2; exit 1; }
[ -d "$WHEELS_DIR" ] || { echo "错误：未找到离线依赖目录 $WHEELS_DIR" >&2; exit 1; }
[ -f "$SCRIPT_DIR/requirements-fnos.txt" ] || { echo "错误：未找到 $SCRIPT_DIR/requirements-fnos.txt" >&2; exit 1; }

PYTHON_BIN="$(command -v python3 || echo /usr/bin/python3)"
APP_VERSION="$("$PYTHON_BIN" -c '
import re, pathlib
txt = pathlib.Path("'"$CINEBRIDGE_SRC/__init__.py"'").read_text(encoding="utf-8")
m = re.search(r"__version__\s*=\s*[\"\x27]([^\"\x27]+)[\"\x27]", txt)
print(m.group(1) if m else "2.1.2")
')"
PKG_RELEASE="${CUE_FPK_RELEASE:-1}"
FPK_VERSION="${APP_VERSION}-${PKG_RELEASE}"
OUT_FPK="$DIST_DIR/Cue-fnOS-x86_64-v${APP_VERSION}.fpk"

START_TS="$("$PYTHON_BIN" -c 'import time; print(f"{time.time():.3f}")')"

STAGE_BASE="$(mktemp -d "${TMPDIR:-/tmp}/cue-fnos-stage.XXXXXX")"
STAGE_DIR="$STAGE_BASE/cue"
cleanup() {
    rm -rf "$STAGE_BASE"
}
trap cleanup EXIT

mkdir -p "$STAGE_DIR" "$DIST_DIR"

# 1. 复制 fnpack 标准模板骨架（不触碰原仓库 cinebridge/）
cp -R "$TEMPLATE_DIR/"* "$STAGE_DIR/"
sed "s/__FPK_VERSION__/$FPK_VERSION/g" "$TEMPLATE_DIR/manifest" > "$STAGE_DIR/manifest"
chmod 755 "$STAGE_DIR/cmd/"* "$STAGE_DIR/app/bin/"*
chmod 600 "$STAGE_DIR/config/resource"

# 2. 复制最新 cinebridge 源码（排除 __pycache__ / .pyc / .DS_Store）
mkdir -p "$STAGE_DIR/app/server/cinebridge"
rsync -a \
    --exclude='__pycache__' \
    --exclude='*.pyc' \
    --exclude='*.pyo' \
    --exclude='.DS_Store' \
    --exclude='._*' \
    "$CINEBRIDGE_SRC/" "$STAGE_DIR/app/server/cinebridge/"
cp "$SCRIPT_DIR/requirements-fnos.txt" "$STAGE_DIR/app/server/requirements-fnos.txt"

# 3. 放入 Linux x86_64 离线 wheels 与 pip 引导包
mkdir -p "$STAGE_DIR/app/wheels/linux_x86_64" "$STAGE_DIR/app/bootstrap"
cp "$WHEELS_DIR/"*.whl "$STAGE_DIR/app/wheels/linux_x86_64/"
rm -f "$STAGE_DIR/app/wheels/linux_x86_64/pip-"*.whl "$STAGE_DIR/app/wheels/linux_x86_64/setuptools-"*.whl
if compgen -G "$BOOTSTRAP_DIR/pip-*.whl" >/dev/null; then
    cp "$BOOTSTRAP_DIR/"pip-*.whl "$STAGE_DIR/app/bootstrap/"
elif compgen -G "$WHEELS_DIR/pip-*.whl" >/dev/null; then
    cp "$WHEELS_DIR/"pip-*.whl "$STAGE_DIR/app/bootstrap/"
else
    echo "错误：未找到离线 pip-*.whl 引导包" >&2
    exit 1
fi

# 4. 矢量超采样渲染全尺寸高清抗锯齿品牌图标
"$PYTHON_BIN" "$SCRIPT_DIR/render_icons.py" "$STAGE_DIR"

# 5. 生成最终 .fpk
if [ "$MODE" = "remote" ]; then
    REMOTE_WORK="/tmp/cue-fnpack-build"
    ssh "$REMOTE_HOST" "mkdir -p '$REMOTE_WORK/cue'"
    rsync -az --delete \
        --exclude='.DS_Store' \
        --exclude='._*' \
        "$STAGE_DIR/" "$REMOTE_HOST:$REMOTE_WORK/cue/"
    ssh "$REMOTE_HOST" "cd '$REMOTE_WORK' && rm -f cue.fpk && fnpack build -d ./cue --nosign"
    rsync -az "$REMOTE_HOST:$REMOTE_WORK/cue.fpk" "$OUT_FPK"
elif command -v fnpack >/dev/null 2>&1; then
    (cd "$STAGE_BASE" && fnpack build -d ./cue --nosign >/dev/null)
    mv -f "$STAGE_BASE/cue.fpk" "$OUT_FPK"
else
    "$PYTHON_BIN" "$SCRIPT_DIR/pack_fpk.py" "$STAGE_DIR" "$OUT_FPK"
fi

END_TS="$("$PYTHON_BIN" -c 'import time; print(f"{time.time():.3f}")')"
ELAPSED="$("$PYTHON_BIN" -c "print(f'{float(\"$END_TS\") - float(\"$START_TS\"):.2f}')")"
SIZE_HUMAN="$(ls -lh "$OUT_FPK" | awk '{print $5}')"
echo "打包完成: $OUT_FPK (版本 ${FPK_VERSION}, 体积 ${SIZE_HUMAN}, 耗时 ${ELAPSED}s)"
