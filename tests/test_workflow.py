# Exercises the public contract, decision races, reminders and mail recovery.
# Requests and versioned MIME archives pass through DynamoDB Local and MinIO.
# SES is replaced at the delivery boundary to inspect the archived bytes at send.
# Authentication tests exercise redirects and authorization before data access.
# All identities, passwords and messages in these tests are synthetic.
import os
from uuid import uuid4
from urllib.parse import parse_qs, urlparse
from email import policy
from email.parser import BytesParser
from concurrent.futures import ThreadPoolExecutor

import pytest
import consumer_domains
import api, auth, dashboard
from mailworker import deliver, queue_admin, TEMPLATE, archive_key
from store import Request, Mail, Submission, Conflict, Limited, PERIOD, PRESETS

ADMINS = {"one": "one@example.org", "two": "two@example.org"}


def form():
    return Submission(
        request_id=uuid4(),
        name="<Instructor>",
        email="synthetic-instructor@example.org",
        institution="Example U",
        role="Teacher",
        profile_url="https://example.org/profile",
        undergraduates=12,
        graduates=3,
        in_united_states=True,
        message="For an example course",
    )


def test_consumer_address_denied_before_writes(services):
    db, _, _ = services
    f = form()
    f.email = "instructor+class@GMAIL.com"
    with pytest.raises(consumer_domains.InstitutionalAddressRequired):
        db.submit(f, 1000, lambda: ADMINS)
    assert db.db.scan(TableName=db.table)["Count"] == 0
    f.email = "instructor@gmail.com.example.org"
    db.submit(f, 1000, lambda: ADMINS)
    assert db.get("req#" + str(f.request_id), Request)


def submit(db):
    f = form()
    db.submit(f, 1000, lambda: ADMINS)
    return db.get("req#" + str(f.request_id), Request)


def test_decision_race_and_quota(services, monkeypatch):
    db, _, _ = services
    monkeypatch.setenv("DAILY_LIMIT", "1")
    r = submit(db)
    db.submit(r.form, 1000, lambda: ADMINS)
    with pytest.raises(Limited):
        submit(db)
    copies = [db.get(r.pk, Request), db.get(r.pk, Request)]

    def decide(entry):
        try:
            db.decide(entry, "advisor", "", "operator", "", 2000)
            return True
        except Conflict:
            return False

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(decide, copies)) == [False, True]
    jobs = list(db.rows("mail#", Mail))
    assert sorted(m.kind for m in jobs) == ["ack", "notice", "notice", "rejected"]
    assert db.get(r.pk, Request).reason == PRESETS["advisor"]
    html = dashboard.overview([db.get(r.pk, Request)], jobs)
    assert "&lt;Instructor&gt;" in html and "<Instructor>" not in html


@pytest.mark.parametrize("choice", ["address", "custom"])
def test_rejection_reasons(services, choice):
    db, _, _ = services
    r = submit(db)
    with pytest.raises(ValueError):
        db.decide(r, "custom", " ", "operator", "", 2000)
    db.decide(r, choice, "A stated reason", "operator", "", 2000)
    assert db.get(r.pk, Request).reason == PRESETS.get(choice, "A stated reason")


def test_approval_archived_before_ses(services):
    db, s3, passwords = services
    r = submit(db)
    bucket = os.environ["ARCHIVE_BUCKET"]
    version = s3.put_object(
        Bucket=bucket, Key=TEMPLATE, Body=b"Access code {{password}}"
    )["VersionId"]
    s3.put_object(Bucket=bucket, Key=TEMPLATE, Body=b"Different template")
    db.decide(r, "approve", "", "operator", version, 2000)
    m = next(m for m in db.rows("mail#", Mail) if m.kind == "approved")

    class Receiver:
        def send_raw_email(self, RawMessage):
            raw = s3.get_object(Bucket=bucket, Key=archive_key(r, m))["Body"].read()
            assert raw == RawMessage["Data"]
            msg = BytesParser(policy=policy.default).parsebytes(raw)
            assert (
                msg.get_content().strip() == "Access code synthetic-example"
                and msg["To"] == r.form.email
            )
            return {"MessageId": "local-acceptance"}

    deliver(db, m, s3, passwords, Receiver(), 2001, ADMINS)
    assert m.state == "failed" and not m.provider_id
    passwords.put_item(
        TableName=os.environ["PASSWORD_TABLE"],
        Item={"pk": {"S": "solutions"}, "password": {"S": "synthetic-example"}},
    )
    m.state = "queued"
    db.write(m)
    deliver(db, m, s3, passwords, Receiver(), 2002, ADMINS)
    assert db.get(m.pk, Mail).provider_id == "local-acceptance"


