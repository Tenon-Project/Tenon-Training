import type { CodeTreeEntry } from '../composables/codeDeliveryParsers.ts'

export type CodeEntryTone =
  | 'dir'
  | 'python'
  | 'markdown'
  | 'config'
  | 'shell'
  | 'docker'
  | 'image'
  | 'code'
  | 'doc'

export type CodeLanguage =
  | 'python'
  | 'javascript'
  | 'typescript'
  | 'json'
  | 'yaml'
  | 'toml'
  | 'shell'
  | 'dockerfile'
  | 'markdown'
  | 'sql'
  | 'plain'

export type CodeTokenKind =
  | 'plain'
  | 'keyword'
  | 'builtin'
  | 'string'
  | 'comment'
  | 'number'
  | 'key'
  | 'decorator'
  | 'heading'

export interface CodeToken {
  text: string
  kind: CodeTokenKind
}

export interface CodeEntryPresentation {
  icon: string
  tone: CodeEntryTone
  formatLabel: string
  isFolder: boolean
}

const README_CANDIDATES = new Map<string, number>([
  ['readme.md', 0],
  ['readme.markdown', 1],
  ['readme.txt', 2],
  ['readme', 3],
])

const MAX_HIGHLIGHT_LINES = 2000
const MAX_HIGHLIGHT_LINE_LENGTH = 1000

const PYTHON_KEYWORDS = new Set([
  'and', 'as', 'assert', 'async', 'await', 'break', 'class', 'continue', 'def', 'del',
  'elif', 'else', 'except', 'False', 'finally', 'for', 'from', 'global', 'if', 'import',
  'in', 'is', 'lambda', 'None', 'nonlocal', 'not', 'or', 'pass', 'raise', 'return',
  'True', 'try', 'while', 'with', 'yield',
])

const PYTHON_BUILTINS = new Set([
  'abs', 'all', 'an' + 'y', 'bool', 'bytes', 'dict', 'enumerate', 'float', 'int', 'isinstance',
  'len', 'list', 'map', 'max', 'min', 'open', 'print', 'range', 'round', 'self', 'set',
  'sorted', 'str', 'sum', 'super', 'tuple', 'type', 'zip',
])

const JS_TS_KEYWORDS = new Set([
  'as', 'async', 'await', 'break', 'case', 'catch', 'class', 'const', 'continue', 'default',
  'delete', 'do', 'else', 'enum', 'export', 'extends', 'false', 'finally', 'for', 'from',
  'function', 'if', 'implements', 'import', 'in', 'instanceof', 'interface', 'let', 'new',
  'null', 'of', 'private', 'protected', 'public', 'readonly', 'return', 'static', 'switch',
  'this', 'throw', 'true', 'try', 'type', 'typeof', 'undefined', 'var', 'void', 'while',
])

const JS_TS_BUILTINS = new Set([
  'Array', 'Boolean', 'console', 'Date', 'Error', 'JSON', 'Map', 'Math', 'Number', 'Object',
  'Promise', 'Record', 'Set', 'String', 'URL', 'window',
])

const SHELL_KEYWORDS = new Set([
  'case', 'do', 'done', 'elif', 'else', 'esac', 'export', 'fi', 'for', 'function', 'if',
  'in', 'local', 'readonly', 'return', 'set', 'then', 'unset', 'until', 'while',
])

const SHELL_BUILTINS = new Set([
  'cd', 'cp', 'curl', 'echo', 'exit', 'git', 'grep', 'ls', 'mkdir', 'mv', 'pip', 'pip3',
  'python', 'python3', 'rm', 'sed', 'sh', 'source', 'torchrun', 'uv',
])

const DOCKER_KEYWORDS = new Set([
  'ARG', 'CMD', 'COPY', 'ENTRYPOINT', 'ENV', 'EXPOSE', 'FROM', 'HEALTHCHECK', 'LABEL',
  'MAINTAINER', 'ONBUILD', 'RUN', 'SHELL', 'STOPSIGNAL', 'USER', 'VOLUME', 'WORKDIR',
])

const SQL_KEYWORDS = new Set([
  'ALTER', 'AND', 'AS', 'ASC', 'BETWEEN', 'BY', 'CREATE', 'DELETE', 'DESC', 'DISTINCT',
  'DROP', 'EXISTS', 'FROM', 'GROUP', 'HAVING', 'IN', 'INNER', 'INSERT', 'INTO', 'IS',
  'JOIN', 'LEFT', 'LIMIT', 'NOT', 'NULL', 'ON', 'OR', 'ORDER', 'OUTER', 'RIGHT', 'SELECT',
  'SET', 'TABLE', 'UNION', 'UPDATE', 'VALUES', 'WHERE',
])

