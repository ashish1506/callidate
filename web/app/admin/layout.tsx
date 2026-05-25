// =============================================================================
// Callidate web — /admin layout (Phase 6.1; BIBLE §C.4, ADR-0008).
//
// Server-component auth gate. Every page under /admin/* is wrapped by this
// layout, so verifying the `callidate_admin` cookie here covers /admin
// itself plus every Phase 6.2+ admin route (conversation list, detail
// view, export) without each page having to repeat the check.
//
// The /admin/login route is the one exception — it must render even
// without a cookie (otherwise the redirect target is itself behind the
// gate and we infinite-loop). We branch on the `x-pathname` header that
// proxy.ts stamps on the request; anything under /admin/login renders
// unguarded.
//
// `redirect()` from `next/navigation` returns 307 (per Next 16 docs — the
// /admin/login DoD checks for the Location header, not the status code).
// =============================================================================

import type { ReactNode } from "react";
import { cookies, headers } from "next/headers";
import { redirect } from "next/navigation";

import { ADMIN_COOKIE_NAME, verifyAdminCookieValue } from "@/lib/auth";

// Force dynamic rendering — the gate reads cookies and headers, so caching
// would defeat the purpose. Setting this explicitly stops Next.js from
// trying to static-prerender a child page that happens to declare itself
// cacheable.
export const dynamic = "force-dynamic";

interface AdminLayoutProps {
  children: ReactNode;
}

export default async function AdminLayout({ children }: AdminLayoutProps) {
  const h = await headers();
  const pathname = h.get("x-pathname") ?? "";

  // /admin/login (and any sub-path under it, e.g. a future /admin/login/sso)
  // is the only route that must render unauthenticated — that's where the
  // cookie gets minted in the first place. Skip the guard so we don't loop.
  if (pathname.startsWith("/admin/login")) {
    return <>{children}</>;
  }

  const store = await cookies();
  const cookieValue = store.get(ADMIN_COOKIE_NAME)?.value;
  if (!verifyAdminCookieValue(cookieValue)) {
    // Missing, malformed, tampered, or expired — all collapse to the same
    // redirect. We deliberately do not differentiate so an attacker can't
    // probe which leg failed.
    redirect("/admin/login");
  }

  return <>{children}</>;
}
