import assert from 'node:assert/strict'
import test from 'node:test'
import { parseWidget } from '../../src/shared/lib/widgetParser.js'
import { dataChartOption } from '../../src/shared/lib/widgetChartOptions.js'

const school = { type: 'Chart', kind: 'bar', label: '各学段时长（年）', columns: ['学段','年数'], data: [['小学',6],['初中',3],['高中',3],['大学本科',4]] }
function parse({ type, ...fields }) {
  const attrs = Object.entries(fields)
    .filter(([, value]) => value !== undefined)
    .map(([key, value]) => `${key}=${typeof value === 'string' ? JSON.stringify(value) : `{${JSON.stringify(value)}}`}`)
  return parseWidget(`<${type} ${attrs.join(' ')} />`)
}
const weather = { type: 'Chart', kind: 'line', label: '每日温度', columns: ['日期','最高温','最低温'], data: [['周一',25,17],['周二',27,19]] }

test('学段样例可以直接作为根，切换比较和构成时共用原始行列', () => {
  assert.deepEqual(parse(school),school)
  const donut = { ...school, kind:'donut', label:'学段占比' }
  assert.deepEqual(parse(donut).data, school.data)
  assert.deepEqual(dataChartOption(school,{},['red']).series[0].data,[6,3,3,4])
  assert.deepEqual(dataChartOption(donut,{},['red']).series[0].data.map(p => p.value),[6,3,3,4])
})

test('柱顶标数要能完整显示，双栏放不下大数时保留原值供读者查看', () => {
  const chart = { ...school, data: school.data.map(([label, n]) => [label, n * 1e9]) }
  const series = (width) => dataChartOption(chart, {}, ['red'], [], width).series[0]
  assert.equal(series(736).label.show, true)
  assert.equal(series(362).label, undefined)
  assert.deepEqual(series(362).data, [6e9, 3e9, 3e9, 4e9])
})

test('分类轴缩写同前缀的长名称时保留尾码，悬停取值仍用全名', () => {
  const names = ['甲', '乙'].map((id) => '华北一号仓储中心东区高层货架第十二巷超长库位名称' + id)
  const chart = { ...school, data: names.map((name) => [name, 1]) }
  const { xAxis } = dataChartOption(chart, {}, [], [], 362)
  assert.deepEqual(xAxis.data, names)
  const short = names.map(xAxis.axisLabel.formatter)
  assert.ok(short[0].length < names[0].length)
  assert.match(short[0], /甲$/)
  assert.match(short[1], /乙$/)
})

test('系列名称、顺序与值按数值列映射，隐藏一个系列保留其他观测', () => {
  for (const kind of ['bar','line','area','stackedBar','stackedArea']) {
    const chart = parse({...weather,kind})
    const options = dataChartOption(chart,{},['red','blue'],[0])
    assert.deepEqual(options.xAxis.data,['周一','周二'])
    assert.deepEqual(options.series.map(s => s.name),['最高温','最低温'])
    assert.deepEqual(options.series.map(s => s.data),[[],[17,19]])
    assert.deepEqual(chart.data,weather.data)
    assert.equal(options.series.every(s=>!!s.stack),kind.startsWith('stacked'))
  }
})

for (const [name,change,error] of [
  ['缺少 kind',{kind:undefined},/kind/],
  ['对象行',{data:[{day:'周一',high:25,low:17}]},/第 1 行/],
  ['旧字段',{xAxis:'day',series:[{type:'line',dataKey:'high'}]},/属性/],
  ['缺少系列列',{columns:['日期']},/列数/],
  ['行宽不匹配',{data:[['周一',25]]},/第 1 行/],
  ['缺少类别',{data:[[' ',25,17]]},/日期/],
  ['系列值为字符串',{data:[['周一',25,'17']]},/最低温/],
  ['数值越界',{data:[['周一',1e12+1,17]]},/最高温/],
  ['超过行数',{data:Array(61).fill(['周一',25,17])},/60/],
  ['非法范围',{yAxisMin:null},/yAxisMin/],
  ['柱图从正值起画',{...school,yAxisMin:2},/包含零/],
  ['截去后续观测',{yAxisMin:17,data:[['周一',25,17],['周二',27,16]]},/第 2 行/],
  ['非布尔图例',{showLegend:1},/showLegend/],
  ['不适用的轴设置',{...school,kind:'donut',yAxisMin:0},/仅适用/],
  ['非法高度',{height:401},/height/]
]) {
  test('图表拒绝'+name,()=>assert.throws(()=>parse({...weather,...change}),error))
}

test('可用空行、边界数值与中文列名，可配置纵轴下限和图例',()=>{
  for(const data of [[],Array(60).fill(['周一',1e12,-1e12])]) {
    const chart={...weather,data,yAxisMin:-1e12,showLegend:false}
    assert.deepEqual(parse(chart),chart)
  }
})
