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
<input name="nx_hp_field" type="text" tabindex="-1">
<input name="answer" type="text"></form>'''


def test_login_form_fills_and_leaves_decoy_empty():
    f = ams._parse(LOGIN).forms[0]
    d = ams._fill(f, {"username": "u", "password": "p"})
    assert d == {"_csrf": "abc", "nx_hp_field": "", "username": "u", "password": "p"}


def test_verify_form_finds_text_box_and_image():
    p = ams._parse(VERIFY)
    f = p.forms[0]
    assert ams._text_field(f) == "answer"
    assert ams._fill(f, {})["_csrf"] == "def"
    assert [s for s in p.images if "logo" not in s] == ["captcha.php?t=1"]
