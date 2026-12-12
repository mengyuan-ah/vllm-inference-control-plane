from __future__ import annotations

import asyncio
import json

import pytest

from gateway.models import ReplicaLifecycle, RequestState
from gateway.prediction import ShadowPredictionConfig


def payload(**extra):
    value = {
        "model": "Qwen/Qwen3-4B-Instruct-2507",
        "prompt": "hello tokens",
        "max_tokens": 2,
        "temperature": 0,
        "stream": True,
        "stream_options": {"include_usage": True},
        "ignore_eos": True,
        "seed": 42,
    }
    value.update(extra)
    return value


@pytest.mark.asyncio
async def test_sse_content_first_content_and_usage_preserved(integration_stack) -> None:
    client, gateway, _, _ = integration_stack
    response = await client.post(
        "/v1/completions", json=payload(), headers={"X-Request-Id": "preserve"}
    )
    body = await response.read()
    assert response.status == 200
    assert b'data: {"id":"fake","choices":[{"text":"hello"' in body
    assert b'"completion_tokens":2' in body
    assert body.endswith(b"data: [DONE]\n\n")
    item = gateway.records["preserve"]
    assert item.state is RequestState.COMPLETED
    assert item.final_usage == {"prompt_tokens": 2, "completion_tokens": 2, "total_tokens": 4}
    assert item.timing.first_content is not None
    assert item.timing.measurements()["gateway_forwarding_delay"] >= 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode",
    [
        "content_line_before_blank",
        "split_data_prefix",
        "split_json",
        "batched_events",
        "split_done",
    ],
)
async def test_sse_parsing_survives_adversarial_chunk_boundaries(
    integration_stack, mode: str
) -> None:
    client, gateway, fake1, fake2 = integration_stack
    response = await client.post(
        "/v1/completions",
        json=payload(test_mode=mode),
        headers={"X-Request-Id": f"fragment-{mode}"},
    )
    body = await response.read()

    record = gateway.records[f"fragment-{mode}"]
    assert response.status == 200
    assert body.endswith(b"data: [DONE]\n\n")
    assert record.state is RequestState.COMPLETED
    assert record.retry_count == 0
    assert record.final_usage == {
        "prompt_tokens": 2,
        "completion_tokens": 2,
        "total_tokens": 4,
    }
    assert fake1.requests == 1
    assert fake2.requests == 0


@pytest.mark.asyncio
async def test_fragmented_content_then_failure_never_retries(integration_stack) -> None:
    client, gateway, fake1, fake2 = integration_stack
    response = await client.post(
        "/v1/completions",
        json=payload(test_mode="fragmented_content_then_fail_replica1"),
        headers={"X-Request-Id": "fragmented-midstream"},
    )
    body = await response.read()

    record = gateway.records["fragmented-midstream"]
    assert b'"text":"hello"' in body
    assert b"backend_stream_failed" in body
    assert record.state is RequestState.FAILED
    assert record.retry_count == 0
    assert fake1.requests == 1
    assert fake2.requests == 0
    assert not any(event["event"] == "failover" for event in record.routing_events)


@pytest.mark.asyncio
async def test_timing_boundaries_exclude_queue(integration_stack) -> None:
    client, gateway, _, _ = integration_stack
    first = asyncio.create_task(
        client.post(
            "/v1/completions",
            json=payload(test_first_delay=0.08),
            headers={"X-Request-Id": "hold1"},
        )
    )
    second = asyncio.create_task(
        client.post(
            "/v1/completions",
            json=payload(test_first_delay=0.08),
            headers={"X-Request-Id": "hold2"},
        )
    )
    await asyncio.sleep(0.01)
    queued = await client.post(
        "/v1/completions", json=payload(), headers={"X-Request-Id": "queued"}
    )
    await queued.read()
    for response in await asyncio.gather(first, second):
        await response.read()
    metrics = gateway.records["queued"].timing.measurements()
    assert metrics["queue_residence"] > 0.03
    assert metrics["gateway_preprocessing"] < metrics["gateway_pre_dispatch"]
    assert metrics["backend_e2e"] < metrics["gateway_pre_dispatch"] + metrics["backend_e2e"]


