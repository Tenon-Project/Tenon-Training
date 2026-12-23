<template>
  <v-container fluid class="env-settings">
    <header class="d-flex align-center flex-wrap ga-3 mb-4">
      <div>
        <h1 class="text-h6">{{ tr("title", "工作区环境设置") }}</h1>
        <p class="text-body-2 text-medium-emphasis mt-1">
          {{
            tr("subtitle", "全局资源配置与各架构镜像在工作区下次启动时生效。")
          }}
        </p>
      </div>
      <v-spacer />
      <v-chip
        v-if="ready && activeRevision"
        size="small"
        color="success"
        variant="tonal"
        >{{
          tr("activeVersion", "当前 v{seq}", { seq: activeRevision.seq })
        }}</v-chip
      >
      <v-chip
        v-if="ready && dirty"
        size="small"
        color="warning"
        variant="tonal"
        >{{ tr("unsaved", "未保存草稿") }}</v-chip
      >
      <v-btn
        v-if="canManage"
        type="button"
        variant="tonal"
        :disabled="busy"
        @click="reload"
        >{{ tr("reload", "重新加载") }}</v-btn
      >
      <v-btn
        v-if="canManage"
        type="submit"
        form="environment-draft-form"
        variant="tonal"
        :loading="saving"
        :disabled="!ready || conflict || busy || !dirty"
        >{{ tr("save", "保存草稿") }}</v-btn
      >
      <v-btn
        v-if="canManage"
        type="button"
        color="primary"
        :disabled="!canSubmit || buildActive"
        @click="ask('build', {}, tr('confirmBuild', '构建已保存的环境'))"
        >{{ tr("build", "构建环境") }}</v-btn
      >
    </header>
    <v-alert
      v-if="forbidden || !canManage"
      type="warning"
      variant="tonal"
      class="mb-4"
      >{{ tr("forbidden", "仅系统管理员可以管理工作区环境。") }}</v-alert
    >
    <v-alert
      v-if="error"
      role="alert"
      type="error"
      variant="tonal"
      class="mb-4"
      tabindex="-1"
      ref="errorSummary"
      >{{ error }}</v-alert
    >
    <v-alert
      v-if="ready && legacyBaseline"
      type="info"
      variant="tonal"
      class="mb-4"
      >{{
        tr(
          "legacyHint",
          "当前运行的是已验证的旧版镜像；旧镜像的软件配方未知。请保存新草稿并完成构建后再应用新环境，现有工作区不会被修改。",
        )
      }}</v-alert
    >
    <v-card
      v-if="ready && legacyMigration?.state === 'choose' && !forbidden"
      variant="outlined"
      class="mb-4 pa-4"
    >
      <h2 class="text-subtitle-1 mb-2">
        {{ tr("migrationTitle", "选择原可信工作区镜像") }}
      </h2>
      <p class="text-body-2 text-medium-emphasis mb-4">
        {{
          tr(
            "migrationHint",
            "同一架构存在多个已验证的旧版镜像。请为每种架构选择一个精确的镜像。导入只登记现有镜像，不重建镜像或修改工作区及数据卷。",
          )
        }}
      </p>
      <fieldset
        :disabled="busy"
        class="border-0 pa-0"
        v-for="candidate in legacyMigration.candidates"
        :key="candidate.arch"
      >
        <legend class="text-subtitle-2">{{ candidate.arch }}</legend>
        <label
          v-for="artifact in candidate.artifacts"
          :key="artifact.artifact_id"
          class="migration-choice"
        >
          <input
            type="radio"
            :name="`legacy_${candidate.arch}`"
            :value="artifact.artifact_id"
            v-model="migrationSelections[candidate.arch]"
          />
          <span
            ><strong>{{ artifact.name }} v{{ artifact.version }}</strong
            ><code class="d-block">{{ artifact.image_digest }}</code></span
          >
        </label>
      </fieldset>
      <v-btn
        color="primary"
        variant="tonal"
        type="button"
        class="mt-3"
        :disabled="!canImportLegacy"
        @click="askLegacyImport"
        >{{ tr("migrationImport", "确认并导入旧版映射") }}</v-btn
      >
    </v-card>
    <v-alert
      v-else-if="ready && legacyMigration?.state === 'ready'"
      type="info"
      variant="tonal"
      class="mb-4"
      role="status"
      >{{
        tr("migrationReady", "正在登记已验证的旧版镜像，请稍后再构建新环境。")
      }}</v-alert
    >
    <v-alert
      v-else-if="ready && legacyMigration?.state === 'blocked'"
      type="error"
      variant="tonal"
      class="mb-4"
      role="alert"
    >
      {{
        tr(
          "migrationBlocked",
          "旧版镜像无法安全迁移。禁止更新环境，请先核验并修复旧版发行记录；现有工作区保持不变。",
        )
      }}
      <p v-if="legacyMigration.message" class="mt-2">
        {{ legacyMigration.message }}
      </p>
    </v-alert>
    <v-alert v-if="conflict" type="warning" variant="tonal" class="mb-4">{{
      tr(
        "conflict",
        "服务器上的草稿已变更。请先重新加载，避免覆盖其他管理员的修改。",
      )
    }}</v-alert>
    <v-alert
      v-if="requestStatus"
      type="info"
      variant="tonal"
      class="mb-4"
      role="status"
      >{{ requestStatus
      }}<v-btn
        v-if="retryRequest"
        type="button"
        variant="text"
        :loading="saving"
        @click="retryOriginalRequest"
        >{{ tr("retryOriginal", "重试原请求") }}</v-btn
      ></v-alert
    >
    <v-progress-linear
      v-if="!ready && !error && canManage && !forbidden"
      indeterminate
    />
    <v-card v-if="ready && canManage && !forbidden" variant="outlined">
      <v-tabs v-model="tab" color="primary" show-arrows>
        <v-tab v-for="item in tabs" :key="item.value" :value="item.value">{{
          item.label
        }}</v-tab>
      </v-tabs>
      <v-divider />
      <form id="environment-draft-form" novalidate @submit.prevent="save">
        <fieldset :disabled="busy || conflict" class="pa-5 border-0">
          <legend class="visually-hidden">{{ tr("draft", "环境草稿") }}</legend>
          <section v-show="tab === 'runtime'">
            <div class="fields">
              <v-combobox
                v-model="form.code_server"
                name="code_server"
                :items="versions"
                :label="tr('version', 'code-server 版本')"
                :hint="
                  tr('versionHint', '也可输入指定的主版本.次版本.修订版本。')
                "
                persistent-hint
                required
              />
            </div>
            <p v-if="catalogUnavailable" class="text-body-2 text-warning mt-2">
              {{
                tr(
                  "catalogUnavailable",
                  "版本目录暂不可用，仍可手动输入版本，构建时将验证可信来源。",
                )
              }}
            </p>
            <fieldset class="arch-fieldset mt-5">
              <legend class="text-subtitle-2">
                {{ tr("architectures", "构建架构") }}
              </legend>
              <div class="d-flex flex-wrap ga-4">
                <label v-for="arch in arches" :key="arch" class="arch-option"
                  ><input
                    v-model="form.architectures"
                    type="checkbox"
                    name="architectures"
                    :value="arch"
                  />{{ arch }}</label
                >
              </div>
              <ul
                v-if="catalog && form.architectures.length"
                class="target-list text-body-2 text-medium-emphasis"
              >
                <li v-for="arch in form.architectures" :key="arch">
                  <strong>{{ arch }}</strong
                  >：{{
                    catalog[arch]?.length
                      ? catalog[arch].join(", ")
                      : tr("catalogMissing", "暂无可信版本")
                  }}
                </li>
              </ul>
              <p class="text-body-2 text-medium-emphasis">
                {{
                  tr(
                    "archHint",
                    "只构建选中的架构；未成功更新的架构继续使用其上一可用镜像。没有可用镜像时无法启动。",
                  )
                }}
              </p>
            </fieldset>
            <div v-if="targets.length" class="mt-5">
              <h2 class="text-subtitle-2 mb-2">
                {{ tr("activeTargets", "当前架构映射") }}
              </h2>
              <ul class="target-list">
                <li v-for="target in targets" :key="target.arch">
                  <strong>{{ target.arch }}</strong>
                  <v-chip
                    v-if="target.source_revision_seq"
                    size="x-small"
                    variant="tonal"
                    class="mx-2"
                    >v{{ target.source_revision_seq }}</v-chip
                  >
                  <span v-if="target.source_code_server" class="text-body-2"
                    >code-server {{ target.source_code_server }}</span
                  >
                  <span v-else class="text-body-2 text-medium-emphasis">{{
                    tr("legacyVersion", "继承旧版环境")
                  }}</span>
                  <code class="d-block">{{
                    target.image_digest || target.artifact_id
                  }}</code>
                </li>
              </ul>
            </div>
          </section>
          <section v-show="tab === 'packages'">
            <p class="text-body-2 text-medium-emphasis mb-4">
              {{
                tr(
                  "packageHint",
                  "选择系统软件、pip、npm 或 VS Code 扩展。版本留空时由构建器选择。",
                )
              }}
            </p>
            <div v-for="(pkg, i) in form.packages" :key="i" class="package-row">
              <v-select
                v-model="pkg.kind"
                :name="`package_kind_${i}`"
                :items="kinds"
                :label="tr('packageKind', '类型')"
              />
              <v-text-field
                v-model.trim="pkg.name"
                :name="`package_name_${i}`"
                :label="tr('packageName', '软件名称')"
                spellcheck="false"
                required
              />
              <v-text-field
                v-model.trim="pkg.version"
                :name="`package_version_${i}`"
                :label="tr('packageVersion', '版本')"
                :placeholder="tr('autoVersion', '自动选择')"
                spellcheck="false"
              />
              <v-btn
                type="button"
                icon="mdi-close"
                :aria-label="
                  tr('removePackage', '移除软件 {index}', { index: i + 1 })
                "
                variant="text"
                @click="form.packages.splice(i, 1)"
              />
            </div>
            <v-btn
              type="button"
              prepend-icon="mdi-plus"
              variant="tonal"
              :disabled="form.packages.length >= 512"
              @click="
                form.packages.push({ kind: 'system', name: '', version: null })
              "
              >{{ tr("addPackage", "添加软件") }}</v-btn
            >
          </section>
          <section v-show="tab === 'resources'">
            <div class="fields">
              <v-text-field
                v-model="cpu"
                name="cpu"
                type="number"
                step="0.001"
                min="0.1"
                max="256"
                :label="tr('cpu', 'CPU（核）')"
                required
              />
              <v-text-field
                v-model="memory"
                name="memory"
                type="number"
                step="any"
                min="0.125"
                :label="tr('memory', '内存（GiB）')"
                required
              />
              <v-text-field
                v-model="disk"
                name="disk"
                type="number"
                step="any"
                min="0.0625"
                max="10240"
                :label="tr('disk', '磁盘（GiB）')"
                required
              />
              <v-text-field
                v-model="idle"
                name="idle"
                type="number"
                step="1"
                min="1"
                max="1440"
                :label="tr('idle', '空闲自动停止（分钟）')"
                required
              />
            </div>
            <v-alert type="info" variant="tonal" class="mb-4">{{
              tr(
                "resourceHint",
                "资源变更对所有架构统一生效，不会影响正在运行的工作区。磁盘降额不会删除已有文件。",
              )
            }}</v-alert>
            <v-btn
              v-if="active"
              type="button"
              :disabled="!canSubmit || resourceOnly === false || buildActive"
              @click="
                ask(
                  'apply',
                  { build_id: null, accepted: [], confirm_partial: false },
                  tr('confirmResources', '仅应用资源配置并复用现有镜像'),
                )
              "
              >{{ tr("applyResources", "应用资源配置") }}</v-btn
            >
          </section>
          <section v-show="tab === 'scripts'">
            <v-alert type="info" variant="tonal" class="mb-4">{{
              tr(
                "scriptsHint",
                "构建脚本会在隔离的镜像构建环境中运行；启动脚本只在工作区启动时运行。请勿写入密码或令牌。",
              )
            }}</v-alert>
            <v-textarea
              v-model="form.scripts.build"
              name="build_script"
              rows="7"
              :label="tr('buildScript', '构建脚本')"
              spellcheck="false"
            />
            <v-textarea
              v-model="form.scripts.startup"
              name="startup_script"
              rows="7"
              :label="tr('startupScript', '启动脚本')"
              spellcheck="false"
            />
            <v-text-field
              v-model="form.scripts.timeout_seconds"
              name="startup_timeout"
              type="number"
              min="1"
              max="3600"
              :label="tr('startupTimeout', '启动脚本超时（秒）')"
              required
            />
          </section>
          <section v-show="tab === 'history'">
            <p class="text-body-2 text-medium-emphasis mb-4">
              {{
                tr(
                  "historyHint",
                  "保留最近三次成功应用的配置（包括仅资源变更）。回滚恢复全部配置，不删除用户文件。",
                )
              }}
            </p>
            <div
              v-if="history.length"
              class="table-scroll"
              role="region"
              tabindex="0"
              :aria-label="tr('history', '版本历史')"
            >
              <table class="history-table">
                <caption class="visually-hidden">
                  {{
                    tr("history", "版本历史")
                  }}
                </caption>
                <thead>
                  <tr>
                    <th scope="col">{{ tr("revision", "版本") }}</th>
                    <th scope="col">code-server</th>
                    <th scope="col">CPU</th>
                    <th scope="col">{{ tr("memoryCol", "内存") }}</th>
                    <th scope="col">{{ tr("diskCol", "磁盘") }}</th>
                    <th scope="col">{{ tr("idleCol", "空闲停止") }}</th>
                    <th scope="col">{{ tr("appliedAt", "应用时间") }}</th>
                    <th scope="col">{{ tr("action", "操作") }}</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="item in history.slice(0, 3)" :key="item.id">
                    <th scope="row">v{{ item.seq }}</th>
                    <td>
                      {{
                        item.code_server || tr("legacyVersion", "继承旧版环境")
                      }}
                    </td>
                    <td>{{ item.resources.cpu_millicores / 1000 }}</td>
                    <td>{{ item.resources.memory_bytes / GiB }} GiB</td>
                    <td>{{ item.resources.disk_bytes / GiB }} GiB</td>
                    <td>{{ item.resources.idle_timeout_seconds / 60 }} min</td>
                    <td>{{ dateLabel(item.applied_at) }}</td>
                    <td>
                      <v-btn
                        type="button"
                        variant="text"
                        :aria-label="
                          tr('revisionDetailsFor', '查看 v{seq} 配置', {
                            seq: item.seq,
                          })
                        "
                        @click="openRevision(item)"
                        >{{ tr("revisionDetails", "查看配置") }}</v-btn
                      >
                      <v-chip
                        v-if="item.id === active"
                        size="small"
                        color="success"
                        >{{ tr("current", "当前版本") }}</v-chip
                      ><v-btn
                        v-else
                        type="button"
                        variant="text"
                        :disabled="!canRollback"
                        @click="
                          ask(
                            'rollback',
                            { target_id: item.id },
                            tr(
                              'confirmRollback',
                              '恢复 v{seq} 的全部环境配置，并替换草稿',
                              { seq: item.seq },
                            ),
                          )
                        "
                        >{{ tr("rollback", "回滚") }}</v-btn
                      >
                    </td>
                  </tr>
                </tbody>
              </table>
            </div>
            <p v-else class="text-medium-emphasis text-center py-6">
              {{ tr("noHistory", "暂无已应用的版本") }}
            </p>
          </section>
        </fieldset>
      </form>
    </v-card>
    <v-card
      v-if="build && ready && !forbidden"
      variant="outlined"
      class="mt-5 pa-4"
    >
      <div class="d-flex align-center flex-wrap ga-3">
        <h2 class="text-subtitle-1">{{ tr("recentBuild", "最近构建") }}</h2>
        <v-chip :color="stateColor(build.state)" size="small">{{
          stateLabel(build.state)
        }}</v-chip
        ><v-spacer /><span
          v-if="!matches"
          class="text-body-2 text-medium-emphasis"
          >{{
            tr("oldBuild", "此构建与当前草稿不一致，不能应用或重试。")
          }}</span
        >
      </div>
      <ul class="attempt-list">
        <li v-for="job in build.attempts" :key="job.id" class="attempt-row">
          <div class="attempt-detail">
            <strong>{{ job.arch }}</strong
            ><v-chip :color="stateColor(job.state)" size="small">{{
              stateLabel(job.state)
            }}</v-chip
            ><span class="text-body-2 text-medium-emphasis"
              >{{ tr("attempt", "第 {number} 次", { number: job.attempt }) }}
              {{ job.stage || "" }}</span
            >
            <p v-if="job.error" class="text-error text-body-2">
              {{ job.error }}
            </p>
            <code v-if="job.digest" class="digest">{{ job.digest }}</code>
          </div>
          <div class="attempt-actions">
            <v-btn
              type="button"
              variant="text"
              size="small"
              :aria-expanded="selectedLog?.id === job.id"
              @click="toggleLog(job)"
              >{{ tr("logs", "查看日志") }}</v-btn
            >
            <v-btn
              v-if="job.state === 'failed'"
              type="button"
              variant="text"
              size="small"
              :disabled="!matches || buildActive"
              @click="
                ask(
                  'retry',
                  { build_id: build.id, arch: job.arch, number: job.attempt },
                  tr('confirmRetry', '重试构建 {arch}', { arch: job.arch }),
                )
              "
              >{{ tr("retry", "重试") }}</v-btn
            >
            <v-btn
              v-if="job.state === 'succeeded'"
              type="button"
              variant="tonal"
              size="small"
              :disabled="!matches || previewBusy || hasPreview(job.id)"
              @click="createPreview(job)"
              >{{ tr("preview", "测试环境") }}</v-btn
            >
          </div>
        </li>
      </ul>
      <div v-if="selectedLog" class="log-panel mt-3">
        <div class="d-flex align-center ga-2">
          <h3 class="text-subtitle-2">
            {{ selectedLog.arch }} · {{ tr("logs", "查看日志") }}
          </h3>
          <v-spacer /><v-btn
            type="button"
            variant="text"
            size="small"
            @click="closeLog"
            >{{ tr("closeLogs", "关闭日志") }}</v-btn
          >
        </div>
        <p v-if="logError" class="text-error text-body-2">
          {{ logError }}
          <v-btn
            type="button"
            size="small"
            variant="text"
            @click="refreshLog"
            >{{ tr("retry", "重试") }}</v-btn
          >
        </p>
        <pre
          class="build-log"
          tabindex="0"
          :aria-label="tr('logs', '查看日志')"
          >{{
            logLines.length ? logLines.join("\n") : tr("noLogs", "暂无日志")
          }}</pre>
        <p
          v-if="!logDone && !logError"
          class="text-caption text-medium-emphasis"
        >
          {{ tr("liveLogs", "构建期间自动更新日志") }}
        </p>
      </div>
      <v-alert
        v-if="build.state === 'partial'"
        type="warning"
        variant="tonal"
        class="mt-3"
        >{{
          tr(
            "partialHint",
            "部分架构构建失败。你可以重试失败的架构，或明确确认只应用成功的架构。",
          )
        }}</v-alert
      >
      <v-btn
        v-if="['partial', 'succeeded'].includes(build.state)"
        class="mt-3"
        type="button"
        color="primary"
        :disabled="!matches"
        @click="applyBuild"
        >{{ tr("apply", "应用环境") }}</v-btn
      >
    </v-card>
    <v-card
      v-if="previews.length && ready && !forbidden"
      variant="outlined"
      class="mt-5 pa-4"
    >
      <h2 class="text-subtitle-1 mb-2">{{ tr("previews", "隔离测试环境") }}</h2>
      <p class="text-body-2 text-medium-emphasis">
        {{
          tr(
            "previewHint",
            "测试环境与用户工作区隔离。点击结束可立即提交回收，离开后空闲超时清理，最长保留 30 分钟；请勿存放正式数据。",
          )
        }}
      </p>
      <ul class="attempt-list">
        <li v-for="preview in previews" :key="preview.id" class="attempt-row">
          <div>
            <strong>{{ preview.arch || preview.id }}</strong>
            <v-chip size="small" :color="stateColor(preview.state)">{{
              stateLabel(preview.state)
            }}</v-chip>
            <p class="text-body-2">
              {{ tr("expires", "到期时间") }}：{{
                dateLabel(preview.expires_at)
              }}
            </p>
            <p v-if="preview.error" class="text-error text-body-2">
              {{ preview.error }}
            </p>
          </div>
          <div class="attempt-actions">
            <v-btn
              v-if="preview.state === 'running'"
              type="button"
              :disabled="previewBusy"
              variant="tonal"
              @click="openPreview(preview)"
              >{{ tr("openPreview", "打开测试环境") }}</v-btn
            ><v-btn
              v-if="!['deleting', 'deleted'].includes(preview.state)"
              type="button"
              :disabled="previewBusy"
              variant="text"
              @click="stopPreview(preview)"
              >{{ tr("stopPreview", "结束测试") }}</v-btn
            >
          </div>
        </li>
      </ul>
    </v-card>
    <dialog
      ref="revisionDialog"
      class="confirm-dialog revision-dialog"
      aria-labelledby="environment-revision-title"
      @close="closeRevisionState"
    >
      <v-card>
        <v-card-title
          ><h1 id="environment-revision-title" class="text-h6">
            {{
              tr("revisionDetailsTitle", "环境版本 v{seq} 配置", {
                seq: revisionSelection?.seq || 0,
              })
            }}
          </h1></v-card-title
        >
        <v-card-text>
          <v-progress-linear v-if="revisionLoading" indeterminate />
          <v-alert v-else-if="revisionError" type="error" variant="tonal">{{
            revisionError
          }}</v-alert>
          <div v-else-if="revisionDetail" class="revision-detail">
            <h2 class="text-subtitle-2 mb-2">
              {{ tr("runtime", "运行环境") }}
            </h2>
            <p>
              code-server:
              {{
                revisionDetail.config.code_server ||
                tr("legacyRecipeUnknown", "旧版软件配方未记录")
              }}
            </p>
            <p>
              {{ tr("architectures", "构建架构") }}:
              {{ revisionDetail.config.architectures.join(", ") }}
            </p>
            <p>
              {{ tr("revisionHash", "配置摘要") }}:
              <code>{{ revisionDetail.config_hash }}</code>
            </p>
            <h2 class="text-subtitle-2 mt-4 mb-2">
              {{ tr("resources", "资源分配") }}
            </h2>
            <dl class="revision-resources">
              <div>
                <dt>{{ tr("cpu", "CPU（核）") }}</dt>
                <dd>
                  {{ revisionDetail.config.resources.cpu_millicores / 1000 }}
                </dd>
              </div>
              <div>
                <dt>{{ tr("memory", "内存（GiB）") }}</dt>
                <dd>
                  {{ revisionDetail.config.resources.memory_bytes / GiB }}
                </dd>
              </div>
              <div>
                <dt>{{ tr("disk", "磁盘（GiB）") }}</dt>
                <dd>{{ revisionDetail.config.resources.disk_bytes / GiB }}</dd>
              </div>
              <div>
                <dt>{{ tr("idle", "空闲自动停止（分钟）") }}</dt>
                <dd>
                  {{
                    revisionDetail.config.resources.idle_timeout_seconds / 60
                  }}
                </dd>
              </div>
            </dl>
            <h2 class="text-subtitle-2 mt-4 mb-2">
              {{ tr("revisionTargets", "实际架构镜像映射") }}
            </h2>
            <ul class="target-list">
              <li v-for="target in revisionDetail.targets" :key="target.arch">
                <strong>{{ target.arch }}</strong>
                <v-chip
                  v-if="target.source_revision_seq"
                  size="x-small"
                  variant="tonal"
                  >v{{ target.source_revision_seq }}</v-chip
                >
                {{
                  target.source_code_server
                    ? `code-server ${target.source_code_server}`
                    : tr("legacyVersion", "继承旧版环境")
                }}
                <code class="d-block">{{
                  target.image_digest || target.artifact_id
                }}</code>
              </li>
            </ul>
            <h2 class="text-subtitle-2 mt-4 mb-2">
              {{ tr("packages", "预装软件") }}
            </h2>
            <p v-if="revisionDetail.config.packages === null">
              {{ tr("legacyRecipeUnknown", "旧版软件配方未记录") }}
            </p>
            <p v-else-if="!revisionDetail.config.packages.length">
              {{ tr("noPackages", "未配置额外软件包") }}
            </p>
            <ul v-else class="target-list">
              <li
                v-for="pkg in revisionDetail.config.packages"
                :key="`${pkg.kind}:${pkg.name}`"
              >
                <strong>{{ pkg.kind }}</strong> {{ pkg.name }}
                <code>{{ pkg.version || tr("autoVersion", "自动选择") }}</code>
              </li>
            </ul>
            <h2 class="text-subtitle-2 mt-4 mb-2">
              {{ tr("scripts", "脚本") }}
            </h2>
            <p v-if="revisionDetail.config.scripts === null">
              {{ tr("legacyRecipeUnknown", "旧版软件配方未记录") }}
            </p>
            <template v-else
              ><h3 class="text-body-2 mb-1">
                {{ tr("buildScript", "构建脚本") }}
              </h3>
              <pre class="build-log">{{
                revisionDetail.config.scripts.build || "—"
              }}</pre>
              <h3 class="text-body-2 mt-2 mb-1">
                {{ tr("startupScript", "启动脚本") }}
              </h3>
              <pre class="build-log">{{
                revisionDetail.config.scripts.startup || "—"
              }}</pre>
              <p>
                {{ tr("startupTimeout", "启动脚本超时（秒）") }}:
                {{ revisionDetail.config.scripts.timeout_seconds }}
              </p></template
            >
          </div>
        </v-card-text>
        <v-card-actions
          ><v-spacer /><v-btn
            type="button"
            autofocus
            @click="revisionDialog?.close()"
            >{{ tr("closeDetails", "关闭详情") }}</v-btn
          ></v-card-actions
        >
      </v-card>
    </dialog>
    <dialog
      ref="confirmDialog"
      class="confirm-dialog"
      aria-labelledby="environment-confirm-title"
      @close="onDialogClose"
    >
      <v-card>
        <v-card-title
          ><h1 id="environment-confirm-title" class="text-h6">
            {{ tr("confirmTitle", "确认环境变更") }}
          </h1></v-card-title
        >
        <v-card-text
          >{{ prompt
          }}<label
            v-if="
              pending?.action === 'apply' &&
              pending.options.confirm_partial === true
            "
            class="d-flex align-center ga-2 mt-4"
            ><input v-model="partialConfirmed" type="checkbox" />{{
              tr("confirmPartial", "我确认只应用构建成功的架构")
            }}</label
          ></v-card-text
        >
        <v-card-actions
          ><v-spacer /><v-btn autofocus type="button" @click="closeConfirm">{{
            tr("cancel", "取消")
          }}</v-btn
          ><v-btn
            color="primary"
            type="button"
            :disabled="
              pending?.options.confirm_partial === true && !partialConfirmed
            "
            :loading="saving"
            @click="submit"
            >{{ tr("confirm", "确认") }}</v-btn
          ></v-card-actions
        >
      </v-card>
    </dialog>
  </v-container>
