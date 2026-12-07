"""Moodle web-service client that survives real-world university servers.

Two things break stock HTTP clients against Moodle installs in the wild, both
handled here transparently:

1. Incomplete TLS chains. Many campus servers present only the leaf certificate
   and omit the intermediate. Rather than disabling verification, we chase the
   AIA "CA Issuers" URL in the leaf, download the missing intermediate, cache
   it, and retry with a repaired trust store. Verification stays on.

2. Polluted response bodies. Local plugins sometimes echo HTML before the JSON
   payload (NUST prints an HTML comment on every single response), which makes
   standard JSON parsing fail. We slice from the first structural character.
"""

from __future__ import annotations

import json
import os
import re
import base64
import socket
import ssl
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

DEFAULT_URL = "https://lms.nust.edu.pk"
SERVICE = "moodle_mobile_app"
UA = "MoodleMobile/4.5.0 (Linux) moodle-mcp"

CACHE = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "moodle-mcp"


class MoodleError(RuntimeError):
    """A Moodle-side error (bad login, revoked token, refused function)."""


# --------------------------------------------------------------------------
# TLS repair
# --------------------------------------------------------------------------

# OpenSSL's SSL_OP_ALLOW_UNSAFE_LEGACY_RENEGOTIATION; the ssl module does not name it.
# OP_LEGACY_SERVER_CONNECT alone is not enough for lms.nust.edu.pk under OpenSSL 3:
# the handshake still fails with UNSAFE_LEGACY_RENEGOTIATION_DISABLED.
_ALLOW_UNSAFE_LEGACY_RENEGOTIATION = 0x40000


def _allow_legacy_renegotiation(ctx: ssl.SSLContext) -> None:
    if hasattr(ssl, "OP_LEGACY_SERVER_CONNECT"):
        ctx.options |= ssl.OP_LEGACY_SERVER_CONNECT
    ctx.options |= _ALLOW_UNSAFE_LEGACY_RENEGOTIATION


def _legacy_context(cafile: Path | None = None) -> ssl.SSLContext:
    """Context tolerant of old servers but still verifying certificates."""
    ctx = ssl.create_default_context(cafile=str(cafile) if cafile else None)
    # Campus servers are often stuck on TLS 1.2 without secure renegotiation.
    _allow_legacy_renegotiation(ctx)
    try:
        ctx.set_ciphers("DEFAULT:@SECLEVEL=1")
    except ssl.SSLError:
        pass
    return ctx


def _der_to_pem(der: bytes) -> bytes:
    b64 = base64.encodebytes(der).decode("ascii")
    return f"-----BEGIN CERTIFICATE-----\n{b64}-----END CERTIFICATE-----\n".encode()


def _peek_leaf(host: str, port: int) -> bytes | None:
    """Grab the server's leaf certificate without trusting it.

    We are only reading the certificate to discover where its issuer lives.
    Nothing is trusted on the basis of this handshake; the real verification
    happens afterwards against the system root store.
    """
    ctx = ssl.create_default_context()
    _allow_legacy_renegotiation(ctx)
    try:
        ctx.set_ciphers("DEFAULT:@SECLEVEL=0")
    except ssl.SSLError:
        pass
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    try:
        with socket.create_connection((host, port), timeout=20) as sock:
            with ctx.wrap_socket(sock, server_hostname=host) as ss:
                return ss.getpeercert(binary_form=True)
    except OSError:
        return None


def _aia_urls(der: bytes) -> list[str]:
    """Pull CA-Issuers URLs out of a DER certificate.

    The AIA extension stores URLs as plain IA5Strings, so they appear verbatim
    in the DER. Scanning for them avoids a hard dependency on a full ASN.1
    parser just to repair someone else's server config.
    """
    found = re.findall(rb"https?://[\x21-\x7e]{6,200}?\.(?:crt|cer|p7c|p7b)", der)
    return [u.decode("ascii", "ignore") for u in found]


