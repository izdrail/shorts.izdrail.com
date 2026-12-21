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


def _legacy_script_scene(narration: str) -> str:
    """Exact prior payload for recognizing already-recorded requests only."""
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


# Source prose selects a visual treatment; it is never interpolated into the prompt.
# Use illustrative action and recognizable props rather than asserting unrecorded events.
_VISUAL_BEATS = tuple((re.compile(matcher, re.I), shot) for matcher, shot in (
    (r"\b(?:anglo[- ]saxons?|wessex|mercian|mercia|alfred the great|late saxon)\b",
     'An early medieval Anglo-Saxon ruler stands beside a wooden table in a timber hall and studies a small parchment roll in warm hearthlight'),
    (r"\b(?:kingdom|reign(?:ed|s)?|monarch|king|queen|coronation|dynasty)\b",
     'A ruler in period dress confers silently with an adviser beside a rough wooden table in a dim council chamber'),
    (r"\b(?:siege|battlefield|battle|soldiers?|infantry|cavalry|invad(?:e|es|ed|ing)|warriors?)\b",
     'Figures carrying worn field equipment move cautiously across muddy ground beneath an overcast sky, seen from a distance'),
    (r"\b(?:moon|lunar|earth orbit|astronauts?|satellites?|spacecraft|planet(?:ary|s)?|galax(?:y|ies))\b",
     'A curved, sunlit surface drifts across frame against dark space while the camera slowly reveals its shadowed edge'),
    (r"\b(?:river|canal|floodplain|stream|waterfall|lake|reservoir)\b",
     'Water moves past reeds and rounded stones while the camera tracks along the bank in soft daylight'),
    (r"\b(?:oceans?|seas?|ships?|sail(?:s|ed|ing)?|coast(?:al)?|harbou?r|boats?)\b",
     'A low moving shot follows ripples across open water as a vessel passes slowly in the middle distance'),
    (r"\b(?:forest|woods?|woodland|trees?|canopy|habitat|wildlife)\b",
     'The camera moves between trees at ground level as a breeze stirs leaves and patches of light shift across the forest floor'),
    (r"\b(?:mountains?|ridges?|valleys?|terrain|cliffs?|landscapes?|hills?)\b",
     'A wide camera drifts toward a layered ridge as clouds move slowly across the distant slopes'),
    (r"\b(?:market|pricing|trade|currency|savings|inflation|budget|coins?)\b",
     'Hands arrange a small set of coins and plain objects across a market counter, with the movement visible in a close-up'),
    (r"\b(?:scientists?|experiment|laborator(?:y|ies)|researchers?|microscopes?)\b",
     'A researcher in a quiet laboratory carefully places a sample beneath a microscope, lit by a soft desk lamp'),
    (r"\b(?:roads?|traffic|logistics|trucks?|lorries|driv(?:er|ing)|deliver(?:y|ies)|transport)\b",
     'A vehicle follows a bend in a road while the camera tracks parallel from the roadside in steady daylight'),
    (r"\b(?:software|smartphones?|documents?|computers?|laptops?|coding|digital|online|apps?)\b",
     'At a softly lit desk, hands move between a keyboard and an unobtrusive device with the display blurred and turned away'),
    (r"\b(?:washing|cleans?|cleaning|gutters?|drains?|rainwater|roof)\b",
     'A close shot follows water running over a worked surface as a gloved hand clears loose debris in daylight'),
    (r"\b(?:recipe|cook(?:s|ing|ed)?|kitchen|flour|bakes?|baking|chef)\b",
     'Hands prepare ingredients on a wooden kitchen counter while light from a nearby window catches the moving utensils'),
    (r"\b(?:offices?|meeting|team|agreements?|decisions?|planning|negotiate)\b",
     'Two people review unmarked sheets across a wooden table, pointing to the same area as light falls across their hands'),
))
_NEUTRAL_VISUAL = 'In a quiet interior, two hands move a plain object into a patch of daylight as the camera draws closer'
_SILENT_VERTICAL = 'One continuous vertical shot, with no cuts, on-screen text, captions, logos or added narration.'


def cinematic_script_scene(narration: str) -> str:
    """Draft a visual shot from the saved beat, without copying its prose."""
    words = _bounded_words(narration, 1000)
    if not words:
        return ''
    shot = next((visual for pattern, visual in _VISUAL_BEATS if pattern.search(words)), _NEUTRAL_VISUAL)
    camera, light = _DEFAULT_CAMERA, _DEFAULT_LIGHT
    for expression, movement, lighting in _SHOT_STYLES:
        if re.search(expression, shot, re.I):
            camera, light = movement, lighting
            break
    lines = [_sentence(shot)]
    if not _CAMERA_CUE.search(shot):
        lines.append(camera)
    if not _LIGHT_CUE.search(shot):
        lines.append(light)
    lines.append(_SILENT_VERTICAL)
    return ' '.join(lines)
