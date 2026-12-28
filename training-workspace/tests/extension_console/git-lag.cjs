const assert = require('node:assert/strict');
const {test} = require('node:test');
const Module = require('node:module');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const {execFileSync} = require('node:child_process');

let warnings = [];
let commands = [];
let pick = false;
const original = Module._load;
Module._load = function(request, ...args) {
  return request === 'vscode' ? {
    window: {async showWarningMessage(message, action) {
      warnings.push(message);
      return pick ? action : undefined;
    }},
    commands: {async executeCommand(command) { commands.push(command); }},
  } : original.call(this, request, ...args);
};
const {notifyWorkspaceGitLag} = require(path.join(process.env.TENON_EXTENSION_TEST_DIST || path.resolve(__dirname, '../../extension/dist'), 'extension.js'));
Module._load = original;

test('lag and divergence are explained without changing HEAD, index, files or refs', async t => {
  const root = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'tenon-git-lag-')));
  const git = (...args) => execFileSync('/usr/bin/git', args, {cwd: root, encoding: 'utf8', stdio: ['ignore', 'pipe', 'pipe']}).trim();
  const readme = path.join(root, 'README.md');
  const index = path.join(root, '.git/index');
  const snapshot = () => [git('rev-parse', 'HEAD'), git('rev-parse', 'refs/remotes/origin/main'), fs.readFileSync(index), fs.readFileSync(readme)];
  t.after(() => fs.rmSync(root, {recursive: true, force: true}));
  Object.assign(process.env, {SM_WORKSPACE_DIR: root, SM_WORKSPACE_GIT_REMOTE_URL: 'ssh://git@example.test/group/repo.git', SM_WORKSPACE_GIT_DEFAULT_BRANCH: 'main'});
  delete process.env.SM_WORKSPACE_ENV_PREVIEW;
  git('init', '-b', 'main'); git('config', 'user.name', 'Test'); git('config', 'user.email', 'test@example.test');
  fs.writeFileSync(readme, 'old\n'); git('add', 'README.md'); git('commit', '-m', 'old');
  const old = git('rev-parse', 'HEAD');
  for (let n = 0; n < 3; n++) {
    fs.writeFileSync(path.join(root, 'new' + n), String(n));
    git('add', '.'); git('commit', '-m', 'remote ' + n);
  }
  git('update-ref', 'refs/remotes/origin/main', 'HEAD');
  git('reset', '--hard', old);
  fs.writeFileSync(readme, 'user change\n'); git('add', 'README.md');
  let before = snapshot();
  pick = true;
  await notifyWorkspaceGitLag();
  assert.match(warnings.pop(), /落后远端分支 3 个提交/);
  assert.deepEqual(commands, ['workbench.view.scm']);
  assert.deepEqual(snapshot(), before);
  assert.equal(fs.existsSync(path.join(root, 'new0')), false);

  git('commit', '-m', 'local change');
  before = snapshot(); pick = false;
  await notifyWorkspaceGitLag();
  assert.match(warnings.pop(), /本地 1 个、远端 3 个独有提交/);
  assert.deepEqual(snapshot(), before);

  git('update-ref', 'refs/remotes/origin/main', 'HEAD');
  await notifyWorkspaceGitLag(); assert.equal(warnings.length, 0);
  git('update-ref', '-d', 'refs/remotes/origin/main');
  await notifyWorkspaceGitLag(); assert.equal(warnings.length, 0);
});
