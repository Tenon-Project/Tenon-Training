ARG CODE_SERVER_BASE_IMAGE=ghcr.io/coder/code-server:4.150.0@sha256:7d9dc40e24bc3629179e3faf6902b3878b2947897e1c0ffa57e4f9b4fe201ceb
ARG CODE_SERVER_RUNTIME_BASE_IMAGE=cgr.dev/chainguard/wolfi-base@sha256:2784fca8e78c1f0625487a63bc01b0c86c5fe66c1f3f67ed6bbed48aa6f16200
ARG CODE_SERVER_RUNTIME_FLAVOR=wolfi
ARG CODE_SERVER_UBUNTU_BASE_IMAGE=ubuntu:24.04@sha256:541f4bc68ba6724c7bbf055e3f8e9fd1be134f690a5521a22e7904249ed82f09
ARG CODE_SERVER_UBUNTU_PYTHON_IMAGE=python:3.13.18-slim-bookworm@sha256:e7eb637a371cde6969075753238611dfda78dc9eeea4b5790708ebf4f1addee7
ARG CODE_SERVER_ZH_HANS_VERSION=1.148.2026121910
ARG CODE_SERVER_ZH_HANS_SHA256=0b75ffd83c72e0a0c4e5d9eea624c0dcdbc07b5c53c975de034e80ecaa125ffd
# Node release-team PGP-verified SHASUMS256 (v24.24.0 security release).
ARG CODE_SERVER_NODE_VERSION=24.24.0
ARG CODE_SERVER_NODE_X64_SHA256=e18f625c59096773a08eabc889e41a9b44a265478ca3ad36441b66f8216dde17
ARG CODE_SERVER_NODE_ARM64_SHA256=1d72b6c0f94bed300f455af7a57c373b1b899cf6768c51176b336a200db5de31
# Other architectures require an independently verified native archive.
ARG CODE_SERVER_NODE_ARCHIVE_URL
ARG CODE_SERVER_NODE_ARCHIVE_SHA256
ARG CODE_SERVER_NODE_ARCHIVE_MEMBER
ARG TENON_OFFLINE_DEPENDENCIES=0
ARG TENON_OFFLINE_APKINDEX_SHA256

FROM scratch AS tenon-offline-input

FROM ${CODE_SERVER_BASE_IMAGE} AS code-server-upstream

USER root

ARG CODE_SERVER_ZH_HANS_VERSION
ARG CODE_SERVER_ZH_HANS_SHA256
ARG CODE_SERVER_NODE_VERSION
ARG CODE_SERVER_NODE_X64_SHA256
ARG CODE_SERVER_NODE_ARM64_SHA256
ARG CODE_SERVER_NODE_ARCHIVE_URL
ARG CODE_SERVER_NODE_ARCHIVE_SHA256
ARG CODE_SERVER_NODE_ARCHIVE_MEMBER

