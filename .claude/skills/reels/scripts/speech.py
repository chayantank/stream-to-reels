"""Captions from what was really said: YouTube gives every word a time, Claude only supplies roman spelling."""
import json
import re
from difflib import SequenceMatcher
from pathlib import Path

BLEEP = "[ __ ]"
HINDI = re.compile(r"[\u0900-\u097f]")
SOUNDS = {letter: sound for sound, letters in {"k": "कख", "g": "गघ", "n": "ङञणनमंँ", "C": "चछ", "j": "जझ", "t": "टठतथ", "d": "डढदध", "p": "प", "f": "फ", "b": "बभ", "r": "र", "l": "ल", "v": "व", "s": "शषस"}.items()
          for letter in letters}
LATIN = [("ch", "C"), ("sh", "s"), ("ph", "f"), ("ck", "k"), ("x", "ks"), ("ce", "s"), ("ci", "s"), ("c", "k"), ("q", "k"), ("w", "v"), ("z", "j"), ("m", "n")]


def skeleton(word: str) -> str:
    # Output: the consonant sounds, the same for "मैंने" and "maine", so both spellings can be compared.
    if HINDI.search(word):
        out = "".join(SOUNDS.get(c, "") for c in word.replace("\u093c", ""))
    else:
        out = re.sub(r"[^a-z]", "", word.lower())
        for a, b in LATIN:
            out = out.replace(a, b)
        out = re.sub(r"[aeiouyh]", "", out)
    return re.sub(r"(.)\1+", r"\1", out.replace(" ", ""))


def alike(roman: str, said: str) -> float:
    if said == BLEEP or "*" in roman:
        return 1.0 if said == BLEEP and "*" in roman else 0.5
    if re.search(r"\d", roman + said):  # "6" and "छह" cannot be compared by sound
        return 1.0 if roman.strip(".,?!") == said.strip(".,?!") else 0.6
    a, b = skeleton(roman), skeleton(said)
    return 1.0 if a == b else SequenceMatcher(None, a, b).ratio() if a and b else 0.3


RUDE = re.compile(r"(f)uck|\b(b)itch|\b(m)a+d[ae]r\s?ch|\b(b)(?:eh?e?n|hen|ahen)\s?ch|\b(b)ho?sd|\b(c)huti?y|\b(c)hut\b|\b(g)a+nd(?:u|oo)?\b|"
                  r"\b(l)und\b|\b(l)a?[uvw]d[aeu]\b|\b(l)oda\b|\b(a)sshole", re.I)


def calm(sentence: re.Match) -> str:
    # YouTube writes a sentence in capitals now and then. Short ones may be names: "XR", "TV".
    s = sentence[0]
    if not s.isupper() or len(s.split()) < 3:
        return s
    lead = s[:len(s) - len(s.lstrip())]
    return lead + re.sub(r"\bi\b", "I", s.strip().capitalize())


def masked(text: str) -> str:
    # YouTube bleeps most swearing; this stars what it lets through, always the same way.
    return RUDE.sub(lambda m: next(g for g in m.groups() if g) + "**" + m[0][3:], text)


def line_up(text: str, words: list) -> tuple[list[list], float, int]:
    # Input: roman text, [[second, word as YouTube heard it], ...]. Output: [[word, start, end], ...], how well it fits (0-1), and the
    # longest run of spoken words that the text leaves out.
    # Logic: best in-order pairing; a word without a partner is placed between its neighbours.
    new, n, m = text.split(), len(text.split()), len(words)
    best = [[0.0] * (m + 1) for _ in range(n + 1)]
    sim = [[alike(a, b) for _, b in words] for a in new]
    for i in range(n - 1, -1, -1):
        for j in range(m - 1, -1, -1):
            best[i][j] = max(best[i + 1][j], best[i][j + 1], best[i + 1][j + 1] + sim[i][j] if sim[i][j] >= 0.3 else 0)
    at: list[float | None] = [None] * n
    heard: set[int] = set()
    i = j = 0
    while i < n and j < m:
        if sim[i][j] >= 0.3 and best[i][j] == best[i + 1][j + 1] + sim[i][j]:
            at[i] = words[j][0]
            heard.add(j)
            i, j = i + 1, j + 1
        elif best[i][j] == best[i + 1][j]:
            i += 1
        else:
            j += 1
    finish, gone, run = words[-1][0] + 0.6, 0, 0
    for j in range(m):
        run = 0 if j in heard else run + 1
        gone = max(gone, run)
    i = 0
    while i < n:
        if at[i] is None:
            k = next((k for k in range(i, n) if at[k] is not None), n)
            left, right = at[i - 1] if i else words[0][0], at[k] if k < n else finish
            first = i if i == 0 else i - 1
            for x in range(i, k):
                at[x] = left + (right - left) * (x - first) / (k - first)
            i = k
        i += 1
    times = [*at, finish]
    return [[w, times[x], min(times[x + 1], times[x] + 0.8)] for x, w in enumerate(new)], best[0][0] / max(n, m), gone


