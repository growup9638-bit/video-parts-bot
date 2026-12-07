#!/usr/bin/env python3
"""
Video Parts Bot
===============
Ek lamba video -> N parts (max 6) -> har part par editing + subtitle + BGM -> YouTube aur Facebook (Buffer).
Part bante jaate hain aur ek-ek karke upload hote jaate hain.

Koi AI API key nahi chahiye:
  * Subtitle  : faster-whisper (GitHub Actions ke andar hi chalta hai, free)
  * Editing   : ffmpeg (blur background, fade, progress bar, part badge, audio clean + BGM ducking)
Zaroori secrets sirf upload ke liye: YT_CLIENT_SECRETS_JSON, YT_TOKEN_JSON, BUFFER_ACCESS_TOKEN
"""
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
log = logging.getLogger("parts")

ROOT = Path(__file__).resolve().parent
VIDEO_EXTS = (".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v")


def env(name, default=""):
    return os.environ.get(name, "").strip() or default


def env_int(name, default):
    try:
        return int(float(env(name, str(default)) or default))
    except ValueError:
        return default


def env_float(name, default):
    try:
        return float(env(name, str(default)) or default)
    except ValueError:
        return default


INPUT_DIR = ROOT / env("INPUT_DIR", "input")
OUT_DIR = ROOT / env("OUT_DIR", "output")
WORK_DIR = ROOT / env("WORK_DIR", "work")
BGM_FILE = ROOT / env("BGM_FILE", "bgm.mp3")
MAX_PARTS = env_int("MAX_PARTS", 6)
MIN_PART_SECONDS = 8

TELEGRAM_BOT_TOKEN = env("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = env("TELEGRAM_CHAT_ID")
BUFFER_ACCESS_TOKEN = env("BUFFER_ACCESS_TOKEN")


# --------------------------------------------------------------------------- helpers
def notify_telegram(message):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
            json={"chat_id": TELEGRAM_CHAT_ID, "text": message[:4000], "parse_mode": "HTML",
                  "disable_web_page_preview": True},
            timeout=20,
        )
    except Exception as e:  # noqa: BLE001
        log.warning("telegram: %s", e)


def run(cmd, cwd=None, check=True, quiet=False):
    if not quiet:
        log.info("$ %s", " ".join(str(c) for c in cmd)[:300])
    res = subprocess.run([str(c) for c in cmd], cwd=cwd, capture_output=True, text=True)
    if check and res.returncode != 0:
        raise RuntimeError(f"{cmd[0]} fail ({res.returncode}): {(res.stderr or '')[-1800:]}")
    return res


def probe(path):
    res = run(["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", path], quiet=True)
    data = json.loads(res.stdout)
    vs = next((s for s in data["streams"] if s.get("codec_type") == "video"), None)
    if not vs:
        raise RuntimeError("Is file me video stream nahi mili")
    has_audio = any(s.get("codec_type") == "audio" for s in data["streams"])
    w, h = int(vs["width"]), int(vs["height"])
    rot = 0
    try:
        rot = int(float(vs.get("tags", {}).get("rotate", 0)))
    except (TypeError, ValueError):
        pass
    for sd in vs.get("side_data_list", []) or []:
        if "rotation" in sd:
            rot = int(abs(float(sd["rotation"])))
    if rot in (90, 270):
        w, h = h, w
    num, _, den = (vs.get("avg_frame_rate") or "30/1").partition("/")
    try:
        fps = float(num) / float(den or 1)
    except (ValueError, ZeroDivisionError):
        fps = 30.0
    if not 5 <= fps <= 120:
        fps = 30.0
    dur = float(data["format"].get("duration") or vs.get("duration") or 0)
    return {"duration": dur, "width": w, "height": h, "fps": fps, "has_audio": has_audio}


def audio_duration(path):
    res = run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", path], quiet=True)
    try:
        return float(res.stdout.strip())
    except ValueError:
        return 0.0


def ass_time(t):
    t = max(0.0, t)
    cs = int(round(t * 100))
    h, cs = divmod(cs, 360000)
    m, cs = divmod(cs, 6000)
    s, cs = divmod(cs, 100)
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def fmt_hms(t):
    t = int(t)
    return f"{t // 3600:d}:{(t % 3600) // 60:02d}:{t % 60:02d}" if t >= 3600 else f"{t // 60:d}:{t % 60:02d}"


