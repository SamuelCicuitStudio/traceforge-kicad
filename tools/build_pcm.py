"""Build a KiCad Plugin and Content Manager archive and submission metadata."""

from __future__ import annotations

import hashlib
import json
import re
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ICON = ROOT / "icons" / "traceforge-light-64.png"
METADATA = ROOT / "pcm" / "metadata.json"
RELEASE_BASE = "https://github.com/SamuelCicuitStudio/traceforge-kicad/releases/download"


def canonical_bytes(path):
    """Keep source archive bytes identical on Windows and Linux checkouts."""
    data = Path(path).read_bytes()
    if Path(path).suffix.lower() in {
        ".py",
        ".md",
        ".toml",
        ".json",
        ".yml",
        ".yaml",
        ".txt",
        ".ps1",
        ".sh",
    }:
        data = data.replace(b"\r\n", b"\n")
    return data


def files():
    """Map repository sources to their PCM archive paths."""
    paths = {
        "plugins/__init__.py": ROOT / "native_bridge" / "__init__.py",
        "resources/icon.png": ICON,
    }
    for name in (
        "traceforge_action.py",
        "traceforge_components.py",
        "highlight_net_chain_action.py",
        "signal_path_analyzer_action.py",
    ):
        paths[f"plugins/{name}"] = ROOT / name
    paths["plugins/register_schematic_components.py"] = ROOT / "tools/install_schematic_launcher.py"
    for source in (ROOT / "native_bridge").glob("*.py"):
        if source.name != "__init__.py":
            paths[f"plugins/{source.name}"] = source
    for source in (ROOT / "signal_path_analyzer").glob("*.py"):
        paths[f"plugins/signal_path_analyzer/{source.name}"] = source
    paths["plugins/signal_path_analyzer/component_schema.json"] = (
        ROOT / "signal_path_analyzer/component_schema.json"
    )
    paths["plugins/signal_path_analyzer/webview.html"] = ROOT / "signal_path_analyzer/webview.html"
    paths["plugins/signal_path_analyzer/traceforge-logo.png"] = (
        ROOT / "icons/traceforge-dark-48.png"
    )
    paths["plugins/signal_path_analyzer/traceforge-logo-light.png"] = (
        ROOT / "icons/traceforge-light-48.png"
    )
    for source in (ROOT / "signal_path_analyzer" / "manufacturing_resources").rglob("*"):
        if source.is_file() and "__pycache__" not in source.parts:
            relative = source.relative_to(ROOT / "signal_path_analyzer").as_posix()
            paths[f"plugins/signal_path_analyzer/{relative}"] = source
    for source in (ROOT / "icons").glob("*.png"):
        if source.name.endswith(("-24.png", "-48.png")):
            paths[f"plugins/icons/{source.name}"] = source
    if any(not source.is_file() or source.is_symlink() for source in paths.values()):
        raise ValueError("PCM package has a missing or symlinked source")
    return paths


def main(*, local_only=False, output=None):
    metadata = json.loads(METADATA.read_text(encoding="utf-8"))
    if len(metadata["versions"]) != 1:
        raise ValueError("Packaged PCM metadata must have exactly one version")
    version = metadata["versions"][0]["version"]
    project = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    match = re.search(r'^version = "([0-9]+\.[0-9]+\.[0-9]+)"$', project, re.MULTILINE)
    if not match or match.group(1) != version:
        raise ValueError("PCM metadata and project versions differ")
    runtime = (ROOT / "signal_path_analyzer" / "__init__.py").read_text(encoding="utf-8")
    runtime_match = re.search(r'^__version__ = "([0-9]+\.[0-9]+\.[0-9]+)"$', runtime, re.MULTILINE)
    if not runtime_match or runtime_match.group(1) != version:
        raise ValueError("PCM metadata and runtime versions differ")
    if "download_url" in metadata["versions"][0] or "download_sha256" in metadata["versions"][0]:
        raise ValueError("Download fields belong in submission metadata, not the archive")

    output = Path(output) if output is not None else ROOT / "dist"
    output.mkdir(parents=True, exist_ok=True)
    name = f"TraceForge-{version}-KiCad10-PCM.zip"
    archive = output / name
    paths = files()
    content = {"metadata.json": canonical_bytes(METADATA)}
    content.update({name: canonical_bytes(path) for name, path in paths.items()})
    manifest_prefix = "plugins/signal_path_analyzer/manufacturing_resources/"
    manifest = json.loads(content[manifest_prefix + "SOURCE-MANIFEST.json"])
    for relative, expected in manifest["sha256"].items():
        if hashlib.sha256(content[manifest_prefix + relative]).hexdigest() != expected:
            raise ValueError(
                "Bundled exporter checksum differs from canonical package bytes: " + relative
            )
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
        for member, data in sorted(content.items()):
            info = zipfile.ZipInfo(member, date_time=(2026, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            bundle.writestr(info, data)
    with zipfile.ZipFile(archive) as bundle:
        if bundle.testzip() or set(bundle.namelist()) != set(content):
            raise ValueError("PCM archive failed integrity or allowlist validation")
        install_size = sum(entry.file_size for entry in bundle.infolist())

    if local_only:
        print(f"Built local-only {name}: {len(content)} files, {archive.stat().st_size} bytes")
        print(f"SHA256 {hashlib.sha256(archive.read_bytes()).hexdigest()}")
        return archive

    submission = json.loads(METADATA.read_text(encoding="utf-8"))
    release = submission["versions"][0]
    release.update(
        download_url=f"{RELEASE_BASE}/v{version}/{name}",
        download_sha256=hashlib.sha256(archive.read_bytes()).hexdigest(),
        download_size=archive.stat().st_size,
        install_size=install_size,
    )
    package_dir = output / "pcm-submission" / submission["identifier"]
    package_dir.mkdir(parents=True, exist_ok=True)
    (package_dir / "metadata.json").write_text(
        json.dumps(submission, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    (package_dir / "icon.png").write_bytes(ICON.read_bytes())
    print(f"Built {name}: {len(content)} files, {archive.stat().st_size} bytes")
    print(f"SHA256 {release['download_sha256']}")
    return archive


if __name__ == "__main__":
    import sys

    if sys.argv[1:] not in ([], ["--local-only"]):
        raise SystemExit("Usage: build_pcm.py [--local-only]")
    main(local_only="--local-only" in sys.argv[1:])
