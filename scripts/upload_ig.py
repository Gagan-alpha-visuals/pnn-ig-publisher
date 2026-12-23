#!/usr/bin/env python3
"""
PNN Standalone Instagram Reels Publisher (GitHub Pages temp host).
- Downloads single MP4 OR chunked manifest (.chunks.json, pnn_chunked_video_v1.0)
  from Google Drive using drive.readonly token.
- Temporarily hosts the raw MP4 on GitHub Pages (gh-pages branch) with HTTP 200
  direct video/mp4 verification (no redirects).
- Creates IG Reel container via video_url, polls until FINISHED, publishes,
  and deletes the temporary MP4 from gh-pages.
"""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import requests

GRAPH_VERSION = "v27.0"


def raise_for_meta(resp: requests.Response, step: str) -> None:
    if not resp.ok:
        raise RuntimeError(f"[{step}] HTTP {resp.status_code}: {resp.text}")


def get_google_access_token() -> str:
    resp = requests.post(
        "https://oauth2.googleapis.com/token",
        data={
            "client_id": os.environ["GOOGLE_CLIENT_ID"],
            "client_secret": os.environ["GOOGLE_CLIENT_SECRET"],
            "refresh_token": os.environ["GOOGLE_REFRESH_TOKEN"],
            "grant_type": "refresh_token",
        },
        timeout=60,
    )
    resp.raise_for_status()
    token = resp.json().get("access_token")
    if not token:
        raise RuntimeError(f"Failed to get Google token: {resp.text[:300]}")
    return token


def download_drive_file(file_id: str, out_path: str, google_token: str) -> str:
    url = f"https://www.googleapis.com/drive/v3/files/{file_id}?alt=media&supportsAllDrives=true"
    headers = {"Authorization": f"Bearer {google_token}"}
    with requests.get(url, headers=headers, stream=True, timeout=300) as resp:
        resp.raise_for_status()
        with open(out_path, "wb") as f:
            for chunk in resp.iter_content(chunk_size=1024 * 1024):
                if chunk:
                    f.write(chunk)
    return out_path


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def download_video_smart(file_id: str, out_mp4: str, google_token: str) -> str:
    tmp_path = out_mp4 + ".raw"
    download_drive_file(file_id, tmp_path, google_token)

    with open(tmp_path, "rb") as f:
        head = f.read(64)

    if not head.lstrip().startswith(b"{"):
        os.replace(tmp_path, out_mp4)
        print(f"[Drive] Downloaded single MP4 ({os.path.getsize(out_mp4)} bytes)")
        return out_mp4

    with open(tmp_path, "r", encoding="utf-8") as f:
        meta = json.load(f)

    if meta.get("schema_version") != "pnn_chunked_video_v1.0":
        os.replace(tmp_path, out_mp4)
        return out_mp4

    chunks = meta["chunks"]
    print(f"[Drive] Reassembling {len(chunks)} lossless chunks for {meta.get('original_filename')}...")
    part_dir = os.path.dirname(out_mp4)
    with open(out_mp4, "wb") as merged:
        for idx, ch in enumerate(chunks, start=1):
            part_path = os.path.join(part_dir, f"part_{idx:03d}.bin")
            download_drive_file(ch["drive_file_id"], part_path, google_token)
            if ch.get("sha256") and sha256_file(part_path) != ch["sha256"]:
                raise RuntimeError(f"Chunk {idx} SHA256 mismatch!")
            with open(part_path, "rb") as pf:
                shutil.copyfileobj(pf, merged)
            os.remove(part_path)

    expected_sha = meta.get("original_sha256")
    if expected_sha and sha256_file(out_mp4) != expected_sha:
        raise RuntimeError("Reassembled MP4 SHA256 mismatch!")

    os.remove(tmp_path)
    print(f"[Drive] Lossless reassembly verified ({os.path.getsize(out_mp4)} bytes, SHA256 OK)")
    return out_mp4


def git_run(cmd: list[str], cwd: str) -> str:
    res = subprocess.run(cmd, cwd=cwd, text=True, capture_output=True)
    if res.returncode != 0:
        raise RuntimeError(f"Git failed ({' '.join(cmd)}): {res.stderr.strip() or res.stdout.strip()}")
    return res.stdout.strip()


def setup_gh_pages_repo(work_dir: str, repo_slug: str, gh_token: str) -> str:
    remote_url = f"https://x-access-token:{gh_token}@github.com/{repo_slug}.git"
    os.makedirs(work_dir, exist_ok=True)
    git_run(["git", "init"], work_dir)
    git_run(["git", "config", "user.name", "pnn-ig-bot"], work_dir)
    git_run(["git", "config", "user.email", "pnn-ig-bot@users.noreply.github.com"], work_dir)
    git_run(["git", "remote", "add", "origin", remote_url], work_dir)

    ls_out = git_run(["git", "ls-remote", "--heads", "origin", "gh-pages"], work_dir)
    if ls_out:
        git_run(["git", "fetch", "origin", "gh-pages"], work_dir)
        git_run(["git", "checkout", "-B", "gh-pages", "origin/gh-pages"], work_dir)
    else:
        git_run(["git", "checkout", "--orphan", "gh-pages"], work_dir)

    # Ensure privacy.html & index.html exist for Google Cloud Console Verification
    privacy_path = os.path.join(work_dir, "privacy.html")
    if not os.path.exists(privacy_path):
        with open(privacy_path, "w", encoding="utf-8") as f:
            f.write(
                "<!doctype html><html><head><meta charset='utf-8'><title>PNN Privacy Policy</title></head>"
                "<body><h1>Privacy Policy — PNN Auto Scheduler</h1>"
                "<p>This private automation app accesses only the owner's own Google Drive and YouTube "
                "accounts to publish scheduled PNN news videos. No third-party user data is collected, "
                "stored, or shared.</p></body></html>"
            )
    index_path = os.path.join(work_dir, "index.html")
    if not os.path.exists(index_path):
        with open(index_path, "w", encoding="utf-8") as f:
            f.write("<!doctype html><html><body>PNN IG Publisher</body></html>")
    return remote_url


