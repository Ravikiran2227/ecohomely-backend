"""Workforce coverage decision intelligence (Module 33) — READ-ONLY and
explanatory, never prescriptive. It sits on top of:

  structural / service-capable   TerritoryCoverageService (Modules 31/32)
  current dispatchability and    DispatchService.evaluate_candidates — the
  per-worker exclusion reasons   dispatch evaluation itself, unchanged

and only labels and explains what those already decide. Nothing is
stored, assigned, offered or recorded, and ranking is untouched. The labels
are reporting labels, not job statuses.

Per territory + catalog service:

  status (the deepest gap first)
    NO_TERRITORY_WORKFORCE         no structural worker (active worker +
                                   active territory + active assignment)
    NO_SERVICE_SKILL               structural workers, none with an active
                                   skill for the service
    TRAINING_OR_QUALIFICATION_GAP  an active skill, but no approved
                                   qualification (Module 27 training_required)
    STRUCTURAL_COVERAGE_ONLY       service-capable workers, none currently
                                   dispatchable
    CURRENTLY_DISPATCHABLE         at least one currently dispatchable worker

  workforce_coverage (which source gives service-capable coverage)
    BOTH_WORKFORCE_SOURCES_COVERED / EMPLOYEE_ONLY_COVERAGE /
    VENDOR_ONLY_COVERAGE, or null when neither does.

`reason_counts` counts the existing dispatch exclusion reasons over the
workers actively assigned to the (active) territory — inactive ones
included, which is how `worker_inactive` can appear."""

from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum

from sqlalchemy.orm import Session

from app.auth.identity import WorkforceType
from app.dispatch.service import Candidate, DispatchService, ExclusionReason
from app.eligibility.catalog import SERVICES, service_name
from app.eligibility.service import EligibilityStatus, require_known_service
from app.territories.coverage import TerritoryCoverage, TerritoryCoverageService, WorkforceCoverage


class CoverageStatus(StrEnum):
    NO_TERRITORY_WORKFORCE = "NO_TERRITORY_WORKFORCE"
    NO_SERVICE_SKILL = "NO_SERVICE_SKILL"
    TRAINING_OR_QUALIFICATION_GAP = "TRAINING_OR_QUALIFICATION_GAP"
    STRUCTURAL_COVERAGE_ONLY = "STRUCTURAL_COVERAGE_ONLY"
    CURRENTLY_DISPATCHABLE = "CURRENTLY_DISPATCHABLE"


class WorkforceSourceCoverage(StrEnum):
    BOTH_WORKFORCE_SOURCES_COVERED = "BOTH_WORKFORCE_SOURCES_COVERED"
    EMPLOYEE_ONLY_COVERAGE = "EMPLOYEE_ONLY_COVERAGE"
    VENDOR_ONLY_COVERAGE = "VENDOR_ONLY_COVERAGE"


CoverageLabel = CoverageStatus | WorkforceSourceCoverage

# Deepest gap first: the order a list is returned in.
_STATUS_ORDER = list(CoverageStatus)

_SOURCE = {
    WorkforceCoverage.BOTH: WorkforceSourceCoverage.BOTH_WORKFORCE_SOURCES_COVERED,
    WorkforceCoverage.EMPLOYEE_ONLY: WorkforceSourceCoverage.EMPLOYEE_ONLY_COVERAGE,
    WorkforceCoverage.VENDOR_ONLY: WorkforceSourceCoverage.VENDOR_ONLY_COVERAGE,
    WorkforceCoverage.NEITHER: None,
}

_WORKFORCE_NAME = {WorkforceType.EMPLOYEE: "employee", WorkforceType.VENDOR_WORKER: "vendor"}

