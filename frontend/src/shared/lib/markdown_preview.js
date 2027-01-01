import { isClosedFence, isWidgetFence, splitMarkdownBlocks } from './chatWidgets.js'
import MarkdownIt from 'markdown-it'
import markdownItKatex from '@vscode/markdown-it-katex'
import taskLists from 'markdown-it-task-lists'
import DOMPurify from 'dompurify'
import { load as yamlLoad } from 'js-yaml'
import { escapeHtml } from './html.js'
import { normalizeCodeLanguage } from './file_preview.js'
import { renderSvgBlocks } from './svgRenderer.js'
import { createMarkdownRenderCache } from './markdownRenderCache.js'

const markdownKatexPlugin = markdownItKatex.default || markdownItKatex
const FRONTMATTER_MARKER = '---'

let highlighterPromise
const getHighlighter = () => {
  if (!highlighterPromise) {
    highlighterPromise = import('shiki')
      .then(({ createHighlighter }) =>
        createHighlighter({
          themes: ['github-light', 'github-dark'],
          langs: ['plaintext']
        })
      )
      .catch((error) => {
        highlighterPromise = undefined
        throw error
      })
  }
  return highlighterPromise
}

/** 修复展示 HTML 的弯引号，保留 widget 围栏内的原文。 */
const normalizeHtmlTagQuotes = (source, widgets) => {
  if (!source.includes('<') || !/[“”]/.test(source)) return source
  const normalize = (text) =>
    text.replace(/<[^>]+>/g, (tag) => tag.replaceAll('“', '"').replaceAll('”', '"'))
  if (!widgets) return normalize(source)

  const lines = source.split('\n')
  const ranges = markdown.parse(source, {}).filter(isWidgetFence)
  let cursor = 0
  const result = []
  for (const token of ranges) {
    if (cursor < token.map[0]) result.push(normalize(lines.slice(cursor, token.map[0]).join('\n')))
    result.push(lines.slice(token.map[0], token.map[1]).join('\n'))
    cursor = token.map[1]
  }
  if (cursor < lines.length) result.push(normalize(lines.slice(cursor).join('\n')))
  return result.join('\n')
}

const renderFrontmatterValue = (value) => {
  if (Array.isArray(value)) {
    return value.map((item) => `<span class="fm-tag">${escapeHtml(item)}</span>`).join('')
  }

  if (value instanceof Date) {
    return escapeHtml(value.toISOString().slice(0, 10))
  }

  if (typeof value === 'object' && value !== null) {
    return `<pre class="fm-json">${escapeHtml(JSON.stringify(value, null, 2))}</pre>`
  }

  return escapeHtml(value)
}

const renderFrontmatterField = (key, value) => {
  if (key === 'title') {
    return `<strong class="fm-doc-title">${escapeHtml(value)}</strong>`
  }

  if (key === 'date') {
    return `<time>${renderFrontmatterValue(value)}</time>`
  }

  if (key === 'tags' && Array.isArray(value)) {
    return value.map((tag) => `<span class="fm-tag">#${escapeHtml(tag)}</span>`).join('')
  }

  return renderFrontmatterValue(value)
}

const getMarkdownLine = (state, line) => {
  const start = state.bMarks[line]
  const end = state.eMarks[line]
  return state.src.slice(start, end)
}

const renderFrontmatterCard = (data) => {
  const rows = Object.entries(data)
    .map(
      ([key, value]) => `
        <div class="fm-row">
          <div class="fm-key">${escapeHtml(key)}</div>
          <div class="fm-value">${renderFrontmatterField(key, value)}</div>
        </div>`
    )
    .join('')

  return `<section class="frontmatter-card">
    <div class="fm-body">${rows || '<div class="fm-empty">无 frontmatter 信息</div>'}</div>
  </section>`
}

