import {clone,uid,clamp,duration,lookup,clipDefault,textDefault,trackDefault,snapFrame,split,edit,remove,copied,paste,timecode,maxSource,limit} from './engine.mjs';
import {E,B,VIEWS,EDIT_TOOLS,mediaPanel,assetPanel,clipPanel,effectLib,effectProps,titleLib,titleProps,audioProps,mixer,exportPanel,jobsPanel,projectsPanel,projectSettings,panel} from './views.mjs';

const $=id=>document.getElementById(id), A='/api/editor';
const getLocal=(key,fallback)=>{try{return JSON.parse(localStorage.getItem(key))??fallback;}catch{return fallback;}};
const saveLocal=(key,value)=>{try{localStorage.setItem(key,JSON.stringify(value));}catch{/* preference storage is optional */}};
const prefs=getLocal('shorts-editor-prefs',{});
let client;try{client=sessionStorage.getItem('shorts-editor-client')||uid();sessionStorage.setItem('shorts-editor-client',client);}catch{client=uid();}
const s={pid:'',rev:0,doc:null,view:'Projects',track:null,clip:null,sel:new Set(),media:[],assets:{},asset:'',mediaOffset:0,
 q:'',pq:'',fxq:'',kind:'',folder:'',channel:'scale',caps:{},projects:[],legacy:[],snapshots:{recovery:[],revisions:[]},queue:[],
 saved:'',serial:0,play:0,zoom:prefs.zoom||48,snap:prefs.snap!==false,tool:'select',layouts:prefs.layouts||{},mode:'program',
 preview:null,previewPending:null,quality:prefs.quality||'half',meters:null,clipboard:[],waves:{},preset:'YouTube Shorts',generation:null,ltx:null,auto:prefs.auto===true};
