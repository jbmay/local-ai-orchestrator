#!/usr/bin/env python3
"""Generic endpoint Wake-on-LAN and reachability helper (UpSnap PocketBase or custom command)."""

from __future__ import annotations

import argparse
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from local_ai_config import (
    EndpointConfig,
    WakeConfig,
    http_get_json,
    http_request_json,
    load_config,
    parse_env_file,
    sanitize_output,
)


def is_endpoint_reachable(endpoint: EndpointConfig, timeout: float = 2.5) -> bool:
    ok, _, _, _ = http_get_json(
        f"{endpoint.openai_base_url}/models",
        timeout=timeout,
        headers=endpoint.auth_headers(),
    )
    return ok


def _merged_upsnap_env(wake: WakeConfig) -> dict[str, str]:
    merged: dict[str, str] = {}
    if wake.env_file:
        merged.update(parse_env_file(wake.env_file))
    for key in (
        "UPSNAP_URL",
        "UPSNAP_TOKEN",
        "UPSNAP_IDENTITY",
        "UPSNAP_PASSWORD",
        "UPSNAP_AUTH_COLLECTION",
        "UPSNAP_DEVICE_ID",
        "UPSNAP_DEVICE_NAME",
        "UPSNAP_DEVICE_IP",
        "UPSNAP_WAKE_TIMEOUT",
        "UPSNAP_POLL_INTERVAL",
    ):
        env_val = os.environ.get(key)
        if env_val:
            merged[key] = env_val
    if wake.url:
        merged.setdefault("UPSNAP_URL", wake.url)
    if wake.device_id:
        merged.setdefault("UPSNAP_DEVICE_ID", wake.device_id)
    if wake.device_name:
        merged.setdefault("UPSNAP_DEVICE_NAME", wake.device_name)
    if wake.device_ip:
        merged.setdefault("UPSNAP_DEVICE_IP", wake.device_ip)
    if wake.auth_collection:
        merged.setdefault("UPSNAP_AUTH_COLLECTION", wake.auth_collection)
    return merged


def _upsnap_authenticate(env_map: dict[str, str]) -> tuple[str | None, str | None, str | None]:
    upsnap_url = env_map.get("UPSNAP_URL", "").strip().rstrip("/")
    if not upsnap_url:
        return None, None, "UPSNAP_URL is not configured (set it in your UpSnap env file or environment)."

    token = env_map.get("UPSNAP_TOKEN", "").strip()
    if token:
        return upsnap_url, token, None

    identity = env_map.get("UPSNAP_IDENTITY", "").strip()
    password = env_map.get("UPSNAP_PASSWORD", "").strip()
    if not identity or not password:
        # Allow unauthenticated UpSnap instances when no credentials are provided.
        return upsnap_url, "", None

    collection = env_map.get("UPSNAP_AUTH_COLLECTION", "users").strip() or "users"
    ok, _, payload, err = http_request_json(
        f"{upsnap_url}/api/collections/{collection}/auth-with-password",
        timeout=10.0,
        method="POST",
        body={"identity": identity, "password": password},
    )
    if not ok or not isinstance(payload, dict) or not payload.get("token"):
        return None, None, f"UpSnap authentication failed: {err or payload}"
    return upsnap_url, str(payload["token"]), None


def _upsnap_get(upsnap_url: str, jwt: str, path: str) -> tuple[bool, Any, str | None]:
    headers = {"Authorization": jwt} if jwt else None
    ok, _, payload, err = http_get_json(f"{upsnap_url}{path}", timeout=10.0, headers=headers)
    return ok, payload, err


def _upsnap_fetch_devices(upsnap_url: str, jwt: str) -> tuple[list[dict[str, Any]] | None, str | None]:
    ok, payload, err = _upsnap_get(upsnap_url, jwt, "/api/collections/devices/records?perPage=200")
    if not ok or not isinstance(payload, dict):
        return None, f"Failed to list UpSnap devices: {err or payload}"
    items = payload.get("items")
    if not isinstance(items, list):
        return None, "Unexpected UpSnap devices response (missing 'items' list)."
    return [item for item in items if isinstance(item, dict)], None


def _upsnap_resolve_device(
    env_map: dict[str, str],
    devices: list[dict[str, Any]],
) -> tuple[dict[str, Any] | None, str | None]:
    dev_id = env_map.get("UPSNAP_DEVICE_ID", "").strip()
    if dev_id:
        for item in devices:
            if item.get("id") == dev_id:
                return item, None
        return {"id": dev_id}, None

    dev_name = env_map.get("UPSNAP_DEVICE_NAME", "").strip()
    if dev_name:
        for item in devices:
            if item.get("name") == dev_name:
                return item, None
        return None, f"No UpSnap device found with name '{dev_name}'."

    dev_ip = env_map.get("UPSNAP_DEVICE_IP", "").strip()
    if dev_ip:
        for item in devices:
            if item.get("ip") == dev_ip:
                return item, None
        return None, f"No UpSnap device found with IP '{dev_ip}'."

    return None, "Set UPSNAP_DEVICE_ID, UPSNAP_DEVICE_NAME, or UPSNAP_DEVICE_IP to select a target device."


