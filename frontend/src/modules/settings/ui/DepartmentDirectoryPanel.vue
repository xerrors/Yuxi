<template>
  <aside class="department-directory" aria-label="部门">
    <div class="department-directory-header">
      <span class="department-directory-title">部门</span>
      <a-tooltip title="添加部门">
        <a-button
          type="text"
          size="small"
          class="lucide-icon-btn"
          aria-label="添加部门"
          @click="showAddDepartmentModal"
        >
          <template #icon><Plus :size="14" /></template>
        </a-button>
      </a-tooltip>
    </div>

    <a-input
      v-if="departments.length > 8 || keyword"
      v-model:value="keyword"
      aria-label="搜索部门"
      class="department-directory-search"
      size="small"
      placeholder="搜索部门"
      allow-clear
    >
      <template #prefix><Search :size="14" /></template>
    </a-input>

    <ul class="department-directory-list">
      <li class="department-item-row">
        <button
          type="button"
          class="department-item"
          :aria-pressed="selectedDepartmentId === null"
          @click="emit('select', null)"
        >
          <Users :size="14" />
          <span class="department-item-name">全部用户</span>
        </button>
      </li>
      <li v-for="department in visibleDepartments" :key="department.id" class="department-item-row">
        <button
          type="button"
          class="department-item"
          :aria-pressed="selectedDepartmentId === department.id"
          :aria-describedby="`department-count-${department.id}`"
          :disabled="!selectable"
          :title="selectable ? department.name : 'APP 终端用户不归属部门'"
          @click="emit('select', department.id)"
        >
          <Building2 :size="14" />
          <span class="department-item-name">{{ department.name }}</span>
        </button>
        <div class="department-item-meta">
          <span :id="`department-count-${department.id}`" class="department-item-count">
            {{ department.user_count ?? 0 }}
          </span>
          <ActionDropdown
            :open="openDepartmentMenuId === department.id"
            align="end"
            :width="124"
            @update:open="setDepartmentMenuOpen(department.id, $event)"
          >
            <template #trigger="{ open }">
              <a-button
                type="text"
                size="small"
                class="department-menu-button yuxi-table-action lucide-icon-btn"
                :aria-label="`${department.name}操作`"
                aria-haspopup="menu"
                :aria-expanded="open"
                @keydown.down.prevent="$event.currentTarget.click()"
              >
                <template #icon><Ellipsis :size="16" /></template>
              </a-button>
            </template>
            <template #default="{ closeAndFocus }">
              <div
                role="menu"
                :aria-label="`${department.name}操作`"
                @keydown.up.prevent="moveDepartmentMenuFocus"
                @keydown.down.prevent="moveDepartmentMenuFocus"
                @keydown.tab="closeAndFocus"
              >
                <button
                  type="button"
                  role="menuitem"
                  class="config-dropdown-item"
                  @click="closeAndFocus(); showEditDepartmentModal(department)"
                >
                  <SquarePen :size="14" aria-hidden="true" />
                  编辑部门
                </button>
                <button
                  type="button"
                  role="menuitem"
                  class="config-dropdown-item department-delete-action"
                  :disabled="isDeleteDisabled(department)"
                  :title="isDeleteDisabled(department) ? '默认部门不可删除' : undefined"
                  @click="closeAndFocus(); confirmDeleteDepartment(department)"
                >
                  <Trash2 :size="14" aria-hidden="true" />
                  删除部门
                </button>
              </div>
            </template>
          </ActionDropdown>
        </div>
      </li>
    </ul>

    <div v-if="loading" class="department-directory-empty" role="status">正在读取部门…</div>
    <div v-else-if="loadFailed" class="department-directory-empty" role="status">获取部门列表失败</div>
    <div v-else-if="departments.length && !visibleDepartments.length" class="department-directory-empty">
      没有匹配的部门
    </div>
    <div v-else-if="!departments.length" class="department-directory-empty">暂无部门</div>

    <!-- 部门表单模态框 -->
    <a-modal
      v-model:open="form.visible"
      :title="form.editMode ? '编辑部门' : '添加部门'"
      :confirm-loading="form.submitting"
      :mask-closable="false"
      width="520px"
      @ok="handleSubmit"
      @cancel="form.visible = false"
    >
      <a-form layout="vertical" autocomplete="off">
        <a-form-item label="部门名称" required>
          <a-input v-model:value="form.name" placeholder="请输入部门名称" size="large" :maxlength="50" />
        </a-form-item>

        <a-form-item label="部门描述">
          <a-textarea
            v-model:value="form.description"
            placeholder="请输入部门描述（可选）"
            :rows="3"
            :maxlength="255"
            show-count
          />
        </a-form-item>

        <template v-if="!form.editMode">
          <a-divider />
          <p class="admin-section-hint">创建部门时必须同时创建管理员，该管理员将负责管理本部门用户</p>

          <a-form-item label="管理员UID" required>
            <a-input
              v-model:value="form.adminUid"
              placeholder="请输入管理员UID（3-20位字母/数字/下划线）"
              size="large"
              name="new-department-admin-uid"
              autocomplete="off"
              @blur="checkAdminUid"
            />
            <div v-if="form.uidError" class="yuxi-form-error">{{ form.uidError }}</div>
            <div v-else class="yuxi-form-help">此 UID 将用于登录</div>
          </a-form-item>

          <a-form-item label="密码" required>
            <a-input-password
              v-model:value="form.adminPassword"
              :placeholder="`请输入管理员密码（至少 ${MIN_PASSWORD_LENGTH} 位）`"
              size="large"
              :minlength="MIN_PASSWORD_LENGTH"
              name="new-department-admin-password"
              autocomplete="new-password"
            />
          </a-form-item>

          <a-form-item label="确认密码" required>
            <a-input-password
              v-model:value="form.adminConfirmPassword"
              placeholder="请再次输入密码"
              size="large"
              :minlength="MIN_PASSWORD_LENGTH"
              name="new-department-admin-password-confirmation"
              autocomplete="new-password"
            />
          </a-form-item>

          <a-form-item label="手机号（可选）">
            <a-input
              v-model:value="form.adminPhone"
              placeholder="请输入手机号（可用于登录）"
              size="large"
              :maxlength="11"
            />
            <div v-if="form.phoneError" class="yuxi-form-error">{{ form.phoneError }}</div>
          </a-form-item>
        </template>
      </a-form>
    </a-modal>
  </aside>
