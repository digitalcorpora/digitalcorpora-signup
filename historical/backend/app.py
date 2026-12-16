# Receives instructor requests for the static DigitalCorpora publishing site.
# Pydantic validates submissions before DynamoDB durably records accepted requests.
# A DynamoDB Stream invokes the independent SMTP notification handler afterward.
# Conditional writes make browser retries idempotent and lease competing senders.
# SMTP uses verified TLS and a single Secrets Manager credential/configuration record.
# Notification failures remain visible and retryable without losing the request.
# The handlers require no WordPress, SES, customer VPC, or CloudFront deployment.
from __future__ import annotations

import base64
from datetime import datetime, timezone
from decimal import Decimal
from email.message import EmailMessage
import hashlib
import json
import os
import smtplib
import ssl
import time
from typing import Literal
from uuid import UUID

import boto3
from botocore.exceptions import ClientError
from pydantic import BaseModel, ConfigDict, EmailStr, Field, HttpUrl, SecretStr, UUID4, ValidationError, field_validator

PK, STATUS, LEASE, ATTEMPTS, LAST_ERROR = "pk", "notification_status", "lease_until", "attempts", "last_error"
ITEM, KEY, TABLE_NAME = "Item", "Key", "TableName"
EXPRESSION, VALUES, NAMES, CONDITION = "UpdateExpression", "ExpressionAttributeValues", "ExpressionAttributeNames", "ConditionExpression"
BODY, HEADERS, STATUS_CODE, ENCODED = "body", "headers", "statusCode", "isBase64Encoded"
CONTENT_TYPE, ORIGIN = "content-type", "origin"
REQUEST_CONTEXT, HTTP, METHOD = "requestContext", "http", "method"
RECORDS, EVENT_NAME, DYNAMODB, KEYS, SEQUENCE, STRING = "Records", "eventName", "dynamodb", "Keys", "SequenceNumber", "S"
BATCH_FAILURES, ITEM_IDENTIFIER = "batchItemFailures", "itemIdentifier"
SECRET_ID, SECRET_STRING = "SecretId", "SecretString"
MESSAGE, REFERENCE = "message", "reference"
ERROR, CODE = "Error", "Code"
TRANSACT_ITEMS, PUT, UPDATE, CANCELLATIONS = "TransactItems", "Put", "Update", "CancellationReasons"
RATE_COUNT = "request_count"
UNDERGRADUATES, GRADUATES = "undergraduates", "graduates"
MAX_NOTIFICATION_ATTEMPTS = 4
CONSUMER_DOMAINS = frozenset({"gmail.com", "googlemail.com", "yahoo.com", "hotmail.com", "outlook.com", "live.com", "aol.com", "icloud.com", "proton.me", "protonmail.com"})


