#!/usr/bin/env python3
# ==============================================================================
# محرك بحث وبث يوتيوب الفائق (YouTube Search & FFmpeg True-Resolution Streamer)
# تم التطوير بواسطة: أحمد فادي
# ==============================================================================

import shutil
import socket
import subprocess
import time
import urllib.error
import urllib.request
from flask import Flask, Response, jsonify, render_template_string, request, stream_with_context
import yt_dlp

# ------------------------------------------------------------------------------
# إعدادات التطبيق والذاكرة المؤقتة
# ------------------------------------------------------------------------------
app = Flask(__name__)
VIDEO_FORMATS_CACHE = {}
THUMBNAIL_CACHE = {}
CACHE_TTL = 1800  # صلاحية الكاش 30 دقيقة

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
)


def get_local_ip() -> str:
    """اكتشاف عنوان IP الخاص بالجهاز على الشبكة المحلية تلقائياً."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"


def has_ffmpeg() -> bool:
    """التحقق من وجود أداة ffmpeg على النظام لدمج الجودات العالية."""
    return shutil.which("ffmpeg") is not None


def format_duration(seconds) -> str:
    """تحويل المدة بالثواني إلى صيغة مقروءة (HH:MM:SS أو MM:SS)."""
    if not seconds:
        return ""
    total_seconds = int(seconds)
    hours, remainder = divmod(total_seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours > 0:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def search_youtube(query: str, search_type: str = "videos", max_results: int = 20) -> list:
    """البحث في يوتيوب عبر السيرفر باستخدام yt-dlp."""
    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": True,
        "skip_download": True,
    }

    actual_query = f"{query} #shorts" if search_type == "shorts" else query
    search_url = f"ytsearch{max_results}:{actual_query}"
    results = []

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(search_url, download=False)
        for entry in info.get("entries", []):
            if not entry or not entry.get("id"):
                continue

            duration_sec = int(entry.get("duration") or 0)
            if search_type == "shorts" and duration_sec > 65:
                continue

            results.append({
                "id": entry["id"],
                "title": entry.get("title", "بدون عنوان"),
                "channel": entry.get("uploader") or entry.get("channel") or "قناة غير معروفة",
                "views": entry.get("view_count"),
                "duration": format_duration(duration_sec),
                "duration_sec": duration_sec,
                "is_short": search_type == "shorts" or (0 < duration_sec <= 60),
            })

    return results


def _extract_info_resilient(video_url: str) -> dict:
    """
    استخراج بيانات وصيغ الفيديو بمرونة تامة لتجنب خطأ Requested format is not available
    عبر تجربة العملاء الافتراضيين ثم العملاء البديلين دون فرض محدد صيغة صارم أثناء الاستعلام.
    """
    client_profiles = [
        None,  # الإعدادات الافتراضية الذكية في أحدث إصدار من yt-dlp
        {"youtube": {"player_client": ["tv", "web"]}},
        {"youtube": {"player_client": ["mweb", "android"]}},
    ]

    last_error = None
    for client_args in client_profiles:
        ydl_opts = {
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "ignore_no_formats_error": True,
            "check_formats": False,
        }
        if client_args:
            ydl_opts["extractor_args"] = client_args

        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(video_url, download=False)
                if info and (info.get("formats") or info.get("url")):
                    return info
        except Exception as exc:
            last_error = exc

    raise RuntimeError(str(last_error or "فشل استخراج الصيغ المتاحة من يوتيوب"))


def inspect_video_formats(video_id: str) -> dict:
    """
    فحص واستخراج جميع الدقات الحقيقية المتوفرة فعلياً على سيرفرات يوتيوب لهذا الفيديو
    (مثل 1080p, 720p, 480p, 360p, 240p, 144p) مع أعلى مسار صوتي نقي وربط كل دقة برابطها المباشر.
    """
    now = time.time()
    if video_id in VIDEO_FORMATS_CACHE:
        cached = VIDEO_FORMATS_CACHE[video_id]
        if now - cached["timestamp"] < CACHE_TTL:
            return cached["data"]

    video_url = f"https://www.youtube.com/watch?v={video_id}"
    info = _extract_info_resilient(video_url)

    formats = info.get("formats") or []
    headers = info.get("http_headers") or {"User-Agent": DEFAULT_USER_AGENT}
    real_duration = int(info.get("duration") or 0)

    # 1. اختيار أفضل مسار صوتي نقي (يفضل m4a/aac لسرعة الدمج الفورية بدون إعادة ترميز)
    audio_streams = [
        f for f in formats
        if f.get("acodec") not in (None, "none")
        and f.get("vcodec") in (None, "none")
        and f.get("url")
    ]
    audio_streams.sort(
        key=lambda f: (
            1 if f.get("protocol") in ("https", "http") else 0,
            1 if f.get("ext") == "m4a" else 0,
            f.get("abr") or 0,
        ),
        reverse=True
    )
    best_audio = audio_streams[0] if audio_streams else None

    # 2. تجميع أفضل مسار فيديو لكل دقة حقيقية (Height) متوفرة في الفيديو
    by_height = {}
    for f in formats:
        height = f.get("height")
        width = f.get("width")
        vcodec = f.get("vcodec")
        acodec = f.get("acodec")
        url = f.get("url")

        if not height or not url or vcodec in (None, "none"):
            continue

        # في فيديوهات Shorts العمودية، الارتفاع أكبر من العرض؛ لذا نستخدم البعد الأصغر كمعيار الدقة (720p/1080p)
        res_p = int(min(height, width)) if (height and width) else int(height)
        if res_p <= 0:
            continue

        protocol = f.get("protocol", "")
        is_direct = protocol in ("https", "http")
        is_h264 = str(vcodec).startswith("avc1")
        has_audio = acodec not in (None, "none")
        tbr = f.get("tbr") or 0
        fps = f.get("fps") or 30

        score = (
            1 if is_direct else 0,
            1 if (has_audio or best_audio is not None) else 0,
            1 if is_h264 else 0,
            fps,
            tbr,
        )

        if res_p not in by_height or score > by_height[res_p]["score"]:
            by_height[res_p] = {
                "score": score,
                "res_p": res_p,
                "height": int(height),
                "width": int(width or 0),
                "fps": int(fps),
                "vcodec": vcodec,
                "has_audio": has_audio,
                "video_url": url,
                "headers": f.get("http_headers") or headers,
            }

    # بناء قاموس الدقات المرتب تنازلياً من الأعلى للأقل
    qualities = {}
    for res_p in sorted(by_height.keys(), reverse=True):
        item = by_height[res_p]
        q_key = str(res_p)
        fps_tag = f" {item['fps']}fps" if item["fps"] > 30 else ""
        label = f"{res_p}p{fps_tag}"
        if res_p >= 2160:
            label += " (4K Ultra HD)"
        elif res_p >= 1440:
            label += " (2K QHD)"
        elif res_p >= 1080:
            label += " (Full HD)"
        elif res_p >= 720:
            label += " (HD)"

        if item["has_audio"]:
            qualities[q_key] = {
                "key": q_key,
                "label": label,
                "height": item["height"],
                "width": item["width"],
                "res_p": res_p,
                "mode": "single",
                "url": item["video_url"],
                "headers": item["headers"],
            }
        elif best_audio:
            qualities[q_key] = {
                "key": q_key,
                "label": label,
                "height": item["height"],
                "width": item["width"],
                "res_p": res_p,
                "mode": "dual",
                "video_url": item["video_url"],
                "audio_url": best_audio["url"],
                "headers": item["headers"],
            }

    # احتياطي في حال لم يُعثر إلا على مسار مدمج واحد
    if not qualities and info.get("url"):
        h = int(info.get("height") or 360)
        w = int(info.get("width") or 640)
        res_p = min(h, w) if (h and w) else h
        qualities[str(res_p)] = {
            "key": str(res_p),
            "label": f"{res_p}p",
            "height": h,
            "width": w,
            "res_p": res_p,
            "mode": "single",
            "url": info["url"],
            "headers": headers,
        }

    data = {
        "duration": real_duration,
        "qualities": qualities,
        "available_list": [
            {"key": q["key"], "label": q["label"], "height": q["height"], "width": q["width"]}
            for q in qualities.values()
        ],
    }
    VIDEO_FORMATS_CACHE[video_id] = {"timestamp": now, "data": data}
    return data


def resolve_exact_quality(video_id: str, requested_quality: str) -> dict:
    """اختيار الدقة المطلوبة بالضبط من قائمة الدقات الحقيقية المستخرجة."""
    meta = inspect_video_formats(video_id)
    qualities = meta["qualities"]
    if not qualities:
        raise RuntimeError("لم يتم العثور على مسارات بث صالحة لهذا الفيديو")

    if requested_quality in qualities:
        return qualities[requested_quality]

    sorted_keys = sorted(qualities.keys(), key=lambda x: int(x), reverse=True)
    if requested_quality == "best":
        return qualities[sorted_keys[0]]

    target_h = int(requested_quality)
    closest_key = min(sorted_keys, key=lambda k: abs(int(k) - target_h))
    return qualities[closest_key]


# ------------------------------------------------------------------------------
# قالب الواجهة الأمامية (HTML / CSS / JS)
# ------------------------------------------------------------------------------
HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="ar" dir="rtl">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>يوتيوب برو | تم التطوير بواسطة أحمد فادي</title>
    <link href="https://fonts.googleapis.com/css2?family=Cairo:wght@400;600;700;800&display=swap" rel="stylesheet">
    <style>
        :root {
            --bg-main: #09090b;
            --bg-surface: #141417;
            --bg-elevated: #1e1e24;
            --text-main: #f4f4f5;
            --text-muted: #a1a1aa;
            --accent: #ff0033;
            --accent-hover: #d9002b;
            --border: #27272a;
            --success: #22c55e;
            --warning: #eab308;
        }

        * { box-sizing: border-box; margin: 0; padding: 0; font-family: 'Cairo', sans-serif; }

        body {
            background-color: var(--bg-main);
            color: var(--text-main);
            min-height: 100vh;
            display: flex;
            flex-direction: column;
        }

        header {
            background: rgba(9, 9, 11, 0.94);
            backdrop-filter: blur(14px);
            position: sticky;
            top: 0;
            z-index: 100;
            padding: 14px 5%;
            border-bottom: 1px solid var(--border);
            display: flex;
            flex-wrap: wrap;
            align-items: center;
            justify-content: space-between;
            gap: 16px;
        }

        .brand { display: flex; flex-direction: column; }
        .logo {
            display: flex; align-items: center; gap: 10px;
            font-size: 1.45rem; font-weight: 800; color: var(--text-main); text-decoration: none;
        }
        .logo-badge {
            background: var(--accent); color: #fff;
            width: 34px; height: 24px; border-radius: 6px;
            display: grid; place-items: center; font-size: 0.85rem;
        }
        .dev-tag { font-size: 0.78rem; color: var(--success); font-weight: 700; margin-top: 2px; }

        .search-form { flex: 1; max-width: 640px; }
        .search-group {
            display: flex; background: var(--bg-surface);
            border: 1px solid var(--border); border-radius: 99px;
            overflow: hidden; transition: border-color 0.25s;
        }
        .search-group:focus-within { border-color: var(--accent); }
        .search-group input {
            flex: 1; background: transparent; border: none;
            padding: 11px 20px; color: var(--text-main); font-size: 1rem; outline: none;
        }
        .search-group button {
            background: var(--bg-elevated); border: none; border-right: 1px solid var(--border);
            color: var(--text-main); padding: 0 24px; cursor: pointer;
            font-weight: 700; font-size: 0.95rem; transition: background 0.2s;
            display: flex; align-items: center; gap: 8px;
        }
        .search-group button:hover { background: var(--accent); }

        .tabs {
            display: flex; justify-content: center; gap: 12px;
            padding: 20px 5% 0; max-width: 1600px; margin: 0 auto; width: 100%;
        }
        .tab {
            background: var(--bg-surface); border: 1px solid var(--border);
            color: var(--text-muted); padding: 9px 24px; border-radius: 99px;
            font-size: 0.95rem; font-weight: 700; cursor: pointer; transition: all 0.2s;
        }
        .tab.active {
            background: var(--accent); color: #fff; border-color: var(--accent);
            box-shadow: 0 4px 14px rgba(255, 0, 51, 0.35);
        }
        .tab:hover:not(.active) { border-color: #52525b; color: #fff; }

        main { flex: 1; padding: 24px 5%; max-width: 1600px; width: 100%; margin: 0 auto; }
        .status-bar {
            margin-bottom: 18px; color: var(--text-muted); font-size: 0.9rem;
            display: flex; justify-content: space-between; align-items: center;
        }

        .grid-videos { display: grid; grid-template-columns: repeat(auto-fill, minmax(295px, 1fr)); gap: 22px; }
        .grid-shorts { display: grid; grid-template-columns: repeat(auto-fill, minmax(205px, 1fr)); gap: 18px; }

        .card {
            background: var(--bg-surface); border-radius: 14px; overflow: hidden;
            border: 1px solid var(--border); cursor: pointer;
            transition: transform 0.22s ease, box-shadow 0.22s ease, border-color 0.22s ease;
            display: flex; flex-direction: column;
        }
        .card:hover {
            transform: translateY(-4px); border-color: #3f3f46;
            box-shadow: 0 12px 28px rgba(0, 0, 0, 0.55);
        }

        .thumb-box { position: relative; width: 100%; aspect-ratio: 16 / 9; background: #000; overflow: hidden; }
        .grid-shorts .thumb-box { aspect-ratio: 9 / 16; }
        .thumb-box img { width: 100%; height: 100%; object-fit: cover; transition: transform 0.3s ease; }
        .card:hover .thumb-box img { transform: scale(1.04); }

        .badge-dur {
            position: absolute; bottom: 8px; left: 8px;
            background: rgba(0, 0, 0, 0.85); color: #fff;
            padding: 2px 8px; border-radius: 6px; font-size: 0.78rem; font-weight: 700;
        }
        .badge-short {
            position: absolute; top: 8px; right: 8px;
            background: var(--accent); color: #fff;
            padding: 2px 8px; border-radius: 6px; font-size: 0.74rem; font-weight: 800;
        }
        .hover-play {
            position: absolute; inset: 0; background: rgba(0, 0, 0, 0.28);
            display: grid; place-items: center; opacity: 0; transition: opacity 0.2s;
        }
        .card:hover .hover-play { opacity: 1; }
        .play-icon {
            width: 50px; height: 50px; background: var(--accent); border-radius: 50%;
            display: grid; place-items: center; color: #fff; font-size: 1.15rem;
            box-shadow: 0 4px 16px rgba(255, 0, 51, 0.6);
        }

        .card-body { padding: 14px; flex: 1; display: flex; flex-direction: column; justify-content: space-between; }
        .card-title {
            font-size: 0.98rem; font-weight: 700; line-height: 1.45; margin-bottom: 8px;
            display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden;
        }
        .card-meta { color: var(--text-muted); font-size: 0.82rem; display: flex; flex-direction: column; gap: 2px; }
        .card-channel { color: #d4d4d8; font-weight: 600; }

        .loader { display: none; flex-direction: column; align-items: center; padding: 60px 0; gap: 14px; }
        .spinner {
            width: 44px; height: 44px; border: 4px solid var(--bg-elevated);
            border-top-color: var(--accent); border-radius: 50%; animation: spin 0.75s linear infinite;
        }
        @keyframes spin { to { transform: rotate(360deg); } }

        .hero { text-align: center; padding: 55px 20px; color: var(--text-muted); }
        .hero h2 { color: var(--text-main); margin-bottom: 10px; font-size: 1.55rem; }
        .chips { margin-top: 22px; display: flex; flex-wrap: wrap; justify-content: center; gap: 10px; }
        .chip {
            background: var(--bg-surface); border: 1px solid var(--border); color: var(--text-main);
            padding: 8px 18px; border-radius: 99px; cursor: pointer; font-size: 0.9rem; font-weight: 600;
            transition: all 0.2s;
        }
        .chip:hover { border-color: var(--accent); background: rgba(255, 0, 51, 0.12); }

        /* ------------------------------------------------------------------ */
        /* نافذة المشغل المخصص الاحترافي (Custom Theater & Fullscreen Player) */
        /* ------------------------------------------------------------------ */
        .modal {
            display: none; position: fixed; inset: 0; background: rgba(0, 0, 0, 0.96);
            z-index: 1000; align-items: center; justify-content: center; padding: 14px;
        }
        .modal.active { display: flex; }
        .modal.theater-wide { padding: 0; }

        .modal-box {
            background: #000; width: 100%; max-width: 1120px;
            border-radius: 16px; overflow: hidden; border: 1px solid var(--border);
            box-shadow: 0 25px 60px rgba(0, 0, 0, 0.9); display: flex; flex-direction: column;
            position: relative;
        }
        .modal-box.short-mode { max-width: 430px; }
        .modal.theater-wide .modal-box {
            max-width: 100vw; width: 100vw; height: 100vh; border-radius: 0; border: none;
        }

        .player-container {
            position: relative; width: 100%; aspect-ratio: 16 / 9;
            background: #000; display: flex; align-items: center; justify-content: center;
            overflow: hidden; user-select: none;
        }
        .modal-box.short-mode .player-container { aspect-ratio: 9 / 16; max-height: 85vh; }
        .modal.theater-wide .player-container {
            flex: 1; aspect-ratio: unset; max-height: none; width: 100%; height: 100%;
        }

        .player-container video {
            width: 100%; height: 100%; object-fit: contain; background: #000; cursor: pointer;
        }

        /* الشريط العلوي الشفاف داخل الفيديو */
        .video-top-overlay {
            position: absolute; top: 0; left: 0; right: 0;
            background: linear-gradient(to bottom, rgba(0,0,0,0.88), transparent);
            padding: 14px 20px; display: flex; justify-content: space-between; align-items: center;
            gap: 12px; z-index: 15; transition: opacity 0.3s;
        }
        .video-top-title {
            font-weight: 700; font-size: 1.05rem; color: #fff;
            white-space: nowrap; overflow: hidden; text-overflow: ellipsis; flex: 1;
        }
        .top-badges { display: flex; align-items: center; gap: 10px; flex-shrink: 0; }
        .stream-pill {
            background: rgba(0, 0, 0, 0.85); border: 1px solid rgba(255,255,255,0.2);
            color: var(--success); padding: 4px 12px; border-radius: 99px;
            font-size: 0.78rem; font-weight: 700; direction: ltr;
        }
        .btn-close {
            background: rgba(255, 255, 255, 0.15); border: none; color: #fff;
            width: 36px; height: 36px; border-radius: 50%; cursor: pointer; font-size: 1.1rem;
            display: grid; place-items: center; transition: background 0.2s;
        }
        .btn-close:hover { background: var(--accent); }

        /* لوحة التحكم المخصصة في أسفل الفيديو */
        .custom-controls {
            position: absolute; bottom: 0; left: 0; right: 0;
            background: linear-gradient(to top, rgba(0,0,0,0.95) 15%, rgba(0,0,0,0.65) 75%, transparent);
            padding: 24px 18px 14px; z-index: 20; display: flex; flex-direction: column; gap: 10px;
            transition: opacity 0.3s;
        }

        /* شريط التقديم والتأخير الحقيقي */
        .timeline-row {
            display: flex; align-items: center; gap: 12px; width: 100%; direction: ltr;
        }
        .time-display {
            font-size: 0.85rem; font-weight: 700; color: #f4f4f5;
            font-variant-numeric: tabular-nums; min-width: 105px; text-align: center;
        }
        .seek-slider {
            flex: 1; -webkit-appearance: none; appearance: none;
            height: 6px; background: rgba(255, 255, 255, 0.25); border-radius: 99px;
            outline: none; cursor: pointer; transition: height 0.15s;
        }
        .seek-slider:hover { height: 8px; }
        .seek-slider::-webkit-slider-thumb {
            -webkit-appearance: none; appearance: none;
            width: 15px; height: 15px; border-radius: 50%;
            background: var(--accent); cursor: pointer; box-shadow: 0 0 8px rgba(255, 0, 51, 0.8);
        }
        .seek-slider::-moz-range-thumb {
            width: 15px; height: 15px; border-radius: 50%; border: none;
            background: var(--accent); cursor: pointer;
        }

        /* أزرار التحكم السفلية */
        .buttons-row {
            display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 10px;
        }
        .ctrl-left, .ctrl-right { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }

        .icon-btn {
            background: rgba(255, 255, 255, 0.14); border: 1px solid rgba(255, 255, 255, 0.15);
            color: #fff; padding: 6px 12px; border-radius: 8px; font-size: 0.85rem; font-weight: 700;
            cursor: pointer; display: inline-flex; align-items: center; gap: 6px;
            text-decoration: none; transition: background 0.2s, transform 0.1s;
        }
        .icon-btn:hover { background: rgba(255, 255, 255, 0.26); }
        .icon-btn:active { transform: scale(0.96); }
        .icon-btn.primary { background: var(--accent); border-color: var(--accent); }
        .icon-btn.primary:hover { background: var(--accent-hover); }

        .vol-slider {
            width: 70px; height: 4px; accent-color: var(--accent); cursor: pointer;
        }

        /* قائمة الإعدادات والجودة المنبثقة داخل الفيديو */
        .settings-menu {
            display: none; position: absolute; bottom: 72px; left: 18px;
            background: rgba(18, 18, 22, 0.97); backdrop-filter: blur(14px);
            border: 1px solid #3f3f46; border-radius: 12px; padding: 14px;
            width: 270px; z-index: 30; box-shadow: 0 15px 35px rgba(0,0,0,0.9);
            flex-direction: column; gap: 12px;
        }
        .settings-menu.open { display: flex; }
        .setting-item { display: flex; flex-direction: column; gap: 6px; }
        .setting-item label { font-size: 0.82rem; color: var(--text-muted); font-weight: 700; }
        .setting-select {
            background: #27272a; color: #fff; border: 1px solid #3f3f46;
            padding: 7px 10px; border-radius: 8px; font-size: 0.88rem; font-weight: 700;
            outline: none; cursor: pointer; width: 100%;
        }

        footer {
            text-align: center; padding: 16px; background: var(--bg-surface);
            border-top: 1px solid var(--border); color: var(--text-muted); font-size: 0.92rem; margin-top: auto;
        }
        footer strong { color: var(--accent); font-weight: 800; }

        @media (max-width: 640px) {
            .search-form { width: 100%; order: 3; }
            .search-group button span { display: none; }
            .grid-shorts { grid-template-columns: repeat(2, 1fr); gap: 12px; }
            .vol-slider { display: none; }
            .icon-btn span.hide-sm { display: none; }
            .settings-menu { left: 10px; right: 10px; width: auto; }
        }
    </style>
</head>
<body>

    <header>
        <div class="brand">
            <a href="/" class="logo">
                <div class="logo-badge">▶</div>
                <span>يوتيوب<span style="color: var(--accent);">برو</span></span>
            </a>
            <span class="dev-tag">تم التطوير بواسطة أحمد فادي</span>
        </div>

        <form class="search-form" id="searchForm">
            <div class="search-group">
                <input type="text" id="searchInput" placeholder="ابحث عن فيديوهات أو شورتس..." autocomplete="off" required>
                <button type="submit">
                    <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5"><circle cx="11" cy="11" r="8"/><line x1="21" y1="21" x2="16.65" y2="16.65"/></svg>
                    <span>بحث</span>
                </button>
            </div>
        </form>
    </header>

    <div class="tabs">
        <button class="tab active" id="tabVideos" onclick="setTab('videos')">📺 الفيديوهات</button>
        <button class="tab" id="tabShorts" onclick="setTab('shorts')">📱 فيديوهات Shorts</button>
    </div>

    <main>
        <div class="status-bar" id="statusBar" style="display: none;">
            <span id="resultsCount"></span>
            <span>محرك البث المباشر بالدقات الحقيقية</span>
        </div>

        <div class="loader" id="loader">
            <div class="spinner"></div>
            <p>جاري جلب البيانات من يوتيوب عبر السيرفر...</p>
        </div>

        <div class="hero" id="welcomeBox">
            <h2>شاهد الفيديوهات و Shorts بدقة حقيقية واضحة وصور مصغرة عالية الجودة</h2>
            <p>يعرض المشغل الدقات الحقيقية المتوفرة لكل فيديو ويؤكد لك أبعاد البث الفعلية أثناء التشغيل.</p>
            <div class="chips">
                <button class="chip" onclick="quickSearch('تلاوة خاشعة للقرآن الكريم', 'videos')">تلاوة خاشعة</button>
                <button class="chip" onclick="quickSearch('وثائقي الطبيعة 4K', 'videos')">وثائقي 4K</button>
                <button class="chip" onclick="quickSearch('مقاطع مضحكة قصيرة', 'shorts')">شورتس مضحكة 📱</button>
                <button class="chip" onclick="quickSearch('معلومات تقنية سريعة', 'shorts')">شورتس تقنية 📱</button>
            </div>
        </div>

        <div class="grid-videos" id="resultsGrid"></div>
    </main>

    <!-- نافذة المشغل المخصص -->
    <div class="modal" id="playerModal">
        <div class="modal-box" id="modalBox">
            <div class="player-container" id="playerContainer">
                <!-- الشريط العلوي -->
                <div class="video-top-overlay">
                    <div class="video-top-title" id="modalTitle">عنوان الفيديو</div>
                    <div class="top-badges">
                        <div class="stream-pill" id="streamStatus">● جاري فحص الدقات...</div>
                        <button class="btn-close" onclick="closeModal()" title="إغلاق (Esc)">✕</button>
                    </div>
                </div>

                <!-- عنصر الفيديو -->
                <video id="videoPlayer" autoplay playsinline preload="auto" onclick="togglePlayPause()"></video>

                <!-- قائمة الإعدادات المنبثقة داخل الفيديو -->
                <div class="settings-menu" id="settingsMenu">
                    <div class="setting-item">
                        <label for="qualitySelect">🎬 الدقات الحقيقية المتوفرة لهذا الفيديو:</label>
                        <select id="qualitySelect" class="setting-select" onchange="changeQuality()">
                            <option value="720">720p (HD)</option>
                        </select>
                    </div>
                    <div class="setting-item">
                        <label for="speedSelect">⚡ سرعة التشغيل:</label>
                        <select id="speedSelect" class="setting-select" onchange="changeSpeed()">
                            <option value="0.5">0.5x (بطيء)</option>
                            <option value="0.75">0.75x</option>
                            <option value="1" selected>1.0x (عادي)</option>
                            <option value="1.25">1.25x</option>
                            <option value="1.5">1.5x (سريع)</option>
                            <option value="2">2.0x (مضاعف)</option>
                        </select>
                    </div>
                </div>

                <!-- لوحة التحكم السفلية داخل الفيديو -->
                <div class="custom-controls">
                    <!-- شريط المدة الحقيقية والتقديم/التأخير -->
                    <div class="timeline-row">
                        <span class="time-display" id="timeDisplay">00:00 / 00:00</span>
                        <input type="range" id="seekSlider" class="seek-slider" min="0" max="100" value="0" step="1">
                    </div>

                    <!-- أزرار التشغيل والصوت والإعدادات والتحميل والشاشة الكاملة -->
                    <div class="buttons-row">
                        <div class="ctrl-right">
                            <button class="icon-btn primary" id="playPauseBtn" onclick="togglePlayPause()">⏸ إيقاف</button>
                            <button class="icon-btn" onclick="skipSeconds(-10)" title="ترجيع 10 ثواني">⏪ 10ث</button>
                            <button class="icon-btn" onclick="skipSeconds(10)" title="تقديم 10 ثواني">10ث ⏩</button>
                            <button class="icon-btn" id="muteBtn" onclick="toggleMute()">🔊</button>
                            <input type="range" id="volSlider" class="vol-slider" min="0" max="1" step="0.05" value="1" oninput="changeVolume(this.value)">
                        </div>

                        <div class="ctrl-left">
                            <button class="icon-btn" onclick="toggleSettings()">⚙️ <span class="hide-sm">الإعدادات</span> (<span id="currentQBadge">720p</span>)</button>
                            <a id="downloadLink" href="#" download class="icon-btn primary">⬇ <span class="hide-sm">تحميل</span></a>
                            <button class="icon-btn" onclick="toggleLandscapeFullscreen()">⛶ <span class="hide-sm">ملء الشاشة</span></button>
                        </div>
                    </div>
                </div>
            </div>
        </div>
    </div>

    <footer>
        تم التطوير بواسطة <strong>أحمد فادي</strong> &copy; 2026 | محرك بث يوتيوب المحلي
    </footer>

    <script>
        const state = {
            mode: 'videos',
            currentVideo: null,
            totalDuration: 0,
            streamOffset: 0,
            isDraggingSeek: false,
            preferredQuality: '720'
        };

        const el = {
            form: document.getElementById('searchForm'),
            input: document.getElementById('searchInput'),
            grid: document.getElementById('resultsGrid'),
            loader: document.getElementById('loader'),
            welcome: document.getElementById('welcomeBox'),
            statusBar: document.getElementById('statusBar'),
            count: document.getElementById('resultsCount'),
            modal: document.getElementById('playerModal'),
            modalBox: document.getElementById('modalBox'),
            modalTitle: document.getElementById('modalTitle'),
            container: document.getElementById('playerContainer'),
            player: document.getElementById('videoPlayer'),
            statusPill: document.getElementById('streamStatus'),
            quality: document.getElementById('qualitySelect'),
            speed: document.getElementById('speedSelect'),
            settingsMenu: document.getElementById('settingsMenu'),
            qBadge: document.getElementById('currentQBadge'),
            seekSlider: document.getElementById('seekSlider'),
            timeDisplay: document.getElementById('timeDisplay'),
            playPauseBtn: document.getElementById('playPauseBtn'),
            muteBtn: document.getElementById('muteBtn'),
            download: document.getElementById('downloadLink'),
        };

        // تحديث الوقت الحقيقي وشريط التمرير أثناء تشغيل الفيديو
        el.player.addEventListener('timeupdate', () => {
            if (state.isDraggingSeek) return;
            const actualCurrent = state.streamOffset + (el.player.currentTime || 0);
            const dur = state.totalDuration || Math.floor(el.player.duration || 0);
            if (dur > 0) {
                el.seekSlider.max = dur;
                el.seekSlider.value = Math.min(actualCurrent, dur);
            }
            el.timeDisplay.textContent = `${formatTime(actualCurrent)} / ${formatTime(dur)}`;
        });

        el.player.addEventListener('loadedmetadata', () => {
            if (!state.totalDuration && isFinite(el.player.duration)) {
                state.totalDuration = Math.floor(el.player.duration);
                el.seekSlider.max = state.totalDuration;
            }
            el.player.playbackRate = parseFloat(el.speed.value);
            updateRealResolutionBadge();
        });

        el.player.addEventListener('resize', updateRealResolutionBadge);

        el.player.addEventListener('play', () => {
            el.playPauseBtn.textContent = '⏸ إيقاف';
        });

        el.player.addEventListener('pause', () => {
            el.playPauseBtn.textContent = '▶ تشغيل';
        });

        el.player.addEventListener('waiting', () => setPill('⚡ جاري تحميل البث...', 'var(--warning)'));
        el.player.addEventListener('playing', updateRealResolutionBadge);

        el.player.addEventListener('error', () => {
            setPill('✕ تعذر البث بهذه الدقة، جرب دقة أخرى من الإعدادات', 'var(--accent)');
        });

        // عرض الدقة الفعلية الحقيقية (بالبكسل) التي يتم بثها داخل عنصر الفيديو
        function updateRealResolutionBadge() {
            const vw = el.player.videoWidth;
            const vh = el.player.videoHeight;
            if (vw && vh) {
                const realP = Math.min(vw, vh);
                el.qBadge.textContent = `${realP}p`;
                setPill(`● HD LIVE | ${vw}×${vh} (${realP}p)`, 'var(--success)');
            } else {
                const q = el.quality.value;
                el.qBadge.textContent = `${q}p`;
                setPill(`● LIVE | ${q}p`, 'var(--success)');
            }
        }

        // أحداث سحب شريط المدة الحقيقية لتقديم وتأخير الفيديو بدقة
        el.seekSlider.addEventListener('input', () => {
            state.isDraggingSeek = true;
            const targetSec = parseInt(el.seekSlider.value, 10);
            el.timeDisplay.textContent = `${formatTime(targetSec)} / ${formatTime(state.totalDuration)}`;
        });

        el.seekSlider.addEventListener('change', () => {
            const targetSec = parseInt(el.seekSlider.value, 10);
            state.isDraggingSeek = false;
            seekToSecond(targetSec);
        });

        document.addEventListener('keydown', (e) => {
            if (!el.modal.classList.contains('active')) return;
            if (e.key === 'Escape') closeModal();
            if (e.key === ' ') { e.preventDefault(); togglePlayPause(); }
            if (e.key === 'ArrowRight') skipSeconds(10);
            if (e.key === 'ArrowLeft') skipSeconds(-10);
            if (e.key.toLowerCase() === 'f') toggleLandscapeFullscreen();
        });

        function formatTime(sec) {
            if (!sec || isNaN(sec) || sec < 0) return '00:00';
            sec = Math.floor(sec);
            const h = Math.floor(sec / 3600);
            const m = Math.floor((sec % 3600) / 60);
            const s = sec % 60;
            if (h > 0) return `${h}:${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`;
            return `${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`;
        }

        function setPill(text, color) {
            el.statusPill.textContent = text;
            el.statusPill.style.color = color;
        }

        function setTab(mode) {
            state.mode = mode;
            document.getElementById('tabVideos').classList.toggle('active', mode === 'videos');
            document.getElementById('tabShorts').classList.toggle('active', mode === 'shorts');
            el.grid.className = mode === 'shorts' ? 'grid-shorts' : 'grid-videos';
            el.input.placeholder = mode === 'shorts' ? 'ابحث في فيديوهات Shorts القصيرة...' : 'ابحث عن فيديوهات...';

            const q = el.input.value.trim();
            if (q) runSearch(q);
            else if (mode === 'shorts') quickSearch('trending shorts', 'shorts');
        }

        function quickSearch(query, mode) {
            if (mode && mode !== state.mode) setTab(mode);
            el.input.value = query === 'trending shorts' ? '' : query;
            runSearch(query);
        }

        el.form.addEventListener('submit', (e) => {
            e.preventDefault();
            const q = el.input.value.trim();
            if (q) runSearch(q);
        });

        async function runSearch(query) {
            el.welcome.style.display = 'none';
            el.statusBar.style.display = 'none';
            el.grid.innerHTML = '';
            el.loader.style.display = 'flex';

            try {
                const res = await fetch(`/api/search?q=${encodeURIComponent(query)}&type=${state.mode}`);
                const data = await res.json();
                el.loader.style.display = 'none';

                if (data.error) return showMessage('حدث خطأ', data.error, true);
                if (!data.results?.length) return showMessage('لا توجد نتائج', 'جرب البحث بكلمات مختلفة.');

                el.statusBar.style.display = 'flex';
                el.count.textContent = `تم العثور على ${data.results.length} ${state.mode === 'shorts' ? 'فيديو Shorts' : 'فيديو'}`;
                renderCards(data.results);
            } catch {
                el.loader.style.display = 'none';
                showMessage('خطأ في الاتصال', 'تأكد من أن سيرفر بايثون يعمل.', true);
            }
        }

        function showMessage(title, msg, isError = false) {
            el.welcome.innerHTML = `<h2 style="color:${isError ? 'var(--accent)' : 'inherit'}">${title}</h2><p>${msg}</p>`;
            el.welcome.style.display = 'block';
        }

        function renderCards(items) {
            const fragment = document.createDocumentFragment();
            items.forEach((v) => {
                const card = document.createElement('div');
                card.className = 'card';
                card.onclick = () => openModal(v);

                const views = v.views ? `${formatViews(v.views)} مشاهدة` : 'بث مباشر';
                const durTag = v.duration ? `<span class="badge-dur">${v.duration}</span>` : '';
                const shortTag = v.is_short ? `<span class="badge-short">Shorts</span>` : '';

                card.innerHTML = `
                    <div class="thumb-box">
                        <img src="/api/thumbnail/${v.id}" alt="${escapeHtml(v.title)}" loading="lazy">
                        ${shortTag}${durTag}
                        <div class="hover-play"><div class="play-icon">▶</div></div>
                    </div>
                    <div class="card-body">
                        <h3 class="card-title">${escapeHtml(v.title)}</h3>
                        <div class="card-meta">
                            <span class="card-channel">${escapeHtml(v.channel)}</span>
                            <span>${views}</span>
                        </div>
                    </div>
                `;
                fragment.appendChild(card);
            });
            el.grid.appendChild(fragment);
        }

        async function openModal(video) {
            state.currentVideo = video;
            state.totalDuration = video.duration_sec || 0;
            state.streamOffset = 0;

            el.settingsMenu.classList.remove('open');
            el.seekSlider.value = 0;
            el.seekSlider.max = state.totalDuration || 100;
            el.timeDisplay.textContent = `00:00 / ${formatTime(state.totalDuration)}`;

            const isShort = Boolean(video.is_short || state.mode === 'shorts');
            el.modalBox.classList.toggle('short-mode', isShort);
            el.modal.classList.toggle('theater-wide', !isShort);
            el.modalTitle.textContent = video.title;
            el.modal.classList.add('active');

            setPill('🔍 جاري استخراج الدقات الحقيقية المتاحة...', 'var(--warning)');

            try {
                const metaRes = await fetch(`/api/info/${video.id}`);
                const meta = await metaRes.json();

                if (meta.error) {
                    setPill(`✕ ${meta.error}`, 'var(--accent)');
                    return;
                }

                if (meta.duration && meta.duration > 0) {
                    state.totalDuration = meta.duration;
                    el.seekSlider.max = meta.duration;
                    el.timeDisplay.textContent = `00:00 / ${formatTime(meta.duration)}`;
                }

                if (meta.qualities && meta.qualities.length > 0) {
                    el.quality.innerHTML = '';
                    meta.qualities.forEach((qItem) => {
                        const opt = document.createElement('option');
                        opt.value = qItem.key;
                        opt.textContent = `${qItem.label} (${qItem.width}×${qItem.height})`;
                        el.quality.appendChild(opt);
                    });

                    const availableKeys = meta.qualities.map((q) => q.key);
                    if (availableKeys.includes(state.preferredQuality)) {
                        el.quality.value = state.preferredQuality;
                    } else {
                        el.quality.value = availableKeys[0];
                    }
                }
            } catch {}

            startStream(0);
        }

        function startStream(seekTime = 0) {
            if (!state.currentVideo) return;
            state.streamOffset = Math.max(0, Math.floor(seekTime));
            const q = el.quality.value;
            el.qBadge.textContent = `${q}p`;

            const streamUrl = `/api/stream/${state.currentVideo.id}?quality=${q}&t=${state.streamOffset}`;
            el.download.href = `/api/stream/${state.currentVideo.id}?quality=${q}&download=1`;
            el.download.setAttribute('download', `${state.currentVideo.title}_${q}p.mp4`);

            setPill(`⚡ جاري تحميل البث الحقيقي (${q}p)...`, 'var(--warning)');
            el.player.src = streamUrl;
            el.player.load();
            el.player.play().catch(() => {});
        }

        function seekToSecond(targetSec) {
            if (!state.currentVideo) return;
            targetSec = Math.max(0, Math.min(targetSec, state.totalDuration || targetSec));
            const relativeTarget = targetSec - state.streamOffset;
            if (relativeTarget >= 0 && isFinite(el.player.duration) && relativeTarget <= el.player.duration) {
                el.player.currentTime = relativeTarget;
            } else {
                startStream(targetSec);
            }
        }

        function skipSeconds(delta) {
            const currentActual = state.streamOffset + (el.player.currentTime || 0);
            seekToSecond(currentActual + delta);
        }

        function togglePlayPause() {
            if (el.player.paused) el.player.play().catch(() => {});
            else el.player.pause();
        }

        function toggleMute() {
            el.player.muted = !el.player.muted;
            el.muteBtn.textContent = el.player.muted ? '🔇' : '🔊';
        }

        function changeVolume(val) {
            el.player.volume = parseFloat(val);
            el.player.muted = (val == 0);
            el.muteBtn.textContent = el.player.muted ? '🔇' : '🔊';
        }

        function toggleSettings() {
            el.settingsMenu.classList.toggle('open');
        }

        function changeQuality() {
            state.preferredQuality = el.quality.value;
            el.settingsMenu.classList.remove('open');
            const currentActual = state.streamOffset + (el.player.currentTime || 0);
            startStream(currentActual);
        }

        function changeSpeed() {
            el.player.playbackRate = parseFloat(el.speed.value);
            el.settingsMenu.classList.remove('open');
        }

        async function toggleLandscapeFullscreen() {
            try {
                if (!document.fullscreenElement) {
                    if (el.container.requestFullscreen) {
                        await el.container.requestFullscreen();
                    } else if (el.container.webkitRequestFullscreen) {
                        await el.container.webkitRequestFullscreen();
                    } else if (el.player.webkitEnterFullscreen) {
                        el.player.webkitEnterFullscreen();
                    }
                    if (screen.orientation && screen.orientation.lock) {
                        await screen.orientation.lock('landscape').catch(() => {});
                    }
                } else {
                    if (screen.orientation && screen.orientation.unlock) {
                        screen.orientation.unlock();
                    }
                    await document.exitFullscreen?.();
                }
            } catch {
                el.modal.classList.toggle('theater-wide');
            }
        }

        function closeModal() {
            if (screen.orientation && screen.orientation.unlock) {
                try { screen.orientation.unlock(); } catch {}
            }
            if (document.fullscreenElement) document.exitFullscreen().catch(() => {});
            el.modal.classList.remove('theater-wide');
            el.settingsMenu.classList.remove('open');
            el.player.pause();
            el.player.removeAttribute('src');
            el.player.load();
            state.currentVideo = null;
            el.modal.classList.remove('active');
        }

        function formatViews(n) {
            if (n >= 1e6) return `${(n / 1e6).toFixed(1)} مليون`;
            if (n >= 1e3) return `${(n / 1e3).toFixed(1)} ألف`;
            return String(n);
        }

        function escapeHtml(str) {
            const div = document.createElement('div');
            div.textContent = str || '';
            return div.innerHTML;
        }
    </script>
</body>
</html>
"""


