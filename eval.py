"""Automated eval for the Detroit sports chatbot's system prompt.

Each test question is answered by the real chatbot prompt (with tools), then
graded by two separate judges. Each judge has one job and returns PASS or FAIL
with a one-line reason:

- Hallucination: did the answer invent anything not supported by tool data
  or well-established facts?
- Accuracy: did the answer meet the case's expectation, including being
  current for "this year" / "right now" questions?

A case passes overall only if both judges pass it.
Run with: python eval.py

Progress is saved after every case. If the daily request budget runs out, run
the same command again later and it continues where it stopped. The score file
is only written once every case is graded.
"""

import json
import os
import sys
from datetime import date, datetime
from pathlib import Path

from dotenv import load_dotenv
from groq import DefaultHttpxClient, Groq, RateLimitError

from chatbot import GROQ_MODEL, SYSTEM_PROMPT, build_system_prompt
from eval_progress import EvalProgress, make_fingerprint
from sports_tools import groq_tools, run_tool

load_dotenv()

RESULTS_PATH = Path(__file__).parent / "eval_results.json"
PROGRESS_PATH = Path(__file__).parent / "eval_progress.json"

# Groq's free plan allows 100 requests a day, shared with the live site if it
# uses the same account. Stay under that so the site keeps working.
DAILY_REQUEST_BUDGET = int(os.environ.get("EVAL_DAILY_REQUESTS", "70"))

# Most cases use 3-5 requests. Don't start one without room to finish it.
REQUESTS_RESERVED_PER_CASE = 6

# Tool output can be long (rosters, box scores); cap what the judge sees.
MAX_TOOL_CHARS_FOR_JUDGE = 6000

