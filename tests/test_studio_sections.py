import pytest
from html.parser import HTMLParser

from tests.test_chat import env


class CurrentLinks(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links=[]

    def handle_starttag(self, tag, attrs):
        fields=dict(attrs)
        if tag=='a' and fields.get('aria-current')=='page':
            self.links.append(fields['href'])


@pytest.mark.parametrize('route,title',[
    ('/classic','My Projects'), ('/styles','Templates'), ('/library','Media Library'),
    ('/voices','Voices'), ('/settings','Settings'), ('/queue','Generation Queue'),
    ('/music','Music'), ('/appearance','Colours'),
])
def test_studio_sections_share_shell_and_current_navigation(env,route,title):
    _, client, *_=env
    page=client.get(route)
    assert page.status_code==200
    assert f'<h1 id="section-title">{title}</h1>' in page.text
    parser=CurrentLinks(); parser.feed(page.text)
    assert parser.links==[route]
    assert 'class="dash-signout" method="post" action="/logout"' in page.text
    assert 'href="/static/studio-sections.css"' in page.text


def test_classic_creation_and_library_upload_keep_their_form_actions(env):
    _,client,*_=env
    classic=client.get('/classic').text
    assert '<details class="card studio-create-advanced" id="advanced-create">' in classic
    assert 'action="/projects"' in classic and 'id="voices-data"' in classic
    media=client.get('/library').text
    assert 'id="image-studio"' in media and 'action="/library/generate"' in media
    assert 'id="media-upload"' in media and 'action="/library/upload"' in media
