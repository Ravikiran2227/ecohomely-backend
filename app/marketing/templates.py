"""Campaign message templates (contract 17.1): code-defined, generic texts (no name, address, phone, OTP or amount).

!!! PROVISIONAL PLACEHOLDERS !!! Owner/marketing wording is needed before use. An SMS template is usable only with
an approved DLT template id (G4); none exists yet, so every SMS template is `template_missing` until one is set."""

from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class Template:
    template_id: str
    channel: Literal["push", "sms"]
    title: str
    body: str
    dlt_template_id: str | None
    status: Literal["provisional", "final"]

    @property
    def usable(self) -> bool:
        return self.channel == "push" or bool(self.dlt_template_id)


TEMPLATES: tuple[Template, ...] = (
    Template("tpl-push-comeback-1", "push", "We miss you", "Book your next home service in a few taps.", None,
             "provisional"),
    Template("tpl-push-new-service-1", "push", "New in your area", "A new home service is now available near you.",
             None, "provisional"),
    Template("tpl-sms-comeback-1", "sms", "", "ECOHOMELY: book your next home service in the app.", None,
             "provisional"),
)


def template_for(template_id: str, templates: tuple[Template, ...] | None = None) -> Template | None:
    return next((t for t in (TEMPLATES if templates is None else templates) if t.template_id == template_id), None)
