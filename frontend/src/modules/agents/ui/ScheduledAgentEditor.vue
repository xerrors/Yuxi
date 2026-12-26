<script setup>
import { computed, nextTick, onMounted, reactive, ref, watch } from 'vue'

import { Check } from '@lucide/vue'
import ActionDropdown from '@/shared/ui/ActionDropdown.vue'
import ActionTrigger from '@/shared/ui/ActionTrigger.vue'

import ModelSelectorComponent from '@/modules/agents/ui/ModelSelectorComponent.vue'
import ScheduledAgentSelect from '@/modules/agents/ui/ScheduledAgentSelect.vue'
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
  actionBusy: { type: Boolean, default: false },
  hasUnconfirmedFields: { type: Boolean, default: false },
  error: { type: String, default: '' }
})
const emit = defineEmits(['save-script'])

const MAX_TRIGGER_COUNT = 2_147_483_647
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
    name: job?.name ?? '新建计划任务',
    checkScriptPath: job?.check_script_path ?? '',
    maxTriggerCount: job?.max_trigger_count ?? null,
    prompt: job?.prompt || '',
    target: target ?? 'new',
    project_id: job?.project_id || AUTO_PROJECT_ID,
    agent_slug: job?.agent_slug || agentValues.value[0] || '',
    ...schedule,
    cronExpression:
      schedule?.cronExpression || buildCronExpression(schedule) || defaultSchedule.cronExpression,
    frequency: at ? 'once' : schedule.frequency,
    originalAt: at ?? null,
    atLocal: at?.slice(0, 19) ?? '',
    originalEnd: job?.ends_at ?? null,
    endLocal: job?.ends_at?.slice(0, 19) ?? '',
    model_spec: job?.model_spec || '',
    timezone: job?.timezone || browserTimezone,
    tool_approval_mode: job?.tool_approval_mode || DEFAULT_TOOL_APPROVAL_MODE
  }
}

