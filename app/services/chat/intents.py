"""Turn a chat message into one structured intent. Rules first (fast, deterministic, testable); the LLM only
classifies what the rules could not, and its answer is validated against the same whitelist."""
from __future__ import annotations
import re
from dataclasses import dataclass, field

KINDS = {
    "regenerate_all", "regenerate_images", "replace_image", "change_voice", "set_duration", "shorter", "longer",
    "captions", "music", "style", "image_style", "change_intro", "edit_script", "status", "stop", "retry", "help",
    "queue", "list_projects", "open_project", "download", "duplicate", "list_voices", "preview_voice",
    "music_list", "music_search", "music_pick", "settings_show", "settings_set", "delete_project",
    "rename", "scene_say", "sfx", "colours", "project_info", "smalltalk", "clarify_edit",
    "music_volume", "library_asset", "library_info", "new_project", "music_youtube", "image_model", "scene_move",
    "undo", "voice_speed", "scene_remove", "scene_add", "revoice", "upload_voice", "files",
    "video_style", "video_style_preview", "look", "music_mood",
}
ORD = {"first": 1, "1st": 1, "second": 2, "2nd": 2, "third": 3, "3rd": 3, "fourth": 4, "4th": 4, "fifth": 5, "5th": 5,
       "sixth": 6, "6th": 6, "seventh": 7, "7th": 7, "eighth": 8, "8th": 8, "ninth": 9, "9th": 9, "tenth": 10, "10th": 10,
       "last": -1, "final": -1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8}
STYLES = {  # direction word -> prompt words appended to every image prompt
    "cinematic": "cinematic still, dramatic lighting, shallow depth of field, film grain",
    "dramatic": "dramatic lighting, high contrast, moody",
    "dark": "dark moody low-key lighting, deep shadows",
    "darker": "dark moody low-key lighting, deep shadows",
    "bright": "bright airy natural light, high key",
    "brighter": "bright airy natural light, high key",
    "minimal": "minimalist composition, clean background, lots of negative space",
    "minimalist": "minimalist composition, clean background, lots of negative space",
    "vintage": "vintage film photograph, faded colours, grain",
    "realistic": "photorealistic, natural light, sharp detail",
    "photorealistic": "photorealistic, natural light, sharp detail",
    "cartoon": "flat colour cartoon illustration, bold outlines",
    "futuristic": "futuristic, neon accents, sleek",
    "warm": "warm golden tones, soft light",
    "warmer": "warm golden tones, soft light",
    "cold": "cool blue tones, crisp light",
    "colorful": "vivid saturated colours, vibrant palette",
    "colourful": "vivid saturated colours, vibrant palette",
    "vibrant": "vivid saturated colours, vibrant palette",
}


@dataclass
class Intent:
    kind: str
    args: dict = field(default_factory=dict)
    source: str = "rules"  # rules | llm


# word -> name keywords to look for in the Audio Library (it has file names only, no mood tags)
MUSIC_MOODS = {
    "dramatic": ["dramatic", "epic", "tension", "cinematic", "intense"],
    "epic": ["epic", "heroic", "cinematic", "trailer", "powerful"],
    "cinematic": ["cinematic", "epic", "film", "trailer"],
    "tense": ["tension", "suspense", "dark", "thriller"],
    "suspense": ["suspense", "tension", "thriller", "dark"],
    "calm": ["calm", "peaceful", "relax", "gentle", "ambient"],
    "chill": ["chill", "relax", "lofi", "calm"],
    "relaxing": ["relax", "calm", "peaceful", "ambient"],
    "upbeat": ["upbeat", "happy", "fun", "energetic", "bright"],
    "happy": ["happy", "upbeat", "fun", "bright"],
    "energetic": ["energetic", "upbeat", "drive", "power"],
    "sad": ["sad", "melancholy", "emotional", "piano"],
    "emotional": ["emotional", "piano", "sad", "inspiring"],
    "inspiring": ["inspiring", "inspirational", "uplifting", "hope"],
    "mysterious": ["mystery", "mysterious", "dark", "ambient"],
}


def _num_scene(t: str) -> int | None:
    m = re.search(r"\b(?:scene|image|picture|photo|visual|shot|slide)\s*(?:#|no\.?|number)?\s*(\d{1,2})\b", t)
    if m:
        return int(m.group(1))
    m = re.search(r"\b(?:scene|image|picture|photo|visual|shot|slide)\s+(\w+)\b", t)
    if m and m.group(1) in ORD:
        return ORD[m.group(1)]  # "scene one" with the ordinal after the noun
    m = re.search(r"\b(\d{1,2})(?:st|nd|rd|th)\s+(?:scene|image|picture|photo|visual|shot|one)\b", t)
    if m:
        return int(m.group(1))
    for w, n in ORD.items():
        if re.search(rf"\b{w}\s+(?:scene|image|picture|photo|visual|shot|one)\b", t):
            return n
    return None


def _seconds(t: str) -> int | None:
    m = re.search(r"\b(\d{1,3})\s*(?:-?\s*)(s|sec|secs|second|seconds)\b", t)
    if m:
        return int(m.group(1))
    m = re.search(r"\b(\d{1,2}(?:\.\d)?)\s*(?:-?\s*)(m|min|mins|minute|minutes)\b", t)
    if m:
        return int(float(m.group(1)) * 60)
    return None


def spoken_seconds(text: str) -> int | None:
    """An explicit duration spoken in any message, e.g. 'a 20 second short about tides'."""
    return _seconds(text.lower())


def _quoted(text: str) -> str:
    m = re.search(r"[\"“«](.+?)[\"”»]", text, re.S) or re.search(r"(?:to|with|:)\s+[\"']?(.{12,})$", text, re.S)
    return m.group(1).strip() if m else ""


def _look_intent(t: str) -> "Intent | None":
    """Tone-based look recommendations: "recommend a style", "surprise me", "use the recommended look", "use look 2".
    A look is a video style + palette + transitions. Runs before _video_style_intent so "which style do you recommend" is not read as the style list."""
    if len(t.split()) > 14 or re.search(r"\bimages?\b|\bpictures?\b|\bphotos?\b", t):
        return None
    m = re.search(r"\b(?:use|apply|go with|take|pick|choose)\b.*\b(?:recommended|suggested|recommendation|option|look)\b\s*#?(\d)?", t)
    if m and re.search(r"\b(recommended|suggested|recommendation|look \d|option \d)\b", t):
        return Intent("look", {"mode": "apply", "n": int(m.group(1)) if m.group(1) else 1})
    if re.fullmatch(r"(shuffle|re-?roll|randomi[sz]e)( it)?[.!]?", t) or \
            re.search(r"\b(surprise me|shuffle|re-?roll|randomi[sz]e|random)\b.*\b(style|look|colou?rs?)\b", t) or \
            re.search(r"\b(style|look)\b.*\b(surprise me|at random|randomly)\b", t):
        return Intent("look", {"mode": "surprise"})
    if re.search(r"\b(recommend|suggest)\b.*\b(style|look|template)\b", t) or \
            re.search(r"\b(style|look)\b.*\b(recommend|suggest)\w*\b", t) or \
            re.search(r"\b(which|what)\b.*\b(style|look)\b.*\b(fit|fits|suit|suits|match|matches|best|right)\b", t) or \
            re.search(r"\bmatch\b.*\b(style|look)\b.*\b(tone|script|text|mood)\b", t) or \
            re.search(r"\b(style|look)\b.*\b(by|for|from|based on)\b.*\b(tone|mood)\b", t):
        return Intent("look", {"mode": "recommend"})
    return None


