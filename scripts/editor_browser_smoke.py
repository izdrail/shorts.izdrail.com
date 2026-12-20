#!/usr/bin/env python3
"""Opt-in isolated Chromium smoke and evidence for the Shorts editor (requires Playwright)."""
from __future__ import annotations

import argparse
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.request import urlopen

from PIL import Image
from playwright.sync_api import expect, sync_playwright


def fixture_app():
    """Stub only generation in the disposable browser test. The web routes and import/render are real."""
    from app.main import app
    from app.schemas.models import MediaChoice, Scene, ScenePlan, Script

    ctx = app.state.ctx
    media = Path(os.environ['SHORTS_EDITOR_SMOKE_MEDIA'])
    chat = app.state.chat
    execute = chat.execute

    def render_fixture(pid, kind, args, job):
        if kind != 'generate':
            return execute(pid, kind, args, job)
        target = ctx.pipeline.pdir(pid)
        req = ctx.pipeline.request(pid)
        job.progress('media', .55)
        time.sleep(2.2)
        job.check_cancel()
        if req.script_text.startswith('A failed fixture'):
            raise RuntimeError('Fixture generation failed')
        a = ctx.pipeline.lib.add_video(media/'forest-morning.mp4', '1'*32, 'Generated forest B-roll')
        voice = target/'voice.wav'
        shutil.copyfile(media/'narration.wav', voice)
        sound = target/'hf/assets/audio'
        sound.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(media/'ambient-score.wav', sound/'music.wav')
        final = target/'final.mp4'
        shutil.copyfile(media/'forest-morning.mp4', final)
        ctx.pipeline.save_script(pid, Script(title='Script handoff fixture', hook=req.script_text, sections=[]))
        ctx.pipeline.save_plan(pid, ScenePlan(width=360,height=640,duration=32,voice_path=str(voice),scenes=[
            Scene(id='opening',index=0,start=0,end=14,narration='The morning light reaches the valley.',headline='The valley wakes',
                  media=MediaChoice(asset_id=a['id'],path=a['path'],kind='video')),
            Scene(id='forest',index=1,start=14,end=32,narration='The quiet forest wakes beneath the granite cliff.',headline='Beneath the granite cliff',
                  media=MediaChoice(asset_id=a['id'],path=a['path'],kind='video'))]))
        ctx.db.update_project(pid, status='done', output=str(final))

    ctx.pipeline.tts.speak = lambda text, **settings: media/'generated-voice.wav'
    chat.execute = render_fixture
    return app


