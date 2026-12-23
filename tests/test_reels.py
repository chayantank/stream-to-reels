"""Tests for the reels skill. Run: uv run --no-project --with pytest --with numpy --with imageio-ffmpeg==0.6.0 pytest -q"""
import json
import os
import platform
import sys
from pathlib import Path

import numpy as np
import pytest

SCRIPTS = Path(__file__).parents[1] / ".claude" / "skills" / "reels" / "scripts"
sys.path.insert(0, str(SCRIPTS))
if platform.system() != "Linux":  # as run.py does
    os.environ["FONTCONFIG_FILE"] = str(SCRIPTS / "assets" / "fonts.conf")
import reels  # noqa: E402
import scout  # noqa: E402
import speech  # noqa: E402
import voices  # noqa: E402
from reels import ass_text, banners, check, chunk, map_words, overlaps, to_output, zoom_expr  # noqa: E402
from scout import Progress, ffmpeg, script_lines, utterances, video_id  # noqa: E402

SEGS = [[10, 14], [20, 25]]


@pytest.fixture(autouse=True)
def no_logos(monkeypatch):
    monkeypatch.setattr(reels, "LOGOS", [])  # the user's own logos must not decide whether the tests pass


def test_times_follow_the_cuts():
    assert to_output(12, SEGS) == 2
    assert to_output(21, SEGS) == 5
    assert to_output(16, SEGS) is None
    assert to_output(14, SEGS) == 4 and to_output(25, SEGS) == 9  # a span may end exactly on a cut
    # a teaser from later in the stream may play first
    assert to_output(10, [[20, 22], [10, 14]]) == 2


def test_words_in_a_cut_are_dropped_and_clamped():
    got = map_words([["a", 13.5, 14.5], ["gone", 16, 17], ["b", 20, 20.4]], SEGS)
    assert got == [("a", 3.5, 4.0), ("b", 4.0, 4.399999999999999)]


def timed(text, step=0.3, start=0.0):
    return [(w, start + i * step, start + (i + 1) * step) for i, w in enumerate(text.split())]


def test_captions_follow_phrases():
    def pieces(ws, **kw):
        return [" ".join(w[0] for w in c) for c in chunk(ws, **kw)]
    assert pieces(timed("Wo toh atak gaya rocket, rocket atak gaya")) == ["Wo toh atak gaya", "rocket,", "rocket atak gaya"] \
        or pieces(timed("Wo toh atak gaya rocket, rocket atak gaya")) == ["Wo toh atak gaya rocket,", "rocket atak gaya"]
    assert pieces(timed("Great. Let's decorate this castle.", 0.2))[0] != "Great."  # 0.2 s alone would only flash
    assert pieces(timed("Pehli baar jeet li humne.", 0.4)) == ["Pehli baar", "jeet li humne."]
    assert pieces([*timed("Oh wow"), *timed("Raja ka ghar", start=5)]) == ["Oh wow", "Raja ka ghar"]
    assert len(pieces(timed("a b c d"), cuts=[0.6])) == 2
    for c in chunk(timed("hum sabko kal subah nadi ke paas milna hai kyunki wahan ek naya pul ban raha hai")):
        assert len(" ".join(w[0] for w in c)) <= 26


def test_captions_never_overlap_and_hook_is_present():
    text = ass_text([("a", 0, 1), ("b.", 1, 2), ("c", 2.1, 3)], "Hook {x}", [(5, 7, "The end")])
    ev = [l.split(",")[1:3] for l in text.splitlines() if ",Word," in l]
    assert all(a[1] <= b[0] for a, b in zip(ev, ev[1:]))
    assert "Hook (x)" in text
    assert "0:00:05.00,0:00:07.00,Hook" in text and "The end" in text


def test_banners_wait_for_each_other():
    text = ass_text([], "Hook", [(2.2, 5, "b"), (2, 3.8, "a")], hook_s=2)
    assert [l.split(",")[1:3] for l in text.splitlines() if ",Hook,," in l] == \
        [["0:00:00.00", "0:00:02.00"], ["0:00:02.00", "0:00:03.80"], ["0:00:03.80", "0:00:06.60"]]


def test_zoom_expr():
    assert zoom_expr([]) == "1"
    assert "between(t,2.00,3.60)" in zoom_expr([2])


def clip(**kw):
    return {"id": "a", "hook": "h", "segments": [[0, 20], [30, 40]], **kw}


@pytest.mark.parametrize("bad", [
    {"id": "../a"}, {"segments": [[0, 190]]}, {"segments": [[9, 5], [10, 30]]}, {"segments": []}, {"hook": ""}, {"id": ""},
])
def test_check_flags_bad_clips(bad):
    assert check(clip()) == ""
    assert check(clip(**bad))


def test_small_slips_are_repaired():
    c = clip(notes=[[18, 25, "half out"], [24, 28, "gone"], [1, 3, "fine"]], wide=[[25, 28], [5, 6]])
    assert len(reels.repair(c)) == 2
    assert c["notes"] == [[18, 20, "half out"], [1, 3, "fine"]] and c["wide"] == [[5, 6]]


def test_plan_problems_say_what_to_do_next():
    base = {"src": "a", "cam": None, "clips": [clip()]}
    for bad in ({"clips": []}, {**base, "url": "https://youtu.be/abcdefghijk"}, {**base, "clips": [clip(), clip()]}):
        with pytest.raises(RuntimeError, match="NEXT:"):
            reels.check_plan(bad)
    moved = {**base, "cam": [1800, 900, 200, 1.2]}
    reels.check_plan(moved)
    assert moved["cam"] == [1720, 880, 200, 1.2]


