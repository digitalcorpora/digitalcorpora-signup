# Local substitutes for the Cognito and SES network calls made by the application.
# Fixed synthetic users exercise group checks and password login with OAuth PKCE.
# Short-lived codes are consumed once and tokens expire independently of test time.
# The SES query endpoint writes submitted MIME bytes to a private local mail folder.
# This module is outside service/ and is excluded from both Lambda artifacts.
import base64
import hashlib
import secrets
import time
from pathlib import Path
from threading import Lock
from uuid import uuid4

from pydantic import BaseModel


class Account(BaseModel):
    name: str
    admin: bool

    @property
    def attrs(self):
        return [
            {"Name": k, "Value": v}
            for k, v in {
                "sub": self.name,
                "email": self.name + "@example.org",
                "email_verified": "true",
            }.items()
        ]


class Code(BaseModel):
    username: str
    challenge: str
    expires: float


class Session(BaseModel):
    username: str
    expires: float


class Provider:
    def __init__(self, directory: Path):
        self.users = {
            name: Account(name=name, admin=name != "reader")
            for name in ("admin", "reviewer", "reader")
        }
        self.codes: dict[str, Code] = {}
        self.tokens: dict[str, Session] = {}
        self.lock = Lock()
        self.inbox = directory
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)

    def authorize(self, username, password, q, origin):
        if username not in self.users or not secrets.compare_digest(
            password, "local-demo"
        ):
            raise PermissionError()
        if (
            q.get("client_id"),
            q.get("redirect_uri"),
            q.get("response_type"),
            q.get("code_challenge_method"),
        ) != ("local-client", origin + "/callback", "code", "S256"):
            raise ValueError("Invalid login parameters")
        code = secrets.token_urlsafe()
        with self.lock:
            self.codes[code] = Code(
                username=username,
                challenge=q["code_challenge"],
                expires=time.time() + 120,
            )
        return code

    def exchange(self, q, origin):
        with self.lock:
            code = self.codes.pop(q["code"], None)
        proof = (
            base64.urlsafe_b64encode(
                hashlib.sha256(q["code_verifier"].encode()).digest()
            )
            .decode()
            .rstrip("=")
        )
        if (
            (q.get("grant_type"), q.get("client_id"), q.get("redirect_uri"))
            != ("authorization_code", "local-client", origin + "/callback")
            or not code
            or code.expires < time.time()
            or not secrets.compare_digest(proof, code.challenge)
        ):
            raise PermissionError()
        token = secrets.token_urlsafe()
        with self.lock:
            self.tokens[token] = Session(
                username=code.username, expires=time.time() + 3600
            )
        return {"access_token": token, "token_type": "Bearer", "expires_in": 3600}

    def cognito(self, action, q):
        if action == "ListUsersInGroup":
            return {
                "Users": [
                    {"Username": u.name, "Enabled": True, "Attributes": u.attrs}
                    for u in self.users.values()
                    if u.admin and q["GroupName"] == "administrators"
                ]
            }
        if action == "GetUser":
            session = self.tokens.get(q["AccessToken"])
            if not session or session.expires < time.time():
                raise PermissionError()
            u = self.users[session.username]
            return {"Username": u.name, "UserAttributes": u.attrs}
        u = self.users[q["Username"]]
        if action == "AdminGetUser":
            return {"Username": u.name, "Enabled": True, "UserAttributes": u.attrs}
        if action == "AdminListGroupsForUser":
            return {"Groups": [{"GroupName": "administrators"}] if u.admin else []}
        raise ValueError("Unsupported local Cognito operation")

    def send(self, q):
        if q.get("Action") != "SendRawEmail":
            raise ValueError("Unsupported local SES operation")
        raw = base64.b64decode(q["RawMessage.Data"], validate=True)
        uid = uuid4().hex
        temp = self.inbox / (uid + ".tmp")
        temp.write_bytes(raw)
        temp.rename(self.inbox / (uid + ".eml"))
        return f'<SendRawEmailResponse xmlns="http://ses.amazonaws.com/doc/2010-12-01/"><SendRawEmailResult><MessageId>{uid}</MessageId></SendRawEmailResult><ResponseMetadata><RequestId>{uid}</RequestId></ResponseMetadata></SendRawEmailResponse>'