def _video_style_intent(t: str) -> "Intent | None":
    """Video styles (the registry in styles/registry.json): list them, ask which one is on, preview one, or switch.
    Must run before the image-style rules, because style names such as "cinematic documentary" contain image-style words."""
    if len(t.split()) > 16:
        return None
    if re.search(r"\bimages?\b|\bpictures?\b|\bphotos?\b", t):
        return None
    if re.search(r"\b(list|show|browse|see|what|which|available|any|more)\b", t) and re.search(r"\b(video )?(styles|templates)\b", t) \
            and not re.search(r"\b(use|switch|apply|preview)\b", t):
        return Intent("project_info", {"field": "video_styles"})
    if re.search(r"\b(what|which)\b.*\b(video style|template)\b", t) and re.search(r"\b(is|am i|are we|does|in use|using)\b", t):
        return Intent("project_info", {"field": "video_style"})
    try:
        from app.services.styles import load_registry
        entries = load_registry(None)
    except Exception:  # noqa: BLE001 - a broken registry must never break the chat
        entries = []
    norm = lambda x: re.sub(r"[^a-z0-9]+", " ", x.lower()).strip()
    tn = " " + norm(t) + " "
    hit = None
    for e in sorted(entries, key=lambda e: -len(e.name)):  # longest name first: "minimal cinematic" before "cinematic"
        for cand in (norm(e.name), norm(e.id)):
            if cand and f" {cand} " in tn:
                hit = e
                break
        if hit:
            break
    explicit = re.search(r"\b(video style|template)\b", t)
    if hit:
        if re.search(r"\b(preview|demo|sample|example)\b", t) or re.search(r"\bshow( me)?\b.*\b(style|template|look)\b", t) \
                or re.search(r"\bwhat does\b.*\blook like\b", t):
            return Intent("video_style_preview", {"id": hit.id})
        if re.search(r"\b(use|switch|apply|set|change|go|try|pick|choose|select|make|render|restyle)\b", t) and (
                explicit or re.search(r"\b(style|look|template)\b", t) or len(t.split()) <= 8):
            return Intent("video_style", {"id": hit.id})
        return None
    mu = re.search(r"\b(?:use|switch to|apply|try|pick|choose|select)\s+(?:the\s+)?(.+?)\s+(?:video style|template)\b", t)
    if mu:
        return Intent("video_style", {"id": "", "name": mu.group(1)})
    return None


