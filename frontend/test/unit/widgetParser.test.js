import assert from 'node:assert/strict'
import test from 'node:test'
import { parseWidget } from '../../src/shared/lib/widgetParser.js'
import { diagramViewport } from '../../src/shared/lib/widgetSvg.js'

test('布局缩进不产生内容，行内标记保留间隔，按钮显示与发送共用同一段文字', () => {
  const { children } = parseWidget(`
    <Stack gap='sm'>
      <Text>上限从 <Del>20 件</Del> <Ins>32 件</Ins>，保留 &lt;例外&gt;。</Text>
      <Button>
        对比 A &amp; B
        两个方案
      </Button>
    </Stack>
  `)
  assert.deepEqual(children, [
    {
      type: 'Text',
      children: [
        '上限从 ',
        { type: 'Del', children: ['20 件'] },
        ' ',
        { type: 'Ins', children: ['32 件'] },
        '，保留 <例外>。'
      ]
    },
    { type: 'Button', children: ['对比 A & B 两个方案'] }
  ])
  assert.deepEqual(parseWidget('<Text>&amp;lt;</Text>').children, ['&lt;'])
  assert.equal(parseWidget('<Metric label="变化" value={-1e-2} />').value, -0.01)
})

test('行内标签内侧的分词空格不能被当成布局缩进', () => {
  const { children } = parseWidget('<Text>Meet us now<Strong> here </Strong>today.</Text>')
  assert.deepEqual(children, ['Meet us now', { type: 'Strong', children: [' here '] }, 'today.'])
  assert.throws(() => parseWidget('<Text><Strong> </Strong></Text>'), /缺少内容/)
})

test('整块校验拒绝图片后的非法动作，错误定位到原文行列', () => {
  const source = `<Stack>
  <Image src="/photo.png" alt="照片" />
  <Button onClick="发送">查看</Button>
</Stack>`
  assert.throws(() => parseWidget(source), /第 3 行第 11 列/)
})

test('仅接收单个声明式根，拒绝旧协议、属性透传和脚本', () => {
  for (const source of [
    '{"type":"Image","src":"/a.png","alt":"图片"}',
    '<Form><Input /></Form>',
    '<Text>一</Text><Text>二</Text>',
    '<Text>一</Text> + 2',
    '(<Button>查看</Button>)',
    '<><Text>一</Text></>',
    '<Text /*备注*/>一</Text>',
    '<X.Text>一</X.Text>',
    '<ns:Text>一</ns:Text>',
    '<div>文字</div>',
    '<Text style={{"color":"red"}}>一</Text>',
    '<Text {...props}>一</Text>',
    '<Grid columns={2} columns={3}><Text>标题</Text></Grid>',
    '<Grid columns={1+1}><Text>标题</Text></Grid>',
    '<Metric label="份数" value={0xff} />',
    '<Metric label="份数" value={1e500} />',
    '<Metric label="份数" value={/*备注*/3} />',
    '<Metric label="份数" value={f()} />',
    '<Metric label="份数" value={3} trend={[1,2,]} />',
    '<Metric label={name} value={1} />',
    '<Text>{1}</Text>',
    '<Button message="另一个问题">查看</Button>',
    '<Button><Strong>继续</Strong></Button>',
    '<Button>   </Button>',
    '<Button>&#8203;</Button>',
    '<Button>查看&#8238;内容</Button>',
    '<Button>查看',
    '<Text><Button>继续</Button></Text>',
    '<Box><Del>删除</Del></Box>',
    '<Pin x={0} y={50}/>',
    '<Stack gap="30"><Text>标题</Text></Stack>',
    '<Box tone="red"><Text>标题</Text></Box>',
    '<Grid columns={5}><Text>标题</Text></Grid>'
  ])
    assert.throws(() => parseWidget(source), undefined, source)
})

const drawing = (body) =>
  `<Figure><svg viewBox="0 0 320 120" aria-label="测量图">${body}</svg></Figure>`

