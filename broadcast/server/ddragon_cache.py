"""On-demand Riot Data Dragon asset cache for standalone caster setups.

Allows the broadcast server to run cleanly on any caster's PC without bundling
40+ MB of Riot champion/item/splash artwork in git. Assets are checked on local
disk first (``data/vision_assets`` or ``data/ddragon_cache``), fetched once from
Riot's official public CDN on first miss, and cached locally for offline-safe
match-day broadcasts.
"""

from __future__ import annotations

import json
import logging
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

import requests

logger = logging.getLogger("broadcast.ddragon")

DDRAGON_VERSIONS_URL = "https://ddragon.leagueoflegends.com/api/versions.json"
DDRAGON_CDN = "https://ddragon.leagueoflegends.com/cdn"
DEFAULT_FALLBACK_VER = "15.24.1"

_VERSION_LOCK = threading.Lock()
_CACHED_LIVE_VER: Optional[str] = None
_FETCH_SESSION: Optional[requests.Session] = None
_MISS_CACHE: set[str] = set()


def _session() -> requests.Session:
    global _FETCH_SESSION
    if _FETCH_SESSION is None:
        s = requests.Session()
        s.headers.update({"User-Agent": "SharkLigaenBroadcast/1.0"})
        _FETCH_SESSION = s
    return _FETCH_SESSION


def get_live_ddragon_version(cache_dir: Optional[Path] = None) -> str:
    """Resolve and cache the latest live Riot Data Dragon version string."""
    global _CACHED_LIVE_VER
    with _VERSION_LOCK:
        if _CACHED_LIVE_VER:
            return _CACHED_LIVE_VER
        meta_file = (cache_dir / "ddragon_version.txt") if cache_dir else None
        try:
            r = _session().get(DDRAGON_VERSIONS_URL, timeout=4.0)
            if r.status_code == 200:
                versions = r.json()
                if isinstance(versions, list) and versions:
                    ver = str(versions[0]).strip()
                    if ver:
                        _CACHED_LIVE_VER = ver
                        if meta_file is not None:
                            try:
                                meta_file.parent.mkdir(parents=True, exist_ok=True)
                                meta_file.write_text(ver, encoding="utf-8")
                            except Exception:
                                pass
                        return ver
        except Exception as exc:
            logger.debug("DDragon version fetch failed: %s", exc)
        if meta_file is not None and meta_file.is_file():
            saved = meta_file.read_text(encoding="utf-8").strip()
            if saved:
                _CACHED_LIVE_VER = saved
                return saved
        _CACHED_LIVE_VER = DEFAULT_FALLBACK_VER
        return _CACHED_LIVE_VER


def _download_to(url: str, dest: Path, timeout: float = 6.0) -> Optional[Path]:
    if dest.is_file() and dest.stat().st_size > 100:
        return dest
    if url in _MISS_CACHE:
        return None
    try:
        r = _session().get(url, timeout=timeout)
        if r.status_code == 200 and len(r.content) > 100:
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_suffix(dest.suffix + ".tmp")
            tmp.write_bytes(r.content)
            tmp.replace(dest)
            return dest
        if r.status_code in (403, 404):
            _MISS_CACHE.add(url)
    except Exception as exc:
        logger.debug("DDragon download failed %s: %s", url, exc)
    return None


def fetch_and_cache_splash(cache_dir: Path, champ_id: str) -> Optional[Path]:
    """Fetch official Riot champion splash art into ``cache_dir/splash/<Id>.jpg``."""
    clean = str(champ_id or "").strip().replace(".jpg", "").replace(".png", "")
    if clean.endswith("_0") and len(clean) > 2:
        clean = clean[:-2]
    if not clean or not clean.replace("_", "").isalnum():
        return None
    dest = cache_dir / "splash" / f"{clean}.jpg"
    if dest.is_file() and dest.stat().st_size > 100:
        return dest
    url = f"{DDRAGON_CDN}/img/champion/splash/{clean}_0.jpg"
    return _download_to(url, dest, timeout=6.0)


