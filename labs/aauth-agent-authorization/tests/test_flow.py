"""Copyright (c) 2026 Zenable, Inc. Every party of the lab, talking to each other in this process.

The parties install one release of the AAuth library, from one lockfile. What can
still break them is that library moving on to a newer draft, so these run the whole
lab against it: enrol, call, call on, ask the person, and get refused.
"""

import json
import shutil
import time
from collections.abc import Iterator
from pathlib import Path

import aauth
import aauth_service
import agent
import httpx
import parties
import person_server
import pytest
import relay
from fastapi import FastAPI
from fastapi.testclient import TestClient
from parties import Party

pytestmark = pytest.mark.integration

ACCESS = Path(__file__).parent.parent / "access"
LAB_AGENT = "aauth:lab-agent@person-server.localhost"
RELAY_AGENT = "aauth:relay@relay.localhost"
RELAY_URL = f"{Party.RELAY}/relay"
ECHO_URL = f"{Party.ECHO}/echo"


class Gateway(httpx.BaseTransport):
    """Stands in for agentgateway: the hostnames, routes and check of gateway.yaml."""

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        name, path = request.url.host.removesuffix(".localhost"), request.url.path
        if name == "person-server":
            return forward(person_server.app, request, path)
        if name == "relay" and path in (
            "/.well-known/aauth-agent.json",
            "/agent-jwks.json",
        ):
            return forward(relay.app, request, path)
        if path.startswith("/.well-known/"):
            return forward(aauth_service.app, request, f"/{name}{path}")
        path_and_query = request.url.raw_path.decode()
        verdict = forward(aauth_service.app, request, f"/check/{name}{path_and_query}")
        if verdict.status_code != 200:
            return verdict
        for header, value in verdict.headers.items():
            if header.startswith("x-aauth-"):
                request.headers[header] = value
        if name == "echo":
            return httpx.Response(200, json={"headers": dict(request.headers)})
        return forward(relay.app, request, path)


def forward(app: FastAPI, request: httpx.Request, path: str) -> httpx.Response:
    answer = TestClient(app).request(
        request.method, path, headers=request.headers, content=request.read()
    )
    return httpx.Response(
        answer.status_code, headers=answer.headers, content=answer.content
    )


class Lab:
    """What a learner does: change what the resources need, run the agent, and decide."""

    def __init__(self, access: Path, capsys: pytest.CaptureFixture[str]) -> None:
        self.access, self.capsys = access, capsys
        self.alice = TestClient(person_server.app)
        self.alice.auth = ("alice", "lab")

    def require(self, step: str) -> None:
        shutil.copy(ACCESS / f"{step}.toml", self.access)

    def agent(self, *argv: str) -> tuple[int, str]:
        code = agent.main(list(argv))
        return code, self.capsys.readouterr().out

    def call(self, url: str = RELAY_URL) -> tuple[list[str], dict[str, object]]:
        """The requests one call made, and the JSON it ended with."""
        _, printed = self.agent("call", url)
        requests = [line for line in printed.splitlines() if " -> " in line]
        return requests, json.loads(printed[printed.index("\n{") :])

    def decide(self, decision: str) -> None:
        (asked,) = self.alice.get("/requests").json()
        self.alice.post(f"/requests/{asked['id']}/{decision}").raise_for_status()

    def enrol(self) -> None:
        self.agent("register")
        self.decide("approve")
        self.agent("register")