def test_one_bad_clip_does_not_stop_the_others(monkeypatch, tmp_path):
    monkeypatch.setattr(reels, "seconds", lambda src: 999)
    monkeypatch.setattr(reels, "ROOT", tmp_path)
    (tmp_path / "a").write_text("")
    def render(src, c, cam, out, parts):
        if c["id"] == "breaks":
            raise RuntimeError("boom")
        out.write_bytes(b"x")
        return out
    monkeypatch.setattr(reels, "render_reel", render)
    monkeypatch.setattr(reels, "report", lambda done, *_: [f"{p.name} ok" for p in done])
    f = tmp_path / "plan.json"
    (tmp_path / "speech.json").write_text("[]")
    f.write_text(json.dumps({"src": "a", "cam": None, "clips": [clip(id="short", segments=[[0, 2]]), clip(id="breaks"), clip(id="good")]}))
    assert [x for x in reels.render_plan(f) if "EMPTY" not in x and "AFTER" not in x] == ["short FAILED: 2s long, want 8-175", "breaks FAILED: boom", "good.mp4 ok"]
    assert reels.render_plan(f, missing=True)[-1] == "breaks FAILED: boom"


def test_progress_prints_few_lines(capsys):
    bar = Progress("voice", 1000)
    for _ in range(1000):
        bar.add()
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 11 and lines[1].startswith("  voice [#---------] 10%") and lines[-1].startswith("  voice [##########] 100%")


def test_dropped_downloads_are_retried_but_a_bot_check_is_not(monkeypatch):
    calls = []

    def fake(error, good_after):
        def ask(*a, show=False):
            calls.append(1)
            if len(calls) <= good_after:
                raise RuntimeError(error)
            return "ok"
        calls.clear()
        monkeypatch.setattr(scout, "ask_youtube", ask)
    monkeypatch.setattr(scout.time, "sleep", lambda s: None)
    fake("HTTP Error 403: Forbidden", 2)
    assert scout.youtube("x") == "ok" and len(calls) == 3
    for error, tries in (("HTTP Error 403: Forbidden", 4), ("YouTube is refusing downloads", 1)):
        fake(error, 99)
        with pytest.raises(RuntimeError):
            scout.youtube("x")
        assert len(calls) == tries


def test_missing_pieces_are_fetched_again_with_a_new_link(monkeypatch, tmp_path):
    links, tried = iter(["old", "new"]), []

    def part(link, audio, seg, out):
        tried.append((link, seg[0]))
        if link == "old" and seg[0] == 5:
            raise RuntimeError("HTTP Error 403")
        out.write_bytes(b"x")
    monkeypatch.setattr(reels, "youtube", lambda *a: next(links))
    monkeypatch.setattr(reels, "fetch_part", part)
    monkeypatch.setattr(reels.time, "sleep", lambda s: None)
    assert reels.fetch("https://youtu.be/abcdefghij_", tmp_path, [[1, 2], [5, 6]], tmp_path / "p") == {}
    assert sorted(tried) == [("new", 5), ("old", 1), ("old", 5)]


def test_video_id():
    for u in ("https://www.youtube.com/watch?v=abcdefghij_&list=PL1", "https://youtu.be/abcdefghij_?t=4", "https://youtube.com/live/abcdefghij_"):
        assert video_id(u) == "abcdefghij_"
    with pytest.raises(RuntimeError):
        video_id("https://example.com")


def test_utterances_split_on_pause_and_speaker(tmp_path):
    f = tmp_path / "c.json3"
    segs = [{"utf8": "hi"}, {"utf8": " bhai", "tOffsetMs": 400}, {"utf8": ">> yes", "tOffsetMs": 900}, {"utf8": "\n"}]
    f.write_text(json.dumps({"events": [{"tStartMs": 61000, "segs": segs}, {"tStartMs": 70000, "segs": [{"utf8": "later"}]},
                                        {"tStartMs": 71000}]}))
    assert [(u[0], u[2]) for u in utterances(f)] == [(61.0, "hi bhai"), (61.9, "yes"), (70.0, "later")]


def test_script_lines_mark_speaker_and_dark_scenes():
    got = script_lines([[0, 2, "my [ __ ] car"], [5, 6, "x" * 40], [7, 8, "y" * 40]], ["A", "g", "g"], np.array([90, 5]))
    assert got == ["0.0+2.0 my # car", "5g* " + "x" * 40 + " " + "y" * 19]
    assert script_lines([[3, 4, "oh"]], ["?"], np.array([90])) == ["3.0? oh"]


def test_notes_and_wide_spans_that_touch_the_teaser():
    c = {"segments": [[30, 40], [45, 60]], "teaser": [50, 52.5], "notes": [[51.5, 54, "n"]]}
    assert banners(c) == [(2.5, 3.8, "Moments earlier..."), (19.0, 21.5, "n")]
    assert overlaps([[51, 54]], reels.all_segments(c)) == [(1.0, 2.5), (18.5, 21.5)]


