"""code-server 运行环境构建：系统包、venv/npm/扩展安装与版本清单落盘。"""

import json
import os
import re
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

# The CPython/Wolfi ensurepip bundle in the validated ARM64 base installs
# setuptools 70.3.0. CVE-2025-47273 was fixed in >=78.1.1. Bootstrap a current
# vendor-published, SHA-256-pinned pure-Python wheel before installing user
# packages; the final Trivy gate still rejects any later vulnerable downgrade.
SETUPTOOLS_BOOTSTRAP = (
    "setuptools==84.2.1 "
    "--hash=sha256:ca140b45d5325a9478f880e351484f62fef15f336462e449ca0c03c873d589c2\n"
)


def command_lines(args):
    """执行命令并返回按行拆分的标准输出。"""
    return subprocess.check_output(args, text=True, stderr=subprocess.DEVNULL).splitlines()


def system_package_manager(os_release=Path("/etc/os-release")):
    """识别受支持的发行族并返回包管理器（apt/apk）。"""
    # Only operator-admitted runtime families are supported.
    values = {}
    for line in os_release.read_text(encoding="utf-8").splitlines():
        key, sep, value = line.partition("=")
        if sep and key == "ID":
            values[key] = value.strip().strip('"').strip("'")
    if values.get("ID") == "ubuntu":
        return "apt"
    if values.get("ID") == "wolfi":
        return "apk"
    raise ValueError("Unsupported workspace system package manager")


def system_package_inventory():
    """采集系统包、Git LFS 与 Python 解释器版本清单。"""
    if system_package_manager() == "apt":
        packages = command_lines(["dpkg-query", "-W", "-f=${Package}=${Version}\\n"])
        # Native package metadata alone cannot see the base's separately
        # verified static Git LFS release nor the independent CPython prefix.
        return packages + command_lines(["git-lfs", "version"]) + command_lines([sys.executable, "--version"])
    return command_lines(["apk", "info", "-v"])


def _validate_ubuntu_package_atom(package):
    """校验 Ubuntu 包名/版本钉选原子表达式的合法性。"""
    # APT treats trailing + or - as action modifiers. No architecture switch,
    # path, release selector, options, patterns or whitespace are admitted here.
    if not isinstance(package, str):
        raise ValueError("Invalid Ubuntu package atom")
    name, sep, pin = package.partition("=")
    if (len(name) > 214 or not re.fullmatch(r"[a-z0-9][a-z0-9+.-]*", name)
            or name.endswith(("+", "-"))):
        raise ValueError("Invalid Ubuntu package name")
    if sep and (len(pin) > 128 or not re.fullmatch(r"(?:[0-9]+:)?[0-9][0-9A-Za-z.+~-]*", pin)
                or pin.endswith(("+", "-"))):
        raise ValueError("Invalid Ubuntu package pin")


def install_system_packages(packages, apt_lists=Path("/var/lib/apt/lists")):
    """安装系统包（apt/apk），完成后清理 apt 列表缓存。"""
    if not packages:
        return
    if system_package_manager() == "apk":
        subprocess.run(["apk", "add", "--no-cache", *packages], check=True)
        return
    for atom in packages:
        _validate_ubuntu_package_atom(atom)
    env = {**os.environ, "DEBIAN_FRONTEND": "noninteractive"}
    # APT authenticates signed Ubuntu repository metadata. Retain explicit
    # operator-requested package/version expressions.
    subprocess.run(["apt-get", "-o", "APT::Update::Error-Mode=any", "update"], check=True, env=env)
    subprocess.run(["apt-get", "install", "-y", "--no-install-recommends", "--no-remove", "--", *packages],
                   check=True, env=env)
    subprocess.run(["apt-get", "clean"], check=True, env=env)
    # The base owns this OS dependency cache; never touch workspace data.
    for entry in apt_lists.iterdir():
        if entry.is_file() and not entry.is_symlink():
            entry.unlink()


def version_inventory(destination, version):
    """采集已安装的具体版本并写入 package-lock.json 清单。"""
    # Store concrete installed versions rather than mutable requested specs.
    # pip list and npm dependency metadata deliberately omit direct URLs and
    # credentials; extension metadata is read from the immutable built-in tree.
    venv = destination / "venv/bin/python"
    pip = json.loads(subprocess.check_output([str(venv), "-c",
        "import importlib.metadata as m,json; print(json.dumps([{'name':d.metadata['Name'],'version':d.version} for d in m.distributions()]))"
    ])) if venv.is_file() else []
    npm = []
    if (destination / "lib/node_modules").is_dir():
        raw = json.loads(subprocess.check_output(["npm", "list", "--global", "--prefix", str(destination), "--json"]))
        npm = [{"name": name, "version": item.get("version", "")}
               for name, item in sorted(raw.get("dependencies", {}).items())]
    extensions = []
    for package in Path("/usr/lib/code-server/lib/vscode/extensions").glob("*/package.json"):
        try:
            raw = json.loads(package.read_bytes())
            if raw.get("publisher") and raw.get("name") and raw.get("version"):
                extensions.append({"name": raw["publisher"] + "." + raw["name"], "version": raw["version"]})
        except (ValueError, OSError, TypeError):
            raise ValueError("Invalid installed extension metadata")
    lock = {
        "code_server": version,
        "system": sorted(system_package_inventory()),
        "pip": sorted(pip, key=lambda item: item["name"].lower()),
        "npm": npm,
        "extensions": sorted(extensions, key=lambda item: item["name"].lower()),
    }
    (destination / "package-lock.json").write_text(
        json.dumps(lock, sort_keys=True, separators=(",", ":"), ensure_ascii=False), encoding="utf-8")


