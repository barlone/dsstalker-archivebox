"""RuLeaks: fork-specific guarantees of the capture service (docs/ARCHITECTURE.md §3, §5)."""

import pytest
from django.utils import timezone

from .conftest import api_client_request, init_archive

pytestmark = pytest.mark.django_db(transaction=True)

LEAKING_PLUGINS = ("archivedotorg", "twocaptcha", "tlsnotary", "claudechrome", "claudecode", "opencode", "googledrive")


@pytest.fixture
def archivebox_db(initialized_archive):
    from archivebox.tests.test_orm_helpers import use_archivebox_db

    with use_archivebox_db(initialized_archive):
        yield initialized_archive


def test_capture_catalog_drops_forbidden_plugins_and_their_dependents():
    from archivebox.plugins.discovery import get_capture_plugin_catalog, get_plugin_catalog, is_forbidden_plugin

    full = get_plugin_catalog()
    capture = get_capture_plugin_catalog()

    for name in LEAKING_PLUGINS:
        assert name in full
        assert name not in capture
    # claudecodecleanup / importers_browser require a forbidden plugin
    for name, plugin in full.items():
        if any(is_forbidden_plugin(dep) for dep in plugin.config.required_plugins):
            assert name not in capture
    # the base capture set stays available
    for name in ("chrome", "title", "favicon", "headers", "redirects", "singlefile", "screenshot", "pdf", "chrome_mhtml", "hashes"):
        assert name in capture


def test_capture_hooks_never_include_forbidden_plugins_even_when_requested():
    from archivebox.plugins.discovery import get_capture_plugin_catalog

    for event_name in ("CrawlSetup", "Snapshot"):
        hooks = get_capture_plugin_catalog().hooks(event_name, names=[*LEAKING_PLUGINS, "title"])
        plugin_names = {plugin.name for plugin, _hook in hooks}
        assert not plugin_names.intersection(LEAKING_PLUGINS)
    snapshot_plugins = {plugin.name for plugin, _hook in get_capture_plugin_catalog().hooks("Snapshot", names=["title"])}
    assert "title" in snapshot_plugins


def test_explicit_crawl_plugin_list_cannot_enable_forbidden_plugin(archivebox_db):
    from django.contrib.auth import get_user_model

    from archivebox.config.common import ArchiveBoxConfig, get_config
    from archivebox.crawls.models import Crawl

    user = get_user_model().objects.create_superuser(username="ruleaks-forbidden", email="f@example.com", password="testpassword")
    crawl = Crawl(
        urls="https://example.com/ruleaks-forbidden",
        created_by=user,
        config={"PLUGINS": "archivedotorg,twocaptcha,title"},
        status=Crawl.StatusChoices.QUEUED,
        retry_at=timezone.now(),
    )
    crawl.save()

    config = get_config(crawl=crawl, include_machine=False, base_config=ArchiveBoxConfig())
    assert config.ARCHIVEDOTORG_ENABLED is False
    assert config.TWOCAPTCHA_ENABLED is False
    assert config.TITLE_ENABLED is True


def test_default_and_explicit_enable_flags_cannot_turn_forbidden_plugin_on():
    from archivebox.config.common import ArchiveBoxConfig

    # twocaptcha is enabled by default upstream; archivedotorg is turned on explicitly here
    config = ArchiveBoxConfig(ARCHIVEDOTORG_ENABLED=True)
    assert config.ARCHIVEDOTORG_ENABLED is False
    assert config.TWOCAPTCHA_ENABLED is False


def test_api_cli_add_rejects_forbidden_plugins(client, tmp_path, api_headers):
    from archivebox.crawls.models import Crawl

    init_archive(tmp_path)
    response = api_client_request(
        client,
        "post",
        "/api/v1/cli/add",
        payload={
            "urls": ["https://example.com/ruleaks-forbidden-api"],
            "depth": 0,
            "plugins": "title,archivedotorg",
            "index_only": True,
        },
        headers=api_headers,
    )

    assert response.status_code == 422, response.content
    assert "archivedotorg" in response.content.decode()
    assert not Crawl.objects.exists()


