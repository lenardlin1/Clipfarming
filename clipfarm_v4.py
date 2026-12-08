#!/usr/bin/env python3
"""ClipFarm v4: platform presets, dark mode, clip preview grid, pick-and-download.

Needs: python3, yt-dlp, ffmpeg (both on your PATH).  Run: python3 clipfarm_v4.py
Only use it on videos you own or have permission to repurpose.
"""
import json, os, re, shutil, subprocess, tempfile, threading, time, uuid, webbrowser, zipfile
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

PORT = 8765
WORK = Path(tempfile.gettempdir()) / "clipfarm"
CACHE = WORK / "cache"
CACHE.mkdir(parents=True, exist_ok=True)
JOBS = {}
YT = re.compile(r"^https?://([a-z0-9-]+\.)?(youtube\.com|youtu\.be)/", re.I)
BITRATE = {480: "1500k", 720: "3500k", 1080: "6000k"}
_ENC = []


def sh(cmd):
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode:
        tail = (r.stderr or r.stdout).strip().splitlines()[-1:] or ["command failed"]
        raise RuntimeError(f"{cmd[0]}: {tail[0]}")
    return r.stdout


def clean_old():
    """Delete cached videos and finished jobs older than 24 hours."""
    now = time.time()
    for f in list(CACHE.glob("*")) + [x for x in WORK.glob("*") if x.name != "cache"]:
        try:
            if now - f.stat().st_mtime > 86400:
                shutil.rmtree(f) if f.is_dir() else f.unlink()
        except OSError:
            pass


def pick_encoder():
    if _ENC:
        return _ENC[0]
    found = None
    try:
        names = sh(["ffmpeg", "-hide_banner", "-encoders"])
    except Exception:
        names = ""
    for e in ("h264_videotoolbox", "h264_nvenc", "h264_amf", "h264_qsv"):
        if e in names:
            try:
                sh(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=c=black:s=256x256:d=0.2",
                    "-pix_fmt", "yuv420p", "-c:v", e, "-f", "null", "-"])
                found = e
                break
            except Exception:
                pass
    _ENC.append(found)
    return found


def vfilter(aspect, q):
    if aspect == "9:16":
        return f"crop=ih*9/16:ih,scale={q}:{round(q * 16 / 9 / 2) * 2}"
    if aspect == "1:1":
        return f"crop=ih:ih,scale={q}:{q}"
    return f"scale=-2:{q}"


def encode(src, s, length, vf, q, out, hw):
    base = ["ffmpeg", "-y", "-loglevel", "error", "-ss", str(s), "-i", str(src),
            "-t", str(length), "-vf", vf]
    if hw:
        try:
            sh(base + ["-pix_fmt", "yuv420p", "-c:v", hw, "-b:v", BITRATE[q], "-c:a", "aac", str(out)])
            return
        except Exception:
            pass
    sh(base + ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-threads", "2",
               "-c:a", "aac", str(out)])


