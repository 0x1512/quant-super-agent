#!/usr/bin/env python3
"""Audio audit for showcase MP4s: level, peaks, 5ms-slope discontinuities."""
from __future__ import annotations
import argparse, subprocess
from pathlib import Path
import numpy as np

def audit(path: Path):
    raw = subprocess.run(["ffmpeg", "-v", "quiet", "-i", str(path),
                          "-f", "f32le", "-ac", "2", "-ar", "44100", "-"],
                         capture_output=True, check=True).stdout
    a = np.frombuffer(raw, dtype=np.float32).reshape(-1, 2)
    mono = a.mean(axis=1); sr = 44100
    d = np.abs(np.diff(mono)); k = int(.005 * sr)
    n = max(1, len(d) // k)
    rms = np.array([np.sqrt((d[i*k:(i+1)*k]**2).mean() + 1e-12)
                    for i in range(n)])
    discontinuities = sum(
        1 for i in range(1, len(d))
        if d[i] > max(10 * rms[min(i // k, n - 1)], .08))
    # inspect 120ms immediately before the 15 known scene cuts
    starts = [13, 23, 35, 46, 56, 68, 79, 89, 101, 113, 125, 137, 148, 159, 171]
    floors = []
    for s in starts:
        x = mono[max(0, int((s-.15)*sr)):int((s-.03)*sr)]
        if len(x): floors.append(20*np.log10(np.sqrt((x*x).mean()+1e-12)))
    return len(mono)/sr, float(np.abs(a).max()), min(floors), discontinuities

def main():
    ap=argparse.ArgumentParser(); ap.add_argument("files", nargs="+", type=Path)
    a=ap.parse_args(); bad=False
    for f in a.files:
        dur, peak, floor, disc = audit(f)
        print(f"{f.name}: {dur:.1f}s peak={peak:.3f} floor_min={floor:.1f}dB discontinuities={disc}")
        bad |= disc != 0 or peak > .95
    return 1 if bad else 0
if __name__ == "__main__": raise SystemExit(main())
