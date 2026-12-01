"""Tests for the Drp model (qaActor/models/drp.py).

This is the MHS callback that turns a `reduceExposureStatus` key from drpActor
into a visit on the QA queue. The keyvar payloads are built from the real
`opscore.protocols.types`, so the value objects behave exactly as they do live.
"""

import logging
import types as pytypes

import opscore.protocols.types as types
import pytest

from qaActor.Controllers.qa import MarkFailed
from qaActor.models.drp import Drp

from .conftest import FakeKey


def intValue(n):
    """Build an opscore Int, the way a real keyvar carries one."""
    return types.Int()(str(n))


def strValue(s):
    """Build an opscore String, the way a real keyvar carries one."""
    return types.String()(s)


def reduceExposureStatus(visit, returnCode=0, statusStr="OK", timing=1.5):
    """Build the full four-field payload drpActor publishes."""
    return FakeKey(
        valueList=[intValue(visit), intValue(returnCode), strValue(statusStr), types.Float()(str(timing))]
    )


def attachController(actor, processingQueue):
    """Register a stand-in QA controller, which is where the model finds the queue."""
    actor.controllers["qa"] = pytypes.SimpleNamespace(processing_queue=processingQueue)
    return actor.controllers["qa"]


@pytest.fixture
def drp(actor, processingQueue, logger):
    attachController(actor, processingQueue)
    return Drp(actor=actor, logger=logger)


class TestConstruction:
    def test_takes_its_collaborators_by_keyword(self, actor, processingQueue, logger):
        attachController(actor, processingQueue)
        model = Drp(actor=actor, logger=logger)
        assert model.actor is actor
        assert model.logger is logger

    def test_rejects_positional_arguments(self, actor, logger):
        with pytest.raises(TypeError):
            Drp(actor, logger)


class TestQueueResolution:
    """The queue is looked up per access, not captured at construction.

    `connectionMade` runs again on every hub reconnect and `attachController`
    builds a fresh controller with a fresh queue each time, so a captured queue
    would be orphaned and every visit put on it silently dropped.
    """

    def test_resolves_the_queue_from_the_attached_controller(self, actor, processingQueue, logger):
        attachController(actor, processingQueue)
        assert Drp(actor=actor, logger=logger).queue is processingQueue

    def test_follows_the_controller_when_it_is_replaced(self, actor, processingQueue, logger):
        attachController(actor, processingQueue)
        model = Drp(actor=actor, logger=logger)

        # What a reconnect does: a new controller, and with it a new queue.
        import queue as queueModule

        replacement = queueModule.Queue()
        attachController(actor, replacement)

        model.check_reduced_exposure_status(FakeKey(valueList=[intValue(12345)]))

        assert replacement.get_nowait() == 12345
        assert processingQueue.empty(), "the orphaned queue must not be fed"

    def test_a_missing_controller_warns_instead_of_raising(self, actor, logger, caplog):
        model = Drp(actor=actor, logger=logger)

        # opscore swallows exceptions raised out of keyvar callbacks, so raising
        # here would drop the visit with nothing but a traceback in the log.
        with caplog.at_level(logging.INFO):
            model.check_reduced_exposure_status(FakeKey(valueList=[intValue(12345)]))

        assert "QA controller is not attached, dropping 12345" in caplog.text
        assert [r for r in caplog.records if r.levelno == logging.WARNING]


class TestReceiveStatusKeys:
    def test_enqueues_the_visit_from_a_good_key(self, drp, processingQueue):
        drp.check_reduced_exposure_status(FakeKey(valueList=[intValue(12345)]))
        assert processingQueue.get_nowait() == 12345

    def test_the_enqueued_visit_is_a_plain_int(self, drp, processingQueue):
        drp.check_reduced_exposure_status(FakeKey(valueList=[intValue(12345)]))
        visitId = processingQueue.get_nowait()
        assert type(visitId) is int

    def test_only_the_first_value_is_used_as_the_visit(self, drp, processingQueue):
        # The trailing fields are returnCode/statusStr/timing, not further
        # visits: one key describes exactly one visit.
        drp.check_reduced_exposure_status(reduceExposureStatus(111))
        assert processingQueue.get_nowait() == 111
        assert processingQueue.empty()

    def test_trailing_none_values_are_tolerated(self, drp, processingQueue):
        drp.check_reduced_exposure_status(FakeKey(valueList=[intValue(777), None]))
        assert processingQueue.get_nowait() == 777

    @pytest.mark.parametrize(
        ("kwargs", "reason"),
        [
            ({"isCurrent": False}, "a stale key"),
            ({"isGenuine": False}, "a non-genuine key"),
            ({"isCurrent": False, "isGenuine": False}, "a stale non-genuine key"),
        ],
    )
    def test_ignores_keys_that_do_not_qualify(self, drp, processingQueue, kwargs, reason):
        drp.check_reduced_exposure_status(FakeKey(valueList=[intValue(12345)], **kwargs))
        assert processingQueue.empty(), f"{reason} must not be enqueued"

    def test_an_empty_value_list_warns_and_enqueues_nothing(self, drp, processingQueue, caplog):
        with caplog.at_level(logging.INFO):
            drp.check_reduced_exposure_status(FakeKey(valueList=[]))

        assert processingQueue.empty()
        assert "empty valueList, ignoring" in caplog.text
        assert [r for r in caplog.records if r.levelno == logging.WARNING]

    def test_logs_the_incoming_key_before_filtering(self, drp, caplog):
        with caplog.at_level(logging.INFO):
            drp.check_reduced_exposure_status(FakeKey(name="someOtherKey", valueList=[intValue(1)]))

        assert "check_reduced_exposure_status: drp,someOtherKey" in caplog.text

    def test_logs_what_it_enqueued(self, drp, caplog):
        with caplog.at_level(logging.INFO):
            drp.check_reduced_exposure_status(FakeKey(valueList=[intValue(12345)]))

        assert "Adding 12345 to QA processing queue" in caplog.text

    def test_successive_keys_queue_up_in_order(self, drp, processingQueue):
        for visitId in (1, 2, 3):
            drp.check_reduced_exposure_status(FakeKey(valueList=[intValue(visitId)]))

        assert [processingQueue.get_nowait() for _ in range(3)] == [1, 2, 3]


