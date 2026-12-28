import { flushPromises, mount } from '@vue/test-utils'
import { computed, defineComponent, h, inject, provide, ref } from 'vue'
import { describe, expect, it, vi } from 'vitest'
import DatasetUploadDialog from '@plugin/components/DatasetUploadDialog.vue'

vi.mock('vue-router', () => ({
  useRoute: () => ({ params: {}, path: '/plugins/training-core/projects/project-1/datasets' }),
}))

interface ToggleContext {
  value: ReturnType<typeof computed>
  select: (value: string) => void
}

const stubs = {
  CredField: {
    props: ['label', 'value'],
    template: '<div class="cred-field"><span>{{ label }}</span><code>{{ value }}</code></div>',
  },
  DatasetSftpCredentials: false,
  VAlert: { props: ['type'], template: '<aside :data-type="type"><slot /></aside>' },
  VChip: { template: '<span><slot /></span>' },
  VSpacer: { template: '<span />' },
  VBtn: defineComponent({
    props: ['disabled', 'loading', 'ariaLabel', 'value'],
    emits: ['click'],
    setup(props, { emit, slots }) {
      const toggle = inject<ToggleContext | null>('testBtnToggle', null)
      return () => h('button', {
        type: 'button',
        'aria-label': props.ariaLabel,
        disabled: Boolean(props.disabled || props.loading),
        'data-active': toggle && props.value === toggle.value.value ? 'true' : undefined,
        onClick: () => {
          if (toggle && props.value !== undefined) toggle.select(String(props.value))
          emit('click')
        },
      }, slots.default?.())
    },
  }),
  VBtnToggle: defineComponent({
    props: ['modelValue'],
    emits: ['update:modelValue', 'blur'],
    setup(props, { emit, slots }) {
      provide('testBtnToggle', {
        value: computed(() => props.modelValue),
        select: (value: string) => emit('update:modelValue', value),
      })
      return () => h('div', { role: 'group' }, slots.default?.())
    },
  }),
  VChip: { template: '<span><slot /></span>' },
  VSpacer: { template: '<span />' },
  VCard: { template: '<section><slot /></section>' },
  VCardActions: { template: '<footer><slot /></footer>' },
  VCardText: { template: '<main><slot /></main>' },
  VCardTitle: { template: '<header><slot /></header>' },
  VDialog: {
    props: {
      modelValue: Boolean,
      persistent: Boolean,
    },
    emits: ['update:modelValue'],
    template: '<div v-if="modelValue" role="dialog" :data-persistent="persistent ? \'true\' : \'false\'"><slot /></div>',
  },
  VDivider: { template: '<hr />' },
  VIcon: { props: ['icon'], template: '<i :data-icon="icon"><slot /></i>' },
  VProgressLinear: {
    props: ['modelValue', 'indeterminate'],
    template: '<div data-test="progress" :data-value="modelValue" :data-indeterminate="indeterminate ? \'true\' : \'false\'" />',
  },
  VTextField: {
    inheritAttrs: false,
    props: ['modelValue', 'disabled', 'errorMessages'],
    emits: ['update:modelValue'],
    template: '<div><input v-bind="$attrs" :value="modelValue" :disabled="disabled" @input="$emit(\'update:modelValue\', $event.target.value)" @blur="$emit(\'blur\')" /><span v-for="message in errorMessages" :key="message">{{ message }}</span></div>',
  },
}

