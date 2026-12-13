"""Command-line interface — the same operations without an agent attached."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
from pathlib import Path

from .client import Moodle, MoodleError
from . import lms


def _print(data, as_json: bool) -> None:
    if as_json:
        print(json.dumps(data, indent=2, default=str, ensure_ascii=False))
        return
    if isinstance(data, dict) and "items" in data:
        print(f"as of {data['as_of']}  ·  next {data['window_days']} days  ·  "
              f"{data['documents_scanned']} documents read\n")
        if not data["items"]:
            print("  nothing found")
        for i in data["items"]:
            flag = "  OVERDUE" if i.get("overdue") else ""
            print(f"  {i['date'][:16]:<18}{i['course'][:16]:<18}{i['title'][:40]}{flag}")
            detail = []
            if i.get("status"):
                detail.append(f"{i['status']}/{i.get('grading')}")
            if i["kind"] == "in document":
                detail.append(f"found in {i['source']} ({i['confidence']} confidence)")
            if detail:
                print(f"     {' · '.join(detail)}")
        print(f"\n{data['note']}")
        return
    if isinstance(data, list) and data and isinstance(data[0], dict):
        cols = list(data[0].keys())[:5]
        for row in data:
            print("  " + "  ".join(f"{str(row.get(c, ''))[:34]:<34}" for c in cols))
        return
    print(json.dumps(data, indent=2, default=str, ensure_ascii=False))


from .client import CACHE as _CACHE
_DEAD_FLAG = _CACHE / "session-dead.flag"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="moodle-mcp",
        description="Talk to a Moodle LMS from the terminal, or serve it over MCP.")
    ap.add_argument("--url", help="Moodle base URL (or set MOODLE_URL)")
    ap.add_argument("--json", action="store_true", help="raw JSON output")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("serve", help="run the MCP server on stdio")
    p = sub.add_parser("login", help="authenticate and cache a token")
    p.add_argument("--session", nargs="?", const="", metavar="COOKIE",
                   help="use a signed-in browser's MoodleSession cookie instead "
                        "(for sites that sign in through a portal, like NUST's AMS)")
    p = sub.add_parser("ams-login", help="sign in through NUST AMS: password from "
                       "~/.config/moodle-mcp/ams.env, then you read the check image")
    p.add_argument("--code", help="the text from the check image (second step)")
    p.add_argument("--new", action="store_true",
                   help="ask for a fresh check image (does not attempt a sign-in)")
    p.add_argument("--json", action="store_true", default=argparse.SUPPRESS,
                   help="machine-readable output (image path and state)")
    sub.add_parser("whoami", help="show the logged-in account")
    sub.add_parser("keepalive", help="touch a browser session so it does not time out "
                                     "(run from cron every 20 minutes)")
    sub.add_parser("courses", help="list enrolled courses")

    p = sub.add_parser("agenda", help="everything due, including dates hidden in documents")
    p.add_argument("--days", type=int, default=30)
    p.add_argument("--shallow", action="store_true", help="skip reading documents")

    p = sub.add_parser("contents", help="outline one course")
    p.add_argument("courseid", type=int)

    sub.add_parser("assignments", help="list Moodle assignments")
    sub.add_parser("grades", help="show grades")
    p = sub.add_parser("news", help="what changed recently")
    p.add_argument("--days", type=int, default=7)

    p = sub.add_parser("read", help="read a course document as text")
    p.add_argument("name", help="partial file or activity name")

    p = sub.add_parser("search", help="search course material")
    p.add_argument("query")
    p.add_argument("--deep", action="store_true", help="search inside documents")

    args = ap.parse_args(argv)

    if args.cmd == "serve":
        from .server import main as serve
        serve()
        return 0

    m = Moodle(url=args.url)

    if args.cmd == "ams-login":
        from . import ams
        try:
            if args.code:
                r = ams.finish(m, args.code)
            elif args.new:
                r = ams.refresh(m)
            else:
                r = ams.start(m)
            if not r.get("done"):
                variants = sorted(ams.CACHE.glob("ams-check*"))
                if args.json:
                    r["variants"] = [str(v) for v in variants]
                    print(json.dumps(r, ensure_ascii=False))
                else:
                    if r.get("error"):
                        print(f"Not accepted: {r['error']}", file=sys.stderr)
                    print(f"Check image: {r['image']}")
                    for v in variants:
                        if str(v) != str(r["image"]):
                            print(f"  (also: {v})")
                    print("Read it, then run: moodle-mcp ams-login --code <text>")
                return 2
            print(f"Signed in as {r.get('fullname') or r.get('userid')}. "
                  "LMS session cached.")
            return 0
        except MoodleError as e:
            print(f"error: {e}", file=sys.stderr)
            return 1

    try:
        if args.cmd == "login" and args.session is not None:
            cookie = args.session or os.environ.get("MOODLE_SESSION") or \
                getpass.getpass("MoodleSession cookie: ")
            who = m.login_session(cookie)
            print(f"Using the browser session of {who['fullname'] or 'user ' + str(who['userid'])}. "
                  "Sign in again in the browser when it expires.")
            return 0
        if args.cmd == "login":
            user = os.environ.get("MOODLE_USER") or input("username: ")
            pw = os.environ.get("MOODLE_PASS") or getpass.getpass("password: ")
            m.login(user, pw)
            print(f"Logged in as {m.siteinfo['fullname']}. Token cached.")
            return 0

        m.ensure_auth()
        if args.cmd == "keepalive":
            if not m.session:
                print("Not in session mode; nothing to keep alive.")
                return 0
            m.ajax("core_session_touch")
            left = m.ajax("core_session_time_remaining")["timeremaining"]
            _DEAD_FLAG.unlink(missing_ok=True)
            print(f"Session alive, {left // 60} minutes until it would time out.")
            return 0
        if args.cmd == "whoami":
            _print(lms.whoami(m), args.json)
        elif args.cmd == "courses":
            _print(lms.courses(m), args.json)
        elif args.cmd == "agenda":
            _print(lms.agenda(m, days=args.days, deep=not args.shallow), args.json)
        elif args.cmd == "contents":
            _print(lms.contents(m, args.courseid), args.json)
        elif args.cmd == "assignments":
            _print(lms.assignments(m), args.json)
        elif args.cmd == "grades":
            _print(lms.grades(m), args.json)
        elif args.cmd == "news":
            _print(lms.whats_new(m, days=args.days), args.json)
        elif args.cmd == "search":
            _print(lms.search(m, args.query, deep=args.deep), args.json)
        elif args.cmd == "read":
            hits = lms.find_file(m, name=args.name)
            if not hits:
                print(f"No file matching {args.name!r}")
                return 1
            h = hits[0]
            print(f"--- {h['activity']} :: {h['filename']} ---\n")
            print(lms.read_file(m, h["fileurl"], h["filename"])["text"])
    except MoodleError as e:
        print(f"error: {e}", file=sys.stderr)
        if args.cmd == "keepalive" and "expired" in str(e) and not _DEAD_FLAG.exists():
            from . import ams
            if ams.notify("LMS session died. Tell Claude \"lms login\" to sign in again."):
                _DEAD_FLAG.parent.mkdir(parents=True, exist_ok=True)
                _DEAD_FLAG.touch()
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
