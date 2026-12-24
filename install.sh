#!/usr/bin/env bash
set -euo pipefail

if [[ $EUID -ne 0 ]]; then
    echo "请使用 sudo 运行此安装脚本：sudo $0 [--force-conf] [--group <用户组>]" >&2
    exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
FORCE_CONF=0
CONF_GROUP="${SUDO_USER:-root}"

while [[ $# -gt 0 ]]; do
    case "$1" in
        --force-conf)
            FORCE_CONF=1
            shift
            ;;
        --group)
            CONF_GROUP="${2:?--group requires a group name}"
            shift 2
            ;;
        -h|--help)
            echo "用法: sudo $0 [--force-conf] [--group <用户组>]"
            echo "  --force-conf      强制覆盖已有的 /etc/lgtv-auto.conf"
            echo "  --group <group>   指定 /etc/lgtv-auto.conf 的可读用户组（默认为调用 sudo 的用户组，以便免 sudo 触发快捷键）"
            exit 0
            ;;
        *)
            echo "未知参数: $1" >&2
            exit 1
            ;;
    esac
done

# 若传入的是用户名而非组名，解析其主组
if getent passwd "$CONF_GROUP" >/dev/null 2>&1; then
    CONF_GROUP="$(id -gn "$CONF_GROUP")"
fi

echo "==> 安装脚本到 /usr/local/lib/lgtv-auto/lgtv_auto.py"
install -d -m 0755 /usr/local/lib/lgtv-auto
install -m 0755 "$SCRIPT_DIR/lgtv_auto.py" /usr/local/lib/lgtv-auto/lgtv_auto.py
ln -sfn /usr/local/lib/lgtv-auto/lgtv_auto.py /usr/local/bin/lgtv-auto

NEED_EDIT_CONF=0
if [[ ! -f /etc/lgtv-auto.conf || $FORCE_CONF -eq 1 ]]; then
    if [[ -f "$SCRIPT_DIR/lgtv-auto.conf" ]]; then
        echo "==> 安装本地配置文件到 /etc/lgtv-auto.conf (权限 640, root:$CONF_GROUP)"
        install -m 0640 -o root -g "$CONF_GROUP" "$SCRIPT_DIR/lgtv-auto.conf" /etc/lgtv-auto.conf
    else
        echo "==> 未发现本地 lgtv-auto.conf，从模板生成 /etc/lgtv-auto.conf (权限 640, root:$CONF_GROUP)"
        install -m 0640 -o root -g "$CONF_GROUP" "$SCRIPT_DIR/lgtv-auto.conf.example" /etc/lgtv-auto.conf
        NEED_EDIT_CONF=1
    fi
else
    echo "==> 保留已有配置文件 /etc/lgtv-auto.conf，并同步权限为 640 (root:$CONF_GROUP)"
    chown "root:$CONF_GROUP" /etc/lgtv-auto.conf
    chmod 0640 /etc/lgtv-auto.conf
fi

echo "==> 安装 systemd 服务 /etc/systemd/system/lgtv-auto.service"
install -m 0644 "$SCRIPT_DIR/lgtv-auto.service" /etc/systemd/system/lgtv-auto.service
systemctl daemon-reload

if [[ $NEED_EDIT_CONF -eq 1 ]]; then
    systemctl enable lgtv-auto.service
    echo ""
    echo "安装完成（已启用但暂未启动，因配置文件仍为模板占位值）："
    echo "  1. 编辑配置：sudo \$EDITOR /etc/lgtv-auto.conf"
    echo "  2. 启动服务：sudo systemctl start lgtv-auto.service"
    echo "  3. 验证状态：lgtv-auto status"
else
    echo "==> 启用并启动 lgtv-auto.service"
    systemctl enable --now lgtv-auto.service
    echo ""
    echo "安装完成！当前用户可直接免 sudo 使用以下命令与绑定快捷键："
    echo "  lgtv-auto status"
    echo "  lgtv-auto toggle-input"
    echo "  lgtv-auto safe-off --dry-run"
    echo "  journalctl -u lgtv-auto.service -n 30 --no-pager"
fi
