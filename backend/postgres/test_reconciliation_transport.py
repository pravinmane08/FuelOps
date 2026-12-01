"""Provider-neutral synthetic external alert transport contracts."""
import unittest

from postgres.reconciliation_delivery import SyntheticReconciliationAlertConsumer
from postgres.reconciliation_route import ROUTES
from postgres.reconciliation_transport import (
    ReconciliationAlertTransport, RetryableAlertTransportError,
)
from postgres.request_deadline import RequestDeadline
from stock_api import ApiError

ENTRY = {
    "event": "correction_reconciliation_alert_outbox",
    "outcome": "conflict",
    "count": 2,
    "window_seconds": 60,
    "window_start": "2026-01-01T00:00:00Z",
}
DESTINATIONS = {
    "security_review": "synthetic-security",
    "operations_review": "synthetic-operations",
}


class RouteSink:
    def __init__(self, result=True, error=None):
        self.result = result
        self.error = error
        self.calls = []

    def deliver(self, entry, *, deadline):
        self.calls.append(dict(entry))
        if self.error is not None:
            raise self.error
        return self.result


class Outbox:
    def __init__(self):
        self.acks = []

    def pending(self, *, deadline, limit):
        return [dict(ENTRY)]

    def acknowledge(self, entry, *, deadline):
        self.acks.append(dict(entry))
        return True



class FakeClock:
    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


