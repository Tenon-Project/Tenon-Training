<template>
  <div class="project-members">
    <header class="project-members__header">
      <div class="project-members__title-group">
        <h2>{{ t('training_core.projectMembers.title', '项目成员') }}</h2>
        <span v-if="!loading && !loadError" class="project-members__count">
          {{ t('training_core.projectMembers.count', '{count} 人', { count: members.length }) }}
        </span>
      </div>
      <div class="project-members__header-right">
        <v-text-field
          v-if="!loading && !loadError && members.length > 4"
          v-model="memberFilter"
          class="project-members__search"
          density="compact"
          variant="outlined"
          hide-details
          clearable
          prepend-inner-icon="mdi-magnify"
          :placeholder="t('training_core.projectMembers.searchPlaceholder', '搜索成员...')"
        />
        <v-btn
          v-if="canManage"
          color="primary"
          variant="flat"
          rounded="lg"
          prepend-icon="mdi-account-plus-outline"
          size="small"
          @click="addDialog = true"
        >
          {{ t('training_core.projectMembers.actions.addMember', '添加成员') }}
        </v-btn>
      </div>
    </header>

    <div v-if="loading" class="project-members__loading text-body-2 text-medium-emphasis">
      {{ t('training_core.projectMembers.loading', '加载中...') }}
    </div>
    <div v-else-if="loadError" class="pa-4">
      <v-alert type="warning" variant="tonal" density="compact" role="alert">
        {{ t('training_core.projectMembers.loadFailed') }}
        <template #append><v-btn variant="text" size="small" @click="retryRead">{{ t('training_core.common.actions.retry') }}</v-btn></template>
      </v-alert>
    </div>
    <div v-else-if="members.length === 0" class="project-members__empty">
      <v-icon icon="mdi-account-group-outline" size="36" />
      <p class="text-body-2 text-medium-emphasis mt-2 mb-0">{{ t('training_core.projectMembers.empty', '还没有项目成员') }}</p>
    </div>
    <template v-else>
      <div v-if="filteredMembers.length === 0" class="project-members__empty-filter">
        <v-icon icon="mdi-account-search-outline" size="30" aria-hidden="true" />
        <p>{{ t('training_core.projectMembers.emptyFilter', '没有找到匹配的成员') }}</p>
        <v-btn variant="tonal" size="small" rounded="lg" @click="memberFilter = ''">
          {{ t('training_core.projectMembers.actions.clearSearch', '清除搜索') }}
        </v-btn>
      </div>
      <template v-else>
      <div class="project-members__mobile-list">
        <article v-for="m in filteredMembers" :key="m.user_id" class="project-members__mobile-card">
          <div class="project-members__mobile-heading">
            <UserIdentity :user="m.user" :user-id="m.user_id" :size="28" />
            <v-chip
              v-if="!canEdit(m)"
              size="small"
              :color="roleColor(m.role)"
              variant="tonal"
              class="project-members__role-badge"
              :class="roleBadgeClass(m.role)"
              :aria-label="`${t('training_core.projectMembers.headers.role')} ${roleLabel(m.role)}`"
              :title="isOwner(m) ? t('training_core.projectMembers.ownerProtected', '所有者角色不可直接修改或移除') : undefined"
            >
              <v-icon :icon="roleIcon(m.role)" size="14" start aria-hidden="true" />
              <span>{{ roleLabel(m.role) }}</span>
            </v-chip>
            <v-btn v-if="canEdit(m)" icon="mdi-delete-outline" size="small" variant="text" color="default" rounded="lg"
              class="project-members__remove-btn training-danger-icon"
              :disabled="updatingUserId === m.user_id"
              :aria-label="t('training_core.projectMembers.actions.removeWithName', { name: memberDisplayName(m) })"
              @click="onRemove(m)" />
          </div>
          <dl class="project-members__mobile-facts">
            <div v-if="canEdit(m)">
              <dt>{{ t('training_core.projectMembers.headers.role') }}</dt>
              <dd>
                <v-select
                  :model-value="m.role"
                  :items="editableRoleOptions(m.role)"
                  item-title="label"
                  item-value="value"
                  :aria-label="t('training_core.projectMembers.actions.changeRoleFor', '修改 {name} 的角色', { name: memberDisplayName(m) })"
                  density="compact"
                  variant="outlined"
                  hide-details
                  :disabled="updatingUserId === m.user_id"
                  :loading="updatingUserId === m.user_id"
                  :menu-props="roleMenuProps"
                  class="project-members__role-select project-members__role-select--mobile"
                  :class="roleSelectClass(m.role)"
                  @update:model-value="(role) => onUpdateRole(m, String(role || ''))"
                >
                  <template #selection="{ item }">
                    <span class="project-members__role-select-value">
                      <v-icon :icon="roleIcon(String(item.value || m.role))" size="14" aria-hidden="true" />
                      <span class="project-members__role-select-text">{{ item.title }}</span>
                    </span>
                  </template>
                  <template #item="{ props: itemProps, item }">
                    <v-list-item v-bind="itemProps" :title="undefined" class="project-members__role-menu-item">
                      <template #prepend>
                        <span class="project-members__role-menu-icon" :class="`project-members__role-menu-icon--${item.value}`" aria-hidden="true">
                          <v-icon :icon="roleIcon(String(item.value || ''))" size="16" />
                        </span>
                      </template>
                      <v-list-item-title class="project-members__role-menu-title">{{ item.title }}</v-list-item-title>
                      <v-list-item-subtitle class="project-members__role-menu-hint">{{ item.raw?.hint }}</v-list-item-subtitle>
                      <template #append>
                        <v-icon v-if="m.role === item.value" icon="mdi-check" size="16" color="primary" aria-hidden="true" />
                      </template>
                    </v-list-item>
                  </template>
                </v-select>
              </dd>
            </div>
            <div><dt>{{ t('training_core.projectMembers.headers.joinedAt') }}</dt><dd class="project-members__time">{{ formatTime(m.joined_at) }}</dd></div>
          </dl>
        </article>
      </div>
      <v-table class="project-members__desktop-table sm-list-table sm-list-table--page" density="compact">
        <thead>
          <tr>
            <th class="project-members__col-user">{{ t('training_core.projectMembers.headers.user', '用户') }}</th>
            <th class="project-members__col-role">{{ t('training_core.projectMembers.headers.role', '角色') }}</th>
            <th class="project-members__col-joined">{{ t('training_core.projectMembers.headers.joinedAt', '加入时间') }}</th>
            <th class="project-members__col-actions text-end">{{ t('training_core.projectMembers.headers.actions', '操作') }}</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="m in filteredMembers" :key="m.user_id" class="project-members__row">
            <td>
              <UserIdentity :user="m.user" :user-id="m.user_id" />
            </td>
            <td>
              <v-select
                v-if="canEdit(m)"
                :model-value="m.role"
                :items="editableRoleOptions(m.role)"
                item-title="label"
                item-value="value"
                density="compact"
                variant="outlined"
                hide-details
                :disabled="updatingUserId === m.user_id"
                :loading="updatingUserId === m.user_id"
                :aria-label="t('training_core.projectMembers.actions.changeRoleFor', '修改 {name} 的角色', { name: memberDisplayName(m) })"
                :menu-props="roleMenuProps"
                class="project-members__role-select"
                :class="roleSelectClass(m.role)"
                @update:model-value="(role) => onUpdateRole(m, String(role || ''))"
              >
                <template #selection="{ item }">
                  <span class="project-members__role-select-value">
                    <v-icon :icon="roleIcon(String(item.value || m.role))" size="14" aria-hidden="true" />
                    <span class="project-members__role-select-text">{{ item.title }}</span>
                  </span>
                </template>
                <template #item="{ props: itemProps, item }">
                  <v-list-item v-bind="itemProps" :title="undefined" class="project-members__role-menu-item">
                    <template #prepend>
                      <span class="project-members__role-menu-icon" :class="`project-members__role-menu-icon--${item.value}`" aria-hidden="true">
                        <v-icon :icon="roleIcon(String(item.value || ''))" size="16" />
                      </span>
                    </template>
                    <v-list-item-title class="project-members__role-menu-title">{{ item.title }}</v-list-item-title>
                    <v-list-item-subtitle class="project-members__role-menu-hint">{{ item.raw?.hint }}</v-list-item-subtitle>
                    <template #append>
                      <v-icon v-if="m.role === item.value" icon="mdi-check" size="16" color="primary" aria-hidden="true" />
                    </template>
                  </v-list-item>
                </template>
              </v-select>
              <v-chip
                v-else
                size="small"
                :color="roleColor(m.role)"
                variant="tonal"
                class="project-members__role-badge"
                :class="roleBadgeClass(m.role)"
                :title="isOwner(m) ? t('training_core.projectMembers.ownerProtected', '所有者角色不可直接修改或移除') : undefined"
              >
                <v-icon :icon="roleIcon(m.role)" size="14" start aria-hidden="true" />
                <span>{{ roleLabel(m.role) }}</span>
              </v-chip>
            </td>
            <td><time class="project-members__time">{{ formatTime(m.joined_at) }}</time></td>
            <td class="text-end">
              <v-btn
                v-if="canEdit(m)"
                icon="mdi-delete-outline"
                size="small"
                variant="text"
                color="default"
                rounded="lg"
                class="project-members__remove-btn training-danger-icon"
                :disabled="updatingUserId === m.user_id"
                @click="onRemove(m)"
                :aria-label="t('training_core.projectMembers.actions.removeWithName', '移除 {name}', { name: memberDisplayName(m) })"
                :title="t('training_core.projectMembers.actions.removeWithName', '移除 {name}', { name: memberDisplayName(m) })"
              />
              <span v-else class="text-medium-emphasis" :title="isOwner(m) ? t('training_core.projectMembers.ownerProtected', '所有者角色不可直接修改或移除') : undefined" :aria-label="isOwner(m) ? t('training_core.projectMembers.ownerProtected', '所有者角色不可直接修改或移除') : undefined">—</span>
            </td>
          </tr>
        </tbody>
      </v-table>
      </template>
    </template>

    <v-dialog v-model="addDialog" max-width="540" scrollable>
      <v-card class="project-members__dialog">
        <v-card-title class="project-members__dialog-header">
          <div class="project-members__dialog-title">
            <span class="project-members__dialog-icon" aria-hidden="true">
              <v-icon icon="mdi-account-plus-outline" size="18" />
            </span>
            <div>
              <h3>{{ t('training_core.projectMembers.addDialog.title', '添加项目成员') }}</h3>
            </div>
          </div>
          <v-btn
            icon="mdi-close"
            size="small"
            variant="text"
            :disabled="adding"
            :aria-label="t('training_core.common.actions.close', '关闭')"
            @click="addDialog = false"
          />
        </v-card-title>
        <v-card-text class="project-members__dialog-body">
          <div class="project-members__field">
            <label>{{ t('training_core.projectMembers.addDialog.searchLabel', '搜索用户') }} <span aria-hidden="true">*</span></label>
            <v-autocomplete
              v-model="addForm.users"
              :items="userOptions"
              :loading="searching"
              v-model:search="addForm.search"
              @update:search="onSearch"
              item-title="label"
              item-value="id"
              return-object
              :value-comparator="compareUsersById"
              multiple
              chips
              closable-chips
              hide-selected
              no-filter
              :placeholder="t('training_core.projectMembers.addDialog.searchPlaceholder', '点击选择或输入用户名 / 邮箱搜索')"
              :no-data-text="searching ? t('training_core.common.loading', '加载中...') : t('training_core.projectMembers.addDialog.noCandidates', '暂无可添加的用户')"
              density="compact"
              variant="outlined"
              hide-details="auto"
              required
              :clearable="addForm.users.length > 0"
            >
              <template #item="{ props: itemProps, item }">
                <v-list-item v-bind="itemProps">
                  <template #prepend>
                    <PluginUserAvatar
                      :seed="candidateSeed(item.raw)"
                      :src="item.raw?.avatar || ''"
                      :alt="item.raw?.label || item.title"
                      :size="28"
                    />
                  </template>
                  <v-list-item-subtitle>{{ item.raw?.email || emptyText }}</v-list-item-subtitle>
                </v-list-item>
              </template>
            </v-autocomplete>
            <p class="project-members__role-hint">{{ candidateSummaryHint }}</p>
          </div>

          <div class="project-members__field">
            <label>{{ t('training_core.projectMembers.addDialog.roleLabel', '角色') }} <span aria-hidden="true">*</span></label>
            <div class="project-members__role-cards" role="radiogroup" :aria-label="t('training_core.projectMembers.addDialog.roleLabel', '角色')">
              <button
                v-for="option in assignableRoleCards"
                :key="option.value"
                type="button"
                role="radio"
                class="project-members__role-card"
                :class="{ 'project-members__role-card--active': addForm.role === option.value }"
                :aria-checked="addForm.role === option.value"
                :disabled="adding"
                @click="addForm.role = option.value"
              >
                <span class="project-members__role-card-icon" aria-hidden="true">
                  <v-icon :icon="option.icon" size="18" />
                </span>
                <span class="project-members__role-card-body">
                  <strong>{{ option.label }}</strong>
                  <span>{{ option.hint }}</span>
                </span>
                <v-icon
                  class="project-members__role-card-check"
                  :icon="addForm.role === option.value ? 'mdi-radiobox-marked' : 'mdi-radiobox-blank'"
                  :color="addForm.role === option.value ? 'primary' : undefined"
                  size="18"
                  aria-hidden="true"
                />
              </button>
            </div>
          </div>
        </v-card-text>
        <v-card-actions class="project-members__dialog-actions">
          <v-spacer />
          <v-btn variant="text" size="small" rounded="lg" :disabled="adding" @click="addDialog = false">{{ t('training_core.common.actions.cancel', '取消') }}</v-btn>
          <v-btn color="primary" variant="flat" size="small" rounded="lg" :loading="adding" :disabled="!addForm.users.length" @click="onAdd">{{ t('training_core.projectMembers.actions.add', '添加') }}</v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { PluginUserAvatar, resolveAvatarSeed } from '@tenon/plugin-ui'
