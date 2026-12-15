"""Command line entry point for the local GLADOS MCP facade."""
import argparse
import sys
from pathlib import Path

from . import config, provider_notice, token_store
from .login import LoginError, device_flow


def _show_manual_mode(home: Path) -> None:
    destination = home / "handoff" / "released" / "<experiment_id>"
    print("\nManual mode\n"
          "Your assistant can read experiment metadata through GLADOS MCP.\n"
          "If you download results through MCP, your assistant can read them\n"
          "only after you release them. To share a file, keep its name and move\n"
          "it to the folder matching the experiment ID.\n"
          f"  {destination}\n", file=sys.stderr)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m glados_mcp", description="Local MCP facade for GLADOS")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("serve", help="run the MCP server over stdio (started by your MCP client)")
    sub.add_parser("notice", help="review the AI provider notice without signing in")
    sub.add_parser("login", help="set up manual mode and sign in with GitHub")
    sub.add_parser("logout", help="delete the stored token")
    args = parser.parse_args(argv)

    try:
        if args.command == "serve":
            # The terminal commands work without loading the MCP SDK.
            from .server import serve  # pylint: disable=import-outside-toplevel
            serve()
        elif args.command == "logout":
            removed = token_store.delete_token(config.get_token_path())
            print("Logged out." if removed else "No stored token.", file=sys.stderr)
        elif args.command == "notice":
            home = config.get_home_dir()
            if provider_notice.prompt(home, redisplay=True):
                provider_notice.save_acknowledgment(home)
            print("AI provider notice acknowledged.", file=sys.stderr)
            _show_manual_mode(home)
        elif args.command == "login":
            home = config.get_home_dir()
            token_path = config.get_token_path()
            pending = provider_notice.prompt(home)
            token = device_flow()
            if pending:
                provider_notice.save_acknowledgment(home)
            token_store.save_token(token, token_path)
            print("Logged in.", file=sys.stderr)
            _show_manual_mode(home)
            print("GLADOS MCP is ready.", file=sys.stderr)
    except OSError:
        print("Error: Could not access local GLADOS files. Check the folder permissions.", file=sys.stderr)
        return 1
    except (LoginError, config.ConfigError) as err:
        print(f"Error: {err}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
