import { describe, expect, it } from 'vitest'
import { parseQueueGpuRequest, formatQueueGpuRequest, parseQueueCapacity } from '@plugin/composables/queueGpuPresentation.ts'

const fmt = (request: unknown) => formatQueueGpuRequest(parseQueueGpuRequest(request), n => `${n} GB/卡`)
const gpu = (model: string, busy: boolean, vendor = 'NVIDIA') => ({ vendor, model, busy, memory_gb: 8 })
const cap = (total: number, idle: number, devices: unknown[]) => ({ total_gpus_by_vendor: { NVIDIA: total }, free_gpus_by_vendor: { NVIDIA: idle }, by_node: [{ devices }] })
const short = (value: unknown) => parseQueueCapacity(value).map(({vendor,model,total_capacity,idle_capacity}) => [vendor,model,idle_capacity,total_capacity])

describe('queue GPU display', () => {
  it('displays specific model rather than vendor, preserves meaningful min memory, suppresses no lower bound', () => {
    expect(fmt({kind:'gpu',count:1,vendor:'NVIDIA',model:'Tesla P4',min_memory_gb:0})).toBe('1 × Tesla P4')
    expect(fmt({kind:'gpu',count:2,vendor:'NVIDIA',model:'Tesla V100',min_memory_gb:8})).toBe('2 × Tesla V100 8 GB/卡')
    expect(fmt({count:1,vendor:'NVIDIA',model:'  ',architecture:'Ada',min_memory_gb:0})).toBe('1 × NVIDIA Ada')
    expect(fmt({kind:'cpu',count:1,vendor:'cpu',min_memory_gb:0})).toBe('CPU')
    expect(fmt({count:2})).toBe('2 × GPU')
    expect(fmt({})).toBe('')
  })
  it('counts precise models separately from actual busy device inventory, never the requested model', () => {
    const rows = parseQueueCapacity(cap(3, 1, [gpu('Tesla P4',true),gpu('Tesla V100',false),gpu('Tesla V100',true)]))
    expect(rows.map(x => [x.model,x.idle_capacity,x.total_capacity])).toEqual([['Tesla P4',0,1],['Tesla V100',1,2]])
    expect(new Set(rows.map(x => x.key)).size).toBe(2)
  })
  it('retains missing and ACL-withheld device counts in one vendor-only residual bucket', () => {
    expect(short(cap(5,2,[gpu('Tesla P4',true),gpu('',false),gpu('Tesla V100',true)]))).toEqual([
      ['NVIDIA','Tesla P4',0,1], ['NVIDIA','Tesla V100',0,1], ['NVIDIA',null,2,3],
    ])
    expect(short(cap(3,1,[]))).toEqual([['NVIDIA',null,1,3]])
  })
  it('never derives contradictory per-model counts when visible detail disagrees with aggregate', () => {
    expect(short(cap(1,0,[gpu('Tesla P4',false)]))).toEqual([['NVIDIA',null,0,1]])
    expect(short(cap(1,1,[gpu('Tesla P4',true)]))).toEqual([['NVIDIA',null,1,1]])
    expect(short(cap(1,0,[{vendor:'NVIDIA',model:'Tesla P4'}]))).toEqual([['NVIDIA',null,0,1]])
    expect(short({total_gpus_by_vendor:{NVIDIA:1},free_gpus_by_vendor:{NVIDIA:2}})).toEqual([])
  })
})
