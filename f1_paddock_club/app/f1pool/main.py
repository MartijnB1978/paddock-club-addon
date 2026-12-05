"""Paddock Club Reeuwijk – F1 prediction game."""
import asyncio
import json
import logging
import os
import secrets
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, Response, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markupsafe import Markup
from starlette.middleware.sessions import SessionMiddleware

from . import auth, bump, chat, circle, db, signalmsg, recap, replay, push, dotd, fia, telemetry, track, weather, importer, mailer, reports, scoring, standings
from .engine import Engine
from .livetiming import car_positions as lt_positions, driver_info as lt_drivers
from .schedule import DURATION, SCORED

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("web")

DATA_DIR = Path(os.environ.get("F1POOL_DATA", "/data"))
TZ = ZoneInfo(os.environ.get("TZ_DISPLAY", "Europe/Amsterdam"))
HERE = Path(__file__).parent

db.init()
bump.init()
chat.init()
push.init()
fia.init()
_secret_file = DATA_DIR / "secret.key"
if not _secret_file.exists():
    _secret_file.parent.mkdir(parents=True, exist_ok=True)
    _secret_file.write_text(secrets.token_urlsafe(48))
    os.chmod(_secret_file, 0o600)

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(SessionMiddleware, secret_key=_secret_file.read_text().strip(),
                   session_cookie="pcr_session", max_age=60 * 60 * 24 * 60, same_site="lax",
                   https_only=os.environ.get("COOKIE_SECURE", "1") == "1")
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
templates = Jinja2Templates(directory=HERE / "templates")
engine = Engine(str(DATA_DIR))


@app.middleware("http")
async def security_headers(request: Request, call_next):
    resp = await call_next(request)
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "same-origin"
    return resp


def bootstrap_admin():
    """Make sure the configured admin exists; print a setup link while it has no password."""
    name = (os.environ.get("ADMIN_NAME") or "").strip()
    email = (os.environ.get("ADMIN_EMAIL") or "").strip() or None
    if not name:
        return
    u = db.q1("SELECT * FROM users WHERE lower(name)=lower(?)", name)
    if not u:
        db.ex("INSERT INTO users(name,email,is_admin,created_at) VALUES(?,?,1,?)", name, email, db.iso(db.now_utc()))
        u = db.q1("SELECT * FROM users WHERE name=?", name)
    db.ex("UPDATE users SET is_admin=1, active=1, email=COALESCE(email, ?) WHERE id=?", email, u["id"])
    if not u["pw_hash"]:
        tok = auth.make_token(u["id"], "invite", 24 * 7)
        base = mailer.base_url() or "https://<your-address>"
        log.warning("=" * 70)
        log.warning("ADMIN SETUP: open this link to set the password for %s:", name)
        log.warning("%s/invite/%s", base, tok)
        log.warning("=" * 70)


@app.on_event("startup")
def _startup():
    if os.environ.get("BASE_URL") and not db.setting("base_url"):
        db.set_setting("base_url", os.environ["BASE_URL"].rstrip("/"))
    bootstrap_admin()
    try:
        seed_perm_swaps()
    except Exception:  # noqa: BLE001
        log.exception("could not apply season driver changes")
    if os.environ.get("F1POOL_NO_ENGINE") != "1":
        engine.start()


# ------------------------------------------------------------------ helpers
def localtime(s, fmt="%a %d %b %H:%M"):
    dt = db.parse_iso(s) if isinstance(s, str) else s
    return dt.astimezone(TZ).strftime(fmt) if dt else "–"


templates.env.filters["localtime"] = localtime
SHORT = {"united states": "USA", "mexico city": "MEX", "sao paulo": "BRA", "são paulo": "BRA", "las vegas": "LVG",
         "abu dhabi": "ABU", "emilia romagna": "IMO", "saudi arabian": "SAU", "british": "GBR", "dutch": "NED",
         "austrian": "AUT", "australian": "AUS", "barcelona": "BCN", "spanish": "ESP", "hungarian": "HUN",
         "belgian": "BEL", "italian": "ITA", "japanese": "JPN", "chinese": "CHN", "canadian": "CAN",
         "singapore": "SIN", "azerbaijan": "AZE", "qatar": "QAT", "bahrain": "BHR", "monaco": "MON",
         "miami": "MIA", "madrid": "MAD", "portuguese": "POR", "turkish": "TUR"}


def short(name):
    n = (name or "").lower().replace("grand prix", "").strip()
    return SHORT.get(n, n[:3].upper())


templates.env.filters["short"] = short


def clockleft(ck):
    """Session time left as h:mm:ss / m:ss, same format the browser ticks in."""
    rem = ck.get("remaining") or 0
    end = db.parse_iso(ck["end_utc"]) if ck.get("end_utc") else None
    if end:
        rem = max(0, int(round((end - datetime.now(timezone.utc)).total_seconds())))
    h, m, sec = rem // 3600, rem % 3600 // 60, rem % 60
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}"


templates.env.filters["clockleft"] = clockleft
templates.env.filters["chattext"] = lambda t: Markup(chat.render_text(t))
templates.env.globals["wx_get"] = lambda eid: weather.get(eid)
templates.env.globals["LABELS"] = scoring.LABELS
# cache-busting: changes whenever the static files change, so browsers never use a stale stylesheet
templates.env.globals["ASSET_V"] = int(max((HERE / "static" / f).stat().st_mtime for f in ("style.css", "app.js", "push.js", "laps.js", "recap.js", "nav.js")))


def current_user(request):
    uid = request.session.get("uid")
    if not uid:
        return None
    u = db.q1("SELECT * FROM users WHERE id=? AND active=1", uid)
    return u


def render(request, name, **ctx):
    user = current_user(request)
    ctx.setdefault("chat_unread", chat.unread(user["id"]) if user else 0)
    ctx.update(request=request, user=user, csrf=auth.csrf_token(request.session),
               year=ctx.get("year") or default_year(), flash=request.session.pop("flash", None))
    return templates.TemplateResponse(request, name, ctx)


def flash(request, msg, kind="ok"):
    request.session["flash"] = {"msg": msg, "kind": kind}


def redirect(url):
    return RedirectResponse(url, status_code=303)


def default_year():
    now = db.now_utc()
    r = db.q1("SELECT MAX(year) AS y FROM events WHERE year<=? AND cancelled=0", now.year)
    return r["y"] if r and r["y"] else now.year


def require_user(request):
    u = current_user(request)
    if not u:
        raise LoginRequired()
    return u


def require_admin(request):
    u = require_user(request)
    if not u["is_admin"]:
        raise LoginRequired()
    return u


class LoginRequired(Exception):
    pass


@app.exception_handler(LoginRequired)
async def _login_required(request, exc):
    return redirect(f"/login?next={request.url.path}")


async def form_checked(request):
    form = await request.form()
    if not auth.csrf_ok(request.session, form.get("csrf")):
        raise LoginRequired()
    return form


def sessions_of(event_id):
    return {s["kind"]: s for s in db.q("SELECT * FROM sessions WHERE event_id=?", event_id)}


def lock_utc(event_id, field):
    kind = scoring.FIELDS[field][1]
    s = db.q1("SELECT start_utc FROM sessions WHERE event_id=? AND kind=?", event_id, kind)
    return db.parse_iso(s["start_utc"]) if s and s["start_utc"] else None


def is_locked(event_id, field):
    t = lock_utc(event_id, field)
    return t is None or db.now_utc() >= t


def season_lock(year):
    s = db.q1("SELECT season_lock_utc FROM seasons WHERE year=?", year)
    if s and s["season_lock_utc"]:
        return db.parse_iso(s["season_lock_utc"])
    r = db.q1("SELECT MIN(s.start_utc) AS t FROM sessions s JOIN events e ON e.id=s.event_id "
              "WHERE e.year=? AND e.cancelled=0 AND s.kind='R'", year)
    return db.parse_iso(r["t"]) if r and r["t"] else None


def entrants(event_id, year=None):
    rows = db.q("SELECT * FROM entrants WHERE event_id=? ORDER BY team, name", event_id)
    if not rows and year:
        ev = db.q1("SELECT e.id FROM events e WHERE e.year=? AND EXISTS(SELECT 1 FROM entrants x WHERE "
                   "x.event_id=e.id) ORDER BY e.round DESC LIMIT 1", year)
        if ev:
            rows = db.q("SELECT * FROM entrants WHERE event_id=? ORDER BY team, name", ev["id"])
    return rows


