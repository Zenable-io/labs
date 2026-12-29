"""Copyright (c) 2026 Zenable, Inc. An AAuth agent, one step per command.

    uv run python agent.py register        enrol with the agent provider, get an agent token
    uv run python agent.py whoami          what the agent token says about us
    uv run python agent.py call URL        sign a request, and fetch what each 401 asks for
    uv run python agent.py sign URL        print one signed request's headers, for replaying by hand
    uv run python agent.py forget          drop the tokens held for resources, keep the identity
    uv run python agent.py reset           forget the key, the tokens and anything pending

Every command does one round and exits. When a person has to decide something
first (an enrolment, a consent), the command prints where, and stops. Run it again
afterwards and it picks up where it left off. The key and the tokens live in
~/.aauth-lab/, outside the lab, so nothing private rides along when the lab is copied.
"""

import json
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import aauth
import httpx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from opentelemetry import trace
from parties import (
    Agent,
    NeedsPerson,
    Party,
    Refused,
    claims,
    fresh,
    https_client,
    note_token,
    start_tracing,
)

STATE_FILE = Path.home() / ".aauth-lab" / "state.json"
AGENT_NAME = "lab-agent"


# --- what we remember between commands -------------------------------------------


def load_state() -> dict[str, Any]:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text())
    return {"held": {}, "waiting": {}}


def save_state(state: dict[str, Any]) -> None:
    STATE_FILE.parent.mkdir(mode=0o700, exist_ok=True)
    STATE_FILE.touch(mode=0o600)
    STATE_FILE.write_text(json.dumps(state, indent=2) + "\n")


def our_key(state: dict[str, Any]) -> Ed25519PrivateKey:
    if "key" not in state:
        key, _ = aauth.generate_ed25519_keypair()
        state["key"] = key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode()
    key = serialization.load_pem_private_key(state["key"].encode(), password=None)
    assert isinstance(key, Ed25519PrivateKey)
    return key


# --- what we print -----------------------------------------------------------------


def show_response(response: httpx.Response) -> None:
    print(f"{response.request.method} {response.url} -> {response.status_code}")
    for name in ("aauth-requirement", "signature-error", "location"):
        if name in response.headers:
            value = response.headers[name]
            print(f"  {name}: {value[:96]}{'...' if len(value) > 96 else ''}")


def show_token(kind: str, token: str) -> None:
    note_token(kind, token)
    said = claims(token)
    scope = f" scope={said['scope']}" if "scope" in said else ""
    print(f"  {kind} token for {said['aud']}: sub={said['sub']}{scope}")


# --- commands ------------------------------------------------------------------------


def register(state: dict[str, Any]) -> int:
    if fresh(state.get("agent_token")):
        print(f"already enrolled as {claims(state['agent_token'])['sub']}")
        return 0
    if "enrolment" in state:
        method, url, content = "GET", state["enrolment"], None
    else:
        method, url = "POST", f"{Party.PERSON_SERVER}/register"
        content = json.dumps({"agent_name": AGENT_NAME}).encode()
    headers = {} if content is None else {"Content-Type": "application/json"}
    # No token exists yet, so this one request is signed with the bare key.
    headers |= aauth.sign_request(
        method,
        url,
        headers,
        content,
        our_key(state),
        sig_scheme="hwk",
        additional_signature_components=["content-digest"] if content else [],
    )
    with https_client() as http:
        response = http.request(method, url, headers=headers, content=content)
    show_response(response)
    if response.status_code == 202:
        state["enrolment"] = response.headers["location"]
        print(
            f"waiting for a person: approve it at {Party.PERSON_SERVER} then run register again"
        )
        return 0
    state.pop("enrolment", None)
    if response.status_code != 200:
        print(f"the agent provider refused: {response.json()['error']}")
        return 1
    state["agent_token"] = response.json()["agent_token"]
    print(f"enrolled as {claims(state['agent_token'])['sub']}")
    return 0


class NotEnrolled(Exception):
    """This needs the agent token that register gets."""


def agent_token(state: dict[str, Any]) -> str:
    if "agent_token" not in state:
        raise NotEnrolled
    return state["agent_token"]


def whoami(state: dict[str, Any]) -> int:
    print(json.dumps(claims(agent_token(state)), indent=2))
    return 0


def enrolled(state: dict[str, Any]) -> Agent:
    return Agent(
        our_key(state),
        agent_token(state),
        can_reach_person=True,
        on_response=show_response,
        on_token=show_token,
    )


def call(state: dict[str, Any], url: str) -> int:
    agent, resource = enrolled(state), "https://{0.netloc}".format(urlsplit(url))
    held = state["held"].setdefault(resource, {})
    note_token("agent", agent.agent_token)
    try:
        with https_client() as http:
            if resource in state["waiting"]:
                held["auth"] = agent.collect(http, state["waiting"][resource], resource)
                del state["waiting"][resource]
            response = agent.get(http, url, held)
    except NeedsPerson as wait:
        state["waiting"][resource] = wait.poll
        print(f"waiting for a person: open {wait.link} then run call again")
        return 0
    except Refused as no:
        state["waiting"].pop(resource, None)
        print(f"the Person Server refused: {no}")
        return 1
    print(json.dumps(response.json(), indent=2))
    return 0 if response.is_success else 1


def sign(state: dict[str, Any], url: str) -> int:
    """The three headers one signed GET carries, one per line, for `curl -H @file`."""
    agent = enrolled(state)
    for name, value in agent.sign("GET", url, {}, None, agent.agent_token).items():
        print(f"{name}: {value}")
    return 0


def forget(state: dict[str, Any]) -> int:
    state |= {"held": {}, "waiting": {}}
    print("tokens for resources forgotten")
    return 0


def reset() -> int:
    STATE_FILE.unlink(missing_ok=True)
    print("forgotten")
    return 0


def main(argv: list[str]) -> int:
    if argv == ["reset"]:
        return reset()
    state = load_state()
    with trace.get_tracer("agent").start_as_current_span(f"agent {' '.join(argv)}"):
        try:
            match argv:
                case ["register"]:
                    code = register(state)
                case ["forget"]:
                    code = forget(state)
                case ["whoami"]:
                    code = whoami(state)
                case ["call", url]:
                    code = call(state, url)
                case ["sign", url]:
                    code = sign(state, url)
                case _:
                    print(__doc__)
                    code = 2
        except NotEnrolled:
            print("not enrolled; run register first")
            code = 1
    save_state(state)
    return code


if __name__ == "__main__":
    tracing = start_tracing("agent")
    code = main(sys.argv[1:])
    tracing.shutdown()
    sys.exit(code)
