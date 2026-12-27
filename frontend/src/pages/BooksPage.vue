<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, watch } from "vue"
import { onBeforeRouteLeave, useRoute, useRouter } from "vue-router"
import { api } from "../api/client"
import { streamGet } from "../api/stream"
import BookCard from "../components/BookCard.vue"
import NavBar from "../components/NavBar.vue"
import SnippetText from "../components/SnippetText.vue"
import { useAuthStore } from "../stores/auth"
import type { Book } from "../stores/books"
import { useBooksStore } from "../stores/books"
import { useI18nStore } from "../stores/i18n"

type SearchField = "title" | "author" | "chapter_title" | "description" | "content" | "tags" | "category"
type MatchMode = "exact" | "fuzzy"
type SearchTab = "local" | "sources"

interface CategoryItem { id: string; name: string; color?: string | null; is_r18?: boolean }
interface SourceItem { id: string; name: string; enabled: boolean; owner_id?: string | null }
interface HomeSection { category_id: string; category_name: string; category_color?: string | null; total: number; books: Book[] }
interface HomeData { total: number; latest: Book[]; sections: HomeSection[] }
interface BookPage { items: Book[]; total: number; offset: number; limit: number }
interface SearchHit {
  type: "book" | "chapter"
  id: string
  book_id?: string
  title: string
  book_title?: string
  author?: string
  snippet?: string
  // ``/api/search/advanced`` attaches the local cover (the search index does
  // not carry one), so a result row can show the book's picture.
  cover?: string | null
  cover_url?: string | null
  matched_fields?: string[]
  matched_chapter?: { id: string; book_id: string; title: string; snippet?: string }
}
interface Condition {
  enabled: boolean
  field: SearchField
  mode: MatchMode
  value: string
}
// ``activeConditions()`` drops ``enabled`` and the blank rows; the page cache key
// has to be built from exactly what was sent to the API.
type ActiveCondition = Pick<Condition, "field" | "mode" | "value">
interface RemoteBook {
  source_id: string
  source_name: string
  name: string
  author: string
  url: string
  cover_url?: string | null
  intro?: string | null
  kind?: string | null
  latest_chapter?: string | null
  word_count?: string | null
  in_library: boolean
  book_id?: string | null
}
// One book source's slice of a fan-out search. ``pending`` means the site has
// not answered yet, which is what makes the streamed view useful: a fast source
// paints while a slow one is still running.
interface SourceGroup {
  source_id: string
  source_name: string
  items: RemoteBook[]
  pending: boolean
  error: string | null
  elapsed_ms: number
}

const route = useRoute()
const router = useRouter()
const auth = useAuthStore()
const booksStore = useBooksStore()
const i18n = useI18nStore()

// ``/novels`` and ``/comics`` reuse this page with a fixed ``kind`` so the
// library can be split without duplicating the search and filter logic.
const props = withDefaults(
  defineProps<{ kind?: "novel" | "comic" | "" }>(),
  { kind: "" },
)
const bookKind = computed<"" | "novel" | "comic">(() =>
  props.kind === "novel" || props.kind === "comic" ? props.kind : "",
)
const listPath = computed(() =>
  bookKind.value === "comic" ? "/comics" : bookKind.value === "novel" ? "/novels" : "/books",
)
const kindTitle = computed(() =>
  bookKind.value === "comic"
    ? i18n.t("comics_title")
    : bookKind.value === "novel"
      ? i18n.t("novels_title")
      : i18n.t("books_title"),
)
const libraryKinds = [
  { path: "/books", value: "", label: "kind_all" },
  { path: "/novels", value: "novel", label: "kind_novels" },
  { path: "/comics", value: "comic", label: "kind_comics" },
] as const

const categories = ref<CategoryItem[]>([])
const categoryManagerOpen = ref(false)
const managedCategories = ref<CategoryItem[]>([])
const categoryName = ref("")
const categoryR18 = ref(false)
const categoryBusy = ref(false)
const categoryError = ref("")
const sources = ref<SourceItem[]>([])
const navigationPending = ref(true)
const sourcesFailed = ref(false)
const canSync = computed(() => sources.value.some(s => s.enabled && (auth.isAdmin || s.owner_id === auth.user?.id)))
const compact = ref(localStorage.getItem("novelhub:compact") === "1")
const filtersOpen = ref(false)
const gridClass = computed(() => compact.value
  ? "grid grid-cols-3 gap-2 sm:grid-cols-4 lg:grid-cols-6 xl:grid-cols-7"
  : "grid grid-cols-2 gap-3 sm:grid-cols-3 lg:grid-cols-5 xl:grid-cols-6")
watch(compact, value => localStorage.setItem("novelhub:compact", value ? "1" : "0"))
const home = ref<HomeData | null>(null)
const homeSources = ref<{ source: SourceItem; total: number; books: Book[] }[]>([])
const page = ref<BookPage>({ items: [], total: 0, offset: 0, limit: 24 })
const results = ref<SearchHit[]>([])
const searchTotal = ref(0)
const loading = ref(false)
const error = ref("")
const selectedIds = ref<string[]>([])
const managingBooks = ref(false)
const actionBusy = ref(false)
const searchQuery = ref("")
const searchField = ref<SearchField>("title")

// ---- advanced / source search state ----
const searchTab = ref<SearchTab>("local")
const advancedOpen = ref(false)
const advancedActive = ref(false)
const match = ref<"and" | "or">("and")
// Book-level 正文 AND: each condition may hit a different chapter of the same book.
const aggregate = ref<"chapter" | "book">("chapter")
const conditions = ref<Condition[]>([
  { enabled: true, field: "title", mode: "exact", value: "" },
])
const advancedResults = ref<SearchHit[]>([])
const advancedTotal = ref(0)
const advancedSearching = ref(false)
const advancedError = ref("")
const sourceSearchId = ref("")
const sourceQuery = ref("")
const remoteResults = ref<RemoteBook[]>([])
const remoteTotal = ref(0)
const remoteSearching = ref(false)
const syncingUrl = ref("")
// "all" fans one keyword out to every enabled source at once; "one" keeps the
// original single-source search (and its ``page``/``limit`` shape).
const sourceScope = ref<"all" | "one">("all")
const sourceGroups = ref<SourceGroup[]>([])
const sourceFailureCount = computed(() => sourceGroups.value.filter(g => g.error).length)
const sourceQueryUsed = ref("")
// Per-source result cap. The fan-out multiplies it by the number of sources, so
// it stays a single number the user can raise intentionally.
const sourceLimit = ref(20)
let sourceAbort: AbortController | null = null

// Versioned like the page cache below so a snapshot with shorter snippets is
// abandoned instead of repainting the previous build's excerpts.
const ADVANCED_CACHE_KEY = "novelhub:advanced-search-cache:v3"
// Local search results are paged 40 at a time and every page used to be a fresh
// ``/search/advanced`` call.  Keeping the pages that were already fetched makes
// "next page" / going back instant instead of re-running the query.
//
// ``:v3`` because body snippets now include more surrounding text; old cached
// pages would otherwise keep showing the shorter excerpts.
const SEARCH_PAGES_KEY = "novelhub:books-search-pages:v3"
const SEARCH_PAGES_MAX = 12
const isAdvancedRoute = computed(() => String(route.query.advanced || "") === "1")

function scopedKey(key: string) {
  const user = auth.user
  return key + ":" + JSON.stringify([user?.id, user?.role, user?.r18_enabled, user?.non_r18_enabled])
}

function readSessionCache<T>(key: string): T | null {
  try {
    const raw = sessionStorage.getItem(scopedKey(key))
    return raw ? (JSON.parse(raw) as T) : null
  } catch {
    return null
  }
}

function writeSessionCache(key: string, value: unknown) {
  try { sessionStorage.setItem(scopedKey(key), JSON.stringify(value)) } catch { /* storage is optional */ }
}

interface CachedPage { hits: SearchHit[]; total: number }
type PageCache = Record<string, CachedPage>

function readPageCache(): PageCache {
  const all = readSessionCache<PageCache>(SEARCH_PAGES_KEY)
  return all && typeof all === "object" ? all : {}
}

function readCachedPage(key: string): CachedPage | null {
  return readPageCache()[key] || null
}

function writeCachedPage(key: string, page: CachedPage) {
  const all = readPageCache()
  all[key] = page
  const keys = Object.keys(all)
  if (keys.length > SEARCH_PAGES_MAX) {
    for (const stale of keys.slice(0, keys.length - SEARCH_PAGES_MAX)) delete all[stale]
  }
  writeSessionCache(SEARCH_PAGES_KEY, all)
}

// Advanced search paging is keyed by the condition set *and* the offset.  The
// view keeps one "last page" snapshot in ADVANCED_CACHE_KEY, and the route
// watcher restores from it on every query change: writing only the offset-keyed
// page made the watched route change reload the page being left behind, so
// "上一页" moved the page number while the list stayed on the current page.
function advancedCacheKey(conds: ActiveCondition[], matchMode: "and" | "or", offset: number,
                          aggregateMode: "chapter" | "book" = "chapter") {
  return `adv|${bookKind.value}|${matchMode}|${aggregateMode}|${JSON.stringify(conds)}|${offset}`
}

function rememberAdvancedPage(conds: ActiveCondition[], matchMode: "and" | "or", hits: SearchHit[],
                              total: number, offset: number,
                              aggregateMode: "chapter" | "book" = "chapter") {
  writeCachedPage(advancedCacheKey(conds, matchMode, offset, aggregateMode), { hits, total })
  writeSessionCache(ADVANCED_CACHE_KEY, {
    conditions: conditions.value,
    match: matchMode,
    aggregate: aggregateMode,
    kind: bookKind.value,
    results: hits,
    total,
    offset,
  })
}

