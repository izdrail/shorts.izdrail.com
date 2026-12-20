"""Fixed native-BF16 LTX-2.3 graph and qualification profiles.

The production preview lane stays unchanged. These candidates must be qualified on
B70 before being exposed as supported. A label is not a performance result.
"""
from __future__ import annotations

from dataclasses import dataclass
import re

def n(class_type, **inputs):
    return {'class_type': class_type, 'inputs': inputs}


def r(node_id, index=0):
    return [str(node_id), index]

CHECKPOINT = 'ltx-2.3-22b-distilled-1.1.safetensors'
TEXT_ENCODER = 'gemma_3_12B_it.safetensors'
FPS = 24
SIGMAS = (1.0, .99375, .9875, .98125, .975, .909375, .725, .421875, 0.0)
STEPS = {4: (0, 3, 5, 7, 8), 6: (0, 1, 2, 4, 5, 7, 8), 8: tuple(range(9))}
STILL_NAME = re.compile(r'ltx-still-[0-9a-f]{32}\.png').fullmatch


@dataclass(frozen=True, slots=True)
class Candidate:
    id: str
    engine_width: int
    height: int
    width: int
    steps: int
    audio_by_default: bool

    def __post_init__(self) -> None:
        if self.engine_width % 32 or self.height % 32 or min(self.engine_width, self.height, self.width) < 64:
            raise ValueError('single-stage LTX input must be a multiple of 32 in both dimensions')
        if self.width * 16 != self.height * 9 or self.engine_width < self.width or self.engine_width - self.width > 16:
            raise ValueError('delivery is portrait and may trim only the minimal latent-grid padding')
        if self.steps not in STEPS:
            raise ValueError('step count outside fixed benchmark schedules')


CANDIDATES = {p.id: p for p in (
    Candidate('fast', 736, 1280, 720, 4, False),
    Candidate('balanced', 736, 1280, 720, 6, True),
    Candidate('quality', 736, 1280, 720, 8, True),
    Candidate('native-576', 576, 1024, 576, 8, True),
    Candidate('native-288', 288, 512, 288, 8, True),
)}


def frame_counts(seconds: int) -> tuple[int, int]:
    """Exact delivery frames and next native 8n+1 grid point at 24 fps."""
    if type(seconds) is not int or not 5 <= seconds <= 10:
        raise ValueError('native candidate durations are whole seconds from 5 to 10')
    frames = seconds * FPS
    return frames, ((frames + 6) // 8) * 8 + 1


def build_native_graph(prompt: str, seed: int, candidate: str, seconds: int, audio: bool,
                       *, still: str | None = None, compile_transformer: bool = False,
                       steps_for_benchmark: int | None = None) -> dict:
    """Build a fixed, network-free graph using only built-in pinned-runtime nodes."""
    if not isinstance(prompt, str) or not 1 <= len(prompt.strip()) <= 2000 or '\0' in prompt:
        raise ValueError('invalid prompt')
    if type(seed) is not int or not 0 <= seed <= 2**32 - 1 or type(audio) is not bool or type(compile_transformer) is not bool:
        raise ValueError('invalid seed or audio/compile flags')
    if still is not None and (not isinstance(still, str) or not STILL_NAME(still)):
        raise ValueError('I2V accepts only an internally staged PNG ID, never a path or URL')
    p = CANDIDATES[candidate]
    _, native_frames = frame_counts(seconds)
    shape = {'width': p.engine_width, 'height': p.height, 'length': native_frames, 'batch_size': 1}
    steps = p.steps if steps_for_benchmark is None else steps_for_benchmark
    if type(steps) is not int or steps not in STEPS:
        raise ValueError('benchmark may compare only 4, 6 and 8 steps')
    sigmas = ', '.join(str(SIGMAS[i]) for i in STEPS[steps])
    graph = {
        '1': n('CheckpointLoaderSimple', ckpt_name=CHECKPOINT),
        '2': n('LTXAVTextEncoderLoader', text_encoder=TEXT_ENCODER, ckpt_name=CHECKPOINT, device='default'),
        '3': n('CLIPTextEncode', clip=r(2), text=prompt.strip()),
        '4': n('CLIPTextEncode', clip=r(2), text=''),
        '5': n('LTXVConditioning', positive=r(3), negative=r(4), frame_rate=float(FPS)),
        '6': n('EmptyLTXVLatentVideo', **shape),
        '7': n('LTXVAudioVAELoader', ckpt_name=CHECKPOINT),
        '8': n('LTXVEmptyLatentAudio', frames_number=native_frames, frame_rate=float(FPS), batch_size=1, audio_vae=r(7)),
        '9': n('LTXVConcatAVLatent', video_latent=r(6), audio_latent=r(8)),
        '10': n('RandomNoise', noise_seed=seed),
        '11': n('CFGGuider', model=r(1), positive=r(5), negative=r(5, 1), cfg=1.0),
        '12': n('KSamplerSelect', sampler_name='euler_ancestral_cfg_pp'),
        '13': n('ManualSigmas', sigmas=sigmas),
        '14': n('SamplerCustomAdvanced', noise=r(10), guider=r(11), sampler=r(12), sigmas=r(13), latent_image=r(9)),
        '15': n('LTXVSeparateAVLatent', av_latent=r(14)),
        '17': n('VAEDecodeTiled', samples=r(15), vae=r(1, 2), tile_size=256, overlap=64, temporal_size=24, temporal_overlap=8),
        '19': n('CreateVideo', images=r(17), fps=float(FPS)),
        '20': n('SaveVideo', video=r(19), filename_prefix='clip', format='auto'),
    }
    if audio:
        graph['18'] = n('LTXVAudioVAEDecode', samples=r(15, 1), audio_vae=r(7))
        graph['19']['inputs']['audio'] = r(18)
    if still is not None:
        graph['21'] = n('LoadImage', image=still)
        graph['6'] = n('LTXVImgToVideo', positive=r(5), negative=r(5, 1), vae=r(1, 2), image=r(21), strength=1.0, **shape)
        graph['9']['inputs']['video_latent'] = r(6, 2)
        graph['11']['inputs'].update(positive=r(6), negative=r(6, 1))
    if compile_transformer:
        graph['22'] = n('TorchCompileModel', model=r(1), backend='inductor')
        graph['11']['inputs']['model'] = r(22)
    return graph
