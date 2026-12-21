import json
import wave

from tests.test_chat import ToneEngine, idle
from tests.test_workspace_narration import HEADERS, state_args, studio


def seed_clone(tts, name, consent):
    directory = tts.clones.root / name
    directory.mkdir()
    (directory / 'meta.json').write_text(json.dumps({'name':name,'consent_confirmed':consent}))
    ToneEngine().synth('A synthetic test signal.', name, 'en', 1.0, directory / 'sample.wav')


class SeparateTone(ToneEngine):
    def synth(self, text, voice, language, speed, out):
        super().synth(text, voice, language, speed, out)
        with wave.open(str(out), 'rb') as f:
            format, samples = f.getparams(), f.readframes(f.getnframes())
        with wave.open(str(out), 'wb') as f:
            f.setparams(format)
            f.writeframes(samples + samples[:24000])


def test_catalog_lists_only_available_builtins_and_consented_clones(studio):
    client, ctx, pid, sid, _ = studio
    tts = ctx.pipeline.tts
    seed_clone(tts,'allowed-actor',True)
    seed_clone(tts,'unconfirmed-actor',False)
    tts.engines['xtts'] = SeparateTone()
    url=f'/api/chat/{pid}/workspace/narration/options'
    data=client.get(url)
    assert data.status_code==200 and data.headers['cache-control']=='private, no-store'
    catalog={model['id']:{voice['id'] for voice in model['voices']} for model in data.json()['models']}
    assert 'en_GB-alba-medium' in catalog['piper'] and 'en_US-ryan-high' not in catalog['piper']
    assert catalog['xtts']=={'allowed-actor'} and 'coqui' not in catalog
    before, scene=state_args(client,pid,sid)
    for engine,voice in [('xtts','unconfirmed-actor'),('xtts','../bad'),('piper','en_US-ryan-high'),('kokoro','bf_isabella')]:
        r=client.post(f'/api/chat/{pid}/workspace/scenes/{sid}/narration',headers=HEADERS,
            json={'revision':scene['narration_revision'],'text':scene['narration'],'voice':{'engine':engine,'voice':voice}})
        assert r.status_code==422,r.text
    assert not ctx.db.list_jobs(pid)
    ctx.db.update_project(pid,owner='managed-test')
    assert client.get(url).status_code==409


def test_voice_only_edit_rebuilds_one_take_preserves_assets_and_other_takes(studio):
    client, ctx, pid, sid, default_engine = studio
    pl=ctx.pipeline
    seed_clone(pl.tts,'allowed-actor',True)
    alternative=pl.tts.engines['xtts']=SeparateTone()
    before, scene=state_args(client,pid,sid)
    timeline=pl.load_plan(pid)
    wav=pl.pdir(pid)/'tmp'/'voice.wav'
    old_audio=wav.read_bytes()
    final=pl.pdir(pid)/'final.mp4'
    original_movie=final.read_bytes()
    script_file=pl.pdir(pid)/'script.json'
    old_script=script_file.read_bytes()
    original_request=ctx.db.get_project(pid)['request']
    url=f'/api/chat/{pid}/workspace/scenes/{sid}/narration'
    payload={'revision':scene['narration_revision'],'text':scene['narration'],'voice':{'engine':'xtts','voice':'allowed-actor'}}
    queued=client.post(url,headers=HEADERS,json=payload)
    assert queued.status_code==202,queued.text
    idle(ctx,pid)
    after, changed=state_args(client,pid,sid)
    assert ctx.db.get_job(queued.json()['id'])['status']=='done'
    assert alternative.calls==[(scene['narration'],'allowed-actor')] and default_engine.calls==[]
    assert changed['narration']==scene['narration'] and changed['narration_voice']==payload['voice']
    assert after['voice_name']==before['voice_name'] and after['voice_engine']==before['voice_engine']
    assert after['voice_url']!=before['voice_url'] and wav.read_bytes()!=old_audio
    assert final.read_bytes()==original_movie and script_file.read_bytes()==old_script
    assert ctx.db.get_project(pid)['request']==original_request
    new_timeline=pl.load_plan(pid)
    assert [s.media for s in new_timeline.scenes]==[s.media for s in timeline.scenes]
    assert all(s.narration_voice is None for s in new_timeline.scenes if s.id!=sid)
    assert client.post(url,headers=HEADERS,json=payload).status_code==409

    # A later edit to another scene can still assemble the exact saved clone take.
    other=next(s for s in after['scenes'] if s['id']!=sid)
    rerun=client.post(f"/api/chat/{pid}/workspace/scenes/{other['id']}/narration",headers=HEADERS,
                      json={'revision':other['narration_revision'],'text':'This other line has been updated.'})
    assert rerun.status_code==202,rerun.text
    idle(ctx,pid)
    assert ctx.db.get_job(rerun.json()['id'])['status']=='done'
    assert len(alternative.calls)==1 and len(default_engine.calls)==1
    _, kept=state_args(client,pid,sid)
    assert kept['narration_voice']==payload['voice']

    # The ordinary whole-track rebuild uses the already-recorded selected take.
    reassembled=pl.voice(pid,pl.load_plan(pid),pl.request(pid))
    assert len(alternative.calls)==1 and len(default_engine.calls)==1
    assert next(s for s in reassembled.scenes if s.id==sid).narration_voice.voice=='allowed-actor'

    reset=client.post(url,headers=HEADERS,json={'revision':kept['narration_revision'],'text':kept['narration'],'voice':None})
    assert reset.status_code==202,reset.text
    idle(ctx,pid)
    _, fallback=state_args(client,pid,sid)
    assert fallback['narration_voice'] is None and len(alternative.calls)==1
    assert all('narration_voice' not in s for s in pl.load_plan(pid).model_dump()['scenes'])
