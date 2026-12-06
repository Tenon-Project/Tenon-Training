import {ChildProcess, spawn} from 'child_process';
import * as crypto from 'crypto';
import * as fs from 'fs';
import * as net from 'net';
import * as path from 'path';
import {Readable, Transform} from 'stream';
import {pipeline} from 'stream/promises';
import * as vscode from 'vscode';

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
const DEFAULT_ZH_HANS: Readonly<Record<string, string>> = {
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
  'Choose a training experiment before submitting workspace code.': '提交工作区代码前，请先选择训练实验。',
  'Open training project': '打开训练项目',
  'Enter experiment ID': '输入实验 ID',
  'Submit workspace code for training': '提交工作区代码用于训练',
  'Training experiment UUID': '训练实验 UUID',
  'Enter a valid experiment UUID': '请输入有效的实验 UUID',
  'Training submission accepted. Operation ID: {0}': '训练提交已受理，操作 ID：{0}',
  'Workspace repository initialization failed': '工作区仓库初始化失败',
};

function localize(message: keyof typeof DEFAULT_ZH_HANS, ...values: readonly unknown[]): string {
  return DEFAULT_ZH_HANS[message].replace(/\{(\d+)\}/g, (match, index: string) => {
    const value = values[Number(index)];
    return value === undefined ? match : String(value);
  });
}
function isLoopbackHostname(hostname: string): boolean {
  const normalized = hostname.replace(/^\[|\]$/g, '').toLowerCase();
  // RFC 6761 reserves the complete .localhost domain for loopback.  The
  // local E2E stack uses service-specific hosts such as storage.localhost so
  // presigned URLs can stay on standard port 80 without weakening production
  // HTTPS enforcement or allowing arbitrary private-network destinations.
  if (
    normalized === 'localhost' ||
    normalized === 'localhost.localdomain' ||
    normalized.endsWith('.localhost')
  ) return true;
  if (net.isIP(normalized) === 4) return normalized.startsWith('127.');
  return net.isIP(normalized) === 6 && normalized === '::1';
}

function isHttpsOrLoopbackHttp(url: URL): boolean {
  return url.protocol === 'https:' || (
    url.protocol === 'http:' && isLoopbackHostname(url.hostname)
  );
}

function isSafeGitRepositoryPath(pathname: string): boolean {
  const segments = pathname.split('/').filter(Boolean);
  if (segments.length < 2) return false;
  const repository = segments.at(-1);
  return repository !== undefined &&
    repository.endsWith(GIT_REPOSITORY_SUFFIX) &&
    segments.every((segment) => GIT_PATH_SEGMENT_PATTERN.test(segment));
}

function isSafeGitRemote(remote: URL): boolean {
  if (!remote.hostname || remote.password || remote.search || remote.hash) return false;
  if (!isSafeGitRepositoryPath(remote.pathname)) return false;
  if (remote.protocol === 'ssh:') {
    return remote.username === 'git' && remote.port === '443';
  }
  if (remote.username !== '') return false;
  if (remote.protocol === 'https:') return true;
  const hostname = remote.hostname.toLowerCase();
  return remote.protocol === 'http:' && (
    hostname === 'localhost' || GIT_LOOPBACK_HOST_PATTERN.test(hostname)
  );
}

type RuntimeIdentity = {
  workspace_id: string;
  lease_id: string;
  fencing_epoch: number;
};

type IpcEndpoint =
  | {kind: 'unix'; path: string}
  | {kind: 'portable_bridge'; host: string; port: number; token: string};

type IpcResponse = RuntimeIdentity & {
  nonce: string;
  ok: boolean;
  data?: unknown;
  error_code?: string;
};

type PrepareStopRequest = RuntimeIdentity & {
  nonce: string;
  deadline: number;
  type: 'prepare_stop';
  payload: {reason: string};
};

type StopNoticeRequest = RuntimeIdentity & {
  nonce: string;
  deadline: number;
  type: 'stop_notice';
  payload: {
    reason: string;
    countdown_seconds: number;
    cancellable: boolean;
    effective_at: number;
  };
};

type GitRepositorySummary = {
  root: string;
  branch: string;
  commit: string;
  has_upstream: boolean;
  ahead: number;
  behind: number;
  working_tree_changes: number;
  index_changes: number;
  merge_changes: number;
  untracked_changes: number;
};

type DirtySummary = {
  dirty_documents: string[];
  dirty_documents_truncated: boolean;
  repositories: GitRepositorySummary[];
  repositories_truncated: boolean;
  active_terminals: number;
  active_tasks: number;
  debug_active: boolean;
};

type ActivityStatus = {
  dirty_state: 'unknown' | 'clean' | 'dirty';
  unsaved_file_count: number;
  git_change_count: number;
  active_terminal_count: number;
  active_task_count: number;
  debug_active: boolean;
};

type ArchiveDescriptor = {
  contentHash: string;
  sizeBytes: number;
};

type ArchivePipeline = {
  output: Readable;
  processes: ChildProcess[];
  done: Promise<void>;
};

const UUID_PATTERN = /^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;

function runtimeIdentity(): RuntimeIdentity {
  const workspace_id = String(process.env.SM_WORKSPACE_ID || '');
  const lease_id = String(process.env.SM_WORKSPACE_LEASE_ID || '');
  const fencing_epoch = Number(process.env.SM_WORKSPACE_FENCING_EPOCH || '0');
  if (!UUID_PATTERN.test(workspace_id) || !UUID_PATTERN.test(lease_id) || !Number.isSafeInteger(fencing_epoch) || fencing_epoch < 1) {
    throw new Error('Workspace runtime identity is unavailable');
  }
  return {workspace_id, lease_id, fencing_epoch};
}

