"""One frame-based FFmpeg composition compiler for playback proxies and export.

No user strings are interpolated into the filtergraph. Text is rasterised with bundled fonts.
"""
from __future__ import annotations

import json
import re
import subprocess
import time
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from .media import inputs
from .model import CHANNELS, Export

FONTS = {'Inter': ('Inter[opsz,wght].ttf', 'Inter[opsz,wght].ttf'),
         'Poppins': ('Poppins-Regular.ttf', 'Poppins-Bold.ttf'),
         'DM Serif': ('DMSerifDisplay-Regular.ttf', 'DMSerifDisplay-Regular.ttf'),
         'Space Mono': ('SpaceMono-Regular.ttf', 'SpaceMono-Bold.ttf'),
         'Bebas Neue': ('BebasNeue-Regular.ttf', 'BebasNeue-Regular.ttf')}
FONT_DIR = Path(__file__).resolve().parents[3] / 'fonts'
SOFTWARE = {'h264': 'libx264', 'hevc': 'libx265', 'vp9': 'libvpx-vp9', 'av1': 'libaom-av1'}
HW = {'h264': 'h264_qsv', 'hevc': 'hevc_qsv', 'av1': 'av1_qsv'}


def n(num):
    return format(float(num),'.9f').rstrip('0').rstrip('.') or '0'


def expr(c, key, fps, t='t', default=None):
    base = getattr(c,key,CHANNELS[key][2]) if default is None else default
    points=sorted(c.keys.get(key, ()),key=lambda k:k.frame)
    if not points:
        return n(base)
    # Values hold on either side; a key's easing applies to its outgoing segment.
    result=n(points[-1].value)
    for a,b in reversed(list(zip(points,points[1:]))):
        x=f'(({t}-{n(a.frame/fps)})/{n((b.frame-a.frame)/fps)})'
        if a.ease=='smooth':
            x=f'({x}*{x}*(3-2*{x}))'
        segment=n(a.value) if a.ease=='hold' else f'({n(a.value)}+{n(b.value-a.value)}*{x})'
        result=f'if(lt({t},{n(b.frame/fps)}),{segment},{result})'
    return f'if(lt({t},{n(points[0].frame/fps)}),{n(points[0].value)},{result})'


def raster(style, width, height, path):
    name=FONTS[style.font][style.weight=='bold']
    size=max(8,round(width*style.size))
    font=ImageFont.truetype(str(FONT_DIR / name), size)
    if style.font=='Inter':
        font.set_variation_by_axes([18,700 if style.weight=='bold' else 400])
    spacing=round(size*style.spacing)
    # A hard wrap for long words and a word wrap for dialogue. Bounds cap image allocations.
    def measure(s):
        return font.getlength(s) if not spacing else sum(font.getlength(c)+spacing for c in s)
    def wrap(line):
        cur=''
        for word in line.split(' '):
            cand=(cur+' '+word).lstrip(' ')
            if cur and measure(cand)>width*.86:
                yield cur; cur=word
            else:
                cur=cand
            while len(cur)>1 and measure(cur)>width*.86:
                idx=next((i for i in range(2,len(cur)+1) if measure(cur[:i])>width*.86),len(cur)+1)-1
                yield cur[:idx];cur=cur[idx:]
        yield cur
    lines=[]
    line_h=round(size*1.27)
    for line in style.text.expandtabs(4).splitlines():
        lines.extend(wrap(line))
        if len(lines)*line_h>height*.86:
            raise ValueError('Title does not fit the frame; shorten it or reduce the font size')
    border=max(1,round(size*style.stroke)) if style.stroke else 0
    pad=max(4,round(size*.16))
    w=min(width,int(max((measure(s) for s in lines),default=1))+2*pad+2*border+6)
    h=line_h*len(lines)+2*pad
    im=Image.new('RGBA',(w,h),style.background or (0,0,0,0))
    d=ImageDraw.Draw(im)
    for i,s in enumerate(lines):
        sw=measure(s)
        x=pad if style.align=='left' else (w-sw)/2 if style.align=='center' else w-pad-sw
        y=pad+i*line_h
        def draw(text, xx, yy):
            if style.shadow:
                d.text((xx+2,yy+3),text,font=font,anchor='lt',fill=(0,0,0,165),stroke_width=border+1,stroke_fill=(0,0,0,140))
            d.text((xx,yy),text,font=font,anchor='lt',fill=style.colour,stroke_width=border,stroke_fill='#161624')
        if not spacing:
            draw(s,x,y)
        else:
            for ch in s:
                draw(ch,x,y);x+=font.getlength(ch)+spacing
    im.save(path)


