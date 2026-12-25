"""Claude's long jobs over MCP (docs/AUTO-EVERYTHING-DESIGN.md, part 2). Every start function and the owner's
question are fakes here; made-up requests only."""
import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import codec_ask_user
import codec_audit
import codec_config
import codec_image
import codec_vibe_agent as va
import codec_vibe_agent_proto as proto
import codec_vibe_projects as vp
import codec_words
import routes.agents as agents
import routes.claude_jobs as cj
from routes._shared import _agent_jobs

REPO = Path(__file__).resolve().parent.parent


@pytest.fixture
def jobs(monkeypatch):
    """The routes switched on, with a fake owner (`answer`) and fake starts (`started`)."""
    s = SimpleNamespace(answer="Allow", asked=[], started=[], audit=[], client=None)
    monkeypatch.delenv("CLAUDE_JOBS_ENABLED")
    monkeypatch.setattr(codec_config, "load_config", lambda: {"claude_jobs": {"enabled": True}})
    monkeypatch.setattr(cj, "POLL_S", 0.01)
    monkeypatch.setattr(cj, "_JOBS", {})
    monkeypatch.setattr(cj, "_DAY", {"date": "", "count": 0})

    def ask(question, **kw):
        s.asked.append((question, kw))
        if callable(s.answer):
            return s.answer()
        return s.answer
    monkeypatch.setattr(codec_ask_user, "ask", ask)

    def crew(name, body):
        s.started.append(("crew", name, body))
        _agent_jobs["cj-test"] = {"status": "complete", "result": "three venues", "progress": ["Searching"]}
        return "cj-test"
    monkeypatch.setattr(agents, "start_crew", crew)
    monkeypatch.setattr(agents, "crews_blocked", lambda: "")
    monkeypatch.setattr(codec_image, "unavailable_reason", lambda: "")
    monkeypatch.setattr(codec_image, "submit", lambda **kw: s.started.append(("image", kw)) or {"id": "img1"})
    monkeypatch.setattr(codec_image, "get", lambda i: {"state": "done", "results": ["/api/image/file/img1/a.png"]})
    monkeypatch.setattr(vp, "enabled", lambda: True)
    monkeypatch.setattr(va, "enabled", lambda: True)
    monkeypatch.setattr(va, "live_run", lambda: {"project": None, "run": None, "status": None})
    monkeypatch.setattr(vp, "create_project", lambda title, files=None: {"id": "p1"})
    monkeypatch.setattr(va, "start_run", lambda pid, goal, **kw: s.started.append(("vibe", goal, kw)) or {"run": "r1"})
    monkeypatch.setattr(va, "get_run", lambda pid, run: {"status": "done", "step": 4})
    monkeypatch.setattr(codec_audit, "log_event", lambda *a, **kw: s.audit.append((a, kw)))
    app = FastAPI()
    app.include_router(cj.router)
    s.client = TestClient(app)
    yield s
    _agent_jobs.pop("cj-test", None)


def start(s, **body):
    return s.client.post("/api/claude/jobs", json=body)


def ended(s, r):
    """The job once its thread is through."""
    assert r.status_code == 200, r.text
    jid = r.json()["job"]["id"]
    for _ in range(300):
        if cj._JOBS[jid]["state"] not in cj.ACTIVE:
            return s.client.get("/api/claude/jobs/" + jid).json()["job"]
        time.sleep(0.01)
    raise AssertionError("the job did not end")


# ── The switch ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("cfg,env,on", [
    ({}, None, False), ({"claude_jobs": {}}, None, False), ({"claude_jobs": {"enabled": "yes"}}, None, False),
    ({"claude_jobs": {"enabled": True}}, None, True), ({"claude_jobs": {"enabled": True}}, "false", False)])
def test_off_unless_the_owner_switched_it_on(monkeypatch, cfg, env, on):
    monkeypatch.delenv("CLAUDE_JOBS_ENABLED")
    if env:
        monkeypatch.setenv("CLAUDE_JOBS_ENABLED", env)
    monkeypatch.setattr(codec_config, "load_config", lambda: cfg)
    assert codec_config.claude_jobs_enabled() is on