let past=[],future=[],mediaSeq=0,pollTimer,toastTimer,searchTimer,saveBusy=false,previewTimer,scrollFrame,gesture,gestureMove;
let liveAudio,analyser,voicePending=false;
const LANES=$('lanes'), PLAYER=$('player');
const pending=j=>j&&['running','queued'].includes(j.status);
const root=pid=>`${A}/projects/${encodeURIComponent(pid||s.pid)}`;
const result=(id,pid)=>`${root(pid)}/jobs/${encodeURIComponent(id)}/result`;
const dirty=()=>s.doc&&JSON.stringify(s.doc)!==s.saved;
function config(){saveLocal('shorts-editor-prefs',{zoom:s.zoom,layouts:s.layouts,snap:s.snap,auto:s.auto,quality:s.quality});}
function notify(msg,error=false){const el=$('toast');el.hidden=false;el.textContent=msg;el.classList.toggle('error',error);clearTimeout(toastTimer);toastTimer=setTimeout(()=>{el.hidden=true;},error?8000:3800);}
async function fetchJSON(path,method='GET',body){
 const form=body instanceof FormData;const headers={'Accept':'application/json'};
 if(method!=='GET')headers['X-Shorts-Editor']='1';if(body!==undefined&&!form)headers['Content-Type']='application/json';
 const resp=await fetch(path,{method,headers,credentials:'same-origin',cache:'no-store',body:body===undefined?undefined:form?body:JSON.stringify(body)});
 if(!resp.ok){const j=await resp.json().catch(()=>({}));const msg=typeof j.detail==='string'?j.detail:Array.isArray(j.detail)?j.detail.map(x=>`${x.loc?.slice(1).join('.')||'Value'}: ${x.msg}`).join('; '):`Request failed (${resp.status})`;throw Object.assign(new Error(msg),{status:resp.status});}
 return resp.json();
}
function stateNav(view){
 if(!VIEWS.includes(view))return;
 if(view!=='Projects'&&!s.doc){notify('Create or open a project first.');view='Projects';}
 const prev=s.view;s.view=view;s.folder='';if(prev==='Media'&&['Edit','Timeline','Effects','Titles','Audio'].includes(view))sourceMode('program');draw();
 if(view==='Projects')refreshProjects().catch(err);
 if(view==='Export')refreshJobs().catch(err);
}
const err=e=>notify(e.message||String(e),true);
const failure=(p)=>p.catch(err);
function afterChange(){
 s.serial++;s.play=clamp(s.play,0,duration(s.doc));
 if(s.preview&&s.preview.serial!==s.serial)PLAYER.pause();
 draw(); schedulePreview();
}
function mutate(fn){
 if(!s.doc)return false;
 const before=clone(s.doc);
 try{if(fn(s.doc)===false){s.doc=before;return false;}}
 catch(e){s.doc=before;throw e;}
 if(s.doc.tracks.length>64||s.doc.tracks.reduce((n,t)=>n+t.clips.length,0)>640||s.doc.markers.length>320||s.doc.tracks.some(t=>t.clips.some(c=>c.start+c.length>limit))){s.doc=before;throw new Error('This edit exceeds the project track, clip, marker or frame limit.');}
 if(JSON.stringify(before)===JSON.stringify(s.doc))return false;
 past.push(before);if(past.length>80)past.shift();future=[];afterChange();return true;
}
function undo(redo=false){
 const from=redo?future:past,to=redo?past:future;if(!from.length)return;
 to.push(s.doc);s.doc=from.pop();
 s.sel=new Set([...s.sel].filter(id=>lookup(s.doc,id)));
 if(!s.sel.has(s.clip))s.clip=[...s.sel].at(-1)||null;
 if(s.clip)s.track=lookup(s.doc,s.clip).t.id;
 else if(!s.doc.tracks.some(t=>t.id===s.track))s.track=null;
 afterChange();
}
function pick(id,multi=false,repaint=true){
 const h=s.doc?lookup(s.doc,id):null;
 if(!h)return;
 if(multi){if(s.sel.has(id))s.sel.delete(id);else s.sel.add(id);}
 else s.sel=new Set([id]);
 s.clip=s.sel.has(id)?id:[...s.sel].at(-1);s.track=h.t.id;
 if(repaint)draw();
}
function clearSelection(){s.sel.clear();s.clip=null;draw();}
const active=()=>s.doc?lookup(s.doc,s.clip):null;
function editable(id=s.clip){const h=s.doc&&lookup(s.doc,id);if(!h)throw new Error('Select a clip first.');if(h.t.locked)throw new Error('Unlock the track before editing the clip.');return h;}
function requireDoc(){if(!s.doc)throw new Error('Open or create a project first.');return s.doc;}
function storeInfo(a){s.assets[a.id]=a;return a;}
function disp(){
 const d=s.doc,play=d?timecode(s.play,d.fps):'00:00:00:00';
 $('display-time').textContent=s.mode==='source'?timecode(Math.max(0,Math.round((PLAYER.currentTime||0)*(d?.fps||30))),d?.fps||30):play;
 $('display-time').title=d?`Sequence end: ${timecode(duration(d),d.fps)}`:'';
 const x=s.play*(d?s.zoom/d.fps:1);
 for(const el of LANES.querySelectorAll('.playhead'))el.style.left=x+'px';
 const node=$('tl-play');if(node)node.textContent=play;
 quickState();
}
function quickState(){
 const d=s.doc, hit=active();
 const deletable=d?.tracks.some(t=>!t.locked&&t.clips.some(c=>s.sel.has(c.id)));
 const canSplit=!!(hit&&!hit.t.locked&&s.play>hit.c.start&&s.play<hit.c.start+hit.c.length);
 $('tl-add').disabled=!d;
 $('tl-split').disabled=!canSplit;
 $('tl-delete').disabled=!deletable;
 $('tl-undo').disabled=!past.length;
 $('tl-redo').disabled=!future.length;
 $('tl-export').disabled=!d||!duration(d);
 const message=d?(canSplit?'Playhead is inside the selected clip':hit?.t.locked?'Unlock the track to edit this clip':hit?'Move the playhead inside the clip to split':'Select a clip to split or delete'):'Open a project to edit its timeline';
 const note=$('tl-edit-note'); if(note.textContent!==message)note.textContent=message;
}
function status(){
 const d=s.doc;const has=!!d;const name=$('project-name');name.textContent=d?.title||'Projects';name.classList.toggle('dirty',!!dirty());
 $('save').disabled=!has||!dirty()||saveBusy;
 $('status-left').textContent=d?`${dirty()?'Unsaved edit':'Saved'} · rev ${s.rev} · ${d.width} × ${d.height} · ${d.fps} fps · ${d.sample_rate/1000} kHz`:'Choose or create a project to begin editing';
 $('status-right').textContent=s.previewPending?'Building program preview…':`${s.queue.filter(pending).length} active jobs${s.auto?' · Auto preview':''}`;
 const asset=s.assets[s.asset];const hasPreview=s.preview&&s.preview.pid===s.pid;
 $('monitor-name').textContent=s.mode==='program'?'Program monitor':'Source monitor';
 const shape=s.mode==='source'&&asset?.width?`${asset.width}/${asset.height}`:d?`${d.width}/${d.height}`:'9/16';$('picture').style.setProperty('--shape',shape);
 const note=$('frame-note');note.hidden=false;
 note.textContent=s.mode==='source' ? asset?.title||'Select a source asset' : s.previewPending ? 'Building preview from this timeline…' : !hasPreview ? 'Build a preview to play the composition' : (s.preview.serial!==s.serial||s.preview.quality!==s.quality) ? 'Earlier preview · Refresh to apply changes' : `Sequence · ${d.width} × ${d.height} · ${d.fps} fps`;
 $('preview').disabled=!has||!duration(d)||!!s.previewPending;
 $('play').textContent=PLAYER.paused?'▶':'❚❚';
}
function drawDocks(){
 const d=$('docks'), view=s.view, wide=view==='Projects'||view==='Export', lay=s.layouts[view]||{};
 d.dataset.mode=view;d.classList.toggle('wide',wide);d.classList.toggle('swapped',!!lay.swapped);d.classList.toggle('left-hidden',!wide&&!!lay.leftHidden);d.classList.toggle('right-hidden',!wide&&!!lay.rightHidden);
 for(const [k,key] of [['left','left'],['right','right']]){const el=lay[key];if(el)d.style.setProperty('--'+k,clamp(el,140,720)+'px');else d.style.removeProperty('--'+k);}
 if(lay.timeline)$('timeline').style.setProperty('--tl',clamp(lay.timeline,142,innerHeight*.60)+'px');
 else $('timeline').style.setProperty('--tl',view==='Timeline'?'min(48vh,505px)':'min(42vh,376px)');
 $('wide').hidden=!wide;
 if(view==='Projects'){$('wide').innerHTML=projectsPanel(s);$('right').innerHTML=projectSettings(s);}
 else if(view==='Export'){$('wide').innerHTML=exportPanel(s);$('right').innerHTML=jobsPanel(s);}
 else if(view==='Effects'){$('left').innerHTML=effectLib(s);$('right').innerHTML=effectProps(s);}
 else if(view==='Titles'){$('left').innerHTML=titleLib(s);$('right').innerHTML=titleProps(s);}
 else if(view==='Audio'){$('left').innerHTML=audioProps(s);$('right').innerHTML=mixer(s);}
 else {$('left').innerHTML=mediaPanel(s,view==='Media');$('right').innerHTML=view==='Media'?assetPanel(s):clipPanel(s);}
}
function draw(){
 $('workspaces').innerHTML='<span class="tagline">Workspaces</span>'+VIEWS.map(v=>B(v,'workspace',{view:v},s.view===v?'selected':'')).join('')+'<span class="layout">'+B('Layout ▾','menu',{menu:'View'})+'</span>';
 drawDocks();drawTL();status();
}
function waveSvg(peaks){
 if(!peaks||!peaks.length)return '';
 return `<svg viewBox="0 0 ${peaks.length} 52" preserveAspectRatio="none" aria-hidden="true"><path fill="none" stroke="currentColor" stroke-width=".85" d="${peaks.map((v,i)=>`M${i} ${26-Math.sqrt(v)*25}v${Math.sqrt(v)*50}`).join(' ')}"/></svg>`;
}
function waves(c){
 const a=s.assets[c.asset];if(!a?.audio)return '';
 if(s.waves[a.id]===undefined){
  s.waves[a.id]=null;
  fetchJSON(`${A}/media/${encodeURIComponent(a.id)}/waveform`).then(r=>{s.waves[a.id]=r.peaks;requestAnimationFrame(drawTLRows);}).catch(()=>{s.waves[a.id]=[];});
 }
 const w=s.waves[a.id];if(!w?.length)return '';
 const begin=clamp(Math.floor(c.source_in/s.doc.fps/a.duration*w.length),0,w.length-1);
 const end=clamp(Math.ceil((c.source_in+c.length*c.speed)/s.doc.fps/a.duration*w.length),begin+1,w.length);
 const cut=w.slice(begin,end);return waveSvg(c.reverse?cut.reverse():cut);
}
function drawTL(){
 const d=s.doc;
 const ps=s.tool;
 const tools=EDIT_TOOLS.map(([k,t,shortcut])=>B(t,'tool',{tool:k},k===ps?'selected':'',`${t} [${shortcut}]`));
 $('timeline-top').innerHTML=`<header class="panelhead"><b>▤ Timeline · Assembly 01</b><div class="tools"><span id="tl-play" class="mono">${timecode(s.play,d?.fps||30)}</span>${d?`<span class="mono">In ${timecode(d.range_in,d.fps)} · Out ${timecode(d.range_out||duration(d),d.fps)}</span>`:''}${B('＋ Track','add-track')}</div></header><div class="timeline-tools"><div class="tools">${tools.join('')}${B('Magnet','snap',{},s.snap?'selected':'','Toggle snapping')}${B('＋ Marker','marker')}</div><div class="tools">${B('−','zoom',{dy:-1},'','Zoom out')}<input type="range" data-field="zoom" min="4" max="300" step="1" value="${s.zoom}" aria-label="Timeline zoom">${B('＋','zoom',{dy:1},'','Zoom in')}${B('Fit','fit-timeline')}</div></div>`;
 LANES.classList.toggle('large',s.view==='Timeline');drawTLRows();
 $('timeline-footer').innerHTML=`<span>${d?`${timecode(duration(d),d.fps)} · ${d.tracks.length} tracks`:'Create a project to begin'}</span><span>${s.snap?'Snapping on':'Snapping off'} · ${s.zoom} px/s</span>`;
}
function drawTLRows(){
 const d=s.doc;if(!d){LANES.innerHTML='<p class="pad">Open a project to use the timeline.</p>';quickState();return;}
 const px=s.zoom/d.fps, label=218, lw=Math.max(720,LANES.clientWidth-label-15,Math.ceil((duration(d)+4*d.fps)*px),s.play*px+45);
 LANES.style.setProperty('--lane-width',Math.min(8640000,lw)+'px');
 const step=[.25,.5,1,2,4,5,10,15,30,60,120,300,600,1800].find(x=>x*s.zoom>=75)||1800;
 LANES.style.setProperty('--grid',(step*s.zoom)+'px');
 const left=LANES.scrollLeft, edge=left+LANES.clientWidth+100;
 const tickStart=Math.max(0,Math.floor(left/(step*s.zoom))-1);
 const max=Math.min(lw,edge);
 let inner='';for(let i=tickStart;i*step*s.zoom<=max;i++)inner+=`<span class="tick" style="left:${i*step*s.zoom}px">${timecode(Math.round(i*step*d.fps),d.fps).slice(step<1?3:0,step<1?undefined:-3)}</span>`;
 const markers=d.markers.filter(m=>m.frame*px>=left-120&&m.frame*px<edge).map(m=>`<button class="mark" data-act="marker-jump" data-id="${E(m.id)}" title="${E(m.name)}" style="left:${m.frame*px}px">${E(m.name)}</button>`).join('');
 const head='<span class="playhead"></span>';
 const ruler=`<div id="ruler"><span class="ruler-label">Tracks ${B('＋','add-track',{},'','Add track')}</span><div class="ruler-lane" data-ruler="1"><span class="range" style="left:${d.range_in*px}px;width:${Math.max(0,((d.range_out||duration(d))-d.range_in)*px)}px"></span>${inner}${markers}${head}</div></div>`;
 const num={audio:0,video:0,title:0,caption:0};const tcode={audio:'A',video:'V',title:'T',caption:'CC'};
 const tc={};for(const t of [...d.tracks].reverse())tc[t.id]=t.kind==='caption'?'CC':tcode[t.kind]+(++num[t.kind]);
 const trackHeight=s.view==='Timeline'?49:37; const vertical=LANES.scrollTop, height=LANES.clientHeight;
 const rows=d.tracks.map((t,index)=>{
  if((index+2)*trackHeight<vertical-trackHeight || (index-1)*trackHeight>vertical+height+trackHeight)return `<div style="height:${trackHeight}px" aria-hidden="true"></div>`;
  let id=E(t.id);const trCtl=(k,tit,label)=>B(label,'track-flag',{tid:t.id,key:k},t[k]?'selected':'',tit+' '+t.name);
  const flags=trCtl('locked','Lock','▣')+(t.kind==='audio'||t.kind==='video'?trCtl('muted','Mute','M')+trCtl('solo','Solo','S'):'')+(t.kind!=='audio'?trCtl('hidden','Hide','◉'):'');
  const label=`<div class="trackhead ${s.track===t.id?'active':''}" data-tid="${id}"><span class="id ${t.kind}">${tc[t.id]}</span>${B(t.name,'track',{tid:t.id},'name',t.name)}${flags}${B('⋯','track-menu',{tid:t.id},'','Track settings')}${t.group?`<small title="${E(t.group)}">•</small>`:''}</div>`;
  const clips=[...t.clips].sort((a,b)=>a.start-b.start).filter(c=>(c.start+c.length)*px>left-5&&c.start*px<edge).map(c=>{
   const a=s.assets[c.asset];const art=t.kind==='audio'?waves(c):a?.thumb?` style="background-image:url('${E(a.thumb)}')"`:'';
   const points=[...new Set(Object.values(c.keys).flat().map(k=>k.frame))];
   const tr=d.transitions.filter(x=>x.clip_id===c.id).map(x=>`<span class="transition" title="${E(x.kind)}" style="${x.kind==='fade-out'?'right':'left'}:0;width:${Math.max(2,x.length*px)}px">${E(x.kind)}</span>`).join('');
   return `<div class="clip ${t.kind} ${s.sel.has(c.id)?'selected':''}" role="button" tabindex="0" data-clip="${E(c.id)}" title="${E(c.name)} · ${timecode(c.start,d.fps)}" style="left:${c.start*px}px;width:${Math.max(2,c.length*px)}px"><span class="clipname">${E(c.name)}${c.effects.some(e=>e.enabled)?' · FX':''}</span>${t.kind==='audio'?`<span class="art">${art}</span>`:`<span class="art"${art}></span>`}${tr}${points.map(f=>`<span class="key-dot" style="left:${f*px}px">◆</span>`).join('')}<span class="trim l" data-edge="left"></span><span class="trim r" data-edge="right"></span></div>`;
  });
  return `<div class="trackrow">${label}<div class="lane ${t.locked?'locked':''}" data-track="${id}">${clips.join('')}${head}</div></div>`;
 });
 LANES.innerHTML=ruler+rows.join('');disp();
}
LANES.addEventListener('scroll',()=>{if(gesture||scrollFrame)return;scrollFrame=requestAnimationFrame(()=>{scrollFrame=null;drawTLRows();});},{passive:true});
async function refreshProjects(){const [p,l,z]=await Promise.all([fetchJSON(A+'/projects'),fetchJSON(A+'/legacy'),s.pid?fetchJSON(root()+'/snapshots'):Promise.resolve({recovery:[],revisions:[]})]);s.projects=p.projects;s.legacy=l.projects;s.snapshots=z;if(s.view==='Projects')drawDocks();}
async function mediaLoad(more=false){const seq=++mediaSeq, p=new URLSearchParams({q:s.q,kind:s.kind,offset:more?s.mediaOffset:0});const a=await fetchJSON(`${A}/media?${p}`);if(seq!==mediaSeq)return;
 for(const item of a.assets)storeInfo(item);s.media=more?[...s.media,...a.assets.filter(x=>!s.media.some(y=>x.id===y.id))]:a.assets;s.mediaOffset=a.next;
 if(['Media','Edit','Timeline'].includes(s.view)){const active=document.activeElement,focus=active?.dataset?.field==='asset-q',start=active?.selectionStart;if(!focus)drawDocks();else{const had=$('left').querySelector('.assets'),wrap=document.createElement('div');wrap.innerHTML=mediaPanel(s,s.view==='Media');const fresh=wrap.querySelector('.assets');if(had&&fresh)had.replaceWith(fresh);else{drawDocks();const el=$('left').querySelector('[data-field="asset-q"]');el?.focus();if(start!==null&&start!==undefined)el?.setSelectionRange(start,start);}}}drawTLRows();}
