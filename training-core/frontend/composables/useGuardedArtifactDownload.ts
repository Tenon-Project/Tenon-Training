import { trainingEndpoints } from './trainingEndpoints.ts'

export function useGuardedArtifactDownload() {
  return async (source: unknown, url: string, kind: 'artifacts' | 'model-versions', id: string): Promise<string> => {
    if (!source || typeof source !== 'object' || !('download_mode' in source) || source.download_mode !== 'guarded_stream') return url
    const canonical = id.toLowerCase().replace(/^([0-9a-f]{8})([0-9a-f]{4})([0-9a-f]{4})([0-9a-f]{4})([0-9a-f]{12})$/, '$1-$2-$3-$4-$5')
    if (!/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/.test(canonical)) throw new Error('Invalid protected artifact download ticket')
    if (kind !== 'artifacts' && kind !== 'model-versions') throw new Error('Invalid protected artifact download ticket')
    const expectedPath = kind === 'artifacts'
      ? trainingEndpoints.artifacts.guardedDownload(canonical)
      : trainingEndpoints.modelVersions.guardedDownload(canonical)
    const target = new URL(url, window.location.origin)
    if (target.origin !== window.location.origin || target.pathname !== expectedPath || target.hash || target.username || target.password || [...target.searchParams.keys()].length !== 1 || !target.searchParams.get('download_ticket')) throw new Error('Invalid protected artifact download ticket')
    return target.href
  }
}


export function openArtifactDownload(source: unknown, url: string): void {
  if (source && typeof source === 'object' && 'download_mode' in source && source.download_mode === 'guarded_stream') {
    // Same-origin attachment navigation avoids buffering an entire checkpoint
    // into a browser Blob and does not depend on an asynchronous popup grant.
    const anchor = document.createElement('a')
    anchor.href = url
    anchor.download = ''
    anchor.rel = 'noopener noreferrer'
    anchor.referrerPolicy = 'no-referrer'
    document.body.appendChild(anchor)
    try { anchor.click() } finally { anchor.remove() }
  } else window.open(url, '_blank', 'noopener,noreferrer')
}
