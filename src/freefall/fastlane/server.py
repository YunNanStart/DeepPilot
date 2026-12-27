"""Standalone FastLane WebSocket server + upstream Hub.websocket attachment hook."""
from __future__ import annotations

import argparse
import asyncio
import logging
import sys

from websockets.asyncio.server import serve

from .config import FastLaneConfig
from .session import FastLaneHub

logger = logging.getLogger("freefall.fastlane.server")


def shared_hub_for_legacy(legacy_hub) -> FastLaneHub:
    existing = getattr(legacy_hub, "_fastlane_hub", None)
    if existing is not None:
        return existing
    cfg = FastLaneConfig()
    fl_hub = FastLaneHub(
        cfg=cfg,
        server_config=legacy_hub.cfg,
        owner_token=getattr(legacy_hub, "_owner_token", None),
        owner_only=getattr(legacy_hub, "owner_only", False),
    )
    # Share upstream monotonic task-id allocator so task ids never collide with legacy sessions
    fl_hub.task_ids = legacy_hub.task_ids
    legacy_hub._fastlane_hub = fl_hub
    return fl_hub


async def run_server(
    host: str = "127.0.0.1",
    port: int = 0,
    *,
    cfg: FastLaneConfig | None = None,
    owner_token: str | None = None,
    owner_only: bool | None = False,
    enable_voice: bool = True,
) -> tuple[object, FastLaneHub, str]:
    """Start a FastLane WebSocket server on `host:port` (`port=0` picks a free port).

    Returns (server, hub, url). Caller closes server via server.close() / wait_closed() and `hub`.
    """
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError("FastLane plain ws:// listener must bind to loopback only")
    fl_hub = FastLaneHub(cfg=cfg or FastLaneConfig(), owner_token=owner_token, owner_only=owner_only)
    coord = await fl_hub.get_coordinator()
    fl_hub.coordinator = coord
    srv = await serve(fl_hub.handle_ws, host, port, max_size=16 * 1024 * 1024, ping_interval=None)
    if enable_voice and fl_hub.fl_cfg.asr_enabled:
        try:
            await coord.start_asr()
        except Exception as exc:
            logger.warning("Local ASR failed to start (%s): voice text/PTT still usable", type(exc).__name__)
    bound_port = srv.sockets[0].getsockname()[1]
    url = f"ws://{host}:{bound_port}/fastlane/v1/session"
    return srv, fl_hub, url


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="FastLane standalone brain server (local ASR + local-relay Flash)")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8770)
    parser.add_argument("--strategy", default="race", choices=["race", "single", "hedge"])
    parser.add_argument("--model-primary", default="kimi-k3.2-flash")
    parser.add_argument("--model-secondary", default="deepseek-v4.1-flash")
    parser.add_argument("--no-asr", action="store_true", help="Disable local ASR (text & commands still work)")
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )

    async def _amain():
        cfg = FastLaneConfig(
            planner_strategy=args.strategy,
            planner_model_primary=args.model_primary,
            planner_model_secondary=args.model_secondary,
            asr_enabled=not args.no_asr,
        )
        srv, hub, url = await run_server(
            host=args.host, port=args.port, cfg=cfg, owner_only=False, enable_voice=not args.no_asr
        )
        print(f"FASTLANE_READY {url}", flush=True)
        try:
            await asyncio.Future()  # run forever
        except asyncio.CancelledError:
            pass
        finally:
            if hub.coordinator is not None:
                await hub.coordinator.stop()
            srv.close()
            await srv.wait_closed()

    try:
        asyncio.run(_amain())
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
