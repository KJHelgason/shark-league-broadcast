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
from typing import Dict, Iterable, List, Literal, Optional, Tuple
import re

import requests

logger = logging.getLogger("broadcast.ddragon")

DDRAGON_VERSIONS_URL = "https://ddragon.leagueoflegends.com/api/versions.json"
DDRAGON_CDN = "https://ddragon.leagueoflegends.com/cdn"
CDRAGON_VO_BASE = "https://raw.communitydragon.org/latest/plugins/rcp-be-lol-game-data/global/default/v1"
DEFAULT_FALLBACK_VER = "15.24.1"
_DEFAULT_CACHE_DIR = Path(__file__).resolve().parents[2] / "data" / "ddragon_cache"
_DEFAULT_VISION_DIR = Path(__file__).resolve().parents[2] / "data" / "vision_assets"

_VERSION_LOCK = threading.Lock()
_CACHED_LIVE_VER: Optional[str] = None
_FETCH_SESSION: Optional[requests.Session] = None
_MISS_CACHE: set[str] = set()
_CHAMP_KEY_MAP_LOCK = threading.Lock()
_CHAMP_KEY_MAP: Optional[Dict[str, str]] = None
_RUNES_MAP_LOCK = threading.Lock()
_RUNES_MAP_CACHE: Optional[Dict[str, str]] = None

