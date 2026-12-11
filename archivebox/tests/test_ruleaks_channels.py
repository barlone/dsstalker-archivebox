"""RuLeaks: egress channels — the exit a capture's Chrome goes through (docs/ARCHITECTURE.md §6, «Каналы выхода»)."""

import json
import socket

import pytest

from .conftest import api_client_request, init_archive

pytestmark = pytest.mark.django_db(transaction=True)


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.mark.timeout(240)
def test_channels_registry_endpoint_and_per_capture_proxy(tmp_path):
    """Channels come from RULEAKS_CHANNELS; cli/add puts the chosen channel's proxy into the crawl's Chrome args."""
    from .conftest import cli_env, create_admin_and_token, get_free_port, live_api_request, start_archivebox_server, stop_archivebox_process
    from archivebox.config.common import get_config
    from archivebox.crawls.models import Crawl
    from archivebox.tests.test_orm_helpers import use_archivebox_db

    # A real listening proxy port for the «up» channel, a closed one for the «down» channel.
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    up_port = listener.getsockname()[1]
    down_port = _free_port()
    channels = {
        "bg-sofia": {"label": "Болгария (София)", "proxy": f"socks5://127.0.0.1:{up_port}"},
        "dead": {"label": "Выключенный узел", "proxy": f"socks5://127.0.0.1:{down_port}"},
    }

    init_archive(tmp_path)
    port = get_free_port()
    env = cli_env(port=port, server=True, RULEAKS_CHANNELS=json.dumps(channels), RULEAKS_DEFAULT_CHANNEL="bg-sofia")
    token = create_admin_and_token(tmp_path)
    server = start_archivebox_server(tmp_path, env=env, port=port, log_name="ruleaks-channels.log")
    try:
        listing = live_api_request(port, "get", "/api/v1/ruleaks/channels", api_token=token)
        anonymous = live_api_request(port, "get", "/api/v1/ruleaks/channels", api_token="not-a-token")

        def add(url: str, **extra):
            return live_api_request(
                port,
                "post",
                "/api/v1/cli/add",
                api_token=token,
                json={"urls": [url], "plugins": "archivewebpage", "index_only": True, **extra},
            )

        chosen = add("https://example.com/ruleaks-channel-chosen", channel="dead")
        default = add("https://example.com/ruleaks-channel-default")
        unknown = add("https://example.com/ruleaks-channel-unknown", channel="nowhere")
    finally:
        stop_archivebox_process(server)
        listener.close()

    assert listing.status_code == 200, listing.text
    assert listing.json() == [
        {"name": "bg-sofia", "label": "Болгария (София)", "default": True, "up": True},
        {"name": "dead", "label": "Выключенный узел", "default": False, "up": False},
    ]
    assert "127.0.0.1" not in listing.text  # proxy addresses stay on the server
    assert anonymous.status_code in (401, 403), anonymous.text  # a wrong token sees nothing

    assert unknown.status_code == 422, unknown.text
    assert "nowhere" in unknown.text
    assert chosen.status_code == 200, chosen.text
    assert default.status_code == 200, default.text

    with use_archivebox_db(tmp_path):
        assert Crawl.objects.count() == 2
        chosen_crawl = Crawl.objects.get(id=chosen.json()["result"]["crawl_id"])
        default_crawl = Crawl.objects.get(id=default.json()["result"]["crawl_id"])
        for crawl, proxy_port in ((chosen_crawl, down_port), (default_crawl, up_port)):
            expected = [
                f"--proxy-server=socks5://127.0.0.1:{proxy_port}",
                "--proxy-bypass-list=<-loopback>",
                "--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 127.0.0.1",
                "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
            ]
            assert crawl.config["CHROME_ARGS_EXTRA"] == expected
            # What the Chrome launch hook receives for this crawl.
            assert list(get_config(crawl=crawl).CHROME_ARGS_EXTRA) == expected


