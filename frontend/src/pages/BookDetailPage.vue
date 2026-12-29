<script setup lang="ts">
import { computed, ref, watch } from "vue"
import { useRoute, useRouter } from "vue-router"
import { useBooksStore, type Book, type CustomTagOnBook, type ShelfGroup } from "../stores/books"
import { useAuthStore } from "../stores/auth"
import { useI18nStore } from "../stores/i18n"
import { savedComicPage, waitForProgress } from "../utils/readerProgress"
import { useChapterList } from "../utils/useChapterList"
import { api } from "../api/client"
import { hasChapterPrefix } from "../utils/useChunkedList"
import BookCover from "../components/BookCover.vue"
import ChapterDirectory from "../components/ChapterDirectory.vue"
import NavBar from "../components/NavBar.vue"
import ImageViewer from "../components/ImageViewer.vue"

const route = useRoute()
const router = useRouter()
const store = useBooksStore()
const auth = useAuthStore()
const i18n = useI18nStore()

const book = ref<Book | null>(null)
const { chapters, chaptersPending, chaptersFailed, loadChapterList } = useChapterList(() => route.params.id as string)
const descriptionOpen = ref(false)
const descriptionLong = computed(() => {
  const text = book.value?.description || ""
  return text.length > 140 || text.split("\n").length > 4
})
const loading = ref(true)
const error = ref("")
const savedChapterId = ref<string | null>(null)
const savedPosition = ref<number | null>(null)
const savedChapter = computed(() => chapters.value.find(ch => ch.id === savedChapterId.value))
const progressLabel = computed(() => {
  if (!book.value || !auth.user || !savedChapter.value || savedPosition.value === null) return ""
  const page = savedComicPage({
    user_id: auth.user.id, book_id: book.value.id, chapter_id: savedChapter.value.id,
  }, savedChapter.value.hash || "", savedPosition.value)
  return page ? i18n.t("home_comic_page", page) : i18n.t("home_chapter_progress", { n: savedPosition.value })
})
const resumeLabel = computed(() => {
  const ch = savedChapter.value
  if (!ch) return i18n.t("book_start_reading")
  const marker = ch.title?.match(/^第\s*[零〇一二三四五六七八九十百千两兩\d]+\s*[章节節回話话卷]/)?.[0]
  if (i18n.isZh && marker) return i18n.t("book_continue_reading") + " · " + marker
  return i18n.t("book_resume_chapter", { n: ch.chapter_number })
})
const progressPending = ref(false)
const progressFailed = ref(false)
const favoriteBusy = ref(false)
const favoriteError = ref(false)
let loadSeq = 0

async function loadProgress(id: string, seq: number) {
  progressFailed.value = false
  progressPending.value = !!auth.user
  if (!auth.user) return
  try {
    await waitForProgress(auth.user.id, id)
    if (seq !== loadSeq) return
    const progress = await api.get<{ chapter_id: string | null; position: number } | null>("/progress/" + id)
    if (seq !== loadSeq) return
    savedChapterId.value = progress?.chapter_id ?? null
    savedPosition.value = progress?.position ?? null
  } catch {
    if (seq === loadSeq) progressFailed.value = true
  } finally {
    if (seq === loadSeq) progressPending.value = false
  }
}
interface BookmarkItem {
  id: string
  book_id: string
  chapter_id: string
  position: number
  note?: string | null
  chapter_title?: string | null
  chapter_number?: number | null
}
const bookmarks = ref<BookmarkItem[]>([])
const bookmarkError = ref("")
const syncing = ref(false)
const favorite = ref(false)
const alternates = ref<any[]>([])
const showSources = ref(false)
const customTags = ref<CustomTagOnBook[]>([])
const tagDetail = ref<CustomTagOnBook | null>(null)
const newTagName = ref("")
const newTagPublic = ref(false)
const newTagShowUser = ref(true)
const tagSaving = ref(false)
const tagError = ref("")
const coverPickerOpen = ref(false)
const coverPreviewOpen = ref(false)
const coverError = ref("")
const shelfGroups = ref<ShelfGroup[]>([])
const bookGroupIds = ref<string[]>([])
const groupSaving = ref(false)
const groupError = ref("")
const allCategories = ref<{ id: string; name: string; color?: string | null }[]>([])
const selectedCategoryIds = ref<string[]>([])
const categorySaving = ref(false)
const autoCategorizing = ref(false)
const categoryError = ref("")
const publishing = ref(false)
const convertingToR18 = ref(false)
const editing = ref(false)
const newCategoryName = ref("")
const newCategoryR18 = ref(false)
const categoryCreating = ref(false)
const kindOverride = ref<NonNullable<Book["kind"]> | "">("")
const kindSaving = ref(false)
const kindStatus = ref("")
const kindError = ref("")

const canPublish = computed(() =>
  auth.isAdmin || book.value?.owner_id === auth.user?.id
)

const showCovers = computed(() => auth.user?.settings?.show_covers !== false)

function searchByField(field: "author" | "tags" | "category", value: string) {
  router.push({ path: "/search", query: { field, q: value } })
}

async function unpublishBook() {
  if (!book.value || !confirm(i18n.t('book_unpublish_confirm'))) return
  publishing.value = true
  try {
    const res = await api.delete<Book>(`/books/${book.value.id}/publish`)
    book.value = {
      ...book.value,
      owner_id: res.owner_id,
      is_public: res.is_public,
      all_ages_confirmed: res.all_ages_confirmed,
    }
    alert(i18n.t('book_unpublish_done'))
  } catch (e) {
    alert(e instanceof Error ? e.message : i18n.t('book_unpublish_failed'))
  } finally {
    publishing.value = false
  }
}

