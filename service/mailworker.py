# A scheduled Lambda finds pending requests and processes durable outgoing mail.
# A conditional transaction claims each row before any external operation.
# MIME bytes go to private versioned S3 before SES receives those exact bytes.
# Expired preparation leases can retry; an interrupted SES call becomes unknown.
# Reminders check the request revision once more immediately before dispatch.
import os
import re
from html import escape
import wire
import time
from datetime import datetime, timezone
from email.message import EmailMessage
from email.policy import SMTP
from email.utils import format_datetime

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
from store import (
    Store,
    Request,
    Mail,
    Conflict,
    PERIOD,
    ERROR,
    CODE,
    ArchivedEmail,
    admin_job,
)

BUCKET = "ARCHIVE_BUCKET"
BODY, VERSION = "Body", "VersionId"
TEMPLATE = "templates/approval.txt"


def archive_key(r, m):
    return f"email/{r.applicant_id}/{m.timestamp}.eml"


ACTIONS = (
    ("approve", "Approve"),
    ("advisor", "Refer to faculty advisor"),
    ("address", "Request university address"),
)


def linked_notice(body, origin):
    """Render generated action lines, escaping all other captured message text."""
    base = (
        re.escape(origin + "/admin?id=")
        + r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
    )
    lines = []
    for line in body.splitlines():
        label, separator, url = line.partition(": ")
        if not separator and re.fullmatch(base, line):
            label, url = "Review request", line
        elif not any(
            label == title and re.fullmatch(base + "&action=" + action, url)
            for action, title in ACTIONS
        ):
            lines.append(escape(line))
            continue
        lines.append(f'<a href="{escape(url, quote=True)}">{escape(label)}</a>')
    return "<br>\n".join(lines)


def compose(r, m, s3, passwords):
    admin = m.kind in {"notice", "reminder"}
    recipient = m.recipient if admin else r.form.email
    base = os.environ["ADMIN_URL"] + "/admin?id=" + str(r.form.request_id)
    if admin:
        subject = (
            "Pending solution request"
            if m.kind == "notice"
            else "Reminder: pending solution request"
        )
        body = "\n".join(
            [
                f"Review request from {r.form.name}" + (f" at {r.form.institution}." if r.form.institution else "."),
                base,
                *(f"{label}: {base}&action={action}" for action, label in ACTIONS),
            ]
        )
    elif m.kind == "ack":
        subject, body = (
            "Solution request received",
            f"We received your request. Your reference is {r.form.request_id}.",
        )
    elif m.kind == "rejected":
        subject, body = "Decision on your solution request", r.reason
    else:
        subject = "Your requested solutions"
        res = s3.get_object(
            Bucket=os.environ[BUCKET], Key=TEMPLATE, VersionId=r.template_version
        )
        body = res[BODY].read(150001).decode()
        if len(body.encode()) > 150000 or not body.strip():
            raise ValueError("Invalid template")
        if "{{password}}" not in body:
            raise ValueError("Missing password placeholder")
        entry = passwords.get_item(
            TableName=os.environ["PASSWORD_TABLE"],
            Key={wire.PK: {wire.S: "solutions"}},
            ConsistentRead=True,
        )[wire.ITEM]
        password = entry["password"][wire.S]
        if not password.strip():
            raise ValueError("Empty solution password")
        body = body.replace("{{password}}", password)
    msg = EmailMessage(policy=SMTP)
    msg["To"], msg["From"], msg["Subject"] = (
        recipient,
        os.environ["SES_SENDER"],
        subject,
    )
    msg["Date"] = format_datetime(datetime.fromtimestamp(m.updated, timezone.utc))
    msg["Message-ID"] = f"<{m.pk[5:]}@{os.environ['SES_SENDER'].split('@')[-1]}>"
    msg.set_content(body)
    if admin:
        msg.add_alternative(
            linked_notice(body, os.environ["ADMIN_URL"]), subtype="html"
        )
    return msg.as_bytes()