def test_channel_is_refused_when_no_channels_are_configured(client, tmp_path, api_headers):
    """Without RULEAKS_CHANNELS nothing changes for old clients, and a channel request is not silently ignored."""
    from archivebox.crawls.models import Crawl

    init_archive(tmp_path)

    def add(**extra):
        return api_client_request(
            client,
            "post",
            "/api/v1/cli/add",
            payload={"urls": ["https://example.com/ruleaks-no-channels"], "plugins": "title", "index_only": True, **extra},
            headers=api_headers,
        )

    with_channel = add(channel="bg-sofia")
    without = add()
    listing = client.get("/api/v1/ruleaks/channels", **api_headers)

    assert with_channel.status_code == 422, with_channel.content
    assert "not configured" in with_channel.content.decode()
    assert without.status_code == 200, without.content
    assert not any("--proxy-server" in str(arg) for arg in Crawl.objects.get().config.get("CHROME_ARGS_EXTRA") or [])
    assert listing.status_code == 200, listing.content
    assert listing.json() == []


@pytest.mark.parametrize(
    ("channels", "default", "error"),
    [
        ('{"bg": {"label": "BG", "proxy": "socks5://exit.example:1080"}}', "", "socks5://<ip>:<port>"),
        ('{"bg": {"label": "BG", "proxy": "http://10.77.0.2:3128"}}', "", "socks5://<ip>:<port>"),
        ('{"bg": {"label": "BG", "proxy": "socks5://10.77.0.2"}}', "", "port is required"),
        ('{"BG Sofia": {"label": "BG", "proxy": "socks5://10.77.0.2:1080"}}', "", "lowercase"),
        ('{"bg": {"label": "BG", "proxy": "socks5://10.77.0.2:1080"}}', "nl", "RULEAKS_DEFAULT_CHANNEL"),
        ("not json", "", "not valid JSON"),
    ],
)
def test_channel_registry_rejects_what_would_leak_or_mislead(channels, default, error):
    """A proxy given by host name would need DNS the archivebox user does not have; anything but SOCKS5 would not
    carry Chrome's name resolution to the exit node."""
    from archivebox.api.v1_ruleaks import ChannelConfigError, load_channels
    from archivebox.config.common import get_config

    config = get_config(
        include_machine=False,
        resolve_plugins=False,
        overrides={"RULEAKS_CHANNELS": channels, "RULEAKS_DEFAULT_CHANNEL": default},
    )
    with pytest.raises(ChannelConfigError, match=error.replace("(", r"\(")):
        load_channels(config)


def test_channel_registry_accepts_ipv6_proxy():
    from archivebox.api.v1_ruleaks import load_channels
    from archivebox.config.common import get_config

    config = get_config(
        include_machine=False,
        resolve_plugins=False,
        overrides={"RULEAKS_CHANNELS": '{"v6": {"label": "V6", "proxy": "socks5://[fd77::2]:1080"}}', "RULEAKS_DEFAULT_CHANNEL": "v6"},
    )
    channels, default = load_channels(config)
    assert default == "v6"
    assert channels[0].chrome_args()[0] == "--proxy-server=socks5://[fd77::2]:1080"


class _Socks5Recorder:
    """A real SOCKS5 proxy (no auth, CONNECT only) that records each target and relays to 127.0.0.1 only."""

    def __init__(self):
        import threading

        self.targets: list[tuple[str, int]] = []
        self._server = socket.socket()
        self._server.bind(("127.0.0.1", 0))
        self._server.listen(32)
        self.port = self._server.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def close(self):
        self._server.close()

    def _accept(self):
        import threading

        while True:
            try:
                conn, _ = self._server.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    @staticmethod
    def _recv(conn, size: int) -> bytes:
        data = b""
        while len(data) < size:
            chunk = conn.recv(size - len(data))
            if not chunk:
                raise ConnectionError("client closed")
            data += chunk
        return data

    def _handle(self, conn):
        import ipaddress
        import threading

        try:
            _version, methods = self._recv(conn, 2)
            self._recv(conn, methods)
            conn.sendall(b"\x05\x00")
            _version, command, _reserved, address_type = self._recv(conn, 4)
            if address_type == 1:
                host = str(ipaddress.IPv4Address(self._recv(conn, 4)))
            elif address_type == 3:
                host = self._recv(conn, self._recv(conn, 1)[0]).decode()
            else:
                host = str(ipaddress.IPv6Address(self._recv(conn, 16)))
            port = int.from_bytes(self._recv(conn, 2), "big")
            self.targets.append((host, port))
            if command != 1 or host != "127.0.0.1":  # keep the test offline: only the local test site is relayed
                conn.sendall(b"\x05\x02\x00\x01" + bytes(6))
                conn.close()
                return
            upstream = socket.create_connection((host, port), timeout=10)
            conn.sendall(b"\x05\x00\x00\x01" + bytes(6))
        except (OSError, ValueError, ConnectionError):
            conn.close()
            return

        def pipe(src, dst):
            try:
                while chunk := src.recv(65536):
                    dst.sendall(chunk)
            except OSError:
                pass
            finally:
                for sock in (src, dst):
                    try:
                        sock.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass

        threading.Thread(target=pipe, args=(upstream, conn), daemon=True).start()
        pipe(conn, upstream)


