import {duration,lookup,timecode,evaluate} from './engine.mjs';
export const E=s=>String(s??'').replace(/[&<>"']/g,x=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[x]));
const D=(data)=>Object.entries(data).map(([k,v])=>` data-${k}="${E(v)}"`).join('');
export const B=(label,act,data={},cls='',tip='')=>`<button type="button" data-act="${E(act)}"${D(data)} class="${cls}"${tip?` title="${E(tip)}" aria-label="${E(tip)}"`:''}>${E(label)}</button>`;
const I=(field,value,opts={})=>`<input data-field="${E(field)}"${D(opts.data||{})} value="${E(value)}" type="${opts.type||'text'}"${opts.min!==undefined?` min="${opts.min}" max="${opts.max}" step="${opts.step||1}"`:''}${opts.checked?' checked':''}${opts.extra||''}>`;
export const sel=(field,value,entries,data={})=>`<select data-field="${E(field)}"${D(data)}>${entries.map(x=>{const [v,t]=Array.isArray(x)?x:[x,x];return `<option value="${E(v)}"${String(v)===String(value)?' selected':''}>${E(t)}</option>`;}).join('')}</select>`;
const row=(label,control)=>`<label class="prop"><span>${E(label)}</span>${control}</label>`;
const section=(name,act='')=>`<div class="section">${E(name)}${act}</div>`;
const tools=(...html)=>`<div class="tools">${html.join('')}</div>`;
const pad=(content)=>`<div class="pad">${content}</div>`;
const pill=(name,c='')=>`<span class="pill ${c}">${E(name)}</span>`;
const split=(...el)=>`<div class="props2">${el.join('')}</div>`;
const banner=(title,content,kind='')=>`<div class="${kind?'snapshot '+kind:'pad'}"><b>${E(title)}</b><p>${E(content)}</p></div>`;
export const panel=(label,body,ctl='',foot='')=>`<header class="panelhead"><b>${E(label)}</b>${ctl}</header><div class="panelbody">${body}</div>${foot?`<div class="footnote">${foot}</div>`:''}`;
export const VIEWS=['Edit','Timeline','Media','Effects','Titles','Audio','Export','Projects'];
export const EDIT_TOOLS=[['select','↖ Select','V'],['blade','✂ Blade','B'],['ripple','Ripple','R'],['roll','Roll','N'],['slip','Slip','Y'],['slide','Slide','U']];
const TYPE=[['','All'],['video','Video'],['image','Images'],['audio','Audio'],['generated','Generated']];
const TYPES={video:'Video',audio:'Audio',title:'Title',caption:'Caption'};
const fmt=(n)=>new Intl.DateTimeFormat(undefined,{dateStyle:'medium',timeStyle:'short'}).format(n*1000);
const fnum=(field,number,min,max,step=1,data={})=>I(field,number,{type:'number',min,max,step,data});
const check=(field,value,data={})=>I(field,'1',{type:'checkbox',checked:!!value,data});
const friendly=x=>x.replace(/\b\w/g,c=>c.toUpperCase());
const frameVal=(f,d)=>`<span class="mono">${timecode(f,d.fps)}</span>`;
const playInfo=(a,fps)=>a?.duration?timecode(Math.round(a.duration*fps),fps):'Still';
const renderOrigin=(a)=>`${friendly(a.kind)}${a.width?' · '+a.width+'×'+a.height:''}${a.source?.startsWith('ai-')?' · AI':''}`;
export function mediaPanel(s,grid=false){
 const d=s.doc, a0=s.asset;
 const bar=`<div class="block">${I('asset-q',s.q,{extra:' placeholder="Search project media" aria-label="Search project media" class="search"'})}${tools(...TYPE.map(([k,v])=>B(v,'asset-filter',{kind:k},k===s.kind?'selected':'')))}</div>`;
 const folders=d?Object.entries(d.assets).filter(([,v])=>v).map(([,v])=>v):[];
 const filter=grid?`<div class="block">${sel('folder',s.folder,[['','All library'],['*','In this project'],...new Set(folders)])}${B('New bin folder','folder',{},'','Assign a folder to the selected asset')}</div>`:'';
 const list=s.media.filter(a=>!s.folder||s.folder==='*'&&a.id in d.assets||d.assets[a.id]===s.folder);
 const cards=list.map(a=>`<button type="button" class="asset ${a0===a.id?'selected':''}" draggable="true" data-act="select-asset" data-aid="${E(a.id)}" title="${E(a.title)}">${a.thumb?`<img src="${E(a.thumb)}" loading="lazy" alt="" draggable="false">`:'<span class="stub" aria-hidden="true">♫</span>'}<span><b>${E(a.title)}</b><small>${E(renderOrigin(a))} · ${E(playInfo(a,d?.fps||30))}</small></span></button>`).join('');
 return panel(grid?'Media library':'Project bin',bar+filter+(list.length?`<div class="assets ${grid?'grid':''}">${cards}</div>`:pad('<p>No media matches. Import or generate an asset to start.</p>'))+(s.media.length>=64?pad(B('Load more','media-more')):''),tools(B('＋ Import','upload',{},grid?'primary':''),B(grid?'List':'Grid','workspace',{view:grid?'Edit':'Media'})),`${list.length} shown · Drag assets to the sequence`);
}
export function assetPanel(s){
 const a=s.assets[s.asset];
 if(!a)return panel('Asset details',pad('<p>Select an asset for frame rate, format, proxies and relinking.</p>'));
 const d=s.doc;
 return panel('Asset details',section(a.title,pill(a.source?.startsWith('ai-')?'GENERATED':friendly(a.kind)))+row('Format',pill(renderOrigin(a)))+row('Duration',pill(playInfo(a,d.fps)))+row('Source codec',pill(a.codec))+row('Source FPS',pill(a.fps||'—'))+row('Bin folder',I('asset-folder',d.assets[a.id]||'',{data:{aid:a.id},extra:' maxlength="100"'}))+section('Media management')+row('Proxy status',pill(a.proxy?'Ready':'Original',a.proxy?'good':''))+pad(tools(B('Preview source','monitor',{mode:'source'}),B('Add to timeline','place-asset',{aid:a.id},'primary'),a.kind==='video'?B(a.proxy?'Rebuild proxy':'Make proxy','proxy',{aid:a.id}):'',B('Relink selected clip','relink',{aid:a.id}))), '', 'Source assets stay separate from timeline edits');
}
export function clipPanel(s){
 const d=s.doc,hit=lookup(d,s.clip);
 if(!hit)return panel('Inspector',pad('<p>Select a clip to inspect its position, trim points and effects.</p>'),B('Add title','new-title'));
 const {c,t}=hit, fp=d.fps;
 const core=section(c.name,pill(t.locked?'LOCKED':friendly(t.kind)))+
  row('Name',I('clip.name',c.name,{extra:' maxlength="120"'}))+row('Timeline in',fnum('clip.start',c.start,0,864000))+
  row('Source in (frames)',fnum('clip.source_in',c.source_in,0,864000))+row('Duration (frames)',fnum('clip.length',c.length,1,864000))+
  row('Timeline out',frameVal(c.start+c.length,d))+row('Playback speed',fnum('clip.speed',c.speed,.25,4,.05))+
  row('Reverse',check('clip.reverse',c.reverse))+row('Mute source audio',check('clip.silent',c.silent));
 const transform=section('Transform')+split(...[['X', 'x',-2,2,.01],['Y','y',-2,2,.01],['Scale','scale',.05,4,.01],['Rotation','rotation',-360,360,1],['Opacity','opacity',0,1,.01]].map(([n,k,l,h,i])=>row(n,fnum('clip.'+k,c[k],l,h,i))));
 return panel('Inspector',(c.narration?section('Scene narration')+pad(tools(B('Edit & regenerate','edit-narration'))):'')+core+(t.kind==='audio'?'':transform)+section('Applied effects',pill(c.effects.filter(x=>x.enabled).length))+pad(tools(B('Effects','workspace',{view:'Effects'}),B('Split at playhead','split'),B('Relink media','workspace',{view:'Media'}))), '', 'Positions and lengths use sequence frames');
}
export const TRANSITIONS=['dissolve','fade-in','fade-out','wipe','slide','push','zoom'];
function effectSection(s,c,track=false){
 const filter=Object.entries(s.caps.effects||{});
 const list=c.effects.map((e,i)=>section(friendly(e.kind),tools(B(e.enabled?'On':'Off','toggle-fx',{i,track:track?1:0},e.enabled?'selected':''),B('↑','move-fx',{i,step:-1,track:track?1:0}),B('↓','move-fx',{i,step:1,track:track?1:0}),B('×','delete-fx',{i,track:track?1:0},'','Remove effect')))+row('Amount',fnum('fx-value',e.value,...(s.caps.effects[e.kind]||[0,1]).slice(0,2),.01,{i,track:track?1:0}))+(e.kind==='chroma'?row('Key colour',I('fx-colour',e.colour,{type:'color',data:{i,track:0}})):''));
 return list.join('')||pad('<p>No effects applied.</p>');
}
export function effectLib(s){
 const q=s.fxq.toLowerCase();
 const all=Object.keys(s.caps.effects||{}).filter(k=>k.toLowerCase().includes(q));
 const list=(xs)=>xs.map(x=>`<button class="lineitem" draggable="true" title="Apply ${E(x)}" data-act="add-fx" data-fx="${E(x)}"><span>${E(friendly(x))}</span>＋</button>`).join('');
 return panel('Effects & transitions',pad(I('fx-q',s.fxq,{extra:' placeholder="Search effects" aria-label="Search effects" class="search"'}))+
  section('Video effects')+list(all.filter(x=>!s.caps.audio_effects?.includes(x)))+section('Audio effects')+list(all.filter(x=>s.caps.audio_effects?.includes(x)))+
  section('Transitions')+TRANSITIONS.map(x=>`<button class="lineitem" draggable="true" data-act="add-transition" data-transition="${E(x)}"><span>${x==='dissolve'?'Cross dissolve':E(friendly(x))}</span>＋</button>`).join(''), '', 'Click to apply to the selected clip, or drag onto a clip');
}
function keyframePanel(s,c){
 const entries=Object.keys(s.caps.channels||{});const k=s.channel;
 const channel=s.caps.channels?.[k]||[-2,2,0];
 const frame=Math.max(0,Math.min(c.length-1,s.play-c.start));const keys=[...(c.keys[k]||[])].sort((a,b)=>a.frame-b.frame);
 const val=evaluate(c,k,frame,c[k]??c.effects.find(x=>x.kind===k)?.value??channel[2]);
 const x=(f)=>4+292*f/Math.max(1,c.length-1),y=(v)=>53-46*(v-channel[0])/Math.max(.01,channel[1]-channel[0]);
 const points=Array.from({length:41},(_,i)=>i/40*(c.length-1)).map(f=>`${x(f).toFixed(2)},${y(evaluate(c,k,f,val)).toFixed(2)}`).join(' ');
 const svg=`<svg class="chart" viewBox="0 0 300 60" preserveAspectRatio="none" role="img" aria-label="Animation curve"><path d="M3 9h294M3 31h294M3 53h294" fill="none" stroke="#394662"/><path d="M${x(frame)} 4v52" fill="none" stroke="#a083dd"/><polyline points="${points}" fill="none" stroke="#e1cafa" stroke-width="1.5"/>${keys.map(a=>`<circle cx="${x(a.frame)}" cy="${y(a.value)}" r="2.5" fill="#d7bafa"/>`).join('')}</svg>`;
 const list=`<div class="keylist">${keys.map(a=>`<div class="keyrow">${fnum('key-frame',a.frame,0,c.length-1,1,{old:a.frame})}${fnum('key-value',a.value,channel[0],channel[1],.01,{old:a.frame})}${sel('key-ease',a.ease,['hold','linear','smooth'],{old:a.frame})}${B('×','key-remove',{frame:a.frame},'','Delete keyframe')}</div>`).join('')}</div>`;
 return section('Keyframe editor',pill(`${keys.length} keys`))+row('Property',sel('channel',k,entries.map(x=>[x,friendly(x)])))+pad(svg+tools(pill(`Frame ${frame}`),B('＋ Add key','key-add',{value:Number(val.toFixed(4))},'selected'),B('Go to previous','key-jump',{step:-1}),B('Go to next','key-jump',{step:1}))+list);
}
export function effectProps(s){
 const h=lookup(s.doc,s.clip);if(!h)return panel('Effect stack & keyframes',pad('<p>Select a clip to apply effects or keyframes.</p>'));
 const c=h.c;
 const ts=s.doc.transitions.filter(x=>x.clip_id===c.id).map(t=>section(friendly(t.kind),B('Remove','transition-remove',{kind:t.kind}))+row('Frames',fnum('transition-length',t.length,1,Math.min(c.length,600),1,{kind:t.kind})));
 return panel('Effect stack & keyframes',section(c.name)+keyframePanel(s,c)+section('Applied effects')+effectSection(s,c)+section('Clip transitions')+(ts.join('')||pad('<p>No transitions.</p>')),'','Effects run in stack order');
}
export function titleLib(s){
 const captions=s.doc.tracks.filter(t=>t.kind==='caption').flatMap(t=>t.clips).sort((a,b)=>a.start-b.start);
 return panel('Titles & captions',pad(tools(B('＋ New title','new-title',{},'primary'),B('Import SRT','load-srt'),B('Export SRT','export-srt')))+section('Templates')+
  [['Title','Centred title'],['Lower third','Lower third'],['Caption','Subtitle cue']].map(([n,x])=>`<button class="lineitem" data-act="new-title" data-kind="${E(n)}"><span>${E(n)}</span><small>${E(x)}</small></button>`).join('')+
  section('Subtitle track',pill(captions.length))+captions.map(c=>`<button class="lineitem ${s.clip===c.id?'selected':''}" data-act="select-clip" data-id="${E(c.id)}"><span>${E(c.text.text)}</span>${frameVal(c.start,s.doc)}</button>`).join(''),'','Captions sit on their own track');
}
export function titleProps(s){
 const c=lookup(s.doc,s.clip)?.c;if(!c?.text)return panel('Text properties',pad('<p>Select a title or subtitle cue to edit it.</p>'));
 const t=c.text;
 return panel('Text properties',section(c.name)+`<label class="prop fill">Text<textarea data-field="text.text" maxlength="1800">${E(t.text)}</textarea></label>`+section('Typography')+
  split(row('Font',sel('text.font',t.font,['Inter','Poppins','DM Serif','Space Mono','Bebas Neue'])),row('Weight',sel('text.weight',t.weight,['normal','bold'])),
  row('Size',fnum('text.size',t.size,.01,.4,.005)),row('Letter spacing',fnum('text.spacing',t.spacing,-.1,.3,.01)),
  row('Align',sel('text.align',t.align,['left','center','right'])),row('Fill',I('text.colour',t.colour,{type:'color'})),
  row('Background',I('text.background',t.background||'#151522',{type:'color'})),row('Clear background',B('Clear','text-bg')),
  row('Stroke',fnum('text.stroke',t.stroke,0,.2,.005)),row('Shadow',check('text.shadow',t.shadow)))+
  section('Placement & timing')+split(row('X',fnum('clip.x',c.x,-2,2,.01)),row('Y',fnum('clip.y',c.y,-2,2,.01)),row('Rotation',fnum('clip.rotation',c.rotation,-360,360,1)),row('Timeline in',fnum('clip.start',c.start,0,864000)),row('Duration',fnum('clip.length',c.length,1,864000)))+
  pad(tools(B('Fade in','add-transition',{transition:'fade-in'}),B('Animate','workspace',{view:'Effects'}),B('Safe guides','guides'))));
}
export function audioProps(s){
 const c=lookup(s.doc,s.clip)?.c,t=s.doc.tracks.find(x=>x.id===s.track);
 const cfx=c?section(c.name)+row('Clip gain (dB)',fnum('clip.gain',c.gain,-60,18,.5))+row('Fade in (frames)',fnum('clip.fade_in',c.fade_in,0,c.length))+row('Fade out (frames)',fnum('clip.fade_out',c.fade_out,0,c.length))+section('Clip effects')+effectSection(s,c):pad('<p>Select an audio clip to edit its gain and fades.</p>');
 const speech=section('Scene narration')+pad(tools(B('New narration','new-narration'),...(c?.narration?[B('Edit & regenerate','edit-narration')]:[])));
 return panel('Audio effects',speech+cfx+(t?section(t.name)+row('Duck under other tracks',check('track.duck',t.duck,{tid:t.id}))+row('Add track effect',sel('track-fx','',[['','Choose…'],...(s.caps.audio_effects||[])],{tid:t.id}))+effectSection(s,t,true):''),'','Clip gains and audio effects run before the track mixer');
}
export function mixer(s){
 const d=s.doc;
 const controls=(t)=>tools(B('M','track-flag',{tid:t.id,key:'muted'},t.muted?'selected':'','Mute '+t.name),B('S','track-flag',{tid:t.id,key:'solo'},t.solo?'selected':'','Solo '+t.name));
 const gain=(v,name,key,tid)=>`<input type="range" min="-60" max="18" step=".5" value="${v}" data-field="${key}" data-tid="${E(tid||'')}" aria-label="${E(name)} gain">`;
 const ch=(t)=>`<div class="channel"><span class="mono">${E(t.kind.toUpperCase())}</span>${controls(t)}<meter min="0" max="1" value="0" data-track-meter="${E(t.id)}" aria-label="${E(t.name)} pre-master peak"></meter>${gain(t.gain,t.name,'track.gain',t.id)}<span class="mono">${t.gain.toFixed(1)} dB</span><b>${E(t.name)}</b><small>→ Master</small></div>`;
 const master=`<div class="channel master"><span class="mono">OUT</span><meter id="master-level" min="0" max="1" value="0" aria-label="Master playback level"></meter>${gain(d.master_gain,'Master','master-gain')}<span class="mono">${d.master_gain.toFixed(1)} dB</span><b>Master</b><small>Stereo</small></div>`;
 return panel('Track mixer','<div class="mixer">'+d.tracks.filter(t=>t.kind==='audio'||t.kind==='video').map(ch).join('')+master+'</div>'+section('Output')+row('Sample rate',pill(`${d.sample_rate/1000} kHz`))+row('Meter',pill('Rendered playback')),'','Meters read the program preview: tracks before ducking, master after the mix');
}
export function exportPanel(s){
 const d=s.doc,o=d.export, options=(n,k,vals)=>row(n,sel('export.'+k,o[k]??'',vals));
 const preset=tools(...['YouTube Shorts','TikTok','Instagram Reels','YouTube landscape','Custom'].map(k=>B(k,'preset',{name:k},s.preset===k?'selected':'')));
 const video=section('Video')+options('Container','container',[['mp4','MP4'],['webm','WebM']])+options('Video codec','video_codec',([...(s.caps.codecs||[])].filter(c=>o.container==='webm'?['vp9','av1'].includes(c):c!=='vp9')).map(k=>[k,({h264:'H.264',hevc:'H.265 / HEVC',av1:'AV1',vp9:'VP9'})[k]]))+
  row('Width',fnum('export.width',o.width??'',128,4096,2))+row('Height',fnum('export.height',o.height??'',128,4096,2))+
  options('Frame rate','fps',[['',`Sequence (${d.fps})`],24,25,30,50,60])+row('Video (kb/s)',fnum('export.video_kbps',o.video_kbps,100,100000))+
  options('Encoder','encoder',[['software','Software'],['auto','Auto / software fallback']]);
 const out=section('Audio & output')+row('Audio codec',pill(o.audio_codec.toUpperCase()))+row('Audio (kb/s)',fnum('export.audio_kbps',o.audio_kbps,32,512))+
  row('Output filename',I('export.name',o.name,{extra:' maxlength="90"'}))+row('In/out range only',check('export.selection_only',o.selection_only))+
  row('Output location',pill('Project render history'))+row('Sequence length',frameVal(duration(d),d));
 return panel('Export settings',`<div class="feature"><div><h1>Export sequence</h1><p>Save a named copy of the full edit or the In and Out range.</p></div>${B('Add to render queue','export',{},'primary')}</div>`+pad(preset)+`<div class="cards2"><section>${video}</section><section>${out}</section></div>`);
}
export function jobsPanel(s){
 const finished=s.queue.filter(j=>j.status==='done'&&!j.preview);
 const pending=s.queue.filter(j=>!j.preview&&['queued','running'].includes(j.status));
 const problems=s.queue.filter(j=>!j.preview&&['failed','cancelled'].includes(j.status));
 const list=(js)=>js.map(j=>{
  const active=['queued','running'].includes(j.status);
  const eta=j.status==='running'&&j.progress>.1&&j.started_at?Math.round((Date.now()/1000-j.started_at)*(1-j.progress)/j.progress):null;
  return `<div class="job"><div class="line"><b>${E(j.name)}</b>${pill(j.status.toUpperCase(),j.status==='done'?'good':j.status==='failed'?'warn':'')}</div><small>${E(j.stage)}${eta!==null?` · ~${eta}s remaining`:''}</small>${active?`<progress max="1" value="${Math.max(0,Math.min(1,j.progress||0))}"></progress>`:''}${j.error?`<div class="msg">${E(j.error)}</div>`:''}<div class="line">${active?B('Cancel','cancel-job',{job:j.id}):j.kind==='editor_export'&&j.status==='done'?`<a href="/api/editor/projects/${E(s.pid)}/jobs/${E(j.id)}/result?download=true">Download ${E(j.container?.toUpperCase())}</a>`:j.kind==='editor_generate'&&j.status==='done'?B('Use result','generation-result',{job:j.id}):''}${!active?B('Remove job','remove-job',{job:j.id}):''}</div></div>`;
 }).join('');
 return panel('Render queue & history',section('Queue',pill(pending.length))+`<div class="jobs-list">${list(pending)||'<p>No active renders.</p>'}</div>`+(problems.length?section('Failed or cancelled',pill(problems.length))+`<div class="jobs-list">${list(problems)}</div>`:'')+section('History',pill(finished.length))+`<div class="jobs-list">${list(finished)||'<p>No completed renders yet.</p>'}</div>`,B('Refresh','refresh-jobs'));
}
export function projectsPanel(s){
 const rows=s.projects.filter(p=>p.title.toLowerCase().includes(s.pq.toLowerCase())).map(p=>`<div class="projectrow ${p.id===s.pid?'selected':''}">${B(p.title,'open',{pid:p.id})}<span class="mono">Rev ${p.revision}</span><span class="mono">${E(fmt(p.updated))}</span>${B('Open','open',{pid:p.id})}</div>`).join('');
 const legacy=s.legacy.map(p=>`<div class="lineitem"><span>${E(p.title)}</span>${p.prepared?B('Convert storyboard','import-legacy',{pid:p.id,convert:1}):''}${p.finished?B('Open MP4','import-legacy',{pid:p.id}):''}</div>`).join('');
 return panel('Project manager',`<div class="feature"><div><h1>Projects</h1><p>Open an edit, start a sequence, or resume a saved revision.</p></div>${tools(B('Open JSON','load-project'),B('＋ New project','new',{},'primary'))}</div>`+
  pad(I('project-q',s.pq,{extra:' class="search" placeholder="Search projects" aria-label="Search projects"'}))+section('Recent editor projects')+(rows||pad('<p>No projects match.</p>'))+
  section('Completed Shorts from Chat')+pad('<p>Open a finished MP4 as one source clip, or bring in a prepared storyboard as editable tracks.</p>'+(legacy||'<small>No prepared classic projects.</small>')));
}
export function projectSettings(s){
 const d=s.doc;if(!d)return panel('Project settings',pad('<p>Open or create an edit to see canvas settings and recovery.</p>'));
 const snapshots=(arr,k)=>arr.map(x=>`<div class="snapshot ${k==='recovery'?'warn':''}"><b>${E(k==='recovery'?'Recovery snapshot':`Revision ${x.revision}`)} · ${E(fmt(x.updated))}</b>${tools(B('Preview snapshot','snapshot',{which:k,id:x.client??x.revision}),B('Restore as copy','restore',{which:k,id:x.client??x.revision}))}</div>`).join('');
 return panel('Project settings',section(d.title,pill(`v${s.rev}`))+row('Name',I('project.title',d.title,{extra:' maxlength="120"'}))+row('Width',fnum('project.width',d.width,128,4096,2))+row('Height',fnum('project.height',d.height,128,4096,2))+row('Frame rate',sel('project.fps',d.fps,[24,25,30,50,60]))+row('Audio',sel('project.sample_rate',d.sample_rate,[[44100,'44.1 kHz'],[48000,'48 kHz']]))+row('Autosave',pill('Every 30 seconds','good'))+pad(tools(B('Save','save',{},'primary'),B('Save as copy','save-copy'),B('Download JSON','download-project')))+section('Recovery')+(snapshots(s.snapshots.recovery,'recovery')||pad('<p>No unsaved recovery snapshots.</p>'))+section('Saved revisions')+snapshots(s.snapshots.revisions,'revisions'));
}
