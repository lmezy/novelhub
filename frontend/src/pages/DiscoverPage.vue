<script setup lang="ts">
import { computed, nextTick, onActivated, onMounted, onUnmounted, ref, watch } from "vue"
import { onBeforeRouteLeave } from "vue-router"
import { api } from "../api/client"
import NavBar from "../components/NavBar.vue"
import { useAuthStore } from "../stores/auth"
import { useI18nStore } from "../stores/i18n"

interface Hit {
  matchMode?: "keyword" | "vector"
  book_id: string
  title: string
  author?: string
  cover?: string | null
  is_r18?: boolean
  similarity: number
  excerpt?: string
  quote?: string
  quote_source?: "description" | "excerpt"
  chapter_title?: string
  chapter_id?: string
}

interface SearchResponse {
  has_more?: boolean
  anchor_token?: string
  items: Hit[]
  source_title?: string
  ai_status?: "off" | "unconfigured" | "interpret_failed" | "verify_failed" | "no_candidates" | "verified" | "local_fallback"
  search_mode?: "keyword" | "vector"
  intent?: { scene: string; avoid: string } | null
}

const i18n = useI18nStore()
const props = defineProps<{ bookId: string }>()
const auth = useAuthStore()

const query = ref("")
const loading = ref(false)
const error = ref("")
const hits = ref<Hit[]>([])
const useAI = ref(false)
const recentQueries = ref<string[]>([])
const historyLimit = 20
const storageKey = computed(() => auth.user?.id ? `novelhub_discover_${auth.user.id}` : "")
const keywordSearch = ref(false)
const aiStatus = ref<SearchResponse["ai_status"]>("off")
const intent = ref<SearchResponse["intent"]>(null)
const sourceBookId = computed(() => props.bookId)
const sourceTitle = ref("")
const searched = ref(false)
let activeSearch: AbortController | undefined
let submitted = { query: "", book_id: null as string | null, use_ai: false }
const pageSize = 24
const nextKeywordPage = ref<number | null>(null)
const moreProfiles = ref(false)
const paging = ref(false)
let anchorToken: string | undefined
const profileIds = new Set<string>()
let savedScroll = 0
let openedBook: { id: string; top: number } | undefined
function bookCard(id: string) {
  return document.querySelector<HTMLElement>(`[data-discovery-book="${CSS.escape(id)}"]`)
}
onBeforeRouteLeave(to => {
  savedScroll = window.scrollY
  const id = String(to.params.id || "")
  const card = to.name === "book-detail" && bookCard(id)
  openedBook = card ? { id, top: card.getBoundingClientRect().top } : undefined
})
onActivated(async () => {
  await nextTick()
  const card = openedBook && bookCard(openedBook.id)
  window.scrollTo(0, card && openedBook ? window.scrollY + card.getBoundingClientRect().top - openedBook.top : savedScroll)
})
const showCovers = computed(() => auth.user?.settings?.show_covers !== false)

function loadPreferences() {
  recentQueries.value = []
  useAI.value = false
  if (!storageKey.value) return
  try {
    useAI.value = localStorage.getItem(storageKey.value + "_ai") === "true"
    const saved: unknown = JSON.parse(localStorage.getItem(storageKey.value + "_history") || "[]")
    if (Array.isArray(saved)) {
      recentQueries.value = saved.filter((s): s is string => typeof s === "string" && !!s.trim()).slice(0, historyLimit)
    }
  } catch { /* Search still works when browser storage is unavailable. */ }
}

function savePreference(suffix: string, value: string) {
  if (!storageKey.value) return
  try { localStorage.setItem(storageKey.value + suffix, value) } catch { /* Keep the in-memory value. */ }
}

function syncPreferences(event: StorageEvent) {
  if (event.key === storageKey.value + "_history" || event.key === storageKey.value + "_ai" || event.key === null) {
    loadPreferences()
  }
}
onMounted(() => window.addEventListener("storage", syncPreferences))
onUnmounted(() => {
  window.removeEventListener("storage", syncPreferences)
  activeSearch?.abort()
})

function updateHistory(entries: string[]) {
  recentQueries.value = entries.slice(0, historyLimit)
  savePreference("_history", JSON.stringify(recentQueries.value))
}

function toggleAI() {
  useAI.value = !useAI.value
  savePreference("_ai", String(useAI.value))
  if (loading.value || paging.value) {
    activeSearch?.abort()
    activeSearch = new AbortController()
    loading.value = false
    paging.value = false
    searched.value = hits.value.length > 0
  }
}

