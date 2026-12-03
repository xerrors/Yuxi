// 在本工作区的 Vite 页面运行 playwright-cli run-code --filename=frontend/test/browser/widgetDataViews.js
async (page) => {
  const errors = []
  const capture = error => errors.push(String(error))
  page.on('pageerror', capture)
  const viewport = page.viewportSize()
  const previous = await page.evaluate(() => localStorage.getItem('theme'))
  try {
    await page.evaluate(async () => {
      const source = await (await fetch('/src/shared/model/theme.js')).text()
      const dependency = name => source.match(new RegExp(`from "([^"]*/${name}\\.js[^"]*)"`))[1]
      const { createApp, h, ref } = await import(dependency('vue'))
      const { createPinia } = await import(dependency('pinia'))
      const { default: MarkdownPreview } = await import('/src/modules/workspace/ui/MarkdownPreview.vue')
      const { useThemeStore } = await import('/src/shared/model/theme.js')
      const card = (title, ...nodes) => ({ type:'Card', size:'full', children:[{type:'Title',value:title}, ...nodes] })
      const col = (...children) => ({type:'Col',flex:1,children})
      const metric = (label,value,change,trend) => ({type:'Metric',label,value,change,color:'success',trend})
      const progress = (label,value,color,rank) => ({type:'Progress',label,value,unit:'%',color,rank})
      const parts = [['已完成',1080],['运行中',720],['等待',360],['失败',240]]
      const rows = (kind,label,columns,data) => card(label,{type:'Chart',kind,label,columns,data})
      const scores = [['模型 A',82,90,75],['模型 B',92,84,87]]
      const tree = [['检索','向量库',48],['检索','索引',20],['生成','文本',32]]
      const cards = [
        card('运行概览',{type:'Row',children:[col(metric('累计请求量','128,456','+12.8% 较上月',[83,91,88,104,116,112,128])),col(metric('平均响应时间','1.24 s','−18.6% 较上月'))]}),
        card('资源占用',progress('CPU',42,'secondary'),progress('Memory',68,'secondary'),progress('GPU',86,'warning')),
        card('模型任务成功率',progress('Model A',100,'info',1),progress('Model B',91.2,'secondary',2),progress('Model C',9,'secondary',10)),
        rows('donut','任务状态分布',['状态','任务数'],parts),
        card('任务执行轨迹',{type:'Timeline',items:[{label:'接收用户任务',time:'10:00:00',detail:'初始化上下文'},{label:'生成执行计划',time:'10:00:02',detail:'识别 3 个子任务'},{label:'完成结果验证',time:'10:00:21'}]}),
        card('方案比较',
          {type:'Table',label:'两次观测对比',columns:['项目','上一次','本次'],data:[['导入条数',1260,1284],['失败条数',17,9]]},
          {type:'Table',label:'图形能力',columns:['项目','分数'],data:Array.from({length:40},(_,i)=>['项目 '+(i+1),i+1])}),
        rows('pie','工具调用占比',['工具','调用'],[['Bash',35],['Browser',28],['文件',22],['MCP',10],['其他',5]]),
        { type: 'Card', size: 'full', children: [
          { type: 'Chart', kind: 'scatter', label: '成本与准确率', columns: ['成本', '准确率'],
            data: [[.12, 72], [.38, 85], [.52, 89], [.93, 96]] }
        ] },
        rows('bubble','调用规模',['成本','得分','调用量'],[[.2,82,10],[.4,90,40]]),
        rows('radar','模型能力',['模型','推理','速度','知识'],scores),
        rows('parallel','指标分布',['模型','推理','速度','知识'],scores),
        rows('heatmap','任务成功率',['模型','任务','得分'],[['A','摘要',82],['A','检索',93],['B','摘要',87],['B','检索',96]]),
        rows('boxplot','响应时间五数概括',['方案','最小','Q1','中位数','Q3','最大'],[['A',1,2,3,4,6],['B',2,3,4,5,8]]),
        rows('violin','样本密度',['方案','延迟'],[['A',1],['A',2],['A',3],['A',9],['B',4],['B',7],['B',8]]),
        rows('histogram','不同延迟区间的频数',['下界','上界','频数'],[[0,2,4],[2,4,7],[4,7,3]]),
        rows('funnel','用户转化',['阶段','人数'],[['访问',10000],['注册',7200],['使用',4800],['付费',1200]]),
        rows('waterfall','净额变化',['阶段','增量'],[['初始',100],['新增',30],['流失',-20]]),
        rows('treemap','Token 消耗',['阶段','操作','数量'],tree),
        rows('sunburst','分层占比',['阶段','操作','数量'],tree),
        rows('sankey','请求去向',['入口','去向','数量'],[['接入','检索',48],['接入','生成',52],['检索','完成',48]]),
        rows('gantt','项目计划',['任务','开始','结束'],[['设计','2026-12-01','2026-12-03'],['联调','2026-12-02','2026-12-05']]),
        rows('candlestick','开收盘价格',['交易日','开','收','低','高'],[['周一',20,23,19,24],['周二',23,21,20,25]]),
        rows('map','城市位置',['城市','经度','纬度'],[['上海',121.47,31.23],['伦敦',-.13,51.51],['纽约',-74,40.7]]),
        ...['bar','line','area','stackedBar','stackedArea'].map(kind => rows(kind,kind,['日期','A','B'],[['周一',3,2],['周二',4,3]]))
      ]
      cards.push(
        rows('donut','精确合计',['类别','任务数'],[['A',12345677],['B',1]]),
        rows('sankey','零流量',['起','止','流量'],[['A','B',0]]),
        rows('scatter','空样本',['成本','分数'],[]),
        rows('gantt','无效区间',['任务','开始','结束'],[['A','2026-12-03','2026-12-01']]),
        card('任务状态',{type:'ListView',children:[['仓库分析','已完成','success'],['数据库迁移','失败','danger']].map(([label,status,color])=>({type:'ListViewItem', children:[{type:'Row',justify:'between',children:[{type:'Text',value:label},{type:'Badge',label:status,color}]}]}))})
      )
      const school = {type:'Chart',kind:'bar',label:'各学段时长（年）',columns:['学段','年数'],data:[['小学',6],['初中',3],['高中',3],['大学本科',4]]}
      cards.push(school,{...school,kind:'donut',label:'学段占比'})
      cards.push({
        type: 'Chart', kind: 'funnel', label: '最矮漏斗的 60 个阶段', height: 180,
        columns: ['阶段', '数量'],
        data: Array.from({length: 60}, (_, i) => [`阶段 ${i + 1}`, 60 - i])
      })
      cards.push({
        type: 'Chart', kind: 'sankey', label: '密集请求流向', height: 180,
        columns: ['入口', '去向', '数量'],
        data: Array.from({length: 22}, (_, i) => ['入口', `去向 ${i + 1}`, i + 1])
      })
      const host = document.createElement('div')
      host.style.cssText='position:fixed;inset:0;z-index:10000;overflow:auto;background:var(--color-bg-container);padding:16px'
      host.id='widget-data-probe'
      document.body.append(host)
      const width = ref(760)
      const app = createApp({ render:() => h('main',{style:{width:width.value+'px',maxWidth:'100%',margin:'0 auto'}},
        cards.map((c,i) => h('section',{'data-case':i},[h(MarkdownPreview,{widgets:true,content:'```widget\n'+JSON.stringify(c)+'\n```'})]))) })
      const pinia=createPinia()
      app.use(pinia)
      app.mount(host)
      window.widgetDataProbe={host,app,width,theme:useThemeStore(pinia)}
    })
    const root=page.locator('#widget-data-probe')
    const figures=root.locator('figure')
    await root.locator('[data-case="27"] .widget-chart-canvas svg path').first().waitFor({state:'attached'})
    if (await figures.count() !== 30) throw new Error('未渲染全部图表')
    await root.getByText('12,345,678',{exact:true}).waitFor()
    await root.getByText('所有权重均为 0', {exact:false}).waitFor()
    await root.getByText('暂无图表数据',{exact:true}).waitFor()
    await root.getByRole('alert').filter({hasText:'结束日期必须晚于开始日期'}).waitFor()
    await root.locator('.widget-badge').filter({hasText:'失败'}).waitFor()
    const funnel = root.getByRole('figure', { name: '最矮漏斗的 60 个阶段', exact: true })
    await funnel.locator('svg path').first().waitFor({ state: 'attached' })
    const stages = await funnel.locator('svg path').evaluateAll(paths => paths
      .filter(path => path.getAttribute('fill') !== 'none')
      .map(path => { const { y, height } = path.getBBox(); return { y, height } }))
    if (stages.length !== 60 || stages.some(stage => stage.height < 2 || stage.y + stage.height > 180))
      throw new Error('最矮漏斗应在画布内画出全部阶段')
    const flows = root.getByRole('figure', { name: '密集请求流向', exact: true })
    await flows.locator('svg path').first().waitFor({ state: 'attached' })
    const linkWidths = await flows.locator('svg path[d*="C"]').evaluateAll(paths => paths
      .map(path => {
        // 右侧曲线终点与紧接的直线终点之间是连线厚度。
        const coords = path.getAttribute('d').match(/-?[\d.]+/g).map(Number)
        return Math.abs(coords[7] - coords[9])
      })
      .sort((a, b) => a - b))
    if (linkWidths.length !== 22 || Math.abs(linkWidths[21] / linkWidths[10] - 2) > 0.02)
      throw new Error('桑基连线宽度须反映实际流量：' + linkWidths)
    const school = root.getByRole('figure',{name:'各学段时长（年）',exact:true})
    await school.locator('svg path').first().waitFor({state:'attached'})
    const heights = await school.locator('svg path').evaluateAll(paths =>
      paths.filter(p => p.getAttribute('fill') !== 'none' && p.getBBox().height > 0).map(p => p.getBBox().height))
    if (heights.length!==4 || [6,3,3,4].some((v,i)=>Math.abs(heights[i]-heights[0]*v/6)>1))
      throw new Error('学段柱高与 6、3、3、4 不一致：'+heights)
    await root.getByRole('figure',{name:'学段占比'}).getByText('37.5%',{exact:true}).waitFor()
    await school.locator('summary').click()
    const schoolRows=await school.locator('tbody tr').allTextContents()
    if (schoolRows.join('|')!=='小学6|初中3|高中3|大学本科4') throw new Error('展开数据与学段观测不一致')
    await school.screenshot({path:'/tmp/yuxi-widget-school-years.png'})
    await school.locator('summary').click()
    const scatter = root.getByRole('figure', { name: '成本与准确率', exact: true })
    await scatter.locator('figcaption').getByText('成本与准确率', { exact: true }).waitFor()
    const pointCenters = await scatter.locator('svg path').evaluateAll(paths => paths
      .filter(path => path.getAttribute('fill') !== 'none')
      .map(path => path.getBoundingClientRect())
      .filter(rect => rect.width > 0 && Math.abs(rect.width - rect.height) < 0.01)
      .map(rect => rect.x + rect.width / 2)
      .sort((a, b) => a - b))
    const [firstPoint, , , lastPoint] = pointCenters
    const relativePositions = [0, 0.26 / 0.81, 0.4 / 0.81, 1]
    if (pointCenters.length !== 4 || relativePositions.some((ratio, i) =>
      Math.abs(pointCenters[i] - (firstPoint + ratio * (lastPoint - firstPoint))) > 1
    )) throw new Error('散点横坐标须保留原始间距：' + pointCenters)
    const stacked = root.getByRole('figure',{name:'stackedBar',exact:true})
    if (await stacked.locator('figcaption').count()) throw new Error('卡片已有同名标题')
    const segments = await stacked.locator('svg path').evaluateAll(paths => paths
      .filter(p => p.getAttribute('fill') !== 'none' && p.getBBox().height > 0)
      .map(p => { const {x,y,height} = p.getBBox(); return {x,y,height} }))
    const piles = new Map()
    for (const s of segments) {
      if (!piles.has(s.x)) piles.set(s.x,[])
      piles.get(s.x).push(s)
    }
    if (piles.size !== 2 || [...piles.values()].some(parts => {
      parts.sort((a,b) => a.y-b.y)
      return parts.length !== 2 || Math.abs(parts[0].y+parts[0].height-parts[1].y)>1
    })) throw new Error('堆叠柱的两组数值应分别首尾相接')
    const firstSeries = stacked.getByRole('button',{name:'A',exact:true})
    await firstSeries.click()
    const otherSeries = stacked.getByRole('button',{name:'B',exact:true})
    if (await firstSeries.getAttribute('aria-pressed')!=='false' ||
        await otherSeries.getAttribute('aria-pressed')!=='true') throw new Error('图例须独立切换系列')
    await stacked.locator('summary').click()
    const sourceRows = await stacked.locator('tbody tr').allTextContents()
    if(sourceRows.join('|')!=='周一32|周二43') throw new Error('隐藏系列改变了原始数据')
    await stacked.locator('summary').click()
    await firstSeries.click()
    const gantt = root.locator('figure[aria-label="项目计划"] svg')
    const spans = await gantt.locator('path').evaluateAll(paths => paths.filter(p=>p.getAttribute('fill')!=='none' && p.getBBox().height>0).map(p=>{const b=p.getBBox();return [b.x,b.y,b.width,b.height]}))
    if(spans.length !== 2 || spans[0][1]+spans[0][3] >= spans[1][1] || Math.abs(spans[1][2]/spans[0][2]-1.5)>.01 || Math.abs((spans[1][0]-spans[0][0])/spans[0][2]-.5)>.01) throw new Error('甘特图时长或泳道错误')

    for (const [theme,width,screen] of [['light',800,1440],['dark',800,1440],['light',768,1280],['dark',768,1280],['light',640,1024],['dark',640,1024]]) {
      await page.setViewportSize({width:screen,height:1200})
      await page.evaluate(([mode,w]) => { window.widgetDataProbe.width.value=w; window.widgetDataProbe.theme.setTheme(mode) },[theme,width])
      await page.waitForFunction(w => document.querySelector('#widget-data-probe main').clientWidth === w,width)
      const issues=await root.evaluate(el => [...el.querySelectorAll('figure:has(.widget-chart-canvas)')].flatMap(fig => {
        const svg=fig.querySelector('.widget-chart-canvas svg')
        return !svg?.querySelector('path') || /NaN|Infinity/.test(svg.innerHTML) || fig.scrollWidth > fig.clientWidth+1 ? [fig.getAttribute('aria-label')] : []
      }))
      if(issues.length) throw new Error('图形或宽度异常：'+issues.join('、'))
      const layout = await root.evaluate(el => {
        const bars = [...el.querySelectorAll('.ranked progress')].map(n => n.getBoundingClientRect())
        const canvas = el.querySelector('figure[aria-label="bar"] svg')
        const bottom = canvas.getBoundingClientRect().bottom
        const xLabels = [...canvas.querySelectorAll('text')].filter(n => ['周一','周二'].includes(n.textContent))
        return {
          aligned: bars.every(bar => Math.abs(bar.left-bars[0].left)<1 && Math.abs(bar.width-bars[0].width)<1),
          ticksVisible: xLabels.length===2 && xLabels.every(n => n.getBoundingClientRect().bottom<=bottom+1),
          timelineIndent: getComputedStyle(el.querySelector('.widget-timeline')).paddingLeft
        }
      })
      if (!layout.aligned || !layout.ticksVisible || layout.timelineIndent!=='0px')
        throw new Error(`桌面对齐或刻度裁切：${JSON.stringify(layout)}`)
      for (const name of ['两次观测对比','图形能力']) {
        const table = root.getByRole('table',{name,exact:true})
        const aboveHeader = await table.evaluate(el => {
          const caption = el.caption.getBoundingClientRect()
          return caption.height > 0 && caption.bottom <= el.tHead.getBoundingClientRect().top + 1
        })
        if (!aboveHeader) throw new Error(`表名应出现在列标题之前：${name}`)
      }
      const donut=root.locator('figure[aria-label="任务状态分布"]')
      if(await donut.locator('.donut-total strong').textContent() !== '2,400' || !(await donut.locator('.parts-legend').innerText()).includes('45%')) throw new Error('环形图数量/比例错误')
      await donut.locator('summary').click()
      await donut.getByRole('cell',{name:'1080',exact:true}).waitFor()
      await donut.locator('summary').click()
      const meters=await root.locator('progress').evaluateAll(nodes => nodes.map(n=>n.position))
      if(meters.length !== 6 || meters[2] !== .86) throw new Error('资源占比错误')
      if(await root.locator('.event-index').count() !== 3 || await root.locator('.metric-trend polyline').count() !== 1) throw new Error('时间线或趋势线缺失')
      await root.locator('[data-case="22"] svg').getByText('上海',{exact:true}).waitFor({state:'attached'})
      const sample=root.locator('main')
      await sample.evaluate(el => [...el.children].slice(4).forEach(node=>node.hidden=true))
      await root.evaluate(el=>el.scrollTop=0)
      if (width===800) await sample.screenshot({path:`/tmp/yuxi-widget-data-${theme}.png`})
      await sample.evaluate(el => [...el.children].forEach(node=>node.hidden=false))
    }
    await page.setViewportSize({width:1440,height:1400})
    await page.evaluate(()=>{const p=window.widgetDataProbe;p.theme.setTheme('light');p.width.value=1120})
    const gallery = root.locator('main')
    await gallery.evaluate(el => {
      el.style.display='grid';el.style.gridTemplateColumns='repeat(2,minmax(0,1fr))';el.style.columnGap='16px'
      const shown=['模型能力','任务成功率','请求去向','Token 消耗','项目计划','城市位置']
      for(const section of el.children) section.hidden=!shown.includes(section.querySelector('h3')?.textContent)
      el.parentElement.scrollTop=0
    })
    await page.waitForFunction(()=>document.querySelector('#widget-data-probe [data-case="22"] svg').clientWidth<600)
    await gallery.screenshot({path:'/tmp/yuxi-widget-charts-light.png'})
    if(errors.length) throw new Error(errors.join('\n'))
    return {charts:25,themes:2,meters:6}
  } finally {
    await page.evaluate(saved => {
      const p=window.widgetDataProbe
      if(!p) return
      p.theme.setTheme(saved || 'light')
      p.app.unmount()
      p.host.remove()
      delete window.widgetDataProbe
      if(saved===null) localStorage.removeItem('theme')
    },previous)
    if(viewport) await page.setViewportSize(viewport)
    page.off('pageerror', capture)
  }
}
