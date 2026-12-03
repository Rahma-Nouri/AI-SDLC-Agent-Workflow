"""I16 (#92): visible Gemini calls. Fake clients raising 503 / 429 / timeout,
fake wait (conftest.py) and fake clock: no waiting and no real Gemini."""

import json
from types import SimpleNamespace

import httpx
import pytest
from google.genai import errors

import agents.gemini_call as gemini_call
from agents.agent_contracts import LlmUsage, sum_llm_usage
from agents.correction_loop import CorrectionLoopReport
from agents.gemini_call import GeminiCallError, call_gemini, call_gemini_for, make_client
from agents.orchestrator import OrchestratorAgent

# The real 429 answer of 3 Dec 2026 (shortened).
QUOTA_429 = {"error": {
    "code": 429,
    "message": "You exceeded your current quota... Please retry in 18h47m38.887739488s.",
    "status": "RESOURCE_EXHAUSTED",
    "details": [
        {"@type": "type.googleapis.com/google.rpc.QuotaFailure", "violations": [{
            "quotaMetric": "generativelanguage.googleapis.com/generate_content_free_tier_requests",
            "quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier",
            "quotaValue": "20",
        }]},
        {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "67658s"},
    ],
}}
OVERLOADED_503 = {"error": {"code": 503, "message": "This model is currently experiencing high demand.", "status": "UNAVAILABLE"}}


def api_error(code, body):
    return errors.APIError(code, body)


def answer(text="ok"):
    usage = SimpleNamespace(prompt_token_count=100, candidates_token_count=20, total_token_count=130)
    return SimpleNamespace(text=text, candidates=None, usage_metadata=usage)


class FakeClient:
    """Raises or answers in the given order; counts every request it receives."""

    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.requests = []
        self.models = SimpleNamespace(generate_content=self.generate_content)

    def generate_content(self, **kwargs):
        self.requests.append(kwargs)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


@pytest.fixture
def fake_clock(monkeypatch):
    """Every look at the clock moves it forward 2 s; a wait adds its own seconds."""
    now = [0.0]

    def clock():
        now[0] += 2.0
        return now[0]

    def wait(seconds):
        now[0] += seconds

    monkeypatch.setattr(gemini_call, "clock", clock)
    monkeypatch.setattr(gemini_call, "wait", wait)
    return now


def test_answer_records_attempts_duration_and_prints_the_time(fake_clock, capsys):
    client = FakeClient(answer())

    response, usage = call_gemini(client, model="m", contents="hi")

    assert response.text == "ok" and len(client.requests) == 1
    assert (usage.requests, usage.attempts, usage.waited_seconds, usage.error) == (1, 1, 0.0, None)
    assert usage.duration_seconds == 2.0 and usage.total_tokens == 130
    assert "Gemini answered in 2.0 s (1 attempt)." in capsys.readouterr().out


@pytest.mark.parametrize("failure, kind", [
    (api_error(503, OVERLOADED_503), "503"),
    (api_error(500, {"error": {"code": 500, "message": "internal"}}), "500"),
    (api_error(504, {"error": {"code": 504, "message": "deadline"}}), "504"),
    (httpx.ReadTimeout("timed out"), "timeout"),
    (httpx.ConnectError("no route"), "connection"),
])
def test_one_visible_retry_after_30_s_then_success(no_real_waiting, capsys, failure, kind):
    client = FakeClient(failure, answer())

    _response, usage = call_gemini(client, model="m", contents="hi")

    assert len(client.requests) == 2 and no_real_waiting == [30]
    assert (usage.requests, usage.attempts, usage.waited_seconds, usage.error) == (2, 2, 30, None)
    assert f"Gemini failed ({kind}, external, not an agent failure). Waiting 30 s, then one retry (attempt 2 of 2)..." in capsys.readouterr().out


def test_second_503_stops_with_an_external_failure_and_a_usage_record(no_real_waiting):
    client = FakeClient(api_error(503, OVERLOADED_503), api_error(503, OVERLOADED_503))

    with pytest.raises(GeminiCallError) as raised:
        call_gemini(client, model="m", contents="hi")

    assert len(client.requests) == 2 and no_real_waiting == [30]  # at most ONE retry
    message = str(raised.value)
    assert message.startswith("external: Gemini 503 (not an agent failure):")
    assert "2 attempts" in message and "waited 30 s" in message
    usage = raised.value.usage
    assert (usage.requests, usage.attempts, usage.waited_seconds, usage.error) == (2, 2, 30, "503")
    assert usage.total_tokens is None


def test_429_is_never_retried_and_names_the_quota_and_reset_time(no_real_waiting):
    client = FakeClient(api_error(429, QUOTA_429), answer())

    with pytest.raises(GeminiCallError) as raised:
        call_gemini(client, model="m", contents="hi")

    assert len(client.requests) == 1 and no_real_waiting == []  # nothing else was sent
    message = str(raised.value)
    assert message.startswith("external: Gemini 429 (not an agent failure): the daily free-tier quota (20 requests) is used up.")
    assert "It resets in about 18 h 48 min (about " in message and "No retry was sent (1 attempt" in message
    assert raised.value.usage.error == "429" and raised.value.usage.attempts == 1


def test_429_reset_time_from_the_message_when_retry_info_is_missing():
    body = {"error": {"code": 429, "message": "Quota exceeded. Please retry in 42.5s.", "status": "RESOURCE_EXHAUSTED"}}

    with pytest.raises(GeminiCallError) as raised:
        call_gemini(FakeClient(api_error(429, body)), model="m", contents="hi")

    assert "(not an agent failure): the quota is used up." in str(raised.value)
    assert "It resets in about 0 h 1 min" in str(raised.value)


