from __future__ import annotations
from src.tests.plugin_modules import plugin_paths_for

import json
import subprocess
from pathlib import Path


EXTENSION = plugin_paths_for(__file__).root / "extension"


def test_extension_manifest_declares_required_workspace_commands():
    package = json.loads((EXTENSION / "package.json").read_text(encoding="utf-8"))
    package_nls = json.loads((EXTENSION / "package.nls.json").read_text(encoding="utf-8"))
    package_nls_zh = json.loads((EXTENSION / "package.nls.zh-cn.json").read_text(encoding="utf-8"))
    package_nls_zh_hans = json.loads((EXTENSION / "package.nls.zh-hans.json").read_text(encoding="utf-8"))
    commands = {item["command"] for item in package["contributes"]["commands"]}

    assert package["engines"]["vscode"] == "^1.104.0"
    assert "languageModelChatProviders" not in package["contributes"]
    assert package["main"] == "./dist/extension.js"
    assert "*" in package["activationEvents"]
    assert "workspaceContains:.git" in package["activationEvents"]
    assert "onStartupFinished" not in package["activationEvents"]
    assert commands == {
        "workspace.prepareStop",
        "workspace.endWorkspace",
        "workspace.openTrainingProject",
        "workspace.submitTraining",
        "workspace.openTrainingJob",
        "workspace.reportActivity",
        "workspace.getDirtySummary",
    }
    command_palette = {
        item["command"]
        for item in package["contributes"]["menus"]["commandPalette"]
        if item["when"] == "true"
    }
    assert command_palette == commands
    explorer_title = package["contributes"]["menus"]["view/title"]
    assert explorer_title == [{
        "command": "workspace.submitTraining",
        "when": "view == workbench.explorer.fileView",
        "group": "navigation@10",
    }, {
        "command": "workspace.endWorkspace",
        "when": "view == tenonWorkspace.control",
        "group": "navigation@1",
    }]
    assert "view/item/context" not in package["contributes"]["menus"]
    assert package["contributes"]["viewsContainers"]["activitybar"] == [{
        "id": "tenonWorkspace",
        "title": "%viewContainer.workspace.title%",
        "icon": "media/workspace-control.svg",
    }]
    assert package["contributes"]["views"]["tenonWorkspace"] == [{
        "id": "tenonWorkspace.control",
        "name": "%view.workspaceControl.name%",
        "type": "webview",
    }]
    manifest_localization_keys = {
        "extension.displayName", "extension.description", "configuration.title",
        "command.prepareStop.title", "command.endWorkspace.title",
        "command.openTrainingProject.title",
        "command.submitTraining.title", "command.openTrainingJob.title",
        "command.reportActivity.title", "command.getDirtySummary.title",
        "viewContainer.workspace.title", "view.workspaceControl.name",
    }
    assert manifest_localization_keys <= package_nls.keys()
    assert manifest_localization_keys <= package_nls_zh.keys()
    assert manifest_localization_keys <= package_nls_zh_hans.keys()
    stop_notice = package["contributes"]["configuration"]["properties"][
        "tenonWorkspace.stopNotice.enabled"
    ]
    assert stop_notice == {
        "type": "boolean",
        "default": True,
        "description": "%config.stopNotice.enabled.description%",
    }
    assert package["l10n"] == "./l10n"
    english = json.loads((EXTENSION / "l10n/bundle.l10n.json").read_text(encoding="utf-8"))
    chinese = json.loads((EXTENSION / "l10n/bundle.l10n.zh-cn.json").read_text(encoding="utf-8"))
    chinese_hans = json.loads((EXTENSION / "l10n/bundle.l10n.zh-hans.json").read_text(encoding="utf-8"))
    assert set(english) == set(chinese)
    assert set(english) == set(chinese_hans)
    assert chinese["Continue running"] == "继续运行"
    package_english = json.loads((EXTENSION / "package.nls.json").read_text(encoding="utf-8"))
    package_chinese = json.loads((EXTENSION / "package.nls.zh-cn.json").read_text(encoding="utf-8"))
    assert set(package_english) == set(package_chinese)
    assert set(package_english) == set(package_nls_zh_hans)