import UserIdentity, { type UserIdentitySnapshot } from './UserIdentity.vue'
import { useTrainingApi } from '../composables/useTrainingApi.ts'
import { trainingEndpoints } from '../composables/trainingEndpoints.ts'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'

type ProjectRole = 'owner' | 'admin' | 'developer' | 'viewer'

interface ProjectMemberProject {
  owner_user_id?: number | string | null
}

interface ProjectMemberItem {
  user_id: number
  username?: string
  user?: UserIdentitySnapshot | null
  role: ProjectRole | string
  joined_at?: string | null
}

interface UserListItem {
  id: number
  username?: string
  real_name?: string
  display_name?: string
  email?: string
  avatar?: string
}

interface UserSearchOption {
  id: number
  username: string
  label: string
  email?: string
  avatar?: string
}

interface ListResponse<TItem> {
  list?: TItem[]
}

interface AddMemberForm {
  users: UserSearchOption[]
  role: ProjectRole
  search: string
}

interface AddMemberResponse {
  project_id: string
  user_id: number
  role: string
  created: boolean
}

interface UpdateMemberRoleResponse {
  project_id: string
  user_id: number
  previous_role?: string
  role: string
  changed: boolean
}

interface RemoveMemberResponse {
  removed: boolean
}

interface RoleOption {
  label: string
  value: ProjectRole
  icon: string
  hint: string
}