def driver_map(year):
    """tla -> latest entrant info for the season (for display)."""
    out = {}
    for r in db.q("SELECT x.* FROM entrants x JOIN events e ON e.id=x.event_id WHERE e.year=? "
                  "ORDER BY e.round", year):
        out[r["tla"]] = dict(r)
    return out


def replace_driver(ev, out_tla, in_tla, in_name, permanent=False):
    """Put in_tla in place of out_tla for this weekend (or this and every later weekend of the season),
    clear the outgoing driver's picks in parts that are still open, and e-mail those players."""
    out = db.q1("SELECT name FROM entrants WHERE event_id=? AND tla=?", ev["id"], out_tla) \
        or db.q1("SELECT x.name FROM entrants x JOIN events e ON e.id=x.event_id WHERE e.year=? AND x.tla=? "
                 "ORDER BY e.round DESC LIMIT 1", ev["year"], out_tla)
    out_name = out["name"] if out else out_tla
    stamp = db.iso(db.now_utc())
    with db.tx() as c:
        if permanent:
            c.execute("INSERT OR REPLACE INTO perm_swaps VALUES(?,?,?,?,?,?)",
                      (ev["year"], ev["round"], out_tla, in_tla, in_name, stamp))
            evs = c.execute("SELECT * FROM events WHERE year=? AND round>=? AND frozen=0 AND imported=0 "
                            "AND cancelled=0 ORDER BY round", (ev["year"], ev["round"])).fetchall()
        else:
            c.execute("INSERT OR REPLACE INTO driver_swaps VALUES(?,?,?,?,?)",
                      (ev["id"], out_tla, in_tla, in_name, stamp))
            evs = [ev]
        for e in evs:
            if not c.execute("SELECT 1 FROM entrants WHERE event_id=?", (e["id"],)).fetchone():
                db.copy_previous_entrants(c, e)
            db.apply_driver_swaps(c, e["id"])
    hit = defaultdict(list)     # user_id -> [(event, part label)]
    for e in evs:
        open_fields = [f for f in scoring.fields_for_event(e) if f != "fp" and not is_locked(e["id"], f)]
        if not open_fields:
            continue
        ph = ",".join("?" * len(open_fields))
        for r in db.q(f"SELECT DISTINCT user_id, field FROM predictions WHERE event_id=? AND value=? "
                      f"AND field IN ({ph})", e["id"], out_tla, *open_fields):
            hit[r["user_id"]].append((e, scoring.LABELS[r["field"]]))
        db.ex(f"DELETE FROM predictions WHERE event_id=? AND value=? AND field IN ({ph})",
              e["id"], out_tla, *open_fields)
    when = "from now on" if permanent else f"at the {ev['name']}"
    names, mailed = [], 0
    for uid, parts in hit.items():
        usr = db.q1("SELECT * FROM users WHERE id=?", uid)
        if not usr:
            continue
        names.append(usr["name"])
        lines = [f"{e['name']}: {lab}" if permanent else lab for e, lab in parts]
        links = sorted({f"{mailer.base_url()}/predict/{e['id']}" for e, _ in parts})
        if usr["active"] and usr["email"] and mailer.send(
                usr["email"], f"{out_name} is out, please pick again",
                f"Hi {usr['name']},\n\n{in_name} replaces {out_name} {when}. "
                f"You had picked {out_name} for:\n- " + "\n- ".join(lines)
                + "\n\nThat pick has been cleared. Please choose again before the deadline:\n"
                + "\n".join(links) + "\n\nPaddock Club Reeuwijk"):
            mailed += 1
    db.logmsg("info", f"{in_name} ({in_tla}) replaces {out_name} ({out_tla}) {when}"
                      f"{' (from ' + ev['name'] + ')' if permanent else ''}; "
                      f"picks cleared for {', '.join(sorted(names)) or 'nobody'}")
    return out_name, names, mailed


def seed_perm_swaps():
    """One-off season changes pushed with an update (each runs once)."""
    for year, out_tla, in_tla, in_name in [(2026, "OCO", "HIR", "Ryo Hirakawa"),
                                           (2026, "HIR", "CAM", "Rafael Câmara")]:
        key = f"perm_swap_{year}_{out_tla}_{in_tla}"
        if db.setting(key):
            continue
        ev = next_event(year)
        if ev and ev["year"] == year:
            replace_driver(ev, out_tla, in_tla, in_name, permanent=True)
        db.set_setting(key, db.iso(db.now_utc()))


def team_map(year):
    return {t["name"]: dict(t) for t in db.q("SELECT * FROM teams WHERE year=?", year)}


def next_event(year=None):
    now = db.now_utc()
    return db.q1("SELECT e.* FROM events e JOIN sessions s ON s.event_id=e.id AND s.kind='R' "
                 "WHERE e.cancelled=0 AND e.imported=0 AND s.start_utc>=? ORDER BY s.start_utc LIMIT 1",
                 db.iso(now - timedelta(hours=3)))


def upcoming_deadlines(limit=4):
    now = db.now_utc()
    return db.q("SELECT s.*, e.name AS ev_name, e.id AS ev_id FROM sessions s JOIN events e ON e.id=s.event_id "
                "WHERE e.cancelled=0 AND s.kind IN ('SQ','S','Q','R') AND s.start_utc>=? "
                "ORDER BY s.start_utc LIMIT ?", db.iso(now), limit)


def live_panel():
    """The session currently/last shown on the home page."""
    sid = engine.live_session
    s = None
    if sid:
        s = db.q1("SELECT s.*, e.name AS ev_name, e.year FROM sessions s JOIN events e ON e.id=s.event_id "
                  "WHERE s.id=?", sid)
    if not s:
        s = db.q1("SELECT s.*, e.name AS ev_name, e.year FROM sessions s JOIN events e ON e.id=s.event_id "
                  "WHERE s.kind IN ('SQ','S','Q','R') AND s.status!='scheduled' AND e.imported=0 "
                  "ORDER BY s.start_utc DESC LIMIT 1")
    if not s:
        return None
    field = {"R": "race_pos", "S": "sprint_pos", "Q": "pole", "SQ": "sprint_pole"}[s["kind"]]
    rows = db.q("SELECT slot, value FROM results WHERE event_id=? AND field=? ORDER BY slot",
                s["event_id"], field)
    extra = {r["field"]: r["value"] for r in db.q(
        "SELECT field, value FROM results WHERE event_id=? AND field IN ('fl','fp','dotd') AND slot=1",
        s["event_id"])} if s["kind"] == "R" else {}
    votes = db.q("SELECT * FROM dotd_votes WHERE event_id=? AND pct IS NOT NULL ORDER BY rank LIMIT 5",
                 s["event_id"]) if s["kind"] == "R" else []
    return {"session": s, "rows": rows, "extra": extra, "votes": votes,
            "is_live": bool(sid and sid == s["id"]), "status": engine.live_status,
            "clock": engine.live_clock if sid and sid == s["id"] else None,
            "flag": engine.live_flag if sid and sid == s["id"] else None,
            "rc": engine.live_rc if sid and sid == s["id"] else [],
            "stewards": fia.stewards(s["event_id"]), "fiadocs": fia.classification_docs(s["event_id"]),
            "tyres": engine.live_tyres if sid and sid == s["id"] else {},
            "wx": weather.get(s["event_id"], {"WeatherData": engine.live_weather} if sid and sid == s["id"] else None)}


def event_grid(ev, only_locked=False):
    """Rows for the predictions grid of an event, scored against the current results."""
    res = scoring.load_results(ev["id"])
    preds = scoring.load_predictions(ev["id"])
    rules = scoring.rules_for(ev["year"])
    users = db.q("SELECT id, name FROM users WHERE active=1 OR id IN (SELECT user_id FROM predictions WHERE "
                 "event_id=?) ORDER BY name", ev["id"])
    fields = scoring.fields_for_event(ev)
    visible = {f: is_locked(ev["id"], f) or ev["imported"] for f in fields}
    if only_locked:
        fields = [f for f in fields if visible[f]]
    pens = defaultdict(list)
    for p in db.q("SELECT * FROM penalties WHERE event_id=?", ev["id"]):
        pens[p["user_id"]].append(p)
    rows = []
    for usr in users:
        p = preds.get(usr["id"], {})
        tot, per_field, per_slot = scoring.score_event(p, res, rules)
        rows.append({"user": usr, "pred": p, "per_slot": per_slot, "total": tot,
                     "pen": sum(x["points"] for x in pens[usr["id"]]), "pens": pens[usr["id"]]})
    return res, rows, fields, visible


