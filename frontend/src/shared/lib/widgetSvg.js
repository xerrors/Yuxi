const paints = ['none', 'primary', 'secondary', 'muted', 'tint']
const styleFields = ['fill', 'stroke', 'strokeWidth']
const shapes = ['g', 'path', 'line', 'rect', 'circle', 'ellipse', 'polygon', 'polyline', 'text']
const commandWidths = { M: 2, L: 2, H: 1, V: 1, C: 6, Q: 4, Z: 0 }

const coordinate = (value) => Number.isFinite(value) && Math.abs(value) <= 1e12

// 浏览器只认 SVG 空白符。直接 trim 会让全角空格等通过校验，浏览器却只画出半条线。
function geometryText(value) {
  if (typeof value !== 'string' || /[^\S \t\r\n]/u.test(value))
    throw new Error('图形坐标请使用半角空格、制表符或换行分隔')
  return value.trim()
}

/** 路径允许省略分隔符（例如 10-5），点列和视口需要空白或逗号。 */
function readNumbers(source, path = false) {
  const values = []
  const number = /[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?/y
  const separator = /[ \t\r\n]*,[ \t\r\n]*|[ \t\r\n]+/y
  let offset = 0
  while (offset < source.length) {
    if (offset > 0) {
      separator.lastIndex = offset
      if (separator.test(source)) offset = separator.lastIndex
      else if (!path) throw new Error('坐标之间缺少分隔符')
    }
    number.lastIndex = offset
    const match = number.exec(source)
    if (!match || !coordinate(Number(match[0]))) throw new Error('坐标无效或超过范围')
    values.push(Number(match[0]))
    offset = number.lastIndex
  }
  return values
}

/** 先验证整条路径，避免浏览器画出出错前的部分线段。重复参数按实际段数计数。 */
function pathSize(d) {
  const path = geometryText(d)
  if (!/^[Mm]/.test(path)) throw new Error('路径须从 M 或 m 开始')
  let count = 0
  for (const part of path.split(/(?=[MLHVCQZ])/i)) {
    const width = commandWidths[part[0].toUpperCase()]
    const length = readNumbers(part.slice(1).trim(), true).length
    if (width ? !length || length % width !== 0 : length !== 0)
      throw new Error('路径命令的参数不完整')
    count += width ? length / width : 1
  }
  return count
}

function checkViewport(node) {
  if (typeof node['aria-label'] !== 'string' || !node['aria-label'].trim())
    throw new Error('svg 需要 aria-label 说明图意')
  const box = readNumbers(geometryText(node.viewBox))
  if (box.length !== 4 || box[0] !== 0 || box[1] !== 0 || box[2] <= 0 || box[3] <= 0)
    throw new Error('viewBox 须为 0 0 宽 高，宽高为正数')
  node.viewBox = box.join(' ')
}

/** 给已校验的图解留出约一个字的边距，避免字体宽度差异截断边缘标注。 */
export function diagramViewport(viewBox) {
  const [, , width, height] = viewBox.split(' ').map(Number)
  const minWidth = Math.min(640, Math.max(280, width))
  const fontSize = (13 * width) / minWidth
  return {
    viewBox: [-fontSize, -fontSize, width + 2 * fontSize, height + 2 * fontSize].join(' '),
    style: {
      minWidth: `${minWidth}px`,
      maxWidth: `${minWidth * 1.5}px`,
      fontSize: `${fontSize}px`
    }
  }
}

function pointCount(node) {
  const values = readNumbers(geometryText(node.points))
  if (values.length % 2 || values.length < (node.type === 'polygon' ? 6 : 4))
    throw new Error('points 需要完整坐标对，多边形至少三个点，折线至少两个点')
  return values.length / 2
}

function shape(required, optional = [], children = []) {
  return {
    root: false,
    props: [...required, ...optional, ...styleFields],
    children,
    check(node, budget) {
      for (const name of ['fill', 'stroke']) {
        if (node[name] !== undefined && !paints.includes(node[name]))
          throw new Error(`${name} 需要主题色或 none`)
      }
      if (node.strokeWidth !== undefined && (!coordinate(node.strokeWidth) || node.strokeWidth < 0))
        throw new Error('strokeWidth 必须是非负数')
      if (node.textAnchor !== undefined && !['start', 'middle', 'end'].includes(node.textAnchor))
        throw new Error('textAnchor 取 start、middle 或 end')
      for (const name of required) {
        if (name === 'd' || name === 'points') continue
        if (!coordinate(node[name])) throw new Error(`${name} 需要有效坐标`)
        if (['width', 'height', 'r', 'rx', 'ry'].includes(name) && node[name] <= 0)
          throw new Error(`${name} 须为正数`)
      }
      if (node.type === 'rect') {
        for (const name of ['rx', 'ry']) {
          if (node[name] !== undefined && (!coordinate(node[name]) || node[name] < 0))
            throw new Error(`${name} 须为非负数`)
        }
      }
      if (node.type === 'path') budget.points += pathSize(node.d)
      else if (['polygon', 'polyline'].includes(node.type)) budget.points += pointCount(node)
      else if (node.type !== 'g') budget.points++
      if (budget.points > 512) throw new Error('图形超过 512 个点或线段')
    }
  }
}

/** 只提供几何与主题色，不允许资源、样式、动画和任意 DOM 属性。 */
export const svgCatalog = {
  svg: { root: false, props: ['viewBox', 'aria-label'], children: shapes, check: checkViewport },
  g: shape([], ['textAnchor'], shapes),
  path: shape(['d']),
  line: shape(['x1', 'y1', 'x2', 'y2']),
  rect: shape(['x', 'y', 'width', 'height'], ['rx', 'ry']),
  circle: shape(['cx', 'cy', 'r']),
  ellipse: shape(['cx', 'cy', 'rx', 'ry']),
  polygon: shape(['points']),
  polyline: shape(['points']),
  text: shape(['x', 'y'], ['textAnchor'], ['#text'])
}
