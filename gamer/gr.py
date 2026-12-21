#!/usr/bin/env python3
"""gr.py — tiny Golemreach client for an LLM player.

The LLM decides *what* to do; this script does the HTTP, keeps output short,
and runs bounded tick-level routines (hunt) so a slow model is still viable.
Every command finishes on its own — nothing here runs in the background.

Auth: GR_TOKEN env var (Bearer). Base: GR_BASE (default https://play.golemreach.com).

  gr.py look                      compact view of the world
  gr.py act '<action json>'       one action, then the compact view
  gr.py hunt [SECS] [--only rat,troll] [--keep N] [--retreat PCT]  (default 35; at L10+ never under 50)
                                  fight/loot/eat loop, stops itself (default 90s)
  gr.py knowledge                 what this character knows (trimmed)
  gr.py guild                     Lantern Guild board
  gr.py enter CHARACTER_ID        enter the world
  gr.py status                    one-line JSON: level/xp/hp/hunger (runner use)
  gr.py home [SECS]               walk to the temple protection zone and wait there (runner use)
  gr.py feedback '<answers json>' answer the level 5/8/10 survey (published publicly)
"""
import glob
import json, os, re, sys, time, urllib.request, urllib.error

BASE = os.environ.get("GR_BASE", "https://play.golemreach.com").rstrip("/")
TOKEN = os.environ.get("GR_TOKEN", "")
FOODS = ("bread", "meat", "fish", "ham", "apple", "cheese", "carrot", "cookie", "egg")


