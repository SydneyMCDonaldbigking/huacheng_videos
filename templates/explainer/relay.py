"""Render on the Grok Bot's computer through the R2 bucket instead of here.

    python -X utf8 templates/explainer/relay.py check                        # settings and bucket only, no Grok run
    python -X utf8 templates/explainer/relay.py ping                         # one empty job: installs the tools there
    python -X utf8 templates/explainer/relay.py render build/jz5 build/jz6   # full + clean, fetched into out/, checked
    python -X utf8 templates/explainer/relay.py render build/jz5 --preview   # 540×960 preview of the full version
    python -X utf8 templates/explainer/relay.py render build/jz5 --dry-run   # upload and write the job, don't call Grok

The Grok computer takes no inbound connections, so everything goes through the bucket. Per job this PC
  1. uploads the template code (once per version), setup_far.sh, and every footage, audio, logo and font file the
     episodes use, each named by its content so it is uploaded once;
  2. writes the job's manifest and job script to jobs/<job>/, full of pre-signed links that expire after a few
     hours, so the Grok side holds no keys;
  3. calls the routine's webhook with {command, watch}: `command` downloads the job script into
     /workspace/huacheng_render/relay/ and starts it in the background; `watch` tails its output until DONE or FAILED;
  4. follows jobs/<job>/progress.json (sent every 20 s), fetches jobs/<job>/out/* into build/<name>/out/, runs
     check.py and deletes the job's objects.
No start within 7 min, no heartbeat for 5 min, over 120 min, or a reported failure: a cancel marker goes into the
bucket and the job stops with the reason (render here with render.py instead). The format Grok's routine accepts is
in 给GrokBot_渲染任务格式.md.

render_server.json at the repo root (not in git):
    {"r2": {"endpoint", "region", "bucket", "access_key_id", "secret_access_key", "job_prefix": "jobs/"},
     "webhook": {"url", "authorization": "Bearer …"}}
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import sys
import tarfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import HERE, REPO, load_yaml  # noqa: E402
from s3 import Bucket, BucketError, opener  # noqa: E402

FAR_ROOT = "/workspace/huacheng_render"
SETUP = HERE / "setup_far.sh"

RUN = r"""#!/usr/bin/env bash
# 画城讲解片渲染任务 @@JOB@@，由本机 templates/explainer/relay.py 生成。
# Reads and writes only @@ROOT@@ and talks only to this job's pre-signed bucket links (the first run also installs
# the tools: see setup_far.sh). Log: $DIR/run.log. The last line on standard output is DONE or FAILED.
set -uo pipefail
ROOT='@@ROOT@@'
JOB='@@JOB@@'
DIR="$ROOT/jobs/$JOB"
CODE="$ROOT/code/@@TAG@@"
mkdir -p "$DIR" || { echo "FAILED: cannot create $DIR"; exit 1; }
exec 3>&1 >>"$DIR/run.log" 2>&1
export PATH="$ROOT/env/bin:$PATH" PLAYWRIGHT_BROWSERS_PATH="$ROOT/ms-playwright" HC_SHOT_CACHE="$ROOT/cache/shots"
stage() { printf '{"stage": "%s", "at": "%s"}\n' "$1" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" > "$DIR/progress.json"; echo "[$(date '+%F %T')] $1"; }
put() { curl -fsS --retry 3 -T "$1" "$2" -o /dev/null; }
beat() {
  while true; do
    put "$DIR/progress.json" '@@PROGRESS_PUT@@' || true
    if curl -fs -o /dev/null '@@CANCEL_GET@@' 2>/dev/null; then touch "$DIR/cancel"; fi
    sleep @@BEAT_S@@
  done
}
fail() {
  stage failed
  { tail -c 30000 "$DIR/run.log"; for f in "$DIR/setup.log" "$DIR/render.log"; do [ -f "$f" ] && { echo "== $f"; tail -c 20000 "$f"; }; done; } > "$DIR/log.txt"
  put "$DIR/log.txt" '@@LOG_PUT@@' || true
  [ -f "$DIR/done.json" ] || printf '{"ok": false, "reason": "%s"}\n' "$1" > "$DIR/done.json"
  put "$DIR/done.json" '@@DONE_PUT@@' || true
  kill "$BEAT" 2>/dev/null
  echo "FAILED: $1" >&3
  exit 1
}
stage received
put "$DIR/progress.json" '@@PROGRESS_PUT@@' || true
beat &
BEAT=$!
trap 'kill "$BEAT" 2>/dev/null' EXIT
if [ ! -x "$ROOT/env/bin/python" ] || [ ! -f "$ROOT/env.json" ]; then
  stage setup
  curl -fsS --retry 3 -o "$DIR/setup_far.sh" '@@SETUP_GET@@' || fail "download setup_far.sh"
  bash "$DIR/setup_far.sh" "$ROOT" > "$DIR/setup.log" 2>&1 || fail "setup_far.sh (see setup.log)"
fi
if [ ! -f "$CODE/.ok" ]; then
  stage code
  mkdir -p "$CODE" && curl -fsS --retry 3 -o "$DIR/code.tar.gz" '@@CODE_GET@@' \
    && tar xzf "$DIR/code.tar.gz" -C "$CODE" && touch "$CODE/.ok" || fail "download the program"
fi
curl -fsS --retry 3 -o "$DIR/manifest.json" '@@MANIFEST_GET@@' || fail "download the manifest"
"$ROOT/env/bin/python" -X utf8 -B "$CODE/templates/explainer/relay_far.py" "$DIR/manifest.json" "$DIR" || fail "render (see run.log)"
kill "$BEAT" 2>/dev/null
echo "DONE: $JOB" >&3
"""

STAGES = {"received": "收到任务", "setup": "装环境（第一次要 10–20 分钟）", "code": "取程序", "fetch": "取素材",
          "render": "渲染", "send": "回传成片", "failed": "失败"}


def describe(progress):
    text = STAGES.get(progress.get("stage", "?"), progress.get("stage", "?"))
    if progress.get("episode"):
        text += f" {progress['episode']}" + (f" {progress['version']}" if progress.get("version") else "")
    if "total" in progress:
        text += f"（{progress.get('done', 0)}/{progress['total']}）"
    if progress.get("file"):
        text += f" {progress['file'][:24]}" + (f"（{progress['mb']} MB）" if progress.get("mb") else "")
    return text


SOURCES = ("videos.pexels.com", "cdn.pixabay.com")     # the only sites the far side downloads from itself


def remote(store, url):
    """Store name for a file the far side downloads from a stock site itself, named after the link."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or parts.hostname not in SOURCES:
        raise SystemExit(f"只能让 Grok 从 {', '.join(SOURCES)} 下载：{url}")
    name = "dl_" + hashlib.sha1(url.encode()).hexdigest()[:16] + (Path(parts.path).suffix.lower() or ".mp4")
    store.setdefault(name, {"name": name, "src": url})
    return name


def sha_of(path):
    digest = hashlib.sha256()
    with open(path, "rb") as data:
        while chunk := data.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def code_files():
    return sorted([*HERE.glob("*.py"), HERE / "overlay.js"])


def code_tag():
    digest = hashlib.sha256()
    for path in code_files():
        digest.update(path.name.encode() + b"\0" + path.read_bytes().replace(b"\r\n", b"\n") + b"\0")
    return digest.hexdigest()[:16]


def code_tar():
    """The template code as templates/explainer/* in a .tar.gz (bytes)."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for path in code_files():
            data = path.read_bytes().replace(b"\r\n", b"\n")
            info = tarfile.TarInfo(f"templates/explainer/{path.name}")
            info.size, info.mtime, info.mode = len(data), 0, 0o644
            tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


class Relay:
    def __init__(self, path=None, log=print):
        self.path = Path(path or os.environ.get("HC_RENDER_SERVER") or REPO / "render_server.json")
        if not self.path.is_file():
            raise SystemExit(f"没有 {self.path}：Grok 渲染还没配置")
        raw = json.loads(self.path.read_text(encoding="utf-8-sig"))
        self.raw, self.log = raw, log
        r2, hook = raw.get("r2") or {}, raw.get("webhook") or {}
        self.r2, self.hook = r2, hook
        self.bucket = Bucket(r2.get("endpoint", ""), r2.get("bucket", ""), r2.get("access_key_id", ""),
                             r2.get("secret_access_key", ""), r2.get("region") or "auto", raw.get("proxy", "system"))
        self.jobs = (r2.get("job_prefix") or "jobs/").strip("/") + "/"
        auth = str(hook.get("authorization") or (hook.get("key") and f"Bearer {hook['key']}") or "").strip()
        self.authorization = auth if auth.lower().startswith("bearer ") else (f"Bearer {auth}" if auth else "")
        self.root = str(raw.get("root") or FAR_ROOT).rstrip("/")
        self.start_s = float(raw.get("start_timeout_s", 420))
        self.stall_s = float(raw.get("stall_timeout_s", 300))
        self.max_minutes = float(raw.get("max_minutes", 120))
        self.beat_s = float(raw.get("beat_s", 20))
        self.poll_s = float(raw.get("poll_s", 5))

    def missing(self):
        empty = lambda v: not v or "<" in str(v)   # noqa: E731 - "<...>" marks a template placeholder
        return ([f"r2.{k}" for k in ("endpoint", "bucket", "access_key_id", "secret_access_key") if empty(self.r2.get(k))]
                + (["webhook.url"] if empty(self.hook.get("url")) else [])
                + (["webhook.authorization"] if empty(self.authorization) else []))

    def check(self):
        missing = self.missing()
        if missing:
            raise SystemExit(f"render_server.json 还缺：{', '.join(missing)}")
        try:
            self.bucket.head("probe/none")
        except BucketError as error:
            raise SystemExit(f"存储桶连不上：{error}") from None
        return {"bucket": "ok", "job_prefix": self.jobs, "far_root": self.root, "webhook": "已填（check 不调用它）"}

    # ------------------------------------------------------------ uploads

    def put_once(self, key, path=None, data=None):
        if self.bucket.head(key):
            return False
        started = time.perf_counter()
        if path is not None:
            self.bucket.put_file(key, path)
            self.log(f"  上传 {Path(path).name}（{Path(path).stat().st_size / 2 ** 20:.1f} MB，"
                     f"{time.perf_counter() - started:.0f} 秒）")
        else:
            self.bucket.put_bytes(key, data)
        return True

    def prepare_code(self):
        tag = code_tag()
        if self.put_once(f"code/{tag}.tar.gz", data=code_tar()):
            self.log(f"  程序已上传（{tag}）")
        setup = SETUP.read_bytes().replace(b"\r\n", b"\n")
        setup_key = f"setup/{hashlib.sha256(setup).hexdigest()[:16]}.sh"
        self.put_once(setup_key, data=setup)
        return tag, setup_key

    def gather(self, builds, preview):
        """Store items (local files by content) and the manifest's episodes, paths rewritten to store names."""
        from render import font_faces
        store, names = {}, {}

        def register(path, url=None):
            """Store name for a local file (uploaded by content), or for a link the far side downloads itself."""
            path = Path(path).resolve()
            if not path.is_file() and url:
                return remote(store, url)
            if not path.is_file():
                raise SystemExit(f"缺文件：{path}")
            if path not in names:
                sha = sha_of(path)
                name = sha + path.suffix.lower()
                names[path] = name
                store.setdefault(name, {"name": name, "sha256": sha, "bytes": path.stat().st_size, "path": path})
            return names[path]

        faces = font_faces()
        if len(faces) > 1:
            self.log(f"  注意：本机字体分成 {len(faces)} 个文件，Grok 那边只用 {faces[0][0].name}")
        font = register(faces[0][0])
        episodes = []
        for build in builds:
            build = Path(build).resolve()
            versions = ["full"] if preview else ["full", "clean"]
            projects = {}
            for version in versions:
                folder = build / version
                if not (folder / "project.yaml").is_file():
                    raise SystemExit(f"{folder} 没有 project.yaml，先跑 build.py")
                project = load_yaml(folder / "project.yaml")
                for shot in project["shots"]:
                    shot["clip"]["path"] = register(folder / shot["clip"]["path"], shot["clip"].get("url"))
                project["audio"] = register(folder / project["audio"])
                if project.get("assets", {}).get("logo"):
                    project["assets"]["logo"] = register(folder / project["assets"]["logo"])
                projects[version] = project
            name = projects["full"]["name"]
            outputs = ([f"{name}.preview.mp4", f"{name}.preview.sheet.jpg"] if preview else
                       [f"{name}.mp4", f"{name}.sheet.jpg", f"{name}_clean.mp4", f"{name}_clean.sheet.jpg"])
            episodes.append({"name": name, "build": build, "versions": versions, "projects": projects, "outputs": outputs})
        return list(store.values()), font, episodes

    # ------------------------------------------------------------ one job

    def prefetch_store(self, episode_yamls):
        """Store items for every Pexels clip the episode YAMLs use, as links the far side downloads itself."""
        from build import footage_list, footage_lists
        store = {}
        for path in episode_yamls:
            path = Path(path).resolve()
            ep = load_yaml(path)
            listed = footage_list(footage_lists(ep, path.parent))
            for shot in [*(ep.get("shots") or []), ep.get("end") or {}]:
                clip = shot.get("clip") or {}
                row = listed.get(str(clip.get("px")))
                if row:
                    remote(store, row["url4k"] if clip.get("k4") and row["url4k"] else row["url"])
                elif "px" in clip:
                    self.log(f"  {path.name}：素材 {clip['px']} 不在素材清单里，跳过")
        return list(store.values())

    def send_job(self, builds, preview=False, store=None):
        """Upload everything and write the job; returns (job, prefix, webhook body, episodes). With `store` and no
        builds, a job that only downloads those items into the far side's store (prefetch)."""
        tag, setup_key = self.prepare_code()
        font, episodes = None, []
        if builds or store is None:
            store, font, episodes = self.gather(builds, preview)
        for item in store:
            if "path" in item:
                self.put_once(f"store/{item['name']}", path=item["path"])
        job = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
        prefix = f"{self.jobs}{job}/"
        ttl = int(self.max_minutes * 60 + 3600)
        url = lambda method, key: self.bucket.url(method, key, ttl)   # noqa: E731
        manifest = {"job": job, "root": self.root, "preview": preview, "font": font,
                    "store": [{"name": item["name"], "src": item["src"]} if "src" in item else
                              {**{k: item[k] for k in ("name", "sha256", "bytes")}, "url": url("GET", f"store/{item['name']}")}
                              for item in store],
                    "episodes": [{"name": e["name"], "versions": e["versions"], "projects": e["projects"],
                                  "outputs": {f: url("PUT", f"{prefix}out/{f}") for f in e["outputs"]}} for e in episodes],
                    "done": url("PUT", prefix + "done.json")}
        self.bucket.put_bytes(prefix + "manifest.json", json.dumps(manifest, ensure_ascii=False).encode("utf-8"))
        links = {"PROGRESS_PUT": ("PUT", "progress.json"), "CANCEL_GET": ("GET", "cancel"), "LOG_PUT": ("PUT", "log.txt"),
                 "DONE_PUT": ("PUT", "done.json"), "MANIFEST_GET": ("GET", "manifest.json")}
        values = {name: url(method, prefix + key) for name, (method, key) in links.items()}
        values.update(SETUP_GET=url("GET", setup_key), CODE_GET=url("GET", f"code/{tag}.tar.gz"), ROOT=self.root, JOB=job,
                      TAG=tag, BEAT_S=f"{self.beat_s:g}")
        script = re.sub(r"@@([A-Z_0-9]+)@@", lambda m: values[m.group(1)], RUN)
        self.bucket.put_bytes(prefix + "run.sh", script.encode("utf-8"))
        here = f"{self.root}/relay"
        kind = "render" if episodes else ("prefetch" if store else "ping")
        body = {"task": "画城讲解片渲染", "kind": kind, "job": job, "episodes": [e["name"] for e in episodes],
                "preview": preview,
                "command": f"mkdir -p {here} && curl -fsSL '{url('GET', prefix + 'run.sh')}' -o {here}/{job}.sh "
                           f"&& nohup bash {here}/{job}.sh > {here}/{job}.out 2>&1 &",
                "watch": f"tail -n 3 {here}/{job}.out",
                "finished_when": "a line starting with DONE or FAILED"}
        return job, prefix, body, episodes

    def trigger(self, body):
        request = urllib.request.Request(self.hook["url"], data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                                         method="POST", headers={"Authorization": self.authorization,
                                                                 "Content-Type": "application/json"})
        detail = ""
        try:
            with opener(self.raw.get("proxy", "system")).open(request, timeout=30) as response:
                status = response.status
        except urllib.error.HTTPError as error:
            status, detail = error.code, error.read()[:300].decode("utf-8", "replace").strip()
        except (urllib.error.URLError, OSError, ValueError) as error:
            raise RuntimeError(f"叫不到 Grok（{getattr(error, 'reason', error)}）") from None
        if not 200 <= status < 300:
            raise RuntimeError(f"Grok 没接单（webhook 返回 {status}{'：' + detail if detail else ''}）")

    def wait(self, prefix):
        """done.json's content, or raise (after cancelling) when the far side never starts, stalls or overruns."""
        t0 = time.monotonic()
        stamp, changed, said, why = None, t0, None, None
        while why is None:
            try:
                done = self.bucket.get(prefix + "done.json")
                if done is not None:
                    return json.loads(done[0])
                progress = self.bucket.get(prefix + "progress.json")
            except (BucketError, ValueError):
                progress = None          # a passing network error: the timeouts below still apply
            now = time.monotonic()
            if progress is not None:
                body, headers = progress
                mark = headers.get("last-modified") or headers.get("etag")
                if mark != stamp:
                    stamp, changed = mark, now
                try:
                    text = describe(json.loads(body))
                except ValueError:
                    text = "?"
                if text != said:
                    self.log(f"  Grok：{text}")
                    said = text
            if said is None:
                if now - t0 > self.start_s:
                    why = f"Grok {self.start_s:.0f} 秒内没开工（routine 没跑起来？）"
            elif now - changed > self.stall_s:
                why = f"Grok {self.stall_s:.0f} 秒没有心跳（停在：{said}）"
            if why is None and now - t0 > self.max_minutes * 60:
                why = f"Grok 超过 {self.max_minutes:.0f} 分钟还没做完"
            if why is None:
                time.sleep(self.poll_s)
        self.cancel(prefix)
        raise RuntimeError(why)

    def cancel(self, prefix):
        try:
            self.bucket.put_bytes(prefix + "cancel", b"cancelled by the PC\n")
        except BucketError:
            pass

    def far_log(self, prefix, job):
        try:
            got = self.bucket.get(prefix + "log.txt")
        except BucketError:
            return None
        if not got:
            return None
        path = REPO / "build" / "_relay_logs" / f"{job}.txt"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(got[0])
        return path

    def fetch(self, prefix, episodes):
        for e in episodes:
            out = e["build"] / "out"
            out.mkdir(parents=True, exist_ok=True)
            for name in e["outputs"]:
                partial = out / f".{name}.part"
                self.bucket.get_file(f"{prefix}out/{name}", partial, timeout=1800)
                partial.replace(out / name)
            mb = sum((out / n).stat().st_size for n in e["outputs"]) / 2 ** 20
            self.log(f"  取回 {e['name']}：{', '.join(e['outputs'])}（{mb:.1f} MB）")

    def cleanup(self, prefix, episodes):
        names = ["manifest.json", "run.sh", "progress.json", "done.json", "log.txt", "cancel"]
        names += [f"out/{n}" for e in episodes for n in e["outputs"]]
        for name in names:
            try:
                self.bucket.delete(prefix + name)
            except BucketError:
                pass

    def simulate(self, prefix, job):
        """Stand-in for the Grok side, run on this PC: relay_far.py on the job's manifest, with progress, cancel and
        failure reports going through the bucket as the job script sends them. Tests everything but the bash script."""
        import subprocess
        import threading
        root = REPO / "build" / "_relay_sim"
        folder = root / "jobs" / job
        folder.mkdir(parents=True, exist_ok=True)
        self.bucket.get_file(prefix + "manifest.json", folder / "manifest.json")
        log = open(folder / "run.log", "w", encoding="utf-8")
        proc = subprocess.Popen([sys.executable, "-X", "utf8", "-B", str(HERE / "relay_far.py"), str(folder / "manifest.json"),
                                 str(folder), "--root", str(root)], stdout=log, stderr=subprocess.STDOUT,
                                env={**os.environ, "HC_SHOT_CACHE": str(root / "cache" / "shots")})

        def beat():
            while proc.poll() is None:
                try:
                    if (folder / "progress.json").is_file():
                        self.bucket.put_bytes(prefix + "progress.json", (folder / "progress.json").read_bytes())
                    if self.bucket.head(prefix + "cancel"):
                        (folder / "cancel").touch()
                except (BucketError, OSError):
                    pass
                time.sleep(self.beat_s)
            log.close()
            if proc.returncode:
                self.bucket.put_bytes(prefix + "log.txt", (folder / "run.log").read_bytes()
                                      + ((folder / "render.log").read_bytes() if (folder / "render.log").is_file() else b""))
                self.bucket.put_bytes(prefix + "done.json", (folder / "done.json").read_bytes() if (folder / "done.json").is_file()
                                      else b'{"ok": false, "reason": "relay_far.py exited"}')
        threading.Thread(target=beat, daemon=True).start()

    def render(self, builds, preview=False, dry_run=False, check=True, store=None, simulate=False):
        self.check()
        started = time.perf_counter()
        job, prefix, body, episodes = self.send_job(builds, preview, store)
        if dry_run:
            self.log(f"已上传、已写好任务 {job}，没有叫 Grok。webhook 请求体：")
            self.log(json.dumps({**body, "command": re.sub(r"\?[^']*", "?<签名>", body["command"])}, ensure_ascii=False, indent=1))
            return {"job": job, "prefix": prefix, "dry_run": True}
        if simulate:
            self.log(f"  模拟远端：在本机跑任务 {job}（build/_relay_sim/）")
            self.simulate(prefix, job)
        else:
            self.trigger(body)
            self.log(f"  已叫 Grok（任务 {job}，{body['kind']}：{', '.join(body['episodes']) or '无渲染'}），等它开工")
        try:
            done = self.wait(prefix)
        except RuntimeError as error:
            saved = self.far_log(prefix, job)
            raise SystemExit(f"{error}{f'（远端日志：{saved}）' if saved else ''}") from None
        if not done.get("ok"):
            saved = self.far_log(prefix, job)
            raise SystemExit(f"Grok 渲染失败：{done.get('reason', '?')}{f'（远端日志：{saved}）' if saved else ''}")
        self.fetch(prefix, episodes)
        self.cleanup(prefix, episodes)
        self.log(f"完成：{time.perf_counter() - started:.0f} 秒（Grok 那边 {done.get('elapsed_s')} 秒）")
        if check and not preview:
            from check import check as run_check
            for e in episodes:
                run_check(e["build"], log=self.log)
        return {"job": job, "far": done}


def main(argv=None):
    parser = argparse.ArgumentParser(description="在 Grok Bot 的电脑上渲染（经 R2 中转）")
    parser.add_argument("command", choices=("check", "ping", "prefetch", "render"))
    parser.add_argument("builds", nargs="*", help="render：build/<名字>，可以几集一起；prefetch：分集 YAML")
    parser.add_argument("--preview", action="store_true", help="只出 540×960 的完整版预览")
    parser.add_argument("--dry-run", action="store_true", help="上传并写好任务，但不叫 Grok")
    parser.add_argument("--no-check", action="store_true", help="取回后不跑 check.py")
    parser.add_argument("--simulate", action="store_true", help="不叫 Grok，在本机模拟远端跑一遍（测试中转用）")
    args = parser.parse_args(argv)
    relay = Relay()
    common = {"dry_run": args.dry_run, "simulate": args.simulate}
    if args.command == "check":
        print(json.dumps(relay.check(), ensure_ascii=False, indent=1))
    elif args.command == "ping":
        relay.render([], store=[], **common)
    elif args.command == "prefetch":
        store = relay.prefetch_store(args.builds)
        relay.log(f"让 Grok 预先下载 {len(store)} 段素材")
        relay.render([], store=store, **common)
    else:
        if not args.builds:
            raise SystemExit("要渲染哪几集？给 build/<名字>")
        relay.render(args.builds, preview=args.preview, check=not args.no_check, **common)


if __name__ == "__main__":
    main()