# Offline-safe static fallback for all 5 Rune Trees + major Keystones
_STATIC_RUNES_FALLBACK: Dict[str, str] = {
    # 5 Rune Trees
    "precision": f"{DDRAGON_CDN}/img/perk-images/Styles/7201_Precision.png",
    "8000": f"{DDRAGON_CDN}/img/perk-images/Styles/7201_Precision.png",
    "domination": f"{DDRAGON_CDN}/img/perk-images/Styles/7200_Domination.png",
    "8100": f"{DDRAGON_CDN}/img/perk-images/Styles/7200_Domination.png",
    "sorcery": f"{DDRAGON_CDN}/img/perk-images/Styles/7202_Sorcery.png",
    "8200": f"{DDRAGON_CDN}/img/perk-images/Styles/7202_Sorcery.png",
    "resolve": f"{DDRAGON_CDN}/img/perk-images/Styles/7204_Resolve.png",
    "8400": f"{DDRAGON_CDN}/img/perk-images/Styles/7204_Resolve.png",
    "inspiration": f"{DDRAGON_CDN}/img/perk-images/Styles/7203_Whimsy.png",
    "whimsy": f"{DDRAGON_CDN}/img/perk-images/Styles/7203_Whimsy.png",
    "8300": f"{DDRAGON_CDN}/img/perk-images/Styles/7203_Whimsy.png",
    # Precision Keystones
    "press the attack": f"{DDRAGON_CDN}/img/perk-images/Styles/Precision/PressTheAttack/PressTheAttack.png",
    "presstheattack": f"{DDRAGON_CDN}/img/perk-images/Styles/Precision/PressTheAttack/PressTheAttack.png",
    "8005": f"{DDRAGON_CDN}/img/perk-images/Styles/Precision/PressTheAttack/PressTheAttack.png",
    "lethal tempo": f"{DDRAGON_CDN}/img/perk-images/Styles/Precision/LethalTempo/LethalTempoTemp.png",
    "lethaltempo": f"{DDRAGON_CDN}/img/perk-images/Styles/Precision/LethalTempo/LethalTempoTemp.png",
    "8008": f"{DDRAGON_CDN}/img/perk-images/Styles/Precision/LethalTempo/LethalTempoTemp.png",
    "fleet footwork": f"{DDRAGON_CDN}/img/perk-images/Styles/Precision/FleetFootwork/FleetFootwork.png",
    "fleetfootwork": f"{DDRAGON_CDN}/img/perk-images/Styles/Precision/FleetFootwork/FleetFootwork.png",
    "8021": f"{DDRAGON_CDN}/img/perk-images/Styles/Precision/FleetFootwork/FleetFootwork.png",
    "conqueror": f"{DDRAGON_CDN}/img/perk-images/Styles/Precision/Conqueror/Conqueror.png",
    "8010": f"{DDRAGON_CDN}/img/perk-images/Styles/Precision/Conqueror/Conqueror.png",
    # Domination Keystones
    "electrocute": f"{DDRAGON_CDN}/img/perk-images/Styles/Domination/Electrocute/Electrocute.png",
    "8112": f"{DDRAGON_CDN}/img/perk-images/Styles/Domination/Electrocute/Electrocute.png",
    "dark harvest": f"{DDRAGON_CDN}/img/perk-images/Styles/Domination/DarkHarvest/DarkHarvest.png",
    "darkharvest": f"{DDRAGON_CDN}/img/perk-images/Styles/Domination/DarkHarvest/DarkHarvest.png",
    "8128": f"{DDRAGON_CDN}/img/perk-images/Styles/Domination/DarkHarvest/DarkHarvest.png",
    "hail of blades": f"{DDRAGON_CDN}/img/perk-images/Styles/Domination/HailOfBlades/HailOfBlades.png",
    "hailofblades": f"{DDRAGON_CDN}/img/perk-images/Styles/Domination/HailOfBlades/HailOfBlades.png",
    "9923": f"{DDRAGON_CDN}/img/perk-images/Styles/Domination/HailOfBlades/HailOfBlades.png",
    # Sorcery Keystones
    "summon aery": f"{DDRAGON_CDN}/img/perk-images/Styles/Sorcery/SummonAery/SummonAery.png",
    "summonaery": f"{DDRAGON_CDN}/img/perk-images/Styles/Sorcery/SummonAery/SummonAery.png",
    "8214": f"{DDRAGON_CDN}/img/perk-images/Styles/Sorcery/SummonAery/SummonAery.png",
    "arcane comet": f"{DDRAGON_CDN}/img/perk-images/Styles/Sorcery/ArcaneComet/ArcaneComet.png",
    "arcanecomet": f"{DDRAGON_CDN}/img/perk-images/Styles/Sorcery/ArcaneComet/ArcaneComet.png",
    "8229": f"{DDRAGON_CDN}/img/perk-images/Styles/Sorcery/ArcaneComet/ArcaneComet.png",
    "phase rush": f"{DDRAGON_CDN}/img/perk-images/Styles/Sorcery/PhaseRush/PhaseRush.png",
    "phaserush": f"{DDRAGON_CDN}/img/perk-images/Styles/Sorcery/PhaseRush/PhaseRush.png",
    "8230": f"{DDRAGON_CDN}/img/perk-images/Styles/Sorcery/PhaseRush/PhaseRush.png",
    # Resolve Keystones
    "grasp of the undying": f"{DDRAGON_CDN}/img/perk-images/Styles/Resolve/GraspOfTheUndying/GraspOfTheUndying.png",
    "graspoftheundying": f"{DDRAGON_CDN}/img/perk-images/Styles/Resolve/GraspOfTheUndying/GraspOfTheUndying.png",
    "8437": f"{DDRAGON_CDN}/img/perk-images/Styles/Resolve/GraspOfTheUndying/GraspOfTheUndying.png",
    "aftershock": f"{DDRAGON_CDN}/img/perk-images/Styles/Resolve/VeteranAftershock/VeteranAftershock.png",
    "veteranaftershock": f"{DDRAGON_CDN}/img/perk-images/Styles/Resolve/VeteranAftershock/VeteranAftershock.png",
    "8439": f"{DDRAGON_CDN}/img/perk-images/Styles/Resolve/VeteranAftershock/VeteranAftershock.png",
    "guardian": f"{DDRAGON_CDN}/img/perk-images/Styles/Resolve/Guardian/Guardian.png",
    "8465": f"{DDRAGON_CDN}/img/perk-images/Styles/Resolve/Guardian/Guardian.png",
    # Inspiration Keystones
    "glacial augment": f"{DDRAGON_CDN}/img/perk-images/Styles/Inspiration/GlacialAugment/GlacialAugment.png",
    "glacialaugment": f"{DDRAGON_CDN}/img/perk-images/Styles/Inspiration/GlacialAugment/GlacialAugment.png",
    "8351": f"{DDRAGON_CDN}/img/perk-images/Styles/Inspiration/GlacialAugment/GlacialAugment.png",
    "unsealed spellbook": f"{DDRAGON_CDN}/img/perk-images/Styles/Inspiration/UnsealedSpellbook/UnsealedSpellbook.png",
    "unsealedspellbook": f"{DDRAGON_CDN}/img/perk-images/Styles/Inspiration/UnsealedSpellbook/UnsealedSpellbook.png",
    "8360": f"{DDRAGON_CDN}/img/perk-images/Styles/Inspiration/UnsealedSpellbook/UnsealedSpellbook.png",
    "first strike": f"{DDRAGON_CDN}/img/perk-images/Styles/Inspiration/FirstStrike/FirstStrike.png",
    "firststrike": f"{DDRAGON_CDN}/img/perk-images/Styles/Inspiration/FirstStrike/FirstStrike.png",
    "8369": f"{DDRAGON_CDN}/img/perk-images/Styles/Inspiration/FirstStrike/FirstStrike.png",
}

