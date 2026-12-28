<template>
  <v-container fluid class="training-user-quota pa-0">
    <header class="training-user-quota__header">
      <div class="training-user-quota__heading">
        <nav class="training-user-quota__breadcrumb" :aria-label="t('training_core.userQuota.breadcrumbAria')">
          <span>{{ t('training_core.userQuota.breadcrumbSystem') }}</span>
          <span aria-hidden="true">/</span>
          <span>{{ t('training_core.userQuota.breadcrumbUsers') }}</span>
          <span aria-hidden="true">/</span>
          <span class="training-user-quota__breadcrumb-current">{{ t('training_core.userQuota.title') }}</span>
        </nav>
        <div class="training-user-quota__title-line">
          <h1>{{ t('training_core.userQuota.title') }}</h1>
        </div>
      </div>

      <div class="training-user-quota__header-actions">
        <v-btn
          rounded="lg"
          size="small"
          variant="tonal"
          prepend-icon="mdi-refresh"
          :loading="catalogLoading || overviewLoading || directoryLoading"
          :disabled="catalogLoading || overviewLoading"
          :title="t('training_core.userQuota.actions.refresh')"
          @click="refresh"
        >
          {{ t('training_core.userQuota.actions.refresh') }}
        </v-btn>
        <v-btn
          v-if="activeTab === 'scope' && selectedUserIdNum && poolDetail"
          rounded="lg"
          size="small"
          variant="outlined"
          prepend-icon="mdi-restart"
          :loading="resettingUserId === selectedUserIdNum"
          :disabled="Number(poolDetail.used_this_cycle) <= 0 || resettingUserId !== null"
          @click="confirmResetUser(selectedUserIdNum, selectedUserLabel)"
        >
          {{ t('training_core.userQuota.actions.resetCycle') }}
        </v-btn>
        <v-btn
          v-if="activeTab === 'scope' && selectedUserIdNum"
          rounded="lg"
          size="small"
          color="primary"
          variant="flat"
          prepend-icon="mdi-tune-variant"
          :disabled="catalogLoading || overviewLoading"
          @click="openEditForUser(selectedUserIdNum, selectedUserLabel, poolDetail)"
        >
          {{ t('training_core.userQuota.actions.editQuota') }}
        </v-btn>
      </div>
    </header>

    <div class="training-user-quota__tabs-bar">
      <div class="training-user-quota__segmented" role="tablist" :aria-label="t('training_core.userQuota.title')">
        <button
          type="button"
          role="tab"
          class="training-user-quota__segment"
          :class="{ 'is-active': activeTab === 'directory' }"
          :aria-selected="activeTab === 'directory'"
          @click="switchTab('directory')"
        >
          <v-icon icon="mdi-account-group-outline" size="16" aria-hidden="true" />
          <span>{{ t('training_core.userQuota.tabs.directory') }}</span>
          <v-chip v-if="directoryRows.length" size="x-small" variant="tonal" color="primary" class="ms-1">
            {{ directoryRows.length }}
          </v-chip>
        </button>
        <button
          type="button"
          role="tab"
          class="training-user-quota__segment"
          :class="{ 'is-active': activeTab === 'scope' }"
          :aria-selected="activeTab === 'scope'"
          @click="switchTab('scope')"
        >
          <v-icon icon="mdi-account-box-outline" size="16" aria-hidden="true" />
          <span>{{ t('training_core.userQuota.tabs.scope') }}</span>
        </button>
      </div>
    </div>

    <v-alert v-if="catalogError" type="error" variant="tonal" density="comfortable" class="training-user-quota__state">
      <div class="training-user-quota__state-content">
        <span>{{ t('training_core.userQuota.messages.catalogFailed') }}</span>
        <v-btn variant="text" size="small" rounded="lg" :disabled="catalogLoading" @click="refresh">
          {{ t('training_core.userQuota.actions.retry') }}
        </v-btn>
      </div>
    </v-alert>

    <template v-else-if="activeTab === 'scope'">
      <section class="training-user-quota__selector" :aria-label="t('training_core.userQuota.selector.aria')">
        <div class="training-user-quota__selector-controls">
          <div class="training-user-quota__selector-field">
            <span class="training-user-quota__field-label">
              <v-icon icon="mdi-account-outline" size="14" aria-hidden="true" />
              {{ t('training_core.userQuota.selector.userLabel') }}
            </span>
            <v-select
              v-model="selectedUserId"
              class="training-user-quota__selector-control"
              :items="userItems"
              item-title="label"
              item-value="value"
              variant="outlined"
              density="compact"
              hide-details
              :aria-label="t('training_core.userQuota.selector.userLabel')"
              :placeholder="t('training_core.userQuota.selector.userPlaceholder')"
              :loading="catalogLoading"
              :disabled="catalogLoading || overviewLoading || userItems.length === 0"
              @update:model-value="onUserChanged"
            />
          </div>

          <div class="training-user-quota__selector-field">
            <span class="training-user-quota__field-label">
              <v-icon icon="mdi-folder-outline" size="14" aria-hidden="true" />
              {{ t('training_core.userQuota.selector.projectLabel') }}
            </span>
            <v-select
              v-model="selectedProjectId"
              class="training-user-quota__selector-control"
              :items="projectItems"
              item-title="label"
              item-value="value"
              variant="outlined"
              density="compact"
              hide-details
              :aria-label="t('training_core.userQuota.selector.projectLabel')"
              :placeholder="t('training_core.userQuota.selector.projectPlaceholder')"
              :loading="catalogLoading"
              :disabled="catalogLoading || overviewLoading || projectItems.length === 0"
              @update:model-value="onProjectChanged"
            />
          </div>
        </div>

        <div v-if="poolDetail" class="training-user-quota__monthly-strip">
          <div class="training-user-quota__monthly-budget">
            <div class="training-user-quota__monthly-head">
              <div class="d-flex align-center ga-2 flex-wrap">
                <span class="font-weight-semibold text-body-2">{{ t('training_core.userQuota.monthly.title') }}</span>
                <v-chip size="x-small" :color="monthlyStatusColor(poolDetail)" variant="tonal">
                  {{ monthlyStatusLabel(poolDetail) }}
                </v-chip>
              </div>
              <span class="text-caption text-medium-emphasis">
                {{ poolDetail.last_reset_at ? t('training_core.userQuota.monthly.lastReset', { time: formatTime(poolDetail.last_reset_at) }) : t('training_core.userQuota.monthly.neverReset') }}
              </span>
            </div>

            <div class="training-user-quota__monthly-metrics">
              <div>
                <span>{{ t('training_core.userQuota.monthly.total') }}</span>
                <strong>{{ formatMonthlyAmount(poolDetail.total_gpu_hours_per_month, poolDetail.unlimited) }}</strong>
              </div>
              <div>
                <span>{{ t('training_core.userQuota.monthly.used') }}</span>
                <strong>{{ formatGpuHours(poolDetail.used_this_cycle) }}</strong>
              </div>
              <div>
                <span>{{ t('training_core.userQuota.monthly.reserved') }}</span>
                <strong>{{ formatGpuHours(poolDetail.reserved_this_cycle) }}</strong>
              </div>
              <div>
                <span>{{ t('training_core.userQuota.monthly.remaining') }}</span>
                <strong :class="{ 'training-user-quota__negative': isNegativeNumber(poolDetail.remaining_this_cycle) }">
                  {{ poolDetail.unlimited ? t('training_core.userQuota.monthly.unlimited') : formatGpuHours(poolDetail.remaining_this_cycle) }}
                </strong>
              </div>
            </div>

            <v-progress-linear
              v-if="!poolDetail.unlimited && Number(poolDetail.total_gpu_hours_per_month || 0) > 0"
              :model-value="monthlyUsagePercent(poolDetail)"
              :color="monthlyStatusColor(poolDetail) === 'default' ? 'primary' : monthlyStatusColor(poolDetail)"
              height="5"
              rounded
              class="mt-2"
            />
          </div>

          <div class="training-user-quota__global-limits">
            <div class="text-caption text-medium-emphasis mb-1">{{ t('training_core.userQuota.monthly.globalLimits') }}</div>
            <div class="d-flex flex-wrap ga-1">
              <v-chip v-for="chip in globalLimitChips(poolDetail)" :key="chip" size="x-small" variant="tonal" color="primary">
                {{ chip }}
              </v-chip>
              <span v-if="!globalLimitChips(poolDetail).length" class="text-caption text-medium-emphasis">
                {{ t('training_core.userQuota.monthly.noHardwareLimits') }}
              </span>
            </div>
          </div>
        </div>
      </section>

      <v-alert v-if="overviewError" type="error" variant="tonal" density="comfortable" class="training-user-quota__state">
        <div class="training-user-quota__state-content">
          <span>{{ t('training_core.userQuota.messages.overviewFailed') }}</span>
          <v-btn variant="text" size="small" rounded="lg" :disabled="overviewLoading || !selectedItem" @click="retryOverview">
            {{ t('training_core.userQuota.actions.retry') }}
          </v-btn>
        </div>
      </v-alert>

      <div v-if="(catalogLoading && !catalog) || overviewLoading" class="training-user-quota__loading" role="status" aria-live="polite">
        <v-skeleton-loader type="card, table-row-divider@4" class="w-100" />
      </div>

      <section v-else-if="!userItems.length" class="training-user-quota__empty" role="status">
        <StateIllustration name="no-users" :width="148" />
        <strong>{{ t('training_core.userQuota.empty.title') }}</strong>
        <span>{{ t('training_core.userQuota.empty.hint') }}</span>
      </section>

      <template v-else-if="overview">
        <v-alert v-if="sourceNotice" type="warning" variant="tonal" density="compact" class="training-user-quota__source-notice">
          {{ t('training_core.userQuota.notes.sourceUnavailable', { sources: sourceNotice }) }}
        </v-alert>

        <section class="training-user-quota__summary" :aria-label="t('training_core.userQuota.summary.aria')">
          <article v-for="card in summaryCards" :key="card.key" class="training-user-quota__summary-card">
            <div class="training-user-quota__summary-top">
              <div class="training-user-quota__summary-icon">
                <v-icon :icon="card.icon" size="19" aria-hidden="true" />
              </div>
              <span class="training-user-quota__summary-title" :title="card.label">{{ card.label }}</span>
              <v-chip
                v-if="card.quota === null && card.used !== null"
                size="x-small"
                variant="tonal"
                color="default"
                class="training-user-quota__summary-badge"
              >
                {{ t('training_core.userQuota.summary.unlimited') }}
              </v-chip>
              <v-chip
                v-else-if="cardUsagePercent(card) !== null"
                size="x-small"
                variant="tonal"
                :color="cardBadgeColor(card)"
                class="training-user-quota__summary-badge"
              >
                {{ cardUsagePercent(card) }}%
              </v-chip>
            </div>

            <div class="training-user-quota__summary-hero">
              <strong class="training-user-quota__summary-used">{{ formatUsedAmount(card.used, card.storage) }}</strong>
              <span class="training-user-quota__summary-limit">/ {{ formatQuotaLimit(card.quota, card.used, card.storage) }}</span>
            </div>

            <div class="training-user-quota__summary-footer">
              <div
                v-if="card.quota !== null"
                class="training-user-quota__progress"
                role="progressbar"
                :aria-label="card.label"
                :aria-valuenow="cardUsagePercent(card) ?? 0"
                aria-valuemin="0"
                aria-valuemax="100"
              >
                <div
                  class="training-user-quota__progress-bar"
                  :class="cardProgressTone(card)"
                  :style="{ width: `${cardUsagePercent(card) ?? 0}%` }"
                />
              </div>
              <div v-else class="training-user-quota__summary-hairline" aria-hidden="true" />
              <div class="training-user-quota__summary-remaining">
                <span>{{ t('training_core.userQuota.summary.remaining') }}</span>
                <strong :class="{ 'training-user-quota__negative': isNegative(card.remaining), 'training-user-quota__muted': card.quota === null }">
                  {{ formatQuotaRemaining(card.remaining, card.quota, card.used, card.storage) }}
                </strong>
              </div>
            </div>
          </article>
        </section>

        <section class="training-user-quota__section" aria-labelledby="gpu-heading">
          <div class="training-user-quota__section-heading">
            <div class="d-flex align-center ga-2 flex-wrap">
              <h2 id="gpu-heading">{{ t('training_core.userQuota.sections.gpu') }}</h2>
              <span class="text-caption text-medium-emphasis">{{ t('training_core.userQuota.sections.inventoryBadge') }}</span>
            </div>
            <v-btn
              v-if="selectedUserIdNum"
              size="x-small"
              rounded="lg"
              variant="tonal"
              color="primary"
              prepend-icon="mdi-pencil-outline"
              @click="openEditForUser(selectedUserIdNum, selectedUserLabel, poolDetail)"
            >
              {{ t('training_core.userQuota.actions.configure') }}
            </v-btn>
          </div>
          <div class="training-user-quota__table-wrap">
            <table class="training-user-quota__table">
              <thead>
                <tr>
                  <th>{{ t('training_core.userQuota.headers.vendor') }}</th>
                  <th>{{ t('training_core.userQuota.headers.model') }}</th>
                  <th>{{ t('training_core.userQuota.headers.memory') }}</th>
                  <th>{{ t('training_core.userQuota.headers.inventory') }}</th>
                  <th>{{ t('training_core.userQuota.headers.quota') }}</th>
                  <th>{{ t('training_core.userQuota.headers.used') }}</th>
                  <th>{{ t('training_core.userQuota.headers.remaining') }}</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="row in overview.gpu_quotas" :key="`${row.vendor}-${row.model}-${row.memory_gb}`">
                  <td>{{ row.vendor || unavailableDash }}</td>
                  <td class="training-user-quota__truncate font-weight-medium" :title="row.model || unavailableDash">{{ row.model || unavailableDash }}</td>
                  <td class="training-user-quota__mono">{{ formatMemory(row.memory_gb) }}</td>
                  <td class="training-user-quota__mono">
                    <span :class="{ 'text-success font-weight-medium': (row.free ?? 0) > 0 }">{{ formatInventory(row.free, row.total) }}</span>
                  </td>
                  <td class="training-user-quota__mono">{{ formatQuotaLimit(row.quota, row.used, false) }}</td>
                  <td class="training-user-quota__mono">{{ formatUsedAmount(row.used, false) }}</td>
                  <td class="training-user-quota__mono" :class="{ 'training-user-quota__negative': isNegative(row.remaining) }">{{ formatQuotaRemaining(row.remaining, row.quota, row.used, false) }}</td>
                </tr>
                <tr v-if="!overview.gpu_quotas.length">
                  <td colspan="7" class="training-user-quota__empty-cell">{{ t('training_core.userQuota.empty.gpuDetail') }}</td>
                </tr>
              </tbody>
            </table>
          </div>
        </section>

        <div class="training-user-quota__detail-grid">
          <section class="training-user-quota__section" aria-labelledby="runtime-heading">
            <div class="training-user-quota__section-heading">
              <h2 id="runtime-heading">{{ t('training_core.userQuota.sections.runtime') }}</h2>
              <v-btn
                v-if="selectedUserIdNum"
                size="x-small"
                rounded="lg"
                variant="text"
                color="primary"
                prepend-icon="mdi-pencil-outline"
                @click="openEditForUser(selectedUserIdNum, selectedUserLabel, poolDetail)"
              >
                {{ t('training_core.userQuota.actions.configure') }}
              </v-btn>
            </div>
            <div class="training-user-quota__table-wrap">
              <table class="training-user-quota__table">
                <thead>
                  <tr>
                    <th>{{ t('training_core.userQuota.headers.type') }}</th>
                    <th>{{ t('training_core.userQuota.headers.quota') }}</th>
                    <th>{{ t('training_core.userQuota.headers.used') }}</th>
                    <th>{{ t('training_core.userQuota.headers.remaining') }}</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="row in overview.runtime_instance_quotas" :key="row.type">
                    <td class="training-user-quota__truncate font-weight-medium" :title="row.type">{{ row.type }}</td>
                    <td class="training-user-quota__mono">{{ formatQuotaLimit(row.quota, row.used, false) }}</td>
                    <td class="training-user-quota__mono">{{ formatUsedAmount(row.used, false) }}</td>
                    <td class="training-user-quota__mono" :class="{ 'training-user-quota__negative': isNegative(row.remaining) }">{{ formatQuotaRemaining(row.remaining, row.quota, row.used, false) }}</td>
                  </tr>
                  <tr v-if="!overview.runtime_instance_quotas.length">
                    <td colspan="4" class="training-user-quota__empty-cell">{{ t('training_core.userQuota.empty.runtimeDetail') }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
          </section>

          <section class="training-user-quota__section" aria-labelledby="storage-heading">
            <div class="training-user-quota__section-heading">
              <h2 id="storage-heading">{{ t('training_core.userQuota.sections.storage') }}</h2>
              <v-btn
                v-if="selectedUserIdNum"
                size="x-small"
                rounded="lg"
                variant="text"
                color="primary"
                prepend-icon="mdi-pencil-outline"
                @click="openEditForUser(selectedUserIdNum, selectedUserLabel, poolDetail)"
              >
                {{ t('training_core.userQuota.actions.configure') }}
              </v-btn>
            </div>
            <div class="training-user-quota__table-wrap">
              <table class="training-user-quota__table">
                <thead>
                  <tr>
                    <th>{{ t('training_core.userQuota.headers.storageType') }}</th>
                    <th>{{ t('training_core.userQuota.headers.quota') }}</th>
                    <th>{{ t('training_core.userQuota.headers.used') }}</th>
                    <th>{{ t('training_core.userQuota.headers.remaining') }}</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="row in overview.storage_quotas" :key="row.type">
                    <td class="font-weight-medium">{{ storageTypeLabel(row.type) }}</td>
                    <td class="training-user-quota__mono">{{ formatQuotaLimit(row.quota_bytes, row.used_bytes, true) }}</td>
                    <td class="training-user-quota__mono">{{ formatUsedAmount(row.used_bytes, true) }}</td>
                    <td class="training-user-quota__mono" :class="{ 'training-user-quota__negative': isNegative(row.remaining_bytes) }">{{ formatQuotaRemaining(row.remaining_bytes, row.quota_bytes, row.used_bytes, true) }}</td>
                  </tr>
                  <tr v-if="!overview.storage_quotas.length">
                    <td colspan="4" class="training-user-quota__empty-cell">{{ t('training_core.userQuota.empty.storageDetail') }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
          </section>
        </div>
      </template>
    </template>

    <template v-else>
      <section class="training-user-quota__dir-kpis" :aria-label="t('training_core.userQuota.tabs.directory')">
        <button
          type="button"
          class="training-user-quota__dir-kpi"
          :class="{ 'is-active': directoryFilter === 'all' }"
          @click="directoryFilter = 'all'"
        >
          <span class="training-user-quota__dir-kpi-label">{{ t('training_core.userQuota.directory.kpiTotal') }}</span>
          <strong class="training-user-quota__dir-kpi-value">{{ directoryStats.total }}</strong>
        </button>
        <button
          type="button"
          class="training-user-quota__dir-kpi"
          :class="{ 'is-active': directoryFilter === 'limited' }"
          @click="directoryFilter = 'limited'"
        >
          <span class="training-user-quota__dir-kpi-label">{{ t('training_core.userQuota.directory.kpiLimited') }}</span>
          <strong class="training-user-quota__dir-kpi-value text-primary">{{ directoryStats.limited }}</strong>
        </button>
        <button
          type="button"
          class="training-user-quota__dir-kpi"
          :class="{ 'is-active': directoryFilter === 'unconfigured' }"
          @click="directoryFilter = 'unconfigured'"
        >
          <span class="training-user-quota__dir-kpi-label">{{ t('training_core.userQuota.directory.kpiUnlimited') }}</span>
          <strong class="training-user-quota__dir-kpi-value">{{ directoryStats.unlimitedOrUnconfigured }}</strong>
        </button>
        <button
          type="button"
          class="training-user-quota__dir-kpi"
          :class="{ 'is-active': directoryFilter === 'warning' }"
          @click="directoryFilter = 'warning'"
        >
          <span class="training-user-quota__dir-kpi-label">{{ t('training_core.userQuota.directory.kpiWarning') }}</span>
          <strong class="training-user-quota__dir-kpi-value" :class="directoryStats.warning > 0 ? 'text-warning' : ''">{{ directoryStats.warning }}</strong>
        </button>
      </section>

      <section class="training-user-quota__directory-card">
        <div class="training-user-quota__directory-toolbar">
          <v-text-field
            v-model="directorySearch"
            class="training-user-quota__directory-search"
            prepend-inner-icon="mdi-magnify"
            variant="outlined"
            density="compact"
            hide-details
            clearable
            :placeholder="t('training_core.userQuota.directory.searchPlaceholder')"
            :aria-label="t('training_core.userQuota.directory.searchPlaceholder')"
          />
          <div class="training-user-quota__dir-tools">
            <div class="training-user-quota__directory-filters">
              <button
                v-for="opt in directoryFilterOptions"
                :key="opt.value"
                type="button"
                class="training-user-quota__filter-pill"
                :class="{ 'is-active': directoryFilter === opt.value }"
                @click="directoryFilter = opt.value"
              >
                {{ opt.label }}
              </button>
            </div>
            <div class="training-user-quota__quick-select">
              <v-btn
                v-if="unconfiguredDirectoryUserIds.length"
                size="x-small"
                rounded="lg"
                variant="tonal"
                color="primary"
                prepend-icon="mdi-account-plus-outline"
                @click="selectUnconfiguredUsers"
              >
                {{ t('training_core.userQuota.directory.selectUnconfigured') }} ({{ unconfiguredDirectoryUserIds.length }})
              </v-btn>
              <v-btn
                v-if="warningDirectoryUserIds.length"
                size="x-small"
                rounded="lg"
                variant="tonal"
                color="warning"
                prepend-icon="mdi-alert-outline"
                @click="selectWarningUsers"
              >
                {{ t('training_core.userQuota.directory.selectWarning') }} ({{ warningDirectoryUserIds.length }})
              </v-btn>
            </div>
          </div>
        </div>

        <div
          v-if="selectedDirectoryUserIds.length"
          class="training-user-quota__batch-bar"
          role="region"
          :aria-label="t('training_core.userQuota.directory.selectedCount', { count: selectedDirectoryUserIds.length })"
        >
          <div class="d-flex align-center ga-2 min-w-0">
            <v-icon icon="mdi-checkbox-multiple-marked-outline" size="18" color="primary" aria-hidden="true" />
            <span class="text-body-2 font-weight-medium">{{ t('training_core.userQuota.directory.selectedCount', { count: selectedDirectoryUserIds.length }) }}</span>
          </div>
          <div class="d-flex align-center flex-wrap ga-2">
            <v-btn
              size="x-small"
              rounded="lg"
              color="primary"
              variant="flat"
              prepend-icon="mdi-tune-variant"
              :disabled="batchResetting"
              @click="batchDialogOpen = true"
            >
              {{ t('training_core.userQuota.actions.batchConfigure') }}
            </v-btn>
            <v-btn
              size="x-small"
              rounded="lg"
              color="warning"
              variant="tonal"
              prepend-icon="mdi-restart"
              :loading="batchResetting"
              :disabled="batchResetting"
              @click="batchResetSelectedUsers"
            >
              {{ t('training_core.userQuota.actions.batchReset') }}
            </v-btn>
            <v-btn
              size="x-small"
              rounded="lg"
              variant="text"
              :disabled="batchResetting"
              @click="clearDirectorySelection"
            >
              {{ t('training_core.userQuota.actions.clearSelection') }}
            </v-btn>
          </div>
        </div>

        <v-alert v-if="directoryError" type="error" variant="tonal" density="comfortable" class="ma-4">
          <div class="training-user-quota__state-content">
            <span>{{ t('training_core.userPools.messages.loadFailed') }}</span>
            <v-btn variant="text" size="small" rounded="lg" @click="loadDirectory">{{ t('training_core.userQuota.actions.retry') }}</v-btn>
          </div>
        </v-alert>

        <div v-else-if="directoryLoading && !directoryRows.length" class="training-user-quota__loading" role="status">
          <v-progress-circular indeterminate color="primary" size="28" />
          <span>{{ t('training_core.userQuota.states.loading') }}</span>
        </div>

        <div v-else class="training-user-quota__table-wrap training-user-quota__dir-table-wrap sm-list-table--page">
          <table class="training-user-quota__table training-user-quota__directory-table">
            <thead>
              <tr>
                <th class="training-user-quota__check-col">
                  <v-checkbox-btn
                    :model-value="allFilteredSelected"
                    :indeterminate="someFilteredSelected"
                    :disabled="!filteredDirectoryRows.length"
                    density="compact"
                    @update:model-value="value => toggleSelectAllFiltered(Boolean(value))"
                  />
                </th>
                <th>{{ t('training_core.userQuota.directory.headers.user') }}</th>
                <th>{{ t('training_core.userQuota.directory.headers.monthlyBudget') }}</th>
                <th>{{ t('training_core.userQuota.directory.headers.concurrencyLimits') }}</th>
                <th>{{ t('training_core.userQuota.directory.headers.hardwareLimits') }}</th>
                <th>{{ t('training_core.userQuota.directory.headers.status') }}</th>
                <th class="text-end">{{ t('training_core.userQuota.directory.headers.actions') }}</th>
              </tr>
            </thead>
            <tbody>
              <tr
                v-for="row in filteredDirectoryRows"
                :key="row.userId"
                :class="{ 'is-selected': selectedDirectoryUserIds.includes(row.userId) }"
              >
                <td class="training-user-quota__check-col">
                  <v-checkbox-btn
                    v-model="selectedDirectoryUserIds"
                    :value="row.userId"
                    density="compact"
                  />
                </td>
                <td>
                  <div class="font-weight-semibold">{{ row.label }}</div>
                  <div class="text-caption text-medium-emphasis training-user-quota__mono">#{{ row.userId }}</div>
                </td>
                <td>
                  <template v-if="!row.pool">
                    <span class="text-medium-emphasis">{{ t('training_core.userQuota.monthly.unconfigured') }}</span>
                  </template>
                  <template v-else-if="row.pool.unlimited">
                    <span class="font-weight-medium">{{ formatGpuHours(row.committed) }}</span>
                    <span class="text-medium-emphasis"> / {{ t('training_core.userQuota.monthly.unlimited') }}</span>
                  </template>
                  <template v-else>
                    <div class="training-user-quota__dir-budget">
                      <span class="training-user-quota__mono">
                        <strong>{{ formatNumber(row.committed) }}</strong> / {{ formatNumber(Number(row.pool.total_gpu_hours_per_month || 0)) }} {{ t('training_core.userQuota.monthly.unitGpuHours') }}
                      </span>
                      <v-progress-linear
                        v-if="Number(row.pool.total_gpu_hours_per_month || 0) > 0"
                        :model-value="directoryUsagePercent(row)"
                        :color="directoryStatusColor(row) === 'default' ? 'primary' : directoryStatusColor(row)"
                        height="4"
                        rounded
                      />
                    </div>
                  </template>
                </td>
                <td>
                  <div v-if="row.concurrencyChips.length" class="d-flex flex-wrap ga-1">
                    <v-chip v-for="chip in row.concurrencyChips" :key="chip" size="x-small" variant="tonal" color="primary">{{ chip }}</v-chip>
                  </div>
                  <span v-else class="text-caption text-medium-emphasis">{{ t('training_core.userQuota.directory.noConcurrencyLimits') }}</span>
                </td>
                <td>
                  <div v-if="row.hardwareChips.length" class="d-flex flex-wrap ga-1">
                    <v-chip v-for="chip in row.hardwareChips" :key="chip" size="x-small" variant="outlined">{{ chip }}</v-chip>
                  </div>
                  <span v-else class="text-caption text-medium-emphasis">{{ t('training_core.userQuota.directory.noConcurrencyLimits') }}</span>
                </td>
                <td>
                  <v-chip size="x-small" :color="directoryStatusColor(row)" variant="tonal">{{ directoryStatusLabel(row) }}</v-chip>
                </td>
                <td>
                  <div class="training-user-quota__row-actions">
                    <v-btn size="x-small" rounded="lg" variant="text" color="primary" @click="inspectUser(row.userId)">
                      {{ t('training_core.userQuota.actions.inspectDetail') }}
                    </v-btn>
                    <v-btn size="x-small" rounded="lg" variant="tonal" color="primary" @click="openEditForUser(row.userId, row.label, null)">
                      {{ t('training_core.userQuota.actions.editQuota') }}
                    </v-btn>
                    <v-btn
                      v-if="row.pool && Number(row.pool.used_this_cycle) > 0"
                      size="x-small"
                      rounded="lg"
                      variant="text"
                      color="warning"
                      :loading="resettingUserId === row.userId"
                      @click="confirmResetUser(row.userId, row.label)"
                    >
                      {{ t('training_core.userQuota.actions.resetCycle') }}
                    </v-btn>
                  </div>
                </td>
              </tr>
              <tr v-if="!filteredDirectoryRows.length">
                <td colspan="7" class="training-user-quota__empty-cell">{{ t('training_core.userQuota.directory.empty') }}</td>
              </tr>
            </tbody>
          </table>
        </div>

        <div v-if="!directoryError && (!directoryLoading || directoryRows.length)" class="training-user-quota__dir-mobile-list">
          <div v-if="!filteredDirectoryRows.length" class="training-user-quota__empty-cell">
            {{ t('training_core.userQuota.directory.empty') }}
          </div>
          <article
            v-for="row in filteredDirectoryRows"
            :key="`mob-${row.userId}`"
            class="training-user-quota__dir-mobile-card"
            :class="{ 'is-selected': selectedDirectoryUserIds.includes(row.userId) }"
          >
            <div class="training-user-quota__dir-mobile-head">
              <div class="d-flex align-center ga-2 min-w-0">
                <v-checkbox-btn v-model="selectedDirectoryUserIds" :value="row.userId" density="compact" />
                <div class="min-w-0">
                  <div class="font-weight-semibold text-truncate">{{ row.label }}</div>
                  <div class="text-caption text-medium-emphasis training-user-quota__mono">#{{ row.userId }}</div>
                </div>
              </div>
              <v-chip size="x-small" :color="directoryStatusColor(row)" variant="tonal">{{ directoryStatusLabel(row) }}</v-chip>
            </div>

            <div class="training-user-quota__dir-mobile-row">
              <span class="text-caption text-medium-emphasis">{{ t('training_core.userQuota.directory.headers.monthlyBudget') }}</span>
              <div v-if="!row.pool" class="text-body-2 text-medium-emphasis">{{ t('training_core.userQuota.monthly.unconfigured') }}</div>
              <div v-else-if="row.pool.unlimited" class="text-body-2 font-weight-medium">{{ formatGpuHours(row.committed) }} / {{ t('training_core.userQuota.monthly.unlimited') }}</div>
              <div v-else class="training-user-quota__dir-budget">
                <span class="training-user-quota__mono text-body-2">
                  <strong>{{ formatNumber(row.committed) }}</strong> / {{ formatNumber(Number(row.pool.total_gpu_hours_per_month || 0)) }} {{ t('training_core.userQuota.monthly.unitGpuHours') }}
                </span>
                <v-progress-linear
                  v-if="Number(row.pool.total_gpu_hours_per_month || 0) > 0"
                  :model-value="directoryUsagePercent(row)"
                  :color="directoryStatusColor(row) === 'default' ? 'primary' : directoryStatusColor(row)"
                  height="4"
                  rounded
                />
              </div>
            </div>

            <div v-if="row.concurrencyChips.length || row.hardwareChips.length" class="d-flex flex-wrap ga-1">
              <v-chip v-for="chip in row.concurrencyChips" :key="`mc-${chip}`" size="x-small" variant="tonal" color="primary">{{ chip }}</v-chip>
              <v-chip v-for="chip in row.hardwareChips" :key="`mh-${chip}`" size="x-small" variant="outlined">{{ chip }}</v-chip>
            </div>

            <div class="training-user-quota__dir-mobile-actions">
              <v-btn size="x-small" rounded="lg" variant="text" color="primary" @click="inspectUser(row.userId)">
                {{ t('training_core.userQuota.actions.inspectDetail') }}
              </v-btn>
              <v-btn size="x-small" rounded="lg" variant="tonal" color="primary" @click="openEditForUser(row.userId, row.label, null)">
                {{ t('training_core.userQuota.actions.editQuota') }}
              </v-btn>
              <v-btn
                v-if="row.pool && Number(row.pool.used_this_cycle) > 0"
                size="x-small"
                rounded="lg"
                variant="text"
                color="warning"
                :loading="resettingUserId === row.userId"
                @click="confirmResetUser(row.userId, row.label)"
              >
                {{ t('training_core.userQuota.actions.resetCycle') }}
              </v-btn>
            </div>
          </article>
        </div>
      </section>
    </template>

    <UserQuotaEditDialog
      v-model="editDialogOpen"
      :user-id="editTargetUserId"
      :user-label="editTargetUserLabel"
      :initial-detail="editTargetInitialDetail"
      :inventory-gpus="overview?.gpu_quotas ?? []"
      :copy-sources="userPoolsList"
      @saved="onQuotaSaved"
    />

    <BatchUserQuotaDialog
      v-model="batchDialogOpen"
      :user-ids="selectedDirectoryUserIds"
      :user-labels="selectedDirectoryUserLabels"
      :available-users="userPoolsList"
      :inventory-gpus="overview?.gpu_quotas ?? []"
      @applied="onBatchApplied"
    />
  </v-container>
</template>

<script setup lang="ts">
import { StateIllustration } from '@tenon/plugin-ui'
import { computed, onMounted, ref } from 'vue'
import { useRoute } from 'vue-router'
import { trainingApiErrorMessage, useTrainingApi } from './composables/useTrainingApi.ts'
import { useTrainingI18n } from './composables/useTrainingI18n.ts'
import { trainingEndpoints } from './composables/trainingEndpoints.ts'
import UserQuotaEditDialog from './components/UserQuotaEditDialog.vue'
import BatchUserQuotaDialog from './components/BatchUserQuotaDialog.vue'
import {
  parseUserPoolDetail,
  parseUserPoolList,
  type UserPoolItem,
  type UserPoolPolicyDetail,
} from './composables/userPoolParsers.ts'
import {
  parseUserQuotaCatalog,
  parseUserQuotaOverview,
  type QuotaAmount,
  type StorageQuotaAmount,
  type UserQuotaCatalog,
  type UserQuotaCatalogItem,
  type UserQuotaOverview,
} from './composables/userQuotaParsers.ts'

type PageTab = 'scope' | 'directory'
type DirectoryFilter = 'all' | 'limited' | 'unlimited' | 'warning' | 'unconfigured'

interface SelectionItem {
  value: string
  label: string
}

interface SummaryCard {
  key: string
  label: string
  icon: string
  quota: number | null
  used: number | null
  remaining: number | null
  storage: boolean
}

interface DirectoryRow {
  userId: number
  label: string
  pool: UserPoolItem | null
  committed: number
  concurrencyChips: string[]
  hardwareChips: string[]
}

const { apiCall, confirm, showError, showSuccess, showWarning } = useTrainingApi()
const { t } = useTrainingI18n()
const route = useRoute()

const initialScopeRequested = Boolean(routeText(route.query.userId) || routeText(route.query.projectId))
const activeTab = ref<PageTab>(initialScopeRequested ? 'scope' : 'directory')
const catalog = ref<UserQuotaCatalog | null>(null)
const overview = ref<UserQuotaOverview | null>(null)
const poolDetail = ref<UserPoolPolicyDetail | null>(null)
const userPoolsList = ref<UserPoolItem[]>([])
const directoryLoaded = ref(false)
const directoryLoading = ref(false)
const directoryError = ref(false)
const directorySearch = ref<string | null>('')
const directoryFilter = ref<DirectoryFilter>('all')
const selectedDirectoryUserIds = ref<number[]>([])
const batchDialogOpen = ref(false)
const batchResetting = ref(false)

const selectedUserId = ref('')
const selectedProjectId = ref('')
const catalogLoading = ref(false)
const overviewLoading = ref(false)
const catalogError = ref(false)
const overviewError = ref(false)
const resettingUserId = ref<number | null>(null)

const editDialogOpen = ref(false)
const editTargetUserId = ref<number | null>(null)
const editTargetUserLabel = ref('')
const editTargetInitialDetail = ref<UserPoolPolicyDetail | null>(null)

const unavailableDash = '—'
const catalogItems = computed<UserQuotaCatalogItem[]>(() => catalog.value ? catalog.value.items : [])

const userItems = computed<SelectionItem[]>(() => {
  const seen = new Set<string>()
  return catalogItems.value.flatMap(item => {
    const value = String(item.user_id)
    if (seen.has(value)) return []
    seen.add(value)
    return [{ value, label: item.user_label }]
  })
})

const projectItems = computed<SelectionItem[]>(() => catalogItems.value
  .filter(item => String(item.user_id) === selectedUserId.value)
  .map(item => ({ value: item.project_id, label: item.project_name })))

const selectedItem = computed<UserQuotaCatalogItem | null>(() =>
  catalogItems.value.find(item =>
    String(item.user_id) === selectedUserId.value && item.project_id === selectedProjectId.value,
  ) || null,
)

const selectedUserIdNum = computed<number | null>(() => {
  const n = Number(selectedUserId.value)
  return Number.isInteger(n) && n > 0 ? n : null
})

const selectedUserLabel = computed(() => {
  const matched = userItems.value.find(item => item.value === selectedUserId.value)
  return matched?.label || poolDetail.value?.username || (selectedUserIdNum.value ? `#${selectedUserIdNum.value}` : '')
})

const summaryCards = computed<SummaryCard[]>(() => {
  const current = overview.value
  if (!current) return []
  const countCard = (key: string, label: string, icon: string, amount: QuotaAmount): SummaryCard => ({
    key, label, icon, quota: amount.quota, used: amount.used, remaining: amount.remaining, storage: false,
  })
  const storage = current.summary.persistent_storage
  return [
    countCard('gpu', t('training_core.userQuota.summary.gpuCards'), 'mdi-expansion-card-variant', current.summary.gpu_cards),
    countCard('runtime', t('training_core.userQuota.summary.runtimeInstances'), 'mdi-cube-outline', current.summary.runtime_instances),
    countCard('training', t('training_core.userQuota.summary.trainingConcurrency'), 'mdi-run-fast', current.summary.training_concurrency),
    countCard('workspace', t('training_core.userQuota.summary.workspaceConcurrency'), 'mdi-monitor-dashboard', current.summary.workspace_concurrency),
    storageCard(storage),
  ]
})

const sourceNotice = computed(() => {
  const current = overview.value
  if (!current) return ''
  const labels: string[] = []
  if (current.sources.jobs.state !== 'fresh') labels.push(t('training_core.userQuota.sources.jobs'))
  if (current.sources.scheduler.state !== 'fresh') labels.push(t('training_core.userQuota.sources.scheduler'))
  if (current.sources.workspace.state !== 'fresh') labels.push(t('training_core.userQuota.sources.workspace'))
  return labels.join(t('training_core.userQuota.sources.separator'))
})

const directoryFilterOptions = computed<Array<{ value: DirectoryFilter; label: string }>>(() => [
  { value: 'all', label: t('training_core.userQuota.directory.filterAll') },
  { value: 'limited', label: t('training_core.userQuota.directory.filterLimited') },
  { value: 'unlimited', label: t('training_core.userQuota.directory.filterUnlimited') },
  { value: 'warning', label: t('training_core.userQuota.directory.filterWarning') },
  { value: 'unconfigured', label: t('training_core.userQuota.directory.filterUnconfigured') },
])

const directoryRows = computed<DirectoryRow[]>(() => {
  const byUser = new Map<number, { label: string; pool: UserPoolItem | null }>()
  for (const item of catalogItems.value) {
    if (!byUser.has(item.user_id)) {
      byUser.set(item.user_id, { label: item.user_label, pool: null })
    }
  }
  for (const pool of userPoolsList.value) {
    const uid = Number(pool.user_id)
    if (!Number.isInteger(uid) || uid <= 0) continue
    const existing = byUser.get(uid)
    byUser.set(uid, {
      label: existing?.label || pool.username || `#${uid}`,
      pool,
    })
  }
  return Array.from(byUser.entries())
    .sort((left, right) => left[0] - right[0])
    .map(([userId, entry]) => {
      const pool = entry.pool
      const committed = pool ? Number(pool.used_this_cycle || 0) + Number(pool.reserved_this_cycle || 0) : 0
      const concurrencyChips: string[] = []
      if (pool) {
        if (pool.gpu_cards_limit !== undefined && pool.gpu_cards_limit !== null) {
          concurrencyChips.push(t('training_core.userQuota.directory.gpuCardsShort', { count: pool.gpu_cards_limit }))
        }
        if (pool.runtime_instances_limit !== undefined && pool.runtime_instances_limit !== null) {
          concurrencyChips.push(t('training_core.userQuota.directory.runtimeShort', { count: pool.runtime_instances_limit }))
        }
        if (pool.training_concurrency_limit !== undefined && pool.training_concurrency_limit !== null) {
          concurrencyChips.push(t('training_core.userQuota.directory.trainingShort', { count: pool.training_concurrency_limit }))
        }
        if (pool.workspace_concurrency_limit !== undefined && pool.workspace_concurrency_limit !== null) {
          concurrencyChips.push(t('training_core.userQuota.directory.workspaceShort', { count: pool.workspace_concurrency_limit }))
        }
      }
      const hardwareChips = pool ? globalLimitChips(pool) : []
      return { userId, label: entry.label, pool, committed, concurrencyChips, hardwareChips }
    })
})

const filteredDirectoryRows = computed(() => {
  const keyword = (directorySearch.value ?? '').trim().toLowerCase()
  return directoryRows.value.filter(row => {
    if (keyword && !row.label.toLowerCase().includes(keyword) && !String(row.userId).includes(keyword)) {
      return false
    }
    if (directoryFilter.value === 'unconfigured') return row.pool === null
    if (directoryFilter.value === 'unlimited') return Boolean(row.pool?.unlimited)
    if (directoryFilter.value === 'limited') return Boolean(row.pool && !row.pool.unlimited)
    if (directoryFilter.value === 'warning') return Boolean(row.pool && (row.pool.over_quota || row.pool.near_exhausted))
    return true
  })
})

const directoryStats = computed(() => {
  let limited = 0
  let unlimitedOrUnconfigured = 0
  let warning = 0
  for (const row of directoryRows.value) {
    if (!row.pool || row.pool.unlimited) {
      unlimitedOrUnconfigured += 1
    } else {
      limited += 1
      if (row.pool.over_quota || row.pool.near_exhausted) {
        warning += 1
      }
    }
  }
  return {
    total: directoryRows.value.length,
    limited,
    unlimitedOrUnconfigured,
    warning,
  }
})

const unconfiguredDirectoryUserIds = computed<number[]>(() => (
  directoryRows.value.filter(row => row.pool === null).map(row => row.userId)
))

const warningDirectoryUserIds = computed<number[]>(() => (
  directoryRows.value.filter(row => Boolean(row.pool && (row.pool.over_quota || row.pool.near_exhausted))).map(row => row.userId)
))

const selectedDirectoryUserLabels = computed<Record<number, string>>(() => {
  const labels: Record<number, string> = {}
  const rowMap = new Map(directoryRows.value.map(row => [row.userId, row.label]))
  for (const uid of selectedDirectoryUserIds.value) {
    labels[uid] = rowMap.get(uid) || `#${uid}`
  }
  return labels
})

const filteredDirectoryUserIds = computed<number[]>(() => filteredDirectoryRows.value.map(row => row.userId))

const allFilteredSelected = computed(() => (
  filteredDirectoryUserIds.value.length > 0
  && filteredDirectoryUserIds.value.every(id => selectedDirectoryUserIds.value.includes(id))
))

const someFilteredSelected = computed(() => (
  filteredDirectoryUserIds.value.some(id => selectedDirectoryUserIds.value.includes(id))
  && !allFilteredSelected.value
))

function storageCard(amount: StorageQuotaAmount): SummaryCard {
  return {
    key: 'storage',
    label: t('training_core.userQuota.summary.persistentStorage'),
    icon: 'mdi-database-outline',
    quota: amount.quota_bytes,
    used: amount.used_bytes,
    remaining: amount.remaining_bytes,
    storage: true,
  }
}

function routeText(value: unknown): string {
  return typeof value === 'string' ? value : ''
}

function preferredSelection(items: UserQuotaCatalogItem[]): UserQuotaCatalogItem | null {
  const userId = routeText(route.query.userId)
  const projectId = routeText(route.query.projectId)
  if (userId && projectId) {
    const matched = items.find(item => String(item.user_id) === userId && item.project_id === projectId)
    if (matched) return matched
  }
  return items[0] || null
}

function applySelection(item: UserQuotaCatalogItem | null): void {
  selectedUserId.value = item ? String(item.user_id) : ''
  selectedProjectId.value = item?.project_id || ''
}

async function loadPoolDetail(userId: number): Promise<void> {
  try {
    const response = await apiCall<unknown>(
      client => client.get<unknown>(trainingEndpoints.userPools.detail(userId)),
      { silent: true },
    )
    poolDetail.value = response ? parseUserPoolDetail(response) : null
  } catch {
    poolDetail.value = null
  }
}

async function loadOverview(item: UserQuotaCatalogItem | null): Promise<void> {
  if (!item) {
    overview.value = null
    poolDetail.value = null
    return
  }
  overviewLoading.value = true
  overviewError.value = false
  try {
    const response = await apiCall<unknown>(
      client => client.get<unknown>(trainingEndpoints.userPools.quotaOverview({ userId: item.user_id, projectId: item.project_id })),
      { silent: true },
    )
    overview.value = parseUserQuotaOverview(response)
    void loadPoolDetail(item.user_id)
  } catch {
    overview.value = null
    poolDetail.value = null
    overviewError.value = true
  } finally {
    overviewLoading.value = false
  }
}

async function loadDirectory(): Promise<void> {
  if (directoryLoading.value) return
  directoryLoading.value = true
  directoryError.value = false
  try {
    const response = await apiCall<unknown>(
      client => client.get<unknown>(trainingEndpoints.userPools.list({ page: 1, pageSize: 200 })),
      { silent: true },
    )
    userPoolsList.value = parseUserPoolList(response)
    directoryLoaded.value = true
    const validIds = new Set<number>([
      ...catalogItems.value.map(item => item.user_id),
      ...userPoolsList.value.map(item => Number(item.user_id)),
    ])
    selectedDirectoryUserIds.value = selectedDirectoryUserIds.value.filter(id => validIds.has(id))
  } catch {
    directoryError.value = true
  } finally {
    directoryLoading.value = false
  }
}

async function loadCatalog(): Promise<void> {
  if (catalogLoading.value) return
  catalogLoading.value = true
  catalogError.value = false
  overviewError.value = false
  try {
    const response = await apiCall<unknown>(
      client => client.get<unknown>(trainingEndpoints.userPools.quotaCatalog()),
      { silent: true },
    )
    const parsed = parseUserQuotaCatalog(response)
    catalog.value = parsed
    const next = preferredSelection(parsed.items)
    applySelection(next)
    await loadOverview(next)
  } catch {
    catalog.value = null
    overview.value = null
    poolDetail.value = null
    applySelection(null)
    catalogError.value = true
  } finally {
    catalogLoading.value = false
  }
}

async function refresh(): Promise<void> {
  if (catalogLoading.value || overviewLoading.value) return
  await loadCatalog()
  if (activeTab.value === 'directory' || directoryLoaded.value) {
    await loadDirectory()
  }
}

function switchTab(tab: PageTab): void {
  activeTab.value = tab
  if (tab === 'directory' && !directoryLoaded.value && !directoryLoading.value) {
    void loadDirectory()
  }
}

async function inspectUser(userId: number): Promise<void> {
  activeTab.value = 'scope'
  await onUserChanged(String(userId))
}

async function onUserChanged(value: string): Promise<void> {
  if (typeof value !== 'string') return
  const item = catalogItems.value.find(candidate =>
    String(candidate.user_id) === value && candidate.project_id === selectedProjectId.value,
  ) || catalogItems.value.find(candidate => String(candidate.user_id) === value) || null
  selectedUserId.value = value
  selectedProjectId.value = item?.project_id || ''
  await loadOverview(item)
}

async function onProjectChanged(value: string): Promise<void> {
  if (typeof value !== 'string') return
  const item = catalogItems.value.find(candidate =>
    String(candidate.user_id) === selectedUserId.value && candidate.project_id === value,
  ) || null
  await loadOverview(item)
}

async function retryOverview(): Promise<void> {
  await loadOverview(selectedItem.value)
}

function openEditForUser(userId: number, label: string, detail: UserPoolPolicyDetail | null): void {
  editTargetUserId.value = userId
  editTargetUserLabel.value = label
  editTargetInitialDetail.value = detail
  editDialogOpen.value = true
}

async function onQuotaSaved(updated: UserPoolPolicyDetail): Promise<void> {
  if (selectedUserIdNum.value === updated.user_id) {
    poolDetail.value = updated
  }
  if (selectedItem.value && selectedItem.value.user_id === updated.user_id) {
    await loadOverview(selectedItem.value)
  }
  if (directoryLoaded.value || activeTab.value === 'directory') {
    await loadDirectory()
  }
}

async function confirmResetUser(userId: number, label: string): Promise<void> {
  if (resettingUserId.value !== null) return
  const approved = await confirm(
    t('training_core.userQuota.edit.confirmResetTitle'),
    t('training_core.userQuota.edit.confirmResetBody', { user: label || `#${userId}` }),
    'warning',
  )
  if (!approved) return
  resettingUserId.value = userId
  try {
    const response = await apiCall<unknown>(
      client => client.post<unknown>(trainingEndpoints.userPools.reset(userId), {}),
      { silent: true },
    )
    if (!response) return
    showSuccess(t('training_core.userPools.messages.reset'))
    if (selectedUserIdNum.value === userId) {
      await loadPoolDetail(userId)
    }
    if (directoryLoaded.value || activeTab.value === 'directory') {
      await loadDirectory()
    }
  } catch (err: unknown) {
    showError(trainingApiErrorMessage(err, t('training_core.userPools.messages.operationFailed')))
  } finally {
    resettingUserId.value = null
  }
}

function toggleSelectAllFiltered(checked: boolean): void {
  const visibleIds = filteredDirectoryUserIds.value
  if (!visibleIds.length) return
  if (checked) {
    const merged = new Set([...selectedDirectoryUserIds.value, ...visibleIds])
    selectedDirectoryUserIds.value = Array.from(merged)
  } else {
    const removeSet = new Set(visibleIds)
    selectedDirectoryUserIds.value = selectedDirectoryUserIds.value.filter(id => !removeSet.has(id))
  }
}

function selectUnconfiguredUsers(): void {
  directoryFilter.value = 'unconfigured'
  selectedDirectoryUserIds.value = [...unconfiguredDirectoryUserIds.value]
}

function selectWarningUsers(): void {
  directoryFilter.value = 'warning'
  selectedDirectoryUserIds.value = [...warningDirectoryUserIds.value]
}

function clearDirectorySelection(): void {
  selectedDirectoryUserIds.value = []
}

async function onBatchApplied(result: { succeeded: number; failed: number }): Promise<void> {
  if (result.succeeded > 0 && selectedUserIdNum.value && selectedDirectoryUserIds.value.includes(selectedUserIdNum.value)) {
    await loadPoolDetail(selectedUserIdNum.value)
    if (selectedItem.value) await loadOverview(selectedItem.value)
  }
  await loadDirectory()
  if (result.failed === 0) {
    selectedDirectoryUserIds.value = []
  }
}

async function batchResetSelectedUsers(): Promise<void> {
  if (batchResetting.value || !selectedDirectoryUserIds.value.length) return
  const configuredTargets = selectedDirectoryUserIds.value.filter(uid => (
    directoryRows.value.some(row => row.userId === uid && row.pool !== null)
  ))
  if (!configuredTargets.length) {
    showWarning(t('training_core.userQuota.batch.noConfiguredReset'))
    return
  }
  const approved = await confirm(
    t('training_core.userQuota.batch.confirmResetTitle'),
    t('training_core.userQuota.batch.confirmResetBody', { count: configuredTargets.length }),
    'warning',
  )
  if (!approved) return

  batchResetting.value = true
  let succeeded = 0
  const failedIds: number[] = []
  try {
    let cursor = 0
    const workerCount = Math.min(4, configuredTargets.length)
    const runWorker = async (): Promise<void> => {
      while (cursor < configuredTargets.length) {
        const uid = configuredTargets[cursor]
        cursor += 1
        try {
          const response = await apiCall<unknown>(
            client => client.post<unknown>(trainingEndpoints.userPools.reset(uid), {}),
            { silent: true },
          )
          if (response) {
            succeeded += 1
          } else {
            failedIds.push(uid)
          }
        } catch {
          failedIds.push(uid)
        }
      }
    }
    await Promise.all(Array.from({ length: workerCount }, () => runWorker()))

    if (selectedUserIdNum.value && configuredTargets.includes(selectedUserIdNum.value)) {
      await loadPoolDetail(selectedUserIdNum.value)
    }
    await loadDirectory()

    if (!failedIds.length) {
      selectedDirectoryUserIds.value = []
      showSuccess(t('training_core.userQuota.batch.resetCompleted', { succeeded }))
    } else {
      selectedDirectoryUserIds.value = failedIds
      showWarning(t('training_core.userQuota.batch.resetPartialFailed', { succeeded, failed: failedIds.length }))
    }
  } finally {
    batchResetting.value = false
  }
}

function formatNumber(value: number): string {
  return Number.isInteger(value) ? value.toLocaleString() : value.toFixed(2).replace(/\.?0+$/, '')
}

function formatGpuHours(value: string | number | null | undefined): string {
  if (value === null || value === undefined || value === '') return unavailableDash
  const n = Number(value)
  if (!Number.isFinite(n)) return unavailableDash
  return `${formatNumber(n)} ${t('training_core.userQuota.monthly.unitGpuHours')}`
}

function formatMonthlyAmount(value: string | number | null | undefined, unlimited: boolean): string {
  if (unlimited || value === null || value === undefined) return t('training_core.userQuota.monthly.unlimited')
  return formatGpuHours(value)
}

function formatTime(value: string | null): string {
  if (!value) return unavailableDash
  const ts = Date.parse(value)
  return Number.isFinite(ts) ? new Date(ts).toLocaleString() : value
}

function isNegativeNumber(value: string | number | null | undefined): boolean {
  if (value === null || value === undefined || value === '') return false
  const n = Number(value)
  return Number.isFinite(n) && n < 0
}

function monthlyUsagePercent(detail: UserPoolPolicyDetail): number {
  const total = Number(detail.total_gpu_hours_per_month || 0)
  if (!Number.isFinite(total) || total <= 0) return 0
  const committed = Number(detail.used_this_cycle || 0) + Number(detail.reserved_this_cycle || 0)
  return Math.min(100, Math.max(0, Math.round((committed / total) * 100)))
}

function monthlyStatusColor(detail: UserPoolPolicyDetail): string {
  if (detail.unlimited) return 'default'
  if (detail.over_quota) return 'error'
  if (detail.near_exhausted) return 'warning'
  return 'success'
}

function monthlyStatusLabel(detail: UserPoolPolicyDetail): string {
  if (detail.unlimited) return t('training_core.userQuota.monthly.unlimited')
  if (detail.over_quota) return t('training_core.userQuota.monthly.overQuota')
  if (detail.near_exhausted) return t('training_core.userQuota.monthly.nearExhausted')
  return t('training_core.userQuota.monthly.normal')
}

function globalLimitChips(pool: {
  cpu_cores_limit: string | number | null
  cpu_model: string
  memory_gb_limit: string | number | null
  storage_gb_limit: string | number | null
  runner_kind_limit: string
}): string[] {
  const chips: string[] = []
  if (pool.cpu_cores_limit !== null && pool.cpu_cores_limit !== '') {
    chips.push(t('training_core.userQuota.monthly.cpuCores', { count: pool.cpu_cores_limit }))
  }
  if (pool.cpu_model) {
    chips.push(t('training_core.userQuota.monthly.cpuModel', { model: pool.cpu_model }))
  }
  if (pool.memory_gb_limit !== null && pool.memory_gb_limit !== '') {
    chips.push(t('training_core.userQuota.monthly.memoryGb', { value: formatNumber(Number(pool.memory_gb_limit)) }))
  }
  if (pool.storage_gb_limit !== null && pool.storage_gb_limit !== '') {
    chips.push(t('training_core.userQuota.monthly.storageGb', { value: formatNumber(Number(pool.storage_gb_limit)) }))
  }
  if (pool.runner_kind_limit) {
    chips.push(t('training_core.userQuota.monthly.runnerKind', { kind: pool.runner_kind_limit }))
  }
  return chips
}

function directoryUsagePercent(row: DirectoryRow): number {
  const total = Number(row.pool?.total_gpu_hours_per_month || 0)
  if (!Number.isFinite(total) || total <= 0) return 0
  return Math.min(100, Math.max(0, Math.round((row.committed / total) * 100)))
}

function directoryStatusColor(row: DirectoryRow): string {
  if (!row.pool) return 'default'
  if (row.pool.unlimited) return 'info'
  if (row.pool.over_quota) return 'error'
  if (row.pool.near_exhausted) return 'warning'
  return 'success'
}

function directoryStatusLabel(row: DirectoryRow): string {
  if (!row.pool) return t('training_core.userQuota.monthly.unconfigured')
  if (row.pool.unlimited) return t('training_core.userQuota.monthly.unlimited')
  if (row.pool.over_quota) return t('training_core.userQuota.monthly.overQuota')
  if (row.pool.near_exhausted) return t('training_core.userQuota.monthly.nearExhausted')
  return t('training_core.userQuota.monthly.normal')
}

function formatCount(value: number | null): string {
  if (value === null) return unavailableDash
  return value.toLocaleString()
}

function formatAmount(value: number | null, storage: boolean): string {
  return storage ? formatBytes(value) : formatCount(value)
}

function formatUsedAmount(used: number | null, storage: boolean): string {
  return formatAmount(used, storage)
}

function formatQuotaLimit(quota: number | null, used: number | null, storage: boolean): string {
  if (quota !== null) return formatAmount(quota, storage)
  if (used !== null) return t('training_core.userQuota.summary.unlimited')
  return unavailableDash
}

function formatQuotaRemaining(remaining: number | null, quota: number | null, used: number | null, storage: boolean): string {
  if (remaining !== null) return formatAmount(remaining, storage)
  if (quota === null && used !== null) return t('training_core.userQuota.summary.unlimited')
  return unavailableDash
}

function cardUsagePercent(card: SummaryCard): number | null {
  if (card.quota === null || card.quota <= 0 || card.used === null) return null
  return Math.min(100, Math.max(0, Math.round((card.used / card.quota) * 100)))
}

function cardProgressTone(card: SummaryCard): string {
  const pct = cardUsagePercent(card)
  if (pct === null) return ''
  if (pct >= 90 || isNegative(card.remaining)) return 'is-danger'
  if (pct >= 75) return 'is-warning'
  return ''
}

function cardBadgeColor(card: SummaryCard): string {
  const pct = cardUsagePercent(card)
  if (pct === null) return 'default'
  if (pct >= 90 || isNegative(card.remaining)) return 'error'
  if (pct >= 75) return 'warning'
  return 'primary'
}

function formatMemory(value: number): string {
  return `${value.toLocaleString()} ${t('training_core.userQuota.units.gib')}`
}

function formatInventory(free: number | null, total: number | null): string {
  if (free === null || total === null) return unavailableDash
  return `${free.toLocaleString()} / ${total.toLocaleString()}`
}

function formatBytes(value: number | null): string {
  if (value === null) return unavailableDash
  if (value === 0) return `0 ${t('training_core.userQuota.units.bytes')}`
  const units = ['bytes', 'kib', 'mib', 'gib', 'tib'] as const
  let current = value
  let index = 0
  while (current >= 1024 && index < units.length - 1) {
    current /= 1024
    index += 1
  }
  const precision = index === 0 ? 0 : current >= 10 ? 1 : 2
  return `${current.toFixed(precision)} ${t(`training_core.userQuota.units.${units[index]}`)}`
}

function isNegative(value: number | null): boolean {
  return value !== null && value < 0
}

function storageTypeLabel(value: string): string {
  const labels: Record<string, string> = {
    node_local: t('training_core.userQuota.types.nodeLocal'),
    shared: t('training_core.userQuota.types.shared'),
    workspace: t('training_core.userQuota.types.workspace'),
  }
  return labels[value] || value
}

onMounted(() => {
  void loadCatalog()
  if (activeTab.value === 'directory') {
    void loadDirectory()
  }
})
</script>

<style scoped>
.training-user-quota {
  display: grid;
  width: 100%;
  min-width: 0;
  max-width: var(--sm-page-max-width, 1600px);
  margin: 0 auto;
  gap: 16px;
  color: rgb(var(--v-theme-on-background));
}

.training-user-quota__header,
.training-user-quota__section-heading,
.training-user-quota__state-content {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 16px;
}

.training-user-quota__header {
  align-items: flex-end;
  flex-wrap: wrap;
}

.training-user-quota__header-actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}

.training-user-quota__heading,
.training-user-quota__title-line {
  min-width: 0;
}

.training-user-quota__breadcrumb {
  display: flex;
  flex-wrap: wrap;
  gap: 7px;
  margin-bottom: 4px;
  color: rgb(var(--v-theme-on-surface-variant));
  font-size: 0.75rem;
}

.training-user-quota__breadcrumb-current {
  color: rgb(var(--v-theme-on-surface));
  font-weight: 500;
}

.training-user-quota h1,
.training-user-quota h2 {
  margin: 0;
}

.training-user-quota h1 {
  color: rgb(var(--v-theme-on-background));
  font-size: 1.4rem;
  font-weight: 700;
  line-height: 1.3;
}

.training-user-quota__tabs-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}