# ------------------------------------------------------------------------------
# مسارات السيرفر (Flask Routes)
# ------------------------------------------------------------------------------
@app.route("/")
def index():
    return render_template_string(HTML_TEMPLATE)


@app.route("/api/search")
def api_search():
    query = request.args.get("q", "").strip()
    search_type = request.args.get("type", "videos")
    if not query:
        return jsonify({"error": "يرجى إدخال كلمة للبحث"}), 400

    try:
        videos = search_youtube(query, search_type=search_type, max_results=20)
        return jsonify({"results": videos})
    except Exception as exc:
        return jsonify({"error": f"حدث خطأ أثناء جلب النتائج: {exc}"}), 500


@app.route("/api/info/<video_id>")
def api_info(video_id: str):
    """إرجاع المدة الحقيقية وقائمة الدقات الحقيقية المتوفرة للفيديو (1080p, 720p, 480p...)."""
    try:
        meta = inspect_video_formats(video_id)
        return jsonify({
            "duration": meta.get("duration", 0),
            "qualities": meta.get("available_list", []),
        })
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


@app.route("/api/thumbnail/<video_id>")
def proxy_thumbnail(video_id: str):
    """جلب الصورة المصغرة بأعلى دقة متوفرة (maxresdefault -> sddefault -> hqdefault) عبر السيرفر."""
    if video_id in THUMBNAIL_CACHE:
        cached_bytes, cached_type = THUMBNAIL_CACHE[video_id]
        return Response(cached_bytes, content_type=cached_type)

    resolutions = ["maxresdefault", "sddefault", "hqdefault"]
    for res_name in resolutions:
        thumb_url = f"https://i.ytimg.com/vi/{video_id}/{res_name}.jpg"
        try:
            req = urllib.request.Request(thumb_url, headers={"User-Agent": DEFAULT_USER_AGENT})
            with urllib.request.urlopen(req, timeout=8) as resp:
                if resp.status == 200:
                    img_data = resp.read()
                    # يوتيوب يرجع صورة رمادية صغيرة (~1KB) إذا لم تتوفر دقة maxresdefault
                    if len(img_data) > 2500 or res_name == "hqdefault":
                        content_type = resp.headers.get("Content-Type", "image/jpeg")
                        THUMBNAIL_CACHE[video_id] = (img_data, content_type)
                        return Response(img_data, content_type=content_type)
        except Exception:
            continue

    return Response(status=404)


