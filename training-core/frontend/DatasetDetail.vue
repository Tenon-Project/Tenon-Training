<template>
  <v-container fluid class="dataset-detail">
    <nav class="dataset-detail__breadcrumb" :aria-label="t('training_core.datasetDetail.breadcrumbAria', '当前位置')">
      <button type="button" @click="router.push('/plugins/training-core/projects')">{{ t('training_core.datasetDetail.breadcrumb.project', '训练项目') }}</button>
      <template v-if="projectName">
        <v-icon size="14">mdi-chevron-right</v-icon>
        <button type="button" @click="router.push(`/plugins/training-core/projects/${projectId}`)">{{ projectName }}</button>
      </template>
      <v-icon size="14">mdi-chevron-right</v-icon>
      <button v-if="projectId" type="button" @click="router.push(`/plugins/training-core/projects/${projectId}/datasets`)">{{ t('training_core.datasetDetail.breadcrumb.dataset', '数据集') }}</button>
      <span v-else>{{ t('training_core.datasetDetail.breadcrumb.dataset', '数据集') }}</span>
      <v-icon size="14">mdi-chevron-right</v-icon>
      <span>{{ dataset?.name || t('training_core.datasetDetail.title', '数据集详情') }}</span>
    </nav>

    <v-alert v-if="loadError" type="error" variant="tonal" class="dataset-detail__load-error">
      <div class="d-flex align-center justify-space-between ga-3 flex-wrap">
        <span>{{ loadError }}</span>
        <v-btn variant="text" color="error" :loading="loading" @click="load">
          {{ t('training_core.datasetDetail.errors.retry', '重试') }}
        </v-btn>
      </div>
    </v-alert>
    <div v-else-if="loading && !dataset" class="dataset-detail__loading-state">
      <v-skeleton-loader type="heading, paragraph, table-row-divider@4" class="w-100" />
    </div>

    <template v-else-if="dataset">
      <section class="dataset-detail__hero">
        <header class="dataset-detail__header">
          <div class="dataset-detail__identity">
            <v-btn
              icon="mdi-arrow-left"
              color="default"
              variant="text"
              density="comfortable"
              rounded="lg"
              size="small"
              class="dataset-detail__back"
              :aria-label="t('training_core.common.actions.back', '返回')"
              @click="goBack()"
            />
            <div class="dataset-detail__repo-icon" aria-hidden="true">
              <v-icon size="20" color="primary">mdi-database</v-icon>
            </div>
            <div class="dataset-detail__title-block">
              <div class="dataset-detail__repo-line">
                <button
                  v-if="projectName && projectId"
                  type="button"
                  class="dataset-detail__owner-link"
                  :title="projectName"
                  @click="router.push(`/plugins/training-core/projects/${projectId}`)"
                >{{ projectName }}</button>
                <span v-if="projectName && projectId" class="dataset-detail__owner-sep" aria-hidden="true">/</span>
                <h1 class="dataset-detail__title">{{ dataset?.name || t('training_core.datasetDetail.title', '数据集详情') }}</h1>
              </div>
              <div class="dataset-detail__submeta">
                <button type="button" class="dataset-detail__id-pill" @click="copyRepoIdentifier">
                  <v-icon size="13">mdi-identifier</v-icon>
                  <span>{{ dataset.id.slice(0, 8) }}</span>
                  <v-icon size="12">{{ copiedRepoId ? 'mdi-check' : 'mdi-content-copy' }}</v-icon>
                </button>
                <span class="dataset-detail__submeta-item">
                  <v-icon size="14">mdi-source-branch</v-icon>
                  {{ branches.length || dataset.counts?.branches || 0 }} {{ t('training_core.datasetDetail.refs.branchesTitle', '分支') }}
                </span>
                <span class="dataset-detail__submeta-item">
                  <v-icon size="14">mdi-history</v-icon>
                  {{ dataset.counts?.versions ?? versions.length }} {{ t('training_core.datasetDetail.sections.versions', '版本') }}
                </span>
                <span class="dataset-detail__submeta-item">
                  <v-icon size="14">mdi-tag-outline</v-icon>
                  {{ tags.length }} {{ t('training_core.datasetDetail.sections.tags', '标签') }}
                </span>
              </div>
            </div>
          </div>

          <div class="dataset-detail__actions">
            <DatasetBranchSelector
              v-if="detailTab !== 'files'"
              v-model="selectedBranchId"
              :project-id="projectId"
              :dataset-id="datasetId"
              class="dataset-detail__branch"
              @branches-loaded="onBranchesLoaded"
            />
            <v-btn v-if="canWrite" color="primary" variant="flat" size="small" rounded="lg" prepend-icon="mdi-cloud-upload-outline" @click="uploadDialog = true">{{ t('training_core.datasetDetail.actions.uploadData', '上传数据') }}</v-btn>
            <v-btn
              v-if="versions.length >= 2"
              color="default"
              variant="outlined"
              size="small"
              rounded="lg"
              prepend-icon="mdi-compare"
              @click="openCompare()"
            >{{ t('training_core.datasetList.actions.compareVersions', '版本对比') }}</v-btn>
            <span
              v-if="canWrite"
              :title="branches.length >= 2 && Boolean(latestVersion) ? undefined : t('training_core.datasetDetail.actions.mergeDisabledHint', '至少需要两个分支且已有版本才能合并')"
              class="dataset-detail__action-wrap"
            >
              <v-btn color="default" variant="tonal" size="small" rounded="lg" prepend-icon="mdi-source-merge" :disabled="branches.length < 2 || !latestVersion" @click="mergeDialog = true">{{ t('training_core.datasetDetail.actions.merge', '合并') }}</v-btn>
            </span>
            <v-menu location="bottom end">
              <template #activator="{ props }">
                <v-btn v-bind="props" color="default" variant="tonal" size="small" rounded="lg" prepend-icon="mdi-dots-vertical">{{ t('training_core.datasetDetail.actions.more', '更多') }}</v-btn>
              </template>
              <v-list density="compact" min-width="210">
                <v-list-item prepend-icon="mdi-folder-open-outline" :title="t('training_core.datasetDetail.actions.browseFiles', '查看文件')" :disabled="!latestVersion" @click="openResourceExplorer()" />
                <v-list-item v-if="canReadGovernance" prepend-icon="mdi-shield-search" :title="t('training_core.datasetDetail.actions.governance', '数据治理')" @click="openGovernance" />
                <v-list-item prepend-icon="mdi-identifier" :title="t('training_core.datasetDetail.actions.copyVersionId', '复制最新版本 ID')" :disabled="!latestVersion" @click="copyLatestVersionId" />
                <v-list-item v-if="canReadGovernance" prepend-icon="mdi-source-branch" :title="t('training_core.datasetDetail.actions.viewLineage', '查看血缘')" :disabled="!latestVersion" @click="openLineage" />
              </v-list>
            </v-menu>
          </div>
        </header>

        <v-tabs :model-value="detailTab" @update:model-value="switchDetailTab" color="primary" align-tabs="start" hide-slider class="dataset-detail__tabs" density="comfortable" show-arrows>
          <v-tab :rounded="0" :ripple="false" value="overview">
            <v-icon start size="16">mdi-book-open-variant-outline</v-icon>
            {{ t('training_core.datasetDetail.tabs.overview', '概览') }}
          </v-tab>
          <v-tab :rounded="0" :ripple="false" value="files">
            <v-icon start size="16">mdi-folder-outline</v-icon>
            {{ t('training_core.datasetDetail.tabs.files', '文件与预览') }}
            <span v-if="latestVersion" class="dataset-detail__tab-count">{{ overviewFileCount }}</span>
          </v-tab>
          <v-tab :rounded="0" :ripple="false" value="versions">
            <v-icon start size="16">mdi-history</v-icon>
            {{ t('training_core.datasetDetail.tabs.versions', '分支与版本') }}
            <span class="dataset-detail__tab-count">{{ dataset.counts?.versions ?? versions.length }}</span>
          </v-tab>
          <v-tab :rounded="0" :ripple="false" value="tags">
            <v-icon start size="16">mdi-tag-outline</v-icon>
            {{ t('training_core.datasetDetail.tabs.tags', '标签') }}
            <span class="dataset-detail__tab-count">{{ tags.length }}</span>
          </v-tab>
          <v-tab :rounded="0" :ripple="false" value="configs">
            <v-icon start size="16">mdi-tune-variant</v-icon>
            {{ t('training_core.datasetDetail.tabs.configs', '配置与切分') }}
          </v-tab>
          <template v-if="canReadGovernance">
            <v-tab v-for="tab in governanceTabs" :key="tab" :rounded="0" :ripple="false" :value="tab">
              <v-icon start size="16">{{ governanceTabIcon(tab) }}</v-icon>
              {{ governanceTabLabel(tab) }}
            </v-tab>
          </template>
        </v-tabs>
      </section>

      <v-window v-if="!isGovernanceTab" v-model="detailTab" :touch="false" class="dataset-detail__window">
        <v-window-item value="overview" :transition="false" :reverse-transition="false">
          <section v-if="!loading && !versionsLoadError && versions.length === 0" class="dataset-detail__onboarding">
            <div class="dataset-detail__onboarding-body">
              <StateIllustration name="no-datasets" :width="98" class="mx-0" />
              <div class="min-width-0">
                <h2 class="dataset-detail__onboarding-title">
                  {{ t('training_core.datasetDetail.overview.emptyTitle', '当前数据集还没有版本') }}
                </h2>
                <p class="dataset-detail__onboarding-desc">
                  {{ t('training_core.datasetDetail.overview.emptyDescription', '上传文件或目录创建首个不可变版本后，即可浏览文件、统计样本并配置质量规则。') }}
                </p>
              </div>
            </div>
            <v-btn
              v-if="canWrite"
              color="primary"
              variant="flat"
              prepend-icon="mdi-cloud-upload-outline"
              @click="uploadDialog = true"
            >
              {{ t('training_core.datasetDetail.actions.uploadFirstVersion', '上传首个版本') }}
            </v-btn>
          </section>

          <div class="dataset-detail__hub-layout">
            <div class="dataset-detail__main-col">
              <section class="dataset-detail__section mb-4">
                <div class="dataset-detail__section-heading">
                  <div class="d-flex align-center ga-2 flex-wrap">
                    <v-icon size="18" color="primary">mdi-folder-outline</v-icon>
                    <h2>{{ t('training_core.datasetDetail.overview.filesTitle', '文件浏览') }}<span v-if="latestVersion" class="dataset-detail__section-heading-version">（{{ latestVersion.version }}）</span></h2>
                  </div>
                  <div class="d-flex align-center ga-2 flex-wrap">
                    <span class="dataset-detail__file-summary-size">
                      {{ t('training_core.datasetDetail.overview.totalSize', '版本总大小 {size}', { size: formatSelectedVersionSize() }) }}
                    </span>
                    <v-btn color="primary" variant="tonal" size="small" prepend-icon="mdi-folder-open-outline" :disabled="!latestVersion" @click="detailTab = 'files'">{{ t('training_core.datasetDetail.actions.browseFiles', '浏览文件') }}</v-btn>
                  </div>
                </div>

                <div v-if="latestVersion" class="dataset-detail__commit-strip">
                  <div class="dataset-detail__commit-user">
                    <span class="dataset-detail__commit-avatar" aria-hidden="true">{{ latestCreatorInitial }}</span>
                    <strong>{{ latestVersion.created_by_name || selectedVersionCreatedByName || t('training_core.common.empty', '-') }}</strong>
                    <span class="dataset-detail__version-pill">{{ latestVersion.version }}</span>
                    <code v-if="latestVersion.content_hash" class="dataset-detail__commit-sha">{{ latestVersion.content_hash.slice(0, 7) }}</code>
                  </div>
                  <div class="dataset-detail__commit-meta">
                    <span>{{ formatDateTime(latestVersion.created_at) }}</span>
                    <span>· {{ overviewFileCount }} {{ t('training_core.datasetDetail.overview.fileUnit', '个已索引文件') }}</span>
                  </div>
                </div>

                <v-alert v-if="overviewFilesError" type="error" variant="tonal" density="compact" class="mx-4 my-3">
                  <div class="d-flex align-center justify-space-between ga-3 flex-wrap">
                    <span>{{ overviewFilesError }}</span>
                    <v-btn variant="text" color="error" :loading="overviewFilesLoading" @click="retryOverviewFiles">{{ t('training_core.datasetDetail.errors.retry', '重试') }}</v-btn>
                  </div>
                </v-alert>

                <div v-if="thumbnails.length" class="dataset-detail__thumbs">
                  <div
                    v-for="item in thumbnails"
                    :key="item.path"
                    class="dataset-detail__thumb"
                    role="button"
                    tabindex="0"
                    :aria-label="item.path"
                    @click="openInRepoFiles(item.path, false)"
                    @keydown.enter="openInRepoFiles(item.path, false)"
                  >
                    <div class="dataset-detail__thumb-img">
                      <img v-if="item.url" :src="item.url" :alt="item.path" loading="lazy" />
                      <v-progress-circular v-else-if="item.loading" indeterminate size="20" color="primary" />
                      <v-icon v-else color="disabled" size="26">mdi-file-image-outline</v-icon>
                    </div>
                    <div class="dataset-detail__thumb-name" :title="item.path">{{ fileNameOf(item.path) }}</div>
                    <div class="dataset-detail__thumb-meta">{{ formatSize(item.sizeBytes) }}</div>
                  </div>
                </div>

                <div v-if="rootTreePreviewEntries.length" class="dataset-detail__repo-rows">
                  <button
                    v-for="entry in rootTreePreviewEntries"
                    :key="entry.path"
                    type="button"
                    class="dataset-detail__repo-row"
                    @click="openInRepoFiles(entry.path, entry.type === 'dir')"
                  >
                    <span class="dataset-detail__repo-row-name">
                      <v-icon size="18" :color="overviewEntryPresentation(entry).color === 'default' ? undefined : overviewEntryPresentation(entry).color">
                        {{ overviewEntryPresentation(entry).icon }}
                      </v-icon>
                      <span>{{ entry.name }}</span>
                    </span>
                    <span class="dataset-detail__repo-row-kind">{{ overviewEntryPresentation(entry).formatLabel }}</span>
                    <span class="dataset-detail__repo-row-size">{{ entry.type === 'dir' ? '-' : formatSize(entry.size_bytes) }}</span>
                  </button>
                </div>

                <div v-else class="dataset-detail__section-empty">
                  <v-progress-circular v-if="overviewFilesLoading" indeterminate size="18" width="2" class="me-2" />
                  {{ overviewFilesLoading ? t('training_core.datasetDetail.overview.loadingFiles', '正在加载文件索引...') : t('training_core.datasetDetail.overview.noFiles', '当前版本暂无文件索引') }}
                </div>

                <div class="dataset-detail__file-footer">
                  <button type="button" class="dataset-detail__file-footer-link" :disabled="!latestVersion" @click="detailTab = 'files'">
                    <span class="dataset-detail__file-footer-text">
                      <strong>{{ t('training_core.datasetDetail.actions.viewAllFiles', '查看全部文件') }}</strong>
                    </span>
                    <v-icon size="18">mdi-chevron-right</v-icon>
                  </button>
                </div>
              </section>

              <section class="dataset-detail__readme-wrap">
                <div v-if="overviewReadmeLoading" class="dataset-detail__section pa-4 d-flex align-center ga-3">
                  <v-progress-circular indeterminate size="18" width="2" color="primary" />
                  <span class="text-body-2 text-medium-emphasis">{{ t('training_core.datasetDetail.card.loadingReadme', '正在加载说明文档...') }}</span>
                </div>
                <DatasetCardMarkdown
                  v-else-if="rootReadmeEntry && overviewReadmeText !== null"
                  :source="overviewReadmeText"
                  :title="rootReadmeEntry.path"
                >
                  <template #actions>
                    <v-btn
                      size="x-small"
                      variant="text"
                      prepend-icon="mdi-file-eye-outline"
                      @click="openInRepoFiles(rootReadmeEntry.path, false)"
                    >{{ t('training_core.datasetDetail.card.openFile', '打开文件') }}</v-btn>
                  </template>
                </DatasetCardMarkdown>
                <div v-else class="dataset-detail__section dataset-detail__readme-fallback">
                  <div class="dataset-detail__readme-fallback-head">
                    <div class="d-flex align-center ga-2">
                      <v-icon size="18" color="primary">mdi-book-open-variant-outline</v-icon>
                      <h2 class="text-subtitle-1 font-weight-bold ma-0">{{ t('training_core.datasetDetail.card.title', 'Dataset Card / 数据说明') }}</h2>
                    </div>
                    <v-btn v-if="canWrite" size="x-small" variant="tonal" color="primary" prepend-icon="mdi-upload" @click="uploadDialog = true">
                      {{ t('training_core.datasetDetail.actions.uploadData', '上传数据') }}
                    </v-btn>
                  </div>
                  <div class="dataset-detail__readme-fallback-body">
                    <div v-if="formatDistribution.length" class="dataset-detail__format-chips mb-3">
                      <span v-for="fmt in formatDistribution" :key="fmt.label" class="dataset-detail__format-pill">
                        {{ fmt.label }} · {{ fmt.count }}
                      </span>
                    </div>
                    <p class="text-body-2 text-medium-emphasis mb-0">
                      {{ t('training_core.datasetDetail.card.noReadmeHint', '当前版本未包含 README.md。在数据目录根路径添加 README.md（支持 Hugging Face YAML 元数据头与 Markdown）后，将自动展示在此处。') }}
                    </p>
                  </div>
                </div>
              </section>
            </div>

            <aside class="dataset-detail__sidebar-col">
              <div class="dataset-detail__sidebar">
                <section class="dataset-detail__section dataset-detail__side-card">
                  <div class="dataset-detail__side-title">
                    <v-icon size="17" color="primary">mdi-information-outline</v-icon>
                    <span>{{ t('training_core.datasetDetail.sidebar.about', '关于此数据集') }}</span>
                  </div>
                  <dl class="dataset-detail__side-dl">
                    <div>
                      <dt>{{ t('training_core.datasetDetail.fields.branch', '分支') }}</dt>
                      <dd>{{ selectedBranch?.name || dataset.default_branch?.name || '-' }}</dd>
                    </div>
                    <div>
                      <dt>{{ t('training_core.datasetDetail.latestVersion', '最新版本') }}</dt>
                      <dd>{{ latestVersion?.version || t('training_core.datasetDetail.stats.noVersion', '暂无版本') }}</dd>
                    </div>
                    <div>
                      <dt>{{ t('training_core.datasetDetail.stats.fileCount', '文件数') }}</dt>
                      <dd>{{ selectedVersionFileCount ?? overviewFileCount }}</dd>
                    </div>
                    <div>
                      <dt>{{ t('training_core.datasetDetail.stats.totalSize', '版本总大小') }}</dt>
                      <dd>{{ formatSelectedVersionSize() }}</dd>
                    </div>
                    <div>
                      <dt>{{ t('training_core.datasetDetail.stats.sampleCount', '样本数') }}</dt>
                      <dd>{{ formatSampleCount(selectedVersionSampleCount) }}</dd>
                    </div>
                    <div v-if="latestVersion?.content_hash">
                      <dt>{{ t('training_core.datasetVersions.headers.contentHash', '内容哈希') }}</dt>
                      <dd>
                        <button type="button" class="dataset-detail__hash-copy" @click="copyLatestContentHash">
                          <code>{{ latestVersion.content_hash.slice(0, 12) }}</code>
                          <v-icon size="13">mdi-content-copy</v-icon>
                        </button>
                      </dd>
                    </div>
                  </dl>
                </section>

                <DatasetImportSourcePanel v-if="latestVersion && projectId"
                  :project-id="projectId" :dataset-id="datasetId" :version-id="latestVersion.id"
                  :branch-id="selectedBranchId" :branch-name="selectedBranch?.name || dataset.default_branch?.name" :allow-branch-bootstrap="branchesVerified && !branches.length" :branch-locked="selectedBranch?.is_locked"
                  :dataset-name="dataset.name" :version-names="versions.map(version => version.version)"
                  :can-write="canWrite && !dataset.archived" @update="openSourceUpdate"
                />

                <section v-if="latestVersion" class="dataset-detail__section dataset-detail__side-card">
                  <div class="dataset-detail__side-title">
                    <v-icon size="17" color="primary">mdi-code-tags</v-icon>
                    <span>{{ t('training_core.datasetDetail.sidebar.useDataset', '在训练中使用') }}</span>
                    <v-spacer />
                    <v-btn size="x-small" variant="text" prepend-icon="mdi-content-copy" @click="copyUsageSnippet">
                      {{ copiedSnippet ? t('training_core.common.actions.copied', '已复制') : t('training_core.datasetDetail.sidebar.copySnippet', '复制') }}
                    </v-btn>
                  </div>
                  <pre class="dataset-detail__snippet"><code>{{ datasetUsageSnippet }}</code></pre>
                  <div v-if="consumptionProfiles.length" class="dataset-detail__profiles">
                    <div v-for="profile in consumptionProfiles" :key="profile.id" class="dataset-detail__profile-pill">
                      <v-icon size="14" color="success">mdi-check-decagram-outline</v-icon>
                      <span>{{ profile.display_name || profile.template_id }}</span>
                      <code>{{ profile.data_entry_path }}</code>
                    </div>
                  </div>
                </section>

                <section class="dataset-detail__section dataset-detail__side-card">
                  <div class="dataset-detail__side-title">
                    <v-icon size="17" color="secondary">mdi-tag-outline</v-icon>
                    <span>{{ t('training_core.datasetDetail.sections.tags', '标签') }}</span>
                    <v-spacer />
                    <v-btn size="x-small" variant="text" @click="detailTab = 'tags'">{{ t('training_core.datasetDetail.sidebar.manageRefs', '管理') }}</v-btn>
                  </div>
                  <DatasetTagList :tags="tags" />
                </section>

                <section class="dataset-detail__section">
                  <div class="dataset-detail__versions-embed">
                    <DatasetVersionHistory
                      :dataset-id="datasetId"
                      :project-id="projectId"
                      :versions="versions"
                      :latest-version-id="latestVersion?.id || ''"
                      :loading="loading"
                      :error="versionsLoadError"
                      compact
                      @refresh="load"
                      @view-all="detailTab = 'versions'"
                    />
                  </div>
                </section>
              </div>
            </aside>
          </div>
        </v-window-item>

        <v-window-item value="files" :transition="false" :reverse-transition="false">
          <DatasetRepoFilesBrowser
            v-if="detailTab === 'files' && dataset && projectId"
            ref="filesBrowserRef"
            :project-id="projectId"
            :dataset-id="datasetId"
            :active-version-id="activeBrowserVersionId"
            :active-version="activeBrowserVersion"
            :version-options="versionOptions"
            :files="activeBrowserFiles"
            :root-total="usingCustomBrowserVersion ? customRootTotal : overviewRootTotal"
            :files-loading="activeBrowserFilesLoading"
            :files-error="activeBrowserFilesError"
            :versions-count="dataset.counts?.versions ?? versions.length"
            :can-write="canWrite && !dataset.archived && canEditProjectFiles"
            :branch-id="selectedBranchId"
            :branch-name="selectedBranch?.name || dataset.default_branch?.name || 'main'"
            :branch-locked="Boolean(selectedBranch?.is_locked)"
            :branch-verified="branchesVerified"
            :head-version-id="latestVersion?.id || ''"
            @edited="onFileEdited"
            @update:version-id="onBrowserVersionChange"
            @refresh-files="refreshBrowserFiles"
            @open-explorer="openResourceExplorer"
            @upload="uploadDialog = true"
            @view-versions="detailTab = 'versions'"
          >
            <template #branch-selector="{ allowNavigation }">
              <DatasetBranchSelector
                :model-value="selectedBranchId"
                :project-id="projectId"
                :dataset-id="datasetId"
                class="dataset-detail__branch-inline"
                @update:model-value="async value => { if (value !== selectedBranchId && await allowNavigation()) selectedBranchId = value }"
                @branches-loaded="onBranchesLoaded"
              />
            </template>
          </DatasetRepoFilesBrowser>
        </v-window-item>

        <v-window-item value="versions" :transition="false" :reverse-transition="false">
          <section v-if="detailTab === 'versions'" class="dataset-detail__section dataset-detail__versions-page">
            <DatasetVersions
              v-if="dataset && projectId"
              :key="`versions-tab:${datasetId}:${versionsRefreshKey}`"
              :dataset="dataset"
              :project-id="projectId"
              :highlight-version-id="requestedVersionId"
              @loaded="onVersionsLoaded"
            />
          </section>
        </v-window-item>

        <v-window-item value="tags" :transition="false" :reverse-transition="false">
          <DatasetBranchesAndTagsPanel
            v-if="detailTab === 'tags' && dataset"
            :key="datasetId"
            :dataset-id="datasetId"
            :default-branch-id="dataset.default_branch?.id || ''"
            :branches="branches"
            :tags="tags"
            :versions="versions"
            :can-write="canWrite"
            :can-admin="canAdminDataset"
            @changed="load"
            @merge="mergeDialog = true"
            @select-branch="selectBranchAndBrowse"
            @browse-version="browsePinnedVersion"
          />
        </v-window-item>

        <v-window-item value="configs" :transition="false" :reverse-transition="false">
          <section v-if="detailTab === 'configs'" class="dataset-detail__section">
            <DatasetConfigsPanel
              v-if="dataset"
              :key="datasetId"
              :dataset-id="datasetId"
              :versions="versions"
              :can-write="canWrite"
              @changed="load"
            />
          </section>
        </v-window-item>
      </v-window>

      <section v-if="canReadGovernance && isGovernanceTab" class="dataset-detail__section dataset-detail__governance">
        <div class="dataset-detail__section-heading">
          <div>
            <h2>{{ governanceTabTitle }}</h2>
          </div>
          <v-select
            v-model="selectedVersionId"
            :items="versionOptions"
            item-title="title"
            item-value="value"
            :label="t('training_core.datasetDetail.fields.version', '版本')"
            :disabled="!versionOptions.length"
            variant="outlined"
            density="compact"
            hide-details
            class="dataset-detail__governance-version"
          />
        </div>
        <div v-if="versionsLoadError" class="dataset-detail__governance-body">
          <v-alert type="error" variant="tonal" density="compact">
            <div class="d-flex align-center justify-space-between ga-3 flex-wrap">
              <span>{{ versionsLoadError }}</span>
              <v-btn variant="text" color="error" size="small" :loading="loading" @click="load">{{ t('training_core.datasetDetail.errors.retry', '重试') }}</v-btn>
            </div>
          </v-alert>
        </div>
        <div v-else-if="!selectedVersionId" class="dataset-detail__governance-body">
          <div class="dataset-detail__governance-empty">
            <StateIllustration name="no-data-profile" :width="152" />
            <p class="dataset-detail__governance-empty-text">
              {{ t('training_core.datasetDetail.governance.needVersion', '请选择一个数据集版本后查看治理详情') }}
            </p>
            <v-btn
              v-if="canWrite && versions.length === 0"
              color="primary"
              variant="tonal"
              size="small"
              rounded="lg"
              prepend-icon="mdi-cloud-upload-outline"
              @click="uploadDialog = true"
            >
              {{ t('training_core.datasetDetail.actions.uploadFirstVersion', '上传首个版本') }}
            </v-btn>
          </div>
        </div>
        <div v-else class="dataset-detail__governance-body">
          <component
            :is="governanceComponent"
            :key="`${detailTab}:${selectedVersionId}`"
            :dataset-id="datasetId"
            :version-id="selectedVersionId"
            :version-label="selectedVersionLabel"
            :can-write="canWriteGovernance"
            embedded
          />
        </div>
      </section>
    </template>

    <DatasetImportDialog v-if="canWrite && sourceUpdateSeed"
      v-model="sourceUpdateDialog" :project-id="projectId" :edit-seed="sourceUpdateSeed"
      @imported="onSourceUpdateSubmitted"
    />
    <DatasetUploadDialog
      v-if="canWrite"
      v-model="uploadDialog"
      mode="new-version"
      :dataset="dataset"
      :project-id="projectId"
      :branch-id="selectedBranchId"
      @committed="onUploadCommitted"
    />
    <DatasetMergeDialog
      v-if="canWrite"
      v-model="mergeDialog"
      :dataset-id="datasetId"
      :project-id="projectId"
      @merged="onUploadCommitted"
    />
  </v-container>
