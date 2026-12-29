# Copyright (c) 2026 Zenable, Inc.

"""Log records leave with the facts and the time a backend files them by."""

import time

import pytest
import telemetry
from events import Event, Kind
from opentelemetry.sdk.logs.export import InMemoryLogRecordExporter


@pytest.mark.unit
def test_a_record_is_stamped_with_the_time_it_was_emitted() -> None:
    exporter = InMemoryLogRecordExporter()
    emitter = telemetry.Emitter(telemetry.provider(exporter))
    before = time.time_ns()

    emitter.emit(
        Event(
            kind=Kind.OPEN,
            pid=42,
            ppid=7,
            uid=1000,
            comm="cat",
            detail="decoys/.aws/credentials",
        )
    )
    emitter.shutdown()

    (sent,) = exporter.get_finished_logs()
    assert before <= sent.log_record.timestamp <= time.time_ns()
    assert sent.log_record.attributes["file.path"] == "decoys/.aws/credentials"