def test_render_flags_silence_and_keeps_old_reel_on_failure(tmp_path):
    src = tmp_path / "s.mp4"
    ffmpeg("-f", "lavfi", "-i", "testsrc2=s=640x360:r=30:d=10", "-f", "lavfi", "-i", "sine=d=10", "-shortest", src)
    clip = {"hook": "h", "segments": [[1, 4], [5, 8]], "teaser": [6, 7], "words": [["hi", 1, 2]]}
    out = reels.render_reel(src, clip, [100, 100, 200], tmp_path / "r.mp4", None)
    assert reels.problems(out, 7) == []
    ffmpeg("-i", out, "-af", "volume=0", "-c:v", "copy", tmp_path / "quiet.mp4")
    assert reels.problems(tmp_path / "quiet.mp4", 9) == ["LENGTH 7.0s, want 9.0s", "LENGTH of the picture 7.0s, want 9.0s", "SILENT"]
    before = out.read_bytes()
    with pytest.raises(RuntimeError):
        reels.render_reel(tmp_path / "gone.mp4", clip, None, out, None)
    assert out.read_bytes() == before


SAID = [[10.0, "बारिश"], [10.3, "आते"], [10.6, "ही"], [10.8, "भागे"], [12.0, "कैमरा"], [12.4, "को"], [12.6, "रिकॉर्डर"], [13.1, "बनाओ"]]


def test_roman_words_take_the_time_they_were_spoken():
    timed, fit, _ = speech.line_up("Baarish aate hi bhaage, camera ko recorder banao", SAID)
    assert [w[1] for w in timed] == [t for t, _ in SAID] and fit > 0.8
    # one word spelled as two, and one word YouTube missed: the others keep their time
    timed, *_ = speech.line_up("Baarish aate hi bhaage yaar camera ko re corder banao", SAID)
    at = {w: t for w, t, _ in timed}
    assert at["bhaage"] == 10.8 and 10.8 < at["yaar"] < 12.0 and at["camera"] == 12.0 and at["banao"] == 13.1
    assert all(a[1] <= b[1] and a[2] <= b[1] + 1e-9 for a, b in zip(timed, timed[1:]))


def test_every_spoken_line_needs_its_own_text():
    lines = [{"t": 10.0, "end": 13.7, "who": "A", "words": SAID}, {"t": 20.0, "end": 21, "who": "?", "words": [[20.0, "oh"]]},
             {"t": 22.0, "end": 23, "who": "g", "words": [[22.0, "Robin"]]}, {"t": 24.0, "end": 25, "who": "A", "words": [[24.0, "nice"], [24.4, "[ __ ]"]]},
             {"t": 90.0, "end": 91, "who": "A", "words": [[90.0, "elsewhere"]]}]
    words, bad = speech.captions(lines, {}, {"a": [[9, 30]]})
    assert len(bad) == 2 and "speaker unsure" in bad[1] and [w[0] for w in words[24.0]] == ["nice", "****"]
    full = {"10.0": "Baarish aate hi bhaage, camera ko recorder banao", "20.0": ""}
    words, bad = speech.captions(lines, full, {"a": [[9, 30]]})
    assert not bad and sorted(words) == [10.0, 24.0]
    for wrong in ("Baarish aate", "Please put the lamp on the table"):
        assert len(speech.captions(lines, {**full, "10.0": wrong}, {"a": [[9, 30]]})[1]) == 1


def test_cuts_never_split_a_word_or_a_phrase():
    line = speech.phrases([[["let's", 5.0, 5.3], ["decorate", 5.3, 6.0], ["this.", 6.0, 6.4], ["Nice", 6.5, 7.0]]])
    assert [len(p) for p in line] == [3, 1]
    assert speech.whole_phrases([[1, 5.2], [5.25, 9]], line) == [[1, 9]]
    assert speech.whole_phrases([[1, 5.2]], line) == [[1, 6.5]]
    long = [[["a", 5.0, 5.5], ["b", 5.5, 6.0], ["c", 9.0, 9.5]]]
    assert speech.whole_phrases([[5.7, 5.8]], long, reach=0) == [[5.45, 6.0500]]


def test_cut_lengths_are_whole_frames():
    for s, e in speech.whole_phrases([[1.013, 4.027], [7.7, 9.111]], []):
        assert abs((e - s) * 30 - round((e - s) * 30)) < 0.01


def test_swearing_is_always_starred():
    assert speech.masked("Fucking bitch motherfucker") == "F**king b**ch motherf**ker" and "**" in speech.masked("bhenchod") and speech.masked("ganda landed Chutney") == "ganda landed Chutney" and speech.masked("Chai thandi hai") == "Chai thandi hai"


def test_dead_time_is_reported():
    c = {"segments": [[0, 40]], "words": [["a", 1, 2], ["b", 5, 6], ["c", 30, 31]]}
    assert reels.empty_spans(c) == ["6-30", "31-40"]
    assert reels.empty_spans({**c, "notes": [[12, 14, "n"], [20, 22, "m"], [34, 38, "end"]]}) == []


def test_hindi_letters_have_the_right_sound():
    for roman, hindi in (("gaya", "गया"), ("gaadi", "गाड़ी"), ("khatam", "ख़त्म"), ("jaana", "जाना"), ("zyada", "ज़्यादा"), ("phone", "फ़ोन"), ("ladai", "लड़ाई")):
        assert speech.alike(roman, hindi) >= 0.6, (roman, hindi)
    assert speech.alike("6", "छह") >= 0.5 and speech.alike("gaya", "मेरा") < 0.5