</template>

<script setup lang="ts">
import { StateIllustration } from '@tenon/plugin-ui'
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useTrainingApi, trainingApiErrorStatus } from './composables/useTrainingApi.ts'
import { trainingEndpoints } from './composables/trainingEndpoints.ts'
import { useTrainingI18n } from './composables/useTrainingI18n.ts'
import { datasetDetailTab as accessibleDatasetTab } from './utils/datasetDetailTab.ts'
import { fetchDatasetFileBlob } from './composables/useDatasetFilePreview.ts'
import { loadDatasetVersions } from './composables/loadDatasetVersions.ts'
import { useTrainingPageBack } from './composables/useTrainingPageBack.ts'
import { findReadmeEntry, presentDatasetFile } from './utils/datasetFileIcons.ts'
import DatasetVersions from './components/DatasetVersions.vue'
import DatasetVersionHistory from './components/DatasetVersionHistory.vue'
import DatasetUploadDialog from './components/DatasetUploadDialog.vue'
import DatasetImportSourcePanel from './components/DatasetImportSourcePanel.vue'
import DatasetImportDialog from './components/DatasetImportDialog.vue'
import type { DatasetImportEditSeed } from './utils/importComponents.ts'
import DatasetTagList from './components/DatasetTagList.vue'
import DatasetMergeDialog from './components/DatasetMergeDialog.vue'
import DatasetBranchSelector from './components/DatasetBranchSelector.vue'
import DatasetCardMarkdown from './components/DatasetCardMarkdown.vue'
import DatasetRepoFilesBrowser, { type RepoFileEntry } from './components/DatasetRepoFilesBrowser.vue'
import DatasetBranchesAndTagsPanel from './components/DatasetBranchesAndTagsPanel.vue'
import DatasetConfigsPanel from './components/DatasetConfigsPanel.vue'
import DatasetSchemaPanel from './DatasetSchemaPanel.vue'
import DatasetProfilePanel from './DatasetProfilePanel.vue'
import DatasetQualityRules from './DatasetQualityRules.vue'
import DatasetSliceManager from './DatasetSliceManager.vue'
import { trainingRouteParam } from './utils/routeParams.ts'
import { canonicalUuid } from './utils/uuid.ts'
import { formatDateTime, formatSize } from './composables/useFormatting.ts'

