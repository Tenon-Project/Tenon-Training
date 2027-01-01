const TRAINING_PLUGIN_PREFIX = '/api/plugins/training-core'

type QueryValue = string | number | boolean | null | undefined

function normalizeUuidText(value: string | number): string {
  const raw = String(value)
  // 动态插件路由的 <uuid:…> 转换器只接受标准 UUID 文本；历史声明数据
  // 仍可能以无连字符的 32 位形式返回。仅在路径段中规范化 UUID，保留其他
  // slug、名称与查询值的原始语义。
  return /^[0-9a-fA-F]{32}$/.test(raw)
    ? `${raw.slice(0, 8)}-${raw.slice(8, 12)}-${raw.slice(12, 16)}-${raw.slice(16, 20)}-${raw.slice(20)}`
    : raw
}

function segment(value: string | number): string {
  const normalized = normalizeUuidText(value)
  return encodeURIComponent(normalized)
}

function queryString(params?: Record<string, QueryValue>): string {
  const search = new URLSearchParams()
  for (const [key, value] of Object.entries(params || {})) {
    if (value === null || value === undefined || value === '') continue
    const raw = String(value)
    // 与路径相同，UUID 查询参数必须满足动态 API 的标准 UUID 解析；仅处理
    // 明确的 id / ids 参数，避免改变名称、标签或摘要筛选的语义。
    const normalized = /(^|_)ids?$/.test(key)
      ? raw.split(',').map(item => normalizeUuidText(item.trim())).join(',')
      : raw
    search.set(key, normalized)
  }
  const text = search.toString()
  return text ? `?${text}` : ''
}

function path(...parts: Array<string | number>): string {
  return `${TRAINING_PLUGIN_PREFIX}/${parts.map(segment).join('/')}`
}

