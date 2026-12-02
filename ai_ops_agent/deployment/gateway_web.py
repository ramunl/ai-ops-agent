"""Install and back up the gateway's LAN web files separately from its state."""

from __future__ import annotations

import contextlib
import json
import os
import re
import secrets
import stat
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING

from ai_ops_agent.deployment.model import DeploymentError, Target, atomic_json

if TYPE_CHECKING:
    from ai_ops_agent.deployment.system import System

WEB_FILE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*\.(?:py|js|css|html|txt)\Z")
WEB_PREFIX = "status-web/"
REQUIRED = {"server.py", "index.html", "app.js"}


def _tracked(system: System, target: Target, commit: str) -> set[str]:
    result = set()
    entries = system.git(target, "ls-tree", "-r", commit, "--", WEB_PREFIX)
    for entry in entries.splitlines():
        details, _, path = entry.partition("\t")
        name = path.removeprefix(WEB_PREFIX)
        if not WEB_FILE.fullmatch(name) or not details.startswith(
            ("100644 blob ", "100755 blob ")
        ):
            raise DeploymentError("Gateway web tree contains an unsupported file")
        result.add(name)
    if not REQUIRED <= result:
        raise DeploymentError("Gateway release is missing required web files")
    return result


@contextlib.contextmanager
def _directory(path: Path) -> Iterator[int]:
    """Pin each path component without traversing links in the live home tree."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    descriptor = os.open("/", flags)
    try:
        for part in path.parts[1:]:
            next_fd = os.open(part, flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = next_fd
        yield descriptor
    finally:
        os.close(descriptor)


def _read(directory: int, name: str) -> tuple[bytes, os.stat_result] | None:
    try:
        fd = os.open(
            name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
        )
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as stream:
        file_stat = os.fstat(stream.fileno())
        if not stat.S_ISREG(file_stat.st_mode) or file_stat.st_size > 4 * 1024**2:
            raise DeploymentError("Gateway web file is not a bounded regular file")
        data = stream.read(4 * 1024**2 + 1)
        if len(data) > 4 * 1024**2:
            raise DeploymentError("Gateway web file exceeds the deployment limit")
        return data, file_stat


def _write(
    directory: int,
    name: str,
    data: bytes | None,
    metadata: tuple[int, int, int] | None = None,
) -> None:
    if data is None:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(name, dir_fd=directory)
        return
    temporary = ".ai-deploy-" + secrets.token_hex(8)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    descriptor = os.open(temporary, flags, 0o644, dir_fd=directory)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            if metadata is None:
                os.fchmod(stream.fileno(), 0o644)
            else:
                mode, uid, gid = metadata
                os.fchown(stream.fileno(), uid, gid)
                os.fchmod(stream.fileno(), mode)
            os.fsync(stream.fileno())
        os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary, dir_fd=directory)


def prepare(
    system: System, target: Target, candidate: str, managed: bool, rollback: bool
) -> tuple[set[str], set[str]]:
    """Check scope and live drift before a deployment can stop the web service."""
    current = system.git(target, "rev-parse", "HEAD")
    old_names = _tracked(system, target, current)
    new_names = _tracked(system, target, candidate)
    if rollback:
        return old_names, new_names
    changed = system.git(
        target, "diff", "--no-renames", "--name-only", current, candidate
    ).splitlines()
    for path in changed:
        if path.startswith((WEB_PREFIX, "docs/", "tests/", ".github/")):
            continue
        if path in {"README.md", "AGENTS.md", ".gitignore", "scripts/check_source.py"}:
            continue
        raise DeploymentError(
            "Release changes gateway components outside the LAN web dashboard"
        )
    assert target.gateway_web is not None
    if managed:
        with (
            _directory(target.repo / "status-web") as source,
            _directory(target.gateway_web) as live,
        ):
            for name in sorted(old_names | new_names):
                expected = _read(source, name) if name in old_names else None
                actual = _read(live, name)
                if (actual and actual[0]) != (expected and expected[0]):
                    raise DeploymentError(
                        f"Live gateway web file {name} has changes; reconcile first"
                    )
    return old_names, new_names


def snapshot(target: Target, dest: Path, names: set[str]) -> None:
    """Save exact live bytes and record paths that do not yet exist."""
    assert target.gateway_web is not None
    dest.mkdir(mode=0o700)
    found = {}
    with _directory(target.gateway_web) as live:
        for name in sorted(names):
            data = _read(live, name)
            if data is not None:
                body, info = data
                (dest / name).write_bytes(body)
                found[name] = (info.st_mode & 0o777, info.st_uid, info.st_gid)
    atomic_json(dest / "web-files.json", {"paths": sorted(names), "existing": found})


def install(target: Target, old_names: set[str], new_names: set[str]) -> None:
    """Copy the checked-out web tree while retaining private and runtime files."""
    assert target.gateway_web is not None
    with (
        _directory(target.repo / "status-web") as source,
        _directory(target.gateway_web) as live,
    ):
        for name in sorted(new_names):
            data = _read(source, name)
            if data is None:
                raise DeploymentError(f"Gateway web release is missing {name}")
            _write(live, name, data[0])
        for name in sorted(old_names - new_names):
            _write(live, name, None)
        os.fsync(live)


def restore(target: Target, source: Path) -> None:
    """Restore only the web paths captured for the selected transaction."""
    assert target.gateway_web is not None
    manifest = json.loads((source / "web-files.json").read_text())
    names, existing = manifest["paths"], manifest["existing"]
    if not all(WEB_FILE.fullmatch(name) for name in names) or set(existing).difference(
        names
    ):
        raise DeploymentError("Invalid gateway web snapshot")
    with _directory(target.gateway_web) as live:
        for name in names:
            body = (source / name).read_bytes() if name in existing else None
            metadata = tuple(existing[name]) if name in existing else None
            _write(live, name, body, metadata)
        os.fsync(live)
