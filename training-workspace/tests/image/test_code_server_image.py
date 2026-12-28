from __future__ import annotations
from src.tests.plugin_modules import REPOSITORY_ROOT

import importlib.util
import hashlib
import json
import subprocess
import sys
from pathlib import Path
from zipfile import ZipFile

import pytest

ROOT = REPOSITORY_ROOT
RUNTIME_PYTHON_ROOT = ROOT / "src" / "plugins" / "training" / "training-workspace" / "python"
DOCKERFILE = ROOT / "src/plugins/training/training-workspace/deploy/code-server/Dockerfile"
ENTRYPOINT = ROOT / "src/plugins/training/training-workspace/deploy/code-server/entrypoint.sh"
GIT_BOOTSTRAP = ROOT / "src/plugins/training/training-workspace/deploy/code-server/git_bootstrap.py"
ETC_DIR = ROOT / "src/plugins/training/training-workspace/deploy/code-server/etc"
PASSWD_TEMPLATE = ETC_DIR / "passwd.template"
GROUP_TEMPLATE = ETC_DIR / "group.template"
GIT_SSH_PROXY = ROOT / "src/plugins/training/training-workspace/deploy/code-server/git_ssh_proxy.py"
GIT_SSH_WRAPPER = ROOT / "src/plugins/training/training-workspace/deploy/code-server/git_ssh_wrapper.sh"
MANAGED_EXTENSIONS = ROOT / "src/plugins/training/training-workspace/deploy/code-server/install_managed_extensions.py"
LANGUAGE_MODELS = ROOT / "src/plugins/training/training-workspace/deploy/code-server/configure_language_models.py"
LANGUAGE_PACK = ROOT / "src/plugins/training/training-workspace/deploy/code-server/configure_language_pack.py"
DISCONNECT_OVERLAY = ROOT / "src/plugins/training/training-workspace/deploy/code-server/workspace_disconnect_overlay.js"
ZH_HANS_NLS_BUILDER = ROOT / "src/plugins/training/training-workspace/deploy/code-server/build_zh_hans_nls.py"
EGRESS_PROXY = RUNTIME_PYTHON_ROOT / "workspace_runtime_agent" / "egress_proxy.py"


def test_startup_script_receives_build_cache_without_inheriting_secret_env(tmp_path, monkeypatch):
    import runpy

    startup = runpy.run_path(str(ENTRYPOINT.with_name("run_startup.py")))
    monkeypatch.setattr(startup["os"], "geteuid", lambda: 1000)
    monkeypatch.setenv("TMPDIR", "/workspace/home/.tenon-tools/tmp")
    monkeypatch.setenv("TMP", "/workspace/home/.tenon-tools/tmp")
    monkeypatch.setenv("TEMP", "/workspace/home/.tenon-tools/tmp")
    monkeypatch.setenv("PIP_CACHE_DIR", "/workspace/home/.tenon-tools/pip")
    monkeypatch.setenv("UV_CACHE_DIR", "/workspace/home/.tenon-tools/uv")
    monkeypatch.setenv("NPM_CONFIG_CACHE", "/var/cache/tenon-build/npm")
    monkeypatch.setenv("TEST_PRIVATE_TOKEN", "private")
    script = tmp_path / "startup.sh"
    script.write_text(
        'test "$TMPDIR" = /workspace/home/.tenon-tools/tmp && '
        'test "$TMP" = /workspace/home/.tenon-tools/tmp && '
        'test "$TEMP" = /workspace/home/.tenon-tools/tmp && '
        'test "$PIP_CACHE_DIR" = /workspace/home/.tenon-tools/pip && '
        'test "$UV_CACHE_DIR" = /workspace/home/.tenon-tools/uv && '
        'test "$NPM_CONFIG_CACHE" = /var/cache/tenon-build/npm && '
        'test -z "$TEST_PRIVATE_TOKEN"\n'
    )
    assert startup["run"](script, 5) == 0


