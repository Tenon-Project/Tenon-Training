ARG CODE_SERVER_BASE_IMAGE=codercom/code-server:4.128.0@sha256:bd4a3a022ff016954bf9ae6ea0bce6c7eef96a69da4d2fe34552638f32d4820c
ARG CODE_SERVER_RUNTIME_BASE_IMAGE=cgr.dev/chainguard/wolfi-base@sha256:003627df3c1e1bba0c4116afcddb314aca9594ee2328c7e876a8081a6c988b2e
ARG NODE_PATCH_BASE_IMAGE=node:24-alpine@sha256:a0b9bf06e4e6193cf7a0f58816cc935ff8c2a908f81e6f1a95432d679c54fbfd
ARG NSS_WRAPPER_BASE_IMAGE=debian:bookworm-slim@sha256:abd67ffcfa541b485a3dff59865ab629aa048a6c613e639d36e7456b0b229241
ARG CODE_SERVER_ZH_HANS_VERSION=1.128.2026071013
ARG CODE_SERVER_ZH_HANS_SHA256=d7591f535eb168289f71ab99bd1ed7f7a25497f3b4f41315a7d1bdb8a899b236

FROM ${NODE_PATCH_BASE_IMAGE} AS node-patches

RUN mkdir -p /patches \
    && npm pack \
        js-yaml@4.3.0 \
        shell-quote@1.9.0 \
        tar@7.5.19 \
        --pack-destination /patches \
    && test "$(find /patches -type f -name '*.tgz' | wc -l)" -eq 3

# Wolfi does not ship nss_wrapper.  Debian's build links only against glibc
# (the same C library family the glibc Wolfi runtime stage uses), so the exact
# artifact can be copied into the runtime stage.  The Runtime container starts
# under the host UID/GID (for example 501:20 on macOS), which is absent from
# the image passwd; OpenSSH then fails getpwuid() and `git push` cannot
# establish its SSH session.  The entrypoint renders runtime passwd/group
# records from templates and injects them through nss_wrapper's LD_PRELOAD --
# no extra capabilities or image ownership changes are required.
FROM ${NSS_WRAPPER_BASE_IMAGE} AS nss-wrapper