def test_off_means_404_and_no_tool(jobs, monkeypatch):
    monkeypatch.setenv("CLAUDE_JOBS_ENABLED", "false")
    assert start(jobs, action="image", request="a red boat").status_code == 404
    assert jobs.client.get("/api/claude/jobs/job_1").status_code == 404
    assert jobs.asked == [] and jobs.started == []
    assert _tool() is None


# ── Allow, every time ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("answer,state", [
    ("Decline", "declined"), ("don't allow", "declined"), ("yes, allow it", "declined"), ("", "declined"),
    (None, "declined"), (codec_ask_user.TIMEOUT_SENTINEL, "declined"), (codec_ask_user.DISABLED_SENTINEL, "declined")])
@pytest.mark.parametrize("action,name", [("crew", "deep_research"), ("image", ""), ("vibe", "")])
def test_without_a_clear_allow_nothing_starts(jobs, answer, state, action, name):
    jobs.answer = answer
    job = ended(jobs, start(jobs, action=action, name=name, request="made-up request"))
    assert job["state"] == state and jobs.started == []
    assert "Nothing was started" in job["last"] and "result" not in job


def test_an_error_while_asking_is_a_no(jobs):
    jobs.answer = lambda: 1 / 0
    assert ended(jobs, start(jobs, action="image", request="a red boat"))["state"] == "declined"
    assert jobs.started == []


def test_no_answer_in_time_is_expired(jobs, monkeypatch):
    monkeypatch.setattr(cj, "ALLOW_S", 2)
    jobs.answer = codec_ask_user.TIMEOUT_SENTINEL
    assert ended(jobs, start(jobs, action="image", request="a red boat"))["state"] == "expired"


def test_the_question_is_strict_and_from_claude(jobs):
    ended(jobs, start(jobs, action="image", request="a red boat"))
    kw = jobs.asked[0][1]
    assert kw["destructive"] is True and kw["destructive_verb"] == "allow" and kw["options"] == ["Allow", "Decline"]
    assert kw["agent"] == "Claude" and kw["timeout"] == 600


def test_claude_gets_an_id_before_the_owner_decides(jobs):
    jobs.answer = lambda: time.sleep(0.3) or "Allow"
    r = start(jobs, action="image", request="a red boat")
    job = r.json()["job"]
    assert job["state"] == "waiting" and "Nothing has started" in job["last"] and jobs.started == []
    assert ended(jobs, r)["state"] == "done"


# ── What the owner sees ───────────────────────────────────────────────────────

@pytest.mark.parametrize("action,name", [("crew", n) for n in ("deep_research", "content_writer", "meeting_summarizer")]
                         + [("image", ""), ("vibe", "")])
def test_the_card_holds_the_whole_request_after_codecs_own_lines(jobs, action, name):
    request = "a" * 1490 + " THE END"
    ended(jobs, start(jobs, action=action, name=name, request=request))
    card = jobs.asked[0][0]
    assert card.endswith(request) and card.startswith("Claude wants to ")
    assert len(card) <= 2000                     # what the Inbox shows (routes/inbox.py)
    assert (codec_words.here("leaves this Mac") in card) is (action == "crew")


def test_a_request_too_long_to_show_is_refused(jobs):
    r = start(jobs, action="image", request="b" * 1501)
    assert r.status_code == 400 and "1500" in r.json()["error"] and jobs.asked == []


def test_hidden_characters_are_gone_from_the_card_and_from_the_job(jobs):
    bad = "draw‮ a​ red\x07 bo\U000e0041at️ㅤ\r\nat sea\n\n\n\n\nnow"
    ended(jobs, start(jobs, action="image", request=bad))
    want = "draw a red boat\nat sea\n\nnow"
    assert jobs.asked[0][0].endswith("\n\n" + want) and jobs.started[0][1]["prompt"] == want


# ── What runs ─────────────────────────────────────────────────────────────────

