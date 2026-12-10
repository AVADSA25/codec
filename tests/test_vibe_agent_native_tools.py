"""Vibe agent native tool calls (docs/VIBE-AGENT-NATIVE-TOOLS-DESIGN.md).

codec_llm.stream(tools=...) sends the schemas and yields the streamed tool_calls as one ToolCalls item at the end;
the agent turns each call into the Call a @@ block makes. A fake server stream and a scripted model: no GPU, no network.
"""
from __future__ import annotations

import json

import pytest

import codec_llm
import codec_vibe_agent as va
import codec_vibe_agent_proto as proto
import codec_vibe_projects as vp
from vibe_agent_fakes import (  # noqa: F401  (fixtures are used by name)
    ScriptedModel, agent_env, audits, cfg, end_of, make_project, run_script, scripted,
)


# ── codec_llm.stream ─────────────────────────────────────────────────────────

class _Resp:
    def __init__(self, lines, status=200):
        self.status_code, self._lines, self.text = status, lines, ""

    def iter_lines(self):
        for ln in self._lines:
            if isinstance(ln, Exception):
                raise ln
            yield ln.encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _chunk(content=None, calls=None, finish=None):
    delta = {}
    if content is not None:
        delta["content"] = content
    if calls is not None:
        delta["tool_calls"] = calls
    return "data: " + json.dumps({"choices": [{"delta": delta, "finish_reason": finish}]})


def _post(monkeypatch, lines):
    seen = {}

    def fake_post(url, json=None, headers=None, timeout=None, stream=None):
        seen["json"] = json
        return _Resp(lines)

    import requests
    monkeypatch.setattr(requests, "post", fake_post)
    return seen


SPLIT = [
    _chunk("I read the file."),
    _chunk(calls=[{"index": 0, "id": "c0", "type": "function", "function": {"name": "read_", "arguments": ""}}]),
    _chunk(calls=[{"index": 0, "function": {"name": "file", "arguments": '{"pa'}}]),
    _chunk(calls=[{"index": 0, "function": {"arguments": 'th": "app.js", '}}]),
    _chunk(calls=[{"index": 0, "function": {"arguments": '"first": 2}'}}]),
    _chunk(calls=[{"index": 1, "function": {"name": "search", "arguments": {"query": "go"}}}]),
    _chunk(calls=[{"index": 2, "function": {"name": "finish", "arguments": '{"report": '}}], finish="tool_calls"),
    "data: [DONE]",
]
TOOLS = proto.native_schemas(("read_file", "search"))


def test_stream_with_tools_sends_them_and_yields_the_calls_last(monkeypatch):
    seen = _post(monkeypatch, SPLIT)
    out = list(codec_llm.stream([{"role": "user", "content": "q"}], base_url="http://x/v1", model="m", tools=TOOLS))
    assert seen["json"]["tools"] == TOOLS
    assert out[0] == "I read the file."
    calls = out[-1]
    assert isinstance(calls, codec_llm.ToolCalls) and len(out) == 2
    assert calls[0] == {"name": "read_file", "arguments": {"path": "app.js", "first": 2},
                        "raw": '{"path": "app.js", "first": 2}'}
    assert calls[1]["name"] == "search" and calls[1]["arguments"] == {"query": "go"}
    assert calls[2]["name"] == "finish" and calls[2]["arguments"] is None and calls[2]["raw"] == '{"report": '


def test_stream_without_tools_is_unchanged(monkeypatch):
    seen = _post(monkeypatch, SPLIT)
    out = list(codec_llm.stream([{"role": "user", "content": "q"}], base_url="http://x/v1", model="m"))
    assert "tools" not in seen["json"]
    assert out == ["I read the file."]


def test_a_broken_stream_yields_no_calls(monkeypatch):
    _post(monkeypatch, SPLIT[:3] + [ConnectionError("gone")])
    out = list(codec_llm.stream([{"role": "user", "content": "q"}], base_url="http://x/v1", model="m", tools=TOOLS,
                                error_sentinel=True))
    assert out == ["I read the file.", codec_llm.STREAM_ERROR]


# ── each native call is the Call its @@ block makes ──────────────────────────

