"""Deterministic in-memory simulated ECU ``FlashProvider`` for tests and dry-runs."""

from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING, Any

from nulz.flashing.types import FlashCapabilities, FlashEcuIdentity
from nulz.plugins.api import FlashResult

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence


class SimulatedFlashProvider:
    """In-memory ECU flash simulator for read, verify, block write, faults, and recovery."""

    def __init__(  # noqa: PLR0913
        self,
        initial_rom: bytes | bytearray,
        *,
        provider_id: str = "sim.flash",
        display_name: str = "Simulated ECU Flasher",
        ecu_id: str = "SIM01",
        rom_id: str = "SIM01",
        mcu: str = "SIM-MCU",
        block_size: int = 0x10000,
        chunk_size: int = 0x4000,
        battery_voltage: float | None = 12.6,
        write_hardware_qualified: bool = True,
        fail_write_after_blocks: int | None = None,
        fail_verify: bool = False,
    ) -> None:
        self.provider_id = provider_id
        self.display_name = display_name
        self.supported_ecus = (ecu_id, rom_id) if rom_id != ecu_id else (ecu_id,)
        self._memory = bytearray(initial_rom)
        self.ecu_id = ecu_id
        self.rom_id = rom_id
        self.mcu = mcu
        if int(block_size) <= 0:
            raise ValueError(f"block_size must be positive, got {block_size}")
        self.block_size = int(block_size)
        self.chunk_size = max(1, int(chunk_size))
        self.battery_voltage = battery_voltage
        self.write_hardware_qualified = bool(write_hardware_qualified)
        self.fail_write_after_blocks = fail_write_after_blocks
        self.fail_verify = bool(fail_verify)
        self.corrupted = False
        self.read_calls = 0
        self.write_calls = 0
        self.recover_calls = 0
        self.last_written_blocks: tuple[int, ...] = ()
        self.last_ecu_identity: FlashEcuIdentity | None = None

    @property
    def rom_bytes(self) -> bytes:
        return bytes(self._memory)

    def capabilities(self) -> FlashCapabilities:
        return FlashCapabilities(
            supports_read=True,
            supports_verify=True,
            supports_write=True,
            supports_block_write=True,
            supports_recovery=True,
            write_hardware_qualified=self.write_hardware_qualified,
            read_only_default=True,
            supported_transports=("simulated",),
            expected_rom_sizes=(len(self._memory),),
            block_size=self.block_size,
            notes=(
                "Deterministic in-memory simulator for automated tests and workflow verification."
            ),
        )

    def _build_identity(self) -> FlashEcuIdentity:
        return FlashEcuIdentity(
            ecu_id=self.ecu_id,
            rom_id=self.rom_id,
            mcu=self.mcu,
            rom_size=len(self._memory),
            protocol="simulated",
            battery_voltage=self.battery_voltage,
            in_bootloader=self.corrupted,
        )

    def identify_ecu(self, connection: Any = None) -> FlashEcuIdentity:  # noqa: ANN401
        _ = connection
        ident = self._build_identity()
        self.last_ecu_identity = ident
        return ident

    def read_battery_voltage(self, connection: Any = None) -> float | None:  # noqa: ANN401
        _ = connection
        return self.battery_voltage

    def read_rom(
        self,
        connection: Any,  # noqa: ANN401
        *,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> bytes:
        _ = connection
        self.read_calls += 1
        self.last_ecu_identity = self._build_identity()
        total = len(self._memory)
        out = bytearray()
        for off in range(0, total, self.chunk_size):
            end = min(total, off + self.chunk_size)
            out.extend(self._memory[off:end])
            if on_progress is not None:
                on_progress(end, total)
        return bytes(out)

    def _validate_write_blocks(
        self,
        image: bytes,
        blocks: Sequence[int],
        *,
        confirmed: bool,
    ) -> tuple[tuple[int, ...] | None, FlashResult | None]:
        if not confirmed:
            return None, FlashResult(
                ok=False, detail="write_blocks rejected: confirmed=True required"
            )
        if not image:
            return None, FlashResult(ok=False, detail="write_blocks rejected: image is empty")
        if len(image) != len(self._memory):
            return None, FlashResult(
                ok=False,
                detail=(
                    f"image size {len(image)} does not match "
                    f"simulated flash size {len(self._memory)}"
                ),
            )
        block_list = tuple(sorted({int(b) for b in blocks}))
        if not block_list:
            return None, FlashResult(ok=False, detail="write_blocks rejected: block list is empty")
        if any(b < 0 or (b * self.block_size) >= len(image) for b in block_list):
            return None, FlashResult(
                ok=False,
                detail=f"write_blocks rejected: out-of-range block index in {block_list!r}",
            )
        return block_list, None

    def write_blocks(
        self,
        connection: Any,  # noqa: ANN401
        image: bytes,
        blocks: Sequence[int],
        *,
        confirmed: bool = False,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> FlashResult:
        _ = connection
        block_list, err_res = self._validate_write_blocks(image, blocks, confirmed=confirmed)
        if err_res is not None or block_list is None:
            return err_res or FlashResult(ok=False, detail="write_blocks validation failed")
        self.write_calls += 1
        total = len(image)
        written_bytes = 0
        written_blocks: list[int] = []
        modified = False
        try:
            for idx, blk in enumerate(block_list):
                start = blk * self.block_size
                end = min(total, start + self.block_size)
                if start >= total:
                    continue
                if self.fail_write_after_blocks is not None and idx >= self.fail_write_after_blocks:
                    # Simulate interrupted erase/write leaving ECU corrupted until recovery.
                    self._memory[start:end] = b"\xff" * (end - start)
                    self.corrupted = True
                    self.last_written_blocks = tuple(written_blocks)
                    return FlashResult(
                        ok=False,
                        bytes_transferred=written_bytes,
                        detail=(
                            f"simulated write fault at block {blk} "
                            "(ECU flash corrupted; recovery required)"
                        ),
                    )
                self._memory[start:end] = image[start:end]
                modified = True
                written_bytes += end - start
                written_blocks.append(blk)
                if on_progress is not None:
                    on_progress(end, total)
        except BaseException:
            if modified:
                self.corrupted = True
                self.last_written_blocks = tuple(written_blocks)
            raise
        self.corrupted = False
        self.last_written_blocks = tuple(written_blocks)
        return FlashResult(
            ok=True,
            bytes_transferred=written_bytes,
            sha256=hashlib.sha256(self._memory).hexdigest(),
            detail=f"Simulated write of {len(written_blocks)} block(s) complete.",
        )

    def write_rom(
        self,
        connection: Any,  # noqa: ANN401
        image: bytes,
        *,
        confirmed: bool = False,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> FlashResult:
        total_blocks = max(1, (len(image) + self.block_size - 1) // self.block_size)
        return self.write_blocks(
            connection,
            image,
            range(total_blocks),
            confirmed=confirmed,
            on_progress=on_progress,
        )

    def recover_ecu(
        self,
        connection: Any,  # noqa: ANN401
        backup_image: bytes,
        *,
        confirmed: bool = False,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> FlashResult:
        _ = connection
        if not confirmed:
            return FlashResult(ok=False, detail="recover_ecu rejected: confirmed=True required")
        if len(backup_image) != len(self._memory):
            return FlashResult(
                ok=False,
                detail=f"backup size {len(backup_image)} != flash size {len(self._memory)}",
            )
        self.recover_calls += 1
        total = len(backup_image)
        for off in range(0, total, self.block_size):
            end = min(total, off + self.block_size)
            self._memory[off:end] = backup_image[off:end]
            if on_progress is not None:
                on_progress(end, total)
        self.corrupted = False
        return FlashResult(
            ok=True,
            bytes_transferred=total,
            sha256=hashlib.sha256(self._memory).hexdigest(),
            detail="Simulated full ECU recovery complete.",
        )

    def verify_rom(
        self,
        connection: Any,  # noqa: ANN401
        image: bytes,
        *,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> FlashResult:
        _ = connection
        self.last_ecu_identity = self._build_identity()
        if self.fail_verify:
            return FlashResult(ok=False, detail="simulated verification failure")
        total = len(self._memory)
        if on_progress is not None:
            for off in range(0, total, self.chunk_size):
                on_progress(min(total, off + self.chunk_size), total)
        ecu_sha = hashlib.sha256(self._memory).hexdigest()
        img_sha = hashlib.sha256(image).hexdigest()
        if bytes(self._memory) == bytes(image):
            return FlashResult(
                ok=True,
                bytes_transferred=len(image),
                sha256=ecu_sha,
                detail=f"Verified SHA-256 {ecu_sha[:12]}.",
            )
        return FlashResult(
            ok=False,
            bytes_transferred=len(self._memory),
            sha256=ecu_sha,
            detail=f"SHA-256 mismatch: ecu={ecu_sha[:12]} image={img_sha[:12]}",
        )


__all__ = ["SimulatedFlashProvider"]
