// Optional audio input for the Create composer; no project writes live in this controller.
window.shortsStudioAudio = function (useNarration) {
  'use strict';
  const $ = id => document.getElementById(id);
  const file = $('transcribe-file'), choose = $('transcribe-choose'), start = $('transcribe-start');
  const record = $('transcribe-record'), preview = $('transcribe-preview');
  const review = $('transcribe-review'), reviewedText = $('transcribe-text'), use = $('transcribe-use');
  const limit = 25 * 1024 * 1024, recordingMs = 179000;
  const fallback = 'Up to 3 minutes or 25 MB. Audio stays on your Shorts server.';
  let selected = null, previewUrl = '', uploading = false, waiting = false;
  let recorder = null, stream = null, timer = null, startedAt = 0, language = null, leaving = false;

  function status(message) {
    $('transcribe-status').textContent = message;
    $('transcribe-status').hidden = !message;
  }
  function sync() {
    start.disabled = !selected || uploading || waiting || !!recorder;
    choose.disabled = uploading || waiting || !!recorder;
    record.disabled = uploading || waiting; use.disabled = uploading;
    record.setAttribute('aria-pressed', String(!!recorder));
    if (!recorder) record.textContent = waiting ? 'Waiting for microphone…' : 'Record voice';
  }
  function clearPreview() {
    preview.pause(); preview.removeAttribute('src'); preview.hidden = true;
    if (previewUrl) URL.revokeObjectURL(previewUrl);
    previewUrl = '';
  }
  function pick(audio, label, audition) {
    selected = audio || null;
    clearPreview();
    if (selected && audition) {
      previewUrl = URL.createObjectURL(selected); preview.src = previewUrl; preview.hidden = false;
    }
    $('transcribe-name').textContent = selected ? label : fallback;
    status(''); sync();
  }
  function stopTracks() {
    stream?.getTracks().forEach(track => track.stop()); stream = null;
  }
  function stopRecord() {
    if (recorder?.state === 'recording') recorder.stop();
    stopTracks();
  }
  function recordClock() {
    const elapsed = Math.floor((Date.now() - startedAt) / 1000);
    record.textContent = 'Stop recording ' + Math.floor(elapsed / 60) + ':' + String(elapsed % 60).padStart(2, '0');
    if (elapsed >= recordingMs / 1000) stopRecord();
  }
  if (window.isSecureContext && navigator.mediaDevices?.getUserMedia && window.MediaRecorder) {
    record.hidden = false;
    record.onclick = async function () {
      if (recorder) { stopRecord(); return; }
      if (waiting || uploading) return;
      waiting = true; sync();
      try {
        stream = await navigator.mediaDevices.getUserMedia({audio:true});
        if (leaving) { stopTracks(); return; }
        const encoding = ['audio/webm;codecs=opus','audio/mp4','audio/ogg;codecs=opus'].find(t => MediaRecorder.isTypeSupported(t));
        const active = encoding ? new MediaRecorder(stream, {mimeType: encoding}) : new MediaRecorder(stream);
        const chunks = [];
        let bytes = 0, failed = false;
        const finish = function () {
          window.clearInterval(timer); timer = null; stopTracks(); recorder = null; sync();
        };
        active.ondataavailable = e => {
          bytes += e.data.size;
          if (bytes > limit) { if (active.state === 'recording') stopRecord(); return; }
          if (e.data.size) chunks.push(e.data);
        };
        active.onerror = () => { failed = true; finish(); status('Recording stopped unexpectedly. You can still upload a file.'); };
        active.onstop = () => {
          finish();
          if (failed || leaving) return;
          if (bytes > limit) { status('Recording exceeded 25 MB. Try a shorter one.'); return; }
          if (!bytes) { status('No audio was recorded. Try again or upload a file.'); return; }
          const blob = new Blob(chunks, {type:active.mimeType});
          file.value = ''; pick(blob, 'Microphone recording', true);
          status('Recording ready. Play it back here or choose Transcribe audio.');
        };
        active.start(500); recorder = active;
        startedAt = Date.now(); recordClock(); timer = window.setInterval(recordClock, 500);
      } catch (_) {
        stopTracks();
        status('Could not use the microphone. Check browser permissions or choose an audio file.');
      } finally { waiting = false; sync(); }
    };
    window.addEventListener('pagehide', () => { leaving = true; stopRecord(); clearPreview(); if (!file.files[0]) { selected = null; sync(); } });
    window.addEventListener('pageshow', () => { leaving = false; });
  }
  choose.onclick = () => file.click();
  file.onchange = () => {
    const audio = file.files[0];
    if (audio) pick(audio, audio.name, false);
  };
  async function transcribe() {
    if (uploading || waiting || recorder) return;
    if (!selected) { status('Choose an audio file or record your voice first.'); choose.focus(); return; }
    if (selected.size > limit) { status('Choose an audio file no larger than 25 MB.'); return; }
    if (!review.hidden && reviewedText.value.trim() && !window.confirm('Replace the transcript in the review box? Your script draft will stay as it is.')) return;
    uploading = true; sync();
    status('Transcribing on this server. This may take a minute.');
    try {
      const res = await fetch('/api/chat/transcribe', {method:'POST', headers:{'Content-Type':'application/octet-stream'}, body:selected});
      const data = await res.json().catch(() => ({}));
      if (res.status === 401) throw new Error('Your session expired. Sign in again in another tab, then retry here.');
      if (!res.ok || typeof data.text !== 'string') throw new Error(data.detail || 'Could not transcribe. Try again.');
      language = typeof data.language === 'string' && /^[a-z]{2,3}$/.test(data.language) ? data.language : null;
      let languageName = language;
      try { if (language) languageName = new Intl.DisplayNames([document.documentElement.lang || 'en'], {type:'language'}).of(language); } catch (_) {}
      reviewedText.value = data.text; review.hidden = false;
      $('transcribe-language').textContent = languageName ? 'Detected speech: '+languageName : '';
      status('Transcript ready. Review the words before using them.');
      reviewedText.focus();
    } catch (e) { status(e.message || 'Could not transcribe. Try again.'); }
    finally { uploading = false; sync(); }
  }
  start.onclick = transcribe;
  use.onclick = () => {
    const text = reviewedText.value.trim();
    if (!text) { status('Enter some narration first.'); reviewedText.focus(); return; }
    if (useNarration(text, language)) status('Copied to your script. Generate the Short when ready.');
  };
  const isCommand = text => /^(?:please\s+)?transcribe(?:\s+(?:this|this audio|the audio|my audio|my recording))?[.!?]?$/i.test(text);
  return {isCommand, command: text => { if (!isCommand(text)) return false; transcribe(); return true; }};
};
