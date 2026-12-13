"""Sign in to NUST LMS through AMS (ams.nust.edu.pk) from the terminal.

NUST turned off the Moodle mobile web service and moved sign-in to AMS: a
username/password step, then a verify step with a human check (a CAPTCHA).
This module does the parts a person shouldn't have to:

  start()  loads AMS, submits the username and password from the credentials
           file, and saves the verify page's check image (enlarged for a vision
           model to read).
  finish() submits the text read off that image, follows AMS back to the LMS
           and adopts the fresh MoodleSession, exactly like `login --session`.
           If the text was wrong, AMS shows a new image; finish() saves it and
           returns it so the caller can simply try again.

Credentials live in ~/.config/moodle-mcp/ams.env (mode 600), never on the
command line:

    NUST_USER=your.ad.username
    NUST_PASS=your password
    NTFY_URL=https://ntfy.sh/your-topic   # optional, pinged when the session dies

Between the two steps the AMS cookies and the verify form are kept in
~/.cache/moodle-mcp/ams-state.json (mode 600).
"""

from __future__ import annotations

import base64
import hashlib
import html
import http.cookiejar
import json
import os
import re
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from pathlib import Path

from .client import CACHE, Moodle, MoodleError

AMS = "https://ams.nust.edu.pk"
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/131.0 Safari/537.36")
CONFIG = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "moodle-mcp"
CREDS = CONFIG / "ams.env"
STATE = CACHE / "ams-state.json"
DEBUG = CACHE / "ams-last.html"
FLAG = CACHE / "session-dead.flag"
IMAGE_GLOB = "ams-check*"

TEMPLATE = """\
# NUST AMS sign-in for `moodle-mcp ams-login`. Keep this file mode 600.
NUST_USER=
NUST_PASS=
# Optional: ntfy topic URL pinged when the LMS session dies.
NTFY_URL=
"""


# --------------------------------------------------------------------------
# config
# --------------------------------------------------------------------------

def load_creds() -> dict[str, str]:
    if not CREDS.exists():
        CONFIG.mkdir(parents=True, exist_ok=True)
        CREDS.write_text(TEMPLATE)
        CREDS.chmod(0o600)
    out: dict[str, str] = {}
    for line in CREDS.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def notify(message: str) -> bool:
    """Push to NTFY_URL if one is configured. Never raises."""
    try:
        url = load_creds().get("NTFY_URL", "")
        if not url:
            return False
        req = urllib.request.Request(url, data=message.encode(),
                                     headers={"Title": "NUST LMS", "Tags": "key"})
        urllib.request.urlopen(req, timeout=15).read()
        return True
    except Exception:
        return False


# --------------------------------------------------------------------------
# HTML forms
# --------------------------------------------------------------------------