interface DatasetBranchSummary {
  id: string
  name: string
  head_version_id?: string | null
  is_locked?: boolean
  created_at?: string | null
}

interface DatasetTagItem {
  id: string
  dataset_id: string
  version_id: string
  name: string
  message?: string
  is_locked?: boolean
  created_by_id?: number
  created_at?: string | null
}

interface DatasetDetailItem {
  id: string
  project_id: string
  name: string
  archived: boolean
  created_at?: string | null
  default_branch?: DatasetBranchSummary | null
  tags?: DatasetTagItem[]
  counts?: { branches?: number; versions?: number; tags?: number }
  total_size_bytes?: number
  latest_version_id?: string
  latest_version_number?: string
  latest_file_count?: number
  latest_sample_count?: number | null
  latest_created_by_name?: string
  recent_versions?: DatasetVersionItem[]
}

interface DatasetVersionItem {
  id: string
  version: string
  branch_id?: string
  total_size_bytes?: number
  file_count?: number
  sample_count?: number | null
  content_hash?: string
  source_uri?: string
  created_by_name?: string
  created_at?: string | null
}

interface OverviewFileItem {
  path: string
  type: 'file' | 'dir'
  size_bytes: number
  blob_hash?: string
  mime_type: string
  created_at?: string | null
}

interface ConsumptionProfileItem {
  id: string
  template_id: string
  display_name: string
  data_entry_path: string
}

interface ListResponse<TItem> {
  total?: number
  files?: number
  formats?: Array<{ extension: string; mime_type?: string; count: number }>
  images?: OverviewFileItem[]
  list?: TItem[]
}

interface SelectOption {
  title: string
  value: string
}

interface FilesBrowserExpose {
  navigateToTarget: (targetPath: string, isDir?: boolean) => void
  allowNavigation?: () => Promise<boolean>
}

const governanceTabs = ['schema', 'profile', 'quality', 'slices'] as const
type GovernanceTab = typeof governanceTabs[number]
type DetailTab = 'overview' | 'files' | 'versions' | GovernanceTab | 'tags' | 'configs'

function normalizeDetailTab(value: unknown): DetailTab {
  return accessibleDatasetTab(value, true)
}

interface ThumbnailItem {
  path: string
  sizeBytes: number
  url: string
  loading: boolean
  failed: boolean
}

const route = useRoute()
const router = useRouter()
const { apiCall, httpClient, hasPermission, showSuccess } = useTrainingApi()
const { t } = useTrainingI18n()

