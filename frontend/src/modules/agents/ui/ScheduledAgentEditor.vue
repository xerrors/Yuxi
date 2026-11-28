<script setup>
import { computed, nextTick, onMounted, reactive, ref, watch } from 'vue'

import { Check } from '@lucide/vue'
import ActionDropdown from '@/shared/ui/ActionDropdown.vue'
import ActionTrigger from '@/shared/ui/ActionTrigger.vue'

import ModelSelectorComponent from '@/modules/agents/ui/ModelSelectorComponent.vue'
import ProjectSelectionSection from '@/modules/projects/ui/ProjectSelectionSection.vue'
import ToolApprovalModeSelector from '@/modules/session/ui/ToolApprovalModeSelector.vue'
import { DEFAULT_TOOL_APPROVAL_MODE } from '@/modules/session'
import { AUTO_PROJECT_ID } from '@/modules/projects'
import {
  applyFrequencyChange,
  buildCronExpression,
  dayOptions,
  isFixedOffset,
  monthOptions,
  oneTimeScheduleAt,
  parseCronExpression,
  scheduleFrequencies,
  scheduleStatus,
  weekdayOptions
} from '@/modules/agents/model/scheduleFrequency'

const props = defineProps({
  job: { type: Object, default: null },
  agents: { type: Array, default: () => [] },
  saving: { type: Boolean, default: false },
  saveState: { type: String, default: 'idle' },
  error: { type: String, default: '' }
})
const emit = defineEmits(['change'])

const defaultSchedule = {
  frequency: 'daily',
  time: '09:00',
  weekdays: [1],
  dayOfMonth: 1,
  month: 1,
  cronExpression: '0 9 * * *'
}

const agentValues = computed(() => props.agents.map((agent) => agent.agent_id).filter(Boolean))
const browserTimezone = Intl.DateTimeFormat().resolvedOptions().timeZone || 'Asia/Shanghai'
const ended = computed(() => props.job && scheduleStatus(props.job) === 'ended')

function initialForm(job) {
  const { at, cron_expression: cron, target } = job ?? {}
  const schedule = cron ? parseCronExpression(cron) : defaultSchedule
  return {
    name: job?.name ?? '新建定时任务',
    prompt: job?.prompt || '',
    target: target ?? 'new',
    project_id: job?.project_id || '',
    agent_slug: job?.agent_slug || agentValues.value[0] || '',
    ...schedule,
    cronExpression:
      schedule?.cronExpression || buildCronExpression(schedule) || defaultSchedule.cronExpression,
    frequency: at ? 'once' : schedule.frequency,
    originalAt: at ?? null,
    atLocal: at?.slice(0, 19) ?? '',
    model_spec: job?.model_spec || '',
    timezone: job?.timezone || browserTimezone,
    tool_approval_mode: job?.tool_approval_mode || DEFAULT_TOOL_APPROVAL_MODE
  }
}

const form = reactive(initialForm(props.job))
const sessionBound = computed(() => form.target === 'this_session')
const scheduleTimezone = computed(() =>
  form.frequency === 'once' || !isFixedOffset(form.timezone) ? form.timezone : browserTimezone
)
const scheduledAt = computed(() => {
  if (form.frequency !== 'once') return null
  if (form.originalAt?.slice(0, 19) === form.atLocal) return form.originalAt
  return oneTimeScheduleAt(form.atLocal, scheduleTimezone.value)
})
const oneTimeError = computed(() => {
  if (form.frequency !== 'once') return ''
  if (!form.atLocal) return '请选择执行日期和时间'
  if (!scheduledAt.value) return '此时间在所选时区无效或重复，请选择其他时间'
  if (
    scheduledAt.value !== form.originalAt &&
    scheduledAt.value !== props.job?.at &&
    Date.parse(scheduledAt.value) <= Date.now()
  ) {
    return '请选择将来的执行日期和时间'
  }
  return ''
})
let hydrating = false
const nameInput = ref(null)
const agentDropdownOpen = ref(false)
const agentSearch = ref('')
const selectedAgentLabel = computed(() => {
  const agent = props.agents.find((item) => item.agent_id === form.agent_slug)
  return agent?.name || form.agent_slug || '选择智能体'
})
const filteredAgents = computed(() => {
  const query = agentSearch.value.trim().toLocaleLowerCase()
  return props.agents.filter((agent) =>
    [agent.name, agent.agent_id].some((value) =>
      String(value || '')
        .toLocaleLowerCase()
        .includes(query)
    )
  )
})

