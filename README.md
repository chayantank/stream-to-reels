# stream-to-reels

A [Claude Code](https://claude.com/claude-code) skill that turns a gaming stream, or a similar video with
somebody talking over it, into vertical reels for Shorts, Reels and TikTok.

    /reels https://www.youtube.com/watch?v=...
    /reels /path/to/my-recording.mp4

That is all you type. Claude reads what was said, looks at the footage, chooses the moments, and checks the
finished reels. A second Claude then reviews them as a strict stranger: weak reels are dropped, so a quiet stream
may give only one or two. Cutting, captions and rendering run on your own computer.

**Expect good first drafts, not finished posts.** In our tests with independent reviews, most reels needed a small fix and
some were not worth posting. Ask for changes in plain words ("end reel 2 after the jump").

## What you get

- Full-screen game with your webcam in a small round bubble
- Word-by-word captions timed to your voice, not to the game characters
- A hook, banners for people who watch on mute, even loudness
- A suggested title and caption for every reel. Nothing is ever posted for you.

## Set up

1. Install [Claude Code](https://claude.com/claude-code) (a paid Claude plan is needed) and [uv](https://docs.astral.sh/uv/).
2. Download this repository (Code > Download ZIP, or `git clone`), unpack it, and open **its folder** in Claude Code.
   Say yes when it asks whether you trust the folder. The skill works from this folder only, so do not copy it elsewhere.
3. Type `/reels` and a link or file.

Reels land in `RESULTS/reels/`. Keep 5 GB of disk space free. The first run downloads what it needs: Python packages
from PyPI (with ffmpeg and Deno), a voice model from GitHub (26 MB) and, for video files only, a speech model from
Hugging Face (about 480 MB).

## Make it yours (optional)

| File | What it does |
|---|---|
| `STYLE.md` | Language, tone and hashtags in plain words. See `STYLE.example.md` |
| `logos/left.png`, `logos/right.png` | Logos in the top corners |

## Your voice

The first time you use a channel (or with every video file), the tool groups the voices it hears and Claude recognises yours from what
you say. It saves your voice print in `DATA/voice/`, named after the channel, so it can tell you from the game.
Voice prints are personal data: they are not uploaded, and git ignores them.

## What stays on your computer, and what does not

- **Stays:** voice data for every spoken line, friends included (`DATA/voice/`), a small copy of the video and its
  captions (`DATA/videos/`), and the transcript, pictures and reels (`RESULTS/`). Delete `DATA` and `RESULTS` to remove it all.

- **Goes to Claude:** the transcript, small pictures of the video, your `STYLE.md`, and for a video file its full path, which
  can contain your name.
- **Sharing:** pass on only the mp4 files, not the whole `RESULTS` folder. Reels carry no title, location or other hidden
  details of your recording. Look through `error.log` before you post it anywhere.

## Only use videos you may use

Use your own videos, or ones you have permission for. Downloading from YouTube can be against its terms of
service unless YouTube or the owner allows it; giving your own recording avoids that. If YouTube refuses
downloads for a while, wait a few hours: the tool never uses your cookies or a proxy.

## Limits

- Watch every reel before you post it. Claude cannot hear, so check captions and music yourself.
- Tested on a Mac with Apple silicon only. The automatic tests also run on Windows, but nobody has made a whole reel there yet. **Linux does not work yet**: the video tool installed there cannot draw text.
- Tested in English and Hinglish (Hindi speech written in roman letters). Other languages may work badly or not at all.
- The voice check was tuned on very few streamers. If it picks the wrong person, tell Claude who the streamer is.
- Made for gameplay with somebody talking. Videos that mostly show text or screenshots give poor reels.
- With several people talking over each other, a caption can carry a friend's words.
- Captions can cover the game's own text for a moment.
- 16:9 videos only. Quiet streams give few reels, or none.
- A video file has no captions, so the speech is written down on your computer first, which takes a while.

## Tests

    uv run --no-project --python 3.12 --with pytest --with numpy --with imageio-ffmpeg==0.6.0 pytest -q

## Licences

The code is under the MIT licence. It downloads, and does not include: ffmpeg (through imageio-ffmpeg),
yt-dlp, Deno, sherpa-onnx, faster-whisper and the Whisper model, each under its own licence. The voice model is
WeSpeaker ResNet34-LM, trained on VoxCeleb (CC BY 4.0).