async function convertToR18() {
  if (!book.value || !confirm(i18n.t('book_convert_r18_confirm', { title: book.value.title }))) return
  convertingToR18.value = true
  try {
    const res = await api.post<Book>(`/books/${book.value.id}/to-r18`)
    book.value = {
      ...book.value,
      is_r18: res.is_r18,
      is_public: res.is_public,
      all_ages_confirmed: res.all_ages_confirmed,
    }
    alert(i18n.t('book_convert_r18_done'))
  } catch (e) {
    alert(e instanceof Error ? e.message : i18n.t('book_convert_r18_failed'))
  } finally {
    convertingToR18.value = false
  }
}

function goBack() {
  const back = (window.history.state as { back?: string | null } | null)?.back
  if (back) {
    router.back()
  } else {
    router.push("/books")
  }
}

async function toggleFavorite() {
  if (!book.value || favoriteBusy.value) return
  const seq = loadSeq
  favoriteBusy.value = true
  favoriteError.value = false
  try {
    const added = await store.toggleFavorite(book.value)
    if (seq !== loadSeq) return
    favorite.value = added
    await loadBookGroups()
  } catch {
    if (seq === loadSeq) favoriteError.value = true
  } finally {
    if (seq === loadSeq) favoriteBusy.value = false
  }
}

async function loadCustomTags() {
  const seq = loadSeq
  if (!book.value) return
  try {
    const tags = await api.get<CustomTagOnBook[]>("/custom-tags/books/" + book.value.id)
    if (seq === loadSeq) customTags.value = tags
  } catch {
    if (seq === loadSeq) customTags.value = []
  }
}

async function loadCategories() {
  try {
    allCategories.value = await api.get<{ id: string; name: string; color?: string | null }[]>("/categories")
  } catch {
    allCategories.value = []
  }
}

function initCategorySelection() {
  if (!book.value) return
  const names = new Set(book.value.category_names || [])
  selectedCategoryIds.value = allCategories.value
    .filter((cat) => names.has(cat.name))
    .map((cat) => cat.id)
}

async function saveCategories() {
  if (!book.value) return
  categorySaving.value = true
  categoryError.value = ""
  try {
    const res = await api.put<{ id: string; name: string }[]>("/categories/book/" + book.value.id, {
      book_id: book.value.id,
      category_ids: selectedCategoryIds.value,
    })
    book.value.category_names = res.map((cat) => cat.name)
    alert(i18n.t('book_category_saved'))
  } catch (e) {
    categoryError.value = e instanceof Error ? e.message : i18n.t('book_category_failed')
  } finally {
    categorySaving.value = false
  }
}

async function createCategory() {
  const name = newCategoryName.value.trim()
  if (!name) return
  categoryCreating.value = true
  categoryError.value = ""
  try {
    await api.post("/categories", {
      name,
      is_r18: newCategoryR18.value,
    })
    newCategoryName.value = ""
    newCategoryR18.value = false
    await loadCategories()
  } catch (e) {
    categoryError.value = e instanceof Error ? e.message : i18n.t('book_category_create_failed')
  } finally {
    categoryCreating.value = false
  }
}

async function autoCategorizeBook() {
  if (!book.value) return
  autoCategorizing.value = true
  categoryError.value = ""
  try {
    const res = await api.post<{ book_id: string; categories: string[] }>(
      "/categories/auto/" + book.value.id,
    )
    book.value.category_names = res.categories || []
    initCategorySelection()
  } catch (e) {
    categoryError.value = e instanceof Error ? e.message : i18n.t('book_category_failed')
  } finally {
    autoCategorizing.value = false
  }
}

async function saveKind() {
  const id = book.value?.id
  if (!id || kindSaving.value) return
  kindSaving.value = true
  kindStatus.value = ""
  kindError.value = ""
  try {
    const res = await api.patch<Book>("/books/" + id + "/kind", {
      kind: kindOverride.value || null,
    })
    if (book.value?.id !== id) return
    book.value.kind = res.kind
    book.value.kind_override = res.kind_override
    kindOverride.value = res.kind_override ?? ""
    kindStatus.value = i18n.t('book_kind_saved')
  } catch (e) {
    if (book.value?.id === id) {
      kindError.value = e instanceof Error ? e.message : i18n.t('book_kind_failed')
    }
  } finally {
    kindSaving.value = false
  }
}

async function addCustomTag() {
  if (!book.value || !newTagName.value.trim()) return
  tagSaving.value = true
  tagError.value = ""
  try {
    customTags.value = await api.post<CustomTagOnBook[]>("/custom-tags/apply", {
      book_id: book.value.id,
      name: newTagName.value.trim(),
      is_public: newTagPublic.value,
      show_user: newTagShowUser.value,
    })
    newTagName.value = ""
  } catch (e) {
    tagError.value = e instanceof Error ? e.message : i18n.t('book_tag_failed')
  } finally {
    tagSaving.value = false
  }
}

async function removeCustomTag(tag: CustomTagOnBook) {
  if (!book.value) return
  tagError.value = ""
  try {
    customTags.value = await api.delete<CustomTagOnBook[]>("/custom-tags/books/" + book.value.id + "/tags/" + tag.id)
  } catch (e) {
    tagError.value = e instanceof Error ? e.message : i18n.t('book_tag_failed')
  }
}

async function removeSourceTag(tag: string) {
  if (!book.value) return
  if (!confirm(i18n.t('book_source_tag_remove_confirm', { tag }))) return
  try {
    await api.delete("/books/" + book.value.id + "/tags?name=" + encodeURIComponent(tag))
    book.value.tag_names = (book.value.tag_names || []).filter((t) => t !== tag)
  } catch (e) {
    tagError.value = e instanceof Error ? e.message : i18n.t('book_tag_failed')
  }
}

async function chooseCover(alt: any) {
  if (!book.value) return
  coverError.value = ""
  try {
    const res = await api.put<{ cover: string | null }>(
      "/books/" + book.value.id + "/cover",
      { source_book_id: alt.id },
    )
    book.value.cover = res.cover
    coverPickerOpen.value = false
  } catch (e) {
    coverError.value = e instanceof Error ? e.message : i18n.t('book_cover_failed')
  }
}