def test_snapshot_api_reports_absolute_output_dir(client, api_admin_user, api_headers):
    """RuLeaks: dsStalker reads capture files from disk; archive_path is a URL path, output_dir is the real one."""
    from pathlib import Path

    from archivebox.config.constants import CONSTANTS
    from archivebox.core.models import Snapshot
    from archivebox.crawls.models import Crawl

    crawl = Crawl.objects.create(urls="https://example.com/ruleaks-output-dir", created_by=api_admin_user)
    snapshot = Snapshot.objects.create(url="https://example.com/ruleaks-output-dir", crawl=crawl)

    detail = client.get(f"/api/v1/core/snapshot/{snapshot.id}", **api_headers)
    listing = client.get("/api/v1/core/snapshots", {"crawl_id": str(crawl.id)}, **api_headers)

    assert detail.status_code == 200, detail.content
    assert listing.status_code == 200, listing.content
    output_dir = detail.json()["output_dir"]
    assert listing.json()["items"][0]["output_dir"] == output_dir
    assert output_dir == str(snapshot.output_dir)
    assert Path(output_dir).is_absolute()
    assert Path(output_dir).is_relative_to(CONSTANTS.ARCHIVE_DIR)
    assert Path(output_dir).name == snapshot.id.hex


def test_crawl_delete_removes_snapshot_files_crawl_dir_and_rows(client, api_admin_user, api_headers):
    """RuLeaks: dsStalker deletes the whole crawl, so no target URL, files or logs stay on the server."""
    from pathlib import Path

    from archivebox.core.models import ArchiveResult, Snapshot
    from archivebox.crawls.models import Crawl

    url = "https://example.com/ruleaks-crawl-delete"
    crawl = Crawl.objects.create(urls=url, created_by=api_admin_user)
    snapshot = Snapshot.objects.create(url=url, crawl=crawl)
    ArchiveResult.objects.create(snapshot=snapshot, plugin="title", status="succeeded")
    snapshot_dir = Path(snapshot.output_dir)
    crawl_dir = Path(crawl.output_dir)
    (snapshot_dir / "title").mkdir(parents=True)
    (snapshot_dir / "title" / "title.txt").write_text("captured", encoding="utf-8")
    crawl_dir.mkdir(parents=True, exist_ok=True)
    (crawl_dir / "crawl.log").write_text(url, encoding="utf-8")

    response = client.delete(f"/api/v1/crawls/crawl/{crawl.id}", **api_headers)

    assert response.status_code == 200, response.content
    assert response.json()["deleted_snapshots"] == 1
    assert not Crawl.objects.filter(id=crawl.id).exists()
    assert not Snapshot.objects.filter(id=snapshot.id).exists()
    assert not ArchiveResult.objects.filter(snapshot_id=snapshot.id).exists()
    assert not snapshot_dir.exists()
    assert not crawl_dir.exists()