/** 选择任务智能体，不改变全局对话的智能体。 */
function selectAgent(agent) {
  form.agent_slug = agent.agent_id
  agentDropdownOpen.value = false
}

/** 打开配置时选中名称，方便直接改名。 */
function focusName() {
  nameInput.value?.focus({ preventScroll: true })
  nameInput.value?.select()
}

onMounted(async () => {
  await nextTick()
  focusName()
})

const daysInSelectedMonth = computed(() => {
  if (form.frequency !== 'yearly') return 31
  if (Number(form.month) === 2) return 28
  return [4, 6, 9, 11].includes(Number(form.month)) ? 30 : 31
})
const availableDayOptions = computed(() => dayOptions.slice(0, daysInSelectedMonth.value))

const saveLabel = computed(() => {
  if (!props.job && props.saveState === 'invalid') return '填写完整后自动创建'
  if (props.saveState === 'dirty') return '等待自动保存'
  if (props.saveState === 'saving' || props.saving) return '正在保存'
  if (props.saveState === 'saved') return '已自动保存'
  if (props.saveState === 'error') return '保存失败'
  if (props.saveState === 'invalid') return '补全必填项后自动保存'
  return props.job ? '修改会自动保存' : '填写完整后自动创建'
})

function validationMessage() {
  if (!form.name.trim()) return '请输入任务名称'
  if (!form.prompt.trim()) return '请输入任务指令'
  if (!form.project_id || form.project_id === AUTO_PROJECT_ID) return '请选择一个 Project'
  if (!form.agent_slug) return '请选择执行智能体'
  if (form.frequency === 'weekly' && !form.weekdays.length) return '请至少选择一个执行日'
  if (oneTimeError.value) return oneTimeError.value
  if (
    !['custom', 'once'].includes(form.frequency) &&
    !/^(?:[01]\d|2[0-3]):[0-5]\d$/.test(form.time)
  ) {
    return '请选择执行时间'
  }
  if (form.frequency === 'custom' && (form.cronExpression || '').trim().split(/\s+/).length !== 5) {
    return '请输入有效的五段 Cron 表达式'
  }
  return ''
}

function serializeForm() {
  return {
    name: form.name.trim(),
    prompt: form.prompt.trim(),
    project_id: form.project_id,
    agent_slug: form.agent_slug,
    cron_expression: buildCronExpression(form),
    at: scheduledAt.value,
    model_spec: form.model_spec,
    timezone: isFixedOffset(scheduleTimezone.value) ? null : scheduleTimezone.value,
    tool_approval_mode: form.tool_approval_mode,
    target: form.target
  }
}

let baseline = serializeForm()

function changePayload() {
  const error = validationMessage()
  return { error, payload: error ? null : serializeForm(), baseline }
}

function toggleWeekday(day) {
  const selected = new Set(form.weekdays)
  if (selected.has(day)) selected.delete(day)
  else selected.add(day)
  form.weekdays = [...selected].sort((left, right) => left - right)
}

watch(agentValues, (values) => {
  if (!form.agent_slug && values.length) form.agent_slug = values[0]
})

watch(daysInSelectedMonth, (days) => {
  if (form.dayOfMonth > days) form.dayOfMonth = days
})

watch(
  () => props.job?.id,
  async (jobId, previousJobId) => {
    if (jobId === previousJobId) return
    hydrating = true
    Object.assign(form, initialForm(props.job))
    baseline = serializeForm()
    await nextTick()
    hydrating = false
    if (previousJobId || !jobId) focusName()
  }
)

watch(
  form,
  () => {
    if (!hydrating) emit('change', changePayload())
  },
  { deep: true }
)

/** 切换频率并保留切换前的结构化 Cron。 */
function changeFrequency(frequency) {
  Object.assign(form, applyFrequencyChange(form, frequency))
}
</script>