async function resolveAssets(d){const ids=[...new Set(d.tracks.flatMap(t=>t.clips.map(c=>c.asset)).filter(x=>x&&!s.assets[x]))];for(let i=0;i<ids.length;i+=12)await Promise.all(ids.slice(i,i+12).map(async id=>{try{storeInfo(await fetchJSON(`${A}/media/${encodeURIComponent(id)}`));}catch{/* the relink panel addresses offline originals */}}));}
async function openProject(id,provided,options={}){
 if(s.doc&&dirty()&&s.pid!==id&&!options.ignoreDirty){
  if(!window.confirm('Open a different project? Save a recovery snapshot of this edit first.'))return;
  await recovery();
 }
 const p=provided||await fetchJSON(root(id));
 PLAYER.pause();PLAYER.removeAttribute('src');PLAYER.load();$('still').hidden=true;clearTimeout(previewTimer);clearTimeout(pollTimer);
 const source=$('source-chat'), imported=/^src_[a-z0-9_]{4,35}$/.test(p.id);
 source.href=imported?'/chat/'+p.id.slice(4).replaceAll('_','-')+'?view=workspace':'/';
 source.textContent=imported?'Project Workspace':'Studio Home';
 s.pid=p.id;s.rev=p.revision;s.doc=p.document;s.saved=JSON.stringify(s.doc);s.serial=0;s.track=s.doc.tracks.find(t=>t.kind==='video')?.id||s.doc.tracks[0]?.id;s.clip=null;s.sel.clear();s.play=0;s.preview=null;s.previewPending=null;s.meters=null;s.queue=[];s.mode='program';s.view=options.view||'Edit';s.asset='';past=[];future=[];
 history.replaceState(null,'',`/editor/${encodeURIComponent(s.pid)}`);
 draw();
 await Promise.all([mediaLoad(),resolveAssets(s.doc),refreshJobs()]);drawTLRows();
 if(s.auto)schedulePreview();
}
async function saveProject(){
 requireDoc();if(saveBusy||!dirty())return;
 saveBusy=true;status();
 const pid=s.pid,document=clone(s.doc);const snapshot=JSON.stringify(document);
 try{const saved=await fetchJSON(root(),'PUT',{revision:s.rev,client,document});if(s.pid===pid){s.rev=saved.revision;s.saved=snapshot;status();await refreshProjects();notify('Project saved');}}
 catch(e){if(e.status===409)await recovery();throw e;}
 finally{saveBusy=false;status();}
}
async function recovery(){if(!dirty())return;await fetchJSON(root()+'/autosave','POST',{revision:s.rev,client,document:s.doc});}
setInterval(()=>{if(dirty()&&!saveBusy)recovery().catch(err);},30000);
window.addEventListener('beforeunload',event=>{if(dirty()){event.preventDefault();event.returnValue='';}});
async function refreshJobs(){
 if(!s.pid)return;const pid=s.pid,j=await fetchJSON(root()+'/jobs');if(s.pid!==pid)return;s.queue=j.jobs;
 if(s.previewPending){const r=s.queue.find(x=>x.id===s.previewPending.id);if(r&&!pending(r)){
  const old=s.previewPending;s.previewPending=null;
  if(r.status==='done'){s.preview={...old,pid};s.meters=null;fetchJSON(result(old.id,pid)+'?meters=true').then(m=>{if(s.preview?.id===old.id)s.meters=m;}).catch(()=>{});if(s.mode==='program')sourceMode('program');if(old.autoplay&&old.serial===s.serial)PLAYER.play().catch(()=>{});}
  else notify(r.error||`Preview ${r.status}`,r.status==='failed');
  if(old.serial!==s.serial)schedulePreview();
 }}
 const doneProxy=s.queue.find(x=>x.kind==='editor_proxy'&&x.status==='done'&&!s.seenProxies?.has(x.id));
 if(doneProxy){(s.seenProxies??=new Set()).add(doneProxy.id);if(!s.queue.some(j=>j.kind==='editor_proxy'&&pending(j)))mediaLoad().catch(err);}
 if(s.view==='Export')$('right').innerHTML=jobsPanel(s);
 status();clearTimeout(pollTimer);if(s.queue.some(pending))pollTimer=setTimeout(()=>refreshJobs().catch(err),1600);
}
function schedulePreview(){clearTimeout(previewTimer);if(s.auto&&s.doc&&duration(s.doc)&&!s.previewPending)previewTimer=setTimeout(()=>{if(!s.preview||s.serial!==s.preview.serial||s.quality!==s.preview.quality)requestPreview().catch(err);},1100);}
async function requestPreview(autoplay=false){
 const d=requireDoc();if(!duration(d))throw new Error('Add a clip first.');
 if(s.previewPending)return;const pid=s.pid,serial=s.serial,quality=s.quality;
 s.previewPending={id:'pending',pid,serial,quality,autoplay};status();
 try{const j=await fetchJSON(root()+'/render','POST',{document:d,preview:true,quality});if(s.pid===pid){s.previewPending.id=j.id;await refreshJobs();}}
 catch(e){if(s.pid===pid){s.previewPending=null;status();}throw e;}
}
function sourceMode(mode){
 const a=s.assets[s.asset];s.mode=mode;
 $('still').hidden=true;PLAYER.hidden=false;
 let src='';
 if(mode==='source'&&a){if(a.kind==='image'){$('still').src=a.url;$('still').hidden=false;PLAYER.hidden=true;}else src=a.url+(a.proxy?'?proxy=true':'');}
 if(mode==='program'&&s.preview)src=result(s.preview.id);
 if(PLAYER.getAttribute('src')!==src){PLAYER.pause();if(src)PLAYER.src=src;else PLAYER.removeAttribute('src');PLAYER.load();}
 if(mode==='program'&&src&&PLAYER.readyState>0)PLAYER.currentTime=s.play/s.doc.fps;
 status();disp();
}
function jump(frame,follow=false){
 if(!s.doc)return;
 s.play=clamp(Math.round(frame),0,Math.max(duration(s.doc),0));
 if(s.mode==='program'&&PLAYER.readyState>0&&s.preview){PLAYER.currentTime=clamp(s.play/s.doc.fps,0,PLAYER.duration||0);}
 if(follow){const x=s.play*s.zoom/s.doc.fps; if(x<LANES.scrollLeft||x>LANES.scrollLeft+LANES.clientWidth-200)LANES.scrollLeft=Math.max(0,x-240);}
 disp();
}
function meter(){
 if(PLAYER.paused||!analyser)return;
 if(s.meters&&s.mode==='program'){const frame=Math.floor(PLAYER.currentTime/s.meters.step);for(const m of document.querySelectorAll('[data-track-meter]'))m.value=s.meters.tracks[m.dataset.trackMeter]?.[frame]||0;}
 const out=$('master-level');if(out){const b=new Float32Array(analyser.fftSize);analyser.getFloatTimeDomainData(b);out.value=b.reduce((a,v)=>Math.max(a,Math.abs(v)),0);}
 requestAnimationFrame(meter);
}
PLAYER.addEventListener('loadedmetadata',()=>{if(s.mode==='program'&&s.doc)PLAYER.currentTime=clamp(s.play/s.doc.fps,0,PLAYER.duration||0);disp();});
PLAYER.addEventListener('timeupdate',()=>{if(s.doc&&s.mode==='program'&&!PLAYER.paused)s.play=clamp(Math.floor(PLAYER.currentTime*s.doc.fps),0,duration(s.doc));disp();});
PLAYER.addEventListener('play',()=>{status();if(!liveAudio&&globalThis.AudioContext){try{liveAudio=new AudioContext();analyser=liveAudio.createAnalyser();const src=liveAudio.createMediaElementSource(PLAYER);src.connect(analyser);analyser.connect(liveAudio.destination);}catch{/* playback still works without meters */}}liveAudio?.resume().catch(()=>{});meter();});
PLAYER.addEventListener('pause',()=>{status();const m=$('master-level');if(m)m.value=0;for(const t of document.querySelectorAll('[data-track-meter]'))t.value=0;});
PLAYER.addEventListener('error',()=>{if(PLAYER.getAttribute('src'))notify('This preview could not be played. Refresh it or check the browser codec.',true);});
async function togglePlayback(){
 if(!PLAYER.paused){PLAYER.pause();return;}
 if(s.mode==='program'&&(!s.preview||s.preview.serial!==s.serial||s.preview.quality!==s.quality))return requestPreview(true);
 if(!PLAYER.getAttribute('src'))throw new Error('No playable media selected.');
 if(PLAYER.duration&&PLAYER.currentTime>=PLAYER.duration-.01)PLAYER.currentTime=0;
 return PLAYER.play();
}
function trackFor(thing,tid){
 if(!thing)return null;const d=requireDoc();const kind=thing.kind==='image'||thing.kind==='video'?'video':thing.kind;
 const t=tid?d.tracks.find(t=>t.id===tid):d.tracks.find(t=>t.id===s.track&&!t.locked&&t.kind===kind)||d.tracks.find(t=>!t.locked&&t.kind===kind);
 if(!t||t.locked||!(t.kind===kind||thing.kind==='video'&&thing.audio&&t.kind==='audio'))return null;
 return t;
}
function insertAsset(aid,tid,at=s.play){
 const a=s.assets[aid];if(!a)throw new Error('Select a media asset first.');
 const t=trackFor(a,tid);if(!t)throw new Error('Choose an unlocked, compatible track.');
 const fp=s.doc.fps;const total=a.duration?Math.max(1,Math.floor(a.duration*fp)):3*fp;
 const isSource=s.mode==='source'&&s.asset===aid, range=isSource?s.sourceRange:null;
 const st=range?.in||0,ln=range?.out?range.out-st:total-st;
 if(ln<1)throw new Error('Set source Out after In.');
 const c={...clipDefault(),name:a.title,asset:aid,start:Math.round(at),source_in:Math.max(0,st),length:Math.min(ln,limit-at)};
 if(c.length<1)throw new Error('Timeline position outside the supported range.');
 mutate(d=>{d.assets[aid]??='';t.clips.push(c);s.track=t.id;s.clip=c.id;s.sel=new Set([c.id]);});
}
function addTitle(which='Title'){
 const text=which==='Caption'?'Subtitle text':which==='Lower third'?'Name · Location':'New title';
 mutate(d=>{
  const c={...clipDefault(),name:text,text:textDefault(text,which==='Caption'),start:s.play,length:3*d.fps,
     y:which==='Caption'?.39:which==='Lower third'?.31:0,x:which==='Lower third'?-.24:0};
  const kind=which==='Caption'?'caption':'title';let t=trackFor({kind});
  if(!t){t=trackDefault(kind,kind==='caption'?'Captions':'Titles');d.tracks.unshift(t);}
  t.clips.push(c);if(which==='Lower third')d.transitions.push({clip_id:c.id,kind:'fade-in',length:Math.round(d.fps*.3)});
  s.sel=new Set([c.id]);s.track=t.id;s.clip=c.id;s.view='Titles';
 });
}
function addFx(fx,forceId,trackId){
 const kind=s.caps.effects?.[fx];if(!kind)return;
 mutate(d=>{
  const h=trackId?null:editable(forceId);const t=trackId?d.tracks.find(t=>t.id===trackId):h.t;
  const x=trackId?t:h.c;
  if(!x||t.locked)throw new Error('Unlock the track first.');
  const aud=s.caps.audio_effects.includes(fx);
  if(t.kind==='audio'&&!aud||trackId&&!aud||aud&&x.text)throw new Error('That effect does not apply to the selection.');
  if(x.effects.length>=(trackId?8:12))throw new Error('Effect stack is full.');
  x.effects.push({kind:fx,value:kind[2],enabled:true,colour:'#00FF00'});
 });
}
function transition(kind,id=s.clip){
 mutate(d=>{
  const {c,t}=editable(id);if(t.kind==='audio')throw new Error('Use audio fades on audio tracks.');
  d.transitions=d.transitions.filter(tr=>!(tr.clip_id===id&& (tr.kind==='fade-out')===(kind==='fade-out')));
  const prior=t.clips.filter(x=>x.start<c.start&&x.start+x.length>c.start).at(-1);
  if(kind==='push'&&!prior)throw new Error('Overlap the previous clip on this track before applying a push.');
  const over=prior?prior.start+prior.length-c.start:c.length;
  d.transitions.push({clip_id:id,kind,length:Math.max(1,Math.min(c.length,over,Math.round(d.fps/2)))});
 });
}
function splitCurrent(){if(!s.clip)throw new Error('Select a clip first.');let made;
 if(mutate(d=>{made=split(d,s.clip,s.play);return !!made;})){pick(made);notify('Clip split');}else notify('Put the playhead inside an unlocked clip.');}
