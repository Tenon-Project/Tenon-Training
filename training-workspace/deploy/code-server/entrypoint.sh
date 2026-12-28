#!/bin/sh
set -eu

# Legacy curated bases may lack LANG. Set the terminal's actual UTF-8
# locale independently of the Chinese editor interface (--locale zh-cn).
# Do not force LC_ALL or override an explicitly configured locale.
export LANG="${LANG:-C.UTF-8}"

workspace_dir=${SM_WORKSPACE_DIR:-/workspace/project}
workspace_home=${SM_WORKSPACE_HOME:-/workspace/home}
config_dir=${SM_CODE_SERVER_CONFIG_DIR:-/workspace/code-server/config}
user_data_dir=${SM_CODE_SERVER_USER_DATA_DIR:-/workspace/code-server/user-data}
extensions_dir=${SM_CODE_SERVER_EXTENSIONS_DIR:-/workspace/code-server/extensions}
runtime_dir=${SM_WORKSPACE_RUNTIME_DIR:-/workspace/runtime}
capability_file=${SM_WORKSPACE_CAPABILITY_FILE:-/run/secrets/workspace-capability}
inference_capability_file=${SM_WORKSPACE_INFERENCE_CAPABILITY_FILE:-/run/secrets/workspace-inference-capability}
panel_ca_file=/run/secrets/panel-public-ca.pem
git_private_key_file=${SM_WORKSPACE_GIT_PRIVATE_KEY_FILE:-/run/secrets/workspace-git/id_ed25519}
git_known_hosts_file=${SM_WORKSPACE_GIT_KNOWN_HOSTS_FILE:-/run/secrets/workspace-git/known_hosts}
idle_timeout=${SM_RUNTIME_IDLE_TIMEOUT_SECONDS:-2100}
git_author_name=${SM_WORKSPACE_GIT_AUTHOR_NAME:-}
git_author_email=${SM_WORKSPACE_GIT_AUTHOR_EMAIL:-}

require_writable_directory() {
    path=$1
    label=$2
    if [ "${path#/}" = "$path" ] || [ ! -d "$path" ] || [ ! -w "$path" ]; then
        echo "$label must be an absolute writable mounted directory" >&2
        exit 78
    fi
}

require_writable_directory "$workspace_dir" "SM_WORKSPACE_DIR"
require_writable_directory "$workspace_home" "SM_WORKSPACE_HOME"
require_writable_directory "$config_dir" "SM_CODE_SERVER_CONFIG_DIR"
require_writable_directory "$user_data_dir" "SM_CODE_SERVER_USER_DATA_DIR"
require_writable_directory "$extensions_dir" "SM_CODE_SERVER_EXTENSIONS_DIR"
require_writable_directory "$runtime_dir" "SM_WORKSPACE_RUNTIME_DIR"

# A host-selected quota-backed /tmp must retain its exact inode and Linux
# noexec/nosuid/nodev restrictions after Docker creates the namespace.
# Fail before user startup or IDE network service if the bind lost protection.
if [ "${SM_WORKSPACE_TMP_BIND:-}" = 1 ]; then
    python3 -I - "$workspace_home" <<'PY_TMP_BIND'
import os
from pathlib import Path
import stat
import sys

source = Path(sys.argv[1]) / ".tenon-tools" / "tmp"
target = Path("/tmp")
rows = [line.split() for line in Path("/proc/self/mountinfo").read_text().splitlines()]
mounts = [fields for fields in rows if len(fields) >= 6 and fields[4] == "/tmp"]
if len(mounts) != 1 or not {"rw", "nosuid", "nodev", "noexec"} <= set(mounts[0][5].split(",")):
    raise SystemExit("Workspace /tmp bind lost its required mount restrictions")
expected, actual = source.lstat(), target.lstat()
if (
    not stat.S_ISDIR(expected.st_mode) or not stat.S_ISDIR(actual.st_mode)
    or (expected.st_dev, expected.st_ino) != (actual.st_dev, actual.st_ino)
    or actual.st_uid != os.geteuid() or stat.S_IMODE(actual.st_mode) != 0o700
):
    raise SystemExit("Workspace /tmp bind identity or ownership differs")
