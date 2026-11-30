"""
NURI · sure_picks.py — PICKS DE ANÁLISIS (tier "S"), versión 6
=============================================================
Lo que enseñaron los primeros 57 picks (20.5 aciertos de 57) y la prueba con ~3 000 partidos ya jugados de
esta temporada (fútbol de 12 ligas, NHL, NBA, NFL, contra el momio de cierre de DraftKings):
  · La probabilidad del mercado (sin la comisión) está bien calibrada: lo que paga como 70 % pasa ~70 %.
  · El modelo de promedios de NURI NO le gana al mercado: mezclarlo siempre empeora la predicción.
  · La regla vieja ("NURI ve más que el casino") perdía: 43 % de aciertos y −10 % en fútbol, −17 % en NHL.
    Escogía justo los partidos donde el modelo más se equivocaba.

Regla nueva: resultados PROBABLES a buen precio. El análisis ya no lleva la contraria, sólo vigila.
  · El mercado (sin comisión) ya lo ve probable: ≥ PM_MIN (62 %).
  · El análisis de NURI no puede estar muy en desacuerdo (VETO): si difiere más de 8 puntos, casi siempre
    falta algo (una baja, una rotación) y no hay pick. Mueve la probabilidad sólo un poco (K).
  · Buen precio: que el momio no cobre más comisión de la normal (EV_MIN). Los de mejor precio van primero.
  · Momio 1.15–1.90; abajo de 1.40 sólo si la probabilidad es 78 % o más (modo 80 %).
  · Niveles por probabilidad: Media 62 %+, Alta 70 %+, LOCK 80 %+. Ya no hay "Baja".
En la prueba: 216 picks, 71.8 % de aciertos y +2.8 % por unidad (la regla vieja: 43 % y −10 %).
No tienen que ser favoritos: un hándicap, una doble oportunidad, un "menos de" o un prop cuentan igual.
"""
from __future__ import annotations

import model as M

MIN_ODDS, MAX_ODDS = 1.15, 1.90
SAFE_ODDS, SAFE_P = 1.40, 0.78    # abajo de 1.40 sólo entra si la probabilidad es 78 % o más
PM_MIN = 0.62                     # el mercado ya lo ve probable
VETO = 0.08                       # si el análisis difiere más que esto del mercado, falta información: no hay pick
P_MIN = 0.62                      # Media o más
EV_MIN = -0.045                   # comisión normal de la casa como máximo (los de mejor precio van primero)
K = {"football": 0.15, "hockey": 0.15, "basketball": 0.15, "americanfootball": 0.15, "prop": 0.15}
MARKETS = ("1x2", "ml", "dc", "spread", "ah", "total", "btts")
OFF_MARKETS: set = set()          # (familia, mercado) que la prueba con partidos jugados mostró que fallan


def level(p: float) -> str:
    """El nivel es la probabilidad: LOCK 80 %+, Alta 70 %+, Media 62 %+."""
    return "lock" if p >= 0.80 else "alta" if p >= 0.70 else "media" if p >= 0.60 else "baja"


def judge(pm: float, pmod: float, odds: float, fam: str, k_scale: float = 1.0) -> dict | None:
    """Aplica la regla. Devuelve la probabilidad final y la ventaja, o None si no es pick."""
    if pm is None or pmod is None or not odds or not (MIN_ODDS <= odds <= MAX_ODDS):
        return None
    if pm < PM_MIN or abs(pmod - pm) > VETO:
        return None
    p = pm + K.get(fam, 0.15) * k_scale * (pmod - pm)
    if p < P_MIN or (odds < SAFE_ODDS and p < SAFE_P):
        return None
    ev = p * odds - 1
    if ev < EV_MIN:
        return None
    return {"p": round(p, 4), "ev": round(ev, 4)}


