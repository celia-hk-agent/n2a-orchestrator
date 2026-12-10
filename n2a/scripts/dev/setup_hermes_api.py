"""Install the native API plugin in an isolated MobileGym Hermes profile."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import secrets
import sys

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scripts.dev.agent_client import MobileGymClient

ROOT = Path(__file__).resolve().parents[2]


def configure(home: Path, session: str, url: str, port: int, direct_replies: bool):
    from ruamel.yaml import YAML
    yaml = YAML()
    home.mkdir(parents=True, exist_ok=True)
    path = home / "config.yaml"
    config = yaml.load(path.read_text()) if path.exists() else {}
    config = config or {}
    plugins = config.setdefault("plugins", {})
    enabled = plugins.setdefault("enabled", [])
    if "mobilegym-api" not in enabled:
        enabled.append("mobilegym-api")
    plugins.setdefault("entries", {}).setdefault("mobilegym-api", {})["settings"] = {
        "project_root": str(ROOT), "url": url, "session": session, "direct_replies": direct_replies,
    }
    config.setdefault("platform_toolsets", {})["api_server"] = ["mobilegym"]
    config["platform_toolsets"]["cli"] = ["mobilegym"]
    config.setdefault("platforms", {}).setdefault("api_server", {}).update(enabled=True, host="127.0.0.1", port=port)
    config.setdefault("agent", {}).setdefault("max_turns", 30)
    # This adapter does not configure or start any MCP server.
    plugin_dir = home / "plugins"
    plugin_dir.mkdir(exist_ok=True)
    link = plugin_dir / "mobilegym-api"
    source = ROOT / "integrations/hermes/mobilegym-api"
    if link.is_symlink() and link.resolve() == source:
        pass
    elif link.exists() or link.is_symlink():
        raise ValueError(f"Plugin path is already occupied: {link}")
    else:
        link.symlink_to(source, target_is_directory=True)
    with path.open("w") as handle:
        yaml.dump(config, handle)
    path.chmod(0o600)
    env_path = home / ".env"
    original = env_path.read_text() if env_path.exists() else ""
    if not any(line.strip().startswith("API_SERVER_KEY=") for line in original.splitlines()):
        with env_path.open("a") as handle:
            handle.write(("\n" if original and not original.endswith("\n") else "") + f"API_SERVER_KEY={secrets.token_urlsafe(32)}\n")
    env_path.chmod(0o600)
    return {"hermes_home": str(home), "session": session, "url": url, "gateway_url": f"http://127.0.0.1:{port}", "direct_replies": direct_replies}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--session", required=True)
    parser.add_argument("--url", default="http://127.0.0.1:3000")
    parser.add_argument("--hermes-home", type=Path, default=ROOT / "runs/hermes-home")
    parser.add_argument("--port", type=int, default=8642)
    parser.add_argument("--direct-replies", action="store_true")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("--port must be 1–65535")
    phone = MobileGymClient(args.url, args.session)
    try:
        if args.session not in phone.sessions():
            raise ValueError("Phone session is offline; open its admin page first")
        print(json.dumps(configure(args.hermes_home.resolve(), args.session, args.url, args.port, args.direct_replies), ensure_ascii=False, indent=2))
    except (OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