PY_TMP_BIND
fi

# System tmpfs stays deliberately small and noexec. Package downloads, wheel
# expansion and user builds can legitimately require much more than that. The
# existing per-workspace hard-quota volume is the correct accounting boundary;
# putting these files there does not expand host memory or container privileges.
# Only set defaults before handing control to user startup and code-server.
# Credentials and platform pip configuration remain in their existing mounts.
configure_workspace_tool_storage() {
    workspace_tool_dir="$workspace_home/.tenon-tools"
    python3 -I - "$workspace_home" <<'PY_TOOL_STORAGE'
import os
import stat
import sys

flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW

def private_directory(parent, name):
    # Resolve each reserved component relative to an open directory, never
    # follow an existing symlink or chmod any path supplied by user content.
    try:
        os.mkdir(name, mode=0o700, dir_fd=parent)
    except FileExistsError:
        pass
    fd = os.open(name, flags, dir_fd=parent)
    metadata = os.fstat(fd)
    if metadata.st_uid != os.geteuid() or stat.S_IMODE(metadata.st_mode) != 0o700:
        os.close(fd)
        raise SystemExit("Workspace tool storage must be owned by the runtime user and mode 0700")
    return fd

# No privileged operation, deletion or path outside the mounted user HOME.
with_home = os.open(sys.argv[1], flags)
try:
    private = private_directory(with_home, ".tenon-tools")
    try:
        for name in ("tmp", "pip", "uv"):
            os.close(private_directory(private, name))
    finally:
        os.close(private)
finally:
    os.close(with_home)
PY_TOOL_STORAGE

    export TMPDIR="${TMPDIR:-${TMP:-${TEMP:-$workspace_tool_dir/tmp}}}"
    export TMP="${TMP:-$TMPDIR}"
    export TEMP="${TEMP:-$TMPDIR}"
    # Overwrite only Tenon's host-provided ephemeral cache defaults or absent
    # defaults. Explicit user/tool cache paths remain authoritative. The proxy
    # already provides central caching; local pip/uv caches now count against
    # the user's existing workspace quota and can be purged by the user.
    if [ -z "${PIP_CACHE_DIR:-}" ] || [ "$PIP_CACHE_DIR" = /var/cache/tenon-build/pip ]; then
        export PIP_CACHE_DIR="$workspace_tool_dir/pip"
    fi
    if [ -z "${UV_CACHE_DIR:-}" ] || [ "$UV_CACHE_DIR" = /var/cache/tenon-build/uv ]; then
        export UV_CACHE_DIR="$workspace_tool_dir/uv"
    fi
    # pip --user installs scripts here. Append, not prepend: platform
    # executables keep precedence over user-installed commands.
    case ":${PATH:-}:" in
        *":$workspace_home/.local/bin:"*) ;;
        *) export PATH="${PATH:+$PATH:}$workspace_home/.local/bin" ;;
    esac
}

# --extensions-dir replaces the default extension search path. Copy the pinned
# language pack into the writable runtime directory on every first start so
# --locale zh-cn can actually load its translations.
language_pack_version="$(cat /opt/tenon/etc/zh-hans-version)"
if ! printf '%s\n' "$language_pack_version" | grep -Eq '^[0-9]+[.][0-9]+[.][0-9]+$'; then
    echo "Invalid pinned Simplified Chinese language pack version" >&2
    exit 78
