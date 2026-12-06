<template>
  <article class="dataset-card-md" :class="{ 'dataset-card-md--framed': showHeader }">
    <header v-if="showHeader" class="dataset-card-md__header">
      <div class="dataset-card-md__file">
        <v-icon size="16" color="primary">mdi-book-open-variant-outline</v-icon>
        <span>{{ title || 'README.md' }}</span>
      </div>
      <div class="dataset-card-md__actions">
        <slot name="actions" />
        <button
          v-if="source"
          type="button"
          class="dataset-card-md__btn"
          @click="copyMarkdown"
        >
          <span>{{ copied ? t('training_core.common.actions.copied', '已复制') : t('training_core.datasetDetail.card.copyMarkdown', '复制内容') }}</span>
        </button>
      </div>
    </header>

    <div v-if="parsed.metadata.length" class="dataset-card-md__meta">
      <div v-for="entry in parsed.metadata" :key="entry.key" class="dataset-card-md__meta-group">
        <span class="dataset-card-md__meta-key">{{ entry.key }}:</span>
        <span
          v-for="val in entry.values"
          :key="`${entry.key}:${val}`"
          class="dataset-card-md__meta-chip"
        >{{ val }}</span>
      </div>
    </div>

    <div v-if="parsed.blocks.length" class="dataset-card-md__body">
      <template v-for="(block, index) in parsed.blocks" :key="index">
        <h1 v-if="block.type === 'heading' && block.level === 1" class="dataset-card-md__h1">
          <template v-for="(tok, ti) in block.tokens" :key="ti">
            <code v-if="tok.type === 'code'">{{ tok.text }}</code>
            <strong v-else-if="tok.type === 'strong'">{{ tok.text }}</strong>
            <em v-else-if="tok.type === 'em'">{{ tok.text }}</em>
            <del v-else-if="tok.type === 'strike'">{{ tok.text }}</del>
            <a v-else-if="tok.type === 'link'" :href="tok.href" target="_blank" rel="noopener noreferrer">{{ tok.text }}</a>
            <template v-else>{{ tok.text }}</template>
          </template>
        </h1>
        <h2 v-else-if="block.type === 'heading' && block.level === 2" class="dataset-card-md__h2">
          <template v-for="(tok, ti) in block.tokens" :key="ti">
            <code v-if="tok.type === 'code'">{{ tok.text }}</code>
            <strong v-else-if="tok.type === 'strong'">{{ tok.text }}</strong>
            <em v-else-if="tok.type === 'em'">{{ tok.text }}</em>
            <del v-else-if="tok.type === 'strike'">{{ tok.text }}</del>
            <a v-else-if="tok.type === 'link'" :href="tok.href" target="_blank" rel="noopener noreferrer">{{ tok.text }}</a>
            <template v-else>{{ tok.text }}</template>
          </template>
        </h2>
        <h3 v-else-if="block.type === 'heading' && block.level === 3" class="dataset-card-md__h3">
          <template v-for="(tok, ti) in block.tokens" :key="ti">
            <code v-if="tok.type === 'code'">{{ tok.text }}</code>
            <strong v-else-if="tok.type === 'strong'">{{ tok.text }}</strong>
            <em v-else-if="tok.type === 'em'">{{ tok.text }}</em>
            <del v-else-if="tok.type === 'strike'">{{ tok.text }}</del>
            <a v-else-if="tok.type === 'link'" :href="tok.href" target="_blank" rel="noopener noreferrer">{{ tok.text }}</a>
            <template v-else>{{ tok.text }}</template>
          </template>
        </h3>
        <h4 v-else-if="block.type === 'heading'" class="dataset-card-md__h4">
          <template v-for="(tok, ti) in block.tokens" :key="ti">
            <code v-if="tok.type === 'code'">{{ tok.text }}</code>
            <strong v-else-if="tok.type === 'strong'">{{ tok.text }}</strong>
            <em v-else-if="tok.type === 'em'">{{ tok.text }}</em>
            <del v-else-if="tok.type === 'strike'">{{ tok.text }}</del>
            <a v-else-if="tok.type === 'link'" :href="tok.href" target="_blank" rel="noopener noreferrer">{{ tok.text }}</a>
            <template v-else>{{ tok.text }}</template>
          </template>
        </h4>

        <p v-else-if="block.type === 'paragraph'" class="dataset-card-md__p">
          <template v-for="(tok, ti) in block.tokens" :key="ti">
            <code v-if="tok.type === 'code'">{{ tok.text }}</code>
            <strong v-else-if="tok.type === 'strong'">{{ tok.text }}</strong>
            <em v-else-if="tok.type === 'em'">{{ tok.text }}</em>
            <del v-else-if="tok.type === 'strike'">{{ tok.text }}</del>
            <a v-else-if="tok.type === 'link'" :href="tok.href" target="_blank" rel="noopener noreferrer">{{ tok.text }}</a>
            <template v-else>{{ tok.text }}</template>
          </template>
        </p>

        <blockquote v-else-if="block.type === 'blockquote'" class="dataset-card-md__quote">
          <p v-for="(lineTokens, li) in block.lines" :key="li">
            <template v-for="(tok, ti) in lineTokens" :key="ti">
              <code v-if="tok.type === 'code'">{{ tok.text }}</code>
              <strong v-else-if="tok.type === 'strong'">{{ tok.text }}</strong>
              <em v-else-if="tok.type === 'em'">{{ tok.text }}</em>
              <del v-else-if="tok.type === 'strike'">{{ tok.text }}</del>
              <a v-else-if="tok.type === 'link'" :href="tok.href" target="_blank" rel="noopener noreferrer">{{ tok.text }}</a>
              <template v-else>{{ tok.text }}</template>
            </template>
          </p>
        </blockquote>

        <div v-else-if="block.type === 'code'" class="dataset-card-md__code-block">
          <div class="dataset-card-md__code-head">
            <span>{{ block.lang || 'text' }}</span>
            <button
              type="button"
              class="dataset-card-md__btn"
              :aria-label="t('training_core.datasetDetail.card.copyCode', '复制代码')"
              @click="copyCodeBlock(block.content, index)"
            >{{ copiedCodeIndex === index ? t('training_core.common.actions.copied', '已复制') : t('training_core.common.actions.copy', '复制') }}</button>
          </div>
          <pre><code>{{ block.content }}</code></pre>
        </div>

        <component :is="block.ordered ? 'ol' : 'ul'" v-else-if="block.type === 'list'" class="dataset-card-md__list">
          <li v-for="(item, li) in block.items" :key="li" :class="{ 'dataset-card-md__task': item.checked !== null }">
            <v-icon v-if="item.checked !== null" size="15" :color="item.checked ? 'success' : 'secondary'" class="me-1">
              {{ item.checked ? 'mdi-checkbox-marked-outline' : 'mdi-checkbox-blank-outline' }}
            </v-icon>
            <span>
              <template v-for="(tok, ti) in item.tokens" :key="ti">
                <code v-if="tok.type === 'code'">{{ tok.text }}</code>
                <strong v-else-if="tok.type === 'strong'">{{ tok.text }}</strong>
                <em v-else-if="tok.type === 'em'">{{ tok.text }}</em>
                <del v-else-if="tok.type === 'strike'">{{ tok.text }}</del>
                <a v-else-if="tok.type === 'link'" :href="tok.href" target="_blank" rel="noopener noreferrer">{{ tok.text }}</a>
                <template v-else>{{ tok.text }}</template>
              </template>
            </span>
          </li>
        </component>

        <div v-else-if="block.type === 'table'" class="dataset-card-md__table-wrap">
          <table class="dataset-card-md__table">
            <thead>
              <tr>
                <th v-for="(cell, ci) in block.headers" :key="ci">
                  <template v-for="(tok, ti) in cell" :key="ti">
                    <code v-if="tok.type === 'code'">{{ tok.text }}</code>
                    <strong v-else-if="tok.type === 'strong'">{{ tok.text }}</strong>
                    <em v-else-if="tok.type === 'em'">{{ tok.text }}</em>
                    <a v-else-if="tok.type === 'link'" :href="tok.href" target="_blank" rel="noopener noreferrer">{{ tok.text }}</a>
                    <template v-else>{{ tok.text }}</template>
                  </template>
                </th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(row, ri) in block.rows" :key="ri">
                <td v-for="(cell, ci) in row" :key="ci">
                  <template v-for="(tok, ti) in cell" :key="ti">
                    <code v-if="tok.type === 'code'">{{ tok.text }}</code>
                    <strong v-else-if="tok.type === 'strong'">{{ tok.text }}</strong>
                    <em v-else-if="tok.type === 'em'">{{ tok.text }}</em>
                    <a v-else-if="tok.type === 'link'" :href="tok.href" target="_blank" rel="noopener noreferrer">{{ tok.text }}</a>
                    <template v-else>{{ tok.text }}</template>
                  </template>
                </td>
              </tr>
            </tbody>
          </table>
        </div>

        <hr v-else-if="block.type === 'hr'" class="dataset-card-md__hr" />
      </template>
    </div>

    <div v-else class="dataset-card-md__empty">
      {{ emptyText || t('training_core.datasetDetail.card.emptyReadme', '该 README 文件为空') }}
    </div>
  </article>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, ref } from 'vue'