/** 解码 Base64 为字节数组；无效输入返回 null。 */
export function decodeBase64Bytes(base64: string): Uint8Array | null {
  try {
    const binary = atob(base64.replace(/\s/g, ''))
    const bytes = new Uint8Array(binary.length)
    for (let index = 0; index < binary.length; index += 1) {
      bytes[index] = binary.charCodeAt(index)
    }
    return bytes
  } catch {
    return null
  }
}

/** 尝试将字节数组严格解码为 UTF-8 文本；包含 NUL 字节或非法序列返回 null。 */
export function decodeUtf8Text(bytes: Uint8Array | null): string | null {
  if (!bytes || !bytes.length || bytes.includes(0)) return null
  try {
    return new TextDecoder('utf-8', { fatal: true }).decode(bytes)
  } catch {
    return null
  }
}

/** 从当前目录条目中选出优先级最高的 README 文件。 */
export function findCodeReadmeEntry(entries: readonly CodeTreeEntry[]): CodeTreeEntry | null {
  let best: CodeTreeEntry | null = null
  let bestRank = Number.POSITIVE_INFINITY
  for (const entry of entries) {
    if (entry.kind !== 'file') continue
    const rank = README_CANDIDATES.get(entry.name.toLowerCase())
    if (rank !== undefined && rank < bestRank) {
      best = entry
      bestRank = rank
    }
  }
  return best
}

/** 判断路径是否为 Markdown 文件。 */
export function isMarkdownFilePath(path: string): boolean {
  const lower = path.toLowerCase()
  return lower.endsWith('.md') || lower.endsWith('.markdown')
}

/** 根据文件路径识别代码语言类型。 */
export function detectCodeLanguage(path: string): CodeLanguage {
  const base = (path.split('/').pop() || path).toLowerCase()
  if (base === 'dockerfile' || base.startsWith('dockerfile.')) return 'dockerfile'
  const dot = base.lastIndexOf('.')
  const ext = dot >= 0 ? base.slice(dot + 1) : ''
  switch (ext) {
    case 'py':
    case 'pyi':
      return 'python'
    case 'js':
    case 'mjs':
    case 'cjs':
    case 'jsx':
      return 'javascript'
    case 'ts':
    case 'mts':
    case 'cts':
    case 'tsx':
      return 'typescript'
    case 'json':
    case 'jsonl':
      return 'json'
    case 'yaml':
    case 'yml':
      return 'yaml'
    case 'toml':
      return 'toml'
    case 'sh':
    case 'bash':
    case 'zsh':
      return 'shell'
    case 'md':
    case 'markdown':
      return 'markdown'
    case 'sql':
      return 'sql'
    default:
      return 'plain'
  }
}

/** 返回语言的紧凑展示名称。 */
export function languageBadgeLabel(language: CodeLanguage): string {
  switch (language) {
    case 'python': return 'Python'
    case 'javascript': return 'JavaScript'
    case 'typescript': return 'TypeScript'
    case 'json': return 'JSON'
    case 'yaml': return 'YAML'
    case 'toml': return 'TOML'
    case 'shell': return 'Shell'
    case 'dockerfile': return 'Docker'
    case 'markdown': return 'Markdown'
    case 'sql': return 'SQL'
    default: return ''
  }
}