@pytest.mark.timeout(900)
def test_capture_goes_through_the_channel_proxy_and_fails_without_it(tmp_path, recursive_test_site):
    """The chosen channel's proxy reaches the crawl's Chrome: the page is fetched through it, and with the channel's
    proxy down the page is not captured at all (it does not silently go out directly)."""
    import time
    from pathlib import Path

    from .conftest import (
        cli_env,
        create_admin_and_token,
        get_free_port,
        live_api_request,
        resolve_abxpkg_chrome_env,
        run_archivebox_cmd,
        start_archivebox_server,
        stop_archivebox_process,
    )
    from archivebox.core.models import Snapshot
    from archivebox.tests.test_orm_helpers import use_archivebox_db

    proxy = _Socks5Recorder()
    channels = {
        "via-proxy": {"label": "Test exit", "proxy": f"socks5://127.0.0.1:{proxy.port}"},
        "dead": {"label": "Down exit", "proxy": f"socks5://127.0.0.1:{_free_port()}"},
    }
    site_port = int(recursive_test_site["base_url"].rsplit(":", 1)[1])

    init_archive(tmp_path)
    port = get_free_port()
    env = cli_env(port=port, server=True, RULEAKS_CHANNELS=json.dumps(channels), RULEAKS_DEFAULT_CHANNEL="via-proxy")
    env["CHROME_ISOLATION"] = "snapshot"
    env["ABXPKG_LIB_DIR"] = str(tmp_path / "lib")
    install = run_archivebox_cmd(["install", "chrome"], cwd=tmp_path, env=env, timeout=600)
    assert install.returncode == 0, install.stderr or install.stdout
    env.update(resolve_abxpkg_chrome_env(Path(env["ABXPKG_LIB_DIR"]), env))
    token = create_admin_and_token(tmp_path)
    server = start_archivebox_server(tmp_path, env=env, port=port, log_name="ruleaks-channel-capture.log")

    def capture(url: str, channel: str) -> dict:
        added = live_api_request(
            port,
            "post",
            "/api/v1/cli/add",
            api_token=token,
            json={"urls": [url], "plugins": "chrome,title", "channel": channel},
        )
        assert added.status_code == 200, added.text
        crawl_id = added.json()["result"]["crawl_id"]
        deadline = time.monotonic() + 240
        while time.monotonic() < deadline:
            items = live_api_request(port, "get", "/api/v1/core/snapshots", api_token=token, params={"crawl_id": crawl_id}).json()["items"]
            if items and items[0]["status"] not in ("queued", "started"):
                return items[0]
            time.sleep(1)
        raise AssertionError(f"capture on channel {channel} did not finish")

    try:
        via_proxy = capture(recursive_test_site["root_url"], "via-proxy")
        through_proxy = list(proxy.targets)
        # Same page (it has a <title>), a new snapshot: only the channel differs.
        dead = capture(f"{recursive_test_site['root_url']}#dead-channel", "dead")
    finally:
        stop_archivebox_process(server)
        proxy.close()

    assert ("127.0.0.1", site_port) in through_proxy, through_proxy
    assert len(proxy.targets) == len(through_proxy)  # the dead channel's capture did not use another proxy either
    with use_archivebox_db(tmp_path):
        assert "Root" in (Snapshot.objects.get(id=via_proxy["id"]).resolved_title or "")
        assert not (Snapshot.objects.get(id=dead["id"]).resolved_title or "")
