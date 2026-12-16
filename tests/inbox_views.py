# Exercises the local inbox using Chromium, real stored requests and captured MIME.
# Fixed UTC dates distinguish rolling day windows from six calendar months.
# The production inbox renderer and JavaScript run against pending and decided rows.
# Filtering must work offline and combine the selected view, type and search text.
# The running preview and its export are verified separately without changing its data.
from datetime import datetime, timezone
from email.utils import format_datetime
from email.message import EmailMessage
from pathlib import Path
import os
import sys
from uuid import uuid4

from playwright.sync_api import sync_playwright, expect
from store import Mail, Request
from test_workflow import form

DEV = Path(__file__).resolve().parents[1] / "dev"
sys.path.insert(0, str(DEV))
import inbox
from layout import document


def test_local_views(services, endpoints, tmp_path, monkeypatch):
    db, _, _ = services
    for k, v in dict(
        AWS_ACCESS_KEY_ID="integration",
        AWS_SECRET_ACCESS_KEY="synthetic-local-only",
        AWS_DEFAULT_REGION="us-east-1",
        AWS_ENDPOINT_URL_DYNAMODB=f"http://127.0.0.1:{endpoints[0]}",
        REQUEST_TABLE=db.table,
    ).items():
        monkeypatch.setenv(k, v)

    def stamp(date):
        return int(datetime.fromisoformat(date + "T12:00:00+00:00").timestamp())

    now = stamp("2026-08-31")
    for label, day, status, kind in [
        ("first", "2026-08-31", "pending", "ack"),
        ("second", "2026-08-01", "approved", "approved"),
        ("third", "2026-06-02", "rejected", "rejected"),
        ("fourth", "2026-02-28", "approved", "reminder"),
        ("fifth", "2026-02-27", "pending", "notice"),
    ]:
        f = form()
        r = Request(
            pk="req#" + str(f.request_id),
            form=f,
            applicant_id=label,
            created=stamp(day),
            due=now,
            status=status,
        )
        key = str(uuid4())
        db.write(r, Mail(pk="mail#" + key, request=r.pk, kind=kind, timestamp=day))
        msg = EmailMessage()
        msg["Message-ID"] = f"<{key}@example.org>"
        ages = {"first": 59, "second": 3599, "third": 3600, "fourth": 86399, "fifth": 86400}
        msg["Date"] = format_datetime(datetime.fromtimestamp(now - ages[label], timezone.utc))
        msg["Subject"] = label
        msg["To"] = "test@example.org"
        msg.set_content("Special needle" if label == "third" else "Example")
        (tmp_path / (key + ".eml")).write_bytes(msg.as_bytes())
    markup = document("Local inbox", inbox.render(tmp_path, now, ""))
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("CHROME_BIN"))
        page = browser.new_page(viewport={"width": 390, "height": 844})
        url = "http://local.example.test"

        def serve(route):
            path = route.request.url.removeprefix(url)
            if path == "/inbox":
                route.fulfill(body=markup, content_type="text/html")
            else:
                assert path in {"/inbox.js", "/inbox.css"}
                route.fulfill(
                    path=DEV / path[1:],
                    content_type="text/javascript"
                    if path.endswith("js")
                    else "text/css",
                )

        page.route(url + "/**", serve)
        page.goto(url + "/inbox")
        visible = page.locator("#inbox-messages tr:visible")
        expect(visible).to_have_count(5)
        expect(page.get_by_role("columnheader", name="Age")).to_be_visible()
        for subject, age in zip(("first", "second", "third", "fourth", "fifth"),
                                ("0m", "59m", "1h", "23h", "1d"), strict=True):
            expect(visible.filter(has=page.get_by_role("link", name=subject)).locator("td").last).to_have_text(age)
        expect(page.get_by_label("Message type")).to_have_value("all")
        page.context.set_offline(True)
        network = []
        page.on("request", lambda req: network.append(req.url))
        for label, count in [
            ("Open requests", 2),
            ("Last 30 days", 2),
            ("Last 90 days", 3),
            ("Last 6 months", 4),
        ]:
            page.get_by_role("tab", name=label).click()
            expect(visible).to_have_count(count)
        page.get_by_label("Message type").select_option(label="Decision sent")
        expect(visible).to_have_count(2)
        page.get_by_label("Search inbox").fill("NEEDLE third")
        expect(visible).to_have_count(1)
        expect(visible).to_contain_text("third")
        page.get_by_label("Message type").select_option("received")
        expect(page.get_by_role("status")).to_have_text("No matching messages.")
        page.get_by_label("Search inbox").fill("")
        expect(visible).to_have_count(1)
        page.get_by_label("Message type").select_option("other")
        expect(visible).to_have_count(1)
        page.get_by_role("tab", name="Last 6 months").press("Home")
        expect(visible).to_have_count(1)
        expect(visible).to_contain_text("fourth")
        page.get_by_label("Message type").select_option(label="Decision required")
        expect(visible).to_have_count(1)
        expect(visible).to_contain_text("fifth")
        assert not network
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        browser.close()
