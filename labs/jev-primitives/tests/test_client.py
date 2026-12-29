"""Copyright (c) 2026 Zenable, Inc. Fixture replay, which is the path these tests and the exercises share."""

from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest
from jevlab.client import FixtureMiss, JevClient
from jevlab.questions import (
    engine_choice_questions,
    engine_noul_questions,
    rank_questions,
    rubric_questions,
)
from jevlab.subjects import ENGINES, REQUIREMENTS

pytestmark = pytest.mark.unit


def test_replay_answers_every_question_the_ranking_asked() -> None:
    client = JevClient(fixtures=True)
    answers = client.ask("rank:patch#1", {}, rank_questions("patch"))
    for requirement in REQUIREMENTS:
        assert 0.0 <= answers[f"governs::{requirement.name}"]["noul"] <= 1.0
        assert 0.0 <= answers[f"breaks::{requirement.name}"]["noul"] <= 1.0


def test_replay_carries_three_separate_passes_of_the_same_request() -> None:
    client = JevClient(fixtures=True)
    questions = rank_questions("patch")
    for index in (1, 2, 3):
        assert client.ask(f"rank:patch#{index}", {}, questions)


def test_replay_refuses_a_question_it_has_no_answer_for() -> None:
    client = JevClient(fixtures=True)
    edited = rank_questions("patch")
    edited["governs::jsonb-not-json"]["instructions"]["question"] = (
        "Is this a database file?"
    )
    with pytest.raises(FixtureMiss):
        client.ask("rank:patch#1", {}, edited)


def test_replay_keeps_the_two_readings_apart() -> None:
    client = JevClient(fixtures=True)
    quality = client.ask("grade:quality#1", {}, rubric_questions("quality"))
    risk = client.ask("grade:risk#1", {}, rubric_questions("risk"))
    assert quality != risk
    with pytest.raises(FixtureMiss):
        client.ask("grade:quality#1", {}, rubric_questions("risk"))


def test_replay_covers_both_engine_question_shapes() -> None:
    client = JevClient(fixtures=True)
    requirement = "money-as-minor-units"
    choices = client.ask("engines:choice#1", {}, engine_choice_questions(requirement))
    nouls = client.ask("engines:noul#1", {}, engine_noul_questions(requirement))
    engine_names = {engine.name for engine in ENGINES}
    assert set(choices) == set(nouls) == engine_names
    assert all(answer["probabilities"] for answer in choices.values())
    assert all(0 <= answer["noul"] <= 1 for answer in nouls.values())


@pytest.mark.parametrize(
    ("host", "configured", "model"),
    [
        ("https://decision.example.test", "", "jev-1.16.0"),
        # OpenRouter answers 400 "Model typesafe/jev-1.16.0 does not exist".
        ("https://openrouter.ai/api", "", "jev-1.16"),
        ("https://openrouter.ai/api", "custom-model", "custom-model"),
    ],
)
def test_a_live_request_names_the_model_the_way_its_host_does(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    host: str,
    configured: str,
    model: str,
) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("TYPESAFE_API_KEY", "placeholder")
    monkeypatch.setenv("TYPESAFE_BASE_URL", host)
    monkeypatch.setenv("TYPESAFE_MODEL", configured)
    url = f"{host}/v1/systemone"
    response = httpx.Response(
        200, request=httpx.Request("POST", url), json={"answers": {}}
    )
    post = Mock(return_value=response)
    monkeypatch.setattr(httpx, "post", post)

    JevClient().ask("scenario", {}, {})

    assert post.call_args.args == (url,)
    assert post.call_args.kwargs["json"]["model"] == model