def test_code_server_image_is_pinned_non_root_and_contains_git_toolchain():
    text = DOCKERFILE.read_text(encoding="utf-8")

    assert "ghcr.io/coder/code-server:4.150.0" in text
    assert "ghcr.io/coder/code-server:4.150.0@sha256:" in text
    assert ":latest" not in text
    assert "git-lfs" in text
    assert "openssh-client" in text
    assert "python3" in text
    # chainguard 滚动仓中未锁版本的 python-3.13 会取到按更新 glibc 链接的
    # 构建，与基座固定的 glibc 主包符号版本失配，运行时 import 即失败。
    # 必须精确锁版本，并在构建期冒烟导入运行时实际用到的标准库模块。
    assert "python-3.13=3.13.18_git20261215-r0" in text
    assert "\n        python-3.13 \\" not in text
    assert 'python3 -c "import math, asyncio, socket, tempfile, random, urllib.request' in text
    assert "curl" in text
    assert "gzip" in text
    assert "tar" in text
    assert "USER coder" in text
    assert text.rfind("USER coder") > text.rfind("USER root")
    assert "sm-git-credential" not in text
    assert "sm_git_credential.py" not in text
    assert "git config --system credential.interactive false" in text
    assert "apt-get purge -y sudo" in text
    assert "rm -f /usr/bin/fixuid" in text
    assert "chmod a-s" in text
    assert "-perm -4000" in text
    assert "-perm -2000" in text
    assert "const timeoutInterval = 10000" in text
    assert "const timeoutInterval = 60000" in text
    assert "grep -Fqx" in text
    assert "/usr/lib/code-server/out/node/cli.js" in text
    assert '"disable-extension": { type: "string[]"' in text
    assert '"force-disable-user-env": { type: "boolean"' in text
    assert "build_vsix.py" in text
    assert "COPY src/plugins/training/training-workspace/extension /opt/tenon/extension" in text
    assert "/usr/lib/code-server/lib/vscode/extensions/tenon-workspace-control" in text
    assert "package.nls.zh-cn.json" in text
    assert "package.nls.zh-hans.json" in text
    assert "bundle.l10n.zh-hans.json" in text
    assert "media/workspace-control.svg" in text
    assert "cd /opt/tenon/extension" in text
    assert "tenon-workspace-control.builtin.sha256" in text
    assert "sha256sum package.json dist/extension.js dist/trainingConsole.js dist/trainingSubmissionAttempt.js" in text
    path = "/usr/lib/code-server/lib/vscode/extensions/tenon-workspace-control/dist/trainingSubmissionAttempt.js"
    assert "install -m 0444 /opt/tenon/extension/dist/trainingSubmissionAttempt.js" in text and path in text
    assert "--check /opt/tenon/extension/dist/trainingSubmissionAttempt.js" in text
    assert f"cmp /opt/tenon/extension/dist/trainingSubmissionAttempt.js {path}" in text
    assert "sha256sum -c /opt/tenon/extensions/tenon-workspace-control.builtin.sha256" in text
    for asset in ("dist/trainingSse.js", "media/training-log-terminal.js", "media/training-log-terminal.css",
                  "media/vendor/xterm-5.5.0.js", "media/vendor/xterm-5.5.0.css",
                  "media/vendor/xterm-5.5.0.LICENSE.txt", "media/vendor/xterm-addon-fit-0.10.0.js",
                  "media/vendor/xterm-addon-fit-0.10.0.LICENSE.txt", "media/vendor/manifest.json"):
        assert "/opt/tenon/extension/" + asset in text

    assert "HEALTHCHECK" in text
    assert "http://127.0.0.1:8080/healthz" in text
    assert "src/plugins/training/training-workspace/python/workspace_runtime_agent/egress_proxy.py" in text
    assert "/opt/tenon/bin/workspace-egress-proxy" in text
    assert "/opt/tenon/bin/workspace-git-ssh-proxy" in text
    assert "/opt/tenon/bin/workspace-git-ssh" in text
    assert "/opt/tenon/bin/workspace-git-bootstrap" in text
    assert "/opt/tenon/bin/workspace-configure-language-models" in text
    assert "/opt/tenon/bin/workspace-configure-language-pack" in text
    assert "/opt/tenon/bin/workspace-install-managed-extensions" in text
    assert "nss_wrapper" in text
    assert "libnss_wrapper.so" in text
    assert "COPY --from=code-server-upstream /usr/lib/*/libnss_wrapper.so" in text
    assert "libnss-wrapper" in text
    assert "passwd.template" in text
    assert "group.template" in text
    assert "privileged" not in text.lower()
    assert "CODE_SERVER_ZH_HANS_VERSION=1.148.2026121910" in text
    assert "CODE_SERVER_ZH_HANS_SHA256=0b75ffd83c72e0a0c4e5d9eea624c0dcdbc07b5c53c975de034e80ecaa125ffd" in text
    assert "vscode-language-pack-zh-hans" in text
    assert "build-zh-hans-nls" in text
    assert "CODE_SERVER_NODE_VERSION=24.24.0" in text
    assert "CODE_SERVER_NODE_X64_SHA256=e18f625c59096773a08eabc889e41a9b44a265478ca3ad36441b66f8216dde17" in text
    assert "CODE_SERVER_NODE_ARM64_SHA256=1d72b6c0f94bed300f455af7a57c373b1b899cf6768c51176b336a200db5de31" in text
    assert "https://registry.npmjs.org/tar/-/tar-8.0.2.tgz" in text
    assert "tenon-nss-probe" in text
    assert "libnss-wrapper=1.1.16-1" in text
    assert 'createHash("sha512")' in text
    assert "tar-8.0.2.tgz" in text
    assert "undici-7.30.1.tgz" in text
    assert "ws-8.23.0.tgz" in text
    assert "zod-4.6.6.tgz" in text
    assert "git-lfs=3.8.1-r5" in text
    assert "openssh-client=10.6_p2-r0" in text
    assert "security-runtime-preflight.mjs" in text
    assert "libacl1=2.4.0-r6" in text
    assert "COPY --from=code-server-upstream /lib/*/libacl.so.1" not in text
    assert "nls.messages.zh-cn.js" in text
    assert "tenon-workspace-disconnect.js" in text
    assert "\\t<script" not in text


def test_entrypoint_uses_explicit_writable_mounts_and_fixed_security_flags():
    text = ENTRYPOINT.read_text(encoding="utf-8")

    assert "SM_WORKSPACE_DIR" in text
    assert "SM_CODE_SERVER_USER_DATA_DIR" in text
    assert "SM_CODE_SERVER_EXTENSIONS_DIR" in text
    assert "language_pack_target" in text
    assert "/opt/tenon/etc/zh-hans-version" in text
    assert "workspace-configure-language-pack" in text
    assert 'document["locale"] = "zh-cn"' in text
    assert 'cp -R "$language_pack_source" "$language_pack_target"' in text
    assert 'cp -a "$language_pack_source" "$language_pack_target"' not in text
    assert "SM_WORKSPACE_HOME" in text
    assert "SM_WORKSPACE_RUNTIME_DIR" in text
    assert "SM_WORKSPACE_CAPABILITY_FILE" in text
    assert "SM_WORKSPACE_GIT_PRIVATE_KEY_FILE" in text
    assert "SM_WORKSPACE_GIT_KNOWN_HOSTS_FILE" in text
    assert "SM_RUNTIME_IDLE_TIMEOUT_SECONDS" in text
    assert "--auth none" in text
    assert "--locale zh-cn" in text
    assert "--disable-telemetry" in text
    assert "--disable-update-check" in text
    assert "--disable-extension GitHub.copilot-chat" not in text
    assert "--force-disable-user-env" in text
    assert "export SHELL=/bin/bash" in text
    assert "export USER=coder" in text
    assert "export LOGNAME=coder" in text
    assert "--config" in text
    assert "--idle-timeout-seconds" in text
    assert "--user-data-dir" in text
    assert "--extensions-dir" in text
    assert "tenon-workspace-control.builtin.sha256" in text
    assert "platform_extension_target" not in text
    assert 'cp "$platform_extension_dir' not in text
    assert "--install-extension" not in text
    assert "--list-extensions" not in text
    assert "--base-path" not in text
    assert text.index("workspace-install-managed-extensions") < text.rindex("workspace-configure-language-pack")
    assert "git config --global --unset-all credential.helper" in text
    wrapper = GIT_SSH_WRAPPER.read_text(encoding="utf-8")
    assert "StrictHostKeyChecking=yes" in wrapper
    assert "IdentitiesOnly=yes" in wrapper
    assert 'if [ -n "${NSS_WRAPPER_PASSWD:-}" ] && [ -n "${NSS_WRAPPER_GROUP:-}" ]; then' in wrapper
    assert "export LD_PRELOAD=/usr/lib/libnss_wrapper.so" in wrapper
    assert "GIT_TERMINAL_PROMPT=0" in text
    assert "SM_WORKSPACE_GIT_AUTHOR_NAME" in text
    assert "SM_WORKSPACE_GIT_AUTHOR_EMAIL" in text
    assert "git config --global user.name" in text
    assert "git config --global user.email" in text
    assert "python3 /opt/tenon/bin/workspace-git-bootstrap" in text
    assert "python3 /opt/tenon/bin/workspace-configure-language-models" in text
    assert "python3 /opt/tenon/bin/workspace-install-managed-extensions" in text
    assert "export GIT_SSH=/opt/tenon/bin/workspace-git-ssh" in text
    assert "export GIT_SSH_VARIANT=ssh" in text
    assert "SSL_CERT_FILE" in text
    assert "http.sslCAInfo" in text
    assert "/run/secrets/panel-public-ca.pem" in text
    assert "sslVerify false" not in text
    assert "LD_PRELOAD" in text
    assert "NSS_WRAPPER_PASSWD" in text
    assert "NSS_WRAPPER_GROUP" in text
    assert 'nss_dir="$workspace_home/.nss"' in text
    assert "/opt/tenon/etc/passwd.template" in text
    assert "/opt/tenon/etc/group.template" in text
    assert all(word not in text.lower() for word in ("sudo", "chown", "chmod 777", "fixuid"))