# Existing exclusion reasons, as plain explanations.
_REASON_TEXT = {
    ExclusionReason.WORKER_INACTIVE: "inactive",
    ExclusionReason.NOT_ELIGIBLE: "without a skill for this service",
    ExclusionReason.SKILL_INACTIVE: "with an inactive skill for this service",
    ExclusionReason.TRAINING_REQUIRED: "without an approved qualification",
    ExclusionReason.AVAILABILITY_NOT_SET: "with no availability set",
    ExclusionReason.UNAVAILABLE: "unavailable or on break",
    ExclusionReason.CAPACITY_NOT_SET: "with no capacity set",
    ExclusionReason.AT_CAPACITY: "at capacity",
}


@dataclass(frozen=True)
class Counts:
    employees: int = 0
    vendors: int = 0

    @property
    def workers(self) -> int:
        return self.employees + self.vendors

    @classmethod
    def of(cls, candidates: list[Candidate]) -> "Counts":
        return cls(employees=sum(c.workforce_type == WorkforceType.EMPLOYEE for c in candidates),
                   vendors=sum(c.workforce_type == WorkforceType.VENDOR_WORKER for c in candidates))


@dataclass(frozen=True)
class SegmentIntelligence:
    status: CoverageStatus
    structural: int
    eligible: int
    currently_dispatchable: int


@dataclass(frozen=True)
class CoverageIntelligence:
    coverage: TerritoryCoverage
    service_id: str
    workforce_type: WorkforceType | None
    status: CoverageStatus
    workforce_coverage: WorkforceSourceCoverage | None
    structural: Counts
    eligible: Counts
    currently_dispatchable: Counts
    reason_counts: dict[str, int]
    segments: dict[WorkforceType, SegmentIntelligence]
    reasons: list[str] = field(default_factory=list)

    def has_label(self, label: CoverageLabel) -> bool:
        return label in (self.status, self.workforce_coverage)


def _status(structural: list[Candidate], eligible: list[Candidate], dispatchable: list[Candidate]) -> CoverageStatus:
    if not structural:
        return CoverageStatus.NO_TERRITORY_WORKFORCE
    if not eligible:
        if any(c.eligibility.status == EligibilityStatus.TRAINING_REQUIRED for c in structural):
            return CoverageStatus.TRAINING_OR_QUALIFICATION_GAP
        return CoverageStatus.NO_SERVICE_SKILL
    if not dispatchable:
        return CoverageStatus.STRUCTURAL_COVERAGE_ONLY
    return CoverageStatus.CURRENTLY_DISPATCHABLE


class CoverageIntelligenceService:
    def __init__(self, db: Session, now: datetime) -> None:
        self.db = db
        self.now = now
        self.coverage = TerritoryCoverageService(db)

    def for_territory_service(self, territory_id: str, service_id: str,
                              workforce_type: WorkforceType | None = None) -> CoverageIntelligence:
        require_known_service(service_id)
        return self._explain(self.coverage.territory_coverage(territory_id), service_id, workforce_type)

    def query(self, territory_id: str | None = None, service_id: str | None = None,
              workforce_type: WorkforceType | None = None,
              label: CoverageLabel | None = None) -> list[CoverageIntelligence]:
        """Active territories (or the one given, active or not) x catalog
        services (or the one given), deepest gap first, then territory code,
        then catalog order."""
        if service_id is not None:
            require_known_service(service_id)
        coverages = ([self.coverage.territory_coverage(territory_id)] if territory_id is not None
                     else self.coverage.list_active_territories())
        services = [service_id] if service_id is not None else list(SERVICES)
        results = [self._explain(c, s, workforce_type) for c in coverages for s in services]
        if label is not None:
            results = [r for r in results if r.has_label(label)]
        return sorted(results, key=lambda r: (_STATUS_ORDER.index(r.status), r.coverage.territory.code,
                                              services.index(r.service_id)))

    def _explain(self, coverage: TerritoryCoverage, service_id: str,
                 workforce_type: WorkforceType | None) -> CoverageIntelligence:
        # The dispatch evaluation itself, for this service in this territory.
        dispatch = DispatchService(self.db, self.now)
        candidates = {c.worker_id: c for c in dispatch.evaluate_candidates(
            SERVICES[service_id], coverage.territory.id)}

        def layers(view: TerritoryCoverage) -> tuple[list[Candidate], list[Candidate], list[Candidate]]:
            structural = [candidates[i] for i in view.worker_ids]
            eligible = [candidates[i] for i in view.service_workers[service_id]]
            return structural, eligible, [c for c in structural if not c.exclusion_reasons]

        structural, eligible, dispatchable = layers(coverage.view(workforce_type))
        # Everyone actively assigned to the active territory, inactive workers included.
        assigned = [c for c in candidates.values() if c.territory_covered
                    and (workforce_type is None or c.workforce_type == workforce_type)]
        reason_counts = Counter(r.value for c in assigned for r in c.exclusion_reasons)
        segments = {}
        for t in (list(WorkforceType) if workforce_type is None else [workforce_type]):
            s, e, d = layers(coverage.segment(t))
            segments[t] = SegmentIntelligence(status=_status(s, e, d), structural=len(s), eligible=len(e),
                                              currently_dispatchable=len(d))
        status = _status(structural, eligible, dispatchable)
        result = CoverageIntelligence(
            coverage=coverage, service_id=service_id, workforce_type=workforce_type, status=status,
            workforce_coverage=_SOURCE[coverage.workforce_coverage(service_id)],
            structural=Counts.of(structural), eligible=Counts.of(eligible),
            currently_dispatchable=Counts.of(dispatchable), reason_counts=dict(sorted(reason_counts.items())),
            segments=segments,
        )
        result.reasons.extend(_explanations(result, len(assigned) - len(structural)))
        return result


