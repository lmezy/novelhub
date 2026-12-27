<script setup lang="ts">
import { ref, watch } from "vue"

const props = defineProps<{
  src?: string | null
  priority?: boolean
  title?: string
  author?: string | null
}>()

const failed = ref(false)
watch(() => props.src, () => { failed.value = false })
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
    <span v-else class="jacket-pattern absolute inset-0 flex flex-col items-center justify-center text-center text-[#264d42] dark:text-[#d6e8df]">
      <span v-if="title" class="jacket-title line-clamp-3 break-words font-serif font-semibold">{{ title }}</span>
      <span v-if="author" class="jacket-author w-full truncate">{{ author }}</span>
    </span>
  </span>
</template>

<style scoped>
.book-jacket { container-type: inline-size; }
.jacket-pattern {
  padding: 14% 10% 5% 15%;
  background:
    linear-gradient(90deg, rgb(0 0 0 / 12%) 0 7%, transparent 7%),
    radial-gradient(ellipse at 32% 15%, rgb(255 255 255 / 45%), transparent 70%);
}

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