function mergePage(res: SearchResponse, firstProfiles = false) {
  const mode = res.search_mode || "vector"
  const incoming = res.items.map(hit => ({ ...hit, matchMode: mode }))
  const merged = new Map<string, Hit>()
  for (const hit of firstProfiles ? [...incoming, ...hits.value] : [...hits.value, ...incoming]) {
    const previous = merged.get(hit.book_id)
    if (!previous || (hit.matchMode === "vector" && previous.matchMode === "keyword")) merged.set(hit.book_id, hit)
  }
  hits.value = [...merged.values()]
  if (mode === "vector") {
    for (const hit of incoming) profileIds.add(hit.book_id)
    moreProfiles.value = !!res.has_more && incoming.length > 0
    anchorToken = res.anchor_token
  }
}

function requestPage(keywords: boolean, page: number, signal: AbortSignal) {
  return api.post<SearchResponse>("/rag/library/search", {
    ...submitted, top_k: pageSize, page, keyword_only: keywords,
    use_ai: !keywords && submitted.use_ai,
    ...(!keywords && profileIds.size ? { seen_books: [...profileIds], anchor_token: anchorToken } : {}),
  }, signal)
}

async function loadMore(keywords: boolean) {
  if (paging.value || loading.value || !activeSearch) return
  const { signal } = activeSearch
  paging.value = true
  error.value = ""
  try {
    const originalSize = hits.value.length
    do {
      const page = keywords ? nextKeywordPage.value : 1
      if (page === null) break
      const res = await requestPage(keywords, page, signal)
      if (signal.aborted) return
      if (!keywords && res.search_mode === "keyword") {
        moreProfiles.value = false
        aiStatus.value = res.ai_status || "off"
        break
      }
      mergePage(res)
      if (keywords) nextKeywordPage.value = res.has_more ? page + 1 : null
      else aiStatus.value = res.ai_status || "off"
    } while (keywords && nextKeywordPage.value !== null && hits.value.length === originalSize)
  } catch (e) {
    if (!signal.aborted) error.value = e instanceof Error ? e.message : i18n.t("discover_failed")
  } finally {
    if (!signal.aborted) paging.value = false
  }
}

async function search(payload: { query?: string; book_id?: string }) {
  activeSearch?.abort()
  const controller = new AbortController()
  activeSearch = controller
  loading.value = true
  searched.value = true
  error.value = ""
  hits.value = []
  aiStatus.value = "off"
  intent.value = null
  keywordSearch.value = false
  submitted = { query: payload.query || "", book_id: payload.book_id || null, use_ai: useAI.value }
  profileIds.clear()
  anchorToken = undefined
  paging.value = false
  moreProfiles.value = false
  nextKeywordPage.value = null
  let keywordRequest: Promise<void> | undefined
  async function firstKeywords() {
    try {
      const res = await requestPage(true, 0, controller.signal)
      if (controller.signal.aborted) return
      mergePage(res)
      sourceTitle.value = res.source_title || ""
      keywordSearch.value = true
      nextKeywordPage.value = res.has_more ? 1 : null
    } catch {
      if (!controller.signal.aborted) nextKeywordPage.value = 0
    }
  }
  const startKeywords = () => keywordRequest ??= firstKeywords()
  const mayUseProfiles = submitted.use_ai || !submitted.query
  const previewTimer = mayUseProfiles ? window.setTimeout(startKeywords, 700) : undefined
  try {
    const res = await requestPage(false, 0, controller.signal)
    if (controller.signal.aborted) return
    window.clearTimeout(previewTimer)
    mergePage(res, res.search_mode === "vector")
    sourceTitle.value = res.source_title || ""
    aiStatus.value = res.ai_status || "off"
    intent.value = res.intent
    if (res.search_mode === "keyword") {
      keywordSearch.value = true
      nextKeywordPage.value = res.has_more ? 1 : null
    } else {
      await startKeywords()
    }
  } catch (e) {
    if (!controller.signal.aborted) {
      error.value = e instanceof Error ? e.message : i18n.t("discover_failed")
      if (mayUseProfiles) await startKeywords()
    }
  } finally {
    window.clearTimeout(previewTimer)
    if (keywordRequest) await keywordRequest
    if (!controller.signal.aborted) loading.value = false
  }
}

function runTextSearch() {
  const text = query.value.trim()
  if (!canSearch.value) return
  if (text) updateHistory([text, ...recentQueries.value.filter(entry => entry !== text)])
  void search({ book_id: sourceBookId.value, query: text })
}

function scoreLabel(similarity: number): number {
  return Math.round(Math.max(0, Math.min(1, Number(similarity) || 0)) * 100)
}

const canSearch = computed(() => !!(sourceBookId.value || query.value.trim()) && !loading.value)

