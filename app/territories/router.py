"""Service territories (Module 30).

The worker route is read-only and acts only on the session worker: a
worker can never assign themselves to a territory or (de)activate one.
Territories, assignments and a job's territory are written only through
the dev-only operations routes (mounted only with dev auth,
`dev-operations:<id>` tokens; everyone else gets 403).

Coverage (Module 31): read-only operations queries over the same records
(`app/territories/coverage.py`). Structural coverage is not availability
or capacity; `currently_dispatchable` is reported separately. Workers
cannot read workforce-wide coverage."""

from datetime import UTC, datetime

from typing import Annotated

from fastapi import APIRouter, Query
from pydantic import BaseModel, ConfigDict, Field, field_serializer

from app.auth.dev_actors import OperationsActor
from app.auth.identity import WorkforceType
from app.core.clock import Now
from app.core.errors import ApiError, ErrorCode
from app.eligibility.catalog import service_name
from app.jobs.transitions import load_job
from app.territories.coverage import TerritoryCoverage, TerritoryCoverageService, WorkforceCoverage
from app.territories.intelligence import (
    CoverageIntelligence,
    CoverageIntelligenceService,
    CoverageLabel,
    CoverageStatus,
    Counts,
    WorkforceSourceCoverage,
)
from app.territories.models import ServiceTerritory, WorkerServiceTerritory
from app.territories.service import set_job_territory, set_territory, set_worker_territory, worker_territories
from app.workers.dependencies import CurrentWorkerRecord, DbSession
from app.workers.models import Worker

router = APIRouter(prefix="/worker", tags=["territories"])
dev_router = APIRouter(prefix="/dev/operations", tags=["dev operations"])


def _utc(value: datetime) -> str:
    aware = value if value.tzinfo else value.replace(tzinfo=UTC)
    return aware.astimezone(UTC).isoformat()


class TerritoryResponse(BaseModel):
    id: str
    name: str
    code: str
    active: bool
    updated_at: datetime

    @field_serializer("updated_at")
    def _times(self, value: datetime) -> str:
        return _utc(value)

    @classmethod
    def of(cls, row: ServiceTerritory) -> "TerritoryResponse":
        return cls(id=row.id, name=row.name, code=row.code, active=row.active, updated_at=row.updated_at)


class WorkerTerritoryResponse(BaseModel):
    id: str
    worker_id: str
    territory_id: str
    territory_code: str
    territory_name: str
    territory_active: bool
    active: bool
    updated_at: datetime

    @field_serializer("updated_at")
    def _times(self, value: datetime) -> str:
        return _utc(value)

    @classmethod
    def of(cls, row: WorkerServiceTerritory, territory: ServiceTerritory) -> "WorkerTerritoryResponse":
        return cls(id=row.id, worker_id=row.worker_id, territory_id=territory.id, territory_code=territory.code,
                   territory_name=territory.name, territory_active=territory.active, active=row.active,
                   updated_at=row.updated_at)


class WorkerTerritoryListResponse(BaseModel):
    items: list[WorkerTerritoryResponse]


class JobTerritoryResponse(BaseModel):
    job_id: str
    territory_id: str | None


# --- Worker (read-only, session worker only) ------------------------------------


@router.get("/territories", response_model=WorkerTerritoryListResponse)
def get_my_territories(worker: CurrentWorkerRecord, db: DbSession) -> WorkerTerritoryListResponse:
    """Every assignment, active or not, with its territory's own state."""
    return WorkerTerritoryListResponse(
        items=[WorkerTerritoryResponse.of(row, territory) for row, territory in worker_territories(db, worker.id)])


# --- DEV/OPERATIONS ONLY --------------------------------------------------------


