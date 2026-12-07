# Instructions plus script in one paste

Paste instructions, a `Script:` marker line, then the narration:

    Create a 60-second vertical short from this script. Style: Cyberpunk. Tone: excited. Bold animated captions.

    Script:
    <the narration>

Only the text after `Script:` is narrated. The text before it is never read aloud; it sets:

- `Style: <name>`: a registered style, matched exactly by name or id. An unknown name is not guessed: the tone picks the look and the reply says so.
- `Tone: <words>`: with no valid style, picks the look through the tone recommender (keyword classifier, no model call).
- `Captions: on|off`, or phrases such as "bold animated captions" / "no captions".
- `Duration: 45 s`, or "60-second", "1 minute" (10 to 90 s).

It works on the home chat (new short) and inside a Short (replaces the script and applies the settings).
A paste without a marker, or where the text before the marker is not an instruction, behaves as before.
Code: `app/services/chat/briefing.py`.
