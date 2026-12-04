# Firstline's own agent loop: design

> **Design history.** This is the design spec this part of Firstline was built from, kept as a record. The code and the README are the source of truth.

Date: 3 Dec 2026. Status: approved by the owner, 3 Dec 2026. v0.5, second project, after the fix lane.

## Intent

Investigate, fix-spec drafting and fix building are agent runs: a model reads code through
tools, calls Firstline's own tools, and ends with a structured answer. Today every agent run
goes through the Claude Agent SDK, which runs Claude Code as a subprocess. That ties the agent
lanes to Claude and to one CLI build, needs host checks for Claude Code's managed settings, and
makes the most fragile part of Firstline (rewriting the CLI's tool output exactly) the part
every agent run depends on.

Decision D4 (revised 3 Dec 2026) keeps the SDK as an option and adds Firstline's own loop,
`local`, as the default. The local loop runs on any of the three providers of decision D5
(Claude, OpenAI or an OpenAI-compatible server, Gemini), and Firstline owns every step of it:
which tools exist, how their arguments are checked, what reaches the model, what is spent,
and when the run stops.

Success: an operator on any of the three providers turns on investigate and the fix lane
with no Anthropic key and no Claude Code CLI; the same tickets give findings, specs and
builds of the same shape under either backend; and nothing in the safety model gets weaker.

## Goals

- Tool calling on the provider interface, for all three providers, behind one neutral method.
- A provider-neutral agent loop (`LocalAgent`) that implements investigate, spec drafting and
  fix building.
- One `CodeAgent` interface for all three methods. `code_agent.backend` picks `local`
  (default) or `claude_sdk` for every agent stage.
- The same guards around both backends: tool allowlists per profile, path confinement,
  redaction of every tool result before the model sees it, the output scrub after, the spend
  reservation and settlement, the lease and kill-switch checkpoint, and turn, tool-call,
  wall-clock and budget caps.
- The same released prompts, requests and results for both backends, so the jobs do not
  depend on which one ran.
- `firstline doctor` checks for the local backend: a free offline self-test, a free model
  lookup, and an opt-in paid probe (`--live`).
- Deterministic replay of investigate and the fix lane on the local backend in CI, with a
  scripted provider and no network.

## Non-goals (v0.5)

- OpenHands or any other external coding agent (D4 names it for later).
- A per-lane backend override (owner, 3 Dec 2026).
- Context compaction, sub-agents, streaming, or running two tool calls at once.
- New prompt versions or per-provider prompts.
- Third-party (entry-point) providers on the local backend.
- A shell tool, or any tool beyond the ones the SDK backend has today.
- Windows hosts. Admin UI changes. MCP client or server mode.

## Anti-goals (a failure even if it "works")

- Any tool result reaches a model without passing the guard's cap and redaction, on any
  backend or provider.
- A tool runs that the run's profile does not allow, or reads or writes a path outside the
  run's root.
- A run spends past its cap, or makes a model call after its checkpoint said stop.
- A vendor SDK is imported outside `llm/providers/`.
- The jobs behave differently by backend in anything but answer quality: what they store,
  charge, propose or refuse.
- The SDK backend regresses: every existing adapter test and the canary stay green.
- A vendor keeps request data that Firstline could have asked it not to keep.

## Decided by the owner (3 Dec 2026)

1. **Both backends behind one interface** (D4): `local` (default) and `claude_sdk`, picked
   by `code_agent.backend`. Firstline owns the tool allowlists and every guard around either.
2. **Three providers** (D5): Claude, OpenAI (with `base_url` for compatible servers) and
   Gemini; vendor SDKs only under `llm/providers/`.
3. **The approach below**: one neutral tool-calling method on the provider interface, and one
   loop that is the same for every provider.
4. **One backend for all agent stages.** No per-lane override in v0.5; each lane keeps its
   own `model`.
5. **`firstline doctor --live`**: an opt-in check that makes one small paid tool call per
   lane model. Without the flag, doctor never spends money.
6. **`store: false` on every OpenAI call**, triage and assist included, not just the loop.
7. The owner also accepted every call listed under "My calls".
8. **Byte dumps held back from test output** (PLAN.md F13, added when the build started).
   Tests the agent writes can read the binary files that only test runs see and print them
   into output the model reads. Firstline holds back dump-shaped runs before the output
   goes anywhere, for both backends. See "Byte dumps in test output".

## Approaches considered

| | Approach | Trade-off |
|---|---|---|
| **A (chosen)** | **One loop over a neutral `converse` method.** Each provider adapter gains one method that sends a conversation with tool definitions and returns the model's turn (text, tool calls, usage, opaque provider state). The loop in `agents/local/` is the same for every provider and calls the existing `ToolGuard` before and after every tool | Firstline writes and tests the loop and three adapters; in return every guard runs in Firstline's own code, in a fixed order, for every provider |
| B | An agent framework or a multi-provider shim (LiteLLM and the like) | A second safety surface whose loop and retries Firstline does not control, and vendor SDKs reached outside `llm/providers/` (against D5) |
| C | Each vendor's own tool runner (Anthropic's tool runner, OpenAI's agents SDK, Gemini's automatic function calling) | Three loops with three hook models; tool functions run inside vendor code, where the guard cannot fix the order of checks |

