"""Copyright (c) 2026 Zenable, Inc. The resource side of AAuth, for the relay and for echo.

The gateway asks /check/<resource><path and query> about every request before a backend sees
it. The answer is either a 200 with the x-aauth-* headers to add, or the 401 the
caller gets, naming the credential it still needs. What each resource needs is in
access/current.toml, read again for every request.
"""

import tomllib
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import aauth
import uvicorn
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from parties import Party, presented_token, public_keys

ACCESS = Path(__file__).parent / "access" / "current.toml"
RESOURCES = {"relay": Party.RELAY, "echo": Party.ECHO}
SIGNATURE_WINDOW = 60

KEY, _ = aauth.generate_ed25519_keypair()
PUBLIC_KEY = aauth.public_key_to_jwk(KEY.public_key())
KID = aauth.calculate_jwk_thumbprint(PUBLIC_KEY)

app = FastAPI()


def access(name: str) -> dict[str, str]:
    return tomllib.loads(ACCESS.read_text())[name]


@app.api_route("/check/{name}/{path:path}", methods=["GET", "POST", "PUT", "DELETE"])
def check(name: str, path: str, request: Request) -> Response:
    resource, wanted = RESOURCES[name], access(name)
    query = f"?{request.url.query}" if request.url.query else ""
    result = aauth.RequestVerifier(
        canonical_authorities=[urlsplit(resource).netloc],
        resource_id=resource,
        jwks_fetcher=public_keys,
        trusted_auth_servers=[Party.PERSON_SERVER],
        # AAuth leaves the query out unless the resource insists on it.
        additional_signature_components=["@query"] if query else [],
        signature_window=SIGNATURE_WINDOW,
    ).verify_request(request.method, f"{resource}/{path}{query}", dict(request.headers))
    if wanted["access"] == "agent-token":
        if result["valid"] and result["agent_id"]:
            return allow(result, level="identified", agent=result["agent_id"])
        return refuse(result, aauth.build_agent_token_requirement())

    if not result["valid"] or not result["user_sub"]:
        return refuse(result, aauth.build_person_token_requirement())
    missing = set(wanted["scope"].split()) - set(result["scopes"])
    if result["token_type"] == "aa-auth+jwt" and not missing:
        return allow(
            result,
            level="authorized",
            person=result["user_sub"],
            scope=" ".join(result["scopes"]),
        )
    # We know the person. Whether they allow this is their Person Server's call,
    # so describe the access and send the agent there.
    resource_token = aauth.create_resource_token(
        resource,
        result["person_server"],
        signing_key_thumbprint(result),
        KEY,
        KID,
        presented_token=presented_token(request.headers["signature-key"]),
        jwks_fetcher=public_keys,
        scope=wanted["scope"],
    )
    return refuse(result, aauth.build_auth_token_requirement(resource_token))


def signing_key_thumbprint(result: dict[str, Any]) -> str:
    return aauth.calculate_jwk_thumbprint(result["claims"]["cnf"]["jwk"])


def allow(
    result: dict[str, Any],
    *,
    level: str,
    agent: str = "none",
    person: str = "none",
    scope: str = "none",
) -> Response:
    # All five every time: a header we leave out is one the caller could have sent.
    return Response(
        headers={
            "x-aauth-level": level,
            "x-aauth-agent": agent,
            "x-aauth-person": person,
            "x-aauth-scope": scope,
            "x-aauth-key": signing_key_thumbprint(result),
        }
    )


def refuse(result: dict[str, Any], requirement: str) -> Response:
    headers = {"AAuth-Requirement": requirement}
    if not result["valid"]:
        headers["Signature-Error"] = aauth.build_signature_error(result["error_code"])
    return JSONResponse(
        {"error": result.get("error_code", "more_needed")}, 401, headers
    )


@app.get("/{name}/.well-known/aauth-resource.json")
def resource_metadata(name: str) -> dict[str, Any]:
    return aauth.generate_resource_metadata(
        RESOURCES[name],
        jwks_uri=f"{RESOURCES[name]}/.well-known/jwks.json",
        client_name=name,
        access_mode=access(name)["access"],
        signature_window=SIGNATURE_WINDOW,
    )


@app.get("/{name}/.well-known/jwks.json")
def jwks(name: str) -> dict[str, Any]:
    return aauth.generate_jwks([PUBLIC_KEY | {"kid": KID}])


@app.get("/healthz")
def healthz() -> dict[str, str]:
    return {"status": "ok"}


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=7070, log_level="warning")
