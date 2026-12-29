"""Official Cardputer Zero registry.json fetcher, review_status guard, share codes, and MD5 downloader."""

from __future__ import annotations

import hashlib
import json
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Iterable, List, Optional, Tuple

from .config import CACHE_DIR, REGISTRY_CN_URL, REGISTRY_GLOBAL_URL
from .dpkg_state import compare_versions
from .models import SourceMode, StorePackage

LogCallback = Callable[[str], None]
USER_AGENT = "cz-batch-store/2.2 (CardputerZero; ARM64 Linux)"


def registry_url_for_mode(mode: SourceMode) -> str:
    if mode == SourceMode.REGISTRY_CN:
        return REGISTRY_CN_URL
    return REGISTRY_GLOBAL_URL


def registry_cache_path(mode: SourceMode, cache_dir: Path = CACHE_DIR) -> Path:
    suffix = "cn" if mode == SourceMode.REGISTRY_CN else "global"
    return cache_dir / f"registry_{suffix}.json"


def _extract_package_entries(payload: Any) -> List[dict[str, Any]]:
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    if isinstance(payload, dict):
        for key in ("apps", "packages", "items", "entries"):
            val = payload.get(key)
            if isinstance(val, list):
                return [x for x in val if isinstance(x, dict)]
            if isinstance(val, dict):
                out = []
                for k, v in val.items():
                    if isinstance(v, dict):
                        item = dict(v)
                        item.setdefault("package", k)
                        out.append(item)
                return out
    return []


