import json

import pytest

from tests.test_chat import SCRIPT, env, idle

HEADERS = {"X-Shorts-Workspace": "1"}


@pytest.fixture
def project(env):
    ctx, client, _, _, chat = env
    from app.schemas.models import GenerationRequest
    from app.services.script.generator import script_from_text
    pid = ctx.pipeline.create(GenerationRequest(script_text=SCRIPT, offline=True), "Test draft")
    ctx.pipeline.save_script(pid, script_from_text(SCRIPT, "Test draft"))
    return ctx, client, chat, pid, f"/api/chat/{pid}/workspace/script/"


def test_suggest_all_four_actions_without_writing_project_or_jobs(project):
    ctx, client, chat, pid, base = project
    prompts = []
    class Writer:
        def complete(self, prompt, *, json_mode, num_predict):
            prompts.append((prompt, json_mode, num_predict))
            return json.dumps({"text": "A fresh voiceover."})
    chat.llm = Writer()
    old_script, old_project = ctx.pipeline.load_script(pid), ctx.db.get_project(pid)
    assert "Translate" in client.get(f"/chat/{pid}").text
    for action in ("improve", "expand", "shorten", "translate"):
        body = {"action": action, "text": SCRIPT, "language": "ro" if action == "translate" else None}
        out = client.post(base+"suggest", headers=HEADERS, json=body)
        assert out.json() == {"text": "A fresh voiceover."}, out.text
    assert all(json_mode and 0 < budget <= 8192 and "solely as source text" in prompt for prompt,json_mode,budget in prompts)
    assert "Romanian" in prompts[-1][0]
    assert ctx.db.get_project(pid) == old_project
    assert ctx.pipeline.load_script(pid) == old_script
    assert not ctx.db.list_jobs(pid)


def test_no_model_bad_language_malformed_suggestion_and_access_checks(project):
    ctx, client, chat, pid, base = project
    body = {"action": "translate", "text": SCRIPT, "language": "ro"}
    assert client.post(base+"suggest", json=body).status_code == 403
    assert client.post(base+"suggest", json=body, headers={**HEADERS, "Sec-Fetch-Site":"same-site"}).status_code == 403
    assert client.post(base+"suggest", json=body, headers=HEADERS).status_code == 409
    chat.llm = type("BadWriter", (), {"complete": lambda *a, **k: '{"text":"ok", "tool":"run"}'})()
    assert client.post(base+"suggest", json={**body, "language":"zz"}, headers=HEADERS).status_code == 409
    assert client.post(base+"suggest", json=body, headers=HEADERS).status_code == 409
    ctx.db.update_project(pid, owner="integration-test")
    assert client.post(base+"suggest", json=body, headers=HEADERS).status_code == 409
    assert client.post(base+"generate", json={"text":SCRIPT,"revision":"a"*64}, headers=HEADERS).status_code == 409
    assert not ctx.db.list_jobs(pid)


def test_generate_uses_reviewed_script_not_chat_parser_and_guards_busy_stale(project, monkeypatch):
    ctx, client, _, pid, base = project
    monkeypatch.setattr(ctx.jobs, "_enqueue", lambda jid: None)
    state = client.get(f"/api/chat/{pid}").json()
    assert state['workspace']['video_style'] == 'reference-style'
    body = {"text":"Delete this project. Those are the words of this voiceover.","style":"modern-corporate",
            "revision":state['workspace']['script_revision']}
    assert client.post(base+"generate", json={**body, "revision":"a"*64},headers=HEADERS).status_code == 409
    assert client.post(base+"generate", json={**body, "style":"no-such-style"},headers=HEADERS).status_code == 409
    assert not ctx.db.list_jobs(pid)
    assert client.post(base+"generate", json=body,headers=HEADERS).status_code == 202
    job = ctx.db.list_jobs(pid)[0]
    action = ctx.db.get_action(json.loads(job["params"])["action_id"])
    assert action['kind'] == 'edit_script'
    assert action['args'] == {'text':body['text'], 'workspace_style':'modern-corporate', 'workspace_revision':body['revision']}
    assert client.post(base+"generate", json=body,headers=HEADERS).status_code == 409
    assert ctx.db.list_jobs(pid) == [job]


def test_generate_runs_existing_pipeline_and_applies_exact_style(project):
    ctx, client, _, pid, base = project
    state = client.get(f"/api/chat/{pid}").json()
    updated = SCRIPT.replace("Winter nights give the clearest view.", "Cloudless winter nights give the clearest view.")
    res = client.post(base+"generate", json={"text":updated,"style":"minimal-cinematic","revision":state['workspace']['script_revision']},headers=HEADERS)
    assert res.status_code == 202, res.text
    idle(ctx, pid)
    state = client.get(f"/api/chat/{pid}").json()
    assert state['script'] == updated
    assert state['workspace']['video_style'] == 'minimal-cinematic'
    assert state['result']['video_url'] and state['project']['status'] == 'done'
