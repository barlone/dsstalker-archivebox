"""RuLeaks: egress channels — which exit node a capture's Chrome goes through (docs/ARCHITECTURE.md §6, «Каналы выхода»).

A channel is a SOCKS5 proxy: an exit VDS at the far end of a WireGuard tunnel, or `direct` (a local proxy that leaves
from the server's own address). The registry is RULEAKS_CHANNELS (JSON {name: {label, proxy}}); clients see names and
labels only. POST cli/add with `channel` puts that proxy into the crawl's CHROME_ARGS_EXTRA (crawl-frozen, so the
crawl's Chrome launch gets it). The archivebox user can reach nothing but these proxies (nftables), so a capture
without a working channel fails instead of leaving from the server's address.
"""

__package__ = "archivebox.api"

import ipaddress
import json
import re
import socket
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from urllib.parse import urlsplit

from django.http import HttpRequest
from ninja import Router, Schema
from ninja.errors import HttpError

router = Router(tags=["RuLeaks"])

CHANNEL_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
PROBE_TIMEOUT_S = 2.0


@dataclass(frozen=True)
class Channel:
    name: str
    label: str
    host: str
    port: int

    @property
    def proxy_host(self) -> str:
        return f"[{self.host}]" if ":" in self.host else self.host

    def chrome_args(self) -> list[str]:
        return [
            f"--proxy-server=socks5://{self.proxy_host}:{self.port}",
            # Chrome sends localhost/127.0.0.1 around the proxy by default — they would hit the LXC's own loopback.
            "--proxy-bypass-list=<-loopback>",
            # Names are resolved by the proxy (on the exit node); nothing is resolved locally.
            f"--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE {self.host}",
            # SOCKS5 in Chrome is TCP only: WebRTC must not fall back to direct UDP (it would reveal the server).
            "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
        ]


class ChannelConfigError(ValueError):
    pass


def _parse_proxy(name: str, proxy: object) -> tuple[str, int]:
    if not isinstance(proxy, str):
        raise ChannelConfigError(f"channel {name}: proxy must be a string")
    parts = urlsplit(proxy)
    if parts.scheme != "socks5" or not parts.hostname or parts.username or parts.path not in ("", "/"):
        raise ChannelConfigError(f"channel {name}: proxy must be socks5://<ip>:<port>")
    try:
        ipaddress.ip_address(parts.hostname)  # no name to resolve: the archivebox user has no DNS
        port = parts.port
    except ValueError as err:
        raise ChannelConfigError(f"channel {name}: proxy must be socks5://<ip>:<port>") from err
    if not port:
        raise ChannelConfigError(f"channel {name}: proxy port is required")
    return parts.hostname, port


def load_channels(config=None) -> tuple[list[Channel], str]:
    """Registry from RULEAKS_CHANNELS and the default channel name; ([], "") when channels are not configured."""
    from archivebox.config.common import get_config

    config = config or get_config(include_machine=False, resolve_plugins=False)
    raw = str(config.RULEAKS_CHANNELS or "").strip()
    if not raw:
        return [], ""
    try:
        data = json.loads(raw)
    except ValueError as err:
        raise ChannelConfigError("RULEAKS_CHANNELS is not valid JSON") from err
    if not isinstance(data, dict) or not data:
        raise ChannelConfigError("RULEAKS_CHANNELS must be a non-empty JSON object {name: {label, proxy}}")
    channels = []
    for name, spec in data.items():
        if not isinstance(name, str) or not CHANNEL_NAME.match(name):
            raise ChannelConfigError(f"channel name {name!r}: lowercase letters, digits and '-', up to 32")
        if not isinstance(spec, dict):
            raise ChannelConfigError(f"channel {name}: expected {{label, proxy}}")
        host, port = _parse_proxy(name, spec.get("proxy"))
        label = spec.get("label") or name
        if not isinstance(label, str):
            raise ChannelConfigError(f"channel {name}: label must be a string")
        channels.append(Channel(name=name, label=label, host=host, port=port))
    default = str(config.RULEAKS_DEFAULT_CHANNEL or "").strip()
    if default and default not in {c.name for c in channels}:
        raise ChannelConfigError(f"RULEAKS_DEFAULT_CHANNEL {default!r} is not in RULEAKS_CHANNELS")
    return channels, default


def _registry() -> tuple[list[Channel], str]:
    try:
        return load_channels()
    except ChannelConfigError as err:
        raise HttpError(503, f"Egress channels are misconfigured: {err}") from err


def channel_chrome_args(name: str | None) -> list[str] | None:
    """CHROME_ARGS_EXTRA for a crawl on channel `name` (None — the default); None when channels are not configured."""
    from archivebox.config.common import get_config

    channels, default = _registry()
    if not channels:
        if name:
            raise HttpError(422, "Egress channels are not configured on this server (RULEAKS_CHANNELS)")
        return None
    available = ", ".join(c.name for c in channels)
    name = name or default
    if not name:
        raise HttpError(422, f"channel is required; available: {available}")
    channel = next((c for c in channels if c.name == name), None)
    if channel is None:
        raise HttpError(422, f"Unknown channel: {name}; available: {available}")
    base = [str(arg) for arg in (get_config(include_machine=False).CHROME_ARGS_EXTRA or [])]
    return [*base, *channel.chrome_args()]


def _is_up(channel: Channel) -> bool:
    try:
        with socket.create_connection((channel.host, channel.port), timeout=PROBE_TIMEOUT_S):
            return True
    except OSError:
        return False


class ChannelSchema(Schema):
    name: str
    label: str
    default: bool
    up: bool


@router.get("/channels", response=list[ChannelSchema], summary="Egress channels (RuLeaks)")
def list_channels(request: HttpRequest):
    """Channels a capture may go through. `up` — the proxy accepts a TCP connection (nothing is sent outside)."""
    channels, default = _registry()
    if not channels:
        return []
    with ThreadPoolExecutor(max_workers=min(8, len(channels))) as pool:
        up = list(pool.map(_is_up, channels))
    return [{"name": c.name, "label": c.label, "default": c.name == default, "up": is_up} for c, is_up in zip(channels, up, strict=True)]
