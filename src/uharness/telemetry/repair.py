"""Exact request-level repair-round calculation."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ActionObservation:
    action_id: str
    newly_reported: bool
    failed: bool
    repair_rounds: int


class RepairRoundTracker:
    """Count distinct requests containing a first-reported failed action result.

    Action IDs identify immutable action results. Replayed request history therefore
    cannot create another repair round. Conflicting duplicates indicate corrupt
    telemetry and are rejected rather than silently reclassified.
    """

    def __init__(self) -> None:
        self._outcomes: dict[str, bool] = {}
        self._repair_requests: set[str] = set()

    def observe(self, request_id: str, action_id: str, failed: bool) -> ActionObservation:
        previous = self._outcomes.get(action_id)
        if previous is not None:
            if previous != failed:
                raise ValueError(f"conflicting outcomes for action {action_id!r}")
            return ActionObservation(action_id, False, failed, len(self._repair_requests))
        self._outcomes[action_id] = failed
        if failed:
            self._repair_requests.add(request_id)
        return ActionObservation(action_id, True, failed, len(self._repair_requests))

    @property
    def repair_rounds(self) -> int:
        return len(self._repair_requests)

    @property
    def repair_request_ids(self) -> frozenset[str]:
        return frozenset(self._repair_requests)
