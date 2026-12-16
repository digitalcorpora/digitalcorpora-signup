# Renders the loopback mail viewer with request metadata for browser-side filtering.
# Captures are matched by the application's MIME Message-ID to their mail job.
# The current request status and submission time determine the request views.
# Unknown captures remain available in the full inbox and export.
# User-provided message content is escaped before it enters an HTML attribute.
from datetime import timezone
from email import policy
from email.parser import BytesParser
from email.utils import parsedate_to_datetime
from html import escape

from store import Mail, Request, Store


def sent_date(message):
    try:
        stamp = parsedate_to_datetime(str(message["Date"]))
        return stamp.astimezone(timezone.utc) if stamp.tzinfo else None
    except (ValueError, TypeError, OverflowError):
        return None


def sent_time(stamp):
    if stamp is None:
        return "Unknown time"
    return (
        f'<time datetime="{stamp.isoformat()}">{stamp:%b %d, %Y · %H:%M:%S UTC}</time>'
    )


def message_age(stamp, now):
    if stamp is None or stamp.timestamp() > now:
        return "—"
    minutes = int(now - stamp.timestamp()) // 60
    if minutes < 60:
        return f"{minutes}m"
    if minutes < 1440:
        return f"{minutes // 60}h"
    return f"{minutes // 1440}d"


def render(directory, now, worker_error):
    db = Store()
    requests = {r.pk: r for r in db.rows("req#", Request)}
    jobs = {m.pk: m for m in db.rows("mail#", Mail)}
    rows = []
    for path in sorted(
        directory.glob("*.eml"), key=lambda p: p.stat().st_mtime_ns, reverse=True
    ):
        msg = BytesParser(policy=policy.default).parsebytes(path.read_bytes())
        ident = str(msg.get("Message-ID", "")).strip("<>").partition("@")[0]
        job = jobs.get("mail#" + ident)
        req = requests.get(job.request) if job else None
        kind = {"ack": "received", "approved": "decision", "rejected": "decision"}.get(
            job.kind if job else "", "other"
        )
        if job and job.kind in {"notice", "reminder"} and req and req.status == "pending":
            kind = "required"
        stamp = sent_date(msg)
        body = msg.get_body(preferencelist=("plain",))
        searchable = [str(msg.get("From", "")), body.get_content() if body else ""]
        if req:
            searchable.extend(
                [
                    str(req.form.request_id),
                    req.form.email,
                    req.form.name,
                    req.form.institution,
                    req.status,
                ]
            )
        rows.append(
            f'<tr data-kind="{kind}" data-status="{req.status if req else ""}" data-created="{req.created if req else ""}" '
            f'data-search="{escape(" ".join(searchable))}"><td><a href="/inbox/{escape(path.stem)}">{escape(str(msg["Subject"]))}</a></td> '
            f"<td>{escape(str(msg['To']))}</td><td>{sent_time(stamp)}</td><td>{message_age(stamp, now)}</td></tr>"
        )
    views = [
        ("all", "All time"),
        ("open", "Open requests"),
        ("30", "Last 30 days"),
        ("90", "Last 90 days"),
        ("months", "Last 6 months"),
    ]
    tabs = "".join(
        f'<button type="button" role="tab" id="view-{key}" aria-controls="inbox-panel" '
        f'aria-selected="{str(key == "all").lower()}" tabindex="{0 if key == "all" else -1}" data-view="{key}">{label}</button>'
        for key, label in views
    )
    return f'''<link rel="stylesheet" href="/inbox.css">
<div class="inbox-actions"><form method="post" action="/advance"><button class="pure-button">Advance three days and run reminders</button></form>
<a class="pure-button" href="/inbox/export.zip" download>Export everything (ZIP)</a></div>
{f"<p>{escape(worker_error)}</p>" if worker_error else ""}
<div id="inbox-filters" hidden>
<div class="pure-form inbox-controls"><label>Search inbox<input id="inbox-search" type="search" autocomplete="off"></label>
<label>Message type<select id="inbox-kind"><option value="all">All</option><option value="received">Solution request received</option>
<option value="required">Decision required</option><option value="decision">Decision sent</option><option value="other">Other</option></select></label></div>
<div role="tablist" aria-label="Request view">{tabs}</div></div>
<section id="inbox-panel" role="tabpanel" aria-labelledby="view-all" tabindex="0">
<p id="inbox-count" role="status"></p><div class="inbox-scroll"><table class="pure-table pure-table-horizontal" aria-label="Inbox messages">
<thead><tr><th scope="col">Subject</th><th scope="col">Recipient</th><th scope="col">Sent (UTC)</th><th scope="col">Age</th></tr></thead>
<tbody id="inbox-messages" data-now="{int(now)}">{"".join(rows)}</tbody></table></div></section>
<script src="/inbox.js" defer></script>'''
