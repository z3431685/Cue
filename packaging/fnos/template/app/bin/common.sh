#!/bin/bash
# Common fnOS lifecycle contract for Cue.
set -Eeuo pipefail
umask 077

package_unexpected_failure() {
    local status="$?" line="${BASH_LINENO[0]:-0}"
    trap - ERR
    local message="Cue 环境准备失败（脚本第 ${line} 行，错误码 ${status}），请检查目录权限、python312 组件及安装包完整性。"
    if [ -n "${TRIM_TEMP_LOGFILE:-}" ]; then
        printf '%s\n' "$message" > "$TRIM_TEMP_LOGFILE" 2>/dev/null || true
    fi
    printf '%s\n' "$message" >&2
    exit 1
}
trap package_unexpected_failure ERR

package_fail() {
    local message="$1"
    if [ -n "${TRIM_TEMP_LOGFILE:-}" ]; then
        printf '%s\n' "$message" > "$TRIM_TEMP_LOGFILE" 2>/dev/null || true
    fi
    printf '%s\n' "$message" >&2
    exit 1
}

require_paths() {
    [ -n "${TRIM_APPDEST:-}" ] || package_fail "应用安装路径未提供，请从飞牛应用中心重试。"
    [ -n "${TRIM_PKGVAR:-}" ] || package_fail "应用数据路径未提供，请从飞牛应用中心重试。"
    [ -n "${TRIM_PKGETC:-}" ] || package_fail "应用配置路径未提供，请从飞牛应用中心重试。"
    case "$TRIM_APPDEST:$TRIM_PKGVAR:$TRIM_PKGETC" in
        *$'\n'*|*$'\r'*) package_fail "应用目录路径格式无效。" ;;
    esac
}

runtime_python() {
    local runtime_bin=/var/apps/python312/target/bin
    if [ -x "$runtime_bin/python3.12" ]; then
        printf '%s\n' "$runtime_bin/python3.12"
    elif [ -x "$runtime_bin/python3" ]; then
        printf '%s\n' "$runtime_bin/python3"
    elif [ -e "$runtime_bin/python3.12" ] || [ -L "$runtime_bin/python3.12" ] || \
         [ -e "$runtime_bin/python3" ] || [ -L "$runtime_bin/python3" ]; then
        package_fail "飞牛 Python 3.12 运行时当前不可执行，请检查 python312 应用状态与权限。"
    else
        package_fail "未找到飞牛 Python 3.12 运行时，请先在应用中心安装并启用 python312。"
    fi
}

architecture_name() {
    case "$(uname -m)" in
        x86_64|amd64) printf '%s\n' linux_x86_64 ;;
        aarch64|arm64) printf '%s\n' linux_aarch64 ;;
        *) package_fail "此应用包暂不支持当前 CPU 架构。" ;;
    esac
}

initialize_storage() {
    require_paths
    mkdir -p "$TRIM_PKGETC" "$TRIM_PKGVAR" \
        "$TRIM_PKGVAR/data" "$TRIM_PKGVAR/logs" "$TRIM_PKGVAR/run"
    chmod 700 "$TRIM_PKGVAR/data" "$TRIM_PKGVAR/logs" "$TRIM_PKGVAR/run"
}

write_cli_wrapper() {
    local venv="$TRIM_PKGVAR/venv"
    cat > "$venv/bin/cinebridge" <<EOF
#!/bin/bash
export PYTHONPATH="$TRIM_APPDEST/server\${PYTHONPATH:+:\$PYTHONPATH}"
export CINEBRIDGE_DATA="\${CINEBRIDGE_DATA:-$TRIM_PKGVAR/data}"
exec "$venv/bin/python" -m cinebridge "\$@"
EOF
    chmod 755 "$venv/bin/cinebridge"
}

prepare_python_environment() {
    initialize_storage
    local python architecture wheels requirements venv bootstrap req_hash
    python="$(runtime_python)" || exit 1
    architecture="$(architecture_name)"
    wheels="$TRIM_APPDEST/wheels/$architecture"
    requirements="$TRIM_APPDEST/server/requirements-fnos.txt"
    venv="$TRIM_PKGVAR/venv"

    [ -f "$requirements" ] || package_fail "应用包缺少离线依赖清单，请重新下载完整安装包。"
    [ -d "$wheels" ] || package_fail "应用包缺少当前架构（$architecture）的离线依赖包。"
    "$python" -c 'import sys; assert sys.version_info[:2] == (3, 12)' \
        || package_fail "当前 python312 运行时版本不符合 Python 3.12 要求。"

    export PATH="/var/apps/python312/target/bin:$PATH"
    export PIP_NO_INDEX=1 PIP_DISABLE_PIP_VERSION_CHECK=1

    req_hash="$(sha256sum "$requirements" | awk '{print $1}')"
    if [ ! -x "$venv/bin/python" ] || [ ! -f "$TRIM_PKGVAR/run/requirements.sha256" ] || \
       [ "$(cat "$TRIM_PKGVAR/run/requirements.sha256" 2>/dev/null || true)" != "$req_hash" ]; then
        if [ ! -x "$venv/bin/python" ]; then
            "$python" -m venv --without-pip "$venv" \
                || package_fail "无法创建应用 Python 虚拟环境，请检查数据卷空间与权限。"
        fi
        bootstrap="$(find "$TRIM_APPDEST/bootstrap" -maxdepth 1 -name 'pip-*.whl' -type f -print -quit)"
        [ -n "$bootstrap" ] || package_fail "应用包缺少离线 pip 引导组件。"
        PYTHONPATH="$bootstrap" "$venv/bin/python" -m pip install \
            --no-index --disable-pip-version-check --only-binary=:all: \
            --find-links "$wheels" --requirement "$requirements" \
            >> "$TRIM_PKGVAR/logs/install.log" 2>&1 \
            || package_fail "离线依赖安装失败，详情请查看 $TRIM_PKGVAR/logs/install.log。"
        printf '%s\n' "$req_hash" > "$TRIM_PKGVAR/run/requirements.sha256"
    fi

    write_cli_wrapper
    CINEBRIDGE_DATA="$TRIM_PKGVAR/data" "$venv/bin/python" "$TRIM_APPDEST/server/fnos_server.py" --check-runtime \
        >> "$TRIM_PKGVAR/logs/install.log" 2>&1 \
        || package_fail "Cue 运行时依赖自检失败，详情请查看 $TRIM_PKGVAR/logs/install.log。"
    printf '%s\n' "${TRIM_APPVER:-2.1.1-1} $architecture" > "$TRIM_PKGVAR/run/installed-version"
}

prepare_application_storage() {
    initialize_storage
    local runner="$TRIM_APPDEST/server/fnos_server.py"
    local venv="$TRIM_PKGVAR/venv"
    [ -f "$runner" ] || package_fail "应用包缺少服务启动文件，请重新安装完整应用包。"
    CINEBRIDGE_DATA="$TRIM_PKGVAR/data" "$venv/bin/python" "$runner" --initialize \
        >> "$TRIM_PKGVAR/logs/install.log" 2>&1 \
        || package_fail "Cue 数据目录初始化失败，请检查数据目录权限。"
}

stop_package_service() {
    local python guard
    guard="$TRIM_APPDEST/bin/process_guard.py"
    if [ -f "$guard" ]; then
        python="$(runtime_python)" || exit 1
        "$python" "$guard" stop
    fi
}
