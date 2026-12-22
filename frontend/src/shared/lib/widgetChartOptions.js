import { format } from 'echarts/core'
import { categorySeriesKinds } from './widgetDataViews.js'

const percent = new Intl.NumberFormat(undefined, { style: 'percent', maximumFractionDigits: 1 })

/** 饼图与环形图共用合计和图例。浮点求和可能丢失小项，只有一项为正才算独占。 */
export function chartParts(data) {
  const total = data.reduce((sum, [, value]) => sum + value, 0)
  const multiple = data.filter(([, value]) => value > 0).length > 1
  const shares = data.map(([, value]) => {
    if (!total) return '—'
    if (!value) return percent.format(0)
    const share = value / total
    if (share < 0.001) return `<${percent.format(0.001)}`
    if (multiple && share > 0.999) return `>${percent.format(0.999)}`
    return percent.format(share)
  })
  return { total, shares }
}

/** 将已经过校验的行列转换为对应图形，所有 ECharts 配置均由前端拥有。 */
export function dataChartOption(node, ink, colors, hiddenSeries = [], width = Infinity) {
  const { kind, columns, data } = node
  const labels = data.map((row) => row[0])
  // 库位、站点等名称常以编号结尾。只缩短图上的文字，保留提示框中的原名。
  const fitName = (name, space) => {
    const suffix = Array.from(name).slice(-2).join('')
    return format.truncateText(name, space, `12px ${ink.fontFamily || 'sans-serif'}`, `…${suffix}`)
  }
  const chartInset = 8
  const plotHeight = (node.height || 240) - 2 * chartInset
  const category = {
    type: 'category',
    axisLabel: { hideOverlap: true, width: 70, overflow: 'truncate' }
  }
  const numeric = { type: 'value', scale: true, splitNumber: 4 }
  const grid = { top: 28, bottom: 28, left: 6, right: 16 }
  const axis = (spec) => ({
    ...spec,
    nameTextStyle: { color: ink.muted },
    axisLabel: { color: ink.muted, ...spec.axisLabel },
    splitLine: { lineStyle: { color: ink.border, type: 'dashed' } }
  })
  const cartesian = (xAxis, yAxis, series) => ({
    grid,
    xAxis: { ...axis(xAxis), splitLine: { show: false } },
    yAxis: axis(yAxis),
    series,
    tooltip: {
      formatter: ({ dataIndex }) =>
        columns.map((col, i) => `${col}：${data[dataIndex][i]}`).join('\n')
    }
  })
  const pieces = () =>
    data.map(([name, value], i) => ({
      name,
      value,
      itemStyle: { color: colors[i % colors.length] }
    }))

  if (categorySeriesKinds.includes(kind)) {
    const bars = kind === 'bar' || kind === 'stackedBar'
    // 给纵轴留 64px，类目间留出四分之一的空隙，避免长名称挤掉相邻刻度。
    const labelWidth = Math.max(70, ((width - 64) / labels.length) * 0.75)
    category.axisLabel = { hideOverlap: true, formatter: (name) => fitName(name, labelWidth) }
    // 柱顶只放能排开的短数值。为纵轴和每根柱预留一份数字宽度，避免最右端数字被截断。
    const showValues =
      kind === 'bar' &&
      columns.length === 2 &&
      data.length <= 8 &&
      data.every(([, value]) => value >= 0 && (String(value).length * 8 + 16) * (data.length + 1) <= width)
    return {
      grid: { left: 0, right: 8, top: showValues ? 26 : 16, bottom: 28 },
      xAxis: {
        ...axis(category), data: labels, axisTick: { show: false },
        axisLine: { lineStyle: { color: ink.border } }, splitLine: { show: false }
      },
      yAxis: axis({ type: 'value', min: node.yAxisMin, splitNumber: 4 }),
      series: columns.slice(1).map((name, index) => ({
        name,
        type: bars ? 'bar' : 'line',
        stack: kind.startsWith('stacked') ? kind : undefined,
        areaStyle: kind === 'area' || kind === 'stackedArea' ? { opacity: 0.3 } : undefined,
        itemStyle: { color: colors[index % colors.length], borderRadius: kind === 'bar' ? [4,4,0,0] : 0 },
        data: hiddenSeries.includes(index) ? [] : data.map(row => row[index + 1]),
        barMaxWidth: showValues ? 64 : 28,
        label: showValues ? { show: true, position: 'top', color: ink.text } : undefined,
        labelLayout: showValues ? { hideOverlap: true } : undefined,
        symbolSize: 6, lineStyle: { width: 2.5 }, emphasis: { focus: 'series' }
      }))
    }
  }

  switch (kind) {
    case 'pie':
    case 'donut':
      return {
        series: [
          {
            type: 'pie',
            radius: kind === 'donut' ? ['60%', '90%'] : '90%',
            stillShowZeroSum: false,
            label: { show: false },
            itemStyle: { borderColor: ink.surface, borderWidth: 2 },
            data: pieces()
          }
        ]
      }
    case 'funnel': {
      const gap = Math.min(3, plotHeight / Math.max(1, data.length) / 4)
      return {
        series: [
          {
            type: 'funnel',
            sort: 'none',
            left: '7%',
            width: '60%',
            top: chartInset,
            bottom: chartInset,
            gap,
            max: Math.max(...data.map((row) => row[1])) || 1,
            label: {
              position: 'right',
              formatter: '{b} · {c}',
              color: ink.text,
              width: 120,
              overflow: 'truncate'
            },
            labelLine: { length: 12, lineStyle: { color: ink.muted } },
            itemStyle: { borderColor: ink.surface },
            data: pieces()
          }
        ]
      }
    }
    case 'scatter':
    case 'bubble': {
      const max = Math.max(...data.map((row) => row[2] || 0)) || 1
      const symbolSize = kind === 'bubble' ? (row) => 36 * Math.sqrt(row[2] / max) : 10
      return cartesian(
        { ...numeric, name: columns[0], nameLocation: 'middle', nameGap: 24 },
        { ...numeric, name: columns[1], nameLocation: 'end' },
        [
          {
            type: 'scatter',
            dimensions: columns,
            encode: { x: 0, y: 1, tooltip: columns.map((_, i) => i) },
            symbolSize,
            data
          }
        ]
      )
    }
    case 'radar': {
      const values = data.flatMap((row) => row.slice(1))
      const min = Math.min(0, ...values),
        max = Math.max(0, ...values)
      const indicator = columns
        .slice(1)
        .map((name) => ({ name, min, max: min === max ? min + 1 : max }))
      return {
        legend: {
          selectedMode: false,
          type: 'scroll',
          itemWidth: 14,
          itemHeight: 8,
          bottom: 0,
          data: labels,
          textStyle: { color: ink.text }
        },
        radar: {
          indicator,
          center: ['50%', '48%'],
          radius: '68%',
          splitNumber: 4,
          splitArea: { show: false },
          axisLine: { lineStyle: { color: ink.border } },
          splitLine: { lineStyle: { color: ink.border } },
          axisName: { color: ink.text, width: 68, overflow: 'truncate' }
        },
        series: [
          {
            type: 'radar',
            areaStyle: { opacity: 0.1 },
            data: data.map(([name, ...value]) => ({ name, value }))
          }
        ]
      }
    }
    case 'parallel':
      return {
        parallel: { left: '10%', right: '12%', top: 40, bottom: 16 },
        parallelAxis: columns.slice(1).map((name, dim) => ({
          dim,
          name,
          nameTextStyle: { color: ink.text },
          axisLabel: { color: ink.muted }
        })),
        series: data.map(([name, ...values]) => ({
          type: 'parallel',
          name,
          lineStyle: { width: 2 },
          data: [values]
        })),
        legend: {
          selectedMode: false,
          type: 'scroll',
          data: labels,
          textStyle: { color: ink.text }
        }
      }
    case 'heatmap': {
      const xs = [...new Set(labels)]
      const ys = [...new Set(data.map((row) => row[1]))]
      const values = data.map((row) => row[2])
      const min = Math.min(...values),
        max = Math.max(...values)
      // 扣除两轴和色标，按最长读数估算每格需要的空间。
      const cellWidth = (width - 100) / xs.length
      const cellHeight = ((node.height || 240) - 80) / ys.length
      const showValues = cellHeight >= 18 && values.every((v) => String(v).length * 7 + 8 <= cellWidth)
      return {
        ...cartesian({ ...category, data: xs }, { ...category, data: ys }, [
          {
            type: 'heatmap',
            itemStyle: { borderColor: ink.surface, borderWidth: 1 },
            data: data.map(([x, y, v]) => [xs.indexOf(x), ys.indexOf(y), v]),
            label: { show: showValues }
          }
        ]),
        grid: { ...grid, top: 10, bottom: 48 },
        visualMap: {
          type: 'continuous',
          orient: 'horizontal',
          left: 'center',
          bottom: 0,
          text: [String(max), String(min)],
          textStyle: { color: ink.muted },
          itemHeight: 100,
          itemWidth: 8,
          precision: 2,
          min,
          max: min === max ? max + 1 : max,
          dimension: 2,
          show: min !== max,
          inRange: { color: [ink.tint, ink.accent] }
        }
      }
    }
    case 'boxplot':
    case 'candlestick':
      return cartesian({ ...category, data: labels }, numeric, [
        { type: kind, data: data.map((row) => row.slice(1)) }
      ])
    case 'histogram':
      // 面积表示频数；不等宽分箱用频数密度，保留真实横轴距离。
      return cartesian(numeric, { type: 'value', name: '频数密度' }, [
        intervalSeries(data.map(([lo, hi, n]) => [lo, hi, 0, n / (hi - lo)]))
      ])
    case 'waterfall': {
      let total = 0
      const ranges = data.map(([, change], i) => {
        const previous = total
        total += change
        return [i, i, previous, total]
      })
      // 往返两次的柱形可能完全相同，轴标和颜色都按本次增量标出方向。
      const steps = data.map(([name, change]) =>
        change === 0 ? name : `${change > 0 ? '↑' : '↓'} ${name}`
      )
      return cartesian({ ...category, data: steps }, { type: 'value' }, [
        {
          ...intervalSeries(ranges, true),
          itemStyle: { color: ({ dataIndex }) => colors[data[dataIndex][1] < 0 ? 1 : 0] }
        }
      ])
    }
    case 'gantt': {
      const ranges = data.map(([, start, end], i) => [Date.parse(start), Date.parse(end), i, i])
      return {
        useUTC: true,
        ...cartesian(
          { type: 'time', min: 'dataMin', max: 'dataMax' },
          { ...category, inverse: true, data: labels },
          [intervalSeries(ranges, false, true)]
        )
      }
    }
    case 'violin':
      return violinOption(data, axis(category), axis(numeric), grid)
    case 'treemap':
    case 'sunburst':
      return {
        series: [
          {
            type: kind,
            data: hierarchy(data),
            roam: false,
            nodeClick: false,
            breadcrumb: { show: false },
            ...(kind === 'treemap'
              ? {
                  top: 4,
                  bottom: 4,
                  left: 4,
                  right: 4,
                  itemStyle: { gapWidth: 2, borderWidth: 1, borderColor: ink.surface },
                  // 让 ECharts 根据每个色块的明暗选择文字颜色。
                  label: { color: null },
                  upperLabel: { show: columns.length > 2, height: 22, color: ink.text }
                }
              : { radius: ['10%', '93%'], label: { rotate: 'radial' } })
          }
        ]
      }
    case 'sankey': {
      const flows = data.filter(([, , value]) => value > 0)
      const names = [...new Set(flows.flatMap(([source, target]) => [source, target]))]
      return {
        series: [
          {
            type: 'sankey',
            draggable: false,
            left: 4,
            right: '18%',
            top: chartInset,
            bottom: chartInset,
            // 间距最多使用绘图区的四分之一，给流量比例保留高度。
            nodeGap: Math.min(8, plotHeight / Math.max(1, names.length) / 4),
            label: {
              color: ink.text,
              formatter: ({ name }) => fitName(name, Math.max(50, width * 0.18 - 12))
            },
            data: names.map((name) => ({ name })),
            links: flows.map(([source, target, value]) => ({ source, target, value })),
            lineStyle: { color: 'gradient', opacity: 0.38 }
          }
        ]
      }
    }
    case 'map':
      return {
        geo: {
          map: 'widget-world',
          boundingCoords: [
            [-180, 90],
            [180, -90]
          ],
          aspectScale: 1,
          silent: true,
          itemStyle: { areaColor: ink.border, borderWidth: 0 },
          left: '4%',
          right: '4%',
          top: '5%',
          bottom: '5%',
          preserveAspect: 'contain'
        },
        series: [
          {
            type: 'scatter',
            coordinateSystem: 'geo',
            symbolSize: 9,
            itemStyle: { color: ink.accent },
            label: { show: true, position: 'top', formatter: '{b}', color: ink.text },
            labelLayout: { hideOverlap: true },
            data: data.map(([name, ...value]) => ({ name, value }))
          }
        ]
      }
  }
}

