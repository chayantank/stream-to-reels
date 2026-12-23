"""Render and check reels from the plan.json that Claude writes (format: SKILL.md).

Positions are in 1080p pixels whatever the source size is. Times are seconds in the stream.
"""
import json
import platform
import re
import shutil
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

import speech
from scout import ROOT, WAITS, Progress, ffmpeg, say, seconds, video_id, youtube

LOGOS = [ROOT / "logos" / "left.png", ROOT / "logos" / "right.png"]  # optional, in the top corners
ENCODER = "h264_videotoolbox" if platform.system() == "Darwin" else "libx264"
FAST = ["-preset", "veryfast"] if ENCODER == "libx264" else []
W, H = 1080, 1920
ZOOM, ZOOM_S = 0.22, 1.6
CROP, WIDE = 608, 736  # source pixels of game width shown: normally, and in "wide" moments
HOOK_Y, WORD_Y = 330, 560
LOGO_H, LOGO_X, LOGO_Y = 150, 40, 60  # above the hook banner
BUBBLE, RING, BUBBLE_X, BUBBLE_Y = 360, 5, 690, 1390  # low and right; the apps' buttons may overlap its edge
# Streams fall almost silent between lines: lift the quiet parts a lot and the voice a little.
# Not loudnorm: on one pass it keeps changing the gain, which sounds like the audio dropping out.
LEVEL = "compand=attacks=0.02:decays=0.4:points=-90/-70|-75/-45|-62/-31|-50/-26|-38/-21|-25/-15|-10/-9|0/-6:volume=-40:delay=0.02"
YELLOW = r"{\c&H00E5FF&\fscx112\fscy112}"
HEADER = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {W}
PlayResY: {H}
WrapStyle: 0

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Word,Arial Black,78,&H00FFFFFF,&H00FFFFFF,&H00000000,&H96000000,0,0,0,0,100,100,0,0,1,8,3,5,70,70,0,1
Style: Hook,Arial Black,84,&H00000000,&H00000000,&H00FFFFFF,&H00FFFFFF,0,0,0,0,100,100,0,0,3,18,0,5,90,90,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""


def _clean(text: str) -> str:
    # braces and line breaks would be read as subtitle commands
    return " ".join(text.replace("{", "(").replace("}", ")").replace("\\", "/").split())


def _ts(t: float) -> str:
    cs = round(max(t, 0) * 100)
    return f"{cs // 360000}:{cs // 6000 % 60:02d}:{cs // 100 % 60:02d}.{cs % 100:02d}"


def to_output(t: float, segments: list) -> float | None:
    # Input: source second. Output: second in the finished reel, None if it was cut out.
    done = 0.0
    for s, e in segments:
        if s <= t < e:
            return done + t - s
        done += e - s
    return next((sum(b - a for a, b in segments[:i + 1]) for i, (_, e) in enumerate(segments) if t == e), None)


def map_words(words: list, segments: list) -> list[tuple[str, float, float]]:
    # Output: words that survive the cuts, in reel time. A word is kept where its start falls.
    out, done = [], 0.0
    for s, e in segments:
        out += [(_clean(w), done + a - s, done + min(b, e) - s) for w, a, b in words if s <= a < e - 0.2 and _clean(w)]  # less would only flash
        done += e - s
    return out


LEADS = {"the", "a", "an", "of", "to", "in", "on", "at", "my", "your", "and", "is", "for", "with", "i"}  # belong to the word after them
HELPERS = {"diya", "di", "diye", "gaya", "gayi", "gaye", "liya", "li", "raha", "rahi", "rahe", "hai", "hain", "tha", "thi", "hoon", "ka", "ki", "ke", "ko", "mein", "se", "pe", "hi"}  # belong to the word before


def chunk(words: list, longest: int = 20, most: int = 4, gap: float = 0.6, cuts: list = ()) -> list[list]:
    # Logic: a caption is a piece of a phrase: it ends at . ? ! or , at a pause, at a cut in the video, or when it is full.
    # A piece too short to read (under 0.7 s, or one small word) joins its neighbour in the same breath.
    def size(ws):
        return len(" ".join(w[0] for w in ws))

    def apart(a, b):
        pause = 1.5 if a[0].lower() in LEADS | {"i", "just"} else gap  # "I ... knew it" is one sentence, also after a breath
        return b[1] - a[2] >= pause or any(a[1] < c <= b[1] + 1e-6 for c in cuts)
    phrases: list[list] = []
    for w in words:
        if phrases and not apart(phrases[-1][-1], w) and not re.search(r"[.?!,]$", phrases[-1][-1][0]):
            phrases[-1].append(w)
        else:
            phrases.append([w])
    for i in range(len(phrases) - 1, 0, -1):  # the last word of a sentence does not stand alone after a breath
        a, b = phrases[i - 1][-1], phrases[i][0]
        if len(phrases[i]) == 1 and not re.search(r"[.?!,]$", a[0]) and b[1] - a[2] < 1.2 and not any(a[1] < c <= b[1] + 1e-6 for c in cuts):
            phrases[i - 1] += phrases.pop(i)
    out: list[list] = []
    for ph in phrases:  # the split with the most even pieces, so no word is left over at the end
        best = [(0, [])] + [(float("inf"), [])] * len(ph)
        for b in range(1, len(ph) + 1):
            for a in range(max(0, b - most), b):
                n = size(ph[a:b])
                cost = best[a][0] + max(longest - n, 0) ** 2 + (1e6 if n > longest + 2 else 0)
                cost += 400 * (b < len(ph) and (ph[b - 1][0].lower() in LEADS or re.sub(r"\W", "", ph[b][0].lower()) in HELPERS - LEADS)) + 150 * (b - a == 1 < len(ph))
                if cost < best[b][0]:
                    best[b] = (cost, [*best[a][1], ph[a:b]])
        out += best[-1][1]
    i = 0
    while i < len(out):
        ch, nxt = out[i], out[i + 1] if i + 1 < len(out) else None
        shown = (nxt[0][1] if nxt and not apart(ch[-1], nxt[0]) else ch[-1][2] + 0.35) - ch[0][1]
        if shown < 0.7 or (len(ch) == 1 and len(ch[0][0]) < 4):
            new = i and re.search(r"[.?!,]$", out[i - 1][-1][0])  # a new sentence or phrase rather joins what follows
            for a, b in ((i, i + 1), (i - 1, i)) if new else ((i - 1, i), (i, i + 1)):
                if a >= 0 and b < len(out) and not apart(out[a][-1], out[b][0]) and size([*out[a], *out[b]]) <= longest + 6:
                    out[a:b + 1] = [[*out[a], *out[b]]]
                    i = max(a - 1, 0)
                    break
            else:
                i += 1
        else:
            i += 1
    return out