def test_nss_wrapper_templates_carry_placeholders_without_secrets():
    passwd = PASSWD_TEMPLATE.read_text(encoding="utf-8")
    group = GROUP_TEMPLATE.read_text(encoding="utf-8")
    assert "__UID__" in passwd
    assert "__GID__" in passwd
    assert "__HOME__" in passwd
    assert "__GID__" in group
    assert all("__UID__" not in line for line in group.splitlines())
    assert all(line.count(":") >= 4 for line in passwd.splitlines())
    assert all(line.count(":") >= 3 for line in group.splitlines())
    combined = (passwd + group).lower()
    assert "token" not in combined
    assert "secret" not in combined
    assert "password" not in combined


def test_image_scripts_are_executable_and_do_not_embed_secrets():
    assert ENTRYPOINT.stat().st_mode & 0o111
    assert GIT_BOOTSTRAP.stat().st_mode & 0o111
    combined = ENTRYPOINT.read_text(encoding="utf-8")
    assert "workspace-capability-token" not in combined
    assert "oauth-token" not in combined
    assert "SM_RUNTIME_CREDENTIAL_BROKER_URL" not in combined
    assert EGRESS_PROXY.is_file()
    assert GIT_SSH_PROXY.is_file()
    assert GIT_SSH_WRAPPER.is_file()
    assert MANAGED_EXTENSIONS.is_file()
    assert LANGUAGE_MODELS.is_file()
    assert LANGUAGE_PACK.is_file()
    assert LANGUAGE_MODELS.stat().st_mode & 0o111
    assert "Proxy-Authorization" not in GIT_SSH_PROXY.read_text(encoding="utf-8")
    assert "ProxyCommand=/opt/tenon/bin/workspace-git-ssh-proxy %h %p" in (
        GIT_SSH_WRAPPER.read_text(encoding="utf-8")
    )
    assert "Proxy-Authorization" not in EGRESS_PROXY.read_text(encoding="utf-8")


def test_workspace_disconnect_overlay_replaces_code_server_reconnect_modal_with_panel_handoff():
    text = DISCONNECT_OVERLAY.read_text(encoding="utf-8")

    assert "monaco-dialog-modal-block" in text
    assert "Reconnect Now" not in text
    assert "工作区已关闭" in text
    assert "返回面板" in text
    assert "panel_url" in text
    assert "window.location.assign(panelUrl)" in text
    assert "MutationObserver" in text
    assert "tenon-workspace-lifecycle-ended" in text
    assert "tenon-workspace-reconnect-dialog" in text
    assert "display: none !important" in text
    assert "node.hidden = true" in text
    assert "node.inert = true" in text
    assert "tenon-panel-dark" in text
    assert "tenon-panel-light" in text
    assert "innerHTML" in text
    assert "./_tenon/lifecycle" in text
    assert "response.status !== 410" in text
    assert "panel_url" in text
    assert "PANEL_WORKSPACE_PATH" not in text


def test_zh_hans_nls_builder_fails_closed_for_invalid_metadata():
    text = ZH_HANS_NLS_BUILDER.read_text(encoding="utf-8")

    assert "zip(module_keys, defaults, strict=True)" in text
    assert "VS Code NLS message set is unexpectedly incomplete" in text
    assert "globalThis._VSCODE_NLS_MESSAGES" in text


@pytest.mark.parametrize("old_profile", [False, True])
def test_language_pack_registry_exposes_the_immutable_workspace_control_bundle(tmp_path, old_profile):
    spec = importlib.util.spec_from_file_location("workspace_language_pack", LANGUAGE_PACK)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)

    user_data = tmp_path / "user-data"
    language_pack = tmp_path / "extensions" / "ms-ceintl.vscode-language-pack-zh-hans-1.0.0"
    control_extension = tmp_path / "control"
    (language_pack / "translations" / "extensions").mkdir(parents=True)
    (control_extension / "l10n").mkdir(parents=True)
    core_translation = language_pack / "translations" / "main.i18n.json"
    core_translation.write_text('{"contents":{}}', encoding="utf-8")
    (language_pack / "package.json").write_text(json.dumps({
        "version": "1.0.0",
        "contributes": {"localizations": [{
            "languageId": "zh-cn",
            "localizedLanguageName": "中文(简体)",
            "translations": [{"id": "vscode", "path": "./translations/main.i18n.json"}],
        }]},
    }), encoding="utf-8")
    bundle = {"End workspace": "结束工作区"}
    package = {"command.submitTraining.title": "工作区：提交训练任务"}
    (control_extension / "l10n" / "bundle.l10n.zh-cn.json").write_text(json.dumps(bundle), encoding="utf-8")
    (control_extension / "package.nls.zh-cn.json").write_text(json.dumps(package), encoding="utf-8")
    (control_extension / "package.nls.json").write_text(json.dumps({"command.submitTraining.title": "Workspace: Submit Training"}), encoding="utf-8")
    user_data.mkdir()
    settings = user_data / "settings.json"
    settings.write_bytes(b'{"editor.fontSize": 14}')
    if old_profile:
        legacy = language_pack / "translations" / "extensions" / "tenon.tenon-workspace-control.i18n.json"
        legacy.write_text(json.dumps({"contents": {"bundle": bundle}}), encoding="utf-8")
        old_mapping = {"vscode": str(core_translation), "tenon.tenon-workspace-control": str(legacy)}
        (user_data / "languagepacks.json").write_text(json.dumps({"zh-cn": {"translations": old_mapping}, "fr": {"custom": True}}), encoding="utf-8")
        cache = user_data / "extensions.builtin.zh-cn.cache"
        cache.write_text(json.dumps({"input": {"translations": old_mapping}, "result": []}), encoding="utf-8")
        old_cache = cache.read_bytes()

    module.configure(user_data_dir=user_data, language_pack_dir=language_pack, control_extension_dir=control_extension)
    registry = json.loads((user_data / "languagepacks.json").read_text(encoding="utf-8"))
    translations = registry["zh-cn"]["translations"]
    bundle_path = Path(translations["tenon.tenon-workspace-control"])
    assert translations["vscode"] == str(core_translation)
    assert json.loads(bundle_path.read_text(encoding="utf-8")) == {"contents": {"package": package, "bundle": bundle}}
    assert settings.read_bytes() == b'{"editor.fontSize": 14}'
    assert core_translation.read_bytes() == b'{"contents":{}}'
    if old_profile:
        assert translations != old_mapping  # VS Code scanner's normal input cache invalidation.
        assert cache.read_bytes() == old_cache
        assert registry["fr"] == {"custom": True}
        assert json.loads(legacy.read_text()) == {"contents": {"bundle": bundle}}
    module.configure(user_data_dir=user_data, language_pack_dir=language_pack, control_extension_dir=control_extension)
    assert json.loads((user_data / "languagepacks.json").read_text()) == registry