</template>

<script setup>
import { computed, reactive, ref, watch } from 'vue'
import { message, Modal, notification } from 'ant-design-vue'
import { authApi, departmentApi } from '@/apis'
import { Building2, Ellipsis, Plus, Search, SquarePen, Trash2, Users } from '@lucide/vue'
import { isPasswordLongEnough, MIN_PASSWORD_LENGTH } from '@/modules/identity'
import ActionDropdown from '@/shared/ui/ActionDropdown.vue'

const props = defineProps({
  departments: { type: Array, default: () => [] },
  selectedDepartmentId: { type: Number, default: null },
  selectable: { type: Boolean, default: true },
  loading: { type: Boolean, default: false },
  loadFailed: { type: Boolean, default: false }
})

const emit = defineEmits(['select', 'refresh'])

const keyword = ref('')
const openDepartmentMenuId = ref(null)
const visibleDepartments = computed(() => {
  const trimmed = keyword.value.trim().toLowerCase()
  if (!trimmed) return props.departments
  return props.departments.filter((department) => department.name.toLowerCase().includes(trimmed))
})

/** 默认部门接收被删除部门的成员，始终禁止删除。 */
const isDeleteDisabled = (department) => department.id === 1

/** 同一时间只打开一个部门的操作菜单。 */
function setDepartmentMenuOpen(departmentId, open) {
  if (open) openDepartmentMenuId.value = departmentId
  else if (openDepartmentMenuId.value === departmentId) openDepartmentMenuId.value = null
}