def parse_rules(text: str) -> Intent | None:
    raw = text.strip()
    t = " ".join(raw.lower().split())
    if not t:
        return None
    if re.fullmatch(r"(stop|cancel|abort|halt)( (it|this|everything|the job|generation|the queue|all))?[.!]?", t) or \
            re.fullmatch(r"clear (all )?(the )?(jobs|queue)[.!]?", t):
        return Intent("stop")
    if re.fullmatch(r"(retry|try again|re-?try (that|it|the failed step)?|run it again)[.!]?", t):
        return Intent("retry")
    if re.fullmatch(r"(undo|undo that|undo it|undo the last change|revert|revert that|take that back|go back)[.!]?", t):
        return Intent("undo")
    if re.search(r"\b(that didn'?t work|it'?s broken|still broken|that looks wrong|this isn'?t right|that'?s not right)\b", t) or \
            re.fullmatch(r"(undo that twice|revert everything|bring back the old version)[.!]?", t):
        return Intent("project_info", {"field": "undo_info"})  # offering the undo is the useful honest answer
    if re.fullmatch(r"(no sound|there'?s no sound|can'?t hear anything|can'?t hear it|no audio)[.!]?", t):
        return Intent("project_info", {"field": "voice_volume"})  # narration level is fixed; music volume is adjustable
    if re.search(r"\bwhat did (i|you|we) (just )?(change|do)\b", t) or \
            re.search(r"\bwhat was the last (thing|change)\b", t) or \
            re.fullmatch(r"(undo twice|undo undo( undo)?)[.!]?", t):
        return Intent("project_info", {"field": "undo_info"})
    lk = _look_intent(t)
    if lk:
        return lk
    vs = _video_style_intent(t)
    if vs:
        return vs
    if re.search(r"\bqueue\b", t) and re.search(r"\b(status|show|what|how|list|left)\b", t):
        return Intent("queue")
    if re.search(r"\b(how('?s| is) it going|status|progress|are (you|we) (done|finished)|"
                 r"is (it|the (video|short)) (ready|done|finished)( yet)?|"
                 r"(done|finished|ready) yet|what('?s| is) happening|how far (are we|along)( are we)?|any update|"
                 r"where are we at|still working|how long (will it take|is left|to go)|eta|when will it be done|are we there yet)\b", t) and len(t) < 60:
        return Intent("status")
    if re.fullmatch(r"(who are you|what are you|are you a robot|are you an ai|are you human)[.?]?", t):
        return Intent("project_info", {"field": "persona"})
    if re.search(r"\b(weather|forecast|news|sports? score|joke)\b", t) and len(t) < 40:
        return Intent("project_info", {"field": "out_of_scope"})
    if re.fullmatch(r"(hi|hello|hey|yo|hiya|good (morning|afternoon|evening)|morning|afternoon|evening)[.!]?", t):
        return Intent("smalltalk", {"tone": "greeting"})
    if re.fullmatch(r"(thanks( a lot| so much| very much)?|thank you( very much| so much| a lot)?|thx|ta|cheers( mate)?|much appreciated)[.!]?", t):
        return Intent("smalltalk", {"tone": "thanks"})
    if re.fullmatch(r"(great|nice|cool|awesome|amazing|perfect|lovely|brilliant|sounds good|got it|understood|love it|this is great|that'?s great|ok(ay)?( cool)?|nice one|yes|yep|yeah|good|no|nope|nah|never mind|forget it|wait|hold on|bye|goodbye|see you|later|good night|good job|well done|that worked)[.!]?", t):
        return Intent("smalltalk", {"tone": "ack"})
    pst = re.search(r"\b(?:how'?s|is)\s+(?:the\s+|my\s+)?(.+?)\s+(?:doing|going|coming along|done|finished|ready)(?:\s+yet)?[.?!]?$", raw, re.I) or \
        re.search(r"\bhow long (?:left )?(?:on|for|until)\s+(?:the\s+)?(.+?)[.?!]?$", raw, re.I)
    if pst:
        subj = re.sub(r"\s+(video|short|project|one)$", "", pst.group(1).strip().lower())
        if subj not in ("it", "this", "the video", "the short", "video", "short"):
            return Intent("project_info", {"field": "project_status", "name": subj})
    if re.fullmatch(r"(louder|quieter|softer|turn it up|turn it down|turn the volume up|turn the volume down|volume up|volume down)( please)?[.!]?", t):
        return Intent("project_info", {"field": "voice_volume"})
    if re.fullmatch(r"(?:about |around |roughly )?a minute( long)?( please)?[.!]?", t):
        return Intent("set_duration", {"seconds": 60})
    if re.search(r"\bwhat('?s| is)( the)? default (voice|model|style)\b", t):
        return Intent("settings_show")
    if re.fullmatch(r"(surprise me|make me something|make something)[.!]?", t):
        return Intent("new_project", {"topic": ""})
    if re.fullmatch(r"(what'?s|whats) playing[.?]?", t):
        return Intent("project_info", {"field": "music"})
    if re.search(r"^(help|commands|what can you do|\?)\b", t):
        return Intent("help")
    if re.fullmatch(r"(what'?s |whats |show |check )?(the )?(queue|job queue)( like)?[.?]?", t) or \
            re.fullmatch(r"(anything|is anything|something|what are you) (running|generating|working on|cooking|in progress)[.?]?", t) or \
            (re.search(r"\b(queue|jobs)\b", t) and re.search(r"\b(running|queued|active|show|list|what|how many|left)\b", t)
             and len(t) < 60):
        return Intent("queue")
    if re.search(r"\bwhat (videos|shorts|projects) do (i|you) have\b", t):
        return Intent("list_projects")
    if re.search(r"\b(list|show|what are|how many|count)\b.*\b(shorts|videos|projects)\b", t) or \
            re.fullmatch(r"((my|all)\s+)*(shorts|videos|projects)[.?]?", t):
        return Intent("list_projects")
    m = re.fullmatch(r"(?:(?:give|send|show|get) me|show|get|download|where'?s|where is|i want|can i (?:have|get))\s+(?:the |my |a )?"
                     r"(thumbnail|thumb|cover(?: image| picture)?|srt|subtitles? file|captions? file|report)(?: (?:file|image|picture))?(?: please)?[.?!]?", t)
    if m:
        w = m.group(1)
        return Intent("files", {"which": "thumbnail" if w.startswith(("thumb", "cover")) else "report" if w == "report" else "srt"})
    if re.fullmatch(r"(?:watch|play|see|show(?: me)?|view|save|download|export|preview)(?:\s+(?:it|me|the|this|my|final|video|short|result|file|mp4))*(\s+please)?[.!]?", t) or \
            re.search(r"\b(give me|send me|i want) (the )?(zip|mp4|file|video)\b", t) or \
            re.search(r"\bwhere'?s my (video|short|mp4)\b", t):
        return Intent("download")
    mo = re.search(r"\b(?:open|show me|go to|take me to)\s+(?:the\s+)?(.+?)[.!]?$", raw, re.I)
    if mo and len(t) < 60 and not re.search(r"\b(scene|images?|pictures?|photos?|script|colou?rs?)\b", t) \
            and not re.search(r"\b(library images?|library photos?)\b", t):
        tgt = re.sub(r"\s+(video|short|project|one)$", "", mo.group(1).strip(), flags=re.I)
        if re.search(r"\b(queue|jobs)\b", tgt.lower()):
            return Intent("queue")
        if re.search(r"\bsettings?\b", tgt, re.I):
            return Intent("settings_show")
        if re.search(r"\b(music|tracks?|songs?)\b", tgt, re.I):
            return Intent("music_list")
        if re.search(r"\bvoices?\b", tgt, re.I):
            return Intent("list_voices")
        if re.search(r"\blibrary\b", tgt, re.I):
            return Intent("library_info")
        return Intent("open_project", {"title": tgt})
    if re.search(r"\bhow many words\b|\bword count\b|\bhow many words (are|is) (in )?(it|this|the (script|short|video))\b", t) and len(t) < 60:
        return Intent("project_info", {"field": "words"})
    if re.fullmatch(r"(what'?s|whats|what is|show me|read me|tell me) (the |my |this )?(short'?s? )?(hook|opening( line)?|intro(duction)?|first line)[.?!]?", t):
        return Intent("project_info", {"field": "hook"})
    if re.search(r"\b(show|read|what'?s|whats|see|view|export|tell me)\b", t) and \
            re.search(r"\b(the )?(script|narration|voice ?-?over)\b", t) and len(t) < 60:
        return Intent("project_info", {"field": "script"})
    if re.search(r"\b(download|export)\b", t) and len(t) < 60:
        return Intent("download")
    if (re.search(r"\b(duplicate|make a copy|clone)\b", t) and re.search(r"\b(this|it|short|video|project)\b", t)) or \
            re.search(r"\bmake\s+(another|a)\s+copy\b", t):
        return Intent("duplicate")
    if re.search(r"\b(regenerate|redo|remake|recreate|start over|from scratch)\b.*\b(everything|all|whole|entire|video|short)\b", t) \
            or re.search(r"\b(whole thing|all of it|it all)\b.*\bagain\b", t) \
            or re.fullmatch(r"(regenerate|redo|remake|start over|start from scratch|do it again)( it)?[.!]?", t):
        return Intent("regenerate_all")
    if re.search(r"\b(change|edit|rewrite|redo|replace|new)\b.*\b(intro|introduction|opening|hook|beginning)\b", t):
        return Intent("change_intro", {"text": _quoted(raw), "instruction": raw})
    if re.search(r"\blibrary\b", t) and re.search(r"\b(show|list|what|how many|see)\b", t):
        return Intent("library_info")
    if re.fullmatch(r"(show|see|view)( me)?( my| the| all)? ?(images|photos|pictures)[.?]?", t):
        return Intent("library_info")
    if re.search(r"\b(delete|remove)\b.*\b(library)\b", t) or re.fullmatch(r"(clear|empty)( the)? library[.!]?", t):
        return Intent("project_info", {"field": "library_delete"})
    if (re.search(r"\blibrary\b", t) or re.search(r"\b(?:use|place|put|add|set)\s+(?:the\s+|a\s+|an\s+|my\s+)(\w+\s+)?(?:image|photo|picture)\b", t)) \
            and re.search(r"\b(use|place|put|add|set)\b", t) \
            and re.search(r"\b(scene|image|picture|photo|visual|shot|slide)\b", t):
        args: dict = {"scene": _num_scene(t) or 0}
        aid = re.search(r"\blibrary\s+image\s+([a-z0-9]{6,})\b", t)  # tap-chip follow-up: "use library image <id> for scene N"
        if aid:
            args["asset_id"] = aid.group(1)
        else:
            mq = re.search(r"\blibrary\s+(?:image|photo|picture)s?\s+(?:of\s+)?(.+?)(?:\s+(?:for|in|as)\s+(?:scene|image|picture|shot|slide)\b|\s*$)", raw, re.I)
            q = re.sub(r"^(?:of|for|in|as)\s+", "", mq.group(1).strip(" .")) if mq else ""
            if q and not re.match(r"^(scene|image|picture|shot|slide)\b", q):
                args["query"] = q
        return Intent("library_asset", args)
    ms = re.search(r"\b(photo ?realistic|realistic|photograph(?:ic|s)?|photos?|cinematic|illustrat\w+|cartoon\w*)\b", t)
    if ms and re.search(r"\b(images?|pictures?|visuals?|photos?|scenes?|look|style)\b", t) and re.search(
            r"\b(make|change|switch|use|set|want|prefer|go|turn|should|be|instead|not)\b", t) \
            and not re.search(r"\b(voice|music|captions?)\b", t) and not re.search(r"\b(default|library)\b", t):
        w = ms.group(1)
        key = ("photorealistic" if w.startswith(("photo real", "photoreal", "realistic", "photograph")) else "photo" if w.startswith("photo")
               else "cinematic" if w.startswith("cinemat") else "illustration" if w.startswith("illustrat") else "cartoon")
        if key == "photo" and not re.search(r"\bstock\b", t):
            key = "photorealistic"
        return Intent("image_style", {"style": key})
    if re.search(r"\b(?:what|which)\s+image\s+(?:model|generator)\b", t):
        return Intent("project_info", {"field": "image_model"})
    imm = re.search(r"\b(sdxs(?:-512(?:-0\.9)?)?|sd[\s-]?turbo)\b", t)
    if imm and re.search(r"\b(use|switch|change|try|regenerate|generate|make|redo|with|for)\b", t) and not re.search(
            r"\bset\b.*\bto\b", t):  # "set image model to X" is the global default, handled by settings_set
        w = imm.group(1)
        return Intent("image_model", {"model": "sd-turbo" if "turbo" in w else "sdxs-512-0.9"})
    def _pos(word: str) -> int:
        return int(word) if word.isdigit() else ORD.get(word, 0)

    sw = re.search(r"\bswap\s+scenes?\s+(\w+)\s+(?:and|with|&)\s*(?:scene\s+)?(\w+)\b", t) or \
        re.search(r"\bswap\s+(?:the\s+)?(\w+)\s+(?:and|with|&)\s*(?:the\s+)?(\w+)\s+scenes?\b", t)
    if sw:
        return Intent("scene_move", {"scene": _pos(sw.group(1)), "to": _pos(sw.group(2)), "swap": True})
    if re.search(r"\bmove\s+the\s+(intro|introduction|hook)\s+to\s+(?:the\s+)?(end|back|last)\b", t):
        return Intent("scene_move", {"scene": 1, "to": -1})
    mv2 = re.search(r"\bmove\s+scene\s+(\w+)\s+to\s+(?:position\s+|scene\s+|the\s+)?(\w+)\b", t) or \
        re.search(r"\bmove\s+the\s+(\w+)\s+scene\s+to\s+(?:position\s+|scene\s+|the\s+)?(\w+)\b", t) or \
        re.search(r"\b(?:put|place)\s+scene\s+(\w+)\s+(first|last)\b", t)
    if mv2:
        return Intent("scene_move", {"scene": _pos(mv2.group(1)), "to": _pos(mv2.group(2))})
    mr = (re.search(r"\brename\b(?:\s+(?:this|the|my|it|short|video|project))*\s*(?:to|as|:)\s*(.+)$", raw, re.I)
          or re.search(r"\b(?:change|new)\s+the\s+title\s*(?:to|:)\s*(.+)$", raw, re.I)
          or re.search(r"\bcall\s+it\s+(.+)$", raw, re.I))
    if mr:
        return Intent("rename", {"title": mr.group(1).strip().strip("\"'")})
    # after rename: "call it My New Short" names THIS short, it never starts one.
    # "new"/"another" is required in both branches: "make a short about X" (no new/another) is the home create phrase.
    mnw = (re.search(r"\b(?:write|draft)\s+(?:a\s+)?(?:new\s+)?(?:script|short|video)\s+(?:about|on|for)\s+(.+)$", raw, re.I)
           or re.search(r"\bidea for (?:a\s+)?(?:video|short)\s+(?:about|on|for)\s+(.+)$", raw, re.I))
    if mnw:
        return Intent("new_project", {"topic": mnw.group(1).strip(" .")})
    # a media word only blocks project creation when it IS the whole topic ("make a short about music" is a music
    # command); a multi-word topic with a media word is content ("make a short about youtube music trends").
    bare_media = lambda s: re.fullmatch(r"(?:the\s+)?(?:scene|image|picture|photo|voice|music|caption|subtitle)", (s or "").strip().lower())
    mn0 = (re.search(r"\bmake\s+(?:a|an|one|another)\s+(?:short|video|one)?\s*(?:about|on|of)\s+(.+)$", raw, re.I)
           or re.search(r"\banother\s+(?:about|on|of)\s+(.+)$", raw, re.I))
    if mn0 and not bare_media(mn0.group(1)):
        return Intent("new_project", {"topic": mn0.group(1).strip(" .")})
    mn = re.search(r"\b(?:new|another)\s+(?:short|video|project|one)\b(?:\s+(?:about|on|of)\s+(.+))?$", raw, re.I) or \
         re.search(r"\b(?:start|create|make)\s+(?:a\s+)?(?:new\s+|another\s+)(?:short|video|project|one)\b(?:\s+(?:about|on|of)\s+(.+))?$", raw, re.I)
    if mn and not bare_media(mn.group(1)):
        return Intent("new_project", {"topic": (mn.group(1) or "").strip(" .")})
    n = _num_scene(t)
    if n is not None and re.search(r"\b(what does|read me|tell me)\b", t) and \
            re.search(r"\b(say|says|read)\b", t):
        return Intent("project_info", {"field": "scene_text", "name": str(n)})
    if n is not None and re.search(r"\b(say|says|said|read|reads|text|wording|narration)\b", t):
        m = (re.search(r"\b(?:to\s+(?:say|read|be)|say|read)\b\s*[:\-]?\s*[\"']?(.+?)[\"']?\s*$", raw, re.I)
             or (re.search(r"\bto\s+[\"']?(.+?)[\"']?\s*$", raw, re.I) if re.search(r"\bsays?\b|\btext\b|\bwording\b", t) else None))
        return Intent("scene_say", {"scene": n, "text": m.group(1).strip() if m else ""})
    if (re.search(r"\b(?:remove|delete|drop|cut|get rid of)\s+(?:the\s+)?(?:\w+\s+)?scene\b", t)
            or re.search(r"\b(?:remove|delete|drop|cut|get rid of)\s+(?:the\s+)?scene\s+\w+\b", t)) and n is not None:
        return Intent("scene_remove", {"scene": n})
    cta = re.search(r"\b(?:add|end with|finish with|close with|put in|include)\s+(?:an?\s+)?(?:call to action|call-to-action|cta)\b", t) or \
        re.search(r"\b(?:ask|tell|get)\s+(?:the\s+)?(?:people|viewers|them|everyone|watchers|folks)\s+to\s+(follow|subscribe|like|share|comment)\b", t)
    if cta and len(t) < 90 and n is None:
        said = re.search(r"\b(?:saying|that says|which says|to say)\s+[\"']?(.+?)[\"']?\s*$", raw, re.I)
        verb = cta.group(1) if cta.lastindex else "follow"
        canned = {"follow": "Follow for more.", "subscribe": "Subscribe for more.", "like": "Like and follow for more.",
                  "share": "Share this with a friend.", "comment": "Tell me what you think in the comments."}
        return Intent("scene_add", {"text": said.group(1).strip() if said else canned[verb], "after": 0})
    sa = re.search(r"\b(?:add|new|another|extra|insert)\s+(?:a\s+)?scene\b", t)
    if sa:
        txt = (re.search(r"\b(?:saying|that says|which says|to say)\s+[\"']?(.+?)[\"']?\s*$", raw, re.I)
               or re.search(r"\babout\s+(.+?)(?:\s+(?:after|before|at)\b.*)?$", raw, re.I))
        aft = re.search(r"\bafter scene\s+(\d+|last|final)\b", t)
        return Intent("scene_add", {"text": txt.group(1).strip() if txt else "",
                                    "after": int(aft.group(1)) if aft and aft.group(1).isdigit() else (-1 if aft else 0)})
    if n is not None and re.search(r"\b(replace|change|swap|redo|regenerate|new|different|another|remake)\b", t):
        m = re.search(r"\b(?:with|to show|showing|of)\s+(.+)$", raw, re.I)
        return Intent("replace_image", {"scene": n, "prompt": m.group(1).strip(" .") if m else ""})
    if re.search(r"\b(regenerate|redo|remake|new)\b.*\b(images|pictures|visuals|photos)\b", t) or \
            re.search(r"\b(different|other|fresh)\s+(images|pictures|visuals|photos)\b", t) or \
            re.search(r"\bdon'?t like the (images|pictures|visuals|photos)\b", t):
        return Intent("regenerate_images")
    # upload only when the words are really about supplying a sample - "add/use a british female voice"
    # is a selection request and belongs to change_voice, never to the clone flow
    if re.search(r"\b((?:upload|import)|(?<!re-)record)\b.*\b(voice|voice ?-?over|narration)\b", t) or \
            re.search(r"\b(clone|copy)\s+(my|your|his|her|their|a|this)\s+voice\b", t) or \
            re.search(r"\badd\s+(my|my own|a sample of)\b.*\bvoice\b", t) or \
            re.search(r"\bvoice\s+(sample|upload|clone|recording)\b", t):
        return Intent("upload_voice")
    if re.search(r"\b(preview|hear|sample|listen to)\b", t) and re.search(r"\b(voice|voices|narrator)\b", t):
        return Intent("preview_voice", {"request": raw})
    if re.search(r"\b(voices|narrators)\b", t) and re.search(r"\b(list|show|what|which|available|have|got)\b", t):
        return Intent("list_voices")
    if re.search(r"\bdefault (piper )?voice\b", t) and re.search(r"\b(set|use|change|make)\b", t):
        mv = re.search(r"\b(?:to|=)\s*([A-Za-z]{2}_[A-Za-z]{2}[-\w]*)", raw)
        if mv:
            return Intent("settings_set", {"key": "default voice", "value": mv.group(1)})
    if (re.search(r"\b(re-?record|redo|remake|regenerate|repeat)\b", t) and re.search(r"\b(voice|narration|narrator)\b", t)) or \
            re.search(r"\bnew\b.*\b(voice ?-?over|narration)\b", t):
        return Intent("revoice")
    vsn = re.search(r"\b(?:narration|voice|speech)\s+speed\s*(?:to|=|at)?\s*(\d(?:\.\d+)?)\s*(?:x|times)?\b", t)
    if vsn:
        return Intent("voice_speed", {"value": max(0.5, min(2.0, float(vsn.group(1))))})
    if re.search(r"\bwhat(?:'?s| is) the (?:voice|narration) speed\b", t):
        return Intent("voice_speed", {})
    vsd = (re.search(r"\b(?:make\s+)?(?:the\s+)?(?:voice|narration|narrator|speech)\s+(slower|faster)\b", t)
           or re.search(r"\b(slower|faster)\s+(?:voice|narration|narrator|speech)\b", t)
           or re.search(r"\b(slow|speed)\s+(down|up)\s+(?:the\s+)?(?:voice|narration|narrator)\b", t)
           or re.search(r"\b(?:speak|talk|read)s?\s+(slower|faster|more slowly|quicker)\b", t))
    if vsd:
        w = " ".join(g for g in vsd.groups() if g)
        return Intent("voice_speed", {"direction": "down" if "slow" in w else "up"})
    if re.fullmatch(r"(slower|faster|slow down|speed up)( please)?[.!]?", t):
        return Intent("voice_speed", {"direction": "down" if "slow" in t else "up"})
    if re.search(r"\b(voice|narration|narrator)\b.*\b(robotic|bad|awful|terrible|hate|don'?t like|do not like|annoying|weird|wrong)\b", t) or \
            re.search(r"\b(hate|don'?t like|do not like)\b.*\b(voice|narration|narrator)\b", t):
        return Intent("list_voices")  # a complaint about the voice: offer alternatives
    if re.match(r"(is|are|was|who|which|what|whose)\b", t) and re.search(r"\b(voice|narrator|narration|speaker)\b", t) and \
            not re.search(r"\b(change|switch|use|make|pick|set|try|want|prefer)\b", t) and len(t) < 70:
        return Intent("project_info", {"field": "voice"})  # a question about the voice is never a request to change it
    if re.fullmatch(r"(what|which) language( is (it|this|the (short|video|script)))?( in)?[.?!]?", t):
        return Intent("project_info", {"field": "language"})
    if re.search(r"\b(voice|narrator|narration|speaker|accent)\b", t) and re.search(
            r"\b(change|switch|use|try|make|pick|want|prefer|another|different|more|less|deeper|female|male|woman|man|"
            r"british|american|uk|us|warm|calm)\b", t):
        return Intent("change_voice", {"request": raw})
    if re.search(r"\b(upload|add|use|import)\b.*\b(own|my own|custom)\b.*\b(sound|sfx|effect|audio)\b", t) or \
            re.search(r"\b(sound effects?|sfx)\b.*\b(from|of)\b.*\b(file|upload|recording)\b", t) or \
            re.search(r"\b(add|use|upload)\s+(a|an|my)\s+(sound|sfx|sound effect|audio)\b", t):
        return Intent("project_info", {"field": "sfx_upload"})
    if re.search(r"\b(sound effects?|sfx|transition sounds?|whoosh\w*|background noise|crowd sounds?|street sounds?|rain sounds?|ambient sounds?)\b", t):
        off = re.search(r"\b(remove|no|without|disable|mute|turn off|drop|off|stop|kill)\b", t)
        return Intent("sfx", {"on": not off})
    if re.search(r"\b(black and white|greyscale|grayscale)\b", t):
        return Intent("colours", {"preset": "mono"})
    mc = re.search(r"\b(royal|midnight|forest|mono)\b", t)
    if mc and re.search(r"\b(colou?rs?|palette|theme|look|video)\b", t):
        return Intent("colours", {"preset": mc.group(1)})
    if re.search(r"\b(default|style|normal)\s+(video\s+)?(colou?rs?|palette|theme)\b", t) or \
            re.search(r"\b(colou?rs?|palette|theme)\s+(to\s+)?(default|normal)\b", t):
        return Intent("colours", {"preset": ""})
    if re.search(r"\b(translat|dub\w*|ubtitle\w* in \w+|in (french|spanish|german|italian|portuguese|romanian|polish))\w*", t) or \
            re.search(r"\b(french|spanish|german|italian|portuguese|romanian|polish|greek|turkish|dutch|swedish)\s+(subtitles?|captions?|voice|narration|dub)\b", t):
        return Intent("project_info", {"field": "translate"})
    if re.search(r"\b(put|add|show|burn)\s+(the\s+)?words?\s+on(\s+the)?\s*(screen|video)\b", t):
        return Intent("captions", {"on": True})
    if re.search(r"\bhow long is (the|this|my) (video|short)\b|\bhow long is (it|that)\b", t) or \
            re.fullmatch(r"(how long|duration|length|runtime|the duration|the length)[?.!]*", t) or \
            re.fullmatch(r"(what'?s|whats|what is) the (total |full )?(duration|length|runtime)( of (it|this|the (video|short)))?[.?!]?", t):
        return Intent("project_info", {"field": "duration"})
    if re.search(r"\bwhat('?s| is)\b.*\b(called|titled|the (title|name))\b", t) or \
            re.fullmatch(r"(what'?s|whats) (the|this|my) (video|short|project|one) called[.?]?", t):
        return Intent("project_info", {"field": "title"})
    if re.search(r"\b(delete|remove|wipe|clear)\s+(all|everything)\b", t) and \
            not re.search(r"\b(scene|image|jobs?|queue|music|captions?|subtitles?)\b", t):
        return Intent("project_info", {"field": "delete_all"})
    if re.fullmatch(r"(pause|pause it|resume|resume it|unpause)[.!]?", t):
        return Intent("project_info", {"field": "pause"})
    if re.search(r"\b(for|as|format for)\s+(instagram|tiktok|reels|facebook)\b", t):
        return Intent("project_info", {"field": "platform"})
    if re.search(r"\b(add|make|create)\s+(an?\s+)?(end card|outro)\b", t) or \
            re.search(r"\b(outro|ending|end card)\b.*\b(boring|weak|bad|sucks|lame|better|change|rewrite|redo)\b", t) or \
            re.search(r"\b(change|rewrite|redo|fix|improve|make)\b.*\b(outro|ending|end card)\b", t):
        return Intent("project_info", {"field": "outro"})
    if re.search(r"\b(intro|introduction|opening|hook|beginning)\b.*\b(boring|weak|bad|sucks|lame)\b", t):
        return Intent("change_intro", {"text": None, "instruction": raw})
    if re.search(r"\b(subtitles?|captions?)\b", t):
        if re.search(r"\b(bigger|larger|smaller|font|size|bold|colou?r|too (small|big))\b", t):
            return Intent("project_info", {"field": "captions_size"})
        # a bare mention ("are captions on?") is a question, not a toggle
        off = re.search(r"\b(remove|no|without|disable|hide|turn off|drop|off|get rid of)\b", t)
        on = re.search(r"\b(add|show|enable|turn on|put|want|give|include|burn)\b", t)
        if off and not on:
            return Intent("captions", {"on": False})
        if on and not off:
            return Intent("captions", {"on": True})
        return Intent("project_info", {"field": "captions"})
    yt = re.search(r"(?:https?://)?(?:www\.|m\.)?(?:youtube\.com/(?:watch\?[^\s]*v=|shorts/|live/)|youtu\.be/)([A-Za-z0-9_-]{11})", raw, re.I)
    if yt and not re.search(r"\b(short|video|project|idea|script|about|make|create|write|generate)\b", t.replace(yt.group(0).lower(), "")) \
            or (yt and re.search(r"\b(music|track|song|audio|soundtrack|tune)\b", t)):
        return Intent("music_youtube", {"video_id": yt.group(1), "url": yt.group(0)})
    # a news / product link inside a Short's chat starts a NEW short from that page (home chat does the same in start()).
    # Only a bare link or a link with a make/turn/short/video request: a link inside other sentences is left alone.
    if not yt:
        from app.services.media.article import find_link
        link = find_link(raw)
        if link:
            rest = t.replace(link.lower(), " ")
            if not rest.strip() or (len(rest.split()) <= 12 and re.search(r"\b(short|video|make|create|turn|build|from|into|new)\b", rest)):
                return Intent("new_project", {"topic": raw})
    if re.search(r"\b(youtube|yt)\b", t) and re.search(r"\b(music|track|song|audio|soundtrack|tune)\b", t) and \
            not re.search(r"\b(make|create|write|generate|new|idea|script)\b", t):
        return Intent("project_info", {"field": "music_youtube_info"})  # no link yet: explain, don't toggle music
    if re.search(r"\bwhat (?:music|track|song)\b|\bwhich (?:music|track|song)\b", t) and re.search(r"\b(this|is|playing|used|current)\b", t):
        return Intent("project_info", {"field": "music"})
    if re.search(r"\bwhat (?:colou?rs?|palette|theme)\b|\bwhich (?:colou?rs?|palette|theme)\b", t):
        return Intent("project_info", {"field": "colours"})
    mp0 = re.search(r"\bplay\s+(?!it\b|the\s+(?:video|short)\b)(.+)$", raw, re.I)
    if mp0:
        return Intent("music_pick", {"title": mp0.group(1).strip(" .")})
    if re.search(r"\b(music|soundtrack|background tracks?|songs?|tracks?|volume)\b", t):
        if re.search(r"\b(annoying|hate|don'?t like|do not like|awful|terrible|sucks|irritating|distracting)\b", t):
            return Intent("music_list")  # a complaint about the track: offer alternatives, don't toggle
        if re.search(r"\b(is|has|does)\b.*\b(music|soundtrack|song)\b.*\b(on|off|playing|set|there|enabled)\b", t) or \
                re.fullmatch(r"(what|which) (music|song|track) is (this|it|playing)[.?]?", t):
            return Intent("project_info", {"field": "music"})  # a question, not a toggle
        musicish = bool(re.search(r"\b(music|soundtrack|songs?)\b", t))  # bare "track(s)" alone is not a music toggle
        if re.search(r"\bhow loud\b", t) or re.search(r"\bwhat('?s| is)\b.*\bvolume\b", t):
            return Intent("music_volume")  # asking what the volume is
        pct = re.search(r"\b(0?\.\d+|\d{1,3})\s*(%|per\s*cent|percent)\b", t)
        if pct:
            v = float(pct.group(1))
            if pct.group(2) or v > 1:
                v = v / 100
            return Intent("music_volume", {"value": max(0.0, min(1.0, v))})
        if re.search(r"\b(louder|quieter|softer|volume|too loud|too quiet)\b", t) or \
                re.search(r"\bturn\b.*\b(up|down)\b", t):
            num = (re.search(r"\bvolume\s*(?:to|=|at)?\s*(0?\.\d+|\d{1,3})\s*(%|per\s*cent|percent)?\b", t)
                   or re.search(r"\b(?:to|=|at)\s*(0?\.\d+|\d{1,3})\s*(%|per\s*cent|percent)\b", t)
                   or re.search(r"\b(0?\.\d+|\d{1,3})\s*(%|per\s*cent|percent)\s*(?:volume)?\b", t))
            if num:
                v = float(num.group(1))
                if num.group(2) or v > 1:
                    v = v / 100
                return Intent("music_volume", {"value": max(0.0, min(1.0, v))})
            down = re.search(r"\b(down|quieter|softer|lower|reduce|decrease|too loud)\b", t)
            up = re.search(r"\b(up|louder|higher|raise|increase|too quiet)\b", t)
            if down and not up:
                return Intent("music_volume", {"direction": "down"})
            if up and not down:
                return Intent("music_volume", {"direction": "up"})
            return Intent("music_volume")  # no direction: the user is asking what it is
        mood = re.search(r"\b(" + "|".join(MUSIC_MOODS) + r")\b", t)
        if mood and not re.search(r"\b(remove|without|disable|mute|turn off|drop|kill|no music)\b", t) and \
                not re.search(r"\b(find|search|list|show)\b|\b(use|play|pick|choose|set)\s+(the\s+)?(track|song|music)\s+\w", t):
            return Intent("music_mood", {"mood": mood.group(1)})  # "add dramatic music": pick a track by feel
        off = re.search(r"\b(remove|no|without|disable|mute|turn off|drop|off|stop|kill)\b", t)
        if off and not re.search(r"\b(find|search|list|show|use|play|pick)\b", t):
            return Intent("music", {"on": False})
        ms = re.search(r"\b(?:find|search(?: for)?|look for)\s+(?:music\s+|a\s+(?:track|song)\s+(?:for|of)\s+)?(.+)$", raw, re.I)
        if ms:
            return Intent("music_search", {"query": ms.group(1).strip(" .")})
        mp = (re.search(r"\b(?:use|play|pick|choose|set)\s+(?:the\s+)?(?:track|song|music)\s+(.+)$", raw, re.I)
              or re.search(r"\bchange\s+the\s+(?:track|song|music)\s+to\s+(.+)$", raw, re.I)
              or (re.search(r"\bplay\s+(.+)$", raw, re.I) if not re.search(r"\bplay\s+(it|the (video|short))\b", t) else None))
        if mp:
            return Intent("music_pick", {"title": mp.group(1).strip(" .")})
        if re.search(r"\b(another|different|change|swap|new|next)\b", t):
            return Intent("music_list")
        if re.search(r"\b(list|show|what)\b", t):
            return Intent("music_list")
        if musicish:
            return Intent("music", {"on": True})
        return None  # "track" without a clear music action: let the LLM judge
    if re.search(r"\b(voice|narration|narrator|speech|talking)\b", t) and re.search(
            r"\b(loud|quiet|volume|turn.*(?:up|down))\b", t) or re.fullmatch(r"(louder|quieter)[.!]?", t):
        return Intent("project_info", {"field": "voice_volume"})
    if re.search(r"\b(post|publish|upload|share)\b", t) and re.search(r"\b(youtube|tiktok|instagram|shorts|reels|online|social)\b", t) or \
            re.fullmatch(r"(post|publish|share) (it|this)[.!]?", t):
        return Intent("project_info", {"field": "publish"})
    if re.search(r"\b(title|description|hashtags?)\b.*\b(to (post|paste|use)|for (posting|youtube|tiktok|instagram|reels))\b", t) or \
            re.fullmatch(r"(give me|write|get|show|what are) (me )?(the |a |some )?(post (copy|text)|hashtags|title and hashtags|description and hashtags)[.?!]?", t):
        return Intent("project_info", {"field": "publish"})
    if re.search(r"\b(email|e-mail|send|text|message)\b", t) and re.search(r"\b(it|this|the (video|short)|to)\b", t):
        return Intent("project_info", {"field": "send"})
    if re.search(r"\b(logo|watermark|brand it|brand this)\b", t):
        return Intent("project_info", {"field": "logo"})
    if re.search(r"\b(loop\s*it|make it loop|a loop|gif)\b", t):
        return Intent("project_info", {"field": "loop"})
    if re.search(r"\b(font|typeface|title (size|bigger|smaller)|text (size|bigger|smaller))\b", t):
        return Intent("project_info", {"field": "font"})
    if re.search(r"\b(crop|square|landscape|horizontal|16:9|1:1|reformat|aspect)\b", t) or \
            re.fullmatch(r"make it (square|horizontal|landscape|vertical|portrait)[.!]?", t):
        return Intent("project_info", {"field": "crop"})
    if re.search(r"\b(zoom|slow motion|slow-mo|timelapse|time-lapse|playback speed)\b", t) or \
            re.search(r"\bmake the (video|short) (slower|faster)\b", t):
        return Intent("project_info", {"field": "effects"})
    if re.search(r"\bwhat (model|generator) (are|is) (the |my )?(images|pictures|photos)\b", t):
        return Intent("project_info", {"field": "image_model"})
    if re.search(r"\bare the (images|pictures|photos) (done|ready|finished)\b", t):
        return Intent("project_info", {"field": "media"})
    if re.search(r"\bhow many scenes\b|\bscene count\b", t):
        return Intent("project_info", {"field": "scenes"})
    if re.search(r"\bhow many (?:images|pictures|photos|videos|clips)\b", t):
        return Intent("project_info", {"field": "media"})
    if re.search(r"\bwhat voice\b|\bwhich voice\b|\bvoice (?:is|am) (?:this|i)\b", t):
        return Intent("project_info", {"field": "voice"})
    if re.search(r"\bwhat (?:image )?engine\b|\bwhich (?:image )?engine\b|\bwhat image style\b|\bwhich image style\b", t):
        return Intent("project_info", {"field": "engine"})
    if re.search(r"\bwhat'?s left\b|\bhow much (?:longer|is left)\b|\bhow far along\b", t):
        return Intent("project_info", {"field": "progress"})
    ms2 = re.search(r"\b(?:set|change)\s+(?:the\s+)?([\w ]+?)\s+(?:to|=)\s+(.+?)\s*[.!]?$", raw, re.I)
    if re.search(r"\bsettings\b", t):
        if ms2:
            return Intent("settings_set", {"key": ms2.group(1).strip().lower(), "value": ms2.group(2).strip()})
        return Intent("settings_show")
    if ms2 and re.match(r"(default |image |offline |script |llm |piper |transition|voice|model|narrator)", ms2.group(1).strip().lower()):
        return Intent("settings_set", {"key": ms2.group(1).strip().lower(), "value": ms2.group(2).strip()})
    secs = _seconds(t)
    # imperative verbs only: "about/under 30 seconds" inside a create request ("a 30 second short about X") is a topic, not a command
    # the verb must not come from the topic itself ("how bees make honey") - a duration that directly modifies
    # "short"/"video" ("a 10 second short about ...") describes the video, it is never a set_duration command
    if (secs and re.search(r"\b(make|set|should|be|exactly|aim|cut|trim|tighten|extend)\b", t)
            and not re.search(r"\b\d{1,3}\s*(?:-?\s*)(s|sec|secs|second|seconds|m|min|mins|minute|minutes)\s+(?:short|video)\b", t)):
        return Intent("set_duration", {"seconds": secs})
    if re.fullmatch(r"(?:(?:make it|about|around|roughly) )?\d{1,3}\s*(?:s|sec|secs|second|seconds|m|min|mins|minute|minutes)( long)?( please)?[.!]?", t) and secs:
        return Intent("set_duration", {"seconds": secs})
    if re.search(r"\b(delete|remove|bin|trash)\b", t) and re.search(r"\b(this|it|short|video|project)\b", t):
        return Intent("delete_project")
    if re.search(r"\bhalf as long\b|\bhalf the (?:length|duration|time)\b", t):
        return Intent("set_duration", {"factor": 0.5})
    if re.search(r"\btwice as long\b|\bdouble the (?:length|duration)\b|\btwo times as long\b", t):
        return Intent("set_duration", {"factor": 2.0})
    if (re.search(r"\b(change|edit|shorten|rewrite|fix|make)\b.*\btitle\b", t)
            or re.search(r"\btitle\b.*\b(shorter|longer|better|different)\b", t)) \
            and not re.search(r"\bto\b\s*\S", t):
        return Intent("project_info", {"field": "title_edit"})
    if re.search(r"\b(shorter|shorten|tighten|trim|cut it down|cut down|tighter|more concise|too long)\b", t) and \
            not re.search(r"\btitle\b", t):
        return Intent("shorter")
    if re.search(r"\b(longer|lengthen|extend|expand|too short|add more)\b", t):
        return Intent("longer")
    if re.search(r"\btoo (dark|dim|murky)\b", t):
        return Intent("style", {"word": "brighter"})
    if re.search(r"\btoo (bright|washed out|harsh)\b", t):
        return Intent("style", {"word": "darker"})
    if re.search(r"\btone it down\b|\bback to normal\b|\bnormal (?:style|look)\b", t) or \
            re.search(r"\b(less|without|no more|drop|remove)\b.*\b(style|dramatic|cinematic|dark|bright|moody|vintage|minimal)\b", t):
        return Intent("style", {"word": "", "clear": True})
    if re.search(r"\b(what|which)\b.*\b(style|look|vibe|aesthetic)\b", t) or \
            re.search(r"\b(style|look)\s+(is|am)\s+(it|this|i)\s+using\b", t):
        # "what style is it using" keeps the image-engine answer; a plain "what style is this" gets video and image style together
        return Intent("project_info", {"field": "engine" if re.search(r"\busing\b|\bengine\b|\bimage style\b", t) else "style_both"})
    for w, desc in STYLES.items():
        if re.search(rf"\b{w}\b", t) and re.search(r"\b(more|make|look|style|feel|go|add|bit|slightly|much|should be|be|colou?rs?|lighting)\b", t):
            return Intent("style", {"word": w, "note": desc})
    if re.search(r"\b(style|look|vibe|aesthetic|mood)\b", t) and len(t) > 12:
        return Intent("style", {"word": "", "note": raw})
    # a vague improvement request with no concrete direction: ask what to change instead of dumping the help wall
    if re.fullmatch(r"(please )?(can you )?(make|do|get)\s+(it|this|the (short|video|project))\s+"
                    r"(better|nicer|cooler|prettier|snappier|punchier)( a (bit|little))?[.!?]?", t) or \
            re.fullmatch(r"(please )?(can you )?(improve|polish|fix up|tidy up|touch up)\s*"
                         r"(it|this|the (short|video|project))?( a (bit|little))?[.!?]?", t):
        return Intent("clarify_edit")
    return None