CASES = [
    ("list_files", {}, "@@ list_files"),
    ("list_files", {"path": "src/**/*.js"}, "@@ list_files 'src/**/*.js'"),
    ("read_file", {"path": "app.js"}, "@@ read_file app.js"),
    ("read_file", {"path": "my file.js", "first": 10, "last": "80"}, "@@ read_file 'my file.js' 10-80"),
    ("read_output", {"n": 3, "first": 5}, "@@ read_output 3 5-"),
    ("search", {"query": "color", "path": "css"}, "@@ search color css"),
    ("search", {"query": r"h\d+ \{", "regex": True, "count": True}, r"@@ search --regex --count 'h\d+ \{'"),
    ("search", {"query": "it's", "files": True}, "@@ search --files 'it'\"'\"'s'"),
    ("edit_file", {"path": "style.css", "search": "h1 { color: red; }\n", "replace": "h1 { color: blue; }\n"},
     "@@ edit_file style.css\n<<<<<<< SEARCH\nh1 { color: red; }\n=======\nh1 { color: blue; }\n>>>>>>> REPLACE"),
    ("write_file", {"path": "a.txt", "content": "one\ntwo\n"}, "@@ write_file a.txt\n<<<<<<< CONTENT\none\ntwo\n>>>>>>> END"),
    ("delete_file", {"path": "old.js"}, "@@ delete_file old.js"),
    ("run_check", {"command": "$ npm test\nsecond line"}, "@@ run_check\nnpm test"),
    ("ask", {"question": "Which colour?", "choices": ["Blue", "Green", 3]}, "@@ ask\nWhich colour?\n- Blue\n- Green"),
    ("ask", {"question": "Which colour?", "choices": "- Blue\n2. Green\n\n"}, "@@ ask\nWhich colour?\n- Blue\n- Green"),
    ("delegate", {"task": "Where is the heading colour set?"}, "@@ delegate\nWhere is the heading colour set?"),
    ("finish", {"report": "Made the heading blue."}, "@@ finish\nMade the heading blue."),
]


@pytest.mark.parametrize("name,args,block", CASES)
def test_each_native_call_is_the_call_its_block_makes(name, args, block):
    call, bad = proto.native_call({"name": name, "arguments": args}, "Note.")
    assert bad == "" and call.note == "Note."
    assert proto.render_call(call) == block
    parsed = proto.scan_reply(block, proto.TOOLS, final=True)
    assert parsed.state == "complete" and parsed.call.args == call.args


def test_a_playbook_call_needs_the_playbook_tool():
    allowed = proto.TOOLS + (proto.PLAYBOOK,)
    call, _ = proto.native_call({"name": "playbook", "arguments": {"name": "Review", "first": 2}}, allowed=allowed)
    assert call.args == {"name": "review", "first": 2, "last": None}
    assert proto.native_call({"name": "playbook", "arguments": {"name": "x"}})[0] is None


@pytest.mark.parametrize("item,why", [
    ({"name": "todo", "arguments": {}}, "no tool called"),
    ({"name": "rm_rf", "arguments": {}}, "no tool called"),
    ({"name": "read_file", "arguments": None, "raw": "{bad"}, "JSON object"),
    ({"name": "read_file", "arguments": {}}, "path"),
    ({"name": "read_file", "arguments": {"path": "a", "first": 9, "last": 2}}, "must not come before"),
    ({"name": "read_file", "arguments": {"path": "a", "first": True}}, "whole number"),
    ({"name": "edit_file", "arguments": {"path": "a", "search": "x"}}, "replace"),
    ({"name": "run_check", "arguments": {"command": "  "}}, "command"),
    ({"name": "read_output", "arguments": {"n": 0}}, "number of a result"),
])
def test_a_call_that_cannot_be_read_says_why(item, why):
    call, bad = proto.native_call(item)
    assert call is None and why in bad


def test_schemas_follow_the_allowed_tools():
    names = [s["function"]["name"] for s in proto.native_schemas(proto.PLAN_TOOLS + (proto.TODO,))]
    assert names == ["list_files", "read_file", "read_output", "search", "write_file", "ask", "finish"]
    assert [s["function"]["name"] for s in proto.native_schemas(("read_file",))] == ["read_file", "finish"]
    s = proto.native_schemas(("ask",))[0]["function"]
    assert s["parameters"]["required"] == ["question"]
    # a string: the server drops the whole call when an array argument is not JSON, and Qwen4 writes plain lines
    assert s["parameters"]["properties"]["choices"]["type"] == "string"


# ── a reply of several calls follows the @@ rules (P-072) ────────────────────

def _c(name, **args):
    return {"name": name, "arguments": args}


def test_reads_in_a_row_run_together_and_another_call_runs_alone():
    scan = proto.scan_native("Reading.", [_c("read_file", path="a"), _c("search", query="x"), _c("finish", report="r")])
    assert scan.call.name == "finish" and scan.dropped == 2 and scan.calls is None
    scan = proto.scan_native("Reading.", [_c("read_file", path="a"), _c("list_files")])
    assert [c.name for c in scan.calls] == ["read_file", "list_files"] and scan.note == "Reading."
    scan = proto.scan_native("", [_c("read_file", path=str(i)) for i in range(6)])
    assert len(scan.calls) == proto.MAX_READS and "At most" in scan.extra


