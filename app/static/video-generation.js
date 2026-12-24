(() => {
  'use strict';
  const $ = id => document.getElementById(`ltx-${id}`);
  const page = $('page');
  if (!page) return;
  const api = page.dataset.endpoint;
  const form = $('generate'), f = form.elements, prompt = f.prompt, submit = $('submit');
  const importForm = $('import'), importButton = importForm.querySelector('button[type="submit"]');
  const loopForm = $('loop-form'), l = loopForm.elements;
  const tabs = [...page.querySelectorAll('.av-tab')];
  const video = $('preview');
  const oldProfiles = [
    { id: 'vertical-preview', width: 288, height: 512, fps: 24, steps: 8, frames: 49 },
    { id: 'vertical-10s', width: 288, height: 512, fps: 24, steps: 8, frames: 240 },
  ];
  const ratios = { vertical: '9:16', wide: '16:9', square: '1:1' };
  const stages = { queued: 'Waiting in the GPU queue', starting: 'Starting the local engine', conditioning: 'Encoding the prompt',
    denoising: 'Generating frames', decoding: 'Packaging the MP4', packaging: 'Finishing loop export', cancelling: 'Cancelling',
    cancelled: 'Cancelled', failed: 'Generation failed', succeeded: 'Completed' };
  let ready = false, submitting = false, mode = 'text', capabilities = { modes: [], profiles: oldProfiles },
    selected = null, selectedState = null, playable = null, loopEnabled = false, loopBusy = false, activeLoop = null,
    pendingPreview = null, allQueue = false, polling = false, queue = [], timer, retries = new Map(), requestMemo = null,
    loopMemo = null, lastQueue = '', temporaryNotice = '', loadError = '';
  const active = state => ['queued', 'running'].includes(state?.status);
  const validId = value => /^[0-9a-f]{32}$/.test(value || '');
  const base = id => `${api}/jobs/${id}`;
  const newKey = () => Array.from(crypto.getRandomValues(new Uint8Array(16)), b => b.toString(16).padStart(2, '0')).join('');
  const formatSeconds = v => v < 60 ? `${Math.round(v)}s` : `${Math.floor(v / 60)}m ${Math.round(v % 60)}s`;
  const text = (tag, value, cls) => { const el = document.createElement(tag); el.textContent = value; if (cls) el.className = cls; return el; };
  const control = (label, event, name = label) => {
    const button = text('button', label); button.type = 'button'; button.setAttribute('aria-label', name);
    button.addEventListener('click', event); return button;
  };
  const remember = id => {
    const here = new URL(location.href);
    if (id) here.searchParams.set('job', id); else here.searchParams.delete('job');
    history.replaceState(null, '', here);
  };
  async function request(path, body, signal) {
    const params = body === undefined ? {} : body instanceof FormData ? { method: 'POST', body } :
      { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) };
    const response = await fetch(path, { ...params, credentials: 'same-origin', cache: 'no-store', signal });
    if (response.ok) return response.json();
    let result; try { result = await response.json(); } catch { result = null; }
    const issues = result?.detail;
    const detail = typeof issues === 'string' ? issues : Array.isArray(issues) ? issues.map(item => item.msg).join('; ') : '';
    const error = new Error(detail || `The request failed (${response.status}).`);
    error.status = response.status;
    throw error;
  }
  function promptCount() { $('count').textContent = `${prompt.value.length}/2000`; }
  function profileNote() {
    const profile = `${f.aspect.value}-${f.profile.value.endsWith('10s') ? '10s' : 'preview'}`;
    const data = capabilities.profiles.find(p => p.id === profile);
    $('profile-note').textContent = data ? `${ratios[f.aspect.value]} · ${data.width}×${data.height} · ${data.fps} fps · ${data.steps} steps` : 'This aspect / duration combination is not available on the worker.';
    submit.disabled = !ready || submitting || !data || (mode === 'image' && !capabilities.modes.includes('image-to-video'));
  }
  function switchTab(scroll = false) {
    const next = location.hash.slice(1);
    mode = ['image', 'loop', 'templates', 'creations'].includes(next) ? next : 'text';
    tabs.forEach(tab => { if (tab.hash === `#${mode}`) tab.setAttribute('aria-current', 'page'); else tab.removeAttribute('aria-current'); });
    $('composer').hidden = ['templates', 'creations'].includes(mode);
    $('loop').hidden = ['templates', 'creations'].includes(mode);
    $('templates').hidden = mode !== 'templates'; $('creations').hidden = mode !== 'creations';
    const image = mode === 'image';
    $('mode-title').textContent = image ? 'Image to Video' : 'Text to Video';
    $('mode-intro').textContent = image ? 'Animate a still image from your device with the local engine.' : 'Turn your ideas into short videos with the local engine.';
    $('image-field').hidden = !image; f.reference.disabled = !image || !capabilities.modes.includes('image-to-video');
    f.reference.required = image && !f.reference.disabled;
    $('image-note').hidden = !image || capabilities.modes.includes('image-to-video');
    profileNote();
    if (scroll && mode === 'loop') $('loop-title').scrollIntoView({ block: 'nearest' });
  }
  window.addEventListener('hashchange', () => switchTab(true));
  [f.profile, f.aspect].forEach(el => el.addEventListener('change', profileNote));
  prompt.addEventListener('input', promptCount);
  $('improve').addEventListener('click', async () => {
    if (!prompt.value.trim()) { prompt.reportValidity(); prompt.focus(); return; }
    const before = prompt.value;
    $('improve').disabled = true;
    try {
      const improved = await request(`${api}/improve`, { prompt: before, style: f.style.value, image: mode === 'image' });
      if (prompt.value === before) { prompt.value = improved.prompt; promptCount(); }
      note(improved.prompt === before.trim() ? 'No further shot guidance fits in this prompt.' : improved.method === 'local-ai' ? 'Local AI rewrote the shot. Review it before generating.' : 'Shot guidance added. You can edit it before generating.');
      prompt.focus();
    } catch (error) { note(error.message, true); }
    finally { $('improve').disabled = false; }
  });
  function note(message, warning = false) {
    temporaryNotice = message;
    $('job').hidden = false; $('status').textContent = message; $('status').classList.toggle('av-required', warning);
    if (!selectedState) { $('progress').hidden = true; $('cancel').hidden = true; }
  }
  function releasePreview() {
    if (!playable) return;
    video.pause(); video.removeAttribute('src'); $('captions').removeAttribute('src'); video.load(); playable = null;
    video.hidden = true; $('empty').hidden = false; $('output').hidden = true; $('fullscreen').disabled = true; $('preview-size').hidden = true;
  }
  function showPreview(state) {
    if (!validId(state?.id) || state.id === playable) return;
    releasePreview();
    playable = state.id;
    $('captions').removeAttribute('src');
    if (state.captions) $('captions').src = `${base(state.id)}/subtitles`;
    video.src = `${base(state.id)}/result`;
    $('download').href = `${base(state.id)}/result?download=true`;
    $('project').hidden = true; $('workspace').hidden = true; $('library').hidden = true; $('import-status').textContent = '';
    video.hidden = false; $('empty').hidden = true; $('output').hidden = false; $('fullscreen').disabled = !document.fullscreenEnabled;
  }
  video.addEventListener('loadedmetadata', () => {
    $('preview-size').textContent = `${video.videoWidth}×${video.videoHeight}`;
    $('preview-size').hidden = !video.videoWidth;
  });
  video.addEventListener('error', () => { if (playable) note('Could not play this result. The clip may no longer be available.', true); });
  $('fullscreen').addEventListener('click', async () => {
    try { if (document.fullscreenElement) await document.exitFullscreen(); else await $('screen').requestFullscreen(); }
    catch (_) { note('Fullscreen is unavailable in this browser.', true); }
  });
  function drawSelected(state) {
    if (!state || state.id !== selected) return;
    selectedState = state;
    $('job').hidden = false;
    if (!temporaryNotice) {
      $('status').textContent = `${stages[state.stage] || state.status}${state.error ? `: ${state.error}` : ''}${state.seed !== undefined ? ` · Seed ${state.seed}` : ''}`;
      $('status').classList.toggle('av-required', state.status === 'failed');
    }
    const bar = $('progress');
    if (Number.isFinite(state.pct)) bar.value = state.pct; else bar.removeAttribute('value');
    bar.hidden = !active(state);
    $('cancel').hidden = !active(state) || ['cancelling', 'packaging'].includes(state.stage);
    if (state.status === 'succeeded') showPreview(state);
  }
  async function select(id, state) {
    if (!validId(id)) return;
    selected = id; selectedState = null; temporaryNotice = ''; remember(id);
    if (state) drawSelected(state);
    else {
      try { drawSelected(await request(base(id))); }
      catch (error) { if (selected === id) note(error.message, true); }
    }
  }
  async function cancel(id) {
    try {
      const state = await request(`${base(id)}/cancel`, {});
      temporaryNotice = '';
      if (selected === id) drawSelected(state);
      await refresh();
    } catch (error) { note(error.message, true); }
  }
  $('cancel').addEventListener('click', () => { if (selected) cancel(selected); });
  async function retry(id) {
    try {
      const key = retries.get(id) || newKey(); retries.set(id, key);
      const state = await request(`${base(id)}/retry`, { request_id: key });
      retries.delete(id); await select(state.id, state); await refresh();
    } catch (error) { note(error.message, true); }
  }
  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (submit.disabled || !prompt.value.trim()) { prompt.focus(); return; }
    const profile = `${f.aspect.value}-${f.profile.value.endsWith('10s') ? '10s' : 'preview'}`;
    const body = { prompt: prompt.value.trim(), profile, style: f.style.value, audio: f.audio.checked, seed: f.seed.value === '' ? null : Number(f.seed.value) };
    const image = mode === 'image' ? f.reference.files[0] : null;
    if (mode === 'image' && (!image || image.size > 8 * 1024 * 1024)) { note('Choose a JPG, PNG or WebP image up to 8 MB.', true); return; }
    const fingerprint = JSON.stringify(body);
    if (!requestMemo || requestMemo.fingerprint !== fingerprint || requestMemo.image !== image) requestMemo = { fingerprint, image, id: newKey() };
    body.request_id = requestMemo.id;
    submitting = true; profileNote(); note('Submitting to the local engine…');
    try {
      let state;
      if (image) {
        const parts = new FormData(); parts.append('settings', JSON.stringify(body)); parts.append('image', image, 'reference-image');
        state = await request(`${api}/jobs/image`, parts);
      } else state = await request(`${api}/jobs`, body);
      if (!validId(state.id)) throw new Error('The local engine returned an invalid job ID.');
      requestMemo = null;
      await select(state.id, state); await refresh();
    } catch (error) { note(error.message, true); }
    finally { submitting = false; profileNote(); }
  });
  function jobLine(state) {
    const name = state.title || `${state.mode === 'image-to-video' ? 'Image' : 'Text'} clip · ${state.id.slice(0, 8)}`;
    const row = text('article', '', 'av-job'); row.dataset.status = state.status;
    const mark = text('span', state.loop ? '∞' : '▸', 'av-job-mark');
    if (state.has_poster && state.status === 'succeeded') {
      const image = document.createElement('img'); image.alt = ''; image.loading = 'lazy';
      image.src = `${base(state.id)}/poster`;
      mark.append(image); image.addEventListener('load', () => mark.replaceChildren(image)); image.addEventListener('error', () => image.remove());
    }
    row.append(mark);
    const info = text('div', '', 'av-job-info');
    const label = stages[state.stage] || state.status;
    const elapsed = state.started && state.finished && state.finished >= state.started ? ` · ${formatSeconds(state.finished - state.started)}` : '';
    info.append(text('b', name), text('small', `${label}${active(state) && Number.isFinite(state.pct) ? ` · ${state.pct}%` : ''}${state.eta_seconds ? ` · ETA ≈ ${formatSeconds(state.eta_seconds)}` : ''}${elapsed}`));
    if (active(state)) { const bar = document.createElement('progress'); bar.max = 100; if (Number.isFinite(state.pct)) bar.value = state.pct; bar.setAttribute('aria-label', `Progress for ${name}`); info.append(bar); }
    const actions = text('div', '', 'av-job-actions');
    if (state.status === 'succeeded') {
      actions.append(control('Play', () => select(state.id, state), `Play ${name}`));
      const link = text('a', '↓', 'av-button'); link.href = `${base(state.id)}/result?download=true`; link.download = 'shorts-ltx.mp4'; link.setAttribute('aria-label', `Download ${name}`); actions.append(link);
    } else if (active(state) && !['cancelling', 'packaging'].includes(state.stage)) actions.append(control('Cancel', () => cancel(state.id), `Cancel ${name}`));
    else if (['failed', 'cancelled'].includes(state.status) && !state.loop) actions.append(control('Retry', () => retry(state.id), `Retry ${name}`));
    if (state.status === 'failed') actions.append(control('Details', () => select(state.id, state), `Details for ${name}`));
    row.append(info, actions); return row;
  }
  function paintQueue(data) {
    const current = (data?.jobs || []).filter(row => validId(row.id));
    queue = current;
    const creation = current.filter(row => row.status === 'succeeded');
    const displayed = allQueue ? current : current.slice(0, 3);
    const signature = JSON.stringify([displayed, creation, data?.counts, loadError]);
    if (signature === lastQueue) return;
    lastQueue = signature;
    const count = data?.counts || {};
    const finishing = current.filter(row => row.stage === 'packaging').length;
    $('queue-count').textContent = loadError ? 'Unavailable' : count.running || count.queued || finishing ? `${count.running || 0} running · ${count.queued || 0} queued${finishing ? ` · ${finishing} finishing` : ''}` : 'Idle';
    const focused = document.activeElement?.getAttribute('aria-label');
    $('jobs').replaceChildren(...(displayed.length ? displayed.map(jobLine) : [text('p', loadError || 'No video jobs yet.', 'av-state')]));
    $('creation-list').replaceChildren(...(creation.length ? creation.map(jobLine) : [text('p', loadError || 'No completed clips yet.', 'av-state')]));
    if (focused) [...page.querySelectorAll('.av-job [aria-label]')].find(el => el.getAttribute('aria-label') === focused && el.offsetParent)?.focus();
  }
  $('queue-more').addEventListener('click', () => {
    allQueue = !allQueue; $('queue-more').setAttribute('aria-expanded', String(allQueue)); $('queue-more').textContent = allQueue ? 'Show Recent' : 'View All →'; refresh();
  });
  function loopControls(state) {
    const isActive = ['active', 'stopping'].includes(state?.status);
    activeLoop = state;
    $('loop-enable').disabled = !loopEnabled || !ready || loopBusy || isActive;
    $('loop-fields').disabled = !loopEnabled || !ready || !$('loop-enable').checked || loopBusy || isActive;
    $('loop-stop').hidden = !isActive;
    $('loop-stop').disabled = loopBusy || state?.status === 'stopping';
    $('loop-pill').textContent = isActive ? (state.status === 'stopping' ? 'Ralph Loop Stopping' : state.preview ? 'Ralph Preview Active' : 'Ralph Loop Active') : 'Ralph Loop';
    $('rail-state').textContent = isActive ? (state.preview ? 'Preview active' : 'Loop active') : 'Manage loops';
    $('rail-state').closest('a').dataset.active = String(isActive);
    const status = !state ? (loopEnabled ? 'Choose Enable Loop to configure a run.' : 'Ralph Loop is not enabled on this Studio instance.') :
      `${state.preview ? 'Preview' : 'Loop'} ${state.status} · ${state.made}${state.limit ? `/${state.limit}` : ''} clips${state.note ? ` · ${state.note}` : ''}`;
    if (!loopBusy) { $('loop-status').textContent = status; $('loop-status').classList.toggle('av-required', state?.status === 'failed'); }
  }
  $('loop-enable').addEventListener('change', () => loopControls(activeLoop));
  l.volume.addEventListener('input', () => { $('volume').value = `${l.volume.value}%`; });
  l.music.addEventListener('change', () => { l.track.hidden = !l.music.checked; l.track.disabled = !l.music.checked; l.track.required = l.music.checked; });
  async function dispatchLoop(preview) {
    if ($('loop-fields').disabled || !loopForm.reportValidity()) return;
    const body = { theme: l.theme.value, variation: l.variation.value, style: f.style.value, max_clips: Number(l.max_clips.value), interval: Number(l.interval.value),
      profile: `${f.aspect.value}-10s`, prompt: l.theme.value === 'custom' ? prompt.value.trim() : '', voice: l.voice.value, volume: Number(l.volume.value),
      resolution: l.resolution.value, quality: l.quality.value, subtitles: l.subtitles.checked, track: l.music.checked ? l.track.value : '', narration: l.narration.value };
    if (body.max_clips === 0 && !preview && !confirm('Start a loop that can keep the local GPU busy for up to 24 hours, until you stop it?')) return;
    const fingerprint = JSON.stringify([body, preview]);
    if (!loopMemo || loopMemo.fingerprint !== fingerprint) loopMemo = { fingerprint, id: newKey() };
    loopBusy = true; loopControls(activeLoop);
    $('loop-status').textContent = preview ? 'Starting a single preview clip…' : 'Starting the loop…';
    let error;
    try {
      const state = await request(`${api}/loops?preview=${preview}`, { ...body, request_id: loopMemo.id });
      loopMemo = null; activeLoop = state;
      if (preview) pendingPreview = state.id;
    } catch (exception) { error = exception; }
    finally { loopBusy = false; loopControls(activeLoop); }
    if (error) { $('loop-status').textContent = error.message; $('loop-status').classList.add('av-required'); }
    else refresh();
  }
  loopForm.addEventListener('submit', event => { event.preventDefault(); dispatchLoop(false); });
  $('loop-preview').addEventListener('click', () => dispatchLoop(true));
  $('loop-stop').addEventListener('click', async () => {
    if (!activeLoop) return;
    loopBusy = true; loopControls(activeLoop);
    let error;
    try { activeLoop = await request(`${api}/loops/${activeLoop.id}/stop`, {}); }
    catch (exception) { error = exception; }
    finally { loopBusy = false; loopControls(activeLoop); }
    if (error) note(error.message, true); else refresh();
  });
  let tick = 0, latestData = { jobs: [] };
  async function getEngine() {
    const [health, caps] = await Promise.allSettled([request(`${api}/health`), request(`${api}/capabilities`)]);
    ready = health.status === 'fulfilled' && health.value.ready !== false;
    $('health').dataset.ready = String(ready);
    $('health').textContent = ready ? 'Local Engine Ready · Intel XPU' : 'Local Engine Not Ready';
    $('health').title = health.status === 'rejected' ? health.reason.message : '';
    if (caps.status === 'fulfilled') {
      capabilities = { modes: caps.value.modes || [], profiles: caps.value.profiles || oldProfiles };
      const current = f.aspect.value;
      const allowed = Object.keys(ratios).filter(name => capabilities.profiles.some(p => p.id.startsWith(`${name}-`)));
      if (allowed.join(',') !== [...f.aspect.options].map(p => p.value).join(',')) {
        f.aspect.replaceChildren(...allowed.map(name => new Option(ratios[name], name)));
        if (allowed.includes(current)) f.aspect.value = current;
      }
    }
    switchTab();
    loopControls(activeLoop);
  }
  function showTelemetry(data) {
    const gigabytes = n => `${(n / 1024 ** 3).toFixed(1)} GiB`;
    $('power').textContent = [data?.watts != null ? `${data.watts} W` : 'Power unavailable', data?.temperature_c != null ? `${data.temperature_c} °C` : 'Temperature unavailable'].join(' · ');
    $('memory').textContent = data?.memory_total_bytes != null ? `${data.memory_used_bytes != null ? `${gigabytes(data.memory_used_bytes)} / ` : ''}${gigabytes(data.memory_total_bytes)} GPU memory` : 'GPU memory unavailable';
    $('throughput').textContent = data?.recent_render_fps != null ? `${data.recent_render_fps} fps · last render` : 'No render timing yet';
  }
  async function refresh() {
    if (polling || document.hidden) return;
    polling = true;
    try {
      const extra = tick++ % 5 === 0;
      if (extra) void getEngine().catch(() => {});
      const [jobs, loop, telemetry] = await Promise.allSettled([request(`${api}/jobs?limit=50`), request(`${api}/loops/current`), extra ? request(`${api}/telemetry`) : null]);
      if (jobs.status === 'fulfilled') { loadError = ''; latestData = jobs.value; }
      else { loadError = 'Queue listing is unavailable on the current worker.'; latestData = { jobs: [] }; }
      paintQueue(latestData);
      const row = queue.find(state => state.id === selected);
      if (row) drawSelected(row);
      else if (selected && active(selectedState)) {
        const id = selected;
        try { drawSelected(await request(base(id))); }
        catch (error) { if (selected === id) { note(error.message, true); if (error.status === 404 || error.status === 401) selectedState = null; } }
      }
      if (loop.status === 'fulfilled' && !loopBusy) {
        loopEnabled = loop.value.enabled;
        const oldStatus = activeLoop?.status;
        if (oldStatus !== loop.value.loop?.status || !['active', 'stopping'].includes(loop.value.loop?.status)) loopControls(loop.value.loop);
        else if (activeLoop?.made !== loop.value.loop?.made) loopControls(loop.value.loop);
      }
      const preview = pendingPreview && queue.find(state => state.loop_id === pendingPreview && state.status === 'succeeded');
      if (preview) { pendingPreview = null; await select(preview.id, preview); }
      if (extra) showTelemetry(telemetry.status === 'fulfilled' ? telemetry.value : null);
    } finally {
      polling = false;
      clearTimeout(timer);
      if (!document.hidden) timer = window.setTimeout(refresh, 3200);
    }
  }
  document.addEventListener('visibilitychange', () => { clearTimeout(timer); if (!document.hidden) refresh(); });
  request(`${api}/workbench`).then(data => {
    loopEnabled = data.loops_enabled; loopControls(data.loop);
    for (const template of data.templates) {
      const card = control(template.title, () => {
        if (prompt.value.trim() && prompt.value !== template.prompt && !confirm('Replace your current draft with this template?')) return;
        prompt.value = template.prompt; f.style.value = template.style; promptCount(); location.hash = 'text'; switchTab(); prompt.focus();
      }, `Use ${template.title} template`);
      card.append(text('small', template.prompt)); $('template-list').append(card);
    }
    if (data.prompt_ai_enabled) l.variation.add(new Option('Auto (local AI)', 'ai'), 1);
    for (const voice of data.voices) l.voice.add(new Option(voice, voice));
    for (const track of data.tracks) l.track.add(new Option(track.title, track.id));
    if (!data.tracks.length) { l.music.disabled = true; l.music.parentElement.title = 'Save a track in Music to add a background bed.'; }
  }).catch(error => { $('loop-status').textContent = error.message; });
  let sceneLoad;
  importForm.elements.project_id.addEventListener('change', async event => {
    sceneLoad?.abort(); sceneLoad = new AbortController();
    const target = importForm.elements.scene_id;
    target.replaceChildren(new Option(event.target.value ? 'Choose a prepared scene' : 'Choose a project first', ''));
    target.required = !!event.target.value; target.disabled = !event.target.value;
    if (!event.target.value) { $('import-status').textContent = ''; return; }
    try {
      const data = await request(`${api}/project-scenes/${encodeURIComponent(event.target.value)}`, undefined, sceneLoad.signal);
      for (const scene of data.scenes) target.add(new Option(scene.label, scene.id));
      $('import-status').textContent = data.scenes.length ? '' : 'This project has no prepared media scenes.';
    } catch (error) { if (error.name !== 'AbortError') $('import-status').textContent = error.message; }
  });
  importForm.addEventListener('submit', async event => {
    event.preventDefault();
    if (!playable) return;
    const chosen = playable, field = importForm.elements;
    if (field.project_id.value && !confirm('Attach this video to the chosen scene? It will replace that scene’s current visual.')) return;
    importButton.disabled = true;
    try {
      const asset = await request(`${base(chosen)}/import`, { title: field.title.value, project_id: field.project_id.value || null, scene_id: field.scene_id.value || null });
      if (playable !== chosen) return;
      $('library').hidden = false; $('project').hidden = !asset.project_id; $('workspace').hidden = !asset.project_id;
      if (asset.project_id) {
        $('project').href = `/projects/${encodeURIComponent(asset.project_id)}#${encodeURIComponent(asset.scene_id)}`;
        $('workspace').href = `/chat/${encodeURIComponent(asset.project_id)}?view=workspace&scene=${encodeURIComponent(asset.scene_id)}`;
      }
      $('import-status').textContent = asset.project_id ? 'Saved and attached. Render the project to update its export.' : 'Saved to the media library.';
    } catch (error) { if (playable === chosen) $('import-status').textContent = error.message; }
    finally { importButton.disabled = false; }
  });
  const params = new URL(location.href).searchParams;
  if (params.get('from') === 'scene' && !params.has('job')) {
    try {
      const draft = JSON.parse(sessionStorage.getItem('shorts-ltx-scene-draft'));
      sessionStorage.removeItem('shorts-ltx-scene-draft');
      const scoped = draft && page.dataset.promptScope && draft.project_id === page.dataset.projectId
        && draft.scene_id === page.dataset.sceneId && draft.prompt_scope === page.dataset.promptScope;
      if (scoped) {
        if (typeof draft.prompt === 'string' && draft.prompt.length <= 1500) prompt.value = draft.prompt;
        if (['vertical-preview', 'vertical-10s'].includes(draft.profile)) f.profile.value = draft.profile;
        if (draft.seed === '' || (typeof draft.seed === 'string' && /^\d{1,10}$/.test(draft.seed) && Number(draft.seed) <= 4294967295)) f.seed.value = draft.seed;
        $('handoff-note').hidden = false;
        $('handoff-note').textContent = 'Scene ready. Nothing has been generated or attached. Review your prompt and settings before generating.';
      } else if (typeof draft?.prompt === 'string') {
        $('handoff-note').hidden = false;
        $('handoff-note').textContent = 'The carried edit did not match this script scene and was not applied. Review the current prompt before generating.';
      }
    } catch (_) { /* Native AI Video works without a carried draft. */ }
  }
  const existing = $('existing-job');
  existing.addEventListener('input', () => existing.setCustomValidity(''));
  $('existing').addEventListener('submit', event => {
    event.preventDefault();
    const value = existing.value.trim();
    let id = value;
    if (!validId(id)) {
      try {
        const link = new URL(value, location.origin);
        if (link.origin === location.origin && link.pathname === '/video-generation') id = link.searchParams.get('job');
        else if (link.origin === location.origin) id = /^\/api\/video-generation\/jobs\/([0-9a-f]{32})(?:\/result)?$/.exec(link.pathname)?.[1];
      } catch (_) {}
    }
    if (!validId(id)) { existing.setCustomValidity('Paste a 32-character job ID or a result link from this Shorts site.'); existing.reportValidity(); return; }
    existing.value = id; select(id);
  });
  const job = params.get('job');
  if (validId(job)) { existing.value = job; select(job); }
  promptCount(); switchTab(); refresh();
})();
