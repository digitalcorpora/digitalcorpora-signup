# Serves public JSON submissions and the authenticated administrator workflow.
# API Gateway supplies the method, path, origin and cookies to this Lambda.
# Public form responses match the static site's existing endpoint contract.
# Dashboard data and MIME downloads require a current Cognito administrator.
# Decisions and logout require POST and an exact same-origin browser request.
import base64
import json
import os
import wire
import time
from urllib.parse import parse_qs, urlencode
from uuid import UUID

import boto3
from botocore.exceptions import ClientError
from pydantic import ValidationError
import auth
import dashboard
import consumer_domains
from mailworker import administrators, archive_key, TEMPLATE, VERSION, BODY, BUCKET
from store import Applicant, Store, Submission, Request, Mail, Conflict, Limited


def response(code, body, typ="application/json"):
    return {
        wire.STATUS_CODE: code,
        wire.BODY: body if isinstance(body, str) else json.dumps(body),
        wire.HEADERS: {
            wire.CONTENT_TYPE: typ,
            wire.CACHE_CONTROL: "no-store",
            wire.REFERRER_POLICY: "same-origin",
            "x-content-type-options": "nosniff",
            "content-security-policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
        },
    }


def handler(event, context):
    try:
        return route(event)
    except PermissionError:
        return response(
            403,
            {wire.MESSAGE: "Administrator access or a permitted origin is required."},
        )
    except consumer_domains.InstitutionalAddressRequired:
        return response(422, {wire.MESSAGE: "Please use your institutional email address."})
    except consumer_domains.Unavailable:
        return response(503, {wire.MESSAGE: "Email domain verification is temporarily unavailable. Please try again."})
    except Limited:
        return response(429, {wire.MESSAGE: "Daily request limit reached."})
    except Conflict:
        return response(409, {wire.MESSAGE: "Request changed. Reload before retrying."})
    except (ValidationError, ValueError, KeyError):
        return response(400, {wire.MESSAGE: "Invalid request details."})
    except Exception as e:
        print("Request service error", type(e).__name__)
        return response(503, {wire.MESSAGE: "Service temporarily unavailable."})