.training-user-quota__segmented {
  display: inline-flex;
  align-items: center;
  padding: 3px;
  border: 1px solid rgba(var(--v-border-color), 0.16);
  border-radius: var(--sm-radius, 8px);
  background: rgba(var(--v-theme-surface-variant), 0.45);
}

.training-user-quota__segment {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 6px 14px;
  border: 0;
  border-radius: 6px;
  background: transparent;
  color: rgb(var(--v-theme-on-surface-variant));
  font-size: 0.82rem;
  font-weight: 500;
  cursor: pointer;
  white-space: nowrap;
  transition: opacity var(--tenon-motion-duration-short, 150ms) var(--tenon-motion-ease-standard, cubic-bezier(0.25, 0.1, 0.25, 1));
}

.training-user-quota__segment.is-active {
  background: rgb(var(--v-theme-surface));
  color: rgb(var(--v-theme-primary));
  font-weight: 650;
  box-shadow: 0 1px 2px rgba(15, 23, 42, 0.08);
}

.training-user-quota__selector,
.training-user-quota__section,
.training-user-quota__summary-card,
.training-user-quota__directory-card {
  background: rgb(var(--v-theme-surface));
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.14));
  border-radius: var(--sm-radius, 8px);
}

.training-user-quota__selector {
  overflow: hidden;
}

