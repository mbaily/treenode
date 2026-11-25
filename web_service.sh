#!/usr/bin/env bash
# Control the treenode web service (systemd unit treenode-web, installed by
# deploy/install.sh).   Usage: ./web_service.sh start|stop|restart|status|logs
set -euo pipefail
unit=treenode-web
cmd="${1:-status}"

if ! systemctl cat "$unit" >/dev/null 2>&1; then
    echo "The $unit service is not installed. Run: sudo deploy/install.sh" >&2
    exit 1
fi

show() {
    local state; state="$(systemctl is-active "$unit" || true)"
    echo "$unit: $state"
    if [[ "$state" == active ]]; then
        if command -v treenode-ctl >/dev/null 2>&1; then
            treenode-ctl list || true
        fi
    fi
}

case "$cmd" in
    start)   sudo systemctl start "$unit";   sleep 1; show ;;
    stop)    sudo systemctl stop "$unit";    show ;;
    restart) sudo systemctl restart "$unit"; sleep 1; show ;;
    status)  show ;;
    logs)    sudo journalctl -q -u "$unit" -n 50 --no-pager ;;
    *) echo "usage: $0 start|stop|restart|status|logs" >&2; exit 2 ;;
esac