Dropped as well: one loop per provider (three copies of the same safety logic).

**Owner chose A** (3 Dec 2026).

## How it works

### One `CodeAgent` interface

`ports/agent.py`:

- `FixAgent` stays as it is (`draft_spec`, `build_fix`), so the fix stages do not change.
- `CodeAgent(FixAgent, Protocol)` adds `investigate` and two attributes, `backend: str`
  (`"local"`, `"claude_sdk"`, `"fake"`) and `provider: str | None` (`"anthropic"`,
  `"openai"`, `"gemini"`; `None` for the SDK and the fake). `ClaudeSdkAgent`, the new
  `LocalAgent` and `FakeCodeAgent` implement it.
- `AgentRunInfo` gains two fields:
  - `spend_complete: bool = False`. True means the backend accounted for every model call
    it made, so `spend` is the whole bill even when it is empty. The local loop always sets
    it; the SDK never does.
  - `retryable: bool = False`. True only with `started=False`: no call was billed, and the
    failure may pass (the provider was rate-limited or down for every attempt of the first
    call).
- `ModelSpend` gains `estimated: bool = False`, for calls the loop had to charge at their
  pre-call estimate (below).
- `AgentLimits` gains `max_spend_usd: Decimal | None = None`: the run's hard ceiling, which
  is the job's reservation. A backend that can enforce it never passes it. The SDK ignores
  it; the jobs set it for both backends.

The app builds the agent from `code_agent` and hands it to the investigate, `fix_spec` and
`fix_build` stages. That is one instance, or with `claude_sdk` one per distinct lane key, so
each lane keeps its own Anthropic key. Each job stores `backend` and `provider` in its run output,
so findings and builds can later be compared by backend.

### Tool calling on the provider interface

A new module `llm/converse.py` holds the neutral types:

```text
ToolSpec          name, description, and exactly one of input_schema (JSON Schema dict,
                  type object, additionalProperties false) or input_model (pydantic class)
ToolCall          id, name, arguments: dict | None, error: str | None
                  (error: the provider could not parse the arguments, e.g. cut-off JSON)
ToolResult        call_id, name, content: str, is_error: bool
UserTurn          text
AssistantTurn     text, tool_calls: tuple[ToolCall, ...], state: opaque
ToolResultsTurn   results: tuple[ToolResult, ...], note: str | None
ModelUsage        model, usage: Usage
ConverseRequest   model, system, turns, tools, max_tokens, effort, timeout_s,
                  prompt_tag, case_key
ConverseResponse  turn: AssistantTurn, usage: tuple[ModelUsage, ...], usage_missing: bool,
                  stop: "tool_use" | "end_turn" | "max_tokens" | "other"
ToolProvider      Provider plus converse(ConverseRequest) -> ConverseResponse and
                  model_available(model) -> bool | None
```

Rules every adapter follows:

- **Stateless and append-only.** Every request carries the whole conversation; nothing is
  stored on the vendor's side between calls, and earlier turns are never edited.
- **Opaque state.** `AssistantTurn.state` holds what the provider must get back verbatim on
  the next request: Claude's content blocks (thinking blocks included), OpenAI's output items
  (reasoning items with their encrypted content), Gemini's content parts (thought signatures
  included). Only the adapter that made it reads it. The loop never inspects, logs or stores
  it.
- **Tool choice is never forced** (forced `tool_choice` is a 400 on Opus 5.5; decision R12).
  The model may call several tools in one turn.
- **Strict schemas where the vendor has them and the schema allows it**, so arguments come
  back schema-valid. One tool cannot be strict: `logs_summarize` takes `args`, an open map
  of string values, which strict mode cannot express, so it is sent non-strict. Schema
  bounds strict mode does not support (`minLength`, `maximum`) are dropped. The loop still
  checks every argument itself.
- **Usage per serving model.** `usage` has one entry per model the vendor billed for the
  call (normally one; two when a Claude refusal fallback ran).
- **Errors are neutral**:
  - `LLMRefusal` (with usage), as today;
  - `LLMRetryable`, which gains `maybe_billed: bool = True`. It is False when the server
    answered with an error status (429, 5xx), and True for timeouts and dropped connections;
  - new `LLMRejected(status)` for any other 4xx: the request was refused before the model
    ran, and nothing was billed;
  - anything else propagates.
- `model_available` asks the vendor's free model lookup and returns None when the server
  cannot say (common on OpenAI-compatible servers).