.training-user-quota__selector-controls {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 14px;
  padding: 14px 18px;
  min-width: 0;
}

.training-user-quota__selector-field {
  display: grid;
  gap: 6px;
  min-width: 0;
}

.training-user-quota__field-label {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  color: rgb(var(--v-theme-on-surface-variant));
  font-size: 0.74rem;
  font-weight: 600;
}

.training-user-quota__selector-control {
  min-width: 0;
}

.training-user-quota__monthly-strip {
  display: grid;
  grid-template-columns: minmax(0, 1.5fr) minmax(0, 1fr);
  gap: 16px;
  padding: 14px 18px;
  border-top: 1px solid rgba(var(--v-border-color), 0.12);
  background: rgba(var(--v-theme-surface-variant), 0.22);
}

.training-user-quota__monthly-budget {
  min-width: 0;
}

.training-user-quota__monthly-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px;
  margin-bottom: 10px;
}

.training-user-quota__monthly-metrics {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 10px;
}

.training-user-quota__monthly-metrics > div {
  display: grid;
  gap: 2px;
  min-width: 0;
}

.training-user-quota__monthly-metrics > div > span {
  color: rgb(var(--v-theme-on-surface-variant));
  font-size: 0.72rem;
}

.training-user-quota__monthly-metrics > div > strong {
  font-size: 0.88rem;
  font-weight: 650;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.training-user-quota__global-limits {
  display: flex;
  flex-direction: column;
  justify-content: center;
  min-width: 0;
  padding-inline-start: 16px;
  border-inline-start: 1px solid rgba(var(--v-border-color), 0.12);
}

.training-user-quota__summary {
  display: grid;
  grid-template-columns: repeat(5, minmax(0, 1fr));
  gap: 12px;
}

.training-user-quota__summary-card {
  display: flex;
  flex-direction: column;
  justify-content: space-between;
  gap: 10px;
  min-width: 0;
  padding: 12px;
}

.training-user-quota__summary-top {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
}

.training-user-quota__summary-icon {
  display: grid;
  width: 26px;
  height: 26px;
  flex: 0 0 26px;
  place-items: center;
  color: rgb(var(--v-theme-primary));
  background: rgba(var(--v-theme-primary), 0.11);
  border-radius: 6px;
}

.training-user-quota__summary-title {
  flex: 1 1 auto;
  min-width: 0;
  color: rgb(var(--v-theme-on-surface-variant));
  font-size: 0.77rem;
  font-weight: 600;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.training-user-quota__summary-badge {
  flex: 0 0 auto;
}

.training-user-quota__summary-hero {
  display: flex;
  align-items: baseline;
  gap: 6px;
  min-width: 0;
  font-variant-numeric: tabular-nums;
}

.training-user-quota__summary-used {
  font-size: 1.45rem;
  font-weight: 700;
  line-height: 1.1;
  color: rgb(var(--v-theme-on-surface));
  white-space: nowrap;
}

.training-user-quota__summary-limit {
  color: rgb(var(--v-theme-on-surface-variant));
  font-size: 0.82rem;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.training-user-quota__summary-footer {
  display: grid;
  gap: 7px;
}

.training-user-quota__progress {
  width: 100%;
  height: 4px;
  overflow: hidden;
  border-radius: 999px;
  background: rgba(var(--v-theme-on-surface), 0.08);
}

.training-user-quota__progress-bar {
  height: 100%;
  border-radius: inherit;
  background: rgb(var(--v-theme-primary));
  transition: opacity var(--tenon-motion-duration-short, 150ms) var(--tenon-motion-ease-standard, cubic-bezier(0.25, 0.1, 0.25, 1));
}

.training-user-quota__progress-bar.is-warning {
  background: rgb(var(--v-theme-warning));
}

.training-user-quota__progress-bar.is-danger {
  background: rgb(var(--v-theme-error));
}

.training-user-quota__summary-hairline {
  height: 1px;
  background: rgba(var(--v-border-color), 0.12);
}

.training-user-quota__summary-remaining {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  font-size: 0.74rem;
  color: rgb(var(--v-theme-on-surface-variant));
}

.training-user-quota__summary-remaining strong {
  color: rgb(var(--v-theme-on-surface));
  font-variant-numeric: tabular-nums;
}

.training-user-quota__muted {
  color: rgb(var(--v-theme-on-surface-variant)) !important;
  font-weight: 500;
}

.training-user-quota__section {
  min-width: 0;
  overflow: hidden;
}

.training-user-quota__section-heading {
  align-items: center;
  padding: 13px 18px;
  border-bottom: 1px solid rgba(var(--v-border-color), 0.12);
}

.training-user-quota__section-heading h2 {
  color: rgb(var(--v-theme-on-surface));
  font-size: 0.95rem;
  font-weight: 650;
}

.training-user-quota__detail-grid {
  display: grid;
  grid-template-columns: 1fr;
  gap: 16px;
}

.training-user-quota__table-wrap {
  width: 100%;
  min-width: 0;
  overflow-x: auto;
}

.training-user-quota__table {
  width: 100%;
  min-width: 580px;
  border-collapse: collapse;
}

.training-user-quota__detail-grid .training-user-quota__table {
  min-width: 340px;
}

.training-user-quota__directory-table {
  min-width: 820px;
}

.training-user-quota__table th,
.training-user-quota__table td {
  padding: 11px 16px;
  border-bottom: 1px solid rgba(var(--v-border-color), 0.1);
  color: rgb(var(--v-theme-on-surface));
  font-size: 0.82rem;
  text-align: left;
  vertical-align: middle;
}

.training-user-quota__table thead th {
  background: var(--sm-table-header-background, rgba(var(--v-theme-surface-variant), 0.45));
  color: rgb(var(--v-theme-on-surface-variant));
  font-size: 0.74rem;
  font-weight: 700;
  white-space: nowrap;
}

.training-user-quota__table tbody tr:hover td {
  background: rgba(var(--v-theme-primary), 0.03);
}

.training-user-quota__table tbody tr:last-child td {
  border-bottom: 0;
}

.training-user-quota__truncate {
  max-width: 190px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.training-user-quota__mono {
  font-variant-numeric: tabular-nums;
}

.training-user-quota__empty-cell {
  padding: 24px 16px !important;
  color: rgb(var(--v-theme-on-surface-variant)) !important;
  text-align: center !important;
}

.training-user-quota__negative {
  color: rgb(var(--v-theme-error)) !important;
}

.training-user-quota__source-notice,
.training-user-quota__state {
  margin: 0;
}

.training-user-quota__state-content {
  align-items: center;
}

.training-user-quota__loading,
.training-user-quota__empty {
  display: grid;
  min-height: 200px;
  place-content: center;
  justify-items: center;
  gap: 10px;
  padding: 24px;
  color: rgb(var(--v-theme-on-surface-variant));
  text-align: center;
  background: rgb(var(--v-theme-surface));
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.12));
  border-radius: var(--sm-radius, 8px);
}

.training-user-quota__empty strong {
  color: rgb(var(--v-theme-on-surface));
}

.training-user-quota__dir-kpis {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 12px;
}

.training-user-quota__dir-kpi {
  display: grid;
  gap: 6px;
  padding: 12px 16px;
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.14));
  border-radius: var(--sm-radius, 8px);
  background: rgb(var(--v-theme-surface));
  text-align: start;
  cursor: pointer;
  transition: opacity var(--tenon-motion-duration-short, 150ms) var(--tenon-motion-ease-standard, cubic-bezier(0.25, 0.1, 0.25, 1));
}

