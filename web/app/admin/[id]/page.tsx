// =============================================================================
// Callidate web — /admin/[id] (Phase 6.3; BIBLE §D, §C.6, ADR-0010).
//
// Server-rendered detail page for a single conversation. The /admin layout
// (Phase 6.1) gates access via the HMAC cookie; this page reads the
// cookie subject directly to stamp the ``audit_log`` row.
//
// Why server-side render. The whole point of Phase 6 is curation — admins
// load this page, listen to audio, read transcripts, and rate/correct
// turns. Server-rendering means:
//
//   * One ``view_conversation`` audit row per *real* page load (the
//     helper writes it on success only).
//   * The HTML the admin sees is fully formed at the network boundary —
//     no client-side data fetch + skeleton flash for the bulk of the
//     content. The interactive bits (FeedbackWidget, include toggles)
//     hydrate on top.
//
// Errors land as an inline banner rather than a thrown server-component
// error — a bad id is plausibly a stale URL, not a runtime fault.
// =============================================================================

import Link from "next/link";
import { cookies, headers } from "next/headers";

import { Button } from "@/components/ui/button";
import { ConversationDetailView } from "@/components/admin/ConversationDetailView";
import {
  ADMIN_COOKIE_NAME,
  verifyAdminCookieValue,
} from "@/lib/auth";
import {
  ConversationNotFoundError,
  loadConversationDetail,
  UUID_REGEX,
  type ConversationDetail,
} from "@/lib/admin-conversation-detail";

export const dynamic = "force-dynamic";

interface AdminConversationDetailPageProps {
  params: Promise<{ id: string }>;
}

function PageError({ message }: { message: string }) {
  return (
    <main className="flex flex-1 flex-col gap-4 p-6">
      <header className="flex items-baseline justify-between gap-3">
        <h1 className="text-2xl font-semibold tracking-tight">
          Conversation detail
        </h1>
        <Button variant="ghost" nativeButton={false} render={<Link href="/admin" />}>
          Back to list
        </Button>
      </header>
      <div
        role="alert"
        className="rounded-lg border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive"
      >
        {message}
      </div>
    </main>
  );
}

export default async function AdminConversationDetailPage(
  props: AdminConversationDetailPageProps,
) {
  const { id } = await props.params;
  const h = await headers();
  const requestId = h.get("x-request-id");

  if (!UUID_REGEX.test(id)) {
    return <PageError message="Conversation id is not a UUID." />;
  }

  // The layout already gated, but we need the cookie subject to stamp the
  // audit row. Reading the cookie store again is cheap (Next caches it
  // per request).
  const cookieStore = await cookies();
  const verified = verifyAdminCookieValue(
    cookieStore.get(ADMIN_COOKIE_NAME)?.value,
  );
  if (!verified) {
    return (
      <PageError message="Session expired. Please sign in again." />
    );
  }

  let detail: ConversationDetail;
  try {
    detail = await loadConversationDetail({
      conversationId: id,
      actor: verified.sub,
      requestId,
    });
  } catch (err) {
    if (err instanceof ConversationNotFoundError) {
      return (
        <PageError
          message={`Conversation ${id} not found — it may have been deleted.`}
        />
      );
    }
    return (
      <PageError message="Could not load this conversation. Please retry." />
    );
  }

  return <ConversationDetailView detail={detail} />;
}
