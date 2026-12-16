# Renders the protected request dashboard as plain accessible server-side HTML.
# Lists pending and historical requests and computes statistics over all records.
# Each detail page displays applicant data, the recorded decision, and mail history.
# Email deep links select a review action but only a same-origin POST decides.
# Escape every dynamic HTML value, including all applicant-supplied text.
import csv
from io import StringIO
from collections import Counter
from datetime import datetime, timezone
from html import escape
import time
from store import PRESETS, Submission
from uuid import uuid4
from layout import document


def esc(v):
    return escape(str(v), quote=True)


def date(n):
    return datetime.fromtimestamp(n, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def table(title, heads, rows):
    return (
        f'<div tabindex="0" role="region" aria-label="{esc(title)}"><table class="pure-table pure-table-horizontal"><caption>{esc(title)}</caption><thead><tr>'
        + "".join(f'<th scope="col">{esc(h)}</th>' for h in heads)
        + "</tr></thead><tbody>"
        + "".join(
            "<tr>" + "".join("<td>" + v + "</td>" for v in row) + "</tr>"
            for row in rows
        )
        + "</tbody></table></div>"
    )


def page(title, body):
    return document(
        title,
        body,
        '<form method="post" action="/logout"><button class="pure-button">Sign out</button></form>',
    )


def add_applicant(values=None, error=""):
    values = values or {}
    return page("Add applicant", f'''<p><a href="/admin">All requests</a></p>
<p>Add a pending request using any email address. The applicant will receive a reference number.</p>
<form class="pure-form" method="post" action="/admin/new">
<input type="hidden" name="request_id" value="{esc(values.get('request_id') or uuid4())}">
<label>Name <input name="name" required minlength="2" maxlength="160" value="{esc(values.get('name', ''))}"></label>
<label>Email address <input name="email" type="email" required value="{esc(values.get('email', ''))}"></label>
<label>Institution (optional) <input name="institution" maxlength="250" value="{esc(values.get('institution', ''))}"></label>
<p role="alert">{esc(error)}</p>
<button class="pure-button pure-button-primary">Add applicant</button></form>''')


def lookup(message=""):
    return f"""<form class="pure-form request-search" role="search" action="/admin" method="get">
<label for="reference">Request reference number</label>
<input id="reference" name="id" required type="search" spellcheck="false" maxlength="80">
<button class="pure-button pure-button-primary">Find request</button></form>
<p><a href="/admin/requests.csv" download>Download all requests (CSV)</a></p>
{f"<p>{esc(message)}</p>" if message else ""}"""


EXPORT_FIELDS = (
    "name",
    "email",
    "institution",
    "role",
    "profile_url",
    "subject",
    "undergraduates",
    "graduates",
    "in_united_states",
    "message",
)


def requests_csv(requests):
    def timestamp(n):
        return datetime.fromtimestamp(n, timezone.utc).isoformat() if n else ""

    def cell(value):
        # Keep spreadsheet software from evaluating untrusted applicant text.
        if isinstance(value, str) and (
            value.startswith(("\t", "\n", "\r"))
            or value.lstrip().startswith(("=", "+", "-", "@", "＝", "＋", "－", "＠"))
        ):
            return "'" + value
        return value

    output = StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(
        (
            "reference",
            "submitted_utc",
            *EXPORT_FIELDS,
            "status",
            "decided_utc",
            "reviewer_id",
            "decision",
            "rejection_reason",
        )
    )
    for r in requests:
        fields = r.form.model_dump(mode="json")
        writer.writerow(
            cell(v)
            for v in (
                r.form.request_id,
                timestamp(r.created),
                *(fields.get(k) for k in EXPORT_FIELDS),
                r.status,
                timestamp(r.decided),
                r.actor,
                r.choice,
                r.reason,
            )
        )
    return output.getvalue()


def overview(requests, mail):
    now = int(time.time())
    pending = [r for r in requests if r.status == "pending"]
    decided = [r for r in requests if r.decided]
    approved = [r for r in decided if r.status == "approved"]
    stats = [
        ("Pending", len(pending)),
        (
            "Oldest pending (days)",
            max(((now - r.created) // 86400 for r in pending), default=0),
        ),
        ("Approved", len(approved)),
        ("Rejected", len(decided) - len(approved)),
        (
            "Mean decision time (hours)",
            round(sum(r.decided - r.created for r in decided) / len(decided) / 3600, 1)
            if decided
            else "—",
        ),
        ("Undergraduates on approvals", sum(r.form.undergraduates for r in approved if isinstance(r.form, Submission))),
        ("Graduates on approvals", sum(r.form.graduates for r in approved if isinstance(r.form, Submission))),
        (
            "Reminder emails accepted by SES",
            sum(m.kind == "reminder" and m.state == "accepted" for m in mail),
        ),
    ]
    stats.extend(
        (f"Requests in {k}", v)
        for k, v in sorted(Counter(date(r.created)[:7] for r in requests).items())
    )
    stats.extend(
        (f"Rejected: {k}", v)
        for k, v in Counter(r.reason for r in decided if r.status == "rejected").items()
    )
    stats.extend((f"Email {k}", v) for k, v in Counter(m.state for m in mail).items())

    def rows(items):
        return [
            (
                f'<a href="/admin?id={r.form.request_id}">{esc(r.form.name)}</a>',
                esc(r.form.institution),
                date(r.created),
                esc(r.status),
            )
            for r in items
        ]

    heads = ["Applicant", "Institution", "Received", "Status"]
    return page(
        "Solution requests",
        '<p><a class="pure-button" href="/admin/new">Add applicant</a></p>'
        + lookup()
        + table(
            "Pending requests", heads, rows(sorted(pending, key=lambda r: r.created))
        )
        + table(
            "Decision history", heads, rows(sorted(decided, key=lambda r: -r.decided))
        )
        + table(
            "Statistics", ["Measure", "Value"], [(esc(k), esc(v)) for k, v in stats]
        ),
    )


def detail(r, mail, action):
    form = r.form
    fields = form.model_dump(mode="json", exclude={"website"})
    fields.update(
        status=r.status,
        received=date(r.created),
        reminder_emails_accepted=sum(
            m.kind == "reminder" and m.state == "accepted" for m in mail
        ),
    )
    if r.entered_by:
        fields["entered_by_administrator"] = r.entered_by
    if r.decided:
        fields.update(
            decided=date(r.decided),
            administrator=r.actor,
            reason=r.reason,
            template_version=r.template_version,
        )
    body = '<a href="/admin">All requests</a>' + table(
        "Request details",
        ["Field", "Value"],
        [(esc(k.replace("_", " ")), esc(v)) for k, v in fields.items()],
    )
    if r.status == "pending":
        buttons = {"approve": "Approve and send solutions", **PRESETS}
        body += f'<form class="pure-form decision" method="post" action="/decision"><input type="hidden" name="id" value="{form.request_id}">'
        order = sorted(buttons, key=lambda k: k != action)
        for k in order:
            body += f'<p><button class="pure-button" name="choice" value="{k}">{esc(buttons[k])}</button></p>'
        body += f'</form><form class="pure-form decision" method="post" action="/decision"><input type="hidden" name="id" value="{form.request_id}"><label>Other rejection reason <textarea name="reason" required maxlength="1000"></textarea></label> <button class="pure-button" name="choice" value="custom">Reject with reason</button></form>'
    body += table(
        "Outgoing mail",
        ["Message", "Recipient", "State", "Last update", "Error", "Archive"],
        [
            (
                esc(m.kind),
                esc(m.recipient or form.email),
                esc(m.state),
                date(m.updated) if m.updated else "—",
                esc(m.error),
                f'<a href="/archive?id={m.pk[5:]}">Download email</a>'
                if m.state in {"accepted", "unknown", "sending", "failed"}
                else "—",
            )
            for m in sorted(mail, key=lambda m: m.timestamp)
        ],
    )
    for m in mail:
        if m.state not in {"failed", "unknown"}:
            continue
        body += f'<form method="post" action="/recover"><input type="hidden" name="id" value="{m.pk[5:]}"><p>{esc(m.kind)} to {esc(m.recipient or form.email)} · {esc(m.error)}</p>'
        if m.state == "unknown":
            body += '<button class="pure-button" name="resolution" value="accepted">Confirmed SES accepted this email</button> '
        body += '<button class="pure-button" name="resolution" value="retry">Confirmed unsent · retry</button></form>'
    return page("Review request", body)
