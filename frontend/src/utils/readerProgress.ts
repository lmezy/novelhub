import { api } from "../api/client"

type Location = { user_id: string; book_id: string; chapter_id: string }
type Anchor = { chapter: string; version: string; percent: number; pages?: number }
const writes = new Map<string, Promise<void>>()

function anchorKey(location: Pick<Location, "user_id" | "book_id">) {
  return "novelhub:anchor:" + location.user_id + ":" + location.book_id
}

// The API stores integer percentages. Keep the fractional part on this device
// only while the server still points to the same chapter, version and percent.
export function savedAnchor(location: Location, version: string, position: number) {
  try {
    const anchor: Anchor | null = JSON.parse(localStorage.getItem(anchorKey(location)) || "null")
    if (version && anchor?.chapter === location.chapter_id && anchor.version === version &&
        Number.isFinite(anchor.percent) && Math.round(anchor.percent) === position) return anchor
  } catch { /* Device storage is optional. */ }
  return null
}

export function savedComicPage(location: Location, version: string, position: number) {
  const anchor = savedAnchor(location, version, position)
  if (!anchor?.pages) return null
  return { page: Math.round((anchor.pages - 1) * anchor.percent / 100) + 1, total: anchor.pages }
}

// Wait for a just-closed reader before retrieving its progress. The queue can
// grow while a previous request is in flight, so always check its tail.
export async function waitForProgress(userId: string, bookId?: string) {
  const prefix = anchorKey({ user_id: userId, book_id: bookId || "" })
  while (true) {
    const pending = [...writes].filter(([key]) => bookId ? key === prefix : key.startsWith(prefix))
    if (!pending.length) return
    await Promise.allSettled(pending.map(([, write]) => write))
  }
}

export function storePosition(location: Location, version: string, percent: number, pages?: number) {
  const key = anchorKey(location)
  const token = localStorage.getItem("novelhub_token")
  async function write() {
    if (!token || token !== localStorage.getItem("novelhub_token")) return
    await api.put("/progress", { ...location, position: Math.round(percent) }, {
      keepalive: true, signal: AbortSignal.timeout?.(12000),
    })
    try {
      localStorage.setItem(key, JSON.stringify({ chapter: location.chapter_id, version, percent, pages }))
    } catch { /* Device storage is optional. */ }
  }
  // A slow save from the previous chapter must finish before a newer save.
  const previous = writes.get(key)
  const next = previous ? previous.then(write, write) : write()
  writes.set(key, next)
  return next.finally(() => {
    if (writes.get(key) === next) writes.delete(key)
  })
}