def deliver(db, m, s3, passwords, ses, now, admins):
    if m.state in {"sending", "preparing"} and now - m.updated < 300:
        return
    if m.state == "sending":
        m.state, m.error = "unknown", "Interrupted during SES submission"
        db.write(m)
        return
    if m.state not in {"queued", "preparing"}:
        return
    m.state, m.updated = "preparing", now
    db.write(m)
    r = db.get(m.request, Request)
    if (m.admin_sub and admins.get(m.admin_sub) != m.recipient) or (
        m.kind == "reminder" and r.status != "pending"
    ):
        m.state = "cancelled"
        db.write(m)
        return
    try:
        key = archive_key(r, m)
        args = dict(Bucket=os.environ[BUCKET], Key=key)
        try:
            raw = s3.get_object(**args)[BODY].read()
        except ClientError as e:
            if e.response[ERROR][CODE] not in {"404", "NoSuchKey", "NotFound"}:
                raise
            raw = compose(r, m, s3, passwords)
            s3.put_object(
                **args, Body=raw, ContentType="message/rfc822", IfNoneMatch="*"
            )
    except Exception as e:
        m.state, m.error = "failed", "Archive or preparation: " + type(e).__name__
        db.write(m)
        return
    m.state = "sending"
    # Check pending status and acquire the send claim in the same transaction.
    guards = []
    if m.kind == "reminder":
        from store import TABLE, KEY, PK, COND, VAL, S, N

        guards = [
            {
                "ConditionCheck": {
                    TABLE: db.table,
                    KEY: {PK: {S: r.pk}},
                    COND: "rev=:v",
                    VAL: {":v": {N: str(r.rev)}},
                }
            }
        ]
    archive_id = "email#" + m.timestamp
    archived = db.get(archive_id, ArchivedEmail)
    metadata = (
        []
        if archived
        else [
            ArchivedEmail(
                pk=archive_id,
                request=r.pk,
                applicant_id=r.applicant_id,
                mail_id=m.pk,
                object_key=key,
            )
        ]
    )
    db.write(m, *metadata, extra=guards)
    try:
        res = ses.send_raw_email(RawMessage={"Data": raw})
    except ClientError as e:
        code = e.response[ERROR][CODE]
        m.state = (
            "failed"
            if 400 <= e.response["ResponseMetadata"]["HTTPStatusCode"] < 500
            else "unknown"
        )
        m.error = "SES: " + code
    except Exception as e:
        m.state, m.error = "unknown", "SES: " + type(e).__name__
    else:
        m.state, m.provider_id = "accepted", res["MessageId"]
    m.updated = int(time.time())
    db.write(m)


def administrators(client):
    args = dict(UserPoolId=os.environ["POOL_ID"], GroupName="administrators")
    out = {}
    while True:
        page = client.list_users_in_group(**args)
        for u in page["Users"]:
            if not u[wire.ENABLED]:
                continue
            attrs = {a[wire.NAME]: a[wire.VALUE] for a in u["Attributes"]}
            if not attrs.get("email") or attrs.get("email_verified") != "true":
                raise ValueError("Allowlisted administrator needs verified email")
            out[attrs["sub"]] = attrs["email"]
        if not page.get(wire.NEXT_TOKEN):
            return out
        args[wire.NEXT_TOKEN] = page[wire.NEXT_TOKEN]


def queue_admin(db, r, admins, messages, now):
    for sub, address in admins.items():
        prior = [m for m in messages if m.admin_sub == sub and m.recipient == address]
        notices = [m for m in prior if m.kind == "notice"]
        reminders = [m for m in prior if m.kind == "reminder"]
        latest = max(reminders, key=lambda m: m.timestamp, default=None)
        due = (not latest and now >= r.due) or (
            latest
            and (
                (latest.state == "accepted" and now >= latest.updated + PERIOD)
                or latest.state == "cancelled"
            )
        )
        kinds = []
        if not notices:
            kinds.append("notice")
        if due and r.status == "pending":
            kinds.append("reminder")
        for kind in kinds:
            marker = latest.pk if kind == "reminder" and latest else "first"
            m = admin_job(r, kind, now, sub, address, marker)
            try:
                db.write(m)
            except Conflict:
                continue


def handler(event, context):
    from collections import defaultdict

    db = Store()
    now = int(time.time())
    admins = administrators(boto3.client("cognito-idp"))
    if not admins:
        print("No enabled administrators configured")
    groups = defaultdict(list)
    for m in db.rows("mail#", Mail):
        groups[m.request].append(m)
    for r in db.rows("req#", Request):
        if r.status == "pending":
            queue_admin(db, r, admins, groups[r.pk], now)
    s3, passwords = boto3.client("s3"), boto3.client("dynamodb")
    ses = boto3.client(
        "ses",
        config=Config(
            retries={"total_max_attempts": 1}, read_timeout=12, connect_timeout=3
        ),
    )
    for m in db.rows("mail#", Mail):
        if m.state not in {"queued", "sending", "preparing"}:
            continue
        if context and context.get_remaining_time_in_millis() < 22000:
            break
        try:
            deliver(db, m, s3, passwords, ses, now, admins)
        except Conflict:
            continue