async function resetCover() {
  if (!book.value) return
  coverError.value = ""
  try {
    const res = await api.put<{ cover: string | null }>(
      "/books/" + book.value.id + "/cover",
      {},
    )
    book.value.cover = res.cover
    coverPickerOpen.value = false
  } catch (e) {
    coverError.value = e instanceof Error ? e.message : i18n.t('book_cover_failed')
  }
}

async function loadBookmarks() {
  const seq = loadSeq
  if (!book.value) return
  bookmarkError.value = ""
  try {
    const items = await api.get<BookmarkItem[]>("/bookmarks?book_id=" + book.value.id)
    if (seq === loadSeq) bookmarks.value = items
  } catch {
    if (seq === loadSeq) bookmarkError.value = i18n.t("reader_bookmark_load_failed")
  }
}

async function removeBookmark(id: string) {
  const seq = loadSeq
  bookmarkError.value = ""
  try {
    await api.delete("/bookmarks/" + id)
    if (seq === loadSeq) bookmarks.value = bookmarks.value.filter((b) => b.id !== id)
  } catch {
    if (seq === loadSeq) bookmarkError.value = i18n.t("reader_bookmark_failed")
  }
}

function goToChapters() {
  const el = document.getElementById("book-chapters")
  if (!el) return
  const headerHeight = document.querySelector(".site-header")?.getBoundingClientRect().height || 0
  el.focus({ preventScroll: true })
  window.scrollBy(0, el.getBoundingClientRect().top - headerHeight - 12)
}

function startReading() {
  if (!book.value || chaptersPending.value || progressPending.value) return
  if (chaptersFailed.value) return void loadChapterList()
  if (progressFailed.value) return void loadProgress(book.value.id, loadSeq)
  const target = savedChapter.value?.id || chapters.value[0]?.id
  if (target) router.push("/books/" + book.value.id + "/chapters/" + target)
}

async function loadShelfGroups() {
  try {
    shelfGroups.value = await api.get<ShelfGroup[]>("/bookshelf/groups")
  } catch {
    shelfGroups.value = []
  }
}

async function loadBookGroups() {
  const seq = loadSeq
  if (!book.value || !favorite.value) {
    bookGroupIds.value = []
    return
  }
  try {
    const res = await api.get<{ group_ids: string[] }>("/bookshelf/favorites/" + book.value.id + "/groups")
    if (seq === loadSeq && favorite.value) bookGroupIds.value = res.group_ids || []
  } catch {
    if (seq === loadSeq) bookGroupIds.value = []
  }
}

async function saveBookGroups() {
  if (!book.value) return
  groupSaving.value = true
  groupError.value = ""
  try {
    await api.put("/bookshelf/favorites/" + book.value.id + "/groups", {
      group_ids: bookGroupIds.value,
    })
    alert(i18n.t('book_group_saved'))
  } catch (e) {
    groupError.value = e instanceof Error ? e.message : i18n.t('book_group_failed')
  } finally {
    groupSaving.value = false
  }
}

async function deleteThisBook() {
  if (!book.value || !confirm(i18n.t('home_delete_confirm', { title: book.value.title }))) return
  try {
    await api.delete('/books/' + book.value.id)
    router.push("/")
  } catch (e) {
    alert(e instanceof Error ? e.message : i18n.t('book_delete_failed'))
  }
}

async function resyncBook() {
  if (!book.value) return
  const id = book.value.id
  syncing.value = true
  try {
    const result = await api.post<any>('/books/' + id + '/sync')
    await reportSyncResult(id, result)
  } catch (e) {
    alert(e instanceof Error ? e.message : i18n.t('book_sync_failed'))
  } finally {
    syncing.value = false
  }
}

async function refetchBookContent() {
  if (!book.value) return
  if (!window.confirm(i18n.t('book_refetch_confirm'))) return
  const id = book.value.id
  syncing.value = true
  try {
    const result = await api.post<any>(
      '/books/' + id + '/sync?refetch_content=true',
    )
    await reportSyncResult(id, result)
  } catch (e) {
    alert(e instanceof Error ? e.message : i18n.t('book_sync_failed'))
  } finally {
    syncing.value = false
  }
}

async function reportSyncResult(id: string, result: {
  created_chapters: number
  skipped_chapters: number
  repaired_chapters?: number
  failed_chapters?: { title: string; chapter_number: number; error: string }[]
}) {
  if (route.params.id !== id) return
  const failures = result.failed_chapters ?? []
  const failed = failures.length
  const failedSuffix = failed ? i18n.t('book_failed_suffix', { n: failed }) : ''
  const repaired = result.repaired_chapters || 0
  // Text another book had overwritten is repaired silently otherwise.
  const repairedSuffix = repaired
    ? i18n.t('book_sync_repaired_suffix', { n: repaired })
    : ''
  const summary = i18n.t('book_sync_result', {
    created: result.created_chapters,
    skipped: result.skipped_chapters,
    failed: failedSuffix,
  }) + repairedSuffix
  const examples = failures.slice(0, 3).map(ch => i18n.t('book_sync_failure_detail', {
    number: ch.chapter_number, title: ch.title, reason: ch.error,
  }))
  alert([summary, ...examples].join('\n'))
  const [updated] = await Promise.all([store.fetchBook(id), loadChapterList()])
  if (route.params.id !== id) return
  book.value = updated
  kindOverride.value = updated.kind_override ?? ""
  initCategorySelection()
}

async function loadAlternates(bookId?: string) {
  const id = bookId || (route.params.id as string)
  try {
    const res = await api.get<any>("/books/" + id + "/sources")
    if (route.params.id === id) alternates.value = res.sources || []
  } catch { /* non-critical */ }
}

/**
 * Switch to another copy of this book.
 *
 * The copy is another book row with its own detail page, so this navigates.
 * ``/books/:id`` reuses this component for the new id, which is why the route
 * watcher below -- not ``onMounted`` -- is what loads a book.
 */
