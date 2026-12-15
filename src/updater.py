"""Auto-update via GitHub Releases. Pure logic (no Qt).

Updates come from a PUBLIC releases-only repo, so no token is embedded or
needed. Release convention: tag `vX.Y.Z`, with two assets: the installer
`RingkasStudio-Setup.exe` and `latest.json` ({version, sha256, size}); the
download is verified against that sha256 before it is run.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request

from app_paths import APP_VERSION, user_data_dir

ASSET_NAME = "RingkasStudio-Setup.exe"
META_NAME = "latest.json"
_DEFAULT_REPO = "FaraCrea/RingkasStudio_Releases"
def _settings_path() -> str:
    return os.path.join(user_data_dir(), "settings.json")


def load_settings() -> dict:
    try:
        with open(_settings_path(), "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_settings(data: dict) -> None:
    with open(_settings_path(), "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


_LEGACY_REPO = "FaraCrea/RingkasStudio"  # old private repo (v2.0.0): ignore a saved copy of it


def get_repo() -> str:
    repo = normalize_repo(load_settings().get("update_repo") or "")
    return repo if repo and repo.lower() != _LEGACY_REPO.lower() else _DEFAULT_REPO


def save_repo(repo: str) -> None:
    s = load_settings()
    s["update_repo"] = normalize_repo(repo)
    s.pop("update_token", None)  # legacy: tokens are no longer used
    save_settings(s)


def normalize_repo(repo: str) -> str:
    """Accepts 'owner/name' or a full github.com URL."""
    repo = repo.strip()
    m = re.search(r"github\.com[/:]+([^/\s]+)/([^/\s]+?)(?:\.git)?/?$", repo)
    if m:
        return f"{m.group(1)}/{m.group(2)}"
    return repo.strip("/")


def _ver_tuple(v: str) -> tuple:
    return tuple(int(x) for x in re.findall(r"\d+", v)[:4]) or (0,)


def is_newer(latest: str, current: str = APP_VERSION) -> bool:
    return _ver_tuple(latest) > _ver_tuple(current)


def _request(url: str, accept: str = "application/vnd.github+json", timeout: int = 15):
    req = urllib.request.Request(url, headers={
        "Accept": accept,
        "User-Agent": "RingkasStudio-Updater",
        "X-GitHub-Api-Version": "2022-11-28",
    })
    return urllib.request.urlopen(req, timeout=timeout)


def _get_json(url: str):
    with _request(url) as r:
        return json.loads(r.read().decode("utf-8"))


def check(repo: str | None = None) -> dict:
    """Returns {status, message, latest?, notes?, asset_url?, sha256?, size?}.
    status: 'update' | 'uptodate' | 'notfound' (repo wrong/private) |
    'noasset' | 'network' (offline/timeout/rate-limited)."""
    repo = normalize_repo(repo if repo is not None else get_repo())
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
        return {"status": "notfound", "message": "Format repo salah — pakai pemilik/nama-repo."}
    base = f"https://api.github.com/repos/{repo}"
    try:
        try:
            rel = _get_json(f"{base}/releases/latest")
        except urllib.error.HTTPError as e:
            if e.code == 404:
                try:  # repo reachable but no release published yet?
                    _get_json(base)
                    return {"status": "uptodate", "message": "Belum ada rilis di repo."}
                except urllib.error.HTTPError:
                    return {"status": "notfound", "message": "Repo update tidak ditemukan (salah nama atau bersifat privat)."}
            raise
    except urllib.error.HTTPError as e:
        return {"status": "network", "message": f"Server GitHub membalas {e.code}."}
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        return {"status": "network", "message": f"Tidak bisa terhubung: {getattr(e, 'reason', e)}"}
    except ValueError:
        return {"status": "network", "message": "Balasan GitHub tidak valid."}

    latest = str(rel.get("tag_name") or "").lstrip("vV")
    if not latest or not is_newer(latest):
        return {"status": "uptodate", "message": f"Sudah versi terbaru (v{APP_VERSION}).", "latest": latest}
    assets = {a.get("name"): a for a in rel.get("assets", [])}
    inst, meta = assets.get(ASSET_NAME), assets.get(META_NAME)
    if not inst or not meta:
        return {"status": "noasset", "message": f"Rilis v{latest} belum lengkap (butuh {ASSET_NAME} dan {META_NAME}).", "latest": latest}
    try:
        with urllib.request.urlopen(urllib.request.Request(
                meta["browser_download_url"], headers={"User-Agent": "RingkasStudio-Updater"}), timeout=15) as r:
            info = json.loads(r.read().decode("utf-8"))
        sha = str(info["sha256"]).lower()
        if not re.fullmatch(r"[0-9a-f]{64}", sha):
            raise ValueError
    except (OSError, ValueError, KeyError):
        return {"status": "network", "message": "Berkas verifikasi rilis tidak bisa dibaca."}
    return {
        "status": "update", "message": f"Versi baru tersedia: v{latest}", "latest": latest,
        "notes": rel.get("body") or "", "asset_url": inst["browser_download_url"],
        "sha256": sha, "size": int(inst.get("size") or 0),
    }


def download(asset_url: str, dest: str, sha256: str, progress_cb=None) -> str:
    """Downloads the installer and refuses to keep it unless its sha256 matches
    the value published in latest.json."""
    req = urllib.request.Request(asset_url, headers={"User-Agent": "RingkasStudio-Updater"})
    tmp = dest + ".part"
    digest = hashlib.sha256()
    total = got = 0
    with urllib.request.urlopen(req, timeout=30) as resp, open(tmp, "wb") as f:
        total = int(resp.headers.get("Content-Length") or 0)
        while True:
            chunk = resp.read(1 << 20)
            if not chunk:
                break
            f.write(chunk)
            digest.update(chunk)
            got += len(chunk)
            if progress_cb and total:
                progress_cb(got * 100.0 / total)
    if (total and got != total) or digest.hexdigest() != sha256.lower():
        os.remove(tmp)
        raise RuntimeError("Berkas unduhan tidak cocok dengan hash rilis — dibatalkan demi keamanan.")
    os.replace(tmp, dest)
    return dest


def launch_installer(path: str) -> None:
    """Runs the Inno installer silently (it closes this app and relaunches the
    new one), detached so it survives our exit."""
    flags = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    subprocess.Popen(
        [path, "/SILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/CLOSEAPPLICATIONS"],
        creationflags=flags, close_fds=True, stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
