<template>
  <div ref="page" class="workspace-devices" tabindex="-1" role="region" aria-label="设备与运行环境">
    <PageHeader title="设备与运行环境" show-border />
    <div class="workspace-devices-scroll">
      <div class="workspace-devices-body">
        <div class="workspace-device-column">
          <UserSandboxSettingsCard ref="runtime" class="settings-surface-card" :active="active" />
          <DeviceSettingsSection class="settings-surface-card" :active="active" />
        </div>
        <AgentEnvSettingsCard
          class="settings-surface-card"
          @environment-checked="runtime?.refresh()"
        />
      </div>
    </div>
  </div>
</template>

<script setup>
import { ref, watch } from 'vue'
import PageHeader from '@/shared/ui/PageHeader.vue'
import DeviceSettingsSection from '@/modules/settings/ui/DeviceSettingsSection.vue'
import AgentEnvSettingsCard from '@/modules/settings/ui/AgentEnvSettingsCard.vue'
import UserSandboxSettingsCard from '@/modules/settings/ui/UserSandboxSettingsCard.vue'

const props = defineProps({ active: { type: Boolean, required: true } })

const runtime = ref(null)
const page = ref(null)

watch(
  [() => props.active, page],
  ([active, element]) => {
    if (active) element?.focus({ preventScroll: true })
  },
  { flush: 'post' }
)
</script>

<style scoped lang="less">
.workspace-devices {
  display: flex;
  flex: 1;
  flex-direction: column;
  min-height: 0;
}

.workspace-devices :deep(.page-header) {
  min-height: calc(var(--workspace-header-content-height) + 1px);
  padding: 6px var(--workspace-content-inset);
}

.workspace-devices-scroll {
  flex: 1;
  min-height: 0;
  overflow: auto;
  background: var(--gray-10);
}

.workspace-devices-body {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  align-items: start;
  gap: 20px;
  max-width: 1160px;
  margin-inline: auto;
  padding: 24px var(--workspace-content-inset) 32px;
}

.workspace-device-column {
  display: grid;
  gap: 20px;
  min-width: 0;
}

.settings-surface-card {
  padding: 16px clamp(14px, 2cqi, 20px);
}

@container (min-width: 940px) {
  .workspace-devices-body {
    grid-template-columns: minmax(0, 0.9fr) minmax(0, 1.1fr);
  }
}
</style>