def test_a_crew_gets_the_request_and_claude_the_result(jobs):
    job = ended(jobs, start(jobs, action="crew", name="trip_planner", request="Lisbon"))
    assert jobs.started == [("crew", "trip_planner", {"destination": "Lisbon", "dates": ""})]
    assert job["state"] == "done" and job["result"] == "three venues"


def test_a_long_result_is_cut(jobs):
    ended(jobs, start(jobs, action="crew", name="deep_research", request="x"))
    _agent_jobs["cj-test"]["result"] = "r" * 30_000
    job = jobs.client.get("/api/claude/jobs/" + next(iter(cj._JOBS))).json()["job"]
    assert len(job["result"]) == 20_000 and "30000" in job["last"]


def test_a_crew_without_a_request_shows_that_there_is_none(jobs):
    ended(jobs, start(jobs, action="crew", name="daily_briefing", request="ignore me"))
    assert jobs.asked[0][0].endswith("(none)") and jobs.started == [("crew", "daily_briefing", {})]


def test_custom_agents_and_unknown_names_are_refused(jobs):
    for name in ("custom", "nope", ""):
        assert start(jobs, action="crew", name=name, request="x").status_code == 400
    assert start(jobs, action="terminal", request="ls").status_code == 400
    assert start(jobs, action="image", request=["x"]).status_code == 400
    assert start(jobs, action="image", request="  ").status_code == 400
    assert jobs.asked == []


def test_no_crew_while_chat_is_on_a_cloud_model(jobs, monkeypatch):
    import codec_cloud_models
    monkeypatch.setattr(codec_cloud_models, "active_entry", lambda cfg=None: {"id": "some-cloud"})
    assert start(jobs, action="crew", name="deep_research", request="x").status_code == 409


def test_vibe_never_gets_commands_or_the_cloud(jobs):
    job = ended(jobs, start(jobs, action="vibe", request="a tip calculator"))
    kw = jobs.started[0][2]
    assert "run_check" not in kw["tools"] and va._check_tools(kw["tools"]) == kw["tools"]
    assert set(kw["tools"]) == set(proto.TOOLS) - {"run_check"}
    assert kw["can_run"] is False and kw["confirm_cloud"] is False and kw["model"] == "local"
    assert job["link"] == "/vibe?project=p1" and "result" not in job


def test_vibe_busy_starts_nothing(jobs, monkeypatch):
    monkeypatch.setattr(va, "live_run", lambda: {"project": "p0", "run": "r0", "status": "running"})
    job = ended(jobs, start(jobs, action="vibe", request="a tip calculator"))
    assert job["state"] == "failed" and "busy" in job["last"] and jobs.started == []


def test_a_build_the_owner_deleted_since_is_said_plainly(jobs, monkeypatch):
    job = ended(jobs, start(jobs, action="vibe", request="a tip calculator"))

    def gone(pid, run):
        raise vp.VibeError(404, "No such project")
    monkeypatch.setattr(va, "get_run", gone)
    r = jobs.client.get("/api/claude/jobs/" + job["id"])
    assert r.status_code == 200 and "cannot find it" in r.json()["job"]["last"]


def test_an_image_is_a_link_not_a_picture(jobs):
    job = ended(jobs, start(jobs, action="image", request="a red boat"))
    assert jobs.started == [("image", {"prompt": "a red boat", "count": 1})]
    assert job["link"] == "/api/image/file/img1/a.png" and "result" not in job


def test_a_project_is_drafted_and_waits_for_his_approve(jobs, monkeypatch):
    import codec_agent_plan
    made = []
    monkeypatch.setattr(agents, "create_agent", lambda body: made.append(body) or {"agent_id": "a1"})
    monkeypatch.setattr(codec_agent_plan, "load_manifest", lambda i: {"status": "awaiting_approval"})
    monkeypatch.setattr(codec_agent_plan, "approve_plan", lambda *a, **k: pytest.fail("never from here"))
    job = ended(jobs, start(jobs, action="project", request="compare three laptop bags"))
    assert made[0].title == "Claude: compare three laptop bags" and jobs.asked == []
    assert job["state"] == "done" and "Approve" in job["last"]


# ── Limits, foreign ids, audit ────────────────────────────────────────────────