RUN set -eu; for source in /etc/apt/sources.list /etc/apt/sources.list.d/*.sources /etc/apt/sources.list.d/*.list; do \
      if [ -f "$source" ]; then sed -i 's|http://deb.debian.org|https://deb.debian.org|g' "$source"; fi; \
    done; apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        ca-certificates \
        curl \
        git \
        git-lfs \
        gzip \
        openssl \
        openssh-client \
        python3 \
        unzip \
        xz-utils \
        tar \
        libnss-wrapper=1.1.16-1 \
    && SUDO_FORCE_REMOVE=yes apt-get purge -y sudo \
    && install -d -m 0755 /opt/tenon/etc \
    && dpkg-query -W -f='${Package}\t${Version}\n' libnss-wrapper tar > /opt/tenon/etc/build-debian-artifacts.txt \
    && sha256sum /usr/lib/*/libnss_wrapper.so /usr/bin/tar >> /opt/tenon/etc/build-debian-artifacts.txt \
    && git lfs install --system \
    && rm -f /usr/bin/fixuid /usr/local/bin/fixuid /etc/sudoers.d/nopasswd \
    && find / -xdev \( -perm -4000 -o -perm -2000 \) -type f -exec chmod a-s {} + \
    && test -z "$(find / -xdev \( -perm -4000 -o -perm -2000 \) -type f -print -quit)" \
    && rm -rf /var/lib/apt/lists/*

ARG TENON_OFFLINE_DEPENDENCIES

# Replace the bundled Node 24.22.3 with the PGP-checksum-pinned security release.
RUN --mount=type=bind,from=tenon-offline-input,target=/opt/tenon-offline,readonly set -eu; \
    case "$(uname -m)" in \
        x86_64) node_arch=x64; node_sha="$CODE_SERVER_NODE_X64_SHA256" ;; \
        aarch64) node_arch=arm64; node_sha="$CODE_SERVER_NODE_ARM64_SHA256" ;; \
        *) node_arch=; node_sha="${CODE_SERVER_NODE_ARCHIVE_SHA256:-}" ;; \
    esac; \
    if [ -n "$node_arch" ]; then \
        node_url="https://nodejs.org/dist/v${CODE_SERVER_NODE_VERSION}/node-v${CODE_SERVER_NODE_VERSION}-linux-${node_arch}.tar.xz"; \
        node_member="node-v${CODE_SERVER_NODE_VERSION}-linux-${node_arch}/bin/node"; \
    else \
        node_url="${CODE_SERVER_NODE_ARCHIVE_URL:-}"; node_member="${CODE_SERVER_NODE_ARCHIVE_MEMBER:-}"; \
        test -n "$node_url" && test -n "$node_member"; \
    fi; \
    printf '%s\n' "$node_url" | grep -Eq '^https://'; \
    printf '%s\n' "$node_sha" | grep -Eq '^[a-f0-9]{64}$'; \
    case "$TENON_OFFLINE_DEPENDENCIES" in \
        0) curl -fsSL "$node_url" -o /tmp/tenon-node.tar.xz ;; \
        1) test -n "$node_arch"; \
           cp "/opt/tenon-offline/node/node-v${CODE_SERVER_NODE_VERSION}-linux-${node_arch}.tar.xz" /tmp/tenon-node.tar.xz ;; \
        *) exit 78 ;; \
    esac; \
    echo "$node_sha  /tmp/tenon-node.tar.xz" | sha256sum -c -; \
    tar -xJOf /tmp/tenon-node.tar.xz "$node_member" > /tmp/tenon-node; \
    chmod 0555 /tmp/tenon-node; \
    /tmp/tenon-node -e 'if(process.version!=="v"+process.argv[1]||process.versions.modules!=="137")process.exit(1)' "$CODE_SERVER_NODE_VERSION"; \
    mv /tmp/tenon-node /usr/lib/code-server/lib/node; \
    rm /tmp/tenon-node.tar.xz

# code-server 4.150.0 hard-codes a 10-second parent/child handshake.  A cold
# multi-tenant Runtime can legitimately exceed that while loading the pinned
# VS Code bundle.  Refuse to patch an unexpected upstream file, then widen only
# this internal startup handshake; HTTP readiness remains independently bounded.
RUN wrapper=/usr/lib/code-server/out/node/wrapper.js \
    && grep -Fqx 'const timeoutInterval = 10000; // 10s, matches VS Code'\''s timeouts.' "$wrapper" \
    && sed -i 's/^const timeoutInterval = 10000; \/\/ 10s, matches VS Code'\''s timeouts\.$/const timeoutInterval = 60000; \/\/ Tenon cold-start budget./' "$wrapper" \
    && grep -Fqx 'const timeoutInterval = 60000; // Tenon cold-start budget.' "$wrapper"

# VS Code server supports these flags, but code-server 4.150.0 omits them from
# the outer allowlist.  Add only the exact pass-throughs needed to prevent a
# user-controlled login shell from replacing Runtime identity and to disable
# the bundled hosted-AI client in this isolated training runtime.
RUN cli=/usr/lib/code-server/out/node/cli.js \
    && test "$(grep -Fxc '    "disable-workspace-trust": {' "$cli")" -eq 1 \
    && sed -i '/^    "disable-workspace-trust": {$/i\    "disable-extension": { type: "string[]", description: "Disable a built-in extension." },' "$cli" \
    && sed -i '/^    "disable-workspace-trust": {$/i\    "force-disable-user-env": { type: "boolean", description: "Skip user shell environment resolution." },' "$cli" \
    && grep -Fqx '    "disable-extension": { type: "string[]", description: "Disable a built-in extension." },' "$cli" \
    && grep -Fqx '    "force-disable-user-env": { type: "boolean", description: "Skip user shell environment resolution." },' "$cli"

RUN --mount=type=bind,from=tenon-offline-input,target=/opt/tenon-offline,readonly mkdir -p /patches \
    && case "$TENON_OFFLINE_DEPENDENCIES" in \
        0) curl -fsSL https://registry.npmjs.org/tar/-/tar-8.0.2.tgz -o /patches/tar-8.0.2.tgz \
        && curl -fsSL https://registry.npmjs.org/undici/-/undici-7.30.1.tgz -o /patches/undici-7.30.1.tgz \
        && curl -fsSL https://registry.npmjs.org/ws/-/ws-8.23.0.tgz -o /patches/ws-8.23.0.tgz \
        && curl -fsSL https://registry.npmjs.org/zod/-/zod-4.6.6.tgz -o /patches/zod-4.6.6.tgz ;; \
        1) cp /opt/tenon-offline/npm/tar-8.0.2.tgz \
              /opt/tenon-offline/npm/undici-7.30.1.tgz \
              /opt/tenon-offline/npm/ws-8.23.0.tgz \
              /opt/tenon-offline/npm/zod-4.6.6.tgz /patches/ ;; \
        *) exit 78 ;; \
    esac \
    && /usr/lib/code-server/lib/node -e 'const fs=require("node:fs"),crypto=require("node:crypto"); const expected={"tar-8.0.2.tgz":"1keL/dBVXwzliTinVjILeV/qZ2K3NNVFpg4JM1h3REOUJFamSLZmzVbCJXS6mF91//NwSaCbQ0gqmNwzE+ExCA==","undici-7.30.1.tgz":"03KrMbjIFDWQR5RNPrSw3bd1r12JpyFQl9/yxjUbJtqkjmllqC5lFjZh6ujeuJCKr8EOQvRW872Oy/az+nLYxg==","ws-8.23.0.tgz":"wCkmX8QMOrKjgO8HW2WyDbTSGeqkocxgDzS9iR79rEAexty6/2qzilx3Ag8Tqf9ykop3irLKle0MtVn5qjVnoQ==","zod-4.6.6.tgz":"4UmzQUF5fxvfcYHlbjBmejU+w+hbDnWFx4aS8kBx7nPBHcO2SqPbpAG8snbdg+Xse4pRefR98hgjFgIMCI/UhA=="}; for(const [name,sha] of Object.entries(expected)){if(crypto.createHash("sha512").update(fs.readFileSync("/patches/"+name)).digest("base64")!==sha)throw new Error("npm integrity mismatch: "+name)}' \
    && mv /patches /tmp/node-patches

# Replace only the installed vulnerable packages that remain in Code 1.150.
# The archives were verified against the exact npm registry SHA-512 integrity.
# The nested sandbox runtime resolves the patched parent zod; the final stage
# exercises its real schema alongside tar, HTTP, WS and native module loading.
RUN set -eu; \
    rm -rf /usr/lib/code-server/lib/vscode/extensions/npm; \
    root=/usr/lib/code-server/lib/vscode/node_modules; \
    replace_module() { \
        pkg="$1"; version="$2"; \
        test -f "$root/$pkg/package.json"; \
        rm -rf "$root/$pkg"; mkdir -p "$root/$pkg"; \
        tar -xzf "/tmp/node-patches/$pkg-$version.tgz" -C "$root/$pkg" --strip-components=1; \
        /usr/lib/code-server/lib/node -e 'if(require(process.argv[1]).version!==process.argv[2])process.exit(1)' "$root/$pkg/package.json" "$version"; \
    }; \
    replace_module tar 8.0.2; \
    replace_module undici 7.30.1; \
    replace_module ws 8.23.0; \
    replace_module zod 4.6.6; \
    test -f "$root/@vscode/sandbox-runtime/node_modules/zod/package.json"; \
    rm -rf "$root/@vscode/sandbox-runtime/node_modules/zod" /tmp/node-patches

# Install the Microsoft language pack with declared VS Code 1.150-compatible
# engine range (latest official 1.148 pack at this release).  Keep the artifact and digest in the image build contract so a
# registry or network response cannot silently replace the UI language code.
RUN --mount=type=bind,from=tenon-offline-input,target=/opt/tenon-offline,readonly language_pack=/tmp/vscode-language-pack-zh-hans.vsix \
    && case "$TENON_OFFLINE_DEPENDENCIES" in \
        0) curl --compressed -fsSL \
            "https://marketplace.visualstudio.com/_apis/public/gallery/publishers/MS-CEINTL/vsextensions/vscode-language-pack-zh-hans/${CODE_SERVER_ZH_HANS_VERSION}/vspackage" \
            -o "$language_pack" ;; \
        1) cp "/opt/tenon-offline/vsix/vscode-language-pack-zh-hans-${CODE_SERVER_ZH_HANS_VERSION}.vsix" "$language_pack" ;; \
        *) exit 78 ;; \
    esac \
    && echo "${CODE_SERVER_ZH_HANS_SHA256}  $language_pack" | sha256sum -c - \
    && code-server --install-extension "$language_pack" --force \
        --extensions-dir /usr/lib/code-server/lib/vscode/extensions \
    && test -f "/usr/lib/code-server/lib/vscode/extensions/ms-ceintl.vscode-language-pack-zh-hans-${CODE_SERVER_ZH_HANS_VERSION}/package.json" \
    && /usr/lib/code-server/lib/node -e 'const p=require(process.argv[1]);if(p.version!==process.argv[2]||p.publisher.toLowerCase()!=="ms-ceintl")process.exit(1)' "/usr/lib/code-server/lib/vscode/extensions/ms-ceintl.vscode-language-pack-zh-hans-${CODE_SERVER_ZH_HANS_VERSION}/package.json" "$CODE_SERVER_ZH_HANS_VERSION" \
    && install -d -m 0755 /opt/tenon/etc \
    && printf '%s\n' "$CODE_SERVER_ZH_HANS_VERSION" > /opt/tenon/etc/zh-hans-version \
    && chmod 0444 /opt/tenon/etc/zh-hans-version \
    && rm -f "$language_pack"

COPY src/plugins/training/training-workspace/deploy/code-server/entrypoint.sh /opt/tenon/bin/code-server-entrypoint
COPY src/plugins/training/training-workspace/deploy/code-server/workspace_disconnect_overlay.js /opt/tenon/bin/workspace-disconnect-overlay.js
COPY src/plugins/training/training-workspace/deploy/code-server/configure_language_models.py /opt/tenon/bin/workspace-configure-language-models
COPY src/plugins/training/training-workspace/deploy/code-server/configure_language_pack.py /opt/tenon/bin/workspace-configure-language-pack
COPY src/plugins/training/training-workspace/deploy/code-server/install_managed_extensions.py /opt/tenon/bin/workspace-install-managed-extensions
COPY src/plugins/training/training-workspace/deploy/code-server/git_bootstrap.py /opt/tenon/bin/workspace-git-bootstrap
COPY src/plugins/training/training-workspace/deploy/code-server/git_ssh_proxy.py /opt/tenon/bin/workspace-git-ssh-proxy
COPY src/plugins/training/training-workspace/deploy/code-server/git_ssh_wrapper.sh /opt/tenon/bin/workspace-git-ssh
COPY src/plugins/training/training-workspace/deploy/code-server/git_ssh_stream.py /opt/tenon/bin/workspace-git-ssh-stream
COPY src/plugins/training/training-workspace/python/workspace_git_ssh.py /opt/tenon/bin/workspace_git_ssh.py
COPY src/plugins/training/training-workspace/deploy/code-server/git_https_credential.py /opt/tenon/bin/workspace-git-https-credential
COPY src/plugins/training/training-workspace/backend/services/git_http_protocol.py /opt/tenon/bin/git_http_protocol.py
COPY src/plugins/training/training-workspace/python/workspace_runtime_agent/egress_proxy.py /opt/tenon/bin/workspace-egress-proxy
COPY src/plugins/training/training-workspace/python/workspace_inference_broker /opt/tenon/python/workspace_inference_broker
COPY src/plugins/training/training-workspace/extension /opt/tenon/extension

RUN python3 /opt/tenon/extension/build_vsix.py \
        /opt/tenon/extension \
        /opt/tenon/extensions/tenon-workspace-control-0.2.0.vsix \
    && sha256sum /opt/tenon/extensions/tenon-workspace-control-0.2.0.vsix \
        > /opt/tenon/extensions/tenon-workspace-control-0.2.0.vsix.sha256 \
    && cd /opt/tenon/extension \
        && sha256sum package.json dist/extension.js dist/trainingConsole.js dist/trainingSubmissionAttempt.js dist/trainingSse.js \
            package.nls.json package.nls.zh-cn.json package.nls.zh-hans.json \
            l10n/bundle.l10n.json l10n/bundle.l10n.zh-cn.json l10n/bundle.l10n.zh-hans.json \
            media/workspace-control.svg media/training-console.js media/training-console.css \
            media/training-log-terminal.js media/training-log-terminal.css \
            media/vendor/xterm-5.5.0.js media/vendor/xterm-5.5.0.css media/vendor/xterm-5.5.0.LICENSE.txt \
            media/vendor/xterm-addon-fit-0.10.0.js media/vendor/xterm-addon-fit-0.10.0.LICENSE.txt media/vendor/manifest.json \
        > /opt/tenon/extensions/tenon-workspace-control.builtin.sha256

# The control extension owns the enterprise broker integration.  It must not
# be copied into the workspace-persistent, user-writable extension directory.
RUN install -d -m 0555 /usr/lib/code-server/lib/vscode/extensions/tenon-workspace-control/dist \
        /usr/lib/code-server/lib/vscode/extensions/tenon-workspace-control/l10n \
        /usr/lib/code-server/lib/vscode/extensions/tenon-workspace-control/media \
        /usr/lib/code-server/lib/vscode/extensions/tenon-workspace-control/media/vendor \
    && install -m 0444 /opt/tenon/extension/package.json \
        /usr/lib/code-server/lib/vscode/extensions/tenon-workspace-control/package.json \
    && install -m 0444 /opt/tenon/extension/package.nls.json \
        /opt/tenon/extension/package.nls.zh-cn.json \
        /opt/tenon/extension/package.nls.zh-hans.json \
        /usr/lib/code-server/lib/vscode/extensions/tenon-workspace-control/ \
    && install -m 0444 /opt/tenon/extension/dist/extension.js \
        /usr/lib/code-server/lib/vscode/extensions/tenon-workspace-control/dist/extension.js \
    && install -m 0444 /opt/tenon/extension/dist/trainingConsole.js \
        /usr/lib/code-server/lib/vscode/extensions/tenon-workspace-control/dist/trainingConsole.js \
    && install -m 0444 /opt/tenon/extension/dist/trainingSubmissionAttempt.js \
        /usr/lib/code-server/lib/vscode/extensions/tenon-workspace-control/dist/trainingSubmissionAttempt.js \
    && install -m 0444 /opt/tenon/extension/dist/trainingSse.js \
        /usr/lib/code-server/lib/vscode/extensions/tenon-workspace-control/dist/trainingSse.js \
    && install -m 0444 /opt/tenon/extension/l10n/bundle.l10n.json \
        /usr/lib/code-server/lib/vscode/extensions/tenon-workspace-control/l10n/bundle.l10n.json \
    && install -m 0444 /opt/tenon/extension/l10n/bundle.l10n.zh-cn.json \
        /usr/lib/code-server/lib/vscode/extensions/tenon-workspace-control/l10n/bundle.l10n.zh-cn.json \
    && install -m 0444 /opt/tenon/extension/l10n/bundle.l10n.zh-hans.json \
        /usr/lib/code-server/lib/vscode/extensions/tenon-workspace-control/l10n/bundle.l10n.zh-hans.json \
    && install -m 0444 /opt/tenon/extension/media/workspace-control.svg \
        /opt/tenon/extension/media/training-console.js /opt/tenon/extension/media/training-console.css \
        /opt/tenon/extension/media/training-log-terminal.js /opt/tenon/extension/media/training-log-terminal.css \
        /usr/lib/code-server/lib/vscode/extensions/tenon-workspace-control/media/ \
    && install -m 0444 /opt/tenon/extension/media/vendor/xterm-5.5.0.js \
        /opt/tenon/extension/media/vendor/xterm-5.5.0.css /opt/tenon/extension/media/vendor/xterm-5.5.0.LICENSE.txt \
        /opt/tenon/extension/media/vendor/xterm-addon-fit-0.10.0.js /opt/tenon/extension/media/vendor/xterm-addon-fit-0.10.0.LICENSE.txt \
        /opt/tenon/extension/media/vendor/manifest.json /usr/lib/code-server/lib/vscode/extensions/tenon-workspace-control/media/vendor/

RUN chmod 0555 \
        /opt/tenon/bin/code-server-entrypoint \
        /opt/tenon/bin/workspace-configure-language-models \
        /opt/tenon/bin/workspace-configure-language-pack \
        /opt/tenon/bin/workspace-install-managed-extensions \
        /opt/tenon/bin/workspace-git-ssh-proxy \
        /opt/tenon/bin/workspace-git-https-credential \
        /opt/tenon/bin/workspace-git-ssh \
    && git config --system credential.interactive false
RUN chmod 0555 /opt/tenon/bin/workspace-egress-proxy

FROM ${CODE_SERVER_RUNTIME_BASE_IMAGE} AS runtime-wolfi

USER root
ARG TENON_OFFLINE_DEPENDENCIES
ARG TENON_OFFLINE_APKINDEX_SHA256
COPY src/plugins/training/training-workspace/deploy/code-server/harden_pip_wheel.py /opt/tenon/bin/harden-pip-wheel.py

# Lock the tested Wolfi ABI/dependency set. The glibc 2.44 base is required
# for the current Python build, and its vendor advisory backport is in r39.
RUN --mount=type=bind,from=tenon-offline-input,target=/opt/tenon-offline,readonly set -eu; \
    set --; \
    case "$TENON_OFFLINE_DEPENDENCIES" in \
        0) ;; \
        1) test "$(uname -m)" = x86_64; \
           printf '%s\n' "$TENON_OFFLINE_APKINDEX_SHA256" | grep -Eq '^[a-f0-9]{64}$'; \
           echo "$TENON_OFFLINE_APKINDEX_SHA256  /opt/tenon-offline/wolfi/x86_64/APKINDEX.tar.gz" | sha256sum -c -; \
           printf '%s\n' /opt/tenon-offline/wolfi > /tmp/tenon-offline-apk-repositories; \
           set -- --no-network --repositories-file /tmp/tenon-offline-apk-repositories ;; \
        *) exit 78 ;; \
    esac; \
    apk add --no-cache "$@" \
        bash=5.3-r15 \
        ca-certificates=20261118-r0 \
        curl=8.24.0-r0 \
        git=2.56.1-r4 \
        git-lfs=3.8.1-r5 \
        gzip=1.15-r3 \
        openssl-4.0=4.0.4-r6 \
        openssh-client=10.6_p2-r0 \
        python-3.13=3.13.18_git20261215-r0 \
        libstdc++=16.2.0-r5 \
        libacl1=2.4.0-r6 \
        libselinux=3.12.1-r0 \
        libpcre2-8-0=10.50-r0 \
        procps=4.0.8-r0 \
        libproc-2-0=4.0.8-r0 \
    && /usr/bin/ps -ax -o pid=,ppid=,pcpu=,pmem=,command= >/tmp/tenon-ps-smoke \
    && test -s /tmp/tenon-ps-smoke \
    && rm -f /tmp/tenon-ps-smoke /tmp/tenon-offline-apk-repositories \
    && python3 -c "import math, asyncio, socket, tempfile, random, urllib.request, ssl; print('python runtime OK', ssl.OPENSSL_VERSION)" \
    # Python APK already contains its vendor-pinned pure-Python ensurepip wheel.
    # Offline bootstrap avoids introducing any additional package source.
    && echo 'e51d2d930ea22da4b19fec2595e08071b4af3d8527b3bec35810e7ada1a4b095  /usr/share/python-wheels/pip-26.3.1-py3-none-any.whl' | sha256sum -c - \
    && python3 /opt/tenon/bin/harden-pip-wheel.py /usr/share/python-wheels/pip-26.3.1-py3-none-any.whl /usr/share/python-wheels/pip-26.3.1-py3-none-any.whl \
    && python3 -m ensurepip --default-pip \
    && pip --version && pip3 --version && python3 -m pip --version \
    && addgroup -g 1000 coder \
    && adduser -D -u 1000 -G coder -h /home/coder coder \
    # Wolfi reserves 65532 for its non-root runtime identity.  The broker is
    # selected by numeric UID/GID in the runtime plan, so do not create a
    # duplicate account when that identity already exists in the base image.
    && if ! awk -F: '$3 == 65532 { found=1 } END { exit !found }' /etc/passwd; then \
        broker_group="$(awk -F: '$3 == 65532 { print $1; exit }' /etc/group)"; \
        test -n "$broker_group"; \
        adduser -D -u 65532 -G "$broker_group" -h /nonexistent -s /sbin/nologin workspace-broker; \
    fi \
    && git lfs install --system

# Ubuntu uses its own signed native GNU tar; only Wolfi needs this tool from
# the reviewed code-server upstream stage.
COPY --from=code-server-upstream /usr/bin/tar /opt/tenon/bin/gnu-tar
RUN rm -f /usr/bin/tar \
    && cp /opt/tenon/bin/gnu-tar /usr/bin/tar \
    && chmod 0555 /usr/bin/tar \
    && rm /opt/tenon/bin/gnu-tar \
    && tar --version | head -1

COPY --from=code-server-upstream /usr/lib/*/libnss_wrapper.so /usr/lib/libnss_wrapper.so

