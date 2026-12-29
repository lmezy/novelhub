import { ref, shallowRef, watch } from "vue"
import { useBooksStore, type Chapter } from "../stores/books"

// Loading the directory can take longer than the book or chapter itself.
// Keep its retry and error state separate from the content already on screen.
export function useChapterList(bookId: () => string | undefined) {
  const store = useBooksStore()
  const chapters = shallowRef<Chapter[]>([])
  const chaptersPending = ref(false)
  const chaptersFailed = ref(false)
  let sequence = 0

  async function loadChapterList() {
    const current = ++sequence
    const id = bookId()
    chapters.value = []
    chaptersPending.value = Boolean(id)
    chaptersFailed.value = false
    if (!id) return
    try {
      const rows = await store.fetchChapters(id)
      if (current === sequence) chapters.value = rows
    } catch {
      if (current === sequence) chaptersFailed.value = true
    } finally {
      if (current === sequence) chaptersPending.value = false
    }
  }

  watch(bookId, loadChapterList, { immediate: true })
  return { chapters, chaptersPending, chaptersFailed, loadChapterList }
}
