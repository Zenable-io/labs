"""Copyright (c) 2026 Zenable, Inc. A Person Server, with an agent provider beside it.

As an agent provider it enrols agents, and issues an agent token once the person
says yes. As a Person Server it issues the tokens that let an agent act for that
person, asks the person about anything beyond reading, and keeps the record of
which agent asked for what, and on whose call.

Everything lives in memory: restart it and every agent has to enrol again.
"""

import hashlib
import hmac
import html
import json
import secrets
import time
from dataclasses import dataclass
from typing import Annotated, Any, Literal

import aauth
import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from opentelemetry import trace
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from parties import Party, claims, presented_token, public_keys, start_tracing

PERSON, PASSWORD = "alice", "lab"
DAY = 24 * 60 * 60
# Crockford base32: no letter that reads like a digit.
CODE_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"

KEY, _ = aauth.generate_ed25519_keypair()
PUBLIC_KEY = aauth.public_key_to_jwk(KEY.public_key())
KID = aauth.calculate_jwk_thumbprint(PUBLIC_KEY)
DIRECTED_ID_SECRET = secrets.token_bytes(32)


@dataclass
class Enrolment:
    """One key, acting under one name for as long as the person stands by it."""

    agent: str
    key: str  # its thumbprint
    active: bool = True


app = FastAPI()
agents: dict[str, Enrolment] = {}  # agent identifier -> the last key let in under it
waiting: dict[str, dict[str, Any]] = {}  # what a person has to decide, by id
issued: dict[str, dict[str, Any]] = {}  # every token given out, by its jti


# --- who is asking -------------------------------------------------------------


async def raw_body(request: Request) -> bytes:
    return await request.body()


Body = Annotated[bytes, Depends(raw_body)]


def keys_of(issuer: str, document: str, kid: str) -> dict[str, Any]:
    return (
        jwks() if issuer == Party.PERSON_SERVER else public_keys(issuer, document, kid)
    )


def signing_agent(request: Request, body: bytes) -> dict[str, Any]:
    """The claims of the agent token this request was signed with, once verified."""
    result = aauth.RequestVerifier(
        canonical_authorities=["person-server.localhost"],
        resource_id=Party.PERSON_SERVER,
        jwks_fetcher=keys_of,
        additional_signature_components=["content-digest", "content-type"]
        if body
        else [],
    ).verify_request(
        request.method,
        Party.PERSON_SERVER + request.url.path,
        dict(request.headers),
        body or None,
        require_identity=True,
    )
    if not result["valid"]:
        raise aauth.SignatureError(result["error"], error_code=result["error_code"])
    return result["claims"]


def signing_key(request: Request, body: bytes) -> dict[str, Any]:
    """The bare key this request was signed with. Enrolling starts before any token."""
    signature_key = request.headers.get("signature-key", "")
    covered = ["@method", "@authority", "@path", "signature-key"]
    if not signature_key.startswith("sig=hwk;") or not aauth.verify_signature(
        request.method,
        Party.PERSON_SERVER + request.url.path,
        dict(request.headers),
        body or None,
        request.headers.get("signature-input", ""),
        request.headers.get("signature", ""),
        signature_key,
        required_components=[*covered, "content-digest"] if body else covered,
    ):
        raise aauth.SignatureError("enrol with a request signed by the new key")
    return aauth.parse_signature_key(signature_key)["params"]


def person(login: Annotated[HTTPBasicCredentials, Depends(HTTPBasic())]) -> str:
    given = f"{login.username}:{login.password}".encode()
    if not secrets.compare_digest(given, f"{PERSON}:{PASSWORD}".encode()):
        raise HTTPException(401, headers={"WWW-Authenticate": "Basic"})
    return login.username


Person = Annotated[str, Depends(person)]


def own_page(request: Request) -> None:
    """Refuse a form on another site. The browser would send it with the person's password.

    A browser names the site a form came from. curl names none.
    """
    if request.headers.get("origin", Party.PERSON_SERVER) != Party.PERSON_SERVER:
        raise HTTPException(403, f"decide this at {Party.PERSON_SERVER}")


def problem(status: int, error: str, detail: str) -> JSONResponse:
    return JSONResponse(
        {"error": error, "detail": detail},
        status,
        media_type="application/problem+json",
    )


class Refusal(Exception):
    def __init__(self, error: str, detail: str, status: int = 403) -> None:
        super().__init__(detail)
        self.error, self.status = error, status


@app.exception_handler(Refusal)
def refused(request: Request, no: Refusal) -> JSONResponse:
    return problem(no.status, no.error, str(no))


