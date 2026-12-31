<script setup lang="ts">
import { onMounted, ref } from "vue"
import { api } from "../../api/client"
import { useI18nStore } from "../../stores/i18n"

interface ProxyConfig {
  enabled: boolean
  https_proxy: string
  http_proxy: string
  allow_direct_fallback: boolean
}

const i18n = useI18nStore()
const config = ref<ProxyConfig>()
const loading = ref(true)
const saving = ref(false)
const saved = ref(false)
const error = ref("")

async function load() {
  loading.value = true
  error.value = ""
  try {
    const data = await api.get<ProxyConfig>("/admin/proxy")
    config.value = { ...data, allow_direct_fallback: data.allow_direct_fallback ?? true }
  } catch (e) {
    error.value = e instanceof Error ? e.message : i18n.t("admin_proxy_load_failed")
  } finally {
    loading.value = false
  }
}

function clearFeedback() {
  saved.value = false
  error.value = ""
}

async function save() {
  if (saving.value || !config.value) return
  clearFeedback()
  if (config.value.enabled && !config.value.https_proxy.trim() && !config.value.http_proxy.trim()) {
    error.value = i18n.t("admin_proxy_required")
    return
  }
  saving.value = true
  try {
    config.value = await api.put<ProxyConfig>("/admin/proxy", config.value)
    saved.value = true
  } catch (e) {
    error.value = e instanceof Error ? e.message : i18n.t("admin_proxy_save_failed")
  } finally {
    saving.value = false
  }
}

onMounted(load)
</script>

<template>
  <section class="p-5 rounded-lg border border-border dark:border-gray-700 bg-surface dark:bg-gray-900 max-w-lg">
    <h2 class="text-sm font-semibold mb-2">{{ i18n.t('admin_proxy_title') }}</h2>
    <p class="text-xs leading-relaxed text-muted dark:text-gray-400 mb-4">{{ i18n.t('admin_proxy_hint') }}</p>
    <p v-if="loading" role="status" class="text-sm">{{ i18n.t('admin_loading') }}</p>
    <form v-else-if="config" @submit.prevent="save" @input="clearFeedback">
      <fieldset :disabled="saving" class="space-y-4 min-w-0">
        <label class="flex items-center justify-between cursor-pointer text-sm">
          {{ i18n.t('admin_proxy_enable') }}
          <input v-model="config.enabled" type="checkbox" role="switch" class="w-5 h-5 accent-accent" />
        </label>
        <label class="block text-xs text-muted dark:text-gray-400">
          {{ i18n.t('admin_https_proxy') }}
          <input v-model.trim="config.https_proxy" inputmode="url" autocomplete="off" spellcheck="false"
            placeholder="http://127.0.0.1:7890"
            class="block mt-1 w-full px-3 py-2 rounded border border-border dark:border-gray-700 text-sm text-ink dark:text-gray-100 bg-paper dark:bg-gray-800" />
        </label>
        <label class="block text-xs text-muted dark:text-gray-400">
          {{ i18n.t('admin_http_proxy') }}
          <input v-model.trim="config.http_proxy" inputmode="url" autocomplete="off" spellcheck="false"
            placeholder="http://127.0.0.1:7890"
            class="block mt-1 w-full px-3 py-2 rounded border border-border dark:border-gray-700 text-sm text-ink dark:text-gray-100 bg-paper dark:bg-gray-800" />
        </label>
        <div v-if="config.enabled">
          <label class="flex items-center gap-2 text-sm cursor-pointer">
            <input v-model="config.allow_direct_fallback" type="checkbox" class="w-4 h-4 accent-accent" />
            {{ i18n.t('admin_proxy_allow_direct') }}
          </label>
          <p class="mt-1 text-xs leading-relaxed text-muted dark:text-gray-400">{{ i18n.t('admin_proxy_direct_hint') }}</p>
        </div>
        <div class="flex items-center gap-3">
          <button type="submit" class="px-4 py-2 rounded bg-accent text-white text-sm font-medium hover:opacity-90 disabled:opacity-50">
            {{ saving ? i18n.t('admin_saving') : i18n.t('admin_save') }}
          </button>
          <span v-if="saved" role="status" class="text-sm text-green-700 dark:text-green-400">{{ i18n.t('admin_proxy_saved') }}</span>
        </div>
      </fieldset>
    </form>
    <div v-if="error" class="mt-3 text-sm">
      <p role="alert" class="text-red-600 dark:text-red-400 break-words">{{ error }}</p>
      <button v-if="!config" class="mt-2 text-accent" @click="load">{{ i18n.t('try_again') }}</button>
    </div>
  </section>
</template>