def wait_for_pages_mp4(url: str, timeout_sec: int = 240) -> None:
    print(f"[Pages] Waiting for direct MP4 URL: {url}")
    start = time.time()
    while time.time() - start < timeout_sec:
        try:
            r = requests.head(url, allow_redirects=False, timeout=20)
            ctype = (r.headers.get("content-type") or "").lower()
            clen = int(r.headers.get("content-length") or 0)
            print(f"[Pages] HEAD {r.status_code} | type={ctype} | len={clen}")
            if r.status_code == 200 and ("video" in ctype or "mp4" in ctype) and clen > 10000:
                print("[Pages] Direct raw MP4 URL is LIVE!")
                return
        except Exception as e:
            print(f"[Pages] Check retry: {e}")
        time.sleep(10)
    raise RuntimeError(f"Timed out waiting for GitHub Pages MP4 URL: {url}")


def publish_ig_reel(video_url: str, caption: str, ig_user_id: str, token: str) -> dict:
    base = f"https://graph.facebook.com/{GRAPH_VERSION}"

    r_create = requests.post(
        f"{base}/{ig_user_id}/media",
        data={
            "media_type": "REELS",
            "video_url": video_url,
            "caption": caption,
            "share_to_feed": "true",
            "access_token": token,
        },
        timeout=60,
    )
    raise_for_meta(r_create, "IG create container")
    creation_id = r_create.json()["id"]
    print(f"[IG] Container created: {creation_id} — polling until FINISHED...")

    for _ in range(36):
        time.sleep(10)
        r_status = requests.get(
            f"{base}/{creation_id}",
            params={"fields": "status_code,status", "access_token": token},
            timeout=30,
        )
        raise_for_meta(r_status, "IG status poll")
        data = r_status.json()
        code = data.get("status_code")
        print(f"[IG] Container {creation_id} -> {code} ({data.get('status', '')})")
        if code == "FINISHED":
            break
        if code in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"[IG] Processing failed: {data}")
    else:
        raise RuntimeError("[IG] Timed out waiting for Reel processing (6 min).")

    r_pub = requests.post(
        f"{base}/{ig_user_id}/media_publish",
        data={"creation_id": creation_id, "access_token": token},
        timeout=60,
    )
    raise_for_meta(r_pub, "IG media_publish")
    media_id = r_pub.json()["id"]
    print(f"[IG] PUBLISHED! Media ID: {media_id}")
    return {"creation_id": creation_id, "media_id": media_id}


def main() -> None:
    file_id = os.environ["DRIVE_FILE_ID"].strip()
    caption = os.environ.get("IG_CAPTION", "").strip()
    repo_slug = os.environ["GITHUB_REPOSITORY"].strip()
    gh_token = os.environ["GITHUB_TOKEN"].strip()
    ig_user_id = os.environ["IG_USER_ID"].strip()
    meta_token = os.environ["META_ACCESS_TOKEN"].strip()
    run_id = os.environ.get("GITHUB_RUN_ID", str(int(time.time())))

    owner, repo = repo_slug.split("/", 1)
    reel_filename = f"reel_{run_id}.mp4"
    public_url = f"https://{owner.lower()}.github.io/{repo}/{reel_filename}"

    with tempfile.TemporaryDirectory() as tmpdir:
        local_mp4 = os.path.join(tmpdir, reel_filename)
        pages_dir = os.path.join(tmpdir, "pages")

        google_token = get_google_access_token()
        download_video_smart(file_id, local_mp4, google_token)

        setup_gh_pages_repo(pages_dir, repo_slug, gh_token)
        shutil.copy2(local_mp4, os.path.join(pages_dir, reel_filename))
        git_run(["git", "add", "-A"], pages_dir)
        git_run(["git", "commit", "-m", f"stage {reel_filename}"], pages_dir)
        git_run(["git", "push", "-u", "origin", "gh-pages"], pages_dir)

        try:
            wait_for_pages_mp4(public_url)
            result = publish_ig_reel(public_url, caption, ig_user_id, meta_token)
            print("=== IG PUBLISH SUCCESS ===")
            print(json.dumps(result, indent=2))
        finally:
            # Always delete temporary MP4 from gh-pages so repo stays clean
            target = os.path.join(pages_dir, reel_filename)
            if os.path.exists(target):
                os.remove(target)
                git_run(["git", "add", "-A"], pages_dir)
                git_run(["git", "commit", "-m", f"cleanup {reel_filename}"], pages_dir)
                git_run(["git", "push", "origin", "gh-pages"], pages_dir)
                print(f"[Pages] Cleaned up {reel_filename}")


if __name__ == "__main__":
    main()