.training-user-quota__dir-kpi:hover {
  border-color: rgba(var(--v-theme-primary), 0.36);
}

.training-user-quota__dir-kpi.is-active {
  border-color: rgb(var(--v-theme-primary));
  background: rgba(var(--v-theme-primary), 0.06);
}

.training-user-quota__dir-kpi-label {
  color: rgb(var(--v-theme-on-surface-variant));
  font-size: 0.78rem;
  font-weight: 500;
}

.training-user-quota__dir-kpi-value {
  font-size: 1.35rem;
  font-weight: 700;
  line-height: 1.15;
  font-variant-numeric: tabular-nums;
}

.training-user-quota__directory-card {
  overflow: hidden;
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.14));
  border-radius: var(--sm-radius, 8px);
  background: rgb(var(--v-theme-surface));
}

.training-user-quota__directory-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 12px;
  padding: 12px 18px;
  border-bottom: 1px solid rgba(var(--v-border-color), 0.12);
  background: rgba(var(--v-theme-on-surface), 0.015);
}

.training-user-quota__directory-search {
  flex: 1 1 240px;
  max-width: 320px;
  min-width: 0;
}

.training-user-quota__dir-tools {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 10px;
}

.training-user-quota__directory-filters {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.training-user-quota__quick-select {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
}

.training-user-quota__batch-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 10px 14px;
  padding: 10px 18px;
  border-bottom: 1px solid rgba(var(--v-theme-primary), 0.22);
  background: rgba(var(--v-theme-primary), 0.06);
}

