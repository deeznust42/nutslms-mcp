from moodle_mcp import ams

LOGIN = '''<form method="post" action="login.php">
<input type="hidden" name="_csrf" value="abc">
<input id="nx_hp_field" name="nx_hp_field" type="text" tabindex="-1" data-lpignore="true" value="x">
<input id="username" name="username" type="text" value="">
<input id="password" name="password" type="password">
<button type="submit">Sign in</button></form>'''

VERIFY = '''<img src="/img/nust-logo.png"><img src="captcha.php?t=1">
<form method="post" action="verify.php">
<input type="hidden" name="_csrf" value="def">
<input type="hidden" name="action" value="new">
<button type="submit">New picture</button></form>
<form method="post" action="verify.php">
<input type="hidden" name="_csrf" value="def">
<input id="captcha" name="captcha" type="text" placeholder="Type the 6 characters"></form>'''


def test_login_form_fills_and_leaves_decoy_empty():
    f = ams._parse(LOGIN).forms[0]
    d = ams._fill(f, {"username": "u", "password": "p"})
    assert d == {"_csrf": "abc", "nx_hp_field": "", "username": "u", "password": "p"}


def test_verify_form_finds_text_box_and_image():
    p = ams._parse(VERIFY)
    f = [x for x in p.forms if ams._text_field(x)][0]
    assert ams._text_field(f) == "captcha"
    assert ams._fill(f, {})["_csrf"] == "def"
    assert [s for s in p.images if "logo" not in s] == ["captcha.php?t=1"]


def test_new_picture_form_is_recognised():
    p = ams._parse(VERIFY)
    new = [x for x in p.forms if ams._fill(x, {}).get("action") == "new"]
    assert len(new) == 1 and not ams._text_field(new[0])


PNG = (b"\x89PNG\r\n\x1a\n" + b"\x00" * 40)


def test_image_suffix_sniffs_the_real_format():
    assert ams._image_suffix(PNG) == ".png"
    assert ams._image_suffix(b"\xff\xd8\xff\xe0rest") == ".jpg"
    assert ams._image_suffix(b"GIF89a....") == ".gif"
    assert ams._image_suffix(b"RIFF\x00\x00\x00\x00WEBPVP8 ") == ".webp"


TINY_PNG = __import__("base64").b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACoQ0T9AAAADUlEQVR42mP8z8AAAwAB/AL+6wAAAABJRU5ErkJggg==")


def test_save_verify_writes_image_and_state(tmp_path, monkeypatch):
    monkeypatch.setattr(ams, "CACHE", tmp_path)
    monkeypatch.setattr(ams, "STATE", tmp_path / "state.json")
    monkeypatch.setattr(ams, "FLAG", tmp_path / "dead.flag")

    class FakeBrowser:
        def raw(self, url, referer):
            return TINY_PNG

        def dump(self):
            return [{"name": "PHPSESSID", "value": "x", "domain": "ams.nust.edu.pk",
                     "path": "/", "secure": True}]

    path = ams._save_verify(FakeBrowser(), "https://ams.nust.edu.pk/verify.php", VERIFY)
    assert path and path.exists() and path.name.startswith("ams-check")
    st = __import__("json").loads((tmp_path / "state.json").read_text())
    assert st["field"] == "captcha" and st["action"].endswith("verify.php")


def test_login_page_is_not_a_check_page(tmp_path, monkeypatch):
    monkeypatch.setattr(ams, "CACHE", tmp_path)
    assert ams._save_verify(object(), "https://ams.nust.edu.pk/login.php", LOGIN) is None
