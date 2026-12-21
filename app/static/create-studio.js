// Create page only. Project Chat and the live Workspace keep their own controller.
(function () {
  var $ = function (id) { return document.getElementById(id); };
  var busy = false, createMode = 'chat', lastListKey = '';
  var kindMode = '', kindAuto = '', kindT = null, transcriptMode = false, transcriptLanguage = null, oldHook = null;
  var box = $('box'), send = $('send'), err = $('err');

  function el(tag, cls, text) { var e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; }
  function api(url, body) {
    return fetch(url, body === undefined ? {} : { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
      .then(function (r) {
        return r.json().then(function (d) {
          if (!r.ok) { var e = new Error(d.detail || ('Error ' + r.status)); e.status = r.status; throw e; }
          return d;
        });
      });
  }
  function showErr(m) { err.textContent = m || ''; err.hidden = !m; }

  $('menu').onclick = function () { this.setAttribute('aria-expanded', String(document.body.classList.toggle('menu'))); };
  $('menu').addEventListener('keydown', function (e) { if (e.key === 'Escape' && document.body.classList.contains('menu')) this.click(); });
  $('side').addEventListener('keydown', function (e) { if (e.key === 'Escape' && document.body.classList.contains('menu')) { $('menu').click(); $('menu').focus(); } });
  function startDraft(mode) {
    if (!$('project-search')) { location.href = '/'; return; }
    if (mode === 'new') {
      if (box.value.trim() && !window.confirm('Start a new project and discard the text in this draft?')) return;
      if (box.value || createMode !== 'chat') { location.assign('/?new=1'); return; }
    }
    selectCreateMode(mode === 'template' || mode === 'new' ? 'chat' : mode);
    if (mode === 'template') {
      $('tools').closest('details').open = true;
      $('tpl').focus();
    } else {
      box.focus();
    }
  }
  $('new').onclick = function () { startDraft('new'); };
  document.querySelectorAll('[data-dash-start]').forEach(function (button) {
    button.addEventListener('click', function () { startDraft(button.dataset.dashStart); });
  });
  $('composer').addEventListener('submit', function (e) {
    e.preventDefault();
    var text = box.value.trim(); if (!text || busy) return;
    if (!transcriptMode && isTranscribeCommand(text)) {
      $('studio-transcribe').open = true;
      speech.command(text);
      return;
    }
    busy = true; send.disabled = true; showErr('');
    var p = api('/api/chat', {
      text: text, mode: transcriptMode ? 'transcript' : (kindMode || ''), scene_visual_mode: $('scene-visual-mode')?.value || 'images',
      auto_hook: !transcriptMode && $('auto-hook').checked, transcript_language: transcriptLanguage, options: createOptions()
    });
    send.querySelector('span').textContent = 'Creating…';
    p.then(function (d) {
      location.href = '/chat/' + encodeURIComponent(d.project_id) + (d.open_editor ? '?open=editor' : '');
    }).catch(function (x) { showErr(x.message); }).then(function () {
      busy = false; send.disabled = false; announceCreateMode();
    });
  });

  function createOptions() {
    var caption = $('studio-captions').value;
    return {source: createMode === 'storyboard' ? 'chat' : createMode,
      finish: createMode === 'storyboard' ? 'storyboard' : 'video',
      tone: $('studio-tone').value, duration_s: Number($('studio-duration').value) || null,
      voice: $('studio-voice').value, captions: caption ? caption === 'true' : null,
      video_style: document.querySelector('input[name="studio-style"]:checked').value,
      image_style: $('studio-images').value};
  }

  var CREATE_COPY = {
    chat: ['Your Idea or Script', 'Paste a script or describe the short you want to make…', 'Paste narration as written, or give the AI a topic and direction.'],
    article: ['Your Blog Post', 'Paste a public HTTPS link to a blog post…', 'The script is based on the article. Page images are used where they fit.'],
    url: ['Your Source URL', 'Paste a public HTTPS link to a readable page…', 'Use a web page with readable text, such as a story or product page.'],
    storyboard: ['Your Idea or Script', 'Paste a script or describe the scenes you want to prepare…', 'Prepare narration and scene visuals first. Review the storyboard before rendering.']
  };
  function announceCreateMode() {
    send.querySelector('span').textContent = !transcriptMode && isTranscribeCommand(box.value.trim()) ? 'Transcribe audio'
      : createMode === 'storyboard' ? 'Prepare Storyboard' : 'Generate Short';
  }
  function selectCreateMode(mode) {
    createMode = mode;
    if (mode === 'article' || mode === 'url') clearTranscript();
    document.querySelectorAll('[data-create-mode]').forEach(function (b) { b.setAttribute('aria-pressed', String(b.dataset.createMode === mode)); });
    var copy = CREATE_COPY[mode]; $('idea-label').textContent = copy[0]; box.placeholder = copy[1];
    $('idea-help').querySelector('span').textContent = copy[2];
    $('examples').hidden = mode === 'article' || mode === 'url';
    kindAuto = ''; kindMode = transcriptMode ? 'script' : ''; showKind(); classify(); announceCreateMode();
  }

  function syncSample() {
    var selected = document.querySelector('input[name="studio-style"]:checked');
    var v = $('preview-video'), info = $('preview-caption');
    if (!v || !info) return;
    var explicit = selected.value !== 'auto';
    var url = explicit ? selected.dataset.video : v.dataset.defaultSrc;
    if (!url) { v.hidden = true; v.pause(); $('preview-empty').hidden = false; info.hidden = true; return; }
    if (v.getAttribute('src') !== url) {
      v.poster = (explicit ? selected.dataset.poster : v.dataset.defaultPoster) || '';
      v.src = url;
    }
    var label = el('span', '', 'STYLE SAMPLE');
    info.replaceChildren(label, document.createTextNode((selected.dataset.title || v.dataset.defaultTitle) + ' · Example, not your project'));
    info.hidden = false; v.hidden = false; $('preview-empty').hidden = true;
  }

  function fillBox(ev) {
    var b = ev.target.closest('button[data-fill]'); if (!b) return;
    clearTranscript(); kindMode = '';
    box.value = b.getAttribute('data-fill'); box.dispatchEvent(new Event('input')); box.focus();
  }
  var ideas = $('ideas');
  if (ideas) ideas.addEventListener('click', function (e) {
    if (createMode === 'article' || createMode === 'url') selectCreateMode('chat');
    fillBox(e);
  });

  var projects = [], search = $('project-search');
  function renderList() {
    var nav = $('plist'), fragment = document.createDocumentFragment();
    var focused = nav.contains(document.activeElement) ? document.activeElement.getAttribute('href') : '';
    var nextFocus = null, query = search ? search.value.trim().toLocaleLowerCase() : '';
    var statuses = {created:'New', ready:'Storyboard ready', done:'Rendered', running:'Generating', failed:'Failed', stopped:'Stopped'};
    projects.filter(function (p) { return p.title.toLocaleLowerCase().includes(query); }).forEach(function (p) {
      var a = el('a'); a.href = '/chat/' + encodeURIComponent(p.id); a.title = p.title;
      var thumb = el('span', 'project-thumb', '▶'); thumb.setAttribute('aria-hidden', 'true');
      if (p.thumb) { var im = el('img'); im.src = '/files/' + encodeURIComponent(p.id) + '/thumbnail.jpg'; im.alt = ''; im.loading = 'lazy'; thumb.replaceChildren(im); }
      var label = el('span', 'project-row-label');
      var details = [], duration = p.duration_s;
      if (Number.isFinite(duration) && duration > 0) {
        var seconds = Math.round(duration);
        details.push(String(Math.floor(seconds / 60)).padStart(2, '0') + ':' + String(seconds % 60).padStart(2, '0'));
      }
      details.push(statuses[p.status] || p.status);
      label.append(el('span', 't', p.title), el('small', '', details.join(' · ')));
      var dot = el('span', 'dot ' + p.status); dot.setAttribute('aria-hidden', 'true');
      a.append(thumb, label, dot); fragment.appendChild(a);
      if (a.getAttribute('href') === focused) nextFocus = a;
    });
    if (!fragment.childNodes.length) fragment.appendChild(el('p', 'muted', !lastListKey ? 'Loading projects…' : query ? 'No matching projects.' : 'Projects you create will appear here.'));
    nav.replaceChildren(fragment);
    if (nextFocus) nextFocus.focus({preventScroll:true});
  }
  if (search) search.addEventListener('input', function () {
    if (matchMedia('(max-width: 960px)').matches && !document.body.classList.contains('menu')) $('menu').click();
    renderList();
  });
  function loadList() {
    api('/api/chat/projects').then(function (d) {
      var key = JSON.stringify(d.projects); if (lastListKey === key) return;
      lastListKey = key; projects = d.projects; renderList();
    }).catch(function () { if (!lastListKey) $('plist').replaceChildren(el('p', 'muted', 'Could not load projects. Retrying…')); });
  }

  // message-kind chip (new Short only): shows what I think the paste is and lets the user flip it before sending
  var KIND = { script: 'Script: I narrate your words exactly', instruction: 'Instruction: I write the script from your brief' };
  function showKind() {
    var k = kindMode || kindAuto, el = $('kind');
    if (!k || !box.value.trim() || (!transcriptMode && isTranscribeCommand(box.value.trim())) || createMode === 'article' || createMode === 'url') { el.hidden = true; $('hookbtn').hidden = true; showHooks([]); return; }
    el.hidden = false;
    $('kindlbl').textContent = (kindMode ? 'Sending as ' : 'Detected ') + '\u2192 ' + KIND[k];
    $('kindinfo').hidden = k !== kindAuto;
    $('hookbtn').hidden = k !== 'instruction'; if (k !== 'instruction') showHooks([]);
    $('kindflip').textContent = 'Switch to ' + (k === 'script' ? 'instruction' : 'script');
  }
  function classify() {
    var text = box.value.trim();
    clearTimeout(kindT);
    if (transcriptMode && text) { kindMode = 'script'; kindAuto = ''; showKind(); return; }
    if (isTranscribeCommand(text)) { kindAuto = ''; kindMode = ''; showKind(); return; }
    if (!text || createMode === 'article' || createMode === 'url') { kindAuto = ''; kindMode = ''; showKind(); return; }
    kindT = setTimeout(function () {
      api('/api/chat/classify', { text: text }).then(function (d) {
        if (transcriptMode || box.value.trim() !== text || createMode === 'article' || createMode === 'url') return;
        kindAuto = d.kind === 'command' ? 'instruction' : d.kind;
        $('kindinfo').textContent = d.kind === 'script' ? (d.words + ' words, about ' + d.seconds + ' s spoken')
          : (d.understood && d.understood.length ? 'I read: ' + d.understood.join('; ') : '') + (d.warning ? '  ' + d.warning : '');
        showKind();
      }).catch(function () {});
    }, 350);
  }
  // instruction templates: four built in, plus the user's own (kept in this browser)
  var TPL = [
    ['News recap', 'Make a 40-second YouTube Short recapping the news story: . Tone: punchy, neutral news. Open with a surprising statistic. 7 scenes, photo style. End with a question to drive comments.'],
    ['Product explainer', 'Make a 30-second Short explaining what  is, what stands out and who it suits. Tone: clear, friendly. Open with a question. 6 scenes, clean product style. End with who should try it.'],
    ['Listicle', 'Make a 35-second Short: 5 surprising facts about . Tone: upbeat. Open with a bold claim. 7 scenes. End with a question asking which fact surprised them most.'],
    ['Story', 'Make a 45-second Short telling the story of . Tone: calm, dramatic. Open mid-action. 8 scenes, cinematic style. End on a twist.']];
  function mine() { try { return JSON.parse(localStorage.getItem('shorts.tpl') || '[]'); } catch (e) { return []; } }
  function fillTpl() {
    var sel = $('tpl'); while (sel.options.length > 1) sel.remove(1);
    TPL.concat(mine().map(function (m) { return [m[0] + ' (mine)', m[1]]; })).forEach(function (t, i) { sel.add(new Option(t[0], String(i))); });
  }
  function tplAt(i) { var all = TPL.concat(mine()); return all[i] ? all[i][1] : ''; }
  function showHooks(list) {
    var h = $('hooks'); h.textContent = ''; h.hidden = !list.length;
    list.forEach(function (line) {
      var b = el('button', 'link', '\u201c' + line + '\u201d'); b.type = 'button';
      b.onclick = function () {
        box.value = box.value.replace(/\n?Hook:[^\n]*$/i, '').trimEnd() + '\nHook: "' + line.replace(/"/g, "'") + '"';
        box.dispatchEvent(new Event('input')); h.hidden = true;
      };
      h.appendChild(b);
    });
  }
  api('/api/chat/warmup', {}).catch(function () {});   // wake the writing model while the user types
  fillTpl();
  $('tpl').onchange = function () { var t = tplAt(+this.value); if (t) { clearTranscript(); kindMode = ''; if (createMode !== 'chat' && createMode !== 'storyboard') selectCreateMode('chat'); box.value = t; box.dispatchEvent(new Event('input')); box.focus(); } this.value = ''; };
  $('tplsave').onclick = function () {
    var t = box.value.trim(); if (!t) return;
    var name = (window.prompt('Name this template') || '').trim(); if (!name) return;
    var m = mine().filter(function (x) { return x[0] !== name; }); m.push([name, t]); localStorage.setItem('shorts.tpl', JSON.stringify(m)); fillTpl();
  };
  $('hookbtn').onclick = function () {
    var b = $('hookbtn'), text = box.value.trim(); if (!text) return;
    b.disabled = true; b.querySelector('span').textContent = 'Thinking…';
    api('/api/chat/hooks', { text: text }).then(function (d) { if (box.value.trim() === text && !b.hidden) showHooks(d.hooks || []); })
      .catch(function (x) { showErr((x && x.message) || 'I could not get hook ideas just now.'); })
      .then(function () { b.disabled = false; b.querySelector('span').textContent = 'Enhance hook'; });
  };
  document.querySelectorAll('[data-create-mode]').forEach(function (b) { b.onclick = function () { selectCreateMode(b.dataset.createMode); }; });
  var sample = $('preview-video');
  if (sample) {
    sample.dataset.defaultSrc = sample.getAttribute('src'); sample.dataset.defaultPoster = sample.poster;
    sample.dataset.defaultTitle = $('preview-caption').lastChild.textContent.split(' · ')[0];
    document.querySelectorAll('input[name="studio-style"]').forEach(function (r) { r.addEventListener('change', syncSample); });
  }
  var voice = $('studio-voice'), hear = $('studio-hear'), audio = $('studio-audio');
  voice.onchange = function () { audio.pause(); audio.hidden = true; hear.hidden = !voice.value; };
  hear.onclick = function () {
    var pick = voice.selectedOptions[0]; if (!pick || !pick.value) return;
    audio.src = '/voices/preview?' + new URLSearchParams({engine: pick.dataset.engine, voice: pick.dataset.voice, language: pick.dataset.lang});
    audio.hidden = false; audio.play().catch(function () {});
  };
  audio.addEventListener('error', function () { if (!audio.hidden) showErr('Could not play this voice sample. Try another voice or use the Voices page.'); });
  box.addEventListener('input', function () { $('idea-count').textContent = box.value.length.toLocaleString('en-US') + ' / 20,000'; if (!box.value.trim()) clearTranscript(); classify(); if (!busy) announceCreateMode(); });
  $('kindflip').onclick = function () { clearTranscript(); kindMode = (kindMode || kindAuto) === 'script' ? 'instruction' : 'script'; showKind(); };

  function isTranscribeCommand(text) { return speech && speech.isCommand(text); }
  function clearTranscript() {
    if (!transcriptMode) return;
    transcriptMode = false; transcriptLanguage = null;
    $('auto-hook').disabled = false; $('auto-hook').checked = oldHook;
    $('auto-hook-hint').textContent = 'Adds a matching English intro before a pasted script.';
  }
  var speech = window.shortsStudioAudio(function (text, language) {
    if (box.value.trim() && box.value.trim() !== text && !isTranscribeCommand(box.value.trim()) &&
        !window.confirm('Replace the current draft with this transcript?')) return false;
    selectCreateMode(createMode === 'storyboard' ? 'storyboard' : 'chat');
    if (!transcriptMode) oldHook = $('auto-hook').checked;
    transcriptMode = true; transcriptLanguage = language; kindMode = 'script';
    $('auto-hook').checked = false; $('auto-hook').disabled = true;
    $('auto-hook-hint').textContent = 'A transcript is narrated as written. Edit individual scenes later in Workspace → Voice.';
    box.value = text; box.dispatchEvent(new Event('input')); showKind(); box.focus();
    return true;
  });

  // ?q=... prefills the box (a link like "Use in chat"); it is never sent on its own
  try {
    var query = new URLSearchParams(location.search), q0 = query.get('q');
    if (query.has('new')) { box.focus(); history.replaceState(null, '', location.pathname); }
    if (q0) { box.value = q0.slice(0, 500); box.dispatchEvent(new Event('input')); box.focus(); history.replaceState(null, '', location.pathname); }
  } catch (e) {}
  loadList(); setInterval(loadList, 8000);
})();
