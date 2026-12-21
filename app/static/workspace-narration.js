// Persist only the selected scene through a queue job; preserve unsaved text across polling.
window.shortsWorkspaceNarration = function (pid, selectScene) {
  'use strict';
  const $ = id => document.getElementById('ws-narration'+(id ? '-'+id : ''));
  const panel=$(''), picker=$('scene'), field=$('text'), audio=$('audio'), play=$('play');
  const drafts=new Map(), messages=new Map();
  let selected=null, workspace={}, media='', listKey='', fieldKey='', busy=false, sending=false, pending=null, segment=null;

  function activeJob() { return ['queued','running'].includes(workspace.narration_job?.status); }
  function status(text) { $('status').textContent=text||''; }
  function state() {
    const draft=drafts.get(selected?.id), stale=draft && draft.revision!==selected?.narration_revision;
    const ownJob=workspace.narration_job?.scene_id===selected?.id ? workspace.narration_job : null;
    const awaiting=activeJob() || !!pending;
    picker.disabled=picker.options.length===0;
    field.disabled=!selected; field.readOnly=sending || awaiting;
    $('save').disabled=!selected || !draft || !draft.text.trim() || !!stale || busy || sending || awaiting;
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
      field.value=drafts.get(selected?.id)?.text ?? selected?.narration ?? '';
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
    $('voice').textContent=media ? 'Saved voice: '+(workspace.voice_name||'Narration')+' · '+workspace.voice_engine : 'No narration track has been saved yet.';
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
      const path='/api/chat/'+encodeURIComponent(pid)+'/workspace/scenes/'+encodeURIComponent(id)+'/narration';
      const resp=await fetch(path,{method:'POST',cache:'no-store',headers:{'Content-Type':'application/json','X-Shorts-Workspace':'1',Accept:'application/json'},
                                   body:JSON.stringify({revision:draft.revision,text:draft.text.trim()})});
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
  field.oninput=()=>{
    if(!selected)return;
    const old=drafts.get(selected.id);
    if(field.value.trim()===selected.narration)drafts.delete(selected.id);
    else drafts.set(selected.id,{text:field.value,revision:old?.revision||selected.narration_revision});
    messages.delete(selected.id);state();
  };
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
    syncField();syncAudio();
  }};
};
