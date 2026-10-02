# AI provider and budget contract

Analysis uses the Chat Completions vision endpoint configured by `AI_BASE_URL`,
`AI_API_KEY`, and `AI_MODEL`. The model identifier stays configurable. OpenAI's
official model documentation currently lists `gpt-6-luna` as supporting vision
input and Chat Completions, at $0.10 per million standard input text tokens and
$0.50 per million output tokens. Image inputs have separate tokenization and
cost rules. See the [model documentation](https://developers.openai.com/api/docs/models/gpt-6-luna),
[pricing](https://developers.openai.com/api/docs/pricing), and
[vision guide](https://developers.openai.com/api/docs/guides/images-vision).

The application does not infer image-token costs. Configure `AI_MAX_REQUEST_COST_USD`
as a conservative upper-bound reservation for one HTTP attempt. Every attempt,
including retries, consumes one request reservation; a timeout, cancellation,
refusal, malformed result, or provider error never releases it. Daily and monthly
reservations are atomic and share the SQLite AI usage ledger at
`AI_BUDGET_DB_PATH` (`data/ai-budget.db` by default). Production and sandbox must
use that same path when the ceiling is intended to apply across both. This file
contains only a namespace marker, request reservations, token counts, and an
unknown-usage flag; artwork metadata, prompts, images, and responses stay in the
application cache. Existing unmarked databases are refused, including the
publication database, rather than adopted or migrated. Monthly budget
defaults to $0, which disables paid analysis until explicitly configured. The
$1 monthly target is operational guidance; configured monthly reservations cannot
exceed the $3 hard ceiling.

`AI_INPUT_COST_PER_MILLION_USD` and `AI_OUTPUT_COST_PER_MILLION_USD` optionally
provide rates for estimating observed text-token usage. Such estimates exclude
image charges and do not reduce reservations. Leave either rate unset when the
configured endpoint's current rates are unknown.

Retries are bounded and only apply to rate limits, server errors, and caller-level
timeouts. `Retry-After` is honored up to five seconds; otherwise a short delay is
used. Each retry re-enters the shared budget reservation boundary. Refusals and
malformed output fail closed. Available provider token usage is recorded even
when the response is refused or invalid; unknown usage remains marked unknown.
Strict JSON-schema constraints unsupported by the remote structured-output
contract are omitted from the request schema, while the full Pydantic validation
still runs locally.

Configuration and pricing can change. Re-check the official model and pricing
pages before enabling a model or setting a cost reserve. The configured endpoint
must support HTTPS, vision input, and Chat Completions strict JSON schema.