def _explanations(r: CoverageIntelligence, inactive_assigned: int) -> list[str]:
    """Plain statements of fact — never instructions."""
    service = service_name(r.service_id)
    who = "workforce" if r.workforce_type is None else f"{_WORKFORCE_NAME[r.workforce_type]} workforce"
    lines = {
        CoverageStatus.NO_TERRITORY_WORKFORCE: f"No active {who} covers this territory.",
        CoverageStatus.NO_SERVICE_SKILL: f"Active {who} covers this territory, but none has an active {service} skill.",
        CoverageStatus.TRAINING_OR_QUALIFICATION_GAP:
            f"{r.reason_counts.get(ExclusionReason.TRAINING_REQUIRED.value, 0)} worker(s) have an active {service} "
            "skill but no approved qualification.",
        CoverageStatus.STRUCTURAL_COVERAGE_ONLY:
            f"{r.eligible.workers} qualified worker(s) cover {service} here, but none is currently dispatchable.",
        CoverageStatus.CURRENTLY_DISPATCHABLE:
            f"{r.currently_dispatchable.workers} worker(s) are currently dispatchable for {service}.",
    }
    out = [lines[r.status]]
    if r.status == CoverageStatus.NO_TERRITORY_WORKFORCE and inactive_assigned:
        out.append(f"{inactive_assigned} assigned worker(s) are inactive.")
    if r.status in (CoverageStatus.STRUCTURAL_COVERAGE_ONLY, CoverageStatus.CURRENTLY_DISPATCHABLE):
        for reason, text in _REASON_TEXT.items():
            if reason in (ExclusionReason.NOT_ELIGIBLE, ExclusionReason.SKILL_INACTIVE,
                          ExclusionReason.TRAINING_REQUIRED, ExclusionReason.WORKER_INACTIVE):
                continue  # not part of the qualified workforce
            if n := r.reason_counts.get(reason.value, 0):
                out.append(f"{n} assigned worker(s) are {text}.")
    for t, segment in r.segments.items():
        name = _WORKFORCE_NAME[t]
        if segment.status == CoverageStatus.STRUCTURAL_COVERAGE_ONLY:
            out.append(f"{name.capitalize()} coverage exists but no {name} worker is currently dispatchable.")
        elif segment.status == CoverageStatus.TRAINING_OR_QUALIFICATION_GAP:
            out.append(f"{name.capitalize()} coverage exists but its {service} qualification is not approved.")
    return out