# --------------------------------------------------------------------------- 1. input video
def find_video():
    INPUT_DIR.mkdir(exist_ok=True)
    name = env("VIDEO_FILE")
    if name:
        for cand in (Path(name), INPUT_DIR / name, ROOT / name):
            if cand.is_file():
                return cand
        raise SystemExit(f"❌ Video file nahi mili: {name} (input/ folder me daalo)")

    url = env("VIDEO_URL")
    if url:
        return download_video(url)

    files = [p for p in INPUT_DIR.iterdir() if p.is_file() and p.suffix.lower() in VIDEO_EXTS]
    if not files:
        raise SystemExit("❌ input/ folder me koi video nahi hai. Video upload karo ya video_url do.")
    return max(files, key=lambda p: p.stat().st_mtime)


def download_video(url):
    WORK_DIR.mkdir(exist_ok=True)
    log.info("⬇️ Video download: %s", url)
    if re.search(r"\.(mp4|mov|mkv|webm|m4v)(\?|$)", url, re.I):
        dest = WORK_DIR / "downloaded.mp4"
        with requests.get(url, stream=True, timeout=60) as r:
            r.raise_for_status()
            with open(dest, "wb") as f:
                for chunk in r.iter_content(1 << 20):
                    f.write(chunk)
        return dest
    out_tpl = str(WORK_DIR / "downloaded.%(ext)s")
    run(["yt-dlp", "-f", "bv*[height<=1080]+ba/b", "--merge-output-format", "mp4", "-o", out_tpl, url])
    got = sorted(WORK_DIR.glob("downloaded.*"))
    if not got:
        raise SystemExit("❌ Download fail")
    return got[0]


# --------------------------------------------------------------------------- 2. transcript (faster-whisper, free)
def transcribe(video, duration):
    cache = WORK_DIR / "transcript.json"
    mock = env("MOCK_TRANSCRIPT")
    if mock and Path(mock).is_file():
        return json.loads(Path(mock).read_text(encoding="utf-8"))
    if env("SUBTITLES", "1") == "0":
        return []
    if cache.is_file():
        return json.loads(cache.read_text(encoding="utf-8"))

    model_name = env("WHISPER_MODEL", "auto")
    if model_name in ("", "auto"):
        model_name = "base" if duration > 2700 else "small"
    lang = env("LANGUAGE", "hi")
    lang = None if lang in ("", "auto") else lang

    try:
        from faster_whisper import WhisperModel

        wav = WORK_DIR / "audio16k.wav"
        run(["ffmpeg", "-y", "-i", video, "-vn", "-ac", "1", "-ar", "16000", wav])
        log.info("🗣️ Whisper '%s' se subtitle bana raha hoon (language=%s)...", model_name, lang or "auto")
        model = WhisperModel(model_name, device="cpu", compute_type="int8", cpu_threads=os.cpu_count() or 2)
        prompt = "यह एक हिंदी वीडियो है।" if lang == "hi" else None
        segments, info = model.transcribe(
            str(wav), language=lang, word_timestamps=True, vad_filter=True,
            vad_parameters={"min_silence_duration_ms": 300}, beam_size=3,
            condition_on_previous_text=False, initial_prompt=prompt,
        )
        words, last_log = [], 0.0
        for seg in segments:
            for w in (seg.words or []):
                txt = (w.word or "").strip()
                if txt:
                    words.append({"start": float(w.start), "end": float(w.end), "word": txt})
            if seg.end - last_log > 60:
                last_log = seg.end
                log.info("   ... %s / %s", fmt_hms(seg.end), fmt_hms(duration))
        cache.write_text(json.dumps(words, ensure_ascii=False), encoding="utf-8")
        log.info("✅ Subtitle ke liye %d words mile", len(words))
        return words
    except Exception as e:  # noqa: BLE001
        log.error("⚠️ Subtitle nahi ban paye: %s", e)
        notify_telegram(f"⚠️ Subtitle nahi ban paye, parts bina subtitle ke banenge\n<code>{str(e)[:300]}</code>")
        return []


