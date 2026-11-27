"""Server copy of the Worker App's `MockServiceCatalog` (same ids and
names). It is not a second catalog: it lists exactly the app's foundation
services so eligibility can be listed per service and operations writes can
reject unknown service ids. Keep both in sync; do not grow it here."""

SERVICES: dict[str, str] = {
    "cleaning": "Cleaning",
    "electrical": "Electrical",
    "ac servicing": "AC Servicing",
    "plumbing": "Plumbing",
}


# T-I (E2E): a launched PACKAGE service has no entry of its own in the worker catalogue (it mirrors the Worker App's foundation
# services); the partner who does it holds the worker service named here. Bathroom Cleaning is a Cleaning job.
PACKAGE_WORKER_SERVICE: dict[str, str] = {"bathroom cleaning": "cleaning"}


def worker_service_for(service_category: str) -> str:
    """The worker-catalogue service id behind a job's service category (validation, dispatch eligibility)."""
    service_id = service_category.strip().lower()
    return PACKAGE_WORKER_SERVICE.get(service_id, service_id)


def service_name(service_id: str) -> str:
    return SERVICES.get(service_id, service_id)
