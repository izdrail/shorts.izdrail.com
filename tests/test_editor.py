from __future__ import annotations

import io
import json
import shutil
import subprocess
import wave
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app.context import build_app
from app.main import create_app
from app.services.editor.model import Clip, Document, Effect, Export, Key, TextStyle, Transition, base_project, migrate, parse_srt, uid
from app.services.editor.render import encoders
from conftest import login

P='/api/editor'
H={'X-Shorts-Editor':'1'}


@pytest.fixture
def app_fixture(settings):
    ctx=build_app(settings)
    api=create_app(ctx)
    return ctx,TestClient(api)


def cli(*args):
    return subprocess.run(['ffmpeg','-nostdin','-v','error','-threads','2',*map(str,args)],check=True,capture_output=True,timeout=35).stdout


def mkclient(app_fixture):
    return login(app_fixture[1])


def mkproject(client):
    r=client.post(P+'/projects',headers=H,json={'title':'Working edit'})
    assert r.status_code==201,r.text
    return r.json()


def asset(client,path):
    with path.open('rb') as f:
        r=client.post(P+'/media',headers=H,files={'file':(path.name,f)})
    assert r.status_code==201,r.text
    return r.json()


def put(c,p,revision,d,client='tab_abcd'):
    return c.put(f"{P}/projects/{p}",headers=H,json={'revision':revision,'client':client,'document':d})


def test_protected_additive_pages(app_fixture):
    _,c=app_fixture
    assert c.get(P+'/projects').status_code==401
    assert c.get('/editor',headers={'Accept':'text/html'},follow_redirects=False).status_code==303
    login(c)
    assert c.post(P+'/projects',json={'title':'Blocked'}).status_code==403
    assert c.post(P+'/projects',headers={**H,'Sec-Fetch-Site':'same-site'},json={'title':'Blocked'}).status_code==403
    for path in ['/','/classic','/editor','/library']:
        assert c.get(path).status_code==200
    p=mkproject(c)
    r=c.get(f"/editor/{p['id']}")
    assert r.status_code==200 and 'Program monitor' in r.text and '/static/editor/app.mjs' in r.text
    assert c.get(f'/editor/{uuid4().hex}').status_code==404
    assert c.get('/static/editor/app.mjs').headers['Content-Type'].startswith(('text/javascript','application/javascript'))


def test_versioned_state_reopen_conflict_copy_and_recovery(app_fixture):
    c=mkclient(app_fixture);p=mkproject(c);url=f"{P}/projects/{p['id']}"
    d=p['document'];d['title']='Revision two';d['assets']={'some_asset':'Reference'}
    s=put(c,p['id'],1,d);assert s.json()['revision']==2,s.text
    assert c.get(url).json()['document']==d
    assert put(c,p['id'],1,d).status_code==409
    assert c.get(url+'/snapshots/revisions/1').json()['title']=='Working edit'
    d['title']='Unsaved edit';r=c.post(url+'/autosave',headers=H,json={'revision':2,'client':'tab_abcd','document':d})
    assert r.status_code==200 and c.get(url).json()['title']=='Revision two'
    assert c.get(url+'/snapshots/recovery/tab_abcd').json()['title']=='Unsaved edit'
    copy_r=c.post(P+'/projects/import',headers=H,json=c.get(url+'/snapshots/recovery/tab_abcd').json())
    assert copy_r.status_code==201 and copy_r.json()['id']!=p['id']
    assert put(c,p['id'],2,d).json()['revision']==3
    assert c.get(url+'/snapshots').json()['recovery']==[]
    d['version']=999
    assert put(c,p['id'],3,d).status_code==422
    with pytest.raises(ValueError,match='Unsupported'):
        migrate(d)


def test_project_validation_and_captions(app_fixture):
    c=mkclient(app_fixture);p=mkproject(c);d=p['document']
    with pytest.raises(ValueError,match='WebM'):
        Export(container='webm')
    c1=Clip(id=uid(),name='Clip',asset='media',length=27)
    b=base_project('Example')
    b.tracks[3].clips.extend([c1,c1]);assert 'IDs must be unique' in put(c,p['id'],1,b.model_dump()).text
    r=c.post(P+'/subtitles/parse',headers=H,json={'srt':'1\n00:00:00,500 --> 00:00:01,350\nStart here.\n\n2\n00:00:01,500 --> 00:00:02,000\nThen cut.\n','fps':30})
    assert r.status_code==200,r.text
    clips=r.json()['clips'];assert [x['start'] for x in clips]==[15,45]
    assert c.post(P+'/subtitles/parse',headers=H,json={'srt':'1\n 00:00:77,100 --> 00:00:00,200\nInvalid'}).status_code==422
    d['tracks'][0]['clips']=clips
    assert put(c,p['id'],1,d).status_code==200
    exported=c.get(f"{P}/projects/{p['id']}/captions.srt").text
    assert [x.text.text for x in parse_srt(exported,30)]==['Start here.','Then cut.']