const activeCategory = computed(() => String(route.query.category || ""))
const activeSource = computed(() => String(route.query.source || route.query.source_id || ""))
// ``?all=1`` is the "whole library" view: every book of this kind, no category
// and no source filter.  Without it the home view offered a 查看全部 per
// category and per source, but no way to page through the library itself.
const browseAll = computed(() => String(route.query.all || "") === "1")
const currentOffset = computed(() => Math.max(0, Number(route.query.offset || 0) || 0))
const isSearching = computed(() => Boolean(String(route.query.q || "").trim()))
const isBrowsing = computed(() =>
  !isSearching.value && (browseAll.value || Boolean(activeCategory.value || activeSource.value))
)
const showCovers = computed(() => auth.user?.settings?.show_covers !== false)
const sourceNameMap = computed<Record<string, string>>(() => Object.fromEntries(sources.value.map((source) => [source.id, source.name])))
const activeCategoryItem = computed(() => categories.value.find((category) => category.name === activeCategory.value))
const allSelected = computed(() => page.value.items.length > 0 && page.value.items.every((book) => selectedIds.value.includes(book.id)))

// Result pages hold 40 hits.  The list used to offer only 上一页 / 下一页, so
// reaching page 12 of a 300-hit search meant eleven clicks.
const SEARCH_PAGE_SIZE = 40

// Typed page number for the "jump to page" box.  It mirrors whatever the URL
// says, so 上一页 / 下一页 / the jump box all leave the box in sync.
const pageJump = ref("")

const currentPageNumber = computed(() => Math.floor(currentOffset.value / SEARCH_PAGE_SIZE) + 1)
const browsePageSize = computed(() => page.value.limit || 24)
const browsePageNumber = computed(() => Math.floor(page.value.offset / browsePageSize.value) + 1)

function totalPages(total: number, size: number) {
  return Math.max(1, Math.ceil(Math.max(0, total) / (size || 1)))
}

// The box shows the page of *whichever* list is on screen: the search lists are
// driven by the route offset, the browse list by its own 24-item page.  Watching
// only the route offset left the box reading "3" while browse had moved on, and
// the next 跳转 then jumped to a page the number never described.
watch([currentPageNumber, browsePageNumber], ([searchPage, browse]) => {
  pageJump.value = String(isBrowsing.value ? browse : searchPage)
}, { immediate: true })

function jumpToTypedPage(handler: (offset: number) => void, total: number, size: number) {
  const typed = Math.trunc(Number(pageJump.value))
  const pages = totalPages(total, size)
  if (!Number.isFinite(typed) || typed < 1) {
    pageJump.value = String(currentPageNumber.value)
    return
  }
  const target = Math.min(typed, pages)
  pageJump.value = String(target)
  handler((target - 1) * size)
}

// An empty/broken cover must not leave a broken-image icon in the row; the
// template falls back to the same placeholder the book cards use.
function hitCover(hit: SearchHit) {
  return hit.cover || hit.cover_url || ""
}

function hitCoverFailed(hit: SearchHit) {
  hit.cover = ""
  hit.cover_url = ""
}

function hitBookId(hit: SearchHit) {
  if (hit.type === "book") return hit.matched_chapter?.book_id || hit.id
  return hit.book_id || hit.matched_chapter?.book_id || ""
}

const searchFields: { value: SearchField; label: string }[] = [
  { value: "title", label: "search_field_title" },
  { value: "author", label: "search_field_author" },
  { value: "chapter_title", label: "search_field_chapter_title" },
  { value: "description", label: "search_field_description" },
  { value: "content", label: "search_field_content" },
  { value: "tags", label: "search_field_tags" },
  { value: "category", label: "search_field_category" },
]
const fieldOptions = searchFields
const fuzzyFields: SearchField[] = ["title", "author", "chapter_title", "description", "content"]

const placeholder = computed(() => i18n.t("search_in_field", { field: i18n.t("search_field_" + searchField.value) }))
let navigationSeq = 0
let viewSeq = 0
let advancedSeq = 0
let remoteSeq = 0
let sourceListSeq = 0

async function loadNavigation() {
  const seq = ++navigationSeq
  navigationPending.value = true
  sourcesFailed.value = false
  const [categoryRows, sourceRows] = await Promise.allSettled([
    api.get<CategoryItem[]>(bookKind.value ? "/categories?kind=" + bookKind.value : "/categories"),
    api.get<SourceItem[]>("/sources"),
  ])
  if (seq !== navigationSeq) return
  navigationPending.value = false
  categories.value = categoryRows.status === "fulfilled" ? categoryRows.value : []
  sourcesFailed.value = sourceRows.status === "rejected"
  sources.value = sourceRows.status === "fulfilled" ? sourceRows.value.map(s => ({
    id: s.id, name: s.name || s.id, enabled: s.enabled, owner_id: s.owner_id,
  })) : []
  if (!sources.value.some(s => s.id === sourceSearchId.value)) {
    sourceSearchId.value = sources.value.find(s => s.enabled)?.id || ""
  }
  if (searchTab.value === "sources" && !sourceQueryUsed.value) void loadHomeSources()
}

async function toggleCategoryManager() {
  categoryManagerOpen.value = !categoryManagerOpen.value
  if (!categoryManagerOpen.value) return
  categoryError.value = ""
  categoryBusy.value = true
  try {
    managedCategories.value = await api.get<CategoryItem[]>("/categories")
  } catch {
    categoryError.value = i18n.t("books_categories_load_failed")
  } finally {
    categoryBusy.value = false
  }
}

async function addCategory() {
  const name = categoryName.value.trim()
  if (!name || categoryBusy.value) return
  categoryBusy.value = true
  categoryError.value = ""
  try {
    const created = await api.post<CategoryItem>("/categories", { name, is_r18: categoryR18.value })
    managedCategories.value = [...managedCategories.value, created].sort((a, b) => a.name.localeCompare(b.name))
    categoryName.value = ""
    categoryR18.value = false
    if (!bookKind.value) categories.value = managedCategories.value
  } catch (e) {
    categoryError.value = e instanceof Error ? e.message : i18n.t("book_category_create_failed")
  } finally {
    categoryBusy.value = false
  }
}

async function deleteCategory(category: CategoryItem) {
  if (categoryBusy.value || !confirm(i18n.t("books_category_remove_confirm", { name: category.name }))) return
  categoryBusy.value = true
  categoryError.value = ""
  try {
    await api.delete("/categories/" + encodeURIComponent(category.id))
    managedCategories.value = managedCategories.value.filter((item) => item.id !== category.id)
    categories.value = categories.value.filter((item) => item.id !== category.id)
    if (activeCategory.value === category.name) await router.push(listPath.value)
    else if (!isSearching.value && !isAdvancedRoute.value) await loadCurrentView()
  } catch (e) {
    categoryError.value = e instanceof Error ? e.message : i18n.t("books_category_remove_failed")
  } finally {
    categoryBusy.value = false
  }
}

async function loadHome(seq: number) {
  const params = new URLSearchParams({ section_limit: "6" })
  if (bookKind.value) params.set("kind", bookKind.value)
  const data = await api.get<HomeData>("/books/home?" + params)
  if (seq === viewSeq) home.value = data
}

// "Browse by source" lives on the 书源搜索 tab only; it used to be rendered on
// the home view as well, which made two places own the same blocks.
async function loadHomeSources() {
  const seq = ++sourceListSeq
  homeSources.value = []
  const results = await Promise.all(
    sources.value.map(async (source) => {
      try {
        const kindParam = bookKind.value ? "&kind=" + bookKind.value : ""
        const res = await api.get<BookPage>("/books/browse?source_id=" + encodeURIComponent(source.id) + "&limit=6" + kindParam)
        return { source, total: res.total, books: res.items }
      } catch {
        return { source, total: 0, books: [] }
      }
    }),
  )
  if (seq === sourceListSeq) homeSources.value = results.filter((r) => r.total > 0)
}

async function loadBrowse(seq: number) {
  const params = new URLSearchParams({ offset: String(currentOffset.value), limit: "24" })
  if (activeCategory.value) params.set("category", activeCategory.value)
  if (activeSource.value) params.set("source_id", activeSource.value)
  if (bookKind.value) params.set("kind", bookKind.value)
  const data = await api.get<BookPage>("/books/browse?" + params)
  if (seq === viewSeq) page.value = data
}

async function loadSearch(seq: number) {
  const q = String(route.query.q || "").trim()
  const field = (String(route.query.field || "title") as SearchField)
  searchQuery.value = q
  searchField.value = searchFields.some((item) => item.value === field) ? field : "title"
  // ``kind`` is part of the key: /novels and /comics must not share a page.
  const cacheKey = `${bookKind.value}|${q}|${searchField.value}|${currentOffset.value}`
  const cached = readCachedPage(cacheKey)
  if (cached) {
    results.value = cached.hits
    searchTotal.value = cached.total
    return
  }
  const response = await api.post<{ hits: SearchHit[]; total: number }>("/search/advanced", {
    conditions: [{ field: searchField.value, mode: fuzzyFields.includes(searchField.value) ? "fuzzy" : "exact", value: q }],
    match: "and",
    scope: "all",
    ...(bookKind.value ? { kind: bookKind.value } : {}),
    offset: currentOffset.value,
    limit: SEARCH_PAGE_SIZE,
  })
  if (seq !== viewSeq) return
  results.value = response.hits
  searchTotal.value = response.total
  writeCachedPage(cacheKey, { hits: response.hits, total: response.total })
}

async function loadCurrentView() {
  const seq = ++viewSeq
  advancedSeq++
  advancedSearching.value = false
  if (!isSearching.value) searchQuery.value = ""
  loading.value = true
  error.value = ""
  selectedIds.value = []
  // URL navigation resets the local advanced/source search views
  if (!isAdvancedRoute.value) advancedActive.value = false
  if (isSearching.value || isBrowsing.value || isAdvancedRoute.value) searchTab.value = "local"
  try {
    if (isSearching.value) await loadSearch(seq)
    else if (isAdvancedRoute.value) {
      const cached = readSessionCache<{ conditions: Condition[]; match: "and" | "or"; aggregate?: "chapter" | "book"; kind?: string; results: SearchHit[]; total: number; offset: number }>(ADVANCED_CACHE_KEY)
      // A cache filled on /novels must not leak into /comics.
      if (cached && (cached.kind || "") === bookKind.value) {
        conditions.value = cached.conditions
        match.value = cached.match
        aggregate.value = cached.aggregate === "book" ? "book" : "chapter"
        advancedActive.value = true
        // The snapshot only remembers the last page visited; prefer the page
        // cached for the offset in the URL, so an offset change (上一页 / 下一页)
        // does not repaint the previous page.
        const page = readCachedPage(advancedCacheKey(activeConditions(), cached.match, currentOffset.value, aggregate.value))
        advancedResults.value = page ? page.hits : cached.results
        advancedTotal.value = page ? page.total : cached.total
      } else {
        advancedActive.value = false
      }
    } else if (isBrowsing.value) await loadBrowse(seq)
    else await loadHome(seq)
  } catch (e) {
    if (seq === viewSeq) error.value = e instanceof Error ? e.message : i18n.t("search_failed")
  } finally {
    if (seq === viewSeq) loading.value = false
  }
}