const dataset = ref<DatasetDetailItem | null>(null)
const projectName = ref('')
const projectRole = ref('')
const canEditProjectFiles = computed(() => ['superuser', 'owner', 'admin', 'developer'].includes(projectRole.value))
const branches = ref<DatasetBranchSummary[]>([])
const branchesVerified = ref(false)
const tags = ref<DatasetTagItem[]>([])
const loading = ref(false)
const loadError = ref('')
const versionsLoadError = ref('')
const overviewFilesError = ref('')
const uploadDialog = ref(false)
const sourceUpdateDialog = ref(false)
const sourceUpdateSeed = ref<DatasetImportEditSeed | null>(null)
function openSourceUpdate(seed: DatasetImportEditSeed) {
  sourceUpdateSeed.value = seed
  sourceUpdateDialog.value = true
}
function onSourceUpdateSubmitted(result: { provider?: string; run_id?: string; job?: { id?: string }; id?: string }) {
  sourceUpdateDialog.value = false
  showSuccess(t('training_core.datasetDetail.importSource.submitted', '更新任务已提交，可在数据集列表查看进度'))
  if (projectId.value) {
    const provider = result.provider || sourceUpdateSeed.value?.provider || ''
    const id = result.run_id || result.job?.id || result.id || ''
    void router.push({ path: `/plugins/training-core/projects/${projectId.value}/datasets`, query: id ? { importProvider: provider, importRunId: id } : {} })
  }
}
const mergeDialog = ref(false)
const selectedBranchId = ref('')
const selectedVersionId = ref('')
const detailTab = ref<DetailTab>(normalizeDetailTab(route.query.governanceTab || route.query.tab))
const versionsRefreshKey = ref(0)
const versions = ref<DatasetVersionItem[]>([])
let versionLoadSerial = 0
let detailLoadSerial = 0
let overviewFilesSerial = 0
let consumptionProfilesSerial = 0
const overviewFileCount = ref(0)
const overviewRootTotal = ref(0)
const customRootTotal = ref(0)
const overviewFiles = ref<OverviewFileItem[]>([])
const overviewFormats = ref<ListResponse<OverviewFileItem>['formats']>()
const overviewImages = ref<OverviewFileItem[]>()
const overviewFilesLoading = ref(false)
const thumbnails = ref<ThumbnailItem[]>([])
const thumbnailLoadToken = ref(0)

const overviewReadmeText = ref<string | null>(null)
const overviewReadmeLoading = ref(false)
let overviewReadmeToken = 0

const consumptionProfiles = ref<ConsumptionProfileItem[]>([])
const copiedRepoId = ref(false)
const copiedSnippet = ref(false)

const filesBrowserRef = ref<FilesBrowserExpose | null>(null)
const removeDraftRouteGuard = typeof router.beforeEach === 'function' ? router.beforeEach(async () => {
  if (detailTab.value === 'files' && filesBrowserRef.value?.allowNavigation) return filesBrowserRef.value.allowNavigation()
  return true
}) : undefined
const customBrowserVersionId = ref('')
const customBrowserLoadedVersionId = ref('')
const customBrowserFiles = ref<RepoFileEntry[]>([])
const customBrowserFilesLoading = ref(false)
const customBrowserFilesError = ref('')
let customBrowserToken = 0

const datasetId = computed(() => trainingRouteParam(route, 'datasetId'))
const projectId = computed(() => String(dataset.value?.project_id || route.query.projectId || ''))
const requestedVersionId = computed(() => {
  const raw = route.query.versionId
  return String((Array.isArray(raw) ? raw[0] : raw) || '').trim()
})
const appliedRequestedVersionId = ref('')
const { goBack } = useTrainingPageBack({
  fallback: () => projectId.value
    ? `/plugins/training-core/projects/${projectId.value}/datasets`
    : '/plugins/training-core/projects',
  excludeBackPatterns: () => datasetId.value
    ? [`/plugins/training-core/datasets/${datasetId.value}/`]
    : [],
})
const canWrite = computed(() => hasPermission('plugin.training-core.dataset.write'))
const canAdminDataset = computed(() => hasPermission('plugin.training-core.dataset.admin'))
const canReadGovernance = computed(() => hasPermission('plugin.training-core.dataset.governance.read'))
const canWriteGovernance = computed(() => hasPermission('plugin.training-core.dataset.governance.write'))
const isGovernanceTab = computed(() => governanceTabs.some(tab => tab === detailTab.value))
const governanceTabTitle = computed(() => governanceTabLabel(detailTab.value))
const governanceComponent = computed(() => {
  switch (detailTab.value) {
    case 'profile': return DatasetProfilePanel
    case 'quality': return DatasetQualityRules
    case 'slices': return DatasetSliceManager
    case 'schema': return DatasetSchemaPanel
    default: return DatasetSchemaPanel
  }
})

function governanceTabLabel(tab: string): string {
  switch (tab) {
    case 'schema': return t('training_core.datasetDetail.tabs.schema', 'Schema')
    case 'profile': return t('training_core.datasetDetail.tabs.profile', 'Profile')
    case 'quality': return t('training_core.datasetDetail.tabs.quality', '质量')
    case 'slices': return t('training_core.datasetDetail.tabs.slices', 'Slice')
    default: return t('training_core.datasetDetail.tabs.overview', '概览')
  }
}

function governanceTabIcon(tab: string): string {
  switch (tab) {
    case 'schema': return 'mdi-table-headers-eye'
    case 'profile': return 'mdi-chart-bar'
    case 'quality': return 'mdi-check-decagram-outline'
    case 'slices': return 'mdi-scissors-cutting'
    default: return 'mdi-shield-check-outline'
  }
}

function formatSampleCount(value: number | null | undefined): string {
  if (!latestVersion.value && (value === null || value === undefined)) {
    return t('training_core.common.empty', '-')
  }
  if (value === null || value === undefined || !Number.isInteger(value) || value < 0) {
    return t('training_core.datasetDetail.stats.sampleCountUnavailable', '未统计')
  }
  return new Intl.NumberFormat().format(value)
}

function sampleCountUnit(value: number | null | undefined): string {
  if (!latestVersion.value && (value === null || value === undefined)) {
    return t('training_core.datasetDetail.stats.sampleCountUploadHint', '上传版本后统计')
  }
  return value === null || value === undefined || !Number.isInteger(value) || value < 0
    ? t('training_core.datasetDetail.stats.sampleCountUnavailableHint', '需要完成数据画像')
    : t('training_core.datasetDetail.stats.sampleCountUnit', '个样本')
}

function findVersion(candidate: string): DatasetVersionItem | undefined {
  const normalized = canonicalUuid(candidate)
  return versions.value.find(version => canonicalUuid(version.id) === normalized)
}

const selectedBranch = computed(() => branches.value.find(branch => branch.id === selectedBranchId.value) || null)
const isDefaultBranchSelected = computed(() => selectedBranchId.value === String(dataset.value?.default_branch?.id || ''))
const selectedBranchHeadVersionId = computed(() => {
  const selectedHead = selectedBranch.value?.head_version_id
  if (selectedHead) return String(selectedHead)
  return isDefaultBranchSelected.value ? String(dataset.value?.default_branch?.head_version_id || '') : ''
})
const latestVersion = computed<DatasetVersionItem | null>(() => {
  const selectedHeadVersion = findVersion(selectedBranchHeadVersionId.value)
  if (selectedHeadVersion) return selectedHeadVersion
  // 旧数据可能在引入 DatasetBranch 前已有不可变版本。只有完全没有选中
  // 分支事实时才按历史行为回退；已选择的无 head 分支不能泄露其他分支内容。
  return !selectedBranchId.value && !selectedBranch.value ? versions.value[0] || null : null
})
const latestCreatorInitial = computed(() => {
  const name = (latestVersion.value?.created_by_name || selectedVersionCreatedByName.value || 'D').trim()
  return (name[0] || 'D').toUpperCase()
})
const selectedVersionFileCount = computed(() => latestVersion.value?.file_count
  ?? (isDefaultBranchSelected.value ? dataset.value?.latest_file_count : undefined))
const selectedVersionSampleCount = computed(() => latestVersion.value?.sample_count
  ?? (isDefaultBranchSelected.value ? dataset.value?.latest_sample_count : undefined))
const selectedVersionCreatedByName = computed(() => latestVersion.value?.created_by_name
  ?? (isDefaultBranchSelected.value ? dataset.value?.latest_created_by_name : undefined))
const versionOptions = computed<SelectOption[]>(() => versions.value.map((version) => ({
  title: `${version.version}${version.created_at ? ` · ${formatDateTime(version.created_at)}` : ''}`,
  value: version.id,
})))
const selectedVersionLabel = computed(() => versions.value.find(version => version.id === selectedVersionId.value)?.version || t('training_core.datasetGovernance.currentVersion', '当前版本'))

const rootTreePreviewEntries = computed(() => {
  const dirs = new Map<string, { path: string; name: string; type: 'dir'; size_bytes: number; mime_type: string }>()
  const files: Array<{ path: string; name: string; type: 'file'; size_bytes: number; mime_type: string }> = []
  for (const item of overviewFiles.value) {
    const clean = item.path.replace(/^\/+/, '') + (item.type === 'dir' && !item.path.endsWith('/') ? '/' : '')
    if (!clean) continue
    const slash = clean.indexOf('/')
    if (slash > 0) {
      const folder = clean.slice(0, slash)
      const folderPath = `${folder}/`
      if (!dirs.has(folderPath)) {
        dirs.set(folderPath, { path: folderPath, name: folder, type: 'dir', size_bytes: 0, mime_type: '' })
      }
      continue
    }
    files.push({
      path: clean,
      name: clean,
      type: 'file',
      size_bytes: item.size_bytes,
      mime_type: item.mime_type,
    })
  }
  const sortedDirs = [...dirs.values()].sort((a, b) => a.name.localeCompare(b.name))
  const sortedFiles = files.sort((a, b) => a.name.localeCompare(b.name))
  return [...sortedDirs, ...sortedFiles].slice(0, 8)
})

const formatDistribution = computed(() => {
  const counts = new Map<string, number>()
  if (overviewFormats.value !== undefined) {
    for (const item of overviewFormats.value) {
      if (!Number.isInteger(item.count) || item.count < 0) continue
      const label = presentDatasetFile(item.extension ? 'file.' + item.extension : '', item.mime_type || '', false).formatLabel
      counts.set(label, (counts.get(label) || 0) + item.count)
    }
  } else {
    // Compatibility with older servers: never infer a whole-version distribution from a partial root page.
    if (overviewFiles.value.some(item => item.type === 'dir') || overviewRootTotal.value > overviewFiles.value.length) return []
    for (const item of overviewFiles.value) {
      const label = presentDatasetFile(item.path, item.mime_type, false).formatLabel
      counts.set(label, (counts.get(label) || 0) + 1)
    }
  }
  return [...counts.entries()]
    .map(([label, count]) => ({ label, count }))
    .sort((a, b) => b.count - a.count || a.label.localeCompare(b.label))
    .slice(0, 6)
})

const rootReadmeEntry = computed(() => findReadmeEntry(overviewFiles.value, ''))