function switchSource(id: string) {
  if (!id || id === route.params.id) return
  showSources.value = false
  router.push("/books/" + id)
}

/**
 * Load everything for one book row.
 *
 * Called for the first render *and* whenever the route id changes: clicking
 * another source used to leave the page showing the previous book (the URL
 * changed, the component was reused, and nothing re-read the id).
 */
async function loadBook(bookId: string) {
  const seq = ++loadSeq
  favoriteError.value = false
  favoriteBusy.value = false
  void loadProgress(bookId, seq)
  loading.value = true
  error.value = ""
  // Reset every per-book piece of state before the new data arrives, so a slow
  // request cannot render the previous book's chapters, source list or
  // bookmarks against the new id.
  book.value = null
  descriptionOpen.value = false
  bookmarkError.value = ""
  bookmarks.value = []
  alternates.value = []
  showSources.value = false
  coverPickerOpen.value = false
  coverPreviewOpen.value = false
  coverError.value = ""
  savedChapterId.value = null
  savedPosition.value = null
  favorite.value = false
  customTags.value = []
  tagDetail.value = null
  selectedCategoryIds.value = []
  bookGroupIds.value = []
  editing.value = false
  kindStatus.value = ""
  kindError.value = ""
  try {
    const details = await store.fetchBook(bookId)
    if (seq !== loadSeq) return
    book.value = details
    kindOverride.value = details.kind_override ?? ""
    favorite.value = details.is_favorite || false
  } catch (e) {
    if (seq === loadSeq) error.value = e instanceof Error ? e.message : i18n.t('book_load_failed')
    return
  } finally {
    if (seq === loadSeq) loading.value = false
  }
  void (async () => {
    try {
      await Promise.all([loadCustomTags(), loadCategories(), loadShelfGroups(), loadBookGroups(), loadAlternates(bookId), loadBookmarks()])
      if (seq === loadSeq) initCategorySelection()
    } catch { /* secondary data must never break the page */ }
  })()
}

watch(
  () => route.params.id,
  (id) => {
    if (id) void loadBook(String(id))
  },
  { immediate: true },
)
</script>