@app.exception_handler(aauth.TokenError)
def bad_token(request: Request, no: aauth.TokenError) -> JSONResponse:
    return problem(400, no.error_code or "invalid_request", str(no))


@app.exception_handler(aauth.SignatureError)
def bad_signature(request: Request, no: aauth.SignatureError) -> JSONResponse:
    answer = problem(401, no.error_code, str(no))
    answer.headers["Signature-Error"] = aauth.build_signature_error(no.error_code)
    return answer


# --- agent provider: who an agent is ---------------------------------------------


@app.get("/.well-known/aauth-agent.json")
def agent_provider_metadata() -> dict[str, Any]:
    return aauth.generate_agent_metadata(
        Party.PERSON_SERVER,
        f"{Party.PERSON_SERVER}/jwks.json",
        client_name="Lab agent provider",
    )


@app.get("/jwks.json")
def jwks() -> dict[str, Any]:
    return aauth.generate_jwks([PUBLIC_KEY | {"kid": KID}])


@app.post("/register")
def register(request: Request, body: Body) -> Response:
    """A new agent shows its key. A person has to say it is theirs."""
    public_key = signing_key(request, body)
    agent = f"aauth:{json.loads(body)['agent_name']}@person-server.localhost"
    aauth.identifiers.validate_agent_identifier(agent)
    return hold({"kind": "enrolment", "agent": agent, "public_key": public_key})


@app.get("/register/{number}")
def registered(number: str, request: Request) -> Response:
    asked = held(number)
    public_key = signing_key(request, b"")
    if public_key["x"] != asked["public_key"]["x"]:
        raise Refusal("denied", "another key asked for this")
    if asked["status"] == "waiting":
        return still_waiting(asked)
    del waiting[number]
    if asked["status"] == "denied" or not asked["enrolment"].active:
        raise Refusal("denied", f"{PERSON} said no")
    token = aauth.create_agent_token(
        Party.PERSON_SERVER,
        asked["agent"],
        public_key,
        KEY,
        KID,
        exp=int(time.time()) + DAY,
        ps=Party.PERSON_SERVER,
    )
    return JSONResponse({"agent_token": token})


# --- Person Server: who an agent acts for, and what it may do ----------------------


@app.get("/.well-known/aauth-person.json")
def person_server_metadata() -> dict[str, Any]:
    return aauth.generate_ps_metadata(
        Party.PERSON_SERVER,
        auth_token_endpoint=f"{Party.PERSON_SERVER}/token",
        jwks_uri=f"{Party.PERSON_SERVER}/jwks.json",
        person_token_endpoint=f"{Party.PERSON_SERVER}/person",
        name="Lab Person Server",
    )


def acting_for(
    agent: dict[str, Any], agent_token: str, asked: dict[str, Any]
) -> tuple[Enrolment, list[str], int | None]:
    """The enrolment this request starts from, the agents behind it, first caller first,
    and when their authority ends.

    An agent of our person's acts for that person. Any other agent has to show the
    token it was called with, and then acts for the person that token was issued for.
    """
    if "upstream_token" not in asked:
        enrolment = agents.get(agent["sub"])
        key = aauth.calculate_jwk_thumbprint(agent["cnf"]["jwk"])
        if enrolment is None or not enrolment.active or enrolment.key != key:
            raise Refusal("denied", f"{agent['sub']} doesn't act for anyone here")
        return enrolment, [agent["sub"]], None
    upstream = aauth.verify_upstream_token(
        asked["upstream_token"],
        keys_of,
        intermediary_agent_token=agent_token,
        person_server=Party.PERSON_SERVER,
    )
    call = issued[upstream["jti"]]
    if not call["enrolment"].active:
        raise aauth.TokenError(
            f"{call['enrolment'].agent} was revoked",
            error_code="revoked_upstream_token",
        )
    return call["enrolment"], [*call["chain"], agent["sub"]], upstream["exp"]


@app.post("/person")
def issue_person_token(request: Request, body: Body) -> Response:
    """Who the agent acts for, told to one resource."""
    agent, asked = signing_agent(request, body), json.loads(body)
    agent_token = presented_token(request.headers["signature-key"])
    enrolment, chain, upstream_exp = acting_for(agent, agent_token, asked)
    # Two resources get two identifiers for the same person, so they can't compare notes.
    directed_id = hmac.new(
        DIRECTED_ID_SECRET, f"{PERSON} at {asked['resource']}".encode(), hashlib.sha256
    ).hexdigest()[:16]
    token = aauth.create_person_token(
        Party.PERSON_SERVER,
        asked["resource"],
        directed_id,
        agent["cnf"]["jwk"],
        KEY,
        KID,
        agent_exp=agent["exp"],
        upstream_exp=upstream_exp,
    )
    return give("person_token", token, enrolment, chain)