function changeSearchPage(offset: number) {
  router.push({ path: listPath.value, query: { q: String(route.query.q || ""), field: String(route.query.field || "title"), offset: String(Math.max(0, offset)) } })
}

function submitSearch() {
  const q = searchQuery.value.trim()
  if (!q) {
    router.push({ path: listPath.value })
    return
  }
  advancedActive.value = false
  advancedOpen.value = false
  router.push({ path: listPath.value, query: { q, field: searchField.value } })
}

function openCategory(name: string) {
  router.push({ path: listPath.value, query: { category: name } })
}

function selectCategory(event: Event) {
  const category = (event.target as HTMLSelectElement).value
  router.push({ path: listPath.value, query: {
    ...(category ? { category } : { all: "1" }),
    ...(activeSource.value ? { source: activeSource.value } : {}),
  } })
}

function changeSource(event: Event) {
  const source = (event.target as HTMLSelectElement).value
  router.push({ path: listPath.value, query: {
    ...(activeCategory.value ? { category: activeCategory.value } : { all: "1" }),
    ...(source ? { source } : {}),
  } })
}

function searchByField(field: "author" | "tags" | "category", value: string) {
  router.push({ path: listPath.value, query: { field, q: value } })
}

function goToHit(hit: SearchHit) {
  if (hit.type === "book" && hit.matched_chapter) router.push("/books/" + hit.matched_chapter.book_id + "/chapters/" + hit.matched_chapter.id)
  else if (hit.type === "book") router.push("/books/" + hit.id)
  else if (hit.book_id) router.push("/books/" + hit.book_id + "/chapters/" + hit.id)
}

function toggleSelect(id: string) {
  selectedIds.value = selectedIds.value.includes(id) ? selectedIds.value.filter((item) => item !== id) : [...selectedIds.value, id]
}

function toggleBookManagement() {
  managingBooks.value = !managingBooks.value
  if (!managingBooks.value) selectedIds.value = []
}

function toggleAll() {
  selectedIds.value = allSelected.value ? [] : page.value.items.map((book) => book.id)
}

const favoriteBusy = ref(new Set<string>())
const favoriteError = ref(false)
async function toggleFavorite(book: Book) {
  if (favoriteBusy.value.has(book.id)) return
  favoriteBusy.value.add(book.id)
  favoriteError.value = false
  try { await booksStore.toggleFavorite(book) }
  catch { favoriteError.value = true }
  finally { favoriteBusy.value.delete(book.id) }
}

async function batchFavorite() {
  if (!selectedIds.value.length) return
  actionBusy.value = true
  try {
    await api.post("/books/batch-favorite", { ids: selectedIds.value })
    await loadCurrentView()
  } finally { actionBusy.value = false }
}

async function batchDelete() {
  if (!selectedIds.value.length || !confirm(i18n.t("books_batch_delete_confirm", { n: selectedIds.value.length }))) return
  actionBusy.value = true
  try {
    await api.post("/books/batch-delete", { ids: selectedIds.value })
    await loadCurrentView()
  } finally { actionBusy.value = false }
}

async function deleteCategoryBooks() {
  const category = activeCategoryItem.value
  if (!category || !confirm(i18n.t("books_category_delete_confirm", { name: category.name, n: page.value.total }))) return
  actionBusy.value = true
  try {
    await api.post("/books/batch-delete-by-category", { category_id: category.id })
    await router.push("/books")
  } finally { actionBusy.value = false }
}

async function deleteSourceBooks() {
  if (!activeSource.value || !confirm(i18n.t("books_source_delete_confirm", { name: sourceNameMap.value[activeSource.value] || activeSource.value, n: page.value.total }))) return
  actionBusy.value = true
  try {
    await api.post("/books/batch-delete-by-source", { source_id: activeSource.value })
    await router.push("/books")
  } finally { actionBusy.value = false }
}

// One "browse this source" block per source, listed on the 书源搜索 tab (it
// used to sit on the shelf page, where it competed with the shelf itself).
async function deleteSourceSection(section: { source: SourceItem; total: number }) {
  if (!auth.isAdmin || !section.total) return
  if (!confirm(i18n.t("books_source_delete_confirm", { name: section.source.name, n: section.total }))) return
  actionBusy.value = true
  try {
    await api.post("/books/batch-delete-by-source", { source_id: section.source.id })
    await loadHomeSources()
  } finally { actionBusy.value = false }
}

function changePage(offset: number) {
  router.push({ path: listPath.value, query: { ...route.query, offset: String(Math.max(0, offset)) } })
}

function changeAdvancedPage(offset: number) {
  const nextOffset = Math.max(0, offset)
  const cached = readSessionCache<{ conditions: Condition[]; match: "and" | "or"; aggregate?: "chapter" | "book" }>(ADVANCED_CACHE_KEY)
  if (cached) {
    conditions.value = cached.conditions
    match.value = cached.match
    aggregate.value = cached.aggregate === "book" ? "book" : "chapter"
  }
  void runAdvancedSearch(nextOffset)
}

// ---------- advanced search ----------

function toggleAdvanced() {
  advancedOpen.value = !advancedOpen.value
  if (advancedOpen.value && conditions.value.length === 0) {
    conditions.value = [{ enabled: true, field: "title", mode: "exact", value: "" }]
  }
}

function activeConditions() {
  return conditions.value
    .filter((c) => c.enabled && c.value.trim())
    .map((c) => ({ field: c.field, mode: c.mode, value: c.value.trim() }))
}

// Words to mark inside a result excerpt.  Both lists are derived from what the
// visible results were searched with -- the quick search from ``?q=`` and the
// advanced list from the condition rows -- so a restored page (session cache)
// marks its hits without re-running anything.
const advancedTerms = computed(() => activeConditions().map((c) => c.value))
const quickTerms = computed(() => (searchQuery.value.trim() ? [searchQuery.value.trim()] : []))

function addCondition() {
  conditions.value.push({ enabled: true, field: "title", mode: "exact", value: "" })
}

function removeCondition(index: number) {
  conditions.value.splice(index, 1)
}

async function runAdvancedSearch(offset = 0) {
  const seq = ++advancedSeq
  const conds = activeConditions()
  if (conds.length === 0) {
    advancedError.value = i18n.t("search_condition_placeholder")
    return
  }
  const cacheKey = advancedCacheKey(conds, match.value, offset, aggregate.value)
  const cachedPage = readCachedPage(cacheKey)
  if (cachedPage) {
    advancedResults.value = cachedPage.hits
    advancedTotal.value = cachedPage.total
    advancedActive.value = true
    // Refresh the session snapshot as well.  The route watcher below re-reads it
    // on every query change, so leaving the *previous* page in it put that page
    // straight back on screen ("上一页" changed the number but not the list).
    rememberAdvancedPage(conds, match.value, cachedPage.hits, cachedPage.total, offset, aggregate.value)
    await router.replace({ path: listPath.value, query: { advanced: "1", offset: String(offset) } })
    return
  }
  advancedSearching.value = true
  advancedError.value = ""
  try {
    const res = await api.post<{ hits: SearchHit[]; total: number }>("/search/advanced", {
      conditions: conds,
      match: match.value,
      aggregate: aggregate.value,
      scope: "all",
      ...(bookKind.value ? { kind: bookKind.value } : {}),
      offset,
      limit: SEARCH_PAGE_SIZE,
    })
    if (seq !== advancedSeq) return
    advancedResults.value = res.hits
    advancedTotal.value = res.total
    advancedActive.value = true
    rememberAdvancedPage(conds, match.value, res.hits, res.total, offset, aggregate.value)
    await router.replace({ path: listPath.value, query: { advanced: "1", offset: String(offset) } })
  } catch (e) {
    if (seq === advancedSeq) advancedError.value = e instanceof Error ? e.message : i18n.t("search_failed")
  } finally {
    if (seq === advancedSeq) advancedSearching.value = false
  }
}

// ---------- source search (remote book sources) ----------

/**
 * Search every enabled source at once and paint each site as it answers.
 *
 * The backend streams Server-Sent Events in completion order, so a source that
 * returns in 200 ms is visible long before a site that takes 15 s (or times
 * out). A source that fails stays in the list with its reason instead of
 * silently shrinking the result set.
 */
async function runAllSourceSearch() {
  const q = sourceQuery.value.trim()
  if (!q) return
  sourceAbort?.abort()
  const controller = new AbortController()
  sourceAbort = controller

  remoteSearching.value = true
  advancedError.value = ""
  sourceGroups.value = []
  sourceQueryUsed.value = q
  const byId = new Map<string, SourceGroup>()

  try {
    await streamGet(
      "/sources/search/stream",
      { q, limit: String(sourceLimit.value) },
      (event) => {
        if (sourceAbort !== controller) return
        if (event.type === "start") {
          // Seed every source as "pending" so the count of sites still running
          // is visible from the first frame.
          sourceGroups.value = sources.value.filter(s => s.enabled).map((source) => ({
            source_id: source.id,
            source_name: source.name,
            items: [],
            pending: true,
            error: null,
            elapsed_ms: 0,
          }))
          for (const group of sourceGroups.value) byId.set(group.source_id, group)
          return
        }
        if (event.type !== "source") return
        const items = (event.results || []) as RemoteBook[]
        const next: SourceGroup = {
          source_id: event.source_id,
          source_name: event.source_name,
          items,
          pending: false,
          error: event.error || null,
          elapsed_ms: event.elapsed_ms || 0,
        }
        const existing = byId.get(event.source_id)
        if (existing) {
          Object.assign(existing, next)
        } else {
          byId.set(event.source_id, next)
          sourceGroups.value = [...sourceGroups.value, next]
        }
        // Repaint: the array is mutated in place, so the list has to be
        // replaced for Vue to notice.
        sourceGroups.value = [...sourceGroups.value]
      },
      controller.signal,
    )
  } catch (e) {
    if (!controller.signal.aborted) {
      advancedError.value = e instanceof Error ? e.message : i18n.t("search_failed")
    }
  } finally {
    if (sourceAbort === controller) {
      sourceAbort = null
      remoteSearching.value = false
      for (const group of sourceGroups.value) {
        if (group.pending) group.error = i18n.t("search_incomplete")
        group.pending = false
      }
    }
  }
}

