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