@pytest.mark.parametrize("old_profile", [False, True])
def test_language_pack_hash_invalidates_old_translation_map_cache(tmp_path, old_profile):
    spec = importlib.util.spec_from_file_location("workspace_nls_cache", LANGUAGE_PACK)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    data = tmp_path / "user-data"
    pack = tmp_path / "pack"
    control = tmp_path / "control"
    (pack / "translations" / "extensions").mkdir(parents=True)
    (control / "l10n").mkdir(parents=True)
    core = pack / "translations" / "main.i18n.json"
    core.write_text('{"contents":{}}')
    manifest = {"version": "1.0.0", "contributes": {"localizations": [{"languageId": "zh-cn", "translations": [{"id": "vscode", "path": "./translations/main.i18n.json"}]}]}}
    (pack / "package.json").write_text(json.dumps(manifest))
    package_path = control / "package.nls.zh-cn.json"
    package = {"command.submitTraining.title": "工作区：提交训练任务"}
    bundle = {"End workspace": "结束工作区"}
    package_path.write_text(json.dumps(package)); (control / "package.nls.json").write_text(json.dumps({"command.submitTraining.title": "Workspace: Submit Training"}))
    (control / "l10n" / "bundle.l10n.zh-cn.json").write_text(json.dumps(bundle))
    old_hash = hashlib.md5(b"ms-ceintl.vscode-language-pack-zh-hans1.0.0", usedforsecurity=False).hexdigest()
    old_clp = data / "clp" / f"{old_hash}.zh-cn" / "tcf.json"
    if old_profile:
        old_clp.parent.mkdir(parents=True)
        legacy_target = pack / "translations" / "extensions" / "tenon.tenon-workspace-control.i18n.json"
        legacy_target.write_text(json.dumps({"contents": {"bundle": bundle}}))
        stale = {"vscode": str(core), "tenon.tenon-workspace-control": str(legacy_target)}
        old_clp.write_text(json.dumps(stale))
        saved_cache = old_clp.read_bytes()
        # v4 registry already has correct content-addressed map, but clp hash
        # was unchanged and NLS resolve continued using its previous tcf file.
        payload = {"contents": {"package": package, "bundle": bundle}}
        current_hash = hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        current_target = pack / "translations" / "extensions" / f"tenon.tenon-workspace-control.{current_hash}.i18n.json"
        current_target.write_text(json.dumps(payload))
        (data / "languagepacks.json").write_text(json.dumps({"zh-cn": {"hash": old_hash, "translations": {"vscode": str(core), "tenon.tenon-workspace-control": str(current_target)}}, "fr": {"custom": True}}))
    module.configure(user_data_dir=data, language_pack_dir=pack, control_extension_dir=control)
    registry = json.loads((data / "languagepacks.json").read_text()); zh = registry["zh-cn"]
    assert zh["hash"] != old_hash and len(zh["hash"]) == 32
    assert zh["translations"]["vscode"] == str(core)
    assert json.loads(Path(zh["translations"]["tenon.tenon-workspace-control"]).read_text())["contents"]["package"] == package
    assert not (data / "clp" / f"{zh['hash']}.zh-cn" / "tcf.json").exists()
    if old_profile:
        assert old_clp.read_bytes() == saved_cache and registry["fr"] == {"custom": True}
        assert zh["translations"]["tenon.tenon-workspace-control"] == str(current_target)
    module.configure(user_data_dir=data, language_pack_dir=pack, control_extension_dir=control)
    assert json.loads((data / "languagepacks.json").read_text()) == registry
    package_path.write_text(json.dumps({"command.submitTraining.title": "工作区：开始训练"}))
    module.configure(user_data_dir=data, language_pack_dir=pack, control_extension_dir=control)
    changed = json.loads((data / "languagepacks.json").read_text())["zh-cn"]
    assert changed["hash"] != zh["hash"]
    assert changed["translations"]["tenon.tenon-workspace-control"] != zh["translations"]["tenon.tenon-workspace-control"]

def test_image_uses_an_atomic_custom_endpoint_and_immutable_control_extension():
    dockerfile = DOCKERFILE.read_text(encoding="utf-8")
    entrypoint = ENTRYPOINT.read_text(encoding="utf-8")
    assert "configure_language_models.py" in dockerfile
    assert "workspace-configure-language-models" in entrypoint
    assert "/opt/tenon/extension" in dockerfile


