/** 检查 URL 中的 ASCII 空白与控制字符。 */
export function hasUnsafeUrlCharacters(value: string): boolean {
  return Array.from(value).some(character => {
    const code = character.charCodeAt(0)
    return code <= 32 || code === 127
  })
}
