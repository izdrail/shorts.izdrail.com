"""Voice lead-in: the narration starts after a short silence so the opening is never clipped (Stefan, 9 Dec)."""
import subprocess
import wave
from pathlib import Path

from app.services.pipeline import LEAD_IN_S
from app.services.voice.tts import TTSService


def _tone(path: Path, seconds: float) -> Path:
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}:sample_rate=24000",
                    "-ac", "1", str(path)], check=True)
    return path


def _samples(path: Path) -> tuple[list[int], int]:
    with wave.open(str(path)) as w:
        raw = w.readframes(w.getnframes())
        return [int.from_bytes(raw[i:i + 2], "little", signed=True) for i in range(0, len(raw), 2)], w.getframerate()


def test_assemble_puts_silence_before_the_first_word(tmp_path):
    t = TTSService.__new__(TTSService)
    t.cache = tmp_path
    a, b = _tone(tmp_path / "a.wav", 1.0), _tone(tmp_path / "b.wav", 1.0)
    out = tmp_path / "voice.wav"
    spans = t.assemble([a, b], 0.5, out, lead_s=LEAD_IN_S)
    assert spans[0][0] == LEAD_IN_S and spans[1][0] == round(LEAD_IN_S + 1.0 + 0.5, 3)
    s, rate = _samples(out)
    lead = int(LEAD_IN_S * rate)
    assert max(abs(x) for x in s[:lead - 200]) < 50          # silent lead-in
    assert max(abs(x) for x in s[lead + 200:lead + 2000]) > 1000  # then the voice
    assert abs(len(s) / rate - (LEAD_IN_S + 2.5)) < 0.05


def test_assemble_default_has_no_lead(tmp_path):
    t = TTSService.__new__(TTSService)
    t.cache = tmp_path
    a = _tone(tmp_path / "a.wav", 1.0)
    assert t.assemble([a], 0.5, tmp_path / "v.wav")[0] == (0.0, 1.0)
