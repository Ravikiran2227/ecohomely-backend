"""Version 1 API. Feature routers are registered here as modules land."""

from fastapi import APIRouter

from app.auth.router import router as auth_router
from app.availability.router import router as availability_router
from app.eligibility.router import router as eligibility_router
from app.incidents.router import worker_router as incidents_router
from app.scope_changes.router import worker_router as scope_changes_router
from app.jobs.router import router as jobs_router
from app.offers.router import router as offers_router
from app.schedule.router import router as schedule_router
from app.territories.router import router as territories_router
from app.training.router import router as training_router
from app.workers.router import router as workers_router

API_V1_PREFIX = "/api/v1"

api_router = APIRouter(prefix=API_V1_PREFIX)
api_router.include_router(auth_router)
api_router.include_router(workers_router)
api_router.include_router(jobs_router)
api_router.include_router(offers_router)
api_router.include_router(availability_router)
api_router.include_router(eligibility_router)
api_router.include_router(training_router)
api_router.include_router(territories_router)
api_router.include_router(schedule_router)
api_router.include_router(incidents_router)  # Phase 2.8C
api_router.include_router(scope_changes_router)  # Phase 2.8D
