# Holds validated instructor submissions, decisions, and the durable mail queue.
# Each JSON record has an explicit DynamoDB revision for conditional updates.
# Transactions reserve quota and queue notifications atomically with submissions.
# Decisions race on the pending revision, so only one reviewer can win.
# A separate mail row for each message keeps request size bounded over time.
import consumer_domains
import hashlib
import os
from typing import Literal
from uuid import UUID, uuid4
from datetime import datetime, timezone
from collections.abc import Iterator

import boto3
from botocore.exceptions import ClientError
from pydantic import BaseModel, ConfigDict, EmailStr, Field, HttpUrl, UUID4

from wire import PK, S, ITEM, ERROR, CODE

REV, DATA = "rev", "data"
TABLE, KEY = "TableName", "Key"
N = "N"
COND, VAL, EXPR = "ConditionExpression", "ExpressionAttributeValues", "UpdateExpression"
PUT, UPDATE = "Put", "Update"
EXP = "expires_at"
PRESETS = {
    "advisor": "Please ask your faculty advisor to request the solutions.",
    "address": "Please use your university email address.",
}


class Applicant(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    request_id: UUID4
    name: str = Field(min_length=2, max_length=160)
    email: EmailStr
    institution: str = Field(default="", max_length=250)


class Submission(Applicant):
    institution: str = Field(min_length=2, max_length=250)
    role: str = Field(min_length=2, max_length=160)
    profile_url: HttpUrl = Field(max_length=1000)
    subject: str = Field(default="Instructor materials request", max_length=200)
    undergraduates: int = Field(strict=True, ge=0, le=1_000_000)
    graduates: int = Field(strict=True, ge=0, le=1_000_000)
    in_united_states: bool = Field(strict=True)
    message: str = Field(min_length=10, max_length=5000)
    website: str = Field(default="", max_length=500)


class Record(BaseModel):
    pk: str
    rev: int = 0


class Request(Record):
    form: Submission | Applicant
    entered_by: str = ""
    applicant_id: str
    created: int
    due: int
    status: Literal["pending", "approved", "rejected"] = "pending"
    decided: int = 0
    actor: str = ""
    reason: str = ""
    choice: str = ""
    template_version: str = ""


class Mail(Record):
    request: str
    kind: Literal["ack", "notice", "reminder", "approved", "rejected"]
    timestamp: str
    state: Literal[
        "queued", "preparing", "sending", "accepted", "failed", "unknown", "cancelled"
    ] = "queued"
    updated: int = 0
    admin_sub: str = ""
    recipient: str = ""
    resolved_by: str = ""
    resolution: str = ""
    provider_id: str = ""
    error: str = ""


class ArchivedEmail(Record):
    request: str
    applicant_id: str
    mail_id: str
    object_key: str


class Conflict(Exception):
    pass


class Limited(Exception):
    pass


PERIOD = 3 * 86400


def job(r, kind, now):
    stamp = datetime.fromtimestamp(now, timezone.utc).strftime("%Y%m%dT%H%M%S")
    return Mail(
        pk="mail#" + str(uuid4()),
        request=r.pk,
        kind=kind,
        timestamp=f"{stamp}-{uuid4().hex}",
    )


def admin_job(r, kind, now, sub, address, marker="first"):
    m = job(r, kind, now)
    identity = "|".join([r.pk, sub, address, kind, marker])
    m.pk = "mail#" + str(UUID(bytes=hashlib.sha256(identity.encode()).digest()[:16]))
    m.admin_sub, m.recipient = sub, address
    return m


class Store:
    def __init__(self, client=None, table=None):
        self.db = client or boto3.client("dynamodb")
        self.table = table or os.environ["REQUEST_TABLE"]

    def get(self, pk, cls):
        row = self.db.get_item(
            TableName=self.table, Key={PK: {S: pk}}, ConsistentRead=True
        ).get(ITEM)
        return cls.model_validate_json(row[DATA][S]) if row else None

    def rows(self, prefix, cls) -> Iterator:
        for page in self.db.get_paginator("scan").paginate(
            TableName=self.table,
            ConsistentRead=True,
            FilterExpression="begins_with(pk,:p)",
            ExpressionAttributeValues={":p": {S: prefix}},
        ):
            yield from (cls.model_validate_json(row[DATA][S]) for row in page["Items"])

    def write(self, *records, extra=()):
        ops = []
        for rec in records:
            nxt = rec.model_copy(update={REV: rec.rev + 1})
            put = {
                TABLE: self.table,
                ITEM: {
                    PK: {S: rec.pk},
                    REV: {N: str(nxt.rev)},
                    DATA: {S: nxt.model_dump_json()},
                },
                COND: "attribute_not_exists(pk)",
            }
            if rec.rev:
                put.update({COND: "rev = :r", VAL: {":r": {N: str(rec.rev)}}})
            ops.append({PUT: put})
        try:
            self.db.transact_write_items(TransactItems=[*ops, *extra])
        except ClientError as e:
            if e.response[ERROR][CODE] != "TransactionCanceledException":
                raise
            reasons = e.response.get("CancellationReasons", [])
            if (
                extra
                and UPDATE in extra[-1]
                and reasons
                and reasons[-1].get(CODE) == "ConditionalCheckFailed"
            ):
                raise Limited from e
            if any(
                x.get(CODE) in {"ConditionalCheckFailed", "TransactionConflict"}
                for x in reasons
            ):
                raise Conflict from e
            raise
        for rec in records:
            rec.rev += 1

    def submit(self, form, now, recipients, *, entered_by=""):
        pk = "req#" + str(form.request_id)

        def duplicate():
            old = self.get(pk, Request)
            if old and old.form != form:
                raise Conflict
            return old is not None

        if duplicate():
            return
        if not entered_by and form.email.rpartition("@")[2].lower().encode("idna").decode("ascii") in consumer_domains.domains():
            raise consumer_domains.InstitutionalAddressRequired
        # Opaque stable applicant identifier; the private table owns the mapping.
        applicant = hashlib.sha256(form.email.casefold().encode()).hexdigest()
        r = Request(
            pk=pk, form=form, entered_by=entered_by, applicant_id=applicant, created=now, due=now + PERIOD
        )
        quota = {
            UPDATE: {
                TABLE: self.table,
                KEY: {PK: {S: f"quota#{now // 86400}"}},
                EXPR: "SET expires_at=:end ADD used :one",
                COND: "attribute_not_exists(used) OR used < :max",
                VAL: {
                    ":end": {N: str(now + 172800)},
                    ":one": {N: "1"},
                    ":max": {N: os.getenv("DAILY_LIMIT", "100")},
                },
            }
        }
        notices = []
        for sub, address in recipients().items():
            notice = admin_job(r, "notice", now, sub, address)
            notices.append(notice)
        if not notices or len(notices) > 97:
            raise RuntimeError("Configure 1 to 97 administrators")
        try:
            self.write(r, job(r, "ack", now), *notices, extra=[quota])
        except (Conflict, Limited):
            if not duplicate():
                raise

    def decide(self, r, choice, reason, actor, version, now):
        if r.status != "pending":
            raise Conflict
        if choice not in {*PRESETS, "custom", "approve"}:
            raise ValueError("Unknown decision")
        if choice == "custom" and not 1 <= len(reason.strip()) <= 1000:
            raise ValueError("Enter a reason (1–1000 characters)")
        r.status = "approved" if choice == "approve" else "rejected"
        r.actor, r.decided, r.choice, r.template_version = actor, now, choice, version
        r.reason = PRESETS.get(choice, reason.strip() if choice == "custom" else "")
        self.write(r, job(r, r.status, now))