@pytest.mark.skipif(shutil.which('ffmpeg') is None,reason='FFmpeg unavailable')
def test_media_import_probe_proxy_and_actual_composition(app_fixture,tmp_path):
    ctx,c=app_fixture;login(c);p=mkproject(c);pid=p['id'];r=f'{P}/projects/{pid}'
    red=tmp_path/'red.png';Image.new('RGB',(320,240),'#ed311e').save(red)
    blue=tmp_path/'blue.mp4';cli('-f','lavfi','-i','color=c=blue:s=320x240:r=30:d=3','-an','-c:v','libx264','-threads:v','2',blue)
    tone=tmp_path/'narration.wav';cli('-f','lavfi','-i','sine=frequency=554:sample_rate=48000:duration=3',tone)
    im,vid,aud=[asset(c,x) for x in [red,blue,tone]]
    assert [x['kind'] for x in [im,vid,aud]]==['image','video','audio']
    assert c.get(P+'/media').json()['assets'][0]['id']==aud['id']
    assert c.get(P+'/media',params={'q':'NARRATION','kind':'audio'}).json()['assets'][0]['id']==aud['id']
    assert c.get(vid['thumb']).headers['content-type']=='image/jpeg'
    assert c.get(aud['url'],headers={'Range':'bytes=0-19'}).status_code==206
    w=c.get(f"{P}/media/{aud['id']}/waveform").json()['peaks']; assert w and max(w)>0.05
    assert c.post(P+'/media',headers=H,files={'file':('bad.mp4',b'not media')}).status_code==422
    assert c.post(P+'/media',headers=H,files={'file':('playlist.m3u8',b'data')}).status_code==422
    proxy=c.post(r+'/proxy/'+vid['id'],headers=H,json={}); assert proxy.status_code==202,proxy.text
    assert ctx.jobs.wait(proxy.json()['id'],30)['status']=='done'
    assert c.get(f"{P}/media/{vid['id']}").json()['proxy']
    doc=base_project('Short edit',180,320)
    lower=Clip(id=uid(),name='red still',asset=im['id'],length=66)
    upper=Clip(id=uid(),name='blue clip',asset=vid['id'],start=30,length=60,source_in=6,
               effects=[Effect(kind='brightness',value=.05)],
               keys={'scale':[Key(frame=0,value=.6,ease='smooth'),Key(frame=30,value=.85)]})
    doc.tracks[3].clips.append(lower);doc.tracks[2].clips.append(upper)
    narration=Clip(id=uid(),name='narration',asset=aud['id'],length=90,gain=3,fade_in=15,fade_out=15)
    doc.tracks[4].clips.append(narration)
    title=Clip(id=uid(),name='title',text=TextStyle(text='Night sky',size=.16,shadow=False),length=25,y=-.30)
    cap=Clip(id=uid(),name='caption',text=TextStyle(text='A subtitle',size=.08),start=65,length=25,y=.32)
    doc.tracks[1].clips.append(title);doc.tracks[0].clips.append(cap)
    doc.transitions.append(Transition(clip_id=upper.id,kind='dissolve',length=12))
    assert put(c,pid,1,doc.model_dump()).status_code==200
    doc=Document.model_validate(c.get(r).json()['document'])
    opts=Export(name='working edit',width=180,height=320)
    outputs={}
    for preview in (True,False):
        create=c.post(r+'/render',headers=H,json={'document':doc.model_dump(),'options':opts.model_dump(),'preview':preview})
        assert create.status_code==202,create.text
        jid=create.json()['id'];j=ctx.jobs.wait(jid,35);assert j['status']=='done',j['log']
        file=c.get(f'{r}/jobs/{jid}/result');assert file.status_code==200
        path=tmp_path/('preview.mp4' if preview else 'result.mp4');path.write_bytes(file.content);outputs[preview]=path
        assert c.get(f'{r}/jobs/{jid}').json()['progress']==1.
        if preview:
            meter=c.get(f'{r}/jobs/{jid}/result?meters=true').json()
            assert .09<=meter['step']<=.15 and max(meter['tracks'][doc.tracks[4].id])>.07
        if not preview:
            assert 'working%20edit.mp4' in c.get(f'{r}/jobs/{jid}/result?download=true').headers['content-disposition']
    def frame(path,at):
        return Image.frombytes('RGB',(180,320),cli('-ss',at,'-i',path,'-frames:v','1','-f','rawvideo','-pix_fmt','rgb24','-'))
    first=frame(outputs[False],.4);during=frame(outputs[False],1.1);after=frame(outputs[False],1.8);cap_frame=frame(outputs[False],2.45)
    r0,g0,b0=first.getpixel((90,150));assert r0>b0+150
    rn,gn,bn=during.getpixel((90,150)); assert bn>35 and rn>70,(rn,gn,bn)
    r2,g2,b2=after.getpixel((90,150));assert b2>r2+130,(r2,g2,b2)
    assert sum(min(p)>195 for p in first.crop((20,35,160,105)).getdata())>30
    assert sum(min(p)>195 for p in cap_frame.crop((10,240,170,300)).getdata())>12
    prox=frame(outputs[True],1.8);assert abs(prox.getpixel((90,150))[2]-b2)<20
    stats=json.loads(subprocess.check_output(['ffprobe','-v','error','-show_streams','-show_format','-of','json',str(outputs[False])]))
    assert [v['codec_type'] for v in stats['streams']]==['video','audio']
    assert 2.98<=float(stats['format']['duration'])<=3.08
    from array import array
    samples=array('h');samples.frombytes(cli('-i',outputs[False],'-map','0:a:0','-ac','1','-ar','8000','-f','s16le','-'))
    assert max(map(abs,samples[8000:13000]))>1000
    assert max(map(abs,samples[:450])) < max(map(abs,samples[8000:13000]))*.30
    assert max(map(abs,samples[-450:])) < max(map(abs,samples[8000:13000]))*.30


