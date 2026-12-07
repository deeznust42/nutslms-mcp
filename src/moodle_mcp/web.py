"""Browser-session mode, for sites that have switched off the mobile web service.

NUST moved its sign-in to a separate portal (AMS) with two-step verification and
a human check, and turned off the Moodle mobile service, so a username and
password can no longer be swapped for a token. What still works is the session
a real browser gets after signing in: the MoodleSession cookie.

With that cookie we can call the handful of functions Moodle marks as AJAX
callable through /lib/ajax/service.php, and read everything else from the same
HTML pages a student sees. The functions here return data in the same shape as
the web-service calls they stand in for, so lms.py barely has to care.
"""

from __future__ import annotations

import html
import json
import os
import re
import urllib.parse
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, TYPE_CHECKING

if TYPE_CHECKING:
    from .client import Moodle


def _text(s: str) -> str:
    s = re.sub(r"<(script|style)\b.*?</\1>", " ", s, flags=re.S | re.I)
    s = re.sub(r"<[^>]+>", " ", s)
    return re.sub(r"\s+", " ", html.unescape(s)).strip()


def _attr(tag: str, name: str) -> str | None:
    m = re.search(rf'\b{name}\s*=\s*"([^"]*)"', tag)
    return html.unescape(m.group(1)) if m else None


# --------------------------------------------------------------------------
# Session bootstrap
# --------------------------------------------------------------------------

def page_config(page: str) -> dict:
    """Pull sesskey, user id and full name out of any logged-in page."""
    m = re.search(r'"sesskey":"([^"]+)"', page)
    if not m:
        raise LookupError("not logged in")
    uid = re.search(r'data-userid="(\d+)"', page) or re.search(r'"userId":(\d+)', page)
    name = (re.search(r'class="[^"]*\busertext\b[^"]*"[^>]*>([^<]+)<', page)
            or re.search(r'<span class="usertext[^"]*">([^<]+)</span>', page))
    if not name:
        # Boost and most themes: the avatar's alt / title carries the full name.
        name = (re.search(r'class="userpicture[^"]*"[^>]*alt="([^"]+)"', page)
                or re.search(r'class="userinitials[^"]*"[^>]*title="([^"]+)"', page))
    return {
        "sesskey": m.group(1),
        "userid": int(uid.group(1)) if uid else None,
        "fullname": html.unescape(name.group(1)).strip() if name else None,
    }


# --------------------------------------------------------------------------
# Course listing
# --------------------------------------------------------------------------

def courses(m: "Moodle") -> list[dict]:
    d = m.ajax("core_course_get_enrolled_courses_by_timeline_classification",
               classification="inprogress", limit=0, offset=0)
    return [{
        "id": c["id"], "shortname": c.get("shortname"),
        "fullname": c.get("fullname"), "startdate": c.get("startdate"),
        "enddate": c.get("enddate"), "progress": c.get("progress"),
    } for c in d.get("courses", [])]


# --------------------------------------------------------------------------
# Course contents
# --------------------------------------------------------------------------

_MODTYPE = re.compile(r"\bmodtype_(\w+)")