LLM_PROMPT = """You route chat messages for a video editor. Reply with ONE JSON object only.
Allowed kinds: {kinds}.
Arguments: replace_image {{"scene": int, "prompt": str}}; change_voice {{"request": str}}; preview_voice {{"request": str}};
set_duration {{"seconds": int}}; captions/music {{"on": bool}}; style {{"note": str}} (image prompt words);
voice_speed {{"direction": "up|down", "value": 0.5-2.0 or omit}} (narration pace; empty args = asking what it is);
change_intro {{"text": str, "instruction": str}}; open_project {{"title": str}}; music_pick {{"title": str}};
rename {{"title": str}}; scene_say {{"scene": int, "text": str}} (rewrite ONE scene's spoken line);
look {{"mode": "recommend|surprise|apply", "n": 1}} (tone-matched style + colours + transitions; apply n picks the nth recommendation); sfx {{"on": bool}} (transition sound effects); colours {{"preset": "royal|midnight|forest|mono|"}} (video colour theme);
music_search {{"query": str}}; settings_set {{"key": str, "value": str}};\nmusic_volume {{"direction": "up|down", "value": 0.0-1.0 or omit}} (adjust the music volume; empty args = asking what it is);\nlibrary_asset {{"scene": int, "query": str}} (use an image FROM THE IMAGE LIBRARY in a scene); library_info {{}} (the image library itself);
image_model {{"model": "sd-turbo"|"sdxs-512-0.9"}} (regenerate THIS project's images with a different local model); a pasted YouTube link = music_youtube {{"video_id": str}};
new_project {{"topic": str}} (start a DIFFERENT, new short from inside this chat; topic may be empty);\nproject_info {{"field": "voice|scenes|engine|media|music|colours|progress|captions|script"}} (questions about THIS short).
If the message is not an edit or management request, answer {{"kind": "help"}}.
Message: {msg}
JSON:"""


