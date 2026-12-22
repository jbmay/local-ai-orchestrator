"""Configuration loader, validation, and shared utilities for local-ai-orchestrator."""

from __future__ import annotations

import http.client
import json
import os
import re
import socket
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ANSI_RE = re.compile(r"\x1b(?:\][^\x07\x1b]*(?:\x07|\x1b\\)|\[[0-?]*[ -/]*[@-~]|[@-Z\\-_])")
EFFORT_LEVELS = ("low", "medium", "high", "xhigh")
BACKENDS = ("opencode", "pi", "sdk")
ENDPOINT_APIS = ("llama-swap", "openai")
ROLE_MODES = ("read-only", "edit")
WAKE_TYPES = ("upsnap", "command")
TASK_WEIGHTS = ("heavy", "normal", "light")
TASK_WEIGHT_MULTIPLIERS = {"heavy": 1.8, "normal": 1.0, "light": 0.55}
__version__ = "0.1.1"  # x-release-please-version


def repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def default_config_path() -> Path:
    override = os.environ.get("LOCAL_AI_CONFIG", "").strip()
    if override:
        return Path(override).expanduser()
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    return base / "local-ai-orchestrator" / "config.json"


def default_sdk_venv_path() -> Path:
    override = os.environ.get("LOCAL_AI_SDK_VENV", "").strip()
    if override:
        return Path(override).expanduser()
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "share"
    return base / "local-ai-orchestrator" / "sdk-venv"


def default_pi_scout_skill_path() -> Path:
    override = os.environ.get("LOCAL_AI_PI_SCOUT_SKILL", "").strip()
    if override:
        return Path(override).expanduser()
    return repo_root() / "skills" / "pi-read-only-scout" / "SKILL.md"