@pytest.fixture
def lab(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> Iterator[Lab]:
    monkeypatch.setattr(aauth_service, "ACCESS", tmp_path / "current.toml")
    monkeypatch.setattr(agent, "STATE_FILE", tmp_path / "state" / "state.json")
    for module in (parties, agent, relay):
        monkeypatch.setattr(
            module, "https_client", lambda: httpx.Client(transport=Gateway())
        )
    lab = Lab(tmp_path / "current.toml", capsys)
    lab.require("01-identity")
    yield lab
    for kept in (
        person_server.agents,
        person_server.waiting,
        person_server.issued,
        parties._public_keys,
    ):
        kept.clear()


@pytest.fixture
def enrolled(lab: Lab) -> Lab:
    lab.enrol()
    return lab


def test_an_agent_gets_its_token_once_the_person_says_yes(lab: Lab) -> None:
    lab.agent("register")
    _, still_waiting = lab.agent("register")
    assert "-> 202" in still_waiting
    lab.decide("approve")
    _, approved = lab.agent("register")
    assert approved.endswith(f"enrolled as {LAB_AGENT}\n")


@pytest.mark.parametrize(
    "command", [["whoami"], ["call", ECHO_URL], ["sign", ECHO_URL]]
)
def test_a_command_that_needs_the_agent_token_says_to_enrol(
    lab: Lab, command: list[str]
) -> None:
    assert lab.agent(*command) == (1, "not enrolled; run register first\n")


def test_a_person_decides_once_and_revoking_outlasts_that_yes(lab: Lab) -> None:
    lab.agent("register")
    (asked,) = lab.alice.get("/requests").json()
    approve = f"/requests/{asked['id']}/approve"
    lab.alice.post(approve).raise_for_status()
    lab.alice.post("/agents/lab-agent/revoke").raise_for_status()
    assert lab.alice.post(approve).status_code == 409
    _, printed = lab.agent("register")
    assert printed.splitlines()[-1] == "the agent provider refused: denied"


@pytest.mark.parametrize(
    ("site", "status"),
    [(Party.PERSON_SERVER, 200), ("https://elsewhere.example", 403)],
)
def test_only_a_form_on_the_persons_own_page_decides(
    enrolled: Lab, site: str, status: int
) -> None:
    enrolled.require("03-consent")
    enrolled.agent("call", RELAY_URL)
    (asked,) = enrolled.alice.get("/requests").json()
    for action in (f"/requests/{asked['id']}/approve", "/agents/lab-agent/revoke"):
        sent = enrolled.alice.post(action, headers={"Origin": site})
        assert sent.status_code == status


def test_with_identity_alone_each_resource_knows_only_who_called_it(
    enrolled: Lab,
) -> None:
    requests, answer = enrolled.call()
    assert requests == [f"GET {RELAY_URL} -> 200"]
    assert answer["relay_saw"]["x-aauth-agent"] == LAB_AGENT
    assert answer["echo_saw"]["x-aauth-agent"] == RELAY_AGENT


def test_a_chained_call_is_for_the_person_and_only_the_person_server_knows_the_chain(
    enrolled: Lab,
) -> None:
    enrolled.require("02-auth-token")
    requests, answer = enrolled.call()
    assert requests == [
        f"GET {RELAY_URL} -> 401",
        f"POST {Party.PERSON_SERVER}/person -> 200",
        f"GET {RELAY_URL} -> 401",
        f"POST {Party.PERSON_SERVER}/token -> 200",
        f"GET {RELAY_URL} -> 200",
    ]
    relay_saw, echo_saw = answer["relay_saw"], answer["echo_saw"]
    assert (relay_saw["x-aauth-scope"], echo_saw["x-aauth-scope"]) == (
        "relay:read",
        "echo:read",
    )
    assert relay_saw["x-aauth-person"] != echo_saw["x-aauth-person"]
    assert echo_saw["x-aauth-agent"] == "none"
    assert enrolled.alice.get("/log").json()[-1] == {
        "issued": "auth_token",
        "for": Party.ECHO,
        "scope": "echo:read",
        "person": "alice",
        "chain": [LAB_AGENT, RELAY_AGENT],
    }


@pytest.mark.parametrize(
    ("scope", "decision", "outcome"),
    [
        ("relay:write", "approve", '"x-aauth-scope": "relay:write"'),
        ("relay:write", "deny", "refused: denied"),
        (
            "relay:write relay:read",
            "approve",
            '"x-aauth-scope": "relay:write relay:read"',
        ),
    ],
)
def test_anything_beyond_reading_waits_for_the_person(
    enrolled: Lab, scope: str, decision: str, outcome: str
) -> None:
    enrolled.require("03-consent")
    wanted = enrolled.access.read_text().replace("relay:write", scope)
    enrolled.access.write_text(wanted)
    _, asked = enrolled.agent("call", RELAY_URL)
    assert "requirement=interaction" in asked
    enrolled.decide(decision)
    _, decided = enrolled.agent("call", RELAY_URL)
    assert outcome in decided


def test_revoking_an_agent_ends_a_yes_it_has_not_collected(enrolled: Lab) -> None:
    enrolled.require("03-consent")
    enrolled.agent("call", RELAY_URL)
    enrolled.decide("approve")
    enrolled.alice.post("/agents/lab-agent/revoke").raise_for_status()
    _, printed = enrolled.agent("call", RELAY_URL)
    assert printed.splitlines()[-1] == "the Person Server refused: denied"


def test_revoking_an_agent_stops_whatever_asks_the_person_server(enrolled: Lab) -> None:
    enrolled.require("02-auth-token")
    enrolled.call()
    enrolled.alice.post("/agents/lab-agent/revoke").raise_for_status()

    _, answer = enrolled.call()
    assert answer["relay_saw"]["x-aauth-level"] == "authorized"
    assert answer["echo_not_reached"] == "revoked_upstream_token"

    enrolled.agent("forget")
    code, printed = enrolled.agent("call", RELAY_URL)
    assert (code, printed.splitlines()[-1]) == (1, "the Person Server refused: denied")

    enrolled.require("01-identity")
    assert enrolled.call()[1]["echo_saw"]["x-aauth-agent"] == RELAY_AGENT


@pytest.mark.parametrize("revoked_first", [True, False])
def test_a_yes_to_a_new_key_never_covers_the_old_one(
    enrolled: Lab, revoked_first: bool
) -> None:
    enrolled.require("02-auth-token")
    enrolled.call()
    old_key_and_tokens = agent.STATE_FILE.read_text()
    if revoked_first:
        enrolled.alice.post("/agents/lab-agent/revoke").raise_for_status()
    enrolled.agent("reset")
    enrolled.enrol()
    assert enrolled.call()[1]["echo_saw"]["x-aauth-level"] == "authorized"

    agent.STATE_FILE.write_text(old_key_and_tokens)
    assert enrolled.call()[1]["echo_not_reached"] == "revoked_upstream_token"
    enrolled.agent("forget")
    _, printed = enrolled.agent("call", RELAY_URL)
    assert printed.splitlines()[-1] == "the Person Server refused: denied"


@pytest.mark.parametrize(
    ("signed", "sent", "age", "status"),
    [
        (ECHO_URL, ECHO_URL, 0, 200),
        (f"{ECHO_URL}?a=1", f"{ECHO_URL}?a=1", 0, 200),
        (ECHO_URL, f"{Party.ECHO}/not-echo", 0, 401),
        (ECHO_URL, f"{ECHO_URL}?a=1", 0, 401),
        (ECHO_URL, ECHO_URL, 61, 401),
    ],
    ids=["as signed", "with its query", "another path", "query added", "too late"],
)
def test_a_signature_is_good_for_one_target_and_one_minute(
    enrolled: Lab,
    monkeypatch: pytest.MonkeyPatch,
    signed: str,
    sent: str,
    age: int,
    status: int,
) -> None:
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now - age)
    _, printed = enrolled.agent("sign", signed)
    monkeypatch.setattr(time, "time", lambda: now)
    headers = dict(line.split(": ", 1) for line in printed.splitlines())
    with httpx.Client(transport=Gateway()) as http:
        assert http.get(sent, headers=headers).status_code == status


