#!/usr/bin/env bash
set -euo pipefail

if [[ $EUID -ne 0 ]]; then
    echo "请使用 sudo 运行此卸载脚本：sudo $0 [--purge]" >&2
    exit 1
fi

PURGE=0
if [[ "${1:-}" == "--purge" ]]; then
    PURGE=1
fi

echo "==> 停止并禁用 lgtv-auto.service"
systemctl disable --now lgtv-auto.service 2>/dev/null || true

echo "==> 移除服务与程序文件"
rm -f /etc/systemd/system/lgtv-auto.service
rm -f /usr/local/bin/lgtv-auto
rm -rf /usr/local/lib/lgtv-auto

if [[ $PURGE -eq 1 ]]; then
    echo "==> 删除配置文件 /etc/lgtv-auto.conf"
    rm -f /etc/lgtv-auto.conf
else
    echo "==> 已保留配置文件 /etc/lgtv-auto.conf（如需一并删除请加 --purge）"
fi

systemctl daemon-reload
echo "卸载完成。"
