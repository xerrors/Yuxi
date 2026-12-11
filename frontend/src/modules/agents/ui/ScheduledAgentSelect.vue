<script setup>
import { ChevronDown } from '@lucide/vue'
</script>

<template>
  <a-select class="plan-control" placement="bottomRight" :dropdown-match-select-width="false">
    <template #suffixIcon><ChevronDown :size="15" aria-hidden="true" /></template>
  </a-select>
</template>
