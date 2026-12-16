#!/usr/bin/env python3
"""Render a stickman short (1080x1920) from a job file. No JSON2Video needed.

Usage:  python render.py jobs/16.json out/video.mp4 [--mock] [--qa-only]

Job file (JSON):
{
  "id": "16",
  "voice": "en-US-AvaMultilingualNeural", "rate": "+5%",
  "beats": [ {"bg": "#FFD9B0", "html": "<div ...>", "text": "meet under the sea?",
              "narration": "Two crews dug under the sea,"} , ... ],
  "font": "Poppins ExtraBold", "font_italic": true, "font_size": 92, "sub_y": 1480
}
Optional per beat: "emphasis": ["word", ...]  and  "danger": ["word", ...]

Quality check (always run first): the job is refused if a drawing looks broken
(error text, missing parts, text outside the frame). A contact sheet is written to out/preview.png.
--mock : fake voice (tones) so the pipeline can be tested without network.
"""
import argparse
import asyncio
import json
import re
import subprocess
import sys
from pathlib import Path

GREEN = "#39FF14"
RED = "#FF2D2D"
WHITE = "#FFFFFF"
CORE = {GREEN: "#B4FF9E", RED: "#FFA8A2"}
GLOW_WHITE = "#BDEBFF"
PAD = 0.12          # silence added after each narration (seconds)
FPS = 30
MAX_CHARS_LINE = 14  # subtitle group width budget (characters)

NUMWORDS = set("""zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen
fifteen sixteen seventeen eighteen nineteen twenty thirty forty fifty sixty seventy eighty ninety hundred
thousand million billion first second third""".split())
DANGER = set("""crack cracks cracking risk risks danger dangerous wrong never fail fails failed failure mistake
mistakes miss flood floods typhoon typhoons earthquake earthquakes scared lie lies killed kill burnout bad
problem fake lost lose stress heat hot fall collapse disaster crash""".split())
BAD_MARKERS = ("#NAME", "#ERROR", "#REF", "#VALUE", "#N/A", "undefined", "NaN")


def run(cmd):
    subprocess.run([str(c) for c in cmd], check=True)


def probe_duration(path):
    out = subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=nw=1:nk=1", str(path)])
    return float(out.strip())


def norm(w):
    return re.sub(r"[^a-z0-9']", "", w.lower())


# ---------------------------------------------------------------- quality check
QA_JS = """
() => {
  const svg = document.querySelector('svg');
  if (!svg) return {error: 'no svg'};
  const out = {shapes: svg.querySelectorAll('path,circle,rect,ellipse,line,polygon').length,
               stickman: !!svg.querySelector("path[fill='#FFFDF7']"), texts: []};
  svg.querySelectorAll('text').forEach(t => {
    const s = (t.textContent || '').trim();
    if (!s) return;
    const b = t.getBoundingClientRect();
    out.texts.push({s: s.slice(0, 40), l: b.left, r: b.right, t: b.top, b: b.bottom});
  });
  return out;
}
"""


def qa_check(beats, outdir, width, height):
    """Render every beat once; return (problems, frame_paths)."""
    from playwright.sync_api import sync_playwright
    problems, paths = [], []
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": width, "height": height})
        for i, beat in enumerate(beats):
            tag = f"beat {i + 1}"
            html = beat.get("html", "")
            if not html.strip():
                problems.append(f"{tag}: empty drawing")
            for m in BAD_MARKERS:
                if m in html:
                    problems.append(f"{tag}: drawing contains '{m}' (formula error in the Sheet)")
            if len(beat.get("narration", "").split()) > 14:
                problems.append(f"{tag}: narration too long")
            doc = (
                "<!doctype html><html><head><meta charset='utf-8'>"
                "<link href='https://fonts.googleapis.com/css2?family=Caveat:wght@700&display=swap' rel='stylesheet'>"
                f"<style>html,body{{margin:0;padding:0;background:{beat['bg']};}}</style></head>"
                f"<body>{html}</body></html>")
            page.set_content(doc, wait_until="load")
            try:
                page.wait_for_load_state("networkidle", timeout=8000)
                page.evaluate("document.fonts.ready")
            except Exception:
                pass
            page.wait_for_timeout(300)
            info = page.evaluate(QA_JS)
            if info.get("error"):
                problems.append(f"{tag}: {info['error']}")
            else:
                if not info["stickman"]:
                    problems.append(f"{tag}: stickman is missing")
                if info["shapes"] < 12:
                    problems.append(f"{tag}: drawing looks incomplete ({info['shapes']} shapes)")
                for t in info["texts"]:
                    if t["l"] < 9 or t["r"] > width - 9 or t["t"] < 0 or t["b"] > height:
                        problems.append(f"{tag}: text '{t['s']}' goes outside the frame")
            path = outdir / f"frame_{i:03d}.png"
            page.screenshot(path=str(path))
            paths.append(path)
        browser.close()
    return problems, paths