@pytest.mark.asyncio
async def test_one_prestream_failover_excludes_failed_replica(integration_stack) -> None:
    client, gateway, fake1, fake2 = integration_stack
    response = await client.post(
        "/v1/completions",
        json=payload(test_mode="fail_replica1"),
        headers={"X-Request-Id": "retry"},
    )
    body = await response.read()
    assert response.status == 200
    assert b"[DONE]" in body
    item = gateway.records["retry"]
    assert item.retry_count == 1
    assert item.state is RequestState.COMPLETED
    assert fake1.requests == 1 and fake2.requests == 1
    assert (await gateway.tracker.snapshot())["replica1"]["passive_failures"] == 1


@pytest.mark.asyncio
async def test_failure_after_headers_before_content_fails_over(integration_stack) -> None:
    client, gateway, fake1, fake2 = integration_stack
    response = await client.post(
        "/v1/completions",
        json=payload(test_mode="fail_replica1_after_headers"),
        headers={"X-Request-Id": "after-headers"},
    )
    body = await response.read()
    item = gateway.records["after-headers"]
    assert item.state is RequestState.COMPLETED
    assert item.retry_count == 1
    assert fake1.requests == 1 and fake2.requests == 1
    assert b"[DONE]" in body


@pytest.mark.asyncio
async def test_stale_dispatch_failure_cannot_poison_new_generation(integration_stack) -> None:
    client, gateway, fake1, fake2 = integration_stack

    request_task = asyncio.create_task(
        client.post(
            "/v1/completions",
            json=payload(
                test_mode="delayed_fail_replica1_after_headers",
                test_failure_delay=0.05,
            ),
            headers={"X-Request-Id": "stale-passive-failure"},
        )
    )
    await asyncio.wait_for(fake1.request_started.wait(), 0.2)
    await gateway.tracker.new_generation("replica1")

    response = await request_task
    body = await response.read()
    record = gateway.records["stale-passive-failure"]
    replica = gateway.tracker.replicas["replica1"]

    assert b"[DONE]" in body
    assert record.state is RequestState.COMPLETED
    assert record.retry_count == 1
    assert fake1.requests == 1 and fake2.requests == 1
    assert replica.lifecycle is ReplicaLifecycle.HEALTHY
    assert replica.passive_failures == 0
    assert any(
        event["event"] == "stale_passive_failure_ignored"
        for event in await gateway.tracker.lifecycle_snapshot()
    )


@pytest.mark.asyncio
async def test_no_retry_after_streaming_begins(integration_stack) -> None:
    client, gateway, fake1, fake2 = integration_stack
    response = await client.post(
        "/v1/completions",
        json=payload(test_mode="midstream"),
        headers={"X-Request-Id": "midstream"},
    )
    body = await response.read()
    item = gateway.records["midstream"]
    assert item.state is RequestState.FAILED
    assert item.retry_count == 0
    assert fake1.requests + fake2.requests == 1
    assert b"backend_stream_failed" in body


@pytest.mark.asyncio
async def test_replica_unavailability_returns_503(integration_stack) -> None:
    client, gateway, _, _ = integration_stack
    await gateway.tracker.set_lifecycle("replica1", ReplicaLifecycle.UNHEALTHY)
    await gateway.tracker.set_lifecycle("replica2", ReplicaLifecycle.HALF_OPEN)
    response = await client.post(
        "/v1/completions", json=payload(), headers={"X-Request-Id": "none"}
    )
    assert response.status == 503
    assert (await response.json())["error"]["code"] == "no_healthy_replica"


@pytest.mark.asyncio
async def test_client_cancellation_releases_reservation(integration_stack) -> None:
    client, gateway, _, _ = integration_stack
    response = await client.post(
        "/v1/completions",
        json=payload(test_first_delay=0.5),
        headers={"X-Request-Id": "cancel"},
    )
    await asyncio.sleep(0.03)
    response.close()
    await asyncio.sleep(0.15)
    state = await gateway.reconcile()
    assert gateway.records["cancel"].state is RequestState.CANCELLED
    assert all(item["inflight"] == 0 for item in state["replicas"].values())
    assert all(item["outstanding_work"] == 0 for item in state["replicas"].values())


