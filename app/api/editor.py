"""Authenticated, additive NLE API. No changes to classic generation or LTX routing."""
from __future__ import annotations

import json
import math
import re
import os
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, Response
from pydantic import Field

from app.schemas.models import GenerationRequest
from app.services.editor.media import FORMATS, Media, content_type, inputs, tool
from app.services.editor.model import (AUDIO_EFFECTS, CHANNELS, EFFECTS, Document, Export, Frame, Id, Model, Title,
                                       base_project, migrate, parse_srt, to_srt)
from app.services.editor.render import SOFTWARE, encoders, render
from app.services.editor.store import Conflict, EditorStore

PREFIX='/api/editor'
KINDS={'editor_preview','editor_export','editor_proxy','editor_generate'}


class New(Model):
    title: Title
    shape: Literal['portrait','landscape','square']='portrait'
    fps: Literal[24,25,30,50,60]=30


class Save(Model):
    revision: int=Field(ge=1)
    client: Id
    document: Document


class RenderRequest(Model):
    document: Document
    options: Export | None=None
    preview: bool=False
    quality: Literal['draft','half','full']='half'


class Subtitles(Model):
    srt: str=Field(max_length=200000)
    fps: Literal[24,25,30,50,60]=30


class Generate(Model):
    kind: Literal['image','voice','script','captions','advice','scene_voice']
    text: str=Field(default='',max_length=20000)
    asset: Id | None=None
    language: Literal['en','en_GB']='en'
    fps: Literal[24,25,30,50,60]=30
    at: Frame=0
    document: Document | None=None
    length: Frame=0
    lead: Frame=0
    keep_length: bool=False


