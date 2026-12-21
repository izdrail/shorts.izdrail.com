/* Local editing buffer. Suggestions cannot replace the draft or queue work unless the user acts. */
window.shortsWorkspaceScript = function (pid, options) {
  const $ = id => document.getElementById(id), input = $('ws-script-input'), generate = $('ws-script-generate');
  const target = '/api/chat/' + encodeURIComponent(pid) + '/workspace/script/';
  const styles = Array.from(document.querySelectorAll('input[name="ws-video-style"]'));
  const ai = Array.from(document.querySelectorAll('[data-script-action],#ws-translate-open,#ws-translate-run'));
  let state, revision = '', saved = '', savedStyle = '', reading = false, posting = false, pending = null, suggestionSource = '';
  const status = message => { $('ws-script-status').textContent = message || ''; };
  const pick = () => styles.find(radio => radio.checked)?.value || '';
  const text = () => input.value.trim();
  const clean = value => value.trim().replace(/\s+/g, ' ');
  const selected = style => {
    const option = styles.find(radio => radio.value === style) || styles.find(radio => radio.value === '');
    if (option) option.checked = true;
  };
  const canRender = () => options.canRender();
  const busy = () => !!state?.busy;
  const changed = () => text() !== saved;
  const stale = () => !!state?.revision && revision !== state.revision;
  const explicitStyle = () => pick() && pick() !== savedStyle ? pick() : '';

  async function post(tail, body) {
    const res = await fetch(target + tail, {method: 'POST', headers: {'Content-Type': 'application/json', 'X-Shorts-Workspace': '1'}, body: JSON.stringify(body)});
    const payload = await res.json();
    if (!res.ok) throw new Error(typeof payload.detail === 'string' ? payload.detail : 'This action could not be completed.');
    return payload;
  }
  function hideSuggestion() { if ($('ws-script-suggestion')) $('ws-script-suggestion').hidden = true; }
  function refresh() {
    const count = $('ws-script-count'); count.textContent = input.value.length.toLocaleString() + ' / 20,000';
    ai.forEach(button => { button.disabled = reading || !text(); });
    const why = stale() ? 'The saved project changed elsewhere.'
      : busy() || pending ? 'A project job is active. Wait for it to finish.'
      : !text() ? 'Write or paste your narration to start.'
      : changed() ? 'An edited script rebuilds affected scenes before rendering.'
      : !canRender() ? 'Prepare the saved narration and scene visuals before rendering.'
      : explicitStyle() ? 'Applies the chosen look and renders with the saved script, voice and visuals.'
      : 'Render with the saved script, narration and visuals.';
    generate.disabled = posting || !!pending || stale() || busy() || !text() || (!changed() && !canRender());
    $('ws-generate-hint').textContent = why;
    $('ws-script-reload').hidden = !stale();
  }
  $('ws-script-reload').onclick = () => {
    if (!state || !window.confirm('Replace this draft with the latest saved project script and style?')) return;
    adopt(state); hideSuggestion(); status('Loaded the saved script.'); refresh();
  };
  function adopt(next) {
    state = next; revision = next.revision; saved = next.text; savedStyle = next.style;
    input.value = next.text; selected(savedStyle);
  }
  async function suggest(action, language) {
    const source = input.value;
    if (reading || !source.trim()) return;
    reading = true; hideSuggestion(); refresh(); status('Preparing a suggestion. The project is unchanged.');
    try {
      const result = await post('suggest', {action, language, text: source});
      if (input.value !== source) { status('Your draft changed while the suggestion was being written. Nothing was replaced.'); return; }
      const translation = action === 'translate';
      suggestionSource = source;
      $('ws-script-proposal').value = result.text;
      $('ws-script-suggestion-label').textContent = translation ? 'Translation draft · copy the text to create a short in this language' : 'Suggested script · review before using';
      $('ws-script-use').hidden = translation;
      $('ws-script-suggestion').hidden = false;
      status(translation ? 'Text only. This project’s voice and language have not changed.' : 'Suggestion ready. Nothing has been saved.');
      $('ws-script-proposal').focus();
    } catch (e) { status(e.message || 'Could not get a draft suggestion.'); }
    finally { reading = false; refresh(); }
  }
  ai.forEach(button => { if (button.dataset.scriptAction) button.onclick = () => suggest(button.dataset.scriptAction, null); });
  if ($('ws-translate-form')) {
    const form = $('ws-translate-form'), button = $('ws-translate-open');
    button.onclick = () => {
      form.hidden = !form.hidden; button.setAttribute('aria-expanded', String(!form.hidden));
      if (!form.hidden) $('ws-target-language').focus();
    };
    form.onsubmit = event => { event.preventDefault(); if ($('ws-target-language').value) suggest('translate', $('ws-target-language').value); };
    $('ws-script-use').onclick = () => {
      if (input.value !== suggestionSource) { hideSuggestion(); status('Draft changed. Make a fresh suggestion to use it.'); return; }
      input.value = $('ws-script-proposal').value; hideSuggestion(); status('Copied into your draft. Nothing saved yet.'); input.focus(); refresh();
    };
    $('ws-script-close').onclick = () => { hideSuggestion(); status('Suggestion closed.'); input.focus(); };
  }
  input.oninput = () => { hideSuggestion(); if (!reading && !posting) status(''); refresh(); };
  styles.forEach(radio => { radio.onchange = refresh; });
  generate.onclick = async () => {
    if (generate.disabled) return;
    const message = changed() ? 'Generate with this draft? It replaces the project script, rebuilds affected scenes and renders a new MP4.'
      : explicitStyle() ? 'Apply this style and render the Short again with the saved script and media?' : 'Render a new MP4 from the saved script and media?';
    if (!window.confirm(message)) return;
    const payload = {revision, text: text(), style: explicitStyle() || ''}, jobId = state.jobId;
    posting = true; refresh(); status('Sending to the generation queue…');
    try {
      await post('generate', payload);
      pending = {jobId, text: payload.text, style: payload.style};
      status('Queued. Follow the job in Project Chat or the queue.');
      options.poll();
    } catch (e) { status(e.message || 'Generation could not be queued. Your draft is still here.'); }
    finally { posting = false; refresh(); }
  };
  return { update(next) {
    if (!revision || (!changed() && !explicitStyle() && !posting)) adopt(next);
    else state = next;
    if (pending && (next.busy || next.jobId !== pending.jobId || next.revision !== revision)) {
      if (clean(next.text) === clean(pending.text) && (!pending.style || pending.style === next.style) &&
          clean(text()) === clean(pending.text) && (!pick() || !pending.style || pick() === pending.style)) adopt(next);
      if (!next.busy) pending = null;
    }
    $('ws-script-format').textContent = next.format;
    $('ws-script-voice').textContent = next.voice || 'Not selected';
    refresh();
  }};
};