@pytest.mark.asyncio
async def test_concurrent_requests_leave_no_accounting_leaks(integration_stack) -> None:
    client, gateway, _, _ = integration_stack

    async def one(index: int):
        response = await client.post(
            "/v1/completions",
            json=payload(test_event_delay=0.005),
            headers={"X-Request-Id": f"concurrent-{index}"},
        )
        return response.status, await response.read()

    results = await asyncio.gather(*(one(index) for index in range(6)))
    assert all(status == 200 and b"[DONE]" in body for status, body in results)
    state = await gateway.reconcile()
    assert state["queue"]["queued_requests"] == 0
    assert state["queue"]["queued_work"] == 0.0
    assert all(item["inflight"] == 0 for item in state["replicas"].values())
    assert all(item["outstanding_work"] == 0 for item in state["replicas"].values())


@pytest.mark.asyncio
async def test_shadow_scorer_failure_cannot_fail_dispatch_or_leak_reservation(
    integration_stack,
) -> None:
    client, gateway, _, _ = integration_stack

    class ExplodingPredictor:
        config = ShadowPredictionConfig("exploding")

        def score(self, _reservation):
            raise RuntimeError("scorer defect")

    gateway.shadow_predictor = ExplodingPredictor()
    response = await client.post(
        "/v1/completions", json=payload(), headers={"X-Request-Id": "scorer-failure"}
    )
    body = await response.read()

    assert response.status == 200
    assert b"[DONE]" in body
    record = gateway.records["scorer-failure"]
    assert record.state is RequestState.COMPLETED
    prediction = next(
        item for item in record.routing_events if item["event"] == "shadow_prediction"
    )
    assert prediction["prediction_error"] == "RuntimeError"
    assert all(value is None for value in prediction["predictions"].values())
    prediction_reasons = prediction["prediction_reasons"].values()
    assert all(value == "scorer_error:RuntimeError" for value in prediction_reasons)
    accounting = await gateway.reconcile()
    for item in accounting["replicas"].values():
        assert item["inflight"] == 0
        assert item["outstanding_work"] == 0
        assert item["active_reservations"] == 0


@pytest.mark.asyncio
async def test_parameters_are_forwarded_unchanged(integration_stack) -> None:
    client, gateway, _, _ = integration_stack
    request_body = payload(custom_extension={"value": 7})
    response = await client.post(
        "/v1/completions", json=request_body, headers={"X-Request-Id": "params"}
    )
    await response.read()
    assert gateway.records["params"].body == request_body


@pytest.mark.asyncio
async def test_accounting_endpoint_reports_zero(integration_stack) -> None:
    client, _, _, _ = integration_stack
    response = await client.get("/_stage_a/accounting")
    data = await response.json()
    assert data["queue"]["queued_requests"] == 0
    assert data["queue"]["queued_work"] == 0.0
    assert all(item["inflight"] == 0 for item in data["replicas"].values())
    assert all(item["outstanding_work"] == 0 for item in data["replicas"].values())


@pytest.mark.asyncio
async def test_empty_comment_and_heartbeat_events_do_not_release_prefill(integration_stack) -> None:
    client, gateway, _, _ = integration_stack
    task = asyncio.create_task(
        client.post(
            "/v1/completions",
            json=payload(test_mode="heartbeat_before_content", test_event_delay=0.12),
            headers={"X-Request-Id": "heartbeat"},
        )
    )
    await asyncio.sleep(0.05)
    events = gateway.records["heartbeat"].routing_events
    assert [item["event"] for item in events] == ["reservation", "backend_dispatch"]
    response = await task
    await response.read()
    assert [item["event"] for item in events] == [
        "reservation",
        "backend_dispatch",
        "prefill_release",
        "final_release",
        "final_accounting",
    ]


