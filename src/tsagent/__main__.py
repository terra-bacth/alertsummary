"""Container entrypoint: ``python -m tsagent`` (or the ``tsagent`` console script).

Every server option comes from TSAGENT_* environment variables (see ``tsagent.config.Settings``),
so the image never needs a different CMD per environment — a ConfigMap is enough.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys

import uvicorn

from tsagent.config import get_settings
from tsagent.logging_setup import configure_logging


def _preflight(argv: list[str]) -> int:
    """``python -m tsagent preflight`` — verify every LLM profile before an incident needs it."""
    from pathlib import Path

    from tsagent.llm import LLMGateway
    from tsagent.llm.preflight import preflight, render_text

    parser = argparse.ArgumentParser(
        prog="tsagent preflight",
        description="Check that every LLM profile in llm.yaml is reachable, serves the model "
        "the config names, has the context window it claims, and honours JSON mode.",
    )
    parser.add_argument("--config-dir", default=None, help="defaults to TSAGENT_CONFIG_DIR")
    parser.add_argument("--profile", action="append", help="check only this profile (repeatable)")
    parser.add_argument("--timeout", type=float, default=None, help="per-profile seconds")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    args = parser.parse_args(argv)

    settings = get_settings()
    config_dir = Path(args.config_dir) if args.config_dir else settings.config_dir
    gateway = LLMGateway(config_dir / "llm.yaml")
    if args.profile:
        missing = [name for name in args.profile if name not in gateway.profiles]
        if missing:
            print(f"unknown profile(s): {', '.join(missing)}", file=sys.stderr)
            print(f"defined: {', '.join(sorted(gateway.profiles))}", file=sys.stderr)
            return 2
        gateway.profiles = {n: p for n, p in gateway.profiles.items() if n in args.profile}

    result = asyncio.run(preflight(gateway, timeout=args.timeout))
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(render_text(result))
    # 1 on a hard failure so a CI step or an initContainer can gate on it.
    return 1 if result["status"] == "fail" else 0


def main() -> None:
    if sys.argv[1:2] == ["preflight"]:
        raise SystemExit(_preflight(sys.argv[2:]))

    settings = get_settings()
    configure_logging(settings.log_level, settings.log_format)

    ssl: dict = {}
    if settings.ssl_certfile and settings.ssl_keyfile:
        ssl = {"ssl_certfile": settings.ssl_certfile, "ssl_keyfile": settings.ssl_keyfile}

    uvicorn.run(
        "tsagent.main:app",
        host=settings.host,
        port=settings.port,
        # One worker by design: the SSE event bus is in-process and the stores are SQLite.
        workers=1,
        # root_path is deliberately NOT given to uvicorn: uvicorn assumes the proxy stripped the
        # prefix and prepends it again, but the OpenShift router forwards the path unchanged.
        # FastAPI gets it instead (tsagent.main), which accepts both prefixed and bare paths.
        proxy_headers=settings.proxy_headers,
        forwarded_allow_ips=settings.forwarded_allow_ips,
        timeout_keep_alive=settings.timeout_keep_alive,
        timeout_graceful_shutdown=settings.timeout_graceful_shutdown,
        access_log=settings.access_log,
        log_level=settings.log_level.lower(),
        log_config=None,  # keep the handlers configure_logging() installed
        **ssl,
    )


if __name__ == "__main__":
    main()