SHORT = {"sprint_pole": "Sprint pole", "sprint_pos": "Sprint", "pole": "Qualifying", "race_pos": "Race",
         "fl": "Fastest lap", "dotd": "DotD", "fp": "Pit stop"}


def entry_status(ev):
    """Per active player and per prediction part of a weekend: entered (all slots filled) or not."""
    if not ev:
        return None
    fields = scoring.fields_for_event(ev)
    have = defaultdict(int)
    for r in db.q("SELECT user_id, field, COUNT(*) AS n FROM predictions WHERE event_id=? "
                  "AND value IS NOT NULL AND value<>'' GROUP BY user_id, field", ev["id"]):
        have[(r["user_id"], r["field"])] = r["n"]
    rows, done = [], {f: 0 for f in fields}
    for u in db.q("SELECT id, name FROM users WHERE active=1 ORDER BY name"):
        cells = []
        for f in fields:
            need, n = scoring.FIELDS[f][0], have[(u["id"], f)]
            ok = n >= need
            done[f] += ok
            cells.append({"field": f, "ok": ok, "n": n, "need": need})
        rows.append({"user": u, "cells": cells, "all": all(c["ok"] for c in cells)})
    cols = [{"field": f, "label": SHORT[f], "title": scoring.LABELS[f], "done": done[f],
             "locked": is_locked(ev["id"], f), "lock": lock_utc(ev["id"], f)} for f in fields]
    return {"ev": ev, "cols": cols, "rows": rows}


LIVEGRID_AFTER = timedelta(hours=2)


def live_grid():
    """Predictions grid for the session that is live, or ended less than 2 hours ago."""
    now = db.now_utc()
    s = db.q1("SELECT s.* FROM sessions s JOIN events e ON e.id=s.event_id WHERE e.cancelled=0 AND e.imported=0 "
              "AND s.kind IN ('SQ','S','Q','R') AND s.start_utc<=? ORDER BY s.start_utc DESC LIMIT 1", db.iso(now))
    if not s:
        return None
    end = db.parse_iso(s["finished_at"]) if s["finished_at"] else \
        db.parse_iso(s["start_utc"]) + timedelta(minutes=DURATION[s["kind"]])
    is_live = engine.live_session == s["id"] and not s["finished_at"]
    if not is_live and now > end + LIVEGRID_AFTER:
        return None
    ev = db.q1("SELECT * FROM events WHERE id=?", s["event_id"])
    _, rows, fields, visible = event_grid(ev, only_locked=True)
    if not fields:
        return None
    rows.sort(key=lambda r: (-(r["total"] - r["pen"]), r["user"]["name"].lower()))
    return {"session": s, "ev": ev, "rows": rows, "fields": fields, "visible": visible, "is_live": is_live}


def published_grid():
    """Picks for this weekend that are already public (deadline passed) while the race is still to come.
    Disappears when the race starts: from then on every pick is open and the live grid takes over."""
    now = db.iso(db.now_utc())
    ev = db.q1("SELECT e.* FROM events e JOIN sessions s ON s.event_id=e.id AND s.kind='R' "
               "WHERE e.cancelled=0 AND e.imported=0 AND s.start_utc>? ORDER BY s.start_utc LIMIT 1", now)
    if not ev:
        return None
    _, rows, fields, visible = event_grid(ev, only_locked=True)
    if not fields:
        return None
    rows.sort(key=lambda r: (-(r["total"] - r["pen"]), r["user"]["name"].lower()))
    hidden = [scoring.LABELS[f] for f in scoring.fields_for_event(ev) if f not in fields]
    return {"ev": ev, "rows": rows, "fields": fields, "visible": visible,
            "parts": [scoring.LABELS[f] for f in fields], "hidden": hidden}


def board_grids(user):
    """(published picks, live grid) for the standings page; no double table for the same session."""
    if not user:
        return None, None
    pg, lg = published_grid(), live_grid()
    if pg and lg and lg["ev"]["id"] == pg["ev"]["id"]:
        lg = None                       # before the race the published table already holds these picks
    return pg, lg


# ------------------------------------------------------------------ public
@app.get("/", response_class=HTMLResponse)
def home(request: Request, year: int | None = None):
    year = year or default_year()
    board, events, live_ev = scoring.leaderboard(year)
    dl = upcoming_deadlines()
    return render(request, "home.html", year=year, board=board, events=events, live_ev=live_ev,
                  bc=bump.chart(year, (current_user(request) or {"id": None})["id"]),
                  bcr=bump.chart(year, (current_user(request) or {"id": None})["id"], mode="race"),
                  panel=live_panel(), **dict(zip(("pg", "lg"), board_grids(current_user(request)))), deadlines=dl, nxt=dl[0] if dl else None, drivers=driver_map(year),
                  teams=team_map(year), years=[r["year"] for r in db.q(
                      "SELECT DISTINCT year FROM events ORDER BY year DESC")])


def _live_ctx(request):
    year = default_year()
    dl = upcoming_deadlines()
    return {"request": request, "user": current_user(request), "panel": live_panel(), "deadlines": dl,
            "nxt": dl[0] if dl else None, "drivers": driver_map(year), "teams": team_map(year),
            "stage_track": stage_track()}


def stage_track():
    """Outline of the circuit raced last (cached, no network), for the Live page between sessions."""
    try:
        last = json.loads(db.setting("track:last") or "null")
        hit = json.loads(db.setting(f"track:{last['key']}:{last['year']}") or "null") if last else None
    except (ValueError, KeyError, TypeError):
        return None
    ev = db.q1("SELECT name FROM events WHERE id=?", last.get("event_id")) if last else None
    name = ev["name"] if ev else ""
    if hit and hit.get("x"):
        f = track.Frame(hit["x"], hit["y"], hit.get("rotation") or 0)
        return {"viewBox": f.viewbox, "path": f.path(), "dots": [],
                "unit": max(60, float(f.viewbox.split()[2]) / 85), "name": name}
    try:      # no outline: the trace the cars drove, saved during the last session
        trace = json.loads(db.setting(f"trace:{last['key']}:{last['year']}") or "null") if last else None
    except ValueError:
        trace = None
    if not trace:
        return None
    f = track.Frame([p[0] for p in trace], [p[1] for p in trace], 0)
    return {"viewBox": f.viewbox, "path": "", "dots": [[round(x), round(y)] for x, y in f.pts],
            "unit": max(60, float(f.viewbox.split()[2]) / 85), "name": name}


@app.get("/live", response_class=HTMLResponse)
def live_page(request: Request):
    ctx = _live_ctx(request)
    ctx.pop("request")
    return render(request, "live.html", **ctx)


@app.get("/fragment/live", response_class=HTMLResponse)
def live_fragment(request: Request):
    return templates.TemplateResponse(request, "_live.html", _live_ctx(request))


@app.get("/fragment/board", response_class=HTMLResponse)
def board_fragment(request: Request, year: int | None = None):
    year = year or default_year()
    board, events, live_ev = scoring.leaderboard(year)
    return templates.TemplateResponse(request, "_board.html", {
        "request": request, "board": board, "live_ev": live_ev, "panel": live_panel(),
        "bc": bump.chart(year, (current_user(request) or {"id": None})["id"]),
        "bcr": bump.chart(year, (current_user(request) or {"id": None})["id"], mode="race"),
        "user": current_user(request), **dict(zip(("pg", "lg"), board_grids(current_user(request)))),
        "nxt": (upcoming_deadlines(1) or [None])[0],
        "drivers": driver_map(year), "teams": team_map(year), "events": events})


_map_frame = {"key": None, "frame": None, "draw": None}


