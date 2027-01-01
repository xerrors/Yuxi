from datetime import datetime, timedelta

from yuxi.modules.agents.models.runs import AgentRun, build_agent_run_timing
from yuxi.modules.agents.services.public_items import serialize_public_run


def test_agent_run_timing_derives_stage_latencies_from_authoritative_timestamps():
    created_at = datetime(2026, 9, 4, 8, 0, 0)
    run = AgentRun(
        created_at=created_at,
        started_at=created_at + timedelta(milliseconds=200),
        prepared_at=created_at + timedelta(milliseconds=1000),
        first_output_at=created_at + timedelta(milliseconds=7500),
        finished_at=created_at + timedelta(milliseconds=43670),
        first_model_request_at=created_at + timedelta(milliseconds=1500),
    )

    payload = serialize_public_run(run, [])
    timing = payload["timing"]
    assert timing == {
        "created_at": "2026-09-04T08:00:00Z",
        "started_at": "2026-09-04T08:00:00.200000Z",
        "prepared_at": "2026-09-04T08:00:01Z",
        "first_model_request_at": "2026-09-04T08:00:01.500000Z",
        "first_output_at": "2026-09-04T08:00:07.500000Z",
        "finished_at": "2026-09-04T08:00:43.670000Z",
        "dispatch_latency_ms": 200,
        "preparation_latency_ms": 800,
        "first_model_request_latency_ms": 1500,
        "model_first_output_latency_ms": 6500,
        "first_output_latency_ms": 7500,
        "total_latency_ms": 43670,
    }
    for key in ("created_at", "started_at", "prepared_at", "first_model_request_at", "first_output_at", "finished_at"):
        assert payload[key] == timing[key]


def test_agent_run_timing_keeps_missing_and_invalid_intervals_unknown():
    created_at = datetime(2026, 9, 4, 8, 0, 1)
    run = AgentRun(
        created_at=created_at,
        started_at=created_at - timedelta(seconds=1),
        prepared_at=None,
        first_output_at=created_at + timedelta(seconds=1),
        finished_at=None,
    )

    timing = build_agent_run_timing(run)
    assert timing["dispatch_latency_ms"] is None
    assert timing["preparation_latency_ms"] is None
    assert timing["model_first_output_latency_ms"] is None
    assert timing["first_output_latency_ms"] == 1000
    assert timing["first_model_request_latency_ms"] is None
    assert timing["total_latency_ms"] is None
