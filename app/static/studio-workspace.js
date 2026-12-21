/* Studio review and draft UI. Job and asset changes use existing Studio routes. */
(function () {
  'use strict';
  const $ = id => document.getElementById(id), root = $('studio-workspace');
  if (!root) return;
  const pid = document.body.dataset.pid, project = '/projects/' + encodeURIComponent(pid);
  const stages = ['Script', 'Voice', 'Storyboard', 'Media', 'Settings', 'Export'];
  const stageOrder = [0,2,3,1,4,5];
  const descriptions = ['Edit the narration, choose the look and generate your Short.', 'Edit one scene’s narration or listen to the saved voice track.', 'See the storyboard and the time occupied by each beat.', 'Generate or choose images and clips for your scenes.', 'Review project format, captions and render settings.', 'Finish your short from its saved narration and visuals.'];
  let step=0,tab='prompt',listTab='scenes',monitor='project',sceneId='',sound=null,data=null,stateKey='',finalKey='',sceneMediaKey='',previewTimer=null,sequence=0,editorBusy=false;
  const edits = new Map(), clipSettings = new Map(), noteUpdates = new Map(), noteBusy = new Set();
  let library=null,libraryLoading=false,libraryError='',clipAsset=null,inputScene='';
  const ws = () => data?.workspace || {};
  const scenes = () => (ws().scenes || []).map(s=>{
    const note=noteUpdates.get(s.id);
    return note && note.scene_version===s.scene_version && note.revision>s.revision ? {...s,...note} : s;
  });
  const scene = () => scenes().find(x => x.id === sceneId);
  const active = () => ['running','queued'].includes(data?.job?.status) || !!data?.queued?.some(x => ['running','queued'].includes(x.state));
  const create = (tag, cls, text) => { const n = document.createElement(tag); if (cls) n.className = cls; if (text !== undefined) n.textContent = text; return n; };
  const clock = x => { const sec = Math.floor(Number(x) || 0); return Math.floor(sec/60) + ':' + String(sec%60).padStart(2,'0'); };
  const range = s => clock(s.start) + ' – ' + clock(s.end);
  const url = s => project + '#' + encodeURIComponent(s.id);
  const input = $('ws-prompt');
  const editNarration = () => { selectStep(1); $('ws-narration-text').focus(); };
  const narrator = window.shortsWorkspaceNarration(pid, selectScene);
  const canRender = () => stageStatus().slice(0,5).every(Boolean) && !active();
  const scriptEditor = window.shortsWorkspaceScript(pid,{canRender,poll:() => window.shortsStudioView?.refresh()});
  const defaultPrompt = s => ws().visual_mode==='ltx_video' ? (s.video_prompt ?? '') : (s.prompt ?? '');
  const savedPrompt = s => s.draft ?? defaultPrompt(s);
  const promptFor = s => edits.get(s.id)?.text ?? savedPrompt(s);
  const setEdit = (s,text) => edits.set(s.id,{text,version:edits.get(s.id)?.version ?? s.scene_version,revision:edits.get(s.id)?.revision ?? s.revision});
  async function saveNote(action) {
    const s=scene();
    if(!s?.scene_version || active() || noteBusy.has(s.id))return;
    if(action==='approve' && (!s.can_approve || !window.confirm('Approve this saved scene and its current visual? This does not render or publish.')))return;
    if(action==='revoke' && !s.approved_at)return;
    const report=action==='save_draft'?tell:noteTell;
    const edit=edits.get(s.id), body={action,scene_version:s.scene_version,revision:s.revision};
    if(action==='save_draft') {
      if(edit && (edit.version!==s.scene_version || edit.revision!==s.revision)){report('This scene or its saved notes changed while you were typing. Copy your text if needed, then use Reset panel and review the current scene.');return;}
      body.prompt=promptFor(s);
    }
    noteBusy.add(s.id);noteButtons(s);
    try {
      const response=await fetch('/api/chat/'+encodeURIComponent(pid)+'/workspace/scenes/'+encodeURIComponent(s.id),{
        method:'POST',cache:'no-store',headers:{'Content-Type':'application/json','X-Shorts-Workspace':'1',Accept:'application/json'},body:JSON.stringify(body)});
      const note=await response.json();
      if(!response.ok)throw new Error(typeof note.detail==='string'?note.detail:'The workspace change could not be saved.');
      noteUpdates.set(s.id,note);
      const latest=edits.get(s.id);
      if(latest && latest.version===s.scene_version && latest.revision===s.revision)
        latest.revision=note.revision;
      if(action==='save_draft' && edits.get(s.id)===edit) {
        edits.delete(s.id);
        if(sceneId===s.id)input.value=promptFor(scene());
      }
      report('Scene '+s.index+': '+(action==='save_draft'?(note.draft?'prompt draft saved. It will be used only if you generate with it.':'saved prompt draft cleared.'):action==='approve'?'saved visual approved.':'approval removed.'));
    } catch(e) {report(e.message);}
    finally {noteBusy.delete(s.id);draw();}
  }
  function noteButtons(s){
    const ready=!!s?.scene_version && !active() && !noteBusy.has(s.id);
    $('ws-approve').disabled=!ready || (!s.approved_at && !s.can_approve);
    $('ws-approve').textContent=s?.approved_at?'Remove approval':'Approve saved scene';
    $('ws-save').disabled=!ready;
  }
  function tell(text) { $('ws-notice').textContent = text; }
  function noteTell(text) { $('ws-inspector-notice').textContent = text; }
  function href(label, path, download) { const a = create('a','ws-button',label); a.href = path; if (download) a.download = ''; return a; }
  function button(label, fn, main) { const b = create('button',main?'workspace-primary':'ws-button',label); b.type = 'button'; b.onclick = fn; return b; }
  function pausePlayers(except) {
    root.querySelectorAll('video, audio').forEach(player => { if(player!==except) player.pause(); });
  }
  root.addEventListener('play', e => pausePlayers(e.target), true);
  function playMedia(v) {
    v.play().catch(() => tell('Could not start playback. Try the player controls or download the video.'));
  }
  function scenePlaybackLabel() {
    const v=$('ws-scene-media').querySelector('video');
    $('ws-play-scene').textContent=v && !v.paused?'Pause clip':'Play clip';
  }
  function media(s, style) {
    if (s?.kind === 'video' && s.media_url) {
      const v = create('video',style);
      v.controls = true; v.playsInline = true; v.preload = 'metadata'; v.src = s.media_url;
      v.setAttribute('aria-label', s.index ? 'Scene '+s.index+' video' : 'Video preview');
      v.addEventListener('play',scenePlaybackLabel);v.addEventListener('pause',scenePlaybackLabel);v.addEventListener('ended',scenePlaybackLabel);
      v.addEventListener('error', () => { if(v.isConnected) tell('Could not play this video. Try Download or review the selected asset.'); });
      if (s.poster) v.poster = s.poster; return v;
    }
    if (s?.poster) { const i = create('img',style); i.src = s.poster; i.alt = ''; return i; }
    return create('div','ws-placeholder',s?.needs_visual ? 'No visual yet' : 'Title or text scene');
  }
  function aspect() { let [x,y] = ws().aspect || []; if (!x || !y) return 'Not set'; const gcd = (a,b) => b ? gcd(b,a%b) : a; const d = gcd(x,y); return x/d + ':' + y/d; }
  function status(s) { return s.approved_at ? ['Approved','approved'] : s.media_url ? ['Ready','ready'] : s.needs_visual ? ['Pending','pending'] : ['Text scene','text']; }
  function stageStatus() { return [!!data?.script,!!ws().voice_url,!!scenes().length,!!scenes().length && scenes().every(x => !x.needs_visual || x.media_url),!!ws().captions_url || ws().captions_enabled === false,!!data?.result?.video_url]; }
  function steps() {
    root.querySelectorAll('[data-ws-step]').forEach(b=>{
      const isCurrent=Number(b.dataset.wsStep)===(step===5?4:step);
      b.classList.toggle('is-current',isCurrent);
      b.setAttribute('aria-pressed',String(isCurrent));
    });
  }
  function selectStep(i) { step = i; draw(); }
  function setTab(value, focus) {
    tab = value;
    document.querySelectorAll('[data-wstab]').forEach(b => { if (b.closest('.workspace-tabs')) b.setAttribute('aria-pressed',String(b.dataset.wstab === tab)); });
    for (const name of ['prompt','settings','advanced']) $('ws-'+name+'-panel').hidden = name !== tab;
    if(focus && scene()) input.focus();
  }
  function selectScene(id) { sceneId=id;sound=null;clipAsset=null;noteTell('');draw(); }
  function sceneRow(s, compact) {
    const b = button('',() => { if (step !== 3) step = 3; selectScene(s.id); });
    const [word,key] = status(s);
    b.className = compact ? 'ws-scene-pick' : 'ws-summary-row';
    if (s.id === sceneId) b.classList.add('selected');
    if (compact) b.setAttribute('aria-pressed',String(s.id === sceneId));
    const image = create('span','ws-card-thumb'); if (s.poster) { const img=create('img'); img.src=s.poster; img.alt=''; image.append(img); } else image.textContent = s.needs_visual?'◇':'Aa';
    const info = create('span','ws-scene-info'); info.append(create('strong','',compact ? 'Scene '+s.index : (s.title || 'Scene '+s.index)),create('small','',range(s)));
    b.append(image,info); if (!compact) b.append(create('span','ws-summary-prompt',defaultPrompt(s) || 'No visual prompt saved'));
    const badge = create('span','ws-tag '+key,compact?(key==='approved'?'✓✓':key==='ready'?'✓':key==='pending'?'◷':'Aa'):word); badge.title=word; badge.setAttribute('aria-label',word); b.append(badge); return b;
  }
  function renderPost(path, fields) {
    const f=create('form'); f.method='post'; f.action=path; f.hidden=true;
    for(const [key,val] of Object.entries(fields)){const i=create('input'); i.type='hidden'; i.name=key; i.value=val; f.append(i);}
    document.body.append(f); f.submit();
  }
  function prepareImage() {
    const s=scene(); if(!s || active() || !s.needs_visual) return;
    if(edits.get(s.id) && edits.get(s.id).version!==s.scene_version){tell('The scene changed while you were typing. Review it before using this draft.');return;}
    const prompt=promptFor(s).trim();
    if(!prompt) { setTab('prompt',true); tell('Write a visual prompt before generating.'); return; }
    if(ws().visual_mode==='ltx_video') {
      if(!ws().video_configured)return;
      const seed=$('ws-seed').value,profile=$('ws-profile').value;
      if(!$('ws-seed').checkValidity() || (seed && !/^\d{1,10}$/.test(seed))){tell('Choose an integer seed between 0 and 4294967295 or leave it blank.');$('ws-seed').focus();return;}
      const sceneQuery = new URLSearchParams({from:'scene',project_id:pid,scene_id:s.id});
      const override = edits.get(s.id)?.text;
      try { sessionStorage.setItem('shorts-ltx-scene-draft',JSON.stringify({project_id:pid,scene_id:s.id,prompt_scope:s.prompt_scope,prompt:override,profile,seed})); }
      catch(_) { if(override!=null){tell('This browser could not carry your edits. Copy the prompt before opening AI Video.');return;} }
      location.assign('/video-generation?'+sceneQuery);return;
    }
    if(window.confirm('Generate an image for this scene using this prompt? It will replace the selected visual if one is present.'))
      renderPost(project+'/scenes/'+encodeURIComponent(s.id)+'/generate',{prompt:prompt});
  }
  function bulk() {
    if(active() || ws().visual_mode!=='images')return;
    window.shortsStudioView?.showChat();
    const box=$('box'); box.value='regenerate everything'; box.dispatchEvent(new Event('input',{bubbles:true})); box.focus();
    tell('Bulk image regeneration is prepared in Chat. Review before sending; it can replace existing scene images.');
  }
  function renderOther() {
    const out=$('ws-stage-content'); out.replaceChildren();
    if(step===0||step===3||step===1)return;
    const box=create('div','ws-stage-body'); out.append(box);
    if(step===2) box.append(...scenes().map(s=>sceneRow(s,false)),href('Manage scenes in Storyboard',project));
    if(step===4) {
      box.append(create('p','ws-muted',ws().captions_url?'The current plan has a saved subtitle track.':ws().captions_enabled===false?'Captions are off for this project.':'No linked captions are ready for this plan.'));
      if(ws().captions_url)box.append(href('Download captions',ws().captions_url,true));
      box.append(create('p','ws-muted','Format: '+aspect()+' · Narration language: '+(ws().language||'Not set')),href('Project settings in Storyboard',project),button('Render options',()=>selectStep(5),true));
    }
    if(step===5) {
      const ready=canRender();
      box.append(create('p','ws-muted',ready?'Render from the existing saved narration and visuals.':'Rendering needs the saved script, linked narration, scene visuals and enabled captions, with no active project job.'));
      const run=button('Run checks and render MP4',()=>{if(window.confirm('Render this project from the saved materials?'))renderPost(project+'/render',{quality:'standard'});},true); run.disabled=!ready;box.append(run,href('Open render settings',project));
    }
  }
  function clipFromLibrary(asset) { clipAsset=asset;sound=null;setMonitor('clip'); }
  function libraryItem(asset,label) {
    const pick=button('',()=>clipFromLibrary(asset));pick.className='ws-scene-pick';
    const thumb=create('span','ws-card-thumb');
    if(asset.poster){const img=create('img');img.src=asset.poster;img.alt='';img.loading='lazy';thumb.append(img);}else thumb.textContent=asset.kind==='video'?'▶':'▧';
    const info=create('span','ws-scene-info');info.append(create('strong','',asset.title),create('small','',label || (asset.kind==='video'?'Video clip':'Image')));
    pick.append(thumb,info);return pick;
  }
  async function loadLibrary(){
    if(libraryLoading)return;
    libraryLoading=true;libraryError='';renderList();
    try {
      const response=await fetch('/api/chat/'+encodeURIComponent(pid)+'/workspace/library',{cache:'no-store',headers:{Accept:'application/json'}});
      if(!response.ok)throw new Error('The Media Library could not be loaded.');
      library=(await response.json()).assets;
    } catch(e){libraryError=e.message;}
    finally {libraryLoading=false;if(listTab==='library')renderList();}
  }
  function renderList() {
    const out=$('ws-scenes');out.className='ws-list-'+listTab;
    if(listTab==='scenes')out.replaceChildren(...scenes().map(s=>sceneRow(s,true)));
    if(listTab==='library') {
      const projectMedia=scenes().filter(s=>s.media_url).map(s=>sceneRow(s,true));
      const recent=library?.map(asset=>libraryItem(asset));
      const note=libraryLoading?'Loading recent library media…':libraryError || (library?'No images or clips are available.':'');
      out.replaceChildren(create('p','ws-muted ws-list-caption','On this storyboard'),...projectMedia,
        ...(!projectMedia.length?[create('p','ws-muted','No visuals attached.')]:[]),create('p','ws-muted ws-list-caption','Recent Media Library'),
        ...(note.length && (!recent?.length || libraryLoading || libraryError)?[create('p','ws-muted',note)]:[]),...(recent || []),
        ...(libraryError?[button('Try again',loadLibrary)]:[]),href('Browse full Media Library ↗','/library'));
    }
    if(listTab==='history'){
      const items=(ws().history||[]).map(row=>{
        const line=create('div','ws-history-line');
        line.append(create('strong','',row.kind),create('small','ws-muted',(row.scene?'Scene '+row.scene+' · ':'')+new Date(row.time*1000).toLocaleString([], {dateStyle:'short',timeStyle:'short'})));
        if(row.asset)line.append(libraryItem(row.asset,'Review recorded asset'));
        return line;
      });
      out.replaceChildren(...(items.length?items:[create('p','ws-muted','No generation or replacement activity is recorded for this project.')]),create('p','ws-muted','Project history only; not a list of all AI Video jobs.'));
    }
    root.querySelectorAll('[data-wslist]').forEach(b=>b.setAttribute('aria-pressed',String(b.dataset.wslist===listTab)));
  }
  function setMonitor(mode) {
    if(previewTimer!==null)stopSequence();
    if(mode!==monitor)pausePlayers();
    monitor=mode;
    root.querySelectorAll('[data-wsmonitor]').forEach(b=>b.setAttribute('aria-pressed',String(b.dataset.wsmonitor===mode)));
    setFinal(true);
  }
  function toClip(s) { selectScene(s.id);setMonitor('clip'); }
  function toSound(label,link) {
    if(!link)return;
    sound={label,link};clipAsset=null;setMonitor('clip');
  }
  function seek(s){
    if(monitor!=='project' || !data?.result?.video_url){toClip(s);return;}
    selectScene(s.id);
    const v=$('ws-final-media').querySelector('video');
    if(!v)return;
    const jump=()=>{if(v.isConnected && monitor==='project')v.currentTime=Math.min(v.duration||0,s.start);};
    v.pause(); if(v.readyState>=1)jump();else v.addEventListener('loadedmetadata',jump,{once:true});
  }
  function timeline(){
    const w=ws(), end=Math.max(.001,w.duration||0,w.voice_duration||0,w.music_duration||0), rows=$('ws-tracks');
    const pct=x=>Math.max(0,Math.min(100,x/end*100))+'%';
    const tracks=[['V2','Titles',scenes().filter(s=>s.title).map(s=>({start:s.start,end:s.end,text:s.title,action:()=>seek(s)}))],
      ['V1','Scene media',scenes().map(s=>({start:s.start,end:s.end,text:'Scene '+s.index,art:s.poster,missing:s.needs_visual&&!s.media_url,action:()=>seek(s)}))],
      ['A1','Narration',w.voice_duration?[{start:0,end:w.voice_duration,text:'Saved narration · '+clock(w.voice_duration),action:()=>toSound('Saved narration',w.voice_url)}]:[]],
      ['A2','Music',w.music_duration?[{start:0,end:w.music_duration,text:'Saved music bed · '+clock(w.music_duration),action:()=>toSound('Saved music bed',w.music_url)}]:[]]];
    const ruler=create('div','ws-track-row ws-ruler');ruler.append(create('b','','Time'));
    const ticks=create('div','ws-track-lane');
    for(let i=0;i<=4;i++){const t=create('span','ws-tick',clock((w.duration||0)*i/4));t.style.left=pct((w.duration||0)*i/4);ticks.append(t);}
    ruler.append(ticks);
    const built=tracks.map(([track,name,items])=>{
      const row=create('div','ws-track-row'),head=create('span','ws-track-head');head.append(create('b','',track),create('small','',name));row.append(head);
      const lane=create('div','ws-track-lane');
      if(!items.length)lane.append(create('small','ws-track-empty','Nothing saved on this track'));
      for(const item of items){const b=button(item.text,item.action);b.className='ws-track-clip '+track.toLowerCase()+(item.missing?' missing':'');b.title=item.text;b.style.left=pct(item.start);b.style.width=pct(item.end-item.start);if(item.art){const i=create('img');i.src=item.art;i.alt='';b.prepend(i);}lane.append(b);}
      row.append(lane);return row;
    });
    rows.replaceChildren(ruler,...built);
    const sources=scenes().filter(s=>s.media_url).map(s=>button((s.kind==='video'?'▶ ':'▧ ')+'Scene '+s.index,()=>toClip(s)));
    if(w.voice_url)sources.push(button('♪ Narration',()=>toSound('Saved narration',w.voice_url)));
    if(w.music_url)sources.push(button('♫ Music bed',()=>toSound('Saved music bed',w.music_url)));
    $('ws-bin-items').replaceChildren(...(sources.length?sources:[create('p','ws-muted','No source media yet')]));
  }
  async function openNle() {
    if(editorBusy || !scenes().length)return;
    if(!window.confirm('Open the matching editing timeline? If none exists, Studio will create an editable copy from this storyboard. The original project is not replaced.'))return;
    editorBusy=true;syncTimelineButtons();
    try {
      const response=await fetch('/api/editor/from-storyboard/'+encodeURIComponent(pid),{method:'POST',headers:{'X-Shorts-Editor':'1',Accept:'application/json'}});
      const p=await response.json();
      const canon='src_'+pid.replaceAll('-','_');
      if(!response.ok || p.id!==canon)throw new Error(typeof p.detail==='string'?p.detail:'The matching editing timeline could not be opened.');
      try{sessionStorage.setItem('shorts-editor-import-note',JSON.stringify(p));}catch(_){}
      location.assign('/editor/'+encodeURIComponent(canon)+'?workspace=Timeline');
    }catch(e){tell(e.message);editorBusy=false;syncTimelineButtons();}
  }
  function syncTimelineButtons(){
    [$('ws-open-editor'),...root.querySelectorAll('[data-open-timeline]')].forEach(b=>{ b.disabled=editorBusy||!scenes().length; });
  }
  function improve(){
    const s=scene(); if(!s)return;
    const draft=promptFor(s).trim();
    if(!draft){tell('Start with the subject and setting you want.');return;}
    const suggestion=ws().visual_mode==='ltx_video'?'One continuous shot, steady movement and consistent lighting.':'Clear subject, consistent lighting and no unintended lettering.';
    if(draft.includes(suggestion))return;
    const text=(draft+(/[.!?]$/.test(draft)?' ':'. ')+suggestion).slice(0,1500);setEdit(s,text);input.value=text;input.focus();
    tell('Added framing guidance to your local prompt draft. Nothing submitted.');
  }

  function setFinal(force) {
    if(previewTimer!==null && !force)return;
    const panel=$('ws-final-media');
    if(monitor==='clip'){
      $('ws-final-download').hidden=true;
      const s=scene(),key=sound?.link||clipAsset?.media_url||s?.media_url||s?.id||'';
      if(force||finalKey!=='clip:'+key){
        finalKey='clip:'+key;
        if(sound){const a=create('audio');a.setAttribute('aria-label',sound.label);a.controls=true;a.preload='none';a.src=sound.link;panel.replaceChildren(a);}else panel.replaceChildren(media(clipAsset || s));
        $('ws-preview-label').textContent=sound?.label||(clipAsset ? clipAsset.title+' · source media, not the composed video' : '')||(s?'Source scene '+s.index+' · not the composed video':'No scene selected');
      }
      $('ws-preview-all').textContent='▷ Preview project';$('ws-preview-all').disabled=!data?.result?.video_url&&!ws().previous_export_url&&!scenes().some(s=>s.media_url);return;
    }
    const r=data?.result || {}, target=r.video_url||ws().previous_export_url||'', poster=r.thumb_url||'';
    const dl=$('ws-final-download'); dl.hidden=!r.video_url; if(r.video_url)dl.href=r.video_url;else dl.removeAttribute('href');
    const key=target+'|'+poster;
    if (force||key!==finalKey) {
      finalKey=key;
      $('ws-final-media').replaceChildren(target||poster ? media({kind:target?'video':'image',media_url:target,poster:poster}) : create('div','ws-placeholder','Final video appears here after rendering'));
      $('ws-preview-label').textContent=target?(r.video_url?'Saved final video':'Previous MP4 · render again for the edited narration'):poster?'Saved poster · no current final video':'No final render yet';
    }
    $('ws-preview-all').textContent=target?'▷ Preview all':'▷ Preview scenes';
    $('ws-preview-all').disabled=!target&&!scenes().some(s=>s.media_url);
  }
  function stopSequence() { sequence++; if(previewTimer!==null)clearTimeout(previewTimer);previewTimer=null;setFinal(true); }
  function previewAll() {
    if(previewTimer!==null){stopSequence();return;}
    if(monitor!=='project')setMonitor('project');
    $('ws-scene-media').querySelector('video')?.pause();
    const v=$('ws-final-media').querySelector('video');
    if((data?.result?.video_url||ws().previous_export_url) && v){ playMedia(v);return; }
    const list=scenes().filter(s=>s.media_url), run=++sequence;
    if(!list.length)return;
    function show(index){
      if(run!==sequence)return;
      if(index===list.length){stopSequence();return;}
      const s=list[index]; $('ws-final-media').replaceChildren(media(s));
      const v=$('ws-final-media').querySelector('video'); if(v){v.muted=true;v.play().catch(()=>{});}
      $('ws-preview-label').textContent='Scene '+s.index+' · visual only, not a composed preview';
      $('ws-preview-all').textContent='Stop preview';
      previewTimer=setTimeout(()=>show(index+1),Math.max(2000,Math.min(s.duration*1000,5000)));
    }
    show(0);
  }
  function draw() {
    if(!data)return;
    if(!scene())sceneId=scenes().find(s=>s.needs_visual)?.id||scenes()[0]?.id||'';
    steps(); const s=scene(), visual=step===3, w=ws();
    $('ws-step-number').textContent=step+1; $('ws-stage-title').textContent=stages[step];$('ws-stage-sub').textContent=descriptions[step];
    $('studio-local-mode').textContent=w.offline_requested?'Offline sources requested':'Worker readiness not checked';
    const duration=$('ws-project-duration'); duration.hidden=!w.duration;duration.textContent=w.duration?'Storyboard · '+clock(Math.round(w.duration)):'';
    $('ws-bulk').hidden=!visual||w.visual_mode!=='images'||!scenes().some(x=>x.needs_visual); $('ws-bulk').disabled=active();
    $('ws-visuals').hidden=!visual;
    $('ws-script-stage').hidden=step!==0;
    $('ws-stage-content').hidden=step===0||step===1||visual;
    root.querySelectorAll('[data-media-only]').forEach(b=>{b.hidden=!visual;});
    if(!visual)$('ws-scene-media').querySelector('video')?.pause();
    renderList();
    $('ws-prev-scene').hidden=!visual;$('ws-next-scene').hidden=!visual;
    const n=scenes().findIndex(a=>a.id===sceneId);$('ws-prev-scene').disabled=n<=0;$('ws-next-scene').disabled=n<0||n>=scenes().length-1;
    $('ws-scene-heading').textContent=s?'Scene '+s.index+': '+(s.title||s.layout.replaceAll('_',' ')):'No scene selected';
    $('ws-scene-range').textContent=s?range(s):'';
    const [word,key]=s?status(s):['','']; $('ws-scene-status').textContent=word; $('ws-scene-status').className='ws-tag '+key;
    const sceneKey=JSON.stringify([s?.id,s?.kind,s?.media_url,s?.poster,s?.scene_version]);
    if(sceneKey!==sceneMediaKey) {
      sceneMediaKey=sceneKey;
      $('ws-scene-media').replaceChildren(s?media(s):create('div','ws-placeholder','No storyboard yet'));
    }
    $('ws-play-scene').hidden=s?.kind!=='video'||!s?.media_url;scenePlaybackLabel();
    $('ws-attach-video').hidden=!s?.needs_visual||!w.video_configured;
    if(s?.needs_visual&&w.video_configured)
      $('ws-attach-video').href='/video-generation?'+new URLSearchParams({project_id:pid,scene_id:s.id})+'#ltx-existing';
    $('ws-prompt-caption').textContent=s?(s.draft!==null && s.draft!==undefined?'Project prompt draft saved · separate from the generated media.':'Save to keep this draft in the project. Clear the box and save to remove it.'):'Prepare the script and scenes first.';
    if(document.activeElement!==input || inputScene!==sceneId || !edits.has(sceneId))input.value=s?promptFor(s):'';
    inputScene=sceneId;input.disabled=!s;
    $('ws-download').hidden=!s?.media_url; if(s?.media_url)$('ws-download').href=s.media_url;else $('ws-download').removeAttribute('href');
    $('ws-replace').href=s?url(s):project; $('ws-settings-link').href=s?url(s):project;
    const video=w.visual_mode==='ltx_video';
    $('ws-ltx-controls').hidden=!video || !w.video_configured;
    const currentSettings=s&&clipSettings.get(s.id);
    $('ws-profile').value=currentSettings?.profile||(s?.duration>2.04?'vertical-10s':'vertical-preview');
    $('ws-seed').value=currentSettings?.seed||'';
    $('ws-regen').disabled=!s?.needs_visual||active()||(video&&!w.video_configured);
    $('ws-regen').textContent=video?'Generate scene video ↗':'↻ Regenerate image';
    $('ws-improve').disabled=!s; $('ws-edit-narration').disabled=!s;
    const facts=[['Media',s?.kind==='video'?'Source video':s?.kind?'Image':'Not yet selected'],['Scene duration',s?Number(s.duration).toFixed(1)+' s':'Not set'],['Aspect',aspect()],['Transition',s?.transition||'Default'],['Scene range',s?Number(s.start).toFixed(2)+' to '+Number(s.end).toFixed(2)+' s':'Not set']];
    $('ws-settings').replaceChildren(...facts.flatMap(([k,v])=>[create('dt','',k),create('dd','',v)]));
    const footer=$('ws-media-facts'); footer.replaceChildren(...facts.slice(0,3).map(([k,v])=>create('span','ws-tag',k+': '+v)));
    setTab(tab,false);renderOther();narrator.update(w,s,active(),step===1);timeline();setFinal(false);
    const look=$('ws-current-look'); if(look)look.textContent=w.video_style ? '· Current: '+w.video_style.replaceAll('-',' ') : '';
    scriptEditor.update({revision:w.script_revision,text:data.script||'',style:w.video_style||'',format:aspect(),voice:w.voice_name,busy:active(),jobId:data.job?.id});
    syncTimelineButtons();
    const next=stageOrder[stageOrder.indexOf(step)+1];
    $('ws-next').hidden=next===undefined;
    if(next!==undefined)$('ws-next').textContent=stages[next]+' →';
    noteButtons(s);
  }
  root.addEventListener('click',e=>{
    const tabButton=e.target.closest('[data-wstab]'),listButton=e.target.closest('[data-wslist]'),monitorButton=e.target.closest('[data-wsmonitor]');
    const stageButton=e.target.closest('[data-ws-step], [data-ws-jump]');
    if(stageButton)selectStep(Number(stageButton.dataset.wsStep ?? stageButton.dataset.wsJump));
    if(e.target.closest('[data-open-timeline]'))openNle();
    if(tabButton)setTab(tabButton.dataset.wstab,false);
    if(listButton){listTab=listButton.dataset.wslist;if(listTab==='library')loadLibrary();else renderList();}
    if(monitorButton)setMonitor(monitorButton.dataset.wsmonitor);
  });
  $('ws-prev-scene').onclick=()=>{const s=scenes()[scenes().findIndex(x=>x.id===sceneId)-1];if(s)selectScene(s.id);};
  $('ws-next-scene').onclick=()=>{const s=scenes()[scenes().findIndex(x=>x.id===sceneId)+1];if(s)selectScene(s.id);};
  $('ws-open-editor').onclick=openNle;$('ws-improve').onclick=improve;
  for(const id of ['ws-profile','ws-seed'])$(id).addEventListener('input',()=>{
    if(scene())clipSettings.set(sceneId,{profile:$('ws-profile').value,seed:$('ws-seed').value});
  });
  input.addEventListener('input',()=>{const s=scene();if(s)setEdit(s,input.value);});
  $('ws-play-scene').onclick=()=>{const v=$('ws-scene-media').querySelector('video');if(v) { if(v.paused)playMedia(v);else v.pause(); }};
  $('ws-preview-all').onclick=previewAll; $('ws-next').onclick=()=>{const next=stageOrder[stageOrder.indexOf(step)+1];if(next!==undefined)selectStep(next);};
  $('ws-edit-narration').onclick=editNarration;
  $('ws-regen').onclick=prepareImage; $('ws-bulk').onclick=bulk;
  $('ws-save').onclick=()=>saveNote('save_draft');
  $('ws-approve').onclick=()=>saveNote(scene()?.approved_at?'revoke':'approve');
  $('ws-reset').onclick=()=>{const s=scene();if(s && edits.has(s.id) && !window.confirm('Discard unsaved prompt changes? The project draft and media will stay as saved.'))return;
    if(s){edits.delete(s.id);clipSettings.delete(s.id);} tab='prompt'; draw();tell('Panel reset. Saved draft and media were not changed.');};
  window.shortsWorkspace = {pause:pausePlayers, update(d){
    if(d?.project?.id!==pid || !d.workspace)return;
    const key=JSON.stringify([d.workspace,d.result?.video_url,d.result?.thumb_url,d.job?.id,d.job?.status,d.queued?.length,d.script]);
    const opening=!data, previous=data?.job;
    for(const s of d.workspace.scenes || [])if(noteUpdates.get(s.id)?.revision<=s.revision)noteUpdates.delete(s.id);
    data=d;
    if(opening && !scenes().length) step=0;
    if(opening) { const wanted=new URLSearchParams(location.search).get('scene'); if(scenes().some(s=>s.id===wanted)){sceneId=wanted;step=3;} }
    if((opening && !scenes().length) || (d.job?.status==='failed' && (previous?.id!==d.job.id || previous?.status!=='failed'))){
      if(!opening)window.shortsStudioView?.showChat();
    }
    if(key!==stateKey){stateKey=key;draw();}
  }};
})();