LLM_TIMEOUT_S = 4.0       # a chat message must never wait on a dead Ollama for minutes
LLM_COOLDOWN_S = 60.0     # after a failed or slow call, skip the LLM for this long (circuit breaker)
_llm_down_until = 0.0


def _complete_with_timeout(llm, prompt: str, timeout: float, num_predict: int | None = None) -> str:
    import threading
    from app.services.script.llm import ask
    box: dict = {}

    def run():
        try:
            box["out"] = ask(llm, prompt, json_mode=True, num_predict=num_predict)
        except Exception as exc:  # noqa: BLE001
            box["err"] = exc
    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        raise TimeoutError(f"LLM did not answer within {timeout:g}s")
    if "err" in box:
        raise box["err"]
    return box["out"]


def parse_llm(text: str, llm) -> Intent | None:
    """Classify with the LLM. Returns None when it is unavailable or answers outside the whitelist."""
    global _llm_down_until
    import time
    if llm is None or time.monotonic() < _llm_down_until:
        return None
    from app.services.script.llm import parse_json_block
    try:
        d = parse_json_block(_complete_with_timeout(llm, LLM_PROMPT.format(kinds=sorted(KINDS), msg=text.strip()[:600]), LLM_TIMEOUT_S, num_predict=800))
    except Exception:  # noqa: BLE001 - LLM down, slow or malformed: the caller says so honestly
        _llm_down_until = time.monotonic() + LLM_COOLDOWN_S
        return None
    kind = d.get("kind")
    if kind not in KINDS:
        return None
    args = {k: v for k, v in d.items() if k != "kind"}
    args.setdefault("request", text)
    return Intent(kind, args, "llm")


