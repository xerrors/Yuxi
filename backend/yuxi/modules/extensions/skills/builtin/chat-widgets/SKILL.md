---
name: chat-widgets
description: "需要读图比较数据、查看多项状态、展示图片或填写表单时使用。单个事实、简单差值和静态条款用文字或 Markdown 表格。"
version: "2026.12.05"
---

# 对话组件

## 决定怎样回答

- 单个事实、差值、是否够用或只缺一个条件，直接用一两句正文回答。工具返回多个字段，仍按用户所问取舍。分母或观测口径缺失时说明缺哪一项。
- 整理几条静态条款或查精确值，用 Markdown 表格即可；按原条款呈现，只在用户要求评选时给出推荐。需要在同一组件中核对多组观测与其他明细时用 Table。需要看分布、走势、层级或关系时选图。
- 一个问题选一种主要呈现。图中可展开原始数据。只有另一项明确需求无法用主图和一句解读回答时才增加图或表。标题写主题，结论只出现一次；单位、来源、比较基准放在读者需要的位置。

## 输出格式

在最后一次工具调用后的最终回复中直接面向用户作答。需要组件时，第一行顶格写三个反引号紧接小写 widget，中间放一个严格 JSON 根对象，最后一行仅写三个反引号。裸 JSON、HTML 标签（包括 <figure>）和 json 代码块均不会挂载组件。普通正文写在围栏外。

一张独立图的最小格式如下。比较类别数值和比较总体份额可共用类别与非负数值列，按问题选择 kind 和 label。

```widget
{"type":"Chart","kind":"bar","label":"类别比较","columns":["类别","数量"],"data":[["A",2],["B",3]]}
```

根可以是 Chart、Card、ListView、Image、ImageGroup 或 Form。单图直接用 Chart。独立的 Table、Timeline、Metric、Progress 放进 Card.children。

## 图表

每张 Chart 必填 kind、label、columns、data。columns 是有序列标题；每个 data 数组按同一顺序存一行，单位写进相应列标题。数值为有限 JSON 数字，绝对值至多 1e12。数据最多 60 行、12 列。只用已知单位、比较基准和原值。

| 用户要看什么 | kind | 一行数据（按列顺序） |
|---|---|---|
| 比较各类别的数值 | bar、stackedBar | `["东店",24,16]`，首列为类别文字，其余每列一个数值系列；stackedBar 将各列堆叠 |
| 随时间变化的数值 | line、area、stackedArea | `["周一",24,16]`，首列为有序时段文字，其余每列一个数值系列；area 填充面积，stackedArea 堆叠组成 |
| 各类别占总体的份额 | pie、donut | `["运行中",720]`，非负数量；前端汇总并计算占比 |
| 连续数值的关系 | scatter、bubble | 横坐标、纵坐标；bubble 第三列是非负大小 |
| 同一组对象的多项指标 | radar、parallel | `["模型 A",82,90,75]`，至少三项数值；radar 各轴共用含零的数值范围，使用同量纲评分，异量纲用 parallel |
| 两个分类维度交叉取值 | heatmap | `["周一","早班",32]`，每个位置一个观测值 |
| 样本的分位数或密度 | boxplot、violin | 箱线图 `["A",2,4,6,8,12]` 依次为最小值、Q1、中位数、Q3、最大值；小提琴图每个原始样本一行 `["A",6.2]` |
| 连续数值的分箱频数 | histogram | `[0,10,24]`，下界、上界、非负整数频数；区间升序无重叠，面积表示频数 |
| 分阶段转化或增减贡献 | funnel、waterfall | `["注册",7200]` 按实际漏斗顺序；瀑布图从零起累计，每行提交带符号增量 |
| 层级组成 | treemap、sunburst | `["检索","向量库",120]`，前几列为层级路径，末列为非负值 |
| 各去向分得多少流量 | sankey | `["入口","检索",48]`，起点、终点、非负流量；有向无环 |
| 项目时间区间 | gantt | `["联调","2026-12-03","2026-12-07"]`，开始日到结束日（不含），有效 ISO 日期 |
| 地理位置 | map | `["上海",121.47,31.23]`，地点、经度、纬度，使用已知坐标 |
| 交易日内价格范围 | candlestick | `["周一",20,23,19,24]`，日期、开盘、收盘、最低、最高 |