const markdownItFrontmatterCard = (md) => {
  md.block.ruler.before('table', 'frontmatter_card', (state, startLine, endLine, silent) => {
    if (startLine !== 0 || getMarkdownLine(state, startLine).trim() !== FRONTMATTER_MARKER) {
      return false
    }

    let nextLine = startLine + 1
    while (nextLine < endLine && getMarkdownLine(state, nextLine).trim() !== FRONTMATTER_MARKER) {
      nextLine += 1
    }

    if (nextLine >= endLine) return false

    const rawYaml = Array.from({ length: nextLine - startLine - 1 }, (_, index) =>
      getMarkdownLine(state, startLine + index + 1)
    ).join('\n')
    let data

    try {
      data = yamlLoad(rawYaml) || {}
    } catch {
      const foldedDescription = rawYaml.replace(
        /^description:[ \t]*\n(?=[ \t]+\S)/m,
        'description: >-\n'
      )
      if (foldedDescription === rawYaml) return false

      try {
        data = yamlLoad(foldedDescription) || {}
      } catch {
        return false
      }
    }

    if (!data || typeof data !== 'object' || Array.isArray(data)) return false
    if (silent) return true

    const token = state.push('frontmatter_card', 'section', 0)
    token.block = true
    token.map = [startLine, nextLine + 1]
    token.meta = { data }
    state.line = nextLine + 1
    return true
  })

  md.renderer.rules.frontmatter_card = (tokens, idx) => renderFrontmatterCard(tokens[idx].meta.data)
}

const renderedBlocksCache = createMarkdownRenderCache()

const ensureLanguages = async (highlighter, languages) => {
  const loaded = new Set(highlighter.getLoadedLanguages())
  await Promise.all(
    languages
      .filter((language) => !loaded.has(language))
      .map((language) => {
        try {
          return highlighter.loadLanguage(language).catch(() => null)
        } catch {
          return null
        }
      })
  )
}

/** 把 Markdown block 的原始行范围交给预览定位，不改写源文本。 */
const markdownSourceLines = (md) => {
  // 在 taskLists 注入 checkbox HTML 前判断原始正文类型。
  md.core.ruler.after('inline', 'source_lines', (state) => {
    if (!state.env.sourceLines) return
    for (const [index, token] of state.tokens.entries()) {
      if (!token.map || token.nesting === -1 || token.type === 'inline') continue
      token.attrSet('data-source-start', String(token.map[0] + 1))
      token.attrSet('data-source-end', String(token.map[1]))
      if (token.type === 'heading_open') token.attrSet('data-reference-excluded', '')
      if (!['paragraph_open', 'tr_open'].includes(token.type)) continue
      const target = token.hidden ? state.tokens[index - 1] : token
      if (token.type === 'paragraph_open') {
        const children = state.tokens[index + 1].children || []
        if (
          children.some((child) => child.type === 'html_inline') ||
          !children.some(
            (child) => child.type === 'image' || (child.type === 'text' && child.content.trim())
          )
        ) {
          target.attrSet('data-reference-excluded', '')
          continue
        }
      }
      // 紧凑列表隐藏 paragraph 标签，标注范围仍由正文拥有，不能扩大到同项代码或组件。
      target.attrSet('data-reference-start', String(token.map[0] + 1))
      target.attrSet('data-reference-end', String(token.map[1]))
    }
  })
  for (const type of ['fence', 'code_block', 'html_block', 'frontmatter_card', 'math_block']) {
    const render = md.renderer.rules[type]
    if (!render) continue
    md.renderer.rules[type] = (tokens, index, options, env, renderer) => {
      const token = tokens[index]
      // 只展开真正的 SVG 围栏，不在代码示例或组件源码中寻找 SVG。
      const svg =
        type === 'fence' &&
        token.info.trim().toLowerCase() === 'svg' &&
        (!env.lines || isClosedFence(token, env.lines))
      const html = svg
        ? renderSvgBlocks(`${token.markup}svg\n${token.content}${token.markup}`)
        : render(tokens, index, options, env, renderer)
      const map = token.map
      return env.sourceLines && map
        ? `<div data-source-start="${map[0] + 1}" data-source-end="${map[1]}" data-reference-excluded>${html}</div>`
        : html
    }
  }
}

/** 估算可见文字的单行宽度（em），最多计算四行、每行 24 个汉字。 */
function estimateTableTextWidth(children) {
  let width = 0
  for (const child of children) {
    if (child.type === 'html_inline') continue
    for (const char of child.content) {
      width += char.codePointAt(0) > 127 ? 1 : 0.5
      if (width >= 96) return 96
    }
  }
  return width
}