class TestReductionReturnCode:
    """A non-zero returnCode means the reduction failed: the visit is queued to be marked, then processed.

    drpActor sends the code of the whole reduction for every visit of its group, so a failed visit can
    still hold products worth judging. It must reach the queue as a `MarkFailed`, never as a bare visit
    id (no marker) and never dropped (no QA).
    """

    def test_a_successful_reduction_is_enqueued(self, drp, processingQueue):
        drp.check_reduced_exposure_status(reduceExposureStatus(12345, returnCode=0))
        assert processingQueue.get_nowait() == 12345

    def test_a_failed_reduction_is_queued_as_a_mark_failed(self, drp, processingQueue):
        drp.check_reduced_exposure_status(reduceExposureStatus(12345, returnCode=1, statusStr="FAILED"))
        item = processingQueue.get_nowait()
        # One item carries both steps: the controller marks the visit REDUCE FAILED, then runs its QA.
        assert isinstance(item, MarkFailed)
        assert item.visit == 12345 and item.return_code == 1 and item.status == "FAILED"
        # Negative control: not a bare visit id (which would run QA without the marker), and the visit
        # is not queued a second time.
        assert item != 12345 and processingQueue.empty()

    def test_a_failed_reduction_is_reported_with_its_status(self, drp, caplog):
        with caplog.at_level(logging.INFO):
            drp.check_reduced_exposure_status(
                reduceExposureStatus(12345, returnCode=2, statusStr="butler exploded")
            )

        assert "reduceExposure failed for 12345 (returnCode 2: butler exploded)" in caplog.text
        assert "skipping QA" not in caplog.text
        assert [r for r in caplog.records if r.levelno == logging.WARNING]

    @pytest.mark.parametrize("returnCode", [1, 2, -1, 255])
    def test_every_non_zero_code_is_queued_as_a_mark_failed(self, drp, processingQueue, returnCode):
        drp.check_reduced_exposure_status(reduceExposureStatus(1, returnCode=returnCode))
        item = processingQueue.get_nowait()
        assert isinstance(item, MarkFailed) and item.return_code == returnCode
        assert processingQueue.empty()

    def test_a_payload_with_no_return_code_is_still_enqueued(self, drp, processingQueue):
        # The short payload older drpActor builds send. Refusing it would drop
        # work that is almost certainly fine.
        drp.check_reduced_exposure_status(FakeKey(valueList=[intValue(12345)]))
        assert processingQueue.get_nowait() == 12345

    def test_a_null_return_code_is_treated_as_success(self, drp, processingQueue):
        drp.check_reduced_exposure_status(FakeKey(valueList=[intValue(12345), None]))
        assert processingQueue.get_nowait() == 12345

    def test_a_failed_reduction_with_no_controller_reports_and_does_not_raise(self, actor, logger, caplog):
        # No controller attached at all: the reduction failure is still reported, and the attempt to
        # queue it warns about the missing controller rather than raising.
        model = Drp(actor=actor, logger=logger)

        with caplog.at_level(logging.INFO):
            model.check_reduced_exposure_status(reduceExposureStatus(12345, returnCode=1))

        assert "reduceExposure failed for 12345" in caplog.text
        assert "dropping 12345 (not marked REDUCE FAILED)" in caplog.text


class TestPayloadFragility:
    """Payload shapes the callback does not currently survive.

    These pin real behaviour rather than endorse it — see the notes in the
    review that accompanied this suite.
    """

    def test_a_leading_none_value_raises(self, drp):
        # int(None) — a null first value from drpActor would propagate out of
        # the callback rather than being reported as a warning.
        with pytest.raises(TypeError):
            drp.check_reduced_exposure_status(FakeKey(valueList=[None]))

    def test_an_untyped_value_raises_in_the_debug_log(self, drp):
        # The log line calls x.__class__.baseType(x); a plain int has no
        # baseType, so anything that is not an opscore type blows up on logging
        # alone, before any of the filtering runs.
        with pytest.raises(AttributeError):
            drp.check_reduced_exposure_status(FakeKey(valueList=[12345]))