def test_extension_uses_public_save_all_git_api_and_bound_unix_ipc():
    source = (EXTENSION / "src/extension.ts").read_text(encoding="utf-8")

    assert "workbench.action.files.saveAll" in source
    assert "vscode.workspace.saveAll(true)" in source

    assert "beforePrepareStopDeadline" in source
    assert "PREPARE_STOP_DEADLINE_MARGIN_MS" in source
    assert "prepareStopSnapshot(request.deadline, identity)" in source
    assert "vscode.git" in source
    assert "vscode.env.openExternal" in source
    assert "SM_WORKSPACE_PROJECT_ID" in source
    assert "workspaceDashboardUrl('stop')" not in source
    assert "workspace_stop_intent" in source
    assert "workspace_stop_request" in source
    assert "workspace_stop_status" in source
    assert "registerWorkspaceStopStatusItem" in source
    assert "End workspace from the status bar" in source
    assert "workspace-end" not in source
    assert "function trainingProjectUrl" in source
    assert "workspace.openTrainingProject" in source
    assert "trainingConsole.show('submit')" in source
    assert "registerWebviewViewProvider('tenonWorkspace.control'" in source
    assert "createTreeView(" not in source
    assert "net.createConnection" in source
    assert "SM_WORKSPACE_IPC_SOCKET" in source
    assert "SM_WORKSPACE_IPC_BRIDGE_HOST" in source
    assert "sm-workspace-agent-ipc" in source
    assert "SMIPC1" in source
    assert "/run/secrets/workspace-ipc-bridge-token" in source
    for field in ("workspace_id", "lease_id", "fencing_epoch", "nonce", "deadline"):
        assert field in source
    assert "listen(" not in source
    assert "createServer(" not in source
    assert "http://" not in source


def test_extension_registers_persistent_channel_for_agent_initiated_stop():
    source = (EXTENSION / "src/extension.ts").read_text(encoding="utf-8")

    assert "protocol_version: IPC_PROTOCOL_VERSION" in source
    assert "type: 'register'" in source
    assert "type: 'prepare_stop_result'" in source
    assert "type: 'stop_notice'" in source
    assert "type: 'stop_notice_ack'" in source
    assert "message.type !== 'prepare_stop' && message.type !== 'stop_notice'" in source
    assert "showWarningMessage" in source
    assert "createStatusBarItem" in source
    assert "stopNotice.enabled" in source
    assert "sendIpc('prepare_stop_result'" not in source
    assert "new RegisteredIpcConnection(() =>" in source
    assert "if (repositoryBootstrapped && bridgeRegistered) {" in source
    assert "startupActivity.start();" in source
    assert "scheduleInitialTrainingConsole(context" in source
    assert "sample.value.dirty_state === 'unknown'" in source
    assert "registeredIpc.isCurrentRegistration()" in source
    assert "startupActivity," in source


def test_extension_bootstraps_only_a_secure_or_loopback_repository_without_shell_or_cleanup():
    source = (EXTENSION / "src/extension.ts").read_text(encoding="utf-8")

    assert "initializeWorkspaceRepository" in source
    assert "SM_WORKSPACE_GIT_REMOTE_URL" in source
    assert "SM_WORKSPACE_GIT_DEFAULT_BRANCH" in source
    assert "SM_WORKSPACE_GIT_MIRROR_PATH" in source
    assert "isSafeGitRemote(parsed)" in source
    assert "function isSafeGitRepositoryPath" in source
    assert "segments.length < 2" in source
    assert "repository.endsWith(GIT_REPOSITORY_SUFFIX)" in source
    assert "net.isIP(normalized)" in source
    assert "if (!remote && !branch) return undefined;" in source
    assert "'init', '-b'" in source
    assert "'remote', 'add', 'origin'" in source
    assert "`branch.${branch}.remote`" in source
    assert "`branch.${branch}.merge`" in source
    assert "`refs/heads/${branch}`" in source
    assert "'ls-remote', '--heads'" in source
    assert "'fetch', '--no-tags'" in source
    assert "'--reference'" in source
    assert "'rev-parse', '--verify', `origin/${branch}`" in source
    assert "The first user commit will create" in source
    assert "'checkout', '-B'" in source
    assert "shell: false" in source
    assert "fs.promises.rm" not in source
    assert "rmSync" not in source