const roleMenuProps = {
  contentClass: 'project-members__role-menu',
  maxWidth: 292,
  minWidth: 244,
  offset: 4,
}

const props = defineProps<{
  projectId: string
  project: ProjectMemberProject | null
  canManage?: boolean
  active?: boolean
}>()

const { apiCall, confirm, showSuccess } = useTrainingApi()
const { t } = useTrainingI18n()

const emptyText = '-'
const members = ref<ProjectMemberItem[]>([])
const memberFilter = ref('')
const memberContexts = new WeakMap<ProjectMemberItem, { projectId: string; generation: number }>()
const loading = ref(false)
const loadError = ref(false)
let readGeneration = 0
let readController: AbortController | null = null
const addDialog = ref(false)
const adding = ref(false)
let addGeneration = 0
let roleUpdateGeneration = 0
const updatingUserId = ref<number | null>(null)
const searching = ref(false)
const searchResults = ref<UserSearchOption[]>([])
let searchTimer: ReturnType<typeof setTimeout> | null = null
let searchRequestSequence = 0

const addForm = ref<AddMemberForm>(emptyAddForm())

const filteredMembers = computed(() => {
  const q = (memberFilter.value || '').trim().toLowerCase()
  if (!q) return members.value
  return members.value.filter(item =>
    memberDisplayName(item).toLowerCase().includes(q)
    || String(item.username || '').toLowerCase().includes(q)
    || roleLabel(item.role).toLowerCase().includes(q),
  )
})