def run(out, photos, chrome):
    from app.auth import hash_password
    root=Path(__file__).resolve().parents[1]
    with tempfile.TemporaryDirectory(prefix='shorts-editor-ui-') as scratch:
        src=Path(scratch)
        (src/'data').mkdir()
        password='local-editor-fixture'
        env={**os.environ,'DATA_DIR':str(src/'data'),'ADMIN_USER':'local','ADMIN_PASSWORD_HASH':hash_password(password,1000),
             'SECRET_KEY':'local-isolated-fixture-not-a-real-secret-42000','COOKIE_SECURE':'false',
             'HF_HUB_OFFLINE':'1','PIPER_VOICE':'en_GB-alba-medium','SHORTS_EDITOR_SMOKE_MEDIA':str(src),
             'VIDEO_GENERATION_URL':'http://127.0.0.1:9','VIDEO_GENERATION_TOKEN':'isolated-browser-fixture-not-a-credential'}
        with socket.socket() as sock:
            sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
        base=f'http://127.0.0.1:{port}'
        a,b,still=src/'lake-opening.mp4',src/'forest-morning.mp4',src/'sunrise-still.jpg'
        audio,music=src/'narration.wav',src/'ambient-score.wav'
        for img,vid,color in [('dawn.jpg',a,'#2e6684'),('grove.jpg',b,'#33524c')]:
            p=src/img
            if photos and (photos/img).is_file():p.write_bytes((photos/img).read_bytes())
            else:Image.new('RGB',(360,640),color).save(p)
            subprocess.run(['ffmpeg','-nostdin','-v','error','-loop','1','-i',str(p),'-vf',
                            'scale=360:640:force_original_aspect_ratio=increase,crop=360:640','-t','18',
                            '-c:v','libx264','-threads:v','2','-preset','ultrafast','-pix_fmt','yuv420p',str(vid)],check=True,timeout=25)
        if photos and (photos/'valley.jpg').is_file():still.write_bytes((photos/'valley.jpg').read_bytes())
        else:Image.new('RGB',(360,640),'#927135').save(still)
        for p,f in [(audio,420),(music,554)]:
            subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i',f'sine=frequency={f}:duration=32',str(p)],check=True,timeout=20)
        subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','sine=frequency=640:duration=1.2:sample_rate=24000',
                        str(src/'generated-voice.wav')],check=True,timeout=20)
        (src/'guide.srt').write_text('1\n00:00:00,700 --> 00:00:02,700\nBefore the valley wakes.\n\n2\n00:00:03,000 --> 00:00:05,400\nThe hills catch the light.\n')
        with (src/'studio.log').open('w+b') as log:
            proc=subprocess.Popen([sys.executable,'-m','uvicorn','scripts.editor_browser_smoke:fixture_app','--factory','--host','127.0.0.1','--port',str(port),'--log-level','warning'],cwd=root,env=env,stdout=log,stderr=log)
            try:
                for _ in range(150):
                    try:
                        with urlopen(base+'/health',timeout=.5):break
                    except OSError:
                        if proc.poll() is not None:raise RuntimeError('Local Studio exited while starting')
                        time.sleep(.1)
                else:raise RuntimeError('Local Studio did not become ready')
                with sync_playwright() as pw:
                    browser=pw.chromium.launch(executable_path=chrome,headless=True,args=['--no-sandbox','--use-gl=angle','--use-angle=swiftshader'])
                    page=browser.new_page(viewport={'width':1600,'height':1000},accept_downloads=True)
                    page.set_default_timeout(8000)
                    errors=[]
                    page.on('pageerror',lambda error:errors.append(str(error)))
                    page.goto(base+'/editor');page.locator('[name=username]').fill('local');page.locator('[name=password]').fill(password)
                    page.locator('form button[type=submit], form button').first.click()
                    expect(page.locator('#workspaces')).to_contain_text('Projects')
                    click=lambda act:page.locator(f'button[data-act="{act}"]').first.click()
                    nav=lambda view:page.locator(f'#workspaces [data-view="{view}"]').click()
                    click('new');page.locator('[data-form=new] [name=title]').fill('First Light in the Valley');page.locator('[data-form=new] button[type=submit]').click()
                    expect(page.locator('#project-name')).to_have_text('First Light in the Valley')
                    # Keep the test isolated and CPU friendly. The production default remains 1080×1920.
                    nav('Projects')
                    for k,n in [('width','360'),('height','640')]:
                        el=page.locator(f'[data-field="project.{k}"]');el.fill(n);el.press('Tab')
                    nav('Media');page.locator('#asset-file').set_input_files([a,b,still,audio,music]);
                    expect(page.locator('.asset')).to_have_count(5,timeout=20000)
                    track=lambda name:page.locator('.trackrow').filter(has=page.locator('.trackhead .name',has_text=name)).locator('.lane')
                    media=lambda title:page.locator('.asset').filter(has_text=title)
                    # Drag at exact CSS positions; 48 pixels per second in a fresh profile.
                    media('lake-opening.mp4').drag_to(track('Main video'),target_position={'x':7,'y':17})
                    expect(track('Main video').locator('.clip')).to_have_count(1)
                    media('forest-morning.mp4').drag_to(track('B-roll'),target_position={'x':168,'y':17})
                    media('sunrise-still.jpg').drag_to(track('Main video'),target_position={'x':1000,'y':17})
                    media('narration.wav').drag_to(track('Narration'),target_position={'x':3,'y':17})
                    media('ambient-score.wav').drag_to(track('Music'),target_position={'x':2,'y':17})
                    expect(page.locator('.clip')).to_have_count(5)
                    # Verify split, keyboard undo / redo, and pointer trim/move.
                    nav('Timeline')
                    target=track('Main video').locator('.clip').first
                    target.click(position={'x':25,'y':9})
                    root_ruler=page.locator('.ruler-lane')
                    root_ruler.click(position={'x':102,'y':12})
                    target.click(position={'x':25,'y':9});page.keyboard.press('s')
                    expect(track('Main video').locator('.clip')).to_have_count(3)
                    page.keyboard.press('Control+z');expect(track('Main video').locator('.clip')).to_have_count(2)
                    page.keyboard.press('Control+Shift+z');expect(track('Main video').locator('.clip')).to_have_count(3)
                    broll=track('B-roll').locator('.clip').first
                    box=broll.bounding_box();page.mouse.move(box['x']+45,box['y']+12);page.mouse.down();page.mouse.move(box['x']+95,box['y']+12,steps=7);page.mouse.up()
                    moved=track('B-roll').locator('.clip').first.bounding_box();assert moved['x']>box['x']+30
                    page.mouse.move(moved['x']+moved['width']-2,moved['y']+13);page.mouse.down()
                    page.mouse.move(moved['x']+moved['width']-102,moved['y']+13,steps=7);page.mouse.up()
                    trimmed=track('B-roll').locator('.clip').first.bounding_box(); assert trimmed['width']<moved['width']-70
                    # Work with a selected title and with clip effects/keys.
                    broll.click(position={'x':27,'y':11});nav('Effects')
                    page.locator('[data-fx=contrast]').click();page.locator('[data-transition=dissolve]').click()
                    click('key-add');page.locator('[data-field=key-value]').fill('1.25');page.locator('[data-field=key-value]').press('Tab')
                    expect(page.locator('#right')).to_contain_text('Contrast')
                    root_ruler.click(position={'x':340,'y':12});broll.click(position={'x':25,'y':10});click('key-add')
                    page.locator('[data-field=key-value]').last.fill('1.06');page.locator('[data-field=key-value]').last.press('Tab')
                    page.locator('[data-field=key-ease]').first.select_option('smooth')
                    root_ruler.click(position={'x':230,'y':12});nav('Titles');page.locator('#left [data-act=new-title]').first.click()
                    text=page.locator('[data-field="text.text"]');text.fill('First light\nin the valley');text.press('Tab')
                    y=page.locator('[data-field="clip.y"]');y.fill('.29');y.press('Tab')
                    page.locator('#srt-file').set_input_files(src/'guide.srt');expect(track('Captions').locator('.clip')).to_have_count(2)
                    track('Narration').locator('.clip').first.click(position={'x':60,'y':10});nav('Audio')
                    gain=page.locator('[data-field="clip.gain"]');gain.fill('-4');gain.press('Tab')
                    fade=page.locator('[data-field="clip.fade_in"]');fade.fill('15');fade.press('Tab')
                    expect(page.locator('#right')).to_contain_text('Master')
                    click('save');expect(page.locator('#status-left')).to_contain_text('Saved')
                    pid=page.url.rsplit('/',1)[-1];saved=page.request.get(base+'/api/editor/projects/'+pid).json()['document']
                    assert saved['width']==360 and saved['height']==640
                    assert len(saved['tracks'][0]['clips'])==2
                    assert saved['tracks'][1]['clips'][0]['text']['text']=='First light\nin the valley'
                    assert saved['tracks'][2]['clips'][0]['effects'][0]['kind']=='contrast'
                    assert saved['tracks'][2]['clips'][0]['keys']['scale'][0]['value']==1.25
                    assert saved['tracks'][4]['clips'][0]['gain']==-4
                    page.reload();expect(page.locator('.clip')).to_have_count(9)
                    root_ruler.click(position={'x':270,'y':11});click('preview')
                    expect(page.locator('#frame-note')).to_contain_text('Sequence',timeout=65000)
                    for _ in range(40):
                        if page.locator('#player').evaluate('v=>v.readyState')>=2:break
                        page.wait_for_timeout(125)
                    else:raise AssertionError('Rendered program clip did not become readable')
                    click('play');page.wait_for_timeout(550);assert page.locator('#player').evaluate('v=>!v.paused')
                    click('play');assert page.locator('#player').evaluate('v=>v.paused')
                    nav('Export');page.locator('[data-act=export]').click()
                    expect(page.locator('a[download], a[href*="download=true"]')).to_have_count(1,timeout=75000)
                    with page.expect_download() as download_info:
                        page.locator('a[href*="download=true"]').click()
                    if out:download_info.value.save_as(out/'shorts-editor-browser-smoke.mp4')
                    if out:
                        for n,name in enumerate(['Edit','Timeline','Media','Effects','Titles','Audio','Export','Projects'],1):
                            nav(name)
                            if name!='Projects':click('fit-timeline')
                            if name=='Media':media('forest-morning.mp4').click()
                            if name in ('Edit','Timeline','Effects'):track('B-roll').locator('.clip').first.click(position={'x':25,'y':10})
                            if name=='Titles':track('Titles').locator('.clip').first.click(position={'x':15,'y':10})
                            if name=='Audio':track('Narration').locator('.clip').first.click(position={'x':15,'y':10})
                            if name=='Edit':page.locator('[data-act=monitor][data-mode=program]').click()
                            if name!='Media':page.locator('.ruler-lane').click(position={'x':round(5.53*int(page.locator('[data-field=zoom]').input_value())),'y':13})
                            # Ruler clicks deselect; reselect the workspace-relevant inspector without moving the playhead.
                            mapping={'Edit':'B-roll','Timeline':'B-roll','Effects':'B-roll','Titles':'Titles','Audio':'Narration'}
                            if name in mapping:track(mapping[name]).locator('.clip').first.click(position={'x':23,'y':10})
                            page.wait_for_timeout(180);page.screenshot(path=out/f'{n:02}-implemented-{name.lower()}.png')
                    # The browser uses real Chat polling and conversion, with a bounded fake generation job.
                    page.goto(base+'/')
                    page.locator('#scene-visual-mode').select_option('ltx_video')
                    page.locator('#box').fill('The morning light reaches the valley. The quiet forest wakes beneath the granite cliff.')
                    page.locator('#send').click()
                    expect(page).to_have_url(re.compile(r'/chat/[^?]+\?open=editor$'))
                    expect(page.locator('#pill')).to_have_text('generating')
                    expect(page).to_have_url(re.compile(r'/editor/src_[a-z0-9_]+$'),timeout=22000)
                    edit_url=page.url
                    expect(track('Main video').locator('.clip')).to_have_count(2)
                    expect(track('Titles').locator('.clip')).to_have_count(2)
                    expect(track('Narration').locator('.clip')).to_have_count(2)
                    expect(track('Narration').locator('.clip').first).to_contain_text('Scene 01 narration')
                    expect(track('Narration').locator('.clip').last).to_contain_text('Scene 02 narration')
                    expect(track('Music').locator('.clip')).to_have_count(1)
                    expect(page.locator('#source-chat')).to_have_text('Source Chat')
                    expect(page.locator('#frame-note')).to_contain_text('Sequence',timeout=22000)
                    for _ in range(40):
                        if page.locator('#player').evaluate('v=>v.readyState')>=2:break
                        page.wait_for_timeout(125)
                    else:raise AssertionError('Generated project preview did not become readable')
                    if out:
                        click('fit-timeline')
                        page.screenshot(path=out/'09-script-opens-editor.png')
                    auto_id=edit_url.rsplit('/',1)[-1]
                    doc_path=base+'/api/editor/projects/'+auto_id
                    before=page.request.get(doc_path).json()['document']['tracks'][4]['clips']
                    nav('Audio')
                    track('Narration').locator('.clip').first.click(position={'x':16,'y':10})
                    click('edit-narration')
                    form=page.locator('[data-form=narration]')
                    expect(form.locator('[name=text]')).to_have_value('The morning light reaches the valley.')
                    form.locator('[name=text]').fill('A brighter morning crosses the valley.')
                    if out:page.screenshot(path=out/'10-edit-scene-narration.png')
                    form.get_by_role('button',name='Regenerate this scene').click()
                    expect(page.locator('#toast')).to_contain_text('Scene narration regenerated',timeout=15000)
                    click('save');expect(page.locator('#status-left')).to_contain_text('Saved')
                    revised=page.request.get(doc_path).json()['document']['tracks'][4]['clips']
                    assert revised[0]['asset']!=before[0]['asset'] and revised[0]['length']==before[0]['length']
                    assert revised[0]['narration']=='A brighter morning crosses the valley.' and revised[1]==before[1]
                    click('fit-timeline')
                    page.locator('.ruler-lane').click(position={'x':32*int(page.locator('[data-field=zoom]').input_value())+1,'y':13})
                    click('new-narration')
                    form.locator('[name=text]').fill('One more line after the forest.')
                    form.get_by_role('button',name='Generate and add to timeline').click()
                    expect(track('Narration').locator('.clip')).to_have_count(3,timeout=15000)
                    click('save');expect(page.locator('#status-left')).to_contain_text('Saved')
                    again=page.request.get(doc_path).json()['document']['tracks'][4]['clips']
                    assert again[:2]==revised and again[2]['start']==960 and again[2]['narration']=='One more line after the forest.'
                    if out:
                        click('fit-timeline');page.screenshot(path=out/'11-regenerated-and-new-narration.png')
                    page.locator('#source-chat').click()
                    expect(page).to_have_url(re.compile(r'/chat/[^?]+$'))
                    expect(page.locator('#result video')).to_be_visible()
                    page.get_by_role('button',name='Open in editor').click()
                    expect(page).to_have_url(edit_url)
                    page.goto(base+'/')
                    page.locator('#box').fill('A failed fixture shows the valley. It should stay in Chat even after generation stops.')
                    page.locator('#send').click()
                    expect(page).to_have_url(re.compile(r'/chat/[^?]+\?open=editor$'))
                    expect(page.locator('#pill')).to_have_text('failed',timeout=18000)
                    expect(page.get_by_role('button',name='Open in editor')).to_have_count(0)
                    browser.close()
                    assert not errors,errors
                    print('PASS: Chromium login, project creation, real media upload and drag/drop, split, undo/redo, move, trim, transition, keyframes, SRT, title, audio, project reload, timeline playback, export, automatic Chat script handoff, per-scene narration regeneration and new clip, and failure fallback.')
            except BaseException:
                log.seek(0);print(log.read().decode(errors='replace')[-3500:]);raise
            finally:
                proc.terminate()
                try:proc.wait(timeout=8)
                except subprocess.TimeoutExpired:proc.kill();proc.wait()


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--out',type=Path);p.add_argument('--photos-dir',type=Path);p.add_argument('--chrome',default=os.environ.get('CHROME_BIN','/usr/bin/google-chrome-stable'))
    args=p.parse_args()
    if args.out:args.out.mkdir(parents=True,exist_ok=True)
    run(args.out,args.photos_dir,args.chrome)