async function runSingleSourceSearch() {
  const seq = remoteSeq
  const q = sourceQuery.value.trim()
  if (!q) return
  if (!sourceSearchId.value) {
    advancedError.value = i18n.t("search_select_source")
    return
  }
  sourceAbort?.abort()
  sourceAbort = null
  remoteSearching.value = true
  advancedError.value = ""
  sourceGroups.value = []
  sourceQueryUsed.value = q
  try {
    const res = await queryOne(sourceSearchId.value, q)
    if (seq !== remoteSeq) return
    remoteResults.value = res.results || []
    remoteTotal.value = res.total
  } catch (e) {
    if (seq === remoteSeq) advancedError.value = e instanceof Error ? e.message : i18n.t("search_failed")
  } finally {
    if (seq === remoteSeq) remoteSearching.value = false
  }
}

function queryOne(id: string, query: string) {
  const params = new URLSearchParams({ q: query, page: "1", limit: String(sourceLimit.value) })
  return api.get<{ results: RemoteBook[]; total: number }>("/sources/" + encodeURIComponent(id) + "/search?" + params)
}

async function retrySource(group: SourceGroup) {
  if (group.pending) return
  group.pending = true
  group.error = null
  try {
    group.items = (await queryOne(group.source_id, sourceQueryUsed.value)).results || []
  } catch (e) {
    group.error = e instanceof Error ? e.message : i18n.t("search_failed")
  } finally {
    group.pending = false
  }
}

function openSources(searchNow = false) {
  if (searchNow || !sourceQuery.value) sourceQuery.value = searchQuery.value.trim()
  searchTab.value = "sources"
  if (searchNow) {
    sourceScope.value = "all"
    void runSourceSearch()
  }
}

function runSourceSearch() {
  if (!sourceQuery.value.trim()) return
  remoteSeq++
  remoteResults.value = []
  remoteTotal.value = 0
  syncMessage.value = ""
  return sourceScope.value === "all" ? runAllSourceSearch() : runSingleSourceSearch()
}

// Sources that answered with at least one book, in completion order. Empty
// answers are kept out of the way so a keyword that only three sites know about
// does not bury its hits under twenty "0 results" headers.
const filledSourceGroups = computed(() => sourceGroups.value.filter((group) => group.items.length))
const emptySourceGroups = computed(() => sourceGroups.value.filter((group) => !group.items.length))
const pendingSourceCount = computed(() => sourceGroups.value.filter((group) => group.pending).length)
const remoteResultCount = computed(() =>
  sourceScope.value === "all"
    ? sourceGroups.value.reduce((total, group) => total + group.items.length, 0)
    : remoteResults.value.length,
)

const syncMessage = ref("")
async function syncRemoteBook(item: RemoteBook) {
  if (syncingUrl.value) return
  syncingUrl.value = item.url
  try {
    const res = await api.post<{ book_id: string }>("/sync/book", {
      source_id: item.source_id,
      url: item.url,
    })
    item.in_library = true
    item.book_id = res.book_id
    syncMessage.value = i18n.t("search_remote_sync_done") + " · " + item.name
  } catch (e) {
    syncMessage.value = e instanceof Error ? e.message : i18n.t("search_sync_failed")
  } finally {
    syncingUrl.value = ""
  }
}

// Store the source view against the history entry the reader left. A fresh
// visit to /books must not reopen an unrelated search or contact remote sites.
interface SourceSnapshot {
  entry: string; path: string; scroll: number; query: string; used: string
  scope: "all" | "one"; id: string; limit: number; groups: SourceGroup[]
  items: RemoteBook[]; total: number
}
const sourceCache = "novelhub:source-view:v1"
let entry = ""
onBeforeRouteLeave(() => {
  if (searchTab.value !== "sources") {
    if (readSessionCache<SourceSnapshot>(sourceCache)?.entry === entry) writeSessionCache(sourceCache, null)
    return
  }
  writeSessionCache(sourceCache, {
    entry, path: route.fullPath, scroll: window.scrollY, query: sourceQuery.value, used: sourceQueryUsed.value,
    scope: sourceScope.value, id: sourceSearchId.value, limit: sourceLimit.value, groups: sourceGroups.value,
    items: remoteResults.value, total: remoteTotal.value,
  } satisfies SourceSnapshot)
})

watch(searchTab, tab => {
  if (tab === "local" && !loading.value) void loadCurrentView()
  if (tab === "sources" && !sourceQueryUsed.value && !navigationPending.value && !homeSources.value.length) {
    void loadHomeSources()
  }
})

watch([() => route.fullPath, bookKind], async ([path, kind], previous) => {
  if (!["books", "novels", "comics"].includes(String(route.name))) return
  const snapshot = readSessionCache<SourceSnapshot>(sourceCache)
  entry = history.state?.novelhubEntry || Math.random().toString(36).slice(2)
  history.replaceState({ ...history.state, novelhubEntry: entry }, "")
  const restore = snapshot?.entry === entry && snapshot.path === path
  if (!previous?.length || previous[1] !== kind) {
    homeSources.value = []
    sourceListSeq++
    void loadNavigation()
  }
  if (!restore) {
    loading.value = true
    searchTab.value = "local"
    await loadCurrentView()
    return
  }
  viewSeq++
  loading.value = false
  error.value = ""
  searchQuery.value = String(route.query.q || "")
  sourceQuery.value = snapshot.query
  sourceQueryUsed.value = snapshot.used
  sourceScope.value = snapshot.scope
  sourceSearchId.value = snapshot.id
  sourceLimit.value = snapshot.limit
  sourceGroups.value = snapshot.groups.map(g => g.pending ? { ...g, pending: false, error: i18n.t("search_incomplete") } : g)
  remoteResults.value = snapshot.items
  remoteTotal.value = snapshot.total
  searchTab.value = "sources"
  await nextTick()
  if (path === route.fullPath) window.scrollTo(0, snapshot.scroll)
}, { immediate: true })

// A fan-out search keeps a streaming request open for as long as the slowest
// source takes. Leaving the page must cancel it, otherwise a site that never
// answers keeps a request (and its sockets) alive behind the view.
onBeforeUnmount(() => {
  viewSeq++
  advancedSeq++
  remoteSeq++
  sourceAbort?.abort()
  sourceAbort = null
})
</script>

