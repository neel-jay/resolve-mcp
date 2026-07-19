import argparse
import asyncio
import logging
import sys

from mcp.server.stdio import stdio_server as stdio_server_cm

from .server import app

logger = logging.getLogger(__name__)


def main():
    parser = argparse.ArgumentParser(description="DaVinci Resolve MCP Server")
    parser.add_argument(
        "--verbose", "-v",
        action="store_true",
        help="Enable debug logging",
    )
    parser.add_argument(
        "--verify",
        action="store_true",
        help="Verify connection to DaVinci Resolve and exit",
    )
    args = parser.parse_args()

    level = logging.DEBUG if args.verbose else logging.INFO
    logging.basicConfig(level=level, format="%(levelname)s | %(name)s | %(message)s")

    if args.verify:
        _verify()
        return

    asyncio.run(_run_server())


def _verify():
    from .resolve import DaVinciResolve, ResolveError
    print("Resolve MCP — Connection Check")
    print("=" * 40)
    try:
        api = DaVinciResolve()
        print(f"  ✓ {api.get_product_name()} v{api.get_version_string()}")
        info = api.get_current_project()
        if info:
            print(f"  ✓ Current project: {info.name}")
        else:
            print("  ! No project open")
        print(f"  ✓ Current page: {api.get_current_page()}")
        print("\nServer is ready.")
    except ResolveError as e:
        print(f"  ✗ {e}")
        sys.exit(1)


async def _run_server():
    from .resolve import DaVinciResolve, ResolveError

    logger.info("Starting resolve-mcp server...")

    try:
        api = DaVinciResolve()
        logger.info("Connected to %s v%s", api.get_product_name(), api.get_version_string())
    except ResolveError as e:
        logger.warning("Could not connect to DaVinci Resolve: %s", e)
        logger.warning("Server starts but tools will fail until Resolve is running and scripting is enabled.")

    async with stdio_server_cm() as (read_stream, write_stream):
        await app.run(
            read_stream,
            write_stream,
            app.create_initialization_options(),
        )


if __name__ == "__main__":
    main()