import { useTrainingI18n } from '../composables/useTrainingI18n.ts'
import { parseDatasetMarkdown } from '../utils/datasetMarkdown.ts'

const props = withDefaults(defineProps<{
  source: string
  title?: string
  showHeader?: boolean
  emptyText?: string
}>(), {
  title: 'README.md',
  showHeader: true,
  emptyText: '',
})

const { t } = useTrainingI18n()
const parsed = computed(() => parseDatasetMarkdown(props.source || ''))
const copied = ref(false)
const copiedCodeIndex = ref<number | null>(null)
let copyTimer: ReturnType<typeof setTimeout> | null = null

async function copyMarkdown(): Promise<void> {
  if (!props.source || !navigator.clipboard) return
  try {
    await navigator.clipboard.writeText(props.source)
    copied.value = true
    if (copyTimer) clearTimeout(copyTimer)
    copyTimer = setTimeout(() => { copied.value = false }, 1800)
  } catch { /* ignore clipboard errors */ }
}

async function copyCodeBlock(content: string, index: number): Promise<void> {
  if (!content || !navigator.clipboard) return
  try {
    await navigator.clipboard.writeText(content)
    copiedCodeIndex.value = index
    if (copyTimer) clearTimeout(copyTimer)
    copyTimer = setTimeout(() => { copiedCodeIndex.value = null }, 1800)
  } catch { /* ignore clipboard errors */ }
}

