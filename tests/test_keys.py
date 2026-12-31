from scrollsaver import keys


def test_instagram_post_variants():
    for url in ("https://www.instagram.com/reel/AbC_1-x/?igsh=zz", "https://instagram.com/someone/reel/AbC_1-x",
                "https://www.instagram.com/reels/AbC_1-x/"):
        post = keys.instagram_post(url)
        assert (post.id, post.kind, post.url) == ("AbC_1-x", "reel", "https://www.instagram.com/reel/AbC_1-x/")
    assert keys.instagram_post("https://www.instagram.com/p/Q1/?img_index=2").kind == "post"
    assert keys.instagram_post("https://www.instagram.com/someone/") is None
    assert keys.instagram_post("https://example.com/reel/x/") is None


def test_github_key_ignores_noise_but_keeps_subfolders():
    base = "gh:anthropics/skills"
    assert keys.link_key("https://github.com/Anthropics/Skills.git") == base
    assert keys.link_key("github.com/anthropics/skills/?utm_source=ig#readme") == base
    assert keys.link_key("https://github.com/anthropics/skills/issues/3") == base
    assert keys.link_key("https://github.com/anthropics/skills/tree/main/skills/pdf") == base + "/skills/pdf"


def test_youtube_and_web_keys():
    assert keys.link_key("https://youtu.be/dQw4?si=1") == "yt:dQw4"
    assert keys.link_key("https://www.youtube.com/watch?v=dQw4&t=3") == "yt:dQw4"
    assert keys.link_key("https://www.Example.com/a/?utm_x=1&b=2") == "url:example.com/a?b=2"


def test_name_key_when_there_is_no_link():
    assert keys.dedupe_key("", "System  Design!") == "name:systemdesign"
    assert keys.name_key("C++") != keys.name_key("C#")
    assert keys.find_urls("see https://a.dev/x). next") == ["https://a.dev/x"]


def test_manychat_token_is_removed():
    assert keys.clean_url("https://example.com/guide?mcp_token=eyJh.eyJi.sig&page=2") == "https://example.com/guide?page=2"