class _CourseParser(HTMLParser):
    """Walks a course page, collecting sections and the activities inside them."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.sections: list[dict] = []
        self.mod: dict | None = None
        self.depth = 0          # nesting depth inside the current activity <li>
        self.grab: str | None = None
        self.buf: list[str] = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        cls = a.get("class") or ""
        if tag == "li" and re.search(r"\bsection\b", cls) and "data-sectionid" in a or \
           tag == "li" and a.get("data-for") == "section":
            self.sections.append({"name": a.get("data-sectionname") or a.get("aria-label") or "",
                                  "summary": "", "modules": []})
            return
        if tag == "li" and re.search(r"\bactivity\b", cls) and self.mod is None:
            mt = _MODTYPE.search(cls)
            cmid = a.get("data-id") or (a.get("id") or "").replace("module-", "")
            self.mod = {"id": int(cmid) if cmid.isdigit() else None,
                        "modname": mt.group(1) if mt else None,
                        "name": "", "url": None, "description": ""}
            self.depth = 1
            if not self.sections:
                self.sections.append({"name": "", "summary": "", "modules": []})
            self.sections[-1]["modules"].append(self.mod)
            return
        if self.mod is not None:
            if tag == "li":
                self.depth += 1
            if tag == "a" and not self.mod["url"] and "/mod/" in (a.get("href") or ""):
                self.mod["url"] = a["href"]
            if "instancename" in cls and not self.mod["name"]:
                self.grab, self.buf = "name", []
            elif ("contentafterlink" in cls or "activity-altcontent" in cls
                  or "description-inner" in cls) and not self.mod["description"]:
                self.grab, self.buf = "description", []
        elif self.sections and ("sectionname" in cls) and not self.sections[-1]["name"]:
            self.grab, self.buf = "section", []

    def handle_endtag(self, tag):
        if self.grab and tag in ("span", "div", "h3", "h2", "a"):
            text = re.sub(r"\s+", " ", "".join(self.buf)).strip()
            if self.grab == "section":
                self.sections[-1]["name"] = text
            elif self.mod is not None:
                if self.grab == "name":
                    # Moodle appends a hidden "File", "Assignment" etc. label.
                    text = re.sub(r"\s+(File|Folder|Assignment|Quiz|URL|Page|Forum|"
                                  r"Announcements|Label|Turnitin.*)$", "", text)
                self.mod[self.grab] = text
            self.grab = None
        if self.mod is not None and tag == "li":
            self.depth -= 1
            if self.depth == 0:
                self.mod = None

    def handle_data(self, data):
        if self.grab:
            self.buf.append(data)


def _files_on(m: "Moodle", modname: str, url: str) -> list[dict]:
    """The files behind a resource or folder activity."""
    if modname not in ("resource", "folder"):
        return []
    if modname == "resource":
        # Without forceview Moodle redirects to the file itself, and we would
        # download the whole thing just to learn its URL.
        url += ("&" if "?" in url else "?") + "forceview=1"
    try:
        final, body = m.web_get(url, want_url=True)
    except Exception:
        return []
    if "pluginfile.php" in final:          # resource redirected straight to its file
        links = [final]
    else:
        page = body.decode("utf8", "replace")
        links = [html.unescape(h) for h in
                 re.findall(r'href="([^"]*pluginfile\.php[^"]*)"', page)]
    out, seen = [], set()
    for link in links:
        clean = re.sub(r"[?&]forcedownload=1", "", link)
        if clean in seen or "/mod_folder/intro" in clean or "/intro/" in clean:
            continue
        seen.add(clean)
        out.append({"type": "file",
                    "filename": urllib.parse.unquote(Path(clean.split("?")[0]).name),
                    "fileurl": clean, "filesize": None, "timemodified": None})
    return out


def course_contents(m: "Moodle", courseid: int, with_files: bool = True) -> list[dict]:
    page = m.web_get(f"/course/view.php?id={courseid}").decode("utf8", "replace")
    p = _CourseParser()
    p.feed(page)
    mods = [mod for sec in p.sections for mod in sec["modules"]]
    for mod in mods:
        mod["contents"] = []
    todo = [mod for mod in mods if with_files and mod["url"]
            and mod["modname"] in ("resource", "folder")]
    # One page load per file activity; do them side by side.
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=8) as pool:
        for mod, files in zip(todo, pool.map(
                lambda x: _files_on(m, x["modname"], x["url"]), todo)):
            mod["contents"] = files
    return p.sections


# --------------------------------------------------------------------------
# Assignments
# --------------------------------------------------------------------------

def _summary_rows(page: str) -> dict[str, str]:
    rows = {}
    for th, td in re.findall(r"<th[^>]*>(.*?)</th>\s*<td[^>]*>(.*?)</td>", page, re.S):
        rows[_text(th).lower()] = _text(td)
    return rows


def _dates(page: str) -> dict[str, str]:
    """'Opened: …', 'Due: …', 'Cut-off …' lines from the activity header."""
    out = {}
    block = re.search(r'data-region="activity-dates"(.*?)</div>\s*</div>', page, re.S)
    text = _text(block.group(1)) if block else _text(page[:200000])
    for label in ("Opened", "Opens", "Due", "Closed", "Closes", "Cut-off date"):
        mm = re.search(rf"{label}:\s*(\w+day, \d+ \w+ \d{{4}}, \d+:\d+ [AP]M)", text)
        if mm:
            out[label.lower()] = mm.group(1)
    return out


def _site_tz(m: "Moodle"):
    """Pages print times in the user's Moodle timezone, not ours."""
    from zoneinfo import ZoneInfo
    name = os.environ.get("MOODLE_TZ") or (
        "Asia/Karachi" if m.host.endswith("nust.edu.pk") else None)
    return ZoneInfo(name) if name else None


