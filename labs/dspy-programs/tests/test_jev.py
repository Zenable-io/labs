# Copyright (c) 2026 Zenable, Inc.

"""Unit tests for the Jev half of the lab, with no key and no network."""

import json

import dspy
import pytest
from dspylab import jev
from dspylab import program as lab
from dspylab.commits import TRAIN, TYPES

RECORDED = jev.Recordings.model_validate_json(jev.FIXTURE_FILE.read_text())
SUBJECT = TRAIN[0].subject


def recorded_for(subject: str) -> jev.Recording:
    return next(
        item
        for item in RECORDED.recordings
        if item.request["state"]["inputs"]["subject"] == subject
    )


@pytest.fixture
def replay(monkeypatch: pytest.MonkeyPatch) -> dspy.LM:
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    return jev.configure(fixtures=True)


@pytest.mark.unit
def test_jev_runs_the_local_programs_signature_unchanged() -> None:
    assert jev.build().signature.equals(lab.build().signature)


@pytest.mark.unit
def test_a_program_without_weights_leaves_every_type_at_one() -> None:
    assert jev.weights_of(jev.build()) == dict.fromkeys(TYPES, 1.0)


@pytest.mark.unit
def test_weights_land_where_reanchor_writes_them() -> None:
    module = jev.build({"docs": 2.0})
    assert module.fields == {"commit_type": {"weights": {"docs": 2.0}}}
    assert jev.weights_of(module)["docs"] == 2.0


@pytest.mark.unit
def test_a_replay_answers_from_the_recording_without_a_key(replay: dspy.LM) -> None:
    prediction = jev.build()(subject=SUBJECT)
    answers = recorded_for(SUBJECT).answers
    assert prediction.commit_type == answers["commit_type"]["choice"]
    assert jev.probabilities(replay) == answers["commit_type"]["probabilities"]
    assert jev.posted(replay) == recorded_for(SUBJECT).request


@pytest.mark.unit
def test_sent_counts_only_answers_the_cache_did_not_have(replay: dspy.LM) -> None:
    module = jev.build()
    module(subject=SUBJECT)
    module(subject=SUBJECT)
    assert (jev.sent(replay), len(replay.history)) == (1, 2)


@pytest.mark.unit
def test_a_replay_names_the_line_it_has_no_recording_for(replay: dspy.LM) -> None:
    with pytest.raises(jev.FixtureMiss, match="a line nobody recorded"):
        jev.build()(subject="a line nobody recorded")


@pytest.mark.unit
def test_recordings_keep_each_request_once_and_drop_usage(replay: dspy.LM) -> None:
    module = jev.build()
    for subject in (SUBJECT, SUBJECT, TRAIN[1].subject):
        module(subject=subject)
    saved = jev.recordings(replay)
    assert (saved.model, saved.base_url) == (RECORDED.model, RECORDED.base_url)
    assert saved.recordings == [recorded_for(SUBJECT), recorded_for(TRAIN[1].subject)]
    assert "usage" not in json.loads(saved.model_dump_json())["recordings"][0]


@pytest.mark.unit
@pytest.mark.parametrize(
    ("host", "model"),
    [
        ("https://decision.example.test", "typesafe:jev-1.16.0"),
        # OpenRouter answers 400 "Model typesafe/jev-1.16.0 does not exist".
        ("https://openrouter.ai/api", "typesafe:jev-1.16"),
    ],
)
def test_a_live_run_asks_the_host_in_typesafe_base_url_by_its_own_name(
    monkeypatch: pytest.MonkeyPatch, host: str, model: str
) -> None:
    monkeypatch.setenv("TYPESAFE_API_KEY", "placeholder")
    monkeypatch.setenv("TYPESAFE_BASE_URL", host)
    lm = jev.configure(fixtures=False)
    assert (lm.model, lm.engine.base_url) == (model, host)


@pytest.mark.unit
def test_a_live_run_without_a_key_says_how_to_replay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    with pytest.raises(SystemExit, match="--fixtures"):
        jev.configure(fixtures=False)
