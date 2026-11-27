"""Candidate ranking — FOUNDATION ONLY, not production optimisation.

A deterministic ordering over data the backend already has, no weights or
scores:

  1. eligible first
  2. available first
  3. has capacity first
  4. lower current workload first
  5. worker_id (stable tie-breaker)

Inactive workers and workers excluded for other reasons sort after the
dispatchable ones on the same keys. Ratings, quality, acceptance and
cancellation rates, distance and commercial terms are not used (future
modules). Territory is a dispatch filter (Module 30), never a ranking key. Replace by passing a different `Ranker` to
`DispatchService`.
"""

from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.dispatch.service import Candidate

Ranker = Callable[[Sequence["Candidate"]], list["Candidate"]]


def foundation_rank(candidates: Sequence["Candidate"]) -> list["Candidate"]:
    return sorted(
        candidates,
        key=lambda c: (
            not c.worker_active,
            not c.eligibility.is_eligible,
            not c.availability.is_available,
            not c.capacity.has_capacity,
            c.capacity.current_workload,
            c.worker_id,
        ),
    )
