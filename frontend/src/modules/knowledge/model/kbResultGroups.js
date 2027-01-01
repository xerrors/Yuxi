/** 按知识库文件身份聚合检索片段。 */
export function groupKnowledgeChunks(chunks) {
  const groups = new Map()

  for (const item of chunks) {
    const kbId = item?.kb_id || ''
    const fileId = item?.file_id || ''
    const metadata = item?.metadata
    // 外部检索结果的来源可能是数字或对象，排序只使用有效的名称。
    const filename = [
      metadata?.source,
      metadata?.file_name,
      metadata?.filename,
      metadata?.title,
      item?.file_name,
      item?.filename,
      fileId,
      kbId
    ].find((name) => typeof name === 'string' && name.trim()) || '未知来源'
    const key = `${kbId}\u0000${fileId}\u0000${filename}`

    if (!groups.has(key)) {
      groups.set(key, {
        key,
        filename,
        kb_id: kbId,
        file_id: fileId,
        chunks: []
      })
    }
    groups.get(key).chunks.push(item)
  }

  return Array.from(groups.values()).sort((a, b) => a.filename.localeCompare(b.filename))
}
