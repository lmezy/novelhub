<script setup lang="ts">
import { computed, nextTick, ref, watch } from "vue"
import type { Chapter } from "../stores/books"
import { useI18nStore } from "../stores/i18n"
import { useChunkedList } from "../utils/useChunkedList"

const props = defineProps<{ chapters: Chapter[], currentId?: string | null, autoLocate?: boolean, displayTitle?: (chapter: Chapter) => string }>()
const i18n = useI18nStore()
const query = ref("")
const descending = ref(false)
const ordered = computed(() => descending.value ? [...props.chapters].reverse() : props.chapters)
const matches = computed(() => {
  const term = query.value.trim().toLocaleLowerCase()
  if (!term) return ordered.value
  if (/^\d+$/.test(term)) {
    return ordered.value.filter(chapter => chapter.chapter_number === Number(term))
  }
  return ordered.value.filter(chapter =>
    (chapter.title || "").toLocaleLowerCase().includes(term) ||
    props.displayTitle?.(chapter).toLocaleLowerCase().includes(term)
  )
})
const { visible, sentinel, hasMore, start, locate, earlier } = useChunkedList(matches)
const list = ref<HTMLElement | null>(null)
const viewport = ref<HTMLElement | null>(null)
let jumpSeq = 0
const currentIndex = computed(() => ordered.value.findIndex(ch => ch.id === props.currentId))

async function showEarlier() {
  const el = viewport.value
  if (!el) return
  const before = el.scrollHeight - el.scrollTop
  earlier()
  await nextTick()
  el.scrollTop = el.scrollHeight - before
}

async function jump(index: number) {
  const seq = ++jumpSeq
  query.value = ""
  await nextTick()
  if (seq !== jumpSeq) return
  locate(index)
  await nextTick()
  const row = list.value?.children[index - start.value]
  const el = viewport.value
  if (!row || !el || seq !== jumpSeq) return
  // Only move the chapter list. Opening book details must not scroll past
  // the cover, description and resume button.
  el.scrollTop += row.getBoundingClientRect().top - el.getBoundingClientRect().top
    - (el.clientHeight - row.clientHeight) / 2
}

function onSearch(event: Event) {
  jumpSeq++
  const value = (event.target as HTMLInputElement).value
  if (!value.trim() && currentIndex.value >= 0) void jump(currentIndex.value)
  else if (viewport.value) viewport.value.scrollTop = 0
}

function openOnlyMatch(event: KeyboardEvent) {
  if (event.isComposing || !query.value.trim() || matches.value.length !== 1) return
  const row = list.value?.firstElementChild
  if (row instanceof HTMLElement) row.click()
}

watch([currentIndex, ordered], ([index]) => {
  if (!query.value.trim() && index >= 0) void jump(index)
  else if (viewport.value) viewport.value.scrollTop = 0
}, { immediate: true })
</script>

<template>
  <div>
    <div v-if="chapters.length" class="mb-2 flex flex-wrap items-center gap-1 text-sm text-accent">
      <button type="button" class="min-h-10 px-1.5" @click="jump(descending ? chapters.length - 1 : 0)">{{ i18n.t('toc_start') }}</button>
      <button v-if="currentIndex >= 0" type="button" class="min-h-10 rounded-lg bg-accent/10 px-1.5 font-semibold" @click="jump(currentIndex)">{{ i18n.t('toc_current') }} · {{ ordered[currentIndex].chapter_number }}</button>
      <button type="button" class="min-h-10 px-1.5" @click="jump(descending ? 0 : chapters.length - 1)">{{ i18n.t('toc_end') }}</button>
      <button v-if="chapters.length > 1" type="button" class="ml-auto min-h-10 px-1.5 text-xs font-medium" @click="descending = !descending">
        <span aria-hidden="true">⇅</span> {{ i18n.t(descending ? 'toc_forward' : 'toc_reverse') }}
      </button>
    </div>
    <input v-model="query" type="search" @input="onSearch" @keydown.enter="openOnlyMatch"
      :aria-label="i18n.t('book_find_chapter')" :placeholder="i18n.t('book_find_chapter')"
      class="mb-2 min-h-11 w-full rounded-lg border border-border bg-paper px-3 text-base text-ink focus:border-accent dark:border-gray-700 dark:bg-gray-800 dark:text-gray-100 sm:text-sm"
    />
    <p v-if="query.trim()" role="status" class="mb-2 text-xs text-muted dark:text-gray-400">
      {{ i18n.t('book_chapter_matches', { n: matches.length }) }}
      <button type="button" class="ml-2 min-h-9 text-accent underline" @click="jump(Math.max(0, currentIndex))">{{ i18n.t('toc_clear') }}</button>
    </p>
    <div ref="viewport" class="overflow-y-auto" :class="autoLocate ? 'min-h-0 flex-1 overscroll-contain' : 'max-h-[65dvh]'">
      <button v-if="start" type="button" class="min-h-10 w-full text-sm text-accent" @click="showEarlier">{{ i18n.t(descending ? 'toc_later' : 'toc_earlier') }}</button>
      <div v-if="matches.length" ref="list" class="divide-y divide-border dark:divide-gray-800">
        <slot v-for="chapter in visible" :key="chapter.id" :chapter="chapter" />
      </div>
      <div v-if="hasMore" ref="sentinel" class="py-3 text-center text-xs text-muted dark:text-gray-400">
        {{ i18n.t('book_chapters_more', { n: matches.length - start - visible.length }) }}
      </div>
    </div>
  </div>
</template>
