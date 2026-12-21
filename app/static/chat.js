// Chat UI. It only posts messages and renders the state the server reports; all orchestration is server side.
(function () {
  var $ = function (id) { return document.getElementById(id); };
  var pid = document.body.dataset.pid || '', lastKey = '', timer = null, busy = false;
  var autoEditor = new URLSearchParams(location.search).get('open') === 'editor', openingEditor = false;
  var createMode = 'chat', lastListKey = '', previewResultKey = '';
  var kindMode = '', kindAuto = '', kindT = null;
  var stream = $('stream'), box = $('box'), send = $('send'), err = $('err');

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
  if (pid) box.addEventListener('input', function () { box.style.height = 'auto'; box.style.height = Math.min(box.scrollHeight, window.innerHeight * 0.4) + 'px'; });
  box.addEventListener('keydown', function (e) { if (e.key === 'Enter' && !e.shiftKey && !e.isComposing && pid) { e.preventDefault(); $('composer').requestSubmit(); } });

  $('composer').addEventListener('submit', function (e) {
    e.preventDefault();
    var text = box.value.trim(); if (!text || busy) return;
    busy = true; send.disabled = true; showErr('');
    var p = pid ? api('/api/chat/' + encodeURIComponent(pid) + '/messages', { text: text }) : api('/api/chat', {
      text: text, mode: kindMode || '', scene_visual_mode: $('scene-visual-mode')?.value || 'images',
      auto_hook: $('auto-hook').checked, options: createOptions()
    });
    if (!pid) send.querySelector('span').textContent = 'Creating…';
    p.then(function (d) {
      box.value = ''; box.style.height = 'auto'; kindMode = ''; kindAuto = ''; if (!pid) showKind();
      if (!pid) { location.href = '/chat/' + encodeURIComponent(d.project_id) + (d.open_editor ? '?open=editor' : ''); return; }
      render(d);
    }).catch(function (x) { showErr(x.message); }).then(function () {
      busy = false; send.disabled = false; if (!pid) announceCreateMode();
    });
  });

  function say(text) { box.value = text; $('composer').requestSubmit(); }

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
    document.querySelectorAll('[data-create-mode]').forEach(function (b) { b.setAttribute('aria-pressed', String(b.dataset.createMode === mode)); });
    var copy = CREATE_COPY[mode]; $('idea-label').textContent = copy[0]; box.placeholder = copy[1];
    $('idea-help').querySelector('span').textContent = copy[2];
    $('examples').hidden = mode === 'article' || mode === 'url';
    kindAuto = ''; kindMode = ''; showKind(); classify(); announceCreateMode();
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

  function previewShort(d, running) {
    var result = d.result, v = $('preview-video'), download = $('preview-download'), edit = $('preview-edit');
    var url = !running && result ? result.video_url : '';
    if (url && url !== previewResultKey) { v.src = url; v.poster = result.thumb_url || ''; }
    if (!url && previewResultKey) v.pause();
    previewResultKey = url; v.hidden = !url; $('mini').hidden = !(url || d.storyboard_ready);
    $('preview-empty').hidden = !!url;
    $('preview-empty-title').textContent = d.storyboard_ready ? 'Storyboard ready' : running ? 'Generating your Short' : 'No render yet';
    $('preview-empty-note').textContent = d.storyboard_ready ? 'Review the scenes in Chat or open an editable copy.' : 'Your video will appear here when it is ready.';
    download.hidden = !(url && result.download_url);
    if (!download.hidden) download.href = result.download_url;
    edit.href = '/editor';
    edit.onclick = !running && (d.editor_ready || d.storyboard_ready) ? function (e) { e.preventDefault(); openEditor(); } : null;
    edit.title = edit.onclick ? 'Open an editable copy of this project' : 'Open the Timeline Editor';
  }

  function storyboardCard(scenes) {
    var card = el('div', 'card studio-storyboard');
    card.appendChild(el('h2', '', 'Images / Storyboard'));
    var strip = el('div', 'strip');
    scenes.forEach(function (s) {
      var f = el('figure');
      if (s.image_url) { var im = el('img', 'im'); im.src = s.image_url; im.alt = ''; im.loading = 'lazy'; f.appendChild(im); }
      else f.appendChild(el('div', 'im wait', s.needs_image ? 'No image' : 'Title card'));
      var caption = el('figcaption', '', 'Scene ' + s.index); caption.title = s.narration || ''; f.appendChild(caption); strip.appendChild(f);
    });
    card.appendChild(strip);
    var actions = el('div', 'acts'), open = el('button', '', 'Edit a copy in Timeline Editor'), render = el('button', '', 'Render this storyboard');
    open.type = render.type = 'button'; open.onclick = openEditor; render.onclick = function () { say('render the video'); };
    actions.append(open, render); card.appendChild(actions);
    return card;
  }

  function openEditor() {
    if (openingEditor) return;
    openingEditor = true;
    showErr('');
    fetch('/api/editor/from-script/' + encodeURIComponent(pid), { method: 'POST', headers: { 'X-Shorts-Editor': '1' } })
      .then(function (r) {
        return r.json().then(function (d) {
          if (!r.ok) { var e = new Error(d.detail || 'The editor could not open.'); e.status = r.status; throw e; }
          return d;
        });
      }).then(function (d) {
        autoEditor = false;
        var url = new URL(location.href); url.searchParams.delete('open'); history.replaceState(null, '', url);
        try { sessionStorage.setItem('shorts-editor-import-note', JSON.stringify({ id: d.id, warnings: d.warnings })); } catch (_) {}
        location.assign('/editor/' + encodeURIComponent(d.id) + (d.created ? '?preview=1' : ''));
      }).catch(function (e) {
        openingEditor = false;
        if (e.status === 409 && autoEditor) return;  // a new job started before import; wait for the next completion
        autoEditor = false;
        showErr('The Short is still in Chat. Could not open the editor: ' + e.message);
      });
  }

  function resultCard(r, last, editorReady) {
    var c = el('div', 'card result'); c.id = last ? 'result' : '';
    if (!last && r.thumb_url) { var im = el('img', 'im'); im.src = r.thumb_url; im.alt = ''; c.appendChild(im); }
    var side = el('div'); var dl = el('dl', 'facts');
    [['Duration', r.duration != null ? r.duration + ' s' : '-'], ['Resolution', r.resolution || '-'], ['Voice', r.voice], ['Scenes', r.scenes],
     ['Subtitles', r.captions ? 'on' : 'off'], ['Music', typeof r.music === 'string' ? r.music : (r.music ? 'on' : 'off')], ['Status', r.status]].forEach(function (kv) {
      dl.appendChild(el('dt', '', kv[0])); dl.appendChild(el('dd', '', String(kv[1])));
    });
    side.appendChild(dl);
    if (last) {
      var a = el('div', 'acts');
      [['Regenerate all', function () { say('regenerate everything'); }], ['Make it shorter', function () { say('make it shorter'); }],
       ['Change voice', function () { box.value = 'change the voice to '; box.focus(); }],
       ['Edit script', function () { box.value = window.__script || ''; box.dispatchEvent(new Event('input')); box.focus(); }]
      ].concat(r.duration > 14 ? [['Tighten to ' + Math.max(10, Math.round(r.duration * 0.75)) + ' s', function () { say('tighten to ' + Math.max(10, Math.round(r.duration * 0.75)) + ' seconds'); }]] : [])
       .forEach(function (b) { var x = el('button', '', b[0]); x.type = 'button'; x.onclick = b[1]; a.appendChild(x); });
      if (editorReady) { var edit = el('button', '', 'Open in editor'); edit.type = 'button'; edit.onclick = openEditor; a.appendChild(edit); }
      if (r.download_url) { var d = el('a', '', 'Download'); d.href = r.download_url; d.download = ''; a.appendChild(d); }
      var ns = el('a', '', 'New short'); ns.href = '/'; a.appendChild(ns);
      side.appendChild(a);
    }
    c.appendChild(side); return c;
  }

  function progressCard(j, scenes) {
    var c = el('div', 'card');
    var running = j.status === 'running' || j.status === 'queued';
    var head = el('div', '', j.status === 'failed' ? 'Failed at ' + j.stage : running ? 'Working: ' + j.stage + ' (' + Math.round(j.progress * 100) + '%)' + (j.attempt > 1 ? ' - attempt ' + j.attempt : '') : 'Finished');
    c.appendChild(head);
    if (j.status === 'failed') {
      var rb = el('button', 'chip', 'Retry'); rb.type = 'button'; rb.onclick = function () { say('retry'); }; head.appendChild(rb);
    }
    if (running) {
      var sb = el('button', 'chip', 'Stop'); sb.type = 'button'; sb.onclick = function () { say('stop'); }; head.appendChild(sb);
    }
    var bar = el('div', 'bar'), i = el('i'); i.style.width = Math.round(j.progress * 100) + '%'; bar.appendChild(i); c.appendChild(bar);
    var ul = el('ul', 'steps'); j.stages.forEach(function (s) { ul.appendChild(el('li', s.state, s.name)); }); c.appendChild(ul);
    var strip = el('div', 'strip');
    scenes.filter(function (s) { return s.needs_image; }).forEach(function (s) {
      var f = el('figure');
      if (s.media_kind !== 'video') {
        f.title = 'Click to replace this image';
        f.onclick = function () { box.value = 'replace the image in scene ' + s.index + ' with '; box.focus(); };
      }
      if (s.image_url) { var im = el('img', 'im'); im.loading = 'lazy'; im.src = s.image_url; im.alt = 'Scene ' + s.index; f.appendChild(im); }
      else f.appendChild(el('div', 'im wait', 'waiting'));
      f.appendChild(el('figcaption', '', 'Scene ' + s.index + (s.media_kind === 'video' ? ' · Video' : ''))); strip.appendChild(f);
    });
    if (strip.children.length) c.appendChild(strip);
    if (j.log && j.log.length) c.appendChild(el('div', 'log', j.log.slice(-3).join('\n')));
    return c;
  }

  function render(d) {
    if (d && d.deleted) { location.href = '/'; return; }  // the project was deleted in another tab
    if (d.navigate && location.pathname !== d.navigate) { location.href = d.navigate; return; }  // one-off "open <name>" ack, never stored in history
    window.__script = d.script || '';
    var hook = $('opening-hook');
    if (hook) {
      hook.hidden = !d.opening_hook;
      hook.textContent = d.opening_hook ? 'Auto hook #' + d.opening_hook.rank + ': ' + d.opening_hook.text : '';
    }
    var p = d.project; $('title').textContent = p.title || 'Short';
    var running = d.job && (d.job.status === 'running' || d.job.status === 'queued');
    var st = running ? 'running' : (d.job && d.job.status === 'failed') ? 'failed' : p.status;
    var pill = $('pill'); pill.hidden = false; pill.className = 'pill ' + st; pill.textContent = running ? 'generating' : st;
    previewShort(d, running);
    var lastRes = -1; d.messages.forEach(function (x, i) { if (x.kind === 'result') lastRes = i; });
    var key = JSON.stringify([d.messages.map(function (x) { return x.id; }), d.job, d.scenes.map(function (s) { return s.image_url; }), d.queued, running, d.editor_ready, d.storyboard_ready]);
    if (autoEditor && d.editor_ready) openEditor();
    if (key === lastKey) return; lastKey = key;
    var atEnd = $('scroll').scrollHeight - $('scroll').scrollTop - $('scroll').clientHeight < 120;
    stream.textContent = '';
    d.messages.forEach(function (x, i) {
      if (x.kind === 'result') { stream.appendChild(resultCard(x.data, i === lastRes && !running, d.editor_ready)); return; }
      var md = el('div', 'msg ' + (x.kind === 'error' ? 'assistant error' : x.kind === 'note' ? 'note' : x.role), x.text);
      var dt = x.data || {};
      if (dt.audio) { var au = el('audio'); au.controls = true; au.preload = 'none'; au.src = dt.audio; md.appendChild(au); }
      if (dt.links) {
        var lk = el('div', 'acts');
        dt.links.forEach(function (l) {
          if (l.fill) { var b2 = el('button', '', l.label); b2.type = 'button'; b2.setAttribute('data-fill', l.fill); lk.appendChild(b2); }
          else { var a2 = el('a', '', l.label); a2.href = l.url; lk.appendChild(a2); }
        });
        md.appendChild(lk);
      }
      stream.appendChild(md);
    });
    if (d.job && (running || d.job.status === 'failed')) stream.appendChild(progressCard(d.job, d.scenes));
    d.queued.filter(function (q) { return q.state === 'queued'; }).forEach(function (q) { stream.appendChild(el('div', 'msg note', 'Queued: ' + q.summary)); });
    if (d.storyboard_ready) stream.appendChild(storyboardCard(d.scenes));
    if (atEnd) $('scroll').scrollTop = $('scroll').scrollHeight;
  }

  function fillBox(ev) {
    var b = ev.target.closest('button[data-fill]'); if (!b) return;
    box.value = b.getAttribute('data-fill'); box.dispatchEvent(new Event('input')); box.focus();
  }
  var ideas = $('ideas');
  if (ideas) ideas.addEventListener('click', function (e) {
    if (createMode === 'article' || createMode === 'url') selectCreateMode('chat');
    fillBox(e);
  });
  if (stream) stream.addEventListener('click', fillBox);

  function loadList() {
    api('/api/chat/projects').then(function (d) {
      var key = JSON.stringify(d.projects); if (lastListKey === key) return; lastListKey = key;
      var nav = $('plist'), fragment = document.createDocumentFragment();
      var focused = nav.contains(document.activeElement) ? document.activeElement.getAttribute('href') : '';
      var nextFocus = null;
      var statuses = {created:'New', ready:'Storyboard ready', done:'Rendered', running:'Generating', failed:'Failed'};
      d.projects.forEach(function (p) {
        var a = el('a', p.id === pid ? 'on' : ''); a.href = '/chat/' + encodeURIComponent(p.id);
        if (p.id === pid) a.setAttribute('aria-current', 'page');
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

  function poll() {
    api('/api/chat/' + pid).then(function (d) {
      render(d);
      var running = d.job && (d.job.status === 'running' || d.job.status === 'queued') || d.queued.length;
      timer = setTimeout(poll, running ? 1500 : 6000);
    }).catch(function (x) {
      if (x && x.status === 404) { location.href = '/'; return; }  // the project was deleted elsewhere
      timer = setTimeout(poll, 5000);
    });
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
  if (!pid) {
    api('/api/chat/warmup', {}).catch(function () {});   // wake the writing model while the user types
    fillTpl();
    $('tpl').onchange = function () { var t = tplAt(+this.value); if (t) { if (createMode !== 'chat' && createMode !== 'storyboard') selectCreateMode('chat'); box.value = t; box.dispatchEvent(new Event('input')); box.focus(); } this.value = ''; };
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
    $('kindflip').onclick = function () { kindMode = (kindMode || kindAuto) === 'script' ? 'instruction' : 'script'; showKind(); };
  }
  if (pid) {
    $('preview-copy').onclick = async function () {
      var msg = $('preview-feedback');
      try { await navigator.clipboard.writeText(location.origin + location.pathname); msg.textContent = 'Project link copied. Sign-in is still required.'; }
      catch (_) { msg.textContent = 'Could not copy. Copy the project URL from the address bar.'; }
    };
    poll();
  }
  // ?q=... prefills the box (a link like "Use in chat"); it is never sent on its own
  try {
    var q0 = new URLSearchParams(location.search).get('q');
    if (q0) { box.value = q0.slice(0, 500); box.dispatchEvent(new Event('input')); box.focus(); history.replaceState(null, '', location.pathname); }
  } catch (e) {}
  loadList(); setInterval(loadList, 8000);
})();
