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
  function fill(){ v.innerHTML=''; (all[e.value]||[]).forEach(function(n){var o=document.createElement('option'); o.textContent=n; v.appendChild(o);}); }
  e.addEventListener('change',fill); fill();
})();
// Typing in a custom colour ticks its "use custom" box.
document.querySelectorAll('input[type=color]').forEach(function(i){
  i.addEventListener('input',function(){var c=i.form&&i.form.querySelector('[name="custom_colors"],[name="custom"]'); if(c) c.checked=true;});
});
