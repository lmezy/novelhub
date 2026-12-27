import { computed, onBeforeUnmount, ref, watch, type Ref } from "vue"

// Add a numeric prefix only when the title does not provide its own.
export function hasChapterPrefix(chapter: { title?: string | null }) {
  return !!chapter.title && !/^\s*(?:第\s*[零〇一二三四五六七八九十百千两兩\d]+\s*[章节節回話话卷]|\d+[\s.、：])/u.test(chapter.title)
}

/**
 * Renders long lists in chunks: only the first `chunkSize` items are mounted,
 * and an IntersectionObserver sentinel grows the window as the user scrolls.
 * A 2000-chapter book no longer mounts 2000 DOM nodes at once.
 */
export function useChunkedList<T>(items: Ref<T[]>, chunkSize = 200) {
  const start = ref(0)
  const visibleCount = ref(chunkSize)
  const visible = computed(() => items.value.slice(start.value, visibleCount.value))
  const hasMore = computed(() => visibleCount.value < items.value.length)
  const sentinel = ref<HTMLElement | null>(null)

  let observer: IntersectionObserver | null = null

  watch(sentinel, (el) => {
    observer?.disconnect()
    observer = null
    if (el) {
      observer = new IntersectionObserver((entries) => {
        if (entries.some((e) => e.isIntersecting)) {
          visibleCount.value += chunkSize
        }
      })
      observer.observe(el)
    }
  })

  // New data (different book / refreshed chapters) starts from the top again.
  function locate(index: number) {
    start.value = Math.max(0, Math.min(items.value.length - chunkSize, index - Math.floor(chunkSize / 2)))
    visibleCount.value = start.value + chunkSize
  }
  function earlier() {
    start.value = Math.max(0, start.value - chunkSize)
  }
  watch(items, () => locate(0))

  onBeforeUnmount(() => observer?.disconnect())

  return { visible, hasMore, sentinel, start, locate, earlier }
}