class _Forms(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.forms: list[dict] = []
        self.images: list[str] = []
        self._cur: dict | None = None

    def handle_starttag(self, tag, attrs):
        a = {k: (v or "") for k, v in attrs}
        if tag == "form":
            self._cur = {"action": a.get("action", ""),
                         "method": a.get("method", "get").lower(), "inputs": []}
            self.forms.append(self._cur)
        elif tag in ("input", "textarea") and self._cur is not None:
            self._cur["inputs"].append({"name": a.get("name", ""),
                                        "type": a.get("type", "text").lower(),
                                        "value": a.get("value", ""),
                                        "id": a.get("id", ""),
                                        "attrs": a})
        elif tag == "img" and a.get("src"):
            self.images.append(a["src"])

    def handle_endtag(self, tag):
        if tag == "form":
            self._cur = None


def _parse(page: str) -> _Forms:
    p = _Forms()
    p.feed(page)
    return p


def _is_trap(inp: dict) -> bool:
    """Hidden-from-people decoy fields: a person never fills these."""
    a = inp["attrs"]
    return (inp["name"].startswith("nx_hp") or a.get("tabindex") == "-1"
            or "data-lpignore" in a)


def _fill(form: dict, values: dict[str, str]) -> dict[str, str]:
    data: dict[str, str] = {}
    for inp in form["inputs"]:
        if not inp["name"] or inp["type"] in ("submit", "button", "image"):
            continue
        if inp["type"] in ("checkbox", "radio") and "checked" not in inp["attrs"]:
            continue
        data[inp["name"]] = "" if _is_trap(inp) else inp["value"]
    data.update(values)
    return data


def _text_field(form: dict) -> str | None:
    """The one visible text box on the verify form."""
    for inp in form["inputs"]:
        if inp["type"] in ("text", "") and inp["name"] and not _is_trap(inp):
            return inp["name"]
    return None


# --------------------------------------------------------------------------
# session plumbing
# --------------------------------------------------------------------------

class _Browser:
    def __init__(self, moodle: Moodle, cookies: list[dict] | None = None) -> None:
        self.jar = http.cookiejar.CookieJar()
        for c in cookies or []:
            self.jar.set_cookie(http.cookiejar.Cookie(
                0, c["name"], c["value"], None, False, c["domain"],
                bool(c["domain"]), c["domain"].startswith("."), c["path"], True,
                c["secure"], None, False, None, None, {}))
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPSHandler(context=moodle._ctx),
            urllib.request.HTTPCookieProcessor(self.jar))

    def go(self, url: str, data: dict | None = None,
           referer: str | None = None) -> tuple[str, str]:
        body = urllib.parse.urlencode(data).encode() if data is not None else None
        headers = {"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"}
        if referer:
            headers["Referer"] = referer
            headers["Origin"] = "{0.scheme}://{0.netloc}".format(urllib.parse.urlparse(referer))
        req = urllib.request.Request(url, data=body, headers=headers)
        with self.opener.open(req, timeout=60) as r:
            return r.geturl(), r.read().decode("utf8", "replace")

    def raw(self, url: str, referer: str) -> bytes:
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Referer": referer})
        with self.opener.open(req, timeout=60) as r:
            return r.read()

    def cookie(self, name: str, host: str) -> str | None:
        for c in self.jar:
            if c.name == name and host.endswith(c.domain.lstrip(".")):
                return c.value
        return None

    def dump(self) -> list[dict]:
        return [{"name": c.name, "value": c.value, "domain": c.domain,
                 "path": c.path, "secure": c.secure} for c in self.jar]


def _save_state(state: dict) -> None:
    CACHE.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(state))
    STATE.chmod(0o600)


def _debug(page: str) -> None:
    CACHE.mkdir(parents=True, exist_ok=True)
    DEBUG.write_text(page)
    DEBUG.chmod(0o600)


def _error_text(page: str) -> str:
    m = re.search(r'class="[^"]*(?:alert|error|danger)[^"]*"[^>]*>(.*?)</', page, re.S | re.I)
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", m.group(1)))).strip() if m else ""


def _image_suffix(img: bytes) -> str:
    if img[:4] == b"RIFF" and img[8:12] == b"WEBP":
        return ".webp"
    for magic, ext in ((b"\x89PNG\r\n\x1a\n", ".png"), (b"\xff\xd8\xff", ".jpg"),
                       (b"GIF87a", ".gif"), (b"GIF89a", ".gif")):
        if img.startswith(magic):
            return ext
    return ".png"


def _magnify(img: bytes, factor: int = 4) -> bytes | None:
    """A larger, plain-background copy so a vision model can read the text.

    Check images are often 100-150px wide; at that size a model can miss the
    digits. Pillow is optional: without it the original is used unchanged."""
    try:
        from PIL import Image
    except ImportError:
        return None
    try:
        import io
        im = Image.open(io.BytesIO(img)).convert("RGBA")
        bg = Image.new("RGBA", im.size, (255, 255, 255, 255))
        im = Image.alpha_composite(bg, im).convert("RGB")
        im = im.resize((im.width * factor, im.height * factor), Image.NEAREST)
        out = io.BytesIO()
        im.save(out, "PNG")
        return out.getvalue()
    except Exception:
        return None


def _clean(img: bytes, factor: int = 6) -> bytes | None:
    """A denoised, upscaled copy for a vision model to read.

    The check image is covered in thin coloured noise lines. A mode filter
    (each pixel becomes the most common colour in its neighbourhood) removes
    the lines while keeping the thicker glyph strokes."""
    try:
        from PIL import Image, ImageFilter
    except ImportError:
        return None
    try:
        import io
        im = Image.open(io.BytesIO(img)).convert("RGB")
        im = im.filter(ImageFilter.ModeFilter(5))
        im = im.resize((im.width * factor, im.height * factor), Image.LANCZOS)
        out = io.BytesIO()
        im.save(out, "PNG")
        return out.getvalue()
    except Exception:
        return None


