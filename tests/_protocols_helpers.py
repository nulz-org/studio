"""Shared simulator helpers and fixtures for protocol unit tests."""

from __future__ import annotations

import time
from collections import deque

from nulz.model import FrameRecord
from nulz.protocols import (
    ProtocolError,
    decode_ssm_kline_packet,
    encode_ssm_kline_packet,
)
from nulz.transport.base import (
    TransportConfig,
    TransportConnection,
)
from nulz.transport.isotp import (
    IsoTpReceiver,
    IsoTpSender,
)


class _IsoTpLoopbackEcuConnection(TransportConnection):
    """Deterministic in-memory CAN TransportConnection backed by a simulated ISO-TP ECU."""

    def __init__(
        self,
        handler,
        *,
        rx_id: int = 0x7E0,
        tx_id: int = 0x7E8,
        listen_only: bool = False,
        protocol: str = "can",
    ) -> None:
        super().__init__(
            TransportConfig(
                provider_id="sim",
                interface="can",
                channel="sim0",
                listen_only=listen_only,
                protocol=protocol,
            )
        )
        self._handler = handler
        self._ecu_rx_id = rx_id
        self._ecu_tx_id = tx_id
        self._rx_from_ecu: deque[FrameRecord] = deque()
        self._ecu_isotp_rx = IsoTpReceiver()
        self._active_senders: deque[IsoTpSender] = deque()
        self._pending_responses: deque[bytes] = deque()
        self.tx_payloads: list[bytes] = []
        self._open = True

    def open(self) -> None:
        self._open = True

    def close(self) -> None:
        self._open = False

    def _enqueue_ecu_payload(self, payload: bytes) -> None:
        sender = IsoTpSender(payload, pad_byte=0x00)
        first = sender.next_frame()
        assert first is not None
        self._rx_from_ecu.append(
            FrameRecord(self._ecu_tx_id, first, 0.0, time.monotonic(), dlc=len(first))
        )
        if not sender.complete:
            self._active_senders.append(sender)

    def _drain_pending_responses(self) -> None:
        while self._pending_responses and not self._active_senders:
            self._enqueue_ecu_payload(self._pending_responses.popleft())

    def send_frame(
        self,
        can_id: int,
        data: bytes,
        *,
        is_extended_id: bool = False,
        is_remote_frame: bool = False,
        timeout_s: float = 0.1,
    ) -> None:
        del is_extended_id, is_remote_frame, timeout_s
        if self.config.listen_only:
            raise ProtocolError("cannot transmit in listen-only mode")
        raw = bytes(data)
        pci = (raw[0] >> 4) & 0x0F if raw else -1
        if pci == 0x3 and self._active_senders:
            # Flow Control from tester -> pump ECU sender frames.
            sender = self._active_senders[0]
            sender.feed_flow_control(raw)
            while not sender.complete and not sender.waiting_for_fc:
                nxt = sender.next_frame()
                if nxt is None:
                    break
                self._rx_from_ecu.append(
                    FrameRecord(self._ecu_tx_id, nxt, 0.0, time.monotonic(), dlc=len(nxt))
                )
            if sender.complete:
                self._active_senders.popleft()
                self._drain_pending_responses()
            return

        res = self._ecu_isotp_rx.feed(raw, arbitration_id=can_id)
        if res.need_flow_control and res.flow_control_frame is not None:
            self._rx_from_ecu.append(
                FrameRecord(
                    self._ecu_tx_id,
                    res.flow_control_frame,
                    0.0,
                    time.monotonic(),
                    dlc=len(res.flow_control_frame),
                )
            )
        if res.complete and res.payload is not None:
            req_payload = bytes(res.payload)
            self._ecu_isotp_rx.reset()
            self.tx_payloads.append(req_payload)
            replies = self._handler(req_payload)
            if replies is None:
                return
            if isinstance(replies, (bytes, bytearray)):
                replies = [bytes(replies)]
            for rep in replies:
                self._pending_responses.append(bytes(rep))
            self._drain_pending_responses()

    def recv_frame(self, timeout_s: float = 0.1) -> FrameRecord | None:
        del timeout_s
        self._drain_pending_responses()
        if not self._rx_from_ecu:
            return None
        return self._rx_from_ecu.popleft()


