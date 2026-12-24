import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'
import ProjectDeletionProgress from '@plugin/components/ProjectDeletionProgress.vue'

const counts = {
  workspaces: {total:2,completed:2},
  recovery_points: {total:2,completed:1},
  repositories: {total:2,completed:0},
}
function render(props: Record<string,unknown>) {
  return mount(ProjectDeletionProgress,{props,global:{stubs:{
    VProgressLinear:{props:['modelValue','indeterminate'],template:'<div :data-value="modelValue" :data-indeterminate="String(indeterminate)"/>'},
    VIcon:{template:'<i />'}, VAlert:{template:'<aside><slot /></aside>'},
  }}})
}
describe('ProjectDeletionProgress',()=>{
  it('uses only completed authoritative resource counts',()=>{
    const wrapper=render({progress:{phase:'repositories',...counts},detailed:true})
    expect(wrapper.get('[data-value]').attributes('data-value')).toBe('50')
    expect(wrapper.get('[data-value]').attributes('data-indeterminate')).toBe('false')
    expect(wrapper.text()).toContain('3/6 项')
    expect(wrapper.text()).toContain('2/2')
  })
  it('shows the precise persisted per-resource step, not just a status icon',()=>{
    const wrapper=render({progress:{phase:'workspaces',...counts,items:[{id:'ws-1',name:'工作区一',phase:'workspaces',step:'ledger',completed:false}]},detailed:true})
    expect(wrapper.text()).toContain('工作区一')
    expect(wrapper.text()).toContain('结算存储额度')
  })
  it.each(['awaiting_execution','finalizing'])('does not fabricate percentage during %s',phase=>{
    const wrapper=render({progress:{phase,...counts}})
    expect(wrapper.get('[data-value]').attributes('data-indeterminate')).toBe('true')
  })
  it('does not show a completed progress bar before the project itself is committed',()=>{
    const done={total:2,completed:2}
    const wrapper=render({progress:{phase:'repositories',workspaces:done,recovery_points:done,repositories:done}})
    expect(wrapper.get('[data-value]').attributes('data-indeterminate')).toBe('true')
    expect(wrapper.text()).toContain('6/6 项')
    expect(wrapper.text()).toContain('正在清理项目关联数据')
  })
  it('uses indeterminate state without a server progress projection',()=>{
    const wrapper=render({state:'reclaiming'})
    expect(wrapper.get('[data-value]').attributes('data-indeterminate')).toBe('true')
    expect(wrapper.text()).not.toContain('0/0')
  })
})