.training-user-quota__check-col {
  width: 44px;
  padding-inline-end: 4px !important;
}

.training-user-quota__directory-table tbody tr.is-selected {
  background: rgba(var(--v-theme-primary), 0.04);
}

.training-user-quota__dir-mobile-list {
  display: none;
}

.training-user-quota__dir-mobile-card {
  display: grid;
  gap: 10px;
  padding: 12px 14px;
  border: 1px solid rgba(var(--v-border-color), 0.14);
  border-radius: var(--sm-radius, 8px);
  background: rgb(var(--v-theme-surface));
}

.training-user-quota__dir-mobile-card.is-selected {
  border-color: rgba(var(--v-theme-primary), 0.45);
  background: rgba(var(--v-theme-primary), 0.04);
}

.training-user-quota__dir-mobile-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.training-user-quota__dir-mobile-row {
  display: grid;
  gap: 4px;
}

.training-user-quota__dir-mobile-actions {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  flex-wrap: wrap;
  gap: 6px;
  padding-top: 8px;
  border-top: 1px solid rgba(var(--v-border-color), 0.1);
}

.training-user-quota__filter-pill {
  padding: 5px 11px;
  border: 1px solid rgba(var(--v-border-color), 0.2);
  border-radius: 6px;
  background: transparent;
  color: rgb(var(--v-theme-on-surface-variant));
  font-size: 0.76rem;
  font-weight: 500;
  cursor: pointer;
  white-space: nowrap;
}