@pytest.mark.skipif(shutil.which('ffmpeg') is None,reason='FFmpeg unavailable')
def test_export_in_out_webm_and_job_ownership(app_fixture,tmp_path):
    if 'libvpx-vp9' not in encoders():pytest.skip('VP9 encoder unavailable')
    ctx,c=app_fixture;login(c);left=mkproject(c)['id'];right=mkproject(c)['id']
    red=tmp_path/'one.png';Image.new('RGB',(200,200),'#44aa77').save(red);a=asset(c,red)
    d=base_project('Square',128,128,fps=24);d.tracks[3].clips.append(Clip(id=uid(),name='test image',asset=a['id'],length=54))
    d.range_in=12;d.range_out=36;o=Export(selection_only=True,container='webm',video_codec='vp9',audio_codec='opus',fps=30)
    j=c.post(f'{P}/projects/{left}/render',headers=H,json={'document':d.model_dump(),'options':o.model_dump()}).json();job=j['id']
    assert c.get(f'{P}/projects/{right}/jobs/{job}').status_code==404
    assert c.post(f'{P}/projects/{right}/jobs/{job}/cancel',headers=H,json={}).status_code==404
    assert ctx.jobs.wait(job,30)['status']=='done'
    r=c.get(f'{P}/projects/{left}/jobs/{job}/result');assert r.headers['content-type']=='video/webm'
    output=tmp_path/'out.webm';output.write_bytes(r.content)
    ff=json.loads(subprocess.check_output(['ffprobe','-v','error','-show_streams','-show_format','-of','json',str(output)]))
    assert 1.00<=float(ff['format']['duration'])<=1.10
    assert [x['codec_name'] for x in ff['streams']]==['vp9','opus']


def test_queue_does_not_remove_editor_exports(app_fixture,tmp_path):
    ctx,c=app_fixture;login(c);p=mkproject(c);pid=p['id'];root=f'{P}/projects/{pid}'
    jid=ctx.db.create_job(pid,'editor_export',{'options':{'container':'mp4','name':'retained'}})
    ctx.db.update_job(jid,status='done',stage='done')
    render=ctx.settings.root/'editor-renders'/f'{jid}.mp4';render.write_bytes(b'fixture')
    assert '/editor/'+pid in c.get('/queue').text
    assert c.post(f'/jobs/{jid}/retry',follow_redirects=False).status_code==409
    assert c.post(f'/jobs/{jid}/delete',follow_redirects=False).status_code==409
    assert c.post('/queue/clear-finished',follow_redirects=False).status_code==303
    assert c.get(f'{root}/jobs/{jid}/result').status_code==200
    assert c.delete(f'{root}/jobs/{jid}',headers=H).json()['deleted']
    assert not render.exists()
    assert c.get(f'{root}/jobs/{jid}').status_code==404


