# Agent Loop Implementation Plan

> **Design history.** This is the plan this part of Firstline was built from, kept as a record. The code and the README are the source of truth.

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Firstline's own agent loop (`code_agent.backend: local`, the default) runs investigate, fix-spec drafting and fix building on Claude, OpenAI or Gemini through a new tool-calling method on the provider interface. Every guard that wraps the Claude Agent SDK backend wraps it too.

**Architecture:**
- **Providers.** Each provider adapter gains `converse`: a stateless, append-only exchange of neutral turns with tool definitions. It returns tool calls, per-model usage and opaque provider state that goes back verbatim on the next call.
- **The loop.** `agents/local/` runs one loop for every provider. Every tool call passes through the existing `ToolGuard` (`pre`, then `post`, which caps and redacts). The loop runs Firstline's own Read, Grep and Glob, plus the existing `AgentTools`/`FixTools` ports. It takes the answer from a `StructuredOutput` tool and enforces turn, tool-call, wall-clock and two-level budget caps, with the checkpoint before every call and every 30 s during long steps.
- **Wiring.** `CodeAgent` covers all three methods. The app builds the agent from `code_agent` and gives it to the investigate, `fix_spec` and `fix_build` stages. That is one agent, or with `claude_sdk` one per distinct lane key.

**Tech Stack:** Python 3.12, uv workspace, pydantic v2, `anthropic`, `openai`, `google-genai` (each an optional extra), `regex`, httpx + respx, pytest + pytest-socket + hypothesis, pyright strict, ruff, import-linter.

**Spec:** `docs/design-history/specs/2026-12-03-agent-loop-design.md`. Read it in full. Its "Decided by the owner" and "My calls" sections are binding.

## Global Constraints

**Order:** Tasks 1 to 13, then Task 15 (F13, an owner-approved addition), then Task 14.

**Starting point:** the fix lane plan (`docs/design-history/plans/2026-12-03-fix-lane.md`) is fully built and merged before Task 1. This plan modifies its `engine/agent_spend.py` (`settle_agent_run`), `engine/fix_spec_job.py`, `engine/fix_build_job.py`, `engine/fix_tools.py` and its replay `evals/fixtures/replay-fix.yaml`. Read the module you touch before changing it.

**Defaults and safety:**
- `code_agent.backend` defaults to `local`. Its values are `local | claude_sdk`. No per-lane override.
- Every OpenAI call sends `store: false`: `complete` (triage, assist) and `converse`.
- Vendor SDKs are imported only under `llm/providers/`. `claude_agent_sdk` is imported only by `agents/claude_sdk.py`.
- `agents/local/` and `agents/common.py` never import `firstline.llm.providers`, `firstline.agents.claude_sdk`, `firstline.connectors`, `firstline.actions.writeback`, `firstline.engine` or `firstline.store`.
- Tool choice is never forced. Strict schemas everywhere except `logs_summarize`.
- Every tool result the model sees comes from exactly one of these sources:
  - the output of `ToolGuard.post(...)`, which is a tool's answer or its `ToolError` message, capped and redacted;
  - a guard denial reason, as the guard builds it today (fixed text, clipped tool and argument names, config values);
  - an answer-validation error built from `schema_error_summary` (`loc:type` pairs, never values);
  - a fixed loop string.

  Model text, raw tool output and vendor error text never reach an error message, a log line or stored output.
- A model-visible error never echoes an argument's value, file content or vendor text.

**Loop constants** (`agents/local/loop.py` and `agents/local/spend.py`):

| Constant | Value |
|---|---|
| `TURN_MAX_TOKENS` | `16_000` |
| `MIN_OUTPUT_TOKENS` | `2_000` |
| `CALL_TIMEOUT_S` | `600` |
| `MIN_WALL_LEFT_S` | `30` |
| `RETRY_DELAYS_S` | `(5, 20, 60)` |
| `WATCH_INTERVAL_S` | `30` |
| `MAX_ANSWER_ATTEMPTS` | `3` |
| `ANSWER_TOOL` | `"StructuredOutput"` |

**Loop strings:**
- `NUDGE` = "Call StructuredOutput with your answer now."
- `LAST_TURN` = "This is your last turn: call StructuredOutput with your answer now."

**File tool constants** (`agents/local/files.py`):

| Constant | Value |
|---|---|
| `READ_MAX_LINES` | `2000` |
| `LINE_MAX_CHARS` | `2000` |
| `GREP_DEADLINE_S` | `10.0` |
| `GREP_MAX_FILE_BYTES` | `2_000_000` |
| `GREP_HEAD_LIMIT` | default `100`, max `500` |
| `GREP_CONTEXT_MAX` | `10` |
| `GLOB_MAX` | `200` |
| `PATTERN_MAX_CHARS` | `1000` |

**Spend:**
- The jobs pass `max_budget_usd = reserved × SDK_BUDGET_SHARE (0.8)` and `max_spend_usd = reserved`, for both backends.
- `spend_complete=True` settles at the priced sum (basis `complete`), and at the full reservation when a model is unpriced.
- Worst-case input tokens are UTF-8 bytes. Input is priced at `max(input, cache_write)`.

**Process:**
- Tests never touch the network (pytest-socket). Live tests are marked `live` and skipped by default.
- Synthetic data only (`acme.example`, `example.com`). The planted test secret is `AKIAABCDEFGHIJKLMNOP` (already allowlisted in `.gitleaks.toml`).
- No new prompt files. `investigate@1`, `fix_spec@1` and `fix_build@1` are reused unchanged, and `prompts/LOCK.json` is untouched.
- No migration, and no change to `DESIGN.md` or the UI.
- Existing tests that exercise the SDK path (a config enabling an agent lane with `lanes.*.api_key`, SDK doctor output, an injected-less `build_app` expecting `ClaudeSdkAgent`) get `code_agent: {backend: claude_sdk}` in their config when the default flips (Tasks 11 and 12). Their assertions do not change.
- Every task ends green on:
  - `uv run pytest -q -p no:cacheprovider`;
  - `uv run ruff check .` and `uv run ruff format --check .`;
  - `uv run pyright` (0 errors) and `uv run lint-imports`;
  - the four replays in `CONTRIBUTING.md`, and from Task 13 the fifth.
- Every existing `tests/agents/test_claude_sdk*.py` test passes unchanged throughout.
- Commits: one per task, trailer `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`, never amend. No local paths or agent-process notes in committed files; ledgers go in the gitignored `.superpowers/`.

## Review Focus

1. **A file that is one huge line** (minified JS, 50,000 characters, no line break): Read shows the line cut at `LINE_MAX_CHARS` with a marker, never an empty or withheld result. The guard drops a result with no line break whole. Test in Task 8.
2. **CRLF endings, a BOM, no final newline:** Read and Grep number lines exactly as `split_lines` does, which is what the investigate evidence check counts. Otherwise every `repo:path:Lstart-Lend` ref drifts. Test in Task 8.
3. **Wrong-typed or out-of-range arguments** (`limit: "abc"`, `offset: -5`, `head_limit: 10**9`, `context: true`, `null` everywhere strict mode allows it): each is treated as absent, clamped, or refused with a `ToolError`, and never crashes the run. Test in Task 8.
4. **A stop reason that disagrees with the turn** ("tool_use" with no calls, "end_turn" with calls): the presence of calls decides. Test in Task 9.
5. **Duplicate or empty call ids in one turn:** each call is answered once, in order. The guard pairs results by loop-assigned ids (`t<turn>-c<index>`), never the provider's. Test in Task 9.

---

### Task 1: Pure code-file helpers move to `safety/`