# Ubuntu is opt-in until native architecture, migration, full scan, and real
# IDE preview acceptance. Python 3.13 is an independently pinned CPython prefix
# (built on an older glibc); never copy Debian/Wolfi OS libraries.
FROM ${CODE_SERVER_UBUNTU_PYTHON_IMAGE} AS ubuntu-python
FROM ${CODE_SERVER_RUNTIME_BASE_IMAGE} AS ubuntu-git-lfs
USER root
# Ubuntu noble has git-lfs 3.4.1, affected by CVEs fixed in 3.8.1. Preserve
# the reviewed static Go 3.8.1-r5 release from the signed package repository.
RUN set -eu; apk add --no-cache git-lfs=3.8.1-r5; \
    case "$(uname -m)" in \
        x86_64) digest=ffa584305704b11cfdc4c7a6c6d2336ad528409fcdc604d835d97d1e1b28741f ;; \
        aarch64) digest=8d3b6e1a9abac904fb643cc363b46e03e7c1bac6af0f649e057f06e822d76bd2 ;; \
        *) exit 78 ;; \
    esac; \
    echo "$digest  /usr/bin/git-lfs" | sha256sum -c -; \
    git-lfs version | grep -F 'git-lfs/3.8.1 '; \
    sha256sum /usr/bin/git-lfs >/git-lfs.sha256