def test_generated_artifacts_use_existing_adapters(app_fixture,tmp_path,monkeypatch):
    ctx,c=app_fixture;login(c);p=mkproject(c);pid=p['id'];url=f'{P}/projects/{pid}'
    f=tmp_path/'scene.jpg';Image.new('RGB',(480,480),'#559077').save(f)
    observed={}
    def image(prompt):
        observed['image']=prompt
        return ctx.pipeline.lib.add(f,source='ai-generated',title='An editor asset')
    monkeypatch.setattr(ctx.pipeline.imagegen,'generate',image)
    rs=c.post(url+'/generate',headers=H,json={'kind':'image','text':'An illustration for the edit'}).json()
    assert ctx.jobs.wait(rs['id'],10)['status']=='done'
    got=c.get(f"{url}/jobs/{rs['id']}/result").json()['asset']
    assert got['source']=='ai-generated' and observed['image']=='An illustration for the edit'
    assert got['id']==c.get(P+'/media?kind=generated').json()['assets'][0]['id']
    assert c.get(url).json()['document']==p['document']
    class Model:
        def complete(self,prompt,**_):
            observed['advice']=prompt
            return '{"tips":["Add a short opening cut."]}'
    monkeypatch.setattr(ctx.pipeline.scripts,'llm',Model())
    d=p['document'];d['title']='Do not transmit private project name'
    rs=c.post(url+'/generate',headers=H,json={'kind':'advice','text':'Improve the pacing','document':d}).json()
    assert ctx.jobs.wait(rs['id'],10)['status']=='done'
    tips=c.get(f"{url}/jobs/{rs['id']}/result").json()['tips']
    assert len(tips)==1 and 'Improve the pacing' in observed['advice'] and d['title'] not in observed['advice']


def test_classic_storyboard_migration_keeps_original(app_fixture,tmp_path):
    from app.schemas.models import GenerationRequest, MediaChoice, Scene, ScenePlan
    ctx,c=app_fixture;login(c)
    legacy=ctx.pipeline.create(GenerationRequest(topic='Import test',music=False),title='Editable legacy project')
    im=tmp_path/'legacy.jpg';Image.new('RGB',(480,480),'#417d99').save(im)
    art=ctx.pipeline.lib.add(im,source='upload',title='Original classic still')
    classic=ScenePlan(width=360,height=640,duration=4,scenes=[Scene(id='scene-001',index=0,start=0,end=4,
        headline='Classic title',narration='Read me.',media=MediaChoice(asset_id=art['id'],path=art['path']))])
    ctx.pipeline.save_plan(legacy,classic)
    assert c.get(P+'/legacy').json()['projects']==[{'id':legacy,'title':'Editable legacy project','prepared':True,'finished':False}]
    r=c.post(f'{P}/legacy/{legacy}/storyboard',headers=H,json={});assert r.status_code==201,r.text
    converted=r.json();d=converted['document']
    assert converted['id']!=legacy and not converted['warnings']
    assert d['tracks'][1]['clips'][0]['text']['text']=='Classic title'
    assert d['tracks'][3]['clips'][0]['asset']==art['id']
    assert ctx.pipeline.load_plan(legacy)==classic