/** 在可用的部门操作之间移动焦点。 */
function moveDepartmentMenuFocus(event) {
  const items = [...event.currentTarget.querySelectorAll('button:not(:disabled)')]
  const current = items.indexOf(document.activeElement)
  const step = event.key === 'ArrowUp' ? -1 : 1
  items[(current + step + items.length) % items.length]?.focus()
}

const form = reactive({
  visible: false,
  submitting: false,
  editMode: false,
  editDepartmentId: null,
  name: '',
  description: '',
  adminUid: '',
  adminPassword: '',
  adminConfirmPassword: '',
  adminPhone: '',
  uidError: '',
  phoneError: ''
})

const showAddDepartmentModal = () => {
  Object.assign(form, {
    editMode: false,
    editDepartmentId: null,
    name: '',
    description: '',
    adminUid: '',
    adminPassword: '',
    adminConfirmPassword: '',
    adminPhone: '',
    uidError: '',
    phoneError: ''
  })
  form.visible = true
}

const showEditDepartmentModal = (department) => {
  Object.assign(form, {
    editMode: true,
    editDepartmentId: department.id,
    name: department.name,
    description: department.description || '',
    adminUid: '',
    adminPassword: '',
    adminConfirmPassword: '',
    adminPhone: '',
    uidError: '',
    phoneError: ''
  })
  form.visible = true
}

watch(
  () => form.adminPhone,
  (phone) => {
    form.phoneError = phone && !/^1[3-9]\d{9}$/.test(phone) ? '请输入正确的手机号格式' : ''
  }
)

const checkAdminUid = async () => {
  const adminUid = form.adminUid.trim()
  form.uidError = ''
  if (!adminUid) return

  if (!/^[a-zA-Z0-9_]+$/.test(adminUid)) {
    form.uidError = 'UID只能包含字母、数字和下划线'
    return
  }
  if (adminUid.length < 3 || adminUid.length > 20) {
    form.uidError = 'UID长度必须在3-20个字符之间'
    return
  }

  try {
    const result = await authApi.checkUid(adminUid)
    if (adminUid === form.adminUid.trim() && !result.is_available) form.uidError = '该UID已被使用'
  } catch (error) {
    console.error('检查UID失败:', error)
  }
}

const handleSubmit = async () => {
  const name = form.name.trim()
  if (!name) {
    notification.error({ message: '部门名称不能为空' })
    return
  }
  if (name.length < 2) {
    notification.error({ message: '部门名称至少2个字符' })
    return
  }

  if (!form.editMode) {
    const adminUid = form.adminUid.trim()
    if (!adminUid) {
      notification.error({ message: '请输入管理员UID' })
      return
    }
    if (!/^[a-zA-Z0-9_]+$/.test(adminUid) || adminUid.length < 3 || adminUid.length > 20) {
      notification.error({ message: '管理员UID格式错误' })
      return
    }
    if (form.uidError) {
      notification.error({ message: '管理员UID已存在或格式错误' })
      return
    }
    if (!form.adminPassword) {
      notification.error({ message: '请输入管理员密码' })
      return
    }
    if (!isPasswordLongEnough(form.adminPassword)) {
      notification.error({ message: `密码至少需要 ${MIN_PASSWORD_LENGTH} 个字符` })
      return
    }
    if (form.adminPassword !== form.adminConfirmPassword) {
      notification.error({ message: '两次输入的密码不一致' })
      return
    }
    if (form.phoneError) {
      notification.error({ message: '请输入正确的手机号格式' })
      return
    }
  }

  form.submitting = true
  try {
    if (form.editMode) {
      await departmentApi.updateDepartment(form.editDepartmentId, {
        name,
        description: form.description.trim()
      })
      message.success('部门更新成功')
    } else {
      await departmentApi.createDepartment({
        name,
        description: form.description.trim() || undefined,
        admin_uid: form.adminUid.trim(),
        admin_password: form.adminPassword,
        admin_phone: form.adminPhone || undefined
      })
      message.success(`部门创建成功，管理员 "${form.adminUid.trim()}" 已创建`)
    }
    form.visible = false
    emit('refresh')
  } catch (error) {
    console.error('部门操作失败:', error)
    notification.error({ message: '操作失败', description: error.message || '请稍后重试' })
  } finally {
    form.submitting = false
  }
}

