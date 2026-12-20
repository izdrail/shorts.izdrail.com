// Pure frame-based edit commands. History and gesture previews share these operations.
export const clone = (x) => structuredClone(x);
export const uid = () => globalThis.crypto?.randomUUID?.().replaceAll('-', '') ?? Array.from(globalThis.crypto.getRandomValues(new Uint8Array(16)), x=>x.toString(16).padStart(2,'0')).join('');
export const clamp = (n, a, b) => Math.min(b, Math.max(a, n));
export const limit = 864000;
export const duration = (d) => d.tracks.reduce((a,t)=>t.clips.reduce((b,c)=>Math.max(b,c.start+c.length),a),0);
export const lookup=(d,id)=>{for(const t of d.tracks){const c=t.clips.find(x=>x.id===id);if(c)return {t,c};}return null;};
export const clipDefault=()=>({id:uid(), name:'Clip', asset:null,text:null,start:0,length:1,source_in:0,speed:1,reverse:false,silent:false,
 x:0,y:0,rotation:0,scale:1,opacity:1,gain:0,fade_in:0,fade_out:0,keys:{},effects:[]});
export const textDefault=(text='New title',caption=false)=>({text,font:'Inter',size:caption?.045:.075,weight:'bold',align:'center',spacing:0,
 colour:'#FFFFFF',background:caption?'#111827':null,stroke:.015,shadow:true});