class Submission(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    request_id: UUID4
    name: str = Field(min_length=2, max_length=160)
    email: EmailStr
    institution: str = Field(min_length=2, max_length=250)
    role: str = Field(min_length=2, max_length=160)
    profile_url: HttpUrl = Field(max_length=1000)
    subject: str = Field(default="Instructor materials request", max_length=200)
    undergraduates: int = Field(ge=0, le=1_000_000, strict=True)
    graduates: int = Field(ge=0, le=1_000_000, strict=True)
    in_united_states: bool = Field(strict=True)
    message: str = Field(min_length=10, max_length=5000)
    website: str = Field(default="", max_length=500)

    @field_validator("email")
    @classmethod
    def institutional_email(cls, value: str) -> str:
        if value.rsplit("@", 1)[1].lower() in CONSUMER_DOMAINS:
            raise ValueError("Use your institutional email address.")
        return value

    @field_validator("name", "institution", "role", "subject")
    @classmethod
    def single_line(cls, value: str) -> str:
        if any(ord(char) < 32 for char in value):
            raise ValueError("This field must be a single line of text.")
        return value

    def digest(self) -> str:
        return hashlib.sha256(json.dumps(self.model_dump(mode="json", exclude={"request_id", "website"}), sort_keys=True).encode()).hexdigest()


class StoredRequest(BaseModel):
    pk: str
    submission: Submission
    payload_hash: str
    created_at: str
    expires_at: int
    notification_status: Literal["pending", "sending", "sent", "failed"] = "pending"
    lease_until: int = 0
    attempts: int = 0
    last_error: str = ""

    @field_validator("submission", mode="before")
    @classmethod
    def stored_numbers(cls, value):
        if isinstance(value, dict):
            value = value.copy()
            for field in (UNDERGRADUATES, GRADUATES):
                number = value.get(field)
                if isinstance(number, Decimal) and number == int(number):
                    value[field] = int(number)
        return value


class Settings(BaseModel):
    table_name: str
    secret_id: str
    allowed_origins: list[str]
    daily_limit: int = Field(default=100, ge=1, le=10000)
    retention_days: int = Field(default=365, ge=1, le=3650)

    @classmethod
    def environment(cls) -> Settings:
        return cls(table_name=os.environ["REQUEST_TABLE"], secret_id=os.environ["SMTP_SECRET_ID"], allowed_origins=os.environ["ALLOWED_ORIGINS"].split(","), daily_limit=int(os.environ.get("DAILY_REQUEST_LIMIT", "100")), retention_days=int(os.environ.get("RETENTION_DAYS", "365")))


class SMTPSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    host: str = Field(min_length=1)
    port: int = Field(default=587, ge=1, le=65535)
    mode: Literal["starttls", "ssl"] = "starttls"
    username: str = Field(min_length=1)
    password: SecretStr
    sender: EmailStr
    recipient: EmailStr


class HTTPRequest(BaseModel):
    method: str = Field(alias=METHOD)


class RequestContext(BaseModel):
    http: HTTPRequest = Field(alias=HTTP)


class FunctionEvent(BaseModel):
    body: str = Field(default="", alias=BODY, max_length=24000)
    headers: dict[str, str] = Field(default_factory=dict, alias=HEADERS)
    is_base64_encoded: bool = Field(default=False, alias=ENCODED)
    request_context: RequestContext = Field(alias=REQUEST_CONTEXT)


class StringAttribute(BaseModel):
    value: str = Field(alias=STRING)


class StreamKeys(BaseModel):
    pk: StringAttribute = Field(alias=PK)


class StreamChange(BaseModel):
    keys: StreamKeys = Field(alias=KEYS)
    sequence: str = Field(alias=SEQUENCE)


class StreamRecord(BaseModel):
    event_name: str = Field(alias=EVENT_NAME)
    dynamodb: StreamChange = Field(alias=DYNAMODB)


class NotificationEvent(BaseModel):
    records: list[StreamRecord] = Field(default_factory=list, alias=RECORDS)
    retry_request_id: UUID | None = None


class RateLimitExceeded(Exception):
    """The atomic daily accepted-request budget is exhausted."""


def response(code: int, message: str, reference: str = "") -> dict:
    return {STATUS_CODE: code, HEADERS: {"Content-Type": "application/json", "Cache-Control": "no-store"}, BODY: json.dumps({MESSAGE: message, REFERENCE: reference})}


def is_conditional(error: ClientError) -> bool:
    return error.response[ERROR][CODE] == "ConditionalCheckFailedException"


def accept(submission: Submission, table, settings: Settings) -> bool:
    """Return whether a new request was stored; reject reuse with different content."""
    key = f"REQUEST#{submission.request_id}"
    existing = table.get_item(**{KEY: {PK: key}, "ConsistentRead": True}).get(ITEM)
    if existing:
        if StoredRequest.model_validate(existing).payload_hash != submission.digest():
            raise ValueError("The request reference was already used for different details.")
        return False
    now = int(time.time())
    day = datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%d")
    stored = StoredRequest(pk=key, submission=submission, payload_hash=submission.digest(), created_at=datetime.fromtimestamp(now, timezone.utc).isoformat(), expires_at=now + settings.retention_days * 86400)
    for attempt in range(6):
        try:
            table.meta.client.transact_write_items(**{TRANSACT_ITEMS: [
                {PUT: {TABLE_NAME: table.name, ITEM: stored.model_dump(mode="json"), CONDITION: f"attribute_not_exists({PK})"}},
                {UPDATE: {TABLE_NAME: table.name, KEY: {PK: f"RATE#{day}"}, EXPRESSION: "SET expires_at = :expiry ADD #count :one", CONDITION: "attribute_not_exists(#count) OR #count < :limit", NAMES: {"#count": RATE_COUNT}, VALUES: {":expiry": now + 172800, ":one": 1, ":limit": settings.daily_limit}}},
            ]})
            return True
        except ClientError as error:
            if error.response[ERROR][CODE] != "TransactionCanceledException":
                raise
            item = table.get_item(**{KEY: {PK: key}, "ConsistentRead": True}).get(ITEM)
            if item:
                if StoredRequest.model_validate(item).payload_hash != stored.payload_hash:
                    raise ValueError("The request reference was already used for different details.") from error
                return False
            reasons = error.response.get(CANCELLATIONS, [])
            if len(reasons) > 1 and reasons[1].get(CODE) == "ConditionalCheckFailed":
                raise RateLimitExceeded from error
            if attempt == 5:
                raise
            time.sleep(0.01 * 2 ** attempt)
    raise RuntimeError("Request transaction did not complete.")


def submit_handler(event, _context):
    try:
        request = FunctionEvent.model_validate(event)
        settings = Settings.environment()
        headers = {key.lower(): value for key, value in request.headers.items()}
        if request.request_context.http.method != "POST":
            return response(405, "Use POST to submit a request.")
        if headers.get(ORIGIN) not in settings.allowed_origins:
            return response(403, "This website is not permitted to submit requests.")
        if headers.get(CONTENT_TYPE, "").split(";")[0].lower() != "application/json":
            return response(415, "Submit the request as JSON.")
        body = base64.b64decode(request.body, validate=True) if request.is_base64_encoded else request.body.encode()
        if len(body) > 16000:
            return response(413, "The request is too large.")
        submission = Submission.model_validate_json(body)
        if submission.website:
            return response(202, "Request received.")
        table = boto3.resource("dynamodb").Table(settings.table_name)
        accept(submission, table, settings)
        return response(202, "Your request has been saved for review.", str(submission.request_id))
    except ValidationError as error:
        fields = sorted({str(item["loc"][0]) for item in error.errors() if item["loc"]})
        return response(400, "Please check these fields: " + ", ".join(fields))
    except (ValueError, UnicodeError) as error:
        return response(400, "The request could not be validated. Check your details and reference.")
    except RateLimitExceeded:
        return response(429, "The daily request limit has been reached. Please try again tomorrow or email the project.")
    except ClientError as error:
        print(f"Request storage failed: {type(error).__name__}")
        return response(503, "Requests are temporarily unavailable. Please try again later.")
    except Exception as error:
        print(f"Request service failed: {type(error).__name__}")
        return response(503, "Requests are temporarily unavailable. Please try again later.")


def send_email(stored: StoredRequest, smtp: SMTPSettings, tls_context: ssl.SSLContext | None = None) -> None:
    request = stored.submission
    message = EmailMessage()
    message["From"], message["To"], message["Reply-To"] = str(smtp.sender), str(smtp.recipient), str(request.email)
    message["Subject"] = f"[DigitalCorpora] {request.subject or 'Instructor materials request'}"
    message["Message-ID"] = f"<instructor-{request.request_id}@digitalcorpora.org>"
    message.set_content("\n".join((f"Request: {request.request_id}", f"Name: {request.name}", f"Email: {request.email}", f"Institution: {request.institution}", f"Role: {request.role}", f"Profile: {request.profile_url}", f"Undergraduates: {request.undergraduates}", f"Graduates: {request.graduates}", f"United States: {'Yes' if request.in_united_states else 'No'}", "", request.message)))
    context = tls_context or ssl.create_default_context()
    transport = smtplib.SMTP_SSL(smtp.host, smtp.port, timeout=15, context=context) if smtp.mode == "ssl" else smtplib.SMTP(smtp.host, smtp.port, timeout=15)
    with transport as connection:
        if smtp.mode == "starttls":
            connection.starttls(context=context)
        connection.login(smtp.username, smtp.password.get_secret_value())
        connection.send_message(message)


def notify_one(pk: str, table, smtp: SMTPSettings, tls_context: ssl.SSLContext | None = None) -> None:
    item = table.get_item(**{KEY: {PK: pk}, "ConsistentRead": True}).get(ITEM)
    if not item:
        raise ValueError("Request no longer exists.")
    stored = StoredRequest.model_validate(item)
    if stored.notification_status == "sent":
        return
    now = int(time.time())
    if stored.attempts >= MAX_NOTIFICATION_ATTEMPTS:
        table.update_item(**{KEY: {PK: pk}, EXPRESSION: "SET #status = :failed", CONDITION: "#status <> :sent AND lease_until < :now", NAMES: {"#status": STATUS}, VALUES: {":failed": "failed", ":sent": "sent", ":now": now}})
        return
    try:
        table.update_item(**{KEY: {PK: pk}, EXPRESSION: "SET #status = :sending, lease_until = :lease ADD attempts :one", CONDITION: "#status <> :sent AND attempts < :maximum AND (attribute_not_exists(lease_until) OR lease_until < :now)", NAMES: {"#status": STATUS}, VALUES: {":sending": "sending", ":sent": "sent", ":lease": now + 90, ":now": now, ":one": 1, ":maximum": MAX_NOTIFICATION_ATTEMPTS}})
    except ClientError as error:
        if not is_conditional(error):
            raise
        latest = StoredRequest.model_validate(table.get_item(**{KEY: {PK: pk}, "ConsistentRead": True})[ITEM])
        if latest.notification_status == "sent":
            return
        if latest.attempts >= MAX_NOTIFICATION_ATTEMPTS and latest.lease_until < int(time.time()):
            table.update_item(**{KEY: {PK: pk}, EXPRESSION: "SET #status = :failed", CONDITION: "#status <> :sent AND lease_until < :now", NAMES: {"#status": STATUS}, VALUES: {":failed": "failed", ":sent": "sent", ":now": int(time.time())}})
            return
        raise  # A live competing sender owns the lease; the stream must retry later.
    try:
        send_email(stored, smtp, tls_context)
    except Exception as error:
        # Persist only the exception class; provider messages may contain private data.
        table.update_item(**{KEY: {PK: pk}, EXPRESSION: "SET #status = :failed, lease_until = :zero, last_error = :error", NAMES: {"#status": STATUS}, VALUES: {":failed": "failed", ":zero": 0, ":error": type(error).__name__}})
        raise
    table.update_item(**{KEY: {PK: pk}, EXPRESSION: "SET #status = :sent, lease_until = :zero, last_error = :empty", NAMES: {"#status": STATUS}, VALUES: {":sent": "sent", ":zero": 0, ":empty": ""}})


def notify_handler(event, _context):
    notification = NotificationEvent.model_validate(event)
    settings = Settings.environment()
    table = boto3.resource("dynamodb").Table(settings.table_name)
    raw = boto3.client("secretsmanager").get_secret_value(**{SECRET_ID: settings.secret_id})[SECRET_STRING]
    smtp = SMTPSettings.model_validate_json(raw)
    if notification.retry_request_id:
        notify_one(f"REQUEST#{notification.retry_request_id}", table, smtp)
        return {BATCH_FAILURES: []}
    failed = []
    for record in notification.records:
        key = record.dynamodb.keys.pk.value
        if record.event_name != "INSERT" or not key.startswith("REQUEST#"):
            continue
        try:
            notify_one(key, table, smtp)
        except Exception as error:
            print(f"Notification retry required: {type(error).__name__}")
            failed.append({ITEM_IDENTIFIER: record.dynamodb.sequence})
    return {BATCH_FAILURES: failed}