def contact_sheet(paths, out_png, cols=6, tw=216):
    from PIL import Image
    th = int(tw * 16 / 9)
    rows = (len(paths) + cols - 1) // cols
    sheet = Image.new("RGB", (cols * tw, rows * th), "white")
    for k, p in enumerate(paths):
        im = Image.open(p).convert("RGB").resize((tw, th))
        sheet.paste(im, ((k % cols) * tw, (k // cols) * th))
    sheet.save(out_png)


# ---------------------------------------------------------------- voice
def estimate_words(text, dur):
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
    except TypeError:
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


# ---------------------------------------------------------------- subtitles
def ass_time(t):
    cs = int(round(t * 100))
    return f"{cs // 360000}:{(cs // 6000) % 60:02d}:{(cs // 100) % 60:02d}.{cs % 100:02d}"


def ass_color(hexcol):
    r, g, b = int(hexcol[1:3], 16), int(hexcol[3:5], 16), int(hexcol[5:7], 16)
    return f"&H{b:02X}{g:02X}{r:02X}&"


def word_flags(word, beat):
    """(important, danger) for a spoken word."""
    n = norm(word)
    keys = {norm(k) for k in re.split(r"\s+", beat.get("text", "")) if len(norm(k)) >= 3}
    keys |= {norm(k) for k in beat.get("emphasis", [])}
    danger_extra = {norm(k) for k in beat.get("danger", [])}
    red = n in DANGER or n in danger_extra
    imp = red or n in keys or n in NUMWORDS or any(ch.isdigit() for ch in n)
    return imp, red


def group_words(words, max_words=3):
    """Split a beat's words into on-screen groups (width budget in characters)."""
    groups, cur, chars = [], [], 0
    for w in words:
        add = len(w[0]) + (1 if cur else 0)
        if cur and (len(cur) >= max_words or chars + add > MAX_CHARS_LINE):
            groups.append(cur)
            cur, chars = [], 0
            add = len(w[0])
        cur.append(w)
        chars += add
    if cur:
        groups.append(cur)
    return groups


def subtitle_events(beats, beat_words, beat_starts):
    events = []
    for beat, words, t0 in zip(beats, beat_words, beat_starts):
        flat = 0
        groups = group_words(words)
        for gi, chunk in enumerate(groups):
            texts = [c[0] for c in chunk]
            flags = [word_flags(c[0], beat) for c in chunk]
            nxt = groups[gi + 1][0][1] if gi + 1 < len(groups) else None
            for j, (_, s, e) in enumerate(chunk):
                if j + 1 < len(chunk):
                    end = chunk[j + 1][1]
                else:
                    end = e + 0.10 if nxt is None else min(e + 0.10, nxt)
                end = max(end, s + 0.05)
                events.append((t0 + s, t0 + end, texts, flags, j))
            flat += len(chunk)
    return events


POP = "\\fscx100\\fscy100\\t(0,90,\\fscx122\\fscy122)\\t(90,200,\\fscx108\\fscy108)"
RESET = "{\\fscx100\\fscy100}"


def esc(w):
    return w.replace("{", "(").replace("}", ")")


def line_text(words, flags, active, layer, neon_style):
    parts = []
    for i, w in enumerate(words):
        imp, red = flags[i]
        hl = i == active and imp
        neon = (RED if red else GREEN)
        pop = POP if i == active else ""
        if layer == "dark":
            tag = "{\\1c&H141414&%s}" % pop
        elif layer == "core":
            if hl:   # bright hot centre of the neon letters
                tag = "{\\1c%s\\1a&H40&\\bord0\\blur2.2%s}" % (ass_color(CORE[neon]), pop)
            else:
                tag = "{\\1a&HFF&\\bord0%s}" % pop
        elif hl and neon_style == "tube":
            # pale tinted letters with a saturated neon rim: tube look, no halo
            tag = "{\\1c%s\\1a&H00&\\bord5\\3c%s\\blur0.9%s}" % (ass_color(CORE[neon]), ass_color(neon), pop)
        elif hl:
            tag = "{\\1c%s\\1a&H00&\\bord3\\3c%s\\blur0.8%s}" % (ass_color(neon), ass_color(neon), pop)
        else:
            tag = "{\\1c&HFFFFFF&\\1a&H00&\\bord0\\blur0%s}" % pop
        parts.append(tag + esc(w) + RESET)
    return " ".join(parts)


def build_ass(events, job):
    w, h = job["width"], job["height"]
    font, size = job["font"], job["font_size"]
    italic = -1 if job.get("font_italic", True) else 0
    x, y = w // 2, job["sub_y"]
    neon_style = job.get("neon_style", "tube")
    head = (
        "[Script Info]\nScriptType: v4.00+\n"
        f"PlayResX: {w}\nPlayResY: {h}\nWrapStyle: 2\nScaledBorderAndShadow: yes\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, "
        "Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        f"Style: Dark,{font},{size},&H00141414,&H00141414,&H00141414,&H00000000,"
        f"0,{italic},0,0,100,100,0,0,1,9,0,5,40,40,40,1\n"
        f"Style: Default,{font},{size},&H00FFFFFF,&H00FFFFFF,&H00FFFFFF,&H00000000,"
        f"0,{italic},0,0,100,100,0,0,1,0,0,5,40,40,40,1\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    lines = []
    for start, end, words, flags, active in events:
        a, b = ass_time(start), ass_time(end)
        lines.append(f"Dialogue: 0,{a},{b},Dark,,0,0,0,,"
                     "{\\an5\\pos(%d,%d)}%s" % (x, y, line_text(words, flags, active, "dark", neon_style)))
        lines.append(f"Dialogue: 1,{a},{b},Default,,0,0,0,,"
                     "{\\an5\\pos(%d,%d)}%s" % (x, y, line_text(words, flags, active, "main", neon_style)))
        if neon_style != "tube":
            lines.append(f"Dialogue: 2,{a},{b},Default,,0,0,0,,"
                         "{\\an5\\pos(%d,%d)}%s" % (x, y, line_text(words, flags, active, "core", neon_style)))
    return head + "\n".join(lines) + "\n"


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("job")
    ap.add_argument("out")
    ap.add_argument("--mock", action="store_true", help="fake voice for offline tests")
    ap.add_argument("--qa-only", action="store_true", help="only run the quality check")
    args = ap.parse_args()

    job = json.loads(Path(args.job).read_text(encoding="utf-8"))
    job.setdefault("voice", "en-US-AvaMultilingualNeural")
    job.setdefault("rate", "+5%")
    job.setdefault("font", "Montserrat ExtraBold")
    job.setdefault("font_italic", True)
    job.setdefault("font_size", 108)
    job.setdefault("sub_y", 1480)
    job.setdefault("width", 1080)
    job.setdefault("height", 1920)
    beats = job["beats"]

    out = Path(args.out)
    work = out.parent / "work"
    work.mkdir(parents=True, exist_ok=True)

    print(f"[1/5] quality check + frames ({len(beats)})")
    problems, frames = qa_check(beats, work, job["width"], job["height"])
    contact_sheet(frames, out.parent / "preview.png")
    if problems:
        print("QUALITY CHECK FAILED:")
        for p in problems:
            print("  -", p)
        sys.exit(2)
    print("quality check OK")
    if args.qa_only:
        return

    print("[2/5] voice")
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

    print("[3/5] subtitles")
    ass = work / "subs.ass"
    ass.write_text(build_ass(subtitle_events(beats, beat_words, beat_starts), job), encoding="utf-8")

    print("[4/5] assemble")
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
    print(f"[5/5] done: {out}  ({t:.1f}s)")


if __name__ == "__main__":
    sys.exit(main())