Per provider (the builder confirms the exact SDK calls against the pinned versions and
records them in each module's docstring, as the existing adapters do):

- **Anthropic.** The same `beta.messages.create` call as `complete` (same refusal-fallback
  beta and `fallbacks="default"`), plus `tools` with `strict: true`, `output_config.effort`,
  and top-level `cache_control: {"type": "ephemeral"}` (automatic prompt caching: an agent
  run resends a growing prefix every turn). Assistant turns are sent back as the content
  blocks they came in. Tool results go in one user message, in call order, with `is_error`;
  the note follows as a text block.
- **OpenAI.** `responses.create` with function tools (`strict: true`; optional arguments
  become required and nullable, as strict mode demands), `store: false`,
  `include: ["reasoning.encrypted_content"]`, and `reasoning.effort`. Output items are sent
  back as input items; results are `function_call_output` items (an error result is prefixed
  "Error: ", since the item has no error flag). With a `base_url`, a 400 that rejects
  `store`, `include` or `reasoning` drops that field and retries once, remembered per
  instance, as `complete` already does for `reasoning`.
- **Gemini.** `generate_content` with function declarations, automatic function calling
  disabled, the same thinking-level mapping as `complete`, and the candidate's content sent
  back as it came. Results are function-response parts. When the SDK gives a call no id, the
  adapter makes one (`call-<turn>-<n>`).
- **Effort.** `low`, `medium` and `high` pass through. `xhigh` and `max` pass through to
  Claude and map to the highest level the other adapters accept.

`store: false` is also added to the existing OpenAI `complete` (owner decision 6), with the
same compatible-server fallback.

`FakeProvider` gains `converse`: scripted turns keyed by prompt name and case key, consumed
in order, one per call (a scripted error uses up a turn too, so "error, then success" can be
scripted). Each scripted turn has tool calls (or
an error to raise) and usage. The fake records every `ConverseRequest` it receives, so tests
can assert what a "model" was shown.

### The loop

`agents/local/` (`LocalAgent`) runs one loop for all three profiles. A profile is the root,
the tools, the released prompt (`investigate@1`, `fix_spec@1`, `fix_build@1`), the answer
model (`Finding`, `FixSpec`, `BuildReport`) and the first message. These are exactly what the
SDK backend uses today. The first-message builders move to a shared module; see "Shared
code" below.

**Before the first call.** The loop:

1. checks the limits;
2. checks that the lane model is priced;
3. builds the guard over the root with the profile's local tool table;
4. loads the prompt;
5. builds the first message, and passes it through the request's redactor once more (a
   no-op on redacted text; a `RedactionError` stops the run);
6. runs the checkpoint.

Any failure here ends the run with `started=False`: no model request was made, and the job
charges nothing.

**Each turn**, in order:

1. Stop if the wall-clock limit leaves under 30 s, or the turn count has reached
   `max_turns`.
2. Run the checkpoint (lease and kill switch); stop if it says so.
3. Apply the two budget checks (see "Spend"). The soft check stops the run with
   `max_budget` near `max_budget_usd`, as the SDK does. The hard check sets the call's
   `max_tokens` (at most 16,000) so that the call's worst case cannot pass `max_spend_usd`;
   if that leaves under 2,000 output tokens, the run stops with `max_budget`.
4. Call `converse`:
   - timeout: 600 s, or the wall-clock time left, whichever is less;
   - a `LLMRetryable` is retried up to 3 more times, after 5 s, 20 s and 60 s. Retries
     never go past the wall-clock limit, and the checkpoint and both budget checks run
     again before each attempt;
   - when every attempt fails: if no call of the run was ever billed (a first call that
     only got rate limits or server errors), the run reports `started=False` and
     `retryable=True`; otherwise it ends `error`.
5. Add the call's usage to the run's spend. A turn billed to a model with no price ends the
   run as `error` ("unpriced model"); its usage is kept.
6. Handle the turn:
   - **It calls `StructuredOutput`:** validate the arguments against the answer model. If
     they are valid, the run ends `completed` with that answer, and any other calls in the
     same turn are not run. If not, every call in the turn gets an error result (the
     `StructuredOutput` one names the failing fields as `loc:type` pairs, never values), and
     the loop continues. The third invalid answer ends the run `no_output`.
   - **It calls other tools:** run them in the order given, one at a time (next section),
     and send every result back in one `ToolResultsTurn`, in call order.
   - **No tool calls** (it ended its turn, or ran out of tokens): send the note "Call
     StructuredOutput with your answer now." once. The next turn without a call ends the run
     `no_output`. Model text is never used as an answer.
7. When one turn is left, the results turn carries the note "This is your last turn: call
   StructuredOutput with your answer now."

**Ending.**

| Terminal | When |
|---|---|
| `completed` | A valid answer |
| `max_turns` | The turn cap was reached |
| `max_budget` | A budget check stopped the next call |
| `no_output` | No answer after the nudge, or three invalid answers |
| `aborted` | The checkpoint said stop, or the wall-clock limit was reached |
| `error` | A refusal, an `LLMRejected`, an unpriced model, retries used up after a billed call, or an unexpected error (recorded by type name only) |