def test_empty_bound_repository_allows_plain_first_push_after_branch_tracking_setup(tmp_path):
    remote = tmp_path / "remote.git"
    workspace = tmp_path / "workspace"

    subprocess.run(["git", "init", "--bare", str(remote)], check=True)
    subprocess.run(["git", "init", "-b", "main", str(workspace)], check=True)
    subprocess.run(["git", "-C", str(workspace), "config", "user.name", "Workspace Test"], check=True)
    subprocess.run(["git", "-C", str(workspace), "config", "user.email", "workspace@example.test"], check=True)
    subprocess.run(["git", "-C", str(workspace), "remote", "add", "origin", str(remote)], check=True)
    subprocess.run(["git", "-C", str(workspace), "config", "--local", "branch.main.remote", "origin"], check=True)
    subprocess.run(["git", "-C", str(workspace), "config", "--local", "branch.main.merge", "refs/heads/main"], check=True)
    (workspace / "README.md").write_text("# Workspace\\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(workspace), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(workspace), "commit", "-m", "initial"], check=True)

    subprocess.run(["git", "-C", str(workspace), "push"], check=True)

    local_head = subprocess.run(
        ["git", "-C", str(workspace), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    remote_head = subprocess.run(
        ["git", "--git-dir", str(remote), "rev-parse", "refs/heads/main"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    upstream = subprocess.run(
        ["git", "-C", str(workspace), "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    assert remote_head == local_head
    assert upstream == "origin/main"


def test_extension_accepts_only_https_or_ssh_deploy_key_git_remotes():
    source = (EXTENSION / "src/extension.ts").read_text(encoding="utf-8")

    assert "/^workspace-[0-9a-f]{12}\\.localhost$/" in source
    assert "function isSafeGitRemote" in source
    assert "remote.protocol === 'ssh:'" in source
    assert "remote.username === 'git'" in source
    assert "remote.port === '443'" not in source
    assert "http.curloptResolve" not in source


def test_extension_activity_is_throttled_and_does_not_capture_terminal_content():
    source = (EXTENSION / "src/extension.ts").read_text(encoding="utf-8")

    assert "ACTIVITY_INTERVAL_MS = 60_000" in source
    assert "onDidChangeTextDocument" in source
    assert "onDidOpenTerminal" in source
    assert "onDidStartTask" in source
    assert "onDidStartDebugSession" in source
    assert "activityStatus" in source
    assert "unsaved_file_count" in source
    assert "git_change_count" in source
    assert "active_terminal_count" in source
    assert ".sendText(" not in source
    assert "terminal.processId" not in source
    assert "sendIpc(\n    'action'" in source
    assert "name: 'submit_training'" in source
    assert "terminal content" not in source.lower()


def test_dirty_training_submission_streams_a_deterministic_archive_to_object_storage():
    source = (EXTENSION / "src/extension.ts").read_text(encoding="utf-8")

    assert "from 'child_process'" in source
    assert "from 'stream/promises'" in source
    assert "MAX_ARCHIVE_BYTES = 10 * 1024 * 1024 * 1024" in source
    assert "gitLsFiles" in source
    assert "--exclude-standard" in source
    assert "--verbatim-files-from" in source
    assert "--no-recursion" in source
    assert "--mtime=@0" in source
    assert "--numeric-owner" in source
    assert "['-n']" in source
    assert "stat.isSymbolicLink()" in source
    assert "name: 'prepare_snapshot_upload'" in source
    assert "name: 'complete_snapshot_upload'" in source
    assert "presigned_put_url" in source
    for binary in ("git", "tar", "gzip", "curl"):
        assert f"/usr/bin/{binary}" in source
    assert "--disable" in source
    assert "--proto" in source
    assert "=https" in source
    assert "=http" in source
    assert "--data-binary" in source
    assert "'--noproxy', '', '--proxy'" in source
    assert "snapshot_id: snapshotId" in source
    assert "showInformationMessage" in source
    assert "operation_id" in source
    assert "mkdtemp" not in source
    assert "writeFile" not in source


def test_training_job_navigation_and_snapshot_status_are_current():
    for filename in ("src/extension.ts", "dist/extension.js"):
        source = (EXTENSION / filename).read_text(encoding="utf-8")
        submit = source.split("async function prepareTrainingSubmission(", 1)[1].split("async function openTrainingJob(", 1)[0]
        assert submit.index("files.saveAll") < submit.index("repositories[0].status()") < submit.index("getDirtySummary()")
        assert "plugins/training-core/jobs/${jobId}" in source
        assert "UUID_PATTERN.test(jobId)" in source
        assert "'training_status'" in source
        assert "trainingConsole" in source
    host = (EXTENSION / "src/trainingConsole.ts").read_text(encoding="utf-8")
    web = (EXTENSION / "media/training-console.js").read_text(encoding="utf-8")
    assert "'project_jobs'" in host and "job_detail" in host
    assert "connect-src 'none'" in host and "enableCommandUris:false" in host
    assert "innerHTML" not in web and "textContent" in web
    assert "document.hidden" in web and "stopStream(kind)" in web
    assert "logTimer" not in web and "poll(false)" not in web
    assert "watchStream('logs',job.id" in web and "TenonTrainingLogTerminal.create" in web
    assert "controller.abort()" in host and "this.host.stream(" in host
    assert (EXTENSION / "dist/trainingSse.js").is_file()


def test_runtime_javascript_is_present_without_node_modules():
    runtime = EXTENSION / "dist/extension.js"
    assert runtime.exists()
    assert "node_modules" not in {part for part in runtime.parts}
    assert "exports.activate" in runtime.read_text(encoding="utf-8")
