# Reference style analysis

Source: the MP4 Stefan supplied (WhatsApp, 26 Nov 2026). The YouTube URL could not be fetched
(yt-dlp: "Sign in to confirm you're not a bot", tried default, web_safari, tv, android_vr, mweb clients with a Node
JS runtime). The file's identity as `GJoG_Z01l9k` is unconfirmed; it is a vertical "The Royal Week" news short.
Method follows open-edits' reverse-engineer approach (measure, contact sheets, look at the frames, then write numbers
down). Scene detection returned zero cuts (the scene changes are slides, not hard cuts), so boundaries were measured
from per-frame difference at 30 fps and checked against the frames. Everything here is grammar only. None of the
footage, photos, music, logos, the "Made with synthesia" watermark, or the promo card is reused.

## Technical
| | |
|---|---|
| Size / aspect | 1080 x 1920, 9:16 |
| Frame rate | 30 fps |
| Duration | 35.63 s video, 35.65 s audio (AAC) |
| Loudness | -18.7 LUFS integrated, LRA 4.6 LU |

## Structure (measured)
| t (s) | length | Section |
|---|---|---|
| 0.00-7.17 | 7.17 | Title card: gold star, "THE", "Royal Week" (word by word), subtitle, date |
| 7.17-13.33 | 6.16 | Story 1 photo + headline panel |
| 13.33-18.10 | 4.77 | Story 2 |
| 18.10-21.17 | 3.07 | Story 3 |
| 21.17-25.83 | 4.66 | Story 4 |
| 25.83-31.73 | 5.90 | Outro card: "That's your Royal Week", gold SUBSCRIBE pill, "for more royal news" |
| 31.73-35.63 | 3.90 | Third-party promo/QR card (excluded from the profile) |

Content shots (title to outro): mean 5.3 s, median 5.3 s, min 3.07 s, max 7.17 s, about 9.5 cuts per minute.
Five scene transitions, each about 0.45 s.

## Hook
There is no footage hook. The first 2 s are a held maroon card with a thin double gold frame that draws in, a gold star,
and the small spaced "THE". "Royal" lands at about 2.1 s and "Week" at 2.6 s, each fading up while the narrator says the
words. The attention device is restraint and a very clean title. The narration starts at 0.0 s.

## Transitions and motion
- Scene change: the new scene slides in from the right edge. A thin gold vertical line leads the edge, the old scene is
  static under it. About 0.45 s, strong ease in and out.
- After the slide, elements enter staggered, 0.15-0.2 s apart: kicker line and gold rule, headline (fade up about 22 px),
  then the photo credit line. 4-6 timed entrances per shot.
- Photos drift: a slow push for the whole shot (diff energy about 5 per second in the first two shots, 0.5-1 afterwards).
  Between entrances nothing moves much. No shake, no flashes, no zoom punches.

## Layout (1080 x 1920)
- Photo shots: photo fills the top 58% (to about y=1115), with a maroon gradient fade at its lower 12%. Small spaced header
  "THE ROYAL WEEK" with gold stars at y about 121. Photo credit/location line at y about 1123 (uppercase, small).
  A short gold rule at y about 1240, then the kicker ("HEADLINES - 1 OF 2") at y about 1285, then a 3-line serif headline
  from y about 1375, left margin about 90 px. The bottom 400 px is plain maroon.
- Title and outro cards: centred. A double gold frame inset about 60 px. Faint thin polyline texture in the background.

## Typography and colour
- Display and headline face looks like Playfair Display Bold. Kicker, header and credit look like Open Sans semibold with wide tracking, uppercase.
- Cream `#f5efe6` text, gold `#c9a24b` accents, background maroon `#480d1a` fading to `#28040e` at the bottom.
- No outlines or text shadows. A soft dark gradient sits behind text on photos.

## Captions
There are none. The narration is carried by headline cards. Word-highlight captions stay available as an option
(off by default, as requested).

## Visual elements
Photographs only (4 editorial photos), plus vector ornaments (star, frame, rule, pill). No video, diagrams, logos
or icons beyond the pill. Elements on screen at once: 3-5.

## Narration and audio
62 words in 30.04 s, about 124 wpm. 10 pauses over 0.3 s, longest gap 1.3 s. Speech starts at 0.0 s and ends at 30.04 s,
about 1.7 s before the promo. Music/SFX analysis was not done separately (no stems). Mix sits at -18.7 LUFS.
The generator's target is voice -18 LUFS with music about 12 dB below speech.

## Ending
Outro card with a gold SUBSCRIBE pill and "for more royal news", held about 1.7 s after speech ends. Then the third-party promo card.

## Contact sheets
`docs/reference-contact-sheets/` holds: one frame per shot, the 0-3 s hook at 10 fps, both full-wipe transitions at 25 fps,
the outro at 4 fps, and the whole video at 2 fps.

## What the generator takes from this
`styles/reference-style.json` carries the numbers: shot-length range 3.1-7.2 s (median about 5.3 s), 0.45 s gold-edge slide,
staggered fade-up entrances, photo drift, layout fractions, palette, fonts, safe margin, loudness targets.