function createPostMock() {
  return vi.fn(async (url: string, body: Record<string, unknown> = {}) => {
    if (url.endsWith('/datasets/reserve')) return { status: 1, data: { id: 'dataset-1' } }
    if (url.endsWith('/versions/prepare-upload')) {
      if (body.upload_type === 'git') {
        return {
          status: 1,
          data: {
            upload_type: 'git',
            upload_mode: 'git_push',
            credential_type: 'git_push_token',
            git_push_url: 'https://panel.example.com/git/datasets/dataset-1/v2.git',
            token: 'temporary-push-token',
            expires_at: Math.floor(Date.now() / 1000) + 900,
            branch: 'main',
            max_bytes: 1024 * 1024 * 1024,
          },
        }
      }
      return {
        status: 1,
        data: {
          upload_type: 'sftp',
          host: 'sftp.example.com',
          port: 2022,
          username: 'up_0123456789abcdef',
          password: 'temporary-password',
          expires_at: Math.floor(Date.now() / 1000) + 1800,
          expires_in_seconds: 1800,
          s3_key_prefix: 'plugin/training-core/datasets/dataset-1/v2/',
          staging_prefix: 'datasets/dataset-1/v2/',
        },
      }
    }
    if (url.endsWith('/versions/sftp-commit')) {
      return { status: 1, data: { id: 'version-1', version: 'v2', files_count: 2 } }
    }
    if (url.endsWith('/versions/prepare-directory-upload')) {
      const files = Array.isArray(body.files)
        ? body.files.filter((item): item is Record<string, unknown> => Boolean(item) && typeof item === 'object')
        : []
      return {
        status: 1,
        data: {
          session_id: 'upload-session-1',
          files: files.map(item => ({ path: item.path, skip_upload: true })),
          manifest_object_key: 'datasets/dataset-1/manifest.json',
          total_size_bytes: files.reduce((sum, item) => sum + Number(item.size_bytes || 0), 0),
        },
      }
    }
    if (url.endsWith('/versions/complete-directory-upload')) {
      return { status: 1, data: { manifest_object_key: 'datasets/dataset-1/manifest.json' } }
    }
    if (url.endsWith('/versions/commit-upload')) {
      return { status: 1, data: { id: 'version-1', state: 'ready' } }
    }
    return { status: 1, data: {} }
  })
}

function mountHarness(options: {
  mode?: 'create' | 'new-version'
  resume?: boolean
  post?: ReturnType<typeof vi.fn>
  get?: ReturnType<typeof vi.fn>
} = {}) {
  const post = options.post || createPostMock()
  const get = options.get || vi.fn(async (url: string) => {
    if (url.endsWith('/datasets/sftp-status')) {
      return { status: 1, data: { available: true, host: 'sftp.example.com', port: 2022, mode: 'embedded', reason: '' } }
    }
    return { status: 1, data: { name_available: true, version_available: true } }
  })
  const notify = vi.fn()
  const committed = vi.fn()
  const Harness = defineComponent({
    components: { DatasetUploadDialog },
    setup() {
      const open = ref(true)
      return {
        committed,
        dataset: options.mode === 'new-version' ? { id: 'dataset-1', name: '图像分类训练集' } : null,
        mode: options.mode || 'create',
        resume: options.resume || false,
        open,
      }
    },
    template: `
      <DatasetUploadDialog
        v-model="open"
        :mode="mode"
        :dataset="dataset"
        :resume="resume"
        project-id="project-1"
        @committed="committed"
      />
    `,
  })
  const wrapper = mount(Harness, {
    global: {
      provide: {
        httpClient: { get, post },
        pluginFrontendHost: { notify },
      },
      stubs,
    },
  })
  return { committed, get, notify, post, wrapper }
}

function findButtonByText(wrapper: ReturnType<typeof mount>, text: string) {
  const button = wrapper.findAll('button').find((item) => item.text().includes(text))
  if (!button) throw new Error(`button not found: ${text}`)
  return button
}

async function settleAsyncWork() {
  await flushPromises()
  await new Promise((resolve) => window.setTimeout(resolve, 350))
  await flushPromises()
}

async function attachFile(wrapper: ReturnType<typeof mount>) {
  const file = new File(['dataset'], 'train.json', { type: 'application/json' })
  const input = wrapper.find('input[type="file"]').element as HTMLInputElement
  Object.defineProperty(input, 'files', {
    configurable: true,
    value: [file],
  })
  await wrapper.find('input[type="file"]').trigger('change')
  await settleAsyncWork()
}