@app.post("/token")
def issue_auth_token(request: Request, body: Body) -> Response:
    """What the agent may do at one resource, as that resource described it."""
    agent, asked = signing_agent(request, body), json.loads(body)
    agent_token = presented_token(request.headers["signature-key"])
    enrolment, chain, upstream_exp = acting_for(agent, agent_token, asked)
    wanted = aauth.verify_resource_token(
        asked["resource_token"],
        keys_of,
        presented_token=asked["presented_token"],
        expected_aud=Party.PERSON_SERVER,
        expected_ps=Party.PERSON_SERVER,
        expected_agent_jkt=aauth.calculate_jwk_thumbprint(agent["cnf"]["jwk"]),
    )
    grant = {
        "kind": "consent",
        "agent": agent["sub"],
        "resource": wanted["iss"],
        "scope": wanted["scope"],
        "sub": wanted["sub"],
        "public_key": agent["cnf"]["jwk"],
        "agent_exp": agent["exp"],
        "presented_exp": claims(asked["presented_token"])["exp"],
        "upstream_exp": upstream_exp,
        "enrolment": enrolment,
        "chain": chain,
    }
    scopes = wanted["scope"].split()
    if scopes and all(scope.endswith(":read") for scope in scopes):
        return authorize(grant)
    if "interaction" not in asked["capabilities"]:
        raise Refusal("user_unreachable", f"{agent['sub']} can't reach a person")
    return hold(grant)


@app.get("/pending/{number}")
def decided(number: str, request: Request) -> Response:
    grant = held(number)
    if signing_agent(request, b"")["sub"] != grant["agent"]:
        raise Refusal("denied", "another agent asked for this")
    if grant["status"] == "waiting":
        return still_waiting(grant)
    del waiting[number]
    # A yes the agent hasn't collected yet ends when the agent is revoked.
    if grant["status"] == "denied" or not grant["enrolment"].active:
        raise Refusal("denied", f"{PERSON} said no")
    return authorize(grant)


def authorize(grant: dict[str, Any]) -> Response:
    token = aauth.create_auth_token(
        Party.PERSON_SERVER,
        grant["resource"],
        grant["public_key"],
        KEY,
        KID,
        ps=Party.PERSON_SERVER,
        sub=grant["sub"],
        scope=grant["scope"],
        agent_exp=grant["agent_exp"],
        presented_exp=grant["presented_exp"],
        upstream_exp=grant["upstream_exp"],
        dwk="aauth-person.json",
    )
    return give("auth_token", token, grant["enrolment"], grant["chain"])


def give(kind: str, token: str, enrolment: Enrolment, chain: list[str]) -> Response:
    """Hand a token out, and write down who asked and on whose call."""
    said = claims(token)
    issued[said["jti"]] = {
        "issued": kind,
        "for": said["aud"],
        "scope": said.get("scope"),
        "person": PERSON,
        "chain": chain,
        "enrolment": enrolment,
    }
    trace.get_current_span().set_attribute("aauth.chain", " -> ".join(chain))
    return JSONResponse({kind: token, "expires_in": said["exp"] - int(time.time())})


def held(number: str) -> dict[str, Any]:
    if number not in waiting:
        raise Refusal("expired", "nothing is waiting at this address", status=404)
    return waiting[number]


def hold(request: dict[str, Any]) -> Response:
    """Put a request in front of the person, and tell the agent to come back."""
    code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(8))
    number = secrets.token_urlsafe(9)
    waiting[number] = request | {"id": number, "status": "waiting", "code": code}
    return still_waiting(waiting[number])


def still_waiting(request: dict[str, Any]) -> Response:
    if request["kind"] == "enrolment":
        path, requirement = "register", aauth.build_approval_requirement()
    else:
        path, requirement = (
            "pending",
            aauth.build_interaction_requirement(
                f"{Party.PERSON_SERVER}/interaction", request["code"]
            ),
        )
    return JSONResponse(
        {"status": "pending"},
        202,
        {
            "Location": f"{Party.PERSON_SERVER}/{path}/{request['id']}",
            "AAuth-Requirement": requirement,
            "Retry-After": "0",
            "Cache-Control": "no-store",
        },
    )


# --- the person's own pages, and the same things for curl --------------------------


@app.get("/requests")
def requests(_: Person) -> list[dict[str, Any]]:
    """What is waiting for the person to decide."""
    shown = ("id", "kind", "agent", "resource", "scope")
    return [
        {name: request[name] for name in shown if name in request}
        for request in waiting.values()
        if request["status"] == "waiting"
    ]