def test_crawl_delete_prunes_empty_date_and_domain_dirs(client, api_admin_user, api_headers):
    """RuLeaks: empty users/<user>/{snapshots,crawls}/<date>/<domain>/ dirs would keep a dated list of target domains."""
    from pathlib import Path

    from archivebox.config.constants import CONSTANTS
    from archivebox.core.models import Snapshot
    from archivebox.crawls.models import Crawl

    def capture(url):
        crawl = Crawl.objects.create(urls=url, created_by=api_admin_user)
        snapshot = Snapshot.objects.create(url=url, crawl=crawl)
        (Path(snapshot.output_dir) / "title").mkdir(parents=True)
        (Path(snapshot.output_dir) / "title" / "title.txt").write_text("captured", encoding="utf-8")
        Path(crawl.output_dir).mkdir(parents=True, exist_ok=True)
        (Path(crawl.output_dir) / "crawl.log").write_text(url, encoding="utf-8")
        return crawl, Path(snapshot.output_dir), Path(crawl.output_dir)

    gone_crawl, gone_snapshot_dir, gone_crawl_dir = capture("https://ruleaks-gone.example/page")
    kept_crawl, kept_snapshot_dir, kept_crawl_dir = capture("https://ruleaks-kept.example/page")
    user_dir = CONSTANTS.USERS_DIR / api_admin_user.username
    for output_dir, kind in ((gone_snapshot_dir, "snapshots"), (gone_crawl_dir, "crawls")):
        # users/<user>/<kind>/<date>/<domain>/<id>
        assert output_dir.relative_to(user_dir).parts[0] == kind
        assert output_dir.parent.name == "ruleaks-gone.example"

    response = client.delete(f"/api/v1/crawls/crawl/{gone_crawl.id}", **api_headers)
    assert response.status_code == 200, response.content

    for gone_dir, kept_dir in ((gone_snapshot_dir, kept_snapshot_dir), (gone_crawl_dir, kept_crawl_dir)):
        assert not gone_dir.parent.exists()  # domain dir of the deleted crawl
        assert gone_dir.parent.parent.is_dir()  # date dir still holds the other domain
        assert kept_dir.is_dir()

    response = client.delete(f"/api/v1/crawls/crawl/{kept_crawl.id}", **api_headers)
    assert response.status_code == 200, response.content

    for kind, output_dir in (("snapshots", kept_snapshot_dir), ("crawls", kept_crawl_dir)):
        assert not output_dir.parent.parent.exists()  # date dir
        assert (user_dir / kind).is_dir()  # the per-user root stays
        assert list((user_dir / kind).iterdir()) == []


def test_seal_gives_moved_in_outputs_the_setgid_group_of_the_snapshot_dir(api_admin_user, tmp_path):
    """RuLeaks: archivewebpage renames its WACZ in from Chrome's runtime downloads dir, so the file keeps the service's
    own group instead of inheriting the reader group (archivebox-read) from the setgid snapshot dir: dsStalker got
    EACCES on archivewebpage.wacz while the PDF, written in place, was readable."""
    import os
    import stat
    from pathlib import Path

    from archivebox.core.models import Snapshot
    from archivebox.crawls.models import Crawl

    own_gid = os.getegid()
    other_gids = [1] if os.geteuid() == 0 else [gid for gid in os.getgroups() if gid != own_gid]
    assert other_gids, "needs a supplementary group to stand in for archivebox-read"
    reader_gid = other_gids[0]

    def capture(url, *, setgid):
        crawl = Crawl.objects.create(urls=url, created_by=api_admin_user)
        snapshot = Snapshot.objects.create(url=url, crawl=crawl)
        snapshot_dir = Path(snapshot.output_dir)
        snapshot_dir.mkdir(parents=True)
        os.chown(snapshot_dir, -1, reader_gid)
        os.chmod(snapshot_dir, 0o2750 if setgid else 0o750)
        (snapshot_dir / "archivewebpage").mkdir()
        # Chrome writes the download outside the snapshot dir; the hook then renames it in.
        downloads = tmp_path / f"chrome_downloads-{snapshot.id}"
        downloads.mkdir()
        download = downloads / "archivewebpage-1-2.wacz"
        download.write_bytes(b"PK\x03\x04wacz")
        os.chmod(download, 0o600)
        wacz = snapshot_dir / "archivewebpage" / "archivewebpage.wacz"
        os.rename(download, wacz)
        # .persona links to the local runtime copy (Chrome profile): it must not be followed.
        runtime = tmp_path / f"persona-{snapshot.id}"
        runtime.mkdir()
        (runtime / "Cookies").write_bytes(b"secret")
        os.chmod(runtime / "Cookies", 0o600)
        (snapshot_dir / ".persona").symlink_to(runtime, target_is_directory=True)
        return snapshot, wacz, runtime / "Cookies"

    snapshot, wacz, cookies = capture("https://ruleaks-wacz.example/page", setgid=True)
    assert wacz.stat().st_gid == own_gid  # the bug: rename keeps the creator's group

    snapshot.finalize_output_metadata()

    assert wacz.stat().st_gid == reader_gid
    assert wacz.stat().st_mode & stat.S_IRGRP
    plugin_dir = wacz.parent.stat()
    assert plugin_dir.st_gid == reader_gid and plugin_dir.st_mode & stat.S_ISGID
    assert cookies.stat().st_gid == own_gid and stat.S_IMODE(cookies.stat().st_mode) == 0o600

    # Upstream layout (no setgid on the snapshot dir): nothing is regrouped or widened.
    plain_snapshot, plain_wacz, _ = capture("https://ruleaks-plain.example/page", setgid=False)
    plain_snapshot.finalize_output_metadata()
    assert plain_wacz.stat().st_gid == own_gid and stat.S_IMODE(plain_wacz.stat().st_mode) == 0o600


