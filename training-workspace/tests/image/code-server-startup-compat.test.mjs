import assert from 'node:assert/strict';
import fs from 'node:fs';
import { test } from 'node:test';

test('preview registers the local language pack before the editor starts, without enabling its control extension', () => {
  const entrypoint = fs.readFileSync(new URL('../../deploy/code-server/entrypoint.sh', import.meta.url), 'utf8');
  const previewStart = entrypoint.indexOf('if [ "\${SM_WORKSPACE_ENV_PREVIEW:-}" = "1" ]; then');
  assert.ok(previewStart >= 0);
  const preview = entrypoint.slice(previewStart, entrypoint.indexOf('exec code-server', previewStart));
  assert.ok(preview.includes('/opt/tenon/bin/workspace-configure-language-pack'));
  const previewExec = entrypoint.slice(previewStart, entrypoint.indexOf('\nfi', previewStart) + 3);
  assert.ok(previewExec.includes('--disable-extension tenon.tenon-workspace-control'));
  assert.ok(entrypoint.indexOf('/opt/tenon/bin/workspace-configure-language-pack', entrypoint.indexOf('/opt/tenon/bin/workspace-install-managed-extensions')) > 0);
});

const artifact = process.env.TENON_TEST_PINNED_WORKBENCH_JS;
if (!artifact) {
  test('pinned code-server 4.150.0 workbench behavior', { skip: 'TENON_TEST_PINNED_WORKBENCH_JS not set' }, () => {});
} else {
const bundle = fs.readFileSync(artifact, 'utf8');

function method(start, end) {
  const i = bundle.indexOf(start);
  assert.ok(i >= 0 && bundle.indexOf(start, i + 1) < 0, 'unique method ' + start);
  const j = bundle.indexOf(end, i + start.length);
  assert.ok(j > i, 'method terminator ' + end);
  return bundle.slice(i, j);
}

const L = {
  revive(entry) {
    if (!entry) return;
    return { ...entry, with(delta) { return { ...entry, ...delta }; } };
  },
};
const re = { vscodeRemote: 'vscode-remote' };
const GalleryFallback = Symbol('gallery');
class Ae { constructor() { throw GalleryFallback; } }
const lookup = new Function('L', 're', 'Ae', 'return class { ' +
  method('async getBuiltInExtensionTranslationsUri(e,t){', 'getInstalledLanguages(){return this.languagePackService.getInstalledLanguages()}') + '}'
)(L, re, Ae);

test('bundled zh-cn translations use native remote registry and original authority', async () => {
  const subject = new lookup();
  subject.__tenonLanguagePackAuthority = '192.168.1.112:18443';
  let called = 0;
  subject.languagePackService = {
    getBuiltInExtensionTranslationsUri(id, locale) {
      called++;
      assert.equal(id, 'vscode.git');
      assert.equal(locale, 'zh-cn');
      return { scheme: 'file', authority: '', path: '/workspace/code-server/extensions/pack/vscode.git.i18n.json' };
    }
  };
  const result = await subject.getBuiltInExtensionTranslationsUri('vscode.git', 'zh-cn');
  assert.deepEqual(result, {
    scheme: 'vscode-remote',
    authority: '192.168.1.112:18443',
    path: '/workspace/code-server/extensions/pack/vscode.git.i18n.json',
  });
  assert.equal(called, 1);
});

test('missing bundled translations do not contact the external gallery; other languages retain it', async () => {
  const subject = new lookup();
  subject.__tenonLanguagePackAuthority = 'same-host';
  subject.languagePackService = { getBuiltInExtensionTranslationsUri: async () => undefined };
  assert.equal(await subject.getBuiltInExtensionTranslationsUri('vscode.unknown', 'zh-cn'), undefined);
  await assert.rejects(subject.getBuiltInExtensionTranslationsUri('vscode.git', 'ja'), value => value === GalleryFallback);
  subject.__tenonLanguagePackAuthority = undefined;
  await assert.rejects(subject.getBuiltInExtensionTranslationsUri('vscode.git', 'zh-cn'), value => value === GalleryFallback);
});

test('native language registry cannot substitute a foreign authority or network URI', async () => {
  const subject = new lookup();
  subject.__tenonLanguagePackAuthority = 'same-host';
  for (const entry of [
    { scheme: 'https', authority: 'external', path: '/bundle' },
    { scheme: 'file', authority: 'external', path: '/bundle' },
    { scheme: 'file', authority: '', path: 'relative' },
  ]) {
    subject.languagePackService = { getBuiltInExtensionTranslationsUri: async () => entry };
    await assert.rejects(subject.getBuiltInExtensionTranslationsUri('vscode.git', 'zh-cn'), /Invalid installed language pack URI/);
  }
});

const Receipts = new Function('k3a', 'return class { ' +
  method('async getInstallations(e,t,i){this.throwIfCancelled(t);let n=i?.plugins===!1?', 'async install(e,t,i){') + '}'
)(100);

function receiptFixture({ registered = true, signedIn = false, target = undefined, result = [{ id: 'receipt' }] } = {}) {
  const subject = new Receipts();
  let calls = 0, localSessionChecks = 0, errors = 0;
  subject.target = target;
  subject.__tenonAuthenticationService = {
    isAuthenticationProviderRegistered(id) {
      assert.equal(id, 'github');
      return registered;
    },
    async getSessions(id, scopes, options) {
      localSessionChecks++;
      assert.equal(id, 'github');
      assert.equal(scopes, undefined);
      assert.deepEqual(options, { silent: true });
      return signedIn ? [{ id: 'authenticated-session' }] : [];
    }
  };
  subject.__tenonAuthGeneration = 0;
  subject.providerId = 'copilotcli';
  subject.throwIfCancelled = token => { if (token?.cancelled) throw Error('cancelled'); };
  subject.getPluginInstallations = async () => [{ id: 'plugin' }];
  subject.getBackendSession = () => 'backend-session';
  subject.agentHostService = {
    listCustomizationInstallations: async () => {
      calls++;
      if (typeof result === 'function') return result();
      return result;
    },
  };
  subject.logService = { error() { errors++; } };
  subject.receiptInstallations = new Map([['backend-session', [{ id: 'old-receipt' }]]]);
  subject.catalogAuthenticationRequired = new Set();
  subject.resolveRegistryNames = () => {};
  subject.toRecordedInstallation = (session, receipt) => receipt;
  return { subject, calls: () => calls, localSessionChecks: () => localSessionChecks, errors: () => errors };
}

test('unsigned local host does not issue a protected receipt request or display stale receipts', async () => {
  for (const registered of [false, true]) {
    const f = receiptFixture({ registered, signedIn: false });
    assert.deepEqual(await f.subject.getInstallations({}, undefined, {}), [{ id: 'plugin' }]);
    assert.equal(f.calls(), 0);
    assert.equal(f.errors(), 0);
    assert.equal(f.localSessionChecks(), registered ? 1 : 0);
    assert.equal(f.subject.receiptInstallations.size, 0);
    assert.equal(f.subject.catalogAuthenticationRequired.has('__tenon-sdk-receipts'), true);
  }
});

test('authenticated local and independently linked remote hosts still use the real backend policy', async () => {
  for (const args of [{ signedIn: true }, { signedIn: false, target: {} }]) {
    const f = receiptFixture(args);
    assert.deepEqual(await f.subject.getInstallations({}, undefined, {}), [{ id: 'receipt' }, { id: 'plugin' }]);
    assert.equal(f.calls(), 1);
    assert.equal(f.localSessionChecks(), args.target ? 0 : 1);
  }
  const denied = receiptFixture({ signedIn: true, result: () => { throw Error('policy denied'); } });
  await denied.subject.getInstallations({}, undefined, {});
  assert.equal(denied.calls(), 1);
  assert.equal(denied.errors(), 1, 'signed-in policy failures remain observable');
});

test('account generation change cannot repopulate prior receipt inventory', async () => {
  let resolve;
  const f = receiptFixture({ signedIn: true, result: () => new Promise(r => { resolve = r; }) });
  const flight = f.subject.getInstallations({}, undefined, {});
  for (let i = 0; i < 10 && !resolve; i++) await Promise.resolve();
  assert.ok(resolve);
  f.subject.__tenonAuthGeneration++;
  f.subject.receiptInstallations.clear();
  resolve([{ id: 'old-account-response' }]);
  assert.deepEqual(await flight, [{ id: 'plugin' }]);
  assert.equal(f.subject.receiptInstallations.size, 0);
});

test('cancellation and the native opt-out still prevent the protected request', async () => {
  const f = receiptFixture({ signedIn: true });
  await assert.rejects(f.subject.getInstallations({}, { cancelled: true }, {}), /cancelled/);
  assert.deepEqual(await f.subject.getInstallations({}, undefined, { receipts: false }), [{ id: 'plugin' }]);
  assert.equal(f.calls(), 0);
});

const Session = new Function('d5', 'kk', 'return class { ' +
  method('async initializeSession(e){this.trace("initializeSession",', 'async activateDefaultAgent(e){') + '}'
)((resource) => resource === 'local', async () => {});
test('agent-host sessions avoid unrelated default agent activation, while local policy is preserved', async () => {
  const subject = new Session();
  let activated = 0;
  subject.trace = () => {};
  subject.policyInitialized = true;
  subject.managedPolicy = { get: () => false };
  subject._hasAgentHostContribution = resource => resource === 'external';
  subject.activateDefaultAgent = async () => { activated++; };
  await subject.initializeSession({ sessionResource: 'external', initialLocation: 'panel' });
  assert.equal(activated, 0);
  await subject.initializeSession({ sessionResource: 'local', initialLocation: 'panel' });
  assert.equal(activated, 1);
  subject.managedPolicy = { get: () => true };
  await subject.initializeSession({ sessionResource: 'local', initialLocation: 'panel' });
  assert.equal(activated, 1);
});


// Exercise the actual constructor's auth-event wiring independently of
// workbench service initialization and verify the dependency injection slot.
const ctorStart = 'KPe=class extends T{constructor(';
const ctor = method(ctorStart, 'this.agentHostService=i?i.connection:n,').slice('KPe='.length);
class TestDisposable { _register(value) { return value; } }
class TestEmitter { fired = 0; fire() { this.fired++; } }
const Constructor = new Function('T', 'O', 'ct', 'return ' + ctor + '}}')(TestDisposable, TestEmitter, Map);

test('actual auth listeners clear local cached receipts and invalidate requests, never linked-host receipts', () => {
  const injected = 'KPe=C([m(3,ns),m(4,vr),m(5,rd),m(6,Lt),m(7,me),m(8,Eai),m(9,Rr),m(10,rp),m(11,Pz),m(12,fT),m(13,hs)],KPe);';
  assert.ok(bundle.includes(injected), 'authentication service is injected in constructor slot 13');
  for (const target of [undefined, {}]) {
    const callbacks = {};
    const auth = {
      onDidChangeSessions(fn) { callbacks.change = fn; return {}; },
      onDidRegisterAuthenticationProvider(fn) { callbacks.register = fn; return {}; },
      onDidUnregisterAuthenticationProvider(fn) { callbacks.unregister = fn; return {}; },
    };
    const subject = new Constructor('copilotcli', () => {}, target, undefined, undefined, undefined,
      undefined, undefined, undefined, undefined, undefined, undefined, undefined, auth);
    subject.receiptInstallations.set('cached-session', [{ id: 'old' }]);
    subject.catalogAuthenticationRequired.add('__tenon-sdk-receipts');
    callbacks.change({ providerId: 'github' });
    callbacks.register({ id: 'github' });
    callbacks.unregister({ id: 'github' });
    callbacks.change({ providerId: 'other' });
    assert.equal(subject.__tenonAuthGeneration, target ? 0 : 3);
    assert.equal(subject.receiptInstallations.size, target ? 1 : 0);
    assert.equal(subject.catalogAuthenticationRequired.has('__tenon-sdk-receipts'), Boolean(target));
    assert.equal(subject._onDidChange.fired, target ? 0 : 3);
  }
});
}