export const trackDefault=(kind,name)=>({id:uid(), name, kind,locked:false,hidden:false,muted:false,solo:false,group:'',gain:0,duck:false,effects:[],clips:[]});
export function snapFrame(raw,d,excluded,play,threshold=6){
 const frames=[0,play,d.range_in,d.range_out,...d.markers.map(x=>x.frame)];
 for(const t of d.tracks)for(const c of t.clips)if(!excluded.has(c.id))frames.push(c.start,c.start+c.length);
 let best=raw,dist=threshold+1;
 for(const frame of frames){const dx=Math.abs(raw-frame);if(dx<dist){dist=dx;best=frame;}}
 return Math.max(0,Math.round(best));
}
export function maxSource(c,media,fps){
 const m=c.asset&&media[c.asset]; return !m||m.kind==='image'||!m.duration?limit:Math.round(m.duration*fps);
}
function room(c,cap){return Math.floor((cap-c.source_in+1e-6)/c.speed)-c.length;}
function kAt(keys,frame,fallback){
 if(!keys.length)return fallback;
 if(frame<=keys[0].frame)return keys[0].value;
 for(let i=1;i<keys.length;i++){
  const a=keys[i-1],b=keys[i];if(frame>=b.frame)continue;
  let p=(frame-a.frame)/(b.frame-a.frame);
  if(a.ease==='hold')p=0;
  if(a.ease==='smooth')p=p*p*(3-2*p);
  return a.value+(b.value-a.value)*p;
 }
 return keys.at(-1).value;
}
export function evaluate(c,key,frame,fallback){return kAt([...(c.keys[key]||[])].sort((a,b)=>a.frame-b.frame),frame,fallback);}
function trimKeys(c,delta,newLen){
 for(const [k,keys] of Object.entries(c.keys)){
  if(!keys.length)continue;
  const ordered=[...keys].sort((a,b)=>a.frame-b.frame);
  let result=ordered.map(x=>({...x,frame:x.frame-delta})).filter(x=>x.frame>=0 && x.frame<newLen);
  if(delta>0 && !result.some(x=>x.frame===0))result.unshift({frame:0,value:kAt(ordered,delta,0),ease:ordered.findLast(x=>x.frame<=delta)?.ease||'linear'});
  if(ordered.at(-1).frame-delta>=newLen && !result.some(x=>x.frame===newLen-1))result.push({frame:newLen-1,value:kAt(ordered,delta+newLen-1,0),ease:'linear'});
  c.keys[k]=result.slice(0,40);
 }
}
function shortenTr(d,c){for(const tr of d.transitions.filter(x=>x.clip_id===c.id))tr.length=Math.min(tr.length,c.length);}
function leftTrim(d,c,delta){
 c.start+=delta;c.length-=delta;
 if(!c.reverse)c.source_in+=Math.round(delta*c.speed);
 trimKeys(c,delta,c.length);c.fade_in=Math.min(c.fade_in,c.length);c.fade_out=Math.min(c.fade_out,c.length);shortenTr(d,c);
}
function rightTrim(d,c,delta){
 c.length+=delta;
 if(c.reverse)c.source_in-=Math.round(delta*c.speed);
 trimKeys(c,0,c.length);c.fade_in=Math.min(c.fade_in,c.length);c.fade_out=Math.min(c.fade_out,c.length);shortenTr(d,c);
}
function lb(c,m,fps){return c.reverse?-room(c,maxSource(c,m,fps)):-Math.floor(c.source_in/c.speed);}
function rb(c,m,fps){return c.reverse?Math.floor(c.source_in/c.speed):room(c,maxSource(c,m,fps));}
export function split(d,id,at){
 const hit=lookup(d,id);if(!hit||hit.t.locked)return false;
 const c=hit.c,delta=at-c.start;if(delta<=0||delta>=c.length)return false;
 const next=clone(c);next.id=uid();
 const outgoing=d.transitions.find(x=>x.clip_id===id&&x.kind==='fade-out');if(outgoing)outgoing.clip_id=next.id;
 const fadeOut=next.fade_out;
 leftTrim(d,next,delta);rightTrim(d,c,delta-c.length);c.fade_out=0;next.fade_in=0;next.fade_out=Math.min(fadeOut,next.length);
 shortenTr(d,next);hit.t.clips.push(next);return next.id;
}
export const compatibleTrack=(from,to)=>(from.kind===to.kind || from.kind==='title'&&to.kind==='caption' || from.kind==='caption'&&to.kind==='title')&&!to.locked;
export function edit(d,{id,mode,delta,target,edge='right',ids=new Set(),media={}}){
 const found=lookup(d,id);if(!found||found.t.locked)return false;
 const {c,t}=found;delta=Math.round(delta); if(!delta && (!target||target===t.id))return false;
 const clips=[...t.clips].sort((a,b)=>a.start-b.start);
 const oldEnd=c.start+c.length, prev=clips.findLast(x=>x!==c && x.start+x.length===c.start), next=clips.find(x=>x!==c && x.start===oldEnd);
 const fps=d.fps;
 if(mode==='move'){
  const set=new Set(ids);set.add(id);
  let items=[...set].map(x=>lookup(d,x)).filter(Boolean);
  if(t.group)items=items.concat(d.tracks.filter(tr=>tr!==t&&tr.group===t.group).flatMap(tr=>tr.clips.filter(cc=>cc.start===c.start&&!set.has(cc.id)).map(cc=>({t:tr,c:cc}))));
  if(items.some(x=>x.t.locked))return false;
  const to=d.tracks.find(x=>x.id===target);
  if(to&&to!==t&&(items.length!==1||!compatibleTrack(t,to)))return false;
  delta=clamp(delta,-Math.min(...items.map(x=>x.c.start)),limit-Math.max(...items.map(x=>x.c.start+x.c.length)));
  for(const x of items)x.c.start+=delta;
  if(to&&to!==t){t.clips=t.clips.filter(x=>x!==c);to.clips.push(c);}
  return !!delta||!!(to&&to!==t);
 }
 if(mode==='slip'){
  if(!c.asset||media[c.asset]?.kind==='image')return false;
  const a=c.source_in;c.source_in=clamp(a+Math.round(delta*c.speed),0,Math.max(0,Math.floor(maxSource(c,media,fps)-c.length*c.speed)));
  return a!==c.source_in;
 }
 if(mode==='slide'){
  if(!prev||!next)return false;
  delta=clamp(delta,Math.max(-prev.length+1,lb(next,media,fps)),Math.min(rb(prev,media,fps),next.length-1));
  if(!delta)return false;
  rightTrim(d,prev,delta);leftTrim(d,next,delta);c.start+=delta;return true;
 }
 if(mode==='roll'){
  if(edge==='left'){
   if(!prev)return false;
   delta=clamp(delta,Math.max(-prev.length+1,lb(c,media,fps)),Math.min(rb(prev,media,fps),c.length-1));
   if(!delta)return false;
   rightTrim(d,prev,delta);leftTrim(d,c,delta);return true;
  }
  if(!next)return false;
  delta=clamp(delta,Math.max(-c.length+1,lb(next,media,fps)),Math.min(rb(c,media,fps),next.length-1));
  if(!delta)return false;
  rightTrim(d,c,delta);leftTrim(d,next,delta);return true;
 }
 if(mode==='ripple'){
  // Grouped tracks ripple only when unlocked. Clips bridging the ripple point stay put.
  const tied=d.tracks.filter(tr=>tr===t||t.group&&tr.group===t.group);
  if(tied.some(tr=>tr.locked))return false;
  const rest=tied.flatMap(tr=>tr.clips.filter(x=>x!==c&&x.start>=oldEnd));
  const hi=limit-Math.max(oldEnd,...rest.map(x=>x.start+x.length));
  if(edge==='left'){
   delta=clamp(delta,Math.max(lb(c,media,fps),-hi),c.length-1);
   if(!delta)return false;
   const st=c.start;leftTrim(d,c,delta);c.start=st;delta=-delta;
  }else{delta=clamp(delta,1-c.length,Math.min(hi,rb(c,media,fps)));if(!delta)return false;rightTrim(d,c,delta);}
  rest.forEach(x=>x.start+=delta);return true;
 }
 if(edge==='left'){
  delta=clamp(delta,Math.max(-c.start,lb(c,media,fps)),c.length-1);if(delta)leftTrim(d,c,delta);
 }else{
  delta=clamp(delta,1-c.length,Math.min(rb(c,media,fps),limit-oldEnd));if(delta)rightTrim(d,c,delta);
 }
 return !!delta;
}
export function remove(d,ids){
 const gone=new Set();for(const t of d.tracks)if(!t.locked)t.clips=t.clips.filter(c=>{if(!ids.has(c.id))return true;gone.add(c.id);return false;});
 d.transitions=d.transitions.filter(t=>!gone.has(t.clip_id));return gone.size>0;
}
export function copied(d,ids){return d.tracks.flatMap(t=>t.clips.filter(c=>ids.has(c.id)).map(c=>({track:t.id,kind:t.kind,clip:clone(c),trans:clone(d.transitions.filter(x=>x.clip_id===c.id))})));}
export function paste(d,buffer,at){
 if(!buffer.length)return [];
 const first=Math.min(...buffer.map(x=>x.clip.start));const newIds=[];
 for(const x of buffer){
  const t=d.tracks.find(t=>t.id===x.track&&!t.locked&&t.kind===x.kind)||d.tracks.find(t=>!t.locked&&t.kind===x.kind);
  if(!t)continue;
  const c=clone(x.clip);c.start=at+c.start-first;if(c.start+c.length>limit)continue;c.id=uid();
  t.clips.push(c);newIds.push(c.id);d.transitions.push(...x.trans.map(tr=>({...tr,clip_id:c.id})));
 }
 return newIds;
}
export function timecode(f,fps=30){const s=Math.floor(f/fps);return [Math.floor(s/3600),Math.floor(s/60)%60,s%60,f%fps].map(x=>String(x).padStart(2,'0')).join(':');}
