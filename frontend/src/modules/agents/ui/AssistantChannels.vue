<script setup>
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { ArrowUpRight, Bot, Copy } from '@lucide/vue'
import { createRetriableRequestIds, isUnknownRequestResult } from './scheduledAgentRequests'
import { assistantChannels } from '../model/assistantChannels'
import { agentApi } from '@/apis/agent_api'

defineEmits(['close'])
const requests = createRetriableRequestIds()
const panel = ref(null)
const channel = ref(assistantChannels[0])
const binding = ref(null)
const loaded = ref(false)
const busy = ref('')
const account = ref('')
const secret = ref('')
const error = ref('')
const notice = ref('')
const command = ref('')
const expires = ref(0)
const status = computed(() => {
  if (!binding.value) return '未绑定'
  if (binding.value.status === 'connected') return binding.value.paired ? '已连接' : '等待配对'
  return { offline: '等待连接', connecting: '连接中', retrying: '正在重连' }[binding.value.status] || '未连接'
})
let timer
let generation = 0

// 绑定、换码或自动配对时，原按钮会被禁用或移除。焦点落回页面会让弹窗收不到 Esc。
watch([busy, loaded, () => binding.value?.paired], () => {
  if (!busy.value && document.activeElement === document.body) panel.value?.focus({ preventScroll: true })
}, { flush: 'post' })

async function refresh() {
  const request = ++generation
  try {
    const result = await agentApi.getAssistantChannels()
    if (request !== generation) return
    binding.value = result.channels.find(item => item.provider === channel.value.key) || null
    if (binding.value?.paired || !binding.value) {
      command.value = ''
      notice.value = ''
    }
    loaded.value = true
    if (error.value === '连接状态读取失败') error.value = ''
  } catch {
    if (request === generation) error.value = '连接状态读取失败'
  }
}

function selectChannel(next) {
  channel.value = next
  loaded.value = false
  binding.value = null
  requests.complete('pair')
  requests.complete('bind')
  command.value = secret.value = account.value = notice.value = error.value = ''
  refresh()
}

async function run(action) {
  if (busy.value) return
  generation++
  busy.value = action
  error.value = notice.value = ''
  try {
    if (action === 'disconnect') {
      await agentApi.disconnectAssistantChannel(channel.value.key)
      binding.value = null
      command.value = ''
      account.value = ''
    } else {
      const result = action === 'pair'
        ? await agentApi.renewChannelPairing(channel.value.key, requests.get(action))
        : await agentApi.bindAssistantChannel(channel.value.key, { request_id: requests.get(action), account: account.value.trim(), secret: secret.value.trim() }, action === 'test')
      requests.complete(action)
      if (action === 'test') {
        notice.value = '应用凭据和机器人能力验证通过。收发权限将在配对时确认。'
        return
      }
      secret.value = ''
      command.value = result.command
      expires.value = Date.parse(result.expires_at)
      loaded.value = false
    }
    await refresh()
  } catch (e) {
    if (!isUnknownRequestResult(e)) requests.complete(action)
    error.value = e.message || '操作失败，请重试'
  } finally {
    busy.value = ''
  }
}

async function copy() {
  try {
    await navigator.clipboard.writeText(command.value)
    notice.value = '配对指令已复制'
  } catch {
    error.value = '请选中配对指令手动复制'
  }
}

onMounted(() => {
  refresh()
  timer = setInterval(() => {
    if (command.value && Date.now() >= expires.value) command.value = ''
    if (binding.value && !busy.value) refresh()
  }, 4000)
})
onUnmounted(() => {
  generation++
  clearInterval(timer)
})
</script>

