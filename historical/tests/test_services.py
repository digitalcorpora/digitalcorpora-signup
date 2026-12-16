# Integration tests use real DynamoDB Local and a loopback SMTP receiver.
# Each test creates its own ephemeral table to avoid sharing request state.
# TLS certificates are generated locally and trusted only by the test client.
# Authentication and message delivery run through the actual SMTP protocol.
# Tests cover concurrent retries, rate limits, durable failures, and recovery.
# Synthetic fixture details are never sent to an external mail service or AWS account.
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from email import message_from_bytes
from pathlib import Path
from datetime import datetime, timezone
import os
import time
import smtplib
import socket
import ssl
import subprocess
from uuid import uuid4

from aiosmtpd.controller import Controller
from aiosmtpd.smtp import AuthResult, LoginPassword
import boto3
from botocore.exceptions import ClientError
import pytest

from backend.app import accept, notify_one, RateLimitExceeded, Settings, SMTPSettings, StoredRequest, Submission, PK, ITEM, STATUS, KEY, RATE_COUNT, EXPRESSION, VALUES, NAMES

pytestmark = pytest.mark.integration
FIXTURE = Path(__file__).parent / "data/request.json"


@pytest.fixture
def table():
    endpoint = os.environ["DYNAMODB_ENDPOINT"]
    db = boto3.resource("dynamodb", endpoint_url=endpoint)
    name = f"static-site-test-{uuid4().hex}"
    table = db.create_table(TableName=name, KeySchema=[{"AttributeName": PK, "KeyType": "HASH"}], AttributeDefinitions=[{"AttributeName": PK, "AttributeType": "S"}], ProvisionedThroughput={"ReadCapacityUnits": 2, "WriteCapacityUnits": 2})
    table.wait_until_exists()
    yield table
    table.delete()


@pytest.fixture
def settings(table):
    return Settings(table_name=table.name, secret_id="unused-local-secret", allowed_origins=["https://digitalcorpora.org"])


@pytest.fixture
def submission():
    return Submission.model_validate_json(FIXTURE.read_text())


@pytest.fixture
def smtp_receiver(tmp_path):
    key, cert = tmp_path / "key.pem", tmp_path / "cert.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key), "-out", str(cert), "-days", "1", "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1"], check=True, capture_output=True)
    server_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_tls.load_cert_chain(cert, key)
    client_tls = ssl.create_default_context(cafile=str(cert))
    messages = []

    class Receiver:
        async def handle_DATA(self, _server, _session, envelope):
            messages.append(envelope.content)
            return "250 Message accepted for local test"

    def authenticate(_server, _session, _envelope, _mechanism, auth_data):
        return AuthResult(success=isinstance(auth_data, LoginPassword) and auth_data.login == b"test" and auth_data.password == b"local-test-password", handled=False)

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    controller = Controller(Receiver(), hostname="127.0.0.1", port=port, tls_context=server_tls, require_starttls=True, auth_required=True, authenticator=authenticate)
    controller.start()
    config = SMTPSettings(host="127.0.0.1", port=port, username="test", password="local-test-password", sender="corpora@example.edu", recipient="admin@example.edu")
    try:
        yield config, client_tls, messages
    finally:
        controller.stop()


def read_request(table, submission):
    return StoredRequest.model_validate(table.get_item(**{KEY: {PK: f"REQUEST#{submission.request_id}"}, "ConsistentRead": True})[ITEM])


def test_concurrent_identical_browser_retries_store_one_request(table, settings, submission):
    with ThreadPoolExecutor(max_workers=6) as pool:
        accepted = list(pool.map(lambda _: accept(submission, table, settings), range(6)))
    assert sum(accepted) == 1
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    assert table.get_item(**{KEY: {PK: f"RATE#{day}"}, "ConsistentRead": True})[ITEM][RATE_COUNT] == 1
    assert read_request(table, submission).submission == submission
    assert not accept(submission, table, settings)
    with pytest.raises(ValueError):
        accept(submission.model_copy(update={"message": "Different request with reused identity."}), table, settings)


