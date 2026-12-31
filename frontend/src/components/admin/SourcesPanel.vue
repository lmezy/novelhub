<script setup lang="ts">
import { computed, nextTick, onMounted, ref } from "vue"
import SourceSearch from "../SourceSearch.vue"
import ManualLoginDialog from "./ManualLoginDialog.vue"
import { filterSources, sourceHost } from "../../utils/sourceFilter"
import { useI18nStore } from "../../stores/i18n"
import { useAuthStore } from "../../stores/auth"
import { useAdminSourcesStore, type Source } from "../../stores/adminSources"
import { useAdminCookiesStore } from "../../stores/adminCookies"
import { useAdminCredsStore } from "../../stores/adminCreds"

const i18n = useI18nStore()
const auth = useAuthStore()
const sourcesStore = useAdminSourcesStore()
const cookiesStore = useAdminCookiesStore()
const credsStore = useAdminCredsStore()
const props = defineProps<{ imported: { id: string; status: string }[] }>()
const query = ref("")
const filter = ref(props.imported.length ? "import" : "")
const imported = computed(() => new Map(props.imported.map(row => [row.id, row.status])))
const importedSyncable = computed(() => sourcesStore.sources.filter(s =>
  s.enabled && sourcesStore.canManageSource(s) && ["imported", "updated"].includes(imported.value.get(s.id) || "")
).map(s => s.id))
const filtered = computed(() => filterSources(sourcesStore.sources, query.value).filter(s => {
  switch (filter.value) {
    case "import": return imported.value.has(s.id)
    case "personal": return !!s.owner_id
    case "global": return !s.owner_id
    case "enabled": return s.enabled
    case "disabled": return !s.enabled
    case "expired": return cookiesStore.sourceCookies(s.id).some(cookiesStore.cookieExpired)
    default: return true
  }
}))
const editor = ref<HTMLElement | null>(null)
const editing = ref(!!sourcesStore.sourceEditingId)
const originalSource = computed(() => sourcesStore.sources.find(s => s.id === sourcesStore.sourceEditingId))
const scopeChanged = computed(() => originalSource.value &&
  (originalSource.value.owner_id ? "personal" : "global") !== sourcesStore.sourceForm.scope)
const saving = ref(false)
const saved = ref("")
const manual = ref<{ credentialId: string; sourceName: string }>()

function loginSaved() {
  const id = manual.value?.credentialId
  manual.value = undefined
  if (id) void credsStore.loginSaved(id)
}

function resetFilters() {
  query.value = ""
  filter.value = ""
}

async function openEditor(source?: Source) {
  saved.value = ""
  sourcesStore.sourceError = ""
  if (source) sourcesStore.editSource(source)
  else sourcesStore.resetSourceForm()
  editing.value = true
  await nextTick()
  editor.value?.scrollIntoView({ block: "start" })
  editor.value?.querySelector<HTMLInputElement>("input:not(:disabled)")?.focus({ preventScroll: true })
}

function closeEditor() {
  sourcesStore.resetSourceForm()
  sourcesStore.sourceError = ""
  editing.value = false
}

async function saveSource() {
  if (saving.value) return
  const name = sourcesStore.sourceForm.name
  saving.value = true
  try {
    await sourcesStore.createSource()
    if (!sourcesStore.sourceError) {
      saved.value = name
      editing.value = false
    }
  } finally {
    saving.value = false
  }
}

onMounted(() => {
  if (props.imported.length !== 1) return
  const source = filtered.value[0]
  if (source && sourcesStore.canManageSource(source) && sourcesStore.expandedSourceId !== source.id) {
    toggleSourceDetails(source)
  }
})

function toggleSourceDetails(s: Source) {
  if (sourcesStore.expandedSourceId === s.id) {
    sourcesStore.expandedSourceId = ""
    return
  }
  sourcesStore.expandedSourceId = s.id
  // Prefill from the stored Cookie: the panel sat next to an existing Cookie
  // while showing an empty expiry field, so saving replaced the value *and*
  // silently nulled ``expired_at`` nobody had touched.
  const existing = cookiesStore.sourceCookies(s.id)[0]
  cookiesStore.cookieForm = {
    source: s.id,
    cookie_data: "",
    expired_at: cookiesStore.toDateTimeLocal(existing?.expired_at),
  }
  cookiesStore.cookieEditingId = ""
  cookiesStore.cookieError = ""
  cookiesStore.cookieTestResult = null
  cookiesStore.cookieTestError = ""
  credsStore.credForm = { source: s.id, username: "", password: "" }
  credsStore.credError = ""
}

