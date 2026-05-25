// =============================================================================
// Callidate web — /admin/login (Phase 6.1; BIBLE §C.4, ADR-0008).
//
// Password-only login form for the HMAC shim. Server-side validation is the
// load-bearing check (`/api/v1/admin/login`); the form itself only collects
// the password and routes to `/admin` on success.
//
// The component is a Client Component because it owns input + submission
// state. The /admin/layout.tsx gate skips this path (see the `x-pathname`
// check there) so an unauthenticated visitor lands here without a redirect
// loop.
// =============================================================================

import { AdminLoginForm } from "@/components/admin/LoginForm";

export const dynamic = "force-dynamic";

export default function AdminLoginPage() {
  return (
    <main className="flex flex-1 flex-col items-center justify-center gap-8 p-6">
      <header className="flex max-w-md flex-col items-center gap-2 text-center">
        <h1 className="text-3xl font-semibold tracking-tight">Admin sign in</h1>
        <p className="text-muted-foreground text-sm">
          Enter the shared admin password to access conversation review and
          export.
        </p>
      </header>
      <AdminLoginForm />
    </main>
  );
}