.training-user-quota__filter-pill.is-active {
  border-color: rgb(var(--v-theme-primary));
  background: rgba(var(--v-theme-primary), 0.1);
  color: rgb(var(--v-theme-primary));
  font-weight: 650;
}

.training-user-quota__dir-budget {
  display: grid;
  gap: 5px;
  min-width: 150px;
}

.training-user-quota__row-actions {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: 4px;
  white-space: nowrap;
}

@media (max-width: 1279px) {
  .training-user-quota__summary {
    grid-template-columns: repeat(3, minmax(0, 1fr));
  }

  .training-user-quota__monthly-strip {
    grid-template-columns: 1fr;
  }

  .training-user-quota__global-limits {
    padding-inline-start: 0;
    padding-top: 12px;
    border-inline-start: 0;
    border-top: 1px solid rgba(var(--v-border-color), 0.12);
  }
}

@media (min-width: 1080px) {
  .training-user-quota__detail-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}

@media (max-width: 820px) {
  .training-user-quota__header {
    align-items: flex-start;
    flex-direction: column;
  }

  .training-user-quota__summary,
  .training-user-quota__dir-kpis {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }

  .training-user-quota__monthly-metrics {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}

@media (max-width: 759px) {
  .training-user-quota__dir-table-wrap {
    display: none;
  }

  .training-user-quota__dir-mobile-list {
    display: grid;
    gap: 10px;
    padding: 12px;
  }
}

@media (max-width: 599px) {
  .training-user-quota {
    gap: 12px;
  }

  .training-user-quota__selector-controls {
    grid-template-columns: 1fr;
    gap: 10px;
    padding: 12px;
  }

  .training-user-quota__monthly-strip {
    padding: 12px;
  }

  .training-user-quota__summary {
    grid-template-columns: 1fr;
  }

  .training-user-quota__section-heading {
    padding: 12px 14px;
  }

  .training-user-quota__table th,
  .training-user-quota__table td {
    padding: 10px 12px;
  }

  .training-user-quota__directory-search {
    max-width: none;
    width: 100%;
  }
}
</style>