const confirmDeleteDepartment = (department) => {
  Modal.confirm({
    title: '确认删除部门',
    content: `确定要删除部门 "${department.name}" 吗？此操作不可撤销。该部门下的用户会被迁移到默认部门，部门级配置和部门 API Key 会一并清理。`,
    okText: '删除',
    okType: 'danger',
    cancelText: '取消',
    async onOk() {
      try {
        await departmentApi.deleteDepartment(department.id)
        message.success('部门删除成功')
        emit('refresh')
      } catch (error) {
        console.error('删除部门失败:', error)
        message.error(`删除失败，${error.message || '请稍后重试'}`)
      }
    }
  })
}
</script>

<style lang="less" scoped>
.department-directory {
  display: flex;
  flex-direction: column;
  gap: 8px;
  flex: 0 0 240px;
  width: 240px;
  padding: 12px;
  border: 1px solid var(--gray-150);
  border-radius: 12px;
  background: var(--gray-0);
}

.department-directory-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;

  .department-directory-title {
    color: var(--gray-900);
    font-size: 13px;
    font-weight: 600;
    line-height: 20px;
  }
}

.department-directory-list {
  display: flex;
  flex-direction: column;
  gap: 2px;
  margin: 0;
  padding: 0;
  list-style: none;
}

.department-item-row {
  display: flex;
  align-items: center;
  border-radius: 8px;

  &:hover:has(.department-item:not(:disabled)),
  &:has(.department-menu-button:focus-visible),
  &:has(.department-menu-button[aria-expanded='true']) {
    background: var(--gray-50);
  }

  &:has(.department-item[aria-pressed='true']) {
    background: var(--main-30);
    .department-item-count {
      color: var(--main-color);
    }
  }

  &:hover,
  &:has(:focus-visible),
  &:has(.department-menu-button[aria-expanded='true']) {
    .department-item-count {
      opacity: 0;
    }
    .department-menu-button {
      opacity: 1;
      pointer-events: auto;
    }
  }
}

.department-item-meta {
  display: grid;
  flex: none;
  place-items: center;
  margin-inline-end: 4px;

  > * {
    grid-area: 1 / 1;
  }
}

.department-item-count {
  padding-inline: 4px;
  color: var(--gray-500);
  font-size: 12px;
}

.department-menu-button {
  opacity: 0;
  pointer-events: none;
  transition-property: background-color, color, box-shadow;
}

.department-delete-action {
  color: var(--color-error-500);

  &:disabled {
    background: transparent;
    color: var(--gray-400);
    cursor: not-allowed;
  }
}

.department-item {
  display: flex;
  flex: 1;
  align-items: center;
  gap: 8px;
  min-width: 0;
  padding: 6px 8px;
  border: 0;
  border-radius: 8px;
  background: transparent;
  color: var(--gray-700);
  font-size: 13px;
  line-height: 20px;
  text-align: left;
  cursor: pointer;

  svg {
    flex-shrink: 0;
    color: var(--gray-500);
  }

  .department-item-name {
    flex: 1;
    min-width: 0;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  &[aria-pressed='true'] {
    color: var(--main-color);

    svg {
      color: var(--main-color);
    }
  }

  &:disabled {
    color: var(--gray-400);
    cursor: not-allowed;

    svg {
      color: var(--gray-400);
    }
  }

  &:focus-visible {
    outline: 2px solid var(--main-300);
    outline-offset: -2px;
  }
}

.department-directory-empty {
  padding: 4px 8px;
  color: var(--gray-500);
  font-size: 12px;
  line-height: 18px;
}

.admin-section-hint {
  margin-bottom: 16px;
  color: var(--gray-600);
  font-size: 12px;
  line-height: 18px;
}
</style>