def parse_registry_json(raw_json: str, *, allow_unapproved: bool = False) -> List[StorePackage]:
    """Parse Cardputer Zero Store registry.json, enforcing `review_status == 'approved'` by default."""
    data = json.loads(raw_json)
    entries = _extract_package_entries(data)
    by_name: dict[str, StorePackage] = {}

    for item in entries:
        pkg_name = str(item.get("package") or item.get("package_name") or item.get("id") or item.get("name") or "").strip()
        version = str(item.get("version") or "").strip()
        if not pkg_name or not version:
            continue

        # Official Store guard: default to "approved" only if field absent in legacy schema
        raw_status = item.get("review_status")
        if raw_status is None:
            raw_status = item.get("reviewStatus")
        review_status = str(raw_status).strip().lower() if raw_status is not None else "approved"
        if not allow_unapproved and review_status != "approved":
            continue

        dl = item.get("download") if isinstance(item.get("download"), dict) else {}
        download_url = str(dl.get("url") or item.get("download_url") or item.get("url") or "").strip()
        md5 = str(dl.get("md5") or item.get("md5") or "").strip().lower()
        dl_size = int(dl.get("size") or item.get("size") or 0)
        inst_kb = int(item.get("installed_size_kb") or item.get("installed_size") or (dl_size // 512 if dl_size else 0))

        cats = item.get("categories")
        if isinstance(cats, list) and cats:
            category = str(cats[0]).strip()
        else:
            category = str(item.get("category") or item.get("section") or "misc").strip()

        raw_desc = item.get("summary") or item.get("short_description") or item.get("description") or ""
        summary = str(raw_desc).splitlines()[0].strip() if raw_desc else ""
        description = str(item.get("description") or summary).strip()
        icon_url = str(item.get("icon") or item.get("icon_url") or "").strip()
        maintainer = str(item.get("maintainer") or item.get("author") or "").strip()
        share_code = str(item.get("share_code") or item.get("shareCode") or "").strip().upper()
        app_uuid = str(item.get("uuid") or item.get("app_uuid") or item.get("app_id") or "").strip()

        pkg = StorePackage(
            name=pkg_name,
            version=version,
            architecture=str(item.get("architecture") or "arm64"),
            section=category,
            category=category,
            installed_size_kb=inst_kb,
            download_size_bytes=dl_size,
            summary=summary,
            description=description,
            maintainer=maintainer,
            homepage=str(item.get("homepage") or ""),
            download_url=download_url,
            md5=md5,
            icon_url=icon_url,
            share_code=share_code,
            app_uuid=app_uuid,
            review_status=review_status,
        )

        existing = by_name.get(pkg_name)
        if existing is None or compare_versions(existing.version, pkg.version) < 0:
            by_name[pkg_name] = pkg

    return sorted(by_name.values(), key=lambda p: p.name.lower())


def resolve_share_codes(
    codes: Iterable[str],
    packages: Iterable[StorePackage],
) -> Tuple[List[StorePackage], List[str]]:
    """Resolve CardputerZero Hub share codes (or app UUIDs / package names) to StorePackage objects."""
    by_code: dict[str, StorePackage] = {}
    by_uuid: dict[str, StorePackage] = {}
    by_name: dict[str, StorePackage] = {}
    for p in packages:
        if p.share_code:
            by_code[p.share_code.strip().upper()] = p
        if p.app_uuid:
            by_uuid[p.app_uuid.strip().lower()] = p
        by_name[p.name.strip().lower()] = p

    matched: List[StorePackage] = []
    seen: set[str] = set()
    unknown: List[str] = []

    for raw in codes:
        tok = raw.strip()
        if not tok:
            continue
        pkg = by_code.get(tok.upper()) or by_uuid.get(tok.lower()) or by_name.get(tok.lower())
        if pkg is None:
            unknown.append(tok)
        elif pkg.name not in seen:
            seen.add(pkg.name)
            matched.append(pkg)
    return matched, unknown


def sync_registry(
    mode: SourceMode,
    *,
    cache_dir: Path = CACHE_DIR,
    allow_unapproved: bool = False,
    timeout: int = 20,
    log: Optional[LogCallback] = None,
) -> tuple[bool, str]:
    """Download registry.json from global GitHub Pages or CN Aliyun OSS mirror and cache locally."""
    url = registry_url_for_mode(mode)
    if log:
        log(f"Fetching {url} ...")
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        pkgs = parse_registry_json(raw, allow_unapproved=allow_unapproved)
        cache_path = registry_cache_path(mode, cache_dir=cache_dir)
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(raw, encoding="utf-8")
        msg = f"Synced {len(pkgs)} approved apps ({mode.value})." if not allow_unapproved else f"Synced {len(pkgs)} apps ({mode.value})."
        if log:
            log(msg)
        return True, msg
    except (urllib.error.URLError, OSError, ValueError) as exc:
        msg = f"Registry sync failed ({mode.value}): {exc}"
        if log:
            log(msg)
        return False, msg


def load_cached_registry(
    mode: SourceMode,
    *,
    cache_dir: Path = CACHE_DIR,
    allow_unapproved: bool = False,
) -> List[StorePackage]:
    """Load packages from the locally cached registry.json for `mode`."""
    cache_path = registry_cache_path(mode, cache_dir=cache_dir)
    if not cache_path.is_file():
        return []
    try:
        return parse_registry_json(
            cache_path.read_text(encoding="utf-8", errors="replace"),
            allow_unapproved=allow_unapproved,
        )
    except (OSError, ValueError):
        return []


def verify_file_md5(path: Path, expected_md5: str) -> bool:
    if not expected_md5:
        return True
    h = hashlib.md5()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest().lower() == expected_md5.strip().lower()


def download_package_deb(
    pkg: StorePackage,
    dest_dir: Path,
    *,
    timeout: int = 60,
    log: Optional[LogCallback] = None,
) -> tuple[Optional[Path], str]:
    if not pkg.download_url:
        return None, "No download URL in registry metadata"

    dest_dir.mkdir(parents=True, exist_ok=True)
    safe_ver = pkg.version.replace(":", "_").replace("/", "_")
    out_path = dest_dir / f"{pkg.name}_{safe_ver}_{pkg.architecture}.deb"

    if log:
        log(f"Downloading {pkg.name} ({pkg.version})...")
    req = urllib.request.Request(pkg.download_url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp, out_path.open("wb") as fh:
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                fh.write(chunk)
    except (urllib.error.URLError, OSError) as exc:
        out_path.unlink(missing_ok=True)
        return None, f"Download failed: {exc}"

    if pkg.md5 and not verify_file_md5(out_path, pkg.md5):
        out_path.unlink(missing_ok=True)
        return None, f"MD5 mismatch for {pkg.name}"

    return out_path, "OK"
