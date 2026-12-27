<script setup lang="ts">
import { onMounted, onUnmounted, ref } from "vue"
import { useRouter } from "vue-router"
import { useAuthStore } from "./stores/auth"
import { useI18nStore } from "./stores/i18n"

const auth = useAuthStore()
const i18n = useI18nStore()
const router = useRouter()
const notice = ref("")

const onUnauthorized = () => {
  auth.logout()
  notice.value = i18n.t('auth_required')
  const current = router.currentRoute.value
  if (current.name && current.name !== "login") {
    void router.replace({ name: "login", query: { redirect: current.fullPath } })
  }
}

const onAuthenticated = () => {
  notice.value = ""
}

const reconnecting = ref(false)
async function retrySession() {
  reconnecting.value = true
  try { await auth.fetchMe() }
  finally { reconnecting.value = false }
}

onMounted(() => {
  window.addEventListener("novelhub:unauthorized", onUnauthorized)
  window.addEventListener("novelhub:authenticated", onAuthenticated)
})

onUnmounted(() => {
  window.removeEventListener("novelhub:unauthorized", onUnauthorized)
  window.removeEventListener("novelhub:authenticated", onAuthenticated)
})
</script>

<template>
  <p
    v-if="notice"
    class="fixed top-4 left-1/2 -translate-x-1/2 z-[100] px-4 py-2 rounded-lg bg-red-600 text-white text-sm shadow-lg"
  >{{ notice }}</p>
  <main v-if="auth.connectionFailed" class="flex min-h-screen flex-col items-center justify-center gap-5 p-6 text-center">
    <p role="alert">{{ i18n.t('auth_check_failed') }}</p>
    <button :disabled="reconnecting" @click="retrySession" class="min-h-11 rounded-xl bg-accent px-6 text-white">
      {{ i18n.t(reconnecting ? 'auth_retrying' : 'try_again') }}
    </button>
  </main>
  <router-view v-else v-slot="{ Component, route }">
    <KeepAlive :key="JSON.stringify([auth.user?.id, auth.user?.role, auth.user?.r18_enabled, auth.user?.non_r18_enabled])" :max="4">
      <component v-if="route.name === 'discover' && auth.user" :is="Component" :key="route.fullPath" />
    </KeepAlive>
    <component v-if="route.name !== 'discover'" :is="Component" />
  </router-view>
</template>
