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
const parentKinds = new Set(['versions', 'revisions', 'stdout', 'stderr', 'job_detail', 'log_history']);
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
function safeFailure(error) {
    switch (error instanceof Error ? error.message : '') {
        case 'invalid_request':
        case 'Workspace IPC rejected request: invalid_request': return 'invalid_request';
        case 'busy': return 'busy';
        case 'submission_uncertain': return 'submission_uncertain';
        case 'Workspace IPC rejected request: action_rate_limited':
        case 'Workspace IPC rejected request: training_read_rate_limited': return 'rate_limited';
        case 'Workspace IPC rejected request: workspace_session_stale': return 'session_stale';
        default: return 'unavailable';
    }
}
function validateSubmission(raw) {
    if (!object(raw) || !shape(raw, ['experiment_id', 'name', 'priority', 'config']) ||
        !uuid(raw.experiment_id) || !text(raw.name, 400) || !raw.name.trim() ||
        !integer(raw.priority, 0, 100) || !object(raw.config))
        invalid();
    const cfg = raw.config;
    if (!shape(cfg, ['env_preset_version_id', 'dataset_version_ids', 'entrypoint', 'args', 'gpu_request', 'max_runtime_seconds', ...('node_constraint' in cfg ? ['node_constraint'] : [])]) ||
        !uuid(cfg.env_preset_version_id) || !Array.isArray(cfg.dataset_version_ids) || cfg.dataset_version_ids.length > 64 ||
        !cfg.dataset_version_ids.every(uuid) || new Set(cfg.dataset_version_ids).size !== cfg.dataset_version_ids.length ||
        !text(cfg.entrypoint, 500) || !cfg.entrypoint.trim() || /[\r\n\0]/.test(cfg.entrypoint) ||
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
        if (!shape(gpu, ['kind', 'count', 'min_memory_gb', 'vendor', ...('model' in gpu ? ['model'] : [])]) ||
            !text(gpu.vendor, 32) || !gpu.vendor.trim() || gpu.vendor === 'cpu' ||
            ('model' in gpu && (!text(gpu.model, 256) || !gpu.model.trim())) || !integer(gpu.count, 1, 4096) || !integer(gpu.min_memory_gb, 0, 4096))
            invalid();
    }
    else
        invalid();
    const nodes = cfg.node_constraint;
    if ('node_constraint' in cfg) {
        if (!object(nodes) || !Object.keys(nodes).length ||
            Object.keys(nodes).some(k => !['node_uuids', 'gpu_counts', 'compute'].includes(k)))
            invalid();
        const ids = nodes.node_uuids, counts = nodes.gpu_counts, compute = nodes.compute;
        if ('node_uuids' in nodes && (!Array.isArray(ids) || !ids.length || ids.length > 8 ||
            !ids.every(uuid) || new Set(ids).size !== ids.length))
            invalid();
        if (Array.isArray(ids) && ids.length > 1) {
            if (gpu.kind !== 'gpu' || !object(counts) || !shape(counts, ids) ||
                !ids.every(id => integer(counts[id], 1, 500)) ||
                ids.reduce((total, id) => total + Number(counts[id]), 0) > 500 || counts[ids[0]] !== gpu.count)
                invalid();
        }
        else if ('gpu_counts' in nodes || (Array.isArray(ids) && Number(gpu.count) > 500))
            invalid();
        if ('compute' in nodes) {
            if (!object(compute) || Object.keys(compute).some(k => !['cpu_cores', 'memory_gib', 'cpu_model', 'cpu_architecture'].includes(k)))
                invalid();
            const numeric = 'cpu_cores' in compute || 'memory_gib' in compute;
            if ((numeric && (!integer(compute.cpu_cores, 1, 65536) || !integer(compute.memory_gib, 1, 1048576))) ||
                ('cpu_model' in compute && !text(compute.cpu_model, 256)) ||
                ('cpu_architecture' in compute && !text(compute.cpu_architecture, 64)) ||
                (!numeric && !compute.cpu_model && !compute.cpu_architecture))
                invalid();
        }
    }
    return { experiment_id: raw.experiment_id, name: raw.name.trim(), priority: raw.priority,
        config: { env_preset_version_id: cfg.env_preset_version_id, dataset_version_ids: [...cfg.dataset_version_ids],
            entrypoint: cfg.entrypoint.trim(), args: [...cfg.args],
            gpu_request: { ...gpu }, ...(nodes ? { node_constraint: nodes } : {}), max_runtime_seconds: cfg.max_runtime_seconds } };
}
function validateQuery(input) {
    if (!object(input) || !shape(input, ['id', 'action', 'payload']) || !integer(input.id, 1, Number.MAX_SAFE_INTEGER) ||
        !text(input.action, 32) || !object(input.payload))
        invalid();
    const p = input.payload;
    switch (input.action) {
        case 'read': {
            if (!text(p.kind, 24) || (!listKinds.has(p.kind) && !['capacity', 'stdout', 'stderr', 'job_detail', 'log_history'].includes(p.kind)) ||
                !integer(p.page, 1, 10000) || !shape(p, p.kind === 'log_history' ? ['kind', 'page', 'id', 'after_seq', 'offset'] : parentKinds.has(p.kind) ? ['kind', 'page', 'id'] : ['kind', 'page']) ||
                (parentKinds.has(p.kind) && !uuid(p.id)) || (p.kind === 'log_history' && (!integer(p.after_seq, -2, 2147483647) || !integer(p.offset, 0, 2097152))))
                invalid();
            break;
        }
        case 'subscribe':
        case 'unsubscribe':
            if (!(p.kind === 'project' && shape(p, ['kind']) || p.kind === 'logs' && shape(p, ['kind', 'id']) && uuid(p.id)))
                invalid();
            break;
        case 'submit':
            validateSubmission(p);
            break;
        case 'status':
            if (!shape(p, ['id']) || !uuid(p.id))
                invalid();
            break;
        case 'openJob':
        case 'copyCommand':
            if (!shape(p, ['id']) || !uuid(p.id))
                invalid();
            break;
        case 'openConsole':
            if (!(shape(p, ['view']) || shape(p, ['view', 'jobId'])) || (p.view !== 'jobs' && p.view !== 'submit') || ('jobId' in p && (p.view !== 'jobs' || !uuid(p.jobId))))
                invalid();
            break;
        case 'currentSubmission':
        case 'resumeSubmission':
        case 'openProject':
            if (!shape(p, []))
                invalid();
            break;
        default: invalid();
    }
    return { id: input.id, action: input.action, payload: p };
}
function safeRead(kind, raw) {
    if (kind === 'capacity') {
        if (!Array.isArray(raw.by_node))
            invalid();
        return { by_node: raw.by_node.map(node => {
                if (!object(node) || !uuid(node.node_uuid) || !text(node.node_name, 512) || !text(node.cpu_model, 256) ||
                    !integer(node.free_cpu_count, 0, Number.MAX_SAFE_INTEGER) ||
                    !integer(node.free_memory_bytes, 0, Number.MAX_SAFE_INTEGER) || !Array.isArray(node.devices))
                    invalid();
                if ('cpu_architecture' in node && !text(node.cpu_architecture, 64))
                    invalid();
                return { node_uuid: node.node_uuid, node_name: node.node_name, cpu_model: node.cpu_model,
                    cpu_architecture: node.cpu_architecture || '',
                    cpu_count: integer(node.cpu_count, 0, Number.MAX_SAFE_INTEGER) ? node.cpu_count : 0,
                    memory_bytes: integer(node.memory_bytes, 0, Number.MAX_SAFE_INTEGER) ? node.memory_bytes : 0,
                    free_cpu_count: node.free_cpu_count, free_memory_bytes: node.free_memory_bytes,
                    devices: node.devices.map((d) => {
                        if (!object(d) || !text(d.vendor, 32) || !text(d.model, 256) || typeof d.busy !== 'boolean' ||
                            typeof d.memory_gb !== 'number' || !Number.isFinite(d.memory_gb))
                            invalid();
                        return { vendor: d.vendor, model: d.model, busy: d.busy, memory_gb: d.memory_gb };
                    }) };
            }) };
    }
    if (listKinds.has(kind)) {
        if (!Array.isArray(raw.items) || raw.items.length > 25 || typeof raw.more !== 'boolean')
            invalid();
        const project = raw.project;
        const jobList = kind === 'jobs' || kind === 'project_jobs';
        // Older panels can omit the display-only project label. Never accept an
        // arbitrary shape or let it alter the authoritative read scope.
        if (jobList && project !== undefined &&
            (!object(project) || !shape(project, ['id', 'name']) || !uuid(project.id) || !text(project.name, 200)))
            invalid();
        return { items: raw.items.map(item => {
                if (!object(item) || !uuid(item.id) || !text(item.label, 400) || !text(item.state, 64))
                    invalid();
                return { id: item.id, label: item.label, state: item.state,
                    ...(kind === 'versions' && text(item.environment_kind, 64) ? { environment_kind: item.environment_kind } : {}) };
            }), more: raw.more, ...(jobList && object(project) ? { project: { id: project.id, name: project.name } } : {}) };
    }
    if (kind === 'log_history') {
        if (!text(raw.state, 64) || typeof raw.more !== 'boolean' ||
            (raw.chunk !== null && (!object(raw.chunk) || !integer(raw.chunk.seq, 0, 2147483647) ||
                !integer(raw.chunk.offset, 0, 2097152) || !integer(raw.chunk.next_offset, 0, 2097152) || !text(raw.chunk.text, 32000) ||
                !['stdout', 'stderr'].includes(String(raw.chunk.stream)) || typeof raw.chunk.done !== 'boolean')))
            invalid();
        const chunk = raw.chunk;
        return { state: raw.state, more: raw.more, chunk: object(chunk) ? { seq: chunk.seq, offset: chunk.offset, next_offset: chunk.next_offset, text: chunk.text, done: chunk.done } : null };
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
        priority_key: ['normal', 'high', 'urgent'].includes(String(raw.priority_key)) ? raw.priority_key : null,
        gpu_models: Array.isArray(raw.gpu_models) ? raw.gpu_models.slice(0, 4096).filter(d => object(d) && text(d.model, 256) && integer(d.count, 1, 4096)).map(d => ({ model: d.model, count: d.count })) : [],
        gpu_request_model: text(raw.gpu_request_model, 256) ? raw.gpu_request_model : '',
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
    readRequests = new Map();
    readQueue = [];
    reading = 0;
    readWaiters = 0;
    read(kind, page, id, afterSeq, offset) {
        if (this.disposed || this.readWaiters >= 32)
            return Promise.reject(new Error('busy'));
        const key = JSON.stringify([kind, page, id || null, afterSeq, offset]);
        let request = this.readRequests.get(key);
        if (!request) {
            if (this.readQueue.length >= 8)
                return Promise.reject(new Error('busy'));
            const work = { key, kind, page, id, afterSeq, offset, resolve: () => { }, reject: () => { } };
            request = new Promise((resolve, reject) => { work.resolve = resolve; work.reject = reject; });
            this.readRequests.set(key, request);
            work.timer = setTimeout(() => {
                const index = this.readQueue.indexOf(work);
                if (index < 0)
                    return;
                this.readQueue.splice(index, 1);
                this.readRequests.delete(key);
                work.reject(new Error('busy'));
            }, 8000);
            this.readQueue.push(work);
            this.drainReads();
        }
        this.readWaiters++;
        return request.finally(() => { this.readWaiters--; });
    }
    drainReads() {
        while (!this.disposed && this.reading < 4 && this.readQueue.length) {
            const work = this.readQueue.shift();
            clearTimeout(work.timer);
            this.reading++;
            void Promise.resolve().then(() => this.host.read(work.kind, work.page, work.id, work.afterSeq, work.offset))
                .then(data => safeRead(work.kind, data)).then(work.resolve, work.reject)
                .finally(() => { this.readRequests.delete(work.key); this.reading--; this.drainReads(); });
        }
    }
    constructor(extensionUri, host) {
        this.extensionUri = extensionUri;
        this.host = host;
    }
    resolveWebviewView(view) {
        this.configure(view.webview, 'sidebar', 'jobs');
        const binding = this.bind(view.webview, true);
        this.subscriptions.push(binding);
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
        const panel = vscode.window.createWebviewPanel('tenonTrainingConsole', vscode.env.language.startsWith('zh') ? '训练控制台' : 'Training Console', vscode.ViewColumn.One, { enableScripts: true, retainContextWhenHidden: false, localResourceRoots: [vscode.Uri.joinPath(this.extensionUri, 'media')] });
        this.panel = panel;
        this.configure(panel.webview, 'console', view, jobId);
        const binding = this.bind(panel.webview, false);
        this.subscriptions.push(binding);
        panel.onDidDispose(() => { binding.dispose(); if (this.panel === panel)
            this.panel = undefined; }, undefined, this.subscriptions);
    }
    configure(webview, mode, view, jobId) {
        const media = vscode.Uri.joinPath(this.extensionUri, 'media');
        webview.options = { enableScripts: true, localResourceRoots: [media], enableCommandUris: false };
        const style = webview.asWebviewUri(vscode.Uri.joinPath(media, 'training-console.css'));
        const script = webview.asWebviewUri(vscode.Uri.joinPath(media, 'training-console.js'));
        const asset = (...parts) => webview.asWebviewUri(vscode.Uri.joinPath(media, ...parts));
        const xtermStyle = asset('vendor', 'xterm-5.5.0.css'), terminalStyle = asset('training-log-terminal.css');
        const xtermScript = asset('vendor', 'xterm-5.5.0.js'), fitScript = asset('vendor', 'xterm-addon-fit-0.10.0.js'), terminalScript = asset('training-log-terminal.js');
        const nonce = (0, crypto_1.randomBytes)(24).toString('base64url');
        const lang = vscode.env.language.toLowerCase().startsWith('zh') ? 'zh-CN' : 'en';
        webview.html = `<!doctype html><html lang="${lang}"><head><meta charset="UTF-8">
      <meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src ${webview.cspSource} 'nonce-${nonce}'; script-src 'nonce-${nonce}'; img-src ${webview.cspSource}; connect-src 'none'; frame-src 'none'; object-src 'none'; base-uri 'none'; form-action 'none'">
      <meta name="viewport" content="width=device-width,initial-scale=1"><link rel="stylesheet" href="${style}"><link rel="stylesheet" href="${xtermStyle}"><link rel="stylesheet" href="${terminalStyle}">
      <title>${lang === 'zh-CN' ? '训练控制台' : 'Training Console'}</title></head><body data-mode="${mode}" data-view="${view}" data-job="${jobId || ''}">
      <main id="app" aria-live="off"></main><script nonce="${nonce}" src="${xtermScript}"></script><script nonce="${nonce}" src="${fitScript}"></script><script nonce="${nonce}" src="${terminalScript}"></script><script nonce="${nonce}" src="${script}"></script></body></html>`;
    }
    bind(webview, sidebar) {
        let active = 0, closed = false;
        const streams = new Map();
        const statusOps = new Set();
        const allowedJobIds = new Set();
        const allowed = new Set(sidebar ? ['subscribe', 'unsubscribe', 'read', 'openConsole', 'openProject'] : ['read', 'submit', 'resumeSubmission', 'status', 'currentSubmission', 'openConsole', 'openJob', 'copyCommand', 'openProject', 'subscribe', 'unsubscribe']);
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
            const p = q.payload;
            if (q.action === 'subscribe' || q.action === 'unsubscribe') {
                const kind = p.kind;
                if (sidebar && kind !== 'project') {
                    send({ ok: false, error: 'invalid_request' });
                    return;
                }
                streams.get(kind)?.abort();
                streams.delete(kind);
                if (q.action === 'subscribe') {
                    const controller = new AbortController();
                    streams.set(kind, controller);
                    void Promise.resolve().then(() => this.host.stream(kind, p.id, controller.signal, message => {
                        if (!closed && !controller.signal.aborted && streams.get(kind) === controller)
                            void webview.postMessage({ type: 'trainingStream', kind, jobId: p.id, message });
                    })).catch(() => { if (!closed && !controller.signal.aborted)
                        void webview.postMessage({ type: 'trainingStream', kind, jobId: p.id, message: { status: 'denied' } }); });
                }
                send({ ok: true, result: true });
                return;
            }
            if (q.action === 'read') {
                try {
                    const kind = String(p.kind);
                    if (sidebar && kind !== 'project_jobs')
                        invalid();
                    const data = await this.read(kind, Number(p.page), p.id, p.after_seq, p.offset);
                    if ((kind === 'jobs' || kind === 'project_jobs') && Array.isArray(data.items)) {
                        for (const item of data.items)
                            if (object(item) && uuid(item.id) && allowedJobIds.size < 5000)
                                allowedJobIds.add(item.id);
                    }
                    send({ ok: true, result: data });
                }
                catch (error) {
                    send({ ok: false, error: safeFailure(error) });
                }
                return;
            }
            if (active >= 4) {
                send({ ok: false, error: 'busy' });
                return;
            }
            // Bound submissions across all views. The browser cannot submit arbitrary broker actions.
            const submitting = q.action === 'submit' || q.action === 'resumeSubmission';
            if (submitting && this.posting) {
                send({ ok: false, error: 'busy' });
                return;
            }
            active++;
            if (submitting)
                this.posting = true;
            try {
                let result;
                switch (q.action) {
                    case 'submit':
                    case 'resumeSubmission': {
                        if (q.action === 'submit' && (this.activeOperation || this.host.acceptedOperation()))
                            throw new Error('busy');
                        if (q.action === 'submit' && this.host.hasPendingSubmission())
                            throw new Error('submission_uncertain');
                        const operation = q.action === 'submit' ? await this.host.submit(validateSubmission(p)) : await this.host.resumeSubmission();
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
                        if (!statusOps.has(String(p.id)) && this.activeOperation !== p.id && this.host.acceptedOperation() !== p.id)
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
                        result = { operation_id: this.activeOperation || this.host.acceptedOperation() || null, posting: this.posting, pending: this.host.hasPendingSubmission() };
                        break;
                    case 'openConsole':
                        this.show(p.view, p.jobId);
                        result = true;
                        break;
                    case 'openJob': {
                        if (!allowedJobIds.has(String(p.id))) {
                            // Deep link: validate through the same project-scoped broker before opening Panel.
                            await this.read('job_detail', 1, String(p.id));
                        }
                        result = await this.host.openJob(String(p.id));
                        break;
                    }
                    case 'copyCommand': {
                        const data = await this.read('job_detail', 1, String(p.id));
                        if (data.id !== p.id || !text(data.entrypoint, 1024) || !data.entrypoint)
                            invalid();
                        if (!closed)
                            await vscode.env.clipboard.writeText(String(data.entrypoint));
                        result = true;
                        break;
                    }
                    case 'openProject':
                        result = await this.host.openProject();
                        break;
                }
                send({ ok: true, result });
            }
            catch (error) {
                // Never return remote error strings (may contain secrets or infrastructure internals).
                send({ ok: false, error: safeFailure(error) });
            }
            finally {
                active--;
                if (submitting)
                    this.posting = false;
            }
        });
        return { dispose: () => { closed = true; streams.forEach(controller => controller.abort()); streams.clear(); listener.dispose(); } };
    }
    dispose() {
        this.disposed = true;
        for (const work of this.readQueue.splice(0)) {
            clearTimeout(work.timer);
            this.readRequests.delete(work.key);
            work.reject(new Error('busy'));
        }
        this.panel?.dispose();
        this.subscriptions.splice(0).forEach(d => d.dispose());
    }
}
exports.TrainingConsole = TrainingConsole;
