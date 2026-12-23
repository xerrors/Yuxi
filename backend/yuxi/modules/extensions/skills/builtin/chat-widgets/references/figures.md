# 排版、截图标注与图解

## 让读者找到差异

| 标签 | 可用属性 | 选择与填写 |
| --- | --- | --- |
| `Stack`、`Row` | `gap` | Stack 纵排，Row 放一组短项。布局间距 gap 可选 sm、md、lg |
| `Grid` | `columns gap` | columns 必填，取 1 至 4 的整数。按阅读顺序排同类内容，宽度不足会换行 |
| `Box` | `gap tone` | 需要底色分组才用 tone="subtle"，默认 plain。避免层层套框 |
| `Divider` | — | 布局内的分隔线，不能单独作根 |
| `Heading`、`Badge` | — | 标题、短状态，只写文字 |
| `Text`、`Caption` | — | 正文和图注，可插入下列行内标签 |
| `Strong`、`Ins`、`Del`、`Highlight` | — | 重点、新增、删除、高亮。只包文字，不能单独作根 |
| `Button` | — | 仅用于用户明确要求的可点击追问。点击发送原文，同一块只能选一次 |

布局里放块级标签。文字交给 Text 等文字标签。下面的用户要求比较两款设备并提供两个可点击的追问。

```widget
<Stack>
  <Grid columns={2}>
    <Stack gap="sm">
      <Row><Heading>轻行版</Heading><Badge>适合出差</Badge></Row>
      <Text>重量 <Strong>1.1 kg</Strong>，内存 16 GB</Text>
      <Caption>随身负担小，内存不能扩充。</Caption>
    </Stack>
    <Stack gap="sm">
      <Row><Heading>创作版</Heading><Badge>适合剪辑</Badge></Row>
      <Text>重量 1.6 kg，内存 <Strong>32 GB</Strong></Text>
      <Caption>能处理更大的工程，出差多带半公斤。</Caption>
    </Stack>
  </Grid>
  <Divider />
  <Row>
    <Button>比较轻行版与创作版的续航</Button>
    <Button>核对创作版的外接显示器要求</Button>
  </Row>
</Stack>
```

## 图片与编号

| 标签 | 可用属性 | 选择与填写 |
| --- | --- | --- |
| `Figure` | — | 先放一个 Image、Layer 或 svg，后面可加一个 Caption。使用 Layer 时须配图注 |
| `Image` | `src path alt caption fit aspectRatio` | alt 必填，src 与 path 二选一。默认保留原比例。叠在图上的短语用 caption，长说明用 Caption。fit 可选 contain、cover，aspectRatio 为 0.5 至 3 的数字 |
| `Layer` | — | 只放在 Figure 内。先放一张 Image，再放至少一个 Pin。保留整张图，禁用 caption、aspectRatio 和 fit="cover" |
| `Pin` | `x y` | 只放在 Layer 内。x、y 必填，取 0 至 100，表示锚点距原图左侧、顶部的百分比 |

多图用 Grid，每张图和自己的说明放在同一个 Figure。示例地址须换成已确认的地址，沙盒文件用实际 path。标注须有看过的画面或可信的位置依据。按 Pin 出现顺序从 1 编号。图注逐号写出位置和含义，读者看不到编号也能找到目标。避免标号挤在一起。

```widget
<Grid columns={2}>
  <Figure>
    <Layer>
      <Image src="https://example.com/back.png" alt="设备背面的两个接口" />
      <Pin x={25} y={60} />
      <Pin x={75} y={60} />
    </Layer>
    <Caption>背面左侧的 1 是电源口，右侧的 2 是网线口。</Caption>
  </Figure>
  <Figure>
    <Image src="https://example.com/front.png" alt="设备正面及状态灯" />
    <Caption>正面的绿灯亮起表示已通电。</Caption>
  </Figure>
</Grid>
```

## 自定义图解

图解适合展示尺寸、位置、重叠、运动方向和流程。统计图用 Chart。图元按书写顺序叠放，先铺色块，再画线和文字。优先用短刻度，连线和刻度线要绕开文字。标注长度时保持比例，标出单位。Caption 补充图中看不出的信息。

| 标签 | 可用属性 | 选择与填写 |
| --- | --- | --- |
| `svg` | `viewBox aria-label` | 只放在 Figure 内。两项必填。viewBox 写成 "0 0 宽 高"，宽高为正。aria-label 用短句说明图意 |
| `g` | `fill stroke strokeWidth textAnchor` | 给一组图元设置相同的填充、描边或文字对齐方式。单个 text 可以覆盖组内的对齐方式 |
| `rect` | `x y width height rx ry fill stroke strokeWidth` | 左上角与宽高必填，圆角半径可选 |
| `circle` | `cx cy r fill stroke strokeWidth` | 圆心与半径必填 |
| `ellipse` | `cx cy rx ry fill stroke strokeWidth` | 中心与两个半径必填 |
| `line` | `x1 y1 x2 y2 fill stroke strokeWidth` | 两端坐标必填，记得指定 stroke |
| `polygon`、`polyline` | `points fill stroke strokeWidth` | points 字符串按 "x,y x,y …" 填坐标对，多边形至少三点，折线至少两点 |
| `path` | `d fill stroke strokeWidth` | d 从 M 开始，可用 M、L、H、V、C、Q、Z 及小写形式。参数必须完整 |
| `text` | `x y textAnchor fill stroke strokeWidth` | x 和 y 必填，标签内写纯文字。textAnchor 可选 start、middle、end |

图元只能放在 svg 或 g 内。fill、stroke 可选 none（无色）、primary（蓝）、secondary（蓝灰）、muted（中性灰）、tint（淡蓝底）。strokeWidth 取非负数。每块最多 512 个点或线段。不写 CSS、外部引用、变换或动画。

结构图中，同类节点用同一套底色和边框。普通节点用 `fill="none" stroke="secondary"`，重点节点用 `fill="tint" stroke="primary"`。节点文字用默认正文色。连线的 stroke 和箭头的 fill 都用 secondary。

```widget
<Figure>
  <svg viewBox="0 0 400 154" aria-label="台面总长 180 厘米，左侧水槽占 60 厘米，右侧操作区占 120 厘米">
    <rect x={20} y={36} width={360} height={66} rx={6} fill="tint" />
    <line x1={140} y1={36} x2={140} y2={102} stroke="primary" strokeWidth={2} />
    <g fill="none" stroke="muted">
      <path d="M20 28 V18 H380 V28" />
      <path d="M20 110 V120 H380 V110 M140 110 V120" />
    </g>
    <text x={200} y={14} textAnchor="middle">180 cm</text>
    <text x={80} y={74} textAnchor="middle">水槽</text>
    <text x={260} y={74} textAnchor="middle">操作区</text>
    <text x={80} y={140} textAnchor="middle">60 cm</text>
    <text x={260} y={140} textAnchor="middle">120 cm</text>
  </svg>
  <Caption>左侧三分之一留给水槽，右侧连续台面便于备菜。</Caption>
</Figure>
```
