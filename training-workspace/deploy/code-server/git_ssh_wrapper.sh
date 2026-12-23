#!/bin/sh
set -eu

if [ "${SM_WORKSPACE_GIT_SSH_BROKER:-}" = "1" ]; then
    exec python3 /opt/tenon/bin/workspace-git-ssh-stream "$@"
fi

# code-server sanitizes LD_PRELOAD before it starts the VS Code extension
# host, while deliberately retaining the nss_wrapper paths prepared by the
# runtime entrypoint.  OpenSSH still needs the preload at exec time to resolve
# a portable Runtime UID (for example macOS 501) that is absent from the image
# passwd file.  Scope the preload to this child process only: the editor and
# its extension host stay free of injected shared libraries.
if [ -n "${NSS_WRAPPER_PASSWD:-}" ] && [ -n "${NSS_WRAPPER_GROUP:-}" ]; then
    export LD_PRELOAD=/usr/lib/libnss_wrapper.so
fi

exec /usr/bin/ssh \
    -i /run/secrets/workspace-git/id_ed25519 \
    -o IdentitiesOnly=yes \
    -o StrictHostKeyChecking=yes \
    -o UserKnownHostsFile=/run/secrets/workspace-git/known_hosts \
    -o 'ProxyCommand=/opt/tenon/bin/workspace-git-ssh-proxy %h %p' \
    "$@"