def test_wrong_types_cost_one_clip_and_are_named():
    for bad in ({"segments": [1, 2]}, {"segments": [["a", 2]]}, {"teaser": 5.0}, {"notes": [[1, 2]]}, {"zooms": ["x"]}, {"gamma": "bright"}, {"segments": [[1, 2, 3]]}):
        assert "not written as in the plan format" in check(clip(**bad)), bad
    assert check(clip(hook=6, id=1, rewind=None, teaser=None, wide=None, gamma=None)) == ""
    for bad in ({"cam": [1, 2]}, {"cam": ["a", 2, 3]}, {"lines": []}, {"lines": {"1500g": "x"}}, {"clips": []}):
        with pytest.raises(RuntimeError, match="NEXT:"):
            reels.check_plan({"src": "a", "cam": None, "clips": [clip()], **bad})


def test_moved_cuts_ask_for_the_lines_they_reach(tmp_path, monkeypatch):
    # the cut at 10.2 is inside a line whose words start before the segment, and finishing it reaches the next one
    monkeypatch.setattr(reels, "ROOT", tmp_path)
    monkeypatch.setattr(reels, "seconds", lambda src: 999)
    (tmp_path / "a").write_text("")
    said = [{"t": 9.9, "end": 10.5, "who": "A", "words": [[9.9, "दैट"], [10.1, "है"]]}]
    (tmp_path / "speech.json").write_text(json.dumps(said))
    f = tmp_path / "plan.json"
    f.write_text(json.dumps({"src": "a", "cam": None, "clips": [clip(segments=[[10.2, 30]])]}))
    with pytest.raises(RuntimeError, match="9.9"):
        reels.render_plan(f)


def test_lines_never_share_a_start(tmp_path):
    f = tmp_path / "c.json3"
    f.write_text(json.dumps({"events": [{"tStartMs": 1000, "segs": [{"utf8": ">> Come on."}]}, {"tStartMs": 1050, "segs": [{"utf8": ">> Okay."}]}]}))
    a, b = utterances(f)
    assert b[0] - a[0] > 0.19 and b[1] > b[0]


def test_left_out_words_are_refused():
    line = [{"t": 0.0, "end": 5, "who": "A", "words": [[i * 0.4, w] for i, w in enumerate("कल सुबह हम सब मिलकर पुराना पुल ठीक करेंगे".split())]}]
    full = "Kal subah hum sab milkar purana pul theek karenge"
    assert not speech.captions(line, {"0": full}, {"a": [[0, 9]]})[1]
    assert speech.captions(line, {"0": "Kal subah hum sab milkar purana"}, {"a": [[0, 9]]})[1]


def test_film_bars_are_found_and_blacks_stay_black(tmp_path):
    src = tmp_path / "s.mp4"
    ffmpeg("-f", "lavfi", "-i", "color=gray:s=640x360:r=30:d=10", "-f", "lavfi", "-i", "sine=d=10", "-vf",
           "drawbox=0:0:640:36:black:fill:enable='gte(t,4)',drawbox=0:324:640:36:black:fill:enable='gte(t,4)'", "-shortest", src)
    (a, b, share), = reels.bars(src, [[2, 8]])
    assert abs(a - 2) < 0.3 and abs(b - 6) < 0.3 and abs(share - 0.1) < 0.02
    out = reels.render_reel(src, {"hook": "h", "segments": [[2, 8]], "words": [], "gamma": 1.6, "pan": [[6, 7, 1312]]}, None, tmp_path / "r.mp4", None)
    raw = ffmpeg("-ss", "5", "-i", out, "-frames:v", "1", "-vf", "scale=108:192,format=gray", "-f", "rawvideo", "-").stdout
    assert raw[191 * 108 + 54] > 60  # the bar at the bottom is zoomed away


def test_captions_do_not_end_on_a_small_word():
    for c in chunk(timed("You have to water all the plants, each one of the pots.", 0.4)):
        assert c[-1][0].lower() not in reels.LEADS and c[-1][0] != c[0][0]


def test_helper_verbs_stay_with_their_verb_and_shouting_is_calmed():
    assert [" ".join(w[0] for w in c) for c in chunk(timed("Kya kamaal kar diya dost ne.", 0.4))] == ["Kya kamaal", "kar diya dost ne."]
    said = [{"t": 0.0, "end": 2, "who": "A", "words": [[0.0, "I"], [0.3, "AM"], [0.6, "WAITING,"], [0.9, "BOB."], [1.2, "Falcon"], [1.5, "XR."]]}]
    assert [w[0] for w in speech.captions(said, {}, {"a": [[0, 9]]})[0][0.0]] == ["I", "am", "waiting,", "bob.", "Falcon", "XR."]


def some_voices():
    # three people in 60 minutes: the streamer all through, two characters in one scene each
    rng, people = np.random.default_rng(1), np.eye(64)[:3]
    who = [0 if m % 2 else 1 if m < 20 else 2 if m > 45 else 0 for m in range(60) for _ in range(4)]
    spans = [[m * 15.0, m * 15.0 + 2, f"line {m}"] for m in range(240)]
    v = np.array([people[w] + rng.normal(0, 0.06, 64) for w in who])
    return v / np.linalg.norm(v, axis=1, keepdims=True), spans, np.array(who)


def test_the_streamer_is_the_voice_heard_everywhere():
    v, spans, who = some_voices()
    found = voices.groups(v, spans)
    assert len(found) == 3 and set(who[found[0]]) == {0}
    assert voices.samples(found, spans).startswith("VOICE 1: ")
    labels = np.array(voices.label(v, voices.print_of(v, found[0])))
    assert (labels[who == 0] == "A").all() and (labels[who != 0] == "g").all()


