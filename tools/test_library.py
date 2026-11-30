#!/usr/bin/env python3
"""Run the packaged native contract suites in an isolated ESP-OS-shaped tree."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tempfile
from urllib.parse import unquote


PACKAGE = Path(__file__).resolve().parents[1]
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".venv", "venv", ".vs", ".pio", "CMakeFiles", "managed_components", ".creator", ".espos"}


def relpath(value: str) -> Path:
    path = PurePosixPath(value.replace("\\", "/"))
    if path.is_absolute() or ".." in path.parts or (path.parts and ":" in path.parts[0]):
        raise ValueError("Package metadata contains an invalid relative path")
    return Path(*path.parts)


def ignore_files(directory: str, names: list[str]) -> list[str]:
    return [name for name in names if name in SKIP_DIRS or name == "CMakeCache.txt"
            or ((Path(directory) / name).is_dir() and re.match(r"^(?:build(?:[-_].*)?|cmake-build-.*)$", name, re.I))
            or name in {".env", "id_rsa", "id_ed25519", "credentials", "credentials.json", "secrets.json"}
            or (name.startswith(".env.") and not name.endswith((".example", ".sample", ".template")))
            or Path(name).suffix.lower() in {".exe", ".dll", ".pdb", ".pyc", ".obj", ".o", ".qcow2", ".vmdk"}]


def copy_tree(source: Path, target: Path) -> None:
    shutil.copytree(source, target, dirs_exist_ok=True, ignore=ignore_files, symlinks=False)


def restore_extra_document_links(package: Path, workspace: Path, metadata: dict) -> None:
    """Restore authored document links to their integration-tree locations."""
    mappings = sorted(metadata["mappings"], key=lambda item: len(relpath(item["destination"]).parts), reverse=True)

    def original_location(local: Path) -> Path | None:
        for mapping in mappings:
            destination = relpath(mapping["destination"])
            if mapping.get("kind") == "file":
                if local == destination:
                    return workspace / relpath(mapping["source"])
            else:
                try:
                    suffix = local.relative_to(destination)
                except ValueError:
                    continue
                return workspace / relpath(mapping["source"]) / suffix
        return None

    link_pattern = re.compile(r"(?P<prefix>!?\[[^\]\n]*\]\()(?P<url><[^>\n]+>|[^\s)]+)(?P<suffix>[^)\n]*\))")
    for mapping in metadata["mappings"]:
        source = package / relpath(mapping["destination"])
        documents = [source] if source.is_file() else list(source.rglob("*.md"))
        for document in documents:
            local = document.relative_to(package)
            if document.suffix.lower() not in {".md", ".markdown"} or {"vendor", "upstream", "third_party"}.intersection(local.parts):
                continue
            target = original_location(local)
            if target is None or not target.is_file():
                continue

            def replace(match: re.Match) -> str:
                wrapped = match.group("url")
                angle = wrapped.startswith("<")
                url = wrapped[1:-1] if angle else wrapped
                if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", url) or url.startswith(("/", "#", "//")):
                    return match.group(0)
                path_part, separator, fragment = url.partition("#")
                path_part, query_separator, query = path_part.partition("?")
                if not path_part:
                    return match.group(0)
                resolved = (document.parent / unquote(path_part)).resolve()
                try:
                    resolved_local = resolved.relative_to(package.resolve())
                except ValueError:
                    return match.group(0)
                restored = original_location(resolved_local)
                if restored is None or not restored.exists():
                    return match.group(0)
                rewritten = Path(os.path.relpath(restored, target.parent)).as_posix() + query_separator + query + separator + fragment
                if angle:
                    rewritten = "<" + rewritten + ">"
                return match.group("prefix") + rewritten + match.group("suffix")

            content = document.read_text(encoding="utf-8-sig")
            target.write_text(link_pattern.sub(replace, content), encoding="utf-8", newline="\n")


def materialize(package: Path, workspace: Path, metadata: dict) -> None:
    primary = workspace / relpath(metadata["library"]["path"])
    # Remove the integration checkout's old component, so missing/deleted package
    # files cannot accidentally be satisfied by an older parent implementation.
    if primary.exists():
        if not primary.resolve().is_relative_to(workspace.resolve()):
            raise ValueError("Package path escapes the temporary workspace")
        shutil.rmtree(primary)
    primary.mkdir(parents=True, exist_ok=True)
    # Include generated dependency CMake along with the unchanged source layout.
    copy_tree(package, primary)
    for mapping in metadata["mappings"][1:]:
        source = package / relpath(mapping["destination"])
        target = workspace / relpath(mapping["source"])
        if not source.exists():
            continue
        if mapping.get("kind") == "file":
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
        else:
            if target.exists() and not target.is_relative_to(primary):
                if not target.resolve().is_relative_to(workspace.resolve()):
                    raise ValueError("Fixture path escapes the temporary workspace")
                shutil.rmtree(target)
            copy_tree(source, target)
    restore_extra_document_links(package, workspace, metadata)


def copy_espos_checkout(espos_root: Path, workspace: Path, metadata: dict) -> None:
    source_root = relpath(metadata.get("source_root", "ESPOS"))
    if (espos_root / source_root / "components").is_dir():
        source = espos_root / source_root
    elif (espos_root / "components").is_dir():
        source = espos_root
    else:
        raise ValueError("--espos-root must name an ESP-OS checkout or its inner ESPOS directory")
    # Copy only the peer closure and explicitly required integration assets.
    # Avoid copying desktop tools, emulator distributions and unrelated projects.
    for peer in dependency_closure(metadata):
        peer_path = relpath(peer["path"])
        original = source / peer_path.relative_to(source_root)
        if not original.is_dir():
            raise ValueError(f'ESP-OS checkout is missing peer {peer["id"]}')
        copy_tree(original, workspace / peer_path)
        if peer["id"] == "driver_core":
            for header in ("Driver.h", "DriverManager.h"):
                original_header = source / "components" / "Drivers" / header
                if original_header.is_file():
                    target_header = workspace / source_root / "components" / "Drivers" / header
                    target_header.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(original_header, target_header)
    # Documentation contracts can refer to the parent project's other guides.
    # Copy those referenced documents only into the isolated integration tree.
    # Current-package implementation files still come exclusively from PACKAGE.
    pending = []
    for mapping in metadata["mappings"]:
        original = source / relpath(mapping["source"]).relative_to(source_root)
        if original.is_file() and original.suffix.lower() == ".md":
            pending.append(original)
        elif original.is_dir():
            pending.extend(path for path in original.rglob("*.md")
                           if not {"vendor", "upstream", "third_party"}.intersection(path.relative_to(original).parts))
    seen_documents = set()
    while pending:
        document = pending.pop()
        if document in seen_documents:
            continue
        seen_documents.add(document)
        for link in re.findall(r"\]\(([^)\s]+)", document.read_text(encoding="utf-8-sig", errors="replace")):
            if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", link) or link.startswith(("/", "#")):
                continue
            linked = (document.parent / unquote(link.split("#", 1)[0].split("?", 1)[0])).resolve()
            if not linked.is_relative_to(source.resolve()) or linked.suffix.lower() not in {".md", ".png", ".jpg", ".jpeg", ".svg"} or not linked.is_file():
                continue
            local = linked.relative_to(source.resolve())
            # Package-owned paths are restored later from this checkout.
            current = relpath(metadata["library"]["path"]).relative_to(source_root)
            if not local.is_relative_to(current):
                target = workspace / source_root / local
                if not target.exists():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(linked, target)
            if linked.suffix.lower() == ".md":
                pending.append(linked)
    if metadata["library"]["id"] == "app_state":
        prebuilt = source / "build" / "project-creator" / "lvgl" / "lvgl.lib"
        if prebuilt.is_file():
            for asset in (Path("tools/LVGL_UI_Creator/3rdParty/LVGL/lvgl"), Path("tools/ESPOSProjectCreator/lv_conf.h"), Path("build/project-creator/lvgl/lvgl.lib")):
                original_asset = source / asset
                target_asset = workspace / source_root / asset
                if original_asset.is_dir():
                    copy_tree(original_asset, target_asset)
                elif original_asset.is_file():
                    target_asset.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(original_asset, target_asset)
            print("Including ESP-OS prebuilt LVGL integration assets", flush=True)
        else:
            print("No prebuilt LVGL integration asset: running AppState core contracts only", flush=True)


def dependency_closure(metadata: dict) -> list[dict]:
    peers = {peer["id"]: peer for peer in metadata["peers"]}
    selected: list[dict] = []
    seen = {metadata["library"]["id"]}

    def visit(key: str) -> None:
        if key in seen:
            return
        seen.add(key)
        if key not in peers:
            raise ValueError(f"Missing peer metadata for {key}")
        peer = peers[key]
        for dependency in peer.get("dependency_ids", []):
            visit(dependency)
        selected.append(peer)

    for dependency in metadata["library"].get("dependency_ids", []):
        visit(dependency)
    for dependency in metadata.get("test_dependency_ids", metadata["library"].get("test_dependency_ids", [])):
        visit(dependency)
    return selected


def fetch_peers(metadata: dict, workspace: Path) -> None:
    for peer in dependency_closure(metadata):
        commit = peer.get("commit", "")
        url = peer["url"]
        if not re.fullmatch(r"[0-9a-fA-F]{40}", commit):
            raise ValueError(f'Peer {peer["id"]} has no full commit pin; use --espos-root or update the package locks')
        if not re.fullmatch(r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\.git", url):
            raise ValueError("Peer URL must be a credential-free GitHub HTTPS URL")
        target = workspace / relpath(peer["path"])
        target.parent.mkdir(parents=True, exist_ok=True)
        print(f'Fetching peer {peer["id"]} at {commit[:12]}', flush=True)
        for command in (["git", "clone", "--quiet", "--no-checkout", url, str(target)],
                        ["git", "-C", str(target), "checkout", "--quiet", "--detach", commit]):
            result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            if result.returncode:
                raise ValueError(f'Git failed fetching peer {peer["id"]}; check access and the recorded commit')
        peer_metadata = target / ".espos-library.json"
        if peer_metadata.exists():
            peer_data = json.loads(peer_metadata.read_text(encoding="utf-8"))
            # Peer extras may live outside the primary component (e.g. Driver.h).
            for mapping in peer_data["mappings"][1:]:
                source = target / relpath(mapping["destination"])
                destination = workspace / relpath(mapping["source"])
                if not source.exists():
                    continue
                if mapping.get("kind") == "file":
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(source, destination)
                else:
                    copy_tree(source, destination)


def select_suites(metadata: dict, selector: str | None) -> list[dict]:
    suites = metadata["test_suites"]
    if selector:
        selector = selector.replace("\\", "/").rstrip("/")
        suites = [suite for suite in suites if selector in {suite["source"], suite["package"]}]
        if not suites:
            raise ValueError("Unknown suite; use --list to see included native CMake suites")
    return suites


def run_suites(workspace: Path, metadata: dict, args: argparse.Namespace) -> None:
    for index, suite in enumerate(select_suites(metadata, args.suite)):
        source = workspace / relpath(suite["source"])
        build = workspace / "_library-build" / str(index)
        print(f'Configuring {suite["package"]}', flush=True)
        configure = ["cmake", "-S", str(source), "-B", str(build), "-DCMAKE_BUILD_TYPE=" + args.config]
        if args.generator:
            configure += ["-G", args.generator]
        configure.extend(args.cmake_arg)
        subprocess.run(configure, check=True)
        if args.configure_only:
            continue
        subprocess.run(["cmake", "--build", str(build), "--config", args.config, "--parallel", str(args.jobs)], check=True)
        subprocess.run(["ctest", "--test-dir", str(build), "-C", args.config, "--output-on-failure"], check=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--list", action="store_true", help="List included native CMake suites")
    parser.add_argument("--espos-root", type=Path, help="Existing ESP-OS checkout supplying integration assets")
    parser.add_argument("--fetch-dependencies", action="store_true", help="Opt in to fetching pinned peer repositories")
    parser.add_argument("--suite", help="Package-relative or original suite path from --list")
    parser.add_argument("--workspace", type=Path, help="Retain the isolated workspace at a new empty directory")
    parser.add_argument("--configure-only", action="store_true")
    parser.add_argument("--generator", help="CMake generator")
    parser.add_argument("--config", default="Release")
    parser.add_argument("--jobs", type=int, default=max(1, min(os.cpu_count() or 1, 8)))
    parser.add_argument("--cmake-arg", action="append", default=[], help="Extra CMake argument; use --cmake-arg=-DNAME=value")
    args = parser.parse_args()
    metadata = json.loads((PACKAGE / ".espos-library.json").read_text(encoding="utf-8"))
    suites = select_suites(metadata, args.suite)
    if args.list:
        for suite in suites:
            print(f'{suite["package"]}  (original: {suite["source"]})')
        if not suites:
            print("No included native CMake suite; see firmware/example documentation")
        return 0
    if not suites:
        raise ValueError("No native CMake suite is declared; see firmware/example documentation")
    if args.espos_root and args.fetch_dependencies:
        parser.error("Choose --espos-root or --fetch-dependencies")
    if args.jobs < 1:
        parser.error("--jobs must be positive")

    def execute(workspace: Path) -> None:
        if args.espos_root:
            checkout = args.espos_root.resolve()
            original_source = checkout / relpath(metadata.get("source_root", "ESPOS")) if (checkout / relpath(metadata.get("source_root", "ESPOS")) / "components").is_dir() else checkout
            if workspace == original_source or workspace.is_relative_to(original_source):
                # An ignored build child is safe: copy_tree excludes it entirely.
                relative = workspace.relative_to(original_source)
                if not relative.parts or not re.match(r"^build(?:[-_].*)?$", relative.parts[0], re.I):
                    raise ValueError("Use a test workspace outside the source ESPOS directory or under its ignored build directory")
            copy_espos_checkout(checkout, workspace, metadata)
        elif args.fetch_dependencies:
            fetch_peers(metadata, workspace)
        elif metadata["library"].get("dependency_ids") or metadata.get("test_dependency_ids"):
            raise ValueError("This suite has peer dependencies; supply --espos-root or explicitly allow --fetch-dependencies")
        materialize(PACKAGE, workspace, metadata)
        run_suites(workspace, metadata, args)

    if args.workspace:
        workspace = args.workspace.resolve()
        workspace.mkdir(parents=True, exist_ok=False)
        execute(workspace)
        print(f"Test workspace retained at {workspace}")
    else:
        with tempfile.TemporaryDirectory(prefix="espos-library-") as folder:
            execute(Path(folder))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ValueError, OSError, subprocess.CalledProcessError) as error:
        message = "CMake/build/CTest failed" if isinstance(error, subprocess.CalledProcessError) else str(error)
        print(f"Library tests failed: {message}", file=sys.stderr)
        raise SystemExit(1)
