"""Deterministic unit matrix for the sequenced reliable FIFO dashboard inbox."""

from __future__ import annotations

import threading
import unittest
from pathlib import Path

from nulz.inbox import (
    Inbox,
    Origin,
    Pull,
    PullBatch,
    WorkerExited,
    WriterFailed,
    WriterReady,
    WriterSaved,
)
from nulz.model import FrameRecord, SnapshotRecord
from nulz.protocols.base import ProtocolSample
from nulz.replay import ReplayLoaded
from nulz.sources import ControlStatus, EcuIdentity, SourceStatus
from nulz.transport.external_sensors import ExternalSensorSample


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

    def test_try_pop_batch_batches_only_frame_prefixes_and_preserves_reliable_boundaries(self):
        clock = SteppingClock(50.0)
        inbox = Inbox(clock, frame_limit=16)
        self.assertEqual(inbox.frame_limit, 16)
        source = inbox.producer(Origin("source", 1, generation=1))
        ext = inbox.producer(Origin("external", 2, generation=1))
        proto = inbox.producer(Origin("protocol", 3, generation=1))

        f1 = FrameRecord(0x6F0, b"\x01" * 8)
        f2 = FrameRecord(0x6F0, b"\x02" * 8)
        f3 = FrameRecord(0x6F0, b"\x03" * 8)
        status = SourceStatus("connected", "ok")
        f4 = FrameRecord(0x6F0, b"\x04" * 8)
        ext_sample = ExternalSensorSample(source_id="wb", timestamp=1.0, values={"wb_afr": 14.7})
        proto_sample = ProtocolSample(protocol_id="obd2", timestamp=1.1, values={"obd:rpm": 900.0})
        snap = SnapshotRecord(timestamp=1.2, values={"engine_rpm": 1200.0})
        exited = WorkerExited(50.5)

        for p, ev in (
            (source, f1),
            (source, f2),
            (source, f3),
            (source, status),
            (source, f4),
            (ext, ext_sample),
            (proto, proto_sample),
            (source, snap),
            (source, exited),
        ):
            self.assertEqual(p.post(ev), "accepted")

        with self.assertRaises(ValueError):
            inbox.try_pop_batch(0)

        # Leading homogeneous FrameRecord prefix stops before SourceStatus and respects max_items.
        b1 = inbox.try_pop_batch(2)
        self.assertEqual(b1.kind, "item")
        self.assertEqual([e.event for e in b1.envelopes], [f1, f2])
        s1 = inbox.try_stats()
        assert s1 is not None
        self.assertEqual(s1.pending_frames, 4)  # f3, f4, ext_sample, proto_sample
        self.assertEqual(s1.pending_reliable, 3)  # status, snap, exited

        # Remaining FrameRecord prefix stops strictly before SourceStatus.
        b2 = inbox.try_pop_batch(10)
        self.assertEqual([e.event for e in b2.envelopes], [f3])

        # Reliable event is popped strictly alone.
        b3 = inbox.try_pop_batch(10)
        self.assertEqual([e.event for e in b3.envelopes], [status])
        s3 = inbox.try_stats()
        assert s3 is not None
        self.assertEqual(s3.pending_reliable, 2)

        # FrameRecord prefix before ExternalSensorSample stops before ext_sample.
        b4 = inbox.try_pop_batch(10)
        self.assertEqual([e.event for e in b4.envelopes], [f4])

        # ExternalSensorSample, ProtocolSample, SnapshotRecord, WorkerExited each pop singly.
        for expected in (ext_sample, proto_sample, snap, exited):
            pulled = inbox.try_pop_batch(10)
            self.assertEqual(pulled.kind, "item")
            self.assertEqual([e.event for e in pulled.envelopes], [expected])

        clock.value = 51.0
        empty = inbox.try_pop_batch(10)
        self.assertEqual(empty, PullBatch("empty", (), 51.0))
        final_stats = inbox.try_stats()
        assert final_stats is not None
        self.assertEqual((final_stats.pending_frames, final_stats.pending_reliable), (0, 0))

    def test_try_pop_batch_busy_and_requeue_front_restores_order_and_counters(self):
        clock = SteppingClock(60.0)
        inbox = Inbox(clock, frame_limit=8)
        source = inbox.producer(Origin("source", 1, generation=1))
        frames = [FrameRecord(0x6F0, bytes([i]) * 8) for i in range(4)]
        self.assertEqual(source.post_frames(frames), 4)
        status = SourceStatus("stopped", "done")
        self.assertEqual(source.post(status), "accepted")

        inbox._lock.acquire()
        try:
            self.assertEqual(inbox.try_pop_batch(4), PullBatch("busy"))
        finally:
            inbox._lock.release()

        pulled = inbox.try_pop_batch(4)
        self.assertEqual(len(pulled.envelopes), 4)
        # Requeue the unconsumed tail [frames[1], frames[2], frames[3]] while a later frame arrives.
        later = FrameRecord(0x6F0, b"\xff" * 8)
        self.assertEqual(source.post(later), "accepted")
        inbox.requeue_front(pulled.envelopes[1:])

        stats = inbox.try_stats()
        assert stats is not None
        self.assertEqual(stats.pending_frames, 4)
        self.assertEqual(stats.pending_reliable, 1)

        # Popping everything back yields exact original FIFO order before status and later frame.
        drained: list[object] = []
        seqs: list[int] = []
        while True:
            batch = inbox.try_pop_batch(8)
            if batch.kind != "item":
                break
            drained.extend(e.event for e in batch.envelopes)
            seqs.extend(e.sequence for e in batch.envelopes)
        self.assertEqual(drained, [frames[1], frames[2], frames[3], status, later])
        self.assertEqual(seqs, sorted(seqs))

    def test_requeue_front_is_nonblocking_under_held_lock_and_counts_against_frame_limit(self):
        clock = SteppingClock(70.0)
        inbox = Inbox(clock, frame_limit=3)
        source = inbox.producer(Origin("source", 1, generation=1))
        frames = [FrameRecord(0x6F0, bytes([i]) * 8) for i in range(3)]
        status = SourceStatus("connected", "ok")
        self.assertEqual(source.post_frames(frames), 3)
        self.assertEqual(source.post(status), "accepted")

        popped_frames = inbox.try_pop_batch(3)
        self.assertEqual(len(popped_frames.envelopes), 3)
        popped_status = inbox.try_pop_batch(1)
        self.assertEqual([e.event for e in popped_status.envelopes], [status])

        # Requeue while producer holds _lock: consumer must never block or deadlock.
        inbox._lock.acquire()
        try:
            inbox.requeue_front(popped_status.envelopes)
            # Place [frames[1], frames[2]] ahead of status.
            inbox.requeue_front(popped_frames.envelopes[1:])

            # Consumer drains _consumer_front lock-free with exact FIFO and batch boundaries.
            front_frames = inbox.try_pop_batch(1)
            self.assertEqual([e.event for e in front_frames.envelopes], [frames[1]])
            one = inbox.try_pop()
            self.assertEqual(one.kind, "item")
            assert one.envelope is not None
            self.assertEqual(one.envelope.event, frames[2])

            # Requeue frames[1], frames[2] back ahead of status while _lock is still held.
            inbox.requeue_front((front_frames.envelopes[0], one.envelope))
            # Drain [frames[1], frames[2]] as one FrameRecord batch (stopping before status).
            batch_f = inbox.try_pop_batch(10)
            self.assertEqual([e.event for e in batch_f.envelopes], [frames[1], frames[2]])
            batch_s = inbox.try_pop_batch(10)
            self.assertEqual([e.event for e in batch_s.envelopes], [status])

            # Once _consumer_front is empty and _lock is held, consumer reports busy lock-free.
            self.assertEqual(inbox.try_pop(), Pull("busy"))
            self.assertEqual(inbox.try_pop_batch(4), PullBatch("busy"))

            # Leave [frames[1], frames[2], status] in _consumer_front to verify limit + stats.
            inbox.requeue_front((batch_f.envelopes[0], batch_f.envelopes[1], batch_s.envelopes[0]))
        finally:
            inbox._lock.release()

        # try_stats includes _consumer_front_frames (2) and _consumer_front_reliable (1).
        stats = inbox.try_stats(source)
        assert stats is not None
        self.assertEqual((stats.pending_frames, stats.pending_reliable), (2, 1))

        # Producers see _pending_frames + _consumer_front_frames against frame_limit=3.
        f3 = FrameRecord(0x6F0, b"\xaa" * 8)
        f4 = FrameRecord(0x6F0, b"\xbb" * 8)
        self.assertEqual(source.post(f3), "accepted")
        self.assertEqual(source.post(f4), "frame_limit")
        self.assertEqual(source.post_frames([f4, f4]), 0)

        stats2 = inbox.try_stats(source)
        assert stats2 is not None
        self.assertEqual((stats2.pending_frames, stats2.pending_reliable), (3, 1))
        self.assertEqual(stats2.frame_limit_drops, 3)

        drained: list[object] = []
        while True:
            pulled = inbox.try_pop_batch(10)
            if pulled.kind != "item":
                break
            drained.extend(e.event for e in pulled.envelopes)
        self.assertEqual(drained, [frames[1], frames[2], status, f3])


if __name__ == "__main__":
    unittest.main()
