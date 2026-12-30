"""The staff document decision accepts the admin console's "approved" as "verified" and nothing else new."""

import pytest
from pydantic import ValidationError

from app.gates.router import DocumentDecisionBody


@pytest.mark.parametrize(("sent", "stored"), [("approved", "verified"), ("verified", "verified"), ("rejected", "rejected")])
def test_decision_words(sent: str, stored: str) -> None:
    assert DocumentDecisionBody(decision=sent).decision == stored


def test_unknown_word_is_refused() -> None:
    with pytest.raises(ValidationError):
        DocumentDecisionBody(decision="approve")
