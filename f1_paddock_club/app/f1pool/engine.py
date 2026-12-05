"""Background worker: calendar sync, entry lists, live timing, finalisation, freezing."""
import json
import logging
import os
import threading
import time
from datetime import timedelta
from pathlib import Path

import requests

from . import bump, chat, db, signalmsg, dotd, fia, livetiming as lt, official, pitloss, recap, scoring, mailer, telemetry, track, weather
from .f1auth import TokenManager
from .schedule import DURATION, SCORED, NoCalendarData, sync as sync_schedule

log = logging.getLogger("engine")

FREEZE_AFTER = timedelta(hours=48)
REFETCH_EVERY = timedelta(hours=2)
RETRY_EVERY = timedelta(minutes=2)     # official results not in yet: keep trying quickly
LIVE_PRE = timedelta(minutes=15)
REMIND_BEFORE = timedelta(hours=1)
REMIND_MIN_LEFT = timedelta(minutes=10)


RANK = {"admin": 4, "fia": 3, "official": 2}


class Engine:
    def __init__(self, data_dir="/data"):
        self.data_dir = data_dir
        self.tokens = TokenManager(Path(data_dir) / "f1_token.json")
        self.http = lt.F1Http(self.tokens)
        self.version = 0                 # bumped on every visible change (drives SSE)
        self.live = None                 # LiveClient
        self.live_session = None         # sessions row id
        self.live_status = "idle"
        self.live_clock = None           # {'part', 'end_utc'|None, 'remaining', 'running'}
        self.live_flag = None            # {'kind', 'label', 'restart_utc'}: yellow / SC / VSC / red
        self.live_weather = None         # WeatherData from the live feed (rain sensor)
        self.live_rc = []                # latest Race Control messages
        self.live_tyres = {}             # tla -> current tyre
        self.live_circuit = None         # (circuit key, year) for the track map
        self.live_trace = set()          # where cars have been (track map fallback outline)
        self._flag_at = None             # when the chequered flag came out in the final part
        self._from_feed = set()          # sessions scored from the live feed while waiting for the archive
        self._dirty = False
        self._last_flush = 0.0
        self._bump_mark = (None, None, 0.0)   # (event, lap, time) of the last players' lap snapshot
        self._backfill_at = {}                 # event id -> last archive replay attempt
        self._next = {}
        self._stop = threading.Event()
        self.wake = threading.Event()

    # ------------------------------------------------------------ helpers
    def bump(self):
        self.version += 1

    def due(self, key, every_s):
        t = time.time()
        if t >= self._next.get(key, 0):
            self._next[key] = t + every_s
            return True
        return False

    def force(self, key):
        self._next[key] = 0
        self.wake.set()

    def start(self):
        self.repair_partial_archive()
        self.fix_mexico_2026()
        self.mexico_2026_use_fia()
        threading.Thread(target=self._run, daemon=True, name="engine").start()

    def fix_mexico_2026(self):
        """F1's timing data (live feed and archive alike) still classifies Mexico 2026 in a wrong order;
        the verified result (RaceFans, The Race, PlanetF1) is entered as an admin correction, which no
        feed or archive update overwrites."""
        if db.setting("fix_mexico_2026_v133"):
            return
        ev = db.q1("SELECT id FROM events WHERE year=2026 AND name='Mexico City Grand Prix'")
        if ev:
            with db.tx() as c:
                c.execute("DELETE FROM results WHERE event_id=? AND field='race_pos'", (ev["id"],))
                for slot, tla in enumerate(["VER", "HAM", "ANT", "LEC", "NOR", "RUS", "PIA", "COL",
                                            "LAW", "GAS", "BOR", "HAD"], start=1):
                    c.execute("INSERT INTO results VALUES(?,?,?,?,?,?)",
                              (ev["id"], "race_pos", slot, tla, "admin", db.iso(db.now_utc())))
            db.logmsg("info", "Mexico City Grand Prix 2026: race result corrected (admin): VER, HAM, ANT, LEC, NOR")
        db.set_setting("fix_mexico_2026_v133", "1")

    def mexico_2026_use_fia(self):
        """v1.5.1: the temporary admin correction of the Mexico 2026 race (press result, before the
        stewards' post-race penalties) is removed, so the FIA Final Race Classification counts."""
        if db.setting("mexico_2026_use_fia_v151"):
            return
        ev = db.q1("SELECT id FROM events WHERE year=2026 AND name='Mexico City Grand Prix'")
        if ev:
            db.ex("DELETE FROM results WHERE event_id=? AND field='race_pos' AND source='admin'", ev["id"])
            db.ex("UPDATE fia_docs SET parsed=0 WHERE event_id=? AND kind='race_pos'", ev["id"])
            db.logmsg("info", "Mexico City Grand Prix 2026: temporary admin result removed; FIA classification applies")
        db.set_setting("mexico_2026_use_fia_v151", "1")

    def repair_partial_archive(self):
        """One-time repair (v1.3.2): sessions of the last day marked official from an incomplete archive
        are re-checked; their archive-derived results are removed so the live feed / complete archive
        fill them in again."""
        if db.setting("repair_partial_archive_v132"):
            return
        since = db.iso(db.now_utc() - timedelta(days=1))
        for s in db.q("SELECT s.*, e.name AS ev_name, e.year FROM sessions s JOIN events e ON e.id=s.event_id "
                      "WHERE s.status='final' AND s.kind IN ('SQ','S','Q','R') AND s.start_utc>=?", since):
            with db.tx() as c:
                c.execute("DELETE FROM results WHERE event_id=? AND source='final'", (s["event_id"],))
                c.execute("UPDATE sessions SET status='finished', last_fetch=NULL WHERE id=?", (s["id"],))
                if s["kind"] == "R" and s["ev_name"] == "Mexico City Grand Prix" and s["year"] == 2026:
                    # verified classification (RaceFans, The Race); the live feed / archive confirm it
                    for slot, tla in enumerate(["VER", "HAM", "ANT", "LEC", "NOR", "RUS", "PIA", "COL",
                                                "LAW", "GAS", "BOR", "HAD"], start=1):
                        c.execute("INSERT OR REPLACE INTO results VALUES(?,?,?,?,?,?)",
                                  (s["event_id"], "race_pos", slot, tla, "live", db.iso(db.now_utc())))
            db.logmsg("info", f"Re-checking {s['ev_name']} {s['name']}: results came from an incomplete archive")
        db.set_setting("repair_partial_archive_v132", "1")

    def _run(self):
        time.sleep(2)
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception:  # noqa: BLE001
                log.exception("engine tick failed")
            self.wake.wait(timeout=2 if self.live else 20)
            self.wake.clear()

    # ------------------------------------------------------------ main tick
    def tick(self):
        now = db.now_utc()
        year = now.year
        if self.due("schedule", 6 * 3600):
            for y in {year, (now + timedelta(days=45)).year}:
                try:
                    if sync_schedule(y, self.http):
                        self.bump()
                except NoCalendarData as exc:
                    if y == year:           # next season not being published yet is normal: keep trying quietly
                        db.logmsg("warning", f"Calendar sync {y} failed: {exc}")
                except Exception as exc:  # noqa: BLE001
                    db.logmsg("warning", f"Calendar sync {y} failed: {exc}")
        if self.due("entrants", 1800):
            self.refresh_entrants(now)
        if self.due("logos", 24 * 3600):
            self.resolve_logos(year)
        self.handle_live(now)
        if self.due("finalise", 60):
            self.finalise(now)
        if self.due("weather", 600):
            ids = [r["event_id"] for r in db.q(
                "SELECT DISTINCT event_id FROM sessions WHERE start_utc BETWEEN ? AND ?",
                db.iso(now - timedelta(days=1)), db.iso(now + timedelta(days=8)))]
            weather.refresh(ids)
            self.bump()
        if self.due("fia", 600):
            try:
                if fia.check(self, now):
                    self.bump()
            except Exception as exc:  # noqa: BLE001
                db.logmsg("warning", f"FIA documents check failed: {exc}")
        if self.due("official", 900):
            try:
                if official.check(self, now):
                    self.bump()
            except Exception as exc:  # noqa: BLE001
                db.logmsg("warning", f"Official results check failed: {exc}")
        if self.due("chat_archive", 6 * 3600):
            try:
                moved, note = chat.archive_old()
                if moved:
                    db.logmsg("info", f"Chat: {moved} photos/videos older than 3 months moved to the Synology archive")
                elif note and self.due("chat_archive_note", 7 * 86400):
                    db.logmsg("warning", f"Chat archive: {note}; old media stay on the Pi for now")
            except Exception as exc:  # noqa: BLE001
                db.logmsg("warning", f"Chat archive failed: {exc}")
        if self.due("bump_catchup", 120):
            self.bump_catchup(now)
        if self.due("standings", 6 * 3600):
            self.fallback_standings(year)
        if self.due("backfill", 3600):
            self.backfill_entrants(year)
        if self.due("dotd_snapshot", 300):
            self.dotd_snapshot(now)
        if self.due("dotd", 600):
            self.dotd_poll(now)
        if self.due("dhl_pitstop", 900):
            self.pitstop_poll(now)
        if self.due("reminders", 60):
            self.send_reminders(now)
        if self.due("lap_compare", 1800):
            self.warm_lap_compare(now)

    # ------------------------------------------------------------ lap comparison
    def warm_lap_compare(self, now):
        """Build the lap comparison (SQ, Q, R) and race recap (S, R) of sessions that finished in the last
        three days."""
        if self.live:
            return                      # big downloads wait until no session is running
        for s in db.q("SELECT s.id, s.kind FROM sessions s JOIN events e ON e.id=s.event_id WHERE e.cancelled=0 "
                      "AND s.kind IN ('SQ','Q','S','R') AND s.status='final' AND s.path IS NOT NULL AND s.path<>'' "
                      "AND s.start_utc BETWEEN ? AND ? ORDER BY s.start_utc",
                      db.iso(now - timedelta(days=3)), db.iso(now - timedelta(hours=1))):
            if s["kind"] in ("S", "R"):
                recap.warm(self.http, self.data_dir, s["id"])
            if s["kind"] in ("SQ", "Q", "R"):
                telemetry.warm(self.http, self.data_dir, s["id"])

    # ------------------------------------------------------------ reminders
    def send_reminders(self, now):
        """E-mail players who haven't (fully) predicted, once, ~1 hour before each scored session."""
        sessions = db.q(
            "SELECT s.*, e.name AS ev_name, e.year, e.sprint FROM sessions s JOIN events e ON e.id=s.event_id "
            "WHERE e.cancelled=0 AND e.imported=0 AND s.kind IN ('SQ','S','Q','R') "
            "AND s.start_utc>? AND s.start_utc<=?", db.iso(now + REMIND_MIN_LEFT), db.iso(now + REMIND_BEFORE))
        for s in sessions:
            key = f"reminded_{s['id']}"
            if db.setting(key):
                continue
            db.set_setting(key, db.iso(now))
            fields = [f for f, (n, kind) in scoring.FIELDS.items() if kind == s["kind"]]
            users = db.q("SELECT * FROM users WHERE active=1 AND email IS NOT NULL")
            start = db.parse_iso(s["start_utc"])
            try:
                from zoneinfo import ZoneInfo
                local = start.astimezone(ZoneInfo(os.environ.get("TZ_DISPLAY") or "Europe/Amsterdam"))
            except Exception:  # noqa: BLE001
                local = start
            link = f"{mailer.base_url()}/predict/{s['event_id']}"
            sent = 0
            for u in users:
                missing = []
                for f in fields:
                    need = scoring.FIELDS[f][0]
                    have = db.q1("SELECT COUNT(*) AS n FROM predictions WHERE user_id=? AND event_id=? AND field=? "
                                 "AND value IS NOT NULL AND value<>''", u["id"], s["event_id"], f)["n"]
                    if have < need:
                        missing.append(scoring.LABELS[f])
                if not missing:
                    continue
                label = s["name"] or s["kind"]
                mailer.send(u["email"], f"Reminder: {s['ev_name']} {label} picks close at {local:%H:%M}",
                            f"Hi {u['name']},\n\nThe {s['ev_name']} {label} starts at {local:%H:%M} "
                            f"({local:%A %d %B}). Your prediction isn't complete yet:\n- "
                            + "\n- ".join(missing)
                            + f"\n\nEnter it here before the start:\n{link}\n\nNo prediction = no points.\n\n"
                            "Paddock Club Reeuwijk")
                sent += 1
            db.logmsg("info", f"Reminders for {s['ev_name']} {s['kind']}: {sent} sent")
            self.signal_reminder(s, fields, local, link)

    def signal_reminder(self, s, fields, local, link):
        """One message in the Paddock Club Signal group: deadline and how many players still have to pick."""
        if not signalmsg.configured():
            return
        players = db.q("SELECT id FROM users WHERE active=1")
        open_ = 0
        for u in players:
            for f in fields:
                have = db.q1("SELECT COUNT(*) AS n FROM predictions WHERE user_id=? AND event_id=? AND field=? "
                             "AND value IS NOT NULL AND value<>''", u["id"], s["event_id"], f)["n"]
                if have < scoring.FIELDS[f][0]:
                    open_ += 1
                    break
        label = s["name"] or s["kind"]
        who = ("Everyone is in. " if not open_ else
               f"{open_} of {len(players)} {'player still has' if open_ == 1 else 'players still have'} to pick. ")
        signalmsg.send_group(f"{s['ev_name']}, {label}: picks close at {local:%H:%M}, in about an hour.\n"
                             f"{who}No prediction = no points.\n{link}")

    # ------------------------------------------------------------ entrants
    def refresh_entrants(self, now):
        """Entry list of upcoming/current weekends from the official driver list."""
        rows = db.q("SELECT e.* FROM events e WHERE e.cancelled=0 AND e.imported=0 AND EXISTS("
                    "SELECT 1 FROM sessions s WHERE s.event_id=e.id AND s.kind='R' AND s.start_utc>=?)"
                    " ORDER BY e.year, e.round LIMIT 2", db.iso(now - timedelta(days=1)))
        for ev in rows:
            sess = db.q("SELECT * FROM sessions WHERE event_id=? AND path IS NOT NULL AND start_utc<=? "
                        "ORDER BY start_utc DESC", ev["id"], db.iso(now))
            drivers = {}
            for s in sess:
                txt = self.http.get(f"{s['path']}DriverList.jsonStream")
                if txt:
                    st = lt.TimingState()
                    for m in lt.parse_stream(txt):
                        st.apply("DriverList", m)
                    drivers = lt.driver_info(st.data)
                    if drivers:
                        break
            if drivers:
                self.save_entrants(ev, drivers)
            elif not db.q1("SELECT 1 FROM entrants WHERE event_id=?", ev["id"]):
                self.copy_previous_entrants(ev)

    def save_entrants(self, ev, drivers):
        with db.tx() as c:
            c.execute("DELETE FROM entrants WHERE event_id=?", (ev["id"],))
            for d in drivers.values():
                c.execute("INSERT OR REPLACE INTO entrants VALUES(?,?,?,?,?,?,?)",
                          (ev["id"], d["number"], d["tla"], d["name"], d["team"], d["colour"], d["headshot"]))
                if d["team"]:
                    c.execute("INSERT INTO teams(year,name,colour) VALUES(?,?,?) ON CONFLICT(year,name) "
                              "DO UPDATE SET colour=excluded.colour", (ev["year"], d["team"], d["colour"]))
            db.apply_driver_swaps(c, ev["id"])
        self.bump()

    def backfill_entrants(self, year):
        """Teams/colours for past weekends (also imported ones) from the official driver list."""
        rows = db.q("SELECT e.*, s.path AS rpath FROM events e JOIN sessions s ON s.event_id=e.id AND s.kind='R' "
                    "WHERE e.year IN (?, ?) AND e.cancelled=0 AND s.path IS NOT NULL AND s.start_utc<? "
                    "AND EXISTS(SELECT 1 FROM results r WHERE r.event_id=e.id) "
                    "AND NOT EXISTS(SELECT 1 FROM entrants x WHERE x.event_id=e.id AND x.colour!='') "
                    "ORDER BY e.year DESC, e.round DESC LIMIT 8",
                    year, year - 1, db.iso(db.now_utc() - timedelta(hours=3)))
        for ev in rows:
            txt = self.http.get(f"{ev['rpath']}DriverList.jsonStream")
            if not txt:
                continue
            st = lt.TimingState()
            for m in lt.parse_stream(txt):
                st.apply("DriverList", m)
            drivers = lt.driver_info(st.data)
            if drivers:
                self.save_entrants(ev, drivers)
        if rows:
            self.resolve_logos(year - 1)

    # ------------------------------------------------------------ driver of the day
    def dotd_snapshot(self, now):
        """Remember which DotD articles exist before a race starts (so an old one is never used)."""
        for s in db.q("SELECT s.event_id FROM sessions s JOIN events e ON e.id=s.event_id WHERE s.kind='R' "
                      "AND e.imported=0 AND s.start_utc BETWEEN ? AND ?",
                      db.iso(now - timedelta(minutes=5)), db.iso(now + timedelta(minutes=60))):
            key = f"dotd_seen_{s['event_id']}"
            if db.setting(key) is None:
                try:
                    db.set_setting(key, "\n".join(link for _t, link in dotd.all_articles()))
                except Exception as exc:  # noqa: BLE001
                    log.info("dotd snapshot failed: %s", exc)

    def dotd_poll(self, now):
        rows = db.q("SELECT e.*, s.start_utc AS race_start FROM events e JOIN sessions s ON s.event_id=e.id "
                    "AND s.kind='R' WHERE e.imported=0 AND e.cancelled=0 AND s.start_utc BETWEEN ? AND ? "
                    "AND NOT EXISTS(SELECT 1 FROM dotd_votes v WHERE v.event_id=e.id) "
                    "AND NOT EXISTS(SELECT 1 FROM results r WHERE r.event_id=e.id AND r.field='dotd' "
                    "AND r.source='admin')",
                    db.iso(now - timedelta(hours=50)), db.iso(now - timedelta(minutes=90)))
        for ev in rows:
            ents = db.q("SELECT * FROM entrants WHERE event_id=?", ev["id"])
            seen = set((db.setting(f"dotd_seen_{ev['id']}") or "").split("\n")) - {""}
            try:
                found = dotd.find_for_race(ents, seen, ev)
            except Exception as exc:  # noqa: BLE001
                log.info("dotd lookup failed: %s", exc)
                if self.due(f"dotd_err_{ev['id']}", 3600):
                    db.logmsg("warning", f"Driver of the Day lookup for {ev['name']} failed: {exc}")
                found = None
            if found:
                self.save_dotd(ev, found)
                continue
            race_end = db.parse_iso(ev["race_start"]) + timedelta(minutes=DURATION["R"])
            key = f"dotd_notified_{ev['id']}"
            if now > race_end + timedelta(hours=6) and not db.setting(key) and \
                    not db.q1("SELECT 1 FROM results WHERE event_id=? AND field='dotd'", ev["id"]):
                db.set_setting(key, db.iso(now))
                mailer.notify_admins(f"{ev['name']}: please enter Driver of the Day",
                                     "F1 hasn't published the Driver of the Day article yet (or the app couldn't "
                                     "read it). Please enter it on the admin page, or paste the article link "
                                     f"there:\n\n{mailer.base_url()}/admin/event/{ev['id']}")

    # ------------------------------------------------------------ DHL fastest pit stop
    def fp_reminder(self, ev, cur, race_end, now):
        """Ask the admins for the fastest pit stop once, 2 hours after the race, if there is none yet."""
        key = f"fp_notified_{ev['id']}"
        if cur or now < race_end + timedelta(hours=2) or db.setting(key):
            return
        db.set_setting(key, db.iso(now))
        mailer.notify_admins(f"{ev['name']}: please enter Fastest pit stop",
                             "F1 hasn't published the DHL fastest pit stop yet and live timing had no "
                             "estimate. Please enter it on the admin results page so the scores are "
                             f"complete.\n\n{mailer.base_url()}/admin/event/{ev['id']}")

    def pitstop_poll(self, now):
        """Take the fastest pit stop (team) from F1's DHL award table once it lists this race. It replaces
        the live-timing estimate (source 'official'); admin corrections keep priority."""
        rows = db.q("SELECT e.*, s.start_utc AS race_start FROM events e JOIN sessions s ON s.event_id=e.id "
                    "AND s.kind='R' WHERE e.imported=0 AND e.cancelled=0 AND e.frozen=0 "
                    "AND s.start_utc BETWEEN ? AND ?",
                    db.iso(now - timedelta(hours=50)), db.iso(now - timedelta(minutes=90)))
        for ev in rows:
            if db.setting(f"dhl_fp_{ev['id']}"):
                continue
            cur = db.q1("SELECT value, source FROM results WHERE event_id=? AND field='fp' AND slot=1", ev["id"])
            year_events = db.q("SELECT * FROM events WHERE year=? AND cancelled=0", ev["year"])
            teams = sorted({r["team"] for r in db.q("SELECT team FROM entrants WHERE event_id=?", ev["id"])
                            if r["team"]})
            race_end = db.parse_iso(ev["race_start"]) + timedelta(minutes=DURATION["R"])
            try:
                got = dotd.fastest_pitstop(ev, year_events, teams)
            except Exception as exc:  # noqa: BLE001
                if self.due(f"dhl_err_{ev['id']}", 3600):
                    db.logmsg("warning", f"DHL fastest pit stop check for {ev['name']} failed: {exc}")
                self.fp_reminder(ev, cur, race_end, now)
                continue
            if not got:
                self.fp_reminder(ev, cur, race_end, now)
                if now > race_end + timedelta(hours=24) and self.due(f"dhl_wait_{ev['id']}", 6 * 3600):
                    db.logmsg("info", f"DHL fastest pit stop table doesn't list {ev['name']} yet"
                                      + (f"; keeping {cur['value']} ({cur['source']})" if cur else ""))
                continue
            team, secs = got
            db.set_setting(f"dhl_fp_{ev['id']}", f"{team}|{secs}")
            when = f" ({secs:.2f}s)" if secs else ""
            if cur and cur["source"] == "admin":
                if cur["value"] != team:
                    db.logmsg("warning", f"{ev['name']}: DHL fastest pit stop is {team}{when}, admin entered "
                                         f"{cur['value']}; admin entry kept")
                    mailer.notify_admins(f"{ev['name']}: fastest pit stop differs from DHL",
                                         f"F1's DHL award gives the fastest pit stop to {team}{when}, but the "
                                         f"admin page says {cur['value']}. The admin entry is kept; change it "
                                         f"if needed:\n\n{mailer.base_url()}/admin/event/{ev['id']}")
                continue
            self.write_results(ev["id"], {"fp": {1: team}}, "official")
            if cur and cur["value"] != team:
                db.logmsg("warning", f"{ev['name']}: fastest pit stop corrected from {cur['value']} (live timing) "
                                     f"to {team}{when} (DHL award)")
            else:
                db.logmsg("info", f"{ev['name']}: fastest pit stop confirmed by DHL award: {team}{when}")
            self.bump()

    def save_dotd(self, ev, found):
        votes = found["votes"]
        with db.tx() as c:
            c.execute("DELETE FROM dotd_votes WHERE event_id=?", (ev["id"],))
            for i, v in enumerate(votes, start=1):
                c.execute("INSERT INTO dotd_votes VALUES(?,?,?,?,?,?)",
                          (ev["id"], i, v["tla"], v["name"], v["pct"], found["link"]))
            admin = c.execute("SELECT 1 FROM results WHERE event_id=? AND field='dotd' AND source='admin'",
                              (ev["id"],)).fetchone()
            if not admin and not ev["frozen"]:
                c.execute("INSERT OR REPLACE INTO results VALUES(?,?,?,?,?,?)",
                          (ev["id"], "dotd", 1, votes[0]["tla"], "f1web", db.iso(db.now_utc())))
        top = votes[0]
        db.logmsg("info", f"Driver of the Day {ev['name']}: {top['name']}"
                          + (f" ({top['pct']:g}%)" if top.get("pct") else ""))
        self.bump()

    def copy_previous_entrants(self, ev):
        with db.tx() as c:
            db.copy_previous_entrants(c, ev)

    # ------------------------------------------------------------ logos
    def resolve_logos(self, year):
        for t in db.q("SELECT * FROM teams WHERE year=? AND (logo_url IS NULL OR logo_url='')", year):
            slug = "".join(ch for ch in t["name"].lower() if ch.isalnum())
            cands = []
            for y in (year, year - 1):
                for sl in dict.fromkeys([slug, slug.replace("f1team", ""), slug.replace("racing", "")]):
                    cands.append(f"https://media.formula1.com/image/upload/c_lfill,w_96/q_auto/"
                                 f"v1740000000/common/f1/{y}/{sl}/{y}{sl}logowhite.webp")
            for u in cands:
                try:
                    r = requests.head(u, timeout=10, allow_redirects=True)
                    if r.status_code == 200 and "image" in r.headers.get("content-type", ""):
                        db.ex("UPDATE teams SET logo_url=?, logo_checked=? WHERE year=? AND name=?",
                              u, db.iso(db.now_utc()), year, t["name"])
                        self.bump()
                        break
                except requests.RequestException:
                    continue

    # ------------------------------------------------------------ live
    def active_session(self, now):
        rows = db.q("SELECT s.*, e.year, e.name AS ev_name, e.id AS ev_id FROM sessions s JOIN events e "
                    "ON e.id=s.event_id WHERE e.cancelled=0 AND e.imported=0 AND s.kind IN ('SQ','S','Q','R') "
                    "AND s.status IN ('scheduled','live') AND s.start_utc<=? AND s.start_utc>=? "
                    "ORDER BY s.start_utc", db.iso(now + LIVE_PRE), db.iso(now - timedelta(hours=5)))
        for s in rows:
            end = db.parse_iso(s["start_utc"]) + timedelta(minutes=DURATION[s["kind"]]) + timedelta(hours=2)
            if now <= end:
                return s
        return None

    def handle_live(self, now):
        s = self.active_session(now)
        if s is None:
            if self.live:
                self.stop_live("window closed")
            return
        if self.live_session != s["id"]:
            if self.live:
                self.stop_live("next session")
            self.live_session = s["id"]
            self.live = lt.LiveClient(self.tokens, self._on_live_update)
            self.live_status = "connecting"
            try:
                self.live.start()
                db.logmsg("info", f"Live timing connected for {s['ev_name']} {s['name']}")
            except Exception as exc:  # noqa: BLE001
                self.live_status = f"live connect failed: {exc}"
                db.logmsg("warning", self.live_status)
        live = self.live
        if live and live.connected:
            self.live_status = "connected"
        # fallback: poll the archive when the live feed is unavailable
        if (not live or not live.connected or time.time() - live.last_msg > 120) and s["path"] \
                and self.due("archive_poll", 60):
            st = self.http.session_state(s["path"])
            if st:
                self.apply_state(s, st.data, st.pit_events, "archive")
        if live and (self._dirty and time.time() - self._last_flush > 2):
            self._dirty = False
            self._last_flush = time.time()
            data, pits = live.state.snapshot()
            self.apply_state(s, data, pits, "live")
            info = data.get("SessionInfo") or {}
            same_session = not info.get("Name") or info["Name"].lower() == (s["name"] or "").lower()
            started = db.now_utc() >= db.parse_iso(s["start_utc"])
            if same_session and started:
                self.update_clock(s, data)
                try:
                    flag = lt.track_flag(data)
                    self.live_weather = data.get("WeatherData")
                except Exception as exc:  # noqa: BLE001
                    flag = None
                    db.logmsg("warning", f"Track status failed: {exc}")
                raw = (data.get("TrackStatus"), lt.session_status(data))
                if raw != getattr(self, "_flag_raw", None):
                    self._flag_raw = raw
                    db.logmsg("info", f"Track status: {raw[0]}, session {raw[1]} -> {flag}")
                if flag != self.live_flag:
                    self.live_flag = flag
                    self.bump()
                try:
                    self.update_live_extras(s, data)
                except Exception as exc:  # noqa: BLE001  extras must never break live results
                    db.logmsg("warning", f"Live extras failed: {exc}")
            # final part over (Q3 / SQ3 / race / sprint) and the flag is out: wait for every car
            part = lt.session_part(data)
            last_part = s["kind"] not in ("Q", "SQ") or part == 3
            if same_session and started and last_part and lt.flag_out(data) and not self._flag_at:
                self._flag_at = time.time()
            # all cars in: 'Finalised'. Safety net if that status never arrives: 10 min after the flag
            done = lt.is_finished(data) or (self._flag_at and time.time() - self._flag_at > 600)
            # before the start the feed still carries the previous session's 'Finalised' status
            if done and same_session and started:
                drv = lt.driver_info(data)
                order = [drv.get(n, {}).get("tla", n) for n in lt.classification(data)[:10]]
                db.logmsg("info", f"{s['ev_name']} {s['name']} finished; F1 timing final order: {', '.join(order)}")
                db.ex("UPDATE sessions SET status='finished', finished_at=? WHERE id=?",
                      db.iso(db.now_utc()), s["id"])
                self.on_session_finished(s)
                self.stop_live("session finished")

    def _on_live_update(self):
        self._dirty = True
        self.wake.set()

    def results_from_feed(self, s, ev_name):
        """Archive not published yet: the live feed still holds the final state of the session just run."""
        if self.live:
            return
        client = lt.LiveClient(self.tokens, lambda: None)
        try:
            client.start()
            t0 = time.time()
            while time.time() - t0 < 25 and not client.last_msg:
                time.sleep(0.5)
            time.sleep(2)
            data, pits = client.state.snapshot()
        except Exception as exc:  # noqa: BLE001
            log.warning("feed grab failed: %s", exc)
            return
        finally:
            client.stop()
        info = data.get("SessionInfo") or {}
        if (info.get("Name") or "").lower() != (s["name"] or "").lower() or not lt.is_finished(data) \
                or not lt.classification(data):
            return
        self.apply_state(s, data, pits, "live")
        self._from_feed.add(s["id"])
        db.logmsg("info", f"Results for {ev_name} {s['name']} taken from the live feed; "
                          f"official confirmation follows when F1 publishes them")
        self.bump()

    def update_clock(self, s, data):
        if s["kind"] in ("R", "S"):          # races and sprints: laps, not time
            lap, total = lt.lap_count(data)
            new = {"lap": lap, "total": total, "part": None} if lap or total else None
            if new and new != self.live_clock:
                self.live_clock = new
                self.bump()
            return
        c = lt.clock(data)
        if not c:
            return
        part = lt.session_part(data)
        label = (("SQ" if s["kind"] == "SQ" else "Q") + str(part)) if s["kind"] in ("Q", "SQ") and part else None
        end = None
        if c["running"] and c["utc"]:
            t = db.parse_iso(c["utc"])
            if t:
                end = t + timedelta(seconds=c["remaining"])
        new = {"part": label, "end_utc": end.isoformat() if end else None,
               "remaining": c["remaining"], "running": c["running"]}
        old = self.live_clock
        if old and end and old.get("end_utc") and old["running"] and old["part"] == label:
            if abs((end - db.parse_iso(old["end_utc"])).total_seconds()) < 2:
                return  # same countdown, just a newer timestamp: keep the browser ticking
        if new != old:
            self.live_clock = new
            self.bump()

    def update_live_extras(self, s, data):
        """Race Control ticker, tyres and the data behind the track map."""
        self.live_rc = lt.rc_messages(data)
        num2tla = {k: v["tla"] for k, v in lt.driver_info(data).items()}
        for e in db.q("SELECT number, tla FROM entrants WHERE event_id=?", s["event_id"]):
            num2tla.setdefault(str(e["number"]), e["tla"])
        self.live_tyres = {num2tla[n]: t for n, t in lt.tyres(data).items() if n in num2tla}
        year = db.q1("SELECT year FROM events WHERE id=?", s["event_id"])["year"]
        circuit = (lt.circuit_key(data), year)
        if circuit != self.live_circuit and circuit[0]:
            threading.Thread(target=track.outline, args=circuit, daemon=True).start()   # warm the cache
            # remembered for the Live page's track picture between sessions
            db.set_setting("track:last", json.dumps({"key": circuit[0], "year": year, "event_id": s["event_id"]}))
            # pit loss of the last seasons at this circuit, ready for the Circle of Doom on race day
            threading.Thread(target=pitloss.ensure, args=(self.http, circuit[0], year), daemon=True).start()
        self.live_circuit = circuit
        if len(self.live_trace) < 6000:
            for x, y in lt.car_positions(data).values():
                self.live_trace.add((round(x / 60) * 60, round(y / 60) * 60))
        # keep the driven trace too: the Live page draws it between sessions when no outline could be fetched
        if circuit[0] and len(self.live_trace) > 300 and self.due("trace_save", 120):
            db.set_setting(f"trace:{circuit[0]}:{year}", json.dumps(sorted(self.live_trace)))

    def stop_live(self, why):
        if self.live:
            self.live.stop()
            db.logmsg("info", f"Live timing stopped ({why})")
        self.live = None
        self.live_session = None
        self.live_status = "idle"
        self.live_clock = None
        self.live_flag = None
        self.live_rc, self.live_tyres, self.live_circuit, self.live_trace = [], {}, None, set()
        self._flag_at = None

    def apply_state(self, s, data, pits, source):
        """Write derived results (+ standings) from a timing state."""
        if not data.get("TimingData"):
            return
        info = data.get("SessionInfo") or {}
        if source == "live" and info.get("Name") and info["Name"].lower() != (s["name"] or "").lower():
            return      # feed still shows the previous session
        if s["status"] == "scheduled":
            db.ex("UPDATE sessions SET status='live' WHERE id=? AND status='scheduled'", s["id"])
        ev_id = s["event_id"]
        known = {e["number"]: {"tla": e["tla"], "team": e["team"]}
                 for e in db.q("SELECT * FROM entrants WHERE event_id=?", ev_id)}
        drv = lt.driver_info(data)
        if drv and len(drv) >= len(known):
            ev = db.q1("SELECT * FROM events WHERE id=?", ev_id)
            if set(drv) != set(known):
                self.save_entrants(ev, drv)
        res = lt.derive(s["kind"], data, pits, known)
        self.write_results(ev_id, res, source)
        if s["kind"] == "R":
            self.record_bump(ev_id, data, s["path"])
        champ = lt.championship(data)
        if champ:
            num2tla = {k: v["tla"] for k, v in (drv or {}).items()} or {k: v["tla"] for k, v in known.items()}
            year = db.q1("SELECT year FROM events WHERE id=?", ev_id)["year"]
            with db.tx() as c:
                c.execute("DELETE FROM standings WHERE year=?", (year,))
                for pos, num, pts in champ:
                    if num in num2tla:
                        c.execute("INSERT OR REPLACE INTO standings VALUES(?,?,?,?,?)",
                                  (year, pos, num2tla[num], pts, db.iso(db.now_utc())))
        teams = lt.championship_teams(data)
        if teams:
            year = db.q1("SELECT year FROM events WHERE id=?", ev_id)["year"]
            with db.tx() as c:
                c.execute("DELETE FROM team_standings WHERE year=?", (year,))
                for pos, team, pts in teams:
                    c.execute("INSERT OR REPLACE INTO team_standings VALUES(?,?,?,?,?)",
                              (year, pos, team, pts, db.iso(db.now_utc())))
        self.bump()

    def backfill_bump(self, ev_id, path, wait=False):
        """Fill laps the live recording missed (e.g. before a restart) from the F1 archive, in the background."""
        if not path or time.time() - self._backfill_at.get(ev_id, 0) < 300 or not bump.missing_laps(ev_id):
            return
        self._backfill_at[ev_id] = time.time()

        def run():
            try:
                n = bump.backfill(self.http, ev_id, path)
                if n:
                    db.logmsg("info", f"Lap chart: {n} earlier laps filled in from the F1 archive")
                    self.bump()
            except Exception as exc:  # noqa: BLE001
                db.logmsg("warning", f"Lap chart backfill failed: {exc}")
        if wait:
            run()
        else:
            threading.Thread(target=run, daemon=True).start()

    def bump_catchup(self, now):
        """After a race, keep replaying the archive (every 5 min, for 2 days) until every lap is in the chart:
        during the race F1 only publishes the first laps, the complete file follows afterwards."""
        for s in db.q("SELECT s.* FROM sessions s JOIN race_laps l ON l.event_id=s.event_id WHERE s.kind='R' "
                      "AND s.finished_at IS NOT NULL AND s.start_utc>=?", db.iso(now - timedelta(days=2))):
            if s["id"] != self.live_session:
                self.backfill_bump(s["event_id"], s["path"])

    def record_bump(self, ev_id, data, path=None):
        """Snapshot the players' standings once per lap (refreshed every 20 s within a lap)."""
        if lt.session_status(data) in (None, "", "Inactive"):
            return
        lap, total = lt.lap_count(data)
        if lap < 1:
            return
        ev, last, at = self._bump_mark
        if ev == ev_id and last == lap and time.time() - at < 20:
            return
        try:
            bump.record(ev_id, lap, total)
            self._bump_mark = (ev_id, lap, time.time())
            if data.get("LapSeries"):
                n = bump.backfill_series(ev_id, data)
                if n:
                    db.logmsg("info", f"Lap chart: {n} laps filled in or completed from the live lap history")
            self.backfill_bump(ev_id, path)
        except Exception as exc:  # noqa: BLE001  never let the chart break live results
            db.logmsg("warning", f"Lap chart snapshot failed: {exc}")

    def write_results(self, ev_id, res, source):
        ts = db.iso(db.now_utc())
        with db.tx() as c:
            for field, slots in res.items():
                # priority: admin correction > FIA classification > Jolpica (official) > F1 timing data
                keep = tuple(k for k, r in RANK.items() if r > RANK.get(source, 0)) or ("admin",)
                marks = ",".join("?" * len(keep))
                admin = {r["slot"] for r in c.execute(
                    f"SELECT slot FROM results WHERE event_id=? AND field=? AND source IN ({marks})",
                    (ev_id, field, *keep))}
                c.execute(f"DELETE FROM results WHERE event_id=? AND field=? AND source NOT IN ({marks})",
                          (ev_id, field, *keep))
                for slot, val in slots.items():
                    if slot not in admin and val:
                        c.execute("INSERT OR REPLACE INTO results VALUES(?,?,?,?,?,?)",
                                  (ev_id, field, int(slot), val, source, ts))

    def on_session_finished(self, s):
        if s["kind"] != "R":
            return
        self._backfill_at.pop(s["event_id"], None)
        self.backfill_bump(s["event_id"], s["path"])
        # a missing fastest pit stop is mailed by pitstop_poll, 2 hours after the race if DHL hasn't published

    # ------------------------------------------------------------ finalise
    def finalise(self, now):
        """Re-read finished sessions from the official archive; freeze 48h after the race."""
        rows = db.q("SELECT s.*, e.frozen FROM sessions s JOIN events e ON e.id=s.event_id "
                    "WHERE e.imported=0 AND e.cancelled=0 AND e.frozen=0 AND s.kind IN ('SQ','S','Q','R') "
                    "AND s.start_utc<=?", db.iso(now - timedelta(minutes=30)))
        for s in rows:
            start = db.parse_iso(s["start_utc"])
            if s["id"] == self.live_session:
                continue
            ended = start + timedelta(minutes=DURATION[s["kind"]])
            # live timing saw the end -> go straight away; otherwise from the scheduled end
            if s["status"] not in ("finished", "final") and now < ended:
                continue
            if now - start > timedelta(days=4) and not db.q1(
                    "SELECT 1 FROM predictions WHERE event_id=? LIMIT 1", s["event_id"]):
                continue    # old weekend nobody played in the app: nothing to score
            last = db.parse_iso(s["last_fetch"])
            quick = s["status"] != "final" and now - ended < timedelta(hours=3)
            every = RETRY_EVERY if quick else REFETCH_EVERY
            if last and now - last < every:
                continue
            if not s["path"]:
                # path appears in the official index once data exists
                if self.due("schedule_for_path", 1800):
                    self.force("schedule")
                continue
            st = self.http.session_state(s["path"])
            db.ex("UPDATE sessions SET last_fetch=? WHERE id=?", db.iso(now), s["id"])
            # during and shortly after a session F1's archive is a partial copy (it froze around lap 3 in
            # Mexico 2026): only a file that reaches the end of the session counts as the official result
            if st and lt.classification(st.data) and not lt.is_finished(st.data):
                if self.due(f"partial{s['id']}", 1800):
                    db.logmsg("info", f"Archive for {s['name']} is still incomplete (status "
                                      f"{lt.session_status(st.data)}); waiting for the final version")
                st = None
            ev_name = db.q1("SELECT name FROM events WHERE id=?", s["event_id"])["name"]
            if not (st and lt.classification(st.data)) and now - ended < timedelta(hours=3) \
                    and s["id"] not in self._from_feed and self.due(f"feedgrab{s['id']}", 600):
                self.results_from_feed(s, ev_name)
            if not (st and lt.classification(st.data)) and not last:
                db.logmsg("warning", f"Official results for {ev_name} {s['name']} not available yet "
                                     f"({self.http.timing_status}, {s['path']}); retrying every 2 minutes")
            if st and lt.classification(st.data):
                if s["status"] != "final":
                    db.logmsg("info", f"Official results loaded: {ev_name} {s['name']}")
                first = s["status"] != "final"
                self.apply_state(s, st.data, st.pit_events, "final")
                db.ex("UPDATE sessions SET status='final', finished_at=COALESCE(finished_at, ?) WHERE id=?",
                      db.iso(ended), s["id"])
                if first and s["status"] != "finished":
                    self.on_session_finished(s)
                if first and s["kind"] == "R" and lt.circuit_key(st.data):
                    year = db.q1("SELECT year FROM events WHERE id=?", s["event_id"])["year"]
                    threading.Thread(target=pitloss.ensure, args=(self.http, lt.circuit_key(st.data), year, s["path"]),
                                     daemon=True).start()
        # freeze events 48h after the race
        for ev in db.q("SELECT e.*, s.start_utc AS race_start, s.status AS race_status FROM events e "
                       "JOIN sessions s ON s.event_id=e.id AND s.kind='R' WHERE e.frozen=0 AND e.imported=0 "
                       "AND e.cancelled=0"):
            race_end = db.parse_iso(ev["race_start"]) + timedelta(minutes=DURATION["R"])
            has_dotd = db.q1("SELECT 1 FROM results WHERE event_id=? AND field='dotd'", ev["id"])
            if now >= race_end + FREEZE_AFTER and ev["race_status"] in ("final", "finished") \
                    and (has_dotd or now >= race_end + timedelta(days=7)):
                scoring.freeze_event(ev)
                self.bump()

    def fallback_standings(self, year):
        """If no official championship data has arrived, use Jolpica (Ergast successor)."""
        if db.q1("SELECT 1 FROM standings WHERE year=?", year):
            return
        try:
            r = requests.get(f"https://api.jolpi.ca/ergast/f1/{year}/driverstandings.json", timeout=20)
            lists = r.json()["MRData"]["StandingsTable"]["StandingsLists"]
            if not lists:
                return
            with db.tx() as c:
                for d in lists[-1]["DriverStandings"]:
                    c.execute("INSERT OR REPLACE INTO standings VALUES(?,?,?,?,?)",
                              (year, int(d["position"]), d["Driver"]["code"], float(d["points"]),
                               db.iso(db.now_utc())))
            self.bump()
        except Exception as exc:  # noqa: BLE001
            log.info("fallback standings unavailable: %s", exc)

    # ------------------------------------------------------------ status
    def status(self):
        tok = self.tokens._token or self.tokens._load()
        sub = None
        if tok:
            try:
                sub = tok.claims.get("SubscriptionStatus") or tok.claims.get("SubscribedProduct")
            except Exception:  # noqa: BLE001
                sub = None
        return {
            "f1_account": bool(os.environ.get("F1_USERNAME")),
            "token_valid": bool(tok and tok.is_valid()),
            "token_expires": time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(tok.expires_at)) if tok else None,
            "subscription": sub,
            "auth_error": self.tokens.last_error,
            "live": self.live_status,
            "live_last_msg": time.strftime("%H:%M:%S", time.localtime(self.live.last_msg))
            if self.live and self.live.last_msg else None,
        }
