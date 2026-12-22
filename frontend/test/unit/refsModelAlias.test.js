import assert from 'node:assert/strict'
import test from 'node:test'
import { setImmediate } from 'node:timers/promises'
import { createPinia, disposePinia } from 'pinia'
import { createSSRApp, h, reactive } from 'vue'
import { renderToString } from 'vue/server-renderer'
import { itemsToMessages } from '../../src/modules/session/model/agentItems.js'
import { createTestServer } from '../helpers/createTestServer.js'

test('回答栏按所属 Run 解析模型别名，目录未命中时显示原名，归属不明时留空', async (t) => {
  const server = await createTestServer({ server: { middlewareMode: true } })
  const pinia = createPinia()
  t.after(async () => {
    disposePinia(pinia)
    await server.close()
  })
  const { default: RefsComponent } = await server.ssrLoadModule(
    '/src/modules/session/ui/RefsComponent.vue'
  )
  const { modelProviderApi } = await server.ssrLoadModule('/src/apis/system_api.js')
  const request = Promise.withResolvers()
  t.mock.method(modelProviderApi, 'getV2Models', () => request.promise)
  const [message] = itemsToMessages([
    {
      id: 'answer',
      type: 'message',
      role: 'assistant',
      status: 'completed',
      phase: 'final_answer',
      content: [{ type: 'output_text', text: '正文' }],
      yuxi: { run_id: 'run', message_id: 1 }
    }
  ])
  const props = reactive({
    message,
    run: {
      id: 'run',
      token_usage: {
        models: {
          'alpha:chat': {
            model: {
              configured_model_spec: 'alpha:chat',
              configured_model_id: 'chat',
              response_model_ids: ['chat-v2']
            }
          }
        }
      }
    }
  })
  let refs
  await renderToString(
    createSSRApp({
      setup() {
        refs = RefsComponent.setup(props, { emit() {}, expose() {} })
        return () => h('div')
      }
    }).use(pinia)
  )
  assert.equal(refs.displayModelName.value, 'chat-v2')
  request.resolve({
    success: true,
    data: {
      alpha: { models: [{ spec: 'alpha:chat', model_id: 'chat', display_name: '对话模型' }] },
      beta: { models: [{ spec: 'beta:chat', model_id: 'chat', display_name: '另一个模型' }] }
    }
  })
  await setImmediate()
  assert.equal(refs.displayModelName.value, '对话模型')
  const usage = props.run.token_usage
  usage.models = { other: { model: { response_model_ids: ['chat'] } } }
  assert.equal(refs.displayModelName.value, 'chat')
  usage.models.other.model.response_model_ids = ['chat', 'other']
  assert.equal(refs.displayModelName.value, '')
  usage.models.other.model.response_model_ids = ['chat']
  usage.models.second = { model: { configured_model_id: 'other' } }
  assert.equal(refs.displayModelName.value, '')
  props.run = null
  assert.equal(refs.displayModelName.value, '')
})
