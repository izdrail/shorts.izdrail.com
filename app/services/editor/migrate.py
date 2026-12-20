"""Convert a validated classic scene plan to an independent editor document."""
from __future__ import annotations

from pathlib import Path

from .model import Clip, Document, TextStyle, base_project, uid


def from_storyboard(plan, title, project_dir, media, req):
    project_dir=Path(project_dir).resolve()
    fps=plan.fps if plan.fps in (24,25,30,50,60) else 30
    doc=base_project(title,plan.width,plan.height,fps)
    warnings=[]

    def safe_project_file(value):
        if not value:return None
        path=Path(value)
        if not path.is_absolute():path=project_dir/path
        path=path.resolve()
        return path if project_dir in path.parents and path.is_file() else None

    def put(path, label):
        with path.open('rb') as f:
            return media.add(f,label,'classic-storyboard')

    for scene in plan.scenes:
        start=round(scene.start*fps); end=max(start+1,round(scene.end*fps)); length=end-start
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
            # Unlike the original authoring template, long stills stretch and short videos are not auto-looped.
            doc.tracks[3].clips.append(Clip(id=uid(),name=art['title'],asset=art['id'],start=start,
                                           length=min(length,dur),silent=True))
            doc.assets[art['id']]='Classic storyboard'
            if length>dur:warnings.append(f'Scene {scene.index+1} has a shorter video source than its original scene timing.')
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
    if wav:
        try:
            a=put(wav,'Classic narration'+wav.suffix)
            if a['audio']:
                doc.assets[a['id']]='Classic storyboard'
                doc.tracks[4].clips.append(Clip(id=uid(),name='Classic narration',asset=a['id'],length=max(1,round(a['duration']*fps))))
        except (ValueError,OverflowError):
            warnings.append("The classic narration did not meet the editor's media import requirements.")
    elif plan.voice_path:
        warnings.append('The classic narration file was not found in the project folder.')
    if req.music:
        warnings.append('Classic music and sound effects are not carried over in a storyboard conversion; import them as separate audio.')
    return Document.model_validate(doc.model_dump()),warnings