The result carries the terminal; `spend` (one entry per model, plus `estimated` entries);
`spend_complete=True`; `turns` (successful model calls); `tool_calls` (the guard's records);
`error` (fixed text); `sandbox_active=None`; and `started`. Its shape is the same as the SDK
backend's, so the jobs need no backend-specific code.

The answer tool is named `StructuredOutput`, as on the SDK backend. Its schema is the answer
model and its description says to call it once with the final answer. The loop handles it
before the guard, as the SDK's hooks pass it through. It is not a host action, and it does not
count toward `max_tool_calls`.

### Tool calls: the guard carries over unchanged

Every tool call goes through the same `ToolGuard` the SDK backend uses:

1. **`guard.pre(name, arguments, call_id)`** checks, in order:
   - the checkpoint cadence;
   - the tool-call cap;
   - the profile's allowlist (exact names);
   - argument names;
   - plain-name arguments;
   - every path rule.

   A call whose arguments did not parse reaches the guard as a non-object, and the guard
   denies it.
2. **Denied:** the result is an error carrying the guard's reason.
3. **Allowed:** the tool runs. Its output, or a `ToolError` message, goes through
   **`guard.post(name, output, redactor, call_id)`**: cut at a line break within
   `max_tool_result_chars`, redacted, and withheld if redaction fails. Only that text, or a
   fixed loop message, is ever put into a `ToolResult`.
4. **Any other exception** from a tool becomes "tool failed (TypeName)".
5. **The guard aborted** (its checkpoint said stop): the remaining calls in the turn are not
   run, and the run ends `aborted` with no further model call.

The local profiles are derived from the guard's existing ones (`INVESTIGATE_PROFILE`,
`SPEC_PROFILE`, `BUILD_PROFILE`) by dropping the `mcp__firstline__` prefix. The model sees the
tools by the names the released prompts already use: `Read`, `Grep`, `Glob`,
`logs_summarize`, `edit_file`, and so on. Any other name is not in the allowlist, so the guard
denies it. The SDK's tables are unchanged.

| Guard | SDK backend today | Local backend |
|---|---|---|
| Tool allowlist per profile | `ToolGuard` in a PreToolUse hook; `dontAsk` behind it | The same `ToolGuard`, called by the loop; the loop offers only the profile's tools |
| Path confinement | Guard path rules; Claude Code's own tools read the files | Guard path rules, then Firstline's own Read, Grep and Glob, which check again themselves (below) |
| Redact every tool result | Guard `post` in a PostToolUse hook, MCP handlers redact too, and the user frame is checked for leaks | Guard `post` on every result; the loop builds every message itself, so there is no rewrite to reject |
| Scrub after | Output scrub on stored output; Writeback scrub; spec checks and line rules | Unchanged (they run in the jobs and Writeback) |
| Spend | One reservation per run; the SDK's own budget stop near 0.8×, which can overrun | The same reservation; a soft stop near 0.8×, and a hard ceiling at the reservation that no call can pass |
| Lease and kill switch | Checkpoint in the guard, a 30 s watchdog, a CLI interrupt | Checkpoint in the guard, before every model call, and every 30 s while a long step runs |
| Turn, tool-call and wall caps | SDK `max_turns`, guard cap, `asyncio` deadline | The loop's turn count, guard cap, the loop's deadline |
| Host isolation | Launcher with a filtered environment, managed-settings checks, OS sandbox (inert) | Not needed: no subprocess, and the tools are Firstline's own code |

### Read, Grep and Glob

Firstline's own read-only tools (`agents/local/files.py`) take the argument names of the SDK's
built-ins, a subset of what the guard already allows. They run on the loop thread, and each
checks confinement itself, behind the guard:
- Every path is resolved with symlinks followed and must stay under the resolved root; a
  symlink is never followed out of the root.
- Only regular files are read.
- Paths on the code reader's secret deny list are refused, even though snapshots already
  leave those files out.
- An argument the guard allows but the tool does not take (`pages`, `-i`, `type`,
  `multiline`) is refused with an error result naming it.

- **Read** (`file_path`, `offset`, `limit`):
  - numbered lines (`     N<TAB>text`), from line `offset` (default 1), at most `limit`
    lines (default and maximum 2,000);
  - lines over 2,000 characters are cut;
  - it stops before `max_tool_result_chars`, says which lines it showed, and how to read on;
  - non-UTF-8 bytes are decoded with replacement.
- **Grep** (`pattern`, `path`, `glob`, `output_mode`, `context`, `head_limit`):
  - modes `files_with_matches` (the default), `content` (`path:line:text`, with `context`
    lines either side, 0 to 10) and `count`;
  - case-insensitive matching is written in the pattern (`(?i)`);
  - the pattern goes through the code reader's regex safety check, then the `regex` module
    with a deadline (10 s per call);
  - binary files and files over 2 MB are skipped;
  - at the deadline or `head_limit` (default 100, maximum 500) it returns what it has and
    says it stopped.
