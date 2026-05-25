// =============================================================================
// Callidate web — landing page (BIBLE §A / Phase 5.4).
//
// Renders the scenario picker centered with a brief description. The
// picker handles its own data fetch and submission; this page only owns
// layout + the marketing-copy preamble.
// =============================================================================

import { ScenarioPicker } from "@/components/ScenarioPicker";

export default function HomePage() {
  return (
    <main className="flex flex-1 flex-col items-center justify-center gap-8 p-6">
      <header className="flex max-w-md flex-col items-center gap-2 text-center">
        <h1 className="text-3xl font-semibold tracking-tight">Callidate</h1>
        <p className="text-muted-foreground text-sm">
          Pick a scenario and start a five-minute Hinglish HR conversation.
          Audio and feedback are captured for evaluation.
        </p>
      </header>
      <ScenarioPicker />
    </main>
  );
}