function copyCurrent(cut=false){s.clipboard=copied(requireDoc(),s.sel);if(!s.clipboard.length)throw new Error('Select one or more clips first.');if(cut)mutate(d=>remove(d,s.sel));notify(`${s.clipboard.length} clip${s.clipboard.length===1?'':'s'} copied`);}
function pasteCurrent(dup=false){
 const d=requireDoc();const b=dup?copied(d,s.sel):s.clipboard;
 const at=dup&&b.length?Math.max(...b.map(x=>x.clip.start+x.clip.length)):s.play;
 if(!b.length)throw new Error('Copy a clip first.');
 mutate(d=>{const ident=paste(d,b,at);if(!ident.length)return false;s.sel=new Set(ident);s.clip=ident.at(-1);return true;});
}
function range(edge){
 const d=requireDoc(); const a=s.assets[s.asset];
 if(s.mode==='source'&&a?.duration){const f=Math.round(PLAYER.currentTime*d.fps);s.sourceRange??={in:0,out:0};
  if(edge==='in'){s.sourceRange.in=f;if(s.sourceRange.out<=f)s.sourceRange.out=0;}else if(f>s.sourceRange.in)s.sourceRange.out=f;else throw new Error('Set Out after In.');
  notify(`Source ${edge} at ${timecode(f,d.fps)}`);return;
 }
 mutate(d=>{if(edge==='out'){if(s.play<=d.range_in)throw new Error('Set Out after In.');d.range_out=s.play;}
  else{d.range_in=s.play;if(d.range_out<=s.play)d.range_out=0;}});
}
function fxTarget(d,track){if(track){const t=d.tracks.find(x=>x.id===s.track);if(!t||t.locked)throw new Error('Select an unlocked track.');return t;}return editable().c;}
function zoom(delta){s.zoom=clamp(Math.round(s.zoom*(delta>0?1.30:.77)),4,300);config();drawTL();}
function keyRemove(frame){mutate(()=>{const c=editable().c;c.keys[s.channel]=(c.keys[s.channel]||[]).filter(x=>x.frame!==frame);});}
function setProjectFPS(d,fps){
 if(fps===d.fps)return;
 const f=x=>Math.round(x*fps/d.fps);
 for(const t of d.tracks)for(const c of t.clips){c.start=f(c.start);c.length=Math.max(1,f(c.length));c.source_in=f(c.source_in);c.fade_in=Math.min(c.length,f(c.fade_in));c.fade_out=Math.min(c.length,f(c.fade_out));
  for(const [k,keys] of Object.entries(c.keys))c.keys[k]=[...new Map(keys.map(x=>{const frame=Math.min(c.length-1,f(x.frame));return [frame,{...x,frame}];})).values()];}
 d.range_in=f(d.range_in);d.range_out=d.range_out?Math.max(d.range_in+1,f(d.range_out)):0;d.markers.forEach(m=>{m.frame=f(m.frame);});
 for(const tr of d.transitions)tr.length=Math.max(1,Math.min(600,lookup(d,tr.clip_id).c.length,f(tr.length)));
 d.fps=fps;
}
function changed(e){
 const el=e.target,k=el.dataset.field;if(!k)return;
 const v=el.type==='checkbox'?el.checked:el.type==='number'||el.type==='range'?(el.value===''?null:Number(el.value)):el.value;
 if(typeof v==='number'&&!el.checkValidity()){err(new Error('Choose a value inside the allowed range.'));drawDocks();return;}
 if(k==='zoom'){s.zoom=v;config();drawTL();return;}
 if(k==='channel'){s.channel=v;drawDocks();return;}
 if(k==='folder'){s.folder=v;drawDocks();return;}
 if(k==='track-fx'){if(v)addFx(v,null,el.dataset.tid);return;}
 if(k.endsWith('-q'))return;
 const d=requireDoc();
 try{mutate(()=>{
  if(k.startsWith('project.')){
   const field=k.split('.')[1];if(v===null||v==='')throw new Error('Enter a valid project value.');
   if(field==='fps')setProjectFPS(d,Number(v));else d[field]=field==='sample_rate'?Number(v):v;return;
  }
  if(k.startsWith('export.')){
   const key=k.split('.')[1];
   if(key==='name'&&!/^[A-Za-z0-9][A-Za-z0-9 _.-]{0,89}$/.test(v))throw new Error('Use letters, digits, spaces, underscores, dots or hyphens for the output name.');
   if(key==='width'||key==='height'){const other=key==='width'?'height':'width';d.export[other]=v===null?null:d.export[other]??d[other];}
   d.export[key]=(key==='fps'?(v?Number(v):null):v);
   if(key==='container'){d.export.video_codec=v==='webm'?'vp9':'h264';d.export.audio_codec=v==='webm'?'opus':'aac';}
   s.preset='Custom';return;
  }
  if(k==='master-gain'){d.master_gain=v;return;}
  if(k==='asset-folder'){d.assets[el.dataset.aid]=v;return;}
  if(k.startsWith('track.')){const t=d.tracks.find(t=>t.id===el.dataset.tid);if(!t||t.locked)throw new Error('Unlock the track first.');t[k.split('.')[1]]=v;return;}
  if(k.startsWith('fx-')){const x=fxTarget(d,el.dataset.track==='1');x.effects[Number(el.dataset.i)][k==='fx-value'?'value':'colour']=v;return;}
  const {c,t}=editable();
  if(k.startsWith('clip.')){
   const field=k.slice(5);if(v===null||v==='')throw new Error('Enter a clip value.');
   const changedEnd=(field==='length'||field==='start')&&(field==='length'?c.start+v:v+c.length)>limit;
   if(changedEnd)throw new Error('Clip extends past the project limit.');
   if(field==='length'){
    const cap=maxSource(c,s.assets,d.fps);const wanted=c.source_in+v*c.speed;if(wanted>cap&&c.asset&&s.assets[c.asset]?.kind!=='image')throw new Error('Length exceeds the source.');
    if(v!==c.length)edit(d,{id:c.id,mode:'trim',delta:v-c.length,media:s.assets});return;
   }
   if(field==='start'||field==='source_in'||field==='speed'){
    const avail=maxSource(c,s.assets,d.fps);
    const source=field==='source_in'?v:c.source_in,speed=field==='speed'?v:c.speed;
    if(field!=='start'&&source+c.length*speed>avail&&c.asset&&s.assets[c.asset]?.kind!=='image')throw new Error('The trim or speed would read past the source. Shorten the clip first.');
   }
   c[field]=v;return;
  }
  if(k.startsWith('text.')){if(k==='text.text'&&!v.trim())throw new Error('Enter title or caption text.');c.text[k.slice(5)]=v;if(k==='text.text')c.name=v.trim().slice(0,120);return;}
  if(k.startsWith('key-')){
   const group=c.keys[s.channel]||[],idx=group.findIndex(x=>x.frame===Number(el.dataset.old));if(idx===-1)return false;
   if(v===null)throw new Error('Enter a keyframe value.');
   if(k==='key-frame'&&group.some((x,i)=>i!==idx&&x.frame===v))throw new Error('A keyframe already exists at that frame.');group[idx][k.slice(4)]=v;return;
  }
  if(k==='transition-length')d.transitions.find(x=>x.clip_id===c.id&&x.kind===el.dataset.kind).length=v;
 });}catch(error){err(error);drawDocks();}
}
function dialog(title,body){
 $('dialog-body').innerHTML=`<header class="dlg-head"><h2>${E(title)}</h2>${B('×','close',{},'','Close dialog')}</header><div class="dlg-main">${body}</div>`;
 if(!$('dialog').open)$('dialog').showModal();
}
const close=()=>{if($('dialog').open)$('dialog').close();};
const button=(act,label)=>B(label,act);
const menuRows={File:[['New project','new','Ctrl+N'],['Open a project','workspace','Ctrl+O','Projects'],['Save','save','Ctrl+S'],['Download JSON','download-project',''],['Export settings','workspace','','Export']],
 Edit:[['Undo','undo','Ctrl+Z'],['Redo','redo','Ctrl+Shift+Z'],['Cut','cut','Ctrl+X'],['Copy','copy','Ctrl+C'],['Paste','paste','Ctrl+V'],['Duplicate clips','duplicate','Ctrl+D'],['Delete selected','delete','Delete']],
 View:[['Switch dock sides','swap',''],['Toggle bin dock','hide-left',''],['Toggle inspector dock','hide-right',''],['Restore default layout','reset-layout',''],['Fullscreen monitor','fullscreen',''],['Set toolbar & playback','menu','','Settings']],
 Project:[['Project settings','workspace','','Projects'],['New project','new',''],['Save a copy','save-copy',''],['Generators','generators','']],
 Timeline:[['Add track','add-track',''],['Split at playhead','split','S'],['Select all unlocked clips','select-all','Ctrl+A'],['Set In','in','I'],['Set Out','out','O'],['Add marker','marker','M'],['Fit timeline','fit-timeline','']],
 };