def test_silence_has_no_voice_and_short_lines_are_unsure():
    assert voices.groups(np.zeros((3, 8)), [[0, 2, "a"], [3, 5, "b"], [6, 8, "c"]]) == []
    assert voices.label(np.zeros((1, 8)), np.ones(8)) == ["?"]


def test_a_video_file_goes_from_unknown_voice_to_script(tmp_path, monkeypatch):
    monkeypatch.setattr(scout, "ROOT", tmp_path)
    src = tmp_path / "My stream!.mp4"
    ffmpeg("-f", "lavfi", "-i", "testsrc2=s=640x360:r=10:d=60", "-f", "lavfi", "-i", "sine=d=60", "-shortest", src)
    (tmp_path / "My stream!.json3").write_text(json.dumps({"events": [{"tStartMs": t * 1000, "segs": [{"utf8": "hello"}, {"utf8": " there", "tOffsetMs": 1300}]}
                                                                     for t in range(0, 56, 4)]}))
    (tmp_path / "STYLE.md").write_text("Be dry.")
    vec = np.eye(8)[[0 if i % 3 else 1 for i in range(14)]]
    monkeypatch.setattr(voices, "embed", lambda *a: vec)
    first = scout.prep(str(src))
    assert first.name == "voices.txt" and first.parent.name.startswith("My-stream-")
    text = scout.prep(str(src), [1]).read_text()
    assert "url:" not in text and "Be dry." in text and "0.0+" in text and "g hello" in text
    with pytest.raises(RuntimeError, match="no voice 9"):
        scout.prep(str(src), [9])
    assert scout.prep(str(src)).name == "script.txt"  # known from now on
    assert not list((tmp_path / "RESULTS").rglob("*.npy"))


def test_odd_shapes_and_bad_sources_are_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(scout, "ROOT", tmp_path)
    src = tmp_path / "tall.mp4"
    ffmpeg("-f", "lavfi", "-i", "testsrc2=s=360x640:r=10:d=2", "-f", "lavfi", "-i", "sine=d=2", src)
    src.with_suffix(".json3").write_text('{"events": []}')
    with pytest.raises(RuntimeError, match="16:9"):
        scout.prep(str(src))
    with pytest.raises(RuntimeError, match="neither a link"):
        scout.prep("https://example.com/x")


def test_what_follows_a_reel_is_shown(tmp_path):
    said = [{"t": 21.0, "end": 22, "who": "g", "words": [[21.0, "Is this from the museum?"]]}, {"t": 50.0, "end": 51, "who": "A", "words": [[50.0, "later"]]}]
    assert reels.aftermath({"id": "a", "segments": [[5, 20]]}, said) == "a AFTER the end (20s): 21.0g Is this from the museum?"
    src = tmp_path / "s.mp4"
    ffmpeg("-f", "lavfi", "-i", "testsrc2=s=640x360:r=10:d=12", "-f", "lavfi", "-i", "sine=d=12", "-shortest", src)
    out = reels.render_reel(src, {"hook": "h", "segments": [[0, 4]], "words": []}, None, tmp_path / "r.mp4", None)
    assert reels.report({out: 4}, tmp_path / "c.jpg", src, {out: 4})[0].startswith("r.mp4 4s")
    raw = ffmpeg("-i", tmp_path / "c.jpg", "-vf", "format=gray", "-f", "rawvideo", "-").stdout
    strip = np.frombuffer(raw, np.uint8).reshape(256 + 113 + (256 + 113) % 2 * 0, -1)[256:]
    assert strip[:, :900].std() > 20 and strip[20:, 1300:1900].max() < 60  # frames while the video lasts, black after it


def test_highlights_do_not_flicker():
    text = ass_text([["What", 0.0, 0.05], ["the", 0.05, 0.1], ["hell?", 0.1, 0.6]], "h")
    steps = [x.split(",")[1:3] for x in text.splitlines() if ",Word," in x]
    assert len(steps) == 1 and steps[0][0] == "0:00:00.00"


def test_a_dropped_reel_leaves_the_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(reels, "seconds", lambda src: 999)
    monkeypatch.setattr(reels, "ROOT", tmp_path)
    for f, text in (("a", ""), ("speech.json", "[]"), ("good.mp4", "x"), ("bad.mp4", "x"),
                    ("plan.json", json.dumps({"src": "a", "cam": None, "clips": [clip(id="good"), clip(id="bad", drop=True)]}))):
        (tmp_path / f).write_text(text)
    assert reels.render_plan(tmp_path / "plan.json", missing=True) == ["nothing left to make: every reel in the plan exists"]
    assert not (tmp_path / "bad.mp4").exists() and (tmp_path / "left-out" / "bad.mp4").exists() and (tmp_path / "good.mp4").exists()


def test_look_has_small_and_big_frames(tmp_path):
    src = tmp_path / "s.mp4"
    ffmpeg("-f", "lavfi", "-i", "testsrc2=s=640x360:r=10:d=20", src)
    for big, size in ((False, "1920x216"), (True, "1920x540")):
        out = scout.look(src, [2, 8], tmp_path / "l.jpg", 0, 9, big)
        assert size in ffmpeg("-i", out, "-f", "null", "-").stderr.decode()


