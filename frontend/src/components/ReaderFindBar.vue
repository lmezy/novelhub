<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref, watch } from "vue"
import { useI18nStore } from "../stores/i18n"
import type { TextConverter } from "../utils/readerAppearance"

const props = defineProps<{
  body: HTMLElement | null
  rendered: string
  convert: TextConverter
  initial: string
  mobile: boolean
  partial: boolean
  loading: boolean
  failed: boolean
}>()
const emit = defineEmits<{
  locate: [range: Range]
  read: [range: Range]
  cancel: []
  more: []
}>()
const i18n = useI18nStore()
const field = ref<HTMLInputElement | null>(null)
const query = ref(props.initial)
const count = ref(0)
const index = ref(0)
const pending = ref(false)
let timer: ReturnType<typeof setTimeout>

// Index the rendered text only, after escaping, image extraction and script
// conversion. A frequent character can occur tens of thousands of times.
// Keep offsets, and add just one mark without rewriting the chapter HTML.
type Line = { node: Text; start: number; offsets: number[] }
let lines: Line[] = []
let needle = ""
let removeMark: (() => void) | undefined

function selectedRange() {
  removeMark?.()
  removeMark = undefined
  const line = lines.find(row => row.start + row.offsets.length > index.value)
  if (!line || !line.node.isConnected) return
  const at = line.offsets[index.value - line.start]
  const range = new Range()
  range.setStart(line.node, at)
  range.setEnd(line.node, at + needle.length)
  return range
}

function locate() {
  const range = selectedRange()
  if (!range) return
  const node = range.startContainer as Text
  const original = node.data
  const mark = document.createElement("mark")
  mark.className = "reader-match"
  range.surroundContents(mark)
  const tail = mark.nextSibling
  removeMark = () => {
    node.data = original
    mark.remove()
    tail?.remove()
  }
  range.selectNodeContents(mark)
  emit("locate", range)
}

function scan() {
  clearTimeout(timer)
  pending.value = false
  removeMark?.()
  removeMark = undefined
  const text = props.convert(query.value.trim())
  if (text !== needle) index.value = 0
  needle = text
  lines = []
  count.value = 0
  if (!props.body || !needle) return
  const walker = document.createTreeWalker(props.body, NodeFilter.SHOW_TEXT)
  const literal = new RegExp(needle.replace(/[.*+?^$()|[\]{}\\]/g, "\\$&"), "giu")
  let node: Text | null
  while ((node = walker.nextNode() as Text | null)) {
    const offsets: number[] = []
    let match: RegExpExecArray | null
    while ((match = literal.exec(node.data))) offsets.push(match.index)
    if (!offsets.length) continue
    lines.push({ node, offsets, start: count.value })
    count.value += offsets.length
  }
  if (index.value >= count.value) index.value = 0
  locate()
}

function step(delta: number) {
  if (pending.value) return scan()
  if (!count.value) return
  index.value = (index.value + delta + count.value) % count.value
  locate()
}

function onEnter(event: KeyboardEvent) {
  if (event.isComposing) return
  event.preventDefault()
  step(event.shiftKey ? -1 : 1)
  if (props.mobile) field.value?.blur()
}

function readHere() {
  const range = selectedRange()
  if (range) emit("read", range)
}

function focus() {
  field.value?.focus({ preventScroll: true })
  field.value?.select()
}

defineExpose({ focus, locate })
watch(query, () => {
  pending.value = true
  clearTimeout(timer)
  timer = setTimeout(scan, 140)
})
watch([() => props.body, () => props.rendered, () => props.convert], scan, { flush: "post" })
onMounted(() => {
  scan()
  if (!props.initial) focus()
})
onBeforeUnmount(() => {
  clearTimeout(timer)
  removeMark?.()
})
</script>

<template>
  <section role="search" :aria-label="i18n.t('reader_find')" class="reader-find fixed inset-x-0 top-0 z-50 border-b border-border bg-surface text-ink dark:border-gray-700 dark:bg-gray-900 dark:text-gray-100" :class="{ compact: mobile }">
    <div class="find-inner mx-auto max-w-4xl">
      <div class="flex min-w-0 flex-1 items-center gap-1">
        <label class="flex h-10 min-w-0 flex-1 items-center rounded-lg border border-border bg-paper px-2.5 focus-within:border-accent dark:border-gray-600 dark:bg-gray-800">
          <input ref="field" v-model="query" type="search" autocomplete="off" enterkeyhint="search"
            :placeholder="i18n.t('reader_find')" :aria-label="i18n.t('reader_find')" @keydown.enter="onEnter"
            class="min-w-0 flex-1 bg-transparent text-base outline-none" />
          <span role="status" class="ml-1 shrink-0 text-xs tabular-nums text-muted dark:text-gray-300">
            <template v-if="pending">…</template>
            <template v-else-if="count">{{ index + 1 }} / {{ count }}{{ partial ? '+' : '' }}</template>
            <template v-else-if="query.trim()">{{ i18n.t(partial ? 'reader_find_partial' : 'reader_find_none') }}</template>
          </span>
        </label>
        <button v-for="dir in [-1, 1]" :key="dir" type="button" @click="step(dir)" :disabled="pending || count < 2"
          :aria-label="i18n.t(dir < 0 ? 'reader_find_prev' : 'reader_find_next')"
          :title="i18n.t(dir < 0 ? 'reader_find_prev' : 'reader_find_next')"
          class="grid size-10 shrink-0 place-items-center rounded-lg text-accent hover:bg-accent/10 disabled:opacity-40">
          <svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <path :d="dir < 0 ? 'm5 15 7-7 7 7' : 'm5 9 7 7 7-7'" />
          </svg>
        </button>
      </div>
      <div class="flex shrink-0 items-center justify-between gap-2 text-sm">
        <button type="button" class="h-10 font-medium text-accent" @click="emit('cancel')">← {{ i18n.t(initial ? 'reader_find_results' : 'reader_find_return') }}</button>
        <button v-if="partial" type="button" class="h-10 text-xs text-accent underline" :disabled="loading" @click="emit('more')">
          {{ i18n.t(failed ? 'try_again' : loading ? 'reader_chunk_loading' : 'reader_find_more') }}
        </button>
        <span v-else class="find-hint text-xs text-muted dark:text-gray-400">{{ i18n.t('reader_find_preview') }}</span>
        <button type="button" class="h-10 rounded-lg bg-accent px-3 font-medium text-white disabled:opacity-50" :disabled="!count || pending" @click="readHere">{{ i18n.t('reader_find_read') }}</button>
      </div>
    </div>
  </section>
</template>

<style scoped>
.find-inner { display: flex; align-items: center; gap: 1.25rem; padding: 0.25rem 1rem; }
.compact .find-inner {
  display: grid;
  gap: 0.25rem;
  padding: calc(0.375rem + env(safe-area-inset-top)) 0.75rem 0.375rem;
}
@media (max-width: 359px), (min-width: 701px) and (max-width: 820px) {
  .find-hint { display: none; }
}
</style>
