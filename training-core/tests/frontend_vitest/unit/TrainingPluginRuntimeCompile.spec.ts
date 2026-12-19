import { frontendPath } from '@plugin-test-paths'
import { describe, expect, it } from 'vitest'
import fs from 'node:fs/promises'
import path from 'node:path'
import * as vue from 'vue'
import * as vueRouter from 'vue-router'
import * as vueI18n from 'vue-i18n'
import * as pinia from 'pinia'
import * as vuetify from 'vuetify'
import * as vuetifyComponents from 'vuetify/components'
import * as pluginUi from '@/shared/plugin-sdk/plugin-ui'
import * as pluginSdk from '@/shared/plugin-sdk'
import { loadModule } from 'vue3-sfc-loader'
import TwoFactorVerifier from '@/shared/two-factor/TwoFactorVerifier.vue'
import * as twoFactorModel from '@/shared/two-factor/model'
import twoFactorApi from '@/shared/api/two_factor'

const pluginRoot = frontendPath(__dirname)

async function loadTrainingComponent(entry: string) {
  return loadPluginComponent(pluginRoot, entry)
}

async function listVueFiles(root: string, current = root): Promise<string[]> {
  const result: string[] = []
  for (const entry of await fs.readdir(current, { withFileTypes: true })) {
    const fullPath = path.join(current, entry.name)
    if (entry.isDirectory()) {
      result.push(...await listVueFiles(root, fullPath))
    } else if (entry.isFile() && entry.name.endsWith('.vue')) {
      result.push(path.relative(root, fullPath).replaceAll(path.sep, '/'))
    }
  }
  return result
}

const sharedModuleCache = {
  vue,
  'vue-router': vueRouter,
  'vue-i18n': vueI18n,
  pinia,
  vuetify,
  '@vuetify-components': vuetifyComponents,
  '@tenon/plugin-ui': pluginUi,
  '@tenon/plugin-sdk': pluginSdk,
  '@/shared/two-factor/TwoFactorVerifier.vue': { default: TwoFactorVerifier },
  '@/shared/two-factor/model': twoFactorModel,
  '@/shared/api/two_factor': { default: twoFactorApi },
  axios: {
    get() {},
    post() {},
    put() {},
    delete() {},
    patch() {},
  },
}

async function loadPluginComponent(frontendRoot: string, entry: string) {
  return loadModule(`./${entry}`, {
    moduleCache: sharedModuleCache,
    async getFile(url: string) {
      const normalized = String(url || '').replace(/^.\//, '')
      const candidates = path.extname(normalized)
        ? [normalized]
        : ['.ts', '.tsx', '.vue', '.mjs', '.js', '.jsx', '.json'].map((extension) => `${normalized}${extension}`)
      let lastError: unknown = null
      for (const candidate of candidates) {
        try {
          return await fs.readFile(path.join(frontendRoot, candidate), 'utf8')
        } catch (error) {
          lastError = error
        }
      }
      throw lastError
    },
    addStyle() {},
    async handleModule(type: string) {
      if (type === '.css') return {}
      return undefined
    },
    log() {},
  })
}

describe('training-core runtime SFC compilation', () => {
  it('loads the project detail dependency tree through vue3-sfc-loader', async () => {
    await expect(loadTrainingComponent('TrainingProjectDetail.vue')).resolves.toBeTruthy()
  }, 15_000)

  it('loads dataset detail pages through vue3-sfc-loader', async () => {
    await expect(loadTrainingComponent('DatasetDetail.vue')).resolves.toBeTruthy()
  }, 15_000)

  it('loads every training-core Vue file through vue3-sfc-loader', async () => {
    const failures: Array<{ file: string; message: string }> = []
    let checked = 0

    for (const file of await listVueFiles(pluginRoot)) {
      checked += 1
      try {
        await loadPluginComponent(pluginRoot, file)
      } catch (error: unknown) {
        failures.push({
          file,
          message: error instanceof Error ? error.message : String(error),
        })
      }
    }

    expect({ checked, failures }).toEqual({ checked, failures: [] })
  }, 180000)
})