FROM ${CODE_SERVER_UBUNTU_BASE_IMAGE} AS runtime-ubuntu
USER root
ARG TENON_OFFLINE_DEPENDENCIES
ARG CODE_SERVER_UBUNTU_BASE_IMAGE
ARG CODE_SERVER_UBUNTU_PYTHON_IMAGE
COPY --from=ubuntu-python /etc/ssl/certs/ca-certificates.crt /etc/ssl/certs/ca-certificates.crt
RUN set -eu; \
    if [ "$TENON_OFFLINE_DEPENDENCIES" != 0 ]; then \
        echo "Ubuntu offline build requires an independently approved signed APT repository" >&2; exit 78; \
    fi; \
    case "$(uname -m)" in x86_64|aarch64) ;; *) exit 78 ;; esac; \
    . /etc/os-release; test "$ID" = ubuntu; test "$VERSION_ID" = 24.04; \
    for source in /etc/apt/sources.list /etc/apt/sources.list.d/*.sources /etc/apt/sources.list.d/*.list; do \
        if [ -f "$source" ]; then sed -i 's|http://archive.ubuntu.com|https://archive.ubuntu.com|g;s|http://security.ubuntu.com|https://security.ubuntu.com|g;s|http://ports.ubuntu.com|https://ports.ubuntu.com|g' "$source"; fi; \
    done; \
    apt-get update; \
    DEBIAN_FRONTEND=noninteractive apt-get upgrade -y --no-install-recommends; \
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        ca-certificates bash curl git gzip openssl openssh-client libstdc++6 procps tar libnss-wrapper \
        libbz2-1.0 libcrypt1 libdb5.3t64 libffi8 libgdbm6t64 libgdbm-compat4t64 \
        liblzma5 libncursesw6 libreadline8t64 libsqlite3-0 libssl3t64 libtinfo6 libuuid1 zlib1g \
        libtk8.6 libtcl8.6 libgl1 libglib2.0-0t64; \
    rm -rf /var/lib/apt/lists/*; \
    /usr/bin/ps -ax -o pid=,ppid=,pcpu=,pmem=,command= >/tmp/tenon-ps-smoke; \
    test -s /tmp/tenon-ps-smoke; rm /tmp/tenon-ps-smoke; \
    install -d -m 0755 /opt/tenon/etc; \
    dpkg-query -W -f='${Package}=${Version}\n' >/opt/tenon/etc/ubuntu-runtime-packages.txt; \
    printf '%s\n%s\n' "$CODE_SERVER_UBUNTU_BASE_IMAGE" "$CODE_SERVER_UBUNTU_PYTHON_IMAGE" >/opt/tenon/etc/ubuntu-runtime-sources.txt; \
    wrapper="$(find /usr/lib -type f -name libnss_wrapper.so -print)"; \
    test -n "$wrapper"; install -m 0555 "$wrapper" /usr/lib/libnss_wrapper.so
COPY --from=ubuntu-python /usr/local /usr/local
COPY --from=ubuntu-git-lfs /usr/bin/git-lfs /usr/local/bin/git-lfs
COPY --from=ubuntu-git-lfs /git-lfs.sha256 /opt/tenon/etc/git-lfs-upstream.sha256
COPY src/plugins/training/training-workspace/deploy/code-server/harden_pip_wheel.py /opt/tenon/bin/harden-pip-wheel.py
RUN set -eu; \
    ldconfig; \
    # Preserve legacy virtualenv interpreter paths without replacing an OS
    # package-owned Python. The isolated /usr/local CPython always wins PATH.
    test ! -e /usr/bin/python3.13; ln -s /usr/local/bin/python3.13 /usr/bin/python3.13; \
    if [ ! -e /usr/bin/python3 ]; then ln -s /usr/local/bin/python3.13 /usr/bin/python3; fi; \
    python3 -c 'import sys; assert sys.version_info[:3] == (3,13,18) and sys.base_prefix == "/usr/local"'; \
    python3 -c "import math, asyncio, socket, tempfile, random, urllib.request, ssl, bz2, lzma, sqlite3, ctypes, zlib, readline, curses, dbm.gnu, dbm.ndbm, uuid, tkinter; print('Python runtime OK', ssl.OPENSSL_VERSION)"; \
    find /usr/local/lib/python3.13/lib-dynload -name '*.so' -exec ldd {} \; >/tmp/python-ldd; \
    if grep -F 'not found' /tmp/python-ldd; then exit 78; fi; rm /tmp/python-ldd; \
    expected="$(cut -d ' ' -f 1 /opt/tenon/etc/git-lfs-upstream.sha256)"; \
    echo "$expected  /usr/local/bin/git-lfs" | sha256sum -c -; \
    ldd /usr/local/bin/git-lfs 2>&1 | grep -Eq 'not a dynamic executable|statically linked'; \
    git-lfs version | grep -F 'git-lfs/3.8.1 '; \
    curl -fsSL https://files.pythonhosted.org/packages/81/58/267b69da183283de67d6f1567dca30b7725f556a5a96451a096e426097e4/pip-26.3.1-py3-none-any.whl -o /tmp/pip-26.3.1-py3-none-any.whl; \
    echo '5a08f47025d7d2502ca1434017098ba9ad26ab253cbfde8065aa4accc0d22afb  /tmp/pip-26.3.1-py3-none-any.whl' | sha256sum -c -; \
    python3 /opt/tenon/bin/harden-pip-wheel.py /tmp/pip-26.3.1-py3-none-any.whl /tmp/pip-26.3.1-py3-none-any.whl; \
    python3 -m pip install --no-index --no-deps --no-cache-dir --force-reinstall /tmp/pip-26.3.1-py3-none-any.whl; \
    ensure=/usr/local/lib/python3.13/ensurepip; \
    test "$(find "$ensure/_bundled" -maxdepth 1 -type f -name 'pip-*.whl' | wc -l)" -eq 1; \
    grep -Eq '^_PIP_VERSION = "[0-9]+\.[0-9]+\.[0-9]+"$' "$ensure/__init__.py"; \
    rm "$ensure"/_bundled/pip-*.whl; \
    install -m 0444 /tmp/pip-26.3.1-py3-none-any.whl "$ensure/_bundled/pip-26.3.1-py3-none-any.whl"; \
    sed -i 's/^_PIP_VERSION = .*/_PIP_VERSION = "26.3.1"/' "$ensure/__init__.py"; \
    rm -rf "$ensure/__pycache__"; rm /tmp/pip-26.3.1-py3-none-any.whl; \
    python3 -m venv /tmp/tenon-venv-probe; \
    _PIP_USE_IMPORTLIB_METADATA=0 /tmp/tenon-venv-probe/bin/pip list; \
    test ! -d /tmp/tenon-venv-probe/lib/python3.13/site-packages/pip/_vendor/pkg_resources; \
    test ! -d /usr/local/lib/python3.13/site-packages/pip/_vendor/pkg_resources; rm -rf /tmp/tenon-venv-probe; \
    if getent passwd 1000 >/dev/null; then \
        test "$(getent passwd 1000 | cut -d: -f1)" = ubuntu; \
        test "$(getent group 1000 | cut -d: -f1)" = ubuntu; \
        groupmod -n coder ubuntu; usermod -l coder -d /home/coder -m ubuntu; \
    else \
        groupadd -g 1000 coder; useradd -u 1000 -g coder -d /home/coder -m -s /bin/bash coder; \
    fi; \
    test "$(id -u coder):$(id -g coder)" = 1000:1000; \
    if ! getent group 65532 >/dev/null; then groupadd -g 65532 workspace-broker; fi; \
    if ! getent passwd 65532 >/dev/null; then useradd -u 65532 -g 65532 -d /nonexistent -M -s /usr/sbin/nologin workspace-broker; fi; \
    git lfs install --system; \
    find / -xdev \( -perm -4000 -o -perm -2000 \) -type f -exec chmod a-s {} +; \
    test -z "$(find / -xdev \( -perm -4000 -o -perm -2000 \) -type f -print -quit)"; \
    git --version; git lfs version; ssh -V; tar --version | head -1

