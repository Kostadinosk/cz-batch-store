# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Konstantinos Kourtis
"""Extra APT repositories the user adds beside the official Store.

Anything a repository offers installs as root, so each one needs a signing key (or an
explicit "unsigned"), and is pinned below Debian and the Store so it cannot replace
their packages.
"""

from __future__ import annotations

import base64
import binascii
import json
import os
import re
import subprocess
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import List
from urllib.parse import urlparse

from .config import CONFIG_DIR, REPO_URL, privilege_prefix

APT_ETC = Path("/etc/apt")
REPOS_FILE = CONFIG_DIR / "repos.json"
PREFIX = "cz-batch-store-"
_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
_URL = re.compile(r"https?://[A-Za-z0-9._~:/%+-]+")
_WORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_ARMOR = "-----BEGIN PGP PUBLIC KEY BLOCK-----"
_LOOPBACK = ("127.0.0.1", "localhost")
_PROTECTED_HOSTS = {
    "deb.debian.org", "security.debian.org", "ftp.debian.org", "archive.raspberrypi.com",
    "archive.raspberrypi.org", "raspbian.raspberrypi.com", urlparse(REPO_URL).hostname,
}


@dataclass
class Repo:
    name: str
    url: str
    suite: str = "stable"
    component: str = "main"
    key: str = ""  # armored public key, or "base64:..." for a binary one
    trusted: bool = False  # True: apt does not check signatures


def _key_bytes(key: str) -> bytes:
    if key.startswith(_ARMOR):
        return key.encode()
    if key.startswith("base64:"):
        try:
            data = base64.b64decode(key[7:], validate=True)
        except binascii.Error as exc:
            raise ValueError("The signing key is damaged") from exc
        if data and data[0] & 0x80:  # every binary OpenPGP packet starts with the top bit set
            return data
    raise ValueError("That is not a public signing key")


def read_key(source: str) -> str:
    """A key from a file or an https URL, in the form Repo.key holds."""
    if source.startswith("https://"):
        with urllib.request.urlopen(source, timeout=30) as response:
            data = response.read(200_000)
    else:
        data = Path(source).read_bytes()[:200_000]
    if data.lstrip().startswith(_ARMOR.encode()):
        return data.decode("ascii", "replace").lstrip()
    return "base64:" + base64.b64encode(data).decode()


def validate(repo: Repo) -> None:
    for value in (repo.name, repo.url, repo.suite, repo.component, repo.key):
        if not isinstance(value, str):
            raise ValueError("Repository settings must be text")
    if not _NAME.fullmatch(repo.name) or repo.name == "official":
        raise ValueError("Repository name: up to 32 of a-z, 0-9 and '-', and not 'official'")
    if not _URL.fullmatch(repo.url):
        raise ValueError(f"Not a usable repository address: {repo.url!r}")
    parsed = urlparse(repo.url)
    if not parsed.hostname or (parsed.scheme != "https" and parsed.hostname not in _LOOPBACK):
        raise ValueError("The repository address must start with https://")
    if parsed.hostname in _PROTECTED_HOSTS:
        raise ValueError(f"{parsed.hostname} already provides system or Store packages")
    if not _WORD.fullmatch(repo.suite) or not _WORD.fullmatch(repo.component):
        raise ValueError("Suite and component must be single words, such as 'stable' and 'main'")
    if not isinstance(repo.trusted, bool) or (not repo.key and not repo.trusted):
        raise ValueError("Give the repository's signing key, or mark it unsigned on purpose")
    if repo.key:
        _key_bytes(repo.key)


def _hosts_already_configured() -> set[str]:
    """Pinning a host demotes everything from it, so a host apt already uses is off limits."""
    files = [APT_ETC / "sources.list", *(APT_ETC / "sources.list.d").glob("*.*")]
    hosts: set[str] = set()
    for path in files:
        if path.is_file() and not path.name.startswith(PREFIX):
            hosts.update(h.lower() for h in re.findall(r"https?://([^/\s:\]]+)", path.read_text(errors="replace")))
    return hosts


