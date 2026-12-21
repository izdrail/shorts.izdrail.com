import json

import pytest

from tests.test_chat import SCRIPT, env, idle, say  # shared fixture uses only local test doubles at engine boundaries


EDITOR_HEADERS = {"X-Shorts-Editor": "1"}


def test_studio_home_shows_real_controls_and_keeps_classic(env):
    _ctx, c, *_ = env
    page = c.get("/")
    assert page.status_code == 200
    for text in ("Create Stunning", "Create Your Short", "Storyboard to Video", "Use Template", "From URL", "Upload Media", "AI Script to Video", "9:16 vertical",
                 '/library#image-studio', '/library#media-upload', '/static/studio-sample-poster.svg', 'voice', 'Auto'):
        assert text in page.text
    for omitted in ("Export in 4K", "Upgrade", "Video Credits", "Analytics"):
        assert omitted not in page.text
    assert c.get("/static/studio-sample-poster.svg").status_code == 200
    assert c.get("/style-previews/ai-futuristic.mp4").status_code == 200
    assert c.get("/classic").status_code == 200
    assert '/static/create-studio.js' in page.text and '/static/chat.js' not in page.text
    assert '/static/create-studio.js' in c.get('/chat').text
    assert all(f'href="{path}"' in page.text for path in (
        '/classic', '/queue', '/voices', '/music', '/settings', '/appearance', '/editor', '/styles', '/library'))
    assert 'Try an example' in page.text and 'Instruction template' in page.text
    assert 'action="/settings/prompts"' in c.get('/settings').text
    assert 'action="/voices"' in c.get('/voices').text
    assert 'action="/music/upload"' in c.get('/music').text
    assert 'id="image-studio"' in c.get('/library').text


def test_dashboard_project_rows_show_real_thumbnail_and_saved_duration(env):
    ctx, c, *_ = env
    for pid, plan in [('saved', {'duration': 20.75}), ('unplanned', None), ('corrupt', '{'),
                      ('nonnumeric', {'duration': '31'}), ('invalid', {'duration': 0})]:
        folder = ctx.settings.projects_dir / pid
        folder.mkdir()
        ctx.db.create_project(pid, {'duration_s': 45}, str(folder), pid)
        ctx.db.update_project(pid, plan=plan)
        if pid == 'saved':
            (folder / 'thumbnail.jpg').write_bytes(b'test thumbnail')
    projects = {row['id']: row for row in c.get('/api/chat/projects').json()['projects']}
    assert projects['saved']['duration_s'] == 20.75
    assert projects['saved']['thumb'] is True
    for pid in ('unplanned', 'corrupt', 'nonnumeric', 'invalid'):
        assert projects[pid]['duration_s'] is None
        assert projects[pid]['thumb'] is False


def test_typed_generation_options_keep_pasted_narration_untouched(env, monkeypatch):
    ctx, c, _, _, _chat = env
    monkeypatch.setattr(ctx.jobs, '_enqueue', lambda _jid: None)
    body = {"text": SCRIPT, "mode": "script", "auto_hook": False, "options": {
        "video_style": "cinematic-documentary", "image_style": "cartoon", "captions": True,
        "voice": "piper:en_GB-alba-medium", "tone": "funny", "duration_s": 90}}
    res = c.post('/api/chat', json=body)
    assert res.status_code == 200, res.text
    assert res.json()['open_editor'] is True  # same handoff as an existing raw script request
    req = ctx.pipeline.request(res.json()['project_id'])
    assert req.script_text == SCRIPT and not req.auto_hook
    assert req.duration_s != 90 and req.script_tone == ''
    assert req.captions and req.image_style == 'cartoon' and req.style_profile == 'cinematic-documentary'
    assert (req.tts_engine, req.voice, req.language) == ('piper', 'en_GB-alba-medium', 'en')


@pytest.mark.parametrize('options', [{'source':'not-a-mode'}, {'video_style':'removed'}, {'voice':'piper:unknown'},
                                     {'image_style':'unlisted'}, {'source':'url'}])
def test_invalid_creation_choices_do_not_start_a_project(env, options):
    ctx, c, *_ = env
    res = c.post('/api/chat', json={'text':SCRIPT,'mode':'script','options':options})
    assert res.status_code == 422, res.text
    assert not ctx.db.list_projects()


@pytest.mark.parametrize('source', ['article', 'url'])
def test_source_cards_use_existing_article_pipeline_and_creation_options(env, monkeypatch, source):
    ctx, c, _, _, chat = env
    monkeypatch.setattr(ctx.jobs, '_enqueue', lambda _jid: None)
    chat.llm = object()  # inspect the queued request without invoking a model or fetching a page
    res = c.post('/api/chat', json={'text':'https://example.com/article', 'options':{
        'source':source, 'duration_s':45, 'tone':'informative','captions':True,'video_style':'auto'}})
    assert res.status_code == 200, res.text
    req = ctx.pipeline.request(res.json()['project_id'])
    assert (req.source_url, req.duration_s, req.script_tone, req.captions) == (
        'https://example.com/article', 45, 'informative', True)
    assert req.style_profile and req.theme_preset  # Studio Auto made a recommendation; not the legacy default
    assert not res.json()['open_editor']


def test_storyboard_stops_before_render_then_can_open_or_render(env):
    ctx, c, _, _, _chat = env
    res = c.post('/api/chat', json={'text':SCRIPT,'mode':'script','auto_hook':False,
        'options':{'finish':'storyboard','video_style':'ai-futuristic','captions':True}})
    assert res.status_code == 200, res.text
    pid = res.json()['project_id']
    assert not res.json()['open_editor']
    project_page = c.get(f'/chat/{pid}').text
    assert '/static/studio-workspace.js' in project_page or '/static/project-chat.js' in project_page
    assert '/static/create-studio.js' not in project_page
    idle(ctx, pid)
    state = c.get(f'/api/chat/{pid}').json()
    assert state['project']['status'] == 'ready' and state['storyboard_ready'] and not state['result']
    assert any(s['image_url'] for s in state['scenes'])
    assert any({'label': 'Render the video', 'fill': 'render the video'} in m['data'].get('links', []) for m in state['messages'])
    assert not (ctx.pipeline.pdir(pid) / 'final.mp4').exists()
    job = ctx.db.list_jobs(pid, 1)[0]
    assert ctx.db.get_action(json.loads(job['params'])['action_id'])['args'] == {'storyboard_only':True}

    url = f'/api/editor/from-script/{pid}'
    first = c.post(url, headers=EDITOR_HEADERS)
    assert first.status_code == 200 and first.json()['created'], first.text
    second = c.post(url, headers=EDITOR_HEADERS)
    assert second.status_code == 200 and second.json()['id'] == first.json()['id'] and not second.json()['created']
    assert not (ctx.pipeline.pdir(pid) / 'final.mp4').exists()

    rendered = say(env, pid, 'render the video')
    assert not rendered['storyboard_ready'] and rendered['editor_ready'], rendered
    assert rendered['result']['video_url'] and rendered['result']['captions']
    assert (ctx.pipeline.pdir(pid) / 'final.mp4').is_file()