def test_language_model_config_reconciles_only_the_managed_custom_endpoint(tmp_path):
    capability = tmp_path / "inference-capability"
    capability.write_text("a" * 43, encoding="ascii")
    capability.chmod(0o400)
    target = tmp_path / "user-data" / "User" / "chatLanguageModels.json"
    target.parent.mkdir(parents=True)
    target.write_text(json.dumps([{
        "name": "Personal", "vendor": "customendpoint", "apiKey": "personal-key", "models": [],
    }, {
        "name": "Tenon Workspace", "vendor": "customendpoint", "apiKey": "stale", "models": [],
    }]), encoding="utf-8")
    environment = {
        "SM_CODE_SERVER_USER_DATA_DIR": str(tmp_path / "user-data"),
        "SM_WORKSPACE_INFERENCE_CAPABILITY_FILE": str(capability),
        "SM_WORKSPACE_INFERENCE_ENDPOINT": "http://sm-inference-broker:8181/v1/workspaces/123e4567-e89b-42d3-a456-426614174000",
        "SM_WORKSPACE_INFERENCE_MODELS_JSON": json.dumps([{
            "id": "gpt-4.1-mini", "name": "gpt-4.1-mini",
            "url": "http://sm-inference-broker:8181/v1/workspaces/123e4567-e89b-42d3-a456-426614174000/chat/completions",
            "apiType": "chat-completions", "maxInputTokens": 32768, "maxOutputTokens": 8192,
        }]),
    }
    subprocess.run([sys.executable, str(LANGUAGE_MODELS)], check=True, env=environment)
    providers = json.loads(target.read_text(encoding="utf-8"))
    assert [item["name"] for item in providers] == ["Personal", "Tenon Workspace"]
    managed = providers[-1]
    assert managed["vendor"] == "customendpoint"
    assert managed["apiKey"] == "a" * 43
    assert managed["models"][0]["toolCalling"] is True
    assert managed["models"][0]["url"].endswith("/chat/completions")
    assert target.stat().st_mode & 0o777 == 0o600


def test_language_model_config_removes_stale_managed_provider_without_inference(tmp_path):
    capability = tmp_path / "inference-capability"
    capability.write_text("a" * 43, encoding="ascii")
    capability.chmod(0o400)
    target = tmp_path / "user-data" / "User" / "chatLanguageModels.json"
    target.parent.mkdir(parents=True)
    target.write_text(json.dumps([
        {"name": "Personal", "vendor": "customendpoint", "apiKey": "personal-key", "models": []},
        {"name": "Tenon Workspace", "vendor": "customendpoint", "apiKey": "expired", "models": []},
    ]), encoding="utf-8")
    subprocess.run([sys.executable, str(LANGUAGE_MODELS)], check=True, env={
        "SM_CODE_SERVER_USER_DATA_DIR": str(tmp_path / "user-data"),
        # This file is mounted for every Workspace.  It must not make an
        # otherwise inference-free Workspace fail startup or retain stale UI.
        "SM_WORKSPACE_INFERENCE_CAPABILITY_FILE": str(capability),
    })
    assert json.loads(target.read_text(encoding="utf-8")) == [
        {"name": "Personal", "vendor": "customendpoint", "apiKey": "personal-key", "models": []},
    ]


def _load_managed_extensions_module():
    spec = importlib.util.spec_from_file_location("workspace_managed_extensions_test", MANAGED_EXTENSIONS)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_managed_extension_installer_verifies_digest_and_signature_before_code_server_install(tmp_path, monkeypatch):
    from types import SimpleNamespace

    module = _load_managed_extensions_module()
    root = tmp_path / "keys"
    root.mkdir()
    key = root / "company.pem"
    key.write_text("public-key", encoding="utf-8")
    key.chmod(0o400)
    artifact_source, signature_source = tmp_path / "extension.vsix", tmp_path / "extension.vsix.sig"
    with ZipFile(artifact_source, "w") as archive:
        archive.writestr("extension/package.json", "{}")
    signature_source.write_bytes(b"signature")
    digest = hashlib.sha256(artifact_source.read_bytes()).hexdigest()
    calls: list[list[str]] = []
    monkeypatch.setattr(module, "_PUBLIC_KEY_ROOT", root)

    def download(url, destination, **_kwargs):
        destination.write_bytes(artifact_source.read_bytes() if url.endswith(".vsix") else signature_source.read_bytes())

    monkeypatch.setattr(module, "_download", download)
    monkeypatch.setattr(module.subprocess, "run", lambda argv, **_kwargs: calls.append(argv) or SimpleNamespace(returncode=0))
    module._install({
        "extension_id": "vendor.safe", "version": "1.2.3", "sha256": digest,
        "artifact_url": "https://objects.example.test/extension.vsix",
        "signature_url": "https://objects.example.test/extension.vsix.sig",
        "public_key_path": str(key),
    }, extensions_dir=tmp_path, code_server="code-server")
    assert calls[0][:4] == ["openssl", "pkeyutl", "-verify", "-pubin"]
    assert calls[1][0] == "code-server"
    assert "--install-extension" in calls[1]


def test_managed_extension_manifest_rejects_an_arbitrary_download_url(tmp_path, monkeypatch):
    module = _load_managed_extensions_module()
    monkeypatch.setattr(module, "_PUBLIC_KEY_ROOT", tmp_path)
    with pytest.raises(module.ExtensionInstallError, match="artifact_url"):
        module._entries('[{"extension_id":"vendor.safe","version":"1.2.3","sha256":"' + "a" * 64 + '","artifact_url":"http://evil.example.test/a","signature_url":"https://objects.example.test/a.sig","public_key_path":"' + str(tmp_path / "company.pem") + '"}]')


def test_managed_extension_target_set_replaces_revoked_extensions_and_writes_applied_receipt(tmp_path, monkeypatch):
    module = _load_managed_extensions_module()
    extensions_dir = tmp_path / "extensions"
    extensions_dir.mkdir()
    (extensions_dir / "vendor.old-1.0.0").mkdir()
    (extensions_dir / "vendor.old-1.0.0" / "package.json").write_text(json.dumps({"publisher": "vendor", "name": "old"}), encoding="utf-8")
    (extensions_dir / module._RECEIPT_FILENAME).write_text(json.dumps({
        "schema_version": 1, "state": "applied", "manifest_revision": 8,
        "applied_at": "2026-08-09T00:00:00+00:00",
        "extensions": [{"extension_id": "vendor.old", "version": "1.0.0", "sha256": "d" * 64}],
    }), encoding="utf-8")
    calls: list[tuple[str, Path]] = []

    def fake_install(entry, *, extensions_dir, code_server):
        calls.append((entry["extension_id"], extensions_dir))
        target = extensions_dir / "vendor.safe-1.2.3"
        target.mkdir()
        (target / "package.json").write_text("new", encoding="utf-8")

    monkeypatch.setattr(module, "_install", fake_install)
    monkeypatch.setenv("SM_CODE_SERVER_EXTENSIONS_DIR", str(extensions_dir))
    monkeypatch.setenv("SM_WORKSPACE_EXTENSION_MANIFEST_REVISION", "9")
    monkeypatch.setenv("SM_WORKSPACE_EXTENSION_MANIFEST_JSON", json.dumps([{
        "extension_id": "vendor.safe", "version": "1.2.3", "sha256": "a" * 64,
        "artifact_url": "https://objects.example.test/safe.vsix",
        "signature_url": "https://objects.example.test/safe.vsix.sig",
        "public_key_path": "/run/secrets/workspace-extension-keys/company.pem",
        "installation_id": "installation-1",
    }]))

    assert module.install_from_environment() == 1
    assert not (extensions_dir / "vendor.old-1.0.0").exists()
    assert (extensions_dir / "vendor.safe-1.2.3" / "package.json").read_text(encoding="utf-8") == "new"
    receipt = module.read_application_receipt(extensions_dir / module._RECEIPT_FILENAME)
    assert receipt["state"] == "applied"
    assert receipt["manifest_revision"] == 9
    assert receipt["extensions"] == [{
        "extension_id": "vendor.safe", "installation_id": "installation-1",
        "sha256": "a" * 64, "version": "1.2.3",
    }]
    assert calls and calls[0][1] != extensions_dir