</template>

<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch, nextTick } from "vue";
import {
  useWorkspaceApi,
  workspaceErrorStatus,
} from "./composables/useWorkspaceApi.ts";
import {
  useWorkspaceI18n,
  type WorkspaceI18nParams,
} from "./composables/useWorkspaceI18n.ts";
import { workspaceEndpoints } from "./composables/workspaceEndpoints.ts";
import { useWorkspacePolling } from "./composables/useWorkspacePolling.ts";
import {
  exchangeWorkspaceSession,
  type WorkspaceIdeTicket,
} from "./composables/workspaceSession.ts";
import {
  ENV_ARCHITECTURES,
  GiB,
  isEnvironmentBuildActive,
  newEnvironmentRecipe,
  validateEnvironmentRecipe,
  exactScaledInteger,
  type EnvironmentBuild,
  type EnvironmentBuildAttempt,
  type EnvironmentChange,
  type EnvironmentDraft,
  type EnvironmentLogChunk,
  type EnvironmentPreview,
  type EnvironmentRecipe,
  type EnvironmentRequestStatus,
  type EnvironmentRevision,
  type EnvironmentRevisionDetail,
  type EnvironmentSnapshot,
  type LegacyEnvironmentMigration,
  type EnvironmentTarget,
} from "./types/workspaceEnvironment.ts";