# Offline fallback numeric champion keys for popular pro champions
_STATIC_CHAMP_KEYS: Dict[str, str] = {
    "aatrox": "266", "ahri": "103", "akali": "84", "alistar": "12", "ambessa": "799",
    "annie": "1", "aphelios": "523", "ashe": "22", "aurora": "893", "azir": "268",
    "bard": "432", "blitzcrank": "53", "braum": "201", "caitlyn": "51", "camille": "164",
    "corki": "42", "darius": "122", "diana": "131", "draven": "119", "ekko": "245",
    "elise": "60", "ezreal": "81", "fiora": "114", "galio": "3", "gangplank": "41",
    "gnar": "150", "gragas": "79", "graves": "104", "gwen": "887", "hwei": "910",
    "irelia": "39", "jarvaniv": "59", "jax": "24", "jayce": "126", "jhin": "202",
    "jinx": "222", "kaisa": "145", "kalista": "429", "karma": "43", "kennen": "85",
    "khazix": "121", "kindred": "203", "ksante": "897", "leblanc": "7", "leesin": "64",
    "leona": "89", "lillia": "876", "lissandra": "127", "lucian": "236", "lulu": "117",
    "lux": "99", "maokai": "57", "mel": "800", "milio": "902", "missfortune": "21",
    "monkeyking": "62", "wukong": "62", "mordekaiser": "82", "nautilus": "111", "neeko": "518",
    "nidalee": "76", "nocturne": "56", "orianna": "61", "ornn": "516", "pantheon": "80",
    "poppy": "78", "pyke": "555", "rakan": "497", "reksai": "421", "rell": "526",
    "renata": "888", "renataglasc": "888", "renekton": "58", "rumble": "68", "ryze": "13",
    "sejuani": "113", "senna": "235", "sett": "875", "sivir": "15", "skarner": "72",
    "smolder": "901", "sylas": "517", "syndra": "134", "tahmkench": "223", "taliyah": "163",
    "thresh": "412", "tristana": "18", "trundle": "48", "twistedfate": "4", "varus": "110",
    "vayne": "67", "vi": "254", "viego": "234", "viktor": "112", "volibear": "106",
    "xayah": "498", "xinzhao": "5", "yasuo": "157", "yone": "777", "yunara": "804",
    "yuumi": "350", "zaahen": "805", "zeri": "221", "ziggs": "115", "zyra": "143",
}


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


