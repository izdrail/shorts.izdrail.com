"""Exact-duration/portrait packaging for native-lattice output; no inference here."""
from __future__ import annotations

from pathlib import Path
import subprocess

from native_profiles import CANDIDATES, FPS, frame_counts


def pack_native(source: Path, target: Path, candidate: str, seconds: int, audio: bool, *, ffmpeg='/usr/bin/ffmpeg'):
    if source.suffix != '.mp4' or target.suffix != '.mp4' or not source.is_file() or target.exists():
        raise ValueError('expected an existing native MP4 and a new target MP4')
    p = CANDIDATES[candidate]
    count, _ = frame_counts(seconds)
    crop = (f'crop={p.width}:{p.height}:{(p.engine_width-p.width)//2}:0,' if p.engine_width != p.width else '')
    cmd = [ffmpeg, '-nostdin', '-v', 'error', '-threads', '2', '-f', 'mov', '-protocol_whitelist', 'file,pipe',
           '-i', str(source), '-map', '0:v:0', '-vf', crop + f'trim=end_frame={count},setpts=PTS-STARTPTS,setsar=1',
           '-c:v', 'libx264', '-preset', 'fast', '-crf', '17', '-pix_fmt', 'yuv420p', '-threads', '2',
           '-movflags', '+faststart', '-t', str(count / FPS)]
    if audio:
        cmd += ['-map', '0:a:0', '-af', f'atrim=duration={seconds},asetpts=PTS-STARTPTS', '-c:a', 'aac', '-b:a', '160k']
    else:
        cmd += ['-an']
    try:
        subprocess.run([*cmd, str(target)], check=True, capture_output=True, timeout=90)
        if not target.is_file() or not 0 < target.stat().st_size <= 100 * 1024**2:
            raise ValueError('invalid packed video bytes')
    except (OSError, subprocess.SubprocessError, ValueError):
        target.unlink(missing_ok=True)
        raise
