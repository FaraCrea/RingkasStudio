"""Publishes dist_installer/RingkasStudio-Setup.exe as a GitHub release.

    python tools/publish_release.py [--repo owner/name] [--token-file PATH] [--no-meta]

Token is read from tools/.github_token by default (kept OUTSIDE the app and
never printed). Version comes from src/app_paths.APP_VERSION (tag vX.Y.Z).
Uploads the installer plus latest.json ({version, sha256, size}) which the
in-app updater verifies the download against.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))
from app_paths import APP_VERSION  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("--repo", default="FaraCrea/RingkasStudio_Releases")
ap.add_argument("--token-file", default=os.path.join(ROOT, "tools", ".github_token"))
ap.add_argument("--no-meta", action="store_true", help="skip latest.json (legacy v2.0.0 clients)")
ap.add_argument("--notes", default="")
args = ap.parse_args()

token = open(args.token_file, encoding="utf-8").read().strip()
installer = os.path.join(ROOT, "dist_installer", "RingkasStudio-Setup.exe")
data = open(installer, "rb").read()
sha = hashlib.sha256(data).hexdigest()
tag = f"v{APP_VERSION}"
H = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json", "User-Agent": "ringkas-publish"}


def call(url, body=None, method=None, ctype="application/json", timeout=120):
    req = urllib.request.Request(url, body, {**H, "Content-Type": ctype}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        raise SystemExit(f"HTTP {e.code} on {url.split('?')[0]}: {e.read().decode()[:300]}")


api = f"https://api.github.com/repos/{args.repo}"
try:
    existing = call(f"{api}/releases/tags/{tag}")
    raise SystemExit(f"Release {tag} sudah ada di {args.repo} — naikkan APP_VERSION dulu.")
except SystemExit as e:
    if "HTTP 404" not in str(e):
        raise
rel = call(f"{api}/releases", json.dumps({
    "tag_name": tag, "name": f"Ringkas Studio {APP_VERSION}", "draft": True,
    "body": args.notes or f"Ringkas Studio {APP_VERSION}"}).encode())
up = f"https://uploads.github.com/repos/{args.repo}/releases/{rel['id']}/assets?name="
call(up + "RingkasStudio-Setup.exe", data, "POST", "application/octet-stream", 3600)
if not args.no_meta:
    meta = json.dumps({"version": APP_VERSION, "sha256": sha, "size": len(data)}).encode()
    call(up + "latest.json", meta, "POST", "application/json")
# publish only after every asset is attached, so clients never see a half release
call(f"{api}/releases/{rel['id']}", json.dumps({"draft": False}).encode(), "PATCH")
print(f"published {tag} to {args.repo} sha256={sha[:12]}…")
