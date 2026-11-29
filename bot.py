import asyncio, io, logging, os, re, secrets, shutil, subprocess, tempfile, threading, time
from http.server import BaseHTTPRequestHandler, HTTPServer
import requests
from telegram import (InlineKeyboardButton, InlineKeyboardMarkup,
                      InputMediaPhoto, InputMediaVideo, Update)
from telegram.ext import (ApplicationBuilder, CallbackQueryHandler, CommandHandler,
                          ContextTypes, MessageHandler, filters)

TOKEN = os.environ["BOT_TOKEN"]
UA = {"User-Agent": "Mozilla/5.0"}
MAXV, MAXP = 50 * 1024 * 1024, 10 * 1024 * 1024
W, H, FPS, STATIC = 720, 1280, 30, 3.0
FILL = os.environ.get("FILL", "1") == "1"
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("bot")
SEM = None

def sem():
    global SEM
    if SEM is None:
        SEM = asyncio.Semaphore(2)
    return SEM

class _Health(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200); self.end_headers(); self.wfile.write(b"ok")
    def log_message(self, *a): pass

def _health():
    HTTPServer(("0.0.0.0", int(os.environ.get("PORT", 8080))), _Health).serve_forever()

FF = None
def ff():
    global FF
    if FF: return FF
    FF = os.environ.get("FFMPEG_BIN") or "ffmpeg"
    try:
        subprocess.run([FF, "-version"], capture_output=True, check=True); return FF
    except Exception:
        import imageio_ffmpeg
        FF = imageio_ffmpeg.get_ffmpeg_exe(); log.info("ffmpeg: %s", FF); return FF

def ex(cmd):
    p = subprocess.run(cmd, capture_output=True)
    if p.returncode != 0:
        raise RuntimeError("ffmpeg: " + p.stderr.decode("utf-8", "ignore")[-300:])

def dur(path):
    p = subprocess.run([ff(), "-i", path], capture_output=True)
    m = re.search(rb"Duration: (\d+):(\d+):(\d+\.\d+)", p.stderr or b"")
    return int(m[1]) * 3600 + int(m[2]) * 60 + float(m[3]) if m else 0.0

def wb(b, path):
    with open(path, "wb") as f: f.write(b)

def fix(u): return "https://www.tikwm.com" + u if u.startswith("/") else u

def resolve(url):
    try:
        r = requests.get(url, headers=UA, timeout=20, allow_redirects=True)
        u = r.url.split("?")[0]
        if "tiktok.com" in u and ("/video/" in u or "/photo/" in u): return u
    except Exception:
        pass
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
        except Exception as e:
            last = str(e)
    raise RuntimeError(last)

def getb(u):
    r = requests.get(fix(u), headers=UA, timeout=120); r.raise_for_status(); return r.content

def save(u, path): wb(getb(u), path)

def retry(fn, n=4, d=2):
    for i in range(n):
        try: return fn()
        except Exception:
            if i == n - 1: raise
            time.sleep(d)

def kind_of(d):
    if d.get("images") or d.get("live_images"): return "photo"
    if d.get("hdplay") or d.get("play"): return "video"
    raise RuntimeError("Link này không trả về nội dung tải được.")

def items(d):
    imgs, live = d.get("images") or [], d.get("live_images") or []
    out = []
    for i, img in enumerate(imgs):
        lv = live[i] if i < len(live) and isinstance(live[i], str) and live[i] else None
        if lv: out.append(("v", lv))
        elif img: out.append(("p", img))
    if not out and live:
        out = [("v", x) for x in live if isinstance(x, str) and x]
    return out

def music_url(d):
    mi = d.get("music_info") or {}
    return mi.get("play") or mi.get("play_url")

CACHE = {}
def put(d):
    k = secrets.token_urlsafe(8)
    CACHE[k] = (time.time(), d)
    for t, (ts, _) in list(CACHE.items()):
        if time.time() - ts > 1800: CACHE.pop(t, None)
    return k

def got(k):
    v = CACHE.get(k)
    if not v or time.time() - v[0] > 1800:
        CACHE.pop(k, None); return None
    return v[1]

VF_CANVAS = (f"scale={W}:{H}:force_original_aspect_ratio=decrease,"
             f"pad={W}:{H}:(ow-iw)/2:(oh-ih)/2:color=black,fps={FPS}")

def norm_clip(src, out, img=False, t=STATIC):
    """Mọi clip đưa về cùng canvas/codec → concat -c copy mới sống."""
    cmd = [ff(), "-y"]
    if img: cmd += ["-loop", "1", "-t", f"{t:.3f}"]
    cmd += ["-i", src, "-vf", VF_CANVAS, "-an",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
            "-pix_fmt", "yuv420p", out]
    ex(cmd)