def ass_text(words: list, hook: str, notes: list = (), hook_s: float = 3.0, cuts: list = (), length: float = float("inf")) -> str:
    # Output: ASS file text: the hook banner and notes first, then captions with the spoken word in yellow.
    banners = [(0, hook_s, hook)]
    for a, b, text in sorted(notes):  # one banner at a time: a later one waits for the one before
        late = max(0, banners[-1][1] - a)  # it keeps its full time on screen
        banners.append((a + late, b + late, text))
    lines = []
    for n, (a, b, text) in enumerate(banners):
        fade = "" if n == len(banners) - 1 and b >= length - 0.5 else "\\fad(0,150)"  # the ending stays up to the last frame
        b = b if fade else b + 1
        text = _clean(text)
        if len(text) > 22:  # two lines: break after a sentence rather than in the middle of one
            text = re.sub(r"([.?!]) ", r"\1\\N", text, count=1)
        lines.append(f"Dialogue: 1,{_ts(a)},{_ts(b)},Hook,,0,0,0,,{{\\pos({W // 2},{HOOK_Y}){fade}}}{text}")
    chunks = chunk(words, cuts=cuts)
    for n, ch in enumerate(chunks):
        nxt = chunks[n + 1][0][1] if n + 1 < len(chunks) else float("inf")
        cut = min((c for c in cuts if c > ch[-1][1] + 0.01), default=float("inf"))
        stop = min(max(ch[-1][2] + 0.35, ch[0][1] + 0.7), nxt, max(cut, ch[-1][2]))
        shown = ch[0][1]
        for i in range(len(ch)):
            a, end = shown, ch[i + 1][1] if i + 1 < len(ch) else stop
            if end - a < 0.12 and i + 1 < len(ch):  # a lone short word ("a", "main") lights up a little longer than it is said
                if a < ch[i][1] - 0.01 or ch[i + 1][2] - a < 0.24:  # in a run of quick words it would only flicker: they light as one
                    continue
                end = a + 0.12
            if end <= a:
                continue
            shown = end
            text = " ".join(f"{YELLOW}{w}{{\\r}}" if j == i else w for j, (w, _, _) in enumerate(ch))
            lines.append(f"Dialogue: 0,{_ts(a)},{_ts(end)},Word,,0,0,0,,{{\\pos({W // 2},{WORD_Y})}}{text}")
    return HEADER + "\n".join(lines) + "\n"


def zoom_expr(times: list[float]) -> str:
    # Output: ffmpeg expression in t: 1, jumping to 1+ZOOM at each time and easing back over ZOOM_S.
    return "1" + "".join(f"+{ZOOM}*between(t,{t:.2f},{t + ZOOM_S:.2f})*(1-(t-{t:.2f})/{ZOOM_S})" for t in times)


def loudness(inputs: list, n: int) -> float:
    # Output: loudness (LUFS) of the joined segments after LEVEL, so one fixed gain can bring a reel to -14.
    g = "".join(f"[{i}:a]" for i in range(n)) + f"concat=n={n}:v=0:a=1,{LEVEL},ebur128[o]"
    log = ffmpeg(*inputs, "-filter_complex", g, "-map", "[o]", "-f", "null", "-").stderr.decode("utf-8", "replace")
    return float(re.findall(r"I:\s+(-?[\d.]+) LUFS", log)[-1])


def all_segments(clip: dict) -> list:
    # Output: what plays, in order: the teaser (if any), then the story.
    return [clip["teaser"], *clip["segments"]] if clip.get("teaser") else clip["segments"]


def banners(clip: dict) -> list[tuple]:
    # Output: notes in reel time. They belong to the story, never to the teaser, which may show the same seconds.
    lead = clip["teaser"][1] - clip["teaser"][0] if clip.get("teaser") else 0
    back = [(lead, lead + 1.3, clip.get("rewind", "Moments earlier..."))] if lead else []
    end = lead + sum(e - s for s, e in clip["segments"])
    out = [(lead + to_output(a, clip["segments"]), lead + to_output(b, clip["segments"]), x) for a, b, x in clip.get("notes", [])]
    return back + [(a, min(max(b, a + 2, a + len(x) / 15), end), x) for a, b, x in out]  # long enough to read