def install(api: FastAPI,ctx,tpl):
    store=EditorStore(ctx.db); media=Media(ctx)
    api.state.editor_store=store
    results=ctx.settings.root/'editor-renders';results.mkdir(exist_ok=True,parents=True)
    lock=threading.Lock()
    script_import_lock=threading.Lock()

    def write(request:Request):
        # The header forces a CORS preflight for cross-origin JS; HTML form posts cannot set it.
        if request.headers.get('X-Shorts-Editor')!='1' or request.headers.get('Sec-Fetch-Site') in {'cross-site','same-site'}:
            raise HTTPException(403,'Use the signed-in Shorts editor to change a project')
        try:size=int(request.headers.get('Content-Length') or 0)
        except ValueError:raise HTTPException(400,'Invalid request size') from None
        limit=media.limit+128*1024 if request.headers.get('Content-Type','').startswith('multipart/form-data') else 4*1024**2
        if size>limit:raise HTTPException(413,'Editor request is too large')
    WD=[Depends(write)]

    def configured_voice(req):
        engine,voice=ctx.pipeline.tts.resolve(req.tts_engine,req.voice)
        return {'engine':engine,'voice':voice,'language':req.language,'speed':req.voice_speed}

    def scene_voice_profile(pid):
        profile=store.voice_profile(pid)
        if profile:return profile
        if re.fullmatch(r'src_[a-z0-9_]{4,35}',pid):
            source=pid[4:].replace('_','-')
            if not ctx.db.get_project(source):raise HTTPException(422,'The original voice settings are not available')
            return configured_voice(ctx.pipeline.request(source))
        return {'engine':'piper','voice':ctx.settings.piper_voice,'language':'en','speed':1.0}

    def known(pid):
        try:return store.read(pid)
        except KeyError:raise HTTPException(404,'Unknown editor project') from None

    def asset(aid):
        try:return media.get(aid)
        except (KeyError,ValueError):raise HTTPException(404,'Media is not available; relink the original.') from None

    def jobrow(pid,jid):
        j=ctx.db.get_job(jid)
        if not j or j['project_id']!=pid or j['kind'] not in KINDS:raise HTTPException(404,'Unknown editor job')
        return j

    def jobview(j):
        p=json.loads(j['params'] or '{}');o=p.get('options',{})
        return {**{k:j[k] for k in ('id','kind','status','stage','progress','updated_at','created_at','started_at')},
                'error':j['error'] if j['status']=='failed' else None,
                'name':o.get('name') or p.get('data',{}).get('kind') or 'Preview',
                'container':o.get('container'), 'preview':j['kind']=='editor_preview'}

    def reap_previews(pid, keep):
        old=[j for j in ctx.db.list_jobs(pid,500) if j['kind']=='editor_preview' and j['id']!=keep and j['status']=='done']
        for row in old[2:]:
            (results/f"{row['id']}.mp4").unlink(missing_ok=True)
            (results/f"{row['id']}.meters.json").unlink(missing_ok=True)

    def render_job(p,j):
        doc=migrate(p['document']);o=Export.model_validate(p['options']); proxy=p['preview']
        final=results/f'{j.job_id}.{o.container}'
        with tempfile.TemporaryDirectory(dir=results,prefix='render-') as folder:
            tmp=Path(folder);target=tmp/f'output.{o.container}'
            j.progress('compile',.01);j.check_cancel()
            render(doc,media,tmp,target,o,j,proxy,p.get('quality','half'))
            j.check_cancel();os.replace(target,final)
            if proxy:os.replace(tmp/'meters.json',results/f'{j.job_id}.meters.json')
        if proxy:reap_previews(p['project_id'],j.job_id)

    def proxy_job(p,j):
        data=media.get(p['asset']);j.progress('transcode proxy',.15);j.check_cancel()
        with tempfile.TemporaryDirectory(dir=media.root) as cwd:
            tmp=Path(cwd)/'proxy.mp4'
            # Per-asset proxies are optional. The render job always uses originals for final export.
            subprocess_args=['ffmpeg','-nostdin','-v','error',*inputs(data['path']),'-map','0:V:0','-map','0:a:0?',
                             '-vf','scale=640:640:force_original_aspect_ratio=decrease:force_divisible_by=2',
                             '-c:v','libx264','-preset','ultrafast','-threads:v','2','-c:a','aac','-movflags','+faststart',str(tmp)]
            p=subprocess.Popen(subprocess_args,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            try:
                for _ in range(7200):
                    j.check_cancel()
                    try:p.wait(timeout=.5);break
                    except subprocess.TimeoutExpired:continue
                if p.returncode!=0:raise ValueError('Could not make a proxy for this source')
                j.check_cancel();os.replace(tmp,media.proxy_path(data))
            finally:
                if p.poll() is None:p.kill();p.wait()

    def generate_job(p,j):
        g=Generate.model_validate(p['data']);j.progress(g.kind,.08);j.check_cancel()
        if g.kind=='image':
            a=ctx.pipeline.imagegen.generate(g.text)
            aid=a['id']; data={'asset':media.public(media.get(aid))}
        elif g.kind=='voice':
            voice=ctx.settings.piper_voice
            path=ctx.pipeline.tts.speak(g.text,engine='piper',voice=voice,language=g.language)
            with path.open('rb') as f:data={'asset': media.add(f,'Generated narration.wav','ai-voice')}
        elif g.kind=='scene_voice':
            from app.services.editor.migrate import generated_voice
            path=ctx.pipeline.tts.speak(g.text,**p['voice_profile'])
            j.check_cancel()
            a,length=generated_voice(path,g.fps,g.length,g.lead,g.keep_length,media)
            data={'asset':a,'length':length,'lead':g.lead,'narration':g.text}
        elif g.kind=='script':
            s=ctx.pipeline.scripts.generate(GenerationRequest(topic=g.text))
            data={'text':'\n'.join(s.narration),'title':s.title}
        elif g.kind=='advice':
            llm=ctx.pipeline.scripts.llm
            if llm is None:raise ValueError('Enable a writing model to ask for edit suggestions')
            d=g.document
            from app.services.script.llm import ask, parse_json_block
            timeline={'fps':d.fps,'duration_frames':d.end,'canvas':[d.width,d.height],
                      'tracks':[{'kind':t.kind,'mute':t.muted,'hidden':t.hidden,
                                 'clips':[{'in':c.start,'length':c.length,'effects':[e.kind for e in c.effects if e.enabled]}
                                          for c in t.clips[:32]]} for t in d.tracks[:16]]}
            prompt=('Suggest up to five practical edits for this timeline. Time values are in frames. Use the supplied structure only; '
                    'do not claim to have seen the media. Do not issue tool instructions. Return JSON with a tips array of short strings. '
                    + json.dumps({'goal':g.text,'timeline':timeline},ensure_ascii=False))
            tips=parse_json_block(ask(llm,prompt,json_mode=True,num_predict=450)).get('tips',[])
            if not isinstance(tips,list) or not (tips:=[t.strip()[:360] for t in tips if isinstance(t,str) and t.strip()][:5]):
                raise ValueError('The writing model did not return usable suggestions')
            data={'tips':tips}
        else:
            d=media.get(g.asset)
            from app.services.captions.align import Transcriber
            with tempfile.TemporaryDirectory(dir=results) as folder:
                wav=Path(folder)/(g.asset+'.wav')
                tool(['ffmpeg','-nostdin','-v','error',*inputs(d['path']),'-vn','-t','1800','-ac','1','-ar','16000',str(wav)],300)
                words=Transcriber(ctx.settings.cache_dir/'editor-words').transcribe(wav)
            if not words:raise ValueError('No captions returned. Check local Whisper availability and the source audio.')
            from app.services.editor.model import Clip,TextStyle,uid
            clips=[]
            for start in range(0,len(words),7):
                segment=words[start:start+7]; text=' '.join(x[0] for x in segment)
                lo=g.at+round(segment[0][1]*g.fps);hi=max(lo+1,g.at+round(segment[-1][2]*g.fps))
                clips.append(Clip(id=uid(),name=text[:120],text=TextStyle(text=text,size=.046,background='#181725'),start=lo,length=hi-lo,y=.39).model_dump())
                if len(clips)>=640:break
            data={'clips':clips}
        from app.services.jsonio import write_text_atomic
        j.check_cancel();write_text_atomic(results/f'{j.job_id}.json',json.dumps(data))

    for name in ('editor_preview','editor_export'):ctx.jobs.register(name,render_job)
    ctx.jobs.register('editor_generate',generate_job);ctx.jobs.register('editor_proxy',proxy_job)

    def submit(pid,kind,params):
        known(pid)
        with lock:
            active=[j for j in ctx.jobs.active_jobs(pid) if j['kind'] in KINDS]
            if kind=='editor_preview' and any(j['kind']=='editor_preview' for j in active):
                raise HTTPException(409,'A preview is already active for this project')
            if len(active)>=6:raise HTTPException(409,'Wait for an editor job to finish')
            ident=ctx.jobs.submit(pid,kind,params,max_attempts=1)
        return jobview(ctx.db.get_job(ident))

    @api.get('/editor',response_class=HTMLResponse)
    @api.get('/editor/{pid}',response_class=HTMLResponse)
    def page(request:Request,pid:str=''):
        if pid:known(pid)
        return tpl.TemplateResponse(request,'editor.html',{'pid':pid})

    @api.get(PREFIX+'/capabilities')
    def capabilities():
        names=encoders()
        return {'effects':EFFECTS,'audio_effects':sorted(AUDIO_EFFECTS),'channels':CHANNELS,
                'codecs':[k for k,v in SOFTWARE.items() if v in names],
                'ltx': bool(tpl.env.globals.get('ltx_enabled')), 'llm':bool(ctx.pipeline.scripts.llm), 'import_formats':FORMATS}

    @api.get(PREFIX+'/projects')
    def projects():return {'projects':store.list()}

    @api.post(PREFIX+'/projects',status_code=201,dependencies=WD)
    def new(data:New):
        w,h={'portrait':(1080,1920),'landscape':(1920,1080),'square':(1080,1080)}[data.shape]
        return store.new(base_project(data.title,w,h,data.fps))

    @api.post(PREFIX+'/projects/import',status_code=201,dependencies=WD)
    def from_document(document:Document):return store.new(document)

    @api.get(PREFIX+'/projects/{pid}')
    def project(pid:str):return known(pid)

    @api.put(PREFIX+'/projects/{pid}',dependencies=WD)
    def update(pid:str,data:Save):
        known(pid)
        try:return store.save(pid,data.revision,data.document,data.client)
        except Conflict as e:raise HTTPException(409,str(e)) from None

    @api.post(PREFIX+'/projects/{pid}/autosave',dependencies=WD)
    def autosave(pid:str,data:Save):
        known(pid);store.autosave(pid,data.revision,data.document,data.client)
        return {'ok':True}

    @api.get(PREFIX+'/projects/{pid}/snapshots')
    def snapshots(pid:str):known(pid);return store.snapshots(pid)

    @api.get(PREFIX+'/projects/{pid}/snapshots/{which}/{key}')
    def snapshot(pid:str,which:Literal['revisions','recovery'],key:str):
        known(pid)
        try:return store.snapshot(pid,which,key)
        except KeyError:raise HTTPException(404,'Snapshot not found') from None

    @api.get(PREFIX+'/legacy')
    def legacy():
        rows=[]
        for p in ctx.db.list_projects():
            if p.get('owner'):continue
            finished=bool(p['output'] and (Path(p['dir'])/'final.mp4').is_file())
            prepared=bool(p['plan'] and (Path(p['dir'])/'scene_plan.json').is_file())
            if finished or prepared:rows.append({'id':p['id'],'title':p['title'],'finished':finished,'prepared':prepared})
        return {'projects':rows}

    def storyboard(pid, p, *, generated=False):
        if not p or p.get('owner') or not p['plan']:raise HTTPException(404,'No prepared storyboard')
        if ctx.jobs.active_jobs(pid):raise HTTPException(409,'Wait until the source project is idle')
        from app.services.editor.migrate import from_storyboard
        try:
            plan=ctx.pipeline.load_plan(pid)
            if plan is None:raise ValueError('Storyboard file is missing')
            return from_storyboard(plan,(p['title'] or 'Untitled project')[:120],ctx.pipeline.pdir(pid),media,
                                   ctx.pipeline.request(pid),generated=generated)
        except (ValueError,OverflowError) as e:raise HTTPException(422,str(e)) from None

    @api.post(PREFIX+'/legacy/{pid}/storyboard',status_code=201,dependencies=WD)
    def convert_storyboard(pid:str):
        d,warnings=storyboard(pid,ctx.db.get_project(pid))
        return {**store.new(d),'warnings':warnings}

    @api.post(PREFIX+'/from-script/{pid}',dependencies=WD)
    def open_generated_script(pid:str):
        # A repeat request opens the same edit, including any saved changes. It never reimports its timeline.
        if not re.fullmatch(r'[a-z0-9-]{4,35}',pid):raise HTTPException(404,'Unknown script project')
        edit='src_'+pid.replace('-','_')
        with script_import_lock:
            try:return {'id':store.read(edit)['id'],'warnings':[],'created':False}
            except KeyError:pass
            p=ctx.db.get_project(pid)
            if not p or p.get('owner'):
                raise HTTPException(404,'No source project')
            staged = p['status'] == 'ready' and api.state.chat.storyboard_ready(pid)
            if not staged:
                jobs=ctx.db.list_jobs(pid,1)
                if p['status']!='done' or not jobs or jobs[0]['kind']!='chat_action' or jobs[0]['status']!='done' or ctx.db.actions(pid):
                    raise HTTPException(409,'The script Short has not finished generating')
                if not (ctx.pipeline.pdir(pid)/'final.mp4').is_file():raise HTTPException(422,'The generated MP4 is missing')
            d,warnings=storyboard(pid,p,generated=True)
            return {'id':store.new(d,source_id=edit,voice_profile=configured_voice(ctx.pipeline.request(pid)))['id'],
                    'warnings':warnings,'created':True}

    @api.post(PREFIX+'/legacy/{pid}',status_code=201,dependencies=WD)
    def import_legacy(pid:str):
        p=ctx.db.get_project(pid)
        if not p or p.get('owner') or not p['output']:raise HTTPException(404,'No completed classic render')
        path=(Path(p['dir'])/'final.mp4').resolve()
        if ctx.settings.projects_dir.resolve() not in path.parents or not path.is_file():raise HTTPException(404,'Completed MP4 is not present')
        with path.open('rb') as f:
            try:data=media.add(f,'Classic render.mp4','classic-render')
            except OverflowError as e:raise HTTPException(413,str(e)) from None
        from app.services.editor.model import Clip,uid
        doc=base_project((p['title'] or 'Classic project')[:120]);doc.tracks[3].clips.append(
            Clip(id=uid(),name=data['title'],asset=data['id'],length=max(1,int(data['duration']*doc.fps))))
        return store.new(doc)

    @api.get(PREFIX+'/media')
    def media_list(q:str='',kind:Literal['','image','video','audio','generated']='',offset:int=0):
        if len(q)>120 or not 0<=offset<=100000:raise HTTPException(422,'Invalid search')
        return {'assets':media.search(q,kind,64,offset),'next':offset+64}

    @api.post(PREFIX+'/media',status_code=201,dependencies=WD)
    def upload(file:UploadFile=File(...)):
        try:return media.add(file.file,file.filename or '')
        except OverflowError as e:raise HTTPException(413,str(e)) from None
        except ValueError as e:raise HTTPException(422,str(e)) from None
        finally:file.file.close()

    @api.get(PREFIX+'/media/{aid}')
    def details(aid:str):return media.public(asset(aid))

    @api.get(PREFIX+'/media/{aid}/file')
    def media_file(aid:str,proxy:bool=False):
        d=asset(aid);p=media.proxy_path(d)
        use_proxy=proxy and d['kind']=='video' and p.is_file()
        return FileResponse(p if use_proxy else d['path'],media_type='video/mp4' if use_proxy else content_type(d),headers={'Cache-Control':'private, max-age=3600'})

    @api.get(PREFIX+'/media/{aid}/thumb')
    def thumbnail(aid:str):
        d=asset(aid)
        if d['kind']=='audio':raise HTTPException(404)
        try:path=media.thumb(d)
        except (OSError,ValueError,subprocess.SubprocessError):raise HTTPException(422,'Could not create thumbnail') from None
        return FileResponse(path,headers={'Cache-Control':'private, max-age=3600'})

    @api.get(PREFIX+'/media/{aid}/waveform')
    def waveform(aid:str):
        d=asset(aid)
        if not d['audio'] or not d['duration']:
            return {'peaks':[]}
        cache=media.root/(aid+'.wave.json')
        if cache.is_file():
            try:return json.loads(cache.read_text())
            except (ValueError,OSError):pass
        try:
            stride=max(1,math.ceil(d['duration']*16000/640))
            graph=(f'aresample=16000,asetnsamples=n={stride}:p=0,astats=metadata=1:reset=1,'
                   'ametadata=print:key=lavfi.astats.Overall.Peak_level:file=-')
            raw=tool(['ffmpeg','-nostdin','-v','error',*inputs(d['path']),'-map','0:a:0',
                      '-af',graph,'-f','null','-'],45).stdout
        except (OSError,subprocess.SubprocessError):
            raise HTTPException(422,'Could not decode the source waveform') from None
        peaks=re.findall(rb'lavfi\.astats\.Overall\.Peak_level=(-?\d+(?:\.\d+)?|-inf)',raw)
        result={'peaks':[round(min(1,10**(float(x)/20)),3) for x in peaks[:660]]}
        from app.services.jsonio import write_text_atomic
        write_text_atomic(cache,json.dumps(result))
        return result

    @api.post(PREFIX+'/projects/{pid}/proxy/{aid}',status_code=202,dependencies=WD)
    def proxy(pid:str,aid:str):
        if asset(aid)['kind']!='video':raise HTTPException(422,'Only videos use media proxies')
        return submit(pid,'editor_proxy',{'asset':aid})

    @api.post(PREFIX+'/subtitles/parse',dependencies=WD)
    def captions(p:Subtitles):
        try:return {'clips':parse_srt(p.srt,p.fps)}
        except ValueError as e:raise HTTPException(422,str(e)) from None

    @api.get(PREFIX+'/projects/{pid}/captions.srt')
    def srt(pid:str):
        return Response(to_srt(known(pid)['document']),media_type='text/plain',headers={'Content-Disposition':'attachment; filename="captions.srt"'})

    @api.post(PREFIX+'/projects/{pid}/generate',status_code=202,dependencies=WD)
    def generate(pid:str,data:Generate):
        if data.kind!='scene_voice' and len(data.text)>4000:raise HTTPException(422,'Use at most 4,000 characters')
        if data.kind=='advice' and (data.document is None or not ctx.pipeline.scripts.llm):
            raise HTTPException(422,'Edit suggestions require a timeline and a configured writing model')
        if data.kind=='captions':
            if not data.asset or not asset(data.asset)['audio']:raise HTTPException(422,'Choose a source with audio')
        elif not data.text:raise HTTPException(422,'Provide a prompt or narration text')
        params={'data':data.model_dump()}
        if data.kind=='scene_voice':
            known(pid)
            if (data.keep_length and not 0 < data.length <= data.fps*600) or (data.lead and (not data.keep_length or data.lead>=data.length)):
                raise HTTPException(422,'Choose a narration slot of up to ten minutes with room after its lead-in')
            params['voice_profile']=scene_voice_profile(pid)
        return submit(pid,'editor_generate',params)

    @api.post(PREFIX+'/projects/{pid}/render',status_code=202,dependencies=WD)
    def queue(pid:str,request:RenderRequest):
        d=request.document
        o=Export(video_kbps={'draft':850,'half':1800,'full':4800}[request.quality],audio_kbps=128,name='Preview') if request.preview else request.options or d.export
        if (not d.end or (o.selection_only and min(d.range_out or d.end,d.end)<=d.range_in)):
            raise HTTPException(422,'Add a clip or set a nonempty range before rendering')
        params={'document':d.model_dump(),'options':o.model_dump(),'preview':request.preview,'quality':request.quality,'project_id':pid}
        return submit(pid,'editor_preview' if request.preview else 'editor_export',params)

    @api.get(PREFIX+'/projects/{pid}/jobs')
    def jobs(pid:str):
        known(pid)
        return {'jobs':[jobview(r) for r in ctx.db.list_jobs(pid,80) if r['kind'] in KINDS]}

    @api.get(PREFIX+'/projects/{pid}/jobs/{jid}')
    def status(pid:str,jid:str):return jobview(jobrow(pid,jid))

    @api.post(PREFIX+'/projects/{pid}/jobs/{jid}/cancel',dependencies=WD)
    def cancel(pid:str,jid:str):jobrow(pid,jid);return {'cancelled':ctx.jobs.cancel(jid)}

    @api.delete(PREFIX+'/projects/{pid}/jobs/{jid}',dependencies=WD)
    def remove_result(pid:str,jid:str):
        j=jobrow(pid,jid)
        if j['status'] not in ('done','cancelled','failed'):raise HTTPException(409,'Cancel the job before removing it')
        j=jobview(j)
        if j['kind'] in ('editor_export','editor_preview') and j['container'] in ('mp4','webm'):
            (results/f"{jid}.{j['container']}").unlink(missing_ok=True)
        for suffix in ('json','meters.json'):
            (results/f'{jid}.{suffix}').unlink(missing_ok=True)
        ctx.jobs.delete(jid)
        return {'deleted':True}

    @api.get(PREFIX+'/projects/{pid}/jobs/{jid}/result')
    def result(pid:str,jid:str,download:bool=False,meters:bool=False):
        j=jobrow(pid,jid)
        jj=jobview(j)
        if jj['status']!='done':raise HTTPException(409,'This job is not finished')
        if meters:
            if not jj['preview']:raise HTTPException(404,'Meters are available for program previews only')
            m=results/f'{jid}.meters.json'
            if not m.is_file():raise HTTPException(404,'Preview meter data is no longer available')
            return FileResponse(m,media_type='application/json',headers={'Cache-Control':'private, no-store'})
        if j['kind']=='editor_generate':
            path=results/f'{jid}.json'
            if not path.is_file():raise HTTPException(404,'Generation result is no longer available')
            return json.loads(path.read_text())
        if j['kind']=='editor_proxy':return {'ok':True}
        ext=jj['container'];path=results/f'{jid}.{ext}'
        if not path.is_file():raise HTTPException(404,'Render file is no longer available')
        filename=jj['name']
        if not filename.lower().endswith(f'.{ext}'):filename+=f'.{ext}'
        return FileResponse(path,media_type='video/'+ext,filename=filename if download else None,headers={'Cache-Control':'private, no-store'})
