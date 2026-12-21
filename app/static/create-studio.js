// Create page only. Project Chat and the live Workspace keep their own controller.
(function () {
  var $ = function (id) { return document.getElementById(id); };
  var busy = false, createMode = 'chat', lastListKey = '';
  var kindMode = '', kindAuto = '', kindT = null, transcriptMode = false;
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
  $('new').onclick = function () { location.href = '/'; };
  $('composer').addEventListener('submit', function (e) {
    e.preventDefault();
    var text = box.value.trim(); if (!text || busy) return;
    busy = true; send.disabled = true; showErr('');
    var p = api('/api/chat', {
      text: text, mode: transcriptMode ? 'transcript' : (kindMode || ''), scene_visual_mode: $('scene-visual-mode')?.value || 'images',
      auto_hook: !transcriptMode && $('auto-hook').checked, options: createOptions()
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
    send.querySelector('span').textContent = createMode === 'storyboard' ? 'Prepare Storyboard' : 'Generate Short';
  }
  function selectCreateMode(mode) {
    createMode = mode;
    if (mode === 'article' || mode === 'url') transcriptMode = false;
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
    transcriptMode = false; kindMode = '';
    box.value = b.getAttribute('data-fill'); box.dispatchEvent(new Event('input')); box.focus();
  }
  var ideas = $('ideas');
  if (ideas) ideas.addEventListener('click', function (e) {
    if (createMode === 'article' || createMode === 'url') selectCreateMode('chat');
    fillBox(e);
  });

  function loadList() {
    api('/api/chat/projects').then(function (d) {
      var key = JSON.stringify(d.projects); if (lastListKey === key) return; lastListKey = key;
      var nav = $('plist'), fragment = document.createDocumentFragment();
      var focused = nav.contains(document.activeElement) ? document.activeElement.getAttribute('href') : '';
      var nextFocus = null;
      var statuses = {created:'New', ready:'Storyboard ready', done:'Rendered', running:'Generating', failed:'Failed'};
      d.projects.forEach(function (p) {
        var a = el('a'); a.href = '/chat/' + encodeURIComponent(p.id);
        var thumb = el('span', 'project-thumb', '▶'); thumb.setAttribute('aria-hidden', 'true');
        if (p.thumb) { var im = el('img'); im.src = '/files/' + encodeURIComponent(p.id) + '/thumbnail.jpg'; im.alt = ''; im.loading = 'lazy'; thumb.replaceChildren(im); }
        var label = el('span', 'project-row-label');
        label.append(el('span', 't', p.title), el('small', '', statuses[p.status] || p.status));
        var dot = el('span', 'dot ' + p.status); dot.setAttribute('aria-hidden', 'true');
        a.append(thumb, label, dot); fragment.appendChild(a);
        if (a.getAttribute('href') === focused) nextFocus = a;
      });
      if (!d.projects.length) fragment.appendChild(el('p', 'muted', 'Projects you create will appear here.'));
      nav.replaceChildren(fragment);
      if (nextFocus) nextFocus.focus({preventScroll:true});
    }).catch(function () { if (!lastListKey) $('plist').replaceChildren(el('p', 'muted', 'Could not load projects. Retrying…')); });
  }

  // message-kind chip (new Short only): shows what I think the paste is and lets the user flip it before sending
  var KIND = { script: 'Script: I narrate your words exactly', instruction: 'Instruction: I write the script from your brief' };
  function showKind() {
    var k = kindMode || kindAuto, el = $('kind');
    if (!k || !box.value.trim() || createMode === 'article' || createMode === 'url') { el.hidden = true; $('hookbtn').hidden = true; showHooks([]); return; }
    el.hidden = false;
    $('kindlbl').textContent = (kindMode ? 'Sending as ' : 'Detected ') + '\u2192 ' + KIND[k];
    $('kindinfo').hidden = k !== kindAuto;
    $('hookbtn').hidden = k !== 'instruction'; if (k !== 'instruction') showHooks([]);
    $('kindflip').textContent = 'Switch to ' + (k === 'script' ? 'instruction' : 'script');
  }
  function classify() {
    var text = box.value.trim();
    clearTimeout(kindT);
    if (!text || createMode === 'article' || createMode === 'url') { kindAuto = ''; kindMode = ''; showKind(); return; }
    kindT = setTimeout(function () {
      api('/api/chat/classify', { text: text }).then(function (d) {
        if (box.value.trim() !== text || createMode === 'article' || createMode === 'url') return;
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
  $('tpl').onchange = function () { var t = tplAt(+this.value); if (t) { transcriptMode = false; kindMode = ''; if (createMode !== 'chat' && createMode !== 'storyboard') selectCreateMode('chat'); box.value = t; box.dispatchEvent(new Event('input')); box.focus(); } this.value = ''; };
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
  box.addEventListener('input', function () { $('idea-count').textContent = box.value.length.toLocaleString('en-US') + ' / 20,000'; classify(); });
  $('kindflip').onclick = function () { transcriptMode = false; kindMode = (kindMode || kindAuto) === 'script' ? 'instruction' : 'script'; showKind(); };

  var file = $('transcribe-file'), choose = $('transcribe-choose'), start = $('transcribe-start');
  var reviewedText = $('transcribe-text'), review = $('transcribe-review');
  function speechStatus(message) {
    $('transcribe-status').textContent = message;
    $('transcribe-status').hidden = !message;
  }
  choose.onclick = function () { file.click(); };
  file.onchange = function () {
    var selected = file.files[0];
    $('transcribe-name').textContent = selected ? selected.name : 'Up to 3 minutes or 25 MB. Audio stays on your Shorts server.';
    start.disabled = !selected;
    speechStatus('');
  };
  start.onclick = async function () {
    var selected = file.files[0];
    if (!selected || start.disabled) return;
    if (selected.size > 25 * 1024 * 1024) { speechStatus('Choose an audio file no larger than 25 MB.'); return; }
    start.disabled = true; choose.disabled = true;
    speechStatus('Transcribing on this server. This may take a minute.');
    try {
      var res = await fetch('/api/chat/transcribe', {method:'POST', headers:{'Content-Type':'application/octet-stream'}, body:selected});
      var data = await res.json().catch(function () { return {}; });
      if (!res.ok || typeof data.text !== 'string') throw new Error(data.detail || 'Could not transcribe. Try again.');
      reviewedText.value = data.text;
      review.hidden = false;
      speechStatus('Transcript ready. Review the words before using them.');
      reviewedText.focus();
    } catch (e) { speechStatus(e.message || 'Could not transcribe. Try again.'); }
    finally { start.disabled = !file.files[0]; choose.disabled = false; }
  };
  $('transcribe-use').onclick = function () {
    var text = reviewedText.value.trim();
    if (!text) { speechStatus('Enter some narration first.'); reviewedText.focus(); return; }
    if (box.value.trim() && box.value.trim() !== text && !window.confirm('Replace the current draft with this transcript?')) return;
    selectCreateMode(createMode === 'storyboard' ? 'storyboard' : 'chat');
    transcriptMode = true; kindMode = 'script'; $('auto-hook').checked = false;
    box.value = text; box.dispatchEvent(new Event('input')); showKind(); box.focus();
    speechStatus('Copied to your script. Generate the Short when ready.');
  };

  // ?q=... prefills the box (a link like "Use in chat"); it is never sent on its own
  try {
    var q0 = new URLSearchParams(location.search).get('q');
    if (q0) { box.value = q0.slice(0, 500); box.dispatchEvent(new Event('input')); box.focus(); history.replaceState(null, '', location.pathname); }
  } catch (e) {}
  loadList(); setInterval(loadList, 8000);
})();