describe('DatasetUploadDialog', () => {
  it('未完成版本提示重新选择原文件或目录以继续上传', () => {
    const { wrapper } = mountHarness({ mode: 'new-version', resume: true })
    expect(wrapper.find('header').text()).toContain('继续上传')
    expect(wrapper.text()).toContain('重新选择原文件或目录')
    wrapper.unmount()
  })
  it.each(['partial', 'acknowledgement-lost'])('仅上传缺失分块并处理 %s 恢复', async scenario => {
    const sent: Blob[] = []
    class Request {
      upload = {}
      status = scenario === 'partial' ? 200 : 500
      responseText = ''
      onload: (() => void) | null = null
      open() {}
      setRequestHeader() {}
      abort() {}
      send(blob: Blob) { sent.push(blob); queueMicrotask(() => this.onload?.()) }
    }
    vi.stubGlobal('XMLHttpRequest', Request)
    const base = createPostMock()
    let prepares = 0
    const post = vi.fn(async (url: string, body: Record<string, unknown> = {}) => {
      if (url.endsWith('/versions/prepare-directory-file') || url.endsWith('/versions/prepare-directory-files')) {
        prepares++
        const chunks = scenario === 'partial'
          ? [{ index: 0, offset: 0, size_bytes: 3, skip_upload: true },
            { index: 1, offset: 3, size_bytes: 4, presigned_put_url: 'https://storage.example.test/upload' }]
          : [{ index: 0, offset: 0, size_bytes: 7, ...(prepares > 1 ? { skip_upload: true }
            : { presigned_put_url: 'https://storage.example.test/upload' }) }]
        return { status: 1, data: url.endsWith('/versions/prepare-directory-files') ? { files: [{ path: 'train.json', chunks }] } : { chunks } }
      }
      const result = await base(url, body)
      if (url.endsWith('/versions/prepare-directory-upload')) {
        return { status: 1, data: { ...result.data, files: [{ path: 'train.json', skip_upload: false }] } }
      }
      return result
    })
    const { wrapper, committed } = mountHarness({ post })
    try {
      await wrapper.find('[data-test="dataset-upload-name"]').setValue('续传数据集')
      await attachFile(wrapper)
      await findButtonByText(wrapper, '上传并提交').trigger('click')
      await settleAsyncWork()
      expect(sent).toHaveLength(1)
      expect(sent[0]?.size).toBe(scenario === 'partial' ? 4 : 7)
      expect(prepares).toBe(scenario === 'partial' ? 1 : 2)
      expect(committed).toHaveBeenCalledTimes(1)
    } finally {
      wrapper.unmount()
      vi.unstubAllGlobals()
    }
  })
  it.each(['existing', 'acknowledgement-lost'])('resumes a verified pack without reuploading: %s', async scenario => {
    const sent: Blob[] = []
    class Request {
      upload = {}
      status = 500
      responseText = ''
      onload: (() => void) | null = null
      open() {}
      setRequestHeader() {}
      abort() {}
      send(blob: Blob) { sent.push(blob); queueMicrotask(() => this.onload?.()) }
    }
    vi.stubGlobal('XMLHttpRequest', Request)
    const base = createPostMock()
    const packId = 'a'.repeat(64)
    let prepares = 0
    let finish!: (value: unknown) => void
    const post = vi.fn(async (url: string, body: Record<string, unknown> = {}) => {
      if (url.endsWith('/versions/prepare-directory-files')) {
        prepares++
        expect(body.pack_id).toBe(packId)
        expect(body.files).toBeUndefined()
        return { status: 1, data: { id: packId, size_bytes: 7,
          ...(scenario === 'existing' || prepares > 1 ? { skip_upload: true } : { presigned_put_url: 'https://storage.example.test/upload' }) } }
      }
      const result = await base(url, body)
      if (url.endsWith('/versions/prepare-directory-upload')) {
        return { status: 1, data: { ...result.data, transport: 'packed-v1', files: [{ path: 'train.json', skip_upload: false }],
          packs: [{ id: packId, paths: ['train.json'], size_bytes: 7, upload_required: true }] } }
      }
      if (url.endsWith('/versions/complete-directory-upload')) {
        expect(body.transport).toBe('packed-v1')
        await new Promise(resolve => { finish = resolve })
      }
      return result
    })
    const { wrapper, committed } = mountHarness({ post })
    try {
      await wrapper.find('[data-test="dataset-upload-name"]').setValue('续传数据')
      await attachFile(wrapper)
      await findButtonByText(wrapper, '上传并提交').trigger('click')
      await vi.waitFor(() => expect(typeof finish).toBe('function'))
      await flushPromises()
      expect(sent).toHaveLength(scenario === 'existing' ? 0 : 1)
      expect(prepares).toBe(scenario === 'existing' ? 1 : 2)
      expect(wrapper.find('[data-test="progress"]').attributes('data-value')).toBe('99')
      expect(committed).not.toHaveBeenCalled()
      finish(undefined)
      await settleAsyncWork()
      expect(committed).toHaveBeenCalledTimes(1)
    } finally { wrapper.unmount(); vi.unstubAllGlobals() }
  })

  it.each(['prepare', 'complete'])('等待 %s 后台操作完成后才提交版本', async phase => {
    const base = createPostMock()
    let result: unknown = null
    const post = vi.fn(async (url: string, body: Record<string, unknown> = {}) => {
      const original = await base(url, body)
      if (url.endsWith(`/versions/${phase}-directory-upload`)) {
        result = original.data
        return { status: 1, data: { operation_id: 'operation-1', state: 'queued', processed_files: 0, total_files: 1 } }
      }
      return original
    })
    let complete!: (value: unknown) => void
    const get = vi.fn(async (url: string) => url.includes('/upload-operations/')
      ? new Promise(resolve => { complete = resolve })
      : { status: 1, data: { name_available: true, version_available: true } })
    const { committed, wrapper } = mountHarness({ post, get })
    await wrapper.find('[data-test="dataset-upload-name"]').setValue('后台处理数据集')
    await attachFile(wrapper)
    await findButtonByText(wrapper, '上传并提交').trigger('click')
    await vi.waitFor(() => expect(get).toHaveBeenCalledWith(expect.stringContaining('/upload-operations/operation-1'), expect.objectContaining({ signal: expect.any(AbortSignal) })))
    expect(committed).not.toHaveBeenCalled()
    expect(findButtonByText(wrapper, '取消').attributes('disabled')).toBeDefined()
    expect(get).toHaveBeenCalledWith(expect.stringContaining('/upload-operations/operation-1'), expect.objectContaining({ signal: expect.any(AbortSignal) }))
    complete({ status: 1, data: { operation_id: 'operation-1', state: 'completed', processed_files: 1, total_files: 1, result } })
    await flushPromises()
    expect(committed).toHaveBeenCalledWith(expect.objectContaining({ id: 'version-1' }))
    wrapper.unmount()
  })
  it('renders the create dialog with disabled submit before file selection', () => {
    const { wrapper } = mountHarness()

    expect(wrapper.text()).toContain('新建数据集')
    expect(wrapper.text()).not.toContain('创建数据集并提交首个版本')
    expect(wrapper.find('[role="dialog"]').attributes('data-persistent')).toBe('true')
    expect(findButtonByText(wrapper, '上传并提交').attributes('disabled')).toBeDefined()
  })

  it('renders new-version mode without dataset name input', () => {
    const { wrapper } = mountHarness({ mode: 'new-version' })

    expect(wrapper.text()).toContain('新版本 - 图像分类训练集')
    expect(wrapper.text()).toContain('图像分类训练集')
    expect(wrapper.find('[data-test="dataset-upload-name"]').exists()).toBe(false)
  })

  it('closes from cancel while idle', async () => {
    const { committed, wrapper } = mountHarness()

    await findButtonByText(wrapper, '取消').trigger('click')

    expect(committed).not.toHaveBeenCalled()
    expect(wrapper.find('[role="dialog"]').exists()).toBe(false)
  })

  it('shows required validation after touched fields are cleared', async () => {
    const { wrapper } = mountHarness()

    await wrapper.find('[data-test="dataset-upload-name"]').setValue('临时数据集')
    await wrapper.find('[data-test="dataset-upload-name"]').setValue('')
    await wrapper.find('[data-test="dataset-upload-version"]').setValue('')

    expect(wrapper.text()).toContain('名称必填')
    expect(wrapper.text()).toContain('版本号必填')
    expect(findButtonByText(wrapper, '上传并提交').attributes('disabled')).toBeDefined()
  })

  it('prepares SFTP credentials and commits the uploaded version', async () => {
    const { committed, post, wrapper } = mountHarness()

    await wrapper.find('[data-test="dataset-upload-name"]').setValue('图像分类训练集')
    await wrapper.find('[data-test="dataset-upload-version"]').setValue('v2')
    await findButtonByText(wrapper, 'SFTP').trigger('click')
    await settleAsyncWork()
    expect(wrapper.find('[data-test="dataset-upload-external-file-name"]').exists()).toBe(false)
    await findButtonByText(wrapper, '生成 SFTP 连接信息').trigger('click')
    await settleAsyncWork()

    expect(wrapper.text()).toContain('sftp.example.com')
    expect(wrapper.text()).toContain('up_0123456789abcdef')
    expect(wrapper.text()).toContain('2022')

    await findButtonByText(wrapper, '确认上传完成').trigger('click')
    await settleAsyncWork()

    expect(post).toHaveBeenCalledWith(expect.stringContaining('/versions/sftp-commit'), expect.objectContaining({
      version: 'v2',
    }), expect.objectContaining({ suppressErrorToast: true }))
    expect(committed).toHaveBeenCalledWith(expect.objectContaining({ id: 'version-1' }))
  })

  it('shows the unavailable reason and disables prepare when SFTP is not ready', async () => {
    const get = vi.fn(async (url: string) => {
      if (url.endsWith('/datasets/sftp-status')) {
        return { status: 1, data: { available: false, reason: 'binary_missing' } }
      }
      return { status: 1, data: { name_available: true, version_available: true } }
    })
    const { wrapper } = mountHarness({ get })

    await wrapper.find('[data-test="dataset-upload-name"]').setValue('不可用数据集')
    await findButtonByText(wrapper, 'SFTP').trigger('click')
    await settleAsyncWork()

    expect(wrapper.find('[data-test="dataset-sftp-unavailable"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('SFTP 服务组件未安装，请联系管理员')
    expect(findButtonByText(wrapper, '生成 SFTP 连接信息').attributes('disabled')).toBeDefined()
    wrapper.unmount()
  })

  it('issues a Git push token, masks the command and copies the real token', async () => {
    const writeText = vi.fn(async () => undefined)
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { writeText },
    })
    const { committed, notify, post, wrapper } = mountHarness()

    await wrapper.find('[data-test="dataset-upload-name"]').setValue('Git 数据集')
    await wrapper.find('[data-test="dataset-upload-version"]').setValue('v2')
    await findButtonByText(wrapper, 'Git').trigger('click')
    await settleAsyncWork()
    expect(wrapper.find('[data-test="dataset-upload-external-file-name"]').exists()).toBe(false)
    await findButtonByText(wrapper, '签发推送凭证').trigger('click')
    await settleAsyncWork()

    expect(wrapper.text()).toContain('已签发临时推送凭证')
    expect(wrapper.text()).toContain('git push https://oauth2:••••••••@panel.example.com/git/datasets/dataset-1/v2.git HEAD:main')
    expect(wrapper.text()).not.toContain('temporary-push-token')
    expect(wrapper.text()).not.toContain('Endpoint')
    expect(wrapper.text()).not.toContain('Access Key')
    expect(wrapper.text()).not.toContain('Session Token')

    await findButtonByText(wrapper, '复制命令').trigger('click')
    await flushPromises()
    expect(writeText).toHaveBeenCalledWith(
      'git push https://oauth2:temporary-push-token@panel.example.com/git/datasets/dataset-1/v2.git HEAD:main',
    )
    expect(notify).toHaveBeenCalledWith('已复制', 'success')

    await findButtonByText(wrapper, '确认上传完成').trigger('click')
    await settleAsyncWork()
    const commitCall = post.mock.calls.find(([url]) => String(url).endsWith('/versions/commit-upload'))
    expect(commitCall?.[1]).toEqual(expect.objectContaining({ version: 'v2', upload_type: 'git' }))
    expect(commitCall?.[1]).not.toHaveProperty('manifest_object_key')
    expect(committed).toHaveBeenCalledWith(expect.objectContaining({ id: 'version-1' }))
    wrapper.unmount()
  })

  it('keeps commit failure in the form and clears it after a successful retry', async () => {
    const base=createPostMock()
    let fail=true
    const post=vi.fn(async(url:string,body:Record<string,unknown>={})=>{
      if(url.endsWith('/versions/sftp-commit') && fail) {
        fail=false
        throw Object.assign(new Error('conflict'),{response:{status:409,data:{message:'版本号已存在'}}})
      }
      return base(url,body)
    })
    const {committed,wrapper}=mountHarness({mode:'new-version',post})
    await wrapper.find('[data-test="dataset-upload-version"]').setValue('v2')
    await findButtonByText(wrapper,'SFTP').trigger('click')
    await settleAsyncWork()
    await findButtonByText(wrapper,'生成 SFTP 连接信息').trigger('click')
    await settleAsyncWork()
    await findButtonByText(wrapper,'确认上传完成').trigger('click')
    await settleAsyncWork()
    expect(wrapper.find('[data-test="dataset-upload-submit-error"]').text()).toBe('版本号已存在')
    expect(committed).not.toHaveBeenCalled()
    expect(wrapper.find('[data-test="dataset-upload-version"]').element.value).toBe('v2')
    await findButtonByText(wrapper,'确认上传完成').trigger('click')
    await settleAsyncWork()
    expect(wrapper.find('[data-test="dataset-upload-submit-error"]').exists()).toBe(false)
    expect(committed).toHaveBeenCalledTimes(1)
    wrapper.unmount()
  })

  it('uploads selected web files through the existing reserve and commit flow', async () => {
    const { committed, post, wrapper } = mountHarness()

    await wrapper.find('[data-test="dataset-upload-name"]').setValue('Web 数据集')
    await wrapper.find('[data-test="dataset-upload-version"]').setValue('v3')
    await attachFile(wrapper)
    await settleAsyncWork()

    expect(wrapper.text()).toContain('train.json')
    expect(findButtonByText(wrapper, '上传并提交').attributes('disabled')).toBeUndefined()

    await findButtonByText(wrapper, '上传并提交').trigger('click')
    await settleAsyncWork()

    expect(post).toHaveBeenCalledWith(expect.stringContaining('/versions/prepare-directory-upload'), expect.any(Object), expect.objectContaining({ suppressErrorToast: true }))
    expect(post).toHaveBeenCalledWith(expect.stringContaining('/versions/complete-directory-upload'), expect.any(Object), expect.objectContaining({ suppressErrorToast: true }))
    expect(committed).toHaveBeenCalledWith(expect.objectContaining({ id: 'version-1' }))
  })

  it('disables switching and closing while preparing external credentials', async () => {
    let resolvePost: (value: unknown) => void = () => {}
    const post = vi.fn((url: string) => {
      if (url.endsWith('/datasets/reserve')) {
        return new Promise((resolve) => { resolvePost = resolve })
      }
      return Promise.resolve({ status: 1, data: {} })
    })
    const { wrapper } = mountHarness({ post })

    await wrapper.find('[data-test="dataset-upload-name"]').setValue('慢速数据集')
    await findButtonByText(wrapper, 'SFTP').trigger('click')
    await settleAsyncWork()
    await findButtonByText(wrapper, '生成 SFTP 连接信息').trigger('click')

    expect(findButtonByText(wrapper, '取消').attributes('disabled')).toBeDefined()
    expect(wrapper.find('button[aria-label="关闭"]').attributes('disabled')).toBeDefined()
    expect(findButtonByText(wrapper, 'Web 直传').attributes('disabled')).toBeDefined()
    expect(findButtonByText(wrapper, 'Git').attributes('disabled')).toBeDefined()

    await findButtonByText(wrapper, '取消').trigger('click')
    expect(wrapper.find('[role="dialog"]').exists()).toBe(true)

    resolvePost({ status: 1, data: { id: 'dataset-1' } })
    await flushPromises()
  })

  it('shows one readable form error and retries without reserving the dataset twice', async () => {
    const base = createPostMock()
    let fail = true
    const post = vi.fn(async (url: string, body: Record<string, unknown> = {}) => {
      if (url.endsWith('/versions/complete-directory-upload') && fail) {
        fail = false
        throw { response: { status: 500, data: { message: {
          key: 'training.dataset.compose_failed', fallback: '目录合并失败，请重试',
        } } } }
      }
      return base(url, body)
    })
    const { committed, notify, wrapper } = mountHarness({ post })
    await wrapper.find('[data-test="dataset-upload-name"]').setValue('重试数据集')
    await attachFile(wrapper)
    await findButtonByText(wrapper, '上传并提交').trigger('click')
    await settleAsyncWork()
    expect(wrapper.find('[data-test="dataset-upload-submit-error"]').text()).toBe('目录合并失败，请重试')
    expect(wrapper.text()).not.toContain('[object Object]')
    expect(notify).not.toHaveBeenCalled()
    expect(committed).not.toHaveBeenCalled()
    await findButtonByText(wrapper, '上传并提交').trigger('click')
    await settleAsyncWork()
    expect(post.mock.calls.filter(([url]) => url.endsWith('/datasets/reserve'))).toHaveLength(1)
    expect(committed).toHaveBeenCalledTimes(1)
    expect(wrapper.find('[data-test="dataset-upload-submit-error"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it.each(['name', 'version'])('blocks a conflicting %s before reserving or uploading', async field => {
    const get = vi.fn(async () => ({ status: 1, data: {
      name_available: field !== 'name', version_available: field !== 'version',
    } }))
    const { post, notify, wrapper } = mountHarness({ get })
    await wrapper.find('[data-test="dataset-upload-name"]').setValue('已有数据集')
    await attachFile(wrapper)
    expect(wrapper.text()).toContain(field === 'name' ? '名称已存在' : '版本号已存在')
    expect(findButtonByText(wrapper, '上传并提交').attributes('disabled')).toBeDefined()
    expect(post).not.toHaveBeenCalled()
    expect(notify).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('ignores an old conflict result after the name changes', async () => {
    let resolveOld!: (value: unknown) => void
    const get = vi.fn()
      .mockImplementationOnce(() => new Promise(resolve => { resolveOld = resolve }))
      .mockResolvedValue({ status: 1, data: { name_available: true, version_available: true } })
    const { wrapper } = mountHarness({ get })
    await wrapper.find('[data-test="dataset-upload-name"]').setValue('旧名称')
    await settleAsyncWork()
    await wrapper.find('[data-test="dataset-upload-name"]').setValue('新名称')
    await attachFile(wrapper)
    resolveOld({ status: 1, data: { name_available: false, version_available: false } })
    await flushPromises()
    expect(wrapper.text()).not.toContain('名称已存在')
    expect(findButtonByText(wrapper, '上传并提交').attributes('disabled')).toBeUndefined()
    wrapper.unmount()
  })

  it('keeps failed availability checks retryable and silent', async () => {
    const get = vi.fn().mockRejectedValueOnce(new Error('offline'))
      .mockResolvedValue({ status: 1, data: { name_available: true, version_available: true } })
    const { notify, wrapper } = mountHarness({ get })
    await wrapper.find('[data-test="dataset-upload-name"]').setValue('重查数据集')
    await attachFile(wrapper)
    expect(wrapper.text()).toContain('无法检查名称和版本，请重新检查')
    expect(findButtonByText(wrapper, '上传并提交').attributes('disabled')).toBeDefined()
    await findButtonByText(wrapper, '重新检查').trigger('click')
    await settleAsyncWork()
    expect(findButtonByText(wrapper, '上传并提交').attributes('disabled')).toBeUndefined()
    expect(notify).not.toHaveBeenCalled()
    wrapper.unmount()
  })
})