const datasetUsageSnippet = computed(() => {
  const vid = latestVersion.value?.id || ''
  const vname = latestVersion.value?.version || 'latest'
  const slug = dataset.value?.name || 'dataset'
  return [
    `# ${slug} (${vname})`,
    `DATASET_ID="${datasetId.value}"`,
    `DATASET_VERSION_ID="${vid}"`,
  ].join('\n')
})

const unresolvedBrowserLink = computed(() => Boolean(
  requestedVersionId.value && requestedVersionId.value !== appliedRequestedVersionId.value
  && !findVersion(requestedVersionId.value),
))
const activeBrowserVersionId = computed(() => {
  if (unresolvedBrowserLink.value) return ''
  const custom = customBrowserVersionId.value
  if (custom && findVersion(custom)) return custom
  return latestVersion.value?.id || ''
})
const activeBrowserVersion = computed(() => findVersion(activeBrowserVersionId.value) || null)
const usingCustomBrowserVersion = computed(() => Boolean(activeBrowserVersionId.value && activeBrowserVersionId.value !== latestVersion.value?.id))
const activeBrowserFiles = computed<RepoFileEntry[]>(() => unresolvedBrowserLink.value ? [] : usingCustomBrowserVersion.value ? customBrowserFiles.value : overviewFiles.value)
const activeBrowserFilesLoading = computed(() => unresolvedBrowserLink.value ? loading.value : usingCustomBrowserVersion.value ? customBrowserFilesLoading.value : overviewFilesLoading.value)
const activeBrowserFilesError = computed(() => unresolvedBrowserLink.value
  ? (versionsLoadError.value || t('training_core.datasetVersions.errors.linkUnavailable', '指定版本不存在或无权访问。'))
  : usingCustomBrowserVersion.value ? customBrowserFilesError.value : overviewFilesError.value)

function overviewEntryPresentation(entry: { path: string; type: 'dir' | 'file'; mime_type: string }) {
  return presentDatasetFile(entry.path, entry.mime_type, entry.type === 'dir')
}

async function load(): Promise<void> {
  const targetDatasetId = datasetId.value
  const serial = ++detailLoadSerial
  const current = () => serial === detailLoadSerial && datasetId.value === targetDatasetId
  if (!targetDatasetId) return
  loading.value = true
  loadError.value = ''
  try {
    const detail = await apiCall<DatasetDetailItem>(
      c => c.get<DatasetDetailItem>(trainingEndpoints.datasets.detail(targetDatasetId)),
      { silent: true },
    )
    if (!current()) return
    dataset.value = detail ?? null
    tags.value = detail?.tags ?? []
    branches.value = []
    branchesVerified.value = false
    selectedBranchId.value = selectedBranchId.value || String(detail?.default_branch?.id || '')
    const projectRequest = detail?.project_id
      ? apiCall<{ name?: string; current_user_role?: string } | null>(
          c => c.get<{ name?: string; current_user_role?: string }>(trainingEndpoints.projects.detail(detail.project_id)),
          { silent: true },
        ).catch(() => null)
      : Promise.resolve(null)
    // 分支列表必须随详情一起重新拉取：面板内建/锁/删分支后 @changed 触发本函数，
    // 若只重置为 [] 不重拉，tags Tab 分支区会一直停留在旧状态（甚至空列表），
    // 概览的合并入口与分支计数也会随之失真。
    const branchesRequest = apiCall<ListResponse<DatasetBranchSummary>>(
      c => c.get<ListResponse<DatasetBranchSummary>>(trainingEndpoints.datasets.branches(targetDatasetId)),
      { silent: true },
    ).catch(() => null)
    const [projectResp, , branchesResp] = await Promise.all([projectRequest, loadVersions(detail), branchesRequest])
    if (!current()) return
    projectName.value = typeof projectResp?.name === 'string' ? projectResp.name : ''
    projectRole.value = typeof projectResp?.current_user_role === 'string' ? projectResp.current_user_role : ''
    branchesVerified.value = Array.isArray(branchesResp?.list)
    branches.value = branchesVerified.value ? branchesResp!.list! : []
    if (!branches.value.some(branch => branch.id === selectedBranchId.value)) {
      selectedBranchId.value = String(detail?.default_branch?.id || branches.value[0]?.id || '')
    }
    await loadOverviewFiles()
    if (!current()) return
    await Promise.all([loadThumbnails(), loadOverviewReadme(), loadConsumptionProfiles()])
  } catch (err: unknown) {
    if (!current()) return
    dataset.value = null
    projectName.value = ''
    projectRole.value = ''
    tags.value = []
    branches.value = []
    versions.value = []
    selectedVersionId.value = ''
    overviewFiles.value = []
    overviewFormats.value = undefined
    overviewImages.value = undefined
    overviewRootTotal.value = overviewFileCount.value = 0
    thumbnails.value = []
    overviewReadmeText.value = null
    consumptionProfiles.value = []
    loadError.value = trainingApiErrorStatus(err) === 403
      ? t('training_core.datasetDetail.errors.forbidden', '无权访问该数据集。')
      : t('training_core.datasetDetail.errors.loadFailed', '数据集详情加载失败，请稍后重试')
  } finally {
    if (current()) loading.value = false
  }
}

function onBranchesLoaded(nextBranches: DatasetBranchSummary[]): void {
  branchesVerified.value = true
  branches.value = nextBranches
  if (branches.value.some(branch => branch.id === selectedBranchId.value)) return
  selectedBranchId.value = String(dataset.value?.default_branch?.id || branches.value[0]?.id || '')
}

async function loadOverviewFiles(): Promise<void> {
  const serial = ++overviewFilesSerial
  const versionId = latestVersion.value?.id
  const targetDatasetId = datasetId.value
  const targetProjectId = projectId.value
  const current = () => serial === overviewFilesSerial
    && datasetId.value === targetDatasetId && projectId.value === targetProjectId
    && latestVersion.value?.id === versionId
  if (!targetProjectId || !targetDatasetId || !versionId) {
    overviewFiles.value = []
    overviewFormats.value = undefined
    overviewImages.value = undefined
    overviewRootTotal.value = overviewFileCount.value = 0
    overviewFilesLoading.value = false
    return
  }
  overviewFilesLoading.value = true
  overviewFilesError.value = ''
  try {
    const response = await apiCall<ListResponse<OverviewFileItem>>(
      c => c.get<ListResponse<OverviewFileItem>>(
        trainingEndpoints.datasets.versionTree(targetProjectId, targetDatasetId, versionId),
        { params: { prefix: '', recursive: false, page: 1, page_size: 200, summary: true, overview: true } },
      ),
      { silent: true },
    )
    if (!current()) return
    overviewFiles.value = response?.list || []
    overviewFormats.value = Array.isArray(response?.formats) ? response.formats : undefined
    overviewImages.value = Array.isArray(response?.images) ? response.images : undefined
    overviewRootTotal.value = response?.total ?? overviewFiles.value.length
    overviewFileCount.value = response?.files ?? overviewFiles.value.length
  } catch {
    if (!current()) return
    overviewFiles.value = []
    overviewFormats.value = undefined
    overviewImages.value = undefined
    overviewRootTotal.value = overviewFileCount.value = 0
    overviewFilesError.value = t('training_core.datasetDetail.errors.filesLoadFailed', '文件索引加载失败，请重试')
  } finally {
    if (current()) overviewFilesLoading.value = false
  }
}

async function loadOverviewReadme(): Promise<void> {
  const token = ++overviewReadmeToken
  const versionId = latestVersion.value?.id
  const entry = rootReadmeEntry.value
  if (!entry || !versionId || !projectId.value || !datasetId.value || !httpClient) {
    overviewReadmeText.value = null
    overviewReadmeLoading.value = false
    return
  }
  overviewReadmeLoading.value = true
  try {
    const result = await fetchDatasetFileBlob(httpClient, projectId.value, datasetId.value, versionId, entry.path)
    if (token !== overviewReadmeToken) return
    if (result) {
      const text = new TextDecoder().decode(await result.blob.slice(0, 128 * 1024).arrayBuffer())
      if (token === overviewReadmeToken) overviewReadmeText.value = text
    } else {
      overviewReadmeText.value = null
    }
  } catch {
    if (token === overviewReadmeToken) overviewReadmeText.value = null
  } finally {
    if (token === overviewReadmeToken) overviewReadmeLoading.value = false
  }
}

async function loadConsumptionProfiles(): Promise<void> {
  const serial = ++consumptionProfilesSerial
  const versionId = latestVersion.value?.id
  const targetDatasetId = datasetId.value
  const targetProjectId = projectId.value
  const current = () => serial === consumptionProfilesSerial
    && datasetId.value === targetDatasetId && projectId.value === targetProjectId
    && latestVersion.value?.id === versionId
  if (!targetDatasetId || !versionId || !httpClient) {
    consumptionProfiles.value = []
    return
  }
  try {
    const response = await apiCall<ListResponse<ConsumptionProfileItem>>(
      c => c.get<ListResponse<ConsumptionProfileItem>>(trainingEndpoints.datasets.consumptionProfiles(targetDatasetId, versionId)),
      { silent: true },
    )
    if (current()) consumptionProfiles.value = response?.list || []
  } catch {
    if (current()) consumptionProfiles.value = []
  }
}

async function loadCustomBrowserFiles(versionId: string): Promise<void> {
  const token = ++customBrowserToken
  const targetDatasetId = datasetId.value
  const targetProjectId = projectId.value
  if (!targetProjectId || !targetDatasetId || !versionId) {
    customBrowserFiles.value = []
    customBrowserLoadedVersionId.value = ''
    return
  }
  if (customBrowserLoadedVersionId.value !== versionId) {
    customBrowserFiles.value = []
  }
  customBrowserFilesLoading.value = true
  customBrowserFilesError.value = ''
  try {
    const response = await apiCall<ListResponse<RepoFileEntry>>(
      c => c.get<ListResponse<RepoFileEntry>>(
        trainingEndpoints.datasets.versionTree(targetProjectId, targetDatasetId, versionId),
        { params: { prefix: '', recursive: false, page: 1, page_size: 200 } },
      ),
      { silent: true },
    )
    if (token !== customBrowserToken || datasetId.value !== targetDatasetId) return
    customBrowserFiles.value = response?.list || []
    customRootTotal.value = response?.total ?? customBrowserFiles.value.length
    customBrowserLoadedVersionId.value = versionId
  } catch {
    if (token === customBrowserToken && datasetId.value === targetDatasetId) {
      customBrowserFiles.value = []
      customBrowserLoadedVersionId.value = ''
      customBrowserFilesError.value = t('training_core.datasetDetail.errors.filesLoadFailed', '文件索引加载失败，请重试')
    }
  } finally {
    if (token === customBrowserToken) customBrowserFilesLoading.value = false
  }
}

function onBrowserVersionChange(nextVersionId: string): void {
  if (nextVersionId && findVersion(nextVersionId)) appliedRequestedVersionId.value = requestedVersionId.value
  customBrowserVersionId.value = nextVersionId
  customBrowserFilesError.value = ''
  if (nextVersionId && nextVersionId !== latestVersion.value?.id) {
    void loadCustomBrowserFiles(nextVersionId)
  } else {
    ++customBrowserToken
    customBrowserFilesLoading.value = false
  }
}