@app.route("/api/stream/<video_id>")
def stream_video(video_id: str):
    """بث أو تحميل الفيديو بالدقة الحقيقية المطابقة 100% للخيار المحدد."""
    quality = request.args.get("quality", "720")
    start_sec = int(request.args.get("t", 0))
    is_download = request.args.get("download") == "1"

    try:
        source = resolve_exact_quality(video_id, quality)
    except Exception as exc:
        return jsonify({"error": f"فشل استخراج الدقة المطلوبة: {exc}"}), 500

    extra_headers = {}
    if is_download:
        extra_headers["Content-Disposition"] = f'attachment; filename="video_{video_id}_{source["res_p"]}p.mp4"'

    # دمج المسارات المنفصلة (فيديو بالدقة الحقيقية + أعلى صوت) عبر FFmpeg
    if source["mode"] == "dual" and has_ffmpeg():
        ua = source["headers"].get("User-Agent", DEFAULT_USER_AGENT)
        cmd = [
            "ffmpeg",
            "-loglevel", "error",
            "-fflags", "+nobuffer+discardcorrupt",
            "-flags", "low_delay",
            "-probesize", "32768",
            "-analyzeduration", "0",
        ]

        if start_sec > 0:
            cmd += ["-ss", str(start_sec)]

        cmd += [
            "-user_agent", ua,
            "-reconnect", "1",
            "-reconnect_streamed", "1",
            "-reconnect_delay_max", "2",
            "-i", source["video_url"],
        ]

        if start_sec > 0:
            cmd += ["-ss", str(start_sec)]

        cmd += [
            "-user_agent", ua,
            "-reconnect", "1",
            "-reconnect_streamed", "1",
            "-reconnect_delay_max", "2",
            "-i", source["audio_url"],
            "-c:v", "copy",
            "-c:a", "aac",
            "-b:a", "192k",
            "-movflags", "frag_keyframe+empty_moov+default_base_moof+faststart",
            "-f", "mp4",
            "pipe:1",
        ]

        process = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=262144)

        def generate_ffmpeg():
            try:
                while True:
                    chunk = process.stdout.read(262144)
                    if not chunk:
                        break
                    yield chunk
            finally:
                process.kill()
                process.wait()

        return Response(stream_with_context(generate_ffmpeg()), content_type="video/mp4", headers=extra_headers)

    # البث المباشر للمسار الواحد
    target_url = source.get("url") or source.get("video_url")
    headers = dict(source["headers"])
    range_header = request.headers.get("Range")
    if range_header and not is_download:
        headers["Range"] = range_header

    try:
        upstream = urllib.request.urlopen(urllib.request.Request(target_url, headers=headers), timeout=15)
    except urllib.error.HTTPError as err:
        if err.code in (403, 410) and video_id in VIDEO_FORMATS_CACHE:
            del VIDEO_FORMATS_CACHE[video_id]
            source = resolve_exact_quality(video_id, quality)
            target_url = source.get("url") or source.get("video_url")
            upstream = urllib.request.urlopen(urllib.request.Request(target_url, headers=headers), timeout=15)
        else:
            return Response(status=err.code)
    except Exception as exc:
        return jsonify({"error": str(exc)}), 502

    def generate_direct():
        try:
            while chunk := upstream.read(262144):
                yield chunk
        finally:
            upstream.close()

    resp_headers = {
        "Content-Type": upstream.headers.get("Content-Type", "video/mp4"),
        "Accept-Ranges": "bytes",
        **extra_headers,
    }
    for key in ("Content-Length", "Content-Range"):
        if upstream.headers.get(key):
            resp_headers[key] = upstream.headers[key]

    return Response(stream_with_context(generate_direct()), status=upstream.status, headers=resp_headers)


# ------------------------------------------------------------------------------
# نقطة التشغيل الرئيسية
# ------------------------------------------------------------------------------
if __name__ == "__main__":
    local_ip = get_local_ip()
    ffmpeg_status = "✅ مفعل (يدعم دمج الدقات الحقيقية 1080p/2K/4K)" if has_ffmpeg() else "⚠️ غير مثبت (نفذ: sudo pacman -S ffmpeg)"
    print("=" * 68)
    print("🚀 تم تشغيل محرك بحث وبث يوتيوب الفائق بالدقات الحقيقية!")
    print("👨‍💻 تم التطوير بواسطة: أحمد فادي")
    print(f"🎬 محرك دمج الدقات (FFmpeg): {ffmpeg_status}")
    print(f"🌐 افتح المتصفح من أي جهاز على الشبكة: http://{local_ip}:5000")
    print("=" * 68)
    app.run(debug=False, host="0.0.0.0", port=5000, threaded=True)