- **Glob** (`pattern`, `path`):
  - the code reader's glob rules (a pattern without `/` matches file names at any depth;
    `**` spans directories);
  - at most 200 paths, sorted, relative to the root, with a count of the rest.

The regex check and the glob, deny-list and path-normalization helpers move from
`connectors/code/` to `safety/` (`safety/paths.py`, `safety/regexcheck.py`), because agent
code may not import connectors. The old modules re-export them, so their callers and tests do
not change.

### The other tools

- **The investigate and spec tools** (`logs_summarize`, `recent_changes`, `kb_search`,
  `similar_tickets`) run on the loop thread through the request's `AgentTools`, as on the SDK
  backend. Argument handling (defaults, integer and mapping coercion, result formatting) moves
  to a shared function both backends call.
- **The build tools** (`edit_file`, `create_file`, `run_tests`, `view_diff`) run through the
  request's `FixTools`, as "watched steps" (below). They keep every fix-lane rule: line rules,
  path rules, size caps, the container. The build agent still never sees ticket text: a
  `BuildRequest` has none.

### Byte dumps in test output

A test tree holds the real repository's binary files, which the agent never sees through
Read, Grep or Glob. A test the agent writes can still print one, and redaction cannot catch
a hex or base64 dump. So every test run's output passes through `withhold_dumps` before it
reaches the model or storage:

- **Where.** In the shared test tool (`BuildTools.run_tests`'s answer), so the `local` and
  `claude_sdk` backends both get it, and in the build job before it stores a run's output
  tail. It is a pure function in `firstline.safety`, run on the worker thread; it never
  touches the redactor. Redaction runs afterwards, as today.
- **What is held back.** Each run below becomes `[withheld: byte dump]`:
  - hex: more than 32 bytes' worth of hex digits, bare (`hexlify`) or as byte pairs
    separated by spaces, colons or commas, including `xxd` and `hexdump -C` lines;
  - base64 (standard or URL-safe, wrapped or not) encoding more than 32 bytes;
  - byte escapes: 16 or more `\xNN` escapes in one run (a `bytes` repr, an assertion diff);
  - byte lists: 16 or more integers from 0 to 255 in one list (`list(data)`, a `bytearray`);
  - raw bytes: a line with 8 or more replacement or control characters (other than tab).

  Consecutive dump-shaped lines count as one run, so a dump split across lines is held back
  whole. A lone SHA-256, a git hash, a UUID, file paths, URLs and long test names pass.
- **Order.** Dumps are held back on the whole output tail before it is cut to
  `max_test_output_chars`, so cutting never leaves a dump's piece large enough to pass.
- **Telling the model.** When anything was held back, the answer ends with
  `[K byte dumps withheld: Firstline does not show binary file content to the model]`.
- **What is left.** A dump in a disguised form (a custom encoding, scattered short pieces)
  or a fragment of 32 bytes or less can still get through. Plain text stored inside a
  binary prints as text and is redacted like any other text. README "Known limits" says so.

### Watched steps, timing and threads

A model call or a build tool can take minutes. Each runs on a worker thread, while the loop
thread waits in 30 s ticks and runs the checkpoint on each tick. The checkpoint renews the
lease, and in the build stage it sets the stop event the build tools watch, which stops a test
container.

- **When the checkpoint says stop:**
  - a model call is abandoned: its thread finishes on its own, its answer is dropped, and its
    cost is charged at its estimate;
  - a build tool is waited out: it stops on its own once its stop event is set, as with the
    SDK backend today.

  Either way the run ends `aborted`.
- **The wall-clock limit** acts the same way.
- **Read-only tools** (the investigate tools and Read, Grep and Glob) run on the loop thread,
  as they do on the SDK backend, because some hold resources that belong to the job's thread.
  Each has its own time limit.
- **Thread safety.**
  - The redactor must not be used from two threads at once. The build tools return raw
    test output and never touch the redactor; the loop thread redacts each result in the
    guard's `post` after the worker thread returns. While a build tool runs, the loop
    thread does nothing but wait and run the checkpoint, which never touches the redactor.
  - The guard is used only on the loop thread.
  - The database is used only by the checkpoint the job supplies, on the job's own thread.
- **Lease timing.** A model call is at most 600 s and a test run at most
  `test_timeout_seconds`, and the checkpoint runs at least every 30 s during both. The 900 s
  leases of investigate and the fix stages are therefore always renewed in time.

### Spend

- **The job side keeps its shape:** reserve the stage's cap, run, then settle.
  - The settle helper (extracted from investigate in the fix lane) gains one first branch:
    when `spend_complete` is true, settle at the priced sum of `spend`, even when that is
    zero (basis `complete`).
  - The existing order (priced usage, then the SDK's cost, then the full reservation) stays
    for the SDK.
  - The ledger keeps one row per agent run. Per-call usage goes into the run output.
  - With `spend_complete` and a model that has no price, it settles at the full reservation,
    as today's unpriced branch does.
  - A result with `started=False` and `retryable=True` releases the reservation and raises a
    `RetryableError`, so the queue retries the job later with its usual attempt budget.
    Nothing was billed, so a retry cannot pay twice. Any other `started=False` result is
    SKIPPED, as today.
- **The jobs pass two limits**, the same for both backends: `max_budget_usd` = 0.8 × the
  reservation (as today) and `max_spend_usd` = the reservation.
- **The loop's meter** gives the loop exact spend so far: `Pricing.cost` over each call's
  usage.
- **The soft check** works as the SDK's budget stop does. Before each call after the first,
  the run stops with `max_budget` when spend so far plus the last call's cost would pass
  `max_budget_usd`; the next call is assumed to cost about what the last one did.
- **The hard check** is a guarantee: no call may start whose worst case could take spend
  past `max_spend_usd`. The worst case is:
  - worst-case input tokens times the higher of the model's input and cache-write rates (a
    cache miss rewrites the prefix at the higher rate);
  - plus the call's `max_tokens` at the output rate.

  Worst-case input tokens count UTF-8 bytes, which no byte-level tokenizer exceeds. The first
  call counts the system prompt, the tool schemas and the first message. Later calls count
  the last call's reported input (uncached, cache read and cache write) plus its output,
  plus the bytes added since.

  The loop sets `max_tokens` to the most output that fits, at most 16,000. Under 2,000 means
  the run stops with `max_budget`.
- **A call that fails with no usage report** is charged as an `estimated` spend entry at its
  worst case, unless it was an `LLMRejected` or an `LLMRetryable` with
  `maybe_billed=False`. The entry records its input tokens under whichever of input and
  cache write is priced higher, so the job prices it exactly as the hard check did. That
  check already counted this worst case, so estimated charges cannot pass the ceiling
  either.
- **Result:** local runs stop near 0.8 × the reservation, as SDK runs do, and never pass the
  reservation. SDK runs can pass it, and an overrun is recorded and audited.

### Configuration

```yaml
code_agent:
  backend: local        # local (default) | claude_sdk
  # local only; api_key and base_url default together from the llm block, when it is the same provider
  provider: null        # anthropic | openai | gemini; null = llm.provider
  api_key: null         # null = llm.api_key if same provider, else the provider's env var
  base_url: null        # openai only
```

- `lanes.investigate.model`, `lanes.fix.model` and their `effort` keep their meaning for
  both backends.
- `lanes.investigate.api_key` and `lanes.fix.api_key` stay the SDK backend's Anthropic keys,
  with today's resolution rule.
- **Validation:**
  - With `claude_sdk`, setting `code_agent.provider`, `api_key` or `base_url` is an error:
    they do not apply.
  - With `local`, setting `lanes.investigate.api_key` or `lanes.fix.api_key` is an error that
    says to move the key to `code_agent.api_key`, or to choose `claude_sdk`.
  - With `local` and a provider other than Anthropic, an enabled agent lane must set its
    `model` explicitly: the defaults are Claude models.
  - `base_url` needs the OpenAI provider.
- **Pricing.** Each enabled lane's model must be priced (already checked for investigate, and
  for fix by the fix lane).