def test_a_first_call_other_than_a_read_runs_alone():
    scan = proto.scan_native("Fixing.", [_c("edit_file", path="a", search="x", replace="y"), _c("finish")])
    assert scan.state == "complete" and scan.call.name == "edit_file" and scan.calls is None and scan.dropped == 0
    assert scan.skipped == 1


def test_the_calls_left_out_are_counted():
    scan = proto.scan_native("", [_c("read_file", path="a"), _c("write_file", path="b", content="x"),
                                  _c("write_file", path="c", content="y"), _c("finish")])
    assert scan.call.name == "write_file" and scan.dropped == 1 and scan.skipped == 2
    scan = proto.scan_native("", [_c("read_file", path="a"), _c("read_file", path="b"), _c("nope"), _c("finish")])
    assert len(scan.calls) == 2 and scan.skipped == 2 and "2 tool calls after these reads" in scan.extra
    assert proto.scan_native("", [_c("read_file", path="a"), _c("read_file", path="b")]).skipped == 0


def test_a_todo_block_in_the_text_is_still_read():
    allowed = proto.TOOLS + (proto.TODO,)
    scan = proto.scan_native("I read it.\n@@ todo\n- [ ] read\n- [ ] fix", [_c("read_file", path="a")], allowed)
    assert [i["text"] for i in scan.todo] == ["read", "fix"] and scan.note == "I read it."


# ── a whole run ──────────────────────────────────────────────────────────────

class NativeModel(ScriptedModel):
    """A ScriptedModel whose reply may be ("native", text, [calls]): the text, then the calls as one ToolCalls item."""

    def _gen(self, item):
        if not (isinstance(item, tuple) and item[0] == "native"):
            yield from super()._gen(item)
            return
        _, text, calls = item
        for i in range(0, len(text), self.chunk):
            yield text[i:i + self.chunk]
        yield codec_llm.ToolCalls({"name": n, "arguments": a, "raw": json.dumps(a)} for n, a in calls)
        yield codec_llm.StreamUsage({"prompt_tokens": 100, "completion_tokens": 20})
        self.completed += 1


@pytest.fixture
def native(monkeypatch):
    def install(replies):
        model = NativeModel(replies)
        monkeypatch.setattr(va, "_llm_stream", model)
        return model
    return install


def _run(pid, replies, install, **kw):
    from vibe_agent_fakes import wait_finished
    model = install(replies)
    return wait_finished(pid, va.start_run(pid, "Make the heading blue", **kw)["run"]), model


def test_a_run_mixes_native_calls_and_plain_blocks(native):
    pid = make_project()
    view, model = _run(pid, [
        ("native", "I look at the styles.", [("read_file", {"path": "style.css"}), ("read_file", {"path": "index.html"})]),
        "Now the edit.\n@@ edit_file style.css\n<<<<<<< SEARCH\nh1 { color: red; }\n=======\nh1 { color: green; }\n>>>>>>> REPLACE\n",
        ("native", "", [("edit_file", {"path": "style.css", "search": "h1 { color: green; }", "replace": "h1 { color: blue; }"}),
                        ("finish", {"report": "ignored, the edit runs alone"})]),
        ("native", "Done.", [("finish", {"report": "The heading is blue."})]),
    ], native)
    assert end_of(view)["status"] == "done" and end_of(view)["report"] == "The heading is blue."
    assert "h1 { color: blue; }" in vp.read_file(pid, "style.css")["content"]
    tools = [e for e in view["events"] if e["type"] == "tool"]
    assert [t["name"] for t in tools] == ["reads", "edit_file", "edit_file", "finish"]
    sent = [s["function"]["name"] for s in model.kwargs[0]["tools"]]
    assert {"read_file", "edit_file", "finish"} <= set(sent) and "todo" not in sent
    # the model's earlier steps hold its native calls as the @@ blocks they stand for
    second = model.calls[1]
    assert any(m["role"] == "assistant" and "@@ read_file style.css\n@@ read_file index.html" in m["content"] for m in second)


def test_the_model_reads_only_the_calls_that_ran_and_is_told_about_the_rest(native):
    pid = make_project()
    view, model = _run(pid, [
        ("native", "Three files.", [("write_file", {"path": "a.txt", "content": "A"}),
                                    ("write_file", {"path": "b.txt", "content": "B"}),
                                    ("finish", {"report": "wrote both"})]),
        ("native", "", [("write_file", {"path": "b.txt", "content": "B"})]),
        ("native", "", [("finish", {"report": "ok"})]),
    ], native)
    assert end_of(view)["status"] == "done" and vp.read_file(pid, "b.txt")["content"].strip() == "B"
    second = model.calls[1]
    said = [m["content"] for m in second if m["role"] == "assistant"][-1]
    assert said == "Three files.\n@@ write_file a.txt\n<<<<<<< CONTENT\nA\n>>>>>>> END"
    assert "The 2 tool calls after this one in your reply did not run" in second[-1]["content"]