<template>
  <div class="min-h-screen bg-paper text-ink dark:bg-gray-950 dark:text-gray-100">
    <NavBar />

    <main class="mx-auto max-w-6xl px-4 pb-12 pt-4 sm:pt-7">
      <header class="mb-3 flex flex-wrap items-center justify-between gap-2 sm:mb-7">
        <h1 class="font-serif text-2xl font-semibold tracking-tight sm:text-5xl">{{ kindTitle }}</h1>
        <nav :aria-label="i18n.t('books_kind_switch')" class="flex flex-wrap items-center gap-1 rounded-xl border border-border bg-surface p-1 dark:border-gray-800 dark:bg-gray-900">
          <router-link
            v-for="kind in libraryKinds"
            :key="kind.path"
            :to="{ path: kind.path, query: isAdvancedRoute ? {} : { ...route.query, offset: undefined } }"
            class="library-choice"
            :aria-current="bookKind === kind.value ? 'page' : undefined"
          >{{ i18n.t(kind.label) }}</router-link>
        </nav>
      </header>

      <section class="library-search-panel mb-3 sm:mb-5" :aria-label="i18n.t('nav_search')">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <div class="flex flex-wrap gap-1" :aria-label="i18n.t('nav_search')" role="group">
            <button
              type="button"
              class="library-choice"
              :aria-pressed="searchTab === 'local'"
              @click="searchTab = 'local'"
            >{{ i18n.t('search_tab_local') }}</button>
            <button
              type="button"
              class="library-choice"
              :aria-pressed="searchTab === 'sources'"
              @click="openSources()"
            >{{ i18n.t('search_tab_sources') }}</button>
          </div>
          <button
            v-if="searchTab === 'local'"
            type="button"
            class="library-utility"
            :aria-expanded="advancedOpen"
            aria-controls="library-advanced-search"
            @click="toggleAdvanced"
          >{{ i18n.t(advancedOpen ? 'books_search_advanced_off' : 'search_advanced') }}</button>
        </div>

        <form
          v-if="searchTab === 'local'"
          class="library-search-row mt-3"
          role="search"
          :aria-label="i18n.t('search_tab_local')"
          @submit.prevent="submitSearch"
        >
          <select v-model="searchField" :aria-label="i18n.t('books_search_field')" class="max-w-[32%] shrink-0 border-r border-border bg-transparent px-2 text-xs dark:border-gray-700 sm:px-3">
            <option v-for="field in searchFields" :key="field.value" :value="field.value">{{ i18n.t(field.label) }}</option>
          </select>
          <input
            v-model="searchQuery"
            type="search"
            :aria-label="placeholder"
            :placeholder="placeholder"
            class="min-w-0 flex-1 bg-transparent px-2.5 text-sm outline-none sm:px-4"
          />
          <button type="submit" class="library-submit">{{ i18n.t('search_button') }}</button>
        </form>

        <form
          v-else
          class="mt-3 space-y-3"
          role="search"
          :aria-label="i18n.t('search_tab_sources')"
          @submit.prevent="runSourceSearch"
        >
          <div class="library-search-row">
            <input
              v-model="sourceQuery"
              type="search"
              :aria-label="i18n.t('search_source_query_placeholder')"
              :placeholder="i18n.t(sourceScope === 'all' ? 'search_source_query_placeholder' : 'search_condition_placeholder')"
              class="min-w-0 flex-1 bg-transparent px-3 text-sm outline-none sm:px-4"
            />
            <button type="submit" class="library-submit">{{ i18n.t('search_button') }}</button>
          </div>
          <div class="flex flex-wrap items-center gap-2">
            <select v-model="sourceScope" class="library-select" :aria-label="i18n.t('books_search_scope')">
              <option value="all">{{ i18n.t('search_scope_all') }}</option>
              <option value="one">{{ i18n.t('search_scope_one') }}</option>
            </select>
            <select v-if="sourceScope === 'one'" v-model="sourceSearchId" class="library-select max-w-full sm:max-w-64" :aria-label="i18n.t('search_select_source')">
              <option v-for="source in sources.filter(item => item.enabled)" :key="source.id" :value="source.id">{{ source.name }}</option>
            </select>
            <select v-model.number="sourceLimit" class="library-select" :aria-label="i18n.t('search_source_limit_hint')">
              <option v-for="n in [10, 20, 30, 50, 100]" :key="n" :value="n">{{ n }}{{ i18n.t('search_source_limit_suffix') }}</option>
            </select>
          </div>
        </form>
      </section>

      <section v-if="searchTab === 'local' && advancedOpen" id="library-advanced-search" class="mb-5 rounded-2xl border border-border bg-surface p-4 dark:border-gray-800 dark:bg-gray-900 sm:p-5">
        <div class="mb-3 flex flex-wrap items-center gap-2">
          <div class="flex rounded-lg border border-border dark:border-gray-700 overflow-hidden">
            <button
              @click="match = 'and'"
              class="text-xs px-3 py-2 transition-colors"
              :class="match === 'and' ? 'bg-accent text-white' : 'text-muted hover:bg-gray-100 dark:hover:bg-gray-800'"
            >{{ i18n.t('search_match_and') }}</button>
            <button
              @click="match = 'or'"
              class="text-xs px-3 py-2 transition-colors"
              :class="match === 'or' ? 'bg-accent text-white' : 'text-muted hover:bg-gray-100 dark:hover:bg-gray-800'"
            >{{ i18n.t('search_match_or') }}</button>
          </div>
          <span class="text-muted dark:text-gray-400 text-xs">{{ i18n.t('search_mode_label') }}</span>
          <label
            v-if="match === 'and'"
            class="flex cursor-pointer items-center gap-2 rounded-lg border px-3 py-2 text-xs transition-colors"
            :class="aggregate === 'book' ? 'border-accent text-accent' : 'border-border text-muted dark:border-gray-700'"
            :title="i18n.t('search_aggregate_hint')"
          >
            <input v-model="aggregate" type="checkbox" true-value="book" false-value="chapter" class="rounded" />
            <span>{{ i18n.t('search_aggregate_book') }}</span>
          </label>
        </div>

        <div class="space-y-3">
          <div
            v-for="(c, i) in conditions"
            :key="i"
            class="flex flex-wrap items-center gap-2 rounded-lg border border-border dark:border-gray-700 bg-paper dark:bg-gray-800 px-3 py-2"
          >
            <label class="flex items-center gap-1.5 text-xs text-muted dark:text-gray-400 cursor-pointer">
              <input v-model="c.enabled" type="checkbox" class="accent-accent h-4 w-4" />
              {{ i18n.t('search_condition') }} {{ i + 1 }}
            </label>
            <select
              v-model="c.field"
              class="px-2 py-1.5 rounded-md border border-border dark:border-gray-700 bg-surface dark:bg-gray-900 text-xs focus:outline-none"
            >
              <option v-for="f in fieldOptions" :key="f.value" :value="f.value">{{ i18n.t(f.label) }}</option>
            </select>
            <select
              v-model="c.mode"
              class="px-2 py-1.5 rounded-md border border-border dark:border-gray-700 bg-surface dark:bg-gray-900 text-xs focus:outline-none"
            >
              <option value="exact">{{ i18n.t('search_mode_exact') }}</option>
              <option value="fuzzy">{{ i18n.t('search_mode_fuzzy') }}</option>
            </select>
            <input
              v-model="c.value"
              type="search"
              :placeholder="i18n.t('search_condition_placeholder')"
              class="flex-1 min-w-[180px] px-3 py-1.5 rounded-md border border-border dark:border-gray-700 bg-surface dark:bg-gray-900 text-sm focus:outline-none focus:ring-2 focus:ring-accent/30"
              @keydown.enter="runAdvancedSearch()"
            />
            <button
              v-if="conditions.length > 1"
              @click="removeCondition(i)"
              class="text-xs px-2 py-1.5 rounded-md text-muted dark:text-gray-400 hover:bg-red-50 dark:hover:bg-red-950 hover:text-red-600 transition-colors"
            >{{ i18n.t('search_condition_remove') }}</button>
          </div>
        </div>

        <div class="mt-3 flex flex-wrap items-center gap-3">
          <button
            @click="addCondition"
            class="text-xs px-3 py-2 rounded-lg border border-accent/40 text-accent hover:bg-accent/5 transition-colors"
          >{{ i18n.t('search_conditions_add') }}</button>
          <button
            @click="runAdvancedSearch()"
            :disabled="advancedSearching"
            class="text-xs px-4 py-2 rounded-lg bg-accent text-white hover:opacity-90 transition-opacity disabled:opacity-50"
          >{{ i18n.t('search_button') }}</button>
          <span v-if="advancedSearching" class="text-xs text-muted dark:text-gray-400">{{ i18n.t('search_searching') }}</span>
        </div>
      </section>

      <section v-if="searchTab === 'local'" class="mb-4 flex flex-wrap items-center justify-between gap-1 sm:mb-7 sm:gap-2" :aria-label="i18n.t('nav_library')">
        <div class="flex min-w-0 flex-wrap gap-1">
          <button
            type="button"
            class="library-choice"
            :aria-pressed="!isBrowsing && !isSearching && !isAdvancedRoute"
            @click="router.push(listPath)"
          >{{ i18n.t('books_latest') }}</button>
          <button
            type="button"
            class="library-choice"
            :aria-pressed="browseAll && !activeCategory && !activeSource"
            @click="router.push({ path: listPath, query: { all: '1' } })"
          >{{ i18n.t('books_all_books') }}</button>
        </div>
        <div class="flex items-center gap-1">
          <button class="library-utility sm:hidden" :aria-expanded="filtersOpen" @click="filtersOpen = !filtersOpen">{{ i18n.t('books_filters') }} {{ filtersOpen ? '−' : '+' }}</button>
          <button class="library-utility" :title="i18n.t('books_density')" :aria-pressed="compact" @click="compact = !compact">{{ i18n.t(compact ? 'books_less_columns' : 'books_more_columns') }}</button>
        </div>
        <div class="min-w-0 flex-wrap items-center gap-2 sm:flex" :class="filtersOpen || activeCategory || activeSource ? 'flex' : 'hidden'">
          <select :value="activeCategory" :aria-label="i18n.t('search_field_category')" class="library-select max-w-40" @change="selectCategory">
            <option value="">{{ i18n.t('books_all_categories') }}</option>
            <option v-if="activeCategory && !activeCategoryItem" :value="activeCategory">{{ activeCategory }}</option>
            <option v-for="category in categories" :key="category.id" :value="category.name">{{ category.name }}</option>
          </select>
          <select
            :value="activeSource"
            :aria-label="i18n.t('search_source')"
            class="library-select max-w-40"
            @change="changeSource"
          >
            <option value="">{{ i18n.t('books_all_sources') }}</option>
            <option v-for="source in sources" :key="source.id" :value="source.id">{{ source.name }}</option>
          </select>
          <router-link v-if="activeCategory || activeSource" :to="listPath" class="text-xs text-accent underline">{{ i18n.t('books_clear') }}</router-link>
          <button
            v-if="auth.isAdmin"
            type="button"
            :aria-expanded="categoryManagerOpen"
            aria-controls="library-category-manager"
            class="library-utility"
            @click="toggleCategoryManager"
          >{{ i18n.t('books_categories_manage') }}</button>
        </div>
      </section>

      <section v-if="searchTab === 'local' && auth.isAdmin && categoryManagerOpen" id="library-category-manager" class="mb-7 rounded-2xl border border-border bg-surface p-4 dark:border-gray-800 dark:bg-gray-900" :aria-busy="categoryBusy">
        <form class="flex flex-wrap items-center gap-3" @submit.prevent="addCategory">
          <input v-model="categoryName" :placeholder="i18n.t('book_category_name_placeholder')" :aria-label="i18n.t('book_category_name_placeholder')" maxlength="100" required class="min-h-11 w-full rounded-lg border border-border bg-paper px-3 text-sm dark:border-gray-700 dark:bg-gray-800 sm:w-auto" />
          <label v-if="auth.user?.r18_enabled" class="flex min-h-11 items-center gap-2 text-sm">
            <input v-model="categoryR18" type="checkbox" />{{ i18n.t('book_category_r18') }}
          </label>
          <button type="submit" :disabled="categoryBusy || !categoryName.trim()" class="min-h-11 rounded-lg bg-accent px-4 text-sm font-medium text-white disabled:opacity-50">{{ i18n.t('book_category_add') }}</button>
        </form>
        <p v-if="categoryError" role="alert" class="mt-3 text-sm text-red-600 dark:text-red-400">{{ categoryError }}</p>
        <ul v-if="managedCategories.length" class="mt-3 grid gap-2 sm:grid-cols-2 lg:grid-cols-3">
          <li v-for="category in managedCategories" :key="category.id" class="flex min-w-0 items-center justify-between gap-3 rounded-lg bg-black/5 px-3 text-sm dark:bg-white/5">
            <span class="break-all">{{ category.name }}</span>
            <button type="button" :disabled="categoryBusy" :aria-label="i18n.t('books_category_remove_label', { name: category.name })" @click="deleteCategory(category)" class="min-h-11 shrink-0 px-2 text-red-600 disabled:opacity-50 dark:text-red-400">{{ i18n.t('books_category_remove') }}</button>
          </li>
        </ul>
      </section>

      <p v-if="favoriteError" role="alert" class="mb-3 text-sm text-red-500">{{ i18n.t('favorite_failed') }}</p>
      <p v-if="syncMessage && searchTab === 'sources'" class="mb-3 break-words text-sm text-accent" role="status">{{ syncMessage }}</p>
      <p v-if="sourcesFailed" role="alert" class="mb-3 text-sm">{{ i18n.t('sources_failed') }}
        <button class="ml-2 text-accent underline" @click="loadNavigation">{{ i18n.t('try_again') }}</button>
      </p>
      <p v-if="loading && searchTab === 'local'" class="py-16 text-center text-sm text-muted dark:text-gray-400">{{ i18n.t('home_loading') }}</p>
      <p v-else-if="error && searchTab === 'local'" class="py-10 text-center text-sm text-red-600">{{ error }}
        <button class="ml-2 text-accent underline" @click="loadCurrentView">{{ i18n.t('try_again') }}</button>
      </p>

      <!-- source search results -->
      <template v-else-if="searchTab === 'sources'">
        <div class="mb-4 flex flex-wrap items-center justify-between gap-2">
          <h2 class="text-lg font-semibold">{{ i18n.t('search_book_sources') }}</h2>
          <div class="flex flex-wrap items-center gap-3 text-xs text-muted dark:text-gray-400">
            <span v-if="sourceScope === 'all' && sourceQueryUsed">
              {{ i18n.t('search_fanout_summary', { sources: sourceGroups.length, hits: remoteResultCount }) }}
            </span>
            <span v-if="pendingSourceCount" class="text-accent">{{ i18n.t('search_fanout_pending', { n: pendingSourceCount }) }}</span>
            <span v-else-if="remoteSearching">{{ i18n.t('search_searching') }}</span>
          </div>
        </div>
        <p v-if="advancedError" class="mb-4 text-sm text-red-600">{{ advancedError }}</p>

        <!-- one keyword, every source: grouped, painted as each site answers -->
        <template v-if="sourceScope === 'all'">
          <p v-if="!sourceQueryUsed" class="py-12 text-center text-sm text-muted dark:text-gray-400">{{ i18n.t('search_fanout_hint') }}</p>
          <template v-else>
            <p v-if="!sourceGroups.length && !remoteSearching" class="py-12 text-center text-sm text-muted dark:text-gray-400">{{ i18n.t('search_remote_empty') }}</p>
            <section v-for="group in filledSourceGroups" :key="group.source_id" class="mb-8">
              <div class="mb-3 flex flex-wrap items-center gap-3 border-b border-border pb-2 dark:border-gray-800">
                <h3 class="text-sm font-semibold">{{ group.source_name }}</h3>
                <span class="text-xs text-muted dark:text-gray-400">{{ i18n.t('search_fanout_hits', { n: group.items.length }) }}</span>
                <span class="text-[11px] text-muted dark:text-gray-500">{{ (group.elapsed_ms / 1000).toFixed(1) }}s</span>
              </div>
              <div class="divide-y divide-border overflow-hidden rounded-lg border border-border bg-surface dark:divide-gray-800 dark:border-gray-700 dark:bg-gray-900">
                <div v-for="item in group.items" :key="group.source_id + '-' + item.url" class="flex items-center gap-3 px-4 py-3">
                  <div class="min-w-0 flex-1">
                    <div class="flex flex-wrap items-center gap-2">
                      <h4 class="truncate text-sm font-medium">{{ item.name }}</h4>
                      <span v-if="item.in_library" class="rounded bg-green-100 px-1.5 py-0.5 text-[10px] text-green-700 dark:bg-green-900 dark:text-green-300">{{ i18n.t('search_remote_in_library') }}</span>
                    </div>
                    <p class="mt-0.5 text-xs text-muted dark:text-gray-400">
                      {{ item.author }}
                      <span v-if="item.latest_chapter" class="ml-2">{{ item.latest_chapter }}</span>
                    </p>
                    <p v-if="item.intro" class="mt-1 line-clamp-2 text-xs text-muted dark:text-gray-400">{{ item.intro }}</p>
                  </div>
                  <div class="shrink-0">
                    <button
                      v-if="!item.in_library"
                      @click="syncRemoteBook(item)"
                      :disabled="!!syncingUrl"
                      class="rounded bg-accent px-3 py-1.5 text-xs text-white disabled:opacity-50"
                    >{{ syncingUrl === item.url ? i18n.t('search_remote_syncing') : i18n.t('search_remote_sync') }}</button>
                    <button
                      v-else-if="item.book_id"
                      @click="router.push('/books/' + item.book_id)"
                      class="rounded border border-accent/50 px-3 py-1.5 text-xs text-accent"
                    >{{ i18n.t('search_open') }}</button>
                  </div>
                </div>
              </div>
            </section>

            <!-- sites that answered with nothing / failed: kept, but out of the way -->
            <details v-if="emptySourceGroups.length" :open="sourceFailureCount > 0" class="mt-2 border-t border-border pt-4 dark:border-gray-800">
              <summary class="cursor-pointer text-xs text-muted dark:text-gray-400">
                {{ i18n.t('search_fanout_other_sources', { n: emptySourceGroups.length, failed: sourceFailureCount }) }}
              </summary>
              <div class="mt-3 flex flex-wrap gap-2">
                <span
                  v-for="group in emptySourceGroups"
                  :key="group.source_id"
                  class="rounded border px-2 py-1 text-[11px]"
                  :class="group.error ? 'border-red-300 text-red-600 dark:border-red-900 dark:text-red-400' : 'border-border text-muted dark:border-gray-700 dark:text-gray-500'"
                >{{ group.source_name }}<template v-if="group.pending"> …</template>
                  <template v-else-if="group.error">
                    <span class="break-all"> · {{ group.error }}</span>
                    <button class="ml-2 min-h-9 text-accent underline" @click="retrySource(group)">{{ i18n.t('try_again') }}</button>
                  </template>
                </span>
              </div>
            </details>
          </template>
        </template>

        <!-- single source, original shape -->
        <template v-else>
          <p v-if="sourceQueryUsed && remoteResults.length === 0 && !remoteSearching && !advancedError" class="py-12 text-center text-sm text-muted dark:text-gray-400">{{ i18n.t('search_remote_empty') }}</p>
          <div v-else-if="remoteResults.length" class="divide-y divide-border border border-border rounded-lg bg-surface overflow-hidden dark:divide-gray-800 dark:border-gray-700 dark:bg-gray-900">
            <div v-for="item in remoteResults" :key="item.source_id + '-' + item.url" class="flex items-center gap-3 px-4 py-3">
              <div class="min-w-0 flex-1">
                <div class="flex flex-wrap items-center gap-2">
                  <h3 class="text-sm font-medium truncate">{{ item.name }}</h3>
                  <span v-if="item.in_library" class="rounded bg-green-100 px-1.5 py-0.5 text-[10px] text-green-700 dark:bg-green-900 dark:text-green-300">{{ i18n.t('search_remote_in_library') }}</span>
                </div>
                <p class="mt-0.5 text-xs text-muted dark:text-gray-400">
                  {{ item.author }}
                  <span v-if="item.latest_chapter" class="ml-2">{{ item.latest_chapter }}</span>
                </p>
                <p v-if="item.intro" class="mt-1 line-clamp-2 text-xs text-muted dark:text-gray-400">{{ item.intro }}</p>
              </div>
              <div class="shrink-0">
                <button
                  v-if="!item.in_library"
                  @click="syncRemoteBook(item)"
                  :disabled="!!syncingUrl"
                  class="rounded bg-accent px-3 py-1.5 text-xs text-white disabled:opacity-50"
                >{{ syncingUrl === item.url ? i18n.t('search_remote_syncing') : i18n.t('search_remote_sync') }}</button>
                <button
                  v-else-if="item.book_id"
                  @click="router.push('/books/' + item.book_id)"
                  class="rounded border border-accent/50 px-3 py-1.5 text-xs text-accent"
                >{{ i18n.t('search_open') }}</button>
              </div>
            </div>
          </div>
        </template>

        <section v-if="homeSources.length" class="mt-10 border-t border-border pt-6 dark:border-gray-800">
          <div class="mb-4 flex items-center justify-between">
            <div>
              <h2 class="text-lg font-semibold">{{ i18n.t('home_by_source') }}</h2>
              <p class="mt-1 text-xs text-muted dark:text-gray-400">{{ i18n.t('home_source_all') }}</p>
            </div>
            <button @click="router.push({ path: listPath, query: { all: '1' } })" class="text-xs text-accent hover:underline">{{ i18n.t('books_view_all') }} ›</button>
          </div>
          <div v-for="section in homeSources" :key="section.source.id" class="mb-8">
            <div class="mb-3 flex items-center justify-between">
              <h3 class="text-sm font-semibold text-muted dark:text-gray-400">{{ section.source.name }}</h3>
              <div class="flex items-center gap-3">
                <button
                  @click="router.push({ path: listPath, query: { source: section.source.id } })"
                  class="text-xs text-accent hover:underline"
                >{{ i18n.t('books_view_all_source') }} ({{ section.total }}) ›</button>
                <button
                  v-if="auth.isAdmin"
                  @click="deleteSourceSection(section)"
                  :disabled="actionBusy"
                  class="text-xs text-red-600 hover:underline disabled:opacity-40"
                >{{ i18n.t('books_source_delete', { n: section.total }) }}</button>
              </div>
            </div>
            <div :class="gridClass">
              <BookCard v-for="book in section.books" :key="book.id" :book="book" :favorite-busy="favoriteBusy.has(book.id)" :show-cover="showCovers" :source-name="book.source_id ? sourceNameMap[book.source_id] : ''" @favorite="toggleFavorite" @search="searchByField" />
            </div>
          </div>
        </section>
      </template>

      <!-- advanced search results -->
      <template v-else-if="advancedActive">
        <div class="mb-4 flex items-center justify-between">
          <div>
            <h2 class="text-lg font-semibold">{{ i18n.t('search_results_count', { n: advancedTotal }) }}</h2>
            <p v-if="advancedError" class="mt-1 text-sm text-red-600">{{ advancedError }}</p>
          </div>
        </div>
        <p v-if="!advancedSearching && advancedResults.length === 0" class="py-12 text-center text-sm text-muted dark:text-gray-400">{{ i18n.t('search_no_results') }}</p>
        <div v-if="advancedResults.length" class="divide-y divide-border overflow-hidden rounded-2xl border border-border bg-surface dark:divide-gray-800 dark:border-gray-800 dark:bg-gray-900">
          <div v-for="hit in advancedResults" :key="hit.type + '-' + hit.id" class="flex items-start gap-2 px-3 py-3 transition-colors hover:bg-accent/5 sm:gap-3 sm:px-4 sm:py-4">
            <button @click="goToHit(hit)" class="flex min-w-0 flex-1 items-start gap-3 text-left">
              <div class="h-[74px] w-[56px] shrink-0 overflow-hidden rounded bg-gray-100 dark:bg-gray-800">
                <img v-if="showCovers && hitCover(hit)" :src="hitCover(hit)" :alt="hit.type === 'book' ? hit.title : (hit.book_title || hit.title)" class="h-full w-full object-cover" loading="lazy" @error="hitCoverFailed(hit)" />
                <div v-else class="flex h-full items-center justify-center px-1 text-center text-[10px] leading-tight text-muted dark:text-gray-500">{{ hit.type === 'book' ? hit.title : (hit.book_title || hit.title) }}</div>
              </div>
              <div class="min-w-0 flex-1">
                <div class="flex flex-wrap items-center gap-2">
                  <span class="rounded bg-accent/10 px-1.5 py-0.5 text-[10px] text-accent">{{ hit.type === 'book' ? i18n.t('search_books') : i18n.t('search_chapters') }}</span>
                  <h3 class="text-sm font-medium">{{ hit.type === 'book' ? hit.title : hit.book_title }}</h3>
                  <span v-for="field in hit.matched_fields || []" :key="field" class="text-[10px] text-muted dark:text-gray-500">{{ i18n.t('search_field_' + field) }}</span>
                </div>
                <p v-if="hit.type === 'chapter'" class="mt-1 text-xs font-medium">{{ hit.title }}</p>
                <p v-if="hit.author" class="mt-1 text-xs text-muted dark:text-gray-400">{{ hit.author }}</p>
                <p v-if="hit.snippet" class="mt-1 line-clamp-8 text-xs text-muted dark:text-gray-400 sm:line-clamp-4"><SnippetText :text="hit.snippet" :terms="advancedTerms" /></p>
                <div v-if="hit.matched_chapter" class="mt-2 rounded bg-accent/5 px-2.5 py-2 border border-accent/10">
                  <p class="text-xs font-medium">{{ hit.matched_chapter.title }}</p>
                  <p v-if="hit.matched_chapter.snippet" class="mt-0.5 line-clamp-8 text-xs text-muted dark:text-gray-400 sm:line-clamp-4"><SnippetText :text="hit.matched_chapter.snippet" :terms="advancedTerms" /></p>
                </div>
              </div>
            </button>
            <button
              v-if="hitBookId(hit)"
              @click="router.push('/books/' + hitBookId(hit))"
              class="shrink-0 rounded border border-border px-2 py-1 text-[11px] text-muted hover:border-accent hover:text-accent dark:border-gray-700 dark:text-gray-400"
              :title="i18n.t('search_open_book')"
            >{{ i18n.t('search_books') }}</button>
          </div>
        </div>
        <div v-if="advancedTotal > SEARCH_PAGE_SIZE" class="mt-6 flex flex-wrap items-center justify-center gap-3 text-xs">
          <button @click="changeAdvancedPage(currentOffset - SEARCH_PAGE_SIZE)" :disabled="currentOffset === 0 || advancedSearching" class="rounded border border-border px-3 py-2 disabled:opacity-40 dark:border-gray-700">{{ i18n.t("books_previous") }}</button>
          <span>{{ currentPageNumber }} / {{ totalPages(advancedTotal, SEARCH_PAGE_SIZE) }}</span>
          <button @click="changeAdvancedPage(currentOffset + SEARCH_PAGE_SIZE)" :disabled="currentOffset + SEARCH_PAGE_SIZE >= advancedTotal || advancedSearching" class="rounded border border-border px-3 py-2 disabled:opacity-40 dark:border-gray-700">{{ i18n.t("books_next") }}</button>
          <span class="inline-flex items-center gap-1">
            {{ i18n.t('search_goto_page') }}
            <input
              v-model="pageJump"
              type="number"
              min="1"
              :max="totalPages(advancedTotal, SEARCH_PAGE_SIZE)"
              class="w-16 rounded border border-border bg-surface px-2 py-1.5 text-xs dark:border-gray-700 dark:bg-gray-900"
              @keydown.enter="jumpToTypedPage(changeAdvancedPage, advancedTotal, SEARCH_PAGE_SIZE)"
            />
            <button
              @click="jumpToTypedPage(changeAdvancedPage, advancedTotal, SEARCH_PAGE_SIZE)"
              :disabled="advancedSearching"
              class="rounded border border-accent/50 px-2 py-1.5 text-accent disabled:opacity-40"
            >{{ i18n.t('search_goto') }}</button>
          </span>
        </div>
      </template>

      <!-- quick search results -->
      <template v-else-if="isSearching">
        <div class="mb-4 flex items-center justify-between">
          <div>
            <button @click="router.push(listPath)" class="text-xs text-accent hover:underline">{{ i18n.t('books_back_home') }}</button>
            <h2 class="mt-1 text-lg font-semibold">{{ i18n.t('search_results_count', { n: searchTotal }) }}</h2>
          </div>
        </div>
        <div v-if="!results.length" class="py-12 text-center text-sm text-muted dark:text-gray-400">
          <p>{{ i18n.t('search_no_results') }}</p>
          <button v-if="sources.some(s => s.enabled)" class="mt-3 min-h-11 break-all rounded-xl bg-accent px-4 text-white" @click="openSources(true)">{{ i18n.t('search_with_sources', { q: searchQuery }) }}</button>
          <router-link v-else-if="!navigationPending && !sourcesFailed" to="/settings?tab=yuedu" class="mt-3 inline-block text-accent">{{ i18n.t('admin_yuedu_import_personal') }}</router-link>
        </div>
        <div v-else class="divide-y divide-border overflow-hidden rounded-2xl border border-border bg-surface dark:divide-gray-800 dark:border-gray-800 dark:bg-gray-900">
          <div v-for="hit in results" :key="hit.type + '-' + hit.id" class="flex items-start gap-2 px-3 py-3 transition-colors hover:bg-accent/5 sm:gap-3 sm:px-4 sm:py-4">
            <button @click="goToHit(hit)" class="flex min-w-0 flex-1 items-start gap-3 text-left">
              <div class="h-[74px] w-[56px] shrink-0 overflow-hidden rounded bg-gray-100 dark:bg-gray-800">
                <img v-if="showCovers && hitCover(hit)" :src="hitCover(hit)" :alt="hit.type === 'book' ? hit.title : (hit.book_title || hit.title)" class="h-full w-full object-cover" loading="lazy" @error="hitCoverFailed(hit)" />
                <div v-else class="flex h-full items-center justify-center px-1 text-center text-[10px] leading-tight text-muted dark:text-gray-500">{{ hit.type === 'book' ? hit.title : (hit.book_title || hit.title) }}</div>
              </div>
              <div class="min-w-0 flex-1">
                <div class="flex flex-wrap items-center gap-2">
                  <span class="rounded bg-accent/10 px-1.5 py-0.5 text-[10px] text-accent">{{ hit.type === 'book' ? i18n.t('search_books') : i18n.t('search_chapters') }}</span>
                  <h3 class="text-sm font-medium">{{ hit.type === 'book' ? hit.title : hit.book_title }}</h3>
                  <span v-for="field in hit.matched_fields || []" :key="field" class="text-[10px] text-muted dark:text-gray-500">{{ i18n.t('search_field_' + field) }}</span>
                </div>
                <p v-if="hit.type === 'chapter'" class="mt-1 text-xs font-medium">{{ hit.title }}</p>
                <p v-if="hit.author" class="mt-1 text-xs text-muted dark:text-gray-400">{{ hit.author }}</p>
                <p v-if="hit.snippet" class="mt-1 line-clamp-8 text-xs text-muted dark:text-gray-400 sm:line-clamp-4"><SnippetText :text="hit.snippet" :terms="quickTerms" /></p>
                <div v-if="hit.matched_chapter" class="mt-2 rounded bg-accent/5 px-2.5 py-2 border border-accent/10">
                  <p class="text-xs font-medium">{{ hit.matched_chapter.title }}</p>
                  <p v-if="hit.matched_chapter.snippet" class="mt-0.5 line-clamp-8 text-xs text-muted dark:text-gray-400 sm:line-clamp-4"><SnippetText :text="hit.matched_chapter.snippet" :terms="quickTerms" /></p>
                </div>
              </div>
            </button>
            <button
              v-if="hitBookId(hit)"
              @click="router.push('/books/' + hitBookId(hit))"
              class="shrink-0 rounded border border-border px-2 py-1 text-[11px] text-muted hover:border-accent hover:text-accent dark:border-gray-700 dark:text-gray-400"
              :title="i18n.t('search_open_book')"
            >{{ i18n.t('search_books') }}</button>
          </div>
        </div>
        <div v-if="searchTotal > SEARCH_PAGE_SIZE" class="mt-6 flex flex-wrap items-center justify-center gap-3 text-xs">
          <button @click="changeSearchPage(currentOffset - SEARCH_PAGE_SIZE)" :disabled="currentOffset === 0" class="rounded border border-border px-3 py-2 disabled:opacity-40 dark:border-gray-700">{{ i18n.t("books_previous") }}</button>
          <span>{{ currentPageNumber }} / {{ totalPages(searchTotal, SEARCH_PAGE_SIZE) }}</span>
          <button @click="changeSearchPage(currentOffset + SEARCH_PAGE_SIZE)" :disabled="currentOffset + SEARCH_PAGE_SIZE >= searchTotal" class="rounded border border-border px-3 py-2 disabled:opacity-40 dark:border-gray-700">{{ i18n.t("books_next") }}</button>
          <span class="inline-flex items-center gap-1">
            {{ i18n.t('search_goto_page') }}
            <input
              v-model="pageJump"
              type="number"
              min="1"
              :max="totalPages(searchTotal, SEARCH_PAGE_SIZE)"
              class="w-16 rounded border border-border bg-surface px-2 py-1.5 text-xs dark:border-gray-700 dark:bg-gray-900"
              @keydown.enter="jumpToTypedPage(changeSearchPage, searchTotal, SEARCH_PAGE_SIZE)"
            />
            <button
              @click="jumpToTypedPage(changeSearchPage, searchTotal, SEARCH_PAGE_SIZE)"
              class="rounded border border-accent/50 px-2 py-1.5 text-accent"
            >{{ i18n.t('search_goto') }}</button>
          </span>
        </div>
      </template>

      <template v-else-if="isBrowsing">
        <div class="mb-5 flex flex-wrap items-end justify-between gap-3">
          <div>
            <button @click="router.push(listPath)" class="text-xs text-accent hover:underline">{{ i18n.t('books_back_home') }}</button>
            <h2 class="mt-1 text-xl font-semibold">{{ activeCategory || sourceNameMap[activeSource] || kindTitle }}</h2>
            <p class="mt-1 text-xs text-muted dark:text-gray-400">{{ i18n.t('home_books_count', { n: page.total }) }}</p>
          </div>
          <button
            v-if="auth.isAdmin"
            type="button"
            :aria-pressed="managingBooks"
            class="library-utility"
            @click="toggleBookManagement"
          >{{ i18n.t(managingBooks ? 'home_manage_done' : 'books_manage') }}</button>
        </div>

        <div v-if="auth.isAdmin && managingBooks" class="mb-4 flex flex-wrap items-center gap-2 rounded-xl border border-accent/25 bg-accent/5 p-3 text-xs dark:border-gray-700 dark:bg-gray-900">
          <label class="inline-flex items-center gap-1.5"><input type="checkbox" :checked="allSelected" @change="toggleAll" class="rounded" />{{ i18n.t('books_select_all') }}</label>
          <span class="text-muted dark:text-gray-400">{{ i18n.t('books_selected_count', { n: selectedIds.length }) }}</span>
          <button v-if="selectedIds.length" @click="batchFavorite" :disabled="actionBusy" class="rounded border border-accent px-2 py-1 text-accent">{{ i18n.t('books_batch_add_shelf') }}</button>
          <button v-if="selectedIds.length" @click="batchDelete" :disabled="actionBusy" class="rounded bg-red-600 px-2 py-1 text-white">{{ i18n.t('books_batch_delete') }}</button>
          <button v-if="activeCategoryItem" @click="deleteCategoryBooks" :disabled="actionBusy || !page.total" class="ml-auto rounded border border-red-300 px-2 py-1 text-red-600 disabled:opacity-40">{{ i18n.t('books_category_delete') }}</button>
          <button v-if="activeSource" @click="deleteSourceBooks" :disabled="actionBusy || !page.total" class="rounded border border-red-300 px-2 py-1 text-red-600 disabled:opacity-40">{{ i18n.t('books_source_delete', { n: page.total }) }}</button>
        </div>

        <div v-if="!page.items.length" class="py-12 text-center text-sm text-muted dark:text-gray-400">
          <p>{{ i18n.t('books_filter_empty') }}</p>
          <router-link class="mt-3 inline-block text-accent underline" to="/books">{{ i18n.t('books_clear') }}</router-link>
        </div>
        <div v-else :class="gridClass">
          <BookCard v-for="book in page.items" :key="book.id" :book="book" :favorite-busy="favoriteBusy.has(book.id)" :show-cover="showCovers" :source-name="book.source_id ? sourceNameMap[book.source_id] : ''" :selectable="auth.isAdmin && managingBooks" :selected="selectedIds.includes(book.id)" @select="toggleSelect" @favorite="toggleFavorite" @search="searchByField" />
        </div>
        <div v-if="page.total > page.limit" class="mt-8 flex flex-wrap items-center justify-center gap-3 text-xs">
          <button @click="changePage(page.offset - page.limit)" :disabled="page.offset === 0" class="rounded border border-border px-3 py-2 disabled:opacity-40 dark:border-gray-700">{{ i18n.t('books_previous') }}</button>
          <span>{{ browsePageNumber }} / {{ totalPages(page.total, browsePageSize) }}</span>
          <button @click="changePage(page.offset + page.limit)" :disabled="page.offset + page.limit >= page.total" class="rounded border border-border px-3 py-2 disabled:opacity-40 dark:border-gray-700">{{ i18n.t('books_next') }}</button>
          <span class="inline-flex items-center gap-1">
            {{ i18n.t('search_goto_page') }}
            <input
              v-model="pageJump"
              type="number"
              min="1"
              :max="totalPages(page.total, browsePageSize)"
              class="w-16 rounded border border-border bg-surface px-2 py-1.5 text-xs dark:border-gray-700 dark:bg-gray-900"
              @keydown.enter="jumpToTypedPage(changePage, page.total, browsePageSize)"
            />
            <button
              @click="jumpToTypedPage(changePage, page.total, browsePageSize)"
              class="rounded border border-accent/50 px-2 py-1.5 text-accent"
            >{{ i18n.t('search_goto') }}</button>
          </span>
        </div>
      </template>

      <template v-else-if="home">
        <section v-if="home.latest.length" class="mb-10">
          <div class="mb-4 flex items-end justify-between">
            <div><h2 class="text-lg font-semibold">{{ i18n.t('books_latest') }}</h2><p class="mt-1 text-xs text-muted dark:text-gray-400">{{ i18n.t('home_books_count', { n: home.total }) }}</p></div>
            <button @click="router.push({ path: listPath, query: { all: '1' } })" class="text-xs text-accent hover:underline">{{ i18n.t('books_view_all') }} ›</button>
          </div>
          <div :class="gridClass">
            <BookCard v-for="book in home.latest" :key="book.id" :book="book" :favorite-busy="favoriteBusy.has(book.id)" :show-cover="showCovers" :source-name="book.source_id ? sourceNameMap[book.source_id] : ''" @favorite="toggleFavorite" @search="searchByField" />
          </div>
        </section>

        <section v-for="section in home.sections" :key="section.category_id" class="mb-10 border-t border-border pt-6 dark:border-gray-800">
          <div class="mb-4 flex items-center justify-between">
            <div class="flex items-center gap-2"><span class="h-4 w-1 rounded" :style="{ backgroundColor: section.category_color || '#9b4a32' }"></span><h2 class="text-lg font-semibold">{{ section.category_name }}</h2><span class="text-xs text-muted dark:text-gray-500">{{ section.total }}</span></div>
            <button @click="openCategory(section.category_name)" class="text-xs text-accent hover:underline">{{ i18n.t('books_view_all') }} ›</button>
          </div>
          <div :class="gridClass">
            <BookCard v-for="book in section.books" :key="book.id" :book="book" :favorite-busy="favoriteBusy.has(book.id)" :show-cover="showCovers" :source-name="book.source_id ? sourceNameMap[book.source_id] : ''" @favorite="toggleFavorite" @search="searchByField" />
          </div>
        </section>

        <div v-if="home.total === 0" class="py-16 text-center"><p class="text-muted dark:text-gray-400">{{ bookKind === 'comic' ? i18n.t('books_kind_empty_comics') : bookKind === 'novel' ? i18n.t('books_kind_empty_novels') : i18n.t('books_empty') }}</p>
          <router-link v-if="bookKind" class="mt-3 inline-block text-sm text-accent underline" to="/books">{{ i18n.t('books_clear') }}</router-link>
          <p v-else-if="navigationPending" class="mt-3 text-sm">{{ i18n.t('home_loading') }}</p>
          <div v-else-if="!sourcesFailed" class="mt-4 flex flex-wrap items-center justify-center gap-4 text-sm">
            <router-link :to="canSync ? '/sync?view=start' : '/settings?tab=yuedu'" class="inline-flex min-h-11 items-center rounded-xl bg-accent px-4 text-white">{{ i18n.t(canSync ? 'sync_start' : 'admin_yuedu_import_personal') }}</router-link>
            <router-link v-if="auth.isAdmin" class="text-accent hover:underline" to="/settings?tab=add">{{ i18n.t('admin_local_import') }}</router-link>
          </div>
        </div>
      </template>
    </main>
  </div>