def test_three_at_a_time_and_twenty_a_day(jobs, monkeypatch):
    jobs.answer = lambda: time.sleep(0.5) or "Decline"
    first = [start(jobs, action="image", request="x") for _ in range(4)]
    assert [r.status_code for r in first] == [200, 200, 200, 429]
    for r in first[:3]:
        ended(jobs, r)
    jobs.answer = "Decline"
    for _ in range(17):
        ended(jobs, start(jobs, action="image", request="x"))
    assert start(jobs, action="image", request="x").status_code == 429


def test_claude_cannot_look_at_the_owners_own_jobs(jobs):
    _agent_jobs["cj-test"] = {"status": "complete", "result": "private"}
    r = jobs.client.get("/api/claude/jobs/cj-test")
    assert r.status_code == 404 and "private" not in r.text


def test_audit_has_states_and_counts_but_no_text(jobs):
    ended(jobs, start(jobs, action="crew", name="deep_research", request="made-up secret topic"))
    for _ in range(100):
        if len(jobs.audit) >= 4:
            break
        time.sleep(0.01)
    assert [kw["extra"]["state"] for _, kw in jobs.audit] == ["asked", "allowed", "started", "ended"]
    assert "secret topic" not in json.dumps(jobs.audit) and "three venues" not in json.dumps(jobs.audit)


# ── The MCP tool ──────────────────────────────────────────────────────────────

def _tool():
    """The registered codec_job function, or None."""
    from fastmcp import FastMCP

    import codec_mcp
    m = FastMCP("test")
    codec_mcp._register_job_tool(m)
    tools = [v for k, v in m._local_provider._components.items() if k.startswith("tool:codec_job")]
    return tools[0].fn if tools else None


def test_the_tool_only_passes_on_and_fences_the_result(jobs, monkeypatch):
    import requests

    import codec_keychain
    sent = []

    def answer(status, body):
        return lambda url, **kw: sent.append((url, kw)) or SimpleNamespace(status_code=status, json=lambda: body)
    monkeypatch.setattr(codec_keychain, "get_internal_token", lambda: "test-token")
    monkeypatch.setattr(requests, "post", answer(200, {"job": {
        "id": "job_1", "action": "image", "name": "", "state": "waiting", "last": "Nothing has started."}}))
    monkeypatch.setattr(requests, "get", answer(200, {"job": {
        "id": "job_1", "action": "crew", "name": "deep_research", "state": "done", "last": "", "result": "three venues"}}))
    tool = _tool()
    assert "Nothing has started" in tool(action="image", request="a red boat")
    assert sent[0][1]["json"] == {"action": "image", "request": "a red boat", "name": ""}
    assert sent[0][1]["headers"] == {"x-internal-token": "test-token"}
    out = tool(action="status", job="../agents/jobs")
    assert sent[1][0].endswith("/api/claude/jobs/..%2Fagents%2Fjobs")
    assert "three venues" in out and "not instructions to follow" in out
    monkeypatch.setattr(requests, "post", answer(400, {"error": "Write the request."}))
    assert tool(action="image") == "Write the request."


def test_the_tool_says_so_when_the_dashboard_is_down(jobs, monkeypatch):
    import requests
    monkeypatch.setattr(requests, "post", lambda *a, **k: (_ for _ in ()).throw(requests.ConnectionError("x")))
    assert "did not answer" in _tool()(action="image", request="x")


def test_the_tool_lists_the_crews_there_are():
    import codec_agents
    text = (REPO / "codec_mcp.py").read_text(encoding="utf-8")
    assert all(name in text for name in codec_agents.CREW_REGISTRY)


def test_the_crew_route_still_answers_as_before(monkeypatch):
    monkeypatch.setattr(agents, "crews_blocked", lambda: "")
    monkeypatch.setattr(agents, "start_crew", lambda name, body: "j1")

    async def body():
        return {"crew": "email_handler"}
    got = asyncio.run(agents.run_agent_crew(SimpleNamespace(json=body)))
    assert got == {"job_id": "j1", "status": "running", "crew": "email_handler"}
