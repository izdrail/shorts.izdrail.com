// Persist only the selected scene through a queue job; preserve unsaved text across polling.
window.shortsWorkspaceNarration = function (pid, selectScene) {
  'use strict';
  const $ = id => document.getElementById('ws-narration'+(id ? '-'+id : ''));
  const panel=$(''), picker=$('scene'), field=$('text'), audio=$('audio'), play=$('play'), model=$('model'), choice=$('choice');
  const drafts=new Map(), messages=new Map();
  let selected=null, workspace={}, media='', listKey='', fieldKey='', busy=false, sending=false, pending=null, segment=null;
  let models=[], catalogLanguage=null, catalogStatus='idle', catalogRun=0;
  const route='/api/chat/'+encodeURIComponent(pid)+'/workspace/';
  const currentVoice=()=>selected?.narration_voice||null;
  const modelRow=(engine)=>models.find(x=>x.id===engine);
  const defaultVoice=()=>workspace.voice_name || 'Project voice';
  const voiceKey=(profile)=>JSON.stringify(profile||null);
  const modelVoice=()=>model.value ? {engine:model.value,voice:choice.value} : null;
  const isVoiceAvailable=(profile)=>!profile || modelRow(profile.engine)?.voices.some(v=>v.id===profile.voice);
  function syncOptions(profile) {
    const wanted=profile?.engine||'';
    model.replaceChildren(new Option('Project default',''),...models.map(row=>new Option(row.label,row.id)));
    if(wanted && !modelRow(wanted))model.add(new Option('Saved model (unavailable)',wanted));
    model.value=wanted;
    renderVoices(profile?.voice||'');
  }
  function renderVoices(wanted) {
    const engine=model.value, row=modelRow(engine), voices=row?.voices||[];
    if(!engine){ choice.replaceChildren(new Option(defaultVoice(),'')); return; }
    choice.replaceChildren(new Option('Choose a voice',''),...voices.map(v=>new Option(v.locale ? v.id+' · '+v.locale : v.id,v.id)));
    if(wanted && !voices.some(v=>v.id===wanted))choice.add(new Option(wanted+' (unavailable)',wanted));
    choice.value=wanted;
  }
  async function loadCatalog(force=false) {
    const language=workspace.voice_language||'en';
    if(!force && catalogLanguage===language && catalogStatus!=='idle')return;
    const run=++catalogRun; catalogLanguage=language; catalogStatus='loading'; models=[];
    syncOptions(drafts.get(selected?.id)?.voice ?? currentVoice()); state();
    try {
      const resp=await fetch(route+'narration/options',{cache:'no-store',headers:{Accept:'application/json'}});
      if(!resp.ok)throw new Error('Could not load voice models.');
      const data=await resp.json();
      if(run!==catalogRun)return;
      if(data.language!==language || !Array.isArray(data.models))throw new Error('The project language changed.');
      models=data.models; catalogStatus='ready';
    } catch(error) { if(run===catalogRun)catalogStatus='error'; }
    finally {
      if(run===catalogRun){fieldKey='';syncField();}
    }
  }
  function updateDraft() {
    if(!selected)return;
    const old=drafts.get(selected.id), voice=modelVoice();
    if(field.value.trim()===selected.narration && voiceKey(voice)===voiceKey(currentVoice()))drafts.delete(selected.id);
    else drafts.set(selected.id,{text:field.value,voice,revision:old?.revision||selected.narration_revision});
    messages.delete(selected.id);state();
  }


  function activeJob() { return ['queued','running'].includes(workspace.narration_job?.status); }
  function status(text) { $('status').textContent=text||''; }
  function state() {
    const draft=drafts.get(selected?.id), stale=draft && draft.revision!==selected?.narration_revision;
    const ownJob=workspace.narration_job?.scene_id===selected?.id ? workspace.narration_job : null;
    const awaiting=activeJob() || !!pending;
    picker.disabled=picker.options.length===0;
    field.disabled=!selected; field.readOnly=sending || awaiting;
    model.disabled=!selected || sending || awaiting || (catalogStatus!=='ready' && !currentVoice());
    choice.disabled=!selected || !model.value || !modelRow(model.value) || sending || awaiting;
    $('save').disabled=!selected || !draft || !draft.text.trim() || !isVoiceAvailable(draft.voice) || !!stale || busy || sending || awaiting;
    $('retry-voices').hidden=catalogStatus!=='error';
    const voiceNote=catalogStatus==='loading'?'Loading installed voice models…':catalogStatus==='error'?'Voice list unavailable. Try Reload voices or keep the project voice.':
      model.value && !isVoiceAvailable(modelVoice()) && choice.value?'This saved voice is currently unavailable. Pick a usable voice or Project default.':
      models.some(row=>row.id==='xtts')?'Model and voice change only this scene. Saved clones are under Coqui XTTS v2 (cloned voices).':
      'Model and voice change only this scene. Clones appear when XTTS is available and the saved sample has consent.';
    $('voice-note').textContent=voiceNote;
    $('reset').hidden=!draft || sending || awaiting;
    let note=messages.get(selected?.id);
    if(sending)note='Queueing the narration edit…';
    else if(awaiting)note=ownJob?.status==='running'?'Generating the changed line. Other audio and visuals are kept.':'Narration edit queued.';
    else if(stale)note='The saved words or voice changed. Copy your edit if needed, then load the saved words.';
    else if(!note && ownJob?.status==='failed')note=ownJob.error||'Narration was not updated. The previous audio was kept.';
    else if(!note && ownJob?.status==='done')note='Narration saved. Render separately to update the MP4.';
    else if(!note && ownJob?.status==='cancelled')note='Narration edit was cancelled. The previous audio was kept.';
    else if(!note && busy)note='Wait for the active project job to finish before saving.';
    status(note);
  }
  function syncField() {
    const key=selected?.id+'|'+selected?.narration_revision;
    if(fieldKey!==key) {
      const draft=drafts.get(selected?.id);
      field.value=draft?.text ?? selected?.narration ?? '';
      syncOptions(draft ? draft.voice : currentVoice());
      fieldKey=key;
    }
    state();
  }
  function syncAudio() {
    const target=workspace.voice_url||'';
    if(media!==target) {
      audio.pause();audio.removeAttribute('src');if(target)audio.src=target;
      media=target;segment=null;
    }
    audio.hidden=!media;$('download').hidden=!media;play.hidden=!media||!selected;
    if(media)$('download').href=media;
    const saved=currentVoice();
    $('voice').textContent=media ? 'Saved scene voice: '+(saved?.voice||defaultVoice())+' · '+(saved?.engine||workspace.voice_engine)+(saved?' (scene override)':' (project default)') : 'No narration track has been saved yet.';
  }
  function finishPending(job) {
    if(!pending || job?.id!==pending.id || !['done','failed','cancelled'].includes(job.status))return;
    const id=pending.scene_id;
    if(job.status==='done') {
      drafts.delete(id);fieldKey='';messages.set(id,'Narration saved. Render separately to update the MP4.');
    } else messages.set(id,job.error||'Narration was not updated. Your edit is still in this box.');
    pending=null;
  }
  async function save(ev) {
    ev.preventDefault();
    if($('save').disabled || !selected)return;
    const id=selected.id, draft=drafts.get(id);
    sending=true;messages.delete(id);state();
    try {
      const path=route+'scenes/'+encodeURIComponent(id)+'/narration';
      const resp=await fetch(path,{method:'POST',cache:'no-store',headers:{'Content-Type':'application/json','X-Shorts-Workspace':'1',Accept:'application/json'},
                                   body:JSON.stringify({revision:draft.revision,text:draft.text.trim(),voice:draft.voice})});
      const result=await resp.json().catch(()=>({}));
      if(!resp.ok)throw new Error(typeof result.detail==='string'?result.detail:'Could not queue the narration edit. Try again.');
      if(result.status==='unchanged') { drafts.delete(id);fieldKey='';messages.set(id,'No change to save.'); }
      else { pending=result;finishPending(workspace.narration_job); }
    } catch(err) { messages.set(id,err.message); }
    finally { sending=false;syncField(); }
  }
  $('form').addEventListener('submit',save);
  $('reset').onclick=()=>{if(!selected)return;drafts.delete(selected.id);messages.delete(selected.id);fieldKey='';syncField();};
  picker.onchange=()=>selectScene(picker.value);
  field.oninput=updateDraft;
  model.onchange=()=>{renderVoices('');updateDraft();};
  choice.onchange=updateDraft;
  $('retry-voices').onclick=()=>loadCatalog(true);
  play.onclick=()=>{
    if(!selected||!media)return;
    const {start,end}=selected;
    function run(){ if(!selected||selected.start!==start||panel.hidden)return;audio.currentTime=start;segment=end;audio.play().catch(()=>status('Use the audio player controls to start playback.')); }
    if(audio.readyState>=1)run();else { audio.addEventListener('loadedmetadata',run,{once:true});audio.load(); }
  };
  audio.addEventListener('timeupdate',()=>{if(segment!==null && audio.currentTime>=segment){segment=null;audio.pause();}});
  picker.addEventListener('change',()=>{segment=null;audio.pause();});
  return {update(w,scene,active,visible) {
    workspace=w;selected=scene;busy=active;panel.hidden=!visible;
    finishPending(w.narration_job);
    if(!visible){if(!audio.paused)audio.pause();return;}
    const entries=w.scenes||[], next=JSON.stringify(entries.map(s=>[s.id,s.title,s.index]));
    if(next!==listKey){listKey=next;picker.replaceChildren(...entries.map(s=>new Option('Scene '+s.index+(s.title?' · '+s.title:''),s.id)));}
    if(scene)picker.value=scene.id;
    loadCatalog();syncField();syncAudio();
  }};
};
