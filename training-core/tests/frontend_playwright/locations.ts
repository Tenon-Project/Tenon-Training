import { existsSync } from 'node:fs'
import { dirname, join } from 'node:path'

let root = __dirname
while (!existsSync(join(root, 'manage.py'))) {
  if (root === dirname(root)) throw new Error('未找到项目根目录')
  root = dirname(root)
}
export const webRoot = join(root, 'web_develop')
export const artifactPath = (name: string) => join(root, '.codex-artifacts', name)