FROM runtime-${CODE_SERVER_RUNTIME_FLAVOR}
COPY src/plugins/training/training-workspace/deploy/code-server/etc/passwd.template /opt/tenon/etc/passwd.template
COPY src/plugins/training/training-workspace/deploy/code-server/etc/group.template /opt/tenon/etc/group.template

RUN test -f /usr/lib/libnss_wrapper.so \
    && test -f /opt/tenon/etc/passwd.template \
    && test -f /opt/tenon/etc/group.template

COPY --from=code-server-upstream /usr/lib/code-server /usr/lib/code-server
COPY --from=code-server-upstream /usr/bin/code-server /usr/bin/code-server
COPY --from=code-server-upstream /opt/tenon /opt/tenon

# Verify the selected native wrapper resolves injected records under the
# chosen runtime libc, rather than merely asserting that the shared object exists.
RUN printf '%s\n' 'tenon-nss-probe:x:1000:1000::/tmp:/bin/bash' > /tmp/nss-test-passwd \
    && printf '%s\n' 'tenon-nss-probe:x:1000:' > /tmp/nss-test-group \
    && chmod 0444 /tmp/nss-test-passwd /tmp/nss-test-group
USER coder
RUN NSS_WRAPPER_PASSWD=/tmp/nss-test-passwd NSS_WRAPPER_GROUP=/tmp/nss-test-group LD_PRELOAD=/usr/lib/libnss_wrapper.so \
    python3 -c 'import os,pwd,grp; assert os.getuid()==1000 and pwd.getpwuid(1000).pw_name=="tenon-nss-probe" and grp.getgrgid(1000).gr_name=="tenon-nss-probe"'