def test_per_minute_quota_is_named_as_such():
    body = json.loads(json.dumps(QUOTA_429).replace("PerDay", "PerMinute"))

    with pytest.raises(GeminiCallError) as raised:
        call_gemini(FakeClient(api_error(429, body)), model="m", contents="hi")

    assert "the per-minute free-tier quota (20 requests)" in str(raised.value)


def test_other_errors_are_raised_unchanged_without_retry(no_real_waiting):
    bad_request = api_error(400, {"error": {"code": 400, "message": "bad schema"}})
    client = FakeClient(bad_request)

    with pytest.raises(errors.APIError) as raised:
        call_gemini(client, model="m", contents="hi")

    assert raised.value is bad_request and len(client.requests) == 1 and no_real_waiting == []


def test_ctrl_c_is_not_swallowed_during_the_request():
    client = FakeClient(KeyboardInterrupt())

    with pytest.raises(KeyboardInterrupt):
        call_gemini(client, model="m", contents="hi")


def test_ctrl_c_during_the_wait_stops_the_run(monkeypatch):
    def interrupted(_seconds):
        raise KeyboardInterrupt

    monkeypatch.setattr(gemini_call, "wait", interrupted)
    client = FakeClient(api_error(503, OVERLOADED_503), answer())

    with pytest.raises(KeyboardInterrupt):
        call_gemini(client, model="m", contents="hi")
    assert len(client.requests) == 1  # no retry after Ctrl+C


def test_failed_call_usage_is_kept_on_the_agent():
    agent = SimpleNamespace(client=FakeClient(api_error(429, QUOTA_429)), last_llm_usage="old")

    with pytest.raises(GeminiCallError):
        call_gemini_for(agent, model="m", contents="hi")

    assert isinstance(agent.last_llm_usage, LlmUsage) and agent.last_llm_usage.error == "429"


def test_make_client_turns_library_retries_off_and_sets_a_300_s_timeout():
    client = make_client("test-key")  # no request is sent

    options = client._api_client._http_options
    assert options.timeout == 300_000
    assert options.retry_options.attempts == 1


def test_old_usage_records_stay_valid_and_sums_keep_the_new_fields():
    old = LlmUsage.model_validate({"requests": 1, "prompt_tokens": 10, "output_tokens": 2, "total_tokens": 12})
    assert old.attempts is None and old.duration_seconds is None and old.error is None

    failed = LlmUsage(requests=2, prompt_tokens=None, output_tokens=None, total_tokens=None,
                      attempts=2, duration_seconds=33.5, waited_seconds=30, error="503")
    ok = LlmUsage(requests=1, prompt_tokens=10, output_tokens=2, total_tokens=12, attempts=1, duration_seconds=40.0, waited_seconds=0)
    total = sum_llm_usage([failed, ok])
    assert (total.requests, total.attempts, total.duration_seconds, total.waited_seconds, total.error) == (3, 3, 73.5, 30, "503")
    assert sum_llm_usage([old]).duration_seconds is None


def test_orchestrator_makes_one_request_and_no_own_retry_loop(no_real_waiting):
    orchestrator = OrchestratorAgent.__new__(OrchestratorAgent)
    orchestrator.client = FakeClient(api_error(429, QUOTA_429))
    orchestrator.model = "m"

    with pytest.raises(GeminiCallError):
        orchestrator._generate_text("plan please")

    assert len(orchestrator.client.requests) == 1 and no_real_waiting == []


def test_correction_loop_report_accepts_a_failed_call_usage():
    usage = LlmUsage(requests=1, prompt_tokens=None, output_tokens=None, total_tokens=None, attempts=1,
                     duration_seconds=0.4, waited_seconds=0, error="429")
    report = CorrectionLoopReport(
        task_id="T2", branch="agent/T2-attempt-2", tests_generated=[], tests_run=[], runs=[], fix_attempts=[],
        final_result="failed", decision="needs_revision", llm_usage=usage,
    )
    assert json.loads(report.model_dump_json())["llm_usage"]["error"] == "429"


@pytest.mark.skipif(__import__("shutil").which("git") is None, reason="git is not installed")
def test_frontend_patch_reports_503_as_external_and_creates_no_branch(tmp_path, monkeypatch, capsys, no_real_waiting):
    import main as workflow_main
    from agents.frontend_developer import FrontendDeveloperAgent
    from agents.pilot_git_agent import PilotGitAgent
    from test_frontend_agent import GateOrchestrator, branches, make_frontend_repo

    monkeypatch.setattr(workflow_main, "review_and_approve_architecture",
                        lambda orchestrator, **_: orchestrator.workflow_state.update(architecture_approved=True) or True)
    repo = make_frontend_repo(tmp_path)
    client = FakeClient(api_error(503, OVERLOADED_503), api_error(503, OVERLOADED_503))
    agent = FrontendDeveloperAgent(client=client, model="test-model")

    outcome = workflow_main.run_frontend_patch(repo, GateOrchestrator(), "T7", agent=agent, git_agent=PilotGitAgent(repo))

    assert outcome is None and branches(repo) == ""
    assert len(client.requests) == 2 and no_real_waiting == [30]
    output = capsys.readouterr().out
    assert "Frontend patch generation failed: external: Gemini 503 (not an agent failure)" in output
    assert agent.last_llm_usage.error == "503" and agent.last_llm_usage.attempts == 2