def test_reminders_and_ambiguous_send(services):
    db, s3, pw = services
    r = submit(db)

    def tick(now):
        queue_admin(db, r, ADMINS, list(db.rows("mail#", Mail)), now)
        return [m for m in db.rows("mail#", Mail) if m.kind == "reminder"]

    assert not tick(r.due - 1)
    first = tick(r.due)
    assert len(first) == len(tick(r.due)) == 2 and {m.recipient for m in first} == set(
        ADMINS.values()
    )

    class Uncertain:
        def send_raw_email(self, RawMessage):
            raise TimeoutError

    deliver(db, first[0], s3, pw, Uncertain(), r.due, ADMINS)
    assert db.get(first[0].pk, Mail).state == "unknown"
    first[1].state = "accepted"
    first[1].updated = r.due + 8
    db.write(first[1])
    assert len(tick(r.due + PERIOD)) == 2
    later = tick(r.due + PERIOD + 8)
    assert len(later) == 3
    db.decide(r, "address", "", "admin", "", r.due + PERIOD + 9)
    queued = next(m for m in later if m.state == "queued")
    deliver(db, queued, s3, pw, Uncertain(), r.due + PERIOD + 10, ADMINS)
    assert queued.state == "cancelled"


def test_login_and_read_only_links(monkeypatch):
    for k, v in dict(
        CLIENT_ID="client",
        ADMIN_URL="https://signup.example.org",
        COGNITO_URL="https://auth.example.org",
    ).items():
        monkeypatch.setenv(k, v)
    rid = str(uuid4())
    event = {
        "requestContext": {"http": {"method": "GET"}},
        "rawPath": "/admin",
        "queryStringParameters": {"id": rid, "action": "approve"},
    }
    login = api.handler(event, None)
    q = parse_qs(urlparse(login["headers"]["location"]).query)
    assert login["statusCode"] == 303 and q["code_challenge_method"] == ["S256"]
    assert "HttpOnly" in login["cookies"][0]
    event.update(
        rawPath="/callback",
        cookies=[login["cookies"][0].split(";")[0]],
        queryStringParameters={"state": "wrong"},
    )
    assert api.handler(event, None)["statusCode"] == 403
    event.update(rawPath="/decision")
    assert api.handler(event, None)["statusCode"] == 404
    event["requestContext"]["http"]["method"] = "POST"
    assert api.handler(event, None)["statusCode"] == 403
    event["headers"] = {"origin": "https://signup.example.org"}
    assert api.handler(event, None)["statusCode"] == 401


def test_overlapping_scans_do_not_duplicate_initial_notifications(services):
    db, _, _ = services
    r = submit(db)
    # This scheduler saw the mail table just before the submission transaction.
    queue_admin(db, r, ADMINS, [], r.created)
    notices = [m for m in db.rows("mail#", Mail) if m.kind == "notice"]
    assert sorted(m.recipient for m in notices) == sorted(ADMINS.values())


def test_admin_access_requires_current_membership(monkeypatch):
    import boto3
    from botocore.stub import Stubber

    client = boto3.client(
        "cognito-idp",
        region_name="us-east-1",
        aws_access_key_id="integration",
        aws_secret_access_key="synthetic-local-only",
    )
    pool = "us-east-1_test"
    monkeypatch.setenv("POOL_ID", pool)
    monkeypatch.setattr(auth.boto3, "client", lambda _: client)
    user = {
        "Username": "test",
        "UserAttributes": [{"Name": "sub", "Value": "test-admin"}],
    }
    args = {"Username": "test", "UserPoolId": pool}
    with Stubber(client) as stub:
        for groups in ([], [{"GroupName": "administrators"}]):
            stub.add_response("get_user", user, {"AccessToken": "example"})
            stub.add_response("admin_get_user", {**user, "Enabled": True}, args)
            stub.add_response("admin_list_groups_for_user", {"Groups": groups}, args)
        with pytest.raises(PermissionError):
            auth.principal("example")
        assert auth.principal("example") == "test-admin"
        stub.assert_no_pending_responses()
