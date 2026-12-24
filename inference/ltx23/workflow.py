"""Pinned 8-step LTX 2.3 ComfyUI graph, no remote nodes."""
vids='ltx-2.3-22b-distilled-1.1-Q4_K_M.gguf'; aud='ltx-2.3-22b-distilled_audio_vae.safetensors'; vae='ltx-2.3-22b-distilled_video_vae.safetensors'; gem='gemma-3-12b-it-qat-UD-Q4_K_XL.gguf'; connector='ltx-2.3-22b-distilled_embeddings_connectors.safetensors'

def n(c,**p): return {'class_type':c,'inputs':p}
def r(i,o=0): return [str(i),o]

sigmas='1.0, 0.99375, 0.9875, 0.98125, 0.975, 0.909375, 0.725, 0.421875, 0.0'
DEFAULT_PROFILE = "vertical-preview"
PROFILES = {name: {"id": name, "width": 288, "height": 512, "fps": 24, "steps": 8,
                   "frames": frames, "native_frames": native}
            for name, frames, native in ((DEFAULT_PROFILE, 49, 49), ("vertical-10s", 240, 241))}


ALT_PROFILES = {f"{name}-{suffix}": {**PROFILES[f"vertical-{suffix}"], "id": f"{name}-{suffix}", "width": w, "height": h}
                for name, w, h in (("wide", 512, 288), ("square", 384, 384)) for suffix in ("preview", "10s")}
ALL_PROFILES = PROFILES | ALT_PROFILES


def build(prompt: str, seed: int, audio: bool, profile: str = DEFAULT_PROFILE, image: bool = False) -> dict:
    spec = ALL_PROFILES[profile]
    frames = spec["native_frames"]
    p={str(k):v for k,v in {
    1:n('UnetLoaderGGUFAdvanced',unet_name=vids,dequant_dtype='bfloat16',patch_dtype='default',patch_on_device=True),
    2:n('DualCLIPLoaderGGUF',clip_name1=gem,clip_name2=connector,type='ltxv'),
    3:n('CLIPTextEncode',clip=r(2),text=prompt),
    4:n('CLIPTextEncode',clip=r(2),text=''),
    5:n('LTXVConditioning',positive=r(3),negative=r(4),frame_rate=24.0),
    6:n('EmptyLTXVLatentVideo',width=spec['width'],height=spec['height'],length=frames,batch_size=1),
    7:n('VAELoader',vae_name=aud),
    8:n('LTXVEmptyLatentAudio',frames_number=frames,frame_rate=24.0,batch_size=1,audio_vae=r(7)),
    9:n('LTXVConcatAVLatent',video_latent=r(6),audio_latent=r(8)),
    10:n('RandomNoise',noise_seed=seed),
    11:n('CFGGuider',model=r(1),positive=r(5),negative=r(5,1),cfg=1.0),
    12:n('KSamplerSelect',sampler_name='euler_ancestral_cfg_pp'),
    13:n('ManualSigmas',sigmas=sigmas),
    14:n('SamplerCustomAdvanced',noise=r(10),guider=r(11),sampler=r(12),sigmas=r(13),latent_image=r(9)),
    15:n('LTXVSeparateAVLatent',av_latent=r(14)),
    16:n('VAELoader',vae_name=vae),
    17:n('VAEDecodeTiled',samples=r(15),vae=r(16),tile_size=256,overlap=64,temporal_size=24,temporal_overlap=8),
    18:n('LTXVAudioVAEDecode',samples=r(15,1),audio_vae=r(7)),
    19:n('CreateVideo',images=r(17),audio=r(18),fps=24.0),
    20:n('SaveVideo',video=r(19),filename_prefix='clip',format='auto'),
    }.items()}
    if image:
        p['21'] = n('LoadImage', image='reference.jpg')
        p['6'] = n('LTXVImgToVideo', positive=r(5), negative=r(5, 1), vae=r(16), image=r(21),
                   width=spec['width'], height=spec['height'], length=frames, batch_size=1, strength=0.95)
        p['9']['inputs']['video_latent'] = r(6, 2)
        p['11']['inputs'].update(positive=r(6), negative=r(6, 1))
    if not audio:
        del p["18"]
        p["19"]["inputs"].pop("audio")
    return p
