/** One durable submission intent, persisted before its first remote side effect. */
export type SubmissionRecord<Payload, Result> =
  | {state: 'pending'; payload: Payload}
  | {state: 'accepted'; result: Result};

export class TrainingSubmissionAttempt<Payload, Result extends {operation_id: string}> {
  private busy = false;

  constructor(
    private readonly load: () => SubmissionRecord<Payload, Result> | undefined,
    private readonly persist: (record: SubmissionRecord<Payload, Result> | undefined) => PromiseLike<void>,
    private readonly send: (payload: Payload) => Promise<Result>,
  ) {}

  private current(): SubmissionRecord<Payload, Result> | undefined {
    const record = this.load();
    if (record === undefined) return undefined;
    if (!record || (record.state === 'pending' && record.payload === undefined)
        || (record.state === 'accepted' && (!record.result || typeof record.result.operation_id !== 'string' || !record.result.operation_id))
        || (record.state !== 'pending' && record.state !== 'accepted')) throw new Error('submission_uncertain');
    return record;
  }

  hasPending(): boolean { return this.current()?.state === 'pending'; }
  acceptedOperation(): Result | undefined {
    const record = this.current();
    return record?.state === 'accepted' ? record.result : undefined;
  }

  async begin(prepare: () => Promise<Payload>): Promise<Result> {
    if (this.busy || this.acceptedOperation()) throw new Error('busy');
    if (this.hasPending()) throw new Error('submission_uncertain');
    this.busy = true;
    try {
      // The payload includes the exact snapshot, commit and submission UUID.
      // Never re-run preparation when delivery is uncertain.
      const payload = structuredClone(await prepare());
      await this.persist({state: 'pending', payload});
      return await this.deliver(payload);
    } finally { this.busy = false; }
  }

  async resume(): Promise<Result> {
    if (this.busy) throw new Error('busy');
    const record = this.current();
    if (!record) throw new Error('invalid_request');
    if (record.state === 'accepted') return record.result;
    this.busy = true;
    try { return await this.deliver(structuredClone(record.payload)); }
    finally { this.busy = false; }
  }

  async finish(operationId: string): Promise<void> {
    // Only an independently queried terminal operation may retire the record.
    if (this.busy) throw new Error('busy');
    this.busy = true;
    try {
      if (this.acceptedOperation()?.operation_id === operationId) await this.persist(undefined);
    } finally { this.busy = false; }
  }

  private async deliver(payload: Payload): Promise<Result> {
    // Lost response does not prove that the server failed to create its operation.
    // Replace pending payload only after receiving its canonical operation ID.
    const result = await this.send(payload);
    await this.persist({state: 'accepted', result});
    return result;
  }
}
