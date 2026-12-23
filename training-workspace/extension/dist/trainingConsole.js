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
exports.TrainingConsole = void 0;
exports.validateSubmission = validateSubmission;
exports.validateQuery = validateQuery;
const vscode = __importStar(require("vscode"));
const crypto_1 = require("crypto");
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;
const listKinds = new Set(['experiments', 'environments', 'versions', 'datasets', 'revisions', 'jobs', 'project_jobs']);
const parentKinds = new Set(['versions', 'revisions', 'stdout', 'stderr', 'job_detail']);
const terminal = new Set(['completed', 'failed', 'cancelled', 'canceled', 'stopped', 'succeeded', 'preempted']);
function object(value) { return typeof value === 'object' && value !== null && !Array.isArray(value); }
function text(value, max) { return typeof value === 'string' && value.length <= max; }
function integer(value, min, max) {
    return typeof value === 'number' && Number.isSafeInteger(value) && value >= min && value <= max;
}
function uuid(value) { return typeof value === 'string' && UUID.test(value); }
function shape(value, keys) {
    return Object.keys(value).length === keys.length && Object.keys(value).every(k => keys.includes(k));
}
function invalid() { throw new Error('invalid_request'); }
function validateSubmission(raw) {
    if (!object(raw) || !shape(raw, ['experiment_id', 'name', 'priority', 'config']) ||
        !uuid(raw.experiment_id) || !text(raw.name, 400) || !raw.name.trim() ||
        !integer(raw.priority, 0, 100) || !object(raw.config))
        invalid();
    const cfg = raw.config;
    if (!shape(cfg, ['env_preset_version_id', 'dataset_version_ids', 'entrypoint', 'args', 'gpu_request', 'max_runtime_seconds']) ||
        !uuid(cfg.env_preset_version_id) || !Array.isArray(cfg.dataset_version_ids) || cfg.dataset_version_ids.length > 64 ||
        !cfg.dataset_version_ids.every(uuid) || new Set(cfg.dataset_version_ids).size !== cfg.dataset_version_ids.length ||
        !text(cfg.entrypoint, 1024) || !cfg.entrypoint.trim() || /[\r\n\0]/.test(cfg.entrypoint) ||
        !Array.isArray(cfg.args) || cfg.args.length > 128 || !cfg.args.every(a => text(a, 4096) && !a.includes('\0')) ||
        cfg.args.reduce((n, a) => n + a.length, 0) > 32768 || !integer(cfg.max_runtime_seconds, 0, 604800) ||
        !object(cfg.gpu_request))
        invalid();
    const gpu = cfg.gpu_request;
    if (gpu.kind === 'cpu') {
        if (!shape(gpu, ['kind', 'vendor', 'count', 'min_memory_gb']) || gpu.vendor !== 'cpu' || gpu.count !== 1 || gpu.min_memory_gb !== 0)
            invalid();
    }
    else if (gpu.kind === 'gpu') {
        if (!shape(gpu, ['kind', 'count', 'min_memory_gb']) || !integer(gpu.count, 1, 128) || !integer(gpu.min_memory_gb, 0, 4096))
            invalid();
    }
    else
        invalid();
    return { experiment_id: raw.experiment_id, name: raw.name.trim(), priority: raw.priority,
        config: { env_preset_version_id: cfg.env_preset_version_id, dataset_version_ids: [...cfg.dataset_version_ids],
            entrypoint: cfg.entrypoint.trim(), args: [...cfg.args],
            gpu_request: { ...gpu }, ...(cfg.max_runtime_seconds ? { max_runtime_seconds: cfg.max_runtime_seconds } : {}) } };
}
function validateQuery(input) {
    if (!object(input) || !shape(input, ['id', 'action', 'payload']) || !integer(input.id, 1, Number.MAX_SAFE_INTEGER) ||
        !text(input.action, 32) || !object(input.payload))
        invalid();
    const p = input.payload;
    switch (input.action) {
        case 'read': {
            if (!text(p.kind, 24) || (!listKinds.has(p.kind) && !['stdout', 'stderr', 'job_detail'].includes(p.kind)) ||
                !integer(p.page, 1, 10000) || !shape(p, parentKinds.has(p.kind) ? ['kind', 'page', 'id'] : ['kind', 'page']) ||
                (parentKinds.has(p.kind) && !uuid(p.id)))
                invalid();
            break;
        }
        case 'submit':
            validateSubmission(p);
            break;
        case 'status':
            if (!shape(p, ['id']) || !uuid(p.id))
                invalid();
            break;
        case 'openJob':
            if (!shape(p, ['id']) || !uuid(p.id))
                invalid();
            break;
        case 'openConsole':
            if (!(shape(p, ['view']) || shape(p, ['view', 'jobId'])) || (p.view !== 'jobs' && p.view !== 'submit') || ('jobId' in p && (p.view !== 'jobs' || !uuid(p.jobId))))
                invalid();
            break;
        case 'currentSubmission':
        case 'openProject':
        case 'openDashboard':
            if (!shape(p, []))
                invalid();
            break;
        default: invalid();
    }
    return { id: input.id, action: input.action, payload: p };
}
function safeRead(kind, raw) {
    if (listKinds.has(kind)) {
        if (!Array.isArray(raw.items) || raw.items.length > 25 || typeof raw.more !== 'boolean')
            invalid();
        return { items: raw.items.map(item => {
                if (!object(item) || !uuid(item.id) || !text(item.label, 400) || !text(item.state, 64))
                    invalid();
                return { id: item.id, label: item.label, state: item.state };
            }), more: raw.more };
    }
    if (kind === 'stdout' || kind === 'stderr') {
        if (!text(raw.text, 32000) || !text(raw.state, 64))
            invalid();
        return { text: raw.text, state: raw.state, terminal: terminal.has(raw.state) };
    }
    if (!uuid(raw.id) || !text(raw.name, 400) || !text(raw.state, 64))
        invalid();
    // Explicit safe display projection. Never expose credentials, env vars, args, internal runtime ids or arbitrary raw objects.
    return { id: raw.id, name: raw.name, state: raw.state, entrypoint: text(raw.entrypoint, 1024) ? raw.entrypoint : '',
        priority: integer(raw.priority, -1000, 1000) ? raw.priority : null, gpu_count: integer(raw.gpu_count, 0, 4096) ? raw.gpu_count : null,
        compute: text(raw.compute, 20) ? raw.compute : '', submitted_at: text(raw.submitted_at, 64) ? raw.submitted_at : null,
        started_at: text(raw.started_at, 64) ? raw.started_at : null, finished_at: text(raw.finished_at, 64) ? raw.finished_at : null,
        exit_code: integer(raw.exit_code, -255, 65535) ? raw.exit_code : null };
}
class TrainingConsole {
    extensionUri;
    host;
    panel;
    subscriptions = [];
    posting = false;
    activeOperation;
    disposed = false;
    constructor(extensionUri, host) {
        this.extensionUri = extensionUri;
        this.host = host;
    }
    resolveWebviewView(view) {
        this.configure(view.webview, 'sidebar', 'jobs');
        const binding = this.bind(view.webview, true);
        view.onDidDispose(() => binding.dispose(), undefined, this.subscriptions);
        this.subscriptions.push(binding);
    }
    show(view = 'jobs', jobId) {
        if (jobId !== undefined && !uuid(jobId))
            throw new Error('Invalid training job ID');
        if (this.disposed)
            return;
        if (this.panel) {
            this.panel.reveal(vscode.ViewColumn.One);
            void this.panel.webview.postMessage({ type: 'navigate', view, ...(jobId ? { jobId } : {}) });
            return;
        }
        const panel = vscode.window.createWebviewPanel('tenonTrainingConsole', vscode.env.language.startsWith('zh') ? 'Tenon 训练控制台' : 'Tenon Training Console', vscode.ViewColumn.One, { enableScripts: true, retainContextWhenHidden: false, localResourceRoots: [vscode.Uri.joinPath(this.extensionUri, 'media')] });
        this.panel = panel;
        this.configure(panel.webview, 'console', view, jobId);
        const binding = this.bind(panel.webview, false);
        panel.onDidDispose(() => { binding.dispose(); if (this.panel === panel)
            this.panel = undefined; }, undefined, this.subscriptions);
    }
    configure(webview, mode, view, jobId) {
        const media = vscode.Uri.joinPath(this.extensionUri, 'media');
        webview.options = { enableScripts: true, localResourceRoots: [media], enableCommandUris: false };
        const style = webview.asWebviewUri(vscode.Uri.joinPath(media, 'training-console.css'));
        const script = webview.asWebviewUri(vscode.Uri.joinPath(media, 'training-console.js'));
        const nonce = (0, crypto_1.randomBytes)(24).toString('base64url');
        const lang = vscode.env.language.toLowerCase().startsWith('zh') ? 'zh-CN' : 'en';
        webview.html = `<!doctype html><html lang="${lang}"><head><meta charset="UTF-8">
      <meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src ${webview.cspSource}; script-src 'nonce-${nonce}'; img-src ${webview.cspSource}; connect-src 'none'; frame-src 'none'; object-src 'none'; base-uri 'none'; form-action 'none'">
      <meta name="viewport" content="width=device-width,initial-scale=1"><link rel="stylesheet" href="${style}">
      <title>Tenon Training Console</title></head><body data-mode="${mode}" data-view="${view}" data-job="${jobId || ''}">
      <main id="app" aria-live="off"></main><script nonce="${nonce}" src="${script}"></script></body></html>`;
    }
    bind(webview, sidebar) {
        let active = 0, closed = false;
        const statusOps = new Set();
        const allowedJobIds = new Set();
        const allowed = new Set(sidebar ? ['read', 'openConsole', 'openProject', 'openDashboard'] : ['read', 'submit', 'status', 'currentSubmission', 'openConsole', 'openJob', 'openProject', 'openDashboard']);
        const listener = webview.onDidReceiveMessage(async (raw) => {
            let q;
            try {
                q = validateQuery(raw);
                if (!allowed.has(q.action))
                    invalid();
            }
            catch {
                return;
            }
            const send = (payload) => { if (!closed)
                void webview.postMessage({ type: 'response', id: q.id, ...payload }); };
            if (active >= 4) {
                send({ ok: false, error: 'busy' });
                return;
            }
            const p = q.payload;
            // Bound submissions across all views. The browser cannot submit arbitrary broker actions.
            if (q.action === 'submit' && (this.posting || this.activeOperation)) {
                send({ ok: false, error: 'busy' });
                return;
            }
            active++;
            if (q.action === 'submit')
                this.posting = true;
            try {
                let result;
                switch (q.action) {
                    case 'read': {
                        const kind = String(p.kind);
                        if (sidebar && kind !== 'project_jobs')
                            invalid();
                        const data = safeRead(kind, await this.host.read(kind, Number(p.page), p.id));
                        if ((kind === 'jobs' || kind === 'project_jobs') && Array.isArray(data.items)) {
                            for (const item of data.items)
                                if (object(item) && uuid(item.id) && allowedJobIds.size < 5000)
                                    allowedJobIds.add(item.id);
                        }
                        result = data;
                        break;
                    }
                    case 'submit': {
                        const operation = await this.host.submit(validateSubmission(p));
                        if (!uuid(operation.operation_id))
                            invalid();
                        if (statusOps.size >= 128)
                            statusOps.delete(statusOps.values().next().value);
                        statusOps.add(operation.operation_id);
                        this.activeOperation = operation.operation_id;
                        result = { operation_id: operation.operation_id };
                        break;
                    }
                    case 'status': {
                        if (!statusOps.has(String(p.id)) && this.activeOperation !== p.id)
                            invalid();
                        const status = await this.host.status(String(p.id));
                        if (!object(status) || !text(status.state, 64))
                            invalid();
                        if (terminal.has(status.state) && this.activeOperation === p.id)
                            this.activeOperation = undefined;
                        result = { state: status.state, ...(uuid(status.job_id) ? { job_id: status.job_id } : {}) };
                        break;
                    }
                    case 'currentSubmission':
                        result = { operation_id: this.activeOperation || null, posting: this.posting };
                        break;
                    case 'openConsole':
                        this.show(p.view, p.jobId);
                        result = true;
                        break;
                    case 'openJob': {
                        if (!allowedJobIds.has(String(p.id))) {
                            // Deep link: validate through the same project-scoped broker before opening Panel.
                            await this.host.read('job_detail', 1, String(p.id));
                        }
                        result = await this.host.openJob(String(p.id));
                        break;
                    }
                    case 'openProject':
                        result = await this.host.openProject();
                        break;
                    case 'openDashboard':
                        result = await this.host.openDashboard();
                        break;
                }
                send({ ok: true, result });
            }
            catch (error) {
                // Never return remote error strings (may contain secrets or infrastructure internals).
                send({ ok: false, error: error instanceof Error && error.message === 'invalid_request' ? 'invalid_request' : 'unavailable' });
            }
            finally {
                active--;
                if (q.action === 'submit')
                    this.posting = false;
            }
        });
        return { dispose: () => { closed = true; listener.dispose(); } };
    }
    dispose() { this.disposed = true; this.panel?.dispose(); this.subscriptions.splice(0).forEach(d => d.dispose()); }
}
exports.TrainingConsole = TrainingConsole;