fi
ensure_language_pack() {
    language_pack_source="/usr/lib/code-server/lib/vscode/extensions/ms-ceintl.vscode-language-pack-zh-hans-${language_pack_version}"
    language_pack_target="$extensions_dir/ms-ceintl.vscode-language-pack-zh-hans-${language_pack_version}"
    if [ ! -f "$language_pack_source/package.json" ]; then
        echo "Pinned Simplified Chinese language pack is missing from the image" >&2
        exit 78
    fi
    if [ ! -e "$language_pack_target" ]; then
        # The target is a Docker Desktop persistent volume.  Preserve the
        # language-pack tree and modes, but never try to preserve image-layer
        # ownership: the runtime UID is intentionally not the image owner.
        cp -R "$language_pack_source" "$language_pack_target"
    fi
    if [ ! -f "$language_pack_target/package.json" ]; then
        echo "Simplified Chinese language pack could not be provisioned" >&2
        exit 78
    fi
}

ensure_language_pack

# An extension's configurationDefaults can arrive after the initial
# workbench opens its built-in Welcome editor. Seed only a pristine normal
# user-data profile before code-server starts; existing profiles, JSONC user
# settings, restored editors and previews retain complete control.
python3 -I - "$user_data_dir" <<'PY_INITIAL_EDITOR'
import json
import os
import secrets
import sys

if os.environ.get("SM_WORKSPACE_ENV_PREVIEW") == "1":
    raise SystemExit(0)
flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
root = os.open(sys.argv[1], flags)
try:
    if set(os.listdir(root)) - {"User"}:
        raise SystemExit(0)
    try:
        os.mkdir("User", 0o700, dir_fd=root)
    except FileExistsError:
        pass
    try:
        user = os.open("User", flags, dir_fd=root)
    except OSError:
        # Do not follow a user-managed profile symlink or other non-directory.
        raise SystemExit(0)
    try:
        if os.listdir(user):
            raise SystemExit(0)
        temporary = ".tenon-editor-default-" + secrets.token_hex(12)
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     0o600, dir_fd=user)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump({"workbench.startupEditor": "none"}, handle)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            try:
                # Publish a new file only; never replace a concurrently created
                # explicit user setting, even if it is a symlink.
                os.link(temporary, "settings.json", src_dir_fd=user,
                        dst_dir_fd=user, follow_symlinks=False)
            except FileExistsError:
                pass
        finally:
            os.unlink(temporary, dir_fd=user)
    finally:
        os.close(user)
finally:
    os.close(root)
PY_INITIAL_EDITOR

# VS Code Web reads the display language from User/argv.json. The code-server
# --locale flag controls its own login page, but does not persist the VS Code
# workbench locale. Preserve unrelated argv options while making Simplified
# Chinese the first-run default.
python3 - "$user_data_dir/User/argv.json" <<'PY'
import json
import os
from pathlib import Path
import tempfile
import sys

target = Path(sys.argv[1])
document = {}
if target.exists():
    try:
        loaded = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise SystemExit("VS Code argv.json is invalid") from error
    if not isinstance(loaded, dict):
        raise SystemExit("VS Code argv.json must be an object")
    document = loaded
document["locale"] = "zh-cn"
target.parent.mkdir(parents=True, exist_ok=True)
descriptor, temporary_name = tempfile.mkstemp(
    prefix=".argv.json.", dir=target.parent
)
try:
    os.fchmod(descriptor, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        json.dump(document, handle, ensure_ascii=False, separators=(",", ":"))
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary_name, target)
finally:
    try:
        os.unlink(temporary_name)
    except FileNotFoundError:
        pass
PY

# 运行时容器以宿主 UID/GID 启动（例如 macOS 的 501:20），而 Wolfi 镜像
# passwd 中没有对应记录，OpenSSH 的 getpwuid() 会失败导致 git push 无法
# 建立 SSH 会话。这里在可写的工作区卷内渲染运行时口令/组记录，并通过
# nss_wrapper 的 LD_PRELOAD 注入一致的 uid/gid 身份；整个过程不需要特权
# 操作，也不修改镜像内文件属主。
nss_dir="$workspace_home/.nss"
mkdir -p "$nss_dir"
runtime_uid=$(id -u)
runtime_gid=$(id -g)
python3 - "$nss_dir" "$runtime_uid" "$runtime_gid" "$workspace_home" <<'PY'
import pathlib
import sys