def _parse_date(s: str | None, tz=None) -> int | None:
    import datetime as dt
    if not s:
        return None
    try:
        t = dt.datetime.strptime(s, "%A, %d %B %Y, %I:%M %p")
    except ValueError:
        return None
    return int((t.replace(tzinfo=tz) if tz else t).timestamp())


def assign_page(m: "Moodle", cmid: int) -> dict:
    page = m.web_get(f"/mod/assign/view.php?id={cmid}").decode("utf8", "replace")
    rows = _summary_rows(page)
    d = _dates(page)
    tz = _site_tz(m)
    files = [urllib.parse.unquote(Path(h.split("?")[0]).name) for h in
             re.findall(r'href="([^"]*pluginfile\.php[^"]*/submission_files/[^"]*)"', page)]
    status = rows.get("submission status", "")
    grade = rows.get("grade")
    assignid = re.search(r'name="assignmentid"\s+value="(\d+)"', page) or \
        re.search(r'data-assignmentid="(\d+)"', page) or \
        re.search(r'"assignmentid":(\d+)', page)
    return {
        "cmid": cmid,
        "assignid": int(assignid.group(1)) if assignid else None,
        "name": _text((re.search(r"<h2[^>]*>(.*?)</h2>", page, re.S) or
                       re.search(r"<title>(.*?)</title>", page, re.S)).group(1)),
        "duedate": _parse_date(d.get("due"), tz),
        "allowsubmissionsfromdate": _parse_date(d.get("opened") or d.get("opens"), tz),
        "cutoffdate": _parse_date(d.get("cut-off date"), tz),
        "status": ("submitted" if "submitted for grading" in status.lower()
                   else "draft" if "draft" in status.lower()
                   else "nosubmission" if status else None),
        "status_text": status or None,
        "gradingstatus": rows.get("grading status"),
        "time_remaining": rows.get("time remaining"),
        "last_modified": rows.get("last modified"),
        "files": files,
        "grade": grade,
        "can_submit": "action=editsubmission" in page,
    }


# --------------------------------------------------------------------------
# Grades
# --------------------------------------------------------------------------

def grades(m: "Moodle", courseid: int) -> list[dict]:
    page = m.web_get(f"/grade/report/user/index.php?id={courseid}").decode("utf8", "replace")
    out = []
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", page, re.S):
        name = re.search(r'class="[^"]*column-itemname[^"]*"[^>]*>(.*?)</t[hd]>', row, re.S)
        grade = re.search(r'class="[^"]*column-grade[^"]*"[^>]*>(.*?)</td>', row, re.S)
        if not name or not grade:
            continue
        # Moodle 4 puts an "Actions" menu inside the grade cell; drop it.
        g = _text(re.split(r'<div[^>]*class="[^"]*action-menu', grade.group(1))[0])
        if g in ("-", ""):
            continue
        rng = re.search(r'class="[^"]*column-range[^"]*"[^>]*>(.*?)</td>', row, re.S)
        pct = re.search(r'class="[^"]*column-percentage[^"]*"[^>]*>(.*?)</td>', row, re.S)
        fb = re.search(r'class="[^"]*column-feedback[^"]*"[^>]*>(.*?)</td>', row, re.S)
        out.append({
            "courseid": courseid, "item": _text(name.group(1)), "grade": g,
            "range": _text(rng.group(1)) if rng else None,
            "percentage": _text(pct.group(1)) if pct else None,
            "feedback": (_text(fb.group(1))[:300] or None) if fb else None,
        })
    return out


