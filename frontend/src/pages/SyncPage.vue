<script setup lang="ts">
import { computed, nextTick, onMounted, ref, watch } from "vue"
import { useRoute, useRouter } from "vue-router"
import { api } from "../api/client"
import { useAuthStore } from "../stores/auth"
import { useCrawlStore } from "../stores/crawl"
import { useI18nStore } from "../stores/i18n"
import NavBar from "../components/NavBar.vue"
import SourceSearch from "../components/SourceSearch.vue"
import type { Source } from "../stores/adminSources"
import { filterSources, sourceHost } from "../utils/sourceFilter"

const auth = useAuthStore()
const i18n = useI18nStore()
const crawlStore = useCrawlStore()
const route = useRoute()
const router = useRouter()
const sources = ref<Source[]>([])
const sourceMap = computed(() => new Map(sources.value.map(s => [s.id, s])))
const sourceQuery = ref("")
const selectedOnly = ref(false)
const taskQuery = ref("")
const tasks = ref<any[]>([])
const selectedSourceIds = ref<string[]>([])
const starting = ref(false)
const loadingTasks = ref(false)
const pageError = ref("")
const statusFilter = ref("")
const autoSyncEnabled = ref(false)
const autoSyncTime = ref("03:00")
const autoSyncIntervalHours = ref(0)
const autoSyncSaving = ref(false)
const autoSyncSaved = ref(false)
const autoSyncError = ref("")
const syncMaxPages = ref(20)
const validPageLimit = computed(() => Number.isSafeInteger(syncMaxPages.value) && syncMaxPages.value >= 0)
const bookshelfSyncing = ref(false)
const busy = computed(() => starting.value || bookshelfSyncing.value)
const batchDone = ref(0)
const bookshelfResults = ref<any[]>([])
const historyNotice = ref("")
const selectedTaskPanel = ref<HTMLElement | null>(null)

type SyncView = "tasks" | "start" | "schedule"

const syncViews = computed<SyncView[]>(() => auth.isAdmin
  ? ["tasks", "start", "schedule"]
  : ["tasks", "start"],
)

const syncView = computed<SyncView>(() => {
  const requested = route.query.view ?? route.hash.slice(1)
  return syncViews.value.find((view) => view === requested) ?? "tasks"
})

function selectView(view: SyncView) {
  return router.push({ name: "sync", query: { ...route.query, view } })
}

const activeTask = computed(() => crawlStore.activeTask)
const syncableSources = computed(() => sources.value.filter(s =>
  s.enabled && (auth.isAdmin || s.owner_id === auth.user?.id)
))
const selected = computed(() => new Set(selectedSourceIds.value))
const visibleSources = computed(() => {
  const rows = filterSources(syncableSources.value, sourceQuery.value)
  return selectedOnly.value ? rows.filter(s => selected.value.has(s.id)) : rows
})
const hiddenSelected = computed(() => selected.value.size - visibleSources.value.filter(s => selected.value.has(s.id)).length)
watch(selected, ids => { if (!ids.size) selectedOnly.value = false })
// Sources whose 拉取间隔 is configured: the sync below will pace itself at that
// interval, which for a full-site task can mean hours, so say so up front.
const throttledSources = computed(() =>
  selectedSourceIds.value.filter((id) => {
    const source = sourceMap.value.get(id)
    return (source?.sync_interval_seconds || 0) > 0
  })
)

const activeProgress = computed(() => {
  const task = activeTask.value
  if (!task) return 0
  if (!task.max_pages) return 0
  const max = task.max_pages || 1
  const pages = task.progress?.pages_checked || 0
  return Math.min(100, Math.round((pages / max) * 100))
})

// Recent tasks: what is running now on top, then what is queued, then what the
// user paused -- the same ranking the API sorts by.  Sorting again on the client
// keeps a task that changes status in place, and because no finished task is
// ranked, an active one can never be pushed out of the list.
const taskStatusRank: Record<string, number> = { running: 0, pending: 1, paused: 2 }
const orderedTasks = computed(() =>
  [...tasks.value].sort((a: any, b: any) => {
    const rankDiff = (taskStatusRank[a.status] ?? 3) - (taskStatusRank[b.status] ?? 3)
    if (rankDiff !== 0) return rankDiff
    return new Date(b.created_at || 0).getTime() - new Date(a.created_at || 0).getTime()
  })
)

const terminal = ["completed", "failed", "cancelled", "completed_with_errors"]
const statusOptions = ["running", "pending", "paused", ...terminal]
const matchingTasks = computed(() => {
  if (!taskQuery.value.trim()) return orderedTasks.value
  const taskSources = [...new Set<string>(tasks.value.map(t => t.source))].map(id =>
    sourceMap.value.get(id) || { id, name: "", url: null })
  const ids = new Set(filterSources(taskSources, taskQuery.value).map(s => s.id))
  return orderedTasks.value.filter(t => ids.has(t.source))
})
const statusCounts = computed(() => {
  const counts: Record<string, number> = {}
  for (const task of matchingTasks.value) counts[task.status] = (counts[task.status] || 0) + 1
  return counts
})
const visibleTasks = computed(() => statusFilter.value
  ? matchingTasks.value.filter(task => task.status === statusFilter.value)
  : matchingTasks.value
)
const showTaskDetails = computed(() => visibleTasks.value.some(task => task.id === activeTask.value?.id))
const activeCounts = computed(() => {
  const task = activeTask.value
  const progress = task?.progress || {}
  return task && terminal.includes(task.status) ? { ...progress, ...task.result } : progress
})
watch(activeTask, task => {
  if (!task) return
  const index = tasks.value.findIndex(row => row.id === task.id)
  if (index !== -1) tasks.value[index] = task
})
// What the server lets us delete: anything that is not waiting for, or
// occupying, a place in the queue.
const deletable = ["paused", ...terminal]

function sourceName(task: any) {
  return sourceMap.value.get(task.source)?.name || task.source
}

function statusText(status: string) {
  const map: Record<string, string> = {
    pending: i18n.t('sync_queued'),
    running: i18n.t('sync_running'),
    paused: i18n.t('sync_paused'),
    completed: i18n.t('sync_completed'),
    completed_with_errors: i18n.t('sync_completed_with_errors'),
    failed: i18n.t('sync_failed_status'),
    cancelled: i18n.t('sync_cancelled'),
  }
  return map[status] || status
}

