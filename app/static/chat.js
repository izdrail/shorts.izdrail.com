// Chat UI. It only posts messages and renders the state the server reports; all orchestration is server side.
(function () {
  var $ = function (id) { return document.getElementById(id); };
  var pid = document.body.dataset.pid || '', lastKey = '', timer = null, busy = false, polling = false;
  var autoEditor = new URLSearchParams(location.search).get('open') === 'editor', openingEditor = false;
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

  var requestedView = new URLSearchParams(location.search), viewReady = false, projectView = 'chat', chatVisited = false, chatScroll = 0;
  function showView(mode, remember) {
    if (!pid) return;
    if (projectView === 'chat' && chatVisited) chatScroll = $('scroll').scrollTop;
    projectView = mode === 'workspace' ? 'workspace' : 'chat';
    $('studio-workspace').hidden = projectView !== 'workspace';
    if (projectView !== 'workspace') window.shortsWorkspace?.pause();
    $('studio-chat-view').hidden = projectView !== 'chat';
    document.querySelectorAll('[data-project-view]').forEach(function (button) {
      button.setAttribute('aria-pressed', String(button.dataset.projectView === projectView));
    });
    if (projectView === 'chat') requestAnimationFrame(function () {
      if (projectView !== 'chat') return;
      $('scroll').scrollTop = chatVisited ? chatScroll : $('scroll').scrollHeight;
      chatVisited = true;
    });
    if (remember) {
      var here = new URL(location.href);
      here.searchParams.set('view', projectView);
      history.replaceState(null, '', here);
      document.querySelector('.main').scrollTop = 0;
    }
  }
  if (pid) {
    window.shortsStudioView = {showChat: function () { showView('chat', true); }, refresh: function () { clearTimeout(timer); poll(); }};
    document.querySelectorAll('[data-project-view]').forEach(function (button) {
      button.onclick = function () { viewReady = true; showView(button.dataset.projectView, true); };
    });
    $('studio-chat-workspace').onclick = function () {
      viewReady = true; showView('workspace', true); document.querySelector('[data-project-view="workspace"]').focus();
    };
  }
  function chatContext(d, running) {
    if (!pid) return;
    var w = d.workspace || {}, j = d.job, scenes = w.scenes || [], visual = scenes.filter(function (scene) { return scene.needs_visual; });
    if (!viewReady) {
      var choice = requestedView.get('view');
      showView(requestedView.has('q') || choice === 'chat' || j?.status === 'failed' || (!scenes.length && choice !== 'workspace') ? 'chat' : 'workspace');
      viewReady = true;
    }
    var state = $('studio-chat-state'); state.hidden = !running && j?.status !== 'failed';
    state.textContent = running ? (j.status === 'queued' ? 'Queued' : 'In progress') : j?.status === 'failed' ? 'Needs attention' : '';
    var poster = d.result?.thumb_url, preview = $('studio-chat-poster');
    $('studio-chat-snapshot').hidden = !poster;
    if (poster && preview.getAttribute('src') !== poster) preview.src = poster;
    $('studio-chat-preview-label').textContent = d.result?.video_url ? 'Saved final' : 'Saved poster';
    var facts = [
      ['Storyboard', scenes.length ? scenes.length + (scenes.length === 1 ? ' scene' : ' scenes') : 'Not prepared'],
      ['Visuals', visual.length ? visual.filter(function (s) { return !!s.media_url; }).length + ' of ' + visual.length + ' attached' : 'No visual scenes'],
      ['Narration', w.voice_url ? (w.voice_name || 'Saved audio') : 'Not saved'],
      ['Captions', w.captions_enabled === false ? 'Off' : w.captions_url ? 'Saved' : 'Not saved'],
      ['Final video', d.result?.video_url ? 'Saved' : 'Not rendered']
    ];
    $('studio-chat-facts').replaceChildren(...facts.flatMap(function (pair) { return [el('dt','',pair[0]),el('dd','',pair[1])]; }));
    var pending = d.queued.filter(function (q) { return q.state === 'queued'; }).length;
    $('studio-chat-activity').hidden = !j && !pending;
    var messages = [];
    if(j) messages.push(running ? (j.status === 'queued' ? 'Job queued' : 'Working at ' + j.stage + ' · ' + Math.round(j.progress * 100) + '%') : j.status === 'failed' ? 'Last job failed at ' + j.stage : j.status === 'done' ? 'Last job finished' : 'Last job: ' + j.status);
    if (pending) messages.push(pending + (pending === 1 ? ' chat change queued' : ' chat changes queued'));
    $('studio-chat-job').textContent = messages.join(' · ');
    $('studio-chat-empty').hidden = !!d.messages.length || !!running || j?.status === 'failed';
  }


  $('menu').onclick = function () { this.setAttribute('aria-expanded', String(document.body.classList.toggle('menu'))); };
  $('new').onclick = function () { location.href = '/'; };
  box.addEventListener('input', function () { box.style.height = 'auto'; box.style.height = Math.min(box.scrollHeight, window.innerHeight * 0.4) + 'px'; });
  box.addEventListener('keydown', function (e) { if (e.key === 'Enter' && !e.shiftKey && !e.isComposing && pid) { e.preventDefault(); $('composer').requestSubmit(); } });

  $('composer').addEventListener('submit', function (e) {
    e.preventDefault();
    var text = box.value.trim(); if (!text || busy) return;
    busy = true; send.disabled = true; showErr('');
    var p = pid ? api('/api/chat/' + pid + '/messages', { text: text }) : api('/api/chat', { text: text, mode: kindMode || '', scene_visual_mode: $('scene-visual-mode')?.value || 'images', auto_hook: $('auto-hook')?.checked ?? true });
    if (!pid) send.textContent = 'Creating…';
    p.then(function (d) {
      box.value = ''; box.style.height = 'auto'; kindMode = ''; kindAuto = ''; if (!pid) showKind();
      if (!pid) { location.href = '/chat/' + encodeURIComponent(d.project_id) + (d.open_editor ? '?open=editor' : ''); return; }
      render(d);
    }).catch(function (x) { showErr(x.message); }).then(function () {
      busy = false; send.disabled = false; send.textContent = pid ? 'Send ↗' : 'Generate Short';
    });
  });

  function say(text) { box.value = text; $('composer').requestSubmit(); }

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
    if (last && r.video_url) { var v = el('video'); v.controls = true; v.preload = 'metadata'; v.playsInline = true; v.src = r.video_url; if (r.thumb_url) v.poster = r.thumb_url; c.appendChild(v); }
    else if (r.thumb_url) { var im = el('img', 'im'); im.src = r.thumb_url; im.style.width = '100%'; c.appendChild(im); }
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
    window.shortsWorkspace?.update(d);
    window.__script = d.script || '';
    var hook = $('opening-hook');
    if (hook) {
      hook.hidden = !d.opening_hook;
      hook.textContent = d.opening_hook ? 'Auto hook #' + d.opening_hook.rank + ': ' + d.opening_hook.text : '';
    }
    var p = d.project; $('title').textContent = p.title || 'Short';
    var running = d.job && (d.job.status === 'running' || d.job.status === 'queued');
    chatContext(d, running);
    var st = running ? 'running' : (d.job && d.job.status === 'failed') ? 'failed' : p.status;
    var pill = $('pill'); pill.hidden = false; pill.className = 'pill ' + st; pill.textContent = running ? 'In progress' : ({created:'Draft',ready:'Ready',done:'Rendered',failed:'Needs attention'})[st] || st;
    var m = $('mini'); if (d.result && d.result.thumb_url) { m.hidden = false; $('minimg').src = d.result.thumb_url; } else m.hidden = true;
    var lastRes = -1; d.messages.forEach(function (x, i) { if (x.kind === 'result') lastRes = i; });
    var key = JSON.stringify([d.messages.map(function (x) { return x.id; }), d.job, d.scenes.map(function (s) { return s.image_url; }), d.queued, running, d.editor_ready]);
    if (autoEditor && d.editor_ready) openEditor();
    if (key === lastKey) return; lastKey = key;
    var atEnd = $('scroll').scrollHeight - $('scroll').scrollTop - $('scroll').clientHeight < 120;
    var keepVideo = stream.querySelector('video'), t = keepVideo ? keepVideo.currentTime : 0, playing = keepVideo && !keepVideo.paused;
    stream.textContent = '';
    d.messages.forEach(function (x, i) {
      if (x.kind === 'result') { stream.appendChild(resultCard(x.data, i === lastRes && !running, d.editor_ready)); return; }
      var role = x.kind === 'error' ? 'assistant error' : x.kind === 'note' ? 'note' : x.role;
      var md = el('div', 'msg ' + role);
      if(pid && role !== 'note') {
        var by = el('div', 'studio-msg-by');
        by.append(el('span','studio-msg-avatar', role === 'user' ? 'Y' : '✦'), el('b','',role === 'user' ? 'You' : 'Studio assistant'));
        md.appendChild(by);
      }
      md.appendChild(el('div','studio-msg-copy',x.text));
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
    var nv = stream.querySelector('video'); if (nv && keepVideo && t) { nv.currentTime = t; if (playing) nv.play().catch(function () {}); }
    if (atEnd && projectView === 'chat') $('scroll').scrollTop = $('scroll').scrollHeight;
  }

  function fillBox(ev) {
    var b = ev.target.closest('button[data-fill]'); if (!b) return;
    box.value = b.getAttribute('data-fill'); box.dispatchEvent(new Event('input')); box.focus();
  }
  var ideas = $('ideas');
  if (ideas) ideas.addEventListener('click', fillBox);
  stream.addEventListener('click', fillBox);
  document.querySelector('.studio-chat-starters')?.addEventListener('click',fillBox);

  function loadList() {
    api('/api/chat/projects').then(function (d) {
      var nav = $('plist'); nav.textContent = '';
      d.projects.forEach(function (p) {
        var a = el('a', p.id === pid ? 'on' : ''); a.href = '/chat/' + p.id;
        var art = el('span', 'studio-project-art');
        if (p.thumb) { var image = el('img'); image.alt = ''; image.loading = 'lazy'; image.src = '/files/' + encodeURIComponent(p.id) + '/thumbnail.jpg'; art.appendChild(image); }
        else { art.textContent = p.title.trim().slice(0, 1).toUpperCase() || '▶'; }
        var detail = el('span', 'studio-project-info');
        detail.appendChild(el('span', 't', p.title));
        var seconds = Number.isFinite(p.duration_s) ? Math.round(p.duration_s) : 0;
        var dur = seconds > 0 ? Math.floor(seconds / 60) + ':' + String(seconds % 60).padStart(2, '0') + ' · ' : '';
        detail.appendChild(el('small', '', dur + (({created:'Draft',ready:'Ready',done:'Rendered',running:'In progress',failed:'Needs attention'})[p.status] || 'Saved')));
        a.title = p.title;
        if (p.id === pid) a.setAttribute('aria-current', 'page');
        a.appendChild(art); a.appendChild(detail); a.appendChild(el('span', 'dot ' + p.status)); nav.appendChild(a);
      });
      if (!d.projects.length) nav.appendChild(el('p', 'muted', 'Your Shorts will appear here.'));
    }).catch(function () {});
  }

  function poll() {
    if (polling) return;
    polling = true;
    api('/api/chat/' + pid).then(function (d) {
      render(d);
      var running = d.job && (d.job.status === 'running' || d.job.status === 'queued') || d.queued.length;
      timer = setTimeout(poll, running ? 1500 : 6000);
    }).catch(function (x) {
      if (x && x.status === 404) { location.href = '/'; return; }  // the project was deleted elsewhere
      timer = setTimeout(poll, 5000);
    }).finally(function () { polling = false; });
  }

  // message-kind chip (new Short only): shows what I think the paste is and lets the user flip it before sending
  var KIND = { script: 'Script: I narrate your words exactly', instruction: 'Instruction: I write the script from your brief' };
  function showKind() {
    var k = kindMode || kindAuto, el = $('kind');
    if (!k || !box.value.trim()) { el.hidden = true; return; }
    el.hidden = false;
    $('kindlbl').textContent = (kindMode ? 'Sending as ' : 'Detected ') + '\u2192 ' + KIND[k];
    $('kindinfo').hidden = k !== kindAuto;
    $('hookbtn').hidden = k !== 'instruction'; if (k !== 'instruction') showHooks([]);
    $('kindflip').textContent = 'Switch to ' + (k === 'script' ? 'instruction' : 'script');
  }
  function classify() {
    var text = box.value.trim();
    if (!text) { kindAuto = ''; kindMode = ''; showKind(); return; }
    clearTimeout(kindT);
    kindT = setTimeout(function () {
      api('/api/chat/classify', { text: text }).then(function (d) {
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
    $('tpl').onchange = function () { var t = tplAt(+this.value); if (t) { box.value = t; box.dispatchEvent(new Event('input')); box.focus(); } this.value = ''; };
    $('tplsave').onclick = function () {
      var t = box.value.trim(); if (!t) return;
      var name = (window.prompt('Name this template') || '').trim(); if (!name) return;
      var m = mine().filter(function (x) { return x[0] !== name; }); m.push([name, t]); localStorage.setItem('shorts.tpl', JSON.stringify(m)); fillTpl();
    };
    $('hookbtn').onclick = function () {
      var b = $('hookbtn'), text = box.value.trim(); if (!text) return;
      b.disabled = true; b.textContent = 'Thinking\u2026';
      api('/api/chat/hooks', { text: text }).then(function (d) { showHooks(d.hooks || []); })
        .catch(function (x) { showErr((x && x.message) || 'I could not get hook ideas just now.'); })
        .then(function () { b.disabled = false; b.textContent = 'Suggest 3 hooks'; });
    };
    box.addEventListener('input', classify);
    $('kindflip').onclick = function () { kindMode = (kindMode || kindAuto) === 'script' ? 'instruction' : 'script'; showKind(); };
  }
  if (!pid) { document.body.classList.add('empty'); $('hero').hidden = false; $('title').textContent = 'New Short'; }
  else { send.textContent = 'Send ↗'; box.placeholder = 'Message Studio…'; poll(); }
  // ?q=... prefills the box (a link like "Use in chat"); it is never sent on its own
  try {
    var q0 = new URLSearchParams(location.search).get('q');
    if (q0) { if(pid)showView('chat'); box.value = q0.slice(0, 500); box.dispatchEvent(new Event('input')); box.focus(); var prefillUrl=new URL(location.href); prefillUrl.searchParams.delete('q'); history.replaceState(null, '', prefillUrl); }
  } catch (e) {}
  loadList(); setInterval(loadList, 8000);
})();
