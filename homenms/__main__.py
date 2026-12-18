import argparse
import asyncio
import getpass
import logging
import sys
from pathlib import Path

import uvicorn

from .auth import Auth
from .config import Config, ConfigError, load_config
from .poller import DevicePoller, validate
from .web import create_app


async def check(config: Config, only: str) -> int:
    """Poll each device once and print what came back. Handy while setting devices up."""
    chosen = [d for d in config.devices if not only or d.name.lower() == only.lower()]
    if not chosen:
        raise ConfigError(f"no device named '{only}'")
    pollers = [DevicePoller(d, config) for d in chosen]
    states = await asyncio.gather(*(p.poll() for p in pollers))
    for state in states:
        print(f"\n{state['name']} ({state['host']}): {state['status'].upper()}")
        for c in state["checks"]:
            print(f"  [{'ok' if c['ok'] else 'FAIL'}] {c['name']}{'' if c['ok'] else ': ' + c['error']}")
        for label, value in state["facts"].items():
            print(f"  {label}: {value}")
        for m in state["metrics"]:
            print(f"  {m['label']}: {m['value']:g} {m['unit']}")
        for i in state["interfaces"]:
            print(f"  interface {i['name']}: {i['state'] if i['enabled'] else 'disabled'}")
        for a in state["alerts"]:
            print(f"  ! {a}")
    for p in pollers:
        p.close()
    return int(any(s["status"] == "down" for s in states))


def set_password(path: Path) -> int:
    auth = Auth(path.resolve().parent / "auth.json")
    current = (auth.account() or {}).get("username", "admin")
    username = input(f"Username [{current}]: ").strip() or current
    password = getpass.getpass("Password: ")
    if password != getpass.getpass("Again: "):
        print("The passwords don't match.", file=sys.stderr)
        return 1
    try:
        auth.set_password(username, password)
    except ValueError as exc:
        print(f"Not saved: {exc}.", file=sys.stderr)
        return 1
    print("Saved. Log in at /login.")
    return 0


def save_env(path: Path, name: str, value: str) -> None:
    """Sets name=value in the .env file, replacing an existing line for it."""
    lines = path.read_text().splitlines() if path.exists() else []
    kept = [line for line in lines if line.split("=", 1)[0].strip() != name]
    path.write_text("\n".join([*kept, f"{name}={value}"]) + "\n")
    path.chmod(0o600)


def pair_tv(path: Path, host: str, name: str) -> int:
    from .collectors.webos import TVError, pair
    print(f"Asking the TV at {host} to pair. Accept the prompt on the TV with its remote (60 seconds)...")
    try:
        key = asyncio.run(pair(host, wait=60))
    except (OSError, asyncio.TimeoutError, TVError) as exc:
        print(f"Pairing failed: {exc or 'no answer in time'}", file=sys.stderr)
        return 1
    env = path.resolve().parent / ".env"
    save_env(env, name, key)
    print(f"Paired. The key is saved in {env} as {name}; the TV check uses it as  webos: {{key: ${{{name}}}}}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(prog="homenms", description="Home network monitoring")
    parser.add_argument("-c", "--config", type=Path, default=Path("config.yaml"))
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("serve", help="poll devices and serve the dashboard (default)")
    sub.add_parser("check", help="poll once and print the results").add_argument("device", nargs="?", default="")
    sub.add_parser("set-password", help="create or change the admin login")
    tv = sub.add_parser("pair-tv", help="pair an LG webOS TV (asks on the TV's screen)")
    tv.add_argument("host")
    tv.add_argument("--env-name", default="NMS_LGTV_KEY", help="the .env variable to keep its key in")
    args = parser.parse_args()
    if args.command == "set-password":
        return set_password(args.config)
    if args.command == "pair-tv":
        return pair_tv(args.config, args.host, args.env_name)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        config = load_config(args.config)
        validate(config)
        if args.command == "check":
            return asyncio.run(check(config, args.device))
        app = create_app(config, args.config)
    except ConfigError as exc:
        print(f"Config error: {exc}", file=sys.stderr)
        return 2
    uvicorn.run(app, host=config.host, port=config.port, log_level="warning")
    return 0


if __name__ == "__main__":
    sys.exit(main())
