"""Turn a stream link into what Claude needs to choose moments: a short transcript and sheets of frames."""
import hashlib
import json
import platform
import re
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import imageio_ffmpeg
import numpy as np

import voices
from speech import BLEEP

ROOT = Path(__file__).resolve().parents[4]  # the folder that holds .claude, DATA and RESULTS
FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()
WAITS = (5, 20, 60)  # seconds before each new try
DARK = 22  # mean brightness 0-255 under which a scene is unreadable on a phone


def say(text: str) -> None:
    print(text, flush=True)


class Progress:
    # Logic: a line per 10%, not a redrawn bar: the user can follow it and Claude does not pay to read hundreds of updates.
    def __init__(self, label: str, total: float):
        self.label, self.total, self.done, self.shown, self.start = label, total, 0, 0, time.time()
        self.lock = threading.Lock()
        say(f"  {label} [----------] 0%")  # so a slow start does not look stuck

    def add(self, n: float = 1) -> None:
        with self.lock:
            self.done += n
            self.show(self.done / self.total)

    def show(self, part: float) -> None:
        tenth = min(int(part * 10 + 1e-6), 10)
        if tenth > self.shown:
            self.shown, left = tenth, (time.time() - self.start) * (1 - part) / part
            say(f"  {self.label} [{'#' * tenth}{'-' * (10 - tenth)}] {tenth * 10}%" + (f", about {left:.0f}s left" if left >= 1 else ""))


def ffmpeg(*args, **kw) -> subprocess.CompletedProcess:
    # Logic: run ffmpeg; on failure raise its last message instead of a bare exit code.
    try:
        r = subprocess.run([FFMPEG, "-hide_banner", "-nostats", *map(str, args)], capture_output=True, timeout=1800, **kw)
    except subprocess.TimeoutExpired:
        raise RuntimeError("ffmpeg: no progress for 30 minutes") from None
    if r.returncode:
        raise RuntimeError(f"ffmpeg stopped with code {r.returncode}: " + " | ".join(r.stderr.decode("utf-8", "replace").strip().splitlines()[-2:]))
    return r


def youtube(*args, show: bool = False) -> str:
    # Logic: YouTube often refuses a link for a moment (403). Ask again with a new link; finished files are kept.
    for wait in (*WAITS, None):
        try:
            return ask_youtube(*args, show=show)
        except RuntimeError as e:
            if wait is None or not re.search(r"HTTP Error (403|5\d\d)|timed out|reset|Connection|incomplete", str(e)):
                raise
            say(f"  YouTube dropped the download. Trying again in {wait}s")
            time.sleep(wait)


def ask_youtube(*args, show: bool = False) -> str:
    # Output: what yt-dlp printed. Logic: show = report download progress; explain YouTube's bot check, which only time fixes.
    extra = ["--progress", "--newline", "--progress-template", "download:@%(info.vcodec)s %(progress._percent_str)s"] if show else []
    out, bars = [], {}
    with tempfile.TemporaryFile("w+", encoding="utf-8", errors="replace") as err:
        p = subprocess.Popen([sys.executable, "-m", "yt_dlp", "-q", "--no-warnings", "--no-playlist", "--encoding", "utf-8",
                              "--socket-timeout", "30", "--ffmpeg-location", FFMPEG, *extra, *args], stdout=subprocess.PIPE, stderr=err, encoding="utf-8", errors="replace")
        for line in p.stdout:
            if not (m := re.match(r"@(\S+)\s+([\d.]+)%", line)):
                out.append(line)
            elif m[1] != "NA":  # NA = the small caption file
                name = "sound" if m[1] == "none" else "video"
                if float(m[2]):
                    if name not in bars:  # setdefault would build (and print) a new bar on every line
                        bars[name] = Progress(name, 100)
                    bars[name].show(float(m[2]) / 100)
        failed = p.wait()
        err.seek(0)
        stderr = err.read()
    if failed:
        if "not a bot" in stderr:
            raise RuntimeError("YouTube is refusing downloads from this internet connection for now.\n"
                               "NEXT: stop. Tell the user to send the same link again in a few hours; finished work is kept.")
        why = (stderr.strip().splitlines() or ["no message"])[-1]
        if re.search(r"confirm your age|private|members-only|unavailable|removed|not available|live event|Premieres|is live", why, re.I):
            raise RuntimeError(f"{why}\nNEXT: stop. Tell the user why this video cannot be used, and that another link will work.")
        raise RuntimeError(f"YouTube download failed: {why}\nNEXT: run the same command once more with the newest downloader: "
                           "uv run --upgrade-package yt-dlp .claude/skills/reels/scripts/run.py ... If that fails too, stop and tell the user.")
    return "".join(out)