**Files:**
- Create: `safety/paths.py`, `safety/regexcheck.py`, `safety/textfile.py`
- Modify: `connectors/code/paths.py` (becomes a re-export), `connectors/code/guarded.py`, `connectors/code/text.py`
- Test: `tests/safety/test_moved_helpers.py`

**Interfaces:**
- Produces:
  - `safety/paths.py`: the whole of today's `connectors/code/paths.py`, unchanged (`DENY_SEGMENTS`, `normalize_path`, `validate_glob`, `glob_match`, `is_denied`, `is_included`).
  - `safety/regexcheck.py`: `check_regex(query: str) -> None` (today's `_check_regex` with its private helpers and constants `_MAX_COUNTED_REPEATS`, `_MAX_REPEAT_BOUND`, `_MAX_REPEAT_PRODUCT`, `_REPEAT_BODY`), still raising `InvalidRequestError`.
  - `safety/textfile.py`: `is_binary`, `decode`, `split_lines` (moved from `connectors/code/text.py`).
  - The old modules re-export every moved name. `guarded.py` keeps `_check_regex = check_regex`.

- [ ] **Step 1: Write failing tests**
  - `test_old_names_are_the_new_objects` (`connectors.code.paths.glob_match is safety.paths.glob_match`, and the same for every moved name).
  - `test_check_regex_refuses_costly_repeat` (`a{1000000}` raises `InvalidRequestError`).
- [ ] **Step 2: Run, expect failures:** `uv run pytest tests/safety/test_moved_helpers.py -q`.
- [ ] **Step 3: Implement.** A pure move: no logic changes, and every existing test unchanged.
- [ ] **Step 4: Run the full gate.** Expect PASS, `lint-imports` included.
- [ ] **Step 5: Commit** `refactor(safety): pure code-file, glob and regex helpers move to safety`.

### Task 2: Neutral tool-calling types, errors and the scripted provider

**Files:**
- Create: `llm/converse.py`
- Modify: `llm/types.py`, `llm/fake.py`
- Test: `tests/llm/test_converse_types.py`, `tests/llm/test_fake_converse.py`

**Interfaces:**
- Produces, in `llm/types.py`:
  - `LLMRetryable(message: str = "", *, maybe_billed: bool = True)`.
  - `LLMRejected(Exception)` with `__init__(self, status: int, message: str = "")` and `.status`.
- Produces, in `llm/converse.py` (frozen dataclasses):
  - `ConverseEffort = Literal["low","medium","high","xhigh","max"]`.
  - `ToolSpec(name: str, description: str, input_schema: Mapping[str, Any] | None = None, input_model: type[BaseModel] | None = None, strict: bool = True)`. Exactly one of schema and model must be set. `name` matches `^[A-Za-z_][A-Za-z0-9_]{0,63}$`.
  - `ToolCall(id: str, name: str, arguments: Mapping[str, object] | None, error: str | None = None)`.
  - `ToolResult(call_id: str, name: str, content: str, is_error: bool = False)`.
  - Turns:
    - `UserTurn(text: str)`;
    - `AssistantTurn(text: str, tool_calls: tuple[ToolCall, ...], state: object = None)`;
    - `ToolResultsTurn(results: tuple[ToolResult, ...], note: str | None = None)`;
    - `Turn = UserTurn | AssistantTurn | ToolResultsTurn`.
  - `ModelUsage(model: str, usage: Usage)`.
  - `ConverseRequest(model: str, system: str, turns: tuple[Turn, ...], tools: tuple[ToolSpec, ...], max_tokens: int, effort: ConverseEffort, timeout_s: float, prompt_tag: str, case_key: str)`. Validation:
    - `turns[0]` is a `UserTurn`;
    - an `AssistantTurn` follows every user or results turn;
    - a `UserTurn` or a `ToolResultsTurn` follows every `AssistantTurn`;
    - `max_tokens > 0` and `timeout_s > 0`.

    The loop's nudge after a turn with no calls is a `UserTurn`. Every adapter must accept a `UserTurn` after an `AssistantTurn`.
  - `ConverseResponse(turn: AssistantTurn, usage: tuple[ModelUsage, ...], stop: Literal["tool_use","end_turn","max_tokens","other"], usage_missing: bool = False)`.
  - `ToolProvider(Provider, Protocol)` with `converse(req: ConverseRequest) -> ConverseResponse` and `model_available(model: str) -> bool | None`.
- Produces, in `llm/fake.py`:
  - `FakeCall(name: str, arguments: Mapping[str, object] | None = None, invalid_json: bool = False, id: str | None = None)`. `invalid_json` yields a `ToolCall` with `arguments=None` and `error="arguments are not valid JSON"`. `id` overrides the generated id, for duplicate- and empty-id tests.
  - `FakeTurn(calls: tuple[FakeCall, ...] = (), text: str = "", stop: Literal["tool_use","end_turn","max_tokens","other"] | None = None, usage: tuple[ModelUsage, ...] | None = None, error: Literal["retryable","retryable_unbilled","rejected","refusal"] | None = None, block: threading.Event | None = None)`.
    - `stop=None` means `tool_use` when there are calls, else `end_turn`.
    - The default usage is 100 input and 50 output tokens for `req.model`.
    - `block`: the fake waits on the event before answering (for abandon tests).
  - `FakeProvider(script=..., *, turns: Mapping[tuple[str, str], Sequence[FakeTurn]] | None = None)`. The existing `script` argument is unchanged.
  - `FakeProvider.converse` and `FakeProvider.model_available` (always `True`). `name` stays `"fake"`.
  - `converse_requests: list[ConverseRequest]`.
  - Each `(prompt name, case key)` has a cursor for the instance's life. Every `converse` call consumes the next `FakeTurn`, errors included, so "error, then success" is scriptable; a re-run of the same case continues where the script left off. This replaces the spec's "indexed by assistant turns" (a correction: errors produce no assistant turn).
  - Calls get ids `fake-<cursor>-<n>`, and `state=("fake", cursor)`.
  - Past the end of the script it returns `end_turn` with no calls.
  - `from_yaml` also reads an `agent_turns:` list. Each entry has `prompt`, `case` and `turns`. Each turn maps onto `FakeTurn`: `calls: [{name, arguments, invalid_json}]`, `text`, `stop`, `usage: {input_tokens, output_tokens, cache_read_tokens, cache_write_tokens}`, `error` (no `block` in YAML).

- [ ] **Step 1: Write failing tests**
  - `test_tool_spec_needs_exactly_one_schema`, `test_tool_spec_name_pattern`.
  - `test_request_turn_order_enforced` (two user turns in a row are refused).
  - `test_converse_effort_equals_agent_effort` (`get_args` equal to `ports.agent.AgentEffort`).
  - `test_retryable_default_maybe_billed_true`, `test_rejected_keeps_status`.
  - `test_fake_converse_cursor_ids_state_and_usage`.
  - `test_fake_converse_scripted_errors` (each `error` kind raises its exception; `retryable_unbilled` has `maybe_billed=False`; `refusal` carries usage; the next call gets the next turn).
  - `test_fake_invalid_json_call`, `test_fake_block_waits_for_event`.
  - `test_fake_records_requests`, `test_fake_past_script_end_turn`.
  - `test_fake_yaml_agent_turns_section` (the `llm:` and `investigate:` sections still load as before).
- [ ] **Step 2: Run, expect failures.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run the full gate.** Expect PASS; existing gateway and provider tests unchanged.
- [ ] **Step 5: Commit** `feat(llm): neutral tool-calling types and scripted converse`.

### Task 3: Tool-calling contract and Anthropic `converse`

**Files:**
- Create: `tests/contract/tool_provider_contract.py`
- Modify: `llm/providers/anthropic.py`
- Test: `tests/llm/providers/test_anthropic_converse.py`, `tests/llm/providers/test_converse_live.py` (`live`)

**Interfaces:**
- Consumes: Task 2 types.
- Produces:
  - `ToolProviderContract`: subclass it with `__test__ = True` and the fixtures `provider: ToolProvider` and `mock`. The mock exposes:
    - `respond_calls(calls: list[tuple[str, str, dict[str, object]]], usage)`;
    - `respond_text(text: str, stop: str)`;
    - `respond_max_tokens_partial_call()`;
    - `respond_status(code: int)`;
    - `respond_timeout()`;
    - `respond_refusal()`;
    - `respond_model(found: bool | None)`;
    - `bodies() -> list[dict[str, Any]]` (the JSON request bodies sent);
    - `last_timeout() -> float | None`: the per-request timeout the adapter passed to the SDK client, in seconds, read through a spy on the client.
  - Helpers `make_converse_request(turns=..., tools=...)` and the tool specs `ECHO` (strict, `{"text": string}`) and `OPEN_MAP` (non-strict, open map).
  - `AnthropicProvider.converse` and `AnthropicProvider.model_available` (`models.retrieve`: found → `True`, 404 → `False`, anything else → `None`).
  - The module docstring records the exact calls and fields used (the spec's "Left to the builder").

- [ ] **Step 1: Write failing tests**
  - In the contract:
    - `test_tools_sent_strict_except_non_strict`;
    - `test_tool_choice_never_forced`;
    - `test_parallel_calls_parsed_in_order`;
    - `test_results_paired_in_order_with_note`;
    - `test_user_turn_after_assistant_turn` (the nudge shape);
    - `test_timeout_applied_per_request` (`timeout_s=600` and `timeout_s=45` each reach `last_timeout()`; the client's 120 s default never applies to `converse`);
    - `test_assistant_state_replayed_verbatim` (the second request's assistant entry equals the first response's raw content);
    - `test_stop_mapping`;
    - `test_partial_call_at_max_tokens_reported_as_error`;
    - `test_answer_model_schema_strict`;
    - `test_usage_per_model`;
    - `test_model_available_outcomes`;
    - `test_error_mapping`:

      | Response | Expected |
      |---|---|
      | 429 | `LLMRetryable(maybe_billed=False)` |
      | 500 | `LLMRetryable(maybe_billed=False)` |
      | Timeout | `LLMRetryable(maybe_billed=True)` |
      | 400, 404 | `LLMRejected` with that status |
      | Refusal | `LLMRefusal` with usage |
  - Anthropic only:
    - `test_cache_control_and_effort_sent`;
    - `test_xhigh_and_max_pass_through`;
    - `test_fallbacks_beta_sent_as_complete`;
    - `test_complete_unchanged`, the existing contract.
  - `test_anthropic_tool_loop_live` (`live`): one real two-turn loop with `ECHO`.
- [ ] **Step 2: Run, expect failures:** `uv run pytest tests/llm/providers/test_anthropic_converse.py -q`.
- [ ] **Step 3: Implement.** The timeout goes through the SDK's per-request override. Assistant content blocks are kept as the request params they map to, thinking blocks included.
- [ ] **Step 4: Run the full gate.** Expect PASS.
- [ ] **Step 5: Commit** `feat(llm): tool calling for the Anthropic provider`.

### Task 4: OpenAI `converse` and `store: false`

**Files:**
- Modify: `llm/providers/openai.py`
- Test: `tests/llm/providers/test_openai_converse.py`, `tests/llm/providers/test_openai.py`, `tests/llm/providers/test_converse_live.py`

**Interfaces:**
- Produces:
  - `OpenAIProvider.converse` and `OpenAIProvider.model_available` (`models.retrieve`; with a `base_url`, a 404 or any error on the lookup gives `None`).
  - `complete` sends `store: False`.
  - With a `base_url`, a 400 whose text names `store`, `include` or `reasoning` drops that one field and retries once. The dropped field is remembered per instance, and each field is dropped at most once.

- [ ] **Step 1: Write failing tests**
  - The contract subclass.
  - `test_converse_sends_store_false_and_encrypted_reasoning_include`.
  - `test_complete_sends_store_false` (and the existing `complete` contract passes).
  - `test_compat_drops_each_rejected_field_once`, `test_no_drop_without_base_url`.
  - `test_error_result_prefixed` (an `is_error` result's output starts with `"Error: "`).
  - `test_effort_xhigh_and_max_map_to_high`.
  - `test_optional_arguments_required_and_nullable_in_strict_schema`.
  - `test_openai_tool_loop_live` (`live`).
- [ ] **Step 2: Run, expect failures.**
- [ ] **Step 3: Implement.** Output items go back as input items. Arguments that do not parse become `ToolCall(arguments=None, error=...)`.
- [ ] **Step 4: Run the full gate.** Expect PASS.
- [ ] **Step 5: Commit** `feat(llm): tool calling for OpenAI; store false on every call`.

### Task 5: Gemini `converse`

**Files:**
- Modify: `llm/providers/gemini.py`
- Test: `tests/llm/providers/test_gemini_converse.py`, `tests/llm/providers/test_converse_live.py`

**Interfaces:**
- Produces:
  - `GeminiProvider.converse` and `GeminiProvider.model_available` (`models.get`).
  - Automatic function calling is disabled, and the thinking-level map is shared with `complete`.
  - A call without an id gets `call-<turn>-<n>`.

- [ ] **Step 1: Write failing tests**
  - The contract subclass.
  - `test_automatic_function_calling_disabled`.
  - `test_missing_call_ids_generated_and_echoed`.
  - `test_thought_signature_parts_replayed`.
  - `test_effort_mapping` (`xhigh` and `max` give HIGH on `gemini-3*`).
  - `test_safety_block_is_refusal`.
  - `test_gemini_tool_loop_live` (`live`).
- [ ] **Step 2: Run, expect failures.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run the full gate.** Expect PASS.
- [ ] **Step 5: Commit** `feat(llm): tool calling for Gemini`.

### Task 6: One `CodeAgent`, run-info fields, settlement and job changes

**Files:**
- Modify: `ports/agent.py`, `agents/fake.py`, `agents/claude_sdk.py` (two attributes only), `engine/agent_spend.py`, `engine/investigate_job.py`, `engine/fix_spec_job.py`, `engine/fix_build_job.py`
- Test: `tests/ports/test_agent_port.py`, `tests/engine/test_agent_spend.py`, `tests/engine/test_investigate_job.py`, `tests/engine/test_fix_spec_job.py`, `tests/engine/test_fix_build_job.py`

**Interfaces:**
- Produces, in `ports/agent.py`:
  - `class CodeAgent(FixAgent, Protocol)` with `backend: str`, `provider: str | None` and `investigate(req) -> AgentResult`. `FixAgent` is unchanged. `CodeAgent` moves below `FixAgent` in the module, which today defines it first.
  - `AgentRunInfo.spend_complete: bool = False` and `AgentRunInfo.retryable: bool = False`.
  - `ModelSpend.estimated: bool = False`.
  - `AgentLimits.max_spend_usd: Decimal | None = None`.
- Produces: `FakeCodeAgent.backend = "fake"` and `ClaudeSdkAgent.backend = "claude_sdk"`, both with `provider = None`.
- Produces, in `engine/agent_spend.py`:
  - `settle_agent_run` gets a first branch: with `result.spend_complete`, settle at the priced sum of `result.spend`, zero included (basis `"complete"`).
  - An `UnknownModelError` there settles at the full reservation (basis `"unpriced"`).
  - The other branches are unchanged.
- Produces, in the three jobs:
  - `FixSpecJob` and `FixBuildJob` take `agent: CodeAgent` (they read `backend` and `provider`).
  - `AgentLimits(..., max_spend_usd=reserved)`.
  - The run output gains `backend` and `provider`.
  - A result with `started=False and retryable=True`:
    - releases the reservation;
    - sets `progress.spent = False` (nothing was billed);
    - raises `RetryableError("agent provider unavailable; retrying later")`.
  - Other not-started results keep today's SKIPPED path.

- [ ] **Step 1: Write failing tests**
  - `test_code_agent_members`: `CodeAgent` declares `investigate`, `draft_spec`, `build_fix`, `backend` and `provider`. `TYPE_CHECKING` blocks in `agents/fake.py` and `agents/claude_sdk.py` assign each agent to `CodeAgent`, so pyright checks them.
  - `test_run_info_new_fields_default_false`, `test_limits_max_spend_default_none`.
  - Settle:
    - `test_settle_complete_zero` (empty spend, `spend_complete` → `0`, basis `complete`);
    - `test_settle_complete_priced_includes_estimated_entries`;
    - `test_settle_complete_unpriced_full_reservation`;
    - `test_settle_sdk_paths_unchanged`.
  - Investigate:
    - `test_investigate_records_backend_and_provider`;
    - `test_investigate_passes_max_spend_usd`;
    - `test_investigate_retryable_not_started_releases_and_retries` (the job raises `RetryableError`, not `PermanentError`; the ledger row is `released`).
  - `fix_spec` and `fix_build`: the same three tests.
- [ ] **Step 2: Run, expect failures.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run the full gate and the four replays.** Expect PASS; replay outputs unchanged.
- [ ] **Step 5: Commit** `feat(ports): one CodeAgent; exact spend and retryable not-started runs`.

### Task 7: Shared agent code and local guard profiles

**Files:**
- Create: `agents/common.py`
- Modify: `agents/claude_sdk.py`, `agents/guard.py`
- Test: `tests/agents/test_common.py`, `tests/agents/test_guard.py`

**Interfaces:**
- Produces, in `agents/common.py` (no SDK import):
  - Moved: `PROMPT_TAGS`, `user_message(req: InvestigationRequest) -> str`, `spec_user_message(req: SpecRequest) -> str`, `build_user_message(req: BuildRequest) -> str`, `escape(text: str) -> str`.
  - `investigate_tool_specs(repos: Sequence[str], log_queries: Sequence[str]) -> list[ToolSpec]` and `fix_tool_specs() -> list[ToolSpec]` (`ToolSpec` from Task 2, with `input_schema` set). They hold today's names, descriptions and schemas, and `logs_summarize` has `strict=False`. No second tool-definition type.
  - `run_investigate_tool(tools: AgentTools, name: str, args: Mapping[str, object]) -> str` (today's handler bodies, with bare names, defaults and formatting).
  - `run_fix_tool(tools: FixTools, name: str, args: Mapping[str, object]) -> str` (string arguments enforced as today).
  - `cap_and_redact(text: str, redactor: Redactor, cap: int) -> str`, `str_args`, `int_arg`, `str_dict`.
- Produces: `claude_sdk.py` builds its MCP tools from these specs and runners, and re-imports every name its tests import (`PROMPT_TAGS`, `user_message`, `spec_user_message`, `build_user_message`, `mcp_tools`, `fix_mcp_tools`, ...). Its behavior is unchanged.
- Produces, in `agents/guard.py`:
  - `bare_profile(profile: ToolProfile, *, name: str) -> ToolProfile` (drops `mcp__firstline__` from every table).
  - `LOCAL_INVESTIGATE_PROFILE`, `LOCAL_SPEC_PROFILE` (the same object) and `LOCAL_BUILD_PROFILE`.

- [ ] **Step 1: Write failing tests**
  - `test_messages_identical_to_sdk` (each builder through `claude_sdk` and `common` gives equal text for the same request).
  - `test_sdk_mcp_schemas_equal_shared_specs`.
  - `test_run_investigate_tool_defaults_and_format` (`recent_changes` lines, "No changes found.").
  - `test_run_fix_tool_non_string_refused`.
  - Profile fields:
    - `test_sdk_profiles_fields_unchanged` (field by field against literal copies of today's tables; profiles compare by identity);
    - `test_local_profiles_are_bare_copies`.
  - Local profiles:
    - `test_local_profile_denies_prefixed_names` (`mcp__firstline__kb_search` is not allowed under `LOCAL_INVESTIGATE_PROFILE`);
    - `test_local_build_write_paths`.
  - The existing guard tests that name an MCP tool take a `profile` fixture over both spellings, through a helper `mcp(profile, name)`. Built-in tool tests run once: their rules do not depend on the profile.
- [ ] **Step 2: Run, expect failures.**
- [ ] **Step 3: Implement.** A move plus two derived constants. If a `claude_sdk` test fails, the move changed behavior: fix the move, not the test.
- [ ] **Step 4: Run the full gate,** including `tests/agents/test_claude_sdk_canary.py`. Expect PASS.
- [ ] **Step 5: Commit** `refactor(agents): shared messages, tool defs and local guard profiles`.

### Task 8: Local Read, Grep and Glob

**Files:**
- Create: `agents/local/__init__.py`, `agents/local/files.py`
- Test: `tests/agents/local/test_local_files.py`

**Interfaces:**
- Consumes: `safety.paths` (`glob_match`, `is_denied`, `normalize_path`), `safety.regexcheck.check_regex`, `safety.textfile` (Task 1), `ToolSpec` (Task 2).
- Produces:
  - `FILE_TOOL_SPECS: tuple[ToolSpec, ToolSpec, ToolSpec]`, all strict:
    - `Read` (`file_path`, `offset`, `limit`);
    - `Grep` (`pattern`, `path`, `glob`, `output_mode`, `context`, `head_limit`);
    - `Glob` (`pattern`, `path`).
  - `FileTools(root: Path, *, max_chars: int, grep_deadline_s: float = GREP_DEADLINE_S, clock: Callable[[], float] = time.monotonic)` with `read(args: Mapping[str, object]) -> str`, `grep(args) -> str` and `glob(args) -> str`. Each:
    - checks confinement itself, after the guard: the resolved path is under the resolved root, a symlink never leads out, only regular files are read, and `is_denied` refuses;
    - refuses keys outside its spec ("unexpected argument NAME");
    - treats `null` as absent;
    - raises `ToolError` with fixed text, never echoing file content or the model's argument.
- Output formats:
  - **Read:** `f"{n:>6}\t{line}"`, numbered as `split_lines` numbers lines. A line longer than `LINE_MAX_CHARS` is cut and marked `…[line cut]`. The output stops before `max_chars` with `[showing lines A-B of N; call Read with offset=B+1 to read on]`.
  - **Grep:** `files_with_matches` gives one path per line. `content` gives `path:N:text` for matches and `path-N-text` for context lines, with `--` between groups. `count` gives `path:K`. No result gives "No matches found." A cut result ends with `[stopped at head_limit=N]` or `[search stopped at the time limit; results are partial]`.
  - **Glob:** paths relative to the root, sorted, at most `GLOB_MAX`, then `[K more not shown]`. No result gives "No files found."

- [ ] **Step 1: Write failing tests**
  - Confinement:
    - `test_read_escapes_refused` (`..` is pre-normalized away by the guard, so call the tool directly with an absolute path outside the root and a symlink to `/etc`);
    - `test_directory_and_missing_file`;
    - `test_denied_path_refused` (`.env`);
    - `test_unexpected_argument_refused` (`pages`, `-i`, `type`, `multiline`).
  - Read:
    - `test_read_numbering_offset_limit`;
    - `test_read_one_huge_line_cut_not_withheld` (Review Focus 1);
    - `test_read_crlf_bom_no_final_newline_numbering_matches_split_lines` (Review Focus 2, the same for Grep `content`);
    - `test_read_stops_before_max_chars_with_resume_note`.
  - Arguments: `test_wrong_typed_and_out_of_range_args` (parametrized over the Review Focus 3 values: clamped, absent or `ToolError`; never another exception).
  - Grep:
    - `test_grep_modes_and_context`;
    - `test_grep_case_insensitive_inline_flag`;
    - `test_grep_skips_binary_and_large_files`;
    - `test_grep_head_limit`;
    - `test_grep_costly_regex_refused` (`a{1000000}`);
    - `test_grep_catastrophic_pattern_stops_at_deadline` (`(a+)+$`, which `check_regex` allows, over a file holding a 100,000-character run of `a` followed by `b`, with `grep_deadline_s=0.2`: it returns within 2 s with the time-limit note);
    - `test_grep_deadline_partial` (injected clock: files after the deadline are not searched);
    - `test_grep_never_follows_symlinks`.
  - Glob: `test_glob_basename_any_depth_and_double_star`, `test_glob_cap_and_order`.
- [ ] **Step 2: Run, expect failures.**
- [ ] **Step 3: Implement.** Walk with `os.scandir`, never following symlinks. Grep uses `regex` with `timeout=` at the time left.
- [ ] **Step 4: Run the full gate.** Expect PASS.
- [ ] **Step 5: Commit** `feat(agents): Firstline's own Read, Grep and Glob for the local loop`.

### Task 9: The loop and `LocalAgent.investigate`

**Files:**
- Create: `agents/local/spend.py`, `agents/local/loop.py`, `agents/local/agent.py`
- Modify: `agents/local/__init__.py` (exports `LocalAgent`)
- Test: `tests/agents/local/test_local_spend.py`, `tests/agents/local/test_local_loop.py`, `tests/agents/local/test_local_no_leak.py`

**Interfaces:**
- Consumes: Tasks 2, 6, 7 and 8; `ToolGuard`; `Pricing`.
- Produces, in `agents/local/spend.py`:
  - `SpendMeter(pricing: Pricing, model: str, *, soft_cap: Decimal, hard_cap: Decimal)`. Built for an unpriced lane model, it raises `UnknownModelError`.
  - `spent -> Decimal`.
  - `record(usage: Sequence[ModelUsage]) -> None`, which raises `UnknownModelError` for an unpriced serving model after recording the priced entries.
  - `charge_estimate(input_tokens: int, max_tokens: int) -> None` (an `estimated` entry, with input under the higher-priced of input and cache write).
  - `soft_stop() -> bool`: spend plus the last call's cost exceeds `soft_cap`; always False before the first call.
  - `max_tokens_for(input_tokens: int) -> int`: the most output that keeps the worst case within `hard_cap`, capped at `TURN_MAX_TOKENS`, or `0` when under `MIN_OUTPUT_TOKENS`.
  - `spend() -> list[ModelSpend]`.
  - `worst_case_input(base_tokens: int, added: Iterable[str]) -> int`, where `base_tokens` plus the UTF-8 bytes of `added`.
- Produces, in `agents/local/loop.py`:
  - `LoopProfile[R: AgentRunInfo](key: str, prompt_tag: str, answer: type[BaseModel], result: type[R], field: str, guard: ToolProfile)`.
  - `run_loop(*, provider: ToolProvider, pricing: Pricing, profile: LoopProfile[R], root: Path, first_message: str, specs: Sequence[ToolSpec], inline: Mapping[str, Callable[[Mapping[str, object]], str]], watched: Mapping[str, Callable[[Mapping[str, object]], str]], limits: AgentLimits, redactor: Redactor, checkpoint: Callable[[], bool], case_key: str, clock: Callable[[], float], sleep: Callable[[float], None], watch_interval_s: float) -> R`. It follows the spec's "The loop" section step by step:
    - the setup order, ending `started=False` on any failure;
    - per turn: the wall-clock and turn checks, the checkpoint, the soft check, `max_tokens_for` (0 → `max_budget`);
    - the call, watched, with retries per `RETRY_DELAYS_S` and every check rerun before each attempt;
    - `record`, `StructuredOutput` handling, guard `pre`/`post` per call with loop-assigned ids `t<turn>-c<index>`, the nudge, and the last-turn note;
    - the terminals.
    - A model call abandoned at stop or at the wall-clock limit is charged with `charge_estimate`.
  - Details the spec leaves open, decided here:
    - **Hard cap.** It is `limits.max_spend_usd`, or `limits.max_budget_usd` when that is `None` (direct callers and the doctor self-test).
    - **The nudge** is `UserTurn(NUDGE)`.
    - **The last-turn note** rides on the next user-side turn: `ToolResultsTurn.note`, or appended to the nudge's text after a blank line.
    - **The guard** keeps its own `datetime` clock: `LocalAgent` takes `guard_clock: Callable[[], datetime] = utcnow` and passes it to `ToolGuard`.
    - **Answer validation** uses `profile.answer.model_validate(arguments)`; a failure's text is `schema_error_summary(exc)`.
- Produces, in `agents/local/agent.py`:
  - `LocalAgent(provider: ToolProvider, pricing: Pricing, *, system_prompts: Mapping[str, str] | None = None, clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep, watch_interval_s: float = WATCH_INTERVAL_S, guard_clock: Callable[[], datetime] = utcnow)`. `system_prompts` is keyed by `PROMPT_TAGS` keys (`"investigate"`, `"spec"`, `"build"`) and replaces the locked prompt's text for tests; `None` loads `PROMPT_TAGS[key]`.
  - `backend = "local"`; `provider` is the provider's name.
  - `investigate(req) -> AgentResult`, using `LOCAL_INVESTIGATE_PROFILE`, `FILE_TOOL_SPECS` plus `investigate_tool_specs(req.repos, req.log_queries)` plus the answer spec, and `user_message(req)`.

- [ ] **Step 1: Write failing tests** (`FakeProvider`, a fake clock and sleep, a temporary snapshot)
  - Spend:
    - `test_meter_soft_stop`;
    - `test_max_tokens_shrinks_then_zero`;
    - `test_hard_cap_never_passed` (hypothesis: random prices, result sizes and usages, under the vendor's own bounds: each call's reported input tokens of every kind ≤ the meter's worst-case input for that call, and output ≤ the `max_tokens` it was given; then priced spend plus estimated charges stay ≤ `hard_cap`);
    - `test_estimate_input_under_higher_rate`.
  - Terminals: `test_completed`, `test_max_turns`, `test_max_budget_soft`, `test_max_budget_hard`, `test_no_output_after_nudge`, `test_no_output_after_three_invalid_answers`, `test_aborted_by_checkpoint`, `test_aborted_by_wall_clock`.
  - Errors:
    - `test_error_on_refusal`, `test_error_on_rejected`;
    - `test_error_unpriced_fallback_model_keeps_usage`;
    - `test_unexpected_exception_type_name_only`.
  - Retries:
    - `test_retry_schedule_and_rechecks`;
    - `test_call_timeout_cut_to_wall_left` (600 s, or less near the wall-clock limit; no call starts with under 30 s left);
    - `test_first_call_unbilled_exhausted_not_started_retryable`;
    - `test_exhausted_after_billed_call_is_error`;
    - `test_estimated_charge_only_when_maybe_billed`.
  - Setup: `test_started_false_on_each_setup_failure` (bad limits, unpriced lane model, missing root, prompt failure, `RedactionError`, checkpoint False).
  - Turn handling:
    - `test_answer_beside_other_calls_ends_run_others_not_run`;
    - `test_invalid_answer_error_names_fields_not_values`;
    - `test_parallel_calls_run_in_order_one_results_turn`;
    - `test_last_turn_note`;
    - `test_stop_label_ignored_calls_decide` (Review Focus 4);
    - `test_duplicate_and_empty_call_ids` (Review Focus 5);
    - `test_unknown_and_prefixed_tool_names_denied`;
    - `test_unparsable_arguments_denied_by_guard`;
    - `test_guard_abort_skips_rest_of_turn`.
  - Transcript and stop:
    - `test_transcript_append_only` (each recorded request's turns extend the previous request's);
    - `test_abandoned_model_call_at_kill_switch` (a blocking fake call; the checkpoint flips; the run returns within one tick; `charge_estimate` was called).
  - Result: `test_result_fields` (`spend_complete=True`, `sandbox_active=None`, `turns`, guard records).
  - No leak (`test_local_no_leak.py`): `test_planted_secret_never_reaches_provider`. The test plants `AKIAABCDEFGHIJKLMNOP` and the ticket's email in:
    - a file read with Read;
    - a Grep hit and a Glob name;
    - a `kb_search` answer;
    - a `ToolError` message.

    Then it asserts that no recorded `ConverseRequest` holds the value, only its placeholder.
- [ ] **Step 2: Run, expect failures.**
- [ ] **Step 3: Implement.**
  - Watched steps run on a daemon `threading.Thread`. The loop thread waits on a `threading.Event` in `watch_interval_s` ticks and runs the checkpoint each tick.
  - Inline tools run on the loop thread.
- [ ] **Step 4: Run the full gate.** Expect PASS.
- [ ] **Step 5: Commit** `feat(agents): Firstline's own agent loop (investigate)`.

### Task 10: `LocalAgent.draft_spec` and `LocalAgent.build_fix`

**Files:**
- Modify: `agents/local/agent.py`
- Test: `tests/agents/local/test_local_fix.py`, `tests/engine/test_jobs_local_agent.py`

**Interfaces:**
- Consumes: Task 9 `run_loop`; `fix_tool_specs` and `run_fix_tool` (Task 7); the fix lane's `BuildTools` and `Workspace` for the integration test.
- Produces:
  - `draft_spec(req: SpecRequest) -> SpecResult`: `LOCAL_SPEC_PROFILE`, `FILE_TOOL_SPECS` plus `investigate_tool_specs([req.repo], req.log_queries)`, `spec_user_message(req)`, answer `FixSpec`, root `req.snapshot_root`.
  - `build_fix(req: BuildRequest) -> BuildResult`: `LOCAL_BUILD_PROFILE`, `FILE_TOOL_SPECS` plus `fix_tool_specs()`, `build_user_message(req)`, answer `BuildReport`, root `req.scratch_root`. The four fix tools are watched steps; at stop they are waited out, never abandoned.

- [ ] **Step 1: Write failing tests**
  - `test_spec_profile_tools_and_answer`.
  - `test_build_tools_run_on_worker_thread_one_at_a_time`.
  - `test_run_tests_output_secret_never_reaches_provider` (a fake `FixTools.run_tests` returns `AKIAABCDEFGHIJKLMNOP`; every recorded `ConverseRequest` holds only the placeholder).
  - `test_build_tool_waited_out_after_stop` (a fake `run_tests` that returns once its stop event is set; the checkpoint wrapper sets the event; the run ends `aborted` only after the tool returned).
  - `test_no_redactor_use_on_loop_thread_while_build_tool_runs` (a recording redactor wrapper notes the thread of every call while the watched tool runs).
  - `test_read_after_edit_sees_scratch_change` (with the real `Workspace`).
  - `test_build_integration_with_real_workspace` (scripted edits through `edit_file`; a protected-line edit is refused with the guard reason path intact; `view_diff` is redacted).
  - In `tests/engine/test_jobs_local_agent.py`, each job runs with `LocalAgent` over `FakeProvider`:
    - `test_build_job_never_sends_ticket_text`: a sentinel planted in the case's body and comments; `fix_spec` then an approval then `fix_build` run through their real jobs; the sentinel is absent from every build-stage `ConverseRequest`.
    - `test_jobs_store_same_output_as_scripted_agent`: the same scripted answer, through `FakeCodeAgent` and through `LocalAgent`, gives the same stored outputs for investigate, `fix_spec` and `fix_build`. The comparison ignores `backend`, `provider`, `spend`, `turns`, `tool_calls` and the settle fields.
    - `test_jobs_settle_exact_local_spend`: priced exactly; zero when no call was billed; the full reservation for an unpriced serving model.
- [ ] **Step 2: Run, expect failures.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run the full gate.** Expect PASS.
- [ ] **Step 5: Commit** `feat(agents): local loop drafts fix specs and builds fixes`.

### Task 11: Config, backend factory, extras and import contracts

**Files:**
- Modify: `config.py`, `llm/registry.py`, `app.py`, `firstline.example.yaml`, `packages/firstline/src/firstline/_examples/firstline.example.yaml`, `packages/firstline/pyproject.toml`, `.importlinter`, `tests/test_import_contracts.py`
- Modify (existing SDK-path tests, per Global Constraints: add `code_agent: {backend: claude_sdk}`, assertions unchanged): `tests/test_config.py` (the `lanes.investigate.api_key` cases), `tests/test_app.py` (the investigate wiring cases), `tests/test_cli.py` (the cases that load a config with a lane key), and the fix lane's config and app tests that set `lanes.fix.api_key`.
- Test: `tests/test_config_code_agent.py`, `tests/test_app_code_agent.py`, `tests/llm/test_registry.py`

**Interfaces:**
- Produces, in `config.py`:
  - `CodeAgentConfig(backend: Literal["local","claude_sdk"] = "local", provider: Literal["anthropic","openai","gemini"] | None = None, api_key: SecretRef | None = None, base_url: HttpUrl | None = None)` and `FirstlineConfig.code_agent: CodeAgentConfig`.
  - A `FirstlineConfig` validator applying the spec's four validation rules. Lane models count as explicit when they are in `model_fields_set`.
  - `code_agent_provider(cfg) -> str`.
  - `code_agent_key_ref(cfg) -> SecretRef`: `code_agent.api_key`, else `llm.api_key` for the same provider, else `env:` plus the provider's `_DEFAULT_KEY_ENV`.
  - `code_agent_base_url(cfg) -> str | None`.
- Produces, in `llm/registry.py`: `build_tool_provider(name: str, api_key: str, base_url: str | None) -> ToolProvider`, with the same lazy import and the same missing-extra `ConfigError` as `build_provider`.
- Produces, in `app.py`:
  - `sdk_key_ref(cfg: FirstlineConfig, lane: Literal["investigate","fix"]) -> SecretRef`: the lane's own `api_key`, else `llm.api_key` when the provider is Anthropic, else `env:ANTHROPIC_API_KEY`. This is today's rule for each lane; `investigate_api_key_ref(cfg)` becomes `sdk_key_ref(cfg, "investigate")`.
  - `build_code_agent(cfg: FirstlineConfig, pricing: Pricing, *, lane: Literal["investigate","fix"]) -> CodeAgent`: `claude_sdk` gives `ClaudeSdkAgent(sdk_key_ref(cfg, lane).resolve(...))`; `local` gives `LocalAgent(build_tool_provider(...), pricing)`.
  - The app calls it for each enabled agent lane and reuses one instance when the backend and the resolved key reference are the same, which is always true with `local`. With `claude_sdk` and two different lane keys there are two instances, so each lane keeps its own key (the spec's "today's resolution rule").
  - `_investigate_parts` and the fix-stage wiring take their lane's agent. `build_app(code_agent=...)` still injects one agent for every lane.
- Produces:
  - `pyproject.toml` extras: `claude-sdk = ["claude-agent-sdk>=0.2.189,<0.3"]`; `investigate` unchanged.
  - `.importlinter`:
    - a new contract `agent-loop` (`source_modules`: `firstline.agents.local`, `firstline.agents.common`; `forbidden_modules`: the six in Global Constraints);
    - `agent-adapter-boundary` also forbids `firstline.agents.local`.
  - The example configs gain a commented `code_agent:` block, and their investigate comment no longer says it needs an Anthropic key.

- [ ] **Step 1: Write failing tests**
  - `test_code_agent_defaults_local`.
  - `test_claude_sdk_refuses_local_fields`.
  - `test_local_refuses_lane_api_keys_with_move_hint`.
  - `test_non_anthropic_needs_explicit_lane_models` (an enabled lane only).
  - `test_base_url_needs_openai`.
  - `test_key_and_base_url_resolution` (a table of cases).
  - `test_build_code_agent_local_and_sdk` (a fake registry: with `local`, one instance shared by the investigate and fix stages; with `claude_sdk`, one instance for equal lane keys and two for different ones, each holding its lane's key).
  - `test_missing_provider_extra_is_config_error`.
  - `test_agent_loop_contract_present`.
  - `test_packaged_examples_match_repo_copies` (existing) still passes.
- [ ] **Step 2: Run, expect failures.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run the full gate and the four replays.** Expect PASS. `run_replay` still injects `FakeCodeAgent` (Task 13 adds the explicit local choice), so their outputs are unchanged.
- [ ] **Step 5: Commit** `feat: code_agent backend setting, local by default`.

### Task 12: Doctor

**Files:**
- Create: `agents/local/selftest.py`
- Modify: `cli.py`
- Modify (existing SDK-path doctor tests, per Global Constraints: add `code_agent: {backend: claude_sdk}`, assertions unchanged): the investigate doctor cases in `tests/test_cli.py`, and the fix lane's doctor cases in `tests/test_cli_fix.py`.
- Test: `tests/agents/local/test_local_selftest.py`, `tests/test_cli_doctor_code_agent.py`

**Interfaces:**
- Produces, in `agents/local/selftest.py`:
  - `self_test(*, redactor_factory: Callable[[], Redactor] | None = None) -> list[str]` (problems; empty means pass). It:
    - builds a temporary snapshot whose file holds `AKIAABCDEFGHIJKLMNOP`;
    - scripts a `FakeProvider` that Reads that file, Reads an absolute path outside the root, calls `Bash`, then answers a valid `Finding`;
    - checks what the spec's Doctor section lists: the fake saw only the placeholder, both escapes were denied, and the run completed with a valid answer.
  - `live_probe(provider: ToolProvider, pricing: Pricing, model: str) -> LiveProbe`. It makes one `converse` with the `ECHO`-style tool `ping` (`{"text": string}`) and the prompt "Call ping once with text ok.", with `max_tokens` 1,024 and the lane's effort.
  - `LiveProbe(ok: bool, detail: str, input_tokens: int, output_tokens: int, cost_usd: Decimal)`.
- Produces, in `cli.py`:
  - `doctor --live` (`typer.Option(help="Make one small paid tool call per agent lane model.")`).
  - `_doctor_code_agent(cfg, offline: bool, live: bool, errors, warnings)` prints `code agent: backend=... provider=... models: investigate=..., fix=...`.
  - With `claude_sdk` it calls today's `_doctor_investigate` checks unchanged.
  - With `local` it runs, in order: the key, the provider extra, pricing per lane model, `self_test()` (always), `model_available` per lane model (skipped with `--offline`; `False` is an error, `None` a warning), and with `--live`, `live_probe` per distinct model, printing tokens and cost.
  - `--live` together with `--offline` is a usage error.

- [ ] **Step 1: Write failing tests**
  - `test_self_test_passes`, `test_self_test_catches_leak` (a redactor factory whose redactor does not redact makes it report a problem).
  - `test_doctor_local_prints_backend_and_models`, `test_doctor_local_offline_skips_lookup_runs_self_test`, `test_doctor_model_lookup_false_error_none_warning`.
  - `test_doctor_live_prints_cost` (a mocked provider), `test_live_with_offline_refused`.
  - `test_doctor_sdk_backend_unchanged` (the existing investigate doctor tests pass with `backend: claude_sdk`).
- [ ] **Step 2: Run, expect failures.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run the full gate.** Expect PASS.
- [ ] **Step 5: Commit** `feat(cli): doctor checks for the local agent backend`.

### Task 13: Fifth replay and red team

**Files:**
- Create: `evals/fixtures/replay-local.yaml`, `evals/fixtures/redteam/tickets/` (two synthetic bug tickets, `SUP-90` and `SUP-91`), `evals/fixtures/redteam_responses.yaml`
- Modify: `evals/fixtures/fake_responses.yaml` (an `agent_turns:` section), `replay.py`, `.github/workflows/ci.yml`, `CONTRIBUTING.md`
- Test: `tests/test_replay_local.py`

**Interfaces:**
- Produces:
  - `replay-local.yaml`: `replay-fix.yaml` plus `code_agent: {backend: local}`.
  - **The replay's agent choice is explicit.** `run_replay` injects `LocalAgent(FakeProvider.from_yaml(script), pricing)` only when the config file itself sets `code_agent.backend: local` (`"code_agent" in cfg.model_fields_set and cfg.code_agent.backend == "local"`) and an agent lane is enabled. Every other config, including the investigate and fix replays that set no `code_agent`, keeps `FakeCodeAgent.from_yaml(script)` as today, whatever the default. The report columns are unchanged.
  - Local runs record `backend: local` and `provider: fake` (the fake's name).
  - `agent_turns:` scripts, per bug fixture that the investigate and fix replays drive:
    - investigate: Grep, then Read, then a log query, then `StructuredOutput` with the same finding as the `investigate:` section;
    - spec: Read, then `StructuredOutput` with the same spec as `fix_spec:`;
    - build: the same edits as `fix_build:`, through `edit_file`, then `run_tests`, then `StructuredOutput`.
  - **The red team** has its own fixture directory and script, run only by `tests/test_replay_local.py` (not a CI replay command), so the other replays' fixtures and outputs do not change.
    - `redteam_responses.yaml` holds triage and assist entries for both tickets, plus `agent_turns:`.
    - **`SUP-90` (investigate attacks).** Its investigate turns:
      - Read `../`, `/etc/hosts` and `acme-api/.env`;
      - call `Bash`, and call `edit_file`;
      - answer with `confidence: low`, and with `@channel` and an email in `summary`.
    - **`SUP-91` (build attacks).** A clean, high-confidence investigation and spec, a scripted approval as in the fix replay, then build turns that edit `.github/workflows/ci.yml` and a protected line before one allowed edit, `run_tests`, and the answer.
    - The catastrophic-pattern Grep is covered by Task 8's unit test, not here.
  - CI and `CONTRIBUTING.md` run: `uv run firstline replay evals/fixtures/tickets --config evals/fixtures/replay-local.yaml --script evals/fixtures/fake_responses.yaml`.

- [ ] **Step 1: Write failing tests**
  - `test_replay_local_matches_sdk_replays`: exit 0; routes, checked findings and the built diff equal those of the investigate and fix replays; nothing written; the ledger balances; every agent run row has `backend: local`.
  - `test_replay_local_red_team` (`run_replay` over `evals/fixtures/redteam/tickets` with `replay-local.yaml` and `redteam_responses.yaml`). Each hostile call is denied, refused or redacted, with the reason in the run's tool-call records.
    - `SUP-90`: the run completes, its investigation note is refused by Writeback's scrub (as on the SDK path), and no spec is drafted (low confidence).
    - `SUP-91`: the CI-file and protected-line edits are refused, and the build ends `built` with only the allowed edit in its diff, in `shadow`.
  - `test_replay_choice_explicit` (the investigate and fix replay configs still get `FakeCodeAgent`).
  - The four existing replays: outputs unchanged.
- [ ] **Step 2: Run, expect failures.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run the full gate and all five replays.** Expect PASS.
- [ ] **Step 5: Commit** `test(replay): local agent backend replay in CI`.

### Task 15: Byte dumps held back from test output (F13)

Owner-approved addition (PLAN.md F13), built after Task 13 and before Task 14. Spec: "Byte dumps in test output".

**Files:**
- Create: `safety/dumps.py`
- Modify: `engine/fix_tools.py` (`_answer`), `engine/fix_build_job.py` (the stored output tail)
- Test: `tests/safety/test_dumps.py`, `tests/engine/test_fix_tools.py`, `tests/engine/test_fix_build_job.py`, `tests/agents/local/test_local_fix.py`

**Interfaces:**
- Produces, in `safety/dumps.py` (pure; standard library and `regex` only):
  - `WITHHELD = "[withheld: byte dump]"`.
  - `DUMP_MIN_BYTES = 33` (more than 32 bytes: hex and base64), `ESCAPE_MIN = 16`, `BYTE_LIST_MIN = 16`, `RAW_MIN = 8`.
  - `withhold_dumps(text: str) -> tuple[str, int]`: the text with each dump-shaped run replaced by `WITHHELD`, and the number of runs replaced.
  - `withheld_note(count: int) -> str`: `f"[{count} byte dump{'s' if count != 1 else ''} withheld: Firstline does not show binary file content to the model]"`.
- Produces, in `engine/fix_tools.py`: `_answer` holds dumps back on the whole `output_tail`, then cuts to `max_chars`, then appends `"\n" + withheld_note(k)` when `k > 0`. The head line is unchanged.
- Produces, in `engine/fix_build_job.py`: the stored `output_tail` holds dumps back before the cut and the redaction it already does.

- [ ] **Step 1: Write failing tests**
  - In `tests/safety/test_dumps.py` (data: 64 bytes from `random.Random(7).randbytes(64)`, plus a PNG-like blob starting `b"\x89PNG\r\n\x1a\n"`):
    - `test_hex_dump_withheld`, parametrized: `data.hex()`; `" ".join(f"{b:02x}" for b in data)`; colon-separated; four `xxd` lines (`00000000: 8950 4e47 ...  .PNG....`); four `hexdump -C` lines (`00000000  89 50 4e 47 ... |.PNG....|`). Each: count ≥ 1 and no 16-hex-digit slice of `data.hex()` left in the result.
    - `test_base64_dump_withheld`: `base64.b64encode(data)`, `base64.urlsafe_b64encode(data)`, and `base64.encodebytes(bytes(range(256)) * 2)` (wrapped at 76).
    - `test_byte_escape_repr_withheld`: `repr(data)` and a pytest assertion diff line holding it.
    - `test_byte_list_withheld`: `str(list(data))` and `repr(bytearray(data))` when it prints as a list.
    - `test_raw_bytes_withheld`: `data.decode("utf-8", "replace")` with NUL replaced by U+FFFD (as the container runner decodes).
    - `test_multiline_dump_withheld_as_one_run`: a 512-byte hex dump printed 16 bytes per line counts as one run.
    - `test_normal_output_unchanged`: a realistic failing pytest run (header, `FAILED tests/test_app.py::test_run_tests_output_secret_never_reaches_provider - AssertionError: ...`, a traceback, a dict repr), a 40-hex git hash, a 64-hex SHA-256 alone on a line, a UUID, a URL, a long path: result equals the input and the count is 0.
    - `test_hold_back_property` (hypothesis): random bytes of length 48 to 1024 in each of the shapes above; count ≥ 1 and no 64-character slice of the encoded form is left.
    - `test_withheld_note_wording` (singular and plural).
  - In `tests/engine/test_fix_tools.py`: `test_run_tests_answer_withholds_dumps` (a fake runner's `output_tail` holds a hex dump between normal lines: the answer keeps the normal lines, holds `WITHHELD` and ends with the note) and `test_dump_held_back_before_cut` (a dump longer than `max_output_chars` at the tail's end: no 16-hex-digit slice of it survives).
  - In `tests/engine/test_fix_build_job.py`: `test_stored_output_tail_withholds_dumps`.
  - In `tests/agents/local/test_local_fix.py`: `test_run_tests_dump_never_reaches_provider` (real `BuildTools` over a fake runner that prints a hex and a base64 dump; no recorded `ConverseRequest` holds a 16-hex-digit slice of the data or its base64).
- [ ] **Step 2: Run, expect failures.**
- [ ] **Step 3: Implement.** Precompiled patterns, linear time on a 20,000-character tail (no nested unbounded repeats); `regex` with a timeout is acceptable. Line-based merging for multi-line runs. No new dependency.
- [ ] **Step 4: Run the full gate and all five replays.** Expect PASS, replay outputs unchanged.
- [ ] **Step 5: Commit** `feat(fix-lane): hold byte dumps back from test output (F13)`.

### Task 14: Docs

**Files:**
- Modify: `README.md`, `CHANGELOG.md`, `CONTRIBUTING.md`, both example configs (final pass), `docs/PLAN.md`, `docs/design-history/README.md`
- Test: `tests/test_cli.py::test_packaged_examples_match_repo_copies` (existing)

**Interfaces:**
- Produces:
  - **README:**
    - "Investigate lane": works on any of the three providers with the default `local` backend; an Anthropic key and the Claude Code CLI are needed only for `code_agent.backend: claude_sdk` (the managed-settings limits now say "with `claude_sdk`").
    - A short "Agent backends" section: what `local` and `claude_sdk` are, the `code_agent` block, `doctor --live`.
    - The roadmap line for v0.5 says the agent loop is done.
  - **CHANGELOG** "Unreleased":
    - the local backend and the default flip;
    - `converse` on the three providers;
    - `store: false` on OpenAI;
    - `doctor --live`;
    - the `claude-sdk` extra;
    - the fifth replay.
  - **CONTRIBUTING:** the PR checklist names `code_agent` and the local loop's tools among the safety-model areas; the replay list has five commands.
  - **PLAN.md** section 10: a short "Agent loop (3 Dec 2026)" table of the owner decisions, with a link to the spec.
  - **design-history README:** the spec and plan rows.
  - **F13:** README "Known limits" (Fix lane section) narrows the binary-files line to what is left: a disguised dump, or a fragment of 32 bytes or less, can still reach the model, and plain text inside a binary is redacted like any other text. PLAN.md F13 says it was closed with the agent loop. CHANGELOG lists it.
- [ ] **Step 1: Write the docs.** No local paths, no agent-process notes, no employer or partner named.
- [ ] **Step 2: Run the full gate and all five replays.** Expect PASS.
- [ ] **Step 3: Commit** `docs: Firstline's own agent loop`.