test('图元保留原始几何，支持带小数、紧凑写法和重复参数的路径', () => {
  const d = 'M0,0 L10 10 20 20 h.5v-1 c1 2 3 4 5 6 Q1e1-2 3 4z'
  const source = drawing(`<g stroke="primary">
    <path d="${d}" fill="none" strokeWidth={2}/>
    <polygon points="1,1 21,1 21,16" />
    <text x={3} y={12} textAnchor="middle">3</text>
  </g>`)
  const [path, polygon, label] = parseWidget(source).children[0].children[0].children
  assert.deepEqual(path, { type: 'path', d, fill: 'none', strokeWidth: 2 })
  assert.equal(polygon.points, '1,1 21,1 21,16')
  assert.equal(label.textAnchor, 'middle')
})

test('一组刻度可以共用文字对齐方式，单个标签可以覆盖它', () => {
  const source = drawing(`<g textAnchor="middle">
    <text x={40} y={18}>08:00</text>
    <text x={280} y={18} textAnchor="end">17:00</text>
  </g>`)
  const group = parseWidget(source).children[0].children[0]
  assert.equal(group.textAnchor, 'middle')
  assert.equal(group.children[0].textAnchor, undefined)
  assert.equal(group.children[1].textAnchor, 'end')
  assert.throws(() => parseWidget(source.replace('middle', 'center')), /textAnchor/)
})

test('书架尺寸图右侧 48 cm 的字形超出原视口时保留边距，原图仍然居中', () => {
  const source = drawing('<text x={664} y={108}>48 cm</text>').replace('320 120', '704,380')
  const svg = parseWidget(source).children[0]
  const [x, y, width, height] = diagramViewport(svg.viewBox).viewBox.split(' ').map(Number)
  assert.ok(x + width >= 708)
  assert.equal(x + width / 2, 352)
  assert.equal(y + height / 2, 190)
})

test('拒绝截断图形、非法几何和外部资源', () => {
  for (const shape of [
    '<path d="M10 10 L20 20 30" />',
    '<path d="M1,,2" />',
    '<path d="M1 2 C3 4 Z" />',
    '<path d="M10 5 A1 2 0 0 1 3 4" />',
    '<path d="M1 2 Z4" />',
    '<path d="M1 2 L1e500 3" />',
    '<path d="M10 10 L30 10&nbsp;L90 10" />',
    '<path d="M10 10 L30 10　L90 10" />',
    '<polyline points="&nbsp;1,2 3,4" />',
    '<polygon points="1,2 3,4" />',
    '<polyline points="1,2 3,4," />',
    '<rect x={0} y={0} width={-1} height={10} />',
    '<circle cx={0} cy={0} r={1} fill="url(#gradient)" />',
    '<foreignObject/>',
    '<image href="/a.png" />',
    '<g transform="translate(2, 3)"><text x={0} y={0}>A</text></g>',
    '<Button>继续</Button>'
  ])
    assert.throws(() => parseWidget(drawing(shape)), undefined, shape)
  const source = drawing('<circle cx={10} cy={10} r={2}/>')
  assert.throws(() => parseWidget(source.replace('320', '0')), /viewBox/)
  assert.throws(() => parseWidget(source.replace('测量图', '')), /aria-label/)
})

test('超过资源上限拒绝整块，路径按参数组累计实际线段', () => {
  const nested = (depth) => '<Box>'.repeat(depth) + '<Text>内容</Text>' + '</Box>'.repeat(depth)
  assert.equal(parseWidget(nested(7)).type, 'Box')
  assert.throws(() => parseWidget(nested(8)), /8 层/)
  assert.throws(() => parseWidget(`<Stack>${'<Divider />'.repeat(100)}</Stack>`), /100/)
  assert.throws(
    () => parseWidget(`<Stack>${'<Image src="/a" alt="图"/>'.repeat(9)}</Stack>`),
    /8 张/
  )
  assert.throws(() => parseWidget(`<Text>${'文'.repeat(4001)}</Text>`), /4000/)
  assert.throws(() => parseWidget(' '.repeat(24001)), /24000/)
  const path = `<path d="M1 2 L${'1 2 '.repeat(511)}" />`
  assert.equal(parseWidget(drawing(path)).type, 'Figure')
  assert.throws(() => parseWidget(drawing(path + '<polyline points="1,2 3,4" />')), /512/)
})
