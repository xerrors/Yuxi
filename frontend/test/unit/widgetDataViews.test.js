import assert from 'node:assert/strict'
import test from 'node:test'
import { parseWidget } from '../../src/shared/lib/widgetParser.js'
import { chartParts, dataChartOption } from '../../src/shared/lib/widgetChartOptions.js'

function parse({ type, ...fields }) {
  const attrs = Object.entries(fields).map(([key, value]) =>
    typeof value === 'string' ? `${key}="${value}"` : `${key}={${JSON.stringify(value)}}`
  )
  return parseWidget(`<${type} ${attrs.join(' ')} />`)
}
const chart = (kind, columns, data) => ({ type: 'Chart', label: '样本', kind, columns, data })
const pie = chart('pie', ['状态', '数量'], [['完成', 3]])
const table = { type: 'Table', label: '指标', columns: ['模型', '得分'], data: [['A', 0]] }
const metric = { type: 'Metric', label: '延迟', value: '1.24 s', change: '−18.6%', trend: [2, 1] }
const progress = { type: 'Progress', label: '存储', value: 20, max: 80, unit: 'GB', rank: 1 }

test('饼图和环形图的小份额与真零、近满与全额可以区分', () => {
  const { total, shares } = chartParts([['通过', 99951], ['返修', 49], ['报废', 0]])
  assert.equal(total, 100000)
  assert.match(shares[0], /^>/)
  assert.match(shares[1], /^</)
  assert.doesNotMatch(shares[2], /^[<>]/)
  assert.doesNotMatch(chartParts([['通过', 100000], ['返修', 0]]).shares[0], /^[<>]/)
  assert.match(chartParts([['大项', 1e12], ['小项', 0.00001]]).shares[0], /^>/)
})

test('Timeline 按出现顺序保留事件与可选说明，拒绝超量、空标签和额外字段', () => {
  const event = '<Event time="10:00" label="接收" />'
  const timeline = source => parseWidget(`<Timeline>${source}</Timeline>`)
  assert.deepEqual(timeline(event + '<Event time="11:00" label="完成">交付</Event>').items, [
    { time: '10:00', label: '接收' },
    { time: '11:00', label: '完成', detail: '交付' }
  ])
  assert.throws(() => timeline(event.repeat(61)), /60/)
  assert.throws(() => timeline('<Event time="9:00" label="" />'), /事件/)
  assert.throws(() => timeline('<Event time="9:00" label="跳转" href="/" />'), /属性/)
})

for (const node of [
  pie,
  table,
  metric,
  progress,
  { ...pie, data: [] },
  { ...metric, value: 1.24, unit: '秒', color: 'success', trend: [-1, -1] }
]) {
  test(`${node.type} 保留原始值 ${JSON.stringify(node.data ?? node.trend ?? '')}`, () => {
    assert.deepEqual(parse(node), node)
  })
}

for (const [node, why] of [
  [{ ...metric, value: null }, /value|数值/],
  [{ ...metric, change: 9 }, /change/],
  [{ ...metric, unit: 2 }, /unit/],
  [{ ...metric, color: '#ff0' }, /color/],
  [{ ...metric, trend: [1] }, /trend/],
  [{ ...metric, trend: [0, '1'] }, /trend/],
  [{ ...progress, max: 0 }, /max/],
  [{ ...progress, value: 81 }, /max/],
  [{ ...progress, rank: -1 }, /rank/],
  [{ ...progress, unit: 1 }, /unit/],
  [{ ...table, label: '' }, /label/],
  [{ ...table, columns: [] }, /列标题/],
  [{ ...table, data: Array(61).fill(['A', 0]) }, /60/],
  [{ ...table, data: [['A']] }, /列数/],
  [{ ...table, data: [['A', {}]] }, /得分/],
  [{ ...pie, series: [] }, /属性/],
  [{ ...pie, kind: ['pie'] }, /kind/],
  [{ ...pie, kind: 'unknown' }, /kind/],
  [{ ...pie, data: [['a', -1]] }, /数量/],
  [chart('scatter', ['成本', '得分'], [['0.5', 91]]), /成本/],
  [chart('radar', ['模型', '速度'], [['A', 1]]), /列数/],
  [chart('gantt', ['任务', '开始', '结束'], [['A', '2026-02-30', '2026-03-05']]), /开始/],
  [chart('gantt', ['任务', '开始', '结束'], [['A', '2026-03-02', '2026-03-01']]), /结束日期/],
  [chart('map', ['地点', '经度', '纬度'], [['A', 181, 30]]), /经度/],
  [chart('map', ['地点', '经度', '纬度'], [['A', 20, 91]]), /纬度/],
  [chart('boxplot', ['组', '下须', 'Q1', 'Q2', 'Q3', '上须'], [['A', 0, 5, 4, 6, 8]]), /五数/],
  [chart('candlestick', ['日', '开', '收', '低', '高'], [['一', 30, 25, 26, 35]]), /开收盘/],
  [
    chart(
      'histogram',
      ['下', '上', '频数'],
      [
        [0, 5, 3],
        [4, 8, 3]
      ]
    ),
    /重叠/
  ],
  [chart('histogram', ['下', '上', '频数'], [[0, 5, 3.5]]), /频数/],
  [
    chart(
      'sankey',
      ['起', '止', '量'],
      [
        ['A', 'B', 3],
        ['B', 'C', 2],
        ['C', 'A', 1]
      ]
    ),
    /环路/
  ]
]) {
  test(`${node.type} 拒绝 ${JSON.stringify(node).slice(0, 140)}`, () => {
    assert.throws(() => parse(node), why)
  })
}