def test_a_video_file_is_transcribed_in_parts(tmp_path, monkeypatch):
    from types import ModuleType, SimpleNamespace as N
    heard = []

    class Model:
        def __init__(self, *a, **k): pass

        def transcribe(self, wav, **k):
            assert isinstance(wav, np.ndarray) and wav.dtype == np.float32  # never a file: its own reader breaks with new libraries
            heard.append(len(wav))
            return [N(start=1.0, end=2.0, words=[N(word=" Y", start=1.0), N(word="'all", start=1.2), N(word=" go", start=1.6)])], None

    fake = ModuleType("faster_whisper")
    fake.WhisperModel = Model
    monkeypatch.setitem(sys.modules, "faster_whisper", fake)
    src = tmp_path / "s.mp4"
    ffmpeg("-f", "lavfi", "-i", "color=s=64x36:r=1:d=1230", "-f", "lavfi", "-i", "sine=d=1230", "-shortest", src)
    scout.transcribe(src, tmp_path / "s.json3")
    said = scout.utterances(tmp_path / "s.json3")
    assert len(heard) == 2 and [round(u[0]) for u in said] == [1, 1201]
    assert [w for _, w in said[0][3]] == ["Y'all", "go"]


def test_text_from_a_plan_never_becomes_a_ytdlp_option(tmp_path, monkeypatch):
    asked = []
    monkeypatch.setattr(reels.time, "sleep", lambda s: None)
    monkeypatch.setattr(reels, "youtube", lambda *a, **k: asked.append(a) or "link")
    monkeypatch.setattr(reels, "fetch_part", lambda *a: None)
    reels.fetch("--config-locations=RESULTS/x?v=abcdefghij_", tmp_path, [[1, 2]], tmp_path / "x" / "p")
    assert asked[0][-1] == "https://www.youtube.com/watch?v=abcdefghij_"


def test_commands_write_in_results_only(tmp_path):
    import run
    assert run.in_results(scout.ROOT / "RESULTS" / "reels" / "x" / "l.jpg")
    for bad in (tmp_path / "x.jpg", scout.ROOT / "RESULTS" / ".." / "README.md"):
        with pytest.raises(RuntimeError, match="outside"):
            run.in_results(bad)


def recording(path, words, sound=True):
    path.parent.mkdir(exist_ok=True)
    ffmpeg("-f", "lavfi", "-i", "testsrc2=s=640x360:r=5:d=60", *(["-f", "lavfi", "-i", "sine=d=60", "-shortest"] if sound else []), path)
    path.with_suffix(".json3").write_text(json.dumps({"events": [{"tStartMs": t * 1500, "segs": [{"utf8": words}, {"utf8": " there", "tOffsetMs": 1250}]} for t in range(0, 40, 2)]}))
    return path


def test_same_file_name_is_not_the_same_video(tmp_path, monkeypatch):
    monkeypatch.setattr(scout, "ROOT", tmp_path)
    monkeypatch.setattr(voices, "embed", lambda wav, spans, *a: np.eye(8)[[0] * len(spans)])
    one, two = (scout.prep(str(recording(tmp_path / who / "stream.mp4", who)), [1]) for who in ("alice", "bob"))
    assert one != two and "bob" in two.read_text() and "alice" not in two.read_text()
    with pytest.raises(RuntimeError, match="no sound"):
        scout.prep(str(recording(tmp_path / "c" / "mute.mp4", "x", sound=False)))


def test_a_wrong_voice_is_noticed_and_can_be_corrected(tmp_path, monkeypatch):
    monkeypatch.setattr(scout, "ROOT", tmp_path)
    src = recording(tmp_path / "v" / "s.mp4", "hi")
    monkeypatch.setattr(scout, "download", lambda url: (src, src.with_suffix(".json3"), "abcdefghij_", "channel"))
    rare = np.eye(8)[[0] * 14 + [1] * 6]
    monkeypatch.setattr(voices, "embed", lambda *a: rare)
    known = tmp_path / "DATA" / "voice" / "channel.npy"
    known.parent.mkdir(parents=True)
    np.save(known, np.eye(8)[7])  # somebody who is not heard here
    assert scout.prep("link").name == "voices.txt"
    for _ in range(2):  # the choice is kept the next time, although the channel has another print
        speech_file = scout.prep("link", [2] if _ == 0 else []).parent / "speech.json"
        assert [u["who"] for u in json.loads(speech_file.read_text())].count("A") == 6
    scout.prep("link", [1, 2])  # two hosts
    assert [u["who"] for u in json.loads(speech_file.read_text())].count("A") == 20 and np.load(known).shape == (2, 8)


def test_captions_end_where_a_thought_ends():
    def pieces(ws, **kw):
        return [" ".join(w[0] for w in c) for c in chunk(ws, **kw)]
    # "I", a breath, then the rest: one sentence, and its first word does not hang on to the sentence before
    assert pieces([("That", 0, .3), ("was", .3, .6), ("close.", .6, 1), ("I", 1, 1.3), ("saw", 2.3, 2.6), ("it", 2.6, 2.8), ("coming.", 2.8, 3.3)]) == ["That was close.", "I saw it coming."]
    assert pieces([("This", 0, .3), ("box", .3, .6), ("is", .6, .8), ("huge.", .8, 1.2), ("Yeah,", 1.2, 1.5), ("like", 1.5, 1.8), ("a", 1.8, 1.9), ("house.", 1.9, 2.4)]) \
        == ["This box is huge.", "Yeah, like a house."]
    # one last word after a breath is not left alone
    assert pieces([("we", 0, .3), ("are", .3, .5), ("running", .5, .9), ("very", .9, 1.2), ("far", 1.2, 1.4), ("away.", 2.2, 2.6)])[-1] != "away."