@pytest.mark.timeout(240)
def test_api_cli_add_enforces_deployment_plugin_allowlist(tmp_path):
    """RuLeaks: with RULEAKS_API_ALLOWED_PLUGINS set, only WACZ/PDF and their helpers can be requested."""
    from .conftest import cli_env, create_admin_and_token, get_free_port, live_api_request, start_archivebox_server, stop_archivebox_process
    from archivebox.crawls.models import Crawl
    from archivebox.tests.test_orm_helpers import use_archivebox_db

    init_archive(tmp_path)
    port = get_free_port()
    env = cli_env(port=port, server=True, RULEAKS_API_ALLOWED_PLUGINS="chrome,archivewebpage,pdf,pdfcompress,title")
    token = create_admin_and_token(tmp_path)
    server = start_archivebox_server(tmp_path, env=env, port=port, log_name="ruleaks-allowlist.log")
    try:

        def add(plugins: str):
            return live_api_request(
                port,
                "post",
                "/api/v1/cli/add",
                api_token=token,
                json={"urls": ["https://example.com/ruleaks-allowlist"], "plugins": plugins, "index_only": True},
            )

        singlefile = add("archivewebpage,singlefile")
        empty = add("")
        allowed = add("archivewebpage,PDF,pdfcompress,title")
    finally:
        stop_archivebox_process(server)

    assert singlefile.status_code == 422, singlefile.text
    assert "singlefile" in singlefile.text
    assert empty.status_code == 422, empty.text
    assert "plugins is required" in empty.text
    assert allowed.status_code == 200, allowed.text
    with use_archivebox_db(tmp_path):
        assert Crawl.objects.count() == 1
        assert Crawl.objects.get().config["PLUGINS"] == "archivewebpage,PDF,pdfcompress,title"
    # RuLeaks: the fork build is the first line of the service log
    from archivebox.config.version import get_RULEAKS_VERSION_LINE

    assert f"[i] {get_RULEAKS_VERSION_LINE()}\n" in server.log_path.read_text()


def _write_uncompressed_pdf(path, pages=3):
    """A valid PDF whose content streams are large, repetitive and stored without compression (like a raw print)."""
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>"]
    kids = " ".join(f"{3 + 2 * i} 0 R" for i in range(pages))
    objects.append(f"<< /Type /Pages /Kids [{kids}] /Count {pages} >>".encode())
    for i in range(pages):
        objects.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents {4 + 2 * i} 0 R >>".encode())
        body = b"".join(f"{x} {y} 10 10 re f\n".encode() for x in range(0, 590, 12) for y in range(0, 840, 12))
        objects.append(b"<< /Length %d >>\nstream\n" % len(body) + body + b"\nendstream")
    out = bytearray(b"%PDF-1.7\n")
    offsets = []
    for number, obj in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + obj + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref)
    path.write_bytes(bytes(out))


def _run_pdfcompress_hook(snap_dir, **env_overrides):
    import json
    import os
    import subprocess
    import sys

    from archivebox.plugins.discovery import get_capture_plugin_catalog

    (hook,) = [
        hook for _plugin, hook in get_capture_plugin_catalog().hooks("Snapshot", names=["pdfcompress"]) if hook.plugin_name == "pdfcompress"
    ]
    env = {**os.environ, "SNAP_DIR": str(snap_dir), **env_overrides}
    # the hook's shebang runs `abxpkg` from the venv, as the runner does
    env["PATH"] = os.pathsep.join([os.path.dirname(sys.executable), env.get("PATH", "")])
    result = subprocess.run(
        [str(hook.path), "--url=https://example.com/ruleaks-pdf"], cwd=snap_dir, env=env, capture_output=True, text=True, timeout=120
    )
    records = [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]
    return result, [record for record in records if record.get("type") == "ArchiveResult"]


