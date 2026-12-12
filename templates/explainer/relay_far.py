"""Far side of the relay, run on the Grok Bot's computer by the job script relay.py writes.

    python -X utf8 -B relay_far.py <manifest.json> <job folder> [--root DIR]

Fetches every file the manifest lists into <root>/store (each checked against its SHA-256), writes each episode's
projects with their paths pointing there, renders them with render.py (one process per version, stopped when the PC
cancels), and puts every output and then done.json back through the manifest's pre-signed links. Keeps progress.json
in the job folder current; the job script sends it to the bucket every 20 s. Standard library only, besides
render.py itself.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
OPENER = urllib.request.build_opener()


def note(folder, **info):
    """Progress for the job script's heartbeat; a busy file is retried, then skipped, never a reason to fail."""
    info["at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    temporary = folder / "progress.json.tmp"
    temporary.write_text(json.dumps(info, ensure_ascii=False), encoding="utf-8")
    for _ in range(10):
        try:
            os.replace(temporary, folder / "progress.json")
            return
        except PermissionError:
            time.sleep(0.2)


def retry(action, what):
    for attempt in range(4):
        try:
            return action()
        except (urllib.error.URLError, OSError) as error:
            if attempt == 3:
                raise RuntimeError(f"{what}：{getattr(error, 'reason', error)}") from None
            time.sleep(3 * (attempt + 1))


def fetch(url, dest, sha256):
    def once():
        partial = dest.with_name(dest.name + ".part")
        digest = hashlib.sha256()
        with OPENER.open(url, timeout=120) as response, open(partial, "wb") as out:
            while chunk := response.read(1 << 20):
                digest.update(chunk)
                out.write(chunk)
        if digest.hexdigest() != sha256:
            partial.unlink()
            raise RuntimeError(f"{dest.name} 下载后校验不对")
        os.replace(partial, dest)
    retry(once, f"下载 {dest.name} 失败")


SOURCES = ("videos.pexels.com", "cdn.pixabay.com")


def download(src, dest):
    """A stock clip straight from the stock site (no checksum is published; an empty or tiny file is refused)."""
    parts = urllib.parse.urlsplit(src)
    if parts.scheme != "https" or parts.hostname not in SOURCES:
        raise RuntimeError(f"不从这个网站下载：{parts.hostname}")

    def once():
        partial = dest.with_name(dest.name + ".part")
        request = urllib.request.Request(src, headers={"User-Agent": "Mozilla/5.0 (huacheng-render)"})
        with OPENER.open(request, timeout=120) as response, open(partial, "wb") as out:
            while chunk := response.read(1 << 20):
                out.write(chunk)
        if partial.stat().st_size < 50_000:
            partial.unlink()
            raise RuntimeError(f"{src} 下载到的文件太小，不像视频")
        os.replace(partial, dest)
    retry(once, f"下载 {src} 失败")


def send(url, path):
    def once():
        with open(path, "rb") as data:
            request = urllib.request.Request(url, data=data, method="PUT")
            request.add_header("Content-Length", str(Path(path).stat().st_size))
            OPENER.open(request, timeout=900).close()
    retry(once, f"回传 {Path(path).name} 失败")


def render(project_dir, preview, env, folder):
    """render.py in its own process, killed (with its ffmpeg and browser) when the PC cancels."""
    posix = os.name == "posix"
    args = [sys.executable, "-X", "utf8", "-B", str(HERE / "render.py"), str(project_dir)] + (["--preview"] if preview else [])
    with open(folder / "render.log", "a", encoding="utf-8") as log:
        log.write(f"\n== {project_dir}\n")
        log.flush()
        proc = subprocess.Popen(args, stdout=log, stderr=subprocess.STDOUT, env=env, start_new_session=posix)
        while proc.poll() is None:
            if (folder / "cancel").exists():
                if posix:
                    os.killpg(proc.pid, signal.SIGTERM)
                else:
                    proc.terminate()
                proc.wait()
                raise RuntimeError("本机已取消这一单")
            time.sleep(1)
    if proc.returncode:
        tail = (folder / "render.log").read_text(encoding="utf-8", errors="replace")[-600:]
        raise RuntimeError(f"render.py 失败（{project_dir}）：{tail}")


def main(manifest_path, folder, root=None):
    folder = Path(folder)
    manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    root = Path(root or manifest["root"])
    store = root / "store"
    store.mkdir(parents=True, exist_ok=True)
    started = time.perf_counter()
    done = {"job": manifest["job"], "ok": False}
    try:
        try:
            done["env"] = json.loads((root / "env.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
        fetched = 0
        items = manifest["store"]
        for n, item in enumerate(items, 1):
            dest = store / item["name"]
            if item.get("src"):
                if not (dest.is_file() and dest.stat().st_size > 0):
                    note(folder, stage="fetch", file=item["src"].rsplit("/", 1)[-1], done=n - 1, total=len(items))
                    download(item["src"], dest)
                    fetched += 1
            elif not (dest.is_file() and dest.stat().st_size == item["bytes"]):
                note(folder, stage="fetch", file=item["name"], mb=round(item["bytes"] / 2 ** 20, 1), done=n - 1, total=len(items))
                fetch(item["url"], dest, item["sha256"])
                fetched += 1
        done["fetched"] = fetched
        env = dict(os.environ)
        if manifest.get("font"):
            env["HC_FONT"] = str(store / manifest["font"])
        env.setdefault("HC_SHOT_CACHE", str(root / "cache" / "shots"))
        episodes = manifest["episodes"]
        total, finished, timings = sum(len(e["versions"]) for e in episodes), 0, {}
        for episode in episodes:
            build = folder / "build" / episode["name"]
            for version in episode["versions"]:
                project = episode["projects"][version]
                for shot in project["shots"]:
                    shot["clip"]["path"] = str(store / shot["clip"]["path"])
                project["audio"] = str(store / project["audio"])
                if project.get("assets", {}).get("logo"):
                    project["assets"]["logo"] = str(store / project["assets"]["logo"])
                project_dir = build / version
                project_dir.mkdir(parents=True, exist_ok=True)
                # JSON is valid YAML, so render.py reads it as its project.yaml.
                (project_dir / "project.yaml").write_text(json.dumps(project, ensure_ascii=False), encoding="utf-8")
                note(folder, stage="render", episode=episode["name"], version=version, done=finished, total=total)
                t0 = time.perf_counter()
                render(project_dir, manifest["preview"], env, folder)
                timings.setdefault(episode["name"], {})[version] = round(time.perf_counter() - t0, 1)
                finished += 1
            for n, (name, url) in enumerate(episode["outputs"].items(), 1):
                note(folder, stage="send", episode=episode["name"], file=name, done=n - 1, total=len(episode["outputs"]))
                send(url, build / "out" / name)
        done.update(ok=True, render_s=timings)
    except Exception as error:  # noqa: BLE001 - every failure is reported to the PC
        done["reason"] = str(error)[-800:]
    done["elapsed_s"] = round(time.perf_counter() - started, 1)
    (folder / "done.json").write_text(json.dumps(done, ensure_ascii=False), encoding="utf-8")
    print(json.dumps({k: done.get(k) for k in ("ok", "reason", "elapsed_s")}, ensure_ascii=False))
    if not done["ok"]:
        return 1            # the job script sends its log, then this done.json
    try:
        send(manifest["done"], folder / "done.json")
    except RuntimeError:
        return 1
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("manifest")
    parser.add_argument("folder")
    parser.add_argument("--root", help="代替 manifest 里的 root（在本机模拟远端时用）")
    args = parser.parse_args()
    sys.exit(main(args.manifest, args.folder, args.root))
