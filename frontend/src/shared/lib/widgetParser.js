import { parseExpression } from '@babel/parser'
import { widgetCatalog } from './widgetCatalog.js'

export { widgetCatalog }

const maxText = 4000

/** 使用花括号内原文判定 JSON。JSX 也能读出十六进制数和表达式，这里不求值。 */
function attributeValue(source, name, value) {
  if (value?.type === 'StringLiteral') {
    if (value.value.length > maxText) throw new Error(`${name} 超过 ${maxText} 个字符`)
    return value.value
  }
  if (value?.type !== 'JSXExpressionContainer') throw new Error(`${name} 属性需要值`)
  let parsed
  try {
    parsed = JSON.parse(source.slice(value.start + 1, value.end - 1))
  } catch {
    throw new Error(`${name} 的花括号只能包含 JSON 字面量`)
  }
  if (Number.isFinite(parsed) || typeof parsed === 'boolean' || Array.isArray(parsed)) return parsed
  throw new Error(`${name} 需要有限数字、布尔值或数组，字符串请直接用引号`)
}

/** 行内修订标签之间的空格有意义，块与块之间的缩进不产生内容。 */
function addText(node, rule, value, index, length) {
  if (!rule.children.includes('#text')) {
    if (value.trim()) throw new Error(`${node.type} 不能直接包含文字`)
    return
  }
  let text = value.replace(/[ \t\r\n]+/g, ' ')
  if (rule.inline) {
    if (!text.trim()) return
  } else {
    if (index === 0) text = text.trimStart()
    if (index === length - 1) text = text.trimEnd()
  }
  if (text.length > maxText) throw new Error(`文字超过 ${maxText} 个字符`)
  if (text) node.children.push(text)
}

/** 只解析一个完整组件，整棵树通过检查后才可交给视图。位置从围栏内第一行算起。 */
export function parseWidget(source) {
  if (typeof source !== 'string' || source.length > 24000)
    throw new Error('组件源码须为不超过 24000 个字符的文本')
  const budget = { images: 0, points: 0, elements: 0 }
  let location

  function visit(element, parent, depth) {
    location = element.loc.start
    if (++budget.elements > 100 || depth > 8) throw new Error('组件超过 100 个元素或 8 层深度')
    if (element.type !== 'JSXElement') throw new Error('只允许组件标签和纯文本')
    const { name, attributes } = element.openingElement
    if (name.type !== 'JSXIdentifier' || !Object.hasOwn(widgetCatalog, name.name))
      throw new Error('组件类型不受支持')
    const type = name.name
    const rule = widgetCatalog[type]
    if (parent ? !widgetCatalog[parent].children.includes(type) : !rule.root)
      throw new Error(parent ? `${parent} 不能包含 ${type}` : `${type} 不能作为根组件`)

    const node = { type }
    for (const attribute of attributes) {
      location = attribute.loc.start
      const field = attribute.name?.name
      if (attribute.name?.type !== 'JSXIdentifier' || !rule.props.includes(field))
        throw new Error(`${type} 含有不支持的属性`)
      if (Object.hasOwn(node, field)) throw new Error(`${type} 的 ${field} 属性重复`)
      node[field] = attributeValue(source, field, attribute.value)
    }

    node.children = []
    for (const [index, child] of element.children.entries()) {
      location = child.loc.start
      if (child.type === 'JSXText') addText(node, rule, child.value, index, element.children.length)
      else node.children.push(visit(child, type, depth + 1))
    }
    location = element.loc.start
    if (!node.children.length) {
      if (rule.children.length && !rule.optionalChildren) throw new Error(`${type} 缺少内容`)
      delete node.children
    }
    rule.check(node, budget)
    return node
  }

  let root
  try {
    root = parseExpression(source, { plugins: ['jsx'], errorRecovery: false })
  } catch (error) {
    const { line = 1, column = 0 } = error.loc || {}
    throw new Error(`第 ${line} 行第 ${column + 1} 列：请检查 JSX 语法及标签是否配对`, {
      cause: error
    })
  }
  try {
    location = root.loc.start
    if (root.comments.length || source.slice(root.start, root.end) !== source.trim())
      throw new Error('围栏中只允许一个根标签，不能有注释或其他代码')
    return visit(root, null, 1)
  } catch (error) {
    throw new Error(`第 ${location.line} 行第 ${location.column + 1} 列：${error.message}`, {
      cause: error
    })
  }
}