const userOptions = computed<UserSearchOption[]>(() => {
  const seen = new Set<number>()
  return [...addForm.value.users, ...searchResults.value].filter((item) => {
    if (seen.has(item.id)) return false
    seen.add(item.id)
    return true
  })
})

const roleOptions = computed<RoleOption[]>(() => [
  { label: t('training_core.projectMembers.roles.owner', '所有者'), value: 'owner', icon: 'mdi-crown-outline', hint: t('training_core.projectMembers.roleHints.owner') },
  { label: t('training_core.projectMembers.roles.admin', '管理员'), value: 'admin', icon: 'mdi-shield-account-outline', hint: t('training_core.projectMembers.roleHints.admin') },
  { label: t('training_core.projectMembers.roles.developer', '开发者'), value: 'developer', icon: 'mdi-code-tags', hint: t('training_core.projectMembers.roleHints.developer') },
  { label: t('training_core.projectMembers.roles.viewer', '查看者'), value: 'viewer', icon: 'mdi-eye-outline', hint: t('training_core.projectMembers.roleHints.viewer') },
])

const assignableRoleOptions = computed<RoleOption[]>(() =>
  roleOptions.value.filter(option => option.value !== 'owner'),
)

function editableRoleOptions(currentRole: string): RoleOption[] {
  if (!currentRole || assignableRoleOptions.value.some(option => option.value === currentRole)) {
    return assignableRoleOptions.value
  }
  return [
    { label: roleLabel(currentRole), value: 'viewer', icon: roleIcon(currentRole), hint: '' },
    ...assignableRoleOptions.value,
  ]
}

const assignableRoleCards = computed(() => [
  { value: 'developer' as ProjectRole, icon: 'mdi-code-tags', label: t('training_core.projectMembers.roles.developer', '开发者'), hint: t('training_core.projectMembers.roleHints.developer') },
  { value: 'admin' as ProjectRole, icon: 'mdi-shield-account-outline', label: t('training_core.projectMembers.roles.admin', '管理员'), hint: t('training_core.projectMembers.roleHints.admin') },
  { value: 'viewer' as ProjectRole, icon: 'mdi-eye-outline', label: t('training_core.projectMembers.roles.viewer', '查看者'), hint: t('training_core.projectMembers.roleHints.viewer') },
])

const candidateSummaryHint = computed(() => {
  if (searching.value) return t('training_core.projectMembers.addDialog.loadingCandidates', '正在加载可添加用户...')
  if (searchResults.value.length > 0) {
    return t('training_core.projectMembers.addDialog.candidatesAvailable', '可直接下拉选择，当前可选 {count} 位未加入用户', { count: searchResults.value.length })
  }
  if (addForm.value.search.trim()) {
    return t('training_core.projectMembers.addDialog.noMatchingCandidates', '未找到匹配的用户，请尝试其他关键字')
  }
  return t('training_core.projectMembers.addDialog.allUsersJoined', '当前所有活跃用户均已是项目成员')
})

function roleLabel(role: string): string {
  return roleOptions.value.find(option => option.value === role)?.label
    || t('training_core.projectMembers.roles.unknown', '未知角色')
}

function roleColor(role: string): string | undefined {
  const colors: Record<ProjectRole, string | undefined> = { owner: 'primary', admin: 'info', developer: 'secondary', viewer: undefined }
  return isProjectRole(role) ? colors[role] : undefined
}

function roleIcon(role: string): string {
  const found = roleOptions.value.find(option => option.value === role)
  return found?.icon || 'mdi-account-outline'
}

function roleSelectClass(role: string): string {
  return isProjectRole(role) ? `project-members__role-select--${role}` : 'project-members__role-select--viewer'
}

function roleBadgeClass(role: string): string {
  return isProjectRole(role) ? `project-members__role-badge--${role}` : 'project-members__role-badge--viewer'
}

function isOwner(member: ProjectMemberItem): boolean {
  return member.role === 'owner' || Number(member.user_id) === Number(props.project?.owner_user_id ?? 0)
}

function canEdit(member: ProjectMemberItem): boolean {
  const context = memberContexts.get(member)
  return Boolean(props.canManage)
    && context?.projectId === props.projectId
    && context.generation === readGeneration
    && members.value.includes(member)
    && !isOwner(member)
}