/** 计算目录条目的图标、语义色调和格式标签。 */
export function presentCodeEntry(entry: CodeTreeEntry): CodeEntryPresentation {
  if (entry.kind === 'directory') {
    return {
      icon: 'mdi-folder',
      tone: 'dir',
      formatLabel: '',
      isFolder: true,
    }
  }
  const lower = entry.name.toLowerCase()
  if (lower.endsWith('.py') || lower.endsWith('.pyi')) {
    return { icon: 'mdi-language-python', tone: 'python', formatLabel: 'Python', isFolder: false }
  }
  if (lower.endsWith('.md') || lower.endsWith('.markdown')) {
    return { icon: 'mdi-language-markdown-outline', tone: 'markdown', formatLabel: 'Markdown', isFolder: false }
  }
  if (lower.endsWith('.json') || lower.endsWith('.jsonl')) {
    return { icon: 'mdi-code-json', tone: 'config', formatLabel: 'JSON', isFolder: false }
  }
  if (lower.endsWith('.yaml') || lower.endsWith('.yml')) {
    return { icon: 'mdi-file-cog-outline', tone: 'config', formatLabel: 'YAML', isFolder: false }
  }
  if (lower.endsWith('.toml') || lower.endsWith('.ini') || lower.endsWith('.cfg') || lower.endsWith('.env')) {
    return { icon: 'mdi-tune-variant', tone: 'config', formatLabel: lower.split('.').pop()?.toUpperCase() || 'CFG', isFolder: false }
  }
  if (lower.endsWith('.sh') || lower.endsWith('.bash') || lower.endsWith('.zsh')) {
    return { icon: 'mdi-console-line', tone: 'shell', formatLabel: 'Shell', isFolder: false }
  }
  if (lower === 'dockerfile' || lower.startsWith('dockerfile.')) {
    return { icon: 'mdi-docker', tone: 'docker', formatLabel: 'Docker', isFolder: false }
  }
  if (/\.(png|jpe?g|gif|webp|svg|ico)$/.test(lower)) {
    return { icon: 'mdi-file-image-outline', tone: 'image', formatLabel: lower.split('.').pop()?.toUpperCase() || 'IMG', isFolder: false }
  }
  if (lower.endsWith('.ts') || lower.endsWith('.tsx')) {
    return { icon: 'mdi-language-typescript', tone: 'code', formatLabel: 'TypeScript', isFolder: false }
  }
  if (lower.endsWith('.js') || lower.endsWith('.jsx')) {
    return { icon: 'mdi-language-javascript', tone: 'config', formatLabel: 'JavaScript', isFolder: false }
  }
  if (lower.endsWith('.sql')) {
    return { icon: 'mdi-database-search-outline', tone: 'code', formatLabel: 'SQL', isFolder: false }
  }
  if (lower.endsWith('.csv') || lower.endsWith('.tsv')) {
    return { icon: 'mdi-table-large', tone: 'doc', formatLabel: lower.split('.').pop()?.toUpperCase() || 'CSV', isFolder: false }
  }
  if (lower.endsWith('.txt') || lower.endsWith('.log') || lower === 'license' || lower.startsWith('requirements')) {
    return { icon: 'mdi-file-document-outline', tone: 'doc', formatLabel: 'Text', isFolder: false }
  }
  const ext = lower.includes('.') ? lower.split('.').pop()?.toUpperCase() || '' : ''
  return {
    icon: 'mdi-file-document-outline',
    tone: 'doc',
    formatLabel: ext.length <= 6 ? ext : '',
    isFolder: false,
  }
}

function pushToken(tokens: CodeToken[], text: string, kind: CodeTokenKind): void {
  if (!text) return
  const prev = tokens.at(-1)
  if (prev && prev.kind === kind) {
    prev.text += text
  } else {
    tokens.push({ text, kind })
  }
}