const { apiCall, notify, hasPermission } = useWorkspaceApi();
const { t } = useWorkspaceI18n();
function tr(key: string, fallback: string, params?: WorkspaceI18nParams) {
  return t("training_workspace.environment." + key, fallback, params);
}
const canManage = computed(() =>
  hasPermission("plugin.training-workspace.workspace.environment.manage"),
);
const tabs = computed(() => [
  { value: "runtime", label: tr("runtime", "运行环境") },
  { value: "packages", label: tr("packages", "预装软件") },
  { value: "resources", label: tr("resources", "资源分配") },
  { value: "scripts", label: tr("scripts", "脚本") },
  { value: "history", label: tr("history", "版本历史") },
]);
const tab = ref("runtime"),
  arches = ENV_ARCHITECTURES;
const kinds = computed(() => [
  { title: tr("system", "系统软件"), value: "system" },
  { title: "pip", value: "pip" },
  { title: "npm", value: "npm" },
  { title: "VS Code", value: "extension" },
]);
const form = ref(newEnvironmentRecipe());
const cpu = ref<string | number>(2),
  memory = ref<string | number>(4),
  disk = ref<string | number>(20),
  idle = ref<string | number>(30);
const ready = ref(false),
  saving = ref(false),
  error = ref(""),
  seq = ref(0),
  forbidden = ref(false),
  conflict = ref(false);