def test_native_calls_are_kept_as_blocks_in_the_run_log(native):
    pid = make_project()
    view, _model = _run(pid, [("native", "Reading.", [("read_file", {"path": "app.js"})]),
                              ("native", "", [("finish", {"report": "ok"})])], native)
    log = (vp.record_dir(pid) / vp.META_DIR / va.RUNS_DIR / f"{view['run']}.jsonl").read_text()
    replies = [json.loads(ln) for ln in log.splitlines() if '"type": "reply"' in ln]
    assert replies[0]["text"] == "Reading.\n@@ read_file app.js" and replies[1]["text"] == "@@ finish\nok"


def test_a_native_call_that_cannot_be_read_is_a_format_failure(native):
    pid = make_project()
    view, _model = _run(pid, [("native", "", [("read_file", {"first": 3})]), ("native", "", [("finish", {"report": "ok"})])],
                        native)
    errors = [e for e in view["events"] if e["type"] == "result" and e["tool"] == "error"]
    assert len(errors) == 1 and "path" in errors[0]["summary"] and end_of(view)["status"] == "done"


def test_a_plan_run_sends_only_the_plan_tools(native):
    pid = make_project()
    view, model = _run(pid, [("native", "", [("finish", {"report": "1. Change the colour."})])], native, mode="plan")
    sent = [s["function"]["name"] for s in model.kwargs[0]["tools"]]
    assert sent == ["list_files", "read_file", "read_output", "search", "write_file", "ask", "finish"]


def test_a_helper_gets_only_its_own_tools(native):
    pid = make_project()
    view, model = _run(pid, [("native", "", [("delegate", {"task": "Where is the heading colour set?"})]),
                             ("native", "", [("finish", {"report": "In style.css."})]),
                             ("native", "", [("finish", {"report": "ok"})])], native)
    assert [s["function"]["name"] for s in model.kwargs[1]["tools"]] == ["list_files", "read_file", "search", "finish"]
    assert end_of(view)["status"] == "done"


def test_off_is_the_plain_format_byte_for_byte(native, cfg):
    script = ["Reading.\n@@ read_file style.css\n", "@@ finish\nok\n"]
    pid = make_project()
    _view, auto = _run(pid, list(script), native)
    cfg["vibe_agent"] = {"native_tools": "off"}
    pid2 = make_project()
    _view2, off = _run(pid2, list(script) + [("native", "", [("finish", {"report": "never read"})])], native)
    assert all("tools" not in kw for kw in off.kwargs) and all(kw.get("tools") for kw in auto.kwargs)
    assert [{k: v for k, v in kw.items() if k != "tools"} for kw in auto.kwargs] == off.kwargs
    assert auto.calls == off.calls


def test_off_ignores_tool_calls_from_the_server(native, cfg):
    cfg["vibe_agent"] = {"native_tools": "off"}
    pid = make_project()
    view, _model = _run(pid, [("native", "", [("finish", {"report": "never read"})]), "@@ finish\nplain\n"], native)
    assert end_of(view)["report"] == "plain"


def test_auto_is_off_for_a_cloud_entry_and_on_turns_it_on(native, cfg, monkeypatch):
    import codec_cloud_models as ccm
    cfg["extra_models"] = [{"id": "mimo", "label": "MiMo", "base_url": "https://api.example.com/v1",
                            "key_slot": "mimo_api_key", "price_in_per_m": 1, "price_out_per_m": 1}]
    monkeypatch.setattr(ccm, "block_message", lambda entry: None)
    pid = make_project()
    _view, model = _run(pid, ["@@ finish\nok\n"], native, model="cloud", confirm_cloud=True)
    assert "tools" not in model.kwargs[0]
    cfg["vibe_agent"] = {"native_tools": "on"}
    _view, model = _run(pid, ["@@ finish\nok\n"], native, model="cloud", confirm_cloud=True)
    assert model.kwargs[0]["tools"]


def test_settings_read_only_the_three_modes(cfg):
    assert va.settings()["native_tools"] == "auto"
    cfg["vibe_agent"] = {"native_tools": "always"}
    assert va.settings()["native_tools"] == "auto"
    cfg["vibe_agent"] = {"native_tools": "off"}
    assert va.settings()["native_tools"] == "off"
