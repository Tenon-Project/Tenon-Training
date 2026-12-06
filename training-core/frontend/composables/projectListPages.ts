export interface ProjectListPage<T> {
  list: T[]
  currentPage: number
  maxPage: number
}

/** 读取完整项目目录，拒绝翻页期间变化或不完整的结果。 */
export async function loadProjectPages<T extends { id: string | number }>(
  read: (page: number) => Promise<ProjectListPage<T> | null>,
  current: () => boolean,
): Promise<T[]> {
  const rows: T[] = [], ids = new Set<string>()
  let pages = -1
  for (let page = 1; page <= 50; page++) {
    if (!current()) return []
    const data = await read(page)
    if (!current()) return []
    if (!data || !Number.isSafeInteger(data.maxPage) || data.maxPage < 0
      || data.currentPage !== page || data.maxPage > 50
      || !Array.isArray(data.list)) throw new Error('Invalid project pagination')
    if (pages < 0) pages = data.maxPage
    if (pages !== data.maxPage || data.list.length > 200
      || (pages === 0 ? data.list.length !== 0 : data.list.length === 0)
      || (page < pages && data.list.length !== 200)) {
      throw new Error('Project list changed during loading')
    }
    for (const row of data.list) {
      if (!row || (typeof row.id !== 'string' && typeof row.id !== 'number') || !String(row.id)) {
        throw new Error('Invalid project identifier')
      }
      const id = String(row.id)
      if (ids.has(id)) throw new Error('Duplicate project in pagination')
      ids.add(id)
      rows.push(row)
    }
    if (page >= data.maxPage) return rows
  }
  throw new Error('Project catalog exceeds supported size')
}