def looks_like_script(text: str) -> bool:
    """A pasted script (several sentences) versus a short description of the video to make."""
    words = len(text.split())
    sents = len(re.findall(r"[.!?](?:\s|$)", text))
    return words >= 40 or (sents >= 3 and words >= 12)


_CLAUSE_SPLIT = re.compile(r"\s*(?:,\s*(?:and\s+|then\s+)?|;\s*|\s+and\s+then\s+|\s+then\s+|\s+and\s+)", re.I)
# one message can carry several independent changes; these never ride along with others
_SOLO = {"delete_project", "regenerate_all", "regenerate_images", "retry", "stop", "undo", "new_project", "edit_script",
         "help", "smalltalk", "clarify_edit", "status", "project_info", "settings_set"}


def split_compound(text: str) -> list[tuple[str, "Intent | None"]] | None:
    """"Change voice to a woman, add dramatic music and use the Retro VHS style" -> one (clause, intent) per
    change, or None when the message is a single command. Only short one-line messages whose pieces mostly parse as
    different changes split; anything destructive, a question or a pasted script is never split."""
    t = (text or "").strip()
    if not t or "\n" in t or len(t) > 240 or len(t.split()) < 4:
        return None
    parts = [p.strip(" .!") for p in _CLAUSE_SPLIT.split(t) if p.strip(" .!")]
    if len(parts) < 2 or len(parts) > 5:
        return None
    parsed = [(p, parse_rules(p)) for p in parts]
    ok = [i for _p, i in parsed if i is not None]
    kinds = {i.kind for i in ok}
    if len(ok) != len(parsed) or len(kinds) < 2 or kinds & _SOLO:
        return None
    return parsed