def video_id(url: str) -> str:
    if not (m := re.search(r"(?:[?&]v=|youtu\.be/|/live/|/shorts/)([\w-]{11})", url)):
        raise RuntimeError(f"neither a link to one YouTube video nor a video file: {url}\nNEXT: stop. Ask the user for the link or the file.")
    return m[1]


def utterances(json3: Path, gap: float = 1.0, longest: float = 7.0) -> list[list]:
    # Input: YouTube json3 captions. Output: [start, end, text, [[second, word], ...]], cut at pauses, speaker changes (">>") and length.
    words = []
    for e in json.loads(Path(json3).read_text(encoding="utf-8"))["events"]:
        for s in e.get("segs", []):
            text = " ".join(s["utf8"].split())
            if text and (text == BLEEP or not re.fullmatch(r"(>> ?)?\[.*\]", text)):  # no [music] or [groans]
                words.append(((e["tStartMs"] + s.get("tOffsetMs", 0)) / 1000, text))
    out: list[list] = []
    for i, (t, text) in enumerate(words):
        end = min(t + 0.6, words[i + 1][0]) if i + 1 < len(words) else t + 0.6
        new = text.startswith(">>")
        if not (text := text.removeprefix(">>").strip()):
            continue
        if out and t - out[-1][1] < gap and t - out[-1][0] < longest and not new:
            out[-1][1] = end
            out[-1][3].append([t, text])
        else:
            if out and t < out[-1][0] + 0.2:  # two voices at once: captions are looked up by the start, so keep starts apart
                t = out[-1][0] + 0.2
            out.append([t, max(end, t + 0.1), "", [[t, text]]])
    for u in out:
        u[2] = " ".join(w for _, w in u[3])
    return out


def brightness(src: Path, every: int = 4) -> np.ndarray:
    # Output: mean brightness of the middle of the picture, one value per `every` seconds.
    raw = ffmpeg("-skip_frame", "nokey", "-i", src, "-an", "-vf",
           f"fps=1/{every},crop=iw*0.5:ih:iw*0.25:0,scale=16:9,format=gray", "-f", "rawvideo", "-").stdout
    return np.frombuffer(raw, np.uint8).reshape(-1, 144).mean(1)


def script_lines(utts: list, who: list[str], light: np.ndarray, every: int = 4) -> list[str]:
    # Output: "second+length text" for the streamer, "second? text" if unsure, "SECONDg text" for the game (joined and cut short);
    # * = too dark to use.
    joined: list[list] = []
    for (s, e, text, *_), me in zip(utts, who):
        if joined and me == joined[-1][3] == "g" and s - joined[-1][1] < 4:
            joined[-1][1:3] = [e, f"{joined[-1][2]} {text}"]
        else:
            joined.append([s, e, text, me])
    out = []
    for s, e, text, me in joined:
        dark = "*" if light[min(int(s / every), len(light) - 1)] < DARK else ""
        text = text.replace(BLEEP, "#")
        out.append({"A": f"{s:.1f}+{e - s:.1f}{dark} {text}", "?": f"{s:.1f}?{dark} {text}", "g": f"{s:.0f}g{dark} {text[:60]}"}[me])
    return out


