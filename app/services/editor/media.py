"""Adapter for existing generated media and the editor's general-purpose imports."""
from __future__ import annotations

import json
import math
import mimetypes
import os
import re
import subprocess
import tempfile
import time
from contextlib import suppress
from pathlib import Path

from PIL import Image, ImageOps

from .model import uid

TYPES = {'.png':'png_pipe', '.jpg':'jpeg_pipe', '.jpeg':'jpeg_pipe', '.webp':'webp_pipe',
         '.mp4':'mov', '.mov':'mov', '.m4v':'mov', '.m4a':'mov', '.webm':'matroska', '.mkv':'matroska',
         '.wav':'wav', '.mp3':'mp3', '.flac':'flac', '.ogg':'ogg', '.opus':'ogg'}
IMAGES = {'.png', '.jpg', '.jpeg', '.webp'}
FORMATS = ', '.join(TYPES)


def tool(command, timeout=25):
    return subprocess.run(command, check=True, capture_output=True, timeout=timeout)


def probe(path):
    path = Path(path)
    suffix = path.suffix.lower()
    if suffix not in TYPES or not path.is_file() or path.stat().st_size == 0:
        raise ValueError(f'Choose a supported non-empty media file: {FORMATS}')
    try:
        if suffix in IMAGES:
            with Image.open(path) as im:
                w, h = im.size
                expected={'.jpg':'JPEG','.jpeg':'JPEG','.png':'PNG','.webp':'WEBP'}[suffix]
                if im.format!=expected or not 1 <= w*h <= 32_000_000:
                    raise ValueError('Unsupported image')
                im.verify()
            return dict(kind='image', width=w, height=h, duration=0, fps='', audio=False, codec=suffix[1:])
        r = tool(['ffprobe','-v','error','-protocol_whitelist','file,pipe','-f',TYPES[suffix],'-show_entries',
                  'format=duration:stream=codec_type,codec_name,width,height,avg_frame_rate:stream_disposition=attached_pic',
                  '-of','json',str(path)], 15)
        info = json.loads(r.stdout)
        seconds = float(info['format']['duration'])
        if not math.isfinite(seconds) or not 0 < seconds <= 14400:
            raise ValueError('Media duration unsupported')
        audio = next((x for x in info['streams'] if x['codec_type']=='audio'), None)
        video = next((x for x in info['streams'] if x['codec_type']=='video' and not x.get('disposition',{}).get('attached_pic')), None)
        if video and not 1 <= video['width']*video['height'] <= 36_000_000:
            raise ValueError('Video resolution unsupported')
        if not (audio or video):
            raise ValueError('No supported video or audio stream')
        v = video or {}
        return dict(kind='video' if video else 'audio', width=v.get('width',0), height=v.get('height',0),
                    duration=seconds, fps=v.get('avg_frame_rate',''), audio=bool(audio), codec=(video or audio)['codec_name'])
    except (OSError, subprocess.SubprocessError, KeyError, TypeError, ValueError, Image.DecompressionBombError) as e:
        raise ValueError('Could not read a supported media stream') from e


