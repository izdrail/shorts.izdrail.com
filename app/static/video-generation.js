(() => {
  'use strict';
  const page = document.getElementById('ltx-page');
  if (!page) return;
  const $ = id => document.getElementById(`ltx-${id}`);
  const api = page.dataset.endpoint;
  const form = $('generate'), submit = form.querySelector('button[type="submit"]');
  const importForm = $('import'), importButton = importForm.querySelector('button[type="submit"]');
  let job = null, ready = false, submitting = false, running = false, timer = null, requestKey = null, payloadKey = null;
  const validId = value => /^[0-9a-f]{32}$/.test(value || '');
  const safeError = (value, fallback) => typeof value?.detail === 'string' ? value.detail : fallback;
  const base = () => `${api}/jobs/${job}`;
  const remember = id => {
    const here = new URL(location.href);
    if (id) here.searchParams.set('job', id); else here.searchParams.delete('job');
    history.replaceState(null, '', here);
  };
  const newKey = () => Array.from(crypto.getRandomValues(new Uint8Array(16)), b => b.toString(16).padStart(2, '0')).join('');
  const actionState = () => { submit.disabled = !ready || running || submitting; };
  async function request(path, body, signal) {
    const args = body === undefined ? {} : { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) };
    const res = await fetch(path, { ...args, credentials: 'same-origin', cache: 'no-store', signal });
    if (!res.ok) {
      let data; try { data = await res.json(); } catch { data = null; }
      const error = new Error(safeError(data, `The request failed (${res.status}).`));
      error.status = res.status;
      throw error;
    }
    return res.json();
  }
  function draw(state) {
    $('job').hidden = false;
    const stage = { queued: 'Waiting in the GPU queue', starting: 'Starting the local engine', conditioning: 'Encoding the prompt',
      denoising: 'Generating video frames', decoding: 'Decoding and packaging the MP4', cancelling: 'Cancelling',
      cancelled: 'Cancelled', failed: 'Generation failed', succeeded: 'Clip ready' };
    const message = stage[state.stage] || state.status || 'Unknown state';
    $('status').textContent = `${message}${state.error ? `: ${state.error}` : ''}${state.seed !== undefined ? ` · Seed ${state.seed}` : ''}`;
    if (typeof state.pct === 'number') $('progress').value = state.pct; else $('progress').removeAttribute('value');
    running = ['queued', 'running'].includes(state.status);
    $('progress').hidden = !running && state.status !== 'succeeded';
    $('cancel').hidden = !running || state.stage === 'cancelling';
    actionState();
    if (state.status === 'succeeded') {
      $('preview').src = `${base()}/result`;
      $('download').href = `${base()}/result?download=true`;
      $('output').hidden = false;
    } else if (running) schedule();
  }
  function schedule() { window.clearTimeout(timer); timer = window.setTimeout(poll, 2100); }
  async function poll() {
    if (!job) return;
    try { draw(await request(base())); }
    catch (e) {
      $('job').hidden = false; $('status').textContent = e.message;
      if (e.status === 404 || e.status === 401) { running = false; job = null; remember(null); actionState(); }
      else if (running) schedule();
    }
  }
  form.addEventListener('submit', async e => {
    e.preventDefault();
    if (running || submitting || !ready) return;
    const f = form.elements;
    const body = { prompt: f.prompt.value.trim(), profile: f.profile.value, audio: f.audio.checked, seed: f.seed.value === '' ? null : Number(f.seed.value) };
    const nextKey = JSON.stringify(body);
    if (!requestKey || nextKey !== payloadKey) { requestKey = newKey(); payloadKey = nextKey; }
    submitting = true; actionState();
    $('job').hidden = false; $('status').textContent = 'Submitting to the local engine';
    try {
      const s = await request(`${api}/jobs`, { ...body, request_id: requestKey });
      if (!validId(s.id)) throw new Error('The local engine returned an invalid job ID.');
      job = s.id; remember(job);
      requestKey = null; payloadKey = null;
      $('output').hidden = true; $('preview').removeAttribute('src');
      $('project').hidden = true; $('library').hidden = true; $('import-status').textContent = '';
      draw(s);
    } catch (err) { $('status').textContent = err.message; }
    finally { submitting = false; actionState(); }
  });
  $('cancel').addEventListener('click', async () => {
    try { draw(await request(`${base()}/cancel`, {})); }
    catch (e) { $('status').textContent = e.message; }
  });
  let sceneLoad;
  importForm.elements.project_id.addEventListener('change', async e => {
    sceneLoad?.abort();
    sceneLoad = new AbortController();
    const target = importForm.elements.scene_id;
    target.replaceChildren(new Option(e.target.value ? 'Choose a prepared scene' : 'Choose a project first', ''));
    target.required = !!e.target.value; target.disabled = !e.target.value;
    if (e.target.value) {
      try {
        const data = await request(`${api}/project-scenes/${encodeURIComponent(e.target.value)}`, undefined, sceneLoad.signal);
        for (const scene of data.scenes) target.add(new Option(scene.label, scene.id));
        if (!data.scenes.length) $('import-status').textContent = 'This project has no prepared media scenes.';
        else $('import-status').textContent = '';
      } catch (err) { if (err.name !== 'AbortError') $('import-status').textContent = err.message; }
    } else $('import-status').textContent = '';
  });
  importForm.addEventListener('submit', async e => {
    e.preventDefault(); importButton.disabled = true;
    const f = importForm.elements;
    try {
      const asset = await request(`${base()}/import`, { title: f.title.value, project_id: f.project_id.value || null, scene_id: f.scene_id.value || null });
      $('library').hidden = false; $('project').hidden = !asset.project_id;
      if (asset.project_id) $('project').href = `/projects/${encodeURIComponent(asset.project_id)}#${encodeURIComponent(asset.scene_id)}`;
      $('import-status').textContent = asset.project_id ? 'Saved to the media library and attached to your scene. Render the project to update its export.' : 'Saved to the media library.';
    } catch (err) { $('import-status').textContent = err.message; }
    finally { importButton.disabled = false; }
  });
  request(`${api}/health`).then(() => { ready = true; $('health').textContent = 'Local Intel video engine ready.'; actionState(); })
    .catch(e => { $('health').textContent = e.message; });
  const selected = new URL(location.href).searchParams.get('job');
  if (validId(selected)) { job = selected; running = true; actionState(); poll(); }
})();
