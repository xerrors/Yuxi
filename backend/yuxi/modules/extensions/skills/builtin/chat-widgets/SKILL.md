---
name: chat-widgets
description: "用户要看条款修订、结构图解、尺寸关系、图片与截图标注、方案对比、进度或数据图表时使用。简单事实用正文，短对照用 Markdown 表格。"
version: "2026.12.22.6"
---

# 对话组件

## 读者要看什么

- 查一个事实、差值或是否达标，用一两句正文。查几项精确值，用 Markdown 表格。
- 找改动，保留原句和例外，用 Del 标旧字，Ins 标新字。看两种方案的取舍，用 Grid 对齐相同项目。
- 看形状、方位、结构或先后关系，用图解。看操作位置，用已查看的截图加编号。只有图片路径或识别出的文字，无法确认位置时，只展示原图和已知说明。
- 看多少、占比、分布或走势，用 Chart。用户还要逐项核对原值时才附表。

用户只要图表或对照时，图文块本身就是回答。用户还问了具体问题时，用一两句正文回答。图中已有的信息只写一次。不补写用户没问的趋势、排名或建议。用户要求合计或比较时，核对原始数据，判断反超须检查相邻两期的领先方。标明单位、时段和比较基准。需要引用的事实和来源放在正文。缺数据就说明缺项。查询时效信息须使用工具查到的结果。

## 先选标签

- 做并排对比，用 Grid 包两列，每列一个 Box。标题用 Heading，正文用 Text，加粗用 Strong。多项内容纵排用 Stack。
- 展示单个数值用 Metric，进度用 Progress，数据图用 Chart。折线图的 kind 是 line，柱形图是 bar。Chart 只接收行列数据，不能用它代替 Metric。
- 画结构、时段重叠、位置或尺寸示意，用 Figure 包一幅 svg 和一个 Caption。给已有图片标号，用 Figure 包 Layer 和 Caption，Layer 中先放原图 Image，再放 Pin。图解和标注由前端绘制，无需执行命令、改图或生成文件。
- 画图解或加标号前，用 `read_file` 读取 `/home/user/skills/chat-widgets/references/figures.md`，核对图元、坐标和组合。其他图表、进度和时间线见 `/home/user/skills/chat-widgets/references/data.md`。只用说明列出的属性。

## 输出

最后一次工具调用后的最终回复可以穿插多个图文块。每块顶格写三个反引号紧接小写 widget，下一行开始写一个静态 JSX 根元素，末行只写三个反引号。正文、公式、代码留在块外。禁用 HTML、脚本、Markdown 语法和 JSON 根对象。闭合根标签后不能再跟其他标签。

```widget
<Text>每批最多处理 <Del>20 件</Del> <Ins>32 件</Ins>。急件仍须复核。</Text>
```

多项内容共用一个根标签。下面的例子分别展示方案对比和数据概览，按任务选用。示例中的数字和文案换成用户的资料。

```widget
<Grid columns={2}>
  <Box tone="subtle">
    <Heading>基础版</Heading>
    <Text>可用空间 <Strong>10 GB</Strong>，仅限个人使用。</Text>
  </Box>
  <Box tone="subtle">
    <Heading>协作版</Heading>
    <Text>可用空间 <Strong>50 GB</Strong>，支持多人编辑。</Text>
  </Box>
</Grid>
```

```widget
<Stack>
  <Grid columns={2}>
    <Metric label="合计处理" value={52} unit="件" />
    <Metric label="两组相差" value={12} unit="件" />
  </Grid>
  <Chart kind="bar" label="各组处理量"
    columns={["组别","数量（件）"]}
    data={[["甲组",20],["乙组",32]]} />
</Stack>
```

- 标签区分大小写。属性里的字符串用引号，数字、布尔值和数组用花括号包住 JSON 字面量，数组里的字符串用双引号。标签内写文字，特殊字符用实体，如 `&lt;`、`&amp;`。不用变量、函数、对象、事件、样式或注释。
- 组件随正文铺开，不加外框。Stack 纵排，Row 放短项，Grid 用 columns 指定 1 至 4 列。图片、数据图、文字和按钮都能单独展示。每块最多 24,000 个字符、100 个元素、8 层、8 张图，单段文字最多 4,000 个字符。
- 单图用 Image，多图用 Grid。path 填工具返回的当前项目工作目录内沙盒绝对路径。临时文件先保存到工作目录。已有无凭据 HTTPS 地址或同源绝对路径可用 src。二者只选一个。alt 描述图片，未查看的图片只写已知内容。用户另需下载文件时才调用 `present_artifacts`。

```widget
<Image path="/home/user/workspace/example/diagram.png" alt="设备接线图" />
```

示例路径须换成实际路径。缺少必要条件时，用正文或已启用的提问工具询问。

仅当用户明确要求可点击的追问时才用 `<Button>比较两版的费用</Button>`，点击发送原文，不能用于审批或执行操作。
