import { describe, expect, it } from 'vitest'
import crypto from 'node:crypto'
import fs from 'node:fs'
import path from 'node:path'

const wasmPath = path.resolve(__dirname, '../../../frontend/wasm/sha256_compress.wasm')
const watPath = path.resolve(__dirname, '../../../frontend/wasm/sha256_compress.wat')
const dialogPath = path.resolve(__dirname, '../../../frontend/components/DatasetUploadDialog.vue')

const STATE_PTR = 0
const BLOCKS_PTR = 8192

describe('training upload SHA-256 WASM module', () => {
  it('keeps readable WAT source next to the compiled module', () => {
    const source = fs.readFileSync(watPath, 'utf8')
    expect(source).toContain('(export "sha256_compress")')
    expect(source).toContain('(memory (export "memory") 1)')
  })

  it('embeds the compiled WASM bytes used by the upload dialog', () => {
    const dialogSource = fs.readFileSync(dialogPath, 'utf8')
    const start = dialogSource.indexOf('const SHA256_WASM_BASE64 = [')
    const end = dialogSource.indexOf("].join('')", start)
    expect(start).toBeGreaterThanOrEqual(0)
    expect(end).toBeGreaterThan(start)
    const embeddedBase64 = Array.from(dialogSource.slice(start, end).matchAll(/'([^']+)'/g))
      .map(item => item[1])
      .join('')
    expect(embeddedBase64).toBe(fs.readFileSync(wasmPath).toString('base64'))
  })

  it('matches node crypto for SHA-256 fixtures', async () => {
    const wasmBytes = fs.readFileSync(wasmPath)
    const module = await WebAssembly.instantiate(wasmBytes)
    const exports = module.instance.exports as {
      memory: WebAssembly.Memory
      sha256_compress: (statePtr: number, blocksPtr: number, blockCount: number) => void
    }

    for (const input of [
      Buffer.alloc(0),
      Buffer.from('abc'),
      Buffer.from('a'.repeat(1000)),
      crypto.randomBytes(100000),
    ]) {
      expect(hashWithWasm(exports, input)).toBe(
        crypto.createHash('sha256').update(input).digest('hex'),
      )
    }
  })
})

function hashWithWasm(
  wasm: {
    memory: WebAssembly.Memory
    sha256_compress: (statePtr: number, blocksPtr: number, blockCount: number) => void
  },
  data: Uint8Array,
): string {
  const state = new Uint32Array([
    0x6a09e667,
    0xbb67ae85,
    0x3c6ef372,
    0xa54ff53a,
    0x510e527f,
    0x9b05688c,
    0x1f83d9ab,
    0x5be0cd19,
  ])
  const block = new Uint8Array(64)
  let blockLength = 0
  let bytesHashed = 0

  const compress = (blocks: Uint8Array, blockCount: number) => {
    const view = new DataView(wasm.memory.buffer)
    for (let i = 0; i < 8; i += 1) {
      view.setUint32(STATE_PTR + i * 4, state[i], true)
    }
    new Uint8Array(wasm.memory.buffer, BLOCKS_PTR, blockCount * 64).set(blocks.subarray(0, blockCount * 64))
    wasm.sha256_compress(STATE_PTR, BLOCKS_PTR, blockCount)
    for (let i = 0; i < 8; i += 1) {
      state[i] = view.getUint32(STATE_PTR + i * 4, true)
    }
  }

  let position = 0
  bytesHashed += data.length
  while (position < data.length) {
    const take = Math.min(data.length - position, 64 - blockLength)
    block.set(data.subarray(position, position + take), blockLength)
    blockLength += take
    position += take
    if (blockLength === 64) {
      compress(block, 1)
      blockLength = 0
    }
  }

  block[blockLength++] = 0x80
  if (blockLength > 56) {
    block.fill(0, blockLength, 64)
    compress(block, 1)
    blockLength = 0
  }
  block.fill(0, blockLength, 56)
  const bitLengthHigh = Math.floor(bytesHashed / 0x20000000)
  const bitLengthLow = (bytesHashed << 3) >>> 0
  block[56] = bitLengthHigh >>> 24
  block[57] = bitLengthHigh >>> 16
  block[58] = bitLengthHigh >>> 8
  block[59] = bitLengthHigh
  block[60] = bitLengthLow >>> 24
  block[61] = bitLengthLow >>> 16
  block[62] = bitLengthLow >>> 8
  block[63] = bitLengthLow
  compress(block, 1)

  return Array.from(state)
    .map(word => word.toString(16).padStart(8, '0'))
    .join('')
}
