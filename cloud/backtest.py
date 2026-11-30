"""
NURI · backtest.py — prueba el análisis contra partidos YA JUGADOS de esta temporada.
=====================================================================================
Para cada partido terminado reconstruye lo que NURI sabía ANTES del partido (goles/puntos a favor y en
contra de la temporada y los últimos 5, sólo con partidos previos), calcula la probabilidad con el modelo
viejo y con el nuevo, y la compara con el momio de cierre de DraftKings (vía ESPN).

Mide:
  · Qué tan bien predice cada uno (Brier / log-loss): mercado vs modelo viejo vs modelo nuevo vs mezclas.
  · Qué habría pasado con la regla vieja de picks y con las reglas nuevas (aciertos, unidades).
Escribe _out/probe.json (sólo datos deportivos públicos, nada del usuario).
"""
from __future__ import annotations

import asyncio
import json
import math
import sys
import time
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
import model as M  # noqa: E402
from mx_feeds import parse_espn_odds  # noqa: E402

OUT = ROOT / "_out"
OUT.mkdir(exist_ok=True)
SITE = "https://site.api.espn.com/apis/site/v2/sports"
CORE = "https://sports.core.api.espn.com/v2/sports"
UA = {"User-Agent": "Mozilla/5.0 (NURI backtest)"}
TODAY = date.today()

LEAGUES = [  # (ruta ESPN, código, familia del modelo, inicio de temporada)
    ("soccer", "eng.1", "football", date(2026, 8, 10)), ("soccer", "eng.2", "football", date(2026, 8, 5)),
    ("soccer", "esp.1", "football", date(2026, 8, 10)), ("soccer", "ita.1", "football", date(2026, 8, 18)),
    ("soccer", "ger.1", "football", date(2026, 8, 20)), ("soccer", "fra.1", "football", date(2026, 8, 10)),
    ("soccer", "ned.1", "football", date(2026, 8, 5)), ("soccer", "por.1", "football", date(2026, 8, 5)),
    ("soccer", "sco.1", "football", date(2026, 7, 28)), ("soccer", "mex.1", "football", date(2026, 7, 10)),
    ("soccer", "usa.1", "football", date(2026, 3, 1)), ("soccer", "bel.1", "football", date(2026, 7, 20)),
    ("hockey", "nhl", "hockey", date(2026, 10, 5)),
    ("basketball", "nba", "basketball", date(2026, 10, 18)),
    ("football", "nfl", "americanfootball", date(2026, 9, 5)),
]
MIN_GP = 4


DEBUG: dict = {}


async def _get(client, url, params, lg):
    for _ in range(3):
        try:
            r = await client.get(url, params=params)
            DEBUG.setdefault(lg, []).append(r.status_code)
            if r.status_code == 200:
                return r.json()
            if r.status_code in (400, 404):
                return None
        except Exception as exc:
            DEBUG.setdefault(lg, []).append(f"{type(exc).__name__}: {exc}"[:120])
        await asyncio.sleep(1.5)
    return None


SEM = asyncio.Semaphore(16)


async def fetch_league(client, path, lg, start):
    """Partidos de la temporada, día por día (ESPN no acepta rangos de fechas aquí)."""
    url = f"{SITE}/{path}/{lg}/scoreboard"
    days = [start + timedelta(days=i) for i in range((TODAY - start).days + 1)]

    async def one(d):
        async with SEM:
            return await _get(client, url, {"dates": f"{d:%Y%m%d}"}, lg)
    evs: dict = {}
    for js in await asyncio.gather(*(one(d) for d in days)):
        for ev in (js or {}).get("events") or []:
            evs[ev["id"]] = ev
    return list(evs.values())