function menu(name){
 if(name==='Settings'){dialog('Workspace settings',`<label><span class="tools"><input type="checkbox" data-setting="auto" ${s.auto?'checked':''}> Refresh program preview automatically after edits</span></label><p>The preview is an actual encode. Long edits are faster to assemble with automatic refresh off.</p>${B('Restore this layout','reset-layout')}<p>Drag the dividers, or focus one and use the arrow keys.</p><label><span class="tools"><input type="checkbox" data-setting="compact" ${document.body.classList.contains('compact-toolbar')?'checked':''}> Compact timeline toolbar</span></label>`);return;}
 if(name==='Help'){dialog('Editor shortcuts','<p>Space plays, Left and Right step by one frame. In and Out define the export range. Select clips with Shift or Ctrl to move them together.</p>'+EDIT_TOOLS.map(([,t,k])=>`<p><kbd>${k}</kbd> · ${E(t)}</p>`).join('')+'<p>Delete removes selected unlocked clips. Project edits are independent from Chat and classic storyboard projects.</p>');return;}
 dialog(name,(menuRows[name]||[]).map(([label,act,key,v])=>`<button class="menu-item" data-act="${E(act)}" ${v?`data-${act==='menu'?'menu':'view'}="${E(v)}"`:''}><span>${E(label)}</span><kbd>${E(key)}</kbd></button>`).join(''));
}
function projectForm(){dialog('New project',`<form data-form="new" class="dlg-main"><label>Project name <input name="title" required maxlength="120" value="Untitled edit"></label><label>Canvas <select name="shape"><option value="portrait">Portrait · 1080 × 1920</option><option value="landscape">Landscape · 1920 × 1080</option><option value="square">Square · 1080 × 1080</option></select></label><label>Timebase <select name="fps"><option>24</option><option>25</option><option selected>30</option><option>50</option><option>60</option></select></label><button type="submit" class="primary">Create project</button></form>`);}
function trackForm(t){
 if(t)dialog('Track settings',`<form class="dlg-main" data-form="track" data-tid="${E(t.id)}"><label>Name<input name="name" value="${E(t.name)}" required maxlength="120"></label><label>Group (blank to unlink)<input name="group" maxlength="40" value="${E(t.group)}"></label><div class="tools"><button class="primary">Save track</button>${B('Move up','track-order',{tid:t.id,dir:-1})}${B('Move down','track-order',{tid:t.id,dir:1})}${B('Remove track','remove-track',{tid:t.id},'warn')}</div></form>`);
 else dialog('Add a track',`<form class="dlg-main" data-form="track"><label>Name<input name="name" value="New track" required maxlength="120"></label><label>Type<select name="kind"><option value="video">Video</option><option value="audio">Audio</option><option value="title">Title</option><option value="caption">Caption</option></select></label><label>Group (optional)<input name="group" maxlength="40"></label><button class="primary">Add track</button></form>`);
}
function generatorDialog(){
 requireDoc();const a=s.assets[s.asset],selected=active()?.c;const aid=(selected&&s.assets[selected.asset]?.audio)?selected.asset:a?.audio?a.id:'';
 dialog('Generators',`<p>Generated assets appear in the media bin. Existing clips are not changed. Edit suggestions use your goal and timeline structure, not media contents.</p>
 <form class="dlg-main" data-form="generate"><label>Tool <select name="kind"><option value="image">Generate still image</option><option value="voice">Generate narration · default female Piper voice</option><option value="script">Write a script</option>${aid?'<option value="captions">Transcribe selected source</option>':''}${s.caps.llm?'<option value="advice">Suggest timeline edits</option>':''}${s.caps.ltx?'<option value="video">Generate local LTX video</option>':''}</select></label><input type="hidden" name="asset" value="${E(aid)}"><label>Prompt or exact narration<textarea name="prompt" maxlength="4000"></textarea></label><label>Video profile<select name="profile"><option value="vertical-preview">Vertical preview</option><option value="vertical-10s">Vertical 10 seconds</option></select></label><button type="submit" class="primary">Start generation</button></form>
 <div id="gen-status" class="block" aria-live="polite"></div><video id="ltx-preview" class="ltx-preview" controls playsinline disableremoteplayback hidden></video><div class="tools" id="gen-actions"></div>
 ${!s.caps.ltx?'<p>Local video generation is not enabled on this server.</p>':''}${B('New narration on timeline','new-narration')}${B('Open job history','workspace',{view:'Export'})}`);
 if(s.ltx)pollLtx().catch(err);
 else if(s.generation)pollGeneration(s.generation.pid,s.generation.id).catch(err);
}
function narrationDialog(replace=false,text=''){
 const d=requireDoc(),h=replace?editable():null;
 if(h&&(h.t.kind!=='audio'||!h.c.narration))throw new Error('Select a scene narration clip first.');
 if(voicePending)throw new Error('Wait for the current narration job to finish.');
 const at=h?h.c.start:s.play;
 const note=h?'Replaces the selected audio in its current slot. Position, length, gain and fades stay the same. The new voice starts with fresh source trim and playback settings. If it does not fit, the old clip stays unchanged.':'Adds a new clip on the Narration track at the playhead. Move the playhead to an empty slot if needed.';
 dialog(h?'Edit scene narration':'New scene narration',`<p class="mono">${timecode(at,d.fps)}</p><p>${note}</p>
 <form class="dlg-main" data-form="narration" data-clip="${E(h?.c.id||'')}" data-at="${at}">
 <label>Narration text<textarea name="text" rows="6" maxlength="20000" required>${E(h?.c.narration||text)}</textarea></label>
 <button type="submit" class="primary">${h?'Regenerate this scene':'Generate and add to timeline'}</button>
 <div data-narration-status aria-live="polite"></div></form>`);
}
async function submitNarration(form,text){
 const d=requireDoc(),pid=s.pid,fps=d.fps,id=form.dataset.clip,h=id?editable(id):null,at=Number(form.dataset.at);
 if(!text)throw new Error('Enter the narration text.');
 if(voicePending)throw new Error('Wait for the current narration job to finish.');
 const track=h?.t||d.tracks.find(t=>t.kind==='audio'&&t.name==='Narration');
 if(track?.locked)throw new Error('Unlock the Narration track first.');
 if(!h&&track?.clips.some(c=>c.start<=at&&c.start+c.length>at))throw new Error('Move the playhead to an empty part of the Narration track.');
 const limitAt=Math.min(limit,...(track?.clips.filter(c=>c.start>at).map(c=>c.start)||[]));
 if(!h&&limitAt<=at)throw new Error('There is no room at the playhead.');
 const fingerprint=h?JSON.stringify(h.c):null,oldTrack=track?.id;
 const lead=h?clamp(Math.round(((h.c.narration_lead||0)-h.c.source_in)/h.c.speed),0,h.c.length-1):0;
 const status=form.querySelector('[data-narration-status]');
 voicePending=true;
 try{
  status.textContent='Queuing voice generation…';
  let j=await fetchJSON(root(pid)+'/generate','POST',{kind:'scene_voice',text,fps,length:h?h.c.length:limitAt-at,lead,keep_length:!!h});
  while(pending(j)){
   status.textContent=j.status==='queued'?'Waiting for the voice engine…':'Generating this narration…';
   await new Promise(resolve=>setTimeout(resolve,1400));
   j=await fetchJSON(`${root(pid)}/jobs/${encodeURIComponent(j.id)}`);
  }
  if(j.status!=='done')throw new Error(j.error||`Narration ${j.status}`);
  const x=await fetchJSON(result(j.id,pid));
  if(s.pid!==pid||s.doc?.fps!==fps)throw new Error('Project changed. The generated audio is in the media bin, but was not applied.');
  storeInfo(x.asset);
  mutate(doc=>{
   if(id){
    const current=lookup(doc,id);
    if(!current||current.t.id!==oldTrack||current.t.locked||JSON.stringify(current.c)!==fingerprint)
     throw new Error('The narration clip changed. The generated audio is in the bin, but was not applied.');
    Object.assign(current.c,{asset:x.asset.id,narration:x.narration,narration_lead:x.lead,source_in:0,speed:1,reverse:false});
   }else{
    let t=oldTrack?doc.tracks.find(t=>t.id===oldTrack):doc.tracks.find(t=>t.kind==='audio'&&t.name==='Narration');
    if(oldTrack&&!t||t?.locked||t?.clips.some(c=>c.start<at+x.length&&c.start+c.length>at))
     throw new Error('That narration slot changed. The generated audio is in the bin, but was not applied.');
    if(!t){t=trackDefault('audio','Narration');doc.tracks.push(t);}
    const c={...clipDefault(),name:'New scene narration',asset:x.asset.id,narration:x.narration,narration_lead:x.lead,start:at,length:x.length};
    t.clips.push(c);s.sel=new Set([c.id]);s.clip=c.id;s.track=t.id;
   }
   doc.assets[x.asset.id]='Generated scene narration';
  });
  if(form.isConnected)close();
  await mediaLoad();await refreshJobs();
  notify(id?'Scene narration regenerated. Save to keep this edit.':'Narration added. Save to keep this edit.');
 }catch(e){status.textContent=e.message;throw e;}
 finally{voicePending=false;}
}
function genDraw(text,actions=''){const z=$('gen-status'),a=$('gen-actions');if(z)z.textContent=text;if(a)a.innerHTML=actions;}
async function pollGeneration(pid,id){
 const j=await fetchJSON(`${root(pid)}/jobs/${encodeURIComponent(id)}`);
 genDraw(`${j.stage||j.status} · ${Math.round((j.progress||0)*100)}%${j.error?' · '+j.error:''}`,pending(j)?B('Cancel','cancel-job',{job:id}):j.status==='done'?B('Use result','generation-result',{job:id},'primary'):'');
 if(pending(j)&&s.generation?.id===id&&$('dialog').open&&$('gen-status'))setTimeout(()=>pollGeneration(pid,id).catch(err),1700);
}
const ltbase=()=>`/api/video-generation/jobs/${encodeURIComponent(s.ltx?.id||'')}`;
async function pollLtx(){
 const id=s.ltx?.id;if(!id)return;const j=await fetchJSON(ltbase());
 if(s.ltx?.id!==id)return;const isActive=['running','queued'].includes(j.status);s.ltx.active=isActive;
 genDraw(`LTX · ${j.stage||j.status}${j.error?' · '+j.error:''}`,isActive?B('Cancel','ltx-cancel'):j.status==='succeeded'?B('Add to media bin','ltx-import',{},'primary'):'');
 if(j.status==='succeeded'&&$('ltx-preview')){const v=$('ltx-preview');v.hidden=false;if(!v.getAttribute('src'))v.src=ltbase()+'/result';}
 if(isActive&&$('dialog').open&&$('gen-status'))setTimeout(()=>pollLtx().catch(err),2100);
}
async function useResult(job){
 const x=await fetchJSON(result(job));
 if(x.asset){storeInfo(x.asset);s.asset=x.asset.id;mutate(d=>{d.assets[x.asset.id]='Generated';});close();stateNav('Media');await mediaLoad();notify('Generated asset added to the bin');}
 else if(x.tips){dialog('Edit suggestions',`<p>Review these suggestions against the actual media before editing. No changes were applied.</p><ol>${x.tips.map(t=>`<li>${E(t)}</li>`).join('')}</ol>`);}
 else if(x.text){dialog(x.title||'Generated script',`<label>Review the script <textarea id="script-copy">${E(x.text)}</textarea></label><div class="tools">${B('Copy script','copy-script')}${B('Generate narration','script-voice',{},'primary')}</div>`);}
 else if(x.clips){mutate(d=>{let t=d.tracks.find(t=>t.kind==='caption'&&!t.locked);if(!t){t=trackDefault('caption','Captions');d.tracks.unshift(t);}t.clips.push(...x.clips.map(c=>({...c,id:uid()})));});close();stateNav('Titles');notify(`Added ${x.clips.length} editable caption cues`);}
}
async function submitForm(event){
 const form=event.target,k=form.dataset.form;if(!k)return;
 event.preventDefault();const f=new FormData(form);const but=form.querySelector('[type=submit],button:not([type=button])');if(but)but.disabled=true;
 try{
  if(k==='new'){if(dirty()){await recovery();}const x=await fetchJSON(A+'/projects','POST',{title:f.get('title'),shape:f.get('shape'),fps:Number(f.get('fps'))});close();await openProject(x.id,x,{ignoreDirty:true});}
  if(k==='track'){const tid=form.dataset.tid;
   mutate(d=>{let t=tid?d.tracks.find(t=>t.id===tid):null;if(!t){t=trackDefault(f.get('kind'),f.get('name'));d.tracks.unshift(t);}if(t.locked)throw new Error('Unlock the track first.');t.name=f.get('name');t.group=f.get('group')||'';s.track=t.id;});close();}
  if(k==='narration')await submitNarration(form,f.get('text')?.trim());
  if(k==='generate'){
   const d=requireDoc(), kind=f.get('kind'),text=f.get('prompt')?.trim()||'';if(!text&&kind!=='captions')throw new Error('Enter a prompt or narration text.');
   if(kind==='video'){
    if(s.ltx?.active)throw new Error('One LTX job is already active in this workspace.');
    const j=await fetchJSON('/api/video-generation/jobs','POST',{prompt:text,profile:f.get('profile'),audio:false,request_id:uid()});
    if(!/^[a-f0-9]{32}$/.test(j.id))throw new Error('The LTX engine returned an invalid job ID.');
    s.ltx={id:j.id,active:true};if($('ltx-preview')){$('ltx-preview').hidden=true;$('ltx-preview').removeAttribute('src');}
    await pollLtx();
   }else{
    const a=f.get('asset')||null,position=active()?.c.asset===a?active().c.start:s.play;
    const j=await fetchJSON(root()+'/generate','POST',{kind,text,asset:a,fps:d.fps,at:position,...(kind==='advice'?{document:d}:{})});
    s.generation={pid:s.pid,id:j.id};await refreshJobs();await pollGeneration(s.pid,j.id);
   }
  }
 }catch(e){err(e);}finally{if(but)but.disabled=false;}
}
function dlJson(doc){const url=URL.createObjectURL(new Blob([JSON.stringify(doc,null,2)],{type:'application/json'}));const a=document.createElement('a');a.href=url;a.download=(doc.title.replace(/[^A-Za-z0-9 _.-]/g,'').trim()||'shorts-edit')+'.shorts.json';a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);}
async function makeCopy(doc,title=doc.title+' (copy)'){
 const next=clone(doc);next.title=title.slice(0,120);const p=await fetchJSON(A+'/projects/import','POST',next);close();await openProject(p.id,p,{ignoreDirty:true});notify('Saved as a new editor project');
}
async function snapshot(which,id,restore){
 const d=await fetchJSON(`${root()}/snapshots/${encodeURIComponent(which)}/${encodeURIComponent(id)}`);
 if(restore){if(dirty())await recovery();return makeCopy(d,`${d.title} (recovered)`);}
 dialog('Review snapshot',`<b>${E(d.title)}</b><p>${d.width} × ${d.height} · ${d.fps} fps · ${d.tracks.length} tracks · ${timecode(duration(d),d.fps)}</p>`+
  d.tracks.map(t=>`<details><summary>${E(t.name)} · ${t.clips.length} clips</summary>${t.clips.map(c=>`<p>${timecode(c.start,d.fps)} · ${E(c.name)}</p>`).join('')}</details>`).join('')+B('Restore as copy','restore',{which,id},'primary'));
}
function markDialog(m){const d=requireDoc();dialog(m?'Edit marker':'Add marker',`<form class="dlg-main" data-form="marker" data-id="${E(m?.id||'')}"><label>Marker name<input name="name" value="${E(m?.name||'Marker')}" maxlength="120" required></label><label>Frame<input type="number" name="frame" min="0" max="864000" step="1" value="${m?.frame??s.play}" required></label><div class="tools"><button class="primary">Save marker</button>${m?B('Delete marker','delete-marker',{id:m.id}):''}</div></form>`);}
async function filePicked(el){
 const picked=[...el.files];const which=el.id;el.value='';if(!picked.length)return;
 if(which==='asset-file'){
  requireDoc();
  const errors=[];const fresh=[];
  for(const f of picked){const b=new FormData();b.append('file',f);try{fresh.push(storeInfo(await fetchJSON(A+'/media','POST',b)));}catch(e){errors.push(`${f.name}: ${e.message}`);}}
  if(fresh.length){mutate(d=>fresh.forEach(x=>{d.assets[x.id]='Imported';}));s.asset=fresh.at(-1).id;s.folder='';await mediaLoad();draw();}
  if(errors.length)notify(errors.join(' · '),true);else notify(`Imported ${fresh.length} ${fresh.length===1?'asset':'assets'}`);
 }else if(which==='project-file'){
  if(picked[0].size>4*1024**2)throw new Error('Project document exceeds 4 MiB.');
  if(dirty())await recovery();
  const d=JSON.parse(await picked[0].text());const p=await fetchJSON(A+'/projects/import','POST',d);
  await openProject(p.id,p,{ignoreDirty:true});
 }else if(which==='srt-file'){
  const d=requireDoc();if(picked[0].size>400000)throw new Error('Subtitle file is too large.');
  const {clips}=await fetchJSON(A+'/subtitles/parse','POST',{srt:await picked[0].text(),fps:d.fps});
  mutate(d=>{let t=d.tracks.find(x=>x.kind==='caption'&&!x.locked);if(!t){t=trackDefault('caption','Captions');d.tracks.unshift(t);}t.clips.push(...clips);});notify(`Imported ${clips.length} subtitle cues`);
 }
}
const keepDialog=new Set(['close','menu','new','track-menu','add-track','marker','marker-edit','generators','snapshot','ltx-cancel','ltx-import','cancel-job','generation-result','copy-script','script-voice','track-order','remove-track','delete-marker']);
async function act(k,data={}){
 hideCtx();if($('dialog').open&&!keepDialog.has(k))close();
 switch(k){
  case 'close':return close();
  case 'menu':return menu(data.menu);
  case 'new':return projectForm();
  case 'workspace':return stateNav(data.view);
  case 'open':return openProject(data.pid);
  case 'save':return saveProject();
  case 'load-project':return $('project-file').click();
  case 'download-project':return dlJson(requireDoc());
  case 'save-copy':if(dirty())await recovery();return makeCopy(requireDoc());
  case 'import-legacy':{
   if(dirty())await recovery();const p=await fetchJSON(`${A}/legacy/${encodeURIComponent(data.pid)}${data.convert==='1'?'/storyboard':''}`,'POST',{});await openProject(p.id,p,{ignoreDirty:true});
   if(p.warnings?.length)dialog('Storyboard imported',`<p>The original Shorts project was not changed.</p><ul>${p.warnings.map(x=>`<li>${E(x)}</li>`).join('')}</ul>`);return;}
  case 'snapshot':return snapshot(data.which,data.id,false);
  case 'restore':return snapshot(data.which,data.id,true);
  case 'quick-add':{
   requireDoc();const a=s.assets[s.asset];const insert=a&&trackFor(a)?B('Insert selected asset at playhead','place-asset',{aid:a.id},'primary'):'';
   return dialog('Add to timeline','<p>Choose a library asset or upload a file. Titles go at the playhead; a new track starts empty.</p><div class="tools timeline-add-choices">'+insert+B('Browse media','workspace',{view:'Media'})+B('Upload media','upload')+B('Add title','new-title')+B('Add track','add-track')+'</div>');}
  case 'upload':requireDoc();return $('asset-file').click();
  case 'load-srt':requireDoc();return $('srt-file').click();
  case 'export-srt':await saveProject();location.assign(root()+'/captions.srt');return;
  case 'asset-filter':s.kind=data.kind;return mediaLoad();
  case 'media-more':return mediaLoad(true);
  case 'select-asset':s.asset=data.aid;s.sourceRange=null;if(s.view==='Media'||s.mode==='source')sourceMode('source');drawDocks();return;
  case 'place-asset':return insertAsset(data.aid);
  case 'relink':{
   const {c,t}=editable(),a=s.assets[data.aid];
   if(!c.asset||!a||!trackFor(a,t.id))throw new Error('Choose an asset suitable for the selected clip.');
   if(a.duration&&Math.round(a.duration*s.doc.fps)+1<c.source_in+c.length*c.speed)throw new Error('The replacement is shorter than the current source range.');
   return mutate(d=>{c.asset=a.id;d.assets[a.id]??='';});}
  case 'proxy':{
   const j=await fetchJSON(root()+'/proxy/'+encodeURIComponent(data.aid),'POST',{});await refreshJobs();notify(`Proxy ${j.status}`);return;}
  case 'folder':{
   const a=s.assets[s.asset];if(!a)throw new Error('Select an asset to assign to a folder.');const name=window.prompt('Folder name',s.doc.assets[a.id]||'B-roll');if(name!==null)mutate(d=>{d.assets[a.id]=name.trim().slice(0,100);s.folder='';});return;}
  case 'monitor':return sourceMode(data.mode);
  case 'play':return togglePlayback();
  case 'preview':sourceMode('program');return requestPreview();
  case 'step':{
   const d=requireDoc();PLAYER.pause();if(s.mode==='source'&&PLAYER.getAttribute('src')){PLAYER.currentTime=clamp(PLAYER.currentTime+Number(data.step)/d.fps,0,PLAYER.duration||0);disp();}else jump(s.play+Number(data.step),true);return;}
  case 'in':case 'out':return range(k);
  case 'fullscreen':return document.fullscreenElement?document.exitFullscreen():$('picture').requestFullscreen();
  case 'guides':$('guides').hidden=!$('guides').hidden;return;
  case 'tool':s.tool=data.tool;drawTL();return;
  case 'zoom':return zoom(Number(data.dy));
  case 'fit-timeline':s.zoom=clamp(Math.floor(Math.max(200,LANES.clientWidth-240)/Math.max(1,duration(requireDoc())/s.doc.fps)),4,300);LANES.scrollLeft=0;config();drawTL();return;
  case 'snap':s.snap=!s.snap;config();drawTL();return;
  case 'undo':return undo();case 'redo':return undo(true);
  case 'split':return splitCurrent();case 'copy':return copyCurrent();case 'cut':return copyCurrent(true);
  case 'paste':return pasteCurrent();case 'duplicate':return pasteCurrent(true);
  case 'delete':return mutate(d=>{const done=remove(d,s.sel);s.sel.clear();s.clip=null;return done;});
  case 'select-all':s.sel=new Set(requireDoc().tracks.filter(t=>!t.locked).flatMap(t=>t.clips.map(c=>c.id)));s.clip=[...s.sel].at(-1);draw();return;
  case 'select-clip':pick(data.id);jump(active()?.c.start||0,true);return;
  case 'marker':return markDialog();
  case 'marker-edit':return markDialog(requireDoc().markers.find(x=>x.id===data.id));
  case 'marker-jump':{const m=requireDoc().markers.find(x=>x.id===data.id);if(m)jump(m.frame,true);return;}
  case 'delete-marker':mutate(d=>{d.markers=d.markers.filter(x=>x.id!==data.id);});close();return;
  case 'add-track':requireDoc();return trackForm();
  case 'track':s.track=data.tid;s.clip=null;s.sel.clear();draw();return;
  case 'track-menu':{const t=requireDoc().tracks.find(t=>t.id===data.tid);if(t)trackForm(t);return;}
  case 'track-order':return mutate(d=>{const i=d.tracks.findIndex(t=>t.id===data.tid),j=clamp(i+Number(data.dir),0,d.tracks.length-1);if(i===j||i<0)return false;if(d.tracks[i].locked||d.tracks[j].locked)throw new Error('Unlock both tracks before reordering.');[d.tracks[i],d.tracks[j]]=[d.tracks[j],d.tracks[i]];});
  case 'track-flag':return mutate(d=>{const t=d.tracks.find(t=>t.id===data.tid);if(!t||!['locked','hidden','muted','solo'].includes(data.key))return false;if(t.locked&&data.key!=='locked')throw new Error('Unlock the track first.');t[data.key]=!t[data.key];});
  case 'remove-track':{
   const t=requireDoc().tracks.find(x=>x.id===data.tid);if(!t)return;
   if(t.locked)throw new Error('Unlock the track before removing it.');if(t.clips.length&&!window.confirm(`Remove ${t.name} and ${t.clips.length} clips? This can be undone.`))return;
   mutate(d=>{remove(d,new Set(t.clips.map(c=>c.id)));d.tracks=d.tracks.filter(x=>x.id!==t.id);if(s.track===t.id)s.track=null;});close();return;}
  case 'add-fx':return addFx(data.fx);
  case 'toggle-fx':case 'move-fx':case 'delete-fx':return mutate(d=>{const x=fxTarget(d,data.track==='1'),i=Number(data.i);if(!x.effects[i])return false;
   if(k==='delete-fx')x.effects.splice(i,1);else if(k==='toggle-fx')x.effects[i].enabled=!x.effects[i].enabled;
   else{const j=clamp(i+Number(data.step),0,x.effects.length-1);[x.effects[i],x.effects[j]]=[x.effects[j],x.effects[i]];}});
  case 'add-transition':return transition(data.transition);
  case 'transition-remove':return mutate(d=>{const {c}=editable();d.transitions=d.transitions.filter(x=>x.clip_id!==c.id||x.kind!==data.kind);});
  case 'key-add':return mutate(()=>{const {c,t}=editable();const ch=s.channel;if(t.kind==='audio'&&ch!=='gain'||c.text&&ch==='gain')throw new Error('Choose a property that applies to this clip.');
   const frame=clamp(s.play-c.start,0,c.length-1),keys=c.keys[ch]||[];if(keys.some(x=>x.frame===frame))throw new Error('A key exists at the playhead. Change its value below.');if(keys.length>=40)throw new Error('Keyframe limit reached.');c.keys[ch]=[...keys,{frame,value:Number(data.value),ease:'linear'}];});
  case 'key-jump':{
   const c=editable().c,step=Number(data.step),at=s.play-c.start;
   const f=step<0?Math.max(0,...(c.keys[s.channel]||[]).map(x=>x.frame).filter(x=>x<at)):Math.min(c.length-1,...(c.keys[s.channel]||[]).map(x=>x.frame).filter(x=>x>at));jump(c.start+f,true);drawDocks();return;}
  case 'key-remove':return keyRemove(Number(data.frame));
  case 'new-title':requireDoc();return addTitle(data.kind);
  case 'text-bg':return mutate(()=>{editable().c.text.background=null;});
  case 'preset':{
   if(data.name==='Custom'){s.preset='Custom';drawDocks();return;}
   const landscape=data.name==='YouTube landscape';
   s.preset=data.name;return mutate(d=>{d.export={...d.export,container:'mp4',video_codec:'h264',audio_codec:'aac',video_kbps:12000,audio_kbps:192,width:landscape?1920:1080,height:landscape?1080:1920,fps:30};});}
  case 'export':{
   const d=requireDoc();if(!duration(d))throw new Error('Add a clip before exporting.');
   const j=await fetchJSON(root()+'/render','POST',{document:d,options:d.export});await refreshJobs();notify(`Render ${j.status}`);return;}
  case 'refresh-jobs':return refreshJobs();
  case 'remove-job':if(window.confirm('Remove this job and its saved output? Source media and the edit stay intact.')){await fetchJSON(root()+'/jobs/'+encodeURIComponent(data.job),'DELETE');await refreshJobs();}return;
  case 'cancel-job':{
   await fetchJSON(`${root()}/jobs/${encodeURIComponent(data.job)}/cancel`,'POST',{});await refreshJobs();if($('gen-status'))genDraw('Cancellation requested');return;}
  case 'generators':return generatorDialog();
  case 'new-narration':return narrationDialog();
  case 'edit-narration':return narrationDialog(true);
  case 'generation-result':return useResult(data.job);
  case 'copy-script':return navigator.clipboard.writeText($('script-copy').value).then(()=>notify('Script copied'));
  case 'script-voice':{
   const d=requireDoc();const j=await fetchJSON(root()+'/generate','POST',{kind:'voice',text:$('script-copy').value,fps:d.fps});s.generation={pid:s.pid,id:j.id};s.ltx=null;generatorDialog();await refreshJobs();return;}
  case 'ltx-cancel':await fetchJSON(ltbase()+'/cancel','POST',{});return pollLtx();
  case 'ltx-import':{
   const r=await fetchJSON(ltbase()+'/import','POST',{title:'LTX generated clip'});const a=storeInfo(await fetchJSON(`${A}/media/${encodeURIComponent(r.id)}`));s.asset=a.id;mutate(d=>{d.assets[a.id]='Generated';});s.ltx=null;await mediaLoad();close();stateNav('Media');notify('Generated video added to the bin');return;}
  case 'swap':case 'hide-left':case 'hide-right':case 'reset-layout':{
   const l=s.layouts[s.view]??={};if(k==='reset-layout')delete s.layouts[s.view];
   else if(k==='swap'){const original=[l.leftHidden,l.rightHidden];l.swapped=!l.swapped;l.leftHidden=original[1];l.rightHidden=original[0];}
   else{const tag=k==='hide-left'?'leftHidden':'rightHidden';l[tag]=!l[tag];}config();draw();return;}
 }
}
function hideCtx(){$('context').hidden=true;}
function ctxMenu(event,html){const c=$('context');c.innerHTML=html;c.hidden=false;const r=c.getBoundingClientRect();c.style.left=Math.min(event.clientX,innerWidth-r.width-3)+'px';c.style.top=Math.min(event.clientY,innerHeight-r.height-3)+'px';c.querySelector('button')?.focus();}
function gFrame(event,lane){return Math.max(0,Math.round((event.clientX-lane.getBoundingClientRect().left)*s.doc.fps/s.zoom));}
function onPointerDown(e){
 if(!s.doc||e.button!==0||e.target.closest('button'))return;
 const lane=e.target.closest('[data-track],[data-ruler]');if(!lane)return;
 const tile=e.target.closest('[data-clip]'),id=tile?.dataset.clip;
 if(!id){
  PLAYER.pause();jump(gFrame(e,lane));
  if(lane.hasAttribute('data-ruler')){gesture={ruler:true};return;}
  if(!e.shiftKey)clearSelection();
  return;
 }
 e.preventDefault();LANES.focus({preventScroll:true});
 const {c,t}=lookup(s.doc,id);
 if(e.shiftKey||e.metaKey||e.ctrlKey){pick(id,true);return;}
 if(!s.sel.has(id))pick(id,false,false);else{s.clip=id;s.track=t.id;}
 if(s.tool==='blade'){
  if(t.locked){notify('Unlock the track first.');return;}jump(gFrame(e,lane));splitCurrent();return;
 }
 if(t.locked){draw();return;}
 let edge=e.target.dataset.edge;
 const mode=s.tool==='select'?(edge?'trim':'move'):s.tool;
 if(!edge)edge=mode==='roll'||mode==='ripple'?'right':undefined;
 gesture={id,t:t.id,start:c.start,length:c.length,startX:e.clientX,mode,edge,scroll:LANES.scrollLeft,active:false};
}
function onPointerMove(e){
 if(!gesture||!s.doc)return;
 const g=gesture;
 if(g.ruler){const ruler=LANES.querySelector('.ruler-lane');if(ruler)jump(gFrame(e,ruler));return;}
 if(Math.abs(e.clientX-g.startX)<4&&!g.active)return;
 g.active=true;
 const px=s.zoom/s.doc.fps;
 let dx=Math.round((e.clientX-g.startX+LANES.scrollLeft-g.scroll)/px);
 if(s.snap&&!e.altKey&&['move','trim','roll','ripple'].includes(g.mode)){
  const origin=g.start+(g.edge==='right'?g.length:0),ex=new Set(s.sel);ex.add(g.id);
  dx=snapFrame(origin+dx,s.doc,ex,s.play,Math.max(1,Math.ceil(7/px)))-origin;
 }
 const lane=(g.mode==='move'?document.elementFromPoint(e.clientX,e.clientY)?.closest('[data-track]'):null)||LANES.querySelector(`[data-track="${g.t}"]`);
 gestureMove={delta:dx,target:lane?.dataset.track||g.t};
 LANES.querySelector('.ghost-gesture')?.remove();
 if(!lane)return;
 const ghost=document.createElement('span');ghost.className='ghost-gesture';
 const left=g.start+(g.mode==='move'||g.mode==='slide'||g.edge==='left'&&g.mode!=='ripple'?dx:0);
 const ln=Math.max(1,g.length+(g.edge==='left'?-dx:g.edge==='right'?dx:0));
 ghost.style.left=Math.max(0,left*px)+'px';ghost.style.width=(g.mode==='move'||g.mode==='slip'||g.mode==='slide'?g.length:ln)*px+'px';lane.append(ghost);
}
function onPointerUp(e){
 if(!gesture)return;
 const g=gesture,m=gestureMove;gesture=null;gestureMove=null;LANES.querySelector('.ghost-gesture')?.remove();if(g.ruler)return;
 if(g.active&&m){
  const changed=mutate(d=>edit(d,{id:g.id,mode:g.mode,delta:m.delta,edge:g.edge,target:m.target,ids:s.sel,media:s.assets}));
  if(!changed)notify('That edit has no room or requires unlocked adjoining clips.');else {const hit=lookup(s.doc,g.id);if(hit)s.track=hit.t.id;}
 }
 draw();
}
LANES.addEventListener('pointerdown',onPointerDown);document.addEventListener('pointermove',onPointerMove);document.addEventListener('pointerup',onPointerUp);
document.addEventListener('pointercancel',()=>{gesture=null;gestureMove=null;LANES.querySelector('.ghost-gesture')?.remove();});
LANES.addEventListener('contextmenu',e=>{
 if(!s.doc)return;e.preventDefault();const id=e.target.closest('[data-clip]')?.dataset.clip;
 if(id){if(!s.sel.has(id))pick(id);return ctxMenu(e,[['Split at playhead','split'],['Copy','copy'],['Cut','cut'],['Duplicate','duplicate'],['Delete','delete']].map(([title,act])=>B(title,act)).join(''));}
 const marker=e.target.closest('.mark')?.dataset.id;if(marker)return ctxMenu(e,B('Edit marker','marker-edit',{id:marker})+B('Delete marker','delete-marker',{id:marker}));
 const tid=e.target.closest('[data-tid]')?.dataset.tid;if(tid)return ctxMenu(e,B('Track settings','track-menu',{tid}));
 const lane=e.target.closest('[data-track],[data-ruler]');if(lane)jump(gFrame(e,lane));return ctxMenu(e,B('Paste at playhead','paste')+B('Add marker','marker')+B('Add track','add-track'));
});
let drag=null;
document.addEventListener('dragstart',e=>{const origin=e.target.closest('[draggable="true"][data-act]');if(!origin)return;
 const d=origin.dataset;drag=d.aid?{kind:'asset',value:d.aid}:d.fx?{kind:'fx',value:d.fx}:d.transition?{kind:'transition',value:d.transition}:null;
 if(drag){e.dataTransfer.setData('application/x-shorts-editor',JSON.stringify(drag));e.dataTransfer.effectAllowed='copy';}});