class ReconciliationAlertTransportTests(unittest.TestCase):
    def test_fixed_route_minimal_payload_and_stable_idempotency(self):
        route = RouteSink(result=False)
        sent = []

        def transport(**kwargs):
            sent.append(kwargs)
            return "accepted" if len(sent) == 1 else "duplicate"

        sink = ReconciliationAlertTransport(
            route, transport, DESTINATIONS, timeout=1.5,
        )
        deadline = RequestDeadline(5, clock=lambda: 1)
        self.assertTrue(sink.deliver(ENTRY, deadline=deadline))
        self.assertFalse(sink.deliver(ENTRY, deadline=deadline))

        self.assertEqual(route.calls, [ENTRY, ENTRY])
        self.assertEqual([item["destination"] for item in sent],
                         ["synthetic-security", "synthetic-security"])
        self.assertEqual(sent[0]["payload"], {
            "event": "fuelops_reconciliation_alert_v1",
            "outcome": "conflict",
            "count": 2,
            "window_seconds": 60,
            "window_start": "2026-01-01T00:00:00Z",
        })
        self.assertEqual(set(sent[0]["payload"]), {
            "event", "outcome", "count", "window_seconds", "window_start",
        })
        self.assertEqual(sent[0]["idempotency_key"], sent[1]["idempotency_key"])
        self.assertRegex(sent[0]["idempotency_key"], r"^fuelops-alert-v1-[0-9a-f]{64}$")
        self.assertEqual(sent[0]["timeout_seconds"], 1.5)
        self.assertNotIn("tenant", repr(sent[0]))
        self.assertNotIn("actor", repr(sent[0]))
        self.assertNotIn("station", repr(sent[0]))
        self.assertEqual(ROUTES["conflict"], "security_review")

    def test_outcome_selects_operations_destination_without_caller_route(self):
        route = RouteSink()
        sent = []
        sink = ReconciliationAlertTransport(
            route, lambda **kwargs: sent.append(kwargs) or "accepted",
            DESTINATIONS,
        )
        entry = {**ENTRY, "outcome": "unavailable"}
        self.assertTrue(sink.deliver(entry, deadline=RequestDeadline(5)))
        self.assertEqual(sent[0]["destination"], "synthetic-operations")
        self.assertNotIn("route", sent[0]["payload"])

    def test_route_must_confirm_before_transport(self):
        sent = []
        sink = ReconciliationAlertTransport(
            RouteSink(result=1), lambda **kwargs: sent.append(kwargs) or "accepted",
            DESTINATIONS,
        )
        with self.assertRaisesRegex(ValueError, "invalid reconciliation route confirmation"):
            sink.deliver(ENTRY, deadline=RequestDeadline(5))
        self.assertEqual(sent, [])

        failed_route = ReconciliationAlertTransport(
            RouteSink(error=RuntimeError("private route detail")),
            lambda **kwargs: sent.append(kwargs) or "accepted",
            DESTINATIONS,
        )
        with self.assertRaisesRegex(RuntimeError, "private route detail"):
            failed_route.deliver(ENTRY, deadline=RequestDeadline(5))
        self.assertEqual(sent, [])

    def test_destination_configuration_is_exact_opaque_and_immutable(self):
        invalid = (
            {},
            {**DESTINATIONS, "extra": "synthetic-extra"},
            {"security_review": "https://example.invalid/hook",
             "operations_review": "synthetic-operations"},
            {"security_review": "same", "operations_review": "same"},
        )
        for destinations in invalid:
            with self.subTest(destinations=destinations), self.assertRaises(ValueError):
                ReconciliationAlertTransport(RouteSink(), lambda **kwargs: "accepted",
                                             destinations)
        mutable = dict(DESTINATIONS)
        sink = ReconciliationAlertTransport(RouteSink(), lambda **kwargs: "accepted",
                                            mutable)
        mutable["security_review"] = "https://changed.invalid"
        sent = []
        sink.transport = lambda **kwargs: sent.append(kwargs) or "accepted"
        sink.deliver(ENTRY, deadline=RequestDeadline(5))
        self.assertEqual(sent[0]["destination"], "synthetic-security")

    def test_transport_failure_is_generic_and_consumer_does_not_acknowledge(self):
        outbox = Outbox()

        calls = []

        def unavailable(**_kwargs):
            calls.append(True)
            raise RuntimeError("secret endpoint and bearer token")

        sink = ReconciliationAlertTransport(RouteSink(), unavailable, DESTINATIONS)
        consumer = SyntheticReconciliationAlertConsumer(outbox, sink)
        with self.assertRaises(ApiError) as raised:
            consumer.run_once(deadline=RequestDeadline(5))
        self.assertEqual(raised.exception.code, "alert_transport_unavailable")
        self.assertNotIn("bearer", str(raised.exception))
        self.assertEqual(calls, [True])
        self.assertEqual(outbox.acks, [])

    def test_unconfirmed_response_does_not_acknowledge(self):
        outbox = Outbox()
        sink = ReconciliationAlertTransport(
            RouteSink(), lambda **kwargs: None, DESTINATIONS,
        )
        with self.assertRaises(ApiError) as raised:
            SyntheticReconciliationAlertConsumer(outbox, sink).run_once(
                deadline=RequestDeadline(5),
            )
        self.assertEqual(raised.exception.code, "alert_transport_unconfirmed")
        self.assertEqual(outbox.acks, [])

    def test_post_send_deadline_keeps_outbox_pending_and_reuses_key(self):
        outbox = Outbox()
        sent = []
        responses = iter(("accepted", "duplicate"))

        def transport(**kwargs):
            sent.append(kwargs)
            return next(responses)

        sink = ReconciliationAlertTransport(RouteSink(), transport, DESTINATIONS)
        ticks = iter((0, 0, 0, 0, 0, 2))
        expired = RequestDeadline(1, clock=ticks.__next__)
        with self.assertRaises(ApiError) as raised:
            SyntheticReconciliationAlertConsumer(outbox, sink).run_once(
                deadline=expired,
            )
        self.assertEqual(raised.exception.code, "request_deadline_exceeded")
        self.assertEqual(outbox.acks, [])

        SyntheticReconciliationAlertConsumer(outbox, sink).run_once(
            deadline=RequestDeadline(5, clock=lambda: 0),
        )
        self.assertEqual(sent[0]["idempotency_key"], sent[1]["idempotency_key"])
        self.assertEqual(outbox.acks, [ENTRY])


    def test_retryable_failures_retry_with_same_key_and_ack_only_after_acceptance(self):
        clock = FakeClock()
        outbox = Outbox()
        route = RouteSink()
        sent = []

        def transport(**kwargs):
            sent.append(kwargs)
            if len(sent) < 3:
                raise RetryableAlertTransportError()
            return "accepted"

        sink = ReconciliationAlertTransport(
            route, transport, DESTINATIONS, timeout=5,
            sleep=clock.sleep,
        )
        result = SyntheticReconciliationAlertConsumer(outbox, sink).run_once(
            deadline=RequestDeadline(5, clock=clock),
        )

        self.assertEqual(len(sent), 3)
        self.assertEqual(clock.sleeps, [0.05, 0.1])
        self.assertEqual(len(route.calls), 1)
        self.assertEqual(len({item["idempotency_key"] for item in sent}), 1)
        self.assertEqual([item["timeout_seconds"] for item in sent],
                         [5.0, 4.95, 4.85])
        self.assertEqual(result, {
            "event": "correction_reconciliation_alert_delivery_batch",
            "observed": 1, "new_confirmations": 1, "new_receipts": 1,
        })
        self.assertEqual(outbox.acks, [ENTRY])

    def test_retry_after_is_honoured_and_duplicate_confirms_lost_ack(self):
        clock = FakeClock()
        sent = []
        responses = iter((
            RetryableAlertTransportError(retry_after_seconds=0.2),
            "duplicate",
        ))

        def transport(**kwargs):
            sent.append(kwargs)
            response = next(responses)
            if isinstance(response, Exception):
                raise response
            return response

        sink = ReconciliationAlertTransport(
            RouteSink(), transport, DESTINATIONS, sleep=clock.sleep,
        )
        self.assertFalse(sink.deliver(
            ENTRY, deadline=RequestDeadline(5, clock=clock),
        ))
        self.assertEqual(clock.sleeps, [0.2])
        self.assertEqual(sent[0]["idempotency_key"], sent[1]["idempotency_key"])

    def test_retry_exhaustion_does_not_acknowledge(self):
        clock = FakeClock()
        outbox = Outbox()
        calls = []

        def unavailable(**_kwargs):
            calls.append(True)
            raise RetryableAlertTransportError()

        sink = ReconciliationAlertTransport(
            RouteSink(), unavailable, DESTINATIONS, sleep=clock.sleep,
        )
        with self.assertRaises(ApiError) as raised:
            SyntheticReconciliationAlertConsumer(outbox, sink).run_once(
                deadline=RequestDeadline(5, clock=clock),
            )
        self.assertEqual(raised.exception.code, "alert_transport_unavailable")
        self.assertEqual(len(calls), 3)
        self.assertEqual(clock.sleeps, [0.05, 0.1])
        self.assertEqual(outbox.acks, [])

    def test_rate_limit_beyond_retry_cap_is_not_retried_early(self):
        clock = FakeClock()
        outbox = Outbox()
        calls = []

        def rate_limited(**_kwargs):
            calls.append(True)
            raise RetryableAlertTransportError(retry_after_seconds=0.75)

        sink = ReconciliationAlertTransport(
            RouteSink(), rate_limited, DESTINATIONS, sleep=clock.sleep,
        )
        with self.assertRaises(ApiError) as raised:
            SyntheticReconciliationAlertConsumer(outbox, sink).run_once(
                deadline=RequestDeadline(5, clock=clock),
            )
        self.assertEqual(raised.exception.code, "alert_transport_unavailable")
        self.assertEqual(len(calls), 1)
        self.assertEqual(clock.sleeps, [])
        self.assertEqual(outbox.acks, [])

    def test_retry_is_suppressed_when_deadline_cannot_fit_backoff(self):
        clock = FakeClock()
        outbox = Outbox()
        calls = []

        def unavailable(**_kwargs):
            calls.append(True)
            raise RetryableAlertTransportError()

        sink = ReconciliationAlertTransport(
            RouteSink(), unavailable, DESTINATIONS, sleep=clock.sleep,
        )
        with self.assertRaises(ApiError) as raised:
            SyntheticReconciliationAlertConsumer(outbox, sink).run_once(
                deadline=RequestDeadline(0.02, clock=clock),
            )
        self.assertEqual(raised.exception.code, "alert_transport_unavailable")
        self.assertEqual(len(calls), 1)
        self.assertEqual(clock.sleeps, [])
        self.assertEqual(outbox.acks, [])

    def test_retry_configuration_and_retry_after_are_bounded(self):
        for kwargs in (
            {"max_attempts": 0}, {"max_attempts": 6},
            {"max_attempts": True}, {"backoff_base_seconds": 0},
            {"max_retry_delay_seconds": 0.01},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                ReconciliationAlertTransport(
                    RouteSink(), lambda **_kwargs: "accepted",
                    DESTINATIONS, **kwargs,
                )
        for value in (-0.1, float("inf"), True, "0.1"):
            with self.subTest(retry_after=value), self.assertRaises(ValueError):
                RetryableAlertTransportError(value)


if __name__ == "__main__":
    unittest.main()