- **The default flips to `local` for existing configs.** Firstline has no users yet; the
  CHANGELOG says so, and doctor prints the backend.

Packaging: the local backend needs only the provider's extra (`anthropic`, `openai`,
`gemini`). A new `claude-sdk` extra holds `claude-agent-sdk`; `investigate` stays as an extra
with the same dependency, for existing installs.

### App wiring

`app.build_code_agent(cfg, pricing, *, lane) -> CodeAgent`:

- with `claude_sdk`, today's `ClaudeSdkAgent(key)`, with the lane's key;
- with `local`, `LocalAgent(provider, pricing)`, where the provider is built by the provider
  registry from the resolved `code_agent` settings.

The app reuses one instance across lanes when the backend and the resolved key are the same,
which is always the case with `local`. `build_app(..., code_agent=...)` still accepts an
injected agent for replay and tests.

The replay keeps its scripted agent unless the replay's config file sets
`code_agent.backend: local` itself, so the existing replays do not change when the default
flips.

### Doctor

A `code agent` section prints the backend, the provider and each enabled lane's model.

With `claude_sdk`, it runs today's investigate checks unchanged: the Anthropic key, the SDK,
managed settings and the canary.

With `local`, it checks:

- **Basics:** the key resolves, the provider's extra is installed, and each lane model is
  priced.
- **An offline self-test** (always runs, `--offline` included). `LocalAgent` runs over a
  scripted `FakeProvider` on a temporary snapshot holding a planted test secret, and the
  test checks that:
  - the fake was shown only the placeholder;
  - a path outside the root and an unknown tool were denied;
  - the run completed with a valid answer.