<template>
  <section class="inline-editor" aria-label="任务配置">
    <div class="title-line">
      <input
        ref="nameInput"
        v-model="form.name"
        class="name-input"
        maxlength="255"
        aria-label="任务名称"
        placeholder="未命名任务"
      />
      <span class="save-state" :class="saveState">{{ saveLabel }}</span>
    </div>

    <label class="prompt-field">
      <span class="sr-only">任务指令</span>
      <textarea
        v-model="form.prompt"
        maxlength="32000"
        rows="4"
        placeholder="描述每次触发时智能体需要完成的工作"
      />
    </label>

    <p v-if="error" class="save-error" role="alert">{{ error }}</p>

    <section class="settings-section" aria-labelledby="context-settings-heading">
      <h3 id="context-settings-heading">详情</h3>
      <div class="settings-card">
        <div class="setting-row">
          <span>运行于</span>
          <div class="setting-control">
            <ActionDropdown
              v-model:open="agentDropdownOpen"
              v-model:search="agentSearch"
              search-placeholder="搜索智能体"
              :disabled="saving || sessionBound"
            >
              <template #trigger>
                <ActionTrigger
                  :label="selectedAgentLabel"
                  :open="agentDropdownOpen"
                  :disabled="saving || sessionBound"
                  aria-label="执行智能体"
                />
              </template>
              <div role="menu" aria-label="执行智能体">
                <button
                  v-for="agent in filteredAgents"
                  :key="agent.agent_id"
                  type="button"
                  role="menuitemradio"
                  :aria-checked="form.agent_slug === agent.agent_id"
                  :disabled="saving"
                  class="config-dropdown-item"
                  :class="{ selected: form.agent_slug === agent.agent_id }"
                  @click="selectAgent(agent)"
                >
                  <span class="config-dropdown-item-label">{{ agent.name || agent.agent_id }}</span>
                  <Check
                    v-if="form.agent_slug === agent.agent_id"
                    :size="14"
                    class="config-dropdown-item-check"
                  />
                </button>
                <p v-if="!filteredAgents.length" class="agent-empty" role="status">
                  {{ agentSearch.trim() ? '没有匹配的智能体' : '暂无可用智能体' }}
                </p>
              </div>
            </ActionDropdown>
          </div>
        </div>
        <div v-if="sessionBound" class="setting-row">
          <span>执行位置</span>
          <span class="setting-control">已绑定会话</span>
        </div>
        <label v-else class="setting-row">
          <span>执行位置</span>
          <span class="setting-control">
            <select v-model="form.target" aria-label="执行位置">
              <option value="new">每次新建会话</option>
              <option value="new_once">新建会话并复用</option>
            </select>
          </span>
        </label>
        <div class="setting-row">
          <span>Project</span>
          <div class="setting-control">
            <ProjectSelectionSection
              v-model="form.project_id"
              :disabled="saving || sessionBound"
              :allow-auto="false"
              eager-load
              aria-label="任务 Project"
            />
          </div>
        </div>
        <div class="setting-row">
          <span>模型</span>
          <div class="setting-control">
            <ModelSelectorComponent
              :model_spec="form.model_spec"
              clearable
              size="nano"
              display-name="mini"
              placeholder="跟随智能体模型"
              @select-model="(spec) => (form.model_spec = spec)"
            />
          </div>
        </div>
        <div class="setting-row">
          <span>工具审批</span>
          <div class="setting-control">
            <ToolApprovalModeSelector v-model="form.tool_approval_mode" />
          </div>
        </div>
      </div>
      <p v-if="form.tool_approval_mode === 'always_trust'" class="trust-warning">
        允许敏感工具无人值守执行，仅用于可信的智能体和 Project。
      </p>
    </section>

    <section class="settings-section" aria-labelledby="schedule-settings-heading">
      <h3 id="schedule-settings-heading">频率</h3>
      <div class="settings-card">
        <fieldset class="setting-row frequency-row">
          <legend class="sr-only">执行频率</legend>
          <div class="frequency-content">
            <span aria-hidden="true">频率</span>
            <div class="frequency-options">
              <label v-for="frequency in scheduleFrequencies" :key="frequency.value">
                <input
                  type="radio"
                  name="schedule-frequency"
                  :value="frequency.value"
                  :checked="form.frequency === frequency.value"
                  @change="changeFrequency(frequency.value)"
                />
                <span>{{ frequency.label }}</span>
              </label>
            </div>
          </div>
        </fieldset>
        <div v-if="form.frequency === 'weekly'" class="setting-row weekday-row">
          <span>执行日</span>
          <div class="weekday-options" aria-label="每周执行日">
            <button
              v-for="weekday in weekdayOptions"
              :key="weekday.value"
              type="button"
              :class="{ selected: form.weekdays.includes(weekday.value) }"
              :aria-pressed="form.weekdays.includes(weekday.value)"
              @click="toggleWeekday(weekday.value)"
            >
              {{ weekday.label }}
            </button>
          </div>
        </div>
        <div v-if="form.frequency === 'yearly'" class="setting-row">
          <span>月份</span>
          <div class="setting-control">
            <select v-model.number="form.month" aria-label="执行月份">
              <option v-for="month in monthOptions" :key="month.value" :value="month.value">
                {{ month.label }}
              </option>
            </select>
          </div>
        </div>
        <div v-if="['monthly', 'yearly'].includes(form.frequency)" class="setting-row">
          <span>日期</span>
          <div class="setting-control">
            <select v-model.number="form.dayOfMonth" aria-label="执行日期">
              <option v-for="day in availableDayOptions" :key="day.value" :value="day.value">
                {{ day.label }}
              </option>
            </select>
          </div>
        </div>
        <label class="setting-row">
          <span v-if="form.frequency === 'custom'">Cron</span>
          <span v-else-if="form.frequency === 'once'">日期和时间</span>
          <span v-else>时间</span>
          <input
            v-if="form.frequency === 'custom'"
            v-model="form.cronExpression"
            aria-label="Cron 表达式"
            placeholder="0 9 * * *"
          />
          <input
            v-else-if="form.frequency === 'once'"
            v-model="form.atLocal"
            type="datetime-local"
            step="1"
            aria-label="执行日期和时间"
            :aria-invalid="Boolean(form.atLocal && oneTimeError)"
            :aria-describedby="form.atLocal && oneTimeError ? 'schedule-time-error' : undefined"
          />
          <input v-else v-model="form.time" type="time" aria-label="执行时间" />
        </label>
        <div class="setting-row">
          <span>时区</span>
          <span class="setting-control">{{ scheduleTimezone }}</span>
        </div>
      </div>
      <p
        v-if="form.atLocal && oneTimeError"
        id="schedule-time-error"
        class="schedule-note schedule-time-error"
        role="alert"
      >
        {{ oneTimeError }}
      </p>
      <p v-if="ended" class="schedule-note">修改执行计划会重新安排任务。</p>
    </section>
  </section>