async def fetch_odds(client, path, lg, eid):
    """Momio previo del partido ya jugado: API 'core' de ESPN (DraftKings) y, si no, el pickcenter del resumen."""
    async with SEM:
        js = await _get(client, f"{CORE}/{path}/leagues/{lg}/events/{eid}/competitions/{eid}/odds", None, lg + "#odds")
    items = [x for x in (js or {}).get("items") or [] if isinstance(x, dict)]
    items.sort(key=lambda x: 0 if "draft" in str((x.get("provider") or {}).get("name", "")).lower() else 1)
    if items:
        o = parse_espn_odds({"odds": items[:1]})
        if o:
            return o, items[0]
    async with SEM:
        js = await _get(client, f"{SITE}/{path}/{lg}/summary", {"event": eid}, lg + "#sum")
    pc = [x for x in (js or {}).get("pickcenter") or [] if isinstance(x, dict)]
    if pc:
        return parse_espn_odds({"odds": pc[:1]}), pc[0]
    return None, (items[0] if items else None)


def parse(ev):
    try:
        comp = ev["competitions"][0]
        if not ((comp.get("status") or ev.get("status") or {}).get("type") or {}).get("completed"):
            return None
        cs = comp["competitors"]
        h = next(c for c in cs if c.get("homeAway") == "home")
        a = next(c for c in cs if c.get("homeAway") == "away")
        sh, sa = float(h.get("score")), float(a.get("score"))
        per = (((comp.get("status") or {}).get("period")) or 0)
        return {"id": ev["id"], "ts": ev.get("date"), "h": h["team"]["id"], "a": a["team"]["id"],
                "hn": h["team"].get("displayName"), "an": a["team"].get("displayName"),
                "sh": sh, "sa": sa, "odds": parse_espn_odds(comp), "period": per,
                "neutral": bool(comp.get("neutralSite"))}
    except Exception:
        return None


def devig(d: dict) -> dict:
    inv = {k: 1 / v for k, v in d.items() if v and v > 1}
    s = sum(inv.values())
    return {k: v / s for k, v in inv.items()} if s else {}


# ---------------------------------------------------------------- modelo NUEVO (candidato)
def pois(k, lam):
    return math.exp(-lam) * lam ** k / math.factorial(k)


def grid_dc(lh, la, rho=-0.08):
    g = [[pois(i, lh) * pois(j, la) for j in range(11)] for i in range(11)]
    # corrección Dixon-Coles para marcadores bajos (el Poisson puro subestima empates 0-0 y 1-1)
    g[0][0] *= max(0.0, 1 - lh * la * rho)
    g[0][1] *= max(0.0, 1 + lh * rho)
    g[1][0] *= max(0.0, 1 + la * rho)
    g[1][1] *= max(0.0, 1 - rho)
    s = sum(map(sum, g))
    return [[x / s for x in row] for row in g]


def new_goals(hs, as_, lgH, lgA, fam, form_w=0.25, prior_n=5.0):
    """Ataque × defensa relativos a la liga, ventaja de local real de la liga, encogido a la media con pocos datos."""
    L = (lgH + lgA) / 2

    def rate(st, k):   # tasa encogida hacia la media de la liga
        n = st["n"]
        season = (st[k] * n + prior_n * L) / (n + prior_n)
        f = st["f5_" + k]
        return (1 - form_w) * season + form_w * f if f is not None else season
    att_h, def_h = rate(hs, "gf") / L, rate(hs, "ga") / L
    att_a, def_a = rate(as_, "gf") / L, rate(as_, "ga") / L
    lh, la = max(0.12, lgH * att_h * def_a), max(0.12, lgA * att_a * def_h)
    g = grid_dc(lh, la) if fam == "football" else [[pois(i, lh) * pois(j, la) for j in range(13)] for i in range(13)]
    n = len(g)
    ph = sum(g[i][j] for i in range(n) for j in range(n) if i > j)
    pd = sum(g[i][i] for i in range(n))
    pa = 1 - ph - pd
    if fam == "hockey":
        ph, pa, pd = ph + pd * 0.5, pa + pd * 0.5, 0.0

    def total(line):
        return sum(g[i][j] for i in range(n) for j in range(n) if i + j > line)

    def total_push(line):
        return sum(g[i][j] for i in range(n) for j in range(n) if i + j == line)

    def spread(line, side):
        s = 1 if side == "home" else -1
        return sum(g[i][j] for i in range(n) for j in range(n) if s * (i - j) + line > 0)
    ml = {"home": ph, "draw": pd, "away": pa} if fam == "football" else {"home": ph, "away": pa}
    return {"ml": ml, "total": total, "total_push": total_push, "spread": spread}