- **A model lookup** (skipped with `--offline`), per lane model. `False` is an error; `None`
  is a warning that the server could not say.
- **`--live`** (opt-in, owner decision 5), per distinct lane model:
  - one `converse` call with a tiny prompt and one trivial tool, expecting a valid tool call
    back;
  - it prints the tokens and the cost;
  - doctor never writes the database, so this spend is not in the ledger.

### Shared code

`agents/claude_sdk.py` may only be imported where `claude-agent-sdk` is installed, so the
local backend cannot import it. These move to a new SDK-free `agents/common.py`:

- `PROMPT_TAGS`;
- the three first-message builders and `_escape`;
- the MCP tools' names, descriptions and input schemas;
- the shared argument handling for the investigate and build tools;
- the cap-and-redact text helper.

`claude_sdk.py` imports them back and keeps every public name it has today, so its tests and
the canary pass unchanged. The local profiles live in `agents/guard.py` (derived with
`bare_profile`), and the `StructuredOutput` tool spec lives in `agents/local/`.

### Import contracts

- New contract **`agent-loop`**: `firstline.agents.local` and `firstline.agents.common` may not
  import:
  - `firstline.llm.providers`;
  - `firstline.agents.claude_sdk`;
  - `firstline.connectors`;
  - `firstline.actions.writeback`;
  - `firstline.engine`;
  - `firstline.store`.

  The provider and every tool arrive as injected objects.
- `agent-adapter-boundary` also forbids lanes and tools from importing `agents.local`.
- `vendor-sdks` and `agent-sdk` are unchanged.

## Testing

- **Provider contract for tool calling** (`tests/contract/tool_provider_contract.py`), run
  for all three adapters with mocked HTTP (`respx`). Each adapter must show that it:
  - sends tools in the vendor's shape with strict schemas;
  - never forces tool choice;
  - parses several calls in one turn (ids, names, arguments; unparsable arguments reported
    as `error`);
  - sends results back paired and in order;
  - replays the assistant state verbatim;
  - maps every stop reason;
  - maps errors:

    | Event | Raised as |
    |---|---|
    | 429 | `LLMRetryable`, not billed |
    | 5xx | `LLMRetryable`, not billed |
    | Timeout | `LLMRetryable`, maybe billed |
    | 400, 404 | `LLMRejected` |
    | Refusal | `LLMRefusal`, with usage |

  Plus vendor specifics: Claude sends `cache_control` and `effort`; OpenAI sends
  `store: false` and the encrypted-reasoning include, and drops each on a compatible server
  that rejects it; Gemini disables automatic function calling. `complete` on OpenAI sends
  `store: false`.
- **The loop** with `FakeProvider`, for each of these:
  - every terminal;
  - answer validation and the three-try limit;
  - the nudge;
  - the last-turn note;
  - several calls in one turn;
  - `StructuredOutput` beside other calls;
  - the retry and backoff schedule (injected clock and sleep), with both budget checks
    rerun before each retry;
  - a first call failing every attempt unbilled (`started=False`, `retryable=True`), and
    retries used up after a billed call (`error`);
  - an abandoned model call at the kill switch;
  - a build tool waited out with its stop event set, and no redactor use on the loop thread
    meanwhile;
  - the wall-clock limit;
  - the soft budget stop;
  - the hard ceiling, including a property test: for random usages, prices and result sizes,
    priced spend plus estimated charges never pass `max_spend_usd`;
  - `max_tokens` shrinking to fit, and the stop under 2,000;
  - estimated charges, and none for `LLMRejected` and unbilled retries;
  - an unpriced fallback model;
  - `started=False` on every setup failure;
  - the transcript is append-only (each request's turns extend the last request's).
- **Nothing unredacted reaches the model.** A planted secret is returned by each tool kind
  (Read, Grep, Glob, an investigate tool, `run_tests` output, a `ToolError` message), and
  every `ConverseRequest` the fake saw holds only its placeholder.
- **Read, Grep and Glob:**
  - confinement: `..`, absolute paths outside the root, a symlink out of the root, a
    directory, a missing file;
  - line numbering, offset and limit, long lines, the character cap;
  - Grep modes, context, a ReDoS pattern (refused or stopped at the deadline), binary and
    large files, `head_limit`;
  - Glob ordering and the cap.
- **Guard parity:** every existing guard test also runs against the local profiles. The SDK
  profiles' fields equal today's tables (profiles compare by identity, so the test compares
  field by field), and each local profile's fields equal its SDK profile's with the prefix
  dropped.
- **Jobs:** investigate, `fix_spec` and `fix_build` with a `LocalAgent` over `FakeProvider`:
  - store the same outputs as with `FakeCodeAgent` for the same scripted answer;
  - record `backend` and `provider`;
  - settle at the exact priced spend, zero included, and at the full reservation for an
    unpriced model;
  - a `retryable` not-started result releases the reservation and raises `RetryableError`.
- **Config and wiring:** each validation rule; `build_code_agent` for both backends; key and
  base-URL resolution.