def encoders():
    try:
        out=subprocess.run(['ffmpeg','-hide_banner','-encoders'],text=True,capture_output=True,check=True,timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return set()
    return set(re.findall(r'^\s*[A-Z.]{6}\s+(\S+)',out,re.M))


def visual_effect(f,e,c,fps,w,h):
    k,v=e.kind,n(e.value)
    if k in ('brightness','contrast','saturation','gamma','exposure'):
        x=expr(c,k,fps,default=e.value)
        if k=='exposure':
            k,x='brightness',f'clip({x}/3,-1,1)'
        f.append(f"eq={k}='{x}':eval=frame")
    if k=='blur': f.append(f'gblur=sigma={v}')
    if k=='sharpen': f.append(f'unsharp=5:5:{v}:5:5:0')
    if k=='crop':
        factor=1-e.value/50
        f.append(f'crop=trunc(iw*{n(factor)}/2)*2:trunc(ih*{n(factor)}/2)*2')
    if k=='chroma': f.extend(['format=yuva444p',f'chromakey=0x{e.colour[1:]}:{v}:0.08'])
    if k=='stabilise': f.append('deshake=edge=mirror')


def audio_effect(f,e):
    k,v=e.kind,n(e.value)
    m={'highpass':f'highpass=f={v}','lowpass':f'lowpass=f={v}',
       'equaliser':f'equalizer=f=1200:t=o:w=2:g={v}', 'compressor':f'acompressor=ratio={v}:threshold=0.18',
       'denoise':f'afftdn=nf={v}'}
    if e.enabled and k in m:
        f.append(m[k])


def tempo(speed):
    if speed>2:return ['atempo=2',f'atempo={n(speed/2)}']
    if speed<.5:return ['atempo=0.5',f'atempo={n(speed/.5)}']
    return [f'atempo={n(speed)}'] if speed!=1 else []


class Compiler:
    def __init__(self, doc, media, temp, opt:Export, proxy=False, quality="half"):
        self.doc,self.media,self.temp,self.opt=doc,media,temp,opt
        self.fps=doc.fps
        self.audio_rate=doc.sample_rate
        self.w,self.h=doc.width,doc.height
        self.quality=quality
        if proxy:
            ceiling={"draft":416,"half":640,"full":1920}[quality]
            ratio=min(1,ceiling/max(self.w,self.h))
            self.w=max(2,round(self.w*ratio/2)*2); self.h=max(2,round(self.h*ratio/2)*2)
        self.out_w,self.out_h=(self.w,self.h) if proxy else (opt.width or doc.width,opt.height or doc.height)
        self.proxy=proxy
        self.length = doc.end
        self.start=doc.range_in if opt.selection_only else 0
        self.stop=min(doc.range_out or self.length,self.length) if opt.selection_only else self.length
        if not self.length or self.stop<=self.start:
            raise ValueError('The sequence or export range is empty')
        self.args=[];self.g=[];self.input_count=0
        self.meter_tracks=[]
        self.meter_samples=max(self.audio_rate//10,int(self.length/self.fps*self.audio_rate/640))
        self.transitions={(tr.clip_id,tr.kind=='fade-out'):tr for tr in doc.transitions}

    def graph(self, src, filters, dest):
        self.g.append(f'{src}{",".join(filters)}[{dest}]')
        return f'[{dest}]'

    def inp(self, path, still=False):
        if self.input_count>=212:
            raise ValueError('This render exceeds 212 source instances; split the sequence or consolidate tracks')
        if still:
            self.args += ['-threads','2','-protocol_whitelist','file,pipe','-f','image2','-pattern_type','none',
                          '-framerate',str(self.fps),'-loop','1','-i',str(path)]
        else:
            self.args += inputs(path)
        i=self.input_count;self.input_count+=1
        return i

    def video(self, c, idx, i, prior, push=None):
        fps,w,h=self.fps,self.w,self.h
        source=c.source_in/fps; length=c.length/fps
        if c.text:
            f=[f'trim=duration={n(length)}','setpts=PTS-STARTPTS','setsar=1']
        else:
            f=[f'trim=start={n(source)}:duration={n(length*c.speed)}','setpts=PTS-STARTPTS']
            if c.reverse:
                f+=['reverse','setpts=PTS-STARTPTS']
            if c.speed!=1:f.append(f'setpts=PTS/{n(c.speed)}')
            f.extend([f'fps={fps}',f'scale={w}:{h}:force_original_aspect_ratio=increase:force_divisible_by=2',f'crop={w}:{h}','setsar=1'])
        for effect in c.effects:
            if effect.enabled and effect.kind not in {'highpass','lowpass','equaliser','compressor','denoise'}:
                visual_effect(f,effect,c,fps,w,h)
        for k in ('brightness','contrast','saturation','gamma','exposure'):
            if k in c.keys and not any(e.enabled and e.kind==k for e in c.effects):
                from .model import Effect
                visual_effect(f,Effect(kind=k,value=CHANNELS[k][2]),c,fps,w,h)
        f.append('format=yuva444p')
        first=self.transitions.get((c.id,False)); last=self.transitions.get((c.id,True))
        sk=expr(c,'scale',fps)
        if first and first.kind=='zoom':
            sk=f'({sk})*(0.7+0.3*clip(t/{n(first.length/fps)},0,1))'
        if sk!='1':
            f.append(f"scale=w='max(2,trunc(iw*({sk})/2)*2)':h='max(2,trunc(ih*({sk})/2)*2)':eval=frame")
        r=expr(c,'rotation',fps)
        if r!='0':f.append(f"rotate='({r})*PI/180':ow='ceil(hypot(iw,ih)/2)*2':oh=ow:c=none")
        alpha=expr(c,'opacity',fps,t='T')
        if first and first.kind=='wipe':
            alpha=f'({alpha})*lte(X/W,clip(T/{n(first.length/fps)},0,1))'
        if alpha!='1':
            if not c.keys.get('opacity') and (first is None or first.kind!='wipe'):
                f.append(f'colorchannelmixer=aa={alpha}')
                f.append('format=yuva444p')
            else:
                f.append(f"geq=lum='lum(X,Y)':cb='cb(X,Y)':cr='cr(X,Y)':a='alpha(X,Y)*({alpha})'")
        if first and first.kind in ('dissolve','fade-in','zoom'):
            f.append(f'fade=t=in:d={n(first.length/fps)}:alpha=1')
        if last:
            f.append(f'fade=t=out:st={n(length-last.length/fps)}:d={n(last.length/fps)}:alpha=1')
        f.append(f'setpts=PTS+{c.start}/{fps}/TB')
        layer=self.graph(f'[{i}:V:0]',f,f'l{idx}')
        local=f'(t-{n(c.start/fps)})'
        x=f'(W-w)/2+W*({expr(c,"x",fps,t=local)})'
        y=f'(H-h)/2+H*({expr(c,"y",fps,t=local)})'
        if first and first.kind in ('slide','push'):
            x+=f'+W*(1-clip({local}/{n(first.length/fps)},0,1))'
        if push:
            other,d=push
            x+=f'-W*clip((t-{n(other.start/fps)})/{n(d/fps)},0,1)'
        return self.graph(prior+layer,[f"overlay=x='{x}':y='{y}':eof_action=pass:repeatlast=0:format=yuv444:enable='gte(t,{n(c.start/fps)})*lt(t,{n((c.start+c.length)/fps)})'"],f'v{idx}')

    def audio(self,c,idx,i):
        fps=self.fps
        f=[f'atrim=start={n(c.source_in/fps)}:duration={n(c.length*c.speed/fps)}','asetpts=PTS-STARTPTS']
        if c.reverse:f.append('areverse')
        f+=tempo(c.speed)
        f+= [f'aresample={self.audio_rate}','aformat=channel_layouts=stereo']
        for e in c.effects:audio_effect(f,e)
        gain=expr(c,'gain',fps)
        f.append(f"volume='pow(10,if(isnan(t),0,{gain})/20)':eval=frame")
        if c.fade_in:f.append(f'afade=t=in:d={n(c.fade_in/fps)}')
        if c.fade_out:f.append(f'afade=t=out:st={n((c.length-c.fade_out)/fps)}:d={n(c.fade_out/fps)}')
        f.append(f'adelay={round(c.start*self.audio_rate/fps)}S:all=1')
        return self.graph(f'[{i}:a:0]',f,f'a{idx}')

    def mix(self, sources, label):
        return self.graph(''.join(sources),[f'amix=inputs={len(sources)}:normalize=0:dropout_transition=0' if len(sources)>1 else 'anull'],label)

    def compile(self):
        d=self.doc; secs=n(self.length/self.fps)
        picture=self.graph('',[f'color=c=black:s={self.w}x{self.h}:r={self.fps}:d={secs}','format=yuv444p'],'base')
        silence=self.graph('',[f'anullsrc=r={self.audio_rate}:cl=stereo:d={secs}'],'silence')
        dry,duck=[],[]; audio_solo=any(t.solo for t in d.tracks if t.kind in ('audio','video'))
        for j,t in enumerate(reversed(d.tracks)):
            aud=[]
            clips=sorted(t.clips,key=lambda c:c.start)
            for k,c in enumerate(clips):
                if c.start>=self.stop or c.start+c.length<=self.start:continue
                idx=f'{j}_{k}'
                v=not t.hidden and t.kind!='audio'
                a=not t.muted and not c.silent and not c.text and (not audio_solo or t.solo)
                if not (v or a):continue
                if c.text:
                    path=self.temp/f'text_{idx}.png'; raster(c.text,self.w,self.h,path)
                    data={'kind':'image','path':path,'audio':False,'duration':0}
                else:
                    try:data=self.media.get(c.asset)
                    except KeyError as exc:raise ValueError(f'Relink missing media for clip: {c.name}') from exc
                if not c.text and data['kind'] not in ({'video','image'} if t.kind=='video' else {'video','audio'}):
                    raise ValueError(f'Media type does not match track: {c.name}')
                a=a and data['audio']; v=v and data['kind']!='audio'
                if not (a or v):continue
                if data['kind']!='image':
                    if (c.source_in+c.length*c.speed)/self.fps > data['duration']+1.5/self.fps:
                        raise ValueError(f'Clip extends beyond source: {c.name}')
                    if c.reverse and c.length*c.speed/self.fps>20:
                        raise ValueError('Reverse is limited to 20 seconds of source per clip')
                path=data['path']
                if self.proxy and self.quality!='full' and data['kind']=='video' and hasattr(self.media,'proxy_path'):
                    prox=self.media.proxy_path(data)
                    if prox.is_file():path=prox
                i=self.inp(path,still=data['kind']=='image')
                if v:
                    nxt=clips[k+1] if k+1<len(clips) else None
                    follow=self.transitions.get((nxt.id,False)) if nxt else None
                    push=(nxt,follow.length) if follow and follow.kind=='push' and nxt.start<c.start+c.length else None
                    picture=self.video(c,idx,i,picture,push)
                if a:aud.append(self.audio(c,idx,i))
            if aud:
                track=self.mix(aud,f'track{j}')
                f=[f'volume={n(10**(t.gain/20))}']
                for e in t.effects:audio_effect(f,e)
                mixed=self.graph(track,f,f'mix{j}')
                if self.proxy:
                    self.g.append(f'{mixed}asplit=2[play{j}][measure{j}]')
                    self.g.append(f'[measure{j}]asetnsamples=n={self.meter_samples}:p=0,'
                                  'astats=metadata=1:reset=1:measure_perchannel=none:measure_overall=Peak_level,'
                                  f'ametadata=print:key=lavfi.astats.Overall.Peak_level:file=meter_{j}.txt,anullsink')
                    self.meter_tracks.append((t.id,j))
                    mixed=f'[play{j}]'
                (duck if t.duck else dry).append(mixed)
        if duck and dry:
            dialog=self.mix([silence,*dry],'dialog')
            self.g.append(dialog+'asplit=2[dialogOut][sidechain]')
            music=self.mix(duck,'music')
            compressed=self.graph(music+'[sidechain]',['sidechaincompress=threshold=0.035:ratio=8:attack=35:release=300'],'ducked')
            audio=self.mix(['[dialogOut]',compressed],'master')
        else:
            audio=self.mix([silence,*dry,*duck],'master')
        st,dur=n(self.start/self.fps),n((self.stop-self.start)/self.fps)
        picture=self.graph(picture,[f'trim=start={st}:duration={dur}','setpts=PTS-STARTPTS',
            f'scale={self.out_w}:{self.out_h}:force_original_aspect_ratio=decrease:force_divisible_by=2',
            f'pad={self.out_w}:{self.out_h}:(ow-iw)/2:(oh-ih)/2',f'fps={self.opt.fps or self.fps}','setsar=1','format=yuv420p'],'vOut')
        audio=self.graph(audio,[f'volume={n(10**(d.master_gain/20))}','alimiter=limit=0.95:level=0:latency=1',
            f'atrim=start={st}:duration={dur}','asetpts=PTS-STARTPTS'],'aOut')
        return ';\n'.join(self.g),picture,audio,dur


def render(doc, media, temp, dest, opt, job, proxy=False,quality="half"):
    c=Compiler(doc,media,temp,opt,proxy,quality)
    graph,v,a,dur=c.compile()
    filterfile=temp/'edit.ffgraph';filterfile.write_text(graph)
    avail=encoders()
    sw=SOFTWARE[opt.video_codec]
    if sw not in avail:raise ValueError(f'{opt.video_codec} software encoder is unavailable on this server')
    hw=HW.get(opt.video_codec) if opt.encoder=='auto' and not proxy else None
    encode=[hw,sw] if hw in avail and Path('/dev/dri/renderD128').exists() else [sw]
    for k,codec in enumerate(encode):
        extra=({'libx264':['-preset','veryfast','-profile:v','high'], 'libx265':['-preset','fast','-tag:v','hvc1','-x265-params','pools=2'],
                'libvpx-vp9':['-deadline','good','-cpu-used','4'], 'libaom-av1':['-cpu-used','6']} .get(codec,[]))
        audio='aac' if opt.audio_codec=='aac' else 'libopus'
        progress=temp/'progress.txt'; progress.unlink(missing_ok=True)
        dest.unlink(missing_ok=True)
        cmd=['ffmpeg','-nostdin','-hide_banner','-v','error','-filter_complex_threads','2','-y',*c.args,
             '-filter_complex_script',str(filterfile),'-map',v,'-map',a,'-c:v',codec,'-threads:v','2',*extra,
             '-b:v',f'{opt.video_kbps}k','-c:a',audio,'-b:a',f'{opt.audio_kbps}k','-t',dur,
             *(['-movflags','+faststart'] if opt.container=='mp4' else []),'-progress',str(progress),str(dest)]
        began=time.monotonic()
        with (temp/'errors.txt').open('wb') as err:
            p=subprocess.Popen(cmd,cwd=temp,stdout=subprocess.DEVNULL,stderr=err)
            try:
                while p.poll() is None:
                    job.check_cancel()
                    if time.monotonic()-began>7200:raise TimeoutError('The edit exceeded the two-hour render timeout')
                    if progress.is_file():
                        with progress.open('rb') as f:
                            f.seek(max(0,progress.stat().st_size-4096)); data=f.read(4096)
                        stamps=re.findall(rb'out_time_us=(\d+)',data)
                        if stamps:job.progress('preview' if proxy else 'encode',min(.97,float(stamps[-1])/1e6/float(dur)))
                    time.sleep(.25)
            finally:
                if p.poll() is None:
                    p.kill();p.wait()
        if not p.returncode and dest.is_file() and dest.stat().st_size:
            if proxy:
                meters={}
                for tid,idx in c.meter_tracks:
                    meter=temp/f'meter_{idx}.txt'
                    if meter.is_file():
                        values=re.findall(rb'lavfi\.astats\.Overall\.Peak_level=(-?\d+(?:\.\d+)?|-inf)',meter.read_bytes())
                        meters[tid]=[round(min(1,10**(float(x)/20)),4) for x in values[:700]]
                (temp/'meters.json').write_text(json.dumps({'step':c.meter_samples/c.audio_rate,'tracks':meters}))
            return
        with (temp/'errors.txt').open('rb') as f:
            f.seek(max(0,(temp/'errors.txt').stat().st_size-1800)); job.log(f.read(1800).decode(errors='replace'))
        if k+1<len(encode):job.progress('switching to software encode',0)
    raise ValueError('FFmpeg could not encode this edit. Check the render job log.')