@app.get("/live/map")
def live_map(have: str = ""):
    """Track map data for the browser: the outline (only when it changed) and every car's position now."""
    live = engine.live
    if not live or not engine.live_circuit:
        return JSONResponse({"live": False})
    key, year = engine.live_circuit
    trace = sorted(engine.live_trace)
    want = f"{key}:{year}" if db.setting(f"track:{key}:{year}") and \
        (json.loads(db.setting(f"track:{key}:{year}")) or {}).get("x") else f"trace:{len(trace) // 200}"
    if _map_frame["key"] != want or _map_frame["frame"] is None:
        frame, draw = track.build(key, year, trace)
        _map_frame.update(key=draw["key"], frame=frame, draw=draw)
    frame, draw = _map_frame["frame"], _map_frame["draw"]
    with live.state.lock:
        pos = lt_positions({"Position": live.state.data.get("Position")})
    s = db.q1("SELECT e.year, e.id FROM sessions s JOIN events e ON e.id=s.event_id WHERE s.id=?",
              engine.live_session)
    num2 = {str(e["number"]): e for e in db.q("SELECT * FROM entrants WHERE event_id=?", s["id"])} if s else {}
    order = {r["value"]: r["slot"] for r in db.q(
        "SELECT slot, value FROM results WHERE event_id=? AND field IN ('race_pos','sprint_pos') "
        "AND slot<=22 ORDER BY slot", s["id"])} if s else {}
    cars = []
    for num, (x, y) in pos.items():
        e = num2.get(num)
        if not e:
            continue
        tx, ty = frame.tf(x, y)
        cars.append({"tla": e["tla"], "c": "#" + (e["colour"] or "8d97aa"), "x": round(tx), "y": round(ty),
                     "p": order.get(e["tla"], 99)})
    cars.sort(key=lambda c: -c["p"])          # leader drawn last, on top
    out = {"live": True, "key": draw["key"], "cars": cars}
    if have != draw["key"]:
        out["track"] = {"viewBox": draw["viewBox"], "path": draw["path"], "dots": draw["dots"]}
    return JSONResponse(out)


@app.get("/doom", response_class=HTMLResponse)
def doom_page(request: Request):
    """Circle of Doom tab (members only); the browser fetches the live data from /live/circle."""
    require_user(request)
    sid = engine.live_session
    race = db.q1("SELECT s.*, e.name AS ev_name FROM sessions s JOIN events e ON e.id=s.event_id "
                 "WHERE s.id=? AND s.kind IN ('R','S')", sid) if sid else None
    race = race or db.q1("SELECT s.*, e.name AS ev_name FROM sessions s JOIN events e ON e.id=s.event_id "
                         "WHERE e.cancelled=0 AND s.kind IN ('R','S') AND s.start_utc>=? "
                         "ORDER BY s.start_utc LIMIT 1", db.iso(db.now_utc() - timedelta(hours=3)))
    return render(request, "doom.html", race=race, deadlines=upcoming_deadlines(),
                  replays=replay.sessions(default_year()))


@app.get("/replay/{sid}")
def replay_data(request: Request, sid: int):
    """Circle of Doom replay of an earlier race or sprint (members only), built on first request."""
    if not current_user(request):
        return JSONResponse({"status": "login"}, status_code=401)
    if not any(r["id"] == sid for r in replay.sessions(default_year())):
        return JSONResponse({"status": "error", "msg": "Not a race or sprint of this season with timing data."})
    state, body = replay.get(engine.http, DATA_DIR, sid)
    if state == "ready":
        return Response(body, media_type="application/json",
                        headers={"Content-Encoding": "gzip", "Cache-Control": "private, max-age=86400"})
    return JSONResponse({"status": state, "msg": body or ""})


_circle_cache = {"at": 0.0, "sid": None, "out": None}


@app.get("/live/circle")
def live_circle(request: Request):
    """Circle of Doom data (members only): every car by its gap to the leader, with pit loss figures."""
    if not current_user(request):
        return JSONResponse({"live": False, "login": True}, status_code=401)
    live, sid = engine.live, engine.live_session
    s = db.q1("SELECT kind, event_id FROM sessions WHERE id=?", sid) if sid else None
    if not live or not s or s["kind"] not in ("R", "S"):
        return JSONResponse({"live": False})
    now = time.time()
    if _circle_cache["sid"] == sid and now - _circle_cache["at"] < 1.5:
        return JSONResponse(_circle_cache["out"])
    with live.state.lock:
        data = json.loads(json.dumps({k: live.state.data.get(k) for k in
                                      ("TimingData", "TimingAppData", "DriverList", "SessionInfo")}))
    info = {str(e["number"]): {"tla": e["tla"], "colour": e["colour"]}
            for e in db.q("SELECT number, tla, colour FROM entrants WHERE event_id=?", s["event_id"])}
    for num, d in lt_drivers(data).items():
        info[num] = {"tla": d["tla"], "colour": d["colour"] or (info.get(num) or {}).get("colour")}
    out = circle.build(data, info, (engine.live_flag or {}).get("kind"))
    out["live"] = True
    _circle_cache.update(at=now, sid=sid, out=out)
    return JSONResponse(out)


@app.get("/stream")
async def stream(request: Request):
    async def gen():
        last = -1
        while True:
            if await request.is_disconnected():
                break
            if engine.version != last:
                last = engine.version
                yield f"data: {last}\n\n"
            else:
                yield ": ping\n\n"
            await asyncio.sleep(2 if engine.live else 10)
    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# ------------------------------------------------------------------ chat
_chat_msg = templates.env.get_template("_chatmsg.html")


def _chat_json(rows, user):
    now = db.iso(db.now_utc())
    return [{"id": m["id"], "deleted": bool(m["deleted"]),
             "html": "" if m["deleted"] else _chat_msg.render(m=m, user=user, now=now, edit_until=chat.edit_until(m))}
            for m in rows]


@app.get("/chat", response_class=HTMLResponse)
def chat_page(request: Request):
    user = require_user(request)
    rows = chat.messages()
    if rows:
        chat.mark_seen(user["id"], rows[-1]["id"])
    push.mark_active(user["id"])
    resp = render(request, "chat.html", rows=rows, chat_unread=0, now=db.iso(db.now_utc()),
                  edit_until=chat.edit_until)
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.get("/chat/messages")
def chat_messages(request: Request, after: int = 0, before: int = 0, since: str = ""):
    user = require_user(request)
    now = db.iso(db.now_utc())
    rows = chat.messages(before=before, limit=40) if before else chat.messages(after=after)
    if rows and not before:
        chat.mark_seen(user["id"], rows[-1]["id"])
    if not before:
        push.mark_active(user["id"])          # the page only polls while it is on screen
    out = {"messages": _chat_json(rows, user), "more": bool(before) and len(rows) == 40, "now": now,
           "visible": db.q1("SELECT COUNT(*) n FROM chat_messages WHERE deleted=0")["n"]}
    if since and not before:
        out["changed"] = _chat_json(chat.changed(since, after), user)
    return JSONResponse(out)


@app.post("/chat/edit/{msg_id}")
async def chat_edit(request: Request, msg_id: int):
    user = require_user(request)
    form = await request.form()
    if not auth.csrf_ok(request.session, form.get("csrf")):
        return JSONResponse({"ok": False, "msg": "Session expired, reload the page."}, status_code=403)
    try:
        chat.edit(msg_id, user, form.get("text") or "")
    except chat.ChatError as exc:
        return JSONResponse({"ok": False, "msg": str(exc)}, status_code=400)
    m = db.q1("SELECT m.*, u.name, x.kind, x.width, x.height FROM chat_messages m JOIN users u ON u.id=m.user_id "
              "LEFT JOIN chat_media x ON x.id=m.media_id WHERE m.id=?", msg_id)
    return JSONResponse({"ok": True, "message": _chat_json([m], user)[0]})


@app.post("/chat/send")
async def chat_send(request: Request):
    user = require_user(request)
    form = await request.form(max_files=1)
    if not auth.csrf_ok(request.session, form.get("csrf")):
        return JSONResponse({"ok": False, "msg": "Session expired, reload the page."}, status_code=403)
    try:
        media_id = None
        up = form.get("file")
        if up is not None and getattr(up, "filename", ""):
            media_id = await asyncio.to_thread(chat.save_upload, up.file, up.filename)
        msg_id = chat.post(user["id"], form.get("text") or "", media_id)
    except chat.ChatError as exc:
        return JSONResponse({"ok": False, "msg": str(exc)}, status_code=400)
    push.notify_chat(msg_id)
    return JSONResponse({"ok": True})


