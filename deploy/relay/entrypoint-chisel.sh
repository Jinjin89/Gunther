#!/bin/sh
set -eu

phone_port=${PHONE_PORT-6100}
case "$phone_port" in
    ""|0*|*[!0-9]*)
        printf '%s\n' 'PHONE_PORT must be a decimal port from 1024 to 65535, excluding 8080' >&2
        exit 1
        ;;
esac
if [ "${#phone_port}" -gt 5 ] || [ "$phone_port" -lt 1024 ] ||
    [ "$phone_port" -gt 65535 ] || [ "$phone_port" -eq 8080 ]; then
    printf '%s\n' 'PHONE_PORT must be a decimal port from 1024 to 65535, excluding 8080' >&2
    exit 1
fi

token_file=/run/secrets/relay_token
if [ ! -f "$token_file" ] || [ ! -r "$token_file" ]; then
    printf '%s\n' 'The relay_token secret file is required' >&2
    exit 1
fi

umask 077
auth_file=$(mktemp /tmp/chisel-auth.XXXXXX)
trap 'rm -f "$auth_file"' 0

# Chisel's reverse ACL key contains the server-side listening address.
if ! jq -Rse --arg port "$phone_port" '
    sub("\\r?\\n$|\\r$"; "")
    | select(length >= 16 and length <= 512 and (test("[\\s[:cntrl:]]") | not))
    | {("gunther:" + .): ["^R:0\\.0\\.0\\.0:" + $port + "$"]}
' < "$token_file" > "$auth_file"; then
    printf '%s\n' 'The relay_token secret must contain 16 to 512 characters without whitespace or control characters' >&2
    exit 1
fi
mv -f "$auth_file" /tmp/auth.json
chown 65532:65532 /tmp /tmp/auth.json
trap - 0
unset RELAY_TOKEN AUTH
exec su-exec 65532:65532 chisel server --port 8080 --reverse --authfile /tmp/auth.json