# --------------------------------------------------------------------------- 3. cut points (sentence / pause par)
def silence_candidates(video):
    res = run(["ffmpeg", "-i", video, "-vn", "-af", "silencedetect=noise=-35dB:d=0.4", "-f", "null", "-"],
              check=False, quiet=True)
    starts = [float(x) for x in re.findall(r"silence_start: ([\d.]+)", res.stderr)]
    ends = [float(x) for x in re.findall(r"silence_end: ([\d.]+)", res.stderr)]
    return [((a + b) / 2, 1) for a, b in zip(starts, ends)]


def word_candidates(words):
    cands = []
    for a, b in zip(words, words[1:]):
        gap = b["start"] - a["end"]
        ends_sentence = a["word"].rstrip().endswith((".", "?", "!", "।", "॥"))
        if ends_sentence and gap >= 0.12:
            cands.append(((a["end"] + b["start"]) / 2, 2))
        elif gap >= 0.35:
            cands.append(((a["end"] + b["start"]) / 2, 1))
    return cands


def plan_cuts(video, duration, n, words):
    n = max(1, min(n, MAX_PARTS, int(duration // MIN_PART_SECONDS) or 1))
    if n == 1:
        return [(0.0, duration)]
    cands = word_candidates(words) or silence_candidates(video)
    part_len = duration / n
    window = part_len * 0.18
    cuts = []
    for i in range(1, n):
        target = part_len * i
        best, best_cost = target, None
        for t, q in cands:
            if abs(t - target) > window:
                continue
            cost = abs(t - target) - (part_len * 0.04 if q == 2 else 0)
            if best_cost is None or cost < best_cost:
                best, best_cost = t, cost
        cuts.append(best)
    bounds = [0.0] + cuts + [duration]
    for i in range(1, len(bounds)):  # safety: minimum length
        if bounds[i] - bounds[i - 1] < MIN_PART_SECONDS:
            bounds[i] = min(duration, bounds[i - 1] + part_len)
    bounds[-1] = duration
    return [(bounds[i], bounds[i + 1]) for i in range(n)]


# --------------------------------------------------------------------------- 4. subtitle (ASS, word highlight)
SENT_END = (".", "?", "!", "।", "॥", ",", ";")


def clean_word(w):
    return re.sub(r"[{}\\]", "", w).strip().rstrip(",.;:।॥")


def make_chunks(words, max_words):
    chunks, cur = [], []
    for i, w in enumerate(words):
        cur.append(w)
        nxt = words[i + 1] if i + 1 < len(words) else None
        brk = (
            len(cur) >= max_words
            or w["word"].endswith(SENT_END)
            or nxt is None
            or nxt["start"] - w["end"] > 0.5
        )
        if brk:
            chunks.append(cur)
            cur = []
    return chunks


def build_ass(words, start, end, W, H, badge, path, vertical):
    font = env("SUB_FONT", "Noto Sans Devanagari")
    max_words = env_int("SUB_WORDS", 4)
    dur = end - start
    if vertical:
        fsize, marginv, outline, badge_size, badge_margin = 80, 470, 7, 46, 150
    else:
        fsize, marginv, outline, badge_size, badge_margin = 60, 64, 5, 32, 40
    white, gold = "&H00FFFFFF", "&H0000D7FF"
    bar_h = 16 if vertical else 12

    lines = [
        "[Script Info]", "ScriptType: v4.00+", f"PlayResX: {W}", f"PlayResY: {H}", "WrapStyle: 0", "ScaledBorderAndShadow: yes", "",
        "[V4+ Styles]",
        "Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,Bold,Italic,Underline,"
        "StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding",
        f"Style: Sub,{font},{fsize},{white},{white},&H00000000,&H96000000,-1,0,0,0,100,100,0,0,1,{outline},2,2,70,70,{marginv},1",
        f"Style: Badge,{font},{badge_size},&H00000000,&H00000000,{gold},&H00000000,-1,0,0,0,100,100,2,0,3,14,0,8,0,0,{badge_margin},1",
        "Style: Bar,Arial,20,&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,0,0,7,0,0,0,1",
        "", "[Events]", "Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text",
    ]

    # part badge + progress bar (poore part tak)
    lines.append(f"Dialogue: 1,{ass_time(0)},{ass_time(dur)},Badge,,0,0,0,,{badge}")
    ms = int(dur * 1000)
    lines.append(
        f"Dialogue: 2,{ass_time(0)},{ass_time(dur)},Bar,,0,0,0,,"
        f"{{\\pos(0,{H - bar_h})\\p1\\bord0\\shad0\\1c{gold}\\fscx0\\t(0,{ms},\\fscx100)}}"
        f"m 0 0 l {W} 0 l {W} {bar_h} l 0 {bar_h}{{\\p0}}"
    )

    # subtitle
    inside = [
        {"start": max(0.0, w["start"] - start), "end": min(dur, w["end"] - start), "word": clean_word(w["word"]), "raw": w["word"]}
        for w in words
        if w["start"] >= start - 0.02 and w["end"] <= end + 0.35 and clean_word(w["word"])
    ]
    chunks = make_chunks(inside, max_words)
    for ci, chunk in enumerate(chunks):
        next_start = chunks[ci + 1][0]["start"] if ci + 1 < len(chunks) else dur
        for j, w in enumerate(chunk):
            t0 = w["start"]
            if j + 1 < len(chunk):
                t1 = chunk[j + 1]["start"]
            else:  # chunk ka aakhri word: thoda ruke, par agle chunk se overlap na ho
                t1 = min(dur, w["end"] + 0.25, next_start)
            if t1 - t0 < 0.08:
                t1 = min(dur, t0 + 0.08)
            if t1 <= t0:
                continue
            parts = []
            for k, x in enumerate(chunk):
                parts.append(f"{{\\c{gold}}}{x['word']}{{\\c{white}}}" if k == j else x["word"])
            text = " ".join(parts)
            if j == 0:
                text = "{\\fscx108\\fscy108\\t(0,90,\\fscx100\\fscy100)}" + text
            lines.append(f"Dialogue: 0,{ass_time(t0)},{ass_time(t1)},Sub,,0,0,0,,{text}")

    Path(path).write_text("\n".join(lines) + "\n", encoding="utf-8")


# --------------------------------------------------------------------------- 5. editing (ffmpeg)
def render_part(src, info, start, end, idx, n, fmt, words, bgm, out_path):
    vertical = fmt == "vertical"
    W, H = (1080, 1920) if vertical else (1920, 1080)
    dur = end - start
    fps = 30 if info["fps"] > 30.5 else round(info["fps"]) or 30
    ass_name = f"p{idx}_{fmt}.ass"
    build_ass(words, start, end, W, H, f"PART {idx}/{n}", WORK_DIR / ass_name, vertical)

    same_aspect = abs(info["width"] / info["height"] - W / H) < 0.02
    if same_aspect:
        vgraph = f"[0:v]fps={fps},setsar=1,scale={W}:{H},eq=contrast=1.05:saturation=1.12,unsharp=5:5:0.6:5:5:0.0[base]"
    else:
        vgraph = (
            f"[0:v]fps={fps},setsar=1,split=2[a][b];"
            f"[a]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},boxblur=40:6,eq=brightness=-0.10:saturation=1.1[bg];"
            f"[b]scale={W}:{H}:force_original_aspect_ratio=decrease,eq=contrast=1.05:saturation=1.12,unsharp=5:5:0.6:5:5:0.0[fg];"
            f"[bg][fg]overlay=(W-w)/2:(H-h)/2[base]"
        )
    fontsdir = env("FONTS_DIR")
    ass_filter = f"ass=filename={ass_name}" + (f":fontsdir={fontsdir}" if fontsdir else "")
    vgraph += (
        f";[base]format=yuv420p,{ass_filter},"
        f"fade=t=in:st=0:d=0.35,fade=t=out:st={max(0.0, dur - 0.45):.2f}:d=0.45[v]"
    )

    vol = env_float("BGM_VOLUME", 0.14)
    fade_out = f"afade=t=out:st={max(0.0, dur - 0.45):.2f}:d=0.45"
    cmd = ["ffmpeg", "-y", "-hide_banner", "-ss", f"{start:.3f}", "-t", f"{dur:.3f}", "-i", str(src)]

    use_bgm = bgm is not None
    if use_bgm:
        bgm_len = audio_duration(bgm) or 60
        offset = (idx - 1) * 37 % max(1, int(bgm_len))
        cmd += ["-stream_loop", "-1", "-ss", str(offset), "-i", str(bgm)]

    def audio_graph(normalize_opt):
        if info["has_audio"]:
            voice = "aresample=48000,highpass=f=70"
            if env("AUDIO_DENOISE", "0") == "1":
                voice += ",afftdn=nf=-28"
            voice += ",acompressor=threshold=-18dB:ratio=3:attack=10:release=200,loudnorm=I=-16:TP=-1.5:LRA=11"
            voice += f",apad=whole_dur={dur:.3f}"  # loudnorm ke baad audio chhota na pade
            if use_bgm:
                return (
                    f"[0:a]{voice},asplit=2[vo][sc];"
                    f"[1:a]aresample=48000,volume={vol},afade=t=in:st=0:d=1.0[bgm];"
                    f"[bgm][sc]sidechaincompress=threshold=0.02:ratio=10:attack=15:release=350:makeup=1[duck];"
                    f"[vo][duck]amix=inputs=2:duration=first:dropout_transition=0{normalize_opt}[mix];"
                    f"[mix]{fade_out}[a]"
                )
            return f"[0:a]{voice},{fade_out}[a]"
        if use_bgm:
            return f"[1:a]aresample=48000,volume={min(1.0, vol * 3)},afade=t=in:st=0:d=1.0,{fade_out}[a]"
        return None

    def encode(normalize_opt):
        ag = audio_graph(normalize_opt)
        graph = vgraph + (";" + ag if ag else "")
        full = cmd + ["-filter_complex", graph, "-map", "[v]"]
        full += ["-map", "[a]", "-c:a", "aac", "-b:a", "192k", "-ar", "48000"] if ag else ["-an"]
        full += ["-t", f"{dur:.3f}", "-c:v", "libx264", "-preset", env("X264_PRESET", "veryfast"), "-crf", "20",
                 "-profile:v", "high", "-pix_fmt", "yuv420p", "-r", str(fps), "-movflags", "+faststart", str(out_path)]
        run(full, cwd=WORK_DIR)

    try:
        encode(":normalize=0")
    except RuntimeError as e:
        if "normalize" in str(e).lower():  # purana ffmpeg
            encode("")
        else:
            raise
    return out_path


# --------------------------------------------------------------------------- 6. upload: GitHub Release (public link)
class Release:
    def __init__(self):
        self.token = env("GITHUB_TOKEN")
        self.repo = env("GITHUB_REPOSITORY")
        self.upload_url = None
        self.html_url = None
        if self.token and self.repo:
            self._create()

    def _headers(self):
        return {"Authorization": f"Bearer {self.token}", "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28"}

    def _create(self):
        tag = f"parts-{int(time.time())}"
        try:
            r = requests.post(
                f"https://api.github.com/repos/{self.repo}/releases",
                json={"tag_name": tag, "name": f"Video parts {tag}", "body": "Auto generated parts",
                      "draft": False, "prerelease": True},
                headers=self._headers(), timeout=60,
            )
            if r.status_code in (200, 201):
                self.upload_url = r.json()["upload_url"].split("{")[0]
                self.html_url = r.json().get("html_url")
                log.info("📦 Release: %s", self.html_url)
            else:
                log.warning("⚠️ Release nahi bana: %s %s", r.status_code, r.text[:200])
        except Exception as e:  # noqa: BLE001
            log.warning("⚠️ Release error: %s", e)

    def add(self, path):
        if not self.upload_url:
            return None
        try:
            with open(path, "rb") as f:
                up = requests.post(f"{self.upload_url}?name={Path(path).name}",
                                   headers={**self._headers(), "Content-Type": "video/mp4"}, data=f, timeout=900)
            if up.status_code in (200, 201):
                return up.json().get("browser_download_url")
            log.warning("⚠️ Release asset: %s %s", up.status_code, up.text[:200])
        except Exception as e:  # noqa: BLE001
            log.warning("⚠️ Release asset error: %s", e)
        return None


def fallback_public_link(path):
    name = Path(path).name
    try:
        with open(path, "rb") as f:
            res = requests.post("https://litterbox.catbox.moe/resources/internals/api.php",
                                data={"reqtype": "fileupload", "time": "72h"},
                                files={"fileToUpload": (name, f, "video/mp4")}, timeout=600)
        text = (res.text or "").strip()
        if res.status_code == 200 and text.startswith("http"):
            return text
    except Exception as e:  # noqa: BLE001
        log.warning("⚠️ Litterbox: %s", e)
    return None


# --------------------------------------------------------------------------- 7. YouTube
YT_SCOPE = "https://www.googleapis.com/auth/youtube.upload"


def build_youtube_client():
    secrets_raw, token_raw = env("YT_CLIENT_SECRETS_JSON"), env("YT_TOKEN_JSON")
    if not secrets_raw or not token_raw:
        return None
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build

    client_cfg = json.loads(secrets_raw)
    client_cfg = client_cfg.get("installed") or client_cfg.get("web") or client_cfg
    token_info = json.loads(token_raw)
    if not token_info.get("refresh_token"):
        raise ValueError("YT_TOKEN_JSON me refresh_token nahi hai")
    creds = Credentials(
        token=token_info.get("token") or token_info.get("access_token"),
        refresh_token=token_info["refresh_token"],
        token_uri=token_info.get("token_uri") or client_cfg.get("token_uri") or "https://oauth2.googleapis.com/token",
        client_id=token_info.get("client_id") or client_cfg.get("client_id"),
        client_secret=token_info.get("client_secret") or client_cfg.get("client_secret"),
        scopes=token_info.get("scopes") or [YT_SCOPE],
    )
    creds.refresh(Request())
    return build("youtube", "v3", credentials=creds, cache_discovery=False)


def part_title(base, idx, n, limit=100):
    suffix = f" – Part {idx}/{n}"
    base = re.sub(r"[<>]", "", base).strip()
    if len(base) + len(suffix) > limit:
        base = base[: limit - len(suffix)].rstrip()
    return base + suffix


def upload_youtube(youtube, path, base_title, idx, n, dur, vertical):
    from googleapiclient.errors import HttpError
    from googleapiclient.http import MediaFileUpload

    title = part_title(base_title, idx, n)
    desc = f"{base_title}\n\nPart {idx}/{n}\n\n{env('DESCRIPTION_EXTRA')}".strip()
    if vertical and dur <= 180:
        desc += "\n\n#Shorts"
    tags = [t.strip() for t in env("YT_TAGS").split(",") if t.strip()]
    status = {"privacyStatus": env("YT_PRIVACY", "public") or "public", "selfDeclaredMadeForKids": False}
    gap = env_float("YT_GAP_HOURS", 0)
    if gap > 0 and idx > 1:  # part 1 turant, baaki gap ke hisaab se schedule
        when = datetime.now(timezone.utc) + timedelta(hours=gap * (idx - 1))
        status = {"privacyStatus": "private", "publishAt": when.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                  "selfDeclaredMadeForKids": False}
    body = {"snippet": {"title": title, "description": desc[:4900], "tags": tags[:15],
                        "categoryId": env("YT_CATEGORY", "22")}, "status": status}
    media = MediaFileUpload(str(path), mimetype="video/mp4", chunksize=8 * 1024 * 1024, resumable=True)
    request = youtube.videos().insert(part="snippet,status", body=body, media_body=media)
    response, retries = None, 0
    while response is None:
        try:
            _, response = request.next_chunk()
        except HttpError as e:
            if e.resp.status in (500, 502, 503, 504) and retries < 5:
                retries += 1
                time.sleep(2 ** retries)
                continue
            raise
    vid = response.get("id")
    if not vid:
        raise RuntimeError(f"YouTube ne video id nahi di: {response}")
    return f"https://www.youtube.com/shorts/{vid}" if vertical and dur <= 180 else f"https://www.youtube.com/watch?v={vid}"


# --------------------------------------------------------------------------- 8. Facebook (Buffer)
BUFFER_URL = "https://api.buffer.com"


def get_buffer_fb_channels():
    headers = {"Authorization": f"Bearer {BUFFER_ACCESS_TOKEN}", "Content-Type": "application/json"}
    res = requests.post(BUFFER_URL, json={"query": "query { account { organizations { id name } } }"}, headers=headers, timeout=20)
    orgs = res.json().get("data", {}).get("account", {}).get("organizations", [])
    if not orgs:
        raise RuntimeError(f"Buffer organization nahi mili: {res.text[:200]}")
    q = "query GetChannels($input: ChannelsInput!) { channels(input: $input) { id service name } }"
    res2 = requests.post(BUFFER_URL, json={"query": q, "variables": {"input": {"organizationId": orgs[0]["id"]}}},
                         headers=headers, timeout=20)
    channels = res2.json().get("data", {}).get("channels", []) or []
    wanted = [c.strip() for c in env("BUFFER_FB_CHANNEL_ID").split(",") if c.strip()]
    out = []
    for ch in channels:
        if (ch.get("service") or "").lower() != "facebook":
            continue
        if wanted and ch["id"] not in wanted:
            continue
        out.append(ch)
    return out


def send_to_buffer_fb(channels, video_url, caption, vertical):
    headers = {"Authorization": f"Bearer {BUFFER_ACCESS_TOKEN}", "Content-Type": "application/json"}
    mutation = """
    mutation CreatePost($input: CreatePostInput!) {
      createPost(input: $input) {
        ... on PostActionSuccess { post { id } }
        ... on MutationError { message }
      }
    }
    """
    ok = 0
    for ch in channels:
        inp = {"channelId": ch["id"], "text": caption, "mode": "addToQueue", "schedulingType": "automatic",
               "assets": [{"video": {"url": video_url}}]}
        if vertical:
            inp["metadata"] = {"facebook": {"type": "reel"}}
        for attempt in range(2):
            res = requests.post(BUFFER_URL, json={"query": mutation, "variables": {"input": inp}}, headers=headers, timeout=30).json()
            if "errors" in res and "SchedulingType" in str(res):
                inp["schedulingType"] = "notification"
                continue
            result = (res.get("data") or {}).get("createPost") or {}
            if result.get("post", {}).get("id"):
                ok += 1
                log.info("🎉 Buffer → %s", ch.get("name"))
                break
            if result.get("message") and inp.get("metadata"):
                log.warning("⚠️ %s metadata fail, plain post: %s", ch.get("name"), result["message"])
                inp.pop("metadata", None)
                continue
            log.error("❌ Buffer %s: %s", ch.get("name"), result.get("message") or res)
            break
    return ok


# --------------------------------------------------------------------------- 9. main
def pick_format(choice, dur, vertical_limit):
    if choice in ("vertical", "horizontal"):
        return choice
    return "vertical" if dur <= vertical_limit else "horizontal"


def main():
    for d in (OUT_DIR, WORK_DIR):
        d.mkdir(exist_ok=True)

    src = find_video()
    info = probe(str(src))
    parts_wanted = env_int("PARTS", 6)
    base_title = env("TITLE") or re.sub(r"[_\-]+", " ", src.stem).strip() or "Video"
    log.info("🎬 %s | %s | %dx%d", src.name, fmt_hms(info["duration"]), info["width"], info["height"])
    notify_telegram(f"🚀 Video Parts Bot shuru\n🎬 {base_title}\n⏱ {fmt_hms(info['duration'])} → {parts_wanted} parts")

    words = transcribe(str(src), info["duration"])
    cuts = plan_cuts(str(src), info["duration"], parts_wanted, words)
    n = len(cuts)
    for i, (s, e) in enumerate(cuts, 1):
        log.info("  Part %d/%d: %s → %s (%ds)", i, n, fmt_hms(s), fmt_hms(e), e - s)

    bgm = BGM_FILE if BGM_FILE.is_file() else None
    if not bgm:
        log.warning("⚠️ %s nahi mili, BGM ke bina banega", BGM_FILE.name)

    formats_env = env("FORMATS", "both")
    release = Release() if env("UPLOAD_RELEASE", "1") == "1" else None
    youtube = None
    if env("UPLOAD_YT", "1") == "1":
        try:
            youtube = build_youtube_client()
            if youtube is None:
                log.info("ℹ️ YT secrets nahi mile, YouTube upload skip")
        except Exception as e:  # noqa: BLE001
            log.error("❌ YouTube login fail: %s", e)
            notify_telegram(f"❌ YouTube login fail\n<code>{str(e)[:300]}</code>")
    fb_channels = []
    if env("UPLOAD_FB", "1") == "1" and BUFFER_ACCESS_TOKEN:
        try:
            fb_channels = get_buffer_fb_channels()
            log.info("📘 Facebook channels: %s", [c.get("name") for c in fb_channels] or "koi nahi mila")
        except Exception as e:  # noqa: BLE001
            log.error("❌ Buffer fail: %s", e)
            notify_telegram(f"❌ Buffer fail\n<code>{str(e)[:300]}</code>")

    report, rendered = [], 0
    for i, (s, e) in enumerate(cuts, 1):
        dur = e - s
        yt_fmt = pick_format(env("YT_FORMAT", "auto"), dur, 180)
        fb_fmt = pick_format(env("FB_FORMAT", "auto"), dur, 90)
        fmts = ["vertical", "horizontal"] if formats_env == "both" else sorted({yt_fmt, fb_fmt})
        row = {"part": i, "start": s, "end": e, "yt": None, "fb": None, "files": {}}
        log.info("=== Part %d/%d ===", i, n)
        try:
            for fmt in fmts:
                out = OUT_DIR / f"part-{i:02d}-of-{n:02d}-{fmt}.mp4"
                render_part(src, info, s, e, i, n, fmt, words, bgm, out)
                row["files"][fmt] = out
            rendered += 1
        except Exception as ex:  # noqa: BLE001
            log.error("❌ Part %d render fail: %s", i, ex)
            notify_telegram(f"❌ Part {i}/{n} render fail\n<code>{str(ex)[:400]}</code>")
            row["error"] = str(ex)[:200]
            report.append(row)
            continue

        public = {}
        if release and release.upload_url:
            for fmt, path in row["files"].items():
                public[fmt] = release.add(path)

        if youtube is not None and yt_fmt in row["files"]:
            try:
                row["yt"] = upload_youtube(youtube, row["files"][yt_fmt], base_title, i, n, dur, yt_fmt == "vertical")
                log.info("✅ YouTube: %s", row["yt"])
                notify_telegram(f"📺 YouTube Part {i}/{n}\n🔗 {row['yt']}")
            except Exception as ex:  # noqa: BLE001
                log.error("❌ YouTube Part %d: %s", i, ex)
                hint = "\nToken expire ho gaya ho to YT_TOKEN_JSON dobara banao." if "invalid_grant" in str(ex) else ""
                notify_telegram(f"❌ YouTube Part {i}/{n} fail\n<code>{str(ex)[:300]}</code>{hint}")

        if fb_channels and fb_fmt in row["files"]:
            link = public.get(fb_fmt) or fallback_public_link(row["files"][fb_fmt])
            if link:
                try:
                    caption = f"{part_title(base_title, i, n, 200)}\n\n{env('DESCRIPTION_EXTRA')}".strip()
                    if send_to_buffer_fb(fb_channels, link, caption, fb_fmt == "vertical"):
                        row["fb"] = link
                        notify_telegram(f"📘 Facebook (Buffer) Part {i}/{n} queue me gaya")
                except Exception as ex:  # noqa: BLE001
                    log.error("❌ Buffer Part %d: %s", i, ex)
                    notify_telegram(f"❌ Buffer Part {i}/{n} fail\n<code>{str(ex)[:300]}</code>")
            else:
                notify_telegram(f"❌ Part {i}/{n}: Facebook ke liye public link nahi bana")

        for f in WORK_DIR.glob(f"p{i}_*.ass"):
            f.unlink(missing_ok=True)
        report.append(row)

    # summary
    lines = [f"## 🎬 {base_title}", "", "| Part | Time | YouTube | Facebook |", "|---|---|---|---|"]
    for r in report:
        yt = r["yt"] or ("❌" if "error" in r else "—")
        fb = "✅ Buffer queue" if r["fb"] else ("❌" if "error" in r else "—")
        lines.append(f"| {r['part']}/{n} | {fmt_hms(r['start'])}–{fmt_hms(r['end'])} | {yt} | {fb} |")
    if release and release.html_url:
        lines += ["", f"📦 Saare part files: {release.html_url}"]
    if not words and env("SUBTITLES", "1") != "0":
        lines += ["", "⚠️ Subtitle nahi ban paye (logs dekho)."]
    summary = "\n".join(lines)
    print(summary)
    if env("GITHUB_STEP_SUMMARY"):
        with open(env("GITHUB_STEP_SUMMARY"), "a", encoding="utf-8") as f:
            f.write(summary + "\n")
    notify_telegram(f"✅ Khatam: {rendered}/{n} parts bane\n🎬 {base_title}")
    shutil.rmtree(WORK_DIR, ignore_errors=True)
    if rendered == 0:
        sys.exit(1)


if __name__ == "__main__":
    main()
