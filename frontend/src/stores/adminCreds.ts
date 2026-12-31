import { defineStore } from "pinia"
import { ref } from "vue"
import { api } from "../api/client"
import { useI18nStore } from "./i18n"
import { useAdminCookiesStore } from "./adminCookies"

interface Credential {
  id: string
  source: string
  username: string
}

export const useAdminCredsStore = defineStore("adminCreds", () => {
  const i18n = useI18nStore()
  const creds = ref<Credential[]>([])
  const credForm = ref({ source: "", username: "", password: "" })
  const credError = ref("")
  const credLoggingIn = ref<Record<string, boolean>>({})
  const credLoginResult = ref<Record<string, string>>({})
  const credLoginError = ref<Record<string, string>>({})

  function sourceCreds(sourceId: string) {
    return creds.value.filter((c) => c.source === sourceId)
  }

  async function loadCreds() {
    creds.value = await api.get<Credential[]>("/credentials")
  }

  async function createCred() {
    credError.value = ""
    try {
      await api.post("/credentials", credForm.value)
      credForm.value = { source: "", username: "", password: "" }
      await loadCreds()
    } catch (e) {
      credError.value = e instanceof Error ? e.message : i18n.t('admin_failed')
    }
  }

  async function deleteCred(id: string) {
    await api.delete("/credentials/" + id)
    await loadCreds()
  }

  async function loginSaved(id: string) {
    const store = useAdminCookiesStore()
    const source = creds.value.find(c => c.id === id)?.source
    credLoginResult.value[id] = i18n.t("admin_cookie_saved")
    credLoginError.value[id] = ""
    try {
      await store.loadCookies()
      if (source && store.cookieForm.source === source) {
        store.cookieForm.expired_at = store.toDateTimeLocal(store.sourceCookies(source)[0]?.expired_at)
        store.cookieTestError = ""
        store.cookieTestResult = null
      }
    } catch {
      credLoginResult.value[id] = ""
      credLoginError.value[id] = i18n.t("login_reload_failed")
    }
  }

  async function autoLogin(id: string) {
    if (credLoggingIn.value[id]) return
    credLoggingIn.value[id] = true
    credLoginResult.value[id] = ""
    credLoginError.value[id] = ""
    try {
      await api.post("/credentials/" + id + "/auto-login")
      await loginSaved(id)
    } catch (e) {
      credLoginError.value[id] = e instanceof Error ? e.message : i18n.t('admin_login_failed')
    } finally {
      credLoggingIn.value[id] = false
    }
  }

  return {
    creds, credForm, credError, credLoggingIn, credLoginResult, credLoginError,
    sourceCreds, loadCreds, createCred, deleteCred, autoLogin, loginSaved,
  }
})