function formatTime(value: string | null | undefined): string {
  if (!value) return emptyText
  try {
    const date = new Date(value)
    if (isNaN(date.getTime())) return value
    const pad = (n: number) => String(n).padStart(2, '0')
    return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`
  } catch { return String(value) }
}

function retryRead(): void { if (!loading.value) void load() }

async function load(options: { preserveRows?: boolean } = {}): Promise<void> {
  const generation = ++readGeneration
  readController?.abort()
  const preserveRows = Boolean(options.preserveRows) && members.value.length > 0
  if (!preserveRows) members.value = []
  loadError.value = false
  loading.value = false
  if (!props.projectId) return
  const controller = new AbortController()
  readController = controller
  if (!preserveRows) loading.value = true
  try {
    const resp = await apiCall<ListResponse<ProjectMemberItem>>(c => c.get<ListResponse<ProjectMemberItem>>(trainingEndpoints.projects.members(props.projectId), { signal: controller.signal }), { silent: true })
    if (generation !== readGeneration || controller.signal.aborted) return
    if (!resp || !Array.isArray(resp.list)) {
      if (!preserveRows) loadError.value = true
      return
    }
    members.value = resp.list.map(member => ({ ...member }))
    for (const member of members.value) memberContexts.set(member, { projectId: props.projectId, generation })
  } catch {
    if (generation === readGeneration && !controller.signal.aborted && !preserveRows) loadError.value = true
  } finally {
    if (generation === readGeneration) { loading.value = false; readController = null }
  }
}

function onSearch(q: string | null): void {
  const query = String(q || '')
  addForm.value.search = query
  if (searchTimer) clearTimeout(searchTimer)
  const normalizedQuery = query.trim().toLowerCase()
  if (addForm.value.users.some(user => {
    return user.username.trim().toLowerCase() === normalizedQuery
      || user.label.trim().toLowerCase() === normalizedQuery
  })) return
  searchRequestSequence += 1
  searchResults.value = []
  searching.value = true
  searchTimer = setTimeout(() => { void loadMemberCandidates(query) }, 300)
}

async function loadMemberCandidates(query: string): Promise<void> {
  const requestSequence = ++searchRequestSequence
  const currentProjectId = props.projectId
  searching.value = true
  try {
    const resp = await apiCall<ListResponse<UserListItem>>(
      c => c.get<ListResponse<UserListItem>>(trainingEndpoints.projects.memberCandidates(currentProjectId, {
        search: query.trim(),
        limit: 20,
      })),
      { silent: true },
    )
    if (requestSequence === searchRequestSequence && currentProjectId === props.projectId) {
      searchResults.value = (resp?.list ?? []).map(toUserSearchOption)
    }
  } catch {
    if (requestSequence === searchRequestSequence && currentProjectId === props.projectId) searchResults.value = []
  } finally {
    if (requestSequence === searchRequestSequence && currentProjectId === props.projectId) searching.value = false
  }
}

async function onAdd(): Promise<void> {
  const selectedUsers = [...addForm.value.users]
  const currentProjectId = props.projectId
  const role = addForm.value.role
  if (!selectedUsers.length || !currentProjectId || !props.canManage || adding.value || !isProjectRole(role)) return
  const generation = ++addGeneration
  const current = (): boolean => generation === addGeneration && currentProjectId === props.projectId && Boolean(props.canManage)
  adding.value = true
  try {
    for (const selected of selectedUsers) {
      if (!current()) return
      await apiCall<AddMemberResponse>(c => c.post<AddMemberResponse>(trainingEndpoints.projects.addMember(currentProjectId), {
        user_id: selected.id,
        role,
      }))
    }
    if (!current()) return
    showSuccess(t('training_core.projectMembers.messages.addedCount', '已添加 {count} 名成员', { count: selectedUsers.length }))
    addDialog.value = false
    addForm.value = emptyAddForm()
    await load()
  } catch { /* handled */ }
  finally { if (generation === addGeneration) adding.value = false }
}

async function onUpdateRole(member: ProjectMemberItem, newRole: string): Promise<void> {
  if (
    !canEdit(member)
    || !members.value.some(item => item.user_id === member.user_id)
    || !isProjectRole(newRole)
    || newRole === 'owner'
    || member.role === newRole
    || !props.projectId
    || updatingUserId.value === member.user_id
  ) return
  const generation = ++roleUpdateGeneration
  const currentProjectId = props.projectId
  updatingUserId.value = member.user_id
  try {
    await apiCall<UpdateMemberRoleResponse>(c => c.post<UpdateMemberRoleResponse>(
      trainingEndpoints.projects.updateMemberRole(currentProjectId, member.user_id),
      { role: newRole },
    ))
    if (generation !== roleUpdateGeneration || !canEdit(member)) return
    member.role = newRole
    showSuccess(t('training_core.projectMembers.messages.roleUpdated', '角色已更新'))
    await load({ preserveRows: true })
  } catch { /* handled */ }
  finally {
    if (generation === roleUpdateGeneration) updatingUserId.value = null
  }
}

async function onRemove(member: ProjectMemberItem): Promise<void> {
  const currentProjectId = props.projectId
  if (!currentProjectId || !canEdit(member) || !members.value.some(item => item.user_id === member.user_id)) return
  if (!await confirm(
    t('training_core.common.confirmAction', '确认操作'),
    t('training_core.projectMembers.confirm.remove', '移除成员 {name}？', { name: memberDisplayName(member) }),
  )) return
  if (currentProjectId !== props.projectId || !canEdit(member)) return
  try {
    await apiCall<RemoveMemberResponse>(c => c.post<RemoveMemberResponse>(
      trainingEndpoints.projects.removeMember(currentProjectId, member.user_id),
      {},
    ))
    if (!canEdit(member)) return
    showSuccess(t('training_core.projectMembers.messages.removed', '成员已移除'))
    await load({ preserveRows: true })
  } catch { /* handled */ }
}

function memberDisplayName(member: ProjectMemberItem): string {
  return member.user?.display_name
    || member.user?.real_name
    || member.username
    || t('training_core.userIdentity.fallback', '未知用户')
}

function toUserSearchOption(item: UserListItem): UserSearchOption {
  const username = (item.username || '').trim()
  const displayName = item.display_name?.trim()
    || item.real_name?.trim()
    || username
    || item.email?.trim()
    || t('training_core.userIdentity.fallback', '未知用户')
  return {
    id: item.id,
    username: username || displayName,
    label: username && username !== displayName ? `${displayName} · ${username}` : displayName,
    email: item.email,
    avatar: item.avatar,
  }
}

/** 候选项头像 seed 走宿主统一口径（username 优先），保证与顶栏/列表头像一致。 */
function candidateSeed(option: UserSearchOption | null | undefined): string {
  return resolveAvatarSeed(option ?? { username: '' })
}
function compareUsersById(left: unknown, right: unknown): boolean {
  const leftId = typeof left === 'object' && left !== null && 'id' in left
    ? Number((left as { id?: unknown }).id)
    : Number(left)
  const rightId = typeof right === 'object' && right !== null && 'id' in right
    ? Number((right as { id?: unknown }).id)
    : Number(right)
  return Number.isFinite(leftId) && leftId === rightId
}

function emptyAddForm(): AddMemberForm {
  return { users: [], role: 'developer', search: '' }
}

function isProjectRole(value: string): value is ProjectRole {
  return value === 'owner' || value === 'admin' || value === 'developer' || value === 'viewer'
}

watch(() => props.projectId, () => {
  addGeneration++
  roleUpdateGeneration++
  updatingUserId.value = null
  adding.value = false
  searchRequestSequence++
  if (searchTimer) clearTimeout(searchTimer)
  searching.value = false
  searchResults.value = []
  addDialog.value = false
  memberFilter.value = ''
  addForm.value = emptyAddForm()
  void load()
}, { immediate: true, flush: 'sync' })
watch(() => props.canManage, (allowed) => {
  if (allowed) return
  addGeneration++
  roleUpdateGeneration++
  updatingUserId.value = null
  adding.value = false
  searchRequestSequence++
  if (searchTimer) clearTimeout(searchTimer)
  searching.value = false
  searchResults.value = []
  addDialog.value = false
}, { flush: 'sync' })
onBeforeUnmount(() => { readGeneration++; addGeneration++; roleUpdateGeneration++; updatingUserId.value = null; readController?.abort(); searchRequestSequence++; if (searchTimer) clearTimeout(searchTimer) })
watch(() => props.active, active => { if (active === false) addDialog.value = false })
watch(addDialog, (opened) => {
  if (opened) {
    void loadMemberCandidates('')
    return
  }
  searchRequestSequence += 1
  searchResults.value = []
  addForm.value = emptyAddForm()
})
</script>

<style scoped>
.project-members :deep(.v-btn:not(.v-btn--icon):not(.v-tab):not(.v-btn-group > .v-btn)) {
  border-radius: var(--sm-radius, 8px) !important;
}

.project-members__header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  min-height: 50px;
  padding: 10px 16px;
  gap: 12px;
  flex-wrap: wrap;
  border-bottom: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.14));
  background: color-mix(in srgb, rgb(var(--v-theme-surface-variant)) 20%, rgb(var(--v-theme-surface)));
}

.project-members__title-group {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}

.project-members__title-group h2 {
  margin: 0;
  color: rgb(var(--v-theme-on-surface));
  font-size: 14.5px;
  font-weight: 650;
  line-height: 1.3;
}

.project-members__count {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  height: 20px;
  padding: 0 7px;
  border-radius: 999px;
  background: rgba(var(--v-theme-surface-variant), 0.85);
  color: rgba(var(--v-theme-on-surface), 0.72);
  font-size: 11.5px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
}

.project-members__header-right {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.project-members__search {
  width: 210px;
}

.project-members__loading {
  padding: 32px 16px;
  text-align: center;
}

.project-members__desktop-table {
  border: 0;
  border-radius: 0;
}

.project-members :deep(.project-members__desktop-table.v-table) {
  border: 0;
  border-radius: 0;
}

.project-members__desktop-table :deep(thead th) {
  height: 38px;
  font-size: 0.75rem;
  font-weight: 600;
  color: rgba(var(--v-theme-on-surface), 0.72);
  background: color-mix(in srgb, rgb(var(--v-theme-surface-variant)) 26%, rgb(var(--v-theme-surface)));
  border-bottom: 1px solid rgba(var(--v-border-color), 0.14);
}

.project-members__desktop-table :deep(td) {
  height: 54px;
  padding-block: 8px;
}

.project-members__desktop-table :deep(tbody tr:last-child td) {
  border-bottom: 0 !important;
}

.project-members__row {
  transition: opacity var(--tenon-motion-duration-short, 150ms) var(--tenon-motion-ease-standard, cubic-bezier(0.25, 0.1, 0.25, 1));
}

.project-members__row:hover {
  background: rgba(var(--v-theme-primary), 0.035);
}

.project-members__col-user { width: 42%; min-width: 200px; }
.project-members__col-role { width: 24%; min-width: 140px; }
.project-members__col-joined { width: 22%; min-width: 112px; }
.project-members__col-actions { width: 12%; min-width: 68px; }

.project-members__role-select {
  --role-fg: rgba(var(--v-theme-on-surface), 0.86);
  --role-bg: rgba(var(--v-theme-surface-variant), 0.48);
  --role-bg-hover: rgba(var(--v-theme-surface-variant), 0.72);
  --role-border: rgba(var(--v-border-color), 0.24);
  display: inline-grid;
  flex: 0 0 auto;
  width: fit-content;
  min-width: 104px;
  max-width: 168px;
  vertical-align: middle;
}

.project-members__role-select--admin {
  --role-fg: rgb(var(--v-theme-info));
  --role-bg: rgba(var(--v-theme-info), 0.09);
  --role-bg-hover: rgba(var(--v-theme-info), 0.15);
  --role-border: rgba(var(--v-theme-info), 0.28);
}

.project-members__role-select--developer {
  --role-fg: rgb(var(--v-theme-secondary));
  --role-bg: rgba(var(--v-theme-secondary), 0.1);
  --role-bg-hover: rgba(var(--v-theme-secondary), 0.16);
  --role-border: rgba(var(--v-theme-secondary), 0.28);
}

.project-members__role-select--viewer {
  --role-fg: rgba(var(--v-theme-on-surface), 0.78);
  --role-bg: rgba(var(--v-theme-surface-variant), 0.52);
  --role-bg-hover: rgba(var(--v-theme-surface-variant), 0.82);
  --role-border: rgba(var(--v-border-color), 0.26);
}

.project-members__role-select :deep(.v-field) {
  --v-input-control-height: 28px;
  --v-input-padding-top: 0px;
  --v-field-padding-top: 0px;
  --v-field-padding-bottom: 0px;
  --v-field-padding-start: 9px;
  --v-field-padding-end: 5px;
  --v-field-input-padding-top: 0px;
  --v-field-input-padding-bottom: 0px;
  min-block-size: 28px;
  border-radius: 6px;
  background: var(--role-bg);
  color: var(--role-fg);
  font-size: 12.5px;
  font-weight: 600;
  letter-spacing: 0;
  line-height: 1.2;
  transition: opacity var(--tenon-motion-duration-short, 150ms) var(--tenon-motion-ease-standard, cubic-bezier(0.25, 0.1, 0.25, 1));
}

.project-members__role-select:hover :deep(.v-field:not(.v-field--disabled)) {
  background: var(--role-bg-hover);
}

.project-members__role-select :deep(.v-field__outline) {
  --v-field-border-opacity: 1;
  color: var(--role-border);
}

.project-members__role-select:hover :deep(.v-field:not(.v-field--disabled) .v-field__outline) {
  --v-field-border-opacity: 1;
  color: color-mix(in srgb, var(--role-fg) 42%, transparent);
}

.project-members__role-select :deep(.v-field--focused .v-field__outline) {
  --v-field-border-opacity: 1;
  color: rgb(var(--v-theme-primary));
}

.project-members__role-select :deep(.v-field--focused) {
  box-shadow: 0 0 0 2px rgba(var(--v-theme-primary), 0.14);
}

.project-members__role-select :deep(.v-field__field) {
  min-width: max-content;
  align-items: center;
}

.project-members__role-select :deep(.v-field__input) {
  min-block-size: 28px;
  padding-block: 0;
  align-items: center;
  flex-wrap: nowrap;
}

.project-members__role-select :deep(.v-select__selection) {
  margin: 0;
  max-width: 100%;
  min-inline-size: 0;
}

.project-members__role-select :deep(.v-field__append-inner) {
  padding-top: 0;
  align-items: center;
  margin-inline-start: 1px;
}

.project-members__role-select :deep(.v-select__menu-icon) {
  font-size: 16px;
  opacity: 0.78;
  color: var(--role-fg);
  margin-inline-start: 2px;
}

.project-members__role-select-value {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  min-inline-size: 0;
  white-space: nowrap;
}

.project-members__role-select-text {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.project-members__role-badge {
  min-block-size: 26px;
  padding-inline: 9px;
  border-radius: 6px !important;
  font-size: 12.5px;
  font-weight: 600;
  letter-spacing: 0;
}

.project-members__remove-btn {
  opacity: 0.78;
  transition: opacity var(--tenon-motion-duration-short, 150ms) var(--tenon-motion-ease-standard, cubic-bezier(0.25, 0.1, 0.25, 1));
}

.project-members__row:hover .project-members__remove-btn,
.project-members__remove-btn:focus-visible {
  opacity: 1;
}

@media (pointer: coarse) {
  .project-members__role-select :deep(.v-field),
  .project-members__role-select :deep(.v-field__input) {
    min-block-size: 44px;
  }

  .project-members__remove-btn {
    min-inline-size: 44px;
    min-block-size: 44px;
  }
}

.project-members__empty-filter {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 8px;
  padding: 36px 20px;
  text-align: center;
  color: rgba(var(--v-theme-on-surface), 0.64);
}

.project-members__empty-filter p {
  margin: 0;
  font-size: 13px;
}

:global(.project-members__role-menu) {
  border-radius: var(--sm-radius, 8px) !important;
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.16));
  box-shadow: 0 10px 28px rgba(15, 23, 42, 0.12) !important;
  overflow: hidden;
}

:global(.v-theme--dark .project-members__role-menu) {
  box-shadow: 0 12px 32px rgba(0, 0, 0, 0.42) !important;
}

:global(.project-members__role-menu .v-list) {
  padding: 4px;
}

:global(.project-members__role-menu-item) {
  min-height: 46px !important;
  border-radius: 6px !important;
  padding: 6px 10px !important;
  margin-bottom: 2px;
}

:global(.project-members__role-menu-item:last-child) {
  margin-bottom: 0;
}

:global(.project-members__role-menu-item .v-list-item__prepend) {
  align-self: flex-start;
  margin-top: 2px;
}

:global(.project-members__role-menu-icon) {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 26px;
  height: 26px;
  margin-inline-end: 10px;
  border-radius: 6px;
  background: rgba(var(--v-theme-surface-variant), 0.58);
  color: rgba(var(--v-theme-on-surface), 0.78);
}

:global(.project-members__role-menu-icon--admin) {
  background: rgba(var(--v-theme-info), 0.12);
  color: rgb(var(--v-theme-info));
}

:global(.project-members__role-menu-icon--developer) {
  background: rgba(var(--v-theme-secondary), 0.12);
  color: rgb(var(--v-theme-secondary));
}

:global(.project-members__role-menu-title) {
  font-size: 13px !important;
  font-weight: 600 !important;
  line-height: 1.3 !important;
}

:global(.project-members__role-menu-hint) {
  font-size: 11.5px !important;
  line-height: 1.35 !important;
  white-space: normal !important;
  -webkit-line-clamp: 2 !important;
  margin-top: 2px;
}

.project-members__time {
  color: rgba(var(--v-theme-on-surface), 0.66);
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 12px;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.project-members__mobile-list { display: none; }

@media (max-width: 599px) {
  .project-members__header-right {
    width: 100%;
    justify-content: flex-end;
  }
  .project-members__search {
    flex: 1 1 160px;
    width: auto;
  }
  .project-members__desktop-table { display: none; }
  .project-members__mobile-list { display: grid; padding: 0 14px; }
  .project-members__mobile-card { min-width: 0; padding: 10px 0; border-bottom: 1px solid rgba(var(--v-border-color), 0.2); }
  .project-members__mobile-card:first-child { padding-top: 10px; }
  .project-members__mobile-card:last-child { border-bottom: 0; padding-bottom: 10px; }
  .project-members__mobile-heading { display: flex; align-items: center; gap: 8px; min-width: 0; }
  .project-members__mobile-heading > :first-child { flex: 1; min-width: 0; }
  .project-members__mobile-facts { display: grid; gap: 8px; margin: 6px 0 0; }
  .project-members__mobile-facts > div { display: grid; grid-template-columns: minmax(64px, 0.4fr) minmax(0, 1fr); gap: 12px; align-items: center; }
  .project-members__mobile-facts dt { font-size: 12px; color: rgba(var(--v-theme-on-surface), var(--v-medium-emphasis-opacity)); }
  .project-members__mobile-facts dd { min-width: 0; margin: 0; font-size: 13px; overflow-wrap: anywhere; }
  .project-members__role-select--mobile :deep(.v-field),
  .project-members__role-select--mobile :deep(.v-field__input) {
    min-block-size: 36px;
  }
}

.project-members__empty {
  display: flex;
  flex-direction: column;
  align-items: center;
  padding: 44px 20px;
  text-align: center;
  color: rgba(var(--v-theme-on-surface), 0.6);
}

.project-members__dialog {
  border-radius: var(--sm-radius, 8px);
}

.project-members__dialog-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  min-height: 48px;
  padding: 10px 18px;
  border-bottom: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.14));
}

.project-members__dialog-title {
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
}

.project-members__dialog-title h3 {
  margin: 0;
  font-size: 15px;
  font-weight: 650;
  color: rgb(var(--v-theme-on-surface));
  line-height: 1.3;
}

.project-members__dialog-title p {
  margin: 2px 0 0;
  font-size: 12px;
  color: rgba(var(--v-theme-on-surface), 0.6);
  line-height: 1.35;
}

.project-members__dialog-icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
  width: 28px;
  height: 28px;
  border-radius: 6px;
  color: rgb(var(--v-theme-primary));
  background: rgba(var(--v-theme-primary), 0.12);
}

.project-members__dialog-body {
  display: flex;
  flex-direction: column;
  gap: 14px;
  padding: 16px 18px;
}

.project-members__field {
  display: grid;
  gap: 6px;
  min-width: 0;
}

.project-members__field label {
  color: rgba(var(--v-theme-on-surface), 0.86);
  font-size: 13px;
  font-weight: 600;
  line-height: 1.35;
}

.project-members__field label span {
  margin-left: 3px;
  color: rgb(var(--v-theme-error));
}

.project-members__role-cards {
  display: grid;
  gap: 8px;
}

.project-members__role-card {
  display: grid;
  grid-template-columns: auto minmax(0, 1fr) auto;
  align-items: center;
  gap: 10px;
  width: 100%;
  padding: 10px 12px;
  border-radius: 8px;
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.18));
  background: rgba(var(--v-theme-surface-variant), 0.18);
  color: rgb(var(--v-theme-on-surface));
  text-align: left;
  cursor: pointer;
  transition: opacity var(--tenon-motion-duration-short, 150ms) var(--tenon-motion-ease-standard, cubic-bezier(0.25, 0.1, 0.25, 1));
}

.project-members__role-card:hover {
  background: rgba(var(--v-theme-surface-variant), 0.34);
}

.project-members__role-card--active {
  border-color: rgb(var(--v-theme-primary));
  background: rgba(var(--v-theme-primary), 0.08);
}

.project-members__role-card-icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 30px;
  height: 30px;
  border-radius: 6px;
  background: rgba(var(--v-theme-surface-variant), 0.5);
  color: rgba(var(--v-theme-on-surface), 0.78);
}

.project-members__role-card--active .project-members__role-card-icon {
  background: rgba(var(--v-theme-primary), 0.14);
  color: rgb(var(--v-theme-primary));
}

.project-members__role-card-body {
  display: grid;
  gap: 2px;
  min-width: 0;
}

.project-members__role-card-body strong {
  font-size: 13px;
  font-weight: 600;
  line-height: 1.3;
}

.project-members__role-card-body span {
  font-size: 12px;
  color: rgba(var(--v-theme-on-surface), 0.62);
  line-height: 1.4;
}

.project-members__role-card-check {
  flex-shrink: 0;
  color: rgba(var(--v-theme-on-surface), 0.38);
}

.project-members__role-hint {
  margin: 2px 0 0;
  color: rgba(var(--v-theme-on-surface), 0.62);
  font-size: 12px;
  line-height: 1.45;
}

.project-members__dialog-actions {
  gap: 8px;
  padding: 12px 20px;
  border-top: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.14));
}
</style>
