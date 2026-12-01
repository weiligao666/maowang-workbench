# -*- coding: utf-8 -*-
"""
bgm_engine.py

High-quality vectorized stereo BGM synthesizer & custom BGM library manager
for the Long Video Workflow.

Built-in musical styles (48kHz stereo float64):
  - piano_warm:     Warm upright piano arpeggios + soft cinematic strings + stereo delay
  - lofi_chill:     Urban night Rhodes electric piano chords + warm bass + soft air pulse
  - cinematic_epic: Deep cello/contrabass + lush orchestral string swells + subtle pulse
  - guzheng_zen:    Chinese pentatonic plucked guzheng + airy bamboo-flute pad
  - tech_pulse:     Clean crystalline synth arpeggio + deep sub pulse + wide stereo pad
  - none:           Silent (no BGM)
"""

import math
import pathlib
import wave
from typing import Optional

import numpy as np

from runtime_env import WORKFLOW_DIR, resolve_dir_env

SR = 48000
BGM_LIBRARY_DIR = resolve_dir_env("BGM_LIBRARY_DIR", WORKFLOW_DIR / "bgm_library")

BUILTIN_BGM_STYLES = [
    {"id": "piano_warm", "name": "温暖叙事钢琴 (推荐 · 人文/纪实/故事)"},
    {"id": "lofi_chill", "name": "都市夜色电钢 (适合夜景/Vlog/治愈短片)"},
    {"id": "cinematic_epic", "name": "宏大史诗弦乐 (适合历史/宏观/政论大片)"},
    {"id": "guzheng_zen", "name": "国风清雅琴韵 (适合古风/文化/自然山水)"},
    {"id": "tech_pulse", "name": "科技未来律动 (适合AI/赛博/前沿科技)"},
    {"id": "none", "name": "无背景音乐 (仅旁白/原片音效)"},
]

AUDIO_EXTENSIONS = {".mp3", ".wav", ".m4a", ".flac", ".ogg", ".aac"}


