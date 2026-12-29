<script setup lang="ts">
import { computed, ref, watch } from "vue"

const props = defineProps<{
  src?: string | null
  priority?: boolean
  title?: string
  author?: string | null
}>()

const failed = ref(false)
watch(() => props.src, () => { failed.value = false })

// Give a title the same binding on the shelf, in search and on its detail page.
const binding = computed(() => {
  let value = 0
  for (const char of props.title || "") value = (value * 31 + char.codePointAt(0)!) % 7
  return value
})
</script>

<template>
  <span class="book-jacket relative isolate block overflow-hidden bg-[#e1e7da] dark:bg-[#29382f]" aria-hidden="true">
    <img
      v-if="src && !failed"
      :src="src"
      alt=""
      :loading="priority ? 'eager' : 'lazy'"
      decoding="async"
      class="absolute inset-0 h-full w-full object-cover"
      @error="failed = true"
    />
    <span v-else :data-binding="binding" class="jacket-pattern absolute inset-0 flex flex-col items-center justify-center text-center">
      <span v-if="title" class="jacket-title line-clamp-3 break-words font-serif font-semibold">{{ title }}</span>
      <span v-if="author" class="jacket-author w-full truncate">{{ author }}</span>
    </span>
  </span>
</template>

<style scoped>
.book-jacket { container-type: inline-size; }
.jacket-pattern {
  --paper: #d1e2d6;
  --ink: #204c3d;
  padding: 22% 9% 5% 14%;
  color: var(--ink);
  background:
    linear-gradient(90deg, #0002 0 3%, #fff2 4%, #0001 6%, transparent 7%),
    radial-gradient(ellipse at 20% 10%, #fff4, transparent 75%), var(--paper);
}
.jacket-pattern[data-binding="1"] { --paper: #e6c7ae; --ink: #6b351e; }
.jacket-pattern[data-binding="2"] { --paper: #38576a; --ink: #f0f8fc; }
.jacket-pattern[data-binding="3"] { --paper: #d9d3e7; --ink: #453859; }
.jacket-pattern[data-binding="4"] { --paper: #26564e; --ink: #f0f8ea; }
.jacket-pattern[data-binding="5"] { --paper: #ecdcb6; --ink: #574520; }
.jacket-pattern[data-binding="6"] { --paper: #c3dbe1; --ink: #264956; }
.dark .jacket-pattern { filter: brightness(.8); }

.jacket-title {
  font-size: clamp(10px, 12cqw, 24px);
  line-height: 1.4;
  letter-spacing: .03em;
}

.jacket-author {
  margin-top: 12%;
  font-size: clamp(9px, 7cqw, 14px);
}

.jacket-author::before {
  display: block;
  content: "";
  width: 32%;
  height: 1px;
  margin: 0 auto 12%;
  background: currentColor;
  opacity: .5;
}

@container (max-width: 55px) {
  .jacket-author { display: none; }
  .jacket-title { -webkit-line-clamp: 2; }
}
</style>