def gamma_for(src: Path, segments: list) -> float:
    # Output: brightness lift that brings the game to a level that is readable on a phone: 1 = left alone, up to 1.6 at night.
    view = "fps=1,crop=iw*0.4:ih*0.6:iw*0.3:ih*0.2,scale=32:18,format=gray"
    raw = b"".join(ffmpeg("-ss", f"{s:.3f}", "-t", f"{e - s:.3f}", "-i", src, "-an", "-vf", view, "-f", "rawvideo", "-").stdout
                   for s, e in segments)
    x = np.frombuffer(raw, np.uint8) / 255
    return next((g for g in (1.0, 1.1, 1.2, 1.3, 1.4, 1.5) if len(x) and (x ** (1 / g)).mean() * 255 >= 100), 1.6)


def dark_edges(src: Path, segments: list, edge: float = 0.5, rate: int = 30) -> list[list]:
    # Output: the segments without the black frames of a fade that lands on a cut (the game fades out, the next shot is bright).
    def light(a: float) -> np.ndarray:
        raw = ffmpeg("-ss", f"{a:.3f}", "-t", f"{edge:.3f}", "-i", src, "-an", "-vf", f"fps={rate},scale=32:18,format=gray", "-f", "rawvideo", "-").stdout
        return np.frombuffer(raw, np.uint8)[:len(raw) // 576 * 576].reshape(-1, 576).mean(1)
    out = []
    for s, e in segments:
        try:
            dark = light(s) < 8, light(max(s, e - edge))[::-1] < 8  # night scenes stay far above this
        except RuntimeError:  # an unreadable source fails at the render with its own message
            return segments
        n, m = (int(np.argmin(d)) if not d.all() else len(d) for d in dark)
        out.append([round(s + n / rate, 3), round(e - m / rate, 3)] if e - s - (n + m) / rate > 1 else [s, e])
    return out


def bars(src: Path, segments: list, rate: int = 5) -> list[list]:
    # Output: [start, end, share of the height] in reel time where the game shows black film bars above and below (cutscenes).
    out, done = [], 0.0
    for s, e in segments:
        raw = ffmpeg("-ss", f"{s:.3f}", "-t", f"{e - s:.3f}", "-i", src, "-an", "-vf", f"fps={rate},crop=iw/2:ih:iw/4:0,scale=16:180,format=gray",
                     "-f", "rawvideo", "-").stdout
        rows = np.frombuffer(raw, np.uint8)[:len(raw) // 2880 * 2880].reshape(-1, 180, 16).max(2)
        for i, r in enumerate(rows):
            lit = np.flatnonzero(r > 22)
            bar = min(lit[0], 179 - lit[-1]) / 180 if len(lit) and r[60:120].max() > 35 else 0
            a, b = done + i / rate, min(done + (i + 1) / rate, done + e - s)
            if not 0.03 < bar < 0.16:
                continue
            if out and abs(out[-1][1] - a) < 0.3 and out[-1][1] > done:  # they slide in and out: one piece, as high as they get
                out[-1][1:] = [b, max(bar, out[-1][2])]
            else:
                out.append([a, b, bar])
        done += e - s
    return [x for x in out if x[1] - x[0] > 0.15]


def empty_spans(clip: dict, longest: float = 8) -> list[str]:
    # Output: stretches with no caption and no banner: usually dead time that should be cut.
    segs = all_segments(clip)
    busy = sorted([(a, b) for _, a, b in map_words(clip["words"], segs)] + [(a, b) for a, b, _ in banners(clip)])
    out, t = [], segs[0][1] - segs[0][0] if clip.get("teaser") else 3.0
    for a, b in [*busy, (sum(e - s for s, e in segs),) * 2]:
        if a - t > longest:
            out.append(f"{t:.0f}-{a:.0f}")
        t = max(t, b)
    return out


def overlaps(spans: list, segments: list) -> list[tuple[float, float]]:
    # Output: where source spans are on screen, in reel time: one piece per segment they touch.
    out, done = [], 0.0
    for s, e in segments:
        out += [(done + max(a, s) - s, done + min(b, e) - s) for a, b in spans if max(a, s) < min(b, e)]
        done += e - s
    return out


def part_file(folder: Path, seg: list) -> Path:
    return folder / f"{seg[0]:.2f}-{seg[1]:.2f}.mp4"


def fetch_part(link: str, audio: Path, seg: list, out: Path) -> None:
    # Logic: save one segment of the stream; a dropped connection still ends "fine", so count the frames before keeping it.
    s, e = seg
    cut = ["-ss", f"{s:.3f}", "-t", f"{e - s:.3f}"]
    tmp = out.with_suffix(".part.mp4")
    ffmpeg("-y", "-loglevel", "error", "-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "4", "-rw_timeout", "30000000", *cut, "-i", link, *cut, "-i", audio,
           "-map", "0:v", "-map", "1:a", "-r", "30", "-c:v", ENCODER, "-b:v", "30M", *FAST, "-c:a", "aac", "-b:a", "192k", tmp)
    log = ffmpeg("-stats", "-i", tmp, "-map", "0:v?", "-c", "copy", "-f", "null", "-").stderr.decode("utf-8", "replace")
    frames = int((re.findall(r"frame=\s*(\d+)", log) or [0])[-1])
    if frames < (e - s) * 30 - 4:
        tmp.unlink()
        raise RuntimeError(f"only {frames / 30:.1f}s of {s}-{e} arrived")
    tmp.replace(out)


def from_a_longer_piece(out: Path, seg: list) -> bool:
    # Logic: a corrected reel is often the old one made shorter; what is already on disk need not come from YouTube again.
    for old in out.parent.glob("*.mp4"):
        if m := re.fullmatch(r"([\d.]+)-([\d.]+)", old.stem):
            if float(m[1]) <= seg[0] + 0.01 and seg[1] <= float(m[2]) + 0.01:
                tmp = out.with_suffix(".part.mp4")
                ffmpeg("-y", "-loglevel", "error", "-ss", f"{max(seg[0] - float(m[1]), 0):.3f}", "-t", f"{seg[1] - seg[0]:.3f}", "-i", old,
                       "-r", "30", "-c:v", ENCODER, "-b:v", "30M", *FAST, "-c:a", "aac", "-b:a", "192k", tmp)
                tmp.replace(out)
                return True
    return False


def fetch(url: str, audio: Path, segs: list, folder: Path) -> dict[Path, str]:
    # Output: {file: reason} for segments that could not be fetched. Logic: 1440p, only the seconds used, one link for all.
    folder.mkdir(parents=True, exist_ok=True)
    todo = {p: s for s in segs if not (p := part_file(folder, s)).exists() and not from_a_longer_piece(p, s)}
    if not todo:
        return {}
    need = sum(e - s for s, e in todo.values()) * 4e6 + 1e9
    for old in folder.parent.parent.glob("*/parts"):  # pieces of other streams can be fetched again
        if shutil.disk_usage(folder).free < need and old != folder:
            shutil.rmtree(old)
    if shutil.disk_usage(folder).free < need:
        raise RuntimeError(f"not enough disk space: {need / 1e9:.0f} GB free is needed\n"
                           "NEXT: stop. Tell the user to free space and send the same link again; the choices are saved.")
    url = f"https://www.youtube.com/watch?v={video_id(url)}"  # never pass text from a file to yt-dlp: it could be an option
    bar = Progress("1440p", sum(e - s for s, e in todo.values()))
    for wait in (*WAITS, None):
        link = youtube("-g", "-S", "res:1440,fps,br", "-f", "bv*[protocol=https]/bv*", url).split()[0]
        time.sleep(6)  # YouTube refuses a new link (403) for the first seconds; asking for another one starts that wait again
        failed = {}

        def one(job, link=link, failed=failed):
            try:
                fetch_part(link, audio, job[1], job[0])
                bar.add(job[1][1] - job[1][0])
            except RuntimeError as e:
                failed[job[0]] = str(e).replace(link, "the stream")
        with ThreadPoolExecutor(3) as pool:
            list(pool.map(one, todo.items()))
        if not failed or wait is None:
            return failed
        say(f"  {len(failed)} of {len(todo)} pieces did not arrive. Trying those again in {wait}s")
        time.sleep(wait)
        todo = {p: todo[p] for p in failed}


def render_reel(src: Path, clip: dict, cam: list | None, out: Path, parts: Path | None) -> Path:
    # Input: clip["words"] = timed caption words; parts = folder with the fetched segments, None to cut them from src.
    # Logic: cut and join the segments, fill the frame with the game, float a round facecam over it, burn captions, level the sound.
    src, out = Path(src).resolve(), Path(out).resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    segs = all_segments(clip)
    inputs = [x for s, e in segs for x in (["-i", part_file(parts, [s, e]).resolve()] if parts
                                           else ["-ss", f"{s:.3f}", "-t", f"{e - s:.3f}", "-i", src])]
    power = 1 / float(clip.get("gamma") or gamma_for(src, segs))
    lift = f"lutyuv=y='16+219*pow(clip((val-16)/219,0,1),{power:.3f})',eq=saturation=1.12"  # black stays black, eq=gamma would make it grey
    ass = out.parent / "captions" / f"{out.stem}.ass"  # kept out of the way: only the mp4 is for watching
    ass.parent.mkdir(exist_ok=True)
    ass.write_text(ass_text(map_words(clip["words"], segs), clip["hook"],
                            banners(clip), segs[0][1] - segs[0][0] if clip.get("teaser") else 3.0,
                            [sum(e - s for s, e in segs[:i]) for i in range(1, len(segs))], sum(e - s for s, e in segs)), encoding="utf-8")
    gx = min(max(int(clip.get("game_x", (1920 - CROP) // 2)), 0), 1920 - CROP) - (WIDE - CROP) // 2
    z = zoom_expr([t for t in (to_output(t, segs) for t in clip.get("zooms", [])) if t is not None])
    z += "".join(f"-{1 - CROP / WIDE:.4f}*between(t,{a:.2f},{b:.2f})" for a, b in overlaps(clip.get("wide", []), segs))
    z += "".join(f"+{1 / (1 - 2 * b) - 1:.4f}*between(t,{s:.2f},{e:.2f})" for s, e, b in bars(src, segs))
    side = "".join(f"if(between(t,{a:.3f},{b:.3f}),{min(max(x, 0), 1920 - CROP) - (WIDE - CROP) // 2},"
                   for s, e, x in clip.get("pan", []) for a, b in overlaps([(s, e)], segs))
    gx = f"min(max({side}{gx}{')' * side.count('if(')},0),{1920 - WIDE})"
    g = ""
    for i, (s, e) in enumerate(segs):
        # both exactly as long as planned: a frame too many per cut would push the sound out of sync
        g += (f"[{i}:v]fps=30,setpts=PTS-STARTPTS,tpad=stop_mode=clone:stop=5,trim=end_frame={round((e - s) * 30)}[v{i}];"
              f"[{i}:a]asetpts=PTS-STARTPTS,apad,atrim=end={e - s:.4f},afade=t=in:d=0.008,afade=t=out:st={e - s - 0.008:.3f}:d=0.008[a{i}];")
    gain = -14 - loudness(inputs, len(segs))
    g += "".join(f"[v{i}][a{i}]" for i in range(len(segs))) + f"concat=n={len(segs)}:v=1:a=1[v][a];"
    if full := "+".join(f"between(t,{a:.3f},{b:.3f})" for a, b in overlaps(clip.get("full", []), segs)):
        g += "[v]split[v][f0];"
    g += "[v]split=2[g0][c0];" if cam else "[v]null[g0];"
    g += (f"color=black:s={W}x{H}:r=30[bg];"
          f"[g0]crop=ih*{WIDE}/1080:ih:'ih*{gx}/1080':0,{lift},scale=w='2*trunc({H * WIDE / 1080:.1f}*({z})/2)':h='2*trunc({H}*({z})/2)':eval=frame:flags=lanczos[g1];"
          "[bg][g1]overlay=x='(W-w)/2':y='(H-h)/2':eval=frame:shortest=1[game];")
    if full:  # the whole screen, for a result that fills it, over a blurred copy of itself
        g += (f"[f0]split[f1][f2];[f1]crop='2*trunc(ih*9/32)':ih,scale=108:192,boxblur=6,scale={W}:{H},eq=brightness=-0.1,setsar=1[f3];"
              f"[f2]scale={W}:-2:flags=lanczos,setsar=1[f4];[f3][f4]overlay=0:(H-h)/2[f5];[game][f5]overlay=0:0:enable='{full}'[game];")
    if cam:
        x, y, size, glow = [*cam, 1.15][:4]
        for name, d in (("m", BUBBLE), ("r", BUBBLE + 2 * RING)):
            g += f"color=black:s={d}x{d}:r=30:d=0.1,format=gray,geq=lum='clip(({d / 2}-hypot(X-{d / 2 - .5},Y-{d / 2 - .5}))*255,0,255)'[{name}];"
        g += (f"[c0]crop=ih*{size}/1080:ih*{size}/1080:ih*{x}/1080:ih*{y}/1080,scale={BUBBLE}:{BUBBLE}:flags=lanczos,setsar=1,eq=gamma={glow}[c1];[c1][m]alphamerge[cam];"
              f"color=0x3A3A3A:s={BUBBLE + 2 * RING}x{BUBBLE + 2 * RING}:r=30:d=0.1[w];[w][r]alphamerge[ring];"
              f"[game]setsar=1[g2];[g2][ring]overlay={BUBBLE_X - RING}:{BUBBLE_Y - RING}[g3];[g3][cam]overlay={BUBBLE_X}:{BUBBLE_Y}[full];")
    else:
        g += "[game]setsar=1[full];"
    for i, logo in enumerate(x for x in LOGOS if x.exists()):
        inputs += ["-i", logo]
        x = LOGO_X if logo == LOGOS[0] else f"W-w-{LOGO_X}"
        g += f"[{len(segs) + i}:v]scale=-2:{LOGO_H}:flags=lanczos[l{i}];[full][l{i}]overlay={x}:{LOGO_Y}[full];"
    g += f"[full]subtitles={ass.name},format=yuv420p[vo];[a]{LEVEL},volume={gain:.2f}dB,alimiter=limit=0.7:level=0,aresample=48000[ao]"
    rate = ["-b:v", "16M"] if ENCODER != "libx264" else ["-crf", "18", *FAST]
    tmp = out.with_suffix(".part.mp4")  # a failed render must not destroy the last good reel
    ffmpeg("-y", "-loglevel", "error", *inputs, "-filter_complex", g, "-map", "[vo]", "-map", "[ao]", "-c:v", ENCODER, *rate,
           "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart",
           "-map_metadata", "-1", "-map_chapters", "-1", tmp, cwd=ass.parent)  # a recording can carry its title or where it was made
    tmp.replace(out)
    return out


def repair(clip: dict) -> list[str]:
    # Logic: fix small slips in place, so a plan never comes back for another round. Output: what was changed.
    fixed, story, segs = [], clip["segments"], all_segments(clip)
    notes = []
    for a, b, text in clip.get("notes", []):
        s, e = max(story, key=lambda g: min(b, g[1]) - max(a, g[0]))
        if [max(a, s), min(b, e)] != [a, b]:
            fixed.append(f"note {text!r} " + ("moved inside its segment" if min(b, e) - max(a, s) > 0.5 else "dropped: not on screen"))
        if min(b, e) - max(a, s) > 0.5:
            notes.append([max(a, s), min(b, e), text])
    far = [[s, e] for s, e, x in clip.get("pan", []) if x > 1920 - CROP - (WIDE - CROP) // 2]  # only the wide view reaches the edge
    wide = [w for w in clip.get("wide", []) + far if overlaps([w], segs)]
    clip.update(notes=notes, wide=wide)
    return fixed


def square(cam: list) -> list:
    # Output: [left, top, size, gamma] with the square pushed back inside the picture.
    x, y, size, *glow = [float(v) for v in cam]
    size = min(int(size), 1080)
    return [min(max(int(x), 0), 1920 - size), min(max(int(y), 0), 1080 - size), size, *glow]


def check(clip: dict) -> str:
    # Output: why this clip cannot be rendered, "" if it can.
    if lost := [k for k in ("id", "hook", "segments") if not clip.get(k)]:
        return f"missing {', '.join(lost)}"
    try:  # a wrong type costs this clip only, and is named
        for key in ("segments", "wide", "full"):
            clip[key] = [[float(s), float(e)] for s, e in clip.get(key) or []]
        key = "teaser"
        if clip.get(key):
            s, e = clip[key]
            clip[key] = [float(s), float(e)]
        key = "pan"
        clip[key] = [[float(a), float(b), int(x)] for a, b, x in clip.get(key) or []]
        key = "cam"
        if clip.get(key):
            clip[key] = square(clip[key])
        key = "notes"
        clip[key] = [[float(a), float(b), str(x)] for a, b, x in clip.get(key) or []]
        key = "zooms"
        clip[key] = [float(z) for z in clip.get(key) or []]
        for key in ("game_x", "gamma"):
            if clip.get(key) is None:
                clip.pop(key, None)
            else:
                clip[key] = float(clip[key])
        clip.update({k: str(clip[k]) for k in ("id", "hook", "rewind") if clip.get(k) is not None})
        if clip.get("rewind", "") is None:
            del clip["rewind"]
    except (TypeError, ValueError):
        return f"{key} is not written as in the plan format: {clip.get(key)}"
    if not re.fullmatch(r"[\w-]+", clip["id"]):
        return "id may only use letters, digits, - and _"
    segs = all_segments(clip)
    if back := [[s, e] for s, e in segs if e <= s]:
        return f"{back[0]} ends before it starts"
    length = sum(e - s for s, e in segs)
    if not 8 <= length <= 175:  # Instagram does not recommend reels over 3 minutes
        return f"{length:.0f}s long, want 8-175"
    return ""


def check_plan(plan: dict) -> None:
    # Logic: problems that concern every clip stop the run; the camera square is pushed back inside the picture.
    if lost := [k for k in ("src", "cam", "clips") if k not in plan]:
        raise RuntimeError(f"plan.json: missing {', '.join(lost)}\nNEXT: add it and run again.")
    if plan.get("url") and video_id(plan["url"]) not in plan["src"]:
        raise RuntimeError("plan.json: src and url are different videos\nNEXT: copy both from script.txt and run again.")
    ids = [c.get("id") for c in plan["clips"]]
    if len(set(ids)) < len(ids):
        raise RuntimeError("plan.json: two clips share an id\nNEXT: rename one and run again.")
    if not plan["clips"]:
        raise RuntimeError("plan.json: no clips\nNEXT: add them, or tell the user that no moment was good enough.")
    try:
        plan["cam"] = square(plan["cam"]) if plan["cam"] else None
    except (TypeError, ValueError):
        raise RuntimeError("plan.json: cam must be [left, top, size, gamma] or null\nNEXT: correct it and run again.") from None
    try:
        plan["lines"] = {str(float(k)): v for k, v in plan.get("lines", {}).items()}
    except (AttributeError, ValueError) as e:
        raise RuntimeError(f"plan.json: lines must be {{\"second\": \"text\"}} with the bare second as key ({e})\nNEXT: correct it and run again.") from None


def recipe(clip: dict, plan: dict) -> str:
    # Output: everything in the plan that decides how this reel looks, to notice a correction that was never rendered.
    try:
        spans = [(float(s), float(e)) for s, e in all_segments(clip)]
    except (KeyError, TypeError, ValueError):
        return ""  # check() will say what is wrong
    lines = {k: v for k, v in plan["lines"].items() if any(s - 15 < float(k) < e + 2 for s, e in spans)}
    return json.dumps([{k: v for k, v in clip.items() if k not in ("title", "caption")}, plan["cam"], lines], sort_keys=True, ensure_ascii=False)


def finished(clip: dict, folder: Path, want: str) -> bool:
    made = folder / "captions" / f"{clip.get('id')}.json"
    return (folder / f"{clip.get('id')}.mp4").exists() and (not made.exists() or made.read_text(encoding="utf-8") == want)


def render_plan(path: Path, only: list[str] = (), missing: bool = False) -> list[str]:
    # Input: plan.json; only = clip ids, missing = just the clips without an mp4. Output: one line of checks per reel.
    # Logic: the mp4s land next to the plan. A clip that fails never stops the others.
    path = Path(path).resolve()
    if not path.exists():
        raise RuntimeError(f"{path.name} does not exist\nNEXT: write it, then run this again.")
    try:
        plan = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as e:
        raise RuntimeError(f"plan.json is not valid JSON: {e}\nNEXT: fix that spot and run again.") from None
    check_plan(plan)
    for c in [c for c in plan["clips"] if c.get("drop") and (path.parent / f"{c.get('id')}.mp4").exists()]:
        (path.parent / "left-out").mkdir(exist_ok=True)  # so the folder holds only reels worth posting
        (path.parent / f"{c['id']}.mp4").replace(path.parent / "left-out" / f"{c['id']}.mp4")
    plan["clips"] = [c for c in plan["clips"] if not c.get("drop")]
    if unknown := set(only) - {c["id"] for c in plan["clips"]}:
        raise RuntimeError(f"no such clip: {', '.join(sorted(unknown))}\nNEXT: use the ids in plan.json.")
    src, clips, lines, failed = ROOT / plan["src"], [], [], {}
    if not src.is_file():
        raise RuntimeError(f"{plan['src']} does not exist\nNEXT: run prep with the stream's link, then this command again.")
    spoken, end = speech.load(path.parent), seconds(src)
    voices = speech.phrases([[[w, t, min(t + 0.4, after)] for (t, w), after in zip(u["words"], [x[0] for x in u["words"][1:]] + [9e9])]
                             for u in spoken if u["who"] != "g"])
    wanted = {c.get("id"): recipe(c, plan) for c in plan["clips"]}  # before the cuts are moved
    for c in plan["clips"]:
        if (only and c.get("id") not in only) or (missing and finished(c, path.parent, wanted[c.get("id")])):
            continue
        why = check(c)
        if not why:  # cuts first, so that every line they reach gets its caption
            c["segments"] = speech.whole_phrases(c["segments"], voices)
            if c.get("teaser"):
                c["teaser"] = speech.whole_phrases([c["teaser"]], voices, reach=1.0)[0]
            c["segments"] = dark_edges(src, c["segments"])
            if c.get("teaser"):
                c["teaser"] = dark_edges(src, [c["teaser"]])[0]
            why = check(c) or (f"a segment ends after the stream does ({end:.0f}s)" if max(e for _, e in all_segments(c)) > end else "")
        if why:
            lines.append(f"{c.get('id')} FAILED: {why}")
        else:
            clips.append(c)
    words, bad = speech.captions(spoken, plan["lines"], {c["id"]: all_segments(c) for c in clips})
    starts = [round(u["t"], 1) for u in spoken]
    if bad:
        lost = [k for k in plan["lines"] if all(abs(float(k) - t) > 0.11 for t in starts)]
        raise RuntimeError("\n".join([*lines, "these spoken lines need a caption:", *bad, *([f"these keys match no line: {', '.join(lost)}"] if lost else [])])
                           + '\nNEXT: add each one to "lines" in plan.json, the second as key and ALL its words in roman letters as text '
                             '("" only if it is not the streamer speaking), then run again.')
    lines += [f"LINE {k} matches no line of the script: not used" for k in plan["lines"] if all(abs(float(k) - t) > 0.11 for t in starts)]
    for c in clips:
        c["words"] = sorted((w for ws in words.values() for w in ws), key=lambda w: w[1])
        lines += [f"{c['id']}: {x}" for x in repair(c)]
        lines += [f"{c['id']}: EMPTY {x}s, no speech and no banner: cut it unless the picture carries it" for x in empty_spans(c)]
    if not clips:
        return lines or ["nothing left to make: every reel in the plan exists"]
    parts = path.parent / "parts" if plan.get("url") else None
    if parts:
        say("[1/3] Fetching the chosen moments in 1440p")
        failed = fetch(plan["url"], src, [s for c in clips for s in all_segments(c)], parts)
    done = {}
    say("[2/3] Making the reels")
    for n, c in enumerate(clips, 1):
        say(f"  {n} of {len(clips)}: {c['id']}")
        try:
            for s in all_segments(c) if failed else []:
                if why := failed.get(part_file(parts, s)):
                    raise RuntimeError(why)
            out = render_reel(src, c, c.get("cam") or plan["cam"], path.parent / f"{c['id']}.mp4", parts)
            (path.parent / "captions").mkdir(exist_ok=True)
            (path.parent / "captions" / f"{c['id']}.json").write_text(wanted[c["id"]], encoding="utf-8")
            done[out] = sum(e - s for s, e in all_segments(c))
        except Exception as e:  # noqa: BLE001  whatever it is, the other reels go on
            lines.append(f"{c['id']} FAILED: {e if isinstance(e, RuntimeError) else repr(e)}")
            if (path.parent / f"{c['id']}.mp4").exists() and not finished(c, path.parent, wanted[c["id"]]):
                (path.parent / "left-out").mkdir(exist_ok=True)  # an uncorrected draft must not look finished
                (path.parent / f"{c['id']}.mp4").replace(path.parent / "left-out" / f"{c['id']}.mp4")
                lines[-1] += " (the older version, without the corrections, is now in left-out)"
    say("[3/3] Checking sound and picture")
    if parts and not only and not missing and len(done) == len(plan["clips"]):  # parts of moments that were dropped only fill the disk
        used = {part_file(parts, s) for c in clips for s in all_segments(c)}
        for p in set(parts.glob("*.mp4")) - used:
            p.unlink()
    ends = {path.parent / f"{c['id']}.mp4": max(e for _, e in c["segments"]) for c in clips}
    lines += [aftermath(c, spoken) for c in clips if path.parent / f"{c['id']}.mp4" in done]
    return lines + (report(done, path.parent / ("check-fix.jpg" if only else "check.jpg"), src, ends) if done else [])


def problems(path: Path, want: float) -> list[str]:
    # Output: what is wrong with a finished reel. Cannot tell whether the sound fits the picture.
    r = ffmpeg("-i", path, "-vn", "-ac", "1", "-ar", "8000", "-f", "s16le", "-")
    x = np.frombuffer(r.stdout, np.int16).astype(float) / 32768
    db = 20 * np.log10(np.sqrt((x[:len(x) // 2400 * 2400].reshape(-1, 2400) ** 2).mean(1)) + 1e-6)
    loud, out = np.percentile(db, 95), []
    if abs(len(x) / 8000 - want) > 0.5:
        out.append(f"LENGTH {len(x) / 8000:.1f}s, want {want:.1f}s")
    pics = ffmpeg("-i", path, "-an", "-c", "copy", "-f", "null", "-").stderr.decode("utf-8", "replace")
    if (n := re.findall(r"frame=\s*(\d+)", pics)) and abs(int(n[-1]) / 30 - want) > 0.5:
        out.append(f"LENGTH of the picture {int(n[-1]) / 30:.1f}s, want {want:.1f}s")
    if loud < -35:
        out.append("SILENT")
    elif holes := [round(float(i) * 0.3, 1) for i in np.where(db < loud - 30)[0]]:
        out.append(f"QUIET AT {holes[:6]}")
    # only the middle band: logos, captions and the face would hide a black or frozen game
    log = ffmpeg("-i", path, "-an", "-vf", "crop=1080:700:0:640,scale=270:-2,blackdetect=d=1.5:pix_th=0.08,freezedetect=n=-55dB:d=3",
                 "-f", "null", "-").stderr.decode("utf-8", "replace")
    for word, key in (("BLACK", "black_start"), ("STILL", "freeze_start")):
        if at := re.findall(key + r":\s*([\d.]+)", log):
            out.append(f"{word} AT {[round(float(t), 1) for t in at[:6]]}")
    return out


def aftermath(clip: dict, spoken: list, length: float = 15) -> str:
    # Output: what is said right after a reel ends. The punchline often comes just after the cut.
    end = max(e for _, e in clip["segments"])
    said = [f"{u['t']:.1f}{'' if u['who'] == 'A' else u['who']} {' '.join(w for _, w in u['words'])[:80]}" for u in spoken if end - 0.5 <= u["t"] < end + length]
    return f"{clip['id']} AFTER the end ({end:.0f}s): " + (" / ".join(said) or "nobody speaks")


def after_frames(src: Path, end: float, w: int, h: int, frames: int = 10, step: float = 1.5) -> np.ndarray:
    # Output: a strip of whole frames from the seconds after a reel ends, stamped with their second.
    tiles = []
    for i in range(1, frames + 1):
        raw = ffmpeg("-ss", f"{end + i * step:.2f}", "-i", src, "-frames:v", "1", "-vf",
                     f"scale={w // frames}:{h},drawtext=text='{end + i * step:.0f}':fontsize=18:fontcolor=yellow:box=1:boxcolor=black@0.7:x=2:y=2",
                     "-f", "rawvideo", "-pix_fmt", "rgb24", "-").stdout
        tiles.append(np.frombuffer(raw or bytes(w // frames * h * 3), np.uint8).reshape(h, w // frames, 3))
    strip = np.concatenate(tiles, 1)
    return np.pad(strip, ((0, 0), (0, w - strip.shape[1]), (0, 0)))


def review_sheet(reel: Path, w: int = 180, h: int = 320) -> list[str]:
    # Input: a finished reel next to its plan.json. Output: R/frames-<id>.jpg, rows of 10 frames (twice a second in the first 3 s
    # and the last 4 s, else once), each stamped "reel second / stream second", and which stream seconds each part of the reel shows.
    if not reel.is_file():
        raise RuntimeError(f"{reel} does not exist\nNEXT: check the file name in the folder and run again.")
    clip = next((c for c in json.loads((reel.parent / "plan.json").read_text(encoding="utf-8"))["clips"] if c["id"] == reel.stem), None)
    if clip is None:
        raise RuntimeError(f"{reel.stem} is not in plan.json\nNEXT: use one of the reels named in plan.json.")
    length, parts, at = seconds(reel), [], 0.0
    for a, b in all_segments(clip):
        parts.append((at, a, b))
        at += b - a
    edge = lambda t: np.arange(t[0], t[1], 0.5)  # noqa: E731
    times = sorted({round(float(t), 1) for t in [*edge((0, min(3, length))), *np.arange(3, length - 4, 1.0), *edge((max(length - 4, 0), length - 0.1))]})
    tiles = []
    for t in times:
        where = next((a + t - r for r, a, b in reversed(parts) if t >= r), None)
        label = f"{t:.1f} / {where:.0f}" if where is not None else f"{t:.1f}"
        raw = ffmpeg("-ss", f"{t:.2f}", "-i", reel, "-frames:v", "1", "-vf",
                     f"scale={w}:{h},drawtext=text='{label}':fontsize=20:fontcolor=yellow:box=1:boxcolor=black@0.7:x=2:y={h - 26}",
                     "-f", "rawvideo", "-pix_fmt", "rgb24", "-").stdout
        tiles.append(np.frombuffer(raw or bytes(w * h * 3), np.uint8).reshape(h, w, 3))
    tiles += [np.zeros((h, w, 3), np.uint8)] * (-len(tiles) % 10)
    grid = np.concatenate([np.concatenate(tiles[i:i + 10], 1) for i in range(0, len(tiles), 10)])
    out = reel.parent / f"frames-{reel.stem}.jpg"
    ffmpeg("-y", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{10 * w}x{len(grid)}", "-i", "-", "-q:v", "3", out, input=grid.tobytes())
    return [f"{reel.name} {length:.1f}s; reel second -> stream seconds: " + ", ".join(f"{r:.1f} -> {a:.1f}-{b:.1f}" for r, a, b in parts)
            + " (the code may have moved each cut a little)", f"look at {out}"]


def report(reels: dict[Path, float], sheet: Path, src: Path | None = None, ends: dict | None = None, frames: int = 14, w: int = 144, h: int = 256) -> list[str]:
    # Input: {reel: length it should have}. Output: a line of checks per reel, and one picture: a row of 14 frames per reel, and
    # under it a strip of what the stream shows after that reel ends.
    lines, tiles = [], []
    for path, length in reels.items():
        lines.append(f"{path.name} {length:.0f}s " + ("; ".join(problems(path, length)) or "ok"))
        for i in range(frames):
            t = [0.3, 2.0][i] if i < 2 else 2 + (length - 3) * (i - 1) / (frames - 2)
            raw = ffmpeg("-ss", f"{t:.2f}", "-i", path, "-frames:v", "1", "-vf", f"scale={w}:{h}", "-f", "rawvideo", "-pix_fmt", "rgb24", "-").stdout
            tiles.append(np.frombuffer(raw or bytes(w * h * 3), np.uint8).reshape(h, w, 3))
    rows, cols = len(reels), frames
    grid = np.array(tiles).reshape(rows, cols, h, w, 3).transpose(0, 2, 1, 3, 4).reshape(rows, h, cols * w, 3)
    grid = np.concatenate([x for row, path in zip(grid, reels) for x in ([row, after_frames(src, ends[path], cols * w, 113)] if ends else [row])])
    ffmpeg("-y", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{cols * w}x{len(grid)}", "-i", "-", "-q:v", "3", sheet, input=grid.tobytes())
    return [*lines, f"look at {sheet}"]
