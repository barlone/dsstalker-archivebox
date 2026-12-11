#!/usr/bin/env -S abxpkg run --script --deps-from=./config.json:required_binaries python3
# /// script
# requires-python = ">=3.12"
# ///
#
# RuLeaks: recompress the pdf plugin's output with qpdf (docs/ARCHITECTURE.md §5).
# Reads <snapshot>/pdf/output.pdf (hook 52, snapshot hooks run serially) and writes <snapshot>/pdfcompress/output.pdf;
# the original stays untouched. Lossless by default (flate streams recompressed at level 9, object streams);
# PDFCOMPRESS_OPTIMIZE_IMAGES=True adds qpdf --optimize-images (lossy JPEG). If qpdf does not make the file
# smaller, the output is a byte copy of the original, so a succeeded result always has output.pdf.
#
# Usage:
#     ./on_Snapshot__53_pdfcompress.py --url=<url> > events.jsonl

import os
import shutil
import subprocess
import sys
from pathlib import Path

import click

from abx_plugins.plugins.base.utils import emit_archive_result_record, load_config

PLUGIN_DIR = Path(__file__).resolve().parent.name
CONFIG = load_config()
SNAP_DIR = Path(CONFIG.SNAP_DIR or ".").resolve()
OUTPUT_DIR = SNAP_DIR / PLUGIN_DIR
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
os.chdir(OUTPUT_DIR)

INPUT_FILE = SNAP_DIR / "pdf" / "output.pdf"
OUTPUT_FILE = OUTPUT_DIR / "output.pdf"
# qpdf exit codes: 0 — ok, 3 — warnings, output written; anything else — failure
QPDF_OK_CODES = (0, 3)


def qpdf_command(source: Path, target: Path) -> list[str]:
    cmd = [
        CONFIG.QPDF_BINARY or "qpdf",
        "--compress-streams=y",
        "--recompress-flate",
        "--compression-level=9",
        "--object-streams=generate",
    ]
    if CONFIG.PDFCOMPRESS_OPTIMIZE_IMAGES:
        cmd.append("--optimize-images")
    return [*cmd, str(source), str(target)]


def recompress(source: Path, target: Path, timeout: int) -> tuple[int, int]:
    temp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    temp.unlink(missing_ok=True)
    try:
        result = subprocess.run(qpdf_command(source, temp), capture_output=True, text=True, timeout=timeout)
        if result.stderr.strip():
            print(result.stderr.strip(), file=sys.stderr, flush=True)
        if result.returncode not in QPDF_OK_CODES or not temp.is_file() or temp.stat().st_size == 0:
            raise RuntimeError(f"qpdf exited with {result.returncode}: {result.stderr.strip()[-500:]}")
        before = source.stat().st_size
        if temp.stat().st_size >= before:
            shutil.copyfile(source, temp)
        os.replace(temp, target)
        return before, target.stat().st_size
    finally:
        temp.unlink(missing_ok=True)


@click.command(context_settings={"ignore_unknown_options": True, "allow_extra_args": True})
@click.option("--url", required=True, help="URL being archived")
def main(url: str):
    OUTPUT_FILE.unlink(missing_ok=True)
    if not CONFIG.PDFCOMPRESS_ENABLED:
        emit_archive_result_record("skipped", "PDFCOMPRESS_ENABLED=False")
        sys.exit(0)
    if not INPUT_FILE.is_file() or INPUT_FILE.stat().st_size == 0:
        emit_archive_result_record("skipped", "no pdf/output.pdf to recompress")
        sys.exit(0)

    try:
        before, after = recompress(INPUT_FILE, OUTPUT_FILE, int(CONFIG.PDFCOMPRESS_TIMEOUT))
    except Exception as error:
        output_str = f"{type(error).__name__}: {error}"
        click.echo(f"Error: {output_str}", err=True)
        emit_archive_result_record("failed", output_str)
        sys.exit(1)

    saved = 100 * (before - after) / before
    emit_archive_result_record("succeeded", f"{before} -> {after} bytes (-{saved:.0f}%)")
    sys.exit(0)


if __name__ == "__main__":
    main()