def _save_image(img: bytes) -> Path:
    """Save the check image plus enlarged and denoised copies.

    Returns the denoised copy when available (easiest to read), else the
    enlarged one, else the original."""
    CACHE.mkdir(parents=True, exist_ok=True)
    for old in CACHE.glob(IMAGE_GLOB):
        old.unlink(missing_ok=True)
    path = CACHE / ("ams-check" + _image_suffix(img))
    path.write_bytes(img)
    path.chmod(0o600)
    big = _magnify(img)
    if big:
        (CACHE / "ams-check-big.png").write_bytes(big)
        (CACHE / "ams-check-big.png").chmod(0o600)
    clean = _clean(img)
    if clean:
        c = CACHE / "ams-check-clean.png"
        c.write_bytes(clean)
        c.chmod(0o600)
        return c
    if big:
        return CACHE / "ams-check-big.png"
    return path


def _clear() -> None:
    STATE.unlink(missing_ok=True)
    FLAG.unlink(missing_ok=True)
    for old in CACHE.glob(IMAGE_GLOB):
        old.unlink(missing_ok=True)


def _adopt_lms(moodle: Moodle, b: _Browser) -> dict:
    """Ride the AMS sign-on into the LMS and keep its MoodleSession."""
    final, page = b.go(f"{moodle.url}/my/")
    host = urllib.parse.urlparse(final).hostname or ""
    if host != moodle.host or "/login/" in final:
        _debug(page)
        raise MoodleError(f"AMS did not hand over to the LMS (ended at {final}); "
                          f"page saved to {DEBUG}")
    sess = b.cookie("MoodleSession", moodle.host)
    if not sess:
        raise MoodleError("LMS opened but no MoodleSession cookie was set")
    return moodle.login_session(sess)


def _check_images(parsed: _Forms) -> list[str]:
    return [s for s in parsed.images
            if s.startswith("data:") or not re.search(r"logo|icon|\.svg", s, re.I)]


def _save_verify(b: _Browser, url: str, page: str) -> Path | None:
    """If this is the check page, save its image and the form state.

    Returns the saved image path, or None when the page is not the check page.
    """
    parsed = _parse(page)
    verify = next((f for f in parsed.forms if _text_field(f)
                   and not any(i["type"] == "password" for i in f["inputs"])), None)
    if verify is None:
        return None
    srcs = _check_images(parsed)
    if not srcs:
        _debug(page)
        raise MoodleError(f"Check page has no image I recognise; page saved to {DEBUG}")
    src = srcs[0]
    if src.startswith("data:"):
        img = base64.b64decode(src.split(",", 1)[1])
        cid = hashlib.md5(img).hexdigest()
    else:
        img = b.raw(urllib.parse.urljoin(url, src), referer=url)
        m = re.search(r"id=([a-f0-9]+)", src)
        cid = m.group(1) if m else hashlib.md5(img).hexdigest()
    path = _save_image(img)
    _save_state({"url": url, "action": urllib.parse.urljoin(url, verify["action"] or url),
                 "field": _text_field(verify), "data": _fill(verify, {}),
                 "cookies": b.dump(), "captcha_id": cid})
    return path


# --------------------------------------------------------------------------
# the two steps
# --------------------------------------------------------------------------

