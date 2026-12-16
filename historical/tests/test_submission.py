# Exercises instructor-request validation and deterministic retry identities.
# Synthetic request data lives in a fixture file, separate from test logic.
# Tests distinguish institutional syntax checks from manual eligibility review.
# Adversarial values cover header injection, consumer email, and invalid counts.
# No AWS service, SMTP provider, or production recipient is contacted here.
# DynamoDB persistence and SMTP behavior are tested separately with real local services.
import json
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import ValidationError

from backend.app import Submission, StoredRequest

FIXTURE = Path(__file__).parent / "data/request.json"


@pytest.fixture
def submission():
    return Submission.model_validate_json(FIXTURE.read_text())


@pytest.mark.parametrize("field,value", [("email", "instructor@gmail.com"), ("name", "Name\r\nBcc: victim@example.edu"), ("subject", "Subject\nInjected"), ("profile_url", "javascript:alert(1)"), ("undergraduates", -1), ("graduates", 1.5), ("undergraduates", True), ("in_united_states", "yes"), ("message", "short")])
def test_invalid_submission_is_rejected(field, value):
    payload = json.loads(FIXTURE.read_text())
    payload[field] = value
    with pytest.raises(ValidationError):
        Submission.model_validate_json(json.dumps(payload))


def test_retry_digest_covers_details_but_not_transport_identity(submission):
    assert submission.digest() == submission.model_copy(update={"request_id": uuid4()}).digest()
    assert submission.digest() != submission.model_copy(update={"message": "A different course and different request."}).digest()


def test_institution_does_not_require_an_edu_domain(submission):
    payload = submission.model_dump(mode="json")
    payload["email"] = "trainer@agency.gov.uk"
    assert Submission.model_validate(payload).email == "trainer@agency.gov.uk"


def test_dynamodb_numeric_roundtrip(submission):
    from decimal import Decimal
    stored = StoredRequest(pk=f"REQUEST#{submission.request_id}", submission=submission, payload_hash=submission.digest(), created_at="2026-10-20T00:00:00Z", expires_at=2000000000)
    payload = stored.model_dump(mode="json")
    payload["submission"]["undergraduates"] = Decimal(32)
    assert StoredRequest.model_validate(payload).submission.undergraduates == 32