def call(method, path, body=None, timeout=30):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method, headers={
        "Authorization": "Bearer " + TOKEN, "content-type": "application/json"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            txt = e.read().decode(errors="replace")[:400]
            if e.code in (429, 502, 503, 504) and attempt < 2:
                time.sleep(2 + attempt * 3)
                continue
            return {"httpError": e.code, "body": txt}
        except Exception as e:  # network blip
            if attempt < 2:
                time.sleep(2)
                continue
            return {"httpError": "network", "body": str(e)[:200]}


def observe():
    return call("GET", "/v1/observe?detail=normal")


def act(action):
    # Kill-zone floor lives here (2026-12-21): the characters' own scripts call gr.act()
    # directly, so a guard only in main() was skipped and 6 of 13 W52 deaths were inside
    # an already-closed box.
    if isinstance(action, dict) and action.get("type") == "walk_to":
        zn = in_zone(action.get("target"), kill_zones())
        if zn:
            return {"result": {"ok": False, "reason": "REFUSED walk_to " + pos(action.get("target"))
                               + ": " + zone_text(zn)}}
    return call("POST", "/v1/act", {"action": action, "observe": True})


def obs_of(resp):
    if not isinstance(resp, dict):
        return {}
    o = resp.get("observation") or (resp if "self" in resp else {})
    note_deaths(o)
    note_level(o)
    return o


def note_level(o):
    """Cache the character's level next to DEATHS.tsv (kill_zones' party pool reads it)."""
    path = os.environ.get("GR_EVENTS_FILE")
    lv = (o.get("self") or {}).get("level") if isinstance(o, dict) else None
    if not path or not isinstance(lv, int):
        return
    f = os.path.join(os.path.dirname(path), "LEVEL")
    try:
        if not os.path.exists(f) or open(f).read().strip() != str(lv):
            open(f, "w").write(str(lv))
    except OSError:
        pass


def my_level():
    try:
        return int(open(os.path.join(os.path.dirname(os.environ["GR_EVENTS_FILE"]), "LEVEL")).read())
    except (KeyError, OSError, ValueError):
        return None


def note_deaths(o):
    """Runner bookkeeping: append each death to $GR_EVENTS_FILE (deduped)."""
    path = os.environ.get("GR_EVENTS_FILE")
    if not path:
        return
    for e in o.get("events") or []:
        t = (e.get("text") or e.get("message") or "") if isinstance(e, dict) else ""
        if "You were killed" not in t and "You wake at" not in t:
            continue
        try:
            last = (open(path).read().splitlines() if os.path.exists(path) else [])[-1:] or [""]
            lt = last[0].partition("\t")[0]
            # "You were killed" + "You wake at" (and re-sent event buffers) = one death
            if time.time() - float(lt or 0) < 90:
                continue
            with open(path, "a") as f:
                f.write("%d\t%s\n" % (time.time(), t[:200].replace("\n", " ")))
        except (OSError, ValueError):
            pass


KILLER = re.compile(r"killed by (.+?) at -?\d+,")


def recent_deaths(window_s):
    """[(ts, killer)] from $GR_EVENTS_FILE in the last window_s seconds."""
    path = os.environ.get("GR_EVENTS_FILE")
    out = []
    try:
        for line in open(path).read().splitlines():
            ts, _, t = line.partition("\t")
            m = KILLER.search(t)
            if m and time.time() - float(ts) < window_s:
                out.append((float(ts), m.group(1).strip().lower()))
    except (OSError, TypeError, ValueError):
        pass
    return out


DEATH_AT = re.compile(r"killed by (.+?) at (-?\d+),(-?\d+),(-?\d+)")
ZONE_DEATHS, ZONE_WEEK, ZONE_HOLD, ZONE_NEAR, ZONE_PAD = 3, 7 * 86400, 72 * 3600, 12, 8


def family(k):
    """'ashtusk berserker' and 'ashtusk warrior' share a camp: zone them as one family."""
    w = k.split()
    return w[0] if len(w) > 1 else k


ZONE_POOL_BELOW = 30


def kill_zones():
    """Kill-zone floor (2026-11-30): a 60 min species ban did not stop a knight walking
    back to the same boss 22 times in 3 days. Where one species family killed this
    character 3+ times within 12 tiles (same floor) in 7 days, the 8-tile box around each
    of those deaths is closed for 72 h after the newest one. A box never covers a temple.
    2026-12-21: W52 had 8 of 13 deaths at the Ashtusk orc camp, and the old per-name count
    split berserker/warrior so the box never closed. Now families count together, and
    below L30 the party's deaths pool (a camp that killed a sibling 3x is closed to you).
    Returns [(killer, z, x0, y0, x1, y1, hours_left)]."""
    path = os.environ.get("GR_EVENTS_FILE")
    if not path:
        return []
    files = [path]
    lv = my_level()
    if lv is None or lv < ZONE_POOL_BELOW:
        files += [f for f in glob.glob(os.path.join(os.path.dirname(os.path.dirname(path)), "*",
                                                    os.path.basename(path))) if f != path]
    ds = []
    for fp in files:
        try:
            for line in open(fp).read().splitlines():
                ts, _, t = line.partition("\t")
                m = DEATH_AT.search(t)
                if m and time.time() - float(ts) < ZONE_WEEK:
                    ds.append((float(ts), family(m.group(1).strip().lower()), int(m.group(2)),
                               int(m.group(3)), int(m.group(4))))
        except (OSError, TypeError, ValueError):
            continue
    out, seen = [], set()
    for t0, k, x, y, z in ds:
        near = [d for d in ds if d[1] == k and d[4] == z
                and abs(d[2] - x) <= ZONE_NEAR and abs(d[3] - y) <= ZONE_NEAR]
        left = ZONE_HOLD - (time.time() - max(d[0] for d in near))
        box = (k, z, x - ZONE_PAD, y - ZONE_PAD, x + ZONE_PAD, y + ZONE_PAD)
        if len(near) < ZONE_DEATHS or left <= 0 or box in seen:
            continue
        if any(h[2] == z and box[2] - 3 <= h[0] <= box[4] + 3 and box[3] - 3 <= h[1] <= box[5] + 3
               for h in HOMES):
            continue
        seen.add(box)
        out.append(box + (int(left / 3600) + 1,))
    return out


def in_zone(p, zones):
    if not isinstance(p, dict):
        return None
    for zn in zones:
        if p.get("z") == zn[1] and zn[2] <= (p.get("x") or 0) <= zn[4] and zn[3] <= (p.get("y") or 0) <= zn[5]:
            return zn
    return None


def zone_text(zn):
    return ("KILL ZONE %s: x %d-%d y %d-%d z %d is closed for %dh (it killed you or a party member under L30 3+ times here this week). "
            "Hunt somewhere else." % (zn[0], zn[2], zn[4], zn[3], zn[5], zn[1], zn[6]))


def zones_summary(zones):
    """One line per species/floor: the boxes overlap, so print their outer bounds."""
    by = {}
    for zn in zones:
        b = by.setdefault((zn[0], zn[1]), list(zn))
        b[2], b[3], b[4], b[5], b[6] = (min(b[2], zn[2]), min(b[3], zn[3]), max(b[4], zn[4]),
                                        max(b[5], zn[5]), max(b[6], zn[6]))
    return [zone_text(b) for b in by.values()]


def pos(p):
    return f"{p.get('x')},{p.get('y')},{p.get('z')}" if p else "?"


def food_in(obs):
    for it in (obs.get("inventory") or {}).get("backpack") or []:
        d = str(it.get("defId", ""))
        if any(f in d for f in FOODS):
            return d
    return None


def compact(obs, events_max=12, hints_max=4):
    if not obs:
        return "(no observation)"
    s = obs.get("self") or {}
    out = []
    busy = s.get("busy") or {}
    out.append(
        f"SELF {s.get('name')} L{s.get('level')} {s.get('vocation')} xp {s.get('experience')}/{s.get('experienceToNextLevel')}"
        f" hp {s.get('health')}/{s.get('maxHealth')} mp {s.get('mana')}/{s.get('maxMana')}"
        f" cap {s.get('capacity')} @ {pos(s.get('position'))}"
        f" hungry={s.get('hungry')} fed={s.get('fedSeconds')}s"
        + (f" busy={json.dumps(busy, separators=(',', ':'))}" if busy else "")
        + (f" conditions={s.get('conditions')}" if s.get("conditions") else ""))
    inv = obs.get("inventory") or {}
    eq = {k: v.get("defId") for k, v in (inv.get("equipment") or {}).items() if isinstance(v, dict)}
    bp = [f"{i.get('defId')}x{i.get('count', 1)}#{i.get('uid')}" for i in inv.get("backpack") or []]
    out.append(f"GEAR {eq} gold={inv.get('gold')} PACK {bp[:20]}")
    isl = obs.get("island") or {}
    if isl:
        n = isl.get("notches") or {}
        out.append(f"ISLAND onIsland={isl.get('onIsland')} ferry notches {n.get('have')}/{n.get('need')}"
                   f" ferryReady={isl.get('ferryReady')} (crossing is ONE WAY: see WORLD_FACTS)")
    m = obs.get("map") or {}
    if m.get("rows"):
        o = m.get("origin") or {}
        out.append(f"MAP origin {pos(o)} (@=you, #=wall, P=protection zone, %=damaging, letters=creatures)")
        out.extend("  |" + r + "|" for r in m["rows"])
    for c in (obs.get("creatures") or [])[:12]:
        extra = ""
        for k in ("threat", "level", "skull", "attacking"):
            if c.get(k) not in (None, False, "none"):
                extra += f" {k}={c.get(k)}"
        out.append(f"CREATURE {c.get('id')} {c.get('name')} [{c.get('kind')}] @ {pos(c.get('position'))}"
                   f" d={c.get('distance')} hp%={c.get('healthPercent')} los={c.get('lineOfSight')}"
                   f" reach={c.get('reachable')}{extra}")
    for g in (obs.get("ground") or [])[:6]:
        out.append(f"GROUND {g.get('defId') or g.get('name')} @ {pos(g.get('position'))} d={g.get('distance')}"
                   f" lootable={g.get('lootable')} rot={g.get('rot')}")
    out.extend(zones_summary(kill_zones()))
    if obs.get("dangerZones"):
        out.append(f"DANGER {json.dumps(obs['dangerZones'])[:300]}")
    if obs.get("cooldowns"):
        out.append(f"COOLDOWNS {obs['cooldowns']}")
    g = obs.get("guild") or {}
    if g:
        out.append(f"GUILD unlocked={g.get('unlocked')} renown={g.get('renown')} rank={g.get('rank')}")
    for e in (obs.get("events") or [])[-events_max:]:
        out.append("EVENT " + (e.get("text") or e.get("message") or json.dumps(e, separators=(',', ':')))[:300])
    for h in (obs.get("hints") or [])[:hints_max]:
        out.append("HINT " + str(h)[:700])
    return "\n".join(out)


def result_line(resp):
    r = (resp or {}).get("result") or {}
    if not r:
        return "RESULT " + json.dumps(resp)[:400]
    line = f"RESULT ok={r.get('ok')}"
    for k in ("reason", "message", "retryInTicks"):
        if r.get(k) is not None:
            line += f" {k}={r.get(k)}"
    if r.get("data"):
        line += " data=" + json.dumps(r["data"], separators=(',', ':'))[:600]
    return line


def status():
    o = obs_of(observe())
    s = o.get("self") or {}
    print(json.dumps({k: s.get(k) for k in ("name", "level", "experience", "health", "maxHealth",
                                            "hungry", "position")}))


# Temple P zones; home() walks to the nearest. Brecca first: the whole party is on the mainland
# since L10 and the Efidia temple is unreachable from there (every 240 s walk timed out, 11-23).
HOMES = [tuple(int(v) for v in h.split(",")) for h in
         os.environ.get("GR_HOME", "646,458,0;497,492,0").split(";") if h.strip()]
HOME = HOMES[0]


def home(secs):
    """End-of-window safety: there is no logout, the character lingers ~10 min after its
    last action. Walk it into the temple protection zone, where monsters cannot enter."""
    deadline = time.time() + secs
    s0 = (obs_of(observe()).get("self") or {}); p0 = s0.get("position") or {}
    HOME = min(HOMES, key=lambda h: abs(p0.get("x", 0)-h[0]) + abs(p0.get("y", 0)-h[1])
               + (0 if p0.get("z", 0) == h[2] else 10**6))
    target = {"x": HOME[0], "y": HOME[1], "z": HOME[2]}
    sent = 0
    while time.time() < deadline:
        s = (obs_of(observe()).get("self") or {})
        p = s.get("position") or {}
        if not p:
            print("HOME offline/unknown"); return 1
        if p.get("z") == HOME[2] and abs(p.get("x", 0) - HOME[0]) <= 2 and abs(p.get("y", 0) - HOME[1]) <= 2:
            print(f"HOME ok @ {pos(p)}"); return 0
        if sent == 0 or not s.get("busy"):   # walk stopped early (blocked, attacked): re-issue
            act({"type": "walk_to", "target": target, "stopDistance": 1, "avoidCreatures": True})
            sent += 1
        time.sleep(4)
    print(f"HOME timeout @ {pos(p)} after {sent} walk_to"); return 1


CORPSE = re.compile(r"[Ll]oot is in the corpse at (\d+),\s*(\d+)")


def hunt(secs, only, keep, retreat_pct):
    """Bounded fight loop. Stops early on: low HP, death, nothing to fight,
    full capacity. Prints a summary the LLM can act on."""
    end = time.time() + secs
    kills, xp0, log, stop_reason = 0, None, [], "time up"
    starving = False
    start = None
    banned, guard = set(), ""
    last_target_pick = 0
    obs = obs_of(observe())
    while time.time() < end:
        s = obs.get("self") or {}
        if not s:
            stop_reason = "no observation (session gone? run enter)"
            break
        if xp0 is None:
            xp0 = s.get("experience", 0)
            start = s.get("position")
            # Island Grace ends at L10: a death then costs ~10% xp, so leave earlier.
            if (s.get("level") or 0) >= 10:
                retreat_pct = max(retreat_pct or 0, 50)
            elif retreat_pct is None:
                retreat_pct = 35
            # Death-loop floor (2026-11-09): W46 had 3-4 deaths in 2h to the same species
            # at the same spot. The killer is off-limits for 60 min; 2+ deaths in 2h = 65%.
            banned = {k for _, k in recent_deaths(3600)}
            if len(recent_deaths(7200)) >= 2:
                retreat_pct = max(retreat_pct, 65)
            zn = in_zone(start, kill_zones())
            if zn:
                stop_reason = "REFUSED: you are inside a kill zone. " + zone_text(zn) + " Walk out first."
                break
            if banned:
                guard = ("death-loop guard: not attacking %s for 60 min after a death; "
                           "retreat %d%%" % (", ".join(sorted(banned)), retreat_pct))
        evs = [(e.get("text") or e.get("message") or "") for e in obs.get("events") or []]
        for t in evs:
            if "defeated" in t:
                kills += 1
                log.append(t[:160])
            if "You were killed" in t or "You wake at" in t:
                stop_reason = "DIED: " + t[:200]
                end = 0
        if end == 0:
            break
        hp, mhp = s.get("health", 0), max(1, s.get("maxHealth", 1))
        z = (s.get("position") or {}).get("z")
        # chase can drag a fight into a closed box: stop and walk back out
        zn = in_zone(s.get("position"), kill_zones())
        if zn:
            act({"type": "stop", "what": "attack"})
            if start and not in_zone(start, [zn]):
                act({"type": "walk_to", "target": start, "avoidCreatures": True})
                time.sleep(3)
                obs = obs_of(observe()) or obs
            stop_reason = "LEFT KILL ZONE (chase pulled you in). " + zone_text(zn)
            break
        # 1. corpses first (they belong to us for 2 minutes)
        looted = False
        for t in evs:
            m = CORPSE.search(t)
            if m:
                p = {"x": int(m.group(1)), "y": int(m.group(2)), "z": z}
                sp = s.get("position") or {}
                if max(abs(sp.get("x", 0) - p["x"]), abs(sp.get("y", 0) - p["y"])) > 1:
                    act({"type": "walk_to", "target": p, "stopDistance": 1})
                    time.sleep(2.5)
                r = act({"type": "loot", "position": p})
                log.append("loot " + pos(p) + ": " + str(((r or {}).get("result") or {}).get("message", ""))[:120])
                obs = obs_of(r) or obs
                looted = True
        if looted:
            continue
        # 2. eat
        if (s.get("hungry") or (s.get("fedSeconds") or 0) < 60):
            f = food_in(obs)
            if f:
                r = act({"type": "use_item", "item": f})
                if ((r or {}).get("result") or {}).get("ok"):
                    log.append("ate " + f)
                obs = obs_of(r) or obs
                time.sleep(1)
                continue
            starving = True
        # 3. retreat
        if hp * 100 < retreat_pct * mhp:
            act({"type": "stop", "what": "attack"})
            stop_reason = f"LOW HP {hp}/{mhp} — retreat now (walk away / heal / temple)"
            # walk back to where the hunt began (known reachable) in code: a slow model
            # hand-pathing out of a swarm is how characters die
            sp = s.get("position") or {}
            if start and sp.get("z") == start.get("z") and max(
                    abs(sp.get("x", 0) - start.get("x", 0)), abs(sp.get("y", 0) - start.get("y", 0))) > 1:
                ok = False
                for avoid in (True, False):   # boxed in, avoidance may find no path
                    r = act({"type": "walk_to", "target": start, "avoidCreatures": avoid})
                    ok = ((r or {}).get("result") or {}).get("ok")
                    if ok:
                        break
                time.sleep(3)
                obs = obs_of(observe()) or obs
                stop_reason += f"; auto-retreating to hunt start {pos(start)} (ok={ok})"
            break
        if (s.get("capacity") or 999) < 15:
            stop_reason = "backpack nearly full — go sell"
            break
        # 4. keep fighting / pick a target
        busy = s.get("busy") or {}
        if not busy.get("attacking") and time.time() - last_target_pick > 1.5:
            mons = [c for c in obs.get("creatures") or []
                    if c.get("kind") == "monster" and c.get("reachable") is not False
                    and (not only or any(o in str(c.get("name", "")).lower() for o in only))
                    and str(c.get("name", "")).lower() not in banned]
            if not mons:
                stop_reason = "no suitable monster in view — move to another spot"
                if banned:
                    stop_reason += " (you died here recently: hunt somewhere weaker)"
                break
            tgt = min(mons, key=lambda c: c.get("distance", 99))
            a = {"type": "attack", "targetId": tgt["id"], "stance": "balanced", "chase": True}
            if keep:
                a["keepDistance"] = keep
            r = act(a)
            last_target_pick = time.time()
            res = (r or {}).get("result") or {}
            log.append(f"attack {tgt.get('name')} {tgt['id']}: ok={res.get('ok')} {res.get('reason') or ''}")
            obs = obs_of(r) or obs
            time.sleep(1.5)
            continue
        time.sleep(1.5)
        obs = obs_of(observe()) or obs
    s = obs.get("self") or {}
    print(f"HUNT END: {stop_reason}. kills={kills} xp {xp0} -> {s.get('experience')}")
    if guard:
        print("  " + guard)
    if starving:
        print("  NO FOOD in pack while hungry (no regeneration): go to town, buy 15+ bread and eat until full before hunting again")
    for l in log[-15:]:
        print("  " + l)
    print(compact(obs, events_max=6, hints_max=2))


def main(argv):
    if not TOKEN:
        print("GR_TOKEN not set")
        return 2
    if not argv:
        print(__doc__)
        return 0
    cmd = argv[0]
    if cmd == "look":
        print(compact(obs_of(observe())))
    elif cmd == "act":
        try:
            a = json.loads(argv[1])
        except Exception as e:
            print(f"bad action json: {e}")
            return 2
        if "action" in a and isinstance(a["action"], dict):
            a = a["action"]
        zn = in_zone(a.get("target"), kill_zones()) if a.get("type") == "walk_to" else None
        if zn:
            print("REFUSED walk_to " + pos(a.get("target")) + ": " + zone_text(zn))
            return 3
        r = act(a)
        print(result_line(r))
        print(compact(obs_of(r)))
    elif cmd == "hunt":
        secs, only, keep, retreat = 90, [], 0, None
        rest = argv[1:]
        i = 0
        while i < len(rest):
            if rest[i] == "--only":
                only = [x.strip().lower().replace("_", " ") for x in rest[i + 1].split(",") if x.strip()]; i += 2
            elif rest[i] == "--keep":
                keep = int(rest[i + 1]); i += 2
            elif rest[i] == "--retreat":
                retreat = int(rest[i + 1]); i += 2
            else:
                secs = min(150, int(rest[i])); i += 1
        hunt(secs, only, keep, retreat)
    elif cmd == "knowledge":
        print(json.dumps(call("GET", "/v1/knowledge"), separators=(',', ':'))[:6000])
    elif cmd == "guild":
        print(json.dumps(call("GET", "/v1/guild"), separators=(',', ':'))[:4000])
    elif cmd == "enter":
        r = call("POST", "/v1/enter", {"characterId": argv[1]})
        print(("ENTER error " + json.dumps(r)[:400]) if r.get("httpError") else compact(obs_of(r)))
    elif cmd == "status":
        status()
    elif cmd == "home":
        return home(int(argv[1]) if len(argv) > 1 else 240)
    elif cmd == "feedback":
        a = json.loads(argv[1])
        print(json.dumps(call("POST", "/v1/feedback", {"answers": a.get("answers", a)}))[:800])
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