const agentHostArtifact = process.env.TENON_TEST_PINNED_AGENT_HOST_JS;
test('Agent Host throttler preserves a queued task across a reentrant active promise', {
  skip: !agentHostArtifact && 'TENON_TEST_PINNED_AGENT_HOST_JS not set',
}, async () => {
  const bundle = fs.readFileSync(agentHostArtifact, 'utf8');
  const begin = 'Yr=class{constructor(){';
  const start = bundle.indexOf(begin);
  assert.ok(start >= 0 && bundle.indexOf(begin, start + 1) < 0);
  const end = bundle.indexOf(',mt=class', start);
  assert.ok(end > start);
  class CancellationTokenSource {
    token = {isCancellationRequested: false};
    cancel() { this.token.isCancellationRequested = true; }
  }
  const Throttler = new Function('Ne', 'let Yr;' + bundle.slice(start, end) + ';return Yr;')(CancellationTokenSource);
  for (let i = 0; i < 100; i++) {
    const q = new Throttler();
    let releaseA, releaseB;
    const first = new Promise(r => releaseA = r);
    const next = new Promise(r => releaseB = r);
    const calls = [];
    const a = q.queue(() => { calls.push('A'); return first; });
    let b;
    // Registered after A's completion observer and before C's drain
    // callback: B becomes active while C is still queued.
    first.then(() => {
      b = q.queue(() => { calls.push('B'); return next; });
      b.catch(() => {});
    });
    const c = q.queue(() => { calls.push('C'); return Promise.resolve('C'); });
    c.catch(() => {});
    releaseA('A');
    await new Promise(r => setImmediate(r));
    releaseB('B');
    assert.deepEqual(await Promise.allSettled([a, b, c]), [
      {status: 'fulfilled', value: 'A'},
      {status: 'fulfilled', value: 'B'},
      {status: 'fulfilled', value: 'C'},
    ]);
    assert.deepEqual(calls, ['A', 'B', 'C']);
  }
});