def fetch_and_cache_icon(
    cache_dir: Path,
    virtual_ver: str,
    category: str,
    filename: str,
) -> Optional[Path]:
    """Fetch official Riot champion/item/spell PNG or JSON into local cache."""
    cat = category.lower().strip()
    if cat not in ("champion", "item", "spell"):
        return None
    clean_name = Path(filename).name
    if not clean_name:
        return None
    dest = cache_dir / virtual_ver / cat / clean_name
    if dest.is_file() and dest.stat().st_size > 100:
        return dest
    live_ver = get_live_ddragon_version(cache_dir)
    url = f"{DDRAGON_CDN}/{live_ver}/img/{cat}/{clean_name}"
    return _download_to(url, dest, timeout=5.0)


def ensure_ddragon_metadata(cache_dir: Path, virtual_ver: str = "16.22.1") -> Dict[str, int]:
    """Fetch only the 3 tiny Riot Data Dragon JSON tables (~1 MB, <1s).

    All champion icons, item icons, summoner spells, and HD splash arts are
    fetched live on demand and cached automatically on first view.
    """
    cache_dir.mkdir(parents=True, exist_ok=True)
    live_ver = get_live_ddragon_version(cache_dir)
    ver_dir = cache_dir / virtual_ver
    ver_dir.mkdir(parents=True, exist_ok=True)

    counts = {"jsons": 0, "failed": 0}
    for fname in ("champion.json", "item.json", "summoner.json"):
        url = f"{DDRAGON_CDN}/{live_ver}/data/en_US/{fname}"
        p = _download_to(url, ver_dir / fname, timeout=8.0)
        if p is not None:
            counts["jsons"] += 1
        else:
            counts["failed"] += 1
    return counts


def prefetch_all_ddragon_assets(
    cache_dir: Path,
    virtual_ver: str = "16.22.1",
    splash_champs: Optional[Iterable[str]] = None,
    max_workers: int = 12,
) -> Dict[str, int]:
    """Pre-download DDragon metadata JSONs, champion icons, spells, and splashes.

    Run once during ``1_SETUP.bat`` so live match day is 100% offline-resilient.
    """
    cache_dir.mkdir(parents=True, exist_ok=True)
    live_ver = get_live_ddragon_version(cache_dir)
    ver_dir = cache_dir / virtual_ver
    ver_dir.mkdir(parents=True, exist_ok=True)

    counts = {"jsons": 0, "champions": 0, "spells": 0, "splashes": 0, "failed": 0}

    # 1. Core JSON tables (champion.json, item.json, summoner.json)
    champ_ids: List[str] = []
    spell_ids: List[str] = []
    for fname in ("champion.json", "item.json", "summoner.json"):
        url = f"{DDRAGON_CDN}/{live_ver}/data/en_US/{fname}"
        p = _download_to(url, ver_dir / fname, timeout=10.0)
        if p is not None:
            counts["jsons"] += 1
            try:
                data = json.loads(p.read_text(encoding="utf-8")).get("data", {})
                if fname == "champion.json":
                    champ_ids = sorted(data.keys())
                elif fname == "summoner.json":
                    spell_ids = sorted(data.keys())
            except Exception:
                pass
        else:
            counts["failed"] += 1

    # 2. Download all champion square icons + all summoner spell icons + splashes in parallel
    tasks: List[Tuple[str, str, Path]] = []
    for cid in champ_ids:
        tasks.append(("champions", f"{DDRAGON_CDN}/{live_ver}/img/champion/{cid}.png", ver_dir / "champion" / f"{cid}.png"))
    for sid in spell_ids:
        tasks.append(("spells", f"{DDRAGON_CDN}/{live_ver}/img/spell/{sid}.png", ver_dir / "spell" / f"{sid}.png"))

    splash_set = sorted(set(splash_champs) if splash_champs is not None else set(champ_ids))
    for cid in splash_set:
        clean = str(cid or "").strip()
        if clean:
            tasks.append(("splashes", f"{DDRAGON_CDN}/img/champion/splash/{clean}_0.jpg", cache_dir / "splash" / f"{clean}.jpg"))

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futs = {pool.submit(_download_to, url, dest, 8.0): kind for kind, url, dest in tasks}
        for fut in as_completed(futs):
            kind = futs[fut]
            try:
                res = fut.result()
                if res is not None:
                    counts[kind] += 1
                else:
                    counts["failed"] += 1
            except Exception:
                counts["failed"] += 1

    return counts