def _fetch_missing_intermediate(host: str, port: int = 443,
                                refresh: bool = False) -> Path | None:
    """Recover the intermediate the server failed to send, and cache a bundle.

    Returns a PEM file of system roots plus the recovered intermediate, or None
    if recovery was not possible (in which case we fail closed, never insecure).
    With refresh=True a cached bundle is discarded and rebuilt.
    """
    CACHE.mkdir(parents=True, exist_ok=True)
    bundle = CACHE / f"{host}-chain.pem"
    if bundle.exists():
        if not refresh:
            return bundle
        bundle.unlink()

    der = _peek_leaf(host, port)
    if not der:
        return None

    roots = None
    for cand in ("/etc/ssl/certs/ca-certificates.crt",
                 "/etc/pki/tls/certs/ca-bundle.crt",
                 "/etc/ssl/cert.pem"):
        if Path(cand).exists():
            roots = Path(cand).read_bytes()
            break
    if roots is None:
        try:
            import certifi
            roots = Path(certifi.where()).read_bytes()
        except Exception:
            return None

    extra = b""
    for url in _aia_urls(der)[:3]:
        try:
            with urllib.request.urlopen(url, timeout=30) as r:
                blob = r.read()
        except Exception:
            continue
        # Issuer certs are served as DER far more often than PEM.
        extra += blob if b"-----BEGIN CERT" in blob else _der_to_pem(blob)
    if not extra:
        return None

    bundle.write_bytes(roots + b"\n" + extra)
    return bundle


# --------------------------------------------------------------------------
# Client
# --------------------------------------------------------------------------

