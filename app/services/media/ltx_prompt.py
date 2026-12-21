"""Deterministic LTX-2.3 prompt prose. No model call or mutation of the saved scene."""
from __future__ import annotations

import re


# Subject and action lead, then camera, scene/light and sound. For spoken material,
# the source must explicitly provide the speaker/line; project narration is not dialogue.
_SHOT_STYLES = (
    (r'\b(?:aerial|landscapes?|ridges?|valleys?|waterfalls?|mountains?|horizons?)\b',
     'A wide camera drifts steadily forward, holding enough of the landscape in view to show its scale.',
     'Soft directional light separates foreground from distance; texture and depth stay visible.'),
    (r'\b(?:bottle|product|serum|ceramic|centrepiece|centerpiece|ornament|still life|table setting)\b',
     'The camera glides slowly inward at subject level, keeping its surface in focus while the background falls softly out of focus.',
     'Soft side light brings out texture and reflections without shifting during the shot.'),
    (r'\b(?:walks?|walking|runs?|running|steps?|rides?|riding)\b',
     'The camera tracks alongside at eye level at a steady pace, keeping the action legible and the surroundings in frame.',
     'The light stays consistent as the subject moves through the setting.'),
)
_DEFAULT_CAMERA = 'The camera makes a slow, steady push in, keeping the main action and enough of its surroundings in frame.'
_DEFAULT_LIGHT = 'Soft, consistent light separates the subject from the background and keeps its details clear.'
_CAMERA_CUE = re.compile(r'\b(?:camera|tracking shot|dolly|pan(?:s|ning)?|tilt(?:s|ing)?|close[- ]up|aerial shot)\b', re.I)
_LIGHT_CUE = re.compile(r'\b(?:daylight|sunlight|sunrise|sunset|dusk|dawn|lamp|lighting|neon|backlit|moonlight|candlelight|lit by|window light)\b', re.I)


def _sentence(text: str) -> str:
    return text if text[-1] in '.!?…' else text + '.'


def _bounded_words(value: str, utf16_units: int) -> str:
    text = ' '.join(value.replace('\x00', ' ').split())
    code = text.encode('utf-16-le', 'replace')
    if len(code) <= utf16_units * 2:
        return text
    prefix = code[:utf16_units * 2].decode('utf-16-le', 'ignore')
    return prefix.rsplit(' ', 1)[0] if ' ' in prefix else prefix


def cinematic_scene_visual(visual: str, *, script_words: str = '', search_description: bool = False) -> str:
    """Draft a cinematic visual for a narrated Shorts beat (generated audio off).

    Explicit visual direction keeps precedence; camera/light defaults describe the
    shot, not new people, events or claims. Do not turn the saved voiceover into
    on-camera dialogue, or add audible effects to a muted asset.
    """
    # Leave room for the scene's actual script words and guidance under 1,500 units.
    visual = _bounded_words(visual, 690)
    script_words = _bounded_words(script_words, 380)
    same_as_script = bool(visual and visual.casefold().rstrip('.!?') == script_words.casefold().rstrip('.!?'))
    if visual and not same_as_script:
        opening = ('Frame the main subject clearly in its surroundings: ' + visual
                   if search_description else visual[0].upper() + visual[1:])
    elif script_words:
        opening = ''
    else:
        opening = 'Hold on one clear subject in a simple, uncluttered setting'
    camera, light = _DEFAULT_CAMERA, _DEFAULT_LIGHT
    for expression, movement, lighting in _SHOT_STYLES:
        if re.search(expression, visual, re.I):
            camera, light = movement, lighting
            break
    lines = [_sentence(opening)] if opening else []
    if script_words:
        lines.append(_sentence('Illustrate this beat from the script visually, not as speech or on-screen text: ' + script_words))
    if not _CAMERA_CUE.search(visual):
        lines.append(camera)
    if not _LIGHT_CUE.search(visual):
        lines.append(light)
    lines.append('One continuous vertical shot, with no cuts, on-screen text, captions, logos or added narration.')
    return ' '.join(lines)


def cinematic_script_scene(narration: str) -> str:
    """Use the current saved narration as the sole source for the automatic subject."""
    words = _bounded_words(narration, 1000)
    if not words:
        return ''
    camera, light = _DEFAULT_CAMERA, _DEFAULT_LIGHT
    for expression, movement, lighting in _SHOT_STYLES:
        if re.search(expression, words, re.I):
            camera, light = movement, lighting
            break
    return ' '.join((
        _sentence('Illustrate this script beat visually, without speaking or displaying these words: ' + words),
        camera, light,
        'One continuous vertical shot, with no cuts, on-screen text, captions, logos or added narration.',
    ))
