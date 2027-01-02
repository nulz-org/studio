"""Standalone CLI bridge runner pre-wired with nulz built-in hardware adapters."""

from __future__ import annotations

from typing import TYPE_CHECKING

from nulz_studio_sdk.transport_bridge_cli import run_bridge_cli

from nulz.transport import default_transport_registry

if TYPE_CHECKING:
    from collections.abc import Sequence


def main(argv: Sequence[str] | None = None) -> int:
    """Run the transport bridge CLI with all built-in nulz hardware adapters registered."""
    return run_bridge_cli(
        argv,
        registry=default_transport_registry(),
        prog="python -m nulz.transport.bridge_cli",
    )


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = ["main"]
