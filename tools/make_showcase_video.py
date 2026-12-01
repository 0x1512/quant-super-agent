#!/usr/bin/env python3
"""Render the showcase video (dual bitrate) from a self-playing HTML.

Route: playwright chromium records the page in real time (video mode hides
the HUD), producing a webm; a WAV soundtrack is synthesized in-process
(3.8: soft chord pad + scene-transition dings + gate "dong"); ffmpeg muxes
to H.264 MP4 at two bitrates with metadata (3.9).

Usage:
  python tools/make_showcase_video.py                          # v1 defaults
  python tools/make_showcase_video.py --src media/x.html --tag v2
  python tools/make_showcase_video.py --src ... --tag v4 --portrait  # 9:16
  python tools/make_showcase_video.py --src ... --check        # ffprobe only
"""
from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TMP = ROOT / "media" / "_rec"
SR = 44100
META = [
    "-metadata", "title=Quant Super Agent — 把策略做真",
    "-metadata", "artist=quant-super-agent",
    "-metadata", "comment=查重·及格线·复核·记账 — 每个数字可复算",
]


def durs_ms(src: Path) -> list[int]:
    text = src.read_text("utf-8")
    return [int(m) for m in re.findall(r"dur:(\d+)", text)]


def total_duration(src: Path) -> int:
    """Scene durations live in the HTML as dur:NNNN — sum them + tail."""
    return sum(durs_ms(src)) // 1000 + 3


def record(src: Path, portrait: bool) -> Path:
    seconds = total_duration(src)
    w, h = (1080, 1920) if portrait else (1920, 1080)
    shutil.rmtree(TMP, ignore_errors=True)
    TMP.mkdir(parents=True)
    code = f"""
from playwright.sync_api import sync_playwright
from pathlib import Path
import time
with sync_playwright() as p:
    browser = p.chromium.launch()
    ctx = browser.new_context(
        viewport={{"width": {w}, "height": {h}}},
        record_video_dir=r"{TMP}",
        record_video_size={{"width": {w}, "height": {h}}},
    )
    pg = ctx.new_page()
    pg.goto(r"file://{src}?video=1{'&portrait=1' if portrait else ''}")
    time.sleep({seconds})
    ctx.close()
    browser.close()
videos = sorted(Path(r"{TMP}").glob("*.webm"))
print(videos[-1] if videos else "NO_VIDEO")
"""
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=seconds + 120)
    out = r.stdout.strip().splitlines()[-1] if r.stdout.strip() else ""
    if not out.endswith(".webm"):
        print(r.stdout, r.stderr)
        raise SystemExit("recording failed")
    return Path(out)


