import json, os, re, secrets, shutil, subprocess, sys, tempfile, threading, time, traceback
from http.server import BaseHTTPRequestHandler, HTTPServer
import requests

TOKEN = os.environ.get("BOT_TOKEN", "")
SELF_URL = os.environ.get("SELF_URL", "")
API = "https://api.telegram.org/bot" + TOKEN
UA = {"User-Agent": "Mozilla/5.0"}
MAXV, MAXP = 50 * 1024 * 1024, 10 * 1024 * 1024
LIMIT = 45 * 1024 * 1024
MAX_SIDE, CRF_HQ = 1920, 19
FPS, STATIC = 30, 3.0
FILL = os.environ.get("FILL", "1") == "1"
CW, CH = 720, 1280
VF = (f"scale={CW}:{CH}:force_original_aspect_ratio=decrease,"
      f"pad={CW}:{CH}:(ow-iw)/2:(oh-ih)/2:color=black,fps={FPS}")


def say(*a): print(*a, flush=True)


def api(m, **kw):
    r = requests.post(f"{API}/{m}", json=kw, timeout=90).json()
    if not r.get("ok"): raise RuntimeError(r.get("description", "api error"))
    return r["result"]


def api_up(m, files=None, **data):
    r = requests.post(f"{API}/{m}", data=data, files=files, timeout=300).json()
    if not r.get("ok"): raise RuntimeError(r.get("description", "api error"))
    return r["result"]


class _H(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200); self.end_headers(); self.wfile.write(b"ok")
    def log_message(self, *a): pass


def health():
    HTTPServer(("0.0.0.0", int(os.environ.get("PORT", 8080))), _H).serve_forever()


def keepalive():
    if not SELF_URL: return
    u = SELF_URL.rstrip("/")
    while True:
        time.sleep(240)
        try: requests.get(u, timeout=20)
        except Exception: pass


FF = None
def ff():
    global FF
    if FF: return FF
    FF = os.environ.get("FFMPEG_BIN") or "ffmpeg"
    try:
        subprocess.run([FF, "-version"], capture_output=True, check=True); return FF
    except Exception:
        import imageio_ffmpeg
        FF = imageio_ffmpeg.get_ffmpeg_exe(); return FF


def ex(cmd):
    p = subprocess.run(cmd, capture_output=True)
    if p.returncode != 0:
        raise RuntimeError("ffmpeg: " + p.stderr.decode("utf-8", "ignore")[-250:])


def dur(path):
    p = subprocess.run([ff(), "-i", path], capture_output=True)
    m = re.search(rb"Duration: (\d+):(\d+):(\d+\.\d+)", p.stderr or b"")
    return int(m[1]) * 3600 + int(m[2]) * 60 + float(m[3]) if m else 0.0


