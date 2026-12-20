import assert from 'node:assert/strict';
import test from 'node:test';
import {clipDefault, trackDefault, clone, edit, split, lookup, evaluate, remove, paste, copied, snapFrame, duration, timecode} from '../app/static/editor/engine.mjs';
const sequence=(...tracks)=>({fps:30,tracks,range_in:0,range_out:0,markers:[],transitions:[]});
const clip=(start,length,source_in=0, props={})=>({...clipDefault(),asset:'asset001',start,length,source_in,...props});
const track=(clips=[],props={})=>({...trackDefault('video','Main video'),clips,...props});
const media={asset001:{kind:'video',duration:30}};
const at=(d,c)=>lookup(d,c.id).c;
const run=(d,c,mode,delta,opts={})=>edit(d,{id:c.id,mode,delta,media,...opts});

test('multi-selection moves by a common clamped delta and overlapping clips retain scope',()=>{
 const a=clip(0,15),b=clip(40,30),c=clip(95,10);const t=track([a,b,c]);const d=sequence(t);
 assert.equal(run(d,b,'move',-12,{ids:new Set([a.id,b.id])}),false);
 assert.equal(run(d,b,'move',20,{ids:new Set([a.id,b.id])}),true);
 assert.deepEqual(t.clips.map(c=>c.start),[20,60,95]);
});
test('group move preserves aligned items and a locked grouped track blocks movement',()=>{
 const a=clip(15,60),b=clip(15,60),c=clip(42,15);const v=track([a],{group:'linked'}),sound=track([b,c],{group:'linked',kind:'audio'}),d=sequence(v,sound);
 sound.locked=true;assert.equal(run(d,a,'move',8),false);
 sound.locked=false;assert.equal(run(d,a,'move',8),true);assert.deepEqual([a.start,b.start,c.start],[23,23,42]);
});
test('moves across unlocked matching tracks only',()=>{
 const a=clip(0,12),t=track([a]),t2=track([], {locked:true}),sound=track([],{kind:'audio'});const d=sequence(t,t2,sound);
 assert.equal(run(d,a,'move',1,{target:t2.id}),false);assert.equal(run(d,a,'move',0,{target:sound.id}),false);
 t2.locked=false;assert.equal(run(d,a,'move',0,{target:t2.id}),true);assert.equal(t.clips.length,0);assert.equal(t2.clips[0].id,a.id);
});
test('trim obeys source bounds, preserves an animated in point and updates fade length',()=>{
 const c=clip(20,40,15,{fade_in:40,keys:{scale:[{frame:0,value:1,ease:'linear'},{frame:20,value:2,ease:'linear'},{frame:39,value:3,ease:'linear'}]}});const d=sequence(track([c]));
 assert.equal(run(d,c,'trim',10,{edge:'left'}),true);assert.deepEqual([c.start,c.length,c.source_in,c.fade_in],[30,30,25,30]);
 assert.equal(evaluate(c,'scale',0,0),1.5);assert.equal(evaluate(c,'scale',10,0),2);
 assert.equal(run(d,c,'trim',-50,{edge:'left'}),true);assert.deepEqual([c.start,c.source_in],[5,0]);
});
test('reverse and speed split preserve playback ranges and keep outside fades only',()=>{
 const c=clip(10,40,20,{speed:2,reverse:true,fade_in:5,fade_out:6});const d=sequence(track([c]));
 d.transitions=[{clip_id:c.id,kind:'fade-in',length:5},{clip_id:c.id,kind:'fade-out',length:6}];
 assert.equal(split(d,c.id,10),false);const id=split(d,c.id,25);assert.ok(id);
 const other=lookup(d,id).c;
 assert.deepEqual([c.start,c.length,c.source_in,c.fade_in,c.fade_out],[10,15,70,5,0]);
 assert.deepEqual([other.start,other.length,other.source_in,other.fade_in,other.fade_out],[25,25,20,0,6]);
 assert.equal(d.transitions.find(x=>x.kind==='fade-out').clip_id,id);
});
test('ripple updates downstream clips in group but keeps crossing clips',()=>{
 const a=clip(10,30,20),b=clip(40,30),cross=clip(30,20),tail=clip(50,30);const d=sequence(track([a,b],{group:'G'}),track([cross,tail],{group:'G',kind:'audio'}));
 assert.equal(run(d,a,'ripple',-6,{edge:'right'}),true);assert.deepEqual([a.length,b.start,cross.start,tail.start],[24,34,30,44]);
 assert.equal(run(d,a,'ripple',5,{edge:'left'}),true);assert.deepEqual([a.start,a.length,a.source_in,b.start,tail.start],[10,19,25,29,39]);
});
test('roll changes the edit point with no drift elsewhere',()=>{
 const a=clip(0,30,10),b=clip(30,40,12),c=clip(90,10);const d=sequence(track([a,b,c]));
 assert.equal(run(d,a,'roll',8,{edge:'right'}),true);assert.deepEqual([a.length,b.start,b.length,b.source_in,c.start],[38,38,32,20,90]);
 assert.equal(run(d,b,'roll',4,{edge:'right'}),false);
});
test('slip changes the source position, not the timeline interval',()=>{
 const a=clip(10,25,8);const d=sequence(track([a]));assert.equal(run(d,a,'slip',-50),true);assert.deepEqual([a.start,a.length,a.source_in],[10,25,0]);
});
test('slide moves centre clip and rolls both neighbouring cuts',()=>{
 const a=clip(0,22),b=clip(22,21,12),c=clip(43,35,15);const d=sequence(track([a,b,c]));
 assert.equal(run(d,b,'slide',5),true);assert.deepEqual([a.length,b.start,b.length,b.source_in,c.start,c.length,c.source_in],[27,27,21,12,48,30,20]);
 assert.equal(duration(d),78);
});
test('copy/paste assigns new ids and transitions; delete only affects unlocked clips',()=>{
 const a=clip(5,12),b=clip(18,10),t=track([a,b]);const d=sequence(t);
 d.transitions=[{clip_id:b.id,kind:'wipe',length:6}];
 const copies=copied(d,new Set([a.id,b.id]));const ids=paste(d,copies,40);
 assert.deepEqual(ids.map(id=>lookup(d,id).c.start),[40,53]);assert.equal(d.transitions.at(-1).clip_id,ids[1]);
 t.locked=true;assert.equal(remove(d,new Set(ids)),false);t.locked=false;assert.equal(remove(d,new Set(ids)),true);assert.equal(t.clips.length,2);assert.equal(d.transitions.length,1);
});
test('snapping ignores the moving clip and respects thresholds',()=>{
 const a=clip(20,10),d=sequence(track([a]));d.markers=[{id:'mark',frame:50,name:'Mark'}];
 assert.equal(snapFrame(22,d,new Set(),68,4),20);assert.equal(snapFrame(22,d,new Set([a.id]),68,4),22);
 assert.equal(snapFrame(48,d,new Set(),68,4),50);assert.equal(timecode(3601,30),'00:02:00:01');
});
