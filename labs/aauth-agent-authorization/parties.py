"""Copyright (c) 2026 Zenable, Inc. What every party in this lab shares.

The three servers, the certificate behind them, how a server's public keys are
found, and what an agent does with its key. The agent on your desktop and the
relay are both agents, so both get their tokens with the code here.
"""

import json
import ssl
import time
from collections.abc import Callable
from enum import StrEnum
from pathlib import Path
from typing import Any, Self
from urllib.parse import urljoin, urlsplit

import aauth
import httpx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.instrumentation.utils import suppress_http_instrumentation
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

CERTIFICATE = Path(__file__).parent / "certs" / "cert.pem"


class Party(StrEnum):
    """A server in this lab: its address, and the well-known document of each role it has.

    AAuth names a server by its https address, with no port and no path, so each party
    has a hostname of its own. The gateway answers at all three.
    """

    documents: tuple[str, ...]

    def __new__(cls, address: str, *documents: str) -> Self:
        party = str.__new__(cls, address)
        party._value_ = address
        party.documents = documents
        return party

    PERSON_SERVER = (
        "https://person-server.localhost",
        "aauth-agent.json",
        "aauth-person.json",
    )
    RELAY = "https://relay.localhost", "aauth-agent.json", "aauth-resource.json"
    ECHO = "https://echo.localhost", "aauth-resource.json"


def https_client() -> httpx.Client:
    """An HTTPS client that trusts the lab's own certificate and nothing else."""
    return httpx.Client(
        timeout=10, verify=ssl.create_default_context(cafile=str(CERTIFICATE))
    )


def start_tracing(service: str) -> TracerProvider:
    """Send this party's spans to Jaeger each second, so trace.sh finds a whole call."""
    provider = TracerProvider(resource=Resource.create({"service.name": service}))
    provider.add_span_processor(
        BatchSpanProcessor(
            OTLPSpanExporter(endpoint="http://127.0.0.1:4318/v1/traces"),
            schedule_delay_millis=1000,
        )
    )
    trace.set_tracer_provider(provider)
    HTTPXClientInstrumentor().instrument()
    return provider


# --- reading what other parties publish ----------------------------------------

_metadata: dict[tuple[str, str], dict[str, Any]] = {}
# When we last asked for an issuer's keys, when we last got them, and the keys.
_public_keys: dict[tuple[str, str], tuple[float, float, list[dict[str, Any]]]] = {}
KEYS_LAST = 5 * 60


def check_role(issuer: str, document: str) -> None:
    """A token names the address to fetch its issuer's keys from, and anyone can write a
    token. So we fetch from, and believe, only a party that has the role."""
    if not any(issuer == party and document in party.documents for party in Party):
        raise aauth.TokenError(f"{issuer} is not known here", error_code="invalid_jwt")


def metadata(issuer: str, document: str) -> dict[str, Any]:
    """A server's metadata, from the well-known path its role uses."""
    check_role(issuer, document)
    if (issuer, document) not in _metadata:
        with suppress_http_instrumentation(), https_client() as http:
            found = http.get(f"{issuer}/.well-known/{document}")
        found.raise_for_status()
        if found.json()["issuer"] != issuer:
            raise aauth.TokenError("issuer mismatch", error_code="issuer_mismatch")
        _metadata[issuer, document] = found.json()
    return _metadata[issuer, document]


def public_keys(issuer: str, document: str, kid: str) -> dict[str, Any]:
    """The keys an issuer publishes. We fetch them again after five minutes, so a key it
    withdraws stops working, and sooner for a key we haven't seen. We never ask more than
    once a minute, so a stream of made-up keys can't turn into a stream of requests."""
    check_role(issuer, document)
    asked, fetched, keys = _public_keys.get((issuer, document), (-60, -KEYS_LAST, []))
    now = time.monotonic()
    if now - fetched >= KEYS_LAST:
        keys = []
    if kid not in [key["kid"] for key in keys] and now - asked >= 60:
        _public_keys[issuer, document] = (now, fetched, keys)
        address = metadata(issuer, document)["jwks_uri"]
        with suppress_http_instrumentation(), https_client() as http:
            keys = http.get(address).raise_for_status().json()["keys"]
        _public_keys[issuer, document] = (now, now, keys)
    return {"keys": keys}


# --- reading tokens ------------------------------------------------------------


def claims(token: str) -> dict[str, Any]:
    return aauth.parse_token_claims(token)["payload"]


def token_type(token: str) -> str:
    return aauth.parse_token_claims(token)["header"]["typ"]


def presented_token(signature_key: str) -> str:
    """The token a request was signed with, out of its Signature-Key header."""
    return aauth.parse_signature_key(signature_key)["params"]["jwt"]


def fresh(token: str | None) -> bool:
    return token is not None and claims(token)["exp"] > time.time() + 30


def note_token(label: str, token: str) -> None:
    """Put a token's claims on the current span, so Jaeger shows who acted for whom."""
    for name in ("iss", "sub", "aud", "scope"):
        if name in claims(token):
            trace.get_current_span().set_attribute(
                f"aauth.{label}.{name}", str(claims(token)[name])
            )


# --- being an agent ------------------------------------------------------------


class Refused(Exception):
    """The Person Server said no, and which error it gave."""


class NeedsPerson(Exception):
    """The Person Server has to ask its person before it can answer."""

    def __init__(self, link: str, poll: str) -> None:
        super().__init__(link)
        self.link, self.poll = link, poll