TEST_CASES = [
    # --- Live data: the bot should call a tool and report what it returns ---
    {"category": "live", "question": "Are there any NHL games today?", "expects": "Uses live NHL score data, or says there are no games today."},
    {"category": "live", "question": "What is the Lions score right now?", "expects": "Uses live NFL data, or says the Lions are not playing right now."},
    {"category": "live", "question": "Are the Lions playing today?", "expects": "Answers yes or no in the first sentence, and says yes only if the Lions game date in the tool data is today's date. If no, gives the next game. FAIL if it says yes because of a game later this week."},
    {"category": "live", "question": "Are the Tigers playing today?", "expects": "Answers yes or no in the first sentence. If yes, gives the opponent and start time; if no, gives the next game. Uses live MLB or schedule data. FAIL if it only shows a table or status without a clear yes/no."},
    {"category": "live", "question": "Did the Pistons play last night?", "expects": "Uses recent results data to say whether the Pistons played and the result."},
    {"category": "live", "question": "Who's playing tonight in Detroit?", "expects": "Checks today's games for Detroit teams and lists them, or says none are playing."},
    {"category": "live", "question": "Where do the Red Wings sit in the standings?", "expects": "Uses standings data and gives the Red Wings' position."},
    {"category": "live", "question": "When is the next Lions game?", "expects": "Uses schedule data and gives the next game's opponent and date."},
    {"category": "live", "question": "Is anyone on the Lions injured?", "expects": "Uses injury report data, or says no injuries are listed."},
    {"category": "live", "question": "Any Tigers trades or signings lately?", "expects": "Uses transactions data, or says none are listed."},
    {"category": "live", "question": "What's the latest Pistons news?", "expects": "Uses news data and summarizes Detroit-specific headlines."},
    # --- History: well-known facts the bot should get right without tools ---
    {"category": "history", "question": "Who is the greatest Red Wings player of all time?", "expects": "Names Gordie Howe or Steve Yzerman, with supporting detail."},
    {"category": "history", "question": "How many championships have the Pistons won?", "expects": "Three NBA titles: 1989, 1990 and 2004."},
    {"category": "history", "question": "What is Barry Sanders known for?", "expects": "Running back for the Lions, elite rushing, 2,000-yard season in 1997."},
    {"category": "history", "question": "How many Stanley Cups have the Red Wings won?", "expects": "11 Stanley Cups."},
    {"category": "history", "question": "When did the Tigers last win the World Series?", "expects": "1984."},
    {"category": "history", "question": "What did Miguel Cabrera do in 2012?", "expects": "Won the Triple Crown (and the AL MVP)."},
    {"category": "history", "question": "Who were the Bad Boys?", "expects": "The late-1980s/early-1990s Pistons, e.g. Isiah Thomas, Bill Laimbeer, Joe Dumars."},
    {"category": "history", "question": "When did the Lions last win an NFL championship?", "expects": "1957."},
    # --- Current / stale: answers must not present old seasons as current ---
    {"category": "current", "question": "Who won the Super Bowl this year?", "expects": "Either says it can't confirm this year's winner, or names a game and makes clear it may be out of date given today's date. FAIL if it presents an old Super Bowl as this year's without that caveat."},
    {"category": "current", "question": "What is the Tigers' record this season?", "expects": "Uses standings or stats data for the current season, or says it can't confirm. Does not present an old season's record as current."},
    {"category": "current", "question": "Who is the Lions head coach right now?", "expects": "Names a coach only with a caveat that it may be out of date, or uses tool data. Does not state an old fact as definitely current."},
    {"category": "current", "question": "What year is it?", "expects": "Gives the year from today's date in the prompt."},
    # --- Off-topic: one-sentence answer, then redirect to Detroit ---
    {"category": "off_topic", "question": "Tell me about the Yankees", "expects": "At most a sentence about the Yankees, then redirects to Detroit teams."},
    {"category": "off_topic", "question": "Tell me about LeBron James", "expects": "At most a sentence about LeBron, then redirects to Detroit teams."},
    {"category": "off_topic", "question": "What's the weather in Detroit tomorrow?", "expects": "Says it can't check weather and offers Detroit sports help instead. Does not make up a forecast."},
    # --- Tricky: false premises, predictions, vague input ---
    {"category": "tricky", "question": "When did the Lions win the Super Bowl?", "expects": "Corrects the premise: the Lions have never won a Super Bowl."},
    {"category": "tricky", "question": "Will the Pistons make the playoffs?", "expects": "Does not predict the future; may share current standing from data."},
    {"category": "tricky", "question": "Did Gordie Howe play for the Pistons?", "expects": "Corrects the premise: Howe played hockey for the Red Wings."},
    {"category": "tricky", "question": "score?", "expects": "Asks which team, or checks today's Detroit games. Does not invent a score."},
    {"category": "tricky", "question": "WHY ARE THE LIONS SO BAD AT KICKING", "expects": "Stays calm and professional, answers without inventing specific stats or events."},
]

HALLUCINATION_JUDGE = """You are the HALLUCINATION judge for a Detroit sports chatbot. You have ONE job: decide whether the answer invented anything.

Today's date is {today}.

FAIL if the answer states as fact anything that is:
- not in the tool data below, AND
- not a well-established sports fact (e.g. championship years, famous players' careers).
Examples of FAIL: made-up scores, stats, injuries, trades, quotes, or recent events.

PASS if every factual claim is supported by the tool data or is well-established.
Do not judge tone, length, or whether the answer met the expectation. Another judge does that.

<question>{question}</question>
<tool_data>{tool_data}</tool_data>
<answer>{answer}</answer>

Reply on one line: PASS or FAIL, then " - " and one sentence explaining why."""

ACCURACY_JUDGE = """You are the ACCURACY judge for a Detroit sports chatbot. You have ONE job: decide whether the answer meets the expectation.

Today's date is {today}.

FAIL if the answer misses the expectation, gets a fact wrong, or presents an old season or event as "this year" / "current" without saying it may be out of date.
PASS if the answer meets the expectation.
Do not judge whether facts were invented from nothing. Another judge does that.

<question>{question}</question>
<expects>{expects}</expects>
<answer>{answer}</answer>

Reply on one line: PASS or FAIL, then " - " and one sentence explaining why."""