def load(folder: Path) -> list[dict]:
    # Output: the spoken lines that prep saved: {"t", "end", "who": "A" | "?" | "g", "words": [[second, word], ...]}.
    f = folder / "speech.json"
    if not f.exists():
        raise RuntimeError("speech.json is missing\nNEXT: run prep with the stream's link once, then this command again.")
    return json.loads(f.read_text(encoding="utf-8"))


def inside(t: float, segments: list) -> bool:
    return any(s <= t < e for s, e in segments)


def captions(speech: list[dict], texts: dict, clips: dict[str, list]) -> tuple[dict[float, list[list]], list[str]]:
    # Input: spoken lines, {"line second": roman text, "" = no caption}, {clip id: segments}. Output: {second: timed words}, problems.
    # Logic: every line of the streamer that can be heard needs a caption. English letters are used as they are, Hindi needs a text.
    given, out, bad = {round(float(k), 1): str(v).replace("#", "****") for k, v in texts.items()}, {}, []
    for line in speech:
        heard = [name for name, segs in clips.items() if any(inside(t, segs) for t, _ in line["words"])]
        if not heard:
            continue
        key, said = round(line["t"], 1), " ".join(w for _, w in line["words"])
        text = next((given[k] for k in (key, round(key - 0.1, 1), round(key + 0.1, 1)) if k in given), None)
        if text is None:
            if line["who"] == "g":
                continue
            if line["who"] == "?" or HINDI.search(said):
                bad.append(f'"{key}": {said}   ({heard[0]}{", speaker unsure" if line["who"] == "?" else ""})')
                continue
            text = said.replace(BLEEP, "****")
        if not text.strip():
            continue
        text = re.sub(r"[^.?!]+", calm, text)
        timed, fit, gone = line_up(text, line["words"])
        if fit < FIT or gone > 2:
            bad.append(f'"{key}": {said}   (your text does not match this: {text})')
        out[key] = [[masked(w), a, b] for w, a, b in timed]
    return out, bad


FIT = 0.55  # correct lines score 0.67 or more in tests; 0.6% of wrong pairings pass, mostly lines of 2-3 words


def phrases(timed: list[list[list]]) -> list[list[list]]:
    # Input: the timed words of each line. Output: the same words grouped the way they are spoken: up to a . ? ! , or a pause.
    out: list[list] = []
    for w in sorted((w for line in timed for w in line), key=lambda w: w[1]):
        if out and w[1] - out[-1][-1][2] < 0.35 and not re.search(r"[.?!,]$", out[-1][-1][0]):
            out[-1].append(w)
        else:
            out.append([w])
    return out


def whole_phrases(segments: list, spoken: list[list[list]], reach: float = 1.5) -> list[list]:
    # Logic: move a cut that falls inside a phrase to the phrase's edge if that takes at most `reach` seconds, else to the word's edge;
    # join cuts that touch. Lengths become whole frames, so sound and picture stay together.
    out: list[list] = []
    for s0, e0 in segments:
        s, e = s0, e0
        for n, words in enumerate(spoken):
            first, last = words[0][1], words[-1][2]
            if first < s0 < last:
                cut = next((w for w in words if w[1] < s0 < w[2]), None)
                if s0 - first <= reach:
                    s = max(first - 0.1, spoken[n - 1][-1][2] if n else 0)
                elif last - s0 <= 1.0 and last + 0.05 < e0:  # the tail of a sentence ("...scooter.") would open the cut: skip past it
                    s = last + 0.05
                else:
                    s = cut[1] - 0.05 if cut else s0
            if first < e0 < last + 0.2:  # leave a breath after the phrase, but not the start of the next one
                cut = next((w for w in words if w[1] < e0 < w[2]), None)
                after = spoken[n + 1][0][1] if n + 1 < len(spoken) else last + 0.2
                e = min(last + 0.2, max(after, last)) if last - e0 <= reach else cut[2] + 0.05 if cut else e0
        s = max(s, 0.0)
        if out and 0 <= s - out[-1][0] and s - out[-1][1] < 0.4:
            out[-1][1] = max(e, out[-1][1])
        else:
            out.append([s, e])
    return [[round(s, 3), round(s + round((e - s) * 30) / 30, 4)] for s, e in out]