def test_pdfcompress_is_a_capture_plugin_that_runs_after_pdf():
    from archivebox.plugins.discovery import RULEAKS_PLUGINS_DIR, get_capture_plugin_catalog

    catalog = get_capture_plugin_catalog()
    assert catalog["pdfcompress"].path.is_relative_to(RULEAKS_PLUGINS_DIR)
    # requesting pdfcompress alone pulls in pdf and chrome
    assert {"pdfcompress", "pdf", "chrome"} <= set(catalog.select(["pdfcompress"]))
    hook_plugins = [hook.plugin_name for _plugin, hook in catalog.hooks("Snapshot", names=["pdf", "pdfcompress"])]
    assert hook_plugins.index("pdf") < hook_plugins.index("pdfcompress")


def test_pdfcompress_hook_recompresses_pdf_with_qpdf(tmp_path):
    import shutil
    import subprocess

    qpdf = shutil.which("qpdf")
    assert qpdf, "qpdf must be installed (apt install qpdf, docs/DEPLOY.md step 1)"
    source = tmp_path / "pdf" / "output.pdf"
    source.parent.mkdir()
    _write_uncompressed_pdf(source)
    original = source.read_bytes()

    result, records = _run_pdfcompress_hook(tmp_path)

    assert result.returncode == 0, result.stderr
    assert [record["status"] for record in records] == ["succeeded"]
    output = tmp_path / "pdfcompress" / "output.pdf"
    assert 0 < output.stat().st_size < len(original) // 2
    assert f"{len(original)} -> {output.stat().st_size} bytes" in records[0]["output_str"]
    assert source.read_bytes() == original
    check = subprocess.run([qpdf, "--check", str(output)], capture_output=True, text=True)
    assert check.returncode == 0, check.stdout + check.stderr
    pages = subprocess.run([qpdf, "--show-npages", str(output)], capture_output=True, text=True)
    assert pages.stdout.strip() == "3"
    assert not list(output.parent.glob(".*.tmp"))


def test_pdfcompress_hook_skips_without_pdf_or_when_disabled(tmp_path):
    result, records = _run_pdfcompress_hook(tmp_path)
    assert result.returncode == 0, result.stderr
    assert [record["status"] for record in records] == ["skipped"]
    assert not (tmp_path / "pdfcompress" / "output.pdf").exists()

    source = tmp_path / "pdf" / "output.pdf"
    source.parent.mkdir()
    _write_uncompressed_pdf(source)
    result, records = _run_pdfcompress_hook(tmp_path, PDFCOMPRESS_ENABLED="False")
    assert result.returncode == 0, result.stderr
    assert [(record["status"], record["output_str"]) for record in records] == [("skipped", "PDFCOMPRESS_ENABLED=False")]
    assert not (tmp_path / "pdfcompress" / "output.pdf").exists()


def test_version_line_names_the_checked_out_commit_and_capture_packages(tmp_path):
    import importlib.metadata
    import subprocess

    from archivebox.config.version import PACKAGE_DIR, VERSION, get_RULEAKS_VERSION_LINE

    head = subprocess.run(
        ["git", "-C", str(PACKAGE_DIR.parent), "rev-parse", "HEAD"], cwd=tmp_path, capture_output=True, text=True, check=True
    ).stdout.strip()
    line = get_RULEAKS_VERSION_LINE()

    assert line.startswith(f"RuLeaks.ArchiveBox commit {head[:12]} (ArchiveBox {VERSION}, ")
    for distribution in ("abx-plugins", "abx-dl", "abxpkg"):
        assert f"{distribution} {importlib.metadata.version(distribution)}" in line