def cam_picture(src: Path, out: Path, length: float) -> Path:
    # Output: two whole frames below each other, with lines every 100 px of the 1080p frame, to find the webcam and place the bubble.
    marks = "".join(f",drawbox=x={x * 0.625:.0f}:y=0:w=1:h=675:c=yellow@0.45:t=fill,drawtext=text={x}:x={x * 0.625 + 2:.0f}:y=2:fontsize=14:fontcolor=yellow"
                    for x in range(100, 1901, 100))
    marks += "".join(f",drawbox=x=0:y={y * 0.625:.0f}:w=1200:h=1:c=yellow@0.45:t=fill,drawtext=text={y}:x=2:y={y * 0.625 + 2:.0f}:fontsize=14:fontcolor=yellow"
                     for y in range(100, 1001, 100))
    # yuv444p: with the usual yuv420p, drawing on an odd height (675) writes past the picture and crashes ffmpeg on Windows.
    view = f"scale=1200:675,eq=gamma=1.3,format=yuv444p{marks}"
    ffmpeg("-y", "-ss", f"{length * 0.3:.0f}", "-i", src, "-ss", f"{length * 0.7:.0f}",
           "-i", src, "-filter_complex", f"[0:v]{view}[a];[1:v]{view}[b];[a][b]vstack", "-frames:v", "1", "-q:v", "3",
           out)
    return out


def download(url: str) -> tuple[Path, Path, str, str]:
    # Output: a small 360p copy, its captions with word times, a name for the results folder and one for the channel.
    vid = video_id(url)
    data = ROOT / "DATA" / "videos"
    data.mkdir(parents=True, exist_ok=True)
    src, info = data / f"{vid}_360p.mp4", data / f"{vid}.json"
    if not info.exists():
        say("[1/3] Asking YouTube about the video")
        channel, lang = youtube("--skip-download", "--print", "%(channel_id)s %(language)s", f"https://www.youtube.com/watch?v={vid}").split()[:2]
        info.write_text(json.dumps({"channel": channel, "language": lang}), encoding="utf-8")
    meta = json.loads(info.read_text(encoding="utf-8"))
    # dubbed videos list every language as "original": the language YouTube names comes first
    langs = list(dict.fromkeys([meta["language"], meta["language"].split("-")[0], "en", "hi"]))
    found = [data / f"{vid}_360p.{lang}-orig.json3" for lang in langs]
    if not src.exists() or not any(c.exists() for c in found):
        say("[1/3] Downloading a small copy and the captions")
        youtube("-S", "res:360,+br", "-f", "bv*[vcodec^=avc1][protocol=https]+ba[ext=m4a][format_note*=original]"
                "/bv*[vcodec^=avc1][protocol=https]+ba[ext=m4a]/bv*+ba", "--merge-output-format", "mp4",
                "--write-auto-subs", "--sub-langs", ",".join(f"{x}-orig" for x in langs if x != "NA"), "--sub-format", "json3",
                "-o", str(data / f"{vid}_360p.%(ext)s"), f"https://www.youtube.com/watch?v={vid}", show=True)
    caps = [c for c in found if c.exists()]
    if not caps:
        raise RuntimeError("YouTube has no automatic captions for this video yet.\nNEXT: stop. Tell the user to send the same link again in a few "
                           "hours, or to give the video file itself.")
    return src, caps[0], vid, meta["channel"]


def transcribe(src: Path, out: Path) -> None:
    # Output: the spoken words with their times, in the same form as YouTube's captions. Only for video files, which have no captions.
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        raise RuntimeError("a video file needs the speech model\nNEXT: run the same command again, starting with: "
                           "uv run --with faster-whisper==1.2.1 .claude/skills/reels/scripts/run.py") from None
    length, events, part = seconds(src), [], 1200
    bar, model = Progress("speech", 100), WhisperModel("small", compute_type="int8")
    # shortcut: 20 minutes at a time keeps memory low on long streams; a word exactly on a boundary can be lost
    for start in range(0, int(length) + 1, part):
        # decoded here, because the speech model's own file reader breaks with new versions of its video library
        raw = ffmpeg("-ss", start, "-t", part, "-i", src, "-vn", "-ac", "1", "-ar", "16000", "-f", "s16le", "-").stdout
        if len(raw) < 32000:
            continue
        wav = np.frombuffer(raw, np.int16).astype(np.float32) / 32768
        for s in model.transcribe(wav, word_timestamps=True, vad_filter=True, condition_on_previous_text=False)[0]:
            segs: list[dict] = []
            for w in s.words:
                # the rest of a word, such as "Y" + "'all"; Chinese and Japanese have no spaces at all
                if segs and not w.word.startswith(" ") and w.word[:1] < "\u3000":
                    segs[-1]["utf8"] += w.word
                else:
                    segs.append({"utf8": w.word, "tOffsetMs": round((w.start - s.start) * 1000)})
            events.append({"tStartMs": round((start + s.start) * 1000), "segs": segs})
            bar.show(min((start + s.end) / max(length, 1), 1))
    out.with_suffix(".part").write_text(json.dumps({"events": events}, ensure_ascii=False), encoding="utf-8")
    out.with_suffix(".part").replace(out)


