export const ADD_MAX_FILES = 20
export const ADD_MAX_FILE_BYTES = 1024 * 1024
export const ADD_MAX_TOTAL_BYTES = 4 * 1024 * 1024

export interface RepositoryNewFile { path: string; content_base64: string }
export interface AddFilesReceipt { commit: string; branch: string; paths: string[] }

export function isRepositoryFilePath(path: string): boolean {
  return Boolean(path && new TextEncoder().encode(path).length <= 500 && !/[\\\x00-\x1f\x7f]/.test(path)
    && path.split('/').every(part => part && !['.', '..', '.git'].includes(part.toLowerCase())))
}

export function isTargetBranch(branch: string): boolean {
  return Boolean(branch && branch.length <= 200 && !/[\s~^:?*\[\\\x00-\x1f\x7f]/.test(branch)
    && !branch.startsWith('-') && !branch.includes('..') && !branch.includes('@{') && branch !== '@'
    && branch.split('/').every(part => part && !part.startsWith('.') && !part.endsWith('.lock') && !part.endsWith('.')))
}

export function bytesToBase64(bytes: Uint8Array): string {
  let binary = ''
  for (let start = 0; start < bytes.length; start += 0x8000) {
    binary += String.fromCharCode(...bytes.subarray(start, start + 0x8000))
  }
  return btoa(binary)
}

export function joinedPath(directory: string, name: string): string {
  return directory ? directory + '/' + name : name
}

export function hasPathCollision(paths: string[]): boolean {
  const sorted = paths.slice().sort()
  return sorted.some((path,index) => index > 0 && (path === sorted[index-1] || path.startsWith(sorted[index-1] + '/')))
    || sorted.some(path => sorted.some(other => other !== path && other.startsWith(path + '/')))
}

export function parseAddFilesReceipt(value: unknown, expectedBranch: string, paths: string[], base: string): AddFilesReceipt | null {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return null
  const item = value as Record<string, unknown>
  const receiptPaths = item.paths
  if (typeof item.commit !== 'string' || !/^[0-9a-f]{40}$/.test(item.commit) || item.commit === base
    || item.branch !== expectedBranch || !Array.isArray(receiptPaths) || receiptPaths.some(path => typeof path !== 'string')
    || receiptPaths.length !== paths.length || new Set(receiptPaths).size !== paths.length
    || paths.some(path => !receiptPaths.includes(path))) return null
  return {commit:item.commit,branch:expectedBranch,paths: receiptPaths as string[]}
}
