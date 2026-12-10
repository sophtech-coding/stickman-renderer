#!/usr/bin/env python3
"""Render a stickman short (1080x1920) from a job file. No JSON2Video needed.

Usage:  python render.py jobs/16.json out/video.mp4 [--mock]

Job file (JSON):
{
  "id": "16",
  "voice": "en-US-AvaMultilingualNeural",
  "rate": "+5%",
  "beats": [ {"bg": "#FFD9B0", "html": "<div ...>", "narration": "Two crews dug under the sea,"} , ... ],
  "font": "Racing Sans One", "font_size": 104, "sub_y": 1480, "width": 1080, "height": 1920
}
--mock : fake voice (tones) so the pipeline can be tested without network.
"""
import argparse
import asyncio
import json
import re
import subprocess
import sys
from pathlib import Path

PALETTE = ["#00D4FF", "#FF1F8E", "#5BFF00", "#FFD400", "#FF6B00", "#9B30FF"]
PAD = 0.12          # silence added after each narration (seconds)
FPS = 30


def run(cmd):
    subprocess.run([str(c) for c in cmd], check=True)


def probe_duration(path):
    out = subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=nw=1:nk=1", str(path)])
    return float(out.strip())


# ---------------------------------------------------------------- voice
def estimate_words(text, dur):
    """Fallback word timing: spread words over the audio by length."""
    words = text.split()
    weights = [len(w) + 1 for w in words]
    total = sum(weights) or 1
    t, out = 0.04, []
    usable = max(dur - 0.08, 0.1)
    for w, wt in zip(words, weights):
        d = usable * wt / total
        out.append((w, t, t + d))
        t += d
    return out


async def tts_edge(text, voice, rate, out_mp3):
    import edge_tts
    try:
        comm = edge_tts.Communicate(text, voice, rate=rate, boundary="WordBoundary")
    except TypeError:                      # older edge-tts versions
        comm = edge_tts.Communicate(text, voice, rate=rate)
    words = []
    with open(out_mp3, "wb") as f:
        async for chunk in comm.stream():
            if chunk["type"] == "audio":
                f.write(chunk["data"])
            elif chunk["type"] == "WordBoundary":
                start = chunk["offset"] / 1e7
                words.append((chunk["text"], start, start + chunk["duration"] / 1e7))
    return words


def tts_mock(text, out_mp3):
    n = max(len(text.split()), 1)
    dur = 0.33 * n + 0.2
    run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
         "-i", f"sine=frequency=330:duration={dur}", "-c:a", "libmp3lame", out_mp3])
    return []


# ---------------------------------------------------------------- frames
def render_frames(beats, outdir, width, height):
    from playwright.sync_api import sync_playwright
    paths = []
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": width, "height": height})
        for i, beat in enumerate(beats):
            doc = (
                "<!doctype html><html><head><meta charset='utf-8'>"
                "<link href='https://fonts.googleapis.com/css2?family=Caveat:wght@700&display=swap' rel='stylesheet'>"
                f"<style>html,body{{margin:0;padding:0;background:{beat['bg']};}}</style></head>"
                f"<body>{beat['html']}</body></html>"
            )
            page.set_content(doc, wait_until="load")
            try:
                page.wait_for_load_state("networkidle", timeout=8000)
                page.evaluate("document.fonts.ready")
            except Exception:
                pass
            page.wait_for_timeout(300)
            path = outdir / f"frame_{i:03d}.png"
            page.screenshot(path=str(path))
            paths.append(path)
        browser.close()
    return paths


# ---------------------------------------------------------------- subtitles
def ass_time(t):
    cs = int(round(t * 100))
    return f"{cs // 360000}:{(cs // 6000) % 60:02d}:{(cs // 100) % 60:02d}.{cs % 100:02d}"


def ass_color(hexcol):
    r, g, b = int(hexcol[1:3], 16), int(hexcol[3:5], 16), int(hexcol[5:7], 16)
    return f"&H00{b:02X}{g:02X}{r:02X}&"