</template>

<style lang="less" scoped>
.inline-editor {
  min-width: 0;
  color: var(--gray-1000);
}

.title-line {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 6px 22px 6px;
}

.name-input {
  min-width: 0;
  padding: 0;
  border: 0;
  outline: 0;
  flex: 1;
  background: transparent;
  color: var(--gray-1000);
  font: inherit;
  font-size: 16px;
  font-weight: 600;
  letter-spacing: -0.01em;
  line-height: 24px;

  &:focus {
    box-shadow: 0 1px 0 var(--main-color);
  }
}

.save-state {
  color: var(--gray-400);
  font-size: 12px;
  white-space: nowrap;

  &.saving,
  &.dirty {
    color: var(--gray-600);
  }

  &.saved {
    color: var(--color-success-700);
  }

  &.error,
  &.invalid {
    color: var(--color-error-700);
  }
}

.prompt-field {
  display: block;
  padding: 10px 14px;
  border: 1px solid var(--gray-150);
  border-radius: 10px;
  margin: 8px 22px 18px;
  background: var(--gray-25);

  textarea {
    width: 100%;
    min-height: 72px;
    padding: 0;
    border: 0;
    outline: 0;
    background: transparent;
    color: var(--gray-800);
    font: inherit;
    font-size: 13px;
    line-height: 1.6;
    resize: vertical;

    &:focus {
      box-shadow: none;
    }
  }

  &:focus-within {
    border-color: var(--gray-300);
    box-shadow: 0 0 0 2px color-mix(in srgb, var(--main-color) 8%, transparent);
  }
}

.save-error {
  margin: 0 22px 8px;
  font-size: 12px;
  line-height: 18px;
  color: var(--color-error-700);
}

.trust-warning {
  padding: 0 2px;
  margin: 6px 0 0;
  color: var(--color-warning-900);
  font-size: 12px;
  line-height: 18px;
  text-align: right;
}

.schedule-note {
  margin: 6px 0 0;
  color: var(--gray-600);
  font-size: 12px;

  &.schedule-time-error {
    color: var(--color-error-700);
  }
}

