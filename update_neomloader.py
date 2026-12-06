import argparse
import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path, PurePosixPath

import requests


BIN_REPO = "JustInPaper/neomloader-bin"
LIBSTD_REPO = "neomloader/libstd"
APK_NAME = "app-arizona-neomloader-patched.apk"
MANAGER_NAME = "Script Manager.lua"
AG_MEMBER = "lib/arm64-v8a/libag-client.so"
TARGETS = (
    "files/lib/arm64-v8a/libneomloader.so",
    "files/lib/arm64-v8a/libag-client.so",
    "libs/neomloader.zip",
)


def github_json(session, repository, resource):
    headers = {"Accept": "application/vnd.github+json"}
    if token := os.environ.get("GITHUB_TOKEN"):
        headers["Authorization"] = f"Bearer {token}"
    response = session.get(
        f"https://api.github.com/repos/{repository}/{resource}",
        headers=headers,
        timeout=(15, 60),
    )
    response.raise_for_status()
    return response.json()


def download(session, url, destination):
    print(f"Downloading {destination.name}...", flush=True)
    downloaded = 0
    last_progress = time.monotonic()
    with session.get(url, stream=True, timeout=(15, 120)) as response:
        response.raise_for_status()
        with destination.open("wb") as output:
            for chunk in response.iter_content(1024 * 1024):
                output.write(chunk)
                downloaded += len(chunk)
                if time.monotonic() - last_progress >= 10:
                    print(f"  {downloaded / 1024**2:.1f} MiB", flush=True)
                    last_progress = time.monotonic()


def verify_download(path, expected_hash, expected_size):
    if path.stat().st_size != expected_size:
        raise RuntimeError(f"Unexpected size for {path.name}")
    with path.open("rb") as source:
        digest = hashlib.sha256()
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    if digest.hexdigest() != expected_hash:
        raise RuntimeError(f"SHA-256 mismatch for {path.name}")


def download_repository_file(session, repository, revision, name, destination):
    download(session, f"https://raw.githubusercontent.com/{repository}/{revision}/{name}", destination)
    with destination.open("rb") as source:
        header = source.read(1024)
    if not header.startswith(b"version https://git-lfs.github.com/spec/v1"):
        return

    oid = re.search(rb"(?m)^oid sha256:([a-f0-9]{64})\r?$", header)
    size = re.search(rb"(?m)^size (\d+)\r?$", header)
    if not oid or not size:
        raise RuntimeError(f"Invalid Git LFS pointer for {name}")
    print(f"{name} uses Git LFS; fetching the binary...", flush=True)
    download(session, f"https://media.githubusercontent.com/media/{repository}/{revision}/{name}", destination)
    verify_download(destination, oid.group(1).decode("ascii"), int(size.group(1)))


def validate_arm64_library(path):
    with path.open("rb") as source:
        header = source.read(64)
    if (
        len(header) != 64
        or header[:6] != b"\x7fELF\x02\x01"
        or int.from_bytes(header[16:18], "little") != 3
        or int.from_bytes(header[18:20], "little") != 183
    ):
        raise RuntimeError(f"{path.name} is not an ARM64 ELF shared library")


def create_archive(source_zip, destination, manager):
    # Fixed metadata makes repeated runs produce identical ZIP bytes.
    def add_file(archive, name, content):
        entry = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
        entry.create_system = 3
        entry.compress_type = zipfile.ZIP_DEFLATED
        entry.external_attr = 0o100644 << 16
        archive.writestr(entry, content, compresslevel=9)

    count = 0
    with zipfile.ZipFile(source_zip) as upstream:
        files = sorted((info for info in upstream.infolist() if not info.is_dir()), key=lambda info: info.filename)
        roots = {PurePosixPath(info.filename).parts[0] for info in files}
        if len(roots) != 1:
            raise RuntimeError("Unexpected libstd repository archive layout")
        with zipfile.ZipFile(destination, "w") as output:
            for info in files:
                path = PurePosixPath(info.filename)
                if path.is_absolute() or ".." in path.parts or "\\" in info.filename or len(path.parts) < 2:
                    raise RuntimeError(f"Invalid libstd archive path: {info.filename}")
                relative = PurePosixPath(*path.parts[1:])
                if relative.name.casefold() == "scriptmgr.lua":
                    continue
                add_file(output, f"lib/{relative.as_posix()}", upstream.read(info))
                count += 1
            if not count:
                raise RuntimeError("The libstd archive contains no libraries")
            add_file(output, MANAGER_NAME, manager)
    print(f"Archive prepared: {count} library files + {MANAGER_NAME}", flush=True)