class TerritoryUpdate(BaseModel):
    """Creating needs a name and a code; an update may send any field."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=200)
    code: str | None = Field(default=None, min_length=1, max_length=32)
    active: bool | None = None


class WorkerTerritoryUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    active: bool


class JobTerritoryUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # null clears it (the job is then dispatched without a territory filter).
    territory_id: str | None = Field(min_length=1, max_length=64)


@dev_router.put("/territories/{territory_id}", response_model=TerritoryResponse)
def put_territory(territory_id: str, body: TerritoryUpdate, _: OperationsActor, db: DbSession,
                  now: Now) -> TerritoryResponse:
    return TerritoryResponse.of(set_territory(db, territory_id, body.name, body.code, body.active, now))


@dev_router.put("/workers/{worker_id}/territories/{territory_id}", response_model=WorkerTerritoryResponse)
def put_worker_territory(worker_id: str, territory_id: str, body: WorkerTerritoryUpdate, _: OperationsActor,
                         db: DbSession, now: Now) -> WorkerTerritoryResponse:
    if db.get(Worker, worker_id) is None:
        raise ApiError(ErrorCode.NOT_FOUND, "Worker not found.")
    row = set_worker_territory(db, worker_id, territory_id, body.active, now)
    territory = db.get(ServiceTerritory, territory_id)
    assert territory is not None
    return WorkerTerritoryResponse.of(row, territory)


@dev_router.put("/jobs/{job_id}/territory", response_model=JobTerritoryResponse)
def put_job_territory(job_id: str, body: JobTerritoryUpdate, _: OperationsActor, db: DbSession,
                      now: Now) -> JobTerritoryResponse:
    job = set_job_territory(db, load_job(db, job_id), body.territory_id, now)
    return JobTerritoryResponse(job_id=job.id, territory_id=job.territory_id)


# --- DEV/OPERATIONS ONLY: coverage (Module 31, read-only) ------------------------
#
# Workforce segmentation (Module 32): every coverage route takes an optional
# `workforce_type` (employee or vendor_worker; anything else is 422). Without
# it, the top-level fields cover the whole workforce exactly as before and
# `workforce` holds both segments separately; with it, the top-level fields
# and `workforce` hold only that segment. `workforce_coverage` labels are
# factual (both / employee_only / vendor_only / neither), never a verdict.

WorkforceFilter = Annotated[WorkforceType | None, Query()]


def _segments(workforce_type: WorkforceType | None) -> list[WorkforceType]:
    return list(WorkforceType) if workforce_type is None else [workforce_type]


class WorkforceSegmentResponse(BaseModel):
    """One workforce type's structural coverage of a territory."""

    worker_count: int
    service_count: int
    workers: list[str]
    services: list[str]
    missing_services: list[str]

    @classmethod
    def of(cls, c: TerritoryCoverage) -> "WorkforceSegmentResponse":
        return cls(worker_count=len(c.workers), service_count=len(c.covered_services), workers=c.worker_ids,
                   services=c.covered_services, missing_services=c.missing_services)


class TerritoryCoverageResponse(BaseModel):
    """Structural coverage only — says nothing about availability/capacity."""

    territory_id: str
    territory_name: str
    territory_code: str
    active: bool
    worker_count: int
    service_count: int
    workers: list[str]
    services: list[str]  # covered service ids
    missing_services: list[str]
    # Module 32
    workforce: dict[WorkforceType, WorkforceSegmentResponse]
    workforce_coverage: dict[str, WorkforceCoverage]  # every catalog service

    @classmethod
    def of(cls, c: TerritoryCoverage, workforce_type: WorkforceType | None = None) -> "TerritoryCoverageResponse":
        view = c.view(workforce_type)
        return cls(territory_id=c.territory.id, territory_name=c.territory.name, territory_code=c.territory.code,
                   active=c.territory.active, worker_count=len(view.workers),
                   service_count=len(view.covered_services), workers=view.worker_ids,
                   services=view.covered_services, missing_services=view.missing_services,
                   workforce={t: WorkforceSegmentResponse.of(c.segment(t)) for t in _segments(workforce_type)},
                   workforce_coverage={service_id: c.workforce_coverage(service_id)
                                       for service_id in c.service_workers})


class TerritoryCoverageListResponse(BaseModel):
    items: list[TerritoryCoverageResponse]


class CoveringWorkerResponse(BaseModel):
    worker_id: str
    name: str
    workforce_type: str
    # Services this worker gives the territory (active skill + approved qualification).
    services: list[str]


class CoveringWorkerListResponse(BaseModel):
    territory_id: str
    items: list[CoveringWorkerResponse]


class ServiceSegmentResponse(BaseModel):
    eligible_worker_count: int
    workers: list[str]


class ServiceCoverageResponse(BaseModel):
    service_id: str
    service_name: str
    structurally_covered: bool
    eligible_worker_count: int
    workers: list[str]
    # Module 32
    workforce: dict[WorkforceType, ServiceSegmentResponse]
    workforce_coverage: WorkforceCoverage


class ServiceCoverageListResponse(BaseModel):
    territory_id: str
    items: list[ServiceCoverageResponse]


class ServiceDispatchabilitySegmentResponse(BaseModel):
    structurally_covered: bool
    eligible_worker_count: int
    currently_dispatchable: bool
    dispatchable_worker_count: int
    dispatchable_workers: list[str]


class ServiceDispatchabilityResponse(BaseModel):
    territory_id: str
    service_id: str
    # Structural: territory + service coverage.
    structurally_covered: bool
    eligible_worker_count: int
    # Right now: the dispatch evaluation (availability, capacity, every rule).
    currently_dispatchable: bool
    dispatchable_worker_count: int
    dispatchable_workers: list[str]  # existing ranking order
    # Module 32
    workforce: dict[WorkforceType, ServiceDispatchabilitySegmentResponse]
    workforce_coverage: WorkforceCoverage  # structural, both segments