USER root
RUN rm -f /tmp/nss-test-passwd /tmp/nss-test-group

COPY src/plugins/training/training-workspace/deploy/code-server/workspace_disconnect_overlay.js /usr/lib/code-server/lib/vscode/out/tenon-workspace-disconnect.js
COPY src/plugins/training/training-workspace/deploy/code-server/build_zh_hans_nls.py /opt/tenon/bin/build-zh-hans-nls

RUN language_pack_version="$(cat /opt/tenon/etc/zh-hans-version)" \
    && workbench=/usr/lib/code-server/lib/vscode/out/vs/code/browser/workbench/workbench.html \
    && grep -Fq '{{WORKBENCH_WEB_BASE_URL}}/out/vs/code/browser/workbench/workbench.js' "$workbench" \
    && python3 /opt/tenon/bin/build-zh-hans-nls \
        /usr/lib/code-server/lib/vscode/out/nls.metadata.json \
        "/usr/lib/code-server/lib/vscode/extensions/ms-ceintl.vscode-language-pack-zh-hans-${language_pack_version}/translations/main.i18n.json" \
        /usr/lib/code-server/lib/vscode/out/nls.messages.zh-cn.js \
    && test -s /usr/lib/code-server/lib/vscode/out/nls.messages.zh-cn.js \
    && sed -i '/<script type="module" src="{{WORKBENCH_WEB_BASE_URL}}\/out\/vs\/code\/browser\/workbench\/workbench.js"><\/script>/i\    <script type="module" src="{{WORKBENCH_WEB_BASE_URL}}/out/nls.messages.zh-cn.js"></script>' "$workbench" \
    && sed -i '/<script type="module" src="{{WORKBENCH_WEB_BASE_URL}}\/out\/vs\/code\/browser\/workbench\/workbench.js"><\/script>/i\    <script type="module" src="{{WORKBENCH_WEB_BASE_URL}}/out/tenon-workspace-disconnect.js"></script>' "$workbench" \
    && grep -Fq 'tenon-workspace-disconnect.js' "$workbench" \
    && grep -Fq 'nls.messages.zh-cn.js' "$workbench"