def synth_audio(src: Path, wav_out: Path, narr_dir: Path | None = None) -> None:
    """v15 — continuity-first soundtrack (fixes 卡顿/断点 at scene cuts).

    v14 diagnosis (measured on the rendered mix):
      * bed sat at -38 dBFS -> every scene cut sounded like a dropout
      * narration started +0.2s into each scene -> 200ms of dead air per cut
      * per-clip single-pass loudnorm -> time-varying gain = pumping
      * duck release 120ms -> bed "breathed" between sentences
    v15:
      * bed -26 dBFS, 4-chord progression (C-G-Am-F), no 40s drone
      * narration pre-roll 80ms + equal-power 180ms crossfade into the next clip
      * static per-clip RMS gain (-20 dBFS) instead of per-clip loudnorm
      * asymmetric duck: attack 25ms / release 380ms
      * whoosh 120ms before every cut, masked by the visual crossfade
    """
    import numpy as np
    from scipy.signal import lfilter

    ms = durs_ms(src)
    total = sum(ms) / 1000 + 3.0
    n = int(total * SR)
    t = np.arange(n) / SR
    audio = np.zeros(n, dtype=np.float64)

    starts, acc = [0.0], 0
    for m in ms:
        acc += m / 1000
        starts.append(acc)
    # Per-scene handoff points: reveal the next screen slightly before the
    # current scene's audio tail. CSS crossfade lasts 380ms; 420ms gives a
    # 40ms visual overlap while retaining exact total runtime. (last sentinel
    # remains total scene time; narrator sNN begins at the corresponding scene.)
    cut_overlap = 0.42
    voice_starts = [max(0.0, x - cut_overlap) for x in starts]

    def chord(freqs: list[float], tt: np.ndarray) -> np.ndarray:
        x = np.zeros_like(tt)
        for f in freqs:
            x += np.sin(2 * np.pi * f * tt)
            x += 0.45 * np.sin(2 * np.pi * 2 * f * tt + 0.3)
            x += 0.22 * np.sin(2 * np.pi * 3 * f * tt + 0.7)
        return x

    # --- bed: 4-chord loop, 8s per chord, crossfaded; LPF 520Hz ---
    prog = ([65.41, 98.0, 130.81, 196.0],      # C
            [49.0, 98.0, 146.83, 196.0],       # G
            [55.0, 110.0, 164.81, 220.0],      # Am
            [43.65, 87.31, 130.81, 174.61])    # F
    seg = 8.0
    pad = np.zeros(n)
    nseg = int(np.ceil(total / seg)) + 1
    for k in range(nseg):
        i0 = int(k * seg * SR)
        if i0 >= n:
            break
        ln = min(int(seg * SR), n - i0)
        tt = t[i0:i0 + ln]
        c = chord(prog[k % 4], tt)
        # equal-power crossfade inside each segment: 1.2s in, 1.2s out
        f = min(int(1.2 * SR), ln // 2)
        env = np.ones(ln)
        if f > 0:
            env[:f] = np.sin(np.linspace(0, np.pi / 2, f))
            env[-f:] *= np.cos(np.linspace(0, np.pi / 2, f))
        pad[i0:i0 + ln] += c * env
    alpha = 1.0 - np.exp(-2 * np.pi * 520.0 / SR)
    pad = lfilter([alpha], [1.0, -(1.0 - alpha)], pad)
    trem = 0.92 + 0.08 * np.sin(2 * np.pi * 0.07 * t + 0.6)
    audio += pad * trem * 0.030          # ~ -26 dBFS: audible bed, no dropouts
    fi, fo = int(1.5 * SR), int(2.5 * SR)
    audio[:fi] *= np.linspace(0, 1, fi) ** 2
    audio[-fo:] *= np.linspace(1, 0, fo) ** 2

    def add_tone(at: float, freqs: list[float], dur: float, vol: float, decay: float = 6.0):
        i0 = int(at * SR)
        ln = int(dur * SR)
        if i0 >= n:
            return
        ln = min(ln, n - i0)
        tt = np.arange(ln) / SR
        env = np.exp(-decay * tt) * vol
        for f in freqs:
            audio[i0:i0 + ln] += np.sin(2 * np.pi * f * tt) * env

    def scene_index(sid: str) -> int | None:
        text = src.read_text("utf-8")
        if f'id:"{sid}"' not in text:
            return None
        return text.split(f'id:"{sid}"')[0].count("dur:")

    gate_i = next((scene_index(x) for x in ("gate", "qc") if scene_index(x)), None)
    climax_i = next((scene_index(x) for x in ("settle", "ledger", "qc") if scene_index(x)), None)

    add_tone(0.8, [261.63, 392.0], 2.0, 0.05, 2.2)
    if climax_i is not None:
        add_tone(starts[climax_i], [523.25, 784.0], 2.0, 0.05, 2.2)
    add_tone(total - 4.0, [392.0, 523.25], 2.6, 0.05, 1.8)
    if gate_i is not None:
        add_tone(starts[gate_i] + 8.2, [110.0, 55.0, 82.5], 1.4, 0.08, 3.5)

    # --- transition whoosh: 120ms before each cut, 0.32s long, band-passed noise ---
    rng = np.random.default_rng(7)
    for s in starts[1:]:
        i0 = int((s - 0.12) * SR)
        ln = int(0.32 * SR)
        if i0 < 0 or i0 >= n:
            continue
        ln = min(ln, n - i0)
        x = rng.standard_normal(ln)
        a_bp = 1.0 - np.exp(-2 * np.pi * 1800.0 / SR)
        x = lfilter([a_bp], [1.0, -(1.0 - a_bp)], x)      # LPF
        x = x - lfilter([1.0 - np.exp(-2 * np.pi * 300.0 / SR)],
                        [1.0, -(1.0 - (1.0 - np.exp(-2 * np.pi * 300.0 / SR)))], x)  # HPF
        envl = np.exp(-((np.arange(ln) / SR - 0.15) ** 2) / (2 * 0.07 ** 2))
        fin = min(int(0.08 * SR), ln)                 # smooth onset: no click
        envl[:fin] *= np.sin(np.linspace(0, np.pi / 2, fin)) ** 2
        audio[i0:i0 + ln] += x * envl * 0.014

    # --- narration ---
    if narr_dir is not None and narr_dir.is_dir():
        VOICE_AF = ("highpass=f=85,"
                    "equalizer=f=2800:t=q:w=1.2:g=2.0,"
                    "deesser=i=0.2:m=0.5:f=0.42,"
                    "equalizer=f=7500:t=q:w=1.4:g=-1.5,"
                    "acompressor=threshold=-20dB:ratio=3:attack=8:release=150:makeup=4")

        def load_mono(p: Path) -> np.ndarray:
            r = subprocess.run(
                ["ffmpeg", "-v", "quiet", "-i", str(p), "-af", VOICE_AF,
                 "-f", "f32le", "-ac", "1", "-ar", str(SR), "-"],
                capture_output=True, check=True)
            return np.frombuffer(r.stdout, dtype=np.float32).astype(np.float64)

        narr = np.zeros(n, dtype=np.float64)
        clips = sorted(narr_dir.glob("s*.mp3"))
        for i, clip in enumerate(clips[:len(starts)]):
            a = load_mono(clip)
            if len(a) == 0:
                continue
            # v15 gate: click bursts (TTS takes sometimes carry 10-20ms noise pops).
            # Measured on the RAW decode: the voice chain's makeup gain + presence
            # boost makes every clip look "hot" after processing.
            rr = subprocess.run(["ffmpeg", "-v", "quiet", "-i", str(clip),
                                 "-f", "f32le", "-ac", "1", "-ar", str(SR), "-"],
                                capture_output=True)
            raw = np.frombuffer(rr.stdout, dtype=np.float32)
            dd = np.abs(np.diff(raw))
            hot = np.where(dd > 0.25)[0]
            if len(hot):
                w = int(0.02 * SR)
                dens = max(int((dd[max(0, j - w):j + w] > 0.25).sum()) for j in hot)
                if dens >= 5:
                    print(f"[audio] ⚠ {clip.name}: click burst (n={dens} in 20ms) — regenerate this clip")
            rms = np.sqrt((a ** 2).mean()) + 1e-9
            a *= (10 ** (-20 / 20)) / rms            # static gain, no pumping
            pos = max(0.02, starts[i] - 0.08) # speech eases in ahead of its scene
            i0 = int(pos * SR)
            nxt = voice_starts[i + 1] if i + 1 < len(voice_starts) else total
            avail = int((nxt - pos - 0.04) * SR)     # end narration before next visual handoff
            ln = min(len(a), n - i0, avail)
            if ln <= 0:
                continue
            # ALWAYS fade the tail: a TTS take that ends mid-syllable leaves a
            # step discontinuity (heard as a hard "断点"), whether or not we
            # trimmed it. Trimmed clips get the longer, scene-boundary fade.
            fo = int((0.18 if ln < len(a) else 0.045) * SR)
            f = min(fo, ln // 2)
            if f > 0:
                a[ln - f:ln] *= np.cos(np.linspace(0, np.pi / 2, f))
            e = min(int(0.008 * SR), ln // 2)        # equal-power fade-in
            a[:e] *= np.sin(np.linspace(0, np.pi / 2, e))
            narr[i0:i0 + ln] += a[:ln]

        # asymmetric envelope follower: fast attack, slow release
        env0 = np.abs(narr)
        a_att = 1.0 - np.exp(-1.0 / (0.025 * SR))
        a_rel = 1.0 - np.exp(-1.0 / (0.38 * SR))
        env_f = lfilter([a_att], [1.0, -(1.0 - a_att)], env0)
        env_s = lfilter([a_rel], [1.0, -(1.0 - a_rel)], env0)
        env = np.maximum(env_f, env_s)
        duck = 1.0 - 0.55 * np.clip(env / 0.06, 0.0, 1.0)
        audio *= duck
        audio += narr

    audio = np.clip(audio, -0.95, 0.95)
    pk = np.abs(audio).max()
    if pk > 0:
        audio *= 0.82 / pk                    # peak-normalize once; 0.82 leaves AAC headroom
    pcm = (audio * 32767).astype(np.int16)
    stereo = np.repeat(pcm[:, None], 2, axis=1)
    with wave.open(str(wav_out), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(stereo.tobytes())


def transcode(webm: Path, wav: Path, hi: Path, lo: Path) -> None:
    for dst, crf, ab in ((hi, "18", "192k"), (lo, "28", "128k")):
        subprocess.run([
            "ffmpeg", "-y", "-i", str(webm), "-i", str(wav),
            "-c:v", "libx264", "-crf", crf, "-preset", "medium",
            "-pix_fmt", "yuv420p", "-r", "30",
            "-c:a", "aac", "-b:a", ab,
            "-movflags", "+faststart", *META, "-shortest", str(dst),
        ], check=True, capture_output=True)


def check(hi: Path, lo: Path, min_dur: int, portrait: bool) -> int:
    want = (1080, 1920) if portrait else (1920, 1080)
    ok = True
    for f in (hi, lo):
        if not f.exists():
            print(f"[video] ❌ missing {f.name}")
            ok = False
            continue
        p = subprocess.run(["ffprobe", "-v", "quiet", "-print_format", "json",
                            "-show_format", "-show_streams", str(f)],
                           capture_output=True, text=True, check=True)
        import json
        d = json.loads(p.stdout)
        st = d["streams"][0]
        dur = float(d["format"]["duration"])
        size = int(d["format"]["size"])
        has_audio = any(s.get("codec_type") == "audio" for s in d["streams"])
        w, h, fps = st["width"], st["height"], st["r_frame_rate"]
        print(f"[video] {f.name}: {w}x{h} @ {fps} {dur:.1f}s {size//1024//1024}MB audio={has_audio}")
        if (w, h) != want or dur < min_dur or not has_audio:
            print(f"[video] ❌ {f.name} bad geometry/duration/audio")
            ok = False
    print("[video] ✅ dual-bitrate set complete" if ok else "[video] FAILED")
    return 0 if ok else 1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", default="media/showcase.html")
    ap.add_argument("--tag", default="")
    ap.add_argument("--portrait", action="store_true", help="9:16 vertical (1080x1920)")
    ap.add_argument("--check", action="store_true")
    a = ap.parse_args()
    src = (ROOT / a.src).resolve()
    suffix = f"_{a.tag}" if a.tag else ""
    kind = "portrait" if a.portrait else "1080p"
    hi = ROOT / "media" / f"showcase{suffix}_{kind}.mp4"
    lo = ROOT / "media" / f"showcase{suffix}_{kind}_low.mp4"
    if a.check:
        return check(hi, lo, total_duration(src) - 5, a.portrait)
    webm = record(src, a.portrait)
    wav = TMP / "bgm.wav"
    narr_dir = ROOT / "media" / f"narration_{a.tag}" if a.tag else None
    if narr_dir is not None and not narr_dir.is_dir():
        narr_dir = None
    synth_audio(src, wav, narr_dir)
    transcode(webm, wav, hi, lo)
    shutil.rmtree(TMP, ignore_errors=True)
    return check(hi, lo, total_duration(src) - 5, a.portrait)


if __name__ == "__main__":
    raise SystemExit(main())
