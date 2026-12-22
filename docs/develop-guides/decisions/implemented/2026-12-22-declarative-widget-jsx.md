# 对话组件的声明式 JSX 与视觉表达

## 简介

用户问“知识库的两个片段重叠在哪里”，看一张对齐的分段图就能找到答案。用户问“新旧条款改了哪几个字”，需要的是原句里的增删标记。每道题都做一张专用卡片，模型只能选现成版式，开发者还得逐一维护。

模型用标签组合文字、图片、数据和图形，前端负责排版和绘制。正文边生成边显示，每个图文块写完就展示。用户点按钮可以发送一句追问。旧版组件只保留消息原文，旧表单不再收集输入。

首版先解决 PC 宽屏下的阅读问题。布局跟随会话的正文宽度，四项指标可以并排，图解与图注放在一起。按钮上写什么，点击就发送什么。组件不收集输入，也没有局部计算、跨组件联动或逐个标签的流式绘制。

## 从用户的问题选表达方式

本方案尚未上线。现行用法见[对话组件 Skill](../../../agents/skills-management.md#对话组件-skill)。下文使用虚构数据。模型输出包含示例中的两行反引号。示意图展示预期效果。

### 同一份资料，三种问法

假设旧版单批上限为 20 件，新版为 32 件，急件仍须复核。

| 用户的问题 | 首选回答 | 检查重点 |
| --- | --- | --- |
| 新版一批能处理几件？ | 正文一句“每批最多 32 件。” | 无多余卡片和按钮 |
| 条款里哪些字改了？ | 保留前后文，在原句中标出替换内容 | 旧值、新值和没变的例外都可辨认 |
| 两版上限差多少？请画出来 | 正文给差值，图中两根柱共用零点和刻度 | 柱顶标出 20 和 32，柱高比为 5∶8 |

修订例中，前端给删除和新增内容提供文字语义。颜色只起辅助作用。下面的用户还明确要求提供一个可点击的追问。

````markdown
```widget
<Stack>
  <Text>每批最多处理 <Del>20 件</Del> <Ins>32 件</Ins>。急件仍须复核。</Text>
  <Button>列出急件复核条件</Button>
</Stack>
```
````

比较例中，柱形图足以说明差距。两条进度条各用自身上限会同时满格，掩盖真实差异。

````markdown
```widget
<Chart kind="bar" label="单批处理上限"
  columns={["版本","数量（件）"]}
  data={[["旧版",20],["新版",32]]} />
```
````

### 自由图解如何解释分段

用户问“12 个字符，片段长度 8，重叠 4，为什么两段加起来有 16 个字符？”正文可以回答“第 5 到第 8 个字符被计入两次，原文仍是 12 个字符”。图中每个字符占 20 个坐标单位，两段各宽 160，第二段右移 80。前端只画给定图形。

![两个片段在同一刻度上对齐。第一段覆盖第 1 到 8 个字符，第二段覆盖第 5 到 12 个字符，中间 4 个字符重叠。](../assets/widget-chunk-overlap.svg)

````markdown
```widget
<Figure>
  <svg viewBox="0 0 320 130" aria-label="两个片段都包含第 5 到第 8 个字符">
    <rect x={144} y={8} width={80} height={110} fill="tint" />
    <text x={184} y={26} textAnchor="middle">重叠 4 字</text>
    <text x={8} y={52}>片段一</text>
    <rect x={64} y={38} width={160} height={18} rx={4} fill="primary" />
    <text x={8} y={84}>片段二</text>
    <rect x={144} y={70} width={160} height={18} rx={4} fill="secondary" />
    <path d="M64 98 H304 M144 94 V102 M224 94 V102" stroke="muted" fill="none" />
    <text x={64} y={116}>1–4</text>
    <text x={184} y={116} textAnchor="middle">5–8</text>
    <text x={304} y={116} textAnchor="end">9–12</text>
  </svg>
  <Caption>两条色带各代表 8 个字符。底色标出重复的部分。</Caption>
</Figure>
```
````

这类图解可复用到时间区间、尺寸线、几何关系和流程说明。统计比较交给 Chart，已有静态 SVG、公式或 Markdown 表格足以回答时，沿用原入口。无需为“知识库分段”增加组件。

### 图片、标注和说明怎样配对

假设工具返回两张已查看的设备图。左图需要指出接口，右图只需解释方向。每个 Figure 包含自己的图片和图注。双列收成单列，顺序保持“图 A、注 A、图 B、注 B”。示例地址是占位符，不发起真实读取。

````markdown
```widget
<Grid columns={2}>
  <Figure>
    <Layer>
      <Image src="https://example.com/back.png" alt="设备背面的接口排布" />
      <Pin x={25} y={60} />
      <Pin x={75} y={60} />
    </Layer>
    <Caption>背面左侧的 1 是电源口，右侧的 2 是网线口。</Caption>
  </Figure>
  <Figure>
    <Image src="https://example.com/front.png" alt="设备正面及状态灯" />
    <Caption>正面只有指示灯，接线口位于背面。</Caption>
  </Figure>
</Grid>
```
````

只有路径、图片名称或不带位置的文字识别结果时，使用 Image 和已知说明，禁止猜坐标。模型看到画面或拿到可信位置后才选标注。前端只能验证图片能否读取、坐标是否合法，无法证明模型看过图片或指对了接口。测试要覆盖[模型输入改走文字识别的情况](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/agents/runtime/middlewares/model_input.py)。

## 哪些经验值得借用

[OpenAI 的 Intelligent UI](https://openai.com/index/how-we-built-intelligent-ui/) 把常用样式交给基础组件，让模型选择信息的组织方式。Yuxi 用熟悉的 JSX 标签写出一棵静态树，继续使用 Vue。完整 JavaScript、跨端运行时、服务端编译和未闭合标签补全都不在本次范围内。

| 参考 | 采用的设计 | 取舍 |
| --- | --- | --- |
| [A2UI 的组件目录](https://a2ui.org/concepts/catalogs/)与 [json-render 的目录](https://json-render.dev/docs/catalog) | 语法与可用组件分开维护。校验、渲染、模型速查表共用组件定义 | 不引入 JSON 消息流、远程目录、函数或数据绑定 |
| [Observable Plot 的图形标记](https://observablehq.com/plot/features/marks)和[参考线](https://observablehq.com/plot/marks/rule) | 图形、文字和参照物使用同一坐标。图解按图层组合，统计值共用数据轴 | 首版不扩展图表语法。已知目标写在图注或正文，不把目标列当观测系列，不在图表外猜像素 |
| [容器查询](https://developer.mozilla.org/en-US/docs/Web/CSS/Guides/Containment/Container_queries)与 [WAI 复杂图像指南](https://www.w3.org/WAI/tutorials/images/complex/) | 以消息栏实际宽度换行。图有短名称，重要关系在图注、正文或表格中也能读到 | 不规定每题一张卡片，不依赖悬停才能获得结论 |
| [A2UI 的评测设计](https://github.com/a2ui-project/a2ui/blob/main/eval/DESIGN.md)与 [OpenAI 评测指南](https://developers.openai.com/api/docs/guides/evaluation-best-practices) | 分开检查输出结构、任务结果与阅读体验。用未写进示例的问题测试迁移能力 | 组件使用率和标签数量不能说明回答质量 |

旧 JSON 已能排列图文。它的主要代价是反复描述容器和 children，且布局与组件合法性分散在提示、校验和模板里。JSX 缩短嵌套写法，新的绘图、排版和图注规则扩大表达范围。代价是引入解析器，模型也可能把普通 JavaScript 混进输出。首版只维护一种写法。任意 HTML 和可执行模板仍受[移除聊天内 HTML 预览的决定](../implemented/2026-10-12-remove-inline-html-preview.md)约束。

## 模型可以写什么

### 标签和属性

每个围栏只收一个根元素。正文、公式和代码示例留在围栏外。同一回答可以有多个独立块。标签区分大小写，支持成对标签和自闭合标签。不接收片段、注释、命名空间、成员标签、属性展开、重复属性或未知属性。

| 位置 | 合法写法 | 拒绝的例子 |
| --- | --- | --- |
| 文字 | 标签内的纯文本和获准的行内标签。特殊字符用实体，如 `&lt;` | 文字插值、内嵌 Markdown 解析、脚本 |
| 字符串属性 | 双引号或单引号包围的文本，实体只解码一次 | 模板字符串、变量和表达式 |
| 数字属性 | 花括号内的有限 JSON 数字，按字段检查上下界，如 `columns={2}` | `{1+1}`、`{0xff}`、`{1e500}`、带注释的数字 |
| 布尔属性 | 分类系列图可写 `showLegend={false}` | 省略属性值、字符串 `"false"` |
| 数组属性 | 只给指定字段使用。列标题为一维字符串数组，趋势为一维数值数组，数据为二维行数组，单元格按列校验 | 对象、空槽、不等长行、回调、尾逗号 |

花括号只出现在属性值。解析器读取括号间的原文，按 JSON 解析，再检查字段约束。拒绝对象和未声明的数组类型。保留负数和科学计数法。即使解析器能读出 JavaScript，前端也不求值。标签之间仅用于排版的空白丢弃，行内文字保留词间空格，连续换行和缩进折成一个空格。

### 首版组件目录

[组件目录](https://github.com/xerrors/Yuxi/blob/main/frontend/src/shared/lib/widgetCatalog.js)列出标签、属性、父子关系和校验函数。[WidgetNode](https://github.com/xerrors/Yuxi/blob/main/frontend/src/shared/ui/WidgetNode.vue)把校验过的标签映射到固定的 Vue 组件和 HTML 元素。模型只看到用法说明。字体、间距和颜色遵循[界面设计指南](../../design.md)。

| 分类 | 标签和关键属性 | 组合规则 |
| --- | --- | --- |
| 布局 | `Stack`、`Row`、`Grid columns={2}`、`Box`、`Divider` | Stack 纵排，Row 按内容换行，Grid 给出 1 至 4 列的上限，Box 用于必要的背景分组。默认随正文宽度，无描边、无固定卡宽 |
| 文字 | `Heading`、`Text`、`Caption`、`Badge` | 标题与说明使用现有字阶。Text 和 Caption 可含 Strong、Ins、Del、Highlight。行内标签只收文字，不能当根 |
| 图文 | `Figure`、`Image`、`Layer`、`Pin` | Figure 包含一个 Image、Layer 或 svg，之后可放一个 Caption。含 Layer 时必须提供非空图注，逐号说明位置和对象。Image 可单独用。Layer 只在 Figure 中，先放一张 Image，再放至少一个 Pin |
| 绘制 | `svg` 及限定图元 | svg 只在 Figure 中。图元只在 svg 或 g 中。图形与普通布局不混用属性 |
| 数据 | `Metric`、`Progress`、`Chart`、`Table`、`Timeline` | Metric 要求 label、value，可加 unit、change、color 和 2 至 60 个数值的 trend。Progress 用 label、value 表示进度，max 默认为 100，可加 unit、rank、color。Chart 要求 kind、label、columns、data，可指定高度，分类系列图还可设置图例和纵轴下限。Table 省去 kind。Timeline 由有序的 Event 子项提供 time、label 和可选说明文字 |
| 续聊 | `Button` | 只收一段纯文本，放在布局里或单独使用。不能嵌入整行点击区、图片或 SVG |

Stack、Row、Grid、Box 可作根，也可包含其他块级元素或 Divider。块级文字、Figure、Image、数据和 Button 也可作根。Event 只能放进 Timeline。布局容器的 gap 可选 sm、md、lg，默认 md。Box 的 tone 可选 plain、subtle，默认 plain。无任意 CSS、像素宽度、class 或 style。桌面会话栏宽 800 像素，扣除内边距后正文约 736 像素。按 12 像素间距排四列时，每列宽 175 像素。嵌套后空间不足时换行，保留阅读顺序。

````markdown
```widget
<Grid columns={2}>
  <Box tone="subtle">
    <Heading>资料准备</Heading>
    <Progress label="已核对" value={6} max={8} />
    <Text>还缺两份设备说明书。</Text>
  </Box>
  <Timeline>
    <Event time="周一" label="收齐清单" />
    <Event time="周三" label="完成复核">交付前检查附件。</Event>
  </Timeline>
</Grid>
```
````

### 图表、图解和图片各用一套坐标

- **观测数据**交给 [Chart 与数据校验](https://github.com/xerrors/Yuxi/blob/main/frontend/src/shared/lib/widgetDataViews.js)。复用已有 23 种图形。图表下方不再显示展开入口，读屏软件仍可按行列读取原值。用户要求逐项核对时用 Table。柱形比较包含零，连续量保留真实间距，缺失值不补零。不同量纲分开画。禁止把任意 ECharts 配置交给模型。禁止用手绘柱形替代可核对的数据图，这条由 Skill 和任务评测检查。
- **配色**由[图文组件色卡](https://github.com/xerrors/Yuxi/blob/main/frontend/src/assets/css/widget-palette.css)统一管理。图表首组数据、进度条和标注使用蓝色，标题、标签和时间线使用中性色。额外颜色用于区分数据系列或提示状态。切换明暗模式保留各颜色的含义。
- **几何示意**使用 `viewBox="0 0 W H"`，宽高有限且大于零，前端等比缩放。图解高度超过视口的四分之三时，读者可以在图内滚动。允许 g、path、line、rect、circle、ellipse、polygon、polyline、text。按图元列出几何字段，只开放 fill、stroke、strokeWidth 与文字对齐 textAnchor 等有限属性。颜色取 none、primary、secondary、muted、tint，文字默认正文色。前端将 strokeWidth 等映射到 SVG 属性。禁用 URL、id、外部资源、脚本、动画、foreignObject、事件和任意变换。
- **路径**首版支持 M、L、H、V、C、Q、Z 及对应小写。校验命令、每组参数、有限数值和完整输入。路径和点列只接受 SVG 规定的空白符。浏览器遇到错误时[可能画出有效前缀](https://www.w3.org/TR/SVG2/paths.html#PathDataErrorHandling)，例如 `M10 10 L20 20 30`。整条路径必须先通过校验，避免错误的尺寸线出现在答案中。
- **截图标注**的 x、y 各取 0 至 100，表示距已定向原图左边、上边的百分比。Pin 按出现顺序编号，序号与图注对应。等比显示完整底图，禁止裁切。前端按[等比缩放后的画面](https://www.w3.org/TR/SVG2/coords.html#ComputingAViewportsTransform)定位，扣除留白，正文和大图预览各算一次。编号用可读字号，边缘标签向内排，锚点不移动。若标记重叠且无法辨认，保留原图和图注，提示标记未展示。底图失败则显示替代文字和图注，隐藏标记。任意叠图、拖动和自动避让留待后续。

## 前端如何处理一条回答

### 识别和挂载

[Markdown 入口](https://github.com/xerrors/Yuxi/blob/main/frontend/src/shared/lib/markdown_preview.js)保留普通正文、公式、独立 SVG 和代码示例。[MarkdownPreview](https://github.com/xerrors/Yuxi/blob/main/frontend/src/modules/workspace/ui/MarkdownPreview.vue)管理插入位置与实例生命周期。新协议只在显式启用组件的助手消息中生效。模型把图文块放在最后一次工具调用后的最终回复。过程消息不会拼接进最终答案。

1. Markdown 解析时，只登记顶层、独占一行的 `widget` 围栏。[围栏处理](https://github.com/xerrors/Yuxi/blob/main/frontend/src/shared/lib/chatWidgets.js)按顺序返回正文片段和组件块。组件块保留源码、起止行、闭合标志和出现次序。Vue 直接挂载组件。HTML 里的类名和隐藏文本不能充当挂载凭据。普通 `jsx`、`json`、文档预览和嵌套在示例内的围栏保持代码展示。
2. 原始内容不经过弯引号修复、代码高亮或 SVG 预处理。HTML 仍走现有清理。缓存以整条回复的分块结果为单位，HTML 和组件源码都计入字符预算。普通 Markdown 调用方保持原返回类型。
3. 区分“这条消息还会追加”和“当前会话能否发送”。[时间线](https://github.com/xerrors/Yuxi/blob/main/frontend/src/modules/session/ui/ThreadTimeline.vue)将前者单独传入预览，后者只控制按钮。未闭合且仍生成时显示占位。结束、取消或失败仍未闭合，显示未完成提示和转义原文。状态变化要触发刷新，即使正文没变。断网不等于生成结束。
4. 闭合后按块解析，后文继续输出。按消息身份、块的出现位置和相同源码复用已挂载的实例，区分同文的两个块。来源更新、主题变化不重置图例或重复加载图片。切换会话、删除或替换块时卸载，释放图片对象 URL、图表和观察器。迟到的解析或图片结果不能写到新消息。

### 解析、校验和绘制

[解析器](https://github.com/xerrors/Yuxi/blob/main/frontend/src/shared/lib/widgetParser.js)使用 [Babel 的 parseExpression](https://babeljs.io/docs/babel-parser)，只启用 JSX 插件，关闭错误恢复。前端直接依赖 `@babel/parser`，随 WidgetRenderer 按需加载。这样可以取得每个标签和属性在原文里的位置，告诉用户哪一行有误。代价是首次展示组件时要加载解析器。

- 解析前检查源码长度。根必须是单个 JSXElement，覆盖去除首尾空白后的全文。遍历整棵抽象语法树（AST），拒绝未许可的节点。将每个属性解码成受检值。校验通过后才创建视图，避免前半块的图片先请求、后半块才报错。
- 共享模块提供“解析一个完整块”和“展示已校验的树”两个入口。解析产生已校验的节点，或包含位置和原因的错误。Vue 用[渲染函数](https://vuejs.org/api/render-function.html)和固定映射构造元素，逐个填入允许的属性。禁止属性对象透传、动态组件名、原始 HTML、[编译不可信模板](https://vuejs.org/guide/best-practices/security.html)和动态执行代码。
- 沿用每块 24,000 个 UTF-16 码元、100 个元素、8 层、单段文本 4,000 个码元的上限。根算一层，图元计入元素数。数据沿用最多 60 行、12 列，数值绝对值不超过 10¹²。每块最多 512 个绘图线段或点、8 张图片。超限报错，保留原文。
- 语法、属性、父子关系、几何、数据或预算出错，整块显示简短原因和折叠原文。其他块继续工作。校验通过后的单张图片加载失败只影响这张图及其标记。图表绘制失败时保留已验证的数据表。旧 JSON 走相同的不可展示分支，禁止尝试执行或自动转换。

### 发送、图片和引用

**按钮。** 用 `<Button>列出急件复核条件</Button>` 代替独立的 label 和 message。按钮与用户消息共用一份去除首尾空白后的非空短句，不截断，不使用隐藏的发送文本。由前端标明“发送到当前对话”。“比较两款设备的续航”比“选 A”更适合历史回看。渲染、刷新、切换主题都不能触发提交。

点击后由 [SessionThreadView](https://github.com/xerrors/Yuxi/blob/main/frontend/src/modules/session/ui/SessionThreadView.vue) 接收 `{ type: "send_message", text }`。会话拒绝裸字符串和空消息，避免误发草稿。会话创建独立输入，编辑器草稿与附件原样保留，不随按钮发送。按钮遵循[输入队列](../../../mechanisms/agent-request-queue.md)，不代替审批、恢复等待点或执行工具。

生成中、等待人工操作、无发送权限或提交中禁用发送。同块多个按钮视为备选追问。服务端接收后显示已发送，锁定本块所有发送按钮，图例和图片预览仍可使用。若失败且会话保留了待重试请求，从会话入口用同一请求身份重试，接收回调更新原块。无待重试请求且允许发送时才恢复按钮。防重复仅覆盖本次挂载与同一请求，重新打开消息后再次点击属于新输入。

**图片。** Image 必填 alt，src 与 path 二选一。src 接受已确认的无凭据 HTTPS 地址或同源绝对路径，path 接受当前工作目录的沙盒虚拟绝对路径。普通图片可指定图注 caption、适配方式 fit 和 0.5 至 3 的宽高比 aspectRatio。Layer 内的图片保留原比例，禁用 cover 和 aspectRatio，说明放到 Figure 的 Caption。复用[图片加载器](https://github.com/xerrors/Yuxi/blob/main/frontend/src/shared/ui/WidgetImage.vue)及会话注入的读取能力。受保护资源通过既有鉴权入口读取，后端验证归属。拒绝后不改用直连。外部图片不附带 Yuxi 授权头，不把对话内容拼进地址。SVG 与 Pin 均不能请求资源。路径不能替代对象 URL 或宿主路径。

**引用。** [引用服务](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/agents/services/references.py)按源行核对正文，排除组件。应归因的事实保留在围栏外的短句中。块内不生成来源编号。渲染前后保持后续正文的原始行号。逐项打开证据另立方案。

## 取代的决定与发布范围

[旧协议](./2026-10-12-chat-widgets.md)中的 Skill 发现、最终消息归属和图片授权规则继续生效。[数据视图](./2026-12-03-widget-data-views.md)保留图表类型和数据含义。新协议替换 JSON 节点和交互方式。

- [图文组合与表单](../archived/2026-10-17-widget-forms-and-composition.md)和[桌面表单布局](../archived/2026-10-17-widget-desktop-form-layout.md)退出使用。图文由布局标签组合，唯一的消息动作是点击 Button 发送可见文字。
- [卡片与列表的嵌套布局](../archived/2026-10-25-widget-composition-layout.md)和[图片地址与列权重](../archived/2026-11-19-widget-image-and-column-layout.md)由 Grid、Box 和 Image 取代。图片地址直接写入属性，列数由 Grid 指定。

[智能助手预设](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/agents/presets/default_chatbot.py)按需读取 `chat-widgets`，取代[此前的默认预加载选择](./2026-10-17-default-chatbot-preloaded-skills.md)。已有配置和显式预加载选择保留。智能体通过授权范围内的摘要发现组件说明，普通对话无需携带完整协议。根说明写选型、最小语法、无图可用时的回答方式和少数完整例子。图形与进阶组合放在 `references/figures.md`，图表列约束放在 `references/data.md`。

上线前核对这些仍会影响新请求的入口。

- [助手提示](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/agents/runtime/agent_backends/chatbot/prompt.py)、[生图说明](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/extensions/skills/builtin/image-gen/SKILL.md)和 [aBridge 提示](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/extensions/plugins/abridge/prompt.py)不要求加载对话组件。设备截图保留工具返回的真实路径。文件交付仍走原入口。
- [设置页调试题](https://github.com/xerrors/Yuxi/blob/main/frontend/src/modules/settings/model/testCases.js)将旧表单题换成方案对比和按钮追问。缺条件用正文追问或已启用的提问工具。首页移交草稿的入口保留。
- [Skill 示例契约](https://github.com/xerrors/Yuxi/blob/main/frontend/test/contracts/widgetSkillExamples.contract.js)遍历根说明及参考文件，用正式解析器逐块检查。测试核对速查表和目录中的标签与属性，并检查示例是否覆盖主要能力。

前端和模型说明分开部署会出现格式错配。用新会话核对已发布的内置 Skill 与最终回复，运行中的上下文、缓存页面和用户自建提示可能仍在输出旧格式。遇到错配保留原文。若需回滚，同时恢复前端和生成说明，期间生成的 JSX 在旧版也只能查看原文。原始消息、Run、附件和服务端事件格式不变。部署时同步更新前端、内置 Skill、提示词和[对话组件说明](../../../agents/skills-management.md#对话组件-skill)。

## 怎样判断可以上线

### 固定反例和浏览器检查

| 检查 | 观察结果 |
| --- | --- |
| 围栏来源 | 同一回答包含仿造挂载类名的普通 HTML、代码示例和真围栏，只挂载真围栏。开关关闭时不挂载 |
| 解析与资源 | 合法 Image 后跟带 onClick 的按钮、重复属性、错误路径、非有限数或截断的 SVG 路径，整个非法块不读图、不发送。相邻合法块正常 |
| 消息生命周期 | 两个相同块互不影响。正文追加、引用到达和换主题不重发请求。未闭合时停止生成，占位消失，原文可查 |
| 准确性 | 20 和 32 的柱高比 5∶8，读屏和绘制失败时均能查到原值。分段图起点差 80，重叠宽 80。改变容器宽度后比例不变 |
| 图文与可读性 | 检查 1440 × 880、1920 × 1080 两种 PC 视口和明暗主题。四个指标在会话正文里排成一行，双栏对照底边对齐。图注跟对图片，长中文换行，二维图表可局部滚动，整条消息不横溢 |
| 标注几何 | 900×1600 的竖图在空间足够、限高 400 时画面为 225×400。检查四角和中心，切换预览后仍指向原处。图片拒绝访问或无实际画面时无漂浮标号 |
| 按钮 | 一个块放图和两个按钮。键盘激活、双击、提交失败再试、等待审批、切换会话。检查接收记录和正式消息，与可见短句一致，无草稿附件和额外发送。成功后两个按钮禁用，图例仍能切换 |
| 历史与引用 | 旧 JSON 不渲染，原文可查看。新 JSX 从消息原文恢复。后续正文引用仍打开正确证据 |

### 真实模型与留出题

冻结目录和提示后，用至少两种常用模型，分预加载和按需发现两组。题目只描述任务，不给标签名。每类保留没出现在 Skill 的问题，例如把片段重叠换成两条生产线的排班重叠，把设备背面换成仪表盘。用同一资料出简单事实、修订和量级比较三问。增加只有图片路径、来源缺失、缺少单位和不需要图形的题目。

1. 记录模型是否拿到说明、形式是否合适、首次回复中每个块能否展示。多余的坏块也算该回答失败。简单题用一句话答对记为成功。
2. 对照题目原值、几何关系、例外条款和图注核对结果。让读者对比同题的 Markdown 与新回答，隐藏方案名，记录能否读对答案、是否需要追问。不能靠新增专用组件或把留出题抄进说明过关。
3. 越权读取、未经点击发送、静默改错数据、引用错位均阻止发布。记录首个有效结论和整块可用时间，先检查是否有重复输出。只有等待时间影响任务完成时，再评估块内增量绘制。

---

状态：implemented

类型：architecture

Owner：frontend/src/modules/workspace/ui/MarkdownPreview.vue