# Pin the upstream renderer lifecycle integration to the reviewed code-server
# 4.150.0 artifacts. Unsupported upstream changes must be reviewed rather than
# silently enabling an untracked remote editor.
COPY src/plugins/training/training-workspace/deploy/code-server/apply_renderer_lifecycle.py \
     src/plugins/training/training-workspace/deploy/code-server/renderer_lifecycle_client.mjs \
     src/plugins/training/training-workspace/deploy/code-server/renderer_lifecycle_server.mjs \
     /tmp/renderer-lifecycle/
RUN python3 /tmp/renderer-lifecycle/apply_renderer_lifecycle.py /usr/lib/code-server \
    && /usr/lib/code-server/lib/node --input-type=module --check < /usr/lib/code-server/lib/vscode/out/server-main.js \
    && /usr/lib/code-server/lib/node --input-type=module --check < /usr/lib/code-server/lib/vscode/out/vs/platform/agentHost/node/agentHostMain.js \
    && /usr/lib/code-server/lib/node --input-type=module --check < /usr/lib/code-server/lib/vscode/out/vs/code/browser/workbench/workbench.js \
    && /usr/lib/code-server/lib/node --input-type=module --check < /usr/lib/code-server/lib/vscode/out/tenon-renderer-lifecycle-client.js \
    && /usr/lib/code-server/lib/node --check /usr/lib/code-server/lib/vscode/out/tenon-renderer-lifecycle-server.mjs \
    && /usr/lib/code-server/lib/node --check /usr/lib/code-server/out/node/routes/vscode.js \
    && rm -rf /tmp/renderer-lifecycle

