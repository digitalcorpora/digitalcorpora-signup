# Runs the signup Lambda handlers on loopback for interactive development.
# Adapts HTTP requests, redirects, binary responses and cookies to API Gateway v2.
# The original Zola form calls the normal public API; AWS SDK calls target local services.
# A local provider handles login and captures email for inspection in the browser.
# Advancing the application clock exercises the normal three-day reminder schedule.
import base64
import json
import re
import threading
import tomllib
import time
from email import policy
from email.parser import BytesParser
from html import escape
from pathlib import Path
from tempfile import TemporaryFile
from zipfile import ZipFile, ZIP_DEFLATED
from shutil import copyfileobj
import inbox
from layout import document
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl, urlsplit, urlencode

import api, dashboard, mailworker
from providers import Provider


def params(text):
    return dict(parse_qsl(text, keep_blank_values=True))


class Clock:
    def __init__(self, path):
        self.path = path
        self.offset = int(path.read_text()) if path.exists() else 0

    def time(self):
        return time.time() + self.offset

    def advance(self):
        self.offset += 3 * 86400
        self.path.write_text(str(self.offset))


class LocalWeb(ThreadingHTTPServer):
    def __init__(self, port, root, site):
        super().__init__(("127.0.0.1", port), Handler)
        self.authority = f"127.0.0.1:{port}"
        self.origin = "http://" + self.authority
        self.provider = Provider(root / "inbox")
        self.clock = Clock(root / "clock")
        self.worker_lock = threading.Lock()
        self.worker_error = ""
        api.time = dashboard.time = mailworker.time = self.clock
        # Read the site's source form and script directly; only expand endpoint
        # and visibility settings that Zola normally resolves while building.
        form = (site / "templates/form.html").read_text()
        self.form = form[
            form.index('<form id="instructor-request"') : form.index("</form>") + 7
        ]
        self.form = self.form.replace(
            "<form id=", '<form class="pure-form" id='
        ).replace(
            '<button type="submit"',
            '<button class="pure-button pure-button-primary" type="submit"',
        )
        self.form = self.form.replace("{{ config.extra.form_endpoint }}", "/requests")
        with (site / "config.toml").open("rb") as config:
            contact = tomllib.load(config)["extra"]["contact_email"]
        self.form = self.form.replace("{{ config.extra.contact_email }}", escape(contact))
        self.form = re.sub(
            r"{% if config.extra.form_endpoint == \"\" %}disabled{% endif %}",
            "",
            self.form,
        )
        if "{%" in self.form or "{{" in self.form:
            raise ValueError("Unrecognized Zola form directives")
        self.script = (site / "static/assets/form.js").read_bytes()

    def tick(self, advance=False):
        with self.worker_lock:
            if advance:
                self.clock.advance()
            try:
                mailworker.handler({}, None)
            except Exception as error:
                self.worker_error = f"Worker failed: {type(error).__name__}: {error}"
                raise
            self.worker_error = ""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *unused):
        pass  # OAuth query strings contain disposable codes.

    def reply(
        self, status, body=b"", typ="text/html; charset=utf-8", headers=None, cookies=()
    ):
        blob = body if isinstance(body, bytes) else body.encode()
        self.send_response(status)
        for k, v in (headers or {}).items():
            if k.lower() not in ("content-type", "content-length"):
                self.send_header(k, v)
        self.send_header("Content-Type", typ)
        self.send_header("Content-Length", str(len(blob)))
        for value in cookies:
            self.send_header("Set-Cookie", value)
        self.end_headers()
        self.wfile.write(blob)

    def page(self, title, body):
        links = []
        for href, label in (
            ("/", "Request form"),
            ("/inbox", "Local inbox"),
            ("/admin", "Admin dashboard"),
        ):
            current = ' aria-current="page"' if self.path == href else ""
            links.append(
                f'<li class="pure-menu-item"><a class="pure-menu-link" href="{href}"{current}>{label}</a></li>'
            )
        nav = (
            '<nav class="pure-menu" aria-label="Main"><ul class="pure-menu-list">'
            + "".join(links)
            + "</ul></nav>"
        )
        self.reply(200, document(title, body, nav))

    def respond(self):
        app = self.server
        if self.headers.get("Host") != app.authority:
            return self.reply(403, "Use the loopback URL.")
        route = urlsplit(self.path)
        q = params(route.query)
        length = int(self.headers.get("Content-Length", 0))
        if not 0 <= length <= 500000:
            return self.reply(413)
        body = self.rfile.read(length).decode()
        post = self.command == "POST"
        if post and self.headers.get("Origin") not in (None, app.origin):
            return self.reply(403)
        path = route.path
        if path == "/" and not post:
            return self.page(
                "Request instructor materials",
                app.form + '<script src="/form.js"></script>',
            )
        if path == "/form.js" and not post:
            return self.reply(200, app.script, "text/javascript")
        if path in {"/inbox.js", "/inbox.css"} and not post:
            asset = Path(__file__).with_name(path[1:])
            return self.reply(
                200,
                asset.read_bytes(),
                "text/javascript" if path.endswith(".js") else "text/css",
            )
        if path == "/inbox" and not post:
            return self.page(
                "Local inbox",
                inbox.render(app.provider.inbox, app.clock.time(), app.worker_error),
            )
        if path == "/inbox/export.zip" and not post:
            with TemporaryFile() as stream:
                with ZipFile(stream, "w", ZIP_DEFLATED) as archive:
                    for message in sorted(app.provider.inbox.glob("*.eml")):
                        archive.write(message, message.name)
                self.send_response(200)
                self.send_header("Content-Type", "application/zip")
                self.send_header(
                    "Content-Disposition", 'attachment; filename="signup-inbox.zip"'
                )
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(stream.tell()))
                self.end_headers()
                stream.seek(0)
                copyfileobj(stream, self.wfile)
            return
        if not post and re.fullmatch(r"/inbox/[a-f0-9]{32}", path):
            f = app.provider.inbox / (path[7:] + ".eml")
            if not f.is_file():
                return self.reply(404)
            msg = BytesParser(policy=policy.default).parsebytes(f.read_bytes())
            plain = msg.get_body(preferencelist=("plain",)).get_content()
            if str(msg["Subject"]) in {
                "Pending solution request",
                "Reminder: pending solution request",
            }:
                content = "<p>" + mailworker.linked_notice(plain, app.origin) + "</p>"
            else:
                content = "<pre>" + escape(plain) + "</pre>"
            return self.page(
                "Captured message",
                f"<p>To {escape(str(msg['To']))} · {inbox.sent_time(inbox.sent_date(msg))}</p>{content}",
            )
        if post and path == "/advance":
            if self.headers.get("Origin") != app.origin:
                return self.reply(403)
            app.tick(True)
            return self.reply(303, headers={"Location": "/inbox"})
        if path == "/oauth2/authorize":
            if not post:
                return self.page(
                    "Local test sign-in",
                    '<form class="pure-form login" method="post"><label>Username <input name="username" required></label><label>Password <input name="password" type="password" required></label><button class="pure-button pure-button-primary">Sign in</button></form>',
                )
            f = params(body)
            code = app.provider.authorize(f["username"], f["password"], q, app.origin)
            return self.reply(
                303,
                headers={
                    "Location": "/callback?"
                    + urlencode({"code": code, "state": q["state"]})
                },
            )
        if post and path == "/oauth2/token":
            return self.reply(
                200,
                json.dumps(app.provider.exchange(params(body), app.origin)),
                "application/json",
            )
        if path == "/logout" and not post:
            return self.reply(303, headers={"Location": "/"})
        if post and path == "/" and self.headers.get("X-Amz-Target"):
            try:
                res = app.provider.cognito(
                    self.headers["X-Amz-Target"].split(".")[-1], json.loads(body)
                )
            except PermissionError:
                return self.reply(
                    400,
                    '{"__type":"NotAuthorizedException"}',
                    "application/x-amz-json-1.1",
                )
            return self.reply(200, json.dumps(res), "application/x-amz-json-1.1")
        if post and path == "/" and "Action=SendRawEmail" in body:
            return self.reply(200, app.provider.send(params(body)), "text/xml")
        ev = {
            "rawPath": path,
            "requestContext": {"http": {"method": self.command}},
            "queryStringParameters": q,
            "headers": {k.lower(): v for k, v in self.headers.items()},
            "cookies": self.headers.get_all("Cookie", []),
            "body": body,
        }
        res = api.handler(ev, None)
        data = res.get("body", "")
        if res.get("isBase64Encoded"):
            data = base64.b64decode(data)
        heads = res.get("headers", {})
        return self.reply(
            res["statusCode"],
            data,
            heads.get("content-type", "text/plain"),
            heads,
            res.get("cookies", []),
        )

    def do_GET(self):
        try:
            self.respond()
        except PermissionError:
            self.reply(403, "Access denied.")
        except (KeyError, ValueError):
            self.reply(400, "Invalid local request.")
        except Exception as error:
            self.reply(500, escape(str(error)), "text/plain")
            raise

    do_POST = do_GET
