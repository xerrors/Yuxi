# 指标与数据图表

## 数据组件

| 标签 | 可用属性 | 选择与填写 |
| --- | --- | --- |
| `Metric` | `label value unit change color trend` | label 和 value 必填。数值配 unit。已知比较基准才写 change，trend 按时间给出 2 至 60 个真实数值 |
| `Progress` | `label value max unit color rank` | label 和 value 必填。max 为正数，默认 100。value 在 0 到 max 之间。排名使用相同上限，rank 从 1 开始 |
| `Table` | `label columns data` | 三项必填。多组观测需要和明细对读时使用，单元格用文字或数字 |
| `Chart` | `kind label columns data height showLegend yAxisMin` | 前四项必填。默认高度适合多数图，height 可选 180 至 400 的整数 |
| `Timeline` | — | 按先后顺序放 Event，保留原时刻 |
| `Event` | `time label` | 只放在 Timeline 内。两项必填，标签内可加一句说明 |

并列指标用 Grid。进度条表示完成量，比较绝对值用共用零点的柱形图。只有明确的状态或阈值才给指标变化和进度加语义色，如 success、warning、danger、info。

```widget
<Grid columns={2}>
  <Box tone="subtle">
    <Metric label="复核人员" value={3} unit="人" />
    <Progress label="已核对" value={6} max={8} unit="份" />
    <Caption>共 8 份，还缺 <Highlight>两份设备说明书</Highlight>。</Caption>
  </Box>
  <Timeline>
    <Event time="周一" label="收齐清单" />
    <Event time="周三" label="提交复核">附上说明书和检测报告。</Event>
  </Timeline>
</Grid>
```

## 图形与列顺序

columns 给出 1 至 12 个列标题，单位写进标题。data 每行与列一一对应，最多 60 行。数字须有限，绝对值不超过 10¹²。不把缺失观测填成零。异量纲的量分开比较。阈值用正文或图注说明，不当成观测系列。表中示例只说明列顺序，数据和单位须换成实际值。

| 用户想看什么 | kind | 一行数据与含义 |
| --- | --- | --- |
| 数量差距 | bar、stackedBar | `["东店",24,16]`，首列为类别文字，其余每列一个数值系列。stackedBar 堆叠各系列 |
| 时间走势 | line、area、stackedArea | `["周一",24,16]`，首列为有序时段文字。area 填充面积，stackedArea 堆叠组成 |
| 总体份额 | pie、donut | `["运行中",720]`，类别互斥，数值非负。前端计算占比，donut 还显示总量 |
| 连续量的关系 | scatter | `[2.4,73]`，先横坐标再纵坐标 |
| 比较三项连续量 | bubble | `[2.4,73,12]`，横坐标、纵坐标、非负大小 |
| 多项指标 | radar、parallel | `["甲",82,90,75]`，对象和至少三项数值。radar 用同量纲评分，parallel 可用多种量纲 |
| 两类条件交叉 | heatmap | `["周一","早班",32]`，每组条件只出现一次 |
| 分位数 | boxplot | `["甲",2,4,6,8,12]`，最小值、Q1、中位数、Q3、最大值，依次不减 |
| 样本密度 | violin | `["甲",6.2]`，每个原始样本一行 |
| 区间频数 | histogram | `[0,10,24]`，下界、上界、非负整数频数。区间升序无重叠，面积表示频数 |
| 转化或增减贡献 | funnel、waterfall | `["注册",7200]`，漏斗按实际阶段给非负数，瀑布从零开始累计带符号增量 |
| 层级组成 | treemap、sunburst | `["检索","向量库",120]`，前几列为层级路径，末列为非负值 |
| 流量去向 | sankey | `["入口","检索",48]`，起点、终点、非负流量，不能形成环路 |
| 项目排期 | gantt | `["联调","2026-12-03","2026-12-07"]`，含开始日，不含结束日，结束日晚于开始日 |
| 地理位置 | map | `["上海",121.47,31.23]`，地点、经度、纬度。使用已知坐标 |
| 交易日价格 | candlestick | `["周一",20,23,19,24]`，日期、开盘、收盘、最低、最高 |

分类柱线和面积图的图例取自数值列标题。只有这几类图可用 showLegend={false} 隐藏图例，或设置 yAxisMin。下限须覆盖最低观测，柱图包含零，堆叠图还须包含零和每行负数之和。连续数值的横坐标即使有序，也要用散点保留真实间距。

```widget
<Chart kind="heatmap" label="各班次的待检数量"
  columns={["站点","班次","待检量（件）"]}
  data={[["一号站","早班",12],["一号站","晚班",4],["二号站","早班",3],["二号站","晚班",16]]} />
```

若读者还需要核对异常件的处理方式，可补一份明细。

```widget
<Table label="异常件处置清单"
  columns={["站点","异常","待办"]}
  data={[["一号站","标签缺失","补打标签"],["二号站","外箱破损","拍照复核"]]} />
```