def _poll_until_reachable(endpoint: EndpointConfig, timeout_seconds: int, poll_interval: int) -> tuple[bool, str]:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() <= deadline:
        if is_endpoint_reachable(endpoint, timeout=2.5):
            return True, f"Endpoint '{endpoint.name}' ({endpoint.url}) is ready."
        time.sleep(poll_interval)
    return (
        False,
        f"Timed out after {timeout_seconds}s waiting for endpoint '{endpoint.name}' ({endpoint.openai_base_url}/models).",
    )


def ensure_endpoint_awake(endpoint: EndpointConfig) -> tuple[bool, str]:
    if is_endpoint_reachable(endpoint):
        return True, f"Endpoint '{endpoint.name}' ({endpoint.url}) is reachable."

    wake = endpoint.wake
    if wake is None:
        return False, f"Endpoint '{endpoint.name}' ({endpoint.url}) is unreachable and has no wake configuration."

    if wake.type == "command":
        cmd = wake.command
        if isinstance(cmd, str):
            argv = shlex.split(cmd)
        elif isinstance(cmd, list):
            argv = [str(part) for part in cmd]
        else:
            return False, f"Invalid wake command for endpoint '{endpoint.name}'."
        try:
            proc = subprocess.run(
                argv,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=max(30, wake.timeout_seconds),
                check=False,
            )
        except Exception as exc:  # noqa: BLE001
            return False, f"Wake command failed for endpoint '{endpoint.name}': {exc}"
        if proc.returncode != 0:
            detail = sanitize_output((proc.stderr or proc.stdout).strip(), 1000)
            return False, f"Wake command exited {proc.returncode} for endpoint '{endpoint.name}': {detail}"
        return _poll_until_reachable(endpoint, wake.timeout_seconds, wake.poll_interval_seconds)

    if wake.type == "upsnap":
        env_map = _merged_upsnap_env(wake)
        upsnap_url, jwt, auth_err = _upsnap_authenticate(env_map)
        if auth_err or upsnap_url is None or jwt is None:
            return False, auth_err or "UpSnap authentication failed."

        device_id = env_map.get("UPSNAP_DEVICE_ID", "").strip()
        if not device_id:
            devices, dev_err = _upsnap_fetch_devices(upsnap_url, jwt)
            if dev_err or devices is None:
                return False, dev_err or "Could not query UpSnap devices."
            matched, match_err = _upsnap_resolve_device(env_map, devices)
            if match_err or matched is None:
                return False, match_err or "Could not resolve target UpSnap device."
            device_id = str(matched["id"])

        ok, _, wake_err = _upsnap_get(upsnap_url, jwt, f"/api/upsnap/wake/{device_id}")
        if not ok:
            return False, f"UpSnap wake call failed for device '{device_id}': {wake_err}"

        timeout_s = max(5, int(env_map.get("UPSNAP_WAKE_TIMEOUT") or wake.timeout_seconds))
        poll_s = max(1, int(env_map.get("UPSNAP_POLL_INTERVAL") or wake.poll_interval_seconds))
        return _poll_until_reachable(endpoint, timeout_s, poll_s)

    return False, f"Unsupported wake type: {wake.type!r}"


def endpoint_wake_status(endpoint: EndpointConfig) -> tuple[bool, str]:
    lines: list[str] = []
    ok, _, models_payload, _ = http_get_json(
        f"{endpoint.openai_base_url}/models",
        timeout=3.0,
        headers=endpoint.auth_headers(),
    )
    if ok and isinstance(models_payload, dict):
        lines.append(f"endpoint '{endpoint.name}' ({endpoint.url}): reachable")
        for item in models_payload.get("data") or []:
            if isinstance(item, dict) and item.get("id"):
                st = (item.get("status") or {}).get("value", "available")
                lines.append(f"  model: {item['id']} ({st})")
    else:
        lines.append(f"endpoint '{endpoint.name}' ({endpoint.url}): unreachable")

    wake = endpoint.wake
    if wake is None:
        lines.append("wake: not configured")
        return True, "\n".join(lines)

    if wake.type == "command":
        lines.append(f"wake: command ({wake.command})")
        return True, "\n".join(lines)

    env_map = _merged_upsnap_env(wake)
    if not env_map.get("UPSNAP_URL"):
        env_hint = str(wake.env_file) if wake.env_file else "environment"
        lines.append(f"upsnap: unconfigured ({env_hint})")
        return True, "\n".join(lines)

    upsnap_url, jwt, auth_err = _upsnap_authenticate(env_map)
    if auth_err or upsnap_url is None or jwt is None:
        lines.append(f"upsnap: error ({auth_err})")
        return False, "\n".join(lines)

    devices, dev_err = _upsnap_fetch_devices(upsnap_url, jwt)
    if dev_err or devices is None:
        lines.append(f"upsnap: error ({dev_err})")
        return False, "\n".join(lines)

    matched, match_err = _upsnap_resolve_device(env_map, devices)
    if match_err or matched is None:
        lines.append(f"upsnap: {match_err}")
        return False, "\n".join(lines)

    lines.append(
        f"upsnap: id={matched.get('id', '')} name={matched.get('name', '')} "
        f"ip={matched.get('ip', '')} status={matched.get('status', 'unknown')}"
    )
    return True, "\n".join(lines)


