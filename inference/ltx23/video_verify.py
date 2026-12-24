import av,hashlib,json,math,sys
import numpy as np
from pathlib import Path

def inspect_clip(f: Path, expected_frames: int = 49, expected_size: tuple[int, int] = (288, 512)) -> dict:
    assert f.suffix==".mp4"
    with av.open(str(f)) as c:
        vs=c.streams.video[0]
        sample_indices = {round((expected_frames - 1) * i / 4) for i in range(5)}
        count, previews = 0, []
        for i, frame in enumerate(c.decode(video=0)):
            assert (frame.width, frame.height) == expected_size and i < expected_frames
            count += 1
            if i in sample_indices:
                previews.append(frame.to_ndarray(format='rgb24'))
        assert count == expected_frames and vs.average_rate == 24 and vs.codec_context.name == 'h264', (count, vs.average_rate)
        mean_changes=[float(np.mean(np.abs(b.astype(np.int16)-a.astype(np.int16)))) for a,b in zip(previews,previews[1:])]; assert max(mean_changes)>1,mean_changes
        printv={'codec':vs.codec_context.name,'size':[vs.width,vs.height],'fps':str(vs.average_rate),'frames':count,'changes_mean_abs_rgb':mean_changes}
    with av.open(str(f)) as c:
        a=None
        if c.streams.audio:
            aus=c.streams.audio[0]; afs=list(c.decode(audio=0)); assert afs and aus.rate>0
            def magnitude(af):
                a=af.to_ndarray(); scale=max(abs(np.iinfo(a.dtype).min),np.iinfo(a.dtype).max) if np.issubdtype(a.dtype,np.integer) else 1
                return float(np.max(np.abs(a.astype(np.float64))))/scale
            peak=max(magnitude(i) for i in afs); assert math.isfinite(peak) and peak>0.00001,peak
            a={'codec':aus.codec_context.name,'rate':aus.rate,'frames':len(afs),'samples':sum(x.samples for x in afs),'peak':peak}
        with f.open('rb') as g: sha=hashlib.file_digest(g,'sha256').hexdigest()
        return {"video": printv, "audio": a, "bytes": f.stat().st_size, "duration_seconds": c.duration/1e6, "sha256": sha}


if __name__ == "__main__":
    print(json.dumps(inspect_clip(Path(sys.argv[1]))),flush=True)