function refreshBrowserFiles(): void {
  if (usingCustomBrowserVersion.value) {
    void loadCustomBrowserFiles(activeBrowserVersionId.value)
  } else {
    void retryOverviewFiles()
  }
}

async function openInRepoFiles(targetPath: string, isDir: boolean): Promise<void> {
  customBrowserVersionId.value = ''
  detailTab.value = 'files'
  await nextTick()
  filesBrowserRef.value?.navigateToTarget(targetPath, isDir)
}

function selectBranchAndBrowse(branchId: string): void {
  selectedBranchId.value = branchId
  customBrowserVersionId.value = ''
  detailTab.value = 'files'
}

function browsePinnedVersion(versionId: string): void {
  customBrowserVersionId.value = versionId
  detailTab.value = 'files'
  if (versionId && versionId !== latestVersion.value?.id) {
    void loadCustomBrowserFiles(versionId)
  }
}

async function loadVersions(detail: DatasetDetailItem | null): Promise<void> {
  const serial = ++versionLoadSerial
  versionsLoadError.value = ''
  if (!detail?.project_id || !datasetId.value) {
    versions.value = []
    selectedVersionId.value = ''
    return
  }
  try {
    const response = await loadDatasetVersions(apiCall, detail.project_id, datasetId.value, () => serial === versionLoadSerial)
    if (serial !== versionLoadSerial) return
    applyVersions(response)
  } catch {
    if (serial !== versionLoadSerial) return
    versions.value = []
    selectedVersionId.value = String(detail.default_branch?.head_version_id || '')
    versionsLoadError.value = t('training_core.datasetDetail.errors.versionsLoadFailed', '版本历史加载失败，请重试')
  }
}

function applyVersions(nextVersions: DatasetVersionItem[]): void {
  versions.value = nextVersions
  versionsLoadError.value = ''
  const defaultHeadId = String(dataset.value?.default_branch?.head_version_id || '')
  const shouldApplyRequested = Boolean(
    requestedVersionId.value && requestedVersionId.value !== appliedRequestedVersionId.value,
  )
  const matchedRequested = shouldApplyRequested ? findVersion(requestedVersionId.value) : undefined
  selectedVersionId.value = matchedRequested?.id
    || findVersion(selectedVersionId.value)?.id
    || findVersion(defaultHeadId)?.id || versions.value[0]?.id || ''
  if (matchedRequested) {
    appliedRequestedVersionId.value = requestedVersionId.value
    customBrowserVersionId.value = matchedRequested.id
    customBrowserFilesError.value = ''
    if (detailTab.value === 'files' && matchedRequested.id !== latestVersion.value?.id) {
      void loadCustomBrowserFiles(matchedRequested.id)
    }
  }
}

async function onVersionsLoaded(nextVersions: DatasetVersionItem[]): Promise<void> {
  const previousVersion = latestVersion.value?.id
  const wasUnavailable = Boolean(versionsLoadError.value)
  ++versionLoadSerial
  applyVersions(nextVersions)
  if (wasUnavailable || previousVersion !== latestVersion.value?.id) {
    await loadOverviewFiles()
    await Promise.all([loadThumbnails(), loadOverviewReadme()])
  }
}

async function retryOverviewFiles(): Promise<void> {
  await loadOverviewFiles()
  await Promise.all([loadThumbnails(), loadOverviewReadme()])
}

function formatSelectedVersionSize(): string {
  const size = latestVersion.value?.total_size_bytes
    ?? (isDefaultBranchSelected.value ? dataset.value?.total_size_bytes : undefined)
  return typeof size === 'number' && Number.isFinite(size) && size >= 0
    ? formatSize(size)
    : t('training_core.common.empty', '-')
}

/** 概览卡图片缩略图：仅对最新版本的图片文件拉取预签名 blob，失败回退为文件图标。 */
async function loadThumbnails(): Promise<void> {
  const token = ++thumbnailLoadToken.value
  const versionId = latestVersion.value?.id
  const images = (overviewImages.value ?? overviewFiles.value)
    .filter((file) => file.type === 'file' && (file.mime_type || '').startsWith('image/'))
    .slice(0, 5)
  const staleUrls = thumbnails.value.map((item) => item.url).filter(Boolean)
  thumbnails.value = images.map((file) => ({
    path: file.path,
    sizeBytes: file.size_bytes,
    url: '',
    loading: Boolean(versionId && projectId.value && datasetId.value),
    failed: false,
  }))
  staleUrls.forEach((url) => URL.revokeObjectURL(url))
  if (!versionId || !projectId.value || !datasetId.value || !httpClient) return
  await Promise.all(thumbnails.value.map(async (item) => {
    if (token !== thumbnailLoadToken.value) return
    try {
      const result = await fetchDatasetFileBlob(httpClient, projectId.value, datasetId.value, versionId, item.path)
      if (token !== thumbnailLoadToken.value) return
      if (result) {
        item.url = URL.createObjectURL(result.blob)
      } else {
        item.failed = true
      }
    } catch {
      if (token === thumbnailLoadToken.value) item.failed = true
    } finally {
      if (token === thumbnailLoadToken.value) item.loading = false
    }
  }))
}

function fileNameOf(path: string): string {
  return path.split('/').pop() || path
}

async function onFileEdited(result: { id: string; branch_id?: string; version?: string }, path: string) {
  if (!result.id) return
  const currentDataset = datasetId.value
  if (result.branch_id) selectedBranchId.value = result.branch_id
  customBrowserVersionId.value = ''
  versionsRefreshKey.value += 1
  await load()
  if (datasetId.value !== currentDataset || detailTab.value !== 'files') return
  if (latestVersion.value?.id !== result.id && findVersion(result.id)) {
    customBrowserVersionId.value = result.id
    await loadCustomBrowserFiles(result.id)
  }
  await nextTick()
  filesBrowserRef.value?.navigateToTarget(path)
}
function onUploadCommitted(): void {
  uploadDialog.value = false
  mergeDialog.value = false
  versionsRefreshKey.value += 1
  void load()
}

function openResourceExplorer(versionId = latestVersion.value?.id, filePath = ''): void {
  if (!datasetId.value) return
  const query: Record<string, string> = {}
  if (projectId.value) query.projectId = projectId.value
  if (versionId) query.versionId = versionId
  if (filePath) query.path = filePath
  void router.push({ path: `/plugins/training-core/datasets/${datasetId.value}/resources`, query })
}

function openCompare(): void {
  if (!datasetId.value) return
  const query: Record<string, string> = {}
  if (projectId.value) query.projectId = projectId.value
  if (latestVersion.value?.id) query.versionId = latestVersion.value.id
  void router.push({ path: `/plugins/training-core/datasets/${datasetId.value}/compare`, query })
}

async function switchDetailTab(value: unknown) {
  const next = accessibleDatasetTab(value, canReadGovernance.value)
  if (next === detailTab.value) return
  if (detailTab.value === 'files' && filesBrowserRef.value?.allowNavigation && !await filesBrowserRef.value.allowNavigation()) return
  detailTab.value = next
}
function openGovernance(): void { void switchDetailTab('schema') }

function openLineage(): void {
  const versionId = latestVersion.value?.id
  if (!projectId.value || !versionId) return
  void router.push({
    path: `/plugins/training-core/projects/${projectId.value}/lineage`,
    query: { scope: 'dataset_version', sourceId: versionId },
  })
}

async function copyLatestVersionId(): Promise<void> {
  const versionId = latestVersion.value?.id
  if (!versionId) return
  try {
    await navigator.clipboard?.writeText(versionId)
    showSuccess(t('training_core.datasetDetail.actions.copiedVersionId', '已复制最新版本 ID'))
  } catch { /* clipboard is optional */ }
}

async function copyLatestContentHash(): Promise<void> {
  const hash = latestVersion.value?.content_hash
  if (!hash) return
  try {
    await navigator.clipboard?.writeText(hash)
    showSuccess(t('training_core.datasetVersions.messages.hashCopied', '已复制完整内容哈希'))
  } catch { /* clipboard is optional */ }
}

async function copyRepoIdentifier(): Promise<void> {
  if (!dataset.value?.id || !navigator.clipboard) return
  try {
    await navigator.clipboard.writeText(dataset.value.id)
    copiedRepoId.value = true
    showSuccess(t('training_core.datasetDetail.actions.copiedDatasetId', '已复制数据集 ID'))
    setTimeout(() => { copiedRepoId.value = false }, 1800)
  } catch { /* clipboard is optional */ }
}

async function copyUsageSnippet(): Promise<void> {
  if (!navigator.clipboard) return
  try {
    await navigator.clipboard.writeText(datasetUsageSnippet.value)
    copiedSnippet.value = true
    showSuccess(t('training_core.common.actions.copied', '已复制'))
    setTimeout(() => { copiedSnippet.value = false }, 1800)
  } catch { /* clipboard is optional */ }
}

function revokeThumbnailUrls(): void {
  thumbnails.value.forEach((item) => {
    if (item.url) URL.revokeObjectURL(item.url)
  })
}

onMounted(load)
onBeforeUnmount(() => {
  removeDraftRouteGuard?.()
  ++detailLoadSerial
  ++overviewFilesSerial
  ++consumptionProfilesSerial
  ++versionLoadSerial
  ++thumbnailLoadToken.value
  ++overviewReadmeToken
  ++customBrowserToken
  revokeThumbnailUrls()
})

watch(datasetId, (nextId, prevId) => {
  if (nextId === prevId) return
  ++detailLoadSerial
  ++overviewFilesSerial
  ++consumptionProfilesSerial
  ++versionLoadSerial
  ++thumbnailLoadToken.value
  ++overviewReadmeToken
  ++customBrowserToken
  loading.value = true
  dataset.value = null
  projectName.value = ''
  projectRole.value = ''
  tags.value = []
  branches.value = []
  branchesVerified.value = false
  overviewFilesError.value = ''
  overviewFilesLoading.value = false
  revokeThumbnailUrls()
  thumbnails.value = []
  overviewReadmeText.value = null
  overviewReadmeLoading.value = false
  consumptionProfiles.value = []
  sourceUpdateDialog.value = false
  sourceUpdateSeed.value = null
  appliedRequestedVersionId.value = ''
  selectedBranchId.value = ''
  selectedVersionId.value = ''
  versions.value = []
  overviewFiles.value = []
  overviewFormats.value = undefined
  overviewImages.value = undefined
  overviewRootTotal.value = overviewFileCount.value = 0
  customBrowserVersionId.value = ''
  customBrowserLoadedVersionId.value = ''
  customBrowserFiles.value = []
  customBrowserFilesLoading.value = false
  customBrowserFilesError.value = ''
  void load()
})
watch(selectedBranchId, async (branchId, previousBranchId) => {
  sourceUpdateDialog.value = false; sourceUpdateSeed.value = null
  if (!branchId || !previousBranchId || branchId === previousBranchId) return
  ++customBrowserToken
  customBrowserVersionId.value = ''
  customBrowserLoadedVersionId.value = ''
  customBrowserFilesLoading.value = false
  customBrowserFilesError.value = ''
  selectedVersionId.value = latestVersion.value?.id || ''
  const targetDatasetId = datasetId.value
  ++overviewReadmeToken
  ++thumbnailLoadToken.value
  ++consumptionProfilesSerial
  overviewFiles.value = []
  overviewFormats.value = undefined
  overviewImages.value = undefined
  overviewRootTotal.value = overviewFileCount.value = 0
  overviewReadmeText.value = null
  overviewReadmeLoading.value = false
  revokeThumbnailUrls()
  thumbnails.value = []
  consumptionProfiles.value = []
  await loadOverviewFiles()
  if (datasetId.value !== targetDatasetId || selectedBranchId.value !== branchId) return
  await Promise.all([loadThumbnails(), loadOverviewReadme(), loadConsumptionProfiles()])
})