@pytest.mark.parametrize("name", ["stranger", "echo"])
def test_only_an_agent_provider_we_know_can_vouch_for_an_agent(
    lab: Lab, name: str
) -> None:
    token = aauth.create_agent_token(
        f"https://{name}.localhost",
        f"aauth:lab-agent@{name}.localhost",
        person_server.PUBLIC_KEY,
        person_server.KEY,
        person_server.KID,
    )
    headers = aauth.AgentRequestSigner(
        person_server.KEY, agent_token=token
    ).sign_request("GET", ECHO_URL, {}, None, token=token)
    with httpx.Client(transport=Gateway()) as http:
        refused = http.get(ECHO_URL, headers=headers)
    assert refused.status_code == 401
    assert refused.headers["signature-error"] == "error=invalid_jwt"


def test_a_key_its_issuer_withdrew_stops_working(
    enrolled: Lab, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert enrolled.call(ECHO_URL)[0] == [f"GET {ECHO_URL} -> 200"]
    monkeypatch.setattr(person_server, "KID", "its-next-key")
    clock = time.monotonic
    monkeypatch.setattr(time, "monotonic", lambda: clock() + parties.KEYS_LAST)
    assert enrolled.call(ECHO_URL)[0] == [f"GET {ECHO_URL} -> 401"]


def test_an_issuer_that_is_down_is_asked_once_a_minute(
    lab: Lab, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[httpx.Request] = []

    def down(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        return httpx.Response(503)

    monkeypatch.setattr(
        parties,
        "https_client",
        lambda: httpx.Client(transport=httpx.MockTransport(down)),
    )
    wanted = (Party.RELAY, "aauth-agent.json", "a-made-up-key")
    with pytest.raises(httpx.HTTPStatusError):
        parties.public_keys(*wanted)
    assert parties.public_keys(*wanted) == {"keys": []}
    assert len(asked) == 1


@pytest.mark.parametrize(
    ("step", "needed"), [("01-identity", "agent"), ("02-auth-token", "person")]
)
def test_a_caller_with_nothing_is_told_what_to_bring(
    lab: Lab, step: str, needed: str
) -> None:
    lab.require(step)
    with httpx.Client(transport=Gateway()) as http:
        refused = http.get(RELAY_URL)
    assert refused.status_code == 401
    assert refused.headers["aauth-requirement"] == f"requirement={needed}-token"


def test_a_caller_cannot_send_the_headers_the_gateway_adds(enrolled: Lab) -> None:
    _, printed = enrolled.agent("sign", ECHO_URL)
    headers = dict(line.split(": ", 1) for line in printed.splitlines())
    with httpx.Client(transport=Gateway()) as http:
        seen = http.get(ECHO_URL, headers=headers | {"x-aauth-scope": "echo:admin"})
    assert seen.json()["headers"]["x-aauth-scope"] == "none"