def test_script_handoff_requires_completed_chat_and_reopens_saved_edit(app_fixture, tmp_path, monkeypatch):
    from app.schemas.models import GenerationRequest, MediaChoice, Scene, ScenePlan
    ctx, c = app_fixture
    login(c)
    # Keep the real Chat API and project creation; control the worker status and fixture assets.
    enqueue = ctx.jobs._enqueue
    monkeypatch.setattr(ctx.jobs, '_enqueue', lambda jid: None)
    start = c.post('/api/chat', json={'mode': 'script', 'text': 'Light rises above the valley. The river runs toward the sea.'})
    assert start.status_code == 200 and start.json()['open_editor'] is True
    pid = start.json()['project_id']
    url = f'{P}/from-script/{pid}'
    req = ctx.pipeline.request(pid).model_copy(update={'tts_engine':'kokoro','voice':'af_heart','language':'en_GB','voice_speed':1.25})
    ctx.db.update_project(pid, request=req.model_dump(mode='json'))
    assert c.post(url).status_code == 403
    assert c.post(url, headers={**H, 'Sec-Fetch-Site': 'cross-site'}).status_code == 403
    assert c.get(f'/api/chat/{pid}').json()['editor_ready'] is False
    assert c.post(url, headers=H).status_code == 409
    assert c.get(P+'/projects').json() == {'projects': []}

    d = ctx.pipeline.pdir(pid)
    wav = d/'voice.wav'
    cli('-f', 'lavfi', '-i', 'sine=frequency=440:duration=3.85:sample_rate=24000', wav)
    music = d/'hf/assets/audio/music.wav'
    music.parent.mkdir(parents=True)
    shutil.copyfile(wav, music)
    source = tmp_path/'scene.mp4'
    cli('-f', 'lavfi', '-i', 'color=c=blue:s=360x640:r=30:d=2', '-c:v', 'libx264', '-threads:v', '1', source)
    art = ctx.pipeline.lib.add_video(source, '0'*32, 'Generated B-roll')
    plan = ScenePlan(width=360,height=640,duration=4,voice_path=str(wav),scenes=[Scene(id='s1',index=0,start=0,end=2.613,
        headline='Valley',narration='Light rises above the valley.',media=MediaChoice(asset_id=art['id'],path=art['path'],kind='video')),
        Scene(id='s2',index=1,start=2.613,end=4,headline='River',narration='The river runs toward the sea.',
              media=MediaChoice(asset_id=art['id'],path=art['path'],kind='video'))])
    ctx.pipeline.save_plan(pid, plan)
    shutil.copyfile(source, d/'final.mp4')
    ctx.db.update_project(pid, status='done', output=str(d/'final.mp4'))
    job = ctx.db.list_jobs(pid,1)[0]
    action = json.loads(job['params'])['action_id']
    ctx.db.update_job(job['id'], status='failed')
    ctx.db.update_action(action, state='failed')
    assert c.get(f'/api/chat/{pid}').json()['editor_ready'] is False  # no stale output handoff after failure
    assert c.post(url, headers=H).status_code == 409
    ctx.db.update_job(job['id'], status='done')
    ctx.db.update_action(action, state='done')
    assert c.get(f'/api/chat/{pid}').json()['editor_ready'] is True

    r = c.post(url, headers=H)
    assert r.status_code == 200 and r.json()['created'] and not r.json()['warnings'], r.text
    edit = r.json()['id']
    assert c.get(f'/editor/{edit}').status_code == 200
    doc = c.get(f'{P}/projects/{edit}').json()['document']
    tracks = {t['name']:t['clips'] for t in doc['tracks']}
    assert tracks['Titles'][0]['text']['text'] == 'Valley'
    assert [(x['start'],x['length'],x['asset']) for x in tracks['Main video']] == [
        (0,60,art['id']),(60,18,art['id']),(78,42,art['id'])]
    voice = tracks['Narration']
    assert [(x['name'], x['start'], x['length'], x['source_in']) for x in voice] == [
        ('Scene 01 narration', 0, 78, 0), ('Scene 02 narration', 78, 42, 0)]
    assert voice[0]['asset'] != voice[1]['asset']
    assert [x['narration'] for x in voice] == ['Light rises above the valley.','The river runs toward the sea.']
    with wave.open(str(wav), 'rb') as original:
        pcm = original.readframes(original.getnframes())
    rebuilt = b''
    for x in voice:
        blob = c.get(f"{P}/media/{x['asset']}/file")
        assert blob.status_code == 200
        with wave.open(io.BytesIO(blob.content), 'rb') as segment:
            assert (segment.getframerate(),segment.getnframes()) == (24000,x['length']*800)
            rebuilt += segment.readframes(segment.getnframes())
    # Concatenating the scene files reproduces every source PCM byte. Only the final visual hold adds silence.
    assert rebuilt[:len(pcm)] == pcm
    assert len(rebuilt) == 4*24000*2 and set(rebuilt[len(pcm):]) == {0}
    assert tracks['Music'][0]['length'] == 116
    assert tracks['Music'][0]['gain'] == pytest.approx(-4.437, abs=.01)
    doc['title'] = 'Keep my editor changes'
    voice[1]['length'] -= 1
    assert put(c,edit,1,doc).status_code == 200
    assert c.post(url,headers=H).json() == {'id':edit,'warnings':[],'created':False}
    reopened = c.get(f'{P}/projects/{edit}').json()
    assert reopened['title'] == doc['title'] and reopened['document']['tracks'][4]['clips'][1]['length'] == 41
    assert len(c.get(P+'/projects').json()['projects']) == 1
    assert ctx.pipeline.load_plan(pid) == plan and (d/'final.mp4').read_bytes() == source.read_bytes()

    # Editor TTS uses the captured project voice even after the source request changes.
    changed = req.model_copy(update={'tts_engine':'piper','voice':'different-voice','voice_speed':1.0})
    ctx.db.update_project(pid, request=changed.model_dump(mode='json'))
    monkeypatch.setattr(ctx.jobs, '_enqueue', enqueue)
    short = tmp_path/'rewritten.wav'
    cli('-f', 'lavfi', '-i', 'sine=frequency=550:duration=1.2:sample_rate=24000', short)
    calls = []

    def speak(text, **voice):
        calls.append((text,voice))
        return wav if text == 'Does not fit' else short

    monkeypatch.setattr(ctx.pipeline.tts, 'speak', speak)
    root = f'{P}/projects/{edit}'

    def synth(text, **slot):
        res=c.post(root+'/generate',headers=H,json={'kind':'scene_voice','text':text,'fps':30,**slot})
        assert res.status_code==202,res.text
        jid=res.json()['id']
        return ctx.jobs.wait(jid,10),root+f'/jobs/{jid}/result'

    job,output=synth('The valley glows.',length=78,lead=12,keep_length=True)
    assert job['status']=='done',job['error']
    replacement=c.get(output).json()
    assert replacement['narration']=='The valley glows.' and replacement['length']==78 and replacement['lead']==12
    blob=c.get(f"{P}/media/{replacement['asset']['id']}/file").content
    with wave.open(io.BytesIO(blob),'rb') as segment, wave.open(str(short),'rb') as generated:
        assert segment.getnframes()==78*800
        data=segment.readframes(segment.getnframes()); spoken=generated.readframes(generated.getnframes())
        assert data[:12*1600]==bytes(12*1600) and data[12*1600:12*1600+len(spoken)]==spoken
    job,_=synth('Does not fit',length=30,keep_length=True)
    assert job['status']=='failed' and 'slot is 1.00s' in job['error']
    job,output=synth('A new scene voice.')
    assert job['status']=='done' and c.get(output).json()['length']==36
    assert len(calls)==3 and all(v=={'engine':'kokoro','voice':'af_heart','language':'en_GB','speed':1.25} for _,v in calls)
    assert c.get(root).json()==reopened  # generating a file is not a hidden edit or save

    # Only the opted-in edit uses the replacement, including on actual export.
    edited=reopened['document']
    clip=edited['tracks'][4]['clips'][0]
    clip.update(asset=replacement['asset']['id'],narration=replacement['narration'],narration_lead=replacement['lead'])
    edited['tracks'][5]['muted']=True
    assert put(c,edit,reopened['revision'],edited).status_code==200
    res=c.post(root+'/render',headers=H,json={'document':edited})
    assert res.status_code==202,res.text
    jid=res.json()['id']
    render=ctx.jobs.wait(jid,20)
    assert render['status']=='done',render['log']
    export_file=tmp_path/'scene-narration-export.mp4'
    export_file.write_bytes(c.get(f'{root}/jobs/{jid}/result').content)
    from array import array
    samples=array('h');samples.frombytes(cli('-i',export_file,'-map','0:a:0','-ac','1','-ar','8000','-f','s16le','-'))
    def measured_hz(start):
        part=samples[start:start+3200]
        return sum(x<=0<y for x,y in zip(part,part[1:]))/.4
    assert measured_hz(6400)==pytest.approx(550,abs=6)
    assert measured_hz(22400)==pytest.approx(440,abs=6)
    assert (d/'final.mp4').read_bytes()==source.read_bytes()

    # A finished Classic job can still be imported manually, but cannot trigger this Chat handoff.
    classic = ctx.pipeline.create(GenerationRequest(topic='Classic fixture', script_text='Manual project.'))
    j = ctx.db.create_job(classic, 'full', {})
    ctx.db.update_job(j, status='done')
    ctx.db.update_project(classic, status='done')
    assert c.get(f'/api/chat/{classic}').json()['editor_ready'] is False
    assert c.post(f'{P}/from-script/{classic}', headers=H).status_code == 409
