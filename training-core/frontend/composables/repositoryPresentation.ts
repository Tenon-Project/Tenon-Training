export function repositoryName(value: string): string {
  try {
    const url = new URL(value)
    return decodeURIComponent(url.pathname.split('/').filter(Boolean).at(-1) ?? '').replace(/\.git$/, '') || url.hostname
  } catch {
    return value
  }
}