@dev_router.get("/territories", response_model=TerritoryCoverageListResponse)
def list_territory_coverage(_: OperationsActor, db: DbSession, workforce_type: WorkforceFilter = None,
                            include_inactive: Annotated[bool, Query()] = False) -> TerritoryCoverageListResponse:
    """Active territories, by code, with their coverage. `include_inactive=true`
    also lists inactive ones (`active: false`, never any coverage)."""
    items = TerritoryCoverageService(db).list_territories(include_inactive)
    return TerritoryCoverageListResponse(items=[TerritoryCoverageResponse.of(c, workforce_type) for c in items])


@dev_router.get("/territories/uncovered", response_model=TerritoryCoverageListResponse)
def list_uncovered_territories(_: OperationsActor, db: DbSession,
                               workforce_type: WorkforceFilter = None) -> TerritoryCoverageListResponse:
    """Active territories with no covering worker (of that workforce type)."""
    items = TerritoryCoverageService(db).uncovered_territories(workforce_type)
    return TerritoryCoverageListResponse(items=[TerritoryCoverageResponse.of(c, workforce_type) for c in items])


@dev_router.get("/territories/coverage-gaps", response_model=TerritoryCoverageListResponse)
def list_coverage_gaps(_: OperationsActor, db: DbSession,
                       workforce_type: WorkforceFilter = None) -> TerritoryCoverageListResponse:
    """Active territories missing service coverage for any catalog service
    (from that workforce type)."""
    items = TerritoryCoverageService(db).coverage_gaps(workforce_type)
    return TerritoryCoverageListResponse(items=[TerritoryCoverageResponse.of(c, workforce_type) for c in items])


@dev_router.get("/territories/{territory_id}/coverage", response_model=TerritoryCoverageResponse)
def get_territory_coverage(territory_id: str, _: OperationsActor, db: DbSession,
                           workforce_type: WorkforceFilter = None) -> TerritoryCoverageResponse:
    return TerritoryCoverageResponse.of(TerritoryCoverageService(db).territory_coverage(territory_id), workforce_type)


@dev_router.get("/territories/{territory_id}/workers", response_model=CoveringWorkerListResponse)
def get_territory_workers(territory_id: str, _: OperationsActor, db: DbSession,
                          workforce_type: WorkforceFilter = None) -> CoveringWorkerListResponse:
    c = TerritoryCoverageService(db).territory_coverage(territory_id)
    return CoveringWorkerListResponse(territory_id=territory_id, items=[
        CoveringWorkerResponse(worker_id=w.id, name=w.name, workforce_type=w.workforce_type,
                               services=c.services_of(w.id)) for w in c.view(workforce_type).workers])


@dev_router.get("/territories/{territory_id}/services", response_model=ServiceCoverageListResponse)
def get_territory_services(territory_id: str, _: OperationsActor, db: DbSession,
                           workforce_type: WorkforceFilter = None) -> ServiceCoverageListResponse:
    """Every catalog service, covered or not."""
    c = TerritoryCoverageService(db).territory_coverage(territory_id)
    view = c.view(workforce_type)
    segments = {t: c.segment(t) for t in _segments(workforce_type)}
    return ServiceCoverageListResponse(territory_id=territory_id, items=[
        ServiceCoverageResponse(
            service_id=service_id, service_name=service_name(service_id), structurally_covered=bool(ids),
            eligible_worker_count=len(ids), workers=ids,
            workforce={t: ServiceSegmentResponse(eligible_worker_count=len(seg.service_workers[service_id]),
                                                 workers=seg.service_workers[service_id])
                       for t, seg in segments.items()},
            workforce_coverage=c.workforce_coverage(service_id))
        for service_id, ids in view.service_workers.items()])


@dev_router.get("/territories/{territory_id}/services/{service_id}/coverage",
                response_model=ServiceDispatchabilityResponse)
def get_service_coverage(territory_id: str, service_id: str, _: OperationsActor, db: DbSession, now: Now,
                         workforce_type: WorkforceFilter = None) -> ServiceDispatchabilityResponse:
    service = TerritoryCoverageService(db)
    dispatchable = service.currently_dispatchable(territory_id, service_id, now, workforce_type)  # 404s first
    c = service.territory_coverage(territory_id)
    eligible = c.view(workforce_type).service_workers[service_id]
    segments = {}
    for t in _segments(workforce_type):
        seg_eligible = c.segment(t).service_workers[service_id]
        seg_dispatchable = [d.worker_id for d in service.currently_dispatchable(territory_id, service_id, now, t)]
        segments[t] = ServiceDispatchabilitySegmentResponse(
            structurally_covered=bool(seg_eligible), eligible_worker_count=len(seg_eligible),
            currently_dispatchable=bool(seg_dispatchable), dispatchable_worker_count=len(seg_dispatchable),
            dispatchable_workers=seg_dispatchable)
    return ServiceDispatchabilityResponse(
        territory_id=territory_id, service_id=service_id, structurally_covered=bool(eligible),
        eligible_worker_count=len(eligible), currently_dispatchable=bool(dispatchable),
        dispatchable_worker_count=len(dispatchable), dispatchable_workers=[d.worker_id for d in dispatchable],
        workforce=segments, workforce_coverage=c.workforce_coverage(service_id))