def build_ass(events, job):
    """events: list of (start, end, [words], active_index, color_hex)."""
    w, h = job["width"], job["height"]
    font, size = job["font"], job["font_size"]
    x, y = w // 2, job["sub_y"]
    head = (
        "[Script Info]\nScriptType: v4.00+\n"
        f"PlayResX: {w}\nPlayResY: {h}\nWrapStyle: 2\nScaledBorderAndShadow: yes\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, "
        "Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        f"Style: Default,{font},{size},&H00FFFFFF,&H00FFFFFF,&H002B1414,&H00000000,"
        "0,0,0,0,100,100,0,0,1,6,8,5,40,40,40,1\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    white = ass_color("#FFFFFF")
    lines = []
    for start, end, words, active, color in events:
        parts = []
        for i, word in enumerate(words):
            safe = word.replace("{", "(").replace("}", ")")
            if i == active:
                parts.append("{\\c%s}%s{\\c%s}" % (ass_color(color), safe, white))
            else:
                parts.append(safe)
        text = " ".join(parts)
        lines.append(
            f"Dialogue: 0,{ass_time(start)},{ass_time(end)},Default,,0,0,0,,"
            "{\\an5\\pos(%d,%d)}%s" % (x, y, text))
    return head + "\n".join(lines) + "\n"


def subtitle_events(beat_words, beat_starts, group=3):
    events, k = [], 0
    for words, t0 in zip(beat_words, beat_starts):
        for g in range(0, len(words), group):
            chunk = words[g:g + group]
            texts = [c[0] for c in chunk]
            nxt = words[g + group][1] if g + group < len(words) else None
            for j, (_, s, e) in enumerate(chunk):
                if j + 1 < len(chunk):
                    end = chunk[j + 1][1]
                else:
                    end = e + 0.10 if nxt is None else min(e + 0.10, nxt)
                end = max(end, s + 0.05)
                events.append((t0 + s, t0 + end, texts, j, PALETTE[k % len(PALETTE)]))
                k += 1
    return events


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("job")
    ap.add_argument("out")
    ap.add_argument("--mock", action="store_true", help="fake voice for offline tests")
    args = ap.parse_args()

    job = json.loads(Path(args.job).read_text(encoding="utf-8"))
    job.setdefault("voice", "en-US-AvaMultilingualNeural")
    job.setdefault("rate", "+5%")
    job.setdefault("font", "Racing Sans One")
    job.setdefault("font_size", 104)
    job.setdefault("sub_y", 1480)
    job.setdefault("width", 1080)
    job.setdefault("height", 1920)
    beats = job["beats"]

    out = Path(args.out)
    work = out.parent / "work"
    work.mkdir(parents=True, exist_ok=True)

    print(f"[1/4] frames ({len(beats)})")
    frames = render_frames(beats, work, job["width"], job["height"])

    print("[2/4] voice")
    clips, beat_words, beat_starts, t = [], [], [], 0.0
    for i, beat in enumerate(beats):
        mp3 = work / f"voice_{i:03d}.mp3"
        text = beat["narration"]
        if args.mock:
            words = tts_mock(text, mp3)
        else:
            words = asyncio.run(tts_edge(text, job["voice"], job["rate"], mp3))
        dur = probe_duration(mp3)
        if not words:
            words = estimate_words(text, dur)
        total = dur + PAD
        clip = work / f"clip_{i:03d}.mp4"
        run(["ffmpeg", "-y", "-v", "error", "-loop", "1", "-framerate", FPS, "-i", frames[i],
             "-i", mp3, "-t", f"{total:.3f}",
             "-vf", f"scale={job['width']}:{job['height']},format=yuv420p",
             "-af", f"apad=pad_dur={PAD}",
             "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-tune", "stillimage",
             "-r", FPS, "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "160k", clip])
        clips.append(clip)
        beat_words.append(words)
        beat_starts.append(t)
        t += total

    print("[3/4] subtitles")
    ass = work / "subs.ass"
    ass.write_text(build_ass(subtitle_events(beat_words, beat_starts), job), encoding="utf-8")

    print("[4/4] assemble")
    listing = work / "list.txt"
    listing.write_text("".join(f"file '{c.name}'\n" for c in clips), encoding="utf-8")
    joined = work / "joined.mp4"
    run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", listing,
         "-c", "copy", joined])
    fonts = Path("fonts")
    vf = f"ass={ass}" + (f":fontsdir={fonts}" if fonts.exists() else "")
    run(["ffmpeg", "-y", "-v", "error", "-i", joined, "-vf", vf,
         "-c:v", "libx264", "-preset", "medium", "-crf", "20", "-pix_fmt", "yuv420p",
         "-c:a", "copy", "-movflags", "+faststart", out])
    print(f"done: {out}  ({t:.1f}s)")


if __name__ == "__main__":
    sys.exit(main())
