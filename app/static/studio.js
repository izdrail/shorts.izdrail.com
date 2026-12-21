// Poll the project status while a job runs and reload when it settles.
(function(){
  var el=document.getElementById('stages'); if(!el) return;
  var pid=el.dataset.project, last=null;
  function tick(){
    fetch('/api/projects/'+pid).then(function(r){return r.json();}).then(function(d){
      var st=d.job?d.job.status:''; 
      if(last && last!==st){ location.reload(); return; }
      last=st;
      if(st==='running'||st==='queued'){
        el.innerHTML=d.stages.map(function(s){return '<li class="'+s.state+'">'+s.name+'</li>';}).join('');
        var j=document.getElementById('jobline'); if(j&&d.job) j.querySelector('i').textContent=d.job.stage;
        setTimeout(tick,1500);
      }
    }).catch(function(){setTimeout(tick,4000);});
  }
  tick();
})();

// Colour presets fill the colour inputs of the form named in data-target.
document.querySelectorAll('.presets .preset').forEach(function(b){
  b.addEventListener('click',function(){
    var f=document.getElementById(b.parentNode.dataset.target), m=JSON.parse(b.dataset.map);
    Object.keys(m).forEach(function(k){var i=f.querySelector('[name="'+k+'"]'); if(i) i.value=m[k];});
    var c=f.querySelector('[name="custom_colors"]'); if(c) c.checked=true;
  });
});
// Engine choice switches the voice list.
(function(){
  var e=document.getElementById('tts_engine'), v=document.getElementById('voice'), d=document.getElementById('voices-data');
  if(!e||!v||!d) return; var all=JSON.parse(d.textContent);
  function fill(){ v.innerHTML=''; (all[e.value]||[]).forEach(function(n){var o=document.createElement('option'); o.textContent=n; v.appendChild(o);}); var w=v.getAttribute('data-default'); if(w&&(all[e.value]||[]).indexOf(w)>=0) v.value=w; }
  e.addEventListener('change',fill); fill();
})();
// Typing in a custom colour ticks its "use custom" box.
document.querySelectorAll('input[type=color]').forEach(function(i){
  i.addEventListener('input',function(){var c=i.form&&i.form.querySelector('[name="custom_colors"],[name="custom"]'); if(c) c.checked=true;});
});

// Play a spoken sample of the chosen voice (Piper voices download on the first play, so it can take a moment).
(function(){
  var b=document.getElementById('voice-play'), e=document.getElementById('tts_engine'), v=document.getElementById('voice'), m=document.getElementById('voice-msg');
  if(!b||!e||!v) return; var a=new Audio();
  b.addEventListener('click',function(){
    if(!v.value) return;
    b.disabled=true; m.textContent='Loading sample (first play of a Piper voice downloads it)...';
    a.src='/voices/preview?engine='+encodeURIComponent(e.value)+'&voice='+encodeURIComponent(v.value)+'&t='+Date.now();
    a.oncanplay=function(){m.textContent=''; b.disabled=false; a.play();};
    a.onerror=function(){m.textContent='No sample available for this voice/engine.'; b.disabled=false;};
    a.load();
  });
  v.addEventListener('change',function(){a.pause();m.textContent='';});
})();

/* Generating an image takes a few seconds on CPU: show that something is happening and stop double submits. */
/* Destructive forms ask once, CSP-safe: <form data-confirm="..."> confirms through one delegated
   listener. Inline onsubmit handlers are blocked by script-src 'self', which silently skipped them. */
document.addEventListener('submit', function (e) {
  var f = e.target;
  if (f && f.dataset && f.dataset.confirm && !window.confirm(f.dataset.confirm)) { e.preventDefault(); e.stopImmediatePropagation(); }
});

document.addEventListener('submit', function (e) {
  if (e.defaultPrevented) return;
  var f = e.target, b = f.querySelector && f.querySelector('button.gen');
  if (!b) return;
  if (f.dataset.busy) { e.preventDefault(); return; }
  f.dataset.busy = '1'; b.textContent = 'Generating... (about 5 to 25 s)'; b.disabled = true;
});

/* Video library: filter by title text and by status, in the page (no reload). */
(function () {
  var box = document.getElementById('vfilter'); if (!box) return;
  var st = 'all', cards = document.querySelectorAll('.vwrap');
  function apply() {
    var q = box.value.trim().toLowerCase();
    cards.forEach(function (c) {
      var status = c.dataset.status;
      if (st === 'running' && status === 'created') status = 'running';  // in-flight projects sit at 'created' until ready/done
      var ok = (st === 'all' || status === st) && (!q || c.dataset.title.indexOf(q) >= 0);
      c.style.display = ok ? '' : 'none';
    });
  }
  box.addEventListener('input', apply);
  document.querySelectorAll('.vstat').forEach(function (b) {
    b.addEventListener('click', function () {
      st = b.dataset.st;
      document.querySelectorAll('.vstat').forEach(function (x) { x.classList.toggle('on', x === b); });
      apply();
    });
  });
})();

// Queue page reloads itself while jobs are active (the table carries the count in data-active).
(function(){
  var t=document.querySelector('table.queue[data-active]');
  if(t && (+t.dataset.active)>0) setTimeout(function(){location.reload();},4000);
})();

// A scene image that fails to load hides itself instead of showing a broken frame.
document.addEventListener('error',function(e){
  var t=e.target; if(t && t.tagName==='IMG') t.style.display='none';
},true);

// Keep the full Classic form reachable without hiding the project library on arrival.
(function(){
  var link=document.getElementById('advanced-create-link'), form=document.getElementById('advanced-create');
  if(!link||!form)return;
  function reveal(){ form.open=true; }
  link.addEventListener('click',reveal);
  if(location.hash==='#advanced-create')reveal();
})();