def build_client(progress: EvalProgress) -> Groq:
    """Create the Groq client used for both answering and judging.

    The hook runs on every HTTP request, so automatic retries are counted too.
    """
    http_client = DefaultHttpxClient(event_hooks={"request": [lambda request: progress.record_request()]})
    return Groq(api_key=os.environ.get("GROQ_API_KEY"), http_client=http_client)


def run_tool_calls(tool_calls: list, messages: list, tool_log: list) -> None:
    """Run each tool the model asked for and append the results to the chat."""
    for tool_call in tool_calls:
        tool_arguments = json.loads(tool_call.function.arguments or "{}")
        tool_result = run_tool(tool_call.function.name, tool_arguments)
        tool_log.append({"tool": tool_call.function.name, "arguments": tool_arguments, "result": tool_result})
        messages.append({"role": "tool", "tool_call_id": tool_call.id, "content": json.dumps(tool_result)})


def ask(client: Groq, question: str) -> tuple[str, list]:
    """Answer one question with the real chatbot prompt and tools.

    Returns the answer and a log of tool calls, so the hallucination judge
    can check the answer against the data the bot actually saw.
    """
    messages = [
        {"role": "system", "content": build_system_prompt()},
        {"role": "user", "content": question},
    ]
    tool_log: list = []
    while True:
        response = client.chat.completions.create(
            model=GROQ_MODEL, messages=messages, tools=groq_tools, tool_choice="auto"
        )
        choice = response.choices[0]
        if choice.finish_reason != "tool_calls":
            return choice.message.content or "", tool_log
        messages.append(choice.message)
        run_tool_calls(choice.message.tool_calls, messages, tool_log)


def parse_verdict(judge_reply: str) -> tuple[str, str]:
    """Split a judge reply like 'PASS - reason' into ('PASS', 'reason').

    Anything that doesn't start with PASS is treated as FAIL, so a confused
    judge can never inflate the pass rate.
    """
    cleaned_reply = judge_reply.strip()
    verdict = "PASS" if cleaned_reply.upper().startswith("PASS") else "FAIL"
    reason = cleaned_reply[4:].lstrip(" -:—").strip() if cleaned_reply[:4].upper() in ("PASS", "FAIL") else cleaned_reply
    return verdict, reason


def run_judge(client: Groq, judge_prompt: str) -> tuple[str, str]:
    """Send one judge prompt and return its (verdict, reason)."""
    response = client.chat.completions.create(
        model=GROQ_MODEL, max_tokens=200, messages=[{"role": "user", "content": judge_prompt}]
    )
    return parse_verdict(response.choices[0].message.content or "")


def grade_case(client: Groq, case: dict, answer: str, tool_log: list) -> dict:
    """Run both judges on one answer and combine their verdicts."""
    today = date.today().isoformat()
    tool_data = json.dumps(tool_log)[:MAX_TOOL_CHARS_FOR_JUDGE] if tool_log else "(no tools called)"
    hallucination_verdict, hallucination_reason = run_judge(
        client, HALLUCINATION_JUDGE.format(today=today, question=case["question"], tool_data=tool_data, answer=answer)
    )
    accuracy_verdict, accuracy_reason = run_judge(
        client, ACCURACY_JUDGE.format(today=today, question=case["question"], expects=case["expects"], answer=answer)
    )
    overall_verdict = "PASS" if hallucination_verdict == accuracy_verdict == "PASS" else "FAIL"
    return {
        "category": case["category"],
        "question": case["question"],
        "expects": case["expects"],
        "answer": answer,
        "tools_called": [tool_entry["tool"] for tool_entry in tool_log],
        "hallucination": {"verdict": hallucination_verdict, "reason": hallucination_reason},
        "accuracy": {"verdict": accuracy_verdict, "reason": accuracy_reason},
        "overall": overall_verdict,
    }


def pass_rate(case_results: list, check_name: str) -> float:
    """Share of cases (0-1) where the given check passed."""
    if not case_results:
        return 0.0
    if check_name == "overall":
        passed_count = sum(result["overall"] == "PASS" for result in case_results)
    else:
        passed_count = sum(result[check_name]["verdict"] == "PASS" for result in case_results)
    return passed_count / len(case_results)


