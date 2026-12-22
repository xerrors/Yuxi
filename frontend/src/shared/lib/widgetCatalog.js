import { validateDataView } from './widgetDataViews.js'
import { svgCatalog } from './widgetSvg.js'

const layout = ['Stack', 'Row', 'Grid', 'Box']
const data = ['Chart', 'Metric', 'Progress', 'Table', 'Timeline']
const roots = [
  ...layout,
  ...data,
  'Heading',
  'Text',
  'Caption',
  'Badge',
  'Figure',
  'Image',
  'Button'
]
const blocks = [...roots, 'Divider']
const plain = ['#text']
const inline = ['#text', 'Strong', 'Ins', 'Del', 'Highlight']
const text = (value) => typeof value === 'string' && Boolean(value.trim())

function checkLayout(node) {
  if (node.gap !== undefined && !['sm', 'md', 'lg'].includes(node.gap))
    throw new Error('gap 取 sm、md 或 lg')
  if (node.tone !== undefined && !['plain', 'subtle'].includes(node.tone))
    throw new Error('tone 取 plain 或 subtle')
  if (node.type === 'Grid' && ![1, 2, 3, 4].includes(node.columns))
    throw new Error('Grid 需要 1 到 4 列')
}

function checkFigure({ children: [visual, caption, extra] }) {
  if (visual.type === 'Caption' || (caption && caption.type !== 'Caption') || extra)
    throw new Error('Figure 包含一幅图，后面可放一个 Caption')
  if (visual.type === 'Layer' && !caption) throw new Error('请用 Caption 说明图片中的标号')
}

function checkLayer({ children: [image, ...pins] }) {
  if (image.type !== 'Image' || !pins.length || pins.some((pin) => pin.type !== 'Pin'))
    throw new Error('Layer 先放一张 Image，再放至少一个 Pin')
  if (image.caption !== undefined) throw new Error('标注说明请写在 Figure 的 Caption 中')
  if (image.fit === 'cover' || image.aspectRatio !== undefined)
    throw new Error('标注图片需保留原图比例，不能裁切')
}

function checkPin({ x, y }) {
  if (![x, y].every((v) => Number.isFinite(v) && v >= 0 && v <= 100))
    throw new Error('Pin 的 x、y 必须是 0 至 100 的百分数')
}

function isImageSource(src) {
  if (!text(src) || /[\s\\\0]/.test(src) || !/^(?:https:\/\/[^/]|\/(?!\/))/.test(src)) return false
  try {
    const url = new URL(src, 'https://widget.invalid')
    return url.protocol === 'https:' && !url.username && !url.password
  } catch {
    return false
  }
}

function checkImage(node, budget) {
  if (++budget.images > 8) throw new Error('图片不能超过 8 张')
  if ((node.src !== undefined) === (node.path !== undefined))
    throw new Error('Image 必须指定 src 或 path 之一')
  if (node.path !== undefined) {
    const { path } = node
    if (
      !text(path) ||
      !path.startsWith('/') ||
      path.startsWith('//') ||
      /[\\\0\r\n]/.test(path) ||
      path.includes('://') ||
      path.split('/').includes('..')
    )
      throw new Error('Image path 必须是无跳转的沙盒虚拟绝对路径')
  } else if (!isImageSource(node.src))
    throw new Error('Image src 必须是无凭据的 HTTPS 地址或同源绝对路径')
  if (!text(node.alt)) throw new Error('Image 需要非空 alt')
  if (node.caption !== undefined && !text(node.caption)) throw new Error('caption 需要非空短语')
  if (node.fit !== undefined && !['cover', 'contain'].includes(node.fit))
    throw new Error('fit 只支持 cover 或 contain')
  if (
    node.aspectRatio !== undefined &&
    (!Number.isFinite(node.aspectRatio) || node.aspectRatio < 0.5 || node.aspectRatio > 3)
  )
    throw new Error('aspectRatio 需要 0.5 到 3 的数字')
}

/** 事件仅可写在 Timeline 内，沿用数据视图的顺序和字段。 */
function checkTimeline(node) {
  if (node.children.length > 60) throw new Error('Timeline 最多 60 个事件')
  node.items = node.children.map(({ time, label, children }) =>
    children ? { time, label, detail: children[0] } : { time, label }
  )
  delete node.children
}

function checkEvent({ time, label }) {
  if (!text(time) || !text(label)) throw new Error('事件需要 time 和 label')
}

/** 允许 emoji 连字，拒绝空白按钮和可能改变可见字序的控制符。 */
function checkButton({ children: [label] }) {
  if (
    /^[\s\p{Default_Ignorable_Code_Point}]+$/u.test(label) ||
    /[\p{Cc}\p{Bidi_Control}]/u.test(label)
  )
    throw new Error('Button 需要可见的文字，不能含控制符')
}

function entry(props = [], children = [], check = () => {}) {
  return { props, children, check }
}

/** 每个标签只在目录里声明一次，校验与绘制共用相同字段。 */
export const widgetCatalog = {
  ...svgCatalog,
  Stack: entry(['gap'], blocks, checkLayout),
  Row: entry(['gap'], blocks, checkLayout),
  Grid: entry(['gap', 'columns'], blocks, checkLayout),
  Box: entry(['gap', 'tone'], blocks, checkLayout),
  Divider: entry(),
  Heading: entry([], plain),
  Text: entry([], inline),
  Caption: entry([], inline),
  Badge: entry([], plain),
  Strong: entry([], plain),
  Ins: entry([], plain),
  Del: entry([], plain),
  Highlight: entry([], plain),
  Figure: entry([], ['Image', 'Layer', 'svg', 'Caption'], checkFigure),
  Layer: entry([], ['Image', 'Pin'], checkLayer),
  Pin: entry(['x', 'y'], [], checkPin),
  Image: entry(['src', 'path', 'alt', 'caption', 'fit', 'aspectRatio'], [], checkImage),
  Button: entry([], plain, checkButton),
  Chart: entry(
    ['kind', 'label', 'columns', 'data', 'height', 'showLegend', 'yAxisMin'],
    [],
    validateDataView
  ),
  Metric: entry(['label', 'value', 'unit', 'change', 'color', 'trend'], [], validateDataView),
  Progress: entry(['label', 'value', 'max', 'unit', 'rank', 'color'], [], validateDataView),
  Table: entry(['label', 'columns', 'data'], [], validateDataView),
  Timeline: entry([], ['Event'], checkTimeline),
  Event: { ...entry(['time', 'label'], plain, checkEvent), optionalChildren: true }
}
for (const [name, item] of Object.entries(widgetCatalog)) {
  item.root = roots.includes(name)
  item.inline = inline.includes(name)
}