const sourcesLoading = ref(true)
const sourcesFailed = ref(false)
async function loadSources() {
  sourcesLoading.value = true
  sourcesFailed.value = false
  try {
    sources.value = await api.get<Source[]>("/sources")
    const requested = route.query.source
    const batch = history.state?.userId === auth.user?.id ? history.state?.sourceIds : null
    const ids = new Set(typeof requested === "string" ? [requested] : Array.isArray(batch) ? batch : [])
    if (ids.size) {
      selectedSourceIds.value = syncableSources.value.filter(s => ids.has(s.id)).map(s => s.id)
      selectedOnly.value = selectedSourceIds.value.length > 0 && selectedSourceIds.value.length < syncableSources.value.length
    }
  } catch {
    sourcesFailed.value = true
  } finally {
    sourcesLoading.value = false
  }
}

async function loadTasks() {
  loadingTasks.value = true
  pageError.value = ""
  try {
    tasks.value = await api.get<any[]>("/crawl/tasks?limit=100")
    const active = tasks.value.find((t) => ["pending", "running", "paused"].includes(t.status))
    const current = tasks.value.find(t => t.id === crawlStore.activeTask?.id)
    if (current) {
      // A manual refresh should also restart a failed poll or stop one if
      // another session paused the task. Keep an existing timer otherwise.
      if (crawlStore.error || current.status !== crawlStore.activeTask?.status) await crawlStore.setTask(current)
      else crawlStore.activeTask = current
    } else if (active) {
      await crawlStore.setTask(active)
    } else {
      crawlStore.clear()
    }
  } catch (e) {
    pageError.value = e instanceof Error ? e.message : i18n.t('sync_failed_load_tasks')
  } finally {
    loadingTasks.value = false
  }
}

async function selectTask(task: any) {
  if (!task) return
  await crawlStore.setTask(task)
  await nextTick()
  selectedTaskPanel.value?.scrollIntoView({ block: "start" })
}

// ---------------------------------------------------------------------------
// AI diagnosis of a failed task (admin only)
//
// The AI explains the failure and may propose book-source changes; nothing is
// written until the proposal is approved in 设置 → 审批.
// ---------------------------------------------------------------------------
const diagnosis = ref<any>(null)
const diagnosisLoading = ref(false)
const diagnosisError = ref("")
const diagnosisProposing = ref(false)
const diagnosisNotice = ref("")

const canDiagnose = computed(() => auth.isAdmin)
const diagnosisWorthwhile = computed(() => {
  const task = activeTask.value
  if (!task) return false
  if (task.status === "failed") return true
  if (task.status !== "completed_with_errors") return false
  return Number(task.result?.books_failed || 0) > 0
    || Number(task.result?.chapters_failed || 0) > 0
})

async function loadDiagnosis(taskId: string) {
  diagnosis.value = null
  diagnosisError.value = ""
  diagnosisNotice.value = ""
  if (!auth.isAdmin || !taskId) return
  try {
    const result = await api.get<any>("/ai/diagnose/" + taskId)
    if (activeTask.value?.id === taskId) diagnosis.value = result
  } catch {
    // 404 simply means "not analysed yet".
  }
}

async function runDiagnosis() {
  const task = activeTask.value
  if (!task) return
  diagnosisLoading.value = true
  diagnosisError.value = ""
  diagnosisNotice.value = ""
  try {
    diagnosis.value = await api.post<any>(
      "/ai/diagnose/" + task.id, { force: Boolean(diagnosis.value) },
    )
  } catch (e) {
    diagnosisError.value = e instanceof Error ? e.message : i18n.t('sync_ai_failed')
  } finally {
    diagnosisLoading.value = false
  }
}

async function proposeSourceChange() {
  const task = activeTask.value
  if (!task) return
  diagnosisProposing.value = true
  diagnosisError.value = ""
  try {
    const res = await api.post<any>("/ai/diagnose/" + task.id + "/propose")
    diagnosisNotice.value = res.message || i18n.t('sync_ai_proposed')
    if (diagnosis.value) diagnosis.value.change_id = res.change_id
  } catch (e) {
    diagnosisError.value = e instanceof Error ? e.message : i18n.t('sync_ai_propose_failed')
  } finally {
    diagnosisProposing.value = false
  }
}

function classificationLabel(value?: string) {
  const known = ["site_side", "cookie", "rate_limit", "proxy", "config",
                 "removed_books", "unknown"]
  return known.includes(String(value)) ? i18n.t('sync_ai_class_' + value) : (value || "")
}

function classificationClass(value?: string) {
  if (value === "config" || value === "rate_limit") return "bg-amber-100 text-amber-700 dark:bg-amber-900 dark:text-amber-300"
  if (value === "site_side" || value === "cookie" || value === "proxy") return "bg-blue-100 text-blue-700 dark:bg-blue-900 dark:text-blue-300"
  return "bg-gray-100 text-gray-600 dark:bg-gray-800 dark:text-gray-300"
}

// The store keeps polling the active task, so reload the diagnosis whenever the
// selected task changes (including the first render after a page load).
watch(() => activeTask.value?.id, (id) => {
  if (id) void loadDiagnosis(id)
})

function changeSelection(action: "all" | "invert" | "clear") {
  const ids = new Set(selected.value)
  for (const { id } of visibleSources.value) {
    if (action === "clear" || (action === "invert" && ids.has(id))) ids.delete(id)
    else ids.add(id)
  }
  selectedSourceIds.value = [...ids]
}

function reviewSelection(onlySelected: boolean) {
  sourceQuery.value = ""
  selectedOnly.value = onlySelected
}

async function loadAutoSyncSettings() {
  try {
    const res = await api.get<any>("/admin/settings/auto-sync")
    autoSyncEnabled.value = res.enabled
    autoSyncTime.value = res.time || "03:00"
    autoSyncIntervalHours.value = Number(res.interval_hours || 0)
  } catch {
    // Settings are admin-only; ignore for non-admin visitors.
  }
}

