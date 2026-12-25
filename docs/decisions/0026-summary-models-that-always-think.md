# 0026 — Summary models that always think

- Status: Proposed
- Date: 2026-12-22

## Context
The worker's structured calls (summaries and carry-forward notes, ARCHITECTURE.md D10, ADR 0013
decision 4) sent `thinking: {"type": "disabled"}` to every model. Opus and Sonnet 5.5 and 5.6, and
every Fable and Mythos model, answer that with a 400 at every effort level. The worker gives up on
an exchange after a 400, so with one of them as `LIBER_SUMMARY_MODEL` no summary was ever written.

Checked against the API docs on 2026-12-22:
- [Thinking types by model](https://platform.claude.com/docs/en/build-with-claude/thinking/reference/configuration):
  which models accept `disabled`. Leaving the field out is accepted by every model, and `max_tokens`
  covers thinking and text together.
- [Effort](https://platform.claude.com/docs/en/build-with-claude/effort): for code that ran with
  thinking off, leave the field out on these models; low effort keeps thinking short.
- [Structured outputs](https://platform.claude.com/docs/en/build-with-claude/structured-outputs): on
  models later than 5.5 the output might never match the schema (`schema_enforcement_failed`).

## Options considered
1. **Leave `thinking` out for every model.** Simplest, but Haiku 5.5 (the default), Opus 5 and
   Sonnet 5 think when it's left out, so today's summaries would change and cost more.
2. **List the models that reject `disabled`.** The next model that rejects it breaks the same way.
3. **List the models that accept it; leave the field out for the rest (chosen).** A model missing
   from the list works, at worst with some thinking it could have skipped.
4. **Ask the Models API (`capabilities.thinking.types`).** Always current, but one more call and
   failure mode for a list this short.

## Decision
- `worker/client.THINKING_CAN_BE_OFF` lists whole model ids (a snapshot date is ignored), because
  `claude-opus-5` accepts `disabled` and `claude-opus-5-5` doesn't. Those requests are unchanged.
- Any other model gets no `thinking` field, the same low effort, and 4,000 more `max_tokens`.
- A reply that stops with `schema_enforcement_failed` is rejected. It's asked for once more
  ([ADR 0028](0028-ask-again-after-an-unusable-summary.md), proposed).
- `PROMPT_VERSION` stays: the prompts and the reply's limits are the same, and raising it would
  discard every summary already written.

## Consequences
- These models may think before a summary, and that is billed as output.
- 4,000 is a guess: enough for a little thinking at low effort, and small enough to usually finish
  within the worker's 60-second timeout. Revisit after a live run.
- A call that still times out is treated as "model unavailable": retried, then left for the session's
  next request. An exchange that always times out would be sent again each time, possibly billed
  each time, and would hold up the exchanges after it. The retry policy is unchanged until a live
  run shows whether this happens.
- Sonnet 5.5's `between_tools` (no up-front thinking) isn't used: it would be a special case for one
  model.