onBeforeUnmount(() => {
  if (copyTimer) clearTimeout(copyTimer)
})
</script>

<style scoped>
.dataset-card-md {
  min-width: 0;
  color: rgb(var(--v-theme-on-surface));
}

.dataset-card-md--framed {
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.16));
  border-radius: 10px;
  background: rgb(var(--v-theme-surface));
  overflow: hidden;
}

.dataset-card-md__header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 12px 20px;
  border-bottom: 1px solid rgba(var(--v-border-color), calc(var(--sm-card-border-opacity, 0.16) * 0.85));
  background: rgba(var(--v-theme-surface-variant), 0.18);
}

.dataset-card-md__file {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  font-size: 13px;
  font-weight: 600;
}

.dataset-card-md__actions {
  display: inline-flex;
  align-items: center;
  gap: 6px;
}

.dataset-card-md__meta {
  display: flex;
  flex-wrap: wrap;
  gap: 8px 14px;
  padding: 12px 20px;
  border-bottom: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.12));
  background: rgba(var(--v-theme-primary), 0.03);
}

.dataset-card-md__meta-group {
  display: inline-flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
}

.dataset-card-md__meta-key {
  font-size: 12px;
  font-weight: 600;
  color: rgba(var(--v-theme-on-surface), 0.65);
}

.dataset-card-md__meta-chip {
  display: inline-flex;
  align-items: center;
  padding: 2px 8px;
  border-radius: 999px;
  background: rgba(var(--v-theme-primary), 0.1);
  color: rgb(var(--v-theme-primary));
  font-size: 11.5px;
  font-weight: 600;
}

.dataset-card-md__btn {
  border: 0;
  border-radius: 5px;
  padding: 2px 8px;
  background: transparent;
  color: rgba(var(--v-theme-on-surface), 0.72);
  font-size: 12px;
  font-weight: 500;
  cursor: pointer;
}