class Media:
    def __init__(self, ctx):
        self.db = ctx.db
        self.lib = ctx.pipeline.lib
        self.root = ctx.settings.root / 'editor-media'
        self.root.mkdir(exist_ok=True, parents=True)
        self.limit = ctx.settings.max_upload_mb*1024**2

    def _inside(self, path, root):
        return path.is_file() and root.resolve() in path.resolve().parents

    def get(self, aid):
        if not re.fullmatch(r'[a-f0-9]{12}|e_[a-f0-9]{32}', aid):
            raise KeyError(aid)
        if aid.startswith('e_'):
            with self.db.conn() as c:
                r = c.execute('SELECT data FROM editor_media WHERE id=?', (aid,)).fetchone()
            if not r:
                raise KeyError(aid)
            data = json.loads(r[0]); data['path'] = self.root / data['file']
            if not self._inside(data['path'], self.root):
                raise KeyError(aid)
            return data
        r = self.lib.get(aid)
        if not r:
            raise KeyError(aid)
        path = Path(r['path'])
        if not self._inside(path, self.lib.root):
            raise KeyError(aid)
        if r['kind'] == 'image':
            details = dict(kind='image',width=r['width'],height=r['height'],duration=0,fps='',audio=False,codec=path.suffix[1:])
        else:
            try:
                raw = json.loads(path.with_suffix('.video.json').read_text())
                details = dict(kind='video',width=raw['width'],height=raw['height'],duration=raw['duration_seconds'],
                               fps=raw['fps'],audio=raw['has_audio'],codec='h264')
            except (OSError, ValueError, KeyError):
                details = probe(path)
        return dict(details, id=aid, title=r['title'] or path.stem, path=path, source=r['source'] or 'library')

    def public(self, d):
        aid=d['id']
        return {**{k:v for k,v in d.items() if k not in ('path','file')},
                'url':f'/api/editor/media/{aid}/file',
                'thumb':f'/api/editor/media/{aid}/thumb' if d['kind'] != 'audio' else None,
                'proxy':self.proxy_path(d).is_file() if d['kind'] == 'video' else False}

    def search(self, query, kind, limit, offset):
        like = '%' + query.lower().replace('\\','\\\\').replace('%','\\%').replace('_','\\_') + '%'
        with self.db.conn() as c:
            rows=c.execute('''SELECT id FROM (
                SELECT id,lower(title) title,kind,source,created_at created FROM assets
                UNION ALL SELECT id,lower(json_extract(data,'$.title')),json_extract(data,'$.kind'),
                json_extract(data,'$.source'),created FROM editor_media)
                WHERE title LIKE ? ESCAPE '\\' AND (?='' OR kind=? OR (?='generated' AND source LIKE 'ai-%'))
                ORDER BY created DESC LIMIT ? OFFSET ?''', (like,kind,kind,kind,limit,offset)).fetchall()
        out=[]
        for r in rows:
            with suppress(KeyError,ValueError):
                out.append(self.public(self.get(r['id'])))
        return out

    def add(self, file, name, source='upload'):
        suffix = Path(name).suffix.lower()
        if suffix not in TYPES:
            raise ValueError(f'Unsupported file. Import {FORMATS}')
        aid = 'e_' + uid()
        dest = self.root / (aid + suffix)
        try:
            with dest.open('xb') as o:
                count = 0
                for chunk in iter(lambda:file.read(1024**2), b''):
                    count += len(chunk)
                    if count > self.limit:
                        raise OverflowError('File exceeds the configured upload limit')
                    o.write(chunk)
            info = probe(dest)
            data = dict(info, id=aid, file=dest.name, title=Path(name).name[:120], source=source)
            with self.db.conn() as c:
                c.execute('INSERT INTO editor_media VALUES(?,?,?)',(aid,json.dumps(data),time.time()))
            return self.public(data)
        except BaseException:
            dest.unlink(missing_ok=True)
            raise

    def thumb(self, d):
        if d['kind']=='image' and not d['id'].startswith('e_'):
            return d['path']
        if d['kind']=='video' and not d['id'].startswith('e_'):
            generated = d['path'].with_suffix('.poster.jpg')
            if self._inside(generated,self.lib.root):
                return generated
        dest=self.root / (d['id']+'.thumb.jpg')
        if not dest.is_file():
            with tempfile.TemporaryDirectory(dir=self.root) as w:
                temp=Path(w)/'thumb.jpg'
                if d['kind']=='image':
                    with Image.open(d['path']) as im:
                        im = ImageOps.exif_transpose(im).convert('RGB')
                        im.thumbnail((480,480))
                        im.save(temp,quality=80)
                else:
                    tool(['ffmpeg','-nostdin','-v','error',*inputs(d['path']),'-map','0:V:0',
                          '-vf','scale=480:480:force_original_aspect_ratio=decrease','-frames:v','1',str(temp)])
                os.replace(temp,dest)
        return dest

    def proxy_path(self,d):
        return self.root/(d['id']+'.proxy.mp4')


def inputs(path):
    fmt=TYPES[path.suffix.lower()]
    return ['-threads','2','-protocol_whitelist','file,pipe','-f',fmt,
            *(['-enable_drefs','0'] if fmt=='mov' else []),'-i',str(path)]


def content_type(d):
    return mimetypes.guess_type(d['path'].name)[0] or 'application/octet-stream'