export const trainingEndpoints = {
  projects: {
    list: (): string => path('projects'),
    listTelemetryStreamTicket: (): string => path('projects', 'telemetry-stream-ticket'),
    create: (): string => path('projects', 'create'),
    detail: (projectId: string): string => path('projects', projectId),
    telemetryStreamTicket: (projectId: string): string =>
      path('projects', projectId, 'telemetry-stream-ticket'),
    update: (projectId: string): string => path('projects', projectId, 'update'),
    delete: (projectId: string): string => path('projects', projectId, 'delete'),
    deletePreview: (projectId: string): string => path('projects', projectId, 'delete-preview'),
    deleteStatus: (projectId: string, approvalId: string): string =>
      path('projects', projectId, 'delete-status') + queryString({approval_id: approvalId}),
    experiments: (projectId: string, params?: Record<string, QueryValue>): string => `${path('projects', projectId, 'experiments')}${queryString(params)}`,
    createExperiment: (projectId: string): string => path('projects', projectId, 'experiments', 'create'),
    datasets: (projectId: string, params?: Record<string, QueryValue>): string =>
      `${path('projects', projectId, 'datasets')}${queryString(params)}`,
    reserveDataset: (projectId: string): string => path('projects', projectId, 'datasets', 'reserve'),
    abandonDataset: (projectId: string, datasetId: string): string =>
      path('projects', projectId, 'datasets', datasetId, 'abandon'),
    datasetVersions: (projectId: string, datasetId: string, params?: Record<string, QueryValue>): string =>
      `${path('projects', projectId, 'datasets', datasetId, 'versions')}${queryString(params)}`,
    envPresets: (projectId: string, params?: Record<string, QueryValue>): string =>
      `${path('projects', projectId, 'env-presets')}${queryString(params)}`,
    envPresetVersions: (projectId: string, presetId: string): string => path('projects', projectId, 'env-presets', presetId, 'versions'),
    poolPreview: (projectId: string): string => path('projects', projectId, 'pool', 'preview'),
    poolUpdate: (projectId: string): string => path('projects', projectId, 'pool', 'update'),
    transferBudgetSource: (projectId: string): string => path('projects', projectId, 'budget-source', 'transfer'),
    resourcePoolOptions: (projectId: string): string => path('projects', projectId, 'resource-pool-options'),
    resourcePool: (projectId: string): string => path('projects', projectId, 'resource-pool'),
    resourceSettings: (projectId: string): string => path('projects', projectId, 'resource-settings'),
  budgetPrecheck: (projectId: string): string => path('projects', projectId, 'pools', 'budget-precheck'),
    secrets: (projectId: string): string => path('projects', projectId, 'secrets'),
    createSecret: (projectId: string): string => path('projects', projectId, 'secrets', 'create'),
    deleteSecret: (projectId: string, secretId: string): string => path('projects', projectId, 'secrets', secretId, 'delete'),
    notificationPreferences: (projectId: string): string => path('projects', projectId, 'notifications', 'preferences'),
    webhooks: (projectId: string): string => path('projects', projectId, 'notifications', 'webhooks'),
    createWebhook: (projectId: string): string => path('projects', projectId, 'notifications', 'webhooks', 'create'),
    updateWebhook: (projectId: string, webhookId: string): string => path('projects', projectId, 'notifications', 'webhooks', webhookId, 'update'),
    deleteWebhook: (projectId: string, webhookId: string): string => path('projects', projectId, 'notifications', 'webhooks', webhookId, 'delete'),
    members: (projectId: string): string => path('projects', projectId, 'members'),
    memberCandidates: (projectId: string, params?: Record<string, QueryValue>): string => `${path('projects', projectId, 'members', 'candidates')}${queryString(params)}`,
    addMember: (projectId: string): string => path('projects', projectId, 'members', 'add'),
    updateMemberRole: (projectId: string, userId: string | number): string => path('projects', projectId, 'members', userId, 'update-role'),
    removeMember: (projectId: string, userId: string | number): string => path('projects', projectId, 'members', userId, 'remove'),
  },
  experiments: {
    detail: (experimentId: string): string => path('experiments', experimentId),
    telemetryStreamTicket: (experimentId: string): string =>
      path('experiments', experimentId, 'telemetry-stream-ticket'),
    analysis: (experimentId: string): string => path('experiments', experimentId, 'analysis'),
    delete: (experimentId: string): string => path('experiments', experimentId, 'delete'),
    submitJob: (experimentId: string): string => path('experiments', experimentId, 'jobs', 'submit'),
  },
  code: {
    snapshots: (projectId: string): string => path('projects', projectId, 'code-snapshots'),
    prepareUpload: (projectId: string): string => path('projects', projectId, 'code-uploads', 'prepare'),
    completeUpload: (projectId: string, uploadId: string): string => path('projects', projectId, 'code-uploads', uploadId, 'complete'),
    managedOperations: (projectId: string, page = 1): string => `${path('projects', projectId, 'code-repository-operations')}${queryString({ page })}`,
    managedOperation: (projectId: string, operationId: string): string => path('projects', projectId, 'code-repository-operations', operationId),
    managedRetry: (projectId: string, operationId: string): string => path('projects', projectId, 'code-repository-operations', operationId, 'retry'),
    repositories: (projectId?: string): string => `${path('code-repositories')}${queryString({ project_id: projectId })}`,
    branches: (repositoryId: string, projectId: string, params?: Record<string, QueryValue>): string =>
      `${path('code-repositories', repositoryId, 'branches')}${queryString({ project_id: projectId, ...params })}`,
    commits: (repositoryId: string, projectId: string, params?: Record<string, QueryValue>): string =>
      `${path('code-repositories', repositoryId, 'commits')}${queryString({ project_id: projectId, ...params })}`,
    tree: (repositoryId: string, projectId: string, params?: Record<string, QueryValue>): string =>
      `${path('code-repositories', repositoryId, 'tree')}${queryString({ project_id: projectId, ...params })}`,
    file: (repositoryId: string, projectId: string, params?: Record<string, QueryValue>): string =>
      `${path('code-repositories', repositoryId, 'file')}${queryString({ project_id: projectId, ...params })}`,
    commitFile: (repositoryId: string): string => path('code-repositories', repositoryId, 'file', 'commit'),
    commitFiles: (repositoryId: string): string => path('code-repositories', repositoryId, 'files', 'commit'),
    commitHistory: (repositoryId: string, projectId: string, params?: Record<string, QueryValue>): string =>
      `${path('code-repositories', repositoryId, 'commit-history')}${queryString({ project_id: projectId, ...params })}`,
    resolveRef: (repositoryId: string, projectId: string, ref: string): string =>
      `${path('code-repositories', repositoryId, 'refs')}${queryString({ project_id: projectId, ref })}`,
    gitTokens: (): string => path('git-credentials', 'tokens'),
    createGitToken: (): string => path('git-credentials', 'tokens', 'create'),
    revokeGitToken: (tokenId: string): string => path('git-credentials', 'tokens', tokenId, 'revoke'),
    gitSshKeys: (): string => path('git-credentials', 'ssh-keys'),
    createGitSshKey: (): string => path('git-credentials', 'ssh-keys', 'create'),
    syncGitSshKey: (keyId: string): string => path('git-credentials', 'ssh-keys', keyId, 'sync'),
    deleteGitSshKey: (keyId: string): string => path('git-credentials', 'ssh-keys', keyId, 'delete'),
  },
  jobs: {
    list: (params?: Record<string, QueryValue>): string => `${path('jobs')}${queryString(params)}`,
    submitterEmailSearch: (experimentId: string): string => path('experiments', experimentId, 'jobs', 'submitter-email-search'),
    detail: (jobId: string): string => path('jobs', jobId),
    timeline: (jobId: string, params?: { view?: 'events' | 'timeline'; limit?: number; page?: number }): string => path('jobs', jobId, 'timeline') + queryString(params),
    metrics: (jobId: string): string => path('jobs', jobId, 'metrics'),
    resourceSeries: (jobId: string, params?: Record<string, QueryValue>): string =>
      path('jobs', jobId, 'resource-series') + queryString(params),
    logs: (jobId: string, stream?: 'stdout' | 'stderr' | 'all', params?: { limit?: number; max_bytes?: number; before_seq?: number; after_seq?: number; exec_handle_id?: string }): string =>
      path('jobs', jobId, 'logs') + queryString({ stream, ...params }),
    searchLogs: (jobId: string, params: { keyword: string; stream?: string; exec_handle_id?: string; limit: number; cursor?: string; direction?: 'tail' | 'older' | 'newer' }): string =>
      path('jobs', jobId, 'logs') + queryString(params),
    logSearchCreate: (jobId: string): string => path('jobs', jobId, 'logs', 'searches'),
    logSearchEvents: (jobId: string, searchId: string): string => path('jobs', jobId, 'logs', 'searches') + '/' + encodeURIComponent(searchId) + '/events',
    logSearchCancel: (jobId: string, searchId: string): string => path('jobs', jobId, 'logs', 'searches') + '/' + encodeURIComponent(searchId),
    logContext: (jobId: string, params: { exec_handle_id: string; stream: string; byte_start: string; refresh_index: number; before: number; after: number }): string =>
      path('jobs', jobId, 'logs', 'context') + queryString(params),
    exportLogs: (jobId: string, stream: 'stdout' | 'stderr' | 'all' = 'all'): string =>
      path('jobs', jobId, 'logs', 'export') + queryString({ stream }),
    logStreamTicket: (jobId: string): string => path('jobs', jobId, 'log-stream-ticket'),
    telemetryStreamTicket: (jobId: string): string => path('jobs', jobId, 'telemetry-stream-ticket'),
    resolveDiagnosis: (jobId: string, code: string): string => path('jobs', jobId, 'diagnostics', code, 'resolve'),
    replayCleanupDiagnosis: (jobId: string, code: string): string => path('jobs', jobId, 'diagnostics', code, 'cleanup-replay'),
    artifacts: (jobId: string): string => path('jobs', jobId, 'artifacts'),
    retryArtifactCollection: (jobId: string): string => path('jobs', jobId, 'artifacts', 'retry'),
    discardArtifactCollection: (jobId: string): string => path('jobs', jobId, 'artifacts', 'discard'),
    checkpoints: (jobId: string): string => path('jobs', jobId, 'checkpoints'),
    modelVersions: (jobId: string): string => path('jobs', jobId, 'model-versions'),
    cancel: (jobId: string): string => path('jobs', jobId, 'cancel'),
    archive: (jobId: string): string => path('jobs', jobId, 'archive'),
    delete: (jobId: string): string => path('jobs', jobId, 'delete'),
    retry: (jobId: string): string => path('jobs', jobId, 'retry'),
    clone: (jobId: string): string => path('jobs', jobId, 'clone'),
  },
  artifacts: {
    delete: (artifactId: string): string => path('artifacts', artifactId, 'delete'),
    downloadUrl: (artifactId: string): string => path('artifacts', artifactId, 'download-url'),
    guardedDownload: (artifactId: string): string => path('artifacts', artifactId, 'download'),
  },
  checkpoints: {
    mark: (checkpointId: string, kind: 'latest' | 'best'): string => path('checkpoints', checkpointId, `mark-${kind}`),
  },
  datasets: {
    availability: (projectId: string, params: Record<string, QueryValue>): string =>
      `${path('projects', projectId, 'datasets', 'availability')}${queryString(params)}`,
    detail: (datasetId: string): string => path('datasets', datasetId),
    delete: (datasetId: string): string => path('datasets', datasetId, 'delete'),
    deleteVersion: (datasetId: string, versionId: string): string => path('datasets', datasetId, 'versions', versionId, 'delete'),
    prepareUpload: (projectId: string, datasetId: string): string => path('projects', projectId, 'datasets', datasetId, 'versions', 'prepare-upload'),
    commitUpload: (projectId: string, datasetId: string): string => path('projects', projectId, 'datasets', datasetId, 'versions', 'commit-upload'),
    sftpStatus: (projectId: string): string => path('projects', projectId, 'datasets', 'sftp-status'),
    sftpCommit: (projectId: string, datasetId: string): string => path('projects', projectId, 'datasets', datasetId, 'versions', 'sftp-commit'),
    gitPushStatus: (projectId: string, datasetId: string, version: string): string =>
      `${path('projects', projectId, 'datasets', datasetId, 'versions', 'git-push-status')}${queryString({ version })}`,
    prepareDirectoryUpload: (projectId: string, datasetId: string): string => path('projects', projectId, 'datasets', datasetId, 'versions', 'prepare-directory-upload'),
    completeDirectoryUpload: (projectId: string, datasetId: string): string => path('projects', projectId, 'datasets', datasetId, 'versions', 'complete-directory-upload'),
    uploadOperation: (projectId: string, datasetId: string, operationId: string): string => path('projects', projectId, 'datasets', datasetId, 'upload-operations', operationId),
    prepareDirectoryFile: (projectId: string, datasetId: string): string => path('projects', projectId, 'datasets', datasetId, 'versions', 'prepare-directory-file'),
    prepareDirectoryFiles: (projectId: string, datasetId: string): string => path('projects', projectId, 'datasets', datasetId, 'versions', 'prepare-directory-files'),
    branches: (datasetId: string): string => path('datasets', datasetId, 'branches'),
    createBranch: (datasetId: string): string => path('datasets', datasetId, 'branches', 'create'),
    deleteBranch: (datasetId: string, branchId: string): string => path('datasets', datasetId, 'branches', branchId, 'delete'),
    lockBranch: (datasetId: string, branchId: string): string => path('datasets', datasetId, 'branches', branchId, 'lock'),
    mergeBranch: (datasetId: string): string => path('datasets', datasetId, 'branches', 'merge'),
    revision: (datasetId: string, params: Record<string, QueryValue>): string =>
      `${path('datasets', datasetId, 'revision')}${queryString(params)}`,
    card: (datasetId: string): string => path('datasets', datasetId, 'card'),
    configs: (datasetId: string): string => path('datasets', datasetId, 'configs'),
    createConfig: (datasetId: string): string => path('datasets', datasetId, 'configs', 'create'),
    deleteConfig: (datasetId: string, configId: string): string =>
      path('datasets', datasetId, 'configs', configId, 'delete'),
    createSplit: (datasetId: string, configId: string): string =>
      path('datasets', datasetId, 'configs', configId, 'splits', 'create'),
    datasetImports: (projectId: string): string => path('projects', projectId, 'dataset-imports'),
    createDatasetImport: (projectId: string): string => path('projects', projectId, 'dataset-imports', 'create'),
    cancelDatasetImport: (projectId: string, jobId: string): string => path('projects', projectId, 'dataset-imports', jobId, 'cancel'),
    editVersionFile: (datasetId: string, versionId: string): string => path('datasets', datasetId, 'versions', versionId, 'edit-file'),
    datasetImportSource: (projectId: string, datasetId: string, versionId: string): string => path('projects', projectId, 'datasets', datasetId, 'versions', versionId, 'import-source'),
    updateDatasetImport: (projectId: string, datasetId: string, versionId: string): string => path('projects', projectId, 'datasets', datasetId, 'versions', versionId, 'update-import'),
    modifyDatasetImport: (projectId: string, jobId: string): string => path('projects', projectId, 'dataset-imports', jobId, 'modify'),
    dismissDatasetImport: (projectId: string, jobId: string): string => path('projects', projectId, 'dataset-imports', jobId, 'dismiss'),
    resubmitDatasetImport: (projectId: string, jobId: string): string => path('projects', projectId, 'dataset-imports', jobId, 'resubmit'),
    datasetImportRevisions: (projectId: string): string => path('projects', projectId, 'dataset-imports', 'revisions'),
    datasetImportCommits: (projectId: string): string => path('projects', projectId, 'dataset-imports', 'commits'),
    gitRepositoryProbe: (repositoryId: string): string => path('git-credentials', 'repositories', repositoryId, 'probe'),
    tags: (datasetId: string): string => path('datasets', datasetId, 'tags'),
    createTag: (datasetId: string): string => path('datasets', datasetId, 'tags', 'create'),
    deleteTag: (datasetId: string, tagId: string): string => path('datasets', datasetId, 'tags', tagId, 'delete'),
    diff: (datasetId: string): string => path('datasets', datasetId, 'diff'),
    diffBlob: (datasetId: string): string => path('datasets', datasetId, 'diff', 'blob'),
    versionFile: (projectId: string, datasetId: string, versionId: string, filePath: string): string =>
      `${path('projects', projectId, 'datasets', datasetId, 'versions', versionId, 'files')}/${filePath}`,
    versionTree: (projectId: string, datasetId: string, versionId: string, params?: Record<string, QueryValue>): string =>
      `${path('projects', projectId, 'datasets', datasetId, 'versions', versionId, 'tree')}${queryString(params)}`,
    consumptionProfiles: (datasetId: string, versionId: string): string =>
      path('datasets', datasetId, 'versions', versionId, 'consumption-profiles'),
  },
  envPresets: {
    containerImages: (projectId: string, params?: Record<string, QueryValue>): string =>
      `${path('projects', projectId, 'container-images')}${queryString(params)}`,
    catalogContainerImages: (params?: Record<string, QueryValue>): string =>
      `${path('container-images')}${queryString(params)}`,
    delete: (presetId: string): string => path('env-presets', presetId, 'delete'),
    create: (projectId: string): string => path('projects', projectId, 'env-presets', 'create'),
    createVersion: (presetId: string): string => path('env-presets', presetId, 'versions', 'create'),
    deleteVersion: (presetId: string, versionId: string): string => path('env-presets', presetId, 'versions', versionId, 'delete'),
    buildWheelhouse: (presetId: string, versionId: string): string => path('env-presets', presetId, 'versions', versionId, 'wheelhouse', 'build'),
    wheelhouseLog: (presetId: string, versionId: string): string => path('env-presets', presetId, 'versions', versionId, 'wheelhouse', 'log'),
    wheelhouseLogStreamTicket: (presetId: string, versionId: string): string => path('env-presets', presetId, 'versions', versionId, 'wheelhouse', 'log-stream-ticket'),
  },
  queue: {
    list: (): string => path('queue'),
    telemetryStreamTicket: (): string => path('queue', 'telemetry-stream-ticket'),
    priority: (jobId: string): string => path('queue', jobId, 'priority'),
    requeue: (jobId: string): string => path('queue', jobId, 'requeue'),
    cancel: (jobId: string): string => path('queue', jobId, 'cancel'),
    dispatchReset: (jobId: string): string => path('queue', jobId, 'dispatch-reset'),
  },
  clusterCapacity: {
    get: (projectId?: string): string => `${path('cluster-capacity')}${queryString({ project_id: projectId })}`,
  },
  userPools: {
    me: (): string => path('pools', 'me'),
    list: (params?: Record<string, QueryValue>): string =>
      `${path('pools', 'users')}${queryString(params)}`,
    detail: (userId: string | number): string => path('pools', 'users', userId),
    update: (userId: string | number): string => path('pools', 'users', userId, 'update'),
    reset: (userId: string | number): string => path('pools', 'users', userId, 'reset'),
    quotaCatalog: (): string => path('pools', 'quota-catalog'),
    quotaOverview: (params?: Record<string, QueryValue>): string =>
      `${path('pools', 'quota-overview')}${queryString(params)}`,
  },
  alerts: {
    projects: (): string => path('alerts', 'projects'),
    all: (params?: Record<string, QueryValue>): string => `${path('alerts')}${queryString(params)}`,
    allSummary: (params?: Record<string, QueryValue>): string => `${path('alerts', 'summary')}${queryString(params)}`,
    list: (projectId: string, params?: Record<string, QueryValue>): string =>
      `${path('projects', projectId, 'alerts')}${queryString(params)}`,
    summary: (projectId: string): string => path('projects', projectId, 'alerts', 'summary'),
    resolve: (projectId: string, alertId: string): string =>
      path('projects', projectId, 'alerts', alertId, 'resolve'),
  },
  tracking: {
    experimentContext: (experimentId: string): string => path('experiments', experimentId, 'tracking-context'),
    runs: (projectId: string, params?: Record<string, QueryValue>): string =>
      `${path('projects', projectId, 'tracking', 'runs')}${queryString(params)}`,
    runDetail: (runId: string): string => path('tracking', 'runs', runId, 'detail'),
    runMetrics: (runId: string, params?: Record<string, QueryValue>): string =>
      `${path('tracking', 'runs', runId, 'metrics')}${queryString(params)}`,
    runMetricNames: (runId: string): string => path('tracking', 'runs', runId, 'metric-names'),
    sdkGuide: (projectId: string): string => path('projects', projectId, 'tracking', 'sdk-guide'),
  },
  tensorboardSessions: {
    list: (projectId: string, params?: Record<string, QueryValue>): string =>
      `${path('projects', projectId, 'tensorboard-sessions')}${queryString(params)}`,
    create: (projectId: string): string => path('projects', projectId, 'tensorboard-sessions', 'create'),
    detail: (sessionId: string): string => path('tensorboard-sessions', sessionId),
    proxyInfo: (sessionId: string): string => path('tensorboard-sessions', sessionId, 'proxy-info'),
    proxyTicket: (sessionId: string): string => path('tensorboard-sessions', sessionId, 'proxy-ticket'),
    touch: (sessionId: string): string => path('tensorboard-sessions', sessionId, 'touch'),
    stop: (sessionId: string): string => path('tensorboard-sessions', sessionId, 'stop'),
    extend: (sessionId: string): string => path('tensorboard-sessions', sessionId, 'extend'),
  },
  pipelines: {
    list: (projectId: string, params?: Record<string, QueryValue>): string =>
      `${path('projects', projectId, 'pipelines')}${queryString(params)}`,
    create: (projectId: string): string => path('projects', projectId, 'pipelines', 'create'),
    detail: (pipelineId: string): string => path('pipelines', pipelineId),
    update: (pipelineId: string): string => path('pipelines', pipelineId, 'update'),
    validate: (pipelineId: string): string => path('pipelines', pipelineId, 'validate'),
    delete: (pipelineId: string): string => path('pipelines', pipelineId, 'delete'),
    run: (pipelineId: string): string => path('pipelines', pipelineId, 'run'),
    lineage: (pipelineId: string, params?: Record<string, QueryValue>): string =>
      `${path('pipelines', pipelineId, 'lineage')}${queryString(params)}`,
    runs: (projectId: string, params?: Record<string, QueryValue>): string =>
      `${path('projects', projectId, 'pipeline-runs')}${queryString(params)}`,
    runDetail: (runId: string): string => path('pipeline-runs', runId),
    runCancel: (runId: string): string => path('pipeline-runs', runId, 'cancel'),
    contracts: (pipelineId: string, stepId: string): string =>
      path('pipelines', pipelineId, 'steps', stepId, 'contracts'),
    setContract: (pipelineId: string, stepId: string): string =>
      path('pipelines', pipelineId, 'steps', stepId, 'contracts', 'set'),
    conditionals: (pipelineId: string): string => path('pipelines', pipelineId, 'conditionals'),
    setConditional: (pipelineId: string): string => path('pipelines', pipelineId, 'conditionals', 'set'),
  },
  unifiedTimeline: {
    list: (projectId: string, params?: Record<string, QueryValue>): string =>
      `${path('projects', projectId, 'unified-timeline')}${queryString(params)}`,
    summary: (projectId: string, params?: Record<string, QueryValue>): string =>
      `${path('projects', projectId, 'unified-timeline', 'summary')}${queryString(params)}`,
  },
  runSearch: {
    search: (projectId: string, params?: Record<string, QueryValue>): string =>
      `${path('projects', projectId, 'runs', 'search')}${queryString(params)}`,
    structured: (projectId: string): string => path('projects', projectId, 'runs', 'search'),
    count: (projectId: string, params?: Record<string, QueryValue>): string =>
      `${path('projects', projectId, 'runs', 'count')}${queryString(params)}`,
    compare: (projectId: string): string => path('projects', projectId, 'runs', 'compare'),
    parallelCoordinates: (projectId: string): string =>
      path('projects', projectId, 'runs', 'visualize', 'parallel-coordinates'),
    scatter: (projectId: string): string => path('projects', projectId, 'runs', 'visualize', 'scatter'),
  },
  savedViews: {
    list: (projectId: string): string => path('projects', projectId, 'saved-views'),
    create: (projectId: string): string => path('projects', projectId, 'saved-views', 'create'),
    detail: (viewId: string): string => path('saved-views', viewId),
    update: (viewId: string): string => path('saved-views', viewId, 'update'),
    delete: (viewId: string): string => path('saved-views', viewId, 'delete'),
  },
  comparisonSets: {
    list: (projectId: string): string => path('projects', projectId, 'comparison-sets'),
    create: (projectId: string): string => path('projects', projectId, 'comparison-sets', 'create'),
    detail: (setId: string): string => path('comparison-sets', setId),
    update: (setId: string): string => path('comparison-sets', setId, 'update'),
    delete: (setId: string): string => path('comparison-sets', setId, 'delete'),
  },
  reports: {
    generate: (projectId: string): string => path('projects', projectId, 'reports', 'generate'),
    list: (projectId: string, params?: Record<string, QueryValue>): string =>
      `${path('projects', projectId, 'reports')}${queryString(params)}`,
    detail: (projectId: string, reportId: string): string => path('projects', projectId, 'reports', reportId),
    delete: (projectId: string, reportId: string): string => path('projects', projectId, 'reports', reportId, 'delete'),
  },
  archives: {
    list: (projectId: string, params?: Record<string, QueryValue>): string =>
      `${path('projects', projectId, 'archives')}${queryString(params)}`,
    detail: (archiveId: string): string => path('archives', archiveId),
  },
  models: {
    list: (projectId: string, params?: Record<string, QueryValue>): string =>
      `${path('projects', projectId, 'models')}${queryString(params)}`,
    create: (projectId: string): string => path('projects', projectId, 'models', 'create'),
    detail: (modelId: string): string => path('models', modelId),
    update: (modelId: string): string => path('models', modelId, 'update'),
    delete: (modelId: string): string => path('models', modelId, 'delete'),
  },
  modelVersions: {
    list: (modelId: string, params?: Record<string, QueryValue>): string =>
      `${path('models', modelId, 'versions')}${queryString(params)}`,
    create: (modelId: string): string => path('models', modelId, 'versions', 'create'),
    detail: (versionId: string): string => path('model-versions', versionId),
    transitionStage: (versionId: string): string => path('model-versions', versionId, 'transition-stage'),
    downloadUrl: (versionId: string): string => path('model-versions', versionId, 'download-url'),
    guardedDownload: (versionId: string): string => path('model-versions', versionId, 'download'),
  },
  modelAliases: {
    list: (modelId: string): string => path('models', modelId, 'aliases'),
    set: (modelId: string): string => path('models', modelId, 'aliases', 'set'),
    delete: (modelId: string, alias: string): string => path('models', modelId, 'aliases', alias, 'delete'),
  },
  modelSignature: {
    get: (versionId: string): string => path('model-versions', versionId, 'signature'),
    set: (versionId: string): string => path('model-versions', versionId, 'signature'),
  },
  modelCard: {
    get: (versionId: string): string => path('model-versions', versionId, 'card'),
    set: (versionId: string): string => path('model-versions', versionId, 'card'),
  },
  promotionRequests: {
    list: (projectId: string, params?: Record<string, QueryValue>): string =>
      `${path('projects', projectId, 'promotion-requests')}${queryString(params)}`,
    detail: (requestId: string): string => path('promotion-requests', requestId),
    approve: (requestId: string): string => path('promotion-requests', requestId, 'approve'),
    reject: (requestId: string): string => path('promotion-requests', requestId, 'reject'),
  },
  hpo: {
    list: (projectId: string): string => path('projects', projectId, 'hpo-studies'),
    create: (projectId: string): string => path('projects', projectId, 'hpo-studies', 'create'),
    detail: (projectId: string, studyId: string): string =>
      path('projects', projectId, 'hpo-studies', studyId),
    start: (projectId: string, studyId: string): string =>
      path('projects', projectId, 'hpo-studies', studyId, 'start'),
    pause: (projectId: string, studyId: string): string =>
      path('projects', projectId, 'hpo-studies', studyId, 'pause'),
    cancel: (projectId: string, studyId: string): string =>
      path('projects', projectId, 'hpo-studies', studyId, 'cancel'),
    trials: (projectId: string, studyId: string): string =>
      path('projects', projectId, 'hpo-studies', studyId, 'trials'),
  },
  governance: {
    profile: (datasetId: string, versionId: string): string => path('datasets', datasetId, 'versions', versionId, 'profile'),
    profiles: (datasetId: string, versionId: string): string => path('datasets', datasetId, 'versions', versionId, 'profiles'),
    buildProfile: (datasetId: string, versionId: string): string => path('datasets', datasetId, 'versions', versionId, 'profile', 'build'),
    profileDetail: (profileId: string): string => path('profiles', profileId),
    schema: (datasetId: string, versionId: string): string => path('datasets', datasetId, 'versions', versionId, 'schema'),
    inferSchema: (datasetId: string, versionId: string): string => path('datasets', datasetId, 'versions', versionId, 'schema', 'infer'),
    setSchema: (datasetId: string, versionId: string): string => path('datasets', datasetId, 'versions', versionId, 'schema', 'set'),
    qualityRules: (datasetId: string): string => path('datasets', datasetId, 'quality-rules'),
    createQualityRule: (datasetId: string): string => path('datasets', datasetId, 'quality-rules', 'create'),
    updateQualityRule: (ruleId: string): string => path('quality-rules', ruleId, 'update'),
    deleteQualityRule: (ruleId: string): string => path('quality-rules', ruleId, 'delete'),
    runQualityCheck: (datasetId: string, versionId: string): string => path('datasets', datasetId, 'versions', versionId, 'quality-check'),
    qualityResults: (datasetId: string, versionId: string): string => path('datasets', datasetId, 'versions', versionId, 'quality-results'),
    slices: (datasetId: string, versionId: string): string => path('datasets', datasetId, 'versions', versionId, 'slices'),
    createSlice: (datasetId: string, versionId: string): string => path('datasets', datasetId, 'versions', versionId, 'slices', 'create'),
    deleteSlice: (sliceId: string): string => path('slices', sliceId, 'delete'),
    lineageGraph: (projectId: string, params?: Record<string, string>): string => `${path('projects', projectId, 'lineage', 'graph')}${queryString(params)}`,
    datasetLineage: (datasetVersionId: string, params?: Record<string, string>): string => `${path('lineage', 'dataset-versions', datasetVersionId)}${queryString(params)}`,
    modelLineage: (modelVersionId: string, params?: Record<string, string>): string => `${path('lineage', 'model-versions', modelVersionId)}${queryString(params)}`,
  },
}

export function trainingPluginPath(...parts: Array<string | number>): string {
  return path(...parts)
}