def local_file(path: Path) -> tuple[Path, Path, str, str]:
    # The same as download(), for a video on this computer. It is used where it is, never copied or changed.
    stat = path.stat()  # another file with the same name, or a changed one, must not get this one's words
    name = voices.safe_name(path.stem) + "-" + hashlib.sha256(f"{path}|{stat.st_size}|{stat.st_mtime_ns}".encode()).hexdigest()[:6]
    usable(path)
    caps = ROOT / "DATA" / "videos" / f"{name}.json3"
    caps.parent.mkdir(parents=True, exist_ok=True)
    beside = path.with_suffix(".json3")
    if beside.exists():
        caps = beside
    elif not caps.exists():
        say("[1/3] Writing down what is said (about a quarter of the video's length, only once)")
        transcribe(path, caps)
    return path, caps, name, name  # a file says nothing about whose it is, so its voice is kept for this file only


def prep(source: str, pick: list[int] = ()) -> Path:
    # Input: YouTube link or video file; pick = which of the voices are the streamer. Output: RESULTS/reels/<name>/script.txt and cam.jpg,
    # or voices.txt if the streamer's voice is not known yet.
    path = Path(source).expanduser()
    src, caps, name, channel = local_file(path.resolve()) if path.is_file() else download(source)
    usable(src)
    out = ROOT / "RESULTS" / "reels" / name
    out.mkdir(parents=True, exist_ok=True)
    say("[2/3] Finding out who speaks")
    utts, folder = utterances(caps), ROOT / "DATA" / "voice"
    if not utts:
        raise RuntimeError("nobody speaks in this video\nNEXT: stop and tell the user.")
    own = folder / name  # voice data stays out of RESULTS, the folder people share
    own.mkdir(parents=True, exist_ok=True)
    length, kept = seconds(src), own / "lines.npy"
    if not kept.exists() or len(np.load(kept)) != len(utts):
        wav = np.frombuffer(ffmpeg("-i", src, "-vn", "-ac", "1", "-ar", "16000", "-f", "s16le", "-").stdout, np.int16)
        np.save(kept, voices.embed(wav, utts, folder, Progress("voice", len(utts))))
    # a voice heard only a few times is good enough for this video, but not to be kept for the channel
    vectors, known, brief = np.load(kept), folder / f"{channel}.npy", own / "voice.npy"
    saved = next((p for p in (brief, known) if p.exists()), None)
    if saved == known and voices.label(vectors, np.load(known)).count("A") < 0.05 * len(utts):
        saved = None  # a wrong print, or somebody else is speaking: let Claude choose again
    if pick or not saved:
        found = voices.groups(vectors, utts)
        if not found:
            raise RuntimeError("no voice is clear enough to recognise\nNEXT: stop and tell the user that the speech is too short or too quiet.")
        if not pick:
            (out / "voices.txt").write_text(voices.samples(found, utts) + "\n", encoding="utf-8")
            return out / "voices.txt"
        if not all(1 <= n <= len(found) for n in pick):
            raise RuntimeError(f"there is no voice {max(pick)}\nNEXT: use a number from voices.txt.")
        brief.unlink(missing_ok=True)
        saved = known if sum(len(found[n - 1]) for n in pick) >= 15 else brief
        np.save(saved, np.array([voices.print_of(vectors, found[n - 1]) for n in pick]))
    who = voices.label(vectors, np.load(saved))
    (out / "speech.json").write_text(json.dumps([{"t": u[0], "end": u[1], "who": w, "words": u[3]} for u, w in zip(utts, who)],
                                                ensure_ascii=False), encoding="utf-8")
    say("[3/3] Marking dark scenes and writing the script")
    lines = script_lines(utts, who, brightness(src))
    cam_picture(src, out / "cam.jpg", length)
    style, script = ROOT / "STYLE.md", out / "script.txt"
    head = [f"src: {src.relative_to(ROOT).as_posix() if src.is_relative_to(ROOT) else src.as_posix()}"]
    head += [] if path.is_file() else [f"url: https://www.youtube.com/watch?v={name}"]
    head += ["STYLE (the user's wishes):", style.read_text(encoding="utf-8").strip(), "SCRIPT:"] if style.exists() else []
    script.write_text("\n".join([*head, *lines]) + "\n", encoding="utf-8")
    return script