def run_build_script(script, seconds):
    """在独立进程组中执行构建脚本；超时整组 SIGKILL。"""
    # Terminate the entire shell process group on timeout, not just its parent.
    with subprocess.Popen(["/bin/sh", "-eu"], text=True, stdin=subprocess.PIPE,
                          start_new_session=True) as child:
        try:
            child.communicate(script, timeout=seconds)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            child.communicate()
            raise
        if child.returncode:
            raise subprocess.CalledProcessError(child.returncode, ["/bin/sh"])


def install(config, destination):
    """按配方安装运行环境：系统包、venv、npm、扩展与构建脚本。"""
    groups = {"system": [], "npm": [], "pip": [], "extension": []}
    for item in config["packages"]:
        kind, name, version = item["kind"], item["name"], item["version"]
        separator = {"system": "=", "pip": "==", "npm": "@", "extension": "@"}[kind]
        groups[kind].append(name + separator + version if version else name)
    actual = json.loads(Path("/usr/lib/code-server/package.json").read_text())["version"]
    if actual != config["code_server"]:
        raise ValueError("code-server version mismatch")
    system = groups["system"]
    if groups["npm"]:
        system = system + ["nodejs", "npm"]
    install_system_packages(system)
    if groups["pip"]:
        venv = destination / "venv"
        subprocess.run([sys.executable, "-m", "venv", str(venv)], check=True)
        pip_env = os.environ.copy()
        wheelhouse = Path("/run/environment/wheels")
        if wheelhouse.is_dir():
            # Operator-vetted files are mounted read-only in the build context.
            # No fallback to live package indexes in an offline build.
            pip_env.update(PIP_NO_INDEX="1", PIP_FIND_LINKS=str(wheelhouse))
        with tempfile.NamedTemporaryFile(mode="w", encoding="ascii") as constraints:
            constraints.write(SETUPTOOLS_BOOTSTRAP)
            constraints.flush()
            subprocess.run([str(venv / "bin/pip"), "install", "--no-cache-dir", "--no-deps",
                            "--only-binary=:all:", "--require-hashes", "-r", constraints.name], check=True, env=pip_env)
        subprocess.run([str(venv / "bin/pip"), "install", "--no-cache-dir", *groups["pip"]], check=True, env=pip_env)
    if groups["npm"]:
        subprocess.run(["npm", "install", "--global", "--prefix", str(destination), *groups["npm"]], check=True)
    for extension in groups["extension"]:
        if extension.split("@", 1)[0].lower() in (
            "tenon.tenon-workspace-control", "ms-ceintl.vscode-language-pack-zh-hans",
        ):
            raise ValueError("Platform-managed extension cannot be replaced")
        subprocess.run(["code-server", "--install-extension", extension, "--force",
                        "--extensions-dir", "/usr/lib/code-server/lib/vscode/extensions"], check=True)
    scripts = config["scripts"]
    if scripts["build"]:
        run_build_script(scripts["build"], scripts["timeout_seconds"])
    if groups["pip"] and not any(item.split("==", 1)[0].lower() == "pip" for item in groups["pip"]):
        # pip is a build installer, not required to import the resulting
        # packages in this read-only image-level venv. The current upstream
        # pip 26.3.1 still vendors setuptools 70.3.0/pkg_resources. Remove the
        # actual installer and bundled code, not its scanner metadata; do not
        # hide a finding if the recipe explicitly requests pip or a dependency
        # requires it. Project-local writable virtualenvs remain independent.
        dependencies = subprocess.check_output([str(venv / "bin/python"), "-c",
            "import importlib.metadata as m; from pip._vendor.packaging.requirements import Requirement; "
            "reqs=(Requirement(r) for d in m.distributions() if d.metadata['Name'].lower() != 'pip' for r in (d.requires or [])); "
            "print(int(any(r.name.lower()=='pip' and (r.marker is None or r.marker.evaluate({'extra':''})) for r in reqs)))"
        ], text=True).strip()
        if dependencies == "0":
            subprocess.run([str(venv / "bin/python"), "-m", "pip", "uninstall", "-y", "pip"], check=True)
    if json.loads(Path("/usr/lib/code-server/package.json").read_text())["version"] != config["code_server"]:
        raise ValueError("Build script changed code-server version")
    (destination / "startup.sh").write_text(scripts["startup"], encoding="utf-8")
    (destination / "timeout_seconds").write_text(str(scripts["timeout_seconds"]), encoding="ascii")
    version_inventory(destination, config["code_server"])


if __name__ == "__main__":
    install(json.loads(Path("/run/environment/recipe.json").read_text()), Path("/opt/tenon/environment"))