# --------------------------------------------------------------------------
# Submitting
# --------------------------------------------------------------------------

def _form_fields(form: str) -> dict[str, str]:
    fields = {}
    for tag in re.findall(r"<input\b[^>]*>", form):
        name = _attr(tag, "name")
        typ = (_attr(tag, "type") or "text").lower()
        if not name or typ in ("submit", "button", "file", "image"):
            continue
        if typ == "checkbox" and "checked" not in tag:
            continue
        fields[name] = _attr(tag, "value") or ""
    return fields


def _multipart(fields: dict[str, str], file_field: str, path: Path) -> tuple[bytes, str]:
    boundary = "----moodlemcp" + os.urandom(8).hex()
    parts = [f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode()
             for k, v in fields.items()]
    parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{file_field}\"; "
                 f"filename=\"{path.name}\"\r\nContent-Type: application/octet-stream\r\n\r\n"
                 .encode() + path.read_bytes() + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def submit(m: "Moodle", cmid: int, paths: list[Path]) -> dict:
    """Fill the file manager on the edit page, save, and submit for grading."""
    page = m.web_get(f"/mod/assign/view.php?id={cmid}&action=editsubmission").decode("utf8", "replace")
    form = re.search(r'<form[^>]*class="[^"]*mform[^"]*"[^>]*>(.*?)</form>', page, re.S)
    if not form:
        raise RuntimeError("no submission form on the edit page (closed or not allowed)")
    fields = _form_fields(form.group(1))
    draft = fields.get("files_filemanager")
    if not draft:
        raise RuntimeError("this assignment does not take file submissions")
    # The file picker's settings carry the upload repository id and context.
    repo = re.search(r'"id":"?(\d+)"?,"name":"[^"]*","type":"upload"', page) or \
        re.search(r'"type":"upload"[^}]*"id":"?(\d+)"?', page)
    ctx = re.search(r'"contextid":"?(\d+)"?', page)
    if not repo:
        raise RuntimeError("could not find the upload repository on the page")
    for p in paths:
        body, ctype = _multipart({
            "sesskey": m.sesskey, "repo_id": repo.group(1), "itemid": draft,
            "ctx_id": ctx.group(1) if ctx else "", "savepath": "/", "title": p.name,
            "author": m.fullname or "", "license": "unknown", "overwrite": "1",
        }, "repo_upload_file", p)
        res = json.loads(m.web_post("/repository/repository_ajax.php?action=upload",
                                    body, ctype).decode("utf8", "replace"))
        if isinstance(res, dict) and res.get("error"):
            raise RuntimeError(f"upload of {p.name} failed: {res['error']}")
    if 'name="submissionstatement"' in form.group(1):
        fields["submissionstatement"] = "1"
    fields["submitbutton"] = "Save changes"
    m.web_post("/mod/assign/view.php", urllib.parse.urlencode(fields).encode(),
               "application/x-www-form-urlencoded")
    # If the site asks students to press "Submit assignment", do that too.
    view = m.web_get(f"/mod/assign/view.php?id={cmid}").decode("utf8", "replace")
    if "action=submit" in view or "Submit assignment" in view:
        conf = m.web_get(f"/mod/assign/view.php?id={cmid}&action=submit").decode("utf8", "replace")
        cf = re.search(r'<form[^>]*class="[^"]*mform[^"]*"[^>]*>(.*?)</form>', conf, re.S)
        if cf:
            f2 = _form_fields(cf.group(1))
            if "submissionstatement" in cf.group(1):
                f2["submissionstatement"] = "1"
            f2["submitbutton"] = "Continue"
            m.web_post("/mod/assign/view.php", urllib.parse.urlencode(f2).encode(),
                       "application/x-www-form-urlencoded")
    return assign_page(m, cmid)