def default_state_db_path() -> Path:
    override = os.environ.get("LOCAL_AI_STATE_DB", "").strip()
    if override:
        return Path(override).expanduser()
    xdg = os.environ.get("XDG_STATE_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "state"
    return base / "local-ai-orchestrator" / "sessions.db"


def default_hub_db_path() -> Path:
    override = os.environ.get("LOCAL_AI_HUB_DB", "").strip()
    if override:
        return Path(override).expanduser()
    xdg = os.environ.get("XDG_STATE_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "state"
    return base / "local-ai-orchestrator" / "hub.db"


def default_host_id() -> str:
    override = os.environ.get("LOCAL_AI_HOST_ID", "").strip()
    if override:
        return override
    return socket.gethostname().strip() or "localhost"


def _parse_bool_value(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off", ""):
        return False
    return default


def resolve_dashboard_token(
    token: str | None = None,
    token_env: str | None = "LOCAL_AI_DASHBOARD_TOKEN",
    token_file: Path | None = None,
) -> str | None:
    """Resolve a dashboard bearer token from env var, token_file, or literal fallback."""
    if token_env:
        val = os.environ.get(token_env, "").strip()
        if val:
            return val
    if token_file is not None:
        expanded = token_file.expanduser()
        if expanded.is_file():
            env_map = parse_env_file(expanded)
            for key in (token_env, "LOCAL_AI_DASHBOARD_TOKEN", "DASHBOARD_TOKEN"):
                if key and env_map.get(key, "").strip():
                    return env_map[key].strip()
            raw = expanded.read_text(encoding="utf-8", errors="replace").strip()
            if raw and "\n" not in raw and "=" not in raw:
                return raw
    if token and str(token).strip():
        return str(token).strip()
    return None


def sanitize_output(text: str, max_chars: int = 12000) -> str:
    cleaned = ANSI_RE.sub("", text).replace("\r\n", "\n").replace("\r", "\n").strip()
    if len(cleaned) <= max_chars:
        return cleaned
    omitted = len(cleaned) - max_chars
    return f"{cleaned[:max_chars]}\n\n...[truncated {omitted} chars; limit={max_chars}]"


def parse_env_file(path: Path) -> dict[str, str]:
    """Parse a simple KEY=VALUE .env file (supporting quotes and comments)."""
    result: dict[str, str] = {}
    if not path.is_file():
        return result
    for raw_line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not key:
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        result[key] = value
    return result


def http_request_json(
    url: str,
    timeout: float,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: dict[str, Any] | None = None,
    *,
    cancel_event: threading.Event | None = None,
) -> tuple[bool, int | None, Any, str | None]:
    req_headers = dict(headers or {})
    data: bytes | None = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")

    if cancel_event is None:
        req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                try:
                    return True, resp.status, json.loads(raw), None
                except json.JSONDecodeError:
                    return True, resp.status, raw, None
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            return False, exc.code, err_body, f"HTTP {exc.code}: {sanitize_output(err_body, 500)}"
        except Exception as exc:  # noqa: BLE001
            return False, None, None, str(exc)

    if cancel_event.is_set():
        return False, None, None, "Cancelled by user"

    parsed = urllib.parse.urlsplit(url)
    host = parsed.hostname or ""
    port = parsed.port
    path_with_query = (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")
    if parsed.scheme == "https":
        conn: http.client.HTTPConnection = http.client.HTTPSConnection(host, port, timeout=timeout)
    elif parsed.scheme == "http":
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
    else:
        return False, None, None, f"Unsupported URL scheme: {parsed.scheme!r}"

    done_ev = threading.Event()

    def _watch_cancel() -> None:
        while not done_ev.is_set():
            if cancel_event.wait(timeout=0.05):
                if done_ev.is_set():
                    return
                try:
                    sock = getattr(conn, "sock", None)
                    if sock is not None:
                        try:
                            sock.shutdown(socket.SHUT_RDWR)
                        except OSError:
                            pass
                        try:
                            sock.close()
                        except OSError:
                            pass
                    conn.close()
                except OSError:
                    pass
                done_ev.wait(timeout=0.05)

    watcher = threading.Thread(target=_watch_cancel, daemon=True)
    watcher.start()
    try:
        conn.request(method, path_with_query, body=data, headers=req_headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        if cancel_event.is_set():
            return False, None, None, "Cancelled by user"
        if resp.status >= 400:
            return False, resp.status, raw, f"HTTP {resp.status}: {sanitize_output(raw, 500)}"
        try:
            return True, resp.status, json.loads(raw), None
        except json.JSONDecodeError:
            return True, resp.status, raw, None
    except Exception as exc:  # noqa: BLE001
        if cancel_event.is_set():
            return False, None, None, "Cancelled by user"
        return False, None, None, str(exc)
    finally:
        done_ev.set()
        try:
            conn.close()
        except OSError:
            pass
        watcher.join(timeout=0.5)


def http_get_json(
    url: str,
    timeout: float,
    headers: dict[str, str] | None = None,
    *,
    cancel_event: threading.Event | None = None,
) -> tuple[bool, int | None, Any, str | None]:
    return http_request_json(
        url,
        timeout=timeout,
        method="GET",
        headers=headers,
        cancel_event=cancel_event,
    )


@dataclass(frozen=True)
class WakeConfig:
    type: str  # "upsnap" | "command"
    env_file: Path | None = None
    url: str | None = None
    device_ip: str | None = None
    device_id: str | None = None
    device_name: str | None = None
    auth_collection: str = "users"
    command: list[str] | str | None = None
    timeout_seconds: int = 120
    poll_interval_seconds: int = 3


@dataclass(frozen=True)
class EndpointConfig:
    name: str
    url: str
    api: str = "openai"  # "llama-swap" | "openai"
    api_key: str = "local"
    api_key_env: str | None = None
    prewarm_path: str | None = None
    mutually_exclusive_models: bool = False
    contention_factor: float = 0.45
    description: str = ""
    wake: WakeConfig | None = None

    @property
    def openai_base_url(self) -> str:
        base = self.url.rstrip("/")
        return base if base.endswith("/v1") else f"{base}/v1"

    @property
    def management_base_url(self) -> str:
        base = self.url.rstrip("/")
        return base[:-3] if base.endswith("/v1") else base

    def resolved_api_key(self) -> str:
        if self.api_key_env:
            val = os.environ.get(self.api_key_env, "").strip()
            if val:
                return val
        return self.api_key or "local"

    def auth_headers(self) -> dict[str, str]:
        key = self.resolved_api_key()
        if key and key != "local":
            return {"Authorization": f"Bearer {key}"}
        return {}


@dataclass(frozen=True)
class RoleConfig:
    name: str
    endpoint: str
    provider: str
    model: str
    mode: str = "edit"  # "read-only" | "edit"
    max_concurrency: int = 1
    context_window: int = 65536
    max_tokens: int = 32768
    compaction_threshold: int = 48000
    max_steps: int = 25
    reasoning: bool = True
    default_effort: str = "medium"
    opencode_agent: str = "local-worker"
    description: str = ""
    system_instructions: str = ""
    timeout_seconds: int | None = None

    @property
    def is_scout(self) -> bool:
        return self.mode == "read-only"

    @property
    def model_spec(self) -> str:
        return f"{self.provider}/{self.model}"


@dataclass(frozen=True)
class DashboardConfig:
    host_id: str = field(default_factory=default_host_id)
    push_url: str | None = None
    token: str | None = None
    token_env: str | None = "LOCAL_AI_DASHBOARD_TOKEN"
    token_file: Path | None = None
    metadata_only: bool = False
    push_interval_ms: int = 250
    heartbeat_seconds: int = 15
    max_session_event_bytes: int = 8_388_608
    max_finished_rows: int = 100
    listen_host: str = "127.0.0.1"
    listen_port: int = 8420

    def resolved_token(self) -> str | None:
        return resolve_dashboard_token(
            token=self.token,
            token_env=self.token_env,
            token_file=self.token_file,
        )


@dataclass(frozen=True)
class OrchestratorConfig:
    config_path: Path
    exists: bool
    default_backend: str = "opencode"
    max_output_chars: int = 12000
    default_timeout_seconds: int = 1800
    max_timeout_seconds: int = 3600
    prewarm_timeout_seconds: int = 600
    provider_timeout_seconds: int = 3600
    state_db: Path = field(default_factory=default_state_db_path)
    dashboard: DashboardConfig = field(default_factory=DashboardConfig)
    endpoints: dict[str, EndpointConfig] = field(default_factory=dict)
    roles: dict[str, RoleConfig] = field(default_factory=dict)
    load_error: str | None = None

    def get_role(self, role_name: str) -> tuple[RoleConfig | None, EndpointConfig | None, str | None]:
        if self.load_error:
            return None, None, self.load_error
        if not self.roles:
            return (
                None,
                None,
                f"No roles are configured. Create {self.config_path} (see examples/ in local-ai-orchestrator).",
            )
        role = self.roles.get(role_name)
        if role is None:
            available = ", ".join(sorted(self.roles))
            return None, None, f"Unknown role '{role_name}'. Available roles: {available}."
        endpoint = self.endpoints.get(role.endpoint)
        if endpoint is None:
            return (
                None,
                None,
                f"Role '{role_name}' references unknown endpoint '{role.endpoint}' in {self.config_path}.",
            )
        return role, endpoint, None

    def get_endpoint(self, endpoint_name: str) -> tuple[EndpointConfig | None, str | None]:
        if self.load_error:
            return None, self.load_error
        if not self.endpoints:
            return (
                None,
                f"No endpoints are configured. Create {self.config_path} (see examples/ in local-ai-orchestrator).",
            )
        ep = self.endpoints.get(endpoint_name)
        if ep is None:
            available = ", ".join(sorted(self.endpoints))
            return None, f"Unknown endpoint '{endpoint_name}'. Available endpoints: {available}."
        return ep, None


def _default_system_instructions(role_name: str, mode: str, context_window: int) -> str:
    if mode == "read-only":
        return (
            f"You are a strictly read-only diagnostic scout (role '{role_name}').\n"
            "Rules:\n"
            "- Never modify local files, cluster state, or remote host state.\n"
            "- Keep reasoning concise and focused; stop once you have concrete evidence.\n"
            "- Cite exact file paths, resource names, timestamps, and observed output.\n"
            "Always return ONLY three concise Markdown sections with no extra preamble:\n"
            "## Findings\n## Commands Run\n## Blockers"
        )
    return (
        f"You are a bounded execution worker (role '{role_name}', {context_window} token context window).\n"
        "Rules:\n"
        "- Implement only the exact task and owned files specified in the prompt; do not touch unrelated files.\n"
        "- Run focused verification commands and report exact observed outcomes.\n"
        "- Never start long-lived background servers in bash; use in-process tests instead.\n"
        "- Never commit, tag, push, run sudo, or invoke nested sub-agents.\n"
        "Always return ONLY three concise Markdown sections with no extra preamble:\n"
        "## Changes\n## Commands Run\n## Blockers"
    )


def _parse_wake(raw: Any, endpoint_name: str) -> WakeConfig | None:
    if raw is None or raw is False:
        return None
    if not isinstance(raw, dict):
        raise ValueError(f"Endpoint '{endpoint_name}' wake must be an object.")
    wake_type = str(raw.get("type", "upsnap")).strip().lower()
    if wake_type not in WAKE_TYPES:
        raise ValueError(f"Endpoint '{endpoint_name}' wake.type must be one of {WAKE_TYPES}, got {wake_type!r}.")

    raw_env_file = raw.get("env_file")
    env_file: Path | None = None
    if raw_env_file:
        env_file = Path(str(raw_env_file)).expanduser()
    elif wake_type == "upsnap":
        xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
        base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
        env_file = base / "local-ai-orchestrator" / "upsnap.env"

    command = raw.get("command")
    if wake_type == "command" and not command:
        raise ValueError(f"Endpoint '{endpoint_name}' wake.type='command' requires a non-empty 'command'.")

    return WakeConfig(
        type=wake_type,
        env_file=env_file,
        url=str(raw["url"]).rstrip("/") if raw.get("url") else None,
        device_ip=str(raw["device_ip"]).strip() if raw.get("device_ip") else None,
        device_id=str(raw["device_id"]).strip() if raw.get("device_id") else None,
        device_name=str(raw["device_name"]).strip() if raw.get("device_name") else None,
        auth_collection=str(raw.get("auth_collection") or "users").strip(),
        command=command,
        timeout_seconds=max(5, int(raw.get("timeout_seconds", 120))),
        poll_interval_seconds=max(1, int(raw.get("poll_interval_seconds", 3))),
    )


def _parse_dashboard(raw_dash: Any) -> DashboardConfig:
    if raw_dash is None:
        raw_map: dict[str, Any] = {}
    elif isinstance(raw_dash, dict):
        raw_map = raw_dash
    else:
        raise ValueError("'dashboard' must be a JSON object.")

    env_host_id = os.environ.get("LOCAL_AI_HOST_ID", "").strip()
    host_id = env_host_id or str(raw_map.get("host_id") or "").strip() or default_host_id()

    env_push_url = os.environ.get("LOCAL_AI_DASHBOARD_PUSH_URL", "").strip()
    raw_push_url = env_push_url if env_push_url else raw_map.get("push_url")
    push_url = str(raw_push_url).strip().rstrip("/") if raw_push_url else None

    token = str(raw_map["token"]).strip() if raw_map.get("token") else None
    if "token_env" in raw_map:
        token_env = str(raw_map["token_env"]).strip() if raw_map["token_env"] else None
    else:
        token_env = "LOCAL_AI_DASHBOARD_TOKEN"

    env_token_file = os.environ.get("LOCAL_AI_DASHBOARD_TOKEN_FILE", "").strip()
    raw_token_file = env_token_file if env_token_file else raw_map.get("token_file")
    token_file = Path(str(raw_token_file)).expanduser() if raw_token_file else None

    env_meta = os.environ.get("LOCAL_AI_DASHBOARD_METADATA_ONLY")
    if env_meta is not None and env_meta.strip() != "":
        metadata_only = _parse_bool_value(env_meta, default=False)
    else:
        metadata_only = _parse_bool_value(raw_map.get("metadata_only"), default=False)

    push_interval_ms = max(50, min(5000, int(raw_map.get("push_interval_ms", 250))))
    heartbeat_seconds = max(5, min(120, int(raw_map.get("heartbeat_seconds", 15))))
    max_session_event_bytes = max(
        65_536, min(67_108_864, int(raw_map.get("max_session_event_bytes", 8_388_608)))
    )
    max_finished_rows = max(10, min(5000, int(raw_map.get("max_finished_rows", 100))))
    listen_host = str(raw_map.get("listen_host") or "127.0.0.1").strip() or "127.0.0.1"
    listen_port = max(1, min(65535, int(raw_map.get("listen_port", 8420))))

    return DashboardConfig(
        host_id=host_id,
        push_url=push_url,
        token=token,
        token_env=token_env,
        token_file=token_file,
        metadata_only=metadata_only,
        push_interval_ms=push_interval_ms,
        heartbeat_seconds=heartbeat_seconds,
        max_session_event_bytes=max_session_event_bytes,
        max_finished_rows=max_finished_rows,
        listen_host=listen_host,
        listen_port=listen_port,
    )


def parse_config_dict(raw: dict[str, Any], config_path: Path, exists: bool = True) -> OrchestratorConfig:
    env_backend = os.environ.get("LOCAL_AI_BACKEND", "").strip().lower()
    raw_backend = env_backend or str(raw.get("default_backend", "opencode")).strip().lower()
    if raw_backend not in BACKENDS:
        raise ValueError(f"default_backend must be one of {BACKENDS}, got {raw_backend!r}.")

    env_max_chars = os.environ.get("LOCAL_AI_MAX_OUTPUT_CHARS", "").strip()
    max_output_chars = max(
        1000,
        int(env_max_chars) if env_max_chars else int(raw.get("max_output_chars", 12000)),
    )

    env_default_timeout = os.environ.get("LOCAL_AI_DEFAULT_TIMEOUT_SECONDS", "").strip()
    default_timeout_seconds = max(
        30,
        int(env_default_timeout) if env_default_timeout else int(raw.get("default_timeout_seconds", 1800)),
    )
    env_max_timeout = os.environ.get("LOCAL_AI_MAX_TIMEOUT_SECONDS", "").strip()
    max_timeout_seconds = max(
        default_timeout_seconds,
        int(env_max_timeout) if env_max_timeout else int(raw.get("max_timeout_seconds", 3600)),
    )
    env_prewarm_timeout = os.environ.get("LOCAL_AI_PREWARM_TIMEOUT_SECONDS", "").strip()
    prewarm_timeout_seconds = max(
        10,
        int(env_prewarm_timeout) if env_prewarm_timeout else int(raw.get("prewarm_timeout_seconds", 600)),
    )
    env_provider_timeout = os.environ.get("LOCAL_AI_PROVIDER_TIMEOUT_SECONDS", "").strip()
    provider_timeout_seconds = max(
        30,
        int(env_provider_timeout) if env_provider_timeout else int(raw.get("provider_timeout_seconds", 3600)),
    )
    env_state_db = os.environ.get("LOCAL_AI_STATE_DB", "").strip()
    raw_state_db = env_state_db or raw.get("state_db")
    state_db = Path(str(raw_state_db)).expanduser() if raw_state_db else default_state_db_path()

    raw_endpoints = raw.get("endpoints") or {}
    if not isinstance(raw_endpoints, dict):
        raise ValueError("'endpoints' must be a JSON object mapping endpoint names to configs.")

    endpoints: dict[str, EndpointConfig] = {}
    for ep_name, ep_val in raw_endpoints.items():
        if not isinstance(ep_val, dict):
            raise ValueError(f"Endpoint '{ep_name}' must be an object.")
        url = str(ep_val.get("url") or "").strip().rstrip("/")
        if not url:
            raise ValueError(f"Endpoint '{ep_name}' is missing required 'url'.")
        api = str(ep_val.get("api") or "openai").strip().lower()
        if api not in ENDPOINT_APIS:
            raise ValueError(f"Endpoint '{ep_name}' api must be one of {ENDPOINT_APIS}, got {api!r}.")

        if "prewarm_path" in ep_val:
            prewarm_path = str(ep_val["prewarm_path"]) if ep_val["prewarm_path"] else None
        else:
            prewarm_path = "/upstream/{model}/health" if api == "llama-swap" else None

        raw_contention = ep_val.get("contention_factor", 0.45)
        contention_factor = max(0.0, min(2.0, float(raw_contention if raw_contention is not None else 0.45)))

        endpoints[ep_name] = EndpointConfig(
            name=ep_name,
            url=url,
            api=api,
            api_key=str(ep_val.get("api_key") or "local"),
            api_key_env=str(ep_val["api_key_env"]).strip() if ep_val.get("api_key_env") else None,
            prewarm_path=prewarm_path,
            mutually_exclusive_models=bool(ep_val.get("mutually_exclusive_models", False)),
            contention_factor=contention_factor,
            description=str(ep_val.get("description") or "").strip(),
            wake=_parse_wake(ep_val.get("wake"), ep_name),
        )

    raw_roles = raw.get("roles") or {}
    if not isinstance(raw_roles, dict):
        raise ValueError("'roles' must be a JSON object mapping role names to configs.")

    roles: dict[str, RoleConfig] = {}
    for role_name, role_val in raw_roles.items():
        if not isinstance(role_val, dict):
            raise ValueError(f"Role '{role_name}' must be an object.")
        endpoint_name = str(role_val.get("endpoint") or "").strip()
        if not endpoint_name:
            raise ValueError(f"Role '{role_name}' is missing required 'endpoint'.")
        if endpoint_name not in endpoints:
            raise ValueError(f"Role '{role_name}' references unknown endpoint '{endpoint_name}'.")
        model = str(role_val.get("model") or "").strip()
        if not model:
            raise ValueError(f"Role '{role_name}' is missing required 'model'.")

        mode = str(role_val.get("mode") or "edit").strip().lower()
        if mode not in ROLE_MODES:
            raise ValueError(f"Role '{role_name}' mode must be one of {ROLE_MODES}, got {mode!r}.")

        context_window = max(2048, int(role_val.get("context_window", 65536)))
        default_max_tokens = min(32768, max(1024, context_window // 2))
        max_tokens = max(256, int(role_val.get("max_tokens", default_max_tokens)))
        default_compaction = int(context_window * 0.75)
        compaction_threshold = max(1024, int(role_val.get("compaction_threshold", default_compaction)))
        max_concurrency = max(1, int(role_val.get("max_concurrency", 1)))
        max_steps = max(1, int(role_val.get("max_steps", 15 if mode == "read-only" else 25)))
        default_effort = str(role_val.get("default_effort") or "medium").strip().lower()
        if default_effort not in EFFORT_LEVELS:
            raise ValueError(f"Role '{role_name}' default_effort must be one of {EFFORT_LEVELS}.")

        provider = str(role_val.get("provider") or endpoint_name).strip()
        default_agent = "local-scout" if mode == "read-only" else "local-worker"
        opencode_agent = str(role_val.get("opencode_agent") or default_agent).strip()
        system_instructions = str(role_val.get("system_instructions") or "").strip()
        if not system_instructions:
            system_instructions = _default_system_instructions(role_name, mode, context_window)

        raw_role_timeout = role_val.get("timeout_seconds")
        role_timeout_seconds = (
            max(30, min(int(raw_role_timeout), max_timeout_seconds))
            if raw_role_timeout is not None
            else None
        )

        roles[role_name] = RoleConfig(
            name=role_name,
            endpoint=endpoint_name,
            provider=provider,
            model=model,
            mode=mode,
            max_concurrency=max_concurrency,
            context_window=context_window,
            max_tokens=max_tokens,
            compaction_threshold=compaction_threshold,
            max_steps=max_steps,
            reasoning=bool(role_val.get("reasoning", True)),
            default_effort=default_effort,
            opencode_agent=opencode_agent,
            description=str(role_val.get("description") or "").strip(),
            system_instructions=system_instructions,
            timeout_seconds=role_timeout_seconds,
        )

    dashboard_cfg = _parse_dashboard(raw.get("dashboard"))

    return OrchestratorConfig(
        config_path=config_path,
        exists=exists,
        default_backend=raw_backend,
        max_output_chars=max_output_chars,
        default_timeout_seconds=default_timeout_seconds,
        max_timeout_seconds=max_timeout_seconds,
        prewarm_timeout_seconds=prewarm_timeout_seconds,
        provider_timeout_seconds=provider_timeout_seconds,
        state_db=state_db,
        dashboard=dashboard_cfg,
        endpoints=endpoints,
        roles=roles,
    )


def load_config(path: Path | None = None) -> OrchestratorConfig:
    cfg_path = path or default_config_path()
    if not cfg_path.is_file():
        env_backend = os.environ.get("LOCAL_AI_BACKEND", "opencode").strip().lower() or "opencode"
        return OrchestratorConfig(
            config_path=cfg_path,
            exists=False,
            default_backend=env_backend if env_backend in BACKENDS else "opencode",
            dashboard=_parse_dashboard(None),
            load_error=None,
        )
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("Top-level config.json value must be a JSON object.")
        return parse_config_dict(raw, config_path=cfg_path, exists=True)
    except Exception as exc:  # noqa: BLE001
        return OrchestratorConfig(
            config_path=cfg_path,
            exists=True,
            load_error=f"Failed to load {cfg_path}: {exc}",
        )


def orchestrator_depth() -> int:
    raw = os.environ.get("LOCAL_AI_ORCHESTRATOR_DEPTH", "").strip()
    if not raw:
        return 0
    try:
        return max(0, int(raw))
    except ValueError:
        return 0


def project_from_env() -> str | None:
    raw = os.environ.get("LOCAL_AI_PROJECT", "").strip()
    return raw or None


def derive_project_name(cwd: str | Path | None, explicit_project: str | None = None) -> str:
    """Resolve a human-readable project name from explicit arg, env, or git/cwd root."""
    if isinstance(explicit_project, str) and explicit_project.strip():
        return explicit_project.strip()
    env_proj = project_from_env()
    if env_proj:
        return env_proj

    raw = str(cwd).strip() if cwd is not None else ""
    if raw in ("", "."):
        try:
            local_path = Path.cwd().resolve()
        except OSError:
            local_path = Path(".").absolute()
        raw = str(local_path)
    else:
        local_path = Path(raw).expanduser()

    try:
        if local_path.exists():
            resolved = local_path.resolve()
            stop_roots: set[Path] = {Path("/")}
            for root_fn in (Path.home, lambda: Path(tempfile.gettempdir()), lambda: Path("/tmp")):
                try:
                    stop_roots.add(root_fn().resolve())
                except OSError:
                    pass
            for candidate in (resolved, *resolved.parents):
                if candidate in stop_roots:
                    break
                if (candidate / ".git").exists():
                    return candidate.name or str(candidate)
            return resolved.name or str(resolved)
    except OSError:
        pass

    cleaned = raw.rstrip("/\\")
    if cleaned:
        tail = cleaned.replace("\\", "/").rsplit("/", 1)[-1].strip()
        if tail:
            return tail
    return "default"


def _first_env_var(*names: str) -> str | None:
    for var in names:
        raw = os.environ.get(var, "").strip()
        if raw:
            return raw
    return None


def parent_session_id_from_env() -> str | None:
    return _first_env_var("LOCAL_AI_PARENT_SESSION_ID", "AGY_CONVERSATION_ID", "ANTIGRAVITY_CONVERSATION_ID")


def root_session_id_from_env() -> str | None:
    return _first_env_var("LOCAL_AI_ROOT_SESSION_ID", "AGY_CONVERSATION_ID", "ANTIGRAVITY_CONVERSATION_ID")


def allowed_roles_from_env() -> set[str] | None:
    raw = os.environ.get("LOCAL_AI_ALLOWED_ROLES", "").strip()
    if not raw:
        return None
    items = {part.strip() for part in raw.split(",") if part.strip()}
    return items if items else None


def role_concurrency_overrides_from_env() -> dict[str, int]:
    raw = os.environ.get("LOCAL_AI_ROLE_CONCURRENCY_OVERRIDES", "").strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    if not isinstance(parsed, dict):
        return {}
    out: dict[str, int] = {}
    for k, v in parsed.items():
        if isinstance(k, str) and k.strip() and not isinstance(v, bool) and isinstance(v, (int, float)):
            val = int(v)
            if val >= 1:
                out[k.strip()] = val
    return out


def check_role_dispatch_policy(role_name: str, *, is_orchestrator: bool = False) -> str | None:
    depth = orchestrator_depth()
    if is_orchestrator and depth >= 1:
        return (
            f"Nested orchestrators are not permitted (LOCAL_AI_ORCHESTRATOR_DEPTH={depth}); "
            "delegate to approved leaf worker roles instead."
        )
    if not is_orchestrator and depth >= 2:
        return (
            f"Leaf workers cannot spawn nested subagents (LOCAL_AI_ORCHESTRATOR_DEPTH={depth})."
        )
    if not is_orchestrator:
        allowed = allowed_roles_from_env()
        if allowed is not None and role_name not in allowed:
            return (
                f"Role '{role_name}' is not permitted in this orchestrator session. "
                f"Allowed worker roles: {', '.join(sorted(allowed))}."
            )
    return None


def effective_role_concurrency(role: RoleConfig) -> int:
    overrides = role_concurrency_overrides_from_env()
    if role.name in overrides:
        return max(1, min(overrides[role.name], role.max_concurrency))
    return role.max_concurrency


def resolve_orchestration_plan(
    cfg: OrchestratorConfig,
    orchestrator_role_name: str,
    raw_worker_specs: list[str],
    *,
    allow_model_thrash: bool = False,
) -> tuple[dict[str, Any] | None, str | None]:
    orch_role, orch_ep, orch_err = cfg.get_role(orchestrator_role_name.strip())
    if orch_err or orch_role is None or orch_ep is None:
        return None, orch_err or f"Unknown orchestrator role '{orchestrator_role_name}'."

    tokens: list[str] = []
    for raw in raw_worker_specs:
        for part in str(raw).split(","):
            stripped = part.strip()
            if stripped:
                tokens.append(stripped)

    if not tokens:
        return None, "At least one worker role must be specified via --workers."

    parsed_workers: list[dict[str, Any]] = []
    seen_specs: dict[str, int] = {}
    for tok in tokens:
        if ":" in tok:
            role_part, slots_part = tok.split(":", 1)
            role_name = role_part.strip()
            slots_str = slots_part.strip()
            if not role_name or not slots_str:
                return None, f"Invalid worker spec '{tok}'; expected 'role' or 'role:slots'."
            try:
                explicit_slots: int | None = int(slots_str)
            except ValueError:
                return None, f"Invalid slot count in worker spec '{tok}'; expected a positive integer."
        else:
            role_name = tok
            explicit_slots = None

        w_role, w_ep, w_err = cfg.get_role(role_name)
        if w_err or w_role is None or w_ep is None:
            return None, w_err or f"Unknown worker role '{role_name}'."

        if explicit_slots is not None:
            if explicit_slots < 1 or explicit_slots > w_role.max_concurrency:
                return (
                    None,
                    f"Slot count {explicit_slots} for worker role '{w_role.name}' is out of bounds "
                    f"(allowed: 1..{w_role.max_concurrency}).",
                )
            eff_conc = explicit_slots
        elif w_role.endpoint == orch_role.endpoint and w_role.model == orch_role.model:
            eff_conc = max(1, w_role.max_concurrency - 1)
        else:
            eff_conc = w_role.max_concurrency

        if w_role.name in seen_specs:
            if seen_specs[w_role.name] != eff_conc:
                return (
                    None,
                    f"Conflicting duplicate worker specs for role '{w_role.name}' "
                    f"({seen_specs[w_role.name]} vs {eff_conc} slots).",
                )
            continue

        if (
            w_role.endpoint == orch_role.endpoint
            and orch_ep.mutually_exclusive_models
            and w_role.model != orch_role.model
            and not allow_model_thrash
        ):
            return (
                None,
                f"Role '{w_role.name}' targets mutually_exclusive endpoint '{orch_ep.name}' with model "
                f"'{w_role.model}', which conflicts with orchestrator model '{orch_role.model}'. "
                "Choose a worker on another endpoint or the same model, or pass --allow-model-thrash.",
            )

        seen_specs[w_role.name] = eff_conc
        parsed_workers.append(
            {
                "role": w_role,
                "endpoint": w_ep,
                "effective_concurrency": eff_conc,
                "shared_model_with_orchestrator": (
                    w_role.endpoint == orch_role.endpoint and w_role.model == orch_role.model
                ),
            }
        )

    return (
        {
            "orchestrator_role": orch_role,
            "orchestrator_endpoint": orch_ep,
            "workers": parsed_workers,
            "allowed_roles": [item["role"].name for item in parsed_workers],
            "concurrency_overrides": {
                item["role"].name: item["effective_concurrency"] for item in parsed_workers
            },
        },
        None,
    )


def resolve_plan_execute_plan(
    cfg: OrchestratorConfig,
    planner_role_name: str,
    executor_role_name: str,
    *,
    allow_model_thrash: bool = False,
) -> tuple[dict[str, Any] | None, str | None]:
    planner_name = planner_role_name.strip()
    executor_name = executor_role_name.strip()
    if not planner_name:
        return None, "Planner role must be specified via --orchestrator."
    if not executor_name:
        return None, "Executor role must be specified via --executor in plan-execute mode."

    p_role, p_ep, p_err = cfg.get_role(planner_name)
    if p_err or p_role is None or p_ep is None:
        return None, p_err or f"Unknown planner role '{planner_name}'."

    e_role, e_ep, e_err = cfg.get_role(executor_name)
    if e_err or e_role is None or e_ep is None:
        return None, e_err or f"Unknown executor role '{executor_name}'."

    same_endpoint = p_role.endpoint == e_role.endpoint
    same_model = same_endpoint and p_role.model == e_role.model
    if same_endpoint and p_ep.mutually_exclusive_models and not same_model and not allow_model_thrash:
        return (
            None,
            f"Executor role '{e_role.name}' targets mutually_exclusive endpoint '{p_ep.name}' with model "
            f"'{e_role.model}', which conflicts with planner model '{p_role.model}'. "
            "Choose an executor on another endpoint or the same model, or pass --allow-model-thrash.",
        )

    return (
        {
            "mode": "plan-execute",
            "planner_role": p_role,
            "planner_endpoint": p_ep,
            "executor_role": e_role,
            "executor_endpoint": e_ep,
            "same_model": same_model,
        },
        None,
    )