const history = ref<EnvironmentRevision[]>([]),
  targets = ref<EnvironmentTarget[]>([]),
  resourceOnly = ref<boolean | undefined>(),
  legacyBaseline = ref(false);
const legacyMigration = ref<LegacyEnvironmentMigration | null>(null),
  migrationSelections = ref<Record<string, string>>({});
const catalog = ref<Record<string, string[]> | null>(null),
  catalogUnavailable = ref(false);
const build = ref<EnvironmentBuild | null>(null),
  active = ref<string | null>(null),
  hash = ref("");
const dirty = ref(false),
  prompt = ref(""),
  pending = ref<EnvironmentChange | null>(null),
  confirmDialog = ref<HTMLDialogElement | null>(null),
  partialConfirmed = ref(false);
const requestStatus = ref(""),
  trackingRequest = ref<{ id: string; payload?: EnvironmentChange } | null>(
    null,
  ),
  retryRequest = ref(false);
const revisionDialog = ref<HTMLDialogElement | null>(null),
  revisionSelection = ref<EnvironmentRevision | null>(null),
  revisionDetail = ref<EnvironmentRevisionDetail | null>(null),
  revisionLoading = ref(false),
  revisionError = ref("");
let revisionController: AbortController | null = null,
  resetDraftAfterRollback = false;
const selectedLog = ref<EnvironmentBuildAttempt | null>(null),
  logLines = ref<string[]>([]),
  logCursor = ref(0),
  logDone = ref(false),
  logError = ref("");
const previews = ref<EnvironmentPreview[]>([]),
  previewBusy = ref(false);