RUN apt-get update \
    && apt-get install -y --no-install-recommends libnss-wrapper \
    && test -f /usr/lib/*/libnss_wrapper.so \
    && rm -rf /var/lib/apt/lists/*

FROM ${CODE_SERVER_BASE_IMAGE} AS code-server-upstream

USER root

ARG CODE_SERVER_ZH_HANS_VERSION
ARG CODE_SERVER_ZH_HANS_SHA256

RUN apt-get update \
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
        tar \
    && SUDO_FORCE_REMOVE=yes apt-get purge -y sudo \
    && git lfs install --system \
    && rm -f /usr/bin/fixuid /usr/local/bin/fixuid /etc/sudoers.d/nopasswd \
    && find / -xdev \( -perm -4000 -o -perm -2000 \) -type f -exec chmod a-s {} + \
    && test -z "$(find / -xdev \( -perm -4000 -o -perm -2000 \) -type f -print -quit)" \
    && rm -rf /var/lib/apt/lists/*

# code-server 4.128.0 hard-codes a 10-second parent/child handshake.  A cold
# multi-tenant Runtime can legitimately exceed that while loading the pinned
# VS Code bundle.  Refuse to patch an unexpected upstream file, then widen only
# this internal startup handshake; HTTP readiness remains independently bounded.
RUN wrapper=/usr/lib/code-server/out/node/wrapper.js \
    && grep -Fqx 'const timeoutInterval = 10000; // 10s, matches VS Code'\''s timeouts.' "$wrapper" \
    && sed -i 's/^const timeoutInterval = 10000; \/\/ 10s, matches VS Code'\''s timeouts\.$/const timeoutInterval = 60000; \/\/ Tenon cold-start budget./' "$wrapper" \
    && grep -Fqx 'const timeoutInterval = 60000; // Tenon cold-start budget.' "$wrapper"

# VS Code server supports these flags, but code-server 4.128.0 omits them from
# the outer allowlist.  Add only the exact pass-throughs needed to prevent a
# user-controlled login shell from replacing Runtime identity and to disable
# the bundled hosted-AI client in this isolated training runtime.
RUN cli=/usr/lib/code-server/out/node/cli.js \
    && test "$(grep -Fxc '    "disable-workspace-trust": {' "$cli")" -eq 1 \
    && sed -i '/^    "disable-workspace-trust": {$/i\    "disable-extension": { type: "string[]", description: "Disable a built-in extension." },' "$cli" \
    && sed -i '/^    "disable-workspace-trust": {$/i\    "force-disable-user-env": { type: "boolean", description: "Skip user shell environment resolution." },' "$cli" \
    && grep -Fqx '    "disable-extension": { type: "string[]", description: "Disable a built-in extension." },' "$cli" \
    && grep -Fqx '    "force-disable-user-env": { type: "boolean", description: "Skip user shell environment resolution." },' "$cli"

COPY --from=node-patches /patches /tmp/node-patches

# 上游 VS Code 的 npm 内置扩展会被漏洞扫描器误识别为古老的 npm CLI，
# 而 Workspace 不依赖该扩展。直接移除这个非必要攻击面，并把实际运行时
# 依赖替换到已修复版本；随后验证包版本，禁止静默使用旧内容。
RUN rm -rf /usr/lib/code-server/lib/vscode/extensions/npm \
    && rm -rf /usr/lib/code-server/node_modules/js-yaml \
    && mkdir -p /usr/lib/code-server/node_modules/js-yaml \
    && tar -xzf /tmp/node-patches/js-yaml-4.3.0.tgz \
        -C /usr/lib/code-server/node_modules/js-yaml --strip-components=1 \
    && rm -rf /usr/lib/code-server/lib/vscode/node_modules/shell-quote \
    && mkdir -p /usr/lib/code-server/lib/vscode/node_modules/shell-quote \
    && tar -xzf /tmp/node-patches/shell-quote-1.9.0.tgz \
        -C /usr/lib/code-server/lib/vscode/node_modules/shell-quote --strip-components=1 \
    && rm -rf /usr/lib/code-server/lib/vscode/node_modules/tar \
    && mkdir -p /usr/lib/code-server/lib/vscode/node_modules/tar \
    && tar -xzf /tmp/node-patches/tar-7.5.19.tgz \
        -C /usr/lib/code-server/lib/vscode/node_modules/tar --strip-components=1 \
    && grep -Eq '^[[:space:]]*"version":[[:space:]]*"4[.]3[.]0",?[[:space:]]*$' /usr/lib/code-server/node_modules/js-yaml/package.json \
    && grep -Eq '^[[:space:]]*"version":[[:space:]]*"1[.]9[.]0",?[[:space:]]*$' /usr/lib/code-server/lib/vscode/node_modules/shell-quote/package.json \
    && grep -Eq '^[[:space:]]*"version":[[:space:]]*"7[.]5[.]19",?[[:space:]]*$' /usr/lib/code-server/lib/vscode/node_modules/tar/package.json \
    && rm -rf /tmp/node-patches

# Install the Microsoft language pack matching the pinned VS Code 1.128
# bundle.  Keep the artifact and digest in the image build contract so a
# registry or network response cannot silently replace the UI language code.
RUN language_pack=/tmp/vscode-language-pack-zh-hans.vsix \
    && curl --compressed -fsSL \
        "https://marketplace.visualstudio.com/_apis/public/gallery/publishers/MS-CEINTL/vsextensions/vscode-language-pack-zh-hans/${CODE_SERVER_ZH_HANS_VERSION}/vspackage" \
        -o "$language_pack" \
    && echo "${CODE_SERVER_ZH_HANS_SHA256}  $language_pack" | sha256sum -c - \
    && code-server --install-extension "$language_pack" --force \
        --extensions-dir /usr/lib/code-server/lib/vscode/extensions \
    && test -f /usr/lib/code-server/lib/vscode/extensions/ms-ceintl.vscode-language-pack-zh-hans-1.128.2026071013/package.json \
    && grep -Fq '"version": "1.128.2026071013"' /usr/lib/code-server/lib/vscode/extensions/ms-ceintl.vscode-language-pack-zh-hans-1.128.2026071013/package.json \
    && rm -f "$language_pack"

COPY plugins/training-workspace/deploy/code-server/entrypoint.sh /opt/tenon/bin/code-server-entrypoint
COPY plugins/training-workspace/deploy/code-server/workspace_disconnect_overlay.js /opt/tenon/bin/workspace-disconnect-overlay.js
COPY plugins/training-workspace/deploy/code-server/configure_language_models.py /opt/tenon/bin/workspace-configure-language-models
COPY plugins/training-workspace/deploy/code-server/configure_language_pack.py /opt/tenon/bin/workspace-configure-language-pack
COPY plugins/training-workspace/deploy/code-server/install_managed_extensions.py /opt/tenon/bin/workspace-install-managed-extensions
COPY plugins/training-workspace/deploy/code-server/git_bootstrap.py /opt/tenon/bin/workspace-git-bootstrap
COPY plugins/training-workspace/deploy/code-server/git_ssh_proxy.py /opt/tenon/bin/workspace-git-ssh-proxy
COPY plugins/training-workspace/deploy/code-server/git_ssh_wrapper.sh /opt/tenon/bin/workspace-git-ssh
COPY plugins/training-workspace/python/workspace_runtime_agent/egress_proxy.py /opt/tenon/bin/workspace-egress-proxy
COPY plugins/training-workspace/python/workspace_inference_broker /opt/tenon/python/workspace_inference_broker
COPY plugins/training-workspace/extension /opt/tenon/extension

RUN python3 /opt/tenon/extension/build_vsix.py \
        /opt/tenon/extension \
        /opt/tenon/extensions/tenon-workspace-control-0.1.0.vsix \
    && sha256sum /opt/tenon/extensions/tenon-workspace-control-0.1.0.vsix \
        > /opt/tenon/extensions/tenon-workspace-control-0.1.0.vsix.sha256 \
    && cd /opt/tenon/extension \
        && sha256sum package.json dist/extension.js \
            package.nls.json package.nls.zh-cn.json package.nls.zh-hans.json \
            l10n/bundle.l10n.json l10n/bundle.l10n.zh-cn.json l10n/bundle.l10n.zh-hans.json \
            media/workspace-control.svg \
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
    && install -m 0444 /opt/tenon/extension/l10n/bundle.l10n.json \
        /usr/lib/code-server/lib/vscode/extensions/tenon-workspace-control/l10n/bundle.l10n.json \
    && install -m 0444 /opt/tenon/extension/l10n/bundle.l10n.zh-cn.json \
        /usr/lib/code-server/lib/vscode/extensions/tenon-workspace-control/l10n/bundle.l10n.zh-cn.json \
    && install -m 0444 /opt/tenon/extension/l10n/bundle.l10n.zh-hans.json \
        /usr/lib/code-server/lib/vscode/extensions/tenon-workspace-control/l10n/bundle.l10n.zh-hans.json \
    && install -m 0444 /opt/tenon/extension/media/workspace-control.svg \
        /usr/lib/code-server/lib/vscode/extensions/tenon-workspace-control/media/workspace-control.svg

RUN chmod 0555 \
        /opt/tenon/bin/code-server-entrypoint \
        /opt/tenon/bin/workspace-configure-language-models \
        /opt/tenon/bin/workspace-configure-language-pack \
        /opt/tenon/bin/workspace-install-managed-extensions \
        /opt/tenon/bin/workspace-git-ssh-proxy \
        /opt/tenon/bin/workspace-git-ssh \
    && git config --system credential.interactive false
RUN chmod 0555 /opt/tenon/bin/workspace-egress-proxy

FROM ${CODE_SERVER_RUNTIME_BASE_IMAGE}

USER root

# python-3.13 必须精确锁版本：chainguard 仓库是滚动仓，未锁版本时 apk 会取
# 最新构建（按更新的 glibc 符号版本链接，例如 2.44），而基座 wolfi-base
# 固定的 glibc 主包最高 2.43，符号版本失配会在运行时 import math 时直接
# ImportError，导致 Runtime 与 egress proxy 双双秒退。3.13.14-r3 是当前
# 仓库中与基座 glibc 兼容的最新构建（x86_64/aarch64 均实测通过）。
RUN apk add --no-cache \
        bash \
        ca-certificates \
        curl \
        git \
        git-lfs \
        gzip \
        openssl \
        openssh-client \
        python-3.13=3.13.14-r3 \
    && python3 -c "import math, asyncio, socket, tempfile, random, urllib.request; print('python runtime OK')" \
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

COPY --from=nss-wrapper /usr/lib/*/libnss_wrapper.so /usr/lib/libnss_wrapper.so
COPY plugins/training-workspace/deploy/code-server/etc/passwd.template /opt/tenon/etc/passwd.template
COPY plugins/training-workspace/deploy/code-server/etc/group.template /opt/tenon/etc/group.template

