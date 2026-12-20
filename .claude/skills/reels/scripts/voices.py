"""Tell the streamer from the game: learn their voice once, then label every spoken line."""
import hashlib
import platform
import re
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

MODEL = "https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/wespeaker_en_voxceleb_resnet34_LM.onnx"
MODEL_SHA256 = "ce2c5db3fb2c438f1d58de35577c951bc27ea0d41ef74968de4a480a1a59e39b"
SAME_VOICE = 0.35  # tuned on few streamers: keeps most of their lines and lets in hardly any game lines
MAYBE = 0.15  # short shouts score 0.25-0.35, so from here on Claude decides


def embed(wav: np.ndarray, spans: list, folder: Path, bar) -> np.ndarray:
    # Input: 16 kHz 16-bit samples, [start, end] spans, folder for the voice model. Output: one unit vector per span, zeros if too short.
    import sherpa_onnx
    model = folder / "spk.onnx"
    if not model.exists():
        folder.mkdir(parents=True, exist_ok=True)
        urllib.request.urlretrieve(MODEL, model.with_suffix(".part"))
        if hashlib.sha256(model.with_suffix(".part").read_bytes()).hexdigest() != MODEL_SHA256:
            raise RuntimeError("the voice model arrived damaged or was changed\nNEXT: run the same command once more; if it happens again, stop and tell the user.")
        model.with_suffix(".part").replace(model)
    provider = "coreml" if platform.system() == "Darwin" else "cpu"  # same labels, 3-4 times faster on a Mac
    ex = sherpa_onnx.SpeakerEmbeddingExtractor(sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=str(model), num_threads=1, provider=provider))

    def one(span):
        bar.add()
        a = int(span[0] * 16000)
        piece = wav[a:a + int(min(max(span[1] - span[0], 1.2), 5) * 16000)]
        if len(piece) < 8000:
            return np.zeros(ex.dim, np.float32)
        s = ex.create_stream()
        s.accept_waveform(16000, piece.astype(np.float32) / 32768)
        s.input_finished()
        v = np.array(ex.compute(s), np.float32)
        return v / (np.linalg.norm(v) + 1e-9)

    with ThreadPoolExecutor(4) as pool:
        return np.array(list(pool.map(one, spans)))


def label(vectors: np.ndarray, voice: np.ndarray) -> list[str]:
    # voice: one print, or one row per host. Output per line: "A" the streamer, "?" unsure, "g" the game or somebody else.
    score = (vectors @ np.atleast_2d(voice).T).max(1)
    return ["?" if not v.any() else "A" if s > SAME_VOICE else "?" if s > MAYBE else "g" for s, v in zip(score, vectors)]


def groups(vectors: np.ndarray, spans: list, close: float = 0.5, most: int = 6) -> list[np.ndarray]:
    # Output: the voices heard most widely, each as the indices of its lines, best example first.
    # Logic: a line joins the nearest voice or starts a new one; a few rounds settle it. A streamer talks all through the stream,
    # a game character only in some scenes, so voices are ranked by how many different minutes they are heard in.
    usable = np.array([i for i, (s, e, *_) in enumerate(spans) if e - s >= 1.2 and vectors[i].any()], int)
    if not len(usable):
        return []
    centres: list[np.ndarray] = []
    for i in usable:
        near = [float(vectors[i] @ c) / (np.linalg.norm(c) + 1e-9) for c in centres]
        if near and max(near) > close:
            centres[int(np.argmax(near))] = centres[int(np.argmax(near))] + vectors[i]
        else:
            centres.append(vectors[i].copy())
    for _ in range(5):
        c = np.array([x / (np.linalg.norm(x) + 1e-9) for x in centres])
        home = (vectors[usable] @ c.T).argmax(1)
        centres = [vectors[usable[home == k]].sum(0) for k in range(len(c)) if (home == k).any()]
    merged: list[np.ndarray] = []  # one person can end up as two voices, for example when shouting
    for x in sorted(centres, key=lambda x: -np.linalg.norm(x)):
        twin = next((k for k, y in enumerate(merged) if x @ y / (np.linalg.norm(x) * np.linalg.norm(y) + 1e-9) > 0.6), None)
        if twin is None:
            merged.append(x)
        else:
            merged[twin] = merged[twin] + x
    centres = merged
    c = np.array([x / (np.linalg.norm(x) + 1e-9) for x in centres])
    sim = vectors[usable] @ c.T
    home = sim.argmax(1)
    found = [usable[home == k][np.argsort(-sim[home == k, k])] for k in range(len(c))]
    return sorted(found, key=lambda g: -len({int(spans[i][0] // 60) for i in g}))[:most]


def print_of(vectors: np.ndarray, group: np.ndarray) -> np.ndarray:
    # Output: the voice print: the mean of the clearest lines of a voice.
    v = vectors[group[:60]].mean(0)
    return v / np.linalg.norm(v)


def samples(found: list[np.ndarray], spans: list, each: int = 8) -> str:
    # Output: what Claude reads to recognise the streamer: some lines of every voice.
    out = []
    for n, g in enumerate(found, 1):
        long = sorted(g[:40], key=lambda i: spans[i][0] - spans[i][1])[:each]
        out.append(f"VOICE {n}: {len(g)} lines in {len({int(spans[i][0] // 60) for i in g})} different minutes")
        out += [f"  {spans[i][0]:.0f}s {spans[i][2][:110]}" for i in sorted(long)]
    return "\n".join(out)


def safe_name(text: str) -> str:
    return re.sub(r"[^\w-]+", "-", text).strip("-")[:60] or "video"