function clearDrag(){for(const el of LANES.querySelectorAll('.allow'))el.classList.remove('allow');}
document.addEventListener('dragend',()=>{drag=null;clearDrag();});
LANES.addEventListener('dragover',e=>{
 if(!s.doc||!drag)return;const lane=e.target.closest('[data-track]'),clip=e.target.closest('[data-clip]');
 if((drag.kind==='asset'&&lane&&trackFor(s.assets[drag.value],lane.dataset.track))||(drag.kind!=='asset'&&clip)){e.preventDefault();e.dataTransfer.dropEffect='copy';clearDrag();lane?.classList.add('allow');}
});
LANES.addEventListener('dragleave',e=>{if(!LANES.contains(e.relatedTarget))clearDrag();});
LANES.addEventListener('drop',e=>{
 if(!drag)return;e.preventDefault();clearDrag();const src=drag;drag=null;
 const lane=e.target.closest('[data-track]'),c=e.target.closest('[data-clip]');
 try{
  if(src.kind==='asset'&&lane){let at=gFrame(e,lane);if(s.snap)at=snapFrame(at,s.doc,new Set(),s.play,Math.ceil(7*s.doc.fps/s.zoom));insertAsset(src.value,lane.dataset.track,at);}
  if(src.kind==='fx'&&c){pick(c.dataset.clip,false,false);addFx(src.value,c.dataset.clip);}
  if(src.kind==='transition'&&c){pick(c.dataset.clip,false,false);transition(src.value,c.dataset.clip);}
 }catch(e){err(e);}
});
function key(event){
 if(event.defaultPrevented)return;
 const target=event.target,inText=target?.matches?.('input,textarea,select,[contenteditable]'), cmd=event.ctrlKey||event.metaKey,k=event.key.toLowerCase();
 if(k==='escape'){hideCtx();return;}
 if($('dialog').open)return;
 if(inText&&!(cmd&&k==='s'))return;
 let action,data={};
 if(cmd){
  const map={n:'new',o:'workspace',s:'save',a:'select-all',c:'copy',x:'cut',v:'paste',d:'duplicate',z:event.shiftKey?'redo':'undo',y:'redo'};action=map[k];if(k==='o')data.view='Projects';
 }else {
  const tool=EDIT_TOOLS.find(x=>x[2].toLowerCase()===k);
  if(tool){action='tool';data.tool=tool[0];}
  else if((k===' '||k==='enter')&&target?.closest?.('[data-clip]')){pick(target.closest('[data-clip]').dataset.clip,event.shiftKey);event.preventDefault();return;}
  else if(k===' '&&!target?.matches?.('button'))action='play';
  else if(k==='arrowleft'||k==='arrowright'){action='step';data.step=(k==='arrowleft'?-1:1)*(event.shiftKey?10:1);}
  else if((k==='home'||k==='end')&&s.doc){jump(k==='home'?0:duration(s.doc),true);event.preventDefault();return;}
  else if(k==='delete'||k==='backspace')action='delete';
  else if(k==='i'||k==='o')action=k==='i'?'in':'out';
  else if(k==='s')action='split';else if(k==='m')action='marker';
 }
 if(!action||!s.doc&&!['new','workspace'].includes(action))return;
 event.preventDefault();failure(act(action,data));
}
function resizer(which){
 const sep=$(`resize-${which}`);let held=null;
 const get=()=>which==='timeline'?$('timeline').getBoundingClientRect().height:$(which).getBoundingClientRect().width;
 function apply(value){const l=s.layouts[s.view]??={};l[which]=Math.round(clamp(value,which==='timeline'?142:140,which==='timeline'?innerHeight*.60:720));
  if(which==='timeline')$('timeline').style.setProperty('--tl',l[which]+'px');else $('docks').style.setProperty('--'+which,l[which]+'px');}
 sep.addEventListener('pointerdown',e=>{if(e.button!==0)return;sep.setPointerCapture(e.pointerId);held={x:e.clientX,y:e.clientY,base:get()};e.preventDefault();});
 sep.addEventListener('pointermove',e=>{if(!held)return;const swap=s.layouts[s.view]?.swapped;
  apply(held.base+(which==='timeline'?held.y-e.clientY:(e.clientX-held.x)*(which==='left'&&!swap||which==='right'&&swap?1:-1)));});
 function done(){if(!held)return;held=null;config();drawTLRows();}
 sep.addEventListener('pointerup',done);sep.addEventListener('pointercancel',done);
 sep.addEventListener('keydown',e=>{if(!['ArrowLeft','ArrowRight','ArrowUp','ArrowDown'].includes(e.key))return;e.preventDefault();e.stopPropagation();apply(get()+(['ArrowUp','ArrowRight'].includes(e.key)?14:-14));config();drawTLRows();});
}
for(const r of ['left','right','timeline'])resizer(r);
document.body.classList.toggle('compact-toolbar',!!getLocal('shorts-editor-compact',false));
document.addEventListener('click',e=>{const b=e.target.closest('[data-act]');if(b&&!b.disabled){e.preventDefault();failure(act(b.dataset.act,b.dataset));}
 else if(!e.target.closest('#context'))hideCtx();});