def new_points(hs, as_, lgH, lgA, fam, form_w=0.25, prior_n=6.0):
    L = (lgH + lgA) / 2
    hfa = lgH - lgA

    def rate(st, k):
        n = st["n"]
        season = (st[k] * n + prior_n * L) / (n + prior_n)
        f = st["f5_" + k]
        return (1 - form_w) * season + form_w * f if f is not None else season
    h_off, h_def = rate(hs, "gf") - L, rate(hs, "ga") - L
    a_off, a_def = rate(as_, "gf") - L, rate(as_, "ga") - L
    ph_pts = L + h_off + a_def + hfa / 2
    pa_pts = L + a_off + h_def - hfa / 2
    margin, tot = ph_pts - pa_pts, ph_pts + pa_pts
    sdm = {"basketball": 12.5, "americanfootball": 13.5}[fam]
    sdt = {"basketball": 17.5, "americanfootball": 13.5}[fam]
    p_home = M.phi(margin / sdm)
    return {"ml": {"home": p_home, "away": 1 - p_home},
            "total": lambda line: 1 - M.phi((line - tot) / sdt),
            "total_push": lambda line: 0.0,
            "spread": lambda line, side: M.phi(((margin if side == "home" else -margin) + line) / sdm)}


# ---------------------------------------------------------------- reconstrucción "antes del partido"
def _ts(x):
    from datetime import datetime
    try:
        return datetime.fromisoformat(str(x).replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


class Situ:
    """Lo que un analista mira además de los promedios: descanso, rachas, local/visita, récord, serie entre ellos."""
    def __init__(self):
        self.t = defaultdict(lambda: {"last_ts": None, "res": [], "home": [], "road": []})
        self.h2h = defaultdict(list)

    def feats(self, g):
        ts = _ts(g["ts"])
        out = {}
        for side, tid in (("h", g["h"]), ("a", g["a"])):
            x = self.t[tid]
            out[f"rest_{side}"] = round((ts - x["last_ts"]) / 86400, 2) if ts and x["last_ts"] else None
            r5 = x["res"][-5:]
            out[f"w5_{side}"] = sum(1 for w, _ in r5 if w > 0) if len(r5) == 5 else None
            out[f"m5_{side}"] = round(sum(m for _, m in r5) / 5, 2) if len(r5) == 5 else None
            out[f"wp_{side}"] = round(sum(1 for w, _ in x["res"] if w > 0) / len(x["res"]), 3) if x["res"] else None
            sp = x["home"] if side == "h" else x["road"]
            out[f"sp_{side}"] = round(sum(1 for w in sp if w > 0) / len(sp), 3) if len(sp) >= 3 else None
            out[f"n_{side}"] = len(x["res"])
        hh = self.h2h[tuple(sorted((g["h"], g["a"])))]
        out["h2h"] = sum(1 if w == g["h"] else -1 if w == g["a"] else 0 for w in hh)
        return out

    def add(self, g):
        ts = _ts(g["ts"])
        m = g["sh"] - g["sa"]
        for tid, mm, key in ((g["h"], m, "home"), (g["a"], -m, "road")):
            x = self.t[tid]
            x["last_ts"] = ts
            x["res"].append((1 if mm > 0 else -1 if mm < 0 else 0, mm))
            x[key].append(1 if mm > 0 else -1 if mm < 0 else 0)
        self.h2h[tuple(sorted((g["h"], g["a"])))].append(g["h"] if m > 0 else g["a"] if m < 0 else None)


class Table:
    def __init__(self):
        self.t = defaultdict(lambda: {"n": 0, "gf_sum": 0.0, "ga_sum": 0.0, "last": []})
        self.lg_h, self.lg_a, self.lg_n = 0.0, 0.0, 0

    def stats(self, tid):
        x = self.t[tid]
        n = x["n"]
        if n == 0:
            return None
        l5 = x["last"][-5:]
        return {"n": n, "gf": x["gf_sum"] / n, "ga": x["ga_sum"] / n,
                "f5_gf": sum(o for o, _ in l5) / len(l5) if len(l5) >= 3 else None,
                "f5_ga": sum(p for _, p in l5) / len(l5) if len(l5) >= 3 else None,
                "form": [{"own": o, "opp": p} for o, p in reversed(l5)]}

    def add(self, g):
        for tid, own, opp in ((g["h"], g["sh"], g["sa"]), (g["a"], g["sa"], g["sh"])):
            x = self.t[tid]
            x["n"] += 1
            x["gf_sum"] += own
            x["ga_sum"] += opp
            x["last"].append((own, opp))
        self.lg_h += g["sh"]
        self.lg_a += g["sa"]
        self.lg_n += 1


FALLBACK = {"football": (1.45, 1.15), "hockey": (3.1, 2.9), "basketball": (116.0, 113.5),
            "americanfootball": (23.5, 21.5)}


def old_probs(hs, as_, fam):
    d = {"home": {"form": hs["form"]}, "away": {"form": as_["form"]}}
    fa = {"home": (hs["gf"], hs["ga"]), "away": (as_["gf"], as_["ga"])}
    return M.team_probs(d, fam, lambda dd, side, f: fa[side])


def candidates(g, fam, models):
    """Todas las apuestas posibles del partido con: momio DK, p del mercado y p de cada modelo, y si pegó."""
    o = g["odds"] or {}
    out = []
    ml = (o.get("ml") or {}).get("close")
    sh, sa = g["sh"], g["sa"]
    reg = sh, sa
    if ml and ("home" in ml and "away" in ml):
        pm = devig(ml)
        for sel in ml:
            if fam == "football":
                won = 1.0 if (sel == "home" and sh > sa) or (sel == "away" and sa > sh) or (sel == "draw" and sh == sa) else 0.0
            else:
                won = 1.0 if (sel == "home" and sh > sa) or (sel == "away" and sa > sh) else 0.0
            ps = {k: (m["ml"].get(sel) if m else None) for k, m in models.items()}
            out.append({"mt": "1x2" if fam == "football" else "ml", "sel": sel, "odds": ml[sel], "pm": pm.get(sel),
                        "ps": ps, "won": won})
        if fam == "football" and "draw" in ml:   # doble oportunidad derivada
            for sel, ks in (("1x", ("home", "draw")), ("x2", ("draw", "away"))):
                p_dc = sum(pm.get(k, 0) for k in ks)
                odds_dc = 0.95 / p_dc if p_dc else None    # precio típico de casa con su margen
                won = 1.0 if (sel == "1x" and sh >= sa) or (sel == "x2" and sa >= sh) else 0.0
                ps = {k: (sum(m["ml"].get(x, 0) for x in ks) if m else None) for k, m in models.items()}
                out.append({"mt": "dc", "sel": sel, "odds": round(odds_dc, 2), "pm": p_dc, "ps": ps, "won": won})
    tot = (o.get("total") or {}).get("close")
    if tot and tot.get("line"):
        L = float(tot["line"])
        pm = devig({"over": tot["over"], "under": tot["under"]})
        T = sh + sa
        for sel in ("over", "under"):
            if T == L:
                won = None
            else:
                won = 1.0 if (T > L) == (sel == "over") else 0.0
            ps = {}
            for k, m in models.items():
                if not m:
                    ps[k] = None
                    continue
                po = m["total"](L)
                if k != "old" and "total_push" in m:
                    pp = m["total_push"](L)
                    po = po / (1 - pp) if pp < 1 else po
                ps[k] = po if sel == "over" else 1 - po
            out.append({"mt": "total", "sel": sel, "odds": tot[sel], "pm": pm.get(sel), "ps": ps, "won": won, "line": L})
    spr = (o.get("spread") or {}).get("close")
    if spr and spr.get("line") is not None:
        L = float(spr["line"])         # hándicap del local
        pm = devig({"home": spr["home"], "away": spr["away"]})
        for sel in ("home", "away"):
            line = L if sel == "home" else -L
            diff = (sh - sa) if sel == "home" else (sa - sh)
            if diff + line == 0:
                won = None
            else:
                won = 1.0 if diff + line > 0 else 0.0
            ps = {k: (m["spread"](line, sel) if m else None) for k, m in models.items()}
            out.append({"mt": "spread", "sel": sel, "odds": spr[sel], "pm": pm.get(sel), "ps": ps, "won": won, "line": line})
    return [c for c in out if c["pm"] and c["odds"] and c["odds"] > 1.01]


# ---------------------------------------------------------------- métricas
def brier_ll(rows, key):
    b = ll = 0.0
    n = 0
    for r in rows:
        p = r["pm"] if key == "pm" else r["ps"].get(key) if not key.startswith("mix") else r["mix"].get(key)
        if p is None or r["won"] is None:
            continue
        p = min(max(p, 0.01), 0.99)
        b += (p - r["won"]) ** 2
        ll += -(r["won"] * math.log(p) + (1 - r["won"]) * math.log(1 - p))
        n += 1
    return {"n": n, "brier": round(b / n, 5) if n else None, "ll": round(ll / n, 5) if n else None}


def sim(rows, rule):
    """Aplica una regla de selección (una apuesta por partido, la mejor según la regla)."""
    best = {}
    for r in rows:
        if r["won"] is None:
            continue
        res = rule(r)
        if not res:
            continue
        p, score = res
        k = r["gid"]
        if k not in best or score > best[k][1]:
            best[k] = (r, score, p)
    n = len(best)
    won = sum(x[0]["won"] for x in best.values())
    units = sum((x[0]["odds"] - 1) if x[0]["won"] else -1 for x in best.values())
    exp = sum(x[2] for x in best.values())
    odds = sum(x[0]["odds"] for x in best.values()) / n if n else None
    return {"n": n, "hit": round(won / n, 3) if n else None, "exp": round(exp / n, 3) if n else None,
            "units": round(units, 1), "roi": round(units / n, 3) if n else None,
            "avg_odds": round(odds, 2) if odds else None}


def rule_old(r, W=0.65, edge=0.05):
    pmod = r["ps"].get("old")
    if pmod is None or abs(pmod - r["pm"]) > 0.15 or not (1.20 <= r["odds"] <= 4.5):
        return None
    p = W * pmod + (1 - W) * r["pm"]
    ev = p * r["odds"] - 1
    need = edge if r["odds"] >= 1.40 else (0.02 if p >= 0.78 else None)
    if need is None or ev < need or pmod * r["odds"] - 1 < need or p < 0.30:
        return None
    return p, 46 + min(14, ev * 80) + (p - 0.5) * 50


def make_rule(model, k, pm_min, gap, p_min, ev_min, odds_lo=1.15, odds_hi=1.90):
    def rule(r):
        pmod = r["ps"].get(model)
        pm = r["pm"]
        if pmod is None or not (odds_lo <= r["odds"] <= odds_hi) or pm < pm_min:
            return None
        if pmod - pm < gap or pmod - pm > 0.15:
            return None
        p = pm + k * (pmod - pm)
        if p < p_min or p * r["odds"] - 1 < ev_min:
            return None
        return p, p
    return rule


async def main():
    t0 = time.time()
    out = {"ts": time.time(), "leagues": {}, "sample_odds": {}}
    allrows = defaultdict(list)
    async with httpx.AsyncClient(timeout=25, headers=UA, follow_redirects=True,
                                 limits=httpx.Limits(max_connections=20)) as client:
        async def one(L):
            return L, await fetch_league(client, L[0], L[1], L[3])
        res = await asyncio.gather(*(one(L) for L in LEAGUES))
        # momios sólo de los partidos que se pueden evaluar (los dos equipos con MIN_GP partidos previos)
        need = []
        for (path, lg, fam, _), evs in res:
            games = sorted(filter(None, (parse(e) for e in evs)), key=lambda g: g["ts"])
            cnt: dict = defaultdict(int)
            for g in games:
                if cnt[g["h"]] >= MIN_GP and cnt[g["a"]] >= MIN_GP and not g["odds"]:
                    need.append((path, lg, fam, g))
                cnt[g["h"]] += 1
                cnt[g["a"]] += 1
        got = await asyncio.gather(*(fetch_odds(client, p_, l_, g["id"]) for p_, l_, f_, g in need))
    odds_of = {}
    for (p_, l_, f_, g), (o, raw) in zip(need, got):
        odds_of[g["id"]] = o
        if raw and f_ not in out["sample_odds"]:
            out["sample_odds"][f_] = raw
    for (path, lg, fam, _), evs in res:
        games = sorted(filter(None, (parse(e) for e in evs)), key=lambda g: g["ts"])
        for g in games:
            if not g["odds"]:
                g["odds"] = odds_of.get(g["id"])
        out.setdefault("raw_counts", {})[lg] = len(evs)
        with_odds = sum(1 for g in games if g["odds"])
        tb = Table()
        su = Situ()
        rows = []
        for g in games:
            ft = su.feats(g)
            mlc = ((g["odds"] or {}).get("ml") or {}).get("close")
            if mlc and "home" in mlc and "away" in mlc and ft["n_h"] >= MIN_GP and ft["n_a"] >= MIN_GP:
                pmv = devig(mlc)
                out.setdefault("situ", []).append([fam, lg, g["id"], ft, {k: mlc[k] for k in mlc},
                                                   {k: round(v, 4) for k, v in pmv.items()},
                                                   "home" if g["sh"] > g["sa"] else "away" if g["sa"] > g["sh"] else "draw"])
            su.add(g)
            hs, as_ = tb.stats(g["h"]), tb.stats(g["a"])
            if g["odds"] and hs and as_ and hs["n"] >= MIN_GP and as_["n"] >= MIN_GP and tb.lg_n >= 20:
                lgH, lgA = tb.lg_h / tb.lg_n, tb.lg_a / tb.lg_n
                if g["neutral"]:
                    lgH = lgA = (lgH + lgA) / 2
                try:
                    mo = old_probs(hs, as_, fam)
                except Exception:
                    mo = None
                if fam in ("football", "hockey"):
                    mn = new_goals(hs, as_, lgH, lgA, fam)
                    mn2 = new_goals(hs, as_, lgH, lgA, fam, form_w=0.0, prior_n=8.0)
                else:
                    mn = new_points(hs, as_, lgH, lgA, fam)
                    mn2 = new_points(hs, as_, lgH, lgA, fam, form_w=0.0, prior_n=10.0)
                for c in candidates(g, fam, {"old": mo, "new": mn, "new2": mn2}):
                    c["gid"], c["lg"], c["fam"] = g["id"], lg, fam
                    rows.append(c)
            tb.add(g)
        allrows[fam].extend(rows)
        out["leagues"][lg] = {"games": len(games), "with_odds": with_odds, "rows": len(rows),
                              "lgH": round(tb.lg_h / tb.lg_n, 3) if tb.lg_n else None,
                              "lgA": round(tb.lg_a / tb.lg_n, 3) if tb.lg_n else None}
    fams = {}
    for fam, rows in allrows.items():
        for r in rows:
            r["mix"] = {}
            for mname in ("old", "new", "new2"):
                for k in (0.2, 0.35, 0.5, 0.65):
                    pmod = r["ps"].get(mname)
                    r["mix"][f"mix_{mname}_{k}"] = None if pmod is None else r["pm"] + k * (pmod - r["pm"])
        f: dict = {"n_rows": len(rows), "acc": {}, "sim": {}}
        for mt in sorted({r["mt"] for r in rows}):
            sub = [r for r in rows if r["mt"] == mt]
            f["acc"][mt] = {key: brier_ll(sub, key) for key in
                            ["pm", "old", "new", "new2"] + [f"mix_{m}_{k}" for m in ("old", "new", "new2") for k in (0.2, 0.35, 0.5, 0.65)]}
        f["sim"]["OLD_rule"] = sim(rows, rule_old)
        f["sim"]["market_only_pm>=.65_ev>=-.03"] = sim(rows, lambda r: (r["pm"], r["pm"]) if r["pm"] >= 0.65 and 1.15 <= r["odds"] <= 1.9 and r["pm"] * r["odds"] - 1 >= -0.03 else None)
        for model in ("old", "new", "new2"):
            for k in (0.3, 0.5):
                for pm_min in (0.55, 0.60, 0.65):
                    for gap in (0.0, 0.03, 0.06):
                        for ev_min in (-0.03, 0.0):
                            name = f"{model}|k{k}|pm{pm_min}|gap{gap}|ev{ev_min}"
                            f["sim"][name] = sim(rows, make_rule(model, k, pm_min, gap, 0.62, ev_min))
        # ¿el visto bueno del modelo agrega algo? Resultados probables (mercado ≥ 55 %), por acuerdo del modelo
        agree = {}
        for model in ("old", "new", "new2"):
            for mt in sorted({r["mt"] for r in rows}) + ["ALL"]:
                bk = defaultdict(lambda: [0, 0.0, 0.0, 0.0])
                for r in rows:
                    if r["won"] is None or (mt != "ALL" and r["mt"] != mt):
                        continue
                    pmod = r["ps"].get(model)
                    if pmod is None or r["pm"] < 0.55 or not (1.15 <= r["odds"] <= 1.9):
                        continue
                    dlt = pmod - r["pm"]
                    b = "<-.03" if dlt < -0.03 else "±.03" if dlt < 0.03 else ".03-.08" if dlt < 0.08 else ">.08"
                    x = bk[b]
                    x[0] += 1
                    x[1] += r["pm"]
                    x[2] += r["won"]
                    x[3] += (r["odds"] - 1) if r["won"] else -1
                agree[f"{model}|{mt}"] = {b: {"n": v[0], "pm": round(v[1] / v[0], 3), "hit": round(v[2] / v[0], 3),
                                              "roi": round(v[3] / v[0], 3)} for b, v in bk.items() if v[0]}
        f["agree"] = agree
        # calibración por tramos del mercado y del modelo nuevo
        cal = {}
        for key in ("pm", "new", "old"):
            bins = defaultdict(lambda: [0, 0.0, 0.0])
            for r in rows:
                p = r["pm"] if key == "pm" else r["ps"].get(key)
                if p is None or r["won"] is None:
                    continue
                b = min(9, int(p * 10))
                bins[b][0] += 1
                bins[b][1] += p
                bins[b][2] += r["won"]
            cal[key] = {f"{b/10:.1f}": [v[0], round(v[1] / v[0], 3), round(v[2] / v[0], 3)] for b, v in sorted(bins.items())}
        f["cal"] = cal
        fams[fam] = f
    out["fams"] = fams
    out["rows"] = [[r["fam"], r["lg"], r["mt"], r["sel"], r["gid"], r["odds"], round(r["pm"], 4),
                    None if r["ps"].get("old") is None else round(r["ps"]["old"], 4),
                    None if r["ps"].get("new2") is None else round(r["ps"]["new2"], 4), r["won"], r.get("line")]
                   for rows in allrows.values() for r in rows]
    out["debug"] = {k: {"n": len(v), "first": v[:4], "codes": {c: list(map(str, v)).count(c) for c in set(map(str, v))}}
                    for k, v in DEBUG.items()}
    out["secs"] = round(time.time() - t0, 1)
    (OUT / "probe.json").write_text(json.dumps(out, ensure_ascii=False, default=str))
    print(f"[backtest] listo en {out['secs']} s · " + ", ".join(f"{k}:{v['rows']}" for k, v in out["leagues"].items()))
    import base64, gzip
    blob = base64.b64encode(gzip.compress(json.dumps(out, default=str).encode(), 9)).decode()
    for i in range(0, len(blob), 8000):
        print(f"BT|{i // 8000:03d}|{blob[i:i + 8000]}")


if __name__ == "__main__":
    asyncio.run(main())
