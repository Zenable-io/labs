# Copyright (c) 2026 Zenable, Inc.
from __future__ import annotations

from typing import Literal

from fastmcp_events import EventsExtension
from pydantic import BaseModel

from advanced_mcp.cache import caller_context

DEPLOYMENT_FINISHED = "deployment.finished"
Environment = Literal["staging", "production"]


class DeploymentFinished(BaseModel):
    """A deployment finished."""

    tenant: str
    environment: Environment
    release: str

    def for_subscription(
        self, environment: Environment | None = None
    ) -> DeploymentFinished | None:
        # The log holds every tenant's events, so each read checks the caller.
        if self.tenant != caller_context().tenant:
            return None
        return self if environment in (None, self.environment) else None


def deployment_events() -> EventsExtension:
    events = EventsExtension(poll_interval_ms=1_000)
    events.event(DEPLOYMENT_FINISHED)(DeploymentFinished)
    return events