/** 分类轴上的小数端点须由带宽换算；数值及日期轴直接投影端点。 */
function intervalSeries(data, categoryX = false, categoryY = false) {
  return {
    type: 'custom',
    data,
    encode: { x: [0, 1], y: [2, 3] },
    renderItem(_params, api) {
      const [lo, hi, bottom, top] = [0, 1, 2, 3].map((i) => api.value(i))
      const midX = (lo + hi) / 2,
        midY = (bottom + top) / 2
      const [x1, y1] = api.coord([categoryX ? midX : lo, categoryY ? midY : bottom])
      const [x2, y2] = api.coord([categoryX ? midX : hi, categoryY ? midY : top])
      const width = categoryX ? api.size([1, 0])[0] * 0.64 : Math.abs(x2 - x1)
      const height = categoryY ? api.size([0, 1])[1] * 0.56 : Math.abs(y2 - y1)
      return {
        type: 'rect',
        shape: {
          x: categoryX ? x1 - width / 2 : Math.min(x1, x2),
          y: categoryY ? y1 - height / 2 : Math.min(y1, y2),
          width,
          height
        },
        style: { fill: api.visual('color') }
      }
    }
  }
}

/** 相同路径的叶值相加，内部节点由子树面积决定。 */
function hierarchy(rows) {
  const root = []
  for (const row of rows) {
    let siblings = root
    for (const [level, name] of row.slice(0, -1).entries()) {
      let item = siblings.find((child) => child.name === name)
      if (!item) {
        item = level === row.length - 2 ? { name, value: 0 } : { name, children: [] }
        siblings.push(item)
      }
      if (item.children) siblings = item.children
      else item.value += row.at(-1)
    }
  }
  return root
}

