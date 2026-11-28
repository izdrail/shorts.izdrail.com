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


def duck_music(music: Path, voice: Path, out: Path, duration: float, music_lufs_below_voice: float = 12.0) -> Path:
    """Sidechain-compress the music under the narration so speech stays intelligible; trims/pads to `duration`."""
    gain_db = -music_lufs_below_voice - 6.0
    fmt = "aformat=sample_rates=44100:channel_layouts=stereo"
    flt = (f"[0:a]volume={gain_db}dB,atrim=0:{duration:.3f},asetpts=PTS-STARTPTS,{fmt}[m];"
           f"[1:a]{fmt},apad[v];"
           f"[m][v]sidechaincompress=threshold=0.02:ratio=10:attack=15:release=450:makeup=1[o]")
    r = run(["ffmpeg", "-v", "error", "-y", "-stream_loop", "-1", "-i", str(music), "-i", str(voice), "-filter_complex", flt,
             "-map", "[o]", "-t", f"{duration:.3f}", "-ar", "44100", str(out)], 120)
    if r.returncode != 0:
        raise TTSError(f"ducking failed: {r.stderr[-300:]}")
    return out
