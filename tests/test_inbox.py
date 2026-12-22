"""Deterministic unit matrix for the sequenced reliable FIFO dashboard inbox."""

from __future__ import annotations

import threading
import unittest
from pathlib import Path

from nulz.inbox import (
    Inbox,
    Origin,
    Pull,
    WorkerExited,
    WriterFailed,
    WriterReady,
    WriterSaved,
)
from nulz.model import FrameRecord
from nulz.replay import ReplayLoaded
from nulz.sources import ControlStatus, EcuIdentity, SourceStatus


class SteppingClock:
    def __init__(self, value: float = 10.0) -> None:
        self.value = value

    def monotonic(self) -> float:
        return self.value


class SequencedInboxTest(unittest.TestCase):
    def test_fifo_across_origins_preserves_admission_order_and_monotonic_sequence(self):
        clock = SteppingClock(5.0)
        inbox = Inbox(clock, frame_limit=10)
        source_port = inbox.producer(Origin("source", 1, generation=1))
        mlg_port = inbox.producer(Origin("mlg", 2, generation=1))

        frame_a = FrameRecord(0x6F0, bytes(8), 1.0)
        reply = ControlStatus("sent", "START sent", "start")
        frame_b = FrameRecord(0x6F0, bytes(8), 2.0)
        writer_err = WriterFailed("append", "disk full", retained=Path("partial.tmp"))

        step1 = threading.Event()
        step2 = threading.Event()
        step3 = threading.Event()

        def post_source():
            self.assertEqual(source_port.post(frame_a), "accepted")
            step1.set()
            self.assertTrue(step2.wait(1))
            self.assertEqual(source_port.post(frame_b), "accepted")
            step3.set()

        def post_other():
            self.assertTrue(step1.wait(1))
            self.assertEqual(source_port.post(reply), "accepted")
            step2.set()
            self.assertTrue(step3.wait(1))
            self.assertEqual(mlg_port.post(writer_err), "accepted")

        t1 = threading.Thread(target=post_source)
        t2 = threading.Thread(target=post_other)
        t1.start()
        t2.start()
        t1.join(timeout=2)
        t2.join(timeout=2)

        envelopes = []
        while True:
            pulled = inbox.try_pop()
            if pulled.kind != "item":
                break
            assert pulled.envelope is not None
            envelopes.append(pulled.envelope)

        self.assertEqual(
            [env.event for env in envelopes],
            [frame_a, reply, frame_b, writer_err],
        )
        self.assertEqual([env.sequence for env in envelopes], [1, 2, 3, 4])
        self.assertTrue(all(env.accepted_at == 5.0 for env in envelopes))

    def test_all_reliable_types_survive_full_frame_quota_without_eviction(self):
        clock = SteppingClock(20.0)
        inbox = Inbox(clock, frame_limit=2)
        source = inbox.producer(Origin("source", 1, generation=1))
        writer = inbox.producer(Origin("mlg", 2, generation=1))

        f1 = FrameRecord(0x6F0, b"\x01" * 8)
        f2 = FrameRecord(0x6F0, b"\x02" * 8)
        f3 = FrameRecord(0x6F0, b"\x03" * 8)
        self.assertEqual(source.post(f1), "accepted")
        self.assertEqual(source.post(f2), "accepted")
        self.assertEqual(source.post(f3), "frame_limit")

        reliable_events = [
            (source, SourceStatus("error", "receive failed")),
            (source, ControlStatus("sent", "PAGE sent", "page-commit")),
            (source, EcuIdentity(1, ("CAL01A",))),
            (source, ReplayLoaded(object())),
            (source, WorkerExited(20.0)),
            (writer, WriterReady(Path("out.mlg"))),
            (writer, WriterSaved(Path("out.mlg"), records=5)),
            (writer, WriterFailed("close", "io error", retained=Path("out.tmp"))),
        ]
        for port, event in reliable_events:
            self.assertEqual(port.post(event), "accepted")

        stats = inbox.try_stats(source)
        assert stats is not None
        self.assertEqual(stats.pending_frames, 2)
        self.assertEqual(stats.pending_reliable, len(reliable_events))
        self.assertEqual(stats.frame_limit_drops, 1)
        self.assertEqual(stats.port_frame_limit_drops, 1)

        popped = []
        while True:
            pulled = inbox.try_pop()
            if pulled.kind != "item":
                break
            assert pulled.envelope is not None
            popped.append(pulled.envelope.event)

        self.assertEqual(popped[:2], [f1, f2])
        self.assertEqual(popped[2:], [event for _port, event in reliable_events])

    def test_held_lock_returns_busy_and_none_without_waiting_or_mutating(self):
        clock = SteppingClock(30.0)
        inbox = Inbox(clock, frame_limit=4)
        port = inbox.producer(Origin("source", 1, generation=1))
        frame = FrameRecord(0x6F0, bytes(8))
        port.post(frame)

        inbox._lock.acquire()
        try:
            self.assertEqual(inbox.try_pop(), Pull("busy"))
            self.assertIsNone(inbox.try_stats(port))
        finally:
            inbox._lock.release()

        pulled = inbox.try_pop()
        self.assertEqual(pulled.kind, "item")
        assert pulled.envelope is not None
        self.assertEqual(pulled.envelope.event, frame)

    def test_seal_frames_blocks_only_frames_and_new_generation_progresses(self):
        clock = SteppingClock(40.0)
        inbox = Inbox(clock, frame_limit=2)
        old_port = inbox.producer(Origin("source", 1, generation=1))
        new_port = inbox.producer(Origin("source", 2, generation=2))

        old_frame = FrameRecord(0x6F0, b"\xaa" * 8)
        self.assertEqual(old_port.post(old_frame), "accepted")
        old_port.seal_frames()

        self.assertEqual(old_port.post(FrameRecord(0x6F0, b"\xbb" * 8)), "sealed")
        exited = WorkerExited(40.0)
        self.assertEqual(old_port.post(exited), "accepted")

        new_frame = FrameRecord(0x6F0, b"\xcc" * 8)
        self.assertEqual(new_port.post(new_frame), "accepted")

        stats = inbox.try_stats(old_port)
        assert stats is not None
        self.assertEqual(stats.sealed_frame_drops, 1)
        self.assertEqual(stats.pending_frames, 2)
        self.assertEqual(stats.pending_reliable, 1)

        raw_events = [inbox.try_pop().envelope for _ in range(3)]
        events = [e for e in raw_events if e is not None]
        self.assertEqual(len(events), 3)
        self.assertEqual([e.event for e in events], [old_frame, exited, new_frame])
        self.assertEqual([e.origin.generation for e in events], [1, 1, 2])

    def test_empty_watermark_orders_between_popped_and_later_envelopes(self):
        clock = SteppingClock(100.0)
        inbox = Inbox(clock, frame_limit=4)
        port = inbox.producer(Origin("source", 1, generation=1))

        port.post(FrameRecord(0x6F0, bytes(8)))
        first = inbox.try_pop()
        self.assertEqual(first.kind, "item")
        assert first.envelope is not None
        self.assertEqual(first.envelope.accepted_at, 100.0)

        clock.value = 101.5
        empty = inbox.try_pop()
        self.assertEqual(empty, Pull("empty", None, 101.5))
        assert empty.observed_at is not None
        self.assertGreaterEqual(empty.observed_at, first.envelope.accepted_at)

        clock.value = 102.0
        port.post(SourceStatus("stopped", "done"))
        later = inbox.try_pop()
        assert later.envelope is not None
        self.assertGreaterEqual(later.envelope.accepted_at, empty.observed_at)

    def test_quota_recovery_and_failure_isolation(self):
        clock = SteppingClock(1.0)
        inbox = Inbox(clock, frame_limit=1)
        port = inbox.producer(Origin("source", 1, generation=1))

        f1 = FrameRecord(0x6F0, b"\x01" * 8)
        f2 = FrameRecord(0x6F0, b"\x02" * 8)
        status = SourceStatus("connected", "ok")
        self.assertEqual(port.post(f1), "accepted")
        self.assertEqual(port.post(status), "accepted")
        self.assertEqual(port.post(f2), "frame_limit")

        first = inbox.try_pop()
        assert first.envelope is not None
        self.assertEqual(first.envelope.event, f1)
        # Popping the frame freed the frame quota even though status is still pending.
        self.assertEqual(port.post(f2), "accepted")

        # Simulated handler exception after popping status still leaves f2 intact.
        second = inbox.try_pop()
        assert second.envelope is not None
        self.assertEqual(second.envelope.event, status)
        third = inbox.try_pop()
        assert third.envelope is not None
        self.assertEqual(third.envelope.event, f2)
        self.assertEqual(inbox.try_pop().kind, "empty")

    def test_post_frames_batches_fifo_enforces_limit_and_respects_seal(self):
        clock = SteppingClock(5.0)
        inbox = Inbox(clock, frame_limit=2)
        port = inbox.producer(Origin("source", 1, generation=1))
        frames = [FrameRecord(0x6F0, bytes([i]) * 8) for i in range(4)]

        accepted = port.post_frames(frames)
        self.assertEqual(accepted, 2)
        stats = inbox.try_stats(port)
        assert stats is not None
        self.assertEqual(stats.pending_frames, 2)
        self.assertEqual(stats.frame_limit_drops, 2)
        self.assertEqual(stats.port_frame_limit_drops, 2)

        first = inbox.try_pop()
        second = inbox.try_pop()
        assert first.envelope is not None
        assert second.envelope is not None
        self.assertEqual(first.envelope.event, frames[0])
        self.assertEqual(second.envelope.event, frames[1])
        self.assertEqual(first.envelope.sequence + 1, second.envelope.sequence)

        port.seal_frames()
        self.assertEqual(port.post_frames(frames[:2]), 0)
        stats_after = inbox.try_stats(port)
        assert stats_after is not None
        self.assertEqual(stats_after.sealed_frame_drops, 2)


if __name__ == "__main__":
    unittest.main()
