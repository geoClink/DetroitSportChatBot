"""Saved progress for eval.py, so one eval can be spread over several days.

Groq's free plan allows about 100 requests per day and a full eval needs more.
Finished cases and the time of every request are kept in a local JSON file.
"""

import hashlib
import json
import time
from pathlib import Path

SECONDS_PER_DAY = 24 * 60 * 60


def make_fingerprint(*parts: object) -> str:
    """Return a short hash that changes when anything being evaluated changes."""
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()[:16]


class EvalProgress:
    """Finished cases plus a rolling 24-hour count of API requests."""

    def __init__(self, path: Path, fingerprint: str) -> None:
        self.path = path
        self.fingerprint = fingerprint
        self.results: dict[str, dict] = {}
        self.request_times: list[float] = []
        self.discarded_count = 0
        if path.exists():
            self._load()

    def _load(self) -> None:
        saved = json.loads(self.path.read_text())
        # Requests always count toward the daily limit, even if the prompt changed.
        self.request_times = saved["request_times"]
        # Never mix answers from two versions of the bot into one score.
        if saved["fingerprint"] == self.fingerprint:
            self.results = saved["results"]
        else:
            self.discarded_count = len(saved["results"])

    def save(self) -> None:
        """Write to a temp file first, so an interruption can't corrupt progress."""
        contents = {
            "fingerprint": self.fingerprint,
            "request_times": self.request_times,
            "results": self.results,
        }
        temporary_path = self.path.with_suffix(".tmp")
        temporary_path.write_text(json.dumps(contents, indent=2))
        temporary_path.replace(self.path)

    def record_request(self) -> None:
        """Count one API request, including automatic retries."""
        self.request_times.append(time.time())

    def requests_in_last_day(self) -> int:
        """Forget requests older than 24 hours and count the rest."""
        cutoff = time.time() - SECONDS_PER_DAY
        self.request_times = [sent_at for sent_at in self.request_times if sent_at > cutoff]
        return len(self.request_times)

    def add_result(self, result: dict) -> None:
        """Save one graded case straight away."""
        self.results[result["question"]] = result
        self.save()

    def clear_results(self) -> None:
        """Start the next eval fresh, but keep counting today's requests."""
        self.results = {}
        self.save()