/** 在观测范围内用高斯核估计每组样本密度，常量组显示横线。 */
function violinOption(data, category, numeric, grid) {
  const labels = [...new Set(data.map((row) => row[0]))]
  const samples = labels.map((label) => data.filter((row) => row[0] === label).map((row) => row[1]))
  const curves = samples.map((values) => {
    const min = Math.min(...values),
      max = Math.max(...values)
    if (min === max) return [[min, 1]]
    const mean = values.reduce((a, b) => a + b, 0) / values.length
    const sd = Math.sqrt(values.reduce((s, v) => s + (v - mean) ** 2, 0) / values.length)
    const bandwidth = 1.06 * sd * values.length ** -0.2
    const curve = Array.from({ length: 41 }, (_, i) => {
      const y = min + ((max - min) * i) / 40
      return [y, values.reduce((sum, v) => sum + Math.exp(-0.5 * ((y - v) / bandwidth) ** 2), 0)]
    })
    const peak = Math.max(...curve.map((point) => point[1]))
    return curve.map(([y, d]) => [y, d / peak])
  })
  return {
    grid,
    tooltip: {
      formatter: ({ dataIndex }) => `${labels[dataIndex]}：${samples[dataIndex].join('、')}`
    },
    xAxis: { ...category, data: labels },
    yAxis: numeric,
    series: [
      {
        type: 'custom',
        data: samples.map((values, i) => [i, Math.min(...values), Math.max(...values)]),
        encode: { x: 0, y: [1, 2] },
        renderItem(params, api) {
          const i = params.dataIndex,
            half = api.size([1, 0])[0] * 0.4
          const side = (sign) =>
            curves[i].map(([value, d]) => {
              const [x, y] = api.coord([i, value])
              return [x + sign * d * half, y]
            })
          return {
            type: 'polygon',
            shape: { points: [...side(-1), ...side(1).reverse()] },
            style: { fill: api.visual('color'), stroke: api.visual('color') }
          }
        }
      }
    ]
  }
}