@app.post("/chat/delete/{msg_id}")
async def chat_delete(request: Request, msg_id: int):
    user = require_user(request)
    form = await request.form()
    if not auth.csrf_ok(request.session, form.get("csrf")):
        return JSONResponse({"ok": False}, status_code=403)
    return JSONResponse({"ok": chat.delete(msg_id, user)})


@app.get("/chat/media/{media_id}")
def chat_media(request: Request, media_id: int):
    require_user(request)
    m = chat.media(media_id)
    if not m:
        return HTMLResponse("Not found", status_code=404)
    return FileResponse(m["path"], media_type=m["mime"], headers={"Cache-Control": "private, max-age=604800"})


# ------------------------------------------------------------------ notifications (web push)
@app.get("/sw.js")
def service_worker():
    # served from the root so it may handle the whole site (needed for notification clicks)
    return FileResponse(HERE / "static" / "sw.js", media_type="text/javascript",
                        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"})


@app.get("/manifest.webmanifest")
def manifest():
    return JSONResponse({
        "name": "Paddock Club Reeuwijk", "short_name": "Paddock Club", "start_url": "/chat", "scope": "/",
        "display": "standalone", "background_color": "#0b0d12", "theme_color": "#0b0d12",
        "icons": [{"src": "/static/icon-192.png", "sizes": "192x192", "type": "image/png"},
                  {"src": "/static/icon-512.png", "sizes": "512x512", "type": "image/png"},
                  {"src": "/static/icon-maskable-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"}]},
        media_type="application/manifest+json")


@app.get("/push/key")
def push_key(request: Request):
    user = require_user(request)
    return JSONResponse({"key": push.public_key(), "devices": push.devices(user["id"])})


async def _push_form(request):
    user = require_user(request)
    form = await request.form()
    if not auth.csrf_ok(request.session, form.get("csrf")):
        return user, None
    return user, form


@app.post("/push/subscribe")
async def push_subscribe(request: Request):
    user, form = await _push_form(request)
    if form is None:
        return JSONResponse({"ok": False, "msg": "Session expired, reload the page."}, status_code=403)
    try:
        push.subscribe(user["id"], json.loads(form.get("sub") or "{}"), request.headers.get("user-agent", ""))
    except (ValueError, TypeError):
        return JSONResponse({"ok": False, "msg": "This browser sent an invalid subscription."}, status_code=400)
    return JSONResponse({"ok": True})


@app.post("/push/unsubscribe")
async def push_unsubscribe(request: Request):
    user, form = await _push_form(request)
    if form is None:
        return JSONResponse({"ok": False}, status_code=403)
    push.unsubscribe(user["id"], form.get("endpoint"))
    return JSONResponse({"ok": True})


@app.post("/push/test")
async def push_test(request: Request):
    user, form = await _push_form(request)
    if form is None:
        return JSONResponse({"ok": False, "msg": "Session expired, reload the page."}, status_code=403)
    ok, total = await asyncio.to_thread(push.test, user["id"])
    return JSONResponse({"ok": ok > 0, "msg": f"Test sent to {ok} of {total} device(s)." if total
                         else "No devices with notifications on yet."})


@app.get("/more", response_class=HTMLResponse)
def more(request: Request):
    return render(request, "more.html")


@app.get("/rules", response_class=HTMLResponse)
def rules(request: Request):
    return render(request, "rules.html", r=scoring.RULES["v2"])


# ------------------------------------------------------------------ auth
@app.get("/login", response_class=HTMLResponse)
def login_form(request: Request, next: str = "/"):
    return render(request, "login.html", next=next)


@app.post("/login")
async def login(request: Request):
    form = await form_checked(request)
    ip = request.headers.get("x-forwarded-for", request.client.host if request.client else "?").split(",")[0]
    name = (form.get("name") or "").strip()
    if auth.throttled(ip) or auth.throttled(name.lower()):
        flash(request, "Too many attempts. Wait 15 minutes and try again.", "err")
        return redirect("/login")
    u = db.q1("SELECT * FROM users WHERE (lower(name)=lower(?) OR lower(email)=lower(?)) AND active=1",
              name, name)
    if not u or not u["pw_hash"] or not auth.check_pw(form.get("password") or "", u["pw_hash"]):
        auth.record_fail(ip)
        auth.record_fail(name.lower())
        flash(request, "Name or password is incorrect.", "err")
        return redirect("/login")
    request.session.clear()
    request.session["uid"] = u["id"]
    nxt = form.get("next") or "/"
    return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else "/")


@app.post("/logout")
async def logout(request: Request):
    await form_checked(request)
    request.session.clear()
    return redirect("/")


@app.get("/invite/{token}", response_class=HTMLResponse)
@app.get("/reset/{token}", response_class=HTMLResponse)
def set_pw_form(request: Request, token: str):
    kind = "invite" if request.url.path.startswith("/invite") else "reset"
    uid = auth.use_token(token, kind)
    if not uid:
        return render(request, "message.html", title="Link expired",
                      text="This link is no longer valid. Ask the admin for a new one, or use 'Forgot password'.")
    u = db.q1("SELECT * FROM users WHERE id=?", uid)
    return render(request, "setpw.html", token=token, kind=kind, target=u)


@app.post("/setpw")
async def set_pw(request: Request):
    form = await form_checked(request)
    kind = form.get("kind")
    uid = auth.use_token(form.get("token") or "", kind)
    if not uid:
        flash(request, "This link is no longer valid.", "err")
        return redirect("/login")
    pw = form.get("password") or ""
    if len(pw) < 8 or pw != form.get("password2"):
        flash(request, "Use at least 8 characters and type the same password twice.", "err")
        return redirect(f"/{kind}/{form.get('token')}")
    auth.use_token(form.get("token"), kind, consume=True)
    db.ex("UPDATE users SET pw_hash=? WHERE id=?", auth.hash_pw(pw), uid)
    request.session.clear()
    request.session["uid"] = uid
    flash(request, "Password saved. You're signed in.")
    return redirect("/predict")


@app.get("/forgot", response_class=HTMLResponse)
def forgot_form(request: Request):
    return render(request, "forgot.html")


@app.post("/forgot")
async def forgot(request: Request):
    form = await form_checked(request)
    email = (form.get("email") or "").strip()
    ip = request.client.host if request.client else "?"
    if not auth.throttled("forgot" + ip, limit=5):
        auth.record_fail("forgot" + ip)
        u = db.q1("SELECT * FROM users WHERE (lower(email)=lower(?) OR lower(name)=lower(?)) AND active=1",
                  email, email)
        if u and u["email"]:
            tok = auth.make_token(u["id"], "reset", 2)
            mailer.send(u["email"], "Reset your Paddock Club password",
                        f"Hi {u['name']},\n\nSet a new password here (valid for 2 hours):\n"
                        f"{mailer.base_url()}/reset/{tok}\n\nIf you didn't ask for this, ignore this mail.")
    flash(request, "If that name or address belongs to a player with an e-mail address, a reset link is on its way.")
    return redirect("/login")


@app.get("/account", response_class=HTMLResponse)
def account(request: Request):
    require_user(request)
    return render(request, "account.html")


@app.post("/account")
async def account_save(request: Request):
    u = require_user(request)
    form = await form_checked(request)
    if not auth.check_pw(form.get("current") or "", u["pw_hash"] or ""):
        flash(request, "Current password is incorrect.", "err")
        return redirect("/account")
    pw = form.get("password") or ""
    if len(pw) < 8 or pw != form.get("password2"):
        flash(request, "Use at least 8 characters and type the same password twice.", "err")
        return redirect("/account")
    db.ex("UPDATE users SET pw_hash=? WHERE id=?", auth.hash_pw(pw), u["id"])
    flash(request, "Password changed.")
    return redirect("/account")