function panelRootUrl(): URL {
  const projectId = String(process.env.SM_WORKSPACE_PROJECT_ID || '');
  if (!UUID_PATTERN.test(projectId)) throw new Error('Workspace project identity is unavailable');
  const panel = new URL(String(process.env.SM_PANEL_PUBLIC_URL || ''));
  if (
    !isHttpsOrLoopbackHttp(panel) || panel.username || panel.password ||
    panel.pathname !== '/' || panel.search || panel.hash
  ) throw new Error('Panel URL is invalid');
  return panel;
}

function workspaceDashboardUrl(action?: 'stop'): URL {
  const identity = runtimeIdentity();
  const projectId = String(process.env.SM_WORKSPACE_PROJECT_ID || '');
  const panel = panelRootUrl();
  const page = new URL(`plugins/training-workspace/projects/${projectId}/workspaces`, panel);
  page.searchParams.set('workspace', identity.workspace_id);
  if (action) page.searchParams.set('action', action);
  return page;
}

function trainingProjectUrl(): URL {
  const identity = runtimeIdentity();
  const projectId = String(process.env.SM_WORKSPACE_PROJECT_ID || '');
  const page = new URL(`plugins/training-core/projects/${projectId}`, panelRootUrl());
  page.searchParams.set('workspace', identity.workspace_id);
  return page;
}

async function openWorkspaceDashboard(): Promise<boolean> {
  return vscode.env.openExternal(vscode.Uri.parse(workspaceDashboardUrl().toString()));
}

async function openTrainingProject(): Promise<boolean> {
  return vscode.env.openExternal(vscode.Uri.parse(trainingProjectUrl().toString()));
}

async function endWorkspace(): Promise<boolean> {
  const confirm = localize('End workspace');
  const selection = await vscode.window.showWarningMessage(
    localize('End this workspace? Saved files and Git data are kept, but terminals, tasks and debug sessions end.'),
    {modal: true},
    confirm,
  );
  if (selection !== confirm) return false;
  return vscode.env.openExternal(vscode.Uri.parse(workspaceDashboardUrl('stop').toString()));
}

function controlTreeItem(
  label: string,
  command: string,
  icon: string,
  contextValue: string,
  tooltip: string,
): vscode.TreeItem {
  const item = new vscode.TreeItem(label, vscode.TreeItemCollapsibleState.None);
  item.command = {command, title: label};
  item.iconPath = new vscode.ThemeIcon(icon);
  item.contextValue = contextValue;
  item.tooltip = tooltip;
  return item;
}

class WorkspaceControlTreeProvider implements vscode.TreeDataProvider<vscode.TreeItem> {
  getTreeItem(element: vscode.TreeItem): vscode.TreeItem {
    return element;
  }

  getChildren(): vscode.TreeItem[] {
    return [
      controlTreeItem(
        localize('Submit training'),
        'workspace.submitTraining',
        'cloud-upload',
        'training-submit',
        localize('Submit training'),
      ),
      controlTreeItem(
        localize('Choose training experiment'),
        'workspace.openTrainingProject',
        'flask',
        'training-experiment',
        localize('Choose an experiment in the training project before submitting code'),
      ),
      controlTreeItem(
        localize('Workspace dashboard'),
        'workspace.openWorkspaceDashboard',
        'dashboard',
        'workspace-dashboard',
        localize('Open workspace controls'),
      ),
    ];
  }
}

function registerWorkspaceStopStatusItem(context: vscode.ExtensionContext): void {
  const item = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Right, 1000);
  item.command = 'workspace.endWorkspace';
  item.text = `$(stop-circle) ${localize('End workspace')}`;
  item.tooltip = localize('End workspace from the status bar');
  try {
    runtimeIdentity();
    panelRootUrl();
    item.show();
  } catch {
    item.hide();
  }
  context.subscriptions.push(item);
}

function ipcSocketPath(): string {
  const socketPath = String(process.env.SM_WORKSPACE_IPC_SOCKET || '');
  if (!socketPath.startsWith('/') || socketPath.length > 512 || socketPath.includes('\0')) {
    throw new Error('Workspace IPC socket is invalid');
  }
  return socketPath;
}

function ipcEndpoint(): IpcEndpoint {
  const bridgeHost = String(process.env.SM_WORKSPACE_IPC_BRIDGE_HOST || '');
  if (!bridgeHost) return {kind: 'unix', path: ipcSocketPath()};

  // The TCP bridge exists solely in the explicitly enabled Docker Desktop E2E
  // Agent.  Production Runtime Hosts always use the peer-credential-protected
  // Unix socket above, so do not accept an arbitrary network endpoint here.
  const bridgePort = Number(process.env.SM_WORKSPACE_IPC_BRIDGE_PORT || '0');
  const tokenFile = String(process.env.SM_WORKSPACE_IPC_BRIDGE_TOKEN_FILE || '');
  if (
    bridgeHost !== 'sm-workspace-agent-ipc' ||
    !Number.isSafeInteger(bridgePort) || bridgePort < 1024 || bridgePort > 65535 ||
    tokenFile !== '/run/secrets/workspace-ipc-bridge-token'
  ) {
    throw new Error('Workspace portable IPC bridge is invalid');
  }
  let token: string;
  try {
    token = fs.readFileSync(tokenFile, 'utf8').trim();
  } catch {
    throw new Error('Workspace portable IPC bridge token is unavailable');
  }
  if (!/^[A-Za-z0-9_-]{43}$/.test(token)) {
    throw new Error('Workspace portable IPC bridge token is invalid');
  }
  return {kind: 'portable_bridge', host: bridgeHost, port: bridgePort, token};
}

function openIpcConnection(endpoint: IpcEndpoint): net.Socket {
  if (endpoint.kind === 'unix') return net.createConnection({path: endpoint.path});
  return net.createConnection({host: endpoint.host, port: endpoint.port});
}

function writeIpcRequest(socket: net.Socket, endpoint: IpcEndpoint, request: string): void {
  if (endpoint.kind === 'portable_bridge') socket.write(`SMIPC1 ${endpoint.token}\n`);
  socket.write(request);
}

