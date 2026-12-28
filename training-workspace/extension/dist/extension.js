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
exports.StartupActivityProbe = void 0;
exports.endWorkspace = endWorkspace;
exports.notifyWorkspaceGitLag = notifyWorkspaceGitLag;
exports.scheduleInitialTrainingConsole = scheduleInitialTrainingConsole;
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
const trainingConsole_1 = require("./trainingConsole");
const trainingSse_1 = require("./trainingSse");
const trainingSubmissionAttempt_1 = require("./trainingSubmissionAttempt");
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
const EXTENSION_VERSION = '0.2.0';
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
    'Save and end workspace': '保存并结束工作区',
    'End workspace (unsaved content may be lost)': '结束工作区（未保存内容可能丢失）',
    'The system will attempt to save documents. Unsaved or unverified content may be lost.': '系统会尝试保存文档；无法保存或确认的未落盘内容可能丢失。',
    'Unsaved documents: {0}; active terminals: {1}; active tasks: {2}.': '未保存文档：{0}；运行中终端：{1}；运行中任务：{2}。',
    'Unable to save all documents. Save them in the editor and retry. The workspace is still running.': '无法确认所有文档已保存，工作区仍在运行。',
    'Workspace state changed. Check the current workspace and retry.': '工作区状态已变化，请检查后重试。',
    'Cannot end this workspace right now. The workspace was not confirmed stopped.': '暂时无法结束工作区，尚未确认停止。',
    'Workspace stop requested. Waiting for the result…': '已申请结束工作区，正在等待结果…',
    'Workspace stopped. Your saved files and Git data are kept.': '工作区已结束，已保存文件和 Git 数据已保留。',
    'The stop request was accepted, but the session disconnected before the result could be confirmed.': '停止请求已受理，但会话在确认结果前断开。',
    'The stop request is still being processed.': '停止请求仍在处理，请等待。',
    'Return to training project': '返回训练项目',
    'Use the End workspace command in the editor status bar.': '请使用编辑器状态栏中的结束工作区命令。',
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
    'The workspace is {0} commits behind the remote branch. Local files and edits have been kept. Review your changes and synchronize in Source Control.': '当前工作区落后远端分支 {0} 个提交。本地文件及修改已保留，请在源代码管理中检查修改后同步。',
    'The workspace and remote branch have diverged ({0} local, {1} remote commits). Local files and edits have been kept. Review your changes and synchronize in Source Control.': '当前工作区与远端分支已分叉（本地 {0} 个、远端 {1} 个独有提交）。本地文件及修改已保留，请在源代码管理中检查修改后同步。',
    'Open Source Control': '打开源代码管理',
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
function trainingProjectUrl() {
    const identity = runtimeIdentity();
    const projectId = String(process.env.SM_WORKSPACE_PROJECT_ID || '');
    const page = new URL(`plugins/training-core/projects/${projectId}`, panelRootUrl());
    page.searchParams.set('workspace', identity.workspace_id);
    return page;
}
async function openWorkspaceDashboard() {
    await vscode.window.showInformationMessage(localize('Use the End workspace command in the editor status bar.'));
    return false;
}
async function openTrainingProject() {
    return vscode.env.openExternal(vscode.Uri.parse(trainingProjectUrl().toString()));
}
let endWorkspaceInProgress = false;
async function endWorkspace() {
    if (endWorkspaceInProgress)
        return false;
    endWorkspaceInProgress = true;
    let accepted = false;
    try {
        const identity = runtimeIdentity();
        const confirm = localize('End workspace (unsaved content may be lost)');
        const selection = await vscode.window.showWarningMessage(localize('End this workspace? Saved files and Git data are kept, but terminals, tasks and debug sessions end.'), { modal: true, detail: localize('Unsaved documents: {0}; active terminals: {1}; active tasks: {2}.', vscode.workspace.textDocuments.filter(document => document.isDirty).length, vscode.window.terminals.length, vscode.tasks.taskExecutions.length) + '\n' + localize('The system will attempt to save documents. Unsaved or unverified content may be lost.') }, confirm);
        if (selection !== confirm)
            return false;
        const snapshot = await prepareStopSnapshot(Date.now() + IPC_TIMEOUT_MS, identity, true);
        const dirty = snapshot.dirty;
        if (!sameRuntimeIdentity(identity)) {
            await showStopFailure('stop_intent_stale');
            return false;
        }
        const status = activityStatus(dirty);
        // The owner explicitly accepted potential loss. Best-effort save and
        // telemetry do not fabricate a clean proof; the server still fences the lease.
        await sendIpc('activity', { kind: 'editor', occurred_at: new Date().toISOString(), status });
        if (!sameRuntimeIdentity(identity)) {
            await showStopFailure('stop_intent_stale');
            return false;
        }
        const intent = await sendIpc('action', { name: 'workspace_stop_intent', input: { allow_unsaved: true } }, 20_000);
        if (!isRecord(intent) || intent.ok !== true || !isRecord(intent.stop_intent) || !isRecord(intent.workspace)) {
            await showStopFailure(isRecord(intent) ? intent.error_code : undefined);
            return false;
        }
        const version = intent.stop_intent.workspace_version;
        const token = intent.stop_intent.token;
        if (!Number.isSafeInteger(version) || version !== intent.workspace.version || typeof token !== 'string' || !token || token.length > 4096 || !['running', 'idle'].includes(String(intent.workspace.state))) {
            await showStopFailure(undefined);
            return false;
        }
        if (!sameRuntimeIdentity(identity)) {
            await showStopFailure('stop_intent_stale');
            return false;
        }
        const operationId = crypto.randomUUID();
        const result = await sendIpc('action', { name: 'workspace_stop_request', input: {
                expected_version: version, operation_id: operationId, idempotency_key: crypto.randomUUID(), stop_intent: token,
                allow_unsaved: true,
            } }, 20_000);
        if (!isRecord(result) || result.ok !== true || result.accepted !== true || result.operation_id !== operationId) {
            await showStopFailure(isRecord(result) ? result.error_code : undefined);
            return false;
        }
        accepted = true;
        let state = result.state;
        if (state === 'failed' || state === 'cancelled') {
            await showStopFailure(result.error_code);
            return false;
        }
        if (state !== 'succeeded') {
            void vscode.window.showInformationMessage(localize('Workspace stop requested. Waiting for the result…'));
            for (let attempt = 0; attempt < 15; attempt++) {
                await new Promise(resolve => setTimeout(resolve, 2000));
                const current = await sendIpc('action', { name: 'workspace_stop_status', input: { operation_id: operationId } }, 5000);
                if (!isRecord(current) || current.ok !== true) {
                    await showStopFailure(isRecord(current) ? current.error_code : undefined);
                    return false;
                }
                state = current.state;
                if (state === 'failed' || state === 'cancelled') {
                    await showStopFailure(current.error_code);
                    return false;
                }
                if (state === 'succeeded')
                    break;
                if (state !== 'pending' && state !== 'running') {
                    await showStopFailure(undefined);
                    return false;
                }
            }
        }
        if (state !== 'succeeded') {
            await vscode.window.showInformationMessage(localize('The stop request is still being processed.'));
            return false;
        }
        const returnLabel = localize('Return to training project');
        if (await vscode.window.showInformationMessage(localize('Workspace stopped. Your saved files and Git data are kept.'), returnLabel) === returnLabel)
            await openTrainingProject();
        return true;
    }
    catch {
        if (accepted)
            await vscode.window.showInformationMessage(localize('The stop request was accepted, but the session disconnected before the result could be confirmed.'));
        else
            await showStopFailure(undefined);
        return false;
    }
    finally {
        endWorkspaceInProgress = false;
    }
}
async function showStopFailure(code) {
    const message = code === 'workspace_stop_save_required' || code === 'runtime_stop_save_blocked'
        ? 'Unable to save all documents. Save them in the editor and retry. The workspace is still running.'
        : code === 'stop_intent_stale' ? 'Workspace state changed. Check the current workspace and retry.'
            : 'Cannot end this workspace right now. The workspace was not confirmed stopped.';
    await vscode.window.showErrorMessage(localize(message));
}
function registerWorkspaceStopStatusItem(context) {
    const item = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Right, 1000);
    item.command = 'workspace.endWorkspace';
    item.text = `$(stop-circle) ${localize('End workspace')}`;
    item.tooltip = localize('End workspace from the status bar');
    item.backgroundColor = new vscode.ThemeColor('statusBarItem.warningBackground');
    try {
        runtimeIdentity();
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
        socket.once('close', () => finish(new Error('Workspace IPC disconnected')));
        socket.once('connect', () => writeIpcRequest(socket, endpoint, request));
        socket.setEncoding('utf8');
        socket.on('data', (chunk) => {
            response += chunk;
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
function rendererGeneration() {
    const raw = [
        process.env.SM_WORKSPACE_RENDERER_ID,
        process.env.SM_WORKSPACE_MANAGEMENT_ID,
        process.env.SM_WORKSPACE_RENDERER_GENERATION,
        process.env.SM_WORKSPACE_EXTENSION_CONNECTION_ID,
        process.env.SM_WORKSPACE_EXTENSION_SESSION_ID,
    ];
    if (raw.every(value => value === undefined))
        return undefined;
    const [renderer_id, management_id, rawGeneration, extension_id, session_id] = raw;
    const generation = Number(rawGeneration);
    if (!renderer_id || !management_id || !extension_id || !session_id ||
        ![renderer_id, management_id, extension_id, session_id].every(value => UUID_PATTERN.test(value)) ||
        !Number.isSafeInteger(generation) || generation < 1 || String(generation) !== rawGeneration) {
        throw new Error('Workspace renderer binding is invalid');
    }
    return { renderer_id, management_id, generation, extension_id, session_id };
}
class RegisteredIpcConnection {
    onRegistered;
    socket;
    reconnectTimer;
    reconnectDelayMs = 1_000;
    buffer = '';
    disposed = false;
    registered = false;
    registrationNonce = '';
    legacySessionId = crypto.randomUUID();
    generation;
    registeredIdentity;
    finalCleanPending;
    stopNoticeNonce = '';
    stopNoticeTimer;
    stopNoticeStatusBar;
    constructor(onRegistered = () => undefined) {
        this.onRegistered = onRegistered;
    }
    start() {
        this.connect();
    }
    isCurrentRegistration() {
        return !this.disposed && this.registered && !!this.socket && !!this.registeredIdentity
            && sameRuntimeIdentity(this.registeredIdentity);
    }
    dispose() {
        this.disposed = true;
        if (this.reconnectTimer)
            clearTimeout(this.reconnectTimer);
        this.reconnectTimer = undefined;
        this.clearStopNotice();
        // VS Code invokes deactivate(), then immediately disposes subscriptions
        // before awaiting the returned promise. Permit only the already-issued
        // final proof to drain; no reconnect or new action is possible.
        if (!this.finalCleanPending) {
            this.socket?.destroy();
            this.socket = undefined;
        }
    }
    // A final clean sample is only a candidate. The Agent retires it only with
    // independently authenticated server terminal/fencing evidence and EOF.
    finalClean() {
        const socket = this.socket;
        const identity = this.registeredIdentity;
        const generation = this.generation;
        if (this.disposed || !socket || !this.registered || !identity || !generation ||
            this.finalCleanPending || !sameRuntimeIdentity(identity) ||
            !confirmedSavedDocuments(identity))
            return Promise.resolve(false);
        return new Promise(resolve => {
            const nonce = crypto.randomUUID();
            const finish = (accepted) => {
                if (this.finalCleanPending?.nonce !== nonce)
                    return;
                this.finalCleanPending = undefined;
                clearTimeout(timer);
                if (this.disposed && this.socket === socket) {
                    socket.end();
                    this.socket = undefined;
                }
                resolve(accepted);
            };
            const timer = setTimeout(() => finish(false), 400);
            this.finalCleanPending = { nonce, finish };
            socket.write(JSON.stringify({
                ...identity, nonce, deadline: Date.now() + 400,
                type: 'session_final_clean',
                payload: { session_id: generation.session_id, unsaved_file_count: 0, collection_complete: true },
            }) + '\n', error => { if (error)
                finish(false); });
        });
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
            this.generation = rendererGeneration();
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
            this.registeredIdentity = undefined;
            this.finalCleanPending?.finish(false);
            this.buffer = '';
            this.scheduleReconnect();
        });
        socket.once('connect', () => {
            this.registrationNonce = crypto.randomUUID();
            this.registeredIdentity = identity;
            writeIpcRequest(socket, endpoint, JSON.stringify({
                ...identity,
                nonce: this.registrationNonce,
                deadline: Date.now() + IPC_TIMEOUT_MS,
                type: 'register',
                payload: {
                    protocol_version: IPC_PROTOCOL_VERSION,
                    extension_version: EXTENSION_VERSION,
                    ...(this.generation ?? { session_id: this.legacySessionId }),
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
            this.onRegistered();
            return;
        }
        if (this.finalCleanPending && message.nonce === this.finalCleanPending.nonce) {
            this.finalCleanPending.finish(message.ok === true);
            return;
        }
        if (this.disposed)
            return; // Only the matched final proof response is relevant after deactivate.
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
            const result = await prepareStopSnapshot(request.deadline, identity);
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
function collectDocumentSummary() {
    const currentDocuments = vscode.workspace.textDocuments;
    if (!Array.isArray(currentDocuments) || currentDocuments.some(document => typeof document?.isDirty !== 'boolean')) {
        throw new Error('Workspace documents are unavailable');
    }
    const allDirtyDocuments = currentDocuments
        .filter((document) => document.isDirty)
        .map((document, index) => document.isUntitled
        ? `untitled:${index + 1}`
        : vscode.workspace.asRelativePath(document.uri, false).slice(0, MAX_SUMMARY_TEXT));
    return {
        dirty_documents: allDirtyDocuments.slice(0, MAX_DIRTY_DOCUMENTS),
        dirty_documents_truncated: allDirtyDocuments.length > MAX_DIRTY_DOCUMENTS,
        active_terminals: vscode.window.terminals.length,
        active_tasks: vscode.tasks.taskExecutions.length,
        debug_active: vscode.debug.activeDebugSession !== undefined,
    };
}
async function collectRepositorySummary() {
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
        repositories: allRepositories.slice(0, MAX_GIT_REPOSITORIES),
        repositories_truncated: allRepositories.length > MAX_GIT_REPOSITORIES,
    };
}
async function getDirtySummary() {
    const repositories = await collectRepositorySummary();
    return { ...collectDocumentSummary(), ...repositories };
}
async function beforePrepareStopDeadline(operation, deadline) {
    const remaining = deadline - Date.now() - PREPARE_STOP_DEADLINE_MARGIN_MS;
    if (remaining <= 0)
        return { ok: false, reason: 'timeout' };
    const timeoutMs = Math.min(PREPARE_STOP_STEP_TIMEOUT_MS, remaining);
    let timer;
    try {
        return await Promise.race([
            Promise.resolve().then(operation).then(value => ({ ok: true, value }), () => ({ ok: false, reason: 'failed' })),
            new Promise(resolve => {
                timer = setTimeout(() => resolve({ ok: false, reason: 'timeout' }), timeoutMs);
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
    repositories_collection_failed: true,
    active_terminals: 0,
    active_tasks: 0,
    debug_active: false,
    collection_failed: true,
};
function sameRuntimeIdentity(expected) {
    try {
        const current = runtimeIdentity();
        return current.workspace_id === expected.workspace_id && current.lease_id === expected.lease_id && current.fencing_epoch === expected.fencing_epoch;
    }
    catch {
        return false;
    }
}
function confirmedSavedDocuments(identity) {
    if (!sameRuntimeIdentity(identity))
        return false;
    try {
        const documents = collectDocumentSummary();
        return !documents.dirty_documents_truncated && documents.dirty_documents.length === 0;
    }
    catch {
        return false;
    }
}
async function prepareStopSnapshot(deadline = Date.now() + IPC_TIMEOUT_MS, expectedIdentity, requireSaveAll = false) {
    const fail = (reason) => {
        console.warn(`[Tenon Workspace Control] PREPARE_STOP_BLOCKED:${reason}`);
        return { saved: false, dirty: { ...FAILED_DIRTY_SUMMARY, save_check_reason: reason } };
    };
    let identity;
    try {
        identity = expectedIdentity ?? runtimeIdentity();
    }
    catch {
        return fail('identity_unavailable');
    }
    if (!sameRuntimeIdentity(identity))
        return fail('identity_changed');
    let documents;
    try {
        documents = collectDocumentSummary();
    }
    catch {
        return fail('documents_unavailable');
    }
    if (documents.dirty_documents_truncated) {
        console.warn(`[Tenon Workspace Control] PREPARE_STOP_BLOCKED:dirty_documents count=${documents.dirty_documents.length} truncated=true`);
        return { saved: false, dirty: { ...FAILED_DIRTY_SUMMARY, ...documents, collection_failed: false, save_check_reason: 'dirty_documents' } };
    }
    // A disconnected workbench cannot answer Save All RPC. If this host's
    // authoritative local text documents are already clean, there is nothing
    // to save. Native user-initiated stop still attempts Save All.
    if (requireSaveAll || documents.dirty_documents.length) {
        const save = await beforePrepareStopDeadline(() => vscode.workspace.saveAll(true), deadline);
        if (!save.ok)
            return fail(`save_${save.reason}`);
        if (save.value !== true)
            return fail('save_rejected');
        if (!sameRuntimeIdentity(identity))
            return fail('identity_changed');
        try {
            documents = collectDocumentSummary();
        }
        catch {
            return fail('documents_unavailable');
        }
    }
    if (documents.dirty_documents_truncated || documents.dirty_documents.length) {
        console.warn(`[Tenon Workspace Control] PREPARE_STOP_BLOCKED:dirty_documents count=${documents.dirty_documents.length} truncated=${documents.dirty_documents_truncated}`);
        return { saved: false, dirty: { ...FAILED_DIRTY_SUMMARY, ...documents, collection_failed: false, save_check_reason: 'dirty_documents' } };
    }
    const repositoryResult = await beforePrepareStopDeadline(collectRepositorySummary, deadline);
    const repositories = repositoryResult.ok ? repositoryResult.value : {
        repositories: [], repositories_truncated: false, repositories_collection_failed: true,
    };
    if (!repositoryResult.ok)
        console.warn(`[Tenon Workspace Control] PREPARE_STOP_GIT_UNKNOWN:${repositoryResult.reason}`);
    if (!sameRuntimeIdentity(identity))
        return fail('identity_changed');
    if (Date.now() >= deadline)
        return fail('deadline_elapsed');
    // The user may edit while the Git extension starts. Always re-read the
    // authoritative text documents immediately before certifying a clean save.
    try {
        documents = collectDocumentSummary();
    }
    catch {
        return fail('documents_unavailable');
    }
    const saved = !documents.dirty_documents_truncated && !documents.dirty_documents.length;
    if (!saved)
        console.warn(`[Tenon Workspace Control] PREPARE_STOP_BLOCKED:dirty_documents count=${documents.dirty_documents.length} truncated=${documents.dirty_documents_truncated}`);
    return { saved, dirty: { ...documents, ...repositories, ...(saved ? {} : { save_check_reason: 'dirty_documents' }) } };
}
async function prepareStop() {
    return prepareStopSnapshot(Date.now() + IPC_TIMEOUT_MS, undefined, true);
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
async function readTraining(kind, page = 1, id, afterSeq, offset) {
    const value = await sendIpc('action', { name: 'training_read', input: { kind, page, ...(id ? { id } : {}), ...(kind === 'log_history' ? { after_seq: afterSeq, offset } : {}) } }, 20000);
    if (!isRecord(value))
        throw new Error('训练服务响应无效');
    return value;
}
async function prepareTrainingSubmission(options) {
    const defaults = vscode.workspace.getConfiguration('tenonWorkspace').get('trainingDefaults', {});
    if (!isRecord(options) || typeof options.experiment_id !== 'string')
        throw new Error('Training options are required');
    const provided = options;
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
    return { options: normalizedOptions, dirty, snapshot_id: snapshotId };
}
function trainingSubmissionAttempt(context) {
    // WorkspaceState is this workspace's local IDE persistence, not webview state.
    // Keep only the original submission payload (never a ticket/cookie/credential).
    // A new lease on the same workspace may replay the idempotency key; another
    // workspace must not see or replay this intent.
    const storageKey = () => `tenon.pendingTrainingSubmission.v1.${runtimeIdentity().workspace_id}`;
    return new trainingSubmissionAttempt_1.TrainingSubmissionAttempt(() => context.workspaceState.get(storageKey()), payload => context.workspaceState.update(storageKey(), payload), async (payload) => submittedOperation(await sendIpc('action', {
        name: 'submit_training', input: payload,
    }, 30_000)));
}
async function openTrainingJob(jobId) {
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
    const complete = !summary.dirty_documents_truncated && !summary.repositories_truncated && !summary.repositories_collection_failed && summary.repositories.length === 1;
    return {
        dirty_state: dirtyCount > 0 ? 'dirty' : complete ? 'clean' : 'unknown',
        unsaved_file_count: summary.dirty_documents.length,
        git_change_count: gitChangeCount,
        active_terminal_count: vscode.window.terminals.length,
        active_task_count: vscode.tasks.taskExecutions.length,
        debug_active: vscode.debug.activeDebugSession !== undefined,
    };
}
let lastPublishedActivityState;
async function readActivityStatus() {
    try {
        return activityStatus(await getDirtySummary());
    }
    catch {
        return {
            dirty_state: 'unknown',
            unsaved_file_count: 0,
            git_change_count: 0,
            active_terminal_count: vscode.window.terminals.length,
            active_task_count: vscode.tasks.taskExecutions.length,
            debug_active: vscode.debug.activeDebugSession !== undefined,
        };
    }
}
async function publishActivityStatus(kind, status) {
    await sendIpc('activity', { kind, occurred_at: new Date().toISOString(), status });
    lastPublishedActivityState = status.dirty_state;
}
async function reportActivity(kind = 'editor') {
    const now = Date.now();
    if (now - lastActivityAt < ACTIVITY_INTERVAL_MS)
        return;
    lastActivityAt = now;
    await publishActivityStatus(kind, await readActivityStatus());
}
// After the bound repository and the authenticated save bridge initialize,
// issue at most one authoritative readiness sample. An early focus event
// may have reported unknown; don't wait another 60 seconds for user input.
// Never periodically mark an idle workspace active. Unknown remains unknown.
class StartupActivityProbe {
    report;
    retryDelays;
    started = false;
    disposed = false;
    timer;
    constructor(report, retryDelays = [1_000, 2_000, 4_000, 8_000, 16_000]) {
        this.report = report;
        this.retryDelays = retryDelays;
    }
    start() {
        if (this.started || this.disposed)
            return;
        this.started = true;
        void this.run(0);
    }
    dispose() {
        this.disposed = true;
        if (this.timer)
            clearTimeout(this.timer);
        this.timer = undefined;
    }
    async run(attempt) {
        if (this.disposed)
            return;
        let complete = false;
        try {
            complete = await this.report(() => !this.disposed);
        }
        catch {
            // Transient initialization/IPC failure may be retried, within the
            // bounded startup window only.
        }
        if (complete || this.disposed || attempt >= this.retryDelays.length)
            return;
        this.timer = setTimeout(() => {
            this.timer = undefined;
            void this.run(attempt + 1);
        }, this.retryDelays[attempt]);
    }
}
exports.StartupActivityProbe = StartupActivityProbe;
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
// A resumed checkout is intentionally retained, even when origin has advanced.
// Surface that distinction without refreshing the index or performing any Git
// write (including fetch/merge/reset); the user decides how to synchronize.
async function notifyWorkspaceGitLag() {
    try {
        const config = workspaceGitBootstrapConfig();
        if (!config || process.env.SM_WORKSPACE_ENV_PREVIEW === '1')
            return;
        const branch = (await runCaptured(GIT_BINARY, ['--no-optional-locks', 'symbolic-ref', '--quiet', 'HEAD'], config.root, 1024)).toString('utf8').trim();
        if (branch !== `refs/heads/${config.branch}`)
            return;
        const remoteRef = `refs/remotes/origin/${config.branch}`;
        const counts = (await runCaptured(GIT_BINARY, ['--no-optional-locks', 'rev-list', '--left-right', '--count', `HEAD...${remoteRef}`], config.root, 1024)).toString('utf8').trim();
        const match = /^(\d+)\s+(\d+)$/.exec(counts);
        if (!match)
            return;
        const [, ahead, behind] = match;
        if (Number(behind) === 0)
            return;
        const message = Number(ahead) > 0
            ? localize('The workspace and remote branch have diverged ({0} local, {1} remote commits). Local files and edits have been kept. Review your changes and synchronize in Source Control.', ahead, behind)
            : localize('The workspace is {0} commits behind the remote branch. Local files and edits have been kept. Review your changes and synchronize in Source Control.', behind);
        const open = localize('Open Source Control');
        if (await vscode.window.showWarningMessage(message, open) === open) {
            await vscode.commands.executeCommand('workbench.view.scm');
        }
    }
    catch {
        // Missing refs, detached HEAD, or inspection failures must not disrupt startup.
    }
}
// A first-use default, not a startup command that steals focus on every reload.
// The persistent workspaceState is scoped to the same folder; explicit user
// startup preferences and any restored editor/tab always win.
function scheduleInitialTrainingConsole(context, show) {
    let disposed = false;
    let timer;
    const marker = 'tenon.trainingConsole.initialized.v1';
    const hasTabs = () => vscode.window.tabGroups.all.some(group => group.tabs.length > 0);
    const prefersOtherPage = () => {
        const settings = vscode.workspace.getConfiguration('workbench').inspect('startupEditor');
        const explicit = settings?.workspaceFolderValue ?? settings?.workspaceValue ?? settings?.globalValue;
        return explicit !== undefined && explicit !== 'none';
    };
    // No automatic UI in disposable previews, non-project installations, or a
    // runtime without the actual workspace lease identity.
    if (process.env.SM_WORKSPACE_ENV_PREVIEW === '1'
        || !UUID_PATTERN.test(String(process.env.SM_WORKSPACE_PROJECT_ID || '')))
        return { dispose() { } };
    try {
        runtimeIdentity();
    }
    catch {
        return { dispose() { } };
    }
    const firstRun = async () => {
        if (disposed || context.workspaceState.get(marker, false))
            return;
        const enabled = vscode.workspace.getConfiguration('tenonWorkspace').get('openTrainingConsoleOnStartup', true);
        const open = enabled && !prefersOtherPage() && !hasTabs();
        // Record the decision even if a restored file or an explicit preference
        // won, so intentionally empty subsequent sessions are not interrupted.
        await context.workspaceState.update(marker, true);
        if (open && !disposed && !hasTabs() && !prefersOtherPage()
            && vscode.workspace.getConfiguration('tenonWorkspace').get('openTrainingConsoleOnStartup', true))
            show();
    };
    // Run after repository/IPC readiness and give the workbench a quiet interval
    // to restore tabs. The tab check is repeated immediately before showing.
    timer = setTimeout(() => {
        timer = undefined;
        void firstRun().catch(() => { });
    }, 1000);
    return { dispose() { disposed = true; if (timer)
            clearTimeout(timer); } };
}
let activeRegisteredIpc;
function activate(context) {
    lastActivityAt = 0;
    lastPublishedActivityState = undefined;
    console.log('[Tenon Workspace Control] EXTENSION_ACTIVATED');
    let repositoryBootstrapped = false;
    let bridgeRegistered = false;
    let initialConsoleScheduled = false;
    const startupActivity = new StartupActivityProbe(async (isActive) => {
        if (!isActive() || !registeredIpc.isCurrentRegistration())
            return false;
        if (lastPublishedActivityState && lastPublishedActivityState !== 'unknown')
            return true;
        const sample = await beforePrepareStopDeadline(readActivityStatus, Date.now() + 3_000);
        if (!sample.ok || sample.value.dirty_state === 'unknown'
            || !isActive() || !registeredIpc.isCurrentRegistration())
            return false;
        if (lastPublishedActivityState && lastPublishedActivityState !== 'unknown')
            return true;
        await publishActivityStatus('editor', sample.value);
        lastActivityAt = Date.now();
        return true;
    });
    const startReadinessProbe = () => {
        if (repositoryBootstrapped && bridgeRegistered) {
            startupActivity.start();
            if (!initialConsoleScheduled) {
                initialConsoleScheduled = true;
                context.subscriptions.push(scheduleInitialTrainingConsole(context, () => trainingConsole.show('jobs')));
            }
        }
    };
    void initializeWorkspaceRepository().then(() => {
        repositoryBootstrapped = true;
        startReadinessProbe();
        void notifyWorkspaceGitLag();
        return notifyDeferredGitLfs();
    }).catch(() => {
        console.error('[Tenon Workspace Control] GIT_BOOTSTRAP_FAILED');
        void vscode.window.showErrorMessage(localize('Workspace repository initialization failed'));
    });
    const submission = trainingSubmissionAttempt(context);
    const submitTraining = (options) => submission.begin(() => prepareTrainingSubmission(options));
    const trainingConsole = new trainingConsole_1.TrainingConsole(context.extensionUri, {
        read: readTraining, submit: submitTraining,
        stream: (kind, id, signal, emit) => {
            const local = kind === 'project' ? 'projects/' + String(process.env.SM_WORKSPACE_PROJECT_ID || '') + '/telemetry' : 'jobs/' + id + '/all';
            return (0, trainingSse_1.subscribeTrainingSse)(panelRootUrl(), local, () => readTraining(kind === 'project' ? 'project_stream' : 'job_log_stream', 1, id), signal, emit);
        },
        hasPendingSubmission: () => submission.hasPending(),
        acceptedOperation: () => submission.acceptedOperation()?.operation_id,
        resumeSubmission: () => submission.resume(),
        status: async (operationId) => {
            const result = await sendIpc('action', { name: 'training_status', input: { operation_id: operationId } }, 20000);
            if (isRecord(result) && ((result.state === 'succeeded' && typeof result.job_id === 'string' && UUID_PATTERN.test(result.job_id))
                || (['failed', 'cancelled'].includes(String(result.state)) && result.job_id === ''))) {
                await submission.finish(operationId);
            }
            return result;
        },
        openJob: openTrainingJob, openProject: openTrainingProject,
    });
    const registeredIpc = new RegisteredIpcConnection(() => {
        bridgeRegistered = true;
        startReadinessProbe();
    });
    activeRegisteredIpc = registeredIpc;
    registeredIpc.start();
    registerWorkspaceStopStatusItem(context);
    context.subscriptions.push(registeredIpc, startupActivity, vscode.commands.registerCommand('workspace.prepareStop', prepareStop), vscode.commands.registerCommand('workspace.endWorkspace', endWorkspace), vscode.commands.registerCommand('workspace.openWorkspaceDashboard', openWorkspaceDashboard), vscode.commands.registerCommand('workspace.openTrainingProject', openTrainingProject), vscode.commands.registerCommand('workspace.submitTraining', (options) => {
        if (isRecord(options) && typeof options.experiment_id === 'string')
            return submitTraining(options);
        trainingConsole.show('submit');
    }), vscode.commands.registerCommand('workspace.openTrainingJob', (jobId) => {
        if (jobId !== undefined && (typeof jobId !== 'string' || !UUID_PATTERN.test(jobId)))
            throw new Error('Invalid training job ID');
        trainingConsole.show('jobs', jobId);
    }), vscode.commands.registerCommand('workspace.reportActivity', reportActivity), vscode.commands.registerCommand('workspace.getDirtySummary', getDirtySummary), vscode.workspace.onDidChangeTextDocument(() => void reportActivity('document')), vscode.window.onDidChangeWindowState((event) => event.focused && void reportActivity('focus')), vscode.window.onDidOpenTerminal(() => void reportActivity('terminal')), vscode.tasks.onDidStartTask(() => void reportActivity('task')), vscode.debug.onDidStartDebugSession(() => void reportActivity('debug')), trainingConsole, vscode.window.registerWebviewViewProvider('tenonWorkspace.control', trainingConsole));
}
async function deactivate() {
    const connection = activeRegisteredIpc;
    activeRegisteredIpc = undefined;
    await connection?.finalClean();
}