def test_daily_limit_does_not_reject_an_existing_retry(table, settings, submission):
    settings.daily_limit = 1
    assert accept(submission, table, settings)
    assert not accept(submission, table, settings)
    with pytest.raises(RateLimitExceeded):
        accept(submission.model_copy(update={"request_id": uuid4()}), table, settings)


def test_smtp_failure_is_durable_and_retry_sends_once(table, settings, submission, smtp_receiver):
    smtp, tls, messages = smtp_receiver
    accept(submission, table, settings)
    pk = f"REQUEST#{submission.request_id}"
    wrong = smtp.model_copy(update={"username": "incorrect-user"})
    with pytest.raises(smtplib.SMTPAuthenticationError):
        notify_one(pk, table, wrong, tls)
    assert read_request(table, submission).notification_status == "failed"
    notify_one(pk, table, smtp, tls)
    notify_one(pk, table, smtp, tls)
    record = read_request(table, submission)
    assert record.notification_status == "sent" and record.attempts == 2
    assert len(messages) == 1
    message = message_from_bytes(messages[0])
    assert message["To"] == "admin@example.edu"
    assert message["Reply-To"] == str(submission.email)
    assert str(submission.request_id) in message["Message-ID"]


def test_concurrent_notification_claims_send_one_message(table, settings, submission, smtp_receiver):
    smtp, tls, messages = smtp_receiver
    accept(submission, table, settings)
    pk = f"REQUEST#{submission.request_id}"
    def attempt(_):
        try:
            notify_one(pk, table, smtp, tls)
        except ClientError:
            pass  # A competing sender owns the lease; the stream retries that record.
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(attempt, range(4)))
    assert len(messages) == 1
    assert read_request(table, submission).notification_status == "sent"


def test_abandoned_sender_retries_after_lease_without_counting_waits(table, settings, submission, smtp_receiver):
    smtp, tls, messages = smtp_receiver
    accept(submission, table, settings)
    pk = f"REQUEST#{submission.request_id}"
    table.update_item(**{KEY: {PK: pk}, EXPRESSION: "SET #status = :sending, lease_until = :lease, attempts = :one", NAMES: {"#status": STATUS}, VALUES: {":sending": "sending", ":lease": int(time.time()) + 90, ":one": 1}})
    for _ in range(5):
        with pytest.raises(ClientError):
            notify_one(pk, table, smtp, tls)
    assert read_request(table, submission).attempts == 1
    table.update_item(**{KEY: {PK: pk}, EXPRESSION: "SET lease_until = :zero", VALUES: {":zero": 0}})
    notify_one(pk, table, smtp, tls)
    assert len(messages) == 1
    assert read_request(table, submission).attempts == 2


def test_exhausted_smtp_budget_stops_automatic_sends(table, settings, submission, smtp_receiver):
    smtp, tls, messages = smtp_receiver
    accept(submission, table, settings)
    pk = f"REQUEST#{submission.request_id}"
    table.update_item(**{KEY: {PK: pk}, EXPRESSION: "SET attempts = :four", VALUES: {":four": 4}})
    notify_one(pk, table, smtp, tls)
    assert not messages
    assert read_request(table, submission).notification_status == "failed"


def test_concurrent_final_attempt_cannot_exceed_the_smtp_budget(table, settings, submission, smtp_receiver):
    smtp, tls, messages = smtp_receiver
    wrong = smtp.model_copy(update={"username": "incorrect-user"})
    accept(submission, table, settings)
    pk = f"REQUEST#{submission.request_id}"
    table.update_item(**{KEY: {PK: pk}, EXPRESSION: "SET attempts = :three", VALUES: {":three": 3}})
    def attempt(_):
        try:
            notify_one(pk, table, wrong, tls)
        except (ClientError, smtplib.SMTPAuthenticationError):
            pass
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(attempt, range(8)))
    assert read_request(table, submission).attempts == 4
    assert not messages