COPY src/plugins/training/training-workspace/deploy/code-server/security-runtime-preflight.mjs /tmp/security-runtime-preflight.mjs
RUN /usr/lib/code-server/lib/node /tmp/security-runtime-preflight.mjs \
    && /usr/lib/code-server/lib/node --check /usr/lib/code-server/lib/vscode/out/nls.messages.zh-cn.js \
    && /usr/lib/code-server/lib/node --check /opt/tenon/extension/dist/extension.js \
    && /usr/lib/code-server/lib/node --check /opt/tenon/extension/dist/trainingConsole.js \
    && /usr/lib/code-server/lib/node --check /opt/tenon/extension/dist/trainingSubmissionAttempt.js \
    && /usr/lib/code-server/lib/node --check /opt/tenon/extension/media/training-console.js \
    && /usr/lib/code-server/lib/node --check /opt/tenon/extension/dist/trainingSse.js \
    && /usr/lib/code-server/lib/node --check /opt/tenon/extension/media/training-log-terminal.js \
    && /usr/lib/code-server/lib/node --check /opt/tenon/extension/media/vendor/xterm-5.5.0.js \
    && /usr/lib/code-server/lib/node --check /opt/tenon/extension/media/vendor/xterm-addon-fit-0.10.0.js \
    && cmp /opt/tenon/extension/dist/extension.js /usr/lib/code-server/lib/vscode/extensions/tenon-workspace-control/dist/extension.js \
    && cmp /opt/tenon/extension/dist/trainingConsole.js /usr/lib/code-server/lib/vscode/extensions/tenon-workspace-control/dist/trainingConsole.js \
    && cmp /opt/tenon/extension/dist/trainingSubmissionAttempt.js /usr/lib/code-server/lib/vscode/extensions/tenon-workspace-control/dist/trainingSubmissionAttempt.js \
    && cmp /opt/tenon/extension/dist/trainingSse.js /usr/lib/code-server/lib/vscode/extensions/tenon-workspace-control/dist/trainingSse.js \
    && (cd /usr/lib/code-server/lib/vscode/extensions/tenon-workspace-control && sha256sum -c /opt/tenon/extensions/tenon-workspace-control.builtin.sha256) \
    && HOME=/tmp XDG_CONFIG_HOME=/tmp /usr/bin/code-server --version \
    && rm -rf /tmp/security-runtime-preflight.mjs /tmp/code-server

RUN chmod 0555 /usr/bin/code-server
COPY src/plugins/training/training-workspace/deploy/code-server/run_startup.py /opt/tenon/bin/run-startup.py
RUN chmod 0555 /opt/tenon/bin/code-server-entrypoint
RUN chmod 0555 /opt/tenon/bin/workspace-install-managed-extensions
RUN chmod 0555 /opt/tenon/bin/workspace-git-bootstrap
RUN chmod 0555 /opt/tenon/bin/workspace-git-ssh-proxy
RUN chmod 0555 /opt/tenon/bin/workspace-git-ssh
RUN chmod 0555 /opt/tenon/bin/workspace-git-ssh-stream
RUN chmod 0555 /opt/tenon/bin/workspace-git-https-credential
RUN chmod 0555 /opt/tenon/bin/workspace-egress-proxy

RUN find / -xdev \( -perm -4000 -o -perm -2000 \) -type f -exec chmod a-s {} +

RUN test -z "$(find / -xdev \( -perm -4000 -o -perm -2000 \) -type f -print -quit)"

RUN git config --system credential.interactive false

# Both supported runtimes ship the portable C.UTF-8 locale. Without LANG,
# VS Code's automatic terminal locale detection chooses a locale unavailable
# to glibc and Bash/readline processes input as bytes instead of characters.
ENV LANG=C.UTF-8 \
    SM_WORKSPACE_DIR=/workspace/project \
    SM_WORKSPACE_HOME=/workspace/home \
    SM_CODE_SERVER_CONFIG_DIR=/workspace/code-server/config \
    SM_CODE_SERVER_USER_DATA_DIR=/workspace/code-server/user-data \
    SM_CODE_SERVER_EXTENSIONS_DIR=/workspace/code-server/extensions \
    SM_WORKSPACE_RUNTIME_DIR=/workspace/runtime \
    SM_WORKSPACE_CAPABILITY_FILE=/run/secrets/workspace-capability \
    SM_WORKSPACE_INFERENCE_CAPABILITY_FILE=/run/secrets/workspace-inference-capability

# Fail the image build if the pinned runtime lacks the locale (including
# alternate architectures); checking the Python default encoding alone can
# silently pass because Python auto-coerces C to UTF-8.
RUN python3 -c "import locale; locale.setlocale(locale.LC_CTYPE, 'C.UTF-8'); assert locale.nl_langinfo(locale.CODESET) == 'UTF-8'"

HEALTHCHECK --interval=2s --timeout=2s --start-period=10s --start-interval=1s --retries=15 \
    CMD ["python3", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=1).read(1)"]

USER coder

EXPOSE 8080
ENTRYPOINT ["/opt/tenon/bin/code-server-entrypoint"]
# Never pass an inherited distro command (e.g. /bin/bash) to the IDE.
CMD []
