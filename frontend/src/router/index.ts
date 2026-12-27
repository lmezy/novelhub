import { createRouter, createWebHistory } from "vue-router"
import { useAuthStore } from "../stores/auth"

const router = createRouter({
  history: createWebHistory(),
  routes: [
    {
      path: "/",
      name: "home",
      component: () => import("../pages/HomePage.vue"),
    },
    {
      path: "/books",
      name: "books",
      component: () => import("../pages/BooksPage.vue"),
    },
    {
      path: "/discover",
      name: "discover",
      props: route => ({ bookId: typeof route.query.book_id === "string" ? route.query.book_id.trim() : "" }),
      component: () => import("../pages/DiscoverPage.vue"),
    },
    {
      path: "/novels",
      name: "novels",
      component: () => import("../pages/BooksPage.vue"),
      props: { kind: "novel" },
    },
    {
      path: "/comics",
      name: "comics",
      component: () => import("../pages/BooksPage.vue"),
      props: { kind: "comic" },
    },
    {
      path: "/books/:id",
      name: "book-detail",
      component: () => import("../pages/BookDetailPage.vue"),
    },
    {
      path: "/books/:bookId/chapters/:chapterId",
      name: "reader",
      component: () => import("../pages/ReaderPage.vue"),
    },
    {
      path: "/search",
      redirect: (to) => ({ path: "/books", query: to.query }),
    },
    {
      path: "/sync",
      name: "sync",
      component: () => import("../pages/SyncPage.vue"),
    },
    {
      path: "/login",
      name: "login",
      component: () => import("../pages/LoginPage.vue"),
    },
    {
      path: "/admin",
      redirect: "/settings",
    },
    {
      path: "/settings",
      name: "settings",
      component: () => import("../pages/AdminPage.vue"),
      meta: { requiresAuth: true },
    },
  ],
})

router.beforeEach(async (to, _from, next) => {
  const auth = useAuthStore()
  const token = localStorage.getItem("novelhub_token")
  if (to.name === "login" && token) {
    next({ name: "home" })
  } else if (to.name !== "login" && !token) {
    next({ name: "login", query: { redirect: to.fullPath } })
  } else {
    if (to.name !== "login" && token && !auth.user) {
      const ok = await auth.fetchMe()
      if (!ok && !auth.connectionFailed) {
        next({ name: "login", query: { redirect: to.fullPath } })
        return
      }
    }
    next()
  }
})

export default router
