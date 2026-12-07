"""Instruction block + "Script:" marker: only the script is narrated, the instructions become settings."""
import pytest

from app.services.chat.briefing import resolve_style, split_brief
from app.services.chat.intents import looks_like_script
from app.services.styles import load_registry

SCRIPT = ("The Golden Globes 2027 nominations are in, and they've delivered some major surprises and controversial snubs.\n\n"
          "Michael, despite its box-office success, missed out on major acting and Best Picture nominations.\n\n"
          "The big question now: did the Golden Globes get it right, or did they leave some of the year's best performances behind?")
PRE = ('Create a 60-second vertical short from this script. Style: Entertainment News. Tone: excited, slightly gossipy. '
       'Open on the hook "The Golden Globes 2027 nominations are in - and the snubs are brutal." Bold animated captions, '
       'quick cuts per beat. End on the question: "Did the Golden Globes get it right?"')


def test_stefans_paste_is_split_at_the_marker():
    b = split_brief(PRE + "\n\nScript:\n" + SCRIPT)
    assert b is not None
    assert b.script == SCRIPT
    assert "Create a 60-second" not in b.script and "Script:" not in b.script and "Style:" not in b.script
    assert (b.style, b.tone, b.captions, b.seconds) == ("Entertainment News", "excited, slightly gossipy", True, 60)


def test_key_lines_and_inline_marker():
    b = split_brief("Style: Cyberpunk\nTone: dark\nCaptions: off\nDuration: 45 sec\nScript: " + SCRIPT)
    assert b.script == SCRIPT
    assert (b.style, b.tone, b.captions, b.seconds) == ("Cyberpunk", "dark", False, 45)


def test_minutes_and_no_captions_phrase():
    b = split_brief("Make a 1 minute video, no captions please.\nScript:\n" + SCRIPT)
    assert b.seconds == 60 and b.captions is False


@pytest.mark.parametrize("text", [
    SCRIPT,                                                    # long paste, no marker: today's behaviour
    "Make a short about tides",                                # an idea
    "Script:\n" + SCRIPT,                                      # marker but no instructions before it
    "My talk went like this. Script: " + SCRIPT,               # marker mid-line is not a marker
    "Once upon a time there was a goat. Then it left.\nScript: " + SCRIPT,   # text before is not instructions
    PRE + "\n\nScript:\nToo short.",                           # nothing real after the marker
])
def test_no_brief_means_unchanged_handling(text):
    assert split_brief(text) is None


def test_long_paste_without_marker_still_a_script():
    assert looks_like_script(SCRIPT)


def test_style_must_match_exactly_never_guessed():
    entries = load_registry(None)
    assert resolve_style("Cyberpunk", entries)[0] == "cyberpunk"
    assert resolve_style("terminal / developer", entries)[0] == "terminal-developer"
    sid, why = resolve_style("Entertainment News", entries)
    assert sid == "" and "Entertainment News" in why
    assert resolve_style("", entries) == ("", "")
