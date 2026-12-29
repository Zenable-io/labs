"""Copyright (c) 2026 Zenable, Inc. A resource that is also an agent.

The relay sits behind the gateway as a protected resource, and calls echo to answer.
It calls as itself: its own key, vouched for at its own address, with nobody's
approval. When its caller came with a person's authority, the relay shows the
Person Server the token it was called with (the upstream token) and asks for tokens
of its own, for the same person. It keeps none of them between calls.
"""

from collections.abc import Mapping
from typing import Any

import aauth
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from parties import (
    Agent,
    Party,
    Refused,
    https_client,
    note_token,
    presented_token,
    start_tracing,
    token_type,
)

KEY, _ = aauth.generate_ed25519_keypair()
PUBLIC_KEY = aauth.public_key_to_jwk(KEY.public_key())
KID = aauth.calculate_jwk_thumbprint(PUBLIC_KEY)

app = FastAPI()


@app.get("/.well-known/aauth-agent.json")
def agent_metadata() -> dict[str, Any]:
    """A resource that calls others is its own agent provider, at its own address."""
    return aauth.generate_agent_metadata(
        Party.RELAY, f"{Party.RELAY}/agent-jwks.json", client_name="Relay"
    )


@app.get("/agent-jwks.json")
def agent_jwks() -> dict[str, Any]:
    return aauth.generate_jwks([PUBLIC_KEY | {"kid": KID}])


def aauth_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """The part of a request the gateway added after checking it."""
    return {k: v for k, v in sorted(headers.items()) if k.startswith("x-aauth-")}


@app.get("/relay")
def relay(request: Request) -> JSONResponse:
    shown = presented_token(request.headers["signature-key"])
    note_token("inbound", shown)
    # An agent token says who called, not for whom, so there is nothing to pass on.
    upstream_token = None if token_type(shown) == "aa-agent+jwt" else shown

    me = Agent(
        KEY,
        aauth.create_agent_token(
            Party.RELAY, "aauth:relay@relay.localhost", PUBLIC_KEY, KEY, KID
        ),
        can_reach_person=False,
        on_token=lambda kind, token: note_token(f"downstream.{kind}", token),
    )
    answer: dict[str, Any] = {"relay_saw": aauth_headers(request.headers)}
    try:
        with https_client() as http:
            response = me.get(http, f"{Party.ECHO}/echo", {}, upstream_token)
        answer["echo_saw"] = aauth_headers(response.json()["headers"])
        return JSONResponse(answer)
    except Refused as no:
        answer["echo_not_reached"] = str(no)
        return JSONResponse(answer, 502)


@app.get("/healthz")
def healthz() -> dict[str, str]:
    return {"status": "ok"}


if __name__ == "__main__":
    start_tracing("relay")
    FastAPIInstrumentor.instrument_app(
        app, excluded_urls="healthz,well-known,jwks", exclude_spans=["receive", "send"]
    )
    uvicorn.run(app, host="127.0.0.1", port=9100, log_level="warning")