RUN test -f /usr/lib/libnss_wrapper.so \
    && test -f /opt/tenon/etc/passwd.template \
    && test -f /opt/tenon/etc/group.template

COPY --from=code-server-upstream /usr/lib/code-server /usr/lib/code-server
COPY --from=code-server-upstream /usr/bin/code-server /usr/bin/code-server
COPY --from=code-server-upstream /opt/tenon /opt/tenon

COPY plugins/training-workspace/deploy/code-server/workspace_disconnect_overlay.js /usr/lib/code-server/lib/vscode/out/tenon-workspace-disconnect.js
COPY plugins/training-workspace/deploy/code-server/build_zh_hans_nls.py /opt/tenon/bin/build-zh-hans-nls

RUN workbench=/usr/lib/code-server/lib/vscode/out/vs/code/browser/workbench/workbench.html \
    && grep -Fq '{{WORKBENCH_WEB_BASE_URL}}/out/vs/code/browser/workbench/workbench.js' "$workbench" \
    && python3 /opt/tenon/bin/build-zh-hans-nls \
        /usr/lib/code-server/lib/vscode/out/nls.metadata.json \
        /usr/lib/code-server/lib/vscode/extensions/ms-ceintl.vscode-language-pack-zh-hans-1.128.2026071013/translations/main.i18n.json \
        /usr/lib/code-server/lib/vscode/out/nls.messages.zh-cn.js \
    && test -s /usr/lib/code-server/lib/vscode/out/nls.messages.zh-cn.js \
    && sed -i '/<script type="module" src="{{WORKBENCH_WEB_BASE_URL}}\/out\/vs\/code\/browser\/workbench\/workbench.js"><\/script>/i\    <script type="module" src="{{WORKBENCH_WEB_BASE_URL}}/out/nls.messages.zh-cn.js"></script>' "$workbench" \
    && sed -i '/<script type="module" src="{{WORKBENCH_WEB_BASE_URL}}\/out\/vs\/code\/browser\/workbench\/workbench.js"><\/script>/i\    <script type="module" src="{{WORKBENCH_WEB_BASE_URL}}/out/tenon-workspace-disconnect.js"></script>' "$workbench" \
    && grep -Fq 'tenon-workspace-disconnect.js' "$workbench" \
    && grep -Fq 'nls.messages.zh-cn.js' "$workbench"