test('同量纲雷达轴共用量程，单个对象也能看出各维度差异', () => {
  const node = chart('radar', ['模型', '推理', '速度', '知识'], [['A', 60, 80, 90]])
  const { radar } = dataChartOption(parse(node), {}, [])
  assert.deepEqual(
    radar.indicator.map(({ min, max }) => [min, max]),
    [
      [0, 90],
      [0, 90],
      [0, 90]
    ]
  )
})

test('分箱面积反映频数，不等宽时按宽度换算；瀑布保留负增量', () => {
  const bins = chart(
    'histogram',
    ['下', '上', '频数'],
    [
      [0, 10, 20],
      [10, 30, 20]
    ]
  )
  assert.deepEqual(dataChartOption(parse(bins), {}, []).series[0].data, [
    [0, 10, 0, 2],
    [10, 30, 0, 1]
  ])
  const changes = chart(
    'waterfall',
    ['阶段', '增量'],
    [
      ['收入', 100],
      ['支出', -20],
      ['其他', 15]
    ]
  )
  assert.deepEqual(
    dataChartOption(parse(changes), {}, []).series[0].data.map((r) => r.slice(2)),
    [
      [0, 100],
      [100, 80],
      [80, 95]
    ]
  )
})

test('瀑布图跨零后原路返回，两个相同区间能区分增减方向', () => {
  const changes = chart('waterfall', ['步骤', '增量'], [['甲', 1], ['乙', -2], ['丙', 2]])
  const { series } = dataChartOption(changes, {}, ['blue', 'orange'])
  const color = series[0].itemStyle.color
  assert.equal(color({ dataIndex: 1 }), 'orange')
  assert.equal(color({ dataIndex: 2 }), 'blue')
})

test('热力图同一位置只接受一个值，坐标中可含分隔符', () => {
  const node = chart(
    'heatmap',
    ['月', '组', '值'],
    [
      ['A,B', 'C', 1],
      ['A', 'B,C', 2]
    ]
  )
  assert.deepEqual(parse(node), node)
  node.data.push(['A,B', 'C', 3])
  assert.throws(() => parse(node), /位置重复/)
})

test('热力图在整行能排下十二个读数时显示数值，双栏留给色块', () => {
  const rows = Array.from({ length: 12 }, (_, i) => [String(i), '早班', i ? 0 : -0.001])
  const node = chart('heatmap', ['站位', '班次', '偏差'], rows)
  const visible = (width) => dataChartOption(node, {}, [], [], width).series[0].label.show
  assert.equal(visible(736), true)
  assert.equal(visible(362), false)
})

test('堆叠下限包含零和同组负值之和', () => {
  for (const type of ['stackedArea', 'stackedBar']) {
    const node = {
      type: 'Chart',
      label: '净变化',
      kind: type,
      columns: ['日期','A','B'],
      data: [['一',-6,-7]],
      yAxisMin: -8
    }
    assert.throws(() => parse(node), /堆叠底部 -13/)
    assert.deepEqual(parse({ ...node, yAxisMin: -13 }).data, node.data)
  }
})

test('小数权重用实际最大值投影，零流量不参与桑基布局', () => {
  const bubble = chart(
    'bubble',
    ['x', 'y', '权重'],
    [
      [1, 1, 0.001],
      [2, 2, 0.002]
    ]
  )
  assert.equal(dataChartOption(parse(bubble), {}, []).series[0].symbolSize(bubble.data[1]), 36)
  const funnel = chart(
    'funnel',
    ['阶段', '占比'],
    [
      ['A', 0.002],
      ['B', 0.001]
    ]
  )
  assert.equal(dataChartOption(parse(funnel), {}, []).series[0].max, 0.002)
  const flow = chart(
    'sankey',
    ['起', '止', '流量'],
    [
      ['A', 'B', 0],
      ['C', 'D', 3]
    ]
  )
  const { data, links } = dataChartOption(parse(flow), {}, []).series[0]
  assert.deepEqual(data, [{ name: 'C' }, { name: 'D' }])
  assert.deepEqual(links, [{ source: 'C', target: 'D', value: 3 }])
})
