#!/bin/bash
set -euo pipefail

backend_port=8001
public_port=${PORT:-8080}
if [[ ! $public_port =~ ^[1-9][0-9]{0,4}$ ]] ||
    (( public_port < 1024 || public_port > 65535 || public_port == backend_port )); then
    printf 'PORT must be between 1024 and 65535 and must not match the backend port.\n' >&2
    exit 1
fi

runtime_dir=$(mktemp -d /tmp/portal.XXXXXXXXXX)
nginx_pid=
backend_pid=

cleanup() {
    trap '' TERM INT
    if [[ -n $nginx_pid ]]; then
        kill -QUIT "$nginx_pid" 2>/dev/null || true
        wait "$nginx_pid" 2>/dev/null || true
    fi
    if [[ -n $backend_pid ]]; then
        kill -TERM "$backend_pid" 2>/dev/null || true
        wait "$backend_pid" 2>/dev/null || true
    fi
    rm -rf -- "$runtime_dir"
}

trap cleanup EXIT
trap 'exit 0' TERM INT

python -m backend.container "$runtime_dir" "$public_port" "$backend_port"
nginx -t -q -p "$runtime_dir/" -c "$runtime_dir/nginx.conf"

uvicorn backend.main:get_asgi_app --factory --workers 1 --host 127.0.0.1 --port "$backend_port" \
    --proxy-headers --forwarded-allow-ips 127.0.0.1 --no-access-log --timeout-graceful-shutdown 15 &
backend_pid=$!
nginx -p "$runtime_dir/" -c "$runtime_dir/nginx.conf" -g 'daemon off;' &
nginx_pid=$!

wait -n "$nginx_pid" "$backend_pid"
exit 1