donut 可同时显示总量和各项份额。scatter 的前两列是连续坐标，即使数据已按横坐标排序也保留实际间距。分类柱线及面积图中，首列为共用横轴，其余列标题为系列图例。比较柱高沿用零基线；设置 yAxisMin 时包含最低观测，堆叠时还须包含零和每行负值之和。

时效数据使用已查询的结果，标明来源、时间范围与单位。缺数据时说明缺失。

## 指标、状态与布局

- 展示概览时，Metric.value 带单位。change 仅用于有比较基准的变化，trend 需要真实有序的观测值。只在已知阈值或状态时用语义色。并列指标用 Row，每项放在 flex 为 1 的 Col 中。
- 资源占用用 Progress，value 在 0 到 max 之间，max 默认 100。排名用共同的 max，按需求排序，rank 从 1 开始。
- 任务逐条展示用 ListView 和 Badge。有原因、负责人等明细才加文字。事件先后用 Timeline，各项保留原时刻；持续区间用 gantt。
- 并排看方案用 Row、Col；需逐项核对的数据用 Table，最多 12 列、60 行。比率要求分子分母口径一致，合计要求各项互斥。

## 图片

用户要看图片时直接展示：单张以 Image 为根，多张以 ImageGroup 为根。图文逐项对应时，在 Card 中用 Row、Col 把每张图与自己的说明放在一起。alt 描述画面；未经查看的图沿用用户描述。caption 放一句需要叠在图上的短语。来源链接或较长解读放在围栏外。

src 使用已确认的无凭据 HTTPS URL 或同源绝对路径；path 使用当前 Project 工作目录中工具返回的沙盒图片绝对路径。二者只选其一。生成文件位于临时目录时先保存到工作目录，再填写真实 path。前端按当前会话鉴权读取。单图默认保留原比例，多图用 5:4 缩略图，点击可看全图。

```widget
{
  "type": "ImageGroup",
  "children": [
    {
      "type": "Image",
      "path": "/home/user/workspace/<实际工作目录>/first.png",
      "alt": "第一张生成图片"
    },
    {
      "type": "Image",
      "path": "/home/user/workspace/<实际工作目录>/second.png",
      "alt": "第二张生成图片",
      "caption": "另一个方案"
    }
  ]
}
```

## 表单和动作

一个简短追问用正文。需要用户填写多个条件或明确要求可提交的填写区时用 Form。只收集缺少的字段，label 始终可见，仅必要字段标 required。按阅读顺序连续放字段，提交按钮在末尾；使用外层 Card 时选 full。提交把标签、填写值与 payload.text 发到当前对话。payload.text 只写用户要求的下一步，仅收集时写“以下是我的选择”。独立 Button.onClickAction 和 Form.onSubmitAction 都只接受 {"type":"send_message","payload":{"text":"…"}}。表单内的按钮用 submit:true。点击只发送当前对话的用户消息，业务操作由后续回合处理；提交失败可继续修改，输入框草稿与附件独立保留。

```widget
{"type":"Form","onSubmitAction":{"type":"send_message","payload":{"text":"以下是我的回答"}},"children":[
  {"type":"Input","name":"answer","label":"回答","required":true},
  {"type":"Button","label":"提交回答","submit":true}
]}
```

## 字段速查

只使用下表中的组件与属性。字段名区分大小写，字符串及键使用双引号。每个围栏最多 24000 字符、100 个节点、8 层；单个文本最多 4000 字符。

