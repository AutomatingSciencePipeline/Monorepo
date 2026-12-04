"""Command line entry point: `python -m glados_mcp {serve,login,logout}`."""
import argparse
import sys

from . import config, storage, token_store
from .login import LoginError, device_flow


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m glados_mcp", description="Local MCP facade for GLADOS")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("serve", help="run the MCP server over stdio (started by your MCP client)")
    sub.add_parser("login", help="sign in with GitHub and store the token locally")
    sub.add_parser("logout", help="delete the stored token")
    args = parser.parse_args(argv)

    try:
        token_path = config.get_token_path()
        if args.command == "serve":
            # Imported here so login/logout work without loading the MCP SDK
            from .server import serve  # pylint: disable=import-outside-toplevel
            serve()
        elif args.command == "login":
            home = config.get_home_dir()
            token_store.save_token(device_flow(), token_path)
            print(f"Logged in. Token stored in {token_path}", file=sys.stderr)
            # CLIENT-DECISION(7): the trusted folders are created here, once, so no tool ever asks for setup
            storage.ensure_local_dirs(home)
            print(f"Outbox:  {storage.outbox_dir(home)}\n"
                  "         Put each experiment in its own folder here: experiment.yaml plus the one file to run.\n"
                  f"Handoff: {storage.handoff_dir(home)}\n"
                  "         Results fetched for you arrive here. The agent can read a file only after you move\n"
                  f"         it into {storage.released_dir(home)}", file=sys.stderr)
        else:
            removed = token_store.delete_token(token_path)
            print("Logged out." if removed else "No stored token.", file=sys.stderr)
    except (LoginError, config.ConfigError, OSError) as err:
        print(f"Error: {err}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