function sendIpc(type: string, payload: unknown, timeoutMs = IPC_TIMEOUT_MS): Promise<unknown> {
  const identity = runtimeIdentity();
  let endpoint: IpcEndpoint;
  try {
    endpoint = ipcEndpoint();
  } catch (error) {
    return Promise.reject(error);
  }
  const nonce = crypto.randomUUID();
  const deadline = Date.now() + timeoutMs;
  const request = JSON.stringify({...identity, nonce, deadline, type, payload}) + '\n';
  return new Promise((resolve, reject) => {
    const socket = openIpcConnection(endpoint);
    let response = '';
    let settled = false;
    const finish = (error?: Error, value?: unknown) => {
      if (settled) return;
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
      if (newline < 0) return;
      try {
        const value = JSON.parse(response.slice(0, newline)) as IpcResponse;
        if (
          value.workspace_id !== identity.workspace_id ||
          value.lease_id !== identity.lease_id ||
          value.fencing_epoch !== identity.fencing_epoch ||
          value.nonce !== nonce
        ) {
          finish(new Error('Workspace IPC response identity differs'));
        } else if (value.ok !== true) {
          finish(new Error(`Workspace IPC rejected request: ${String(value.error_code || 'unknown')}`));
        } else {
          finish(undefined, value.data);
        }
      } catch {
        finish(new Error('Workspace IPC response is invalid'));
      }
    });
  });
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function processErrorText(value: Buffer): string {
  return value
    .toString('utf8')
    .replace(/https?:\/\/[^\s]+/gi, '[REDACTED_URL]')
    .replace(/[\r\n]+/g, ' ')
    .slice(0, 512)
    .trim();
}

function waitForProcess(
  child: ChildProcess,
  label: string,
  includeStderr = true,
): Promise<void> {
  const stderr: Buffer[] = [];
  let stderrBytes = 0;
  child.stderr?.on('data', (raw: Buffer | string) => {
    if (stderrBytes >= MAX_PROCESS_STDERR_BYTES) return;
    const chunk = Buffer.isBuffer(raw) ? raw : Buffer.from(raw);
    const remaining = MAX_PROCESS_STDERR_BYTES - stderrBytes;
    stderr.push(chunk.subarray(0, remaining));
    stderrBytes += Math.min(chunk.length, remaining);
  });
  return new Promise((resolve, reject) => {
    let settled = false;
    const finish = (error?: Error) => {
      if (settled) return;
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
      finish(new Error(
        `${label} failed${detail ? `: ${detail}` : ''}` +
        `${signal ? ` (${signal})` : ''}`,
      ));
    });
  });
}

async function runCaptured(
  command: string,
  args: string[],
  cwd: string,
  maxOutputBytes: number,
): Promise<Buffer> {
  const child = spawn(command, args, {
    cwd,
    shell: false,
    windowsHide: true,
    stdio: ['ignore', 'pipe', 'pipe'],
  });
  const completion = waitForProcess(child, command);
  const chunks: Buffer[] = [];
  let size = 0;
  let tooLarge = false;
  if (!child.stdout) throw new Error(`${command} output is unavailable`);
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
  } catch (error) {
    if (!tooLarge) throw error;
  }
  if (tooLarge) throw new Error(`${command} output exceeds the safe limit`);
  return Buffer.concat(chunks, size);
}

function workspaceGitBootstrapConfig(): {root: string; remote: string; branch: string; mirrorPath: string} | undefined {
  const root = String(process.env.SM_WORKSPACE_DIR || '');
  const remote = String(process.env.SM_WORKSPACE_GIT_REMOTE_URL || '');
  const branch = String(process.env.SM_WORKSPACE_GIT_DEFAULT_BRANCH || '');
  const mirrorPath = String(process.env.SM_WORKSPACE_GIT_MIRROR_PATH || '');
  if (!remote && !branch) return undefined;
  let parsed: URL;
  try {
    parsed = new URL(remote);
  } catch {
    throw new Error('Workspace Git remote is invalid');
  }
  if (
    !path.isAbsolute(root) ||
    !isSafeGitRemote(parsed) ||
    !/^[A-Za-z0-9][A-Za-z0-9._/-]{0,99}$/.test(branch) ||
    branch.includes('..') ||
    branch.includes('//') ||
    branch.includes('/.') ||
    branch.endsWith('/') ||
    branch.endsWith('.') ||
    branch.endsWith('.lock')
  ) {
    throw new Error('Workspace Git bootstrap configuration is invalid');
  }
  if (mirrorPath) {
    if (
      !path.isAbsolute(mirrorPath) ||
      mirrorPath.includes('..') ||
      mirrorPath.includes('//') ||
      mirrorPath.includes('\x00') ||
      mirrorPath.length > 1024
    ) {
      throw new Error('Workspace Git mirror path is invalid');
    }
  }
  return {root, remote, branch, mirrorPath};
}

async function gitCommandSucceeds(args: string[], cwd: string): Promise<boolean> {
  try {
    await runCaptured(GIT_BINARY, args, cwd, MAX_PROCESS_STDERR_BYTES);
    return true;
  } catch {
    return false;
  }
}

function retryDelay(): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, GIT_BOOTSTRAP_RETRY_MS));
}