class Moodle:
    def __init__(self, url: str | None = None, token: str | None = None,
                 timeout: int = 60) -> None:
        self.url = (url or os.environ.get("MOODLE_URL") or DEFAULT_URL).rstrip("/")
        self.host = urllib.parse.urlparse(self.url).hostname or ""
        self.token = token or os.environ.get("MOODLE_TOKEN") or ""
        # Browser-session mode (see web.py): the MoodleSession cookie value.
        self.session = "" if self.token else os.environ.get("MOODLE_SESSION", "")
        self.sesskey = ""
        self.fullname: str | None = None
        self._uid: int | None = None
        self.timeout = timeout
        self._ctx = _legacy_context()
        self._repairs = 0
        self._siteinfo: dict | None = None

    # -- transport ---------------------------------------------------------

    def _open(self, req: urllib.request.Request, want_url: bool = False):
        try:
            opener = urllib.request.build_opener(
                urllib.request.HTTPSHandler(context=self._ctx))
            with opener.open(req, timeout=self.timeout) as r:
                return (r.geturl(), r.read()) if want_url else r.read()
        except urllib.error.URLError as e:
            broken_chain = isinstance(e.reason, ssl.SSLCertVerificationError)
            if broken_chain and self._repairs < 2:
                # Server omitted its intermediate. Repair trust, then retry. If
                # a cached bundle still fails, the cert was renewed and the
                # intermediate changed: re-fetch it and retry once more.
                cached = (CACHE / f"{self.host}-chain.pem").exists()
                refresh = self._repairs == 1
                self._repairs = 1 if cached and not refresh else 2
                bundle = _fetch_missing_intermediate(self.host, refresh=refresh)
                if bundle:
                    self._ctx = _legacy_context(bundle)
                    return self._open(req, want_url)
                raise MoodleError(
                    f"TLS verification failed for {self.host} and the missing "
                    f"intermediate could not be recovered: {e.reason}") from e
            raise

    @staticmethod
    def _parse(raw: bytes) -> Any:
        """Strip any preamble a local plugin printed before the JSON body."""
        text = raw.decode("utf8", "replace")
        spots = [p for p in (text.find("{"), text.find("[")) if p != -1]
        if not spots:
            raise MoodleError(f"non-JSON response: {text[:200]}")
        return json.loads(text[min(spots):])

    # -- auth --------------------------------------------------------------

    def login(self, username: str, password: str, save: bool = True) -> str:
        data = urllib.parse.urlencode(
            {"username": username, "password": password, "service": SERVICE}
        ).encode()
        req = urllib.request.Request(f"{self.url}/login/token.php", data=data,
                                     headers={"User-Agent": UA})
        out = self._parse(self._open(req))
        if "token" not in out:
            raise MoodleError(out.get("error") or f"login failed: {out}")
        self.token = out["token"]
        if save:
            self._save_token()
            self._session_path().unlink(missing_ok=True)
        return self.token

    def login_session(self, cookie: str, save: bool = True) -> dict:
        """Adopt a signed-in browser's MoodleSession cookie.

        Accepts the bare value or a "MoodleSession=..." pair copied from the
        browser. Fails if the cookie does not belong to a live session."""
        cookie = cookie.strip()
        m = re.search(r"MoodleSession=([^;\s]+)", cookie)
        self.session, self.token = (m.group(1) if m else cookie), ""
        self._start_session()
        if save:
            CACHE.mkdir(parents=True, exist_ok=True)
            p = self._session_path()
            p.write_text(json.dumps({"url": self.url, "session": self.session}))
            p.chmod(0o600)
            self._token_path().unlink(missing_ok=True)
        return {"fullname": self.fullname, "userid": self._uid}

    def _session_path(self) -> Path:
        return CACHE / f"{self.host}.session.json"

    def _start_session(self) -> None:
        from . import web
        page = self.web_get("/my/").decode("utf8", "replace")
        try:
            cfg = web.page_config(page)
        except LookupError:
            raise MoodleError(
                "The LMS session has expired. Sign in again in your browser, then "
                "run `moodle-mcp login --session` with the new MoodleSession cookie.")
        self.sesskey, self._uid, self.fullname = cfg["sesskey"], cfg["userid"], cfg["fullname"]

    def _token_path(self) -> Path:
        return CACHE / f"{self.host}.token.json"

    def _save_token(self) -> None:
        CACHE.mkdir(parents=True, exist_ok=True)
        p = self._token_path()
        p.write_text(json.dumps({"url": self.url, "token": self.token}))
        p.chmod(0o600)

    def load_cached_token(self) -> bool:
        p = self._token_path()
        if p.exists():
            self.token = json.loads(p.read_text()).get("token", "")
            if self.token:
                return True
        p = self._session_path()
        if p.exists():
            self.session = json.loads(p.read_text()).get("session", "")
            return bool(self.session)
        return False

    def ensure_auth(self) -> None:
        """Token or session from env, else cache, else MOODLE_USER/MOODLE_PASS."""
        if self.session and not self.sesskey:
            self._start_session()
        if self.token or self.session:
            return
        if self.load_cached_token():
            if self.session:
                self._start_session()
            return
        user = os.environ.get("MOODLE_USER")
        pw = os.environ.get("MOODLE_PASS")
        if user and pw:
            self.login(user, pw)
            return
        raise MoodleError(
            "No credentials. Run `moodle-mcp login` (or `login --session` if your "
            "site signs in through a portal), or set MOODLE_TOKEN / MOODLE_SESSION.")

    # -- web services ------------------------------------------------------

    def call(self, fn: str, **params: Any) -> Any:
        """Invoke any Moodle web-service function.

        Lists/dicts are flattened into Moodle's PHP-style bracket syntax, so
        call(..., courseids=[1, 2]) becomes courseids[0]=1&courseids[1]=2.
        """
        self.ensure_auth()
        if self.session:
            return self.ajax(fn, **params)
        flat: dict[str, Any] = {
            "wstoken": self.token,
            "wsfunction": fn,
            "moodlewsrestformat": "json",
        }

        def walk(key: str, val: Any) -> None:
            if isinstance(val, (list, tuple)):
                for i, v in enumerate(val):
                    walk(f"{key}[{i}]", v)
            elif isinstance(val, dict):
                for k, v in val.items():
                    walk(f"{key}[{k}]", v)
            elif isinstance(val, bool):
                flat[key] = int(val)
            elif val is not None:
                flat[key] = val

        for k, v in params.items():
            walk(k, v)

        req = urllib.request.Request(
            f"{self.url}/webservice/rest/server.php",
            data=urllib.parse.urlencode(flat).encode(),
            headers={"User-Agent": UA},
        )
        out = self._parse(self._open(req))
        if isinstance(out, dict):
            if out.get("errorcode") in ("invalidtoken", "accessexception"):
                raise MoodleError(
                    f"{out.get('errorcode')}: {out.get('message')} "
                    "(token may have been revoked; re-run login)")
            if "exception" in out:
                raise MoodleError(f"{out.get('errorcode')}: {out.get('message')}")
        return out

    # -- browser session ---------------------------------------------------

    def _web(self, path: str, data: bytes | None = None,
             ctype: str | None = None) -> tuple[str, bytes]:
        url = path if path.startswith("http") else f"{self.url}{path}"
        headers = {"User-Agent": "Mozilla/5.0 moodle-mcp",
                   "Cookie": f"MoodleSession={self.session}"}
        if ctype:
            headers["Content-Type"] = ctype
        req = urllib.request.Request(url, data=data, headers=headers)
        final, body = self._open(req, want_url=True)
        if urllib.parse.urlparse(final).hostname != self.host or "/login/" in final:
            raise MoodleError(
                "The LMS session has expired. Sign in again in your browser, then "
                "run `moodle-mcp login --session` with the new MoodleSession cookie.")
        return final, body

    def web_get(self, path: str, want_url: bool = False):
        final, body = self._web(path)
        return (final, body) if want_url else body

    def web_post(self, path: str, data: bytes, ctype: str) -> bytes:
        return self._web(path, data, ctype)[1]

    def ajax(self, fn: str, **params: Any) -> Any:
        """Call a function through /lib/ajax/service.php with the session."""
        if not self.sesskey:
            self._start_session()
        body = json.dumps([{"index": 0, "methodname": fn, "args": params}]).encode()
        raw = self.web_post(f"/lib/ajax/service.php?sesskey={self.sesskey}&info={fn}",
                            body, "application/json")
        out = self._parse(raw)
        out = out[0] if isinstance(out, list) and out else out
        if out.get("error"):
            ex = out.get("exception") or {}
            code = ex.get("errorcode") or out.get("errorcode")
            if code == "servicenotavailable":
                raise MoodleError(
                    f"{fn} is not available with a browser session on this site")
            raise MoodleError(f"{code}: {ex.get('message') or out.get('error')}")
        return out.get("data")

    # -- convenience -------------------------------------------------------

    @property
    def siteinfo(self) -> dict:
        if self._siteinfo is None:
            if self.session:
                self.ensure_auth()
                self._siteinfo = {"fullname": self.fullname, "userid": self._uid,
                                  "siteurl": self.url, "functions": [],
                                  "sitename": None, "username": None}
            else:
                self._siteinfo = self.call("core_webservice_get_site_info")
        return self._siteinfo

    @property
    def userid(self) -> int:
        return int(self.siteinfo["userid"])

    def has(self, fn: str) -> bool:
        """Is a web-service function exposed to this token?"""
        return any(f["name"] == fn for f in self.siteinfo.get("functions", []))

    def download(self, fileurl: str, dest: Path) -> Path:
        """Download a pluginfile URL, authenticating via token or session."""
        self.ensure_auth()
        if self.session:
            url = fileurl.replace("/webservice/pluginfile.php", "/pluginfile.php")
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(self.web_get(url))
            return dest
        sep = "&" if "?" in fileurl else "?"
        req = urllib.request.Request(f"{fileurl}{sep}token={self.token}",
                                     headers={"User-Agent": UA})
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(self._open(req))
        return dest
