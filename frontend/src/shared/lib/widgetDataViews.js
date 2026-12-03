/** 模型只能提交列标题和原始数值；列的位置由图形的业务含义确定。 */
const chartColumns = {
  pie: ['text', 'weight'],
  donut: ['text', 'weight'],
  funnel: ['text', 'weight'],
  scatter: ['number', 'number'],
  bubble: ['number', 'number', 'weight'],
  heatmap: ['text', 'text', 'number'],
  boxplot: ['text', 'number', 'number', 'number', 'number', 'number'],
  violin: ['text', 'number'],
  histogram: ['number', 'number', 'count'],
  waterfall: ['text', 'number'],
  candlestick: ['text', 'number', 'number', 'number', 'number'],
  sankey: ['text', 'text', 'weight'],
  gantt: ['text', 'date', 'date'],
  map: ['text', 'longitude', 'latitude']
}
const multiAxis = ['radar', 'parallel']
const hierarchies = ['treemap', 'sunburst']

export const categorySeriesKinds = ['bar', 'line', 'area', 'stackedBar', 'stackedArea']

export const dataViewProperties = {
  Chart: ['kind', 'label', 'columns', 'data', 'height', 'showLegend', 'yAxisMin'],
  Metric: ['label', 'value', 'change', 'color', 'trend'],
  Progress: ['label', 'value', 'max', 'unit', 'rank', 'color'],
  Table: ['label', 'columns', 'data'],
  Timeline: ['items']
}
const text = (value) => typeof value === 'string' && value.trim().length > 0 && value.length <= 4000
const number = (value) => Number.isFinite(value) && Math.abs(value) <= 1e12