const form = reactive(initialForm(props.job))
const targetOptions = [
  { value: 'new', label: '每次新建会话' },
  { value: 'new_once', label: '新建会话并复用' }
]
const sessionBound = computed(() => form.target === 'this_session')
const scheduleTimezone = computed(() =>
  form.frequency === 'once' || !isFixedOffset(form.timezone) ? form.timezone : browserTimezone
)
const scheduledAt = computed(() => {
  if (form.frequency !== 'once') return null
  if (form.originalAt?.slice(0, 19) === form.atLocal) return form.originalAt
  return oneTimeScheduleAt(form.atLocal, scheduleTimezone.value)
})
const endsAt = computed(() => {
  if (!form.endLocal) return null
  if (form.originalEnd?.slice(0, 19) === form.endLocal) return form.originalEnd
  return oneTimeScheduleAt(form.endLocal, scheduleTimezone.value)
})
const deadlineError = computed(() => {
  if (!form.endLocal) return ''
  if (!endsAt.value) return '请选择当前时区内有效且唯一的结束时间'
  if (scheduledAt.value && Date.parse(endsAt.value) <= Date.parse(scheduledAt.value)) {
    return '结束时间须晚于单次执行时间'
  }
  if (endsAt.value !== form.originalEnd && Date.parse(endsAt.value) <= Date.now()) {
    return '请选择将来的结束时间'
  }
  return ''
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
const nameInput = ref(null)
const agentDropdownOpen = ref(false)
const agentSearch = ref('')
const selectedAgent = computed(() => props.agents.find((item) => item.agent_id === form.agent_slug))
// 助理不在普通智能体目录中，已绑定的计划以服务端返回的身份为准。
const assistantPlan = computed(() => props.job?.agent_slug === form.agent_slug && props.job.is_assistant === true)
const selectedAgentLabel = computed(() => assistantPlan.value
  ? props.job?.agent_name || selectedAgent.value?.name || '助理'
  : selectedAgent.value?.name || form.agent_slug || '选择智能体')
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
  // 改用普通智能体时，不沿用助理固定的完全授权。
  if (assistantPlan.value && form.agent_slug !== agent.agent_id) form.tool_approval_mode = 'default'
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

const editor = ref(null)
const showErrors = ref(false)
const checkScriptPath = computed(() => form.checkScriptPath.trim() || null)

const errors = computed(() => {
  const result = {}
  if (!form.name.trim()) result.name = '请输入任务名称'
  if (!form.prompt.trim()) result.prompt = '请输入任务描述'
  if (!form.agent_slug) result.agent = '请选择执行智能体'

  const path = checkScriptPath.value
  if (
    path &&
    (!path.endsWith('.sh') ||
      path.split('/').some((part) => !part || part === '.' || part === '..') ||
      /[\\:]/.test(path) ||
      path.includes('\0'))
  ) {
    result.checkScriptPath = '请输入个人空间内的相对 .sh 路径'
  }

  const triggerLimit = form.maxTriggerCount
  if (
    triggerLimit != null &&
    (!Number.isInteger(triggerLimit) || triggerLimit < 1 || triggerLimit > MAX_TRIGGER_COUNT)
  ) {
    result.maxTriggerCount = '最大执行次数须为正整数'
  }
  if (form.frequency === 'weekly' && !form.weekdays.length) result.weekdays = '请至少选择一个执行日'
  if (form.frequency === 'once' && oneTimeError.value) result.time = oneTimeError.value
  if (!['custom', 'once'].includes(form.frequency) && !/^(?:[01]\d|2[0-3]):[0-5]\d$/.test(form.time)) {
    result.time = '请选择执行时间'
  }
  if (form.frequency === 'custom' && form.cronExpression.trim().split(/\s+/).length !== 5) {
    result.time = '请输入有效的五段 Cron 表达式'
  }
  if (deadlineError.value) result.deadline = deadlineError.value
  return result
})

const visibleErrors = computed(() => {
  if (showErrors.value) return errors.value
  const messages = {}
  if (form.endLocal && errors.value.deadline) messages.deadline = errors.value.deadline
  if (form.frequency === 'once' && form.atLocal && errors.value.time) {
    messages.time = errors.value.time
  }
  return messages
})

/** 保存时返回快照与基线，或定位第一个待修正字段。 */
async function validatedChanges() {
  const firstField = Object.keys(errors.value)[0]
  if (!firstField) return { payload: serializeForm(), baseline }
  showErrors.value = true
  await nextTick()
  const target = editor.value?.querySelector(`[data-plan-field="${firstField}"]`)
  const control = target?.matches('input, textarea, button') ? target : target?.querySelector('input, button')
  control?.focus()
  return null
}

function serializeForm() {
  return {
    name: form.name.trim(),
    prompt: form.prompt.trim(),
    project_id: form.project_id === AUTO_PROJECT_ID ? null : form.project_id,
    agent_slug: form.agent_slug,
    check_script_path: checkScriptPath.value,
    max_trigger_count: form.maxTriggerCount,
    cron_expression: buildCronExpression(form),
    at: scheduledAt.value,
    ends_at: endsAt.value,
    model_spec: form.model_spec,
    timezone: isFixedOffset(scheduleTimezone.value) ? null : scheduleTimezone.value,
    tool_approval_mode: form.tool_approval_mode,
    target: form.target
  }
}

let baseline = serializeForm()
const baselineSnapshot = ref(draftSnapshot())
const dirty = computed(() => draftSnapshot() !== baselineSnapshot.value)

/** 未通过校验的时间也属于草稿，避免刷新时因序列化结果相同而丢失。 */
function draftSnapshot() {
  return JSON.stringify({
    ...serializeForm(),
    invalidTime: errors.value.time && (form.frequency === 'once' ? form.atLocal : form.time),
    invalidEnd: errors.value.deadline && form.endLocal,
    invalidWeekdays: Boolean(errors.value.weekdays)
  })
}

/** 用已持久化的回执更新表单及其比较基线。 */
function resetForm(job) {
  Object.assign(form, initialForm(job))
  baseline = serializeForm()
  baselineSnapshot.value = draftSnapshot()
  showErrors.value = false
}

defineExpose({ validatedChanges, checkScriptPath, dirty, resetForm })

function toggleWeekday(day) {
  const selected = new Set(form.weekdays)
  if (selected.has(day)) selected.delete(day)
  else selected.add(day)
  form.weekdays = [...selected].sort((left, right) => left - right)
}

watch(agentValues, (values) => {
  if (props.job || form.agent_slug || !values.length) return
  if (dirty.value) form.agent_slug = values[0]
  else resetForm(null)
})

watch(daysInSelectedMonth, (days) => {
  if (form.dayOfMonth > days) form.dayOfMonth = days
})

watch(() => props.job, (job) => {
  if (!dirty.value && !props.saving && !props.hasUnconfirmedFields) resetForm(job)
})

/** 切换频率并保留切换前的结构化 Cron。 */
function changeFrequency(frequency) {
  Object.assign(form, applyFrequencyChange(form, frequency))
}
</script>

<template>
  <section ref="editor" class="inline-editor" aria-label="任务配置">
    <div class="title-line">
      <input
        ref="nameInput"
        v-model="form.name"
        class="name-input"
        maxlength="255"
        aria-label="任务名称"
        data-plan-field="name"
        :aria-invalid="Boolean(visibleErrors.name)"
        placeholder="未命名任务"
      />
    </div>

    <div v-if="showErrors && Object.keys(visibleErrors).length" class="validation-summary" role="alert">
      <strong>请检查以下字段</strong>
      <ul><li v-for="(text, field) in visibleErrors" :key="field">{{ text }}</li></ul>
    </div>

    <label class="prompt-field">
      <span class="prompt-label">任务描述 <small>必填</small></span>
      <textarea
        v-model="form.prompt"
        aria-label="任务描述"
        aria-required="true"
        data-plan-field="prompt"
        :aria-invalid="Boolean(visibleErrors.prompt)"
        maxlength="32000"
        rows="3"
        placeholder="描述每次触发时智能体需要完成的工作"
      />
    </label>

    <p v-if="error" class="save-error" role="alert">{{ error }}</p>

    <section class="settings-section" aria-labelledby="context-settings-heading">
      <h3 id="context-settings-heading">运行设置</h3>
      <div class="settings-card">
        <div class="setting-row">
          <span>运行于</span>
          <div class="setting-control" data-plan-field="agent">
            <ActionDropdown
              v-model:open="agentDropdownOpen"
              v-model:search="agentSearch"
              align="end"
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
        <div v-else class="setting-row">
          <label for="plan-target">执行位置</label>
          <ScheduledAgentSelect id="plan-target" v-model:value="form.target" :options="targetOptions" />
        </div>
        <div class="setting-row">
          <span>项目 <small>选填</small></span>
          <div class="setting-control">
            <ProjectSelectionSection
              v-model="form.project_id"
              dropdown-align="end"
              :disabled="saving || sessionBound"
              auto-label="不使用项目"
              auto-hint="由任务会话自动创建独立工作目录"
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
              dropdown-align="end"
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
          <span v-if="assistantPlan" class="setting-control">完全信任（助理固定）</span>
          <div v-else class="setting-control">
            <ToolApprovalModeSelector v-model="form.tool_approval_mode" dropdown-align="end" />
          </div>
        </div>
      </div>
    </section>

    <section class="settings-section trigger-settings" aria-labelledby="schedule-settings-heading">
      <h3 id="schedule-settings-heading">触发条件</h3>
      <div class="settings-card">
        <div class="setting-row">
          <span id="plan-frequency">频率</span>
          <a-radio-group
            :value="form.frequency"
            :options="scheduleFrequencies"
            class="choice-group"
            name="schedule-frequency"
            role="radiogroup"
            aria-labelledby="plan-frequency"
            @update:value="changeFrequency"
          />
        </div>
        <div v-if="form.frequency === 'weekly'" class="setting-row weekday-row" data-plan-field="weekdays">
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
          <label for="plan-month">月份</label>
          <ScheduledAgentSelect id="plan-month" v-model:value="form.month" :options="monthOptions" />
        </div>
        <div v-if="['monthly', 'yearly'].includes(form.frequency)" class="setting-row">
          <label for="plan-day">日期</label>
          <ScheduledAgentSelect id="plan-day" v-model:value="form.dayOfMonth" :options="availableDayOptions" />
        </div>
        <div class="setting-row">
          <label for="plan-time">
            {{ form.frequency === 'custom' ? 'Cron' : form.frequency === 'once' ? '日期和时间' : '时间' }}
          </label>
          <a-input
            v-if="form.frequency === 'custom'"
            id="plan-time"
            v-model:value="form.cronExpression"
            class="plan-control"
            aria-label="Cron 表达式"
            data-plan-field="time"
            :status="visibleErrors.time ? 'error' : undefined"
            :aria-invalid="Boolean(visibleErrors.time)"
            placeholder="0 9 * * *"
          />
          <a-input
            v-else-if="form.frequency === 'once'"
            id="plan-time"
            v-model:value="form.atLocal"
            class="plan-control"
            type="datetime-local"
            step="1"
            aria-label="执行日期和时间"
            data-plan-field="time"
            :status="visibleErrors.time ? 'error' : undefined"
            :aria-invalid="Boolean(visibleErrors.time)"
          />
          <a-input
            v-else
            id="plan-time"
            v-model:value="form.time"
            class="plan-control"
            type="time"
            aria-label="执行时间"
            data-plan-field="time"
            :status="visibleErrors.time ? 'error' : undefined"
            :aria-invalid="Boolean(visibleErrors.time)"
          />
        </div>
        <div class="setting-row">
          <label for="plan-check-script">检查脚本 <small>选填</small></label>
          <a-input
            id="plan-check-script"
            v-model:value="form.checkScriptPath"
            class="plan-control"
            placeholder="agents/tasks/check.sh"
            :maxlength="1024"
            data-plan-field="checkScriptPath"
            :status="visibleErrors.checkScriptPath ? 'error' : undefined"
            :aria-invalid="Boolean(visibleErrors.checkScriptPath)"
          />
        </div>
        <div class="setting-row" data-plan-field="maxTriggerCount">
          <label for="plan-max-trigger-count">最大执行次数 <small>选填</small></label>
          <a-input-number
            id="plan-max-trigger-count"
            v-model:value="form.maxTriggerCount"
            class="plan-control"
            inputmode="numeric"
            placeholder="不限次数"
            :min="1"
            :max="MAX_TRIGGER_COUNT"
            :controls="false"
            :status="visibleErrors.maxTriggerCount ? 'error' : undefined"
            :aria-invalid="Boolean(visibleErrors.maxTriggerCount)"
            aria-describedby="plan-execution-count-help"
          />
        </div>
        <div class="setting-row">
          <label for="plan-deadline">结束时间 <small>选填</small></label>
          <a-input
            id="plan-deadline"
            v-model:value="form.endLocal"
            class="plan-control"
            type="datetime-local"
            step="1"
            aria-label="结束时间"
            data-plan-field="deadline"
            :status="visibleErrors.deadline ? 'error' : undefined"
            :aria-invalid="Boolean(visibleErrors.deadline)"
          />
        </div>
        <div class="setting-row">
          <span>时区</span>
          <span class="setting-control">{{ scheduleTimezone }}</span>
        </div>
      </div>
      <p v-if="!showErrors && visibleErrors.deadline" class="schedule-note schedule-time-error" role="status">
        {{ visibleErrors.deadline }}
      </p>
      <p id="plan-execution-count-help" class="schedule-note">
        每次触发计 1 次。配置检查脚本后，仅检查成功且有输出时触发。
      </p>
      <p v-if="job?.trigger_count" class="schedule-note">已触发 {{ job.trigger_count }} 次。</p>
      <p v-if="job?.check_error" class="schedule-note schedule-time-error" role="status">
        {{ job.check_error }}
      </p>
      <a-button
        v-if="job?.check_script_path && checkScriptPath === job.check_script_path"
        type="link"
        size="small"
        :disabled="actionBusy"
        @click="emit('save-script')"
      >
        重新保存脚本
      </a-button>
      <p v-if="!showErrors && visibleErrors.time" class="schedule-note schedule-time-error" role="status">
        {{ visibleErrors.time }}
      </p>
      <p v-if="ended" class="schedule-note">可调整计划时间、截止时间或最大执行次数。</p>
    </section>
  </section>
</template>

<style lang="less" scoped>
.inline-editor {
  :is(input, textarea)[aria-invalid='true'] {
    border-color: var(--color-error-700);
  }

  .prompt-field:has([aria-invalid='true']) {
    border-color: var(--color-error-700);
  }

  width: 100%;
  max-width: 820px;
  min-width: 0;
  margin-inline: auto;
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

.validation-summary {
  margin: 8px 22px;
  padding: 10px 14px;
  border-radius: 8px;
  background: var(--color-error-50);
  color: var(--color-error-700);
  font-size: 12px;

  ul {
    margin: 4px 0 0;
    padding-inline-start: 18px;
  }
}

.prompt-label {
  display: block;
  margin-bottom: 6px;
  color: var(--gray-800);
  font-size: 13px;
  font-weight: 500;

  small {
    margin-inline-start: 4px;
    color: var(--gray-600);
    font-size: 11px;
    font-weight: 400;
  }
}

.prompt-field {
  display: block;
  padding: 12px 14px;
  border: 1px solid var(--gray-150);
  border-radius: 10px;
  margin: 8px 22px 18px;
  background: var(--gray-0);

  textarea {
    width: 100%;
    min-height: 64px;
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
    margin: 0 0 8px;
    color: var(--gray-800);
    font-size: 13px;
    font-weight: 600;
  }
}

.settings-card {
  --control-value-inset: 27px;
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

  > span:not(.setting-control),
  > label {
    color: var(--gray-600);
    font-size: 13px;
  }

  small {
    margin-inline-start: 4px;
    color: var(--gray-500);
    font-size: 11px;
  }
}

.plan-control {
  width: min(240px, 100%);
  min-width: 0;
  justify-self: end;

  :deep(.ant-select-arrow) {
    inset-inline-end: 8px;
    color: var(--gray-900);
  }

  :deep(.ant-select-selector) {
    padding-inline-end: 8px;
  }

  :deep(.ant-select-selection-item) {
    text-align: end;
  }

  &:not(:focus-within, .ant-select-open, .ant-input-status-error, .ant-input-number-status-error) {
    border-color: transparent;

    :deep(.ant-select-selector) {
      border-color: transparent;
      background: transparent;
    }

    &:hover {
      background: var(--gray-50);
    }
  }

  &.ant-input:not([type='time'], [type='datetime-local']),
  :deep(.ant-input-number-input) {
    padding-inline-end: var(--control-value-inset);
    text-align: end;
  }

  &[type='time'],
  &[type='datetime-local'] {
    padding-inline-end: 5px;
    text-align: end;

    &::-webkit-datetime-edit {
      text-align: end;
    }
  }
}

.choice-group {
  display: flex;
  flex-wrap: wrap;
  justify-content: flex-end;
  gap: 4px 8px;
  padding-inline-end: calc(var(--control-value-inset) - 8px);

  :deep(label) {
    margin-inline: 0;
    font-size: 12px;
  }
}

.setting-control {
  display: flex;
  width: min(240px, 100%);
  min-width: 0;
  justify-self: end;
  justify-content: flex-end;
}

span.setting-control {
  padding-inline-end: var(--control-value-inset);
  color: var(--gray-1000);
  font-size: 13px;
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

// 模型清空按钮占用行尾留白，已选模型的箭头仍与其他选择器对齐。
.setting-control :deep(.action-trigger-shell:has(.model-clear-btn)) {
  .config-dropdown-trigger {
    padding-inline-end: 0;
  }

  .action-trigger-actions {
    margin-inline-end: -12px;
    padding-inline-end: 0;
  }

  .model-clear-btn {
    margin-inline-start: 0;
  }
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

@media (max-width: 720px) {
  .trigger-settings {
    .setting-row {
      grid-template-columns: minmax(0, 1fr);
      gap: 4px;
      padding-block: 8px;
    }

    .plan-control {
      width: 100%;
    }

    .choice-group,
    .weekday-options {
      justify-content: flex-start;
      padding-inline-end: 0;
    }
  }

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

  .setting-row {
    grid-template-columns: 80px minmax(0, 1fr);
  }

  .weekday-options {
    flex-wrap: wrap;
  }
}
</style>