def test_managed_extension_target_set_rolls_back_when_new_target_is_corrupt(tmp_path, monkeypatch):
    module = _load_managed_extensions_module()
    extensions_dir = tmp_path / "extensions"
    extensions_dir.mkdir()
    sentinel = extensions_dir / "vendor.old-1.0.0" / "package.json"
    sentinel.parent.mkdir()
    sentinel.write_text("trusted-old", encoding="utf-8")

    def corrupt_install(*_args, extensions_dir, **_kwargs):
        (extensions_dir / "vendor.safe-1.2.3").write_text("not-a-directory", encoding="utf-8")

    monkeypatch.setattr(module, "_install", corrupt_install)
    monkeypatch.setenv("SM_CODE_SERVER_EXTENSIONS_DIR", str(extensions_dir))
    monkeypatch.setenv("SM_WORKSPACE_EXTENSION_MANIFEST_JSON", json.dumps([{
        "extension_id": "vendor.safe", "version": "1.2.3", "sha256": "a" * 64,
        "artifact_url": "https://objects.example.test/safe.vsix",
        "signature_url": "https://objects.example.test/safe.vsix.sig",
        "public_key_path": "/run/secrets/workspace-extension-keys/company.pem",
    }]))

    with pytest.raises(module.ExtensionInstallError, match="target is corrupt"):
        module.install_from_environment()
    assert sentinel.read_text(encoding="utf-8") == "trusted-old"
    assert not list(tmp_path.glob(".extensions.rollback-*"))


def test_managed_extension_empty_target_is_a_real_reconcile_on_restart(tmp_path, monkeypatch):
    module = _load_managed_extensions_module()
    extensions_dir = tmp_path / "extensions"
    extensions_dir.mkdir()
    (extensions_dir / "vendor.old-1.0.0").mkdir()
    (extensions_dir / "vendor.old-1.0.0" / "package.json").write_text(json.dumps({"publisher": "vendor", "name": "old"}), encoding="utf-8")
    (extensions_dir / module._RECEIPT_FILENAME).write_text(json.dumps({
        "schema_version": 1, "state": "applied", "manifest_revision": 9,
        "applied_at": "2026-08-09T00:00:00+00:00",
        "extensions": [{"extension_id": "vendor.old", "version": "1.0.0", "sha256": "d" * 64}],
    }), encoding="utf-8")
    monkeypatch.setenv("SM_CODE_SERVER_EXTENSIONS_DIR", str(extensions_dir))
    monkeypatch.setenv("SM_WORKSPACE_EXTENSION_MANIFEST_REVISION", "10")
    monkeypatch.setenv("SM_WORKSPACE_EXTENSION_MANIFEST_JSON", "[]")

    assert module.install_from_environment() == 0
    assert not (extensions_dir / "vendor.old-1.0.0").exists()
    receipt = module.read_application_receipt(extensions_dir / module._RECEIPT_FILENAME)
    assert receipt["state"] == "applied"
    assert receipt["extensions"] == []


def test_managed_extension_reconcile_works_when_only_extensions_mount_is_writable(tmp_path, monkeypatch):
    module = _load_managed_extensions_module()
    extensions_dir = tmp_path / "extensions"
    extensions_dir.mkdir()

    def fake_install(entry, *, extensions_dir, code_server):
        target = extensions_dir / f"{entry['extension_id']}-{entry['version']}"
        target.mkdir()
        (target / "package.json").write_text(
            json.dumps({"publisher": "vendor", "name": "safe"}), encoding="utf-8"
        )

    monkeypatch.setattr(module, "_install", fake_install)
    real_access = module.os.access

    def access(path, mode):
        if Path(path) == extensions_dir.parent and mode & module.os.W_OK:
            return False
        return real_access(path, mode)

    monkeypatch.setattr(module.os, "access", access)
    monkeypatch.setenv("SM_CODE_SERVER_EXTENSIONS_DIR", str(extensions_dir))
    monkeypatch.setenv("SM_WORKSPACE_EXTENSION_MANIFEST_REVISION", "11")
    monkeypatch.setenv("SM_WORKSPACE_EXTENSION_MANIFEST_JSON", json.dumps([{
        "extension_id": "vendor.safe", "version": "1.2.3", "sha256": "a" * 64,
        "artifact_url": "https://objects.example.test/safe.vsix",
        "signature_url": "https://objects.example.test/safe.vsix.sig",
        "public_key_path": "/run/secrets/workspace-extension-keys/company.pem",
    }]))

    assert module.install_from_environment() == 1
    assert (extensions_dir / "vendor.safe-1.2.3" / "package.json").is_file()
    assert module.read_application_receipt(extensions_dir / module._RECEIPT_FILENAME)["manifest_revision"] == 11


def test_managed_extension_reconcile_preserves_valid_user_extension(tmp_path, monkeypatch):
    module = _load_managed_extensions_module()
    extensions_dir = tmp_path / "extensions"
    user_extension = extensions_dir / "user.tool-1.0.0"
    user_extension.mkdir(parents=True)
    (user_extension / "package.json").write_text(
        json.dumps({"publisher": "user", "name": "tool"}), encoding="utf-8"
    )
    monkeypatch.setenv("SM_CODE_SERVER_EXTENSIONS_DIR", str(extensions_dir))
    monkeypatch.setenv("SM_WORKSPACE_EXTENSION_MANIFEST_JSON", "[]")

    assert module.install_from_environment() == 0
    assert (extensions_dir / "user.tool-1.0.0" / "package.json").exists()