async function saveAutoSyncSettings() {
  autoSyncSaving.value = true
  autoSyncError.value = ""
  autoSyncSaved.value = false
  try {
    const res = await api.put<any>("/admin/settings/auto-sync", {
      enabled: autoSyncEnabled.value,
      time: autoSyncTime.value,
      interval_hours: Number(autoSyncIntervalHours.value || 0),
    })
    autoSyncEnabled.value = res.enabled
    autoSyncTime.value = res.time
    autoSyncIntervalHours.value = Number(res.interval_hours || 0)
    autoSyncSaved.value = true
  } catch (e) {
    autoSyncError.value = e instanceof Error ? e.message : i18n.t('sync_auto_save_failed')
  } finally {
    autoSyncSaving.value = false
  }
}

async function startCrawl() {
  if (busy.value || !validPageLimit.value) return
  pageError.value = ""
  if (selectedSourceIds.value.length === 0) {
    pageError.value = i18n.t('sync_please_select_source')
    return
  }
  starting.value = true
  batchDone.value = 0
  try {
    const created: any[] = []
    const failures: string[] = []
    const failedIds: string[] = []
    const maxPages = syncMaxPages.value
    for (const id of selectedSourceIds.value) {
      if (!syncableSources.value.some((s: any) => s.id === id)) continue
      try {
        const task = await api.post<any>("/crawl/tasks", { source: id, max_pages: maxPages })
        created.push(task)
      } catch (e) {
        failures.push(sourceName({ source: id }) + " · " + (e instanceof Error ? e.message : i18n.t('sync_failed_start')))
        failedIds.push(id)
      }
      batchDone.value++
    }
    if (created.length > 0) {
      await crawlStore.setTask(created[0])
    }
    await loadTasks()
    if (failures.length) {
      selectedSourceIds.value = failedIds
      reviewSelection(true)
      pageError.value = [i18n.t('sync_batch_result', { created: created.length, failed: failures.length }), ...failures].join("\n")
      return
    }
    if (created.length && route.name === "sync" && syncView.value === "start") {
      taskQuery.value = ""
      statusFilter.value = ""
      await selectView("tasks")
      window.scrollTo(0, 0)
    }
  } catch (e) {
    pageError.value = e instanceof Error ? e.message : i18n.t('sync_failed_start')
  } finally {
    starting.value = false
  }
}

async function startBookshelfSync() {
  if (busy.value) return
  pageError.value = ""
  bookshelfResults.value = []
  if (selectedSourceIds.value.length === 0) {
    pageError.value = i18n.t('sync_please_select_source')
    return
  }
  bookshelfSyncing.value = true
  batchDone.value = 0
  try {
    for (const id of selectedSourceIds.value) {
      if (!syncableSources.value.some((s: any) => s.id === id)) continue
      try {
        const result = await api.post<any>("/sync/bookshelf", { source_id: id })
        bookshelfResults.value.push({
          source_id: id,
          source_name: sourceName({ source: id }),
          ok: true,
          total: result.total || 0,
        })
      } catch (e) {
        bookshelfResults.value.push({
          source_id: id,
          source_name: sourceName({ source: id }),
          ok: false,
          error: e instanceof Error ? e.message : i18n.t('sync_failed_start'),
        })
      }
      batchDone.value++
    }
    const failed = bookshelfResults.value.filter(r => !r.ok)
    if (failed.length) {
      selectedSourceIds.value = failed.map(r => r.source_id)
      reviewSelection(true)
    }
  } finally {
    bookshelfSyncing.value = false
  }
}

async function taskAction(task: any, action: string) {
  pageError.value = ""
  try {
    const updated = await api.post<any>(`/crawl/tasks/${task.id}/${action}`)
    const merged = { ...task, ...updated }
    const idx = tasks.value.findIndex((t) => t.id === task.id)
    if (idx !== -1) tasks.value[idx] = merged
    if (crawlStore.activeTask?.id === task.id) {
      await crawlStore.setTask(merged)
    }
  } catch (e) {
    pageError.value = e instanceof Error ? e.message : i18n.t('sync_failed_action')
  }
}

async function cancelTaskById(task: any) {
  if (!confirm(i18n.t('sync_cancel_confirm'))) return
  await taskAction(task, "cancel")
}

async function moveTaskFront(task: any) {
  await taskAction(task, "move-front")
}

async function pauseTask() {
  if (activeTask.value) await taskAction(activeTask.value, "pause")
}

async function resumeTask() {
  if (activeTask.value) await taskAction(activeTask.value, "resume")
}

async function cancelTask() {
  if (activeTask.value) await cancelTaskById(activeTask.value)
}

async function deleteTask(task: any) {
  if (!confirm(i18n.t('sync_delete_confirm'))) return
  pageError.value = ""
  historyNotice.value = ""
  try {
    await api.delete<any>(`/crawl/tasks/${task.id}`)
    tasks.value = tasks.value.filter((t) => t.id !== task.id)
    if (crawlStore.activeTask?.id === task.id) crawlStore.clear()
  } catch (e) {
    pageError.value = e instanceof Error ? e.message : i18n.t('sync_delete_failed')
  }
}

async function clearHistory() {
  if (!confirm(i18n.t('sync_clear_history_confirm'))) return
  pageError.value = ""
  historyNotice.value = ""
  try {
    const res = await api.post<any>("/crawl/tasks/clear-history")
    historyNotice.value = i18n.t('sync_clear_history_done', { n: res.deleted ?? 0 })
    await loadTasks()
  } catch (e) {
    pageError.value = e instanceof Error ? e.message : i18n.t('sync_clear_history_failed')
  }
}

onMounted(() => {
  window.scrollTo(0, 0)
  void loadSources()
  void loadTasks()
})

watch(syncView, (view) => {
  if (view === "schedule") void loadAutoSyncSettings()
}, { immediate: true })
</script>