def download(url, h, vid, j):
    found = [f for f in CACHE.glob(f"{vid}_{h}.*") if f.suffix not in (".part", ".ytdl")]
    if found:
        j["msg"] = "Using already-downloaded video..."
        return found[0]
    fmt = (f"bv*[height<={h}][vcodec^=avc1]+ba[ext=m4a]/b[height<={h}][vcodec^=avc1]/"
           f"bv*[height<={h}]+ba/b")
    cmd = ["yt-dlp", "--no-playlist", "-f", fmt, "--merge-output-format", "mp4", "--newline",
           "--no-warnings", "--progress-template",
           "download:%(progress._percent_str)s of %(progress._total_bytes_str)s "
           "at %(progress._speed_str)s ETA %(progress._eta_str)s",
           "-o", str(CACHE / f"{vid}_{h}.%(ext)s")]
    if shutil.which("aria2c"):
        cmd += ["--downloader", "aria2c", "--downloader-args", "aria2c:-x 16 -s 16 -k 1M"]
    else:
        cmd += ["-N", "8", "--http-chunk-size", "10M"]
    proc = subprocess.Popen(cmd + [url], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    tail = []
    for line in proc.stdout:
        line = line.strip()
        if line:
            tail = (tail + [line])[-3:]
            if "ETA" in line and " at " in line:
                j["msg"] = "Downloading: " + line
        if j.get("cancel"):
            proc.kill()
            raise RuntimeError("Cancelled.")
    if proc.wait():
        raise RuntimeError("yt-dlp: " + (tail[-1] if tail else "download failed"))
    found = [f for f in CACHE.glob(f"{vid}_{h}.*") if f.suffix not in (".part", ".ytdl")]
    if not found:
        raise RuntimeError("Download finished but the file was not found.")
    return found[0]


def plan(D, off, L, n, mode):
    if off + L > D:
        return []
    if mode == "seq":
        out, s = [], off
        while s + L <= D and len(out) < n:
            out.append(s)
            s += L
        return out
    if n == 1:
        return [off]
    return [round(off + i * (D - off - L) / (n - 1)) for i in range(n)]


def run(jid, p):
    j = JOBS[jid]
    d = WORK / jid
    try:
        d.mkdir()
        j["msg"] = "Reading video info..."
        info = json.loads(sh(["yt-dlp", "-J", "--no-playlist", p["url"]]))
        starts = plan(int(info["duration"]), p["off"], p["len"], p["n"], p["mode"])
        if not starts:
            raise RuntimeError("Video is too short for those settings.")
        qs = sorted(p["q"])
        j["msg"] = f"Downloading \"{info.get('title', 'video')[:60]}\"..."
        src = download(p["url"], max(qs), info.get("id", jid), j)
        j["total"] = len(starts) * len(qs)
        for q in qs:
            (d / "clips" / f"{q}p").mkdir(parents=True, exist_ok=True)
        hw = pick_encoder() if p["hw"] else None
        lock = threading.Lock()

        def cut(i, s, q):
            if j.get("cancel"):
                raise RuntimeError("Cancelled.")
            encode(src, s, p["len"], vfilter(p["aspect"], q), q, d / "clips" / f"{q}p" / f"clip_{i:02d}.mp4", hw)
            with lock:
                j["done"] += 1
                j["msg"] = f"Cutting clips... {j['done']}/{j['total']}"

        workers = 2 if hw else max(2, min(6, (os.cpu_count() or 4) // 2))
        j["msg"] = f"Cutting clips ({hw or 'CPU'} encoder, {workers} at a time)..."
        with ThreadPoolExecutor(max_workers=workers) as ex:
            for f in [ex.submit(cut, i, s, q) for i, s in enumerate(starts, 1) for q in qs]:
                f.result()
        j["msg"] = "Zipping..."
        shutil.make_archive(str(WORK / jid), "zip", d / "clips")
        j.update(status="done", msg="Ready!", n=len(starts), qs=qs, len=p["len"],
                 times=[[s, s + p["len"]] for s in starts])
    except Exception as e:
        j.update(status="error", msg=str(e))


def clamp(v, lo, hi, default):
    try:
        return max(lo, min(hi, int(v)))
    except (TypeError, ValueError):
        return default


PAGE = r"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>ClipFarm</title>
<style>
:root{--bg:#f6f5fb;--card:#fff;--ink:#16141f;--mute:#5f5b75;--line:#e4e1f0;--a:#6d4aff;--ok:#1a7f56;--err:#c8284d}
:root[data-theme=dark]{--bg:#0e0d16;--card:#181625;--ink:#f1effa;--mute:#a09cba;--line:#2a2740;--a:#8b6dff;--ok:#3ecf8e;--err:#ff6b8a;color-scheme:dark}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.5 system-ui,-apple-system,sans-serif}
.w{max-width:860px;margin:0 auto;padding:28px 18px 70px}.top{display:flex;justify-content:space-between;align-items:center}
h1{font-size:2.2rem;margin:0;letter-spacing:-.03em}h1 b{color:var(--a)}.sub{color:var(--mute);margin:4px 0 20px}
.card{background:var(--card);border:1px solid var(--line);border-radius:20px;padding:22px;margin-bottom:18px}
label,.lab{display:block;font-size:.76rem;font-weight:700;letter-spacing:.05em;text-transform:uppercase;color:var(--mute);margin:16px 0 6px}
.card>:first-child{margin-top:0}
input[type=text],select{width:100%;padding:12px;border-radius:12px;border:1px solid var(--line);background:var(--bg);color:var(--ink);font:inherit}
input[type=range]{width:100%;accent-color:var(--a)}.r{display:grid;grid-template-columns:1fr 1fr;gap:16px}
.chips{display:flex;gap:8px;flex-wrap:wrap}.chips button,.chips label.q{margin:0;text-transform:none;letter-spacing:0;font-size:.95rem;font-weight:600;color:var(--mute);background:var(--card);border:1px solid var(--line);border-radius:999px;padding:8px 16px;cursor:pointer;display:inline-flex;gap:6px;align-items:center}
.chips button[aria-pressed=true],.chips label.q:has(input:checked){background:var(--a);border-color:var(--a);color:#fff}
.chips input{display:none}.chk{display:flex;gap:10px;align-items:center;margin:12px 0 0;font-size:.95rem;text-transform:none;letter-spacing:0;color:var(--ink);font-weight:500}
.btn{display:block;width:100%;margin-top:18px;padding:15px;border:0;border-radius:12px;background:var(--a);color:#fff;font:700 1.05rem inherit;font-family:inherit;cursor:pointer;text-align:center;text-decoration:none}
.btn:disabled{opacity:.5;cursor:wait}.btn.ghost{background:var(--card);color:var(--ink);border:1px solid var(--line)}
.mini{background:var(--bg);border:1px solid var(--line);color:var(--ink);border-radius:10px;padding:8px 12px;font:600 .85rem inherit;font-family:inherit;cursor:pointer;text-decoration:none}
.info{display:none;gap:14px;align-items:center;margin-top:12px}.info img{width:120px;border-radius:10px;aspect-ratio:16/9;object-fit:cover}
.bar{height:12px;background:var(--line);border-radius:8px;overflow:hidden;margin:12px 0}.bar i{display:block;height:100%;width:0;background:var(--a);transition:width .4s}
.mono{font:14px ui-monospace,Menlo,Consolas,monospace}.err{color:var(--err)}.ok{color:var(--ok)}.hide{display:none}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(180px,1fr));gap:12px;margin-top:14px}
.cl{border:1px solid var(--line);border-radius:14px;overflow:hidden;background:var(--bg)}.cl video{width:100%;display:block;background:#000;max-height:260px}
.cl div{display:flex;justify-content:space-between;align-items:center;padding:8px 10px;font-size:.85rem;gap:6px}
.bar2{display:flex;gap:10px;flex-wrap:wrap;align-items:center;justify-content:space-between}
</style></head><body><div class="w">
<div class="top"><h1>Clip<b>Farm</b></h1><button class="mini" id="th" type="button">Dark mode</button></div>
<p class="sub">Paste a YouTube link. Get a zip of clips, ready for social media.</p>
<div class="card">
<label for="url">YouTube link</label><input id="url" type="text" placeholder="https://www.youtube.com/watch?v=...">
<div class="info" id="info"><img id="th0" alt=""><div><b id="ti"></b><div class="mono" id="du"></div></div></div>
<span class="lab">Preset</span>
<div class="chips" id="pre"><button type="button" data-p="shorts" aria-pressed="true">Shorts / Reels / TikTok</button>
<button type="button" data-p="square" aria-pressed="false">Instagram post</button>
<button type="button" data-p="wide" aria-pressed="false">YouTube / X</button></div>
<div class="r"><div><label for="sh">Shape</label><select id="sh"><option value="9:16">Vertical 9:16</option><option value="1:1">Square 1:1</option><option value="orig">Original (wide)</option></select></div>
<div><label for="mode">Layout</label><select id="mode"><option value="spread">Spread across video</option><option value="seq">Back-to-back</option></select></div></div>
<div class="r"><div><label>Clips: <b id="nv">30</b></label><input id="n" type="range" min="25" max="50" value="30"></div>
<div><label>Length: <b id="lv">60</b>s</label><input id="l" type="range" min="15" max="90" step="5" value="60"></div></div>
<label for="off">Start from (seconds)</label><input id="off" type="text" value="0">
<span class="lab">Quality</span>
<div class="chips"><label class="q"><input type="checkbox" class="qq" value="480" checked>480p</label>
<label class="q"><input type="checkbox" class="qq" value="720" checked>720p</label>
<label class="q"><input type="checkbox" class="qq" value="1080" checked>1080p</label></div>
<label class="chk"><input type="checkbox" id="hw" checked> Use hardware encoding if available (much faster)</label>
<label class="chk"><input type="checkbox" id="own"> I own this video or have permission to use it</label>
<button class="btn" id="go" type="button">Make my clips</button></div>

<div class="card hide" id="prog"><span class="lab">Working on it</span><div class="mono" id="msg"></div>
<div class="bar"><i id="fill"></i></div><button class="mini" id="cx" type="button">Cancel</button></div>

<div class="card hide" id="res"><div class="bar2"><b class="ok" id="rt"></b>
<div class="chips"><button class="mini" id="all" type="button">Select all</button><button class="mini" id="none" type="button">Select none</button></div></div>
<div class="bar2" style="margin-top:12px"><div><label for="dq" style="margin:0 0 4px">Download quality</label><select id="dq"></select></div>
<a class="btn" id="dls" style="width:auto;margin:0;padding:12px 20px" href="#">Download selected</a></div>
<div class="grid" id="grid"></div></div>
</div>
<script>
const $=i=>document.getElementById(i),Q=s=>[...document.querySelectorAll(s)];
const PRE={shorts:["9:16",60],square:["1:1",60],wide:["orig",45]};let JID="",N=0;
function theme(t){document.documentElement.dataset.theme=t;$("th").textContent=t==="dark"?"Light mode":"Dark mode";try{localStorage.cft=t}catch(e){}}
theme((()=>{try{if(localStorage.cft)return localStorage.cft}catch(e){}return matchMedia("(prefers-color-scheme:dark)").matches?"dark":"light"})());
$("th").onclick=()=>theme(document.documentElement.dataset.theme==="dark"?"light":"dark");
function preset(k){const[a,l]=PRE[k];$("sh").value=a;$("l").value=l;$("lv").textContent=l;
 Q("#pre button").forEach(b=>b.setAttribute("aria-pressed",b.dataset.p===k))}
Q("#pre button").forEach(b=>b.onclick=()=>preset(b.dataset.p));
$("n").oninput=e=>$("nv").textContent=e.target.value;$("l").oninput=e=>$("lv").textContent=e.target.value;
try{const s=JSON.parse(localStorage.cfs||"{}");for(const k in s){const e=$(k);if(e&&k!=="url"&&k!=="own"){e.type==="checkbox"?e.checked=s[k]:e.value=s[k]}}
 $("nv").textContent=$("n").value;$("lv").textContent=$("l").value}catch(e){}
function save(){try{const s={};["sh","mode","n","l","off","hw"].forEach(k=>s[k]=$(k).type==="checkbox"?$(k).checked:$(k).value);localStorage.cfs=JSON.stringify(s)}catch(e){}}
$("url").onchange=async()=>{const u=$("url").value.trim();$("info").style.display="none";if(!u)return;
 try{const r=await (await fetch("/api/info?url="+encodeURIComponent(u))).json();if(r.title){$("ti").textContent=r.title;
 $("du").textContent=Math.floor(r.duration/60)+" min "+r.duration%60+" s";$("th0").src=r.thumb||"";$("info").style.display="flex"}}catch(e){}};
$("go").onclick=async()=>{const q=Q(".qq:checked").map(x=>+x.value);const m=$("msg");
 if(!$("own").checked){alert("Please confirm you own the video or have permission to use it.");return}
 if(!q.length){alert("Pick at least one quality.");return}
 save();$("go").disabled=true;$("res").classList.add("hide");$("prog").classList.remove("hide");$("fill").style.width="3%";m.className="mono";m.textContent="Starting...";
 const r=await (await fetch("/api/start",{method:"POST",body:JSON.stringify({url:$("url").value.trim(),n:+$("n").value,len:+$("l").value,
  off:+$("off").value||0,mode:$("mode").value,q,aspect:$("sh").value,hw:$("hw").checked})})).json();
 if(r.error){fail(r.error);return}JID=r.id;
 const t=setInterval(async()=>{const s=await (await fetch("/api/status?id="+JID)).json();
  m.textContent=s.msg;$("fill").style.width=(s.total?Math.max(8,s.done/s.total*100):8)+"%";
  if(s.status==="done"){clearInterval(t);$("go").disabled=false;$("prog").classList.add("hide");show(s)}
  if(s.status==="error"){clearInterval(t);fail(s.msg)}},1000)};
$("cx").onclick=()=>{fetch("/api/cancel?id="+JID)};
function fail(t){const m=$("msg");m.className="mono err";m.textContent=t;$("go").disabled=false;$("fill").style.width="0"}
function fmt(t){return Math.floor(t/60)+":"+String(t%60).padStart(2,"0")}
function show(s){N=s.n;$("res").classList.remove("hide");$("rt").textContent=s.n+" clips x "+s.qs.length+" quality ready";
 $("dq").innerHTML='<option value="">All qualities</option>'+s.qs.map(q=>`<option value="${q}">${q}p only</option>`).join("");
 const lo=s.qs[0];$("grid").innerHTML=s.times.map((t,i)=>{const n=i+1,p=String(n).padStart(2,"0");
  return `<div class="cl"><video controls preload="metadata" src="/clip?id=${JID}&q=${lo}&n=${n}#t=0.1"></video>
  <div><label class="chk" style="margin:0"><input type="checkbox" class="sel" value="${n}" checked>Clip ${p}</label><span class="mono">${fmt(t[0])}</span>
  <a class="mini" href="/download?id=${JID}&sel=${n}&q=${$("dq").value}" data-one="${n}">Get</a></div></div>`}).join("");
 Q("[data-one]").forEach(a=>a.onclick=()=>{a.href=`/download?id=${JID}&sel=${a.dataset.one}&q=${$("dq").value}`});upd()}
function upd(){const s=Q(".sel:checked").map(x=>x.value);$("dls").textContent="Download selected ("+s.length+")";
 $("dls").href=`/download?id=${JID}&sel=${s.join(",")}&q=${$("dq").value}`;$("dls").style.opacity=s.length?1:.5}
document.addEventListener("change",e=>{if(e.target.classList.contains("sel")||e.target.id==="dq")upd()});
$("all").onclick=()=>{Q(".sel").forEach(c=>c.checked=true);upd()};$("none").onclick=()=>{Q(".sel").forEach(c=>c.checked=false);upd()};
</script></body></html>"""


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, body, ctype="application/json"):
        b = body if isinstance(body, bytes) else body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def file(self, path, ctype, name=None):
        size = path.stat().st_size
        a, b, code = 0, size - 1, 200
        m = re.match(r"bytes=(\d*)-(\d*)", self.headers.get("Range", ""))
        if m and (m.group(1) or m.group(2)):
            a = int(m.group(1)) if m.group(1) else max(0, size - int(m.group(2)))
            b = int(m.group(2)) if m.group(1) and m.group(2) else size - 1
            b, code = min(b, size - 1), 206
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(b - a + 1))
        if code == 206:
            self.send_header("Content-Range", f"bytes {a}-{b}/{size}")
        if name:
            self.send_header("Content-Disposition", f'attachment; filename="{name}"')
        self.end_headers()
        with open(path, "rb") as fh:
            fh.seek(a)
            left = b - a + 1
            while left > 0:
                chunk = fh.read(min(65536, left))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except OSError:
                    break
                left -= len(chunk)

    def do_GET(self):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        j = JOBS.get(q.get("id", ""))
        if u.path == "/":
            return self.send(200, PAGE, "text/html; charset=utf-8")
        if u.path == "/api/info":
            try:
                if not YT.match(q.get("url", "")):
                    raise ValueError
                i = json.loads(sh(["yt-dlp", "-J", "--no-playlist", q["url"]]))
                return self.send(200, json.dumps({"title": i.get("title", ""), "duration": int(i["duration"]),
                                                  "thumb": i.get("thumbnail", "")}))
            except Exception:
                return self.send(200, "{}")
        if j is None:
            return self.send(404, "{}")
        if u.path == "/api/status":
            return self.send(200, json.dumps(j))
        if u.path == "/api/cancel":
            j["cancel"] = True
            return self.send(200, "{}")
        if j["status"] != "done":
            return self.send(404, "{}")
        d = WORK / q["id"] / "clips"
        if u.path == "/clip":
            qq, n = clamp(q.get("q"), 0, 9999, 0), clamp(q.get("n"), 1, 999, 0)
            f = d / f"{qq}p" / f"clip_{n:02d}.mp4"
            return self.file(f, "video/mp4") if qq in j["qs"] and f.exists() else self.send(404, "{}")
        if u.path == "/download":
            sel = [int(x) for x in q.get("sel", "").split(",") if x.isdigit() and 1 <= int(x) <= j["n"]]
            qs = [int(q["q"])] if q.get("q", "").isdigit() and int(q["q"]) in j["qs"] else j["qs"]
            if not q.get("sel") and len(qs) == len(j["qs"]):
                return self.file(WORK / f"{q['id']}.zip", "application/zip", "clips.zip")
            if not sel:
                return self.send(400, "{}")
            tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".zip", dir=WORK)
            with zipfile.ZipFile(tmp, "w", zipfile.ZIP_STORED) as z:
                for qq in qs:
                    for n in sel:
                        z.write(d / f"{qq}p" / f"clip_{n:02d}.mp4", f"{qq}p/clip_{n:02d}.mp4")
            tmp.close()
            try:
                self.file(Path(tmp.name), "application/zip", "clips.zip")
            finally:
                os.unlink(tmp.name)
            return
        self.send(404, "{}")

    def do_POST(self):
        if self.path != "/api/start":
            return self.send(404, "{}")
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
        except ValueError:
            return self.send(400, json.dumps({"error": "Bad request."}))
        url = str(body.get("url", ""))
        if not YT.match(url):
            return self.send(200, json.dumps({"error": "Please paste a valid YouTube link."}))
        qs = [x for x in body.get("q", []) if x in (480, 720, 1080)]
        if not qs:
            return self.send(200, json.dumps({"error": "Pick at least one quality."}))
        aspect = body.get("aspect") if body.get("aspect") in ("9:16", "1:1") else "orig"
        p = {"url": url, "n": clamp(body.get("n"), 1, 100, 30), "len": clamp(body.get("len"), 5, 120, 60),
             "off": clamp(body.get("off"), 0, 10**6, 0), "mode": "seq" if body.get("mode") == "seq" else "spread",
             "q": qs, "aspect": aspect, "hw": bool(body.get("hw"))}
        jid = uuid.uuid4().hex[:12]
        JOBS[jid] = {"status": "running", "msg": "Queued...", "done": 0, "total": 0}
        threading.Thread(target=run, args=(jid, p), daemon=True).start()
        self.send(200, json.dumps({"id": jid}))


if __name__ == "__main__":
    for tool in ("yt-dlp", "ffmpeg"):
        if not shutil.which(tool):
            raise SystemExit(f"Missing '{tool}'. Install it first, then run this again.")
    clean_old()
    print("Hardware encoder:", pick_encoder() or "none found (using CPU)")
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), H)
    print(f"ClipFarm running at http://127.0.0.1:{PORT}  (Ctrl+C to stop)")
    webbrowser.open(f"http://127.0.0.1:{PORT}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