<template>
  <div class="min-h-screen bg-paper dark:bg-gray-950 dark:text-gray-100">
    <NavBar />

    <main class="max-w-4xl mx-auto px-4 pt-3 pb-10 sm:px-6 sm:pt-6">
      <button
        @click="goBack"
        class="text-sm text-muted dark:text-gray-400 hover:text-accent mb-2 inline-flex min-h-11 items-center gap-1 transition-colors"
      >&larr; {{ i18n.t('book_back') }}</button>

      <p v-if="loading" class="text-muted dark:text-gray-400">{{ i18n.t('book_loading') }}</p>
      <p v-else-if="error" role="alert" class="text-red-600 dark:text-red-300">{{ error }}
        <button class="detail-action ml-2" @click="loadBook(String(route.params.id))">{{ i18n.t('try_again') }}</button>
      </p>

      <template v-else-if="book">
        <header class="mb-5 rounded-2xl border border-border/80 bg-surface p-4 shadow-sm dark:border-gray-800 dark:bg-gray-900 sm:p-6">
          <div class="flex items-start gap-4 sm:gap-6">
            <button
              v-if="showCovers && book.cover"
              type="button"
              @click="coverPreviewOpen = true"
              :aria-label="i18n.t('image_viewer_open') + ' · ' + book.title"
              :title="i18n.t('image_viewer_open')"
              class="relative aspect-[2/3] w-24 shrink-0 cursor-zoom-in overflow-hidden rounded-xl bg-paper shadow-md dark:bg-gray-800 sm:w-36"
            >
              <BookCover :src="book.cover" :title="book.title" :author="i18n.authorLabel(book.author_name)" priority class="h-full w-full" />
              <span aria-hidden="true" class="absolute bottom-1.5 right-1.5 rounded-md bg-black/65 px-1.5 py-0.5 text-sm text-white">
                ⤢
              </span>
            </button>
            <BookCover v-else-if="showCovers" :title="book.title" :author="i18n.authorLabel(book.author_name)" class="aspect-[2/3] w-24 shrink-0 rounded-xl sm:w-36" />
            <div class="min-w-0 flex-1">
              <h1 class="mb-2 break-words text-xl font-bold leading-tight sm:text-3xl">{{ book.title }}</h1>
              <button
                v-if="book.author_name && book.author_name !== 'Unknown'"
                @click="searchByField('author', book.author_name)"
                :title="i18n.t('book_author_search')"
                class="mb-2 break-words text-left text-sm text-muted transition-colors hover:text-accent dark:text-gray-400"
              >{{ book.author_name }}</button>
              <span v-else class="block text-xs text-muted dark:text-gray-400">{{ i18n.t('admin_unknown_author') }}</span>
              <div class="flex flex-wrap items-center gap-1.5">
                <span
                  v-if="book.kind"
                  class="rounded-full bg-accent/10 px-2 py-1 text-xs font-medium text-accent"
                >{{ i18n.t(book.kind === 'comic' ? 'kind_comics' : 'kind_novels') }}</span>
                <span
                  class="rounded-full px-2 py-1 text-xs"
                  :class="book.status === 'completed'
                    ? 'bg-green-100 text-green-800 dark:bg-green-900/60 dark:text-green-200'
                    : 'bg-gray-100 text-gray-700 dark:bg-gray-800 dark:text-gray-300'"
                >{{ i18n.bookStatus(book.status) }}</span>
                <span
                  v-if="book.is_public && book.all_ages_confirmed"
                  class="rounded-full bg-green-100 px-2 py-1 text-xs text-green-800 dark:bg-green-900/60 dark:text-green-200"
                >{{ i18n.t('book_all_ages_confirmed') }}</span>
              </div>
              <p class="mt-2 text-xs text-muted dark:text-gray-400">
                {{ i18n.t('book_updated', { date: new Date(book.updated_at).toLocaleDateString() }) }}
              </p>
              <p v-if="chapters.length" class="mt-2 text-xs text-accent">
                {{ i18n.t('book_chapters_count', { n: chapters.length }) }}<template v-if="progressLabel"> · {{ progressLabel }}</template>
              </p>
            </div>
          </div>

          <div class="mt-4 flex flex-wrap items-stretch gap-2">
            <button
              @click="startReading"
              :disabled="progressPending || chaptersPending || (!chaptersFailed && !chapters.length)"
              class="inline-flex min-h-11 flex-1 items-center justify-center whitespace-nowrap rounded-xl bg-accent px-4 text-sm font-semibold text-white transition-opacity hover:opacity-90 disabled:opacity-40 sm:flex-none"
            >{{ progressPending ? i18n.t('book_resume_wait') : chaptersPending ? i18n.t('toc_loading')
              : chaptersFailed ? i18n.t('toc_retry') : !chapters.length ? i18n.t('book_no_chapters')
              : progressFailed ? i18n.t('book_resume_retry') : resumeLabel }}</button>
            <router-link v-if="progressFailed && chapters.length" class="detail-action" :to="'/books/' + book.id + '/chapters/' + chapters[0].id + '?position=0'">{{ i18n.t('read_from_start') }}</router-link>
            <button
              @click="toggleFavorite"
              :aria-pressed="favorite"
              :disabled="favoriteBusy"
              class="detail-action"
              :class="{ 'text-accent': favorite }"
            >{{ favorite ? i18n.t('book_favorite_added') : i18n.t('book_favorite') }}</button>
            <button v-if="chapters.length" class="detail-action" @click="goToChapters">
              {{ i18n.t('reader_toc') }}
            </button>
          </div>
          <p v-if="savedPosition !== null && !savedChapter && chapters.length" class="mt-3 text-sm text-muted dark:text-gray-400">{{ i18n.t('toc_repaired') }}</p>

          <p v-if="favoriteError" role="alert" class="mt-2 text-sm text-red-500">{{ i18n.t('favorite_failed') }}</p>
          <div v-if="book.tag_names?.length || book.category_names?.length" class="mt-4 flex flex-wrap gap-1.5">
            <template
              v-for="tag in book.tag_names"
              :key="'tag-' + tag"
            >
              <button
                v-if="!editing"
                @click="searchByField('tags', tag)"
                :title="i18n.t('book_tag_search')"
                class="rounded-full bg-gray-100 px-2.5 py-1.5 text-xs text-muted transition-colors hover:text-accent dark:bg-gray-800 dark:text-gray-300"
              >{{ tag }}</button>
              <span
                v-else
                class="inline-flex items-center text-xs px-2 py-0.5 rounded bg-gray-100 dark:bg-gray-700 text-muted dark:text-gray-400"
              >
                {{ tag }}
                <button
                  v-if="auth.isAdmin"
                  @click="removeSourceTag(tag)"
                  class="ml-1 text-red-400 hover:text-red-600"
                  :title="i18n.t('book_source_tag_remove')"
                >&times;</button>
              </span>
            </template>
            <template
              v-for="cat in book.category_names"
              :key="'category-' + cat"
            >
              <button
                v-if="!editing"
                @click="searchByField('category', cat)"
                :title="i18n.t('book_category_search')"
                class="rounded-full bg-accent/10 px-2.5 py-1.5 text-xs text-accent transition-colors hover:bg-accent/20"
              >{{ cat }}</button>
              <span v-else class="text-xs px-2 py-0.5 rounded bg-accent/10 text-accent">{{ cat }}</span>
            </template>
          </div>
        </header>

        <section v-if="book.description" class="mb-5 rounded-2xl border border-border/80 bg-surface p-4 dark:border-gray-800 dark:bg-gray-900 sm:p-6">
          <h2 class="mb-2 text-base font-semibold">{{ i18n.t('book_description') }}</h2>
          <p id="book-description" :class="{ 'line-clamp-4': descriptionLong && !descriptionOpen }" class="whitespace-pre-line break-words text-sm leading-relaxed text-muted dark:text-gray-300">{{ book.description }}</p>
          <button v-if="descriptionLong" class="mt-1 min-h-9 text-sm text-accent" :aria-expanded="descriptionOpen"
            aria-controls="book-description" @click="descriptionOpen = !descriptionOpen">{{ i18n.t(descriptionOpen ? 'book_collapse_intro' : 'book_expand_intro') }}</button>
        </section>

        <div class="mb-5 space-y-2">
          <div class="flex flex-wrap items-center gap-2">
            <button
              v-if="alternates.length > 1"
              @click="showSources = !showSources"
              :aria-expanded="showSources"
              class="detail-action"
            >{{ i18n.t('book_switch_source') }} ({{ alternates.length }})</button>
            <button
              v-if="alternates.length > 1"
              @click="coverPickerOpen = true"
              class="detail-action"
            >{{ i18n.t('book_cover_select') }}</button>
            <router-link
              :to="'/discover?book_id=' + book.id"
              class="detail-action"
            >{{ i18n.t('book_find_similar') }}</router-link>
            <a :href="'/api/books/' + book.id + '/epub'" class="detail-action" download>
              {{ i18n.t('book_download_epub') }}
            </a>
            <button
              @click="editing = !editing"
              :aria-pressed="editing"
              class="detail-action text-accent"
            >{{ editing ? i18n.t('book_edit_done') : i18n.t('book_edit') }}</button>
          </div>
          <p v-if="coverError" class="text-xs text-red-600 dark:text-red-400">{{ coverError }}</p>
          <div
            v-if="showSources && alternates.length > 1"
            class="divide-y divide-border rounded-xl border border-border bg-surface dark:divide-gray-800 dark:border-gray-800 dark:bg-gray-900"
          >
            <button
              v-for="alt in alternates"
              :key="alt.id"
              @click="switchSource(alt.id)"
              class="flex min-h-11 w-full items-center justify-between gap-2 px-3 py-2 text-left text-sm transition-colors hover:bg-accent/5"
              :class="alt.is_current ? 'font-medium text-accent' : ''"
            >
              <span class="min-w-0 break-words">
                {{ alt.source_name || alt.source_id || i18n.t('book_unknown_source') }}
                <span class="text-xs text-muted dark:text-gray-400">
                  ({{ i18n.t('book_chapters_count', { n: alt.chapter_count }) }})
                </span>
              </span>
              <span class="shrink-0 text-xs text-muted dark:text-gray-400">
                {{ alt.is_current ? i18n.t('book_current') : i18n.t('book_switch') }}
              </span>
            </button>
          </div>
          <div v-if="editing && (auth.isAdmin || canPublish)" class="flex flex-wrap items-center gap-2">
            <button
              v-if="canPublish && !book.is_r18"
              @click="convertToR18"
              :disabled="convertingToR18"
              class="detail-action text-purple-700 dark:text-purple-400"
            >{{ convertingToR18 ? i18n.t('book_converting_r18') : i18n.t('book_convert_r18') }}</button>
            <button
              v-if="canPublish && book.is_public"
              @click="unpublishBook"
              :disabled="publishing"
              class="detail-action"
            >{{ i18n.t('book_unpublish') }}</button>
            <button
              v-if="auth.isAdmin && book.source_id"
              @click="resyncBook"
              :disabled="syncing"
              class="detail-action"
            >{{ syncing ? i18n.t('book_syncing') : i18n.t('book_resync') }}</button>
            <button
              v-if="auth.isAdmin && book.source_id"
              @click="refetchBookContent"
              :disabled="syncing"
              :title="i18n.t('book_refetch_hint')"
              class="detail-action"
            >{{ i18n.t('book_refetch') }}</button>
            <button
              v-if="auth.isAdmin"
              @click="deleteThisBook"
              class="detail-action text-red-600 dark:text-red-400"
            >{{ i18n.t('book_delete') }}</button>
          </div>
        </div>

        <section v-if="auth.isAdmin && editing" class="mb-5 rounded-2xl border border-border/80 bg-surface p-4 dark:border-gray-800 dark:bg-gray-900 sm:p-6">
          <form class="flex flex-wrap items-end gap-2" @submit.prevent="saveKind">
            <label class="flex flex-col gap-1.5 text-sm font-medium">
              {{ i18n.t('book_kind_manage') }}
              <select
                v-model="kindOverride"
                @change="kindStatus = ''; kindError = ''"
                :disabled="kindSaving"
                class="min-h-11 rounded-xl border border-border bg-paper px-3 text-sm dark:border-gray-700 dark:bg-gray-800"
              >
                <option value="">{{ i18n.t('book_kind_auto') }}</option>
                <option value="novel">{{ i18n.t('kind_novels') }}</option>
                <option value="comic">{{ i18n.t('kind_comics') }}</option>
              </select>
            </label>
            <button type="submit" :disabled="kindSaving || kindOverride === (book.kind_override ?? '')" class="detail-action">
              {{ i18n.t('book_kind_save') }}
            </button>
          </form>
          <p v-if="kindStatus" role="status" class="mt-2 text-xs text-green-700 dark:text-green-300">{{ kindStatus }}</p>
          <p v-if="kindError" role="alert" class="mt-2 text-xs text-red-600 dark:text-red-400">{{ kindError }}</p>
        </section>

        <section v-if="auth.isAdmin && editing" class="mb-8 rounded-2xl border border-border/80 bg-surface p-4 dark:border-gray-800 dark:bg-gray-900 sm:p-6">
          <h2 class="text-lg font-semibold mb-3">{{ i18n.t('book_category_manage') }}</h2>
          <div v-if="allCategories.length" class="flex flex-wrap gap-3 mb-3">
            <label
              v-for="cat in allCategories"
              :key="cat.id"
              class="inline-flex items-center gap-1.5 text-sm cursor-pointer"
            >
              <input type="checkbox" :value="cat.id" v-model="selectedCategoryIds" class="rounded" />
              <span>{{ cat.name }}</span>
            </label>
          </div>
          <p v-else class="text-xs text-muted dark:text-gray-400 mb-3">{{ i18n.t('book_category_empty') }}</p>
          <div class="flex flex-wrap items-center gap-2 mb-3">
            <input
              v-model="newCategoryName"
              :placeholder="i18n.t('book_category_name_placeholder')"
              @keyup.enter="createCategory"
              class="w-36 px-2 py-1.5 rounded border border-border dark:border-gray-700 text-xs bg-paper dark:bg-gray-800"
            />
            <label class="inline-flex items-center gap-1 text-xs text-muted dark:text-gray-400 cursor-pointer">
              <input type="checkbox" v-model="newCategoryR18" class="rounded" />
              {{ i18n.t('book_category_r18') }}
            </label>
            <button
              @click="createCategory"
              :disabled="categoryCreating"
              class="px-3 py-1.5 rounded border border-accent/40 text-accent text-xs font-medium hover:bg-accent/5 disabled:opacity-50"
            >{{ i18n.t('book_category_add') }}</button>
          </div>
          <button
            @click="saveCategories"
            :disabled="categorySaving"
            class="px-3 py-1.5 rounded bg-accent text-white text-xs font-medium hover:opacity-90 disabled:opacity-50"
          >{{ i18n.t('book_category_save') }}</button>
          <button
            @click="autoCategorizeBook"
            :disabled="autoCategorizing"
            class="px-3 py-1.5 rounded border border-accent/40 text-accent text-xs font-medium hover:bg-accent/5 disabled:opacity-50"
          >{{ autoCategorizing ? i18n.t('book_category_auto_running') : i18n.t('book_category_auto') }}</button>
          <p v-if="categoryError" class="text-xs text-red-600 mt-2">{{ categoryError }}</p>
        </section>

        <details v-if="editing || customTags.length" class="mb-5" :open="editing">
          <summary class="mb-3 cursor-pointer text-base font-semibold">{{ i18n.t('book_custom_tags') }} ({{ customTags.length }})</summary>
          <div v-if="customTags.length" class="flex flex-wrap gap-2 mb-3">
            <template
              v-for="tag in customTags"
              :key="tag.id"
            >
              <button
                v-if="!editing"
                @click="searchByField('tags', tag.name)"
                :title="i18n.t('book_tag_search')"
                class="inline-flex items-center gap-1 text-xs px-2 py-1 rounded bg-amber-100 dark:bg-amber-900/60 text-amber-700 dark:text-amber-300 hover:opacity-80 transition-opacity"
              >
                {{ tag.name }} ×{{ tag.count }}
                <span
                  v-if="tag.is_public"
                  @click.stop="tagDetail = tag"
                  class="text-accent cursor-pointer"
                  :title="i18n.t('book_tag_detail')"
                >ℹ</span>
              </button>
              <span
                v-else
                class="inline-flex items-center gap-1 text-xs px-2 py-1 rounded bg-amber-100 dark:bg-amber-900/60 text-amber-700 dark:text-amber-300"
              >
                {{ tag.name }} ×{{ tag.count }}
                <span
                  v-if="tag.applied_by_me"
                  @click="removeCustomTag(tag)"
                  class="text-red-500 hover:text-red-700 cursor-pointer"
                  :title="i18n.t('book_tag_remove')"
                >&times;</span>
              </span>
            </template>
          </div>
          <p v-else class="text-xs text-muted dark:text-gray-400 mb-3">{{ i18n.t('book_custom_tags_empty') }}</p>
          <div class="flex flex-wrap items-center gap-2">
            <input
              v-model="newTagName"
              :placeholder="i18n.t('book_tag_name_placeholder')"
              @keyup.enter="addCustomTag"
              class="w-36 px-3 py-1.5 rounded border border-border dark:border-gray-700 text-sm bg-paper dark:bg-gray-800"
            />
            <label class="inline-flex items-center gap-1 text-xs text-muted dark:text-gray-400 cursor-pointer">
              <input type="checkbox" v-model="newTagPublic" class="rounded" />
              {{ i18n.t('book_tag_public') }}
            </label>
            <label v-if="newTagPublic" class="inline-flex items-center gap-1 text-xs text-muted dark:text-gray-400 cursor-pointer">
              <input type="checkbox" v-model="newTagShowUser" class="rounded" />
              {{ i18n.t('book_tag_show_user') }}
            </label>
            <button
              @click="addCustomTag"
              :disabled="tagSaving"
              class="px-3 py-1.5 rounded bg-accent text-white text-xs font-medium hover:opacity-90 disabled:opacity-50"
            >{{ i18n.t('book_tag_add') }}</button>
          </div>
          <p v-if="tagError" class="text-xs text-red-600 mt-2">{{ tagError }}</p>
        </details>

        <details v-if="favorite && editing" open class="mb-5">
          <summary class="mb-3 cursor-pointer text-base font-semibold">{{ i18n.t('book_shelf_groups') }} ({{ bookGroupIds.length }})</summary>
          <div v-if="shelfGroups.length" class="flex flex-wrap gap-3 mb-3">
            <label v-for="g in shelfGroups" :key="g.id" class="inline-flex items-center gap-1.5 text-sm cursor-pointer">
              <input type="checkbox" :value="g.id" v-model="bookGroupIds" class="rounded" />
              <span>{{ g.name }}</span>
            </label>
          </div>
          <p v-else class="text-xs text-muted dark:text-gray-400 mb-3">{{ i18n.t('home_group_empty') }}</p>
          <button
            @click="saveBookGroups"
            :disabled="groupSaving"
            class="px-3 py-1.5 rounded bg-accent text-white text-xs font-medium hover:opacity-90 disabled:opacity-50"
          >{{ i18n.t('book_group_save') }}</button>
          <p v-if="groupError" class="text-xs text-red-600 mt-2">{{ groupError }}</p>
        </details>

        <details v-if="bookmarks.length || editing || bookmarkError" :open="bookmarks.length <= 2 || !!bookmarkError" class="mb-5">
          <summary class="cursor-pointer text-base font-semibold mb-2">{{ i18n.t('book_bookmarks_title') }} ({{ bookmarks.length }})</summary>
          <p v-if="bookmarkError" role="alert" class="mb-2 text-sm text-red-600 dark:text-red-300">{{ bookmarkError }}
            <button v-if="!bookmarks.length" class="ml-2 underline" @click="loadBookmarks">{{ i18n.t('try_again') }}</button>
          </p>
          <p v-if="bookmarks.length === 0 && !bookmarkError" class="text-xs text-muted dark:text-gray-400">{{ i18n.t('book_bookmarks_empty') }}</p>
          <div v-else class="divide-y divide-border border border-border dark:border-gray-700 rounded-lg bg-surface dark:bg-gray-900">
            <div v-for="bm in bookmarks" :key="bm.id" class="flex items-center gap-2 px-4 py-2.5">
              <router-link
                :to="'/books/' + book.id + '/chapters/' + bm.chapter_id + '?position=' + bm.position"
                class="min-w-0 flex-1 no-underline"
              >
                <span class="block truncate text-sm hover:text-accent">
                  {{ bm.chapter_title || i18n.t('reader_bookmark_chapter', { n: bm.chapter_number || '' }) }}
                </span>
                <span class="block text-xs text-muted dark:text-gray-400">{{ i18n.t('reader_bookmark_position', { p: bm.position }) }}</span>
              </router-link>
              <button
                @click="removeBookmark(bm.id)"
                class="shrink-0 text-xs text-red-400 hover:text-red-600 px-1.5"
                :title="i18n.t('reader_bookmark_delete')"
              >&times;</button>
            </div>
          </div>
        </details>

        <section id="book-chapters" tabindex="-1" class="scroll-mt-28 focus:outline-none sm:scroll-mt-20">
          <h2 class="text-lg font-semibold mb-3">
            {{ i18n.t('book_chapters') }}
            <span class="text-sm font-normal text-muted dark:text-gray-400">({{ chapters.length }})</span>
          </h2>

          <p v-if="chaptersPending" role="status" class="text-sm">{{ i18n.t('toc_loading') }}</p>
          <p v-else-if="chaptersFailed" role="alert" class="text-sm">{{ i18n.t('toc_load_failed') }}
            <button type="button" class="detail-action ml-2" @click="loadChapterList">{{ i18n.t('try_again') }}</button>
          </p>
          <p v-else-if="chapters.length === 0" class="text-muted dark:text-gray-400 text-sm">{{ i18n.t('book_no_chapters') }}</p>

          <ChapterDirectory v-else :key="book.id" :chapters="chapters" :current-id="savedChapterId" v-slot="{ chapter: ch }"
            class="rounded-2xl border border-border bg-surface p-3 dark:border-gray-800 dark:bg-gray-900"
          >
            <router-link
              :to="'/books/' + book.id + '/chapters/' + ch.id"
              :aria-current="ch.id === savedChapterId ? 'page' : undefined"
              :class="{ 'text-accent font-semibold bg-accent/5': ch.id === savedChapterId }"
              class="flex min-h-12 items-center justify-between gap-3 px-4 py-3 transition-colors hover:bg-accent/5"
            >
              <span class="flex min-w-0 items-baseline gap-2 text-sm">
                <span v-if="hasChapterPrefix(ch)" class="shrink-0 tabular-nums text-muted dark:text-gray-400">{{ ch.chapter_number }}.</span>
                <span class="break-words">{{ ch.title || i18n.t('book_chapter', { n: ch.chapter_number }) }}</span>
              </span>
              <span aria-hidden="true" class="shrink-0 text-xs text-muted dark:text-gray-400">&rarr;</span>
            </router-link>
          </ChapterDirectory>
        </section>
      </template>

      <ImageViewer
        v-if="coverPreviewOpen && showCovers && book?.cover"
        :src="book.cover"
        :alt="book.title"
        @close="coverPreviewOpen = false"
      />

      <div v-if="coverPickerOpen" class="fixed inset-0 z-50 flex items-center justify-center bg-black/40 p-4" @click.self="coverPickerOpen = false">
        <div class="max-h-[90dvh] w-full max-w-lg overflow-y-auto rounded-xl border border-border bg-white p-4 dark:border-gray-700 dark:bg-gray-900">
          <h3 class="text-sm font-semibold mb-3">{{ i18n.t('book_cover_choose') }}</h3>
          <div class="grid grid-cols-3 gap-3">
            <button
              v-for="alt in alternates"
              :key="alt.id"
              @click="chooseCover(alt)"
              class="flex flex-col items-center gap-1 p-2 rounded border border-border dark:border-gray-700 hover:border-accent/40 hover:bg-accent/5 transition-colors"
            >
              <img
                v-if="alt.cover"
                :src="alt.cover"
                :alt="alt.title"
                class="aspect-[2/3] w-full max-w-24 object-cover rounded border border-border dark:border-gray-700"
              />
              <span
                v-else
                class="flex aspect-[2/3] w-full max-w-24 items-center justify-center rounded border border-border text-xs text-muted dark:border-gray-700 dark:text-gray-400"
              >{{ i18n.t('book_cover_none') }}</span>
              <span class="text-xs text-muted dark:text-gray-400 truncate w-full text-center">
                {{ alt.source_name || alt.id }}<template v-if="alt.is_current"> · {{ i18n.t('book_cover_current') }}</template>
              </span>
            </button>
          </div>
          <div class="mt-4 flex items-center gap-2">
            <button
              @click="resetCover"
              class="px-3 py-1.5 rounded border border-border dark:border-gray-700 text-xs"
            >{{ i18n.t('book_cover_reset') }}</button>
            <button
              @click="coverPickerOpen = false"
              class="px-3 py-1.5 rounded border border-border dark:border-gray-700 text-xs"
            >{{ i18n.t('home_close') }}</button>
          </div>
        </div>
      </div>

      <div v-if="tagDetail" class="fixed inset-0 z-50 flex items-center justify-center bg-black/40 p-4" @click.self="tagDetail = null">
        <div class="w-full max-w-sm rounded-lg border border-border dark:border-gray-700 bg-white dark:bg-gray-900 p-4">
          <h3 class="text-sm font-semibold mb-1">{{ tagDetail.name }}</h3>
          <p class="text-xs text-muted dark:text-gray-400 mb-3">{{ i18n.t('book_tag_count', { n: tagDetail.count }) }}</p>
          <ul v-if="tagDetail.show_user && tagDetail.users.length" class="space-y-1 text-sm max-h-48 overflow-y-auto">
            <li v-for="u in tagDetail.users" :key="u.id">{{ u.username }}</li>
          </ul>
          <p v-else class="text-xs text-muted dark:text-gray-400">{{ i18n.t('book_tag_users_hidden') }}</p>
          <button
            @click="tagDetail = null"
            class="mt-4 px-3 py-1.5 rounded border border-border dark:border-gray-700 text-xs"
          >{{ i18n.t('home_close') }}</button>
        </div>
      </div>
    </main>
  </div>
</template>

<style scoped>
.detail-action {
  @apply inline-flex min-h-11 items-center justify-center rounded-xl border border-border bg-surface px-3
    text-center text-sm transition-colors hover:bg-accent/5 disabled:opacity-50 dark:border-gray-700 dark:bg-gray-900;
}
</style>