def start(moodle: Moodle) -> dict:
    """Password step. Returns {"done": True, ...} if no check was asked for,
    else {"done": False, "image": path} with the check image saved."""
    creds = load_creds()
    user, pw = creds.get("NUST_USER", ""), creds.get("NUST_PASS", "")
    if not user or not pw:
        raise MoodleError(f"Fill in NUST_USER and NUST_PASS in {CREDS} first.")

    b = _Browser(moodle)
    url, page = b.go(f"{AMS}/login.php")
    forms = [f for f in _parse(page).forms
             if any(i["type"] == "password" for i in f["inputs"])]
    if not forms:
        # Already signed in to AMS (shouldn't happen with a fresh jar).
        _clear()
        return {"done": True, **_adopt_lms(moodle, b)}
    form = forms[0]
    data = _fill(form, {"username": user, "password": pw})
    url, page = b.go(urllib.parse.urljoin(url, form["action"] or url), data, referer=url)

    parsed = _parse(page)
    if any(i["type"] == "password" for f in parsed.forms for i in f["inputs"]):
        _debug(page)
        raise MoodleError("AMS rejected the username or password"
                          + (f": {_error_text(page)}" if _error_text(page) else "")
                          + f" (page saved to {DEBUG})")

    path = _save_verify(b, url, page)
    if path is None:
        _clear()
        return {"done": True, **_adopt_lms(moodle, b)}
    return {"done": False, "image": str(path),
            "next": "read the image, then run: moodle-mcp ams-login --code <text>"}


def refresh(moodle: Moodle) -> dict:
    """Ask AMS for a fresh check image (the page's "New picture" button).

    Safe to call as often as needed: it does not attempt a sign-in, it only
    replaces the picture. Use it when the current one is hard to read.
    Returns {"done": False, "image": path}."""
    if not STATE.exists():
        raise MoodleError("No sign-in in progress. Run `moodle-mcp ams-login` first.")
    st = json.loads(STATE.read_text())
    b = _Browser(moodle, st["cookies"])
    url, page = b.go(st["url"])
    form = next((f for f in _parse(page).forms if _fill(f, {}).get("action") == "new"),
                None)
    if form is None:
        _debug(page)
        raise MoodleError(f"No 'New picture' button on the check page; page saved to {DEBUG}")
    url, page = b.go(urllib.parse.urljoin(url, form["action"] or url),
                     _fill(form, {}), referer=url)
    path = _save_verify(b, url, page)
    if path is None:
        _debug(page)
        raise MoodleError(f"AMS did not show a new check image; page saved to {DEBUG}")
    return {"done": False, "image": str(path),
            "next": "read the image, then run: moodle-mcp ams-login --code <text>"}


def finish(moodle: Moodle, text: str) -> dict:
    """Verify step: submit the text read off the image.

    Returns {"done": True, ...} on success. If AMS rejected the text it shows a
    fresh image, which is saved and returned as {"done": False, "image": ...,
    "error": ...} so the caller can read it and try again."""
    if not STATE.exists():
        raise MoodleError("No sign-in in progress. Run `moodle-mcp ams-login` first.")
    st = json.loads(STATE.read_text())
    b = _Browser(moodle, st["cookies"])

    # The picture expires after ~120s. If it rotated since we saved it, hand
    # back a fresh one rather than submit a code against a stale picture.
    try:
        url0, page0 = b.go(st["url"])
    except Exception:
        url0, page0 = st["url"], ""
    cur = re.search(r"captcha\.php\?id=([a-f0-9]+)", page0)
    if cur and st.get("captcha_id") and cur.group(1) != st["captcha_id"]:
        path = _save_verify(b, url0, page0)
        if path is not None:
            return {"done": False, "image": str(path),
                    "error": "the picture expired, here is a fresh one",
                    "next": "read the new image, then run `moodle-mcp ams-login --code <text>` again"}

    data = dict(st["data"])
    data[st["field"]] = text.strip()
    url, page = b.go(st["action"], data, referer=st["url"])

    parsed = _parse(page)
    if any(i["type"] == "password" for f in parsed.forms for i in f["inputs"]):
        _debug(page)
        raise MoodleError("Your AMS sign-in session expired. "
                          "Run `moodle-mcp ams-login` again.")

    path = _save_verify(b, url, page)
    if path is not None:
        _debug(page)
        err = _error_text(page) or "that code was not accepted"
        return {"done": False, "image": str(path), "error": err,
                "next": "read the new image, then run `moodle-mcp ams-login --code <text>` again"}

    if urllib.parse.urlparse(url).hostname == urllib.parse.urlparse(AMS).hostname:
        _debug(page)
        err = _error_text(page)
        raise MoodleError("AMS did not accept that" + (f": {err}" if err else "")
                          + ". Run `moodle-mcp ams-login` again for a new image.")

    who = _adopt_lms(moodle, b)
    _clear()
    return {"done": True, **who}
