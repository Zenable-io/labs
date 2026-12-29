# Copyright (c) 2026 Zenable, Inc.

"""The same program on Jev, a model that answers in probabilities.

Nothing in `program.py` changes. DSPy sees a `typesafe:` model, sends the
signature to System One as a Choice over the `Literal`'s eight types, and reads
the probability Jev gives each one back as the answer.

Every answer lands in DSPy's cache, so running a program again over lines it
has already seen sends nothing. That is what makes calibrating free: a label
weight changes how DSPy reads the probabilities it already has, not what it
asks.

Two code paths, on purpose, and they differ only in where an answer comes from
when the cache has none. Live, DSPy's own TypeSafe client posts the request to
System One. `--fixtures` answers from a real run's recording instead, so every
exercise here works without a key. A request is looked up by the exact body
DSPy would post, so edit the signature or ask about a new line and the replay
stops instead of answering a question you used to be asking.
"""

import json
import os
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar
from urllib.parse import urlsplit

import dspy
from dspy.lm15 import DataPart, Message, Request, Response, TypeSafeLM, Usage
from dspy.utils.exceptions import LMConfigurationError
from pydantic import BaseModel, ConfigDict

from dspylab import program as lab
from dspylab.commits import TYPES

FIXTURE_FILE = Path(__file__).resolve().parent / "fixtures" / "recorded.json"
DEFAULT_MODEL = "jev-1.16.0"


class Recording(BaseModel):
    """One body DSPy posted to System One and the answers Jev gave it."""

    model_config = ConfigDict(frozen=True)

    request: dict[str, Any]
    answers: dict[str, Any]


class Recordings(BaseModel):
    """A real run's answers, and the model and host they came from."""

    model_config = ConfigDict(frozen=True)

    model: str
    base_url: str
    recordings: list[Recording]


# DSPy passes its own LM errors through unwrapped, so the CLI can catch this one.
class FixtureMiss(LMConfigurationError):
    """No recording matches this request."""


def _key(body: dict[str, Any]) -> str:
    return json.dumps(body, sort_keys=True)


@dataclass
class Jev(TypeSafeLM):
    """DSPy's TypeSafe client, counting the questions that reach System One."""

    # DSPy sends a decision request, not a chat prompt, to an engine that says so.
    supports_decision_requests: ClassVar[bool] = True
    sent: int = field(default=0, init=False)
    _lock: threading.Lock = field(
        default_factory=threading.Lock, init=False, repr=False
    )

    def body(self, request: Request) -> dict[str, Any]:
        """The JSON this request posts to /v1/systemone."""
        return json.loads(self.build_request(request, stream=False).body)

    def complete(self, request: Request) -> Response:
        response = self._answer(request)
        with self._lock:
            self.sent += 1
        return response

    def _answer(self, request: Request) -> Response:
        return super().complete(request)


@dataclass
class Replay(Jev):
    """Jev answering only from a recording, and saying so when it can't."""

    recorded: dict[str, dict[str, Any]] = field(default_factory=dict)

    def _answer(self, request: Request) -> Response:
        sent = self.body(request)
        answers = self.recorded.get(_key(sent))
        if answers is None:
            subject = sent["state"].get("inputs", {}).get("subject", "")
            raise FixtureMiss(
                f"no recording for {subject!r} as this program asks it. "
                "Put a key in ~/.env and drop --fixtures to ask Jev."
            )
        part = DataPart(
            value={name: answer["choice"] for name, answer in answers.items()},
            probabilities={
                name: answer["probabilities"] for name, answer in answers.items()
            },
            method="provider_classification",
        )
        return Response(
            id=None,
            model=sent["model"],
            message=Message(role="assistant", parts=(part,)),
            finish_reason="stop",
            usage=Usage(),
            provider_data={"typesafe": {"answers": json.loads(json.dumps(answers))}},
        )


def default_model(base_url: str) -> str:
    """The pinned Jev, under the name `base_url` knows it by.

    OpenRouter lists a Jev release without the patch number TypeSafe's ids carry.
    """
    if urlsplit(base_url).hostname == "openrouter.ai":
        return DEFAULT_MODEL.rpartition(".")[0]
    return DEFAULT_MODEL


def configure(fixtures: bool = False) -> dspy.LM:
    """Point DSPy at Jev, or at the answers a real run recorded."""
    if fixtures:
        saved = Recordings.model_validate_json(FIXTURE_FILE.read_text())
        # Memory only, so a replay never mixes recorded answers into the disk
        # cache a live run reads.
        dspy.configure_cache(enable_disk_cache=False)
        model = saved.model
        engine: Jev = Replay(
            api_key="unused",
            base_url=saved.base_url,
            recorded={_key(item.request): item.answers for item in saved.recordings},
        )
    else:
        api_key = os.environ.get("TYPESAFE_API_KEY")
        if not api_key:
            raise SystemExit(
                "TYPESAFE_API_KEY is not set. Put it in ~/.env, "
                "or add --fixtures to replay a real run's answers."
            )
        base_url = os.environ.get("TYPESAFE_BASE_URL") or TypeSafeLM.base_url
        model = default_model(base_url)
        engine = Jev(api_key=api_key, base_url=base_url)
    lm = dspy.LM(f"typesafe:{model}", engine=engine)
    dspy.configure(lm=lm)
    return lm


def build(weights: dict[str, float] | None = None) -> dspy.Predict:
    """`program.py`'s module; `weights` scale each type's probability before the pick."""
    module = lab.build()
    if weights:
        module.fields = {"commit_type": {"weights": dict(weights)}}
    return module


def weights_of(module: dspy.Predict) -> dict[str, float]:
    """The label weights a program carries, 1.0 for every type it leaves alone."""
    configured = module.fields.get("commit_type", {}).get("weights", {})
    return {
        commit_type: float(configured.get(commit_type, 1.0)) for commit_type in TYPES
    }


def _answers(entry: dict[str, Any]) -> dict[str, Any]:
    return entry["response"].provider_data["typesafe"]["answers"]


def probabilities(lm: dspy.LM) -> dict[str, float]:
    """What Jev gave each type in the last answer, whether live or cached."""
    return dict(_answers(lm.history[-1])["commit_type"]["probabilities"])


def posted(lm: dspy.LM) -> dict[str, Any]:
    """The body the last call posted to System One, or would have on a cache miss."""
    return lm.engine.body(lm.history[-1]["request"])


def sent(lm: dspy.LM) -> int:
    """How many answers came from Jev rather than the cache, this process."""
    return lm.engine.sent


def recordings(lm: dspy.LM) -> Recordings:
    """Every distinct request this process sent or read, with its answers.

    Usage is left out: the recording mirrors publicly, and what an answer cost
    is the vendor's number to publish, not ours.
    """
    seen: dict[str, Recording] = {}
    for entry in lm.history:
        body = lm.engine.body(entry["request"])
        seen.setdefault(_key(body), Recording(request=body, answers=_answers(entry)))
    return Recordings(
        model=lm.model.removeprefix("typesafe:"),
        base_url=lm.engine.base_url,
        recordings=list(seen.values()),
    )