.settings-section {
  padding: 0 22px 18px;

  h3 {
    margin: 0 0 6px;
    color: var(--gray-500);
    font-size: 11px;
    font-weight: 500;
  }
}

.settings-card {
  overflow: hidden;
  border: 1px solid var(--gray-150);
  border-radius: 10px;
  background: var(--gray-0);

  > .setting-row:last-child {
    border-bottom: 0;
  }
}

.setting-row {
  display: grid;
  min-height: 40px;
  margin: 0;
  padding: 5px 14px;
  border-bottom: 1px solid var(--gray-100);
  grid-template-columns: 110px minmax(0, 1fr);
  align-items: center;

  > span {
    color: var(--gray-600);
    font-size: 13px;
  }

  input,
  select {
    width: min(240px, 100%);
    height: 30px;
    padding: 0 8px;
    border: 1px solid transparent;
    border-radius: 5px;
    outline: none;
    background: transparent;
    color: var(--gray-900);
    font: inherit;
    font-size: 13px;
    justify-self: end;
    text-align: right;

    &:hover {
      background: var(--gray-50);
    }

    &:focus {
      border-color: var(--gray-200);
      background: var(--gray-0);
      box-shadow: 0 0 0 2px color-mix(in srgb, var(--main-color) 10%, transparent);
    }
  }

  select {
    cursor: pointer;
    text-align-last: right;
  }

  input[type='time'] {
    width: min(130px, 100%);
  }
}

.frequency-row {
  display: block;

  .frequency-content {
    display: grid;
    min-height: 30px;
    grid-template-columns: 110px minmax(0, 1fr);
    align-items: center;

    > span {
      color: var(--gray-600);
      font-size: 13px;
    }
  }

  min-inline-size: 0;
  border-top: 0;
  border-inline: 0;
}

.frequency-options {
  display: flex;
  flex-wrap: wrap;
  justify-content: flex-end;
  gap: 10px;

  label {
    display: inline-flex;
    color: var(--gray-700);
    cursor: pointer;
    font-size: 12px;
    align-items: center;
    gap: 3px;
  }

  input {
    width: auto;
    height: auto;
    padding: 0;
    accent-color: var(--main-color);
  }
}

.setting-control {
  display: flex;
  width: min(240px, 100%);
  min-width: 0;
  justify-self: end;
  justify-content: flex-end;
}

.weekday-options {
  display: flex;
  justify-content: flex-end;
  gap: 4px;

  button {
    width: 28px;
    height: 28px;
    padding: 0;
    border: 1px solid transparent;
    border-radius: 5px;
    background: transparent;
    color: var(--gray-500);
    font: inherit;
    font-size: 12px;
    cursor: pointer;

    &:hover {
      background: var(--gray-50);
      color: var(--gray-800);
    }

    &.selected {
      border-color: var(--gray-200);
      background: var(--gray-100);
      color: var(--gray-900);
    }
  }
}

.setting-control :deep(.config-dropdown-trigger) {
  height: 30px;
  max-width: 100%;
  padding: 0 8px;
  border-radius: 5px;
  color: var(--gray-900);
}

.setting-control :deep(.config-dropdown-text),
.setting-control :deep(.config-dropdown-chevron) {
  display: block;
}

.setting-control :deep(.collapse-label) {
  width: auto;
}

.setting-control :deep(.collapse-label .config-dropdown-compact-icon) {
  display: none;
}

.agent-empty {
  margin: 0;
  padding: 16px 12px;
  color: var(--gray-500);
  font-size: 12px;
  text-align: center;
}

.sr-only {
  position: absolute;
  width: 1px;
  height: 1px;
  padding: 0;
  margin: -1px;
  overflow: hidden;
  clip: rect(0, 0, 0, 0);
  white-space: nowrap;
  border: 0;
}

@media (max-width: 720px) {
  .title-line,
  .settings-section {
    padding-inline: 14px;
  }

  .prompt-field {
    margin-inline: 14px;
  }

  .save-error {
    margin-inline: 14px;
  }

  .title-line {
    align-items: flex-start;
    flex-direction: column;
    gap: 4px;
  }

  .name-input {
    width: 100%;
  }

  .setting-row,
  .frequency-row .frequency-content {
    grid-template-columns: 80px minmax(0, 1fr);
  }

  .weekday-options {
    flex-wrap: wrap;
  }

  .frequency-options {
    flex-wrap: wrap;
  }
}
</style>
