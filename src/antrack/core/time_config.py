"""Parse the in-app time synchronization configuration."""

from dataclasses import dataclass
import json
from math import isfinite
from urllib.parse import urlsplit

from antrack.core.time_lan import lan_host_allowed
from antrack.core.time_sync import TimeServer, TimeSyncOptions


TIME_SYNC_SECTION = "TIME_SYNC"
MAX_TIME_SERVERS = 16
TIME_PROTOCOLS = ("sntp", "time_tcp", "time_udp", "http")
DEFAULT_TIME_SERVERS = (TimeServer("time.windows.com", location="Microsoft"),)


class TimeSettingsError(ValueError):
    def __init__(self, field: str, message: str) -> None:
        super().__init__(message)
        self.field = field


@dataclass(frozen=True, slots=True)
class TimeSettings:
    options: TimeSyncOptions
    notify: bool = False
    lan_enabled: bool = False
    lan_address: str = "127.0.0.1"
    lan_port: int = 123


def _servers(raw: object) -> tuple[TimeServer, ...]:
    if raw is None:
        return DEFAULT_TIME_SERVERS
    try:
        entries = json.loads(str(raw))
        if not isinstance(entries, list) or len(entries) > MAX_TIME_SERVERS:
            raise ValueError
    except (ValueError, TypeError) as exc:
        raise TimeSettingsError("SERVERS", f"Enter a JSON list of at most {MAX_TIME_SERVERS} time servers.") from exc
    servers = []
    endpoints = set()
    for index, row in enumerate(entries, start=1):
        if not isinstance(row, dict):
            raise TimeSettingsError("SERVERS", f"Server {index} must be an object.")
        address = row.get("address", "")
        protocol = row.get("protocol", "sntp")
        port = row.get("port")
        if not isinstance(address, str) or not address.strip() or len(address) > 300 or any(char.isspace() for char in address):
            raise TimeSettingsError("SERVERS", f"Enter a valid address for server {index}.")
        if protocol not in TIME_PROTOCOLS:
            raise TimeSettingsError("SERVERS", f"Select a supported protocol for server {index}.")
        if port is not None and (type(port) is not int or not 1 <= port <= 65535):
            raise TimeSettingsError("SERVERS", f"Enter a port between 1 and 65535 for server {index}.")
        if protocol == "http" and "://" in address:
            try:
                url = urlsplit(address)
                if url.scheme not in {"http", "https"} or not url.hostname or url.username is not None:
                    raise ValueError
                if url.port == 0 or (port is not None and url.port is not None and port != url.port):
                    raise ValueError
            except ValueError as exc:
                raise TimeSettingsError("SERVERS", f"Enter a valid HTTP or HTTPS URL for server {index}.") from exc
        elif any(char in address for char in "/?#@"):
            raise TimeSettingsError("SERVERS", f"Enter only the host name or IP address for server {index}.")
        enabled = row.get("enabled", True)
        location, notes = row.get("location", ""), row.get("notes", "")
        if type(enabled) is not bool or not isinstance(location, str) or not isinstance(notes, str):
            raise TimeSettingsError("SERVERS", f"Check the enabled flag, location and notes for server {index}.")
        identity = (address.casefold(), protocol, port)
        if identity in endpoints:
            raise TimeSettingsError("SERVERS", f"Server {index} duplicates an existing endpoint.")
        endpoints.add(identity)
        servers.append(TimeServer(address=address, protocol=protocol, location=location, notes=notes, enabled=enabled, port=port))
    return tuple(servers)


def load_time_settings(settings: dict) -> TimeSettings:
    values = {
        key.upper(): value
        for section, options in settings.items() if section.upper() == TIME_SYNC_SECTION
        for key, value in options.items()
    }

    def boolean(key: str, default: bool = False) -> bool:
        token = str(values.get(key, default)).strip().casefold()
        if token in {"true", "yes", "on", "1", "1.0"}:
            return True
        if token in {"false", "no", "off", "0", "0.0"}:
            return False
        raise TimeSettingsError(key, "Enter true or false.")

    def choice(key: str, default: str, choices: tuple) -> str:
        selected = str(values.get(key, default)).strip()
        if selected not in choices:
            raise TimeSettingsError(key, f"Choose one of {', '.join(choices)}.")
        return selected

    def number(key: str, default: float, low: float, high: float, *, integral: bool = False) -> float | int:
        try:
            value = float(values.get(key, default))
        except (TypeError, ValueError):
            value = float("nan")
        if not isfinite(value) or not low <= value <= high or (integral and not value.is_integer()):
            raise TimeSettingsError(key, f"Enter a value between {low:g} and {high:g}.")
        return int(value) if integral else value

    enabled = boolean("ENABLED")
    servers = _servers(values.get("SERVERS"))
    fixed = str(values.get("FIXED_SERVER", "auto")).strip().casefold()
    preferred = None
    if fixed not in {"", "auto"}:
        index = number("FIXED_SERVER", 1, 1, MAX_TIME_SERVERS, integral=True)
        if index > len(servers) or (enabled and not servers[index - 1].enabled):
            raise TimeSettingsError("FIXED_SERVER", "Select an enabled server or use automatic selection.")
        preferred = index - 1
    if enabled and not any(server.enabled for server in servers):
        raise TimeSettingsError("SERVERS", "Enable at least one time server.")

    lan_address = str(values.get("LAN_ADDRESS", "127.0.0.1")).strip()
    if not lan_host_allowed(lan_address):
        raise TimeSettingsError("LAN_ADDRESS", "Enter a numeric loopback or private LAN address.")
    return TimeSettings(
        options=TimeSyncOptions(
            servers=servers,
            enabled=enabled,
            preferred_index=preferred,
            mode=choice("MODE", "measure", ("measure", "manual", "automatic")),
            schedule=choice("SCHEDULE", "manual", ("manual", "once", "periodic")),
            interval_s=number("INTERVAL_S", 1800, 10, 604800),
            retry_s=number("RETRY_S", 60, 5, 86400),
            network_check_s=number("NETWORK_CHECK_S", 5, 1, 3600),
            timeout_s=number("TIMEOUT_S", 3, 0.1, 30),
            maximum_correction_s=number("MAXIMUM_CORRECTION_S", 7200, 0.001, 86400),
            wait_for_network=boolean("WAIT_FOR_NETWORK", True),
        ),
        notify=boolean("NOTIFY"),
        lan_enabled=boolean("LAN_ENABLED"),
        lan_address=lan_address,
        lan_port=number("LAN_PORT", 123, 1, 65535, integral=True),
    )
