"""Server copy of the Worker App's `MockTrainingCourseRepository` course ids
(id -> service, required flag). Not a content catalog: titles, steps and
content stay in the app. Keep both in sync; do not grow it here.

A `required` course gates its service's qualification: passing its
assessment can approve the qualification. An optional course (chemical
safety) records its own approval only."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Course:
    service_id: str
    required: bool


COURSES: dict[str, Course] = {
    "course-cleaning-sop": Course("cleaning", required=True),
    "course-electrical-safety": Course("electrical", required=True),
    "course-ac-servicing-sop": Course("ac servicing", required=True),
    "course-chemical-safety": Course("cleaning", required=False),
}


def required_courses_for(service_id: str) -> list[str]:
    return [course_id for course_id, c in COURSES.items() if c.service_id == service_id and c.required]