def test_a_word_cut_off_at_once_is_not_shown():
    assert [w[0] for w in map_words([["nice", 10, 10.4], ["Oh,", 13.9, 14.2]], SEGS)] == ["nice"]


def test_full_shows_the_whole_width(tmp_path):
    src = tmp_path / "s.mp4"  # white text at both edges of a black screen
    ffmpeg("-f", "lavfi", "-i", "color=black:s=640x360:r=30:d=10", "-f", "lavfi", "-i", "sine=d=10", "-vf",
           "drawbox=0:0:40:360:white:fill,drawbox=600:0:40:360:white:fill", "-shortest", src)
    c = clip(segments=[[0, 9]], full=[[4, 6]], words=[])
    assert check(c) == ""
    out = reels.render_reel(src, c, None, tmp_path / "r.mp4", None)

    def edge(t):
        raw = ffmpeg("-ss", t, "-i", out, "-frames:v", "1", "-vf", "scale=108:192,format=gray", "-f", "rawvideo", "-").stdout
        return raw[96 * 108 + 2], raw[96 * 108 + 105]
    assert max(edge(3)) < 40 and min(edge(5)) > 200 and max(edge(7)) < 40
    assert "wrong" not in check(clip(full=[[1, 2]])) and check(clip(full=["x"]))


def test_a_correction_that_was_never_rendered_is_not_forgotten(tmp_path, monkeypatch):
    made = []
    monkeypatch.setattr(reels, "seconds", lambda src: 999)
    monkeypatch.setattr(reels, "ROOT", tmp_path)
    monkeypatch.setattr(reels, "report", lambda done, *_: [])
    monkeypatch.setattr(reels, "render_reel", lambda src, c, cam, out, parts: made.append(c["id"]) or out.write_text("x") and out)
    (tmp_path / "a").write_text("")
    (tmp_path / "speech.json").write_text("[]")

    def run(**change):
        (tmp_path / "plan.json").write_text(json.dumps({"src": "a", "cam": None, "clips": [clip(id="one"), clip(id="two", **change)]}))
        made.clear()
        reels.render_plan(tmp_path / "plan.json", missing=True)
        return list(made)
    assert run() == ["one", "two"] and run() == [] and run(title="new") == []
    assert run(hook="Better hook") == ["two"] and run(hook="Better hook") == []


def test_a_shorter_cut_comes_from_the_piece_on_disk(tmp_path, monkeypatch):
    monkeypatch.setattr(reels, "youtube", lambda *a, **k: pytest.fail("asked YouTube for something that is already here"))
    long = reels.part_file(tmp_path / "x" / "parts", [10.0, 16.0])
    long.parent.mkdir(parents=True)  # black, white from second 13 on
    ffmpeg("-f", "lavfi", "-i", "color=black:s=320x180:r=30:d=6", "-f", "lavfi", "-i", "sine=d=6", "-vf", "drawbox=c=white:t=fill:enable='gte(t,3)'", "-shortest", long)
    assert reels.fetch("https://youtu.be/abcdefghij_", tmp_path, [[12.0, 15.0]], long.parent) == {}
    new = reels.part_file(long.parent, [12.0, 15.0])
    assert abs(scout.seconds(new) - 3) < 0.1
    raw = ffmpeg("-i", new, "-vf", "scale=1:1,format=gray", "-f", "rawvideo", "-").stdout
    assert abs(next(i for i, v in enumerate(raw) if v > 128) - 30) <= 1  # the change is where it belongs


def test_a_failed_correction_does_not_leave_the_draft_behind(tmp_path, monkeypatch):
    monkeypatch.setattr(reels, "seconds", lambda src: 999)
    monkeypatch.setattr(reels, "ROOT", tmp_path)

    def refuse(*a):
        raise RuntimeError("refused")
    monkeypatch.setattr(reels, "render_reel", refuse)
    for f, text in (("a", ""), ("speech.json", "[]"), ("one.mp4", "draft"), ("plan.json", json.dumps({"src": "a", "cam": None, "clips": [clip(id="one")]}))):
        (tmp_path / f).write_text(text)
    (tmp_path / "captions").mkdir()
    (tmp_path / "captions" / "one.json").write_text("the first plan")
    said = reels.render_plan(tmp_path / "plan.json")
    assert any("FAILED: refused" in x and "left-out" in x for x in said)
    assert not (tmp_path / "one.mp4").exists() and (tmp_path / "left-out" / "one.mp4").exists()


def test_a_reel_carries_nothing_about_the_recording(tmp_path):
    src = tmp_path / "s.mp4"
    ffmpeg("-f", "lavfi", "-i", "testsrc2=s=640x360:r=30:d=4", "-f", "lavfi", "-i", "sine=d=4", "-shortest", "-metadata", "title=zebrafish title",
           "-metadata", "comment=zebrafish comment", "-metadata", "location=+10.0000+020.0000/", src)
    assert "zebrafish title" in ffmpeg("-i", src, "-t", "0", "-f", "null", "-").stderr.decode()
    out = reels.render_reel(src, {"hook": "h", "segments": [[0, 3]], "words": []}, None, tmp_path / "r.mp4", None)
    said = ffmpeg("-i", out, "-t", "0", "-f", "null", "-").stderr.decode()
    assert "zebrafish" not in said and "location" not in said and b"zebrafish" not in out.read_bytes() and b"+10.0000" not in out.read_bytes()


