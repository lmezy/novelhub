import type { Source } from "../stores/adminSources"

export function sourceHost(url?: string | null) {
  if (!url) return ""
  try { return new URL(url).hostname } catch { return "" }
}

// Search only public labels. URL parameters and rule JSON can hold credentials.
export function filterSources<T extends Pick<Source, "id" | "name" | "url">>(sources: T[], query: string) {
  const words = query.normalize("NFKC").trim().toLowerCase().split(/\s+/)
  if (!words[0]) return sources
  return sources.filter(source => {
    const labels = [source.name, source.id, sourceHost(source.url)].join(" ").normalize("NFKC").toLowerCase()
    return words.every(word => labels.includes(word))
  })
}
