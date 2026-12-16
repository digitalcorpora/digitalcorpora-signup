# Signs administrators in through the Cognito hosted authorization-code flow.
# Short-lived host-only cookies carry the OAuth state and PKCE verifier.
# A successful callback exchanges the code, then installs an HttpOnly access cookie.
# Cognito verifies the access token and current group membership on protected reads and writes.
# Only canonical request IDs and known action names survive the login round trip.
import base64
import hashlib
import json
import os
import wire
import secrets
from http.cookies import SimpleCookie
from urllib.parse import urlencode, parse_qs
from urllib.request import urlopen, Request as URLRequest
from uuid import UUID

import boto3
from botocore.exceptions import ClientError

STATE, TOKEN = "__Host-signup-flow", "__Host-signup-access"


def cookie(name, value, age):
    return f"{name}={value}; Path=/; Secure; HttpOnly; SameSite=Lax; Max-Age={age}"


def read_cookie(event, name):
    jar = SimpleCookie()
    for item in event.get(wire.COOKIES, []):
        jar.load(item)
    return jar[name].value if name in jar else ""


def b64(data):
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def destination(query):
    dest = "/admin"
    if query.get(wire.REQUEST_ID):
        dest += "?id=" + str(UUID(query[wire.REQUEST_ID]))
        if query.get(wire.ACTION) in {"approve", "advisor", "address"}:
            dest += "&action=" + query[wire.ACTION]
    return dest


def redirect(url, *cookies):
    return {
        wire.STATUS_CODE: 303,
        wire.HEADERS: {
            "location": url,
            wire.CACHE_CONTROL: "no-store",
            wire.REFERRER_POLICY: "no-referrer",
        },
        wire.COOKIES: list(cookies),
    }


def login(query):
    dest = destination(query)
    state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(48)
    flow = b64(json.dumps([state, verifier, dest]).encode())
    params = {
        wire.OAUTH_CLIENT_ID: os.environ["CLIENT_ID"],
        "response_type": "code",
        wire.REDIRECT_URI: os.environ["ADMIN_URL"] + "/callback",
        "scope": "openid aws.cognito.signin.user.admin",
        wire.STATE: state,
        "code_challenge_method": "S256",
        "code_challenge": b64(hashlib.sha256(verifier.encode()).digest()),
    }
    return redirect(
        os.environ["COGNITO_URL"] + "/oauth2/authorize?" + urlencode(params),
        cookie(STATE, flow, 600),
    )


def callback(event, q):
    try:
        state, verifier, path = json.loads(
            base64.urlsafe_b64decode(read_cookie(event, STATE) + "===")
        )
        if not state or not secrets.compare_digest(state, q.get(wire.STATE, "")):
            raise ValueError()
        dest = destination(
            {k: v[0] for k, v in parse_qs(path.partition("?")[2]).items()}
        )
    except (ValueError, TypeError, KeyError):
        raise PermissionError from None
    data = urlencode(
        {
            "grant_type": "authorization_code",
            wire.OAUTH_CLIENT_ID: os.environ["CLIENT_ID"],
            wire.AUTH_CODE: q.get(wire.AUTH_CODE, ""),
            "code_verifier": verifier,
            wire.REDIRECT_URI: os.environ["ADMIN_URL"] + "/callback",
        }
    ).encode()
    with urlopen(
        URLRequest(os.environ["COGNITO_URL"] + "/oauth2/token", data=data), timeout=8
    ) as reply:
        creds = json.load(reply)
    return redirect(
        dest,
        cookie(STATE, "", 0),
        cookie(TOKEN, creds["access_token"], min(3600, int(creds["expires_in"]))),
    )


def principal(token):
    client = boto3.client("cognito-idp")
    try:
        user = client.get_user(AccessToken=token)
    except ClientError as e:
        if e.response[wire.ERROR][wire.CODE] == "NotAuthorizedException":
            return None
        raise
    # Group membership must refer to this pool's actual user, not a matching
    # username in another pool. Confirm the immutable sub returned by GetUser.
    args = dict(UserPoolId=os.environ["POOL_ID"], Username=user["Username"])
    local = client.admin_get_user(**args)

    def sub(u):
        return next(a[wire.VALUE] for a in u["UserAttributes"] if a[wire.NAME] == "sub")

    if not local[wire.ENABLED] or sub(local) != sub(user):
        raise PermissionError
    while True:
        result = client.admin_list_groups_for_user(**args)
        if any(g["GroupName"] == "administrators" for g in result["Groups"]):
            return sub(user)
        if "NextToken" not in result:
            raise PermissionError
        args[wire.NEXT_TOKEN] = result[wire.NEXT_TOKEN]