def list_upsnap_devices(endpoint: EndpointConfig) -> tuple[bool, str]:
    wake = endpoint.wake
    if wake is None or wake.type != "upsnap":
        return False, f"Endpoint '{endpoint.name}' is not configured with wake.type='upsnap'."
    env_map = _merged_upsnap_env(wake)
    upsnap_url, jwt, auth_err = _upsnap_authenticate(env_map)
    if auth_err or upsnap_url is None or jwt is None:
        return False, auth_err or "UpSnap authentication failed."
    devices, dev_err = _upsnap_fetch_devices(upsnap_url, jwt)
    if dev_err or devices is None:
        return False, dev_err or "Failed to list devices."
    rows = ["ID\tNAME\tIP\tSTATUS"]
    for item in devices:
        rows.append(
            f"{item.get('id', '')}\t{item.get('name', '')}\t{item.get('ip', '')}\t{item.get('status', 'unknown')}"
        )
    return True, "\n".join(rows)


UPSNAP_ENV_TEMPLATE = """# UpSnap PocketBase Wake-on-LAN credentials (keep mode 0600, outside git).
# Run `local-ai-wake list-devices <endpoint>` after configuring auth to inspect device IDs.

# Base URL of your UpSnap instance (no trailing slash):
UPSNAP_URL=""

# Optional overrides (usually set per-endpoint in config.json):
# UPSNAP_DEVICE_ID=""
# UPSNAP_DEVICE_NAME=""
# UPSNAP_DEVICE_IP=""

# PocketBase auth collection: "users" (default) or "_superusers"
UPSNAP_AUTH_COLLECTION="users"

# Login credentials (or set UPSNAP_TOKEN directly):
UPSNAP_IDENTITY=""
UPSNAP_PASSWORD=""
# UPSNAP_TOKEN=""

# Optional wake polling overrides (seconds):
# UPSNAP_WAKE_TIMEOUT="120"
# UPSNAP_POLL_INTERVAL="3"
"""


def init_upsnap_env(target_path: Path) -> tuple[bool, str]:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    if target_path.exists():
        return True, f"{target_path} already exists; leaving untouched."
    fd = os.open(str(target_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(UPSNAP_ENV_TEMPLATE)
    os.chmod(target_path, 0o600)
    return True, f"Created UpSnap env template at {target_path} (mode 600)."


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="local-ai-wake",
        description="Check reachability or wake configured local-ai-orchestrator endpoints.",
    )
    parser.add_argument("--config", type=Path, default=None, help="Path to config.json (default XDG config path).")
    sub = parser.add_subparsers(dest="action", required=True)

    p_ensure = sub.add_parser("ensure", help="Wake an endpoint if unreachable and wait until ready.")
    p_ensure.add_argument("endpoint", help="Configured endpoint name from config.json.")

    p_status = sub.add_parser("status", help="Show reachability and wake status for one or all endpoints.")
    p_status.add_argument("endpoint", nargs="?", default=None, help="Optional endpoint name (defaults to all).")

    p_list = sub.add_parser("list-devices", help="List devices from an endpoint's UpSnap instance.")
    p_list.add_argument("endpoint", help="Configured endpoint name with wake.type='upsnap'.")

    p_init = sub.add_parser("init-env", help="Create a mode-0600 UpSnap credentials template.")
    p_init.add_argument("path", nargs="?", default=None, help="Optional target path for upsnap.env.")

    args = parser.parse_args(argv)
    if args.action == "init-env":
        if args.path:
            target = Path(args.path).expanduser()
        else:
            xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
            base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
            target = base / "local-ai-orchestrator" / "upsnap.env"
        ok, msg = init_upsnap_env(target)
        print(msg)
        return 0 if ok else 1

    cfg = load_config(args.config)
    if cfg.load_error:
        print(cfg.load_error, file=sys.stderr)
        return 1

    if args.action == "status" and not args.endpoint:
        if not cfg.endpoints:
            print(f"No endpoints configured in {cfg.config_path}.", file=sys.stderr)
            return 1
        all_ok = True
        for ep in cfg.endpoints.values():
            ok, msg = endpoint_wake_status(ep)
            print(msg)
            all_ok = all_ok and ok
        return 0 if all_ok else 1

    ep, err = cfg.get_endpoint(args.endpoint)
    if err or ep is None:
        print(err or "Unknown endpoint.", file=sys.stderr)
        return 1

    if args.action == "ensure":
        ok, msg = ensure_endpoint_awake(ep)
    elif args.action == "status":
        ok, msg = endpoint_wake_status(ep)
    elif args.action == "list-devices":
        ok, msg = list_upsnap_devices(ep)
    else:
        return 2

    print(msg, file=sys.stdout if ok else sys.stderr)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
