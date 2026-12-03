import argparse

import uvicorn

from spread.config import configure_logging, settings


def main(argv: list[str] | None = None) -> None:
    """CLI entrypoint for launching the Spread server."""
    parser = argparse.ArgumentParser(
        prog="spread",
        description="Launch the Spread Kalshi edge scanner and trading dashboard.",
    )
    parser.add_argument(
        "--host",
        default=settings.host,
        help="Bind host (default: 127.0.0.1 or SPREAD_HOST)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=settings.port,
        help="Bind port (default: 8000 or SPREAD_PORT)",
    )
    parser.add_argument(
        "--reload",
        action="store_true",
        help="Enable auto-reload for local development",
    )
    parser.add_argument(
        "--log-level",
        default=settings.log_level.lower(),
        help="Uvicorn log level (default: info or LOG_LEVEL)",
    )
    args = parser.parse_args(argv)
    configure_logging(args.log_level.upper())
    uvicorn.run(
        "spread.app:app",
        host=args.host,
        port=args.port,
        reload=args.reload,
        log_level=args.log_level,
        workers=1,
    )


if __name__ == "__main__":
    main()