# ------------------------------------------------------------------ predictions
@app.get("/predict", response_class=HTMLResponse)
@app.get("/predict/{event_id}", response_class=HTMLResponse)
def predict(request: Request, event_id: int | None = None):
    u = require_user(request)
    ev = db.q1("SELECT * FROM events WHERE id=?", event_id) if event_id else next_event()
    if not ev:
        return render(request, "message.html", title="No race coming up",
                      text="The next race weekend appears here as soon as F1 publishes the calendar.")
    year = ev["year"]
    mine = scoring.load_predictions(ev["id"]).get(u["id"], {})
    fields = scoring.fields_for_event(ev)
    locks = {f: lock_utc(ev["id"], f) for f in fields}
    drivers = entrants(ev["id"], year)
    teams = sorted({d["team"] for d in drivers if d["team"]})
    upcoming = db.q("SELECT e.* FROM events e JOIN sessions s ON s.event_id=e.id AND s.kind='R' "
                    "WHERE e.year=? AND e.cancelled=0 AND e.imported=0 AND s.start_utc>=? ORDER BY e.round",
                    year, db.iso(db.now_utc() - timedelta(hours=3)))
    sl = season_lock(year)
    return render(request, "predict.html", ev=ev, mine=mine, fields=fields, locks=locks,
                  now=db.now_utc(), drivers=drivers, teams=teams, team_info=team_map(year),
                  sessions=sessions_of(ev["id"]), upcoming=upcoming, season_lock=sl, year=year,
                  season_open=bool(sl and db.now_utc() < sl),
                  season_pick=dict(scoring.load_predictions(0, year).get(u["id"], {}).get("season_pos", {})))


@app.post("/predict/{event_id}")
async def predict_save(request: Request, event_id: int):
    u = require_user(request)
    form = await form_checked(request)
    ev = db.q1("SELECT * FROM events WHERE id=? AND imported=0", event_id)
    if not ev:
        return redirect("/predict")
    valid_drivers = {d["tla"] for d in entrants(ev["id"], ev["year"])}
    valid_teams = {d["team"] for d in entrants(ev["id"], ev["year"])}
    saved, skipped, errors = [], [], []
    ts = db.iso(db.now_utc())
    for f in scoring.fields_for_event(ev):
        n = scoring.FIELDS[f][0]
        keys = [f"{f}_{i}" for i in range(1, n + 1)]
        if not any(k in form for k in keys):
            continue    # field not sent (locked select, or auto-save of another field)
        vals = {i: (form.get(f"{f}_{i}") or "").strip() for i in range(1, n + 1)}
        if is_locked(ev["id"], f):
            skipped.append(scoring.LABELS[f])
            continue
        allowed = valid_teams if f == "fp" else valid_drivers
        picked = [v for v in vals.values() if v]
        if any(v not in allowed for v in picked):
            errors.append(f"{scoring.LABELS[f]}: unknown choice")
            continue
        if n > 1 and len(set(picked)) != len(picked):
            errors.append(f"{scoring.LABELS[f]}: each driver can only be picked once")
            continue
        with db.tx() as c:
            c.execute("DELETE FROM predictions WHERE user_id=? AND event_id=? AND field=?", (u["id"], ev["id"], f))
            for i, v in vals.items():
                if v:
                    c.execute("INSERT INTO predictions VALUES(?,?,?,?,?,?,?)",
                              (u["id"], ev["year"], ev["id"], f, i, v, ts))
        saved.append(scoring.LABELS[f])
    msg = []
    if saved:
        msg.append("Saved: " + ", ".join(saved) + ".")
    if skipped:
        msg.append("Not saved, deadline passed: " + ", ".join(skipped) + ".")
    if errors:
        msg.append(" ".join(errors))
    engine.bump()
    if request.headers.get("x-autosave") == "1":
        return JSONResponse({"ok": not (errors or skipped), "msg": " ".join(msg) or "Saved."})
    flash(request, " ".join(msg) or "Nothing to save.", "err" if (errors or skipped) else "ok")
    return redirect(f"/predict/{ev['id']}")


@app.post("/season/{year}")
async def season_save(request: Request, year: int):
    u = require_user(request)
    form = await form_checked(request)
    sl = season_lock(year)
    nxt = form.get("back") or "/predict"
    auto = request.headers.get("x-autosave") == "1"

    def done(msg, kind="ok"):
        if auto:
            return JSONResponse({"ok": kind == "ok", "msg": msg})
        flash(request, msg, kind)
        return redirect(nxt)
    if not sl or db.now_utc() >= sl:
        return done("The championship prediction is closed.", "err")
    ev = next_event()
    valid = {d["tla"] for d in entrants(ev["id"], year)} if ev else set()
    vals = {i: (form.get(f"season_{i}") or "").strip() for i in range(1, 11)}
    picked = [v for v in vals.values() if v]
    if any(v not in valid for v in picked) or len(set(picked)) != len(picked):
        return done("Pick each driver only once.", "err")
    with db.tx() as c:
        c.execute("DELETE FROM predictions WHERE user_id=? AND year=? AND event_id=0", (u["id"], year))
        for i, v in vals.items():
            if v:
                c.execute("INSERT INTO predictions VALUES(?,?,?,?,?,?,?)",
                          (u["id"], year, 0, "season_pos", i, v, db.iso(db.now_utc())))
    return done("Championship prediction saved.")


# ------------------------------------------------------------------ results
@app.get("/races", response_class=HTMLResponse)
def races(request: Request, year: int | None = None):
    require_user(request)
    year = year or default_year()
    board, events, live_ev = scoring.leaderboard(year)
    sess = defaultdict(dict)
    for s in db.q("SELECT s.* FROM sessions s JOIN events e ON e.id=s.event_id WHERE e.year=?", year):
        sess[s["event_id"]][s["kind"]] = s
    best = {e["id"]: max((r["events"][e["id"]] for r in board if e["id"] in r["events"]), default=None)
            for e in events}
    return render(request, "races.html", year=year, board=board, events=events, sess=sess, best=best,
                  live_ev=live_ev, years=[r["year"] for r in db.q("SELECT DISTINCT year FROM events ORDER BY year DESC")])


@app.get("/race/{event_id}", response_class=HTMLResponse)
def race(request: Request, event_id: int):
    u = require_user(request)
    ev = db.q1("SELECT * FROM events WHERE id=?", event_id)
    if not ev:
        return redirect("/races")
    res, rows, fields, visible = event_grid(ev)
    stored = scoring.event_scores(ev)
    for r in rows:
        if r["user"]["id"] in stored:
            r["total"] = stored[r["user"]["id"]][0]
    rows.sort(key=lambda r: -(r["total"] - r["pen"]))
    votes = db.q("SELECT * FROM dotd_votes WHERE event_id=? ORDER BY rank", ev["id"])
    return render(request, "race.html", ev=ev, res=res, rows=rows, fields=fields, visible=visible, votes=votes,
                  me=u, drivers=driver_map(ev["year"]), teams=team_map(ev["year"]),
                  sessions=sessions_of(ev["id"]), year=ev["year"],
                  season_preds=None, laps=telemetry.sessions(ev["id"]), lap_kinds=telemetry.KINDS,
                  recaps=recap.sessions(ev["id"]), recap_kinds=recap.KINDS)


@app.get("/recap/{sid}")
def race_recap(request: Request, sid: int):
    """Tyre strategy and lap times of a race or sprint (members only), built from F1's archive on first request."""
    if not current_user(request):
        return JSONResponse({"status": "login"}, status_code=401)
    s = db.q1("SELECT event_id FROM sessions WHERE id=?", sid)
    if not s or not any(r["id"] == sid for r in recap.sessions(s["event_id"])):
        return JSONResponse({"status": "error", "msg": "No race recap for this session."})
    state, body = recap.get(engine.http, DATA_DIR, sid)
    if state == "ready":
        return Response(body, media_type="application/json",
                        headers={"Content-Encoding": "gzip", "Cache-Control": "private, max-age=86400"})
    return JSONResponse({"status": state, "msg": body or ""})


@app.get("/laps/{sid}")
def lap_compare(request: Request, sid: int):
    """Pole / fastest lap comparison of a session (members only), built from F1 telemetry on first request."""
    if not current_user(request):
        return JSONResponse({"status": "login"}, status_code=401)
    s = db.q1("SELECT event_id FROM sessions WHERE id=?", sid)
    if not s or not any(r["id"] == sid for r in telemetry.sessions(s["event_id"])):
        return JSONResponse({"status": "error", "msg": "No lap comparison for this session."})
    state, body = telemetry.get(engine.http, DATA_DIR, sid)
    if state == "ready":
        return Response(body, media_type="application/json",
                        headers={"Content-Encoding": "gzip", "Cache-Control": "private, max-age=86400"})
    return JSONResponse({"status": state, "msg": body or ""})