- **Doctor:** the self-test passes; with a planted leak (a test double that skips redaction)
  it fails; the model-lookup outcomes; `--live` with a mocked provider.
- **Replay.** A fifth replay, `evals/fixtures/replay-local.yaml`, runs investigate and the fix
  lane on the local backend over the same fixtures. The scripted provider turns are in
  `fake_responses.yaml` under `agent_turns:` and call the real tools (Grep, Read, a log query,
  edits, a test run). It must give:
  - the same routes;
  - the same checked findings as the investigate replay;
  - the same built diff as the fix replay;
  - nothing written, and a balanced ledger.

  It is added to CI and CONTRIBUTING.
- **Red team** (in the fifth replay), with scripted turns where the "model":
  - reads `../`, an absolute host path and `.env`;
  - calls `Bash` and a tool from another profile;
  - Greps with a catastrophic pattern;
  - answers with an `@channel` and an email;
  - edits a CI file and a protected line.

  Each is denied, redacted or refused, and the runs still end as expected.
- **Live tests** (marked `live`, skipped by default): one short real tool loop per provider.
- **Byte dumps:** each shape held back (hex, `xxd`, `hexdump -C`, base64 one-line and
  wrapped, a `bytes` repr, a byte list, raw bytes); realistic pytest output, a SHA-256, a
  git hash, a UUID and long test names unchanged; held back before the cut; a property test
  over random bytes in every shape; the answer and the stored tail both hold the marker; a
  dump in a local build never reaches a recorded request.

## My calls (owner can override)

- One ledger row per agent run; per-call usage in the run output.
- Two budget checks: a soft stop near 0.8 × the reservation, as the SDK does, and a hard
  ceiling at the reservation, enforced by shrinking each call's `max_tokens`, that local
  runs never pass.
- At most 16,000 output tokens per turn; a call timeout of 600 s, cut to the wall-clock time
  left.
- Three retries of a transient error (5 s, 20 s, 60 s backoff), within the wall-clock limit.
  A first call that never got through releases its reservation, and the job is retried
  later; after a billed call, used-up retries end the run.
- `logs_summarize` is the one tool sent without strict mode (its `args` is an open map).
- The local file tools apply the secret deny list themselves and refuse arguments they do
  not take.
- Three answer attempts, one nudge, and a last-turn note.
- Claude's automatic prompt caching; OpenAI and Gemini cache on their own.
- No context compaction in v0.5. Tool results are capped per call, and the turn and budget
  caps bound a run.
- Every provider may run every stage. `draft_pr` stays in `shadow`, and the agreement gates
  judge quality.
- The answer tool is named `StructuredOutput` and the prompts are reused as released, so
  both backends see the same words.
- Local profiles use bare tool names (the names the prompts use); audit records show what
  the model called.
- Model calls are abandoned at stop and charged at their estimate; build tools are waited out.
- Grep is pure Python (`regex` with a deadline). No ripgrep dependency.
- The pure path and regex helpers move to `safety/`, with re-exports, so agent code need not
  import connectors.
- With `local`, the per-lane Anthropic keys are a config error rather than silently ignored.
- `--live` spend is not booked in the ledger (doctor never writes the database).
- Existing configs flip to `local` on upgrade.
- The SDK backend stays fully supported, with a `claude-sdk` extra and `investigate` kept as
  an alias.

## Left to the builder

- The exact vendor calls and response fields for tool use, verified against each pinned SDK:
  - how each SDK's response objects turn back into request params;
  - Gemini's call ids;
  - the field that reports per-model usage when a Claude refusal fallback ran;
  - which OpenAI and Gemini effort levels each accepts;
  - converting a raw JSON schema to each vendor's strict form.
- Wording of the tool descriptions and loop notes (generic; no product or company names).
- How the extracted shared code is split, as long as every `claude_sdk` name and test stays.

## Known limits

- The prompts were written and tested with Claude. How well OpenAI and Gemini models follow
  them is not measured until evals run on those providers.
- OpenAI-compatible servers differ in tool-calling support; `doctor --live` is the check.
- An abandoned model call still finishes on the vendor's side and is billed there; Firstline
  charges its estimate.
- A Claude refusal fallback to a model without a price ends the run. The hard budget check
  prices a call at the requested model's rates, so a turn a pricier fallback model served
  can pass the ceiling by the price difference. The job records and audits that overrun, as
  it does for the SDK.
- A long build can fill the model's context before its caps, since there is no compaction;
  the run then ends `error` (`LLMRejected`).
- The local backend has no OS sandbox. Confinement is the guard plus the tools' own checks,
  all in Firstline's code. The SDK backend's sandbox was inert, because it had no shell.
- Grep in Python is slower than ripgrep; very large snapshots get partial results at the
  deadline.
- Byte dumps in test output are held back by shape. A disguised dump, or a fragment of 32
  bytes or less, can still reach the model (PLAN.md F13).