def _norm_lookup_key(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(text or "").strip().lower())


def _load_champ_numeric_key_map(cache_dir: Optional[Path] = None) -> Dict[str, str]:
    """Build {normalized_champ_id_or_name: numeric_ddragon_key} from local/remote champion.json."""
    global _CHAMP_KEY_MAP
    with _CHAMP_KEY_MAP_LOCK:
        if _CHAMP_KEY_MAP is not None:
            return _CHAMP_KEY_MAP

        mapping: Dict[str, str] = dict(_STATIC_CHAMP_KEYS)
        cdir = Path(cache_dir) if cache_dir is not None else _DEFAULT_CACHE_DIR

        champ_json_candidates: List[Path] = []
        for root in (cdir, _DEFAULT_VISION_DIR):
            if root.is_dir():
                champ_json_candidates.extend(sorted(root.glob("*/champion.json"), reverse=True))
                direct = root / "champion.json"
                if direct.is_file():
                    champ_json_candidates.append(direct)

        loaded_from_disk = False
        for path in champ_json_candidates:
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                data = raw.get("data") if isinstance(raw, dict) else None
                if isinstance(data, dict) and data:
                    for cid, entry in data.items():
                        if not isinstance(entry, dict):
                            continue
                        num_key = str(entry.get("key") or "").strip()
                        if not num_key.isdigit():
                            continue
                        for alias in (cid, entry.get("id"), entry.get("name")):
                            nk = _norm_lookup_key(str(alias or ""))
                            if nk:
                                mapping[nk] = num_key
                    loaded_from_disk = True
                    break
            except Exception:
                continue

        if not loaded_from_disk:
            # Best-effort single fetch of champion.json into cache_dir
            try:
                live_ver = get_live_ddragon_version(cdir)
                dest = cdir / "16.22.1" / "champion.json"
                p = _download_to(f"{DDRAGON_CDN}/{live_ver}/data/en_US/champion.json", dest, timeout=5.0)
                if p is not None:
                    raw = json.loads(p.read_text(encoding="utf-8"))
                    for cid, entry in (raw.get("data") or {}).items():
                        num_key = str((entry or {}).get("key") or "").strip()
                        if num_key.isdigit():
                            for alias in (cid, entry.get("id"), entry.get("name")):
                                nk = _norm_lookup_key(str(alias or ""))
                                if nk:
                                    mapping[nk] = num_key
            except Exception as exc:
                logger.debug("DDragon champion.json fallback fetch failed: %s", exc)

        # Common aliases
        if "monkeyking" in mapping:
            mapping.setdefault("wukong", mapping["monkeyking"])
        if "renata" in mapping:
            mapping.setdefault("renataglasc", mapping["renata"])

        _CHAMP_KEY_MAP = mapping
        return _CHAMP_KEY_MAP


def resolve_champ_numeric_key(champ_key_or_id: str, cache_dir: Optional[Path] = None) -> Optional[str]:
    """Map champion name/DDragon key (e.g. 'Ahri', 'MonkeyKing', 'Wukong', '103') to numeric key."""
    raw = str(champ_key_or_id or "").strip()
    if not raw:
        return None
    if raw.isdigit():
        return raw
    nk = _norm_lookup_key(raw)
    if not nk:
        return None
    table = _load_champ_numeric_key_map(cache_dir=cache_dir)
    return table.get(nk)