| 组件 | 属性与用途 |
|---|---|
| Card | `children`；可选 `size`：sm、md（默认）、lg、full；`padding`。独立 md 最大 440px，嵌套 md 随父容器铺满；表单布局属于最近的 Card，可通过 Row/Col 包含 Form；该 Card 的 md 使用所在容器宽度 |
| Form | `children`、`onSubmitAction`；可选 `gap`、`padding`、`align`、`justify`、`flex`；不能嵌套 Form |
| Input、Textarea | `name`、`label`；可选 `placeholder`、`defaultValue`、`required`、`disabled`；Textarea 可选 `rows`：2–8 |
| RadioGroup | `name`、`label`、`options`（1–20 个 `{label,value}`，value 互不重复）；可选 `defaultValue`、`required`、`disabled` |
| DatePicker | `name`、`label`；可选 `defaultValue`、`min`、`max`（均为 YYYY-MM-DD）、`required`、`disabled` |
| Button | `label`；表单内 `submit:true`，独立使用 `onClickAction`；可选 `style`：primary、secondary，`variant`：solid、soft、outline、ghost，`size`：sm、md、lg，`pill`、`block`、`disabled`、`iconStart`、`iconEnd`（名称同 Icon） |
| Row、Col | `children`；可选 `gap`、`padding`、`align`、`justify`、`flex`；Row 在窄屏换行 |
| ListView | `children`，只放 ListViewItem；嵌套时随父容器铺满并省去重复外框 |
| ListViewItem | `children`；可选 `gap`、`align`、`onClickAction`；有动作时整行可点击，内部只能放非交互组件 |
| Title、Text、Caption | `value`；可选 `size`、`weight`、`textAlign`、`color` |
| Badge | `label`；可选 `color`：secondary、success、warning、danger、info；`variant`：solid、soft（默认）、outline；`size`：sm、md、lg；`pill` |
| Metric | label、value；可选 change、color、trend（2–60 个数值） |
| Progress | label、value；可选 max、unit、rank、color |
| Table | label、columns、data |
| Timeline | items，每项 label；可选 time、detail，最多 60 项 |
| Chart | kind、label、columns、data；height 可选（180–400）。分类柱线及面积图可设 yAxisMin、showLegend |
| Image | `src`（HTTPS/同源 URL）或 `path`（沙盒虚拟绝对路径），二选一；`alt`（非空图片说明）；可选 `caption`（左下角短语）、`fit`：cover、contain；`aspectRatio`：0.5–3 的数字 |
| ImageGroup | `children`，至少一个 Image；统一 5:4 缩略图横向滑动，不显示滚动条或数量角标；支持作为根节点 |
| Icon | `name`：book-open、document、lightbulb、info、check、plus、search、chevron-right；可选 `size`：xs、sm、md、lg、xl；`color` |
| Divider、Spacer | 只有 `type`；分割线、弹性空白 |

`gap`、`padding` 为 0–8 整数，每单位 4px。`align` 为 start、center、end、baseline、stretch；`justify` 为 start、center、end、between、around、evenly。`flex: 0` 按内容占宽且不扩展，`flex: "auto"` 按内容参与伸缩，正整数按权重分配剩余空间并保留列的换行基准。图文并列可给图片列 `flex: 1`、说明列 `flex: 2`。不要使用像素字符串、任意颜色或 CSS 对象。

需要让标题占满一行剩余空间时，把 Title 放在 `{"type":"Col","flex":1,"children":[...]}` 中；文字组件保留文本属性，布局属性由外层 Row/Col 承载。

文本 `size`：Title 支持 xs、sm、md、lg、xl、2xl；Text 支持 xs、sm、md、lg、xl；Caption 支持 sm、md、lg。`weight` 为 normal、medium、semibold、bold；`textAlign` 为 start、center、end。文本和 Icon 的 `color` 为 primary、secondary、tertiary、success、warning、danger、info；省略时沿用默认文本层次。pill 为布尔值。

输入组件放在 Form 内，name 使用字母开头的字母、数字或下划线，最多 40 字符，同一 Form 内不重复；保留字 constructor、prototype、__proto__ 不可用。Form 至少包含一个输入字段和一个 submit:true 的 Button。required、disabled、submit、pill、block 使用布尔值。文本输入最多 4000 字符。日期范围与默认值要彼此一致。

ListViewItem 保留已有 `{"type":"compose","text":"草稿内容"}` 动作，只追加输入框草稿，由用户自行发送；有动作的整行列表项内部只放非交互内容。它与 Form/Button 的直接发送不同，不用列表项代替表单提交。
