import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import { setImmediate } from 'node:timers/promises'
import { createRenderer } from 'vue'
import { compileScript, parse } from 'vue/compiler-sfc'
import { createTestServer } from '../helpers/createTestServer.js'

test('PDF 预览宽度变化后，旧任务停止绘制和读取后续页', { timeout: 10000 }, async (t) => {
  const server = await createTestServer({
    server: { middlewareMode: true },
    ssr: { noExternal: ['pdfjs-dist'] },
    plugins: [{
      name: 'pdf-preview-test',
      enforce: 'pre',
      resolveId(id) {
        if (id === 'virtual:pdf-preview' || id.startsWith('pdfjs-dist')) return '\0' + id
      },
      load(id) {
        if (id === '\0pdfjs-dist') {
          return 'export const GlobalWorkerOptions = {}, task = {}; export const getDocument = () => task'
        }
        if (id.startsWith('\0pdfjs-dist/')) return 'export default "worker.mjs"'
        if (id !== '\0virtual:pdf-preview') return
        const source = readFileSync(new URL('../../src/shared/ui/PdfPreview.vue', import.meta.url), 'utf8')
        return compileScript(parse(source).descriptor, { id: 'pdf-preview', inlineTemplate: true }).content
      }
    }]
  })
  t.after(() => server.close())
  const { default: PdfPreview } = await server.ssrLoadModule('virtual:pdf-preview')
  const { task } = await server.ssrLoadModule('pdfjs-dist')
  const started = Promise.withResolvers()
  const firstPage = Promise.withResolvers()
  const reads = []
  const draws = []
  const pdf = {
    numPages: 3,
    async getPage(number) {
      reads.push(number)
      if (reads.length === 1) {
        started.resolve()
        await firstPage.promise
      }
      return {
        getViewport: ({ scale }) => ({ width: 100 * scale, height: 120 * scale }),
        render({ viewport }) {
          draws.push([number, viewport.width])
          return { promise: Promise.resolve(), cancel() {} }
        }
      }
    }
  }
  let width = 632
  let resize
  const renderer = createRenderer({
    createElement: () => ({ get clientWidth() { return width }, style: {}, getContext: () => ({}) }),
    createText: () => ({}), createComment: () => ({}),
    insert(child, parent) { child.parent = parent },
    remove() {}, patchProp() {}, setElementText() {}, setText() {},
    parentNode: (child) => child.parent, nextSibling: () => null
  })
  const app = renderer.createApp(PdfPreview, { url: '/example.pdf' })
  task.promise = Promise.resolve(pdf)
  task.destroy = async () => {}
  globalThis.window = { devicePixelRatio: 1 }
  globalThis.ResizeObserver = class {
    constructor(callback) { resize = callback }
    observe() {}
    disconnect() {}
  }
  t.after(() => {
    app.unmount()
    delete globalThis.window
    delete globalThis.ResizeObserver
  })
  app.mount({})
  await started.promise
  t.mock.timers.enable({ apis: ['setTimeout'] })
  width = 832
  resize()
  t.mock.timers.tick(120)
  await setImmediate()
  firstPage.resolve()
  await setImmediate()
  assert.deepEqual(draws, [[1, 800], [2, 800], [3, 800]])
  assert.deepEqual(reads, [1, 1, 2, 3])
})