def ensure_champ_vo(
    champ_key_or_id: str,
    kind: Literal["pick", "ban"] = "pick",
    cache_dir: Optional[Path] = None,
) -> Optional[Path]:
    """Download & cache CommunityDragon champion pick/ban voice line (.ogg).

    Caches locally under ``<cache_dir>/vo/{pick|ban}/{numeric_key}.ogg`` so repeat
    drafts and match days play instantaneously and offline. Returns ``None`` cleanly
    if the champion key is unknown or CommunityDragon is unreachable.
    """
    cdir = Path(cache_dir) if cache_dir is not None else _DEFAULT_CACHE_DIR
    norm_kind: Literal["pick", "ban"] = "ban" if str(kind or "pick").strip().lower() == "ban" else "pick"
    num_key = resolve_champ_numeric_key(champ_key_or_id, cache_dir=cdir)
    if not num_key:
        return None

    dest = cdir / "vo" / norm_kind / f"{num_key}.ogg"
    if dest.is_file() and dest.stat().st_size > 100:
        return dest

    endpoint = "champion-ban-vo" if norm_kind == "ban" else "champion-choose-vo"
    url = f"{CDRAGON_VO_BASE}/{endpoint}/{num_key}.ogg"
    return _download_to(url, dest, timeout=6.0)


def get_runes_map(cache_dir: Optional[Path] = None) -> Dict[str, str]:
    """Return ``{rune_or_tree_name_lower: icon_url}`` from DDragon runesReforged.json.

    Always merges with a built-in static fallback for all 5 Rune Trees and all 17
    Keystones so offline broadcasts and tests always get valid Riot CDN icon URLs.
    """
    global _RUNES_MAP_CACHE
    cdir = Path(cache_dir) if cache_dir is not None else _DEFAULT_CACHE_DIR

    with _RUNES_MAP_LOCK:
        if _RUNES_MAP_CACHE is not None and cache_dir is None:
            return dict(_RUNES_MAP_CACHE)

        out: Dict[str, str] = dict(_STATIC_RUNES_FALLBACK)
        runes_json_path: Optional[Path] = None
        for cand in (
            cdir / "runesReforged.json",
            cdir / "16.22.1" / "runesReforged.json",
            _DEFAULT_VISION_DIR / "16.22.1" / "runesReforged.json",
        ):
            if cand.is_file() and cand.stat().st_size > 100:
                runes_json_path = cand
                break

        if runes_json_path is None:
            try:
                live_ver = get_live_ddragon_version(cdir)
                runes_json_path = _download_to(
                    f"{DDRAGON_CDN}/{live_ver}/data/en_US/runesReforged.json",
                    cdir / "runesReforged.json",
                    timeout=5.0,
                )
            except Exception as exc:
                logger.debug("runesReforged.json fetch failed: %s", exc)

        if runes_json_path is not None and runes_json_path.is_file():
            try:
                trees = json.loads(runes_json_path.read_text(encoding="utf-8"))
                if isinstance(trees, list):
                    for tree in trees:
                        if not isinstance(tree, dict):
                            continue
                        t_icon = str(tree.get("icon") or "").lstrip("/")
                        if t_icon:
                            t_url = f"{DDRAGON_CDN}/img/{t_icon}"
                            for alias in (tree.get("name"), tree.get("key"), tree.get("id")):
                                txt = str(alias or "").strip().lower()
                                if txt:
                                    out[txt] = t_url
                                    compact = _norm_lookup_key(txt)
                                    if compact:
                                        out[compact] = t_url
                        for slot in tree.get("slots") or []:
                            for rune in (slot or {}).get("runes") or []:
                                if not isinstance(rune, dict):
                                    continue
                                r_icon = str(rune.get("icon") or "").lstrip("/")
                                if not r_icon:
                                    continue
                                r_url = f"{DDRAGON_CDN}/img/{r_icon}"
                                for alias in (rune.get("name"), rune.get("key"), rune.get("id")):
                                    txt = str(alias or "").strip().lower()
                                    if txt:
                                        out[txt] = r_url
                                        compact = _norm_lookup_key(txt)
                                        if compact:
                                            out[compact] = r_url
            except Exception as exc:
                logger.debug("runesReforged.json parse error: %s", exc)

        if cache_dir is None:
            _RUNES_MAP_CACHE = dict(out)
        return out