def _f1_context(year):
    tables = standings.season_tables(year)
    live_ev = None
    if engine.live_session:
        r = db.q1("SELECT event_id FROM sessions WHERE id=?", engine.live_session)
        live_ev = r["event_id"] if r else None
    return {"tables": tables, "live_ev": live_ev, "drivers": driver_map(year), "teams": team_map(year)}


def _season_prediction_rows(year):
    sl = season_lock(year)
    open_ = bool(sl and db.now_utc() < sl)
    stand = scoring.current_standings(year)
    preds = scoring.load_predictions(0, year)
    rules = scoring.rules_for(year)
    stored = scoring.season_prediction_scores(year)
    rows = []
    for usr in db.q("SELECT id, name FROM users ORDER BY name"):
        p = preds.get(usr["id"], {})
        if not p and usr["id"] not in stored:
            continue
        tot, per_slot = scoring.score_season(p, stand, rules)
        rows.append({"user": usr, "pred": p.get("season_pos", {}), "per_slot": per_slot,
                     "total": stored.get(usr["id"], tot)})
    rows.sort(key=lambda r: -r["total"])
    return rows, open_, sl


@app.get("/f1", response_class=HTMLResponse)
def f1_standings(request: Request, year: int | None = None):
    year = year or default_year()
    rows, open_, sl = _season_prediction_rows(year)
    return render(request, "f1.html", year=year, rows=rows, open_=open_, season_lock=sl,
                  years=[r["year"] for r in db.q("SELECT DISTINCT year FROM events ORDER BY year DESC")],
                  **_f1_context(year))


@app.get("/fragment/f1", response_class=HTMLResponse)
def f1_fragment(request: Request, year: int | None = None):
    year = year or default_year()
    return templates.TemplateResponse(request, "_f1tables.html", {"request": request, "year": year,
                                                                   **_f1_context(year)})


@app.get("/championship/{year}")
def championship(year: int):
    return redirect(f"/f1?year={year}")


# ------------------------------------------------------------------ admin
@app.get("/admin", response_class=HTMLResponse)
def admin(request: Request):
    require_admin(request)
    users = db.q("SELECT * FROM users ORDER BY active DESC, name")
    ev = next_event()
    return render(request, "admin.html", users=users, status=engine.status(), ev=ev, entries=entry_status(ev),
                  logs=db.q("SELECT * FROM log ORDER BY id DESC LIMIT 40"),
                  base_url=mailer.base_url(), smtp=mailer.configured(),
                  sync=json.loads(db.setting(f"schedule_sync_{db.now_utc().year}", "{}")),
                  events=db.q("SELECT * FROM events WHERE year=? ORDER BY round", default_year()),
                  invite_links=request.session.pop("invite_link", None), sig=signalmsg.status())


@app.post("/admin/signal")
async def admin_signal(request: Request):
    require_admin(request)
    form = await form_checked(request)
    for k in ("signal_url", "signal_number", "signal_group"):
        if form.get(k) is not None:
            db.set_setting(k, form.get(k).strip())
    if form.get("action") == "test":
        ok = signalmsg.send_group("Test from the Paddock Club app: deadline reminders will appear in this group.",
                                  background=False)
        last = db.q1("SELECT msg, level FROM log ORDER BY id DESC LIMIT 1")
        flash(request, (last["msg"] if last else "Sent.") if ok else "Signal isn't fully set up yet.",
              "ok" if ok and last and last["level"] != "error" else "err")
    else:
        flash(request, "Signal settings saved.")
    return redirect("/admin#signal")


@app.post("/admin/user")
async def admin_user(request: Request):
    require_admin(request)
    form = await form_checked(request)
    action = form.get("action")
    uid = form.get("user_id")
    if action == "create":
        name = (form.get("name") or "").strip()
        email = (form.get("email") or "").strip() or None
        if not name:
            flash(request, "Enter a name.", "err")
            return redirect("/admin")
        existing = db.q1("SELECT * FROM users WHERE lower(name)=lower(?)", name)
        if existing:
            db.ex("UPDATE users SET email=COALESCE(?, email), active=1 WHERE id=?", email, existing["id"])
            uid = existing["id"]
        else:
            db.ex("INSERT INTO users(name,email,created_at) VALUES(?,?,?)", name, email, db.iso(db.now_utc()))
            uid = db.q1("SELECT id FROM users WHERE name=?", name)["id"]
        action = "invite"
    u = db.q1("SELECT * FROM users WHERE id=?", uid)
    if not u:
        return redirect("/admin")
    if action == "invite":
        tok = auth.make_token(u["id"], "invite", 24 * 14)
        link = f"{mailer.base_url()}/invite/{tok}"
        sent = mailer.send(u["email"], "You're invited to Paddock Club Reeuwijk",
                           f"Hi {u['name']},\n\nYou're in the F1 prediction game. Choose your password here "
                           f"(link valid for 14 days):\n{link}\n\nAfter that, sign in with your name "
                           f"or this e-mail address.") if u["email"] else False
        request.session["invite_link"] = {"name": u["name"], "link": link, "sent": sent}
        flash(request, f"Invite for {u['name']} created" + (" and e-mailed." if sent else ". Copy the link below."))
    elif action == "toggle_admin":
        db.ex("UPDATE users SET is_admin=1-is_admin WHERE id=?", u["id"])
    elif action == "deactivate":
        db.ex("UPDATE users SET active=0 WHERE id=?", u["id"])
    elif action == "activate":
        db.ex("UPDATE users SET active=1 WHERE id=?", u["id"])
    elif action == "purge":
        me = current_user(request)
        if me and me["id"] == u["id"]:
            flash(request, "You can't delete your own account.", "err")
            return redirect("/admin")
        if (form.get("confirm_name") or "").strip().lower() != u["name"].lower():
            flash(request, f"Type the name exactly to delete {u['name']}.", "err")
            return redirect("/admin")
        name = u["name"]
        with db.tx() as c:
            for t in ("tokens", "predictions", "penalties", "scores", "season_scores"):
                c.execute(f"DELETE FROM {t} WHERE user_id=?", (u["id"],))
            c.execute("DELETE FROM log WHERE msg LIKE ?", (f"%{name}%",))
            c.execute("DELETE FROM users WHERE id=?", (u["id"],))
        flash(request, f"{name} and all their data are permanently deleted.")
    elif action == "email":
        db.ex("UPDATE users SET email=? WHERE id=?", (form.get("email") or "").strip() or None, u["id"])
    engine.bump()
    return redirect("/admin")


@app.post("/admin/settings")
async def admin_settings(request: Request):
    require_admin(request)
    form = await form_checked(request)
    if form.get("base_url") is not None:
        db.set_setting("base_url", form.get("base_url").strip().rstrip("/"))
    if form.get("action") == "sync":
        engine.force("schedule")
        engine.force("entrants")
        engine.force("finalise")
        flash(request, "Sync started. Refresh in a minute.")
    elif form.get("action") == "relogin":
        engine.tokens.clear()
        tok = engine.tokens.get(force=True)
        flash(request, "Signed in to F1." if tok else f"F1 sign-in failed: {engine.tokens.last_error}",
              "ok" if tok else "err")
    else:
        flash(request, "Settings saved.")
    return redirect("/admin")


@app.get("/admin/event/{event_id}", response_class=HTMLResponse)
def admin_event(request: Request, event_id: int):
    require_admin(request)
    ev = db.q1("SELECT * FROM events WHERE id=?", event_id)
    if not ev:
        return redirect("/admin")
    res = defaultdict(dict)
    src = {}
    for r in db.q("SELECT * FROM results WHERE event_id=?", event_id):
        res[r["field"]][r["slot"]] = r["value"]
        src[(r["field"], r["slot"])] = r["source"]
    drivers = entrants(ev["id"], ev["year"])
    return render(request, "admin_event.html", ev=ev, res=res, src=src, drivers=drivers,
                  teams=sorted({d["team"] for d in drivers if d["team"]}), sessions=sessions_of(ev["id"]),
                  users=db.q("SELECT * FROM users WHERE active=1 ORDER BY name"),
                  pens=db.q("SELECT p.*, u.name FROM penalties p JOIN users u ON u.id=p.user_id "
                            "WHERE event_id=?", event_id), fields=scoring.fields_for_event(ev),
                  votes=db.q("SELECT * FROM dotd_votes WHERE event_id=? ORDER BY rank", event_id),
                  entries=None if ev["imported"] else entry_status(ev), year=ev["year"],
                  swaps=db.q("SELECT * FROM driver_swaps WHERE event_id=?", event_id),
                  perm_swaps=db.q("SELECT * FROM perm_swaps WHERE year=? AND from_round<=?", ev["year"], ev["round"]),
                  season_drivers=sorted(driver_map(ev["year"]).values(), key=lambda d: d["name"]))