<template>
  <div class="min-h-screen bg-paper dark:bg-gray-950 dark:text-gray-100">
    <NavBar />

    <main class="mx-auto max-w-5xl px-4 pb-16 pt-7 sm:px-6 sm:pt-10">
      <header class="mb-5 flex flex-wrap items-center justify-between gap-3 sm:mb-7">
        <h1 class="text-3xl font-semibold tracking-tight sm:text-4xl">{{ i18n.t('sync_title') }}</h1>
        <button v-if="syncView === 'tasks'" type="button" @click="loadTasks" :disabled="loadingTasks" class="min-h-10 rounded-lg border border-border bg-surface px-4 text-sm font-medium transition-colors hover:border-accent/40 disabled:opacity-50 dark:border-gray-700 dark:bg-gray-900">
          {{ i18n.t('sync_refresh') }}
        </button>
      </header>

      <nav :aria-label="i18n.t('sync_view_navigation')" class="mb-4 flex flex-wrap gap-1 rounded-xl border border-border bg-surface p-1.5 dark:border-gray-800 dark:bg-gray-900 sm:mb-6 sm:w-fit">
        <button
          v-for="view in syncViews"
          :key="view"
          type="button"
          :aria-pressed="view === syncView"
          class="min-h-10 flex-1 whitespace-nowrap rounded-lg px-3 py-2 text-sm font-medium transition-colors sm:flex-none sm:px-5"
          :class="view === syncView ? 'bg-accent text-white' : 'text-muted hover:bg-paper dark:text-gray-300 dark:hover:bg-gray-800'"
          @click="selectView(view)"
        >{{ i18n.t('sync_view_' + view) }}</button>
      </nav>

      <p v-if="pageError" role="alert" class="mb-4 whitespace-pre-line break-words rounded-xl border border-red-200 bg-surface p-4 text-sm text-red-700 dark:border-red-900 dark:bg-gray-900 dark:text-red-300">{{ pageError }}</p>

      <section v-if="auth.user && syncView === 'start'" class="rounded-2xl border border-border bg-surface p-4 dark:border-gray-800 dark:bg-gray-900 sm:p-6">
        <div class="mb-2 flex min-h-10 flex-wrap items-center justify-between gap-2">
          <h2 class="text-lg font-semibold">{{ auth.isAdmin ? i18n.t('sync_start_full') : i18n.t('sync_start_my') }}</h2>
          <button v-if="selected.size || selectedOnly" type="button" :aria-pressed="selectedOnly" @click="reviewSelection(!selectedOnly)"
            class="min-h-10 rounded-lg px-2 text-sm font-medium text-accent hover:bg-accent/10 aria-pressed:bg-accent/10">
            {{ i18n.t(selectedOnly ? 'books_all_sources' : 'sync_review') }} ({{ selectedOnly ? syncableSources.length : selected.size }})
          </button>
        </div>

        <template v-if="syncableSources.length">
          <SourceSearch v-model="sourceQuery" class="mb-1" />
          <div class="mb-2 flex flex-wrap items-center gap-x-3 text-sm sm:gap-x-4">
            <span role="status" class="text-xs text-muted dark:text-gray-300">
              {{ i18n.t('sync_visible_sources', { n: visibleSources.length, total: syncableSources.length }) }}
            </span>
            <button v-if="!selectedOnly" :disabled="busy || !visibleSources.length" @click="changeSelection('all')" class="min-h-10 text-accent disabled:opacity-50">{{ i18n.t(sourceQuery.trim() ? 'sync_select_results' : 'sync_select_all') }}</button>
            <button v-if="!selectedOnly" :disabled="busy || !visibleSources.length" @click="changeSelection('invert')" class="min-h-10 text-accent disabled:opacity-50">{{ i18n.t('sync_select_invert') }}</button>
            <button :disabled="busy || selected.size === hiddenSelected" @click="changeSelection('clear')" class="min-h-10 text-accent disabled:opacity-50">{{ i18n.t(sourceQuery.trim() ? 'sync_clear_results' : 'sync_select_none') }}</button>
          </div>
        </template>

        <div class="mb-3 grid max-h-64 grid-cols-1 gap-2 overflow-y-auto sm:grid-cols-2 lg:max-h-80 lg:grid-cols-3">
          <label
            v-for="s in visibleSources"
            :key="s.id"
            class="flex cursor-pointer items-start gap-2 rounded-lg border px-3 py-2.5"
            :class="selected.has(s.id) ? 'border-accent bg-accent/10 dark:border-emerald-400 dark:bg-emerald-900/40' : 'border-border hover:border-accent/50 dark:border-gray-700'"
          >
            <input type="checkbox" :value="s.id" v-model="selectedSourceIds" :disabled="busy" class="mt-0.5 size-4 shrink-0 rounded" />
            <span class="min-w-0">
              <span class="block text-sm font-medium truncate">{{ s.name }}</span>
              <span class="block truncate text-xs text-muted dark:text-gray-400" :title="s.id">{{ [sourceHost(s.url), s.id].filter(Boolean).join(' · ') }}</span>
              <span
                v-if="s.sync_interval_seconds != null && s.sync_interval_seconds > 0"
                class="block text-xs text-amber-600 dark:text-amber-400 truncate"
              >{{ i18n.t('admin_sync_interval_badge', { seconds: s.sync_interval_seconds }) }}</span>
            </span>
          </label>
          <p v-if="sourcesLoading" class="col-span-full py-4 text-center text-sm">{{ i18n.t('home_loading') }}</p>
          <p v-else-if="sourcesFailed" class="col-span-full py-4 text-center text-sm" role="alert">
            {{ i18n.t('sources_failed') }}
            <button class="ml-3 text-accent underline" @click="loadSources">{{ i18n.t('try_again') }}</button>
          </p>
          <p v-else-if="syncableSources.length === 0" class="col-span-full text-sm text-muted dark:text-gray-400 py-4 text-center">{{ i18n.t('sync_no_sources') }}
            <router-link class="ml-2 text-accent underline" to="/settings?tab=yuedu">{{ i18n.t('admin_yuedu_import_personal') }}</router-link>
          </p>
          <p v-else-if="!visibleSources.length" role="status" class="col-span-full py-4 text-center text-sm">
            {{ i18n.t('sources_no_match') }}
            <button @click="reviewSelection(false)" class="ml-2 min-h-10 text-accent underline">{{ i18n.t('books_clear') }}</button>
          </p>
        </div>

        <div v-if="syncableSources.length" class="mb-3 flex flex-wrap items-center gap-x-3 border-t border-border pt-3 text-sm dark:border-gray-700">
          <span class="font-semibold">{{ i18n.t('sync_selected_count', { n: selected.size }) }}</span>
          <button v-if="hiddenSelected" class="min-h-10 text-xs text-accent underline" @click="reviewSelection(true)">{{ i18n.t('sync_hidden_selected', { n: hiddenSelected }) }}</button>
        </div>
        <div class="mb-2 flex flex-wrap items-center gap-2">
          <label class="inline-flex w-full items-center gap-2 text-sm sm:w-auto">
            <span class="text-muted dark:text-gray-400">{{ i18n.t('sync_max_pages') }}</span>
            <input
              type="number"
              min="0" step="1" required :disabled="busy" :aria-invalid="!validPageLimit"
              v-model.number="syncMaxPages"
              class="min-h-10 w-24 rounded-lg border border-border bg-paper px-2 py-1.5 text-sm dark:border-gray-700 dark:bg-gray-800"
            />
          </label>
          <button @click="startCrawl" :disabled="busy || !selected.size || !validPageLimit" class="min-h-11 grow rounded-lg bg-accent px-4 text-sm font-medium text-white hover:opacity-90 disabled:opacity-50 sm:grow-0">
            {{ starting ? i18n.t('sync_starting') : i18n.t('sync_import_books') }}
          </button>
          <button @click="startBookshelfSync" :disabled="busy || !selected.size" class="min-h-11 grow rounded-lg border border-accent px-4 text-sm font-medium text-accent hover:bg-accent/10 disabled:opacity-50 sm:grow-0">
            {{ bookshelfSyncing ? i18n.t('sync_starting') : i18n.t('sync_import_bookshelf') }}
          </button>
        </div>
        <p v-if="!validPageLimit" role="alert" class="mb-3 text-sm text-red-600 dark:text-red-300">{{ i18n.t('sync_invalid_pages') }}</p>
        <p v-else class="mb-3 text-xs leading-relaxed" :class="syncMaxPages === 0 ? 'text-amber-700 dark:text-amber-300' : 'text-muted dark:text-gray-400'">{{ i18n.t('sync_max_pages_hint') }}</p>
        <p v-if="busy" role="status" class="mb-3 text-sm text-accent">{{ i18n.t('sync_batch_progress', { done: batchDone, total: selected.size }) }}</p>
        <p v-if="throttledSources.length" class="text-xs text-amber-600 dark:text-amber-400 mb-3">{{ i18n.t('sync_interval_hint', { count: throttledSources.length }) }}</p>
        <div v-if="bookshelfResults.length" class="mt-3 space-y-1 break-words text-sm">
          <p v-if="!bookshelfSyncing && bookshelfResults.some(r => !r.ok)" role="status">{{ i18n.t('sync_shelf_retry') }}</p>
          <p
            v-for="r in bookshelfResults"
            :key="r.source_id"
            :class="r.ok ? 'text-green-700 dark:text-green-400' : 'text-red-600'"
          >{{ r.source_name }}: {{ r.ok ? i18n.t('sync_bookshelf_done', { n: r.total }) : r.error }}</p>
        </div>

        <router-link v-if="auth.isAdmin" :to="{ name: 'settings', query: { tab: 'sync' } }" class="mt-4 inline-flex min-h-10 items-center gap-2 text-sm font-medium text-accent hover:underline">
          {{ i18n.t('admin_tab_sync') }} <span aria-hidden="true">→</span>
        </router-link>
      </section>

      <section v-if="auth.isAdmin && syncView === 'schedule'" class="rounded-2xl border border-border bg-surface p-4 dark:border-gray-800 dark:bg-gray-900 sm:p-6">
        <h2 class="mb-4 text-lg font-semibold">{{ i18n.t('sync_auto_title') }}</h2>
          <div class="flex flex-wrap items-center gap-3">
            <label class="inline-flex items-center gap-2 text-sm cursor-pointer">
              <input type="checkbox" v-model="autoSyncEnabled" class="rounded" />
              {{ i18n.t('sync_auto_enable') }}
            </label>
            <label class="inline-flex items-center gap-2 text-sm">
              <span class="text-muted dark:text-gray-400">{{ i18n.t('sync_auto_mode') }}</span>
              <select
                v-model.number="autoSyncIntervalHours"
                class="px-2 py-1.5 rounded border border-border dark:border-gray-700 text-sm bg-paper dark:bg-gray-800"
              >
                <option :value="0">{{ i18n.t('sync_auto_mode_daily') }}</option>
                <option v-for="hours in [1, 2, 3, 4, 6, 8, 12, 24]" :key="hours" :value="hours">
                  {{ i18n.t('sync_auto_every_hours', { n: hours }) }}
                </option>
              </select>
            </label>
            <label v-if="autoSyncIntervalHours === 0" class="inline-flex items-center gap-2 text-sm">
              <span class="text-muted dark:text-gray-400">{{ i18n.t('sync_auto_time') }}</span>
              <input
                type="time"
                v-model="autoSyncTime"
                class="px-2 py-1.5 rounded border border-border dark:border-gray-700 text-sm bg-paper dark:bg-gray-800"
              />
            </label>
            <button
              @click="saveAutoSyncSettings"
              :disabled="autoSyncSaving"
              class="px-3 py-1.5 rounded bg-accent text-white text-xs font-medium hover:opacity-90 disabled:opacity-50"
            >{{ autoSyncSaving ? i18n.t('sync_auto_saving') : i18n.t('sync_auto_save') }}</button>
          </div>
          <p v-if="autoSyncError" class="text-xs text-red-600 mt-2">{{ autoSyncError }}</p>
          <p v-else-if="autoSyncSaved" class="text-xs text-green-600 mt-2">{{ i18n.t('sync_auto_saved') }}</p>
          <p class="text-xs text-muted dark:text-gray-400 mt-2">{{ i18n.t('sync_auto_hint') }}</p>
      </section>

      <div v-if="syncView === 'tasks'" class="grid items-start gap-4" :class="{ 'lg:grid-cols-2': showTaskDetails }">
        <section class="min-w-0 rounded-2xl border border-border bg-surface p-4 dark:border-gray-800 dark:bg-gray-900 sm:p-6">
          <div class="mb-4 flex flex-wrap items-center justify-between gap-2">
            <h2 class="text-lg font-semibold">{{ i18n.t('sync_recent_tasks') }}</h2>
            <div class="flex flex-wrap items-center gap-2">
              <select v-if="tasks.length" v-model="statusFilter" :aria-label="i18n.t('sync_status_filter')" class="min-h-10 rounded-lg border border-border bg-paper px-2 text-sm dark:border-gray-700 dark:bg-gray-800">
                <option value="">{{ i18n.t('sync_all_statuses') }} ({{ matchingTasks.length }})</option>
                <option v-for="status in statusOptions" :key="status" :value="status">
                  {{ statusText(status) }} ({{ statusCounts[status] || 0 }})
                </option>
              </select>
              <button
                v-if="!taskQuery.trim() && !statusFilter && tasks.some((t) => terminal.includes(t.status))"
                @click="clearHistory"
                class="text-xs px-2 py-1 rounded border border-red-300 text-red-600 dark:text-red-400 hover:bg-red-50 dark:hover:bg-red-950"
              >{{ i18n.t('sync_clear_history') }}</button>
            </div>
          </div>
          <SourceSearch v-if="tasks.length" v-model="taskQuery" class="mb-3" />
          <p v-if="historyNotice" class="text-xs text-green-600 dark:text-green-400 mb-3">{{ historyNotice }}</p>
          <p v-if="loadingTasks && !tasks.length" class="text-sm text-muted">{{ i18n.t('sync_loading') }}</p>
          <p v-else-if="tasks.length === 0" class="text-sm text-muted">{{ i18n.t('sync_no_tasks') }}</p>
          <p v-else-if="!visibleTasks.length" role="status" class="py-5 text-sm text-muted dark:text-gray-300">
            {{ i18n.t('sync_no_matching_tasks') }}
            <button class="ml-2 min-h-10 text-accent underline" @click="taskQuery = ''; statusFilter = ''">{{ i18n.t('books_clear') }}</button>
          </p>
          <div v-else class="max-h-[55vh] divide-y divide-border overflow-y-auto lg:max-h-[65vh]">
            <div
              v-for="task in visibleTasks"
              :key="task.id"
              class="cursor-pointer rounded-lg px-2 py-3 transition-colors hover:bg-accent/5"
              :class="{ 'bg-accent/10 dark:bg-emerald-900/40': activeTask?.id === task.id }"
              @click="selectTask(task)"
            >
              <div class="mb-1 flex flex-wrap items-center justify-between gap-2">
                <button type="button" :aria-pressed="activeTask?.id === task.id" @click.stop="selectTask(task)" class="min-w-0 break-all text-left text-sm font-medium hover:text-accent">{{ sourceName(task) }}</button>
                <div class="flex flex-wrap items-center gap-2">
                  <span class="text-xs px-2 py-0.5 rounded-full" :class="task.status === 'completed' ? 'bg-green-100 text-green-700' : task.status === 'completed_with_errors' ? 'bg-amber-100 text-amber-700' : task.status === 'failed' || task.status === 'cancelled' ? 'bg-red-100 text-red-700' : 'bg-blue-100 text-blue-700'">{{ statusText(task.status) }}</span>
                  <button v-if="task.status === 'running' || task.status === 'pending'" @click.stop="taskAction(task, 'pause')" class="text-xs px-2 py-1 rounded border border-border dark:border-gray-700 hover:bg-accent/5">{{ i18n.t('sync_pause') }}</button>
                  <button v-if="task.status === 'paused'" @click.stop="taskAction(task, 'resume')" class="text-xs px-2 py-1 rounded border border-green-600 text-green-700 dark:text-green-400 hover:bg-green-50 dark:hover:bg-green-950">{{ i18n.t('sync_resume') }}</button>
                  <button v-if="task.status === 'pending' || task.status === 'paused'" @click.stop="moveTaskFront(task)" class="text-xs px-2 py-1 rounded border border-accent text-accent hover:bg-accent/10">{{ i18n.t('sync_top') }}</button>
                  <button v-if="!terminal.includes(task.status)" @click.stop="cancelTaskById(task)" class="text-xs px-2 py-1 rounded border border-red-500 text-red-600 dark:text-red-400 hover:bg-red-50 dark:hover:bg-red-950">{{ i18n.t('sync_cancel') }}</button>
                  <button v-if="deletable.includes(task.status)" @click.stop="deleteTask(task)" class="text-xs px-2 py-1 rounded border border-red-300 text-red-500 dark:text-red-400 hover:bg-red-50 dark:hover:bg-red-950">{{ i18n.t('sync_delete') }}</button>
                </div>
              </div>
              <div class="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-muted dark:text-gray-400">
                <span>{{ task.mode || i18n.t('sync_mode') }}</span>
                <span v-if="task.max_pages > 0">{{ i18n.t('sync_pages') }} {{ task.progress?.pages_checked || 0 }}/{{ task.max_pages }}</span>
                <span v-else>{{ i18n.t('sync_pages') }} {{ task.progress?.pages_checked || 0 }} ({{ i18n.t('sync_unlimited') }})</span>
                <span>{{ i18n.t('sync_books') }} {{ task.progress?.books_found || 0 }}</span>
                <span v-if="task.priority !== undefined">{{ i18n.t('sync_priority') }} {{ task.priority }}</span>
                <span v-if="task.finished_at">{{ i18n.t('sync_finished') }} {{ new Date(task.finished_at).toLocaleString() }}</span>
              </div>
              <div v-if="task.max_pages > 0" class="h-1 rounded bg-gray-200 dark:bg-gray-700 overflow-hidden mt-2">
                <div class="h-full bg-accent" :style="{ width: Math.min(100, Math.round(((task.max_pages > 0 ? (task.progress?.pages_checked || 0) / task.max_pages : 0)) * 100)) + '%' }"></div>
              </div>
              <div v-if="task.error" class="mt-2 break-words text-xs text-red-600 dark:text-red-400">{{ task.error }}</div>
              <details v-if="task.result?.details?.length" class="mt-2 text-xs" @click.stop>
                <summary class="cursor-pointer text-accent">{{ i18n.t('sync_book_details', { n: task.result.details.length }) }}</summary>
                <div class="mt-2 space-y-1 pl-3 border-l border-border dark:border-gray-700">
                  <div v-for="detail in task.result.details" :key="detail.url || detail.title" class="flex flex-wrap gap-x-2 gap-y-1">
                    <span v-if="!detail.truncated" :class="detail.filtered ? 'text-gray-500' : detail.synced === false || detail.failed_chapters?.length ? 'text-red-600 dark:text-red-400' : 'text-green-700 dark:text-green-400'">{{ i18n.t(detail.filtered ? 'sync_filtered' : detail.synced === false ? 'sync_failed' : detail.failed_chapters?.length ? 'sync_completed_with_errors' : 'sync_synced') }}</span>
                    <span>{{ detail.title || detail.name || detail.url }}</span>
                    <span v-if="detail.error" class="text-red-600 dark:text-red-400">{{ detail.error }}</span>
                    <span v-if="detail.filtered" class="text-gray-500">{{ detail.filter_type }}: {{ detail.filter_value }}</span>
                    <span v-if="detail.failed_chapters?.length" class="text-red-600 dark:text-red-400">{{ i18n.t('sync_chapters_failed') }} {{ detail.failed_chapters.length }}</span>
                  </div>
                </div>
              </details>
            </div>
          </div>
        </section>

        <section v-if="activeTask && showTaskDetails" ref="selectedTaskPanel" class="min-w-0 scroll-mt-28 rounded-2xl border border-border bg-surface p-4 dark:border-gray-800 dark:bg-gray-900 sm:p-6">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <h2 class="text-lg font-semibold">{{ i18n.t('sync_selected_task') }}</h2>
            <span class="text-xs px-2 py-1 rounded-full" :class="activeTask.status === 'running' ? 'bg-blue-100 text-blue-700' : activeTask.status === 'paused' ? 'bg-amber-100 text-amber-700' : activeTask.status === 'completed_with_errors' ? 'bg-amber-100 text-amber-700' : activeTask.status === 'failed' ? 'bg-red-100 text-red-700' : 'bg-gray-100 text-gray-600'">{{ statusText(activeTask.status) }}</span>
          </div>
          <p class="mt-2 break-words text-sm font-medium">{{ sourceName(activeTask) }}</p>
          <p class="mb-4 mt-1 break-all font-mono text-xs text-muted dark:text-gray-400">{{ activeTask.id }}</p>
          <p v-if="crawlStore.error" role="alert" class="mb-3 break-words text-sm text-red-600 dark:text-red-300">
            {{ i18n.t('sync_poll_failed') }}
            <button @click="crawlStore.setTask(activeTask)" class="ml-2 min-h-10 text-accent underline">{{ i18n.t('try_again') }}</button>
          </p>
          <div v-if="activeTask.max_pages > 0" class="h-2 rounded bg-gray-200 dark:bg-gray-700 overflow-hidden mb-2">
            <div class="h-full bg-accent transition-all" :style="{ width: activeProgress + '%' }"></div>
          </div>
          <div class="mb-3 flex flex-wrap items-center gap-x-5 gap-y-1 text-xs text-muted dark:text-gray-400">
            <span v-if="activeTask.max_pages > 0">{{ i18n.t('sync_pages') }} {{ activeTask.progress?.pages_checked || 0 }} / {{ activeTask.max_pages }}</span>
            <span v-else>{{ i18n.t('sync_pages') }} {{ activeTask.progress?.pages_checked || 0 }} ({{ i18n.t('sync_unlimited') }})</span>
            <span>{{ i18n.t('sync_found') }} {{ activeCounts.books_found ?? 0 }}</span>
            <span v-if="activeTask.priority !== undefined">{{ i18n.t('sync_priority') }} {{ activeTask.priority }}</span>
          </div>
          <div v-if="activeTask.progress?.current_book || activeTask.progress?.current_chapter" class="mb-3 flex flex-wrap gap-x-3 gap-y-1 text-xs text-muted dark:text-gray-400">
            <span>{{ [activeTask.progress?.current_book, activeTask.progress?.current_chapter].filter(Boolean).join(" · ") }}</span>
            <span v-if="activeTask.progress?.current_toc_pages_done">{{ i18n.t('sync_toc_pages_read', { n: activeTask.progress.current_toc_pages_done }) }}</span>
            <span v-if="activeTask.progress?.current_content_pages_done">{{ i18n.t('sync_chapter_pages_fetched', { n: activeTask.progress.current_content_pages_done }) }}</span>
            <span v-if="activeTask.progress?.current_images_total">{{ i18n.t('sync_images_progress', { done: activeTask.progress.current_images_done || 0, total: activeTask.progress.current_images_total }) }}</span>
          </div>
          <div class="grid grid-cols-3 gap-2 text-center mb-4">
            <div class="p-2 rounded bg-green-50 dark:bg-green-950">
              <div class="text-sm font-semibold text-green-700 dark:text-green-400">{{ activeCounts.books_synced ?? 0 }}</div>
              <div class="text-xs text-muted">{{ i18n.t('sync_synced') }}</div>
            </div>
            <div class="p-2 rounded bg-red-50 dark:bg-red-950">
              <div class="text-sm font-semibold text-red-700 dark:text-red-400">{{ activeCounts.books_failed ?? 0 }}</div>
              <div class="text-xs text-muted">{{ i18n.t('sync_failed') }}</div>
            </div>
            <div class="p-2 rounded bg-blue-50 dark:bg-blue-950">
              <div class="text-sm font-semibold text-blue-700 dark:text-blue-400">{{ activeCounts.chapters_created ?? 0 }}</div>
              <div class="text-xs text-muted">{{ i18n.t('sync_chapters') }}</div>
            </div>
          </div>
          <div class="flex flex-wrap gap-2">
            <button v-if="activeTask.status === 'running' || activeTask.status === 'pending'" @click="pauseTask" class="px-3 py-1.5 text-xs rounded border border-border dark:border-gray-700 hover:bg-accent/5">{{ i18n.t('sync_pause') }}</button>
            <button v-if="activeTask.status === 'paused'" @click="resumeTask" class="px-3 py-1.5 text-xs rounded border border-green-600 text-green-700 dark:text-green-400 hover:bg-green-50 dark:hover:bg-green-950">{{ i18n.t('sync_resume') }}</button>
            <button v-if="activeTask.status === 'pending' || activeTask.status === 'paused'" @click="moveTaskFront(activeTask)" class="px-3 py-1.5 text-xs rounded border border-accent text-accent hover:bg-accent/10">{{ i18n.t('sync_top') }}</button>
            <button v-if="!terminal.includes(activeTask.status)" @click="cancelTask" class="px-3 py-1.5 text-xs rounded border border-red-500 text-red-600 dark:text-red-400 hover:bg-red-50 dark:hover:bg-red-950">{{ i18n.t('sync_cancel') }}</button>
            <button v-if="deletable.includes(activeTask.status)" @click="deleteTask(activeTask)" class="px-3 py-1.5 text-xs rounded border border-red-300 text-red-500 dark:text-red-400 hover:bg-red-50 dark:hover:bg-red-950">{{ i18n.t('sync_delete') }}</button>
          </div>
          <p v-if="activeTask.error" class="mt-3 break-words text-xs text-red-600 dark:text-red-400">{{ activeTask.error }}</p>

          <!-- AI diagnosis: explains the failure, proposes (never applies) changes -->
          <div v-if="canDiagnose && (diagnosisWorthwhile || diagnosis)" class="mt-4 pt-4 border-t border-border dark:border-gray-700">
            <div class="flex items-center justify-between gap-2 mb-2">
              <h3 class="text-sm font-semibold">{{ i18n.t('sync_ai_title') }}</h3>
              <button
                @click="runDiagnosis"
                :disabled="diagnosisLoading"
                class="px-3 py-1.5 text-xs rounded border border-accent text-accent hover:bg-accent/10 disabled:opacity-50 shrink-0"
              >{{ diagnosisLoading
                   ? i18n.t('sync_ai_running')
                   : (diagnosis ? i18n.t('sync_ai_rerun') : i18n.t('sync_ai_run')) }}</button>
            </div>
            <p class="text-[11px] text-muted dark:text-gray-400 mb-2">{{ i18n.t('sync_ai_hint') }}</p>

            <p v-if="diagnosisError" class="text-xs text-red-500 break-words">{{ diagnosisError }}</p>
            <p v-else-if="diagnosisNotice" class="text-xs text-green-600 dark:text-green-400">{{ diagnosisNotice }}</p>

            <div v-if="diagnosis" class="space-y-3">
              <div class="flex flex-wrap items-center gap-2">
                <span class="text-[11px] px-2 py-0.5 rounded-full" :class="classificationClass(diagnosis.classification)">
                  {{ classificationLabel(diagnosis.classification) }}
                </span>
                <span class="text-[11px] text-muted dark:text-gray-400">
                  {{ i18n.t('sync_ai_confidence', { level: diagnosis.confidence || '?' }) }}
                  · {{ diagnosis.model }}
                </span>
              </div>

              <p class="text-sm text-ink whitespace-pre-wrap break-words">{{ diagnosis.summary }}</p>

              <div v-if="diagnosis.reasoning?.length">
                <p class="text-[11px] font-medium text-muted dark:text-gray-400 mb-1">{{ i18n.t('sync_ai_reasoning') }}</p>
                <ul class="list-disc pl-4 space-y-0.5">
                  <li v-for="(line, i) in diagnosis.reasoning" :key="i" class="text-xs text-ink break-words">{{ line }}</li>
                </ul>
              </div>

              <div v-if="diagnosis.next_steps?.length">
                <p class="text-[11px] font-medium text-muted dark:text-gray-400 mb-1">{{ i18n.t('sync_ai_next') }}</p>
                <ol class="list-decimal pl-4 space-y-0.5">
                  <li v-for="(line, i) in diagnosis.next_steps" :key="i" class="text-xs text-ink break-words">{{ line }}</li>
                </ol>
              </div>

              <div v-if="diagnosis.proposed_changes?.length">
                <p class="text-[11px] font-medium text-muted dark:text-gray-400 mb-1">
                  {{ i18n.t('sync_ai_proposals', { n: diagnosis.proposed_changes.length }) }}
                </p>
                <div class="space-y-2">
                  <div
                    v-for="(change, i) in diagnosis.proposed_changes"
                    :key="i"
                    class="p-2 rounded border border-border dark:border-gray-700 text-xs"
                  >
                    <div class="flex items-center gap-2 mb-1">
                      <code class="text-accent break-all">{{ change.path }}</code>
                      <span class="text-[10px] px-1.5 py-0.5 rounded bg-gray-100 dark:bg-gray-800">{{ change.risk }}</span>
                      <span
                        v-if="change.mismatch"
                        class="text-[10px] px-1.5 py-0.5 rounded bg-amber-100 text-amber-700 dark:bg-amber-900 dark:text-amber-300"
                      >{{ i18n.t('sync_ai_stale') }}</span>
                    </div>
                    <p class="text-muted dark:text-gray-400 break-words">{{ i18n.t('sync_ai_current') }}<code class="break-all">{{ change.current || '—' }}</code></p>
                    <p class="text-muted dark:text-gray-400 break-words">{{ i18n.t('sync_ai_suggest') }}<code class="break-all">{{ change.new_text ?? change.new }}</code></p>
                    <p v-if="change.reason" class="mt-1 text-muted dark:text-gray-400 break-words">{{ change.reason }}</p>
                  </div>
                </div>
                <div class="flex flex-wrap items-center gap-2 mt-2">
                  <button
                    v-if="!diagnosis.change_id"
                    @click="proposeSourceChange"
                    :disabled="diagnosisProposing"
                    class="px-3 py-1.5 text-xs rounded bg-accent text-white font-medium hover:opacity-90 disabled:opacity-50"
                  >{{ diagnosisProposing ? i18n.t('sync_ai_proposing') : i18n.t('sync_ai_propose') }}</button>
                  <span v-else class="text-xs text-green-600 dark:text-green-400">{{ i18n.t('sync_ai_proposed') }}</span>
                </div>
              </div>
              <p v-else class="text-[11px] text-muted dark:text-gray-400">{{ i18n.t('sync_ai_no_change') }}</p>
            </div>
          </div>
        </section>
      </div>
    </main>
  </div>
</template>