nss_dir, runtime_uid, runtime_gid, workspace_home = sys.argv[1:]
if (
    not runtime_uid.isdecimal()
    or not runtime_gid.isdecimal()
    or not workspace_home.startswith("/")
):
    raise SystemExit("invalid nss_wrapper runtime identity")
passwd_template = pathlib.Path(
    "/opt/tenon/etc/passwd.template"
).read_text(encoding="utf-8")
group_template = pathlib.Path(
    "/opt/tenon/etc/group.template"
).read_text(encoding="utf-8")
passwd = (
    passwd_template.replace("__UID__", runtime_uid)
    .replace("__GID__", runtime_gid)
    .replace("__HOME__", workspace_home)
)
group = group_template.replace("__GID__", runtime_gid)
pathlib.Path(nss_dir, "passwd").write_text(passwd, encoding="utf-8")
pathlib.Path(nss_dir, "group").write_text(group, encoding="utf-8")
PY
chmod 600 "$nss_dir/passwd" "$nss_dir/group"
export LD_PRELOAD=/usr/lib/libnss_wrapper.so
export NSS_WRAPPER_PASSWD="$nss_dir/passwd"
export NSS_WRAPPER_GROUP="$nss_dir/group"

# Isolated previews use a fresh disposable volume and no project secrets.
if [ "${SM_WORKSPACE_ENV_PREVIEW:-}" = "1" ]; then
    export HOME="$workspace_home"
    export SHELL=/bin/bash
    export USER=coder
    export LOGNAME=coder
    export XDG_CONFIG_HOME="$config_dir/xdg"
    export XDG_DATA_HOME="$workspace_home/.local/share"
    export XDG_CACHE_HOME="$workspace_home/.cache"
    export XDG_RUNTIME_DIR="$runtime_dir"
    configure_workspace_tool_storage
    # The browser's built-in extension translation lookup uses the native
    # languagePacks registry in preview too. This is a disposable volume;
    # the control extension remains disabled below and receives no secrets.
    python3 /opt/tenon/bin/workspace-configure-language-pack \
        "$user_data_dir" \
        "$extensions_dir/ms-ceintl.vscode-language-pack-zh-hans-${language_pack_version}" \
        /usr/lib/code-server/lib/vscode/extensions/tenon-workspace-control
    if [ -f /opt/tenon/environment/startup.sh ]; then
        (cd "$workspace_dir" && python3 -I /opt/tenon/bin/run-startup.py) || {
            echo "Preview startup script exited with status $?, continuing" >&2
        }
    fi
    exec code-server \
        --bind-addr 0.0.0.0:8080 \
        --auth none \
        --locale zh-cn \
        --disable-telemetry \
        --disable-update-check \
        --force-disable-user-env \
        --disable-extension tenon.tenon-workspace-control \
        --config "$config_dir/config.yaml" \
        --idle-timeout-seconds "$idle_timeout" \
        --user-data-dir "$user_data_dir" \
        --extensions-dir "$extensions_dir" \
        "$workspace_dir"
fi

if [ "${capability_file#/}" = "$capability_file" ] || [ ! -f "$capability_file" ] || [ ! -r "$capability_file" ]; then
    echo "SM_WORKSPACE_CAPABILITY_FILE must be an absolute readable regular file" >&2
    exit 78
fi
if [ "${inference_capability_file#/}" = "$inference_capability_file" ] || [ ! -f "$inference_capability_file" ] || [ ! -r "$inference_capability_file" ]; then
    echo "SM_WORKSPACE_INFERENCE_CAPABILITY_FILE must be an absolute readable regular file" >&2
    exit 78
fi

case "$idle_timeout" in
    ''|*[!0-9]*)
        echo "SM_RUNTIME_IDLE_TIMEOUT_SECONDS must be an integer" >&2
        exit 78
        ;;