.dataset-card-md__btn:hover {
  background: rgba(var(--v-theme-on-surface), 0.08);
  color: rgb(var(--v-theme-on-surface));
}

.dataset-card-md__body {
  padding: 20px;
  font-size: 14px;
  line-height: 1.7;
  overflow-wrap: anywhere;
}

.dataset-card-md__h1 {
  font-size: 1.5rem;
  font-weight: 700;
  margin: 0 0 14px;
  padding-bottom: 8px;
  border-bottom: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.14));
}

.dataset-card-md__h2 {
  font-size: 1.2rem;
  font-weight: 650;
  margin: 22px 0 10px;
  padding-bottom: 6px;
  border-bottom: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.12));
}

.dataset-card-md__h3 {
  font-size: 1.05rem;
  font-weight: 600;
  margin: 18px 0 8px;
}

.dataset-card-md__h4 {
  font-size: 0.95rem;
  font-weight: 600;
  margin: 14px 0 6px;
}

.dataset-card-md__p {
  margin: 0 0 12px;
}

.dataset-card-md__p:last-child {
  margin-bottom: 0;
}

.dataset-card-md__body code {
  padding: 1px 6px;
  border-radius: 5px;
  font-family: 'JetBrains Mono', 'Menlo', 'Consolas', monospace;
  font-size: 0.88em;
  background: rgba(var(--v-theme-on-surface), 0.08);
}

.dataset-card-md__body a {
  color: rgb(var(--v-theme-primary));
  text-decoration: none;
}

.dataset-card-md__body a:hover {
  text-decoration: underline;
}

.dataset-card-md__quote {
  margin: 12px 0;
  padding: 6px 14px;
  border-left: 3px solid rgba(var(--v-theme-primary), 0.55);
  background: rgba(var(--v-theme-primary), 0.04);
  border-radius: 0 6px 6px 0;
  color: rgba(var(--v-theme-on-surface), 0.8);
}

.dataset-card-md__quote p {
  margin: 0;
}

.dataset-card-md__code-block {
  margin: 12px 0;
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.14));
  border-radius: 8px;
  overflow: hidden;
  background: rgba(var(--v-theme-surface-variant), 0.22);
}

.dataset-card-md__code-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 4px 12px;
  border-bottom: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.12));
  font-size: 11px;
  font-weight: 600;
  text-transform: uppercase;
  color: rgba(var(--v-theme-on-surface), 0.62);
}

.dataset-card-md__code-block pre {
  margin: 0;
  padding: 12px 14px;
  overflow-x: auto;
  font-size: 13px;
  line-height: 1.5;
}

.dataset-card-md__code-block pre code {
  padding: 0;
  background: transparent;
}

.dataset-card-md__list {
  margin: 8px 0 12px;
  padding-left: 22px;
}

.dataset-card-md__list li + li {
  margin-top: 4px;
}

.dataset-card-md__task {
  list-style: none;
  margin-left: -18px;
}

.dataset-card-md__table-wrap {
  margin: 12px 0;
  overflow-x: auto;
  border: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.14));
  border-radius: 8px;
}

.dataset-card-md__table {
  width: 100%;
  border-collapse: collapse;
  font-size: 13px;
}

.dataset-card-md__table th,
.dataset-card-md__table td {
  padding: 8px 12px;
  text-align: left;
  border-bottom: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.12));
}

.dataset-card-md__table th {
  font-weight: 600;
  background: rgba(var(--v-theme-surface-variant), 0.28);
}

.dataset-card-md__table tbody tr:last-child td {
  border-bottom: 0;
}

.dataset-card-md__hr {
  margin: 18px 0;
  border: 0;
  border-top: 1px solid rgba(var(--v-border-color), var(--sm-card-border-opacity, 0.16));
}

.dataset-card-md__empty {
  padding: 20px;
  font-size: 13px;
  color: rgba(var(--v-theme-on-surface), 0.6);
}

@media (max-width: 599px) {
  .dataset-card-md__body {
    padding: 14px 16px;
  }

  .dataset-card-md__meta {
    padding: 10px 16px;
  }
}
</style>