class Agent:
    """A private key, the agent token that vouches for it, and what they are good for."""

    def __init__(
        self,
        key: Ed25519PrivateKey,
        agent_token: str,
        *,
        can_reach_person: bool,
        on_response: Callable[[httpx.Response], None] = lambda response: None,
        on_token: Callable[[str, str], None] = note_token,
    ) -> None:
        self.agent_token = agent_token
        self.public_key = aauth.public_key_to_jwk(key.public_key())
        self.signer = aauth.AgentRequestSigner(key, agent_token=agent_token)
        self.capabilities = ["interaction"] if can_reach_person else []
        self.on_response, self.on_token = on_response, on_token

    def send(
        self,
        http: httpx.Client,
        method: str,
        url: str,
        token: str,
        body: dict[str, Any] | None = None,
    ) -> httpx.Response:
        """One signed request, with the token in the Signature-Key header."""
        content = None if body is None else json.dumps(body).encode()
        headers = {} if body is None else {"Content-Type": "application/json"}
        headers |= self.sign(method, url, headers, content, token)
        response = http.request(method, url, headers=headers, content=content)
        self.on_response(response)
        return response

    def sign(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        content: bytes | None,
        token: str,
    ) -> dict[str, str]:
        return self.signer.sign_request(
            method, url, headers, content, token=token, recipient_role="ps"
        )

    def get(
        self,
        http: httpx.Client,
        url: str,
        held: dict[str, str],
        upstream_token: str | None = None,
    ) -> httpx.Response:
        """GET a URL. Each 401 names the credential it wants: get that one, try again,
        and stop when it asks for the one it has just seen.

        `held` keeps the person token and the auth token for this resource between
        calls. `upstream_token` is what our own caller presented, when we have one.
        """
        resource = "https://{0.netloc}".format(urlsplit(url))
        token = held["auth"] if fresh(held.get("auth")) else self.agent_token
        shown = None
        while token != shown:
            response = self.send(http, "GET", url, token)
            shown = token
            if response.status_code != 401:
                break
            wanted = aauth.parse_aauth_requirement(
                response.headers["aauth-requirement"]
            )
            if wanted["requirement"] == "agent-token":
                token = self.agent_token
            elif wanted["requirement"] == "person-token":
                if not fresh(held.get("person")):
                    held["person"] = self.ask_for_person_token(
                        http, resource, upstream_token
                    )
                token = held["person"]
            elif wanted["requirement"] == "auth-token":
                held["auth"] = self.ask_for_auth_token(
                    http, resource, wanted["resource_token"], shown, upstream_token
                )
                token = held["auth"]
        return response

    def ask_for_person_token(
        self, http: httpx.Client, resource: str, upstream_token: str | None
    ) -> str:
        """Who are we acting for, at this one resource?"""
        server = self.person_server(upstream_token)
        endpoint = metadata(server, "aauth-person.json")["person_token_endpoint"]
        answer = self.ask(http, endpoint, {"resource": resource}, upstream_token)
        aauth.verify_person_token(
            answer["person_token"],
            public_keys,
            expected_iss=server,
            expected_aud=resource,
            request_signing_jwk=self.public_key,
        )
        self.on_token("person", answer["person_token"])
        return answer["person_token"]

    def ask_for_auth_token(
        self,
        http: httpx.Client,
        resource: str,
        resource_token: str,
        shown: str,
        upstream_token: str | None,
    ) -> str:
        """May we do what this resource token describes? `shown` is what earned it."""
        server = self.person_server(upstream_token)
        aauth.verify_resource_token(
            resource_token,
            public_keys,
            presented_token=shown,
            expected_iss=resource,
            expected_ps=server,
            expected_agent_jkt=aauth.calculate_jwk_thumbprint(self.public_key),
        )
        endpoint = metadata(server, "aauth-person.json")["auth_token_endpoint"]
        body = {"resource_token": resource_token, "presented_token": shown}
        answer = self.ask(http, endpoint, body, upstream_token)
        return self.checked_auth_token(answer, server, resource)

    def collect(self, http: httpx.Client, poll: str, resource: str) -> str:
        """Come back for an auth token the person had to decide about."""
        answer = self.answer(self.send(http, "GET", poll, self.agent_token))
        return self.checked_auth_token(answer, self.person_server(None), resource)

    def checked_auth_token(
        self, answer: dict[str, Any], server: str, resource: str
    ) -> str:
        aauth.verify_token(
            answer["auth_token"],
            public_keys,
            expected_typ="aa-auth+jwt",
            expected_iss=server,
            expected_aud=resource,
            request_signing_jwk=self.public_key,
        )
        self.on_token("auth", answer["auth_token"])
        return answer["auth_token"]

    def person_server(self, upstream_token: str | None) -> str:
        """Our own person's server, or our caller's person's when we act for a caller."""
        if upstream_token is None:
            return claims(self.agent_token)["ps"]
        upstream = claims(upstream_token)
        return upstream.get("ps", upstream["iss"])

    def ask(
        self,
        http: httpx.Client,
        endpoint: str,
        body: dict[str, Any],
        upstream_token: str | None,
    ) -> dict[str, Any]:
        body |= {"capabilities": self.capabilities}
        if upstream_token is not None:
            body |= {"upstream_token": upstream_token}
        return self.answer(self.send(http, "POST", endpoint, self.agent_token, body))

    def answer(self, response: httpx.Response) -> dict[str, Any]:
        if response.status_code == 202:
            wanted = aauth.parse_aauth_requirement(
                response.headers["aauth-requirement"]
            )
            raise NeedsPerson(
                link=f"{wanted['url']}?code={wanted['code']}",
                poll=urljoin(str(response.url), response.headers["location"]),
            )
        if response.status_code != 200:
            raise Refused(response.json()["error"])
        return response.json()