def list_bgm_options() -> list[dict]:
    """Return built-in BGM styles plus any custom audio files in bgm_library/."""
    options = [
        {"value": f"style:{item['id']}", "label": item["name"], "kind": "builtin"}
        for item in BUILTIN_BGM_STYLES
    ]
    if BGM_LIBRARY_DIR.is_dir():
        custom_files = sorted(
            [
                p
                for p in BGM_LIBRARY_DIR.iterdir()
                if p.is_file() and p.suffix.lower() in AUDIO_EXTENSIONS and not p.name.startswith("_preview_")
            ],
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for p in custom_files:
            options.append(
                {
                    "value": f"file:{p.name}",
                    "label": f"🎵 自定义音乐: {p.name}",
                    "kind": "custom",
                    "path": str(p),
                }
            )
    return options


def resolve_bgm_spec(spec: Optional[str]) -> tuple[str, Optional[pathlib.Path]]:
    """
    Resolve a BGM specification string into (kind, value):
      - ('none', None)
      - ('style', 'piano_warm' | ...)
      - ('file', pathlib.Path)
    """
    raw = (spec or "").strip()
    if not raw:
        return ("style", "piano_warm")
    low = raw.lower()
    if low in ("none", "off", "silent", "style:none"):
        return ("none", None)
    if low.startswith("style:"):
        style_id = raw.split(":", 1)[1].strip() or "piano_warm"
        valid_ids = {s["id"] for s in BUILTIN_BGM_STYLES}
        return ("style", style_id if style_id in valid_ids else "piano_warm")
    if low.startswith("file:"):
        fname = raw.split(":", 1)[1].strip()
        cand = (BGM_LIBRARY_DIR / pathlib.Path(fname).name).resolve()
        if cand.is_file():
            return ("file", cand)
    if raw in {s["id"] for s in BUILTIN_BGM_STYLES}:
        return ("style", raw)
    p = pathlib.Path(raw.strip('"').strip("'"))
    if p.is_file():
        return ("file", p.resolve())
    cand = (BGM_LIBRARY_DIR / p.name).resolve()
    if cand.is_file():
        return ("file", cand)
    return ("style", "piano_warm")


def _midi_to_hz(midi: float) -> float:
    return 440.0 * (2.0 ** ((midi - 69.0) / 12.0))


def _add_stereo_note(
    buf: np.ndarray,
    start_sec: float,
    midi: float,
    amp: float,
    dur_sec: float,
    pan: float = 0.0,
    harmonics: tuple[tuple[int, float, float], ...] = ((1, 1.0, 0.7), (2, 0.28, 1.1), (3, 0.10, 1.6), (4, 0.04, 2.2)),
    attack_sec: float = 0.012,
    echo_taps: tuple[tuple[float, float], ...] = ((0.0, 1.0), (0.165, 0.16), (0.335, 0.09), (0.51, 0.04)),
    sr: int = SR,
) -> None:
    ns = buf.shape[0]
    i0 = round(start_sec * sr)
    if i0 >= ns or i0 < 0:
        return
    count = min(round(dur_sec * sr), ns - i0)
    if count <= 16:
        return
    t = np.arange(count, dtype=np.float64) / sr
    hz = _midi_to_hz(midi)
    sig = np.zeros(count, dtype=np.float64)
    for mult, h_amp, damp in harmonics:
        sig += h_amp * np.sin(2.0 * math.pi * hz * mult * t) * np.exp(-t * damp)
    attack = 1.0 - np.exp(-t / max(0.002, attack_sec))
    rel = np.clip((dur_sec - t) / 0.25, 0.0, 1.0)
    sig *= attack * rel * amp

    left_w = 0.707 - pan * 0.28
    right_w = 0.707 + pan * 0.28
    for idx, (delay_s, tap_gain) in enumerate(echo_taps):
        j = i0 + round(delay_s * sr)
        k = min(count, ns - j)
        if k <= 0:
            continue
        # Alternate L/R slightly on echo taps for spacious stereo image
        if idx % 2 == 1:
            buf[j : j + k, 0] += sig[:k] * tap_gain * right_w
            buf[j : j + k, 1] += sig[:k] * tap_gain * left_w
        else:
            buf[j : j + k, 0] += sig[:k] * tap_gain * left_w
            buf[j : j + k, 1] += sig[:k] * tap_gain * right_w


def _add_stereo_pad(
    buf: np.ndarray,
    start_sec: float,
    dur_sec: float,
    midis: list[float],
    amp: float,
    vibrato_hz: float = 0.18,
    sr: int = SR,
) -> None:
    ns = buf.shape[0]
    i0 = max(0, round(start_sec * sr))
    if i0 >= ns:
        return
    count = min(round(dur_sec * sr), ns - i0)
    if count <= 32:
        return
    t = np.arange(count, dtype=np.float64) / sr
    env = np.sin(math.pi * np.clip(t / max(0.2, dur_sec), 0.0, 1.0)) ** 1.4
    left = np.zeros(count, dtype=np.float64)
    right = np.zeros(count, dtype=np.float64)
    for k, m in enumerate(midis):
        hz = _midi_to_hz(m)
        w = 1.0 / (1.0 + 0.25 * k)
        detune = 1.0 + 0.0012 * np.sin(2.0 * math.pi * vibrato_hz * t + k)
        ph_l = 2.0 * math.pi * hz * t * detune
        ph_r = 2.0 * math.pi * (hz * 1.0016) * t * detune
        left += w * (np.sin(ph_l) + 0.18 * np.sin(2.0 * ph_l))
        right += w * (np.sin(ph_r) + 0.18 * np.sin(2.0 * ph_r))
    buf[i0 : i0 + count, 0] += left * env * amp
    buf[i0 : i0 + count, 1] += right * env * amp


def _finalize_bgm(buf: np.ndarray, total_samples: int, sr: int = SR, target_rms_db: float = -18.0) -> np.ndarray:
    fade_in = min(int(1.2 * sr), max(1, total_samples // 6))
    fade_out = min(int(2.0 * sr), max(1, total_samples // 5))
    if fade_in > 0:
        buf[:fade_in, :] *= np.linspace(0.0, 1.0, fade_in)[:, None]
    if fade_out > 0:
        buf[-fade_out:, :] *= np.linspace(1.0, 0.0, fade_out)[:, None]

    rms = float(np.sqrt(np.mean(buf * buf)))
    peak = float(np.max(np.abs(buf)))
    if rms < 1e-6 or peak < 1e-6:
        return buf
    target_rms = 10.0 ** (target_rms_db / 20.0)
    max_peak = 10.0 ** (-2.0 / 20.0)
    gain = min(target_rms / rms, max_peak / peak)
    return np.clip(buf * gain, -0.98, 0.98)


def synthesize_bgm_stereo(style: str, total_samples: int, sr: int = SR) -> np.ndarray:
    """Synthesize a stereo (total_samples, 2) float64 BGM track in the requested musical style."""
    total_dur = total_samples / sr
    buf = np.zeros((total_samples, 2), dtype=np.float64)
    if style == "none" or total_samples <= 0:
        return buf

    if style == "lofi_chill":
        # Warm electric piano Rhodes jazz-9th chords + soft sub bass + gentle air pulse
        chords = [
            [53, 57, 60, 64, 67],  # Fmaj9
            [52, 55, 59, 62, 67],  # Em7
            [50, 53, 57, 60, 64],  # Dm9
            [48, 52, 55, 59, 62],  # Cmaj9
        ]
        bar = 4.0
        ep_harm = ((1, 1.0, 0.9), (2, 0.22, 1.6), (3, 0.08, 2.5))
        for b_idx, start in enumerate(np.arange(0.0, total_dur, bar)):
            ch = chords[b_idx % len(chords)]
            # Rolled warm chord voicing
            for k, m in enumerate(ch[:4]):
                _add_stereo_note(buf, start + k * 0.08, m, 0.14, 3.6, pan=-0.35 + 0.22 * k, harmonics=ep_harm, attack_sec=0.018)
            # Gentle melodic motif on beats 2 & 3.5
            _add_stereo_note(buf, start + 1.5, ch[4] + (12 if b_idx % 2 == 1 else 0), 0.11, 2.2, pan=0.35, harmonics=ep_harm)
            _add_stereo_note(buf, start + 2.75, ch[2] + 12, 0.085, 1.8, pan=-0.25, harmonics=ep_harm)
            # Warm sub bass pulse on beats 1 and 3
            _add_stereo_note(buf, start, ch[0] - 12, 0.20, 1.8, pan=0.0, harmonics=((1, 1.0, 1.2), (2, 0.15, 2.5)), echo_taps=((0.0, 1.0),))
            _add_stereo_note(buf, start + 2.0, ch[0] - 12, 0.13, 1.6, pan=0.0, harmonics=((1, 1.0, 1.4),), echo_taps=((0.0, 1.0),))
            _add_stereo_pad(buf, start, bar + 0.6, [ch[0], ch[1], ch[2]], 0.032, vibrato_hz=0.14, sr=sr)

    elif style == "cinematic_epic":
        # Deep cello + rich orchestral string pad + soft pulse + bright bell motif
        chords = [
            [45, 52, 57, 60, 64],  # Am
            [41, 48, 53, 57, 60],  # F
            [48, 55, 60, 64, 67],  # C
            [43, 50, 55, 59, 62],  # G
        ]
        bar = 4.8
        for b_idx, start in enumerate(np.arange(0.0, total_dur, bar)):
            ch = chords[b_idx % len(chords)]
            _add_stereo_pad(buf, start, bar + 1.0, ch[:4], 0.09, vibrato_hz=0.22, sr=sr)
            _add_stereo_pad(buf, start + 0.3, bar + 0.6, [m + 12 for m in ch[1:4]], 0.045, vibrato_hz=0.28, sr=sr)
            # Deep rhythmic cello/timpani pulse
            for beat in (0.0, 1.2, 2.4, 3.6):
                _add_stereo_note(
                    buf,
                    start + beat,
                    ch[0] - 12,
                    0.22 if beat == 0.0 else 0.13,
                    1.3,
                    pan=0.0,
                    harmonics=((1, 1.0, 1.5), (2, 0.35, 2.2), (3, 0.12, 3.0)),
                    attack_sec=0.03,
                    echo_taps=((0.0, 1.0), (0.22, 0.18)),
                )
            # High cinematic piano/bell accent
            _add_stereo_note(buf, start + 0.6, ch[4] + 12, 0.08, 3.2, pan=0.4)
            _add_stereo_note(buf, start + 3.0, ch[3] + 12, 0.07, 2.8, pan=-0.35)

    elif style == "guzheng_zen":
        # Chinese pentatonic scale (D major / B minor pentatonic: D, E, F#, A, B)
        bars = [
            [50, 57, 62, 66, 69, 74],  # D pentatonic
            [47, 54, 59, 62, 66, 71],  # Bm7 pentatonic
            [43, 50, 55, 59, 62, 67],  # G6
            [45, 52, 57, 61, 64, 69],  # A6
        ]
        bar = 4.8
        pluck_harm = ((1, 1.0, 0.9), (2, 0.55, 1.5), (3, 0.28, 2.2), (4, 0.14, 3.0), (5, 0.06, 3.8))
        pattern = [(0.0, 0, 0.22), (0.6, 2, 0.15), (1.2, 3, 0.14), (1.8, 4, 0.16), (2.4, 5, 0.18), (3.0, 4, 0.12), (3.6, 3, 0.14), (4.2, 2, 0.12)]
        for b_idx, start in enumerate(np.arange(0.0, total_dur, bar)):
            scale = bars[b_idx % len(bars)]
            for offset, idx_n, vel in pattern:
                pan = -0.4 + 0.16 * idx_n
                _add_stereo_note(buf, start + offset, scale[idx_n], vel, 3.4, pan=pan, harmonics=pluck_harm, attack_sec=0.004)
            if b_idx % 2 == 1:
                _add_stereo_note(buf, start + 2.1, scale[5] + 2, 0.10, 2.6, pan=0.3, harmonics=pluck_harm, attack_sec=0.004)
            _add_stereo_pad(buf, start, bar + 0.8, [scale[0], scale[1], scale[2]], 0.038, vibrato_hz=0.25, sr=sr)

    elif style == "tech_pulse":
        # Clean modern synth arpeggio + deep pulse + wide futuristic pad
        chords = [
            [45, 52, 57, 60, 64],  # Am7
            [41, 48, 53, 57, 60],  # Fmaj7
            [48, 55, 60, 64, 67],  # C
            [43, 50, 55, 59, 62],  # G
        ]
        bar = 3.2
        arp_harm = ((1, 1.0, 2.2), (2, 0.35, 3.2), (3, 0.15, 4.0))
        for b_idx, start in enumerate(np.arange(0.0, total_dur, bar)):
            ch = chords[b_idx % len(chords)]
            for step in range(8):
                n_midi = ch[1 + (step % 4)] + (12 if step >= 4 else 0)
                pan = -0.45 + (step % 4) * 0.30
                _add_stereo_note(
                    buf,
                    start + step * 0.4,
                    n_midi,
                    0.12 if step % 2 == 0 else 0.08,
                    0.9,
                    pan=pan,
                    harmonics=arp_harm,
                    attack_sec=0.006,
                    echo_taps=((0.0, 1.0), (0.20, 0.22), (0.40, 0.10)),
                )
            for beat in (0.0, 0.8, 1.6, 2.4):
                _add_stereo_note(buf, start + beat, ch[0] - 12, 0.18, 0.65, pan=0.0, harmonics=((1, 1.0, 2.6), (2, 0.20, 3.8)), echo_taps=((0.0, 1.0),))
            _add_stereo_pad(buf, start, bar + 0.5, [ch[0], ch[2], ch[3]], 0.05, vibrato_hz=0.12, sr=sr)

    else:
        # piano_warm (default): warm upright piano broken chords + subtle high melody + airy strings
        chords = [
            [53, 57, 60, 67],  # Fmaj7
            [48, 55, 60, 64],  # C
            [50, 57, 60, 65],  # Dm7
            [46, 53, 57, 62],  # Bbmaj7
        ]
        bar = 5.6
        for b_idx, start in enumerate(np.arange(0.0, total_dur, bar)):
            ch = chords[b_idx % len(chords)]
            for beat, k in ((0.0, 0), (1.4, 2), (2.8, 1), (4.2, 3)):
                _add_stereo_note(buf, start + beat, ch[k], 0.18 if k == 0 else 0.13, 4.8, pan=((-1) ** k) * 0.42)
            _add_stereo_note(buf, start + 2.1, ch[-1] + 12, 0.085, 3.4, pan=0.25)
            if b_idx % 2 == 1:
                _add_stereo_note(buf, start + 4.9, ch[2] + 12, 0.07, 2.8, pan=-0.30)
            _add_stereo_pad(buf, start, bar + 0.9, ch[:3], 0.042, vibrato_hz=0.16, sr=sr)

    return _finalize_bgm(buf, total_samples, sr=sr)


def write_stereo_wav(path: pathlib.Path, arr: np.ndarray, sr: int = SR) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    pcm = np.round(np.clip(arr, -0.999, 0.999) * 32767.0).astype("<i2")
    with wave.open(str(path), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(pcm.tobytes())


def render_preview_wav(style: str, out_path: pathlib.Path, seconds: float = 12.0) -> pathlib.Path:
    samples = round(seconds * SR)
    arr = synthesize_bgm_stereo(style, samples, sr=SR)
    write_stereo_wav(out_path, arr, sr=SR)
    return out_path