def route(e):
    path = e["rawPath"]
    method = e["requestContext"]["http"]["method"]
    headers = e.get(wire.HEADERS) or {}
    origin = headers.get("origin")
    q = e.get("queryStringParameters") or {}
    raw = e.get(wire.BODY) or ""
    if len(raw) > 32000:
        return response(413, {wire.MESSAGE: "Request too large."})
    if e.get(wire.BASE64_ENCODED):
        raw = base64.b64decode(raw, validate=True).decode()
    if path == "/requests" and method == "GET":
        result = response(200, "\n".join(sorted(consumer_domains.domains())), "text/plain; charset=utf-8")
        result[wire.HEADERS][wire.CACHE_CONTROL] = "public, max-age=60"
        return result
    if path == "/requests" and method == "POST":
        if origin not in os.environ["FORM_ORIGINS"].split(","):
            raise PermissionError
        if headers.get(wire.CONTENT_TYPE, "").split(";")[0] != "application/json":
            return response(415, {wire.MESSAGE: "Use JSON."})
        f = Submission.model_validate_json(raw)
        if not f.website:
            Store().submit(
                f, int(time.time()), lambda: administrators(boto3.client("cognito-idp"))
            )
        return response(
            202, {wire.MESSAGE: "Request received.", "reference": str(f.request_id)}
        )
    if method == "GET" and path == "/callback":
        return auth.callback(e, q)
    if (method, path) not in {
        ("GET", "/admin"),
        ("GET", "/admin/new"),
        ("POST", "/admin/new"),
        ("GET", "/archive"),
        ("GET", "/admin/requests.csv"),
        ("POST", "/decision"),
        ("POST", "/recover"),
        ("POST", "/logout"),
    }:
        return response(404, {wire.MESSAGE: "Page not found."})
    if method == "POST" and origin != os.environ["ADMIN_URL"]:
        raise PermissionError
    token = auth.read_cookie(e, auth.TOKEN)
    if path == "/logout":
        url = (
            os.environ["COGNITO_URL"]
            + "/logout?"
            + urlencode(
                {
                    wire.OAUTH_CLIENT_ID: os.environ["CLIENT_ID"],
                    "logout_uri": os.environ["ADMIN_URL"] + "/admin",
                }
            )
        )
        return auth.redirect(url, auth.cookie(auth.TOKEN, "", 0))
    actor = auth.principal(token) if token else None
    if not actor:
        if method == "GET" and path == "/admin":
            return auth.login(q)
        return response(401, {wire.MESSAGE: "Sign in at /admin, then retry."})
    db = Store()
    if path == "/admin/new":
        if method == "GET":
            return response(200, dashboard.add_applicant(), "text/html; charset=utf-8")
        values = dict(parse_qs(raw))
        fields = {key: items[0] for key, items in values.items()}
        try:
            form = Applicant.model_validate(fields)
        except ValidationError as exc:
            message = " ".join(f"{err['loc'][0]}: {err['msg']}" for err in exc.errors())
            return response(400, dashboard.add_applicant(fields, message), "text/html; charset=utf-8")
        db.submit(form, int(time.time()), lambda: administrators(boto3.client("cognito-idp")), entered_by=actor)
        return auth.redirect("/admin?id=" + str(form.request_id))
    if path == "/admin/requests.csv":
        out = response(
            200,
            dashboard.requests_csv(db.rows("req#", Request)),
            "text/csv; charset=utf-8",
        )
        out[wire.HEADERS]["content-disposition"] = (
            'attachment; filename="solution-requests.csv"'
        )
        return out
    if path == "/admin" and wire.REQUEST_ID in q:
        try:
            q = {
                **q,
                wire.REQUEST_ID: str(
                    UUID(q[wire.REQUEST_ID].strip().removeprefix("#").strip())
                ),
            }
        except ValueError:
            return response(
                400,
                dashboard.page(
                    "Find request",
                    dashboard.lookup(
                        "Enter the full reference number from the acknowledgment email."
                    ),
                ),
                "text/html; charset=utf-8",
            )
    if path == "/admin" and not q.get(wire.REQUEST_ID):
        return response(
            200,
            dashboard.overview(
                list(db.rows("req#", Request)), list(db.rows("mail#", Mail))
            ),
            "text/html; charset=utf-8",
        )
    if path == "/archive":
        m = db.get("mail#" + str(UUID(q[wire.REQUEST_ID])), Mail)
        if not m:
            return response(404, {wire.MESSAGE: "Message not found."})
        r = db.get(m.request, Request)
        try:
            blob = (
                boto3.client("s3")
                .get_object(Bucket=os.environ[BUCKET], Key=archive_key(r, m))[BODY]
                .read()
            )
        except ClientError as e:
            if e.response[wire.ERROR][wire.CODE] in {"NoSuchKey", "404"}:
                return response(404, {wire.MESSAGE: "No archived message."})
            raise
        out = response(200, base64.b64encode(blob).decode(), "message/rfc822")
        out[wire.BASE64_ENCODED] = True
        out[wire.HEADERS]["content-disposition"] = 'attachment; filename="message.eml"'
        return out
    params = {k: v[0] for k, v in parse_qs(raw).items()} if method == "POST" else q
    if path == "/recover":
        m = db.get("mail#" + str(UUID(params[wire.REQUEST_ID])), Mail)
        if not m or m.state not in {"failed", "unknown"}:
            raise Conflict
        action = params.get("resolution")
        if action == "accepted" and m.state == "unknown":
            m.state = "accepted"
        elif action == "retry":
            m.state = "queued"
        else:
            raise ValueError()
        m.error, m.updated = "", int(time.time())
        m.resolved_by, m.resolution = actor, action
        db.write(m)
        return auth.redirect("/admin?id=" + m.request[4:])
    r = db.get("req#" + str(UUID(params[wire.REQUEST_ID])), Request)
    if not r:
        if path == "/admin":
            return response(
                404,
                dashboard.page(
                    "Find request",
                    dashboard.lookup("No request matches that reference number."),
                ),
                "text/html; charset=utf-8",
            )
        return response(404, {wire.MESSAGE: "Request not found."})
    if method == "GET":
        return response(
            200,
            dashboard.detail(
                r,
                [m for m in db.rows("mail#", Mail) if m.request == r.pk],
                q.get(wire.ACTION, ""),
            ),
            "text/html; charset=utf-8",
        )
    version = ""
    if params[wire.CHOICE] == "approve":
        version = (
            boto3.client("s3")
            .head_object(Bucket=os.environ[BUCKET], Key=TEMPLATE)
            .get(VERSION)
        )
        if not version or version == "null":
            return response(
                503, {wire.MESSAGE: "A versioned approval template is required."}
            )
    db.decide(
        r,
        params[wire.CHOICE],
        params.get("reason", ""),
        actor,
        version,
        int(time.time()),
    )
    return auth.redirect("/admin?id=" + str(r.form.request_id))
