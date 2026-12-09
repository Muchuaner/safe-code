#!/usr/bin/env python3
"""Seed-Audio-1.5 (Volcengine Ark) client for video sound-effect work.

  gen       text (+ optional reference video / audio / image) -> audio (+ dubbed video)
  separate  split one audio into stems
  assets    one sound-effect asset per line of a list file, 5 in parallel
  tos-setup check own TOS bucket + 1-day auto-delete rule (~/.config/seed-audio/tos.json)
Key: ~/.config/seed-audio/key (or ARK_API_KEY). All calls except --dry-run are PAID.
"""
import argparse, base64, json, mimetypes, os, sys, time
import urllib.request, urllib.error


class _Resp:
    def __init__(self, code, body):
        self.status_code, self.content = code, body
        self.text = body.decode("utf-8", "replace")

    def json(self):
        return json.loads(self.text)


def http(method, url, data=None, headers=None, timeout=600):
    """Tiny stdlib stand-in for requests.request (no pip dependency)."""
    req = urllib.request.Request(url, data=data if data else None, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return _Resp(r.status, r.read())
    except urllib.error.HTTPError as e:
        return _Resp(e.code, e.read())

BASE = os.environ.get("ARK_BASE_URL", "https://ark.cn-beijing.volces.com/api/v3")
MODEL = "doubao-seed-audio-1-5-261128"
KEY_FILE = os.path.expanduser("~/.config/seed-audio/key")


def key():
    k = os.environ.get("ARK_API_KEY")
    if not k and os.path.exists(KEY_FILE):
        k = open(KEY_FILE).read().strip()
    if not k:
        sys.exit("no API key: set ARK_API_KEY or put it in ~/.config/seed-audio/key (chmod 600)")
    return k

# ---------- TOS (own bucket) upload: S3-compatible SigV4, no extra deps ----------
TOS_FILE = os.path.expanduser("~/.config/seed-audio/tos.json")
TOS_PREFIX = "seed-audio/"


def tos_cfg():
    if not os.path.exists(TOS_FILE):
        sys.exit(f'no TOS config: create {TOS_FILE} (chmod 600) as {{"bucket": "...", "region": "cn-beijing", "ak": "...", "sk": "..."}}')
    c = json.load(open(TOS_FILE))
    c.setdefault("region", "cn-beijing")
    c["host"] = f'{c["bucket"]}.tos-s3-{c["region"]}.volces.com'
    return c


def _sigv4(c, method, path, query, headers, payload_hash, expires=None):
    import hashlib, hmac, datetime
    from urllib.parse import quote
    now = datetime.datetime.now(datetime.timezone.utc)
    amz, day = now.strftime("%Y%m%dT%H%M%SZ"), now.strftime("%Y%m%d")
    scope = f'{day}/{c["region"]}/s3/aws4_request'
    q = dict(query)
    h = {k.lower(): v for k, v in headers.items()}
    h["host"] = c["host"]
    if expires:
        q.update({"X-Amz-Algorithm": "AWS4-HMAC-SHA256", "X-Amz-Credential": f'{c["ak"]}/{scope}',
                  "X-Amz-Date": amz, "X-Amz-Expires": str(expires), "X-Amz-SignedHeaders": "host"})
        h = {"host": c["host"]}
    else:
        h["x-amz-date"] = amz
        h["x-amz-content-sha256"] = payload_hash
    sh = ";".join(sorted(h))
    if expires:
        q["X-Amz-SignedHeaders"] = sh
    cq = "&".join(f"{quote(k, safe='-_.~')}={quote(v, safe='-_.~')}" for k, v in sorted(q.items()))
    creq = "\n".join([method, quote(path, safe="/-_.~"), cq,
                      "".join(f"{k}:{h[k].strip()}\n" for k in sorted(h)), sh, payload_hash])
    sts = "\n".join(["AWS4-HMAC-SHA256", amz, scope, hashlib.sha256(creq.encode()).hexdigest()])
    k = ("AWS4" + c["sk"]).encode()
    for part in (day, c["region"], "s3", "aws4_request"):
        k = hmac.new(k, part.encode(), hashlib.sha256).digest()
    sig = hmac.new(k, sts.encode(), hashlib.sha256).hexdigest()
    if expires:
        return f'https://{c["host"]}{quote(path, safe="/-_.~")}?{cq}&X-Amz-Signature={sig}'
    h["authorization"] = f'AWS4-HMAC-SHA256 Credential={c["ak"]}/{scope}, SignedHeaders={sh}, Signature={sig}'
    del h["host"]
    return f'https://{c["host"]}{quote(path, safe="/-_.~")}' + (f"?{cq}" if cq else ""), h


def tos_request(method, path, query=None, data=b"", headers=None):
    import hashlib
    c = tos_cfg()
    url, h = _sigv4(c, method, path, query or {}, headers or {}, hashlib.sha256(data).hexdigest())
    return http(method, url, data=data, headers=h, timeout=600)


def tos_upload(src, expires=3 * 3600):
    """Upload local file to own bucket, return a presigned HTTPS GET URL."""
    import hashlib
    data = open(src, "rb").read()
    ext = os.path.splitext(src)[1].lower() or ".bin"
    path = "/" + TOS_PREFIX + hashlib.sha1(data).hexdigest()[:16] + ext
    ct = mimetypes.guess_type(src)[0] or "application/octet-stream"
    t0 = time.time()
    if tos_request("HEAD", path).status_code != 200:
        r = tos_request("PUT", path, data=data, headers={"Content-Type": ct})
        if r.status_code != 200:
            sys.exit(f"TOS upload failed HTTP {r.status_code}: {r.text[:400]}")
        print(f"uploaded {src} ({len(data)/1e6:.1f} MB) -> tos {path} in {time.time()-t0:.0f}s", file=sys.stderr)
    else:
        print(f"already in bucket: {path}", file=sys.stderr)
    return _sigv4(tos_cfg(), "GET", path, {}, {}, "UNSIGNED-PAYLOAD", expires=expires)


def tos_setup(a):
    """Check access and set a lifecycle rule: objects under seed-audio/ expire after 1 day."""
    import hashlib
    xml = (f'<LifecycleConfiguration><Rule><ID>seed-audio-expire</ID><Prefix>{TOS_PREFIX}</Prefix>'
           '<Status>Enabled</Status><Expiration><Days>1</Days></Expiration></Rule></LifecycleConfiguration>').encode()
    md5 = base64.b64encode(hashlib.md5(xml).digest()).decode()
    r = tos_request("PUT", "/", {"lifecycle": ""}, xml, {"Content-MD5": md5, "Content-Type": "application/xml"})
    print("lifecycle:", r.status_code, r.text[:300])
    r = tos_request("GET", "/", {"lifecycle": ""})
    print("readback:", r.status_code, r.text[:400])



def media_url(src, kind):
    """URL / tos:// / speaker:// / file:// pass through; local file -> data: base64."""
    if "://" in src:
        return src
    if not os.path.isfile(src):
        sys.exit(f"not found: {src}")
    if kind == "video":
        # API docs: video accepts only HTTP(S) URL or tos:// URI.
        # API rejects base64 video and Ark file:// IDs: upload to own TOS bucket, pass presigned URL.
        if os.environ.get("SEED_AUDIO_DRY"):
            return f"<would upload {src} to own TOS bucket>"
        return tos_upload(src)
    size = os.path.getsize(src)
    lim = {"audio": 15, "image": 10, "video": 200}[kind] * 1024 * 1024
    if size > lim:
        sys.exit(f"{src}: {size/1e6:.1f} MB exceeds {kind} limit")
    ext = os.path.splitext(src)[1].lower().lstrip(".")
    if kind == "audio":
        if ext not in ("wav", "mp3"):
            sys.exit("audio must be wav or mp3")
        mime = f"audio/{ext}"  # API rejects audio/x-wav, audio/mpeg
    else:
        mime = (mimetypes.guess_type(src)[0] or f"{kind}/{ext}").lower()
    return f"data:{mime};base64," + base64.b64encode(open(src, "rb").read()).decode()


def read_prompt(a):
    if a.prompt_file:
        t = open(a.prompt_file, encoding="utf-8").read().strip()
    elif a.prompt:
        t = a.prompt.strip()
    else:
        sys.exit("need --prompt-file or --prompt")
    if len(t) > 10000:
        sys.exit(f"prompt is {len(t)} chars; max 10000")
    return t


def build(a):
    content = [{"type": "text", "text": read_prompt(a)}]
    has_video = False
    if a.cmd == "separate":
        content.append({"type": "audio_url", "audio_url": {"url": media_url(a.audio, "audio")}, "role": "separate_audio"})
    else:
        if a.image and (a.video or a.audio):
            sys.exit("image cannot be combined with video or audio")
        if len(a.audio or []) > 6:
            sys.exit("max 6 reference audios")
        if a.video:
            has_video = True
            content.append({"type": "video_url", "video_url": {"url": media_url(a.video, "video")}, "role": "reference_video"})
        for s in a.audio or []:
            content.append({"type": "audio_url", "audio_url": {"url": media_url(s, "audio")}, "role": "reference_audio"})
        if a.image:
            content.append({"type": "image_url", "image_url": {"url": media_url(a.image, "image")}, "role": "reference_image"})
    body = {"model": a.model, "content": content, "output_format": a.format,
            "audio_config": {"sample_rate": 48000 if a.format == "ogg_opus" else a.sample_rate},
            "watermark": a.watermark}
    if a.cmd == "gen":
        if a.loudness:
            body["audio_config"]["loudness_rate"] = a.loudness
        inc = []
        if has_video and not a.no_video_out:
            inc.append("video_url")
        if a.subtitles:
            inc += ["subtitles.srt", "subtitles.jsonl"]
        if inc:
            body["include"] = inc
    return body


def redact(body):
    b = json.loads(json.dumps(body))
    for c in b["content"]:
        for k in ("audio_url", "video_url", "image_url"):
            if k in c and c[k]["url"].startswith("data:"):
                c[k]["url"] = c[k]["url"][:40] + f"...<{len(c[k]['url'])} chars>"
    return b


def ext_from(url, default):
    path = url.split("?")[0]
    e = os.path.splitext(path)[1]
    return e if 1 < len(e) <= 6 else default


def download(url, dest):
    for i in range(3):
        try:
            r = http("GET", url, timeout=300)
            if r.status_code != 200:
                raise RuntimeError(f"HTTP {r.status_code}")
            tmp = dest + ".part"
            open(tmp, "wb").write(r.content)
            os.replace(tmp, dest)
            return
        except Exception as e:
            if i == 2:
                raise
            print(f"download retry ({e})", file=sys.stderr)
            time.sleep(3)


def save_outputs(resp, prefix, fmt):
    out = []
    c = resp.get("content") or {}
    audios = c.get("audios") or []
    for i, au in enumerate(audios):
        tag = "" if len(audios) == 1 else f".{i+1}_{au.get('type','track')}"
        d = f"{prefix}{tag}.{ 'ogg' if fmt == 'ogg_opus' else fmt}"
        download(au["url"], d); out.append(d)
        if au.get("description"):
            print(f"  track {i+1} [{au.get('type')}]: {au['description']}")
    if c.get("video_url"):
        d = prefix + ".dubbed" + ext_from(c["video_url"], ".mp4")
        download(c["video_url"], d); out.append(d)
    for key_, suf in (("subtitles", ""), ("subtitles_source", ".source")):
        for s in c.get(key_) or []:
            d = f"{prefix}{suf}.{s.get('format','txt')}"
            download(s["url"], d); out.append(d)
    return out


def run(a):
    if a.dry_run:
        os.environ["SEED_AUDIO_DRY"] = "1"
    body = build(a)
    prefix = a.out
    os.makedirs(os.path.dirname(os.path.abspath(prefix)), exist_ok=True)
    rj = prefix + ".response.json"
    if a.dry_run:
        print(json.dumps(redact(body), ensure_ascii=False, indent=2)); return
    if os.path.exists(rj) and not a.force:
        resp = json.load(open(rj, encoding="utf-8"))
        age = time.time() - resp.get("created", 0)
        if "error" not in resp and age < 23 * 3600:
            print(f"reusing {rj} ({age/3600:.1f} h old, no new charge)")
            for f in save_outputs(resp, prefix, resp.get("output_format", a.format)):
                print("saved", f)
            return
        sys.exit(f"{rj} exists but is expired or an error; use --force to regenerate (PAID)")
    json.dump(redact(body), open(prefix + ".request.json", "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    t0 = time.time()
    r = http("POST", f"{BASE}/contents/generations", json.dumps(body).encode(), timeout=a.timeout,
             headers={"Authorization": f"Bearer {key()}", "Content-Type": "application/json"})
    try:
        resp = r.json()
    except Exception:
        sys.exit(f"HTTP {r.status_code}: {r.text[:500]}")
    if r.status_code != 200 or resp.get("error"):
        print(json.dumps(resp, ensure_ascii=False, indent=2))
        sys.exit(f"HTTP {r.status_code} after {time.time()-t0:.0f}s")
    json.dump(resp, open(rj, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    u = resp.get("usage", {})
    print(f"ok in {time.time()-t0:.0f}s; billed duration {u.get('duration_ms')} ms, final {u.get('final_duration_ms')} ms")
    for f in save_outputs(resp, prefix, resp.get("output_format", a.format)):
        print("saved", f)


ASSET_TAIL = "这是一条单独的音效素材，声音从最开头立刻出现，近距离录制，清晰饱满有细节，背景完全安静，余音完整自然衰减，不要被截断。无人声、无音乐。"


def assets(a):
    """One T2A call per line of LIST ('name | seconds | description'), 5 at a time."""
    import subprocess
    from concurrent.futures import ThreadPoolExecutor
    jobs = []
    for ln in open(a.list, encoding="utf-8"):
        ln = ln.strip()
        if not ln or ln.startswith("#"):
            continue
        name, secs, desc = [x.strip() for x in ln.split("|", 2)]
        jobs.append((name, f"纯音效，总时长约{secs}秒。{desc.rstrip('。')}。{ASSET_TAIL}"))
    if a.only:
        jobs = [j for j in jobs if j[0] in a.only]
    os.makedirs(os.path.join(a.out_dir, "prompts"), exist_ok=True)

    def one(j):
        name, prompt = j
        pf = os.path.join(a.out_dir, "prompts", name + ".txt")
        open(pf, "w", encoding="utf-8").write(prompt)
        cmd = [sys.executable, os.path.abspath(__file__), "gen", "--prompt-file", pf, "--out", os.path.join(a.out_dir, name)]
        cmd += ["--dry-run"] if a.dry_run else []
        cmd += ["--force"] if a.force else []
        r = subprocess.run(cmd, capture_output=True, text=True)
        tail = (r.stdout + r.stderr).strip().splitlines()
        return name, r.returncode, (tail[0] if tail and not a.dry_run else "dry-run ok" if r.returncode == 0 else tail[-1] if tail else "")

    bad = 0
    with ThreadPoolExecutor(5) as ex:
        for name, rc, msg in ex.map(one, jobs):
            bad += rc != 0
            print(f"{name:18s} {'ok ' if rc == 0 else 'FAIL'} {msg}")
    sys.exit(1 if bad else 0)


def main():
    p = argparse.ArgumentParser()
    sp = p.add_subparsers(dest="cmd", required=True)
    for name in ("gen", "separate"):
        s = sp.add_parser(name)
        s.add_argument("--prompt-file"); s.add_argument("--prompt")
        s.add_argument("--out", required=True, help="output prefix, e.g. out/shot01")
        s.add_argument("--format", default="wav", choices=["wav", "mp3", "pcm", "ogg_opus"])
        s.add_argument("--sample-rate", type=int, default=48000, choices=[8000, 16000, 24000, 32000, 44100, 48000])
        s.add_argument("--watermark", action="store_true")
        s.add_argument("--model", default=MODEL)
        s.add_argument("--timeout", type=int, default=1200)
        s.add_argument("--dry-run", action="store_true")
        s.add_argument("--force", action="store_true")
        if name == "gen":
            s.add_argument("--video", help="reference video: local path (auto-uploaded to own TOS bucket), HTTPS URL or tos://")
            s.add_argument("--audio", action="append", help="reference audio: path/URL/speaker://ID/file://ID (repeatable, <=6)")
            s.add_argument("--image", help="reference image (not with video/audio)")
            s.add_argument("--no-video-out", action="store_true", help="skip the muxed dubbed video")
            s.add_argument("--subtitles", action="store_true")
            s.add_argument("--loudness", type=int, default=0, help="loudness_rate -50..100")
        else:
            s.add_argument("--audio", required=True, help="audio to split: path or URL")
    sp.add_parser("tos-setup", help="check bucket access + set 1-day expiry on seed-audio/")
    s = sp.add_parser("assets", help="generate one SFX asset per line of a list file (name | seconds | description)")
    s.add_argument("list"); s.add_argument("--out-dir", required=True)
    s.add_argument("--only", nargs="+", help="only these asset names (for retakes; add --force)")
    s.add_argument("--dry-run", action="store_true"); s.add_argument("--force", action="store_true")
    a = p.parse_args()
    {"tos-setup": tos_setup, "assets": assets}.get(a.cmd, run)(a)


if __name__ == "__main__":
    main()
