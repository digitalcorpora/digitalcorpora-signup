# Exercises the running interactive development stack through a real browser.
# Submits the site's form and follows the captured administrator notification.
# Advances the local schedule, reviews with a password, and checks the archive.
# Uses synthetic applicants only; the clock button affects all local pending requests.
# Cloud providers are represented by the local network adapters in dev/.
import os
import re
import time
from uuid import uuid4
from pathlib import Path
from email import policy
from email.parser import BytesParser

from playwright.sync_api import sync_playwright, expect

URL = "http://127.0.0.1:8180"
INBOX = Path(__file__).resolve().parents[1] / "var/local/inbox"


def messages():
    for path in INBOX.glob("*.eml"):
        yield path, BytesParser(policy=policy.default).parsebytes(path.read_bytes())


def await_mail(subject, to, contains):
    for _ in range(100):
        for path, msg in messages():
            if (
                msg["Subject"] == subject
                and msg["To"] == to
                and contains in msg.get_body().get_content()
            ):
                return path
        time.sleep(0.2)
    raise AssertionError(f"Missing captured message: {subject} to {to}")


def submit(page):
    tag = uuid4().hex[:10]
    address = f"teacher-{tag}@example.org"
    page.goto(URL + "/")
    for field, value in dict(
        name="Example Instructor " + tag,
        email=address,
        institution="Example University",
        role="Instructor",
        profile_url="https://example.org/faculty",
        message="Synthetic materials request for local verification.",
    ).items():
        page.locator(f'[name="{field}"]').fill(value)
    page.get_by_role("combobox").select_option("true")
    page.get_by_role("button", name="Send request").click()
    status = page.locator("#request-status")
    expect(status).to_contain_text("received for review")
    ref = re.search(r"[a-f0-9-]{36}", status.inner_text()).group()
    await_mail("Solution request received", address, ref)
    notice = await_mail("Pending solution request", "admin@example.org", ref)
    await_mail("Pending solution request", "reviewer@example.org", ref)
    return ref, address, notice


def signin(page, name):
    page.get_by_label("Username").fill(name)
    page.get_by_label("Password").fill("local-demo")
    page.get_by_role("button", name="Sign in").click()


def test_stack():
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("CHROME_BIN"))
        page = browser.new_page()
        ref, address, notice = submit(page)
        page.goto(URL + "/inbox")
        page.get_by_role("button", name="Advance three days").click()
        for admin in ("admin", "reviewer"):
            await_mail(
                "Reminder: pending solution request", admin + "@example.org", ref
            )
        page.goto(URL + "/inbox/" + notice.stem)
        page.get_by_role("link", name="Approve", exact=True).click()
        signin(page, "admin")
        expect(page).to_have_url(re.compile(ref + ".*action=approve"))
        page.get_by_role("button", name="Approve and send solutions").click()
        approved = await_mail(
            "Your requested solutions", address, "local-example-solution"
        )
        page.reload()
        row = (
            page.get_by_role("table", name="Outgoing mail")
            .get_by_role("row")
            .filter(has=page.get_by_role("cell", name="approved", exact=True))
        )
        with page.expect_download() as download:
            row.get_by_role("link").click()
        assert Path(download.value.path()).read_bytes() == approved.read_bytes()
        other = browser.new_page()
        other.goto(URL + "/admin")
        signin(other, "reader")
        expect(other.locator("body")).to_contain_text("Administrator access")
        for choice, reason in [
            ("advisor", "Please ask your faculty advisor to request the solutions."),
            ("address", "Please use your university email address."),
            ("custom", "Synthetic rejection reason."),
        ]:
            rid, recipient, _ = submit(page)
            page.goto(URL + "/admin?id=" + rid)
            if choice == "custom":
                page.get_by_label("Other rejection reason").fill(reason)
            page.locator(f'button[value="{choice}"]').click()
            await_mail("Decision on your solution request", recipient, reason)
        page.goto(URL + "/inbox")
        page.get_by_role("button", name="Advance three days").click()
        assert (
            sum(
                msg["Subject"] == "Reminder: pending solution request"
                and ref in msg.get_body().get_content()
                for _, msg in messages()
            )
            == 2
        )
        page.goto(URL + "/admin")
        expect(page.get_by_role("table", name="Statistics")).to_be_visible()
        browser.close()


def test_consumer_domain_block():
    # Use the live form and submit the same payload directly to its API.
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("CHROME_BIN"))
        page = browser.new_page()
        page.goto(URL + "/")
        fields = dict(name="Example Instructor", institution="Example University",
                      role="Instructor", profile_url="https://example.org/faculty",
                      email="synthetic-check+test@GMAIL.com", message="Synthetic domain check.")
        for field, value in fields.items():
            page.locator(f'[name="{field}"]').fill(value)
        page.get_by_role("combobox").select_option("true")
        methods = []
        page.on("request", lambda r: methods.append(r.method) if r.url == URL + "/requests" else None)
        page.get_by_role("button", name="Send request").click()
        expect(page.locator("#request-status")).to_contain_text("Please use your institutional email address.")
        assert methods == ["GET"]
        payload = dict(fields, request_id=str(uuid4()), undergraduates=0, graduates=0,
                       in_united_states=True)
        direct = page.request.post(URL + "/requests", data=payload, headers={"Origin": URL})
        assert direct.status == 422 and "institutional email" in direct.json()["message"]
        browser.close()


def test_admin_add_applicant():
    tag = uuid4().hex[:10]
    name = "Local test instructor " + tag
    email = f"signup-local-test-{tag}@gmail.com"
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("CHROME_BIN"))
        page = browser.new_page()
        page.goto(URL + "/")
        contact = page.get_by_role("link", name="corpora-admin@digitalcorpora.org")
        expect(contact).to_have_attribute("href", "mailto:corpora-admin@digitalcorpora.org")
        direct = URL + "/admin/new"
        assert page.request.post(direct, headers={"Origin": URL}).status == 401
        page.goto(URL + "/admin")
        signin(page, "admin")
        page.get_by_role("link", name="Add applicant").click()
        assert page.request.post(direct, headers={"Origin": "https://example.org"}).status == 403
        page.get_by_label("Name", exact=True).fill(name)
        page.get_by_label("Email address").fill(email)
        page.get_by_role("button", name="Add applicant").click()
        expect(page.get_by_role("heading", name="Review request")).to_be_visible()
        ref = page.url.split("id=")[1]
        expect(page.get_by_role("table", name="Request details").get_by_role("cell", name=email, exact=True)).to_be_visible()
        expect(page.get_by_role("cell", name="pending", exact=True)).to_be_visible()
        expect(page.get_by_role("cell", name="entered by administrator")).to_be_visible()
        await_mail("Solution request received", email, ref)
        page.get_by_role("button", name="Please ask your faculty advisor to request the solutions.").click()
        expect(page.get_by_role("cell", name="rejected", exact=True).first).to_be_visible()
        browser.close()
