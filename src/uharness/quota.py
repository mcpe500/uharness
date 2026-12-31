"""Provider plan quota (HTTP 429) during a BigCodeBench campaign.

The quota belongs to the account, not to the model's work on the task, so a session it cuts
is an infrastructure disturbance. The experiment procedure lets a disturbed session run
again at most once; the cut session stays in the history.
"""

from __future__ import annotations

import datetime
import json
import re
import time
from pathlib import Path
from typing import Any, Callable

from .storage.database import Database
from .util import utc_now

# Z.ai: "Usage limit reached for 5 hour. Your limit will reset at 2026-12-29 13:59:25",
# in China Standard Time.
RESET = re.compile(r"reset at (\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})")
PROVIDER_TIMEZONE = datetime.timezone(datetime.timedelta(hours=8))
MARGIN_SECONDS = 120
UNKNOWN_RESET_WAIT_SECONDS = 900
MAX_WAIT_SECONDS = 8 * 86400  # the plan also has a weekly limit
MAX_ATTEMPTS = 2


def refused(database: Database, session_id: str) -> dict[str, Any] | None:
    """The session's last model call when the provider refused it with HTTP 429, else None."""
    rows = database.query(
        """SELECT m.http_status,m.response_ref FROM model_calls m JOIN requests r ON r.id=m.request_id
           WHERE r.session_id=? ORDER BY r.sequence DESC, m.attempt DESC LIMIT 1""", (session_id,))
    return rows[0] if rows and rows[0]["http_status"] == 429 else None


def requeue(database: Database, data_dir: Path, experiment_id: str, session_id: str,
            call: dict[str, Any]) -> datetime.datetime | None:
    """Put the slot back unless it already ran again once, record the refusal, return the reset time."""
    slot_id = database.session(session_id)["slot_id"]
    attempts = len(database.slot_attempts(slot_id))
    again = attempts < MAX_ATTEMPTS
    if again:
        database.mark_slot_retry_pending(slot_id)
    message, reset = "", None
    base = data_dir / "artifacts" / "experiments" / experiment_id / "sessions" / session_id / "0"
    if call["response_ref"] and (base / call["response_ref"]).is_file():
        message = (base / call["response_ref"]).read_text(encoding="utf-8", errors="replace")[:2000]
        if found := RESET.search(message):
            reset = datetime.datetime.strptime(found.group(1), "%Y-%m-%d %H:%M:%S").replace(tzinfo=PROVIDER_TIMEZONE)
    trusted = data_dir / "trusted" / "bigcodebench" / experiment_id
    trusted.mkdir(parents=True, exist_ok=True)
    with (trusted / "rate-limited.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({
            "recorded_at": utc_now(), "session_id": session_id, "slot_id": slot_id, "attempt": attempts,
            "requeued": again, "reset_at": reset.isoformat() if reset else None, "provider_message": message,
        }, sort_keys=True) + "\n")
    return reset


def wait(reset: datetime.datetime | None, stop_requested: Callable[[], bool]) -> None:
    """Sleep until the quota resets, or until a stop is requested."""
    seconds: float = UNKNOWN_RESET_WAIT_SECONDS
    if reset is not None:
        left = (reset - datetime.datetime.now(datetime.timezone.utc)).total_seconds()
        seconds = max(60, min(left + MARGIN_SECONDS, MAX_WAIT_SECONDS))
    deadline = time.monotonic() + seconds
    while (left := deadline - time.monotonic()) > 0 and not stop_requested():
        time.sleep(min(60, left))