def test_a_new_link_gets_time_before_it_is_used(tmp_path, monkeypatch):
    clock = [0]  # like YouTube: a link is refused for its first seconds
    monkeypatch.setattr(reels.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s))
    made = []
    monkeypatch.setattr(reels, "youtube", lambda *a, **k: made.append(clock[0]) or f"link{clock[0]}")

    def part(link, *a):
        if clock[0] - float(link[4:]) < 2:
            raise RuntimeError("403")
    monkeypatch.setattr(reels, "fetch_part", part)
    assert reels.fetch("https://youtu.be/abcdefghij_", tmp_path, [[1, 2], [5, 6]], tmp_path / "p") == {} and len(made) == 1


def test_review_sheet_marks_stream_seconds(tmp_path, monkeypatch):
    monkeypatch.setattr(reels, "ROOT", tmp_path)
    r = tmp_path / "RESULTS" / "reels" / "v"
    r.mkdir(parents=True)
    ffmpeg("-f", "lavfi", "-i", "testsrc2=s=180x320:r=10:d=9", r / "a.mp4")
    (r / "plan.json").write_text(json.dumps({"clips": [{"id": "a", "teaser": [50, 52], "segments": [[10, 13], [20, 24]]}]}))
    out = reels.review_sheet(r / "a.mp4")
    assert out[0].startswith("a.mp4 9.0s; reel second -> stream seconds: 0.0 -> 50.0-52.0, 2.0 -> 10.0-13.0, 5.0 -> 20.0-24.0")
    assert (r / "frames-a.jpg").stat().st_size > 1000
    (r / "b.mp4").write_bytes((r / "a.mp4").read_bytes())
    with pytest.raises(RuntimeError, match="not in plan.json"):
        reels.review_sheet(r / "b.mp4")


def test_a_cut_does_not_open_on_the_tail_of_a_sentence():
    said = [[["Ye", 290.0, 290.3], ["iska", 294.0, 294.4], ["scooter.", 294.45, 295.0]], [["Next", 295.6, 296.0], ["one", 296.0, 296.3]]]
    assert speech.whole_phrases([[294.5, 297.5]], said)[0][0] == 295.05
    assert speech.whole_phrases([[290.5, 297.5]], said)[0][0] == 289.9


def test_a_caption_does_not_start_with_hai():
    starts = [100.08, 100.4, 100.52, 100.76, 100.92, 101.02, 101.28, 101.96]
    words = [[w, a, b] for w, a, b in zip("paani kyon aa raha hai is ghar mein?".split(), starts, starts[1:] + [102.4])]
    assert all(c[0][0] != "hai" for c in chunk(words))


def test_a_short_word_still_lights_up():
    words = [["main", 1.0, 1.05], ["bhi", 1.05, 1.4], ["aaya", 1.4, 1.9]]
    lit = [l for l in ass_text(words, "hook").splitlines() if l.startswith("Dialogue: 0")]
    assert any(reels.YELLOW + "main" in l for l in lit) and len(lit) == 3


def test_a_caption_breaks_at_the_comma():
    t = [0.0, 0.2, 0.4, 0.9, 1.0, 1.1, 1.2, 1.5]
    words = [[w, a, b] for w, a, b in zip("That was close, that was a close call".split(), t, t[1:] + [1.9])]
    pieces = [" ".join(w[0] for w in c) for c in chunk(words)]
    assert pieces[0] == "That was close," and " ".join(pieces[1:]) == "that was a close call"


def test_black_frames_at_a_cut_are_trimmed(tmp_path):
    src = tmp_path / "s.mp4"
    ffmpeg("-f", "lavfi", "-i", "color=0x303030:s=320x180:r=30:d=6", "-vf", "drawbox=c=black:t=fill:enable='gte(t,4.9)'", src)
    (s, e), = reels.dark_edges(src, [[1.0, 5.0]])
    assert s == 1.0 and 4.85 < e < 4.95
    assert reels.dark_edges(src, [[1.0, 3.0]]) == [[1.0, 3.0]]


@pytest.mark.parametrize("text, bad", [("You hit me I hit you sorry", "I"), ("Milega gold toh hi toh rukunga", "hi")])
def test_a_caption_does_not_strand_a_small_word(text, bad):
    t = [round(0.25 * i, 2) for i in range(len(text.split()))]
    words = [[w, a, a + 0.22] for w, a in zip(text.split(), t)]
    pieces = chunk(words)
    assert len(pieces) > 1 and all(c[-1][0] != bad for c in pieces[:-1]) and all(c[0][0] != bad for c in pieces[1:] if bad == "hi")


def test_download_bar_starts_once(monkeypatch, capsys):
    class Fake:
        def __init__(self, *a, **kw):
            self.stdout = iter([f"@avc1 {p}%\n" for p in (0.1, 5, 30, 55, 80, 100)])

        def wait(self):
            return 0
    monkeypatch.setattr(scout.subprocess, "Popen", Fake)
    scout.ask_youtube("x", show=True)
    said = capsys.readouterr()
    assert (said.out + said.err).count("video [----------] 0%") == 1
