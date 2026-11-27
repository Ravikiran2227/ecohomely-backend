"""Territory coverage queries (Module 31) — read-only, derived on every
call from the authoritative records; nothing is stored or cached.

Three separate layers, never collapsed into one flag:

  territory coverage   active worker + active territory + active assignment
  service coverage     territory coverage + ELIGIBLE for the service (the
                       Module 27 rule: active skill + approved qualification)
  current dispatch     the existing dispatch evaluation (availability,
                       capacity and every other exclusion rule) for the
                       service in the territory — `DispatchService`

The first two are structural: a territory stays covered while its workers
are unavailable or at capacity. Nothing here assigns, changes, offers or
records anything, and ranking is untouched.

Workforce segmentation (Module 32): every layer can be split by the
worker record's own `workforce_type` (employee / vendor_worker) — a
reporting dimension only. Both are first-class; no preference, ratio or
target is applied, and one-sided coverage is reported as a fact
(`WorkforceCoverage`), not as a failure."""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.identity import WorkforceType
from app.dispatch.service import Candidate, DispatchService
from app.eligibility.catalog import SERVICES
from app.eligibility.service import eligibility_for, require_known_service
from app.territories.models import ServiceTerritory, WorkerServiceTerritory
from app.territories.service import require_territory
from app.workers.models import Worker


class WorkforceCoverage(StrEnum):
    """Which workforce types give a territory service coverage. Factual."""

    BOTH = "both"
    EMPLOYEE_ONLY = "employee_only"
    VENDOR_ONLY = "vendor_only"
    NEITHER = "neither"


@dataclass(frozen=True)
class TerritoryCoverage:
    territory: ServiceTerritory
    # Territory coverage, by worker id.
    workers: list[Worker]
    # Every catalog service -> covering workers eligible for it (may be empty).
    service_workers: dict[str, list[str]]

    @property
    def worker_ids(self) -> list[str]:
        return [w.id for w in self.workers]

    @property
    def covered_services(self) -> list[str]:
        return [service_id for service_id, ids in self.service_workers.items() if ids]

    @property
    def missing_services(self) -> list[str]:
        return [service_id for service_id, ids in self.service_workers.items() if not ids]

    def services_of(self, worker_id: str) -> list[str]:
        return [service_id for service_id, ids in self.service_workers.items() if worker_id in ids]

    def segment(self, workforce_type: WorkforceType) -> "TerritoryCoverage":
        """The same coverage, restricted to workers of one workforce type
        (read from the worker record)."""
        workers = [w for w in self.workers if w.workforce_type == workforce_type.value]
        ids = {w.id for w in workers}
        return TerritoryCoverage(territory=self.territory, workers=workers, service_workers={
            service_id: [i for i in worker_ids if i in ids] for service_id, worker_ids in self.service_workers.items()})

    def workforce_coverage(self, service_id: str) -> WorkforceCoverage:
        employee = bool(self.segment(WorkforceType.EMPLOYEE).service_workers[service_id])
        vendor = bool(self.segment(WorkforceType.VENDOR_WORKER).service_workers[service_id])
        if employee and vendor:
            return WorkforceCoverage.BOTH
        if employee:
            return WorkforceCoverage.EMPLOYEE_ONLY
        return WorkforceCoverage.VENDOR_ONLY if vendor else WorkforceCoverage.NEITHER

    def view(self, workforce_type: WorkforceType | None) -> "TerritoryCoverage":
        return self if workforce_type is None else self.segment(workforce_type)


class TerritoryCoverageService:
    def __init__(self, db: Session) -> None:
        self.db = db

    def _covering_workers(self, territory_ids: list[str]) -> dict[str, list[Worker]]:
        """Territory coverage for many territories in one query."""
        covering: dict[str, list[Worker]] = {territory_id: [] for territory_id in territory_ids}
        for territory_id, worker in self.db.execute(
            select(WorkerServiceTerritory.territory_id, Worker)
            .join(Worker, Worker.id == WorkerServiceTerritory.worker_id)
            .join(ServiceTerritory, ServiceTerritory.id == WorkerServiceTerritory.territory_id)
            .where(WorkerServiceTerritory.territory_id.in_(territory_ids), WorkerServiceTerritory.active.is_(True),
                   ServiceTerritory.active.is_(True), Worker.active.is_(True))
            .order_by(Worker.id)
        ).tuples():
            covering[territory_id].append(worker)
        return covering

    def _coverage(self, territories: list[ServiceTerritory]) -> list[TerritoryCoverage]:
        covering = self._covering_workers([t.id for t in territories])
        all_ids = sorted({w.id for workers in covering.values() for w in workers})
        # One eligibility evaluation per catalog service, for every covering worker.
        eligible = {
            service_id: {worker_id for worker_id, result in eligibility_for(self.db, all_ids, name).items()
                         if result.is_eligible}
            for service_id, name in SERVICES.items()
        }
        return [
            TerritoryCoverage(
                territory=t, workers=covering[t.id],
                service_workers={service_id: [w.id for w in covering[t.id] if w.id in ids]
                                 for service_id, ids in eligible.items()},
            )
            for t in territories
        ]

    def list_active_territories(self) -> list[TerritoryCoverage]:
        return self.list_territories(include_inactive=False)

    def list_territories(self, include_inactive: bool) -> list[TerritoryCoverage]:
        """By code. Inactive territories (only when asked for) are reported
        with no coverage, exactly as `territory_coverage` reports one."""
        query = select(ServiceTerritory).order_by(ServiceTerritory.code)
        if not include_inactive:
            query = query.where(ServiceTerritory.active.is_(True))
        return self._coverage(list(self.db.scalars(query)))

    def territory_coverage(self, territory_id: str) -> TerritoryCoverage:
        """404 for an unknown territory. An inactive one is reported, with
        no coverage."""
        [coverage] = self._coverage([require_territory(self.db, territory_id)])
        return coverage

    def uncovered_territories(self, workforce_type: WorkforceType | None = None) -> list[TerritoryCoverage]:
        """Active territories with no territory coverage at all (from that
        workforce type, if given)."""
        return [c for c in self.list_active_territories() if not c.view(workforce_type).workers]

    def coverage_gaps(self, workforce_type: WorkforceType | None = None) -> list[TerritoryCoverage]:
        """Active territories missing service coverage for any catalog
        service (from that workforce type, if given; an uncovered territory
        misses all of them)."""
        return [c for c in self.list_active_territories() if c.view(workforce_type).missing_services]

    def has_service_coverage(self, territory_id: str, service_id: str) -> bool:
        require_known_service(service_id)
        return bool(self.territory_coverage(territory_id).service_workers[service_id])

    def currently_dispatchable(self, territory_id: str, service_id: str, now: datetime,
                               workforce_type: WorkforceType | None = None) -> list[Candidate]:
        """Workers who could receive an offer for this service in this
        territory right now, in the existing ranking order — the dispatch
        evaluation itself, with no job (so no job-specific exclusions such
        as `previously_offered`), and dispatch's own requested-workforce
        filter. Creates nothing."""
        require_known_service(service_id)
        require_territory(self.db, territory_id)
        dispatch = DispatchService(self.db, now)
        candidates = dispatch.rank_candidates(
            dispatch.evaluate_candidates(SERVICES[service_id], territory_id, workforce_type))
        return [c for c in candidates if not c.exclusion_reasons]