/** 宽表独立滚动，保留原表格的行号、引用和对齐方式。 */
const markdownTables = (md) => {
  md.renderer.rules.table_open = (tokens, index, options, env, renderer) =>
    `<div class="markdown-table-scroll" tabindex="0" role="group" aria-label="表格">${renderer.renderToken(tokens, index, options)}`
  md.renderer.rules.table_close = () => '</table></div>\n'
  const renderCell = (tokens, index, options, env, renderer) => {
    const width = estimateTableTextWidth(tokens[index + 1].children)
    if (width > 10) {
      tokens[index].attrSet('class', 'markdown-cell-wrap')
      const alignment = tokens[index].attrGet('style')
      tokens[index].attrSet('style', `${alignment ? alignment + ';' : ''}--markdown-text-width:${width}em`)
    }
    return renderer.renderToken(tokens, index, options)
  }
  md.renderer.rules.th_open = renderCell
  md.renderer.rules.td_open = renderCell
}

const highlightCode = (highlighter, theme) => (code, lang) => {
  const language = normalizeCodeLanguage(lang)
  const loaded = highlighter.getLoadedLanguages()
  return highlighter.codeToHtml(code, {
    lang: loaded.includes(language) ? language : 'plaintext',
    theme
  })
}

export const createMarkdownRenderer = ({ themeName, highlighter } = {}) =>
  new MarkdownIt({
    html: true,
    breaks: true,
    linkify: true,
    typographer: true,
    highlight: highlighter ? highlightCode(highlighter, themeName) : undefined
  })
    .use(markdownKatexPlugin, { throwOnError: false, errorColor: '#cc0000', trust: false })
    .use(taskLists, { enabled: false, label: false, labelAfter: false })
    .use(markdownItFrontmatterCard)
    .use(markdownTables)
    .use(markdownSourceLines)

const markdown = createMarkdownRenderer()

const sanitizeMarkdown = (html) =>
  DOMPurify.sanitize(html, {
    ADD_TAGS: ['input'],
    ADD_ATTR: [
      'class',
      'style',
      'target',
      'rel',
      'type',
      'checked',
      'disabled',
      'source',
      'colspan',
      'rowspan'
    ]
  })

/** 只给普通代码块加载高亮器。组件单独传给 Vue，不能从清理后的 HTML 推断其身份。 */
export async function renderMarkdownBlocks(
  content,
  { theme = 'github-light', sourceLines = false, widgets = false } = {}
) {
  try {
    const raw = String(content ?? '').replace(/\r\n?/g, '\n')
    const themeName = theme === 'github-dark' ? 'github-dark' : 'github-light'
    const cacheKey = `${widgets}:${sourceLines}:${themeName}:${raw}`
    const cached = renderedBlocksCache.get(cacheKey)
    if (cached) return cached

    const source = normalizeHtmlTagQuotes(raw, widgets)
    const env = { sourceLines, widgets, lines: source.split('\n') }
    const tokens = markdown.parse(source, env)
    const code = tokens.filter(
      (token) =>
        token.type === 'fence' &&
        !(widgets && isWidgetFence(token)) &&
        token.info.trim().toLowerCase() !== 'svg'
    )
    const options = { ...markdown.options }
    if (code.length) {
      try {
        const highlighter = await getHighlighter()
        const languages = new Set(code.map((token) => normalizeCodeLanguage(token.info)))
        languages.delete('')
        await ensureLanguages(highlighter, [...languages])
        options.highlight = highlightCode(highlighter, themeName)
      } catch (error) {
        console.warn('Markdown code highlighting unavailable, rendering without Shiki:', error)
      }
    }

    const blocks = splitMarkdownBlocks(tokens, env, (part) =>
      sanitizeMarkdown(markdown.renderer.render(part, options, env))
    )
    renderedBlocksCache.set(cacheKey, blocks)
    return blocks
  } catch (error) {
    console.error('Failed to render markdown:', error)
    return [{ key: 'text-0', html: `<pre>${escapeHtml(content)}</pre>` }]
  }
}