def to_h264(src, out):
    ex([ff(), "-y", "-i", src, "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2,fps=%d" % FPS,
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", out])

def thumb(path, wd):
    t = os.path.join(wd, "t.jpg")
    for pre in (["-ss", "0.3"], []):
        p = subprocess.run([ff(), "-y"] + pre + ["-i", path, "-vf", "scale=320:-2",
                          "-frames:v", "1", t], capture_output=True)
        if p.returncode == 0 and os.path.exists(t) and os.path.getsize(t) > 0:
            return t
    return None

async def send_video(msg, path, wd, caption=None):
    kw = dict(supports_streaming=True, caption=caption)
    d = int(dur(path))
    if d: kw["duration"] = d
    t = thumb(path, wd)
    try:
        if t:
            with open(t, "rb") as th, open(path, "rb") as f:
                await msg.reply_video(video=f, thumbnail=th, **kw)
            return
        with open(path, "rb") as f:
            await msg.reply_video(video=f, **kw)
    except Exception as e:
        log.warning("gửi video lỗi (%s)", e)
        with open(path, "rb") as f:
            await msg.reply_video(video=f, supports_streaming=True)

async def send_photos(msg, d):
    it = items(d)
    if not it: raise RuntimeError("Bài đăng không có ảnh.")
    for i in range(0, len(it), 10):
        chunk = it[i:i + 10]
        loaded = [(k, retry(lambda u=u: getb(u))) for k, u in chunk]
        for k, b in loaded:
            if len(b) > (MAXV if k == "v" else MAXP):
                await msg.reply_text("Có file vượt giới hạn Telegram."); return
        wd = tempfile.mkdtemp()
        fhs = []
        try:
            media = []
            for j, (k, b) in enumerate(loaded):
                if k == "p":
                    bio = io.BytesIO(b); bio.name = f"p{j}.jpg"
                    media.append(InputMediaPhoto(media=bio))
                else:
                    src = os.path.join(wd, f"s{j}.mp4"); out = os.path.join(wd, f"n{j}.mp4")
                    wb(b, src); to_h264(src, out)
                    fh = open(out, "rb"); fhs.append(fh)
                    media.append(InputMediaVideo(media=fh, supports_streaming=True))
            if len(media) == 1:
                m = media[0]
                if isinstance(m, InputMediaPhoto):
                    await msg.reply_photo(photo=m.media)
                else:
                    await msg.reply_video(video=m.media, supports_streaming=True)
            else:
                try:
                    await msg.reply_media_group(media=media)
                except Exception as e:
                    log.warning("album lỗi (%s), gửi lẻ", e)
                    for m in media:
                        if isinstance(m, InputMediaPhoto):
                            await msg.reply_photo(photo=m.media)
                        else:
                            await msg.reply_video(video=m.media, supports_streaming=True)
        finally:
            for fh in fhs:
                try: fh.close()
                except Exception: pass
            shutil.rmtree(wd, ignore_errors=True)

async def send_music(msg, d):
    u = music_url(d)
    if not u: raise RuntimeError("Bài này không có nhạc tải được.")
    data = retry(lambda: getb(u))
    if len(data) > MAXV: raise RuntimeError("Nhạc > 50MB.")
    mi = d.get("music_info") or {}
    bio = io.BytesIO(data); bio.name = (mi.get("title") or "music")[:60] + ".mp3"
    await msg.reply_audio(audio=bio, title=mi.get("title"), performer=mi.get("author"))

async def send_merged(msg, d):
    it = items(d)
    if not it: raise RuntimeError("Không có nội dung để ghép.")
    wd = tempfile.mkdtemp()
    try:
        audio, total = None, 0.0
        mu = music_url(d)
        if mu:
            p = os.path.join(wd, "a.mp3")
            try:
                save(mu, p); audio = p; total = dur(p)
            except Exception as e:
                log.warning("nhạc lỗi: %s", e)
        per = max(1.2, min(total / len(it), 8.0)) if total else STATIC
        clips = []
        for i, (k, u) in enumerate(it):
            src = os.path.join(wd, f"s{i:02d}." + ("mp4" if k == "v" else "jpg"))
            retry(lambda u=u, s=src: save(u, s))
            o = os.path.join(wd, f"c{i:02d}.mp4")
            norm_clip(src, o, img=(k == "p"), t=per)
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
            log.warning("concat copy lỗi (%s), re-encode", e)
            inputs = []
            for c in clips: inputs += ["-i", c]
            flt = "".join(f"[{i}:v]" for i in range(len(clips))) + \
                  f"concat=n={len(clips)}:v=1:a=0[v]"
            ex([ff(), "-y"] + inputs + ["-filter_complex", flt, "-map", "[v]",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                "-pix_fmt", "yuv420p", joined])
        out = os.path.join(wd, "full.mp4")
        if audio:
            ex([ff(), "-y", "-i", joined, "-i", audio, "-af", "apad", "-c:v", "copy",
                "-c:a", "aac", "-b:a", "160k", "-shortest", "-movflags", "+faststart", out])
        else:
            to_h264(joined, out)
        if os.path.getsize(out) > MAXV:
            small = os.path.join(wd, "sm.mp4")
            ex([ff(), "-y", "-i", out, "-vf", "scale=540:-2", "-c:v", "libx264",
                "-preset", "veryfast", "-crf", "30", "-c:a", "aac", "-b:a", "96k",
                "-movflags", "+faststart", small])
            shutil.move(small, out)
        title = (d.get("title") or "TikTok")[:160]
        await send_video(msg, out, wd, f"{title}\n{len(it)} mục · {dur(out):.1f}s 🎞")
    finally:
        shutil.rmtree(wd, ignore_errors=True)

async def send_one_video(msg, d):
    u = d.get("hdplay") or d.get("play")
    if not u: raise RuntimeError("Không có link video.")
    wd = tempfile.mkdtemp()
    try:
        src = os.path.join(wd, "s.mp4"); out = os.path.join(wd, "o.mp4")
        retry(lambda: save(u, src))
        if os.path.getsize(src) > MAXV and d.get("play") and d["play"] != u:
            retry(lambda: save(d["play"], src))
        to_h264(src, out)
        if os.path.getsize(out) > MAXV: raise RuntimeError("Video > 50MB sau khi xử lý.")
        await send_video(msg, out, wd, "Video của bạn 🎬")
    finally:
        shutil.rmtree(wd, ignore_errors=True)

async def deliver(msg, d, typ):
    st = await msg.reply_text("Đang xử lý... ⏳")
    t0 = time.time()
    did = False
    try:
        k = kind_of(d)
        if typ in ("ph", "all") and k == "photo":
            await send_photos(msg, d); did = True
        if typ in ("vid", "all"):
            if k == "photo": await send_merged(msg, d)
            else: await send_one_video(msg, d)
            did = True
        if typ in ("aud", "all") and music_url(d):
            await send_music(msg, d); did = True
        await st.delete()
        if did:
            await msg.reply_text("Xong trong %.1f giây ⚡" % (time.time() - t0))
        else:
            await msg.reply_text("Bài này không có loại nội dung đó.")
    except Exception as e:
        log.exception("deliver")
        try: await st.edit_text("Lỗi: " + str(e)[:200])
        except Exception: await msg.reply_text("Lỗi: " + str(e)[:200])

def kb(k):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("🖼 Ảnh", callback_data=f"ph|{k}"),
        InlineKeyboardButton("🎬 Video+nhạc", callback_data=f"vid|{k}"),
        InlineKeyboardButton("🎵 Nhạc", callback_data=f"aud|{k}"),
    ], [InlineKeyboardButton("📦 Tải tất cả", callback_data=f"all|{k}")]])

