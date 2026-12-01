"""Original (copyright-free) audio beds and effects generated with FFmpeg, plus voice-ducked music."""
from __future__ import annotations
from pathlib import Path

from app.services.voice.tts import run, TTSError


def make_music(out: Path, duration: float) -> Path:
    """Soft ambient pad: stacked sine chord (Am9) with slow tremolo and a lowpass. Deterministic."""
    if out.exists():
        return out
    notes = [110.0, 164.81, 220.0, 261.63, 329.63]
    expr = "+".join(f"{0.12 / (i + 1):.4f}*sin(2*PI*{f}*t)" for i, f in enumerate(notes))
    expr += "+0.03*sin(2*PI*0.11*t)*sin(2*PI*130.81*t)"
    r = run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"aevalsrc='{expr}':s=44100:d={duration + 2:.2f}",
             "-af", "tremolo=f=0.18:d=0.35,lowpass=f=1800,volume=0.8,aformat=channel_layouts=stereo", str(out)], 120)
    if r.returncode != 0:
        raise TTSError(f"music generation failed: {r.stderr[-200:]}")
    return out


def make_whoosh(out: Path) -> Path:
    if out.exists():
        return out
    r = run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "anoisesrc=d=0.6:c=pink:r=44100:seed=7",
             "-af", "highpass=f=400,lowpass=f=5200,afade=t=in:d=0.15,afade=t=out:st=0.25:d=0.35,volume=0.5,"
                    "aformat=channel_layouts=stereo", str(out)], 60)
    if r.returncode != 0:
        raise TTSError(f"whoosh generation failed: {r.stderr[-200:]}")
    return out


def _rms_db(path: Path) -> float:
    """Measured RMS level of an audio file in dB (ffmpeg astats); -20 dB when it cannot be read."""
    import re as _re
    r = run(["ffmpeg", "-v", "info", "-i", str(path), "-af", "astats=metadata=1", "-f", "null", "-"], 120)
    m = _re.search(r"RMS level dB:\s*(-?[\d.]+)", r.stderr or "")
    return float(m.group(1)) if m else -20.0


def duck_music(music: Path, voice: Path, out: Path, duration: float, music_db_below_voice: float = 14.0,
               fade_in: float = 1.2, fade_out: float = 2.5) -> Path:
    """Mix the music under the narration so it is actually heard but speech stays clear.

    The bed is level-matched to the narration by measured RMS: music RMS lands `music_db_below_voice`
    dB under the voice RMS (14 dB ~ 20% loudness in the gaps), a gentle 3:1 sidechain ducks it a few
    dB further while the voice speaks, fades are baked in, and the bed is looped/trimmed to `duration`.
    """
    gain_db = (_rms_db(voice) - _rms_db(music)) - music_db_below_voice
    fmt = "aformat=sample_rates=44100:channel_layouts=stereo"
    fo_start = max(0.0, duration - fade_out)
    flt = (f"[0:a]volume={gain_db:.1f}dB,atrim=0:{duration:.3f},asetpts=PTS-STARTPTS,"
           f"afade=t=in:st=0:d={fade_in:.2f},afade=t=out:st={fo_start:.3f}:d={fade_out:.2f},{fmt}[m];"
           f"[1:a]{fmt},apad[v];"
           f"[m][v]sidechaincompress=threshold=0.05:ratio=3:attack=20:release=400:makeup=1[o]")
    r = run(["ffmpeg", "-v", "error", "-y", "-stream_loop", "-1", "-i", str(music), "-i", str(voice), "-filter_complex", flt,
             "-map", "[o]", "-t", f"{duration:.3f}", "-ar", "44100", str(out)], 120)
    if r.returncode != 0:
        raise TTSError(f"ducking failed: {r.stderr[-300:]}")
    return out