esac
if [ "$idle_timeout" -le 60 ] || [ "$idle_timeout" -gt 86400 ]; then
    echo "SM_RUNTIME_IDLE_TIMEOUT_SECONDS is outside the allowed range" >&2
    exit 78
fi

python3 - "$git_author_name" "$git_author_email" <<'PY'
import re
import sys

name, email = sys.argv[1:]
if (
    not 1 <= len(name) <= 128
    or name != name.strip()
    or any(ord(character) < 32 or ord(character) == 127 for character in name)
):
    raise SystemExit("SM_WORKSPACE_GIT_AUTHOR_NAME is invalid")
if (
    not 3 <= len(email) <= 254
    or email != email.strip()
    or re.fullmatch(
        r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@"
        r"[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?",
        email,
    )
    is None
):
    raise SystemExit("SM_WORKSPACE_GIT_AUTHOR_EMAIL is invalid")
PY

if [ "${SM_WORKSPACE_GIT_SSH_BROKER:-}" = "1" ]; then
    if [ ! -S "${SM_WORKSPACE_IPC_SOCKET:-/run/tenon/control.sock}" ]; then
        echo "Workspace Git SSH broker is unavailable" >&2
        exit 78
    fi
else
    for git_secret in "$git_private_key_file" "$git_known_hosts_file"; do
        if [ "${git_secret#/}" = "$git_secret" ] || [ ! -f "$git_secret" ] \
            || [ ! -r "$git_secret" ] || [ -w "$git_secret" ]; then
            echo "Workspace Git SSH files must be absolute readable read-only regular files" >&2
            exit 78
        fi
    done
    if ! grep -Eq '^[^[:space:]]+ ssh-ed25519 [A-Za-z0-9+/=]+([[:space:]].*)?$' "$git_known_hosts_file"; then
        echo "Workspace Git known_hosts must contain an Ed25519 host key" >&2
        exit 78
    fi
fi

export HOME="$workspace_home"
export SHELL=/bin/bash
export USER=coder
export LOGNAME=coder
export XDG_CONFIG_HOME="$config_dir/xdg"
export XDG_DATA_HOME="$workspace_home/.local/share"
export XDG_CACHE_HOME="$workspace_home/.cache"
export XDG_RUNTIME_DIR="$runtime_dir"
export GIT_CONFIG_GLOBAL="$config_dir/gitconfig"
export GIT_TERMINAL_PROMPT=0
export GIT_SSH=/opt/tenon/bin/workspace-git-ssh
# git 只凭 GIT_SSH 会假定自定义 wrapper 是 simple variant，遇到带显式端口的
# ssh://host:443/... URL 会报 "ssh variant 'simple' does not support setting
# port"，导致工作区 Git 引导（ls-remote/fetch/push）全部失败。显式声明标准
# OpenSSH variant，让 git 把 -p 443 等参数传给 wrapper。
export GIT_SSH_VARIANT=ssh
if [ -e "$panel_ca_file" ]; then
    if [ ! -f "$panel_ca_file" ] || [ ! -r "$panel_ca_file" ] || [ -w "$panel_ca_file" ]; then
        echo "Panel CA must be a readable, read-only regular file" >&2
        exit 78
    fi
    export SSL_CERT_FILE="$panel_ca_file"
    git config --global http.sslCAInfo "$panel_ca_file"
fi
# 仅正常工作区有宿主签发的短期、租约绑定的中央代理凭证。
# pip 的 GLOBAL 配置优先级低于 user/site/PIP_CONFIG_FILE/环境变量/命令行；
# 不写用户持久目录、不在 URL/env 中放令牌，也不关闭 TLS 验证。
pip_netrc=/run/secrets/workspace-pip-netrc
if [ -f "$pip_netrc" ] && [ -r "$pip_netrc" ]; then
    pip_defaults=$(mktemp -d "$runtime_dir/tenon-pip.XXXXXXXX")
    mkdir -p "$pip_defaults/pip"
    python3 - "$pip_defaults/pip/pip.conf" "$panel_ca_file" <<'PY_PIP'
