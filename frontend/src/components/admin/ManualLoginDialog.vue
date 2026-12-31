<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref } from "vue"
import { api } from "../../api/client"
import { useI18nStore } from "../../stores/i18n"

interface Snapshot {
  screenshot: string
  origin: string
}

const props = defineProps<{ credentialId: string; sourceName: string }>()
const emit = defineEmits<{ close: []; saved: [] }>()
const i18n = useI18nStore()
const dialog = ref<HTMLDialogElement>()
const screen = ref<Snapshot>()
const input = ref("")
const error = ref("")
const busy = ref("start")
const enlarged = ref(false)
let session = ""
let disposed = false

function release() {
  if (!session) return
  const path = session + "/cancel"
  session = ""
  void api.post(path).catch(() => { /* The server also expires idle sessions. */ })
}

onMounted(async () => {
  dialog.value?.showModal()
  try {
    const data = await api.post<Snapshot & { session_id: string; error?: string }>(
      `/credentials/${props.credentialId}/manual-login/start`,
    )
    session = "/manual-login/" + data.session_id
    if (disposed) return release()
    screen.value = data
    error.value = data.error || ""
  } catch (e) {
    error.value = e instanceof Error ? e.message : i18n.t("admin_login_failed")
  } finally {
    busy.value = ""
  }
})

onBeforeUnmount(() => {
  disposed = true
  release()
  dialog.value?.close()
})

function close() {
  if (busy.value !== "finish") emit("close")
}

async function act(action: string, data?: unknown) {
  if (!session || busy.value) return
  busy.value = action
  error.value = ""
  try {
    const path = session + "/" + action
    if (action === "finish") {
      await api.post(path)
      session = ""
      emit("saved")
    } else {
      screen.value = action === "screenshot" ? await api.get<Snapshot>(path) : await api.post<Snapshot>(path, data)
      if (action === "type") input.value = ""
    }
  } catch (e) {
    error.value = e instanceof Error ? e.message : i18n.t("admin_failed")
  } finally {
    busy.value = ""
  }
}

function clickPage(e: MouseEvent) {
  const img = e.currentTarget as HTMLImageElement
  if (!img.naturalWidth || busy.value) return
  const rect = img.getBoundingClientRect()
  const x = Math.floor((e.clientX - rect.left) * img.naturalWidth / rect.width)
  const y = Math.floor((e.clientY - rect.top) * img.naturalHeight / rect.height)
  void act("click", { x, y })
}
</script>

<template>
  <Teleport to="body">
    <dialog ref="dialog" aria-labelledby="manual-title" @cancel.prevent="close"
      class="m-auto w-[96vw] max-w-5xl max-h-[94dvh] rounded-2xl bg-surface p-0 text-ink shadow-xl backdrop:bg-black/50 dark:bg-gray-900 dark:text-gray-100">
      <div class="space-y-3 p-3 sm:p-5">
        <header class="flex items-center justify-between gap-3">
          <div class="min-w-0">
            <h2 id="manual-title" class="truncate font-semibold">{{ i18n.t("admin_manual_login") }} · {{ sourceName }}</h2>
            <div v-if="screen?.origin" class="break-all text-sm text-accent">{{ screen.origin }}</div>
          </div>
          <button type="button" autofocus :disabled="busy === 'finish'" @click="close">{{ i18n.t("admin_cancel") }}</button>
        </header>
        <p v-if="busy === 'start'" role="status" class="py-6 text-center text-sm">{{ i18n.t("login_opening") }}</p>
        <p v-if="error" role="alert" class="break-words text-sm text-red-600 dark:text-red-300">{{ error }}</p>
        <fieldset v-if="screen" :disabled="!!busy" :aria-busy="!!busy" class="min-w-0 space-y-2">
          <p class="text-xs leading-relaxed text-muted dark:text-gray-400">{{ i18n.t("login_browser_hint") }}</p>
          <div class="max-h-[50dvh] overflow-auto rounded-lg border border-border bg-paper dark:border-gray-700">
            <img :src="screen.screenshot" :alt="i18n.t('login_screenshot')" draggable="false" @click="clickPage"
              class="mx-auto block cursor-pointer select-none" :class="[enlarged ? 'max-w-none' : 'max-w-full max-h-[49dvh]', busy && 'pointer-events-none opacity-70']" />
          </div>
          <div class="flex flex-wrap gap-1.5">
            <button @click="act('screenshot')">{{ i18n.t("admin_refresh") }}</button>
            <button @click="enlarged = !enlarged">{{ i18n.t(enlarged ? "login_fit" : "login_zoom") }}</button>
            <button @click="act('scroll', { delta_y: -500 })">{{ i18n.t("login_up") }}</button>
            <button @click="act('scroll', { delta_y: 500 })">{{ i18n.t("login_down") }}</button>
          </div>
          <form class="flex gap-2" @submit.prevent="input && act('type', { text: input })">
            <input v-model="input" type="password" autocomplete="new-password" :aria-label="i18n.t('login_input')" :placeholder="i18n.t('login_input')"
              class="min-h-10 min-w-0 flex-1 rounded-lg border border-border bg-paper px-3 text-base dark:border-gray-700 dark:bg-gray-800" />
            <button type="submit" :disabled="!input">{{ i18n.t("login_send") }}</button>
          </form>
          <div class="flex flex-wrap items-center gap-1.5">
            <button v-for="key in ['Tab', 'Backspace', 'Enter']" :key="key" @click="act('key', { key })">{{ key === "Backspace" ? i18n.t("login_erase") : key }}</button>
            <button class="primary ml-auto" @click="act('finish')">{{ i18n.t(busy === "finish" ? "admin_saving" : "login_save") }}</button>
          </div>
        </fieldset>
      </div>
    </dialog>
  </Teleport>
</template>

<style scoped>
button {
  @apply min-h-10 shrink-0 rounded-lg border border-border px-2.5 text-sm font-medium hover:bg-accent/10 disabled:opacity-50 dark:border-gray-700;
}
button.primary {
  @apply border-accent bg-accent text-white hover:opacity-90;
}
</style>