</template>

<style scoped>
.library-choice {
  @apply inline-flex min-h-9 items-center rounded-lg px-3 text-sm font-semibold text-muted no-underline transition-colors hover:bg-accent/10 dark:text-gray-400 dark:hover:bg-gray-800;
}

.library-choice[aria-pressed="true"],
.library-choice[aria-current="page"] {
  @apply bg-accent/10 text-accent dark:bg-emerald-300/10 dark:text-emerald-200;
}

.library-search-panel {
  @apply rounded-2xl border border-border bg-surface p-3 dark:border-gray-800 dark:bg-gray-900 sm:p-5;
  background-image: linear-gradient(135deg, rgb(74 129 106 / 8%), transparent 60%);
}

.library-search-row {
  @apply flex min-h-11 min-w-0 rounded-xl border border-border bg-surface focus-within:border-accent focus-within:ring-1 focus-within:ring-accent dark:border-gray-700 dark:bg-gray-950;
}

.library-submit {
  @apply shrink-0 rounded-r-[10px] bg-accent px-3.5 text-sm font-medium text-white transition-colors hover:bg-[#194d40] sm:px-5;
}

.library-select {
  @apply min-h-9 min-w-0 rounded-lg border border-border bg-paper px-2 text-xs text-ink dark:border-gray-700 dark:bg-gray-800 dark:text-gray-100;
}

.library-utility {
  @apply inline-flex min-h-9 items-center rounded-lg border border-border px-2.5 text-xs font-semibold text-accent transition-colors hover:border-accent/45 hover:bg-accent/5 dark:border-gray-700 dark:text-emerald-200 sm:px-3;
}
</style>