def team_candidates(result: dict, feed, now: float, stats_agreement, min_lead: float, horizon: float,
                    for_against=None, k_scale: float = 1.0) -> list[dict]:
    rows = result.get("rows_index") or {}
    tps: dict = {}
    best: dict = {}
    raw_all = getattr(feed, "raw", {}) or {}
    for rid, r in rows.items():
        if r.get("status") != "pre" or r.get("market_type") not in MARKETS:
            continue
        if r.get("confidence") == "baja":             # sin línea de mercado no hay probabilidad confiable
            continue
        fam = r["sport"]
        if (fam, r["market_type"]) in OFF_MARKETS:
            continue
        if not (min_lead <= (r.get("start_ts") or 0) - now <= horizon):
            continue
        d = (getattr(feed, "dossier", {}) or {}).get(r["event_id"])
        if not d:
            continue
        if r["event_id"] not in tps:
            lg = (raw_all.get(r["event_id"]) or {}).get("_league")
            tps[r["event_id"]] = M.team_probs(d, fam, for_against, lg=lg)
        tp = tps[r["event_id"]]
        if not tp:
            continue
        pmod = M.prob_for(tp, r["market_type"], r["selection"], r.get("line"))
        if pmod is None:
            continue
        odds = r.get("ref_odds")
        q = (r.get("quotes") or [None])[0]
        book = None
        if q and q.get("odds") and q["odds"] >= (odds or 0) - 0.02:
            odds, book = q["odds"], q.get("book")
        pm = r.get("p") or 0
        j = judge(pm, pmod, odds, fam, k_scale)
        if not j:
            continue
        ml = rows.get(f"{r['event_id']}|{'1x2' if fam == 'football' else 'ml'}|{r['selection']}")
        ml_p = ml["p"] if ml else (pm if r["market_type"] in ("1x2", "ml") else None)
        ss, notes = stats_agreement(d, fam, r, ml_p)
        if ss < -0.2:
            continue                                     # las demás estadísticas van claramente en contra
        c = {"row": r, "p": j["p"], "p_mkt": round(pm, 4), "p_model": round(pmod, 4), "ss": ss, "notes": notes,
             "odds": round(odds, 2), "book": book, "ev": j["ev"], "tp": tp,
             "conf_score": round(j["p"] * 100 + j["ev"] * 50 + ss, 2)}
        k = r["event_id"]
        if k not in best or c["conf_score"] > best[k]["conf_score"]:
            best[k] = c
    return sorted(best.values(), key=lambda c: -c["conf_score"])


def prop_candidates(feed, now: float, min_lead: float, horizon: float, k_scale: float = 1.0) -> list[dict]:
    import props as P
    src = getattr(feed, "props_src", None)
    if src is None:
        return []
    out = []
    for eid, prs in (src.props or {}).items():
        e = (feed.raw or {}).get(eid) or {}
        if e.get("status") != "pre" or not (min_lead <= (e.get("start_ts") or 0) - now <= horizon):
            continue
        lg = e.get("_league")
        for pr in prs.values():
            po = pr.get("p_over")
            if po is None:
                continue
            games = src.games_of(pr["athlete"], lg)
            vals = P.gl_values(games, pr["stat"]) if games else []
            if len(vals) < 10:
                continue
            name = src.name_of(pr["athlete"], lg)
            if not name:
                continue
            for i, side in enumerate(("over", "under")):
                odds = (pr.get("o_now") or [None, None])[i]
                pm = po if side == "over" else 1 - po
                pmod = M.prop_prob(vals[:15], pr["line"], side, pr.get("dist") == "poisson")
                j = judge(pm, pmod, odds, "prop", k_scale)
                if not j:
                    continue
                last = vals[:10]
                hits = sum(1 for x in last if (x > pr["line"] if side == "over" else x < pr["line"]))
                if hits < 5:                              # que lo haya cumplido en al menos la mitad de los últimos 10
                    continue
                avg5 = sum(vals[:5]) / 5
                out.append({"event_id": eid, "pr": pr, "player": name, "side": side, "odds": round(odds, 2),
                            "p": j["p"], "p_mkt": round(pm, 4), "p_model": round(pmod, 4), "ev": j["ev"],
                            "hits": hits, "n": len(last), "avg5": avg5,
                            "conf_score": round(j["p"] * 100 + j["ev"] * 50 + (hits - 5) * 0.2, 2), "ev_raw": e})
    out.sort(key=lambda c: -c["conf_score"])
    return out