class _FakeKlineSsmSerial:
    """Single-wire K-Line serial port mock that echoes TX and answers SSM2 packets."""

    def __init__(self, handler) -> None:
        self._handler = handler
        self.rx_buf = bytearray()
        self.tx_buf = bytearray()
        self.timeout: float | None = 0.1
        self.break_condition = False
        self.closed = False

    def reset_input_buffer(self) -> None:
        self.rx_buf.clear()

    def reset_output_buffer(self) -> None:
        pass

    def write(self, data: bytes) -> int:
        raw = bytes(data)
        self.tx_buf.extend(raw)
        # Single-wire K-Line echo: tester receives its own transmitted bytes first.
        self.rx_buf.extend(raw)
        # Decode full SSM2 packet and append ECU reply.
        if len(self.tx_buf) >= 6:
            try:
                dst, src, payload = decode_ssm_kline_packet(bytes(self.tx_buf))
            except ProtocolError:
                pass
            else:
                self.tx_buf.clear()
                reply_payload = self._handler(payload)
                if reply_payload is not None:
                    self.rx_buf.extend(encode_ssm_kline_packet(reply_payload, dst=src, src=dst))
        return len(raw)

    def flush(self) -> None:
        pass

    def read(self, size: int = 1) -> bytes:
        n = min(size, len(self.rx_buf))
        if n <= 0:
            return b""
        out = bytes(self.rx_buf[:n])
        del self.rx_buf[:n]
        return out

    def close(self) -> None:
        self.closed = True


SAMPLE_LOGGER_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<logger version="370">
  <protocols>
    <protocol id="SSM" baud="4800">
      <parameters>
        <parameter id="P2" name="Coolant Temperature" desc="Engine coolant temp"
                   ecubyteindex="8" ecubit="7">
          <address length="1">0x000008</address>
          <conversions>
            <conversion units="degC" expr="x-40" format="0.0" />
            <conversion units="degF" expr="32+9*(x-40)/5" format="0.0" />
          </conversions>
        </parameter>
        <parameter id="P8" name="Engine Speed" desc="Engine RPM" ecubyteindex="8" ecubit="6">
          <address length="2">0x00000E</address>
          <conversions>
            <conversion units="RPM" expr="x/4" format="0" />
          </conversions>
        </parameter>
        <parameter id="P9" name="Vehicle Speed" desc="Vehicle speed" ecubyteindex="8" ecubit="5">
          <address length="1">0x000010</address>
          <conversions>
            <conversion units="km/h" expr="x" format="0.0" />
            <conversion units="mph" expr="x*0.621371" format="0.0" />
          </conversions>
        </parameter>
        <parameter id="P99" name="Unsupported Param" desc="Not supported by ECU"
                   ecubyteindex="8" ecubit="0">
          <address length="1">0x000099</address>
          <conversions>
            <conversion units="raw" expr="x" format="0" />
          </conversions>
        </parameter>
      </parameters>
      <switches>
        <switch id="S10" name="AT Vehicle ID" desc="Auto transmission"
                byte="0x000061" bit="7" ecubyteindex="8" ecubit="4" />
      </switches>
      <ecuparams>
        <ecuparam id="E2" name="Feedback Knock Correction" desc="FBKC">
          <ecu id="4B12784007, 4B12784008">
            <address length="4">0xFF6B80</address>
          </ecu>
          <conversions>
            <conversion units="deg" expr="x" format="0.00" storagetype="float" />
          </conversions>
        </ecuparam>
        <ecuparam id="E99" name="Other ECU Only" desc="Different ECU">
          <ecu id="DEADBEEF01">
            <address length="2">0xFF7000</address>
          </ecu>
          <conversions>
            <conversion units="g/s" expr="x*0.01" format="0.00" />
          </conversions>
        </ecuparam>
      </ecuparams>
      <dtcodes>
        <dtcode id="D1" name="P0011 Intake Camshaft Position Timing"
                tmpaddr="0x00008E" memaddr="0x000090" bit="7" />
        <dtcode id="D2" name="P0300 Random Misfire Detected"
                tmpaddr="0x00008E" memaddr="0x000090" bit="6" />
      </dtcodes>
    </protocol>
  </protocols>
</logger>
"""