async function initializeWorkspaceRepository(): Promise<void> {
  const config = workspaceGitBootstrapConfig();
  if (!config) return;
  const {root, remote, branch, mirrorPath} = config;
  const realRoot = await fs.promises.realpath(root);
  if (realRoot !== root) throw new Error('Workspace Git root differs from its mounted path');
  const gitDirectory = path.join(root, '.git');
  let initialized = false;
  try {
    initialized = (await fs.promises.lstat(gitDirectory)).isDirectory();
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code !== 'ENOENT') throw error;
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
    configuredRemote = (
      await runCaptured(
        GIT_BINARY,
        ['remote', 'get-url', 'origin'],
        root,
        MAX_PROCESS_STDERR_BYTES,
      )
    ).toString('utf8').trim();
  } catch {
    await runCaptured(
      GIT_BINARY,
      ['remote', 'add', 'origin', remote],
      root,
      MAX_PROCESS_STDERR_BYTES,
    );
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
  await runCaptured(
    GIT_BINARY,
    ['config', '--local', `branch.${branch}.remote`, 'origin'],
    root,
    MAX_PROCESS_STDERR_BYTES,
  );
  await runCaptured(
    GIT_BINARY,
    ['config', '--local', `branch.${branch}.merge`, `refs/heads/${branch}`],
    root,
    MAX_PROCESS_STDERR_BYTES,
  );
  if (await gitCommandSucceeds(['rev-parse', '--verify', 'HEAD'], root)) return;

  const deadline = Date.now() + GIT_BOOTSTRAP_TIMEOUT_MS;
  let remoteBranchOutput: Buffer;
  while (true) {
    try {
      remoteBranchOutput = await runCaptured(
        GIT_BINARY,
        ['ls-remote', '--heads', 'origin', branch],
        root,
        MAX_PROCESS_STDERR_BYTES,
      );
      break;
    } catch {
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
    if (
      await gitCommandSucceeds(
        fetchArgs,
        root,
      )
    ) {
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
  await runCaptured(
    GIT_BINARY,
    ['checkout', '-B', branch, '--track', `origin/${branch}`],
    root,
    MAX_PROCESS_STDERR_BYTES,
  );
  await vscode.commands.executeCommand('git.refresh');
}

async function getGitRepositories(): Promise<any[]> {
  const gitExtension = vscode.extensions.getExtension<any>('vscode.git');
  const git = gitExtension
    ? (gitExtension.isActive ? gitExtension.exports : await gitExtension.activate())
    : undefined;
  const repositories = git?.getAPI?.(1)?.repositories;
  return Array.isArray(repositories) ? repositories : [];
}

function pathIsWithin(root: string, candidate: string): boolean {
  const relative = path.relative(root, candidate);
  return relative === '' || (!relative.startsWith(`..${path.sep}`) && relative !== '..' && !path.isAbsolute(relative));
}

async function archiveRepositoryRoot(repository: any): Promise<string> {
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

async function gitLsFiles(repositoryRoot: string): Promise<Buffer[]> {
  const output = await runCaptured(
    GIT_BINARY,
    ['ls-files', '--cached', '--others', '--exclude-standard', '-z'],
    repositoryRoot,
    MAX_GIT_FILE_LIST_BYTES,
  );
  const realRoot = await fs.promises.realpath(repositoryRoot);
  const files: Buffer[] = [];
  const seen = new Set<string>();
  let offset = 0;
  while (offset < output.length) {
    const end = output.indexOf(0, offset);
    if (end < 0) throw new Error('Git returned an invalid file list');
    const encoded = output.subarray(offset, end);
    offset = end + 1;
    if (!encoded.length || encoded.length > MAX_GIT_PATH_BYTES) {
      throw new Error('Git path length is invalid');
    }
    const relativePath = encoded.toString('utf8');
    if (
      !Buffer.from(relativePath, 'utf8').equals(encoded) ||
      path.posix.isAbsolute(relativePath) ||
      relativePath.includes('\\') ||
      /[\x00-\x1f\x7f]/.test(relativePath) ||
      relativePath.split('/').some((part) => !part || part === '.' || part === '..') ||
      seen.has(relativePath)
    ) {
      throw new Error('Git returned an unsafe file path');
    }
    seen.add(relativePath);
    const absolutePath = path.join(repositoryRoot, ...relativePath.split('/'));
    let stat: fs.Stats;
    try {
      stat = await fs.promises.lstat(absolutePath);
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code === 'ENOENT') continue;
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
      throw new Error('Symbolic links cannot be included in a training code snapshot');
    }
    if (!stat.isFile()) {
      throw new Error('Git source contains an unsupported file type');
    }
    files.push(encoded);
  }
  if (!files.length) throw new Error('Git repository has no source files to submit');
  files.sort(Buffer.compare);
  return files;
}

function sameGitFiles(left: Buffer[], right: Buffer[]): boolean {
  return left.length === right.length && left.every((item, index) => item.equals(right[index]));
}

function createArchive(repositoryRoot: string, files: Buffer[]): ArchivePipeline {
  const tar = spawn(TAR_BINARY, [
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
  const gzip = spawn(GZIP_BINARY, ['-n'], {
    shell: false,
    windowsHide: true,
    stdio: ['pipe', 'pipe', 'pipe'],
  });
  if (!tar.stdin || !tar.stdout || !gzip.stdin || !gzip.stdout) {
    tar.kill('SIGKILL');
    gzip.kill('SIGKILL');
    throw new Error('Archive process streams are unavailable');
  }
  const encodedFiles = Buffer.concat(
    files.flatMap((item) => [item, Buffer.from([0])]),
  );
  tar.stdin.on('error', () => undefined);
  tar.stdin.end(encodedFiles);
  const tarPipe = pipeline(tar.stdout, gzip.stdin);
  const done = Promise.all([
    waitForProcess(tar, 'tar'),
    tarPipe,
    waitForProcess(gzip, 'gzip'),
  ]).then(() => undefined);
  return {output: gzip.stdout, processes: [tar, gzip], done};
}

function killProcesses(processes: ChildProcess[]): void {
  for (const child of processes) {
    if (child.exitCode === null && child.signalCode === null) child.kill('SIGKILL');
  }
}

async function measureArchive(repositoryRoot: string, files: Buffer[]): Promise<ArchiveDescriptor> {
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
  } catch (error) {
    killProcesses(archive.processes);
    await Promise.allSettled([archive.done]);
    throw error;
  }
  if (sizeBytes < 1) throw new Error('Workspace code archive is empty');
  return {contentHash: digest.digest('hex'), sizeBytes};
}

async function uploadArchive(
  repositoryRoot: string,
  files: Buffer[],
  expected: ArchiveDescriptor,
  uploadUrl: string,
): Promise<void> {
  const parsedUploadUrl = new URL(uploadUrl);
  if (!isHttpsOrLoopbackHttp(parsedUploadUrl)) throw new Error('Code upload URL is invalid');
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
  const curl = spawn(CURL_BINARY, curlArguments, {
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
  const meter = new Transform({
    transform(chunk: Buffer, _encoding, callback) {
      sizeBytes += chunk.length;
      if (sizeBytes > expected.sizeBytes || sizeBytes > MAX_ARCHIVE_BYTES) {
        callback(new Error('Workspace code changed while it was being archived'));
        return;
      }
      digest.update(chunk);
      callback(null, chunk);
    },
  });
  const transfer = pipeline(archive.output, meter, curl.stdin);
  // Preserve curl's sanitized diagnostic so a failed presigned upload can be
  // distinguished from an archive race or IPC failure.  `processErrorText`
  // strips URLs before the error reaches the UI/logs, so this does not expose
  // signed storage credentials.
  const curlDone = waitForProcess(curl, 'code upload');
  try {
    await Promise.all([archive.done, transfer, curlDone]);
  } catch (error) {
    killProcesses([...archive.processes, curl]);
    await Promise.allSettled([archive.done, transfer, curlDone]);
    throw error;
  }
  if (
    sizeBytes !== expected.sizeBytes ||
    digest.digest('hex') !== expected.contentHash
  ) {
    throw new Error('Workspace code changed while it was being archived');
  }
}

function exactFields(value: Record<string, unknown>, fields: string[]): boolean {
  return Object.keys(value).sort().join('\0') === [...fields].sort().join('\0');
}

function preparedUpload(
  value: unknown,
  expected: ArchiveDescriptor,
): {uploadId: string; uploadUrl: string} {
  if (
    !isRecord(value) ||
    !exactFields(value, ['upload_id', 'content_hash', 'size_bytes', 'presigned_put_url']) ||
    typeof value.upload_id !== 'string' ||
    typeof value.presigned_put_url !== 'string' ||
    value.content_hash !== expected.contentHash ||
    value.size_bytes !== expected.sizeBytes
  ) {
    throw new Error('Code upload preparation response is invalid');
  }
  const uuid = /^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;
  if (!uuid.test(value.upload_id)) throw new Error('Code upload ID is invalid');
  const url = new URL(value.presigned_put_url);
  if (!isHttpsOrLoopbackHttp(url) || !url.hostname || url.username || url.password || url.hash) {
    throw new Error('Code upload URL is invalid');
  }
  return {uploadId: value.upload_id, uploadUrl: value.presigned_put_url};
}

function completedUpload(value: unknown): string {
  if (
    !isRecord(value) ||
    !exactFields(value, ['snapshot_id', 'status']) ||
    typeof value.snapshot_id !== 'string' ||
    !['pending', 'running', 'ready'].includes(String(value.status))
  ) {
    throw new Error('Code upload completion response is invalid');
  }
  const uuid = /^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;
  if (!uuid.test(value.snapshot_id)) throw new Error('Code snapshot ID is invalid');
  return value.snapshot_id;
}

function submittedOperation(
  value: unknown,
): {accepted: true; operation_id: string; state: string} {
  if (
    !isRecord(value) ||
    !exactFields(value, ['accepted', 'operation_id', 'state']) ||
    value.accepted !== true ||
    typeof value.operation_id !== 'string' ||
    typeof value.state !== 'string' ||
    !['pending', 'running', 'succeeded', 'failed', 'cancelled'].includes(value.state)
  ) {
    throw new Error('Training submission response is invalid');
  }
  const uuid = /^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;
  if (!uuid.test(value.operation_id)) throw new Error('Training operation ID is invalid');
  return {accepted: true, operation_id: value.operation_id, state: value.state};
}

class RegisteredIpcConnection implements vscode.Disposable {
  private socket: net.Socket | undefined;
  private reconnectTimer: NodeJS.Timeout | undefined;
  private reconnectDelayMs = 1_000;
  private buffer = '';
  private disposed = false;
  private registered = false;
  private registrationNonce = '';
  private stopNoticeNonce = '';
  private stopNoticeTimer: NodeJS.Timeout | undefined;
  private stopNoticeStatusBar: vscode.StatusBarItem | undefined;

  start(): void {
    this.connect();
  }

  dispose(): void {
    this.disposed = true;
    if (this.reconnectTimer) clearTimeout(this.reconnectTimer);
    this.reconnectTimer = undefined;
    this.clearStopNotice();
    this.socket?.destroy();
    this.socket = undefined;
  }

  private clearStopNotice(): void {
    if (this.stopNoticeTimer) clearInterval(this.stopNoticeTimer);
    this.stopNoticeTimer = undefined;
    this.stopNoticeStatusBar?.dispose();
    this.stopNoticeStatusBar = undefined;
    this.stopNoticeNonce = '';
  }

  private connect(): void {
    if (this.disposed || this.socket) return;
    let identity: RuntimeIdentity;
    let endpoint: IpcEndpoint;
    try {
      identity = runtimeIdentity();
      endpoint = ipcEndpoint();
    } catch {
      console.error('[Tenon Workspace Control] IPC_IDENTITY_UNAVAILABLE');
      this.scheduleReconnect();
      return;
    }
    const socket = openIpcConnection(endpoint);
    this.socket = socket;
    this.buffer = '';
    this.registered = false;
    socket.setTimeout(IPC_TIMEOUT_MS, () => {
      if (!this.registered) socket.destroy();
    });
    socket.once('error', (error: NodeJS.ErrnoException) => {
      console.error(`[Tenon Workspace Control] IPC_CONNECT_FAILED:${String(error.code || 'UNKNOWN')}`);
      socket.destroy();
    });
    socket.once('close', () => {
      if (this.socket === socket) this.socket = undefined;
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

  private scheduleReconnect(): void {
    if (this.disposed || this.reconnectTimer) return;
    const delay = this.reconnectDelayMs;
    this.reconnectDelayMs = Math.min(this.reconnectDelayMs * 2, RECONNECT_MAX_MS);
    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = undefined;
      this.connect();
    }, delay);
  }

  private receive(socket: net.Socket, identity: RuntimeIdentity, chunk: Buffer): void {
    if (this.socket !== socket) return;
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

  private async handleLine(
    socket: net.Socket,
    identity: RuntimeIdentity,
    line: string,
  ): Promise<void> {
    let message: Record<string, unknown>;
    try {
      const parsed: unknown = JSON.parse(line);
      if (!isRecord(parsed)) throw new Error('message is not an object');
      message = parsed;
    } catch {
      socket.destroy();
      return;
    }
    if (
      message.workspace_id !== identity.workspace_id ||
      message.lease_id !== identity.lease_id ||
      message.fencing_epoch !== identity.fencing_epoch
    ) {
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
      const request = message as unknown as PrepareStopRequest;
      if (
        !noncePattern.test(String(request.nonce || '')) ||
        !Number.isSafeInteger(request.deadline) ||
        request.deadline < Date.now() ||
        request.deadline > Date.now() + 30_000 ||
        !isRecord(request.payload) ||
        Object.keys(request.payload).length !== 1 ||
        typeof request.payload.reason !== 'string'
      ) {
        socket.destroy();
        return;
      }
      const result = await prepareStopSnapshot(request.deadline);
      if (this.socket !== socket || !this.registered || request.deadline < Date.now()) return;
      socket.write(JSON.stringify({
        ...identity,
        nonce: request.nonce,
        deadline: request.deadline,
        type: 'prepare_stop_result',
        payload: result,
      }) + '\n');
      return;
    }
    const request = message as unknown as StopNoticeRequest;
    if (
      !noncePattern.test(String(request.nonce || '')) ||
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
      request.payload.effective_at > Date.now() + 30_000
    ) {
      socket.destroy();
      return;
    }
    if (!vscode.workspace.getConfiguration('tenonWorkspace').get<boolean>('stopNotice.enabled', true)) {
      socket.write(JSON.stringify({
        ...identity,
        nonce: request.nonce,
        deadline: request.deadline,
        type: 'stop_notice_ack',
        payload: {received: false},
      }) + '\n');
      return;
    }
    this.showStopNotice(request);
    socket.write(JSON.stringify({
      ...identity,
      nonce: request.nonce,
      deadline: request.deadline,
      type: 'stop_notice_ack',
      payload: {received: true},
    }) + '\n');
  }

  private showStopNotice(request: StopNoticeRequest): void {
    this.clearStopNotice();
    this.stopNoticeNonce = request.nonce;
    const stopAt = Date.now() + request.payload.countdown_seconds * 1_000;
    const statusBar = vscode.window.createStatusBarItem(
      vscode.StatusBarAlignment.Right,
      100,
    );
    statusBar.name = 'Tenon Workspace Stop Countdown';
    statusBar.tooltip = localize('Workspace stop countdown');
    this.stopNoticeStatusBar = statusBar;
    statusBar.show();
    const update = (): void => {
      if (this.stopNoticeNonce !== request.nonce) return;
      const remaining = Math.max(0, Math.ceil((stopAt - Date.now()) / 1_000));
      statusBar.text = `$(warning) ${localize('Workspace stops in {0}s', remaining)}`;
      if (remaining === 0) this.clearStopNotice();
    };
    update();
    this.stopNoticeTimer = setInterval(update, 1_000);
    const continueRunning = localize('Continue running');
    void vscode.window.showWarningMessage(
      localize(
        'Workspace will stop in {0} seconds ({1}).',
        request.payload.countdown_seconds,
        request.payload.reason,
      ),
      ...(request.payload.cancellable ? [continueRunning] : []),
    ).then((selection) => {
      if (
        selection !== continueRunning ||
        this.stopNoticeNonce !== request.nonce
      ) return;
      void reportActivity('user_cancel_stop_notice').catch(() => undefined);
      this.clearStopNotice();
    });
  }
}

async function getDirtySummary(): Promise<DirtySummary> {
  const allDirtyDocuments = vscode.workspace.textDocuments
    .filter((document) => document.isDirty)
    .map((document, index) => document.isUntitled
      ? `untitled:${index + 1}`
      : vscode.workspace.asRelativePath(document.uri, false).slice(0, MAX_SUMMARY_TEXT));
  const repositories = await getGitRepositories();
  const allRepositories: GitRepositorySummary[] = repositories.map((repository: any) => ({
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

async function beforePrepareStopDeadline<T>(
  operation: Promise<T>,
  deadline: number,
  fallback: T,
): Promise<T> {
  const remaining = deadline - Date.now() - PREPARE_STOP_DEADLINE_MARGIN_MS;
  if (remaining <= 0) return fallback;
  const timeoutMs = Math.min(PREPARE_STOP_STEP_TIMEOUT_MS, remaining);
  let timer: NodeJS.Timeout | undefined;
  try {
    return await Promise.race([
      operation.catch(() => fallback),
      new Promise<T>((resolve) => {
        timer = setTimeout(() => resolve(fallback), timeoutMs);
      }),
    ]);
  } finally {
    if (timer) clearTimeout(timer);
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

async function prepareStopSnapshot(
  deadline = Date.now() + IPC_TIMEOUT_MS,
): Promise<{saved: boolean; dirty: object}> {
  const saved = await beforePrepareStopDeadline(
    Promise.resolve(
      vscode.commands.executeCommand('workbench.action.files.saveAll'),
    ).then(() => true),
    deadline,
    false,
  );
  const dirty = await beforePrepareStopDeadline(
    getDirtySummary(),
    deadline,
    FAILED_DIRTY_SUMMARY,
  );
  return {saved, dirty};
}

async function prepareStop(): Promise<unknown> {
  return prepareStopSnapshot();
}

function submissionRepository(dirty: DirtySummary): GitRepositorySummary {
  if (
    dirty.dirty_documents_truncated ||
    dirty.repositories_truncated ||
    dirty.dirty_documents.length ||
    dirty.repositories.length !== 1
  ) {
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
  if (
    !/^(?:[0-9a-f]{40}|[0-9a-f]{64})$/.test(repository.commit) ||
    counts.some((value) => !Number.isSafeInteger(value) || value < 0)
  ) {
    throw new Error('Git repository state is unavailable for submission');
  }
  return repository;
}

/**
 * 判断工作区是否有需要提交并推送的改动。
 *
 * 只有「干净且已推送」的仓库可以直接用 HEAD commit 提交训练；
 * 其余情况先走 `commitAndPushRepository` 自动提交。
 */
function needsCommit(repository: GitRepositorySummary): boolean {
  return (
    repository.working_tree_changes > 0 ||
    repository.index_changes > 0 ||
    repository.merge_changes > 0 ||
    repository.untracked_changes > 0
  );
}

/**
 * 为提交训练自动生成提交说明。
 *
 * 说明里带提交意图前缀，便于在代码页的提交历史里区分人工提交与系统提交。
 */
function submissionCommitMessage(submissionId: string): string {
  return `chore(training): 提交工作区改动 ${submissionId.slice(0, 8)}`;
}

/**
 * 在工作区仓库内执行 `git add --all`、`git commit` 与 `git push`。
 *
 * 依赖容器 entrypoint 已导出的 `GIT_SSH` / `GIT_SSH_VARIANT` 与已配置的
 * 分支 upstream，因此这里不拼接任何 SSH 参数。
 * 返回推送后的 HEAD commit SHA。
 */
async function commitAndPushRepository(
  repository: GitRepositorySummary,
  submissionId: string,
): Promise<string> {
  const repositories = await getGitRepositories();
  if (repositories.length !== 1) {
    throw new Error('Git repository changed during submission');
  }
  const live = repositories[0];
  const root = await archiveRepositoryRoot(live);
  const relativeRoot = vscode.workspace.asRelativePath(live.rootUri, false).slice(0, MAX_SUMMARY_TEXT);
  if (relativeRoot !== repository.root) {
    throw new Error('Git repository changed during submission');
  }

  await runCaptured(GIT_BINARY, ['add', '--all'], root, MAX_PROCESS_STDERR_BYTES);
  try {
    await runCaptured(
      GIT_BINARY,
      ['commit', '--no-verify', '-m', submissionCommitMessage(submissionId)],
      root,
      MAX_PROCESS_STDERR_BYTES,
    );
  } catch (error) {
    // `git commit` 在没有实际改动时会以非零退出；此时只要暂存区为空就继续推送。
    const staged = await runCaptured(
      GIT_BINARY,
      ['diff', '--cached', '--name-only'],
      root,
      MAX_PROCESS_STDERR_BYTES,
    );
    if (staged.toString('utf8').trim()) throw error;
  }

  const branch = String(live.state?.HEAD?.name || repository.branch || '');
  if (!branch) throw new Error('Workspace Git branch is unavailable');
  try {
    await runCaptured(GIT_BINARY, ['push', 'origin', `HEAD:refs/heads/${branch}`], root, MAX_PROCESS_STDERR_BYTES);
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    throw new Error(
      `推送代码失败，请先在终端里同步远端更新后重试。${message ? ` (${message.slice(0, 200)})` : ''}`,
    );
  }

  const head = await runCaptured(GIT_BINARY, ['rev-parse', 'HEAD'], root, MAX_PROCESS_STDERR_BYTES);
  const commit = head.toString('utf8').trim().toLowerCase();
  if (!/^(?:[0-9a-f]{40}|[0-9a-f]{64})$/.test(commit)) {
    throw new Error('Workspace Git commit is invalid after push');
  }
  return commit;
}

function isCleanAndPushed(repository: GitRepositorySummary): boolean {
  return repository.has_upstream === true &&
    repository.ahead === 0 &&
    repository.working_tree_changes === 0 &&
    repository.index_changes === 0 &&
    repository.merge_changes === 0 &&
    repository.untracked_changes === 0;
}

async function createDirtySnapshot(
  dirty: DirtySummary,
  submissionId: string,
): Promise<string> {
  const summary = submissionRepository(dirty);
  const repositories = await getGitRepositories();
  if (repositories.length !== 1) throw new Error('Git repository changed during submission');
  const repository = repositories[0];
  const currentRoot = vscode.workspace.asRelativePath(repository.rootUri, false).slice(0, MAX_SUMMARY_TEXT);
  if (currentRoot !== summary.root) throw new Error('Git repository changed during submission');
  const repositoryRoot = await archiveRepositoryRoot(repository);
  const files = await gitLsFiles(repositoryRoot);
  return vscode.window.withProgress(
    {
      location: vscode.ProgressLocation.Notification,
      title: 'Preparing workspace code snapshot',
      cancellable: false,
    },
    async (progress) => {
      progress.report({message: 'Calculating archive hash'});
      const descriptor = await measureArchive(repositoryRoot, files);
      progress.report({message: 'Requesting direct upload'});
      const prepared = preparedUpload(
        await sendIpc(
          'action',
          {
            name: 'prepare_snapshot_upload',
            input: {
              source_filename: `workspace-code-${submissionId}.tar.gz`,
              size_bytes: descriptor.sizeBytes,
              content_hash: descriptor.contentHash,
            },
          },
          30_000,
        ),
        descriptor,
      );
      progress.report({message: 'Uploading directly to object storage'});
      await uploadArchive(repositoryRoot, files, descriptor, prepared.uploadUrl);
      const currentFiles = await gitLsFiles(repositoryRoot);
      if (!sameGitFiles(files, currentFiles)) {
        throw new Error('Workspace files changed while the snapshot was uploaded');
      }
      progress.report({message: 'Finalizing code snapshot'});
      return completedUpload(await sendIpc(
        'action',
        {
          name: 'complete_snapshot_upload',
          input: {upload_id: prepared.uploadId},
        },
        30_000,
      ));
    },
  );
}

async function submitTraining(options: unknown): Promise<unknown> {
  const provided = isRecord(options) ? options : {};
  const defaults = vscode.workspace
    .getConfiguration('tenonWorkspace')
    .get<Record<string, unknown>>('trainingDefaults', {});
  let experimentId = String(provided.experiment_id || defaults.experiment_id || '');
  const uuidPattern = /^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;
  if (!uuidPattern.test(experimentId)) {
    const choice = await vscode.window.showWarningMessage(
      localize('Choose a training experiment before submitting workspace code.'),
      {modal: true},
      localize('Open training project'),
      localize('Enter experiment ID'),
    );
    if (choice === localize('Open training project')) {
      await openTrainingProject();
      return undefined;
    }
    if (choice !== localize('Enter experiment ID')) return undefined;
    experimentId = String(await vscode.window.showInputBox({
      title: localize('Submit workspace code for training'),
      prompt: localize('Training experiment UUID'),
      validateInput: (value) => uuidPattern.test(value) ? undefined : localize('Enter a valid experiment UUID'),
    }) || '');
  }
  if (!uuidPattern.test(experimentId)) return undefined;
  const defaultConfig = isRecord(defaults.config) ? defaults.config : {};
  const providedConfig = isRecord(provided.config) ? provided.config : {};
  const normalizedOptions = {
    submission_id: crypto.randomUUID(),
    experiment_id: experimentId,
    name: String(provided.name || defaults.name || '').slice(0, 200).trim(),
    priority: Number(provided.priority ?? defaults.priority ?? 0),
    config: {...defaultConfig, ...providedConfig},
  };
  try {
    await vscode.commands.executeCommand('workbench.action.files.saveAll');
  } catch {
    throw new Error('Workspace documents could not be saved');
  }
  let dirty = await getDirtySummary();
  let repository = submissionRepository(dirty);
  let snapshotId = '';
  if (!isCleanAndPushed(repository)) {
    if (needsCommit(repository)) {
      // 脏工作区：先自动提交并推送，再按干净 commit 提交训练。
      await commitAndPushRepository(repository, normalizedOptions.submission_id);
      dirty = await getDirtySummary();
      repository = submissionRepository(dirty);
    }
    if (isCleanAndPushed(repository)) {
      snapshotId = '';
    } else {
      // 已提交但尚未推送（例如远端有更新导致推送失败）：回退到上传包通道。
      snapshotId = await createDirtySnapshot(dirty, normalizedOptions.submission_id);
    }
  }
  const operation = submittedOperation(await sendIpc(
    'action',
    {
      name: 'submit_training',
      input: {options: normalizedOptions, dirty, snapshot_id: snapshotId},
    },
    30_000,
  ));
  await vscode.window.showInformationMessage(
    localize('Training submission accepted. Operation ID: {0}', operation.operation_id),
  );
  return operation;
}

async function openTrainingJob(jobId: unknown): Promise<boolean> {
  const id = String(jobId || '');
  if (!/^[0-9a-f-]{36}$/i.test(id)) throw new Error('Training job ID is invalid');
  const panel = panelRootUrl();
  return vscode.env.openExternal(vscode.Uri.joinPath(vscode.Uri.parse(panel.toString()), 'training', 'jobs', id));
}

let lastActivityAt = 0;
function activityStatus(summary: DirtySummary): ActivityStatus {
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

async function reportActivity(kind = 'editor'): Promise<void> {
  const now = Date.now();
  if (now - lastActivityAt < ACTIVITY_INTERVAL_MS) return;
  lastActivityAt = now;
  let status: ActivityStatus;
  try {
    status = activityStatus(await getDirtySummary());
  } catch {
    status = {
      dirty_state: 'unknown',
      unsaved_file_count: 0,
      git_change_count: 0,
      active_terminal_count: vscode.window.terminals.length,
      active_task_count: vscode.tasks.taskExecutions.length,
      debug_active: vscode.debug.activeDebugSession !== undefined,
    };
  }
  await sendIpc('activity', {kind, occurred_at: new Date(now).toISOString(), status});
}

export function activate(context: vscode.ExtensionContext): void {
  console.log('[Tenon Workspace Control] EXTENSION_ACTIVATED');
  void initializeWorkspaceRepository().catch(() => {
    console.error('[Tenon Workspace Control] GIT_BOOTSTRAP_FAILED');
    void vscode.window.showErrorMessage(localize('Workspace repository initialization failed'));
  });
  const registeredIpc = new RegisteredIpcConnection();
  registeredIpc.start();
  registerWorkspaceStopStatusItem(context);
  context.subscriptions.push(
    registeredIpc,
    vscode.commands.registerCommand('workspace.prepareStop', prepareStop),
    vscode.commands.registerCommand('workspace.endWorkspace', endWorkspace),
    vscode.commands.registerCommand('workspace.openWorkspaceDashboard', openWorkspaceDashboard),
    vscode.commands.registerCommand('workspace.openTrainingProject', openTrainingProject),
    vscode.commands.registerCommand('workspace.submitTraining', submitTraining),
    vscode.commands.registerCommand('workspace.openTrainingJob', openTrainingJob),
    vscode.commands.registerCommand('workspace.reportActivity', reportActivity),
    vscode.commands.registerCommand('workspace.getDirtySummary', getDirtySummary),
    vscode.workspace.onDidChangeTextDocument(() => void reportActivity('document')),
    vscode.window.onDidChangeWindowState((event) => event.focused && void reportActivity('focus')),
    vscode.window.onDidOpenTerminal(() => void reportActivity('terminal')),
    vscode.tasks.onDidStartTask(() => void reportActivity('task')),
    vscode.debug.onDidStartDebugSession(() => void reportActivity('debug')),
    vscode.window.createTreeView('tenonWorkspace.control', {
      treeDataProvider: new WorkspaceControlTreeProvider(),
    }),
  );
}

export function deactivate(): void {}