def from_dict(data: object) -> Repo:
    if not isinstance(data, dict):
        raise ValueError("Each repository must be a set of named values")
    try:
        repo = Repo(**{k: v for k, v in data.items() if k in Repo.__dataclass_fields__})
    except TypeError as exc:
        raise ValueError("A repository needs a name and a url") from exc
    validate(repo)
    return repo


def load_repos() -> List[Repo]:
    try:
        entries = json.loads(REPOS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    found = []
    for entry in entries if isinstance(entries, list) else []:
        try:
            found.append(from_dict(entry))
        except ValueError:
            continue
    return found


def _save(items: List[Repo]) -> None:
    REPOS_FILE.parent.mkdir(parents=True, exist_ok=True)
    partial = REPOS_FILE.with_suffix(".tmp")
    partial.write_text(json.dumps([asdict(r) for r in items], indent=2) + "\n", encoding="utf-8")
    partial.replace(REPOS_FILE)


def source_file(repo: Repo) -> Path:
    return APT_ETC / "sources.list.d" / f"{PREFIX}{repo.name}.list"


def _key_file(repo: Repo) -> Path:
    return APT_ETC / "keyrings" / f"{PREFIX}{repo.name}.{'asc' if repo.key.startswith(_ARMOR) else 'gpg'}"


def _pin_file(repo: Repo) -> Path:
    return APT_ETC / "preferences.d" / f"{PREFIX}{repo.name}.pref"


def _root(*cmd: str, data: bytes | None = None) -> None:
    result = subprocess.run([*privilege_prefix(), *cmd], input=data, capture_output=True, timeout=30, check=False)
    if result.returncode != 0:
        raise OSError(result.stderr.decode(errors="replace").strip() or f"{cmd[0]} failed")


def _write(path: Path, data: bytes) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        os.chmod(path, 0o644)
    except PermissionError:
        _root("install", "-d", "-m", "755", str(path.parent))
        _root("tee", str(path), data=data)
        _root("chmod", "644", str(path))


def _delete(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except PermissionError:
        _root("rm", "-f", str(path))


def add_repo(repo: Repo) -> None:
    validate(repo)
    current = load_repos()
    if any(r.name == repo.name and r != repo for r in current):
        raise ValueError(f"A repository called {repo.name} already exists. Remove it first.")
    host = urlparse(repo.url).hostname
    if host in _hosts_already_configured():
        raise ValueError(f"apt already uses {host}; adding it again would demote its packages")
    options = "trusted=yes"
    if repo.key:
        _write(_key_file(repo), _key_bytes(repo.key))
        options = f"signed-by={_key_file(repo)}"
    # The pin goes in before the source, so the repository is never active unpinned.
    _write(_pin_file(repo), f'Package: *\nPin: origin "{host}"\nPin-Priority: 100\n'.encode())
    _write(source_file(repo), f"deb [{options}] {repo.url} {repo.suite} {repo.component}\n".encode())
    _save([r for r in current if r.name != repo.name] + [repo])


def remove_repo(name: str) -> None:
    current = load_repos()
    found = next((r for r in current if r.name == name), None)
    if found is None:
        raise ValueError(f"No repository called {name}")
    for path in (source_file(found), _pin_file(found), _key_file(found)):
        _delete(path)
    _save([r for r in current if r.name != name])


def lists_prefix(repo: Repo) -> str:
    """How apt names this repository's index files in /var/lib/apt/lists."""
    parsed = urlparse(repo.url)
    bare = parsed.netloc + parsed.path.rstrip("/")
    quoted = "".join(f"%{ord(c):02x}" if c in "\\|{}[]<>\"^~_=!@#$%^&*" else c for c in bare)
    return f"{quoted}_dists_{repo.suite}_{repo.component}_".replace("/", "_")