def set_canvas(path):
    """Khung = kích thước GỐC của slide đầu, chỉ chặn trần MAX_SIDE."""
    global VF, CW, CH
    p = subprocess.run([ff(), "-i", path], capture_output=True)
    m = re.search(rb", (\d{2,5})x(\d{2,5})", p.stderr or b"")
    w, h = (int(m[1]), int(m[2])) if m else (720, 1280)
    k = min(1.0, MAX_SIDE / max(w, h))
    CW = max(2, int(round(w * k)) // 2 * 2)
    CH = max(2, int(round(h * k)) // 2 * 2)
    VF = (f"scale={CW}:{CH}:force_original_aspect_ratio=decrease,"
          f"pad={CW}:{CH}:(ow-iw)/2:(oh-ih)/2:color=black,fps={FPS}")
    say("[canvas] %dx%d  (gốc %dx%d)" % (CW, CH, w, h))


def norm_clip(src, out, img=False, t=STATIC, crf=CRF_HQ):
    cmd = [ff(), "-y"]
    if img: cmd += ["-loop", "1", "-t", f"{t:.3f}"]
    ex(cmd + ["-i", src, "-vf", VF, "-an", "-c:v", "libx264", "-preset", "veryfast",
              "-crf", str(crf), "-pix_fmt", "yuv420p", out])


def to_h264(src, out, crf=CRF_HQ, wscale=None):
    vf = "scale=trunc(iw/2)*2:trunc(ih/2)*2,fps=%d" % FPS
    if wscale: vf = "scale=%d:-2,trunc(iw/2)*2:trunc(ih/2)*2,fps=%d" % (wscale, FPS)
    ex([ff(), "-y", "-i", src, "-vf", vf, "-c:v", "libx264", "-preset", "veryfast",
        "-crf", str(crf), "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k",
        "-movflags", "+faststart", out])


def fit_limit(path, wd):
    """Giữ chất lượng gốc; chỉ hạ dần khi file chạm trần Telegram."""
    if os.path.getsize(path) <= LIMIT: return path
    say("[size] %.1fMB > limit, nén lại" % (os.path.getsize(path) / 1048576))
    t = os.path.join(wd, "fit.mp4")
    for crf, ws in ((24, None), (26, None), (26, 1080), (28, 720)):
        to_h264(path, t, crf=crf, wscale=ws)
        if os.path.getsize(t) <= LIMIT:
            shutil.move(t, path); return path
    shutil.move(t, path); return path


def thumb(path, wd):
    t = os.path.join(wd, "t.jpg")
    for pre in (["-ss", "0.3"], []):
        p = subprocess.run([ff(), "-y"] + pre + ["-i", path, "-vf", "scale=320:-2",
                          "-frames:v", "1", t], capture_output=True)
        if p.returncode == 0 and os.path.exists(t) and os.path.getsize(t) > 0: return t
    return None


def fix(u): return "https://www.tikwm.com" + u if u.startswith("/") else u
def getb(u):
    r = requests.get(fix(u), headers=UA, timeout=120); r.raise_for_status(); return r.content
def wb(b, path):
    with open(path, "wb") as f: f.write(b)
def save(u, path): wb(getb(u), path)


def retry(fn, n=4, d=2):
    for i in range(n):
        try: return fn()
        except Exception:
            if i == n - 1: raise
            time.sleep(d)


def resolve(url):
    try:
        r = requests.get(url, headers=UA, timeout=20, allow_redirects=True)
        u = r.url.split("?")[0]
        if "tiktok.com" in u and ("/video/" in u or "/photo/" in u): return u
    except Exception: pass
    return url


def tikwm(url):
    last = "tikwm error"
    for u in dict.fromkeys([resolve(url), url]):
        try:
            r = requests.post("https://www.tikwm.com/api/", data={"url": u, "hd": 1},
                              headers=UA, timeout=30)
            j = r.json()
            if j.get("code") != 0: raise RuntimeError(j.get("msg", "tikwm error"))
            return j["data"]
        except Exception as e: last = str(e)
    raise RuntimeError(last)


def kind_of(d):
    if d.get("images") or d.get("live_images"): return "photo"
    if d.get("hdplay") or d.get("play"): return "video"
    raise RuntimeError("Link này không trả nội dung tải được.")


def items(d):
    imgs, live = d.get("images") or [], d.get("live_images") or []
    out = []
    for i, img in enumerate(imgs):
        lv = live[i] if i < len(live) and isinstance(live[i], str) and live[i] else None
        if lv: out.append(("v", lv))
        elif img: out.append(("p", img))
    if not out and live: out = [("v", x) for x in live if isinstance(x, str) and x]
    return out


def music_url(d):
    mi = d.get("music_info") or {}
    return mi.get("play") or mi.get("play_url")


CACHE = {}
def put(d):
    k = secrets.token_urlsafe(8); CACHE[k] = (time.time(), d)
    for t, (ts, _) in list(CACHE.items()):
        if time.time() - ts > 1800: CACHE.pop(t, None)
    return k


def got(k):
    v = CACHE.get(k)
    if not v or time.time() - v[0] > 1800:
        CACHE.pop(k, None); return None
    return v[1]


def send(chat, text, reply_to=None, kb=None):
    p = dict(chat_id=chat, text=text[:4000])
    if reply_to: p["reply_to_message_id"] = reply_to
    if kb: p["reply_markup"] = kb
    return api("sendMessage", **p)


def send_video(chat, path, wd, caption=None):
    t = thumb(path, wd)
    files = {"video": ("v.mp4", open(path, "rb"), "video/mp4")}
    if t: files["thumbnail"] = ("t.jpg", open(t, "rb"), "image/jpeg")
    data = dict(chat_id=chat, supports_streaming="true")
    if caption: data["caption"] = caption[:1000]
    try: api_up("sendVideo", files, **data)
    finally:
        for f in files.values():
            try: f[1].close()
            except Exception: pass


def send_audio(chat, b, title, performer):
    api_up("sendAudio", {"audio": ("a.mp3", b, "audio/mpeg")},
           chat_id=chat, title=(title or "audio")[:60], performer=(performer or "")[:60])


def send_album(chat, blobs):
    media, files = [], {}
    for i, (k, b) in enumerate(blobs):
        key = f"f{i}"
        if k == "p":
            files[key] = (f"p{i}.jpg", b, "image/jpeg")
            media.append({"type": "photo", "media": "attach://" + key})
        else:
            files[key] = (f"v{i}.mp4", b, "video/mp4")
            media.append({"type": "video", "media": "attach://" + key, "supports_streaming": True})
    api_up("sendMediaGroup", files, chat_id=chat, media=json.dumps(media))


def send_photos(chat, d):
    it = items(d)
    if not it: raise RuntimeError("Bài đăng không có ảnh.")
    wd = tempfile.mkdtemp()
    try:
        blobs = []
        for j, (k, u) in enumerate(it):
            b = retry(lambda u=u: getb(u))          # ảnh: byte gốc, không đụng
            if len(b) > (MAXV if k == "v" else MAXP):
                send(chat, "Có file vượt giới hạn Telegram."); return
            if k == "v":
                s = os.path.join(wd, f"s{j}.mp4"); o = os.path.join(wd, f"n{j}.mp4")
                wb(b, s); to_h264(s, o)
                with open(o, "rb") as f: b = f.read()
            blobs.append((k, b))
        for i in range(0, len(blobs), 10):
            part = blobs[i:i + 10]
            if len(part) == 1:
                k, b = part[0]
                if k == "p":
                    api_up("sendPhoto", {"photo": ("p.jpg", b, "image/jpeg")}, chat_id=chat)
                else:
                    p = os.path.join(wd, "one.mp4"); wb(b, p); send_video(chat, p, wd)
            else: send_album(chat, part)
    finally:
        shutil.rmtree(wd, ignore_errors=True)


def send_music(chat, d):
    u = music_url(d)
    if not u: raise RuntimeError("Bài này không có nhạc tải được.")
    b = retry(lambda: getb(u))
    if len(b) > MAXV: raise RuntimeError("Nhạc > 50MB.")
    mi = d.get("music_info") or {}
    send_audio(chat, b, mi.get("title"), mi.get("author"))


def send_merged(chat, d):
    it = items(d)
    if not it: raise RuntimeError("Không có nội dung để ghép.")
    wd = tempfile.mkdtemp()
    try:
        audio, total = None, 0.0
        if music_url(d):
            p = os.path.join(wd, "a.mp3")
            try:
                save(music_url(d), p); audio = p; total = dur(p)
            except Exception as e: say("nhạc lỗi:", e)
        per = max(1.2, min(total / len(it), 8.0)) if total else STATIC

        srcs = []
        for i, (k, u) in enumerate(it):
            s = os.path.join(wd, f"s{i:02d}." + ("mp4" if k == "v" else "jpg"))
            retry(lambda u=u, s=s: save(u, s))
            srcs.append((k, s))

        set_canvas(srcs[0][1])          # khung gốc của slide đầu

        clips = []
        for i, (k, s) in enumerate(srcs):
            o = os.path.join(wd, f"c{i:02d}.mp4")
            norm_clip(s, o, img=(k == "p"), t=per)
            clips.append(o)

        if FILL and audio and total > 0:
            have = sum(dur(c) for c in clips)
            if 0.1 < have < total - 0.3:
                reps = min(int(total / have) + 1, 40)
                base = list(clips)
                for r in range(1, reps):
                    for c in base:
                        n = os.path.join(wd, "r%d_%s" % (r, os.path.basename(c)))
                        shutil.copy(c, n); clips.append(n)

        lst = os.path.join(wd, "l.txt")
        with open(lst, "w") as f:
            for c in clips: f.write("file '%s'\n" % os.path.abspath(c).replace("'", "'\\''"))
        joined = os.path.join(wd, "j.mp4")
        try:
            ex([ff(), "-y", "-f", "concat", "-safe", "0", "-i", lst, "-c", "copy", joined])
        except Exception as e:
            say("concat copy lỗi, re-encode:", e)
            ins = []
            for c in clips: ins += ["-i", c]
            flt = "".join(f"[{i}:v]" for i in range(len(clips))) + f"concat=n={len(clips)}:v=1:a=0[v]"
            ex([ff(), "-y"] + ins + ["-filter_complex", flt, "-map", "[v]",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", str(CRF_HQ),
                "-pix_fmt", "yuv420p", joined])

        out = os.path.join(wd, "full.mp4")
        if audio:
            ex([ff(), "-y", "-i", joined, "-i", audio, "-af", "apad", "-c:v", "copy",
                "-c:a", "aac", "-b:a", "192k", "-shortest", "-movflags", "+faststart", out])
        else:
            to_h264(joined, out)
        out = fit_limit(out, wd)
        title = (d.get("title") or "TikTok")[:160]
        send_video(chat, out, wd, f"{title}\n{len(it)} mục · {dur(out):.1f}s 🎞 · %dx%d" % (CW, CH))
    finally:
        shutil.rmtree(wd, ignore_errors=True)


def send_one_video(chat, d):
    u = d.get("hdplay") or d.get("play")
    if not u: raise RuntimeError("Không có link video.")
    wd = tempfile.mkdtemp()
    try:
        s = os.path.join(wd, "s.mp4"); o = os.path.join(wd, "o.mp4")
        retry(lambda: save(u, s))
        if os.path.getsize(s) > MAXV and d.get("play") and d["play"] != u:
            retry(lambda: save(d["play"], s))
        to_h264(s, o)                    # giữ nguyên độ phân giải gốc
        o = fit_limit(o, wd)
        send_video(chat, o, wd, "Video của bạn 🎬")
    finally:
        shutil.rmtree(wd, ignore_errors=True)


def deliver(chat, d, typ, reply_to=None):
    st = send(chat, "Đang xử lý... ⏳", reply_to)
    try:
        k = kind_of(d)
        if typ in ("ph", "all") and k == "photo": send_photos(chat, d)
        if typ in ("vid", "all"):
            if k == "photo": send_merged(chat, d)
            else: send_one_video(chat, d)
        if typ in ("aud", "all") and music_url(d): send_music(chat, d)
        send(chat, "Xong ✅")
    except Exception as e:
        say("deliver:", e)
        try: send(chat, "Lỗi: " + str(e)[:200])
        except Exception: pass
    finally:
        try: api("deleteMessage", chat_id=chat, message_id=st["message_id"])
        except Exception: pass


def kb(k):
    return {"inline_keyboard": [
        [{"text": "🖼 Ảnh", "callback_data": "ph|" + k},
         {"text": "🎬 Video+nhạc", "callback_data": "vid|" + k},
         {"text": "🎵 Nhạc", "callback_data": "aud|" + k}],
        [{"text": "📦 Tải tất cả", "callback_data": "all|" + k}]]}


def handle(u):
    if "callback_query" in u:
        q = u["callback_query"]
        try: api("answerCallbackQuery", callback_query_id=q["id"])
        except Exception: pass
        typ, k = q["data"].split("|", 1)
        d = got(k); chat = q["message"]["chat"]["id"]
        if not d: send(chat, "Phiên hết hạn, gửi lại link.")
        else: deliver(chat, d, typ)
        return

    m = u.get("message") or {}
    txt = (m.get("text") or "").strip()
    chat = (m.get("chat") or {}).get("id")
    if not chat: return

    typ = None
    for c, t in (("/photo", "ph"), ("/video", "vid"), ("/music", "aud"), ("/all", "all")):
        if txt.startswith(c): typ = t
    if txt.startswith("/start") or txt.startswith("/help") or not txt:
        send(chat, "Gửi link TikTok — menu: Ảnh · Video+nhạc · Nhạc · Tất cả.\n"
                   "Lệnh nhanh: /photo /video /music /all (kèm link).")
        return

    mm = re.search(r"https?://\S+", txt)
    if not mm: send(chat, "Gửi link hợp lệ."); return
    if "tiktok.com" not in mm.group(0): send(chat, "Chỉ xử lý link TikTok."); return

    st = send(chat, "Đang lấy dữ liệu... ⏳")
    try:
        d = tikwm(mm.group(0))
        try: api("deleteMessage", chat_id=chat, message_id=st["message_id"])
        except Exception: pass
        if typ: deliver(chat, d, typ); return
        a = (d.get("author") or {}).get("unique_id") or "?"
        send(chat, f"@{a}\n{(d.get('title') or 'TikTok')[:200]}\n\nChọn:", kb=kb(put(d)))
    except Exception as e:
        try: send(chat, "Lỗi: " + str(e)[:200])
        except Exception: pass


def run():
    offset = None
    say("polling start")
    while True:
        try:
            p = {"timeout": 30, "allowed_updates": ["message", "callback_query"]}
            if offset: p["offset"] = offset
            ups = api("getUpdates", **p)
            for u in ups:
                offset = u["update_id"] + 1
                try: handle(u)
                except Exception: traceback.print_exc()
        except Exception as e:
            say("loop:", e)
            time.sleep(3)


if __name__ == "__main__":
    say("[boot] python", sys.version.split()[0])
    if not TOKEN:
        say("[boot] THIẾU BOT_TOKEN"); sys.exit(1)
    say("[boot] token OK · PORT =", os.environ.get("PORT", 8080))
    threading.Thread(target=health, daemon=True).start()
    threading.Thread(target=keepalive, daemon=True).start()
    try: say("[boot] ffmpeg =", ff())
    except Exception: traceback.print_exc()
    try:
        run()
    except Exception:
        say("[boot] CHẾT:"); traceback.print_exc(); sys.exit(1)