def install_files(root, staging, sources):
    backups = staging / "backup"
    backups.mkdir()
    for index, relative in enumerate(TARGETS):
        target = root / relative
        if target.exists():
            shutil.copy2(target, backups / str(index))

    installed = []
    try:
        for index, (relative, source) in enumerate(zip(TARGETS, sources)):
            target = root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            os.replace(source, target)
            installed.append((index, target))
    except OSError:
        for index, target in reversed(installed):
            backup = backups / str(index)
            if backup.exists():
                os.replace(backup, target)
            else:
                target.unlink()
        raise


def commit_update(root, build):
    subprocess.run(["git", "add", "--", *TARGETS], cwd=root, check=True)
    diff = subprocess.run(["git", "diff", "--cached", "--quiet", "--", *TARGETS], cwd=root)
    if diff.returncode == 0:
        print("Dependencies already match upstream; no commit needed.")
    elif diff.returncode == 1:
        # --only keeps unrelated staged files out of this commit.
        subprocess.run(
            ["git", "commit", "--only", "-m", f"Update NeoMLoader to build{build}", "--", *TARGETS],
            cwd=root,
            check=True,
        )
    else:
        diff.check_returncode()


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--commit", action="store_true", help="Create a local commit containing only the three dependency files")
    parser.add_argument("--project-dir", type=Path, default=Path(__file__).resolve().parent, help="Project directory (defaults to this script's directory)")
    args = parser.parse_args()
    root = args.project_dir.resolve()

    # Preserve bytes, including the custom manager's original encoding.
    with zipfile.ZipFile(root / "libs/neomloader.zip") as current:
        manager = current.read(MANAGER_NAME)
    if args.commit:
        git_root = subprocess.check_output(["git", "rev-parse", "--show-toplevel"], cwd=root, text=True).strip()
        if Path(git_root).resolve() != root:
            raise RuntimeError("--project-dir must be the Git repository root when using --commit")

    with requests.Session() as session, tempfile.TemporaryDirectory(prefix="neomloader-update-", dir=root) as folder:
        staging = Path(folder).resolve()
        if staging.parent != root:
            raise RuntimeError("Unexpected staging directory")
        session.headers["User-Agent"] = "arz-lua-launcher-dependency-updater"
        binary_commit = github_json(session, BIN_REPO, "commits?sha=main&per_page=1")[0]
        stdlib_commit = github_json(session, LIBSTD_REPO, "commits?sha=main&per_page=1")[0]
        binary_sha, stdlib_sha = binary_commit["sha"], stdlib_commit["sha"]
        # Pin every download to its repository snapshot, even if main moves during the update.
        version = github_json(session, BIN_REPO, f"contents/version.json?ref={binary_sha}")
        version = json.loads(base64.b64decode(version["content"]))
        match = re.search(r"\bbuild\s*(\d+)\b", binary_commit["commit"]["message"], re.IGNORECASE)
        build = int(match.group(1)) if match else int(version["build_number"])
        if build != int(version["build_number"]):
            raise RuntimeError("Build numbers in the upstream commit and version.json disagree")
        print(f"NeoMLoader build {build}: {binary_commit['commit']['message'].splitlines()[0]}", flush=True)
        print(f"Binary snapshot: {binary_sha}\nlibstd snapshot: {stdlib_sha}", flush=True)

        loader, apk, stdlib = staging / "libneomloader.so", staging / APK_NAME, staging / "libstd.zip"
        download_repository_file(session, BIN_REPO, binary_sha, "libNeoMLoader.so", loader)
        verify_download(loader, version["sha256"], int(version["size"]))
        validate_arm64_library(loader)
        download_repository_file(session, BIN_REPO, binary_sha, APK_NAME, apk)
        ag_client = staging / "libag-client.so"
        with zipfile.ZipFile(apk) as archive, archive.open(AG_MEMBER) as source, ag_client.open("wb") as output:
            shutil.copyfileobj(source, output)
        validate_arm64_library(ag_client)
        download(session, f"https://codeload.github.com/{LIBSTD_REPO}/zip/{stdlib_sha}", stdlib)
        bundle = staging / "neomloader.zip"
        create_archive(stdlib, bundle, manager)
        install_files(root, staging, (loader, ag_client, bundle))

    for relative in TARGETS:
        print(f"Updated {relative}")
    print(f"Done. NeoMLoader build {build}; {MANAGER_NAME} preserved; scriptmgr.lua excluded.")
    if args.commit:
        commit_update(root, build)
    else:
        print(f"No commit created. Optional commit message: Update NeoMLoader to build{build}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError, RuntimeError, requests.RequestException, zipfile.BadZipFile, subprocess.CalledProcessError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        sys.exit(1)
