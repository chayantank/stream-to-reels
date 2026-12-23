# /// script
# requires-python = ">=3.12,<3.14"
# dependencies = ["numpy>=2,<3", "imageio-ffmpeg==0.6.0", "sherpa-onnx>=1.12,<2", "yt-dlp[default,deno]"]
# ///
"""The three commands of the reels skill: prep, look and reels. See SKILL.md."""
import argparse
import os
import platform
import subprocess
import sys
import traceback
from pathlib import Path

from reels import render_plan, review_sheet
from scout import ROOT, look, prep
from speech import load


def stay_awake() -> None:
    # A sleeping computer would cut the download or the render in half.
    if platform.system() == "Darwin":
        subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    elif platform.system() == "Windows":
        import ctypes
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000001)


def in_results(path: Path) -> Path:
    # These commands run without asking the user, so they may write in RESULTS only.
    if not path.resolve().is_relative_to(ROOT / "RESULTS"):
        raise RuntimeError(f"{path} is outside the RESULTS folder\nNEXT: use a path inside RESULTS/reels.")
    return path


def after_prep(script: Path) -> str:
    if script.name == "voices.txt":
        return (f"{script.relative_to(ROOT).as_posix()}\nNEXT: the streamer's voice is not known yet, or is not heard in this video. Read that file, decide which voice is the streamer "
                "(talks to viewers, comments on the game), then run prep again with --voice <number> (several numbers for several hosts).")
    lines = len(script.read_text(encoding="utf-8").splitlines())
    result = f"{script.relative_to(ROOT).as_posix()} ({lines} lines)"
    talk = sum(u["end"] - u["t"] for u in load(script.parent) if u["who"] == "A")
    if talk < 600:
        result += f"\nQUIET STREAM: the streamer talks for only {talk / 60:.0f} min. Make 1-3 reels, or none, and tell the user why."
    if (script.parent / "plan.json").exists():
        result += ("\nNEXT: an earlier run already chose the moments. Unless the user asked for new ones, do not choose again: "
                   "run reels --plan with --missing, then do step 5.")
    return result


def main() -> None:
    p = argparse.ArgumentParser(prog="run.py")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("prep", help="write script.txt and cam.jpg for a stream")
    s.add_argument("source", help="YouTube link or video file")
    s.add_argument("--voice", type=int, nargs="+", default=[], help="which voice in voices.txt is the streamer")
    s = sub.add_parser("look", help="one picture with a row of frames per moment")
    s.add_argument("--src", required=True, type=Path)
    s.add_argument("--at", required=True, type=float, nargs="+", help="seconds, one row each (10 at most)")
    s.add_argument("--before", type=float, default=6)
    s.add_argument("--after", type=float, default=48)
    s.add_argument("--out", required=True, type=Path)
    s.add_argument("--big", action="store_true", help="4 big frames a row instead of 10 small ones")
    s = sub.add_parser("frames", help="frames of a finished reel, for a review")
    s.add_argument("reel", type=Path)
    s = sub.add_parser("reels", help="render the reels in a plan.json and check them")
    s.add_argument("--plan", required=True, type=Path)
    s.add_argument("--only", nargs="+", default=[], help="clip ids to render")
    s.add_argument("--missing", action="store_true", help="only the clips that have no mp4 yet, or were changed in the plan since")
    a = p.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")  # Windows would fail on Hindi text
    if platform.system() != "Linux":  # Linux has its own font settings; this file only knows Mac and Windows folders
        os.environ["FONTCONFIG_FILE"] = str(Path(__file__).resolve().parent / "assets" / "fonts.conf")
    stay_awake()
    last = ROOT / "RESULTS" / "reels" / "last.txt"  # the outcome alone, so Claude need not read the progress lines
    last.parent.mkdir(parents=True, exist_ok=True)
    last.write_text("STOPPED: interrupted before it finished\nNEXT: run the same command again (reels: add --missing).\n", encoding="utf-8")
    code = 0
    try:
        if a.cmd == "prep":
            result = after_prep(prep(a.source, a.voice))
        elif a.cmd == "look":
            result = str(look(a.src, a.at, in_results(a.out), a.before, a.after, a.big))
        elif a.cmd == "frames":
            result = "\n".join(review_sheet(in_results(a.reel)))
        else:
            result = "\n".join(render_plan(in_results(a.plan), a.only, a.missing))
    except KeyboardInterrupt:
        sys.exit(130)
    except RuntimeError as e:
        result, code = f"STOPPED: {e}", 1
    except Exception as e:  # a short message for Claude, the details in a file
        (last.parent / "error.log").write_text(traceback.format_exc().replace(str(Path.home()), "~"), encoding="utf-8")
        result, code = (f"STOPPED: {type(e).__name__}: {e}\nNEXT: run the same command once more. If it fails again, stop, and tell "
                        "the user to open an issue with RESULTS/reels/error.log, after removing folder names, file names and video links from it."), 1
    last.write_text(result + "\n", encoding="utf-8")
    print(result)
    sys.exit(code)


if __name__ == "__main__":
    main()