<template>
  <a-modal open title="消息渠道" :width="510" :footer="null" :mask-closable="!busy" :closable="!busy" :keyboard="!busy" @cancel="$emit('close')">
    <section ref="panel" class="channel" tabindex="-1" aria-label="消息渠道设置">
      <header>
        <Bot :size="20" aria-hidden="true" />
        <strong v-if="assistantChannels.length === 1">{{ channel.name }}机器人</strong>
        <a-select v-else :value="channel.key" :disabled="!!busy" aria-label="消息平台"
          @change="key => selectChannel(assistantChannels.find(item => item.key === key))">
          <a-select-option v-for="item in assistantChannels" :key="item.key" :value="item.key">{{ item.name }}</a-select-option>
        </a-select>
        <span v-if="loaded" :class="{ online: binding?.status === 'connected' }">{{ status }}</span>
      </header>
      <p>配对后，你在{{ channel.name }}发给机器人的私聊文本会进入收件箱，助理默认在原私聊回复。你也可以请助理从网页主动发到此私聊。消息及送达状态可在主对话查看。</p>
      <p v-if="error" role="alert">{{ error }} <a-button v-if="!loaded" size="small" @click="refresh">重试</a-button></p>
      <a-spin v-if="!loaded && !error" />
      <template v-if="loaded">
        <template v-if="!binding">
          <div class="guide">
            <a :href="channel.consoleUrl" target="_blank" rel="noopener noreferrer">打开{{ channel.name }}开发者后台 <ArrowUpRight :size="14" /></a>
            <p>{{ channel.setup }}</p>
            <code v-for="permission in channel.permissions" :key="permission">{{ permission }}</code>
            <p>{{ channel.auth }}</p>
          </div>
          <label>{{ channel.accountLabel }}<a-input v-model:value="account" :disabled="!!busy" autocomplete="off" :placeholder="channel.accountHint" @input="notice = ''" /></label>
          <label>{{ channel.secretLabel }}<a-input-password v-model:value="secret" :disabled="!!busy" autocomplete="new-password" placeholder="输入应用密钥" @input="notice = ''" /></label>
          <footer>
            <a-button v-for="action in ['test', 'bind']" :key="action" :type="action === 'bind' ? 'primary' : 'default'" :loading="busy === action"
              :disabled="!!busy || !account.trim() || !secret.trim()" @click="run(action)">{{ action === 'test' ? '验证凭据' : '绑定机器人' }}</a-button>
          </footer>
        </template>
        <template v-else>
          <div class="identity">{{ channel.accountLabel }} <code>{{ binding.account }}</code></div>
          <p v-if="binding.delivery_error" role="alert">{{ binding.delivery_error }}</p>
          <template v-if="!binding.paired">
            <div class="guide">
              <a :href="channel.consoleUrl" target="_blank" rel="noopener noreferrer">配置事件订阅 <ArrowUpRight :size="14" /></a>
              <p>{{ channel.subscription }}</p>
            </div>
            <p>用你本人的{{ channel.name }}账号私聊机器人，发送以下指令。配对后可使用助理的全部权限，指令 10 分钟内有效，请勿分享。</p>
            <div v-if="command" class="command">
              <code>{{ command }}</code>
              <a-button type="text" aria-label="复制配对指令" @click="copy"><Copy :size="15" /></a-button>
            </div>
          </template>
          <p v-else>已与本人私聊配对。群聊和其他人的消息不会进入助理。</p>
          <footer>
            <a-popconfirm title="解绑后将停止收信并丢弃待发回复，已受理的任务会继续执行。" ok-text="解绑" cancel-text="取消" @confirm="run('disconnect')">
              <a-button danger :disabled="!!busy" :loading="busy === 'disconnect'">解绑</a-button>
            </a-popconfirm>
            <a-button v-if="!binding.paired" :disabled="!!busy" :loading="busy === 'pair'" @click="run('pair')">{{ command ? '更换配对码' : '生成配对码' }}</a-button>
          </footer>
        </template>
      </template>
      <p v-if="notice" class="online" role="status">{{ notice }}</p>
    </section>
  </a-modal>
</template>

<style scoped>
.channel { display: grid; gap: 16px; padding-top: 12px; font-size: 14px; color: var(--color-text); }
header, footer, a, .identity, .command { display: flex; align-items: center; gap: 8px; }
header { font-size: 16px; }
header span { margin-left: auto; font-size: 13px; color: var(--color-text-secondary); }
header svg, a, .online { color: var(--main-color); }
p { margin: 0; line-height: 1.65; color: var(--color-text-secondary); }
.guide { display: grid; gap: 6px; padding: 14px; background: var(--gray-50); border-radius: var(--radius-control); font-size: 13px; }
a { width: fit-content; gap: 3px; }
label { display: grid; gap: 6px; }
code { overflow-wrap: anywhere; user-select: all; }
.command { justify-content: space-between; padding: 6px 10px; background: var(--gray-50); border-radius: var(--radius-control); }
footer { justify-content: flex-end; }
[role="alert"] { color: var(--color-error-500); }
</style>