const errorSummary = ref<{ $el?: HTMLElement } | null>(null);
const busy = computed(() => saving.value || !!trackingRequest.value);
const migrationPending = computed(() =>
  Boolean(
    legacyMigration.value &&
    ["ready", "blocked", "choose"].includes(legacyMigration.value.state),
  ),
);
const canImportLegacy = computed(
  () =>
    canManage.value &&
    ready.value &&
    !forbidden.value &&
    !busy.value &&
    !active.value &&
    legacyMigration.value?.state === "choose" &&
    Boolean(legacyMigration.value.selection_hash?.match(/^[a-f0-9]{64}$/)) &&
    legacyMigration.value.candidates.length > 0 &&
    legacyMigration.value.candidates.every((c) =>
      c.artifacts.some(
        (a) => a.artifact_id === migrationSelections.value[c.arch],
      ),
    ),
);
const canSubmit = computed(
  () =>
    canManage.value &&
    ready.value &&
    !forbidden.value &&
    !busy.value &&
    !dirty.value &&
    !migrationPending.value &&
    !conflict.value &&
    !!hash.value,
);
const buildActive = computed(() => isEnvironmentBuildActive(build.value));
const canRollback = computed(
  () =>
    canManage.value &&
    ready.value &&
    !forbidden.value &&
    !busy.value &&
    !migrationPending.value &&
    !conflict.value &&
    !buildActive.value &&
    !!hash.value &&
    !!active.value,
);
function validRollbackTarget(id: unknown) {
  return (
    typeof id === "string" &&
    id !== active.value &&
    history.value.slice(0, 3).some((r) => r.id === id)
  );
}
const activeRevision = computed(() =>
  history.value.find((r) => r.id === active.value),
);
const matches = computed(
  () =>
    canSubmit.value &&
    !!build.value &&
    (build.value.applies_to_draft ?? build.value.draft_hash === hash.value),
);
const versions = computed(() =>
  Array.from(
    new Set([
      ...Object.values(catalog.value || {}).flat(),
      ...history.value.flatMap((v) => (v.code_server ? [v.code_server] : [])),
      ...(form.value.code_server ? [form.value.code_server] : []),
    ]),
  ),
);
let disposed = false,
  refreshInFlight = false,
  viewEpoch = 0,
  logEpoch = 0,
  logInFlight = false;
let refreshController: AbortController | null = null,
  logController: AbortController | null = null;
