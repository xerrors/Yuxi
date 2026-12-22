/** 以 Markdown 的顶层围栏为准，引用、列表和普通 HTML 均不提供组件入口。 */
export function isWidgetFence(token) {
  return token.type === 'fence' && token.level === 0 && token.info.trim() === 'widget'
}

/** markdown-it 在文件末尾也会生成 fence token，须核对源行才能判断是否写完。 */
export function isClosedFence(token, lines) {
  const [start, end] = token.map
  const last = lines[end - 1] ?? ''
  return (
    end > start + 1 &&
    new RegExp(`^ {0,3}${token.markup[0]}{${token.markup.length},}[ \\t]*$`).test(last)
  )
}

/** 分块前已解析整篇 Markdown，保留跨段链接与原始行号。组件源码不经过 HTML。 */
export function splitMarkdownBlocks(tokens, env, renderHtml) {
  const blocks = []
  let start = 0
  let ordinal = 0
  function appendHtml(end) {
    if (end > start)
      blocks.push({ key: `text-${ordinal}`, html: renderHtml(tokens.slice(start, end)) })
  }
  if (env.widgets) {
    for (const [index, token] of tokens.entries()) {
      if (!isWidgetFence(token)) continue
      appendHtml(index)
      blocks.push({
        key: `widget-${ordinal++}`,
        source: token.content,
        closed: isClosedFence(token, env.lines),
        start: token.map[0] + 1,
        end: token.map[1]
      })
      start = index + 1
    }
  }
  appendHtml(tokens.length)
  return blocks
}