def test_usage_event_is_valid_json() -> None:
    event = {"usage": {"prompt_tokens": 2, "completion_tokens": 2}}
    assert json.loads(json.dumps(event)) == event


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["early_eos", "missing_usage"])
async def test_early_eos_and_missing_usage_complete_without_marking_replica_unhealthy(
    integration_stack, mode: str
) -> None:
    client, gateway, fake1, fake2 = integration_stack
    response = await client.post(
        "/v1/completions",
        json=payload(max_tokens=8, ignore_eos=False, test_mode=mode),
        headers={"X-Request-Id": f"natural-{mode}"},
    )
    body = await response.read()

    record = gateway.records[f"natural-{mode}"]
    replica = gateway.tracker.replicas["replica1"]
    assert response.status == 200
    assert body.endswith(b"data: [DONE]\n\n")
    assert b"backend_stream_failed" not in body
    assert record.state is RequestState.COMPLETED
    assert record.retry_count == 0
    assert fake1.requests == 1 and fake2.requests == 0
    assert replica.lifecycle is ReplicaLifecycle.HEALTHY
    assert replica.passive_failures == 0


@pytest.mark.asyncio
async def test_strict_output_length_rejects_short_stream_without_passive_replica_failure(
    integration_stack,
) -> None:
    from dataclasses import replace

    client, gateway, _, _ = integration_stack
    gateway.config = replace(gateway.config, strict_output_length=True)
    response = await client.post(
        "/v1/completions",
        json=payload(max_tokens=8, test_mode="early_eos"),
        headers={"X-Request-Id": "strict-eos"},
    )
    body = await response.read()

    record = gateway.records["strict-eos"]
    replica = gateway.tracker.replicas["replica1"]
    assert response.status == 200
    assert b"backend_stream_failed" in body
    assert record.state is RequestState.FAILED
    assert replica.lifecycle is ReplicaLifecycle.HEALTHY
    assert replica.passive_failures == 0


@pytest.mark.asyncio
async def test_telemetry_collections_are_bounded_and_final_accounting_is_compact() -> None:
    from collections import deque

    from aiohttp.test_utils import TestClient, TestServer

    from gateway.app import Gateway, create_app
    from gateway.config import GatewayConfig, ReplicaConfig
    from tests.conftest import FixedCounter
    from tests.fake_backend import FakeBackend

    fake = FakeBackend("replica1")
    server = TestServer(fake.app())
    await server.start_server()
    config = GatewayConfig(
        replicas=(
            ReplicaConfig(
                "replica1",
                str(server.make_url("")).rstrip("/"),
                max_inflight=2,
                degraded_max_inflight=1,
                degraded_max_work=20_000,
            ),
        ),
        slowdown_enabled=True,
        max_telemetry_entries=3,
    )
    gateway = Gateway(config, token_counter=FixedCounter())
    assert isinstance(gateway.lifecycle.events, deque)
    assert isinstance(gateway.slowdown.events, deque)
    assert gateway.records.maxlen == 3
    assert gateway.lifecycle.events.maxlen == 3
    assert gateway.slowdown.events.maxlen == 3

    for idx in range(5):
        gateway.lifecycle._event("active_health_probe", "replica1", seq=idx)
    assert len(gateway.lifecycle.events) == 3
    assert [event["seq"] for event in gateway.lifecycle.events] == [2, 3, 4]

    client = TestClient(TestServer(create_app(gateway)))
    await client.start_server()
    try:
        for idx in range(5):
            response = await client.post(
                "/v1/completions",
                json=payload(),
                headers={"X-Request-Id": f"bounded-{idx}"},
            )
            await response.read()
        assert list(gateway.records.keys()) == ["bounded-2", "bounded-3", "bounded-4"]
        assert len(gateway.slowdown.events) == 3
        final_accounting = next(
            item
            for item in gateway.records["bounded-4"].routing_events
            if item["event"] == "final_accounting"
        )
        assert "lifecycle_manager" not in final_accounting["state"]
        assert "lifecycle_events" not in final_accounting["state"]
        reconciled = await gateway.reconcile()
        assert reconciled["lifecycle_manager"]["event_count"] == 3
        assert "events" not in reconciled["lifecycle_manager"]
    finally:
        await client.close()
        await server.close()