# The upstream stage provides GNU tar.  Stage it outside /usr/bin first so
# Docker's symlinked /usr/bin and /lib paths in Wolfi remain untouched; the
# final RUN below installs the binary and its small ACL/SELinux dependencies.
COPY --from=code-server-upstream /usr/bin/tar /opt/tenon/bin/gnu-tar
COPY --from=code-server-upstream /lib/*/libacl.so.1 /opt/tenon/lib/libacl.so.1
COPY --from=code-server-upstream /lib/*/libselinux.so.1 /opt/tenon/lib/libselinux.so.1
COPY --from=code-server-upstream /lib/*/libpcre2-8.so.0 /opt/tenon/lib/libpcre2-8.so.0

RUN cp /opt/tenon/bin/gnu-tar /usr/bin/tar \
    && cp /opt/tenon/lib/*.so.1 /usr/lib/ \
    && rm -rf /opt/tenon/bin/gnu-tar /opt/tenon/lib

RUN chmod 0555 /usr/bin/code-server
RUN chmod 0555 /opt/tenon/bin/code-server-entrypoint
RUN chmod 0555 /opt/tenon/bin/workspace-install-managed-extensions
RUN chmod 0555 /opt/tenon/bin/workspace-git-bootstrap
RUN chmod 0555 /opt/tenon/bin/workspace-git-ssh-proxy
RUN chmod 0555 /opt/tenon/bin/workspace-git-ssh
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