async function saveSourceCookie(s: Source) {
  cookiesStore.cookieForm.source = s.id
  const existing = cookiesStore.sourceCookies(s.id)[0]
  if (existing) {
    cookiesStore.cookieEditingId = existing.id
  }
  await cookiesStore.createCookie()
}

async function testSourceCookie(s: Source) {
  cookiesStore.cookieForm.source = s.id
  await cookiesStore.testCookie()
}

async function saveSourceCred(s: Source) {
  credsStore.credForm.source = s.id
  await credsStore.createCred()
}
</script>

<template>
<section class="space-y-4">
  <ManualLoginDialog v-if="manual" :credential-id="manual.credentialId" :source-name="manual.sourceName"
    @close="manual = undefined" @saved="loginSaved" />
  <div class="flex flex-wrap items-center justify-between gap-2">
    <h2 class="text-lg font-semibold">{{ i18n.t('admin_tab_sources') }}
      <span role="status" class="ml-1 text-sm font-normal tabular-nums text-muted dark:text-gray-400">{{ filtered.length }} / {{ sourcesStore.sources.length }}</span>
    </h2>
    <button v-if="!editing" class="min-h-10 rounded-lg border border-accent px-3 text-sm font-medium text-accent hover:bg-accent/10" @click="openEditor()">
      + {{ i18n.t('admin_add_source') }}
    </button>
  </div>
  <div v-if="editing" ref="editor" class="scroll-mt-28 rounded-xl border border-border bg-surface p-4 dark:border-gray-700 dark:bg-gray-900 sm:p-5">
    <h3 class="mb-4 break-words text-sm font-semibold">{{ sourcesStore.sourceEditingId ? i18n.t('admin_edit') + ' · ' + sourcesStore.sourceEditingId : i18n.t('admin_add_source') }}</h3>
    <div class="mb-3 grid grid-cols-1 gap-3 sm:grid-cols-2">
      <input v-model="sourcesStore.sourceForm.id" :disabled="!!sourcesStore.sourceEditingId" :placeholder="i18n.t('admin_placeholder_id')" class="px-3 py-2 rounded border border-border dark:border-gray-700 text-sm bg-paper dark:bg-gray-800 disabled:opacity-60" />
      <input v-model="sourcesStore.sourceForm.name" :placeholder="i18n.t('admin_placeholder_name')" class="px-3 py-2 rounded border border-border dark:border-gray-700 text-sm bg-paper dark:bg-gray-800" />
      <input v-model="sourcesStore.sourceForm.url" :placeholder="i18n.t('admin_placeholder_url')" class="px-3 py-2 rounded border border-border dark:border-gray-700 text-sm bg-paper dark:bg-gray-800" />
      <input v-model="sourcesStore.sourceForm.plugin_name" :placeholder="i18n.t('admin_placeholder_plugin')" class="px-3 py-2 rounded border border-border dark:border-gray-700 text-sm bg-paper dark:bg-gray-800" />
    </div>
    <div class="flex flex-wrap items-center gap-4 mb-3">
      <label v-if="auth.isAdmin" class="inline-flex items-center gap-2 text-xs text-muted dark:text-gray-400">
        <span>{{ i18n.t('admin_scope_label') }}</span>
        <select v-model="sourcesStore.sourceForm.scope" class="px-2 py-1 rounded border border-border dark:border-gray-700 text-xs bg-paper dark:bg-gray-800">
          <option value="personal">{{ i18n.t('admin_source_personal') }}</option>
          <option value="global">{{ i18n.t('admin_source_global') }}</option>
        </select>
      </label>
      <label class="inline-flex items-center gap-2 text-xs text-muted dark:text-gray-400 cursor-pointer">
        <input type="checkbox" v-model="sourcesStore.sourceForm.enabled" class="rounded" />
        {{ i18n.t('admin_source_enabled') }}
      </label>
      <label class="inline-flex items-center gap-2 text-xs text-muted dark:text-gray-400 cursor-pointer">
        <input type="checkbox" v-model="sourcesStore.sourceForm.is_r18" class="rounded" />
        {{ i18n.t('admin_r18_label') }}
      </label>
    </div>
    <div v-if="originalSource && (scopeChanged || originalSource.is_r18 !== sourcesStore.sourceForm.is_r18)"
      role="status" class="mb-3 rounded-lg bg-amber-50 p-3 text-sm text-amber-900 dark:bg-amber-950 dark:text-amber-200">
      <p v-if="scopeChanged">{{ i18n.t(sourcesStore.sourceForm.scope === 'global' ? 'admin_scope_to_global' : 'admin_scope_to_personal') }}</p>
      <p v-if="originalSource.is_r18 !== sourcesStore.sourceForm.is_r18">{{ i18n.t('admin_source_rating_change') }}</p>
    </div>
    <div class="flex flex-wrap items-center gap-4 mb-3">
      <label class="text-xs text-muted dark:text-gray-400">
        <span class="block mb-1">{{ i18n.t('admin_sync_interval_label') }}</span>
        <input
          v-model="sourcesStore.sourceForm.sync_interval_seconds"
          type="number"
          min="0"
          max="3600"
          step="1"
          :placeholder="i18n.t('admin_sync_interval_placeholder')"
          class="w-32 px-3 py-2 rounded border border-border dark:border-gray-700 text-sm bg-paper dark:bg-gray-800"
        />
      </label>
      <p class="text-xs text-muted dark:text-gray-400 max-w-xl leading-relaxed">{{ i18n.t('admin_sync_interval_hint') }}</p>
    </div>
    <textarea
      v-model="sourcesStore.sourceConfigText"
      :placeholder="i18n.t('admin_source_config_placeholder')"
      rows="6"
      class="w-full px-3 py-2 rounded border border-border dark:border-gray-700 text-xs font-mono bg-paper dark:bg-gray-800 resize-y mb-3"
    />
    <p v-if="sourcesStore.sourceError" role="alert" class="mb-2 break-words text-sm text-red-600 dark:text-red-300">{{ sourcesStore.sourceError }}</p>
    <div class="flex items-center gap-2">
      <button @click="saveSource" :disabled="saving" class="min-h-10 rounded-lg bg-accent px-4 text-sm font-medium text-white hover:opacity-90 disabled:opacity-50">
        {{ sourcesStore.sourceEditingId ? i18n.t('admin_save') : i18n.t('admin_create_source') }}
      </button>
      <button @click="closeEditor" :disabled="saving" class="min-h-10 rounded-lg border border-border px-4 text-sm hover:bg-accent/5 dark:border-gray-700">{{ i18n.t('admin_cancel') }}</button>
    </div>
  </div>
  <p v-else-if="sourcesStore.sourceError" role="alert" class="break-words text-sm text-red-600 dark:text-red-300">{{ sourcesStore.sourceError }}</p>
  <p v-else-if="saved" role="status" class="break-words text-sm text-accent">{{ i18n.t("sources_saved", { name: saved }) }}</p>

  <div v-if="sourcesStore.sources.length" class="flex flex-wrap gap-2">
    <SourceSearch v-model="query" class="basis-48 grow" />
    <select v-model="filter" :aria-label="i18n.t('sources_filter')" class="min-h-11 rounded-xl border border-border bg-surface px-2 text-sm dark:border-gray-700 dark:bg-gray-900">
      <option value="">{{ i18n.t('books_all_sources') }}</option>
      <option v-if="imported.size" value="import">{{ i18n.t('sources_imported') }}</option>
      <option value="personal">{{ i18n.t('admin_source_personal') }}</option>
      <option value="global">{{ i18n.t('admin_source_global') }}</option>
      <option value="enabled">{{ i18n.t('admin_enabled') }}</option>
      <option value="disabled">{{ i18n.t('admin_disabled') }}</option>
      <option value="expired">{{ i18n.t('sources_cookie_expired') }}</option>
    </select>
    <button v-if="filter || query" @click="resetFilters" class="min-h-10 px-1 text-sm text-accent">{{ i18n.t('books_clear') }}</button>
  </div>
  <router-link v-if="filter === 'import' && !query && imported.size > 1 && importedSyncable.length"
    :to="{ name: 'sync', query: { view: 'start' }, state: { sourceIds: importedSyncable, userId: auth.user?.id } }"
    class="inline-flex min-h-11 items-center rounded-xl bg-accent px-4 text-sm font-semibold text-white">
    {{ i18n.t('sources_sync_batch', { n: importedSyncable.length }) }} →
  </router-link>
  <div class="divide-y divide-border rounded-xl border border-border bg-surface dark:divide-gray-700 dark:border-gray-700 dark:bg-gray-900">
    <div v-for="s in filtered" :key="s.id" class="px-4 py-3">
      <div class="flex items-center justify-between flex-wrap gap-2">
        <div class="min-w-0 flex-1 basis-80 break-words">
          <span class="text-base font-semibold">{{ s.name }}</span>
          <span class="ml-2 text-xs" :class="s.enabled ? 'text-accent' : 'text-red-600 dark:text-red-300'">{{ i18n.t(s.enabled ? 'admin_enabled' : 'admin_disabled') }}</span>
          <span v-if="filter === 'import'" class="ml-2 text-xs text-muted dark:text-gray-400">{{ i18n.t('sources_result_' + imported.get(s.id)) }}</span>
          <span class="my-1 block break-all text-xs text-muted dark:text-gray-400">{{ [sourceHost(s.url), s.id, s.plugin_name].filter(Boolean).join(' · ') }}</span>
          <span v-if="s.owner_id" class="text-xs px-1.5 py-0.5 rounded bg-blue-100 text-blue-700 dark:bg-blue-900 dark:text-blue-300">{{ i18n.t('admin_source_personal') }}</span>
          <span v-else class="text-xs px-1.5 py-0.5 rounded bg-gray-100 text-gray-600 dark:bg-gray-800 dark:text-gray-300">{{ i18n.t('admin_source_global') }}</span>
          <span v-if="s.is_r18" class="text-xs px-1.5 py-0.5 rounded ml-2 bg-purple-100 text-purple-700 dark:bg-purple-900 dark:text-purple-300">R18</span>
          <span
            v-if="s.sync_interval_seconds != null"
            class="text-xs px-1.5 py-0.5 rounded ml-2 bg-amber-100 text-amber-700 dark:bg-amber-900 dark:text-amber-200"
          >{{ s.sync_interval_seconds > 0 ? i18n.t('admin_sync_interval_badge', { seconds: s.sync_interval_seconds }) : i18n.t('admin_sync_interval_off') }}</span>
          <span
            v-if="cookiesStore.sourceCookies(s.id).length"
            class="text-xs px-1.5 py-0.5 rounded ml-2"
            :class="cookiesStore.cookieExpired(cookiesStore.sourceCookies(s.id)[0]) ? 'bg-red-100 text-red-700 dark:bg-red-900 dark:text-red-300' : 'bg-green-100 text-green-700 dark:bg-green-900 dark:text-green-300'"
          >{{ cookiesStore.cookieExpired(cookiesStore.sourceCookies(s.id)[0]) ? i18n.t('admin_cookie_expired') : i18n.t('admin_cookie_saved') }}</span>
          <span v-else class="text-xs px-1.5 py-0.5 rounded ml-2 bg-gray-100 text-gray-600 dark:bg-gray-800 dark:text-gray-400">{{ i18n.t('admin_cookie_not_saved') }}</span>
          <span
            v-if="!s.owner_id && s.show_contributor && s.submitter_username"
            class="text-xs text-muted dark:text-gray-400 ml-2"
          >{{ i18n.t('admin_source_contributor', { name: s.submitter_username }) }}</span>
        </div>
        <div v-if="sourcesStore.canManageSource(s)" class="flex flex-wrap items-center gap-x-4 text-sm font-medium">
          <router-link v-if="s.enabled" :to="{ name: 'sync', query: { view: 'start', source: s.id } }"
            class="inline-flex min-h-10 items-center text-accent hover:underline" :aria-label="i18n.t('sync_this_source')">{{ i18n.t('nav_sync') }}</router-link>
          <button @click="toggleSourceDetails(s)" :aria-expanded="sourcesStore.expandedSourceId === s.id" class="min-h-10 text-accent hover:underline">
            {{ i18n.t('admin_tab_cookies') }} / {{ i18n.t('admin_tab_creds') }}
          </button>
          <button @click="openEditor(s)" :disabled="saving" class="min-h-10 text-accent hover:underline">{{ i18n.t('admin_edit') }}</button>
          <button @click="sourcesStore.deleteSource(s.id)" :disabled="saving" class="min-h-10 text-red-600 hover:text-red-700 dark:text-red-300">{{ i18n.t('admin_delete') }}</button>
        </div>
      </div>

      <div v-if="sourcesStore.expandedSourceId === s.id && sourcesStore.canManageSource(s)" class="mt-4 grid gap-4 lg:grid-cols-2">
        <div class="rounded-lg border border-border dark:border-gray-700 p-3">
          <h3 class="text-xs font-semibold mb-3">{{ i18n.t('admin_tab_cookies') }}</h3>
          <div v-if="cookiesStore.sourceCookies(s.id).length" class="space-y-2 mb-3">
            <div
              v-for="c in cookiesStore.sourceCookies(s.id)"
              :key="c.id"
              class="flex items-center justify-between gap-2 text-xs"
            >
              <div class="min-w-0">
                <div class="truncate">{{ c.source }}</div>
                <div v-if="cookiesStore.cookieWrittenAt(c)" class="text-muted dark:text-gray-400 text-[11px]">
                  {{ i18n.t('admin_cookie_written_at') }} {{ new Date(cookiesStore.cookieWrittenAt(c)).toLocaleString() }}
                </div>
              </div>
              <div class="flex items-center gap-2">
                <button @click="cookiesStore.editCookie(c)" class="text-accent hover:underline">{{ i18n.t('admin_edit') }}</button>
                <button @click="cookiesStore.deleteCookie(c.id)" class="text-red-500 hover:underline">{{ i18n.t('admin_delete') }}</button>
              </div>
            </div>
          </div>
          <p v-else class="text-xs text-muted dark:text-gray-400 mb-3">{{ i18n.t('admin_no_cookies') }}</p>
          <p
            v-if="cookiesStore.sourceCookies(s.id).length && cookiesStore.cookieExpired(cookiesStore.sourceCookies(s.id)[0])"
            class="text-xs text-red-600 mb-2"
          >{{ i18n.t('admin_cookie_expired_hint') }}</p>
          <textarea
            v-model="cookiesStore.cookieForm.cookie_data"
            :placeholder="i18n.t('admin_placeholder_cookie')"
            rows="3"
            class="w-full px-3 py-2 rounded border border-border dark:border-gray-700 text-xs font-mono bg-paper dark:bg-gray-800 resize-y mb-2"
          />
          <input
            v-model="cookiesStore.cookieForm.expired_at"
            type="datetime-local"
            class="w-full px-3 py-2 rounded border border-border dark:border-gray-700 text-xs bg-paper dark:bg-gray-800 mb-2"
          />
          <p v-if="cookiesStore.sourceCookies(s.id).length" class="mb-2 text-xs text-muted dark:text-gray-400">{{ i18n.t('login_test_hint') }}</p>
          <div class="flex gap-2">
            <button @click="saveSourceCookie(s)" class="px-3 py-1.5 rounded bg-accent text-white text-xs font-medium">
              {{ cookiesStore.sourceCookies(s.id).length ? i18n.t('admin_update_cookie') : i18n.t('admin_save_cookie') }}
            </button>
            <button @click="testSourceCookie(s)" :disabled="cookiesStore.cookieTesting" class="px-3 py-1.5 rounded border border-accent text-accent text-xs font-medium disabled:opacity-50">
              {{ cookiesStore.cookieTesting ? i18n.t('admin_testing') : i18n.t('admin_test_cookie') }}
            </button>
          </div>
          <p v-if="cookiesStore.cookieError" class="text-xs text-red-600 mt-2">{{ cookiesStore.cookieError }}</p>
          <div v-if="cookiesStore.cookieTestResult" role="status" class="mt-2 text-xs"
            :class="cookiesStore.cookieTestResult.status === 'ok' ? 'text-green-700 dark:text-green-400' : 'text-amber-800 dark:text-amber-300'">{{ cookiesStore.cookieTestResult.message }}</div>
          <p v-if="cookiesStore.cookieTestError" class="text-xs text-red-600 mt-2">{{ cookiesStore.cookieTestError }}</p>
        </div>

        <div class="rounded-lg border border-border dark:border-gray-700 p-3">
          <h3 class="text-xs font-semibold mb-3">{{ i18n.t('admin_tab_creds') }}</h3>
          <div v-if="credsStore.sourceCreds(s.id).length" class="space-y-2 mb-3">
            <div
              v-for="c in credsStore.sourceCreds(s.id)"
              :key="c.id"
              class="flex flex-wrap items-center justify-between gap-2 text-xs"
            >
              <span class="break-all">{{ c.username }}</span>
              <div class="flex items-center gap-2">
                <button @click="credsStore.autoLogin(c.id)" :disabled="credsStore.credLoggingIn[c.id]" class="text-green-600 hover:underline disabled:opacity-50">
                  {{ credsStore.credLoggingIn[c.id] ? i18n.t('admin_logging_in') : i18n.t('admin_auto_login') }}
                </button>
                <button @click="manual = { credentialId: c.id, sourceName: s.name }" :disabled="credsStore.credLoggingIn[c.id]" class="text-blue-600 hover:underline disabled:opacity-50">
                  {{ i18n.t('admin_manual_login') }}
                </button>
                <button @click="credsStore.deleteCred(c.id)" class="text-red-500 hover:underline">{{ i18n.t('admin_delete') }}</button>
              </div>
              <p v-if="credsStore.credLoginResult[c.id]" role="status" class="w-full text-green-700 dark:text-green-400">{{ credsStore.credLoginResult[c.id] }}</p>
              <p v-if="credsStore.credLoginError[c.id]" class="w-full text-red-600">{{ credsStore.credLoginError[c.id] }}</p>
            </div>
          </div>
          <p v-else class="text-xs text-muted dark:text-gray-400 mb-3">{{ i18n.t('admin_no_creds') }}</p>
          <input
            v-model="credsStore.credForm.username"
            :placeholder="i18n.t('admin_placeholder_username')"
            class="w-full px-3 py-2 rounded border border-border dark:border-gray-700 text-xs bg-paper dark:bg-gray-800 mb-2"
          />
          <input
            v-model="credsStore.credForm.password"
            type="password"
            :placeholder="i18n.t('admin_placeholder_password')"
            class="w-full px-3 py-2 rounded border border-border dark:border-gray-700 text-xs bg-paper dark:bg-gray-800 mb-2"
          />
          <button @click="saveSourceCred(s)" class="px-3 py-1.5 rounded bg-accent text-white text-xs font-medium">{{ i18n.t('admin_save_cred') }}</button>
          <p v-if="credsStore.credError" class="text-xs text-red-600 mt-2">{{ credsStore.credError }}</p>
        </div>
      </div>
    </div>
    <p v-if="!sourcesStore.sources.length" class="px-4 py-3 text-sm text-muted dark:text-gray-400">
      {{ i18n.t('admin_no_sources') }}
      <router-link class="ml-2 inline-flex min-h-10 items-center text-accent underline" :to="{ name: 'settings', query: { tab: 'yuedu' } }">{{ i18n.t('admin_tab_yuedu') }}</router-link>
    </p>
    <p v-else-if="!filtered.length" role="status" class="px-4 py-6 text-center text-sm text-muted dark:text-gray-400">{{ i18n.t('sources_no_match') }}</p>
  </div>
</section>
</template>
