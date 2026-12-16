# Drives the administrator console in a real browser with a synthetic pending request.
# A loopback HTTP adapter invokes the production Lambda handler for each navigation.
# Only the external Cognito principal lookup is substituted; all reads and
# decisions use the real disposable DynamoDB Local table from the fixture.
# The browser must follow the deep link and complete a preset rejection in one POST.
import csv
import os
from pathlib import Path
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlsplit, parse_qsl

from playwright.sync_api import sync_playwright, expect
import api
from store import Request, Mail, PRESETS
from test_workflow import submit


def test_review_from_email(services, endpoints, monkeypatch):
    db, _, _ = services
    r = submit(db)
    monkeypatch.setattr(
        api.auth,
        "principal",
        lambda token: "test-admin" if token == "test-session" else None,
    )
    for k, v in dict(
        AWS_ACCESS_KEY_ID="integration",
        AWS_SECRET_ACCESS_KEY="synthetic-local-only",
        AWS_DEFAULT_REGION="us-east-1",
        AWS_ENDPOINT_URL_DYNAMODB=f"http://127.0.0.1:{endpoints[0]}",
        REQUEST_TABLE=db.table,
    ).items():
        monkeypatch.setenv(k, v)

    class Adapter(BaseHTTPRequestHandler):
        def respond(self):
            route = urlsplit(self.path)
            event = {
                "rawPath": route.path,
                "requestContext": {"http": {"method": self.command}},
                "queryStringParameters": dict(parse_qsl(route.query)),
                "headers": {k.lower(): v for k, v in self.headers.items()},
                "cookies": ["__Host-signup-access=test-session"],
                "body": self.rfile.read(
                    int(self.headers.get("content-length", "0"))
                ).decode(),
            }
            out = api.handler(event, None)
            self.send_response(out["statusCode"])
            for k, v in out["headers"].items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(out.get("body", "").encode())

        do_GET = do_POST = respond

    with HTTPServer(("127.0.0.1", 0), Adapter) as server:
        origin = f"http://127.0.0.1:{server.server_port}"
        monkeypatch.setenv("ADMIN_URL", origin)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(
                    executable_path=os.environ.get("CHROME_BIN")
                )
                page = browser.new_page(viewport={"width": 390, "height": 844})
                page.goto(f"{origin}/admin?id={r.form.request_id}&action=advisor")
                expect(
                    page.get_by_role("heading", name="Review request")
                ).to_be_visible()
                assert db.get(r.pk, Request).status == "pending"
                page.get_by_role("button", name=PRESETS["advisor"]).click()
                expect(
                    page.get_by_role("cell", name="rejected", exact=True).first
                ).to_be_visible()
                page.get_by_role("link", name="All requests").click()
                expect(
                    page.get_by_role("table", name="Decision history").get_by_role(
                        "link"
                    )
                ).to_have_text(r.form.name)
                assert page.evaluate(
                    "document.documentElement.scrollWidth <= innerWidth"
                )
                pending = submit(db)
                approved = submit(db)
                db.decide(approved, "approve", "", "second-admin", "template-v1", 3000)
                box = page.get_by_role("searchbox", name="Request reference number")
                box.fill("missing-reference")
                page.get_by_role("button", name="Find request").click()
                expect(
                    page.get_by_text("Enter the full reference number", exact=False)
                ).to_be_visible()
                box.fill("#" + str(r.form.request_id).upper())
                page.get_by_role("button", name="Find request").click()
                expect(
                    page.get_by_role("heading", name="Review request")
                ).to_be_visible()
                expect(
                    page.get_by_role("cell", name=str(r.form.request_id), exact=True)
                ).to_be_visible()
                page.get_by_role("link", name="All requests").click()
                with page.expect_download() as dl:
                    page.get_by_role("link", name="Download all requests (CSV)").click()
                assert dl.value.suggested_filename == "solution-requests.csv"
                with Path(dl.value.path()).open(newline="", encoding="utf-8") as stream:
                    rows = {row["reference"]: row for row in csv.DictReader(stream)}
                assert len(rows) == 3
                assert (
                    rows[str(r.form.request_id)]["rejection_reason"]
                    == PRESETS["advisor"]
                )
                assert rows[str(pending.form.request_id)]["decided_utc"] == ""
                assert (
                    rows[str(approved.form.request_id)]["reviewer_id"] == "second-admin"
                )
                assert {row["status"] for row in rows.values()} == {
                    "pending",
                    "approved",
                    "rejected",
                }
                browser.close()
        finally:
            server.shutdown()
            thread.join()
    assert db.get(r.pk, Request).actor == "test-admin"
    assert sum(m.kind == "rejected" for m in db.rows("mail#", Mail)) == 1
