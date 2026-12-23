import assert from 'node:assert/strict'
import test from 'node:test'
import { createRenderer, reactive, ssrContextKey } from 'vue'
import { createTestServer } from '../helpers/createTestServer.js'

test('图片预览扣除留白，编号靠边时保留锚点，重叠时隐藏编号', async (t) => {
  const server = await createTestServer({ server: { middlewareMode: true } })
  t.after(() => server.close())
  const { default: component } = await server.ssrLoadModule('/src/shared/ui/WidgetPins.vue')
  const renderer = createRenderer({
    createComment: () => ({}),
    insert() {},
    remove() {},
    parentNode: () => null,
    nextSibling: () => null
  })
  const props = reactive({
    pins: [
      { x: 0, y: 0 },
      { x: 50, y: 50 },
      { x: 100, y: 100 }
    ],
    ratio: 900 / 1600
  })
  const previous = globalThis.ResizeObserver
  let resize, positions
  globalThis.ResizeObserver = class {
    constructor(callback) {
      resize = (width, height) => callback([{ contentRect: { width, height } }])
    }
    observe() {}
    disconnect() {}
  }
  const app = renderer.createApp({
    setup() {
      positions = component.setup(props, { expose() {} }).positions
      return () => null
    }
  })
  t.after(() => {
    app.unmount()
    if (previous) globalThis.ResizeObserver = previous
    else delete globalThis.ResizeObserver
  })
  app.provide(ssrContextKey, {})
  app.mount({})

  const anchors = () => positions.value.map(({ x, y }) => [x, y])
  resize(225, 400)
  assert.deepEqual(anchors(), [
    [0, 0],
    [112.5, 200],
    [225, 400]
  ])
  assert.ok(positions.value[0].cx > 0 && positions.value[0].cy > 0)
  assert.ok(positions.value[2].cx < 225 && positions.value[2].cy < 400)

  resize(1000, 800)
  assert.deepEqual(anchors(), [
    [275, 0],
    [500, 400],
    [725, 800]
  ])
  props.ratio = 2
  assert.deepEqual(anchors(), [
    [0, 150],
    [500, 400],
    [1000, 650]
  ])

  props.pins.push({ x: 51, y: 50 })
  assert.equal(positions.value, null)
  resize(0, 0)
  assert.deepEqual(positions.value, [])
})