watch(() => [route.query.tab, route.query.governanceTab], ([tab, governance]) => {
  const nextTab = accessibleDatasetTab(governance || tab, canReadGovernance.value)
  if (detailTab.value !== nextTab) detailTab.value = nextTab
})
watch(requestedVersionId, nextVersionId => {
  if (!nextVersionId) {
    appliedRequestedVersionId.value = ''
    return
  }
  const matched = findVersion(nextVersionId)
  if (!matched) {
    appliedRequestedVersionId.value = ''
    ++customBrowserToken
    customBrowserVersionId.value = ''
    customBrowserLoadedVersionId.value = ''
    customBrowserFiles.value = []
    customBrowserFilesLoading.value = false
    customBrowserFilesError.value = ''
    return
  }
  appliedRequestedVersionId.value = nextVersionId
  selectedVersionId.value = matched.id
  customBrowserVersionId.value = matched.id
  customBrowserFilesError.value = ''
  if (detailTab.value === 'files' && matched.id !== latestVersion.value?.id) {
    void loadCustomBrowserFiles(matched.id)
  }
})
watch(detailTab, nextTab => {
  if (
    nextTab === 'files'
    && usingCustomBrowserVersion.value
    && !customBrowserFilesLoading.value
    && customBrowserLoadedVersionId.value !== activeBrowserVersionId.value
    && !customBrowserFilesError.value
  ) {
    void loadCustomBrowserFiles(activeBrowserVersionId.value)
  }
})
watch(canReadGovernance, allowed => {
  const nextTab = accessibleDatasetTab(detailTab.value, allowed)
  if (detailTab.value !== nextTab) detailTab.value = nextTab
}, { immediate: true })
</script>

<style scoped>
.dataset-detail {
  min-height: 0;
  margin: 0;
  padding: 0;
  background: transparent;
}

.dataset-detail__breadcrumb {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 4px;
  margin-bottom: 12px;
  color: rgba(var(--v-theme-on-surface), 0.62);
  font-size: 13px;
}

.dataset-detail__breadcrumb button {
  padding: 0;
  border: 0;
  background: transparent;
  color: rgb(var(--v-theme-primary));
  cursor: pointer;
}

.dataset-detail__breadcrumb button:hover {
  text-decoration: underline;
}

.dataset-detail__loading-state {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 12px;
  min-height: 220px;
  color: rgba(var(--v-theme-on-surface), 0.65);
}

.dataset-detail__hero {
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.16));
  border-radius: 10px;
  background: rgb(var(--v-theme-surface));
  overflow: hidden;
}

.dataset-detail__header {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 14px 20px;
  padding: 18px 20px 14px;
}

.dataset-detail__identity {
  display: flex;
  align-items: center;
  gap: 12px;
  min-width: 0;
  flex: 1 1 320px;
}

.dataset-detail__back {
  flex: 0 0 auto;
}

.dataset-detail__repo-icon {
  flex: 0 0 auto;
  width: 40px;
  height: 40px;
  border-radius: 10px;
  background: rgba(var(--v-theme-primary), 0.1);
  display: flex;
  align-items: center;
  justify-content: center;
}

.dataset-detail__title-block {
  min-width: 0;
  flex: 1 1 auto;
}

.dataset-detail__repo-line {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  min-width: 0;
}

.dataset-detail__owner-link {
  display: inline-block;
  max-width: clamp(160px, 30vw, 360px);
  border: 0;
  background: transparent;
  padding: 0;
  color: rgb(var(--v-theme-primary));
  font-size: 18px;
  font-weight: 500;
  line-height: 1.3;
  text-align: left;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  cursor: pointer;
}

.dataset-detail__owner-link:hover {
  text-decoration: underline;
}

.dataset-detail__owner-sep {
  color: rgba(var(--v-theme-on-surface), 0.45);
  font-size: 18px;
}

.dataset-detail__title {
  margin: 0;
  color: rgb(var(--v-theme-on-surface));
  font-size: 20px;
  font-weight: 700;
  line-height: 1.25;
  overflow-wrap: anywhere;
}

.dataset-detail__submeta {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px 12px;
  margin-top: 6px;
  font-size: 12px;
  color: rgba(var(--v-theme-on-surface), 0.65);
}

.dataset-detail__id-pill {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 1px 7px;
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.22));
  border-radius: 999px;
  background: rgba(var(--v-theme-surface-variant), 0.22);
  color: rgba(var(--v-theme-on-surface), 0.78);
  font-family: 'JetBrains Mono', 'Menlo', 'Consolas', monospace;
  font-size: 11px;
  cursor: pointer;
}

.dataset-detail__id-pill:hover {
  border-color: rgba(var(--v-theme-primary), 0.45);
  color: rgb(var(--v-theme-primary));
}

.dataset-detail__submeta-item {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  font-variant-numeric: tabular-nums;
}

.dataset-detail__actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}

.dataset-detail__action-wrap {
  display: inline-flex;
}

.dataset-detail__actions :deep(.v-btn:not(.v-btn--icon):not(.v-tab)) {
  height: 34px;
  min-height: 34px;
}

.dataset-detail__branch {
  flex: 0 0 auto;
  width: 196px;
  max-width: 100%;
}

.dataset-detail__branch :deep(.v-field) {
  min-height: 34px;
}

.dataset-detail__branch :deep(.v-field__input) {
  min-height: 34px;
  padding-top: 4px;
  padding-bottom: 4px;
  font-size: 13px;
}

.dataset-detail__branch-inline {
  flex: 0 0 auto;
  width: 210px;
  max-width: 100%;
}

.dataset-detail :deep(.v-btn:not(.v-btn--icon):not(.v-tab)) {
  border-radius: var(--sm-radius, 8px) !important;
}

.dataset-detail__back {
  color: rgba(var(--v-theme-on-surface), 0.72) !important;
  border-radius: var(--sm-radius, 8px) !important;
}

.dataset-detail__back:hover {
  color: rgb(var(--v-theme-on-surface)) !important;
  background: rgba(var(--v-theme-on-surface), 0.06);
}

.dataset-detail__tabs {
  --v-tabs-height: 42px;
  margin-top: 0;
  padding-inline: 10px;
  border-top: 1px solid rgba(var(--v-border-color), calc(var(--sm-card-border-opacity, 0.16) * 0.75));
  background: rgba(var(--v-theme-surface-variant), 0.08);
}

.dataset-detail__tabs :deep(.v-slide-group__content) {
  gap: 2px;
}

.dataset-detail__tabs :deep(.v-slide-group__prev),
.dataset-detail__tabs :deep(.v-slide-group__next) {
  flex: 0 0 28px;
  min-width: 28px;
  width: 28px;
  color: rgba(var(--v-theme-on-surface), 0.65);
}

.dataset-detail__tabs :deep(.v-tab) {
  min-width: 0 !important;
  height: 42px !important;
  min-height: 42px !important;
  padding-inline: 10px !important;
  border-radius: 0 !important;
  border-bottom: 2px solid transparent;
  color: rgba(var(--v-theme-on-surface), 0.72);
  text-transform: none;
  font-size: 13px;
  font-weight: 500;
  letter-spacing: 0;
  transition: opacity var(--tenon-motion-duration-short, 150ms) var(--tenon-motion-ease-standard, cubic-bezier(0.25, 0.1, 0.25, 1));
}

.dataset-detail__tabs :deep(.v-tab .v-icon--start) {
  margin-inline: 0 6px !important;
  font-size: 16px;
  opacity: 0.78;
}

.dataset-detail__tabs :deep(.v-tab:not(.v-tab--selected):hover) {
  color: rgba(var(--v-theme-on-surface), 0.94);
  background: rgba(var(--v-theme-on-surface), 0.04);
}

.dataset-detail__tabs :deep(.v-tab--selected) {
  color: rgb(var(--v-theme-primary));
  font-weight: 600;
  border-bottom-color: rgb(var(--v-theme-primary));
}

.dataset-detail__tabs :deep(.v-tab--selected .v-icon--start) {
  opacity: 1;
}

.dataset-detail__tabs :deep(.v-tab--selected .v-btn__overlay) {
  opacity: 0;
}

.dataset-detail__tabs :deep(.v-tab:focus-visible) {
  outline: 2px solid rgb(var(--v-theme-primary));
  outline-offset: -2px;
}

.dataset-detail__tab-count {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 18px;
  height: 18px;
  margin-left: 6px;
  padding: 0 6px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
  line-height: 1;
  background: rgba(var(--v-theme-on-surface), 0.08);
  color: rgba(var(--v-theme-on-surface), 0.72);
}

.dataset-detail__tabs :deep(.v-tab--selected) .dataset-detail__tab-count {
  background: rgba(var(--v-theme-primary), 0.14);
  color: rgb(var(--v-theme-primary));
}

.dataset-detail__window {
  margin-top: 16px;
}

.dataset-detail__onboarding {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  margin-top: 16px;
  margin-bottom: 0;
  padding: 16px 20px;
  border: 1px dashed rgba(var(--v-theme-primary), 0.34);
  border-radius: 10px;
  background: rgba(var(--v-theme-primary), 0.04);
}

.dataset-detail__onboarding-body {
  display: flex;
  align-items: center;
  gap: 14px;
  min-width: 0;
}

.dataset-detail__onboarding-title {
  margin: 0;
  font-size: 1rem;
  font-weight: 600;
  color: rgb(var(--v-theme-on-surface));
}

.dataset-detail__onboarding-desc {
  margin: 4px 0 0;
  font-size: 0.875rem;
  line-height: 1.5;
  color: rgba(var(--v-theme-on-surface), 0.68);
}

.dataset-detail__section {
  min-width: 0;
  overflow: hidden;
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.16));
  border-radius: 10px;
  background: rgb(var(--v-theme-surface));
}

.dataset-detail__section-heading {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 12px;
  padding: 13px 20px;
  border-bottom: 1px solid rgba(var(--v-border-color), calc(var(--sm-card-border-opacity, 0.16) * 0.85));
  background: rgba(var(--v-theme-surface-variant), 0.18);
}

.dataset-detail__section-heading h2 {
  margin: 0;
  color: rgb(var(--v-theme-on-surface));
  font-size: 15px;
  font-weight: 650;
  line-height: 1.3;
}

