"""Zero-friction GitHub auto-updater for Shark Gaming-Ligaen Broadcast.

Runs automatically on launch (``2_START_LIVE.bat`` / ``3_TEST_SIMULATION.bat``)
and standalone via ``UPDATE.bat`` so casters never have to re-download the repo.

Supports BOTH install styles safely:
1. **GitHub ZIP download (no Git needed)**:
   - Checks ``api.github.com/repos/KJHelgason/shark-league-broadcast/commits/main``
     against local ``.installed_version`` (3s timeout; skips instantly if offline).
   - Downloads ``main.zip`` (~1–2 MB) and updates all app files while strictly
     preserving caster-local files: ``obs_local.json``, ``.venv/``, ``music/``,
     ``broadcast/.runtime/``, ``broadcast/assets/ddragon/``, and existing
     ``broadcast/config/whisky_danish_league.json``.
2. **Git clone (``.git`` present)**:
   - Only runs ``git pull --ff-only`` when the working tree is clean so local
     developer edits are never overwritten.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import Any, Dict, Iterable, Optional, Tuple

REPO_OWNER = "KJHelgason"
REPO_NAME = "shark-league-broadcast"
REPO_BRANCH = "main"

COMMITS_API_URL = f"https://api.github.com/repos/{REPO_OWNER}/{REPO_NAME}/commits/{REPO_BRANCH}"
ARCHIVE_ZIP_URL = f"https://github.com/{REPO_OWNER}/{REPO_NAME}/archive/refs/heads/{REPO_BRANCH}.zip"
VERSION_FILE = ".installed_version"

# Paths (POSIX-normalized relative to repo root) that MUST NEVER be overwritten
# by the ZIP auto-updater so caster settings, passwords, music, venv & caches stay intact.
PRESERVED_EXACT = frozenset(
    {
        "obs_local.json",
        ".installed_version",
        "broadcast/config/whisky_danish_league.json",
    }
)
PRESERVED_PREFIXES = (
    ".venv/",
    ".git/",
    "music/",
    "recordings/",
    "data/ddragon_cache/",
    "data/vision_assets/",
    "broadcast/.runtime/",
    "broadcast/assets/ddragon/",
)


def _file_sha256(path: Path) -> str:
    if not path.is_file():
        return ""
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _is_preserved(rel_posix: str, root: Path) -> bool:
    norm = rel_posix.lstrip("/").replace("\\", "/")
    if not norm:
        return True
    for pref in PRESERVED_PREFIXES:
        if norm.startswith(pref):
            return True
    if norm in PRESERVED_EXACT:
        # Preserve if already present locally; allow first-time creation if missing
        return (root / norm).exists()
    return False


def fetch_remote_head(timeout_s: float = 3.0) -> Optional[Tuple[str, str]]:
    """Return ``(commit_sha, commit_message_first_line)`` from GitHub, or ``None`` if offline."""
    req = urllib.request.Request(
        COMMITS_API_URL,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "SharkBroadcast-AutoUpdater/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            if resp.status != 200:
                return None
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return None

    sha = str(data.get("sha") or "").strip()
    msg = str((data.get("commit") or {}).get("message") or "").splitlines()[0].strip() if isinstance(data.get("commit"), dict) else ""
    return (sha, msg) if sha else None


def apply_zip_bytes(
    root: Path,
    zip_bytes: bytes,
    new_sha: str,
) -> Dict[str, Any]:
    """Extract a GitHub branch ZIP archive onto ``root``, preserving local caster files."""
    req_before = _file_sha256(root / "requirements.txt")
    obs_before = _file_sha256(root / "obs" / "Shark_Gaming_Ligaen_OBS_Scenes.json")

    updated_files = 0
    skipped_files = 0

    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            # GitHub archives wrap everything inside "<repo>-<branch>/"
            parts = Path(info.filename).parts
            if len(parts) < 2:
                continue
            rel_posix = "/".join(parts[1:])
            if ".." in Path(rel_posix).parts:
                continue
            if _is_preserved(rel_posix, root):
                skipped_files += 1
                continue

            dest = (root / rel_posix).resolve()
            try:
                dest.relative_to(root.resolve())
            except ValueError:
                continue

            dest.parent.mkdir(parents=True, exist_ok=True)
            data = zf.read(info)
            try:
                dest.write_bytes(data)
                updated_files += 1
            except PermissionError:
                # e.g. a file currently locked by another process; skip without aborting update
                skipped_files += 1

    if new_sha:
        try:
            (root / VERSION_FILE).write_text(new_sha.strip() + "\n", encoding="utf-8")
        except OSError:
            pass

    req_after = _file_sha256(root / "requirements.txt")
    obs_after = _file_sha256(root / "obs" / "Shark_Gaming_Ligaen_OBS_Scenes.json")

    return {
        "updated": True,
        "method": "zip",
        "sha": new_sha,
        "updated_files": updated_files,
        "skipped_files": skipped_files,
        "requirements_changed": bool(req_after and req_after != req_before),
        "obs_scenes_changed": bool(obs_after and obs_after != obs_before),
    }


def _try_git_update(root: Path, *, quiet: bool = False) -> Dict[str, Any]:
    """Safely fast-forward a clean git checkout; never clobber local uncommitted work."""
    try:
        st = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=4,
        )
        if st.returncode != 0:
            return {"updated": False, "method": "git", "reason": "git_unavailable"}
        if st.stdout.strip():
            return {"updated": False, "method": "git", "reason": "dirty_worktree"}

        req_before = _file_sha256(root / "requirements.txt")
        obs_before = _file_sha256(root / "obs" / "Shark_Gaming_Ligaen_OBS_Scenes.json")
        head_before = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=4,
        ).stdout.strip()

        pull = subprocess.run(
            ["git", "pull", "--ff-only", "origin", REPO_BRANCH],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=12,
        )
        if pull.returncode != 0:
            return {"updated": False, "method": "git", "reason": "pull_skipped"}

        head_after = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=4,
        ).stdout.strip()

        changed = bool(head_after and head_after != head_before)
        if changed and not quiet:
            print(f"[+] Updated via git to {head_after[:7]}!")
        return {
            "updated": changed,
            "method": "git",
            "sha": head_after,
            "requirements_changed": _file_sha256(root / "requirements.txt") != req_before,
            "obs_scenes_changed": _file_sha256(root / "obs" / "Shark_Gaming_Ligaen_OBS_Scenes.json") != obs_before,
        }
    except Exception as exc:
        return {"updated": False, "method": "git", "reason": str(exc)}


def check_and_apply_update(
    root: Path,
    *,
    force: bool = False,
    quiet: bool = False,
    timeout_s: float = 3.0,
) -> Dict[str, Any]:
    """Check GitHub for a newer commit on ``main`` and auto-apply cleanly."""
    root = Path(root).resolve()

    if (root / ".git").exists():
        res = _try_git_update(root, quiet=quiet)
        if res.get("reason") != "git_unavailable":
            return res

    remote = fetch_remote_head(timeout_s=timeout_s)
    if remote is None:
        if not quiet:
            print("[i] Auto-update check skipped (offline or GitHub unreachable).")
        return {"updated": False, "method": "zip", "reason": "offline"}

    remote_sha, commit_msg = remote
    ver_file = root / VERSION_FILE
    local_sha = ver_file.read_text(encoding="utf-8").strip() if ver_file.is_file() else ""

    if not force and local_sha == remote_sha:
        if not quiet:
            print(f"[+] Already up to date ({remote_sha[:7]}).")
        return {"updated": False, "method": "zip", "sha": remote_sha, "reason": "up_to_date"}

    if not quiet:
        short = remote_sha[:7]
        summary = f" — {commit_msg}" if commit_msg else ""
        print(f"[+] Downloading update {short}{summary} ...")

    req = urllib.request.Request(
        ARCHIVE_ZIP_URL,
        headers={"User-Agent": "SharkBroadcast-AutoUpdater/1.0"},
    )
    try:
        with urllib.request.urlopen(req, timeout=max(15.0, timeout_s * 5)) as resp:
            if resp.status != 200:
                return {"updated": False, "method": "zip", "reason": f"http_{resp.status}"}
            zip_bytes = resp.read()
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        if not quiet:
            print(f"[i] Update download skipped ({exc}). Launching current version.")
        return {"updated": False, "method": "zip", "reason": "download_failed"}

    res = apply_zip_bytes(root, zip_bytes, remote_sha)
    if not quiet:
        print(f"[+] Updated {res['updated_files']} files to {remote_sha[:7]}! (Your OBS password, music & settings were preserved.)")
        if res.get("obs_scenes_changed"):
            print("[i] Tip: obs\\Shark_Gaming_Ligaen_OBS_Scenes.json was updated (re-import in OBS only if new scenes/sources were added).")
    return res


def sync_requirements_if_needed(root: Path, python_exe: Optional[str] = None) -> None:
    """Install any new Python dependencies if requirements.txt changed."""
    exe = python_exe or sys.executable
    req_file = root / "requirements.txt"
    if not req_file.is_file():
        return
    print("[+] Updating Python dependencies (requirements.txt changed)...")
    subprocess.run(
        [exe, "-m", "pip", "install", "-r", str(req_file), "--disable-pip-version-check", "--quiet"],
        cwd=str(root),
        check=False,
    )


def main(argv: Optional[Iterable[str]] = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Auto-update Shark Gaming-Ligaen Broadcast from GitHub.")
    parser.add_argument("--force", action="store_true", help="Re-download latest main even if SHA matches.")
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args(list(argv) if argv is not None else None)

    root = Path(__file__).resolve().parents[1]
    res = check_and_apply_update(root, force=args.force, quiet=args.quiet)
    if res.get("updated") and res.get("requirements_changed"):
        sync_requirements_if_needed(root)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