def _load_git_bootstrap_module():
    spec = importlib.util.spec_from_file_location(
        "workspace_git_bootstrap_test",
        GIT_BOOTSTRAP,
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_git_remote_retry_recovers_timed_out_child_without_extending_budget(tmp_path, monkeypatch):
    bootstrap = _load_git_bootstrap_module()
    config = bootstrap.GitBootstrapConfig(tmp_path, "remote", "main")
    now = [0.0]
    seen = []
    monkeypatch.setattr(bootstrap.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(bootstrap.time, "sleep", lambda seconds: now.__setitem__(0, now[0] + seconds))
    def run(config, *args, check, timeout_seconds):
        seen.append(timeout_seconds)
        if len(seen) == 1:
            now[0] += timeout_seconds
            raise bootstrap.GitBootstrapTimeout("timed out")
        return subprocess.CompletedProcess(args, 0, stdout="ready", stderr="")
    monkeypatch.setattr(bootstrap, "_run", run)
    assert bootstrap._retry(config, ("ls-remote", "origin"), "deadline").stdout == "ready"
    assert seen == [20, 20] and now[0] == 22
    seen.clear(); now[0] = 0
    monkeypatch.setattr(bootstrap, "_TIMEOUT_SECONDS", 21.0)
    def always_timeout(config, *args, check, timeout_seconds):
        seen.append(timeout_seconds); now[0] += timeout_seconds
        raise bootstrap.GitBootstrapTimeout("timed out")
    monkeypatch.setattr(bootstrap, "_run", always_timeout)
    with pytest.raises(bootstrap.GitBootstrapError, match="deadline"):
        bootstrap._retry(config, ("fetch", "origin"), "deadline")
    assert seen == [20] and now[0] == 21


def test_git_bootstrap_checks_out_existing_remote_branch_before_ide_start(tmp_path):
    bootstrap = _load_git_bootstrap_module()
    remote = tmp_path / "remote.git"
    seed = tmp_path / "seed"
    workspace = tmp_path / "workspace"
    subprocess.run(["git", "init", "--bare", str(remote)], check=True)
    subprocess.run(["git", "init", "-b", "main", str(seed)], check=True)
    subprocess.run(["git", "-C", str(seed), "config", "user.name", "Test User"], check=True)
    subprocess.run(["git", "-C", str(seed), "config", "user.email", "test@example.test"], check=True)
    (seed / "README.md").write_text("# Seed\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(seed), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(seed), "commit", "-m", "seed"], check=True)
    subprocess.run(["git", "-C", str(seed), "remote", "add", "origin", str(remote)], check=True)
    subprocess.run(["git", "-C", str(seed), "push", "-u", "origin", "main"], check=True)
    workspace.mkdir()

    bootstrap.bootstrap(
        bootstrap.GitBootstrapConfig(
            root=workspace,
            remote=str(remote),
            branch="main",
        )
    )

    assert (workspace / "README.md").read_text(encoding="utf-8") == "# Seed\n"
    assert subprocess.run(
        ["git", "-C", str(workspace), "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip() == "origin/main"


def test_bound_origin_restores_push_without_losing_local_changes(tmp_path):
    bootstrap = _load_git_bootstrap_module()
    root = tmp_path / "code"
    target = tmp_path / "bound.git"
    subprocess.run(["git", "init", "--bare", str(target)], check=True)
    subprocess.run(["git", "init", "-b", "main", str(root)], check=True)

    def git(*args):
        return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True).stdout.strip()

    git("remote", "add", "origin", str(target))
    git("remote", "set-url", "--push", "origin", str(tmp_path / "old.git"))
    git("remote", "add", "origin-previous", str(tmp_path / "other.git"))
    git("config", "branch.main.pushRemote", "origin-previous")
    git("-c", "user.name=Test", "-c", "user.email=test@example.test", "commit", "--allow-empty", "-m", "local")
    (root / "train.py").write_text("pending")
    git("add", "train.py")
    (root / "train.py").write_text("editing")
    status = git("status", "--porcelain")
    config = bootstrap.GitBootstrapConfig(root=root, remote=str(target), branch="main")
    bootstrap.bootstrap(config)
    bootstrap.bootstrap(config)
    assert git("remote").splitlines() == ["origin", "origin-previous", "origin-previous-2"]
    assert git("remote", "get-url", "--push", "origin-previous-2") == str(tmp_path / "old.git")
    assert git("status", "--porcelain") == status
    git("push")
    assert git("ls-remote", "origin", "refs/heads/main").split()[0] == git("rev-parse", "HEAD")


def test_git_resume_fetch_only_updates_bound_tracking_ref_and_preserves_all_user_work(tmp_path):
    bootstrap = _load_git_bootstrap_module()
    remote, seed, local = (tmp_path / item for item in ("remote.git", "seed", "local"))

    def git(root, *args, check=True):
        return subprocess.run(
            ["git", "-C", str(root), *args], check=check, capture_output=True, text=True,
        )

    subprocess.run(["git", "init", "--bare", str(remote)], check=True)
    subprocess.run(["git", "init", "-b", "main", str(seed)], check=True)
    git(seed, "config", "user.name", "Test")
    git(seed, "config", "user.email", "test@example.test")
    (seed / "README.md").write_text("initial\n")
    git(seed, "add", "README.md")
    git(seed, "commit", "-m", "initial")
    git(seed, "remote", "add", "origin", str(remote))
    git(seed, "push", "-u", "origin", "main")
    local.mkdir()
    config = bootstrap.GitBootstrapConfig(local, str(remote), "main")
    bootstrap.bootstrap(config)
    original = git(local, "rev-parse", "HEAD").stdout.strip()
    (seed / "remote.txt").write_text("different client's committed work\n")
    git(seed, "add", "remote.txt")
    git(seed, "commit", "-m", "external commit")
    git(seed, "push")
    newest = git(seed, "rev-parse", "HEAD").stdout.strip()

    # A competing editor changed files and has durable unpushed work.
    git(local, "config", "user.name", "Test")
    git(local, "config", "user.email", "test@example.test")
    (local / "local.txt").write_text("unpushed commit\n")
    git(local, "add", "local.txt")
    git(local, "commit", "-m", "local commit")
    (local / "README.md").write_text("staged change\n")
    git(local, "add", "README.md")
    (local / "README.md").write_text("unstaged change\n")
    (local / "draft.txt").write_text("untracked work\n")
    # A user-configured additional fetch refspec must not update another branch.
    git(local, "branch", "untouched", original)
    git(local, "config", "--add", "remote.origin.fetch", "+refs/heads/main:refs/heads/untouched")
    protected_paths = ["README.md", "draft.txt", "local.txt", ".git/index", ".git/FETCH_HEAD"]
    before = {rel: (local / rel).read_bytes() for rel in protected_paths}
    local_head = git(local, "rev-parse", "HEAD").stdout.strip()

    # Non-fast-forward protection is Git's normal behavior.
    push = git(local, "push", check=False)
    assert push.returncode != 0
    assert git(local, "rev-parse", "origin/main").stdout.strip() == original
    bootstrap.bootstrap(config)
    assert git(local, "rev-parse", "origin/main").stdout.strip() == newest
    assert git(local, "rev-parse", "HEAD").stdout.strip() == local_head
    assert git(local, "rev-parse", "untouched").stdout.strip() == original
    assert {rel: (local / rel).read_bytes() for rel in protected_paths} == before
    assert not (local / "remote.txt").exists()
    assert git(local, "rev-list", "--left-right", "--count", "HEAD...origin/main").stdout.split() == ["1", "1"]
    assert git(local, "merge", "--ff-only", "origin/main", check=False).returncode != 0

    # Test-only alternate remote history: a force-rewritten upstream is reflected
    # in the tracking ref only, not in any local branch or worktree/index file.
    git(seed, "checkout", "--detach", original)
    git(seed, "commit", "--allow-empty", "-m", "alternate remote history")
    rewritten = git(seed, "rev-parse", "HEAD").stdout.strip()
    git(seed, "push", "--force", "origin", "HEAD:main")
    before = {rel: (local / rel).read_bytes() for rel in protected_paths}
    bootstrap.bootstrap(config)
    assert git(local, "rev-parse", "origin/main").stdout.strip() == rewritten
    assert git(local, "rev-parse", "HEAD").stdout.strip() == local_head
    assert git(local, "rev-parse", "untouched").stdout.strip() == original
    assert {rel: (local / rel).read_bytes() for rel in protected_paths} == before


def test_git_resume_fetch_has_short_budget_and_redacted_best_effort_failure(tmp_path, monkeypatch, capsys):
    bootstrap = _load_git_bootstrap_module()
    config = bootstrap.GitBootstrapConfig(tmp_path, "ssh://git@fixture.invalid/repo/test.git", "main")
    calls = []
    def failure(config, *args, check, timeout_seconds):
        calls.append((args, check, timeout_seconds))
        raise bootstrap.GitBootstrapTimeout("private transport diagnostics")
    monkeypatch.setattr(bootstrap, "_run", failure)
    bootstrap._refresh_tracking_ref(config)
    assert len(calls) == 1
    args, check, timeout = calls[0]
    assert check is False and timeout <= 3
    assert "--no-write-fetch-head" in args and "--refmap=" in args
    assert args[-2:] == ("origin", "+refs/heads/main:refs/remotes/origin/main")
    captured = capsys.readouterr()
    assert "continuing with local work" in captured.err
    assert "private transport diagnostics" not in captured.err
    assert "fixture.invalid" not in captured.err


def test_git_bootstrap_uses_verified_mirror_and_fixed_commit_before_ide_start(tmp_path):
    bootstrap = _load_git_bootstrap_module()
    remote = tmp_path / "remote.git"
    seed = tmp_path / "seed"
    mirror = tmp_path / "git-mirror" / "repository"
    workspace = tmp_path / "workspace"
    subprocess.run(["git", "init", "--bare", str(remote)], check=True)
    subprocess.run(["git", "init", "-b", "main", str(seed)], check=True)
    subprocess.run(["git", "-C", str(seed), "config", "user.name", "Test User"], check=True)
    subprocess.run(["git", "-C", str(seed), "config", "user.email", "test@example.test"], check=True)
    (seed / "README.md").write_text("# Mirror\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(seed), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(seed), "commit", "-m", "mirror"], check=True)
    commit = subprocess.run(
        ["git", "-C", str(seed), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    subprocess.run(["git", "-C", str(seed), "remote", "add", "origin", str(remote)], check=True)
    subprocess.run(["git", "-C", str(seed), "push", "-u", "origin", "main"], check=True)
    mirror.parent.mkdir()
    subprocess.run(["git", "clone", "--mirror", str(remote), str(mirror)], check=True)
    workspace.mkdir()

    bootstrap.bootstrap(
        bootstrap.GitBootstrapConfig(
            root=workspace,
            remote=str(remote),
            branch="main",
            checkout_commit=commit,
            mirror=mirror,
        )
    )

    assert (workspace / "README.md").read_text(encoding="utf-8") == "# Mirror\n"
    assert (workspace / ".git" / "objects" / "info" / "alternates").read_text(
        encoding="utf-8"
    ).strip() == str(mirror / "objects")
    assert subprocess.run(
        ["git", "-C", str(workspace), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip() == commit


def test_git_bootstrap_refuses_to_overwrite_non_git_workspace_content(tmp_path):
    bootstrap = _load_git_bootstrap_module()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "do-not-overwrite.txt").write_text("preserve", encoding="utf-8")

    with pytest.raises(bootstrap.GitBootstrapError, match="non-empty"):
        bootstrap.bootstrap(
            bootstrap.GitBootstrapConfig(
                root=workspace,
                remote="ssh://git@git.workspace.example:443/team/repository.git",
                branch="main",
            )
        )


def test_native_process_explorer_and_default_dark_theme_are_pinned():
    text = DOCKERFILE.read_text(encoding="utf-8")
    assert "procps=4.0.8-r0" in text and "libproc-2-0=4.0.8-r0" in text
    assert "/usr/bin/ps -ax -o pid=,ppid=,pcpu=,pmem=,command=" in text
    patch = DOCKERFILE.parent / "apply_renderer_lifecycle.py"
    source = patch.read_text(encoding="utf-8")
    assert 'default:"Dark Modern",tags:[Dqe]' in source
    assert 'e.openEditor({resource:M8.RESOURCE,options:{pinned:!0,revealIfOpened:!0}})' in source
    assert "browser_digest = sha256(transformed[browser]" in source
