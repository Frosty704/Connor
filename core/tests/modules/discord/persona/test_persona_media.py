"""Images/GIFs, favorite-GIF replies, emoji habits, Connor-sent awareness."""
import io

from PIL import Image

from connor.modules.discord.persona import generate, media
from persona_helpers import reply_json
from test_service import env, run  # noqa: F401  (env is a pytest fixture)

FAVS = [{"url": "https://tenor.com/view/cat-dance-gif-123", "title": "cat dance"},
        {"url": "https://tenor.com/view/lebron-scream-gif-9", "title": "lebron scream"}]


def test_candidate_urls_and_slug():
    m = {"text": "look https://tenor.com/view/cat-dance-gif-123 lol",
         "attachments": [{"url": "https://cdn.discordapp.com/a/b/pic.png", "kind": "image", "name": "pic.png"}]}
    urls = media.candidate_urls(m)
    assert urls[0].endswith("pic.png") and "tenor.com" in urls[1]
    assert media.gif_slug_title("https://tenor.com/view/cat-dance-gif-123") == "cat dance"
    assert media.has_media({"text": "[attachment]"})


def test_pick_gif():
    assert media.pick_gif("cat dance", FAVS)["url"].endswith("123")
    assert media.pick_gif("lebron", FAVS)["title"] == "lebron scream"
    assert media.pick_gif("dog", FAVS) is None


def _gif_bytes(frames=4):
    imgs = [Image.new("RGB", (40, 40), (i * 50, 0, 0)) for i in range(frames)]
    buf = io.BytesIO()
    imgs[0].save(buf, "GIF", save_all=True, append_images=imgs[1:])
    return buf.getvalue()


class FakeResp:
    def __init__(self, data, ctype):
        self.status, self.headers, self._d = 200, {"Content-Type": ctype}, data

        class C:
            async def read(_, n):
                return data[:n]
        self.content = C()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class FakeHttp:
    def __init__(self, pages):
        self.pages = pages

    def get(self, url, allow_redirects=True):
        return FakeResp(*self.pages[url])


async def test_image_blocks_resolves_tenor_page_and_samples_frames():
    page = '<html><meta property="og:image" content="https://media.tenor.com/x.gif"></html>'
    http = FakeHttp({"https://tenor.com/view/cat-dance-gif-123": (page.encode(), "text/html"),
                     "https://media.tenor.com/x.gif": (_gif_bytes(5), "image/gif")})
    blocks = await media.image_blocks(http, {"text": "https://tenor.com/view/cat-dance-gif-123"})
    assert 1 < len(blocks) <= 3 and blocks[0]["type"] == "image"


async def test_image_blocks_from_local_bridge_capture(tmp_path):
    p = tmp_path / "123_0.png"
    Image.new("RGB", (30, 30), (0, 0, 255)).save(p)
    msg = {"text": "[attachment]", "attachments": [{"kind": "image", "url": None, "path": str(p)}]}
    assert media.has_media(msg)
    blocks = await media.image_blocks(None, msg)
    assert len(blocks) == 1 and blocks[0]["source"]["media_type"] == "image/jpeg"


def test_friend_notes_are_prominent_instructions():
    sysb = generate.build_system("Dana", "LuLu", "PROFILE", "observed: teasing", "speak as Connor, be sweet",
                                 "", "", auto=True)
    dyn = sysb[1]["text"]
    assert dyn.index("instructions for replying to LuLu") < dyn.index("observed in past chats")
    assert "speak as Connor, be sweet" in dyn and "take priority" in dyn
    u = generate.build_user_content("LuLu", [], {"text": "hi"}, None, notes="speak as Connor, be sweet")
    assert u.rstrip().endswith("as JSON.") and "Reminder - instructions for replying to LuLu" in u


def test_emoji_guidance_text():
    g = generate.emoji_guidance("Dana", {"messages": 100, "custom_rate": 0.125, "unicode_rate": 0.02,
                                        "top_custom": ["LOL", "speedrage"], "top_unicode": ["🤣"]})
    assert ":LOL:" in g and "1 of every 8" in g and "😂" in g


def test_finish_reply_gif_and_emoji(env):
    core, svc, bridge, llm = env
    svc._rng.seed(1)
    r = generate.Reply(["lmao 😂", "fr 😂"], 0.9, False, "")
    r.gif = "cat dance"
    out = svc._finish_reply(r, FAVS, {"unicode_rate": 0.0})
    assert out.messages[-1] == FAVS[0]["url"]
    assert all("😂" not in m for m in out.messages[:-1]) and "lmao" in out.messages[0]


async def test_favorite_without_url_sent_via_picker(env):
    core, svc, bridge, llm = env
    picked = []

    async def send_favorite_gif(friend, slug):
        picked.append((friend, slug))
        return True
    bridge.send_favorite_gif = send_favorite_gif
    favs = [{"slug": "hop-on-vrchat-vrchat", "title": "hop on vrchat vrchat", "url": None}]
    r = generate.Reply(["bet"], 0.9, False, "")
    r.gif = "hop on vrchat vrchat"
    out = svc._finish_reply(r, favs, {"unicode_rate": 0.0})
    assert out.messages == ["bet", "[GIF: hop-on-vrchat-vrchat]"]
    assert await svc._send_all("tomfox", out.messages) == 2
    assert picked == [("tomfox", "hop-on-vrchat-vrchat")] and bridge.sent[-1] == ("tomfox", "bet")


def test_relevant_gif_titles_picks_matching(env):
    core, svc, bridge, llm = env
    favs = [{"title": f"random thing {i}"} for i in range(500)] + [{"title": "cat explode"}, {"title": "dog spin"}]
    out = svc._relevant_gif_titles(favs, [{"text": "my cat did something dumb"}], {"text": "send a cat gif"})
    assert "cat explode" in out and len(out) <= 55


async def test_connor_own_message_is_not_user_reply(env):
    core, svc, bridge, llm = env
    llm.messages.responder = lambda kw: reply_json(["second reply"], 0.9)
    n = {"sleeps": 0}

    async def sleep(s):
        n["sleeps"] += 1
        if n["sleeps"] == 1:       # Connor's earlier reply lands after the friend's follow-up
            svc._connor_sent.setdefault("tomfox", []).append((__import__("time").time(), "first reply"))
            bridge.add("tomfox", "me", "first reply")
    svc._sleep = sleep
    await bridge.incoming("tomfox", "follow up")
    await run(svc, "tomfox")
    assert ("tomfox", "second reply") in bridge.sent