import os
from pathlib import Path
import sys
from urllib.parse import urlsplit
origin = os.environ["SM_PANEL_PUBLIC_URL"].rstrip("/")
parsed = urlsplit(origin)
if parsed.scheme != "https" or not parsed.hostname or parsed.path or parsed.query or parsed.fragment or parsed.username or parsed.password:
    raise SystemExit("Invalid Tenon central pip proxy origin")
config = Path(sys.argv[1])
text = f"[global]\nindex-url = {origin}/pip/simple/\nno-input = true\n"
ca = Path(sys.argv[2])
if ca.is_file():
    # 保留系统根证书，附加管理员签名 RuntimeSpec 所提供的私有 Panel CA。
    bundle = config.with_name("ca-bundle.pem")
    bundle.write_bytes(Path("/etc/ssl/certs/ca-certificates.crt").read_bytes() + b"\n" + ca.read_bytes())
    text += f"cert = {bundle}\n"
config.write_text(text, encoding="utf-8")
PY_PIP
    export XDG_CONFIG_DIRS="$pip_defaults:${XDG_CONFIG_DIRS:-/etc/xdg}"
    # 明确用户自设 NETRC 时不修改；默认只读凭证不写持久工作区。
    if [ -z "${NETRC:-}" ]; then
        export NETRC="$pip_netrc"
    fi
    if ! grep -q '^machine ' "$pip_netrc"; then
        echo "Tenon central pip proxy unavailable: no enabled default source group; pip will fail until restored." >&2
    fi
fi
git config --global --unset-all credential.helper >/dev/null 2>&1 || true
git config --global credential.interactive false
if [ -n "${SM_WORKSPACE_GIT_HTTPS_REMOTE_URL:-}" ]; then
    git config --global credential.useHttpPath true
    git config --global credential.helper /opt/tenon/bin/workspace-git-https-credential
    git config --global lfs.sshtransfer never
    git config --global lfs.cachecredentials false
    git config --global protocol.ext.allow never
    git config --global protocol.file.allow never
fi
git config --global user.name "$git_author_name"
git config --global user.email "$git_author_email"

# 在 IDE 对外监听前完成 Git 远端分支的首次 checkout。扩展激活晚于浏览器
# 连接，若把这一步留给扩展异步执行，用户可能在 fetch 完成前创建 root commit，
# 随后的普通 git push 会因远端初始化提交而被拒绝。
python3 /opt/tenon/bin/workspace-git-bootstrap
python3 /opt/tenon/bin/workspace-configure-language-models

platform_extension_dir=/opt/tenon/extension
(cd "$platform_extension_dir" \
    && sha256sum -c /opt/tenon/extensions/tenon-workspace-control.builtin.sha256)
python3 /opt/tenon/bin/workspace-install-managed-extensions
ensure_language_pack
# The managed-extension reconciler atomically replaces the persistent
# extensions directory. Register the immutable built-in extension only after
# that switch, otherwise its generated translation bundle is discarded.
python3 /opt/tenon/bin/workspace-configure-language-pack \
    "$user_data_dir" \
    "$extensions_dir/ms-ceintl.vscode-language-pack-zh-hans-${language_pack_version}" \
    /usr/lib/code-server/lib/vscode/extensions/tenon-workspace-control

configure_workspace_tool_storage

if [ -f /opt/tenon/environment/startup.sh ]; then
    (cd "$workspace_dir" && python3 -I /opt/tenon/bin/run-startup.py) || {
        echo "Workspace startup script exited with status $?, continuing" >&2
    }
fi

exec code-server \
    --bind-addr 0.0.0.0:8080 \
    --auth none \
    --locale zh-cn \
    --disable-telemetry \
    --disable-update-check \
    --force-disable-user-env \
    --config "$config_dir/config.yaml" \
    --idle-timeout-seconds "$idle_timeout" \
    --user-data-dir "$user_data_dir" \
    --extensions-dir "$extensions_dir" \
    "$workspace_dir"