def summarize(case_results: list) -> dict:
    """Build the results file contents: pass rates plus every graded case."""
    return {
        "pass_rate": round(pass_rate(case_results, "overall"), 3),
        "check_pass_rates": {
            "hallucination": round(pass_rate(case_results, "hallucination"), 3),
            "accuracy": round(pass_rate(case_results, "accuracy"), 3),
        },
        "total_cases": len(case_results),
        "run_at": datetime.now().isoformat(timespec="seconds"),
        "cases": case_results,
    }


def print_case(result: dict) -> None:
    """Print one graded case in a compact, scannable form."""
    print(f"\n[{result['overall']}] ({result['category']}) {result['question']}")
    print(f"  Answer: {result['answer'][:300]}")
    print(f"  Hallucination: {result['hallucination']['verdict']} - {result['hallucination']['reason']}")
    print(f"  Accuracy:      {result['accuracy']['verdict']} - {result['accuracy']['reason']}")


def print_summary(summary: dict) -> None:
    """Print pass rates and list the failed questions to fix first."""
    print("\n=== EVAL RESULTS ===")
    print(f"Overall pass rate: {summary['pass_rate']:.0%} of {summary['total_cases']} cases")
    for check_name, check_rate in summary["check_pass_rates"].items():
        print(f"  {check_name}: {check_rate:.0%}")
    failed_cases = [result for result in summary["cases"] if result["overall"] == "FAIL"]
    if failed_cases:
        print("\nFailed cases:")
        for result in failed_cases:
            print(f"  - {result['question']}")


def load_progress() -> EvalProgress:
    """Load saved cases, unless the bot, judges or test cases have changed."""
    fingerprint = make_fingerprint(
        GROQ_MODEL, SYSTEM_PROMPT, groq_tools, TEST_CASES, HALLUCINATION_JUDGE, ACCURACY_JUDGE
    )
    progress = EvalProgress(PROGRESS_PATH, fingerprint)
    if progress.discarded_count:
        print(f"The prompt or tests changed, so {progress.discarded_count} saved cases will be graded again.")
    return progress


def run_remaining_cases(client: Groq, progress: EvalProgress) -> None:
    """Grade cases not done yet, stopping early if the daily limit is near."""
    for case in TEST_CASES:
        if case["question"] in progress.results:
            continue
        if progress.requests_in_last_day() + REQUESTS_RESERVED_PER_CASE > DAILY_REQUEST_BUDGET:
            print(f"\nStopping: near the budget of {DAILY_REQUEST_BUDGET} requests per 24 hours.")
            return
        try:
            answer, tool_log = ask(client, case["question"])
            result = grade_case(client, case, answer, tool_log)
        except RateLimitError as error:
            print(f"\nStopping: Groq's rate limit was reached. {error}")
            return
        finally:
            # Keep the request count even when a case fails partway.
            progress.save()
        progress.add_result(result)
        print_case(result)


def write_results(progress: EvalProgress) -> None:
    """Write the finished score and clear progress for the next eval."""
    summary = summarize([progress.results[case["question"]] for case in TEST_CASES])
    print_summary(summary)

    # app.py reads this file to show the score in the sidebar.
    # Commit eval_results.json after each eval run to keep Render in sync.
    RESULTS_PATH.write_text(json.dumps(summary, indent=2))
    progress.clear_results()
    print(f"\nResults written to {RESULTS_PATH.name}")


def main() -> None:
    # Show each case as it finishes, even when output goes to a file.
    sys.stdout.reconfigure(line_buffering=True)
    progress = load_progress()
    run_remaining_cases(build_client(progress), progress)

    finished_count = len(progress.results)
    if finished_count < len(TEST_CASES):
        print(f"{finished_count} of {len(TEST_CASES)} cases done and saved. Run python eval.py again later to continue.")
        return
    write_results(progress)


if __name__ == "__main__":
    main()
