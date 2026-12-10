# Vibe agent: native tool calls

Status: built on branch `worktree-agent-a4a49b4eefbf7deae`. Owner's word (10 Dec 2026), on item 1 of
docs/QWEN4-SWITCH-DESIGN.md: "make sure I can use it on codec and this should be our default model now".

## What was wrong

Qwen4-35B-A3B was trained on native tool calls. Given only CODEC's `@@` text format it often writes no tool block
and narrates the whole job as if its tools had run, writes its own `<tool_call><function=...>` format, or keeps
writing after a block and invents the results. Eval `--bar` on Qwen4: 9/12, 25 format failures, NO-GO
(docs/QWEN4-SWITCH-DESIGN.md, Results). A parser for its own XML format alone changed nothing.

An experiment that sent the agent's tools as native `tools` schemas and turned the server's streamed `tool_calls`
back into `@@` blocks before the existing parser scored 12/12, 11 first try, GO (429 s, 8 format failures).

## What changes

1. **`codec_llm.stream(..., tools=None)`.** When `tools` is given it goes into the payload as `tools`; the
   `delta.tool_calls` pieces (name and arguments may each be split across chunks, arguments may be a string or an
   object) are put together by index and, when the stream ends without an error, yielded once after every text
   delta as a `ToolCalls` list: `{"name", "arguments": dict | None, "raw"}` per call (`arguments` None when the JSON
   did not parse). Without `tools` the payload and the items yielded are exactly as before, so no other caller
   changes. `astream` and `call` are not touched.
2. **`codec_vibe_agent_proto`:**
   - `native_schemas(allowed)`: the allowed tools as OpenAI function schemas, same names as the `@@` tools, in the
     prompt's order, `finish` always; `todo` is never a tool (it stays a text block).
   - `native_call(item)`: one call to the same `Call` the `@@` parser makes for the same block (same argument
     shapes: `folder`, `path` + `first`/`last`, `n`, `pattern` + `path` + `regex` + `mode`, `pairs`, `content`,
     `command` (first line, `$ ` and backticks taken off), `question` + `choices`, `task`, `report`), or the reason it
     cannot be read. A trailing newline of `search`, `replace` and `content` is dropped, as a block body cannot hold
     one.
   - `scan_native(text, calls)`: the same rules as a reply of blocks. Reading calls in a row run together (at most
     `MAX_READS`, P-072); another kind of call runs alone and the reads before it are dropped (as `_more_reads`);
     calls after it are left out and counted in `Scan.skipped`. A `@@ todo` block in the text is still read (P-046).
   - `ask`'s `choices` is a string, one answer per line (a list is read too). Found in the first live eval: Qwen4
     writes the answers as plain lines, and when an `array` argument is not JSON the server (mlx-vlm qwen3_coder
     parser) drops the whole call with `tool_call_parse_error`, so the agent never asked (task 9 failed both tries).
   - `render_call` / `render_native`: a call written back as the `@@` block it stands for.
3. **`codec_vibe_agent`:** `Run._native` is decided when the run is made: `config.json:vibe_agent.native_tools`
   `on` or `off`, or `auto` (default) = on for the local model, off for a cloud entry (P-073 keeps the plain format
   there). Each model call sends `proto.native_schemas` of the tools that call may use: the run's `allowed` (plan
   mode, a request's tools list and a playbook narrow it), or the helper's `_helper_tools()` for a delegate step.
   At the end of the stream the calls are kept on the reply and written into `reply.text` as `@@` blocks after the
   model's own text, so the run log's `reply` events, the model's earlier steps, the page's live text and Continue
   (which rebuilds turns from the `reply` events) all hold the plain format. `Run._scan` reads the calls with
   `scan_native` when there are any, else the text with `scan_reply` as before. When some calls of a reply did not
   run, the reply's text for the model's later steps keeps only the blocks that ran, and the result says how many
   calls after it did not run (`_skipped_note`). Found in the first live eval: Qwen4 sends several writes and a
   finish in one reply; it read all of them back as if they had run and reported work that was never done (task 1).
   The `@@` path does not need this: it stops reading the stream after the first block. Everything after the scan
   (permissions, refusals, hooks, the sandbox, approvals, checkpoints, the audit lines) is unchanged.
4. **Settings.** `native_tools` in `DEFAULTS` (`auto`) and `NATIVE_MODES`; `settings()` takes only one of the three
   values; `routes/config.py` validates it in the `vibe_agent` block; Settings > Vibe shows it as a select. A
   project's own `agent` block cannot change it.

The system prompt is unchanged: it still describes the `@@` format, and a model that writes blocks in text is read
as before. With `off`, or on a cloud entry under `auto`, the request has no `tools` key and a `ToolCalls` item is
ignored, so every request is byte for byte what it was.

## Not done

- `auto` does not ask the server whether it has a tool parser (mlx-vlm 0.8.4 reports `loaded_tool_parser` in
  `/health`); it is on for any local model. A local model whose server ignores `tools` keeps working through the
  text path.
- Results still go back as `[RESULT ...]` text in a user message, not as `role: tool` messages.

## Tests

`tests/test_vibe_agent_native_tools.py`: a fake SSE stream with tool calls split across chunks (and one with an
object argument, one with broken JSON, one broken stream); every tool's conversion against the `@@` parser; reads
in a row, a call that runs alone, calls left out counted, `choices` as lines, a todo block; whole runs (one where
only the first of three calls runs and the model's next step holds only that block and the note) mixing native calls and text blocks, the run log, a
plan run's and a helper's tool lists; `off` sends the same messages and arguments as `auto` minus `tools` and
ignores tool calls; `auto` is off for a cloud entry and `on` turns it on.

## Rollback

`config.json:vibe_agent.native_tools = "off"` (no restart: read when a run is made), or revert the PR.
