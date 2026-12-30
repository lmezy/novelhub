<script setup lang="ts">
import { useI18nStore } from "../stores/i18n"

const query = defineModel<string>({ required: true })
const i18n = useI18nStore()
</script>

<template>
  <label class="flex min-h-11 min-w-0 items-center gap-2 rounded-xl border border-border bg-paper px-3 focus-within:border-accent dark:border-gray-700 dark:bg-gray-800">
    <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true" class="shrink-0 text-muted dark:text-gray-300">
      <circle cx="10" cy="10" r="7"/><path d="m15 15 6 6"/>
    </svg>
    <input v-model="query" type="search" autocomplete="off" :aria-label="i18n.t('sources_search')" :placeholder="i18n.t('sources_search')"
      class="min-w-0 flex-1 bg-transparent text-base outline-none sm:text-sm" />
  </label>
</template>