watch([storageKey, sourceBookId], ([key, bookId], previous) => {
  if (key !== previous?.[0]) loadPreferences()
  sourceTitle.value = ""
  query.value = bookId ? "" : recentQueries.value[0] || ""
  if (bookId && key) {
    void search({ book_id: bookId })
  } else {
    activeSearch?.abort()
    searched.value = false
    loading.value = false
    hits.value = []
    aiStatus.value = "off"
    intent.value = null
    error.value = ""
  }
}, { immediate: true })
</script>

<template>
  <div class="min-h-screen bg-paper dark:bg-gray-950 dark:text-gray-100">
    <NavBar />

    <main class="mx-auto max-w-5xl px-4 pb-16 pt-7 sm:px-6 sm:pt-10">
      <header class="mb-5 sm:mb-7">
        <h1 class="text-3xl font-semibold tracking-tight sm:text-4xl">{{ i18n.t('discover_title') }}</h1>
        <p class="mt-2 max-w-lg text-sm leading-relaxed text-muted dark:text-gray-400">{{ sourceBookId
          ? (sourceTitle ? i18n.t('discover_source_title', { title: sourceTitle }) : i18n.t('discover_from_book'))
          : i18n.t('discover_hint') }}</p>
      </header>

      <form class="rounded-2xl border border-border bg-surface p-4 dark:border-gray-800 dark:bg-gray-900 sm:p-6" @submit.prevent="runTextSearch">
        <label for="discover-query" class="mb-2 block text-sm font-medium">{{ i18n.t(sourceBookId ? 'discover_focus' : 'discover_query_label') }}</label>
        <textarea
          id="discover-query"
          v-model="query"
          rows="4"
          :placeholder="i18n.t('discover_placeholder')"
          class="w-full resize-y rounded-xl border border-border bg-paper px-3 py-3 text-base leading-relaxed dark:border-gray-700 dark:bg-gray-950 sm:text-sm"
        ></textarea>
        <div v-if="recentQueries.length" class="mt-3">
          <div class="flex items-center justify-between gap-3 text-sm">
            <span>{{ i18n.t('discover_history') }}</span>
            <button type="button" class="text-muted hover:underline dark:text-gray-400" @click="updateHistory([])">{{ i18n.t('discover_history_clear') }}</button>
          </div>
          <ul class="mt-1 flex max-h-28 flex-wrap gap-2 overflow-y-auto py-1">
            <li v-for="entry in recentQueries" :key="entry" class="max-w-full">
              <button type="button" :title="entry" class="block max-w-full truncate rounded-md border border-border px-2.5 py-1.5 text-sm hover:border-accent dark:border-gray-700" @click="query = entry">{{ entry }}</button>
            </li>
          </ul>
        </div>
        <button type="button" role="switch" :aria-checked="useAI" class="mt-3 flex min-h-11 items-center gap-2 text-sm" @click="toggleAI">
          <span aria-hidden="true" class="inline-flex h-6 w-10 shrink-0 items-center rounded-full p-0.5 transition-colors" :class="useAI ? 'bg-accent' : 'bg-gray-400 dark:bg-gray-600'">
            <span class="h-5 w-5 rounded-full bg-white shadow transition-transform" :class="{ 'translate-x-4': useAI }"></span>
          </span>
          {{ i18n.t('discover_use_ai') }}
        </button>
        <div class="mt-3 flex flex-wrap items-center gap-x-4 gap-y-2">
          <button
            type="submit"
            :disabled="!canSearch"
            class="min-h-11 rounded-lg bg-accent px-5 py-2 text-sm font-medium text-white transition-opacity hover:opacity-90 disabled:opacity-50"
          >{{ loading ? i18n.t('discover_searching') : i18n.t('discover_search') }}</button>
          <router-link v-if="sourceBookId" to="/discover" class="text-sm font-medium text-accent hover:underline">
            {{ i18n.t('discover_text_only') }}
          </router-link>
          <router-link v-if="auth.isAdmin" :to="{ name: 'settings', query: { tab: 'ai' } }" class="inline-flex min-h-10 items-center text-sm font-medium text-accent hover:underline">
            {{ i18n.t('discover_index_link') }}
          </router-link>
        </div>
      </form>

      <div v-if="intent" class="mt-4 text-sm leading-relaxed">
        <p><strong>{{ i18n.t('discover_ai_scene') }}</strong> {{ intent.scene }}</p>
        <p v-if="intent.avoid"><strong>{{ i18n.t('discover_ai_avoid') }}</strong> {{ intent.avoid }}</p>
      </div>
      <p v-if="loading && submitted.use_ai && submitted.query && keywordSearch && !hits.length" role="status" class="mt-4 text-sm text-muted dark:text-gray-400">
        {{ i18n.t('discover_preview_empty') }}
      </p>
      <p v-if="aiStatus === 'unconfigured' || aiStatus === 'interpret_failed' || aiStatus === 'verify_failed' || aiStatus === 'local_fallback'" role="status" class="mt-4 text-sm text-muted dark:text-gray-400">
        {{ i18n.t(`discover_ai_${aiStatus}`) }}
      </p>
      <p v-if="error" role="alert" class="mt-5 break-words rounded-xl border border-red-200 bg-surface p-4 text-sm text-red-700 dark:border-red-900 dark:bg-gray-900 dark:text-red-300">{{ error }}</p>
      <p v-else-if="searched && !loading && !hits.length" role="status" class="mt-5 rounded-xl border border-border bg-surface p-4 text-sm text-muted dark:border-gray-800 dark:bg-gray-900 dark:text-gray-400">{{ i18n.t(keywordSearch ? 'discover_keyword_empty' : aiStatus === 'verified' ? 'discover_ai_empty' : 'discover_empty') }}</p>

      <section v-if="hits.length" class="mt-6" aria-labelledby="discover-results">
        <h2 id="discover-results" aria-live="polite" class="mb-3 text-lg font-semibold">{{ i18n.t(loading && submitted.use_ai && submitted.query && keywordSearch && !profileIds.size ? 'discover_preview_results' : 'discover_results', { count: hits.length }) }}</h2>
        <ul class="grid gap-3 sm:grid-cols-2">
          <li v-for="hit in hits" :key="hit.book_id" :data-discovery-book="hit.book_id" class="min-w-0">
            <router-link
              :to="{ name: 'book-detail', params: { id: hit.book_id } }"
              class="flex h-full min-w-0 gap-3 rounded-xl border border-border bg-surface p-3.5 no-underline transition-colors hover:border-accent/50 dark:border-gray-800 dark:bg-gray-900 sm:gap-4 sm:p-4"
            >
              <img
                v-if="showCovers && hit.cover"
                :src="hit.cover"
                alt=""
                class="aspect-[2/3] w-[4.5rem] shrink-0 self-start rounded-md bg-paper object-cover dark:bg-gray-800"
                loading="lazy"
                decoding="async"
              />
              <div class="min-w-0 flex-1">
                <h3 class="break-words text-base font-semibold leading-snug">{{ hit.title }}</h3>
                <p v-if="hit.author" class="mt-1 truncate text-xs text-muted dark:text-gray-400">{{ hit.author }}</p>
                <p v-if="hit.quote_source === 'description'" class="mt-2 text-xs text-muted dark:text-gray-400">{{ i18n.t('discover_description') }}</p>
                <p v-else-if="hit.chapter_id" class="mt-2 truncate text-xs text-muted dark:text-gray-400">{{ hit.chapter_title || i18n.t('discover_chapter_excerpt') }}</p>
                <blockquote v-if="hit.quote" class="mt-2 border-l-2 border-accent pl-2 text-sm leading-relaxed">{{ hit.quote }}</blockquote>
                <p v-else-if="hit.excerpt" class="mt-2 line-clamp-3 whitespace-pre-line break-words text-sm leading-relaxed text-muted dark:text-gray-400">{{ hit.excerpt }}</p>
                <div class="mt-3 flex flex-wrap gap-1.5">
                  <span class="text-xs text-muted dark:text-gray-400">{{ i18n.t(hit.quote ? 'discover_verified_hit' : hit.matchMode === 'keyword' ? 'discover_keyword_hit' : 'discover_profile_hit') }}</span>
                  <span v-if="!hit.quote" class="rounded-md bg-accent/10 px-2 py-1 text-xs font-medium tabular-nums text-accent">{{ i18n.t('discover_similarity', { score: scoreLabel(hit.similarity) }) }}</span>
                  <span v-if="hit.is_r18" class="rounded-md bg-red-500/10 px-2 py-1 text-xs text-red-700 dark:text-red-300">R18</span>
                </div>
              </div>
            </router-link>
          </li>
        </ul>
      </section>
      <div v-if="!loading" class="mt-4 flex flex-wrap gap-3">
        <button v-if="nextKeywordPage !== null" type="button" :disabled="paging" class="rounded-lg border border-border px-4 py-2 text-sm dark:border-gray-700" @click="loadMore(true)">{{ i18n.t('discover_more_keywords') }}</button>
        <button v-if="moreProfiles && (!submitted.use_ai || useAI)" type="button" :disabled="paging" class="rounded-lg border border-border px-4 py-2 text-sm dark:border-gray-700" @click="loadMore(false)">{{ i18n.t('discover_more_profiles') }}</button>
        <span v-if="paging" role="status" class="self-center text-sm text-muted">{{ i18n.t('discover_searching') }}</span>
      </div>
    </main>
  </div>
</template>