let discardDraft = false;
watch(
  [form, cpu, memory, disk, idle],
  () => {
    dirty.value = true;
  },
  { deep: true, flush: "sync" },
);
function stateLabel(value: string) {
  const labels: Record<string, string> = {
    queued: "排队中",
    running: "进行中",
    building: "构建中",
    verifying: "校验中",
    succeeded: "已完成",
    failed: "失败",
    partial: "部分成功",
    starting: "启动中",
    deleting: "清理中",
    deleted: "已清理",
    cancelled: "已取消",
    expired: "已过期",
  };
  return tr("state_" + value, labels[value] || value);
}
function stateColor(value: string) {
  return value === "succeeded" || value === "running"
    ? "success"
    : value === "failed"
      ? "error"
      : value === "partial" || value === "expired"
        ? "warning"
        : undefined;
}
function dateLabel(value: string | number) {
  const d = new Date(
    typeof value === "number" && value < 1e12 ? value * 1000 : value,
  );
  return Number.isNaN(d.getTime()) ? "—" : d.toLocaleString();
}
function fail(key: string, fallback: string) {
  error.value = tr(key, fallback);
  void nextTick(() => errorSummary.value?.$el?.focus());
}
function requestUuid() {
  if (typeof crypto.randomUUID === "function") return crypto.randomUUID();
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6] & 15) | 64;
  bytes[8] = (bytes[8] & 63) | 128;
  const hex = Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join(
    "",
  );
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}
const refreshPoll = useWorkspacePolling(
  async () => {
    await refresh();
  },
  {
    baseDelayMs: 2500,
    maxDelayMs: 15000,
    onInactive: () => refreshController?.abort(),
  },
);
const logPoll = useWorkspacePolling(
  async () => {
    await refreshLog();
  },
  {
    baseDelayMs: 2500,
    maxDelayMs: 5000,
    onInactive: () => logController?.abort(),
  },
);
function scheduleRefresh() {
  refreshPoll.schedule(
    canManage.value &&
      !disposed &&
      !forbidden.value &&
      (buildActive.value ||
        !!trackingRequest.value ||
        legacyMigration.value?.state === "ready" ||
        previews.value.some(
          (p) => !["deleted", "failed", "expired"].includes(p.state),
        )),
  );
}
function assignDraft(data: EnvironmentDraft) {
  seq.value = data.draft_seq;
  hash.value = data.draft_hash;
  active.value = data.active_revision_id;
  form.value = data.draft
    ? (JSON.parse(JSON.stringify(data.draft)) as EnvironmentRecipe)
    : newEnvironmentRecipe();
  const r = form.value.resources;
  cpu.value = r.cpu_millicores / 1000;
  memory.value = r.memory_bytes / GiB;
  disk.value = r.disk_bytes / GiB;
  idle.value = r.idle_timeout_seconds / 60;
  dirty.value = !data.draft;
  conflict.value = false;
}
async function refresh(force = false) {
  if (disposed || !canManage.value || refreshInFlight) return;
  if (!force && saving.value) {
    scheduleRefresh();
    return;
  }
  refreshInFlight = true;
  const controller = new AbortController();
  refreshController = controller;
  const epoch = viewEpoch;
  try {
    if (trackingRequest.value) await pollRequest(controller.signal);
    const data = await apiCall<EnvironmentSnapshot>(
      (client) =>
        client.get(workspaceEndpoints.environmentDraft(), {
          signal: controller.signal,
        }),
      true,
    );
    if (disposed || epoch !== viewEpoch || !canManage.value) return;
    if (!data || !Array.isArray(data.history))
      throw new Error("invalid response");
    forbidden.value = false;
    history.value = data.history;
    targets.value = data.targets || [];
    build.value = data.build;
    resourceOnly.value = data.resource_only;
    legacyBaseline.value = Boolean(
      data.active_revision_id && data.active_recipe_hash === null,
    );
    const migration = data.legacy_migration || null;
    if (
      migration?.selection_hash !== legacyMigration.value?.selection_hash ||
      migration?.state !== legacyMigration.value?.state
    ) {
      migrationSelections.value = Object.fromEntries(
        (migration?.candidates || [])
          .filter((c) => c.artifacts.length === 1)
          .map((c) => [c.arch, c.artifacts[0].artifact_id]),
      );
    }
    legacyMigration.value = migration;
    if (
      force ||
      resetDraftAfterRollback ||
      !ready.value ||
      (!dirty.value &&
        (seq.value !== data.draft_seq ||
          hash.value !== data.draft_hash ||
          active.value !== data.active_revision_id))
    ) {
      assignDraft(data);
      resetDraftAfterRollback = false;
    } else if (
      dirty.value &&
      !active.value &&
      data.active_revision_id &&
      seq.value === data.draft_seq &&
      data.active_recipe_hash === null
    ) {
      // Import creates only a baseline pointer, not a new draft. Preserve unsaved edits.
      active.value = data.active_revision_id;
      hash.value = data.draft_hash;
      conflict.value = false;
    } else if (
      dirty.value &&
      (seq.value !== data.draft_seq || active.value !== data.active_revision_id)
    )
      conflict.value = true;
    ready.value = true;
    if (
      selectedLog.value &&
      !data.build?.attempts.some((a) => a.id === selectedLog.value?.id)
    )
      closeLog();
    await refreshPreviews(controller.signal);
  } catch (e) {
    if (disposed || controller.signal.aborted || epoch !== viewEpoch) return;
    if (workspaceErrorStatus(e) === 403) {
      forbidden.value = true;
      ready.value = false;
      trackingRequest.value = null;
      requestStatus.value = "";
      retryRequest.value = false;
      revisionDialog.value?.close();
      closeRevisionState();
      closeLog();
    } else if (force || !ready.value)
      fail("loadFailure", "读取环境草稿失败，请重试。");
  } finally {
    if (refreshController === controller) refreshController = null;
    refreshInFlight = false;
    scheduleRefresh();
  }
}
async function load() {
  error.value = "";
  await refresh(true);
  await refreshCatalog();
}
async function refreshCatalog() {
  if (!canManage.value || forbidden.value || disposed) return;
  try {
    const result = await apiCall<{ architectures: Record<string, string[]> }>(
      (client) => client.get(workspaceEndpoints.environmentCatalog()),
      true,
    );
    if (!result?.architectures || typeof result.architectures !== "object")
      throw new Error("invalid catalog");
    if (!disposed) {
      catalog.value = Object.fromEntries(
        Object.entries(result.architectures)
          .filter(
            ([arch, items]) =>
              (arches as readonly string[]).includes(arch) &&
              Array.isArray(items),
          )
          .map(([arch, items]) => [
            arch,
            items.filter(
              (v) =>
                typeof v === "string" && /^\d{1,6}(?:\.\d{1,6}){2}$/.test(v),
            ),
          ]),
      );
      catalogUnavailable.value = false;
    }
  } catch {
    if (!disposed) {
      catalog.value = null;
      catalogUnavailable.value = true;
    }
  }
}
function reload() {
  if (dirty.value) {
    discardDraft = true;
    pending.value = null;
    prompt.value = tr("confirmReload", "放弃尚未保存的修改并重新加载？");
    confirmDialog.value?.showModal();
  } else void load();
}
function ask(
  action: EnvironmentChange["action"],
  options: Record<string, unknown>,
  title: string,
) {
  if (
    action === "rollback"
      ? !canRollback.value || !validRollbackTarget(options.target_id)
      : !canSubmit.value
  )
    return;
  discardDraft = false;
  partialConfirmed.value = false;
  pending.value = {
    action,
    options,
    request_id: requestUuid(),
    draft_hash: hash.value,
    base_revision_id: active.value,
  };
  prompt.value =
    action === "rollback" && dirty.value
      ? `${title}。${tr("rollbackUnsaved", "尚未保存的本地修改也将被放弃。")}`
      : title;
  confirmDialog.value?.showModal();
}
async function openRevision(item: EnvironmentRevision) {
  if (
    !canManage.value ||
    forbidden.value ||
    !history.value.slice(0, 3).some((r) => r.id === item.id)
  )
    return;
  revisionController?.abort();
  const controller = new AbortController();
  revisionController = controller;
  revisionSelection.value = item;
  revisionDetail.value = null;
  revisionLoading.value = true;
  revisionError.value = "";
  revisionDialog.value?.showModal();
  try {
    const result = await apiCall<EnvironmentRevisionDetail>(
      (client) =>
        client.get(workspaceEndpoints.environmentRevision(item.id), {
          signal: controller.signal,
        }),
      true,
    );
    if (
      disposed ||
      controller.signal.aborted ||
      revisionController !== controller
    )
      return;
    if (
      result.id !== item.id ||
      !Array.isArray(result.targets) ||
      !result.config?.resources ||
      !Array.isArray(result.config.architectures)
    )
      throw new Error("invalid revision");
    revisionDetail.value = result;
  } catch {
    if (!disposed && !controller.signal.aborted)
      revisionError.value = tr(
        "revisionLoadFailed",
        "读取版本详情失败，可能已超出历史保留范围。请重新加载。",
      );
  } finally {
    if (revisionController === controller) {
      revisionLoading.value = false;
      revisionController = null;
    }
  }
}
function closeRevisionState() {
  revisionController?.abort();
  revisionController = null;
  revisionLoading.value = false;
  revisionSelection.value = null;
  revisionDetail.value = null;
  revisionError.value = "";
}
function askLegacyImport() {
  const migration = legacyMigration.value;
  if (!migration || !canImportLegacy.value || !migration.selection_hash) return;
  discardDraft = false;
  partialConfirmed.value = false;
  const selected = Object.fromEntries(
    migration.candidates.map((c) => [
      c.arch,
      migrationSelections.value[c.arch],
    ]),
  );
  pending.value = {
    action: "legacy_import",
    options: { targets: selected },
    request_id: requestUuid(),
    draft_hash: migration.selection_hash,
    base_revision_id: null,
  };
  prompt.value = tr(
    "migrationConfirm",
    "确认登记所选原可信镜像为全局基线：{targets}。不会改写现有工作区或数据卷。",
    {
      targets: migration.candidates
        .map((c) => {
          const a = c.artifacts.find((a) => a.artifact_id === selected[c.arch]);
          return `${c.arch}: ${a?.name} v${a?.version} (${a?.image_digest})`;
        })
        .join("; "),
    },
  );
  confirmDialog.value?.showModal();
}
function closeConfirm() {
  confirmDialog.value?.close();
}
function onDialogClose() {
  pending.value = null;
  discardDraft = false;
  partialConfirmed.value = false;
}
function applyBuild() {
  const job = build.value;
  if (!job || !matches.value) return;
  const accepted = job.attempts
    .filter((a) => a.state === "succeeded")
    .map((a) => a.arch);
  if (!accepted.length) return;
  ask(
    "apply",
    { build_id: job.id, accepted, confirm_partial: job.state === "partial" },
    tr(
      "confirmApply",
      "更新 {arches} 的镜像，其余架构沿用原镜像；所有架构下次启动时应用新资源配置。",
      { arches: accepted.join(", ") },
    ),
  );
}
function terminal(
  status: EnvironmentRequestStatus,
): "success" | "failed" | null {
  const state = (status.state || status.status || "").toLowerCase();
  if (
    [
      "completed",
      "succeeded",
      "success",
      "executed",
      "applied",
      "done",
    ].includes(state)
  )
    return "success";
  if (
    [
      "failed",
      "denied",
      "rejected",
      "cancelled",
      "canceled",
      "expired",
      "error",
      "invalidated",
      "withdrawn",
      "errored",
    ].includes(state) ||
    status.outcome === "deny"
  )
    return "failed";
  return null;
}
async function pollRequest(signal?: AbortSignal) {
  const tracked = trackingRequest.value;
  if (!tracked) return;
  try {
    const st = await apiCall<EnvironmentRequestStatus>(
      (client) =>
        client.get(workspaceEndpoints.environmentRequest(tracked.id), {
          ...(signal ? { signal } : {}),
        }),
      true,
    );
    if (disposed || signal?.aborted || trackingRequest.value?.id !== tracked.id)
      return;
    const end = terminal(st);
    if (end) {
      trackingRequest.value = null;
      retryRequest.value = false;
      requestStatus.value = "";
      if (end === "failed")
        fail("requestFailed", "变更未完成或被拒绝，请在 Guard 中查看结果。");
      else {
        if (tracked.payload?.action === "rollback")
          resetDraftAfterRollback = true;
        notify(tr("requestSuccess", "环境变更已执行。"), "success");
      }
    } else {
      retryRequest.value = Boolean(
        tracked.payload && (st.state || st.status) === "submitting",
      );
      requestStatus.value = retryRequest.value
        ? tr(
            "requestUncertain",
            "暂时无法核实操作结果，可使用同一请求标识重试，避免重复执行。",
          )
        : tr(
            "requestPending",
            "变更已提交，正在等待安全审批或执行完成。可在 Guard 中查看审批。",
          );
    }
  } catch (e) {
    if (signal?.aborted) return;
    if (workspaceErrorStatus(e) === 403) {
      trackingRequest.value = null;
      retryRequest.value = false;
      requestStatus.value = "";
      fail("forbidden", "仅系统管理员可以管理工作区环境。");
    } else if (workspaceErrorStatus(e) === 404 && tracked.payload) {
      retryRequest.value = true;
      requestStatus.value = tr(
        "requestUncertain",
        "暂时无法核实操作结果，可使用同一请求标识重试，避免重复执行。",
      );
    }
  }
}
async function submit() {
  if (discardDraft) {
    closeConfirm();
    void load();
    return;
  }
  const payload = pending.value;
  if (payload?.action === "legacy_import") {
    const migrate = legacyMigration.value;
    if (
      !migrate ||
      !canImportLegacy.value ||
      migrate.selection_hash !== payload.draft_hash ||
      payload.base_revision_id !== null ||
      JSON.stringify(payload.options.targets) !==
        JSON.stringify(
          Object.fromEntries(
            migrate.candidates.map((c) => [
              c.arch,
              migrationSelections.value[c.arch],
            ]),
          ),
        )
    ) {
      closeConfirm();
      fail("migrationChanged", "旧版镜像候选已变化，请重新加载后确认。");
      return;
    }
    await submitChange(payload);
    return;
  }
  if (
    !payload ||
    (payload.action === "rollback"
      ? !canRollback.value || !validRollbackTarget(payload.options.target_id)
      : !canSubmit.value) ||
    payload.draft_hash !== hash.value ||
    payload.base_revision_id !== active.value ||
    (payload.options.confirm_partial === true && !partialConfirmed.value)
  )
    return;
  await submitChange(payload);
}
async function retryOriginalRequest() {
  const tracked = trackingRequest.value;
  if (
    !tracked?.payload ||
    !retryRequest.value ||
    saving.value ||
    !canManage.value
  )
    return;
  await submitChange(tracked.payload);
}
async function submitChange(payload: EnvironmentChange) {
  saving.value = true;
  error.value = "";
  retryRequest.value = false;
  try {
    const result = await apiCall<EnvironmentRequestStatus>(
      (client) =>
        client.post(workspaceEndpoints.environmentChanges(), payload, {
          headers: { "Idempotency-Key": payload.request_id },
        }),
      true,
    );
    if (confirmDialog.value?.open) closeConfirm();
    trackingRequest.value = null;
    requestStatus.value = "";
    const end = terminal(result);
    if (end === "failed") {
      fail("requestFailed", "变更未完成或被拒绝，请在 Guard 中查看结果。");
      return;
    }
    if (end === "success") {
      if (payload.action === "rollback") resetDraftAfterRollback = true;
      notify(tr("requestSuccess", "环境变更已执行。"), "success");
    } else {
      trackingRequest.value = {
        id: result.request_id || payload.request_id,
        payload,
      };
      requestStatus.value = tr(
        "requestPending",
        "变更已提交，正在等待安全审批或执行完成。可在 Guard 中查看审批。",
      );
    }
  } catch (e) {
    if (confirmDialog.value?.open) closeConfirm();
    const status = workspaceErrorStatus(e);
    // A lost response may represent an already accepted operation. Retain the
    // exact immutable payload and query its ID instead of creating another one.
    if (status === null || status >= 500) {
      trackingRequest.value = { id: payload.request_id, payload };
      requestStatus.value = tr(
        "requestUncertain",
        "暂时无法核实操作结果，可使用同一请求标识重试，避免重复执行。",
      );
    } else {
      trackingRequest.value = null;
      requestStatus.value = "";
      fail("requestFailed", "变更未完成或被拒绝，请在 Guard 中查看结果。");
    }
  } finally {
    saving.value = false;
    await refresh();
    scheduleRefresh();
  }
}
async function save() {
  if (
    !ready.value ||
    !canManage.value ||
    forbidden.value ||
    busy.value ||
    conflict.value
  )
    return;
  const payload: EnvironmentRecipe = {
    ...form.value,
    code_server: String(form.value.code_server || "").trim(),
    packages: form.value.packages.map((p) => ({
      ...p,
      name: String(p.name || "").trim(),
      version: p.version ? String(p.version).trim() : null,
    })),
    scripts: {
      build: String(form.value.scripts.build || ""),
      startup: String(form.value.scripts.startup || ""),
      timeout_seconds: Number(form.value.scripts.timeout_seconds),
    },
    resources: {
      cpu_millicores: exactScaledInteger(
        cpu.value,
        1000,
        form.value.resources.cpu_millicores,
      ),
      memory_bytes: exactScaledInteger(
        memory.value,
        GiB,
        form.value.resources.memory_bytes,
      ),
      disk_bytes: exactScaledInteger(
        disk.value,
        GiB,
        form.value.resources.disk_bytes,
      ),
      idle_timeout_seconds: exactScaledInteger(
        idle.value,
        60,
        form.value.resources.idle_timeout_seconds,
      ),
    },
  };
  const invalid = validateEnvironmentRecipe(payload);
  if (invalid) {
    const errors: Record<string, string> = {
      versionInvalid: "请输入有效的 code-server 版本，例如 4.150.0。",
      architecturesInvalid: "请选择至少一个构建架构。",
      resourcesInvalid:
        "资源值无效：CPU 0.1–256 核（千分之一核精度），内存至少 128 MiB，磁盘 64 MiB–10 TiB 且按 4 KiB 对齐，空闲时间 1–1440 分钟。",
      scriptsInvalid: "脚本应少于 64 KiB，超时时间应为 1–3600 秒。",
      packagesInvalid: "软件名称或版本格式不正确。",
      packagesDuplicate: "软件列表存在重复项。",
    };
    fail(invalid, errors[invalid] || "配置有误");
    return;
  }
  saving.value = true;
  error.value = "";
  viewEpoch++;
  try {
    const result = await apiCall<EnvironmentDraft>(
      (client) =>
        client.put(workspaceEndpoints.environmentDraft(), payload, {
          headers: { "If-Match": '"' + seq.value + '"' },
        }),
      true,
    );
    if (!result) throw new Error("invalid response");
    assignDraft({ ...result, draft: result.draft || payload });
    notify(tr("saved", "草稿已保存，当前运行环境保持不变。"), "success");
  } catch (e) {
    if (workspaceErrorStatus(e) === 409 || workspaceErrorStatus(e) === 412)
      conflict.value = true;
    fail("saveFailure", "保存草稿失败，请检查配置或重新加载。");
  } finally {
    saving.value = false;
    await refresh();
    scheduleRefresh();
  }
}
function closeLog() {
  logEpoch++;
  logController?.abort();
  logPoll.cancel();
  selectedLog.value = null;
  logLines.value = [];
  logCursor.value = 0;
  logDone.value = false;
  logError.value = "";
}
function toggleLog(job: EnvironmentBuildAttempt) {
  if (selectedLog.value?.id === job.id) {
    closeLog();
    return;
  }
  closeLog();
  selectedLog.value = job;
  void refreshLog();
}
async function refreshLog() {
  const job = selectedLog.value,
    b = build.value,
    epoch = logEpoch;
  if (!job || !b || disposed || logDone.value) return;
  if (logInFlight) {
    logPoll.schedule(true);
    return;
  }
  logInFlight = true;
  const controller = new AbortController();
  logController = controller;
  try {
    const chunk = await apiCall<EnvironmentLogChunk>(
      (client) =>
        client.get(workspaceEndpoints.environmentBuildLogs(b.id), {
          params: {
            arch: job.arch,
            attempt: job.attempt,
            cursor: logCursor.value,
          },
          signal: controller.signal,
        }),
      true,
    );
    if (disposed || epoch !== logEpoch) return;
    if (
      !Array.isArray(chunk.lines) ||
      !Number.isSafeInteger(chunk.next_cursor) ||
      chunk.next_cursor < logCursor.value
    )
      throw new Error("invalid logs");
    logLines.value = [...logLines.value, ...chunk.lines.map(String)].slice(
      -2000,
    );
    logCursor.value = chunk.next_cursor;
    logDone.value = chunk.done;
    logError.value = "";
  } catch (e) {
    if (!controller.signal.aborted && epoch === logEpoch)
      logError.value = tr("logFailure", "读取构建日志失败，请重试。");
  } finally {
    if (logController === controller) logController = null;
    logInFlight = false;
    if (selectedLog.value && !logDone.value && !logError.value)
      logPoll.schedule(true);
  }
}
function hasPreview(attemptId: string) {
  return previews.value.some(
    (p) =>
      p.attempt_id === attemptId &&
      !["deleted", "failed", "expired"].includes(p.state),
  );
}
async function refreshPreviews(signal?: AbortSignal) {
  if (!canManage.value || forbidden.value) return;
  try {
    const p = await apiCall<
      EnvironmentPreview[] | { previews: EnvironmentPreview[] }
    >(
      (client) =>
        client.get(workspaceEndpoints.environmentPreviews(), {
          ...(signal ? { signal } : {}),
        }),
      true,
    );
    if (!disposed && !signal?.aborted)
      previews.value = (Array.isArray(p) ? p : p.previews || []).filter(
        (x) => x.state !== "deleted",
      );
  } catch {
    /* Preview is independent; a load failure does not discard the draft. */
  }
}
async function createPreview(job: EnvironmentBuildAttempt) {
  if (
    !matches.value ||
    job.state !== "succeeded" ||
    hasPreview(job.id) ||
    previewBusy.value
  )
    return;
  previewBusy.value = true;
  try {
    const p = await apiCall<EnvironmentPreview>(
      (client) =>
        client.post(workspaceEndpoints.environmentPreviews(), {
          attempt_id: job.id,
          request_id: requestUuid(),
        }),
      true,
    );
    previews.value = [...previews.value.filter((x) => x.id !== p.id), p];
    notify(tr("previewSubmitted", "已创建隔离测试请求。"), "success");
    await refreshPreviews();
  } catch (e) {
    fail("previewFailure", "创建或打开测试环境失败，请重试。");
  } finally {
    previewBusy.value = false;
    scheduleRefresh();
  }
}
async function stopPreview(p: EnvironmentPreview) {
  if (!canManage.value || previewBusy.value) return;
  previewBusy.value = true;
  try {
    await apiCall(
      (client) => client.delete(workspaceEndpoints.environmentPreview(p.id)),
      true,
    );
    previews.value = previews.value.map((x) =>
      x.id === p.id ? { ...x, state: "deleting" } : x,
    );
    await refreshPreviews();
  } catch (e) {
    fail("previewFailure", "创建或打开测试环境失败，请重试。");
  } finally {
    previewBusy.value = false;
    scheduleRefresh();
  }
}
async function openPreview(p: EnvironmentPreview) {
  if (p.state !== "running" || !canManage.value || previewBusy.value) return;
  previewBusy.value = true;
  // Create the preview tab synchronously during user activation, sever opener, and
  // send the short-lived ticket only in its top-level POST body. Popup-blocked
  // browsers fall back to same-tab navigation and server-authoritative expiry.
  const popup = window.open("about:blank", "_blank");
  if (popup) popup.opener = null;
  try {
    const ticket = await apiCall<WorkspaceIdeTicket>(
      (client) =>
        client.post(workspaceEndpoints.environmentPreviewTicket(p.id), {}),
      true,
    );
    if (popup?.closed) return;
    await exchangeWorkspaceSession(
      ticket.workspace_id,
      ticket,
      popup?.document || document,
    );
  } catch (e) {
    popup?.close();
    fail("previewFailure", "创建或打开测试环境失败，请重试。");
  } finally {
    previewBusy.value = false;
  }
}
onMounted(load);
watch(canManage, (allowed) => {
  if (allowed) void load();
  else {
    viewEpoch++;
    refreshController?.abort();
    ready.value = false;
    trackingRequest.value = null;
    requestStatus.value = "";
    retryRequest.value = false;
    revisionDialog.value?.close();
    closeRevisionState();
    legacyMigration.value = null;
    migrationSelections.value = {};
    build.value = null;
    previews.value = [];
    closeLog();
    refreshPoll.cancel();
  }
});
onUnmounted(() => {
  disposed = true;
  closeRevisionState();
  viewEpoch++;
  refreshController?.abort();
  closeLog();
  refreshPoll.cancel();
});
</script>

