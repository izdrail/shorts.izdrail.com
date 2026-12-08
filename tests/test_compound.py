"""One message with several changes runs every one; mood words pick music by name."""
import pytest

from app.services.chat.intents import parse_rules, split_compound


def test_stefans_three_changes_split_in_order():
    r = split_compound("Change voice to women , add dramatic music, and use the Retro VHS style")
    assert [(c, i.kind) for c, i in r] == [("Change voice to women", "change_voice"),
                                            ("add dramatic music", "music_mood"),
                                            ("use the Retro VHS style", "video_style")]


@pytest.mark.parametrize("text", [
    "make it shorter and punchier",                 # one change
    "remove music and delete this project",         # destructive never rides along
    "use music Rock and Roll, add captions",        # a title with 'and', a clause does not parse
    "make the intro louder, calmer and shorter",
    "change the voice",
    "Hello there, how are you doing today?",
    "line one\nchange the voice, add captions",     # pasted/multi-line is left alone
])
def test_not_split(text):
    assert split_compound(text) is None


@pytest.mark.parametrize("text,mood", [("add dramatic music", "dramatic"), ("use calm music", "calm"),
                                       ("make the music more upbeat", "upbeat")])
def test_mood_music(text, mood):
    i = parse_rules(text)
    assert i.kind == "music_mood" and i.args["mood"] == mood


@pytest.mark.parametrize("text,kind", [("no music", "music"), ("remove the dramatic music", "music"),
                                       ("add music", "music"), ("find music dramatic", "music_search"),
                                       ("use music Calm Waters", "music_pick")])
def test_mood_does_not_shadow_other_music_commands(text, kind):
    assert parse_rules(text).kind == kind
