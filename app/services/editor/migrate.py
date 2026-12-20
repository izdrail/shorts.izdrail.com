"""Convert a validated scene plan to an independent editor document."""
from __future__ import annotations

import math
import tempfile
import wave
from pathlib import Path

from .model import Clip, Document, TextStyle, base_project, uid


def scene_frames(scene, fps):
    start=round(scene.start*fps)
    return start,max(start+1,round(scene.end*fps))


def pcm_asset(wav, first, last, name, media, origin):
    """Copy a PCM sample span verbatim, with silence outside its source."""
    source_end=wav.getnframes()
    wav.setpos(min(max(first,0),source_end))
    width=wav.getsampwidth()
    frame_bytes=width*wav.getnchannels()
    silence=(b'\x80' if width==1 else b'\x00')*frame_bytes
    with tempfile.TemporaryFile() as part:
        with wave.open(part,'wb') as out:
            out.setparams(wav.getparams())
            out.setnframes(last-first)
            for position in range(first,last,65536):
                end=min(last,position+65536)
                pad=min(end-position,max(0,-position))
                count=max(0,min(end,source_end)-max(position,0))
                raw=wav.readframes(count)
                if len(raw)!=count*frame_bytes:
                    raise ValueError('Source narration WAV is truncated')
                out.writeframesraw(silence*pad+raw+silence*(end-position-pad-count))
        part.seek(0)
        return media.add(part,name+'.wav',origin)


def scene_voice(wav, scene, fps, media):
    """Copy the assembled PCM for this frame range, including pauses; never re-synthesise."""
    start,end=scene_frames(scene,fps)
    rate=wav.getframerate()
    first,last=round(start*rate/fps),round(end*rate/fps)
    name=f'Scene {scene.index+1:02d} narration'
    asset=pcm_asset(wav,first,last,name,media,'generated-storyboard')
    lead=max(0,min(end-start-1,round(scene.words[0].start*fps)-start)) if scene.words else 0
    return Clip(id=uid(),name=name,asset=asset['id'],start=start,length=end-start,
                narration=scene.narration.strip() or None,narration_lead=lead)


def generated_voice(path, fps, limit, lead, keep_length, media):
    with wave.open(str(path),'rb') as wav:
        rate=wav.getframerate()
        if not wav.getnframes():raise ValueError('The voice engine produced no speech')
        first=-round(lead*rate/fps)
        required=math.ceil((wav.getnframes()-first)*fps/rate)
        if limit and required>limit:
            raise ValueError(f'This narration needs {required/fps:.2f}s but its slot is {limit/fps:.2f}s. Shorten the text or use a bigger slot.')
        length=limit if keep_length else required
        if length>864000:raise ValueError('Narration exceeds the editor timeline limit')
        asset=pcm_asset(wav,first,round(length*rate/fps)+first,'Generated scene narration',media,'ai-voice')
        return asset,length

def from_storyboard(plan, title, project_dir, media, req, *, generated=False):
    project_dir=Path(project_dir).resolve()
    fps=plan.fps if plan.fps in (24,25,30,50,60) else 30
    doc=base_project(title,plan.width,plan.height,fps)
    warnings=[]
    origin='Generated storyboard' if generated else 'Classic storyboard'

    def safe_project_file(value):
        if not value:return None
        path=Path(value)
        if not path.is_absolute():path=project_dir/path
        path=path.resolve()
        return path if project_dir in path.parents and path.is_file() else None

    def put(path, label):
        with path.open('rb') as f:
            return media.add(f,label,'generated-storyboard' if generated else 'classic-storyboard')

    for scene in plan.scenes:
        start,end=scene_frames(scene,fps); length=end-start
        name=(scene.headline or f'Scene {scene.index+1}')[:120]; art=None
        if scene.media:
            if scene.media.asset_id:
                try:art=media.public(media.get(scene.media.asset_id))
                except (KeyError,ValueError):pass
            if not art:
                path=safe_project_file(scene.media.path)
                if path:
                    try:art=put(path,Path(path).name)
                    except (ValueError,OverflowError):pass
            if not art:warnings.append(f'Could not find media for scene {scene.index+1}; the title and narration are still editable.')
        if art and art['kind'] in {'image','video'}:
            dur=max(1,round(art['duration']*fps)) if art['duration'] else length
            offsets=range(0,length,dur) if generated and art['kind']=='video' else (0,)
            for offset in offsets:
                if len(doc.tracks[3].clips)>=640:raise ValueError('Too many generated clips to open this storyboard')
                doc.tracks[3].clips.append(Clip(id=uid(),name=art['title'],asset=art['id'],start=start+offset,
                                               length=min(length-offset,dur),silent=True))
            doc.assets[art['id']]=origin
            if length>dur and not generated:
                warnings.append(f'Scene {scene.index+1} has a shorter video source than its original scene timing.')
        if scene.headline:
            doc.tracks[1].clips.append(Clip(id=uid(),name=name,text=TextStyle(text=scene.headline[:1800]),
                                           start=start,length=length,y=.29))
        if req.captions:
            for j in range(0,len(scene.words),7):
                w=scene.words[j:j+7]; lo=max(start,min(end-1,round(w[0].start*fps)));hi=min(end,round(w[-1].end*fps))
                text=' '.join(x.word for x in w).strip()[:1800]
                if not text or hi<=lo:continue
                doc.tracks[0].clips.append(Clip(id=uid(),name=text[:120],text=TextStyle(text=text,size=.044,background='#171626'),
                                               start=lo,length=hi-lo,y=.39))
    wav=safe_project_file(plan.voice_path)
    if wav and generated:
        try:
            with wave.open(str(wav),'rb') as source:
                for scene in plan.scenes:
                    try:
                        clip=scene_voice(source,scene,fps,media)
                        doc.assets[clip.asset]=origin
                        doc.tracks[4].clips.append(clip)
                    except (ValueError,OverflowError,wave.Error,EOFError,OSError):
                        warnings.append(f'Could not import narration for scene {scene.index+1}. The original audio remains in Source Chat.')
        except (wave.Error,EOFError,OSError):
            warnings.append('Could not read the assembled WAV. The original audio remains in Source Chat.')
    elif wav:
        try:
            a=put(wav,'Classic narration'+wav.suffix)
            if a['audio']:
                doc.assets[a['id']]=origin
                doc.tracks[4].clips.append(Clip(id=uid(),name='Classic narration',asset=a['id'],length=max(1,round(a['duration']*fps))))
        except (ValueError,OverflowError):
            warnings.append("The source narration did not meet the editor's media import requirements.")
    elif plan.voice_path or generated:
        warnings.append('The source narration file was not found in the project folder.')
    if generated and req.music:
        music=safe_project_file('hf/assets/audio/music.wav')
        if music:
            try:
                a=put(music,'Generated music bed.wav')
                if a['kind']!='audio':raise ValueError('Invalid music bed')
                doc.assets[a['id']]='Generated music bed'
                doc.tracks[5].clips.append(Clip(id=uid(),name='Generated music bed',asset=a['id'],
                    length=max(1,min(round(a['duration']*fps),round(plan.duration*fps))),
                    gain=max(-60,20*math.log10(max(.001,req.music_volume)))))
            except (ValueError,OverflowError):warnings.append('The generated music bed could not be imported.')
        else:warnings.append('The generated music bed was not available to import.')
    elif req.music:
        warnings.append('Classic music and sound effects are not carried over in a storyboard conversion; import them as separate audio.')
    return Document.model_validate(doc.model_dump()),warnings
