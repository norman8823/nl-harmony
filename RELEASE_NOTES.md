# Harmony v0.1.1rc4

Prerelease: final-review feedback can authorize a targeted correction on the same task.

- In Inspect, Request changes opens an editable correction scope. Send to the configured implementer explicitly authorizes that work, followed by the existing validation and independent review.
- Feedback already saved under rc3 appears prefilled; no new task or separate preparation step is needed. Original implementation, review verdict, founder decision and history remain intact.
- After the corrected result passes validation and independent review, Inspect automatically shows Awaiting your approval. Acceptance remains a separate human decision.
- Stale scope or terms require confirmation. Duplicate submissions reuse the existing approval. Paused dispatch stays paused and the visible response explains when authorized work has not started.
- Oversized correction feedback stays visible and cannot be sent until shortened; pasting no longer silently discards its final instructions.

Verified with installed-wheel Chrome upgrade tests from saved rc3 state and stub providers. The pilot's existing task on macOS remains the real-provider acceptance check.

Upgrade using the release wheel and SHA256SUMS. Restart the Companion with the same board project and reload Inspect; retain the existing task and its .workflow state.