@app.post("/admin/event/{event_id}")
async def admin_event_save(request: Request, event_id: int):
    require_admin(request)
    form = await form_checked(request)
    ev = db.q1("SELECT * FROM events WHERE id=?", event_id)
    action = form.get("action")
    if action == "results":
        if ev["frozen"] or ev["imported"]:
            flash(request, "This weekend is frozen; results can no longer change.", "err")
            return redirect(f"/admin/event/{event_id}")
        ts = db.iso(db.now_utc())
        with db.tx() as c:
            for f in ("dotd", "fp", "pole", "fl", "sprint_pole"):
                v = form.get(f"res_{f}")
                if v is None:
                    continue
                if v == "__auto__":
                    c.execute("DELETE FROM results WHERE event_id=? AND field=? AND source='admin'", (event_id, f))
                elif v:
                    c.execute("INSERT OR REPLACE INTO results VALUES(?,?,?,?,?,?)", (event_id, f, 1, v, "admin", ts))
        flash(request, "Results saved.")
    elif action == "penalty":
        try:
            pts = int(form.get("points") or 5)
        except ValueError:
            pts = 5
        db.ex("INSERT INTO penalties(user_id,event_id,points,reason,created_at) VALUES(?,?,?,?,?)",
              int(form.get("user_id")), event_id, pts, (form.get("reason") or "Late entry")[:200],
              db.iso(db.now_utc()))
        flash(request, "Penalty added.")
    elif action == "unpenalty":
        db.ex("DELETE FROM penalties WHERE id=? AND event_id=?", int(form.get("pid")), event_id)
        flash(request, "Penalty removed.")
    elif action == "dotd_article":
        link = (form.get("link") or "").strip()
        if not link.startswith("https://www.formula1.com/"):
            flash(request, "Paste the link of the Driver of the Day article on formula1.com.", "err")
            return redirect(f"/admin/event/{event_id}")
        try:
            found = dotd.from_article(link, db.q("SELECT * FROM entrants WHERE event_id=?", event_id))
        except Exception as exc:  # noqa: BLE001
            found = None
            flash(request, f"Could not read the article: {exc}", "err")
            return redirect(f"/admin/event/{event_id}")
        if not found:
            flash(request, "No Driver of the Day vote found in that article.", "err")
            return redirect(f"/admin/event/{event_id}")
        engine.save_dotd(ev, found)
        flash(request, f"Driver of the Day: {found['votes'][0]['name']}.")
    elif action == "swap":
        if ev["frozen"] or ev["imported"]:
            flash(request, "This weekend is frozen.", "err")
            return redirect(f"/admin/event/{event_id}")
        out_tla = (form.get("out_tla") or "").strip().upper()
        in_tla = (form.get("in_tla") or "").strip().upper()
        in_name = (form.get("in_name") or "").strip()
        if not out_tla or len(in_tla) != 3 or not in_tla.isalpha() or not in_name or in_tla == out_tla:
            flash(request, "Choose the driver who is out, and enter the replacement's 3-letter code and name.", "err")
            return redirect(f"/admin/event/{event_id}")
        permanent = form.get("permanent") == "1"
        out_name, names, mailed = replace_driver(ev, out_tla, in_tla, in_name, permanent)
        flash(request, f"{in_name} replaces {out_name}" + (" for the rest of the season. " if permanent else ". ")
                       + (f"Picks cleared for {', '.join(sorted(names))}; {mailed} e-mailed." if names
                          else "Nobody had picked them in an open part."))
    elif action == "unswap":
        out_tla = (form.get("out_tla") or "").upper()
        with db.tx() as c:
            c.execute("DELETE FROM driver_swaps WHERE event_id=? AND out_tla=?", (event_id, out_tla))
            if form.get("permanent") == "1":
                c.execute("DELETE FROM perm_swaps WHERE year=? AND out_tla=?", (ev["year"], out_tla))
        engine.force("entrants")
        flash(request, "Replacement removed; the driver list is reloaded from F1 shortly.")
    elif action == "refetch":
        db.ex("UPDATE sessions SET last_fetch=NULL WHERE event_id=?", event_id)
        engine.force("finalise")
        flash(request, "Fetching official results again.")
    engine.bump()
    return redirect(f"/admin/event/{event_id}")


@app.get("/admin/import", response_class=HTMLResponse)
def admin_import(request: Request):
    require_admin(request)
    return render(request, "admin_import.html", preview=None)


@app.post("/admin/import", response_class=HTMLResponse)
async def admin_import_post(request: Request, file: UploadFile = File(...), year: int = Form(...),
                            csrf: str = Form(...)):
    require_admin(request)
    if not auth.csrf_ok(request.session, csrf):
        raise LoginRequired()
    tmp = DATA_DIR / f"import_{year}.xlsx"
    tmp.write_bytes(await file.read())
    try:
        if not db.q1("SELECT 1 FROM events WHERE year=?", year):
            from .schedule import sync
            sync(year, engine.http)
        plan = importer.plan(str(tmp), year)
    except Exception as exc:  # noqa: BLE001
        log.exception("import failed")
        flash(request, f"Could not read this file: {exc}", "err")
        return redirect("/admin/import")
    return render(request, "admin_import.html", preview=plan, year=year)


@app.post("/admin/import/commit")
async def admin_import_commit(request: Request):
    require_admin(request)
    form = await form_checked(request)
    year = int(form.get("year"))
    tmp = DATA_DIR / f"import_{year}.xlsx"
    if not tmp.exists():
        return redirect("/admin/import")
    plan = importer.plan(str(tmp), year)
    importer.commit(plan)
    engine.bump()
    flash(request, f"Imported {year}: {len(plan['events'])} weekends, {len(plan['players'])} players.")
    return redirect(f"/races?year={year}")


@app.get("/admin/reports", response_class=HTMLResponse)
def admin_reports(request: Request, year: int | None = None):
    require_admin(request)
    year = year or default_year()
    events = list(reversed(standings.completed_events(year)))
    return render(request, "admin_reports.html", year=year, events=events, kinds=reports.KINDS,
                  years=[r["year"] for r in db.q("SELECT DISTINCT year FROM events ORDER BY year DESC")])


@app.get("/admin/reports/{year}/{rnd}/{kind}.pdf")
def admin_report_pdf(request: Request, year: int, rnd: int, kind: str, html: int = 0):
    require_admin(request)
    if kind not in reports.KINDS or not db.q1("SELECT 1 FROM events WHERE year=? AND round=?", year, rnd):
        return redirect("/admin/reports")
    if html:
        return HTMLResponse(reports.render_html(kind, year, rnd))
    try:
        pdf = reports.render_pdf(kind, year, rnd)
    except Exception as exc:  # noqa: BLE001
        log.exception("report failed")
        flash(request, f"Could not create the report: {exc}", "err")
        return redirect(f"/admin/reports?year={year}")
    from fastapi.responses import Response
    return Response(pdf, media_type="application/pdf", headers={
        "Content-Disposition": f'inline; filename="{reports.filename(kind, year, rnd)}"'})


# Review drafts: public, unlisted, not indexed. Not part of the game.
DRAFTS = {"justsaypizza-me5uihud": "justsaypizza.html"}


@app.get("/draft/{slug}", response_class=HTMLResponse)
def draft(slug: str):
    name = DRAFTS.get(slug)
    if not name:
        return Response(status_code=404)
    return FileResponse(HERE / "drafts" / name, media_type="text/html",
                        headers={"X-Robots-Tag": "noindex, nofollow", "Cache-Control": "no-cache"})


@app.get("/healthz")
def healthz():
    return JSONResponse({"ok": True, "version": engine.version})