@app.post("/requests/{number}/{decision}", dependencies=[Depends(own_page)])
def decide(
    number: str, decision: Literal["approve", "deny"], request: Request, _: Person
) -> Response:
    asked = held(number)
    if asked["status"] != "waiting":
        raise Refusal("decided", f"{PERSON} already decided this", status=409)
    asked["status"] = {"approve": "approved", "deny": "denied"}[decision]
    if asked["kind"] == "enrolment" and decision == "approve":
        name, key = asked["agent"], aauth.calculate_jwk_thumbprint(asked["public_key"])
        # A name stands for one key, so this yes ends the key that had the name before.
        if name in agents:
            agents[name].active = False
        asked["enrolment"] = agents[name] = Enrolment(name, key)
    return done(request, {asked["status"]: asked["agent"]})


@app.post("/agents/{name}/revoke", dependencies=[Depends(own_page)])
def revoke(name: str, request: Request, _: Person) -> Response:
    agent = f"aauth:{name}@person-server.localhost"
    if agent not in agents:
        raise HTTPException(404)
    agents[agent].active = False
    return done(request, {"revoked": agent})


@app.get("/log")
def log(_: Person) -> list[dict[str, Any]]:
    """Every token given out, oldest first."""
    shown = ("issued", "for", "scope", "person", "chain")
    return [{name: entry[name] for name in shown} for entry in issued.values()]


def done(request: Request, answer: dict[str, str]) -> Response:
    if "text/html" in request.headers.get("accept", ""):
        return RedirectResponse("/", 303)
    return JSONResponse(answer)


@app.get("/interaction")
def interaction(code: str, _: Person) -> HTMLResponse:
    """Where an agent sends its person to decide about one request."""
    asked = [r for r in waiting.values() if r["code"] == code.replace("-", "").upper()]
    return page("A request for you", asked)


@app.get("/")
def home(_: Person) -> HTMLResponse:
    return page("Waiting for you", list(waiting.values()), everything=True)


def page(
    title: str, asked: list[dict[str, Any]], *, everything: bool = False
) -> HTMLResponse:
    """The person's page. Agents choose their own names, so every value is escaped."""

    def text(value: Any) -> str:
        return html.escape(str(value or ""))

    def button(action: str, label: str) -> str:
        return f'<form method="post" action="{text(action)}"><button>{label}</button></form>'

    def table(rows: list[list[str]]) -> str:
        cells = ["".join(f"<td>{cell}</td>" for cell in row) for row in rows]
        return f"<table><tr>{'</tr><tr>'.join(cells)}</tr></table>"

    rows = [
        [
            f"<b>{text(request['agent'])}</b>",
            "wants to act for you"
            if request["kind"] == "enrolment"
            else f"wants <b>{text(request['scope'])}</b> at {text(request['resource'])}",
            button(f"/requests/{request['id']}/approve", "Approve"),
            button(f"/requests/{request['id']}/deny", "Deny"),
        ]
        for request in asked
        if request["status"] == "waiting"
    ]
    content = f"<h2>{title}</h2>" + (table(rows) if rows else "<p>Nothing.</p>")
    if everything:
        names = {agent: agent.split(":")[1].split("@")[0] for agent in agents}
        active = [
            [
                text(agent),
                "active" if enrolment.active else "revoked",
                button(f"/agents/{names[agent]}/revoke", "Revoke"),
            ]
            for agent, enrolment in agents.items()
        ]
        given = [
            [text(entry["issued"]), text(entry["for"]), text(entry["scope"])]
            + [text(" → ".join(entry["chain"]))]
            for entry in issued.values()
        ]
        content += "<h2>Your agents</h2>" + (
            table(active) if active else "<p>None.</p>"
        )
        content += "<h2>Tokens issued</h2>" + (
            table(given) if given else "<p>None.</p>"
        )
    style = (
        "body{font:16px system-ui;margin:2rem auto;max-width:70rem}"
        "td{padding:.4rem 1rem .4rem 0}button{font:inherit;padding:.2rem 1rem}"
    )
    return HTMLResponse(
        f"<!doctype html><title>Person Server</title><style>{style}</style>"
        f"<h1>{text(PERSON.title())}'s Person Server</h1>{content}"
    )


@app.get("/healthz")
def healthz() -> dict[str, str]:
    return {"status": "ok"}


if __name__ == "__main__":
    start_tracing("person-server")
    FastAPIInstrumentor.instrument_app(
        app, excluded_urls="healthz,well-known,jwks", exclude_spans=["receive", "send"]
    )
    uvicorn.run(app, host="127.0.0.1", port=8765, log_level="warning")