# --- DEV/OPERATIONS ONLY: coverage decision intelligence (Module 33, read-only) ---
#
# Explanatory labels over the coverage queries above and the dispatch
# evaluation; nothing is written, offered or recorded. `status` filters on
# either label (the gap status or the workforce-source label).


class CountsResponse(BaseModel):
    workers: int
    employees: int
    vendors: int

    @classmethod
    def of(cls, c: Counts) -> "CountsResponse":
        return cls(workers=c.workers, employees=c.employees, vendors=c.vendors)


class SegmentIntelligenceResponse(BaseModel):
    status: CoverageStatus
    structural: int
    eligible: int
    currently_dispatchable: int


class CoverageIntelligenceResponse(BaseModel):
    territory_id: str
    territory_name: str
    territory_code: str
    territory_active: bool
    service_id: str
    service_name: str
    status: CoverageStatus
    workforce_coverage: WorkforceSourceCoverage | None
    structural: CountsResponse
    eligible: CountsResponse
    currently_dispatchable: CountsResponse
    # Existing dispatch exclusion reasons over the territory's assigned workers.
    reason_counts: dict[str, int]
    workforce: dict[WorkforceType, SegmentIntelligenceResponse]
    reasons: list[str]

    @classmethod
    def of(cls, r: CoverageIntelligence) -> "CoverageIntelligenceResponse":
        t = r.coverage.territory
        return cls(
            territory_id=t.id, territory_name=t.name, territory_code=t.code, territory_active=t.active,
            service_id=r.service_id, service_name=service_name(r.service_id), status=r.status,
            workforce_coverage=r.workforce_coverage, structural=CountsResponse.of(r.structural),
            eligible=CountsResponse.of(r.eligible), currently_dispatchable=CountsResponse.of(r.currently_dispatchable),
            reason_counts=r.reason_counts,
            workforce={k: SegmentIntelligenceResponse(status=v.status, structural=v.structural, eligible=v.eligible,
                                                      currently_dispatchable=v.currently_dispatchable)
                       for k, v in r.segments.items()},
            reasons=r.reasons,
        )


class CoverageIntelligenceListResponse(BaseModel):
    items: list[CoverageIntelligenceResponse]


LabelFilter = Annotated[CoverageLabel | None, Query(alias="status")]


@dev_router.get("/coverage-intelligence", response_model=CoverageIntelligenceListResponse)
def list_coverage_intelligence(_: OperationsActor, db: DbSession, now: Now,
                               territory_id: Annotated[str | None, Query(min_length=1)] = None,
                               service_id: Annotated[str | None, Query(min_length=1)] = None,
                               workforce_type: WorkforceFilter = None,
                               label: LabelFilter = None) -> CoverageIntelligenceListResponse:
    """Active territories x catalog services, deepest gap first."""
    items = CoverageIntelligenceService(db, now).query(territory_id, service_id, workforce_type, label)
    return CoverageIntelligenceListResponse(items=[CoverageIntelligenceResponse.of(r) for r in items])


@dev_router.get("/territories/{territory_id}/coverage-intelligence", response_model=CoverageIntelligenceListResponse)
def get_territory_coverage_intelligence(territory_id: str, _: OperationsActor, db: DbSession, now: Now,
                                        service_id: Annotated[str | None, Query(min_length=1)] = None,
                                        workforce_type: WorkforceFilter = None,
                                        label: LabelFilter = None) -> CoverageIntelligenceListResponse:
    items = CoverageIntelligenceService(db, now).query(territory_id, service_id, workforce_type, label)
    return CoverageIntelligenceListResponse(items=[CoverageIntelligenceResponse.of(r) for r in items])


@dev_router.get("/territories/{territory_id}/services/{service_id}/coverage-intelligence",
                response_model=CoverageIntelligenceResponse)
def get_service_coverage_intelligence(territory_id: str, service_id: str, _: OperationsActor, db: DbSession,
                                      now: Now, workforce_type: WorkforceFilter = None) -> CoverageIntelligenceResponse:
    return CoverageIntelligenceResponse.of(
        CoverageIntelligenceService(db, now).for_territory_service(territory_id, service_id, workforce_type))