.dataset-detail__section-heading p {
  margin: 3px 0 0;
  font-size: 12.5px;
  color: rgba(var(--v-theme-on-surface), 0.62);
}

.dataset-detail__section-heading-version {
  color: rgb(var(--v-theme-primary));
  font-weight: 600;
}

.dataset-detail__file-summary-size {
  font-size: 12px;
  color: rgba(var(--v-theme-on-surface), 0.62);
}

.dataset-detail__commit-strip {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px;
  padding: 10px 20px;
  border-bottom: 1px solid rgba(var(--v-border-color), calc(var(--sm-card-border-opacity, 0.16) * 0.75));
  background: rgba(var(--v-theme-surface-variant), 0.12);
  font-size: 12.5px;
}

.dataset-detail__commit-user,
.dataset-detail__commit-meta {
  display: inline-flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}

.dataset-detail__commit-avatar {
  width: 20px;
  height: 20px;
  border-radius: 50%;
  background: rgba(var(--v-theme-primary), 0.16);
  color: rgb(var(--v-theme-primary));
  font-size: 11px;
  font-weight: 700;
  display: inline-flex;
  align-items: center;
  justify-content: center;
}

.dataset-detail__commit-sha {
  padding: 1px 6px;
  border-radius: 4px;
  background: rgba(var(--v-theme-on-surface), 0.08);
  font-size: 11.5px;
}

.dataset-detail__commit-meta {
  color: rgba(var(--v-theme-on-surface), 0.62);
}

.dataset-detail__thumbs {
  display: grid;
  grid-template-columns: repeat(5, minmax(0, 1fr));
  gap: 10px;
  padding: 14px 20px;
  border-bottom: 1px solid rgba(var(--v-border-color), calc(var(--sm-card-border-opacity, 0.16) * 0.75));
}

.dataset-detail__thumb {
  min-width: 0;
  cursor: pointer;
}

.dataset-detail__thumb-img {
  position: relative;
  aspect-ratio: 1 / 1;
  border-radius: 6px;
  overflow: hidden;
  background: rgba(var(--v-theme-surface-variant), 0.35);
  border: 1px solid rgba(var(--v-border-color), 0.1);
  display: flex;
  align-items: center;
  justify-content: center;
}

.dataset-detail__thumb-img img {
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
}

.dataset-detail__thumb-name {
  margin-top: 5px;
  font-size: 12px;
  color: rgb(var(--v-theme-on-surface));
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.dataset-detail__thumb-meta {
  font-size: 11px;
  color: rgba(var(--v-theme-on-surface), 0.55);
}

.dataset-detail__repo-rows {
  display: flex;
  flex-direction: column;
}

.dataset-detail__repo-row {
  display: grid;
  grid-template-columns: minmax(0, 1fr) 90px 90px;
  gap: 10px;
  align-items: center;
  width: 100%;
  padding: 10px 20px;
  border: 0;
  background: transparent;
  text-align: left;
  font-size: 13px;
  color: rgb(var(--v-theme-on-surface));
  cursor: pointer;
}

.dataset-detail__repo-row + .dataset-detail__repo-row {
  border-top: 1px solid rgba(var(--v-border-color), calc(var(--sm-card-border-opacity, 0.16) * 0.65));
}

.dataset-detail__repo-row:hover {
  background: rgba(var(--v-theme-primary), 0.05);
}

.dataset-detail__repo-row-name {
  display: inline-flex;
  align-items: center;
  gap: 9px;
  min-width: 0;
  font-weight: 500;
}

.dataset-detail__repo-row-name span {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.dataset-detail__repo-row:hover .dataset-detail__repo-row-name span {
  color: rgb(var(--v-theme-primary));
}

.dataset-detail__repo-row-kind {
  font-size: 11.5px;
  color: rgba(var(--v-theme-on-surface), 0.58);
}

.dataset-detail__repo-row-size {
  text-align: right;
  font-size: 12px;
  color: rgba(var(--v-theme-on-surface), 0.62);
}

.dataset-detail__file-footer {
  border-top: 1px solid rgba(var(--v-border-color), calc(var(--sm-card-border-opacity, 0.16) * 0.75));
}

.dataset-detail__file-footer-link {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  width: 100%;
  border: 0;
  background: transparent;
  padding: 12px 20px;
  cursor: pointer;
  text-align: left;
}

.dataset-detail__file-footer-link:hover {
  background: rgba(var(--v-theme-primary), 0.04);
}

.dataset-detail__file-footer-link:disabled {
  opacity: 0.48;
  cursor: default;
}

.dataset-detail__file-footer-text strong {
  font-size: 13px;
  font-weight: 600;
  color: rgb(var(--v-theme-primary));
}

.dataset-detail__section-empty {
  display: flex;
  align-items: center;
  padding: 28px 20px;
  color: rgba(var(--v-theme-on-surface), 0.62);
  font-size: 13px;
}

.dataset-detail__readme-fallback-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 13px 20px;
  border-bottom: 1px solid rgba(var(--v-border-color), calc(var(--sm-card-border-opacity, 0.16) * 0.85));
  background: rgba(var(--v-theme-surface-variant), 0.18);
}

.dataset-detail__readme-fallback-body {
  padding: 20px;
}

.dataset-detail__format-chips {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.dataset-detail__version-pill,
.dataset-detail__format-pill {
  display: inline-flex;
  align-items: center;
  padding: 2px 8px;
  border-radius: 999px;
  font-size: 11.5px;
  font-weight: 600;
}

.dataset-detail__version-pill,
.dataset-detail__format-pill {
  background: rgba(var(--v-theme-primary), 0.1);
  color: rgb(var(--v-theme-primary));
}

.dataset-detail__hub-layout {
  display: grid;
  grid-template-columns: minmax(0, 1fr) 336px;
  gap: 16px;
  align-items: start;
  margin-top: 16px;
}

.dataset-detail__main-col,
.dataset-detail__sidebar-col {
  min-width: 0;
}

.dataset-detail__sidebar {
  display: flex;
  flex-direction: column;
  gap: 16px;
}

.dataset-detail__side-card {
  padding: 16px 18px;
}

.dataset-detail__side-title {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 12px;
  font-size: 13.5px;
  font-weight: 650;
  color: rgb(var(--v-theme-on-surface));
}

.dataset-detail__side-dl {
  display: grid;
  gap: 9px;
  margin: 0;
}

.dataset-detail__side-dl > div {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  font-size: 13px;
}

.dataset-detail__side-dl dt {
  color: rgba(var(--v-theme-on-surface), 0.62);
}

.dataset-detail__side-dl dd {
  margin: 0;
  font-weight: 600;
  color: rgb(var(--v-theme-on-surface));
  text-align: right;
  overflow-wrap: anywhere;
}

.dataset-detail__hash-copy {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  border: 0;
  background: rgba(var(--v-theme-surface-variant), 0.35);
  padding: 2px 6px;
  border-radius: 5px;
  color: rgb(var(--v-theme-primary));
  cursor: pointer;
}

.dataset-detail__snippet {
  margin: 0;
  padding: 10px 12px;
  border-radius: 8px;
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.14));
  background: rgba(var(--v-theme-surface-variant), 0.25);
  font-family: 'JetBrains Mono', 'Menlo', 'Consolas', monospace;
  font-size: 11.5px;
  line-height: 1.5;
  overflow-x: auto;
}

.dataset-detail__profiles {
  display: flex;
  flex-direction: column;
  gap: 6px;
  margin-top: 10px;
}

.dataset-detail__profile-pill {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  font-size: 12px;
  padding: 6px 8px;
  border-radius: 6px;
  background: rgba(var(--v-theme-success), 0.06);
}

.dataset-detail__profile-pill code {
  margin-left: auto;
  font-size: 11px;
}

.dataset-detail__versions-embed {
  padding: 16px 18px;
}

.dataset-detail__versions-page,
.dataset-detail__governance {
  min-width: 0;
}

.dataset-detail :deep(.v-btn:not(.v-btn--icon):not(.v-tab)) {
  border-radius: 8px;
}

.dataset-detail__governance {
  margin-top: 16px;
}

.dataset-detail__governance-version {
  flex: 0 0 260px;
  width: 260px;
  max-width: 100%;
}

.dataset-detail__governance-body {
  padding: 20px;
}

.dataset-detail__governance-empty {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 10px;
  padding: 40px 20px;
  text-align: center;
}

.dataset-detail__governance-empty-text {
  margin: 0;
  max-width: 460px;
  font-size: 13px;
  line-height: 1.6;
  color: rgba(var(--v-theme-on-surface), 0.68);
}

.dataset-detail__governance :deep(.v-container) {
  max-width: none;
}

@media (max-width: 959px) {
  .dataset-detail__thumbs {
    grid-template-columns: repeat(3, minmax(0, 1fr));
  }
}

@media (max-width: 1120px) {
  .dataset-detail__hub-layout {
    grid-template-columns: minmax(0, 1fr);
  }
}

@media (max-width: 599px) {
  .dataset-detail__header {
    align-items: flex-start;
    padding: 14px 16px;
  }

  .dataset-detail__tabs {
    max-width: 100%;
    padding-inline: 6px;
  }

  .dataset-detail__tabs :deep(.v-tab) {
    padding-inline: 10px !important;
  }

  .dataset-detail__breadcrumb {
    overflow: hidden;
    white-space: nowrap;
    text-overflow: ellipsis;
  }

  .dataset-detail__onboarding {
    flex-direction: column;
    align-items: stretch;
    padding: 14px 16px;
  }

  .dataset-detail__onboarding-body {
    align-items: flex-start;
  }

  .dataset-detail__thumbs {
    grid-template-columns: repeat(2, minmax(0, 1fr));
    padding: 12px 16px;
  }

  .dataset-detail__section-heading,
  .dataset-detail__readme-fallback-head {
    padding: 12px 16px;
  }

  .dataset-detail__section-heading {
    align-items: stretch;
    flex-direction: column;
  }

  .dataset-detail__section-heading .v-btn,
  .dataset-detail__governance-version {
    flex: 1 1 auto;
    width: 100%;
  }

  .dataset-detail__commit-strip,
  .dataset-detail__repo-row,
  .dataset-detail__file-footer-link,
  .dataset-detail__section-empty,
  .dataset-detail__readme-fallback-body,
  .dataset-detail__governance-body {
    padding-inline: 16px;
  }

  .dataset-detail__governance-body,
  .dataset-detail__readme-fallback-body {
    padding-block: 16px;
  }

  .dataset-detail__owner-link {
    max-width: 100%;
  }

  .dataset-detail__actions {
    width: 100%;
    justify-content: stretch;
  }

  .dataset-detail__actions > * {
    flex: 1 1 auto;
    min-width: max-content;
  }
  .dataset-detail__actions :deep(.v-btn:not(.v-btn--icon):not(.v-tab)) {
    min-width: max-content;
    min-height: 44px;
  }

  .dataset-detail__action-wrap .v-btn {
    width: 100%;
  }

  .dataset-detail__branch-inline {
    flex: 1 1 100px;
    width: auto;
    min-width: 0;
  }
  .dataset-detail__branch {
    flex: 1 1 100%;
    width: 100%;
  }
}
</style>
