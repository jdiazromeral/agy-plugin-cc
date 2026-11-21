---
name: agy-result-handling
description: Internal guidance for presenting agy companion output back to the user
user-invocable: false
---

# Antigravity (agy) Result Handling

When the companion returns `agy` output:
- Preserve the companion's verdict, summary, findings, and next steps structure.
- For review output (`/agy:review` and `/agy:adversarial-review`), present findings first and keep them ordered by priority ([P0] to [P3]).
- Use the file paths and line numbers exactly as `agy` reports them.
- Preserve evidence boundaries. If `agy` marked something as an inference, uncertainty, or follow-up question, keep that distinction.
- If there are no findings, say that explicitly and keep the residual-risk note brief.
- For `/agy:delegate`, do not turn a failed or incomplete `agy` run into a Claude-side implementation attempt. Report the failure and stop.
- For `/agy:delegate`, if `agy` was never successfully invoked or the agent silently fell back, do not generate a substitute answer. Report the error and stop.
- CRITICAL: After presenting review findings, STOP. Do not make any code changes. Do not fix any issues. You MUST explicitly ask the user which issues, if any, they want fixed before touching a single file. Auto-applying fixes from a review is strictly forbidden, even if the fix is obvious.
- If the companion reports malformed output or a failed `agy` run, include the most actionable stderr lines and stop there instead of guessing.
- If the companion reports that setup or authentication is required, direct the user to `/agy:setup` and do not improvise alternate auth flows.

## Advice from `/agy:advise`

`/agy:advise` returns a second opinion on a plan, not a review and not an instruction. The review rules above (findings first, stop and ask before touching a file) do not apply to it; these do:
- Present agy's answer to the user as agy wrote it, with its AGREE / AGREE WITH CHANGES / DISAGREE verdict first. Do not rewrite it into your own words.
- Treat it as a second opinion to weigh. You may agree or disagree with it. If you disagree, say so and say why; do not silently drop the objection and do not silently adopt it.
- State plainly whether the advice changed the plan, and what changed. If it did not, say that too.
- Keep agy's inferences and its "what would change my mind" line visible. If that line names a measurement you can cheaply take, offer to take it.
- If the run failed, fell back to the default agent, or could not confirm the advisor agent bound, report the error and stop. Never write a substitute opinion and present it as agy's.
- agy saw only the brief you sent, not this conversation or the repository. Say so when the advice rests on something the brief left out.