function tokenizeLine(line: string, language: CodeLanguage): CodeToken[] {
  if (!line || line.length > MAX_HIGHLIGHT_LINE_LENGTH || language === 'plain') {
    return [{ text: line, kind: 'plain' }]
  }

  if (language === 'markdown') {
    if (/^\s*#{1,6}\s/.test(line)) return [{ text: line, kind: 'heading' }]
    if (/^\s*```/.test(line)) return [{ text: line, kind: 'decorator' }]
    if (/^\s*>/.test(line)) return [{ text: line, kind: 'comment' }]
    return [{ text: line, kind: 'plain' }]
  }

  const tokens: CodeToken[] = []
  let index = 0

  if (language === 'yaml' || language === 'toml') {
    const keyMatch = /^(\s*(?:-\s+)?)([A-Za-z0-9_.-]+)(\s*[:=])(.*)$/.exec(line)
    if (keyMatch && !line.trimStart().startsWith('#')) {
      pushToken(tokens, keyMatch[1], 'plain')
      pushToken(tokens, keyMatch[2], 'key')
      pushToken(tokens, keyMatch[3], 'plain')
      const rest = keyMatch[4]
      // 对值部分做轻量字面量着色
      const valueTokens: CodeToken[] = []
      let cursor = 0
      while (cursor < rest.length) {
        const ch = rest[cursor]
        if (ch === '#') {
          pushToken(valueTokens, rest.slice(cursor), 'comment')
          break
        }
        if (ch === '"' || ch === "'") {
          let end = cursor + 1
          while (end < rest.length && rest[end] !== ch) {
            if (rest[end] === '\\' && end + 1 < rest.length) end += 2
            else end += 1
          }
          if (end < rest.length) end += 1
          pushToken(valueTokens, rest.slice(cursor, end), 'string')
          cursor = end
          continue
        }
        const word = /^[A-Za-z0-9_.-]+/.exec(rest.slice(cursor))
        if (word) {
          const text = word[0]
          const kind: CodeTokenKind = /^(?:true|false|null|~)$/i.test(text)
            ? 'keyword'
            : /^-?\d+(?:\.\d+)?$/.test(text)
              ? 'number'
              : 'plain'
          pushToken(valueTokens, text, kind)
          cursor += text.length
          continue
        }
        pushToken(valueTokens, ch, 'plain')
        cursor += 1
      }
      return [...tokens.slice(0, 3), ...valueTokens]
    }
  }

  while (index < line.length) {
    const ch = line[index]

    // 单行注释
    if (
      (ch === '#' && (language === 'python' || language === 'yaml' || language === 'toml' || language === 'shell' || language === 'dockerfile'))
      || (line.startsWith('//', index) && (language === 'javascript' || language === 'typescript'))
      || (line.startsWith('--', index) && language === 'sql')
    ) {
      pushToken(tokens, line.slice(index), 'comment')
      break
    }

    // 装饰器（Python / TypeScript）
    if (ch === '@' && (language === 'python' || language === 'typescript') && (index === 0 || /\s/.test(line[index - 1] || ''))) {
      const decMatch = /^@[A-Za-z_][A-Za-z0-9_.]*/.exec(line.slice(index))
      if (decMatch) {
        pushToken(tokens, decMatch[0], 'decorator')
        index += decMatch[0].length
        continue
      }
    }

    // 字符串字面量
    if (ch === '"' || ch === "'" || (ch === '`' && (language === 'javascript' || language === 'typescript' || language === 'shell'))) {
      const triple = (language === 'python') && (line.startsWith('"""', index) || line.startsWith("'''", index))
      if (triple) {
        const quote = line.slice(index, index + 3)
        const close = line.indexOf(quote, index + 3)
        const end = close >= 0 ? close + 3 : line.length
        pushToken(tokens, line.slice(index, end), 'string')
        index = end
        continue
      }
      let end = index + 1
      while (end < line.length && line[end] !== ch) {
        if (line[end] === '\\' && end + 1 < line.length) end += 2
        else end += 1
      }
      if (end < line.length) end += 1
      const rawStr = line.slice(index, end)
      const isJsonKey = language === 'json' && /^\s*:/.test(line.slice(end))
      pushToken(tokens, rawStr, isJsonKey ? 'key' : 'string')
      index = end
      continue
    }

    // 数字字面量
    if (/\d/.test(ch) && (index === 0 || !/[A-Za-z0-9_]/.test(line[index - 1] || ''))) {
      const numMatch = /^(?:0x[0-9a-fA-F_]+|\d[\d_]*(?:\.[\d_]+)?(?:[eE][+-]?\d+)?)/.exec(line.slice(index))
      if (numMatch) {
        pushToken(tokens, numMatch[0], 'number')
        index += numMatch[0].length
        continue
      }
    }

    // 标识符 / 关键字
    if (/[A-Za-z_]/.test(ch)) {
      const idMatch = /^[A-Za-z_][A-Za-z0-9_]*/.exec(line.slice(index))
      if (idMatch) {
        const word = idMatch[0]
        const upper = word.toUpperCase()
        let kind: CodeTokenKind = 'plain'
        if (language === 'python') {
          if (PYTHON_KEYWORDS.has(word)) kind = 'keyword'
          else if (PYTHON_BUILTINS.has(word)) kind = 'builtin'
        } else if (language === 'javascript' || language === 'typescript') {
          if (JS_TS_KEYWORDS.has(word)) kind = 'keyword'
          else if (JS_TS_BUILTINS.has(word)) kind = 'builtin'
        } else if (language === 'shell') {
          if (SHELL_KEYWORDS.has(word)) kind = 'keyword'
          else if (SHELL_BUILTINS.has(word)) kind = 'builtin'
        } else if (language === 'dockerfile') {
          if (DOCKER_KEYWORDS.has(upper)) kind = 'keyword'
        } else if (language === 'sql') {
          if (SQL_KEYWORDS.has(upper)) kind = 'keyword'
        } else if (language === 'json') {
          if (word === 'true' || word === 'false' || word === 'null') kind = 'keyword'
        }
        pushToken(tokens, word, kind)
        index += word.length
        continue
      }
    }

    pushToken(tokens, ch, 'plain')
    index += 1
  }

  return tokens.length ? tokens : [{ text: line, kind: 'plain' }]
}

/** 对多行代码执行有界词法高亮；大文件自动退回纯文本以保持流畅。 */
export function tokenizeCodeLines(lines: readonly string[], language: CodeLanguage): CodeToken[][] {
  if (lines.length > MAX_HIGHLIGHT_LINES || language === 'plain') {
    return lines.map(line => [{ text: line, kind: 'plain' }])
  }
  return lines.map(line => tokenizeLine(line, language))
}
