import { mount } from '@vue/test-utils'
import { createI18n } from 'vue-i18n'
import { describe, expect, it } from 'vitest'
import WorkspaceRuntimeStatus from '../../frontend/components/WorkspaceRuntimeStatus.vue'
import zhCNMessages from '../../frontend/i18n/zh-CN.json'

const i18n = createI18n({
  legacy: false,
  locale: 'zh-CN',
  fallbackLocale: 'zh-CN',
  messages: { 'zh-CN': zhCNMessages },
})

const passThrough = { template: '<div><slot /></div>' }
const stubs = {
  VAlert: passThrough,
  VChip: passThrough,
  VProgressLinear: passThrough,
}

describe('WorkspaceRuntimeStatus', () => {
  it('shows real dirty, process, quota and deadline facts without exposing file names', () => {
    const wrapper = mount(WorkspaceRuntimeStatus, {
      props: {
        nowMs: Date.parse('2026-07-13T08:00:00Z'),
        workspace: {
          state: 'running',
          idle_timeout_seconds: 30 * 60,
          idle_deadline: '2026-07-13T08:04:00Z',
          max_run_deadline: '2026-07-13T09:00:00Z',
          storage_logical_bytes: 15 * 1024 ** 3,
          storage_physical_bytes: 16 * 1024 ** 3,
          storage_inodes: 75_000,
          storage_usage_generation: 7,
          storage_measured_at: '2026-07-13T07:59:30Z',
          storage_status: 'within_limit',
          storage_freshness: 'fresh',
          disk_quota_bytes: 20 * 1024 ** 3,
          disk_quota_inodes: 100_000,
          dirty_state: 'dirty',
          unsaved_file_count: 3,
          git_change_count: 5,
          active_terminal_count: 2,
          active_task_count: 1,
          debug_active: true,
          runtime_status_at: '2026-07-13T07:59:30Z',
        },
      },
      global: {
        plugins: [i18n],
        stubs: {
          VAlert: passThrough,
          VChip: passThrough,
          VProgressLinear: passThrough,
        },
      },
    })

    expect(wrapper.text()).toContain('3 个未保存文件')
    expect(wrapper.text()).toContain('5 项 Git 变更')
    expect(wrapper.text()).toContain('2 个终端')
    expect(wrapper.text()).toContain('1 个任务')
    expect(wrapper.text()).toContain('调试会话运行中')
    expect(wrapper.text()).toContain('停止前请先保存或提交')
    expect(wrapper.text()).toContain('存储 15 GiB / 20 GiB')
    expect(wrapper.text()).toContain('物理 16 GiB')
    expect(wrapper.text()).toContain('inode 75,000 / 100,000')
    expect(wrapper.text()).toContain('75%')
    expect(wrapper.text()).toContain('无操作自动停止（30 分钟） 04:00')
    expect(wrapper.text()).toContain('最长运行 01:00:00')
  })

  it('shows an actionable over-limit state instead of claiming a filesystem error', () => {
    const wrapper = mount(WorkspaceRuntimeStatus, {
      props: {
        nowMs: Date.parse('2026-07-13T08:00:00Z'),
        workspace: {
          state: 'stopped', idle_deadline: null, max_run_deadline: null,
          storage_logical_bytes: 21 * 1024 ** 3,
          storage_physical_bytes: 22 * 1024 ** 3,
          storage_inodes: 80_000,
          storage_usage_generation: 8,
          storage_measured_at: '2026-07-13T07:59:30Z',
          storage_status: 'over_limit',
          storage_freshness: 'fresh',
          disk_quota_bytes: 20 * 1024 ** 3,
          disk_quota_inodes: 100_000,
          dirty_state: 'clean', unsaved_file_count: 0, git_change_count: 0,
          active_terminal_count: 0, active_task_count: 0, debug_active: false,
          runtime_status_at: null,
        },
      },
      global: { plugins: [i18n], stubs: { VAlert: passThrough, VChip: passThrough, VProgressLinear: passThrough } },
    })

    expect(wrapper.text()).toContain('当前用量已超出存储上限')
    expect(wrapper.text()).toContain('新的启动和上传已暂停')
    expect(wrapper.text()).toContain('实际文件系统限制需根据已核实的存储能力判断')
    expect(wrapper.text()).not.toContain('命名卷不会即时返回 ENOSPC')
  })

  function mountStorage(overrides: Partial<import('../../frontend/types/workspaceRuntime.ts').WorkspaceRuntimeFacts>) {
    return mount(WorkspaceRuntimeStatus, {props:{nowMs:Date.parse('2026-07-13T08:00:00Z'),workspace:{state:'running',idle_deadline:null,max_run_deadline:null,storage_logical_bytes:15*1024**3,storage_physical_bytes:18*1024**3,storage_inodes:75_000,storage_usage_generation:1,storage_measured_at:'2026-07-13T07:59:30Z',storage_status:'within_limit',storage_freshness:'fresh',disk_quota_bytes:20*1024**3,disk_quota_inodes:100_000,dirty_state:'unknown',unsaved_file_count:0,git_change_count:0,active_terminal_count:0,active_task_count:0,debug_active:false,runtime_status_at:null,...overrides}},global:{plugins:[i18n],stubs}})
  }
  it('reports ZFS referenced usage against the physical hard quota separately from logical governance',()=>{
    const wrapper=mountStorage({storage_backend:'zfs_dataset',disk_quota_metric:'referenced_bytes',disk_hard_quota:true,storage_referenced_usage_verified:true})
    expect(wrapper.text()).toContain('逻辑存储 15 GiB / 20 GiB');expect(wrapper.text()).toContain('75%');expect(wrapper.text()).toContain('ZFS 引用字节 18 GiB / 硬配额 20 GiB');expect(wrapper.text()).toContain('90%');expect(wrapper.text()).toContain('inode 75,000 / 100,000（逻辑治理）');expect(wrapper.text()).toContain('引用字节包含元数据和压缩后的实际引用数据');expect(wrapper.text()).not.toContain('ENOSPC')
  })
  it('does not misrepresent desired quota as the active ZFS hard limit in recovery mode',()=>{
    const wrapper=mountStorage({storage_backend:'zfs_dataset',disk_quota_metric:'referenced_bytes',disk_hard_quota:true,storage_referenced_usage_verified:true,storage_recovery_mode:true,desired_disk_bytes:10*1024**3})
    expect(wrapper.text()).toContain('逻辑存储 15 GiB / 10 GiB');expect(wrapper.text()).toContain('ZFS 引用字节 18 GiB / 硬配额 20 GiB');expect(wrapper.text()).toContain('逻辑用量和 ZFS 实际引用字节均符合新额度后恢复正常编辑');expect(wrapper.text()).not.toContain('ENOSPC')
  })
  it('shows no stale referenced usage as a fresh ZFS hard-quota fraction',()=>{
    const wrapper=mountStorage({storage_backend:'zfs_dataset',disk_quota_metric:'referenced_bytes',disk_hard_quota:true,storage_referenced_usage_verified:true,storage_freshness:'stale'})
    expect(wrapper.text()).toContain('ZFS 引用用量待采集 / 硬配额 20 GiB');expect(wrapper.text()).not.toContain('ZFS 引用字节 18 GiB')
  })
  it('does not display a pre-conversion physical sample as verified ZFS referenced usage',()=>{
    const wrapper=mountStorage({storage_backend:'zfs_dataset',disk_quota_metric:'referenced_bytes',disk_hard_quota:true,storage_referenced_usage_verified:false,storage_freshness:'fresh'})
    expect(wrapper.text()).toContain('ZFS 引用用量待采集 / 硬配额 20 GiB');expect(wrapper.text()).not.toContain('ZFS 引用字节 18 GiB');expect(wrapper.text()).not.toContain('90%')
  })
  it('only describes named-volume ENOSPC semantics with a verified matching backend',()=>{
    const wrapper=mountStorage({storage_backend:'named',disk_quota_metric:'logical_bytes',disk_hard_quota:false,storage_status:'over_limit'})
    expect(wrapper.text()).toContain('命名卷仅提供逻辑用量治理');expect(wrapper.text()).toContain('命名卷不会即时返回 ENOSPC');expect(wrapper.text()).not.toContain('ZFS 引用字节')
    const unknown=mountStorage({storage_backend:'zfs_dataset',disk_quota_metric:'referenced_bytes',storage_status:'over_limit'})
    expect(unknown.text()).toContain('当前文件系统硬配额能力未核实');expect(unknown.text()).not.toContain('ZFS 引用字节');expect(unknown.text()).not.toContain('ENOSPC')
  })

  it('shows the new target quota and restricted recovery mode instead of normal editor/process status', () => {
    const wrapper = mount(WorkspaceRuntimeStatus, {
      props: {nowMs:Date.parse('2026-07-13T08:00:00Z'),workspace:{state:'running',idle_deadline:null,max_run_deadline:null,storage_logical_bytes:15*1024**3,storage_physical_bytes:16*1024**3,storage_inodes:10,storage_usage_generation:1,storage_measured_at:null,storage_status:'within_limit',storage_freshness:'fresh',disk_quota_bytes:20*1024**3,desired_disk_bytes:10*1024**3,storage_recovery_mode:true,disk_quota_inodes:100,dirty_state:'clean',unsaved_file_count:0,git_change_count:0,active_terminal_count:0,active_task_count:0,debug_active:false,runtime_status_at:'2026-07-13T07:59:30Z'}},
      global:{plugins:[i18n],stubs},
    })
    expect(wrapper.text()).toContain('文件恢复模式')
    expect(wrapper.text()).toContain('存储 15 GiB / 10 GiB')
    expect(wrapper.text()).toContain('文件不会自动删除')
    expect(wrapper.text()).not.toContain('Git 工作树干净')
    expect(wrapper.text()).not.toContain('新的启动和上传已暂停')
  })

  it('states compact stop semantics without an irrelevant editor-status placeholder', () => {
    const wrapper = mount(WorkspaceRuntimeStatus, {
      props: {
        nowMs: Date.parse('2026-07-13T08:00:00Z'),
        workspace: {
          state: 'stopped',
          idle_deadline: null,
          max_run_deadline: null,
          storage_logical_bytes: 0,
          storage_physical_bytes: 0,
          storage_inodes: 0,
          storage_usage_generation: 0,
          storage_measured_at: null,
          storage_status: 'unknown',
          storage_freshness: 'unknown',
          disk_quota_bytes: 20 * 1024 ** 3,
          disk_quota_inodes: 100_000,
          dirty_state: 'unknown',
          unsaved_file_count: 0,
          git_change_count: 0,
          active_terminal_count: 0,
          active_task_count: 0,
          debug_active: false,
          runtime_status_at: null,
        },
      },
      global: {
        plugins: [i18n],
        stubs: {
          VAlert: passThrough,
          VChip: passThrough,
          VProgressLinear: passThrough,
        },
      },
    })

    expect(wrapper.text()).not.toContain('尚未收到编辑器状态')
    expect(wrapper.text()).toContain('恢复后保留')
    expect(wrapper.text()).toContain('文件、Git 与个人配置')
    expect(wrapper.text()).toContain('终端、调试会话和后台任务不会恢复')
  })
})
