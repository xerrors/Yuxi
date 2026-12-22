<template>
  <a-button size="small" @click="open = true">部门统计</a-button>
  <a-drawer v-model:open="open" title="部门活跃度" :width="640">
    <div class="filters">
      <a-segmented v-model:value="period" :options="periods" />
      <a-date-picker
        v-model:value="date"
        value-format="YYYY-MM-DD"
        :allow-clear="false"
        :disabled-date="isFuture"
        aria-label="选择统计周期内的日期"
      />
    </div>
    <p class="description">
      按当前部门统计，每人每个周期只计一次。主动发送的消息以系统接收时间为准，排队中、已取消或执行失败也计入。
      不含定时任务、会话协作和 API 密钥调用。全局图按会话更新时间统计。
    </p>

    <a-alert v-if="failed" type="error" message="部门统计加载失败" show-icon>
      <template #action>
        <a-button size="small" @click="retry++">重试</a-button>
      </template>
    </a-alert>
    <a-spin v-else-if="!stats" class="loading" />
    <template v-else>
      <div class="range">
        {{ stats.start_date }}
        <template v-if="stats.end_date !== stats.start_date">至 {{ stats.end_date }}</template>
        <span>（北京时间{{ period === 'week' ? '，周一至周日' : '' }}）</span>
      </div>
      <a-table
        row-key="department_id"
        size="small"
        :columns="columns"
        :data-source="stats.departments"
        :pagination="{ pageSize: 10, hideOnSinglePage: true, showSizeChanger: false }"
        :locale="{ emptyText: '暂无部门' }"
      />
    </template>
  </a-drawer>
</template>

<script setup>
import { onDeactivated, ref, watch } from 'vue'
import { dashboardApi } from '@/apis/dashboard_api'
import { formatDateTime } from '@/shared/lib/time'

const periods = [
  { label: '按日', value: 'day' },
  { label: '按周', value: 'week' },
  { label: '按月', value: 'month' }
]

const today = () => formatDateTime(Date.now(), 'YYYY-MM-DD')
const isFuture = (day) => day.format('YYYY-MM-DD') > today()
const open = ref(false)
const period = ref('day')
const date = ref(today())
const stats = ref(null)
const failed = ref(false)
const retry = ref(0)

const rate = (row) => (row.total_users ? row.active_users / row.total_users : -1)
const percent = new Intl.NumberFormat('zh-CN', { style: 'percent', maximumFractionDigits: 1 })
function formatRate({ record }) {
  if (!record.total_users) return '—'
  const value = rate(record)
  if (value > 0 && value < 0.001) return '<0.1%'
  if (value > 0.999 && value < 1) return '>99.9%'
  return percent.format(value)
}

const columns = [
  { title: '部门', dataIndex: 'department_name', width: '38%' },
  {
    title: '总人数',
    dataIndex: 'total_users',
    align: 'right',
    sorter: (a, b) => a.total_users - b.total_users
  },
  {
    title: '活跃人数',
    dataIndex: 'active_users',
    align: 'right',
    sorter: (a, b) => a.active_users - b.active_users
  },
  {
    title: '活跃率',
    key: 'rate',
    align: 'right',
    sorter: (a, b) => rate(a) - rate(b),
    customRender: formatRate
  }
]

onDeactivated(() => {
  open.value = false
})

watch([open, period, date, retry], async ([visible, unit, selected], _, onCleanup) => {
  stats.value = null
  failed.value = false
  if (!visible) return

  const controller = new AbortController()
  onCleanup(() => controller.abort())
  try {
    const result = await dashboardApi.getDepartmentActivity(unit, selected, controller.signal)
    if (!controller.signal.aborted) stats.value = result
  } catch {
    if (!controller.signal.aborted) failed.value = true
  }
})
</script>

<style scoped lang="less">
.filters {
  display: flex;
  align-items: center;
  gap: 12px;
}

.description {
  margin: 12px 0 20px;
  color: var(--gray-600);
  font-size: 13px;
  line-height: 1.65;
}

.range {
  margin-bottom: 10px;
  font-weight: 500;

  span {
    color: var(--gray-500);
    font-weight: 400;
  }
}

.loading {
  display: block;
  padding: 48px 0;
}
</style>