document.addEventListener('submit',event=>{
 const f=event.target;if(f.dataset.form==='marker'){
  event.preventDefault();try{const p=new FormData(f);mutate(d=>{const m={id:f.dataset.id||uid(),frame:Number(p.get('frame')),name:p.get('name')};const old=d.markers.findIndex(x=>x.id===m.id);if(old>=0)d.markers[old]=m;else d.markers.push(m);});close();}catch(e){err(e);}return;
 }
 failure(submitForm(event));
});
document.addEventListener('change',e=>{
 const el=e.target;
 if(el.type==='file'){failure(filePicked(el));return;}
 if(el.id==='preview-quality'){s.quality=el.value;config();status();schedulePreview();return;}
 if(el.id==='fit'){$('picture').style.setProperty('--scale',el.value);return;}
 if(el.dataset.setting==='auto'){s.auto=el.checked;config();schedulePreview();status();return;}
 if(el.dataset.setting==='compact'){document.body.classList.toggle('compact-toolbar',el.checked);saveLocal('shorts-editor-compact',el.checked);return;}
 try{changed(e);}catch(error){err(error);}
});
document.addEventListener('input',e=>{
 const el=e.target,k=el.dataset.field;
 if(k==='asset-q'){s.q=el.value;clearTimeout(searchTimer);searchTimer=setTimeout(()=>mediaLoad().catch(err),225);}
 if(k==='fx-q'||k==='project-q'){
  if(k==='fx-q')s.fxq=el.value;else s.pq=el.value;
  const start=el.selectionStart;drawDocks();const elem=document.querySelector(`[data-field="${k}"]`);elem?.focus();elem?.setSelectionRange(start,start);
 }
});
document.addEventListener('keydown',key);
window.addEventListener('resize',()=>{if(!scrollFrame)scrollFrame=requestAnimationFrame(()=>{scrollFrame=null;drawTLRows();});});
async function init(){
 $('preview-quality').value=s.quality;draw();const [caps]=await Promise.all([fetchJSON(`${A}/capabilities`),refreshProjects()]);s.caps=caps;
 if(document.body.dataset.project){
  const params=new URLSearchParams(location.search),tab=params.get('workspace');
  await openProject(document.body.dataset.project,undefined,{view:VIEWS.includes(tab)?tab:'Edit'});
  try{
   const note=JSON.parse(sessionStorage.getItem('shorts-editor-import-note'));
   if(note?.id===s.pid){sessionStorage.removeItem('shorts-editor-import-note');if(note.warnings?.length)notify(note.warnings.join(' '),true);}
  }catch{/* optional cross-page notice */}
  if(params.get('preview')==='1'&&!s.auto&&duration(s.doc))failure(requestPreview(false));
 }
 else draw();
}
failure(init());