def usable(src: Path) -> None:
    # Logic: stop with a clear reason before the slow work if the video cannot become a reel.
    log = ffmpeg("-i", src, "-t", "0", "-f", "null", "-").stderr.decode("utf-8", "replace")
    if not (m := re.search(r"Video:.*?\s(\d{2,5})x(\d{2,5})", log)):
        raise RuntimeError(f"{src.name} has no picture\nNEXT: stop and tell the user.")
    if "Audio:" not in log:
        raise RuntimeError(f"{src.name} has no sound\nNEXT: stop and tell the user.")
    if not 1.7 < int(m[1]) / int(m[2]) < 1.85:
        raise RuntimeError(f"the picture is {m[1]}x{m[2]}; only normal 16:9 videos work\nNEXT: stop and tell the user.")


def seconds(src: Path) -> float:
    # Output: the length of a video.
    m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", ffmpeg("-i", src, "-t", "0", "-f", "null", "-").stderr.decode("utf-8", "replace"))
    return int(m[1]) * 3600 + int(m[2]) * 60 + float(m[3]) if m else 0.0


def look(src: Path, at: list[float], out: Path, before: float = 6, after: float = 48, big: bool = False) -> Path:
    # Output: one jpg, a row per moment, each frame stamped with its second: 10 small frames, or 4 big ones to read small things.
    frames, w, h = (4, 480, 270) if big else (10, 192, 108)
    src, out = Path(src).resolve(), Path(out).resolve()
    if not src.is_file():
        raise RuntimeError(f"{src} does not exist\nNEXT: use the src line of script.txt, or run prep again.")
    if out.suffix != ".jpg":
        raise RuntimeError(f"--out must be a .jpg file, not {out.name}\nNEXT: correct it and run again.")
    if late := [t for t in at if t > seconds(src)]:
        raise RuntimeError(f"--at {late[0]:.0f} is after the end of the stream\nNEXT: use seconds from script.txt.")
    out.parent.mkdir(parents=True, exist_ok=True)
    times = [max(0.0, t - before + i * (before + after) / (frames - 1)) for t in at for i in range(frames)]

    def one(t):
        return ffmpeg("-ss", f"{t:.2f}", "-i", src, "-frames:v", "1", "-vf",
           f"scale={w}:{h},drawbox=x={w * 0.342:.0f}:y=0:w={w * 0.317:.0f}:h={h}:color=white@0.5:t=1,drawtext=text='{t:.1f}':fontsize=15:fontcolor=yellow:box=1:boxcolor=black@0.7:x=2:y=2",
           "-f", "rawvideo", "-pix_fmt", "rgb24", "-").stdout
    with ThreadPoolExecutor(4) as pool:
        raw = list(pool.map(one, times))
    tiles = np.array([np.frombuffer(r or bytes(w * h * 3), np.uint8).reshape(h, w, 3) for r in raw])
    grid = tiles.reshape(len(at), frames, h, w, 3).transpose(0, 2, 1, 3, 4).reshape(len(at) * h, frames * w, 3)
    ffmpeg("-y", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s",
           f"{frames * w}x{len(at) * h}", "-i", "-", "-q:v", "3", out, input=grid.tobytes())
    return out
