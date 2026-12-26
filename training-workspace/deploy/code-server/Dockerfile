ARG CODE_SERVER_BASE_IMAGE=ghcr.io/coder/code-server:4.150.0@sha256:7d9dc40e24bc3629179e3faf6902b3878b2947897e1c0ffa57e4f9b4fe201ceb
ARG CODE_SERVER_RUNTIME_BASE_IMAGE=cgr.dev/chainguard/wolfi-base@sha256:2784fca8e78c1f0625487a63bc01b0c86c5fe66c1f3f67ed6bbed48aa6f16200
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
        && sha256sum package.json dist/extension.js dist/trainingConsole.js dist/trainingSubmissionAttempt.js \
            package.nls.json package.nls.zh-cn.json package.nls.zh-hans.json \
            l10n/bundle.l10n.json l10n/bundle.l10n.zh-cn.json l10n/bundle.l10n.zh-hans.json \
            media/workspace-control.svg media/training-console.js media/training-console.css \
        > /opt/tenon/extensions/tenon-workspace-control.builtin.sha256

# The control extension owns the enterprise broker integration.  It must not
# be copied into the workspace-persistent, user-writable extension directory.
RUN install -d -m 0555 /usr/lib/code-server/lib/vscode/extensions/tenon-workspace-control/dist \
        /usr/lib/code-server/lib/vscode/extensions/tenon-workspace-control/l10n \
        /usr/lib/code-server/lib/vscode/extensions/tenon-workspace-control/media \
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
    && install -m 0444 /opt/tenon/extension/l10n/bundle.l10n.json \
        /usr/lib/code-server/lib/vscode/extensions/tenon-workspace-control/l10n/bundle.l10n.json \
    && install -m 0444 /opt/tenon/extension/l10n/bundle.l10n.zh-cn.json \
        /usr/lib/code-server/lib/vscode/extensions/tenon-workspace-control/l10n/bundle.l10n.zh-cn.json \
    && install -m 0444 /opt/tenon/extension/l10n/bundle.l10n.zh-hans.json \
        /usr/lib/code-server/lib/vscode/extensions/tenon-workspace-control/l10n/bundle.l10n.zh-hans.json \
    && install -m 0444 /opt/tenon/extension/media/workspace-control.svg \
        /opt/tenon/extension/media/training-console.js /opt/tenon/extension/media/training-console.css \
        /usr/lib/code-server/lib/vscode/extensions/tenon-workspace-control/media/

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

FROM ${CODE_SERVER_RUNTIME_BASE_IMAGE}

USER root
ARG TENON_OFFLINE_DEPENDENCIES
ARG TENON_OFFLINE_APKINDEX_SHA256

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
    && rm -f /tmp/tenon-offline-apk-repositories \
    && python3 -c "import math, asyncio, socket, tempfile, random, urllib.request, ssl; print('python runtime OK', ssl.OPENSSL_VERSION)" \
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

COPY --from=code-server-upstream /usr/lib/*/libnss_wrapper.so /usr/lib/libnss_wrapper.so
COPY src/plugins/training/training-workspace/deploy/code-server/etc/passwd.template /opt/tenon/etc/passwd.template
COPY src/plugins/training/training-workspace/deploy/code-server/etc/group.template /opt/tenon/etc/group.template

RUN test -f /usr/lib/libnss_wrapper.so \
    && test -f /opt/tenon/etc/passwd.template \
    && test -f /opt/tenon/etc/group.template

COPY --from=code-server-upstream /usr/lib/code-server /usr/lib/code-server
COPY --from=code-server-upstream /usr/bin/code-server /usr/bin/code-server
COPY --from=code-server-upstream /opt/tenon /opt/tenon

# Verify the Debian wrapper actually resolves the injected records under the
# Wolfi libc, rather than merely asserting that the shared object exists.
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
    && /usr/lib/code-server/lib/node --input-type=module --check < /usr/lib/code-server/lib/vscode/out/vs/code/browser/workbench/workbench.js \
    && /usr/lib/code-server/lib/node --input-type=module --check < /usr/lib/code-server/lib/vscode/out/tenon-renderer-lifecycle-client.js \
    && /usr/lib/code-server/lib/node --check /usr/lib/code-server/lib/vscode/out/tenon-renderer-lifecycle-server.mjs \
    && /usr/lib/code-server/lib/node --check /usr/lib/code-server/out/node/routes/vscode.js \
    && rm -rf /tmp/renderer-lifecycle

# Use GNU tar with the already installed and updated Wolfi ACL/SELinux/PCRE
# libraries; never overwrite them with the older Debian stage copies. Unlink
# the BusyBox tar symlink before copying to preserve the BusyBox binary.
COPY --from=code-server-upstream /usr/bin/tar /opt/tenon/bin/gnu-tar
RUN rm -f /usr/bin/tar \
    && cp /opt/tenon/bin/gnu-tar /usr/bin/tar \
    && chmod 0555 /usr/bin/tar \
    && rm /opt/tenon/bin/gnu-tar \
    && tar --version | head -1

COPY src/plugins/training/training-workspace/deploy/code-server/security-runtime-preflight.mjs /tmp/security-runtime-preflight.mjs
RUN /usr/lib/code-server/lib/node /tmp/security-runtime-preflight.mjs \
    && /usr/lib/code-server/lib/node --check /usr/lib/code-server/lib/vscode/out/nls.messages.zh-cn.js \
    && /usr/lib/code-server/lib/node --check /opt/tenon/extension/dist/extension.js \
    && /usr/lib/code-server/lib/node --check /opt/tenon/extension/dist/trainingConsole.js \
    && /usr/lib/code-server/lib/node --check /opt/tenon/extension/dist/trainingSubmissionAttempt.js \
    && /usr/lib/code-server/lib/node --check /opt/tenon/extension/media/training-console.js \
    && cmp /opt/tenon/extension/dist/extension.js /usr/lib/code-server/lib/vscode/extensions/tenon-workspace-control/dist/extension.js \
    && cmp /opt/tenon/extension/dist/trainingConsole.js /usr/lib/code-server/lib/vscode/extensions/tenon-workspace-control/dist/trainingConsole.js \
    && cmp /opt/tenon/extension/dist/trainingSubmissionAttempt.js /usr/lib/code-server/lib/vscode/extensions/tenon-workspace-control/dist/trainingSubmissionAttempt.js \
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

ENV SM_WORKSPACE_DIR=/workspace/project \
    SM_WORKSPACE_HOME=/workspace/home \
    SM_CODE_SERVER_CONFIG_DIR=/workspace/code-server/config \
    SM_CODE_SERVER_USER_DATA_DIR=/workspace/code-server/user-data \
    SM_CODE_SERVER_EXTENSIONS_DIR=/workspace/code-server/extensions \
    SM_WORKSPACE_RUNTIME_DIR=/workspace/runtime \
    SM_WORKSPACE_CAPABILITY_FILE=/run/secrets/workspace-capability \
    SM_WORKSPACE_INFERENCE_CAPABILITY_FILE=/run/secrets/workspace-inference-capability

HEALTHCHECK --interval=2s --timeout=2s --start-period=10s --retries=15 \
    CMD ["python3", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=1).read(1)"]

USER coder

EXPOSE 8080
ENTRYPOINT ["/opt/tenon/bin/code-server-entrypoint"]
