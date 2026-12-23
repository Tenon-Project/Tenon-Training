"use strict";
var __createBinding = (this && this.__createBinding) || (Object.create ? (function(o, m, k, k2) {
    if (k2 === undefined) k2 = k;
    var desc = Object.getOwnPropertyDescriptor(m, k);
    if (!desc || ("get" in desc ? !m.__esModule : desc.writable || desc.configurable)) {
      desc = { enumerable: true, get: function() { return m[k]; } };
    }
    Object.defineProperty(o, k2, desc);
}) : (function(o, m, k, k2) {
    if (k2 === undefined) k2 = k;
    o[k2] = m[k];
}));
var __setModuleDefault = (this && this.__setModuleDefault) || (Object.create ? (function(o, v) {
    Object.defineProperty(o, "default", { enumerable: true, value: v });
}) : function(o, v) {
    o["default"] = v;
});
var __importStar = (this && this.__importStar) || (function () {
    var ownKeys = function(o) {
        ownKeys = Object.getOwnPropertyNames || function (o) {
            var ar = [];
            for (var k in o) if (Object.prototype.hasOwnProperty.call(o, k)) ar[ar.length] = k;
            return ar;
        };
        return ownKeys(o);
    };
    return function (mod) {
        if (mod && mod.__esModule) return mod;
        var result = {};
        if (mod != null) for (var k = ownKeys(mod), i = 0; i < k.length; i++) if (k[i] !== "default") __createBinding(result, mod, k[i]);
        __setModuleDefault(result, mod);
        return result;
    };
})();
Object.defineProperty(exports, "__esModule", { value: true });
exports.activate = activate;
exports.deactivate = deactivate;
const child_process_1 = require("child_process");
const crypto = __importStar(require("crypto"));
const fs = __importStar(require("fs"));
const net = __importStar(require("net"));
const path = __importStar(require("path"));
const stream_1 = require("stream");
const promises_1 = require("stream/promises");
const vscode = __importStar(require("vscode"));
const ACTIVITY_INTERVAL_MS = 60_000;
const STOP_NOTICE_MIN_SECONDS = 120;
const STOP_NOTICE_MAX_SECONDS = 600;
const STOP_NOTICE_DEADLINE_MAX_MS = 600_000;
const STOP_NOTICE_REASONS = new Set([
    'user_requested',
    'idle_timeout',
    'max_runtime',
    'security_update',
    'admin_forced',
]);
const IPC_TIMEOUT_MS = 5_000;
const IPC_MAX_RESPONSE_BYTES = 256 * 1024;
const IPC_PROTOCOL_VERSION = 1;
const PREPARE_STOP_STEP_TIMEOUT_MS = 2_000;
const PREPARE_STOP_DEADLINE_MARGIN_MS = 500;
const EXTENSION_VERSION = '0.1.0';
const RECONNECT_MAX_MS = 30_000;
const MAX_DIRTY_DOCUMENTS = 128;
const MAX_GIT_REPOSITORIES = 32;
const MAX_SUMMARY_TEXT = 512;
const MAX_ARCHIVE_BYTES = 10 * 1024 * 1024 * 1024;
const MAX_GIT_FILE_LIST_BYTES = 64 * 1024 * 1024;
const MAX_PROCESS_STDERR_BYTES = 64 * 1024;
const MAX_GIT_PATH_BYTES = 4096;
const UPLOAD_TIMEOUT_SECONDS = 3300;
const GIT_BOOTSTRAP_TIMEOUT_MS = 120_000;
const GIT_BOOTSTRAP_RETRY_MS = 2_000;
const GIT_BINARY = '/usr/bin/git';
const TAR_BINARY = '/usr/bin/tar';
const GZIP_BINARY = '/usr/bin/gzip';
const CURL_BINARY = '/usr/bin/curl';
const GIT_PATH_SEGMENT_PATTERN = /^[A-Za-z0-9._-]+$/;
const GIT_REPOSITORY_SUFFIX = '.git';
const GIT_LOOPBACK_HOST_PATTERN = /^workspace-[0-9a-f]{12}\.localhost$/;
const DEFAULT_ZH_HANS = {
    'End workspace': '结束工作区',
    'End workspace from the status bar': '从状态栏结束工作区',
    'End this workspace? Saved files and Git data are kept, but terminals, tasks and debug sessions end.': '结束此工作区？已保存的文件和 Git 数据会保留，但终端、任务和调试会话会结束。',
    'Submit training': '提交训练任务',
    'Choose training experiment': '选择训练实验',
    'Choose an experiment in the training project before submitting code': '提交代码前先在训练项目中选择实验',
    'Workspace dashboard': '工作区控制中心',
    'Open workspace controls': '打开工作区控制中心',
    'Workspace stop countdown': '工作区停止倒计时',
    'Workspace stops in {0}s': '工作区将在 {0} 秒后停止',
    'Continue running': '继续运行',
    'Workspace will stop in {0} seconds ({1}).': '工作区将在 {0} 秒后停止（{1}）。',
    'Open training project': '打开训练项目',
    'Enter experiment ID': '输入实验 ID',
    'Submit workspace code for training': '提交工作区代码用于训练',
    'Training experiment UUID': '训练实验 UUID',
    'Enter a valid experiment UUID': '请输入有效的实验 UUID',
    'Training submission accepted. Operation ID: {0}': '训练提交已受理，操作 ID：{0}',
    'Workspace repository initialization failed': '工作区仓库初始化失败',
    'Some Git LFS files are still pointers. Run git lfs pull in the terminal to download their contents.': '部分 Git LFS 文件仍是指针。请在终端执行 git lfs pull 下载实际内容。',
};
function localize(message, ...values) {
    return DEFAULT_ZH_HANS[message].replace(/\{(\d+)\}/g, (match, index) => {
        const value = values[Number(index)];
        return value === undefined ? match : String(value);
    });
}
function isLoopbackHostname(hostname) {
    const normalized = hostname.replace(/^\[|\]$/g, '').toLowerCase();
    // RFC 6761 reserves the complete .localhost domain for loopback.  The
    // local E2E stack uses service-specific hosts such as storage.localhost so
    // presigned URLs can stay on standard port 80 without weakening production
    // HTTPS enforcement or allowing arbitrary private-network destinations.
    if (normalized === 'localhost' ||
        normalized === 'localhost.localdomain' ||
        normalized.endsWith('.localhost'))
        return true;
    if (net.isIP(normalized) === 4)
        return normalized.startsWith('127.');
    return net.isIP(normalized) === 6 && normalized === '::1';
}
function isHttpsOrLoopbackHttp(url) {
    return url.protocol === 'https:' || (url.protocol === 'http:' && isLoopbackHostname(url.hostname));
}
function isSafeGitRepositoryPath(pathname) {
    const segments = pathname.split('/').filter(Boolean);
    if (segments.length < 2)
        return false;
    const repository = segments.at(-1);
    return repository !== undefined &&
        repository.endsWith(GIT_REPOSITORY_SUFFIX) &&
        segments.every((segment) => GIT_PATH_SEGMENT_PATTERN.test(segment));
}
function isSafeGitRemote(remote) {
    if (!remote.hostname || remote.password || remote.search || remote.hash)
        return false;
    if (!isSafeGitRepositoryPath(remote.pathname))
        return false;
    if (remote.protocol === 'ssh:') {
        return remote.username === 'git';
    }
    if (remote.username !== '')
        return false;
    if (remote.protocol === 'https:')
        return true;
    const hostname = remote.hostname.toLowerCase();
    return remote.protocol === 'http:' && (hostname === 'localhost' || GIT_LOOPBACK_HOST_PATTERN.test(hostname));
}
const UUID_PATTERN = /^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;
function runtimeIdentity() {
    const workspace_id = String(process.env.SM_WORKSPACE_ID || '');
    const lease_id = String(process.env.SM_WORKSPACE_LEASE_ID || '');
    const fencing_epoch = Number(process.env.SM_WORKSPACE_FENCING_EPOCH || '0');
    if (!UUID_PATTERN.test(workspace_id) || !UUID_PATTERN.test(lease_id) || !Number.isSafeInteger(fencing_epoch) || fencing_epoch < 1) {
        throw new Error('Workspace runtime identity is unavailable');
    }
    return { workspace_id, lease_id, fencing_epoch };
}
function panelRootUrl() {
    const projectId = String(process.env.SM_WORKSPACE_PROJECT_ID || '');
    if (!UUID_PATTERN.test(projectId))
        throw new Error('Workspace project identity is unavailable');
    const panel = new URL(String(process.env.SM_PANEL_PUBLIC_URL || ''));
    if (!isHttpsOrLoopbackHttp(panel) || panel.username || panel.password ||
        panel.pathname !== '/' || panel.search || panel.hash)
        throw new Error('Panel URL is invalid');
    return panel;
}
function workspaceDashboardUrl(action) {
    const identity = runtimeIdentity();
    const projectId = String(process.env.SM_WORKSPACE_PROJECT_ID || '');
    const panel = panelRootUrl();
    const page = new URL(`plugins/training-workspace/projects/${projectId}/workspaces`, panel);
    page.searchParams.set('workspace', identity.workspace_id);
    if (action)
        page.searchParams.set('action', action);
    return page;
}
function trainingProjectUrl() {
    const identity = runtimeIdentity();
    const projectId = String(process.env.SM_WORKSPACE_PROJECT_ID || '');
    const page = new URL(`plugins/training-core/projects/${projectId}`, panelRootUrl());
    page.searchParams.set('workspace', identity.workspace_id);
    return page;
}
async function openWorkspaceDashboard() {
    return vscode.env.openExternal(vscode.Uri.parse(workspaceDashboardUrl().toString()));
}
async function openTrainingProject() {
    return vscode.env.openExternal(vscode.Uri.parse(trainingProjectUrl().toString()));
}
async function endWorkspace() {
    const confirm = localize('End workspace');
    const selection = await vscode.window.showWarningMessage(localize('End this workspace? Saved files and Git data are kept, but terminals, tasks and debug sessions end.'), { modal: true }, confirm);
    if (selection !== confirm)
        return false;
    return vscode.env.openExternal(vscode.Uri.parse(workspaceDashboardUrl('stop').toString()));
}
function controlTreeItem(label, command, icon, contextValue, tooltip) {
    const item = new vscode.TreeItem(label, vscode.TreeItemCollapsibleState.None);
    item.command = { command, title: label };
    item.iconPath = new vscode.ThemeIcon(icon);
    item.contextValue = contextValue;
    item.tooltip = tooltip;
    return item;
}
class WorkspaceControlTreeProvider {
    getTreeItem(element) {
        return element;
    }
    getChildren() {
        return [
            controlTreeItem(localize('Submit training'), 'workspace.submitTraining', 'cloud-upload', 'training-submit', localize('Submit training')),
            controlTreeItem('训练任务与日志', 'workspace.openTrainingJob', 'list-tree', 'training-jobs', '查看工作区或项目任务'),
            controlTreeItem(localize('Workspace dashboard'), 'workspace.openWorkspaceDashboard', 'dashboard', 'workspace-dashboard', localize('Open workspace controls')),
        ];
    }
}
function registerWorkspaceStopStatusItem(context) {
    const item = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Right, 1000);
    item.command = 'workspace.endWorkspace';
    item.text = `$(stop-circle) ${localize('End workspace')}`;
    item.tooltip = localize('End workspace from the status bar');
    try {
        runtimeIdentity();
        panelRootUrl();
        item.show();
    }
    catch {
        item.hide();
    }
    context.subscriptions.push(item);
}
function ipcSocketPath() {
    const socketPath = String(process.env.SM_WORKSPACE_IPC_SOCKET || '');
    if (!socketPath.startsWith('/') || socketPath.length > 512 || socketPath.includes('\0')) {
        throw new Error('Workspace IPC socket is invalid');
    }
    return socketPath;
}
function ipcEndpoint() {
    const bridgeHost = String(process.env.SM_WORKSPACE_IPC_BRIDGE_HOST || '');
    if (!bridgeHost)
        return { kind: 'unix', path: ipcSocketPath() };
    // The TCP bridge exists solely in the explicitly enabled Docker Desktop E2E
    // Agent.  Production Runtime Hosts always use the peer-credential-protected
    // Unix socket above, so do not accept an arbitrary network endpoint here.
    const bridgePort = Number(process.env.SM_WORKSPACE_IPC_BRIDGE_PORT || '0');
    const tokenFile = String(process.env.SM_WORKSPACE_IPC_BRIDGE_TOKEN_FILE || '');
    if (bridgeHost !== 'sm-workspace-agent-ipc' ||
        !Number.isSafeInteger(bridgePort) || bridgePort < 1024 || bridgePort > 65535 ||
        tokenFile !== '/run/secrets/workspace-ipc-bridge-token') {
        throw new Error('Workspace portable IPC bridge is invalid');
    }
    let token;
    try {
        token = fs.readFileSync(tokenFile, 'utf8').trim();
    }
    catch {
        throw new Error('Workspace portable IPC bridge token is unavailable');
    }
    if (!/^[A-Za-z0-9_-]{43}$/.test(token)) {
        throw new Error('Workspace portable IPC bridge token is invalid');
    }
    return { kind: 'portable_bridge', host: bridgeHost, port: bridgePort, token };
}
function openIpcConnection(endpoint) {
    if (endpoint.kind === 'unix')
        return net.createConnection({ path: endpoint.path });
    return net.createConnection({ host: endpoint.host, port: endpoint.port });
}
function writeIpcRequest(socket, endpoint, request) {
    if (endpoint.kind === 'portable_bridge')
        socket.write(`SMIPC1 ${endpoint.token}\n`);
    socket.write(request);
}
function sendIpc(type, payload, timeoutMs = IPC_TIMEOUT_MS) {
    const identity = runtimeIdentity();
    let endpoint;
    try {
        endpoint = ipcEndpoint();
    }
    catch (error) {
        return Promise.reject(error);
    }
    const nonce = crypto.randomUUID();
    const deadline = Date.now() + timeoutMs;
    const request = JSON.stringify({ ...identity, nonce, deadline, type, payload }) + '\n';
    return new Promise((resolve, reject) => {
        const socket = openIpcConnection(endpoint);
        let response = '';
        let settled = false;
        const finish = (error, value) => {
            if (settled)
                return;
            settled = true;
            socket.destroy();
            error ? reject(error) : resolve(value);
        };
        socket.setTimeout(timeoutMs, () => finish(new Error('Workspace IPC timed out')));
        socket.once('error', (error) => finish(error));
        socket.once('connect', () => writeIpcRequest(socket, endpoint, request));
        socket.on('data', (chunk) => {
            response += chunk.toString('utf8');
            if (Buffer.byteLength(response, 'utf8') > IPC_MAX_RESPONSE_BYTES) {
                finish(new Error('Workspace IPC response is too large'));
                return;
            }
            const newline = response.indexOf('\n');
            if (newline < 0)
                return;
            try {
                const value = JSON.parse(response.slice(0, newline));
                if (value.workspace_id !== identity.workspace_id ||
                    value.lease_id !== identity.lease_id ||
                    value.fencing_epoch !== identity.fencing_epoch ||
                    value.nonce !== nonce) {
                    finish(new Error('Workspace IPC response identity differs'));
                }
                else if (value.ok !== true) {
                    finish(new Error(`Workspace IPC rejected request: ${String(value.error_code || 'unknown')}`));
                }
                else {
                    finish(undefined, value.data);
                }
            }
            catch {
                finish(new Error('Workspace IPC response is invalid'));
            }
        });
    });
}
function isRecord(value) {
    return typeof value === 'object' && value !== null && !Array.isArray(value);
}
function processErrorText(value) {
    return value
        .toString('utf8')
        .replace(/https?:\/\/[^\s]+/gi, '[REDACTED_URL]')
        .replace(/[\r\n]+/g, ' ')
        .slice(0, 512)
        .trim();
}
function waitForProcess(child, label, includeStderr = true) {
    const stderr = [];
    let stderrBytes = 0;
    child.stderr?.on('data', (raw) => {
        if (stderrBytes >= MAX_PROCESS_STDERR_BYTES)
            return;
        const chunk = Buffer.isBuffer(raw) ? raw : Buffer.from(raw);
        const remaining = MAX_PROCESS_STDERR_BYTES - stderrBytes;
        stderr.push(chunk.subarray(0, remaining));
        stderrBytes += Math.min(chunk.length, remaining);
    });
    return new Promise((resolve, reject) => {
        let settled = false;
        const finish = (error) => {
            if (settled)
                return;
            settled = true;
            error ? reject(error) : resolve();
        };
        child.once('error', () => finish(new Error(`${label} could not start`)));
        child.once('close', (code, signal) => {
            if (code === 0) {
                finish();
                return;
            }
            const detail = includeStderr
                ? processErrorText(Buffer.concat(stderr))
                : '';
            finish(new Error(`${label} failed${detail ? `: ${detail}` : ''}` +
                `${signal ? ` (${signal})` : ''}`));
        });
    });
}
async function runCaptured(command, args, cwd, maxOutputBytes) {
    const child = (0, child_process_1.spawn)(command, args, {
        cwd,
        shell: false,
        windowsHide: true,
        stdio: ['ignore', 'pipe', 'pipe'],
    });
    const completion = waitForProcess(child, command);
    const chunks = [];
    let size = 0;
    let tooLarge = false;
    if (!child.stdout)
        throw new Error(`${command} output is unavailable`);
    for await (const raw of child.stdout) {
        const chunk = Buffer.isBuffer(raw) ? raw : Buffer.from(raw);
        size += chunk.length;
        if (size > maxOutputBytes) {
            tooLarge = true;
            child.kill('SIGKILL');
            break;
        }
        chunks.push(chunk);
    }
    try {
        await completion;
    }
    catch (error) {
        if (!tooLarge)
            throw error;
    }
    if (tooLarge)
        throw new Error(`${command} output exceeds the safe limit`);
    return Buffer.concat(chunks, size);
}
function workspaceGitBootstrapConfig() {
    const root = String(process.env.SM_WORKSPACE_DIR || '');
    const remote = String(process.env.SM_WORKSPACE_GIT_REMOTE_URL || '');
    const branch = String(process.env.SM_WORKSPACE_GIT_DEFAULT_BRANCH || '');
    const mirrorPath = String(process.env.SM_WORKSPACE_GIT_MIRROR_PATH || '');
    if (!remote && !branch)
        return undefined;
    let parsed;
    try {
        parsed = new URL(remote);
    }
    catch {
        throw new Error('Workspace Git remote is invalid');
    }
    if (!path.isAbsolute(root) ||
        !isSafeGitRemote(parsed) ||
        !/^[A-Za-z0-9][A-Za-z0-9._/-]{0,99}$/.test(branch) ||
        branch.includes('..') ||
        branch.includes('//') ||
        branch.includes('/.') ||
        branch.endsWith('/') ||
        branch.endsWith('.') ||
        branch.endsWith('.lock')) {
        throw new Error('Workspace Git bootstrap configuration is invalid');
    }
    if (mirrorPath) {
        if (!path.isAbsolute(mirrorPath) ||
            mirrorPath.includes('..') ||
            mirrorPath.includes('//') ||
            mirrorPath.includes('\x00') ||
            mirrorPath.length > 1024) {
            throw new Error('Workspace Git mirror path is invalid');
        }
    }
    return { root, remote, branch, mirrorPath };
}
async function gitCommandSucceeds(args, cwd) {
    try {
        await runCaptured(GIT_BINARY, args, cwd, MAX_PROCESS_STDERR_BYTES);
        return true;
    }
    catch {
        return false;
    }
}
function retryDelay() {
    return new Promise((resolve) => setTimeout(resolve, GIT_BOOTSTRAP_RETRY_MS));
}
async function initializeWorkspaceRepository() {
    const config = workspaceGitBootstrapConfig();
    if (!config)
        return;
    const { root, remote, branch, mirrorPath } = config;
    const realRoot = await fs.promises.realpath(root);
    if (realRoot !== root)
        throw new Error('Workspace Git root differs from its mounted path');
    const gitDirectory = path.join(root, '.git');
    let initialized = false;
    try {
        initialized = (await fs.promises.lstat(gitDirectory)).isDirectory();
    }
    catch (error) {
        if (error.code !== 'ENOENT')
            throw error;
    }
    if (!initialized) {
        const entries = await fs.promises.readdir(root);
        if (entries.length !== 0) {
            throw new Error('Workspace Git root is non-empty and cannot be initialized');
        }
        await runCaptured(GIT_BINARY, ['init', '-b', branch], root, MAX_PROCESS_STDERR_BYTES);
    }
    let configuredRemote = '';
    try {
        configuredRemote = (await runCaptured(GIT_BINARY, ['remote', 'get-url', 'origin'], root, MAX_PROCESS_STDERR_BYTES)).toString('utf8').trim();
    }
    catch {
        await runCaptured(GIT_BINARY, ['remote', 'add', 'origin', remote], root, MAX_PROCESS_STDERR_BYTES);
        configuredRemote = remote;
    }
    if (configuredRemote !== remote) {
        throw new Error('Workspace Git origin differs from the bound repository');
    }
    // Empty repositories have no remote ref for `checkout --track` to discover.
    // Declare the bound branch's upstream before the first user commit so the
    // ordinary `git push` workflow publishes it instead of requiring a manual
    // `git push --set-upstream origin <branch>` recovery command.  Keep these
    // settings scoped to the bound branch; a later checkout --track refreshes
    // the same relationship when the remote already has history.
    await runCaptured(GIT_BINARY, ['config', '--local', `branch.${branch}.remote`, 'origin'], root, MAX_PROCESS_STDERR_BYTES);
    await runCaptured(GIT_BINARY, ['config', '--local', `branch.${branch}.merge`, `refs/heads/${branch}`], root, MAX_PROCESS_STDERR_BYTES);
    if (await gitCommandSucceeds(['rev-parse', '--verify', 'HEAD'], root))
        return;
    const deadline = Date.now() + GIT_BOOTSTRAP_TIMEOUT_MS;
    let remoteBranchOutput;
    while (true) {
        try {
            remoteBranchOutput = await runCaptured(GIT_BINARY, ['ls-remote', '--heads', 'origin', branch], root, MAX_PROCESS_STDERR_BYTES);
            break;
        }
        catch {
            if (Date.now() >= deadline) {
                throw new Error('Workspace Git remote probe timed out');
            }
            await retryDelay();
        }
    }
    if (!remoteBranchOutput.toString('utf8').trim()) {
        // An empty SCM repository has no branch to fetch yet.  Keep the local
        // branch created above. The first user commit will create the remote
        // branch and publish it.
        await vscode.commands.executeCommand('git.refresh');
        return;
    }
    const fetchArgs = mirrorPath
        ? ['fetch', '--no-tags', '--reference', mirrorPath, 'origin', branch]
        : ['fetch', '--no-tags', 'origin', branch];
    while (true) {
        if (await gitCommandSucceeds(fetchArgs, root)) {
            break;
        }
        if (Date.now() >= deadline) {
            throw new Error('Workspace Git fetch timed out');
        }
        await retryDelay();
    }
    if (!(await gitCommandSucceeds(['rev-parse', '--verify', `origin/${branch}`], root))) {
        // The remote may have changed while the bootstrap was running.  Keep the
        // local branch authoritative only when the remote probe found no branch.
        await vscode.commands.executeCommand('git.refresh');
        return;
    }
    await runCaptured(GIT_BINARY, ['checkout', '-B', branch, '--track', `origin/${branch}`], root, MAX_PROCESS_STDERR_BYTES);
    await vscode.commands.executeCommand('git.refresh');
}
async function getGitRepositories() {
    const gitExtension = vscode.extensions.getExtension('vscode.git');
    const git = gitExtension
        ? (gitExtension.isActive ? gitExtension.exports : await gitExtension.activate())
        : undefined;
    const repositories = git?.getAPI?.(1)?.repositories;
    return Array.isArray(repositories) ? repositories : [];
}
function pathIsWithin(root, candidate) {
    const relative = path.relative(root, candidate);
    return relative === '' || (!relative.startsWith(`..${path.sep}`) && relative !== '..' && !path.isAbsolute(relative));
}
async function archiveRepositoryRoot(repository) {
    const configuredRoot = String(process.env.SM_WORKSPACE_DIR || '');
    const repositoryPath = String(repository?.rootUri?.fsPath || '');
    if (!path.isAbsolute(configuredRoot) || !path.isAbsolute(repositoryPath)) {
        throw new Error('Workspace repository root is invalid');
    }
    const workspaceRoot = await fs.promises.realpath(configuredRoot);
    const repositoryRoot = await fs.promises.realpath(repositoryPath);
    if (!pathIsWithin(workspaceRoot, repositoryRoot)) {
        throw new Error('Git repository is outside the workspace volume');
    }
    return repositoryRoot;
}
async function gitLsFiles(repositoryRoot) {
    const output = await runCaptured(GIT_BINARY, ['ls-files', '--cached', '--others', '--exclude-standard', '-z'], repositoryRoot, MAX_GIT_FILE_LIST_BYTES);
    const realRoot = await fs.promises.realpath(repositoryRoot);
    const files = [];
    const seen = new Set();
    let offset = 0;
    while (offset < output.length) {
        const end = output.indexOf(0, offset);
        if (end < 0)
            throw new Error('Git returned an invalid file list');
        const encoded = output.subarray(offset, end);
        offset = end + 1;
        if (!encoded.length || encoded.length > MAX_GIT_PATH_BYTES) {
            throw new Error('Git path length is invalid');
        }
        const relativePath = encoded.toString('utf8');
        if (!Buffer.from(relativePath, 'utf8').equals(encoded) ||
            path.posix.isAbsolute(relativePath) ||
            relativePath.includes('\\') ||
            /[\x00-\x1f\x7f]/.test(relativePath) ||
            relativePath.split('/').some((part) => !part || part === '.' || part === '..') ||
            seen.has(relativePath)) {
            throw new Error('Git returned an unsafe file path');
        }
        seen.add(relativePath);
        const absolutePath = path.join(repositoryRoot, ...relativePath.split('/'));
        let stat;
        try {
            stat = await fs.promises.lstat(absolutePath);
        }
        catch (error) {
            if (error.code === 'ENOENT')
                continue;
            throw error;
        }
        const realParent = await fs.promises.realpath(path.dirname(absolutePath));
        if (!pathIsWithin(realRoot, realParent)) {
            throw new Error('Git path escapes the repository root');
        }
        if (stat.isDirectory()) {
            throw new Error('Git submodules must be materialized before submission');
        }
        if (stat.isSymbolicLink()) {
            throw new Error('Training code cannot contain symbolic links');
        }
        if (!stat.isFile()) {
            throw new Error('Git source contains an unsupported file type');
        }
        files.push(encoded);
    }
    if (!files.length)
        throw new Error('Git repository has no source files to submit');
    files.sort(Buffer.compare);
    return files;
}
function sameGitFiles(left, right) {
    return left.length === right.length && left.every((item, index) => item.equals(right[index]));
}
function createArchive(repositoryRoot, files) {
    const tar = (0, child_process_1.spawn)(TAR_BINARY, [
        '--create',
        '--file=-',
        `--directory=${repositoryRoot}`,
        '--null',
        '--verbatim-files-from',
        '--no-recursion',
        '--files-from=-',
        '--sort=name',
        '--mtime=@0',
        '--owner=0',
        '--group=0',
        '--numeric-owner',
        '--format=gnu',
    ], {
        shell: false,
        windowsHide: true,
        stdio: ['pipe', 'pipe', 'pipe'],
    });
    const gzip = (0, child_process_1.spawn)(GZIP_BINARY, ['-n'], {
        shell: false,
        windowsHide: true,
        stdio: ['pipe', 'pipe', 'pipe'],
    });
    if (!tar.stdin || !tar.stdout || !gzip.stdin || !gzip.stdout) {
        tar.kill('SIGKILL');
        gzip.kill('SIGKILL');
        throw new Error('Archive process streams are unavailable');
    }
    const encodedFiles = Buffer.concat(files.flatMap((item) => [item, Buffer.from([0])]));
    tar.stdin.on('error', () => undefined);
    tar.stdin.end(encodedFiles);
    const tarPipe = (0, promises_1.pipeline)(tar.stdout, gzip.stdin);
    const done = Promise.all([
        waitForProcess(tar, 'tar'),
        tarPipe,
        waitForProcess(gzip, 'gzip'),
    ]).then(() => undefined);
    return { output: gzip.stdout, processes: [tar, gzip], done };
}
function killProcesses(processes) {
    for (const child of processes) {
        if (child.exitCode === null && child.signalCode === null)
            child.kill('SIGKILL');
    }
}
async function measureArchive(repositoryRoot, files) {
    const archive = createArchive(repositoryRoot, files);
    const digest = crypto.createHash('sha256');
    let sizeBytes = 0;
    try {
        for await (const raw of archive.output) {
            const chunk = Buffer.isBuffer(raw) ? raw : Buffer.from(raw);
            sizeBytes += chunk.length;
            if (sizeBytes > MAX_ARCHIVE_BYTES) {
                throw new Error('Workspace code archive exceeds 10 GiB');
            }
            digest.update(chunk);
        }
        await archive.done;
    }
    catch (error) {
        killProcesses(archive.processes);
        await Promise.allSettled([archive.done]);
        throw error;
    }
    if (sizeBytes < 1)
        throw new Error('Workspace code archive is empty');
    return { contentHash: digest.digest('hex'), sizeBytes };
}
async function uploadArchive(repositoryRoot, files, expected, uploadUrl) {
    const parsedUploadUrl = new URL(uploadUrl);
    if (!isHttpsOrLoopbackHttp(parsedUploadUrl))
        throw new Error('Code upload URL is invalid');
    const curlArguments = [
        '--disable',
        '--fail',
        '--silent',
        '--show-error',
        '--proto', parsedUploadUrl.protocol === 'https:' ? '=https' : '=http',
        ...(parsedUploadUrl.protocol === 'https:' ? ['--tlsv1.2'] : []),
        '--connect-timeout', '10',
        '--max-time', String(UPLOAD_TIMEOUT_SECONDS),
        '--request', 'PUT',
        '--header', 'Content-Type: application/octet-stream',
        '--header', `Content-Length: ${expected.sizeBytes}`,
        '--header', 'Expect:',
        // `--upload-file -` makes curl send both Content-Length and chunked
        // Transfer-Encoding when stdin is a pipe.  S3 storage rejects that ambiguous
        // request; --data-binary @- preserves the fixed-length PUT contract.
        '--data-binary', '@-',
        uploadUrl,
    ];
    // curl deliberately ignores the uppercase HTTP_PROXY variable.  Local
    // E2E presigned URLs use a *.localhost HTTP origin and must still traverse
    // the Runtime egress sidecar; production HTTPS uploads keep curl's normal
    // HTTPS_PROXY behaviour and never use this loopback-only adapter.
    if (parsedUploadUrl.protocol === 'http:' && parsedUploadUrl.hostname.endsWith('.localhost')) {
        const localProxyUrl = `${'http:'}//sm-egress-proxy:3128`;
        // curl treats every *.localhost host as loopback when NO_PROXY contains
        // localhost.  The Runtime container must still traverse the dedicated
        // egress sidecar, which is the only component allowed to reach the host
        // storage endpoint in local development.
        curlArguments.unshift('--noproxy', '', '--proxy', localProxyUrl);
    }
    const curl = (0, child_process_1.spawn)(CURL_BINARY, curlArguments, {
        shell: false,
        windowsHide: true,
        stdio: ['pipe', 'ignore', 'pipe'],
    });
    if (!curl.stdin) {
        curl.kill('SIGKILL');
        throw new Error('Code upload stream is unavailable');
    }
    const archive = createArchive(repositoryRoot, files);
    const digest = crypto.createHash('sha256');
    let sizeBytes = 0;
    const meter = new stream_1.Transform({
        transform(chunk, _encoding, callback) {
            sizeBytes += chunk.length;
            if (sizeBytes > expected.sizeBytes || sizeBytes > MAX_ARCHIVE_BYTES) {
                callback(new Error('Workspace code changed while it was being archived'));
                return;
            }
            digest.update(chunk);
            callback(null, chunk);
        },
    });
    const transfer = (0, promises_1.pipeline)(archive.output, meter, curl.stdin);
    // Preserve curl's sanitized diagnostic so a failed presigned upload can be
    // distinguished from an archive race or IPC failure.  `processErrorText`
    // strips URLs before the error reaches the UI/logs, so this does not expose
    // signed storage credentials.
    const curlDone = waitForProcess(curl, 'code upload');
    try {
        await Promise.all([archive.done, transfer, curlDone]);
    }
    catch (error) {
        killProcesses([...archive.processes, curl]);
        await Promise.allSettled([archive.done, transfer, curlDone]);
        throw error;
    }
    if (sizeBytes !== expected.sizeBytes ||
        digest.digest('hex') !== expected.contentHash) {
        throw new Error('Workspace code changed while it was being archived');
    }
}
function exactFields(value, fields) {
    return Object.keys(value).sort().join('\0') === [...fields].sort().join('\0');
}
function preparedUpload(value, expected) {
    if (!isRecord(value) ||
        !exactFields(value, ['upload_id', 'content_hash', 'size_bytes', 'presigned_put_url']) ||
        typeof value.upload_id !== 'string' ||
        typeof value.presigned_put_url !== 'string' ||
        value.content_hash !== expected.contentHash ||
        value.size_bytes !== expected.sizeBytes) {
        throw new Error('Code upload preparation response is invalid');
    }
    const uuid = /^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;
    if (!uuid.test(value.upload_id))
        throw new Error('Code upload ID is invalid');
    const url = new URL(value.presigned_put_url);
    if (!isHttpsOrLoopbackHttp(url) || !url.hostname || url.username || url.password || url.hash) {
        throw new Error('Code upload URL is invalid');
    }
    return { uploadId: value.upload_id, uploadUrl: value.presigned_put_url };
}
function completedUpload(value) {
    if (!isRecord(value) ||
        !exactFields(value, ['snapshot_id', 'status']) ||
        typeof value.snapshot_id !== 'string' ||
        !['pending', 'running', 'ready'].includes(String(value.status))) {
        throw new Error('Code upload completion response is invalid');
    }
    const uuid = /^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;
    if (!uuid.test(value.snapshot_id))
        throw new Error('Workspace code is unavailable');
    return value.snapshot_id;
}
function submittedOperation(value) {
    if (!isRecord(value) ||
        !exactFields(value, ['accepted', 'operation_id', 'state']) ||
        value.accepted !== true ||
        typeof value.operation_id !== 'string' ||
        typeof value.state !== 'string' ||
        !['pending', 'running', 'succeeded', 'failed', 'cancelled'].includes(value.state)) {
        throw new Error('Training submission response is invalid');
    }
    const uuid = /^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;
    if (!uuid.test(value.operation_id))
        throw new Error('Training operation ID is invalid');
    return { accepted: true, operation_id: value.operation_id, state: value.state };
}
class RegisteredIpcConnection {
    socket;
    reconnectTimer;
    reconnectDelayMs = 1_000;
    buffer = '';
    disposed = false;
    registered = false;
    registrationNonce = '';
    stopNoticeNonce = '';
    stopNoticeTimer;
    stopNoticeStatusBar;
    start() {
        this.connect();
    }
    dispose() {
        this.disposed = true;
        if (this.reconnectTimer)
            clearTimeout(this.reconnectTimer);
        this.reconnectTimer = undefined;
        this.clearStopNotice();
        this.socket?.destroy();
        this.socket = undefined;
    }
    clearStopNotice() {
        if (this.stopNoticeTimer)
            clearInterval(this.stopNoticeTimer);
        this.stopNoticeTimer = undefined;
        this.stopNoticeStatusBar?.dispose();
        this.stopNoticeStatusBar = undefined;
        this.stopNoticeNonce = '';
    }
    connect() {
        if (this.disposed || this.socket)
            return;
        let identity;
        let endpoint;
        try {
            identity = runtimeIdentity();
            endpoint = ipcEndpoint();
        }
        catch {
            console.error('[Tenon Workspace Control] IPC_IDENTITY_UNAVAILABLE');
            this.scheduleReconnect();
            return;
        }
        const socket = openIpcConnection(endpoint);
        this.socket = socket;
        this.buffer = '';
        this.registered = false;
        socket.setTimeout(IPC_TIMEOUT_MS, () => {
            if (!this.registered)
                socket.destroy();
        });
        socket.once('error', (error) => {
            console.error(`[Tenon Workspace Control] IPC_CONNECT_FAILED:${String(error.code || 'UNKNOWN')}`);
            socket.destroy();
        });
        socket.once('close', () => {
            if (this.socket === socket)
                this.socket = undefined;
            this.registered = false;
            this.buffer = '';
            this.scheduleReconnect();
        });
        socket.once('connect', () => {
            this.registrationNonce = crypto.randomUUID();
            writeIpcRequest(socket, endpoint, JSON.stringify({
                ...identity,
                nonce: this.registrationNonce,
                deadline: Date.now() + IPC_TIMEOUT_MS,
                type: 'register',
                payload: {
                    protocol_version: IPC_PROTOCOL_VERSION,
                    extension_version: EXTENSION_VERSION,
                },
            }) + '\n');
        });
        socket.on('data', (chunk) => this.receive(socket, identity, chunk));
    }
    scheduleReconnect() {
        if (this.disposed || this.reconnectTimer)
            return;
        const delay = this.reconnectDelayMs;
        this.reconnectDelayMs = Math.min(this.reconnectDelayMs * 2, RECONNECT_MAX_MS);
        this.reconnectTimer = setTimeout(() => {
            this.reconnectTimer = undefined;
            this.connect();
        }, delay);
    }
    receive(socket, identity, chunk) {
        if (this.socket !== socket)
            return;
        this.buffer += chunk.toString('utf8');
        if (Buffer.byteLength(this.buffer, 'utf8') > IPC_MAX_RESPONSE_BYTES) {
            socket.destroy();
            return;
        }
        let newline = this.buffer.indexOf('\n');
        while (newline >= 0) {
            const line = this.buffer.slice(0, newline);
            this.buffer = this.buffer.slice(newline + 1);
            void this.handleLine(socket, identity, line);
            newline = this.buffer.indexOf('\n');
        }
    }
    async handleLine(socket, identity, line) {
        let message;
        try {
            const parsed = JSON.parse(line);
            if (!isRecord(parsed))
                throw new Error('message is not an object');
            message = parsed;
        }
        catch {
            socket.destroy();
            return;
        }
        if (message.workspace_id !== identity.workspace_id ||
            message.lease_id !== identity.lease_id ||
            message.fencing_epoch !== identity.fencing_epoch) {
            socket.destroy();
            return;
        }
        if (!this.registered) {
            if (message.nonce !== this.registrationNonce || message.ok !== true) {
                socket.destroy();
                return;
            }
            this.registered = true;
            this.reconnectDelayMs = 1_000;
            socket.setTimeout(0);
            return;
        }
        if (message.type !== 'prepare_stop' && message.type !== 'stop_notice') {
            socket.destroy();
            return;
        }
        const noncePattern = /^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;
        if (message.type === 'prepare_stop') {
            const request = message;
            if (!noncePattern.test(String(request.nonce || '')) ||
                !Number.isSafeInteger(request.deadline) ||
                request.deadline < Date.now() ||
                request.deadline > Date.now() + 30_000 ||
                !isRecord(request.payload) ||
                Object.keys(request.payload).length !== 1 ||
                typeof request.payload.reason !== 'string') {
                socket.destroy();
                return;
            }
            const result = await prepareStopSnapshot(request.deadline);
            if (this.socket !== socket || !this.registered || request.deadline < Date.now())
                return;
            socket.write(JSON.stringify({
                ...identity,
                nonce: request.nonce,
                deadline: request.deadline,
                type: 'prepare_stop_result',
                payload: result,
            }) + '\n');
            return;
        }
        const request = message;
        if (!noncePattern.test(String(request.nonce || '')) ||
            !Number.isSafeInteger(request.deadline) ||
            request.deadline < Date.now() ||
            request.deadline > Date.now() + STOP_NOTICE_DEADLINE_MAX_MS ||
            !isRecord(request.payload) ||
            Object.keys(request.payload).length !== 4 ||
            typeof request.payload.reason !== 'string' ||
            !STOP_NOTICE_REASONS.has(request.payload.reason) ||
            !Number.isSafeInteger(request.payload.countdown_seconds) ||
            request.payload.countdown_seconds < STOP_NOTICE_MIN_SECONDS ||
            request.payload.countdown_seconds > STOP_NOTICE_MAX_SECONDS ||
            typeof request.payload.cancellable !== 'boolean' ||
            !Number.isSafeInteger(request.payload.effective_at) ||
            request.payload.effective_at < Date.now() - STOP_NOTICE_DEADLINE_MAX_MS ||
            request.payload.effective_at > Date.now() + 30_000) {
            socket.destroy();
            return;
        }
        if (!vscode.workspace.getConfiguration('tenonWorkspace').get('stopNotice.enabled', true)) {
            socket.write(JSON.stringify({
                ...identity,
                nonce: request.nonce,
                deadline: request.deadline,
                type: 'stop_notice_ack',
                payload: { received: false },
            }) + '\n');
            return;
        }
        this.showStopNotice(request);
        socket.write(JSON.stringify({
            ...identity,
            nonce: request.nonce,
            deadline: request.deadline,
            type: 'stop_notice_ack',
            payload: { received: true },
        }) + '\n');
    }
    showStopNotice(request) {
        this.clearStopNotice();
        this.stopNoticeNonce = request.nonce;
        const stopAt = Date.now() + request.payload.countdown_seconds * 1_000;
        const statusBar = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Right, 100);
        statusBar.name = 'Tenon Workspace Stop Countdown';
        statusBar.tooltip = localize('Workspace stop countdown');
        this.stopNoticeStatusBar = statusBar;
        statusBar.show();
        const update = () => {
            if (this.stopNoticeNonce !== request.nonce)
                return;
            const remaining = Math.max(0, Math.ceil((stopAt - Date.now()) / 1_000));
            statusBar.text = `$(warning) ${localize('Workspace stops in {0}s', remaining)}`;
            if (remaining === 0)
                this.clearStopNotice();
        };
        update();
        this.stopNoticeTimer = setInterval(update, 1_000);
        const continueRunning = localize('Continue running');
        void vscode.window.showWarningMessage(localize('Workspace will stop in {0} seconds ({1}).', request.payload.countdown_seconds, request.payload.reason), ...(request.payload.cancellable ? [continueRunning] : [])).then((selection) => {
            if (selection !== continueRunning ||
                this.stopNoticeNonce !== request.nonce)
                return;
            void reportActivity('user_cancel_stop_notice').catch(() => undefined);
            this.clearStopNotice();
        });
    }
}
async function getDirtySummary() {
    const allDirtyDocuments = vscode.workspace.textDocuments
        .filter((document) => document.isDirty)
        .map((document, index) => document.isUntitled
        ? `untitled:${index + 1}`
        : vscode.workspace.asRelativePath(document.uri, false).slice(0, MAX_SUMMARY_TEXT));
    const repositories = await getGitRepositories();
    const allRepositories = repositories.map((repository) => ({
        root: vscode.workspace.asRelativePath(repository.rootUri, false).slice(0, MAX_SUMMARY_TEXT),
        branch: String(repository.state?.HEAD?.name || '').slice(0, 255),
        commit: String(repository.state?.HEAD?.commit || '').slice(0, 64),
        has_upstream: repository.state?.HEAD?.upstream !== undefined,
        ahead: Number(repository.state?.HEAD?.ahead || 0),
        behind: Number(repository.state?.HEAD?.behind || 0),
        working_tree_changes: Number(repository.state?.workingTreeChanges?.length || 0),
        index_changes: Number(repository.state?.indexChanges?.length || 0),
        merge_changes: Number(repository.state?.mergeChanges?.length || 0),
        untracked_changes: Number(repository.state?.untrackedChanges?.length || 0),
    }));
    return {
        dirty_documents: allDirtyDocuments.slice(0, MAX_DIRTY_DOCUMENTS),
        dirty_documents_truncated: allDirtyDocuments.length > MAX_DIRTY_DOCUMENTS,
        repositories: allRepositories.slice(0, MAX_GIT_REPOSITORIES),
        repositories_truncated: allRepositories.length > MAX_GIT_REPOSITORIES,
        active_terminals: vscode.window.terminals.length,
        active_tasks: vscode.tasks.taskExecutions.length,
        debug_active: vscode.debug.activeDebugSession !== undefined,
    };
}
async function beforePrepareStopDeadline(operation, deadline, fallback) {
    const remaining = deadline - Date.now() - PREPARE_STOP_DEADLINE_MARGIN_MS;
    if (remaining <= 0)
        return fallback;
    const timeoutMs = Math.min(PREPARE_STOP_STEP_TIMEOUT_MS, remaining);
    let timer;
    try {
        return await Promise.race([
            operation.catch(() => fallback),
            new Promise((resolve) => {
                timer = setTimeout(() => resolve(fallback), timeoutMs);
            }),
        ]);
    }
    finally {
        if (timer)
            clearTimeout(timer);
    }
}
const FAILED_DIRTY_SUMMARY = {
    dirty_documents: [],
    dirty_documents_truncated: false,
    repositories: [],
    repositories_truncated: false,
    active_terminals: 0,
    active_tasks: 0,
    debug_active: false,
    collection_failed: true,
};
async function prepareStopSnapshot(deadline = Date.now() + IPC_TIMEOUT_MS) {
    const saved = await beforePrepareStopDeadline(Promise.resolve(vscode.commands.executeCommand('workbench.action.files.saveAll')).then(() => true), deadline, false);
    const dirty = await beforePrepareStopDeadline(getDirtySummary(), deadline, FAILED_DIRTY_SUMMARY);
    return { saved, dirty };
}
async function prepareStop() {
    return prepareStopSnapshot();
}
function submissionRepository(dirty) {
    if (dirty.dirty_documents_truncated ||
        dirty.repositories_truncated ||
        dirty.dirty_documents.length ||
        dirty.repositories.length !== 1) {
        throw new Error('Save all documents and open exactly one Git repository before submission');
    }
    const repository = dirty.repositories[0];
    const counts = [
        repository.ahead,
        repository.behind,
        repository.working_tree_changes,
        repository.index_changes,
        repository.merge_changes,
        repository.untracked_changes,
    ];
    if (!/^(?:[0-9a-f]{40}|[0-9a-f]{64})$/.test(repository.commit) ||
        counts.some((value) => !Number.isSafeInteger(value) || value < 0)) {
        throw new Error('Git repository state is unavailable for submission');
    }
    return repository;
}
function isCleanAndPushed(repository) {
    return repository.has_upstream === true &&
        repository.ahead === 0 &&
        repository.working_tree_changes === 0 &&
        repository.index_changes === 0 &&
        repository.merge_changes === 0 &&
        repository.untracked_changes === 0;
}
async function createDirtySnapshot(dirty, submissionId) {
    const summary = submissionRepository(dirty);
    const repositories = await getGitRepositories();
    if (repositories.length !== 1)
        throw new Error('Git repository changed during submission');
    const repository = repositories[0];
    const currentRoot = vscode.workspace.asRelativePath(repository.rootUri, false).slice(0, MAX_SUMMARY_TEXT);
    if (currentRoot !== summary.root)
        throw new Error('Git repository changed during submission');
    const repositoryRoot = await archiveRepositoryRoot(repository);
    const files = await gitLsFiles(repositoryRoot);
    const descriptor = await measureArchive(repositoryRoot, files);
    const prepared = preparedUpload(await sendIpc('action', {
        name: 'prepare_snapshot_upload',
        input: {
            source_filename: `workspace-code-${submissionId}.tar.gz`,
            size_bytes: descriptor.sizeBytes,
            content_hash: descriptor.contentHash,
        },
    }, 30_000), descriptor);
    await uploadArchive(repositoryRoot, files, descriptor, prepared.uploadUrl);
    const currentFiles = await gitLsFiles(repositoryRoot);
    if (!sameGitFiles(files, currentFiles)) {
        throw new Error('Workspace files changed during submission');
    }
    return completedUpload(await sendIpc('action', {
        name: 'complete_snapshot_upload',
        input: { upload_id: prepared.uploadId },
    }, 30_000));
}
async function readTraining(kind, page = 1, id) {
    const value = await sendIpc('action', { name: 'training_read', input: { kind, page, ...(id ? { id } : {}) } }, 20000);
    if (!isRecord(value))
        throw new Error('训练服务响应无效');
    return value;
}
async function chooseTraining(title, kind, parent) {
    let page = 1;
    for (;;) {
        const value = await readTraining(kind, page, parent);
        if (!Array.isArray(value.items) || typeof value.more !== 'boolean')
            throw new Error('训练列表无效');
        const choices = value.items.map(item => {
            if (!isRecord(item) || typeof item.id !== 'string' || !UUID_PATTERN.test(item.id) ||
                typeof item.label !== 'string' || typeof item.state !== 'string')
                throw new Error('训练条目无效');
            return { id: item.id, label: item.label, description: item.state };
        });
        if (kind === 'jobs')
            choices.push({ id: 'project', label: '查看项目全部任务' });
        if (page > 1)
            choices.push({ id: 'previous', label: '上一页' });
        if (value.more)
            choices.push({ id: 'next', label: '下一页' });
        if (!choices.length) {
            await vscode.window.showInformationMessage(title + ' · 暂无可用记录');
            return undefined;
        }
        const choice = await vscode.window.showQuickPick(choices, { title, ignoreFocusOut: true });
        if (choice?.id === 'next')
            page++;
        else if (choice?.id === 'previous')
            page--;
        else if (choice?.id === 'project')
            return chooseTraining('项目任务', 'project_jobs');
        else
            return choice;
    }
}
async function trainingForm() {
    const experiment = await chooseTraining('选择实验', 'experiments');
    if (!experiment)
        return;
    const preset = await chooseTraining('选择运行环境', 'environments');
    if (!preset)
        return;
    const version = await chooseTraining('选择环境版本 · ' + preset.label, 'versions', preset.id);
    if (!version)
        return;
    const datasets = [];
    for (;;) {
        const action = await vscode.window.showQuickPick(['添加数据集', datasets.length ? '完成选择' : '不使用数据集'], { title: '训练数据 · 已选 ' + datasets.length });
        if (!action)
            return;
        if (action !== '添加数据集')
            break;
        const dataset = await chooseTraining('选择数据集', 'datasets');
        if (!dataset)
            return;
        const revision = await chooseTraining('选择数据版本 · ' + dataset.label, 'revisions', dataset.id);
        if (!revision)
            return;
        if (!datasets.some(item => item.id === revision.id))
            datasets.push({ ...revision, label: dataset.label + ' ' + revision.label });
    }
    const device = await vscode.window.showQuickPick(['CPU', 'GPU'], { title: '算力资源' });
    if (!device)
        return;
    const count = device === 'CPU' ? '1' : await vscode.window.showInputBox({
        title: 'GPU 数量', value: '1', validateInput: v => /^[1-9][0-9]{0,2}$/.test(v) ? undefined : '请输入正整数',
    });
    if (!count)
        return;
    const entrypoint = await vscode.window.showInputBox({
        title: '启动命令', value: 'train.py', validateInput: v => v.trim() ? undefined : '请输入启动命令',
    });
    if (!entrypoint)
        return;
    const args = await vscode.window.showInputBox({
        title: '训练参数', prompt: '每行参数请按 JSON 字符串数组填写，例如 ["--epochs","10"]', value: '[]',
        validateInput: v => {
            try {
                const parsed = JSON.parse(v);
                if (Array.isArray(parsed) && parsed.every(p => typeof p === 'string'))
                    return undefined;
            }
            catch { }
            return '请输入字符串数组';
        },
    });
    if (args === undefined)
        return;
    const name = await vscode.window.showInputBox({ title: '任务名称', value: experiment.label });
    if (name === undefined)
        return;
    const resource = device === 'CPU' ? { kind: 'cpu', vendor: 'cpu', count: 1, min_memory_gb: 0 }
        : { kind: 'gpu', count: Number(count), min_memory_gb: 0 };
    const confirmed = await vscode.window.showInformationMessage(name || experiment.label, {
        modal: true, detail: [experiment.label, preset.label + ' ' + version.label, ...datasets.map(d => d.label),
            device + ' × ' + count, entrypoint + ' ' + args, '保存文件并使用当前代码快照'].join('\n'),
    }, '提交训练');
    if (!confirmed)
        return;
    return { experiment_id: experiment.id, name, config: {
            env_preset_version_id: version.id, dataset_version_ids: datasets.map(d => d.id),
            gpu_request: resource, entrypoint: entrypoint.trim(), args: JSON.parse(args),
        } };
}
async function submitTraining(options) {
    const defaults = vscode.workspace.getConfiguration('tenonWorkspace').get('trainingDefaults', {});
    const provided = isRecord(options) && typeof options.experiment_id === 'string' ? options : await trainingForm();
    if (!provided)
        return;
    const experimentId = String(provided.experiment_id);
    if (!UUID_PATTERN.test(experimentId))
        throw new Error('实验编号无效');
    const defaultConfig = isRecord(defaults.config) ? defaults.config : {};
    const providedConfig = isRecord(provided.config) ? provided.config : {};
    const normalizedOptions = {
        submission_id: crypto.randomUUID(),
        experiment_id: experimentId,
        name: String(provided.name || defaults.name || '').slice(0, 200).trim(),
        priority: Number(provided.priority ?? defaults.priority ?? 0),
        config: { ...defaultConfig, ...providedConfig },
    };
    try {
        await vscode.commands.executeCommand('workbench.action.files.saveAll');
    }
    catch {
        throw new Error('Workspace documents could not be saved');
    }
    const repositories = await getGitRepositories();
    if (repositories.length === 1)
        await repositories[0].status();
    const dirty = await getDirtySummary();
    const repository = submissionRepository(dirty);
    const snapshotId = isCleanAndPushed(repository)
        ? ''
        : await createDirtySnapshot(dirty, normalizedOptions.submission_id);
    const operation = submittedOperation(await sendIpc('action', {
        name: 'submit_training',
        input: { options: normalizedOptions, dirty, snapshot_id: snapshotId },
    }, 30_000));
    await vscode.window.withProgress({
        location: vscode.ProgressLocation.Notification, title: '正在提交训练', cancellable: true,
    }, async (_, token) => {
        for (const delay of [500, 1000, 2000, 4000, 8000, 12000]) {
            await waitForRefresh(delay, token);
            if (token.isCancellationRequested)
                return;
            const status = await sendIpc('action', {
                name: 'training_status', input: { operation_id: operation.operation_id },
            }, 20000).catch(() => undefined);
            if (token.isCancellationRequested)
                return;
            if (!isRecord(status))
                break;
            if (status.state === 'failed' || status.state === 'cancelled') {
                void vscode.window.showErrorMessage('训练未提交，请在工作区查看操作记录。');
                return;
            }
            if (status.state === 'succeeded' && typeof status.job_id === 'string' && UUID_PATTERN.test(status.job_id)) {
                const id = status.job_id;
                void vscode.window.showInformationMessage('训练已提交', '打开详情').then(choice => {
                    if (choice)
                        void openTrainingJob(id);
                });
                return;
            }
        }
        void vscode.window.showInformationMessage(localize('Training submission accepted. Operation ID: {0}', operation.operation_id));
    });
    return operation;
}
function waitForRefresh(delay, token) {
    return new Promise(resolve => {
        const finish = () => { clearTimeout(timer); subscription.dispose(); resolve(); };
        const timer = setTimeout(finish, delay);
        const subscription = token.onCancellationRequested(finish);
    });
}
async function openTrainingJob(jobId) {
    if (jobId === undefined) {
        const job = await chooseTraining('本工作区任务', 'jobs');
        if (!job)
            return false;
        const channel = await vscode.window.showQuickPick(['stdout', 'stderr', '在面板打开详情'], { title: job.label });
        if (!channel)
            return false;
        if (channel === '在面板打开详情')
            return openTrainingJob(job.id);
        const output = vscode.window.createOutputChannel('训练日志 · ' + job.label);
        output.show(true);
        try {
            return await vscode.window.withProgress({
                location: vscode.ProgressLocation.Notification, title: job.label + ' · ' + channel, cancellable: true,
            }, async (progress, token) => {
                let previous = '';
                let delay = 3000;
                while (!token.isCancellationRequested) {
                    if (!vscode.window.state.focused) {
                        await waitForRefresh(10000, token);
                        continue;
                    }
                    const result = await readTraining(channel, 1, job.id);
                    if (token.isCancellationRequested)
                        return false;
                    if (typeof result.text !== 'string' || typeof result.state !== 'string')
                        throw new Error('日志响应无效');
                    output.replace(result.text || '暂无日志');
                    progress.report({ message: result.state });
                    if (['completed', 'failed', 'cancelled', 'stopped'].includes(result.state)) {
                        const action = await vscode.window.showInformationMessage(job.label + ' · ' + result.state, '打开详情', '关闭日志');
                        return action === '打开详情' ? openTrainingJob(job.id) : true;
                    }
                    delay = previous === result.text ? Math.min(30000, delay * 2) : 3000;
                    previous = result.text;
                    await waitForRefresh(delay, token);
                }
                return true;
            });
        }
        finally {
            output.dispose();
        }
    }
    if (typeof jobId !== 'string' || !UUID_PATTERN.test(jobId))
        throw new Error('Training job ID is invalid');
    const page = new URL(`plugins/training-core/jobs/${jobId}`, panelRootUrl());
    return vscode.env.openExternal(vscode.Uri.parse(page.toString()));
}
let lastActivityAt = 0;
function activityStatus(summary) {
    const gitChangeCount = summary.repositories.reduce((total, repository) => total +
        repository.working_tree_changes +
        repository.index_changes +
        repository.merge_changes +
        repository.untracked_changes, 0);
    const dirtyCount = summary.dirty_documents.length + gitChangeCount;
    const complete = !summary.dirty_documents_truncated && !summary.repositories_truncated && summary.repositories.length === 1;
    return {
        dirty_state: dirtyCount > 0 ? 'dirty' : complete ? 'clean' : 'unknown',
        unsaved_file_count: summary.dirty_documents.length,
        git_change_count: gitChangeCount,
        active_terminal_count: vscode.window.terminals.length,
        active_task_count: vscode.tasks.taskExecutions.length,
        debug_active: vscode.debug.activeDebugSession !== undefined,
    };
}
async function reportActivity(kind = 'editor') {
    const now = Date.now();
    if (now - lastActivityAt < ACTIVITY_INTERVAL_MS)
        return;
    lastActivityAt = now;
    let status;
    try {
        status = activityStatus(await getDirtySummary());
    }
    catch {
        status = {
            dirty_state: 'unknown',
            unsaved_file_count: 0,
            git_change_count: 0,
            active_terminal_count: vscode.window.terminals.length,
            active_task_count: vscode.tasks.taskExecutions.length,
            debug_active: vscode.debug.activeDebugSession !== undefined,
        };
    }
    await sendIpc('activity', { kind, occurred_at: new Date(now).toISOString(), status });
}
async function notifyDeferredGitLfs() {
    if (process.env.SM_WORKSPACE_GIT_SSH_BROKER !== '1')
        return;
    const config = workspaceGitBootstrapConfig();
    if (!config)
        return;
    try {
        const files = await runCaptured(GIT_BINARY, ['lfs', 'ls-files', '--long'], config.root, MAX_GIT_FILE_LIST_BYTES);
        if (/^[0-9a-f]{64} - /m.test(files.toString('utf8'))) {
            void vscode.window.showInformationMessage(localize('Some Git LFS files are still pointers. Run git lfs pull in the terminal to download their contents.'));
        }
    }
    catch {
        // A local inspection failure should not interrupt the editor startup.
    }
}
function activate(context) {
    console.log('[Tenon Workspace Control] EXTENSION_ACTIVATED');
    void initializeWorkspaceRepository().then(notifyDeferredGitLfs).catch(() => {
        console.error('[Tenon Workspace Control] GIT_BOOTSTRAP_FAILED');
        void vscode.window.showErrorMessage(localize('Workspace repository initialization failed'));
    });
    const registeredIpc = new RegisteredIpcConnection();
    registeredIpc.start();
    registerWorkspaceStopStatusItem(context);
    context.subscriptions.push(registeredIpc, vscode.commands.registerCommand('workspace.prepareStop', prepareStop), vscode.commands.registerCommand('workspace.endWorkspace', endWorkspace), vscode.commands.registerCommand('workspace.openWorkspaceDashboard', openWorkspaceDashboard), vscode.commands.registerCommand('workspace.openTrainingProject', openTrainingProject), vscode.commands.registerCommand('workspace.submitTraining', submitTraining), vscode.commands.registerCommand('workspace.openTrainingJob', openTrainingJob), vscode.commands.registerCommand('workspace.reportActivity', reportActivity), vscode.commands.registerCommand('workspace.getDirtySummary', getDirtySummary), vscode.workspace.onDidChangeTextDocument(() => void reportActivity('document')), vscode.window.onDidChangeWindowState((event) => event.focused && void reportActivity('focus')), vscode.window.onDidOpenTerminal(() => void reportActivity('terminal')), vscode.tasks.onDidStartTask(() => void reportActivity('task')), vscode.debug.onDidStartDebugSession(() => void reportActivity('debug')), vscode.window.createTreeView('tenonWorkspace.control', {
        treeDataProvider: new WorkspaceControlTreeProvider(),
    }));
}
function deactivate() { }
