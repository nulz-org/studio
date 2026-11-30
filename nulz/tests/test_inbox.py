"""Unit tests for the toolkit-free generation-scoped dashboard inbox."""

from __future__ import annotations

import queue
import unittest

from tools.can_dashboard.inbox import LegacyInbox, SourceEnvelope
from tools.can_dashboard.model import FrameRecord
from tools.can_dashboard.sources import ControlStatus, EcuIdentity, SourceStatus


class LegacyInboxTest(unittest.TestCase):
    def test_emitter_rejects_events_after_generation_change(self):
        inbox = LegacyInbox(maxsize=4, generation=7)
        emit = inbox.emitter()
        status = SourceStatus("connected", "test")
        emit(status)
        self.assertEqual(inbox.queue.get_nowait(), SourceEnvelope(7, status))

        inbox.advance_generation()
        self.assertEqual(inbox.generation, 8)
        emit(SourceStatus("stopped", "stale"))
        self.assertTrue(inbox.queue.empty())

    def test_emitter_preserves_terminal_status_and_identity_when_queue_full(self):
        for priority_event in (
            SourceStatus("error", "receive failed"),
            EcuIdentity(2, ("1JK08A",)),
        ):
            with self.subTest(event=type(priority_event).__name__):
                inbox = LegacyInbox(maxsize=1, generation=2)
                emit = inbox.emitter()
                emit(FrameRecord(0x6F0, bytes(8)))
                emit(priority_event)
                self.assertEqual(
                    inbox.queue.get_nowait(),
                    SourceEnvelope(2, priority_event),
                )
                self.assertEqual(inbox.source_drops, 1)

    def test_full_queue_drops_ordinary_frames_and_control_status(self):
        inbox = LegacyInbox(maxsize=1, generation=1)
        emit = inbox.emitter()
        first = FrameRecord(0x6F0, bytes(8), 1.0)
        emit(first)
        emit(FrameRecord(0x6F0, bytes(8), 2.0))
        emit(ControlStatus("sent", "ok", "start"))
        self.assertEqual(inbox.queue.get_nowait(), SourceEnvelope(1, first))
        self.assertTrue(inbox.queue.empty())
        self.assertEqual(inbox.source_drops, 2)
        inbox.reset_drops()
        self.assertEqual(inbox.source_drops, 0)

    def test_drain_counts_stale_and_invalid_entries_and_preserves_tail_on_error(self):
        backing = queue.Queue()
        inbox = LegacyInbox(queue_instance=backing, generation=2)
        backing.put("not-an-envelope")
        backing.put(SourceEnvelope(1, SourceStatus("connected", "stale")))
        first_valid = FrameRecord(0x6F0, bytes(8), 1.0)
        second_valid = FrameRecord(0x6F0, bytes(8), 2.0)
        backing.put(SourceEnvelope(2, first_valid))
        backing.put(SourceEnvelope(2, second_valid))

        seen = []

        def handler(event):
            seen.append(event)
            if len(seen) == 1:
                raise ValueError("boom")

        with self.assertRaisesRegex(ValueError, "boom"):
            inbox.drain(handler, limit=10)

        self.assertEqual(seen, [first_valid])
        self.assertFalse(backing.empty())

        processed = inbox.drain(seen.append, limit=10)
        self.assertEqual(processed, 1)
        self.assertEqual(seen, [first_valid, second_valid])
        self.assertTrue(backing.empty())

    def test_discard_pending_empties_queue(self):
        inbox = LegacyInbox(maxsize=4, generation=1)
        emit = inbox.emitter()
        emit(FrameRecord(0x6F0, bytes(8)))
        emit(SourceStatus("connected", "ok"))
        inbox.discard_pending()
        self.assertTrue(inbox.queue.empty())


if __name__ == "__main__":
    unittest.main()
