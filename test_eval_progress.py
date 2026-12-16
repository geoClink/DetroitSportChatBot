"""Tests for resuming the eval. A fake HTTP transport stands in for Groq."""

import json
from pathlib import Path

import httpx
import pytest
from groq import Groq

import eval as bot_eval
from eval_progress import EvalProgress

TOTAL_CASES = len(bot_eval.TEST_CASES)


@pytest.fixture
def fake_groq(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    """Point eval.py at temp files and a fake Groq with a daily limit."""
    state = {"sent": 0, "limit": 10_000}

    def respond(request: httpx.Request) -> httpx.Response:
        if state["sent"] >= state["limit"]:
            return httpx.Response(429, json={"error": {"message": "daily limit"}})
        state["sent"] += 1
        message = {"role": "assistant", "content": "PASS - fine"}
        choice = {"index": 0, "finish_reason": "stop", "message": message}
        return httpx.Response(
            200, json={"id": "1", "object": "chat.completion", "created": 1, "model": "fake", "choices": [choice]}
        )

    def build_fake_client(progress: EvalProgress) -> Groq:
        hooks = {"request": [lambda request: progress.record_request()]}
        http_client = httpx.Client(transport=httpx.MockTransport(respond), event_hooks=hooks)
        return Groq(api_key="fake", http_client=http_client, max_retries=0)

    monkeypatch.setattr(bot_eval, "build_client", build_fake_client)
    monkeypatch.setattr(bot_eval, "PROGRESS_PATH", tmp_path / "progress.json")
    monkeypatch.setattr(bot_eval, "RESULTS_PATH", tmp_path / "results.json")
    monkeypatch.setattr(bot_eval, "DAILY_REQUEST_BUDGET", 70)
    return state


def age_saved_requests() -> None:
    """Pretend the saved requests were sent more than a day ago."""
    saved = json.loads(bot_eval.PROGRESS_PATH.read_text())
    saved["request_times"] = [sent_at - 90_000 for sent_at in saved["request_times"]]
    bot_eval.PROGRESS_PATH.write_text(json.dumps(saved))


def test_stops_at_budget_then_resumes_next_day(fake_groq: dict) -> None:
    bot_eval.main()
    sent_on_first_day = fake_groq["sent"]
    assert 60 < sent_on_first_day <= 70
    assert not bot_eval.RESULTS_PATH.exists()

    # Running again the same day must not send anything
    bot_eval.main()
    assert fake_groq["sent"] == sent_on_first_day

    age_saved_requests()
    bot_eval.main()
    summary = json.loads(bot_eval.RESULTS_PATH.read_text())
    assert summary["total_cases"] == TOTAL_CASES
    # Three requests per case in total means no case was graded twice
    assert fake_groq["sent"] == TOTAL_CASES * 3


def test_rate_limit_keeps_finished_cases(fake_groq: dict) -> None:
    fake_groq["limit"] = 10
    bot_eval.main()
    saved = json.loads(bot_eval.PROGRESS_PATH.read_text())
    assert len(saved["results"]) == 3
    assert len(saved["request_times"]) == 11  # the refused request counts too


def test_changed_prompt_discards_old_answers(fake_groq: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_groq["limit"] = 10
    bot_eval.main()
    monkeypatch.setattr(bot_eval, "SYSTEM_PROMPT", "a different prompt")
    progress = bot_eval.load_progress()
    assert progress.results == {}
    assert progress.discarded_count == 3
    assert progress.requests_in_last_day() == 11
