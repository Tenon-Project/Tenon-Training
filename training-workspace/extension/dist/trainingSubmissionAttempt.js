"use strict";
Object.defineProperty(exports, "__esModule", { value: true });
exports.TrainingSubmissionAttempt = void 0;
class TrainingSubmissionAttempt {
    load;
    persist;
    send;
    busy = false;
    constructor(load, persist, send) {
        this.load = load;
        this.persist = persist;
        this.send = send;
    }
    current() {
        const record = this.load();
        if (record === undefined)
            return undefined;
        if (!record || (record.state === 'pending' && record.payload === undefined)
            || (record.state === 'accepted' && (!record.result || typeof record.result.operation_id !== 'string' || !record.result.operation_id))
            || (record.state !== 'pending' && record.state !== 'accepted'))
            throw new Error('submission_uncertain');
        return record;
    }
    hasPending() { return this.current()?.state === 'pending'; }
    acceptedOperation() {
        const record = this.current();
        return record?.state === 'accepted' ? record.result : undefined;
    }
    async begin(prepare) {
        if (this.busy || this.acceptedOperation())
            throw new Error('busy');
        if (this.hasPending())
            throw new Error('submission_uncertain');
        this.busy = true;
        try {
            // The payload includes the exact snapshot, commit and submission UUID.
            // Never re-run preparation when delivery is uncertain.
            const payload = structuredClone(await prepare());
            await this.persist({ state: 'pending', payload });
            return await this.deliver(payload);
        }
        finally {
            this.busy = false;
        }
    }
    async resume() {
        if (this.busy)
            throw new Error('busy');
        const record = this.current();
        if (!record)
            throw new Error('invalid_request');
        if (record.state === 'accepted')
            return record.result;
        this.busy = true;
        try {
            return await this.deliver(structuredClone(record.payload));
        }
        finally {
            this.busy = false;
        }
    }
    async finish(operationId) {
        // Only an independently queried terminal operation may retire the record.
        if (this.busy)
            throw new Error('busy');
        this.busy = true;
        try {
            if (this.acceptedOperation()?.operation_id === operationId)
                await this.persist(undefined);
        }
        finally {
            this.busy = false;
        }
    }
    async deliver(payload) {
        // Lost response does not prove that the server failed to create its operation.
        // Replace pending payload only after receiving its canonical operation ID.
        const result = await this.send(payload);
        await this.persist({ state: 'accepted', result });
        return result;
    }
}
exports.TrainingSubmissionAttempt = TrainingSubmissionAttempt;
