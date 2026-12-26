function githubReference(resource) {
  return resource.kind === 'github_watch' ? resource.condition_ref : resource.ref
}

/** 跟进预约和源记录共用同一个仓库编号，避免从标题推断链接。 */
export function githubLinkFor(resource, links) {
  const ref = githubReference(resource)
  if (ref?.startsWith('github:')) return links.get(ref.slice('github:'.length).toLowerCase())
}

/** 只使用事项关联的 GitHub 记录。跨仓库同号时，正文中的裸编号无法唯一定位。 */
export function workboardGithubLinks(resources) {
  const links = new Map()
  for (const resource of resources) {
    const ref = githubReference(resource)
    const match = /^github:([a-z0-9-]+\/[a-z0-9_.-]+)(#[1-9]\d{0,18})$/iu.exec(ref)
    if (!match || /\/\.{1,2}$/u.test(match[1])) continue
    const [, repository, number] = match
    const name = repository.toLowerCase() + number
    if (links.has(name)) continue
    const link = {
      name,
      number,
      repository: repository.toLowerCase(),
      url: `https://github.com/${repository}/issues/${number.slice(1)}`
    }
    links.set(name, link)
    links.set(number, links.has(number) ? null : link)
  }
  return links
}

/** 保留普通文本和未识别的编号，不把正文作为 HTML 解析。 */
export function workboardTextParts(text, links) {
  const parts = []
  let offset = 0
  // 先整体匹配网址，避免把其他站点的锚点当成当前事项的编号。
  const refs = /(?<![\w./#-])(?:https?:\/\/[\w./?&=%+#~-]+|(?:(?:github:)?[a-z0-9-]+\/[a-z0-9_.-]+)?#[1-9]\d*(?!\w))/giu
  for (const match of text.matchAll(refs)) {
    const raw = match[0]
    const url = /^https:\/\/github\.com\/([a-z0-9-]+\/[a-z0-9_.-]+)\/(?:pull|issues)\/([1-9]\d{0,18})\/?(?:[?#].*)?$/iu.exec(raw)
    let link = links.get(raw.toLowerCase().replace(/^github:/u, ''))
    if (url && !/\/\.{1,2}$/u.test(url[1])) {
      const name = url[1] + '#' + url[2]
      link = { name, url: raw }
    }
    if (!link) continue
    if (match.index > offset) parts.push({ text: text.slice(offset, match.index) })
    parts.push({ text: raw.startsWith('#') ? link.number : link.name, link })
    offset = match.index + raw.length
  }
  if (offset < text.length) parts.push({ text: text.slice(offset) })
  return parts
}

/** 只缩短普通文字，保留完整链接。摘要未展示的关联仍可从下方直接打开。 */
export function workboardChangeContent(change, links, expanded) {
  const parts = []
  let remaining = 84
  let collapsible = false
  for (const part of workboardTextParts(change.text, links)) {
    const characters = [...part.text]
    if (remaining <= 0 || (!part.link && characters.length > remaining)) {
      collapsible = true
      if (!expanded) {
        const prefix = remaining > 0 ? characters.slice(0, remaining).join('') : ''
        parts.push({ text: prefix.trimEnd() + '…' })
        break
      }
    }
    parts.push(part)
    remaining -= characters.length
  }
  const shown = new Set(parts.map(part => part.link?.url))
  const resources = (change.resources || []).filter(resource => {
    const url = githubLinkFor(resource, links)?.url
    if (!url) return true
    if (shown.has(url)) return false
    shown.add(url)
    return true
  })
  return { parts, resources, collapsible }
}