async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Gửi link TikTok — mình hiện menu Ảnh / Video+nhạc / Nhạc / Tất cả.\n"
        "Lệnh nhanh: /photo /video /music /all (kèm link).")

async def queue(update: Update, ctx: ContextTypes.DEFAULT_TYPE, typ=None):
    text = update.message.text or ""
    m = re.search(r"https?://\S+", text)
    if not m:
        await update.message.reply_text("Gửi link hợp lệ."); return
    if "tiktok.com" not in m.group(0):
        await update.message.reply_text("Chỉ xử lý link TikTok."); return
    st = await update.message.reply_text("Đang lấy dữ liệu... ⏳")
    try:
        d = await asyncio.to_thread(tikwm, m.group(0))
        await st.delete()
        if typ:
            await deliver(update.message, d, typ); return
        title = (d.get("title") or "TikTok")[:200]
        author = (d.get("author") or {}).get("unique_id") or "?"
        await update.message.reply_text(f"@{author}\n{title}\n\nChọn thứ muốn tải:",
                                        reply_markup=kb(put(d)))
    except Exception as e:
        try: await st.edit_text("Lỗi: " + str(e)[:200])
        except Exception: await update.message.reply_text("Lỗi: " + str(e)[:200])

async def guard(update, ctx, typ=None):
    async with sem():
        await queue(update, ctx, typ)

async def on_text(u, c): await guard(u, c)
async def cmd_photo(u, c): await guard(u, c, "ph")
async def cmd_video(u, c): await guard(u, c, "vid")
async def cmd_music(u, c): await guard(u, c, "aud")
async def cmd_all(u, c): await guard(u, c, "all")

async def on_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    typ, k = q.data.split("|", 1)
    d = got(k)
    if not d:
        await q.message.reply_text("Phiên hết hạn, gửi lại link."); return
    async with sem():
        await deliver(q.message, d, typ)

if __name__ == "__main__":
    threading.Thread(target=_health, daemon=True).start()
    app = ApplicationBuilder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("photo", cmd_photo))
    app.add_handler(CommandHandler("video", cmd_video))
    app.add_handler(CommandHandler("music", cmd_music))
    app.add_handler(CommandHandler("all", cmd_all))
    app.add_handler(CallbackQueryHandler(on_cb))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    log.info("chạy")
    app.run_polling()
