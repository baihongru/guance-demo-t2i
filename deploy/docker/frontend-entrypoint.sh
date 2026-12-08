#!/bin/sh
set -eu
: "${API_UPSTREAM:?API_UPSTREAM is required}"
case "$API_UPSTREAM" in *[!a-zA-Z0-9.:-]*|'') echo 'Invalid API_UPSTREAM' >&2; exit 1;; esac
envsubst '${API_UPSTREAM}' < /etc/nginx/t2i.conf.template > /tmp/nginx.conf
exec nginx -c /tmp/nginx.conf -g 'daemon off;'