<style scoped>
.env-settings {
  max-inline-size: 1100px;
  margin: auto;
  container-type: inline-size;
}
#environment-draft-form > fieldset {
  min-inline-size: 0;
  inline-size: 100%;
}
.fields,
.package-row {
  display: grid;
  gap: 1rem;
  grid-template-columns: repeat(2, minmax(0, 1fr));
}
.package-row {
  grid-template-columns: minmax(7rem, 1fr) minmax(0, 2fr) minmax(0, 1fr) auto;
  align-items: start;
}
.migration-choice {
  display: flex;
  align-items: flex-start;
  gap: 0.75rem;
  padding: 0.65rem 0;
  overflow-wrap: anywhere;
}
.migration-choice input {
  accent-color: rgb(var(--v-theme-primary));
  margin-top: 0.3rem;
  flex: none;
}
.arch-fieldset {
  border: 0;
  padding: 0;
}
.arch-option {
  display: flex;
  align-items: center;
  gap: 0.5rem;
  min-block-size: 48px;
}
.arch-option input {
  inline-size: 1.2rem;
  block-size: 1.2rem;
  accent-color: rgb(var(--v-theme-primary));
}
.visually-hidden {
  position: absolute;
  clip-path: inset(50%);
  inline-size: 1px;
  block-size: 1px;
  overflow: hidden;
  white-space: nowrap;
}
.target-list,
.attempt-list {
  list-style: none;
  margin: 0;
  padding: 0;
}
.target-list li {
  margin-block: 0.5rem;
  overflow-wrap: anywhere;
}
.attempt-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 1rem;
  border-block-end: 1px solid
    rgba(var(--v-border-color), var(--v-border-opacity));
  padding-block: 1rem;
}
.attempt-detail {
  min-inline-size: 0;
  flex: 1;
}
.attempt-detail > * {
  margin-inline-end: 0.5rem;
}
.attempt-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 0.25rem;
}
.digest {
  display: block;
  overflow-wrap: anywhere;
  font-size: 0.75rem;
}
.log-panel {
  min-inline-size: 0;
}
.build-log {
  overflow: auto;
  max-block-size: 24rem;
  min-block-size: 5rem;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  padding: 1rem;
  border-radius: 0.5rem;
  background: rgba(var(--v-theme-on-surface), 0.06);
}
.table-scroll {
  overflow: auto;
  max-inline-size: 100%;
  inline-size: 100%;
}
.history-table {
  border-collapse: separate;
  border-spacing: 0;
  inline-size: 100%;
}
.history-table :is(th, td) {
  white-space: nowrap;
  text-align: start;
  padding: 0.75rem;
  border-block-end: 1px solid
    rgba(var(--v-border-color), var(--v-border-opacity));
}
.history-table thead th {
  background: rgb(var(--v-theme-surface));
}
.history-table tbody th {
  position: sticky;
  inset-inline-start: 0;
  background: rgb(var(--v-theme-surface));
}
.confirm-dialog {
  padding: 0;
  border: 0;
  border-radius: 0.5rem;
  max-inline-size: min(90vw, 490px);
  inline-size: 100%;
  color: rgb(var(--v-theme-on-surface));
  background: rgb(var(--v-theme-surface));
}
.revision-dialog {
  max-inline-size: min(94vw, 760px);
  max-block-size: 90vh;
  overflow: auto;
}
.revision-detail {
  overflow-wrap: anywhere;
}
.revision-resources {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(8rem, 1fr));
  gap: 0.75rem;
}
.revision-resources dt {
  font-size: 0.8rem;
  opacity: 0.8;
}
.revision-resources dd {
  margin: 0;
  font-weight: 600;
}
.confirm-dialog :deep(.v-card-text) {
  overflow-wrap: anywhere;
}
.confirm-dialog::backdrop {
  background: #0008;
  overflow: hidden;
  overscroll-behavior: contain;
}
.confirm-dialog:modal {
  overscroll-behavior: contain;
}
@container (width < 700px) {
  .fields,
  .package-row {
    grid-template-columns: minmax(0, 1fr);
    gap: 0.25rem;
  }
  .package-row {
    border-block-end: 1px solid
      rgba(var(--v-border-color), var(--v-border-opacity));
    margin-block-end: 1rem;
  }
  .attempt-detail {
    flex-basis: 100%;
  }
}
</style>