/** 检查单元格及图形专有约束，返回的原始数据可直接参与渲染。 */
export function validateDataView(node) {
  if (node.type === 'Timeline') {
    if (!Array.isArray(node.items) || node.items.length > 60)
      throw new Error('Timeline 最多 60 个事件')
    for (const item of node.items) {
      if (
        !text(item?.label) ||
        Object.keys(item).some(
          (key) => !['label', 'time', 'detail'].includes(key) || !text(item[key])
        )
      ) {
        throw new Error('Timeline 事件需要 label，time 和 detail 为可选文字')
      }
    }
    return
  }
  if (!text(node.label)) throw new Error(`${node.type} 需要非空 label`)
  if (node.type === 'Metric') {
    if (
      !(text(node.value) || number(node.value)) ||
      (node.change !== undefined && !text(node.change))
    )
      throw new Error('Metric 需要数值或显示文字，change 为非空文字')
    if (
      node.trend !== undefined &&
      (!Array.isArray(node.trend) ||
        node.trend.length < 2 ||
        node.trend.length > 60 ||
        !node.trend.every(number))
    )
      throw new Error('Metric trend 需要 2–60 个有限数值')
    return
  }
  if (node.type === 'Progress') {
    const max = node.max === undefined ? 100 : node.max
    if (!number(max) || max <= 0 || !number(node.value) || node.value < 0 || node.value > max)
      throw new Error('Progress value 必须在 0 和正数 max 之间')
    if (node.rank !== undefined && (!Number.isSafeInteger(node.rank) || node.rank < 1))
      throw new Error('Progress rank 必须是正整数')
    if (node.unit !== undefined && !text(node.unit)) throw new Error('Progress unit 必须为非空文字')
    return
  }

  const { kind, columns, data } = node
  if (!Array.isArray(columns) || !columns.length || columns.length > 12 || !columns.every(text))
    throw new Error('columns 需要 1–12 个非空列标题')
  const categorySeries = categorySeriesKinds.includes(kind)
  if ((node.yAxisMin !== undefined || node.showLegend !== undefined) && !categorySeries)
    throw new Error('yAxisMin 和 showLegend 仅适用于分类系列图')
  if (node.yAxisMin !== undefined && !number(node.yAxisMin))
    throw new Error('yAxisMin 必须是绝对值不超过 1e12 的有限数字')
  let types
  if (node.type === 'Table') types = columns.map(() => 'cell')
  else if ((categorySeries && columns.length >= 2) || (multiAxis.includes(kind) && columns.length >= 4))
    types = ['text', ...columns.slice(1).map(() => 'number')]
  else if (hierarchies.includes(kind) && columns.length >= 2)
    types = [...columns.slice(1).map(() => 'text'), 'weight']
  else if (typeof kind === 'string' && Object.hasOwn(chartColumns, kind)) types = chartColumns[kind]
  if (!types || types.length !== columns.length) throw new Error('图表 kind 或列数不匹配')
  if (!Array.isArray(data) || data.length > 60) throw new Error('data 最多 60 行')
  const cells = {
    text,
    number,
    cell: (value) => number(value) || (typeof value === 'string' && value.length <= 4000),
    weight: (value) => number(value) && value >= 0,
    count: (value) => number(value) && Number.isInteger(value) && value >= 0,
    longitude: (value) => number(value) && Math.abs(value) <= 180,
    latitude: (value) => number(value) && Math.abs(value) <= 90,
    date: (value) =>
      typeof value === 'string' &&
      /^\d{4}-\d{2}-\d{2}$/.test(value) &&
      Number.isFinite(Date.parse(value)) &&
      new Date(value).toISOString().slice(0, 10) === value
  }
  const positions = new Set()
  for (const [i, row] of data.entries()) {
    if (!Array.isArray(row) || row.length !== types.length)
      throw new Error(`第 ${i + 1} 行与 columns 列数不一致`)
    types.forEach((type, j) => {
      if (!cells[type](row[j]))
        throw new Error(`第 ${i + 1} 行「${columns[j]}」需要 ${type} 类型的有效值`)
    })
    if (node.yAxisMin !== undefined) {
      const values = row.slice(1)
      if (kind === 'stackedBar' || kind === 'stackedArea') {
        const bottom = values.reduce((sum, value) => sum + Math.min(0, value), 0)
        if (node.yAxisMin > bottom) throw new Error(`第 ${i + 1} 行 yAxisMin 高于堆叠底部 ${bottom}`)
      } else if (node.yAxisMin > Math.min(...values)) {
        throw new Error(`第 ${i + 1} 行的数值低于 yAxisMin`)
      }
    }
    if (kind === 'heatmap') {
      const position = JSON.stringify(row.slice(0, 2))
      if (positions.has(position)) throw new Error(`第 ${i + 1} 行热力图位置重复`)
      positions.add(position)
    }
    if (kind === 'gantt' && row[2] <= row[1]) throw new Error('结束日期必须晚于开始日期')
    if (kind === 'boxplot' && row.slice(2).some((v, j) => v < row[j + 1]))
      throw new Error('箱线图五数必须递增或相等')
    if (
      kind === 'candlestick' &&
      (row[3] > Math.min(row[1], row[2]) || row[4] < Math.max(row[1], row[2]))
    )
      throw new Error('K 线高低价必须包含开收盘价')
    if (kind === 'histogram' && (row[1] <= row[0] || (i && row[0] < data[i - 1][1])))
      throw new Error('直方图区间须递增且互不重叠')
  }
  if (kind === 'sankey') validateFlow(data)
}

/** ECharts 的桑基布局只接受无环的有向流。 */
function validateFlow(rows) {
  const edges = new Map()
  for (const [source, target] of rows) {
    if (!edges.has(source)) edges.set(source, [])
    edges.get(source).push(target)
  }
  const path = new Set()
  const done = new Set()
  function visit(name) {
    if (path.has(name)) throw new Error('桑基图不能包含环路')
    if (done.has(name)) return
    path.add(name)
    for (const target of edges.get(name) || []) visit(target)
    path.delete(name)
    done.add(name)
  }
  for (const name of edges.keys()) visit(name)
}
