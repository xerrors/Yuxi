import assert from 'node:assert/strict'
import test from 'node:test'
import { createRenderer, reactive, ssrContextKey } from 'vue'
import { createTestServer } from '../helpers/createTestServer.js'

test('图谱在隐藏期间收到数据，显示时绘制一次，改变宽度不重复布局', async (t) => {
  const server = await createTestServer({
    server: { middlewareMode: true }, appType: 'custom',
    ssr: { noExternal: ['@antv/g6'] },
    plugins: [{
      name: 'graph-surface', enforce: 'pre',
      resolveId(id) {
        if (id === '@antv/g6') return '\0graph-surface'
      },
      load(id) {
        if (id.endsWith('/src/shared/model/theme.js')) return 'export const useThemeStore = () => ({ isDark: false })'
        if (id === '\0graph-surface') return `
          export const draws = [], sizes = []
          export class Graph {
            constructor(options) { this.options = options; this.setSize(options.width, options.height) }
            on() {}
            setSize(...size) { sizes.push(size) }
            getSize() { return sizes.at(-1) }
            async render() { draws.push(this.options.data.nodes.map(node => node.id)) }
            destroy() {}
          }
        `
      }
    }]
  })
  t.after(() => server.close())
  const { default: canvas } = await server.ssrLoadModule('/src/modules/knowledge/ui/GraphCanvas.vue')
  const { draws, sizes } = await server.ssrLoadModule('@antv/g6')
  let resize
  globalThis.ResizeObserver = class {
    constructor(callback) { resize = callback }
    observe() {}
    disconnect() {}
  }
  globalThis.window = { ResizeObserver, addEventListener() {}, removeEventListener() {} }
  globalThis.document = new EventTarget()
  globalThis.getComputedStyle = () => ({ getPropertyValue: () => '' })
  const surface = reactive({ offsetWidth: 0, offsetHeight: 0 })
  const renderer = createRenderer({ createComment: () => ({}), insert() {}, remove() {} })
  const app = renderer.createApp({ setup() {
    const graphData = { nodes: [{ id: 'A' }], edges: [] }
    canvas.setup({ graphData }, { expose() {}, emit() {} }).container.value = surface
    return () => null
  } }).provide(ssrContextKey, {})
  t.after(() => {
    app.unmount()
    delete globalThis.ResizeObserver
    delete globalThis.window
    delete globalThis.document
    delete globalThis.getComputedStyle
  })
  app.mount({})
  resize()
  assert.deepEqual(draws, [])
  Object.assign(surface, { offsetWidth: 800, offsetHeight: 600 })
  resize()
  surface.offsetWidth = 960
  resize()
  assert.deepEqual(draws, [['A']])
  assert.deepEqual(sizes, [[800, 600], [960, 600]])
})
