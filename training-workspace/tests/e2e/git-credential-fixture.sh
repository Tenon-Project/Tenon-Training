#!/bin/sh
set -eu

case "${1:-}" in
    get)
        username=${E2E_GITEA_USERNAME:-e2e-admin}
        case "$username" in
            ''|*"
"*)
                exit 1
                ;;
        esac
        printf 'username=%s\npassword=' "$username"
        tr -d '\r\n' < /run/secrets/gitea-token
        printf '\n\n'
        ;;
    store|erase)
        ;;
    *)
        exit 1
        ;;
esac
