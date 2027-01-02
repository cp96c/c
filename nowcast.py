#!/usr/bin/env python3
"""
Cruscotto convettivo attorno a LIRU - prototipo v0.1

Ogni esecuzione:
  1. calcola 17 punti (centro + 8 settori x 2 anelli a 25 e 50 NM)
  2. scarica da Open-Meteo CAPE, CIN, LI, zero termico, vento, raffiche, pioggia
  3. scarica i METAR dei campi vicini
  4. assegna livelli (regole semplici, NON probabilita' calibrate)
  5. scrive docs/index.html (la pagina per il telefono) e aggiunge una riga
     a data/history.jsonl (archivio per la futura calibrazione)

SUPPORTO INFORMATIVO: non sostituisce briefing, METAR/TAF/SIGMET, ATC
e osservazione diretta delle nubi.
"""
import datetime as dt
import html
import json
import math
import os
import re
import shutil
import time
import pathlib

import requests

# ---------------------------------------------------------------- configurazione
CENTER = (41.9519, 12.4994)          # LIRU
RINGS_NM = [25, 50]
SECTORS = {"N": 0, "NE": 45, "E": 90, "SE": 135, "S": 180, "SW": 225, "W": 270, "NW": 315}
# Fasce di distanza dei settori sulla mappa: (chiave, nome, NM interni, NM esterni)
ZONES = [("tg", "Touch And Go", 0, 12), ("co", "Consolidation", 12, 25), ("nv", "Navigation", 25, 100)]
ZONE_GA = None       # risultato di grid_analysis, impostato in main() e usato per i settori a fasce
MODEL = "icon_eu"                    # prova anche "icon_seamless" o "ecmwf_ifs025"
HORIZON_H = 4                        # ore considerate (ora corrente + 3)
HOURLY = [
    "cape", "convective_inhibition", "lifted_index", "freezing_level_height",
    "wind_speed_10m", "wind_gusts_10m", "precipitation",
]
# Variabili opzionali: se una non e' disponibile la pagina funziona lo stesso
EXTRA = ["showers", "weather_code", "temperature_2m", "wind_speed_700hPa", "wind_direction_700hPa",
         "wind_direction_10m", "dew_point_2m", "cloud_cover_low", "pressure_msl", "visibility"]
TS_CAPE_MIN = 500      # J/kg: sotto questo valore non si segnala temporale
HAIL_CAPE_MIN = 1500   # J/kg: sopra, con pioggia forte, si segnala grandine possibile
# Scala di severita' crescente (numero = posizione). Ordine scelto da te, neve scelta da me.
RANK = {"-RA": 1, "-DZ": 2, "RA": 3, "-SN": 3, "DZ": 4, "+RA": 5, "SN": 5, "+SN": 6,
        "-SHRA": 6, "SHRA": 7, "SHSN": 7, "+SHRA": 8, "-TSRA": 9, "TSRA": 10, "+TSRA": 11, "TSGR": 12}
METAR_STATIONS = "LIRU,LIRF,LIRA,LIRE"
NM_KM = 1.852
LABELS = ["Basso", "Moderato", "Alto", "Molto alto"]
LABELS_EN = ["Low", "Moderate", "High", "Very high"]


try:
    from translations import FR as _FR, ES as _ES, SUBS as _SUBS
except Exception:
    _FR, _ES, _SUBS = {}, {}, []


def _subs(en, i):
    """Traduzione per sostituzione di frasi, quando manca la voce esatta. Ritorna None se non cambia nulla."""
    out = en
    for sub in _SUBS:
        out = re.sub(sub[0], sub[i], out)
    return out if out != en else None


def i18n_html(h):
    """Aggiunge a ogni testo inglese la versione francese e spagnola, se presente nel dizionario (altrimenti resta l'inglese)."""
    for q in ('"', '\\"'):
        pat = re.compile("<span class=" + re.escape(q) + "en" + re.escape(q) + ">((?:(?!</span>).)*)</span>(?!<span class=" + re.escape(q) + "fr" + re.escape(q) + ")", re.S)

        def sub(m, q=q):
            en = m.group(1)
            key = en.replace('\\"', '"') if q != '"' else en
            fr = _FR.get(key) or _subs(key, 1)
            es = _ES.get(key) or _subs(key, 2)
            esc = (lambda x: x.replace('"', '\\"')) if q != '"' else (lambda x: x)
            cl = "en" + ("" if fr else " fr") + ("" if es else " es")
            o = "<span class=" + q + cl + q + ">" + en + "</span>"
            if fr:
                o += "<span class=" + q + "fr" + q + ">" + esc(fr) + "</span>"
            if es:
                o += "<span class=" + q + "es" + q + ">" + esc(es) + "</span>"
            return o
        h = pat.sub(sub, h)
    return h


def T(it, en):
    """Testo bilingue: la pagina mostra la versione della lingua scelta."""
    return f'<span class="it">{it}</span><span class="en">{en}</span>'


def lab(level):
    return T(LABELS[level], LABELS_EN[level])

ROOT = pathlib.Path(__file__).parent
DOCS = ROOT / "docs"
DATA = ROOT / "data"


# ---------------------------------------------------------------- geometria
def destination(lat, lon, bearing_deg, dist_nm):
    r = 6371.0
    d = dist_nm * NM_KM / r
    b = math.radians(bearing_deg)
    la1, lo1 = math.radians(lat), math.radians(lon)
    la2 = math.asin(math.sin(la1) * math.cos(d) + math.cos(la1) * math.sin(d) * math.cos(b))
    lo2 = lo1 + math.atan2(math.sin(b) * math.sin(d) * math.cos(la1),
                           math.cos(d) - math.sin(la1) * math.sin(la2))
    return round(math.degrees(la2), 4), round(math.degrees(lo2), 4)


def build_points():
    pts = [{"name": "LIRU", "sector": "C", "ring": 0, "lat": CENTER[0], "lon": CENTER[1]}]
    for ring in RINGS_NM:
        for sec, brg in SECTORS.items():
            lat, lon = destination(CENTER[0], CENTER[1], brg, ring)
            pts.append({"name": f"{sec} {ring}", "sector": sec, "ring": ring, "lat": lat, "lon": lon})
    return pts


# ---------------------------------------------------------------- dati
def fetch_model(points, hourly):
    params = {
        "latitude": ",".join(str(p["lat"]) for p in points),
        "longitude": ",".join(str(p["lon"]) for p in points),
        "hourly": ",".join(hourly),
        "models": MODEL,
        "wind_speed_unit": "kn",
        "timezone": "UTC",
        "forecast_hours": HORIZON_H + 3,
    }
    r = requests.get("https://api.open-meteo.com/v1/forecast", params=params, timeout=40)
    if r.status_code != 200:
        raise RuntimeError(f"Open-Meteo errore {r.status_code}: {r.text[:300]}")
    data = r.json()
    return data if isinstance(data, list) else [data]


def _merge(series, extra):
    for base, ex in zip(series, extra):
        for k, v in ex.get("hourly", {}).items():
            if k != "time":
                base["hourly"][k] = v


def fetch_all(points):
    series = fetch_model(points, HOURLY)          # obbligatorio
    try:
        _merge(series, fetch_model(points, EXTRA))
    except RuntimeError:                          # una variabile non accettata: capisco quale (1 solo punto)
        ok = []
        for v in EXTRA:
            try:
                fetch_model(points[:1], [v])
                ok.append(v)
            except RuntimeError:
                pass
        if ok:
            _merge(series, fetch_model(points, ok))
    try:                                              # nubi medie e alte: solo per LIRU (1 punto)
        _merge(series[:1], fetch_model(points[:1], ["cloud_cover_mid", "cloud_cover_high"]))
    except RuntimeError:
        pass
    return series


def trim_past(series, now):
    """Open-Meteo parte dall'ora corrente: la prima voce puo' riferirsi a un'ora gia' finita. La scarto."""
    ref = now.strftime("%Y-%m-%dT%H:%M")
    for s in series:
        h = s.get("hourly", {})
        times = h.get("time", [])
        k = sum(1 for _ in __import__("itertools").takewhile(lambda t: t <= ref, times))
        if k:
            for key in list(h):
                if isinstance(h[key], list):
                    h[key] = h[key][k:]


GRID_N, GRID_REFRESH_MIN = 25, 180
GRID_SPAN = 100          # NM dal centro (la griglia copre un quadrato di lato 2 x GRID_SPAN)
GRID_VARS = ["precipitation", "showers", "weather_code", "cape", "temperature_2m", "wind_speed_700hPa", "wind_direction_700hPa"]
PALETTE = []


def grid_points():
    cs = math.cos(math.radians(CENTER[0]))
    return [(round(CENTER[0] + (-GRID_SPAN + 2 * GRID_SPAN * j / (GRID_N - 1)) / 60, 4),
             round(CENTER[1] + (-GRID_SPAN + 2 * GRID_SPAN * i / (GRID_N - 1)) / (60 * cs), 4))
            for j in range(GRID_N) for i in range(GRID_N)]       # da sud a nord, da ovest a est


def fetch_grid(now):
    path, old = _cdir() / "grid.json", None
    try:
        if path.exists():
            old = json.loads(path.read_text())
            if old.get("n") == GRID_N and "v" in old and old.get("model", MODEL) == GRID_MODEL and (now - dt.datetime.fromisoformat(old["ts"])).total_seconds() < GRID_REFRESH_MIN * 60:
                return old
            if old.get("n") != GRID_N or "v" not in old:
                old = None
        pts, times, cols = grid_points(), None, {v: [] for v in GRID_VARS}
        for k in range(0, len(pts), 45):
            ch = pts[k:k + 45]
            for attempt in range(4):
                r = requests.get("https://api.open-meteo.com/v1/forecast", timeout=40, params={
                    "latitude": ",".join(str(a) for a, _ in ch), "longitude": ",".join(str(b) for _, b in ch),
                    "hourly": ",".join(GRID_VARS), "models": GRID_MODEL, "wind_speed_unit": "kn", "timezone": "UTC",
                    "forecast_hours": HORIZON_H + 3})
                if r.status_code != 429:
                    break
                time.sleep(4 * (attempt + 1))
            if r.status_code != 200:
                raise RuntimeError(f"Open-Meteo {r.status_code}: {r.text[:200]}")
            d = r.json()
            for loc in (d if isinstance(d, list) else [d]):
                times = times or loc["hourly"]["time"]
                for v in GRID_VARS:
                    cols[v].append(loc["hourly"].get(v) or [None] * len(times))
        nd = {"precipitation": 2, "showers": 2, "temperature_2m": 1}
        rd = lambda x, v: None if x is None else round(x, nd.get(v, 0))
        g = {"n": GRID_N, "ts": now.isoformat(timespec="seconds"), "model": GRID_MODEL, "t": times,
             "v": {v: [[rd(cols[v][c][h], v) for c in range(len(pts))] for h in range(len(times))] for v in GRID_VARS}}
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(g, separators=(",", ":")))
        return g
    except Exception as e:  # noqa: BLE001
        print("griglia: non riuscita:", e)
        return old


def _hull(pts):
    pts = sorted(set(pts))
    if len(pts) < 3:
        return pts
    cross = lambda o, a, b: (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])
    lo, up = [], []
    for p in pts:
        while len(lo) >= 2 and cross(lo[-2], lo[-1], p) <= 0:
            lo.pop()
        lo.append(p)
    for p in reversed(pts):
        while len(up) >= 2 and cross(up[-2], up[-1], p) <= 0:
            up.pop()
        up.append(p)
    return lo[:-1] + up[:-1]


def _extent(xs, ys, step):
    n = len(xs)
    if n == 1:
        return step, step
    mx, my = sum(xs) / n, sum(ys) / n
    th = 0.5 * math.atan2(2 * sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / n,
                          sum((x - mx) ** 2 for x in xs) / n - sum((y - my) ** 2 for y in ys) / n)
    c, s_ = math.cos(th), math.sin(th)
    a = [(x - mx) * c + (y - my) * s_ for x, y in zip(xs, ys)]
    b = [-(x - mx) * s_ + (y - my) * c for x, y in zip(xs, ys)]
    return tuple(sorted((max(a) - min(a) + step, max(b) - min(b) + step), reverse=True))


def grid_analysis(g, now):
    """Dalla griglia: codice del fenomeno in ogni cella, figure (ammassi di celle) con dimensione, moto e durata stimati."""
    if not g or "v" not in g:
        return None
    ref = now.strftime("%Y-%m-%dT%H:%M")
    ti = [i for i, t in enumerate(g["t"]) if t > ref][:HORIZON_H]
    if not ti:
        return None
    N, V, T = g["n"], g["v"], len(ti)
    pts = grid_points()
    cs = math.cos(math.radians(CENTER[0]))
    xy = [((lo - CENTER[1]) * cs * 60, (la - CENTER[0]) * 60) for la, lo in pts]
    step = 2.0 * GRID_SPAN / (N - 1)
    codes = []
    for t in ti:
        row = []
        for c in range(N * N):
            if math.hypot(*xy[c]) > GRID_SPAN + 3:
                row.append(None)
                continue
            h = {k: [V[k][t][c]] for k in ("precipitation", "showers", "weather_code", "cape", "temperature_2m")}
            row.append(phenomenon(h, 0))
        codes.append(row)
    dur = [[0] * (N * N) for _ in range(T)]
    for t in range(T - 1, -1, -1):
        for c in range(N * N):
            dur[t][c] = ((dur[t + 1][c] if t + 1 < T else 0) + 1) if codes[t][c] else 0
    to_ll = lambda x, y: [round(CENTER[0] + y / 60, 4), round(CENTER[1] + x / (60 * cs), 4)]
    clusters = []
    for t in range(T):
        seen, hour = set(), []
        for c0 in range(N * N):
            if not codes[t][c0] or c0 in seen:
                continue
            k0 = pheno_cls(codes[t][c0])
            comp, stack = [], [c0]
            seen.add(c0)
            while stack:
                q = stack.pop()
                comp.append(q)
                j, i = divmod(q, N)
                for dj in (-1, 0, 1):
                    for di in (-1, 0, 1):
                        jj, ii = j + dj, i + di
                        qq = jj * N + ii
                        if 0 <= jj < N and 0 <= ii < N and qq not in seen and codes[t][qq] and pheno_cls(codes[t][qq]) == k0:
                            seen.add(qq)
                            stack.append(qq)
            xs, ys = [xy[q][0] for q in comp], [xy[q][1] for q in comp]
            code = max((codes[t][q] for q in comp), key=lambda c: RANK[c])
            L_, W_ = _extent(xs, ys, step)
            u = v = nw = 0.0
            for q in comp:
                d_, k_ = V["wind_direction_700hPa"][ti[t]][q], V["wind_speed_700hPa"][ti[t]][q]
                if d_ is not None and k_ is not None:
                    u += k_ * math.sin(math.radians(d_ + 180))
                    v += k_ * math.cos(math.radians(d_ + 180))
                    nw += 1
            m_ = v_ = None
            if nw:
                v_ = round(math.hypot(u, v) / nw)
                m_ = round(math.degrees(math.atan2(u, v)) % 360)
            r_ = step / 2 * 1.15
            corners = [(xy[q][0] + r_ * math.cos(math.radians(a)), xy[q][1] + r_ * math.sin(math.radians(a))) for q in comp for a in range(0, 360, 45)]
            hour.append({"x": code, "k": k0, "p": [to_ll(*p) for p in _hull(corners)], "c": to_ll(sum(xs) / len(xs), sum(ys) / len(ys)),
                         "L": round(L_), "W": round(W_), "m": m_, "v": v_, "n": len(comp),
                         "d": max(1, round(sum(dur[t][q] for q in comp) / len(comp))), "o": int(any(t + dur[t][q] >= T for q in comp)),
                         "lb": int(RANK[code] >= 3 or len(comp) >= 3)})
        clusters.append(hour)
    # moto osservato: spostamento del baricentro tra ore consecutive (segue davvero le chiazze); il vento a 700 hPa resta come ripiego
    def _ll_xy(c):
        return ((c[1] - CENTER[1]) * cs * 60, (c[0] - CENTER[0]) * 60)
    for t in range(T):
        for cl in clusters[t]:
            t2 = t + 1 if t + 1 < T else t - 1
            if t2 < 0 or t2 == t:
                continue
            x0, y0 = _ll_xy(cl["c"])
            best, bd = None, 1e9
            for o in clusters[t2]:
                if o["k"] != cl["k"] and abs(o["k"] - cl["k"]) > 1:
                    continue
                x1, y1 = _ll_xy(o["c"])
                d_ = math.hypot(x1 - x0, y1 - y0)
                if d_ < bd:
                    bd, best = d_, (x1 - x0, y1 - y0)
            if best and 3 <= bd <= 45:
                dx, dy = best if t2 > t else (-best[0], -best[1])
                cl["m"] = round(math.degrees(math.atan2(dx, dy)) % 360)
                cl["v"] = round(bd)
    sec = {}
    for name, b in SECTORS.items():
        sec[name] = []
        for t in range(T):
            best = None
            for c in range(N * N):
                x, y = xy[c]
                d = math.hypot(x, y)
                if codes[t][c] and 1 < d <= 50:
                    diff = ((math.degrees(math.atan2(x, y)) % 360 - b + 180) % 360) - 180
                    if abs(diff) <= 22.5 and (best is None or RANK[codes[t][c]] > RANK[best]):
                        best = codes[t][c]
            sec[name].append(best)
    pr = [[round(max(V["precipitation"][ti[t]][c] or 0, V["showers"][ti[t]][c] or 0), 1) for c in range(N * N)] for t in range(T)]
    zs, zst = {}, {}
    for zk, zname, r0, r1 in ZONES:
        for name, b in SECTORS.items():
            cells = []
            for c in range(N * N):
                x, y = xy[c]
                d = math.hypot(x, y)
                if d > r1 or (d <= r0 and not (r0 == 0 and d < 1)):
                    continue
                if d < 1:
                    cells.append(c)              # il centro (LIRU) conta per tutte le direzioni del Touch And Go
                    continue
                diff = ((math.degrees(math.atan2(x, y)) % 360 - b + 180) % 360) - 180
                if abs(diff) <= 22.5:
                    cells.append(c)
            key = f"{zk}-{name}"
            zs[key], zst[key] = [], []
            for t in range(T):
                best = None
                for c in cells:
                    if codes[t][c] and (best is None or RANK[codes[t][c]] > RANK[best]):
                        best = codes[t][c]
                zs[key].append(best)
                wet = [c for c in cells if codes[t][c]]
                zst[key].append({"n": len(cells), "w": len(wet),
                                 "p": max([pr[t][c] for c in cells], default=0),
                                 "c": max([(V["cape"][ti[t]][c] or 0) for c in cells], default=0)})
    wd = []
    for t in range(T):
        row = []
        for c in range(N * N):
            d_, k_ = V["wind_direction_700hPa"][ti[t]][c], V["wind_speed_700hPa"][ti[t]][c]
            if d_ is None or k_ is None:
                row += [0, 0]
            else:
                row += [round(k_ * math.sin(math.radians(d_ + 180))), round(k_ * math.cos(math.radians(d_ + 180)))]
        wd.append(row)
    return {"t": [g["t"][i] for i in ti], "cl": clusters, "sec": sec, "pr": pr, "n": N, "zs": zs, "zst": zst, "wd": wd}


def apply_grid(points, ga):
    """Il fenomeno peggiore del settore tiene conto anche della griglia all'interno dei cerchi."""
    if not ga:
        return
    by = {(p["sector"], p["ring"]): p for p in points[1:]}
    for sec in SECTORS:
        for h in by[(sec, RINGS_NM[0])]["hrs"]:
            if h["t"] in ga["t"]:
                h["gw"] = ga["sec"][sec][ga["t"].index(h["t"])]


def grid_for_page(g, now):
    if not g:
        return None
    ref = now.strftime("%Y-%m-%dT%H:%M")
    idx = [i for i, t in enumerate(g["t"]) if t > ref][:HORIZON_H]
    if not idx:
        return None
    la, lo = GRID_SPAN / 60, GRID_SPAN / (60 * math.cos(math.radians(CENTER[0])))
    return {"n": g["n"], "t": [g["t"][i] for i in idx], "p": [g["p"][i] for i in idx], "c": [g["c"][i] for i in idx],
            "b": [[CENTER[0] - la, CENTER[1] - lo], [CENTER[0] + la, CENTER[1] + lo]], "sp": GRID_SPAN}


def _cdir(public=False):
    """Cartella delle cache: docs/ per i file serviti alla pagina; CACHE_DIR (se impostata) per quelli volatili, cosi' non finiscono nel repository."""
    d = os.environ.get("CACHE_DIR")
    return DOCS if public or not d else ROOT / d


def cached(name, max_min, fn, now, public=False):
    """Rilegge <cache>/<name>.json se piu' recente di max_min minuti, altrimenti lo rigenera (e in caso di errore usa la copia vecchia)."""
    path, old = _cdir(public) / f"{name}.json", None
    try:
        if path.exists():
            old = json.loads(path.read_text())
            if (now - dt.datetime.fromisoformat(old["ts"])).total_seconds() < max_min * 60:
                return old["data"]
        data = fn()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"ts": now.isoformat(timespec="seconds"), "data": data}, separators=(",", ":")))
        return data
    except Exception as e:  # noqa: BLE001
        print(f"{name}: aggiornamento non riuscito ({e})")
        if old:
            return old["data"]
        raise


def _rdp(pts, eps):
    if len(pts) < 3:
        return pts
    (x1, y1), (x2, y2) = pts[0], pts[-1]
    dx, dy = x2 - x1, y2 - y1
    L = math.hypot(dx, dy) or 1e-12
    dm, ix = 0, 0
    for i in range(1, len(pts) - 1):
        d = abs(dy * pts[i][0] - dx * pts[i][1] + x2 * y1 - y2 * x1) / L
        if d > dm:
            dm, ix = d, i
    return _rdp(pts[:ix + 1], eps)[:-1] + _rdp(pts[ix:], eps) if dm > eps else [pts[0], pts[-1]]


def _ring_out(ring):
    """Contorno semplificato (il contorno e' chiuso: va semplificato a meta' per non ridurlo a un punto)."""
    if len(ring) > 3 and ring[0] == ring[-1]:
        ring = ring[:-1]
    if len(ring) > 6:
        ring = _rdp_ring(ring, 0.002)
    return [[round(x, 3), round(y, 3)] for x, y in ring]


def _lim(v):
    """Limite verticale OpenAIP -> testo breve (SFC, 2000 ft, FL095)."""
    try:
        val, unit, ref = v.get("value"), v.get("unit"), v.get("referenceDatum")
    except AttributeError:
        return ""
    if val is None:
        return ""
    if unit == 6:
        return f"FL{int(val):03d}"
    if val == 0 and ref == 0:
        return "SFC"
    return f"{int(val)} ft" + (" AGL" if ref == 0 else "")


SKIP_ASP = (10, 11, 12, 15, 16, 28, 29, 33)      # FIR/UIR/ADIZ/aerovie e aree troppo estese o poco utili


def fetch_notams():
    """NOTAM di LIRU e degli aeroporti del menu tramite Notamify (serve il secret NOTAMIFY_API_KEY). Indicativi: fa fede solo il servizio ufficiale."""
    key = (os.environ.get("NOTAMIFY_API_KEY") or "").strip()
    if not key:
        return None
    ids = ["LIRU"] + sorted(AIRPORT_MENU)
    out = {k: [] for k in ids}
    for i in range(0, len(ids), 5):
        grp = ids[i:i + 5]
        page = 1
        while page <= 3:
            r = requests.get("https://api.notamify.com/api/v2/notams", timeout=40, headers={"Authorization": f"Bearer {key}", "Accept": "application/json", "User-Agent": UA},
                             params={"locations": ",".join(grp), "page": page})
            if not r.ok:
                print("NOTAM risposta:", r.status_code, r.text[:200].replace(key, "***"))
            r.raise_for_status()
            d = r.json()
            for n in d.get("notams", []):
                ic = n.get("icao_code") or n.get("location")
                if ic not in out:
                    continue
                it = n.get("interpretation") or {}
                out[ic].append({"n": n.get("notam_number", "?"), "t": (n.get("icao_message") or n.get("message") or "")[:700],
                                "d": (it.get("description") or it.get("excerpt") or "")[:160], "s": n.get("starts_at"), "e": n.get("ends_at"), "p": bool(n.get("is_permanent"))})
            if page * int(d.get("per_page") or 30) >= int(d.get("total_count") or 0):
                break
            page += 1
    print("NOTAM:", {k: len(v) for k, v in out.items() if v})
    return out


def fetch_airspace():
    """Prima l'API OpenAIP; se e' bloccata (Cloudflare) usa il file airspace_src.json/.geojson messo nel repository."""
    try:
        return _airspace_api()
    except Exception as e:  # noqa: BLE001
        print("OpenAIP API non disponibile:", str(e)[:120])
        out = _airspace_file()
        if out is None:
            raise
        return out


def _airspace_file():
    for fn in ("airspace_src.geojson", "airspace_src.json"):
        p = pathlib.Path(fn)
        if not p.exists():
            continue
        d = json.loads(p.read_text(encoding="utf-8"))
        items = d.get("features") or d.get("items") or (d if isinstance(d, list) else [])
        bbs = []
        for (la0, lo0) in [CENTER] + [(v[0], v[1]) for v in AIRPORT_MENU.values()]:
            rr = 105 if (la0, lo0) == CENTER else 55
            la, lo = rr / 60, rr / (60 * math.cos(math.radians(la0)))
            bbs.append((lo0 - lo, la0 - la, lo0 + lo, la0 + la))
        out = []
        for a in items:
            pr = a.get("properties") or a
            t = pr.get("type")
            if isinstance(t, int) and t in SKIP_ASP:
                continue
            g = a.get("geometry") or {}
            polys = [g["coordinates"]] if g.get("type") == "Polygon" else g.get("coordinates", []) if g.get("type") == "MultiPolygon" else []
            rings = []
            for pl in polys:
                ring = [(x[0], x[1]) for x in pl[0]]
                if any(bb[0] <= x <= bb[2] and bb[1] <= y <= bb[3] for bb in bbs for x, y in ring):
                    rings.append(_ring_out(ring))
            if rings:
                out.append({"n": pr.get("name", "?"), "t": t if isinstance(t, int) else None, "r": rings, "l": _lim(pr.get("lowerLimit")) + "–" + _lim(pr.get("upperLimit"))})
        print(f"spazi aerei da file {fn}:", len(out))
        return out
    return None


def _airspace_api():
    """Spazi aerei da OpenAIP (serve OPENAIP_API_KEY): attorno a LIRU e a tutti gli aeroporti del menu. Solo contorni, indicativi."""
    key = (os.environ.get("OPENAIP_API_KEY") or "").strip().strip('"').strip("'")
    if not key:
        return None
    print(f"OpenAIP: chiave letta, {len(key)} caratteri")
    bbs = []
    for (la0, lo0) in [CENTER] + [(v[0], v[1]) for v in AIRPORT_MENU.values()]:
        rr = 105 if (la0, lo0) == CENTER else 55
        la, lo = rr / 60, rr / (60 * math.cos(math.radians(la0)))
        bbs.append((lo0 - lo, la0 - la, lo0 + lo, la0 + la))
    seen, out = set(), []
    for bb in bbs:
        items, page = [], 1
        while page <= 4:
            r = requests.get("https://api.core.openaip.net/api/airspaces", timeout=60, headers={"x-openaip-api-key": key, "User-Agent": UA, "Accept": "application/json"},
                             params={"bbox": ",".join(f"{v:.3f}" for v in bb), "limit": 500, "page": page})
            if not r.ok:
                print("OpenAIP risposta:", r.status_code, r.text[:300].replace(key, "***"))
            r.raise_for_status()
            d = r.json()
            items += d.get("items", [])
            if page >= d.get("totalPages", 1):
                break
            page += 1
        for a in items:
            if a.get("type") in SKIP_ASP:
                continue
            g = a.get("geometry") or {}
            polys = [g["coordinates"]] if g.get("type") == "Polygon" else g.get("coordinates", []) if g.get("type") == "MultiPolygon" else []
            rings = []
            for p in polys:
                ring = [(x[0], x[1]) for x in p[0]]
                if any(bb[0] <= x <= bb[2] and bb[1] <= y <= bb[3] for x, y in ring):
                    rings.append(_ring_out(ring))
            uid = a.get("_id") or (a.get("name"), a.get("type"))
            if rings and uid not in seen:
                seen.add(uid)
                out.append({"n": a.get("name", "?"), "t": a.get("type"), "r": rings, "l": _lim(a.get("lowerLimit")) + "–" + _lim(a.get("upperLimit"))})
    print("spazi aerei:", len(out))
    return out


NAV_POINTS = [("viterbo", "Viterbo", 42.4207, 12.1077), ("tarquinia", "Tarquinia", 42.2540, 11.7550), ("orbetello", "Orbetello", 42.4410, 11.2130),
              ("siena", "Siena", 43.3188, 11.3308), ("orvieto", "Orvieto", 42.7185, 12.1107), ("orte", "Orte", 42.4600, 12.3860),
              ("castiglione", "Castiglione del Lago", 43.1190, 12.0450), ("sinalunga", "Sinalunga", 43.2090, 11.7340), 
              ("perugia", "Perugia", 43.1107, 12.3908), ("foligno", "Foligno", 42.9536, 12.7037), 
              ("laquila", "L'Aquila", 42.3498, 13.3995), ("pescara", "Pescara", 42.4618, 14.2161),
              ("capua", "Capua", 41.1060, 14.2090), ("gaeta", "Gaeta", 41.2140, 13.5710), ("terracina", "Terracina", 41.2900, 13.2480),
              ("jesi", "Jesi", 43.5230, 13.2420), ("bevagna", "Bevagna", 42.9330, 12.6110), ("teano", "Teano", 41.2500, 14.0720),
              ("puntaala", "Punta Ala", 42.8044, 10.7411), ("cavo", "Cavo (Isola d'Elba)", 42.8667, 10.4167), ("chieti", "Chieti", 42.3510, 14.1670), ("popoli", "Popoli", 42.1720, 13.8300), ("frosinone", "Frosinone", 41.6400, 13.3400)]
AIRPORT_MENU = {"LIRZ": (43.096, 12.513), "LIBP": (42.432, 14.181), "LIPY": (43.616, 13.362), "LIRA": (41.799, 12.595),
                "LIRF": (41.800, 12.239), "LIQL": (43.825, 10.578), "LIPE": (44.535, 11.289), "LIAP": (42.370, 13.309), "LIRL": (41.542, 12.909), "LIRE": (41.654, 12.445),
                "LIRV": (42.430, 12.064), "LIAU": (41.116, 14.178), "LIRS": (42.760, 11.072), "LIDF": (43.824, 13.026), "LIRN": (40.886, 14.291), "LIQB": (43.468, 11.847), "LIQN": (42.427, 12.852), "LIAA": (42.573, 12.585)}
RUNWAYS = {"LIAA":[["09","27",90,270,870,None,None,None,None]],"LIAP":[["18","36",178,358,1409,42.3862,13.309,42.3735,13.3095]],"LIAU":[["08","26",83,263,914,41.11515,14.17189,41.11607,14.18361]],"LIBP":[["04","22",38,218,2418,42.4228,14.172,42.44,14.1899]],"LIDF":[["05","23",50,230,1350,43.81992,13.01953,43.82808,13.03226]],"LIPE":[["12","30",117,297,2803,44.5411,11.2729,44.5298,11.3044]],"LIPY":[["04","22",45,225,2962,43.6069,13.3494,43.6258,13.3753]],"LIQB":[["12","30",120,300,660,43.45668,11.84376,43.45374,11.85091]],"LIQL":[["10","28",100,280,910,None,None,None,None]],"LIQN":[["16L","34R",161,341,808,None,None,None,None],["16R","34L",161,341,808,None,None,None,None]],"LIRA":[["15","33",152,332,2202,41.8081,12.5888,41.7904,12.601]],"LIRE":[["13R","31L",130,310,2480,41.6624,12.4345,41.6481,12.4573]],"LIRF":[["16L","34R",163,343,3902,41.846,12.2615,41.8124,12.2755],["16R","34L",163,343,3902,41.8155,12.2264,41.782,12.2404],["07","25",70,250,3300,41.79933,12.23214,41.80963,12.26948]],"LIRL":[["12","30",124,304,1700,41.5468,12.9007,41.5381,12.9174]],"LIRN":[["05","23",58,238,2628,40.8798,14.2775,40.8923,14.304]],"LIRS":[["03","21",31,211,2994,42.7494,11.0612,42.7725,11.08],["03R","21L",31,211,2354,42.7505,11.066,42.7687,11.0807]],"LIRU":[["16","34",160,340,1084,41.957,12.5,41.9478,12.5044]],"LIRV":[["04C","22C",38,218,1300,42.4314,12.0573,42.4405,12.067],["04L","22R",38,218,920,42.43249,12.05637,42.43897,12.06334],["04R","22L",39,219,590,42.4351,12.0622,42.4392,12.0667]],"LIRZ":[["01","19",14,194,2199,43.08851,12.51064,43.10769,12.51733]]}  # piste (OurAirports): [testata A, testata B, rotta A, rotta B, lunghezza m, lat A, lon A, lat B, lon B]
AP_OPTS = "".join(f'<option value="{k}">{k}</option>' for k in AIRPORT_MENU)
ITALY_BB = (6.0, 35.3, 19.0, 47.3)
# SWLL (carta del tempo significativo a bassa quota, Aeronautica Militare).
# Gli indirizzi delle immagini contengono un codice diverso per ogni carta: li cerco sulla pagina pubblica; in piu'
# si possono indicare a mano nel file swll.json del repository: {"urls": [...], "bounds": [sud, ovest, nord, est]}.
SWLL_RE2 = re.compile(r"https://www\.deskaeronautico\.it/swll/SWLL_(\d{2})(\d{2})(\d{2})_[0-9a-f]+\.png")


def swll_conf():
    try:
        return json.loads(pathlib.Path("swll.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


MM_API = "https://cm.meteoam.it/content/published/api/v1.1/"
MM_TOK = {"airmet": "f2e045c739f841179a0c9601efd7903c", "obs": "107940e81913435895778c08e747ce4b", "swll": "98b13e8e1bae4b9baf957b0062164421", "swh": "a41b6ce975f141c2859c6202515b13fd", "suolo_prev": "910b4338aa294dd9803c6ae32891c531"}
MM_UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36", "Accept": "*/*"}


def _mm_items(key, limit):
    """Elenco degli ultimi elementi di un canale dei contenuti di meteoam.it (dal piu' recente)."""
    tk = MM_TOK[key]
    r = requests.get(f"{MM_API}items?fields=all&limit={limit}&orderBy=fields.date:desc&channelToken={tk}", headers=MM_UA, timeout=15)
    r.raise_for_status()
    return r.json().get("items", [])


def _fv(it, k):
    v = (it.get("fields") or {}).get(k)
    return v.get("value") if isinstance(v, dict) else v


def _shrink(data, maxw=1000):
    """Riduce l'immagine (se Pillow c'e') per tenere leggera la pagina; restituisce (byte, estensione)."""
    try:
        import io
        from PIL import Image
        im = Image.open(io.BytesIO(data))
        im.seek(0)
        im = im.convert("RGB")
        if im.width > maxw:
            im = im.resize((maxw, round(im.height * maxw / im.width)))
        b = io.BytesIO()
        im.save(b, "JPEG", quality=80, optimize=True)
        return b.getvalue(), "jpg"
    except Exception as e:  # noqa: BLE001
        print("Pillow non disponibile o immagine non leggibile:", str(e)[:80])
        return data, ("gif" if data[:3] == b"GIF" else "png" if data[:4] == b"\x89PNG" else "jpg")


def _chart_dir():
    return _cdir(False) / "charts"


def _nm_xy(lat, lon):
    return ((lon - CENTER[1]) * math.cos(math.radians(CENTER[0])) * 60, (lat - CENTER[0]) * 60)


def _sig_dist(coords):
    """Distanza in NM tra LIRU e l'area del SIGMET (0 se LIRU e' dentro)."""
    P = [_nm_xy(c["lat"], c["lon"]) for c in coords]
    if len(P) < 3:
        return min((math.hypot(x, y) for x, y in P), default=999)
    ins = False
    for (x1, y1), (x2, y2) in zip(P, P[1:] + P[:1]):
        if (y1 > 0) != (y2 > 0) and 0 < (x2 - x1) * (0 - y1) / (y2 - y1) + x1:
            ins = not ins
    if ins:
        return 0.0
    best = 999.0
    for (x1, y1), (x2, y2) in zip(P, P[1:] + P[:1]):
        for k in range(21):
            t = k / 20
            best = min(best, math.hypot(x1 + t * (x2 - x1), y1 + t * (y2 - y1)))
    return best


def fetch_sigmets(now):
    """SIGMET validi della FIR di Roma (LIRR) da aviationweather.gov, con distanza da LIRU."""
    r = requests.get("https://aviationweather.gov/api/data/isigmet?format=json&loc=eur", headers=MM_UA, timeout=20)
    r.raise_for_status()
    out = []
    t = now.timestamp()
    for x in r.json():
        if x.get("firId") != "LIRR" or (x.get("validTimeTo") or 0) < t:
            continue
        co = x.get("coords") or []
        out.append({"id": f'{x.get("seriesId")}-{x.get("validTimeFrom")}', "hz": x.get("hazard"), "q": x.get("qualifier"), "f": x.get("validTimeFrom"), "to": x.get("validTimeTo"),
                    "top": x.get("top"), "base": x.get("base"), "raw": (x.get("rawSigmet") or "").replace("\n", " "), "co": [[c["lat"], c["lon"]] for c in co],
                    "d": round(_sig_dist(co), 0) if co else None})
    return out


def _lvl(raw):
    """Quote (base/tetto) estratte dal testo di un SIGMET/AIRMET, es. 'FL050/120', 'SFC/FL100', 'TOP FL250'."""
    b = re.sub(r"\s+", " ", raw or "")
    u = r"(?:SFC|GND|FL\s?\d{2,3}|\d{3,5}\s?(?:FT|M)|\d{3})"
    m = re.search(r"\b(" + u + r")\s?/\s?(" + u + r")\b", b)
    if m and not re.fullmatch(r"\d{3}", m.group(1)) or (m and re.fullmatch(r"\d{3}", m.group(1)) and re.search(r"FL\s?\d{3}\s?/\s?\d{3}", b)):
        a, c = m.group(1).replace(" ", ""), m.group(2).replace(" ", "")
        if re.fullmatch(r"\d{3}", c):
            c = "FL" + c
        if re.fullmatch(r"\d{3}", a):
            a = "FL" + a
        return a + "/" + c
    m = re.search(r"\b(TOP (?:ABV )?FL\s?\d{2,3}|(?:ABV|BLW) FL\s?\d{2,3}|TOPS? (?:ABV )?FL\s?\d{2,3})", b)
    if m:
        return m.group(1).replace("TOPS", "TOP").replace("FL ", "FL")
    return ""


def _ll(m):
    return (int(m.group(2)) + int(m.group(3)) / 60) * (1 if m.group(1) == "N" else -1), (int(m.group(5)) + int(m.group(6)) / 60) * (1 if m.group(4) == "E" else -1)


_COMP = {"N": 0, "NNE": 22.5, "NE": 45, "ENE": 67.5, "E": 90, "ESE": 112.5, "SE": 135, "SSE": 157.5, "S": 180, "SSW": 202.5, "SW": 225,
         "WSW": 247.5, "W": 270, "WNW": 292.5, "NW": 315, "NNW": 337.5}
FIR_BOX = (34.8, 44.2, 5.8, 19.4)  # lat min, lat max, lon min, lon max: riquadro approssimato attorno alla FIR di Roma


def _half_plane(a, b, brg):
    """Poligono (lat, lon) del lato della retta a-b rivolto verso la direzione brg (gradi), ritagliato nel riquadro della FIR."""
    k = math.cos(math.radians(41.0))
    la0, la1, lo0, lo1 = FIR_BOX
    poly = [(la0, lo0), (la0, lo1), (la1, lo1), (la1, lo0)]
    ax, ay, bx, by = a[1] * k, a[0], b[1] * k, b[0]
    dx, dy = bx - ax, by - ay
    nx, ny = -dy, dx
    vx, vy = math.sin(math.radians(brg)), math.cos(math.radians(brg))
    if nx * vx + ny * vy < 0:
        nx, ny = -nx, -ny
    f = lambda p: (p[1] * k - ax) * nx + (p[0] - ay) * ny
    out = []
    for i, p in enumerate(poly):
        q = poly[(i + 1) % len(poly)]
        fp, fq = f(p), f(q)
        if fp >= 0:
            out.append(p)
        if (fp >= 0) != (fq >= 0):
            t = fp / (fp - fq)
            out.append((p[0] + t * (q[0] - p[0]), p[1] + t * (q[1] - p[1])))
    return [[round(x, 3), round(y, 3)] for x, y in out]


def fetch_airmets(now):
    """AIRMET validi della FIR di Roma (LIRR) dal canale testi di meteoam.it."""
    its = _mm_items("airmet", 30)
    out, cnl = [], set()
    t = now.timestamp()
    for it in its:
        b = _fv(it, "body") or ""
        b1 = re.sub(r"\s+", " ", b)
        m = re.search(r"(LIRR|LIMM) AIRMET (\d+) VALID (\d{6})/(\d{6})", b1)
        if not m or m.group(1) != "LIRR":
            continue
        try:
            ed = dt.datetime.fromisoformat(str(_fv(it, "enddate")).replace("Z", "+00:00")).timestamp()
            sd = dt.datetime.fromisoformat(str(_fv(it, "startdate")).replace("Z", "+00:00")).timestamp()
        except (TypeError, ValueError):
            continue
        if re.search(r"CNL AIRMET (\d+)", b1):
            cnl.add(re.search(r"CNL AIRMET (\d+)", b1).group(1))
            continue
        co = [{"lat": a, "lon": o} for a, o in (_ll(x) for x in re.finditer(r"(N|S)(\d{2})(\d{2}) (E|W)(\d{3})(\d{2})", b1))]
        hz = re.search(r"FIR (.*?) (?:FCST|OBS )", b1)
        poly = [[c["lat"], c["lon"]] for c in co]
        ln = re.search(r"\b([NSEW]{1,3}) OF LINE (?:(N|S)(\d{2})(\d{2}) (E|W)(\d{3})(\d{2})) - (?:(N|S)(\d{2})(\d{2}) (E|W)(\d{3})(\d{2}))", b1)
        if ln and ln.group(1) in _COMP and len(co) >= 2:
            poly = _half_plane((co[0]["lat"], co[0]["lon"]), (co[1]["lat"], co[1]["lon"]), _COMP[ln.group(1)])
        elif re.search(r"ENTIRE FIR", b1):
            la0, la1, lo0, lo1 = FIR_BOX
            poly = [[la0, lo0], [la0, lo1], [la1, lo1], [la1, lo0]]
        pc = [{"lat": p[0], "lon": p[1]} for p in poly]
        out.append({"id": m.group(2), "hz": (hz.group(1) if hz else "AIRMET"), "q": "", "f": sd, "to": ed, "top": None, "base": None, "raw": b1.strip(" ="),
                    "co": poly, "d": (0.0 if re.search(r"ENTIRE FIR", b1) else round(_sig_dist(pc), 0)) if pc else None})
    return [x for x in out if x["id"] not in cnl and x["to"] >= t]


def _state(name, fn, now):
    p = _chart_dir() / name
    old = {}
    try:
        old = json.loads(p.read_text())
    except (OSError, ValueError):
        pass
    try:
        lst = fn(now)
        old = {"ts": now.timestamp(), "l": lst}
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(old))
    except Exception as e:  # noqa: BLE001
        print(name, "non scaricato:", str(e)[:100])
    return [x for x in old.get("l", []) if (x.get("to") or 0) >= now.timestamp()], old.get("ts")


def sigmets_state(now):
    """Elenco SIGMET con ripiego sull'ultima copia; ritorna (lista, aggiornato_alle_epoch)."""
    p = _chart_dir() / "sigmet.json"
    old = {}
    try:
        old = json.loads(p.read_text())
    except (OSError, ValueError):
        pass
    try:
        lst = fetch_sigmets(now)
        old = {"ts": now.timestamp(), "l": lst}
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(old))
    except Exception as e:  # noqa: BLE001
        print("SIGMET non scaricati:", str(e)[:100])
    return [x for x in old.get("l", []) if (x.get("to") or 0) >= now.timestamp()], old.get("ts")


def _isole():
    """Anelli delle isole (Sicilia, Sardegna, Corsica, isole minori): tutti i poligoni di terra tranne la terraferma."""
    try:
        return json.loads((DOCS / "italia2.json").read_text())["data"].get("land", [])[1:]
    except (OSError, ValueError, KeyError):
        return []


def draw_sigmet_map(sigs, now, airs=()):
    """Mappa dei SIGMET della FIR di Roma con LIRU e il cerchio di 50 NM. Ritorna il nome del file o None."""
    try:
        import numpy as np
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        coast = json.loads((DOCS / "italia.json").read_text())["data"]["coast"]
        isole = _isole()
    except Exception as e:  # noqa: BLE001
        print("Mappa SIGMET non disegnabile:", str(e)[:80])
        return None
    fig = plt.figure(figsize=(7.2, 6.0), dpi=100)
    ax = fig.add_axes([0.01, 0.01, 0.98, 0.91])
    for ln in coast:
        ax.plot([p[0] for p in ln], [p[1] for p in ln], color="#444", lw=0.8)
    for rg in isole:
        ax.add_patch(plt.Polygon([(p[0], p[1]) for p in rg], closed=True, fill=False, ec="#444", lw=0.8))
    th = np.linspace(0, 2 * math.pi, 120)
    ax.plot(CENTER[1] + 50 / 60 / math.cos(math.radians(CENTER[0])) * np.cos(th), CENTER[0] + 50 / 60 * np.sin(th), color="#c8102e", lw=1.3, ls="--")
    ax.plot([CENTER[1]], [CENTER[0]], "o", color="#c8102e", ms=5)
    ax.text(CENTER[1] - 0.6, CENTER[0] - 1.1, "LIRU 50 NM", fontsize=8, color="#c8102e", weight="bold")
    for x in sigs:
        co = x.get("co") or []
        if len(co) >= 3:
            near = x.get("d") is not None and x["d"] <= 50
            ax.fill([c[1] for c in co], [c[0] for c in co], color="#e8302a" if near else "#f0a030", alpha=0.45, ec="#8a0f1c", lw=1)
            ax.text(sum(c[1] for c in co) / len(co), sum(c[0] for c in co) / len(co), f'{x.get("hz")}\n{x["id"].split("-")[0]}', ha="center", va="center", fontsize=8, weight="bold")
    for x in airs:
        co = x.get("co") or []
        if len(co) >= 3:
            ax.fill([c[1] for c in co], [c[0] for c in co], color="#2f6fd0", alpha=0.35, ec="#1f4e9c", lw=1, hatch="//")
            ax.text(sum(c[1] for c in co) / len(co), sum(c[0] for c in co) / len(co), f'AIRMET\n{x["id"]}', ha="center", va="center", fontsize=8, weight="bold", color="#1f3a7a")
    ax.set_xlim(6, 19)
    ax.set_ylim(35.5, 46.5)
    ax.set_aspect(1 / math.cos(math.radians(41)))
    ax.set_xticks([])
    ax.set_yticks([])
    fig.text(0.5, 0.965, "SIGMET e AIRMET validi - FIR Roma (LIRR)", ha="center", fontsize=10, weight="bold", color="#8a0f1c")
    fig.text(0.5, 0.93, "SIGMET: rosso entro 50 NM da LIRU, arancio resto FIR; AIRMET: azzurro - " + now.strftime("%d %H:%MZ"), ha="center", fontsize=8.5, color="#444")
    d = _chart_dir()
    d.mkdir(parents=True, exist_ok=True)
    fig.savefig(d / "sigm.png", dpi=100)
    plt.close(fig)
    return "sigm.png"


_COAST = []


def mini_map_svg(co, near=False, blue=False):
    """Mini mappa in SVG (costa + area del messaggio + LIRU con cerchio di 50 NM), da mettere sotto ogni SIGMET/AIRMET."""
    global _COAST
    if len(co) < 3:
        return ""
    if not _COAST:
        try:
            _COAST = json.loads((DOCS / "italia.json").read_text())["data"]["coast"]
        except (OSError, ValueError, KeyError):
            _COAST = []
    la = [c[0] for c in co]
    lo = [c[1] for c in co]
    mla, mlo = (min(la) + max(la)) / 2, (min(lo) + max(lo)) / 2
    half = max((max(la) - min(la)) / 2 + 0.8, 1.6)
    k = math.cos(math.radians(mla))
    halfx = max((max(lo) - min(lo)) / 2 + 0.8 / k, 1.6 / k, half / k)
    x0, x1, y0, y1 = mlo - halfx, mlo + halfx, mla - half, mla + half
    W = 300.0
    H = W * (y1 - y0) / ((x1 - x0) * k)
    px = lambda lon_: (lon_ - x0) / (x1 - x0) * W
    py = lambda lat_: (y1 - lat_) / (y1 - y0) * H
    out = [f'<svg viewBox="0 0 {W:.0f} {H:.0f}" width="100%" style="max-width:340px;background:#eef3f8;border-radius:8px;box-shadow:0 0 0 1px #d5dbe2;margin-top:6px" xmlns="http://www.w3.org/2000/svg">']
    for ln in _COAST:
        seg = []
        for p in ln:
            if x0 - 0.5 <= p[0] <= x1 + 0.5 and y0 - 0.5 <= p[1] <= y1 + 0.5:
                seg.append(f"{px(p[0]):.1f},{py(p[1]):.1f}")
            elif len(seg) > 1:
                out.append(f'<polyline points="{" ".join(seg)}" fill="none" stroke="#555" stroke-width="1"/>')
                seg = []
            else:
                seg = []
        if len(seg) > 1:
            out.append(f'<polyline points="{" ".join(seg)}" fill="none" stroke="#555" stroke-width="1"/>')
    for rg in _isole():
        if any(x0 - 0.5 <= p[0] <= x1 + 0.5 and y0 - 0.5 <= p[1] <= y1 + 0.5 for p in rg):
            out.append(f'<polygon points="{" ".join(f"{px(p[0]):.1f},{py(p[1]):.1f}" for p in rg)}" fill="none" stroke="#555" stroke-width="1"/>')
    col, ec = ("#2f6fd0", "#1f4e9c") if blue else (("#e8302a", "#8a0f1c") if near else ("#f0a030", "#8a5a00"))
    out.append(f'<polygon points="{" ".join(f"{px(c[1]):.1f},{py(c[0]):.1f}" for c in co)}" fill="{col}" fill-opacity="0.4" stroke="{ec}" stroke-width="1.6"/>')
    if x0 < CENTER[1] < x1 and y0 < CENTER[0] < y1:
        out.append(f'<ellipse cx="{px(CENTER[1]):.1f}" cy="{py(CENTER[0]):.1f}" rx="{50 / 60 / k / (x1 - x0) * W:.1f}" ry="{50 / 60 / (y1 - y0) * H:.1f}" fill="none" stroke="#c8102e" stroke-width="1.2" stroke-dasharray="4 3"/>')
        out.append(f'<circle cx="{px(CENTER[1]):.1f}" cy="{py(CENTER[0]):.1f}" r="3" fill="#c8102e"/><text x="{px(CENTER[1]) + 5:.1f}" y="{py(CENTER[0]) - 4:.1f}" font-size="9" font-weight="bold" fill="#c8102e">LIRU</text>')
    out.append("</svg>")
    return "".join(out)


def sigmet_html(sigs, ts, now, kind="SIGMET"):
    """Sezione di testo con i SIGMET validi per la FIR di Roma e quanto distano da LIRU."""
    HZ = {"TS": ("temporale", "thunderstorm", "orage", "tormenta"), "TURB": ("turbolenza", "turbulence", "turbulence", "turbulencia"), "ICE": ("ghiaccio", "icing", "givrage", "engelamiento"),
          "MTW": ("onde orografiche", "mountain waves", "ondes orographiques", "ondas orográficas"), "VA": ("cenere vulcanica", "volcanic ash", "cendres volcaniques", "ceniza volcánica"),
          "GR": ("grandine", "hail", "grêle", "granizo"), "SEV TURB": ("turbolenza forte", "severe turbulence", "forte turbulence", "turbulencia fuerte")}
    stale = ts is None or (now.timestamp() - ts) > 3600
    if ts is None:
        return '<div class="s mut">' + T4(f"{kind} non disponibili in questo momento.", f"{kind} not available right now.", f"{kind} indisponibles pour le moment.", f"{kind} no disponibles por ahora.") + "</div>"
    out = ""
    for x in sorted(sigs, key=lambda z: z["d"] if z["d"] is not None else 999):
        d = x["d"]
        near = d is not None and d <= 50
        hz = HZ.get(x["hz"], (x["hz"] or "?",) * 4)
        a, b = dt.datetime.fromtimestamp(x["f"], dt.timezone.utc), dt.datetime.fromtimestamp(x["to"], dt.timezone.utc)
        fl = f' · FL{x["top"] // 100}' if x.get("top") else ""
        where = (T4("interessa l'area di LIRU", "affects the LIRU area", "concerne la zone de LIRU", "afecta el área de LIRU") if near else
                 T4(f"a circa {d:.0f} NM da LIRU", f"about {d:.0f} NM from LIRU", f"à environ {d:.0f} NM de LIRU", f"a unos {d:.0f} NM de LIRU")) if d is not None else ""
        out += (f'<div class="of-p c{3 if near else 1}"><b>{kind} {html.escape(str(x["id"]).split("-")[0])}</b> · ' + T4(*hz) + f' · {a:%H:%M}–{b:%H:%M}Z{fl}<br><b>{where}</b>'
                f'<div class="mut" style="font-size:11px;margin-top:3px">{html.escape(x["raw"])}</div>{mini_map_svg(x.get("co") or [], near, kind == "AIRMET")}</div>')
    if not out:
        out = '<div class="of-p c0">' + (T4("Nessun SIGMET valido per la FIR di Roma (LIRR).", "No valid SIGMET for the Rome FIR (LIRR).", "Aucun SIGMET valide pour la FIR de Rome (LIRR).", "Ningún SIGMET válido para la FIR de Roma (LIRR).") if kind == "SIGMET" else
                                         T4("Nessun AIRMET pubblicato per la FIR di Roma (LIRR).", "No AIRMET published for the Rome FIR (LIRR).", "Aucun AIRMET publié pour la FIR de Rome (LIRR).", "Ningún AIRMET publicado para la FIR de Roma (LIRR).")) + "</div>"
    if stale:
        out += '<div class="s mut">' + T4("Attenzione: elenco non aggiornato di recente.", "Warning: list not refreshed recently.", "Attention : liste non actualisée récemment.", "Atención: lista no actualizada recientemente.") + "</div>"
    return out


def fetch_charts(old=None):
    """Carte ufficiali (Aeronautica Militare): pressione al suolo prevista (ECMWF), SIGMET e AIRMET in grafico, SWH alto livello (Met Office).
    Scarica solo se c'e' un elemento nuovo; ogni voce e' indipendente, se una fallisce resta la vecchia."""
    old = old or {}
    out = dict(old)
    d = _chart_dir()
    d.mkdir(parents=True, exist_ok=True)
    now = dt.datetime.now(dt.timezone.utc)
    plan = []
    try:
        its = _mm_items("suolo_prev", 40)
        cand = []
        for it in its:
            if "EURATL_PPTT" not in (it.get("name") or ""):
                continue
            f = _fv(it, "forecastdate")
            try:
                t = dt.datetime.fromisoformat(str(f).replace("Z", "+00:00"))
            except (TypeError, ValueError):
                continue
            cand.append((abs((t - now).total_seconds()), it, t))
        if cand:
            _, it, t = min(cand, key=lambda x: x[0])
            plan.append(("sfc", "suolo_prev", it, t.strftime("%Y-%m-%dT%H:%MZ")))
    except Exception as e:  # noqa: BLE001
        print("Carta al suolo:", str(e)[:100])
    for key, tok, pref in (("swh", "swh", "SWM-AreaEUR"), ("obs", "obs", "TBAC")):
        try:
            its = _mm_items(tok, 30)
            it = next((i for i in its if pref in (i.get("name") or "")), None)
            if it:
                plan.append((key, tok, it, str(_fv(it, "date") or it.get("createdDate") or "")[:16] + "Z"))
        except Exception as e:  # noqa: BLE001
            print("Carta", key, str(e)[:100])
    try:
        its = [i for i in _mm_items("obs", 150) if "EUROPA_ASEU" in (i.get("name") or "")]
        if its:
            it = max(its, key=lambda i: (str(_fv(i, "date") or i.get("createdDate") or ""), i.get("name") or ""))
            plan.append(("fronts", "obs", it, str(_fv(it, "date") or it.get("createdDate") or "")[:16] + "Z"))
    except Exception as e:  # noqa: BLE001
        print("Carta fronti:", str(e)[:100])
    for key, tok, it, valid in plan:
        try:
            cur = old.get(key) or {}
            if cur.get("id") == it["id"] and any(d.glob(key + ".*")):
                continue
            g = requests.get(f"{MM_API}assets/{it['id']}/native?channelToken={MM_TOK[tok]}", headers=MM_UA, timeout=25)
            g.raise_for_status()
            data, ext = _shrink(g.content)
            for o in d.glob(key + ".*"):
                o.unlink()
            (d / f"{key}.{ext}").write_bytes(data)
            out[key] = {"id": it["id"], "f": f"{key}.{ext}", "t": valid, "n": it.get("name") or ""}
            print("Carta", key, "aggiornata:", it.get("name"))
        except Exception as e:  # noqa: BLE001
            print("Carta", key, "non scaricata:", str(e)[:100])
    return out


GAF_OFF = (0, 3, 6, 9)


def _gx(x, y):
    """Punto dell'immagine delle aree GAFOR (pixel) -> (lat, lon): ricavato da Sardegna e Sicilia, vale solo come stima."""
    lon = 8.13 + (x - 352) / 68.0
    md = lambda la: math.degrees(math.log(math.tan(math.pi / 4 + math.radians(la) / 2)))
    m = md(38.86) + (850 - y) / 68.0
    return round(math.degrees(2 * math.atan(math.exp(math.radians(m))) - math.pi / 2), 3), round(lon, 3)


_GP = {1: [(433, 33), (640, 80), (445, 265), (375, 230), (300, 122)], 2: [(640, 80), (738, 240), (692, 313), (445, 265)],
       13: [(187, 192), (300, 122), (375, 230), (445, 265), (268, 398), (247, 300)], 3: [(445, 265), (692, 313), (767, 408), (625, 408)],
       12: [(445, 265), (268, 398), (283, 445), (370, 445), (470, 510), (615, 600), (612, 515)], 4: [(445, 265), (625, 408), (690, 410), (690, 515), (612, 515)],
       6: [(612, 515), (780, 515), (825, 612), (615, 625)], 5: [(690, 410), (767, 408), (850, 510), (1015, 585), (1055, 675), (825, 612), (780, 515), (690, 515)],
       7: [(795, 617), (1055, 675), (1075, 800), (1003, 860)], 8: [(615, 625), (795, 617), (1003, 860), (862, 1005)],
       9: [(615, 625), (862, 1005), (845, 1015), (845, 1200), (580, 1225), (535, 1075)], 10: [(470, 510), (615, 600), (535, 1075), (415, 1025), (410, 850), (362, 780)],
       11: [(175, 610), (362, 780), (470, 510), (370, 445), (283, 445), (268, 398), (247, 300), (187, 192), (175, 200)]}
GAFOR_CIRC = {1: (455, 117), 2: (611, 206), 13: (303, 244), 3: (651, 355), 12: (455, 402), 11: (283, 537), 4: (638, 462), 6: (709, 567), 5: (876, 577),
              10: (502, 745), 7: (973, 718), 8: (842, 791), 9: (702, 990)}
GAFOR_AREAS = {n: [_gx(x, y) for x, y in p] for n, p in _GP.items()}


def _pip(x, y, poly):
    """Punto (lon x, lat y) dentro un poligono di coppie (lat, lon)."""
    ins = False
    for (la1, lo1), (la2, lo2) in zip(poly, poly[1:] + poly[:1]):
        if (la1 > y) != (la2 > y) and x < (lo2 - lo1) * (y - la1) / (la2 - la1) + lo1:
            ins = not ins
    return ins


def fetch_fictitious(now, force=()):
    """Carte FITTIZIE disegnate dal cruscotto con i dati dei modelli (Open-Meteo), per quando mancano quelle ufficiali:
    sfc_f = pressione al suolo (isobare ogni 2 hPa, A/B); sw_f = tempo significativo (nubi basse, precipitazione, CAPE)."""
    import numpy as np
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    lats, lons = [35.5 + i for i in range(12)], [6.0 + j for j in range(14)]
    pts = [(a, o) for a in lats for o in lons]
    P, CL, PR, CA, VI, TT_, TD_, SER = {}, {}, {}, {}, {}, {}, {}, {}
    ti = None
    for k in range(0, len(pts), 45):
        ch = pts[k:k + 45]
        r = requests.get("https://api.open-meteo.com/v1/forecast", timeout=40, params={
            "latitude": ",".join(str(a) for a, _ in ch), "longitude": ",".join(str(o) for _, o in ch),
            "hourly": "pressure_msl,cloud_cover_low,precipitation,cape,visibility,temperature_2m,dew_point_2m", "forecast_days": 2, "timezone": "UTC"})
        r.raise_for_status()
        js = r.json()
        js = js if isinstance(js, list) else [js]
        for (a, o), j in zip(ch, js):
            h = j["hourly"]
            if ti is None:
                ref = now.strftime("%Y-%m-%dT%H:00")
                ti = next((i for i, t in enumerate(h["time"]) if t >= ref), 0)
                tlab = h["time"][ti][:13].replace("T", " ") + "Z"
            P[(a, o)], CL[(a, o)], PR[(a, o)], CA[(a, o)] = (h["pressure_msl"][ti], h["cloud_cover_low"][ti], h["precipitation"][ti], h["cape"][ti])
            VI[(a, o)], TT_[(a, o)], TD_[(a, o)] = h["visibility"][ti], h["temperature_2m"][ti], h["dew_point_2m"][ti]
            SER[(a, o)] = [{"vi": h["visibility"][min(ti + k, len(h["time"]) - 1)], "T": h["temperature_2m"][min(ti + k, len(h["time"]) - 1)], "Td": h["dew_point_2m"][min(ti + k, len(h["time"]) - 1)],
                            "cl": h["cloud_cover_low"][min(ti + k, len(h["time"]) - 1)], "pr": h["precipitation"][min(ti + k, len(h["time"]) - 1)]} for k in GAF_OFF]
            if ti is not None and "gt" not in SER:
                SER["gt"] = [h["time"][min(ti + k, len(h["time"]) - 1)][11:13] for k in GAF_OFF]
    grid = lambda D: np.array([[D[(a, o)] if D[(a, o)] is not None else np.nan for o in lons] for a in lats], dtype=float)
    coast = json.loads((DOCS / "italia.json").read_text())["data"]["coast"]
    isole = json.loads((DOCS / "italia2.json").read_text())["data"].get("land", [])[1:]
    X, Y = np.meshgrid(lons, lats)

    def base(title):
        fig = plt.figure(figsize=(7.2, 6.2), dpi=110)
        ax = fig.add_axes([0.01, 0.01, 0.98, 0.90])
        for ln in coast:
            ax.plot([p[0] for p in ln], [p[1] for p in ln], color="#444", lw=0.8)
        for rg in isole:
            ax.add_patch(plt.Polygon([(p[0], p[1]) for p in rg], closed=True, fill=False, ec="#444", lw=0.8))
        ax.set_xlim(6, 19)
        ax.set_ylim(35.5, 46.5)
        ax.set_aspect(1 / math.cos(math.radians(41)))
        ax.set_xticks([])
        ax.set_yticks([])
        ax.plot([12.59], [41.95], "o", color="#c8102e", ms=5)
        ax.text(12.7, 42.05, "LIRU", fontsize=8, color="#c8102e", weight="bold")
        fig.text(0.5, 0.965, title, ha="center", fontsize=10, weight="bold", color="#8a0f1c")
        fig.text(0.5, 0.925, "CARTA FITTIZIA dal modello - non ufficiale - " + tlab, ha="center", fontsize=8.5, color="#444")
        return fig, ax

    res = {}
    if "sfc_f" in force or not force:
        Z = grid(P)
        up = lambda A: np.array([np.interp(np.linspace(0, A.shape[1] - 1, A.shape[1] * 4 - 3), range(A.shape[1]), r) for r in A])
        Z2 = up(up(Z).T).T
        X2, Y2 = np.meshgrid(np.linspace(6, 19, Z2.shape[1]), np.linspace(35.5, 46.5, Z2.shape[0]))
        fig, ax = base("Pressione al suolo (hPa) - stima del modello")
        lv = list(range(int(np.nanmin(Z2) // 2 * 2), int(np.nanmax(Z2)) + 3, 2))
        cs = ax.contour(X2, Y2, Z2, levels=lv, colors="#1f4e9c", linewidths=1.1)
        ax.clabel(cs, fmt="%d", fontsize=7)
        zi = np.nanargmax(Z), np.nanargmin(Z)
        for idx, lab, col in ((zi[0], "A", "#1f4e9c"), (zi[1], "B", "#c8102e")):
            a, o = np.unravel_index(idx, Z.shape)
            ax.text(lons[o], lats[a], f"{lab}\n{Z[a, o]:.0f}", ha="center", va="center", fontsize=11, weight="bold", color=col)
        res["sfc_f"] = fig
    if "sw_f" in force or not force:
        fig, ax = base("Tempo significativo basso livello - stima del modello")
        ax.pcolormesh(X, Y, grid(CL), cmap="Greys", vmin=0, vmax=140, shading="nearest", alpha=0.55)
        R = grid(PR)
        ax.contourf(X, Y, np.nan_to_num(R), levels=[0.1, 1, 4, 100], colors=["#9ad0f5", "#3b8fe0", "#1b4fa8"], alpha=0.75)
        C = grid(CA)
        for a in range(len(lats)):
            for o in range(len(lons)):
                if C[a, o] >= 500:
                    ax.plot(lons[o], lats[a], marker="*", color="#d4001a", ms=11 if C[a, o] < 1500 else 15, mec="white", mew=0.6)
        ax.text(6.2, 35.7, "grigio = nubi basse   azzurro/blu = pioggia debole/moderata/forte   stella rossa = CAPE >= 500 J/kg (temporali possibili)", fontsize=6, color="#222", bbox=dict(fc="white", ec="none", alpha=0.8))
        res["sw_f"] = fig
    if "gafor_f" in force or not force:
        COL = GAF_COL
        cls_cell = lambda e: gafor_ck(None if e["vi"] is None else (min(e["vi"], 4000) if (e["pr"] or 0) >= 2.5 else min(e["vi"], 7000) if (e["pr"] or 0) >= 0.3 else e["vi"]),
                                      None if (e["cl"] or 0) < 50 or e["T"] is None or e["Td"] is None else (e["T"] - e["Td"]) * 400)
        tab = {}
        for n_, poly in GAFOR_AREAS.items():
            cx, cy = sum(p[1] for p in poly) / len(poly), sum(p[0] for p in poly) / len(poly)
            cells = [(la_, lo_) for la_ in lats for lo_ in lons if _pip(lo_, la_, poly)]
            cells.append(min(((la_, lo_) for la_ in lats for lo_ in lons), key=lambda c: (c[0] - cy) ** 2 + (c[1] - cx) ** 2))
            row = []
            for k in range(len(GAF_OFF)):
                cs_ = sorted(cls_cell(SER[c][k]) for c in set(cells))
                row.append(cs_[min(len(cs_) - 1, int(len(cs_) * 0.8))])
            tab[n_] = row
        land = json.loads((DOCS / "italia2.json").read_text())["data"].get("land", [])
        fig = plt.figure(figsize=(6.6, 7.4), dpi=110)
        ax = fig.add_axes([0.0, 0.0, 1.0, 0.93])
        ax.set_facecolor("#5b8aa5")
        ax.add_patch(plt.Rectangle((4.0, 43.1), 2.05, 5, fc="#27324a", lw=0))
        ax.add_patch(plt.Rectangle((4.0, 33.0), 7.4, 2.35, fc="#27324a", lw=0))
        ax.add_patch(plt.Rectangle((18.9, 41.9), 1.0, 6, fc="#27324a", lw=0))
        ax.add_patch(plt.Rectangle((4.0, 47.2), 16, 1, fc="#27324a", lw=0))
        for rg in land:
            ax.add_patch(plt.Polygon([(p[0], p[1]) for p in rg], closed=True, fc="#27324a", ec="#3a4863", lw=0.4))
        for n_, poly in GAFOR_AREAS.items():
            ax.add_patch(plt.Polygon([(p[1], p[0]) for p in poly], closed=True, fill=False, ec="white", lw=1.6))
        for n_, (px_, py_) in GAFOR_CIRC.items():
            la_, lo_ = _gx(px_, py_)
            v_ = tab[str(n_)][0] if str(n_) in tab else tab[n_][0]
            c_ = v_ // 10
            ax.scatter([lo_], [la_], s=1250, c=COL[c_], edgecolors="white", linewidths=2, zorder=5)
            ax.text(lo_, la_ + 0.08, str(n_), ha="center", va="center", fontsize=13, weight="bold", color="#fff" if c_ in (1, 3) else "#111", zorder=6)
            ax.text(lo_, la_ - 0.22, GAF_L(v_), ha="center", va="center", fontsize=9, weight="bold", color="#fff" if c_ in (1, 3) else "#111", zorder=6)
        ax.plot([12.5], [41.95], marker="*", color="white", mec="#c8102e", ms=9, zorder=7)
        ax.text(11.6, 41.55, "LIRU", fontsize=7.5, color="white", weight="bold", zorder=7)
        ax.set_xlim(4.8, 19.6)
        ax.set_ylim(34.2, 47.5)
        ax.set_aspect(1 / math.cos(math.radians(41)))
        ax.set_xticks([])
        ax.set_yticks([])
        fig.text(0.5, 0.965, "GAFOR stimato per area (O / D / M / X)", ha="center", fontsize=10.5, weight="bold", color="#8a0f1c")
        fig.text(0.5, 0.935, "CARTA FITTIZIA dal modello - non ufficiale - " + tlab, ha="center", fontsize=8.5, color="#444")
        for i_, (lab, txt) in enumerate((("O", "favorevoli"), ("D", "medie"), ("M", "medie (peggiori)"), ("X", "critiche"))):
            ax.scatter([5.1 + i_ * 3.5], [34.6], s=170, c=COL[i_], edgecolors="white", linewidths=1.2, zorder=6)
            ax.text(5.4 + i_ * 3.5, 34.6, f"{lab} {txt}", fontsize=7.5, va="center", color="white", zorder=6)
        res["gafor_f"] = fig
        (d_ := _chart_dir()).mkdir(parents=True, exist_ok=True)
        (d_ / "gafor.json").write_text(json.dumps({"t": SER.get("gt"), "a": tab, "ep": now.timestamp()}))
    out = {}
    d = _chart_dir()
    for k, fig in res.items():
        fig.savefig(d / f"{k}.png", dpi=110)
        plt.close(fig)
        out[k] = {"id": now.strftime("%d%H%M") + k, "f": f"{k}.png", "t": tlab, "n": "fittizia", "fict": True}
    return out


def publish_charts(meta):
    """Copia le carte dalla cache a docs/charts (cartella non salvata nel repository); toglie dalla lista quelle di cui manca il file."""
    src, dst = _chart_dir(), DOCS / "charts"
    ok = {}
    try:
        dst.mkdir(parents=True, exist_ok=True)
        for k, v in (meta or {}).items():
            f = src / v["f"]
            if not f.exists():
                continue
            if src.resolve() != dst.resolve():
                shutil.copyfile(f, dst / v["f"])
            ok[k] = v
    except Exception as e:  # noqa: BLE001
        print("Pubblicazione carte:", str(e)[:100])
    return ok


def scrape_swll_urls():
    """Indirizzi delle ultime carte SWLL, letti dalla pagina del sito deskaeronautico.it (interfaccia pubblica wp-json)."""
    r = requests.get("https://www.deskaeronautico.it/wp-json/wp/v2/pages?search=swll&per_page=20", headers=MM_UA, timeout=15)
    r.raise_for_status()
    txt = r.text.replace("\\/", "/")
    return sorted(set(re.findall(r"https://www\.deskaeronautico\.it/swll/SWLL_\d{6}_[0-9a-f]+\.png", txt)))


def fetch_swll():
    """Carte SWLL elencate a mano in swll.json ("urls"): [{'v': validita' (epoch s), 'u': indirizzo}]. Nome file: SWLL_GGOOMM_codice.png (giorno, ora, minuto UTC).
    Il sito non permette la lettura automatica delle sue pagine: gli indirizzi si aggiornano a mano."""
    now = dt.datetime.now(dt.timezone.utc)
    out = {}
    urls = []
    sp = _chart_dir() / "swll_urls.json"
    try:
        urls = scrape_swll_urls()
        print("SWLL: indirizzi letti dal sito:", len(urls))
        if urls:
            sp.parent.mkdir(parents=True, exist_ok=True)
            sp.write_text(json.dumps(urls))
    except Exception as e:  # noqa: BLE001
        print("SWLL: lettura automatica non riuscita:", str(e)[:100])
    if not urls:
        try:
            urls = json.loads(sp.read_text())
            print("SWLL: uso l'ultimo elenco salvato:", len(urls))
        except (OSError, ValueError):
            urls = []
    for u in (urls or swll_conf().get("urls", [])):
        m = SWLL_RE2.search(u)
        if not m:
            continue
        d, h, mi = int(m.group(1)), int(m.group(2)), int(m.group(3))
        best = None
        for off in (-1, 0, 1):
            y, mo = now.year, now.month + off
            y, mo = (y - 1, 12) if mo < 1 else (y + 1, 1) if mo > 12 else (y, mo)
            try:
                t = dt.datetime(y, mo, d, h, mi, tzinfo=dt.timezone.utc)
            except ValueError:
                continue
            if best is None or abs((t - now).total_seconds()) < abs((best - now).total_seconds()):
                best = t
        if best:
            out[int(best.timestamp())] = m.group(0)
    print("SWLL: carte trovate:", len(out))
    return [{"v": v, "u": out[v]} for v in sorted(out)]


def _clip_poly(pts, bb):
    """Sutherland-Hodgman: ritaglia un poligono sul rettangolo bb=(x0,y0,x1,y1)."""
    for axis, val, ge in ((0, bb[0], True), (0, bb[2], False), (1, bb[1], True), (1, bb[3], False)):
        out = []
        for a, b in zip(pts, pts[1:] + pts[:1]):
            ina, inb = (a[axis] >= val) == ge or a[axis] == val, (b[axis] >= val) == ge or b[axis] == val
            if ina != inb:
                t = (val - a[axis]) / (b[axis] - a[axis])
                out.append((val, a[1] + t * (b[1] - a[1])) if axis == 0 else (a[0] + t * (b[0] - a[0]), val))
            if inb:
                out.append(b)
        pts = out
        if not pts:
            break
    return pts


def _rdp_ring(ring, eps):
    h = len(ring) // 2
    return _rdp(ring[:h + 1], eps)[:-1] + _rdp(ring[h:] + ring[:1], eps)[:-1]


def fetch_italy():
    """Costa, confini, terre emerse e laghi (Natural Earth) per l'Italia intera. Si scarica una volta sola."""
    import sys
    sys.setrecursionlimit(30000)
    inb = lambda x, y: ITALY_BB[0] <= x <= ITALY_BB[2] and ITALY_BB[1] <= y <= ITALY_BB[3]
    out = {}
    for key, fn in (("coast", "ne_10m_coastline"), ("borders", "ne_10m_admin_0_boundary_lines_land")):
        r = requests.get(NE_URL + fn + ".geojson", timeout=180)
        r.raise_for_status()
        lines = []
        for f in r.json()["features"]:
            g = f["geometry"]
            for line in (g["coordinates"] if g["type"] == "MultiLineString" else [g["coordinates"]]):
                cur = []
                for pt in line:
                    if inb(pt[0], pt[1]):
                        cur.append((pt[0], pt[1]))
                    else:
                        if len(cur) > 1:
                            lines.append(cur)
                        cur = []
                if len(cur) > 1:
                    lines.append(cur)
        out[key] = [[[round(x, 3), round(y, 3)] for x, y in _rdp(l, 0.004)] for l in lines]
    for key, fn in (("land", "ne_10m_land"), ("lakes", "ne_10m_lakes")):
        r = requests.get(NE_URL + fn + ".geojson", timeout=300)
        r.raise_for_status()
        rings = []
        for f in r.json()["features"]:
            g = f["geometry"]
            for poly in (g["coordinates"] if g["type"] == "MultiPolygon" else [g["coordinates"]]):
                ring = [(p[0], p[1]) for p in poly[0]]
                if ring and ring[0] == ring[-1]:
                    ring = ring[:-1]
                if len(ring) < 3 or (key == "lakes" and not any(inb(x, y) for x, y in ring)):
                    continue
                c = _clip_poly(ring, ITALY_BB)
                if len(c) >= 3:
                    c = _rdp_ring(c, 0.006)
                    if len(c) >= 3:
                        rings.append([[round(x, 3), round(y, 3)] for x, y in c])
        out[key] = rings
    return out


UA = "Mozilla/5.0 (compatible; CruscottoLIRU/3.4)"


def fetch_airports():
    """METAR e TAF ufficiali dei campi del menu (aviationweather.gov)."""
    out = {k: {"lat": v[0], "lon": v[1], "metar": "", "taf": ""} for k, v in {**AIRPORT_MENU, "LIRU": CENTER}.items()}
    ids = ",".join(list(AIRPORT_MENU) + ["LIRU"])
    for kind, key, raw, stamp in (("metar", "metar", "rawOb", "obsTime"), ("taf", "taf", "rawTAF", "issueTime")):
        try:
            prm = {"ids": ids, "format": "json"}
            if kind == "metar":
                prm["hours"] = 4
            r = requests.get(f"https://aviationweather.gov/api/data/{kind}", params=prm, timeout=20, headers={"User-Agent": UA})
            try:
                data = r.json()
            except ValueError:
                data = []
            best = {}
            for m in (data if isinstance(data, list) else []):
                if not isinstance(m, dict):
                    continue
                c = m.get("icaoId")
                if c in out and m.get(raw) and str(m.get(stamp, "")) >= str(best.get(c, ("", ""))[0]):
                    best[c] = (m.get(stamp, ""), m[raw])
            for c, (_, txt) in best.items():
                out[c][key] = txt
        except Exception as e:  # noqa: BLE001
            print(f"aeroporti {kind}: {e}")
    return out


LEVEL_VARS = ["temperature_925hPa", "temperature_850hPa", "relative_humidity_925hPa", "relative_humidity_850hPa",
              "wind_speed_925hPa", "wind_speed_850hPa"]
ALT_FT = {925: 2500, 850: 5000, 700: 10000}
RISK = ["NIL", "LGT", "MOD", "SEV"]
RISK_IT = ["Assente", "Leggero", "Moderato", "Forte"]
RISK_EN = ["None", "Light", "Moderate", "Severe"]
CARB = [("", ""), ("possibile", "possible"), ("probabile", "likely"), ("serio", "serious")]



def p_fog(Tc, Td, ws, vis, hour, code=None):
    """Probabilita' di nebbia (%) dal modello: spread T-Td, vento, visibilita', ora del giorno. Euristica indicativa."""
    if Tc is None or Td is None:
        return None
    sp = Tc - Td
    p = 0.75 if sp <= 0.5 else 0.55 if sp <= 1 else 0.35 if sp <= 1.5 else 0.2 if sp <= 2 else 0.08 if sp <= 3 else 0.02
    if ws is not None:
        p *= 1.2 if ws <= 3 else 1.0 if ws <= 6 else 0.6 if ws <= 10 else 0.25
    if vis is not None:
        if vis < 1000:
            p = max(p, 0.9)
        elif vis < 5000:
            p = min(0.95, p * 1.3)
    if hour is not None:
        p *= 1.15 if (hour >= 20 or hour <= 8) else 0.6 if 10 <= hour <= 15 else 1.0
    if code and any(x in code for x in ("RA", "DZ", "SH", "TS")):
        p *= 0.6
    return int(min(0.95, p) * 20 + 0.5) * 5


def p_ice(Tc, Td, ws, code, flight_lvl):
    """Probabilita' (%) di ghiaccio sul velivolo: in volo (livello 0-3 della stima in quota) oppure a terra (brina/precipitazioni che gelano)."""
    fl = {0: 3, 1: 30, 2: 60, 3: 85}.get(flight_lvl, None)
    g = 3
    if Tc is not None:
        sp = None if Td is None else Tc - Td
        if code and any(x in code for x in ("RA", "DZ", "SN")) and Tc <= 1:
            g = 85
        elif Tc <= 0 and sp is not None and sp <= 2:
            g = 80
        elif Tc <= 0 and sp is not None and sp <= 3.5:
            g = 50
        elif Tc <= 3 and sp is not None and sp <= 1.5 and (ws is None or ws < 6):
            g = 45
        elif Tc <= 4 and sp is not None and sp <= 1:
            g = 25
    if fl is None:
        return g, "ground"
    return (fl, "flight") if fl >= g else (g, "ground")


def p_lvl(p):
    return None if p is None else 0 if p < 20 else 1 if p < 40 else 2 if p < 60 else 3


def fetch_levels(points):
    """Temperatura, umidita' e vento a 925/850 hPa (~2500 e ~5000 ft) su LIRU e sui punti entro 50 NM, per ghiaccio e turbolenza."""
    r = requests.get("https://api.open-meteo.com/v1/forecast", timeout=60, params={
        "latitude": ",".join(f"{q['lat']:.3f}" for q in points), "longitude": ",".join(f"{q['lon']:.3f}" for q in points),
        "hourly": ",".join(LEVEL_VARS), "models": MODEL, "wind_speed_unit": "kn", "timezone": "UTC", "forecast_hours": 8})
    if r.status_code != 200:
        raise RuntimeError(f"Open-Meteo {r.status_code}: {r.text[:200]}")
    d = r.json()
    return [x["hourly"] for x in (d if isinstance(d, list) else [d])]


def _risk_point(center, lev):
    """Stima (euristica) di ghiaccio, carburatore e turbolenza per un punto, dal suolo a ~5000 ft, nelle prossime ore. Indicativa."""
    idx = {t: i for i, t in enumerate(lev["time"])} if lev and lev.get("time") else {}
    ice, turb, carb, have_up = [None, None], [0, None], [0, None], False
    for h in center["hrs"][:HORIZON_H]:
        j = idx.get(h["t"])

        def g(k):
            arr = lev.get(k) if lev else None
            return arr[j] if arr is not None and j is not None and j < len(arr) else None
        code, T2, Td2 = h["ph"], h["T"], h["Td"]
        for p in (925, 850):                                         # ghiaccio nello strato suolo-5000 ft: nube con T tra 0 e -20
            Tp, RH = g(f"temperature_{p}hPa"), g(f"relative_humidity_{p}hPa")
            if Tp is None or RH is None:
                continue
            have_up = True
            if not (-20 <= Tp <= 0.5) or RH < 85:
                continue
            lv = 1
            if RH >= 92 and -12 <= Tp <= -1:
                lv = 2
            if RH >= 95 and -10 <= Tp <= -1 and code and any(x in code for x in ("RA", "DZ", "SH")):
                lv = 3
            if ice[0] is None or lv > ice[0]:
                ice = [lv, T(f"{Tp:.0f} °C a {p} hPa (~{ALT_FT[p]} ft), UR {RH:.0f}%", f"{Tp:.0f} °C at {p} hPa (~{ALT_FT[p]} ft), RH {RH:.0f}%")]
        if T2 is not None and T2 <= 1 and code in ("DZ", "-DZ"):     # pioggerella che gela
            if ice[0] is None or 3 > ice[0]:
                ice = [3, T("Pioggerella con T al suolo ≤ 1 °C: ghiaccio da precipitazione che gela", "Drizzle with surface T ≤ 1 °C: freezing precipitation icing")]
        if T2 is not None and Td2 is not None and -5 <= T2 <= 28:     # carburatore
            rh2 = max(0, 100 - 5 * max(T2 - Td2, 0))
            lv = 3 if ((code or rh2 >= 95) and 0 <= T2 <= 25) else 2 if (rh2 >= 80 and 0 <= T2 <= 25) else 1 if rh2 >= 60 else 0
            if lv > carb[0]:
                carb = [lv, (T2, Td2, rh2, T("suolo", "surface"))]
        for p in (925, 850):                                         # aria in quota: umidita' relativa e T a ~2500 / ~5000 ft
            Tp, RH = g(f"temperature_{p}hPa"), g(f"relative_humidity_{p}hPa")
            if Tp is None or RH is None or not (-5 <= Tp <= 28):
                continue
            lv = 3 if (RH >= 95 and 0 <= Tp <= 25) else 2 if (RH >= 80 and 0 <= Tp <= 25) else 1 if RH >= 60 else 0
            if lv > carb[0]:
                carb = [lv, (Tp, Tp - (100 - RH) / 5, RH, f"~{ALT_FT[p]} ft")]
        ws, wg = h["ws"], h["wg"]                                    # turbolenza
        c = [(0, None)]
        if wg is not None:
            c.append((0 if wg < 20 else 1 if wg < 30 else 2 if wg < 40 else 3, T(f"Raffiche al suolo {wg:.0f} kt", f"Surface gusts {wg:.0f} kt")))
        for p in (925, 850):
            w = g(f"wind_speed_{p}hPa")
            if w is not None and ws is not None:
                d = w - ws
                c.append((0 if d < 20 else 1 if d < 30 else 2 if d < 40 else 3, T(f"Gradiente di vento suolo-{p} hPa: +{d:.0f} kt", f"Wind gradient surface-{p} hPa: +{d:.0f} kt")))
        cape = center["cape"] or 0
        if code and "TS" in code:
            c.append((3, T("Temporale: turbolenza forte in e vicino ai CB", "Thunderstorm: severe turbulence in and near CB")))
        elif (code and "SH" in code) or cape >= 1000:
            c.append((2, T("Convezione: turbolenza moderata vicino a cumuli e rovesci", "Convection: moderate turbulence near cumulus and showers")))
        elif cape >= 500:
            c.append((1, T("Convezione debole: sobbalzi termici", "Weak convection: thermal bumps")))
        lv, why = max(c, key=lambda x: x[0])
        if lv > turb[0] or turb[1] is None:
            turb = [lv, why]
    if ice[0] is None:
        ice = [0, T("Nessuno strato nuvoloso con T sotto 0 °C", "No cloud layer below 0 °C")] if have_up else [None, T("dati in quota non disponibili", "upper-air data not available")]
    if turb[1] is None:
        turb[1] = T("Nessun fattore significativo", "No significant factors")
    return {"ice": ice, "turb": turb, "carb": carb}


def flight_risks(points, levs, now):
    """Ghiaccio, carburatore e turbolenza dal suolo a ~5000 ft: caso peggiore tra LIRU e i punti entro 50 NM."""
    out = {"ice": [None, None], "turb": [0, None], "carb": [0, None]}
    for i, p in enumerate(points):
        lev = levs[i] if levs and i < len(levs) else None
        r = _risk_point(p, lev)
        where = T("LIRU · suolo (GND)", "LIRU · surface (GND)") if not p.get("ring") else T(f"settore {p.get('sector')}, {p.get('ring')} NM, blocco 0–2000 ft", f"sector {p.get('sector')}, {p.get('ring')} NM, block 0–2000 ft")
        for k in ("ice", "turb", "carb"):
            lv, why = r[k]
            cur = out[k]
            if k == "ice":
                better = cur[1] is None or (lv is not None and (cur[0] is None or lv > cur[0]))
            else:
                better = cur[1] is None or lv > cur[0]
            if better and why is not None:
                out[k] = [lv, why if k == "carb" else f"{why} — {where}"]
            elif better and k != "ice":
                out[k] = [lv, why]
    if out["ice"][0] is None:
        out["ice"] = [None, T("dati in quota non disponibili", "upper-air data not available")]
    if out["turb"][1] is None:
        out["turb"][1] = T("Nessun fattore significativo", "No significant factors")
    return out


def _scale(rows):
    return "".join(f"<div class='sc2'><i style='background:{c}'></i><span>{T(a, b)}</span></div>" for c, a, b in rows)


G_, Y_, O_, R_, N_ = "#43a047", "#e6c200", "#f08a24", "#ef5350", "#7a8794"


def info_dict():
    P = lambda a, b: f"<p>{T(a, b)}</p>"
    return {
        "cape": [T("CAPE · energia convettiva", "CAPE · convective energy"),
                 P("Misura l'energia disponibile per i moti ascendenti. Più è alta, più possono crescere cumuli, rovesci e temporali.",
                   "Measures the energy available for rising air. The higher it is, the more cumulus, showers and thunderstorms can grow.")
                 + _scale([(G_, "< 300 J/kg · basso", "< 300 J/kg · low"), (Y_, "300–1000 · moderato", "300–1000 · moderate"),
                           (O_, "1000–2000 · alto", "1000–2000 · high"), (R_, "> 2000 · molto alto", "> 2000 · very high")])
                 + P("È il valore massimo previsto a LIRU nelle prossime ore (modello ICON-EU). Con CAPE basso i temporali sono comunque possibili lungo i fronti.",
                     "It is the highest value forecast at LIRU in the next hours (ICON-EU model). With low CAPE, thunderstorms are still possible along fronts.")],
        "wind": [T("Vento medio", "Mean wind"),
                 P("Velocità del vento a 10 m dal suolo, in nodi (kt): valore massimo previsto a LIRU nelle prossime ore.",
                   "Wind speed 10 m above ground, in knots (kt): highest value forecast at LIRU in the next hours.")
                 + _scale([(G_, "< 15 kt · debole", "< 15 kt · light"), (Y_, "15–25 · moderato", "15–25 · moderate"),
                           (O_, "25–35 · forte", "25–35 · strong"), (R_, "> 35 · molto forte", "> 35 · very strong")])],
        "gust": [T("Raffiche", "Gusts"),
                 P("Raffiche a 10 m dal suolo, in nodi, massimo nelle prossime ore. Le raffiche forti creano turbolenza meccanica vicino al suolo, soprattutto in decollo e atterraggio.",
                   "Gusts at 10 m above ground, in knots, highest in the next hours. Strong gusts create mechanical turbulence near the ground, especially on take-off and landing.")
                 + _scale([(G_, "< 20 kt · basso", "< 20 kt · low"), (Y_, "20–30 · moderato", "20–30 · moderate"),
                           (O_, "30–40 · alto", "30–40 · high"), (R_, "> 40 · molto alto", "> 40 · very high")])],
        "frz": [T("Zero termico", "Freezing level"),
                P("Quota, in piedi, a cui la temperatura è 0 °C. Sopra questa quota la temperatura è negativa e nelle nubi può formarsi ghiaccio. Più è bassa, più ghiaccio e neve sono vicini al suolo.",
                  "Altitude, in feet, where the temperature is 0 °C. Above it the temperature is below zero and ice can form in cloud. The lower it is, the closer ice and snow are to the ground.")
                + _scale([(R_, "≤ 3000 ft · ghiaccio e neve a bassa quota", "≤ 3000 ft · ice and snow at low level"), (O_, "3000–6000 ft", "3000–6000 ft"),
                          (Y_, "6000–9000 ft", "6000–9000 ft"), (G_, "> 9000 ft", "> 9000 ft")])],
        "clouds": [T("Nubi (stima)", "Clouds (estimate)"),
                   P("Il modello fornisce la copertura di nubi basse, medie e alte; da queste e dal CAPE si stima il tipo. Sotto compare la copertura di ogni strato.",
                     "The model gives low, mid and high cloud cover; the type is estimated from these and from CAPE. The cover of each layer is shown below.")
                   + _scale([(G_, "ST, SC · strati e stratocumuli (bassi) · AC, AS · altocumuli e altostrati (medi) · CI, CS · cirri e cirrostrati (alti)",
                              "ST, SC · stratus and stratocumulus (low) · AC, AS · altocumulus and altostratus (mid) · CI, CS · cirrus and cirrostratus (high)"),
                             (Y_, "CU · cumuli · NS · nembostrati (pioggia continua)", "CU · cumulus · NS · nimbostratus (continuous rain)"),
                             (O_, "TCU · cumuli in forte sviluppo", "TCU · towering cumulus"), (R_, "CB · cumulonembi (temporali)", "CB · cumulonimbus (thunderstorms)"),
                             (N_, "SKC · cielo sereno", "SKC · clear sky")])
                   + P("È una stima del modello, non un'osservazione: confrontala con il cielo reale.", "This is a model estimate, not an observation: compare it with the real sky.")],
        "ice": [T("Ghiaccio (stima)", "Icing (estimate)"),
                P("Stima del rischio di ghiaccio sul velivolo nelle prossime ore, da temperatura e umidità a 925 e 850 hPa (circa 2500 e 5000 ft), nel caso peggiore entro 50 NM da LIRU, e dalle precipitazioni a temperature vicine a zero. Il ghiaccio si forma in nube o pioggia con acqua sottoraffreddata, tra 0 e −20 °C.",
                  "Estimated risk of airframe icing in the next hours, from temperature and humidity at 925 and 850 hPa (about 2500 and 5000 ft), worst case within 50 NM of LIRU, and from precipitation near freezing. Ice forms in cloud or rain with supercooled water, between 0 and −20 °C.")
                + _scale([(G_, "NIL · assente", "NIL · none"), (Y_, "LGT · leggero: accumulo lento", "LGT · light: slow accretion"),
                          (O_, "MOD · moderato: accumulo rapido, uscire dalla zona", "MOD · moderate: rapid accretion, leave the area"),
                          (R_, "SEV · forte: accumulo rapidissimo, uscire subito", "SEV · severe: very rapid accretion, leave immediately"), (N_, "n/d · dati in quota non disponibili", "n/a · upper-air data not available")])
                + P("Sotto compare anche il rischio di ghiaccio al carburatore (possibile, probabile, serio): può formarsi anche con cielo sereno se la temperatura è tra −5 e +25 °C e l'umidità è alta.",
                    "The carburettor icing risk (possible, likely, serious) is also shown: it can form even in clear sky when the temperature is between −5 and +25 °C and humidity is high.")
                + P("Stima da modello a bassa risoluzione: non sostituisce AIRMET, SIGMET e GAMET ufficiali.", "Low-resolution model estimate: it does not replace official AIRMET, SIGMET and GAMET.")],
        "turb": [T("Turbolenza (stima)", "Turbulence (estimate)"),
                 P("Stima del livello di turbolenza nelle prossime ore, dal massimo fra: raffiche al suolo, gradiente di vento tra suolo e 925/850 hPa (fino a circa 5000 ft) e convezione (CAPE, rovesci, temporali).",
                   "Estimated turbulence level in the next hours, as the maximum of: surface gusts, wind gradient between the surface and 925/850 hPa (up to about 5000 ft) and convection (CAPE, showers, thunderstorms).")
                 + _scale([(G_, "NIL · assente o trascurabile", "NIL · none or negligible"), (Y_, "LGT · leggera: lievi sobbalzi", "LGT · light: slight bumps"),
                           (O_, "MOD · moderata: scosse evidenti, difficile mantenere quota e assetto", "MOD · moderate: noticeable jolts, hard to hold altitude and attitude"),
                           (R_, "SEV · forte: il velivolo può essere sbalzato fuori controllo", "SEV · severe: the aircraft may be thrown out of control")])
                 + P("Il modello non vede la turbolenza in aria chiara né le piccole scale: usalo solo come indicazione e confrontalo con le fonti ufficiali.",
                     "The model does not see clear-air turbulence or small scales: use it only as a hint and compare with official sources.")],
        "banner": [T("Fascia di sintesi", "Summary banner"),
                   P("Riassume il fenomeno peggiore previsto nei settori nelle prossime ore, con settore, ora e, se la traiettoria passa su LIRU, l'ora stimata di arrivo.",
                     "Summarises the worst phenomenon forecast in the sectors in the next hours, with sector, time and, if the track passes over LIRU, the estimated arrival time.")
                   + _scale([(G_, "Verde · nulla di significativo", "Green · nothing significant"), (Y_, "Giallo · pioggia o neve", "Yellow · rain or snow"),
                             (O_, "Arancio · rovesci o vento forte", "Orange · showers or strong wind"), (R_, "Rosso · temporale o vento molto forte", "Red · thunderstorm or very strong wind")])],
        "conv": [T("Conv · ambiente convettivo", "Conv · convective environment"),
                 P("Quanto l'ambiente è favorevole alla convezione nel punto, calcolato dal CAPE e dall'indice di sollevamento e ridotto se c'è un forte cappello (CIN). Se è previsto un temporale non scende mai sotto Moderato.",
                   "How favourable the environment is to convection at the point, computed from CAPE and the lifted index and reduced if there is a strong cap (CIN). If a thunderstorm is forecast it never drops below Moderate.")],
        "temp": [T("Temperatura e punto di rugiada", "Temperature and dew point"),
                 P("Temperatura e punto di rugiada (dew point) a LIRU nella prossima ora. La differenza (spread) dice quanto l'aria è vicina alla saturazione: più è piccola, più sono probabili nebbia, foschia o nubi basse.",
                   "Temperature and dew point at LIRU for the next hour. The difference (spread) tells how close the air is to saturation: the smaller it is, the more likely fog, mist or low cloud.")
                 + _scale([(R_, "Spread ≤ 1 °C · aria quasi satura", "Spread ≤ 1 °C · almost saturated air"), (O_, "≤ 2 °C", "≤ 2 °C"), (Y_, "≤ 4 °C", "≤ 4 °C"), (G_, "> 4 °C · aria più secca", "> 4 °C · drier air")])
                 + P("La base delle nubi si stima come spread × circa 400 ft: è una regola pratica, non una misura.", "Cloud base is estimated as spread × about 400 ft: a rule of thumb, not a measurement.")],
        "carb": [T("Ghiaccio al carburatore", "Carburettor icing"),
                 P("Stima del rischio di ghiaccio al carburatore a LIRU, da temperatura e umidità vicino al suolo. Può formarsi anche con cielo sereno, con temperature tra circa −5 e +25 °C e umidità alta, ed è più insidioso a motore ridotto.",
                   "Estimated carburettor icing risk at LIRU, from temperature and humidity near the ground. It can form even in clear sky, at temperatures between about −5 and +25 °C with high humidity, and is more insidious at reduced power.")
                 + _scale([(G_, "NIL · assente", "NIL · none"), (Y_, "LGT · possibile", "LGT · possible"), (O_, "MOD · probabile", "MOD · likely"), (R_, "SEV · serio: nubi, nebbia o precipitazioni con 0–25 °C", "SEV · serious: cloud, fog or precipitation at 0–25 °C")])
                 + P("È una stima indicativa: applica sempre le procedure e i limiti del manuale dell'aeromobile.", "It is an indicative estimate: always apply the procedures and limits of the aircraft manual.")],
        "icep": [T("Probabilità ghiaccio sul velivolo", "Aircraft icing probability"),
                 P("Probabilità (%) che il velivolo parcheggiato si ghiacci a terra: brina sulle superfici con T ≤ 3 °C e aria quasi satura, oppure precipitazione che gela. Il ghiaccio in volo non è incluso (vedi la tessera Ghiaccio).",
                   "Probability (%) of the parked aircraft icing up on the ground: frost on surfaces with T ≤ 3 °C and near-saturated air, or freezing precipitation. In-flight icing is not included (see the Icing tile).")
                 + _scale([(G_, "< 20% · improbabile", "< 20% · unlikely"), (Y_, "20–39% · possibile", "20–39% · possible"), (O_, "40–59% · probabile", "40–59% · likely"), (R_, "≥ 60% · molto probabile", "≥ 60% · very likely")])
                 + P("Con probabilità alta controlla e sghiaccia il velivolo prima del volo e valuta se partire. Stima indicativa del cruscotto, non ufficiale: la decisione è dell'istruttore.", "With a high probability check and de-ice the aircraft before flight and consider whether to go. Indicative dashboard estimate, unofficial: the decision rests with the instructor.")],
        "fogp": [T("Probabilità nebbia", "Fog probability"),
                 P("Probabilità (%) di nebbia o visibilità molto ridotta, stimata da spread tra temperatura e punto di rugiada (più è piccolo, più è probabile), vento debole, visibilità prevista dal modello e ora del giorno (più probabile di notte e all'alba, meno a metà giornata). La pioggia la riduce.",
                   "Probability (%) of fog or very low visibility, estimated from the temperature–dew point spread (the smaller, the likelier), light wind, model visibility and time of day (likelier at night and dawn, less at midday). Rain reduces it.")
                 + _scale([(G_, "< 20% · improbabile", "< 20% · unlikely"), (Y_, "20–39% · possibile", "20–39% · possible"), (O_, "40–59% · probabile", "40–59% · likely"), (R_, "≥ 60% · molto probabile", "≥ 60% · very likely")])
                 + P("Stima indicativa dal modello, non un METAR: confrontala con METAR e TAF ufficiali e con ciò che vedi fuori.", "Indicative model estimate, not a METAR: compare it with official METAR and TAF and with what you see outside.")],
        "vis": [T("Visibilità", "Visibility"),
                P("Visibilità prevista dal modello a LIRU, in km. Sotto 5 km il rischio sale: giallo sotto 5 km, arancio sotto 3 km, rosso sotto 1,5 km.", "Model forecast visibility at LIRU, in km. Risk rises below 5 km: yellow below 5 km, orange below 3 km, red below 1.5 km.")
                + P("Stima indicativa, non un METAR: confrontala con METAR e TAF ufficiali.", "Indicative estimate, not a METAR: compare it with official METAR and TAF.")],
        "grd": [T("Brina a terra", "Ground frost"),
                P("Rischio di brina o ghiaccio sul velivolo parcheggiato: possibile con temperatura sotto 3 °C, probabile con 0 °C o meno e umidità alta o precipitazione.", "Risk of frost or ice on the parked aircraft: possible with temperature below 3 °C, likely at 0 °C or below with high humidity or precipitation.")
                + P("Controlla e sghiaccia il velivolo prima del volo. Stima indicativa del cruscotto.", "Check and de-ice the aircraft before flight. Indicative dashboard estimate.")],
        "rwy": [T("Condizioni pista (stima)", "Runway condition (est.)"),
                P("Stima dalle precipitazioni recenti e dalla temperatura: asciutta, umida, bagnata o contaminata (neve/ghiaccio). Non sostituisce il NOTAM né l'osservazione diretta.", "Estimate from recent precipitation and temperature: dry, damp, wet or contaminated (snow/ice). It does not replace the NOTAM or direct observation.")],
        "trend": [T("Tendenza nella barra del radar", "Trend in the radar bar"),
                  P("Dopo le previsioni dei prossimi 3-4 ore, la barra del tempo continua con la TENDENZA: un fotogramma ogni 3 ore, fino a +18 ore da ora. Sui settori e sui punti a 25 e 50 NM vedi il fenomeno scelto dal voto dei modelli e quanti modelli su quanti lo prevedono (es. 4/7).",
                    "After the forecast for the next 3-4 hours, the time bar continues with the TREND: one frame every 3 hours, up to +18 hours from now. On the sectors and on the 25 and 50 NM points you see the phenomenon chosen by the model vote and how many models out of how many forecast it (e.g. 4/7).")
                  + P("Sotto la barra compaiono vento, raffiche, temperatura e nubi previsti a LIRU per quel momento. Più l'orario è lontano, meno la previsione è affidabile: usala come tendenza, non come previsione precisa. Le figure sagomate non ci sono perché il modello non le descrive così lontano.",
                      "Below the bar you see the wind, gusts, temperature and clouds forecast at LIRU for that moment. The further the time, the less reliable the forecast: use it as a trend, not a precise forecast. The shaped figures are not shown because the model does not describe them so far ahead.")],
        "brief": [T("Meteo briefing", "Weather briefing"),
                  P("I tre pulsanti si colorano in base al rischio stimato per un volo VFR di quel tipo, dal vento e dalle raffiche, dalla convezione (CAPE, temporali), dalla pioggia, dalle nubi basse e, per navigazione e consolidamento, dal ghiaccio e dalla turbolenza.",
                    "The three buttons are coloured by the estimated risk for a VFR flight of that kind, from wind and gusts, convection (CAPE, thunderstorms), rain, low cloud and, for navigation and consolidation, icing and turbulence.")
                  + _scale([(G_, "Verde · rischio basso", "Green · low risk"), (Y_, "Giallo · moderato", "Yellow · moderate"), (O_, "Arancio · alto", "Orange · high"), (R_, "Rosso · molto alto", "Red · very high")])
                  + P("Le soglie sono mie e indicative, e non tengono conto della preparazione del pilota, dell'aeromobile o delle regole del vostro aeroclub: decidono istruttore e pilota.",
                      "The thresholds are mine and indicative, and do not account for the pilot's training, the aircraft or your flying club's rules: instructor and pilot decide.")],
        "models": [T("Come uso più modelli", "How I use several models"),
                   P("Ogni modello meteo sbaglia in modo diverso. Qui ne vengono confrontati diversi (ad esempio ICON-2I italiano a 2 km, ICON-EU, ECMWF, Météo-France, GFS).",
                     "Every weather model makes different mistakes. Several are compared here (for example the Italian 2 km ICON-2I, ICON-EU, ECMWF, Météo-France, GFS).")
                   + P("Per ogni punto e ogni ora i modelli «votano» se ci sarà un fenomeno e quale: se la maggioranza pesata lo prevede, viene mostrato (es. «4/7 modelli»). Il voto di ciascun modello pesa in base a quanto ha indovinato nelle ultime 48 ore rispetto ai METAR reali di LIRF, LIRA e LIRU, oltre a una fiducia di partenza.",
                       "For each point and hour the models “vote” on whether there will be a phenomenon and which: if the weighted majority forecasts it, it is shown (e.g. “4/7 models”). Each model's vote is weighted by how well it did in the last 48 hours compared with the real METARs of LIRF, LIRA and LIRU, plus a base level of trust.")
                   + P("Limite: 48 ore e tre stazioni sono pochi dati; il voto non garantisce di avere ragione, ma riduce gli errori di un singolo modello.",
                       "Limit: 48 hours and three stations are little data; the vote does not guarantee being right, but it reduces the errors of a single model.")],
        "code": [T("Codici dei fenomeni", "Phenomenon codes"),
                 P("Come nei METAR: il segno − indica intensità debole, nessun segno moderata, + forte.", "As in METARs: − means light intensity, no sign moderate, + heavy.")
                 + _scale([(Y_, "RA · pioggia · DZ · pioggerella", "RA · rain · DZ · drizzle"), (O_, "SHRA · rovescio di pioggia", "SHRA · rain shower"),
                           (R_, "TSRA · temporale con pioggia · TSGR · temporale con grandine", "TSRA · thunderstorm with rain · TSGR · thunderstorm with hail"),
                           (N_, "SN · neve · SHSN · rovescio di neve", "SN · snow · SHSN · snow shower")])],
    }


def tutorial_html():
    sec = lambda ti, te, bi, be: f"<details><summary>{T(ti, te)}</summary><div class='tb'>{T(bi, be)}</div></details>"
    sec4 = lambda ti, bi: f"<details><summary>{T4(*ti)}</summary><div class='tb'>{T4(*bi)}</div></details>"
    new = (sec4(("La scheda Briefing", "The Briefing tab", "L'onglet Briefing", "La pestaña Briefing"),
                ("Raccoglie in un'unica scheda tre pagine, scelte con i pulsanti in alto: 📋 Meteo (bollettino, SIGMET/AIRMET, GAFOR, carte), 🛫 Training (le tre attività, il briefing orario, METAR/TAF, vento sulla pista, alba e tramonto) e ⚠️ Rischio (risk assessment). Se esci e rientri, torni alla pagina in cui eri.",
                 "It gathers three pages in a single tab, chosen with the buttons at the top: 📋 Weather (bulletin, SIGMET/AIRMET, GAFOR, charts), 🛫 Training (the three activities, the hourly briefing, METAR/TAF, runway wind, sunrise and sunset) and ⚠️ Risk (risk assessment). If you leave and come back, you return to the page you were on.",
                 "Elle réunit trois pages dans un seul onglet, choisies avec les boutons du haut : 📋 Météo (bulletin, SIGMET/AIRMET, GAFOR, cartes), 🛫 Training (les trois activités, le briefing horaire, METAR/TAF, le vent sur la piste, lever et coucher) et ⚠️ Risque (évaluation du risque). Si vous sortez et revenez, vous retrouvez la page où vous étiez.",
                 "Reúne tres páginas en una sola pestaña, elegidas con los botones de arriba: 📋 Tiempo (boletín, SIGMET/AIRMET, GAFOR, cartas), 🛫 Training (las tres actividades, el briefing horario, METAR/TAF, el viento en la pista, salida y puesta) y ⚠️ Riesgo (evaluación del riesgo). Si sale y vuelve, regresa a la página donde estaba."))
        + sec4(("Meteo: bollettino e carte", "Weather: bulletin and charts", "Météo : bulletin et cartes", "Tiempo: boletín y cartas"),
               ("Quattro sezioni con i pulsanti: Bollettino (sintesi con indicazioni colorate per rischio e ore critiche), SIGMET/AIRMET (solo quelli della FIR di Roma, con mini-mappa e distanza da LIRU; se non ce ne sono lo dice), GAFOR (mappa e tabella per area; se manca l'ufficiale è FITTIZIO, calcolato dal modello) e Carte (pressione al suolo, tempo significativo, SWLL…; se mancano le ufficiali ne disegna di fittizie, sempre indicate come tali).",
                "Four sections with buttons: Bulletin (summary with indications coloured by risk and critical hours), SIGMET/AIRMET (only those of the Rome FIR, with a mini-map and distance from LIRU; it says so when there are none), GAFOR (map and table by area; if the official one is missing it is FICTITIOUS, computed from the model) and Charts (surface pressure, significant weather, SWLL…; if the official ones are missing it draws fictitious ones, always labelled as such).",
                "Quatre sections avec boutons : Bulletin (synthèse avec indications colorées selon le risque et heures critiques), SIGMET/AIRMET (seulement ceux de la FIR de Rome, avec mini-carte et distance de LIRU ; il l'indique s'il n'y en a pas), GAFOR (carte et tableau par zone ; si l'officiel manque il est FICTIF, calculé par le modèle) et Cartes (pression au sol, temps significatif, SWLL… ; si les officielles manquent, il en dessine de fictives, toujours signalées).",
                "Cuatro secciones con botones: Boletín (resumen con indicaciones coloreadas por riesgo y horas críticas), SIGMET/AIRMET (solo los de la FIR de Roma, con minimapa y distancia de LIRU; lo indica si no hay), GAFOR (mapa y tabla por zona; si falta el oficial es FICTICIO, calculado por el modelo) y Cartas (presión en superficie, tiempo significativo, SWLL…; si faltan las oficiales dibuja unas ficticias, siempre señaladas)."))
        + sec4(("Risk assessment", "Risk assessment", "Évaluation du risque", "Evaluación del riesgo"),
               ("Scegli l'attività (Touch and go, Consolidation, Navigation), guarda fuori e rispondi alle domande: il cruscotto somma il meteo previsto e ciò che vedi, mostra il livello (basso, moderato, alto, molto alto) e, sotto, i fattori principali con elementi di valutazione adatti all'attività scelta. Le risposte restano salvate per 6 ore e la pagina non si ricarica mentre rispondi. Il tasto «Azzera risposte» le cancella e riparte da zero. È uno strumento a supporto dell'istruttore: ogni decisione spetta a lui.",
                "Choose the activity (Touch and go, Consolidation, Navigation), look outside and answer the questions: the dashboard adds the forecast weather and what you see, shows the level (low, moderate, high, very high) and, below, the main factors with elements to consider suited to the chosen activity. Answers are kept for 6 hours and the page does not reload while you answer. The “Reset answers” button clears them and starts over. It is a tool supporting the instructor: every decision rests with them.",
                "Choisissez l'activité (Touch and go, Consolidation, Navigation), regardez dehors et répondez : le tableau additionne la météo prévue et ce que vous voyez, affiche le niveau (faible, modéré, élevé, très élevé) et, dessous, les facteurs principaux avec des éléments d'évaluation adaptés à l'activité. Les réponses sont gardées 6 heures et la page ne se recharge pas pendant que vous répondez. Le bouton « Réinitialiser » les efface. C'est un outil d'aide à l'instructeur : toute décision lui revient.",
                "Elija la actividad (Touch and go, Consolidation, Navigation), mire fuera y responda: el panel suma el tiempo previsto y lo que ve, muestra el nivel (bajo, moderado, alto, muy alto) y, debajo, los factores principales con elementos de valoración adecuados a la actividad. Las respuestas se guardan 6 horas y la página no se recarga mientras responde. El botón «Borrar respuestas» las elimina. Es una herramienta de apoyo al instructor: toda decisión le corresponde."))) 
    return ("<div class='card tut'><h2>" + T("Tutorial", "Tutorial") + "</h2>"
            + sec4(('A cosa serve', 'What it is for', 'À quoi ça sert', 'Para qué sirve'),
                   ("Briefing meteo LIRU riunisce in una pagina radar, nuvole, previsioni del modello e METAR/TAF per l'area di 100 NM attorno a LIRU, per aiutarti a valutare l'evoluzione del tempo prima e durante il volo (a terra o a bassa quota, con il telefono). Non è uno strumento di navigazione e non sostituisce il briefing ufficiale: ogni decisione spetta all'istruttore.", 'Briefing meteo LIRU gathers radar, clouds, model forecasts and METAR/TAF for the 100 NM area around LIRU on one page, to help you judge how the weather evolves before and during the flight (on the ground or at low level, with your phone). It is not a navigation tool and does not replace the official briefing: every decision rests with the instructor.', "Briefing meteo LIRU réunit sur une page radar, nuages, prévisions du modèle et METAR/TAF pour la zone de 100 NM autour de LIRU, pour vous aider à juger l'évolution du temps avant et pendant le vol (au sol ou à basse altitude, avec votre téléphone). Ce n'est pas un outil de navigation et il ne remplace pas le briefing officiel : toute décision revient à l'instructeur.", 'Briefing meteo LIRU reúne en una página radar, nubes, previsiones del modelo y METAR/TAF para el área de 100 NM alrededor de LIRU, para ayudarle a valorar la evolución del tiempo antes y durante el vuelo (en tierra o a baja cota, con el teléfono). No es una herramienta de navegación y no sustituye el briefing oficial: toda decisión corresponde al instructor.'))
            + sec("La fascia colorata in alto", "The coloured banner at the top",
                  "È il riassunto: verde = nulla di significativo, giallo = pioggia o neve, arancio = rovesci o vento forte, rosso = temporale o vento molto forte. Dice dove e per quando. Toccala per i dettagli.",
                  "It is the summary: green = nothing significant, yellow = rain or snow, orange = showers or strong wind, red = thunderstorm or very strong wind. It tells you where and by when. Tap it for details.")
            + sec4(('La mappa', 'The map', 'La carte', 'El mapa'),
                   ("Il radar mostra le ultime immagini (circa ogni 10 minuti); con ▶/⏸ o trascinando la barra del tempo le scorri. Dopo l'ultima immagine radar iniziano RADAR + GENESI (radar fatto avanzare nel tempo), poi la PREVISIONE del modello e infine la TENDENZA. Il menu in alto sceglie la vista (LIRU 100 NM, altri aeroporti, Italia). Sotto i pulsanti del training c'è la capsula «Genesi Fenomeni». In basso, sopra la barra del tempo, la striscia oraria mostra il rischio VFR delle prossime ore. (I settori non si vedono più sul Radar: sono nell'Ufficio meteo dell'aeroporto.) Con ☰ Livelli scegli mappa di base (satellite, cartina VFR Roma, semplice), settori, punti, spazi aerei, genesi e vento; il pulsante ◐ in alto cambia lo schermo (automatico, notte, giorno).", 'The radar shows the latest images (about every 10 minutes); use ▶/⏸ or drag the time bar to move through them. After the last radar image RADAR + GENESIS starts (the radar moved forward in time), then the model FORECAST and finally the TREND. The menu at the top chooses the view (LIRU 100 NM, other airports, Italy). Under the training buttons there is the “Phenomena genesis” capsule. At the bottom, above the time bar, the hourly strip shows the VFR risk for the next hours. (Sectors are no longer shown on the Radar: they are in the Weather office of each airport.) With ☰ Layers you choose the base map (satellite, Roma VFR chart, simple), sectors, points, airspaces, genesis and wind; the ◐ button at the top changes the screen (automatic, night, day).', "Le radar montre les dernières images (environ toutes les 10 minutes) ; avec ▶/⏸ ou en faisant glisser la barre du temps, vous les parcourez. Après la dernière image radar commence RADAR + GENÈSE (le radar avancé dans le temps), puis la PRÉVISION du modèle et enfin la TENDANCE. Le menu du haut choisit la vue (LIRU 100 NM, autres aéroports, Italie). Sous les boutons d'entraînement se trouve la capsule « Genèse des phénomènes ». En bas, au-dessus de la barre du temps, la bande horaire montre le risque VFR des prochaines heures. (Les secteurs ne s'affichent plus sur le Radar : ils sont dans le Bureau météo de l'aéroport.) Avec ☰ Couches, vous choisissez le fond de carte (satellite, carte VFR Roma, simple), secteurs, points, espaces aériens, genèse et vent ; le bouton ◐ en haut change l'écran (automatique, nuit, jour).", 'El radar muestra las últimas imágenes (cada 10 minutos aprox.); con ▶/⏸ o arrastrando la barra del tiempo las recorre. Tras la última imagen radar empieza RADAR + GÉNESIS (el radar avanzado en el tiempo), luego la PREVISIÓN del modelo y por último la TENDENCIA. El menú de arriba elige la vista (LIRU 100 NM, otros aeropuertos, Italia). Bajo los botones de entrenamiento está la cápsula «Génesis de fenómenos». Abajo, sobre la barra del tiempo, la franja horaria muestra el riesgo VFR de las próximas horas. (Los sectores ya no se muestran en el Radar: están en la Oficina meteorológica del aeropuerto.) Con ☰ Capas elige el mapa base (satélite, carta VFR Roma, simple), sectores, puntos, espacios aéreos, génesis y viento; el botón ◐ de arriba cambia la pantalla (automática, noche, día).'))
            + sec4(("Barra del tempo, radar + genesi e legenda", "Time bar, radar + genesis and legend", "Barre du temps, radar + genèse et légende", "Barra del tiempo, radar + génesis y leyenda"),
                   ("La barra sotto la mappa funziona come nelle app radar: la lancetta gialla resta ferma al centro e tu sposti la barra trascinandola (dito o mouse) o con ▶/⏸; all'apertura la pagina è ferma sull'ora attuale. Le zone: «N ore fa» (radar osservato), «Radar + genesi» (il radar fatto avanzare secondo il movimento misurato, con nascita e dissolvimento delle celle stimati dalla genesi; un passo ogni 10 minuti), «Prossime Nh» (previsione del modello, ogni 10 minuti nelle prime ore) e «Tendenza» (un fotogramma ogni 3 ore, con le stesse chiazze della previsione). I fenomeni sono chiazze colorate con frecce di spostamento (vento locale a 700 hPa o movimento misurato) ed etichette con il codice (−RA, +RA, TS…). La legenda sotto la mappa mostra colori, intensità in mm/h e codici tipici. L'estrapolazione è indicativa: dopo 1–2 ore conta soprattutto il modello.",
                    "The bar under the map works like radar apps: the yellow marker stays fixed in the centre and you move the bar by dragging it (finger or mouse) or with ▶/⏸; on opening the page rests on the current time. The zones: “N h ago” (observed radar), “Radar + genesis” (the radar moved forward using the measured motion, with the birth and decay of cells estimated from genesis; one step every 10 minutes), “Next Nh” (model forecast, every 10 minutes in the first hours) and “Trend” (one frame every 3 hours, with the same patches as the forecast). Phenomena are coloured patches with movement arrows (local 700 hPa wind or measured motion) and labels with the code (−RA, +RA, TS…). The legend under the map shows colours, intensity in mm/h and typical codes. The extrapolation is indicative: after 1–2 hours the model counts most.",
                    "La barre sous la carte fonctionne comme dans les applis radar : le repère jaune reste fixe au centre et vous déplacez la barre en la faisant glisser (doigt ou souris) ou avec ▶/⏸ ; à l'ouverture la page est arrêtée sur l'heure actuelle. Les zones : « il y a N h » (radar observé), « Radar + genèse » (le radar avancé selon le mouvement mesuré, avec naissance et dissipation des cellules estimées par la genèse ; un pas toutes les 10 minutes), « Prochaines N h » (prévision du modèle, toutes les 10 minutes les premières heures) et « Tendance » (une image toutes les 3 heures, avec les mêmes taches que la prévision). Les phénomènes sont des taches colorées avec des flèches de déplacement (vent local à 700 hPa ou mouvement mesuré) et des étiquettes avec le code (−RA, +RA, TS…). La légende sous la carte montre couleurs, intensité en mm/h et codes typiques. L'extrapolation est indicative : après 1–2 heures, c'est surtout le modèle qui compte.",
                    "La barra bajo el mapa funciona como en las apps de radar: el marcador amarillo queda fijo en el centro y usted mueve la barra arrastrándola (dedo o ratón) o con ▶/⏸; al abrir, la página queda en la hora actual. Las zonas: «hace N h» (radar observado), «Radar + génesis» (el radar avanzado según el movimiento medido, con nacimiento y disipación de las celdas estimados por la génesis; un paso cada 10 minutos), «Próximas N h» (previsión del modelo, cada 10 minutos las primeras horas) y «Tendencia» (un fotograma cada 3 horas, con las mismas manchas que la previsión). Los fenómenos son manchas de colores con flechas de desplazamiento (viento local a 700 hPa o movimiento medido) y etiquetas con el código (−RA, +RA, TS…). La leyenda bajo el mapa muestra colores, intensidad en mm/h y códigos típicos. La extrapolación es indicativa: tras 1–2 horas pesa sobre todo el modelo."))
            + sec4(("Cielo simulato (Briefing)", "Simulated sky (Briefing)", "Ciel simulé (Briefing)", "Cielo simulado (Briefing)"),
                   ("Nel Briefing, nella scheda «Circuiti · radar e pista in uso», il pulsante ☁ Cielo mostra come dovrebbe apparire il cielo di LIRU dal centro pista, con immagine satellitare, sole, nubi col loro nome (CU, SC, ST, NS, AC, AS, CI, CS, CB), temporali, pioggia e foschia. Le linee tratteggiate sono le quote in ft dal suolo; la linea rossa è la base delle nubi basse. Segue l'ora scelta nel Briefing; trascina per girarti, oppure usa ◀ ▶, 🛬 (lungo la pista) e ☀ (verso il sole). È una ricostruzione dal modello, non una foto. Dal Radar, toccando un aeroporto, vedi METAR/TAF (se mancano sono FITTIZI, in rosso); su LIRU c'è anche «Training».",
                    "In the Briefing, in the “Circuits · radar and runway in use” card, the ☁ Sky button shows how the sky over LIRU should look from the runway centre, with satellite imagery, sun, clouds with their names (CU, SC, ST, NS, AC, AS, CI, CS, CB), thunderstorms, rain and haze. Dashed lines are heights in ft above ground; the red line is the low cloud base. It follows the hour chosen in the Briefing; drag to look around, or use ◀ ▶, 🛬 (along the runway) and ☀ (towards the sun). It is a model reconstruction, not a photo. From the Radar, tapping an airport shows METAR/TAF (if missing they are FICTITIOUS, in red); on LIRU there is also “Training”.",
                    "Dans le Briefing, dans la carte « Circuits · radar et piste en service », le bouton ☁ Ciel montre l'aspect attendu du ciel de LIRU depuis le centre de la piste, avec image satellite, soleil, nuages avec leur nom (CU, SC, ST, NS, AC, AS, CI, CS, CB), orages, pluie et brume. Les lignes pointillées sont les hauteurs en ft au-dessus du sol ; la ligne rouge est la base des nuages bas. Il suit l'heure choisie dans le Briefing ; faites glisser pour regarder autour, ou utilisez ◀ ▶, 🛬 (le long de la piste) et ☀ (vers le soleil). C'est une reconstruction du modèle, pas une photo. Depuis le Radar, en touchant un aéroport on voit METAR/TAF (s'ils manquent, ils sont FICTIFS, en rouge) ; sur LIRU il y a aussi « Training ».",
                    "En el Briefing, en la tarjeta «Circuitos · radar y pista en uso», el botón ☁ Cielo muestra cómo debería verse el cielo de LIRU desde el centro de la pista, con imagen satelital, sol, nubes con su nombre (CU, SC, ST, NS, AC, AS, CI, CS, CB), tormentas, lluvia y bruma. Las líneas discontinuas son alturas en ft sobre el suelo; la línea roja es la base de las nubes bajas. Sigue la hora elegida en el Briefing; arrastre para mirar alrededor, o use ◀ ▶, 🛬 (a lo largo de la pista) y ☀ (hacia el sol). Es una reconstrucción del modelo, no una foto. Desde el Radar, al tocar un aeropuerto se ven METAR/TAF (si faltan son FICTICIOS, en rojo); en LIRU también «Training»."))
            + sec4(("Livelli, SIGMET/AIRMET e GAFOR", "Layers, SIGMET/AIRMET and GAFOR", "Couches, SIGMET/AIRMET et GAFOR", "Capas, SIGMET/AIRMET y GAFOR"),
                   ("☰ Livelli è diviso in gruppi: Radar (radar e Genesi), Ufficio meteo (sovrapposizione SWLL, SIGMET/AIRMET, GAFOR), Punti (punti Consolidation e Navigazione), Mappa di base (satellite, cartina VFR, semplice) e Add (colori vento stile Windy, vento a 10 m, isobare, spazi aerei). All'apertura sono accesi Radar, Genesi, Isobare e i colori del vento (campo di velocità, dal blu al viola). Quando una zona di genesi è rossa (propensione molto alta) lampeggia. Con SIGMET/AIRMET acceso vedi le aree valide all'ora del fotogramma, con etichetta (tipo, fenomeno, validità e quota, ad esempio FL050/120): toccando l'area o l'etichetta si apre il messaggio completo. Con GAFOR acceso le 13 aree si colorano per classe (O favorevole, D e M medie, X critica) con numero e codice; l'ora del fotogramma sceglie la fascia di 3 ore e toccando un'area vedi i valori delle quattro fasce. Il GAFOR è una stima del modello, non ufficiale, con confini approssimati.",
                    "☰ Layers is split into groups: Radar (radar and Genesis), Weather office (SWLL overlay, SIGMET/AIRMET, GAFOR), Points (Consolidation and Navigation points), Base map (satellite, VFR chart, simple) and Add (Windy-style wind colours, 10 m wind, isobars, airspaces). On opening Radar, Genesis, Isobars and the wind colours (speed field, blue to purple) are on. When a genesis zone is red (very high likelihood) it blinks. With SIGMET/AIRMET on you see the areas valid at the frame time, with a label (type, phenomenon, validity and level, for example FL050/120): tapping the area or the label opens the full message. With GAFOR on, the 13 areas are coloured by class (O favourable, D and M medium, X critical) with number and code; the frame time picks the 3-hour slot and tapping an area shows the values of the four slots. GAFOR is a model estimate, unofficial, with approximate boundaries.",
                    "☰ Couches est divisé en groupes : Radar (radar et Genèse), Bureau météo (superposition SWLL, SIGMET/AIRMET, GAFOR), Points (points Consolidation et Navigation), Fond de carte (satellite, carte VFR, simple) et Add (couleurs du vent style Windy, vent à 10 m, isobares, espaces aériens). À l'ouverture, Radar, Genèse, Isobares et les couleurs du vent (champ de vitesse, du bleu au violet) sont activés. Quand une zone de genèse est rouge (probabilité très élevée), elle clignote. Avec SIGMET/AIRMET activé, vous voyez les zones valides à l'heure de l'image, avec une étiquette (type, phénomène, validité et niveau, par exemple FL050/120) : en touchant la zone ou l'étiquette, on ouvre le message complet. Avec GAFOR activé, les 13 zones se colorent par classe (O favorable, D et M moyennes, X critique) avec numéro et code ; l'heure de l'image choisit la tranche de 3 heures et en touchant une zone vous voyez les valeurs des quatre tranches. Le GAFOR est une estimation du modèle, non officielle, aux limites approximatives.",
                    "☰ Capas se divide en grupos: Radar (radar y Génesis), Oficina meteorológica (superposición SWLL, SIGMET/AIRMET, GAFOR), Puntos (puntos Consolidation y Navigation), Mapa base (satélite, carta VFR, simple) y Add (colores del viento estilo Windy, viento a 10 m, isobaras, espacios aéreos). Al abrir están activados Radar, Génesis, Isobaras y los colores del viento (campo de velocidad, de azul a violeta). Cuando una zona de génesis es roja (probabilidad muy alta) parpadea. Con SIGMET/AIRMET activado ve las áreas válidas a la hora del fotograma, con etiqueta (tipo, fenómeno, validez y nivel, por ejemplo FL050/120): al tocar el área o la etiqueta se abre el mensaje completo. Con GAFOR activado las 13 áreas se colorean por clase (O favorable, D y M medias, X crítica) con número y código; la hora del fotograma elige la franja de 3 horas y al tocar un área ve los valores de las cuatro franjas. El GAFOR es una estimación del modelo, no oficial, con límites aproximados."))
            + sec4(("Lingua e ricaricamento", "Language and reloading", "Langue et rechargement", "Idioma y recarga"),
                   ("Nella schermata iniziale scegli la lingua (Italiano, English, Français, Español); puoi cambiarla in qualsiasi momento dai pulsanti in alto. Il ricaricamento automatico (ogni 5 minuti) conserva zoom e posizione della mappa, l'ora scelta, i livelli accesi e la scheda aperta, e non parte se hai toccato lo schermo nell'ultimo minuto.",
                    "On the first screen choose the language (Italiano, English, Français, Español); you can change it at any time with the buttons at the top. The automatic reload (every 5 minutes) keeps the map zoom and position, the chosen time, the layers switched on and the open tab, and does not start if you touched the screen in the last minute.",
                    "Sur l'écran d'accueil choisissez la langue (Italiano, English, Français, Español) ; vous pouvez la changer à tout moment avec les boutons du haut. Le rechargement automatique (toutes les 5 minutes) conserve le zoom et la position de la carte, l'heure choisie, les couches activées et l'onglet ouvert, et ne démarre pas si vous avez touché l'écran dans la dernière minute.",
                    "En la pantalla inicial elija el idioma (Italiano, English, Français, Español); puede cambiarlo en cualquier momento con los botones de arriba. La recarga automática (cada 5 minutos) conserva el zoom y la posición del mapa, la hora elegida, las capas activadas y la pestaña abierta, y no se inicia si ha tocado la pantalla en el último minuto."))
            + sec4(('Vista: altri aeroporti e Italia', 'View: other airports and Italy', 'Vue : autres aéroports et Italie', 'Vista: otros aeropuertos e Italia'),
                   ("Dal menu «Vista» centri la mappa su altri aeroporti (tra cui LIRV, LIAU, LIRS, LIDF, LIRN, LIQB), con cerchi di 12, 25, 50 e 100 NM, settori e fenomeni calcolati sul momento, oppure su tutta l'Italia.", 'From the “View” menu you can centre the map on other airports (including LIRV, LIAU, LIRS, LIDF, LIRN, LIQB), with 12, 25, 50 and 100 NM circles, sectors and phenomena computed on the spot, or on the whole of Italy.', "Depuis le menu « Vue », vous centrez la carte sur d'autres aéroports (dont LIRV, LIAU, LIRS, LIDF, LIRN, LIQB), avec des cercles de 12, 25, 50 et 100 NM, secteurs et phénomènes calculés sur le moment, ou sur toute l'Italie.", 'Desde el menú «Vista» centra el mapa en otros aeropuertos (entre ellos LIRV, LIAU, LIRS, LIDF, LIRN, LIQB), con círculos de 12, 25, 50 y 100 NM, sectores y fenómenos calculados al momento, o en toda Italia.'))
            + sec4(('Training, settori e punti', 'Training, sectors and points', 'Entraînement, secteurs et points', 'Entrenamiento, sectores y puntos'),
                   ('In alto sulla mappa scegli il tipo di training: Touch And Go (settori 0–12 NM), Consolidation (12–25 NM, con i punti Consolidation) o Navigation (25–100 NM, con i punti Navigazione). La mappa si centra su Urbe, ingrandisce sulla fascia e accende solo i settori e i punti corrispondenti; ogni settore ha 8 direzioni e il rischio ora per ora stimato dalla griglia del modello (celle di circa 8 NM). «Apri nel Briefing» apre la scheda Briefing con lo stesso training già scelto. Se in Livelli attivi a mano i punti Consolidation o Navigazione, i settori si spengono. All’apertura sono attivi solo il radar e Genesi Fenomeni: scegliendo un training (sul radar o nel Briefing) si accendono i suoi settori e punti; toccando di nuovo lo stesso pulsante si torna alla vista essenziale. Tutto resta modificabile da Livelli. Toccando un settore o un punto si apre il suo pannello.', 'At the top of the map choose the training type: Touch And Go (sectors 0–12 NM), Consolidation (12–25 NM, with the Consolidation points) or Navigation (25–100 NM, with the Navigation points). The map centres on Urbe, zooms to the band and lights up only the matching sectors and points; each sector has 8 directions and its hour-by-hour risk estimated from the model grid (cells of about 8 NM). “Open in Briefing” opens the Briefing tab with the same training already chosen. If you switch on the Consolidation or Navigation points by hand in Layers, the sectors switch off. On opening, only the radar and Phenomena genesis are active: choosing a training (on the radar or in the Briefing) switches on its sectors and points; tapping the same button again returns to the essential view. Everything can still be changed in Layers. Tapping a sector or a point opens its panel.', "En haut de la carte, choisissez le type d'entraînement : Touch And Go (secteurs 0–12 NM), Consolidation (12–25 NM, avec les points Consolidation) ou Navigation (25–100 NM, avec les points Navigation). La carte se centre sur Urbe, zoome sur la bande et allume seulement les secteurs et points correspondants ; chaque secteur a 8 directions et son risque heure par heure estimé à partir de la grille du modèle (cellules d'environ 8 NM). « Ouvrir dans le Briefing » ouvre l'onglet Briefing avec le même entraînement déjà choisi. Si vous activez à la main dans Couches les points Consolidation ou Navigation, les secteurs s'éteignent. À l'ouverture, seuls le radar et la Genèse des phénomènes sont actifs : choisir un entraînement (sur le radar ou dans le Briefing) allume ses secteurs et points ; toucher à nouveau le même bouton ramène à la vue essentielle. Tout reste modifiable dans Couches. En touchant un secteur ou un point, on ouvre son panneau.", 'Arriba en el mapa elija el tipo de entrenamiento: Touch And Go (sectores 0–12 NM), Consolidation (12–25 NM, con los puntos Consolidation) o Navigation (25–100 NM, con los puntos Navigation). El mapa se centra en Urbe, acerca la banda y enciende solo los sectores y puntos correspondientes; cada sector tiene 8 direcciones y su riesgo hora a hora estimado con la rejilla del modelo (celdas de unos 8 NM). «Abrir en el Briefing» abre la pestaña Briefing con el mismo entrenamiento ya elegido. Si activa a mano en Capas los puntos Consolidation o Navigation, los sectores se apagan. Al abrir, solo están activos el radar y la Génesis de fenómenos: al elegir un entrenamiento (en el radar o en el Briefing) se encienden sus sectores y puntos; al tocar de nuevo el mismo botón se vuelve a la vista esencial. Todo sigue pudiéndose cambiar en Capas. Al tocar un sector o un punto se abre su panel.'))
            + sec4(('Genesi Fenomeni', 'Phenomena genesis', 'Genèse des phénomènes', 'Génesis de fenómenos'),
                   ("La capsula «Genesi Fenomeni» (sotto i pulsanti del training) segnala dove il modello vede nascere temporali e rovesci, anche non da CB/TCU, e per quanto: toccala per aprirla. Con «Intensità» le aree si colorano per propensione all'innesco (giallo, arancio, rosso); con «Permanenza» per quante ore di fila le condizioni restano favorevoli. La stella segna il punto più a rischio e il segno rosso con la punta la direzione di spostamento stimata dal modello (con la velocità in kt). Dal radar si ricavano anche le zone di innesco ripetuto. In fondo, «Previsione genesi» mostra le prossime 9 ore (verde, giallo, arancio, rosso) e l'ora di picco. È una stima non ufficiale; in Livelli puoi nasconderla.", 'The “Phenomena genesis” capsule (under the training buttons) shows where the model sees thunderstorms and showers forming, including those not from CB/TCU, and for how long: tap it to open it. With “Intensity” the areas are coloured by initiation propensity (yellow, orange, red); with “Persistence” by how many hours in a row the conditions stay favourable. The star marks the riskiest point and the red mark with the arrowhead the movement direction estimated by the model (with speed in kt). Repeated-initiation zones are also derived from the radar. At the bottom, “Genesis forecast” shows the next 9 hours (green, yellow, orange, red) and the peak hour. It is an unofficial estimate; you can hide it in Layers.', "La capsule « Genèse des phénomènes » (sous les boutons d'entraînement) signale où le modèle voit naître orages et averses, même non issus de CB/TCU, et pour combien de temps : touchez-la pour l'ouvrir. Avec « Intensité », les zones sont colorées selon la propension à l'initiation (jaune, orange, rouge) ; avec « Persistance », selon le nombre d'heures consécutives où les conditions restent favorables. L'étoile marque le point le plus à risque et le trait rouge avec la pointe la direction de déplacement estimée par le modèle (avec la vitesse en kt). Le radar permet aussi de repérer les zones d'initiation répétée. En bas, « Prévision de genèse » montre les 9 prochaines heures (vert, jaune, orange, rouge) et l'heure de pic. C'est une estimation non officielle ; vous pouvez la masquer dans Couches.", 'La cápsula «Génesis de fenómenos» (bajo los botones de entrenamiento) señala dónde el modelo ve nacer tormentas y chubascos, también no procedentes de CB/TCU, y por cuánto tiempo: tóquela para abrirla. Con «Intensidad» las áreas se colorean por propensión al inicio (amarillo, naranja, rojo); con «Persistencia» por cuántas horas seguidas siguen siendo favorables las condiciones. La estrella marca el punto de más riesgo y la marca roja con la punta la dirección de movimiento estimada por el modelo (con la velocidad en kt). Del radar se obtienen también las zonas de inicio repetido. Abajo, «Previsión de génesis» muestra las próximas 9 horas (verde, amarillo, naranja, rojo) y la hora del pico. Es una estimación no oficial; puede ocultarla en Capas.'))
            + sec4(('Vento sulla mappa', 'Wind on the map', 'Vent sur la carte', 'Viento en el mapa'),
                   ("In Livelli attiva «Vento (10 m)»: linee animate che seguono il vento previsto, dal blu (calmo) al rosso (oltre 20 kt), con il punto più veloce segnato «max N kt». Segue l'orario del cursore (radar, previsione, tendenza) e si limita alla fascia del training scelto. Se attivi i punti Consolidation o Navigazione, il vento si estende a tutta l'Italia. Le «Isobare» (pressione al livello del mare ogni 2 o 4 hPa, con A e B per alta e bassa pressione) seguono l'orario del cursore e si tolgono da Livelli. Se non vuoi animazioni, spegnile nelle opzioni.", 'In Layers switch on “Wind (10 m)”: animated lines that follow the forecast wind, from blue (calm) to red (over 20 kt), with the fastest point marked “max N kt”. It follows the slider time (radar, forecast, trend) and is limited to the chosen training band. If you switch on the Consolidation or Navigation points, the wind extends over all of Italy. The “Isobars” (sea-level pressure every 2 or 4 hPa, with H and L for high and low pressure) follow the slider time and can be removed in Layers. If you do not want animations, switch them off in the options.', "Dans Couches, activez « Vent (10 m) » : des lignes animées suivent le vent prévu, du bleu (calme) au rouge (plus de 20 kt), avec le point le plus rapide marqué « max N kt ». Il suit l'heure du curseur (radar, prévision, tendance) et se limite à la bande d'entraînement choisie. Si vous activez les points Consolidation ou Navigation, le vent s'étend à toute l'Italie. Les « Isobares » (pression au niveau de la mer tous les 2 ou 4 hPa, avec A et D pour haute et basse pression) suivent l'heure du curseur et se retirent dans Couches. Si vous ne voulez pas d'animations, désactivez-les dans les options.", 'En Capas active «Viento (10 m)»: líneas animadas que siguen el viento previsto, del azul (calma) al rojo (más de 20 kt), con el punto más rápido marcado «max N kt». Sigue la hora del cursor (radar, previsión, tendencia) y se limita a la banda de entrenamiento elegida. Si activa los puntos Consolidation o Navigation, el viento se extiende por toda Italia. Las «Isobaras» (presión a nivel del mar cada 2 o 4 hPa, con A y B para alta y baja presión) siguen la hora del cursor y se quitan en Capas. Si no quiere animaciones, apáguelas en las opciones.'))
            + sec4(('Circuiti e pista in uso', 'Circuits and runway in use', 'Circuits et piste en service', 'Circuitos y pista en uso'),
                   ('Nella scheda Briefing, in cima (a destra su PC), una mini mappa mostra Urbe in satellite con il radar attuale e i circuiti indicativi a ~1000 ft AGL (pista 34 mano sinistra, pista 16 mano destra). La pista in uso, quella con il miglior vento in prua, è illuminata in giallo e indicata sotto la mappa. I circuiti sono indicativi, non carta ufficiale. Il pulsante «3D» inclina la mappa in prospettiva.', 'In the Briefing tab, at the top (on the right on PC), a mini map shows Urbe in satellite with the current radar and the indicative circuits at ~1000 ft AGL (runway 34 left-hand, runway 16 right-hand). The runway in use, the one with the best headwind, is lit in yellow and named under the map. The circuits are indicative, not an official chart. The “3D” button tilts the map in perspective.', "Dans l'onglet Briefing, en haut (à droite sur PC), une mini-carte montre Urbe en satellite avec le radar actuel et les circuits indicatifs à ~1000 ft AGL (piste 34 main gauche, piste 16 main droite). La piste en service, celle avec le meilleur vent de face, est éclairée en jaune et indiquée sous la carte. Les circuits sont indicatifs, pas une carte officielle. Le bouton « 3D » incline la carte en perspective.", 'En la pestaña Briefing, arriba (a la derecha en PC), un minimapa muestra Urbe en satélite con el radar actual y los circuitos indicativos a ~1000 ft AGL (pista 34 mano izquierda, pista 16 mano derecha). La pista en uso, la de mejor viento en cara, se ilumina en amarillo y se indica bajo el mapa. Los circuitos son indicativos, no una carta oficial. El botón «3D» inclina el mapa en perspectiva.'))
            + sec4(('Utility e Risorse', 'Utility and Resources', 'Utilitaires et Ressources', 'Utilidades y Recursos'),
                   ('Utility raccoglie gli strumenti di calcolo per istruttori (conversioni, carburante, vento al traverso, quota densità, navigazione, salita/discesa, virata, livelli VFR, punto di non ritorno, cartina). Risorse è un menu a due livelli: scegli una categoria (Meteo briefing, NOTAM briefing, Utility, Flight training) e poi il collegamento; i link si aprono in una nuova scheda e non sono fonti ufficiali del cruscotto.', 'Utility gathers calculation tools for instructors (conversions, fuel, crosswind, density altitude, navigation, climb/descent, turn, VFR levels, point of no return, chart). Resources is a two-level menu: choose a category (Weather briefing, NOTAM briefing, Utility, Flight training) and then the link; links open in a new tab and are not official sources of the dashboard.', "Utility réunit les outils de calcul pour instructeurs (conversions, carburant, vent traversier, altitude densité, navigation, montée/descente, virage, niveaux VFR, point de non-retour, carte). Ressources est un menu à deux niveaux : choisissez une catégorie (Briefing météo, Briefing NOTAM, Utilitaires, Entraînement au vol) puis le lien ; les liens s'ouvrent dans un nouvel onglet et ne sont pas des sources officielles du tableau.", 'Utility reúne las herramientas de cálculo para instructores (conversiones, combustible, viento cruzado, altitud de densidad, navegación, ascenso/descenso, viraje, niveles VFR, punto de no retorno, carta). Recursos es un menú de dos niveles: elija una categoría (Briefing meteorológico, Briefing NOTAM, Utilidades, Entrenamiento de vuelo) y luego el enlace; los enlaces se abren en una pestaña nueva y no son fuentes oficiales del panel.'))
            + sec("La scheda LIRU", "The LIRU tab",
                  "Le tessere riassumono i valori a LIRU nelle prossime ore: CAPE, vento, raffiche, zero termico, nubi, ghiaccio e turbolenza. Il colore e le 4 tacche indicano il livello. Tocca una tessera per capire che cosa significa.",
                  "The tiles summarise the values at LIRU for the next hours: CAPE, wind, gusts, freezing level, clouds, icing and turbulence. The colour and the 4 bars show the level. Tap a tile to learn what it means.")
            + sec("METAR e TAF", "METAR and TAF",
                  "Si trovano nella scheda Meteo Chart, sezione METAR / TAF. Quelli UFFICIALI vengono da aviationweather.gov. Se manca il METAR di LIRU, o per il TAF di oggi e di domani, il sistema ne genera uno FITTIZIO dal modello: serve a capire la tendenza, non è valido per la navigazione. Nei TAF, BECMG indica un cambio graduale e TEMPO una variazione temporanea.",
                  "They are in the Meteo Chart tab, METAR / TAF section. OFFICIAL ones come from aviationweather.gov. If the LIRU METAR is missing, or for today's and tomorrow's TAF, the system generates a FICTITIOUS one from the model: it shows the trend and is not valid for navigation. In TAFs, BECMG means a gradual change and TEMPO a temporary variation.")
            + sec("Tendenza a 18 ore", "18-hour trend",
                  "La barra del tempo sotto la mappa continua oltre le previsioni: i fotogrammi «TENDENZA» (uno ogni 3 ore, fino a +18 ore) mostrano sui settori e sui punti il fenomeno scelto dal voto dei modelli e quanti modelli concordano. Sotto la barra trovi vento, raffiche, temperatura e nubi previsti a LIRU. Serve a capire come evolve la giornata, non l'ora esatta.",
                  "The time bar under the map continues beyond the forecasts: the “TREND” frames (one every 3 hours, up to +18 hours) show on the sectors and points the phenomenon chosen by the model vote and how many models agree. Below the bar you find the wind, gusts, temperature and clouds forecast at LIRU. It shows how the day evolves, not the exact time.")
            + new
            + sec("Training (briefing orario)", "Training (hourly briefing)",
                  "Tre attività: Touch and go (circuito su LIRU), Consolidation (aree di lavoro tra 12 e 25 NM) e Navigation (da un aeroporto a un altro). Ogni pulsante è colorato dal rischio stimato. Toccandolo vedi la mappa e un breve briefing con CAPE, vento, raffiche, temperatura, nubi e pioggia. In Navigation scegli partenza e destinazione e il briefing usa il modello prevalente. In Consolidation si illuminano solo i settori N, NE ed E: verde se tra 2000 e 4000 ft l'attività è possibile, giallo se è limitata, rosso se non lo è.",
                  "Three activities: Touch and go (circuit at LIRU), Consolidation (work areas between 12 and 25 NM) and Navigation (from one airport to another). Each button is coloured by the estimated risk. Tap it to see the map and a short briefing with CAPE, wind, gusts, temperature, clouds and rain. In Navigation you choose departure and destination and the briefing uses the prevailing model. In Consolidation only sectors N, NE and E light up: green if the activity is possible between 2000 and 4000 ft, yellow if limited, red if not.")
            + sec("Come scelgo i modelli", "How the models are chosen",
                  "Più modelli meteo vengono confrontati ogni ora. Per ogni punto votano se ci sarà pioggia, rovesci o temporale: la maggioranza pesata decide (accanto al fenomeno vedi, ad esempio, «4/7 modelli»). Il peso di ciascun modello dipende da quanto ha indovinato nelle ultime 48 ore rispetto ai METAR reali. Nella scheda LIRU trovi la classifica dei modelli.",
                  "Several weather models are compared every hour. For each point they vote on whether there will be rain, showers or a thunderstorm: the weighted majority decides (next to the phenomenon you see, for example, “4/7 models”). The weight of each model depends on how well it did in the last 48 hours compared with the real METARs. The LIRU tab shows the model ranking.")
            + sec("Aggiornare i dati", "Refreshing the data",
                  "La pagina si ricarica da sola ogni 5 minuti. Il tasto ⟳ in alto la ricarica subito, con i dati più recenti già pubblicati e nuove immagini radar. Dopo la pubblicazione di nuovi dati può servire fino a un paio di minuti: se l'indicatore mostra ancora «Dati vecchi», riprova più tardi. Il tasto diventa rosso e pulsa quando i dati hanno più di 15 minuti.",
                  "The page reloads by itself every 5 minutes. The ⟳ button at the top reloads it now, with the latest data already published and new radar images. After new data is published it can take up to a couple of minutes: if the indicator still shows “Data old”, try again later. The button turns red and pulses when the data is more than 15 minutes old.")
            + "</div>")


PAL_HTML = ('''<div class="card" id="palcard"><h2>''' + T("Colori", "Colours") + '''</h2><div class="pal"><button data-p=""><i style="background:#ea3a42"></i>Aero</button><button data-p="corallo"><i style="background:#ff7060"></i>Corallo</button><button data-p="rosso"><i style="background:#e0242c"></i>Rosso</button><button data-p="arancio"><i style="background:#ff9a3c"></i>Arancio</button><button data-p="verde"><i style="background:#32c88c"></i>Verde</button><button data-p="blu"><i style="background:#4696ff"></i>Blu</button></div></div><script>document.querySelectorAll("#palcard button").forEach(function(b){b.onclick=function(){var p=b.dataset.p;if(p)document.documentElement.setAttribute("data-pal",p);else document.documentElement.removeAttribute("data-pal");try{localStorage.setItem("pal",p)}catch(e){}}})</script>''')


def gate_html():
    t = T4("Prima di continuare", "Before you continue", "Avant de continuer", "Antes de continuar")
    b = T4("Questo strumento è PURAMENTE INDICATIVO e a solo scopo informativo. Le informazioni sono generate automaticamente da modelli e fonti pubbliche e possono essere errate, incomplete o in ritardo: non sostituiscono briefing, METAR/TAF/SIGMET/AIRMET ufficiali, ATC né le procedure della scuola. Gli autori e i collaboratori NON si assumono alcuna responsabilità per l'uso delle informazioni né per danni o decisioni che ne derivino. La decisione finale resta SEMPRE dell'istruttore.",
           "This tool is PURELY INDICATIVE and for information only. The information is generated automatically from models and public sources and may be wrong, incomplete or late: it does not replace official briefings, METAR/TAF/SIGMET/AIRMET, ATC or school procedures. The authors and contributors accept NO responsibility for the use of this information or for any damage or decisions arising from it. The final decision ALWAYS rests with the instructor.",
           "Cet outil est PUREMENT INDICATIF et à titre d'information uniquement. Les informations sont générées automatiquement à partir de modèles et de sources publiques et peuvent être erronées, incomplètes ou tardives : elles ne remplacent ni les briefings, METAR/TAF/SIGMET/AIRMET officiels, ni l'ATC, ni les procédures de l'école. Les auteurs et collaborateurs n'assument AUCUNE responsabilité quant à l'usage de ces informations ni aux dommages ou décisions qui en découlent. La décision finale revient TOUJOURS à l'instructeur.",
           "Esta herramienta es PURAMENTE INDICATIVA y solo informativa. La información se genera automáticamente a partir de modelos y fuentes públicas y puede ser errónea, incompleta o tardía: no sustituye briefings, METAR/TAF/SIGMET/AIRMET oficiales, ATC ni los procedimientos de la escuela. Los autores y colaboradores NO asumen ninguna responsabilidad por el uso de la información ni por daños o decisiones derivados. La decisión final corresponde SIEMPRE al instructor.")
    lt = T4("Limiti e buon uso", "Limits and good practice", "Limites et bon usage", "Límites y buen uso")
    lm = T4("I dati si aggiornano ogni pochi minuti ma possono ritardare: controlla l'indicatore «Dati di N min fa». Il modello può sbagliare posizione e orario dei fenomeni. Confronta sempre con le fonti ufficiali e con ciò che vedi fuori. La decisione finale resta dell'istruttore.",
            "Data refresh every few minutes but can be late: check the “Data N min ago” indicator. The model can get the position and timing of phenomena wrong. Always compare with official sources and with what you see outside. The final decision rests with the instructor.",
            "Les données se mettent à jour toutes les quelques minutes mais peuvent être en retard : vérifiez l'indicateur « Données il y a N min ». Le modèle peut se tromper sur la position et l'heure des phénomènes. Comparez toujours avec les sources officielles et ce que vous voyez dehors. La décision finale revient à l'instructeur.",
            "Los datos se actualizan cada pocos minutos pero pueden retrasarse: controla el indicador «Datos de hace N min». El modelo puede equivocarse en posición y hora de los fenómenos. Compara siempre con las fuentes oficiales y con lo que ves fuera. La decisión final corresponde al instructor.")
    c = T4("Ho letto e accetto", "I have read and accept", "J'ai lu et j'accepte", "He leído y acepto")
    k = T4("Accetto e continuo", "Accept and continue", "Accepter et continuer", "Aceptar y continuar")
    return ('<div id="gate" class="gate" role="dialog" aria-modal="true"><div class="gate-c"><div class="gl-t">🌐 Lingua · Language · Langue · Idioma</div><div class="lang gl"><button data-l="it">Italiano</button><button data-l="en">English</button><button data-l="fr">Français</button><button data-l="es">Español</button></div>'
            f'<h2>⚠ {t}</h2><p>{b}</p><div class="limits"><b>⚠ {lt}</b><br>{lm}</div><label class="gate-l"><input type="checkbox" id="gate-ck"> <span>{c}</span></label><button id="gate-ok" type="button" disabled>{k}</button></div></div>')


TOUR = [
 (".banner", "map",
  ("Il riquadro in alto riassume il tempo: colore, fenomeno previsto, settori interessati e orario. Toccalo per i dettagli.", "The box at the top summarises the weather: colour, expected phenomenon, sectors involved and time. Tap it for details.",
   "Le cadre du haut résume le temps : couleur, phénomène prévu, secteurs concernés et heure. Touchez-le pour les détails.", "El recuadro de arriba resume el tiempo: color, fenómeno previsto, sectores afectados y hora. Tóquelo para ver los detalles.")),
 ("#map", "map",
  ("La mappa mostra radar, nubi e previsione attorno a LIRU. Con ▶/⏸ o trascinando la barra in basso scorri nel tempo: radar osservato, radar + genesi, previsione e tendenza.", "The map shows radar, clouds and forecast around LIRU. Use ▶/⏸ or drag the bar at the bottom to move through time: observed radar, radar + genesis, forecast and trend.",
   "La carte montre radar, nuages et prévision autour de LIRU. Avec ▶/⏸ ou en faisant glisser la barre du bas, parcourez le temps : radar observé, radar + genèse, prévision et tendance.", "El mapa muestra radar, nubes y previsión alrededor de LIRU. Con ▶/⏸ o arrastrando la barra de abajo avance en el tiempo: radar observado, radar + génesis, previsión y tendencia.")),
 (".trsel", "map",
  ("Scegli il tipo di training: la mappa si centra su Urbe e accende i settori e i punti di quella fascia (Touch And Go 0–12 NM, Consolidation 12–25 NM, Navigation 25–100 NM). «Apri nel Briefing» ti porta alla scheda Briefing con il training già scelto.", "Choose the training type: the map centres on Urbe and lights up the sectors and points of that band (Touch And Go 0–12 NM, Consolidation 12–25 NM, Navigation 25–100 NM). “Open in Briefing” takes you to the Briefing tab with the training already chosen.",
   "Choisissez le type d'entraînement : la carte se centre sur Urbe et allume les secteurs et points de cette bande (Touch And Go 0–12 NM, Consolidation 12–25 NM, Navigation 25–100 NM). « Ouvrir dans le Briefing » mène à l'onglet Briefing avec l'entraînement déjà choisi.", "Elija el tipo de entrenamiento: el mapa se centra en Urbe y enciende los sectores y puntos de esa banda (Touch And Go 0–12 NM, Consolidation 12–25 NM, Navigation 25–100 NM). «Abrir en el Briefing» lleva a la pestaña Briefing con el entrenamiento ya elegido.")),
 (".optd", "map",
  ("In ☰ Livelli, divisi in gruppi (Radar, Ufficio meteo, Settori, Mappa di base, Add), accendi o spegni radar, Genesi, SWLL, SIGMET/AIRMET, GAFOR, settori, punti, mappa di base, vento, isobare e spazi aerei. Tocca un SIGMET/AIRMET o un'area GAFOR per vedere messaggio e valori. Qui sotto trovi anche la legenda dei colori.", "☰ Layers, split into groups (Radar, Weather office, Sectors, Base map, Add), switches radar, Genesis, SWLL, SIGMET/AIRMET, GAFOR, sectors, points, base map, wind, isobars and airspaces on or off. Tap a SIGMET/AIRMET or a GAFOR area to see the message and values. The colour legend is also here.",
   "Dans ☰ Couches, réparties en groupes (Radar, Bureau météo, Secteurs, Fond de carte, Add), activez ou désactivez radar, Genèse, SWLL, SIGMET/AIRMET, GAFOR, secteurs, points, fond de carte, vent, isobares et espaces aériens. Touchez un SIGMET/AIRMET ou une zone GAFOR pour voir message et valeurs. La légende des couleurs se trouve aussi ici.", "En ☰ Capas, divididas en grupos (Radar, Oficina meteorológica, Sectores, Mapa base, Add), active o apague radar, Génesis, SWLL, SIGMET/AIRMET, GAFOR, sectores, puntos, mapa base, viento, isobaras y espacios aéreos. Toque un SIGMET/AIRMET o un área GAFOR para ver mensaje y valores. La leyenda de colores está también aquí.")),
 (".rvt", "map",
  ("La barra del tempo: trascina per spostarti (la lancetta gialla resta al centro). Le zone sono radar osservato, radar + genesi (ogni 10 minuti), previsione e tendenza. All'apertura sei sull'ora attuale.", "The time bar: drag to move (the yellow marker stays in the centre). The zones are observed radar, radar + genesis (every 10 minutes), forecast and trend. On opening you are at the current time.",
   "La barre du temps : faites glisser pour vous déplacer (le repère jaune reste au centre). Les zones sont radar observé, radar + genèse (toutes les 10 minutes), prévision et tendance. À l'ouverture, vous êtes sur l'heure actuelle.", "La barra del tiempo: arrastre para moverse (el marcador amarillo queda en el centro). Las zonas son radar observado, radar + génesis (cada 10 minutos), previsión y tendencia. Al abrir está en la hora actual.")),
 (".mstrip", "map",
  ("La striscia oraria mostra il rischio VFR del punto in vista per le prossime ore: OK, nebbia, nubi basse, fenomeni.", "The hourly strip shows the VFR risk of the point in view for the next hours: OK, fog, low cloud, phenomena.",
   "La bande horaire montre le risque VFR du point affiché pour les prochaines heures : OK, brouillard, nuages bas, phénomènes.", "La franja horaria muestra el riesgo VFR del punto en vista para las próximas horas: OK, niebla, nubes bajas, fenómenos.")),
 (".tabbar", "map",
  ("La barra in basso ha sei schede: Radar (mappa e dati), Briefing, Meteo Chart (bollettini, SIGMET/AIRMET, GAFOR, carte), Utility (calcoli e cartina), Risorse (link utili) e Info (tutorial, spiegazioni, crediti).", "The bottom bar has six tabs: Radar (map and data), Briefing, Meteo Chart (bulletins, SIGMET/AIRMET, GAFOR, charts), Utility (calculators and chart), Resources (useful links) and Info (tutorial, explanations, credits).",
   "La barre du bas a six onglets : Radar (carte et données), Briefing, Meteo Chart (bulletins, SIGMET/AIRMET, GAFOR, cartes), Utility (calculs et carte), Ressources (liens utiles) et Info (tutoriel, explications, crédits).", "La barra de abajo tiene seis pestañas: Radar (mapa y datos), Briefing, Meteo Chart (boletines, SIGMET/AIRMET, GAFOR, cartas), Utility (cálculos y carta), Recursos (enlaces útiles) e Info (tutorial, explicaciones, créditos).")),
 (".tab.on .subbar", "office",
  ("In Briefing trovi tre pagine: Meteo (bollettino, SIGMET/AIRMET, GAFOR, carte), Training (le tre attività, le ore migliori, METAR/TAF, vento sulla pista, alba e tramonto) e Rischio.", "Briefing has three pages: Weather (bulletin, SIGMET/AIRMET, GAFOR, charts), Training (the three activities, best hours, METAR/TAF, wind on the runway, sunrise and sunset) and Risk.",
   "Briefing a trois pages : Météo (bulletin, SIGMET/AIRMET, GAFOR, cartes), Training (les trois activités, les meilleures heures, METAR/TAF, vent sur la piste, lever et coucher) et Risque.", "Briefing tiene tres páginas: Tiempo (boletín, SIGMET/AIRMET, GAFOR, cartas), Training (las tres actividades, las mejores horas, METAR/TAF, viento en la pista, salida y puesta) y Riesgo.")),
 ("#cm-card", "office",
  ("In cima al Briefing la mini mappa mostra Urbe con radar, circuiti indicativi e la pista in uso illuminata.", "At the top of the Briefing the mini map shows Urbe with radar, indicative circuits and the runway in use lit up.",
   "En haut du Briefing, la mini-carte montre Urbe avec radar, circuits indicatifs et la piste en service éclairée.", "Arriba en el Briefing el minimapa muestra Urbe con radar, circuitos indicativos y la pista en uso iluminada.")),
 ("#ra", "risk",
  ("Nel Rischio scegli l'attività, guarda fuori e rispondi alle domande: il quadro si aggiorna. Sono elementi a supporto dell'istruttore, a cui spetta ogni decisione. «Azzera risposte» ricomincia da capo.", "In Risk choose the activity, look outside and answer the questions: the picture updates. They are elements supporting the instructor, who makes every decision. “Reset answers” starts over.",
   "Dans Risque, choisissez l'activité, regardez dehors et répondez : le tableau se met à jour. Ce sont des éléments à l'appui de l'instructeur, à qui revient toute décision. « Réinitialiser » repart de zéro.", "En Riesgo elija la actividad, mire fuera y responda: el cuadro se actualiza. Son elementos de apoyo al instructor, a quien corresponde toda decisión. «Borrar respuestas» empieza de nuevo.")),
 (".tut", "info",
  ("In Info trovi il tutorial completo. Per rivedere questa guida premi «Rivedi la guida». Buon lavoro!", "In Info you find the full tutorial. To see this guide again press “Replay the guide”. Enjoy!",
   "Dans Info vous trouvez le tutoriel complet. Pour revoir ce guide, appuyez sur « Revoir le guide ». Bon travail !", "En Info encuentra el tutorial completo. Para ver de nuevo esta guía pulse «Ver la guía otra vez». ¡Buen trabajo!")),
]


def tour_html():
    st = "".join(f'<div class="tour-s" data-sel="{sel}" data-tab="{tab}">{T4(*tx)}</div>' for sel, tab, tx in TOUR)
    return (f'<div id="tour" class="tour"><div id="tour-hl"></div><div id="tour-c" class="tour-c"><div id="tour-t"></div><div class="tour-n"><span id="tour-i"></span>'
            f'<button type="button" id="tour-skip" class="tb2">{T4("Salta", "Skip", "Passer", "Saltar")}</button>'
            f'<button type="button" id="tour-next" class="tb1">{T4("Avanti", "Next", "Suivant", "Siguiente")}</button></div></div><div id="tour-src" hidden>{st}</div></div>')


def eph_card():
    """Effemeridi dell'aeroporto scelto (calcolate nel browser)."""
    tx = lambda cls, *a: f'<span class="{cls}">' + T4(*a) + "</span>"
    return ('<div class="card" id="eph"><h3>☀️ ' + T4("Effemeridi", "Ephemeris", "Éphémérides", "Efemérides") + ' · <span id="eph-ap">LIRU</span></h3>'
            '<div class="ut-ban">⚠ ' + T4("Tabella non aggiornata: far sempre riferimento ad AIP, GEN 2.7.", "Table not updated: always refer to AIP, GEN 2.7.", "Tableau non mis à jour : se référer toujours à l'AIP, GEN 2.7.", "Tabla no actualizada: consultar siempre el AIP, GEN 2.7.") + '</div><div id="eph-b" class="eph"></div><div class="s mut">' + T4(
                "Valori dalla tabella ufficiale di LIRU (AIP GEN 2.7), interpolati tra le date; per gli altri aeroporti la tabella è corretta con la differenza di posizione. Orari locali e UTC (Z). Il crepuscolo è quello civile. I limiti del volo VFR si verificano sulla normativa e sull'AIP.",
                "Values from the official LIRU table (AIP GEN 2.7), interpolated between dates; for other airports the table is corrected for the position difference. Local and UTC (Z) times. Twilight is civil twilight. VFR flight limits must be checked against regulations and the AIP.",
                "Valeurs du tableau officiel de LIRU (AIP GEN 2.7), interpolées entre les dates ; pour les autres aéroports le tableau est corrigé selon la différence de position. Heures locales et UTC (Z). Le crépuscule est civil. Les limites du vol VFR se vérifient dans la réglementation et l'AIP.",
                "Valores de la tabla oficial de LIRU (AIP GEN 2.7), interpolados entre fechas; para los demás aeropuertos la tabla se corrige con la diferencia de posición. Horas locales y UTC (Z). El crepúsculo es civil. Los límites del vuelo VFR se comprueban en la normativa y el AIP.") + '</div>'
            '<div id="eph-t" hidden>' + tx("e-r", "Alba", "Sunrise", "Lever", "Salida") + tx("e-s", "Tramonto", "Sunset", "Coucher", "Puesta") + tx("e-t", "Oggi", "Today", "Aujourd'hui", "Hoy") + tx("e-m", "Domani", "Tomorrow", "Demain", "Mañana")
            + tx("e-c", "Crepuscolo", "Twilight", "Crépuscule", "Crepúsculo") + tx("e-n", "Dopodomani", "Day after", "Après-demain", "Pasado mañana") + '</div></div>')


def rw_html(metar_txt, hrs, now):
    """Pagina Pista e Sole: animazione del vento sulla pista di LIRU ed effemeridi (calcolate nel browser)."""
    import html as _h
    wnd = []
    m = re.search(r"\b(\d{3}|VRB)(\d{2,3})(?:G(\d{2,3}))?KT\b", metar_txt or "")
    if m:
        wnd.append({"l": "M", "t": now.strftime("%H:%M") + "Z", "wd": None if m.group(1) == "VRB" else int(m.group(1)),
                    "ws": int(m.group(2)), "wg": int(m.group(3)) if m.group(3) else None})
    for h in (hrs or [])[:30]:
        if h.get("ws") is None:
            continue
        wnd.append({"l": "F", "t": h["t"][11:13] + "Z", "wd": None if h.get("wd") is None else int(round(h["wd"])),
                    "ws": int(round(h["ws"])), "wg": None if h.get("wg") is None else int(round(h["wg"]))})
    dj = _h.escape(json.dumps(wnd), quote=True)
    tx = lambda cls, *a: f'<span class="{cls}">' + T4(*a) + "</span>"
    labels = (tx("t-R", "da destra", "from right", "de droite", "de la derecha") + tx("t-L", "da sinistra", "from left", "de gauche", "de la izquierda")
              + tx("t-hw", "in faccia", "headwind", "de face", "de frente") + tx("t-tw", "in coda", "tailwind", "arrière", "de cola")
              + tx("t-calm", "Vento calmo", "Calm wind", "Vent calme", "Viento en calma") + tx("t-var", "Vento variabile", "Variable wind", "Vent variable", "Viento variable")
              + tx("t-m", "METAR attuale", "Current METAR", "METAR actuel", "METAR actual") + tx("t-f", "Previsione modello", "Model forecast", "Prévision du modèle", "Previsión del modelo")
              + tx("t-g", "raffiche", "gusts", "rafales", "rachas") + tx("t-best", "più favorevole", "most favourable", "plus favorable", "más favorable"))
    return (
        '<h2>' + T4("Pista e Sole", "Runway and Sun", "Piste et Soleil", "Pista y Sol") + ' · LIRU</h2>'
        '<div class="card" id="rw" data-j="' + dj + '"><h3>' + T4("Vento sulla pista", "Wind on the runway", "Vent sur la piste", "Viento en la pista") + '</h3>'
        '<div class="s mut">' + T4("Pista in uso a Roma Urbe, vento dal METAR o dalla previsione (segue l'orario scelto).",
                                  "Runway in use at Roma Urbe, wind from the METAR or forecast (follows the chosen time).",
                                  "Piste en service à Rome Urbe, vent du METAR ou de la prévision (suit l'heure choisie).",
                                  "Pista en uso en Roma Urbe, viento del METAR o de la previsión (sigue la hora elegida).") + '</div>'
        '<svg id="rw-svg" viewBox="0 0 320 320" class="rw-svg" style="display:none"></svg>'
        '<div class="rw-ctl"><input type="range" id="rw-sl" min="0" max="0" value="0" hidden><div id="rw-when" class="s"></div></div>'
        '<div class="rw-xw">' + T4("Soglia traverso di riferimento", "Reference crosswind threshold", "Seuil de vent traversier de référence", "Umbral de viento cruzado de referencia")
        + ' <select id="rw-lim"><option>8</option><option>10</option><option>12</option><option selected>15</option><option>20</option></select> <button type="button" id="rw-lock" class="pvb" style="flex:none;padding:3px 9px">🔓</button> kt</div>'
        '<div id="rw-tab" class="rw-tab"></div>'
        '<div class="s mut">' + T4("Valori calcolati dal vento a 10 m: sono solo un riferimento. Limiti dell'aeromobile, esperienza e decisione restano all'istruttore.",
                                  "Values computed from the 10 m wind: for reference only. Aircraft limits, experience and decision rest with the instructor.",
                                  "Valeurs calculées à partir du vent à 10 m : à titre de référence seulement. Limites de l'avion, expérience et décision restent à l'instructeur.",
                                  "Valores calculados con el viento a 10 m: solo como referencia. Límites de la aeronave, experiencia y decisión quedan al instructor.") + '</div>'
        '<div id="rw-txt" hidden>' + labels + '</div></div>'
        '<script>' + RW_JS + '</script>')


RW_JS = r"""
(function(){var R=document.getElementById("rw");if(!R)return;var W=[];try{W=JSON.parse(R.dataset.j)}catch(e){}
var svg=document.getElementById("rw-svg"),sl=document.getElementById("rw-sl"),wh=document.getElementById("rw-when"),tb=document.getElementById("rw-tab"),lim=document.getElementById("rw-lim");
function tx(c){var e=document.querySelector("#rw-txt .t-"+c);var q=e&&(e.querySelector("span."+(window.LANG||"it"))||e);return q?q.textContent:""}
try{var sv=localStorage.getItem("xw");if(sv)lim.value=sv}catch(e){}
sl.max=Math.max(0,W.length-1);
var RW=[{n:"16",h:163},{n:"34",h:343}],cur=null,ph=0;
function comp(w,h){var a=(w.wd-h)*Math.PI/180;return {hw:w.ws*Math.cos(a),xw:w.ws*Math.sin(a),g:w.wg?{hw:w.wg*Math.cos(a),xw:w.wg*Math.sin(a)}:null}}
function col(v,l){v=Math.abs(v);return v<=l*.5?"#2e9d57":v<=l?"#e0a100":"#d62b2b"}
function setup(){var s='<defs><radialGradient id="rg" cx="50%" cy="50%" r="60%"><stop offset="0" stop-color="#8fc46f"/><stop offset="1" stop-color="#5f9a4e"/></radialGradient><linearGradient id="sky" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#2b3f55"/><stop offset="1" stop-color="#1c2a38"/></linearGradient></defs>';
s+='<rect width="320" height="320" rx="22" fill="url(#sky)"/><circle cx="160" cy="160" r="146" fill="url(#rg)" stroke="#fff" stroke-opacity=".85" stroke-width="3"/>';
var k,a,x1,y1,x2,y2,l;for(k=0;k<360;k+=10){a=k*Math.PI/180;l=k%30===0?10:5;x1=160+Math.sin(a)*146;y1=160-Math.cos(a)*146;x2=160+Math.sin(a)*(146-l);y2=160-Math.cos(a)*(146-l);s+='<line x1="'+x1.toFixed(1)+'" y1="'+y1.toFixed(1)+'" x2="'+x2.toFixed(1)+'" y2="'+y2.toFixed(1)+'" stroke="#fff" stroke-opacity=".8" stroke-width="'+(k%90===0?2.4:1.2)+'"/>'}
[["N",0],["E",90],["S",180],["W",270]].forEach(function(q){var a=q[1]*Math.PI/180;s+='<text x="'+(160+Math.sin(a)*126).toFixed(1)+'" y="'+(164-Math.cos(a)*126).toFixed(1)+'" fill="#fff" font-size="13" font-weight="800" text-anchor="middle" opacity=".95">'+q[0]+'</text>'});
s+='<g id="rw-g" transform="translate(160 160) rotate(163)"><rect x="-17" y="-104" width="34" height="208" rx="3" fill="#2f353b"/><rect x="-14" y="-101" width="28" height="202" fill="#3d444b"/><rect x="-15" y="-101" width="1.6" height="202" fill="#fff" opacity=".8"/><rect x="13.4" y="-101" width="1.6" height="202" fill="#fff" opacity=".8"/><line x1="0" y1="-84" x2="0" y2="84" stroke="#fff" stroke-dasharray="12 9" stroke-width="2.2"/>';
for(k=-3;k<=3;k++){s+='<rect x="'+(k*3.6-1)+'" y="-98" width="2" height="12" fill="#fff"/><rect x="'+(k*3.6-1)+'" y="86" width="2" height="12" fill="#fff"/>'}
s+='<text x="0" y="-60" fill="#fff" font-size="15" font-weight="800" text-anchor="middle" transform="rotate(180 0 -60)">34</text><text x="0" y="68" fill="#fff" font-size="15" font-weight="800" text-anchor="middle">16</text></g>';
s+='<g id="rw-p"></g><g id="rw-ac"></g><g id="rw-wa" transform="translate(160 160)"></g>';
s+='<g transform="translate(44 40)"><rect x="-26" y="-22" width="52" height="44" rx="10" fill="#000" opacity=".25"/><line x1="-14" y1="14" x2="-14" y2="-12" stroke="#ddd" stroke-width="3"/><g transform="translate(-14 -12)"><g id="rw-sk"><path d="M0 -5 L28 -3.6 L28 3.6 L0 5Z" fill="#ff6a2b"/><path d="M7 -4.7 L12 -4.4 L12 4.4 L7 4.7Z M17 -4.2 L22 -3.9 L22 3.9 L17 4.2Z" fill="#fff"/></g></g></g>';
s+='<rect x="76" y="286" width="168" height="26" rx="13" fill="#000" opacity=".55"/><text id="rw-lbl" x="160" y="304" fill="#fff" font-size="15" font-weight="800" text-anchor="middle"></text>';svg.innerHTML=s}
var PT=[];for(var i=0;i<22;i++)PT.push({x:Math.random()*320,y:Math.random()*320,s:.6+Math.random()*.8});
function best(w){var a=RW.map(function(r){var c=comp(w,r.h);return {r:r,c:c}});return a[0].c.hw>=a[1].c.hw?a[0]:a[1]}
function wa(w){var g=document.getElementById('rw-wa');if(!g)return;if(!w||w.wd==null||w.ws<=1){g.innerHTML='';return}g.setAttribute('transform','translate(160 160) rotate('+w.wd+')');g.innerHTML='<path d="M0 -146 L11 -126 L4 -126 L4 -108 L-4 -108 L-4 -126 L-11 -126Z" fill="#ff4b4b" stroke="#fff" stroke-width="1.5" transform="rotate(180 0 -127)"/>'}
function upd(){var w=W[+sl.value];wa(w);cur=w;try{localStorage.setItem("xw",lim.value)}catch(e){}if(!w){tb.innerHTML="";wh.textContent="—";return}
var L=+lim.value;wh.innerHTML="<b>"+w.t+"</b> · "+tx(w.l==="M"?"m":"f");
var vr=w.wd==null,calm=w.ws<=1;var rows="";
if(vr||calm){try{window.__rwUse&&window.__rwUse(null)}catch(e){}tb.innerHTML="<div class='s'><b>"+tx(calm?"calm":"var")+"</b> · "+w.ws+" kt</div>";document.getElementById("rw-lbl").textContent=w.ws+" kt";return}
var b=best(w);try{window.__rwUse&&window.__rwUse(b.r.n)}catch(e){}
RW.forEach(function(r){if(b.r!==r)return;var c=comp(w,r.h),side=c.xw>0?tx("R"):tx("L"),hw=Math.round(c.hw),xw=Math.round(Math.abs(c.xw));
var gx=c.g?Math.round(Math.abs(c.g.xw)):null;
rows+="<div class='rw-r"+(b.r===r?" best":"")+"'><div class='rw-h'><b>RWY "+r.n+"</b>"+(b.r===r?"<span class='rw-star'>★ "+tx("best")+"</span>":"")+"</div><div class='rw-n'><div><big style='color:"+(hw>=0?"#1f8a4c":"#d62b2b")+"'>"+Math.abs(hw)+"</big><small>kt "+(hw>=0?tx("hw"):tx("tw"))+"</small></div><div><big style='color:"+col(c.xw,L)+"'>"+xw+"</big><small>kt "+side+"</small></div></div>"+(gx!=null?"<div class='rw-g'>"+tx("g")+" "+Math.round(w.wg)+" kt → "+gx+" kt</div>":"")+"</div>"});
tb.innerHTML=rows;document.getElementById("rw-lbl").textContent=w.wd+"° / "+w.ws+(w.wg?"G"+w.wg:"")+" kt"}
function frame(t){requestAnimationFrame(frame);var T=document.getElementById("rw");if(!T||!T.offsetParent||!cur)return;ph=(ph+.012)%1;
var w=cur,pg=document.getElementById("rw-p");if(!pg)return;var vr=w.wd==null,sp=Math.min(w.ws,40)/40*3+.4,a=((vr?0:w.wd)+180-90)*Math.PI/180,dx=Math.cos(a)*sp,dy=Math.sin(a)*sp,h="";
if(!vr&&w.ws>1)PT.forEach(function(p){p.x+=dx*p.s;p.y+=dy*p.s;if(p.x<-20)p.x+=340;if(p.x>340)p.x-=340;if(p.y<-20)p.y+=340;if(p.y>340)p.y-=340;var l=8+w.ws*.6;h+='<line x1="'+p.x+'" y1="'+p.y+'" x2="'+(p.x-Math.cos(a)*l)+'" y2="'+(p.y-Math.sin(a)*l)+'" stroke="#9fd8ff" stroke-opacity=".55" stroke-width="1.6" stroke-linecap="round"/>'});
pg.innerHTML=h;var sk=document.getElementById("rw-sk");if(sk&&!vr&&w.ws>1)sk.setAttribute("transform","rotate("+(w.wd+90+Math.sin(t/260)*6)+")");else if(sk)sk.setAttribute("transform","rotate(90)");
var ac=document.getElementById("rw-ac");if(vr||w.ws<=1){ac.innerHTML="";return}var b=best(w),hd=b.r.h,tH=hd+180;/* il velivolo atterra in direzione hd? pista n: heading = direzione di atterraggio */
var land=b.r.h+180;/* pista 16 -> si atterra verso 163; la geometria usa h come asse: atterraggio verso h */
var dir=b.r.h,rad=dir*Math.PI/180,ux=Math.sin(rad),uy=-Math.cos(rad),dist=(1-ph)*190-60,px=160-ux*(dist)+0,py=160-uy*(dist);
var cr=Math.asin(Math.max(-1,Math.min(1,b.c.xw/65)))*180/Math.PI;ac.innerHTML='<g transform="translate('+px+' '+py+') rotate('+(dir-cr)+')"><path d="M0 -11 L3 -2 L13 3 L13 6 L3 4 L2 10 L5 12 L5 14 L0 13 L-5 14 L-5 12 L-2 10 L-3 4 L-13 6 L-13 3 L-3 -2Z" fill="#fff" stroke="#e0242c" stroke-width="1.2"/></g>'}
(function(){var lk=document.getElementById("rw-lock");if(!lk)return;var M={it:["Scegli un PIN per bloccare il limite di vento al traverso","Inserisci il PIN istruttore","PIN errato"],en:["Choose a PIN to lock the crosswind limit","Enter the instructor PIN","Wrong PIN"],fr:["Choisissez un PIN pour verrouiller la limite de vent traversier","Saisissez le PIN instructeur","PIN erroné"],es:["Elige un PIN para bloquear el límite de viento cruzado","Introduce el PIN del instructor","PIN erróneo"]}[window.LANG||"it"]||[];
function hs(p){var e=new TextEncoder().encode("lir"+p);return crypto.subtle.digest("SHA-256",e).then(function(b){return Array.from(new Uint8Array(b)).map(function(x){return ("0"+x.toString(16)).slice(-2)}).join("")})}
function st(){var h=null,u=null;try{h=localStorage.getItem("xwp");u=sessionStorage.getItem("xwu")}catch(e){}var locked=!!h&&u!=="1";lim.disabled=locked;lk.textContent=locked?"🔒":"🔓"}
lk.onclick=function(){var h=null,u=null;try{h=localStorage.getItem("xwp");u=sessionStorage.getItem("xwu")}catch(e){}
if(!h){var p=prompt(M[0]);if(!p)return;hs(p).then(function(x){try{localStorage.setItem("xwp",x);sessionStorage.removeItem("xwu")}catch(e){}st()})}
else if(u!=="1"){var q=prompt(M[1]);if(!q)return;hs(q).then(function(x){if(x===h){try{sessionStorage.setItem("xwu","1")}catch(e){}st()}else alert(M[2])})}
else{try{sessionStorage.removeItem("xwu")}catch(e){}st()}};st()})();
sl.oninput=upd;lim.onchange=upd;setup();
var auto=true,rs=null;sl.addEventListener("input",function(e){if(e.isTrusted){auto=false;clearTimeout(rs);rs=setTimeout(function(){auto=true},15000)}});
var lastT=null;function follow(){var t=window.__tsel;if(t===lastT)return;lastT=t;if(!t||t.length<13)return;var lb=t.slice(11,13)+"Z",j=-1;W.forEach(function(w,i){if(w.l==="F"&&w.t===lb)j=i});if(j>=0&&+sl.value!==j){sl.value=j;upd()}}
setInterval(follow,500);setTimeout(follow,300);
var k=0;/* MET ora corrente: indice 0 se METAR, altrimenti prima ora */sl.value=0;upd();requestAnimationFrame(frame);
/* effemeridi */
function J(y,m,d){return Date.UTC(y,m,d,12)/864e5+2440587.5}
function st(y,m,d,z){var lat=41.9515,lon=12.4986,r=Math.PI/180,n=Math.round(J(y,m,d)-2451545+.0008),Js=n-lon/360,M=(357.5291+.98560028*Js)%360,
C=1.9148*Math.sin(M*r)+.02*Math.sin(2*M*r)+.0003*Math.sin(3*M*r),lm=(M+C+180+102.9372)%360,Jt=2451545+Js+.0053*Math.sin(M*r)-.0069*Math.sin(2*lm*r),
sd=Math.sin(lm*r)*Math.sin(23.4397*r),cd=Math.cos(Math.asin(sd)),c=(Math.sin(z*r)-Math.sin(lat*r)*sd)/(Math.cos(lat*r)*cd);if(c<-1||c>1)return null;var w=Math.acos(c)/r;
return [(Jt-w/360-2440587.5)*864e5,(Jt+w/360-2440587.5)*864e5]}
function f(ms,tz){return new Intl.DateTimeFormat("it-IT",{hour:"2-digit",minute:"2-digit",timeZone:tz,hour12:false}).format(new Date(ms))}
function fm(ms){return f(ms,"Europe/Rome")+' <span class="mut">('+f(ms,"UTC")+'Z)</span>'}
function E(c){var e=document.querySelector("#eph-t .e-"+c);var q=e&&(e.querySelector("span."+(window.LANG||"it"))||e);return q?q.textContent:""}
function eph(){var now=new Date(),h='<div class="eph-g">';
[["t",0],["m",1],["n",2]].forEach(function(q){var d=new Date(Date.UTC(now.getUTCFullYear(),now.getUTCMonth(),now.getUTCDate()+q[1]));var y=d.getUTCFullYear(),m=d.getUTCMonth(),dd=d.getUTCDate(),s=st(y,m,dd,-.833);if(!s)return;
if(q[1]===0)h+='<div class="eph-big"><div class="eph-t1"><span class="eph-i">🌅</span><small>'+E("r")+'</small><big>'+f(s[0],"Europe/Rome")+'</big><em>'+f(s[0],"UTC")+'Z</em></div><div class="eph-t1"><span class="eph-i">🌇</span><small>'+E("s")+'</small><big>'+f(s[1],"Europe/Rome")+'</big><em>'+f(s[1],"UTC")+'Z</em></div></div>';
else h+='<div class="eph-l"><b>'+E(q[0])+'</b><span>🌅 '+f(s[0],"Europe/Rome")+' <em>('+f(s[0],"UTC")+'Z)</em></span><span>🌇 '+f(s[1],"Europe/Rome")+' <em>('+f(s[1],"UTC")+'Z)</em></span></div>'});
}window.__rwUpd=function(){upd();if(window.__ephUpd)window.__ephUpd()}})();
"""


def footer_html(short=False):
    if short:
        return '<div class="foot"><div class="s mut" style="text-align:center">⚠ ' + T4("Solo indicativo. La decisione finale resta dell'istruttore.", "For guidance only. The final decision rests with the instructor.", "À titre indicatif. La décision finale revient à l'instructeur.", "Solo indicativo. La decisión final corresponde al instructor.") + '</div></div>'
    disc = T("Strumento a solo scopo informativo e di supporto. Le informazioni sono generate automaticamente da modelli e fonti pubbliche e possono essere errate, incomplete o in ritardo: non sostituiscono briefing, METAR/TAF/SIGMET/AIRMET ufficiali, ATC né il giudizio dell'istruttore. Gli autori e i collaboratori non si assumono alcuna responsabilità per l'uso delle informazioni né per danni o decisioni che ne derivino. La decisione finale resta sempre dell'istruttore.",
             "For information and support purposes only. The information is generated automatically from models and public sources and may be wrong, incomplete or late: it does not replace official briefings, METAR/TAF/SIGMET/AIRMET, ATC or the instructor's judgement. The authors and contributors accept no responsibility for the use of this information or for any damage or decisions arising from it. The final decision always rests with the instructor.")
    cr = T("Creato da Claudio Pernazza con il supporto di Claude (Anthropic)", "Created by Claudio Pernazza with the support of Claude (Anthropic)")
    lim = T("I dati si aggiornano ogni pochi minuti ma possono ritardare: controlla l'indicatore «Dati di N min fa». Il modello può sbagliare posizione e orario dei fenomeni. Confronta sempre con le fonti ufficiali e con ciò che vedi fuori. La decisione finale resta dell'istruttore.",
            "Data refresh every few minutes but can be late: check the “Data N min ago” indicator. The model can get the position and timing of phenomena wrong. Always compare with official sources and with what you see outside. The final decision rests with the instructor.")
    return f'<div class="foot"><div class="cr">{cr}</div></div>'


MODEL_CANDIDATES = ["italia_meteo_arpae_icon_2i", "icon_eu", "ecmwf_ifs025", "meteofrance_seamless", "icon_global", "gfs_seamless", "gem_seamless", "ukmo_seamless"]
MODEL_PRIOR = {"italia_meteo_arpae_icon_2i": 1.0, "icon_eu": 0.9, "ecmwf_ifs025": 0.9, "meteofrance_seamless": 0.75, "icon_global": 0.65,
               "gfs_seamless": 0.6, "gem_seamless": 0.5, "ukmo_seamless": 0.65}
MODEL_NAMES = {"italia_meteo_arpae_icon_2i": "ICON-2I (Italia, 2 km)", "icon_eu": "ICON-EU (7 km)", "ecmwf_ifs025": "ECMWF IFS",
               "meteofrance_seamless": "Météo-France (ARPEGE)", "icon_global": "ICON globale", "gfs_seamless": "GFS (NOAA)",
               "gem_seamless": "GEM (Canada)", "ukmo_seamless": "UK Met Office"}
GRID_MODEL = MODEL
DEC_VARS = ["precipitation", "weather_code", "cape", "temperature_2m", "wind_speed_10m", "wind_gusts_10m", "cloud_cover"]
TREND_H = 24
TREND_LEADS = [3, 6, 9, 12, 15, 18]
VERIF_STATIONS = {"LIRF": (41.800, 12.239), "LIRA": (41.799, 12.595), "LIRU": (41.952, 12.499)}
MM = {}        # modelli usati, pesi e verifica: riempito da main() e letto da render()


def _om(params):
    r = requests.get("https://api.open-meteo.com/v1/forecast", params=params, timeout=40)
    if r.status_code != 200:
        raise RuntimeError(f"Open-Meteo {r.status_code}: {r.text[:200]}")
    return r.json()


def discover_models():
    """Prova uno per uno i modelli candidati (1 punto): tiene quelli che rispondono; 'full' = hanno tutte le variabili della griglia."""
    out = []
    for m in MODEL_CANDIDATES:
        try:
            hh = _om({"latitude": CENTER[0], "longitude": CENTER[1], "hourly": ",".join(GRID_VARS), "models": m, "forecast_hours": 2,
                      "timezone": "UTC", "wind_speed_unit": "kn"})["hourly"]
            if not any(v is not None for v in hh.get("precipitation", [])):
                continue
            has = lambda k: any(v is not None for v in hh.get(k, []))
            out.append({"id": m, "full": all(has(k) for k in ("precipitation", "weather_code", "cape", "temperature_2m", "wind_speed_700hPa", "wind_direction_700hPa"))})
        except Exception as e:  # noqa: BLE001
            print("modello non disponibile:", m, str(e)[:80])
    return out


def fetch_multi(points, ids):
    """Variabili decisive di tutti i modelli per i 17 punti (una sola richiesta)."""
    if len(ids) < 2:
        return None
    d = _om({"latitude": ",".join(str(p["lat"]) for p in points), "longitude": ",".join(str(p["lon"]) for p in points),
             "hourly": ",".join(DEC_VARS), "models": ",".join(ids), "forecast_hours": TREND_H, "wind_speed_unit": "kn", "timezone": "UTC"})
    locs = d if isinstance(d, list) else [d]
    times = locs[0]["hourly"]["time"]
    per = []
    for loc in locs:
        h = loc["hourly"]
        per.append({m: {v: (h.get(f"{v}_{m}") or [None] * len(times)) for v in DEC_VARS} for m in ids})
    return {"t": times, "models": ids, "p": per}


_PRECIP_TOK = re.compile(r"[-+]?(VC)?(MI|BC|PR|DR|BL|SH|TS|FZ)?(DZ|RA|SN|SG|PL|GR|GS|UP)+$")


def fetch_obs_past(ids):
    """METAR delle ultime ore e uscite 'passate' dei modelli negli stessi punti (LIRF, LIRA, LIRU)."""
    obs = None
    for hrs in (48, 24):
        try:
            r = requests.get("https://aviationweather.gov/api/data/metar", timeout=30,
                             params={"ids": ",".join(VERIF_STATIONS), "format": "json", "hours": hrs})
            obs = r.json()
            if obs:
                break
        except Exception as e:  # noqa: BLE001
            print("verifica: METAR non disponibili:", str(e)[:80])
    st = list(VERIF_STATIONS.items())
    d = _om({"latitude": ",".join(str(v[0]) for _, v in st), "longitude": ",".join(str(v[1]) for _, v in st),
             "hourly": "precipitation,wind_speed_10m,temperature_2m", "models": ",".join(ids), "past_days": 2, "forecast_days": 1,
             "wind_speed_unit": "kn", "timezone": "UTC"})
    locs = d if isinstance(d, list) else [d]
    past = {}
    for (name, _), loc in zip(st, locs):
        h = loc["hourly"]
        past[name] = {"time": h["time"]}
        for m in ids:
            past[name][m] = {v: (h.get(f"{v}_{m}") if len(ids) > 1 else h.get(v)) or [None] * len(h["time"])
                             for v in ("precipitation", "wind_speed_10m", "temperature_2m")}
    return obs or [], past


def score_models(obs, past, ids):
    """Confronta ogni modello con i METAR: pioggia si'/no (CSI), errore medio sul vento e sulla temperatura."""
    per = {}
    for o in obs:
        stn, ts = o.get("icaoId"), o.get("obsTime")
        if stn not in past or ts is None:
            continue
        lab = dt.datetime.fromtimestamp(math.ceil(ts / 3600) * 3600, dt.timezone.utc).strftime("%Y-%m-%dT%H:00")
        d = per.setdefault((stn, lab), {"p": False, "ws": [], "t": []})
        wx = o.get("wxString")
        d["p"] = d["p"] or (bool(re.search(r"(RA|DZ|SH|TS|SN|GR|GS|SG|PL|UP)", wx)) if wx else any(_PRECIP_TOK.match(t) for t in (o.get("rawOb") or "").split()[3:]))
        if o.get("wspd") is not None:
            d["ws"].append(o["wspd"])
        if o.get("temp") is not None:
            d["t"].append(o["temp"])
    tix = {stn: {t: i for i, t in enumerate(p["time"])} for stn, p in past.items()}
    n_ev = sum(1 for d in per.values() if d["p"])
    scores = {}
    for m in ids:
        hit = miss = fa = cn = 0
        wae, tae = [], []
        for (stn, lab), d in per.items():
            i = tix[stn].get(lab)
            pm = past[stn].get(m)
            if i is None or not pm:
                continue
            P = pm["precipitation"][i]
            if P is not None:
                ev = P >= 0.1
                if d["p"]:
                    hit, miss = hit + ev, miss + (not ev)
                else:
                    fa, cn = fa + ev, cn + (not ev)
            w = pm["wind_speed_10m"][i]
            if w is not None and d["ws"]:
                wae.append(abs(w - sum(d["ws"]) / len(d["ws"])))
            t = pm["temperature_2m"][i]
            if t is not None and d["t"]:
                tae.append(abs(t - sum(d["t"]) / len(d["t"])))
        csi = hit / (hit + miss + fa) if n_ev >= 2 and (hit + miss + fa) else None
        wm = sum(wae) / len(wae) if wae else None
        tm_ = sum(tae) / len(tae) if tae else None
        comp = [(0.5, csi), (0.25, None if wm is None else max(0.0, 1 - wm / 8)), (0.25, None if tm_ is None else max(0.0, 1 - tm_ / 3))]
        comp = [(w, v) for w, v in comp if v is not None]
        scores[m] = {"s": (sum(w * v for w, v in comp) / sum(w for w, _ in comp)) if comp else None, "csi": csi, "wmae": wm, "tmae": tm_,
                     "hit": hit, "miss": miss, "fa": fa}
    return {"scores": scores, "n": len(per), "events": n_ev}


def verify_models(ids):
    obs, past = fetch_obs_past(ids)
    return score_models(obs, past, ids)


def model_weights(ids, skill):
    """Peso di ogni modello: un po' di fiducia di partenza (prior) piu' la verifica recente sui METAR (se ci sono abbastanza dati)."""
    w = {}
    for m in ids:
        pr = MODEL_PRIOR.get(m, 0.5)
        sc = ((skill or {}).get("scores", {}).get(m) or {}).get("s")
        w[m] = pr if sc is None or (skill or {}).get("n", 0) < 12 else 0.35 * pr + 0.65 * sc
    w = {m: v ** 1.5 for m, v in w.items()}          # chi ha indovinato di piu' pesa piu' che proporzionalmente
    z = sum(w.values()) or 1.0
    return {m: v / z for m, v in w.items()}


def consensus_code(votes):
    """votes = [(peso, codice|None), ...] -> (codice di consenso, modelli a favore, modelli totali)."""
    tot = sum(w for w, _ in votes)
    yes = sum(1 for _, c in votes if c)
    if not tot or sum(w for w, c in votes if c) / tot < 0.5:
        return None, yes, len(votes)
    byc = {}
    for w, c in votes:
        if c:
            byc[c] = byc.get(c, 0) + w
    ts = {c: w for c, w in byc.items() if "TS" in c}
    if ts and sum(ts.values()) / tot >= 0.35:
        return max(ts, key=ts.get), yes, len(votes)
    return max(byc, key=lambda c: (byc[c], RANK[c])), yes, len(votes)


def _wmean(vals):
    vv = [(w, v) for w, v in vals if v is not None]
    return sum(w * v for w, v in vv) / sum(w for w, _ in vv) if vv else None


def _wmedian(vals):
    vv = sorted((v, w) for w, v in vals if v is not None)
    if not vv:
        return None
    half, acc = sum(w for _, w in vv) / 2, 0
    for v, w in vv:
        acc += w
        if acc >= half:
            return v


def blend_series(series, multi, weights):
    """Sostituisce, ora per ora, il fenomeno (voto pesato dei modelli) e CAPE/raffiche/vento/pioggia (media o mediana pesata)."""
    if not multi:
        return
    mt = {t: i for i, t in enumerate(multi["t"])}
    for pi, sr in enumerate(series):
        h = sr["hourly"]
        n = len(h["time"])
        md = multi["p"][pi]
        cons = [None] * n
        for key in ("cape", "wind_gusts_10m", "wind_speed_10m", "precipitation"):
            h[key] = list(h.get(key) or [None] * n)
        for i, t in enumerate(h["time"]):
            j = mt.get(t)
            if j is None:
                continue
            rows = []
            for m in multi["models"]:
                d = md.get(m)
                if not d or d["precipitation"][j] is None:
                    continue
                hh = {"precipitation": [d["precipitation"][j]], "showers": [None], "weather_code": [d["weather_code"][j]],
                      "cape": [d["cape"][j]], "temperature_2m": [d["temperature_2m"][j]]}
                rows.append((weights.get(m, 0.5), phenomenon(hh, 0), d))
            if len(rows) < 2:
                continue
            cons[i] = consensus_code([(w, c) for w, c, _ in rows])
            wet = [(w, d["precipitation"][j]) for w, _, d in rows if d["precipitation"][j] >= 0.1]
            for key, var, fn in (("cape", "cape", _wmedian), ("wind_gusts_10m", "wind_gusts_10m", _wmean), ("wind_speed_10m", "wind_speed_10m", _wmean),
                                 ("precipitation", "precipitation", _wmean)):
                v = fn([(w, d[var][j]) for w, _, d in rows])
                if key == "precipitation":                  # con consenso: media dei modelli che prevedono pioggia; senza: niente
                    v = _wmean(wet) if cons[i][0] else min(v or 0.0, 0.09)
                if v is not None:
                    h[key][i] = v
        h["_cons"] = cons


def fetch_airports_day():
    """Serie oraria (oggi, domani, dopodomani) di tutti gli aeroporti del menu: serve a METAR e TAF fittizi."""
    ks = sorted(AIRPORT_MENU)
    d = _om({"latitude": ",".join(str(AIRPORT_MENU[k][0]) for k in ks), "longitude": ",".join(str(AIRPORT_MENU[k][1]) for k in ks),
             "hourly": ",".join(DAY_VARS), "models": MODEL, "wind_speed_unit": "kn", "timezone": "UTC", "forecast_days": 3})
    locs = d if isinstance(d, list) else [d]
    return {k: loc["hourly"] for k, loc in zip(ks, locs)}


def missing_vars(series):
    return [v for v in EXTRA if not any(_vals(s.get("hourly", {}).get(v)) for s in series)]


WMS = "https://view.eumetsat.int/geoserver/wms"
SAT_LAYERS = {"geocolour": "mtg_fd:rgb_geocolour", "ir": "mtg_fd:ir105_hrfi"}


def _last_times(text, n=7):
    parse = lambda x: dt.datetime.strptime(x.strip().replace("Z", "")[:19], "%Y-%m-%dT%H:%M:%S")
    fmt_ = lambda t: t.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    last = text.split(",")[-1].strip()
    if "/" in last:                                   # inizio/fine/periodo, es. .../PT10M
        _, end, step = last.split("/")
        mins = int(step[2:-1]) if step.startswith("PT") and step.endswith("M") else 10
        return [fmt_(parse(end) - dt.timedelta(minutes=mins * i)) for i in reversed(range(n))]
    return [fmt_(parse(x)) for x in text.split(",")][-n:]


def sat_times():
    out = {k: [] for k in SAT_LAYERS}
    try:
        import xml.etree.ElementTree as ET
        r = requests.get(WMS, params={"service": "WMS", "request": "GetCapabilities", "version": "1.3.0"}, timeout=60)
        r.raise_for_status()
        for el in ET.fromstring(r.content).iter():
            if el.tag.split("}")[-1] != "Layer":
                continue
            kids = {c.tag.split("}")[-1]: c for c in el if c.tag.split("}")[-1] in ("Name", "Dimension")}
            name = kids["Name"].text if "Name" in kids else None
            for key, lay in SAT_LAYERS.items():
                d = kids.get("Dimension")
                if name == lay and d is not None and d.text and d.get("name", "").lower() == "time":
                    out[key] = _last_times(d.text)
    except Exception as e:  # noqa: BLE001
        print("satellite: GetCapabilities non riuscito:", e)
    return out


def fetch_metar():
    try:
        r = requests.get("https://aviationweather.gov/api/data/metar",
                         params={"ids": METAR_STATIONS, "format": "json", "hours": 2}, timeout=20)
        r.raise_for_status()
        latest = {}
        for m in r.json():
            icao = m.get("icaoId")
            if icao and (icao not in latest or m.get("obsTime", 0) > latest[icao].get("obsTime", 0)):
                latest[icao] = m
        return [(k, v.get("rawOb", "")) for k, v in sorted(latest.items())] or [("-", "nessun METAR ricevuto")]
    except Exception as e:  # noqa: BLE001
        return [("errore", str(e))]


# ---------------------------------------------------------------- regole (provvisorie)
def _vals(arr):
    return [v for v in (arr or [])[:HORIZON_H] if v is not None]


def _max(arr):
    v = _vals(arr)
    return max(v) if v else None


def _min(arr):
    v = _vals(arr)
    return min(v) if v else None


def conv_level(cape, cin, li):
    """0..3 oppure None. Ambiente favorevole alla convezione, non previsione di celle."""
    if cape is None:
        return None
    score = 3 if cape >= 2000 else 2 if cape >= 1000 else 1 if cape >= 300 else 0
    if li is not None and li <= -4 and score < 3:
        score += 1
    if cin is not None and cin >= 150 and score > 0:   # cappello forte: abbassa
        score -= 1
    return score


def wind_level(gust_kt):
    if gust_kt is None:
        return None
    return 0 if gust_kt < 20 else 1 if gust_kt < 30 else 2 if gust_kt < 40 else 3


def to_nm(lat, lon):
    """Posizione in NM rispetto a LIRU: (x verso est, y verso nord)."""
    return ((lon - CENTER[1]) * math.cos(math.radians(CENTER[0])) * 60.0, (lat - CENTER[0]) * 60.0)


def eta_liru(p, max_miss_nm=10.0, max_min=120.0):
    """Minuti per raggiungere LIRU spostandosi in linea retta con il moto stimato; None se non ci passa."""
    if p["ring"] == 0 or not p["mkt"] or p["mkt"] < 5:
        return None
    m = math.radians(p["mdeg"])
    ux, uy = math.sin(m), math.cos(m)
    x, y = to_nm(p["lat"], p["lon"])
    along = -(x * ux + y * uy)                 # distanza lungo la traiettoria fino al punto piu' vicino a LIRU
    miss = abs(x * uy - y * ux)                # distanza minima da LIRU
    if along <= 0 or miss > max_miss_nm:
        return None
    mins = along / p["mkt"] * 60.0
    return mins if mins <= max_min else None


def compass(deg):
    return ["N", "NE", "E", "SE", "S", "SW", "W", "NW"][int((deg + 22.5) // 45) % 8]


def _at(h, key, i):
    arr = h.get(key) or []
    return arr[i] if i < len(arr) else None


def _inten(x):
    return "-" if x < 2.5 else "" if x < 7.5 else "+"


def phenomenon(h, i):
    """Codice stile METAR dedotto dal modello per l'ora i. None = nessun fenomeno."""
    P, S = _at(h, "precipitation", i), _at(h, "showers", i)
    wc, cape, t2 = _at(h, "weather_code", i), _at(h, "cape", i), _at(h, "temperature_2m", i)
    wc = int(wc) if wc is not None else None
    if P is None and wc is None:
        return None
    P = P or 0.0
    ts_wc = wc in (95, 96, 99)
    shower = ts_wc or wc in (80, 81, 82, 85, 86) or (S is not None and P > 0 and S / P >= 0.5)
    if not shower and S is None and cape is not None and cape >= TS_CAPE_MIN and P >= 0.3:
        shower = True                              # senza dati sulla pioggia convettiva: stima dal CAPE
    if t2 is not None and t2 <= 1.0 and P >= 0.1 and not ts_wc:
        return "SHSN" if shower else ("-SN" if P < 1 else "SN" if P < 3 else "+SN")
    if ts_wc or (shower and cape is not None and cape >= TS_CAPE_MIN and P >= 0.3):
        if wc in (96, 99) or ((cape or 0) >= HAIL_CAPE_MIN and P >= 5):
            return "TSGR"
        return _inten(P) + "TSRA"
    if shower and P >= 0.1:
        return _inten(P) + "SHRA"
    if wc in (51, 53, 55, 56, 57):
        return "-DZ" if wc == 51 else "DZ"
    if P >= 0.1:
        return _inten(P) + "RA"
    return None


def analyse(points, series):
    for p, s in zip(points, series):
        h = s.get("hourly", {})
        cin_abs = [abs(x) for x in _vals(h.get("convective_inhibition"))]
        p["cape"] = _max(h.get("cape"))
        p["cin"] = min(cin_abs) if cin_abs else None      # cappello piu' debole nelle ore considerate
        p["li"] = _min(h.get("lifted_index"))
        p["gust"] = _max(h.get("wind_gusts_10m"))
        p["wind"] = _max(h.get("wind_speed_10m"))
        p["precip"] = _max(h.get("precipitation"))
        fz = _vals(h.get("freezing_level_height"))
        p["frz"] = fz[0] if fz else None
        p["conv"] = conv_level(p["cape"], p["cin"], p["li"])
        p["windlvl"] = wind_level(p["gust"])
        cons = h.get("_cons")
        codes = [(cons[i][0] if cons and i < len(cons) and cons[i] is not None else phenomenon(h, i)) for i in range(HORIZON_H)]
        p["hrs"] = []                                   # dettaglio ora per ora (immagine prevista e TAF)
        for i in range(HORIZON_H):
            d, v = _at(h, "wind_direction_700hPa", i), _at(h, "wind_speed_700hPa", i)
            p["hrs"].append({"t": _at(h, "time", i), "ph": codes[i], "m": (d + 180) % 360 if d is not None else None, "k": v,
                             "wd": _at(h, "wind_direction_10m", i), "ws": _at(h, "wind_speed_10m", i),
                             "wg": _at(h, "wind_gusts_10m", i), "T": _at(h, "temperature_2m", i),
                             "Td": _at(h, "dew_point_2m", i), "cl": _at(h, "cloud_cover_low", i),
                             "P": _at(h, "pressure_msl", i), "ag": ([cons[i][1], cons[i][2]] if cons and i < len(cons) and cons[i] is not None else None),
                             "cm": _at(h, "cloud_cover_mid", i), "ch": _at(h, "cloud_cover_high", i),
                             "vi": _at(h, "visibility", i)})
        ranked = [(RANK[c], c) for c in codes if c]
        p["ph"], p["ph_i"], p["ph_time"], p["motion"] = None, None, None, None
        p["mdeg"], p["mkt"], p["eta"], p["ph_ts"] = None, None, None, None
        if ranked:
            p["ph"] = max(ranked)[1]
            p["ph_i"] = codes.index(p["ph"])
            t = _at(h, "time", p["ph_i"])
            p["ph_time"] = (t[11:13] + "Z") if t else "?"
            p["ph_ts"] = t
            d, v = _at(h, "wind_direction_700hPa", p["ph_i"]), _at(h, "wind_speed_700hPa", p["ph_i"])
            if d is not None and v is not None:
                p["motion"] = (compass((d + 180) % 360), v)   # verso dove va, stimato dal vento a 700 hPa
                p["mdeg"], p["mkt"] = (d + 180) % 360, v
                p["eta"] = eta_liru(p)
        floor = {"-TSRA": 1, "TSRA": 1, "+TSRA": 2, "TSGR": 3}.get(p["ph"])   # Conv non sotto il fenomeno
        if floor is not None and (p["conv"] is None or p["conv"] < floor):
            p["conv"] = floor
    return points


def regime(points):
    capes = [p["cape"] for p in points if p["cape"] is not None]
    if not capes:
        return T("n/d (dati di instabilità non disponibili)", "n/a (instability data unavailable)")
    if max(capes) >= 500:
        return T("convettivo (instabilità di massa d'aria)", "convective (air-mass instability)")
    if max(capes) >= 200:
        return T4(f"convezione debole (CAPE massimo {max(capes):.0f} J/kg): fenomeni isolati non esclusi, contano anche vento e forzanti dinamiche",
                 f"weak convection (maximum CAPE {max(capes):.0f} J/kg): isolated phenomena not excluded, wind and dynamic forcing also matter",
                  f"convection faible (CAPE maximal {max(capes):.0f} J/kg) : phénomènes isolés non exclus, le vent et les forçages dynamiques comptent aussi",
                  f"convección débil (CAPE máximo {max(capes):.0f} J/kg): no se excluyen fenómenos aislados, también cuentan el viento y los forzamientos dinámicos")
    return T("poco convettivo: contano soprattutto vento e forzanti dinamiche (fronti, rilievi)",
             "weakly convective: wind and dynamic forcing (fronts, terrain) matter most")


# ---------------------------------------------------------------- pagina
CSS = """
:root{--bg:#f6f7f9;--fg:#15181c;--mut:#5b6470;--card:#fff;--bd:#d9dde3;
--c0:#cfe9d4;--c1:#fff1b3;--c2:#ffd0a0;--c3:#f5a3a3;--cn:#e3e5e8;
--mapbg:#f3f1ea;--lake:#bcd7ee;--wedge:rgba(70,110,200,.12);
--m0:#4caf50;--m1:#e6c200;--m2:#f08a24;--m3:#d32f2f;--mn:#aab1b9}
@media (prefers-color-scheme:dark){:root{--bg:#101215;--fg:#e8eaed;--mut:#9aa3ad;--card:#1a1d21;--bd:#2c3137;
--c0:#24432b;--c1:#4d4519;--c2:#5a3a17;--c3:#5e2424;--cn:#2a2d31;
--mapbg:#1b1d20;--lake:#1f3a52;--wedge:rgba(120,160,255,.14);
--m0:#4caf50;--m1:#e6c200;--m2:#f08a24;--m3:#ef5350;--mn:#6b737c}}
*{box-sizing:border-box}
body{margin:0;padding:12px;background:var(--bg);color:var(--fg);font:15px/1.4 system-ui,sans-serif;max-width:640px;margin:auto}
h1{font-size:18px;margin:4px 0}h2{font-size:15px;margin:16px 0 6px}
.mut{color:var(--mut);font-size:13px}
.card{background:var(--card);border:1px solid var(--bd);border-radius:10px;padding:10px;margin:8px 0}
table{width:100%;border-collapse:collapse;table-layout:fixed}
th{font-size:13px;text-align:left;padding:4px}td{padding:3px;vertical-align:top}
.sec{font-weight:600;width:44px}
.b{border-radius:6px;padding:2px 6px;margin-bottom:2px;font-size:13px}
.c0{background:var(--c0)}.c1{background:var(--c1)}.c2{background:var(--c2)}.c3{background:var(--c3)}.cn{background:var(--cn)}
.s{font-size:12px;color:var(--mut)}
pre{white-space:pre-wrap;word-break:break-word;font-size:12px;margin:2px 0}
.warn{border-left:4px solid #c0392b}
#map{width:100%;aspect-ratio:1;max-height:82vh;border-radius:8px}
.sl{font-weight:700;font-size:11px;text-align:center;line-height:1.15;color:var(--fg);text-shadow:1px 0 var(--mapbg),-1px 0 var(--mapbg),0 1px var(--mapbg),0 -1px var(--mapbg),1px 1px var(--mapbg),-1px -1px var(--mapbg),1px -1px var(--mapbg),-1px 1px var(--mapbg);pointer-events:none}
.compass{display:grid;grid-template-columns:minmax(64px,1fr) minmax(0,3.2fr) minmax(64px,1fr);gap:4px}
.compass #map{height:auto;aspect-ratio:1;min-height:190px}
.cb{border-radius:8px;padding:4px 5px;font-size:11px;line-height:1.3;min-height:70px;overflow:hidden}
.cb b{font-size:13px}.cb .cd{font-weight:700;font-size:12px}
.leaflet-container .leaflet-tooltip{background:none!important;border:0!important;box-shadow:none!important;color:var(--fg)!important;font-size:10px;font-weight:700;padding:0!important;text-shadow:1px 0 var(--mapbg),-1px 0 var(--mapbg),0 1px var(--mapbg),0 -1px var(--mapbg),1px 1px var(--mapbg),-1px -1px var(--mapbg),1px -1px var(--mapbg),-1px 1px var(--mapbg)!important}
.leaflet-container .leaflet-tooltip:before{display:none!important}
.leaflet-rad-pane img,.leaflet-sat-pane img{image-rendering:auto!important}
.pl{font-weight:700;font-size:11px;text-align:center;color:var(--fg);text-shadow:1px 0 var(--mapbg),-1px 0 var(--mapbg),0 1px var(--mapbg),0 -1px var(--mapbg),1px 1px var(--mapbg),-1px -1px var(--mapbg),1px -1px var(--mapbg),-1px 1px var(--mapbg)}
.ar{font-size:16px;line-height:16px;text-align:center;color:var(--fg);text-shadow:1px 0 var(--mapbg),-1px 0 var(--mapbg),0 1px var(--mapbg),0 -1px var(--mapbg),1px 1px var(--mapbg),-1px -1px var(--mapbg),1px -1px var(--mapbg),-1px 1px var(--mapbg)}
.far .loc{display:none}
.cb{cursor:pointer}.taf{background:var(--bg);border:1px solid var(--bd);border-radius:6px;padding:6px;font-size:12px;white-space:pre-wrap}
.hb{font-size:13px;padding:3px 9px;border:1px solid var(--bd);border-radius:6px;background:var(--card);color:var(--fg)}.hb.on{background:var(--c1);font-weight:700}
.chip{display:inline-block;width:14px;height:14px;border-radius:50%;font-size:9px;text-align:center;line-height:14px;margin:2px 2px 0 0;color:#000}
.k0{background:var(--m0)}.k1{background:var(--m1)}.k2{background:var(--m2)}.k3{background:var(--m3)}.kn{background:var(--mn)}
summary{cursor:pointer;font-weight:600;margin:12px 0 6px}.ctl{display:flex;gap:8px;align-items:center;margin-top:6px}
.ctl input[type=range]{flex:1}.ctl button{font-size:18px;padding:2px 10px}.ctl select{font-size:14px}
.stale{color:#c0392b;font-weight:700;font-size:14px}
.hd{display:flex;gap:8px;align-items:center;margin-bottom:6px}.sn{font-size:18px}
.sc{display:flex;flex-wrap:wrap;gap:10px;align-items:flex-start}
.sc svg{flex:1 1 200px;max-width:270px;height:auto;border:1px solid var(--bd);border-radius:8px;background:var(--mapbg)}
.info{flex:1 1 190px}.ring{margin:0 0 9px}.ring .b{display:inline-block;margin-right:4px}
svg .coast{fill:none;stroke:var(--fg);stroke-width:1.3;opacity:.75}svg .lake{fill:var(--lake)}
svg .wedge{fill:var(--wedge);stroke:var(--mut);stroke-width:1}
svg .arc{fill:none;stroke:var(--mut);stroke-width:.8;stroke-dasharray:3 3}
svg .t{font-size:9px;fill:var(--fg);paint-order:stroke;stroke:var(--mapbg);stroke-width:2.5px}
svg .tb{font-size:10px;font-weight:700}svg .ap{fill:var(--mut)}svg .liru{fill:var(--fg)}
svg .pt{stroke:var(--fg);stroke-width:1.5}
svg .m0{fill:var(--m0)}svg .m1{fill:var(--m1)}svg .m2{fill:var(--m2)}svg .m3{fill:var(--m3)}svg .mn{fill:var(--mn)}
svg .arw{stroke:var(--fg);stroke-width:2.2;stroke-linecap:round}svg .ah{fill:var(--fg)}
"""


CSS += """
body{font-size:16px;max-width:780px}h1{font-size:23px;margin:2px 0}h2{font-size:17px;margin:18px 0 6px}
.top{display:flex;justify-content:space-between;align-items:flex-start;gap:8px;margin:4px 0 8px}
#age{font-size:12px;padding:3px 10px;border-radius:999px;background:var(--cn);white-space:nowrap}
#age.stale{background:var(--c3);color:var(--fg);font-weight:700}
.card{border-radius:14px;padding:12px;box-shadow:0 1px 3px rgba(0,0,0,.18)}.mapcard{padding:8px}
#map{border-radius:10px;box-shadow:inset 0 0 0 1px var(--bd)}
.bar.rv{gap:0!important;padding:0!important;border-radius:14px;background:#2f2f31!important;overflow:visible;flex-wrap:nowrap!important;align-items:stretch}
.bar.rv .btn{background:transparent!important;border:0!important;box-shadow:none!important;color:#fff!important;border-radius:14px 0 0 14px;width:56px;height:52px;flex:none;font-size:26px;padding:0!important;display:flex;align-items:center;justify-content:center}
.bar.rv #tl{display:none}
.rvt,.rvt *{user-select:none;-webkit-user-select:none}.rvt{position:relative;flex:1;height:52px;min-width:0;border-radius:0 14px 14px 0;touch-action:none;cursor:grab}
.rvt{overflow:visible}.rvc{position:absolute;inset:0;overflow:hidden;border-radius:0 14px 14px 0}.rvs{position:absolute;left:0;top:0;bottom:0;transition:transform .22s ease-out;will-change:transform}.rvs.dr{transition:none}
.rvr{position:absolute;top:0;bottom:0;display:flex;align-items:flex-start;padding-top:5px;box-sizing:border-box;color:#fff;font:600 14px system-ui,sans-serif;white-space:nowrap;padding-left:10px}
.rvr.p{background:#4b4b4e}.rvr.f{background:#363638}.rvr.n{background:#24483a}.rvr.t{background:#2b2750}
.rvx{position:absolute;bottom:0;width:1px;height:10px;background:rgba(255,255,255,.35)}.rvx.h{height:18px;background:rgba(255,255,255,.6)}
.rvl{position:absolute;bottom:20px;transform:translateX(-50%);font:600 11px system-ui,sans-serif;color:rgba(255,255,255,.75)}
.rvk{left:50%}.leaflet-rad-pane .leaflet-layer,.leaflet-rad-pane .leaflet-tile-container{transition:opacity .35s ease-in-out}.leaflet-rad-pane .leaflet-image-layer{animation:radfi .35s ease-out}@keyframes radfi{from{opacity:0}}
.rvtip{position:absolute;left:50%;bottom:calc(100% + 9px);transform:translateX(-50%);background:#c8962e;color:#fff;font:600 15px system-ui,sans-serif;padding:7px 12px;border-radius:10px;white-space:nowrap;pointer-events:none;z-index:3;box-shadow:0 2px 8px rgba(0,0,0,.35)}
.rvtip.fc{background:#e07b1f}.rvtip.tr3{background:#5b3fd0}
.rvtip::after{content:"";position:absolute;top:100%;left:50%;margin-left:-7px;border:7px solid transparent;border-top-color:inherit;border-top-color:currentColor;color:#c8962e}
.rvtip.fc::after{color:#e07b1f}.rvtip.tr3::after{color:#5b3fd0}
.rvt input[type=range]{position:absolute;width:1px;height:1px;opacity:0;pointer-events:none}
.bar{display:flex;gap:8px;align-items:center;margin-top:8px;flex-wrap:wrap}.bar input[type=range]{flex:1;min-width:110px}
.btn{font-size:18px;padding:3px 14px;border-radius:999px;border:1px solid var(--bd);background:var(--card);color:var(--fg)}
.opt{display:flex;align-items:center;gap:4px;font-size:14px}
select{font-size:14px;padding:4px 8px;border-radius:8px;border:1px solid var(--bd);background:var(--card);color:var(--fg)}
#tl{min-width:150px;text-align:right}#tl.fc{color:#f08a24}
.lgd{display:inline-block;padding:1px 8px;border-radius:999px;color:#111;font-size:12px}.lgi{background:#1d2530;color:#e6edf5;margin:2px 2px 0 0}.lgi i{display:inline-block;width:11px;height:11px;border-radius:3px;margin-right:4px;vertical-align:-1px}.lgh{display:block;font-size:11px;color:#9fb0c3;margin-top:4px}#lg2{line-height:1.7}
.tiles{display:flex;flex-wrap:wrap;gap:8px;margin:6px 0 8px}
.tile{flex:1 1 105px;border-radius:12px;padding:8px 10px;line-height:1.1}
.tile .tl{display:block;font-size:11px;letter-spacing:.5px;text-transform:uppercase;opacity:.7;margin-bottom:4px}
.tile b{font-size:22px}.tile .tu{font-size:12px;opacity:.7}
.chips{display:flex;flex-wrap:wrap;gap:5px;margin:4px 0 6px}.chips .b{display:inline-block;margin:0;font-size:13px}
.lab{font-size:12px;letter-spacing:.5px;text-transform:uppercase;color:var(--mut);margin-top:10px}
.hint{margin:10px 0 4px}
.sl>div,.cl>div,.rl>div,.ar>div,.liru>div{position:absolute}
.sl>div,.cl>div{transform:translate(-50%,-50%);white-space:nowrap}
.pill{display:flex;gap:4px;align-items:center;padding:2px 8px;border-radius:999px;font-size:11px;font-weight:700;color:#fff;box-shadow:0 1px 3px rgba(0,0,0,.45);background:rgba(110,120,130,.6)}
.pill.k0{background:rgba(67,160,71,.92)}.pill.k1{background:rgba(230,194,0,.95);color:#111}.pill.k2{background:rgba(240,138,36,.95);color:#111}.pill.k3{background:rgba(211,47,47,.95)}
.clb{display:flex;flex-direction:column;align-items:center;font-size:10px;line-height:1.15;padding:2px 6px;border-radius:8px;background:rgba(255,255,255,.9);color:#111;box-shadow:0 1px 3px rgba(0,0,0,.4)}
.clb b{font-size:11px}
.sl,.cl,.sl *,.cl *{text-shadow:none!important}
.pill{background:rgba(14,18,24,.92)!important;color:#fff!important;border:2px solid #7a8794;text-shadow:none!important}
.pill.k0{border-color:#43a047}.pill.k1{border-color:#e6c200}.pill.k2{border-color:#f08a24}.pill.k3{border-color:#ef5350}
.clb{background:rgba(14,18,24,.93)!important;color:#fff!important;border:0;border-left:4px solid #7a8794;text-shadow:none!important}
.clb.k0{border-left-color:#43a047}.clb.k1{border-left-color:#e6c200}.clb.k2{border-left-color:#f08a24}.clb.k3{border-left-color:#ef5350}
@media (prefers-color-scheme:dark){.clb{background:rgba(18,22,28,.88);color:#fff}}
.rl>div{transform:translate(-50%,-115%);font-size:10px;color:var(--fg);opacity:.85;text-shadow:0 0 2px var(--mapbg)}
.ar>div{font-size:15px;line-height:15px;color:var(--fg)}
.lm{width:12px;height:12px;margin:-6px 0 0 -6px;border:2px solid var(--fg);border-radius:50%;background:var(--mapbg)}
.lm:after{content:"";position:absolute;left:3px;top:3px;width:6px;height:6px;border-radius:50%;background:var(--fg)}
.ll{left:9px;top:-8px;font-weight:700;font-size:11px;color:var(--fg);text-shadow:1px 0 var(--mapbg),-1px 0 var(--mapbg),0 1px var(--mapbg),0 -1px var(--mapbg)}
"""


CSS += """
@keyframes rise{from{opacity:0;transform:translateY(10px)}to{opacity:1;transform:none}}
@keyframes pop{from{opacity:0;transform:scale(.7)}to{opacity:1;transform:none}}
@keyframes spin{to{transform:rotate(360deg)}}
@keyframes ping{0%{transform:scale(1);opacity:.75}100%{transform:scale(3.4);opacity:0}}
@keyframes pulse{0%,100%{box-shadow:0 0 0 0 rgba(239,83,80,.65)}60%{box-shadow:0 0 0 9px rgba(239,83,80,0)}}
@keyframes glow{0%,100%{box-shadow:0 0 0 0 rgba(239,83,80,.0)}50%{box-shadow:0 0 14px 2px rgba(239,83,80,.55)}}
@keyframes cellpulse{0%,100%{fill-opacity:.22}50%{fill-opacity:.48}}
@keyframes march{to{stroke-dashoffset:-20}}
@keyframes flow{to{stroke-dashoffset:-11}}
@keyframes fwd{0%,100%{transform:translateY(3px);opacity:.55}50%{transform:translateY(-4px);opacity:1}}
@keyframes soft{50%{opacity:.5}}
.card,.hint,h2{animation:rise .5s ease both}
.tile{animation:rise .55s ease both}.tile:nth-child(2){animation-delay:.07s}.tile:nth-child(3){animation-delay:.14s}.tile:nth-child(4){animation-delay:.21s}.tile:nth-child(5){animation-delay:.28s}
.chips .b{animation:pop .4s ease both}.chips .b:nth-child(2){animation-delay:.05s}.chips .b:nth-child(3){animation-delay:.1s}.chips .b:nth-child(4){animation-delay:.15s}.chips .b:nth-child(5){animation-delay:.2s}.chips .b:nth-child(n+6){animation-delay:.25s}
.tile{transition:transform .15s}.tile:active{transform:scale(.97)}
.tile.c3{animation:rise .55s ease both,glow 2.2s ease-in-out .6s infinite}
.btn,.opt,select{transition:transform .15s,background .2s}.btn:active{transform:scale(.9)}
.sweep{display:inline-block;width:22px;height:22px;border-radius:50%;margin-right:8px;vertical-align:-3px;position:relative;border:1.5px solid #43a047;
background:radial-gradient(circle,rgba(67,160,71,.9) 0 2px,transparent 3px),repeating-radial-gradient(circle,transparent 0 4px,rgba(67,160,71,.3) 4.5px 5px)}
.sweep:after{content:"";position:absolute;inset:0;border-radius:50%;background:conic-gradient(from 0deg,rgba(67,160,71,0) 0 290deg,rgba(67,160,71,.85) 360deg);animation:spin 2.8s linear infinite}
.leaflet-rad-pane .leaflet-layer,.leaflet-sat-pane .leaflet-layer{transition:opacity .45s ease}
.pill.k3{animation:pulse 1.7s ease-out infinite}
path.cellp{stroke-dasharray:7 5;animation:march 1.4s linear infinite}
path.cellp.k3{animation:march 1.4s linear infinite,cellpulse 1.8s ease-in-out infinite}
path.flow{stroke-dasharray:5 6;animation:flow .9s linear infinite}
.ap{display:block;animation:fwd 1.3s ease-in-out infinite}
.ping{position:absolute;width:12px;height:12px;margin:-6px 0 0 -6px;border:2px solid var(--fg);border-radius:50%;animation:ping 2.6s ease-out infinite;pointer-events:none}
#tl.fc{animation:soft 1.8s ease-in-out infinite}#age.stale{animation:soft 1s ease-in-out infinite}
body.noanim .card,body.noanim .hint,body.noanim h2,body.noanim .tile,body.noanim .chips .b,body.noanim .sweep:after,body.noanim .pill,body.noanim path.cellp,
body.noanim path.flow,body.noanim .ap,body.noanim .ping,body.noanim #tl,body.noanim #age{animation:none!important}
body.noanim .leaflet-rad-pane .leaflet-layer,body.noanim .leaflet-sat-pane .leaflet-layer{transition:none!important}
@media (prefers-reduced-motion:reduce){*{animation:none!important;transition:none!important}}
"""


CSS += """
:root{--bar:rgba(246,247,249,.88)}
@media (prefers-color-scheme:dark){:root{--bar:rgba(16,18,21,.88)}}
body{font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;max-width:860px;margin:0 auto;padding:0 0 92px}
.appbar{position:sticky;top:0;z-index:25;display:flex;align-items:center;justify-content:space-between;gap:8px;padding:10px 14px;
background:var(--bar);-webkit-backdrop-filter:blur(10px);backdrop-filter:blur(10px);border-bottom:1px solid var(--bd)}
.ttl{display:flex;align-items:center;gap:10px}.ttl h1{font-size:18px;margin:0;letter-spacing:-.2px}.ttl .sweep{margin:0;width:28px;height:28px;flex:none}.sub{font-size:12px}
#age{font-size:12px;padding:4px 10px;border-radius:999px;background:var(--cn);white-space:nowrap}
.banner{--acc:#43a047;margin:10px 14px 4px;padding:12px 14px;border-radius:16px;display:flex;gap:12px;align-items:center;font-size:15px;line-height:1.35;
border-left:6px solid var(--acc);background:var(--c0)}
.banner.b1{--acc:#e6c200;background:var(--c1)}.banner.b2{--acc:#f08a24;background:var(--c2)}.banner.b3{--acc:#ef5350;background:var(--c3);animation:glow 2.4s ease-in-out infinite}
.bi{font-size:28px;line-height:1}.bw{font-size:13px;opacity:.85;margin-top:3px}
main{padding:6px 14px 0}.tab{display:none}.tab.on{display:block;animation:rise .35s ease both}
h2{font-size:16px;margin:14px 2px 8px}.card h2{margin:0 0 10px}
.card{border-radius:18px;padding:14px;margin:10px 0;box-shadow:0 2px 8px rgba(0,0,0,.12)}.card.warn{border-left:5px solid #c0392b}
.mapcard{padding:10px}
.viewbar{display:flex;align-items:center;gap:10px;margin-bottom:8px}.viewbar label{font-size:12px;text-transform:uppercase;letter-spacing:.5px;color:var(--mut)}
.viewbar select{flex:1;font-size:15px;padding:8px 10px}
#map{border-radius:14px;max-height:68vh}
.bar{margin-top:10px}.btn{width:46px;height:46px;padding:0;border-radius:50%;font-size:18px;display:flex;align-items:center;justify-content:center;flex:none}
input[type=range]{height:30px;accent-color:#4da3ff}#tl{min-width:140px;font-size:14px}
.optd{margin-top:10px}.optd summary{cursor:pointer;font-size:14px;color:var(--mut);padding:4px 0}
.optd .bar{margin-top:6px}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px;margin:0 0 10px}
.tile{--acc:#7a8794;padding:12px 12px 10px;border-radius:16px;flex:none}
.tt{display:flex;align-items:center;gap:6px;font-size:11px;text-transform:uppercase;letter-spacing:.6px;opacity:.85}.ti{font-size:16px}
.tv{margin-top:6px}.tv b{font-size:30px;line-height:1.05;letter-spacing:-.5px}.tu{font-size:13px;opacity:.75}
.lvl{display:flex;gap:4px;margin-top:10px}.lvl i{flex:1;height:6px;border-radius:3px;background:rgba(127,127,127,.28)}.lvl i.on{background:var(--acc)}
.tc{font-size:12px;opacity:.85;margin-top:6px;min-height:15px}
.tile.c0{--acc:#43a047}.tile.c1{--acc:#e6c200}.tile.c2{--acc:#f08a24}.tile.c3{--acc:#ef5350}
.tabbar{position:fixed;left:0;right:0;bottom:0;z-index:40;display:flex;justify-content:center;gap:4px;padding:6px 8px calc(6px + env(safe-area-inset-bottom));
background:var(--bar);-webkit-backdrop-filter:blur(12px);backdrop-filter:blur(12px);border-top:1px solid var(--bd)}
.tabbar button{flex:1;max-width:210px;display:flex;flex-direction:column;align-items:center;gap:2px;padding:6px 4px;border:0;border-radius:14px;background:none;color:var(--mut);font-size:11px;font-weight:600;font-family:inherit}
.tabbar button .ic{font-size:22px;line-height:1.1;filter:grayscale(.6)}.tabbar button.on{background:var(--cn);color:var(--fg)}.tabbar button.on .ic{filter:none}
.tabbar button:active{transform:scale(.94)}
.st{margin:10px 0}.st .hd .sn{font-size:20px}
.sp{scroll-margin-top:70px}
@media (min-width:700px){.tabbar{max-width:560px;left:50%;right:auto;transform:translateX(-50%);border-radius:20px 20px 0 0;border:1px solid var(--bd)}}
"""


CSS += """
span.en,span.fr,span.es{display:none}body.en span.it,body.fr span.it,body.es span.it{display:none}body.en span.en{display:inline}body.fr span.fr{display:inline}body.es span.es{display:inline}
.rt{display:flex;align-items:center;gap:8px;flex-wrap:wrap;justify-content:flex-end}
.lang{display:flex;border:1px solid var(--bd);border-radius:999px;overflow:hidden}
.lang button{border:0;background:none;color:var(--mut);font-weight:700;font-size:12px;padding:5px 10px;font-family:inherit}.lang button.on{background:var(--cn);color:var(--fg)}
.tile{position:relative}.tile[data-info]:after{content:"ⓘ";position:absolute;right:10px;top:8px;font-size:14px;opacity:.5}
[data-info]{cursor:pointer}.banner[data-info]{position:relative}
.rs{font-size:11px;opacity:.9}.tip{margin-top:8px}
.sheet{position:fixed;inset:0;z-index:100;display:flex;align-items:flex-end;justify-content:center}.sheet[hidden]{display:none}
.sheet-bg{position:absolute;inset:0;background:rgba(0,0,0,.55);animation:fade .2s ease}
.sheet-card{position:relative;width:100%;max-width:640px;max-height:84vh;overflow:auto;background:var(--card);color:var(--fg);border-radius:22px 22px 0 0;
padding:18px 18px calc(24px + env(safe-area-inset-bottom));animation:slideup .28s ease;box-shadow:0 -6px 30px rgba(0,0,0,.35)}
.sheet-x{position:absolute;right:12px;top:12px;border:0;background:var(--cn);color:var(--fg);width:34px;height:34px;border-radius:50%;font-size:15px}
.sheet h3{margin:0 44px 10px 0;font-size:19px}.sheet p{margin:10px 0;line-height:1.5;font-size:15px}
.sc2{display:flex;align-items:flex-start;gap:9px;margin:7px 0;font-size:14px;line-height:1.35}.sc2 i{width:14px;height:14px;border-radius:4px;flex:none;margin-top:2px}
body.noscroll{overflow:hidden}
@keyframes fade{from{opacity:0}to{opacity:1}}@keyframes slideup{from{transform:translateY(60px);opacity:0}to{transform:none;opacity:1}}
.foot{margin:18px 0 10px;padding:12px 4px 0;border-top:1px solid var(--bd);font-size:12px;color:var(--mut);line-height:1.5}
.foot .cr{margin-top:10px;text-align:center;font-weight:600;color:var(--fg);opacity:.85}
.tut details{border-top:1px solid var(--bd);padding:2px 0}.tut summary{cursor:pointer;font-weight:600;font-size:15px;padding:12px 2px}
.tut .tb{font-size:14px;line-height:1.55;padding:0 2px 12px;color:var(--fg);opacity:.92}
.tut h2{margin-bottom:4px}
"""


CSS += """
:root{--red:#b71c1c}@media (prefers-color-scheme:dark){:root{--red:#ff7b78}}
.limits{margin:0 0 12px;padding:12px 14px;border-radius:14px;border:2px solid var(--red);background:rgba(211,47,47,.10);color:var(--red);font-size:14px;line-height:1.5;font-weight:600}
.limits b{font-size:15px}
.rf{width:34px;height:34px;border-radius:50%;border:1px solid var(--bd);background:var(--card);color:var(--fg);font-size:19px;line-height:1;padding:0;display:flex;align-items:center;justify-content:center;flex:none;transition:transform .15s}
.rf:active{transform:scale(.9)}.rf.spin{animation:spin .8s linear infinite}
.rf.hot{border-color:var(--red);color:var(--red);animation:pulse 1.7s ease-out infinite}
body.noanim .rf.hot{animation:none!important}
"""


CSS += """
.mrow{display:grid;grid-template-columns:minmax(130px,1.3fr) 1fr;gap:3px 12px;align-items:center;margin:10px 0}
.mbar{height:9px;border-radius:5px;background:rgba(127,127,127,.25);overflow:hidden}.mbar i{display:block;height:100%;border-radius:5px;background:#4da3ff}
.mdet{grid-column:1/-1;margin-top:-1px}
"""


CSS += """
.tabbar button{max-width:none;padding:6px 2px;font-size:10px}.tabbar button .ic{font-size:20px}
.chips2{display:flex;gap:6px;overflow-x:auto;padding:4px 0 8px;margin:6px 0 4px;-webkit-overflow-scrolling:touch}
.chip{flex:none;border:1px solid var(--bd);background:var(--card);color:var(--fg);border-radius:999px;padding:6px 12px;font-weight:700;font-size:13px;font-family:inherit}
.chip.on{background:var(--cn);border-color:var(--fg)}.chip .cnt{margin-left:5px;font-size:11px;opacity:.8}.chip .cnt.red{color:var(--red);opacity:1;font-weight:700}
.stw[hidden]{display:none}
.tscroll{overflow-x:auto}.tt{border-collapse:separate;border-spacing:3px;width:100%;min-width:430px;font-size:12px}
.tt th{font-weight:700;text-align:left;padding:3px 4px;white-space:nowrap}.tt thead th{text-align:center;font-size:12px}
.tt td{text-align:center;border-radius:8px;padding:4px 2px;min-width:54px;line-height:1.15}.tt td b{display:block;font-size:12px}.tt td small{display:block;opacity:.75;font-size:10px}
.tt tr.sep th{padding-top:10px}
.trs{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px;margin:12px 0 4px}
.tr{--acc:#7a8794;border:0;border-left:7px solid var(--acc);border-radius:14px;padding:14px 12px;text-align:left;color:var(--fg);font-family:inherit;font-size:15px;display:flex;flex-direction:column;gap:4px}
.tr.c0{--acc:#43a047}.tr.c1{--acc:#e6c200}.tr.c2{--acc:#f08a24}.tr.c3{--acc:#ef5350}.tr .rk{font-size:12px;opacity:.85}.tr.sel{outline:2px solid var(--fg)}
.navsel{display:flex;gap:12px;flex-wrap:wrap;margin-top:12px}.navsel label{display:flex;flex-direction:column;gap:4px;font-size:12px;color:var(--mut);flex:1;min-width:140px}.navsel select{font-size:15px;padding:8px}
.bl{display:flex;align-items:center;gap:10px;padding:7px 0;border-bottom:1px solid var(--bd);font-size:14px}.bl .bk{flex:0 0 78px;color:var(--mut);font-size:12px;text-transform:uppercase;letter-spacing:.4px}
.bl b{flex:1}.bl i.bd{width:12px;height:12px;border-radius:50%;background:var(--acc,#7a8794);flex:none}
.bl i.c0{--acc:#43a047}.bl i.c1{--acc:#e6c200}.bl i.c2{--acc:#f08a24}.bl i.c3{--acc:#ef5350}
.brhead{display:flex;align-items:center;gap:10px;margin-bottom:6px}.brhead .pill2{padding:3px 10px;border-radius:999px;font-weight:700;font-size:13px}
.cons-box{margin:10px 0;padding:10px;border:1px solid var(--bd);border-radius:12px;background:var(--card2,rgba(127,127,127,.08))}
.cb-h{display:flex;flex-wrap:wrap;gap:4px 10px;align-items:baseline;margin-bottom:6px}
.cb-grid{display:grid;grid-template-columns:44px repeat(6,1fr);gap:3px;margin:3px 0}.cb-k{font-weight:700;align-self:center}
.cb-leg{font-size:11px;color:var(--mut);margin:6px 0 2px;line-height:1.35}
.cb-t{font-size:10px;text-align:center;color:var(--mut)}.cb-c{font-size:10px;text-align:center;border-radius:6px;padding:4px 1px;color:#000;font-weight:600;overflow:hidden;white-space:nowrap;text-overflow:ellipsis}
.cb-c.c2{background:#f08a24}.cb-c.c0{background:#43a047}.cb-c.c1{background:#e6c200}.cb-c.c3{background:#ef5350}
.cb-th{margin-top:8px;font-size:13px}.cb-sec{margin:4px 0}.cb-r{display:flex;gap:8px;align-items:center;padding:2px 0 2px 8px}
.cb-r i.bd{width:10px;height:10px;border-radius:50%;flex:none;background:var(--acc,#7a8794)}.cb-r i.c1{--acc:#e6c200}.cb-r i.c3{--acc:#ef5350}.cb-r i.c0{--acc:#43a047}
.cb-br{margin-top:8px;font-size:13.5px;line-height:1.5}.cb-br p{margin:3px 0}
.tsel{display:flex;flex-direction:column;gap:3px;font-size:12px;margin-top:10px;color:var(--mut)}.tsel select{font-size:15px;padding:7px;border-radius:8px}
.mapcard.big #map{aspect-ratio:auto;height:76vh;max-height:none}
.cl{font:700 10px/1 system-ui,sans-serif;color:#fff;background:rgba(20,30,50,.82);padding:2px 5px;border-radius:6px;white-space:nowrap;transform:translate(-50%,-50%);width:max-content}
.ar{font-size:15px;line-height:1;text-shadow:0 0 2px #000,0 0 3px #000;transform-origin:center}
.cons-top{margin:0 0 10px}.cons-top .ct-h{font-size:15px}
.ct-chips{display:grid;grid-template-columns:repeat(auto-fill,minmax(140px,1fr));gap:6px;margin-top:8px}
.ct-c{border:2px solid transparent;border-radius:10px;padding:7px 8px;text-align:left;font:inherit;color:#000;cursor:pointer}
.ct-c b{display:block;font-size:13px}.ct-c small{font-size:11px;opacity:.85}.ct-c.c0{background:#43a047}.ct-c.c1{background:#e6c200}.ct-c.c3{background:#ef5350}.ct-c.sel{border-color:var(--fg,#fff);box-shadow:0 0 0 2px rgba(255,255,255,.35)}
.ptd{margin:8px 0;border-radius:14px;padding:0 10px 8px;background:linear-gradient(135deg,rgba(10,115,214,.07),rgba(10,115,214,.02))}
.ptd>summary{cursor:pointer;display:flex;justify-content:space-between;gap:8px;align-items:center;padding:10px 2px;list-style:none;font-size:15px}.ptd>summary::-webkit-details-marker{display:none}
.ptd>summary span{font-size:12px;padding:3px 10px;border-radius:999px;color:#000;font-weight:600}.ptd.c0>summary span{background:#43a047}.ptd.c1>summary span{background:#e6c200}.ptd.c3>summary span{background:#ef5350}
.why{font-size:13px;margin:8px 0 2px;line-height:1.5}
.mlab{position:absolute;left:8px;bottom:8px;z-index:800;background:rgba(14,18,24,.82);color:#fff;font-size:11px;padding:3px 8px;border-radius:8px;pointer-events:none;max-width:70%}
"""


CSS += """
#tl.tr3{color:#b388ff;animation:soft 1.8s ease-in-out infinite}#ti{min-height:16px;color:#b388ff}
.pill small{opacity:.85;font-size:9px;margin-left:1px}.pill span{font-size:13px;font-weight:800}@media (max-width:700px){.clb span{display:none}.clb{padding:1px 6px}.pill{padding:1px 6px;gap:3px}.pill span{font-size:11px}.pill b{font-size:10px}.pill small{display:none}}.pill b{opacity:.8}.pl small{font-size:9px;opacity:.85}
"""


CSS += """
.chips2{display:grid;grid-template-columns:repeat(auto-fill,minmax(82px,1fr));gap:8px;overflow:visible;padding:2px 0 10px;margin:8px 0 4px}
.chip{display:flex;flex-direction:column;align-items:center;justify-content:center;gap:3px;min-height:52px;padding:6px 4px;border-radius:14px;width:100%;text-align:center}
.chip b{font-size:14px;letter-spacing:.3px}.chip small{font-size:10px;font-weight:600;opacity:.8;white-space:nowrap}
.chip.on{background:var(--cn);border:2px solid var(--fg);padding:5px 3px}
"""


def fmt(v, nd=0, unit=""):
    return "-" if v is None else f"{v:.{nd}f}{unit}"


def badge(prefix, lvl, info=""):
    inf = f' data-info="{info}"' if info else ""
    if lvl is None:
        return f'<div class="b cn"{inf}>{prefix}: n/d</div>'
    return f'<div class="b c{lvl}"{inf}>{prefix}: {lab(lvl)}</div>'


def cell(p):
    return (f'<td>{badge("Conv", p["conv"])}{badge("Vento", p["windlvl"])}'
            f'<div class="s">CAPE {fmt(p["cape"])} · raff {fmt(p["gust"])} kt · pioggia {fmt(p["precip"], 1)}</div></td>')


AIRPORTS = {"LIRF": (41.800, 12.239), "LIRA": (41.799, 12.595), "LIRE": (41.654, 12.445),
            "LIRG": (41.994, 12.727), "LIRV": (42.430, 12.064), "LIRL": (41.542, 12.909)}
MAP_ALWAYS = False     # True = disegna la mappa anche per i settori senza fenomeni


def pheno_cls(code):
    if not code:
        return None
    rk = RANK[code]
    return 3 if rk >= 9 else 2 if rk >= 6 else 1 if rk >= 3 else 0


def _polar(r, brg):
    a = math.radians(brg)
    return (r * math.sin(a), r * math.cos(a))


def sector_map(sec, by, show=0):
    """Mappa schematica 64x64 NM del settore: costa, lago, anelli 25/50 NM, punti, frecce di moto."""
    brg, span = SECTORS[sec], 64.0
    k = 200.0 / span
    cx, cy = _polar(30, brg)
    x0, y1 = cx - span / 2, cy + span / 2

    def tp(x, y):
        return ((x - x0) * k, (y1 - y) * k)

    def pt(x, y):
        u, v = tp(x, y)
        return f"{u:.1f},{v:.1f}"

    def geo(q):
        return pt(*to_nm(q[1], q[0]))

    e = [f'<clipPath id="cl{sec}"><rect width="200" height="200"/></clipPath><g clip-path="url(#cl{sec})">']
    for ring in GEO["lakes"]:
        e.append(f'<polygon class="lake" points="{" ".join(geo(q) for q in ring)}"/>')
    for line in GEO["coast"]:
        e.append(f'<polyline class="coast" points="{" ".join(geo(q) for q in line)}"/>')
    arc = [brg - 22.5 + 4.5 * i for i in range(11)]
    e.append(f'<polygon class="wedge" points="{pt(0, 0)} {" ".join(pt(*_polar(50, a)) for a in arc)}"/>')
    for r in RINGS_NM:
        e.append(f'<polyline class="arc" points="{" ".join(pt(*_polar(r, a)) for a in arc)}"/>')
        lx, ly = tp(*_polar(r, brg + 17))
        e.append(f'<text class="t" x="{lx:.0f}" y="{ly:.0f}">{r}</text>')
    for icao, (la, lo) in AIRPORTS.items():
        ax, ay = tp(*to_nm(la, lo))
        if 6 < ax < 190 and 6 < ay < 194:
            e.append(f'<rect class="ap" x="{ax - 2:.0f}" y="{ay - 2:.0f}" width="4" height="4"/>'
                     f'<text class="t" x="{ax + 4:.0f}" y="{ay + 3:.0f}">{icao}</text>')
    ox, oy = tp(0, 0)
    e.append(f'<circle class="liru" cx="{ox:.0f}" cy="{oy:.0f}" r="4"/>'
             f'<text class="t tb" x="{ox + 6:.0f}" y="{oy - 5:.0f}">LIRU</text>')
    for i in range(HORIZON_H):
        e.append(f'<g class="fr" data-h="{i}"' + ("" if i == show else ' style="display:none"') + ">")
        for r in RINGS_NM:
            p = by[(sec, r)]
            hh = p["hrs"][i] if len(p["hrs"]) > i else {"ph": None, "m": None, "k": None}
            x, y = to_nm(p["lat"], p["lon"])
            u, v = tp(x, y)
            code, cls = hh["ph"], pheno_cls(hh["ph"])
            e.append(f'<circle class="pt m{"n" if cls is None else cls}" cx="{u:.1f}" cy="{v:.1f}" r="6"/>')
            if code:
                e.append(f'<text class="t tb" text-anchor="middle" x="{u:.0f}" y="{v - 10:.0f}">{code}</text>')
            if code and hh["m"] is not None and hh["k"]:
                m = math.radians(hh["m"])
                length = min(hh["k"] / 2.0, 26.0)
                eu, ev = tp(x + length * math.sin(m), y + length * math.cos(m))
                while length > 6 and not (8 < eu < 192 and 8 < ev < 192):
                    length *= 0.9
                    eu, ev = tp(x + length * math.sin(m), y + length * math.cos(m))
                dx, dy = eu - u, ev - v
                n = math.hypot(dx, dy) or 1.0
                dx, dy = dx / n, dy / n
                bx, by_ = eu - 8 * dx, ev - 8 * dy
                e.append(f'<line class="arw" x1="{u:.1f}" y1="{v:.1f}" x2="{bx:.1f}" y2="{by_:.1f}"/>'
                         f'<polygon class="ah" points="{eu:.1f},{ev:.1f} {bx - 4 * dy:.1f},{by_ + 4 * dx:.1f} '
                         f'{bx + 4 * dy:.1f},{by_ - 4 * dx:.1f}"/>')
        nr = by[(sec, RINGS_NM[0])]
        gw_ = nr["hrs"][i].get("gw") if len(nr["hrs"]) > i else None
        pcs = [by[(sec, r_)]["hrs"][i]["ph"] for r_ in RINGS_NM if len(by[(sec, r_)]["hrs"]) > i and by[(sec, r_)]["hrs"][i]["ph"]]
        if gw_ and (not pcs or RANK[gw_] > max(RANK[c_] for c_ in pcs)):
            gx, gy = tp(*_polar(37.5, brg))
            e.append(f'<circle class="pt m{pheno_cls(gw_)}" cx="{gx:.1f}" cy="{gy:.1f}" r="8" stroke-dasharray="3 2"/>'
                     f'<text class="t tb" text-anchor="middle" x="{gx:.0f}" y="{gy - 12:.0f}">{gw_}</text>')
        e.append("</g>")
    e.append('</g><text class="t tb" x="6" y="13">N↑</text>')
    return f'<svg viewBox="0 0 200 200" role="img" aria-label="Mappa settore {sec}">{"".join(e)}</svg>'


def arrival_clock(p, now):
    """'~HH:MMZ' stimato di arrivo su LIRU; None se e' imminente; '' se non applicabile."""
    if not p.get("ph_ts") or p["eta"] is None:
        return ""
    t0 = dt.datetime.strptime(p["ph_ts"], "%Y-%m-%dT%H:%M").replace(tzinfo=dt.timezone.utc)
    arr = t0 - dt.timedelta(minutes=30) + dt.timedelta(minutes=p["eta"])   # centro dell'ora piu' tempo di percorrenza
    if arr <= now:
        return None
    arr = arr.replace(second=0, microsecond=0)
    arr += dt.timedelta(minutes=(-arr.minute) % 5)          # arrotondo ai 5 minuti
    return f"~{arr:%H:%M}Z"


def arrival_text(p, now):
    c = arrival_clock(p, now)
    return "" if c == "" else (T("imminente", "imminent") if c is None else f"{c} ±30'")


VIS = {"-RA": 8000, "-DZ": 6000, "RA": 6000, "DZ": 4000, "+RA": 3000, "-SHRA": 7000, "SHRA": 5000, "+SHRA": 3000,
       "-TSRA": 5000, "TSRA": 3000, "+TSRA": 1500, "TSGR": 1500, "-SN": 4000, "SN": 2000, "+SN": 800, "SHSN": 2000}


def _cloud(h, code):
    cl = h["cl"]
    if cl is None and not code:
        return ""
    cl = cl or 0
    amt = "FEW" if cl < 37 else "SCT" if cl < 62 else "BKN" if cl < 87 else "OVC"
    if code and amt in ("FEW", "SCT"):
        amt = "BKN"
    if cl < 12 and not code:
        return "NSC"
    base = 25 if h["T"] is None or h["Td"] is None else int(min(max(round((h["T"] - h["Td"]) * 4), 6), 120))
    return f"{amt}{base:03d}" + ("CB" if code and "TS" in code else "")


def _elems(h, code):
    ws, wg, wd = h["ws"], h["wg"], h["wd"]
    w = "VRB" if wd is None else f"{(int(round(wd / 10.0)) * 10) % 360 or 360:03d}"
    w += "//" if ws is None else f"{int(round(ws)):02d}"
    if ws is not None and wg is not None and wg - ws >= 10:
        w += f"G{int(round(wg)):02d}"
    return (w + "KT", f"{VIS.get(code, 9999):04d}", code or "", _cloud(h, code))


def _worst(near, far, i):
    c = [q["hrs"][i]["ph"] for q in (near, far) if len(q["hrs"]) > i and q["hrs"][i]["ph"]]
    if len(near["hrs"]) > i and near["hrs"][i].get("gw"):
        c.append(near["hrs"][i]["gw"])
    return max(c, key=lambda x: RANK[x]) if c else None


def _dur(hrs, i):
    n = 0
    while i + n < len(hrs) and hrs[i + n]["ph"]:
        n += 1
    return n, i + n >= len(hrs)


def metar_text(label, h, code, now):
    """METAR FITTIZIO dal modello (ora corrente)."""
    tt = lambda v: "//" if v is None else ("M" if round(v) < 0 else "") + f"{abs(round(v)):02d}"
    q = "" if h["P"] is None else f" Q{int(round(h['P']))}"
    return f"METAR {label} {now:%d%H%M}Z AUTO " + " ".join(x for x in _elems(h, code) if x) + f" {tt(h['T'])}/{tt(h['Td'])}{q}"


def sector_metar(sec, by, now):
    near, far = by[(sec, RINGS_NM[0])], by[(sec, RINGS_NM[1])]
    return metar_text(f"LIRU-{sec}", near["hrs"][0], _worst(near, far, 0), now) if near["hrs"] else ""


def taf_text(sec, by, now):
    return _taf(f"LIRU-{sec}", by[(sec, RINGS_NM[0])], by[(sec, RINGS_NM[1])], now)


def _vis_bucket(v):
    n = int(v) if str(v).isdigit() else 9999
    return 0 if n >= 9999 else 1 if n >= 5000 else 2 if n >= 3000 else 3 if n >= 1500 else 4


def _rec(h, code, e):
    m = re.match(r"(FEW|SCT|BKN|OVC|NSC)(\d{3})?", e[3] or "")
    amt = m.group(1) if m else ""
    base = int(m.group(2)) if m and m.group(2) else 0
    ceil = amt in ("BKN", "OVC")
    return {"code": code, "ws": h["ws"], "wd": h["wd"], "vis": e[1],
            "cb": (ceil, (0 if base < 5 else 1 if base < 10 else 2 if base < 20 else 3 if base < 30 else 4) if ceil else 0, "CB" in (e[3] or ""))}


def _el_flags(a, b):
    """[vento, visibilita', fenomeno, nubi]: True se quel gruppo cambia in modo significativo (soglie da TAF)."""
    wind = abs((a["ws"] or 0) - (b["ws"] or 0)) >= 10
    if not wind and a["wd"] is not None and b["wd"] is not None and min(a["ws"] or 0, b["ws"] or 0) >= 8:
        d = abs(a["wd"] - b["wd"]) % 360
        wind = min(d, 360 - d) >= 40
    return [wind, _vis_bucket(a["vis"]) != _vis_bucket(b["vis"]), (a["code"] or None) != (b["code"] or None), a["cb"] != b["cb"]]


def _same_el(a, b):
    return not any(_el_flags(a, b))


def _taf(label, near, far, now, coarse=False):
    """TAF FITTIZIO: gruppo base + TEMPO (fenomeni brevi) e BECMG (cambi che restano)."""
    hrs = near["hrs"]
    if not hrs or not hrs[0]["t"]:
        return "Dati insufficienti per il TAF."
    T = lambda h: dt.datetime.strptime(h["t"], "%Y-%m-%dT%H:%M")
    z = lambda i: T(hrs[i]) - dt.timedelta(hours=1)               # inizio dell'ora i
    E = lambda d: f"{(d - dt.timedelta(days=1)):%d}24" if d.hour == 0 else f"{d:%d%H}"
    same = (lambda p, q: _same_el(p[3], q[3])) if coarse else (lambda p, q: p[2] == q[2])
    segs = []
    for i, h in enumerate(hrs):
        code = _worst(near, far, i)
        e = _elems(h, code)
        seg = [i, i, e, _rec(h, code, e)]
        if segs and same(segs[-1], seg):
            segs[-1][1] = i
        else:
            segs.append(seg)
    lines = [f"TAF {label} {now:%d%H%M}Z {z(0):%d%H}/{E(T(hrs[-1]))} " + " ".join(x for x in segs[0][2] if x)]
    if coarse:                                       # variazioni di 1 ora senza fenomeni: assorbite dal gruppo dopo
        merged, carry = [], None
        for k, seg in enumerate(segs):
            if carry is not None:
                seg[0], carry = carry, None
            if 0 < k < len(segs) - 1 and seg[0] == seg[1] and not seg[2][2]:
                carry = seg[0]
                continue
            merged.append(seg)
        segs = merged
    prev = segs[0]
    for k, seg in enumerate(segs[1:], 1):
        a, b, e = seg[0], seg[1], seg[2]
        if same(prev, seg):
            continue
        flags = _el_flags(seg[3], prev[3]) if coarse else [x != p for x, p in zip(e, prev[2])]
        last = k == len(segs) - 1
        sig = bool(e[2]) and RANK[e[2]] >= 6
        if b - a + 1 <= 2 and (not last or sig):
            diff = [x for x, f in zip(e, flags) if f and x]
            if diff:
                lines.append(f"TEMPO {z(a):%d%H}/{E(T(hrs[b]))} " + " ".join(diff))
        else:
            parts = [x or ("NSW" if j == 2 else "") for j, (x, f) in enumerate(zip(e, flags)) if f]
            lines.append(f"BECMG {z(a):%d%H}/{E(z(a) + dt.timedelta(hours=1))} " + " ".join(x for x in parts if x))
            prev = seg
    return "\n".join(lines)


DAY_VARS = ["visibility", "precipitation", "showers", "weather_code", "cape", "temperature_2m", "dew_point_2m", "cloud_cover_low", "cloud_cover_mid",
            "cloud_cover_high", "wind_speed_10m", "wind_direction_10m", "wind_gusts_10m", "pressure_msl"]


def fetch_day():
    """Serie oraria di LIRU per oggi, domani e dopodomani (1 solo punto)."""
    r = requests.get("https://api.open-meteo.com/v1/forecast", timeout=40, params={
        "latitude": CENTER[0], "longitude": CENTER[1], "hourly": ",".join(DAY_VARS), "models": MODEL,
        "wind_speed_unit": "kn", "timezone": "UTC", "forecast_days": 3})
    if r.status_code != 200:
        raise RuntimeError(f"Open-Meteo {r.status_code}: {r.text[:200]}")
    return r.json()["hourly"]


def day_hrs(hourly, a, b):
    """Ore con a < tempo <= b, nel formato usato dal TAF."""
    n = len(hourly["time"])
    out = []
    for i, t in enumerate(hourly["time"]):
        if a < t <= b:
            g = lambda k: (hourly.get(k) or [None] * n)[i]
            out.append({"t": t, "ph": phenomenon(hourly, i), "wd": g("wind_direction_10m"), "ws": g("wind_speed_10m"),
                        "wg": g("wind_gusts_10m"), "T": g("temperature_2m"), "Td": g("dew_point_2m"), "cl": g("cloud_cover_low"),
                        "cm": g("cloud_cover_mid"), "ch": g("cloud_cover_high"), "P": g("pressure_msl"), "vi": g("visibility"), "m": None, "k": None})
    return out


def sector_card(sec, by, now, sc_only=False):
    pts = [by[(sec, r)] for r in RINGS_NM]
    codes = [_worst(pts[0], pts[1], i) for i in range(len(pts[0]["hrs"]))]
    wc = max((c for c in codes if c), key=lambda c: RANK[c], default=None)
    if wc:
        wt = pts[0]["hrs"][codes.index(wc)]["t"][11:13]
        head = (f'<div class="hd"><b class="sn">{sec}</b><span class="b c{pheno_cls(wc)}" data-info="code"><b>{wc}</b></span>'
                f'<span class="s">{T(f"nel settore (blocco 0–2000 ft), entro le {wt}Z", f"in the sector (block 0–2000 ft), by {wt}Z")}</span></div>')
    else:
        head = f'<div class="hd"><b class="sn">{sec}</b><span class="s">{T("nessun fenomeno nel modello", "no phenomena in the model")}</span></div>'
    rings = ""
    for p in pts:
        if p["ph"]:
            line = f'<span class="b c{pheno_cls(p["ph"])}" data-info="code"><b>{p["ph"]}</b></span> {T("entro le", "by")} {p["ph_time"]}'
            if p["motion"]:
                line += f' · {T("verso", "towards")} {p["motion"][0]} {p["motion"][1]:.0f} kt'
            n_, op_ = _dur(p["hrs"], p["ph_i"])
            line += f' · {T("durata", "duration")} {"≥" if op_ else "~"}{n_} h'
            ag_ = p["hrs"][p["ph_i"]].get("ag")
            if ag_:
                line += f' · {T("modelli", "models")} {ag_[0]}/{ag_[1]}'
            if p["eta"] is not None:
                line += f' · {T("su LIRU", "at LIRU")} {arrival_text(p, now)}'
        else:
            line = f'<span class="s">{T("nessun fenomeno", "no phenomena")}</span>'
        rings += (f'<div class="ring"><b>{p["ring"]} NM</b> {line}<br>'
                  f'{badge(T("Conv", "Conv"), p["conv"], "conv")}{badge(T("Vento", "Wind"), p["windlvl"], "gust")}'
                  f'<div class="s">CAPE {fmt(p["cape"])} · {T("raff", "gust")} {fmt(p["gust"])} kt · {T("pioggia", "rain")} {fmt(p["precip"], 1)} mm/h</div></div>')
    hours = by[(sec, RINGS_NM[0])]["hrs"]
    btns = "".join(f'<button class="hb{" on" if i == 0 else ""}" data-h="{i}">{(h["t"] or "?")[11:13]}Z</button>'
                   for i, h in enumerate(hours))
    note = T("METAR e TAF FITTIZI generati dal modello: non sono ufficiali, non usarli per la navigazione. Immagine: situazione prevista nell'ora che termina all'orario scelto.",
             "FICTITIOUS METAR and TAF generated by the model: not official, do not use for navigation. Image: situation forecast for the hour ending at the selected time.")
    if sc_only:
        return f'<div class="of-sec">{head}<div class="sc">{sector_map(sec, by, codes.index(wc) if wc else 0)}<div class="info">{rings}</div></div></div>'
    return (f'<div class="card sp" id="sp-{sec}" hidden>{head}<pre class="taf">{html.escape(sector_metar(sec, by, now) + chr(10) + chr(10) + taf_text(sec, by, now))}</pre>'
            f'<div class="s">{note}</div>'
            f'<div class="ctl">{btns}</div><div class="sc">{sector_map(sec, by)}<div class="info">{rings}</div></div></div>')


CSS += """
/* ===== Tema "cielo e quadrante": sfumature, Barlow + IBM Plex Mono ===== */
:root{--bg:#dbeafe;--fg:#0c2340;--mut:#51657d;--card:#ffffff;--bd:rgba(12,35,64,.12);--bar:rgba(255,255,255,.8);--sky:#0a73d6;--sky2:#2aa8e0;--amber:#ff9f1c;
--c0:#e1f5e6;--c1:#fff2c2;--c2:#ffe1c2;--c3:#ffd6d6;--cn:#e6eef8;--g1:#cfe6ff;--g2:#eef5ff;--g3:#fff1de}
@media (prefers-color-scheme:dark){:root{--bg:#07142b;--fg:#e8f1ff;--mut:#9db4d0;--card:#10223f;--bd:rgba(160,200,255,.16);--bar:rgba(9,22,46,.85);--sky:#58b8ff;--sky2:#7fd6ff;
--c0:#12402a;--c1:#473f0a;--c2:#4d2d0c;--c3:#4d1414;--cn:#172b4a;--g1:#081a38;--g2:#0b2750;--g3:#16345a}}
html{background:var(--g2)}
body{font-family:"Barlow","Segoe UI",system-ui,-apple-system,Roboto,sans-serif;font-size:16px;background:linear-gradient(180deg,var(--g1) 0%,var(--g2) 45%,var(--g3) 100%) fixed;color:var(--fg)}
.appbar{background:linear-gradient(110deg,#0b4fae 0%,#1685d8 55%,#2fc4da 100%);color:#fff;border-bottom:0;box-shadow:0 10px 26px -10px rgba(11,79,174,.6)}
.appbar::after{display:none}
.ttl h1{font-family:"Barlow Condensed","Barlow",sans-serif;font-size:22px;text-transform:uppercase;letter-spacing:.09em;font-weight:700;color:#fff;white-space:nowrap}
.appbar .sub,.appbar .mut{color:#d6ecff}
.appbar #age{background:rgba(255,255,255,.18);color:#fff;border:1px solid rgba(255,255,255,.28)}
.appbar .rf{background:rgba(255,255,255,.18);color:#fff;border:1px solid rgba(255,255,255,.35)}.appbar .lang{border-color:rgba(255,255,255,.4);border-radius:999px}
.appbar .lang button{background:none;color:#e8f4ff}.appbar .lang button.on{background:#fff;color:#0b4fae}
.card{background:linear-gradient(160deg,rgba(255,255,255,.98),rgba(236,245,255,.94));border:1px solid var(--bd);border-left:1px solid var(--bd);border-radius:18px;box-shadow:0 14px 30px -18px rgba(10,60,130,.5)}
@media (prefers-color-scheme:dark){.card{background:linear-gradient(160deg,#152c50,#0d1d38)}}
.card h2,h2{font-family:"Barlow Condensed","Barlow",sans-serif;font-size:17px;text-transform:uppercase;letter-spacing:.1em;font-weight:700;color:var(--sky)}
.banner{border-radius:16px;box-shadow:0 12px 26px -16px rgba(10,60,130,.55);background:linear-gradient(120deg,#e4f7e8,#c9efd3)}
.banner.b1{background:linear-gradient(120deg,#fff7d6,#ffeaa0)}.banner.b2{background:linear-gradient(120deg,#fff0dc,#ffd2a0)}.banner.b3{background:linear-gradient(120deg,#ffe8e8,#ffb8b8)}
.tile{border-radius:16px;box-shadow:0 10px 22px -16px rgba(10,60,130,.5)}
.tile.c0{background:linear-gradient(150deg,#f1fbf3,#cdeed6)}.tile.c1{background:linear-gradient(150deg,#fffbe6,#ffeeae)}.tile.c2{background:linear-gradient(150deg,#fff3e3,#ffd3a0)}.tile.c3{background:linear-gradient(150deg,#ffecec,#ffbcbc)}.tile.cn{background:linear-gradient(150deg,#f3f7fb,#dde7f2)}
.tr.c0{background:linear-gradient(135deg,#f1fbf3,#cdeed6)}.tr.c1{background:linear-gradient(135deg,#fffbe6,#ffeeae)}.tr.c2{background:linear-gradient(135deg,#fff3e3,#ffd3a0)}.tr.c3{background:linear-gradient(135deg,#ffecec,#ffbcbc)}.tr.cn{background:linear-gradient(135deg,#f3f7fb,#dde7f2)}
@media (prefers-color-scheme:dark){.banner{background:linear-gradient(120deg,#12402a,#0d2b1e)}.banner.b1{background:linear-gradient(120deg,#4d4410,#2f2a09)}.banner.b2{background:linear-gradient(120deg,#573410,#35200a)}.banner.b3{background:linear-gradient(120deg,#5a1616,#361010)}
.tile.c0,.tr.c0{background:linear-gradient(150deg,#165033,#0f3a25)}.tile.c1,.tr.c1{background:linear-gradient(150deg,#524a12,#383208)}.tile.c2,.tr.c2{background:linear-gradient(150deg,#5c3811,#3d240a)}.tile.c3,.tr.c3{background:linear-gradient(150deg,#661919,#431010)}.tile.cn,.tr.cn{background:linear-gradient(150deg,#1b3157,#132645)}}
.tile .tv b{font-family:"IBM Plex Mono",ui-monospace,Menlo,Consolas,monospace;font-weight:600;letter-spacing:-.03em}.tile .tl,.tile .tc,.tr .rk{font-weight:500}
pre,.taf,.metar,code{font-family:"IBM Plex Mono",ui-monospace,Menlo,Consolas,monospace;border-radius:10px;background:linear-gradient(160deg,rgba(10,115,214,.06),rgba(10,115,214,.12))}
.tabbar{background:linear-gradient(180deg,rgba(255,255,255,.78),rgba(214,232,255,.94));-webkit-backdrop-filter:blur(16px);backdrop-filter:blur(16px);border-top:1px solid var(--bd);border-radius:20px 20px 0 0;box-shadow:0 -10px 30px -16px rgba(10,60,130,.45)}
@media (prefers-color-scheme:dark){.tabbar{background:linear-gradient(180deg,rgba(14,34,66,.86),rgba(7,20,43,.96))}}
.tabbar button{color:var(--mut);border-radius:14px;font-weight:600}.tabbar button.on{background:linear-gradient(135deg,#0a73d6,#2aa8e0);color:#fff;box-shadow:0 8px 18px -8px rgba(10,115,214,.8)}.tabbar button.on .ic{filter:none}
.btn,.hb,.chip,select,.ct-c{border-radius:12px;background:linear-gradient(180deg,#ffffff,#e8f1fc);border:1px solid var(--bd)}
@media (prefers-color-scheme:dark){.btn,.hb,.chip,select{background:linear-gradient(180deg,#1b3560,#132a4d);color:var(--fg)}}
.chip{border-bottom:1px solid var(--bd)}.hb.on{background:linear-gradient(135deg,#0a73d6,#2aa8e0);color:#fff}
.tr{border-left-width:1px;border-radius:14px}.mapcard{border-left:1px solid var(--bd)}.mapcard,#map{border-radius:16px}
.cons-box,.cons-top{border-radius:14px}.cb-c,.pill,.clb,.cl{border-radius:8px}
.limits,.disc{border-radius:12px}
.cons-top .ct-c.c0{background:linear-gradient(135deg,#5fbf6f,#2e9b50)}.cons-top .ct-c.c1{background:linear-gradient(135deg,#f6d84a,#e0b800)}.cons-top .ct-c.c3{background:linear-gradient(135deg,#f46a6a,#d23a3a)}
a{color:var(--sky)}
::selection{background:var(--sky2);color:#fff}
"""



CSS += """
/* ===== Tema v3: tutto sfumato, niente bordi, loghi tenui ===== */
body{background:radial-gradient(900px 520px at 8% -8%,rgba(42,168,224,.38),transparent 62%),radial-gradient(760px 460px at 100% 6%,rgba(255,159,28,.20),transparent 58%),radial-gradient(900px 600px at 50% 105%,rgba(120,160,255,.22),transparent 60%),linear-gradient(180deg,var(--g1) 0%,var(--g2) 50%,var(--g3) 100%) fixed}
@media (prefers-color-scheme:dark){body{background:radial-gradient(900px 520px at 8% -8%,rgba(42,140,224,.35),transparent 62%),radial-gradient(760px 460px at 100% 6%,rgba(255,159,28,.10),transparent 58%),radial-gradient(900px 600px at 50% 105%,rgba(90,110,255,.20),transparent 60%),linear-gradient(180deg,var(--g1) 0%,var(--g2) 55%,var(--g3) 100%) fixed}}
.card,.tile,.tr,.btn,.hb,.chip,select,.ct-c,.cons-box,.cons-top,.ptd,.taf,pre,.mapcard,#map,.banner,.limits,.disc,.cb-c,.pill,.clb,.cl,.rf,#age,.lang,.lang button,.tabbar,.navsel select,.sheet-card,.mrow,.foot>div{border:0!important;outline:0!important}
.card{border-radius:24px;background:linear-gradient(155deg,rgba(255,255,255,.92),rgba(226,239,255,.70));-webkit-backdrop-filter:blur(14px);backdrop-filter:blur(14px);box-shadow:0 22px 44px -26px rgba(11,79,174,.45),0 2px 10px -4px rgba(11,79,174,.12)}
@media (prefers-color-scheme:dark){.card{background:linear-gradient(155deg,rgba(28,56,102,.78),rgba(12,26,52,.62));box-shadow:0 22px 44px -26px rgba(0,0,0,.7)}}
.mapcard,#map{border-radius:22px;box-shadow:0 22px 44px -26px rgba(11,79,174,.5)}
.tile,.tr{position:relative;overflow:hidden;border-radius:20px;box-shadow:0 16px 30px -22px rgba(11,79,174,.55)}
.tile::after,.tr::after{content:attr(data-ic);position:absolute;right:6px;bottom:-6px;font-size:80px;line-height:1;opacity:.30;filter:blur(1.6px) saturate(1.5);pointer-events:none;-webkit-mask-image:linear-gradient(135deg,transparent 5%,#000 75%);mask-image:linear-gradient(135deg,transparent 5%,#000 75%)}
.tr::after{font-size:64px;bottom:-4px}.tile>*,.tr>*{position:relative;z-index:1}
.tr.sel{box-shadow:0 0 0 3px rgba(42,168,224,.55),0 16px 30px -18px rgba(11,79,174,.7)}
.banner{border-radius:22px;position:relative;overflow:hidden}.banner::after{content:"⛅";position:absolute;right:6px;top:-6px;font-size:70px;opacity:.14;filter:blur(1.6px);pointer-events:none}
.btn,.hb,.chip,select,.ct-c,.rf{box-shadow:0 8px 18px -12px rgba(11,79,174,.55)}
.ct-c.sel{box-shadow:0 0 0 3px rgba(255,255,255,.8),0 10px 22px -10px rgba(0,0,0,.45)}
.appbar{border-radius:0 0 26px 26px;box-shadow:0 16px 34px -16px rgba(11,79,174,.7)}
.tabbar{border-radius:26px 26px 0 0;box-shadow:0 -14px 34px -18px rgba(11,79,174,.55)}
.bl{border-bottom:0;background:linear-gradient(90deg,transparent,rgba(11,79,174,.07),transparent)}.bl:nth-child(odd){background:linear-gradient(90deg,rgba(11,79,174,.06),transparent 85%)}
pre,.taf{background:linear-gradient(155deg,rgba(10,115,214,.08),rgba(10,115,214,.16))}
.cons-box,.ptd{background:linear-gradient(155deg,rgba(10,115,214,.10),rgba(255,255,255,0))}
.limits{background:linear-gradient(135deg,rgba(255,90,90,.14),rgba(255,90,90,.03))}
.sheet-card{background:linear-gradient(160deg,var(--card),var(--bg))}
"""


CSS += """
select option{background:#fff;color:#111}
@media (prefers-color-scheme:dark){select option{background:#14264a;color:#fff}}
"""
CSS += r"""
/* Illustrazioni v3.2 */
.tile::before,.tr::before{content:"";position:absolute;inset:0;background-repeat:no-repeat;background-position:right 8px bottom 6px;background-size:auto 78%;opacity:.16;pointer-events:none;-webkit-mask-image:linear-gradient(135deg,transparent 15%,#000 80%);mask-image:linear-gradient(135deg,transparent 15%,#000 80%)}
@media (prefers-color-scheme:dark){.tile::before,.tr::before{filter:invert(1);opacity:.14}}
.tile::after,.tr::after{display:none}
.tile[data-ic="⚡"]::before,.tr[data-ic="⚡"]::before{background-image:url("data:image/svg+xml,%3Csvg%20xmlns%3D%22http%3A%2F%2Fwww.w3.org%2F2000%2Fsvg%22%20viewBox%3D%220%200%20120%2092%22%20fill%3D%22none%22%20stroke%3D%22%231e5aa8%22%20stroke-width%3D%225%22%20stroke-linecap%3D%22round%22%20stroke-linejoin%3D%22round%22%3E%3Cpath%20d%3D%22M30%2062a16%2016%200%200%201%204-31%2022%2022%200%200%201%2042-4%2018%2018%200%200%201%208%2035z%22%2F%3E%3Cpath%20d%3D%22M62%2050%2052%2068h12l-6%2016%2018-22H64z%22%20fill%3D%22%231e5aa8%22%2F%3E%3C%2Fsvg%3E")}
.tile[data-ic="💨"]::before,.tr[data-ic="💨"]::before{background-image:url("data:image/svg+xml,%3Csvg%20xmlns%3D%22http%3A%2F%2Fwww.w3.org%2F2000%2Fsvg%22%20viewBox%3D%220%200%20120%2092%22%20fill%3D%22none%22%20stroke%3D%22%231e5aa8%22%20stroke-width%3D%225%22%20stroke-linecap%3D%22round%22%20stroke-linejoin%3D%22round%22%3E%3Cpath%20d%3D%22M10%2030h70a10%2010%200%201%200-10-10%22%2F%3E%3Cpath%20d%3D%22M10%2048h92a10%2010%200%201%201-10%2010%22%2F%3E%3Cpath%20d%3D%22M10%2066h50a8%208%200%201%201-8%208%22%2F%3E%3C%2Fsvg%3E")}
.tile[data-ic="🌬️"]::before,.tr[data-ic="🌬️"]::before{background-image:url("data:image/svg+xml,%3Csvg%20xmlns%3D%22http%3A%2F%2Fwww.w3.org%2F2000%2Fsvg%22%20viewBox%3D%220%200%20120%2092%22%20fill%3D%22none%22%20stroke%3D%22%231e5aa8%22%20stroke-width%3D%225%22%20stroke-linecap%3D%22round%22%20stroke-linejoin%3D%22round%22%3E%3Cpath%20d%3D%22M10%2028h60c12%200%2014-14%204-16%22%2F%3E%3Cpath%20d%3D%22M10%2046h86c12%200%2014%2014%204%2016%22%2F%3E%3Cpath%20d%3D%22M10%2064h44c10%200%2012%2012%204%2014%22%2F%3E%3C%2Fsvg%3E")}
.tile[data-ic="❄️"]::before,.tr[data-ic="❄️"]::before{background-image:url("data:image/svg+xml,%3Csvg%20xmlns%3D%22http%3A%2F%2Fwww.w3.org%2F2000%2Fsvg%22%20viewBox%3D%220%200%20120%2092%22%20fill%3D%22none%22%20stroke%3D%22%231e5aa8%22%20stroke-width%3D%225%22%20stroke-linecap%3D%22round%22%20stroke-linejoin%3D%22round%22%3E%3Cpath%20d%3D%22M60%208v74M24%2026l72%2038M96%2026%2024%2064%22%2F%3E%3Cpath%20d%3D%22M50%2014l10%208%2010-8M50%2076l10-8%2010%208%22%2F%3E%3C%2Fsvg%3E")}
.tile[data-ic="☁️"]::before,.tr[data-ic="☁️"]::before{background-image:url("data:image/svg+xml,%3Csvg%20xmlns%3D%22http%3A%2F%2Fwww.w3.org%2F2000%2Fsvg%22%20viewBox%3D%220%200%20120%2092%22%20fill%3D%22none%22%20stroke%3D%22%231e5aa8%22%20stroke-width%3D%225%22%20stroke-linecap%3D%22round%22%20stroke-linejoin%3D%22round%22%3E%3Cpath%20d%3D%22M30%2062a16%2016%200%200%201%204-31%2022%2022%200%200%201%2042-4%2018%2018%200%200%201%208%2035z%22%2F%3E%3Cpath%20d%3D%22M80%2044a12%2012%200%200%201%2016-6%2014%2014%200%200%201%2014%2014%22%2F%3E%3C%2Fsvg%3E")}
.tile[data-ic="🧊"]::before,.tr[data-ic="🧊"]::before{background-image:url("data:image/svg+xml,%3Csvg%20xmlns%3D%22http%3A%2F%2Fwww.w3.org%2F2000%2Fsvg%22%20viewBox%3D%220%200%20120%2092%22%20fill%3D%22none%22%20stroke%3D%22%231e5aa8%22%20stroke-width%3D%225%22%20stroke-linecap%3D%22round%22%20stroke-linejoin%3D%22round%22%3E%3Cpath%20d%3D%22M60%208%20100%2030v40L60%2092%2020%2070V30z%22%2F%3E%3Cpath%20d%3D%22M20%2030l40%2022%2040-22M60%2052v40%22%2F%3E%3C%2Fsvg%3E")}
.tile[data-ic="🌀"]::before,.tr[data-ic="🌀"]::before{background-image:url("data:image/svg+xml,%3Csvg%20xmlns%3D%22http%3A%2F%2Fwww.w3.org%2F2000%2Fsvg%22%20viewBox%3D%220%200%20120%2092%22%20fill%3D%22none%22%20stroke%3D%22%231e5aa8%22%20stroke-width%3D%225%22%20stroke-linecap%3D%22round%22%20stroke-linejoin%3D%22round%22%3E%3Cpath%20d%3D%22M60%2046a8%208%200%201%201%208%208%2018%2018%200%201%201-18-18%2030%2030%200%201%201%2030%2030%22%2F%3E%3C%2Fsvg%3E")}
.tile[data-ic="🌡️"]::before,.tr[data-ic="🌡️"]::before{background-image:url("data:image/svg+xml,%3Csvg%20xmlns%3D%22http%3A%2F%2Fwww.w3.org%2F2000%2Fsvg%22%20viewBox%3D%220%200%20120%2092%22%20fill%3D%22none%22%20stroke%3D%22%231e5aa8%22%20stroke-width%3D%225%22%20stroke-linecap%3D%22round%22%20stroke-linejoin%3D%22round%22%3E%3Cpath%20d%3D%22M50%2014a10%2010%200%200%201%2020%200v38a20%2020%200%201%201-20%200z%22%2F%3E%3Cpath%20d%3D%22M60%2030v32%22%2F%3E%3Ccircle%20cx%3D%2260%22%20cy%3D%2270%22%20r%3D%227%22%20fill%3D%22%231e5aa8%22%2F%3E%3C%2Fsvg%3E")}
.tile[data-ic="⚙️"]::before,.tr[data-ic="⚙️"]::before{background-image:url("data:image/svg+xml,%3Csvg%20xmlns%3D%22http%3A%2F%2Fwww.w3.org%2F2000%2Fsvg%22%20viewBox%3D%220%200%20120%2092%22%20fill%3D%22none%22%20stroke%3D%22%231e5aa8%22%20stroke-width%3D%225%22%20stroke-linecap%3D%22round%22%20stroke-linejoin%3D%22round%22%3E%3Ccircle%20cx%3D%2260%22%20cy%3D%2246%22%20r%3D%2214%22%2F%3E%3Ccircle%20cx%3D%2260%22%20cy%3D%2246%22%20r%3D%2230%22%20stroke-dasharray%3D%2210%209%22%20stroke-width%3D%2212%22%2F%3E%3C%2Fsvg%3E")}
.tile[data-ic="🛫"]::before,.tr[data-ic="🛫"]::before{background-image:url("data:image/svg+xml,%3Csvg%20xmlns%3D%22http%3A%2F%2Fwww.w3.org%2F2000%2Fsvg%22%20viewBox%3D%220%200%20120%2092%22%20fill%3D%22none%22%20stroke%3D%22%231e5aa8%22%20stroke-width%3D%225%22%20stroke-linecap%3D%22round%22%20stroke-linejoin%3D%22round%22%3E%3Cpath%20d%3D%22M12%2074h96M30%2058l56-24%2014%206-52%2026z%22%2F%3E%3Cpath%20d%3D%22M40%2052l-8-18h8l14%2016%22%2F%3E%3C%2Fsvg%3E")}
.tile[data-ic="🎯"]::before,.tr[data-ic="🎯"]::before{background-image:url("data:image/svg+xml,%3Csvg%20xmlns%3D%22http%3A%2F%2Fwww.w3.org%2F2000%2Fsvg%22%20viewBox%3D%220%200%20120%2092%22%20fill%3D%22none%22%20stroke%3D%22%231e5aa8%22%20stroke-width%3D%225%22%20stroke-linecap%3D%22round%22%20stroke-linejoin%3D%22round%22%3E%3Ccircle%20cx%3D%2260%22%20cy%3D%2246%22%20r%3D%2236%22%2F%3E%3Ccircle%20cx%3D%2260%22%20cy%3D%2246%22%20r%3D%2222%22%2F%3E%3Ccircle%20cx%3D%2260%22%20cy%3D%2246%22%20r%3D%227%22%20fill%3D%22%231e5aa8%22%2F%3E%3C%2Fsvg%3E")}
.tile[data-ic="🧭"]::before,.tr[data-ic="🧭"]::before{background-image:url("data:image/svg+xml,%3Csvg%20xmlns%3D%22http%3A%2F%2Fwww.w3.org%2F2000%2Fsvg%22%20viewBox%3D%220%200%20120%2092%22%20fill%3D%22none%22%20stroke%3D%22%231e5aa8%22%20stroke-width%3D%225%22%20stroke-linecap%3D%22round%22%20stroke-linejoin%3D%22round%22%3E%3Ccircle%20cx%3D%2260%22%20cy%3D%2246%22%20r%3D%2238%22%2F%3E%3Cpath%20d%3D%22M60%2022l10%2028-10%2022-10-22z%22%20fill%3D%22%231e5aa8%22%2F%3E%3C%2Fsvg%3E")}
.optg{width:100%;display:flex;flex-wrap:wrap;gap:6px 10px;align-items:center;margin-top:4px}.optg>b{width:100%;font-size:11px;letter-spacing:.06em;text-transform:uppercase;color:var(--mut)}
.optd>summary{display:inline-block;padding:8px 14px;border-radius:12px;background:linear-gradient(180deg,rgba(255,255,255,.7),rgba(190,215,250,.6));font-weight:600;color:var(--fg)}
@media (prefers-color-scheme:dark){.optd>summary{background:linear-gradient(180deg,#1b3560,#132a4d)}}
.stp{display:flex;align-items:center;gap:8px;margin:14px 0 4px;font-weight:700;font-size:14px}.stp i{font-style:normal;display:inline-flex;align-items:center;justify-content:center;width:22px;height:22px;border-radius:50%;background:linear-gradient(135deg,#1e88e5,#0a5fc4);color:#fff;font-size:12px}
"""
CSS += r"""
/* ===== Tema v4: rosso e nero, sfumato ===== */
:root{color-scheme:dark;--bg:#0b0708;--fg:#f6eeee;--mut:#c2a9a9;--card:#1a0e10;--bd:rgba(255,120,110,.16);--bar:rgba(18,8,9,.88);--sky:#ff5a4d;--sky2:#ff8a5c;--amber:#ffb020;--c0:#12402a;--c1:#473f0a;--c2:#4d2d0c;--c3:#5a1616;--cn:#2a1517;--g1:#1a0709;--g2:#120a0b;--g3:#2a0c10;--red:#ff7b78}
html{background:#120a0b}
body{color:var(--fg);background:radial-gradient(900px 520px at 8% -8%,rgba(214,40,40,.40),transparent 62%),radial-gradient(760px 460px at 100% 6%,rgba(255,110,40,.15),transparent 58%),radial-gradient(900px 600px at 50% 105%,rgba(160,20,30,.32),transparent 60%),linear-gradient(180deg,var(--g1) 0%,var(--g2) 50%,var(--g3) 100%) fixed}
.appbar{background:linear-gradient(110deg,#4a070c 0%,#b3121b 58%,#ff4b3a 100%);box-shadow:0 16px 34px -16px rgba(255,40,40,.55)}
.appbar .sub,.appbar .mut{color:#ffd9d4}.appbar .lang button.on{color:#b3121b}
.card{background:linear-gradient(155deg,rgba(66,24,28,.84),rgba(20,10,12,.72));box-shadow:0 22px 44px -26px rgba(0,0,0,.85),0 0 0 0 transparent}
.mapcard,#map{box-shadow:0 22px 44px -26px rgba(0,0,0,.85)}
.card h2,h2{color:var(--sky)}a{color:#ff9a86}
.banner{background:linear-gradient(120deg,#12402a,#0d2b1e)}.banner.b1{background:linear-gradient(120deg,#4d4410,#2f2a09)}.banner.b2{background:linear-gradient(120deg,#573410,#35200a)}.banner.b3{background:linear-gradient(120deg,#6a1717,#3a0f10)}
.tile,.tr{box-shadow:0 16px 30px -22px rgba(0,0,0,.9)}
.tile.c0,.tr.c0{background:linear-gradient(150deg,#165033,#0f3a25)}.tile.c1,.tr.c1{background:linear-gradient(150deg,#524a12,#383208)}.tile.c2,.tr.c2{background:linear-gradient(150deg,#5c3811,#3d240a)}.tile.c3,.tr.c3{background:linear-gradient(150deg,#7a1c1c,#4a1010)}.tile.cn,.tr.cn{background:linear-gradient(150deg,#3a1d20,#26120f)}
.tile::before,.tr::before{filter:invert(1);opacity:.14}
.tr.sel{box-shadow:0 0 0 3px rgba(255,90,70,.7),0 16px 30px -18px rgba(255,60,40,.6)}
.tabbar{background:linear-gradient(180deg,rgba(44,14,18,.88),rgba(14,6,7,.97));box-shadow:0 -14px 34px -18px rgba(255,40,40,.35)}
.tabbar button.on{background:linear-gradient(135deg,#c4161f,#ff5a3c);color:#fff;box-shadow:0 8px 18px -8px rgba(255,70,50,.8)}
.btn,.hb,.chip,select,.ct-c,.rf{background:linear-gradient(180deg,#3d1a1e,#26110f);color:var(--fg);box-shadow:0 8px 18px -12px rgba(0,0,0,.8)}
.hb.on{background:linear-gradient(135deg,#c4161f,#ff5a3c);color:#fff}
select option{background:#2a1214;color:#fff}
.ct-c.sel{box-shadow:0 0 0 3px rgba(255,120,100,.85),0 10px 22px -10px rgba(0,0,0,.6)}
pre,.taf,.metar,code{background:linear-gradient(160deg,rgba(255,90,80,.08),rgba(255,90,80,.16))}
.bl{background:linear-gradient(90deg,transparent,rgba(255,90,80,.08),transparent)}.bl:nth-child(odd){background:linear-gradient(90deg,rgba(255,90,80,.07),transparent 85%)}
.cons-box,.ptd{background:linear-gradient(155deg,rgba(255,90,80,.12),rgba(255,255,255,0))}
.limits{background:linear-gradient(135deg,rgba(255,60,60,.20),rgba(255,60,60,.04))}
.optd>summary{background:linear-gradient(180deg,#3d1a1e,#26110f)}
.stp i{background:linear-gradient(135deg,#d41a24,#ff5a3c)}
.sheet-card{background:linear-gradient(160deg,#2a1214,#120a0b)}
.cb-leg{color:var(--mut)}
"""
CSS += r"""
/* ===== Tema v5: rosso, nero e bianco ===== */
:root{--sky:#ff4d4d;--sky2:#ffd0cc}
body{background:radial-gradient(760px 480px at 0% -6%,rgba(255,255,255,.22),transparent 60%),radial-gradient(900px 560px at 100% 4%,rgba(220,30,40,.45),transparent 60%),radial-gradient(900px 600px at 50% 108%,rgba(190,20,30,.35),transparent 60%),linear-gradient(180deg,#160709 0%,#0a0506 55%,#1d080b 100%) fixed}
.appbar{background:linear-gradient(105deg,#ff8f87 0%,#e0242c 32%,#7a0b12 68%,#140506 100%);box-shadow:0 16px 34px -16px rgba(255,255,255,.25)}
.ttl h1{color:#fff;text-shadow:0 1px 8px rgba(0,0,0,.5)}.appbar .sub,.appbar .mut{color:#ffe9e6}
.card{background:linear-gradient(150deg,rgba(255,255,255,.17) 0%,rgba(150,24,32,.55) 38%,rgba(14,7,8,.86) 100%);box-shadow:0 22px 44px -26px rgba(0,0,0,.9),inset 0 1px 0 rgba(255,255,255,.18)}
.card h2,h2{color:#fff;text-shadow:0 0 14px rgba(255,80,70,.55)}
.tabbar{background:linear-gradient(180deg,rgba(255,255,255,.14),rgba(20,8,10,.96))}.tabbar button.on{background:linear-gradient(135deg,#ffffff,#ffb3ad 40%,#e0242c);color:#2a0507}
.btn,.hb,.chip,select,.ct-c,.rf,.optd>summary{background:linear-gradient(180deg,rgba(255,255,255,.2),rgba(120,20,28,.55));color:#fff}
.hb.on,.stp i{background:linear-gradient(135deg,#fff,#ff8d85 45%,#d41a24);color:#2a0507}
.tr.sel{box-shadow:0 0 0 3px rgba(255,255,255,.75),0 16px 30px -18px rgba(255,60,40,.6)}
.cons-box,.ptd{background:linear-gradient(155deg,rgba(255,255,255,.10),rgba(255,70,60,.10))}
.tile::before,.tr::before{opacity:.18}
a{color:#ffc2bc}
"""
CSS += r"""
/* sintesi in cima */
#aptop{padding:18px 18px;background:linear-gradient(135deg,rgba(255,255,255,.26) 0%,rgba(224,36,44,.62) 45%,rgba(20,6,8,.9) 100%)}
#aptop .s{font-size:19px;line-height:1.45;font-weight:600;color:#fff;margin:0}
#aptop .s b{font-size:21px}
#aptop #aptiles-m{margin-top:6px}
"""
CSS += r"""
/* ===== Restyling v6: cockpit rosso / nero / bianco, compatto ===== */
:root{--bg:#070405;--fg:#f7f1f1;--mut:#bba5a5;--card:#150a0c;--bd:rgba(255,255,255,.10);--sky:#ff4d44;--sky2:#ffd0cc}
html{background:#070405}
body{max-width:680px;font-size:15px;background:radial-gradient(700px 420px at 50% -10%,rgba(226,36,44,.42),transparent 65%),radial-gradient(600px 400px at 100% 100%,rgba(150,16,26,.30),transparent 60%),linear-gradient(180deg,#0d0507,#070405 60%,#12060a) fixed}
.appbar{padding:8px 14px;border-radius:0;background:linear-gradient(180deg,#220b0e,#0b0506);color:#fff;box-shadow:0 1px 0 rgba(255,80,70,.55),0 16px 30px -20px rgba(255,40,40,.6)}
.ttl h1{font-size:19px;letter-spacing:.14em;color:#fff;text-shadow:none}.appbar .sub,.appbar .mut{font-size:11px;color:#d8b9b6}
.sweep{filter:hue-rotate(160deg) saturate(1.4)}
.banner{margin:10px 12px 6px;padding:11px 14px;border-radius:14px;background:linear-gradient(90deg,rgba(255,255,255,.10),rgba(255,255,255,.03));box-shadow:inset 6px 0 0 var(--acc),0 14px 26px -20px #000;font-weight:600;color:#fff}
.banner::after{display:none}.banner.b1{--acc:#e6c200}.banner.b2{--acc:#f08a24}.banner.b3{--acc:#ef4b45}.banner.b0{--acc:#43a047}
.card{padding:14px 14px 12px;border-radius:18px;background:linear-gradient(180deg,rgba(255,255,255,.085),rgba(255,255,255,.025));box-shadow:inset 0 1px 0 rgba(255,255,255,.16),0 20px 38px -28px #000}
.card h2,h2{display:flex;align-items:center;gap:8px;font-size:15px;letter-spacing:.16em;color:#fff;text-shadow:none;margin:0 0 8px}
.card h2::before,h2::before{content:"";width:4px;height:15px;border-radius:2px;background:linear-gradient(180deg,#fff,#ff4d44 55%,#a30f17)}
.s,.card .s{font-size:13px;color:var(--mut)}
#aptop{padding:14px 16px;background:linear-gradient(120deg,rgba(255,255,255,.22) 0%,rgba(224,36,44,.58) 42%,rgba(18,6,8,.92) 100%)}
#aptop .s{font-size:17px;line-height:1.4;font-weight:600;color:#fff}#aptop .s b{font-size:19px}
.tiles{grid-template-columns:repeat(3,1fr)!important;gap:8px!important}
.tile{padding:10px 10px 9px!important;border-radius:14px!important;min-width:0}
.tile .tt{font-size:9.5px;letter-spacing:.07em}.tile .ti{font-size:14px}
.tile .tv b{font-size:24px;line-height:1.05}.tile .tv .tu{font-size:11px}
.tile .tl{white-space:normal;line-height:1.1}
.tile .tc{font-size:10.5px;line-height:1.25}
.tile[data-info]:after{right:7px;top:6px;font-size:11px}
.tile::before,.tr::before{opacity:.13}
.tile.c0,.tr.c0{background:linear-gradient(150deg,#1a6a3f,#0b3322)}.tile.c1,.tr.c1{background:linear-gradient(150deg,#6e6212,#352f08)}.tile.c2,.tr.c2{background:linear-gradient(150deg,#80500f,#3a220a)}.tile.c3,.tr.c3{background:linear-gradient(150deg,#a32121,#4a0f10)}.tile.cn,.tr.cn{background:linear-gradient(150deg,#3a2326,#1d1012)}
.trs{grid-template-columns:repeat(3,1fr)!important;gap:8px!important}
.tr{padding:10px!important;border-radius:14px!important;min-height:84px}.tr b{font-size:13px;line-height:1.15}.tr .rk{font-size:10.5px}
.tabbar{padding:5px 8px calc(5px + env(safe-area-inset-bottom));background:linear-gradient(180deg,rgba(30,10,13,.92),rgba(8,4,5,.98));box-shadow:0 -1px 0 rgba(255,80,70,.45),0 -16px 30px -20px rgba(255,40,40,.4)}
.tabbar button{padding:5px 2px;font-size:10px;letter-spacing:.02em;color:#bba5a5}.tabbar button .ic{font-size:19px}
.tabbar button.on{background:linear-gradient(135deg,#fff,#ffb7b1 45%,#e0242c);color:#2a0507}
.btn,.hb,.chip,select,.ct-c,.rf,.optd>summary{background:linear-gradient(180deg,rgba(255,255,255,.16),rgba(120,20,28,.5));color:#fff;border-radius:12px}
.mapcard,#map{border-radius:16px}
.bl{padding:6px 4px;font-size:14px}
.stp{margin:10px 0 4px;font-size:13px}.stp i{width:20px;height:20px;font-size:11px}
.cons-box,.ptd,.cons-top{border-radius:14px}
.hint{font-size:12px}
@media (max-width:380px){.tile .tv b{font-size:21px}.tiles{gap:6px!important}}
"""
CSS += r"""
/* ===== Palette v7: colore selezionabile (Info > Colori). Default: corallo ===== */
:root{--rgb:255,112,96;--ac:#ff7060;--ac2:#ffb3a8;--acd:#4a1a1d;--b0:#0d0708;--b1:#160b0d;--sky:var(--ac);--sky2:var(--ac2)}
:root[data-pal="rosso"]{--rgb:224,36,44;--ac:#e0242c;--ac2:#ff8d85;--acd:#3d0a0e;--b0:#0a0405;--b1:#12060a}
:root[data-pal="blu"]{--rgb:70,150,255;--ac:#4696ff;--ac2:#a8cdff;--acd:#10264d;--b0:#050910;--b1:#0a1220}
:root[data-pal="verde"]{--rgb:50,200,140;--ac:#32c88c;--ac2:#a6ecd0;--acd:#0e3a2a;--b0:#050b08;--b1:#0a1510}
:root[data-pal="arancio"]{--rgb:255,154,60;--ac:#ff9a3c;--ac2:#ffcf9e;--acd:#4a2a0c;--b0:#0c0805;--b1:#170f08}
html{background:var(--b0)}
body{background:radial-gradient(700px 420px at 50% -10%,rgba(var(--rgb),.34),transparent 65%),radial-gradient(600px 400px at 100% 100%,rgba(var(--rgb),.18),transparent 60%),linear-gradient(180deg,var(--b1),var(--b0) 60%,var(--b1)) fixed}
.appbar{background:linear-gradient(180deg,var(--acd),var(--b0));box-shadow:0 1px 0 rgba(var(--rgb),.6),0 16px 30px -20px rgba(var(--rgb),.6)}
.card h2::before,h2::before{background:linear-gradient(180deg,#fff,var(--ac) 55%,var(--acd))}
#aptop{background:linear-gradient(120deg,rgba(255,255,255,.20) 0%,rgba(var(--rgb),.46) 42%,var(--b1) 100%)}
.tabbar{background:linear-gradient(180deg,var(--acd),var(--b0));box-shadow:0 -1px 0 rgba(var(--rgb),.5),0 -16px 30px -20px rgba(var(--rgb),.4)}
.tabbar button.on{background:linear-gradient(135deg,#fff,var(--ac2) 45%,var(--ac));color:#1a0607}
.btn,.hb,.chip,select,.ct-c,.rf,.optd>summary{background:linear-gradient(180deg,rgba(255,255,255,.16),rgba(var(--rgb),.30))}
.hb.on,.stp i{background:linear-gradient(135deg,#fff,var(--ac2) 45%,var(--ac));color:#1a0607}
.tr.sel{box-shadow:0 0 0 3px rgba(255,255,255,.75),0 16px 30px -18px rgba(var(--rgb),.7)}
.cons-box,.ptd{background:linear-gradient(155deg,rgba(255,255,255,.09),rgba(var(--rgb),.12))}
pre,.taf,.metar,code{background:linear-gradient(160deg,rgba(var(--rgb),.08),rgba(var(--rgb),.16))}
.bl,.bl:nth-child(odd){background:linear-gradient(90deg,rgba(var(--rgb),.08),transparent 85%)}
a{color:var(--ac2)}.sheet-card{background:linear-gradient(160deg,var(--acd),var(--b0))}
select option{background:var(--b1);color:#fff}
.tile.cn,.tr.cn{background:linear-gradient(150deg,rgba(var(--rgb),.22),rgba(255,255,255,.04))}
.pal{display:flex;flex-wrap:wrap;gap:8px}.pal button{display:flex;align-items:center;gap:8px;padding:8px 12px;border:0;border-radius:12px;color:#fff;font:inherit;font-size:13px}
.pal i{width:16px;height:16px;border-radius:50%;display:inline-block;box-shadow:0 0 0 2px rgba(255,255,255,.5)}
.nt{margin:6px 0}.nt summary{cursor:pointer;font-size:13px;list-style:none}.nt summary b{font-family:"IBM Plex Mono",monospace}.nt pre{white-space:pre-wrap;font-size:11.5px;margin:6px 0 0}
"""
CSS += r"""
/* ===== Restyling v8: moderno, piatto, desktop a schermo intero ===== */
:root{--r:18px;--line:rgba(255,255,255,.07);--surf:rgba(255,255,255,.045)}
body{font-family:Inter,"Barlow",system-ui,-apple-system,"Segoe UI",sans-serif;font-feature-settings:"tnum" 1,"cv11" 1;letter-spacing:-.005em;
background:radial-gradient(900px 520px at 50% -12%,rgba(var(--rgb),.24),transparent 70%),var(--b0) fixed}
.appbar{background:rgba(10,8,9,.72);-webkit-backdrop-filter:blur(20px) saturate(1.4);backdrop-filter:blur(20px) saturate(1.4);box-shadow:0 1px 0 var(--line);border-radius:0}
.ttl h1{font-family:Inter,sans-serif;font-size:16px;font-weight:700;letter-spacing:.02em;text-transform:none}
.appbar .sub,.appbar .mut{font-size:11px;color:var(--mut)}
.sweep{filter:none;opacity:.9}
.card,.mapcard{background:var(--surf);border-radius:var(--r);box-shadow:inset 0 0 0 1px var(--line);-webkit-backdrop-filter:none;backdrop-filter:none;padding:16px}
.mapcard{padding:12px}
.card h2,h2{font-family:Inter,sans-serif;font-size:11.5px;font-weight:700;letter-spacing:.14em;color:var(--ac2);text-shadow:none;margin:0 0 12px}
.card h2::before,h2::before{display:none}
.s,.card .s{color:var(--mut)}
.banner{background:var(--surf);box-shadow:inset 0 0 0 1px var(--line),inset 4px 0 0 var(--acc);border-radius:var(--r);font-weight:600}
#aptop{background:linear-gradient(135deg,rgba(var(--rgb),.20),rgba(var(--rgb),.03) 70%);box-shadow:inset 0 0 0 1px rgba(var(--rgb),.22);padding:18px 20px}
#aptop .s{font-size:18px;font-weight:600;letter-spacing:-.01em;line-height:1.4;color:#fff}#aptop .s b{font-size:20px}
.tile,.tr{border-radius:16px!important;box-shadow:inset 0 0 0 1px rgba(255,255,255,.07)!important;background:rgba(255,255,255,.05)}
.tile::before,.tr::before,.tile::after,.tr::after{display:none!important}
.tile.c0,.tr.c0{background:linear-gradient(160deg,rgba(52,199,89,.20),rgba(52,199,89,.06))!important}
.tile.c1,.tr.c1{background:linear-gradient(160deg,rgba(255,214,10,.20),rgba(255,214,10,.06))!important}
.tile.c2,.tr.c2{background:linear-gradient(160deg,rgba(255,149,0,.24),rgba(255,149,0,.07))!important}
.tile.c3,.tr.c3{background:linear-gradient(160deg,rgba(255,69,58,.30),rgba(255,69,58,.09))!important}
.tile.cn,.tr.cn{background:rgba(255,255,255,.05)!important}
.tile .tv b{font-family:Inter,sans-serif;font-weight:700;letter-spacing:-.03em;font-size:26px}
.tile .tt{color:var(--mut);opacity:1;font-weight:600}
.tile .tc{color:#d9cfcf}
.tile .tt{align-items:flex-start;flex-wrap:nowrap;overflow:visible}.tile .tl{white-space:normal!important;overflow:visible!important;text-overflow:clip!important;line-height:1.15;min-width:0;word-break:break-word}.tile .ti{flex:none}
.tr.sel{box-shadow:0 0 0 2px var(--ac)!important}
.lvl i{height:3px;border-radius:2px}
.tabbar{background:rgba(10,8,9,.78);-webkit-backdrop-filter:blur(22px) saturate(1.4);backdrop-filter:blur(22px) saturate(1.4);box-shadow:0 -1px 0 var(--line)}
.tabbar button{color:var(--mut);font-weight:600}
.tabbar button.on{background:rgba(var(--rgb),.18);color:#fff;box-shadow:inset 0 0 0 1px rgba(var(--rgb),.35)}
.tabbar button .ic{filter:none}
.btn,.hb,.chip,select,.ct-c,.rf,.optd>summary{background:rgba(255,255,255,.07);box-shadow:inset 0 0 0 1px rgba(255,255,255,.09);color:#fff;font-family:inherit}
.hb.on,.stp i{background:var(--ac);color:#150708}
.cons-box,.ptd,.cons-top{background:var(--surf);box-shadow:inset 0 0 0 1px var(--line)}
pre,.taf,.metar,code{background:rgba(255,255,255,.05);box-shadow:inset 0 0 0 1px var(--line)}
.bl,.bl:nth-child(odd){background:none;box-shadow:0 1px 0 var(--line)}
.pill,.cb-c{font-weight:700}
select option{background:#18100f}
#map{border-radius:12px;position:relative;z-index:0;isolation:isolate}
.mapcard{position:relative;z-index:0}
/* desktop a schermo intero */
@media (min-width:1000px){
body{max-width:none;padding:0 28px 28px}
.appbar{margin:0 -28px;padding:10px 28px}
main{padding:14px 0 0;max-width:none}
.banner{margin:0 0 14px}
.tabbar{position:fixed;top:8px;bottom:auto;left:50%;right:auto;transform:translateX(-50%);width:auto;max-width:none;border-radius:999px;padding:4px;gap:2px;box-shadow:inset 0 0 0 1px var(--line);z-index:60}
.tabbar button{flex-direction:row;gap:8px;padding:8px 18px;font-size:13px;border-radius:999px;max-width:none;white-space:nowrap}.tabbar button .ic{font-size:16px}
#t-map.on{display:grid;grid-template-columns:minmax(380px,32%) 1fr;gap:16px;align-items:start}
#t-map>*{grid-column:1/-1;margin:0}
#t-map>#aptop,#t-map>#aptiles,#t-map>#eph,#t-map>#notam-card{grid-column:1}
#t-map>.mapcard{grid-column:2;grid-row:1 / span 5}
#t-map>.mapcard #map{aspect-ratio:auto;height:calc(100vh - 230px);min-height:520px;max-height:none}
#t-map .tiles{grid-template-columns:repeat(3,1fr)!important}
#t-map>.hint{grid-column:1/-1;margin-top:6px}
#t-brief.on,#t-info.on{max-width:1200px;margin:0 auto}
#t-brief.on{display:grid;grid-template-columns:minmax(380px,36%) 1fr;gap:16px;align-items:start}
#t-brief>*{grid-column:1/-1}
#t-brief>.subbar{grid-row:1}#t-brief>.card[data-info="brief"]{grid-column:1;grid-row:2 / span 3}
#t-brief>#brief-txt,#t-brief>#brief-host{grid-column:2}
#t-brief #map{aspect-ratio:auto;height:60vh;min-height:420px}
}
@media (min-width:1500px){#t-map.on{grid-template-columns:minmax(420px,30%) 1fr}}
"""
CSS += r"""
/* ===== Stile v9: bianco / rosso / nero con effetto vetro Aero ===== */
:root{--rgb:226,38,48;--ac:#ea3a42;--ac2:#ffd9d5;--acd:#3a070c;--b0:#0b0405;--b1:#1a080b;--surf:rgba(255,255,255,.07)}
:root[data-pal="corallo"]{--rgb:255,112,96;--ac:#ff7060;--ac2:#ffd2cb;--acd:#4a1a1d;--b0:#0d0708;--b1:#160b0d}
body{background:radial-gradient(760px 520px at 8% -4%,rgba(255,255,255,.42),transparent 62%),radial-gradient(900px 640px at 96% 14%,rgba(var(--rgb),.70),transparent 62%),radial-gradient(900px 640px at 40% 105%,rgba(var(--rgb),.38),transparent 62%),linear-gradient(180deg,var(--b1),var(--b0) 68%) fixed}
.appbar{background:linear-gradient(180deg,rgba(255,255,255,.28),rgba(255,255,255,.05) 55%,rgba(var(--rgb),.22));-webkit-backdrop-filter:blur(22px) saturate(1.6);backdrop-filter:blur(22px) saturate(1.6);box-shadow:inset 0 1px 0 rgba(255,255,255,.5),inset 0 -1px 0 rgba(255,255,255,.12),0 14px 30px -18px rgba(0,0,0,.8)}
.card,.mapcard{background:linear-gradient(118deg,rgba(255,255,255,.26) 0%,rgba(255,255,255,.07) 34%,rgba(255,255,255,.03) 58%,rgba(var(--rgb),.20) 100%);-webkit-backdrop-filter:blur(20px) saturate(1.6);backdrop-filter:blur(20px) saturate(1.6);box-shadow:inset 0 1px 0 rgba(255,255,255,.55),inset 0 0 0 1px rgba(255,255,255,.14),0 24px 44px -26px rgba(0,0,0,.85)}
.card h2,h2{color:#fff;text-shadow:0 1px 10px rgba(var(--rgb),.7)}
#aptop{background:linear-gradient(118deg,rgba(255,255,255,.38) 0%,rgba(var(--rgb),.52) 46%,rgba(20,5,8,.55) 100%);box-shadow:inset 0 1px 0 rgba(255,255,255,.6),inset 0 0 0 1px rgba(255,255,255,.18),0 24px 44px -26px rgba(0,0,0,.85)}
.banner{background:linear-gradient(118deg,rgba(255,255,255,.24),rgba(255,255,255,.05) 60%,rgba(var(--rgb),.16));-webkit-backdrop-filter:blur(18px);backdrop-filter:blur(18px);box-shadow:inset 0 1px 0 rgba(255,255,255,.5),inset 0 0 0 1px rgba(255,255,255,.12),inset 5px 0 0 var(--acc)}
.tile,.tr{box-shadow:inset 0 1px 0 rgba(255,255,255,.55),inset 0 0 0 1px rgba(255,255,255,.16),0 14px 26px -20px rgba(0,0,0,.8)!important;-webkit-backdrop-filter:blur(12px);backdrop-filter:blur(12px)}
.tile.c0,.tr.c0{background:linear-gradient(150deg,rgba(255,255,255,.24),rgba(52,199,89,.28) 45%,rgba(52,199,89,.10))!important}
.tile.c1,.tr.c1{background:linear-gradient(150deg,rgba(255,255,255,.24),rgba(255,214,10,.28) 45%,rgba(255,214,10,.10))!important}
.tile.c2,.tr.c2{background:linear-gradient(150deg,rgba(255,255,255,.22),rgba(255,149,0,.32) 45%,rgba(255,149,0,.12))!important}
.tile.c3,.tr.c3{background:linear-gradient(150deg,rgba(255,255,255,.22),rgba(255,59,48,.42) 45%,rgba(255,59,48,.14))!important}
.tile.cn,.tr.cn{background:linear-gradient(150deg,rgba(255,255,255,.22),rgba(255,255,255,.05))!important}
.tabbar{background:linear-gradient(180deg,rgba(255,255,255,.26),rgba(255,255,255,.05) 55%,rgba(var(--rgb),.22));-webkit-backdrop-filter:blur(22px) saturate(1.6);backdrop-filter:blur(22px) saturate(1.6);box-shadow:inset 0 1px 0 rgba(255,255,255,.5),0 -14px 30px -18px rgba(0,0,0,.8)}
.tabbar button.on{background:linear-gradient(180deg,rgba(255,255,255,.55) 0%,rgba(255,255,255,.16) 49%,rgba(var(--rgb),.55) 50%,rgba(var(--rgb),.32) 100%);box-shadow:inset 0 1px 0 rgba(255,255,255,.7),inset 0 0 0 1px rgba(255,255,255,.3);color:#fff;text-shadow:0 1px 2px rgba(0,0,0,.45)}
.btn,.hb,.chip,select,.ct-c,.rf,.optd>summary{background:linear-gradient(180deg,rgba(255,255,255,.34) 0%,rgba(255,255,255,.10) 49%,rgba(var(--rgb),.34) 50%,rgba(var(--rgb),.16) 100%);box-shadow:inset 0 1px 0 rgba(255,255,255,.55),inset 0 0 0 1px rgba(255,255,255,.2);color:#fff;text-shadow:0 1px 2px rgba(0,0,0,.4)}
.hb.on,.stp i{background:linear-gradient(180deg,#fff,#ffb3ad 50%,var(--ac) 51%,#8f0f18);color:#2a0507;text-shadow:none}
.tr.sel{box-shadow:0 0 0 2px #fff,0 0 22px rgba(var(--rgb),.7)!important}
.cons-box,.ptd,.cons-top{background:linear-gradient(135deg,rgba(255,255,255,.14),rgba(255,255,255,.03) 60%,rgba(var(--rgb),.10));box-shadow:inset 0 1px 0 rgba(255,255,255,.4),inset 0 0 0 1px rgba(255,255,255,.10)}
pre,.taf,.metar,code{background:linear-gradient(135deg,rgba(255,255,255,.12),rgba(255,255,255,.03));box-shadow:inset 0 1px 0 rgba(255,255,255,.3),inset 0 0 0 1px rgba(255,255,255,.1)}
.sheet-card{background:linear-gradient(135deg,rgba(255,255,255,.30),rgba(40,8,12,.82));-webkit-backdrop-filter:blur(26px) saturate(1.6);backdrop-filter:blur(26px) saturate(1.6);box-shadow:inset 0 1px 0 rgba(255,255,255,.55),0 -20px 50px -20px rgba(0,0,0,.7)}
select option{background:#2a0c10;color:#fff}
a{color:#ffd9d5}
"""
CSS += r"""
/* ===== Stile v10: bianco e rosso, contorno nero, vetro + effetti meteo ===== */
:root{color-scheme:light;--rgb:226,38,48;--ac:#e0242c;--ac2:#b3121b;--acd:#8f0f18;--fg:#16090b;--mut:#573538;--b0:#fff2f0;--b1:#ffe0dd;--ink:#15090b}
:root[data-pal="corallo"]{--rgb:255,112,96;--ac:#f2584a;--ac2:#c93a2d;--acd:#9a2a20;--b0:#fff4f1;--b1:#ffe3dc}
:root[data-pal="rosso"]{--rgb:200,30,40;--ac:#c81e28;--ac2:#9b121a;--acd:#6e0b11}
:root[data-pal="arancio"]{--rgb:255,140,40;--ac:#f07a14;--ac2:#b85808;--acd:#8a3f05;--b0:#fff6ec;--b1:#ffe6cc}
:root[data-pal="verde"]{--rgb:40,170,120;--ac:#1fa571;--ac2:#127a50;--acd:#0b5638;--b0:#f0fff8;--b1:#d6f5e8}
:root[data-pal="blu"]{--rgb:60,130,240;--ac:#2f7cf0;--ac2:#1b55b5;--acd:#123a80;--b0:#f1f6ff;--b1:#d9e7ff}
html{background:#fff2f0}
body{color:var(--fg);background:radial-gradient(760px 520px at 0% 0%,#fff,transparent 62%),radial-gradient(900px 640px at 100% 8%,rgba(var(--rgb),.38),transparent 62%),radial-gradient(900px 640px at 30% 105%,rgba(var(--rgb),.24),transparent 62%),linear-gradient(180deg,var(--b0),var(--b1)) fixed}
.s,.card .s{color:var(--mut)}
.appbar{background:linear-gradient(105deg,var(--ac) 0%,var(--acd) 100%);color:#fff;box-shadow:inset 0 1px 0 rgba(255,255,255,.55),0 2px 0 var(--ink),0 14px 28px -16px rgba(var(--rgb),.7);-webkit-backdrop-filter:none;backdrop-filter:none}
.ttl h1{color:#fff;text-shadow:0 1px 2px rgba(0,0,0,.35)}.appbar .sub,.appbar .mut{color:#ffe6e3}
.appbar .rf,.appbar .lang,.appbar #age{background:rgba(255,255,255,.2);color:#fff;box-shadow:inset 0 0 0 1px rgba(255,255,255,.5)}
.appbar .lang button{color:#fff;background:none}.appbar .lang button.on{background:#fff;color:var(--acd)}
.card,.mapcard{position:relative;isolation:isolate;color:var(--fg);background:linear-gradient(120deg,rgba(255,255,255,.92),rgba(255,255,255,.62) 55%,rgba(var(--rgb),.16));-webkit-backdrop-filter:blur(18px) saturate(1.5);backdrop-filter:blur(18px) saturate(1.5);box-shadow:inset 0 0 0 1.5px var(--ink),inset 0 2px 0 rgba(255,255,255,.9),0 18px 34px -22px rgba(var(--rgb),.6)}
.card h2,h2{color:var(--ac2);text-shadow:none}
#aptop{background:linear-gradient(120deg,var(--ac),var(--acd));box-shadow:inset 0 0 0 1.5px var(--ink),inset 0 2px 0 rgba(255,255,255,.55),0 20px 36px -22px rgba(var(--rgb),.8)}
#aptop .s{color:#fff;text-shadow:0 1px 2px rgba(0,0,0,.35)}
.banner,.banner.b0,.banner.b1,.banner.b2,.banner.b3{background:linear-gradient(120deg,rgba(255,255,255,.95),rgba(255,255,255,.65));box-shadow:inset 0 0 0 1.5px var(--ink),inset 6px 0 0 var(--acc);color:var(--fg)}
.tile,.tr{color:var(--fg);box-shadow:inset 0 0 0 1.5px var(--ink),inset 0 2px 0 rgba(255,255,255,.8),0 12px 22px -16px rgba(var(--rgb),.6)!important}
.tile.c0,.tr.c0{background:linear-gradient(150deg,#ffffff,#c4eed0)!important}
.tile.c1,.tr.c1{background:linear-gradient(150deg,#ffffff,#fff0a0)!important}
.tile.c2,.tr.c2{background:linear-gradient(150deg,#ffffff,#ffd093)!important}
.tile.c3,.tr.c3{background:linear-gradient(150deg,#ffffff,#ff9c96)!important}
.tile.cn,.tr.cn{background:linear-gradient(150deg,#ffffff,#ece3e3)!important}
.tile .tt{color:#5a3f43}.tile .tc{color:#3b2a2d}.tile .tv b{color:var(--ink)}
.lvl i{background:rgba(0,0,0,.14)}
.tabbar{background:linear-gradient(180deg,rgba(255,255,255,.96),rgba(255,235,232,.9));-webkit-backdrop-filter:blur(18px);backdrop-filter:blur(18px);box-shadow:0 -2px 0 var(--ink),0 -14px 28px -18px rgba(var(--rgb),.6)}
.tabbar button{color:#5a3f43}.tabbar button.on{background:linear-gradient(180deg,rgba(255,255,255,.55) 0%,rgba(255,255,255,.05) 49%,rgba(0,0,0,.08) 50%,rgba(0,0,0,.0) 100%),linear-gradient(180deg,var(--ac),var(--acd));color:#fff;text-shadow:0 1px 2px rgba(0,0,0,.4);box-shadow:inset 0 0 0 1.5px var(--ink)}
.btn,.hb,.chip,select,.ct-c,.rf,.optd>summary{background:linear-gradient(180deg,#fff 0%,#fff 48%,#ffe6e3 50%,#ffd0cb 100%);color:var(--ink);text-shadow:none;box-shadow:inset 0 0 0 1.5px var(--ink)}
.hb.on,.stp i{background:linear-gradient(180deg,#ff8d85,var(--ac) 50%,var(--acd));color:#fff}
.tr.sel{box-shadow:0 0 0 3px var(--ac),inset 0 0 0 1.5px var(--ink)!important}
.cons-box,.ptd,.cons-top{background:linear-gradient(135deg,rgba(255,255,255,.85),rgba(255,255,255,.45));box-shadow:inset 0 0 0 1.5px var(--ink)}
pre,.taf,.metar,code{color:var(--ink);background:linear-gradient(135deg,rgba(255,255,255,.9),rgba(255,235,232,.7));box-shadow:inset 0 0 0 1.5px rgba(0,0,0,.7)}
.sheet-card{background:linear-gradient(135deg,rgba(255,255,255,.97),rgba(255,224,221,.95));color:var(--fg);box-shadow:inset 0 0 0 1.5px var(--ink),0 -20px 50px -20px rgba(0,0,0,.5)}
.bl,.bl:nth-child(odd){background:none;box-shadow:0 1px 0 rgba(0,0,0,.18)}
select option{background:#fff;color:#16090b}a{color:var(--ac2)}
.pal button{color:var(--ink);background:linear-gradient(180deg,#fff,#ffe0dc);box-shadow:inset 0 0 0 1.5px var(--ink)}
.cb-leg,.hint{color:var(--mut)}
/* effetti meteo sul riflesso delle schede */
.card::before,.card::after{content:"";position:absolute;inset:0;border-radius:inherit;pointer-events:none;z-index:-1}
body[data-wx="sun"] .card::after{background:radial-gradient(circle at 0% 0%,rgba(255,247,200,.98) 0,rgba(255,226,130,.55) 13%,transparent 40%),linear-gradient(115deg,transparent 30%,rgba(255,255,255,.65) 38%,transparent 47%)}
body[data-wx="sun"] .card::before{background:linear-gradient(100deg,transparent 42%,rgba(255,255,255,.7) 50%,transparent 58%);background-size:260% 100%;animation:sunsweep 9s ease-in-out infinite}
@keyframes sunsweep{0%{background-position:130% 0}60%,100%{background-position:-60% 0}}
body[data-wx="cloud"] .card::after{background:linear-gradient(120deg,rgba(255,255,255,.55),transparent 45%)}
body[data-wx="rain"] .card::after{background:
radial-gradient(circle at 12% 24%,#fff 0 1.4px,rgba(255,255,255,.55) 2px 3.2px,rgba(var(--rgb),.22) 4px 5.2px,transparent 6px),
radial-gradient(circle at 70% 62%,#fff 0 1.8px,rgba(255,255,255,.55) 2.6px 4.2px,rgba(var(--rgb),.22) 5.2px 6.6px,transparent 7.6px),
radial-gradient(circle at 40% 82%,#fff 0 1px,rgba(255,255,255,.55) 1.6px 2.6px,rgba(var(--rgb),.22) 3.2px 4.2px,transparent 5px),
radial-gradient(ellipse 5px 8px at 88% 18%,rgba(255,255,255,.9) 0 25%,rgba(255,255,255,.35) 45%,rgba(var(--rgb),.2) 70%,transparent 74%);
background-size:150px 110px,230px 170px,110px 90px,190px 140px;background-repeat:repeat}
body[data-wx="rain"] .card::before{background:repeating-linear-gradient(104deg,transparent 0 22px,rgba(255,255,255,.34) 23px 24px,transparent 25px 46px);background-size:100% 200%;animation:rainfall 7s linear infinite}
@keyframes rainfall{from{background-position:0 0}to{background-position:-46px 120px}}
body[data-wx="ts"] .card::after{background:linear-gradient(120deg,rgba(255,255,255,.55),transparent 45%)}
body[data-wx="ts"] #aptop::after,body[data-wx="ts"] #aptiles::after{background:url("data:image/svg+xml,%3Csvg%20xmlns%3D%22http%3A%2F%2Fwww.w3.org%2F2000%2Fsvg%22%20viewBox%3D%220%200%20120%20200%22%3E%3Cdefs%3E%3ClinearGradient%20id%3D%22g%22%20x1%3D%220%22%20y1%3D%220%22%20x2%3D%220%22%20y2%3D%221%22%3E%3Cstop%20offset%3D%220%22%20stop-color%3D%22%23fff%22%2F%3E%3Cstop%20offset%3D%221%22%20stop-color%3D%22%23ffd23a%22%2F%3E%3C%2FlinearGradient%3E%3C%2Fdefs%3E%3Cpath%20d%3D%22M72%200%2030%2092h30L40%20200%20100%2078H68z%22%20fill%3D%22url%28%23g%29%22%20stroke%3D%22%23fff%22%20stroke-width%3D%223%22%20stroke-linejoin%3D%22round%22%2F%3E%3C%2Fsvg%3E") no-repeat right 14px top -4px/46px auto,linear-gradient(120deg,rgba(255,255,255,.55),transparent 45%);filter:drop-shadow(0 0 10px rgba(255,220,80,.95))}
body[data-wx="ts"] .card::before{background:rgba(255,255,255,.85);opacity:0;animation:flash 8s linear infinite}
@keyframes flash{0%,90%,94%,100%{opacity:0}91%{opacity:.85}92%{opacity:.1}93%{opacity:.7}}
#aptop::after,#aptop::before{opacity:1}
@media (prefers-reduced-motion:reduce){.card::before{animation:none!important}}
.mapcard::before,.mapcard::after{display:none!important}
"""
CSS += r"""
/* v10b: colori chiari per le etichette, un po' piu' rosso */
:root{--c0:#c4eed0;--c1:#fff0a0;--c2:#ffd093;--c3:#ff9c96;--cn:#ece3e3;--b0:#ffe9e6;--b1:#ffc9c4}
body{background:radial-gradient(700px 480px at 0% 0%,#fff,transparent 58%),radial-gradient(900px 640px at 100% 6%,rgba(var(--rgb),.55),transparent 62%),radial-gradient(900px 700px at 25% 105%,rgba(var(--rgb),.40),transparent 62%),linear-gradient(180deg,var(--b0),var(--b1)) fixed}
.card,.mapcard{background:linear-gradient(120deg,rgba(255,255,255,.90),rgba(255,255,255,.55) 50%,rgba(var(--rgb),.26))}
.b,.chips .b,.pill,.pill2{color:var(--ink)}
.b.c0,.chips .b.c0,.pill2.c0{background:linear-gradient(180deg,#fff,#c4eed0)}
.b.c1,.chips .b.c1,.pill2.c1{background:linear-gradient(180deg,#fff,#fff0a0)}
.b.c2,.chips .b.c2,.pill2.c2{background:linear-gradient(180deg,#fff,#ffd093)}
.b.c3,.chips .b.c3,.pill2.c3{background:linear-gradient(180deg,#fff,#ff9c96)}
.b.cn,.pill2.cn,.pill2.cn{background:linear-gradient(180deg,#fff,#ece3e3)}
.b,.pill2{box-shadow:inset 0 0 0 1px rgba(0,0,0,.55)}
.chip.on{background:linear-gradient(180deg,#ff8d85,var(--ac) 50%,var(--acd));color:#fff;border:0;padding:6px 4px}
.chip.on small,.chip.on b{color:#fff}
.chip small{color:var(--mut)}
.chip{box-shadow:inset 0 0 0 1.5px var(--ink)}
.banner.b1{--acc:#e6b800}
"""
CSS += r"""
/* v10c: correzioni di contrasto (revisione completa) */
#tl.fc,#age.stale{color:#a85400}
#tl.tr3,#ti{color:#5326b8}
.limits{color:#8f0f18;background:linear-gradient(135deg,rgba(255,255,255,.9),rgba(255,214,210,.85));box-shadow:inset 0 0 0 2px #b3121b}
.limits b,.limits span{color:#8f0f18}
#aptop{background:linear-gradient(120deg,#c8141c,#8a0d14)}
#aptop::after{opacity:.5}
#aptop .s,#aptop .s b{color:#fff;text-shadow:0 1px 3px rgba(0,0,0,.55)}
"""
CSS += r"""
.tile .tt{color:#46292d}.tile .tc{color:#2e1b1e}
.chip small{color:#4d3236}
.chip.on{background:linear-gradient(180deg,#f0414a,#c8141c 50%,#8f0f18)}
.hb.on,.stp i{background:linear-gradient(180deg,#e8343c,#b3101a 50%,#8f0f18)}
.ct-c.c3,.ptd.c3>summary span{background:#ff8a84!important;color:#1a0507}
.ct-c small{color:#2b1316}
#aptop{background:linear-gradient(120deg,#b3101a,#74090f)}
"""
CSS += r"""
/* v10d: sfondo piu' rosso, scritte della mappa chiare */
:root{--b0:#ffb1ab;--b1:#ec4f49}
:root[data-pal="corallo"]{--b0:#ffbfae;--b1:#f0674f}
body{background:radial-gradient(700px 480px at 0% 0%,rgba(255,255,255,.9),transparent 55%),radial-gradient(900px 640px at 100% 6%,rgba(var(--rgb),.75),transparent 62%),radial-gradient(900px 700px at 25% 105%,rgba(160,10,20,.45),transparent 62%),linear-gradient(180deg,var(--b0),var(--b1)) fixed}
html{background:#ec4f49}
.card,.mapcard{background:linear-gradient(120deg,rgba(255,255,255,.92),rgba(255,255,255,.6) 50%,rgba(var(--rgb),.34))}
#map{--fg:#fff;--mapbg:#07080a;--mut:#e6e6e6}
#map .leaflet-tooltip,#map .sl,#map .pl,#map .rl>div,#map .ll{color:#fff!important}
#map .rl>div{opacity:1;text-shadow:0 0 3px #000,0 0 3px #000}
"""
CSS += r"""
/* v10e: leggibilita' sullo sfondo piu' rosso */
.card,.mapcard{background:linear-gradient(120deg,rgba(255,255,255,.95),rgba(255,255,255,.84) 55%,rgba(255,226,223,.80))}
.hint,.disc,.foot,.foot *,main>.mut{color:#fff!important;text-shadow:0 1px 3px rgba(80,0,5,.7)}
.foot a,.disc a{color:#fff!important;text-decoration:underline}
"""
CSS += r"""
.foot .limits,.foot .limits *{color:#8f0f18!important;text-shadow:none!important}
.foot .limits{background:linear-gradient(135deg,#fff,#ffd9d5)}
main>h2,main>.card>h2,.wx>h2,.wx>.mut,.wx>p{color:#fff;text-shadow:0 1px 3px rgba(80,0,5,.7)}
main>a,main>.mut a{color:#fff}
:root{--b1:#d93a36}
html{background:#d93a36}
"""
CSS += r"""
/* v10f: card bianche (niente rosa), colori di stato piu' scuri */
:root{--c0:#6fcb8a;--c1:#efca2e;--c2:#f29a3c;--c3:#e8605a;--cn:#d3d7dc}
.card:not(#aptop),.mapcard{background:#fff!important}
.cons-box,.ptd{background:#fff7!important}
.limits{background:#fff!important}
.foot .limits{background:#fff!important}
.tile.c0,.tr.c0,.b.c0,.chips .b.c0,.pill2.c0{background:linear-gradient(150deg,#a6e3b8,#5fbf7d)!important}
.tile.c1,.tr.c1,.b.c1,.chips .b.c1,.pill2.c1{background:linear-gradient(150deg,#f8dc6a,#e5bd1c)!important}
.tile.c2,.tr.c2,.b.c2,.chips .b.c2,.pill2.c2{background:linear-gradient(150deg,#f8bd78,#ee8a2a)!important}
.tile.c3,.tr.c3,.b.c3,.chips .b.c3,.pill2.c3{background:linear-gradient(150deg,#f58f88,#dc4a44)!important}
.tile.cn,.tr.cn,.b.cn,.pill2.cn{background:linear-gradient(150deg,#e6e9ed,#c4c9cf)!important}
.tile,.tile *{color:#1a0507;opacity:1!important}.tile .tl,.tile .tu{opacity:1!important}
.tile .tt,.tile .tc{color:#1a0507}
.ct-c.c3,.ptd.c3>summary span{background:#e8605a!important}
"""
CSS += r"""
/* v10g: pagina bianca e rossa, niente rosa */
:root,:root[data-pal="corallo"]{--b0:#fff;--b1:#fff}
html{background:#fff}
body{background:radial-gradient(900px 520px at 100% 0%,rgba(200,20,28,.13),transparent 62%),radial-gradient(800px 500px at 0% 105%,rgba(200,20,28,.08),transparent 62%),#fff fixed}
.card:not(#aptop),.mapcard{border:1px solid rgba(179,18,27,.25)!important;box-shadow:0 10px 24px -16px rgba(140,10,20,.5)!important}
.hint,.disc,.foot,.foot *,main>.mut,main>h2,main>.card>h2,.wx>h2,.wx>.mut,.wx>p{color:#5a1a1f!important;text-shadow:none!important}
.foot a,.disc a,main>a,main>.mut a{color:#b3121b!important}
.foot .limits,.foot .limits *{color:#8f0f18!important}
"""
CSS += r"""
.chip:not(.on),.hb:not(.on),select,.optd>summary,.rf{background:#fff!important}
.card pre,.card code,.mono,.cons-box,.ptd{background:#fff!important;border:1px solid rgba(179,18,27,.22)}
"""
CSS += r"""
/* v10h: nessun rosa: sfondo bianco puro */
html,body{background:#fff!important}
.limits,.foot .limits{background:#fff!important}
.card:not(#aptop)::before,.card:not(#aptop)::after,.mapcard::before,.mapcard::after{display:none!important}
"""
CSS += r"""
.btn:not(.on):not(.sel),.chip:not(.on),.hb:not(.on),.rf,.optd>summary,select{background:#fff!important;background-image:none!important}
.tabbar{background:#fff!important;box-shadow:0 -2px 0 0 var(--ink),0 -10px 24px -16px rgba(0,0,0,.35)!important}
.card:not(#aptop),.mapcard{box-shadow:0 8px 22px -16px rgba(0,0,0,.45)!important}
"""
CSS += r"""
.pal button{background:#fff!important;background-image:none!important}
.banner{background:#fff!important;background-image:none!important;box-shadow:inset 6px 0 0 var(--acc),0 8px 22px -16px rgba(0,0,0,.45)!important}
"""
CSS += r"""
.card:not(#aptop),.mapcard{border:1px solid #d6d6d6!important}
.card pre,.card code,.mono,.cons-box,.ptd{border-color:#d6d6d6!important}
"""
CSS += r"""
/* v10i: scritte leggibili */
.tile .tt{display:flex!important;flex-wrap:nowrap;gap:5px;align-items:flex-start;width:100%;font-size:10px!important;letter-spacing:.02em!important;color:#1a0507!important}
.tile .tl{display:block!important;flex:1 1 0;min-width:0;white-space:normal!important;overflow:visible!important;text-overflow:clip!important;overflow-wrap:anywhere;word-break:normal!important;font-size:10px!important;line-height:1.15}
.tile .ti{flex:none}
.tile .tc,.tile .tc *{font-size:12.5px!important;color:#1a0507!important;font-weight:500}
.tile .tu{font-size:12px!important}
.appbar .rf{background:rgba(255,255,255,.25)!important;color:#fff!important;border:1.5px solid #fff!important;font-weight:700}
.appbar #age,.appbar #age.stale{color:#fff!important;background:rgba(0,0,0,.28)!important;border:1px solid #fff!important;font-weight:700;opacity:1!important;text-shadow:none!important}
.appbar .sub,.appbar .sub *{color:#fff!important;opacity:1!important}
"""
CSS += r"""
.tile{min-width:0;overflow:hidden}.tile>*{min-width:0;max-width:100%}
.tile .tt{width:auto!important;max-width:100%}
.tile .tl{width:0;flex:1 1 0!important}
.tile .tl .it,.tile .tl .en{white-space:normal}
"""
CSS += r"""
.tile .tt{gap:3px!important}
.tile .tl,.tile .tt{font-size:8.5px!important;letter-spacing:0!important;overflow-wrap:break-word!important}
.tile .ti{font-size:13px!important}
"""
CSS += r"""
.bhk{margin:10px 0 14px}.bhs{display:grid;grid-template-columns:repeat(12,1fr);gap:3px;margin:6px 0}
.bhc{border:1.5px solid #15090b;border-radius:7px;padding:6px 0;font:600 11px Inter,sans-serif;color:#1a0507;cursor:pointer}
.bhc.c0{background:#6fcb8a}.bhc.c1{background:#efca2e}.bhc.c2{background:#f29a3c}.bhc.c3{background:#e8605a}.bhc.cn{background:#d3d7dc}
"""
CSS += r"""
.tile[data-info="code"]{grid-column:1/-1}
.tile[data-info="code"] .tv b{font-size:30px}
.outl{margin-top:14px;padding-top:10px;border-top:1.5px solid #d6d6d6}.outl h4{margin:0 0 8px;font-size:13px;color:#8f0f18}
.ogrid{display:grid;grid-template-columns:repeat(6,1fr);gap:4px;margin-bottom:8px}
.oc{border:1.5px solid #15090b;border-radius:8px;padding:4px 2px;text-align:center;color:#1a0507;line-height:1.15;min-width:0;overflow:hidden}
.oc i{display:block;font:600 9px Inter,sans-serif;font-style:normal}.oc b{display:block;font:700 13px Inter,sans-serif;overflow-wrap:anywhere}
.oc.c0{background:#6fcb8a}.oc.c1{background:#efca2e}.oc.c2{background:#f29a3c}.oc.c3{background:#e8605a}
"""
CSS += r"""
.sheet-card{background:#fff!important;background-image:none!important}
"""
CSS += r"""
#office h3{margin:14px 0 4px;font-size:13px;color:#8f0f18;text-transform:uppercase;letter-spacing:.04em}
#office ul{margin:4px 0 4px 18px;padding:0}
.of-p{border-left:6px solid #6fcb8a;padding:6px 10px;margin:6px 0;background:#fff;border-radius:6px;box-shadow:0 0 0 1px #e1e1e1 inset}
.of-p.c0{background:#eef9f1}.of-p.c1{background:#fff9e0}.of-p.c2{background:#fff0e0}.of-p.c3{background:#fdeaea}.avh{display:inline-block;background:#e8605a;color:#fff;border-radius:5px;padding:0 6px;margin:0 2px;font-weight:700}.rkb{display:inline-block;border-radius:6px;padding:1px 8px;font-weight:700;color:#111}.rkb.c0{background:#6fcb8a}.rkb.c1{background:#efca2e}.rkb.c2{background:#f29a3c}.rkb.c3{background:#e8605a;color:#fff}
.actip{margin-top:5px;padding:5px 8px;border-radius:6px;background:rgba(255,255,255,.7);font-weight:600}.subbar{position:sticky;top:var(--abh,58px);z-index:30;display:flex;gap:6px;padding:8px 2px;margin:0 0 10px;background:#fff;grid-column:1/-1}
.subbar button{flex:1;display:flex;flex-direction:column;align-items:center;gap:1px;padding:7px 2px;border:2px solid #e0242c;border-radius:12px;background:#fff;color:#7a0d12;font-size:12px;font-weight:700;font-family:inherit}
.subbar button .ic{font-size:18px;line-height:1.1}
.subbar button.on{background:#e0242c;color:#fff}
.rreset{margin:8px 0 2px;padding:8px 14px;border:2px solid #e0242c;border-radius:12px;background:#fff;color:#b3121a;font-weight:700;font-family:inherit;font-size:14px}.rreset:active{background:#e0242c;color:#fff}.gate{position:fixed;inset:0;z-index:99999;display:none;align-items:center;justify-content:center;padding:16px;background:rgba(40,6,9,.88);overflow:auto}
.gate.on{display:flex}
.gate-c{max-width:520px;width:100%;background:#fff;color:#2a0507;border-radius:18px;padding:18px 18px 20px;box-shadow:0 20px 60px rgba(0,0,0,.5)}
.gate-c .gl-t{font-size:12px;font-weight:700;color:#8a1020;margin:0 0 6px;text-align:center}.gate-c .lang.gl{float:none;display:grid;grid-template-columns:repeat(4,1fr);gap:6px;margin:0 0 12px;border-radius:12px;overflow:visible;background:none}.gate-c .lang.gl button{padding:11px 2px!important;border-radius:10px;background:#f3e9ea;color:#7a1a20;font-size:13px;font-weight:700;min-height:44px}.gate-c .lang.gl button.on{background:#e0242c;color:#fff}
.gate-c h2{margin:4px 0 10px;color:#b3121a;font-size:20px}
.gate-c p{font-size:15px;line-height:1.5;margin:0 0 14px}
.gate-l{display:flex;gap:10px;align-items:center;font-weight:700;font-size:16px;margin-bottom:14px}
.gate-l input{width:24px;height:24px;accent-color:#e0242c}
#gate-ok{width:100%;padding:13px;border:0;border-radius:12px;background:#e0242c;color:#fff;font-size:16px;font-weight:800;font-family:inherit}
#gate-ok:disabled{background:#d9c3c4;color:#fff}
.tour{display:none}.tour.on{display:block}
#tour-hl{position:fixed;z-index:9990;border-radius:12px;box-shadow:0 0 0 9999px rgba(30,5,8,.62);pointer-events:none;transition:all .25s}
.tour-c{position:fixed;z-index:9995;left:12px;right:12px;max-width:480px;margin:0 auto;background:#fff;color:#2a0507;border-radius:16px;padding:14px 16px;box-shadow:0 12px 40px rgba(0,0,0,.45);font-size:15px;line-height:1.45}
.tour-n{display:flex;align-items:center;gap:8px;margin-top:12px}.tour-n #tour-i{flex:1;font-size:12px;color:#8a6a6c;font-weight:700}
.tb1{padding:9px 18px;border:0;border-radius:10px;background:#e0242c;color:#fff;font-weight:800;font-family:inherit;font-size:15px}
.tb2{padding:9px 12px;border:0;background:none;color:#b3121a;font-weight:700;font-family:inherit;font-size:14px}
.rw-svg{width:100%;max-width:380px;display:block;margin:8px auto;border-radius:18px}.rw-ctl{max-width:380px;margin:0 auto}.rw-ctl input{width:100%}
.rw-xw{margin:8px 0;font-weight:700;font-size:14px}.rw-xw select{font:inherit;padding:3px 6px;border:2px solid #e0242c;border-radius:8px;background:#fff}
.rw-r{padding:8px 10px;margin:6px 0;border-radius:10px;background:#fff;border:2px solid #f0d0d2;font-size:15px}.rw-r.best{border-color:#2e9d57}
.eph{overflow-x:auto}.eph-t{border-collapse:collapse;width:100%;font-size:13px}.eph-t th,.eph-t td{padding:6px 5px;border-bottom:1px solid #f0d0d2;text-align:left;white-space:nowrap}.eph-t th{color:#b3121a}
.subbar button{font-size:11px}.subbar{gap:4px}
.eph-big{display:flex;gap:10px;margin-bottom:8px}.eph-t1{flex:1;text-align:center;padding:12px 6px;border-radius:14px;background:linear-gradient(180deg,#fff3e6,#ffe0c2);border:2px solid #f3c79a}
.eph-t1 .eph-i{font-size:30px;display:block}.eph-t1 small{display:block;font-weight:700;color:#8a4b12;font-size:13px}.eph-t1 big{display:block;font-size:34px;font-weight:800;color:#2a0507;line-height:1.1}.eph-t1 em{font-style:normal;color:#8a6a6c;font-size:13px}
.eph-l{display:flex;flex-wrap:wrap;gap:4px 14px;padding:6px 2px;border-top:1px solid #f0d0d2;font-size:14px}.eph-l b{min-width:84px}.eph-l em{font-style:normal;color:#8a6a6c}
.rw-r{padding:10px 12px;margin:8px 0;border-radius:14px;background:#fff;border:2px solid #ead3d5}.rw-r.best{border-color:#2e9d57;background:#f2fbf5}
.rw-h{display:flex;justify-content:space-between;align-items:center;font-size:16px}.rw-star{font-size:12px;font-weight:800;color:#1f8a4c;background:#dff3e6;padding:3px 8px;border-radius:99px}
.rw-n{display:flex;gap:10px;margin-top:6px}.rw-n>div{flex:1;text-align:center;background:#faf3f3;border-radius:10px;padding:6px 2px}.rw-n big{display:block;font-size:30px;font-weight:800;line-height:1.1}.rw-n small{font-size:12px;color:#6b4a4c;font-weight:700}
.rw-g{margin-top:6px;font-size:12px;color:#6b4a4c;text-align:center}
.raq2{margin:10px 0 0}.raqt{font-weight:700;margin-bottom:4px}.rao{display:flex;flex-direction:column;gap:5px}.rop{display:flex;align-items:center;gap:9px;padding:8px 10px;border-radius:8px;border:1.5px solid #d5dbe2;background:#fff;cursor:pointer}.rop input{width:20px;height:20px;flex:none}.rop.o0{border-left:6px solid #6fcb8a}.rop.o1{border-left:6px solid #efca2e}.rop.o2{border-left:6px solid #f29a3c}.rop.o3{border-left:6px solid #e8605a}.rop.sel{background:#fff1e0;border-color:#c8102e}.rop.sel.o0{background:#eef9f1;border-color:#2e9e4f}
.raq{display:flex;gap:10px;align-items:flex-start;padding:8px 10px;margin:5px 0 0;border-radius:8px;background:#f7f7f7;box-shadow:0 0 0 1px #e1e1e1 inset;cursor:pointer}.raq.on{background:#fff1e0;box-shadow:0 0 0 1.5px #f29a3c inset}.raq input{width:22px;height:22px;flex:none;margin-top:1px}.ram{display:none;margin:3px 0 0 8px;font-size:12.5px;color:#1c5a2e;background:#eaf7ee;border-radius:6px;padding:5px 8px}.rar{display:none;border-radius:10px;padding:11px 13px;font-weight:700;margin-top:8px;color:#111}.rar.l0{background:#6fcb8a}.rar.l1{background:#efca2e}.rar.l2{background:#f29a3c}.rar.l3{background:#e8605a;color:#fff}.rab{border:1px solid #c8102e;background:#fff;color:#8a0f1c;border-radius:14px;padding:5px 11px;font-weight:700}.rab.on{background:#c8102e;color:#fff}
.ochips{display:flex;gap:6px;flex-wrap:wrap;margin:8px 0 4px}.och{border:1px solid #c8102e;background:#fff;color:#8a0f1c;border-radius:16px;padding:7px 13px;font-weight:700;font-size:13px}.och.on{background:#c8102e;color:#fff}
.swbtns{display:flex;gap:6px;flex-wrap:wrap;margin:6px 0}.swb{border:1px solid #c8102e;background:#fff;color:#8a0f1c;border-radius:14px;padding:5px 11px;font-weight:700}.swb.on{background:#c8102e;color:#fff}.swbad{display:none}.swf.bad .swbad{display:block}.swlink{display:inline-block;margin-top:6px;padding:8px 14px;border-radius:10px;background:#c8102e;color:#fff;font-weight:700;text-decoration:none}
.chart{margin:8px 0}.chart img{width:100%;height:auto;border-radius:8px;box-shadow:0 0 0 1px #e1e1e1}
@media (min-width:700px){.chart img,.osec img{width:auto!important;max-width:100%!important;max-height:420px!important;display:block;margin:0 auto}}
.of-p.c1{border-color:#efca2e}.of-p.c2{border-color:#f29a3c}.of-p.c3{border-color:#e8605a}
.lang button{padding:5px 7px!important}
"""
CSS += r"""
#t-map>.mapcard{padding:6px;margin:0}
#t-map>.mapcard #map{aspect-ratio:auto;height:calc(100dvh - 215px);min-height:440px;max-height:none}
@media (min-width:900px){#t-map>.mapcard #map{height:calc(100dvh - 150px);min-height:560px}}
.bhsel{margin:0 0 12px}
"""
CSS += r"""
.sc svg{--mapbg:#f3f1ea;--fg:#15181c;--mut:#5b6470;--lake:#bcd7ee;--wedge:rgba(70,110,200,.12);background:#f3f1ea!important;color:#15181c}
"""
CSS += r"""
.of-secs{display:grid;grid-template-columns:repeat(auto-fill,minmax(250px,1fr));gap:10px;margin:6px 0}
.of-sec{border:1px solid var(--bd);border-radius:12px;padding:8px;min-width:0}
.of-sec .hd{margin-bottom:4px}
.of-sec .sc{flex-direction:column;align-items:stretch;gap:6px}
.of-sec .sc svg{max-width:210px;margin:0 auto;display:block}
.of-sec .ring{font-size:12px}
"""
CSS += r"""
.chartgrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));gap:12px;align-items:start}
.chartgrid .chart{margin:0;min-width:0}
.chartgrid .chart img{width:100%!important;max-height:none!important}
"""
CSS += r"""
.of-tl{margin:6px 0 10px}.of-tl h4{margin:0 0 6px}.of-tdet{margin-top:8px;padding:8px;border:1px solid var(--bd);border-radius:12px}
.of-tdet h4{margin:0 0 4px}#of-tiles .tile.sel{outline:3px solid #b3101a!important;outline-offset:1px}
@media (min-width:1000px){.trn-cols{display:flex;gap:24px;align-items:flex-start}.trn-l{flex:1 1 0;min-width:0;order:0}.trn-r{flex:1 1 0;min-width:0;order:1}.brx{border-top:0;margin-top:0;padding-top:0}.trn-r #of-wrap{margin-top:0}.trn-r #office>h2{display:none}}
"""
CSS += r"""
@media (min-width:1000px){#rw{display:grid;grid-template-columns:minmax(300px,400px) minmax(0,1fr);gap:0 24px;align-items:start}
#rw>*{grid-column:1/-1}#rw>.rw-svg{grid-column:1;grid-row:3 / span 4;margin:8px 0}#rw>.rw-ctl{grid-column:1;grid-row:7;max-width:380px}
#rw>.rw-xw,#rw>.rw-tab{grid-column:2}}
"""
CSS += r"""
.vwbar{display:flex;gap:8px;margin:8px 0}.ovb{flex:1;padding:10px;border-radius:12px;border:2px solid #c8102e;background:#fff;font-weight:700;color:#8a1020;font-size:15px}.ovb.on{background:#c8102e;color:#fff}
.of-txtv{display:none;font-size:15px;line-height:1.45}.osec.vwx .of-txtv{display:block}.osec.vwx .of-riq{display:none}.of-txtv p{margin:8px 0 2px}
.of-dt{border:1px solid #d9d9d9;border-radius:10px;margin:8px 0;background:#fff}.of-dt>summary{cursor:pointer;padding:11px 12px;font-weight:700;list-style:none}.of-dt>summary::-webkit-details-marker{display:none}
.of-dt>summary::after{content:"▾";float:right}.of-dt[open]>summary::after{content:"▴"}.of-dt>div{padding:0 12px 10px}.of-sum{font-size:15px}
"""
CSS += r"""
/* Aeroporti stile mappa a tutto schermo */
#t-map.on{display:block!important;position:relative;margin:0;padding:0}
body:has(#t-map.on) .banner{display:none!important}
#t-map>.mapcard{isolation:isolate;position:relative;margin:0 -2px;padding:0!important;border-radius:0!important;height:var(--mh,calc(100dvh - 140px));overflow:hidden;box-shadow:none!important;background:transparent!important}
#t-map>.mapcard #map{position:absolute;inset:0;height:100%!important;min-height:0!important;max-height:none!important;border-radius:0!important;aspect-ratio:auto}
#t-map>.mapcard .viewbar{position:absolute;z-index:520;top:10px;left:10px;right:118px;margin:0;padding:0}
#t-map>.mapcard .viewbar label{display:none}
#t-map>.mapcard .viewbar select{width:100%;box-shadow:0 4px 14px rgba(0,0,0,.35)}
#t-map>.mapcard .optd{position:absolute;z-index:530;top:10px;right:10px;margin:0}
#t-map>.mapcard .optd>summary{box-shadow:0 4px 14px rgba(0,0,0,.35)}
#t-map>.mapcard .optd .opts{position:absolute;right:0;top:46px;width:min(310px,86vw);max-height:calc(var(--mh,500px) - 130px);overflow:auto;flex-direction:column;align-items:stretch;gap:10px;padding:12px;border-radius:14px;background:color-mix(in srgb,var(--b0,#10141c) 93%,transparent);-webkit-backdrop-filter:blur(14px);backdrop-filter:blur(14px);box-shadow:0 12px 30px rgba(0,0,0,.5);margin:0}
#t-map>.mapcard>.bar{position:absolute;z-index:510;left:10px;right:10px;bottom:calc(var(--shh,64px) + 10px);margin:0;padding:8px 12px;border-radius:14px;background:color-mix(in srgb,var(--b0,#10141c) 82%,transparent);-webkit-backdrop-filter:blur(12px);backdrop-filter:blur(12px);box-shadow:0 6px 18px rgba(0,0,0,.4)}
#t-map>.mapcard>#lg{position:absolute;z-index:505;top:56px;left:10px;max-width:70%;margin:0;padding:5px 9px;border-radius:10px;font-size:11px;background:color-mix(in srgb,var(--b0,#10141c) 78%,transparent)}
#t-map>.mapcard>.s:not(#lg):not(#st),#t-map>.mapcard>#apinfo{display:none!important}
#t-map>.mapcard>#st{position:absolute;z-index:505;top:100px;left:10px;max-width:70%;margin:0;font-size:11px;padding:4px 8px;border-radius:8px;background:color-mix(in srgb,var(--b0,#10141c) 70%,transparent)}
#t-map>.mapcard>#st:empty{display:none}
.dock{position:absolute;z-index:35;left:0;right:0;bottom:0;background:color-mix(in srgb,var(--b0,#10141c) 94%,transparent);-webkit-backdrop-filter:blur(16px);backdrop-filter:blur(16px);border-radius:18px 18px 0 0;box-shadow:0 -8px 26px rgba(0,0,0,.45);max-width:760px;margin:0 auto}
.dk-h{display:flex;align-items:center;gap:10px;width:100%;padding:11px 14px;border:0;background:none;color:inherit;font:inherit;text-align:left;cursor:pointer}
.dk-j{flex:none;padding:5px 11px;border-radius:999px;font-weight:800;font-size:14px;color:#fff;background:#2e9e4f}.dk-j.c1{background:#e0b400;color:#222}.dk-j.c2{background:#f29a3c;color:#222}.dk-j.c3{background:#d4001a}
.dk-w{flex:1;min-width:0;font-size:13px;line-height:1.25;overflow:hidden;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical}
.dk-a{flex:none;font-weight:800;font-size:13px;opacity:.85}.dk-r{flex:none;transition:transform .2s}.dock.open .dk-r{transform:rotate(180deg)}
.dk-b{display:none;max-height:min(46dvh,420px);overflow:auto;padding:0 8px 10px}.dock.open .dk-b{display:block}
.dk-b>.card{margin:8px 0}
.prb .leaflet-popup-content{margin:10px 12px;font-size:13px}.prt{border-collapse:collapse;margin:6px 0;width:100%}.prt td{padding:2px 6px 2px 0;vertical-align:top}.prt td:first-child{opacity:.7}
@media (max-width:899px){#t-map:has(.dock.open)>.mapcard>.bar{display:none}}
@media (min-width:900px){
.dock{left:12px;right:auto;width:420px;bottom:12px;border-radius:18px;margin:0}
#t-map>.mapcard>.bar{left:452px;right:12px;bottom:12px}
#t-map>.mapcard .viewbar{right:auto;width:300px}
}
"""
CSS += r"""
.dk-tabs{display:flex;gap:8px;padding:0 12px 10px}.dk-t{flex:1;padding:8px;border-radius:12px;border:1.5px solid rgba(255,255,255,.28);background:transparent;color:inherit;font:inherit;font-weight:700;font-size:13px;cursor:pointer}.dk-t.on{background:#c8102e;border-color:#c8102e;color:#fff}
.dk-p[hidden]{display:none}.dock[data-p="t"] .dk-b{max-height:min(52dvh,560px)}

.pbr{display:flex;flex-wrap:wrap;gap:4px;margin:4px 0 6px}.pbh{min-width:28px;text-align:center;padding:3px 4px;border-radius:7px;font-size:12px;font-weight:800;color:#fff;background:#2e9e4f}.pbh.c1{background:#e0b400;color:#222}.pbh.c2{background:#f29a3c;color:#222}.pbh.c3{background:#d4001a}
.pbtn{margin-top:4px;padding:7px 10px;border-radius:10px;border:0;background:#c8102e;color:#fff;font-weight:700;font-size:12px;cursor:pointer}
@media (min-width:900px){.dock[data-p="t"]{width:460px}.dock[data-p="t"] .dk-b{max-height:calc(100dvh - 300px)}}
"""
CSS += r"""
#t-map>.mapcard .viewbar{right:auto;width:min(210px,56vw)}
#t-map>.mapcard .viewbar select{font-size:13px;padding:6px 8px}
#t-map>.mapcard .optd>summary{padding:6px 12px;font-size:13px}
#t-map .leaflet-control-zoom{display:none}
@media (min-width:900px){#t-map .leaflet-control-zoom{display:block}#t-map .leaflet-top.leaflet-left{left:auto;right:10px;top:60px}#t-map>.mapcard .viewbar{width:230px}}
.optd .opts #lg,.optd .opts #st{position:static!important;max-width:none!important;background:none!important;padding:0!important;font-size:12px}
"""
CSS += r"""
#t-map>.mapcard>.bar{flex-wrap:nowrap!important;gap:8px;padding:6px 10px!important}#t-map>.mapcard>.bar.rv{gap:0!important;padding:0!important;background:#2f2f31!important;-webkit-backdrop-filter:none;backdrop-filter:none}#t-map>.mapcard>.bar.rv .btn,.bar.rv button#pl{padding:0!important;background:transparent!important;color:#fff!important;border:0!important;box-shadow:none!important;-webkit-text-fill-color:#fff}
#t-map>.mapcard>.bar .btn{padding:6px 10px;min-width:0}
#t-map>.mapcard>.bar input[type=range]{flex:1;min-width:0}
#t-map>.mapcard>.bar #tl{flex:none;font-size:10.5px;white-space:normal;line-height:1.15;max-width:44%;text-align:right}
"""
CSS += r"""
html:has(#t-map.on),body:has(#t-map.on){overflow:hidden!important;height:100dvh}
.prb .leaflet-popup-content-wrapper{background:#fff;color:#1b1f27}.prb .leaflet-popup-content{margin:10px 12px;color:#1b1f27}.prb .s,.prb .mut{color:#4a5160!important;opacity:1!important}
.prh{font-size:13px;margin-bottom:6px}.pvw{display:flex;gap:6px;margin:4px 0 8px}.pvb{flex:1;padding:6px;border-radius:9px;border:1.5px solid #c8102e;background:#fff;color:#8a1020;font-weight:700;font-size:12px;cursor:pointer}.pvb.on{background:#c8102e;color:#fff}
.pv{font-size:13px;line-height:1.45}.pv[hidden]{display:none}
.pbks{display:grid;grid-template-columns:1fr 1fr;gap:5px}.pbk{border-radius:9px;padding:5px 8px;background:#e6f4ea;border-left:5px solid #2e9e4f;color:#1b1f27}.pbk small{display:block;font-size:10px;text-transform:uppercase;opacity:.7;letter-spacing:.3px}.pbk b{font-size:14px}
.pbk.c1{background:#fff6d6;border-color:#e0b400}.pbk.c2{background:#ffe9d2;border-color:#f29a3c}.pbk.c3{background:#fde0e0;border-color:#d4001a}
.pbac{display:flex;flex-wrap:wrap;gap:5px;margin:6px 0}.pbtn.alt{background:#555}
.nvp{width:16px;height:16px}.nvp i{display:block;width:11px;height:11px;margin:2px;background:#ff9f1c;border:2px solid #fff;transform:rotate(45deg);box-shadow:0 0 4px rgba(0,0,0,.6)}
.leaflet-tooltip.nvl{background:rgba(20,12,4,.78);color:#ffd9a0;border:0;font-weight:700;font-size:11px;padding:1px 6px}
.leaflet-container.far .leaflet-tooltip.nvl{display:none}
.nvw{width:100%;margin-top:6px}.nwc{display:inline-block;margin:2px 4px 2px 0;padding:4px 9px;border-radius:999px;background:#ff9f1c;color:#222;font-size:12px;font-weight:700;cursor:pointer}.nwc.d{background:#c8102e;color:#fff}.nwc.c{background:transparent;border:1px solid currentColor;color:inherit}
.dk-back{margin:6px 0;padding:8px 12px;border-radius:10px;border:0;background:#c8102e;color:#fff;font-weight:700;font-size:13px;cursor:pointer}
"""
CSS += r"""
.hnote{font-weight:800;font-size:10.5px;letter-spacing:.2px;color:#fff;opacity:.95;margin-top:1px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:62vw}
.gate-c .limits{margin:10px 0;padding:10px 12px;border:2px solid #c8102e;border-radius:12px;color:#8a1020;font-weight:600;font-size:13px;line-height:1.4}
"""
CSS += r"""
.ut-ban{margin:8px 0;padding:8px 10px;border-radius:10px;border:2px solid #c8102e;color:#8a1020;font-weight:700;font-size:12.5px;background:rgba(200,16,46,.07)}
.ut-nav,.ut-cats,.ut-seg{display:flex;flex-wrap:wrap;gap:6px;margin:10px 0}
.ut-nav button,.ut-cats button,.ut-seg button{padding:8px 12px;border-radius:999px;border:1.5px solid #c8102e;background:transparent;color:inherit;font-weight:700;font-size:13px;cursor:pointer}
.ut-nav button.on,.ut-cats button.on,.ut-seg button.on{background:#c8102e;color:#fff}
.ut-p[hidden]{display:none}.ut-lbl{font-size:12px;font-weight:700;text-transform:uppercase;letter-spacing:.4px;margin:12px 0 4px;opacity:.75}
.ut-row{display:flex;gap:8px;align-items:center}.ut-row input,.ut-row select,.ut-grid input{flex:1;min-width:0;padding:10px;border-radius:10px;border:1.5px solid rgba(128,128,128,.5);background:transparent;color:inherit;font-size:16px;font-weight:600}
.ut-btn{padding:10px 14px;border-radius:10px;border:0;background:#c8102e;color:#fff;font-weight:700;font-size:14px;cursor:pointer}
.ut-out,.ut-cs{display:grid;grid-template-columns:repeat(auto-fill,minmax(130px,1fr));gap:8px;margin:10px 0}
.ut-c{border-radius:12px;padding:8px 10px;background:rgba(128,128,128,.14);border-left:5px solid #2e9e4f}.ut-c small{display:block;font-size:11px;opacity:.75;text-transform:uppercase;letter-spacing:.3px}.ut-c b{display:block;font-size:17px}
.ut-c.c1{border-color:#e6c200;background:rgba(230,194,0,.22)}.ut-bar i.c1{background:#e6c200}.ut-c.c2{border-color:#f29a3c;background:rgba(242,154,60,.18)}.ut-c.c3{border-color:#d4001a;background:rgba(212,0,26,.18)}
.ut-bar{height:12px;border-radius:8px;background:rgba(128,128,128,.25);overflow:hidden;margin:10px 0}.ut-bar i{display:block;height:100%;background:#2e9e4f}.ut-bar i.c2{background:#f29a3c}.ut-bar i.c3{background:#d4001a}
.ut-grid{display:grid;grid-template-columns:1fr 1fr;gap:8px}.ut-grid label{display:flex;flex-direction:column;gap:3px;font-size:12px;font-weight:700}
.ut-rw{margin:10px 0}.ut-rw>b{display:block;font-size:15px;margin-bottom:4px}.ut-log{margin:8px 0}
"""
CSS += r"""
.ch-v{overflow:auto;max-height:calc(100dvh - 260px);border:1px solid rgba(128,128,128,.4);border-radius:10px;touch-action:pan-x pan-y pinch-zoom;-webkit-overflow-scrolling:touch;background:#fff}
.ch-v img{display:block;max-width:none;height:auto}.ut-lnk{align-self:center;font-weight:700;font-size:13px;color:#c8102e}
"""
MAP_HTML = """<link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.css" integrity="sha256-p4NxAoJBhIIN+hmNHrzRCf9tD/miZyoHS5obTRR9BMY=" crossorigin="anonymous">
<div class="card mapcard">
<div class="viewbar"><label for="ap"><span class="it">Vista</span><span class="en">View</span></label><select id="ap"><option value="" data-it="LIRU · 100 NM" data-en="LIRU · 100 NM">LIRU · 100 NM</option><option value="IT" data-it="Italia intera" data-en="Whole Italy">Italia intera</option>__APOPT__</select></div>
<div class="trsel" id="trsel"><button type="button" data-m="tg"><i>🛫</i><b>Touch and go</b></button><button type="button" data-m="cons"><i>🎯</i><b>Consolidation</b></button><button type="button" data-m="nav" class="on"><i>🧭</i><b>Navigation</b></button></div>
<button type="button" class="trgo" id="trgo">📋 <span class="it">Apri nel Briefing</span><span class="en">Open in Briefing</span></button>
<div id="map"></div>
<div class="swlf" id="swlf" hidden></div><div class="wlvb" id="wlvb" hidden></div>
<div class="mstrip" id="mstrip"></div>
<div class="bar rv"><button id="pl" class="btn">▶</button><div class="rvt" id="rvt"><div class="rvc"><div class="rvs" id="rvs"></div></div><i class="rvk" id="rvk"></i><span class="rvtip" id="rvtip"></span><input type="range" id="sl" min="0" max="0" value="0" aria-label="Orario"></div><b id="tl" data-info="trend">…</b></div>
<div class="s" id="lg"></div><div class="s" id="lg2"></div><div class="s" id="ti"></div>
<details class="optd"><summary><span class="it">☰ Livelli</span><span class="en">☰ Layers</span></summary><div class="bar opts"><div class="optg"><b><span class="it">Radar</span><span class="en">Radar</span></b><label class="opt" data-ic="⛈"><input type="checkbox" id="cr" checked> Radar</label><label class="opt" data-ic="⚡"><input type="checkbox" id="cgn" checked> <span class="it">Genesi Fenomeni</span><span class="en">Phenomena genesis</span></label></div><div class="optg"><b><span class="it">Ufficio meteo</span><span class="en">Weather office</span></b><label class="opt" data-ic="🌦" id="swl" style="display:none"><input type="checkbox" id="cw"> <span class="it">Sovrapposizione SWLL</span><span class="en">SWLL overlay</span></label><label class="opt" data-ic="⚠️"><input type="checkbox" id="csg"> <span class="it">SIGMET/AIRMET</span><span class="en">SIGMET/AIRMET</span></label><label class="opt" data-ic="🟩"><input type="checkbox" id="cgf"> <span class="it">GAFOR</span><span class="en">GAFOR</span></label></div><div class="optg"><b><span class="it">Pressione</span><span class="en">Pressure</span></b><label class="opt" data-ic="🗺️"><input type="checkbox" id="cpc"> <span class="it">Sovrapposizione Pressure Chart</span><span class="en">Pressure chart overlay</span></label></div><div hidden><label class="opt" data-ic="🔁"><input type="checkbox" id="czt"> <span class="it">Settori Touch And Go (0–12 NM)</span><span class="en">Touch And Go sectors (0–12 NM)</span></label><label class="opt" data-ic="🎯"><input type="checkbox" id="czc"> <span class="it">Settori Consolidation (12–25 NM)</span><span class="en">Consolidation sectors (12–25 NM)</span></label><label class="opt" data-ic="🧭"><input type="checkbox" id="czn"> <span class="it">Settori Navigation (25–100 NM)</span><span class="en">Navigation sectors (25–100 NM)</span></label></div><div class="optg"><b><span class="it">Punti</span><span class="en">Points</span></b><label class="opt" data-ic="📍"><input type="checkbox" id="ccp"> <span class="it">Punti Consolidation</span><span class="en">Consolidation points</span></label><label class="opt" data-ic="🛩"><input type="checkbox" id="cnp"> <span class="it">Punti Navigazione</span><span class="en">Navigation points</span></label></div><div class="optg"><b><span class="it">Mappa di base</span><span class="en">Base map</span></b><select id="cb"><option value="s" data-it="Mappa: satellite" data-en="Map: satellite">Mappa: satellite</option><option value="m" data-it="Mappa: cartina VFR" data-en="Map: VFR chart">Mappa: cartina VFR</option><option value="" data-it="Mappa: semplice" data-en="Map: simple">Mappa: semplice</option></select></div><div class="optg"><b><span class="it">Add</span><span class="en">Add</span></b><label class="opt" data-ic="💨"><input type="checkbox" id="cwd" checked> <span class="it">Vento (10 m) e colori</span><span class="en">Wind (10 m) and colours</span></label><div class="wlvp" id="wlvp"></div><label class="opt" data-ic="🌀"><input type="checkbox" id="cisb" checked> <span class="it">Isobare</span><span class="en">Isobars</span></label><label class="opt" data-ic="🛩️"><input type="checkbox" id="cas"> <span class="it">Spazi aerei</span><span class="en">Airspaces</span></label></div><div class="optg"><b><span class="it">Nuvole satellite</span><span class="en">Satellite clouds</span></b><select id="cs"><option value="" data-it="Nuvole · no" data-en="Clouds · none">Nuvole · no</option><option value="ir" data-it="Nuvole · infrarosso" data-en="Clouds · infrared">Nuvole · infrarosso</option><option value="geocolour" data-it="Nuvole · colori" data-en="Clouds · colour">Nuvole · colori</option></select>
</div><div class="optg"><b><span class="it">Animazione</span><span class="en">Animation</span></b><label class="opt" data-ic="▶"><input type="checkbox" id="an" checked> <span class="it">Animazioni</span><span class="en">Animations</span></label><select id="cv"><option value="1" data-it="Velocità: lenta" data-en="Speed: slow">Velocità: lenta</option><option value="2" data-it="media" data-en="medium">media</option><option value="3" data-it="veloce" data-en="fast">veloce</option></select></div></div></details>
<div class="s" id="st"></div><div id="apinfo" style="display:none"></div>
<div class="s">Radar: <a href="https://www.rainviewer.com/">Weather data by RainViewer</a> · <span class="it">Nuvole: dati EUMETSAT modificati · Sfondo: Natural Earth · Altri crediti e avvertenze nella scheda Info.</span><span class="en">Clouds: modified EUMETSAT data · Background: Natural Earth · More credits and warnings in the Info tab.</span></div></div>
<script src="https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.js" integrity="sha256-20nQCchB9co0qIjJZRGuk2/Z9VM+kNiyxNV1lvTlZBo=" crossorigin="anonymous"></script>
<script>(function(){var D=__DATA__,C=D.c,$=function(i){return document.getElementById(i)},
dark=true,
K=dark?{land:"#1b2230",ln:"#9db1c6",ring:"#c3d0dd",lake:"#12324d",sea:"#0b1b2b",ar:"#f5f7fa"}:{land:"#f3f0e7",ln:"#5d6c7c",ring:"#40566b",lake:"#8fbfe4",sea:"#bcd8ee",ar:"#16202b"},
SC=["#43a047","#e6c200","#f08a24","#d32f2f"],
ll=function(l){return l.map(function(q){return [q[1],q[0]]})},
esc=function(t){return String(t).replace(/&/g,"&amp;").replace(/</g,"&lt;")},
IT=[[35.3,6.5],[47.2,19]],FT=(D.cl&&D.cl.t&&D.cl.t.length)?D.cl.t:D.ft;
var map=L.map("map",{zoomSnap:.25,attributionControl:false});window.__map=map;
var TXT=[["PREVISIONE · entro le ","FORECAST · by "],["Radar non disponibile","Radar unavailable"],[" immagini, "," images, "],[" immagini"," images"],["tile non caricati","tiles failed to load"],
[" · previsione non disponibile"," · forecast unavailable"],[" · Previsione: "," · Forecast: "],[" ore"," h"],["(griglia)","(grid)"],["(solo punti)","(points only)"],[" · errore: "," · error: "],
["Analisi attorno a ","Analysing around "],["Previsione attorno a ","Forecast around "],[": griglia ",": grid "],[" non disponibile ("," unavailable ("],["analisi in corso…","analysis in progress…"],
["(METAR e TAF ufficiali)","(official METAR and TAF)"],["nessun METAR ufficiale ricevuto","no official METAR received"],["nessun TAF ufficiale ricevuto","no official TAF received"],["nessuna immagine","no images"],["TENDENZA · ","TREND · "],[" · Tendenza: "," · Trend: "],[" fotogrammi"," frames"]],
tx=function(s){if(window.LANG==="it")return s;TXT.forEach(function(p){s=s.split(p[0]).join(p[1])});return s},
tr2=function(a,b){return (window.LANG==="it"?a:(window.LANG==="en"?b:((window.DJ&&DJ[window.LANG]&&DJ[window.LANG][b])||b)))},ST="";
function setSt(t){ST=t;$("st").textContent=tx(ST)}function addSt(t){ST+=t;$("st").textContent=tx(ST)}
function setSelects(){document.querySelectorAll("#t-map option[data-it]").forEach(function(o){o.textContent=window.LANG==="it"?o.dataset.it:((window.LANG!=="en"&&window.DJ&&DJ[window.LANG]&&DJ[window.LANG][o.dataset.en])||o.dataset.en)})}
setSelects();
window.__applyLang=function(){setSelects();var q9=document.getElementById("tl-t");if(q9){var cv9=q9.value;q9.dataset.i="";tlInit();q9.value=cv9}try{fillTimes()}catch(e){}try{bhRun()}catch(e){}legend();if(window.__brLang)window.__brLang();$("st").textContent=tx(ST);if(fr.length)show(ix);var v=$("ap").value;if(v&&v!=="IT")fillAp(v)};
map.fitBounds(L.latLng(C).toBounds(380000));$("map").style.background=K.land;
["land","orog","base","sat","swll","rad","real"].forEach(function(n,i){map.createPane(n).style.zIndex=[205,207,210,250,255,260,212][i]});
var LC=D.geo.coast.map(function(l){return L.polyline(ll(l),{color:K.ln,weight:1.3,opacity:.9,interactive:false}).addTo(map)});
D.geo.lakes.forEach(function(r){L.polygon(ll(r),{pane:"base",stroke:false,fillColor:K.lake,fillOpacity:1,interactive:false}).addTo(map)});
fetch("italia2.json").then(function(r){if(!r.ok)throw 0;return r.json()}).then(function(j){var d=j.data;
L.polygon([[[35.3,6],[47.3,6],[47.3,19],[35.3,19]]].concat(d.land.map(ll)),{pane:"land",stroke:false,fillColor:K.sea,fillOpacity:1,interactive:false}).addTo(map);
d.lakes.forEach(function(r){L.polygon(ll(r),{pane:"base",stroke:false,fillColor:K.lake,fillOpacity:1,interactive:false}).addTo(map)});
d.coast.forEach(function(l){L.polyline(ll(l),{color:K.ln,weight:1.2,opacity:.9,interactive:false}).addTo(map)});
d.borders.forEach(function(l){L.polyline(ll(l),{color:K.ln,weight:1,opacity:.5,dashArray:"4 3",interactive:false}).addTo(map)});
LC.forEach(function(l){map.removeLayer(l)})}).catch(function(){});
[12,25,50,100].forEach(function(r){L.circle(C,{radius:r*1852,color:K.ring,weight:1,opacity:.55,dashArray:"2 6",fill:false,interactive:false}).addTo(map);
L.marker([C[0]+r/60,C[1]],{interactive:false,icon:L.divIcon({className:"rl",iconSize:[0,0],html:"<div>"+r+" NM</div>"})}).addTo(map)});
function pickAp(code){if(NSEL){navTog(code);return}if(BRK)return;var s=$("ap");if(!s)return;if(code==="LIRU")s.value="";else if([].some.call(s.options,function(o){return o.value===code}))s.value=code;else return;s.onchange()}
map.createPane("zsp").style.zIndex=300;map.createPane("aph").style.zIndex=430;map.createPane("aph2").style.zIndex=650;L.circleMarker(C,{pane:"aph2",radius:16,stroke:false,fillOpacity:0,bubblingMouseEvents:false}).on("click",function(){apPop("LIRU",C)}).addTo(map);D.a.forEach(function(a){if(!a[3])L.circleMarker([a[1],a[2]],{pane:"aph",radius:14,stroke:false,fillOpacity:0,bubblingMouseEvents:false}).on("click",function(){apPop(a[0],[a[1],a[2]])}).addTo(map);L.circleMarker([a[1],a[2]],{radius:3.5,color:K.ar,weight:1,fillColor:K.land,fillOpacity:1,interactive:false}).addTo(map)
.bindTooltip(a[0],{permanent:true,direction:"bottom",offset:[0,4],className:a[3]?"loc":""})});
L.marker(C,{interactive:false,icon:L.divIcon({className:"liru",iconSize:[0,0],html:'<div class="ping"></div><div class="lm"></div><div class="ll">LIRU</div>'})}).addTo(map);
var AIRG=L.layerGroup();fetch("airspace.json").then(function(r){if(!r.ok)throw 0;return r.json()}).then(function(j){AIRD=j.data||[];var AC={4:"#ff5a8a",13:"#ff5a8a",7:"#4da3ff",26:"#4da3ff",1:"#ff3b30",2:"#ff3b30",3:"#ff3b30"};
var casB=document.getElementById("cas");if(casB)casB.onchange=function(){if(casB.checked)AIRG.addTo(map);else map.removeLayer(AIRG)};if(casB&&casB.checked)AIRG.addTo(map);
AIRD.forEach(function(a){a.r.forEach(function(r){L.polygon(ll(r),{color:AC[a.t]||"#a9aeb6",weight:1,opacity:.38,dashArray:"4 4",fill:false,interactive:false}).addTo(AIRG)})})}).catch(function(){});
var SW={},SL={},CWD={},TG=false,TGD=null,TWD={},SECV=true,ZW={},ZL={},ZON={tg:false,co:false,nv:true};
window.__openSec=function(k){openSec(k)};function openSec(k){if(window.__dockOpen)window.__dockOpen("s");var id="sp-"+k;document.querySelectorAll(".sp").forEach(function(p){p.hidden=p.id!=id});
var e=document.getElementById(id);if(e)e.scrollIntoView({behavior:"smooth",block:"start"});Object.keys(ZW).forEach(function(x){if(ZON[D.zs[x].z])ZW[x].setStyle({weight:x==k?3.5:1.6})})}
Object.keys(D.sec).forEach(function(k){var s=D.sec[k];SW[k]=L.polygon(s.poly,{color:K.ring,weight:1,opacity:0,fillColor:"#888",fillOpacity:0,interactive:false}).addTo(map);
SL[k]=L.marker(s.lab,{interactive:false,icon:L.divIcon({className:"sl",iconSize:[0,0],html:""})}).addTo(map)});
map.on("click",function(e){if(window.SECTAP===false||APM||BRK)return;var tg0=e.originalEvent&&e.originalEvent.target;if(tg0&&tg0.closest&&tg0.closest(".leaflet-interactive,.leaflet-marker-icon,.leaflet-tooltip"))return;var y=e.latlng.lat,x=e.latlng.lng,hit=null,Z=D.zs||{};function inside(P){var ins=false;for(var i=0,j=P.length-1;i<P.length;j=i++){if((P[i][0]>y)!==(P[j][0]>y)&&x<(P[j][1]-P[i][1])*(y-P[i][0])/(P[j][0]-P[i][0])+P[i][1])ins=!ins}return ins}
Object.keys(Z).forEach(function(k){if(!hit&&ZON[Z[k].z]&&inside(Z[k].poly))hit=k});Object.keys(Z).forEach(function(k){if(!hit&&inside(Z[k].poly))hit=k});if(hit)openSec(hit)});
Object.keys(D.zs||{}).forEach(function(k){var s=D.zs[k];ZW[k]=L.polygon(s.poly,{pane:"zsp",color:K.ring,weight:1,opacity:0,fillColor:"#888",fillOpacity:0,bubblingMouseEvents:false,interactive:false}).addTo(map);ZW[k].on("click",function(){if(window.SECTAP!==false)openSec(k)});
ZL[k]=L.marker(s.lab,{interactive:false,icon:L.divIcon({className:"sl",iconSize:[0,0],html:""})}).addTo(map)});
function zsecs(F,h){Object.keys(D.zs||{}).forEach(function(k){if(!window.SECVIS){ZW[k].setStyle({fillOpacity:0,opacity:0});ZL[k].setIcon(L.divIcon({className:"sl",iconSize:[0,0],html:""}));return}var s=D.zs[k],c=null,t=null,on=ZON[s.z]&&!TG&&!CONS;
if(!on){ZW[k].setStyle({fillOpacity:0,opacity:0});ZL[k].setIcon(L.divIcon({className:"sl",iconSize:[0,0],html:""}));return}
if(!(F&&D.tr&&h>=FT.length)){var j=F?s.t.indexOf(FT[h]):0;if(j<0)j=Math.min(h,s.t.length-1);c=s.k[j];t=s.c[j]}
ZW[k].setStyle({fillColor:c==null?"#888":SC[c],fillOpacity:c==null?0:.07,color:c==null?"#b8c7d9":SC[c],opacity:c==null?0:.9,weight:c==null?1:2});
ZL[k].setIcon(t&&s.z==="nv"?pillIcon(s.s,c,t,null):L.divIcon({className:"sl",iconSize:[0,0],html:""}))})}
var DIMS={S:1,SW:1,W:1};
function secs(F,h){zsecs(F,h);Object.keys(D.sec).forEach(function(k){var s=D.sec[k],c,t,ag=null;if(!TG||!window.SECVIS){SW[k].setStyle({fillOpacity:0,opacity:0});SL[k].setIcon(L.divIcon({className:"sl",iconSize:[0,0],html:""}));return}
if(TG&&TGD&&TWD[k]){var jt=F?TGD.t.indexOf(FT[h]):0;if(jt<0)jt=0;var TRq=F&&h>=FT.length,xt=TRq?{l:0,s:[""]}:((TGD.s[k]||[])[jt]||{l:0,s:["OK"]}),ql=xt.l;SW[k].setStyle({fillOpacity:0,opacity:0});SL[k].setIcon(L.divIcon({className:"sl",iconSize:[0,0],html:""}));
TWD[k].w.setStyle({fillColor:SC[ql],color:SC[ql],fillOpacity:DIMS[k]?(ql?.1:.02):(ql?.3:.06),opacity:DIMS[k]?.4:(ql?.95:.5),weight:ql?2:1});TWD[k].l.setIcon(pillIcon(k,ql,xt.s[0]==="OK"?"":xt.s[0],null));return}
if(CONS){SW[k].setStyle({fillOpacity:0,opacity:0});SL[k].setIcon(L.divIcon({className:"sl",iconSize:[0,0],html:""}));return}
if(F&&D.tr&&h>=FT.length){var e=(D.tr.rows[k]||[])[h-FT.length];t=e?e.c:null;c=t?cls(t):null;ag=e?e.ag:null}
else{var j=F?s.t.indexOf(FT[h]):0;if(j<0)j=Math.min(h,s.t.length-1);c=s.k[j];t=s.c[j]}
var dm=DIMS[k];SW[k].setStyle({fillColor:c==null?"#888":SC[c],fillOpacity:c==null?0:(dm?.1:.32),color:c==null?K.ring:SC[c],opacity:dm?.4:.9,weight:dm?1.1:1.8});SL[k].setIcon(pillIcon(k,c,t,ag))})}
var OROG=L.GridLayer.extend({createTile:function(c,done){var t=document.createElement("canvas");t.width=t.height=256;var im=new Image();im.crossOrigin="anonymous";
im.onload=function(){try{var x=t.getContext("2d");x.drawImage(im,0,0);var d=x.getImageData(0,0,256,256),p=d.data,H=new Float32Array(65536),i;
for(i=0;i<65536;i++)H[i]=p[4*i]*256+p[4*i+1]+p[4*i+2]/256-32768;
var lat=Math.atan(Math.sinh(Math.PI*(1-2*(c.y+.5)/Math.pow(2,c.z))))*180/Math.PI,mpp=156543.03*Math.cos(lat*Math.PI/180)/Math.pow(2,c.z),ex=2.2;
for(var yy=0;yy<256;yy++)for(var xx=0;xx<256;xx++){i=yy*256+xx;var h=H[i],o=4*i;if(h<=1){p[o+3]=0;continue}
var xa=xx>0?i-1:i,xb=xx<255?i+1:i,ya=yy>0?i-256:i,yb=yy<255?i+256:i,dx=(H[xb]-H[xa])/((xb-xa||1)*mpp)*ex,dy=(H[yb]-H[ya])/(((yb-ya)/256||1)*mpp)*ex,
sh=(.5*dx+.5*dy+.7071)/Math.sqrt(dx*dx+dy*dy+1)/.7071;
var e=Math.min(h,3200)/3200,r,g,b;if(e<.12){r=120;g=165;b=95}else if(e<.35){r=185;g=170;b=105}else if(e<.65){r=150;g=115;b=85}else{r=235;g=235;b=240}
var f=Math.max(.35,Math.min(1.35,sh));p[o]=Math.min(255,r*f);p[o+1]=Math.min(255,g*f);p[o+2]=Math.min(255,b*f);p[o+3]=170}
x.putImageData(d,0,0)}catch(e){}done(null,t)};im.onerror=function(){done(null,t)};
im.src="https://s3.amazonaws.com/elevation-tiles-prod/terrarium/"+c.z+"/"+c.x+"/"+c.y+".png";return t}});
var RLS={s:L.tileLayer("https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",{pane:"real",maxZoom:18,opacity:.55,attribution:"Esri"}),
m:L.imageOverlay("vfr_map.jpg",[[41,11],[43,14]],{pane:"real",opacity:.92,attribution:"ENAV ROMA VFR AREA ENR 6.3"})},RLC=null;
function setBase(v){if(RLC){map.removeLayer(RLC);RLC=null}if(RLS[v]){RLC=RLS[v].addTo(map)}}
$("cb").onchange=function(){WSK="";setBase(this.value);try{localStorage.setItem("base2",this.value)}catch(e){}};
(function(){var v="";try{var q=localStorage.getItem("base2");if(q!==null)v=q}catch(e){}$("cb").value=v;setBase($("cb").value)})();
(function(){var IC={cb:{s:"🛰",m:"🗺",_:"◻"},cs:{_:"🚫",ir:"🌡",geocolour:"🌍"},cv:{"1":"🐢","2":"🚶","3":"🐇"}};
function short(t){var p=t.split(/: | · /);return p[p.length-1]}
function mk(id){var sel=$(id);if(!sel||sel.dataset.tsel)return;sel.dataset.tsel=1;sel.classList.add("tsh");var box=document.createElement("div");box.className="tsel";sel.parentNode.insertBefore(box,sel.nextSibling);
function draw(){box.innerHTML="";[].forEach.call(sel.options,function(o){var b=document.createElement("button");b.type="button";b.className="opt-t"+(o.value===sel.value?" on":"");b.dataset.ic=(IC[id]||{})[o.value===""?"_":o.value]||"•";b.textContent=short(o.textContent);b.onclick=function(){sel.value=o.value;sel.dispatchEvent(new Event("change"));if(typeof sel.onchange==="function"&&0)sel.onchange();draw()};box.appendChild(b)})}
draw();sel.addEventListener("change",draw);document.querySelectorAll(".lang button").forEach(function(b){b.addEventListener("click",function(){setTimeout(draw,50)})})}
["cb","cs","cv"].forEach(mk)})();
var SWO=null,SWK="";window.__swlTh=function(){var pn=map.getPane("swll"),dk=window.__isDark?window.__isDark():false;pn.style.mixBlendMode=dk?"screen":"multiply";pn.style.filter=dk?"invert(1) hue-rotate(180deg)":""};window.__swlTh();
function swllUpd(T){var cfg=D.swll,box=$("swl");if(!cfg||!cfg.c||!cfg.c.length){return}box.style.display="";if(!$("cw").checked){if(SWO){map.removeLayer(SWO);SWO=null;SWK=""}return}
var best=null;cfg.c.forEach(function(q){var dd=Math.abs(q.v-T);if(dd<=3*3600&&(!best||dd<Math.abs(best.v-T)))best=q});
if(!best){if(SWO){map.removeLayer(SWO);SWO=null}SWK="";return}
var u=best.u;if(u===SWK)return;SWK=u;if(SWO){map.removeLayer(SWO);SWO=null}
var im=new Image();im.onload=function(){if(SWK!==u)return;SWO=L.imageOverlay(u,[[cfg.b[0],cfg.b[1]],[cfg.b[2],cfg.b[3]]],{pane:"swll",opacity:1,interactive:false}).addTo(map);var el=SWO.getElement();if(el&&cfg.k)el.style.clipPath="inset("+cfg.k[0]+"% "+cfg.k[1]+"% "+cfg.k[2]+"% "+cfg.k[3]+"%)"};im.onerror=function(){if(SWK===u)SWK=""};im.src=u}
$("cw").onchange=function(){SWK="";if(SWO){map.removeLayer(SWO);SWO=null}swllUpd(fr.length?fr[ix]:Date.now()/1000)};

map.on("zoomend",function(){map.getContainer().classList.toggle("far",map.getZoom()<7.5)});
var APR=L.layerGroup().addTo(map);
var setAnim=function(on){document.body.classList.toggle("noanim",!on)};
try{if(localStorage.getItem("an")==="0"){$("an").checked=false;setAnim(false)}}catch(e){}
$("an").onchange=function(){setAnim(this.checked);try{wnSync();wnStatic()}catch(e){}try{localStorage.setItem("an",this.checked?"1":"0")}catch(e){}};
var APM=null,APW={},AFG=[],AN=null,NG=9;
function destp(la,lo,b,r){var a=b*Math.PI/180;return [la+r*Math.cos(a)/60,lo+r*Math.sin(a)/(60*Math.cos(la*Math.PI/180))]}
function phIc(t){t=String(t||"");return /TS|CB|TCU/.test(t)?"⛈ ":/SH/.test(t)?"🌦 ":/RA|DZ/.test(t)?"🌧 ":/FG|BR/.test(t)?"🌫 ":/SN|SG|GR/.test(t)?"❄ ":/FZ|ICE/.test(t)?"🧊 ":""}
function pillIcon(k,c,t,ag){return L.divIcon({className:"sl",iconSize:[0,0],html:'<div class="pill k'+(c==null?"n":c)+'"><b>'+k+'</b>'+(t?'<span>'+phIc(t)+t+'</span>':'')+(t&&ag?'<small>'+ag[0]+'/'+ag[1]+'</small>':'')+'</div>'})}
function cls(c){var r=D.rk[c];return r>=9?3:r>=6?2:r>=3?1:0}
function inten(x){return x<2.5?"-":x<7.5?"":"+"}
function phen(P,S,wc,cape,t2){if(P==null&&wc==null)return null;P=P||0;var tsw=wc===95||wc===96||wc===99,
sh=tsw||[80,81,82,85,86].indexOf(wc)>=0||(S!=null&&P>0&&S/P>=.5);
if(!sh&&S==null&&cape!=null&&cape>=500&&P>=.3)sh=true;
if(t2!=null&&t2<=1&&P>=.1&&!tsw)return sh?"SHSN":(P<1?"-SN":P<3?"SN":"+SN");
if(tsw||(sh&&cape!=null&&cape>=500&&P>=.3)){if(wc===96||wc===99||((cape||0)>=1500&&P>=5))return "TSGR";return inten(P)+"TSRA"}
if(sh&&P>=.1)return inten(P)+"SHRA";if([51,53,55,56,57].indexOf(wc)>=0)return wc===51?"-DZ":"DZ";
if(P>=.1)return inten(P)+"RA";return null}
function hull(P){P=P.slice().sort(function(a,b){return a[0]-b[0]||a[1]-b[1]});if(P.length<3)return P;
var cr=function(o,a,b){return (a[0]-o[0])*(b[1]-o[1])-(a[1]-o[1])*(b[0]-o[0])},lo=[],up=[];
P.forEach(function(p){while(lo.length>=2&&cr(lo[lo.length-2],lo[lo.length-1],p)<=0)lo.pop();lo.push(p)});
P.slice().reverse().forEach(function(p){while(up.length>=2&&cr(up[up.length-2],up[up.length-1],p)<=0)up.pop();up.push(p)});
return lo.slice(0,-1).concat(up.slice(0,-1))}
function apCluster(a,pts,comp,row,dur,t,ti,HL,step,cs,k0,nT){var xs=comp.map(function(q){return pts[q].x}),ys=comp.map(function(q){return pts[q].y}),n=comp.length,L1=step,W1=step,i;
if(n>1){var mx=0,my=0;for(i=0;i<n;i++){mx+=xs[i];my+=ys[i]}mx/=n;my/=n;var sxx=0,syy=0,sxy=0;
for(i=0;i<n;i++){sxx+=(xs[i]-mx)*(xs[i]-mx);syy+=(ys[i]-my)*(ys[i]-my);sxy+=(xs[i]-mx)*(ys[i]-my)}
var th=.5*Math.atan2(2*sxy/n,sxx/n-syy/n),co=Math.cos(th),si=Math.sin(th),A=[],B=[];
for(i=0;i<n;i++){A.push((xs[i]-mx)*co+(ys[i]-my)*si);B.push(-(xs[i]-mx)*si+(ys[i]-my)*co)}
L1=Math.max.apply(null,A)-Math.min.apply(null,A)+step;W1=Math.max.apply(null,B)-Math.min.apply(null,B)+step;if(W1>L1){var tm_=L1;L1=W1;W1=tm_}}
var u=0,v=0,nw=0;comp.forEach(function(q){var h=HL[q],d=h.wind_direction_700hPa[ti],k=h.wind_speed_700hPa[ti];
if(d!=null&&k!=null){u+=k*Math.sin((d+180)*Math.PI/180);v+=k*Math.cos((d+180)*Math.PI/180);nw++}});
var m=null,vv=null;if(nw){vv=Math.round(Math.hypot(u,v)/nw);m=Math.round((Math.atan2(u,v)*180/Math.PI+360)%360)}
var r=step/2*1.15,cr=[];comp.forEach(function(q){for(var g=0;g<360;g+=45)cr.push([pts[q].x+r*Math.cos(g*Math.PI/180),pts[q].y+r*Math.sin(g*Math.PI/180)])});
var ll_=function(p){return [a.lat+p[1]/60,a.lon+p[0]/(60*cs)]},best=null,ds=0,op=0,sx=0,sy=0;
comp.forEach(function(q,j){if(best==null||D.rk[row[q]]>D.rk[best])best=row[q];ds+=dur[t][q];if(t+dur[t][q]>=nT)op=1;sx+=xs[j];sy+=ys[j]});
return {x:best,k:k0,p:hull(cr).map(ll_),c:ll_([sx/n,sy/n]),L:Math.round(L1),W:Math.round(W1),m:m,v:vv,n:n,d:Math.max(1,Math.round(ds/n)),o:op,lb:(D.rk[best]>=3||n>=3)?1:0}}
function apCompute(a,pts,HL){var nowS=new Date().toISOString().slice(0,16),T=HL[0].time,ti=[],t,c;
T.forEach(function(x,i){if(x>nowS&&ti.length<4)ti.push(i)});if(!ti.length)throw new Error("nessuna ora futura");
var n=pts.length,nT=ti.length,step=100/(NG-1),cs=Math.cos(a.lat*Math.PI/180),codes=[],dur=[],cl=[];
for(t=0;t<nT;t++){(function(tt){codes.push(pts.map(function(p,c1){if(Math.hypot(p.x,p.y)>53)return null;var h=HL[c1];
return phen(h.precipitation[ti[tt]],h.showers[ti[tt]],h.weather_code[ti[tt]],h.cape[ti[tt]],h.temperature_2m[ti[tt]])}))})(t);dur.push(pts.map(function(){return 0}))}
for(t=nT-1;t>=0;t--)for(c=0;c<n;c++)dur[t][c]=codes[t][c]?((t+1<nT?dur[t+1][c]:0)+1):0;
for(t=0;t<nT;t++){var seen={},hour=[];for(var c0=0;c0<n;c0++){if(!codes[t][c0]||seen[c0])continue;var k0=cls(codes[t][c0]),comp=[],st=[c0];seen[c0]=1;
while(st.length){var q=st.pop();comp.push(q);var j=Math.floor(q/NG),i=q%NG;for(var dj=-1;dj<=1;dj++)for(var di=-1;di<=1;di++){var jj=j+dj,ii=i+di,qq=jj*NG+ii;
if(jj>=0&&jj<NG&&ii>=0&&ii<NG&&!seen[qq]&&codes[t][qq]&&cls(codes[t][qq])==k0){seen[qq]=1;st.push(qq)}}}
hour.push(apCluster(a,pts,comp,codes[t],dur,t,ti[t],HL,step,cs,k0,nT))}cl.push(hour)}
var sec={};Object.keys(D.sb).forEach(function(k){sec[k]=[];for(var t2=0;t2<nT;t2++){var best=null;
pts.forEach(function(p,c2){var d=Math.hypot(p.x,p.y);if(codes[t2][c2]&&d>1&&d<=50){var df=(((Math.atan2(p.x,p.y)*180/Math.PI+360)%360)-D.sb[k]+540)%360-180;
if(Math.abs(df)<=22.5&&(best==null||D.rk[codes[t2][c2]]>D.rk[best]))best=codes[t2][c2]}});sec[k].push(best)}});
var pr=[];for(t=0;t<nT;t++)pr.push(pts.map(function(p,c1){var h=HL[c1];return Math.max(h.precipitation[ti[t]]||0,h.showers[ti[t]]||0)}));
return {t:ti.map(function(i){return T[i]}),cl:cl,sec:sec,pr:pr}}
function apFetch(a){var cs=Math.cos(a.lat*Math.PI/180),pts=[],ch=[],i,j,vars="precipitation,showers,weather_code,cape,temperature_2m,wind_speed_700hPa,wind_direction_700hPa";
for(j=0;j<NG;j++)for(i=0;i<NG;i++){var x=-50+100*i/(NG-1),y=-50+100*j/(NG-1);pts.push({x:x,y:y,lat:+(a.lat+y/60).toFixed(4),lon:+(a.lon+x/(60*cs)).toFixed(4)})}
for(i=0;i<pts.length;i+=45)ch.push(pts.slice(i,i+45));
return Promise.all(ch.map(function(c){return fetch("https://api.open-meteo.com/v1/forecast?latitude="+c.map(function(p){return p.lat}).join(",")+"&longitude="+c.map(function(p){return p.lon}).join(",")+"&hourly="+vars+"&models="+(D.gm||"icon_eu")+"&wind_speed_unit=kn&timezone=UTC&forecast_hours=7")
.then(function(r){if(!r.ok)throw new Error("Open-Meteo HTTP "+r.status);return r.json()})})).then(function(rs){var HL=[];rs.forEach(function(d){(Array.isArray(d)?d:[d]).forEach(function(x){HL.push(x.hourly)})});return apCompute(a,pts,HL)})}
function clearAp(){APR.clearLayers();Object.keys(APW).forEach(function(k){map.removeLayer(APW[k].w);map.removeLayer(APW[k].l)});APW={};
AFG.forEach(function(g){map.removeLayer(g)});AFG=[];AN=null;APM=null;Object.keys(SW).forEach(function(k){if(!map.hasLayer(SW[k])){SW[k].addTo(map);SL[k].addTo(map)}})}
function asecs(F,h){var TRF=F&&h>=FT.length;Object.keys(APW).forEach(function(k){if(!window.SECVIS){APW[k].w.setStyle({fillOpacity:0,opacity:0});APW[k].l.setIcon(L.divIcon({className:"sl",iconSize:[0,0],html:""}));return}var j=(AN&&F)?AN.t.indexOf(FT[h]):0;if(j<0)j=0;var c=(AN&&!TRF)?AN.sec[k][j]:null,q=c?cls(c):null;
APW[k].w.setStyle({fillColor:q==null?"#888":SC[q],fillOpacity:q==null?0:(DIMS[k]?.05:.14)});APW[k].l.setIcon(pillIcon(k,q,c))})}
var TL0=null,TLV=0,TLVO=0;
function tileH(lb,val,un,lvl,ic,sub,key){var bars="";for(var k=0;k<4;k++)bars+='<i class="'+(lvl!=null&&k<=lvl?"on":"")+'"></i>';
var cap=sub||(lvl!=null?lw(lvl):"n/d");return '<div class="tile c'+(lvl==null?"n":lvl)+'" data-info="'+key+'" data-ic="'+ic+'"><div class="tt"><span class="ti">'+ic+'</span><span class="tl">'+lb+'</span></div><div class="tv"><b>'+val+'</b> <span class="tu">'+un+'</span></div><div class="lvl">'+bars+'</div><div class="tc">'+cap+'</div></div>'}
var TLA="";
var NT=null;
fetch("notam.json").then(function(r){if(!r.ok)throw 0;return r.json()}).then(function(j){NT=j.data||null;ntShow(TLA)}).catch(function(){});
function ntShow(v){var c=document.getElementById("notam-card");if(!c)return;var ap=(v&&v!=="IT"&&D.ap[v])?v:"LIRU",L_=NT&&NT[ap];if(!NT){c.hidden=true;return}c.hidden=false;document.getElementById("nt-ap").textContent=ap;
var fd=function(x){return x?String(x).slice(0,16).replace("T"," ")+"Z":"?"};
document.getElementById("nt-b").innerHTML=L_&&L_.length?L_.map(function(n){return '<details class="nt"><summary><b>'+esc(n.n)+'</b> '+esc(n.d||n.t.slice(0,80))+' <span class="s">'+fd(n.s)+" → "+(n.p?"PERM":fd(n.e))+'</span></summary><pre>'+esc(n.t)+'</pre></details>'}).join(""):'<div class="s">'+tr2("Nessun NOTAM attivo ricevuto per questo aeroporto.","No active NOTAM received for this airport.")+'</div>'}

window.__apTiles=function(v,o){return apTiles(v,o)};window.__tla=function(){return TLA};
function pFog(T,Td,w,vis,hr,code){if(T==null||Td==null)return null;var sp=T-Td,p=sp<=.5?.75:sp<=1?.55:sp<=1.5?.35:sp<=2?.2:sp<=3?.08:.02;if(w!=null)p*=w<=3?1.2:w<=6?1:w<=10?.6:.25;if(vis!=null){if(vis<1000)p=Math.max(p,.9);else if(vis<5000)p=Math.min(.95,p*1.3)}
if(hr!=null)p*=(hr>=20||hr<=8)?1.15:(hr>=10&&hr<=15)?.6:1;if(code&&/RA|DZ|SH|TS/.test(code))p*=.6;return Math.floor(Math.min(.95,p)*20+.5)*5}
function pIce(T,Td,w,code,fl){var f=[3,30,60,85][fl],g=3,sp=(T==null||Td==null)?null:T-Td;if(T!=null){if(code&&/RA|DZ|SN/.test(code)&&T<=1)g=85;else if(T<=0&&sp!=null&&sp<=2)g=80;else if(T<=0&&sp!=null&&sp<=3.5)g=50;else if(T<=3&&sp!=null&&sp<=1.5&&(w==null||w<6))g=45;else if(T<=4&&sp!=null&&sp<=1)g=25}
return f==null?[g,"g"]:f>=g?[f,"f"]:[g,"g"]}
function pLvl(p){return p==null?null:p<20?0:p<40?1:p<60?2:3}
window.__tileOutlook=function(key,tgt){var body=tgt||document.getElementById("sh-b");if(!body)return;var KS={cape:1,wind:1,gust:1,frz:1,clouds:1,ice:1,turb:1,temp:1,carb:1,code:1,icep:1,fogp:1};if(!KS[key])return;
var ap=(TLA&&TLA!=="IT"&&D.ap[TLA])?TLA:"LIRU",a=ap==="LIRU"?{lat:C[0],lon:C[1]}:D.ap[ap],box=document.createElement("div");box.className="outl";box.innerHTML='<h4>'+tr2("Prospettiva oraria · ","Hourly outlook · ")+ap+'</h4><div class="s">'+tr2("Calcolo…","Computing…")+'</div>';body.appendChild(box);
var vr="cape,wind_speed_10m,wind_gusts_10m,temperature_2m,dew_point_2m,freezing_level_height,cloud_cover_low,cloud_cover_mid,cloud_cover_high,precipitation,showers,weather_code,visibility,temperature_925hPa,temperature_850hPa,relative_humidity_925hPa,relative_humidity_850hPa,wind_speed_925hPa,wind_speed_850hPa";
var PT=(ap==="LIRU"&&D.bp&&D.bp.length)?D.bp:[a];
function rq(m){return fetch("https://api.open-meteo.com/v1/forecast?latitude="+PT.map(function(p){return p.lat.toFixed(3)}).join(",")+"&longitude="+PT.map(function(p){return p.lon.toFixed(3)}).join(",")+"&hourly="+vr+"&models="+m+"&wind_speed_unit=kn&timezone=UTC&forecast_hours=30").then(function(r){if(!r.ok)throw new Error("HTTP "+r.status);return r.json()})}
rq(D.br.best||"icon_eu").catch(function(){return rq("icon_eu")}).then(function(d){var arr=Array.isArray(d)?d:[d],h=arr[0].hourly,R=Math.round,RK=["NIL","LGT","MOD","SEV"],S=[],S2=[];
for(var i=0;i<h.time.length;i++){var best=null,ctr=null;arr.forEach(function(dd,ix){var h=dd.hourly;var g=function(n){return h[n]?h[n][i]:null},cape=g("cape")||0,w=g("wind_speed_10m"),gu=g("wind_gusts_10m"),T=g("temperature_2m"),Td=g("dew_point_2m"),fz=g("freezing_level_height"),ft=fz==null?null:R(fz*3.281/100)*100,
code=phen(g("precipitation"),g("showers"),g("weather_code"),cape,T),m={lo:g("cloud_cover_low")||0,mi:g("cloud_cover_mid")||0,hi:g("cloud_cover_high")||0,cape:cape,code:code},ct=cloudTypes(m),
cl=Math.max.apply(null,ct.map(function(t){return {CB:3,TCU:2,CU:1,NS:1}[t]||0})),t9=g("temperature_925hPa"),t8=g("temperature_850hPa"),r9=g("relative_humidity_925hPa"),r8=g("relative_humidity_850hPa"),ice=0;
[[t9,r9],[t8,r8]].forEach(function(q){if(q[0]==null||q[1]==null)return;var l=(q[0]<=0&&q[0]>=-12&&q[1]>=85)?2:(q[0]<=2&&q[0]>=-20&&q[1]>=70)?1:0;if(q[0]<=0&&q[0]>=-12&&q[1]>=95)l=3;if(l>ice)ice=l});
var wm=Math.max(g("wind_speed_925hPa")||0,g("wind_speed_850hPa")||0),tb=Math.max(wm>=35?3:wm>=25?2:wm>=15?1:0,gu!=null&&gu>=35?3:gu!=null&&gu>=28?2:0),rh=(T==null||Td==null)?null:100-5*Math.max(T-Td,0),cb=0;
if(T!=null&&rh!=null&&T>=-5&&T<=28){cb=((code||rh>=95)&&T>=0&&T<=25)?3:(rh>=80&&T>=0&&T<=25)?2:rh>=60?1:0}
var sp=(T==null||Td==null)?null:T-Td,pi=pIce(T,Td,w,code,0),pf=pFog(T,Td,w,g("visibility"),+h.time[i].slice(11,13),code),o={icep:[pi[0]+"%",pLvl(pi[0])],fogp:[pf==null?"n/d":pf+"%",pLvl(pf)],cape:[R(cape),lv3(cape,300,1000,2000)],wind:[w==null?null:R(w),lv3(w,15,25,35)],gust:[gu==null?null:R(gu),lv3(gu,20,30,40)],frz:[ft,ft==null?null:ft<=3000?3:ft<=6000?2:ft<=9000?1:0],
clouds:[ct[0],cl],ice:[RK[ice],ice],turb:[RK[tb],tb],temp:[T==null?"n/d":R(T)+"/"+(Td==null?"n/d":R(Td)),sp==null?null:sp<=2?2:sp<=4?1:0],carb:[RK[cb],cb],code:[code||"NIL",codeLvl(code)]},x=o[key];if(ix===0)ctr=x;if(!best||(x[1]||0)>(best[1]||0))best=x});var x=best;
S.push({iso:h.time[i],t:h.time[i].slice(11,13),v:x[0],l:x[1]==null?0:x[1],n:(typeof x[0]==="number")?x[0]:null});S2.push({t:h.time[i].slice(11,13),v:ctr[0],l:ctr[1]==null?0:ctr[1]})}
var kp=[];S.forEach(function(x,i){if(isDay(Date.parse(x.iso+":00Z"))&&(!TSEL||x.iso>=TSEL))kp.push(i)});if(!kp.length)kp=S.map(function(x,i){return i});for(var q9=1;q9<kp.length;q9++){if(kp[q9]-kp[q9-1]>1){kp=kp.slice(0,q9);break}}kp=kp.slice(0,12);S=kp.map(function(i){return S[i]});S2=kp.map(function(i){return S2[i]});
var un={cape:" J/kg",wind:" kt",gust:" kt",frz:" ft"}[key]||"",html='<h4>'+tr2("Prospettiva oraria · ","Hourly outlook · ")+ap+(PT.length>1?tr2(" (suolo) e settori fino a 50 NM, blocco 0–2000 ft (valore peggiore)"," (surface) and sectors up to 50 NM, block 0–2000 ft (worst value)"):"")+'</h4><div class="ogrid">'+S.map(function(x){return '<div class="oc c'+x.l+'"><i>'+x.t+'Z</i><b>'+(x.v==null?"n/d":x.v)+'</b></div>'}).join("")+'</div>';
if(PT.length>1&&S2.some(function(x,i){return x.l!==S[i].l||x.v!==S[i].v}))html+='<div class="s" style="margin-top:8px"><b>'+tr2("Solo sull'aeroporto LIRU, al suolo (GND)","At LIRU airport only, surface (GND)")+'</b> '+tr2("(è il punto usato da METAR e TAF fittizi; i riquadri sopra includono anche i settori fino a 50 NM (blocco 0–2000 ft), quindi possono essere più severi):","(the point used by the model METAR and TAF; the boxes above also include sectors up to 50 NM (block 0–2000 ft), so they can be more severe):")+'</div><div class="ogrid">'+S2.map(function(x){return '<div class="oc c'+x.l+'"><i>'+x.t+'Z</i><b>'+(x.v==null?"n/d":x.v)+'</b></div>'}).join("")+'</div>';
var mx=Math.max.apply(null,S.map(function(x){return x.l})),f2=-1,l2=-1;S.forEach(function(x,i){if(x.l>=2){if(f2<0)f2=i;l2=i}});var av=function(a2,b2){var q=S.slice(a2,b2);return q.reduce(function(s2,x){return s2+x.l},0)/Math.max(1,q.length)},
tr=av(S.length-4,S.length)-av(0,4),txt=[];
if(mx===0)txt.push(tr2("Valori nei limiti per tutte le prossime 12 ore.","Values within limits for the whole next 12 hours."));
else{var pk=S.filter(function(x){return x.l===mx})[0];txt.push(tr2("Livello massimo: <b>"+lw(mx)+"</b> alle <b>"+pk.t+"Z</b> ("+pk.v+un+").","Highest level: <b>"+lw(mx)+"</b> at <b>"+pk.t+"Z</b> ("+pk.v+un+")."));
if(f2>=0)txt.push(tr2("Attenzione (livello alto o più) dalle <b>"+S[f2].t+"Z</b> alle <b>"+S[l2].t+"Z</b>.","Caution (high level or above) from <b>"+S[f2].t+"Z</b> to <b>"+S[l2].t+"Z</b>."));
var fo=S.filter(function(x){return x.l===0})[0];if(S[0].l>0&&fo)txt.push(tr2("Torna nei limiti dalle <b>"+fo.t+"Z</b>.","Back within limits from <b>"+fo.t+"Z</b>."))}
txt.push(tr==0?tr2("Tendenza: stabile.","Trend: steady."):tr>0?tr2("Tendenza: in peggioramento nelle ore successive.","Trend: worsening later on."):tr2("Tendenza: in miglioramento nelle ore successive.","Trend: improving later on."));
var nums=S.filter(function(x){return x.n!=null});if(nums.length>2&&key!=="frz"){var hi=nums.reduce(function(p,q){return q.n>p.n?q:p}),lo=nums.reduce(function(p,q){return q.n<p.n?q:p});txt.push(tr2("Massimo ","Max ")+hi.n+un+" ("+hi.t+"Z) · min "+lo.n+un+" ("+lo.t+"Z).")}
box.innerHTML=html+'<div class="s">'+txt.join(" ")+'</div><div class="s mut">'+tr2("Modello ","Model ")+esc(D.br.bestName||"")+tr2(" · ore UTC · stima.",". UTC hours · estimate.")+'</div>'}).catch(function(e){box.innerHTML='<h4>'+tr2("Prospettiva oraria","Hourly outlook")+'</h4><div class="s">'+tr2("Dati non disponibili: ","Data not available: ")+esc(e&&e.message||e)+'</div>'})};
function tlApInit(){var a=document.getElementById("tl-ap");if(!a||a.dataset.i)return;a.dataset.i=1;a.onchange=function(){var m=document.getElementById("ap");if(!m)return;m.value=this.value==="LIRU"?"":this.value;m.onchange()}}
function tlInit(){tlApInit();var s=document.getElementById("tl-t");if(!s||s.dataset.i)return;s.dataset.i=1;var d=new Date();d.setUTCMinutes(0,0,0);var o='<option value="">'+tr2("Adesso","Now")+'</option>';
for(var i=1;i<=12;i++){var t=new Date(d.getTime()+i*3600000).toISOString().slice(0,13)+":00";o+='<option value="'+t+'">'+t.slice(11,16)+"Z</option>"}s.innerHTML=o;s.onchange=function(){apTiles(TLA)}}
if(document.readyState==="loading")document.addEventListener("DOMContentLoaded",tlInit);else tlInit();
var TLOC=null;
window.__tilesFor=function(loc,t){TLOC=loc;var os=document.getElementById("of-tt");if(os){if(!Array.prototype.some.call(os.options,function(op){return op.value===t})){var op=document.createElement("option");op.value=t;op.textContent=t.slice(11,16)+"Z";os.appendChild(op)}os.value=t}apTiles(TLA,{tsel:t})};
function apTiles(v,o){if(!o)try{ephUpd((v&&v!=="IT"&&D.ap[v])?v:"LIRU")}catch(e){}var box=document.getElementById(o?"of-tiles":"aptiles-b"),hd=document.getElementById(o?"of-tl-h":"aptl"),st=document.getElementById(o?"of-ts":"aptiles-s"),ms=o?null:document.getElementById("aptiles-m");if(!box)return;tlInit();
if(v===undefined)v=TLA;TLA=v;var ap=(v&&v!=="IT"&&D.ap[v])?v:"LIRU",tsel=o?o.tsel:"";if(!o)ntShow(ap);
if(!TL0&&!o)TL0={b:box.innerHTML,h:hd.innerHTML,s:st.innerHTML,m:ms?ms.innerHTML:""};var my=o?++TLVO:++TLV,chk=function(){return my===(o?TLVO:TLV)};if(!o){var os=document.getElementById("of-tt");if(os&&os.value)setTimeout(function(){apTiles(v,{tsel:os.value})},50)}
if(ap==="LIRU"&&!tsel){box.innerHTML=TL0.b;hd.innerHTML=TL0.h;st.innerHTML=TL0.s;if(ms)ms.innerHTML=TL0.m;return}
var a=(o&&TLOC)?TLOC:(ap==="LIRU"?{lat:C[0],lon:C[1]}:D.ap[ap]),v=ap;hd.textContent=((o&&TLOC)?TLOC.n:ap)+(tsel?" · "+tsel.slice(11,16)+"Z":"");st.textContent=tr2("Calcolo dei riquadri…","Computing tiles…");if(ms)ms.innerHTML="";
var vr="cape,wind_speed_10m,wind_gusts_10m,temperature_2m,dew_point_2m,freezing_level_height,cloud_cover_low,cloud_cover_mid,cloud_cover_high,precipitation,showers,weather_code,visibility,temperature_925hPa,temperature_850hPa,relative_humidity_925hPa,relative_humidity_850hPa,wind_speed_925hPa,wind_speed_850hPa",mod=D.br.best||"icon_eu";
function rq(m){return fetch("https://api.open-meteo.com/v1/forecast?latitude="+a.lat+"&longitude="+a.lon+"&hourly="+vr+"&models="+m+"&wind_speed_unit=kn&timezone=UTC&forecast_hours=60").then(function(r){if(!r.ok)throw new Error("HTTP "+r.status);return r.json()})}
rq(mod).catch(function(){return rq("icon_eu")}).then(function(d){if(!chk())return;var h=d.hourly,ix=tsel?h.time.indexOf(tsel):0;if(ix<0){ix=tsel&&tsel>h.time[h.time.length-1]?h.time.length-1:0}var g=function(n){return h[n]?h[n][ix]:null},R=Math.round,
cape=g("cape")||0,w=g("wind_speed_10m"),gu=g("wind_gusts_10m"),T=g("temperature_2m"),Td=g("dew_point_2m"),fz=g("freezing_level_height"),ft=fz==null?null:R(fz*3.281/100)*100,
code=phen(g("precipitation"),g("showers"),g("weather_code"),cape,T),m={lo:g("cloud_cover_low")||0,mi:g("cloud_cover_mid")||0,hi:g("cloud_cover_high")||0,cape:cape,code:code},ct=cloudTypes(m),
cl=Math.max.apply(null,ct.map(function(t){return {CB:3,TCU:2,CU:1,NS:1}[t]||0})),
t9=g("temperature_925hPa"),t8=g("temperature_850hPa"),r9=g("relative_humidity_925hPa"),r8=g("relative_humidity_850hPa"),
ice=0;[[t9,r9],[t8,r8]].forEach(function(q){if(q[0]==null||q[1]==null)return;var l=(q[0]<=0&&q[0]>=-12&&q[1]>=85)?2:(q[0]<=2&&q[0]>=-20&&q[1]>=70)?1:0;if(q[0]<=0&&q[0]>=-12&&q[1]>=95)l=3;if(l>ice)ice=l});
var wm=Math.max(g("wind_speed_925hPa")||0,g("wind_speed_850hPa")||0),tb=Math.max(wm>=35?3:wm>=25?2:wm>=15?1:0,gu!=null&&gu>=35?3:gu!=null&&gu>=28?2:0),
rh=(T==null||Td==null)?null:100-5*Math.max(T-Td,0),cb=0;if(T!=null&&rh!=null&&T>=-5&&T<=28){cb=((code||rh>=95)&&T>=0&&T<=25)?3:(rh>=80&&T>=0&&T<=25)?2:rh>=60?1:0}
var sp=(T==null||Td==null)?null:T-Td,spl=sp==null?null:sp<=2?2:sp<=4?1:0,RK=["NIL","LGT","MOD","SEV"],est=tr2("stima semplificata","simplified estimate");
box.innerHTML=tileH(tr2("Fenomeno","Phenomenon"),code||"NIL","",codeLvl(code),"🌧️",code?tr2("previsto","forecast"):tr2("nessun fenomeno previsto","no phenomenon forecast"),"code")+tileH("CAPE",R(cape),"J/kg",lv3(cape,300,1000,2000),"⚡","","cape")+tileH(tr2("Vento","Wind"),w==null?"n/d":R(w),"kt",lv3(w,15,25,35),"💨","","wind")+tileH(tr2("Raffiche","Gusts"),gu==null?"n/d":R(gu),"kt",lv3(gu,20,30,40),"🌬️","","gust")
+tileH(tr2("Zero termico","Freezing level"),ft==null?"n/d":ft,"ft",ft==null?null:ft<=3000?3:ft<=6000?2:ft<=9000?1:0,"❄️","","frz")+tileH(tr2("Nubi (stima)","Clouds (est.)"),ct.join(" · "),"",cl,"☁️",tr2("bassa ","low ")+R(m.lo)+"% · "+tr2("media ","mid ")+R(m.mi)+"% · "+tr2("alta ","high ")+R(m.hi)+"%","clouds")
+tileH(tr2("Ghiaccio (stima)","Icing (est.)"),RK[ice],"",ice,"🧊",est,"ice")+tileH(tr2("Turbolenza (stima)","Turbulence (est.)"),RK[tb],"",tb,"🌀",est,"turb")
+tileH("Temp / Dew point",(T==null?"n/d":R(T))+"° / "+(Td==null?"n/d":R(Td))+"°","",spl,"🌡️",sp==null?"":tr2("spread ","spread ")+R(sp)+"°","temp")+tileH(tr2("Ghiaccio carburatore","Carb ice"),RK[cb],"",cb,"⚙️",est,"carb")
+(function(){var hr=+h.time[ix].slice(11,13),pf=pFog(T,Td,w,g("visibility"),hr,code),pi=pIce(T,Td,w,code,0);return tileH(tr2("Prob. ghiaccio velivolo","Aircraft icing prob."),pi[0]+"%","",pLvl(pi[0]),"🧊",pi[1]==="f"?tr2("in volo (quota, 0–5000 ft)","in flight (aloft, 0–5000 ft)"):tr2("a terra: brina o precipitazioni che gelano","on ground: frost or freezing precipitation"),"icep")+tileH(tr2("Prob. nebbia","Fog prob."),pf==null?"n/d":pf+"%","",pLvl(pf),"🌫️",sp==null?"":tr2("spread ","spread ")+R(sp)+"° · "+tr2("vento ","wind ")+(w==null?"n/d":R(w))+" kt","fogp")})()
+(function(){var mm=hourM(h,ix),f=tgf(mm),RW=[tr2("asciutta","dry"),tr2("umida/bagnata","damp/wet"),"",tr2("contaminata","contaminated")];
return tileH(tr2("Visibilità","Visibility"),f.vk==null?"n/d":(f.vk>=10?">10":f.vk.toFixed(1)),"km",f.vis,"👁️","","vis")+tileH(tr2("Condizioni pista (stima)","Runway condition (est.)"),f.rw===3?tr2("contaminata","contaminated"):f.rw===1?tr2("bagnata","wet"):f.rt.indexOf("damp")>=0||f.rt.indexOf("umida")>=0?tr2("umida","damp"):tr2("asciutta","dry"),"",f.rw,"🛬","","rwy")})();
var CALC=tr2("Calcolato dal modello "+esc(mod)+(tsel?" per le "+tsel.slice(11,16)+"Z":" (adesso)")+". Ghiaccio, turbolenza e carburatore sono stime semplificate.","Computed from model "+esc(mod)+(tsel?" for "+tsel.slice(11,16)+"Z":" (now)")+". Icing, turbulence and carb ice are simplified estimates."),ph=code||tr2("nessun fenomeno","no phenomenon"),rg=function(c){return c>=500?tr2("convettivo (instabilità di massa d'aria)","convective (air-mass instability)"):c>=200?tr2("convezione debole (CAPE massimo "+R(c)+" J/kg): fenomeni isolati non esclusi, contano anche vento e forzanti dinamiche","weak convection (maximum CAPE "+R(c)+" J/kg): isolated phenomena not excluded, wind and dynamic forcing also matter"):tr2("poco convettivo: contano soprattutto vento e forzanti dinamiche (fronti, rilievi)","weakly convective: wind and dynamic forcing (fronts, terrain) matter most")};
st.innerHTML=ph+" · "+tr2("Regime: ","Regime: ")+rg(cape)+"";
if(ap==="LIRU"&&tsel&&D.bp&&D.bp.length){fetch("https://api.open-meteo.com/v1/forecast?latitude="+D.bp.map(function(p){return p.lat.toFixed(3)}).join(",")+"&longitude="+D.bp.map(function(p){return p.lon.toFixed(3)}).join(",")+"&hourly=cape&models="+mod+"&wind_speed_unit=kn&timezone=UTC&forecast_hours=14").then(function(r){if(!r.ok)throw new Error("HTTP "+r.status);return r.json()}).then(function(dd){if(!chk())return;var arr=Array.isArray(dd)?dd:[dd],bi=-1,bc=-1,mc=cape;arr.forEach(function(x,k){var c=x.hourly&&x.hourly.cape?x.hourly.cape[x.hourly.time.indexOf(tsel)]:null;if(c!=null&&D.bp[k].s){if(c>mc)mc=c;if(c>bc){bc=c;bi=k}}});
var best=bi>=0&&bc>=300?'<br>'+tr2("Ambiente più favorevole alla convezione: ","Environment most favourable to convection: ")+"<b>"+D.bp[bi].s+" "+D.bp[bi].r+" NM</b> ("+lw(lv3(bc,300,1000,2000))+", CAPE "+R(bc)+" J/kg).":'<br>'+tr2("Nessun settore con ambiente convettivo significativo.","No sector with a significant convective environment.");
st.innerHTML=ph+" · "+tr2("Regime: ","Regime: ")+rg(mc)+best}).catch(function(){})}})
.catch(function(e){if(!chk())return;st.textContent=tr2("Dati non disponibili per questo aeroporto: ","Data not available for this airport: ")+(e&&e.message||e)})}
function fillAp(v){var a=D.ap[v]||{};$("apinfo").innerHTML="<b>"+v+"</b> "+tx("(METAR e TAF ufficiali)")+'<pre class="taf">'+esc(a.metar||tx("nessun METAR ufficiale ricevuto"))+String.fromCharCode(10,10)+esc(a.taf||tx("nessun TAF ufficiale ricevuto"))+"</pre>"}
$("ap").onchange=function(){var v=this.value,b=$("apinfo");b.style.display="none";clearAp();CONS=false;TG=false;apTiles(v);
if(v==="")map.fitBounds(L.latLng(C).toBounds(380000));else if(v==="IT")map.fitBounds(IT);
else{var a=D.ap[v]||{};APM=v;Object.keys(SW).forEach(function(k){map.removeLayer(SW[k]);map.removeLayer(SL[k])});
[25,50].forEach(function(r){L.circle([a.lat,a.lon],{radius:r*1852,color:"#4da3ff",weight:1.6,dashArray:"5 5",fill:false,interactive:false}).addTo(APR);
L.marker([a.lat+r/60,a.lon],{interactive:false,icon:L.divIcon({className:"rl",iconSize:[0,0],html:"<div>"+r+" NM</div>"})}).addTo(APR)});
L.circleMarker([a.lat,a.lon],{radius:6,color:"#4da3ff",weight:2,fillColor:"#fff",fillOpacity:1,interactive:false}).addTo(APR);
L.marker([a.lat,a.lon],{interactive:false,icon:L.divIcon({className:"liru",iconSize:[0,0],html:'<div class="ping" style="border-color:#4da3ff"></div>'})}).addTo(APR);
Object.keys(D.sb).forEach(function(k){var bb=D.sb[k],poly=[[a.lat,a.lon]];for(var i=0;i<11;i++)poly.push(destp(a.lat,a.lon,bb-22.5+4.5*i,50));
var w=L.polygon(poly,{color:"#4da3ff",weight:1,opacity:.5,fillColor:"#888",fillOpacity:0}).addTo(map),l=L.marker(destp(a.lat,a.lon,bb,33),{interactive:false,icon:pillIcon(k,null,"")}).addTo(map);APW[k]={w:w,l:l};
w.bindPopup(function(){if(!AN)return "<b>"+v+" · "+k+"</b><br>"+tx("analisi in corso…");return "<b>"+v+" · "+k+"</b><br>"+AN.t.map(function(t,i){return t.slice(11,13)+"Z "+(AN.sec[k][i]||"–")}).join("<br>")})});
map.fitBounds(L.latLng([a.lat,a.lon]).toBounds(190000));
fillAp(v);b.style.display="";
setSt("Analisi attorno a "+v+"…");
apFetch(a).then(function(an){if(APM!==v)return;AN=an;AFG=FT.map(function(t){var j=an.t.indexOf(t);return j<0?L.layerGroup([]):(function(){var g=mkCl(an.cl[j]);if(an.pr&&an.pr[j])g.addLayer(rasterOv(an.pr[j],NG,a.lat,a.lon));return g})()});
setSt("Previsione attorno a "+v+": griglia "+NG+"×"+NG);show(ix)}).catch(function(e){if(APM===v)setSt("Previsione attorno a "+v+" non disponibile ("+(e&&e.message||e)+")")})}
show(ix)};
var NAV=L.layerGroup().addTo(map),AIRD=[],MC=document.querySelector(".mapcard"),BRK=null,BRR=null,CONS=false,CONSK=["N","NE","E"],ML=document.createElement("div");
ML.className="mlab";map.getContainer().appendChild(ML);
function mlab(F,T2){ML.textContent=T2?tr2("Tendenza: voto di "+D.mi.n+" modelli (meno affidabile)","Trend: vote of "+D.mi.n+" models (less reliable)"):F?(tr2("Previsione: ","Forecast: ")+D.mi.name+(D.mi.n>1?" · "+tr2("voto di "+D.mi.n+" modelli","vote of "+D.mi.n+" models"):"")):"Radar: RainViewer"}
mlab(false);
var LBL=[["Basso","Low"],["Moderato","Moderate"],["Alto","High"],["Molto alto","Very high"]];
function lw(l){return l==null?"n/d":tr2(LBL[l][0],LBL[l][1])}
function lv3(v,a,b,c){return v==null?null:v<a?0:v<b?1:v<c?2:3}
function codeLvl(c){var r=c?D.rk[c]:0;return r>=9?3:r>=6?2:r>=1?1:0}
function cloudTypes(m){var lo=m.lo||0,mi=m.mi||0,hi=m.hi||0,cape=m.cape||0,code=m.code,t=[];
if(code&&code.indexOf("TS")>=0)t.push("CB");else if(code&&code.indexOf("SH")>=0)t.push(cape>=800?"TCU":"CU");else if(code&&/RA|DZ|SN/.test(code))t.push("NS");
else if(lo>=10)t.push(lo>=80&&cape<100?"ST":cape>=400?"CU":"SC");
if(mi>=10)t.push(mi>=80||(code&&mi>=60)?"AS":"AC");if(hi>=10)t.push(hi>=70?"CS":"CI");return t.length?t:["SKC"]}
function tgf(m){var T=m.tmin!=null?m.tmin:m.temp,sp=m.spr,w=m.wind||0,vk=m.vis==null?null:m.vis/1000,code=m.code||"",pr=m.precip||0,pp=m.pprev||0,
vis=vk==null?0:vk<1.5?3:vk<3?2:vk<5?1:0,
fog=(code.indexOf("FG")>=0||(vk!=null&&vk<1))?3:(sp!=null&&sp<=0.5&&w<=5)?2:(sp!=null&&sp<=1.5&&w<=6)?1:0,
ice=(T==null||T>=3)?0:((T<=0&&(pr>0||(sp!=null&&sp<=2)))?2:1),
sn=/SN|GR|FZ/.test(code),rw=(sn||(T!=null&&T<=0&&pr>0))?3:pr>=0.5?1:0,
rt=rw===3?tr2("contaminata (neve/ghiaccio)","contaminated (snow/ice)"):rw===1?tr2("bagnata (wet)","wet"):(pr>0||pp>0||(sp!=null&&sp<=1.5))?tr2("umida (damp): ok","damp: ok"):tr2("asciutta (dry): ok","dry: ok");
return {vis:vis,vk:vk,fog:fog,ice:ice,T:T,rw:rw,rt:rt}}
function tgRows(m){var f=tgf(m),tl=function(l,v,c){return '<div class="bl"><span class="bk">'+l+'</span><b>'+v+'</b><i class="bd c'+c+'"></i></div>'};
return tl(tr2("Visibilità","Visibility"),f.vk==null?"n/d":(f.vk>=10?">10":f.vk.toFixed(1))+" km",f.vis)
+tl(tr2("Nebbia","Fog"),[tr2("improbabile","unlikely"),tr2("possibile","possible"),tr2("probabile","likely"),tr2("in atto","present")][f.fog],f.fog)
+tl(tr2("Ghiaccio su velivolo a terra","Ice on parked aircraft"),(f.T==null?"n/d":Math.round(f.T)+" °C")+" · "+[tr2("nessun rischio","no risk"),tr2("possibile brina (T < 3 °C)","frost possible (T < 3 °C)"),tr2("brina/ghiaccio probabili","frost/ice likely")][f.ice],f.ice)
+tl(tr2("Condizioni pista (stima)","Runway condition (est.)"),f.rt,f.rw)}
function vfrRisk(kind,m){if(!m)return {lvl:null,why:[]};var L=0,why=[],add=function(l,it,en){if(l>0)why.push([l,it,en]);if(l>L)L=l},g=m.gust,w=m.wind,cape=m.cape||0,code=m.code;
add(g==null?0:kind==="tg"?(g>=35?3:g>=25?2:g>=18?1:0):(g>=40?3:g>=30?2:g>=22?1:0),"Raffiche fino a "+Math.round(g||0)+" kt","Gusts up to "+Math.round(g||0)+" kt");
add(w==null?0:kind==="tg"?(w>=22?2:w>=15?1:0):(w>=28?2:w>=20?1:0),"Vento medio "+Math.round(w||0)+" kt","Mean wind "+Math.round(w||0)+" kt");
add(kind==="tg"?(cape>=1500?2:cape>=800?1:0):(cape>=2000?3:cape>=1000?2:cape>=500?1:0),"CAPE "+Math.round(cape)+" J/kg","CAPE "+Math.round(cape)+" J/kg");
add(code?codeLvl(code):0,"Fenomeno previsto: "+code,"Forecast phenomenon: "+code);
var HT=kind==="tg"?33:38;if(m.temp!=null&&m.temp>HT)add(2,"Caldo: T "+Math.round(m.temp)+" °C (oltre "+HT+" °C): prestazioni ridotte, quota densità alta, idratazione","Heat: T "+Math.round(m.temp)+" °C (above "+HT+" °C): reduced performance, high density altitude, hydration");
if(m.spot)add(m.spot,"Rovesci nei dintorni: possibile spot breve su LIRU","Showers nearby: possible brief spot over LIRU");
if((m.lo||0)>=50&&m.base!=null){var mn=kind==="tg"?1200:kind==="cons"?2000:3000;add(kind==="tg"?(m.base<800?3:m.base<1200?2:0):(m.base<1000?3:m.base<mn?2:m.base<mn+1000?1:0),"Base nubi bassa stimata ~"+Math.round(m.base)+" ft","Estimated low cloud base ~"+Math.round(m.base)+" ft")}
if(kind==="tg"){var f=tgf(m);add(f.vis,"Visibilità "+(f.vk==null?"n/d":f.vk.toFixed(1))+" km","Visibility "+(f.vk==null?"n/d":f.vk.toFixed(1))+" km");
add(f.fog,"Nebbia "+["","possibile","probabile","in atto"][f.fog],"Fog "+["","possible","likely","present"][f.fog]);
add(f.ice,"Ghiaccio su velivolo a terra (T "+Math.round(f.T)+" °C)","Ice on parked aircraft (T "+Math.round(f.T)+" °C)");
add(f.rw,"Pista non asciutta/umida","Runway not dry/damp")}
if(kind!=="tg"){if(m.turb!=null&&m.turb>=2)add(m.turb,"Turbolenza stimata","Estimated turbulence");if(m.ice!=null&&m.ice>=2)add(m.ice,"Ghiaccio stimato","Estimated icing");
if(m.frz!=null&&m.frz<=3000)add(1,"Zero termico basso ("+Math.round(m.frz)+" ft)","Low freezing level ("+Math.round(m.frz)+" ft)")}
why.sort(function(a,b){return b[0]-a[0]});return {lvl:L,why:why}}
function bline(lbl,val,lvl){if(lvl===0)return '';return '<div class="bl"><span class="bk">'+lbl+'</span><b>'+val+'</b>'+(lvl==null?'':'<i class="bd c'+lvl+'"></i>')+'</div>'}
function briefBlock(kind,m,title,o){o=o||{};if(!m)return '<div class="s">'+tr2("Dati non disponibili.","Data not available.")+'</div>';var r=vfrRisk(kind,m),ct=cloudTypes(m),f=function(v){return v==null?"n/d":Math.round(v)+"%"},
rain=m.code?m.code+" · "+(m.precip!=null?m.precip.toFixed(1):"?")+" mm/h"+(m.ag?" · "+m.ag[0]+"/"+m.ag[1]+tr2(" modelli"," models"):""):tr2("nessuna","none")+(m.precip>0?" ("+m.precip.toFixed(1)+" mm/h)":"");
var ws=r.why.slice(0,3).map(function(x){return tr2(x[1],x[2])}).join(" · ");
return '<div class="brhead"><b>'+title+'</b><span class="pill2 c'+(o.cls!=null?o.cls:(r.lvl==null?"n":r.lvl))+'">'+(o.pill||(tr2("Rischio: ","Risk: ")+lw(r.lvl)))+'</span></div>'
+bline("CAPE",Math.round(m.cape||0)+" J/kg",lv3(m.cape||0,300,1000,2000))+bline(tr2("Vento","Wind"),Math.round(m.wind||0)+" kt",lv3(m.wind||0,15,25,35))
+bline(tr2("Raffiche","Gusts"),Math.round(m.gust||0)+" kt",lv3(m.gust||0,20,30,40))+bline(tr2("Temp.","Temp."),m.temp==null?"n/d":Math.round(m.temp)+" °C",(m.temp!=null&&m.temp>(kind==="tg"?33:38))?2:null)
+bline(tr2("Nubi","Clouds"),ct.join(" · ")+" ("+tr2("bassa ","low ")+f(m.lo)+" · "+tr2("media ","mid ")+f(m.mi)+" · "+tr2("alta ","high ")+f(m.hi)+")",ct.indexOf("CB")>=0?3:ct.indexOf("TCU")>=0?2:0)
+bline(tr2("Pioggia","Rain"),rain,m.code?codeLvl(m.code):0)+(kind==="tg"?tgRows(m):"")+(ws&&!o.nowhy&&kind!=="nav"?'<div class="why">'+tr2("Fattori principali: ","Main factors: ")+ws+'</div>':'')+(r.lvl===0&&!o.nowhy?'<div class="s">'+tr2("Tutti i parametri sono nei limiti (verde): niente da segnalare.","All parameters within limits (green): nothing to report.")+'</div>':'')}
var BRN={tg:"Touch and go training",cons:"Consolidation training",nav:"Navigation training"};
function setBtn(k,lvl,txt){var b=document.querySelector('.tr[data-k="'+k+'"]');if(!b)return;b.className="tr c"+(lvl==null?"n":lvl)+(BRK===k?" sel":"");b.querySelector(".rk").textContent=txt}
function brBtns(){var tsw=document.getElementById("trn-sw");if(tsw)tsw.hidden=!BRK;var ow=document.getElementById("of-wrap"),og=document.getElementById("of-gate");if(ow)ow.hidden=false;if(og)og.hidden=true;var bt2=document.getElementById("br-tg");if(bt2){bt2.hidden=!BRK;if(BRK){var cl=bt2.parentNode.classList.contains("brcol");bt2.textContent=(cl?"▸ ":"▾ ")+(cl?tr2("Mostra il briefing","Show the briefing"):tr2("Nascondi il briefing","Hide the briefing"))}}var rww=document.getElementById("rw-wrap");if(rww)rww.hidden=BRK!=="tg";["tg","cons","nav"].forEach(function(k){var b=document.querySelector('.tr[data-k="'+k+'"]');if(!b)return;var m=k==="tg"?D.br.liru:k==="cons"?(D.br.cbest||D.br.area):D.br.all,r=vfrRisk(k,m);
if(TSEL){b.className="tr cn"+(BRK===k?" sel":"");b.querySelector(".rk").textContent=BRK===k?tr2("Calcolo…","Computing…"):tr2("Orario scelto: tocca per calcolare","Chosen time: tap to compute");return}
b.className="tr c"+(r.lvl==null?"n":r.lvl)+(BRK===k?" sel":"");b.querySelector(".rk").textContent=tr2("Rischio stimato: ","Estimated risk: ")+lw(r.lvl)+(r.lvl>0&&r.why[0]?" · "+tr2(r.why[0][1],r.why[0][2]):"")})}
function zones(){var out=[];AIRD.forEach(function(a){var near=false;a.r.forEach(function(r){r.forEach(function(q){var dy=(q[1]-C[0])*60,dx=(q[0]-C[1])*60*Math.cos(C[0]*Math.PI/180);if(Math.hypot(dx,dy)<=25)near=true})});if(near)out.push(a.n)});
return out.filter(function(v,i,a){return a.indexOf(v)===i})}
function worstOf(ms){ms=ms.filter(Boolean);if(!ms.length)return null;var o={cape:null,wind:null,gust:null,temp:0,lo:null,mi:null,hi:null,base:null,precip:null,code:null,ag:null},mx=function(a,b){return a==null?b:b==null?a:Math.max(a,b)};
var mn=function(a,b){return a==null?b:b==null?a:Math.min(a,b)};ms.forEach(function(m){o.vis=mn(o.vis,m.vis);o.tmin=mn(o.tmin,m.tmin);o.spr=mn(o.spr,m.spr);o.pprev=mx(o.pprev,m.pprev);o.cape=mx(o.cape,m.cape);o.wind=mx(o.wind,m.wind);o.gust=mx(o.gust,m.gust);o.lo=mx(o.lo,m.lo);o.mi=mx(o.mi,m.mi);o.hi=mx(o.hi,m.hi);o.precip=mx(o.precip,m.precip);
if(m.base!=null&&(o.base==null||m.base<o.base))o.base=m.base;if(m.wd!=null&&(o.wd==null||(m.wind||0)>=(o.wind||0)))o.wd=m.wd;if(m.temp!=null)o.temp+=m.temp/ms.length;if(m.code&&(o.code==null||D.rk[m.code]>D.rk[o.code]))o.code=m.code});return o}
var PEAKS=[["M. Soratte",42.2467,12.5083,2267],["M. Gennaro",42.0706,12.7961,4170],["M. Guadagnolo",41.8644,12.9156,3996],["M. Pellecchia",42.0728,12.9000,4488],["M. Cavo (Colli Albani)",41.7556,12.7064,3114],["M. Cimino",42.4167,12.2167,3455],["M. Terminillo",42.4686,12.9867,7258]],ELEV0=62;
function nmD(a,b,c,d){var dy=(c-a)*60,dx=(d-b)*60*Math.cos((a+c)*Math.PI/360);return Math.hypot(dx,dy)}
function brgD(a,b,c,d){var dy=(c-a),dx=(d-b)*Math.cos((a+c)*Math.PI/360);return (Math.atan2(dx,dy)*180/Math.PI+360)%360}
function cmp8(x){return ["N","NE","E","SE","S","SW","W","NW"][Math.round(x/45)%8]}
var RWT={LIRU:[["16",163],["34",343]],LIRA:[["15",150],["33",330]],LIRF:[["16L",163],["34R",343],["16R",163],["34L",343],["07",70],["25",250]],LIPE:[["12",120],["30",300]],LIPY:[["04",40],["22",220]],LIBP:[["05",50],["23",230]],LIRZ:[["01",10],["19",190]],LIAU:[["08",80],["26",260]],LIDF:[["05",50],["23",230]],LIRN:[["06",60],["24",240]],LIRS:[["03",30],["21",210]]};
function nwBrg(a,b){var dl=(b[1]-a[1])*Math.PI/180*Math.cos((a[0]+b[0])/2*Math.PI/180),dp=(b[0]-a[0])*Math.PI/180;return (Math.atan2(dl,dp)*180/Math.PI+360)%360}
function nwComp(wd,ws,h){var a=(wd-h)*Math.PI/180;return {hw:ws*Math.cos(a),xw:ws*Math.sin(a)}}
function nwSvgRwy(code,wd,ws){var R=RWT[code],s='<svg viewBox="0 0 200 200" class="nwsv"><circle cx="100" cy="100" r="92" fill="#5f9a4e" stroke="#fff" stroke-width="2"/>',k;
[["N",0],["E",90],["S",180],["W",270]].forEach(function(q){var a=q[1]*Math.PI/180;s+='<text x="'+(100+Math.sin(a)*80).toFixed(1)+'" y="'+(104-Math.cos(a)*80).toFixed(1)+'" fill="#fff" font-size="11" font-weight="800" text-anchor="middle">'+q[0]+'</text>'});
var seen={};R.forEach(function(r){var hh=r[1]%180;if(seen[hh])return;seen[hh]=1;s+='<g transform="translate(100 100) rotate('+r[1]+')"><rect x="-9" y="-62" width="18" height="124" rx="2" fill="#2f353b"/><line x1="0" y1="-52" x2="0" y2="52" stroke="#fff" stroke-dasharray="7 6" stroke-width="1.6"/></g>'});
if(wd!=null&&ws>1)s+='<g transform="translate(100 100) rotate('+wd+')"><path d="M0 -92 L9 -74 L3 -74 L3 -58 L-3 -58 L-3 -74 L-9 -74Z" fill="#ff4b4b" stroke="#fff" stroke-width="1.2" transform="rotate(180 0 -75)"/></g>';
return s+'</svg>'}
function nwPlane(trk,wd,ws){var s='<svg viewBox="0 0 200 200" class="nwsv"><circle cx="100" cy="100" r="92" fill="#1f3a5c" stroke="#fff" stroke-width="2"/>';
[["N",0],["E",90],["S",180],["W",270]].forEach(function(q){var a=q[1]*Math.PI/180;s+='<text x="'+(100+Math.sin(a)*80).toFixed(1)+'" y="'+(104-Math.cos(a)*80).toFixed(1)+'" fill="#fff" font-size="11" font-weight="800" text-anchor="middle">'+q[0]+'</text>'});
for(var k=0;k<360;k+=30){var a2=k*Math.PI/180;s+='<line x1="'+(100+Math.sin(a2)*92).toFixed(1)+'" y1="'+(100-Math.cos(a2)*92).toFixed(1)+'" x2="'+(100+Math.sin(a2)*85).toFixed(1)+'" y2="'+(100-Math.cos(a2)*85).toFixed(1)+'" stroke="#fff" stroke-opacity=".7"/>'}
s+='<g transform="translate(100 100) rotate('+Math.round(trk)+') scale(2.2)"><path d="M0 -11 L3 -2 L13 3 L13 6 L3 4 L2 10 L5 12 L5 14 L0 13 L-5 14 L-5 12 L-2 10 L-3 4 L-13 6 L-13 3 L-3 -2Z" fill="#fff" stroke="#e0242c" stroke-width=".8"/></g>';
if(wd!=null&&ws>1){for(var i=-1;i<=1;i++)s+='<g transform="translate(100 100) rotate('+wd+') translate('+(i*26)+' 0)"><path d="M0 -88 L0 -52" stroke="#ffd54f" stroke-width="3" stroke-linecap="round"/><path d="M-6 -60 L0 -50 L6 -60" fill="none" stroke="#ffd54f" stroke-width="3" stroke-linecap="round" stroke-linejoin="round" transform="translate(0 0)"/></g>'}
return s+'</svg>'}
function navWindBlock(hl,R0,NP){var h0=hl[NP-1];if(!h0||!h0.time)return "";var key=TSEL||new Date().toISOString().slice(0,13)+":00",j=h0.time.indexOf(key);if(j<0)j=0;var g=function(h,n){return h&&h[n]&&h[n][j]!=null?h[n][j]:null},out="",b=R0.b,hh=h0.time[j].slice(11,16)+"Z";
if(R0.bAp&&RWT[b]){var wd=g(h0,"wind_direction_10m"),ws=g(h0,"wind_speed_10m"),wg=g(h0,"wind_gusts_10m");out+='<div class="nwb"><div class="brhead"><b>'+tr2("Pista di destinazione ","Destination runway ")+esc(b)+'</b><span class="mut"> '+hh+'</span></div>';
if(wd==null||ws==null)out+='<div class="s">'+tr2("Vento non disponibile.","Wind not available.")+'</div>';else{var rows="",bst=null,GQ={},RG=[];RWT[b].forEach(function(r){if(GQ[r[1]]){GQ[r[1]][0]+="/"+r[0]}else{GQ[r[1]]=[r[0],r[1]];RG.push(GQ[r[1]])}});RG.forEach(function(r){var c=nwComp(wd,ws,r[1]);if(!bst||c.hw>bst.c.hw)bst={r:r,c:c}});
RG.forEach(function(r){var c=nwComp(wd,ws,r[1]),x=Math.round(Math.abs(c.xw)),hw=Math.round(c.hw);rows+='<div class="nwr'+(bst.r===r?" best":"")+'"><b>RWY '+r[0]+(bst.r===r?" ★":"")+'</b><span>'+Math.abs(hw)+" kt "+(hw>=0?tr2("prua","head"):tr2("coda","tail"))+" · "+x+" kt "+tr2("traverso","cross")+" "+(c.xw>0?tr2("da destra","from right"):tr2("da sinistra","from left"))+'</span></div>'});
out+='<div class="nwg">'+nwSvgRwy(b,wd,ws)+'<div><div class="nwbig">'+Math.round(wd)+"° / "+Math.round(ws)+(wg!=null&&wg>ws+3?"G"+Math.round(wg):"")+' kt</div>'+rows+'</div></div><div class="s mut">'+tr2("Vento a 10 m del modello al punto di destinazione; piste indicative (non da carta ufficiale).","Model 10 m wind at the destination; approximate runways (not from an official chart).")+'</div>'}
out+='</div>'}
var A=R0.v[0].ll,B2=R0.v[R0.v.length-1].ll,trk=nwBrg(A,B2),w8=[];hl.forEach(function(h){var d=g(h,"wind_direction_850hPa"),s=g(h,"wind_speed_850hPa");if(d!=null&&s!=null)w8.push([d,s])});
if(w8.length){var u=0,v=0;w8.forEach(function(q){u+=-q[1]*Math.sin(q[0]*Math.PI/180);v+=-q[1]*Math.cos(q[0]*Math.PI/180)});u/=w8.length;v/=w8.length;var sp=Math.hypot(u,v),dr=(Math.atan2(-u,-v)*180/Math.PI+360)%360,c=nwComp(dr,sp,trk),hw=Math.round(c.hw),xw=Math.round(Math.abs(c.xw)),dev=sp>1?Math.round(Math.abs(Math.asin(Math.max(-1,Math.min(1,c.xw/110)))*180/Math.PI)):0;
out+='<div class="nwb"><div class="brhead"><b>'+tr2("In quota · 850 hPa (~5000 ft)","Aloft · 850 hPa (~5000 ft)")+'</b><span class="mut"> '+hh+'</span></div><div class="nwg">'+nwPlane(trk,dr,sp)+'<div><div class="nwbig">'+Math.round(dr)+"° / "+Math.round(sp)+' kt</div><div class="nwr"><b>'+tr2("Rotta ","Track ")+Math.round(trk)+'°</b><span>'+Math.abs(hw)+" kt "+(hw>=0?tr2("vento in prua","headwind"):tr2("vento in coda","tailwind"))+'</span></div><div class="nwr"><b>'+tr2("Traverso","Crosswind")+'</b><span>'+xw+" kt "+(c.xw>0?tr2("da destra","from the right"):tr2("da sinistra","from the left"))+" · "+tr2("deriva ~","drift ~")+dev+'°</span></div></div></div><div class="s mut">'+tr2("Frecce gialle = direzione verso cui soffia il vento. Media dei punti della rotta; stima del modello, solo indicativa.","Yellow arrows = direction the wind blows towards. Average over the route points; model estimate, indicative only.")+'</div></div>'}
else out+='<div class="s">'+tr2("Vento a 850 hPa non disponibile per questo modello.","850 hPa wind not available for this model.")+'</div>';
return out}
function orogBlock(m,pts,title){if(!m||!pts||!pts.length)return "";var R=25,near=[];
PEAKS.forEach(function(p){var best=null;pts.forEach(function(q){var d=nmD(q[0],q[1],p[1],p[2]);if(!best||d<best.d)best={d:d,q:q}});if(best.d<=R)near.push({n:p[0],ft:p[3],d:best.d,b:brgD(best.q[0],best.q[1],p[1],p[2]),q:best.q})});
near.sort(function(a,b){return a.d-b.d});var lv=0,out=[],r0=Math.round;
if((m.lo||0)>=50&&m.base!=null){var bm=m.base+ELEV0,cv=near.filter(function(p){return p.ft>bm});if(cv.length){var cl=cv.some(function(p){return p.d<=15})?2:1;lv=Math.max(lv,cl);out.push([cl,tr2("Cime probabilmente in nube (base stimata ~"+r0(bm)+" ft AMSL): "+cv.map(function(p){return p.n+" "+p.ft+" ft"}).join(", ")+".","Peaks probably in cloud (estimated base ~"+r0(bm)+" ft AMSL): "+cv.map(function(p){return p.n+" "+p.ft+" ft"}).join(", ")+".")])}}
var w=Math.max(m.wind||0,(m.gust||0)*.75),hi=near.filter(function(p){return p.ft-ELEV0>=1500&&p.d<=20});
if(w>=15&&hi.length){var up=hi.filter(function(p){if(m.wd==null)return true;var df=Math.abs(((p.b-m.wd+540)%360)-180);return df<=45});if(up.length){var tl=w>=25?2:1;lv=Math.max(lv,tl);out.push([tl,tr2("Vento "+r0(m.wind||0)+" kt"+(m.wd!=null?" da "+r0(m.wd)+"°":"")+": possibile turbolenza orografica sottovento ai rilievi ("+up.map(function(p){return p.n}).join(", ")+").","Wind "+r0(m.wind||0)+" kt"+(m.wd!=null?" from "+r0(m.wd)+"°":"")+": possible orographic turbulence on the lee side of the relief ("+up.map(function(p){return p.n}).join(", ")+").")])}}
var lst=near.slice(0,4).map(function(p){return p.n+" "+p.ft+" ft · "+r0(p.d)+" NM "+cmp8(p.b)}).join(" · ");
return '<div class="orog"><div class="brhead"><b>'+title+'</b><span class="pill2 c'+lv+'">'+(lv===0?tr2("Nessuna criticità","No issues"):lw(lv))+'</span></div>'+out.map(function(x){return '<div class="s"><span class="bd c'+x[0]+'"></span> '+x[1]+'</div>'}).join("")+(lv===0?'<div class="s">'+tr2("Cime non coperte e nessun effetto di vento significativo.","Peaks clear and no significant wind effect.")+'</div>':"")+'<div class="s mut">'+tr2("Rilievi entro 25 NM: ","Relief within 25 NM: ")+(lst||tr2("nessuno","none"))+'</div><div class="s mut">'+tr2("Quote e posizioni approssimate (non da carta ufficiale); base nubi stimata da T–Td.","Heights and positions approximate (not from official charts); cloud base estimated from T–Td.")+'</div></div>'}
function navMetrics(h,from){var nowS=from||new Date().toISOString().slice(0,16),ix=[];h.time.forEach(function(t,i){if((from?t>=nowS:t>nowS)&&ix.length<3)ix.push(i)});if(!ix.length)ix=[0];
var g=function(k,i){return h[k]?h[k][i]:null},mx=function(k){var v=ix.map(function(i){return g(k,i)}).filter(function(x){return x!=null});return v.length?Math.max.apply(null,v):null},worst=null;
ix.forEach(function(i){var c=phen(g("precipitation",i),null,g("weather_code",i),g("cape",i),g("temperature_2m",i));if(c&&(worst==null||D.rk[c]>D.rk[worst]))worst=c});
var t0=g("temperature_2m",ix[0]),td=g("dew_point_2m",ix[0]);
return {wd:g("wind_direction_10m",ix[0]),cape:mx("cape"),wind:mx("wind_speed_10m"),gust:mx("wind_gusts_10m"),temp:t0,lo:mx("cloud_cover_low"),mi:mx("cloud_cover_mid"),hi:mx("cloud_cover_high"),base:(function(){var b=null;ix.forEach(function(i){var T1=g("temperature_2m",i),D1=g("dew_point_2m",i);if(T1!=null&&D1!=null&&(g("cloud_cover_low",i)||0)>=50){var v=Math.max(0,Math.round((T1-D1)*4)*100);if(b==null||v<b)b=v}});return b!=null?b:((t0==null||td==null)?null:Math.max(0,Math.round((t0-td)*4)*100))})(),precip:mx("precipitation"),vis:(function(){var v=ix.map(function(i){return g("visibility",i)}).filter(function(x){return x!=null});return v.length?Math.min.apply(null,v):null})(),tmin:(function(){var v=ix.map(function(i){return g("temperature_2m",i)}).filter(function(x){return x!=null});return v.length?Math.min.apply(null,v):null})(),spr:(function(){var v=ix.map(function(i){var a=g("temperature_2m",i),b=g("dew_point_2m",i);return a==null||b==null?null:a-b}).filter(function(x){return x!=null});return v.length?Math.min.apply(null,v):null})(),pprev:(ix[0]>0?(g("precipitation",ix[0]-1)||0):0),code:worst,ag:null,frz:(g("freezing_level_height",ix[0])==null?null:Math.round(g("freezing_level_height",ix[0])*3.281))}}
var LASTB=null;window.__mapShown=function(){if(BRK&&LASTB)fitTo(LASTB)};function fitTo(b){LASTB=b;map.invalidateSize(false);map.fitBounds(b);setTimeout(function(){map.invalidateSize(false);map.fitBounds(b)},150)}
function bhSel(){var el=document.getElementById("bh-b"),k=BRK;if(!el||!k)return "";var e=el.querySelector('.bhk[data-k="'+k+'"]');if(!e)return "";var w=document.createElement("div");w.innerHTML=e.outerHTML;var q=w.querySelector('.bhc[data-t="'+TSEL+'"]');if(q)q.classList.add("sel");return '<div class="bhsel"><div class="brhead"><b>'+tr2("Ore migliori","Best hours")+'</b><span class="bhlg"><i class="c0"></i>'+tr2("Possibile","Possible")+'<i class="c1"></i>'+tr2("Limitata","Limited")+'<i class="c3"></i>'+tr2("No","No")+'</span></div>'+w.innerHTML+'<div class="bhnt">'+tr2("Orari in Z · tocca un’ora per sceglierla","Times in Z · tap an hour to choose it")+'</div></div>'}
function brFill(html){var b=document.getElementById("brief-txt"),bs=document.getElementById("bh-sel");if(bs&&html.indexOf("Carico la previsione")<0&&html.indexOf("Calcolo del briefing")<0)bs.innerHTML=bhSel();var ss=document.getElementById("spot-src");var sp=document.getElementById("of-spot");if(sp)sp.innerHTML=(ss&&html.indexOf("Carico la previsione")<0&&html.indexOf("Calcolo del briefing")<0)?ss.innerHTML:"";var pr=document.getElementById("ptd-r");if(pr)pr.remove();b.innerHTML=html;b.hidden=false;if(CONS&&!CT.hidden)b.insertBefore(CT,b.firstChild);ptWide(b)}
function ptWide(b){if(window.innerWidth<1000)return;var ps=b.querySelectorAll(".ptd");if(!ps.length)return;var col=document.querySelector("#trn-cols .trn-r");if(!col)return;var w=document.createElement("div");w.id="ptd-r";ps.forEach(function(x){w.appendChild(x)});col.appendChild(w)}
var __pw=window.innerWidth>=1000;window.addEventListener("resize",function(){var n=window.innerWidth>=1000;if(n!==__pw){__pw=n;try{if(BRR)BRR()}catch(e){}}});
function stHtml(ap){var e=document.querySelector('.stw[data-ap="'+ap+'"]');return e?'<div class="stnav"><div class="brhead"><b>METAR / TAF '+ap+'</b></div>'+e.innerHTML+"</div>":""}
function navGo(){clearTimeout(window.__bhT);window.__bhT=setTimeout(function(){try{bhRun()}catch(e){}},500);var a=document.getElementById("nv-a").value,R0=navRoute(),A=D.aps[a],b=R0?R0.b:"",B=R0&&R0.bAp?D.aps[b]:null;NAV.clearLayers();
if(!R0){BRR=function(){brFill('<div class="s">'+tr2("Scegli due aeroporti diversi oppure aggiungi almeno un punto di navigazione dalla mappa.","Choose two different airports or add at least one navigation point from the map.")+'</div>')};BRR();return}
var apS=document.getElementById("ap"),simple=!NWP.length&&!NDEST;if(simple&&b!=="LIRU"&&D.ap[b]){if(apS.value!==b){apS.value=b;apS.onchange()}}else if(APM){apS.value="";apS.onchange()}
CONS=false;[[a,A]].concat(b===a?[]:[]).forEach(function(q){if(q[0]==="LIRU"&&!APM)return;[25,50].forEach(function(r){L.circle([q[1][0],q[1][1]],{radius:r*1852,color:"#4da3ff",weight:1.4,dashArray:"5 5",fill:false,interactive:false}).addTo(NAV);
L.marker([q[1][0]+r/60,q[1][1]],{interactive:false,icon:L.divIcon({className:"rl",iconSize:[0,0],html:"<div>"+r+" NM</div>"})}).addTo(NAV)})});
var bnd=L.latLngBounds(R0.v.map(function(q){return L.latLng(q.ll[0],q.ll[1])}));fitTo(bnd.pad(.35));L.polyline(R0.v.map(function(q){return [q.ll[0],q.ll[1]]}),{color:"#4da3ff",weight:3,dashArray:"8 6",interactive:false}).addTo(NAV);
var pts=R0.pts,NP=pts.length,vars=NVARS;
function req(mod){return fetch("https://api.open-meteo.com/v1/forecast?latitude="+pts.map(function(p){return p.lat}).join(",")+"&longitude="+pts.map(function(p){return p.lon}).join(",")+"&hourly="+vars+"&models="+mod+"&wind_speed_unit=kn&timezone=UTC&forecast_hours=40")
.then(function(r){if(!r.ok)throw new Error("HTTP "+r.status);return r.json()})}
var used=D.br.best||"icon_eu";
BRR=function(){brFill('<div class="s">'+tr2("Calcolo del briefing…","Computing the briefing…")+'</div>')};BRR();
req(used).catch(function(){used="icon_eu";return req("icon_eu")}).then(function(d){var hl=(Array.isArray(d)?d:[d]).map(function(x){return x.hourly}),ms=hl.map(function(x){return navMetrics(x,TSEL||undefined)}),
route=worstOf(ms.slice(1,NP-1)),rs=[vfrRisk("nav",ms[0]),vfrRisk("nav",route),vfrRisk("nav",ms[NP-1])],lvl=Math.max(rs[0].lvl,rs[1].lvl,rs[2].lvl);
ms.forEach(function(m,i){var r=vfrRisk("nav",m),isEnd=(i===0||i===NP-1||pts[i].k==="wp");L.circleMarker([pts[i].lat,pts[i].lon],{radius:isEnd?8:5,color:"#000",weight:1.5,fillColor:SC[r.lvl],fillOpacity:1,interactive:false}).addTo(NAV)
.bindTooltip(pts[i].n||"",{permanent:isEnd&&!!pts[i].n,direction:"top"})});
var nb=document.querySelector('.tr[data-k="nav"]');nb.className="tr c"+lvl+" sel";nb.querySelector(".rk").textContent=tr2("Rischio stimato: ","Estimated risk: ")+lw(lvl);
window.__navMs=ms;BRR=function(){var u=D.models_name||used;brFill(slotNote()+'<div class="brhead"><b>'+R0.v.map(function(q){return q.n}).join(" → ")+'</b><span class="pill2 c'+lvl+'">'+tr2("Rischio: ","Risk: ")+lw(lvl)+'</span></div><div class="s">'+tr2("Modello prevalente: ","Prevailing model: ")+esc(D.br.bestName||used)
+tr2(" · dati delle prossime 3 ore sui punti della rotta.", " · data for the next 3 hours at points along the route.")+'</div>'+vfrBox("nav",[["DEP",a,[0]],["ENR",tr2("Rotta","Route"),pts.map(function(q,i){return i}).slice(1,NP-1)],["ARR",b,[NP-1]]],hl,TSEL||new Date().toISOString().slice(0,13)+":00",tr2("Navigation – rischi e briefing","Navigation – risks and briefing"))+(D.aps[a]?stHtml(a):"")+(B?stHtml(b):"")+navWindBlock(hl,R0,NP)+rdrBlock(pts.map(function(q,i){return {n:i===0?tr2("Partenza ","Departure ")+a:i===NP-1?tr2("Destinazione ","Destination ")+b:q.n||tr2("Rotta ","Route ")+i,lat:q.lat,lon:q.lon}}),"nav"))};BRR()})
.catch(function(e){BRR=function(){brFill('<div class="s">'+tr2("Dati non disponibili per la rotta: ","Data not available for the route: ")+esc(e&&e.message||e)+'</div>')};BRR()})}
function consBlock(c0,keys,o){o=o||{};var DC=c0||D.cons,KS=keys||CONSK;if(!DC||!DC.t||!DC.t.length)return "";var T0=DC.t,N=Math.min(6,T0.length),hz=function(i){return T0[i].slice(11,16)+"Z"},
LV=[tr2("attività possibile","activity possible"),tr2("limitata","limited"),tr2("non possibile","not possible")],CL=DC.cl||[0,1,3],
secWorst=function(k,n){var a=(DC.s[k]||[]).slice(0,n);return a.reduce(function(m,x){return x.l>m?x.l:m},0)},
at=function(k,i){return (DC.s[k]||[])[i]||{l:0,s:["OK","OK"],w:["",""],th:[]}};
var h='<div class="cons-box"><div class="cb-h"><b>'+(o.title||tr2("Consolidation – minacce e briefing","Consolidation – threats and briefing"))+'</b><span class="s">'+(o.sub||tr2("blocco 2000–4000 ft · ","block 2000–4000 ft · ")+(keys?pname(keys[0]):"N, NE, E"))+tr2(" · prossime "," · next ")+N+" h</span></div>";
/* griglia ore x settori */
h+='<div class="cb-grid"><span></span>';for(var i=0;i<N;i++)h+='<span class="cb-t">'+hz(i)+'</span>';h+='</div>';
KS.forEach(function(k){h+='<div class="cb-grid"><span class="cb-k">'+k+'</span>';for(var i=0;i<N;i++){var x=at(k,i);h+='<span class="cb-c c'+CL[x.l]+'" data-k="'+esc(k)+'" data-t="'+T0[i]+'" title="'+esc(tr2(x.w[0],x.w[1]))+'">'+(x.l?esc(tr2(x.s[0],x.s[1])):"OK")+'</span>'}h+='</div>'});

/* elenco minacce per settore */
var any=false,th='<div class="cb-th"><b>'+tr2("Minacce","Threats")+'</b>';
KS.forEach(function(k){var seen={},rows="";for(var i=0;i<N;i++){(at(k,i).th||[]).forEach(function(t){var key=t[1][1].replace(/[\\d.]+/g,"");if(!seen[key]){seen[key]={l:t[0],f:i,e:i,w:t[2],s:t[1]}}else{if(t[0]>seen[key].l){seen[key].l=t[0];seen[key].w=t[2];seen[key].s=t[1]}seen[key].e=i}})}
Object.keys(seen).sort(function(a,b){return seen[b].l-seen[a].l||seen[a].f-seen[b].f}).forEach(function(q){var t=seen[q];any=true;rows+='<div class="cb-r"><i class="bd c'+CL[t.l]+'"></i><span><b>'+esc(tr2(t.w[0],t.w[1]))+'</b> <span class="s">'+(t.f===t.e?hz(t.f):hz(t.f)+"–"+hz(t.e))+'</span></span></div>'});
if(rows)th+='<div class="cb-sec"><b>'+pname(k)+'</b>'+rows+'</div>'});
th+=any?'':'<div class="s">'+tr2("Nessuna minaccia rilevata in "+KS.map(pname).join(", ")+".","No threats detected in "+KS.map(pname).join(", ")+".")+'</div>';h+=th+'</div>';
if(o.vfr){var vt=[];
vt.push(tr2("Decisione finale al pilota/istruttore: verificare meteo reale, spazi aerei e briefing ufficiale.","Final decision rests with the pilot/instructor: check actual weather, airspace and official briefing."));
return h+'</div>'}
/* briefing testuale */
var worst0=Math.max.apply(null,KS.map(function(k){return at(k,0).l})),ok=KS.filter(function(k){return secWorst(k,N)===0}),
lim=KS.filter(function(k){var w=secWorst(k,N);return w>0&&w<2}),no=KS.filter(function(k){return secWorst(k,N)===2}),
best=KS.slice().sort(function(a,b){var ca=0,cb=0;for(var i=0;i<N;i++){ca+=at(a,i).l;cb+=at(b,i).l}return ca-cb})[0],
txt=[];
var all0=KS.every(function(k){return at(k,0).l===0});
txt.push(all0?tr2("Ora: attività possibile in "+KS.map(pname).join(", ")+" nel blocco 2000–4000 ft.","Now: activity possible in "+KS.map(pname).join(", ")+" in the 2000–4000 ft block."):
 tr2("Ora: attività ","Now: activity ")+(worst0===2?tr2("non possibile","not possible"):tr2("limitata","limited"))+tr2(" in ",", in ")+KS.filter(function(k){return at(k,0).l>0}).join(", ")+".");
/* primo peggioramento */
var fi=-1;for(var i=0;i<N;i++){if(KS.some(function(k){return at(k,i).l>(all0?0:worst0)})){fi=i;break}}
if(all0&&fi>=0)txt.push(tr2("Primo peggioramento alle ","First deterioration at ")+hz(fi)+": "+KS.filter(function(k){return at(k,fi).l>0}).map(function(k){return k+" ("+tr2(at(k,fi).w[0],at(k,fi).w[1])+")"}).join("; ")+".");
else if(!all0){var fb=-1;for(var i=1;i<N;i++){if(KS.every(function(k){return at(k,i).l===0})){fb=i;break}}
txt.push(fb>=0?tr2("Miglioramento atteso alle ","Improvement expected at ")+hz(fb)+tr2(": attività possibile in tutti i settori.",": activity possible in all sectors."):tr2("Nessun miglioramento completo nelle prossime ","No full improvement in the next ")+N+" h.")}
else txt.push(tr2("Nessun peggioramento significativo nelle prossime ","No significant deterioration in the next ")+N+" h.");
if(KS.length>1)if(ok.length)txt.push(tr2("Settori liberi per tutto il periodo: ","Sectors clear for the whole period: ")+ok.join(", ")+".");
if(KS.length>1)if(lim.length)txt.push(tr2("Settori con attività limitata: ","Sectors with limited activity: ")+lim.join(", ")+".");
if(KS.length>1)if(no.length)txt.push(tr2("Settori con attività non possibile in qualche ora: ","Sectors with activity not possible at some hour: ")+no.join(", ")+".");
if(KS.length>1)if(!ok.length)txt.push(tr2("Settore migliore: ","Best sector: ")+best+".");
txt.push(tr2("Decisione finale al pilota/istruttore: verificare meteo reale, spazi aerei e briefing ufficiale.","Final decision rests with the pilot/instructor: check actual weather, airspace and official briefing."));
return h+'</div>'}
var NVARS="wind_direction_10m,precipitation,weather_code,cape,temperature_2m,dew_point_2m,wind_speed_10m,wind_gusts_10m,cloud_cover_low,cloud_cover_mid,cloud_cover_high,freezing_level_height,visibility,wind_speed_850hPa,wind_direction_850hPa",TSEL="",BRC={},CONSD=null;Object.defineProperty(window,"__tsel",{get:function(){return TSEL}});
function tgHour(sd){var st=sd.hs[0].time.indexOf(sd.key),m0=tgM0(sd);return {r:vfrRisk("tg",m0||sd.area),hh:st>=0?sd.key.slice(11,16)+"Z":""}}
function spotAt(t){var r=(D.spot||[]).filter(function(x){return x.t===t})[0];return r&&r.l?r:null}
function tgM0(sd){var st=sd.hs[0].time.indexOf(sd.key),m=st>=0?worstOf(sd.hs.map(function(h){return hourM(h,st)})):null,sp=spotAt(sd.key);if(m&&sp)m.spot=sp.l;return m}
function tgHead(sd){var th=tgHour(sd),m0=tgM0(sd),r0=th.r,rw=vfrRisk("tg",sd.area),hh=th.hh,r1=vfrRisk("tg",m0||sd.area);
var pl=tr2("Alle "+hh+": ","At "+hh+": ")+lw(r0.lvl),ws=r1.why.slice(0,3).map(function(x){return tr2(x[1],x[2])}).join(" · ");
return '<div class="brhead"><b>Touch and go training</b><span class="pill2 c'+(r0.lvl==null?"n":r0.lvl)+'">'+pl+'</span></div>'+(spotAt(sd.key)?'<div class="s"><b>'+tr2("Spot di pioggia: ","Rain spot: ")+'</b>'+esc(tr2(spotAt(sd.key).it,spotAt(sd.key).en))+'</div>':"")}
function slotNote(){return TSEL?'<div class="s">'+tr2("Orario scelto: ","Chosen time: ")+'<b>'+TSEL.slice(11,16)+'Z</b>'+tr2(" (previsione per le 3 ore successive).",
" (forecast for the following 3 hours).")+'</div>':'<div class="s">'+tr2("Orario: prossime 3 ore.","Time: next 3 hours.")+'</div>'}
var ET=[[1,367,399,946,978],[5,367,399,950,982],[9,366,398,954,986],[13,365,397,958,990],[17,364,395,963,994],[21,361,392,968,999],[25,358,389,973,1004],[29,355,386,978,1009],[33,352,382,984,1014],[37,347,377,989,1019],[41,342,372,994,1024],[45,337,367,999,1029],[49,332,361,1005,1034],[53,326,355,1010,1039],[57,320,349,1015,1044],[61,314,342,1020,1048],[65,308,336,1024,1052],[69,301,329,1029,1057],[73,294,322,1034,1062],[77,287,315,1039,1067],[81,280,308,1043,1071],[85,273,301,1048,1076],[89,266,294,1052,1080],[93,259,287,1057,1085],[97,253,281,1062,1090],[101,246,274,1066,1094],[105,239,267,1071,1099],[109,232,261,1075,1104],[113,226,255,1080,1109],[117,220,249,1084,1113],[121,212,243,1089,1120],[125,207,238,1093,1124],[129,202,233,1098,1129],[133,198,229,1102,1133],[137,193,225,1106,1138],[141,189,221,1110,1142],[145,186,218,1114,1146],[149,183,215,1117,1149],[153,179,213,1121,1155],[157,178,212,1123,1157],[161,177,211,1126,1160],[165,176,210,1128,1162],[169,176,211,1129,1164],[173,176,211,1130,1165],[177,178,213,1130,1165],[181,179,214,1130,1165],[185,182,217,1129,1164],[189,184,219,1128,1163],[193,187,222,1126,1161],[197,191,225,1124,1158],[201,195,229,1121,1155],[205,199,233,1117,1151],[209,203,237,1113,1147],[213,209,241,1109,1141],[217,213,245,1104,1136],[221,217,249,1099,1131],[225,221,253,1093,1125],[229,228,258,1087,1117],[233,232,262,1081,1111],[237,236,266,1074,1104],[241,240,270,1068,1098],[245,246,275,1061,1090],[249,250,279,1054,1083],[253,254,283,1047,1076],[257,258,287,1040,1069],[261,264,292,1033,1061],[265,268,296,1026,1054],[269,272,300,1019,1047],[273,277,305,1012,1040],[277,281,309,1005,1033],[281,286,314,998,1026],[285,290,318,991,1019],[289,295,323,985,1013],[293,300,328,978,1006],[297,305,333,972,1000],[301,310,338,967,995],[305,314,343,961,990],[309,319,348,956,985],[313,324,353,952,981],[317,329,358,948,977],[321,333,363,944,974],[325,337,367,941,971],[329,342,372,939,969],[333,347,377,937,967],[337,350,381,936,967],[341,354,385,935,966],[345,358,389,935,966],[349,361,392,936,967],[353,362,394,937,969],[357,364,396,939,971],[361,366,398,942,974],[365,367,399,945,977]];
function sunTab(y,m,d){var doy=Math.round((Date.UTC(2001,m,d)-Date.UTC(2001,0,1))/864e5)+1,i=0;while(i<ET.length-2&&ET[i+1][0]<=doy)i++;var a=ET[i],b=ET[i+1],f=Math.max(0,Math.min(1,(doy-a[0])/(b[0]-a[0]))),o=[];for(var k=1;k<5;k++)o.push(a[k]+(b[k]-a[k])*f);return o}
function sunT(y,m,d,la,lo){var t=sunTab(y,m,d),base=Date.UTC(y,m,d),a=sunA(y,m,d,la,lo),a0=(la==null)?a:sunA(y,m,d);if(!a||!a0)return a;var dr=a[0]-a0[0],ds=a[1]-a0[1];return [base+t[1]*6e4+dr,base+t[2]*6e4+ds,base+t[0]*6e4+dr,base+t[3]*6e4+ds]}
function sunA(y,m,d,la,lo){var lat=la==null?41.9519:la,lon=lo==null?12.5008:lo,r=Math.PI/180,z=-.833,n=Math.round(Date.UTC(y,m,d,12)/864e5+2440587.5-2451545+.0008),Js=n-lon/360,M=(357.5291+.98560028*Js)%360,
C=1.9148*Math.sin(M*r)+.02*Math.sin(2*M*r)+.0003*Math.sin(3*M*r),lm=(M+C+180+102.9372)%360,Jt=2451545+Js+.0053*Math.sin(M*r)-.0069*Math.sin(2*lm*r),
sd=Math.sin(lm*r)*Math.sin(23.4397*r),cd=Math.cos(Math.asin(sd)),c=(Math.sin(z*r)-Math.sin(lat*r)*sd)/(Math.cos(lat*r)*cd);if(c<-1||c>1)return null;var w=Math.acos(c)/r;
return [(Jt-w/360-2440587.5)*864e5,(Jt+w/360-2440587.5)*864e5]}
function isDay(ms){var d=new Date(ms),s=sunT(d.getUTCFullYear(),d.getUTCMonth(),d.getUTCDate());return !!s&&ms+3600000>s[0]&&ms<s[1]}
function dayHours(max){var t0=new Date();t0.setUTCMinutes(0,0,0);var o=[];for(var i=1;i<=34&&o.length<max;i++){var ms=t0.getTime()+i*3600000;if(isDay(ms)){var iso=new Date(ms).toISOString().slice(0,16);if(o.length&&iso.slice(0,10)!==o[0].slice(0,10))break;o.push(iso)}}return o}
function ephTop(a){var el=document.getElementById("eph-top");if(!el)return;var q=(a==="LIRU"||a==="IT"||!D.ap[a])?{lat:C[0],lon:C[1]}:D.ap[a],nm=(a==="IT"||!D.ap[a])?"LIRU":a,n=new Date(),s=sunT(n.getUTCFullYear(),n.getUTCMonth(),n.getUTCDate(),q.lat,q.lon);if(!s){el.textContent="";return}
var f=function(ms,tz){return new Intl.DateTimeFormat("it-IT",{hour:"2-digit",minute:"2-digit",timeZone:tz,hour12:false}).format(new Date(ms))};
el.textContent=nm+" · 🌅 "+f(s[0],"UTC")+"Z ("+f(s[0],"Europe/Rome")+") · 🌇 "+f(s[1],"UTC")+"Z ("+f(s[1],"Europe/Rome")+")"}
function ephUpd(ap){var a=ap||window.__ephAp||"LIRU";window.__ephAp=a;var el=document.getElementById("eph-b");try{ephTop(a)}catch(e){}if(!el)return;var q=(a==="LIRU"||a==="IT"||!D.ap[a])?{lat:C[0],lon:C[1]}:D.ap[a],nm=(a==="IT"||!D.ap[a])?"LIRU":a;var an=document.getElementById("eph-ap");if(an)an.textContent=nm;
var E=function(c){var e=document.querySelector("#eph-t .e-"+c),z=e&&(e.querySelector("span."+(window.LANG||"it"))||e);return z?z.textContent:""},f=function(ms,tz){return new Intl.DateTimeFormat("it-IT",{hour:"2-digit",minute:"2-digit",timeZone:tz,hour12:false}).format(new Date(ms))},now=new Date(),h='<div class="eph-g">';
[["t",0],["m",1],["n",2]].forEach(function(w){var d=new Date(Date.UTC(now.getUTCFullYear(),now.getUTCMonth(),now.getUTCDate()+w[1])),s=sunT(d.getUTCFullYear(),d.getUTCMonth(),d.getUTCDate(),q.lat,q.lon);if(!s)return;
if(w[1]===0)h+='<div class="eph-big"><div class="eph-t1"><span class="eph-i">🌅</span><small>'+E("r")+'</small><big>'+f(s[0],"Europe/Rome")+'</big><em>'+f(s[0],"UTC")+'Z</em></div><div class="eph-t1"><span class="eph-i">🌇</span><small>'+E("s")+'</small><big>'+f(s[1],"Europe/Rome")+'</big><em>'+f(s[1],"UTC")+'Z</em></div></div><div class="eph-l"><b>'+E("c")+'</b><span>'+f(s[2],"UTC")+'Z → '+f(s[3],"UTC")+'Z</span></div>';
else h+='<div class="eph-l"><b>'+E(w[0]==="m"?"m":"n")+'</b><span>🌅 '+f(s[0],"Europe/Rome")+' <em>('+f(s[0],"UTC")+'Z)</em></span><span>🌇 '+f(s[1],"Europe/Rome")+' <em>('+f(s[1],"UTC")+'Z)</em></span></div>'});
el.innerHTML=h+"</div>"}
window.__ephUpd=function(){ephUpd()};setTimeout(function(){ephUpd("LIRU")},300);
function sunTxt(){var h=dayHours(1),n=h.length?new Date(h[0]+":00Z"):new Date(),s=sunT(n.getUTCFullYear(),n.getUTCMonth(),n.getUTCDate()),f=function(ms){return new Date(ms).toISOString().slice(11,16)+"Z"};return s?f(s[0])+"–"+f(s[1]):""}
function fillTimes(){var sel=document.getElementById("br-t");if(!sel)return;var cur=TSEL,d=new Date();d.setUTCMinutes(0,0,0);var dayNow=isDay(d.getTime()),o=dayNow?'<option value="">'+tr2("Adesso (prossime 3 ore)","Now (next 3 hours)")+'</option>':'';
dayHours(14).forEach(function(iso){var t=new Date(iso+":00Z"),lt=("0"+t.getHours()).slice(-2)+":00";o+='<option value="'+iso+'">'+iso.slice(8,10)+"/"+iso.slice(5,7)+" "+iso.slice(11,16)+"Z ("+lt+tr2(" locale"," local")+")</option>"});
sel.innerHTML=o;if(!dayNow&&!cur&&sel.options.length){cur=sel.options[0].value;TSEL=cur}sel.value=cur;var nn=document.getElementById("br-night");if(nn)nn.innerHTML=dayNow?"":tr2("Ora è notte a LIRU: sono mostrati solo gli orari di luce (alba–tramonto "+sunTxt()+").","It is night at LIRU: only daylight hours are shown (sunrise–sunset "+sunTxt()+").");try{if(window.__ofTime)window.__ofTime(TSEL)}catch(e){}}
function blockTh(T,Td,lo,wg,code,frz,cape){var c=[],r=Math.round,base=(T==null||Td==null)?null:Math.max(0,(T-Td)*400);lo=lo||0;
if(code){var hv=code.indexOf("TS")>=0||code.charAt(0)==="+";c.push([hv?2:1,[code,code],[code+" previsto nel settore",code+" forecast in the sector"]])}
if(lo>=50&&base!=null){if(TG&&base>=1200){}else if(base<(TG?1200:2000))c.push([2,["base "+r(base)+" ft","base "+r(base)+" ft"],["nubi basse ("+r(lo)+"%) con base stimata ~"+r(base)+" ft, sotto i "+(TG?1200:2000)+" ft","low cloud ("+r(lo)+"%) with estimated base ~"+r(base)+" ft, below "+(TG?1200:2000)+" ft"]]);
else if(base<4000)c.push([lo>=75?2:1,["nubi "+r(base)+" ft","cloud "+r(base)+" ft"],["nubi ("+r(lo)+"%) con base stimata ~"+r(base)+" ft dentro il blocco","cloud ("+r(lo)+"%) with estimated base ~"+r(base)+" ft inside the block"]])}
if(wg!=null&&wg>=22)c.push([wg>=30?2:1,["raff. "+r(wg),"gust "+r(wg)],["raffiche fino a "+r(wg)+" kt","gusts up to "+r(wg)+" kt"]]);
if(frz!=null&&frz<=4000&&(code||lo>=50))c.push([frz<=2000?2:1,["ghiaccio","icing"],["zero termico a ~"+r(frz)+" ft con nubi o precipitazioni: possibile ghiaccio","freezing level at ~"+r(frz)+" ft with cloud or precipitation: possible icing"]]);
if(cape!=null&&cape>=1000)c.push([cape>=2000?2:1,["CAPE "+r(cape),"CAPE "+r(cape)],["energia convettiva elevata (CAPE "+r(cape)+" J/kg)","high convective energy (CAPE "+r(cape)+" J/kg)"]]);
return c}
function slotData(cb,o){o=o||{pts:D.bp,rings:[25,50],area:function(p){return p.r===0||p.r===25},tag:""};var nowK=new Date().toISOString().slice(0,13)+":00",KEY=o.tag+(TSEL||nowK);if(!TSEL&&!o.tag){CONSD=null;cb(null);return}
if(BRC[KEY]){CONSD=BRC[KEY].cons;cb(BRC[KEY]);return}
brFill('<div class="s">'+tr2("Carico la previsione per l'orario scelto…","Loading the forecast for the chosen time…")+'</div>');
var pts=o.pts,key=TSEL||nowK;
function rq(mod){return fetch("https://api.open-meteo.com/v1/forecast?latitude="+pts.map(function(p){return p.lat.toFixed(3)}).join(",")+"&longitude="+pts.map(function(p){return p.lon.toFixed(3)}).join(",")+"&hourly="+NVARS+"&models="+mod+"&wind_speed_unit=kn&timezone=UTC&forecast_hours=40")
.then(function(r){if(!r.ok)throw new Error("HTTP "+r.status);return r.json()})}
rq(D.br.best||"icon_eu").catch(function(){return rq("icon_eu")}).then(function(d){var arr=Array.isArray(d)?d:[d],ms=arr.map(function(x){return navMetrics(x.hourly,key)});
var area=worstOf(ms.filter(function(m,i){return o.area(pts[i])})),all=worstOf(ms),res={liru:ms[0],area:area,all:all,cons:null,pm:{},hs:arr.map(function(x){return x.hourly}),key:key};pts.forEach(function(p,i){if(p.s&&p.r===99)res.pm[p.s]=ms[i]});
var KS=o.keys||CONSK,T0=[],S={};KS.forEach(function(k){S[k]=[]});var h0=arr[0].hourly,st=h0.time.indexOf(key);
if(st>=0)for(var j=st;j<Math.min(st+6,h0.time.length);j++){T0.push(h0.time[j]);KS.forEach(function(k){var best=null,ths={},wc=null;pts.forEach(function(p,i){if(p.s!==k||o.rings.indexOf(p.r)<0)return;var h=arr[i].hourly,g=function(n){return h[n]?h[n][j]:null},
code=phen(g("precipitation"),null,g("weather_code"),g("cape"),g("temperature_2m")),fz=g("freezing_level_height"),th=blockTh(g("temperature_2m"),g("dew_point_2m"),g("cloud_cover_low"),g("wind_gusts_10m"),code,fz==null?null:fz*3.281,g("cape"));if(o.tg&&code&&(!wc||D.rk[code]>D.rk[wc]))wc=code;
th.forEach(function(t){var kk=t[1][1].replace(/[\\d.]+/g,"");if(!ths[kk]||t[0]>ths[kk][0])ths[kk]=t});th.concat([[0,["OK","OK"],["attività possibile","activity possible"]]]).forEach(function(t){if(!best||t[0]>best[0])best=t})});if(o.tg){S[k].push({l:codeLvl(wc),s:[wc||"OK",wc||"OK"],w:[wc||"",wc||""],th:[]});return}
S[k].push({l:best[0],s:best[1],w:best[2],th:Object.keys(ths).map(function(q){return ths[q]}).sort(function(a,b){return b[0]-a[0]})})})}
if(T0.length)res.cons={t:T0,s:S};BRC[KEY]=res;if((TSEL||nowK)===key){CONSD=res.cons;cb(res)}})
.catch(function(e){brFill('<div class="s">'+tr2("Dati non disponibili per l'orario scelto: ","Data not available for the chosen time: ")+esc(e&&e.message||e)+'</div>')})}
var RM=[41.9524,12.5022];
function circuit(hdg,side,col,off,name,grp,ctr,hf){hf=hf||.28;grp=grp||NAV;ctr=ctr||RM;var lat0=ctr[0],lon0=ctr[1],cs=Math.cos(lat0*Math.PI/180),th=hdg*Math.PI/180,
P=function(s,d){d=d*side;var e=s*Math.sin(th)+d*(-Math.cos(th)),n=s*Math.cos(th)+d*Math.sin(th);return [lat0+n/60,lon0+e/(60*cs)]},
S0=-hf,S1=hf,up=S1+.65,dn=S0-.65,lat=.8+off,pts=[P(S0,0),P(up,0),P(up,lat),P(dn,lat),P(dn,0),P(S0,0)],lg=[["UPWIND",pts[0],pts[1]],["CROSSWIND",pts[1],pts[2]],["DOWNWIND",pts[2],pts[3]],["BASE",pts[3],pts[4]],["FINAL",pts[4],pts[5]]];
L.polyline(pts,{color:col,weight:4,opacity:.95,interactive:false}).addTo(grp);
lg.forEach(function(q,i){var a=q[1],b=q[2],mid=[(a[0]+b[0])/2,(a[1]+b[1])/2],br=Math.atan2((b[1]-a[1])*cs,(b[0]-a[0]))*180/Math.PI;
L.marker(mid,{interactive:false,icon:L.divIcon({className:"",iconSize:[0,0],html:'<div class="ar" style="color:'+col+';transform:rotate('+(90-br)+'deg)">➤</div>'})}).addTo(grp)});
var lab=P(up+.12,lat/2);L.marker(lab,{interactive:false,icon:L.divIcon({className:"",iconSize:[0,0],html:'<div class="cl" style="border:1px solid '+col+'">'+name+'</div>'})}).addTo(grp)}
function drawCircuit(){circuit(340,1,"#ffd54f",0,"RWY 34 · LH");circuit(160,-1,"#4dd0e1",.12,"RWY 16 · RH");
L.marker([C[0]-.012,C[1]-.025],{interactive:false,icon:L.divIcon({className:"",iconSize:[0,0],html:'<div class="cl">'+tr2("Circuito indicativo ~1000 ft AGL, non carta ufficiale","Indicative circuit ~1000 ft AGL, not an official chart")+'</div>'})}).addTo(NAV)}
var PN={};(D.cpt||[]).forEach(function(q){PN[q.id]=q.n});function pname(k){return PN[k]||k}
var CSEL=null,CSD=null,CT=document.createElement("div"),PTL=L.layerGroup();CT.className="card cons-top";CT.hidden=true;
function ptLvl(sd,id){var a=(sd.cons&&sd.cons.s[id])||[];if(TSEL)a=a.slice(0,1);return a.reduce(function(m,x){return Math.max(m,x.l)},0)}
function ptScore(sd,id){var a=(sd.cons&&sd.cons.s[id])||[],w=[0,1,3];if(TSEL)a=a.slice(0,1);return a.reduce(function(m,x){return m+w[x.l]},0)}
function ptRank(sd){return (D.cpt||[]).map(function(p,i){return {p:p,sc:ptScore(sd,p.id),mx:ptLvl(sd,p.id),i:i}}).sort(function(a,b){return a.sc-b.sc||a.mx-b.mx||a.p.d-b.p.d})}
function consTop(sd){if(!sd||!sd.cons||!(D.cpt||[]).length){CT.hidden=true;return}CSD=sd;var CLq=[0,1,3],rk=ptRank(sd),best=rk[0],N=sd.cons.t.length;if(CSEL==null)CSEL=best.p.id;
var arr=sd.cons.s[best.p.id]||[],names={};arr.forEach(function(x){(x.th||[]).forEach(function(t){names[t[1][1].replace(/[\\d.]+/g,"")]=tr2(t[1][0],t[1][1])})});var nl=Object.keys(names).map(function(q){return names[q]});
var why=best.mx===0?tr2("Attività possibile nel blocco 2000–4000 ft per tutte le prossime "+N+" h.","Activity possible in the 2000–4000 ft block for all of the next "+N+" h."):
tr2("È la meno penalizzata nelle prossime "+N+" h","It is the least affected in the next "+N+" h")+(nl.length?" ("+nl.slice(0,3).join(", ")+")":"")+".";
var h='<div class="ct-h"><b>★ '+tr2("Posizione più favorevole: ","Most favourable position: ")+esc(best.p.n)+'</b></div><div class="s">'+why+'</div><div class="ct-chips">';
rk.forEach(function(r,n){var lv=CLq[r.mx],sel=CSEL===r.p.id;h+='<button class="ct-c c'+lv+(sel?" sel":"")+'" data-id="'+r.p.id+'"><b>'+(n===0?"★ ":"")+esc(r.p.n)+'</b><small>'+r.p.d+" NM "+r.p.b+" · "+[tr2("attività possibile","activity possible"),tr2("limitata","limited"),tr2("non possibile","not possible")][r.mx]+fhr(sd,r.p.id)+'</small></button>'});
h+='</div><div class="s tip">'+tr2("Tocca un punto per vederne minacce e briefing; tocca di nuovo per chiudere. Posizioni approssimate, stima del modello.","Tap a point to see its threats and briefing; tap again to close. Approximate positions, model estimate.")+'</div>';
CT.innerHTML=h;CT.hidden=false;CT.querySelectorAll(".ct-c").forEach(function(b){b.onclick=function(){CSEL=(CSEL===b.dataset.id)?"ALL":b.dataset.id;consTop(CSD);if(BRR)BRR();drawPts(CSD);fitSel();if(CSEL!=="ALL")setTimeout(function(){var d=document.querySelector('.ptd[data-id="'+CSEL+'"]');if(d){d.open=true;d.scrollIntoView({behavior:"smooth",block:"start"})}},120)}})}
function fitSel(){var q=(D.cpt||[]).filter(function(x){return x.id===CSEL})[0];if(q)fitTo(L.latLng([q.lat,q.lon]).toBounds(22000));else fitTo(L.latLngBounds([C]).extend((D.cpt||[]).map(function(x){return [x.lat,x.lon]})).pad(.15))}
function drawPts(sd){PTL.clearLayers();var CLq=[0,1,3];(D.cpt||[]).forEach(function(q){var lv=sd?CLq[ptLvl(sd,q.id)]:0,sel=CSEL===q.id;
if(sel)L.circle([q.lat,q.lon],{radius:3*1852,color:"#fff",weight:2,dashArray:"4 4",fill:false,interactive:false}).addTo(PTL);
L.circleMarker([q.lat,q.lon],{radius:sel?9:7,color:"#000",weight:2,fillColor:SC[lv],fillOpacity:1,interactive:false}).addTo(PTL);
L.marker([q.lat,q.lon],{interactive:false,icon:L.divIcon({className:"",iconSize:[0,0],html:'<div class="cl" style="margin-top:18px">'+esc(q.n)+'</div>'})}).addTo(PTL)})}
var PLAUS={temperature_2m:[-70,60],dew_point_2m:[-80,50],wind_speed_10m:[0,200],wind_gusts_10m:[0,250],cape:[0,8000],cloud_cover_low:[0,100],cloud_cover_mid:[0,100],cloud_cover_high:[0,100],precipitation:[0,300],visibility:[0,100000],freezing_level_height:[0,9000],weather_code:[0,99],wind_direction_10m:[0,360]};
function hourM(h,j){var g=function(n){var v=h[n]?h[n][j]:null;if(v==null)return null;var r=PLAUS[n];if(typeof v!=="number"||!isFinite(v)||(r&&(v<r[0]||v>r[1]))){window.__bad=(window.__bad||0)+1;return null}return v},T=g("temperature_2m"),Td=g("dew_point_2m"),fz=g("freezing_level_height");
return {cape:g("cape"),wind:g("wind_speed_10m"),gust:g("wind_gusts_10m"),temp:T,lo:g("cloud_cover_low"),mi:g("cloud_cover_mid"),hi:g("cloud_cover_high"),base:(T==null||Td==null)?null:Math.max(0,Math.round((T-Td)*4)*100),
precip:g("precipitation"),vis:g("visibility"),tmin:T,spr:(T==null||Td==null)?null:T-Td,pprev:j>0&&h.precipitation?(h.precipitation[j-1]||0):0,code:phen(g("precipitation"),null,g("weather_code"),g("cape"),T),ag:null,frz:fz==null?null:Math.round(fz*3.281)}}
function shortWhy(x){var a=x[1],b=x[2],m;
if(m=a.match(/^Fenomeno previsto: (\\S+)/)){return [m[1],m[1]]}
if(/^Zero/.test(a))return ["Zero term.","Freez. lvl"];
if(m=a.match(/~(\\d+) ft/)){if(/^Base nubi/.test(a))return ["Nubi "+m[1],"Cloud "+m[1]];if(/^Zero/.test(a))return ["Zero term.","Freez. lvl"]}
if(m=a.match(/^Raffiche fino a (\\d+)/))return ["Raff. "+m[1],"Gust "+m[1]];
if(m=a.match(/^Vento medio (\\d+)/))return ["Vento "+m[1],"Wind "+m[1]];
if(m=a.match(/^CAPE (\\d+)/))return ["CAPE "+m[1],"CAPE "+m[1]];
if(/^Visibilit/.test(a)){m=a.match(/([\\d.]+) km/);return ["Vis "+(m?m[1]:""),"Vis "+(m?m[1]:"")]}if(/^Nebbia/.test(a))return ["Nebbia","Fog"];if(/^Pista/.test(a))return ["Pista","Rwy"];if(/^Ghiaccio su/.test(a))return ["Brina","Frost"];if(/^Turbol/.test(a))return ["Turbol.","Turb."];if(/^Ghiaccio/.test(a))return ["Ghiaccio","Icing"];
return [a.split(" ")[0],b.split(" ")[0]]}
function vfrRow(kind,hs,t0,n){var out=[];for(var j=t0;j<t0+n;j++){var m=worstOf(hs.map(function(h){return hourM(h,j)})),sp=kind==="tg"?spotAt(hs[0].time[j]):null;if(m&&sp)m.spot=sp.l;var r=vfrRisk(kind,m),th=r.why.map(function(x){return [x[0]>=3?3:x[0],shortWhy(x),[x[1],x[2]]]});
out.push({l:r.lvl==null?0:r.lvl,s:th.length?th[0][1]:["OK","OK"],w:th.length?th[0][2]:["rischio basso","low risk"],th:th})}return out}
var RDC={};
function rdrBlock(tg,key){if(TSEL)return "";
var sig=key+"|"+tg.map(function(p){return p.lat.toFixed(2)+","+p.lon.toFixed(2)}).join(";"),c=RDC[sig],ph='<div class="s">'+tr2("Radar: analisi in corso…","Radar: analysing…")+'</div>';
if(c&&c.busy)return c.h||ph;if(c&&Date.now()-c.t<240000)return c.h;
RDC[sig]={t:0,busy:1,h:c?c.h:""};rdrRun(tg,function(h){RDC[sig]={t:Date.now(),h:h};try{if(BRR)BRR()}catch(e){}});return c&&c.h?c.h:ph}
window.__ubDbz=function(r,g,b){var A=[[136,221,238,15],[0,163,224,20],[0,119,170,25],[0,85,136,30],[255,238,0,35],[255,170,0,40],[255,68,0,45],[193,0,0,50],[255,170,255,55],[255,119,255,60]],bi=0,bd=1e9;for(var i=0;i<10;i++){var dr=r-A[i][0],dg=g-A[i][1],db=b-A[i][2],q=dr*dr+dg*dg+db*db;if(q<bd){bd=q;bi=i}}return A[bi][3]};
window.__rdrRun=rdrRun;function rdrRun(tg,done){var fail=function(m){done('<div class="s">'+tr2("Radar non disponibile: ","Radar not available: ")+esc(m)+'</div>')};
fetch("https://api.rainviewer.com/public/weather-maps.json").then(function(r){if(!r.ok)throw new Error("HTTP "+r.status);return r.json()}).then(function(j){
var pa=(j.radar&&j.radar.past)||[];if(pa.length<3)throw new Error("poche immagini");var host=j.host||"https://tilecache.rainviewer.com",FR=pa.slice(-6),
la=tg.map(function(p){return p.lat}),lo=tg.map(function(p){return p.lon}),a0=Math.min.apply(null,la)-.6,a1=Math.max.apply(null,la)+.6,o0=Math.min.apply(null,lo)-.8,o1=Math.max.apply(null,lo)+.8,Z=7,
gx=function(l,z){return (l+180)/360*Math.pow(2,z)},gy=function(l,z){var r=l*Math.PI/180;return (1-Math.log(Math.tan(r)+1/Math.cos(r))/Math.PI)/2*Math.pow(2,z)},X0,X1,Y0,Y1;
for(;Z>=5;Z--){X0=Math.floor(gx(o0,Z));X1=Math.floor(gx(o1,Z));Y0=Math.floor(gy(a1,Z));Y1=Math.floor(gy(a0,Z));if((X1-X0+1)*(Y1-Y0+1)<=9)break}
var W=(X1-X0+1)*256,H=(Y1-Y0+1)*256,gw=W/2,gh=H/2;
function load(fr){return new Promise(function(res,rej){var cv=document.createElement("canvas");cv.width=W;cv.height=H;var cx=cv.getContext("2d"),n=0,tot=(X1-X0+1)*(Y1-Y0+1),bad=0;
function fin(){if(++n<tot)return;if(bad>=tot){rej(new Error("immagini non scaricabili"));return}try{var d=cx.getImageData(0,0,W,H).data,g=new Float32Array(gw*gh);for(var i=0;i<gw*gh;i++)g[i]=-99;
for(var y=0;y<H;y++)for(var x=0;x<W;x++){var k=(y*W+x)*4;if(d[k+3]>=200){var v=window.__ubDbz(d[k],d[k+1],d[k+2]),q=(y>>1)*gw+(x>>1);if(v>g[q])g[q]=v}}res({g:g,t:fr.time})}catch(e){rej(new Error("immagini non leggibili dal browser"))}}
for(var X=X0;X<=X1;X++)for(var Y=Y0;Y<=Y1;Y++)(function(X,Y){var im=new Image();im.crossOrigin="anonymous";im.onload=function(){cx.drawImage(im,(X-X0)*256,(Y-Y0)*256);fin()};im.onerror=function(){bad++;fin()};im.src=host+fr.path+"/256/"+Z+"/"+X+"/"+Y+"/2/1_1.png"})(X,Y)})}
return Promise.all(FR.map(load)).then(function(F){var A=F[F.length-3],B=F[F.length-1],kmpx=156.543*Math.cos((a0+a1)/2*Math.PI/180)/Math.pow(2,Z)*2*1.0,dtH=Math.max((B.t-A.t)/3600,.05),maxS=Math.min(22,Math.ceil(45/kmpx)),TH=25,mxB=-99;
for(var i=0;i<B.g.length;i++)if(B.g[i]>mxB)mxB=B.g[i];
var LB=[],LA=[];for(var i2=0;i2<B.g.length;i2++){if(B.g[i2]>=15)LB.push(i2);if(A.g[i2]>=15)LA.push(i2)}
var sb=Math.max(1,Math.ceil(LB.length/6000)),sa=Math.max(1,Math.ceil(LA.length/6000)),mot=null;
var cl=function(v){return v<15?0:Math.min(v,55)/10};
if(LB.length>=20&&LA.length>=20){var best=1e18;for(var dy=-maxS;dy<=maxS;dy++)for(var dx=-maxS;dx<=maxS;dx++){var s=.002*(dx*dx+dy*dy);
for(var u=0;u<LB.length;u+=sb){var p=LB[u],px=p%gw,py=(p-px)/gw,qx=px-dx,qy=py-dy,a=(qx<0||qy<0||qx>=gw||qy>=gh)?0:cl(A.g[qy*gw+qx]),e=cl(B.g[p])-a;s+=e*e}
for(var u2=0;u2<LA.length;u2+=sa){var p2=LA[u2],px2=p2%gw,py2=(p2-px2)/gw,qx2=px2+dx,qy2=py2+dy,b=(qx2<0||qy2<0||qx2>=gw||qy2>=gh)?0:cl(B.g[qy2*gw+qx2]),e2=cl(A.g[p2])-b;s+=e2*e2}
if(s<best){best=s;mot={dx:dx,dy:dy}}}}
var vk=mot?Math.hypot(mot.dx,mot.dy)*kmpx/dtH/1.852:0,hh=function(t){var d=new Date(t*1000);return ("0"+d.getUTCHours()).slice(-2)+":"+("0"+d.getUTCMinutes()).slice(-2)+"Z"};
var CL=[],ux=0,uy=0;
if(mot&&vk>=4){var Lm=Math.hypot(mot.dx,mot.dy),Dt=Math.max(B.t-A.t,1),ev=[],mg=function(g,x,y,r){var m=-99;for(var yy=y-r;yy<=y+r;yy++)for(var xx=x-r;xx<=x+r;xx++)if(xx>=0&&yy>=0&&xx<gw&&yy<gh&&g[yy*gw+xx]>m)m=g[yy*gw+xx];return m},cs=Math.max(2,10/kmpx);ux=mot.dx/Lm;uy=mot.dy/Lm;
for(var k=1;k<F.length;k++){var P=F[k-1],Q=F[k],fr=(Q.t-P.t)/Dt,ex=mot.dx*fr,ey=mot.dy*fr,cc={};
for(var y=5;y<gh-5;y++)for(var x=5;x<gw-5;x++){if(Q.g[y*gw+x]<TH)continue;var qx=Math.round(x-ex),qy=Math.round(y-ey);if(qx<6||qy<6||qx>=gw-6||qy>=gh-6)continue;if(mg(P.g,qx,qy,2)>=15)continue;
var ck=Math.floor(x/cs)+","+Math.floor(y/cs),c=cc[ck]||(cc[ck]={n:0,sx:0,sy:0});c.n++;c.sx+=x;c.sy+=y}
for(var kk in cc){var c2=cc[kk];if(c2.n>=4)ev.push({x:c2.sx/c2.n,y:c2.sy/c2.n,age:(B.t-Q.t)/60,k:k})}}
ev.forEach(function(e){var dd=e.age/60*vk*1.852*.3/kmpx;e.px=e.x+ux*dd;e.py=e.y+uy*dd});
var used={},R15=15/kmpx;ev.forEach(function(e,i){if(used[i])return;var mem=[];ev.forEach(function(f2,j){if(!used[j]&&Math.hypot(f2.px-e.px,f2.py-e.py)<=R15)mem.push(j)});var ks={};mem.forEach(function(j){ks[ev[j].k]=1});
if(Object.keys(ks).length>=2){var sx=0,sy=0,ag=1e9,old=0;mem.forEach(function(j){used[j]=1;sx+=ev[j].px;sy+=ev[j].py;ag=Math.min(ag,ev[j].age);old=Math.max(old,ev[j].age)});var cx2=sx/mem.length,cy2=sy/mem.length,rr=0;mem.forEach(function(j){rr=Math.max(rr,Math.hypot(ev[j].px-cx2,ev[j].py-cy2))});CL.push({x:cx2,y:cy2,n:mem.length,fr:Object.keys(ks).length,r:rr,age:ag,old:old})}});
CL.sort(function(a,b){return b.n-a.n});CL=CL.slice(0,3)}
var ll2=function(x,y){var n=Math.pow(2,Z),tx=X0+2*x/256,ty=Y0+2*y/256;return [Math.atan(Math.sinh(Math.PI*(1-2*ty/n)))*180/Math.PI,tx/n*360-180]};
window.__genR={vk:vk,dir:(mot&&vk>=4)?Math.round((Math.atan2(mot.dx,-mot.dy)*180/Math.PI+180+360)%360):null,t:B.t,CL:CL.map(function(c){var p=ll2(c.x,c.y);return {lat:p[0],lon:p[1],r:c.r*kmpx,fr:c.fr,old:c.old,n:c.n}}),EV:(typeof ev!=="undefined"&&ev?ev:[]).map(function(e){var p=ll2(e.x,e.y);return {lat:p[0],lon:p[1],age:e.age}})};
var gen=function(tx,ty){var o=null;CL.forEach(function(c){var dx=tx-c.x,dy=ty-c.y,sd=dx*ux+dy*uy,pp=Math.abs(dx*uy-dy*ux),dm=Math.hypot(dx,dy);
if(dm<=c.r+3/kmpx)o={t:tr2("possibile nuova cella: zona di innesco ricorrente sul punto ("+c.fr+" formazioni negli ultimi "+Math.round(c.old)+" min)","possible new cell: recurrent initiation zone over the point ("+c.fr+" births in the last "+Math.round(c.old)+" min)")};
else if(sd>0&&pp<=c.r+(4+.12*sd*kmpx)/kmpx&&sd*kmpx/(vk*1.852)*60<=60){var et=sd*kmpx/(vk*1.852)*60+5,nm=Math.round(sd*kmpx/1.852),b0=(Math.atan2(-dx,dy)*180/Math.PI+360)%360;if(!o)o={t:tr2("possibile nuova cella: zona di innesco ricorrente a "+nm+" NM a monte (da "+Math.round(b0)+"°, "+c.fr+" formazioni negli ultimi "+Math.round(c.old)+" min); se si ripete, arrivo ~"+(Math.round(et/5)*5)+" min","possible new cell: recurrent initiation zone "+nm+" NM upwind (from "+Math.round(b0)+"°, "+c.fr+" births in the last "+Math.round(c.old)+" min); if it repeats, arrival ~"+(Math.round(et/5)*5)+" min")}}});return o};
var rows=tg.map(function(p){var tx=(gx(p.lon,Z)*256-X0*256)/2,ty=(gy(p.lat,Z)*256-Y0*256)/2,mx=function(x,y,r){var m=-99;for(var yy=Math.floor(y-r);yy<=Math.ceil(y+r);yy++)for(var xx=Math.floor(x-r);xx<=Math.ceil(x+r);xx++)if(xx>=0&&yy>=0&&xx<gw&&yy<gh&&B.g[yy*gw+xx]>m)m=B.g[yy*gw+xx];return m},
r0=Math.max(1,3/kmpx),now0=mx(tx,ty,r0),lvl=0,txt;
if(now0>=TH){lvl=2;txt=tr2("pioggia in atto sul punto (","rain over the point (")+Math.round(now0)+" dBZ)"}
else if(mot&&vk>=4){var L=Math.hypot(mot.dx,mot.dy),ux=mot.dx/L,uy=mot.dy/L,dmax=Math.min(vk*1.852/kmpx,110/kmpx),hit=null;
for(var d=r0;d<=dmax&&!hit;d+=1){var m2=mx(tx-ux*d,ty-uy*d,Math.max(1.5,.12*d));if(m2>=TH)hit={d:d,m:m2}}
if(hit){var eta=hit.d*kmpx/(vk*1.852)*60;lvl=eta<=30?2:1;txt=tr2("cella in avvicinamento ("+Math.round(hit.m)+" dBZ, a "+Math.round(hit.d*kmpx/1.852)+" NM), arrivo stimato ~"+(Math.round(eta/5)*5)+" min","cell approaching ("+Math.round(hit.m)+" dBZ, "+Math.round(hit.d*kmpx/1.852)+" NM away), estimated arrival ~"+(Math.round(eta/5)*5)+" min")}
else txt=tr2("nessuna cella in avvicinamento nei prossimi 60 min","no cell approaching in the next 60 min")}
else{var near=mx(tx,ty,5.5/kmpx);if(near>=TH){lvl=1;txt=tr2("eco a meno di 3 NM, sistema quasi fermo","echo within 3 NM, near-stationary system")}else txt=mot?tr2("eco quasi fermi, nessuno vicino","near-stationary echoes, none close"):tr2("nessun eco rilevante nell'area","no significant echoes in the area")}
var gk=gen(tx,ty);if(gk){if(lvl===0)lvl=1;txt+=" — "+gk.t}
return '<div class="bl"><span class="bk">'+esc(p.n)+'</span><b>'+txt+'</b><i class="bd c'+lvl+'"></i></div>'}).join("");
var dir=mot&&vk>=4?Math.round((Math.atan2(mot.dx,-mot.dy)*180/Math.PI+180+360)%360):null,
h='<div class="brhead"><b>'+tr2("Radar · prossimi 60 minuti","Radar · next 60 minutes")+'</b></div>'+rows;
done(h)})}).catch(function(e){fail(e&&e.message||e)})}
function vfrBox(kind,defs,hs,key,title){var t=hs[0].time,st=t.indexOf(key);if(st<0)return "";var n=Math.min(6,t.length-st),DC={t:t.slice(st,st+n),s:{},cl:[0,1,2,3]},ks=[];
defs.forEach(function(d){PN[d[0]]=d[1];ks.push(d[0]);DC.s[d[0]]=vfrRow(kind,d[2].map(function(i){return hs[i]}),st,n)});return consBlock(DC,ks,{title:title,vfr:true,sub:tr2("rischio VFR","VFR risk")})}
function fhr(sd,id){var a=(sd.cons&&sd.cons.s[id])||[],i=-1;a.forEach(function(x,j){if(i<0&&x.l>=1)i=j});if(i<0||!sd.cons.t[i])return "";if(TSEL){return i===0?"":tr2(" · poi peggiora dalle "," · then worsens from ")+sd.cons.t[i].slice(11,16)+"Z"}return i===0?tr2(" · adesso"," · now"):tr2(" · dalle "," · from ")+sd.cons.t[i].slice(11,16)+"Z"}
function ptHead(m,title,cls,pill){var r=vfrRisk("cons",m),ws="";return '<div class="brhead"><b>'+title+'</b><span class="pill2 c'+cls+'">'+pill+'</span></div>'+(ws?'<div class="why">'+tr2("Fattori principali: ","Main factors: ")+ws+'</div>':'')}
function ptCards(sd){var rk=ptRank(sd),LVt=[tr2("attività possibile","activity possible"),tr2("limitata","limited"),tr2("non possibile","not possible")],ord=rk.slice();
var h='<div class="s">'+tr2("Briefing per ogni punto di lavoro. Tocca un punto nel riquadro in alto per aprirlo.","Briefing for each work point. Tap a point in the box above to open it.")+'</div>';
ord.forEach(function(r,n){var id=r.p.id,open=CSEL===id;h+='<details class="ptd c'+[0,1,3][r.mx]+'"'+(open?" open":"")+' data-id="'+id+'"><summary><b>'+(n===0?"★ ":"")+esc(r.p.n)+'</b><span>'+r.p.d+" NM "+r.p.b+" · "+LVt[r.mx]+fhr(sd,id)+'</span></summary>'
+ptHead(sd.pm[id],esc(r.p.n),[0,1,3][r.mx],(TSEL?tr2("All'orario scelto: ","At the chosen time: "):tr2("Prossime ore: ","Next hours: "))+LVt[r.mx])+consBlock(sd.cons,[id],{title:r.p.n,sub:tr2("blocco 2000–4000 ft","block 2000–4000 ft")})+'</details>'});return h}
function gotoSlot(){if(!TSEL||!fr.length||typeof FT==="undefined")return;var j=FT.indexOf(TSEL);if(j>=0&&nr+j<fr.length)ix=nr+j}
function closeBr(){BRK=null;BRR=null;CONS=false;TG=false;TGD=null;TWD={};CONSD=null;CWD={};CSEL=null;try{CT.hidden=true}catch(e){}MC.classList.remove("big");var ns=document.getElementById("nav-sel");if(ns)ns.hidden=true;NAV.clearLayers();var pr0=document.getElementById("ptd-r");if(pr0)pr0.remove();var bt=document.getElementById("brief-txt");if(bt){bt.innerHTML="";bt.hidden=true}var bsx=document.getElementById("bh-sel");if(bsx)bsx.innerHTML="";brBtns();var dk=document.getElementById("dock");if(dk)dk.classList.remove("open");fitTo(L.latLng(C).toBounds(190000));if(fr.length)show(ix)}
function openBr(k){openBr0(k);gotoSlot();if(fr.length)show(ix)}
function openBr0(k){try{if(k!==TRM||ALLM)trMode(k,false,true)}catch(e){}TLOC=null;var cc=document.getElementById("br-tg");if(cc)cc.parentNode.classList.remove("brcol");if(k!=="nav"&&APM){$("ap").value="";$("ap").onchange()}BRK=k;CONS=(k==="cons");TG=(k==="tg");TGD=null;TWD={};CONSD=null;CWD={};CSEL=null;CT.hidden=true;MC.classList.toggle("big",k==="tg");fillTimes();document.getElementById("nav-sel").hidden=k!=="nav";if(window.__openTab&&!window.__stay&&!document.getElementById("t-office").classList.contains("on"))window.__openTab("office");NAV.clearLayers();brBtns();
if(k==="tg"){var R5=5;L.circle(C,{radius:R5*1852,color:"#4da3ff",weight:2,dashArray:"6 4",fill:false,interactive:false}).addTo(NAV);var cpT=[{lat:C[0],lon:C[1],s:null,r:0}];
Object.keys(D.sb).forEach(function(kk){var bb=D.sb[kk],poly=[C];for(var q=0;q<11;q++)poly.push(destp(C[0],C[1],bb-22.5+4.5*q,R5));
TWD[kk]={w:L.polygon(poly,{color:"#888",weight:1,fillOpacity:.06,interactive:false}).addTo(NAV),l:L.marker(destp(C[0],C[1],bb,4.1),{interactive:false,icon:pillIcon(kk,null,"")}).addTo(NAV)};
[2.5,5].forEach(function(r){var pp=destp(C[0],C[1],bb,r);cpT.push({lat:pp[0],lon:pp[1],s:kk,r:r})})});
fitTo(L.latLng(C).toBounds(R5*1852*2.5));drawCircuit();
slotData(function(sd){TGD=sd.cons;if(TSEL){var rt=tgHour(sd).r;setBtn("tg",rt.lvl,tr2("Alle ","At ")+tgHour(sd).hh+": "+lw(rt.lvl))}BRR=function(){brFill(slotNote()+tgHead(sd)+rdrBlock([{n:"LIRU",lat:C[0],lon:C[1]}],"tg")+vfrBox("tg",[["LIRU","LIRU",sd.hs.map(function(x,i){return i})]],sd.hs,sd.key,tr2("Touch and go – rischi e briefing","Touch and go – risks and briefing")))};BRR();if(fr.length)show(ix)},
{pts:cpT,rings:[2.5,5],area:function(){return true},tag:"tg5",tg:true,keys:Object.keys(D.sb)})}
else if(k==="cons"){var cp=[{lat:C[0],lon:C[1],s:null,r:0}];(D.cpt||[]).forEach(function(q){cp.push({lat:q.lat,lon:q.lon,s:q.id,r:99})});PTL=L.layerGroup().addTo(NAV);fitSel();
slotData(function(sd){BRR=function(){brFill(slotNote()+rdrBlock((D.cpt||[]).filter(function(q){return !CSEL||CSEL==="ALL"||q.id===CSEL}).map(function(q){return {n:q.n,lat:q.lat,lon:q.lon}}),"cons")+ptCards(sd))};if(TSEL){var bst=ptRank(sd)[0];if(bst)setBtn("cons",[0,1,3][bst.mx],tr2("Miglior punto: ","Best point: ")+[tr2("possibile","possible"),tr2("limitata","limited"),tr2("non possibile","not possible")][bst.mx])}consTop(sd);drawPts(sd);BRR();if(fr.length)show(ix)},
{pts:cp,rings:[99],area:function(){return true},tag:"c99",keys:(D.cpt||[]).map(function(q){return q.id})})}
else{var nb=document.getElementById("nv-b");if(nb.selectedIndex===0&&!NWP.length&&!NDEST)nb.selectedIndex=1;navWUpd();navGo()}}
document.addEventListener("click",function(e){var c=e.target.closest&&e.target.closest(".bhc");if(!c)return;TSEL=c.dataset.t;fillTimes();openBr(c.dataset.k)});
document.addEventListener("click",function(e){var c=e.target.closest&&e.target.closest(".cb-c[data-t]");if(!c||!BRK)return;e.stopPropagation();var k=c.getAttribute("data-k"),t=c.getAttribute("data-t"),loc=null,nm=k;
if(BRK==="nav"){var R=navRoute();if(!R)return;if(k==="DEP"){loc={lat:R.v[0].ll[0],lon:R.v[0].ll[1],n:R.v[0].n}}else if(k==="ARR"){var q=R.v[R.v.length-1];loc={lat:q.ll[0],lon:q.ll[1],n:q.n}}else{var pp=R.pts.filter(function(p){return p.k!=="dep"&&p.k!=="arr"}),bi=null,bl=-1;(window.__navMs||[]).forEach(function(m,i){var p=R.pts[i];if(!p||p.k==="dep"||p.k==="arr"||!m)return;var l=vfrRisk("nav",m).lvl||0;if(l>bl){bl=l;bi=p}});var q2=bi||pp[Math.floor(pp.length/2)];if(!q2)return;loc={lat:q2.lat,lon:q2.lon,n:"ENR "+(q2.n||q2.name||q2.id||(q2.lat.toFixed(1)+"N "+q2.lon.toFixed(1)+"E"))}}}
else if(BRK==="cons"){var cq=(D.cpt||[]).filter(function(x){return x.id===k})[0];if(!cq)return;CSEL=k;loc={lat:cq.lat,lon:cq.lon,n:cq.n}}
else{loc={lat:C[0],lon:C[1],n:"LIRU"}}
document.querySelectorAll(".cb-c.pk").forEach(function(x){x.classList.remove("pk")});c.classList.add("pk");window.__tilesFor(loc,t);var sw=document.getElementById("trn-cols");if(sw)sw.setAttribute("data-v","r");var sb=document.getElementById("trn-sw");if(sb)sb.querySelectorAll("button").forEach(function(b){b.classList.toggle("on",b.dataset.v==="r")});var z=document.getElementById("trn-sw");if(z&&z.offsetParent&&z.scrollIntoView)setTimeout(function(){z.scrollIntoView({behavior:"smooth",block:"start"})},80)},true);
function initBr(){var tsw2=document.getElementById("trn-sw");if(tsw2)tsw2.querySelectorAll("button").forEach(function(b){b.onclick=function(){document.getElementById("trn-cols").setAttribute("data-v",b.dataset.v);tsw2.querySelectorAll("button").forEach(function(x){x.classList.toggle("on",x===b)})}});var tg0=document.getElementById("br-tg");if(tg0)tg0.onclick=function(){tg0.parentNode.classList.toggle("brcol");brBtns()};document.querySelectorAll(".tr").forEach(function(b){b.onclick=function(){if(BRK===b.dataset.k)closeBr();else openBr(b.dataset.k)}});fillTimes();var bt=document.getElementById("br-t");if(bt)bt.onchange=function(){TSEL=this.value;if(BRK)openBr(BRK)};
var na=document.getElementById("nv-a"),nb2=document.getElementById("nv-b");if(na&&nb2)na.onchange=nb2.onchange=function(){if(BRK==="nav")navGo()};brBtns()}

var RAK="tg";
function vtx(e){var x=e.querySelector("span."+(window.LANG||"it"));return ((x||e).textContent||"").replace("⚠","").trim()}
var RAN=null,RANL="",RANB=false;
function raNavGo(){var a=document.getElementById("ra-a"),b=document.getElementById("ra-b");if(!a||!b||!D.aps)return;var A=D.aps[a.value],B=D.aps[b.value];try{sessionStorage.setItem("ranv",a.value+"|"+b.value)}catch(e){}
if(!A||!B||a.value===b.value){RAN=null;RANL="";raUpd();return}
var pts=[0,.25,.5,.75,1].map(function(t){return {lat:+(A[0]+(B[0]-A[0])*t).toFixed(3),lon:+(A[1]+(B[1]-A[1])*t).toFixed(3)}}),used=D.br.best||"icon_eu";RANB=true;
function req(mod){return fetch("https://api.open-meteo.com/v1/forecast?latitude="+pts.map(function(p){return p.lat}).join(",")+"&longitude="+pts.map(function(p){return p.lon}).join(",")+"&hourly="+NVARS+"&models="+mod+"&wind_speed_unit=kn&timezone=UTC&forecast_hours=40").then(function(r){if(!r.ok)throw new Error("HTTP "+r.status);return r.json()})}
req(used).catch(function(){return req("icon_eu")}).then(function(d){var hl=(Array.isArray(d)?d:[d]).map(function(x){return x.hourly}),ms=hl.map(function(x){return navMetrics(x)});RAN=worstOf(ms);RANL=a.value+" → "+b.value;RANB=false;raUpd()}).catch(function(){RAN=null;RANL="";RANB=false;raUpd()})}
function raUpd(){var root=document.getElementById("ra");if(!root)return;var rn=document.getElementById("ra-nav");if(rn){rn.hidden=RAK!=="nav";if(RAK==="nav"&&!RAN&&!RANB&&!window.__raNavTried){window.__raNavTried=1;var q=document.getElementById("ra-b");try{var sv=(sessionStorage.getItem("ranv")||"").split("|");if(sv.length===2){document.getElementById("ra-a").value=sv[0];q.value=sv[1]}}catch(e){}if(q.selectedIndex===0&&document.getElementById("ra-a").value==="LIRU")q.selectedIndex=1;setTimeout(raNavGo,0)}}
var m=RAK==="tg"?D.br.liru:RAK==="cons"?D.br.area:(RAN||D.br.all),r=null;try{r=m?vfrRisk(RAK,m):null}catch(e){}
var wl=r&&r.lvl!=null?r.lvl:null,wp=wl==null?0:wl,sum=wp,crit=0,why=[];
var we=document.getElementById("ra-w");if(we){we.className="of-p c"+(wl==null?0:wl);we.innerHTML=wl==null?tr2("Meteo: dati non disponibili","Weather: data not available"):'<b>'+tr2("Meteo previsto (stima del cruscotto)","Forecast weather (dashboard estimate)")+(RAK==="nav"&&RAN&&RANL?" · "+RANL:"")+'</b> <span class="rkb c'+wl+'">'+lw(wl)+'</span> · '+wp+tr2(" punti"," points")+(r.why&&r.why.length?'<br><span class="mut">'+r.why.slice(0,3).map(function(x){return tr2(x[1],x[2])}).join("; ")+'</span>':"")}
root.querySelectorAll(".rab").forEach(function(b){b.classList.toggle("on",b.dataset.k===RAK)});
root.querySelectorAll(".rop").forEach(function(o){var i=o.querySelector("input");o.classList.toggle("sel",i.checked);if(i.checked){sum+=+i.dataset.w;crit=Math.max(crit,+i.dataset.c);if(+i.dataset.w>=2)why.push({t:vtx(o.querySelector("span")),w:+i.dataset.w,q:i.name.slice(2)})}});
root.querySelectorAll(".raq").forEach(function(q){var i=q.querySelector("input"),mm=q.nextElementSibling;q.classList.toggle("on",i.checked);if(mm&&mm.classList.contains("ram"))mm.style.display=i.checked?"block":"none";if(i.checked){sum+=+i.dataset.w;if(i.dataset.c==="1")crit=Math.max(crit,1);if(+i.dataset.w>=3)why.push(vtx(q.querySelector("span")))}});
var lv=sum>=20?3:sum>=12?2:sum>=6?1:0;if(crit>=1&&lv<2)lv=2;if(crit>=2&&lv<3)lv=3;
root.querySelectorAll(".rar").forEach(function(x){x.style.display=+x.dataset.l===lv?"block":"none"});
var sc=document.getElementById("ra-sc");if(sc)sc.textContent=sum+tr2(" punti totali"," total points")+(crit>=2?tr2(" · c'è una condizione critica (temporale, visibilità o peggioramento rapido)"," · there is a critical condition (thunderstorm, visibility or rapid deterioration)"):crit?tr2(" · c'è almeno un fattore critico"," · at least one critical factor"):"");
var wy=document.getElementById("ra-why");if(wy)wy.innerHTML=why.length?'<h3>'+tr2("Elementi per la valutazione dell'istruttore · ","Elements for the instructor's assessment · ")+({tg:"Touch and go",cons:"Consolidation",nav:"Navigation"}[RAK])+'</h3><div class="s mut">'+tr2("Spunti pensati per l'istruttore, da leggere alla luce di allievo, aeromobile e attività.","Prompts designed for the instructor, to be read in light of the student, aircraft and activity.")+'</div>'+why.map(function(x){var tp=root.querySelector('.ratip[data-q="'+x.q+'"]');var ta=root.querySelector('.ratipa[data-q="'+x.q+'"][data-k="'+RAK+'"]'),ic={tg:"🛫",cons:"🎯",nav:"🧭"}[RAK];return '<div class="of-p c'+(x.w>=5?3:x.w>=3?2:1)+'"><b>'+x.t+'</b>'+(tp?'<br>'+tp.innerHTML:"")+(ta?'<div class="actip">'+ic+' '+ta.innerHTML+'</div>':"")+'</div>'}).join(""):""}
document.addEventListener("click",function(e){var rz=e.target.closest&&e.target.closest("#ra-reset");if(rz){document.querySelectorAll("#ra .rop input").forEach(function(i){i.checked=false});try{sessionStorage.removeItem("ra")}catch(x){}raUpd();var ra=document.getElementById("ra");if(ra&&ra.scrollIntoView)ra.scrollIntoView({behavior:"smooth",block:"start"});return}var b=e.target.closest&&e.target.closest(".rab");if(b){RAK=b.dataset.k;raUpd();raSave()}});
function raSave(){try{var o={ts:Date.now(),k:RAK,s:{}};document.querySelectorAll("#ra .rop input").forEach(function(i,n){if(i.checked){var g=[].slice.call(document.querySelectorAll('#ra input[name="'+i.name+'"]'));o.s[i.name]=g.indexOf(i)}});sessionStorage.setItem("ra",JSON.stringify(o))}catch(e){}}
function raRestore(){try{var o=JSON.parse(sessionStorage.getItem("ra")||"null");if(!o||Date.now()-o.ts>21600000)return;RAK=o.k||RAK;Object.keys(o.s).forEach(function(nm){var g=document.querySelectorAll('#ra input[name="'+nm+'"]');if(g[o.s[nm]])g[o.s[nm]].checked=true});raUpd()}catch(e){}}
setTimeout(function(){var a=document.getElementById("ra-a"),b=document.getElementById("ra-b");[a,b].forEach(function(e){if(e)e.addEventListener("change",function(){window.__raNavTried=1;raNavGo()})})},300);setTimeout(raRestore,400);
document.addEventListener("change",function(e){if(e.target.closest&&e.target.closest("#ra"))raUpd();raSave()});document.addEventListener("click",function(e){if(e.target.closest&&e.target.closest("#ra .rop"))setTimeout(function(){raUpd();raSave()},0)});
setTimeout(function(){try{raUpd()}catch(e){}},1200);
function bhRun(){var el=document.getElementById("bh-b");if(!el||!D.aps)return;var L0=D.aps.LIRU||[41.9519,12.4994],cp=(D.cpt||[]).map(function(q){return [q.lat,q.lon]}),
a=document.getElementById("nv-a"),b=document.getElementById("nv-b"),A=a&&D.aps[a.value],B=b&&D.aps[b.value],nv=[];
var RR=navRoute();if(RR)nv=RR.pts.map(function(p){return [p.lat,p.lon]});else nv=[[L0[0],L0[1]]].concat((D.bp||[]).filter(function(p){return p.r===50}).map(function(p){return [p.lat,p.lon]}));
var tgp=[[L0[0],L0[1]]];Object.keys(D.sb||{}).forEach(function(kk){[2.5,5].forEach(function(r){var pp=destp(L0[0],L0[1],D.sb[kk],r);tgp.push([pp[0],pp[1]])})});var sets={tg:tgp,cons:cp.length?cp:[[L0[0],L0[1]]],nav:nv},all=[].concat(sets.tg,sets.cons,sets.nav);
function req(mod){return fetch("https://api.open-meteo.com/v1/forecast?latitude="+all.map(function(p){return p[0]}).join(",")+"&longitude="+all.map(function(p){return p[1]}).join(",")+"&hourly="+NVARS+"&models="+mod+"&wind_speed_unit=kn&timezone=UTC&forecast_hours=40").then(function(r){if(!r.ok)throw new Error("HTTP "+r.status);return r.json()})}
req(D.br.best||"icon_eu").catch(function(){return req("icon_eu")}).then(function(d){var hl=(Array.isArray(d)?d:[d]).map(function(x){return x.hourly}),o=0,H={};["tg","cons","nav"].forEach(function(k){H[k]=hl.slice(o,o+sets[k].length);o+=sets[k].length});
var nk=new Date().toISOString().slice(0,13)+":00",MM={};["tg","cons","nav"].forEach(function(k){MM[k]=worstOf(H[k].map(function(h){return navMetrics(h,nk)}))});
if(MM.tg)D.br.liru=MM.tg;if(MM.cons)D.br.area=MM.cons;try{var cb=null;H.cons.forEach(function(h){var m=navMetrics(h,nk),r=vfrRisk("cons",m);if(!cb||(r.lvl||0)<cb.l)cb={l:r.lvl||0,m:m}});if(cb)D.br.cbest=cb.m}catch(e){}if(MM.nav)D.br.all=MM.nav;try{brBtns()}catch(e){}try{raUpd()}catch(e){}
var t0=new Date();t0.setUTCMinutes(0,0,0);var hrs=dayHours(14);if(!hrs.length){var be=document.getElementById("bh-b");if(be)be.innerHTML='<div class="s">'+tr2("Nessuna ora di luce nelle prossime 34 ore.","No daylight hours in the next 34 hours.")+"</div>";return}
var NM={tg:tr2("Touch and go","Touch and go"),cons:"Consolidation",nav:"Navigation"},IC={tg:"🛫",cons:"🎯",nav:"🧭"},out="",ofr="";
function loc(iso){return ("0"+new Date(iso+":00Z").getHours()).slice(-2)}
["tg","cons","nav"].forEach(function(k){var R=hrs.map(function(t){var ms=H[k].map(function(h){var j=h.time.indexOf(t);if(j<0)return null;var h1={time:[t]};NVARS.split(",").forEach(function(v){h1[v]=[h[v]?h[v][j]:null]});return navMetrics(h1,t)}).filter(Boolean),w=worstOf(ms);return {t:t,r:w?vfrRisk(k,w):{lvl:null,why:[]}}}),
ok=R.filter(function(x){return x.r.lvl!=null});if(!ok.length){out+='<div class="s">'+NM[k]+': n/d</div>';return}
var mn=Math.min.apply(null,ok.map(function(x){return x.r.lvl})),best=null,cur=null;R.forEach(function(x,i){if(x.r.lvl===mn){if(!cur)cur={s:i,e:i};else cur.e=i;if(!best||cur.e-cur.s>best.e-best.s)best={s:cur.s,e:cur.e}}else cur=null});
var bt,bc=mn;if(mn>=2)bt=tr2("Nessuna finestra buona nelle ore di luce mostrate. Il meno peggio: ","No good window in the daylight hours shown. Least bad: ");else bt=tr2("Finestra migliore: ","Best window: ");
var w1=R[best.s].t.slice(11,13),w2=("0"+((+R[best.e].t.slice(11,13)+1)%24)).slice(-2);
bt+='<b>'+w1+'–'+w2+'Z</b> ('+loc(R[best.s].t)+'–'+("0"+((+loc(R[best.e].t)+1)%24)).slice(-2)+tr2(" locali","  local")+') · '+tr2("rischio ","risk ")+lw(mn)+(best.e>best.s?' · '+(best.e-best.s+1)+' h':'');
var bad=R.filter(function(x){return x.r.lvl>=2}),bd="";if(bad.length&&mn<2){bd='<div class="s">'+tr2("Ore critiche: ","Critical hours: ")+bad.map(function(x){return x.t.slice(11,13)+"Z"}).join(", ")+(bad[0].r.why[0]?' ('+tr2(bad[0].r.why[0][1],bad[0].r.why[0][2])+')':'')+'</div>'}
var avc=bad.length&&mn<2?'<br>'+tr2("Ore critiche: ","Critical hours: ")+bad.map(function(x){return '<span class="avh">'+x.t.slice(11,13)+'Z</span>'}).join("")+(bad[0].r.why[0]?' <span class="mut">('+tr2(bad[0].r.why[0][1],bad[0].r.why[0][2])+')</span>':""):"";ofr+='<div class="of-p c'+mn+'"><b>'+IC[k]+' '+NM[k]+'</b> <span class="rkb c'+mn+'">'+lw(mn)+'</span><br>'+bt+avc+'</div>';out+='<div class="bhk" data-k="'+k+'"><b>'+IC[k]+' '+NM[k]+'</b><div class="bhs">'+R.map(function(x){return '<button class="bhc c'+(x.r.lvl==null?"n":x.r.lvl)+'" data-k="'+k+'" data-t="'+x.t+'">'+x.t.slice(11,13)+'</button>'}).join("")+'</div></div>'});
var oe=document.getElementById("of-rec");if(oe)oe.innerHTML=ofr;var oo=document.getElementById("of-orog");if(oo)oo.innerHTML=orogBlock(MM.tg||D.br.liru,[[L0[0],L0[1]]],"LIRU");
el.innerHTML=out+'<div class="s mut">'+tr2("Basato su "+(D.br.bestName||"modello")+". Per Navigation usa la rotta scelta più sotto (o l’area a 50 NM da LIRU). È una stima: decide sempre l’istruttore.","Based on "+(D.br.bestName||"model")+". Navigation uses the route chosen below (or the 50 NM area around LIRU). Estimate only: the instructor always decides.")+'</div>';
if(BRK&&typeof BRR==="function")try{BRR()}catch(e){}
}).catch(function(e){el.innerHTML='<div class="s">'+tr2("Dati non disponibili: ","Data not available: ")+esc(e&&e.message||e)+'</div>'})}
if(document.readyState==="loading")document.addEventListener("DOMContentLoaded",initBr);else initBr();
setTimeout(bhRun,600);(function(){var x=document.getElementById("nv-a"),y=document.getElementById("nv-b");[x,y].forEach(function(e){if(e)e.addEventListener("change",bhRun)})})();
map.createPane("cpp").style.zIndex=440;var CPL=L.layerGroup().addTo(map),PRB=null;
(D.cpt||[]).forEach(function(q){var m=L.circleMarker([q.lat,q.lon],{pane:"cpp",radius:6,color:"#fff",weight:2,fillColor:"#2aa8e0",fillOpacity:1,bubblingMouseEvents:false}).addTo(CPL);m.bindTooltip(q.n,{permanent:true,direction:"right",offset:[6,0],className:"loc"});m.on("click",function(){probe(q.lat,q.lon,q.n,q.id,"cons")})});
function ptsChg(){cplSync();if(this.checked){["czt","czc","czn"].forEach(function(id){if($(id))$(id).checked=false});ZON.tg=ZON.co=ZON.nv=false;document.querySelectorAll("#trsel button[data-m]").forEach(function(b){b.classList.remove("on")});if(fr.length)show(ix)}try{wnDomSync()}catch(e){}}
$("ccp").onchange=ptsChg;[["czt","tg"],["czc","co"],["czn","nv"]].forEach(function(q){var e=$(q[0]);if(!e)return;ZON[q[1]]=e.checked;e.onchange=function(){ZON[q[1]]=this.checked;if(fr.length)show(ix);try{wnDomSync()}catch(er){}}});
function bestHrs(h,id){var sl=[];dayHours(14).forEach(function(t){var jj=h.time.indexOf(t);if(jj<0)return;sl.push({t:t,l:vfrRisk("cons",hourM(h,jj)).lvl||0})});if(!sl.length)return "";
var mn=Math.min.apply(null,sl.map(function(x){return x.l})),bi=-1,bl=0,ci=-1,cl=0;sl.forEach(function(x,i){if(x.l===mn){if(ci<0){ci=i;cl=0}cl++;if(cl>bl){bl=cl;bi=ci}}else ci=-1});
var tx0=bi>=0?(tr2("Ore migliori: ","Best hours: ")+sl[bi].t.slice(11,13)+"–"+("0"+((+sl[bi+bl-1].t.slice(11,13)+1)%24)).slice(-2)+"Z · "+[tr2("attività possibile","activity possible"),tr2("limitata","limited"),tr2("limitata","limited"),tr2("non possibile","not possible")][mn]):"";
return '<div class="s"><b>'+tx0+'</b></div><div class="pbr">'+sl.map(function(x){return '<span class="pbh c'+x.l+'">'+x.t.slice(11,13)+'</span>'}).join("")+'</div><button type="button" class="pbtn" data-act="cons" data-id="'+esc(id)+'">'+tr2("Apri briefing Consolidamento","Open Consolidation briefing")+'</button>'}
function pcl(v,a,b,c){return v==null?0:v>=c?3:v>=b?2:v>=a?1:0}
function phW(c){if(!c)return tr2("nessun fenomeno","no significant weather");var s=c.charAt(0)==="-"?tr2("debole ","light "):c.charAt(0)==="+"?tr2("forte ","heavy "):"",b=c.replace(/^[-+]/,""),m={RA:["pioggia","rain"],DZ:["pioggerella","drizzle"],SHRA:["rovesci di pioggia","rain showers"],TSRA:["temporali con pioggia","thunderstorms with rain"],TSGR:["temporali con grandine","thunderstorms with hail"],SN:["neve","snow"],SHSN:["rovesci di neve","snow showers"],FG:["nebbia","fog"],GR:["grandine","hail"],FZRA:["pioggia congelantesi","freezing rain"]}[b];return s+(m?tr2(m[0],m[1]):b)}
function prbBody(m,wd,key){var R=Math.round,w=m.wind||0,gu=m.gust||0,cv=Math.max(m.lo||0,m.mi||0,m.hi||0),vk=m.vis==null?null:m.vis/1000,sp=(m.spr==null)?null:m.spr,hh=key.slice(11,13)+"Z",
cod=m.code||"NIL",nb=function(v){return v==null?"n/d":R(v)+"%"},
blk=[[tr2("Fenomeno","Phenomenon"),cod,m.code?codeLvl(m.code):0],[tr2("Vento","Wind"),(wd==null?"":cmp8(wd)+" ")+R(w)+" kt",pcl(w,15,25,35)],[tr2("Raffiche","Gusts"),R(gu)+" kt",pcl(gu,20,30,40)],["CAPE",R(m.cape||0)+" J/kg",pcl(m.cape||0,300,1000,2000)],
[tr2("Pioggia","Rain"),(m.precip||0).toFixed(1)+" mm/h",pcl(m.precip||0,.5,2,5)],[tr2("Temp / Td","Temp / Td"),(m.temp==null?"n/d":R(m.temp))+"° / "+(sp==null||m.temp==null?"n/d":R(m.temp-sp))+"°",sp!=null&&sp<=2?1:0],
[tr2("Nubi b/m/a","Cloud l/m/h"),nb(m.lo)+" / "+nb(m.mi)+" / "+nb(m.hi),0],[tr2("Base nubi","Cloud base"),m.base==null?"n/d":"~"+m.base+" ft",(m.lo||0)>=50&&m.base!=null?(m.base<500?3:m.base<1000?2:m.base<1500?1:0):0],
[tr2("Visibilità","Visibility"),vk==null?"n/d":vk.toFixed(1)+" km",vk==null?0:vk<1.5?3:vk<3?2:vk<5?1:0],[tr2("Zero termico","Freezing lvl"),m.frz==null?"n/d":m.frz+" ft",0]],
bl='<div class="pbks">'+blk.map(function(x){return '<div class="pbk c'+x[2]+'"><small>'+x[0]+'</small><b>'+x[1]+'</b></div>'}).join("")+'</div>',
sky=cv<10?tr2("sereno","clear"):cv<40?tr2("poco nuvoloso","few clouds"):cv<70?tr2("parzialmente nuvoloso","partly cloudy"):cv<90?tr2("molto nuvoloso","mostly cloudy"):tr2("coperto","overcast"),
wtx=w<=4?tr2("vento calmo","calm wind"):tr2("vento "+(w<=10?"debole":w<=17?"moderato":w<=25?"sostenuto":"forte")+(wd==null?"":" da "+cmp8(wd))+" a "+R(w)+" kt","wind "+(w<=10?"light":w<=17?"moderate":w<=25?"fresh":"strong")+(wd==null?"":" from "+cmp8(wd))+" at "+R(w)+" kt")+(gu-w>=8?tr2(", con raffiche fino a "+R(gu)+" kt",", gusting to "+R(gu)+" kt"):""),
tx=tr2("Alle "+hh+": ","At "+hh+": ")+"<b>"+phW(m.code)+"</b>. "+tr2("Cielo ","Sky ")+sky+((m.lo||0)>=50&&m.base!=null?tr2(", base delle nubi basse intorno a "+m.base+" ft",", low cloud base around "+m.base+" ft"):"")+". "+wtx.charAt(0).toUpperCase()+wtx.slice(1)+". "
+(vk==null?"":tr2("Visibilità "+(vk<1.5?"molto ridotta":vk<5?"ridotta":"buona")+" ("+vk.toFixed(1)+" km). ","Visibility "+(vk<1.5?"very poor":vk<5?"reduced":"good")+" ("+vk.toFixed(1)+" km). "))
+((m.cape||0)>=300?tr2("Instabilità "+(m.cape<1000?"moderata":m.cape<2000?"elevata":"molto elevata")+" (CAPE "+R(m.cape)+" J/kg). ","Instability "+(m.cape<1000?"moderate":m.cape<2000?"high":"very high")+" (CAPE "+R(m.cape)+" J/kg). "):"")
+(m.temp==null?"":tr2("Temperatura "+R(m.temp)+"°"+(sp==null?"":", punto di rugiada "+R(m.temp-sp)+"°"+(sp<=2?" (spread ridotto: possibili foschia o nebbia)":""))+". ","Temperature "+R(m.temp)+"°"+(sp==null?"":", dew point "+R(m.temp-sp)+"°"+(sp<=2?" (small spread: mist or fog possible)":""))+". "))
+(m.frz==null?"":tr2("Zero termico a "+m.frz+" ft.","Freezing level at "+m.frz+" ft."));
return '<div class="pvw"><button type="button" class="pvb on" data-v="t">'+tr2("Testuale","Text")+'</button><button type="button" class="pvb" data-v="b">'+tr2("Blocchi","Blocks")+'</button></div><div class="pv pv-t">'+tx+'</div><div class="pv pv-b" hidden>'+bl+'</div>'}
function bindPop(p){}
map.getContainer().addEventListener("click",function(ev){var t=ev.target&&ev.target.closest?ev.target.closest(".pvb,[data-act]"):null;if(!t)return;ev.stopPropagation();ev.preventDefault();var pp=t.closest(".leaflet-popup");
if(t.classList.contains("pvb")){var v=t.getAttribute("data-v");pp.querySelectorAll(".pvb").forEach(function(x){x.classList.toggle("on",x===t)});pp.querySelector(".pv-t").hidden=v!=="t";pp.querySelector(".pv-b").hidden=v!=="b";return}
var a=t.getAttribute("data-act"),i=t.getAttribute("data-id");map.closePopup();if(a==="cons"){openBr("cons");CSEL=i}else if(a==="w"||a==="d"||a==="x")navAdd(i,a);else if(a==="tg")openBr("tg")},true);
function probe(lat,lon,name,id,kind){var key=(ix>=nr&&FT[ix-nr])?FT[ix-nr]:new Date().toISOString().slice(0,13)+":00",hd='<div class="prh">'+(name?'<b>'+esc(name)+'</b> · ':'')+key.slice(11,16)+"Z</div>";
if(PRB)map.closePopup(PRB);PRB=L.popup({maxWidth:290,className:"prb",closeOnClick:false}).setLatLng([lat,lon]).setContent(hd+'<div class="s">'+tr2("Carico i valori…","Loading values…")+'</div>').openOn(map);
function rq(m){return fetch("https://api.open-meteo.com/v1/forecast?latitude="+lat.toFixed(3)+"&longitude="+lon.toFixed(3)+"&hourly="+NVARS+"&models="+m+"&wind_speed_unit=kn&timezone=UTC&forecast_hours=40").then(function(r){if(!r.ok)throw new Error("HTTP "+r.status);return r.json()})}
rq(D.br.best||"icon_eu").catch(function(){return rq("icon_eu")}).then(function(d){var h=d.hourly,j=h.time.indexOf(key);if(j<0)j=0;var m=hourM(h,j),wd=h.wind_direction_10m?h.wind_direction_10m[j]:null,btn="";
if(kind==="nav"){var inW=NWP.some(function(w){return w.id===id});btn='<div class="pbac"><button type="button" class="pbtn" data-act="w" data-id="'+esc(id)+'">'+tr2("➕ Punto intermedio","➕ Waypoint")+'</button><button type="button" class="pbtn" data-act="d" data-id="'+esc(id)+'">'+tr2("🏁 Destinazione","🏁 Destination")+'</button>'+(inW||(NDEST&&NDEST.id===id)?'<button type="button" class="pbtn alt" data-act="x" data-id="'+esc(id)+'">'+tr2("✕ Rimuovi","✕ Remove")+'</button>':"")+'</div>'}
PRB.setContent(hd+prbBody(m,wd,key)+(id&&kind==="cons"?bestHrs(h,id):"")+btn+'<div class="s">'+tr2("Modello ","Model ")+esc(D.mi&&D.mi.name||"")+tr2(" · stima, non ufficiale"," · estimate, unofficial")+'</div>');bindPop(PRB)}).catch(function(e){PRB.setContent(hd+'<div class="s">'+tr2("Dati non disponibili: ","Data not available: ")+esc(e&&e.message||e)+'</div>')})}

function fitMap(){var ab=document.querySelector(".appbar"),tb=document.querySelector(".tabbar");if(!ab||!tb)return;var tbh=tb.getBoundingClientRect().top>window.innerHeight/2?(getComputedStyle(ab).position==="fixed"?Math.round(window.innerHeight-tb.getBoundingClientRect().top):tb.offsetHeight):0,H=Math.max(300,window.innerHeight-(getComputedStyle(ab).position==="fixed"?0:ab.getBoundingClientRect().bottom+tbh+2)),r=document.documentElement.style;r.setProperty("--mh",H+"px");r.setProperty("--tbh",tbh+"px");var dk=document.getElementById("dock");if(dk)r.setProperty("--shh",dk.offsetHeight+"px");setTimeout(function(){map.invalidateSize(false)},50)}
(function(){var b=document.getElementById("mnb");if(!b)return;b.addEventListener("click",function(e){e.stopPropagation();document.body.classList.toggle("hopen");b.textContent=document.body.classList.contains("hopen")?"✕":"☰"});document.addEventListener("click",function(e){if(!document.body.classList.contains("hopen"))return;if(e.target.closest&&(e.target.closest(".appbar")||e.target.closest("#mnb")))return;document.body.classList.remove("hopen");b.textContent="☰"},true);window.addEventListener("resize",function(){setTimeout(function(){if(typeof fitMap==="function")fitMap()},120)});if(document.fonts&&document.fonts.ready)document.fonts.ready.then(function(){if(typeof fitMap==="function")fitMap()});setTimeout(function(){if(typeof fitMap==="function")fitMap()},1500);var hT=null,hS=false,hP=setInterval(function(){var m0=document.getElementById("t-map");if(hS||!m0||!m0.classList.contains("on"))return;hS=true;clearInterval(hP);document.body.classList.add("hopen");b.textContent="✕";hT=setTimeout(function(){document.body.classList.remove("hopen");b.textContent="☰"},10000);["click","touchstart"].forEach(function(ev){document.addEventListener(ev,function(){if(hT){clearTimeout(hT);hT=null}},true)})},400);})();
window.addEventListener("resize",fitMap);window.__fitMap=fitMap;setTimeout(fitMap,100);setTimeout(fitMap,800);
(function(){function f(){if(typeof fitMap==="function")try{fitMap()}catch(e){}}window.addEventListener("load",function(){setTimeout(f,100)});window.addEventListener("resize",f);if(window.ResizeObserver){var a=document.querySelector(".appbar");if(a)new ResizeObserver(f).observe(a)}})();
function dockInit(){var dk=document.getElementById("dock"),h=document.getElementById("dk-h");if(!dk||!h)return;h.onclick=function(){dk.classList.toggle("open");setTimeout(fitMap,60)};
function setP(p){dk.querySelectorAll(".dk-t").forEach(function(b){b.classList.toggle("on",b.getAttribute("data-p")===p)});var bk=document.getElementById("dk-back");if(bk)bk.onclick=function(){dk.classList.remove("open");setTimeout(fitMap,60)};var a=document.getElementById("dk-pm"),b2=document.getElementById("dk-pt");var c3=document.getElementById("dk-ps");if(a)a.hidden=p!=="m";if(b2)b2.hidden=p!=="t";if(c3)c3.hidden=p!=="s";dk.setAttribute("data-p",p)}
window.__dockOpen=function(p){if(p)setP(p);dk.classList.add("open");setTimeout(fitMap,60)};
dk.querySelectorAll(".dk-t").forEach(function(b){b.onclick=function(){var p=b.getAttribute("data-p");if(dk.classList.contains("open")&&dk.getAttribute("data-p")===p){dk.classList.remove("open")}else{setP(p);dk.classList.add("open")}setTimeout(fitMap,60)}});dk.setAttribute("data-p","m");if(window.ResizeObserver)new ResizeObserver(fitMap).observe(dk);
var al=document.getElementById("aptl"),da=document.getElementById("dk-a");if(al&&da&&window.MutationObserver){var f=function(){da.textContent=al.textContent};f();new MutationObserver(f).observe(al,{childList:true,characterData:true,subtree:true})}}
if(document.readyState==="loading")document.addEventListener("DOMContentLoaded",dockInit);else dockInit();
var NWP=[],NDEST=null,NPL=L.layerGroup(),CIRC=null,NSEL=false,NVM={},NSL=L.layerGroup();
function navRoute(){var a=$("nv-a").value,b=$("nv-b").value,A=D.aps[a],B=D.aps[b];if(!A)return null;var end=NDEST?{n:NDEST.n,ll:[NDEST.lat,NDEST.lon]}:(B?{n:b,ll:B}:null);if(!end)return null;
var v=[{n:a,ll:A}].concat(NWP.map(function(w){return {n:w.n,ll:[w.lat,w.lon]}})).concat([end]);
if(v.length===2&&nmD(v[0].ll[0],v[0].ll[1],v[1].ll[0],v[1].ll[1])<1)return null;
var pts=[];v.forEach(function(q,i){pts.push({lat:+q.ll[0].toFixed(3),lon:+q.ll[1].toFixed(3),n:q.n,k:i===0?"dep":i===v.length-1?"arr":"wp"});
if(i<v.length-1){var nx=v[i+1],Ld=nmD(q.ll[0],q.ll[1],nx.ll[0],nx.ll[1]),mm=Math.max(1,Math.min(3,Math.round(Ld/35)));for(var t=1;t<=mm;t++){var f=t/(mm+1);pts.push({lat:+(q.ll[0]+(nx.ll[0]-q.ll[0])*f).toFixed(3),lon:+(q.ll[1]+(nx.ll[1]-q.ll[1])*f).toFixed(3),n:"",k:"mid"})}}});
return {a:a,b:end.n,v:v,pts:pts,bAp:!NDEST&&!!B}}
function navWUpd(){var el=$("nv-w");if(!el)return;var h="";NWP.forEach(function(w,i){h+='<span class="nwc" data-i="'+i+'">'+(i+1)+". "+esc(w.n)+' ✕</span>'});if(NDEST)h+='<span class="nwc d" data-i="d">🏁 '+esc(NDEST.n)+' ✕</span>';
el.innerHTML=(h?'<b>'+tr2("Punti: ","Points: ")+'</b>'+h+'<span class="nwc c" data-i="c">'+tr2("svuota","clear")+'</span>':"")+'<div class="s">'+tr2("Usa «Scegli punti intermedi» per sceglierli sulla mappa. Con partenza e arrivo sullo stesso aeroporto aggiungi almeno un punto.","Use “Choose intermediate points” to pick them on the map. With the same departure and arrival airport add at least one point.")+'</div>';
el.querySelectorAll(".nwc").forEach(function(c){c.onclick=function(){var i=c.getAttribute("data-i");if(i==="c"){NWP=[];NDEST=null}else if(i==="d")NDEST=null;else NWP.splice(+i,1);navWUpd();if(BRK==="nav")navGo()}})}
function navAdd(id,act){var q=(D.nwp||[]).filter(function(x){return x.id===id})[0];if(!q)return;if(act==="x"){NWP=NWP.filter(function(w){return w.id!==id});if(NDEST&&NDEST.id===id)NDEST=null}
else if(act==="d"){NDEST=q;NWP=NWP.filter(function(w){return w.id!==id})}else if(!NWP.some(function(w){return w.id===id})){if(NDEST&&NDEST.id===id)NDEST=null;NWP.push(q)}
navWUpd();window.__stay=1;try{if(BRK!=="nav")openBr("nav");else navGo()}finally{window.__stay=0}}
(D.nwp||[]).forEach(function(q){var m=L.marker([q.lat,q.lon],{pane:"cpp",bubblingMouseEvents:false,icon:L.divIcon({className:"nvp",iconSize:[16,16],html:"<i></i>"})}).addTo(NPL);m.bindTooltip(q.n,{permanent:true,direction:"right",offset:[8,0],className:"nvl"});NVM[q.id]=m;m.on("click",function(){if(NSEL){navTog(q.id);return}probe(q.lat,q.lon,q.n,q.id,"nav")})});
var RC=RM;CIRC=L.circle(RC,{pane:"cpp",radius:2.5*1852,color:"#ffd166",weight:3,dashArray:"5 5",fillColor:"#ffd166",fillOpacity:.06,bubblingMouseEvents:false});
CIRC.bindTooltip(tr2("Circuiti","Circuits"),{permanent:false,direction:"top",className:"nvl"});
CIRC.on("click",function(){if(!NSEL&&!BRK){apPop("LIRU",RC);return}var p=L.popup({className:"prb",closeOnClick:false,maxWidth:240}).setLatLng(RC).setContent('<div class="prh"><b>'+tr2("Training","Training")+'</b></div><div class="s">'+tr2("Area del circuito di traffico di LIRU (~2,5 NM): touch and go.","LIRU traffic circuit area (~2.5 NM): touch and go.")+'</div><div class="pbac"><button type="button" class="pbtn" data-act="tg" data-id="">'+tr2("Apri briefing Touch and go","Open Touch and go briefing")+'</button></div>').openOn(map);bindPop(p)});
function cplSync(){var inMap=MC.parentNode&&MC.parentNode.id==="t-map",on=inMap&&$("ccp")&&$("ccp").checked,np=inMap&&$("cnp")&&$("cnp").checked;if(on&&!map.hasLayer(CPL))CPL.addTo(map);if(!on&&map.hasLayer(CPL))map.removeLayer(CPL);
if(np&&!map.hasLayer(NPL))NPL.addTo(map);if(!np&&map.hasLayer(NPL))map.removeLayer(NPL);var ci=inMap&&!APM;if(ci&&!map.hasLayer(CIRC))CIRC.addTo(map);if(!ci&&map.hasLayer(CIRC))map.removeLayer(CIRC)}
$("cnp").onchange=ptsChg;
var GNL=L.layerGroup(),GD=null,GDt=0,GRt=0,GBUSY=0,GERR="",GBASIC=0,GCHIP=document.createElement("div");
GCHIP.className="gn-chip";GCHIP.hidden=true;GCHIP.onclick=function(e){e.stopPropagation();var mb=e.target.closest&&e.target.closest(".gn-m button");if(mb){GMODE=+mb.getAttribute("data-m");genDraw();return}GCHIP.classList.toggle("open");var i=GCHIP.querySelector("i");if(i)i.textContent=GCHIP.classList.contains("open")?"▴":"▾"};map.getContainer().appendChild(GCHIP);
map.createPane("gnp");map.getPane("gnp").style.zIndex=412;map.getPane("gnp").style.pointerEvents="none";
var GNTG=[{n:"a",lat:C[0]+.3,lon:C[1]-.4},{n:"b",lat:C[0]-.3,lon:C[1]+.4}],GN=7,GLA=.83,GLO=1.12;
function gnOn(){var e=$("cgn");return !!(e&&e.checked&&MC.parentNode&&MC.parentNode.id==="t-map")}
function gnPts(){var P=[];for(var i=0;i<GN;i++)for(var j=0;j<GN;j++)P.push([+(C[0]+GLA*(1-2*i/(GN-1))).toFixed(3),+(C[1]-GLO+2*GLO*j/(GN-1)).toFixed(3)]);return P}
function gnFetch(){if(GBUSY)return;GBUSY=1;var P=gnPts(),vs=GBASIC?"cape,precipitation,temperature_2m,dew_point_2m,wind_speed_10m,wind_direction_10m":"cape,convective_inhibition,lifted_index,precipitation,temperature_2m,dew_point_2m,wind_speed_10m,wind_direction_10m",
u="https://api.open-meteo.com/v1/forecast?latitude="+P.map(function(p){return p[0]}).join(",")+"&longitude="+P.map(function(p){return p[1]}).join(",")+"&hourly="+vs+"&wind_speed_unit=ms&timezone=UTC&forecast_hours=30";
fetch(u).then(function(r){if(!r.ok)throw new Error("HTTP "+r.status);return r.json()}).then(function(d){if(!Array.isArray(d))d=[d];if(d.length!==P.length||!d[0].hourly)throw new Error("griglia incompleta");GD={P:P,d:d,t:d[0].hourly.time};GDt=Date.now();GERR="";GBUSY=0;genDraw();try{ncRebuild()}catch(e){}}).catch(function(e){GBUSY=0;if(!GBASIC){GBASIC=1;gnFetch();return}GERR=String(e&&e.message||e);genDraw()})}
var GMODE=0;
function gnPers(k){var n=GN*GN,H=new Float32Array(n),best=0,alive=[],q,j;for(q=0;q<n;q++)alive[q]=1;for(j=k;j<GD.t.length;j++){var S=gnScore(j).S;var any=0;for(q=0;q<n;q++){if(alive[q]&&S[q]>=.2){H[q]++;any=1}else alive[q]=0}if(!any)break}return H}
function gnCen(k){var S=gnScore(k).S,n=GN,sw=0,sa=0,so=0;for(var i=0;i<n;i++)for(var j=0;j<n;j++){var v=S[i*n+j];if(v>=.2){sw+=v;sa+=v*(C[0]+GLA*(1-2*i/(n-1)));so+=v*(C[1]-GLO+2*GLO*j/(n-1))}}return sw>0?[sa/sw,so/sw]:null}
function gnMove(k){var d=Math.min(2,GD.t.length-1-k);if(d<1)return null;var a=gnCen(k),b=gnCen(k+d);if(!a||!b)return null;var dLa=(b[0]-a[0])*60/d,dLo=(b[1]-a[1])*60*Math.cos(a[0]*Math.PI/180)/d,kt=Math.hypot(dLa,dLo);return {kt:kt,b:(Math.atan2(dLo,dLa)*180/Math.PI+360)%360,dLa:dLa,dLo:dLo}}
function gnClamp(x,a,b){return x<a?a:x>b?b:x}
function gnScore(k){var P=GD.P,n=GN,N=n*n,U=[],V=[],E=[],T=[],Td=[],CA=[],CI=[],LI=[],PR=[],hr=+GD.t[k].slice(11,13),g=function(v,i){var a=GD.d[i].hourly[v];return a&&a[k]!=null?a[k]:null};
for(var i=0;i<N;i++){var w=g("wind_speed_10m",i),dr=g("wind_direction_10m",i);U[i]=(w==null||dr==null)?0:-w*Math.sin(dr*Math.PI/180);V[i]=(w==null||dr==null)?0:-w*Math.cos(dr*Math.PI/180);E[i]=GD.d[i].elevation||0;T[i]=g("temperature_2m",i);Td[i]=g("dew_point_2m",i);CA[i]=g("cape",i)||0;CI[i]=Math.abs(g("convective_inhibition",i)||0);LI[i]=g("lifted_index",i);PR[i]=g("precipitation",i)||0}
var dx=2*GLO*111000*Math.cos(C[0]*Math.PI/180)/(n-1),dy=2*GLA*111000/(n-1),ix=function(i,j){i=gnClamp(i,0,n-1);j=gnClamp(j,0,n-1);return i*n+j},S=[],mx=-1,mi=0;
for(var i2=0;i2<n;i2++)for(var j2=0;j2<n;j2++){var q=i2*n+j2,dudx=(U[ix(i2,j2+1)]-U[ix(i2,j2-1)])/(2*dx),dvdy=(V[ix(i2-1,j2)]-V[ix(i2+1,j2)])/(2*dy),conv=gnClamp(-(dudx+dvdy)/2e-4,0,1),
dzdx=(E[ix(i2,j2+1)]-E[ix(i2,j2-1)])/(2*dx),dzdy=(E[ix(i2-1,j2)]-E[ix(i2+1,j2)])/(2*dy),orog=gnClamp((U[q]*dzdx+V[q]*dzdy)/.6,0,1),
inst=gnClamp(CA[q]/1500,0,1);if(LI[q]!=null&&CA[q]>50)inst=Math.max(inst,gnClamp(-LI[q]/6,0,1)*.7);
var cinf=1-.7*gnClamp(CI[q]/150,0,1),sp=(T[q]==null||Td[q]==null)?8:T[q]-Td[q],moist=gnClamp((8-sp)/8,0,1),md=0;
[[i2-1,j2],[i2+1,j2],[i2,j2-1],[i2,j2+1]].forEach(function(a){var o=T[ix(a[0],a[1])];if(o!=null&&T[q]!=null)md=Math.max(md,Math.abs(o-T[q]))});
var tgr=gnClamp(md/2.5,0,1)*((hr>=8&&hr<=17)?1:.3),gate=Math.min(1,inst*4),s=.40*inst*cinf+gate*(.25*conv+.15*orog+.10*moist+.10*tgr);s=Math.max(s,gnClamp(PR[q]/2.5,0,1)*.62);S[q]=s;if(s>mx){mx=s;mi=q}}
return {S:S,mx:mx,mi:mi}}
function gnKey(){var key=(ix>=nr&&FT[ix-nr])?FT[ix-nr]:null,k=key?GD.t.indexOf(key):-1;if(k<0){var nowk=new Date().toISOString().slice(0,13)+":00";k=GD.t.indexOf(nowk);if(k<0)k=0}return k}
function gnLbl(s){return s<.2?tr2("bassa","low"):s<.4?tr2("moderata","moderate"):s<.6?tr2("alta","high"):tr2("molto alta","very high")}
function gnBrg(a,b){var dLa=b[0]-a[0],dLo=(b[1]-a[1])*Math.cos(a[0]*Math.PI/180);return {d:Math.round(Math.hypot(dLa,dLo)*60),b:(Math.atan2(dLo,dLa)*180/Math.PI+360)%360}}
function gnCmp(b){return ["N","NE","E","SE","S","SW","W","NW"][Math.round(b/45)%8]}
function genDraw(){GNL.clearLayers();if(!gnOn()){GCHIP.hidden=true;return}
var parts=[],R=window.__genR,SH="",SL=0;
if(GD){var k=gnKey(),sc=gnScore(k),n=GN,M=13,PH=gnPers(k),FLD=GMODE?PH:sc.S,Sg=function(i,j){return FLD[gnClamp(i,0,n-1)*n+gnClamp(j,0,n-1)]};
for(var a=0;a<M;a++)for(var b=0;b<M;b++){var fi=a*(n-1)/(M-1),fj=b*(n-1)/(M-1),i0=Math.floor(fi),j0=Math.floor(fj),ti=fi-i0,tj=fj-j0,v=Sg(i0,j0)*(1-ti)*(1-tj)+Sg(i0+1,j0)*ti*(1-tj)+Sg(i0,j0+1)*(1-ti)*tj+Sg(i0+1,j0+1)*ti*tj;
if(v<(GMODE?.5:.2))continue;var la=C[0]+GLA*(1-2*a/(M-1)),lo=C[1]-GLO+2*GLO*b/(M-1),hl=GLA/(M-1),hw=GLO/(M-1),col=GMODE?(v<2?"#ffd60a":v<4?"#ff8c1a":"#e5202e"):(v<.4?"#ffd60a":v<.6?"#ff8c1a":"#e5202e");
L.rectangle([[la-hl,lo-hw],[la+hl,lo+hw]],{pane:"gnp",stroke:false,className:col==="#e5202e"?"gn-blink":"",fillColor:col,fillOpacity:GMODE?(v<2?.30:v<4?.40:.5):(v<.4?.30:v<.6?.40:.5),interactive:false}).addTo(GNL)}
var P=GD.P[sc.mi],br=gnBrg(C,P);SL=sc.mx<.2?0:sc.mx<.4?1:sc.mx<.6?2:3;var HP=PH[sc.mi]||0;SH=sc.mx<.2?tr2("bassa","low"):gnLbl(sc.mx)+" · ~"+HP+" h";
parts.push(tr2("Modello ","Model ")+GD.t[k].slice(11,13)+"Z: "+(sc.mx<.2?tr2("propensione all'innesco bassa","initiation likelihood low"):tr2("propensione ","likelihood ")+gnLbl(sc.mx)+tr2(" · massima a "," · highest at ")+br.d+" NM "+gnCmp(br.b)+" LIRU"+" · "+tr2("permanenza ~","persistence ~")+HP+" h"))
if(sc.mx>=.2){L.marker(P,{pane:"gnp",interactive:false,icon:L.divIcon({className:"",iconSize:[0,0],html:'<div class="gn-star">★</div>'})}).addTo(GNL);
var MV=gnMove(k);if(MV&&MV.kt>=1.5){var e3=[P[0]+MV.dLa/60*1.5,P[1]+MV.dLo/60*1.5/Math.cos(P[0]*Math.PI/180)];L.polyline([P,e3],{pane:"cpp",color:"#fff",weight:4,opacity:.9,interactive:false}).addTo(GNL);L.polyline([P,e3],{pane:"cpp",color:"#e5202e",weight:2.2,interactive:false}).addTo(GNL);L.marker(e3,{pane:"cpp",interactive:false,icon:L.divIcon({className:"",iconSize:[0,0],html:window.__ahd(MV.b,"#e5202e","#fff")})}).addTo(GNL);parts.push(tr2("si sposta verso ","moving toward ")+gnCmp(MV.b)+" ~"+Math.round(MV.kt)+" kt")}else if(MV)parts.push(tr2("quasi stazionaria","nearly stationary"))}}
else parts.push(GERR?tr2("Modello non disponibile: ","Model not available: ")+GERR:tr2("Modello: carico…","Model: loading…"));
if(R&&R.CL&&!TSEL){R.EV.forEach(function(e){if(e.age>130)return;L.circleMarker([e.lat,e.lon],{pane:"cpp",radius:6,color:"#fff",weight:1,fillColor:"#ff6b00",fillOpacity:Math.max(.25,1-e.age/130),bubblingMouseEvents:false}).bindTooltip(tr2("età ","age ")+Math.round(e.age)+" min",{direction:"top"}).addTo(GNL)});
R.CL.forEach(function(c){L.circle([c.lat,c.lon],{pane:"cpp",radius:Math.max(3,c.r)*1000,color:"#ff6b00",weight:2,dashArray:"5 4",fillColor:"#ff6b00",fillOpacity:.12,bubblingMouseEvents:false}).bindTooltip(tr2("Innesco ×","Initiation ×")+c.fr,{permanent:true,direction:"top",className:"nvl"}).addTo(GNL);
if(R.dir!=null&&R.vk>=4){var bt=(R.dir+180)%360,dist=R.vk*1.852*.5,ang=bt*Math.PI/180,e2=[c.lat+dist/111*Math.cos(ang),c.lon+dist/111/Math.cos(c.lat*Math.PI/180)*Math.sin(ang)];
L.polyline([[c.lat,c.lon],e2],{pane:"cpp",color:"#ff6b00",weight:3,dashArray:"2 6",interactive:false}).addTo(GNL);L.circle(e2,{pane:"cpp",radius:Math.max(3,c.r)*1000,color:"#ff6b00",weight:1,dashArray:"2 6",fill:false,interactive:false}).bindTooltip("+30′",{permanent:true,direction:"bottom",className:"nvl"}).addTo(GNL)}});
parts.push(tr2("Radar: ","Radar: ")+(R.CL.length?R.CL.length+tr2(" zona/e di innesco"," initiation zone(s)"):tr2("nessuna zona ricorrente","no recurrent zone"))+(R.EV&&R.EV.length?" · "+R.EV.length+tr2(" nascite recenti"," recent births"):""))}
else parts.push(TSEL?tr2("Radar: solo per l'ora attuale","Radar: current time only"):window.__genRerr?tr2("Radar non disponibile","Radar not available"):tr2("Radar: analisi in corso…","Radar: analysing…"));
var FS="",PK="";if(GD){var k0=gnKey(),pm=-1,pk=k0;FS='<div class="gn-f"><b>'+tr2("Previsione genesi","Genesis forecast")+'</b><div class="gn-fs">';for(var kk=k0;kk<Math.min(GD.t.length,k0+9);kk++){var mxk=gnScore(kk).mx,cl=mxk<.2?0:mxk<.4?1:mxk<.6?2:3;if(mxk>pm){pm=mxk;pk=kk}FS+='<span class="f'+cl+(kk===k0?" now":"")+'"><i>'+GD.t[kk].slice(11,13)+'</i></span>'}FS+='</div></div>';PK=pm<.2?tr2("nessuna genesi prevista nelle prossime ore","no genesis expected in the next hours"):tr2("picco ","peak ")+GD.t[pk].slice(11,13)+"Z · "+gnLbl(pm)}
var op=GCHIP.classList.contains("open");GCHIP.className="gn-chip g"+SL+(op?" open":"");GCHIP.innerHTML='<div class="gn-h"><span class="gn-d0"></span><b>'+tr2("Genesi Fenomeni","Phenomena genesis")+'</b><span class="gn-l">'+(SH||"…")+'</span><i>'+(op?"▴":"▾")+'</i></div><div class="gn-b"><div class="gn-m"><button type="button" data-m="0" class="'+(GMODE?"":"on")+'">'+tr2("Intensità","Intensity")+'</button><button type="button" data-m="1" class="'+(GMODE?"on":"")+'">'+tr2("Permanenza","Persistence")+'</button></div>'+parts.join("<br>")+FS+(PK?'<div class="gn-pk">'+PK+'</div>':"")+'<span class="gn-s">'+tr2("Stima non ufficiale","Unofficial estimate")+'</span></div>';GCHIP.hidden=false}
function gnRadar(){if(Date.now()-GRt<240000)return;GRt=Date.now();window.__genRerr=0;try{rdrRun(GNTG,function(h){if(h&&h.indexOf("non disponibile")>=0&&h.indexOf("Radar not")<0&&!window.__genR)window.__genRerr=1;if(h&&/Radar (non disponibile|not available)/.test(h))window.__genRerr=1;genDraw()})}catch(e){window.__genRerr=1}}
function genSync(){var on=gnOn();if(on&&!map.hasLayer(GNL))GNL.addTo(map);if(!on&&map.hasLayer(GNL))map.removeLayer(GNL);if(!on){GCHIP.hidden=true;return}
if(!GD||Date.now()-GDt>1200000)gnFetch();gnRadar();genDraw()}
setInterval(function(){if(gnOn()){gnRadar()}},60000);
$("cgn").onchange=genSync;setTimeout(genSync,900);
(function(){var o=document.querySelector(".optd .opts"),lg=$("lg"),st=$("st");if(!o||!lg)return;var g=document.createElement("div");g.className="optg";g.innerHTML='<b><span class="it">Legenda e stato</span><span class="en">Legend and status</span></b>';g.appendChild(lg);if($("lg2"))g.appendChild($("lg2"));if(st)g.appendChild(st);o.appendChild(g);var dt=o.parentNode,mq=window.matchMedia("(min-width:1000px)"),sm=dt.querySelector("summary");function pcOpen(){if(mq.matches)dt.open=true}pcOpen();if(mq.addEventListener)mq.addEventListener("change",pcOpen);sm.addEventListener("click",function(e){if(mq.matches)e.preventDefault()})})();
window.__consOpen=function(id){map.closePopup();openBr("cons");CSEL=id};window.__mount=function(host){if(host){host.appendChild(MC)}else{var h=document.getElementById("t-map");if(MC.parentNode!==h){h.insertBefore(MC,h.firstChild);NAV.clearLayers();MC.classList.remove("big");if(APM&&BRK==="nav"){$("ap").value="";$("ap").onchange()}fitTo(L.latLng(C).toBounds(190000));CONS=false;TG=false;CT.hidden=true;CONSD=null;if(fr.length)show(ix)}}setTimeout(function(){map.invalidateSize()},60)};
window.__brShow=function(){};
window.__brLang=function(){brBtns();if(BRR)BRR()};
window.__br={risk:vfrRisk,open:openBr};
window.SECTAP=false;var LAY={geocolour:"mtg_fd:rgb_geocolour",ir:"mtg_fd:ir105_hrfi"},fr=[],rad=[],sat=[],ix=0,tm=null,run=true,nr=0,FG=[];
function legend2(){var el=$("lg2");if(!el)return;var L=[[60,150,255,"−RA/DZ","<0.5"],[20,100,240,"−RA/−SHRA","0.5–1"],[60,200,90,"RA/SHRA","1–2.5"],[240,220,40,"+RA/SHRA","2.5–5"],[250,150,30,"+SHRA","5–10"],[235,50,40,"TS","10–20"],[200,40,200,"+TS/GR",">20"]];
el.innerHTML='<span class="lgh">'+tr2("Intensità radar/previsione (mm/h) e codice tipico","Radar/forecast intensity (mm/h) and typical code")+'</span> '+L.map(function(q){return '<span class="lgd lgi"><i style="background:rgb('+q[0]+','+q[1]+','+q[2]+')"></i><b>'+q[3]+'</b> '+q[4]+'</span>'}).join(" ")}
function legend(){try{legend2()}catch(e){}$("lg").innerHTML=[tr2("pioggia debole","light rain"),tr2("pioggia/neve","rain/snow"),tr2("rovesci","showers"),tr2("temporale","thunderstorm")].map(function(t,i){return '<span class="lgd" style="background:'+SC[i]+';color:'+(i===3?"#fff":"#111")+'">'+t+'</span>'}).join(" ")}legend();
window.__ahd=function(m,fill,stk){return '<svg width="0" height="0" style="overflow:visible;position:absolute;left:0;top:0"><g transform="rotate('+Math.round(m)+')"><path d="M0 0L-6.5 15L0 11L6.5 15Z" fill="'+fill+'" stroke="'+stk+'" stroke-width="1.3" stroke-linejoin="round"/></g></svg>'};
function arrow(g,lat,lon,m,v){var d=Math.min(v/2,26)*1852,a=m*Math.PI/180,la=lat+d*Math.cos(a)/111320,lo=lon+d*Math.sin(a)/(111320*Math.cos(lat*Math.PI/180));
g.push(L.polyline([[lat,lon],[la,lo]],{color:K.ar,weight:2.2,interactive:false,className:"flow"}));
g.push(L.marker([la,lo],{interactive:false,icon:L.divIcon({className:"ar",iconSize:[0,0],html:window.__ahd(m,K.ar,"rgba(0,0,0,.55)")})}))}
function precipRGBA(f,N,F){var M=(N-1)*F+1,A=new Float32Array(M*M),B=new Float32Array(M*M),x,y,i,j,k;
var cs=function(t){return (1-Math.cos(t*Math.PI))/2};
for(y=0;y<M;y++){var gy=(M-1-y)/F,j0=Math.min(N-2,Math.floor(gy)),ty=cs(gy-j0);for(x=0;x<M;x++){var gx=x/F,i0=Math.min(N-2,Math.floor(gx)),tx=cs(gx-i0),
a=f[j0*N+i0]||0,b=f[j0*N+i0+1]||0,c=f[(j0+1)*N+i0]||0,d=f[(j0+1)*N+i0+1]||0;A[y*M+x]=(a*(1-tx)+b*tx)*(1-ty)+(c*(1-tx)+d*tx)*ty}}
for(k=0;k<(N>160?1:2);k++){for(y=0;y<M;y++)for(x=0;x<M;x++){var s=0,n=0;for(j=-2;j<=2;j++)for(i=-2;i<=2;i++){var yy=y+j,xx=x+i;if(yy>=0&&yy<M&&xx>=0&&xx<M){s+=A[yy*M+xx];n++}}B[y*M+x]=s/n}var T=A;A=B;B=T}
var ST=[[.1,140,210,240],[.5,90,180,230],[1.5,40,120,210],[3,30,90,190],[5.5,235,200,40],[11,245,140,30],[23,230,50,40],[40,200,40,180]],out=new Uint8ClampedArray(M*M*4);
for(i=0;i<M*M;i++){var v=A[i];if(v<.03)continue;var r,g,bb,q=0;while(q<ST.length-1&&v>ST[q+1][0])q++;
if(v<=ST[0][0]){r=ST[0][1];g=ST[0][2];bb=ST[0][3]}else if(q>=ST.length-1){r=ST[q][1];g=ST[q][2];bb=ST[q][3]}else{var u=(v-ST[q][0])/(ST[q+1][0]-ST[q][0]);r=ST[q][1]+(ST[q+1][1]-ST[q][1])*u;g=ST[q][2]+(ST[q+1][2]-ST[q][2])*u;bb=ST[q][3]+(ST[q+1][3]-ST[q][3])*u}
var px=(i%M)/(M-1)*2-1,py=Math.floor(i/M)/(M-1)*2-1,rr=Math.hypot(px,py)*50,fd=Math.max(0,Math.min(1,(53-rr)/7));
out[4*i]=r;out[4*i+1]=g;out[4*i+2]=bb;out[4*i+3]=Math.min(1,(v-.03)/.12)*235*fd}
return {m:M,d:out}}
function rasterOv(f,N,la,lo,SP0){var SP=SP0||(D.cl&&D.cl.sp)||50;var R=precipRGBA(f,N,N>160?5:10),cv=document.createElement("canvas");cv.width=cv.height=R.m;var cx=cv.getContext("2d"),im=cx.createImageData(R.m,R.m);im.data.set(R.d);cx.putImageData(im,0,0);
var cs=Math.cos(la*Math.PI/180);return L.imageOverlay(cv.toDataURL("image/png"),[[la-SP/60,lo-SP/(60*cs)],[la+SP/60,lo+SP/(60*cs)]],{pane:"rad",opacity:1,interactive:false})}
function prBlobs(f,N,SP0){var SP=SP0||(D.cl&&D.cl.sp)||50,cs=Math.cos(C[0]*Math.PI/180),seen={},out=[];if(!f)return out;
for(var q0=0;q0<N*N;q0++){if(seen[q0]||!(f[q0]>=.15))continue;var st=[q0],m=0,sj=0,si=0,n=0,pk=0;seen[q0]=1;
while(st.length){var q=st.pop(),j=Math.floor(q/N),i=q%N,w=f[q];m+=w;sj+=w*j;si+=w*i;n++;if(w>pk)pk=w;for(var dj=-1;dj<=1;dj++)for(var di=-1;di<=1;di++){var jj=j+dj,ii=i+di,qq=jj*N+ii;if(jj>=0&&jj<N&&ii>=0&&ii<N&&!seen[qq]&&f[qq]>=.15){seen[qq]=1;st.push(qq)}}}
if(n<3||pk<.5)continue;var cj=sj/m,ci=si/m;out.push({cj:cj,ci:ci,la:C[0]+(cj/(N-1)*2-1)*SP/60,lo:C[1]+(ci/(N-1)*2-1)*SP/(60*cs),m:m,n:n})}
return out}
function prArrows(g,h,sub){sub=sub||0;var hn=sub>=30?h+1:h,ng=ncGet(h,sub),N=ng?ng.G:D.cl.n,A=prBlobs(ng?ng.f:mdAt(h,sub),N,ng?NC.SP:0),W=ng?[]:(D.cl.wd&&D.cl.wd[hn]),CL=D.cl.c[hn]||[],cs=Math.cos(C[0]*Math.PI/180),zm=Math.pow(2,8-map.getZoom()),dmin=.28*Math.max(.5,Math.min(1.6,zm)),used=[],k=0;if(!W)return;
function pip(P,y,x){var ins=false;for(var i=0,j=P.length-1;i<P.length;j=i++){var yi=P[i][0],xi=P[i][1],yj=P[j][0],xj=P[j][1];if((yi>y)!==(yj>y)&&x<(xj-xi)*(y-yi)/(yj-yi)+xi)ins=!ins}return ins}
A.sort(function(a,b){return b.m-a.m});
A.forEach(function(a){if(k>=8)return;var q=Math.round(a.cj)*N+Math.round(a.ci),u=ng?NC.u:W[2*q],v=ng?NC.vv:W[2*q+1],sp=Math.hypot(u||0,v||0);if(sp<4)return;
if(used.some(function(p){return Math.hypot(p[0]-a.la,(p[1]-a.lo)*cs)<dmin}))return;used.push([a.la,a.lo]);
arrow(g,a.la,a.lo,(Math.atan2(u,v)*180/Math.PI+360)%360,Math.round(sp));k++;
var c=null,bd=1e9;CL.forEach(function(q2){if(q2.p&&pip(q2.p,a.la,a.lo)){c=q2;bd=-1}else if(bd>=0){var d=Math.hypot(q2.c[0]-a.la,(q2.c[1]-a.lo)*cs)*60;if(d<bd&&d<30){bd=d;c=q2}}});
if(c)g.push(L.marker([a.la,a.lo],{interactive:false,zIndexOffset:500,icon:L.divIcon({className:"cl",iconSize:[0,0],html:'<div class="clb k'+c.k+'"><b>'+c.x+'</b><span>'+Math.round(sp)+" kt</span></div>"})}))})}
var SUB=0,SG={},TGT=null,VF=[];
function mdAt(h,sub){var a=D.cl&&D.cl.pr&&D.cl.pr[h];if(!a)return null;var b=D.cl.pr[h+1];if(!sub||!b)return a;var o=new Float32Array(a.length),t=sub/60;for(var i=0;i<a.length;i++)o[i]=(a[i]||0)*(1-t)+(b[i]||0)*t;return o}
function subG(h,sub){var k=h+"_"+sub;return SG[k]||(SG[k]=mkC(h,sub))}
var NC=window.__NC={ok:0,G:256,SP:330,C:{}};
window.__mapSave=function(){try{var c=map.getCenter();return {c:[c.lat,c.lng],z:map.getZoom(),t:fr[ix]+SUB*60,now:(ix===nr-1&&!SUB),run:!!run}}catch(e){return null}};
function mapRestore(){var o=null;try{o=JSON.parse(sessionStorage.getItem("st")||"null")}catch(e){}if(!o||!o.m||Date.now()-o.ts>900000)return false;var m=o.m;try{map.setView(m.c,m.z,{animate:false})}catch(e){}
if(!m.now&&m.t){var b=-1,bd=1e12;VF.forEach(function(v,k){var d=Math.abs(fr[v.i]+v.sub*60-m.t);if(d<bd){bd=d;b=k}});if(b>=0&&bd<=2400){show(VF[b].i,VF[b].sub)}}return true}
function ncLoad(k,cb){var G=NC.G,SP=NC.SP,cs=Math.cos(C[0]*Math.PI/180),Z=7,n=Math.pow(2,Z)*256,tmpl=rad[k]&&rad[k]._url;if(!tmpl){cb(null);return}
var wx=function(lo){return (lo+180)/360*n},wy=function(la){var r=la*Math.PI/180;return (1-Math.log(Math.tan(r)+1/Math.cos(r))/Math.PI)/2*n};
var x0=Math.floor(wx(C[1]-SP/(60*cs))/256),x1=Math.floor(wx(C[1]+SP/(60*cs))/256),y0=Math.floor(wy(C[0]+SP/60)/256),y1=Math.floor(wy(C[0]-SP/60)/256),W=(x1-x0+1)*256,H=(y1-y0+1)*256,cv=document.createElement("canvas");cv.width=W;cv.height=H;var cx=cv.getContext("2d",{willReadFrequently:true}),tot=(x1-x0+1)*(y1-y0+1),dn=0,bad=0;
function fin(){if(++dn<tot)return;if(bad){cb(null);return}var d;try{d=cx.getImageData(0,0,W,H).data}catch(e){cb(null);return}var f=new Float32Array(G*G);
for(var j=0;j<G;j++)for(var i=0;i<G;i++){var la=C[0]+(j/(G-1)*2-1)*SP/60,lo=C[1]+(i/(G-1)*2-1)*SP/(60*cs),px=wx(lo)-x0*256,py=wy(la)-y0*256,sm=0,c=0;
for(var a=-1;a<=1;a++)for(var b=-1;b<=1;b++){var X=Math.round(px+a*2),Y=Math.round(py+b*2);if(X<0||Y<0||X>=W||Y>=H)continue;var q=(Y*W+X)*4;c++;if(d[q+3]>=200){var v=window.__ubDbz(d[q],d[q+1],d[q+2]);if(v>=14)sm+=Math.pow(Math.pow(10,v/10)/200,.625)}}
f[j*G+i]=c?sm/c:0}cb(f)}
for(var X=x0;X<=x1;X++)for(var Y=y0;Y<=y1;Y++)(function(X,Y){var im=new Image();im.crossOrigin="anonymous";im.onload=function(){cx.drawImage(im,(X-x0)*256,(Y-y0)*256);fin()};im.onerror=function(){bad++;fin()};im.src=tmpl.replace("{z}",Z).replace("{x}",X).replace("{y}",Y).replace("{s}","")})(X,Y)}
window.__ncM=ncMotion;function ncMotion(A,B,dtm){var G=NC.G,S=Math.round(8*G/128),ST2=G>200?2:1,M=[],best=1e18,bx=0,by=0,g=function(f,j,i){return (j<0||i<0||j>=G||i>=G)?-1:Math.sqrt(f[j*G+i])};
for(var sy=-S;sy<=S;sy++){M.push([]);for(var sx=-S;sx<=S;sx++){var e=0,c=0;for(var j=0;j<G;j+=ST2)for(var i=0;i<G;i+=ST2){var b=g(B,j,i),a=g(A,j-sy,i-sx);if(a<0)continue;if(b<.05&&a<.05)continue;e+=(b-a)*(b-a);c++}
var v=c>40?e/c+.0004*(128/G)*(128/G)*(sx*sx+sy*sy):1e9;M[sy+S].push(v);if(v<best){best=v;bx=sx;by=sy}}}
if(best>=1e9)return null;var rf=function(m,z,p){var d=m-2*z+p;return d>1e-12?(m-p)/(2*d):0},fx=0,fy=0,r=M[by+S];if(bx>-S&&bx<S)fx=rf(r[bx+S-1],r[bx+S],r[bx+S+1]);if(by>-S&&by<S)fy=rf(M[by+S-1][bx+S],r[bx+S],M[by+S+1][bx+S]);
return {x:(bx+Math.max(-.5,Math.min(.5,fx)))/dtm,y:(by+Math.max(-.5,Math.min(.5,fy)))/dtm}}
function ncRun(){if(NC.ok||nr<5||NC.busy)return;NC.busy=1;var kB=nr-1,kA=nr-4;ncLoad(kB,function(B){if(!B){NC.busy=0;NC.err=1;return}ncLoad(kA,function(A){if(!A){NC.busy=0;NC.err=1;return}
var dtm=(fr[kB]-fr[kA])/60,mv=dtm>0?ncMotion(A,B,dtm):null;if(!mv)mv={x:0,y:0};var SP=NC.SP,cn=2*SP/(NC.G-1);NC.B=B;NC.v=mv;NC.cn=cn;NC.t0=fr[kB];NC.ok=1;NC.busy=0;NC.C={};
var ukt=mv.x*cn*60,vkt=mv.y*cn*60;NC.u=ukt;NC.vv=vkt;NC.kt=Math.round(Math.hypot(ukt,vkt));if(!GD&&!GBUSY)try{gnFetch()}catch(e){}ncRebuild()})})}
function ncRebuild(){if(!NC.ok)return;NC.C={};RVN=-1;Object.keys(SG).forEach(function(k){if(map.hasLayer(SG[k]))map.removeLayer(SG[k])});SG={};FG.forEach(function(g,h){if(ncDt(h)<120&&D.cl&&D.cl.c[h]){var on=map.hasLayer(g);if(on)map.removeLayer(g);FG[h]=mkC(h);if(on)FG[h].addTo(map)}});try{show(ix)}catch(e){}}
function ncGS(h,G){if(!GD)return null;var k=GD.t.indexOf(FT[h]);if(k<0)return null;var S=gnScore(k).S,n=GN,SP=NC.SP,cs=Math.cos(C[0]*Math.PI/180),o=new Float32Array(G*G);
for(var j=0;j<G;j++)for(var i=0;i<G;i++){var la=C[0]+(j/(G-1)*2-1)*SP/60,lo=C[1]+(i/(G-1)*2-1)*SP/(60*cs),gi=(1-(la-C[0])/GLA)/2*(n-1),gj=(lo-(C[1]-GLO))/(2*GLO)*(n-1);if(gi<0||gj<0||gi>n-1||gj>n-1)continue;var i0=Math.min(n-2,Math.floor(gi)),j0=Math.min(n-2,Math.floor(gj)),ti=gi-i0,tj=gj-j0;
o[j*G+i]=(S[i0*n+j0]*(1-tj)+S[i0*n+j0+1]*tj)*(1-ti)+(S[(i0+1)*n+j0]*(1-tj)+S[(i0+1)*n+j0+1]*tj)*ti}
return o}
function ncDt(h){var t=fr[nr+h];return t==null||!NC.t0?1e9:Math.max(0,(t-NC.t0)/60)}
function ncGet(h,sub){sub=sub||0;if(!NC.ok)return null;var dt=ncDt(h)+sub;if(dt>=120)return null;var ck=h+"_"+sub;if(NC.C[ck])return NC.C[ck];var G=NC.G,B=NC.B,GS=ncGS(sub>=30?h+1:h,NC.G),mx=NC.v.x*dt,my=NC.v.y*dt,w=dt<=60?1:(120-dt)/60,dec=1-.25*dt/120,M=mdAt(h,sub),N=D.cl.n,f=new Float32Array(G*G);
var kq=NC.SP/((D.cl&&D.cl.sp)||100),smp=function(F,Nn,j,i){var gj=((j/(G-1)*2-1)*kq+1)/2*(Nn-1),gi=((i/(G-1)*2-1)*kq+1)/2*(Nn-1);if(gj<0||gi<0||gj>Nn-1||gi>Nn-1)return -1;var j0=Math.min(Nn-2,Math.floor(gj)),i0=Math.min(Nn-2,Math.floor(gi)),tj=gj-j0,ti=gi-i0;return ((F[j0*Nn+i0]||0)*(1-ti)+(F[j0*Nn+i0+1]||0)*ti)*(1-tj)+((F[(j0+1)*Nn+i0]||0)*(1-ti)+(F[(j0+1)*Nn+i0+1]||0)*ti)*tj};
for(var j=0;j<G;j++)for(var i=0;i<G;i++){var sj=j-my,si=i-mx,mod=M?smp(M,N,j,i):0,val,ww=w;if(mod<0){mod=0;ww=1}
if(sj<0||si<0||sj>G-1||si>G-1){val=mod}else{var j0=Math.min(G-2,Math.floor(sj)),i0=Math.min(G-2,Math.floor(si)),tj=sj-j0,ti=si-i0,r=(B[j0*G+i0]*(1-ti)+B[j0*G+i0+1]*ti)*(1-tj)+(B[(j0+1)*G+i0]*(1-ti)+B[(j0+1)*G+i0+1]*ti)*tj;var gs=GS?GS[j*G+i]:null;if(gs!=null){r*=1-.45*Math.min(1,dt/90)*Math.max(0,Math.min(1,1-gs/.25))}r*=dec;if(gs!=null&&gs>.35)r+=Math.min(1,dt/60)*(gs-.35)/.65*3;val=ww*r+(1-ww)*mod}
f[j*G+i]=val}
return NC.C[ck]={f:f,G:G,dt:dt,gn:!!GS}}
function mkC(h,sub){sub=sub||0;var hn=sub>=30?h+1:h,M=mdAt(h,sub),g=mkCl(D.cl.c[hn]||[],!!(M&&D.cl.n&&D.cl.wd&&D.cl.wd[hn]),hn);if(M&&D.cl.n){var ng=ncGet(h,sub);g.addLayer(ng?rasterOv(ng.f,ng.G,C[0],C[1],NC.SP):rasterOv(M,D.cl.n,C[0],C[1]));var ag=[];try{prArrows(ag,h,sub)}catch(e){}ag.forEach(function(l){g.addLayer(l)})}return g}
function mkCl(list,noL,hh){var g=[],kept=[];if(noL)return L.layerGroup(g);list=list.slice().sort(function(a,b){return (b.k-a.k)||((b.L||0)*(b.W||0)-(a.L||0)*(a.W||0))});
list.forEach(function(c){var col=SC[c.k],show=false;
if(c.lb){var dm=0.22*Math.max(.5,Math.min(1.6,(map.getMaxZoom?1:1)*Math.pow(2,8-map.getZoom())));show=kept.length<3&&kept.every(function(q){return Math.hypot(q[0]-c.c[0],(q[1]-c.c[1])*.75)>dm});if(show)kept.push(c.c)}

if(show){var sz=(c.L-c.W<5)?"ø~"+c.L+" NM":"~"+c.L+"×"+c.W+" NM";
g.push(L.marker(c.c,{interactive:false,icon:L.divIcon({className:"cl",iconSize:[0,0],html:'<div class="clb k'+c.k+'"><b>'+c.x+'</b><span>'+(c.v!=null?c.v+" kt":"")+"</span></div>"})}))}});
return L.layerGroup(g)}
function mkM(h){var g=[];D.p.forEach(function(p){var i=p.t.indexOf(FT[h]);if(i<0)return;var e=p.h[i];if(!e||!e[0])return;
g.push(L.circleMarker([p.lat,p.lon],{radius:6,color:"#000",weight:1.5,fillColor:SC[e[3]],fillOpacity:1,interactive:false}));
if(e[1]!=null&&e[2])arrow(g,p.lat,p.lon,e[1],e[2])});return L.layerGroup(g)}
function tv(c){var a=c.charAt(0)==="+",m=c.charAt(0)==="-";if(c.indexOf("TS")>=0)return a?18:m?3:8;if(c.indexOf("GR")>=0)return 10;if(c.indexOf("SH")>=0)return a?6:m?.8:2.5;if(c.indexOf("SN")>=0)return .8;if(c.indexOf("RA")>=0)return a?5:m?.35:1.2;if(c.indexOf("DZ")>=0)return .25;return 0}
function mkT(j){var g=[],L2=[],Nn=(D.cl&&D.cl.n)||25,SPn=(D.cl&&D.cl.sp)||100,cs=Math.cos(C[0]*Math.PI/180),f=new Float32Array(Nn*Nn),any=0;
D.p.forEach(function(p,pi){var e=D.tr.pts[j][pi];if(!e||!e.c)return;var v=tv(e.c);L2.push({p:p,e:e,k:cls(e.c),v:v});if(v>0)any=1});
if(any){for(var y=0;y<Nn;y++)for(var x=0;x<Nn;x++){var la=C[0]+(y/(Nn-1)*2-1)*SPn/60,lo=C[1]+(x/(Nn-1)*2-1)*SPn/(60*cs),sm=0,mx=0;
L2.forEach(function(o){if(o.v<=0)return;var dy=(la-o.p.lat)*60,dx=(lo-o.p.lon)*60*cs,dl=(o.p.lat-C[0])*60,dn=(o.p.lon-C[1])*60*cs,sg=7+.16*Math.hypot(dl,dn),w=Math.exp(-(dx*dx+dy*dy)/(2*sg*sg));sm+=o.v*w;if(o.v>mx)mx=o.v});f[y*Nn+x]=Math.min(sm,mx)}
g.push(rasterOv(f,Nn,C[0],C[1]))}
L2.sort(function(a,b){return b.k-a.k});var kept=[];
L2.forEach(function(o){var p=o.p,e=o.e;if(!o.v)return;
var dm=.22*Math.pow(2,8-map.getZoom());if(kept.length<6&&kept.every(function(q){return Math.hypot(q[0]-p.lat,(q[1]-p.lon)*.75)>dm})){kept.push([p.lat,p.lon]);
g.push(L.marker([p.lat,p.lon],{interactive:false,icon:L.divIcon({className:"cl",iconSize:[0,0],html:'<div class="clb k'+o.k+'"><b>'+e.c+'</b><span>'+tr2("tendenza","trend")+(e.ag?" · "+e.ag[0]+"/"+e.ag[1]+tr2(" modelli"," models"):"")+'</span></div>'})}))}});return L.layerGroup(g)}
function tinfo(TRF,h){var e=document.getElementById("ti");if(!e)return;if(!TRF||!D.tr){e.textContent="";return}var x=D.tr.liru[h-FT.length],n_=function(v){return v==null?"?":v};
e.textContent=x?tr2("Tendenza a LIRU: vento "+n_(x.w)+"/"+n_(x.g)+" kt · T "+n_(x.t)+"° · nubi "+n_(x.cc)+"%","LIRU trend: wind "+n_(x.w)+"/"+n_(x.g)+" kt · T "+n_(x.t)+"° · clouds "+n_(x.cc)+"%"):""}
function addF(){if(!FT||!FT.length){addSt(" · previsione non disponibile");return}
FT.forEach(function(t,h){fr.push(Date.parse(t+":00Z")/1000);FG.push(D.cl&&D.cl.c[h]?mkC(h):mkM(h))});
if(D.tr&&D.tr.cols&&D.tr.cols.length)D.tr.cols.forEach(function(c,j){fr.push(Date.parse(c.ts+":00Z")/1000);FG.push(mkT(j))});
addSt(" · Previsione: "+FT.length+" ore"+(D.cl?" (griglia)":" (solo punti)")+(D.tr&&D.tr.cols&&D.tr.cols.length?" · Tendenza: "+D.tr.cols.length+" fotogrammi":""))}
function mkSat(){sat.forEach(function(l){map.removeLayer(l)});sat=[];var k=$("cs").value;if(!k)return;
(D.s[k]||[]).forEach(function(t){sat.push(L.tileLayer.wms("https://view.eumetsat.int/geoserver/wms",{layers:LAY[k],format:"image/png",version:"1.3.0",time:t,pane:"sat",opacity:0}).addTo(map))});show(ix)}
var RVX=[],RVN=-1,RVD=0,RVP=0;
function rvBuild(){var S=$("rvs");if(!S||!fr.length)return;var now=fr[Math.max(0,nr-1)],x=0,h="",rg=[],ty=function(v){var h0=v.i-nr;return v.i<nr?"p":(h0<FT.length?(NC.ok&&ncDt(h0)+v.sub<120?"n":"f"):"t")};RVX=[];VF=[];
for(var i=0;i<fr.length;i++){var h0=i-nr,sb=(i>=nr&&h0<Math.min(FT.length-1,6)&&D.cl&&D.cl.c[h0]),gap=sb?Math.round((fr[i+1]-fr[i])/60):0;VF.push({i:i,sub:0,f:sb?1:0,hs:sb?1:0});if(sb)for(var q=10;q<gap;q+=10)VF.push({i:i,sub:q,f:1})}
VF.forEach(function(v){var t=ty(v),w=t==="p"?26:(v.f?14:(t==="f"||t==="n")?72:34);RVX.push(x+w/2);var tm2=new Date(fr[v.i]*1000),mm=tm2.getUTCMinutes(),big=v.sub===0&&(t!=="p"||mm<10),px=x+w/2;
h+='<i class="rvx'+(big?" h":"")+'" style="left:'+px+'px"></i>';if(big)h+='<span class="rvl" style="left:'+px+'px">'+(t==="p"?pad2(tm2.getUTCHours())+":"+pad2(mm):pad2(tm2.getUTCHours()))+'</span>';
if(!rg.length||rg[rg.length-1].t!==t)rg.push({t:t,a:x,b:x+w});else rg[rg.length-1].b=x+w;x+=w});
var hp=Math.max(1,Math.round((now-fr[0])/3600)),hf=Math.max(1,Math.round(((fr[nr+FT.length-1]||fr[fr.length-1])-now)/3600));
var lab={n:GD?tr2("Radar + genesi","Radar + genesis"):tr2("Radar estrapolato","Radar nowcast"),p:hp===1?tr2("1 ora fa","1 h ago"):hp+tr2(" ore fa"," h ago"),f:tr2("Prossime ","Next ")+hf+"h",t:tr2("Tendenza","Trend")};
rg.forEach(function(r){h='<span class="rvr '+r.t+'" style="left:'+r.a+'px;width:'+(r.b-r.a)+'px">'+lab[r.t]+'</span>'+h});
S.innerHTML=h;S.style.width=x+"px";RVN=fr.length}
function pad2(n){return (n<10?"0":"")+n}
function rvPos(){return RVX[vIdx()]||0}
function rvUpd(_i,free){if(!fr.length)return;if(RVN!==fr.length)rvBuild();var i=ix,S=$("rvs"),tp=$("rvtip");if(!S||!RVX.length)return;var w=$("rvt").clientWidth||300,p=free!=null?free:rvPos();var xt=parseFloat(S.style.width)||0,tx=xt>w?Math.min(0,Math.max(w-xt,w/2-p)):w/2-p;S.style.transform="translateX("+tx+"px)";if(tp)tp.style.left=Math.max(40,Math.min(w-40,p+tx))+"px";
var now=fr[Math.max(0,nr-1)],T=fr[i]+SUB*60,dm=Math.round((T-now)/60),F=i>=nr,TRF=!!(F&&D.tr&&D.tr.cols&&(i-nr)>=FT.length);
var rel=dm===0?tr2("adesso","now"):dm<0?(dm>-90?(-dm)+tr2(" min. fa"," min ago"):Math.round(-dm/60)+tr2(" ore fa"," h ago")):(dm<60?tr2("tra ","in ")+dm+" min":(dm%60&&dm<400?tr2("tra ","in ")+Math.floor(dm/60)+"h "+(dm%60)+" min":tr2("tra ","in ")+Math.round(dm/60)+"h"));
tp.textContent=(TRF?tr2("TENDENZA · ","TREND · "):"")+new Date(T*1000).toISOString().substr(11,5)+"Z - "+rel;tp.className="rvtip"+(TRF?" tr3":F?" fc":"")}
(function(){var rt=$("rvt"),S=$("rvs"),dn=false,x0=0,p0=0,ap=0;if(!rt)return;
function near(p){var b=0,bd=1e9;for(var k=0;k<RVX.length;k++){var d=Math.abs(RVX[k]-p);if(d<bd){bd=d;b=k}}return b}
rt.addEventListener("selectstart",function(e){e.preventDefault()});rt.addEventListener("pointerdown",function(e){if(!RVX.length)return;try{e.preventDefault();var sl=window.getSelection&&window.getSelection();if(sl&&sl.removeAllRanges)sl.removeAllRanges()}catch(_){}dn=true;x0=e.clientX;p0=rvPos();try{rt.setPointerCapture(e.pointerId)}catch(_){}run=false;$("pl").textContent="▶";clearTimeout(tm);$("rvs").classList.add("dr");rt.style.cursor="grabbing"});
rt.addEventListener("pointermove",function(e){if(!dn)return;var p=Math.max(RVX[0],Math.min(RVX[RVX.length-1],p0-(e.clientX-x0))),k=near(p),v=VF[k];if(v&&(v.i!==ix||v.sub!==SUB))show(v.i,v.sub);rvUpd(null,p)});
function up(){if(!dn)return;dn=false;$("rvs").classList.remove("dr");rt.style.cursor="";rvUpd(ix)}
rt.addEventListener("pointerup",up);rt.addEventListener("pointercancel",up);
rt.addEventListener("click",function(e){e.preventDefault()});
window.addEventListener("resize",function(){try{rvUpd(ix)}catch(_){}})})();
function gEl(l){return l._image||(l.getElement&&l.getElement())}
function gOut(g){g.eachLayer(function(l){try{var e=gEl(l);if(e){e.style.transition="opacity .3s ease-out";e.style.opacity=0}}catch(x){}})}
function gIn(g){g.eachLayer(function(l){try{var e=gEl(l);if(e){e.style.transition="";e.style.opacity=(l._image&&l.options.opacity!=null)?l.options.opacity:""}}catch(x){}})}
function show(i,sub){ix=i;SUB=sub||0;if(!fr.length)return;try{rvUpd()}catch(e){}try{cplSync()}catch(e){}var T=fr[i]+SUB*60,F=i>=nr,h=i-nr;$("sl").value=i;
var TRF=!!(F&&D.tr&&D.tr.cols&&h>=FT.length);$("tl").textContent=tx((TRF?"TENDENZA · +"+D.tr.cols[h-FT.length].lead+"h · ":F?"PREVISIONE · entro le ":"")+new Date(T*1000).toISOString().substr(11,5)+"Z");$("tl").className=TRF?"tr3":F?"fc":"";
rad.forEach(function(l,k){l.setOpacity(!F&&k==i&&$("cr").checked?.7:0)});
var tgt=(F&&!APM)?((SUB&&h<FT.length-1&&D.cl&&D.cl.c[h])?subG(h,SUB):FG[h]):null;TGT=tgt;FG.concat(Object.keys(SG).map(function(k){return SG[k]})).forEach(function(g){if(g===tgt)g.addTo(map);else if(g&&map.hasLayer(g)){if(!g.__fo){g.__fo=1;gOut(g);setTimeout(function(){g.__fo=0;if(g!==TGT)map.removeLayer(g);else gIn(g)},330)}}});if(tgt)gIn(tgt);AFG.forEach(function(g,k){if(F&&k==h)g.addTo(map);else map.removeLayer(g)});
var k=$("cs").value,ts=D.s[k]||[],b=-1;ts.forEach(function(t,j){if(Date.parse(t)/1000<=T+300)b=j});if(b<0)b=0;
sat.forEach(function(l,j){l.setOpacity(!F&&j==b?.6:0)});(APM?asecs:secs)(F,h);mlab(F,TRF);tinfo(TRF,h);swllUpd(T);try{windSet(F,h)}catch(e){}try{isbSet()}catch(e){}try{sgSet()}catch(e){}try{gfSet()}catch(e){}}
/* vento tipo Windy: particelle animate dal modello (10 m); locale 100 NM oppure tutta Italia (con i punti) */
var WN={on:false,it:true,cv:null,cx:null,raf:0,P:[],dom:{},lv:"10m",sv:"wind_speed_10m",dv:"wind_direction_10m"};
function wnMk(c,la,lo,n){return {c:c,la:la,lo:lo,n:n,D:null,u:null,v:null,t:0,busy:0,err:"",k:-1}}
WN.dom.loc=wnMk(C,1.7,2.3,9);WN.dom.it=wnMk([41.5,12.5],8.2,8.8,13);
function WD(){return WN.it?WN.dom.it:WN.dom.loc}
function wnPts(d){var P=[];for(var i=0;i<d.n;i++)for(var j=0;j<d.n;j++)P.push([+(d.c[0]+d.la*(1-2*i/(d.n-1))).toFixed(3),+(d.c[1]-d.lo+2*d.lo*j/(d.n-1)).toFixed(3)]);return P}
function wnFetch(d){if(d.busy)return;d.busy=1;var lv0=WN.lv,P=wnPts(d),ch=[],i;for(i=0;i<P.length;i+=40)ch.push(P.slice(i,i+40));
Promise.all(ch.map(function(c){var u="https://api.open-meteo.com/v1/forecast?latitude="+c.map(function(p){return p[0]}).join(",")+"&longitude="+c.map(function(p){return p[1]}).join(",")+"&hourly=wind_speed_10m,wind_direction_10m,pressure_msl,temperature_2m"+(lv0==="10m"?"":",wind_speed_"+lv0+"hPa,wind_direction_"+lv0+"hPa")+"&wind_speed_unit=ms&timezone=UTC&past_hours=6&forecast_hours=72";
return fetch(u).then(function(r){if(!r.ok)throw new Error("HTTP "+r.status);return r.json()}).then(function(x){return Array.isArray(x)?x:[x]})})).then(function(R){var A=[].concat.apply([],R);if(A.length!==P.length)throw new Error("griglia incompleta");d.DS=d.DS||{};d.DS[lv0]=A;d.busy=0;d.err="";if(lv0!==WN.lv){wnLevel(WN.lv);return}d.D=A;d.t=Date.now();WN.sv=lv0==="10m"?"wind_speed_10m":"wind_speed_"+lv0+"hPa";WN.dv=lv0==="10m"?"wind_direction_10m":"wind_direction_"+lv0+"hPa";if(d===WD())wnField(d);wnLegend();if(d===WN.dom.it){ISK="";try{isbDraw()}catch(e){}}}).catch(function(e){d.busy=0;if(lv0!=="10m"){WN.lv="10m";wnLvBtn();if(d.DS&&d.DS["10m"]){d.D=d.DS["10m"];WN.sv="wind_speed_10m";WN.dv="wind_direction_10m";wnField(d)}return}d.err=String(e&&e.message||e);wnLegend()})}
function wnIdx(){return fr.length?fr[ix]+SUB*60:Date.now()/1000}
function wnKey(d){return d.D?Math.round(Math.max(0,(wnIdx()-Date.parse(d.D[0].hourly.time[0]+"Z")/1000)/3600)*4):0}
function wnField(d){if(!d.D)return;var T=d.D[0].hourly.time,t=wnIdx(),t0=Date.parse(T[0]+"Z")/1000,f=(t-t0)/3600;f=Math.max(0,Math.min(T.length-1.001,f));var k=Math.floor(f),w1=f-k,n=d.n*d.n,u=new Float32Array(n),v=new Float32Array(n);
for(var q=0;q<n;q++){var h=d.D[q].hourly,a=h[WN.sv],b=h[WN.dv],s0=a[k]||0,s1=a[k+1]==null?s0:a[k+1],d0=(b[k]||0)*Math.PI/180,d1=(b[k+1]==null?b[k]||0:b[k+1])*Math.PI/180,u0=-s0*Math.sin(d0),v0=-s0*Math.cos(d0),u1=-s1*Math.sin(d1),v1=-s1*Math.cos(d1);u[q]=u0+(u1-u0)*w1;v[q]=v0+(v1-v0)*w1}
var tt=new Float32Array(n);for(q=0;q<n;q++){var ta=d.D[q].hourly.temperature_2m;if(!ta||ta[k]==null){tt=null;break}tt[q]=ta[k]+((ta[k+1]==null?ta[k]:ta[k+1])-ta[k])*w1}
d.T=tt;d.u=u;d.v=v;d.k=wnKey(d);wnMax();wnLegend();try{wnStatic()}catch(e){}}

/* cartina statica vento + temperatura (quando le animazioni sono spente) */
map.createPane("wst");map.getPane("wst").style.zIndex=257;map.getPane("wst").style.pointerEvents="none";
var WST=L.layerGroup().addTo(map);
function tCol(t){var S=[[-10,[43,79,216]],[0,[40,170,230]],[10,[60,185,100]],[20,[240,215,40]],[30,[240,140,30]],[40,[220,40,40]]];if(t<=S[0][0])return S[0][1];for(var i=1;i<S.length;i++)if(t<=S[i][0]){var a=S[i-1],b=S[i],f=(t-a[0])/(b[0]-a[0]);return [0,1,2].map(function(c){return Math.round(a[1][c]+(b[1][c]-a[1][c])*f)})}return S[S.length-1][1]}
function mrc(la){return Math.log(Math.tan(Math.PI/4+la*Math.PI/360))}
function wnStatic(){WST.clearLayers();var d=WD();if(!WN.on||!document.body.classList.contains("noanim")||!d.D||!d.u)return;
var n=d.n,la0=d.c[0]+d.la,la1=d.c[0]-d.la,lo0=d.c[1]-d.lo,lo1=d.c[1]+d.lo;
if(d.T){var W=100,H=100,cv=document.createElement("canvas");cv.width=W;cv.height=H;var cx=cv.getContext("2d"),im=cx.createImageData(W,H),m0=mrc(la0),m1=mrc(la1);
for(var y=0;y<H;y++){var my=m0+(m1-m0)*y/(H-1),la=(2*Math.atan(Math.exp(my))-Math.PI/2)*180/Math.PI,fi=(la0-la)/(la0-la1)*(n-1),i0=Math.max(0,Math.min(n-2,Math.floor(fi))),ti=fi-i0;
for(var x=0;x<W;x++){var fj=x/(W-1)*(n-1),j0=Math.max(0,Math.min(n-2,Math.floor(fj))),tj=fj-j0,t=(d.T[i0*n+j0]*(1-tj)+d.T[i0*n+j0+1]*tj)*(1-ti)+(d.T[(i0+1)*n+j0]*(1-tj)+d.T[(i0+1)*n+j0+1]*tj)*ti,c=tCol(t),o=(y*W+x)*4;im.data[o]=c[0];im.data[o+1]=c[1];im.data[o+2]=c[2];im.data[o+3]=115}}
cx.putImageData(im,0,0);L.imageOverlay(cv.toDataURL(),[[la1,lo0],[la0,lo1]],{pane:"wst",interactive:false,opacity:1}).addTo(WST);
var tn=1e9,tx=-1e9;for(var q=0;q<n*n;q++){if(d.T[q]<tn)tn=d.T[q];if(d.T[q]>tx)tx=d.T[q]}d.tr=[tn,tx]}
for(var a=0;a<n;a++)for(var b=0;b<n;b++){var q2=a*n+b,uu=d.u[q2],vv=d.v[q2],kt=Math.hypot(uu,vv)*1.944,br=Math.atan2(uu,vv)*180/Math.PI,col=kt<8?"#ffffff":kt<14?"#ffe35c":kt<20?"#ff9f1c":"#ff4d4d",ll=[d.c[0]+d.la*(1-2*a/(n-1)),d.c[1]-d.lo+2*d.lo*b/(n-1)];
L.marker(ll,{pane:"wst",interactive:false,icon:L.divIcon({className:"",iconSize:[0,0],html:'<div class="wa" style="transform:rotate('+br.toFixed(0)+'deg)"><svg width="22" height="22" viewBox="-11 -11 22 22"><path d="M0,-9 L5,5 L0,2 L-5,5 Z" fill="'+col+'" stroke="#000" stroke-width="1.2"/></svg></div><div class="wk">'+Math.round(kt)+'</div>'})}).addTo(WST)}
wnLegend()}
var WNM=L.layerGroup().addTo(map);
function wnMax(){WNM.clearLayers();var d=WD();if(!WN.on||!d.u)return;var best=null,n=25;for(var a=0;a<n;a++)for(var b=0;b<n;b++){var la=d.c[0]+d.la*(1-2*a/(n-1))*.98,lo=d.c[1]-d.lo+2*d.lo*b/(n-1)*.98,w=wnSample(la,lo);if(!w)continue;var kt=Math.hypot(w[0],w[1])*1.944;if(!best||kt>best.kt)best={kt:kt,la:la,lo:lo}}
if(!best)return;L.marker([best.la,best.lo],{interactive:false,icon:L.divIcon({className:"",iconSize:[0,0],html:'<div class="wn-mx">💨 max '+Math.round(best.kt)+' kt</div>'})}).addTo(WNM)}
function wnIn(la,lo){if(WN.it)return true;var dy=(la-C[0])*60,dx=(lo-C[1])*60*Math.cos(C[0]*Math.PI/180),d=Math.hypot(dx,dy);if(d>100)return false;if(!(ZON.tg||ZON.co||ZON.nv))return true;return (ZON.tg&&d<=12)||(ZON.co&&d>=12&&d<=25)||(ZON.nv&&d>=25)}
function wnSample(la,lo){var d=WD();if(!d.u||!wnIn(la,lo))return null;var N=d.n,fi=(1-(la-d.c[0])/d.la)/2*(N-1),fj=((lo-d.c[1])/d.lo+1)/2*(N-1);if(fi<0||fj<0||fi>N-1||fj>N-1)return null;var i0=Math.min(N-2,Math.floor(fi)),j0=Math.min(N-2,Math.floor(fj)),ti=fi-i0,tj=fj-j0,g=function(A,a,b){return A[a*N+b]},r=function(A){return (g(A,i0,j0)*(1-tj)+g(A,i0,j0+1)*tj)*(1-ti)+(g(A,i0+1,j0)*(1-tj)+g(A,i0+1,j0+1)*tj)*ti};return [r(d.u),r(d.v)]}
function wnCol(kt){var c=wsCol(kt);return "rgb("+c.map(function(x){return Math.round(x+(255-x)*.55)}).join(",")+")"}
var WLV=[["10m","10 m"],["925","2500 ft"],["850","5000 ft"],["700","10000 ft"]];
function wnLvBtn(){var h=WLV.map(function(x){return '<button type="button" data-lv="'+x[0]+'"'+(x[0]===WN.lv?' class="on"':'')+'>'+x[1]+'</button>'}).join(""),b=$("wlvb"),p=$("wlvp");if(b){b.hidden=!WN.on;b.innerHTML=h}if(p){p.innerHTML="<b>"+tr2("Quota del vento","Wind level")+"</b>"+h}}
function wnLevel(lv){WN.lv=lv;wnLvBtn();var d=WD();if(d.DS&&d.DS[lv]){d.D=d.DS[lv];WN.sv=lv==="10m"?"wind_speed_10m":"wind_speed_"+lv+"hPa";WN.dv=lv==="10m"?"wind_direction_10m":"wind_direction_"+lv+"hPa";wnField(d);wnLegend();WSK="";try{ISK=""}catch(e){}}else if(!d.busy)wnFetch(d)}
document.addEventListener("click",function(e){var t=e.target&&e.target.closest?e.target.closest("#wlvb button,#wlvp button"):null;if(t)wnLevel(t.dataset.lv)});
function wnLegend(){wnLvBtn();var bd=$("swlf");if(!bd)return;if(!WN.on){bd.hidden=true;return}bd.hidden=false;var d=WD();
bd.innerHTML=d.err?tr2("Vento non disponibile","Wind not available"):d.D?(document.body.classList.contains("noanim")&&d.T?'💨🌡 '+(WN.it?tr2("Italia","Italy")+" ":"")+'<span class="wl-t"></span><small>'+(d.tr?Math.round(d.tr[0])+"…"+Math.round(d.tr[1])+" °C · ":"")+'kt</small>':'💨 '+(WN.it?tr2("Italia","Italy")+" ":"")+(WN.lv==='10m'?'':WLV.filter(function(x){return x[0]===WN.lv})[0][1]+' ')+'<span class="wl-g"></span><small>kt 0–20+</small>'):tr2("Vento: carico…","Wind: loading…")}
function wnSeed(p){for(var i=0;i<10;i++){p.x=Math.random()*WN.cv.width;p.y=Math.random()*WN.cv.height;var ll=map.containerPointToLatLng([p.x,p.y]);if(wnIn(ll.lat,ll.lng))break}p.a=Math.floor(Math.random()*80)}
function wnSize(){var m=map.getContainer(),c=WN.cv;if(!c)return;c.width=m.clientWidth;c.height=m.clientHeight;WN.cx=c.getContext("2d");WN.P=[];var n=Math.min(2200,Math.round(c.width*c.height/1000));for(var i=0;i<n;i++){var p={};wnSeed(p);WN.P.push(p)}}
function wnTick(){WN.raf=0;if(!WN.on)return;var inMap=MC.parentNode&&MC.parentNode.id==="t-map";if(document.hidden||!inMap||document.body.classList.contains("noanim")){WN.raf=setTimeout(wnTick,400);return}
var cx=WN.cx,c=WN.cv,d=WD();if(!cx||!d.u){WN.raf=setTimeout(wnTick,300);return}
cx.globalCompositeOperation="destination-out";cx.fillStyle="rgba(0,0,0,.07)";cx.fillRect(0,0,c.width,c.height);cx.globalCompositeOperation="source-over";cx.lineWidth=1.6;cx.lineCap="round";
var Z=Math.pow(2,map.getZoom()-7)*.5+.6;
WN.P.forEach(function(p){if(p.a++>140){wnSeed(p);p.a=0}var ll=map.containerPointToLatLng([p.x,p.y]),w=wnSample(ll.lat,ll.lng);if(!w){wnSeed(p);return}
var kt=Math.hypot(w[0],w[1])*1.944,dx=w[0]*.045*Z,dy=-w[1]*.045*Z,nx=p.x+dx,ny=p.y+dy;cx.strokeStyle=wnCol(kt);cx.globalAlpha=.85;cx.beginPath();cx.moveTo(p.x,p.y);cx.lineTo(nx,ny);cx.stroke();p.x=nx;p.y=ny;if(nx<0||ny<0||nx>c.width||ny>c.height)wnSeed(p)});
cx.globalAlpha=1;WN.raf=requestAnimationFrame(wnTick)}
function wnInit(){if(WN.cv)return;var c=document.createElement("canvas");c.className="wn-cv";map.getContainer().appendChild(c);WN.cv=c;wnSize();map.on("movestart zoomstart",function(){if(WN.cx)WN.cx.clearRect(0,0,WN.cv.width,WN.cv.height)});map.on("resize",function(){wnSize()});map.on("moveend zoomend",function(){if(WN.cx)WN.cx.clearRect(0,0,WN.cv.width,WN.cv.height)})}

/* isobare (pressione al livello del mare, interpolata sul fotogramma corrente) */
map.createPane("isb");map.getPane("isb").style.zIndex=252;map.getPane("isb").style.pointerEvents="none";
var ISL=L.layerGroup().addTo(map),ISK="";
function isbField(d){var T=d.D[0].hourly.time,t=wnIdx(),t0=Date.parse(T[0]+"Z")/1000,f=Math.max(0,Math.min(T.length-1.001,(t-t0)/3600)),k=Math.floor(f),w=f-k,n=d.n,A=new Float32Array(n*n);for(var q=0;q<n*n;q++){var a=d.D[q].hourly.pressure_msl;if(!a||a[k]==null)return null;var p1=a[k+1]==null?a[k]:a[k+1];A[q]=a[k]+(p1-a[k])*w}return A}
function isbDraw(){ISL.clearLayers();var ISC=[];window.__ISC=ISC;window.__ISV=(window.__ISV||0)+1;var cb=$("cisb"),d=WN.dom.it;if(!cb||!cb.checked||!(MC.parentNode&&MC.parentNode.id==="t-map"))return;if(!d.D){wnFetch(d);return}
var A=isbField(d);if(!A)return;var n=d.n,M=45,G=new Float32Array(M*M),H=new Float32Array(M*M),i,j,p;
for(i=0;i<M;i++)for(j=0;j<M;j++){var fi=i*(n-1)/(M-1),fj=j*(n-1)/(M-1),i0=Math.min(n-2,Math.floor(fi)),j0=Math.min(n-2,Math.floor(fj)),ti=fi-i0,tj=fj-j0;G[i*M+j]=(A[i0*n+j0]*(1-tj)+A[i0*n+j0+1]*tj)*(1-ti)+(A[(i0+1)*n+j0]*(1-tj)+A[(i0+1)*n+j0+1]*tj)*ti}
for(p=0;p<3;p++){for(i=0;i<M;i++)for(j=0;j<M;j++){var sm=0,c=0;for(var a=-1;a<=1;a++)for(var b=-1;b<=1;b++){var ii=i+a,jj=j+b;if(ii<0||jj<0||ii>=M||jj>=M)continue;sm+=G[ii*M+jj];c++}H[i*M+j]=sm/c}G.set(H)}
window.__ISG={G:G.slice(),M:M,c:d.c,la:d.la,lo:d.lo};var mn=1e9,mx=-1e9;for(i=0;i<M*M;i++){if(G[i]<mn)mn=G[i];if(G[i]>mx)mx=G[i]}
var st=(mx-mn)>36?4:2,la=function(i){return d.c[0]+d.la*(1-2*i/(M-1))},lo=function(j){return d.c[1]-d.lo+2*d.lo*j/(M-1)};
for(var lv=Math.ceil(mn/st)*st;lv<=mx;lv+=st){var segs=[],best=null,bd=1e9,tl=C[0]+((lv/st%5)-2)*.9,tn=C[1]+((lv/st%4)-1.5)*1.7;
for(i=0;i<M-1;i++)for(j=0;j<M-1;j++){var V=[G[i*M+j],G[i*M+j+1],G[(i+1)*M+j+1],G[(i+1)*M+j]],X=[[i,j],[i,j+1],[i+1,j+1],[i+1,j]],pt=[];
for(var e=0;e<4;e++){var e1=(e+1)%4,v0=V[e]-lv,v1=V[e1]-lv;if(v0*v1<0){var t=v0/(v0-v1);pt.push([la(X[e][0]+(X[e1][0]-X[e][0])*t),lo(X[e][1]+(X[e1][1]-X[e][1])*t)])}}
for(var q2=0;q2+1<pt.length;q2+=2){segs.push([pt[q2],pt[q2+1]]);var mla=(pt[q2][0]+pt[q2+1][0])/2,mlo=(pt[q2][1]+pt[q2+1][1])/2,dd=Math.hypot(mla-tl,(mlo-tn)*.75);if(dd<bd){bd=dd;best=[mla,mlo]}}}
if(!segs.length)continue;ISC.push({lv:lv,segs:segs,ll:best});L.polyline(segs,{pane:"isb",color:"#ffffff",weight:lv%10===0?2.2:1.3,opacity:.85,interactive:false,smoothFactor:0}).addTo(ISL);
if(best&&bd<1.2)L.marker(best,{pane:"isb",interactive:false,icon:L.divIcon({className:"",iconSize:[0,0],html:'<div class="isb-l">'+lv+'</div>'})}).addTo(ISL)}
var ex=[];for(i=4;i<M-4;i++)for(j=4;j<M-4;j++){var v=G[i*M+j],hi=1,lw=1;for(var a2=-4;a2<=4&&(hi||lw);a2++)for(var b2=-4;b2<=4;b2++){if(!a2&&!b2)continue;var w2=G[(i+a2)*M+j+b2];if(w2>=v)hi=0;if(w2<=v)lw=0}if(hi||lw)ex.push({h:hi,v:v,i:i,j:j})}
ex.sort(function(x,y){return x.h?(y.h?y.v-x.v:-1):(y.h?1:x.v-y.v)});var nh=0,nl=0;ex.forEach(function(e){if(e.h?nh++>=2:nl++>=2)return;L.marker([la(e.i),lo(e.j)],{pane:"isb",interactive:false,icon:L.divIcon({className:"",iconSize:[0,0],html:'<div class="isb-x '+(e.h?"hi":"lo")+'"><b>'+(e.h?tr2("A","H"):tr2("B","L"))+'</b><small>'+Math.round(e.v)+'</small></div>'})}).addTo(ISL)})}
function isbSet(){var cb=$("cisb"),d=WN.dom.it;if(!cb||!cb.checked||!d.D)return;var k=wnKey(d)+":"+(MC.parentNode&&MC.parentNode.id);if(k!==ISK){ISK=k;isbDraw()}}
if($("cisb"))$("cisb").onchange=function(){ISK="";if(this.checked)isbDraw();else ISL.clearLayers()};
setTimeout(function(){try{isbDraw()}catch(e){}},1500);

/* SIGMET / AIRMET: poligoni validi all'orario del fotogramma, con titolo sopra l'area */
map.createPane("sgp");map.getPane("sgp").style.zIndex=420;map.createPane("sgl");map.getPane("sgl").style.zIndex=445;
var SGL=L.layerGroup().addTo(map),SGK="";
function sgHH(e){var d=new Date(e*1000);return (d.getUTCHours()<10?"0":"")+d.getUTCHours()+"Z"}
function sgDraw(){SGL.clearLayers();var cb=$("csg");if(!cb||!cb.checked)return;var t=wnIdx(),inM=MC.parentNode&&MC.parentNode.id==="t-map";if(!inM)return;
(D.sg||[]).forEach(function(x){if(t<x.f||t>x.to)return;var air=x.k==="AIRMET",col=air?"#2f6fd0":"#e8302a",la=Math.max.apply(null,x.co.map(function(c){return c[0]})),lo=x.co.reduce(function(a,c){return a+c[1]},0)/x.co.length,
tx=x.k+" "+(air?x.hz:(x.hz+(x.q?" "+x.q:"")))+" · "+sgHH(x.f)+"–"+sgHH(x.to)+(x.l?" · "+x.l:"");
var pu='<div class="sg-pu"><b>'+esc(x.k+" "+x.id+" · "+x.hz+(x.q?" "+x.q:""))+'</b><br><span class="mut">'+tr2("Valido ","Valid ")+sgHH(x.f)+"–"+sgHH(x.to)+(x.l?" · "+tr2("quota ","level ")+esc(x.l):"")+'</span><div class="sg-raw">'+esc(x.raw||tr2("Testo non disponibile","Text not available"))+'</div></div>';
L.polygon(x.co,{pane:"sgp",color:col,weight:2,opacity:.95,dashArray:air?"6 4":null,fillColor:col,fillOpacity:.16,bubblingMouseEvents:false}).bindPopup(pu,{maxWidth:300}).addTo(SGL);
L.marker([la,lo],{pane:"sgl",icon:L.divIcon({className:"",iconSize:[0,0],html:'<div class="sg-l '+(air?"air":"sig")+'">'+esc(tx)+'</div>'})}).bindPopup(pu,{maxWidth:300}).addTo(SGL)})}
function sgSet(){var cb=$("csg");if(!cb)return;var k=(cb.checked?1:0)+":"+Math.floor(wnIdx()/900)+":"+(MC.parentNode&&MC.parentNode.id);if(k!==SGK){SGK=k;sgDraw()}}
if($("csg"))$("csg").onchange=function(){SGK="";sgDraw()};
setTimeout(function(){try{sgDraw()}catch(e){}},1600);
/* GAFOR stimato: aree colorate per fascia oraria, tocco = valori */
map.createPane("gfp");map.getPane("gfp").style.zIndex=415;map.createPane("gfl");map.getPane("gfl").style.zIndex=441;
var GFL=L.layerGroup().addTo(map),GFK="";
function gfLab(v){return "ODMX".charAt(Math.floor(v/10))+(v%10?String(v%10):"")}
function gfSlot(t){var g=D.gf,b=0,bd=1e12;(g.off||[]).forEach(function(o,k){var d=Math.abs(t-(g.t0+o*3600));if(d<bd){bd=d;b=k}});return b}
function gfDraw(){GFL.clearLayers();var cb=$("cgf"),g=D.gf;if(!cb||!cb.checked||!g||!g.p||!(MC.parentNode&&MC.parentNode.id==="t-map"))return;var k=gfSlot(wnIdx()),col=g.col||["#2e9e4f","#3aa6dd","#f29a3c","#d4001a"],DS=[tr2("condizioni favorevoli","favourable conditions"),tr2("condizioni medie","medium conditions"),tr2("condizioni medie (peggiori)","medium conditions (worse)"),tr2("condizioni critiche","critical conditions")];
Object.keys(g.p).forEach(function(n){var row=g.a[n];if(!row)return;var v=row[k],c=Math.floor(v/10),pu='<div class="sg-pu"><b>GAFOR '+tr2("area ","area ")+n+(n==="6"?" · LIRU":"")+'</b><br><span class="mut">'+tr2("Stima del modello, non ufficiale","Model estimate, not official")+'</span><div class="gf-t">'+row.map(function(x,q){var cc=Math.floor(x/10);return '<span class="gf-r'+(q===k?" on":"")+'"><i style="background:'+col[cc]+';color:'+(cc===1||cc===3?"#fff":"#111")+'">'+gfLab(x)+'</i>'+sgHH(g.t0+g.off[q]*3600)+'</span>'}).join("")+'</div><div>'+gfLab(v)+' · '+DS[c]+'</div></div>';
L.polygon(g.p[n],{pane:"gfp",color:"#fff",weight:1.5,opacity:.9,fillColor:col[c],fillOpacity:.36,bubblingMouseEvents:false}).bindPopup(pu,{maxWidth:280}).addTo(GFL);
var c0=g.c[n];if(c0)L.marker(c0,{pane:"gfl",icon:L.divIcon({className:"",iconSize:[0,0],html:'<div class="gf-b" style="background:'+col[c]+';color:'+(c===1||c===3?"#fff":"#111")+'"><b>'+n+'</b><span>'+gfLab(v)+'</span></div>'})}).bindPopup(pu,{maxWidth:280}).addTo(GFL)})}
function gfSet(){var cb=$("cgf");if(!cb)return;var k=(cb.checked?1:0)+":"+(D.gf&&D.gf.t0?gfSlot(wnIdx()):0)+":"+(MC.parentNode&&MC.parentNode.id);if(k!==GFK){GFK=k;gfDraw()}}
if($("cgf"))$("cgf").onchange=function(){GFK="";gfDraw()};
if($("cgf")&&!(D.gf&&D.gf.p)){$("cgf").disabled=true;$("cgf").parentNode.style.opacity=.45}
function windSet(F,h){if(!WN.on)return;var d=WD();if(d.D&&Date.now()-d.t>1500000)wnFetch(d);if(d.D&&wnKey(d)!==d.k)wnField(d)}
function wnDomSync(){var it=true;if(it===WN.it)return;WN.it=it;if(!WN.on)return;if(WN.cx)WN.cx.clearRect(0,0,WN.cv.width,WN.cv.height);var d=WD();if(!d.D)wnFetch(d);else wnField(d);wnLegend();WN.P.forEach(wnSeed)}
function wnSync(){var on=!!($("cwd")&&$("cwd").checked);WN.on=on;if(on){wnInit();WN.cv.style.display="";var d=WD();if(!d.D)wnFetch(d);else wnField(d);wnLegend();if(!WN.raf)WN.raf=requestAnimationFrame(wnTick)}else{WNM.clearLayers();if(WN.cv){WN.cv.style.display="none";WN.cx&&WN.cx.clearRect(0,0,WN.cv.width,WN.cv.height)}clearTimeout(WN.raf);WN.raf=0;wnLegend()}}
if($("cwd"))$("cwd").onchange=wnSync;if($("cwd")&&$("cwd").checked)setTimeout(wnSync,600);
/* mini mappa nella scheda Briefing: satellite + radar + circuiti, con la pista in uso illuminata */
var CMX=null,CMK="";
var NSB=document.createElement("div");NSB.id="nsel-bar";NSB.hidden=true;NSB.innerHTML='<b>'+tr2("Seleziona punti intermedi","Select intermediate points")+'</b><span class="nsc">'+tr2("scelti: ","chosen: ")+'<span id="nsel-n">0</span></span><button type="button" id="nsel-ok">'+tr2("Completa","Done")+'</button>';document.body.appendChild(NSB);
function nselUp(){Object.keys(NVM).forEach(function(id){var sl=NWP.some(function(w){return w.id===id});NVM[id].setIcon(L.divIcon({className:"nvp"+(sl?" sel":""),iconSize:[16,16],html:"<i></i>"}))});var c=document.getElementById("nsel-n");if(c)c.textContent=NWP.length;NSL.clearLayers();NWP.forEach(function(w){if(!NVM[w.id])L.circleMarker([w.lat,w.lon],{radius:12,color:"#e53935",weight:3,fillOpacity:.15,interactive:false}).addTo(NSL)});var R=navRoute();if(R)L.polyline(R.v.map(function(v){return v.ll}),{color:"#ff9f1c",weight:3,dashArray:"6 6",interactive:false}).addTo(NSL)}
function navTog(id){var q=(D.nwp||[]).filter(function(x){return x.id===id})[0];if(!q){var ap=(D.a||[]).filter(function(x){return x[0]===id})[0];if(ap)q={id:id,n:id,lat:ap[1],lon:ap[2]}}if(!q)return;if(NWP.some(function(w){return w.id===id}))NWP=NWP.filter(function(w){return w.id!==id});else{if(NDEST&&NDEST.id===id)NDEST=null;NWP.push(q)}navWUpd();nselUp()}
function nselStart(){NSEL=true;if(window.__mount)window.__mount();var c=$("cnp");if(c&&!c.checked){c.checked=true;ptsChg.call(c)}NSL.addTo(map);NSB.hidden=false;map.closePopup();if(window.__openTab)window.__openTab("map");nselUp();setTimeout(function(){map.invalidateSize();cplSync();fitTo(L.latLng(C).toBounds(190000))},120)}
function nselEnd(){NSEL=false;NSB.hidden=true;NSL.clearLayers();if(window.__openTab)window.__openTab("office");navWUpd();if(BRK==="nav")navGo();CMK=""}
document.addEventListener("click",function(e){var q3=e.target.closest&&e.target.closest("#cm-3d");if(q3){e.stopPropagation();m3Tog(false);return}var t=e.target.closest&&e.target.closest("#nv-pick,#nsel-ok");if(!t)return;e.stopPropagation();e.preventDefault();if(t.id==="nv-pick")nselStart();else nselEnd()},true);
function cmSync(){if(!RWM)return;var w=document.getElementById("t-office");if(!w||!w.classList.contains("on"))return;var mode=BRK==="cons"?"cons":BRK==="nav"?"nav":"tg",key=mode,R=null;
if(mode==="cons")key+=":"+CSEL;if(mode==="nav"){R=navRoute();if(!R)mode="tg";key="nav:"+(R?R.v.map(function(v){return v.n+v.ll[0].toFixed(2)+v.ll[1].toFixed(2)}).join("|"):"")}
if(mode==="tg")key="tg";if(key===CMK)return;CMK=key;RWM.invalidateSize();if(CMX){RWM.removeLayer(CMX);CMX=null}
var lb=document.getElementById("cm-use"),hh=document.getElementById("cm-h");
var nt=document.getElementById("cm-note");if(nt)nt.hidden=mode!=="tg";
if(mode==="tg"){RWG.addTo(RWM);if(hh)hh.textContent=tr2("Circuiti · radar e pista in uso","Circuits · radar and runway in use");RWM.setView(RM,12.5);rwHi();return}
RWM.removeLayer(RWG);if(RWH){RWM.removeLayer(RWH);RWH=null}CMX=L.layerGroup().addTo(RWM);
function lab(ll,t,cl,n){L.marker(ll,{interactive:false,zIndexOffset:500,icon:L.divIcon({className:"",iconSize:[0,0],html:'<div class="cm-w"><div class="cm-d '+cl+'">'+(n||"")+'</div><div class="cm-l">'+esc(t)+'</div></div>'})}).addTo(CMX)}
function lin(ll){L.polyline(ll,{color:"#fff",weight:8,opacity:.85,interactive:false}).addTo(CMX);L.polyline(ll,{color:"#ff9f1c",weight:4,opacity:1,interactive:false}).addTo(CMX)}
var b=L.latLngBounds([RM]);
if(mode==="cons"){var pts=(D.cpt||[]).filter(function(x){return CSEL&&CSEL!=="ALL"?x.id===CSEL:true});if(hh)hh.textContent=tr2("Consolidation · radar e posizione","Consolidation · radar and position");
pts.forEach(function(q){lin([RM,[q.lat,q.lon]]);lab([q.lat,q.lon],q.n+" · "+q.d+" NM "+q.b,"arr");b.extend([q.lat,q.lon])});lab(RM,"LIRU","lir");
if(lb)lb.textContent=pts.length===1?pts[0].n+" · "+pts[0].d+" NM "+pts[0].b:tr2("Tutte le posizioni","All positions");RWM.fitBounds(b,{padding:[40,40],maxZoom:11})}
else{if(hh)hh.textContent=tr2("Navigation · radar e rotta","Navigation · radar and route");var ll=R.v.map(function(v){return v.ll}),tot=0;
lin(ll);
R.v.forEach(function(v,i){b.extend(v.ll);if(i>0)tot+=nmD(R.v[i-1].ll[0],R.v[i-1].ll[1],v.ll[0],v.ll[1]);var md=i>0&&i<R.v.length-1;lab(v.ll,v.n,i===0?"dep":(md?"wp":"arr"),md?i:"")});
if(lb)lb.textContent=R.v.map(function(v){return v.n}).join(" → ")+" · "+Math.round(tot)+" NM";RWM.fitBounds(b,{padding:[40,40],maxZoom:11})}}
var RWM=null,RWU=null,RWG=null,RWH=null,TH16=[41.9570,12.5000],TH34=[41.9478,12.5044];
/* ===== 3D vero (MapLibre, caricata solo al tocco su 3D) ===== */
var M3=null,M3L=null,M3K=[],M3A=0;
function m3Load(){if(M3L)return M3L;M3L=new Promise(function(ok,ko){var l=document.createElement("link");l.rel="stylesheet";l.href="maplibre-gl.css";document.head.appendChild(l);var sc=document.createElement("script");sc.src="maplibre-gl-csp.js";sc.onload=function(){try{maplibregl.setWorkerUrl("maplibre-gl-csp-worker.js");ok()}catch(e){ko(e)}};sc.onerror=function(){ko(new Error("load"))};document.head.appendChild(sc)});M3L.catch(function(){M3L=null});return M3L}
function m3Pts(hdg,side,off){var th=hdg*Math.PI/180,P=function(s,d){d=d*side;var e=s*Math.sin(th)+d*(-Math.cos(th)),n=s*Math.cos(th)+d*Math.sin(th);return [e*1852,n*1852]},S0=-.28,S1=.28,up=S1+.65,dn=S0-.65,lat=.8+off;return [P(S0,0),P(up,0),P(up,lat),P(dn,lat),P(dn,0),P(S0,0)]}
function m3LL(p){return [RM[1]+p[0]/(111320*Math.cos(RM[0]*Math.PI/180)),RM[0]+p[1]/111320]}
function m3Off2(ll,e,n){return [ll[0]+e/(111320*Math.cos(ll[1]*Math.PI/180)),ll[1]+n/111320]}
function m3Quad(a,b,w){var m=[(a[0]+b[0])/2,(a[1]+b[1])/2],cs=Math.cos(m[1]*Math.PI/180),dx=(b[0]-a[0])*111320*cs,dy=(b[1]-a[1])*111320,L2=Math.hypot(dx,dy)||1,nx=-dy/L2*w,ny=dx/L2*w;return [m3Off2(a,nx,ny),m3Off2(b,nx,ny),m3Off2(b,-nx,-ny),m3Off2(a,-nx,-ny),m3Off2(a,nx,ny)]}
function m3Brg2(a,b){var cs=Math.cos((a[1]+b[1])*Math.PI/360);return (Math.atan2((b[0]-a[0])*cs,b[1]-a[1])*180/Math.PI+360)%360}
function m3Dist(a,b){var cs=Math.cos((a[1]+b[1])*Math.PI/360);return Math.hypot((b[0]-a[0])*cs,b[1]-a[1])*111320}
function m3Dens(P,step){var o=[P[0]];for(var i=1;i<P.length;i++){var a=P[i-1],b=P[i],n=Math.max(1,Math.round(m3Dist(a,b)/step));for(var k=1;k<=n;k++){var f=k/n;o.push([a[0]+(b[0]-a[0])*f,a[1]+(b[1]-a[1])*f,(a[2]||0)+((b[2]||0)-(a[2]||0))*f])}}return o}
function m3Rib(F,P,col,w){for(var i=0;i<P.length-1;i++){var al=((P[i][2]||0)+(P[i+1][2]||0))/2,q=m3Quad(P[i],P[i+1],w);F.push({type:"Feature",properties:{k:"rib",c:col,b:Math.max(0,al-15),h:al+12},geometry:{type:"Polygon",coordinates:[q]}});if(al>30)F.push({type:"Feature",properties:{k:"cur",c:col,b:0,h:Math.max(1,al-15)},geometry:{type:"Polygon",coordinates:[m3Quad(P[i],P[i+1],w*.22)]}})}}
function m3Ring(c,r,al){var o=[];for(var i=0;i<=40;i++){var a=-i/40*2*Math.PI,q=m3Off2(c,r*Math.sin(a),r*Math.cos(a));q.push(al);o.push(q)}return o}
function m3Kind(){var t=142;try{t=JSON.parse(localStorage.getItem("fuel")||"{}").tank||142}catch(e){}return window.ACS?ACS.kind(t):"c172"}
function m3Bb(b,p){b[0][0]=Math.min(b[0][0],p[0]);b[0][1]=Math.min(b[0][1],p[1]);b[1][0]=Math.max(b[1][0],p[0]);b[1][1]=Math.max(b[1][1],p[1])}
function m3Scene(){var u=RWU==null?null:String(RWU).replace(/[^0-9]/g,""),mode=BRK==="cons"?"cons":BRK==="nav"?"nav":"tg",R=null,F=[],marks=[],path=[],wp=[],view,span=260,dur=36000;
if(mode==="nav"){R=navRoute();if(!R)mode="tg"}
if(mode==="cons"){var pts=(D.cpt||[]).filter(function(x){return CSEL&&CSEL!=="ALL"?x.id===CSEL:true});if(!pts.length)mode="tg";else{
pts.forEach(function(q){m3Rib(F,m3Ring([q.lon,q.lat],1500,300),"#ff9f1c",30);marks.push({ll:[q.lon,q.lat],t:q.n+" · "+q.d+" NM "+q.b,c:"cl"})});marks.push({ll:[RM[1],RM[0]],t:"LIRU",c:"cl"});
path=m3Ring([pts[0].lon,pts[0].lat],1500,300);span=450;dur=30000;pts.slice(0,4).forEach(function(q){wp.push({ll:[q.lon,q.lat],r:3200})});
if(pts.length===1){var dd=m3Dist([RM[1],RM[0]],[pts[0].lon,pts[0].lat]);view={c:[pts[0].lon,pts[0].lat],z:12.1,b:dd>1800?m3Brg2([RM[1],RM[0]],[pts[0].lon,pts[0].lat]):0}}
else{var bb=[[1e9,1e9],[-1e9,-1e9]];pts.forEach(function(q){m3Bb(bb,[q.lon,q.lat])});m3Bb(bb,[RM[1],RM[0]]);view={bb:bb,b:0}}}}
if(mode==="nav"){var ll=R.v.map(function(v){return [v.ll[1],v.ll[0],0]}),bb2=[[1e9,1e9],[-1e9,-1e9]],tot=0;ll.forEach(function(p,i){m3Bb(bb2,p);if(i)tot+=m3Dist(ll[i-1],p)});
var dg=m3Dist(bb2[0],bb2[1]),dn=m3Dens(ll,Math.max(100,tot/90)),cu=0;dn.forEach(function(p,i){if(i)cu+=m3Dist(dn[i-1],p);var f=tot?cu/tot:0;p[2]=450*Math.max(0,Math.min(1,f/.12,(1-f)/.12))});
m3Rib(F,dn,"#ff9f1c",Math.max(30,dg/170));path=dn;span=Math.max(200,dg*.05);dur=Math.max(40000,Math.min(120000,tot/3));
R.v.forEach(function(v,i){marks.push({ll:ll[i],t:(i===0?"🛫 ":i===R.v.length-1?"🏁 ":"")+v.n,c:"cl"})});view={bb:bb2,b:m3Brg2(ll[0],ll[ll.length-1])};
var st=Math.max(1,Math.floor((ll.length-1)/4));for(var q=0;q<ll.length;q+=st)wp.push({ll:ll[q],r:Math.max(3000,Math.min(9000,dg/8))});if((ll.length-1)%st)wp.push({ll:ll[ll.length-1],r:Math.max(3000,Math.min(9000,dg/8))});wp=wp.slice(0,6)}
if(mode==="tg"){var AL=[0,300,300,300,150,0],C=[["34",340,1,0,"#ffd54f"],["16",160,-1,.12,"#4dd0e1"]];C.forEach(function(c){var on=!u||u===c[0],p=m3Dens(m3Pts(c[1],c[2],c[3]).map(m3LL).map(function(q,i){return [q[0],q[1],AL[i]]}),130);m3Rib(F,p,on?c[4]:"#9aa3ad",on?34:16);if(on&&!path.length)path=p});
var xa=TH16,xb=TH34,A=[xa[1],xa[0]],B=[xb[1],xb[0]];F.push({type:"Feature",properties:{k:"rwy",c:"#fff59d",b:0,h:14},geometry:{type:"Polygon",coordinates:[m3Quad(A,B,40)]}});
marks.push({ll:A,t:"16",c:"rw-n"+(u==="16"?" on":"")},{ll:B,t:"34",c:"rw-n"+(u==="34"?" on":"")});
var q=m3Pts(340,1,0).map(m3LL),q2=m3Pts(160,-1,.12).map(m3LL);marks.push({ll:[(q[2][0]+q[1][0])/2,(q[2][1]+q[1][1])/2],t:"RWY 34 · LH",c:"cl"},{ll:[(q2[2][0]+q2[1][0])/2,(q2[2][1]+q2[1][1])/2],t:"RWY 16 · RH",c:"cl"});
view={c:[RM[1],RM[0]],z:12.2,b:u==="16"?160:340};dur=40000;span=340;wp.push({ll:[RM[1],RM[0]],r:2800})}
var L0=0,cum=[0];for(var k=1;k<path.length;k++){L0+=m3Dist(path[k-1],path[k]);cum.push(L0)}
return {mode:mode,F:{type:"FeatureCollection",features:F},marks:marks,path:path,cum:cum,len:L0,view:view,span:span,dur:dur,u:u,wp:wp}}
function m3Key(){var u=RWU==null?null:String(RWU).replace(/[^0-9]/g,""),mode=BRK==="cons"?"cons":BRK==="nav"?"nav":"tg",k=mode;if(mode==="nav"){var R=navRoute();if(!R)k="tg:"+u;else k="nav:"+R.v.map(function(v){return v.n+v.ll[0].toFixed(2)+v.ll[1].toFixed(2)}).join("|")}else if(mode==="cons")k+=":"+CSEL+":"+(D.cpt||[]).length;else k+=":"+u;return k}
/* fenomeni */
function m3Rnd(seed){var s=seed;return function(){s=(s*9301+49297)%233280;return s/233280}}
function m3Disc(c,r,n){var o=[];for(var i=0;i<=n;i++){var a=i/n*2*Math.PI;o.push(m3Off2(c,r*Math.sin(a),r*Math.cos(a)))}return o}
var M3S=1;function m3Pf(F,k,c,r,b,h,col){F.push({type:"Feature",properties:{k:k,c:col,b:b*M3S,h:h*M3S},geometry:{type:"Polygon",coordinates:[m3Disc(c,r,14)]}})}
function m3Ph(h,i){var c=(h.weather_code&&h.weather_code[i])||0,v=h.visibility?h.visibility[i]:null,cp=(h.cape&&h.cape[i])||0,pr=(h.precipitation&&h.precipitation[i])||0,o={};
if(c===45||c===48||(v!=null&&v<1000))o.fog=(v!=null&&v<400)?2:1;else if(v!=null&&v<4000)o.mist=1;
if(c>=95){o.cb=1;o.ts=1}else if(cp>=1200&&c>=80)o.cb=1;else if(cp>=500&&c>=80&&c<=86)o.tcu=1;
if(!o.cb&&!o.tcu&&((c>=51&&c<=67)||(c>=71&&c<=77)||(c>=80&&c<=86)))o.ns=1;
if(pr>=.2&&(o.ns||o.cb||o.tcu))o.rain=pr;var lo=(h.cloud_cover_low&&h.cloud_cover_low[i])||0,T=h.temperature_2m?h.temperature_2m[i]:null,Td=h.dew_point_2m?h.dew_point_2m[i]:null;if(lo>=50&&T!=null&&Td!=null&&!o.fog){var bs=Math.max(0,(T-Td)*400)*.3048;if(bs<1200){o.st=bs;o.lo=lo}}return o}
function m3Sp(F,k,ll,w,h,a,al){F.push({k:k,ll:ll,w:w,h:h,a:a*M3S,al:al||1,v:Math.floor(Math.abs(ll[0]*1000+ll[1]*777))})}
function m3WxF(F,o,c,r,db,seed,tsC){var R=m3Rnd(seed),i,p,a,d,rp=function(m){a=R()*6.28;d=Math.sqrt(R())*r*m;return m3Off2(c,d*Math.sin(a),d*Math.cos(a))};
if(o.fog||o.mist){for(i=0;i<20;i++){var w=r*(.45+R()*.4);m3Sp(F,"fog",rp(.8),w,w*.3,0,o.fog?.9:.55)}}
if(o.st!=null){var nb=o.lo>=75?18:10;for(i=0;i<nb;i++){var w2=r*(.4+R()*.3);m3Sp(F,"st",rp(.85),w2,w2*.3,o.st,.92)}}
if(o.ns){for(i=0;i<16;i++){var w3=r*(.5+R()*.4);m3Sp(F,"ns",rp(.8),w3,w3*.4,250+R()*40,.85)}}
if(o.rain){for(i=0;i<14;i++){m3Sp(F,"rain",rp(.8),r*.16,250,0,.6)}}
if(o.cb||o.tcu){var q=m3Off2(c,Math.sin(db*Math.PI/180)*r*.9,Math.cos(db*Math.PI/180)*r*.9);
if(o.cb){m3Sp(F,"ns",q,r*.9,r*.34,250,.9);m3Sp(F,"cb",m3Off2(q,r*.12,-r*.05),r*.5,r*.7,250,1);m3Sp(F,"cb",m3Off2(q,-r*.15,r*.08),r*.6,r*.85,250,1);if(o.ts)tsC.push({c:q,r:r*.25})}
else{m3Sp(F,"cb",q,r*.35,r*.5,250,1)}}}
var TEXC={};
function m3Tex(k,v){var kk=k==="st"?"cu":k,key=kk+(v%3);if(TEXC[key])return TEXC[key];var W=kk==="cb"?256:kk==="rain"?64:256,H=kk==="cb"?256:kk==="rain"?256:128,cv=document.createElement("canvas");cv.width=W;cv.height=H;var cx=cv.getContext("2d"),R=m3Rnd(97+(v%3)*13+kk.length*7);
function puff(x,y,r,c0,c1,al){var g=cx.createRadialGradient(x,y,r*.1,x,y,r);g.addColorStop(0,"rgba("+c0+","+al+")");g.addColorStop(.6,"rgba("+c1+","+al*.8+")");g.addColorStop(1,"rgba("+c1+",0)");cx.fillStyle=g;cx.beginPath();cx.arc(x,y,r,0,6.2832);cx.fill()}
var i;
if(kk==="cu"){for(i=0;i<18;i++){var x=W*(.14+.72*R()),r=H*(.2+.2*R())*(1-Math.abs(x-W/2)/W*.7);puff(x,H*.68-r*.4*R(),r,"255,255,255","226,231,239",.95)}
cx.globalCompositeOperation="source-atop";var g=cx.createLinearGradient(0,H*.4,0,H*.85);g.addColorStop(0,"rgba(120,130,150,0)");g.addColorStop(1,"rgba(110,120,140,.55)");cx.fillStyle=g;cx.fillRect(0,0,W,H)}
else if(kk==="ns"){for(i=0;i<30;i++){var x2=W*(.1+.8*R()),r2=H*(.22+.25*R());puff(x2,H*(.4+.25*R()),r2,"158,166,178","122,130,143",.9)}
for(i=0;i<8;i++)puff(W*(.1+.8*R()),H*(.72+.1*R()),H*.14,"120,128,140","100,108,120",.6)}
else if(kk==="fog"){for(i=0;i<7;i++)puff(W*(.12+.76*R()),H*(.45+.3*R()),H*(.35+.2*R()),"255,255,255","245,248,250",.6)}
else if(kk==="cb"){for(i=0;i<9;i++){var t=i/8,y=H*(.92-t*.5),rr=W*(.2+.06*t)*(.92+.2*R()),dk=Math.round(150+t*95);puff(W*.5+(R()-.5)*W*.06,y,rr,dk+","+dk+","+Math.round(dk+8),Math.round(dk*.92)+","+Math.round(dk*.92)+","+Math.round(dk*.92+10),.97)}
puff(W*.5,H*.88,W*.3,"132,138,152","110,116,130",.9);
for(i=0;i<9;i++){var ax=W*(.1+.8*i/8),ay=H*(.3+.05*R()),ar=W*(.11+.05*R());puff(ax,ay,ar,"250,250,255","226,229,240",.97)}
for(i=0;i<6;i++)puff(W*(.3+.4*i/5),H*(.2+.04*R()),W*(.1+.04*R()),"255,255,255","238,240,248",.97)}
else{for(i=0;i<16;i++){var x3=W*(.1+.8*R());cx.strokeStyle="rgba(185,208,240,.55)";cx.lineWidth=2+R()*2;cx.beginPath();cx.moveTo(x3,0);cx.lineTo(x3-10,H);cx.stroke()}
cx.globalCompositeOperation="destination-in";var g2=cx.createLinearGradient(0,0,0,H);g2.addColorStop(0,"rgba(0,0,0,.8)");g2.addColorStop(1,"rgba(0,0,0,0)");cx.fillStyle=g2;cx.fillRect(0,0,W,H)}
if(kk!=="rain"){cx.globalCompositeOperation="destination-in";cx.save();cx.translate(W/2,H/2);cx.scale(W/2,H/2);var mg=cx.createRadialGradient(0,0,0,0,0,1);mg.addColorStop(0,"#000");mg.addColorStop(.68,"#000");mg.addColorStop(1,"rgba(0,0,0,0)");cx.fillStyle=mg;cx.fillRect(-1,-1,2,2);cx.restore()}
return TEXC[key]=cv.toDataURL()}
function m3SprSet(mp,list){var st=mp.__spr||(mp.__spr={arr:[]});st.arr.forEach(function(x){x.mk.remove()});st.arr=[];
list.slice(0,450).forEach(function(o){var el=document.createElement("div");el.className="spr";var im=document.createElement("img");im.src=m3Tex(o.k,o.v);im.draggable=false;im.style.opacity=o.al;el.appendChild(im);var lb=null;if(o.lb){lb=document.createElement("span");lb.className="cl";lb.textContent=o.lb;lb.style.position="absolute";lb.style.zIndex="5";el.appendChild(lb)}st.arr.push({o:o,im:im,el:el,lb:lb,mk:new maplibregl.Marker({element:el,anchor:"center"}).setLngLat(o.ll).addTo(mp)})});
if(!st.on){st.on=1;mp.on("move",function(){m3SprPos(mp)})}m3SprPos(mp)}
function m3SprPos(mp){var st=mp.__spr;if(!st)return;var z=mp.getZoom(),sp=Math.sin(mp.getPitch()*Math.PI/180);
st.arr.forEach(function(x){var o=x.o,mpp=40075016*Math.cos(o.ll[1]*Math.PI/180)/(512*Math.pow(2,z)),w=o.w/mpp,h=o.h/mpp*sp,lf=o.a/mpp*sp,im=x.im;if(w<2){im.style.display="none";if(x.lb)x.lb.style.display="none";return}if(x.lb){x.lb.style.display="block";x.lb.style.left="0px";x.lb.style.top=(-lf-Math.max(2,h)-9)+"px"}im.style.display="block";
im.style.width=w+"px";im.style.height=Math.max(2,h)+"px";im.style.left=(-w/2)+"px";im.style.top=(-lf-Math.max(2,h))+"px";x.el.style.zIndex=String(1000+Math.round(mp.project(o.ll).y))})}
function m3Bolt(mp,tc,S){mp.__bl=mp.__bl||[];mp.__bl.forEach(function(m){m.remove()});mp.__bl=[];var z=mp.getZoom(),sp=Math.sin(mp.getPitch()*Math.PI/180);
tc.forEach(function(t){var ll=m3Off2(t.c,(Math.random()-.5)*t.r*1.2,(Math.random()-.5)*t.r*1.2),mpp=40075016*Math.cos(ll[1]*Math.PI/180)/(512*Math.pow(2,z)),hp=Math.max(10,250*S/mpp*sp),pts=[],x=0;for(var i=0;i<=8;i++){x+=(Math.random()-.5)*hp*.25;pts.push((12+x).toFixed(1)+","+(hp*i/8).toFixed(1))}
var el=document.createElement("div");el.className="bolt";el.style.zIndex="9000";el.innerHTML='<svg width="24" height="'+hp+'" style="position:absolute;left:-12px;top:'+(-hp)+'px;overflow:visible"><polyline points="'+pts.join(" ")+'" fill="none" stroke="#fffbd0" stroke-width="3" stroke-linejoin="bevel" style="filter:drop-shadow(0 0 4px #ffe96a)"/></svg>';mp.__bl.push(new maplibregl.Marker({element:el,anchor:"center"}).setLngLat(ll).addTo(mp))})}
function m3BoltClr(mp){(mp.__bl||[]).forEach(function(m){m.remove()});mp.__bl=[]}
function m3Ex(mp,id,src,k,op){mp.addLayer({id:id,type:"fill-extrusion",source:src,filter:k?["==",["get","k"],k]:["has","c"],paint:{"fill-extrusion-color":["get","c"],"fill-extrusion-base":["get","b"],"fill-extrusion-height":["get","h"],"fill-extrusion-opacity":op}})}
function m3Wl(mp){}
function m3WxDraw(){var sc=M3&&M3.__sc,wx=M3&&M3.__wx;if(!sc||!wx||!M3.__ok)return;var T0=wx[0].hourly.time,hr=TSEL?T0.indexOf(TSEL):0;if(hr<0)hr=TSEL&&TSEL>T0[T0.length-1]?T0.length-1:0;M3.__tsel=TSEL;var F=[],tags=[],tsC=[],wo=[];
sc.wp.forEach(function(w,i){var d=wx[i]&&wx[i].hourly;if(!d)return;var o=m3Ph(d,hr);wo.push({ll:w.ll,r:w.r,o:o});m3WxF(F,o,w.ll,w.r,sc.view.b||0,17+i*31,tsC);
var add=function(t){if(tags.indexOf(t)<0)tags.push(t)};if(o.fog)add("🌫 "+tr2("Nebbia","Fog"));else if(o.mist)add("🌫 "+tr2("Foschia","Mist"));if(o.st!=null)add("☁️ "+tr2("Nubi basse","Low cloud")+" ~"+Math.round(o.st/.3048/10)*10+" ft");if(o.ns)add("☁️ NS"+(o.rain?" · "+tr2("pioggia","rain"):""));if(o.cb)add("⛈ CB"+(o.ts?" · "+tr2("fulmini","lightning"):""));else if(o.tcu)add("☁️ TCU")});
m3SprSet(M3,F);M3.__wo=wo;M3.__ts=tsC;M3.__on=0;m3BoltClr(M3);
var w=document.querySelector(".cm-wrap"),pl=document.getElementById("m3p");if(!pl&&w){pl=document.createElement("div");pl.id="m3p";w.appendChild(pl)}if(pl)pl.textContent=(tags.length?tags.join("  ·  "):"☀️ "+tr2("Nessun fenomeno significativo","No significant weather"))}
function m3Wx(){var sc=M3.__sc;if(!sc||!sc.wp.length)return;var key=M3.__key+"|"+new Date().toISOString().slice(0,13);if(M3.__wxk===key)return;M3.__wxk=key;var la=sc.wp.map(function(w){return w.ll[1].toFixed(3)}).join(","),lo=sc.wp.map(function(w){return w.ll[0].toFixed(3)}).join(",");
function rq(m){return fetch("https://api.open-meteo.com/v1/forecast?latitude="+la+"&longitude="+lo+"&hourly="+NVARS+"&models="+m+"&wind_speed_unit=kn&timezone=UTC&forecast_hours=36").then(function(r){if(!r.ok)throw new Error("HTTP "+r.status);return r.json()})}
rq(D.br.best||"icon_eu").catch(function(){return rq("icon_eu")}).then(function(d){if(!M3||M3.__wxk!==key)return;M3.__wx=Array.isArray(d)?d:[d];m3WxDraw()}).catch(function(){M3&&(M3.__wxk=null)})}
function m3Apply(){var sc=m3Scene();M3.__sc=sc;M3.__key=m3Key();M3.__kind=m3Kind();M3.__hr=0;M3K.forEach(function(m){m.remove()});M3K=[];
M3.getSource("cir").setData(sc.F);sc.marks.forEach(function(m){var e=document.createElement("div");e.className=m.c;e.textContent=m.t;M3K.push(new maplibregl.Marker({element:e}).setLngLat(m.ll).addTo(M3))});
var v=sc.view;if(v.bb)M3.fitBounds(v.bb,{padding:55,pitch:58,bearing:v.b,duration:900,maxZoom:13});else M3.easeTo({center:v.c,zoom:v.z,pitch:62,bearing:v.b,duration:900});M3.__t0=null;
M3.__wx=null;M3.__wxk=null;m3SprSet(M3,[]);m3Wx()}
function m3PlaneSet(sc,frac,kind){var P=sc.path;if(!P||P.length<2)return;var d=Math.max(0,Math.min(1,frac))*sc.len,i=1;while(i<P.length-1&&sc.cum[i]<d)i++;var a=P[i-1],b=P[i],sl=sc.cum[i]-sc.cum[i-1]||1,f=Math.max(0,Math.min(1,(d-sc.cum[i-1])/sl)),pos=[a[0]+(b[0]-a[0])*f,a[1]+(b[1]-a[1])*f],hd=m3Brg2(a,b),alt=(a[2]||0)+((b[2]||0)-(a[2]||0))*f+40,st=M3.__pl;
if(!st||st.kind!==kind){if(st)st.mk.remove();var el=document.createElement("div"),sv=ACS.svg(kind,100);el.className="plane";el.innerHTML='<div class="psh">'+sv+'</div><div class="pbd">'+sv+'</div>';st=M3.__pl={kind:kind,el:el,mk:new maplibregl.Marker({element:el,anchor:"center"}).setLngLat(pos).addTo(M3)}}
st.hd=hd;st.alt=alt;st.span=sc.span;st.pos=pos;st.mk.setLngLat(pos);m3PlaneSt()}
function m3PlaneSt(){var st=M3&&M3.__pl;if(!st)return;var pt=M3.getPitch(),sp=Math.sin(pt*Math.PI/180),mpp=40075016*Math.cos(st.pos[1]*Math.PI/180)/(512*Math.pow(2,M3.getZoom())),sz=Math.max(24,st.span/mpp*1.05),lf=st.alt/mpp*sp,tf="perspective(900px) rotateX("+pt+"deg) rotateZ("+(st.hd-M3.getBearing())+"deg)",b=st.el.lastChild,h=st.el.firstChild,al=1;
(M3.__wo||[]).forEach(function(w){if(m3Dist(w.ll,st.pos)>w.r*1.3)return;var o=w.o,A=st.alt;if((o.fog&&A<(o.fog===2?150:110))||(o.mist&&A<55)||(o.ns&&A>=250&&A<=440)||(o.st!=null&&A>=o.st&&A<=o.st+200))al=.3});
b.style.cssText="width:"+sz+"px;height:"+sz+"px;left:"+(-sz/2)+"px;top:"+(-sz/2-lf)+"px;transform:"+tf+";opacity:"+al;h.style.cssText="width:"+sz+"px;height:"+sz+"px;left:"+(-sz/2)+"px;top:"+(-sz/2)+"px;transform:"+tf;st.el.style.zIndex=String(1000+Math.round(M3.project(st.pos).y)+8)}
var M3T=0;
function m3Frame(ts){if(!M3||!M3.__ok)return;requestAnimationFrame(m3Frame);var ow=document.getElementById("t-office");if(!ow||!ow.classList.contains("on"))return;if(ts-M3T<50)return;M3T=ts;var sc=M3.__sc;if(!sc)return;var na=document.body.classList.contains("noanim"),fr;if(na)fr=sc.mode==="nav"?.5:.1;else{if(M3.__t0==null)M3.__t0=ts;var ph=(ts-M3.__t0)/sc.dur;fr=sc.mode==="nav"?Math.min(1,(ph%1.12)/1):ph%1}
try{m3PlaneSet(sc,fr,M3.__kind)}catch(e){}
if(M3.__ts&&M3.__ts.length){try{if(na){if(!M3.__on){m3Bolt(M3,M3.__ts,1);M3.__on=1}}else{if(M3.__fn==null)M3.__fn=ts+800;if(!M3.__on&&ts>=M3.__fn){m3Bolt(M3,M3.__ts,1);M3.__on=1;M3.__fe=ts+190}else if(M3.__on&&ts>=M3.__fe){m3BoltClr(M3);M3.__on=0;M3.__fn=ts+1300+Math.random()*2600}}}catch(e){}}}
function m3Build(box){var st={version:8,sources:{sat:{type:"raster",tiles:["https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}"],tileSize:256,maxzoom:17},dem:{type:"raster-dem",tiles:["https://s3.amazonaws.com/elevation-tiles-prod/terrarium/{z}/{x}/{y}.png"],encoding:"terrarium",tileSize:256,maxzoom:13}},layers:[{id:"sat",type:"raster",source:"sat",paint:{"raster-saturation":-.15,"raster-contrast":-.05,"raster-brightness-max":.95}}]};
M3=new maplibregl.Map({container:box,style:st,center:[RM[1],RM[0]],zoom:12.2,pitch:62,bearing:340,maxPitch:80,attributionControl:false,cooperativeGestures:true,locale:{"CooperativeGesturesHandler.TouchPan":tr2("Usa due dita per muovere la mappa","Use two fingers to move the map"),"CooperativeGesturesHandler.MobileHelpText":tr2("Usa due dita per muovere la mappa","Use two fingers to move the map"),"CooperativeGesturesHandler.WindowsHelpText":tr2("Ctrl + scorri per zoomare","Ctrl + scroll to zoom"),"CooperativeGesturesHandler.MacHelpText":tr2("Cmd + scorri per zoomare","Cmd + scroll to zoom")}});
M3.on("load",function(){try{M3.setTerrain({source:"dem",exaggeration:1.1})}catch(e){}
var ex=function(id,src,k,op){m3Ex(M3,id,src,k,op)},E={type:"FeatureCollection",features:[]};
M3.addSource("cir",{type:"geojson",data:E});M3.addSource("pls",{type:"geojson",data:E});
ex("cur","cir","cur",.28);ex("rib","cir","rib",.95);ex("rwy","cir","rwy",.95);ex("pl","pls",null,1);m3Wl(M3);
M3.__ok=1;try{window.__m3ok=1}catch(e){}M3.on("move",m3PlaneSt);m3Apply();requestAnimationFrame(m3Frame)})}
function m3Upd(){if(!M3||!M3.__ok)return;var ow=document.getElementById("t-office"),box=document.getElementById("m3");if(!ow||!ow.classList.contains("on")||!box)return;var sz=box.offsetWidth+"x"+box.offsetHeight;if(sz!==M3.__sz){M3.__sz=sz;try{M3.resize()}catch(e){}}if(m3Key()!==M3.__key||m3Kind()!==M3.__kind)m3Apply();else{m3Wx();if(M3.__wx&&M3.__tsel!==TSEL)m3WxDraw()}}
function m3Off(){var w=document.querySelector(".cm-wrap"),b=document.getElementById("cm-3d");if(w)w.classList.remove("d3m");if(b)b.classList.remove("on");if(M3){try{M3.remove()}catch(e){}M3=null}M3K=[];["m3","m3p"].forEach(function(i){var d=document.getElementById(i);if(d)d.remove()})}
function m3Tog(auto){var w=document.querySelector(".cm-wrap"),b=document.getElementById("cm-3d");if(!w||!b)return;if(!auto){try{localStorage.setItem("m3",M3?"0":"1")}catch(e){}}if(M3){m3Off();return}
b.classList.add("on");b.textContent="3D…";
m3Load().then(function(){var d=document.createElement("div");d.id="m3";w.appendChild(d);w.classList.add("d3m");b.textContent="3D";m3Build(d)}).catch(function(){b.classList.remove("on");b.textContent=tr2("3D non disponibile","3D unavailable");setTimeout(function(){b.textContent="3D"},2500)})}
function m3Auto(){if(M3||M3A)return;var w=document.getElementById("t-office"),box=document.getElementById("cm-map");if(!w||!w.classList.contains("on")||!box||!box.offsetWidth)return;var pr=null;try{pr=localStorage.getItem("m3")}catch(e){}M3A=1;if(pr==="0")return;m3Tog(true)}

/* ===== Radar 3D ===== */
var R3=null,R3K=[],R3S="",R3T=0,R3E=0;
function r3Secs(){var out=[],F=ix>=nr,h=ix-nr,trf=F&&D.tr&&h>=FT.length;
function ring(p){var q=p.getLatLngs();return (q[0]&&q[0].lat!==undefined)?q:q[0]}
function add(p,t,key){if(!p||!(p.options.opacity>0))return;var r=ring(p);if(!r||r.length<3)return;out.push({r:r.map(function(x){return [x.lng,x.lat]}),col:p.options.color||"#888",fo:p.options.fillOpacity,t:t||"",key:key})}
Object.keys(D.zs||{}).forEach(function(k){var s=D.zs[k],t=null;if(!trf){var j=F?s.t.indexOf(FT[h]):0;if(j<0)j=Math.min(h,s.t.length-1);t=s.c[j]}add(ZW[k],t,"z"+k)});
Object.keys(D.sec||{}).forEach(function(k){var s=D.sec[k],t=null;if(!trf){var j=F?s.t.indexOf(FT[h]):0;if(j<0)j=Math.min(h,s.t.length-1);t=s.c[j]}add(SW[k],t,"s"+k)});
Object.keys(TWD||{}).forEach(function(k){var w=TWD[k],t="",hh=w.l&&w.l.options.icon&&w.l.options.icon.options.html||"",a=hh.indexOf("<span>"),b=hh.indexOf("</span>");if(a>=0&&b>a)t=hh.slice(a+6,b);add(w.w,t,"t"+k)});
return out}
function r3Ph(t){t=String(t||"");var o={};if(/TS|CB/.test(t)){o.cb=1;o.ts=1}else if(/TCU/.test(t)||/SH/.test(t))o.tcu=1;if(!o.cb&&!o.tcu&&/RA|DZ|SN|SG|GR/.test(t))o.ns=1;if(/FG/.test(t))o.fog=2;else if(/BR/.test(t))o.mist=1;if((o.ns||o.cb||o.tcu)&&/RA|SH|DZ/.test(t))o.rain=1;return o}
function r3Spr(){if(R3)m3SprSet(R3,(R3.__ech||[]).concat(R3.__sec||[]))}
function r3Gx(l,z){return (l+180)/360*Math.pow(2,z)}
function r3Gy(l,z){var r=l*Math.PI/180;return (1-Math.log(Math.tan(r)+1/Math.cos(r))/Math.PI)/2*Math.pow(2,z)}
function r3Clust(G,NR,NC,bm,bp,px){var E=[];var SN=[];for(var r0=0;r0<NR;r0++)for(var c0=0;c0<NC;c0++){if(!G[r0][c0]||G[r0][c0]<0)continue;var cb=G[r0][c0]===3,q=[[r0,c0]],cells=[],mx=0;G[r0][c0]=-G[r0][c0];
while(q.length){var p=q.pop();cells.push(p);mx=Math.max(mx,-G[p[0]][p[1]]);[[1,0],[-1,0],[0,1],[0,-1]].forEach(function(dd){var a=p[0]+dd[0],b=p[1]+dd[1];if(a<0||b<0||a>=NR||b>=NC)return;var g=G[a][b];if(g>0&&((g===3)===cb)){G[a][b]=-g;q.push([a,b])}})}
var ch={};cells.forEach(function(p){var ky=Math.floor(p[0]/4)+","+Math.floor(p[1]/4);(ch[ky]=ch[ky]||[]).push(p)});var big=null;
Object.keys(ch).forEach(function(ky){var cs=ch[ky];if(!big||cs.length>big.cs.length)big={cs:cs,ky:ky};});
Object.keys(ch).forEach(function(ky){var cs=ch[ky],a0=99999,a1=-1,b0=99999,b1=-1;cs.forEach(function(p){a0=Math.min(a0,p[0]);a1=Math.max(a1,p[0]);b0=Math.min(b0,p[1]);b1=Math.max(b1,p[1])});
var ce=px((b0+b1+1)/2*bp,(a0+a1+1)/2*bp),rnd=Math.floor(Math.abs(ce[0]*1000+ce[1]*777)),wd=Math.max(1.5,(b1-b0+1)*1.1)*bm,dp=Math.max(1,(a1-a0+1))*bm,lb=null;
if(big.ky===ky)lb=cb?tr2("Cumulonembo CB","Cumulonimbus CB"):(mx>=2?tr2("Nembostrato NS","Nimbostratus NS"):tr2("NS debole","Weak NS"));
var o=function(kk,w,h,a,al){var r={k:kk,ll:ce,w:w,h:h,a:a,al:al,v:rnd};if(lb&&kk!=="rain")r.lb=lb;return r};
if(cb){var st2=Math.max(1,Math.ceil(cs.length/6)),first=1;cs.forEach(function(p,ii){if(ii%st2)return;var cc=px((p[1]+.5)*bp,(p[0]+.5)*bp),o2=function(kk,w,h,a,al){var r={k:kk,ll:cc,w:w,h:h,a:a,al:al,v:rnd+ii};if(first&&lb&&kk!=="rain"){r.lb=lb;first=0}return r};E.push(o2("cb",bm*1.05,bm*.9,2200,1),o2("rain",bm*.6,2200,0,.5))})}else if(mx>=2){E.push(o("ns",wd,Math.max(bm*.9,dp*.5),4200,.9),o("rain",wd*.6,4200,0,.5))}else{E.push(o("ns",wd,Math.max(bm*.7,dp*.4),4800,.6),o("rain",wd*.4,4800,0,.35))}})}
return E}
function trField(j){var Nn=(D.cl&&D.cl.n)||25,SPn=(D.cl&&D.cl.sp)||100,cs=Math.cos(C[0]*Math.PI/180),f=new Float32Array(Nn*Nn),L2=[];
D.p.forEach(function(p,pi){var e=D.tr.pts[j][pi];if(!e||!e.c)return;var v=tv(e.c);if(v>0)L2.push({p:p,v:v})});
for(var y=0;y<Nn;y++)for(var x=0;x<Nn;x++){var la=C[0]+(y/(Nn-1)*2-1)*SPn/60,lo=C[1]+(x/(Nn-1)*2-1)*SPn/(60*cs),sm=0,mx=0;
L2.forEach(function(o){var dy=(la-o.p.lat)*60,dx=(lo-o.p.lon)*60*cs,dl=(o.p.lat-C[0])*60,dn=(o.p.lon-C[1])*60*cs,sg=7+.16*Math.hypot(dl,dn),w=Math.exp(-(dx*dx+dy*dy)/(2*sg*sg));sm+=o.v*w;if(o.v>mx)mx=o.v});f[y*Nn+x]=Math.min(sm,mx)}
return {f:f,N:Nn}}
function r3Fld(){var F=ix>=nr,h=ix-nr;if(!F||!D.cl)return null;if(h<FT.length){var ng=ncGet(h,SUB);if(ng)return {f:ng.f,N:ng.G};var M=mdAt(h,SUB);return M?{f:M,N:D.cl.n}:null}
if(!(D.tr&&D.tr.pts&&D.tr.pts[h-FT.length]))return null;return trField(h-FT.length)}
function r3EchoF(){var fl=r3Fld();if(!fl||!R3)return;var N=fl.N,SPn=D.cl.sp||100,cs=Math.cos(C[0]*Math.PI/180),st=Math.max(1,Math.round(N/26)),NR=Math.ceil(N/st),G=[],r,c,a,b;
for(r=0;r<NR;r++){G.push([]);for(c=0;c<NR;c++){var m=0;for(a=0;a<st;a++)for(b=0;b<st;b++){var y=r*st+a,x=c*st+b;if(y<N&&x<N){var v=fl.f[y*N+x];if(v>m)m=v}}G[r].push(m>=5?3:m>=1.2?2:m>=.3?1:0)}}
var bm=Math.max(8000,SPn*2*1852/(N-1)*st),px=function(x,y){var ix2=x*st-.5,iy=y*st-.5;return [C[1]+(ix2/(N-1)*2-1)*SPn/(60*cs),C[0]+(iy/(N-1)*2-1)*SPn/60]};
R3.__ech=r3Clust(G,NR,NR,bm,1,px).slice(0,150)}
function r3Echo(i){var url=rad[i]&&rad[i]._url;if(!url||!R3)return;var tk=++R3E,c=R3.getCenter(),z=R3.getZoom(),bx=document.getElementById("m3r"),dp=360/(512*Math.pow(2,z)),hw=dp*(bx?bx.offsetWidth:400)/2*1.4,hl=dp*Math.cos(c.lat*Math.PI/180)*(bx?bx.offsetHeight:600)/2*1.9,la0=c.lat-hl,la1=c.lat+hl,lo0=c.lng-hw,lo1=c.lng+hw,Z=7,X0,X1,Y0,Y1;
for(;Z>=3;Z--){X0=Math.floor(r3Gx(lo0,Z));X1=Math.floor(r3Gx(lo1,Z));Y0=Math.floor(r3Gy(la1,Z));Y1=Math.floor(r3Gy(la0,Z));if((X1-X0+1)*(Y1-Y0+1)<=12)break}
var W=(X1-X0+1)*256,H=(Y1-Y0+1)*256,cv=document.createElement("canvas");cv.width=W;cv.height=H;var cx=cv.getContext("2d"),n=0,tot=(X1-X0+1)*(Y1-Y0+1),bad=0,base=url.split("/256/")[0]+"/256/";
function fin(){if(++n<tot)return;if(tk!==R3E||!R3||bad>=tot)return;var d;try{d=cx.getImageData(0,0,W,H).data}catch(e){return}
var N=Math.pow(2,Z)*256,mpp=40075016*Math.cos(c.lat*Math.PI/180)/N,bm=Math.max(6000,Math.min(30000,hl*2*111320/6)),bp=Math.max(4,Math.round(bm/mpp)),E=[],LB={},px=function(x,y){var xx=X0*256+x,yy=Y0*256+y;return [xx/N*360-180,Math.atan(Math.sinh(Math.PI*(1-2*yy/N)))*180/Math.PI]};
var NR=Math.ceil(H/bp),NC=Math.ceil(W/bp),G=[];
for(var gy=0;gy<NR;gy++){G.push([]);for(var gx=0;gx<NC;gx++){var m=-99,nn=0,t=0;for(var yy=gy*bp;yy<Math.min(H,gy*bp+bp);yy+=2)for(var xx=gx*bp;xx<Math.min(W,gx*bp+bp);xx+=2){t++;var k=(yy*W+xx)*4;if(d[k+3]>=200){var v=window.__ubDbz(d[k],d[k+1],d[k+2]);if(v>=14){nn++;if(v>m)m=v}}}
G[gy].push(!t||nn/t<.12?0:(m>=40?3:(m>=25?2:1)))}}
E=r3Clust(G,NR,NC,bm,bp,px);R3.__ech=E.slice(0,150);r3Spr();try{R3.getSource("ec").setData({type:"FeatureCollection",features:[]})}catch(e){}}
for(var X=X0;X<=X1;X++)for(var Y=Y0;Y<=Y1;Y++)(function(X,Y){var im=new Image();im.crossOrigin="anonymous";im.onload=function(){cx.drawImage(im,(X-X0)*256,(Y-Y0)*256);fin()};im.onerror=function(){bad++;fin()};im.src=base+Z+"/"+X+"/"+Y+"/2/1_1.png"})(X,Y)}
function r3Sig(){var sc=r3Secs(),T=Math.floor(wnIdx()/3600);return ix+"|"+SUB+"|"+(NC.ok?1:0)+"|"+($("cr").checked?1:0)+"|"+T+"|"+(window.__ISV||0)+"|"+(R3?Math.round(R3.getZoom()):0)+"|"+sc.map(function(x){return x.key+x.col+x.t+x.fo}).join(";")}
var IH0=6000,IHK=200;
function isCol(p){var t=Math.max(-1,Math.min(1,(p-1013)/18)),a=t<0?[44,100,214]:[236,110,34],b=[236,240,248],u=Math.abs(t),c=[0,1,2].map(function(k){return Math.round(b[k]+(a[k]-b[k])*u)});return "rgb("+c.join(",")+")"}
function isHt(p){return Math.max(300,IH0+(p-1013)*IHK)}
function r3Lbl(ll,h,txt,cls){var e=document.createElement("div");e.className="r3il";var sp=document.createElement("span");sp.className=cls||"isb-l";sp.textContent=txt;e.appendChild(sp);var mk=new maplibregl.Marker({element:e,anchor:"center"}).setLngLat(ll).addTo(R3);R3K.push(mk);(R3.__il=R3.__il||[]).push({el:sp,h:h,lat:ll[1],mk:mk});return sp}
function r3IlPos(){if(!R3||!R3.__il)return;var z=R3.getZoom(),sp=Math.sin(R3.getPitch()*Math.PI/180),on=R3.__pon!==false;R3.__il.forEach(function(x){if(x.alt){x.el.style.display="";}else{x.el.style.display=on?"":"none"}var mpp=40075016*Math.cos(x.lat*Math.PI/180)/(512*Math.pow(2,z));x.el.style.position="absolute";x.el.style.transform="translate(-50%,-50%)";x.el.style.top=(-x.h/mpp*sp)+"px";x.el.style.whiteSpace="nowrap"})}
function r3Isb(){var f=[],pl=[],pg=[],sf=[],z=R3.getZoom(),mpp=156543*Math.cos(C[0]*Math.PI/180)/Math.pow(2,z),w=Math.max(100,1.1*mpp),th=Math.max(100,1.6*mpp),kx=111320*Math.cos(C[0]*Math.PI/180),ky=111320;
R3.__il=(R3.__il||[]).filter(function(x){return x.alt});
var g=window.__ISG;if(g&&(window.__ISC||[]).length){var M=g.M,M2=64,G=g.G,Hs=function(i,j){i=Math.max(0,Math.min(M-1,i));j=Math.max(0,Math.min(M-1,j));return G[i*M+j]},val=function(fi,fj){var i0=Math.min(M-2,Math.floor(fi)),j0=Math.min(M-2,Math.floor(fj)),ti=fi-i0,tj=fj-j0;return (Hs(i0,j0)*(1-tj)+Hs(i0,j0+1)*tj)*(1-ti)+(Hs(i0+1,j0)*(1-tj)+Hs(i0+1,j0+1)*tj)*ti};
var la2=function(i){return g.c[0]+g.la*(1-2*i/M2)},lo2=function(j){return g.c[1]-g.lo+2*g.lo*j/M2};
for(var i=0;i<M2;i++)for(var j=0;j<M2;j++){var pv=val((i+.5)*(M-1)/M2,(j+.5)*(M-1)/M2),h=isHt(pv);sf.push({type:"Feature",properties:{b:Math.max(0,h-260),t:h,c:isCol(pv)},geometry:{type:"Polygon",coordinates:[[[lo2(j),la2(i)],[lo2(j+1),la2(i)],[lo2(j+1),la2(i+1)],[lo2(j),la2(i+1)],[lo2(j),la2(i)]]]}})}
pg.push({type:"Feature",properties:{b:IH0-20,t:IH0,c:"#ffffff"},geometry:{type:"Polygon",coordinates:[[[g.c[1]-g.lo,g.c[0]-g.la],[g.c[1]+g.lo,g.c[0]-g.la],[g.c[1]+g.lo,g.c[0]+g.la],[g.c[1]-g.lo,g.c[0]+g.la],[g.c[1]-g.lo,g.c[0]-g.la]]]}})}
(window.__ISC||[]).forEach(function(o){var h=isHt(o.lv),c="#ffffff",n=o.segs.length;
o.segs.forEach(function(sg){var a=sg[0],b=sg[1],dx=(b[1]-a[1])*kx,dy=(b[0]-a[0])*ky,L2=Math.hypot(dx,dy);if(L2<1)return;var nx=-dy/L2*w/kx,ny=dx/L2*w/ky;
f.push({type:"Feature",properties:{b:h,t:h+th,c:c},geometry:{type:"Polygon",coordinates:[[[a[1]+nx,a[0]+ny],[b[1]+nx,b[0]+ny],[b[1]-nx,b[0]-ny],[a[1]-nx,a[0]-ny],[a[1]+nx,a[0]+ny]]]}})});
var np=n>14?3:1;for(var k=0;k<np;k++){var sg2=o.segs[Math.floor(n*(k+.5)/np)];if(!sg2)continue;var q=[(sg2[0][0]+sg2[1][0])/2,(sg2[0][1]+sg2[1][1])/2];r3Lbl([q[1],q[0]],h+th+250,o.lv+" hPa");var pw=w*1.3/kx,ph2=w*1.3/ky;pl.push({type:"Feature",properties:{b:0,t:h,c:"#ffffff"},geometry:{type:"Polygon",coordinates:[[[q[1]-pw,q[0]-ph2],[q[1]+pw,q[0]-ph2],[q[1]+pw,q[0]+ph2],[q[1]-pw,q[0]+ph2],[q[1]-pw,q[0]-ph2]]]}})}});
try{R3.getSource("ips").setData({type:"FeatureCollection",features:sf});R3.getSource("isb").setData({type:"FeatureCollection",features:f});R3.getSource("isp").setData({type:"FeatureCollection",features:pl});R3.getSource("ipl").setData({type:"FeatureCollection",features:pg})}catch(e){}
r3IlPos();r3PrUp()}
function r3PrUp(){if(!R3||!R3.__ok)return;var v=R3.__pon===false?"none":"visible";["xips","xisb","xisp","xipl"].forEach(function(k){try{R3.setLayoutProperty(k,"visibility",v)}catch(e){}})}
function r3Alt(){if(!R3||!R3.__ok)return;var fl=R3.__fl||0,m=fl*100*.3048,E={type:"FeatureCollection",features:[]},ro=document.getElementById("r3ro");R3.__il=(R3.__il||[]).filter(function(x){if(x.alt){x.mk.remove();return false}return true});
if(fl>0){var d=WN&&WN.dom&&WN.dom.it,la=d&&d.la?d.la*1.6:2,lo=d&&d.lo?d.lo*1.6:2.8;E.features.push({type:"Feature",properties:{b:Math.max(0,m-40),t:m,c:"#35e0ff"},geometry:{type:"Polygon",coordinates:[[[C[1]-lo,C[0]-la],[C[1]+lo,C[0]-la],[C[1]+lo,C[0]+la],[C[1]-lo,C[0]+la],[C[1]-lo,C[0]-la]]]}});
var sp=r3Lbl([C[1]-lo*.9,C[0]-la*.9],m,"FL"+(fl<100?"0":"")+fl+" · "+(m/1000).toFixed(1)+" km","r3al");R3.__il[R3.__il.length-1].alt=1}
try{R3.getSource("alt").setData(E)}catch(e){}r3IlPos();
if(ro){if(fl<=0){ro.textContent=tr2("Quota: spenta","Level: off")}else{var up=0,at=0,lo2=0;(R3.__ech||[]).concat(R3.__sec||[]).forEach(function(o){if(o.k==="rain")return;var b=o.a||0,t=b+(o.h||0);if(b>=m)up++;else if(t<m)lo2++;else at++});ro.textContent="FL"+(fl<100?"0":"")+fl+" ("+(m/1000).toFixed(1)+" km): "+tr2("nubi più alte ","clouds above ")+up+" · "+tr2("che la attraversano ","crossing it ")+at+" · "+tr2("più basse ","below ")+lo2}}}
function r3Panel(box){var d=document.createElement("div");d.id="r3p";d.innerHTML='<label><input type="checkbox" id="r3pc" checked> '+tr2("Pressione (rilievo)","Pressure (relief)")+'</label><div class="r3r"><span>'+tr2("Quota","Level")+'</span><input type="range" id="r3pf" min="0" max="450" step="10" value="0"></div><div id="r3ro" class="mut">'+tr2("Quota: spenta","Level: off")+'</div><div class="mut r3n">'+tr2("Pressione: 1013 hPa = 6 km, ±200 m per hPa (scala esagerata). Quota: piano a livello di volo.","Pressure: 1013 hPa = 6 km, ±200 m per hPa (exaggerated). Level: flight-level plane.")+'</div>';
["pointerdown","mousedown","touchstart","wheel","dblclick"].forEach(function(n){d.addEventListener(n,function(e){e.stopPropagation()},{passive:true})});box.appendChild(d);
$("r3pc").onchange=function(){R3.__pon=this.checked;r3PrUp();r3IlPos()};$("r3pf").oninput=function(){R3.__fl=+this.value;r3Alt()}}
function r3Draw(){if(!R3||!R3.__ok)return;var sc=r3Secs(),F=ix>=nr,fill=[],W=[],tsC=[],i,ph={type:"FeatureCollection",features:[]};
R3K.forEach(function(m){m.remove()});R3K=[];
if(R3.getLayer("rdr"))R3.removeLayer("rdr");if(R3.getSource("rdr"))R3.removeSource("rdr");
var on=!F&&$("cr").checked&&rad[ix]&&rad[ix]._url;
if(on){R3.addSource("rdr",{type:"raster",tiles:[rad[ix]._url],tileSize:256,maxzoom:7});R3.addLayer({id:"rdr",type:"raster",source:"rdr",paint:{"raster-opacity":.6}},"zfill");r3Echo(ix)}else{R3.__ech=[];try{R3.getSource("ec").setData({type:"FeatureCollection",features:[]})}catch(e){}if(F){try{r3EchoF()}catch(e){}}}
sc.forEach(function(x,si){var q=x.r.slice();if(q[0][0]!==q[q.length-1][0]||q[0][1]!==q[q.length-1][1])q.push(q[0]);fill.push({type:"Feature",properties:{c:x.col,o:x.fo>.05?.3:.1},geometry:{type:"Polygon",coordinates:[q]}});
var o=r3Ph(x.t);if(!(o.cb||o.tcu||o.ns||o.fog||o.mist))return;var lo=1e9,la=1e9,hi=-1e9,ha=-1e9,sx=0,sy=0;q.forEach(function(p){lo=Math.min(lo,p[0]);hi=Math.max(hi,p[0]);la=Math.min(la,p[1]);ha=Math.max(ha,p[1]);sx+=p[0];sy+=p[1]});
var c=[sx/q.length,sy/q.length],w=(hi-lo)*111320*Math.cos(c[1]*Math.PI/180),hh=(ha-la)*111320,r=Math.min(60000,.3*Math.min(w,hh));M3S=Math.max(1.5,Math.min(5,r/4000));m3WxF(ph.features,o,c,r,0,11+si*7,tsC);M3S=1;
var p0=x.t?x.t.replace(/[^A-Za-z+-]/g,""):"";});
R3.getSource("zf").setData({type:"FeatureCollection",features:fill});R3.__sec=ph.features;r3Spr();try{r3Alt()}catch(e){}R3.__ts=tsC;R3.__on=0;m3BoltClr(R3);
var T=wnIdx(),sg=[];(D.sg||[]).forEach(function(g){if(!(g.f<=T&&T<=g.to)||!g.co||g.co.length<3)return;var q=g.co.map(function(p){return [p[1],p[0]]});q.push(q[0]);var col=g.k==="SIGMET"?"#e8302a":"#2f6fd0";sg.push({type:"Feature",properties:{c:col},geometry:{type:"Polygon",coordinates:[q]}});
var e=document.createElement("div");e.className="sg-l "+(g.k==="SIGMET"?"sig":"air");e.textContent=g.k+" "+g.hz+" "+g.q;var mx=-90,mn=0;g.co.forEach(function(p){mx=Math.max(mx,p[0]);mn+=p[1]});R3K.push(new maplibregl.Marker({element:e}).setLngLat([mn/g.co.length,mx]).addTo(R3))});
R3.getSource("sgs").setData({type:"FeatureCollection",features:sg});try{r3Isb()}catch(e){}
var e2=document.createElement("div");e2.className="cl";e2.textContent="LIRU";R3K.push(new maplibregl.Marker({element:e2}).setLngLat([C[1],C[0]]).addTo(R3));
R3S=r3Sig()}
function r3Build(box){var c=map.getCenter();R3=new maplibregl.Map({container:box,style:{version:8,sources:{sat:{type:"raster",tiles:["https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}"],tileSize:256,maxzoom:10},dem:{type:"raster-dem",tiles:["https://s3.amazonaws.com/elevation-tiles-prod/terrarium/{z}/{x}/{y}.png"],encoding:"terrarium",tileSize:256,maxzoom:13}},layers:[{id:"sat",type:"raster",source:"sat",paint:{"raster-saturation":-.2,"raster-contrast":-.1,"raster-brightness-max":.92}}]},center:[c.lng,c.lat],zoom:Math.max(3,map.getZoom()-1),pitch:55,bearing:0,maxPitch:80,attributionControl:false});
R3.on("load",function(){try{R3.setTerrain({source:"dem",exaggeration:1.1})}catch(e){}
var E={type:"FeatureCollection",features:[]};R3.addSource("zf",{type:"geojson",data:E});R3.addSource("ec",{type:"geojson",data:E});R3.addSource("sgs",{type:"geojson",data:E});R3.addSource("isb",{type:"geojson",data:E});R3.addSource("ips",{type:"geojson",data:E});R3.addSource("alt",{type:"geojson",data:E});R3.addSource("isp",{type:"geojson",data:E});R3.addSource("ipl",{type:"geojson",data:E});
R3.addLayer({id:"zfill",type:"fill",source:"zf",paint:{"fill-color":["get","c"],"fill-opacity":["get","o"]}});R3.addLayer({id:"zline",type:"line",source:"zf",paint:{"line-color":["get","c"],"line-width":2}});
R3.addLayer({id:"sgf",type:"fill",source:"sgs",paint:{"fill-color":["get","c"],"fill-opacity":.18}});R3.addLayer({id:"sgl",type:"line",source:"sgs",paint:{"line-color":["get","c"],"line-width":2,"line-dasharray":[3,2]}});
["ips:.5","ipl:.14","isp:.35","isb:.95","alt:.28"].forEach(function(q){var k=q.split(":");R3.addLayer({id:"x"+k[0],type:"fill-extrusion",source:k[0],paint:{"fill-extrusion-color":["get","c"],"fill-extrusion-base":["get","b"],"fill-extrusion-height":["get","t"],"fill-extrusion-opacity":+k[1]}})});
m3Ex(R3,"ec","ec",null,.72);R3.__ok=1;R3.on("move",r3IlPos);r3Draw();requestAnimationFrame(r3Frame)})}
function r3Frame(ts){if(!R3||!R3.__ok)return;requestAnimationFrame(r3Frame);var tb=document.getElementById("t-map");if(!tb||!tb.classList.contains("on"))return;if(ts-R3T<60)return;R3T=ts;if(!R3.__ts||!R3.__ts.length)return;var na=document.body.classList.contains("noanim");
try{if(na){if(!R3.__on){m3Bolt(R3,R3.__ts,4);R3.__on=1}}else{if(R3.__fn==null)R3.__fn=ts+600;if(!R3.__on&&ts>=R3.__fn){m3Bolt(R3,R3.__ts,4);R3.__on=1;R3.__fe=ts+200}else if(R3.__on&&ts>=R3.__fe){m3BoltClr(R3);R3.__on=0;R3.__fn=ts+1000+Math.random()*2200}}}catch(e){}}
function r3Off(){var b=document.querySelector(".r3b a");if(b)b.textContent="3D";if(R3){try{R3.remove()}catch(e){}R3=null}R3K=[];var d=document.getElementById("m3r");if(d)d.remove()}
function r3Tog(){if(R3||document.getElementById("m3r")){r3Off();return}var b=document.querySelector(".r3b a");b.textContent="3D…";
m3Load().then(function(){var d=document.createElement("div");d.id="m3r";map.getContainer().appendChild(d);b.textContent="2D";r3Build(d);r3Panel(d)}).catch(function(){b.textContent=tr2("3D non disponibile","3D unavailable");setTimeout(function(){b.textContent="3D"},2500)})}
(function(){var C0=L.control({position:"bottomleft"});C0.onAdd=function(){var d=L.DomUtil.create("div","leaflet-bar r3b"),a=L.DomUtil.create("a","",d);a.href="#";a.textContent="3D";a.title="Radar 3D";L.DomEvent.disableClickPropagation(d);a.onclick=function(e){e.preventDefault();r3Tog()};return d};if(window.R3_ON)C0.addTo(map)})();
setInterval(function(){if(!R3||!R3.__ok)return;var tb=document.getElementById("t-map"),bx=document.getElementById("m3r");if(!tb||!tb.classList.contains("on")||!bx)return;var sz=bx.offsetWidth+"x"+bx.offsetHeight;if(sz!==R3.__sz){R3.__sz=sz;try{R3.resize()}catch(e){}}var sg=r3Sig();if(sg!==R3S)r3Draw()},500);

window.__rwUse=function(n){RWU=n;rwHi()};
function rwHi(){if(!RWM||(CMK&&CMK!=="tg"))return;if(RWH){RWM.removeLayer(RWH);RWH=null}var u=RWU==null?null:String(RWU).replace(/[^0-9]/g,""),a=TH16,b=TH34;RWH=L.layerGroup().addTo(RWM);
L.polyline([a,b],{color:"#ffd54f",weight:u?18:10,opacity:u?.45:.25,lineCap:"butt",interactive:false}).addTo(RWH);L.polyline([a,b],{color:u?"#fff176":"#ddd",weight:u?7:4,opacity:1,lineCap:"butt",interactive:false}).addTo(RWH);
[["16",a],["34",b]].forEach(function(q){var on=u===q[0];L.marker(q[1],{interactive:false,icon:L.divIcon({className:"",iconSize:[0,0],html:'<div class="rw-n'+(on?" on":"")+'">'+q[0]+(on?" ★":"")+'</div>'})}).addTo(RWH)});
if(u){var th=u==="16"?a:b,lp=[RM[0]+.017,RM[1]+.024];L.polyline([th,lp],{color:"#e53935",weight:3,opacity:.95,interactive:false}).addTo(RWH);L.marker(lp,{interactive:false,icon:L.divIcon({className:"",iconSize:[0,0],html:'<div class="rw-big">'+u+'</div>'})}).addTo(RWH)}
var lb=document.getElementById("cm-use");if(lb)lb.textContent=u?(tr2("Pista in uso: ","Runway in use: ")+u):tr2("Pista in uso: vento calmo/variabile","Runway in use: calm/variable wind")}
function rwMiniInit(){var w=document.getElementById("t-office"),box=document.getElementById("cm-map");if(RWM||!w||!w.classList.contains("on")||!box||!box.offsetWidth)return;
RWM=L.map(box,{zoomControl:false,attributionControl:false,zoomSnap:.5,scrollWheelZoom:false}).setView(RM,12.5);
L.tileLayer("https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",{maxZoom:18}).addTo(RWM);
RWG=L.layerGroup().addTo(RWM);circuit(340,1,"#ffd54f",0,"RWY 34 · LH",RWG,RM);circuit(160,-1,"#4dd0e1",.12,"RWY 16 · RH",RWG,RM);rwHi();
fetch("https://api.rainviewer.com/public/weather-maps.json").then(function(r){return r.json()}).then(function(j){var pa=(j.radar&&j.radar.past)||[],p=pa[pa.length-1];if(!p||!RWM)return;L.tileLayer((j.host||"https://tilecache.rainviewer.com")+p.path+"/256/{z}/{x}/{y}/2/1_1.png",{opacity:.75,maxNativeZoom:7,maxZoom:18}).addTo(RWM)}).catch(function(){})}
setInterval(function(){if(!RWM)rwMiniInit();else{try{cmSync()}catch(e){}try{m3Auto();m3Upd()}catch(e){}var w=document.getElementById("t-office");if(w&&w.classList.contains("on"))RWM.invalidateSize()}},1200);
function vIdx(){for(var k=0;k<VF.length;k++)if(VF[k].i===ix&&VF[k].sub===SUB)return k;return 0}
function step(){if(!run)return;if(RVN!==fr.length)rvBuild();var n=(vIdx()+1)%VF.length,v=VF[n];show(v.i,v.sub);tm=setTimeout(step,n==VF.length-1?2500:({1:v.f?700:1500,2:v.f?450:900,3:v.f?250:450})[$("cv").value])}
function go(){nr=fr.length;addF();$("sl").max=Math.max(fr.length-1,0);ix=Math.max(nr-1,0);mkSat();run=false;$("pl").textContent="▶";show(ix);setTimeout(function(){try{ncRun()}catch(e){}},600);try{setTimeout(mapRestore,50)}catch(e){}}
/* striscia oraria: rischio VFR dell'aeroporto in vista, ora per ora */
var MSK="",MSB=0;
function stripRun(){var ap=($("ap")&&$("ap").value)||"",a=null,nm="LIRU";if(ap==="IT")return;if(ap&&D.ap&&D.ap[ap]){a=D.ap[ap];nm=ap}else a={lat:C[0],lon:C[1]};
var nowK=new Date().toISOString().slice(0,13)+":00",sig=nm+"|"+nowK;if(sig===MSK||MSB)return;MSB=1;
function rq(m){return fetch("https://api.open-meteo.com/v1/forecast?latitude="+a.lat+"&longitude="+a.lon+"&hourly="+NVARS+"&models="+m+"&wind_speed_unit=kn&timezone=UTC&forecast_hours=12").then(function(r){if(!r.ok)throw new Error("HTTP "+r.status);return r.json()})}
rq(D.br.best||"icon_eu").catch(function(){return rq("icon_eu")}).then(function(d){MSB=0;var h=d.hourly,st=h.time.indexOf(nowK);if(st<0)st=0;var n=Math.min(6,h.time.length-st),row=vfrRow("nav",[h],st,n),o='<div class="ms-h"><b>'+esc(nm)+'</b> <span>'+tr2("rischio VFR · prossime ore","VFR risk · next hours")+'</span></div><div class="cb-grid">';
for(var i=0;i<n;i++)o+='<span class="cb-t">'+h.time[st+i].slice(11,16)+'Z</span>';o+='</div><div class="cb-grid">';
for(var i=0;i<n;i++){var x=row[i];o+='<span class="cb-c c'+[0,1,2,3][x.l]+'" title="'+esc(tr2(x.w[0],x.w[1]))+'">'+(x.l?esc(tr2(x.s[0],x.s[1])):"OK")+'</span>'}
$("mstrip").innerHTML=o+'</div>';MSK=sig}).catch(function(){MSB=0;MSK="";$("mstrip").innerHTML=""})}
function esc(t){return String(t).replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/"/g,"&quot;")}

/* ===== Ufficio meteo dell'aeroporto: METAR/TAF, rischio VFR, settori e circuiti ===== */
var AWC=null,AWM=null,AWG=null,AWD=null,AWJ=0,AWMODE="sec",AWS=0,AWQ=0;
function awRw(c){return (D.rw&&D.rw[c])||[]}
function awWind(m){var r=/ (VRB|[0-9]{3})([0-9]{2,3})(G[0-9]{2,3})?KT/.exec(" "+(m||""));if(!r||r[1]==="VRB")return null;return {d:+r[1],s:+r[2]}}
function awUse(c){var R=awRw(c)[0],w=awWind(awMet(c).m);if(!R||!w||w.s<3)return null;var ca=w.s*Math.cos((w.d-R[2])*Math.PI/180),cb=w.s*Math.cos((w.d-R[3])*Math.PI/180);return ca>=cb?R[0]:R[1]}
function apPop(code,ll){if(NSEL||BRK){pickAp(code);return}var mt=awMet(code),m=mt.m,t=mt.t,nl=String.fromCharCode(10,10),fk=(mt.fm||mt.ft)?'<div class="s" style="color:#b00d26;font-weight:800">⚠ '+tr2("METAR/TAF FITTIZI (dato ufficiale assente)","FICTITIOUS METAR/TAF (no official data)")+'</div>':"";
var h='<div class="awpu"><b>'+code+'</b>'+fk+'<pre class="taf">'+esc(m)+(t?nl+esc(t):"")+'</pre>'+(code!=="LIRU"?'<div class="awpb"><button type="button" data-a="aw">🏢 '+tr2("Apri Ufficio meteo","Open Weather office")+'</button></div>':"")+(code==="LIRU"?'<div class="prh" style="margin-top:8px"><b>Training</b></div><div class="s">'+tr2("Area del circuito di traffico di LIRU (~2,5 NM): touch and go.","LIRU traffic circuit area (~2.5 NM): touch and go.")+'</div><div class="pbac"><button type="button" class="pbtn" data-act="tg" data-id="">'+tr2("Apri briefing Touch and go","Open Touch and go briefing")+'</button></div>':"")+'</div>';
var pp=L.popup({maxWidth:310,minWidth:230,className:"awpop",autoPanPaddingTopLeft:[10,140],autoPanPaddingBottomRight:[10,120]}).setLatLng(ll).setContent(h).openOn(map);var pe=pp.getElement(),ab=pe&&pe.querySelector('[data-a="aw"]');if(ab)ab.onclick=function(){map.closePopup();awOpen(code)}}
function awOpen(code){AWTAB=true;AWOB=null;AWC=code;AWMODE="sec";AWD=null;AWJ=0;AWH=null;SKYB=null;AW3Z="c";AWSEL=null;document.querySelectorAll(".aw-modes button").forEach(function(b){b.classList.toggle("on",b.dataset.m==="sec")});
if(window.__openTab)window.__openTab("aw");var h=$("aw-h");if(h)h.textContent=tr2("Ufficio meteo","Weather office")+" · "+code;var sb=$("aw-sub"),a=D.ap[code]||{};if(sb)sb.textContent=code+" · "+a.lat.toFixed(3)+", "+a.lon.toFixed(3);
var mt=$("aw-met"),st=document.querySelector('.stw[data-ap="'+code+'"]');var mm=awMet(code);if(mt){mt.innerHTML=((mm.fm||mm.ft)?'<div class="s" style="color:#b00d26;font-weight:800">⚠ '+tr2("METAR/TAF FITTIZI (dato ufficiale assente): solo dimostrativi","FICTITIOUS METAR/TAF (no official data): for demonstration only")+'</div>':"")+'<pre class="taf">'+esc(mm.m)+'</pre><div class="s">'+tr2("Dati completi, rischio VFR e TAF: scheda Briefing.","Full data, VFR risk and TAF: Briefing tab.")+'</div>'}
awStrip(code);awRadInit();setTimeout(function(){awMapInit();awRadApply();awLoad(code)},120)}
function awMapInit(){if(!AWM){var bx=$("aw-map");if(!bx)return;AWM=L.map(bx,{zoomControl:false,attributionControl:false,zoomSnap:.5,scrollWheelZoom:false});L.tileLayer("https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",{maxZoom:18}).addTo(AWM);AWG=L.layerGroup().addTo(AWM)}AWM.invalidateSize()}
function awLoad(code){var my=++AWQ,a=D.ap[code]||{lat:C[0],lon:C[1]};$("aw2-pill").textContent=tr2("Calcolo dei settori…","Computing sectors…");awDraw();
var pr;if(code==="LIRU"&&D.sec){var k0=Object.keys(D.sec)[0],sc={};Object.keys(D.sec).forEach(function(k){sc[k]=D.sec[k].c});pr=Promise.resolve({t:D.sec[k0].t,sec:sc})}else pr=apFetch(a);
pr.then(function(an){if(my!==AWQ)return;AWD=an;var nk=new Date().toISOString().slice(0,13)+":00",j=an.t.indexOf(nk);AWJ=j<0?0:j;awHrs();awDraw()}).catch(function(e){try{console.log("AWERR "+String(e&&e.stack).split(String.fromCharCode(10)).join(" | "))}catch(x){}if(my===AWQ)$("aw-pill").textContent=tr2("Settori non disponibili: ","Sectors not available: ")+(e&&e.message||e)})}
function awWorst(j){var w=-1,t="";if(!AWD)return {l:-1,t:""};Object.keys(D.sb).forEach(function(k){var c=AWD.sec[k]&&AWD.sec[k][j];if(c){var q=cls(c);if(q>w){w=q;t=c}}});return {l:w,t:t}}
function awHrs(){var bx=$("aw-hrs");if(!bx||!AWD)return;var j0=AWJ,h="";for(var j=j0;j<Math.min(AWD.t.length,j0+12);j++){var w=awWorst(j);h+='<button type="button" class="awh'+(j===AWJ?" on":"")+'" data-j="'+j+'" style="border-color:'+(w.l>=0?SC[w.l]:"#888")+'">'+AWD.t[j].slice(11,13)+'Z</button>'}bx.innerHTML=h;bx.querySelectorAll(".awh").forEach(function(b){b.onclick=function(){AWJ=+b.dataset.j;awHrs();awDraw()}})}
function awDraw(){if(!AWM||!AWC)return;var m3=AWMODE==="d3",sk=AWMODE==="sky",sh=function(i,v){var e=$(i);if(e)e.style.display=v};sh("aw-3d",m3?"block":"none");sh("aw2-sky",sk?"block":"none");sh("aw-z",m3?"flex":"none");sh("aw2-skyc",sk?"flex":"none");sh("aw-rb",sk?"none":"block");sh("aw-secs",AWMODE==="cir"?"none":"flex");sh("aw-sd",AWMODE==="cir"?"none":"block");try{awSecs()}catch(e){}$("aw-map").style.visibility=(m3||sk)?"hidden":"visible";
if(m3){var u3=$("aw-use");if(u3)u3.textContent=tr2("Fasce colorate = settori a 25 NM (colore dell'ora scelta); nastri = circuiti; ★ pista in uso","Coloured slabs = sectors at 25 NM (chosen hour); ribbons = circuits; ★ runway in use");aw3Draw();return}
if(sk){awSky();return}
AWG.clearLayers();var a=D.ap[AWC]||{lat:C[0],lon:C[1]},ll=[a.lat,a.lon],pill=$("aw2-pill"),use=$("aw-use");
if(AWMODE==="sec"){[12,25,50].forEach(function(r){L.circle(ll,{radius:r*1852,color:"#4da3ff",weight:1.4,dashArray:"5 5",fill:false,interactive:false}).addTo(AWG);L.marker([a.lat+r/60,a.lon],{interactive:false,icon:L.divIcon({className:"rl",iconSize:[0,0],html:"<div>"+r+" NM</div>"})}).addTo(AWG)});
Object.keys(D.sb).forEach(function(k){var bb=D.sb[k],poly=[ll];for(var i=0;i<11;i++)poly.push(destp(a.lat,a.lon,bb-22.5+4.5*i,50));var t=AWD&&AWD.sec[k]?(AWD.sec[k][AWJ]||null):null,c=t?cls(t):null,on=!AWSEL||AWSEL.indexOf(k)>=0;
L.polygon(poly,{color:c==null?"#4da3ff":SC[c],weight:on?(c==null?1:2):.5,opacity:on?(c==null?.5:.9):.25,fillColor:c==null?"#888":SC[c],fillOpacity:on&&c!=null?.34:0,interactive:true}).on("click",function(){awSecPop(k)}).addTo(AWG);if(on)L.marker(destp(a.lat,a.lon,bb,33),{interactive:false,icon:pillIcon(k,c,t||"")}).addTo(AWG)});
AWM.fitBounds(L.latLng(ll).toBounds(190000),{animate:false});if(use)use.textContent="";var w=awWorst(AWJ);if(pill)pill.innerHTML='<span class="awd" style="background:'+(w.l>=0?SC[w.l]:"#888")+'"></span> '+(w.l<=0?tr2("Nessun fenomeno significativo","No significant weather"):esc(w.t))}
else{var RS=awRw(AWC),R=RS[0],u=awUse(AWC);RS.forEach(function(q,i){var ha=q[5]!=null,A=ha?[q[5],q[6]]:null,B=ha?[q[7],q[8]]:null,hf=q[4]/2/1852;if(!ha){var c0=[a.lat,a.lon],d=function(b2){return destp(c0[0],c0[1],b2,hf)};A=d(q[3]);B=d(q[2])}
L.polyline([A,B],{color:"#fff59d",weight:i?4:6,opacity:.95,interactive:false}).addTo(AWG);[[q[0],A],[q[1],B]].forEach(function(e){var on=u===e[0]&&i===0;if(i===0)L.marker(e[1],{interactive:false,icon:L.divIcon({className:"",iconSize:[0,0],html:'<div class="rw-n'+(on?" on":"")+'">'+e[0]+(on?" ★":"")+'</div>'})}).addTo(AWG)})});
if(R){var ha2=R[5]!=null,ctr=ha2?[(R[5]+R[7])/2,(R[6]+R[8])/2]:ll,hf2=R[4]/2/1852;circuit(R[2],1,"#ffd54f",0,"RWY "+R[0]+" · LH",AWG,ctr,hf2);circuit(R[3],-1,"#4dd0e1",.12,"RWY "+R[1]+" · RH",AWG,ctr,hf2);AWM.setView(ctr,R[4]>2200?11.5:R[4]>1500?12:12.5,{animate:false})}else AWM.setView(ll,12,{animate:false});
if(use)use.textContent=R?(u?tr2("Pista in uso: ","Runway in use: ")+u:tr2("Pista in uso: vento calmo/variabile o METAR assente","Runway in use: calm/variable wind or no METAR")):tr2("Piste non disponibili","Runways not available");var w2=awWorst(AWJ);if(pill)pill.innerHTML='<span class="awd" style="background:'+(w2.l>=0?SC[w2.l]:"#888")+'"></span> '+(w2.l<=0?tr2("Nessun fenomeno significativo","No significant weather"):esc(w2.t))}
L.circleMarker(ll,{radius:5,color:"#fff",weight:2,fillColor:"#b00d26",fillOpacity:1,interactive:false}).addTo(AWG)}
function awStrip(code){var a=D.ap[code]||{lat:C[0],lon:C[1]},box=$("aw-strip"),my=++AWS,nowK=new Date().toISOString().slice(0,13)+":00";if(!box)return;box.textContent=tr2("Calcolo…","Computing…");
function rq(m){return fetch("https://api.open-meteo.com/v1/forecast?latitude="+a.lat+"&longitude="+a.lon+"&hourly="+NVARS+"&models="+m+"&wind_speed_unit=kn&timezone=UTC&forecast_hours=14").then(function(r){if(!r.ok)throw new Error("HTTP "+r.status);return r.json()})}
rq(D.br.best||"icon_eu").catch(function(){return rq("icon_eu")}).then(function(d){if(my!==AWS)return;var h=d.hourly;AWH=h;if(AWMODE==="d3"||AWMODE==="sky")awDraw();var st=h.time.indexOf(nowK);if(st<0)st=0;var n=Math.min(12,h.time.length-st),row=vfrRow("nav",[h],st,n),o="";
for(var g=0;g<n;g+=6){var m=Math.min(6,n-g);o+='<div class="cb-grid">';for(var i=0;i<m;i++)o+='<span class="cb-t">'+h.time[st+g+i].slice(11,16)+'Z</span>';o+='</div><div class="cb-grid">';for(var i=0;i<m;i++){var x=row[g+i];o+='<span class="cb-c c'+x.l+'" title="'+esc(tr2(x.w[0],x.w[1]))+'">'+(x.l?esc(tr2(x.s[0],x.s[1])):"OK")+'</span>'}o+='</div>'}
box.innerHTML=o}).catch(function(){if(my===AWS)box.textContent=tr2("Dati non disponibili","Data not available")})}
document.addEventListener("click",function(e){var t=e.target&&e.target.closest?e.target.closest(".aw-modes button,#aw-back"):null;if(!t)return;if(t.id==="aw-back"){if(window.__openTab)window.__openTab("map");return}AWMODE=t.dataset.m;document.querySelectorAll(".aw-modes button").forEach(function(x){x.classList.toggle("on",x===t)});awDraw()});
/* ===== v0.11.95: metar fittizi, 3D e cielo simulato per aeroporto ===== */
var AWH=null,AWHK="",AW3=null,AW3K=[],AW3Z="c",SKYB=null;
function awFake(c){var R=awRw(c)[0],d=new Date(),p2=function(n){return ("0"+n).slice(-2)},wd=R?R[2]:270,w=("00"+(Math.round(wd/10)*10%360||360)).slice(-3),dd=p2(d.getUTCDate()),hh=p2(d.getUTCHours()),e=new Date(d.getTime()+86400000);
return {m:c+" "+dd+hh+"20Z "+w+"07KT CAVOK 22/12 Q1016 NOSIG",t:"TAF "+c+" "+dd+hh+"00Z "+dd+p2(d.getUTCHours())+"/"+p2(e.getUTCDate())+p2(e.getUTCHours())+" "+w+"07KT CAVOK BECMG "+p2(e.getUTCDate())+"00/"+p2(e.getUTCDate())+"02 VRB03KT"}}
function awMet(c){var a=D.ap[c]||{},f=null;if(!a.metar||!a.taf)f=awFake(c);return {m:a.metar||f.m,t:a.taf||f.t,fm:!a.metar,ft:!a.taf}}
function awPillSet(){var pill=$(SI("pill")),w=awWorst(AWJ);if(AWOB&&AWH){var hr=awHour();if(hr){var hh=hr.h,nm=[],lv=0,q,o,stm=null;for(q=0;q<1;q++){if(hh.time[hr.i+q]==null)break;o=m3Ph(hh,hr.i+q);if(o.cb&&lv<3){lv=3;nm.push(o.ts?"CB · TS":"CB")}else if(o.tcu&&lv<2){lv=2;nm.push("TCU")}if(o.fog&&lv<2){lv=2;nm.push(tr2("Nebbia","Fog"))}else if(o.mist&&!lv){lv=1;nm.push(tr2("Foschia","Mist"))}if(o.ns&&!lv){lv=1}if(o.ns)nm.push("NS"+(o.rain?" · "+tr2("pioggia","rain"):""));if(o.st!=null&&(stm==null||o.st<stm))stm=o.st}if(stm!=null)nm.push(tr2("Nubi basse ~","Low cloud ~")+Math.round(stm/.3048/100)*100+" ft");var u2={};nm=nm.filter(function(x){return u2[x]?false:(u2[x]=1)});w={l:nm.length?Math.max(lv,1):-1,t:nm.join(" · ")}}}if(pill)pill.innerHTML='<span class="awd" style="background:'+(w.l>=0?SC[w.l]:"#888")+'"></span> '+(w.l<=0?tr2("Nessun fenomeno significativo","No significant weather"):esc(w.t))}
function awHour(){if(!AWH)return null;var t=AWD&&AWD.t?AWD.t[AWJ]:null,i=t?AWH.time.indexOf(t):-1;if(AWOB&&TSEL){i=AWH.time.indexOf(TSEL);if(i<0)i=TSEL>AWH.time[AWH.time.length-1]?AWH.time.length-1:0}if(i<0)i=0;return {h:AWH,i:i,t:AWH.time[i]}}
function awCtr(c){var a=D.ap[c]||{lat:C[0],lon:C[1]},R=awRw(c)[0];return R&&R[5]!=null?[(R[5]+R[7])/2,(R[6]+R[8])/2]:[a.lat,a.lon]}
function awHdg(c){var R=awRw(c)[0],u=awUse(c);return R?(u&&u===R[1]?R[3]:R[2]):0}
function awCirPts(hdg,side,off,hf,ctr){var cs=Math.cos(ctr[0]*Math.PI/180),th=hdg*Math.PI/180,P=function(s,d){d=d*side;var e=s*Math.sin(th)+d*(-Math.cos(th)),n=s*Math.cos(th)+d*Math.sin(th);return [ctr[1]+e/(60*cs),ctr[0]+n/60]},S0=-hf,S1=hf,up=S1+.65,dn=S0-.65,lat=.8+off,AL=[0,300,300,300,150,0];return [P(S0,0),P(up,0),P(up,lat),P(dn,lat),P(dn,0),P(S0,0)].map(function(p,i){return [p[0],p[1],AL[i]]})}
function aw3Scene(){var c=AWC,a=D.ap[c]||{lat:C[0],lon:C[1]},ctr=awCtr(c),RS=awRw(c),R=RS[0],u=awUse(c),F=[],marks=[];
Object.keys(D.sb).forEach(function(k){if(AWSEL&&AWSEL.indexOf(k)<0)return;var bb=D.sb[k],poly=[[a.lon,a.lat]];for(var i=0;i<11;i++){var q=destp(a.lat,a.lon,bb-22.5+4.5*i,25);poly.push([q[1],q[0]])}poly.push([a.lon,a.lat]);var t=AWD&&AWD.sec[k]?AWD.sec[k][AWJ]:null,cl=t?cls(t):null;
F.push({type:"Feature",properties:{k:"sec",c:cl==null?"#5a6a80":SC[cl],b:600,h:650},geometry:{type:"Polygon",coordinates:[poly]}});var q2=destp(a.lat,a.lon,bb,17);marks.push({ll:[q2[1],q2[0]],t:k+(t?" "+t:""),c:"cl"})});
RS.forEach(function(q,i){var ha=q[5]!=null,A,B;if(ha){A=[q[6],q[5]];B=[q[8],q[7]]}else{var hf=q[4]/2/1852,p1=destp(ctr[0],ctr[1],q[3],hf),p2=destp(ctr[0],ctr[1],q[2],hf);A=[p1[1],p1[0]];B=[p2[1],p2[0]]}
F.push({type:"Feature",properties:{k:"rwy",c:"#fff59d",b:0,h:14},geometry:{type:"Polygon",coordinates:[m3Quad(A,B,i?30:40)]}});if(i===0){marks.push({ll:A,t:q[0]+(u===q[0]?" ★":""),c:"rw-n"+(u===q[0]?" on":"")},{ll:B,t:q[1]+(u===q[1]?" ★":""),c:"rw-n"+(u===q[1]?" on":"")})}});
if(R){var hf2=R[4]/2/1852;m3Rib(F,m3Dens(awCirPts(R[2],1,0,hf2,ctr),130),"#ffd54f",34);m3Rib(F,m3Dens(awCirPts(R[3],-1,.12,hf2,ctr),130),"#4dd0e1",34)}
return {F:{type:"FeatureCollection",features:F},marks:marks,ctr:ctr}}
function aw3Apply(){if(!AW3||!AW3.__ok||!AWC)return;try{AW3.resize()}catch(e){}var sc=aw3Scene(),c=[sc.ctr[1],sc.ctr[0]];AW3.getSource("cir").setData(sc.F);AW3K.forEach(function(m){m.remove()});AW3K=sc.marks.map(function(m){var e=document.createElement("div");e.className=m.c;e.textContent=m.t;return new maplibregl.Marker({element:e}).setLngLat(m.ll).addTo(AW3)});
try{AW3.setPaintProperty("sec","fill-extrusion-opacity",AW3Z==="s"?.42:0)}catch(e){}var vk=AWC+AW3Z;if(AW3.__v!==vk){AW3.__v=vk;AW3.easeTo({center:c,zoom:AW3Z==="s"?8.3:11.6,pitch:AW3Z==="s"?52:62,bearing:awHdg(AWC),duration:800})}
var hr=awHour(),SP=[],tsC=[];if(hr){var o=m3Ph(hr.h,hr.i);m3WxF(SP,o,c,2800,awHdg(AWC),23,tsC)}m3SprSet(AW3,SP);awPillSet()}
function aw3Draw(){if(AW3&&AW3.__ok){aw3Apply();return}if(AW3)return;AW3=1;var pl=$("aw2-pill");if(pl)pl.textContent="3D…";
m3Load().then(function(){var st={version:8,sources:{sat:{type:"raster",tiles:["https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}"],tileSize:256,maxzoom:17},dem:{type:"raster-dem",tiles:["https://s3.amazonaws.com/elevation-tiles-prod/terrarium/{z}/{x}/{y}.png"],encoding:"terrarium",tileSize:256,maxzoom:13}},layers:[{id:"sat",type:"raster",source:"sat",paint:{"raster-saturation":-.15,"raster-contrast":-.05,"raster-brightness-max":.95}}]},ct=awCtr(AWC);
var mp=new maplibregl.Map({container:$("aw-3d"),style:st,center:[ct[1],ct[0]],zoom:12.2,pitch:62,bearing:awHdg(AWC),maxPitch:80,attributionControl:false,cooperativeGestures:true});AW3=mp;
mp.on("load",function(){try{mp.setTerrain({source:"dem",exaggeration:1.1})}catch(e){}var E={type:"FeatureCollection",features:[]};mp.addSource("cir",{type:"geojson",data:E});m3Ex(mp,"sec","cir","sec",.42);m3Ex(mp,"cur","cir","cur",.28);m3Ex(mp,"rib","cir","rib",.95);m3Ex(mp,"rwy","cir","rwy",.95);mp.__ok=1;try{window.__aw3ok=1}catch(e){}awRadApply();if(AWMODE==="d3")aw3Apply()})}).catch(function(){AW3=null;if(pl)pl.textContent=tr2("3D non disponibile","3D unavailable")})}
function awSun(lat,lon,d){var r=Math.PI/180,n=d.getTime()/86400000+2440587.5-2451545,L=(280.46+.9856474*n)%360,g=(357.528+.9856003*n)*r,lam=(L+1.915*Math.sin(g)+.02*Math.sin(2*g))*r,ep=(23.439-4e-7*n)*r,ra=Math.atan2(Math.cos(ep)*Math.sin(lam),Math.cos(lam)),dec=Math.asin(Math.sin(ep)*Math.sin(lam)),H=((280.46061837+360.98564736629*n+lon)*r)-ra,la=lat*r,el=Math.asin(Math.sin(la)*Math.sin(dec)+Math.cos(la)*Math.cos(dec)*Math.cos(H)),az=Math.atan2(Math.sin(H),Math.cos(H)*Math.sin(la)-Math.tan(dec)*Math.cos(la))/r+180;return {el:el/r,az:(az+360)%360}}
function awMix(a,b,t){t=Math.max(0,Math.min(1,t));return [Math.round(a[0]+(b[0]-a[0])*t),Math.round(a[1]+(b[1]-a[1])*t),Math.round(a[2]+(b[2]-a[2])*t)]}
function awRgb(c,al){return "rgba("+c[0]+","+c[1]+","+c[2]+","+(al==null?1:al)+")"}
var AWSEL=null;
function awSecs(){var bx=$("aw-secs"),sd=$("aw-sd");if(!bx)return;var ks=Object.keys(D.sb||{}),h='<button type="button" data-k="" class="'+(AWSEL?"":"on")+'">'+tr2("Tutti","All")+'</button>';ks.forEach(function(k){var on=AWSEL&&AWSEL.indexOf(k)>=0,t=AWD&&AWD.sec[k]?AWD.sec[k][AWJ]:null,c=t?cls(t):null;h+='<button type="button" data-k="'+k+'" class="'+(on?"on":"")+'" style="border-color:'+(c==null?"#888":SC[c])+'">'+k+'</button>'});bx.innerHTML=h;
bx.querySelectorAll("button").forEach(function(b){b.onclick=function(){var k=b.dataset.k;if(!k)AWSEL=null;else{if(!AWSEL)AWSEL=[k];else{var i=AWSEL.indexOf(k);if(i>=0)AWSEL.splice(i,1);else AWSEL.push(k);if(!AWSEL.length)AWSEL=null}}
if(AWMODE==="sky"&&AWSEL&&AWSEL.length===1)SKYB=D.sb[AWSEL[0]];awSecs();awDraw()}});
if(sd){var o="";if(AWSEL&&AWD){AWSEL.forEach(function(k){var row=AWD.sec[k]||[];o+="<div><b>"+k+"</b>: "+row.slice(AWJ,AWJ+8).map(function(t,i){return AWD.t[AWJ+i].slice(11,13)+"Z "+(t&&cls(t)>0?t:"OK")}).join(" · ")+"</div>"})}sd.innerHTML=o}}
function awSecPop(k){var a=D.ap[AWC]||{lat:C[0],lon:C[1]},row=AWD&&AWD.sec[k]?AWD.sec[k]:[],t=row[AWJ]||null,c=t?cls(t):null,h='<div class="awsp"><b>'+tr2("Settore ","Sector ")+k+'</b> · '+(AWD?AWD.t[AWJ].slice(11,13)+"Z":"")+'<div style="margin-top:4px"><span class="awd" style="background:'+(c==null?"#888":SC[c])+'"></span> <b>'+esc(t&&c>0?t:"OK")+'</b> · '+esc(phW(c>0?t:""))+'</div><div class="awsh">';
for(var i=AWJ;i<Math.min(row.length,AWJ+8);i++){var q=row[i],cc=q?cls(q):null;h+='<span style="border-color:'+(cc==null?"#888":SC[cc])+'">'+AWD.t[i].slice(11,13)+'Z '+(q&&cc>0?esc(q):"OK")+'</span>'}h+='</div>';
var pre=document.querySelector("#sp-"+k+" pre.taf");if(AWC==="LIRU"&&pre)h+='<pre class="taf">'+esc(pre.textContent)+'</pre>';h+='<button type="button" class="awb" data-a="sel">'+tr2("Mostra solo questo settore","Show only this sector")+'</button></div>';
var p=L.popup({maxWidth:300,minWidth:220,className:"awpop"}).setLatLng(destp(a.lat,a.lon,D.sb[k],30)).setContent(h).openOn(AWM),el=p.getElement(),bt=el&&el.querySelector('[data-a="sel"]');if(bt)bt.onclick=function(){AWM.closePopup();AWSEL=[k];awSecs();awDraw()}}
var AWRP=null,AWRL=null,AWRON=true;
function awRadInit(){if(AWRP!==null)return;AWRP=0;fetch("https://api.rainviewer.com/public/weather-maps.json").then(function(r){return r.json()}).then(function(j){var pa=(j.radar&&j.radar.past)||[],p=pa[pa.length-1];if(!p)return;AWRP=(j.host||"https://tilecache.rainviewer.com")+p.path+"/256/{z}/{x}/{y}/2/1_1.png";awRadApply()}).catch(function(){AWRP=null})}
function awRadApply(){if(!AWRP)return;if(AWM){if(AWRL){AWM.removeLayer(AWRL);AWRL=null}if(AWRON)AWRL=L.tileLayer(AWRP,{opacity:.55,maxNativeZoom:7,maxZoom:18}).addTo(AWM)}
if(AW3&&AW3.__ok){try{if(!AW3.getSource("rad"))AW3.addSource("rad",{type:"raster",tiles:[AWRP],tileSize:256,maxzoom:7});if(!AW3.getLayer("rad"))AW3.addLayer({id:"rad",type:"raster",source:"rad",paint:{"raster-opacity":.7}},AW3.getLayer("sec")?"sec":undefined);AW3.setLayoutProperty("rad","visibility",AWRON?"visible":"none")}catch(e){}}
var rb=$("aw-rb");if(rb)rb.classList.toggle("on",AWRON)}
var AWT={};
function awMos(lat0,lon0,Z){var n=Math.pow(2,Z),lat=lat0*Math.PI/180,fx=(lon0+180)/360*n,fy=(1-Math.log(Math.tan(lat)+1/Math.cos(lat))/Math.PI)/2*n,tx=Math.floor(fx),ty=Math.floor(fy),cv=document.createElement("canvas"),o={ok:0,la:lat0,lo:lon0};cv.width=768;cv.height=768;var cx=cv.getContext("2d"),left=9;
function fin(){try{o.d=cx.getImageData(0,0,768,768).data;o.ox=(fx-(tx-1))*256;o.oy=(fy-(ty-1))*256;o.mpp=40075016*Math.cos(lat)/(256*n);o.ok=1}catch(e){o.ok=0}if(AWMODE==="sky")awSky()}
for(var dy=-1;dy<=1;dy++)for(var dx=-1;dx<=1;dx++)(function(dx,dy){var im=new Image();im.crossOrigin="anonymous";im.onload=function(){cx.drawImage(im,(dx+1)*256,(dy+1)*256);if(--left===0)fin()};im.onerror=function(){if(--left===0)fin()};im.src="https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/"+Z+"/"+(ty+dy)+"/"+(tx+dx)})(dx,dy);
return o}
function awTex(ob,EH){var zs=ob.zs||(EH>50?[15,12]:[17,15]),k=ob.key+":"+zs[0],t=AWT[k];if(t)return t;t=AWT[k]={};var tl=ob.tla==null?ob.lat:ob.tla,tn=ob.tlo==null?ob.lon:ob.tlo;t.n=awMos(tl,tn,zs[0]);t.f=awMos(tl,tn,zs[1]);return t}
var AWOB=null,awTc=null;
function awObs(){if(AWOB)return AWOB;var c=awCtr(AWC);return {lat:c[0],lon:c[1],alt:0,key:AWC}}
function awBrg(ob){var a=D.ap.LIRU||{lat:C[0],lon:C[1]},cs=Math.cos(ob.lat*Math.PI/180);return (Math.atan2((a.lon-ob.lon)*cs,a.lat-ob.lat)*180/Math.PI+360)%360}
function awSmp(m,x,y,o){if(!m.ok||x<1||y<1||x>=766||y>=766)return 0;var x0=Math.floor(x),y0=Math.floor(y),fx=x-x0,fy=y-y0,d=m.d,i=(y0*768+x0)*4,j=i+3072;if(!d[i+3]||!d[i+7]||!d[j+3]||!d[j+7])return 0;for(var c=0;c<3;c++)o[c]=(d[i+c]*(1-fx)+d[i+4+c]*fx)*(1-fy)+(d[j+c]*(1-fx)+d[j+4+c]*fx)*fy;return 1}
function awSky(){var cv=$(SI("sky"));if(!cv||!AWC)return;var bx=cv.parentNode,W=bx.clientWidth,H=bx.clientHeight;if(!W||!H)return;var dpr=Math.min(2,window.devicePixelRatio||1);cv.width=W*dpr;cv.height=H*dpr;var g=cv.getContext("2d");g.setTransform(dpr,0,0,dpr,0,0);
var ob=awObs(),a={lat:ob.lat,lon:ob.lon},altFt=ob.alt||0,hr=awHour(),h=hr?hr.h:null,ix=hr?hr.i:0,rd=Math.PI/180,
V=function(k,d){if(!h||!h[k])return d;var a=[],q;for(q=0;q<1;q++){var x=h[k][ix+q];if(x!=null)a.push(x)}if(!a.length)return d;return k==="visibility"?Math.min.apply(null,a):(k==="temperature_2m"||k==="dew_point_2m")?a[0]:Math.max.apply(null,a)},lo=V("cloud_cover_low",25),mi=V("cloud_cover_mid",15),hi=V("cloud_cover_high",15),T=V("temperature_2m",18),Td=(function(){if(!h||!h.temperature_2m||!h.dew_point_2m)return 8;var m=null,q;for(q=0;q<1;q++){var t1=h.temperature_2m[ix+q],d1=h.dew_point_2m[ix+q],l1=h.cloud_cover_low?h.cloud_cover_low[ix+q]:0;if(t1!=null&&d1!=null&&(l1||0)>=50&&(m==null||t1-d1<m))m=t1-d1}if(m==null){var t0=h.temperature_2m[ix],d0=h.dew_point_2m[ix];return d0==null||t0==null?8:d0}return T-m})(),vis=V("visibility",20000),wc=V("weather_code",0),pr=V("precipitation",0),cape=V("cape",0),
dt=new Date((hr?hr.t:new Date().toISOString().slice(0,13)+":00")+":00Z"),sun=awSun(a.lat,a.lon,dt),se=sun.el,R=AWOB?null:awRw(AWC)[0];
if(SKYB==null)SKYB=AWOB?awBrg(AWOB):awHdg(AWC);var FOV=100,k=W/FOV,hy=Math.round(H*.6),ky=hy/55,EH=altFt>0?altFt*.3048:25,px=function(az,el){var dx=((az-SKYB+540)%360)-180;return [W/2+dx*k,hy-el*ky]},
yh=function(ft){var r=ft-altFt;if(r>=0)return hy-(hy-8)*Math.log(1+r/300)/Math.log(1+45000/300);return hy+(H-hy-8)*Math.log(1+(-r)/300)/Math.log(1+Math.max(altFt,1000)/300)},
df=Math.max(0,Math.min(1,(se+6)/12)),oc=Math.max(lo,mi*.9,hi*.5)/100,hz=Math.max(0,Math.min(.85,1-vis/10000)),fog=(wc===45||wc===48||vis<1000),
vis2=function(az){var dx=((az-SKYB+540)%360)-180;return Math.abs(dx)<FOV/2+25},RN=function(s){return function(){s=(s*9301+49297)%233280;return s/233280}};
var top=awMix([5,10,28],[58,128,206],df),hor=awMix([16,26,51],[170,206,238],df);if(se>-5&&se<9)hor=awMix(hor,[240,150,80],(1-Math.abs(se-2)/7)*.7);
var gy=awMix([128,136,148],[150,158,170],df);top=awMix(top,gy,oc*.7);hor=awMix(hor,awMix([150,156,166],[200,204,210],df),oc*.55);hor=awMix(hor,[206,210,214],hz);top=awMix(top,[190,196,202],hz*.5);
var gr=g.createLinearGradient(0,0,0,hy);gr.addColorStop(0,awRgb(top));gr.addColorStop(1,awRgb(hor));g.fillStyle=gr;g.fillRect(0,0,W,hy+2);
if(se<-4){var rs=RN(11);for(var i=0;i<110;i++){var sa=rs()*360,sl=rs()*55+4,p=px(sa,sl);g.fillStyle="rgba(255,255,255,"+((.3+rs()*.6)*(1-oc)*Math.min(1,(-se-4)/8))+")";g.fillRect(p[0],p[1],1.6,1.6)}}
var sp=px(sun.az,sun.el),sr=Math.max(10,ky*2.4);if(se>-1.5){var sl2=1-oc*.85,gl=g.createRadialGradient(sp[0],sp[1],2,sp[0],sp[1],sr*6);gl.addColorStop(0,"rgba(255,244,200,"+(.9*sl2)+")");gl.addColorStop(1,"rgba(255,220,150,0)");g.fillStyle=gl;g.fillRect(0,0,W,hy);g.fillStyle="rgba(255,250,225,"+sl2+")";g.beginPath();g.arc(sp[0],sp[1],sr,0,6.2832);g.fill()}
function gnd(){var gt=awTex(ob,EH),gg=g.createLinearGradient(0,hy,0,H);gg.addColorStop(0,awRgb(awMix([54,76,46],[92,128,74],df),1));gg.addColorStop(1,awRgb(awMix([22,30,20],[66,92,52],df),1));g.fillStyle=gg;g.fillRect(0,hy,W,H-hy);
var gok=gt.f.ok||gt.n.ok;if(gok){[gt.n,gt.f].forEach(function(m){m.dE=(a.lon-m.lo)*111320*Math.cos(m.la*rd);m.dN=(a.lat-m.la)*111320});var ST=AWOB?3:2,gw=Math.ceil(W/ST),gh=Math.max(1,Math.ceil((H-hy)/ST)),tc=awTc||(awTc=document.createElement("canvas"));tc.width=gw;tc.height=gh;var tx=tc.getContext("2d"),im=tx.createImageData(gw,gh),o=im.data,ld=.22+.78*df,hc=awMix([190,198,206],[120,130,150],1-df),px3=[0,0,0];
for(var j=0;j<gh;j++){var dep=Math.max(.12,((j+.5)*ST)/ky),d=EH/Math.tan(dep*rd),fd=Math.min(1,d/2500);for(var i6=0;i6<gw;i6++){var az=SKYB+((i6+.5)*ST-W/2)/k,e=d*Math.sin(az*rd),nn=d*Math.cos(az*rd),r0=70,g0=92,b0=58;
if(awSmp(gt.n,gt.n.ox+(e+gt.n.dE)/gt.n.mpp,gt.n.oy-(nn+gt.n.dN)/gt.n.mpp,px3)||awSmp(gt.f,gt.f.ox+(e+gt.f.dE)/gt.f.mpp,gt.f.oy-(nn+gt.f.dN)/gt.f.mpp,px3)){r0=px3[0];g0=px3[1];b0=px3[2]}
var hm=Math.min(.85,fd*.55+hz*fd);var p4=(j*gw+i6)*4;o[p4]=(r0*ld)*(1-hm)+hc[0]*hm;o[p4+1]=(g0*ld)*(1-hm)+hc[1]*hm;o[p4+2]=(b0*ld)*(1-hm)+hc[2]*hm;o[p4+3]=255}}
tx.putImageData(im,0,0);g.imageSmoothingEnabled=true;g.imageSmoothingQuality="high";g.drawImage(tc,0,hy,W,H-hy)}
var hzg=g.createLinearGradient(0,hy-4,0,hy+4);hzg.addColorStop(0,"rgba(210,216,222,0)");hzg.addColorStop(1,awRgb([210,216,222],.25+hz*.6));g.fillStyle=hzg;g.fillRect(0,hy-4,W,8);
if(R&&!gok){var hd=R[2]*rd,ex=Math.sin(hd),ny=Math.cos(hd),wx=Math.cos(hd),wy=-Math.sin(hd),L2=R[4]/2,pt=function(s,w){var e=s*ex+w*wx,n=s*ny+w*wy,d=Math.hypot(e,n),az=(Math.atan2(e,n)/rd+360)%360,el=-Math.atan2(EH,Math.max(d,1))/rd,p=px(az,el);return {x:p[0],y:p[1],d:d}},okp=function(q){return q.d>6&&q.x>-W&&q.x<2*W},quad=function(s0,s1,w0,w1,col){var c4=[pt(s0,w0),pt(s1,w0),pt(s1,w1),pt(s0,w1)];for(var z=0;z<4;z++)if(!okp(c4[z]))return;g.fillStyle=col;g.beginPath();g.moveTo(c4[0].x,c4[0].y);for(var z2=1;z2<4;z2++)g.lineTo(c4[z2].x,c4[z2].y);g.closePath();g.fill()},RC=awMix([58,61,66],[96,100,106],df);
[-1,1].forEach(function(sg){var s=12;while(s<L2){var s2=Math.min(L2,s*1.18);quad(sg*s,sg*s2,-15,15,awRgb(RC));s=s2}});quad(-12,12,-15,15,awRgb(RC));[-1,1].forEach(function(sg){for(var s=20;s<L2-60;s+=50)quad(sg*s,sg*(s+30),-.4,.4,"rgba(245,245,245,.85)")})}}
if(altFt>0)gnd();
var lit=awMix([70,74,84],[255,255,255],df),dark=awMix([40,44,54],[140,148,162],df),
puff=function(x,y,rw,rv,col,al){var q=g.createRadialGradient(x,y,rw*.1,x,y,rw);q.addColorStop(0,awRgb(col,al));q.addColorStop(.6,awRgb(col,al*.75));q.addColorStop(1,awRgb(col,0));g.save();g.translate(x,y);g.scale(1,Math.max(.08,rv/rw));g.translate(-x,-y);g.fillStyle=q;g.beginPath();g.arc(x,y,rw,0,6.2832);g.fill();g.restore()},
labs=[],lab=function(x,y,t){labs.push([x,y,t])},bft=Math.max(300,Math.round((T-Td)*400/10)*10),hasLow=lo>=25,
band=function(f0,f1,col0,col1,al){var y0=yh(f1),y1=yh(f0),q=g.createLinearGradient(0,y0,0,y1);q.addColorStop(0,awRgb(col0,0));q.addColorStop(.3,awRgb(col0,al));q.addColorStop(1,awRgb(col1,al));g.fillStyle=q;g.fillRect(0,y0,W,y1-y0)};
var rh=RN(5+Math.round(hi)),hiCs=hi>=70,nh=Math.round(hi/100*70),hl0=null;
if(hiCs)band(22000,30000,lit,awMix(lit,dark,.2),.4*(hi/100));
for(var i2=0;i2<nh;i2++){var ha=rh()*360,hft=22000+rh()*14000;if(!vis2(ha))continue;var pp=px(ha,0),py=yh(hft),hl=k*(6+rh()*14);g.strokeStyle=awRgb(lit,.4*(1-oc*.4));g.lineWidth=1+rh()*1.6;g.beginPath();g.moveTo(pp[0],py);g.quadraticCurveTo(pp[0]+hl*.5,py-hl*.1,pp[0]+hl,py+hl*.05);g.stroke();if(!hl0)hl0=[pp[0],py]}
if(hi>=10)lab(hl0?hl0[0]:W*.3,hl0?hl0[1]-8:yh(28000),hiCs?tr2("CS · Cirrostrati","CS · Cirrostratus"):tr2("CI · Cirri","CI · Cirrus"));
var rm=RN(9+Math.round(mi)),mAS=mi>=60,nm=Math.round(mi/100*110),ml0=null;
if(mAS)band(12000,19000,awMix(lit,dark,.15),awMix(lit,dark,.45),.55*(mi/100));
for(var i3=0;i3<nm;i3++){var ma=rm()*360,mft=9000+rm()*8000;if(!vis2(ma))continue;var mp=px(ma,0),my=yh(mft),mw=k*(1.6+rm()*2.6);puff(mp[0],my,mw,mw*.32,awMix(lit,dark,.2),.55);if(!ml0)ml0=[mp[0],my]}
if(mi>=10)lab(ml0?ml0[0]:W*.6,ml0?ml0[1]-10:yh(12000),mAS?tr2("AS · Altostrati","AS · Altostratus"):tr2("AC · Altocumuli","AC · Altocumulus"));
var imm=0,nsw=(wc>=51&&wc<=67)||(wc>=71&&wc<=77)||(wc>=80&&wc<=86),rain=(pr>=.2||(wc>=51&&wc<=67)||(wc>=80&&wc<=86)||wc>=95);
if(lo>=85||(rain&&lo>=60)||(AWOB&&nsw)){var nb=rain?bft*.7:bft;if(AWOB&&altFt>=nb&&altFt<=(rain?9000:bft+1800))imm=Math.max(imm,.8);band(nb,rain?9000:bft+1800,awMix(dark,lit,.2),awMix(dark,lit,rain?.05:.35),.88);lab(W*.5,yh(nb+(rain?3000:900)),rain?tr2("NS · Nembostrati","NS · Nimbostratus"):tr2("ST · Strati","ST · Stratus"))}
var rl=RN(3+Math.round(lo)),nl=Math.round(lo/100*150),ll0=null,lname=lo>=60?tr2("SC · Stratocumuli","SC · Stratocumulus"):tr2("CU · Cumuli","CU · Cumulus");
for(var i4=0;i4<(AWOB?0:nl);i4++){var la=rl()*360,lft=bft*(.95+rl()*.35);if(!vis2(la))continue;var lp=px(la,0),lw=k*(2+rl()*3.2),ly=yh(lft),lv=Math.max(6,(yh(lft)-yh(lft+900+rl()*1200))),sh=awMix(dark,lit,.55);puff(lp[0],ly-lv*.4,lw,lv,sh,.9);puff(lp[0]-lw*.3,ly-lv*.7,lw*.7,lv*.8,awMix(sh,lit,.5),.7);if(!ll0)ll0=[lp[0],ly-lv]}
if(AWOB){var cs0=Math.cos(42*rd),E0=a.lon*111320*cs0,N0=a.lat*111320,Q=[],CE=1300,R3=14000,cvp=lo>=75?.85:Math.min(.8,lo/100*1.1),ci,cj,rr3;
if(lo>=10){for(ci=Math.floor((E0-R3)/CE);ci<=Math.floor((E0+R3)/CE);ci++)for(cj=Math.floor((N0-R3)/CE);cj<=Math.floor((N0+R3)/CE);cj++){rr3=RN(Math.abs(ci*7919+cj*104729+13)%233280);rr3();rr3();if(rr3()>cvp)continue;var ce=(ci+rr3())*CE-E0,cn=(cj+rr3())*CE-N0,dd=Math.hypot(ce,cn);if(dd>R3)continue;var caz=(Math.atan2(ce,cn)/rd+360)%360;if(!vis2(caz))continue;Q.push({d:dd,az:caz,w:500+rr3()*1100,b:bft*(.92+rr3()*.2),th:lo>=60?500+rr3()*700:Math.min(6000,700+rr3()*1500+cape*.5),s:rr3()})}}
if(wc>=95||(cape>=1800&&rain)){for(ci=Math.floor((E0-25000)/5000);ci<=Math.floor((E0+25000)/5000);ci++)for(cj=Math.floor((N0-25000)/5000);cj<=Math.floor((N0+25000)/5000);cj++){rr3=RN(Math.abs(ci*6151+cj*92821+7)%233280);rr3();rr3();if(rr3()>(wc>=95?.3:.12))continue;var ce2=(ci+rr3())*5000-E0,cn2=(cj+rr3())*5000-N0,d2=Math.hypot(ce2,cn2),az2=(Math.atan2(ce2,cn2)/rd+360)%360;if(d2>25000||!vis2(az2))continue;Q.push({d:d2,az:az2,w:2500+rr3()*2500,b:Math.max(bft,2500),th:Math.min(40000,16000+cape*18)-Math.max(bft,2500),s:rr3(),cb:1})}}
Q.sort(function(p1,p2){return p2.d-p1.d});
Q.forEach(function(c){var ang=2*Math.atan(c.w/2/Math.max(c.d,c.w*.6))/rd,Wp=Math.min(W*1.6,ang*k);if(Wp<3)return;var X=px(c.az,0)[0],yb=yh(c.b),yt=yh(c.b+c.th),Hp=Math.max(4,yb-yt),h2=Math.min(.75,c.d/14000*.6+hz*.3),l2=awMix(lit,[205,212,222],h2),d2c=awMix(dark,[170,178,190],h2),rn=RN(Math.floor(c.s*9999)+3),q2;
if(c.d<c.w*.6&&altFt>=c.b&&altFt<=c.b+c.th)imm=Math.max(imm,(1-c.d/(c.w*.6))*.9);
if(c.cb){for(q2=0;q2<11;q2++){var f=q2/10,yy=yb+(yt-yb)*f,rx=Wp*(.3+.07*Math.sin(f*4))*(1-f*.18);puff(X+(q2%2?1:-1)*Wp*.03,yy,rx,Math.max(5,rx*.5),awMix(d2c,l2,f*.9),.95)}puff(X,yt,Wp*.8,Math.max(5,Wp*.16),awMix(l2,[255,255,255],.3),.9);lab(X,yt-12,tr2("CB · Cumulonembi","CB · Cumulonimbus"));return}
puff(X,yb-Hp*.1,Wp*.52,Math.max(3,Hp*.16),d2c,.9);
for(q2=0;q2<8;q2++){var u=(q2/7)*2-1+(rn()-.5)*.25,dm=1-u*u,r=Wp*(.16+.13*rn())*(1-Math.abs(u)*.3),cy=yb-Hp*(.2+dm*.5*(.65+rn()*.35));puff(X+u*Wp*.42,cy,r,Math.min(r*1.1,Math.max(3,Hp*.5)),awMix(d2c,l2,.35+.65*(yb-cy)/Math.max(1,Hp)),.93)}
if(!ll0||c.d<ll0[2])ll0=[X,yt-6,c.d]})}
if(hasLow)lab(ll0?ll0[0]:W*.5,ll0?ll0[1]-6:yh(bft+1500),lname);
Object.keys(D.sb).forEach(function(s){if(AWOB||(AWSEL&&AWSEL.indexOf(s)<0))return;var t=AWD&&AWD.sec[s]?AWD.sec[s][AWJ]:null;if(!t)return;var bb=D.sb[s];if(!vis2(bb))return;var bp=px(bb,0),wd=k*13,base=Math.max(bft,2500);
if(/TS/.test(t)){var ytop=yh(Math.min(40000,16000+cape*18)),yb=yh(base),sh2=g.createLinearGradient(0,yb,0,hy);sh2.addColorStop(0,"rgba(80,94,118,.6)");sh2.addColorStop(1,"rgba(120,134,156,.12)");g.fillStyle=sh2;g.fillRect(bp[0]-wd*.3,yb,wd*.6,hy-yb);
for(var q=0;q<12;q++){var f=q/11,yy=yb+(ytop-yb)*f,rr=wd*(.4+.1*Math.sin(f*3))*(1-f*.15);puff(bp[0]+(q%2?1:-1)*wd*.04,yy,rr,rr*.55,awMix(dark,lit,f*.9),.95)}puff(bp[0],ytop,wd*1.1,wd*.22,awMix(lit,[255,255,255],.3),.88);lab(bp[0],ytop-14,tr2("CB · Cumulonembi","CB · Cumulonimbus"))}
else if(/RA|SH|DZ/.test(t)){var yb2=yh(Math.max(bft,1500)),sh3=g.createLinearGradient(0,yb2,0,hy);sh3.addColorStop(0,"rgba(96,108,130,.5)");sh3.addColorStop(1,"rgba(130,142,160,.1)");g.fillStyle=sh3;g.fillRect(bp[0]-wd*.3,yb2,wd*.6,hy-yb2);puff(bp[0],yb2,wd*.8,wd*.25,awMix(dark,lit,.3),.85)}});
if(!(altFt>0))gnd();
if(fog){g.fillStyle="rgba(222,226,230,.78)";g.fillRect(0,0,W,H)}else if(vis<5000){g.fillStyle="rgba(214,219,224,"+(.38*(1-vis/5000))+")";g.fillRect(0,0,W,H)}
if(imm>0){g.fillStyle="rgba(226,230,236,"+Math.min(.85,imm)+")";g.fillRect(0,0,W,H)}
if(rain){var rr2=RN(77),nr=Math.round(60+Math.min(pr,6)*40)*Math.max(1,Math.round(W/420));g.strokeStyle="rgba(200,214,235,.4)";g.lineWidth=1.2;g.beginPath();for(var i5=0;i5<nr;i5++){var rx=rr2()*W,ry=rr2()*H;g.moveTo(rx,ry);g.lineTo(rx-5,ry+16)}g.stroke()}
g.textAlign="right";g.font="700 11px sans-serif";[500,1000,2000,5000,10000,20000].forEach(function(ft){var y=yh(ft);g.strokeStyle="rgba(255,255,255,.55)";g.setLineDash([6,5]);g.lineWidth=1;g.beginPath();g.moveTo(0,y);g.lineTo(W,y);g.stroke();g.setLineDash([]);g.fillStyle="rgba(255,255,255,.95)";g.strokeStyle="rgba(0,0,0,.6)";g.lineWidth=3;var tt=ft+" ft";g.strokeText(tt,W-6,y-3);g.fillText(tt,W-6,y-3)});
if(altFt>0){g.strokeStyle="rgba(255,159,28,.95)";g.lineWidth=2.5;g.beginPath();g.moveTo(0,hy);g.lineTo(W,hy);g.stroke();g.textAlign="left";g.fillStyle="#ffc266";g.strokeStyle="rgba(0,0,0,.75)";g.lineWidth=3;var at="✈ "+tr2("Velivolo ","Aircraft ")+altFt+" ft";g.strokeText(at,8,hy-6);g.fillText(at,8,hy-6);g.textAlign="right"}
if(hasLow){var yb3=yh(bft);g.strokeStyle="rgba(255,90,80,.95)";g.lineWidth=2;g.beginPath();g.moveTo(0,yb3);g.lineTo(W,yb3);g.stroke();g.fillStyle="#ffb3ab";g.strokeStyle="rgba(0,0,0,.7)";g.lineWidth=3;var bt=tr2("base nubi ","cloud base ")+bft+" ft";g.strokeText(bt,W-6,yb3+13);g.fillText(bt,W-6,yb3+13)}
g.textAlign="center";g.font="800 12px sans-serif";labs.forEach(function(l){g.strokeStyle="rgba(0,0,0,.75)";g.lineWidth=3.5;g.fillStyle="#fff";g.strokeText(l[2],l[0],l[1]);g.fillText(l[2],l[0],l[1])});
g.font="700 12px sans-serif";g.fillStyle="rgba(255,255,255,.92)";g.strokeStyle="rgba(0,0,0,.55)";g.lineWidth=3;[["N",0],["NE",45],["E",90],["SE",135],["S",180],["SW",225],["W",270],["NW",315]].forEach(function(c8){if(!vis2(c8[1]))return;var p=px(c8[1],0);g.strokeText(c8[0],p[0],H-8);g.fillText(c8[0],p[0],H-8)});
Object.keys(D.sb).forEach(function(s){if(AWOB||(AWSEL&&AWSEL.indexOf(s)<0))return;var bb=D.sb[s];if(!vis2(bb))return;var t=AWD&&AWD.sec[s]?AWD.sec[s][AWJ]:null,c=t?cls(t):null,p=px(bb,0),txt=s+(t?" "+t:"");g.font="700 11px sans-serif";var tw2=g.measureText(txt).width+12;g.fillStyle=c==null?"rgba(20,30,50,.7)":SC[c];g.globalAlpha=.92;g.beginPath();if(g.roundRect)g.roundRect(p[0]-tw2/2,hy+6,tw2,17,8);else g.rect(p[0]-tw2/2,hy+6,tw2,17);g.fill();g.globalAlpha=1;g.fillStyle="#fff";g.fillText(txt,p[0],hy+18)});
var u=$(AWTAB?"aw-use":"sk-info");if(u)u.textContent=(hr?hr.t.slice(11,16)+"Z · ":"")+(AWOB?AWOB.name+" · ✈ "+altFt+" ft · ":"")+"🧭 "+Math.round(SKYB)+"° · ☀ "+(se>0?"+":"")+Math.round(se)+"° · "+tr2("Visibilità","Visibility")+" "+(vis>=10000?"≥10":(vis/1000).toFixed(1))+" km · "+(hasLow?tr2("Base nubi ~","Cloud base ~")+bft+" ft":tr2("Nubi basse assenti","No low cloud"))+" · "+tr2("Quote in ft dal suolo (AGL) · cielo simulato: stima del modello","Heights in ft above ground (AGL) · simulated sky: model estimate");awPillSet()}
function awSkyRedraw(){if(AWMODE==="sky")awSky()}
function skyDrag(){var dn=null,cvs=document.getElementById("aw-sky");if(!cvs)return;[cvs,document.getElementById("aw2-sky")].forEach(function(cvs){if(!cvs)return;cvs.addEventListener("pointerdown",function(e){dn=e.clientX;try{cvs.setPointerCapture(e.pointerId)}catch(x){}});cvs.addEventListener("pointermove",function(e){if(dn==null)return;var k=cvs.clientWidth/100;if(FLYON&&FLY&&!AWTAB)FLYO=(((FLYO-(e.clientX-dn)/k)%360)+360)%360;else SKYB=((SKYB||0)-(e.clientX-dn)/k+360)%360;dn=e.clientX;if(!cvs.__r){cvs.__r=1;requestAnimationFrame(function(){cvs.__r=0;awSky()})}});cvs.addEventListener("pointerup",function(){dn=null});cvs.addEventListener("pointercancel",function(){dn=null})})}if(document.readyState==="loading")document.addEventListener("DOMContentLoaded",skyDrag);else skyDrag();
document.addEventListener("click",function(e){var t=e.target&&e.target.closest?e.target.closest("#aw-z button,#aw-skyc button,#aw2-skyc button,#aw-rb"):null;if(!t)return;if(t.id==="aw-rb"){AWRON=!AWRON;awRadApply();return}if(t.dataset.z){AW3Z=t.dataset.z;aw3Apply();return}var s=t.dataset.s;if(!AWTAB&&FLYON&&FLY&&(s==="l"||s==="r"||s==="rw"||s==="sun")){if(s==="l")FLYO=(FLYO-45+360)%360;else if(s==="r")FLYO=(FLYO+45)%360;else if(s==="rw")FLYO=0;else{var hr2=awHour(),sn=awSun(FLY.wla,FLY.wlo,new Date((hr2?hr2.t:new Date().toISOString().slice(0,13)+":00")+":00Z"));FLYO=((sn.az-(FLYH||0))%360+360)%360}return}if(s==="l")SKYB=((SKYB||0)-45+360)%360;else if(s==="r")SKYB=((SKYB||0)+45)%360;else if(s==="rw")SKYB=AWOB?awBrg(AWOB):awHdg(AWC);else if(s==="sun"){var a=D.ap[AWC]||{lat:C[0],lon:C[1]},hr=awHour();SKYB=awSun(a.lat,a.lon,new Date((hr?hr.t:new Date().toISOString().slice(0,13)+":00")+":00Z")).az}awSky()});
(function(){var IB=L.latLngBounds([35.3,6.0],[47.8,19.5]);function lim(){try{var el=map.getContainer();if(!el.offsetWidth)return;var z=map.getBoundsZoom(IB,true);if(Math.abs((map.getMinZoom()||0)-z)>.01)map.setMinZoom(z);if(!map.options.maxBounds){map.setMaxBounds(IB.pad(.15));map.options.maxBoundsViscosity=.8}}catch(e){}}setInterval(lim,1500);setTimeout(lim,300)})();
/* ===== v0.11.95: cielo simulato nel Briefing, colori vento stile Windy ===== */
var CMSKY=false,CMSK="",AWTAB=false;function SI(n){return (AWTAB?"aw2-":"aw-")+n}
function cmSkyHr(){var t=TSEL||new Date().toISOString().slice(0,13)+":00",j=AWD?AWD.t.indexOf(t):-1;AWJ=j<0?0:j}
function cmObs(){if(BRK==="cons"&&CSEL&&CSEL!=="ALL"){var q=(D.cpt||[]).filter(function(x){return x.id===CSEL})[0];if(q){var nm=String(q.n||"").toLowerCase(),al=(nm.indexOf("colleverde")>=0||nm.indexOf("giustiniana")>=0)?1500:3000;return {lat:q.lat,lon:q.lon,alt:al,name:q.n,key:"P"+q.id}}}return null}
function cmSkyLoad(){AWTAB=false;AWC="LIRU";AWMODE="sky";AWOB=FLYON?null:cmObs();if(D.sec){var k0=Object.keys(D.sec)[0],sc={};Object.keys(D.sec).forEach(function(k){sc[k]=D.sec[k].c});AWD={t:D.sec[k0].t,sec:sc}}
cmSkyHr();if(FLYON){FLY=null;FLYK="";return}var key=AWOB?AWOB.key:"LIRU";if(AWH&&AWHK===key){awSky();return}awSky();var a=AWOB||D.ap.LIRU||{lat:C[0],lon:C[1]};
function rq(m){return fetch("https://api.open-meteo.com/v1/forecast?latitude="+a.lat+"&longitude="+a.lon+"&hourly="+NVARS+"&models="+m+"&wind_speed_unit=kn&timezone=UTC&forecast_hours=48").then(function(r){if(!r.ok)throw new Error("HTTP "+r.status);return r.json()})}
rq(D.br.best||"icon_eu").catch(function(){return rq("icon_eu")}).then(function(d){AWH=d.hourly;AWHK=key;CMSK="";if(CMSKY)awSky()}).catch(function(){})}
document.addEventListener("click",function(e){var b=e.target&&e.target.closest?e.target.closest("#cm-sky"):null;if(!b)return;var w=document.querySelector("#cm-card .cm-wrap");if(!w)return;CMSKY=!CMSKY;w.classList.toggle("skym",CMSKY);b.classList.toggle("on",CMSKY);if(CMSKY){SKYB=null;cmSkyLoad()}else{AWMODE="sec";AWOB=null}});
setInterval(function(){if(!CMSKY||FLYON)return;var w=document.getElementById("t-office");if(!w||!w.classList.contains("on"))return;var ob=cmObs(),ok=ob?ob.key:"LIRU";if((AWOB?AWOB.key:"LIRU")!==ok){SKYB=null;AWH=null;cmSkyLoad();return}var k=TSEL+"|"+(AWH?1:0)+"|"+w.clientWidth;if(k!==CMSK){CMSK=k;cmSkyHr();awSky()}},800);
/* ===== v0.11.95: tocco sulla mappa = vento nel punto (entro 100 NM da LIRU) ===== */
function smpG(f,N,SP,ll){var cs=Math.cos(C[0]*Math.PI/180),x=(ll.lng-C[1])*cs*60/SP,y=(ll.lat-C[0])*60/SP;if(Math.abs(x)>1||Math.abs(y)>1)return null;var gi=(x+1)/2*(N-1),gj=(y+1)/2*(N-1),i0=Math.min(N-2,Math.max(0,Math.floor(gi))),j0=Math.min(N-2,Math.max(0,Math.floor(gj))),ti=gi-i0,tj=gj-j0;return ((f[j0*N+i0]||0)*(1-ti)+(f[j0*N+i0+1]||0)*ti)*(1-tj)+((f[(j0+1)*N+i0]||0)*(1-ti)+(f[(j0+1)*N+i0+1]||0)*ti)*tj}
function phTxt(R){if(R==null)return null;if(R<.1)return {t:tr2("Nessuna precipitazione","No precipitation"),s:tr2("nessun eco radar su questo punto","no radar echo at this point"),i:"&#9728;&#65039;"};var dz=Math.round(10*Math.log(200*Math.pow(R,1.6))/Math.LN10),t=R<1?tr2("Pioggia debole","Light rain"):R<4?tr2("Pioggia moderata","Moderate rain"):R<10?tr2("Pioggia forte","Heavy rain"):tr2("Rovescio intenso","Intense shower");if(dz>=45)t+=" &middot; "+tr2("possibile temporale","possible thunderstorm");return {t:t,s:"~"+(R<1?R.toFixed(1):Math.round(R))+" mm/h &middot; ~"+dz+" dBZ",i:"&#127783;&#65039;"}}
function phenAt(ll,cb){var F=ix>=nr,h=ix-nr;if(F){var ng=(D.cl&&h<FT.length)?ncGet(h,SUB):null;if(ng){cb(phTxt(smpG(ng.f,ng.G,NC.SP,ll)));return}var M=(D.cl&&h<FT.length)?mdAt(h,SUB):null;if(M&&D.cl.n){cb(phTxt(smpG(M,D.cl.n,D.cl.sp,ll)));return}cb(null);return}
NC.RF=NC.RF||{};if(NC.RF[ix]){cb(phTxt(smpG(NC.RF[ix],NC.G,NC.SP,ll)));return}ncLoad(ix,function(f){if(!f){cb(null);return}NC.RF[ix]=f;cb(phTxt(smpG(f,NC.G,NC.SP,ll)))})}
map.on("click",function(e){if(APM||BRK||NSEL||window.WINDTAP===false)return;var tg0=e.originalEvent&&e.originalEvent.target;var ia=tg0&&tg0.closest?tg0.closest(".leaflet-interactive,.leaflet-marker-icon,.leaflet-tooltip,.leaflet-popup"):null;if(ia&&!(ia.closest&&ia.closest(".leaflet-isb-pane")))return;var ll=e.latlng,dn=nmD(C[0],C[1],ll.lat,ll.lng),cw=$("cwd"),wOn=!!(cw&&cw.checked&&dn<=100),cr=$("cr"),rOn=!!(cr&&cr.checked&&dn<=NC.SP&&NC.ok);if(!wOn&&!rOn)return;
var tt=new Date((fr.length?fr[ix]+SUB*60:Date.now()/1000)*1000).toISOString().substr(11,5)+"Z";
function open(ph){var sp=wOn?wnSample(ll.lat,ll.lng):null;if(!sp&&!ph)return;var h='<div class="awpu">';
if(ph)h+='<b>'+tr2("Fenomeno","Phenomenon")+' &middot; '+tt+'</b><div style="font-size:20px;font-weight:800;margin:4px 0">'+ph.i+' '+ph.t+'</div><div class="s">'+ph.s+'</div>';
if(sp){var kt=Math.hypot(sp[0],sp[1])*1.944,dr=(Math.atan2(-sp[0],-sp[1])*180/Math.PI+360)%360;if(ph)h+='<hr style="margin:8px 0;opacity:.3">';
h+='<b>'+(WN.lv==="10m"?tr2("Vento a 10 m","Wind at 10 m"):tr2("Vento a ","Wind at ")+WLV.filter(function(x){return x[0]===WN.lv})[0][1])+' &middot; '+tt+'</b><div style="font-size:22px;font-weight:800;margin:4px 0"><span style="display:inline-block;transform:rotate('+Math.round(dr+90)+'deg)">&#10148;</span> '+String(Math.round(dr)).padStart(3,"0")+'&deg; / '+Math.round(kt)+' kt</div>'}
var br=(Math.atan2(Math.sin((ll.lng-C[1])*Math.PI/180)*Math.cos(ll.lat*Math.PI/180),Math.cos(C[0]*Math.PI/180)*Math.sin(ll.lat*Math.PI/180)-Math.sin(C[0]*Math.PI/180)*Math.cos(ll.lat*Math.PI/180)*Math.cos((ll.lng-C[1])*Math.PI/180))*180/Math.PI+360)%360,cp=["N","NE","E","SE","S","SW","W","NW"][Math.round(br/45)%8];
h+='<div class="s">'+Math.round(dn)+' NM '+cp+' '+tr2("da LIRU","from LIRU")+' &middot; '+tr2("stima indicativa","indicative estimate")+'</div></div>';
L.popup({maxWidth:260,minWidth:200,className:"awpop"}).setLatLng(ll).setContent(h).openOn(map)}
if(rOn)phenAt(ll,open);else open(null)});

window.PRC=(function(){var H="https://data.consumer-digital.api.metoffice.gov.uk/v1/surface-pressure/colour/",ST=["00","24","36","48","60","72","96","120"],LB=["Analisi","+24h","+36h","+48h","+60h","+72h","+96h","+120h"],res=null,cbs=[];
function iss(n){var d=new Date(Date.now()-3*3600000);d.setUTCMinutes(0,0,0);d.setUTCHours(d.getUTCHours()<12?0:12);d=new Date(d.getTime()-n*12*3600000);return d.toISOString().slice(0,10)+"T"+("0"+d.getUTCHours()).slice(-2)+"00"}
function ld(u,ok,ko){var im=new Image();im.referrerPolicy="no-referrer";im.onload=ok;im.onerror=ko;im.src=u}
function probe(cb){if(res){cb(res);return}cbs.push(cb);if(cbs.length>1)return;var r0=-1,n=0;
function fin(out){res=out.filter(Boolean);var c=cbs;cbs=[];c.forEach(function(f){f(res)})}
function tryA(r){if(r>3){fin([]);return}var u=H+iss(r)+"/FSXX00T_00.gif";ld(u,function(){r0=r;rest(u)},function(){tryA(r+1)})}
function rest(u0){var out=[{u:u0,l:LB[0]}],left=ST.length-1;ST.slice(1).forEach(function(x,k){var i=k+1,done=false;function t(r){var u=H+iss(r)+"/FSXX00T_"+x+".gif";ld(u,function(){out[i]={u:u,l:LB[i]};f2()},function(){if(r<r0+1)t(r+1);else{out[i]=null;f2()}})}function f2(){if(--left===0)fin(out)}t(r0)});if(left===0)fin(out)}
tryA(0)}
return {probe:probe}})();
(function(){var cb=$("cpc");if(!cb||!MC)return;var P=null;
function build(){if(P)return P;P=document.createElement("div");P.className="prp";P.hidden=true;P.innerHTML='<div class="prp-h"><b>'+tr2("Pressure Chart · Met Office","Pressure chart · Met Office")+'</b><input type="range" min="25" max="100" value="90" class="prp-o"><button type="button" class="prp-x">&#10005;</button></div><div class="prp-c"></div><img class="prp-i" alt="Surface pressure chart" referrerpolicy="no-referrer"><div class="s prp-n"></div>';MC.appendChild(P);
var im=P.querySelector(".prp-i"),o=P.querySelector(".prp-o");o.oninput=function(){im.style.opacity=o.value/100};im.style.opacity=.9;
P.querySelector(".prp-x").onclick=function(){cb.checked=false;P.hidden=true};["click","mousedown","touchstart","dblclick","wheel"].forEach(function(ev){P.addEventListener(ev,function(e){e.stopPropagation()})});
return P}
cb.addEventListener("change",function(){var p=build();if(!cb.checked){p.hidden=true;return}p.hidden=false;var n=p.querySelector(".prp-n"),c=p.querySelector(".prp-c"),im=p.querySelector(".prp-i");if(c.childNodes.length)return;n.textContent=tr2("Carico le carte…","Loading charts…");window.PRC.probe(function(L){if(!L.length){n.textContent=tr2("Carta non disponibile adesso.","Chart not available right now.");p.hidden=true;cb.checked=false;return}n.textContent=tr2("Carta del Met Office non georeferenziata: non è allineata alla mappa sotto. Indicativa.","Met Office chart, not georeferenced: not aligned with the map below. Indicative.");L.forEach(function(x,i){var b=document.createElement("button");b.type="button";b.textContent=x.l;if(i===0)b.className="on";b.onclick=function(){c.querySelectorAll("button").forEach(function(y){y.classList.toggle("on",y===b)});im.src=x.u};c.appendChild(b)});im.src=L[0].u})})})();
/* ===== v0.11.95: Bollettino LIRU spostato nel Briefing (Tessere meteo) ===== */
(function(){function mv(){var b=document.querySelector('#t-bul .osec[data-s="b"]'),r=document.querySelector("#trn-cols .trn-r");if(b&&r&&b.firstChild){while(b.firstChild)r.appendChild(b.firstChild)}}
if(document.readyState==="complete")mv();else window.addEventListener("load",mv);setTimeout(mv,1500);setTimeout(mv,4000)})();
/* ===== v0.11.95: Cielo in volo, prima persona (circuito / consolidation / navigation) ===== */
var FLY=null,FLYON=true,FLYP=false,FLYK="",FLYO=0,FLYH=null,FLYT=0,FLYL=0;
function flyAlt(q){var nm=String(q.n||"").toLowerCase();return (nm.indexOf("colleverde")>=0||nm.indexOf("giustiniana")>=0)?1500:3000}
function flyAt(fl,d){var P=fl.path,cu=fl.cum,i=1;while(i<P.length-1&&cu[i]<d)i++;var a=P[i-1],b=P[i],sl=cu[i]-cu[i-1]||1,f=Math.max(0,Math.min(1,(d-cu[i-1])/sl));return [a[0]+(b[0]-a[0])*f,a[1]+(b[1]-a[1])*f,(a[2]||0)+((b[2]||0)-(a[2]||0))*f]}
function flyBuild(){var sc;try{sc=m3Scene()}catch(e){return null}if(!sc||!sc.path||sc.path.length<3||!sc.len)return null;
var mode=sc.mode,fl={path:sc.path,cum:sc.cum,len:sc.len,dur:sc.dur,mode:mode,loop:mode!=="nav",zs:[14,12],ctr:[RM[0],RM[1]],nm:"",af:3.2808,wla:RM[0],wlo:RM[1]};
if(mode==="cons"){var pts=(D.cpt||[]).filter(function(x){return CSEL&&CSEL!=="ALL"?x.id===CSEL:true}),q=pts[0];if(!q)return null;fl.ctr=[q.lat,q.lon];fl.wla=q.lat;fl.wlo=q.lon;fl.nm=q.n;fl.cf=flyAlt(q);fl.dur=34000}
else if(mode==="nav"){var R=navRoute();if(!R)return null;fl.zs=[13,11];fl.af=3.2808*1.69;fl.nm=R.v.map(function(v){return v.n}).join(" > ");var m=sc.path[Math.floor(sc.path.length/2)];fl.wla=m[1];fl.wlo=m[0]}
else{fl.nm=tr2("Circuito pista ","Circuit runway ")+(sc.u||"")}
fl.wk="F:"+fl.wla.toFixed(2)+","+fl.wlo.toFixed(2);return fl}
function flyWx(fl){if(AWH&&AWHK===fl.wk)return;var k=fl.wk;AWHK="";function rq(m){return fetch("https://api.open-meteo.com/v1/forecast?latitude="+fl.wla+"&longitude="+fl.wlo+"&hourly="+NVARS+"&models="+m+"&wind_speed_unit=kn&timezone=UTC&forecast_hours=48").then(function(r){if(!r.ok)throw new Error("HTTP "+r.status);return r.json()})}
rq(D.br.best||"icon_eu").catch(function(){return rq("icon_eu")}).then(function(d){if(!FLY||FLY.wk!==k)return;AWH=d.hourly;AWHK=k}).catch(function(){})}
function flyOb(fl,p){var alt=fl.cf?fl.cf:Math.max(20,Math.round(p[2]*fl.af)),o={lat:p[1],lon:p[0],alt:alt,name:fl.nm,key:"F",zs:fl.zs,wk:fl.wk};
if(fl.mode==="nav"){var s=.05,cl=Math.round(p[1]/s)*s,cn=Math.round(p[0]/s)*s;o.key="Fn"+cl.toFixed(2)+","+cn.toFixed(2);o.tla=cl;o.tlo=cn}else{o.key="F"+fl.mode+":"+fl.ctr[0].toFixed(3)+","+fl.ctr[1].toFixed(3);o.tla=fl.ctr[0];o.tlo=fl.ctr[1]}return o}
function flyTick(){if(!CMSKY||!FLYON)return;var ow=document.getElementById("t-office");if(!ow||!ow.classList.contains("on"))return;var kk=m3Key();
if(!FLY||FLYK!==kk){FLY=flyBuild();FLYK=kk;FLYH=null;FLYT=0;FLYL=0;if(FLY)flyWx(FLY)}if(!FLY)return;
var now=performance.now(),dt=FLYL?Math.min(300,now-FLYL):0;FLYL=now;var na=document.body.classList.contains("noanim");if(!FLYP&&!na)FLYT+=dt;
var fr;if(na)fr=FLY.mode==="nav"?.5:.1;else{var ph=FLYT/FLY.dur;fr=FLY.loop?ph%1:Math.min(1,(ph%1.12)/1)}
var d=fr*FLY.len,ah=Math.max(150,FLY.len/50),p=flyAt(FLY,d),q=flyAt(FLY,FLY.loop?(d+ah)%FLY.len:Math.min(FLY.len,d+ah)),hd=m3Brg2(p,q);
if(m3Dist(p,q)<5)hd=FLYH==null?0:FLYH;if(FLYH==null)FLYH=hd;else{var df=((hd-FLYH+540)%360)-180;FLYH=(FLYH+df*Math.min(1,dt/260)+360)%360}
AWTAB=false;AWC="LIRU";AWMODE="sky";AWOB=flyOb(FLY,p);SKYB=(FLYH+FLYO+360)%360;cmSkyHr();
try{var ap=flyAt(FLY,FLY.loop?(d+FLY.len/8)%FLY.len:Math.min(FLY.len,d+FLY.len/8));awTex(flyOb(FLY,ap),1000)}catch(e){}
var ks=Object.keys(AWT).filter(function(x){return x.charAt(0)==="F"});while(ks.length>6){delete AWT[ks.shift()]}
var b=document.querySelector("#aw-skyc [data-s=rw]");if(b)b.textContent="⬆ "+tr2("Avanti","Ahead");awSky()}
var FLYR=0;(function lp(ts){requestAnimationFrame(lp);if(!CMSKY||!FLYON||document.hidden)return;if(ts-FLYR<(window.__flyMs>45?70:32))return;FLYR=ts;var t0=performance.now();try{flyTick()}catch(e){}window.__flyMs=window.__flyMs?window.__flyMs*.8+(performance.now()-t0)*.2:performance.now()-t0})(0);
document.addEventListener("click",function(e){var t=e.target&&e.target.closest?e.target.closest("#aw-skyc [data-s=pp],#aw-skyc [data-s=fly]"):null;if(!t)return;
if(t.dataset.s==="pp"){FLYP=!FLYP;t.classList.toggle("on",FLYP);return}
FLYON=!FLYON;t.classList.toggle("on",FLYON);var b=document.querySelector("#aw-skyc [data-s=rw]");
if(FLYON){FLY=null;FLYK="";FLYO=0;AWH=null;AWHK=""}else{FLY=null;FLYK="";SKYB=null;AWH=null;AWHK="";if(b)b.textContent="🛬 "+tr2("Pista","Runway");cmSkyLoad()}});
var WSL=L.layerGroup().addTo(map),WSK="";map.createPane("wsp");map.getPane("wsp").style.zIndex=205;map.getPane("wsp").style.pointerEvents="none";
function wsCol(kt){var S=[[0,[98,113,184]],[3,[61,110,163]],[6,[74,148,170]],[9,[74,146,148]],[12,[77,142,124]],[15,[76,164,76]],[18,[100,188,60]],[21,[148,205,50]],[24,[200,207,55]],[28,[232,183,50]],[32,[235,140,45]],[38,[230,90,60]],[45,[200,50,90]],[55,[170,40,130]]];if(kt<=0)return S[0][1];for(var i=1;i<S.length;i++)if(kt<=S[i][0]){var a=S[i-1],b=S[i],f=(kt-a[0])/(b[0]-a[0]);return [0,1,2].map(function(c){return Math.round(a[1][c]+(b[1][c]-a[1][c])*f)})}return S[S.length-1][1]}
function wsDraw(){var cb=$("cwd"),d=WN.dom.it,on=cb&&cb.checked&&MC.parentNode&&MC.parentNode.id==="t-map"&&d.D;try{map.getPane("wsp").style.display=on?"":"none"}catch(e){}if(!on){WSL.clearLayers();WSK="";return}
var T=d.D[0].hourly.time,t=wnIdx(),t0=Date.parse(T[0]+"Z")/1000,f=Math.max(0,Math.min(T.length-1.001,(t-t0)/3600)),k=Math.floor(f),al=($("cb")&&$("cb").value==="")?215:150,key=k+":"+Math.round((f-k)*4)+":"+d.D.length+":"+al+":"+WN.sv;if(key===WSK)return;WSK=key;var w1=f-k,n=d.n,sp=new Float32Array(n*n);
for(var q=0;q<n*n;q++){var h=d.D[q].hourly,a=h[WN.sv],b=h[WN.dv],s0=a[k]||0,s1=a[k+1]==null?s0:a[k+1],d0=(b[k]||0)*Math.PI/180,d1=(b[k+1]==null?b[k]||0:b[k+1])*Math.PI/180,uu=-s0*Math.sin(d0)*(1-w1)-s1*Math.sin(d1)*w1,vv=-s0*Math.cos(d0)*(1-w1)-s1*Math.cos(d1)*w1;sp[q]=Math.hypot(uu,vv)*1.944}
var la0=d.c[0]+d.la,la1=d.c[0]-d.la,lo0=d.c[1]-d.lo,lo1=d.c[1]+d.lo,W=160,H=160,cv=document.createElement("canvas");cv.width=W;cv.height=H;var cx=cv.getContext("2d"),im=cx.createImageData(W,H),m0=mrc(la0),m1=mrc(la1);
for(var y=0;y<H;y++){var my=m0+(m1-m0)*y/(H-1),la=(2*Math.atan(Math.exp(my))-Math.PI/2)*180/Math.PI,fi=(la0-la)/(la0-la1)*(n-1),i0=Math.max(0,Math.min(n-2,Math.floor(fi))),ti=fi-i0;
for(var x=0;x<W;x++){var fj=x/(W-1)*(n-1),j0=Math.max(0,Math.min(n-2,Math.floor(fj))),tj=fj-j0,v=(sp[i0*n+j0]*(1-tj)+sp[i0*n+j0+1]*tj)*(1-ti)+(sp[(i0+1)*n+j0]*(1-tj)+sp[(i0+1)*n+j0+1]*tj)*ti,c=wsCol(v),o=(y*W+x)*4;im.data[o]=c[0];im.data[o+1]=c[1];im.data[o+2]=c[2];im.data[o+3]=al}}
cx.putImageData(im,0,0);WSL.clearLayers();L.imageOverlay(cv.toDataURL(),[[la1,lo0],[la0,lo1]],{pane:"wsp",interactive:false,opacity:1}).addTo(WSL)}
setInterval(function(){try{if(!WN.dom.it.D&&$("cwd")&&$("cwd").checked&&MC.parentNode&&MC.parentNode.id==="t-map")wnFetch(WN.dom.it);wsDraw()}catch(e){}},700);
if($("cwd"))$("cwd").addEventListener("change",function(){WSK="";wsDraw()});
/* bollettini nel Briefing */

window.__awOpen=awOpen;

/* scelta del tipo di training: accende fasce di settori e punti */
function trMode(m,all,quiet){if(!INI&&!quiet){if(NSEL){NSEL=false;NSB.hidden=true;NSL.clearLayers()}if(BRK){try{closeBr()}catch(e){}if(APM){$("ap").value="";$("ap").onchange()}}}var Z={tg:["czt"],cons:["czc","ccp"],nav:["czn","cnp"]},AL=["czt","czc","czn","ccp","cnp"],ZZ=all==="none"?[]:all?["czt","czc","czn"]:Z[m];ALLM=!!all;
AL.forEach(function(id){var e=$(id);if(e)e.checked=ZZ.indexOf(id)>=0});var AO=all==="none"?false:!!all;ZON.tg=AO||m==="tg";ZON.co=AO||m==="cons";ZON.nv=AO||m==="nav";
document.querySelectorAll("#trsel button[data-m]").forEach(function(b){b.classList.toggle("on",!all&&b.getAttribute("data-m")===m)});
try{cplSync()}catch(e){}if(fr.length)show(ix);TRM=all?"tg":m;try{wnDomSync();wnMax()}catch(e){}if(!INI&&!quiet){var R=all?100:{tg:12,cons:25,nav:100}[m];map.fitBounds(L.latLng(C).toBounds(R*1852*2.25),{animate:true,padding:[10,10]})}}
var TRM="tg",INI=true,ALLM=false;setTimeout(function(){INI=false},400);
document.querySelectorAll("#trsel button[data-m]").forEach(function(b){b.onclick=function(){var q=b.getAttribute("data-m");if(TRM===q&&!ALLM)trMode(null,"none");else trMode(q)}});
setTimeout(function(){trMode(null,"none")},50);
function goBr(){openBr0(TRM)}
$("trgo").onclick=goBr;
var te=0;
fetch("https://api.rainviewer.com/public/weather-maps.json").then(function(r){if(!r.ok)throw new Error("HTTP "+r.status);return r.json()}).then(function(j){
var p=(j.radar&&j.radar.past)||[];if(!p.length)throw new Error("nessuna immagine");
p.slice(-7).forEach(function(f){fr.push(f.time);var l=L.tileLayer(j.host+f.path+"/256/{z}/{x}/{y}/2/1_1.png",{pane:"rad",opacity:0,maxNativeZoom:7,maxZoom:12}).addTo(map);
l.on("tileerror",function(){te++;setSt("Radar: "+nr+" immagini, "+te+" tile non caricati")});rad.push(l)});
setSt("Radar: "+fr.length+" immagini")})
.catch(function(e){rad.forEach(function(l){map.removeLayer(l)});rad=[];var q=D.s.ir&&D.s.ir.length?D.s.ir:(D.s.geocolour||[]);
fr=q.map(function(t){return Date.parse(t)/1000});setSt("Radar non disponibile ("+(e&&e.message||e)+")")})
.then(function(){try{go()}catch(e){addSt(" · errore: "+e.message)}});
$("pl").onclick=function(){run=!run;this.textContent=run?"⏸":"▶";clearTimeout(tm);if(run){if(ix>=fr.length-1)show(0);step()}};
$("sl").oninput=function(){run=false;$("pl").textContent="▶";clearTimeout(tm);show(+this.value)};
$("cr").onchange=function(){show(ix)};$("cs").onchange=mkSat})();</script>"""


def decode_metar(raw):
    """Chips colorati con i gruppi principali di un METAR."""
    ch = []
    add2 = lambda it, en, l: ch.append(f'<span class="b c{l}">{T(html.escape(it), html.escape(en))}</span>')
    m = re.search(r"\b(VRB|\d{3})(\d{2,3})(?:G(\d{2,3}))?KT\b", raw)
    if m:
        ws, gs = int(m.group(2)), int(m.group(3) or 0)
        d = "var." if m.group(1) == "VRB" else m.group(1) + "°"
        add2(f"Vento {d} {ws} kt" + (f" raff. {gs}" if gs else ""), f"Wind {d} {ws} kt" + (f" gust {gs}" if gs else ""), wind_level(max(ws, gs)))
    if "CAVOK" in raw:
        add2("CAVOK", "CAVOK", 0)
    else:
        v = re.search(r"\s(\d{4})(?=\s)", raw)
        if v:
            n_ = int(v.group(1))
            lv = 3 if n_ < 1500 else 2 if n_ < 5000 else 1 if n_ < 8000 else 0
            add2("Visibilità ≥10 km" if n_ >= 9999 else f"Visibilità {n_} m", "Visibility ≥10 km" if n_ >= 9999 else f"Visibility {n_} m", lv)
    for w in re.findall(r"(?<=\s)([-+]?(?:VC)?(?:MI|BC|PR|DR|BL|SH|TS|FZ)?(?:DZ|RA|SN|SG|PL|GR|GS|UP|BR|FG|FU|VA|DU|SA|HZ)+)(?=\s)", raw):
        add2(w, w, 3 if "TS" in w else 2 if any(x in w for x in ("SH", "FG", "FZ", "GR")) else 1)
    for amt, base, cb in re.findall(r"\b(FEW|SCT|BKN|OVC)(\d{3})(CB|TCU)?", raw):
        b = int(base)
        lvl = 3 if cb == "CB" else 2 if cb == "TCU" else ((3 if b < 5 else 2 if b < 10 else 1 if b < 20 else 0) if amt in ("BKN", "OVC") else 0)
        txt = f"{amt} {b * 100} ft" + (f" {cb}" if cb else "")
        add2(txt, txt, lvl)
    t = re.search(r"\s(M?\d{2})/(M?\d{2})(?=\s)", raw)
    if t:
        txt = f"T {t.group(1).replace('M', '-')}° · Td {t.group(2).replace('M', '-')}°"
        add2(txt, txt, "n")
    q = re.search(r"\bQ(\d{4})\b", raw)
    if q:
        add2(f"QNH {q.group(1)}", f"QNH {q.group(1)}", "n")
    return "".join(ch)


def fmt_taf(raw):
    return re.sub(r"\s+(?=(?:TEMPO|BECMG|FM\d{6}|PROB\d{2})\b)", "\n   ", raw)


def cloud_layers(h, code, cape):
    """Tipologie di nubi stimate per strato (euristica da fenomeno, CAPE e copertura bassa/media/alta). Sempre almeno una."""
    lo, mi, hi = (h.get("cl") or 0), (h.get("cm") or 0), (h.get("ch") or 0)
    cape = cape or 0
    out = []
    if code and "TS" in code:
        out.append(("CB", max(lo, 60)))
    elif code and "SH" in code:
        out.append(("TCU" if cape >= 800 else "CU", lo))
    elif code and any(x in code for x in ("RA", "DZ", "SN")):
        out.append(("NS", max(lo, mi)))
    elif lo >= 10:
        out.append(("ST" if (lo >= 80 and cape < 100) else "CU" if cape >= 400 else "SC", lo))
    if mi >= 10:
        out.append(("AS" if (mi >= 80 or (code and mi >= 60)) else "AC", mi))
    if hi >= 10:
        out.append(("CS" if hi >= 70 else "CI", hi))
    return out or [("SKC", 0)]


def lvl3(v, a, b, c):
    return None if v is None else 0 if v < a else 1 if v < b else 2 if v < c else 3


def tile(label, val, unit, lvl, icon="", sub="", key=""):
    bars = "".join(f'<i class="{"on" if lvl is not None and k <= lvl else ""}"></i>' for k in range(4))
    cap = sub or (lab(lvl) if lvl is not None else "n/d")
    inf = f' data-info="{key}"' if key else ""
    return (f'<div class="tile c{"n" if lvl is None else lvl}"{inf} data-ic="{icon}"><div class="tt"><span class="ti">{icon}</span><span class="tl">{label}</span></div>'
            f'<div class="tv"><b>{val}</b> <span class="tu">{unit}</span></div><div class="lvl">{bars}</div><div class="tc">{cap}</div></div>')


def _consensus_at(md, j, multi, weights):
    rows = []
    for m in multi["models"]:
        d = md.get(m)
        if not d or d["precipitation"][j] is None:
            continue
        hh = {"precipitation": [d["precipitation"][j]], "showers": [None], "weather_code": [d["weather_code"][j]],
              "cape": [d["cape"][j]], "temperature_2m": [d["temperature_2m"][j]]}
        rows.append((weights.get(m, 0.5), phenomenon(hh, 0), d))
    if len(rows) < 2:
        return None
    code, yes, tot = consensus_code([(w, c) for w, c, _ in rows])
    out = {"c": code, "ag": [yes, tot]}
    for k, fn in (("wind_speed_10m", _wmean), ("wind_gusts_10m", _wmean), ("temperature_2m", _wmean), ("cloud_cover", _wmean), ("cape", _wmedian)):
        out[k] = fn([(w, d[k][j]) for w, _, d in rows])
    wet = [(w, d["precipitation"][j]) for w, _, d in rows if d["precipitation"][j] >= 0.1]
    out["precipitation"] = _wmean(wet) if code else 0.0
    return out


def trend_data(points, multi, weights, now):
    """Tendenza da +3 a +18 ore: voto dei modelli per LIRU e per ogni settore."""
    if not multi or len(multi["t"]) < 10:
        return None
    mt = {t: i for i, t in enumerate(multi["t"])}
    cols, idxs = [], []
    n0 = now.replace(tzinfo=None, minute=0, second=0, microsecond=0)
    start = n0 + dt.timedelta(hours=HORIZON_H + 1)        # subito dopo l'ultima ora di previsione
    t, seen = start, set()
    while (t - n0).total_seconds() / 3600 <= TREND_LEADS[-1] + 1:
        ts = t.strftime("%Y-%m-%dT%H:00")
        if ts in mt and ts not in seen:
            seen.add(ts)
            cols.append({"lead": max(1, int(round((t - n0).total_seconds() / 3600)) - 1), "t": ts[11:13], "ts": ts})
            idxs.append(mt[ts])
        t += dt.timedelta(hours=3)
    if not cols:
        return None
    pidx = {(p["sector"], p["ring"]): i for i, p in enumerate(points[1:], 1)}
    rows = {"LIRU": [_consensus_at(multi["p"][0], j, multi, weights) for j in idxs]}
    for sec in SECTORS:
        row = []
        for j in idxs:
            cs = [c for c in (_consensus_at(multi["p"][pidx[(sec, r)]], j, multi, weights) for r in RINGS_NM) if c]
            row.append(max(cs, key=lambda c: RANK.get(c["c"], 0)) if cs else None)
        rows[sec] = row
    pts = [[_consensus_at(multi["p"][pi], j, multi, weights) for pi in range(len(points))] for j in idxs]
    return {"cols": cols, "rows": rows, "pts": pts}


def trend_map(td, points):
    """Fotogrammi di tendenza per la barra del radar: dopo l'ultima ora di previsione, ogni 3 ore fino a +18."""
    if not td or not td.get("cols"):
        return None
    last = points[1]["hrs"][-1]["t"] if len(points) > 1 and points[1]["hrs"] else ""
    keep = [i for i, c in enumerate(td["cols"]) if c["ts"] > last]
    if not keep:
        return None
    cell = lambda c: None if not c else {"c": c["c"], "ag": c["ag"]}
    r1 = lambda v: None if v is None else round(v)
    liru = []
    for i in keep:
        c = td["rows"]["LIRU"][i]
        liru.append(None if not c else {"w": r1(c["wind_speed_10m"]), "g": r1(c["wind_gusts_10m"]), "t": r1(c["temperature_2m"]), "cc": r1(c["cloud_cover"])})
    return {"cols": [{"lead": td["cols"][i]["lead"], "ts": td["cols"][i]["ts"]} for i in keep],
            "rows": {k: [cell(v[i]) or {"c": None, "ag": None} for i in keep] for k, v in td["rows"].items() if k != "LIRU"},
            "pts": [[cell(c) for c in td["pts"][i]] for i in keep], "liru": liru}


def trend_card(td):
    if not td or not td["cols"]:
        return ""
    cols = td["cols"]
    head = "".join(f'<th>+{c["lead"]}h<br><small>{c["t"]}Z</small></th>' for c in cols)

    def cell(c):
        if not c:
            return '<td class="cn">–</td>'
        yes, tot = c["ag"]
        if c["c"]:
            return f'<td class="c{pheno_cls(c["c"])}"><b>{c["c"]}</b><small>{yes}/{tot}</small></td>'
        return f'<td class="cn"><span>–</span><small>{yes}/{tot}</small></td>'
    body = "".join(f'<tr><th>{k}</th>{"".join(cell(c) for c in td["rows"][k])}</tr>' for k in ["LIRU"] + list(SECTORS))
    liru = td["rows"]["LIRU"]
    wv = "".join(f'<td class="c{wind_level(c["wind_gusts_10m"]) if c and c["wind_gusts_10m"] is not None else "n"}">'
                 f'{"–" if not c or c["wind_speed_10m"] is None else format(c["wind_speed_10m"], ".0f")}/{"–" if not c or c["wind_gusts_10m"] is None else format(c["wind_gusts_10m"], ".0f")}</td>' for c in liru)
    tv = "".join(f'<td class="cn">{"–" if not c or c["temperature_2m"] is None else format(c["temperature_2m"], ".0f") + "°"}</td>' for c in liru)
    cv = "".join(f'<td class="cn">{"–" if not c or c["cloud_cover"] is None else format(c["cloud_cover"], ".0f") + "%"}</td>' for c in liru)
    extra = (f'<tr class="sep"><th>{T("LIRU vento/raff. kt", "LIRU wind/gust kt")}</th>{wv}</tr><tr><th>{T("LIRU temperatura", "LIRU temperature")}</th>{tv}</tr>'
             f'<tr><th>{T("LIRU nubi", "LIRU clouds")}</th>{cv}</tr>')
    first = None
    for i, c in enumerate(cols):
        sig = [(k, td["rows"][k][i]) for k in ["LIRU"] + list(SECTORS) if td["rows"][k][i] and td["rows"][k][i]["c"] and RANK[td["rows"][k][i]["c"]] >= 6]
        if sig:
            top = max(sig, key=lambda x: RANK[x[1]["c"]])
            first = (c, top[1]["c"], ", ".join(k for k, _ in sig), top[1]["ag"])
            break
    if first:
        c, code, secs, ag = first
        summ = T(f"Dalle ~{c['t']}Z (+{c['lead']}h) possibili <b>{code}</b> in: {secs} ({ag[0]}/{ag[1]} modelli).",
                 f"From ~{c['t']}Z (+{c['lead']}h) <b>{code}</b> possible in: {secs} ({ag[0]}/{ag[1]} models).")
    else:
        summ = T("Nessun rovescio o temporale previsto dalla maggioranza dei modelli fino a +18 ore.", "No showers or thunderstorms forecast by the majority of models up to +18 hours.")
    return (f'<div class="card trend" data-info="trend"><h2>{T("Tendenza da +3 a +18 ore", "Trend from +3 to +18 hours")}</h2><div class="s">{summ}</div>'
            f'<div class="tscroll"><table class="tt"><thead><tr><th></th>{head}</tr></thead><tbody>{body}{extra}</tbody></table></div>'
            f'<div class="s tip">{T("Ogni cella: fenomeno scelto dal voto dei modelli e quanti modelli su quanti lo prevedono. Più lontano è l\'orario, meno è affidabile.", "Each cell: phenomenon chosen by the model vote and how many models out of how many forecast it. The further the time, the less reliable.")}</div></div>')


def point_metrics(p):
    hrs = p["hrs"][:HORIZON_H]
    if not hrs:
        return None
    codes = [h["ph"] for h in hrs if h["ph"]]
    worst = max(codes, key=lambda c: RANK[c], default=None)

    def mx(k):
        v = [h[k] for h in hrs if h[k] is not None]
        return max(v) if v else None
    h0 = hrs[0]
    # base nubi: solo nelle ore in cui le nubi basse sono davvero presenti (>=50%), stessa ora di T e Td
    bs = [max(0, round((h["T"] - h["Td"]) * 400, -2)) for h in hrs if h["T"] is not None and h["Td"] is not None and (h["cl"] or 0) >= 50]
    base = min(bs) if bs else (None if h0["T"] is None or h0["Td"] is None else max(0, round((h0["T"] - h0["Td"]) * 400, -2)))
    ag = next((h.get("ag") for h in hrs if h["ph"] == worst), None) if worst else None
    return {"cape": p["cape"], "wind": mx("ws"), "gust": mx("wg"), "temp": h0["T"], "lo": mx("cl"), "mi": mx("cm"), "hi": mx("ch"),
            "base": base, "precip": p["precip"], "code": worst, "ag": ag,
            "vis": min([h["vi"] for h in hrs if h.get("vi") is not None], default=None),
            "tmin": min([h["T"] for h in hrs if h["T"] is not None], default=None),
            "spr": min([h["T"] - h["Td"] for h in hrs if h["T"] is not None and h["Td"] is not None], default=None), "pprev": 0}


def area_metrics(pts):
    ms = [m for m in (point_metrics(p) for p in pts) if m]
    if not ms:
        return None

    def agg(k, f):
        v = [m[k] for m in ms if m[k] is not None]
        return f(v) if v else None
    worst = max((m["code"] for m in ms if m["code"]), key=lambda c: RANK[c], default=None)
    ag = max((m["ag"] for m in ms if m["code"] == worst and m["ag"]), key=lambda a: a[0] / a[1], default=None) if worst else None
    return {"cape": agg("cape", max), "wind": agg("wind", max), "gust": agg("gust", max), "temp": agg("temp", lambda v: sum(v) / len(v)),
            "lo": agg("lo", max), "mi": agg("mi", max), "hi": agg("hi", max), "base": agg("base", min), "precip": agg("precip", max), "code": worst, "ag": ag,
            "vis": agg("vis", min), "tmin": agg("tmin", min), "spr": agg("spr", min), "pprev": 0}


def map_data(points, sat, grid=None, apdata=None, extra=None):
    d = _map_data0(points, sat, grid, apdata)
    d["aps"] = {k: [v[0], v[1]] for k, v in {**AIRPORT_MENU, "LIRU": CENTER}.items()}
    d["mi"] = {"name": MODEL_NAMES.get(GRID_MODEL, GRID_MODEL), "n": len(MM.get("ids") or [])}
    d["gm"] = GRID_MODEL
    bd = swll_conf().get("bounds")
    if bd and len(bd) == 4 and (extra or {}).get("swl"):
        d["swll"] = {"c": extra["swl"], "b": [float(v) for v in bd], "k": swll_conf().get("clip")}
    if extra:
        d.update(extra)
    return d


def risk_html():
    """Risk assessment meteo: osservazioni dal vivo + stima del cruscotto."""
    Q = []
    O = [(("Che nubi vedi?", "What clouds do you see?", "Quels nuages voyez-vous ?", "¿Qué nubes ve?"), [
            (0, 0, ("Cielo sereno o nubi alte sottili", "Clear sky or thin high cloud", "Ciel dégagé ou cirrus fins", "Cielo despejado o nubes altas finas")),
            (0, 0, ("Cumuli piccoli e sparsi (humilis)", "Small scattered cumulus (humilis)", "Petits cumulus épars (humilis)", "Pequeños cúmulos dispersos (humilis)")),
            (2, 0, ("Strati bassi o nubi frastagliate sotto la base", "Low stratus or ragged cloud under the base", "Stratus bas ou nuages déchiquetés sous la base", "Estratos bajos o nubes deshilachadas bajo la base")),
            (3, 0, ("Cumuli che crescono in verticale (TCU)", "Towering cumulus growing vertically (TCU)", "Cumulus en développement vertical (TCU)", "Cúmulos con gran desarrollo vertical (TCU)")),
            (6, 2, ("Cumulonembi, incudine o nubi molto scure", "Cumulonimbus, anvil or very dark cloud", "Cumulonimbus, enclume ou nuages très sombres", "Cumulonimbos, yunque o nubes muy oscuras"))]),
         (("Quanto si muovono le nubi?", "How fast are the clouds moving?", "À quelle vitesse bougent les nuages ?", "¿Con qué rapidez se mueven las nubes?"), [
            (0, 0, ("Quasi ferme", "Almost still", "Presque immobiles", "Casi quietas")),
            (0, 0, ("Lente", "Slow", "Lent", "Lento")),
            (1, 0, ("Veloci", "Fast", "Rapide", "Rápido")),
            (2, 0, ("Molto veloci, cambiano a vista d'occhio", "Very fast, changing before your eyes", "Très rapide, changent à vue d'œil", "Muy rápido, cambian a ojos vistas"))]),
         (("Il tempo ti sembra…", "Does the weather look…", "La météo vous semble…", "El tiempo le parece…"), [
            (0, 0, ("Stabile o in miglioramento", "Stable or improving", "Stable ou en amélioration", "Estable o mejorando")),
            (2, 0, ("In lento peggioramento", "Slowly worsening", "En lente dégradation", "Empeorando lentamente")),
            (4, 0, ("In peggioramento netto", "Clearly worsening", "En nette dégradation", "Empeorando claramente")),
            (6, 2, ("Si sta chiudendo in fretta", "Closing in fast", "Se dégrade rapidement", "Cerrándose rápidamente"))]),
         (("Cosa c'è nella direzione da cui arriva il tempo?", "What is in the direction the weather is coming from?", "Que voit-on dans la direction d'où vient le temps ?", "¿Qué hay en la dirección de donde viene el tiempo?"), [
            (0, 0, ("Cielo libero", "Clear sky", "Ciel dégagé", "Cielo libre")),
            (1, 0, ("Nubi in aumento", "Increasing cloud", "Nuages en augmentation", "Nubes en aumento")),
            (4, 0, ("Nubi scure o pioggia in avvicinamento", "Dark cloud or rain approaching", "Nuages sombres ou pluie qui approche", "Nubes oscuras o lluvia acercándose")),
            (6, 2, ("Lampi, tuoni o rovescio visibile", "Lightning, thunder or visible shower", "Éclairs, tonnerre ou averse visible", "Relámpagos, truenos o chubasco visible"))]),
         (("Visibilità", "Visibility", "Visibilité", "Visibilidad"), [
            (0, 0, ("Ottima (oltre 10 km)", "Excellent (over 10 km)", "Excellente (plus de 10 km)", "Excelente (más de 10 km)")),
            (0, 0, ("Buona (5-10 km)", "Good (5-10 km)", "Bonne (5-10 km)", "Buena (5-10 km)")),
            (3, 0, ("Ridotta (1,5-5 km)", "Reduced (1.5-5 km)", "Réduite (1,5-5 km)", "Reducida (1,5-5 km)")),
            (6, 2, ("Scarsa (meno di 1,5 km) o nebbia", "Poor (under 1.5 km) or fog", "Faible (moins de 1,5 km) ou brouillard", "Escasa (menos de 1,5 km) o niebla"))]),
         (("Pioggia", "Rain", "Pluie", "Lluvia"), [
            (0, 0, ("Nessuna", "None", "Aucune", "Ninguna")),
            (0, 0, ("Debole o gocce", "Light or drizzle", "Faible ou bruine", "Débil o llovizna")),
            (2, 0, ("Moderata", "Moderate", "Modérée", "Moderada")),
            (5, 1, ("Forte o rovescio", "Heavy or shower", "Forte ou averse", "Fuerte o chubasco"))]),
         (("Vento a terra (manica a vento, alberi)", "Wind on the ground (windsock, trees)", "Vent au sol (manche à air, arbres)", "Viento en tierra (manga, árboles)"), [
            (0, 0, ("Leggero e costante", "Light and steady", "Léger et constant", "Ligero y constante")),
            (0, 0, ("Moderato", "Moderate", "Modéré", "Moderado")),
            (2, 0, ("Forte o a raffiche, manica che oscilla", "Strong or gusty, windsock swinging", "Fort ou en rafales, manche qui oscille", "Fuerte o racheado, manga oscilando")),
            (5, 1, ("Molto forte, difficile stare in piedi", "Very strong, hard to stand", "Très fort, difficile de tenir debout", "Muy fuerte, difícil mantenerse en pie"))]),
         (("Condizione della pista", "Runway condition", "État de la piste", "Estado de la pista"), [
            (0, 0, ("Asciutta", "Dry", "Sèche", "Seca")),
            (0, 0, ("Umida", "Damp", "Humide", "Húmeda")),
            (1, 0, ("Bagnata", "Wet", "Mouillée", "Mojada")),
            (5, 1, ("Pozzanghere, ghiaccio, fango o detriti", "Puddles, ice, mud or debris", "Flaques, glace, boue ou débris", "Charcos, hielo, barro o residuos"))]),
         (("Differenza tra temperatura e punto di rugiada", "Temperature minus dew point spread", "Écart température - point de rosée", "Diferencia temperatura - punto de rocío"), [
            (0, 0, ("Oltre 5 °C", "Over 5 °C", "Plus de 5 °C", "Más de 5 °C")),
            (0, 0, ("3-5 °C", "3-5 °C", "3-5 °C", "3-5 °C")),
            (2, 0, ("Meno di 3 °C (nubi basse o foschia probabili)", "Under 3 °C (low cloud or mist likely)", "Moins de 3 °C (nuages bas ou brume probables)", "Menos de 3 °C (probables nubes bajas o neblina)"))]),
         (("Aria in volo (da chi è già in aria o dall'esperienza)", "Air in flight (from other pilots or experience)", "Air en vol (d'après les autres pilotes ou l'expérience)", "Aire en vuelo (según otros pilotos o la experiencia)"), [
            (0, 0, ("Calma", "Smooth", "Calme", "Tranquila")),
            (1, 0, ("Termiche o turbolenza moderata", "Thermals or moderate turbulence", "Thermiques ou turbulence modérée", "Térmicas o turbulencia moderada")),
            (5, 0, ("Turbolenza forte o riferita come brutta", "Strong turbulence or reported as bad", "Forte turbulence ou signalée mauvaise", "Turbulencia fuerte o notificada como mala"))]),
         (("Rispetto alla previsione", "Compared with the forecast", "Par rapport à la prévision", "Respecto a la previsión"), [
            (0, 0, ("Corrisponde", "Matches", "Correspond", "Coincide")),
            (2, 0, ("Peggio di quanto previsto", "Worse than forecast", "Pire que prévu", "Peor de lo previsto"))])]
    O += [(("Altezza della base delle nubi (a vista o dal METAR)", "Cloud base height (by eye or from the METAR)", "Hauteur de la base des nuages (à vue ou METAR)", "Altura de la base de nubes (a ojo o METAR)"), [
            (0, 0, ("Oltre 3000 ft", "Above 3000 ft", "Plus de 3000 ft", "Más de 3000 ft")),
            (1, 0, ("2000-3000 ft", "2000-3000 ft", "2000-3000 ft", "2000-3000 ft")),
            (2, 0, ("1200-2000 ft", "1200-2000 ft", "1200-2000 ft", "1200-2000 ft")),
            (4, 0, ("800-1200 ft", "800-1200 ft", "800-1200 ft", "800-1200 ft")),
            (6, 1, ("Sotto 800 ft", "Below 800 ft", "Sous 800 ft", "Por debajo de 800 ft"))]),
          (("Copertura del cielo", "Sky cover", "Couverture du ciel", "Cobertura del cielo"), [
            (0, 0, ("Poche nubi o sparse (fino a 4/8)", "Few or scattered cloud (up to 4/8)", "Peu de nuages ou épars (jusqu'à 4/8)", "Pocas nubes o dispersas (hasta 4/8)")),
            (1, 0, ("Molto nuvoloso (5-7/8)", "Broken (5-7/8)", "Très nuageux (5-7/8)", "Muy nuboso (5-7/8)")),
            (2, 0, ("Coperto (8/8)", "Overcast (8/8)", "Couvert (8/8)", "Cubierto (8/8)"))]),
          (("Rilievi della zona (Soratte, Lucretili, Monti Albani, Cimini)", "Nearby terrain (Soratte, Lucretili, Alban Hills, Cimini)", "Relief proche (Soratte, Lucretili, monts Albains, Cimini)", "Relieve cercano (Soratte, Lucretili, Colli Albanos, Cimini)"), [
            (0, 0, ("Liberi dalle nubi", "Clear of cloud", "Dégagés de nuages", "Libres de nubes")),
            (2, 0, ("Cime in parte coperte", "Summits partly covered", "Sommets en partie couverts", "Cimas parcialmente cubiertas")),
            (4, 0, ("Rilievi coperti dalle nubi", "Terrain covered by cloud", "Relief couvert par les nuages", "Relieve cubierto por las nubes"))]),
          (("Orizzonte e riferimenti a terra", "Horizon and ground references", "Horizon et repères au sol", "Horizonte y referencias en tierra"), [
            (0, 0, ("Orizzonte netto, riferimenti chiari", "Sharp horizon, clear references", "Horizon net, repères clairs", "Horizonte nítido, referencias claras")),
            (2, 0, ("Orizzonte sfumato da foschia", "Horizon blurred by haze", "Horizon estompé par la brume", "Horizonte difuso por neblina")),
            (5, 1, ("Orizzonte non distinguibile", "Horizon not distinguishable", "Horizon indiscernable", "Horizonte no distinguible"))]),
          (("Temperatura esterna (ghiaccio e carburatore)", "Outside temperature (icing and carburettor)", "Température extérieure (givrage et carburateur)", "Temperatura exterior (hielo y carburador)"), [
            (0, 0, ("Sopra 20 °C", "Above 20 °C", "Plus de 20 °C", "Más de 20 °C")),
            (1, 0, ("Tra 10 e 20 °C, aria umida", "Between 10 and 20 °C, humid air", "Entre 10 et 20 °C, air humide", "Entre 10 y 20 °C, aire húmedo")),
            (2, 0, ("Tra 0 e 10 °C", "Between 0 and 10 °C", "Entre 0 et 10 °C", "Entre 0 y 10 °C")),
            (4, 0, ("Intorno o sotto 0 °C", "Around or below 0 °C", "Autour de ou sous 0 °C", "Alrededor de o bajo 0 °C"))]),
          (("Vento rispetto alla pista in uso", "Wind relative to the runway in use", "Vent par rapport à la piste en service", "Viento respecto a la pista en uso"), [
            (0, 0, ("Quasi in direzione della pista", "Almost aligned with the runway", "Presque dans l'axe de la piste", "Casi alineado con la pista")),
            (1, 0, ("Traverso lieve", "Light crosswind", "Vent traversier léger", "Viento cruzado ligero")),
            (2, 0, ("Dalla coda", "Tailwind", "Vent arrière", "Viento de cola")),
            (4, 0, ("Traverso marcato", "Strong crosswind", "Fort vent traversier", "Viento cruzado fuerte"))]),
          (("Come cambia il vento nell'ultima ora", "How the wind changed in the last hour", "Évolution du vent depuis une heure", "Cómo ha cambiado el viento en la última hora"), [
            (0, 0, ("Stabile", "Steady", "Stable", "Estable")),
            (1, 0, ("In rinforzo lento", "Slowly increasing", "En renforcement lent", "Aumentando lentamente")),
            (3, 0, ("Girato o in rinforzo deciso", "Veered or increasing sharply", "Tourné ou en net renforcement", "Rolado o aumentando con fuerza"))]),
          (("Eco radar vicini (scheda Aeroporti)", "Radar echoes nearby (Airports tab)", "Échos radar proches (onglet Aéroports)", "Ecos de radar cercanos (pestaña Aeropuertos)"), [
            (0, 0, ("Nessun eco entro 50 NM", "No echoes within 50 NM", "Aucun écho dans 50 NM", "Sin ecos en 50 NM")),
            (2, 0, ("Echi deboli lontani o che si allontanano", "Weak distant echoes or moving away", "Échos faibles lointains ou qui s'éloignent", "Ecos débiles lejanos o alejándose")),
            (4, 0, ("Echi in avvicinamento verso LIRU", "Echoes approaching LIRU", "Échos qui approchent de LIRU", "Ecos acercándose a LIRU"))]),
          (("Segnalazioni di altri piloti o dell'ATC", "Reports from other pilots or ATC", "Comptes rendus d'autres pilotes ou de l'ATC", "Informes de otros pilotos o ATC"), [
            (0, 0, ("Nessuna segnalazione particolare", "Nothing unusual reported", "Rien de particulier signalé", "Nada especial notificado")),
            (2, 0, ("Qualcuno ha rinunciato o è rientrato per il meteo", "Someone cancelled or returned because of weather", "Quelqu'un a renoncé ou est rentré pour la météo", "Alguien canceló o regresó por el tiempo")),
            (4, 0, ("Segnalati peggioramenti, turbolenza o ghiaccio", "Deterioration, turbulence or icing reported", "Dégradation, turbulence ou givrage signalés", "Notificados empeoramiento, turbulencia o engelamiento"))]),
          (("Meteo lungo la rotta e a destinazione o alternato", "Weather along the route and at destination or alternate", "Météo sur la route et à destination ou dégagement", "Tiempo en ruta y en destino o alternativo"), [
            (0, 0, ("Simile o migliore di dove sono", "Similar or better than here", "Semblable ou meilleur qu'ici", "Similar o mejor que aquí")),
            (2, 0, ("Non lo so", "I don't know", "Je ne sais pas", "No lo sé")),
            (4, 0, ("Peggiore, con nubi basse o fenomeni", "Worse, with low cloud or phenomena", "Pire, avec nuages bas ou phénomènes", "Peor, con nubes bajas o fenómenos"))])]
    TP = [('Nubi in forte crescita verticale possono indicare uno sviluppo temporalesco: di solito si tende a tenere le distanze dalle nubi sviluppate e a considerare le ore prima del loro sviluppo.', 'Strongly growing vertical clouds can point to thunderstorm development: one usually keeps clear of developed clouds and considers the hours before they build.', "Des nuages à forte croissance verticale peuvent indiquer un développement orageux : on s'écarte en général des nuages développés et on considère les heures avant leur formation.", 'Las nubes de fuerte crecimiento vertical pueden indicar desarrollo tormentoso: en general se mantiene la distancia de las nubes desarrolladas y se consideran las horas previas.'), ('Nubi che si muovono in fretta suggeriscono vento in quota e situazione che cambia rapidamente: può essere utile ricontrollare il meteo più spesso.', 'Fast-moving clouds suggest wind aloft and a quickly changing situation: it may help to check the weather more often.', 'Des nuages rapides suggèrent du vent en altitude et une situation qui change vite : il peut être utile de vérifier la météo plus souvent.', 'Las nubes rápidas sugieren viento en altura y una situación que cambia deprisa: puede ser útil revisar el tiempo con más frecuencia.'), ("Se il tempo sta peggiorando, è un elemento che può portare a pensare in anticipo a come modulare l'attività e a quali condizioni la interromperebbero.", 'If the weather is worsening, it can prompt thinking ahead about how to adjust the activity and which conditions would end it.', "Si le temps se dégrade, cela peut inviter à réfléchir à l'avance à la façon d'adapter l'activité et aux conditions qui y mettraient fin.", 'Si el tiempo empeora, puede llevar a pensar con antelación cómo modular la actividad y qué condiciones la terminarían.'), ('Un fenomeno che si avvicina lascia meno margine: può essere utile stimare con prudenza quando arriva e tenerne conto nelle scelte.', 'An approaching phenomenon leaves less margin: it may help to estimate cautiously when it arrives and take it into account.', "Un phénomène qui approche laisse moins de marge : il peut être utile d'estimer avec prudence son arrivée et d'en tenir compte.", 'Un fenómeno que se acerca deja menos margen: puede ser útil estimar con prudencia cuándo llega y tenerlo en cuenta.'), ('Con visibilità ridotta mantenere i riferimenti a terra diventa più difficile: è un elemento da confrontare con i minimi noti.', 'With reduced visibility keeping ground references is harder: it is something to compare with the known minima.', 'Avec une visibilité réduite, garder les repères au sol est plus difficile : élément à comparer aux minimas connus.', 'Con visibilidad reducida mantener las referencias en tierra es más difícil: es un elemento a comparar con los mínimos conocidos.'), ('La pioggia può ridurre visibilità e aderenza: può essere utile ricordare che le condizioni cambiano spesso rapidamente quando passa un rovescio.', 'Rain can reduce visibility and braking action: it may help to remember that conditions often change quickly once a shower passes.', "La pluie peut réduire visibilité et adhérence : il peut être utile de se rappeler que les conditions changent souvent vite après le passage d'une averse.", 'La lluvia puede reducir visibilidad y adherencia: puede ser útil recordar que las condiciones cambian a menudo rápidamente cuando pasa un chubasco.'), ("Vento forte o a raffiche aumenta il carico di lavoro: può essere utile confrontarlo con i tuoi limiti e con quelli dell'aeromobile.", 'Strong or gusty wind increases workload: it may help to compare it with your limits and those of the aircraft.', "Un vent fort ou en rafales augmente la charge de travail : il peut être utile de le comparer à vos limites et à celles de l'avion.", 'Viento fuerte o racheado aumenta la carga de trabajo: puede ser útil compararlo con sus límites y los de la aeronave.'), ('Una pista bagnata o contaminata cambia le prestazioni: può essere utile ricordarlo nelle valutazioni di decollo e atterraggio.', 'A wet or contaminated runway changes performance: it may help to keep this in mind when assessing take-off and landing.', "Une piste mouillée ou contaminée modifie les performances : il peut être utile d'en tenir compte pour le décollage et l'atterrissage.", 'Una pista mojada o contaminada cambia las prestaciones: puede ser útil tenerlo en cuenta en despegue y aterrizaje.'), ('Temperatura e punto di rugiada vicini possono favorire nubi basse o nebbia: può essere utile guardare anche il TAF.', 'Temperature and dew point close together can favour low cloud or fog: it may help to look at the TAF too.', 'Température et point de rosée proches peuvent favoriser nuages bas ou brouillard : il peut être utile de consulter aussi le TAF.', 'Temperatura y punto de rocío cercanos pueden favorecer nubes bajas o niebla: puede ser útil consultar también el TAF.'), ("La turbolenza può essere più sentita sui rilievi e nelle ore più calde: può essere utile tenerne conto nella scelta dell'orario e della zona.", 'Turbulence can be stronger over terrain and in the warmer hours: it may help to take this into account for time and area.', "La turbulence peut être plus marquée sur le relief et aux heures chaudes : il peut être utile d'en tenir compte pour l'horaire et la zone.", 'La turbulencia puede notarse más sobre el relieve y en las horas cálidas: puede ser útil tenerlo en cuenta para el horario y la zona.'), ('Se la situazione reale è peggiore della previsione, conta di più ciò che vedi: può essere utile ricontrollare METAR e TAF.', 'If the real situation is worse than the forecast, what you see counts more: it may help to re-check METAR and TAF.', 'Si la situation réelle est pire que la prévision, ce que vous voyez compte davantage : il peut être utile de revérifier METAR et TAF.', 'Si la situación real es peor que la previsión, cuenta más lo que ve: puede ser útil volver a revisar METAR y TAF.'), ("Una base delle nubi bassa riduce lo spazio disponibile: può essere utile confrontarla con i minimi e con le richieste dell'attività.", 'A low cloud base reduces the space available: it may help to compare it with the minima and with what the activity requires.', "Une base de nuages basse réduit l'espace disponible : il peut être utile de la comparer aux minimas et aux exigences de l'activité.", 'Una base de nubes baja reduce el espacio disponible: puede ser útil compararla con los mínimos y con lo que requiere la actividad.'), ("Con cielo coperto c'è meno luce e l'orizzonte è meno definito: può essere utile osservare come cambia la base nelle ore successive.", 'With overcast sky there is less light and a less defined horizon: it may help to watch how the base changes in the following hours.', "Par ciel couvert il y a moins de lumière et un horizon moins net : il peut être utile d'observer l'évolution de la base dans les heures suivantes.", 'Con cielo cubierto hay menos luz y un horizonte menos definido: puede ser útil observar cómo cambia la base en las horas siguientes.'), ('Con rilievi coperti va ricordato che le nubi possono arrivare più basse di quanto sembri: può essere utile mantenere ampi margini dal terreno.', 'With covered terrain, note that clouds can be lower than they look: it may help to keep generous margins from the ground.', "Avec un relief couvert, notez que les nuages peuvent être plus bas qu'il n'y paraît : il peut être utile de garder de larges marges avec le sol.", 'Con relieve cubierto cabe señalar que las nubes pueden estar más bajas de lo que parece: puede ser útil mantener amplios márgenes con el terreno.'), ('Un orizzonte poco chiaro rende più facile perdere i riferimenti: può essere utile valutare se la situazione sta migliorando o peggiorando.', 'An unclear horizon makes it easier to lose references: it may help to judge whether things are improving or getting worse.', "Un horizon peu net facilite la perte des repères : il peut être utile de juger si la situation s'améliore ou se dégrade.", 'Un horizonte poco claro facilita perder las referencias: puede ser útil valorar si la situación mejora o empeora.'), ('Con temperatura bassa o aria umida possono esserci ghiaccio o carburatore: può essere utile ripassare le indicazioni del manuale.', 'With low temperature or humid air there may be icing or carburettor ice: it may help to review the manual guidance.', 'Avec température basse ou air humide, givrage ou givre au carburateur sont possibles : il peut être utile de relire les indications du manuel.', 'Con temperatura baja o aire húmedo puede haber hielo o hielo en el carburador: puede ser útil repasar las indicaciones del manual.'), ('Un vento non allineato alla pista richiede attenzione: può essere utile confrontare la componente al traverso con i tuoi limiti.', 'A wind not aligned with the runway needs attention: it may help to compare the crosswind component with your limits.', "Un vent non aligné avec la piste demande de l'attention : il peut être utile de comparer la composante traversière à vos limites.", 'Un viento no alineado con la pista requiere atención: puede ser útil comparar la componente cruzada con sus límites.'), ('Se il vento sta cambiando, la situazione può evolvere in fretta: può essere utile osservare la manica a vento con attenzione.', 'If the wind is changing, the situation can evolve quickly: it may help to watch the windsock carefully.', "Si le vent change, la situation peut évoluer vite : il peut être utile d'observer attentivement la manche à air.", 'Si el viento está cambiando, la situación puede evolucionar rápido: puede ser útil observar con atención la manga de viento.'), ('Echi radar in avvicinamento possono indicare precipitazioni in arrivo: può essere utile stimare con prudenza i tempi e tenerne conto.', 'Radar echoes approaching can mean precipitation on the way: it may help to estimate timing cautiously and take it into account.', "Des échos radar qui approchent peuvent indiquer des précipitations à venir : il peut être utile d'estimer prudemment les délais et d'en tenir compte.", 'Ecos de radar que se acercan pueden indicar precipitación en camino: puede ser útil estimar con prudencia los tiempos y tenerlo en cuenta.'), ("Le segnalazioni di altri possono dare informazioni preziose: può essere utile chiedere dettagli e confrontarsi con l'istruttore.", 'Reports from others can give valuable information: it may help to ask for details and talk with the instructor.', "Les comptes rendus d'autres personnes donnent des informations précieuses : il peut être utile de demander des détails et d'en parler avec l'instructeur.", 'Los informes de otros pueden dar información valiosa: puede ser útil pedir detalles y consultar con el instructor.'), ('Se il tempo lungo la rotta o a destinazione è peggiore, può essere utile ricontrollare METAR e TAF e pensare in anticipo alle alternative.', 'If the weather along the route or at the destination is worse, it may help to re-check METAR and TAF and think ahead about alternatives.', "Si le temps sur la route ou à destination est pire, il peut être utile de revérifier METAR et TAF et de penser à l'avance aux alternatives.", 'Si el tiempo en ruta o destino es peor, puede ser útil volver a revisar METAR y TAF y pensar con antelación en alternativas.')]
    tipsh = "".join(f'<div class="ratip" data-q="{i}" style="display:none">' + T4(*t) + "</div>" for i, t in enumerate(TP))
    TPA = [(0, ("Nel circuito, la presenza di cumuli in crescita sull'aeroporto è un elemento da valutare con attenzione.", 'In the circuit, towering cumulus over the airport is something to weigh carefully.', "En circuit, des cumulus en développement sur l'aérodrome sont à évaluer avec attention.", 'En circuito, los cúmulos en desarrollo sobre el aeródromo son algo a valorar con atención.'), ('In zona, può essere utile osservare quali settori sono più interessati dallo sviluppo delle nubi.', 'In the area, it may help to notice which sectors are most affected by cloud development.', 'En zone, il peut être utile de repérer quels secteurs sont les plus touchés par le développement des nuages.', 'En la zona, puede ser útil observar qué sectores están más afectados por el desarrollo de nubes.'), ('In navigazione, può essere utile pensare in anticipo a come tenersi a distanza dalle nubi sviluppate lungo la rotta.', 'On navigation, it may help to think ahead about how to keep clear of developed clouds along the route.', "En navigation, il peut être utile de réfléchir à l'avance à la façon de rester à l'écart des nuages développés sur la route.", 'En navegación, puede ser útil pensar con antelación cómo mantenerse alejado de las nubes desarrolladas en la ruta.')), (2, ('Il circuito permette di rientrare rapidamente: può essere utile tenerne conto se la tendenza è in peggioramento.', 'The circuit allows a quick return: it may help to bear this in mind if the trend is worsening.', "Le circuit permet un retour rapide : il peut être utile d'en tenir compte si la tendance se dégrade.", 'El circuito permite regresar rápido: puede ser útil tenerlo en cuenta si la tendencia empeora.'), ('In zona può essere utile ricordare quanto tempo serve per tornare in aeroporto se le condizioni cambiano.', 'In the area it may help to remember how long it takes to get back if conditions change.', 'En zone il peut être utile de se rappeler le temps nécessaire pour revenir si les conditions changent.', 'En la zona puede ser útil recordar cuánto se tarda en volver si cambian las condiciones.'), ('In navigazione, con una tendenza in peggioramento, può essere utile ragionare in anticipo su alternative e punti di decisione.', 'On navigation, with a worsening trend, it may help to think ahead about alternatives and decision points.', "En navigation, avec une tendance qui se dégrade, il peut être utile de réfléchir à l'avance aux alternatives et points de décision.", 'En navegación, con tendencia a empeorar, puede ser útil pensar con antelación en alternativas y puntos de decisión.')), (3, ('Se il tempo arriva da una direzione precisa, può essere utile osservare come si rapporta al circuito.', 'If the weather comes from a specific direction, it may help to see how it relates to the circuit.', "Si le temps vient d'une direction précise, il peut être utile de voir comment il se situe par rapport au circuit.", 'Si el tiempo llega de una dirección concreta, puede ser útil ver cómo se relaciona con el circuito.'), ('In zona può essere utile tenere presente da quale lato arriva il tempo quando si sceglie dove lavorare.', 'In the area it may help to keep in mind which side the weather comes from when choosing where to work.', "En zone il peut être utile de garder à l'esprit de quel côté vient le temps pour choisir où travailler.", 'En la zona puede ser útil tener presente de qué lado llega el tiempo al elegir dónde trabajar.'), ('In navigazione può essere utile confrontare la direzione del tempo con quella della rotta.', "On navigation it may help to compare the weather's direction with that of the route.", 'En navigation il peut être utile de comparer la direction du temps à celle de la route.', 'En navegación puede ser útil comparar la dirección del tiempo con la de la ruta.')), (4, ('Nel circuito può essere utile verificare di avere sempre buoni riferimenti visivi.', 'In the circuit it may help to check that you always have good visual references.', 'En circuit il peut être utile de vérifier que vous avez toujours de bons repères visuels.', 'En circuito puede ser útil comprobar que siempre hay buenas referencias visuales.'), ('In zona può essere utile ricordare che le manovre richiedono buoni riferimenti a terra.', 'In the area it may help to remember that manoeuvres need good ground references.', 'En zone il peut être utile de se rappeler que les manœuvres demandent de bons repères au sol.', 'En la zona puede ser útil recordar que las maniobras requieren buenas referencias en tierra.'), ('In navigazione la visibilità ridotta può rendere più difficile riconoscere i punti lungo la rotta.', 'On navigation reduced visibility can make it harder to identify points along the route.', "En navigation une visibilité réduite peut rendre plus difficile l'identification des points sur la route.", 'En navegación la visibilidad reducida puede dificultar reconocer los puntos de la ruta.')), (5, ('Con la pioggia può essere utile ricordare che pista bagnata e visibilità cambiano le condizioni del circuito.', 'With rain it may help to remember that a wet runway and visibility change circuit conditions.', 'Avec la pluie il peut être utile de se rappeler que piste mouillée et visibilité changent les conditions du circuit.', 'Con lluvia puede ser útil recordar que pista mojada y visibilidad cambian las condiciones del circuito.'), ('In zona la pioggia può far perdere riferimenti: può essere utile osservare come evolve il rovescio.', 'In the area rain can cause loss of references: it may help to watch how the shower evolves.', "En zone la pluie peut faire perdre les repères : il peut être utile d'observer l'évolution de l'averse.", 'En la zona la lluvia puede hacer perder referencias: puede ser útil observar cómo evoluciona el chubasco.'), ('In navigazione può essere utile ragionare in anticipo su come muoversi rispetto alle celle di pioggia.', 'On navigation it may help to think ahead about how to move relative to the rain cells.', "En navigation il peut être utile de réfléchir à l'avance à la façon de se positionner par rapport aux cellules de pluie.", 'En navegación puede ser útil pensar con antelación cómo moverse respecto a las celdas de lluvia.')), (6, ('Il vento forte può rendere più impegnativi decollo e atterraggio: può essere utile confrontarlo con i propri limiti.', 'Strong wind can make take-off and landing more demanding: it may help to compare it with your own limits.', 'Un vent fort peut rendre décollage et atterrissage plus exigeants : il peut être utile de le comparer à vos propres limites.', 'El viento fuerte puede hacer más exigentes despegue y aterrizaje: puede ser útil compararlo con los propios límites.'), ("In zona il vento può spostare l'area di lavoro: può essere utile tenerne conto.", 'In the area wind can shift the work area: it may help to keep this in mind.', "En zone le vent peut déplacer la zone de travail : il peut être utile d'en tenir compte.", 'En la zona el viento puede desplazar el área de trabajo: puede ser útil tenerlo en cuenta.'), ('In navigazione il vento in quota influisce su tempi e carburante: può essere utile ricontrollarlo.', 'On navigation wind aloft affects times and fuel: it may help to re-check it.', 'En navigation le vent en altitude influe sur temps et carburant : il peut être utile de le revérifier.', 'En navegación el viento en altura influye en tiempos y combustible: puede ser útil volver a comprobarlo.')), (7, ("Una pista bagnata o contaminata può cambiare il tipo di attività adatto al circuito: può essere utile parlarne con l'istruttore.", 'A wet or contaminated runway can change which activity suits the circuit: it may help to discuss it with the instructor.', "Une piste mouillée ou contaminée peut changer le type d'activité adapté au circuit : il peut être utile d'en parler avec l'instructeur.", 'Una pista mojada o contaminada puede cambiar qué actividad è opportuno en el circuito: puede ser útil hablarlo con el instructor.'), ('Può essere utile ricordare che le condizioni della pista contano anche al rientro.', 'It may help to remember that runway condition also matters on return.', "Il peut être utile de se rappeler que l'état de la piste compte aussi au retour.", 'Puede ser útil recordar que el estado de la pista también cuenta al regreso.'), ('Può essere utile considerare lo stato delle piste di partenza, arrivo e alternato.', 'It may help to consider the state of departure, arrival and alternate runways.', "Il peut être utile de considérer l'état des pistes de départ, d'arrivée et de dégagement.", 'Puede ser útil considerar el estado de las pistas de salida, llegada y alternativo.')), (11, ('Per il circuito la base delle nubi è un elemento importante: può essere utile confrontarla con ciò che si usa abitualmente.', 'For the circuit the cloud base matters: it may help to compare it with what you normally use.', 'Pour le circuit la base des nuages est importante : il peut être utile de la comparer à ce que vous utilisez habituellement.', 'Para el circuito la base de nubes es importante: puede ser útil compararla con lo que se usa habitualmente.'), ('Le manovre in zona richiedono più spazio verticale: può essere utile confrontare la base con le quote che servono.', 'Manoeuvres in the area need more vertical room: it may help to compare the base with the heights needed.', "Les manœuvres en zone demandent plus d'espace vertical : il peut être utile de comparer la base aux hauteurs nécessaires.", 'Las maniobras en la zona requieren más espacio vertical: puede ser útil comparar la base con las alturas necesarias.'), ('In navigazione può essere utile confrontare la base con le quote minime lungo la rotta.', 'On navigation it may help to compare the base with minimum altitudes along the route.', 'En navigation il peut être utile de comparer la base aux altitudes minimales sur la route.', 'En navegación puede ser útil comparar la base con las altitudes mínimas de la ruta.')), (13, ('Il circuito è più lontano dai rilievi, ma può essere utile tenere comunque presente dove sono le nubi sui monti vicini.', 'The circuit is farther from terrain, but it may help to keep track of where cloud sits on nearby hills.', "Le circuit est plus éloigné du relief, mais il peut être utile de garder à l'œil où se trouvent les nuages sur les reliefs proches.", 'El circuito está más lejos del relieve, pero puede ser útil tener presente dónde hay nubes en los montes cercanos.'), ('In alcuni settori i rilievi sono più vicini: può essere utile tenerne conto nella scelta di dove lavorare.', 'In some sectors terrain is closer: it may help to consider this when choosing where to work.', "Dans certains secteurs le relief est plus proche : il peut être utile d'en tenir compte pour choisir où travailler.", 'En algunos sectores el relieve está más cerca: puede ser útil tenerlo en cuenta al elegir dónde trabajar.'), ('Può essere utile ripassare le quote di sicurezza sui rilievi lungo la rotta.', 'It may help to review safe altitudes over terrain along the route.', 'Il peut être utile de revoir les altitudes de sécurité sur le relief le long de la route.', 'Puede ser útil repasar las altitudes de seguridad sobre el relieve en la ruta.')), (15, ('In circuito può essere utile ricordare le indicazioni del manuale sul carburatore con aria fredda e umida.', 'In the circuit it may help to recall the manual guidance on carburettor with cold humid air.', 'En circuit il peut être utile de se rappeler les indications du manuel sur le carburateur par air froid et humide.', 'En circuito puede ser útil recordar las indicaciones del manual sobre el carburador con aire frío y húmedo.'), ('In zona può essere utile prestare attenzione ai segnali di ghiaccio in carburatore.', 'In the area it may help to pay attention to signs of carburettor ice.', 'En zone il peut être utile de prêter attention aux signes de givre au carburateur.', 'En la zona puede ser útil prestar atención a señales de hielo en el carburador.'), ('Su tratte più lunghe può essere utile guardare temperatura e zero termico lungo la rotta.', 'On longer legs it may help to look at temperature and freezing level along the route.', 'Sur des tronçons plus longs il peut être utile de regarder température et isotherme 0 °C sur la route.', 'En tramos más largos puede ser útil mirar temperatura e isoterma 0 °C en la ruta.')), (16, ('Con vento al traverso può essere utile confrontarlo con i propri limiti e valutare quale pista è più adatta.', 'With crosswind it may help to compare it with your limits and consider which runway suits best.', 'Avec vent traversier il peut être utile de le comparer à vos limites et de voir quelle piste convient le mieux.', 'Con viento cruzado puede ser útil compararlo con sus límites y valorar qué pista è opportuno más.'), ('Può essere utile pensare al vento anche sulla pista del rientro.', 'It may help to think about the wind on the return runway too.', 'Il peut être utile de penser aussi au vent sur la piste de retour.', 'Puede ser útil pensar también en el viento en la pista de regreso.'), ('Può essere utile controllare il vento sulle piste di arrivo e alternato.', 'It may help to check the wind on arrival and alternate runways.', "Il peut être utile de vérifier le vent sur les pistes d'arrivée et de dégagement.", 'Puede ser útil comprobar el viento en las pistas de llegada y alternativo.')), (20, ('Nel circuito resti vicino al campo: può essere utile concentrarsi su come evolve il meteo sopra LIRU.', 'In the circuit you stay near the field: it may help to focus on how the weather evolves over LIRU.', "En circuit vous restez près du terrain : il peut être utile de se concentrer sur l'évolution de la météo au-dessus de LIRU.", 'En circuito permanece cerca del campo: puede ser útil concentrarse en cómo evoluciona el tiempo sobre LIRU.'), ("L'area è vicina al campo, ma può essere utile guardare il meteo in tutti i settori che si useranno.", 'The area is near the field, but it may help to look at the weather in all sectors you will use.', 'La zone est proche du terrain, mais il peut être utile de regarder la météo dans tous les secteurs utilisés.', 'El área está cerca del campo, pero puede ser útil mirar el tiempo en todos los sectores que se usarán.'), ('Può essere utile pensare in anticipo a punti di decisione e alternative lungo la rotta.', 'It may help to think ahead about decision points and alternatives along the route.', "Il peut être utile de réfléchir à l'avance aux points de décision et alternatives sur la route.", 'Puede ser útil pensar con antelación en puntos de decisión y alternativas en la ruta.'))]
    tipsh += "".join(f'<div class="ratipa" data-q="{q}" data-k="{k}" style="display:none">' + T4(*t) + "</div>" for q, tg_, cn_, nv_ in TPA for k, t in (("tg", tg_), ("cons", cn_), ("nav", nv_)))
    obody = "<h3>" + T4("Cosa vedi fuori", "What you see outside", "Ce que vous voyez dehors", "Lo que ve fuera") + "</h3>"
    for qi, (qt, opts) in enumerate(O):
        obody += '<div class="raq2"><div class="raqt">' + T4(*qt) + '</div><div class="rao">'
        for w, cr, ot in opts:
            obody += f'<label class="rop o{min(w, 3) if w < 6 else 3}"><input type="radio" name="ro{qi}" data-w="{w}" data-c="{cr}"><span>' + T4(*ot) + "</span></label>"
        obody += "</div></div>"
    body = ""
    for gid, gt, items in Q:
        body += "<h3>" + T4(*gt) + "</h3>"
        for w, cr, qt, mt in items:
            body += (f'<label class="raq"><input type="checkbox" data-w="{w}" data-c="{cr}"><span>' + T4(*qt) + ("  ⚠" if cr else "") + "</span></label>"
                     '<div class="ram">' + T4(*mt) + "</div>")
    res = [("Quadro favorevole: nessun fattore rilevante tra quelli considerati. La valutazione resta all'istruttore.", "Favourable picture: no significant factor among those considered. The assessment rests with the instructor.",
            "Tableau favorable : aucun facteur important parmi ceux considérés. L'évaluation revient à l'instructeur.", "Cuadro favorable: ningún factor relevante entre los considerados. La valoración corresponde al instructor."),
           ("Rischio moderato: alcuni fattori meritano attenzione. Sotto trovi cosa li determina, come elementi a supporto della valutazione dell'istruttore.", "Moderate risk: a few factors deserve attention. Below you find what determines them, as elements supporting the instructor's assessment.",
            "Risque modéré : quelques facteurs méritent attention. Ci-dessous ce qui les détermine, comme éléments à l'appui de l'évaluation de l'instructeur.", "Riesgo moderado: algunos factores merecen atención. Abajo lo que los determina, como elementos de apoyo a la valoración del instructor."),
           ("Rischio alto: i fattori sotto pesano molto nel quadro. Sono elementi a supporto della valutazione dell'istruttore, a cui spetta ogni decisione.", "High risk: the factors below weigh heavily in the picture. They support the instructor's assessment; every decision rests with the instructor.",
            "Risque élevé : les facteurs ci-dessous pèsent lourd dans le tableau. Ils appuient l'évaluation de l'instructeur, à qui revient toute décision.", "Riesgo alto: los factores de abajo pesan mucho en el cuadro. Apoyan la valoración del instructor, a quien corresponde toda decisión."),
           ("Rischio molto alto: il quadro attuale supera i valori che il cruscotto considera prudenziali per questa attività. Sotto i fattori che lo determinano, a supporto della valutazione dell'istruttore, a cui spetta ogni decisione.", "Very high risk: the current picture exceeds the values the dashboard considers prudent for this activity. Below are the factors behind it, supporting the instructor's assessment; every decision rests with the instructor.",
            "Risque très élevé : le tableau actuel dépasse les valeurs que le tableau de bord juge prudentes pour cette activité. Ci-dessous les facteurs en cause, à l'appui de l'évaluation de l'instructeur, à qui revient toute décision.", "Riesgo muy alto: el cuadro actual supera los valores que el panel considera prudentes para esta actividad. Abajo los factores, como apoyo a la valoración del instructor, a quien corresponde toda decisión.")]
    rr = "".join(f'<div class="rar l{i}" data-l="{i}">' + T4(*t) + "</div>" for i, t in enumerate(res))
    names = (("tg", "Touch and go"), ("cons", "Consolidation"), ("nav", "Navigation"))
    btns = "".join(f'<button type="button" class="rab{" on" if k == "tg" else ""}" data-k="{k}">{n}</button>' for k, n in names)
    opts = "".join(f'<option value="{k}">{k}</option>' for k in ["LIRU"] + sorted(AIRPORT_MENU))
    navsel = (f'<div id="ra-nav" class="navsel" hidden><label>{T4("Partenza", "Departure", "Départ", "Salida")}<select id="ra-a">{opts}</select></label>'
              f'<label>{T4("Destinazione", "Destination", "Destination", "Destino")}<select id="ra-b">{opts}</select></label></div>')
    intro = T4("Pensato per l'istruttore. Guarda fuori e rispondi: scegli per ogni domanda l'opzione che descrive meglio quello che vedi. Il meteo previsto è già stimato dal cruscotto per l'attività scelta e il rischio si aggiorna mentre rispondi.",
               "Designed for the instructor. Look outside and answer: for each question pick the option that best describes what you see. The forecast weather is already estimated by the dashboard for the chosen activity and the risk updates as you answer.",
               "Conçu pour l'instructeur. Regardez dehors et répondez : pour chaque question choisissez l'option qui décrit le mieux ce que vous voyez. La météo prévue est déjà estimée par le tableau pour l'activité choisie et le risque se met à jour au fil des réponses.",
               "Pensado para el instructor. Mire fuera y responda: en cada pregunta elija la opción que mejor describa lo que ve. El tiempo previsto ya está estimado por el panel para la actividad elegida y el riesgo se actualiza al responder.")
    return ('<div class="card" id="ra"><h2>Risk assessment</h2><div class="s">' + intro + f'</div><div class="swbtns">{btns}</div><button type="button" id="ra-reset" class="rreset">↺ ' + T4("Azzera risposte", "Reset answers", "Réinitialiser", "Borrar respuestas") + f'</button>{navsel}<div id="ra-w" class="of-p c0">…</div>{obody}{body}{tipsh}'
            f'<div id="ra-sc" class="s mut" style="margin-top:8px"></div>{rr}<div id="ra-why" class="s"></div>'
            '<div class="s mut">' + T4("Strumento a supporto dell'istruttore: presenta elementi utili alla sua valutazione, non indicazioni operative. Ogni decisione spetta all'istruttore e alle procedure della scuola.",
                                        "Tool supporting the instructor: it presents elements useful to the assessment, not operational instructions. Every decision rests with the instructor and the school procedures.",
                                        "Outil d'aide à l'instructeur : il présente des éléments utiles à son évaluation, pas des instructions opérationnelles. Toute décision revient à l'instructeur et aux procédures de l'école.",
                                        "Herramienta de apoyo al instructor: presenta elementos útiles para su valoración, no instrucciones operativas. Toda decisión corresponde al instructor y a los procedimientos de la escuela.") + '</div></div>')


def briefing_html(extra="", right=""):
    opts = "".join(f'<option value="{k}">{k}</option>' for k in ["LIRU"] + sorted(AIRPORT_MENU))
    names = [("tg", "Touch and go training"), ("cons", "Consolidation training"), ("nav", "Navigation training")]
    btns = "".join(f'<button class="tr cn" data-k="{k}" data-ic="{ic}"><b>{n}</b><span class="rk">…</span></button>' for (k, n), ic in zip(names, ("🛫", "🎯", "🧭")))
    return (f'<div class="card" data-info="brief"><h2>{T4("Training e briefing", "Training and briefing", "Entraînement et briefing", "Entrenamiento y briefing")}</h2><div class="stp"><i>1</i>{T("Scegli l’attività", "Choose the activity")}</div><div class="trs">{btns}</div>'
            f'<details class="fuelbox" id="fuelbox"><summary>⛽ {T4("Carburante · velivolo", "Fuel · aircraft", "Carburant · avion", "Combustible · aeronave")}</summary>{fuel_panel()}</details>'
            f'<select id="br-t" hidden></select><div class="s" id="br-night"></div>'
            '<div id="bh-b" hidden></div>'
            f'<div id="nav-sel" class="navsel" hidden><div class="stp" style="width:100%;margin:6px 0 0"><i>2</i>{T("Scegli la rotta", "Choose the route")}</div><label>{T("Partenza", "Departure")}<select id="nv-a">{opts}</select></label>'
            f'<label>{T("Destinazione", "Destination")}<select id="nv-b">{opts}</select></label><div id="nv-w" class="nvw"></div><button type="button" id="nv-pick" class="nvpick">📍 ' + T4("Scegli punti intermedi", "Choose intermediate points", "Choisir des points intermédiaires", "Elegir puntos intermedios") + '</button></div>'
            + extra +
            '<div class="trnsw" id="trn-sw" hidden><button type="button" data-v="l" class="on">📋 ' + T4("Rischi e briefing", "Risks and briefing", "Risques et briefing", "Riesgos y briefing") + '</button><button type="button" data-v="r">🌦️ ' + T4("Tessere meteo", "Weather tiles", "Tuiles météo", "Teselas meteo") + '</button></div><div class="trn-cols" id="trn-cols" data-v="l"><div class="trn-r">' + right + '</div><div class="trn-l"><button type="button" id="br-tg" class="brtg" hidden></button><div id="brief-txt" class="brx" hidden></div></div></div></div><div id="brief-host"></div>')


CONS_SECTORS = ["N", "NE", "E"]
# Punti di lavoro per il Consolidation (coordinate approssimate, modificabili): id, nome, lat, lon
CONS_POINTS = [("PC", "Passo Corese", 42.1569, 12.6528),
               ("NS", "Nord Soratte", 42.3167, 12.5000),          # 4 NM a nord della vetta del Monte Soratte (42.250 N, 12.500 E)
               ("LG", "La Giustiniana", 41.9823, 12.4116),
               ("CV", "Colleverde", 41.9807, 12.6269),
               ("PM", "Poggio Moiano", 42.2000, 12.8830),
               ("CC", "Civita Castellana", 42.2830, 12.4000),
               ("NP", "Nepi", 42.2224, 12.3367),
               ("VM", "Valmontone", 41.7762, 12.9161),
               ("MS", "Magliano Sabina", 42.3586, 12.4567)]


def cons_points_data():
    out = []
    for i, n, la, lo in CONS_POINTS:
        x, y = (lo - CENTER[1]) * math.cos(math.radians(CENTER[0])) * 60, (la - CENTER[0]) * 60
        b = (math.degrees(math.atan2(x, y)) + 360) % 360
        out.append({"id": i, "n": n, "lat": la, "lon": lo, "d": round(math.hypot(x, y)), "b": compass(b)})
    return out


def block_threats(h, frz_ft, cape):
    """Tutte le minacce per il blocco 2000-4000 ft: lista di (livello 1 giallo / 2 rosso, motivo breve (it, en), motivo esteso (it, en))."""
    c = []
    code, lo, T_, Td_ = h["ph"], h["cl"] or 0, h["T"], h["Td"]
    base = None if T_ is None or Td_ is None else max(0.0, (T_ - Td_) * 400)
    if code:
        heavy = "TS" in code or code.startswith("+")
        c.append((2 if heavy else 1, (code, code), (f"{code} previsto nel settore", f"{code} forecast in the sector")))
    if lo >= 50 and base is not None:
        if base < 2000:
            c.append((2, (f"base {base:.0f} ft", f"base {base:.0f} ft"),
                      (f"nubi basse ({lo:.0f}%) con base stimata ~{base:.0f} ft, sotto i 2000 ft", f"low cloud ({lo:.0f}%) with estimated base ~{base:.0f} ft, below 2000 ft")))
        elif base < 4000:
            c.append((2 if lo >= 75 else 1, (f"nubi {base:.0f} ft", f"cloud {base:.0f} ft"),
                      (f"nubi ({lo:.0f}%) con base stimata ~{base:.0f} ft dentro il blocco", f"cloud ({lo:.0f}%) with estimated base ~{base:.0f} ft inside the block")))
    wg = h["wg"]
    if wg is not None and wg >= 22:
        c.append((2 if wg >= 30 else 1, (f"raff. {wg:.0f}", f"gust {wg:.0f}"), (f"raffiche fino a {wg:.0f} kt", f"gusts up to {wg:.0f} kt")))
    if frz_ft is not None and frz_ft <= 4000 and (code or lo >= 50):
        c.append((2 if frz_ft <= 2000 else 1, ("ghiaccio", "icing"), (f"zero termico a ~{frz_ft:.0f} ft con nubi o precipitazioni: possibile ghiaccio", f"freezing level at ~{frz_ft:.0f} ft with cloud or precipitation: possible icing")))
    if cape is not None and cape >= 1000:
        c.append((2 if cape >= 2000 else 1, (f"CAPE {cape:.0f}", f"CAPE {cape:.0f}"), (f"energia convettiva elevata (CAPE {cape:.0f} J/kg)", f"high convective energy (CAPE {cape:.0f} J/kg)")))
    return c


def block_check(h, frz_ft, cape):
    """Attivita' nel blocco 2000-4000 ft: (livello 0 verde / 1 giallo / 2 rosso, motivo breve (it, en), motivo esteso (it, en))."""
    c = [(0, ("OK", "OK"), ("attività possibile", "activity possible"))] + block_threats(h, frz_ft, cape)
    return max(c, key=lambda x: x[0])


def cons_data(points):
    """Per ogni ora e per i settori di lavoro N, NE, E: l'attivita' e' possibile nel blocco 2000-4000 ft? (caso peggiore tra i punti a 25 e 50 NM)"""
    by = {(p["sector"], p["ring"]): p for p in points[1:]}
    out, times = {}, []
    for sec in CONS_SECTORS:
        near, far = by[(sec, RINGS_NM[0])], by[(sec, RINGS_NM[1])]
        times = [h["t"] for h in near["hrs"]]
        arr = []
        for i in range(len(near["hrs"])):
            best, ths = None, {}
            for p in (near, far):
                if len(p["hrs"]) <= i:
                    continue
                fz = None if p["frz"] is None else p["frz"] * 3.281
                r = block_check(p["hrs"][i], fz, p["cape"])
                if best is None or r[0] > best[0]:
                    best = r
                for lv, sh, lg in block_threats(p["hrs"][i], fz, p["cape"]):
                    key = re.sub(r"[\d.]+", "", sh[1])
                    if key not in ths or lv > ths[key][0]:
                        ths[key] = (lv, list(sh), list(lg))
            arr.append({"l": best[0], "s": list(best[1]), "w": list(best[2]), "th": sorted(ths.values(), key=lambda x: -x[0])} if best
                       else {"l": 0, "s": ["OK", "OK"], "w": ["", ""], "th": []})
        out[sec] = arr
    return {"t": times, "s": out}


def models_card():
    if not MM.get("ids"):
        return ('<div class="card"><h2>' + T("Modelli", "Models") + '</h2><div class="s">'
                + T("Al momento è disponibile un solo modello (ICON-EU): il confronto tra modelli non è attivo.",
                    "Only one model (ICON-EU) is available at the moment: model comparison is not active.") + "</div></div>")
    ws, sk = MM["weights"], (MM.get("skill") or {})
    scs = sk.get("scores", {})
    mx = max(ws.values()) or 1
    rows = ""
    for m in sorted(ws, key=lambda x: -ws[x]):
        st = scs.get(m) or {}
        bits = []
        if st.get("csi") is not None:
            bits.append(T(f"pioggia {st['csi'] * 100:.0f}%", f"rain {st['csi'] * 100:.0f}%"))
        if st.get("wmae") is not None:
            bits.append(T(f"vento ±{st['wmae']:.1f} kt", f"wind ±{st['wmae']:.1f} kt"))
        if st.get("tmae") is not None:
            bits.append(f"T ±{st['tmae']:.1f}°")
        rows += (f'<div class="mrow"><div><b>{MODEL_NAMES.get(m, m)}</b></div><div class="mbar"><i style="width:{ws[m] / mx * 100:.0f}%"></i></div>'
                 f'<div class="s mdet">{" · ".join(bits)}</div></div>')
    n_, ev = sk.get("n", 0), sk.get("events", 0)
    ver = (T(f"Verifica sulle ultime 48 ore: {n_} ore confrontate con i METAR di LIRF, LIRA e LIRU ({ev} con precipitazione).",
             f"Check over the last 48 hours: {n_} hours compared with the LIRF, LIRA and LIRU METARs ({ev} with precipitation).")
           if n_ >= 12 else T("Non ci sono ancora abbastanza METAR per la verifica: i pesi partono da una fiducia di base.",
                              "There are not yet enough METARs for the check: the weights start from a base level of trust."))
    return ('<div class="card" data-info="models"><h2>' + T("Modelli usati e affidabilità recente", "Models used and recent reliability") + "</h2>"
            + '<div class="s">' + T("I fenomeni nei punti sono il voto pesato dei modelli: più un modello ha indovinato di recente, più pesa. ",
                                    "Phenomena at the points are the weighted vote of the models: the better a model did recently, the more it counts. ")
            + T(f"Forma e dimensione delle figure sulla mappa vengono dal modello migliore con tutte le variabili: {MODEL_NAMES.get(MM.get('grid'), MM.get('grid'))}.",
                f"Shape and size of the figures on the map come from the best model that has all the variables: {MODEL_NAMES.get(MM.get('grid'), MM.get('grid'))}.")
            + f"</div>{rows}<div class='s tip'>{ver}</div></div>")


def banner_html(points, now):
    """Fascia di sintesi: il fenomeno peggiore previsto, dove e quando, e se puo' arrivare su LIRU."""
    sec = sector_data(points)
    best = None
    for k, sd in sec.items():
        for i, c in enumerate(sd["c"]):
            if c and (best is None or RANK[c] > best[0] or (RANK[c] == best[0] and i < best[1])):
                best = (RANK[c], i, c)
    center = points[0]
    if best:
        code, hi = best[2], best[1]
        secs = ", ".join(k for k, sd in sec.items() if code in sd["c"])
        cls = pheno_cls(code)
        hh = next(iter(sec.values()))["t"][hi][11:13]
        it, en = f"<b>{code}</b> previsto nei settori {secs} · entro le {hh}Z", f"<b>{code}</b> forecast in sectors {secs} · by {hh}Z"
        ags = [p["hrs"][hi]["ag"] for p in points if len(p["hrs"]) > hi and p["hrs"][hi]["ph"] == code and p["hrs"][hi].get("ag")]
        if ags:
            y_, t_ = max(ags, key=lambda a: a[0] / a[1])
            it, en = it + f" · {y_}/{t_} modelli", en + f" · {y_}/{t_} models"
        etas = [p for p in points[1:] if p["ph"] and p["eta"] is not None and RANK[p["ph"]] >= 6]
        if etas:
            p = min(etas, key=lambda q: q["eta"])
            clk = arrival_clock(p, now)
            it += f" · possibile su LIRU {clk or 'imminente'}"
            en += f" · possible at LIRU {clk or 'imminent'}"
        icon = ("🌦️", "🌧️", "🌧️", "⛈️")[cls]
    else:
        cls, icon = 0, "✅"
        it, en = "Nessun fenomeno significativo previsto nelle prossime ore", "No significant phenomena forecast in the next hours"
    w = center["windlvl"]
    if w is not None and w >= 2 and w > (cls or 0):                  # vento forte: la fascia non resta verde
        if not best:
            icon = "💨"
            it, en = "Nessun fenomeno significativo previsto, ma vento forte", "No significant phenomena forecast, but strong wind"
        cls = w
    gs = fmt(center["gust"])
    extra = (f'<div class="bw">💨 {T(f"Raffiche fino a {gs} kt su LIRU", f"Gusts up to {gs} kt at LIRU")}</div>'
             if w is not None and w >= 2 else "")
    return f'<div class="banner b{cls}" data-info="banner"><span class="bi">{icon}</span><div>{T(it, en)}{extra}</div></div>'


def station_card(icao, metar, m_off, tafs, note=""):
    tag = lambda off: (f'<span class="b c0">{T("UFFICIALE", "OFFICIAL")}</span>' if off
                       else f'<span class="b c1">{T("FITTIZIO · dal modello", "FICTITIOUS · model-generated")}</span>')
    mh = (f'<div class="chips">{decode_metar(metar)}</div><pre class="taf">{html.escape(metar)}</pre>'
          if metar else f'<div class="s">{T("METAR non ricevuto", "METAR not received")}</div>')
    th = "".join(f'<div class="lab">{lb} {tag(off)}</div>' + (f'<pre class="taf">{html.escape(fmt_taf(t))}</pre>' if t else f'<div class="s">{T("non ricevuto", "not received")}</div>')
                 for lb, t, off in tafs)
    return (f'<div class="card st"><div class="hd"><b class="sn">{icao}</b></div>'
            f'<div class="lab">METAR {tag(m_off)}</div>{mh}{th}{note}</div>')


def sector_data(points):
    by = {(p["sector"], p["ring"]): p for p in points[1:]}
    out = {}
    for sec, brg in SECTORS.items():
        near, far = by[(sec, RINGS_NM[0])], by[(sec, RINGS_NM[1])]
        codes = [_worst(near, far, i) for i in range(len(near["hrs"]))]
        out[sec] = {"t": [h["t"] for h in near["hrs"]], "c": codes, "k": [pheno_cls(c) for c in codes],
                    "poly": [list(CENTER)] + [list(destination(CENTER[0], CENTER[1], brg - 22.5 + 4.5 * i, 50)) for i in range(11)],
                    "lab": list(destination(CENTER[0], CENTER[1], brg, 33))}
    return out


def zone_sector_data():
    """Settori a fasce (Touch And Go 0-12, Consolidation 12-25, Navigation 25-100 NM): poligoni e rischio ora per ora dalla griglia del modello."""
    ga = ZONE_GA
    if not ga or "zs" not in ga:
        return {}
    out = {}
    for zk, zname, r0, r1 in ZONES:
        for sec, brg in SECTORS.items():
            key = f"{zk}-{sec}"
            codes = ga["zs"].get(key, [])
            arc = [brg - 22.5 + 4.5 * i for i in range(11)]
            outer = [list(destination(CENTER[0], CENTER[1], a_, r1)) for a_ in arc]
            inner = [list(destination(CENTER[0], CENTER[1], a_, r0)) for a_ in reversed(arc)] if r0 else [list(CENTER)]
            mid = (r0 + r1) / 2 if r0 else 7
            out[key] = {"z": zk, "s": sec, "t": ga["t"], "c": codes, "k": [pheno_cls(c) for c in codes], "poly": outer + inner,
                        "lab": list(destination(CENTER[0], CENTER[1], brg, mid))}
    return out


def zone_table_card():
    """Tabella dei settori per fascia (Touch And Go, Consolidation, Navigation) con scelta della fascia; toccando una riga si apre il settore."""
    ga = ZONE_GA
    if not ga or "zs" not in ga:
        return ""
    hdr = "".join(f'<th>{t[11:13]}Z</th>' for t in ga["t"])
    btns, tabs = "", ""
    for n, (zk, zname, r0, r1) in enumerate(ZONES):
        btns += f'<button type="button" class="hb{" on" if zk == "nv" else ""}" data-z="{zk}">{zname}<br><small>{r0}–{r1} NM</small></button>'
        rows = ""
        for sec in SECTORS:
            key = f"{zk}-{sec}"
            cells = "".join((f'<td class="c{pheno_cls(c)}"><b>{c}</b></td>' if c else '<td class="c0"><span>OK</span></td>') for c in ga["zs"][key])
            rows += f'<tr data-k="{key}"><th>{sec}</th>{cells}</tr>'
        tabs += f'<div class="zt-t" data-z="{zk}"{"" if zk == "nv" else " hidden"}><div class="tscroll"><table class="zt-tbl"><thead><tr><th></th>{hdr}</tr></thead><tbody>{rows}</tbody></table></div></div>'
    tip = T("Tocca una riga per aprire il settore. Stima dalla griglia del modello: non sostituisce il briefing ufficiale.",
            "Tap a row to open the sector. Estimate from the model grid: it does not replace the official briefing.")
    script = ('<script>(function(){document.addEventListener("click",function(e){var b=e.target.closest&&e.target.closest(".zt-b button");if(b){var z=b.getAttribute("data-z");[].forEach.call(document.querySelectorAll(".zt-b button"),function(x){x.classList.toggle("on",x===b)});'
              '[].forEach.call(document.querySelectorAll(".zt-t"),function(t){t.hidden=t.getAttribute("data-z")!==z});return}'
              'var r=e.target.closest&&e.target.closest(".zt-t tr[data-k]");if(r&&window.__openSec)window.__openSec(r.getAttribute("data-k"))})})();</script>')
    return (f'<div class="card zt"><h2>{T("Settori per fascia", "Sectors by band")}</h2><div class="ctl zt-b">{btns}</div>{tabs}'
            f'<div class="s tip">{tip}</div></div>{script}')


def zone_cards():
    """Una scheda per ogni settore a fasce (si apre toccandolo sulla mappa): rischio ora per ora dalla griglia del modello."""
    ga = ZONE_GA
    if not ga or "zs" not in ga:
        return ""
    out = ""
    for zk, zname, r0, r1 in ZONES:
        for sec in SECTORS:
            key = f"{zk}-{sec}"
            codes, st = ga["zs"][key], ga["zst"][key]
            wc = max((c for c in codes if c), key=lambda c: RANK[c], default=None)
            rng = f"{r0}–{r1} NM"
            if wc:
                wt = ga["t"][codes.index(wc)][11:13]
                head = (f'<div class="hd"><b class="sn">{sec}</b><span class="s">{zname} · {rng}</span> <span class="b c{pheno_cls(wc)}" data-info="code"><b>{wc}</b></span>'
                        f'<span class="s">{T(f"entro le {wt}Z", f"by {wt}Z")}</span></div>')
            else:
                head = (f'<div class="hd"><b class="sn">{sec}</b><span class="s">{zname} · {rng}</span> '
                        f'<span class="s">{T("nessun fenomeno nel modello", "no phenomena in the model")}</span></div>')
            rows = ""
            for i, c in enumerate(codes):
                s_ = st[i]
                badge_ = f'<span class="b c{pheno_cls(c)}" data-info="code"><b>{c}</b></span>' if c else f'<span class="b c0"><b>OK</b></span>'
                rows += (f'<tr><th>{ga["t"][i][11:16]}Z</th><td>{badge_}</td><td>{s_["w"]}/{s_["n"]}</td>'
                         f'<td>{fmt(s_["p"], 1)}</td><td>{fmt(s_["c"])}</td></tr>')
            tbl = (f'<div class="tscroll"><table class="zt-tbl"><thead><tr><th></th><th>{T("Fenomeno", "Phenomenon")}</th><th>{T("Celle", "Cells")}</th>'
                   f'<th>{T("Pioggia max mm/h", "Max rain mm/h")}</th><th>CAPE max</th></tr></thead><tbody>{rows}</tbody></table></div>')
            note = T(f"Stima dalla griglia del modello (celle di circa 8 NM) nella fascia {rng} e nella direzione {sec}. Per il quadro completo usa il Briefing e i bollettini ufficiali.",
                     f"Estimate from the model grid (cells of about 8 NM) in the {rng} band, direction {sec}. For the full picture use the Briefing and the official bulletins.")
            out += f'<div class="card sp" id="sp-{key}" hidden>{head}{tbl}<div class="s">{note}</div></div>'
    return out


def points_data(points):
    return [{"lat": p["lat"], "lon": p["lon"], "t": [h["t"] for h in p["hrs"]],
             "h": [([h["ph"], h["m"], h["k"], pheno_cls(h["ph"]), *_dur(p["hrs"], i)] if h["ph"] else [None, None, None, None, 0, 0])
                   for i, h in enumerate(p["hrs"])]} for p in points]


def _map_data0(points, sat, grid=None, apdata=None):
    pts = [{"lat": p["lat"], "lon": p["lon"], "ph": p["ph"], "c": pheno_cls(p["ph"]), "t": p["ph_time"],
            "m": p["mdeg"], "k": p["mkt"]} for p in points if p["ph"]]
    lines = [[list(destination(CENTER[0], CENTER[1], b + 22.5, 12)), list(destination(CENTER[0], CENTER[1], b + 22.5, 100))] for b in SECTORS.values()]
    return {"c": list(CENTER), "p": points_data(points), "ft": [h["t"] for h in points[1]["hrs"]] if len(points) > 1 else [], "l": lines, "s": sat or {}, "a": [[k, v[0], v[1], 0 if k in AIRPORT_MENU else 1] for k, v in {**AIRPORTS, **AIRPORT_MENU}.items()],
            "ap": apdata or {},
            "cl": ({"t": grid["t"], "c": grid["cl"], "pr": grid.get("pr"), "n": grid.get("n"), "wd": grid.get("wd"), "sp": GRID_SPAN} if grid else None), "geo": GEO, "sec": sector_data(points), "zs": zone_sector_data(), "rk": RANK, "sb": SECTORS}


def compass_box(sec, by, now):
    pts = [by[(sec, r)] for r in RINGS_NM]
    w = max(pts, key=lambda p: RANK.get(p["ph"], 0))
    lv = lambda key: max((p[key] for p in pts if p[key] is not None), default=None)
    chip = lambda lab, v: f'<span class="chip k{"n" if v is None else v}">{lab}</span>'
    chips = chip("C", lv("conv")) + chip("V", lv("windlvl"))
    if not w["ph"]:
        return f'<div class="cb cn" data-s="{sec}"><b>{sec}</b><br><span class="s">nessun fenomeno</span><br>{chips}</div>'
    t = f'<b>{sec}</b><br><span class="cd">{w["ph"]}</span><br>{w["ph_time"]} · {w["ring"]} NM'
    if w["motion"]:
        t += f'<br>→ {w["motion"][0]} {w["motion"][1]:.0f} kt'
    if w["eta"] is not None:
        t += f'<br>LIRU {arrival_text(w, now).split(" ")[0]}'
    return f'<div class="cb c{pheno_cls(w["ph"])}" data-s="{sec}">{t}<br>{chips}</div>'


def compass_html(by, now):
    return '<div id="map"></div>'


PANEL_JS = r"""<script>(function(){
var INFO=__INFO__;
var tl=function(a,b){return (window.LANG==="it"?a:(window.LANG==="en"?b:((window.DJ&&DJ[window.LANG]&&DJ[window.LANG][b])||b)))};
var esc=function(t){return String(t).replace(/&/g,"&amp;").replace(/</g,"&lt;")};
function formState(){var o={};document.querySelectorAll("input[id],select[id]").forEach(function(e){if(e.id==="sl"||e.type==="file"||e.type==="password")return;o[e.id]=(e.type==="checkbox"||e.type==="radio")?e.checked:e.value});return o}
function formRestore(o){Object.keys(o||{}).forEach(function(id){var e=document.getElementById(id);if(!e)return;var v=o[id],ch=(e.type==="checkbox"||e.type==="radio");if(ch?e.checked===v:e.value===v)return;if(ch)e.checked=v;else e.value=v;try{e.dispatchEvent(new Event("change",{bubbles:true}))}catch(x){}})}
function reloadNow(){try{sessionStorage.setItem("st",JSON.stringify({ts:Date.now(),m:window.__mapSave&&window.__mapSave(),f:formState(),y:window.scrollY}))}catch(e){}try{sessionStorage.setItem("tab",(document.querySelector(".tab.on")||{id:"t-map"}).id.slice(2))}catch(e){}
location.replace(location.pathname+"?r="+Date.now())}
window.__reload=reloadNow;
var rfb=document.getElementById("rf");if(rfb)rfb.onclick=function(){rfb.classList.add("spin");reloadNow()};
var lastAct=Date.now(),loadT=Date.now();["pointerdown","keydown","wheel","touchstart"].forEach(function(n){document.addEventListener(n,function(){lastAct=Date.now()},{passive:true,capture:true})});
try{var rs=JSON.parse(sessionStorage.getItem("st")||"null");if(rs&&Date.now()-rs.ts<900000){window.__RESTORE=1;setTimeout(function(){formRestore(rs.f);if(rs.y)window.scrollTo(0,rs.y)},1500)}}catch(e){}
setInterval(function(){if(Date.now()-loadT<300000||Date.now()-lastAct<60000)return;var q=document.getElementById("sheet");if(q&&!q.hidden)return;var tr=document.getElementById("tour");if(tr&&tr.classList.contains("on"))return;var rk=document.getElementById("t-risk");if(rk&&rk.classList.contains("on")&&rk.querySelector("input:checked"))return;reloadNow()},30000);

if(window.__age)window.__age();
document.querySelectorAll(".lang button").forEach(function(x){x.classList.toggle("on",x.dataset.l===window.LANG)});
document.querySelectorAll(".lang button").forEach(function(b){b.onclick=function(){window.LANG=b.dataset.l;["en","fr","es"].forEach(function(c){document.body.classList.toggle(c,window.LANG===c)});document.documentElement.lang=window.LANG;
try{localStorage.setItem("lang",window.LANG)}catch(e){}if(window.__rwUpd)setTimeout(window.__rwUpd,0);
document.querySelectorAll(".lang button").forEach(function(x){x.classList.toggle("on",x===b)});
if(window.__age)window.__age();if(window.__applyLang)window.__applyLang()}});
if(!document.body.classList.contains("noanim")&&!matchMedia("(prefers-reduced-motion: reduce)").matches)document.querySelectorAll(".tile b").forEach(function(b){
var t=b.textContent.trim();if(!/^[0-9]+$/.test(t))return;var v=+t,s0=performance.now();
(function f(n){var p=Math.min((n-s0)/800,1);b.textContent=Math.round(v*(1-Math.pow(1-p,3)));if(p<1)requestAnimationFrame(f)})(s0)});
var tabs=document.querySelectorAll(".tab"),tb=document.querySelectorAll(".tabbar button");
var ab=document.querySelector(".appbar");if(ab)document.documentElement.style.setProperty("--abh",ab.offsetHeight+"px");(function(){var g=document.getElementById("gate");if(!g)return;var ok=false;try{ok=sessionStorage.getItem("acc")==="1"}catch(e){}
if(ok)return;g.classList.add("on");document.body.style.overflow="hidden";var ck=document.getElementById("gate-ck"),bt=document.getElementById("gate-ok");
ck.onchange=function(){bt.disabled=!ck.checked};bt.onclick=function(){if(!ck.checked)return;try{sessionStorage.setItem("acc","1")}catch(e){}g.classList.remove("on");document.body.style.overflow="";if(window.__tourGo)setTimeout(window.__tourGo,250)}})();
var BG=["office","risk"];
(function(){var R=document.getElementById("tour");if(!R)return;var st=[].slice.call(document.querySelectorAll("#tour-src .tour-s")),i=0,hl=document.getElementById("tour-hl"),c=document.getElementById("tour-c"),nx=document.getElementById("tour-next");
function pos(){var s=st[i];if(!s)return;var el=document.querySelector(s.dataset.sel);if(!el)return;var r=el.getBoundingClientRect(),vh=innerHeight,p=6;
hl.style.left=(r.left-p)+"px";hl.style.top=(r.top-p)+"px";hl.style.width=(r.width+2*p)+"px";hl.style.height=Math.min(r.height,vh)+2*p+"px";
c.style.top="";c.style.bottom="";if(r.top+Math.min(r.height,vh)/2>vh/2)c.style.top="70px";else c.style.bottom="92px"}
function show(){var s=st[i];openTab(s.dataset.tab);document.getElementById("tour-t").innerHTML=s.innerHTML;document.getElementById("tour-i").textContent=(i+1)+" / "+st.length;
var l=document.documentElement.lang,w={it:"Avanti",en:"Next",fr:"Suivant",es:"Siguiente"};nx.querySelectorAll("span").forEach(function(x){});
setTimeout(function(){var el=document.querySelector(s.dataset.sel);if(el&&el.scrollIntoView&&s.dataset.sel!==".tabbar")el.scrollIntoView({block:"center"});setTimeout(pos,350)},120);
nx.classList.toggle("last",i===st.length-1)}
function end(){R.classList.remove("on");document.body.style.overflow="";openTab("map");try{localStorage.setItem("tour","1")}catch(e){}}
function go(){var done=false;try{done=localStorage.getItem("tour")==="1"}catch(e){}if(done)return;try{localStorage.setItem("tour","1")}catch(e){}start()}
function start(){i=0;R.classList.add("on");document.body.style.overflow="hidden";show()}
nx.onclick=function(){if(i>=st.length-1){end();return}i++;show()};document.getElementById("tour-skip").onclick=end;
addEventListener("resize",pos);addEventListener("scroll",pos,true);
var re=document.getElementById("tour-re");if(re)re.onclick=start;window.__tourGo=go;
var g=document.getElementById("gate");if(!g||!g.classList.contains("on"))setTimeout(go,600)})();
window.__openTab=openTab;function openTab(id){if(id==="brief"){id="map"}tabs.forEach(function(t){t.classList.toggle("on",t.id==="t-"+id)});var gid=BG.indexOf(id)>=0?"office":id;tb.forEach(function(x){x.classList.toggle("on",x.dataset.t===gid)});try{if(BG.indexOf(id)>=0)sessionStorage.setItem("sub",id)}catch(e){}
if(id==="map"&&window.__mount)window.__mount(null);if(id==="map"&&window.__mapShown)window.__mapShown();
if(window.__map)setTimeout(function(){window.__map.invalidateSize()},60);window.scrollTo(0,0)}
tb.forEach(function(b){b.onclick=function(){var t=b.dataset.t;if(t==="office"){try{t=sessionStorage.getItem("sub")||"office";if(BG.indexOf(t)<0)t="office"}catch(e){t="office"}}openTab(t)}});
document.querySelectorAll(".subbar button").forEach(function(b){b.onclick=function(){if(b.dataset.go==="radar"){openTab("map");var cr=document.getElementById("cr");if(cr&&!cr.checked){cr.checked=true;cr.dispatchEvent(new Event("change"))}return}openTab(b.dataset.go)}});
try{var t0=sessionStorage.getItem("tab");if(t0){sessionStorage.removeItem("tab");if(t0!=="map"&&t0!=="aw")openTab(t0)}}catch(e){}
document.querySelectorAll(".hb").forEach(function(b){b.onclick=function(){var s=b.closest(".sp");
s.querySelectorAll(".hb").forEach(function(x){x.classList.toggle("on",x==b)});
s.querySelectorAll(".fr").forEach(function(g){g.style.display=g.dataset.h==b.dataset.h?"":"none"})}});
document.querySelectorAll(".chip[data-ap]").forEach(function(c){c.onclick=function(){document.querySelectorAll(".chip[data-ap]").forEach(function(x){x.classList.toggle("on",x===c)});
document.querySelectorAll(".stw").forEach(function(w){w.hidden=w.dataset.ap!==c.dataset.ap})}});
var sh=document.getElementById("sheet");
function openInfo(k){var d=INFO[k];if(!d)return;document.getElementById("sh-t").innerHTML=d[0];document.getElementById("sh-b").innerHTML=d[1];sh.hidden=false;document.body.classList.add("noscroll")}
function closeInfo(){sh.hidden=true;document.body.classList.remove("noscroll")}
function syncTiles(){var a=document.getElementById("aptiles-b"),b=document.getElementById("of-tiles"),os=document.getElementById("of-tt");if(!a||!b||(os&&os.value))return;var sel=(b.querySelector(".tile.sel")||{}).dataset;var k=sel&&sel.info;b.innerHTML=a.innerHTML;var h=document.getElementById("of-tl-h"),l=document.getElementById("aptl");if(h&&l)h.textContent=l.textContent;if(k){var q=b.querySelector('.tile[data-info="'+k+'"]');if(q)q.classList.add("sel")}}
window.__showTile=function(k,go){var d=INFO[k],det=document.getElementById("of-tdet");if(!d||!det)return false;var rb=document.querySelector('.ovb[data-v="r"]');if(rb)rb.click();syncTiles();var q=document.querySelector('#of-tiles .tile[data-info="'+k+'"]');document.querySelectorAll("#of-tiles .tile").forEach(function(x){x.classList.remove("sel")});if(q)q.classList.add("sel");
det.innerHTML="<h4>"+d[0]+"</h4><div>"+d[1]+"</div>";if(window.__tileOutlook)window.__tileOutlook(k,det);
if(go){try{sessionStorage.setItem("sub","office")}catch(x){}openTab("office");var c=document.querySelector('#office .och[data-s="b"]');if(c)c.click()}
if(go)setTimeout(function(){var z=document.getElementById("of-tl");if(z&&z.scrollIntoView)z.scrollIntoView({behavior:"smooth",block:"start"})},120);return true};
window.__ofTime=function(t){var os=document.getElementById("of-tt");if(!os)return;if(t&&!Array.prototype.some.call(os.options,function(o){return o.value===t})){var op=document.createElement("option");op.value=t;op.textContent=t.slice(11,16)+"Z";os.appendChild(op)}if(os.value===(t||""))return;os.value=t||"";if(os.onchange)os.onchange.call(os)};
function ofTtInit(){var os=document.getElementById("of-tt");if(os){var d=new Date();d.setUTCMinutes(0,0,0);var o='<option value="">'+({en:"Now",fr:"Maintenant",es:"Ahora"}[window.LANG]||"Adesso")+'</option>';for(var i=1;i<=12;i++){var t=new Date(d.getTime()+i*3600000).toISOString().slice(0,13)+":00";o+='<option value="'+t+'">'+t.slice(11,16)+"Z</option>"}os.innerHTML=o;
os.onchange=function(){var z=document.getElementById("of-ts");if(!this.value){if(z)z.textContent="";syncTiles();var h=document.getElementById("of-tl-h"),l=document.getElementById("aptl");if(h&&l)h.textContent=l.textContent}else window.__apTiles(window.__tla(),{tsel:this.value})}}}
if(document.readyState==="loading")document.addEventListener("DOMContentLoaded",ofTtInit);else ofTtInit();
(function(){var a=document.getElementById("aptiles-b");if(a&&window.MutationObserver)new MutationObserver(syncTiles).observe(a,{childList:true,subtree:true});setTimeout(syncTiles,400)})();
document.addEventListener("click",function(e){var t=e.target.closest&&e.target.closest("[data-info]");if(t&&!e.target.closest("#sheet,.trs,.tsel,.navsel,select,button,.cm-wrap,#cm-card,.nvpick,.fuelbox")){if(t.classList.contains("tile")&&window.__showTile&&window.__showTile(t.getAttribute("data-info"),!t.closest("#of-tiles")))return;openInfo(t.getAttribute("data-info"));if(t.classList.contains("tile")&&window.__tileOutlook)window.__tileOutlook(t.getAttribute("data-info"))}});
sh.querySelector(".sheet-bg").onclick=closeInfo;sh.querySelector(".sheet-x").onclick=closeInfo;
document.addEventListener("keydown",function(e){if(e.key==="Escape")closeInfo()});
})();</script>"""


def missing_note(missing):
    if not missing:
        return ""
    it = f'Dati non disponibili dal modello: {", ".join(missing)}.'
    en = f'Data not available from the model: {", ".join(missing)}.'
    if "weather_code" in missing:
        it, en = it + " DZ non stimabile.", en + " DZ cannot be estimated."
    if "showers" in missing:
        it, en = it + " Distinzione rovescio/pioggia stimata dal CAPE.", en + " Shower/rain distinction estimated from CAPE."
    if "wind_speed_700hPa" in missing or "wind_direction_700hPa" in missing:
        it, en = it + " Moto non disponibile.", en + " Motion not available."
    return f'<div class="s">{T(it, en)}</div>'



# Risorse: 4 categorie principali (come nel sito BRIEFING AND UTILITY), ciascuna con gruppi di collegamenti.
# (id, icona, titolo it, titolo en, descrizione it, descrizione en, scena, [(gruppo it, gruppo en, colore, [(titolo, url)])])
RES = [
    ("meteo", "🌦", "METEO BRIEFING", "WEATHER BRIEFING", "Satellite, pressione al suolo, SIGMET/AIRMET, carte, METAR/TAF",
     "Satellite, surface pressure, SIGMET/AIRMET, charts, METAR/TAF", "sun", [
        ("Satellite", "Satellite", "#8fd3ff", [("Immagini satellitari (MeteoAM)", "https://www.meteoam.it/it/meteosat")]),
        ("Pressione al suolo", "Surface pressure", "#8fd3ff", [("Osservazioni al suolo (MeteoAM)", "https://www.meteoam.it/it/suolo"),
                                                              ("Surface pressure charts (Met Office)", "https://weather.metoffice.gov.uk/maps-and-charts/surface-pressure")]),
        ("SIGMET e AIRMET", "SIGMET and AIRMET", "#ff9a5a", [("SIGMET e AIRMET (Desk Aeronautico)", "https://www.deskaeronautico.it/sigmet-e-airmet/")]),
        ("Carte meteo", "Weather charts", "#9ee79a", [("Carte meteo (Desk Aeronautico)", "https://www.deskaeronautico.it/carte-meteo/")]),
        ("METAR e TAF", "METAR and TAF", "#f4c95d", [("Airport easy briefing: METAR e TAF (Desk Aeronautico)", "https://www.deskaeronautico.it/airport-easy-briefing/")]),
    ]),
    ("notam", "📍", "NOTAM BRIEFING", "NOTAM BRIEFING", "Mappa NOTAM in tempo reale", "Real-time NOTAM map", "plane", [
        ("Mappa NOTAM", "NOTAM map", "#ff9a5a", [("Mappa NOTAM in tempo reale (Desk Aeronautico)", "https://www.deskaeronautico.it/mappa/")]),
    ]),
    ("utility", "🧰", "UTILITY", "UTILITY", "Effemeridi, AIP, approfondimenti meteo e guide", "Ephemeris, AIP, weather insights and guides", "gear", [
        ("Calcolo effemeridi", "Ephemeris calculation", "#f4c95d", [("Calcolo effemeridi (Desk Aeronautico)", "https://www.deskaeronautico.it/calcolo-effemeridi/#effemeridi")]),
        ("AIP", "AIP", "#8fd3ff", [("Come consultare l'AIP (Desk Aeronautico)", "https://www.deskaeronautico.it/come-consultare-aip/")]),
        ("Dati meteo", "Weather data", "#8fd3ff", [("GAFOR (MeteoAM)", "https://www.meteoam.it/it/gafor"),
                                                  ("Come leggere un METAR (Desk Aeronautico)", "https://www.deskaeronautico.it/leggere-metar/"),
                                                  ("Come leggere un TAF (Desk Aeronautico)", "https://www.deskaeronautico.it/leggere-taf/")]),
        ("Approfondimento nubi e temporali", "Clouds and thunderstorms", "#9ee79a", [
            ("Atlante delle nubi (MeteoAM)", "https://www.meteoam.it/it/atlante-delle-nubi"),
            ("Come nascono i temporali estivi (MeteoAM)", "https://www.meteoam.it/it/in-primo-piano/tra-gli-effetti-del-caldo--come-nascono-i-temporali-estivi"),
            ("Temporali autorigeneranti (MeteoAM)", "https://www.meteoam.it/it/temporali-autorigeneranti"),
            ("EUMETSAT Product Viewer", "https://view.eumetsat.int/productviewer?v=default")]),
        ("NOTAM", "NOTAM", "#ff9a5a", [("Come leggere un NOTAM (Desk Aeronautico)", "https://www.deskaeronautico.it/leggere-notam/")]),
    ]),
    ("training", "🛫", "FLIGHT TRAINING", "FLIGHT TRAINING", "Simulatore, manuale, decollo, atterraggio, emergenze",
     "Simulator, handbook, take-off, landing, emergencies", "plane2", [
        ("Simulatore", "Simulator", "#9ee79a", [("GeoFS, simulatore gratuito", "https://www.geo-fs.com/")]),
        ("Manuale", "Handbook", "#8fd3ff", [("FAA Airplane Flying Handbook", "https://www.faa.gov/regulations_policies/handbooks_manuals/aviation/airplane_handbook")]),
        ("Decollo", "Take-off", "#f4c95d", [("AOPA: decollo e salita", "https://www.aopa.org/news-and-media/all-news/2020/may/flight-training-magazine/technique-takeoff-and-climb")]),
        ("Atterraggio", "Landing", "#9ee79a", [
            ("Boldmethod: tempismo della richiamata", "https://www.boldmethod.com/learn-to-fly/maneuvers/time-your-flare-touchdown/"),
            ("AOPA: concludere forte l'atterraggio", "https://www.aopa.org/news-and-media/all-news/2020/october/pilot/finish-strong"),
            ("Boldmethod: atterraggio senza flap", "https://www.boldmethod.com/blog/learn-to-fly/manuevers/how-to-fly-a-no-flap-landing/"),
            ("Boldmethod: rimbalzo in richiamata", "https://www.boldmethod.com/learn-to-fly/maneuvers/how-to-recover-from-balloon-during-your-landing-flare/"),
            ("Boldmethod: atterraggio su campo morbido", "https://www.boldmethod.com/learn-to-fly/maneuvers/fly-a-perfect-soft-field-landing/"),
            ("Boldmethod: atterraggio con vento al traverso", "https://www.boldmethod.com/learn-to-fly/maneuvers/how-to-make-perfect-crosswind-landing-every-time-touchdown-on-centerline-thru-rollout/")]),
        ("Emergenze", "Emergencies", "#ff5a5a", [
            ("Boldmethod: avaria motore dopo il decollo", "https://www.boldmethod.com/learn-to-fly/maneuvers/turn-back-to-the-runway-or-land-straight-ahead-decision/"),
            ("Boldmethod: decollo interrotto", "https://www.boldmethod.com/learn-to-fly/maneuvers/rejected-takeoff/")]),
    ]),
]
RES_SCENE = {"sun": '<i class="rs-sun">☀️</i><i class="rs-cl">☁️</i><b class="rs-d" style="left:58%;animation-delay:0s">💧</b><b class="rs-d" style="left:70%;animation-delay:.5s">💧</b><b class="rs-d" style="left:82%;animation-delay:1s">❄️</b>',
             "plane": '<i class="rs-pl">✈️</i><i class="rs-pl p2">✈️</i>', "gear": '<i class="rs-gr">⚙️</i><i class="rs-gr g2">🧭</i>',
             "plane2": '<i class="rs-pl p3">🛫</i><i class="rs-pl p2">🛬</i>'}


def res_html():
    """Scheda Risorse: menu a due livelli (categorie e gruppi) con collegamenti a fonti esterne in una nuova scheda."""
    out = '<div class="card" id="res-top"><h2>📚 ' + T4("Risorse", "Resources", "Ressources", "Recursos") + '</h2><div class="s">' + T4(
        "Collegamenti a fonti esterne, utili per il briefing e la didattica. Si aprono in una nuova scheda. Non sono fonti ufficiali del cruscotto: fa fede sempre il briefing ufficiale.",
        "Links to external sources, useful for briefing and teaching. They open in a new tab. They are not official sources of this dashboard: the official briefing always prevails.",
        "Liens vers des sources externes, utiles pour le briefing et l'enseignement. Ils s'ouvrent dans un nouvel onglet. Le briefing officiel fait toujours foi.",
        "Enlaces a fuentes externas, útiles para el briefing y la enseñanza. Se abren en una pestaña nueva. Prevalece siempre el briefing oficial.") + '</div></div>'
    out += '<div id="res-home">'
    for rid, ic, ta, tb, da, db, scene, groups in RES:
        n = sum(len(g[3]) for g in groups)
        out += (f'<button type="button" class="res-big" data-g="{rid}"><span class="rs-bg">{RES_SCENE.get(scene, "")}</span>'
                f'<span class="rs-t"><b>{ic} {T(ta, tb)}</b><small>{T(da, db)}</small></span><span class="rs-n">{n}</span></button>')
    out += '</div>'
    for rid, ic, ta, tb, da, db, scene, groups in RES:
        out += f'<div class="res-sec" id="res-{rid}" hidden><button type="button" class="res-back">‹ ' + T4("Indietro", "Back", "Retour", "Atrás") + f'</button><h3 class="res-h">{ic} {T(ta, tb)}</h3>'
        for ga, gb, col, items in groups:
            out += (f'<div class="card res" style="--rc:{col}"><h3><i class="rs-dot"></i>{T(ga, gb)}</h3>' + "".join(
                f'<a class="res-a" href="{html.escape(u)}" target="_blank" rel="noopener noreferrer"><span>{html.escape(t)}</span><i>↗</i></a>' for t, u in items) + '</div>')
        out += '</div>'
    out += ('<script>(function(){var h=document.getElementById("res-home");if(!h)return;function show(g){h.hidden=!!g;[].forEach.call(document.querySelectorAll(".res-sec"),function(e){e.hidden=e.id!=="res-"+g});var t=document.getElementById("res-top");if(t)t.scrollIntoView({block:"start"})}'
            'document.addEventListener("click",function(e){var b=e.target.closest&&e.target.closest(".res-big,.res-back");if(!b)return;show(b.classList.contains("res-big")?b.getAttribute("data-g"):"")})})();</script>')
    out += '<div class="s mut" style="margin:8px 4px">' + T4("Fonti: MeteoAM, Desk Aeronautico, Met Office, EUMETSAT, FAA, AOPA, Boldmethod, GeoFS.", "Sources: MeteoAM, Desk Aeronautico, Met Office, EUMETSAT, FAA, AOPA, Boldmethod, GeoFS.", "Sources : MeteoAM, Desk Aeronautico, Met Office, EUMETSAT, FAA, AOPA, Boldmethod, GeoFS.", "Fuentes: MeteoAM, Desk Aeronautico, Met Office, EUMETSAT, FAA, AOPA, Boldmethod, GeoFS.") + '</div>'
    return out



def fuel_panel():
    return f"""<div class="ut-p" id="ut-fu">
<div class="ut-lbl">{T4("Velivolo · carburante totale", "Aircraft · total fuel", "Avion · carburant total", "Aeronave · combustible total")}</div>
<div class="ut-ac" id="fu-ac"></div>
<div class="ut-seg" id="fu-tank"><button type="button" data-v="92">C152 · 92 lt</button><button type="button" data-v="142" class="on">C152LR · 142 lt</button><button type="button" data-v="152">C172N · 152 lt</button><button type="button" data-v="189">C172N LR · 189 lt</button><button type="button" data-v="200">C172SP · 200 lt</button><button type="button" data-v="235">C172RG · 235 lt</button><button type="button" data-v="289">DA42 · 289 lt</button></div>
<div class="ut-lbl">{T4("Consumo", "Fuel flow", "Consommation", "Consumo")}</div>
<div class="ut-row"><input type="number" id="fu-c" value="30" step="any" inputmode="decimal"><select id="fu-u"><option value="lt">lt/h</option><option value="gal">USgal/h</option><option value="lb">lb/h</option></select></div>
<div class="ut-lbl">{T4("Minuti di volo", "Flight minutes", "Minutes de vol", "Minutos de vuelo")}</div>
<div class="ut-row"><input type="number" id="fu-m" value="" min="0" step="1" inputmode="numeric" placeholder="min"><button type="button" id="fu-add" class="ut-btn">➕ {T4("Aggiungi", "Add", "Ajouter", "Añadir")}</button></div>
<div class="ut-log" id="fu-log"></div>
<div class="ut-res" id="fu-res"></div>
<div class="s">{T4("Carburante convertito con AVGAS 0,72 kg/L (1 lt = 1,587 lb). Il residuo parte dal pieno e sottrae consumo × minuti totali. L'autonomia con riserva sottrae 45 min.", "Fuel converted with AVGAS 0.72 kg/L (1 L = 1.587 lb). Remaining starts from full and subtracts fuel flow × total minutes. Endurance with reserve subtracts 45 min.", "Carburant converti avec AVGAS 0,72 kg/L (1 L = 1,587 lb). Le reste part du plein et soustrait consommation × minutes totales. L'autonomie avec réserve retire 45 min.", "Combustible convertido con AVGAS 0,72 kg/L (1 L = 1,587 lb). El remanente parte del lleno y resta consumo × minutos totales. La autonomía con reserva resta 45 min.")}</div></div>"""


def util_html():
    """Sezione utility per istruttori: conversioni, carburante, componenti del vento."""
    return f"""<div class="card ut"><h2>🧰 {T4("Utility per istruttori", "Instructor utilities", "Utilitaires pour instructeurs", "Utilidades para instructores")}</h2>
<div class="s">{T4("Strumenti di calcolo rapido. Valori indicativi: fanno fede il manuale di volo e i dati reali dell'aeromobile.", "Quick calculators. Indicative values: the flight manual and real aircraft data prevail.", "Calculs rapides. Valeurs indicatives : le manuel de vol et les données réelles de l'avion font foi.", "Cálculos rápidos. Valores indicativos: prevalecen el manual de vuelo y los datos reales de la aeronave.")}</div>
<div class="ut-nav" id="ut-nav"><button type="button" data-u="cv" class="on"><i>⇄</i>{T4("Conversioni", "Conversions", "Conversions", "Conversiones")}</button><button type="button" data-u="wc"><i>🧭</i>{T4("Vento al traverso", "Crosswind", "Vent traversier", "Viento cruzado")}</button><button type="button" data-u="da"><i>🌡️</i>{T4("Quota densità", "Density altitude", "Altitude densité", "Altitud densidad")}</button><button type="button" data-u="e6"><i>🧮</i>{T4("Navigazione", "Navigation", "Navigation", "Navegación")}</button><button type="button" data-u="cl"><i>📐</i>{T4("Salita / discesa", "Climb / descent", "Montée / descente", "Ascenso / descenso")}</button><button type="button" data-u="tn"><i>🔄</i>{T4("Virata", "Turn", "Virage", "Viraje")}</button><button type="button" data-u="vl"><i>🛫</i>{T4("Livelli VFR", "VFR levels", "Niveaux VFR", "Niveles VFR")}</button><button type="button" data-u="pn"><i>🎯</i>{T4("Punto di non ritorno", "Point of no return", "Point de non-retour", "Punto de no retorno")}</button><button type="button" data-u="ch"><i>🗺️</i>{T4("Cartina", "Chart", "Carte", "Carta")}</button></div>
<div class="ut-p" id="ut-cv">
<div class="ut-cats" id="ut-cats"></div>
<div class="ut-row"><input type="number" id="ut-v" value="1" step="any" inputmode="decimal"><select id="ut-u"></select></div>
<div class="ut-out" id="ut-o"></div><div class="s" id="ut-note"></div></div>
<div class="ut-p" id="ut-wc" hidden>
<div class="ut-grid"><label>{T4("Pista (numero)", "Runway (number)", "Piste (numéro)", "Pista (número)")}<input type="number" id="wc-r" value="16" min="1" max="36" step="1" inputmode="numeric"></label>
<label>{T4("Vento da (°)", "Wind from (°)", "Vent de (°)", "Viento de (°)")}<input type="number" id="wc-d" value="" min="0" max="360" step="1" inputmode="numeric" placeholder="°"></label>
<label>{T4("Velocità (kt)", "Speed (kt)", "Vitesse (kt)", "Velocidad (kt)")}<input type="number" id="wc-s" value="" min="0" step="1" inputmode="numeric" placeholder="kt"></label>
<label>{T4("Raffica (kt)", "Gust (kt)", "Rafale (kt)", "Racha (kt)")}<input type="number" id="wc-g" value="" min="0" step="1" inputmode="numeric" placeholder="kt"></label>
<label>{T4("Limite traverso (kt)", "Crosswind limit (kt)", "Limite traversier (kt)", "Límite cruzado (kt)")}<input type="number" id="wc-l" value="15" min="0" step="1" inputmode="numeric"></label></div>
<div class="ut-res" id="wc-res"></div>
<div class="s">{T4("Componente di prua/coda e traverso rispetto alla pista scelta e a quella opposta. Usa la direzione del vento con lo stesso riferimento (veri o magnetici) della pista.", "Head/tailwind and crosswind components for the chosen runway and its opposite. Use wind direction with the same reference (true or magnetic) as the runway.", "Composantes face/dos et traversière pour la piste choisie et son opposée. Utilisez une direction du vent de même référence que la piste.", "Componentes de frente/cola y cruzado para la pista elegida y la opuesta. Usa una dirección del viento con la misma referencia que la pista.")}</div></div>
<div class="ut-p" id="ut-da" hidden>
<div class="ut-grid"><label>{T4("Quota aeroporto (ft)", "Field elevation (ft)", "Altitude aérodrome (ft)", "Elevación (ft)")}<input type="number" id="da-e" value="62" step="any" inputmode="decimal"></label>
<label>QNH (hPa)<input type="number" id="da-q" value="1013" step="any" inputmode="decimal"></label>
<label>{T4("Temperatura (°C)", "Temperature (°C)", "Température (°C)", "Temperatura (°C)")}<input type="number" id="da-t" value="15" step="any" inputmode="decimal"></label>
<label>{T4("Punto di rugiada (°C, facoltativo)", "Dew point (°C, optional)", "Point de rosée (°C, facultatif)", "Punto de rocío (°C, opcional)")}<input type="number" id="da-d" value="" step="any" inputmode="decimal"></label></div>
<div class="ut-out" id="da-o"></div>
<div class="s">{T4("Quota pressione = quota + (1013,25 − QNH) × 27 ft/hPa. Quota densità = quota pressione + 120 ft × (T − ISA). Base nubi stimata = (T − Td) × 400 ft sul suolo. Valori indicativi: usare i dati del manuale di volo.", "Pressure altitude = elevation + (1013.25 − QNH) × 27 ft/hPa. Density altitude = pressure altitude + 120 ft × (T − ISA). Estimated cloud base = (T − Td) × 400 ft AGL. Indicative values: use the flight manual data.", "Altitude pression = altitude + (1013,25 − QNH) × 27 ft/hPa. Altitude densité = altitude pression + 120 ft × (T − ISA). Base des nuages estimée = (T − Td) × 400 ft sol. Valeurs indicatives : utiliser les données du manuel de vol.", "Altitud presión = elevación + (1013,25 − QNH) × 27 ft/hPa. Altitud densidad = altitud presión + 120 ft × (T − ISA). Base de nubes estimada = (T − Td) × 400 ft sobre el suelo. Valores indicativos: use los datos del manual de vuelo.")}</div></div>
<div class="ut-p" id="ut-e6" hidden>
<div class="ut-grid"><label>{T4("Rotta vera TC (°)", "True course TC (°)", "Route vraie TC (°)", "Rumbo verdadero TC (°)")}<input type="number" id="e6-c" value="" min="0" max="360" step="1" inputmode="numeric" placeholder="°"></label>
<label>TAS (kt)<input type="number" id="e6-a" value="100" min="1" step="1" inputmode="numeric"></label>
<label>{T4("Vento da (°)", "Wind from (°)", "Vent de (°)", "Viento de (°)")}<input type="number" id="e6-d" value="" min="0" max="360" step="1" inputmode="numeric" placeholder="°"></label>
<label>{T4("Vento (kt)", "Wind (kt)", "Vent (kt)", "Viento (kt)")}<input type="number" id="e6-w" value="" min="0" step="1" inputmode="numeric" placeholder="kt"></label>
<label>{T4("Distanza (NM)", "Distance (NM)", "Distance (NM)", "Distancia (NM)")}<input type="number" id="e6-n" value="" min="0" step="any" inputmode="decimal" placeholder="NM"></label>
<label>{T4("Variazione magn. (° E+, W−)", "Magnetic variation (° E+, W−)", "Variation magn. (° E+, W−)", "Variación magn. (° E+, W−)")}<input type="number" id="e6-v" value="" step="any" inputmode="decimal" placeholder="°"></label>
<label>{T4("Quota da perdere (ft)", "Altitude to lose (ft)", "Altitude à perdre (ft)", "Altitud a perder (ft)")}<input type="number" id="e6-h" value="" min="0" step="100" inputmode="numeric" placeholder="ft"></label></div>
<div class="ut-out" id="e6-o"></div>
<div class="s">{T4("Triangolo del vento: correzione di deriva, prua, velocità al suolo e tempo. Top of descent con la regola 3:1 (3 NM ogni 1000 ft). Indicativo: verifica sempre con i dati di volo.", "Wind triangle: wind correction angle, heading, ground speed and time. Top of descent by the 3:1 rule (3 NM per 1000 ft). Indicative: always cross-check with flight data.", "Triangle des vents : correction de dérive, cap, vitesse sol et temps. Début de descente par la règle 3:1 (3 NM par 1000 ft). Indicatif : toujours recouper avec les données de vol.", "Triángulo de vientos: corrección de deriva, rumbo, velocidad sobre el suelo y tiempo. Inicio del descenso con la regla 3:1 (3 NM por 1000 ft). Indicativo: contraste siempre con los datos de vuelo.")}</div></div>
<div class="ut-p" id="ut-cl" hidden>
<div class="ut-grid"><label>{T4("Quota da guadagnare/perdere (ft)", "Altitude to gain/lose (ft)", "Altitude à gagner/perdre (ft)", "Altitud a ganar/perder (ft)")}<input type="number" id="cl-h" value="" min="0" step="100" inputmode="numeric" placeholder="ft"></label>
<label>{T4("Distanza (NM)", "Distance (NM)", "Distance (NM)", "Distancia (NM)")}<input type="number" id="cl-n" value="" min="0" step="any" inputmode="decimal" placeholder="NM"></label>
<label>{T4("Velocità al suolo (kt)", "Ground speed (kt)", "Vitesse sol (kt)", "Velocidad suelo (kt)")}<input type="number" id="cl-g" value="" min="1" step="1" inputmode="numeric" placeholder="kt"></label></div>
<div class="ut-out" id="cl-o"></div>
<div class="s">{T4("Gradiente richiesto, angolo e rateo (ft/min) per salire o scendere di una certa quota su una certa distanza. Indicativo.", "Required gradient, angle and rate (ft/min) to climb or descend a given altitude over a given distance. Indicative.", "Gradient requis, angle et taux (ft/min) pour monter ou descendre d'une altitude donnée sur une distance donnée. Indicatif.", "Gradiente requerido, ángulo y régimen (ft/min) para ascender o descender una altitud dada en una distancia dada. Indicativo.")}</div></div>
<div class="ut-p" id="ut-tn" hidden>
<div class="ut-grid"><label>{T4("Velocità vera TAS (kt)", "True airspeed TAS (kt)", "Vitesse vraie TAS (kt)", "Velocidad verdadera TAS (kt)")}<input type="number" id="tn-a" value="90" min="1" step="1" inputmode="numeric"></label>
<label>{T4("Inclinazione (°)", "Bank angle (°)", "Inclinaison (°)", "Inclinación (°)")}<input type="number" id="tn-b" value="30" min="1" max="75" step="1" inputmode="numeric"></label></div>
<div class="ut-out" id="tn-o"></div>
<div class="s">{T4("Raggio = V² / (g · tan inclinazione). Virata standard = 3°/s (360° in 2 minuti). Il fattore di carico fa salire la velocità di stallo di √n. Indicativo.", "Radius = V² / (g · tan bank). Standard-rate turn = 3°/s (360° in 2 minutes). The load factor raises the stall speed by √n. Indicative.", "Rayon = V² / (g · tan inclinaison). Virage standard = 3°/s (360° en 2 minutes). Le facteur de charge augmente la vitesse de décrochage de √n. Indicatif.", "Radio = V² / (g · tan inclinación). Viraje estándar = 3°/s (360° en 2 minutos). El factor de carga aumenta la velocidad de pérdida en √n. Indicativo.")}</div></div>
<div class="ut-p" id="ut-vl" hidden>
<div class="ut-grid"><label>{T4("Rotta magnetica (°)", "Magnetic track (°)", "Route magnétique (°)", "Rumbo magnético (°)")}<input type="number" id="vl-t" value="" min="0" max="360" step="1" inputmode="numeric" placeholder="°"></label></div>
<div class="ut-out" id="vl-o"></div>
<div class="s">{T4("Regola semicircolare per il VFR (sopra 3000 ft AMSL o 1000 ft AGL, se il più alto): rotta 000–179° livelli dispari + 500 ft, rotta 180–359° livelli pari + 500 ft. Verifica sempre AIP e spazi aerei: la quota non sostituisce clearance e limiti locali.", "Semicircular rule for VFR (above 3000 ft AMSL or 1000 ft AGL, whichever is higher): track 000–179° odd levels + 500 ft, track 180–359° even levels + 500 ft. Always check the AIP and airspace: the level does not replace clearances and local limits.", "Règle semi-circulaire pour le VFR (au-dessus de 3000 ft AMSL ou 1000 ft AGL, le plus haut) : route 000–179° niveaux impairs + 500 ft, route 180–359° niveaux pairs + 500 ft. Vérifiez toujours l'AIP et les espaces aériens.", "Regla semicircular para VFR (sobre 3000 ft AMSL o 1000 ft AGL, el mayor): rumbo 000–179° niveles impares + 500 ft, rumbo 180–359° niveles pares + 500 ft. Compruebe siempre el AIP y los espacios aéreos.")}</div></div>
<div class="ut-p" id="ut-pn" hidden>
<div class="ut-grid"><label>{T4("Autonomia utile (min)", "Usable endurance (min)", "Autonomie utile (min)", "Autonomía útil (min)")}<input type="number" id="pn-e" value="" min="1" step="1" inputmode="numeric" placeholder="min"></label>
<label>{T4("Vel. suolo all'andata (kt)", "Outbound ground speed (kt)", "Vitesse sol aller (kt)", "Velocidad suelo ida (kt)")}<input type="number" id="pn-o" value="" min="1" step="1" inputmode="numeric" placeholder="kt"></label>
<label>{T4("Vel. suolo al ritorno (kt)", "Return ground speed (kt)", "Vitesse sol retour (kt)", "Velocidad suelo vuelta (kt)")}<input type="number" id="pn-r" value="" min="1" step="1" inputmode="numeric" placeholder="kt"></label></div>
<div class="ut-out" id="pn-o2"></div>
<div class="s">{T4("Tempo e distanza dopo i quali bisogna tornare indietro per rientrare con l'autonomia utile (sottrai prima la riserva). Con vento diverso all'andata e al ritorno il punto si sposta.", "Time and distance after which you must turn back to return within the usable endurance (subtract the reserve first). With different wind outbound and return the point moves.", "Temps et distance après lesquels il faut faire demi-tour pour rentrer avec l'autonomie utile (retirez d'abord la réserve).", "Tiempo y distancia tras los cuales hay que regresar para volver con la autonomía útil (reste antes la reserva).")}</div></div>
<div class="ut-p" id="ut-ch" hidden>{chart_html()}</div>
</div>"""

def chart_html():
    """Cartina ENR 6.3 (Roma VFR Area) per consultazione, con avviso di non aggiornamento."""
    return f"""<div class="ut-lbl">{T4("Cartina Roma VFR Area", "Roma VFR Area chart", "Carte Roma VFR Area", "Carta Roma VFR Area")}</div>
<div class="ut-ban">⚠ {T4("Cartina non aggiornata, far sempre riferimento ad AIP, ENR 6.3.", "Chart not updated, always refer to AIP, ENR 6.3.", "Carte non mise à jour, se référer toujours à l'AIP, ENR 6.3.", "Carta no actualizada, consultar siempre el AIP, ENR 6.3.")}</div>
<div class="s">{T4("ENR 6.3-7 · AIRAC in vigore dal 26 NOV 2026 · informazioni aggiornate al 03 SEP 2026. Solo per consultazione.", "ENR 6.3-7 · AIRAC effective 26 NOV 2026 · information updated to 03 SEP 2026. For consultation only.", "ENR 6.3-7 · AIRAC en vigueur le 26 NOV 2026 · informations à jour au 03 SEP 2026. Consultation seulement.", "ENR 6.3-7 · AIRAC vigente desde el 26 NOV 2026 · información actualizada al 03 SEP 2026. Solo consulta.")}</div>
<div class="ut-nav"><button type="button" id="ch-m">−</button><button type="button" id="ch-p">＋</button><button type="button" id="ch-f">{T4("Adatta", "Fit", "Ajuster", "Ajustar")}</button><a class="ut-lnk" href="roma_vfr_area.jpg" target="_blank" rel="noopener">{T4("Apri a schermo intero", "Open full screen", "Ouvrir en plein écran", "Abrir a pantalla completa")}</a></div>
<div class="ch-v" id="ch-v"><img id="ch-i" alt="Roma VFR Area ENR 6.3" loading="lazy" decoding="async" src="roma_vfr_area.jpg"></div>"""

CHART_JS = "<script>" + r"""(function(){var i=document.getElementById("ch-i"),v=document.getElementById("ch-v");if(!i)return;var z=100;
function ap(){i.style.width=z+"%"}
document.getElementById("ch-p").onclick=function(){z=Math.min(800,Math.round(z*1.5));ap()};document.getElementById("ch-m").onclick=function(){z=Math.max(100,Math.round(z/1.5));ap()};document.getElementById("ch-f").onclick=function(){z=100;ap();v.scrollTo(0,0)};ap();
})();""" + "</script>"


UTIL_JS = "<script>"+r"""(function(){
var $=function(i){return document.getElementById(i)},L=window.LANG||"it",
I={it:{mn:"min",res:"Residuo",con:"Consumato",end:"Autonomia residua",endr:"Autonomia con riserva 45 min",none:"Inserisci consumo e minuti.",head:"vento in prua",tail:"vento in coda",r:"da destra",l:"da sinistra",cross:"Traverso",gust:"Raffica",rw:"Pista",ok:"entro il limite",over:"OLTRE il limite",en:"Esaurito",inp:"Inserisci direzione e velocità del vento.",clr:"Azzera"},
en:{mn:"min",res:"Remaining",con:"Used",end:"Endurance left",endr:"Endurance with 45 min reserve",none:"Enter fuel flow and minutes.",head:"headwind",tail:"tailwind",r:"from the right",l:"from the left",cross:"Crosswind",gust:"Gust",rw:"Runway",ok:"within limit",over:"OVER the limit",en:"Empty",inp:"Enter wind direction and speed.",clr:"Reset"},
fr:{mn:"min",res:"Reste",con:"Consommé",end:"Autonomie restante",endr:"Autonomie avec réserve 45 min",none:"Saisissez consommation et minutes.",head:"vent de face",tail:"vent arrière",r:"de la droite",l:"de la gauche",cross:"Traversier",gust:"Rafale",rw:"Piste",ok:"dans la limite",over:"AU-DELÀ de la limite",en:"Épuisé",inp:"Saisissez direction et vitesse du vent.",clr:"Remise à zéro"},
es:{mn:"min",res:"Remanente",con:"Consumido",end:"Autonomía restante",endr:"Autonomía con reserva 45 min",none:"Introduce consumo y minutos.",head:"viento de frente",tail:"viento de cola",r:"por la derecha",l:"por la izquierda",cross:"Cruzado",gust:"Racha",rw:"Pista",ok:"dentro del límite",over:"POR ENCIMA del límite",en:"Agotado",inp:"Introduce dirección y velocidad del viento.",clr:"Reiniciar"}}[L]||{},
nav=$("ut-nav");if(!nav)return;
nav.querySelectorAll("button").forEach(function(b){b.onclick=function(){nav.querySelectorAll("button").forEach(function(x){x.classList.toggle("on",x===b)});["cv","wc","da","e6","cl","tn","vl","pn","ch"].forEach(function(k){$("ut-"+k).hidden=k!==b.dataset.u})}});
function fmt(x){if(!isFinite(x))return"–";var a=Math.abs(x);if(a===0)return"0";if(a>=1e6||a<1e-3)return x.toExponential(3);var d=a>=1000?0:a>=100?1:a>=10?2:3;return String(+x.toFixed(d))}
var CV=[
{n:{it:"Velocità",en:"Speed",fr:"Vitesse",es:"Velocidad"},u:[["kt",1],["km/h",1.852],["m/s",.514444],["mph",1.150779],["ft/min",101.2686]]},
{n:{it:"Distanza",en:"Distance",fr:"Distance",es:"Distancia"},u:[["NM",1],["km",1.852],["SM",1.150779],["m",1852],["ft",6076.12]]},
{n:{it:"Quota",en:"Height",fr:"Hauteur",es:"Altura"},u:[["ft",1],["m",.3048],["FL",.01],["cm",30.48],["in",12]]},
{n:{it:"Temperatura",en:"Temperature",fr:"Température",es:"Temperatura"},t:1,u:[["°C"],["°F"],["K"]]},
{n:{it:"Pressione",en:"Pressure",fr:"Pression",es:"Presión"},u:[["hPa",1],["inHg",.02953],["mmHg",.750062],["kPa",.1]]},
{n:{it:"Massa",en:"Mass",fr:"Masse",es:"Masa"},u:[["kg",1],["lb",2.204623],["g",1000]]},
{n:{it:"Volume",en:"Volume",fr:"Volume",es:"Volumen"},u:[["L",1],["USgal",.264172],["imp gal",.219969],["m³",.001]]},
{n:{it:"Carburante AVGAS",en:"AVGAS fuel",fr:"Carburant AVGAS",es:"Combustible AVGAS"},u:[["L",1],["USgal",.264172],["kg",.72],["lb",1.587329]],note:{it:"Densità AVGAS 100LL: 0,72 kg/L",en:"AVGAS 100LL density: 0.72 kg/L",fr:"Densité AVGAS 100LL : 0,72 kg/L",es:"Densidad AVGAS 100LL: 0,72 kg/L"}}];
var ci=0;
function toBase(c,u,v){if(c.t){return u===0?v:u===1?(v-32)*5/9:v-273.15}return v/c.u[u][1]}
function fromBase(c,u,b){if(c.t){return u===0?b:u===1?b*9/5+32:b+273.15}return b*c.u[u][1]}
function cvDraw(){var c=CV[ci],v=parseFloat($("ut-v").value),u=+$("ut-u").value,o="";
if(isFinite(v)){var b=toBase(c,u,v);c.u.forEach(function(x,i){if(i===u)return;o+='<div class="ut-c"><small>'+x[0]+'</small><b>'+fmt(fromBase(c,i,b))+'</b></div>'})}
$("ut-o").innerHTML=o;$("ut-note").textContent=c.note?(c.note[L]||c.note.it):""}
function cvCat(i){ci=i;var c=CV[i];$("ut-u").innerHTML=c.u.map(function(x,k){return'<option value="'+k+'">'+x[0]+'</option>'}).join("");$("ut-cats").querySelectorAll("button").forEach(function(b,k){b.classList.toggle("on",k===i)});cvDraw()}
$("ut-cats").innerHTML=CV.map(function(c){return'<button type="button">'+(c.n[L]||c.n.it)+'</button>'}).join("");
$("ut-cats").querySelectorAll("button").forEach(function(b,i){b.onclick=function(){cvCat(i)}});
$("ut-v").oninput=cvDraw;$("ut-u").onchange=cvDraw;cvCat(0);
window.ACS={name:function(t){var b=document.querySelector('#fu-tank button[data-v="'+t+'"]');return b?b.textContent.split(" · ")[0]:"Cessna 172"},kind:function(t){return t===289?"da42":t<=142?"c152":"c172"},
polys:function(k){var q=k==="c172"?1.07:1,P=[{p:[[-.055,-.42],[.055,-.42],[.055,.3],[0,.46],[-.055,.3]],a:0,b:.07,c:"#f4f6f8"},{p:[[-.5*q,0],[.5*q,0],[.5*q,.17],[-.5*q,.17]],a:.05,b:.075,c:"#ffffff"},{p:[[-.2,-.44],[.2,-.44],[.2,-.34],[-.2,-.34]],a:.03,b:.05,c:"#ffffff"},{p:[[-.012,-.44],[.012,-.44],[.012,-.28],[-.012,-.28]],a:.05,b:.15,c:"#e53935"}];
if(k==="da42"){P[1].a=0;P[1].b=.025;P.push({p:[[-.27,-.06],[-.2,-.06],[-.2,.24],[-.27,.24]],a:0,b:.06,c:"#9aa3ad"},{p:[[.2,-.06],[.27,-.06],[.27,.24],[.2,.24]],a:0,b:.06,c:"#9aa3ad"})}return P},
svg:function(k,px){var h="";this.polys(k).forEach(function(o){h+='<polygon points="'+o.p.map(function(v){return v[0]+","+(-v[1])}).join(" ")+'" fill="'+o.c+'" stroke="#44546a" stroke-width=".014" stroke-linejoin="round"/>'});return '<svg width="'+px+'" height="'+px+'" viewBox="-.6 -.6 1.2 1.2">'+h+'</svg>'}};
var FS={tank:142,c:30,u:"lt",log:[]};try{var q=JSON.parse(localStorage.getItem("fuel")||"{}");if([92,142,152,189,200,235,289].indexOf(q.tank)>=0)FS.tank=q.tank;if(q.c>0)FS.c=q.c;if(q.u==="lt"||q.u==="gal"||q.u==="lb")FS.u=q.u;if(q.log&&q.log.length)FS.log=q.log.filter(function(x){return x>0&&x<1500})}catch(e){}
function fsave(){try{localStorage.setItem("fuel",JSON.stringify(FS))}catch(e){}}
function perH(){var c=parseFloat($("fu-c").value);if(!(c>0))return 0;return FS.u==="lt"?c:FS.u==="gal"?c*3.78541:c/1.587329}
function hm(h){if(!(h>0))return"0:00";var m=Math.round(h*60);return Math.floor(m/60)+":"+("0"+(m%60)).slice(-2)}
function fuDraw(){var r=perH(),tot=FS.log.reduce(function(a,b){return a+b},0),used=r*tot/60,res=Math.max(0,FS.tank-used),h=r>0?res/r:0,hr=Math.max(0,h-.75);
document.querySelectorAll("#fu-tank button").forEach(function(b){b.classList.toggle("on",+b.dataset.v===FS.tank)});var ac=$("fu-ac");if(ac)ac.innerHTML=ACS.svg(ACS.kind(FS.tank),84)+"<div><b>"+ACS.name(FS.tank)+"</b><small>"+FS.tank+" L</small></div>";
$("fu-log").innerHTML=FS.log.map(function(m,i){return'<span class="nwc" data-i="'+i+'">'+m+" "+I.mn+' ✕</span>'}).join("")+(FS.log.length?'<span class="nwc c" data-i="c">'+I.clr+" ("+tot+" "+I.mn+")</span>":"");
$("fu-log").querySelectorAll(".nwc").forEach(function(c){c.onclick=function(){var i=c.dataset.i;if(i==="c")FS.log=[];else FS.log.splice(+i,1);fsave();fuDraw()}});
if(!(r>0)){$("fu-res").innerHTML='<div class="s">'+I.none+"</div>";return}
var pc=Math.max(0,Math.min(100,res/FS.tank*100)),cl=h<2?"c3":h<3?"c1":"c0";
$("fu-res").innerHTML='<div class="ut-bar"><i class="'+cl+'" style="width:'+pc.toFixed(0)+'%"></i></div><div class="ut-cs"><div class="ut-c"><small>'+I.res+' (L)</small><b>'+fmt(res)+'</b></div><div class="ut-c"><small>'+I.res+' (USgal)</small><b>'+fmt(res*.264172)+'</b></div><div class="ut-c"><small>'+I.res+' (lb)</small><b>'+fmt(res*1.587329)+'</b></div><div class="ut-c '+cl+'"><small>'+I.end+'</small><b>'+(res<=0?I.en:hm(h)+" h")+'</b></div><div class="ut-c"><small>'+I.endr+'</small><b>'+hm(hr)+' h</b></div><div class="ut-c"><small>'+I.con+' (L)</small><b>'+fmt(used)+'</b></div></div>'}
document.querySelectorAll("#fu-tank button").forEach(function(b){b.onclick=function(){FS.tank=+b.dataset.v;fsave();fuDraw()}});
$("fu-c").value=FS.c;$("fu-u").value=FS.u;
$("fu-c").oninput=function(){var c=parseFloat($("fu-c").value);if(c>0)FS.c=c;fsave();fuDraw()};$("fu-u").onchange=function(){FS.u=$("fu-u").value;fsave();fuDraw()};
function fadd(){var m=parseFloat($("fu-m").value);if(m>0&&m<1500){FS.log.push(Math.round(m));$("fu-m").value="";fsave();fuDraw()}}
$("fu-add").onclick=fadd;$("fu-m").onkeydown=function(e){if(e.key==="Enter"){e.preventDefault();fadd()}};fuDraw();
function wcDraw(){var rw=parseFloat($("wc-r").value),d=parseFloat($("wc-d").value),s=parseFloat($("wc-s").value),g=parseFloat($("wc-g").value),lm=parseFloat($("wc-l").value),o="";
if(!(rw>=1&&rw<=36)||!isFinite(d)||!(s>=0)){$("wc-res").innerHTML='<div class="s">'+I.inp+"</div>";return}
function comp(h,w){var a=(d-h)*Math.PI/180;return{hd:w*Math.cos(a),cx:w*Math.sin(a)}}
function one(lbl,c){var hd=Math.round(c.hd),cx=Math.round(Math.abs(c.cx)),side=c.cx>=0?I.r:I.l,bad=lm>0&&cx>lm;return'<div class="ut-c '+(bad?"c3":(lm>0&&cx>=lm*.8)?"c2":"c0")+'"><small>'+lbl+'</small><b>'+(hd>=0?"▼ ":"▲ ")+Math.abs(hd)+" kt "+(hd>=0?I.head:I.tail)+'</b><b>'+I.cross+" "+cx+" kt "+(cx?side:"")+'</b><small>'+(bad?I.over:I.ok)+"</small></div>"}
function rowFor(num,h){var c1=comp(h,s),c2=(isFinite(g)&&g>s)?comp(h,g):null;return'<div class="ut-rw"><b>'+I.rw+" "+("0"+num).slice(-2)+"</b>"+one(I.gust&&c2?"":"",c1)+(c2?one(I.gust+" "+g+" kt",c2):"")+"</div>"}
var rec=((rw+17)%36)+1;$("wc-res").innerHTML=rowFor(rw,rw*10)+rowFor(rec,rec*10)}
["wc-r","wc-d","wc-s","wc-g","wc-l"].forEach(function(i){$(i).oninput=wcDraw});wcDraw();
var LB={it:{pa:"Quota pressione",isa:"Dev. ISA",da:"Quota densità",cb:"Base nubi (stima)",ft:"ft",wca:"Correzione deriva",th:"Prua vera",mh:"Prua magnetica",gs:"Vel. suolo",ete:"Tempo (ETE)",tod:"Top of descent",nm:"NM prima",inp:"Inserisci i dati.",nowind:"Nessuna rotta valida",ngs:"Vento troppo forte per la rotta"},en:{pa:"Pressure altitude",isa:"ISA dev.",da:"Density altitude",cb:"Cloud base (est.)",ft:"ft",wca:"Wind correction",th:"True heading",mh:"Magnetic heading",gs:"Ground speed",ete:"Time (ETE)",tod:"Top of descent",nm:"NM before",inp:"Enter the data.",nowind:"No valid course",ngs:"Wind too strong for the course"},fr:{pa:"Altitude pression",isa:"Écart ISA",da:"Altitude densité",cb:"Base nuages (est.)",ft:"ft",wca:"Correction de dérive",th:"Cap vrai",mh:"Cap magnétique",gs:"Vitesse sol",ete:"Temps (ETE)",tod:"Début de descente",nm:"NM avant",inp:"Saisissez les données.",nowind:"Route non valide",ngs:"Vent trop fort pour la route"},es:{pa:"Altitud presión",isa:"Desv. ISA",da:"Altitud densidad",cb:"Base nubes (est.)",ft:"ft",wca:"Corrección de deriva",th:"Rumbo verdadero",mh:"Rumbo magnético",gs:"Vel. suelo",ete:"Tiempo (ETE)",tod:"Inicio del descenso",nm:"NM antes",inp:"Introduce los datos.",nowind:"Rumbo no válido",ngs:"Viento demasiado fuerte"}}[L]||{};
function daDraw(){var e=parseFloat($("da-e").value),q=parseFloat($("da-q").value),t=parseFloat($("da-t").value),d=parseFloat($("da-d").value);
if(!isFinite(e)||!(q>800&&q<1100)||!isFinite(t)){$("da-o").innerHTML='<div class="s">'+LB.inp+"</div>";return}
var pa=e+(1013.25-q)*27,isa=15-1.98*pa/1000,dv=t-isa,da=pa+120*dv,cls=da-e>3000?"c3":da-e>1500?"c2":"c0",o='<div class="ut-c"><small>'+LB.pa+'</small><b>'+Math.round(pa)+" ft</b></div><div class=\"ut-c\"><small>"+LB.isa+'</small><b>'+(dv>=0?"+":"")+dv.toFixed(1)+" °C</b></div><div class=\"ut-c "+cls+'"><small>'+LB.da+'</small><b>'+Math.round(da)+" ft</b></div>";
if(isFinite(d)&&t>=d)o+='<div class="ut-c"><small>'+LB.cb+'</small><b>'+Math.round((t-d)*400/100)*100+" ft AGL</b></div>";$("da-o").innerHTML=o}
["da-e","da-q","da-t","da-d"].forEach(function(i){$(i).oninput=daDraw});daDraw();
function e6Draw(){var tc=parseFloat($("e6-c").value),a=parseFloat($("e6-a").value),wd=parseFloat($("e6-d").value),ws=parseFloat($("e6-w").value),nm=parseFloat($("e6-n").value),v=parseFloat($("e6-v").value),hh=parseFloat($("e6-h").value),r=Math.PI/180,o="";
if(!isFinite(tc)||!(a>0)){$("e6-o").innerHTML='<div class="s">'+LB.inp+"</div>";return}
if(!isFinite(wd)||!isFinite(ws))ws=0,wd=0;var x=ws*Math.sin((wd-tc)*r)/a;if(Math.abs(x)>=1){$("e6-o").innerHTML='<div class="s">'+LB.ngs+"</div>";return}
var wca=Math.asin(x)/r,th=(tc+wca+360)%360,gs=a*Math.cos(wca*r)-ws*Math.cos((wd-tc)*r);if(!(gs>0)){$("e6-o").innerHTML='<div class="s">'+LB.ngs+"</div>";return}
o+='<div class="ut-c"><small>'+LB.wca+'</small><b>'+(wca>=0?"+":"")+wca.toFixed(0)+"°</b></div><div class=\"ut-c\"><small>"+LB.th+'</small><b>'+("00"+Math.round(th)%360).slice(-3)+"°</b></div>";
if(isFinite(v))o+='<div class="ut-c"><small>'+LB.mh+'</small><b>'+("00"+Math.round((th-v+360)%360)%360).slice(-3)+"°</b></div>";
o+='<div class="ut-c"><small>'+LB.gs+'</small><b>'+Math.round(gs)+" kt</b></div>";
if(nm>0){var m=nm/gs*60;o+='<div class="ut-c"><small>'+LB.ete+'</small><b>'+Math.floor(m/60)+":"+("0"+Math.round(m%60)).slice(-2)+" h</b></div>"}
if(hh>0)o+='<div class="ut-c"><small>'+LB.tod+'</small><b>'+(hh/1000*3).toFixed(1)+" "+LB.nm+"</b></div>";$("e6-o").innerHTML=o}
["e6-c","e6-a","e6-d","e6-w","e6-n","e6-v","e6-h"].forEach(function(i){$(i).oninput=e6Draw});e6Draw();
function Q(a){return a[{it:0,en:1,fr:2,es:3}[L]||0]}
function cell(l,v,c){return '<div class="ut-c '+(c||"")+'"><small>'+l+'</small><b>'+v+'</b></div>'}
function clDraw(){var h=parseFloat($("cl-h").value),n=parseFloat($("cl-n").value),g=parseFloat($("cl-g").value),o=$("cl-o");
if(!(h>=0)||!(n>0)){o.innerHTML='<div class="s">'+Q(["Inserisci quota e distanza.","Enter altitude and distance.","Saisissez altitude et distance.","Introduce altitud y distancia."])+"</div>";return}
var gr=h/n,ang=Math.atan(h/(n*6076.12))*180/Math.PI,x=cell(Q(["Gradiente","Gradient","Gradient","Gradiente"]),Math.round(gr)+" ft/NM")+cell(Q(["Angolo","Angle","Angle","Ángulo"]),ang.toFixed(1)+"°")+cell(Q(["Pendenza","Slope","Pente","Pendiente"]),(gr/60.76).toFixed(1)+" %");
if(g>0){var m=n/g*60;x+=cell(Q(["Rateo richiesto","Required rate","Taux requis","Régimen requerido"]),Math.round(h/m/10)*10+" ft/min")+cell(Q(["Tempo","Time","Temps","Tiempo"]),Math.floor(m/60)+":"+("0"+Math.round(m%60)).slice(-2)+" h")}o.innerHTML=x}
["cl-h","cl-n","cl-g"].forEach(function(i){$(i).oninput=clDraw});clDraw();
function tnDraw(){var a=parseFloat($("tn-a").value),b=parseFloat($("tn-b").value),o=$("tn-o");
if(!(a>0)||!(b>0&&b<80)){o.innerHTML='<div class="s">'+Q(["Inserisci TAS e inclinazione.","Enter TAS and bank angle.","Saisissez TAS et inclinaison.","Introduce TAS e inclinación."])+"</div>";return}
var t=Math.tan(b*Math.PI/180),rf=a*a/(11.26*t),rate=1091*t/a,n=1/Math.cos(b*Math.PI/180),std=Math.atan(a*3/1091)*180/Math.PI;
o.innerHTML=cell(Q(["Raggio","Radius","Rayon","Radio"]),Math.round(rf)+" ft ("+Math.round(rf*.3048)+" m)")+cell(Q(["Rateo di virata","Turn rate","Taux de virage","Régimen de viraje"]),rate.toFixed(1)+"°/s")+cell(Q(["360° in","360° in","360° en","360° en"]),Math.round(360/rate)+" s")+cell(Q(["Inclinazione virata standard","Standard-rate bank","Inclinaison virage standard","Inclinación viraje estándar"]),std.toFixed(0)+"°")+cell(Q(["Fattore di carico","Load factor","Facteur de charge","Factor de carga"]),n.toFixed(2)+" g")+cell(Q(["Stallo","Stall speed","Décrochage","Pérdida"]),"+"+Math.round((Math.sqrt(n)-1)*100)+" %",n>1.5?"c2":"")}
["tn-a","tn-b"].forEach(function(i){$(i).oninput=tnDraw});tnDraw();
function vlDraw(){var t=parseFloat($("vl-t").value),o=$("vl-o");
if(!(t>=0&&t<=360)){o.innerHTML='<div class="s">'+Q(["Inserisci la rotta magnetica.","Enter the magnetic track.","Saisissez la route magnétique.","Introduce el rumbo magnético."])+"</div>";return}
var east=(t%360)<180,l=[];for(var k=east?3:4;k<=(east?11:12);k+=2)l.push((k*1000+500)+" ft");
o.innerHTML=cell(Q(["Semicerchio","Semicircle","Demi-cercle","Semicírculo"]),east?"000–179°":"180–359°")+cell(Q(["Livelli","Levels","Niveaux","Niveles"]),l.join(" · "))}
$("vl-t").oninput=vlDraw;vlDraw();
function pnDraw(){var e=parseFloat($("pn-e").value),a=parseFloat($("pn-o").value),r=parseFloat($("pn-r").value),o=$("pn-o2");
if(!(e>0&&a>0&&r>0)){o.innerHTML='<div class="s">'+Q(["Inserisci autonomia e velocità al suolo.","Enter endurance and ground speeds.","Saisissez autonomie et vitesses sol.","Introduce autonomía y velocidades suelo."])+"</div>";return}
var t=e*r/(a+r),d=t/60*a;
o.innerHTML=cell(Q(["Tempo al PNR","Time to PNR","Temps au PNR","Tiempo al PNR"]),Math.floor(t/60)+":"+("0"+Math.round(t%60)).slice(-2)+" h ("+Math.round(t)+" min)")+cell(Q(["Distanza al PNR","Distance to PNR","Distance au PNR","Distancia al PNR"]),d.toFixed(0)+" NM")+cell(Q(["Rientro","Return","Retour","Regreso"]),Math.round(e-t)+" min")}
["pn-e","pn-o","pn-r"].forEach(function(i){$(i).oninput=pnDraw});pnDraw();

})();
"""+"</script>"

THEME_JS = r"""<script>(function(){var K="thm",O=null,ST=null;
function mode(){var v="a";try{v=localStorage.getItem(K)||"a"}catch(e){}return v==="n"||v==="d"?v:"a"}
window.__isDark=function(){var m=mode();if(m==="n")return false;if(m==="d")return false;try{return matchMedia("(prefers-color-scheme:dark)").matches}catch(e){return false}};
function apply(){var m=mode();if(!ST){ST=[].slice.call(document.querySelectorAll("style"));O=ST.map(function(e){return e.textContent})}
ST.forEach(function(e,i){var t=O[i];if(m!=="a")t=t.replace(/\(\s*prefers-color-scheme\s*:\s*dark\s*\)/g,"(max-width:0px)").replace(/\(\s*prefers-color-scheme\s*:\s*light\s*\)/g,"(min-width:0px)");if(e.textContent!==t)e.textContent=t});
var h=document.documentElement;if(m==="n")h.setAttribute("data-th","n");else h.removeAttribute("data-th");h.style.colorScheme=m==="n"?"dark":m==="d"?"light":"";
var b=document.getElementById("thm");if(b){b.textContent=m==="n"?"☾":m==="d"?"☀":"◐";b.title=m==="n"?"Schermo: notte":m==="d"?"Schermo: giorno":"Schermo: automatico";b.setAttribute("aria-label",b.title)}
try{if(window.__swlTh)window.__swlTh()}catch(e){}}
window.__thmApply=apply;
document.addEventListener("click",function(e){var b=e.target.closest&&e.target.closest("#thm");if(!b)return;var m=mode(),n=m==="a"?"n":m==="n"?"d":"a";try{localStorage.setItem(K,n)}catch(x){}apply()});
if(document.readyState==="loading")document.addEventListener("DOMContentLoaded",apply);else apply()})();</script>"""

OMC_JS = r"""<script>(function(){var f=window.fetch,C={},P={},TTL=900000,H={"Content-Type":"application/json"};
try{C=JSON.parse(localStorage.getItem("omc2")||"{}");var n0=Date.now();Object.keys(C).forEach(function(k){if(n0-C[k].t>3600000)delete C[k]})}catch(e){C={}}
function sv(){try{var k=Object.keys(C).sort(function(a,b){return C[b].t-C[a].t}),o={},n=0;for(var i=0;i<k.length;i++){n+=JSON.stringify(C[k[i]]).length;if(n>2500000)break;o[k[i]]=C[k[i]]}localStorage.setItem("omc2",JSON.stringify(o))}catch(e){}}
function prm(s){var q=s.split("?")[1]||"",m={};q.split("&").forEach(function(p){var i=p.indexOf("=");if(i>0)m[p.slice(0,i)]=p.slice(i+1)});return m}
function chunk(url){if(P[url])return P[url];var go=function(n){return f(url).then(function(r){if(r.status===429&&n<2)return new Promise(function(z){setTimeout(z,1500*(n+1))}).then(function(){return go(n+1)});return r})};
P[url]=go(0).then(function(r){return r.text().then(function(b){if(!r.ok)return{s:r.status,b:b};var j=JSON.parse(b);return{s:200,a:Array.isArray(j)?j:[j]}})});P[url].then(function(){delete P[url]},function(){delete P[url]});return P[url]}
function out(a,one,st){return new Response(JSON.stringify(one?a[0]:a),{status:st||200,headers:H})}
window.fetch=function(u,o){var s=typeof u==="string"?u:(u&&u.url)||"";if(s.indexOf("api.open-meteo.com")<0||(o&&o.method&&o.method!=="GET"))return f.apply(this,arguments);
var m=prm(s);if(!m.latitude||!m.longitude)return f.apply(this,arguments);var la=m.latitude.split(","),lo=m.longitude.split(",");if(la.length!==lo.length)return f.apply(this,arguments);
var rest=Object.keys(m).filter(function(k){return k!=="latitude"&&k!=="longitude"}).map(function(k){return k+"="+m[k]}).join("&"),sig=Object.keys(m).filter(function(k){return k!=="latitude"&&k!=="longitude"}).sort().map(function(k){return k+"="+m[k]}).join("&"),
base=s.split("?")[0],now=Date.now(),keys=la.map(function(x,i){return x+","+lo[i]+"|"+sig}),need=[],seen={};
keys.forEach(function(k,i){var c=C[k];if(c&&now-c.t<TTL)return;if(!seen[k]){seen[k]=1;need.push(i)}});
var one=la.length===1,fin=function(){return out(keys.map(function(k){return C[k].b}),one)};
if(!need.length)return Promise.resolve(fin());
var ps=[];for(var a=0;a<need.length;a+=80){(function(ix){var url=base+"?latitude="+ix.map(function(i){return la[i]}).join(",")+"&longitude="+ix.map(function(i){return lo[i]}).join(",")+"&"+rest;
ps.push(chunk(url).then(function(r){if(r.s===200&&r.a.length===ix.length){ix.forEach(function(i,q){C[keys[i]]={t:Date.now(),b:r.a[q]}});return null}return r}))})(need.slice(a,a+80))}
return Promise.all(ps).then(function(rs){var bad=rs.filter(function(x){return x})[0];sv();if(!bad)return fin();
if(keys.every(function(k){return C[k]}))return fin();return new Response(bad.b||"{}",{status:bad.s||502,headers:H})})}})();</script>"""

GUARD_JS = r"""<script>(function(){try{if(window.top!==window.self){window.top.location.href=location.href}}catch(e){document.documentElement.style.display="none"}
var h=location.hostname,ok=h==="cp96c.github.io"||h==="localhost"||h==="127.0.0.1"||location.protocol==="file:";if(ok)return;
document.addEventListener("DOMContentLoaded",function(){var b=document.createElement("div");b.setAttribute("style","position:fixed;z-index:99999;top:0;left:0;right:0;padding:12px;background:#000;color:#ff4b4b;font:700 15px sans-serif;text-align:center");
b.textContent="\u26a0 PAGINA NON UFFICIALE / UNOFFICIAL PAGE: https://cp96c.github.io/c/";document.body.prepend(b)})})();</script>
"""
LANG_JS = ('<script>var DJ=' + json.dumps({"fr": _FR, "es": _ES}, ensure_ascii=False).replace("</", "<\\/") + ';var LANG="it";try{LANG=localStorage.getItem("lang")||"it"}catch(e){}if(LANG!=="en"&&LANG!=="fr"&&LANG!=="es")LANG="it";'
           'try{var PL=localStorage.getItem("pal");if(PL)document.documentElement.setAttribute("data-pal",PL)}catch(e){}'
           'document.documentElement.lang=LANG;if(LANG!=="it")document.body.classList.add(LANG);</script>')


# ---------------------------------------------------------------- ufficio meteo (bollettino testuale)
LG4 = ("it", "en", "fr", "es")


def T4(it, en, fr, es):
    """Testo in 4 lingue (IT, EN, FR, ES)."""
    return f'<span class="it">{it}</span><span class="en">{en}</span><span class="fr">{fr}</span><span class="es">{es}</span>'


_W = {
    "compass": {"it": ["N", "NE", "E", "SE", "S", "SO", "O", "NO"], "en": ["N", "NE", "E", "SE", "S", "SW", "W", "NW"],
                "fr": ["N", "NE", "E", "SE", "S", "SO", "O", "NO"], "es": ["N", "NE", "E", "SE", "S", "SO", "O", "NO"]},
    "sky": {"clr": {"it": "sereno o poco nuvoloso", "en": "clear or few clouds", "fr": "ciel dégagé ou peu nuageux", "es": "cielo despejado o poco nuboso"},
            "sct": {"it": "parzialmente nuvoloso", "en": "partly cloudy", "fr": "partiellement nuageux", "es": "parcialmente nuboso"},
            "bkn": {"it": "molto nuvoloso", "en": "mostly cloudy", "fr": "très nuageux", "es": "muy nuboso"},
            "ovc": {"it": "coperto", "en": "overcast", "fr": "couvert", "es": "cubierto"}},
    "ph": {"RA": {"it": "pioggia", "en": "rain", "fr": "pluie", "es": "lluvia"},
           "DZ": {"it": "pioggerella", "en": "drizzle", "fr": "bruine", "es": "llovizna"},
           "SHRA": {"it": "rovesci di pioggia", "en": "rain showers", "fr": "averses de pluie", "es": "chubascos de lluvia"},
           "TSRA": {"it": "temporali con pioggia", "en": "thunderstorms with rain", "fr": "orages avec pluie", "es": "tormentas con lluvia"},
           "TSGR": {"it": "temporali con grandine", "en": "thunderstorms with hail", "fr": "orages avec grêle", "es": "tormentas con granizo"},
           "SN": {"it": "neve", "en": "snow", "fr": "neige", "es": "nieve"},
           "SHSN": {"it": "rovesci di neve", "en": "snow showers", "fr": "averses de neige", "es": "chubascos de nieve"}},
    "int": {"-": {"it": "debole", "en": "light", "fr": "faible", "es": "débil"}, "+": {"it": "forte", "en": "heavy", "fr": "forte", "es": "fuerte"}},
    "risk": {"it": ["assente", "leggero", "moderato", "forte"], "en": ["none", "light", "moderate", "severe"],
             "fr": ["nul", "léger", "modéré", "fort"], "es": ["nulo", "ligero", "moderado", "fuerte"]},
}


def _phw(code, lg):
    sign = code[0] if code and code[0] in "+-" else ""
    base = code.lstrip("+-")
    w = _W["ph"].get(base, {}).get(lg, base)
    return f"{w} ({_W['int'][sign][lg]})" if sign else w


def _avg_dir(ds):
    ds = [d for d in ds if d is not None]
    if not ds:
        return None
    x = sum(math.sin(math.radians(d)) for d in ds)
    y = sum(math.cos(math.radians(d)) for d in ds)
    return (math.degrees(math.atan2(x, y)) + 360) % 360


def _period(hh):
    """Sintesi di un gruppo di ore del modello."""
    if not hh:
        return None
    n = lambda k: [h[k] for h in hh if h.get(k) is not None]
    cov = [max(h.get("cl") or 0, h.get("cm") or 0, h.get("ch") or 0) for h in hh]
    avg = sum(cov) / len(cov)
    sky = "clr" if avg < 25 else "sct" if avg < 50 else "bkn" if avg < 80 else "ovc"
    codes = [(h["t"], h["ph"]) for h in hh if h.get("ph")]
    worst = max((c for _, c in codes), key=lambda c: RANK[c], default=None)
    wt = [t for t, c in codes if c == worst]
    ws, wg, tt = n("ws"), n("wg"), n("T")
    bases = [max(0, (h["T"] - h["Td"]) * 400) for h in hh if h.get("T") is not None and h.get("Td") is not None and (h.get("cl") or 0) >= 50]
    return {"t0": hh[0]["t"][11:13], "t1": hh[-1]["t"][11:13], "sky": sky, "worst": worst, "p0": wt[0][11:13] if wt else None, "p1": wt[-1][11:13] if wt else None,
            "ws": (min(ws), max(ws)) if ws else None, "wg": max(wg) if wg else None, "dir": _avg_dir([h.get("wd") for h in hh]),
            "T": (min(tt), max(tt)) if tt else None, "base": min(bases) if bases else None, "capeless": True}


def _period_sentence(pd, lg):
    if not pd:
        return ""
    cp = _W["compass"][lg]
    sky = _W["sky"][pd["sky"]][lg]
    if pd["worst"]:
        ph = _phw(pd["worst"], lg)
        span = f"{pd['p0']}Z" if pd["p0"] == pd["p1"] else f"{pd['p0']}–{pd['p1']}Z"
        ph_s = {"it": f"possibili {ph} ({span})", "en": f"possible {ph} ({span})",
                "fr": f"possibles {ph} ({span})", "es": f"posibles {ph} ({span})"}[lg]
    else:
        ph_s = {"it": "nessun fenomeno significativo", "en": "no significant phenomena", "fr": "aucun phénomène significatif", "es": "ningún fenómeno significativo"}[lg]
    wd = ""
    if pd["ws"]:
        d = "" if pd["dir"] is None else cp[round(pd["dir"] / 45) % 8] + " "
        lo, hi = round(pd["ws"][0]), round(pd["ws"][1])
        g = "" if not pd["wg"] or pd["wg"] < hi + 5 else {"it": f", raffiche fino a {round(pd['wg'])} kt", "en": f", gusts up to {round(pd['wg'])} kt",
                                                       "fr": f", rafales jusqu'à {round(pd['wg'])} kt", "es": f", rachas de hasta {round(pd['wg'])} kt"}[lg]
        wd = {"it": f"; vento {d}{lo}–{hi} kt{g}", "en": f"; wind {d}{lo}–{hi} kt{g}", "fr": f"; vent {d}{lo}–{hi} kt{g}", "es": f"; viento {d}{lo}–{hi} kt{g}"}[lg]
    tp = ""
    if pd["T"]:
        a, b = round(pd["T"][0]), round(pd["T"][1])
        tp = {"it": f"; temperatura {a}–{b} °C", "en": f"; temperature {a}–{b} °C", "fr": f"; température {a}–{b} °C", "es": f"; temperatura {a}–{b} °C"}[lg]
    bs = ""
    if pd["base"] is not None and pd["sky"] in ("bkn", "ovc"):
        v = round(pd["base"], -2)
        bs = {"it": f"; base nubi bassa stimata ~{v:.0f} ft", "en": f"; estimated low cloud base ~{v:.0f} ft",
              "fr": f"; base des nuages bas estimée ~{v:.0f} ft", "es": f"; base de nubes bajas estimada ~{v:.0f} ft"}[lg]
    return f"{sky}; {ph_s}{wd}{tp}{bs}."


def swll_html(swl, now):
    """Carte SWLL ufficiali (scheda Ufficio meteo e Briefing): carta intera con legenda, scelta dell'ora, apertura a pieno schermo.
    Le immagini sono caricate direttamente dal browser (il sito le protegge e il cruscotto non puo' scaricarle)."""
    cfg = swll_conf()
    if not swl:
        return ""
    fr = sorted(swl, key=lambda z: z["v"])
    cur = min(range(len(fr)), key=lambda i: abs(fr[i]["v"] - now.timestamp()))
    btn, box = "", ""
    for i, f in enumerate(fr):
        u = html.escape(f["u"])
        on = i == cur
        t = dt.datetime.fromtimestamp(f["v"], dt.timezone.utc).strftime("%d %H:%MZ")
        btn += f'<button type="button" class="swb{" on" if on else ""}" data-i="{i}">{t}</button>'
        box += (f'<div class="swf" data-i="{i}" style="display:{"block" if on else "none"}"><a href="{u}" target="_blank" rel="noopener">'
                f'<div style="min-height:160px;border-radius:8px;box-shadow:0 0 0 1px #d5dbe2;background:#f2f2f2;overflow:hidden">'
                f'<img src="{u}" alt="SWLL" referrerpolicy="no-referrer" loading="lazy" style="display:block;width:100%;height:auto" '
                f'onerror="this.closest(\'.swf\').classList.add(\'bad\')"></div></a>'
                f'<div class="s mut swbad">' + T4("La carta non si carica in questo browser: tocca il pulsante qui sotto per aprirla sul sito.", "The chart does not load in this browser: tap the button below to open it on the website.",
                                               "La carte ne se charge pas dans ce navigateur : touchez le bouton ci-dessous pour l'ouvrir sur le site.", "La carta no se carga en este navegador: toque el botón de abajo para abrirla en el sitio.") + "</div></div>")
    js = ('<script>(function(){var r=document.currentScript.parentNode;r.querySelectorAll(".swb").forEach(function(b){b.onclick=function(){var i=b.getAttribute("data-i");'
          'r.querySelectorAll(".swb").forEach(function(x){x.classList.toggle("on",x===b)});r.querySelectorAll(".swf").forEach(function(x){x.style.display=x.getAttribute("data-i")===i?"block":"none"})}})})()</script>')
    return ('<h3>' + T4("SWLL (tempo significativo a bassa quota)", "SWLL (low-level significant weather)", "SWLL (temps significatif basse altitude)", "SWLL (tiempo significativo a baja altitud)") + '</h3><div class="swll-box">'
            f'<div class="swbtns">{btn}</div>{box}'
            '<div class="s"><a class="swlink" href="https://www.deskaeronautico.it/carte-meteo/" target="_blank" rel="noopener">' + T4("Apri le carte sul sito", "Open the charts on the website", "Ouvrir les cartes sur le site", "Abrir las cartas en el sitio") + ' ↗</a></div>'
            + js + '</div>')


def charts_note():
    return ('<div class="s mut">' + T4("Fonte: Aeronautica Militare (meteoam.it) e Met Office. Toccando una carta si apre a tutto schermo. Informazione di supporto, non un briefing ufficiale.",
                                       "Source: Italian Air Force (meteoam.it) and Met Office. Tap a chart to open it full screen. Support information, not an official briefing.",
                                       "Source : Armée de l'air italienne (meteoam.it) et Met Office. Touchez une carte pour l'ouvrir en plein écran. Information de support, pas un briefing officiel.",
                                       "Fuente: Fuerza Aérea italiana (meteoam.it) y Met Office. Toque una carta para abrirla a pantalla completa. Información de apoyo, no un briefing oficial.") + "</div>")


def charts_html(charts, swl_ok=False, keys=("fronts", "sfc", "sfc_f", "obs", "sw_f", "gafor_f", "swh"), title=True):
    """Carte ufficiali scaricate da meteoam.it: si aprono a pieno schermo toccandole. sig = blocco SIGMET gia' pronto (FIR di Roma)."""
    charts = charts or {}
    TT = {"sfc": ("Pressione al suolo prevista (ECMWF, Aeronautica Militare)", "Forecast surface pressure (ECMWF, Italian Air Force)", "Pression au sol prévue (ECMWF, Armée de l'air italienne)", "Presión en superficie prevista (ECMWF, Fuerza Aérea italiana)"),
          "sig": ("SIGMET sull'Italia (grafico)", "SIGMET over Italy (chart)", "SIGMET sur l'Italie (carte)", "SIGMET sobre Italia (gráfico)"),
          "air": ("AIRMET su tutta l'Italia (cerca la zona di Roma)", "AIRMET for all of Italy (look for the Rome area)", "AIRMET pour toute l'Italie (cherchez la zone de Rome)", "AIRMET para toda Italia (busque la zona de Roma)"),
          "fronts": ("Carta del tempo con fronti e pressione (analisi, CNMCA)", "Surface chart with fronts and pressure (analysis, CNMCA)", "Carte du temps avec fronts et pression (analyse, CNMCA)", "Carta del tiempo con frentes y presión (análisis, CNMCA)"),
          "obs": ("Osservazioni al suolo sull'Italia (Aeronautica Militare)", "Surface observations over Italy (Italian Air Force)", "Observations au sol sur l'Italie (Armée de l'air italienne)", "Observaciones en superficie sobre Italia (Fuerza Aérea italiana)"),
          "swh": ("Tempo significativo alto livello, Europa (Met Office)", "High-level significant weather, Europe (Met Office)", "Temps significatif haut niveau, Europe (Met Office)", "Tiempo significativo alto nivel, Europa (Met Office)")}
    TT["sfc_f"] = ("FITTIZIA - Pressione al suolo stimata dal modello", "FICTITIOUS - Surface pressure estimated from the model", "FICTIVE - Pression au sol estimée par le modèle", "FICTICIA - Presión en superficie estimada por el modelo")
    TT["gafor_f"] = ("FITTIZIA - GAFOR stimato dal modello (visibilità, base nubi, pioggia)", "FICTITIOUS - GAFOR estimated from the model (visibility, cloud base, rain)", "FICTIVE - GAFOR estimé par le modèle (visibilité, base des nuages, pluie)", "FICTICIA - GAFOR estimado por el modelo (visibilidad, base de nubes, lluvia)")
    TT["sw_f"] = ("FITTIZIA - Tempo significativo stimato dal modello", "FICTITIOUS - Significant weather estimated from the model", "FICTIVE - Temps significatif estimé par le modèle", "FICTICIA - Tiempo significativo estimado por el modelo")
    out = ""
    for k in keys:
        v = charts.get(k)
        if not v or (k == "sfc_f" and charts.get("sfc")) or (k == "sw_f" and swl_ok):
            continue
        out += (f'<div class="chart"><div class="s"><b>' + T4(*TT[k]) + f'</b> <span class="mut">· {html.escape(str(v.get("t", "")))}</span></div>'
                f'<a href="charts/{v["f"]}?v={v["id"][:8]}" target="_blank" rel="noopener"><img loading="lazy" alt="" src="charts/{v["f"]}?v={v["id"][:8]}"></a></div>')
    if not out:
        return ""
    return (("<h3>" + T4("Carte", "Charts", "Cartes", "Cartas") + "</h3>" if title else "") + '<div class="chartgrid">' + out + "</div>")


def gafor_ck(vi_m, base_ft):
    """Classe GAFOR secondo lo schema ufficiale: O favorevole, D e M intermedie (con indice K), X critica. Ritorna classe*10 + K (classe 0=O,1=D,2=M,3=X)."""
    v = 99.0 if vi_m is None else vi_m / 1000.0
    b = 99999 if base_ft is None else base_ft
    if v < 1.5 or b < 500:
        return 30
    if b < 1000:
        return 20 + (5 if v < 3 else 2 if v < 8 else 1)
    if b < 2000:
        return 24 if v < 3 else 13 if v < 8 else 11
    return 23 if v < 3 else 12 if v < 8 else 0


GAF_L = lambda v: "ODMX"[v // 10] + (str(v % 10) if v % 10 else "")
GAF_COL = ["#2e9e4f", "#3aa6dd", "#f29a3c", "#d4001a"]


def _gafor_hour(h):
    """Classe GAFOR stimata per un'ora (schema ufficiale: visibilità e base delle nubi basse); ritorna classe*10+K."""
    base = (h["T"] - h["Td"]) * 400 if h.get("T") is not None and h.get("Td") is not None and (h.get("cl") or 0) >= 50 else None
    vi = h.get("vi")
    ph = h.get("ph") or ""
    if "FG" in ph:
        vi = min(vi if vi is not None else 99999, 1000)
    elif "TS" in ph or ph.startswith("+"):
        vi = min(vi if vi is not None else 99999, 4000)
    elif "SN" in ph:
        vi = min(vi if vi is not None else 99999, 3000)
    elif ph:
        vi = min(vi if vi is not None else 99999, 7000)
    return gafor_ck(vi, base)


def _gafor_hour_old(h):
    """Classe GAFOR stimata per un'ora: D facile, O aperta, M difficile, X impraticabile (dalla base delle nubi basse e dal fenomeno)."""
    base = (h["T"] - h["Td"]) * 400 if h.get("T") is not None and h.get("Td") is not None and (h.get("cl") or 0) >= 50 else None
    c = 0 if base is None or base >= 2000 else 1 if base >= 1000 else 2 if base >= 500 else 3
    ph = h.get("ph") or ""
    if "FG" in ph:
        c = max(c, 3)
    elif "TS" in ph or ph.startswith("+") or "SN" in ph:
        c = max(c, 2)
    elif ph:
        c = max(c, 1)
    return c


def gafor_msg(g):
    """Messaggio GAFOR FITTIZIO nello stesso formato di quello ufficiale (FBIY61 LIIB): aree raggruppate per classe, due periodi di 6 ore."""
    t = g["t"]
    if len(t) < 4:
        return ""
    lines = []
    for (i0, i1) in ((0, 1), (2, 3)):
        a, b = t[i0], f"{(int(t[i0]) + 6) % 24:02d}"
        grp = {}
        for n, row in g["a"].items():
            grp.setdefault(max(row[i0], row[i1]), []).append(int(n))
        lines.append(f"GAFOR LIIB {a}{b}")
        for c in sorted(grp, reverse=True):
            lines.append("BBBB " + ", ".join(str(x) for x in sorted(grp[c])) + " " + GAF_L(c))
        lines[-1] += "="
    return "\n".join(lines)


def gafor_legend():
    """Schema ufficiale delle categorie GAFOR (visibilità e base delle nubi) con gli indici K."""
    cells = [["M3", "D2", "O"], ["M4", "D3", "D1"], ["M5", "M2", "M1"]]
    rows_l = ["≥ 2000 ft", "1000–2000", "500–1000"]
    def cell(t):
        c = "ODMX".index(t[0])
        return f'<td style="text-align:center;background:{GAF_COL[c]};color:{"#fff" if c in (1, 3) else "#111"};font-weight:700;padding:5px 2px">{t}</td>'
    x = f'<td style="text-align:center;background:{GAF_COL[3]};color:#fff;font-weight:700;padding:5px 2px">X</td>'
    body = "".join(f'<tr><th style="text-align:right;padding-right:6px;font-size:11px;white-space:nowrap">{rl}</th>{x}{"".join(cell(t) for t in row)}</tr>' for rl, row in zip(rows_l, cells))
    body += f'<tr><th style="text-align:right;padding-right:6px;font-size:11px">&lt; 500</th>{x * 4}</tr>'
    return ('<div class="chart"><div class="s"><b>' + T4("Legenda GAFOR (schema ufficiale)", "GAFOR legend (official scheme)", "Légende GAFOR (schéma officiel)", "Leyenda GAFOR (esquema oficial)") + '</b></div>'
            '<table style="border-collapse:collapse;width:100%;max-width:360px;font-size:12px;margin:4px 0"><tr><th style="font-size:11px;text-align:right">' + T4("Base nubi (ft) ↓ · Visibilità (km) →", "Cloud base (ft) ↓ · Visibility (km) →", "Base nuages (ft) ↓ · Visibilité (km) →", "Base nubes (ft) ↓ · Visibilidad (km) →") + '</th>'
            '<th>&lt; 1,5</th><th>1,5–3</th><th>3–8</th><th>≥ 8 km</th></tr>' + body + '</table>'
            '<div class="s mut">' + T4("O = condizioni favorevoli · D e M = condizioni medie (D meno severa di M), con indice K di sottocategoria · X = condizioni critiche (visibilità < 1500 m o base < 500 ft). L'indice K cresce con la severità.",
                                      "O = favourable · D and M = medium conditions (D less severe than M), with sub-category index K · X = critical (visibility < 1500 m or base < 500 ft). K grows with severity.",
                                      "O = favorables · D et M = conditions moyennes (D moins sévère que M), avec indice K de sous-catégorie · X = critiques (visibilité < 1500 m ou base < 500 ft). K augmente avec la sévérité.",
                                      "O = favorables · D y M = condiciones medias (D menos severa que M), con índice K de subcategoría · X = críticas (visibilidad < 1500 m o base < 500 ft). K crece con la severidad.") + '</div></div>')


def gafor_tab_html():
    """Tabella GAFOR stimata per area (1-13) e per ora, dal file scritto da fetch_fictitious."""
    try:
        g = json.loads((_chart_dir() / "gafor.json").read_text())
    except (OSError, ValueError):
        return ""
    if any(0 < v < 10 for r_ in g["a"].values() for v in r_):
        return ""  # cache nel vecchio formato: si rigenera entro un'ora
    CO = GAF_COL
    th = "".join(f"<th>{t}Z</th>" for t in g["t"])
    msg = gafor_msg(g)
    rows = ""
    for n in sorted(g["a"], key=int):
        mine = n == "6"
        rows += f'<tr{" style=background:#fde8ea" if mine else ""}><td><b>{n}</b>{" · LIRU" if mine else ""}</td>' + "".join(
            f'<td style="text-align:center"><span style="display:inline-block;min-width:26px;padding:2px 0;border-radius:6px;font-weight:700;background:{CO[c // 10]};color:{"#fff" if c // 10 == 3 else "#111"}">{GAF_L(c)}</span></td>' for c in g["a"][n]) + "</tr>"
    mh = ('<div class="chart"><div class="s"><b>' + T4("Messaggio GAFOR FITTIZIO (stesso formato di quello ufficiale)", "FICTITIOUS GAFOR message (same format as the official one)", "Message GAFOR FICTIF (même format que l'officiel)", "Mensaje GAFOR FICTICIO (mismo formato que el oficial)") + '</b></div>'
          f'<pre style="white-space:pre-wrap;background:#f5f5f5;border-radius:8px;padding:8px;font-size:12px;margin:4px 0">{html.escape(msg)}</pre></div>') if msg else ""
    return (mh + '<table style="width:100%;border-collapse:collapse;margin:6px 0;font-size:13px"><tr><th style="text-align:left">' + T4("Area", "Area", "Zone", "Área") + f'</th>{th}</tr>{rows}</table>'
            '<div class="s mut">' + T4("Le aree 1-13 sono disegnate a mano dall'immagine delle aree GAFOR di meteoam.it: i confini sono approssimati. LIRU ricade nell'area 6.",
                                       "Areas 1-13 are drawn by hand from the GAFOR areas image of meteoam.it: boundaries are approximate. LIRU falls in area 6.",
                                       "Les zones 1-13 sont tracées à la main d'après l'image des zones GAFOR de meteoam.it : les limites sont approximatives. LIRU se trouve dans la zone 6.",
                                       "Las áreas 1-13 están trazadas a mano a partir de la imagen de las áreas GAFOR de meteoam.it: los límites son aproximados. LIRU cae en el área 6.") + "</div>")


def gafor_map(now):
    """Aree GAFOR (poligoni, centri, classi per fascia oraria) per il livello GAFOR della mappa radar."""
    try:
        g = json.loads((_chart_dir() / "gafor.json").read_text())
        if not g.get("t") or any(0 < v < 10 for r_ in g["a"].values() for v in r_):
            return {}
        b = now.replace(minute=0, second=0, microsecond=0, hour=int(g["t"][0]))
        if b < now - dt.timedelta(hours=3):
            b += dt.timedelta(days=1)
        return {"t0": int(b.timestamp()), "off": list(GAF_OFF), "a": g["a"], "p": {str(n): [list(q) for q in pl] for n, pl in GAFOR_AREAS.items()},
                "c": {str(n): list(_gx(*xy)) for n, xy in GAFOR_CIRC.items()}, "col": GAF_COL}
    except Exception as e:  # noqa: BLE001
        print("GAFOR mappa:", str(e)[:80])
        return {}


def gafor_html(h_all):
    DS = {"O": ("Favorevoli", "Favourable", "Favorables", "Favorables"), "D": ("Medie", "Medium", "Moyennes", "Medias"), "M": ("Medie (peggiori)", "Medium (worse)", "Moyennes (pires)", "Medias (peores)"),
          "X": ("Critiche", "Critical", "Critiques", "Críticas")}
    if not h_all:
        return ""
    rows = ""
    for a, b in ((0, 6), (6, 12), (12, 24)):
        hh = h_all[a:b]
        if not hh:
            continue
        cl = [_gafor_hour(h) for h in hh]
        w = max(cl)
        rows += f'<div class="of-p c{min(3, w // 10)}"><b>{hh[0]["t"][11:13]}–{hh[-1]["t"][11:13]}Z</b> GAFOR <b>{GAF_L(w)}</b> · ' + T4(*DS["ODMX"[w // 10]]) + "</div>"
    return rows


def spot_data(points):
    """Rovesci sparsi: stima della probabilita' di uno 'spot' breve (~20 min) su LIRU, anche con il punto LIRU asciutto.
    Il modello a 2 km non risolve la singola cella: si contano i rovesci (SH/TS) nei punti a 25 e 50 NM; quelli a monte
    (vento a 700 hPa) contribuiscono all'ora in cui possono arrivare. Pesi stimati dall'autore, non una procedura ufficiale."""
    center = points[0]
    by = {(p["sector"], p["ring"]): p for p in points[1:]}
    sh = lambda c: bool(c) and ("SH" in c or "TS" in c)
    n = len(center["hrs"])
    P = [5.0] * n
    src = [None] * n          # fonte principale: (peso, settore, NM, minuti)
    cen = [False] * n
    for i, ch in enumerate(center["hrs"]):
        mv, kt = ch.get("m"), ch.get("k")
        if mv is None or kt is None:
            wd, ws = ch.get("wd"), ch.get("ws")
            mv, kt = ((wd + 180) % 360 if wd is not None else None), (max(1.5 * ws, 10) if ws is not None else 15)
        kt = max(kt or 15, 8)
        if sh(ch["ph"]):
            cen[i] = True
        if sh(ch.get("gw")):
            P[i] += 8
        for (sec, r), p in by.items():
            if len(p["hrs"]) <= i or not sh(p["hrs"][i]["ph"]):
                continue
            eta = r / kt * 60.0
            up = mv is not None and abs(((SECTORS[sec] + 180) % 360 - mv + 180) % 360 - 180) <= 50
            if up and eta <= 240:
                j = i + int(eta / 60.0 + 0.5)
                if j < n:
                    w = (22.0 if r == RINGS_NM[0] else 10.0) * (0.85 ** (eta / 60.0))
                    P[j] += w
                    if src[j] is None or w > src[j][0]:
                        src[j] = (w, sec, r, int(round(eta / 5.0) * 5))
            else:
                P[i] += 4.0 if r == RINGS_NM[0] else 1.5
    out = []
    for i, ch in enumerate(center["hrs"]):
        p = min(85.0, P[i])
        if cen[i]:
            p = max(p, 60.0)
        lvl = 0 if p < 30 else 1 if p < 40 else 2 if p < 50 else 3
        lab = "" if p < 30 else "PROB30" if p < 40 else "PROB40" if p < 50 else f"{int(round(p / 5.0) * 5)}%"
        e = {"t": ch["t"], "p": int(round(p)), "lab": lab, "l": 0 if lvl == 0 else (1 if lvl == 1 else 2)}
        if lvl:
            it = [("rovescio sul punto LIRU" if cen[i] else "")]
            en = [("shower at LIRU point" if cen[i] else "")]
            if src[i]:
                _, sec, r, mi = src[i]
                it.append(f"da {sec} {r} NM, ~{mi} min")
                en.append(f"from {sec} {r} NM, ~{mi} min")
            e["it"] = " · ".join(x for x in it if x) or "rovesci nei dintorni"
            e["en"] = " · ".join(x for x in en if x) or "showers nearby"
            e["lv"] = lvl
        out.append(e)
    return out


def spot_html(spot, part="all"):
    sp = (spot or [])[:12]
    head = '<div class="s"><b>' + T("Spot di pioggia su LIRU", "Rain spots over LIRU") + "</b></div>"
    if not sp:
        return head
    cells = "".join(
        f'<div class="oc c{x.get("lv", 0) if x["l"] else 0}"><i>{x["t"][11:13]}Z</i><b>{x["lab"] or "–"}</b></div>' for x in sp)
    lines = "".join(
        f'<div class="s"><b>{x["t"][11:13]}Z</b> {x["lab"]}{"" if x["lab"].endswith("%") else " (" + str(x["p"]) + "%)"} · {T(x["it"], x["en"])}</div>' for x in sp if x["l"])
    leg = ('<div class="s mut">' + T("<30% improbabile · PROB30 possibile · PROB40 altamente possibile · ≥50% stima. Calcolo del cruscotto da rovesci a 25 e 50 NM, vento a 700 hPa e tempo di arrivo; non ufficiale: guarda il radar.",
                                      "<30% unlikely · PROB30 possible · PROB40 highly possible · ≥50% estimate. Dashboard estimate from showers at 25 and 50 NM, 700 hPa wind and arrival time; unofficial: check the radar.") + "</div>")
    if part == "cells":
        return head + '<div class="ogrid">' + cells + "</div>"
    if part == "lines":
        return lines or ('<div class="s">' + T("Nessuna ora con probabilità di spot pari o superiore a PROB30.", "No hour with spot probability at or above PROB30.") + "</div>")
    return head + '<div class="ogrid">' + cells + "</div>" + lines + leg


def spot_sentence(spot):
    sp = [x for x in (spot or [])[:12] if x["l"]]
    if not sp:
        return T("nessuno spot atteso nelle prossime ore (sotto il 30%).", "no spot expected in the next hours (below 30%).")
    m = max(sp, key=lambda x: x["p"])
    return T(f'massimo {m["lab"]} alle {m["t"][11:13]}Z ({m["it"]}).', f'maximum {m["lab"]} at {m["t"][11:13]}Z ({m["en"]}).')


def judge(points, spots, cap, capw):
    """Giudizio sintetico (0-3) e motivo, nelle 4 lingue (HTML con span)."""
    wph = max((p["ph"] for p in points if p.get("ph")), key=lambda c: RANK[c], default=None)
    c_ph = (pheno_cls(wph) or 0) if wph else 0
    c_cp = 0 if (cap or 0) < 300 else 1 if cap < 1000 else 2 if cap < 2000 else 3
    sp_hi = [x for x in spots if x.get("lv", 0) >= 2]
    c_sp = 1 if sp_hi else 0
    jl = max(c_ph, c_cp, c_sp)
    why = {"it": [], "en": [], "fr": [], "es": []}
    if jl > 0:
        if c_ph == jl and wph:
            ss = ", ".join(sorted({p.get("sector") for p in points[1:] if p.get("ph") == wph and p.get("sector")}, key=list(SECTORS).index)) or "LIRU"
            tt = min((p.get("ph_time") or "99Z") for p in points if p.get("ph") == wph)
            why["it"].append(f"{wph} nei settori {ss} entro le {tt}")
            why["en"].append(f"{wph} in sectors {ss} by {tt}")
            why["fr"].append(f"{wph} dans les secteurs {ss} avant {tt}")
            why["es"].append(f"{wph} en los sectores {ss} antes de {tt}")
        if c_cp == jl:
            why["it"].append(f"CAPE {cap:.0f} J/kg ({capw})")
            why["en"].append(f"CAPE {cap:.0f} J/kg ({capw})")
            why["fr"].append(f"CAPE {cap:.0f} J/kg ({capw})")
            why["es"].append(f"CAPE {cap:.0f} J/kg ({capw})")
        if c_sp and jl <= 1:
            m_ = max(sp_hi, key=lambda x: x["p"])
            for k_ in LG4:
                why[k_].append(("spot di pioggia " if k_ == "it" else "rain spot ") + f'{m_["lab"]} {m_["t"][11:13]}Z')
    nowhy = ("nessun fenomeno significativo, CAPE bassa", "no significant phenomena, low CAPE", "aucun phénomène significatif, CAPE faible", "ningún fenómeno significativo, CAPE baja")
    wtxt = T4(*(("; ".join(why[k_]) if why[k_] else nowhy[i_]) for i_, k_ in enumerate(LG4)))
    return jl, wtxt


_SPOT_BLK = ""


def office_html(points, center, h_all, td, now, risks, frz_ft, charts=None, swl_ok=False, sigtxt="", swlh="", secs=()):
    """Bollettino testuale della giornata, come lo darebbe un ufficio meteo."""
    LBL = {"it": "Bollettino meteorologico", "en": "Weather bulletin", "fr": "Bulletin météorologique", "es": "Boletín meteorológico"}
    cap = max((p["cape"] for p in points if p["cape"] is not None), default=None)
    capw = None
    if cap is not None:
        for p in points:
            if p["cape"] == cap:
                capw = "LIRU" if not p.get("ring") else f'{p.get("sector")} {p.get("ring")} NM'
                break
    # 1) situazione generale
    P = [h["P"] for h in h_all if h.get("P") is not None]
    ptd = None if len(P) < 6 else P[min(len(P) - 1, 23)] - P[0]
    ptxt = {k: "" for k in LG4}
    if ptd is not None:
        kk = 0 if ptd > 2 else 1 if ptd < -2 else 2
        ptxt = {"it": [" Pressione in aumento.", " Pressione in calo.", " Pressione stazionaria."][kk], "en": [" Pressure rising.", " Pressure falling.", " Pressure steady."][kk],
                "fr": [" Pression en hausse.", " Pression en baisse.", " Pression stationnaire."][kk], "es": [" Presión en aumento.", " Presión en descenso.", " Presión estacionaria."][kk]}
    conv = cap is not None and cap >= 500
    weak = cap is not None and 200 <= cap < 500
    cs = {"it": ("Regime convettivo: l'aria è instabile" if conv else "Convezione debole: fenomeni isolati non esclusi, contano anche vento e forzanti dinamiche" if weak else "Regime poco convettivo: contano soprattutto vento e forzanti dinamiche (fronti, rilievi)") + (f"; CAPE massima prevista {cap:.0f} J/kg ({capw})." if cap is not None else "."),
          "en": ("Convective regime: the air is unstable" if conv else "Weak convection: isolated phenomena not excluded, wind and dynamic forcing also matter" if weak else "Weakly convective regime: wind and dynamic forcing (fronts, terrain) matter most") + (f"; maximum forecast CAPE {cap:.0f} J/kg ({capw})." if cap is not None else "."),
          "fr": ("Régime convectif : l'air est instable" if conv else "Convection faible : phénomènes isolés non exclus, le vent et les forçages dynamiques comptent aussi" if weak else "Régime peu convectif : le vent et les forçages dynamiques (fronts, relief) comptent le plus") + (f" ; CAPE maximale prévue {cap:.0f} J/kg ({capw})." if cap is not None else "."),
          "es": ("Régimen convectivo: el aire es inestable" if conv else "Convección débil: no se excluyen fenómenos aislados, también cuentan el viento y los forzamientos dinámicos" if weak else "Régimen poco convectivo: cuentan sobre todo el viento y los forzamientos dinámicos (frentes, relieve)") + (f"; CAPE máxima prevista {cap:.0f} J/kg ({capw})." if cap is not None else ".")}
    gen = T4(*(cs[k] + ptxt[k] for k in LG4))
    # 2) evoluzione
    parts = [h_all[0:6], h_all[6:12], h_all[12:24]]
    ev = ""
    for hh in parts:
        pd = _period(hh)
        if not pd:
            continue
        cls = pheno_cls(pd["worst"]) if pd["worst"] else 0
        lab = f'{pd["t0"]}–{pd["t1"]}Z'
        ev += f'<div class="of-p c{cls if cls is not None else 0}"><b>{lab}</b> ' + T4(*(_period_sentence(pd, k) for k in LG4)) + "</div>"
    if not ev:
        ev = '<div class="s">' + T4("Dati orari non disponibili.", "Hourly data not available.", "Données horaires indisponibles.", "Datos horarios no disponibles.") + "</div>"
    # 3) fenomeni significativi nei settori + tendenza
    groups = {}
    for p in points[1:]:
        if p.get("ph"):
            g = groups.setdefault(p["ph"], {"s": [], "t": p.get("ph_time") or ""})
            s = p.get("sector")
            if s not in g["s"]:
                g["s"].append(s)
            g["t"] = min(g["t"], p.get("ph_time") or g["t"]) if g["t"] else (p.get("ph_time") or "")
    if groups:
        top = sorted(groups.items(), key=lambda kv: -RANK[kv[0]])[:3]
        lines = []
        for code, g in top:
            sec = ", ".join(g["s"])
            lines.append("<li>" + T4(*({"it": f"<b>{code}</b> ({_phw(code, 'it')}): settori {sec}, entro le {g['t']}", "en": f"<b>{code}</b> ({_phw(code, 'en')}): sectors {sec}, by {g['t']}",
                                       "fr": f"<b>{code}</b> ({_phw(code, 'fr')}) : secteurs {sec}, avant {g['t']}", "es": f"<b>{code}</b> ({_phw(code, 'es')}): sectores {sec}, antes de {g['t']}"}[k] for k in LG4)) + "</li>")
        ph = "<ul>" + "".join(lines) + "</ul>"
    else:
        ph = '<div class="s">' + T4("Nessun fenomeno significativo previsto nei settori entro 50 NM nelle prossime ore.", "No significant phenomena forecast in the sectors within 50 NM in the next hours.",
                                   "Aucun phénomène significatif prévu dans les secteurs à moins de 50 NM dans les prochaines heures.", "Ningún fenómeno significativo previsto en los sectores a menos de 50 NM en las próximas horas.") + "</div>"
    sig_s = {x for _, g_ in (top if groups else []) for x in g_["s"]}
    secs_html = "".join(h_ for s_, h_ in secs if s_ in sig_s)
    if secs_html:
        secs_html = '<div class="of-secs">' + secs_html + "</div>"
    tr_txt = ""
    if td and td.get("cols"):
        first = None
        for i, c in enumerate(td["cols"]):
            sig = [k for k in ["LIRU"] + list(SECTORS) if td["rows"][k][i] and td["rows"][k][i]["c"] and RANK[td["rows"][k][i]["c"]] >= 6]
            if sig:
                first = (c, td["rows"][sig[0]][i]["c"], sig)
                break
        if first:
            c, code, sig = first
            sl = ", ".join(sig)
            tr_txt = '<div class="s">' + T4(*({"it": f"Tendenza fino a +18 ore: dalle ~{c['t']}Z possibili <b>{code}</b> in {sl}.", "en": f"Trend up to +18 hours: from ~{c['t']}Z <b>{code}</b> possible in {sl}.",
                                                "fr": f"Tendance jusqu'à +18 heures : à partir de ~{c['t']}Z <b>{code}</b> possible en {sl}.", "es": f"Tendencia hasta +18 horas: desde ~{c['t']}Z posible <b>{code}</b> en {sl}."}[k] for k in LG4)) + "</div>"
        else:
            tr_txt = '<div class="s">' + T4("Tendenza fino a +18 ore: nessun rovescio o temporale previsto dalla maggioranza dei modelli.", "Trend up to +18 hours: no showers or thunderstorms forecast by the majority of models.",
                                            "Tendance jusqu'à +18 heures : aucune averse ni aucun orage prévu par la majorité des modèles.", "Tendencia hasta +18 horas: ningún chubasco ni tormenta previsto por la mayoría de los modelos.") + "</div>"
    # 4) quota, ghiaccio, turbolenza
    il, tl_ = risks["ice"][0], risks["turb"][0]
    rk = lambda v, k: "n/d" if v is None else _W["risk"][k][min(3, v)]
    fz = ("n/d" if frz_ft is None else f"{frz_ft:.0f}")
    alt = T4(*({"it": f"Zero termico a circa {fz} ft. Ghiaccio in nube: {rk(il, 'it')}. Turbolenza (dal suolo a 5000 ft): {rk(tl_, 'it')}.",
                "en": f"Freezing level around {fz} ft. Icing in cloud: {rk(il, 'en')}. Turbulence (surface to 5000 ft): {rk(tl_, 'en')}.",
                "fr": f"Isotherme 0 °C vers {fz} ft. Givrage en nuage : {rk(il, 'fr')}. Turbulence (du sol à 5000 ft) : {rk(tl_, 'fr')}.",
                "es": f"Isoterma 0 °C hacia {fz} ft. Engelamiento en nube: {rk(il, 'es')}. Turbulencia (del suelo a 5000 ft): {rk(tl_, 'es')}."}[k] for k in LG4))
    h2 = lambda a, b, c, d: "<h3>" + T4(a, b, c, d) + "</h3>"
    dt = lambda a, b, c, d, body: '<details class="of-dt"><summary>' + T4(a, b, c, d) + "</summary><div>" + body + "</div></details>"
    spots = spot_data(points)
    JW = [("Basso", "Low", "Faible", "Bajo"), ("Moderato", "Moderate", "Modéré", "Moderado"), ("Alto", "High", "Élevé", "Alto"), ("Molto alto", "Very high", "Très élevé", "Muy alto")]
    wph = max((p["ph"] for p in points if p.get("ph")), key=lambda c: RANK[c], default=None)
    jl, wtxt = judge(points, spots, cap, capw)
    global _SPOT_BLK
    _SPOT_BLK = '<div class="spb">' + spot_html(spots, "cells") + '<div class="s">' + spot_sentence(spots) + '</div></div>'
    hdr = T4(f"LIRU e area 50 NM · emesso alle {now:%H:%M}Z", f"LIRU and 50 NM area · issued at {now:%H:%M}Z",
             f"LIRU et zone 50 NM · émis à {now:%H:%M}Z", f"LIRU y área de 50 NM · emitido a las {now:%H:%M}Z")
    CH = (("a", "SIGMET / AIRMET", "SIGMET / AIRMET", "SIGMET / AIRMET", "SIGMET / AIRMET"), ("g", "GAFOR", "GAFOR", "GAFOR", "GAFOR"), ("c", "Carte", "Charts", "Cartes", "Cartas"), ("p", "Pressione", "Pressure", "Pression", "Presión"), ("m", "METAR / TAF", "METAR / TAF", "METAR / TAF", "METAR / TAF"))
    chips = ('<div class="ochips">' + "".join(f'<button type="button" class="och{" on" if k == "a" else ""}" data-s="{k}">' + T4(a_, b_, c_, d_) + "</button>" for k, a_, b_, c_, d_ in CH) + '</div>'
             '<script>(function(){var r=document.currentScript.parentNode;r.querySelectorAll(".och").forEach(function(b){b.onclick=function(){var k=b.getAttribute("data-s");'
             'r.querySelectorAll(".och").forEach(function(x){x.classList.toggle("on",x===b)});r.querySelectorAll(".osec").forEach(function(x){x.style.display=x.getAttribute("data-s")===k?"":"none"});window.scrollTo(0,0)}})})()</script>')
    return ('<div class="card" id="office"><h2>Meteo Chart</h2>'
            f'<div class="s mut">{hdr}</div>'
            + chips
            + '<div class="osec" data-s="b" style="display:none">'
            + '<div class="of-p c' + str(jl) + ' of-sum"><b>' + T4("Giudizio sintetico: ", "Overall: ", "Synthèse : ", "Resumen: ") + T4(*JW[jl]) + '</b> · ' + wtxt + '</div>'
            + '<div class="of-tl of-riq" id="of-tl"><h4>' + T4("Tessere meteo", "Weather tiles", "Tuiles météo", "Teselas meteo") + ' · <span id="of-tl-h">LIRU</span></h4><label class="tsel">' + T4("Orario", "Time", "Heure", "Hora") + '<select id="of-tt"></select></label><div class="tiles" id="of-tiles"></div><div class="s" id="of-ts"></div>'
              '<div id="of-tdet" class="of-tdet s">' + T4("Tocca una tessera per i dettagli.", "Tap a tile for details.", "Touchez une tuile pour les détails.", "Toque una tesela para ver los detalles.") + '</div></div>'
            + '</div><div class="osec" data-s="a">' + (sigtxt or "") + '</div>'
            + '<div class="osec" data-s="g" style="display:none">'
            + h2("GAFOR stimato", "Estimated GAFOR", "GAFOR estimé", "GAFOR estimado") + gafor_legend() + charts_html(charts, False, ("gafor_f",), False) + gafor_tab_html()
            + h2("GAFOR per LIRU, ora per ora", "GAFOR for LIRU, hour by hour", "GAFOR pour LIRU, heure par heure", "GAFOR para LIRU, hora por hora") + gafor_html(h_all)
            + '<div class="s mut">' + T4("Stima del cruscotto dal modello: non è il messaggio GAFOR ufficiale, che resta quello dell'Aeronautica Militare.",
                                       "Dashboard estimate from the model: it is not the official GAFOR message, which remains the Air Force one.",
                                       "Estimation du tableau de bord à partir du modèle : ce n'est pas le message GAFOR officiel, qui reste celui de l'Armée de l'air.",
                                       "Estimación del panel a partir del modelo: no es el mensaje GAFOR oficial, que sigue siendo el de la Fuerza Aérea.") + '</div></div>'
            + '<div class="osec" data-s="c" style="display:none">' + (swlh or "") + charts_html(charts, False, ("fronts", "sfc", "sfc_f", "sw_f", "obs", "swh")) + charts_note() + '</div>'
            + '<div class="osec" data-s="p" style="display:none">' + h2("Carte di pressione al suolo (Met Office)", "Surface pressure charts (Met Office)", "Cartes de pression au sol (Met Office)", "Cartas de presión en superficie (Met Office)")
            + '<div class="prc" id="pr-ch"></div><img id="pr-img" alt="Surface pressure chart" referrerpolicy="no-referrer"><div class="s mut" id="pr-n">' + T4("Carta di analisi e previsione (Europa e Atlantico), emessa dal Met Office. Si carica dal sito del Met Office.", "Analysis and forecast chart (Europe and Atlantic) issued by the Met Office. Loaded from the Met Office site.", "Carte d'analyse et de prévision (Europe et Atlantique) émise par le Met Office. Chargée depuis le site du Met Office.", "Carta de análisis y pronóstico (Europa y Atlántico) emitida por el Met Office. Se carga desde el sitio del Met Office.") + '</div>'
            + '<div class="s" id="pr-e" hidden>' + T4("Carta non disponibile adesso. ", "Chart not available right now. ", "Carte indisponible pour le moment. ", "Carta no disponible ahora. ") + '<a href="https://weather.metoffice.gov.uk/maps-and-charts/surface-pressure" target="_blank" rel="noopener">Met Office</a></div>'
            + '<script>(function(){var ch=document.getElementById("pr-ch"),im=document.getElementById("pr-img"),er=document.getElementById("pr-e"),nn=document.getElementById("pr-n"),sec=im.parentNode,st=false;'
            'function go(){if(st||sec.style.display==="none"||!window.PRC)return;st=true;window.PRC.probe(function(L){if(!L.length){im.hidden=true;nn.hidden=true;er.hidden=false;return}L.forEach(function(x,i){var b=document.createElement("button");b.type="button";b.textContent=x.l;if(i===0)b.className="on";b.onclick=function(){ch.querySelectorAll("button").forEach(function(y){y.classList.toggle("on",y===b)});im.src=x.u};ch.appendChild(b)});im.src=L[0].u})}'
            'new MutationObserver(go).observe(sec,{attributes:true,attributeFilter:["style"]})})()</script></div>'
            + '<div class="osec" data-s="m" style="display:none">@@MTAF@@</div>'
            + '</div>')


CSS += r"""
#rw-wrap #rw{padding:10px 12px}#rw-wrap .rw-svg{max-width:190px!important;margin:4px auto!important}#rw-wrap .rw-ctl{max-width:none;text-align:center}#rw-wrap .rw-r{padding:6px 10px;margin:4px 0}
@media (min-width:1000px){#rw-wrap #rw{grid-template-columns:minmax(0,1fr)}#rw-wrap #rw>.rw-svg{grid-row:2 / span 4;max-width:none!important}#rw-wrap #rw>.rw-ctl{grid-row:6;max-width:none}}
#t-office:has(.ptd[open]) .ptd:not([open]){display:none}
"""
CSS += r"""
@media (min-width:1000px){
#t-map>.mapcard .optd>summary{display:none}
#t-map>.mapcard .optd .opts{top:0;width:300px;max-height:calc(var(--mh,560px) - 150px);gap:8px;padding:10px}
.optd .optg{display:grid;grid-template-columns:1fr 1fr;gap:6px}
.optd .optg>b{grid-column:1/-1;font-size:11px;letter-spacing:.06em;text-transform:uppercase;opacity:.75}
.optd .optg select,.optd .optg #lg,.optd .optg #lg2,.optd .optg #st{grid-column:1/-1}
.optd .opt{display:flex;align-items:center;justify-content:center;text-align:center;min-height:42px;padding:6px 8px;border-radius:12px;cursor:pointer;font-size:12.5px;font-weight:700;line-height:1.15;background:color-mix(in srgb,currentColor 9%,transparent);box-shadow:inset 0 0 0 1.5px color-mix(in srgb,currentColor 22%,transparent);user-select:none;transition:background .15s}
.optd .opt input{display:none}
.optd .opt:has(input:checked){background:#c8102e;color:#fff;box-shadow:inset 0 0 0 1.5px #fff}
.optd .opt:hover{filter:brightness(1.12)}
}
"""
CSS += r"""
.res h3{margin:0 0 6px;font-size:15px}.res-a{display:flex;justify-content:space-between;align-items:center;gap:10px;padding:11px 6px;border-bottom:1px solid color-mix(in srgb,currentColor 14%,transparent);color:inherit;text-decoration:none;font-size:14px}.res-a:last-child{border-bottom:0}.res-a i{font-style:normal;opacity:.55;flex:none}.res-a:hover span{text-decoration:underline}
@media (min-width:1000px){#t-res{display:none}#t-res.on{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:0 16px;align-items:start}#t-res>.card:first-child,#t-res>.foot,#t-res>.s{grid-column:1/-1}}
"""
CSS += r"""
html[data-th=n]{filter:invert(1) hue-rotate(180deg);background:#fff}
html[data-th=n] #map,html[data-th=n] img,html[data-th=n] video,html[data-th=n] canvas{filter:brightness(.72) hue-rotate(180deg) invert(1)}
html[data-th=n] .appbar{filter:brightness(.82) hue-rotate(180deg) invert(1)}
html[data-th=n] #trsel{filter:hue-rotate(180deg) invert(1)}
html[data-th=n] .leaflet-container{background:#d8d8d8}
"""
CSS += r"""
.optd .optg{display:grid;grid-template-columns:repeat(3,1fr);gap:8px}
.optd .optg>b{grid-column:1/-1;font-size:11px;letter-spacing:.06em;text-transform:uppercase;opacity:.75}
.optd .optg #lg,.optd .optg #lg2,.optd .optg #st{grid-column:1/-1}
.optd .optg select.tsh{display:none}
.optd .tsel{grid-column:1/-1;display:grid;grid-template-columns:repeat(3,1fr);gap:8px}
.optd .opt,.optd .opt-t{display:flex;flex-direction:column;align-items:center;justify-content:center;gap:4px;text-align:center;min-height:78px;padding:8px 4px;border-radius:14px;cursor:pointer;font:inherit;font-size:12px;font-weight:700;line-height:1.15;color:#e8eaed;border:0;
 background:linear-gradient(160deg,#3a3f47,#262a30);box-shadow:inset 0 0 0 2px transparent;user-select:none;-webkit-tap-highlight-color:transparent;transition:box-shadow .12s,color .12s}
.optd .opt::before,.optd .opt-t::before{content:attr(data-ic);font-size:26px;line-height:1}
.optd .opt input{display:none}
.optd .opt:has(input:checked),.optd .opt-t.on{background:linear-gradient(160deg,#4a4630,#2e2b1c);color:#ffe9a8;box-shadow:inset 0 0 0 2.5px #ffe9a8}
.optd .opt:hover,.optd .opt-t:hover{filter:brightness(1.12)}
"""
CSS += r"""
#res-home{display:grid;gap:12px;margin:10px 0}
.res-big{position:relative;overflow:hidden;display:flex;align-items:center;justify-content:space-between;gap:10px;min-height:96px;padding:14px 16px;border-radius:18px;border:0;cursor:pointer;text-align:left;color:#eef4fb;font:inherit;
 background:linear-gradient(135deg,#17324f,#0c1b2e);box-shadow:0 6px 18px rgba(0,0,0,.28),inset 0 0 0 1px rgba(255,255,255,.1);-webkit-tap-highlight-color:transparent}
.res-big:active{transform:scale(.985)}
.rs-t{position:relative;z-index:2;display:flex;flex-direction:column;gap:5px}.rs-t b{font-size:17px;letter-spacing:.04em;color:#f4c95d}.rs-t small{font-size:12.5px;opacity:.85;max-width:20em}
.rs-n{position:relative;z-index:2;min-width:28px;height:28px;border-radius:14px;background:rgba(244,201,93,.18);color:#f4c95d;display:flex;align-items:center;justify-content:center;font-weight:800;font-size:13px}
.rs-bg{position:absolute;inset:0;z-index:1;pointer-events:none;opacity:.55}
.rs-bg i,.rs-bg b{position:absolute;font-style:normal;font-weight:400;font-size:26px}
.rs-sun{right:52px;top:8px;animation:rsSpin 18s linear infinite}.rs-cl{right:16px;top:14px;font-size:30px!important;animation:rsDrift 6s ease-in-out infinite alternate}
.rs-d{top:30px;font-size:16px!important;animation:rsFall 2.2s linear infinite}
.rs-pl{right:20px;top:14px;animation:rsFly 7s linear infinite}.rs-pl.p2{top:52px;font-size:20px;animation-duration:10s;animation-delay:-4s}.rs-pl.p3{top:50px;animation-duration:8s;animation-delay:-2s}
.rs-gr{right:56px;top:14px;animation:rsSpin 10s linear infinite}.rs-gr.g2{right:18px;top:48px;animation:rsDrift 4s ease-in-out infinite alternate}
@keyframes rsSpin{to{transform:rotate(360deg)}}@keyframes rsDrift{to{transform:translateX(-14px)}}
@keyframes rsFall{0%{transform:translateY(-8px);opacity:0}20%{opacity:1}100%{transform:translateY(46px);opacity:0}}
@keyframes rsFly{0%{transform:translateX(90px);opacity:0}15%{opacity:1}85%{opacity:1}100%{transform:translateX(-130px);opacity:0}}
@media (prefers-reduced-motion:reduce){.rs-bg *{animation:none!important}}
.res-sec[hidden],#res-home[hidden]{display:none}
.res-back{border:0;background:rgba(128,128,128,.18);color:inherit;font:inherit;font-weight:700;padding:8px 14px;border-radius:12px;cursor:pointer;margin:6px 0}
.res-h{margin:8px 2px 10px;font-size:18px;letter-spacing:.03em}
.card.res{border-left:5px solid var(--rc,#8fd3ff)}.rs-dot{display:inline-block;width:10px;height:10px;border-radius:50%;background:var(--rc,#8fd3ff);margin-right:8px}
@media (min-width:1000px){#res-home{grid-template-columns:1fr 1fr}}
#res-home{width:min(1100px,100%);margin:12px auto}.res-sec{width:min(1100px,100%);margin-left:auto;margin-right:auto}
"""
CSS += r"""
.zt-tbl{display:table!important;border-collapse:separate;border-spacing:3px;width:100%;font-size:12px}
.zt-tbl th{font-weight:700;text-align:left;padding:3px 4px;white-space:normal;text-transform:none;letter-spacing:0;opacity:1}.zt-tbl thead th{text-align:center}
.zt-tbl td{text-align:center;border-radius:8px;padding:5px 3px;line-height:1.15}.zt-tbl td b{display:block;font-size:12px}
.zt-tbl tr[data-k]{cursor:pointer}.zt-b{display:grid!important;grid-template-columns:repeat(3,minmax(0,1fr));gap:6px}.zt-b .hb{padding:6px 4px;font-size:12px;line-height:1.15}
.zt-t[hidden]{display:none}
.optd .optg{grid-template-columns:repeat(3,minmax(0,1fr))!important}.optd .opt,.optd .opt-t{min-width:0;overflow-wrap:anywhere;hyphens:manual;font-size:11.5px}
#t-map>.mapcard .optd .opts{overflow-x:hidden}.optd .opts{flex-wrap:nowrap!important}.optd .opts>.optg{flex-shrink:0}
"""
CSS += r"""
#t-map>.mapcard>.mstrip{position:absolute;z-index:505;left:10px;right:10px;bottom:calc(var(--shh,64px) + 84px);margin:0;padding:6px 10px;border-radius:14px;background:color-mix(in srgb,var(--b0,#10141c) 82%,transparent);-webkit-backdrop-filter:blur(12px);backdrop-filter:blur(12px);box-shadow:0 6px 18px rgba(0,0,0,.4)}
@media (max-width:899px){#t-map:has(.dock.open)>.mapcard>.mstrip{display:none}}
@media (min-width:900px){#t-map>.mapcard>.mstrip{left:452px;right:12px;bottom:84px}}
.mstrip:empty{display:none}.ms-h{font-size:12px;margin:0 0 2px}.ms-h span{color:var(--mut)}
.mstrip .cb-grid{grid-template-columns:repeat(6,minmax(0,1fr));margin:2px 0}.mstrip .cb-c{font-size:11px;padding:5px 2px}
"""
CSS += r"""
#t-map>.mapcard>.trsel{position:absolute;z-index:520;top:54px;left:10px;display:flex;gap:6px;flex-wrap:nowrap;right:10px}
.trsel button{border:0;border-radius:999px;padding:6px 9px;font:inherit;font-size:11.5px;white-space:nowrap;font-weight:700;background:rgba(20,24,32,.78);color:#fff;box-shadow:0 3px 10px rgba(0,0,0,.35);cursor:pointer}
.trsel button.on{background:#d71920}
.dock:not(.open){display:none}#t-map>.mapcard>.trgo{position:absolute;z-index:520;top:92px;left:10px;border:0;border-radius:999px;padding:5px 11px;font:inherit;font-size:11.5px;font-weight:700;background:rgba(255,255,255,.92);color:#222;box-shadow:0 3px 10px rgba(0,0,0,.35);cursor:pointer}.brgo{border:0;border-radius:999px;padding:3px 9px;font:inherit;font-size:11px;font-weight:800;background:#d71920;color:#fff;box-shadow:0 2px 8px rgba(0,0,0,.45);cursor:pointer;white-space:nowrap}
"""
CSS += r"""
#t-map>.mapcard>.swlf{position:absolute;z-index:520;top:130px;right:10px;padding:5px 10px;border-radius:999px;font-size:11px;font-weight:700;background:rgba(18,24,34,.86);color:#fff;box-shadow:0 3px 10px rgba(0,0,0,.35);pointer-events:none;white-space:nowrap}
.swlf[hidden]{display:none}.wlvb{position:absolute;z-index:521;top:162px;right:10px;display:flex;gap:4px}.wlvb[hidden]{display:none}.wlvp{grid-column:1/-1;display:flex;flex-wrap:wrap;gap:6px;align-items:center;padding:2px 4px 6px}.wlvp b{font-size:11px;opacity:.8;width:100%}.wlvp button{border:0;border-radius:10px;padding:8px 12px;font:700 12px sans-serif;background:#2a3140;color:#fff}.wlvp button.on{background:#ff9f1c;color:#111}.wlvb button{border:0;border-radius:999px;padding:5px 9px;font:700 11px sans-serif;background:rgba(18,24,34,.86);color:#fff;box-shadow:0 2px 6px rgba(0,0,0,.35)}.wlvb button.on{background:#ff9f1c;color:#111}.wl-g{display:inline-block;width:60px;height:6px;border-radius:3px;vertical-align:middle;margin:0 4px;background:linear-gradient(90deg,#7fc4ff,#5be3a6,#c4ee5a,#ffd23d,#ff9a3a,#ff4d4d)}.swlf small{font-weight:600;opacity:.85}.wn-mx{transform:translate(-50%,-50%);background:rgba(18,24,34,.9);color:#fff;border:1.5px solid #ffd23d;border-radius:999px;padding:2px 8px;font-size:11px;font-weight:800;white-space:nowrap}.wn-cv{position:absolute;left:0;top:0;width:100%;height:100%;z-index:410;pointer-events:none}.fsl-l{display:inline-block;width:max-content;transform:translate(-50%,-50%);background:#fff;color:#b71c1c;border:1.5px solid #b71c1c;border-radius:6px;padding:0 5px;font-size:11px;font-weight:800;white-space:nowrap}
"""
CSS += r"""
#nsel-bar{white-space:nowrap;position:fixed;top:128px;left:50%;transform:translateX(-50%);z-index:2500;display:flex;gap:12px;align-items:center;background:#e53935;color:#fff;padding:6px 8px 6px 14px;border-radius:999px;box-shadow:0 4px 16px #0006;font-size:13px}#nsel-bar[hidden]{display:none}#nsel-bar button{background:#fff;color:#e53935;border:0;border-radius:999px;padding:6px 16px;font-weight:800;font-size:14px}.nvp.sel i{outline:3px solid #e53935;transform:scale(1.5)}.nvpick{margin-top:8px;padding:8px 14px;border-radius:999px;border:2px solid #ff9f1c;background:#fff8ec;color:#222;font-weight:800;cursor:pointer}.cm-w{position:relative;width:0;height:0}.cm-d{position:absolute;left:-11px;top:-11px;width:22px;height:22px;box-sizing:border-box;border-radius:50%;border:3px solid #fff;box-shadow:0 1px 6px #000a;color:#fff;font:800 11px/16px sans-serif;text-align:center;background:#ff9f1c}.cm-d.dep{background:#43a047}.cm-d.arr{background:#e53935}.cm-d.lir{background:#1565c0}
.cm-l{position:absolute;left:15px;top:-11px;white-space:nowrap;background:#fffffff2;color:#111;padding:2px 9px;border-radius:999px;font:700 12px/18px sans-serif;box-shadow:0 1px 6px #0007}.rw-n{white-space:nowrap}
.card[data-info=brief] .trs{grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px;margin:14px 0 6px}
.card[data-info=brief] .tr{--acc:#9aa7b4;display:grid;grid-template-columns:auto 1fr;column-gap:12px;align-items:center;text-align:left;border:1px solid var(--bd,#d9dee5)!important;border-left:6px solid var(--acc)!important;border-radius:18px!important;padding:12px 14px;background:color-mix(in srgb,var(--acc) 13%,transparent)!important;box-shadow:0 1px 4px #0001!important;transition:box-shadow .15s,transform .15s}
@media (max-width:700px){.card[data-info=brief] .trs{grid-template-columns:1fr!important}.card[data-info=brief] .tr{padding:10px 14px}}
.card[data-info=brief] .tr:hover{transform:translateY(-1px);box-shadow:0 4px 12px #0002}
.card[data-info=brief] .tr::after{display:none}.card[data-info=brief] .tr::before{content:attr(data-ic);position:static;inset:auto;grid-row:1 / span 2;width:auto;height:auto;background:none;opacity:1;filter:none;-webkit-mask-image:none;mask-image:none;font-size:26px;line-height:1}
.card[data-info=brief] .tr b{font-size:15px;grid-column:2;grid-row:1}.card[data-info=brief] .tr .rk{font-size:12px;opacity:.8;grid-column:2;grid-row:2}.card[data-info=brief] .tr::before{grid-column:1;grid-row:1 / span 2;display:block!important;content:attr(data-ic)!important}
.card[data-info=brief] .tr.sel{box-shadow:0 0 0 3px var(--acc),0 6px 16px #0003!important}
.card[data-info=brief] .tr.c0{--acc:#43a047}.card[data-info=brief] .tr.c1{--acc:#e6c200}.card[data-info=brief] .tr.c2{--acc:#f08a24}.card[data-info=brief] .tr.c3{--acc:#ef5350}
#br-night{margin:8px 0;padding:6px 12px;border-radius:999px;background:color-mix(in srgb,#7a8794 12%,transparent);font-size:12px;display:inline-block}
.bhsel{display:flow-root;margin:12px 0;padding:12px 14px;border:1px solid var(--bd,#d9dee5);border-radius:18px;background:color-mix(in srgb,#7a8794 6%,transparent)}
.bhsel .brhead b{font-size:11px;letter-spacing:.12em;text-transform:uppercase;color:var(--mut,#667)}.bhk>b{font-size:16px}
.bhsel{margin:14px 0 16px;padding:16px 14px 12px;border:0;border-radius:22px;background:linear-gradient(165deg,#fff 0%,#f7f3f3 100%);box-shadow:0 8px 24px rgba(70,20,30,.10),inset 0 0 0 1px rgba(150,50,60,.12)}
.bhsel .brhead{display:flex;align-items:center;justify-content:space-between;gap:8px;margin:0 0 6px}.bhlg{font:600 10.5px Inter,sans-serif;color:#6a5a5c;display:flex;align-items:center;gap:4px;white-space:nowrap}.bhlg i{width:9px;height:9px;border-radius:50%;display:inline-block;margin-left:6px}.bhlg i.c0{background:#3cbf7a}.bhlg i.c1{background:#f2c94c}.bhlg i.c3{background:#e5564d}
.bhsel .bhk{margin:6px 0 2px}.bhsel .bhk>b{font-size:19px;font-weight:800;display:block;margin-bottom:8px}
.bhsel .bhs{display:flex;gap:5px;margin:0}.bhsel .bhc{flex:1 1 0;min-width:0;height:44px;padding:0;border:0;border-radius:13px;font:800 13px Inter,sans-serif;color:#14201a;box-shadow:inset 0 -3px 0 rgba(0,0,0,.14);transition:transform .12s,box-shadow .12s}
.bhsel .bhc.c0{background:linear-gradient(#54d08e,#35b572)}.bhsel .bhc.c1{background:linear-gradient(#f7d862,#eec23c)}.bhsel .bhc.c2{background:linear-gradient(#f7ac58,#ee8f35)}.bhsel .bhc.c3{background:linear-gradient(#ee6f66,#dd4c43);color:#fff}.bhsel .bhc.cn{background:#d7dce1}
.bhsel .bhc.sel{transform:translateY(-3px) scale(1.07);box-shadow:0 0 0 3px #fff,0 0 0 5px #b3262d,0 6px 12px rgba(0,0,0,.25)}
.bhnt{font:500 11px Inter,sans-serif;color:#7a6a6c;margin-top:10px}
.brtg{margin:6px 0 12px;padding:7px 16px;border-radius:999px;font-weight:700}
.trn-cols{gap:18px}.ptd{border:1px solid var(--bd,#d9dee5);border-radius:14px;margin:8px 0;padding:2px 10px;background:color-mix(in srgb,#7a8794 5%,transparent)}.ptd>summary{padding:8px 2px;font-size:14px}
.wa{width:0;height:0;position:relative}.wa svg{position:absolute;left:-11px;top:-11px;filter:drop-shadow(0 0 2px #000)}.wk{position:absolute;left:-12px;top:9px;width:24px;text-align:center;font:800 10px/10px sans-serif;color:#fff;text-shadow:0 0 3px #000,0 0 3px #000}.wl-t{display:inline-block;width:80px;height:9px;border-radius:5px;vertical-align:middle;margin:0 6px;background:linear-gradient(90deg,#2b4fd8,#28aae6,#3cb964,#f0d728,#f08c1e,#dc2828)}.sg-l{width:max-content;transform:translate(-50%,-115%);white-space:nowrap;font:800 12px/16px sans-serif;padding:2px 9px;border-radius:999px;color:#fff;box-shadow:0 2px 6px #0008;pointer-events:auto;cursor:pointer}.awpop .leaflet-popup-content{margin:10px 12px}.awpu pre.taf{max-height:150px;overflow:auto;white-space:pre-wrap;margin:6px 0;font-size:11.5px}.awpb{display:flex;gap:6px;flex-wrap:wrap}.awpb button,.awb{border:0;border-radius:10px;padding:8px 10px;font-weight:800;font-size:12.5px;background:#b00d26;color:#fff;font-family:inherit}.awpb button[data-a=v]{background:#3a4654}.aw-top{display:flex;align-items:center;gap:10px}.aw-top h2{margin:0}.aw-modes{display:flex;gap:6px;margin:4px 0 8px}.aw-modes button{border:1.5px solid #8a94a0;background:none;color:inherit;border-radius:999px;padding:5px 14px;font-weight:700;font-family:inherit}.aw-modes button.on{background:#b00d26;border-color:#b00d26;color:#fff}.aw-hrs{display:flex;gap:5px;flex-wrap:wrap;margin-bottom:8px}.awh{border:2.5px solid #888;background:none;color:inherit;border-radius:10px;padding:3px 8px;font-weight:700;font-size:12px;font-family:inherit}.awh.on{background:#222;color:#fff}#aw-sc .cm-wrap{height:380px}.aw-secs{display:flex;gap:5px;flex-wrap:wrap;margin-bottom:6px}.aw-secs button{border:2px solid #888;background:none;color:inherit;border-radius:999px;padding:2px 10px;font-weight:700;font-size:12px;font-family:inherit}.aw-secs button.on{background:#222;color:#fff}#aw-sd{font-size:12px;margin-bottom:6px}.cm-wrap.skym #cm-map,.cm-wrap.skym #m3,.cm-wrap.skym #m3p,.cm-wrap.skym #rwi{visibility:hidden}.cm-wrap.skym #aw-sky{display:block}.cm-wrap.skym #aw-skyc{display:flex}.cm-wrap.skym #aw-pill{display:block}#aw-pill{display:none;position:absolute;left:10px;top:10px;z-index:7;max-width:calc(100% - 150px);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;background:#0d1620d9;color:#fff;border-radius:999px;padding:6px 12px;font-weight:700;font-size:13px}#cm-sky{right:62px}#cm-sky.on{background:#ff9f1c}#sk-info{font-size:12px;opacity:.85}#aw-sky,#aw2-sky{position:absolute;inset:0;width:100%;height:100%;display:none;touch-action:pan-y;cursor:grab;z-index:3}#aw-skyc,#aw2-skyc{position:absolute;left:8px;bottom:8px;z-index:6;gap:6px;display:none}#aw-skyc button,#aw2-skyc button{border:0;border-radius:12px;padding:6px 8px;font:700 12px sans-serif;background:rgba(20,26,36,.78);color:#fff}#aw-skyc button.on,#aw2-skyc button.on{background:#ff9f1c;color:#111}.trsel button{border-radius:14px!important;padding:6px 10px!important;display:flex;align-items:center;gap:5px;flex:1 1 0;justify-content:center;background:linear-gradient(150deg,rgba(27,49,87,.88),rgba(19,38,69,.88))!important;border:1px solid rgba(255,255,255,.18)!important}.trsel button i{font-style:normal;font-size:15px}.trsel button b{font-size:11.5px}.trsel button.on{background:linear-gradient(150deg,#e53935,#b00d26)!important;border-color:#fff!important}#bulbox>summary{cursor:pointer}#bul-body{padding-bottom:8px}#mstrip,.mstrip{display:none!important}#aw-rk{display:none}#aw-met{padding:8px 12px}#aw-met pre{margin:0;font-size:11.5px;white-space:pre-wrap}@media(min-width:900px){#aw-sc .cm-wrap{height:clamp(440px,calc(100vh - 250px),820px)}}.aw-modes{flex-wrap:wrap}#aw-3d{position:absolute;inset:0;display:none}#aw-sky,#aw2-sky{position:absolute;inset:0;width:100%;height:100%;display:none;touch-action:pan-y;cursor:grab;z-index:3}#aw-z,#aw-skyc,#aw2-skyc{position:absolute;left:8px;bottom:8px;z-index:6;gap:6px;display:none}#aw-z button,#aw-skyc button,#aw2-skyc button{border:0;border-radius:12px;padding:6px 8px;font:700 12px sans-serif;background:rgba(20,26,36,.78);color:#fff}#aw-sky~#aw-pill{z-index:7}#aw-3d .cl,#aw-3d .rw-n{white-space:nowrap}#aw-rb{position:absolute;right:8px;top:8px;z-index:7;border:0;border-radius:999px;padding:6px 12px;font:800 12.5px sans-serif;background:rgba(20,26,36,.78);color:#fff;opacity:.7;cursor:pointer}#aw-rb.on{background:#1e88e5;opacity:1}.awpop .s,.awpop .prh,.awsp{color:#1a1a1a!important;opacity:1!important}.awsh{display:flex;flex-wrap:wrap;gap:4px;margin:6px 0}.awsh span{border:2px solid #888;border-radius:8px;padding:1px 6px;font-size:11px;font-weight:700}.awsp pre.taf{max-height:130px;overflow:auto;white-space:pre-wrap;margin:6px 0;font-size:11.5px}#aw-map{position:absolute;inset:0}#aw-pill,#aw2-pill{position:absolute;left:10px;top:10px;z-index:500;background:#0d1620d9;color:#fff;border-radius:999px;padding:6px 12px;font-weight:700;font-size:13px}.awd{display:inline-block;width:10px;height:10px;border-radius:50%;margin-right:4px}#r3p{position:absolute;right:8px;top:214px;z-index:20000;width:min(220px,62%);background:#0e1620e6;color:#e6edf5;border-radius:12px;padding:8px 10px;font-size:12px;line-height:1.35;box-shadow:0 2px 10px #0008}#r3p .r3r{display:flex;gap:8px;align-items:center;margin:4px 0}#r3p input[type=range]{flex:1;min-width:0}#r3p .mut{color:#9fb0c3}#r3p .r3n{font-size:10.5px;margin-top:4px}.r3il{width:0;height:0;position:relative}.r3al{background:#0aa5c0;color:#fff;padding:1px 7px;border-radius:999px;font:800 11px/15px sans-serif}.sg-pu{font-size:12.5px;line-height:1.4}.sg-pu .mut{color:#555}.sg-raw{margin-top:6px;max-height:180px;overflow:auto;white-space:pre-wrap;font:12px/1.35 monospace;background:#f1f1f1;color:#111;padding:6px;border-radius:6px}.gf-t{display:flex;gap:6px;margin:6px 0}.gf-r{display:flex;flex-direction:column;align-items:center;font-size:11px;opacity:.7}.gf-r.on{opacity:1;font-weight:800}.gf-r i{font-style:normal;font-weight:800;min-width:30px;text-align:center;padding:3px 0;border-radius:6px}.gf-b{width:38px;height:38px;border-radius:50%;transform:translate(-50%,-50%);border:2px solid #fff;display:flex;flex-direction:column;align-items:center;justify-content:center;line-height:1;box-shadow:0 1px 5px #0009;cursor:pointer;pointer-events:auto}.gf-b b{font-size:13px}.gf-b span{font-size:10px;font-weight:800}@keyframes gnbl{0%,100%{opacity:1}50%{opacity:.25}}.gn-blink{animation:gnbl 1s ease-in-out infinite}.gn-chip.g3{animation:gnbl 1.2s ease-in-out infinite}.sg-l.sig{background:#d32020}.sg-l.air{background:#2459b8}.cm-wrap{perspective:900px}.cm3d{position:absolute;right:10px;top:10px;z-index:1000;border:0;border-radius:999px;padding:5px 12px;font-weight:800;font-size:13px;background:#fffffff0;color:#111;box-shadow:0 2px 8px #0006;cursor:pointer}.cm3d.on{background:#ff9f1c}
.fuelbox{margin:12px 0;border:1.5px solid #c8a0a4;border-radius:16px;padding:2px 14px;background:#fff}.fuelbox>summary{cursor:pointer;font-weight:800;padding:12px 0;list-style:none;display:flex;justify-content:space-between}.fuelbox>summary::after{content:"▾";opacity:.6}.fuelbox[open]>summary::after{content:"▴"}.fuelbox>summary::-webkit-details-marker{display:none}.fuelbox[open]>summary{border-bottom:1px solid var(--bd,#d9dde3);margin-bottom:8px}.ut-ac{display:flex;align-items:center;gap:12px;background:#e9eff6;border-radius:12px;padding:6px 12px;margin:2px 0 8px}.ut-ac b{display:block;font-size:15px}.ut-ac small{color:#667}.spr,.plane,.bolt{width:0;height:0}.spr img{position:absolute;pointer-events:none;max-width:none}.pbd,.psh{position:absolute;pointer-events:none}.pbd svg,.psh svg{width:100%;height:100%;display:block}.psh{filter:brightness(0) blur(1.5px);opacity:.35}.cl,.rw-n,.sg-l{z-index:5000}#m3r{position:absolute;left:0;top:0;right:0;bottom:0;z-index:650;background:radial-gradient(1.2px 1.2px at 12% 14%,#fff,transparent),radial-gradient(1px 1px at 33% 8%,#fff,transparent),radial-gradient(1.4px 1.4px at 55% 18%,#fff,transparent),radial-gradient(1px 1px at 78% 10%,#dfe8ff,transparent),radial-gradient(1.2px 1.2px at 90% 24%,#fff,transparent),radial-gradient(1px 1px at 22% 30%,#cfd9ff,transparent),radial-gradient(1px 1px at 66% 34%,#fff,transparent),radial-gradient(1px 1px at 44% 3%,#fff,transparent),linear-gradient(#02030a,#0a1230 55%,#1a2a55)}.leaflet-bottom.leaflet-left .r3b{margin-bottom:84px}.r3b a{font:800 13px sans-serif;width:auto!important;padding:0 10px;min-width:34px;text-align:center}#m3h{position:absolute;left:8px;bottom:8px;right:8px;z-index:5;display:flex;gap:4px;flex-wrap:wrap}#m3h button{border:0;border-radius:12px;padding:5px 9px;font:700 12px sans-serif;background:rgba(20,26,36,.72);color:#fff}#m3h button.on{background:#e53935}#m3p{position:absolute;left:8px;top:8px;right:70px;z-index:5;background:rgba(20,26,36,.78);color:#fff;border-radius:12px;padding:5px 10px;font:700 12px/1.3 sans-serif}#m3{position:absolute;left:0;top:0;right:0;bottom:0;z-index:4;border-radius:inherit;overflow:hidden}.cm-wrap.d3m{min-height:420px}.cm-wrap.d3m #cm-map{visibility:hidden}.cm-wrap .cm3d{z-index:6}#m3 .rw-n,#m3 .cl{white-space:nowrap}.cm-wrap.d3 #cm-map{transform:rotateX(52deg) rotateZ(20deg) scale(1.35);transform-origin:50% 58%;transition:transform .5s}#cm-map{transition:transform .5s}
.isb-l{transform:translate(-50%,-50%);color:#fff;font:700 10px/12px sans-serif;text-shadow:0 0 3px #000,0 0 3px #000;background:#0003;padding:0 2px;border-radius:3px}
.isb-x{transform:translate(-50%,-50%);text-align:center;font-weight:900;text-shadow:0 0 4px #000}.isb-x b{display:block;font-size:26px;line-height:22px}.isb-x small{font-size:11px;color:#fff}.isb-x.hi b{color:#ff5a4d}.isb-x.lo b{color:#5ab4ff}
.gn-f{margin-top:6px}.gn-f b{font-size:11px;letter-spacing:.04em;text-transform:uppercase;opacity:.85}.gn-fs{display:flex;gap:3px;margin-top:3px}.gn-fs span{flex:1;min-width:0;border-radius:6px;padding:2px 0;text-align:center;background:#4caf50}.gn-fs span i{font-style:normal;font-size:10px;font-weight:700;color:#fff}.gn-fs .f1{background:#e6b800}.gn-fs .f2{background:#f08a24}.gn-fs .f3{background:#e5202e}.gn-fs .now{outline:2px solid #fff}.gn-pk{margin-top:4px;font-weight:700}
#cm-card{padding:10px 12px}#cm-card h2{margin:0 0 6px}.cm-wrap{position:relative;height:300px;border-radius:14px;overflow:hidden;background:#1b2a3a}#cm-map{position:absolute;inset:0}
.cm-use{margin-top:6px;font-weight:800;font-size:13px}.rw-n{transform:translate(-50%,-50%);background:#fff;color:#222;border:2px solid #666;border-radius:8px;padding:0 6px;font-weight:800;font-size:12px}.rw-n.on{background:#ffd54f;border-color:#b88700}.rw-big{transform:translate(-50%,-50%);min-width:54px;text-align:center;background:#fff;color:#e53935;border:3px solid #e53935;border-radius:14px;padding:2px 10px;font-weight:900;font-size:34px;line-height:1.1;box-shadow:0 2px 8px #0006}#rw-wrap{display:none!important}
.card[data-info=brief]{display:flow-root}#cm-card{margin:12px 0}@media (min-width:1000px){#cm-card{float:right;width:440px;margin:0 0 12px 18px}.cm-wrap{height:420px}}
"""
CSS += r"""
.trnsw{display:flex;gap:8px;margin:10px 0}.trnsw[hidden]{display:none}.trnsw button{flex:1;padding:12px 6px;border-radius:14px;border:1.5px solid #c8102e;background:transparent;color:inherit;font-weight:700;font-size:14px;cursor:pointer}.trnsw button.on{background:#c8102e;color:#fff}
.cb-c[data-t]{cursor:pointer}.cb-c.pk{outline:3px solid #1a0507;outline-offset:-2px}
#trn-cols[data-v="l"] .trn-r{display:none}#trn-cols[data-v="r"] .trn-l{display:none}
@media(min-width:1000px){.trnsw{max-width:560px;margin:10px auto 14px}.trn-cols{max-width:1100px;margin-left:auto;margin-right:auto}}
"""
CSS += r"""
.card.ut{max-width:min(1600px,96vw)!important;width:100%;padding:22px 26px}.card.ut .ut-grid,.card.ut .utb{grid-template-columns:repeat(auto-fit,minmax(190px,1fr))!important}.card.ut h2{font-size:15px}
#ut-nav{grid-template-columns:repeat(6,1fr)!important;gap:10px}#ut-nav button{padding:14px 6px!important;font-size:14px!important}#ut-nav button i{font-size:26px!important}
.ut-cats button{font-size:14px!important;padding:8px 14px!important}.ut-lbl{font-size:13px}
.ut-row input,.ut-row select,.ut-grid input{font-size:20px!important;padding:12px!important}.ut-grid label{font-size:13px}.ut-grid{grid-template-columns:repeat(auto-fit,minmax(200px,1fr))!important;gap:12px!important}
.ut-seg button{font-size:14px!important;padding:10px 14px!important}.ut-btn{font-size:16px!important;padding:12px 18px!important}
.ut-out,.ut-cs{grid-template-columns:repeat(auto-fit,minmax(180px,1fr))!important;gap:12px!important}.ut-c{padding:12px 14px!important}.ut-c b{font-size:24px!important}.ut-c small{font-size:12px!important}
@media(max-width:700px){#ut-nav{grid-template-columns:repeat(3,1fr)!important}#ut-nav button{font-size:11.5px!important}#ut-nav button i{font-size:22px!important}.card.ut{padding:14px}.ut-grid{grid-template-columns:1fr 1fr!important}.ut-c b{font-size:20px!important}}
"""
CSS += r"""
.spb{margin:0 0 10px}.spb .s{font-size:12.5px}
#of-wrap #office{box-shadow:none;padding:0;margin:10px 0 0;background:none;border:0}#of-wrap{margin-top:6px}.ofg{margin:8px 0;text-align:center;opacity:.8}.ofg[hidden]{display:none}
#of-tl .tsel{display:none}
#of-tiles.tiles{display:grid!important;grid-template-columns:repeat(auto-fill,minmax(96px,1fr));gap:5px!important}
#of-tiles .tile{padding:5px 6px!important;border-radius:8px!important;text-align:center;box-shadow:inset 0 0 0 1px rgba(0,0,0,.5)!important;grid-column:auto!important}
#of-tiles .tile .tt{display:block!important;font-size:9px!important;margin:0 0 1px}#of-tiles .tile .tl{width:auto!important;display:block!important;flex:none!important}
#of-tiles .tile .ti,#of-tiles .tile .lvl,#of-tiles .tile .tc,#of-tiles .tile::after,#of-tiles .tile[data-info]:after{display:none!important}
#of-tiles .tile .tv b{font-size:15px!important}#of-tiles .tile .tv .tu{font-size:10px!important}
.navsel[hidden]{display:none!important}
.of-g1{font-size:34px;text-align:center;letter-spacing:8px}#of-gate{text-align:center}#of-gate[hidden],#of-wrap[hidden]{display:none}
.brx{margin:12px 0 0;padding:12px 0 0;border-top:1px solid rgba(128,128,128,.35)}.brx[hidden]{display:none}.brcol .brx{display:none}
.brtg{margin:10px 0 0;padding:8px 14px;border-radius:999px;border:1.5px solid #c8102e;background:transparent;color:inherit;font-weight:700;font-size:13px;cursor:pointer}.brtg[hidden]{display:none}
"""
CSS += r"""
.card.ut{max-width:720px;margin-left:auto;margin-right:auto}
#ut-nav{display:grid;grid-template-columns:repeat(4,1fr);gap:8px;margin:12px 0}
#ut-nav button{border-radius:14px;padding:10px 4px;display:flex;flex-direction:column;align-items:center;gap:2px;font-size:12.5px;line-height:1.15;text-align:center}
#ut-nav button i{font-style:normal;font-size:20px}
.ut-cats{flex-wrap:nowrap;overflow-x:auto;padding-bottom:4px;-webkit-overflow-scrolling:touch;scrollbar-width:none}.ut-cats::-webkit-scrollbar{display:none}
.ut-cats button{flex:none;padding:6px 12px;font-size:12.5px;border-width:1px}
#ut-cv .ut-row{display:grid;grid-template-columns:1.3fr 1fr;gap:10px}
#ut-cv .ut-row input{font-size:24px;font-weight:800;padding:12px}#ut-cv .ut-row select{font-size:18px}
.ut-out{grid-template-columns:repeat(auto-fit,minmax(150px,1fr))}.ut-out .ut-c{padding:10px 12px}.ut-out .ut-c b{font-size:21px;margin-top:2px}
@media(max-width:420px){#ut-nav{grid-template-columns:repeat(2,1fr)}}
"""
CSS += r"""
.nwb{margin:10px 0;padding:8px 0;border-top:1px solid rgba(128,128,128,.3)}.nwg{display:flex;gap:10px;align-items:center;flex-wrap:wrap}.nwsv{width:150px;height:150px;flex:none}
.nwbig{font-size:20px;font-weight:800;margin-bottom:4px}.nwr{display:flex;flex-direction:column;margin:3px 0;font-size:13px}.nwr.best b{color:#1f8a4c}
.gn-chip{position:absolute;left:10px;top:130px;max-width:min(300px,78%);z-index:900;background:rgba(18,24,34,.86);-webkit-backdrop-filter:blur(10px);backdrop-filter:blur(10px);color:#fff;border-radius:14px;padding:6px 11px;font-size:12px;line-height:1.35;cursor:pointer;box-shadow:0 4px 14px rgba(0,0,0,.4)}
.gn-h{display:flex;align-items:center;gap:7px;white-space:nowrap}.gn-h b{font-size:12px}.gn-h i{font-style:normal;opacity:.7;margin-left:2px}.gn-l{font-weight:700;opacity:.9}
.gn-d0{width:9px;height:9px;border-radius:50%;background:#43a047;flex:none;box-shadow:0 0 0 2px rgba(255,255,255,.25)}.g1 .gn-d0{background:#ffd60a}.g2 .gn-d0{background:#ff8c1a}.g3 .gn-d0{background:#e5202e}
.gn-b{display:none;margin-top:6px;padding-top:6px;border-top:1px solid rgba(255,255,255,.18);font-size:11.5px}.gn-chip.open .gn-b{display:block}.gn-ar{color:#e5202e;font-size:15px;line-height:1;text-shadow:0 0 3px #fff,0 0 3px #fff}.gn-m{display:flex;gap:6px;margin-bottom:6px}.gn-m button{flex:1;border:0;border-radius:999px;padding:4px 8px;font:inherit;font-size:11px;font-weight:700;background:rgba(255,255,255,.16);color:#fff;cursor:pointer}.gn-m button.on{background:#d71920}
.gn-chip .gn-s{display:block;opacity:.7;font-size:10.5px}.gn-star{color:#fff;font-size:20px;text-shadow:0 0 3px #000,0 0 6px #e5202e;transform:translate(-9px,-12px)}
"""

CSS += r"""
/* ===== v0.11.95: Radar a tutto schermo stile Windy ===== */
#mnb{display:none}
.appbar{padding-top:calc(10px + env(safe-area-inset-top))}
body:has(#t-map.on)::before{content:"";position:fixed;top:0;left:0;right:0;height:calc(env(safe-area-inset-top) + 8px);background:linear-gradient(rgba(0,0,0,.55),transparent);z-index:300;pointer-events:none}
body:has(#t-map.on) #t-map>.mapcard>.swlf{top:auto;bottom:calc(var(--shh,0px) + var(--tbh,0px) + 182px);right:10px}
body:has(#t-map.on) #t-map>.mapcard>.wlvb{top:auto;bottom:calc(var(--shh,0px) + var(--tbh,0px) + 74px);right:10px;flex-direction:column;align-items:flex-end}
body:has(#t-map.on) .wlvb button{background:rgba(18,24,34,.78)}
body:has(#t-map.on) .mlab{display:none}
body.hopen:has(#t-map.on) .mlab{display:block;position:fixed;left:14px;top:calc(206px + env(safe-area-inset-top));bottom:auto;z-index:615;max-width:80%}
body:has(#t-map.on) #mnb{display:flex;position:fixed;z-index:620;top:calc(10px + env(safe-area-inset-top));left:10px;width:40px;height:40px;align-items:center;justify-content:center;border:0;border-radius:50%;background:rgba(255,255,255,.94);color:#1b1f27;font-size:20px;font-weight:700;box-shadow:0 4px 14px rgba(0,0,0,.35);cursor:pointer;padding:0}
body:has(#t-map.on) .appbar{position:fixed;top:0;left:0;right:0;height:0;min-height:0;padding:0;margin:0;overflow:visible;background:none!important;box-shadow:none!important;border:0;border-radius:0!important;-webkit-backdrop-filter:none;backdrop-filter:none;pointer-events:none;z-index:610}
body:has(#t-map.on) .appbar>*{display:none}
body.hopen:has(#t-map.on) .appbar{pointer-events:auto;height:auto;top:calc(58px + env(safe-area-inset-top));left:10px;right:10px;padding:12px 14px;flex-wrap:wrap;border-radius:18px!important;background:linear-gradient(110deg,#4a070c 0%,#b3121b 58%,#ff4b3a 100%)!important;box-shadow:0 14px 34px rgba(0,0,0,.5)!important;max-width:520px}
body.hopen:has(#t-map.on) .appbar>*{display:flex}
body.hopen:has(#t-map.on) .appbar .rt{flex-wrap:wrap;gap:8px}
html:has(#t-map.on) .appbar .ttl h1{font-size:16px}
body:has(#t-map.on) #t-map>.mapcard{position:fixed!important;left:0;right:0;top:0;bottom:0;margin:0!important;height:auto!important;width:auto;z-index:1}
body:has(#t-map.on) #t-map>.mapcard #map{border-radius:0!important}
body:has(#t-map.on) #t-map.on{transform:none!important;animation:none!important;filter:none!important}
body:has(#t-map.on) #t-map>.mapcard .viewbar{top:calc(10px + env(safe-area-inset-top));left:58px;width:min(190px,48vw)}
body:has(#t-map.on) #t-map>.mapcard .optd{top:calc(10px + env(safe-area-inset-top))}
body:has(#t-map.on) #t-map>.mapcard>#lg{top:calc(58px + env(safe-area-inset-top))}
body:has(#t-map.on) #t-map>.mapcard>.trsel{top:calc(54px + env(safe-area-inset-top))}
body:has(#t-map.on) .trsel button{background:rgba(20,24,32,.6);-webkit-backdrop-filter:blur(8px);backdrop-filter:blur(8px)}
body:has(#t-map.on) #t-map>.mapcard>#st{top:calc(100px + env(safe-area-inset-top))}
body:has(#t-map.on) #t-map>.mapcard>.bar{bottom:calc(var(--shh,0px) + var(--tbh,0px) + 12px)}
body:has(#t-map.on) #t-map>.mapcard>.mstrip{bottom:calc(var(--shh,0px) + var(--tbh,0px) + 84px)}
body:has(#t-map.on) .dock{bottom:var(--tbh,0px)}
body:has(#t-map.on) .hnote-fs{display:block}
#t-map .fsn{display:none}
body:has(#t-map.on) #t-map .fsn{display:block;position:fixed;z-index:5;left:0;right:0;top:calc(1px + env(safe-area-inset-top));text-align:center;font-size:9.5px;font-weight:800;letter-spacing:.2px;color:#fff;text-shadow:0 1px 3px rgba(0,0,0,.9);pointer-events:none}
@media (max-width:899px){
body:has(#t-map.on) .tabbar{left:10px;right:10px;bottom:calc(8px + env(safe-area-inset-bottom));width:auto;max-width:none;transform:none;padding:4px 6px;gap:2px;border-radius:22px!important;background:rgba(18,8,10,.72)!important;-webkit-backdrop-filter:blur(18px) saturate(1.4);backdrop-filter:blur(18px) saturate(1.4);box-shadow:0 8px 24px rgba(0,0,0,.45)!important;border:0}
body:has(#t-map.on) .tabbar button{padding:4px 2px;font-size:9.5px;gap:0;color:#e8d4d4}
body:has(#t-map.on) .tabbar button .ic{font-size:18px}
body:has(#t-map.on) .tabbar button.on{color:#2a0507}
}
"""

CSS += r"""
/* ===== v0.11.95: stile unico dei riquadrini ===== */
:root .ct-c.c0,:root .cb-c.c0,:root .tile.c0,:root #of-tiles .tile.c0,:root .tr.c0,:root .ct-c.c1,:root .cb-c.c1,:root .tile.c1,:root #of-tiles .tile.c1,:root .tr.c1,:root .ct-c.c2,:root .cb-c.c2,:root .tile.c2,:root #of-tiles .tile.c2,:root .tr.c2,:root .ct-c.c3,:root .cb-c.c3,:root .tile.c3,:root #of-tiles .tile.c3,:root .tr.c3,:root .ct-c.cn,:root .cb-c.cn,:root .tile.cn,:root #of-tiles .tile.cn,:root .tr.cn{border:0!important;border-radius:13px!important;box-shadow:inset 0 -3px 0 rgba(0,0,0,.14)!important;color:#14201a!important;font-family:Inter,sans-serif;transition:transform .12s,box-shadow .12s}
:root .ct-c.c0,:root .cb-c.c0,:root .tile.c0,:root #of-tiles .tile.c0,:root .tr.c0{background:linear-gradient(#54d08e,#35b572)!important}
:root .ct-c.c1,:root .cb-c.c1,:root .tile.c1,:root #of-tiles .tile.c1,:root .tr.c1{background:linear-gradient(#f7d862,#eec23c)!important}
:root .ct-c.c2,:root .cb-c.c2,:root .tile.c2,:root #of-tiles .tile.c2,:root .tr.c2{background:linear-gradient(#f7ac58,#ee8f35)!important}
:root .ct-c.c3,:root .cb-c.c3,:root .tile.c3,:root #of-tiles .tile.c3,:root .tr.c3{background:linear-gradient(#ee6f66,#dd4c43)!important}
:root .ct-c.cn,:root .cb-c.cn,:root .tile.cn,:root #of-tiles .tile.cn,:root .tr.cn{background:#d7dce1!important}
:root .ct-c.c0,:root .cb-c.c0,:root .tile.c0,:root #of-tiles .tile.c0,:root .tr.c0,:root .ct-c.c1,:root .cb-c.c1,:root .tile.c1,:root #of-tiles .tile.c1,:root .tr.c1,:root .ct-c.c2,:root .cb-c.c2,:root .tile.c2,:root #of-tiles .tile.c2,:root .tr.c2,:root .ct-c.cn,:root .cb-c.cn,:root .tile.cn,:root #of-tiles .tile.cn,:root .tr.cn,:root .ct-c.c0 *,:root .cb-c.c0 *,:root .tile.c0 *,:root #of-tiles .tile.c0 *,:root .tr.c0 *,:root .ct-c.c1 *,:root .cb-c.c1 *,:root .tile.c1 *,:root #of-tiles .tile.c1 *,:root .tr.c1 *,:root .ct-c.c2 *,:root .cb-c.c2 *,:root .tile.c2 *,:root #of-tiles .tile.c2 *,:root .tr.c2 *,:root .ct-c.cn *,:root .cb-c.cn *,:root .tile.cn *,:root #of-tiles .tile.cn *,:root .tr.cn *{color:#14201a!important}
:root .ct-c.c3,:root .cb-c.c3,:root .tile.c3,:root #of-tiles .tile.c3,:root .tr.c3,:root .ct-c.c3 *,:root .cb-c.c3 *,:root .tile.c3 *,:root #of-tiles .tile.c3 *,:root .tr.c3 *{color:#fff!important}
:root .ct-c.sel,:root .cb-c.sel,:root .tile.sel{transform:translateY(-2px) scale(1.03);box-shadow:0 0 0 3px #fff,0 0 0 5px #b3262d,0 6px 12px rgba(0,0,0,.25)!important}
"""

CSS += r"""
/* ===== v0.11.95: micro-movimento radar, carte pressione ===== */
@keyframes radDrift{0%{transform:translate(-2px,1px)}25%{transform:translate(1px,-2px)}50%{transform:translate(2px,1px)}75%{transform:translate(-1px,2px)}100%{transform:translate(-2px,1px)}}
.leaflet-rad-pane{animation:radDrift 11s ease-in-out infinite}
body.noanim .leaflet-rad-pane{animation:none}
@media (prefers-reduced-motion:reduce){.leaflet-rad-pane{animation:none}}
.prc{display:flex;gap:6px;flex-wrap:wrap;margin:8px 0}.prc button{border:1px solid #c8102e;background:#fff;color:#8a0f1c;border-radius:14px;padding:6px 11px;font-weight:700;font-size:12px}.prc button.on{background:#c8102e;color:#fff}
#pr-img{width:100%;height:auto;border-radius:12px;background:#eef1f5;min-height:120px}
"""

CSS += r"""
/* ===== v0.11.95: Livelli colorati, pannello Pressure Chart ===== */
.optd .optg{grid-template-columns:repeat(2,1fr)!important;gap:8px}
.optd .tsel{grid-template-columns:repeat(3,1fr)!important}
.optd .opt,.optd .opt-t{--c1:#6b7785;--c2:#444d58;min-height:72px;font-size:12px;hyphens:auto;-webkit-hyphens:auto;overflow-wrap:break-word;color:#eef1f5;
 background:linear-gradient(160deg,color-mix(in srgb,var(--c1) 42%,#1d2127),color-mix(in srgb,var(--c2) 42%,#15181d))!important;box-shadow:inset 0 0 0 1.5px color-mix(in srgb,var(--c1) 55%,transparent)!important}
.optd .opt:has(input:checked),.optd .opt-t.on{background:linear-gradient(160deg,var(--c1),var(--c2))!important;color:#fff!important;box-shadow:inset 0 0 0 2.5px #fff,0 4px 12px color-mix(in srgb,var(--c2) 70%,transparent)!important;text-shadow:0 1px 2px rgba(0,0,0,.35)}
.optd .opt:has(#cr){--c1:#3a9be8;--c2:#1c5cb0}.optd .opt:has(#cgn){--c1:#f59a45;--c2:#d4481f}
.optd .opt:has(#cw){--c1:#34b8b0;--c2:#16807a}.optd .opt:has(#csg){--c1:#f3b63f;--c2:#d88a10}.optd .opt:has(#cgf){--c1:#46c57c;--c2:#1f9558}
.optd .opt:has(#cpc){--c1:#dd63b5;--c2:#a02f8a}
.optd .opt:has(#ccp){--c1:#ee6a80;--c2:#c23350}.optd .opt:has(#cnp){--c1:#8f72f2;--c2:#5a3fc6}
.optd .opt:has(#cwd){--c1:#2fc0d2;--c2:#12829a}.optd .opt:has(#cisb){--c1:#6f82ec;--c2:#3e50ba}.optd .opt:has(#cas){--c1:#b36ad8;--c2:#7a36a8}
.optd .opt-t{--c1:#7588a8;--c2:#455676}
.prp{position:absolute;z-index:705;left:10px;right:10px;top:calc(122px + env(safe-area-inset-top));max-width:560px;padding:8px 10px 10px;border-radius:16px;background:rgba(14,17,23,.82);-webkit-backdrop-filter:blur(12px);backdrop-filter:blur(12px);color:#fff;box-shadow:0 10px 28px rgba(0,0,0,.5)}
.prp[hidden]{display:none}.prp-h{display:flex;align-items:center;gap:10px;margin-bottom:6px}.prp-h b{font-size:13px;flex:0 0 auto}.prp-o{flex:1;min-width:40px}
.prp-x{border:0;background:rgba(255,255,255,.18);color:#fff;border-radius:50%;width:28px;height:28px;font-size:14px;cursor:pointer}
.prp-c{display:flex;gap:6px;overflow-x:auto;padding-bottom:6px}.prp-c button{flex:0 0 auto;border:0;border-radius:12px;padding:6px 10px;font-weight:700;font-size:12px;background:rgba(255,255,255,.16);color:#fff;cursor:pointer}.prp-c button.on{background:#dd63b5}
.prp-i{width:100%;height:auto;max-height:55vh;object-fit:contain;border-radius:10px;display:block;background:#fff}
.prp-n{font-size:11px;margin-top:6px;color:#e3e7ee!important}
@media (min-width:1000px){.prp{left:auto;right:12px;top:70px;width:520px}}
"""

def _tg_tiles(h0, spread):
    """Tessere Visibilità, Brina a terra e Condizioni pista (stessa logica di tgf() nel browser)."""
    if not h0:
        return []
    vi = h0.get("vi")
    vk = None if vi is None else vi / 1000.0
    vl = 0 if vk is None else 3 if vk < 1.5 else 2 if vk < 3 else 1 if vk < 5 else 0
    T_ = h0.get("T")
    code = h0.get("ph") or ""
    ice = 0 if (T_ is None or T_ >= 3) else (2 if (T_ <= 0 and (code or (spread is not None and spread <= 2))) else 1)
    sn = any(x in code for x in ("SN", "GR", "FZ"))
    wet = bool(code) and not sn and code not in ("SKC",) and code[:2] in ("RA", "TS", "SH", "DZ", "-R", "+R", "-T", "+T", "-S", "+S") or code.startswith(("-RA", "RA", "+RA", "TSRA", "-TSRA", "SHRA", "-SHRA", "+SHRA"))
    rl = 3 if (sn or (T_ is not None and T_ <= 0 and bool(code))) else 1 if wet else 0
    rtxt = T("contaminata", "contaminated") if rl == 3 else T("bagnata", "wet") if rl == 1 else T("umida", "damp") if (spread is not None and spread <= 1.5) else T("asciutta", "dry")
    vtxt = "n/d" if vk is None else (">10" if vk >= 10 else f"{vk:.1f}")
    return [tile(T("Visibilità", "Visibility"), vtxt, "km", vl, "👁️", "", "vis"),
            tile(T("Condizioni pista (stima)", "Runway condition (est.)"), rtxt, "", rl, "🛬", "", "rwy")]


FONT_CSS = '@font-face{font-family:"Inter";font-style:normal;font-weight:400;font-display:swap;src:url(fonts/inter-latin-400-normal.woff2) format("woff2")}@font-face{font-family:"Inter";font-style:normal;font-weight:500;font-display:swap;src:url(fonts/inter-latin-500-normal.woff2) format("woff2")}@font-face{font-family:"Inter";font-style:normal;font-weight:600;font-display:swap;src:url(fonts/inter-latin-600-normal.woff2) format("woff2")}@font-face{font-family:"Inter";font-style:normal;font-weight:700;font-display:swap;src:url(fonts/inter-latin-700-normal.woff2) format("woff2")}@font-face{font-family:"Inter";font-style:normal;font-weight:800;font-display:swap;src:url(fonts/inter-latin-800-normal.woff2) format("woff2")}@font-face{font-family:"Barlow";font-style:normal;font-weight:400;font-display:swap;src:url(fonts/barlow-latin-400-normal.woff2) format("woff2")}@font-face{font-family:"Barlow";font-style:normal;font-weight:500;font-display:swap;src:url(fonts/barlow-latin-500-normal.woff2) format("woff2")}@font-face{font-family:"Barlow";font-style:normal;font-weight:600;font-display:swap;src:url(fonts/barlow-latin-600-normal.woff2) format("woff2")}@font-face{font-family:"Barlow";font-style:normal;font-weight:700;font-display:swap;src:url(fonts/barlow-latin-700-normal.woff2) format("woff2")}@font-face{font-family:"Barlow Condensed";font-style:normal;font-weight:600;font-display:swap;src:url(fonts/barlow-condensed-latin-600-normal.woff2) format("woff2")}@font-face{font-family:"Barlow Condensed";font-style:normal;font-weight:700;font-display:swap;src:url(fonts/barlow-condensed-latin-700-normal.woff2) format("woff2")}@font-face{font-family:"IBM Plex Mono";font-style:normal;font-weight:400;font-display:swap;src:url(fonts/ibm-plex-mono-latin-400-normal.woff2) format("woff2")}@font-face{font-family:"IBM Plex Mono";font-style:normal;font-weight:600;font-display:swap;src:url(fonts/ibm-plex-mono-latin-600-normal.woff2) format("woff2")}'


def render(points, metars, now, missing=(), sat=None, grid=None, apdata=None, dayh=None, lev=None, adays=None, charts=None):
    center = points[0]
    by = {(p["sector"], p["ring"]): p for p in points[1:]}
    ranked = sorted((p for p in points[1:] if p["conv"] is not None), key=lambda p: (p["conv"], p["cape"] or 0), reverse=True)
    top = ""
    if ranked and ranked[0]["conv"] >= 1:
        t = ranked[0]
        top = T(f'Ambiente più favorevole alla convezione: <b>{t["name"]} NM</b> ({LABELS[t["conv"]]}, CAPE {fmt(t["cape"])} J/kg).',
                f'Environment most favourable to convection: <b>{t["name"]} NM</b> ({LABELS_EN[t["conv"]]}, CAPE {fmt(t["cape"])} J/kg).')
    elif ranked:
        top = T("Nessun settore con ambiente convettivo significativo nelle prossime ore.", "No sector with a significant convective environment in the next hours.")
    cap_ = max((p["cape"] for p in points if p["cape"] is not None), default=None)
    capw_ = next((("LIRU" if not p.get("ring") else f'{p.get("sector")} {p.get("ring")} NM') for p in points if cap_ is not None and p["cape"] == cap_), None)
    jl_, jl_t = judge(points, spot_data(points), cap_, capw_)
    jl_w = T4(*[("Basso", "Low", "Faible", "Bajo"), ("Moderato", "Moderate", "Modéré", "Moderado"), ("Alto", "High", "Élevé", "Alto"), ("Molto alto", "Very high", "Très élevé", "Muy alto")][jl_])
    liru_ph = (T(f'<b>{center["ph"]}</b> entro le {center["ph_time"]}', f'<b>{center["ph"]}</b> by {center["ph_time"]}')
               if center["ph"] else T("nessun fenomeno", "no phenomena"))
    h0 = center["hrs"][0] if center["hrs"] else None
    _ph = center["ph"] or ""
    wx = ("ts" if "TS" in _ph else "rain" if any(x in _ph for x in ("RA", "SH", "DZ")) else
          "cloud" if h0 and (h0.get("cl") or 0) >= 70 else "sun")
    cag = center["hrs"][center["ph_i"]].get("ag") if center["ph"] and center["hrs"] else None
    if cag:
        liru_ph += T(f" · {cag[0]}/{cag[1]} modelli", f" · {cag[0]}/{cag[1]} models")
    ft = None if center["frz"] is None else round(center["frz"] * 3.281, -2)
    cl = cloud_layers(h0, center["ph"], center["cape"]) if h0 else [("SKC", 0)]
    pc = lambda v: "n/d" if v is None else f"{v:.0f}%"
    csub = (T(f"bassa {pc(h0.get('cl'))} · media {pc(h0.get('cm'))} · alta {pc(h0.get('ch'))}",
              f"low {pc(h0.get('cl'))} · mid {pc(h0.get('cm'))} · high {pc(h0.get('ch'))}") if h0 else "")
    risks = flight_risks(points, lev, now)
    il, ir_ = risks["ice"]
    tl_, tr_ = risks["turb"]
    cb_l = risks["carb"][0]
    carb_html = f' · {T("Carburatore", "Carb")}: {T(*CARB[cb_l])}' if cb_l else ""
    risk_sub = lambda lv, why, extra="": (f'{T(RISK_IT[lv], RISK_EN[lv]) if lv is not None else "n/d"}<br><span class="rs">{why}{extra}</span>')
    t0, td0 = (h0["T"], h0["Td"]) if h0 else (None, None)
    spread = None if t0 is None or td0 is None else t0 - td0
    sp_lvl = None if spread is None else 3 if spread <= 1 else 2 if spread <= 2 else 1 if spread <= 4 else 0
    temp_sub = T("n/d", "n/a") if spread is None else T(f"Spread {spread:.0f}° · base nubi ~{max(0, round(spread * 400, -2)):.0f} ft (stima)",
                                                         f"Spread {spread:.0f}° · cloud base ~{max(0, round(spread * 400, -2)):.0f} ft (est.)")
    cb_lv, cb_info = risks["carb"]
    carb_sub = (T(CARB[cb_lv][0], CARB[cb_lv][1]) if cb_lv else T("assente", "none")) + "<br><span class='rs'>" + (
        T(f"T {cb_info[0]:.0f}° / Td {cb_info[1]:.0f}° · UR ~{cb_info[2]:.0f}% · {cb_info[3]}", f"T {cb_info[0]:.0f}° / Td {cb_info[1]:.0f}° · RH ~{cb_info[2]:.0f}% · {cb_info[3]}") if cb_info
        else T("Condizioni non favorevoli alla formazione", "Conditions not favourable to formation")) + "</span>"
    ph_lvl = pheno_cls(center["ph"]) if center["ph"] else 0
    ph_sub = (T(f'entro le {center["ph_time"]}', f'by {center["ph_time"]}') if center["ph"] else T("nessun fenomeno previsto", "no phenomenon forecast"))
    _hh = (lambda h: int(h["t"][11:13]) if h and h.get("t") else None)
    pfg_ = p_fog(t0, td0, h0["ws"] if h0 else None, h0.get("vi") if h0 else None, _hh(h0), center["ph"]) if h0 else None
    _pf = [(p_fog(h["T"], h["Td"], h["ws"], h.get("vi"), _hh(h), h["ph"]), h["t"][11:13]) for h in center["hrs"][:HORIZON_H] if h["T"] is not None and h["Td"] is not None]
    _pfm = max(_pf, key=lambda x: x[0]) if _pf else None
    pfg_sub = (T(f"Spread {spread:.0f}° · vento {fmt(h0['ws'])} kt", f"Spread {spread:.0f}° · wind {fmt(h0['ws'])} kt") if (spread is not None and h0) else T("n/d", "n/a")) + (
        f"<br><span class='rs'>{T('massimo', 'maximum')} {_pfm[0]}% {T('alle', 'at')} {_pfm[1]}Z</span>" if _pfm and _pfm[0] != pfg_ else "")
    pic_ = p_ice(t0, td0, h0["ws"] if h0 else None, center["ph"], None)
    pic_sub = (T("in volo (quota, 0–5000 ft)", "in flight (aloft, 0–5000 ft)") if pic_[1] == "flight" else T("a terra: brina o precipitazioni che gelano", "on ground: frost or freezing precipitation")) + "<br><span class='rs'>" + T("Stima indicativa dal modello", "Indicative model estimate") + "</span>"
    tiles = "".join([
        tile(T("Fenomeno", "Phenomenon"), center["ph"] or "NIL", "", ph_lvl, "🌧️", ph_sub, "code"),
        tile(T("CAPE", "CAPE"), fmt(center["cape"]), "J/kg", lvl3(center["cape"], 300, 1000, 2000), "⚡", "", "cape"),
        tile(T("Vento", "Wind"), fmt(center["wind"]), "kt", lvl3(center["wind"], 15, 25, 35), "💨", "", "wind"),
        tile(T("Raffiche", "Gusts"), fmt(center["gust"]), "kt", center["windlvl"], "🌬️", "", "gust"),
        tile(T("Zero termico", "Freezing level"), fmt(ft), "ft", None if ft is None else 3 if ft <= 3000 else 2 if ft <= 6000 else 1 if ft <= 9000 else 0, "❄️", "", "frz"),
        tile(T("Nubi (stima)", "Clouds (est.)"), " · ".join(t for t, _ in cl), "", max(({"CB": 3, "TCU": 2, "CU": 1, "NS": 1}.get(t, 0) for t, _ in cl), default=0), "☁️", csub, "clouds"),
        tile(T("Ghiaccio (stima)", "Icing (est.)"), RISK[il] if il is not None else "n/d", "", il, "🧊", risk_sub(il, ir_), "ice"),
        tile(T("Turbolenza (stima)", "Turbulence (est.)"), RISK[tl_], "", tl_, "🌀", risk_sub(tl_, tr_), "turb"),
        tile(T("Temp / Dew point", "Temp / Dew point"), f"{fmt(t0)}° / {fmt(td0)}°", "", sp_lvl, "🌡️", temp_sub, "temp"),
        tile(T("Ghiaccio carburatore", "Carb ice"), RISK[cb_lv], "", cb_lv, "⚙️", carb_sub, "carb"),
        tile(T("Prob. ghiaccio velivolo", "Aircraft icing prob."), "n/d" if pic_[0] is None else f"{pic_[0]}%", "", p_lvl(pic_[0]), "🧊", pic_sub, "icep"),
        tile(T("Prob. nebbia", "Fog prob."), "n/d" if pfg_ is None else f"{pfg_}%", "", p_lvl(pfg_), "🌫️", pfg_sub, "fogp"),
        *_tg_tiles(h0, spread)])
    order = sorted(SECTORS, key=lambda sc: (-max(RANK.get(_worst(by[(sc, 25)], by[(sc, 50)], i), 0) for i in range(len(by[(sc, 25)]["hrs"]))), list(SECTORS).index(sc)))
    cards = "".join(sector_card(sc, by, now) for sc in order) + zone_cards()
    age_js = ('<div id="age" class="mut"></div><script>(function(){var t=EPOCH*1000;function u(){'
              'var m=Math.round((Date.now()-t)/60000),e=document.getElementById("age"),en=window.LANG!=="it",rf=document.getElementById("rf");if(rf)rf.classList.toggle("hot",m>15);'
              'var L=window.LANG;if(m>15){e.className="stale";e.textContent=L==="fr"?"Données de "+m+" min (anciennes)":L==="es"?"Datos de hace "+m+" min (antiguos)":en?"Data "+m+" min old":"Dati vecchi di "+m+" min";}'
              'else{e.className="mut";e.textContent=L==="fr"?"Données d\'il y a "+m+" min":L==="es"?"Datos de hace "+m+" min":en?"Data "+m+" min ago":"Dati di "+m+" min fa";}}'
              'u();setInterval(u,20000);window.__age=u;})();</script>').replace("EPOCH", str(int(now.timestamp())))
    pe = point_metrics(center) or {}
    pe.update({"turb": tl_, "ice": il, "frz": ft})
    best_id = max(MM["weights"], key=MM["weights"].get) if MM.get("weights") else MODEL
    try:
        swl = cached("swll", 10, fetch_swll, now) or []
    except Exception as e:  # noqa: BLE001
        print("SWLL non disponibile:", e)
        swl = []
    sgs, sts, ars, ats = [], None, [], None
    try:
        sgs, sts = sigmets_state(now)
        ars, ats = _state("airmet.json", fetch_airmets, now)
    except Exception as e:  # noqa: BLE001
        print("SIGMET:", str(e)[:100])
    sg_ov = [{"k": k_, "id": str(x_.get("id")).split("-")[0], "hz": str(x_.get("hz") or ""), "q": x_.get("q") or "", "f": x_.get("f"), "to": x_.get("to"), "co": x_.get("co") or [],
              "l": _lvl(x_.get("raw") or ""), "raw": (x_.get("raw") or "")[:600]} for k_, lst_ in (("SIGMET", sgs), ("AIRMET", ars)) for x_ in lst_ if len(x_.get("co") or []) >= 3]
    extra = {"br": {"liru": pe, "area": area_metrics([center] + [by[(s_, 25)] for s_ in SECTORS]), "all": area_metrics(points),
                    "best": best_id, "bestName": MODEL_NAMES.get(best_id, best_id)},
             "tr": trend_map(MM.get("trend"), points), "cons": cons_data(points),
             "bp": [{"lat": p["lat"], "lon": p["lon"], "s": p.get("sector"), "r": p.get("ring")} for p in points],
             "sg": sg_ov, "gf": gafor_map(now), "rw": RUNWAYS, "swl": swl, "cpt": cons_points_data(), "spot": spot_data(points), "nwp": [{"id": i_, "n": n_, "lat": la_, "lon": lo_} for i_, n_, la_, lo_ in NAV_POINTS]}
    map_card = MAP_HTML.replace("__DATA__", json.dumps(map_data(points, sat, grid, apdata, extra))).replace("__APOPT__", AP_OPTS)
    mm = {k: v for k, v in metars if v.startswith(("METAR", "SPECI"))}
    ap = apdata or {}
    liru_m = mm.get("LIRU") or (metar_text("LIRU", h0, center["ph"], now) if h0 else "")
    ref = now.strftime("%Y-%m-%dT%H:%M")
    d0 = (now + dt.timedelta(days=1)).strftime("%Y-%m-%dT00:00")
    d1 = (now + dt.timedelta(days=2)).strftime("%Y-%m-%dT00:00")
    h_today, h_tom = (day_hrs(dayh, ref, d0), day_hrs(dayh, d0, d1)) if dayh else ([], [])
    pz = lambda hh: {"hrs": hh}
    taf_today = _taf("LIRU", pz(h_today), pz(h_today), now, True) if h_today else (_taf("LIRU", center, center, now) if h0 else "")
    taf_tom = _taf("LIRU", pz(h_tom), pz(h_tom), now, True) if h_tom else ""
    tom = now + dt.timedelta(days=1)
    _hall = (h_today + h_tom) if (h_today or h_tom) else center["hrs"]
    rwblk = rw_html(mm.get("LIRU", ""), h_today + h_tom, now)
    cm_card = ('<div class="card" id="cm-card"><h2 id="cm-h">' + T4("Circuiti · radar e pista in uso", "Circuits · radar and runway in use", "Circuits · radar et piste en service", "Circuitos · radar y pista en uso")
               + '</h2><div class="cm-wrap"><div id="cm-map"></div><button type="button" id="cm-3d" class="cm3d">3D</button><button type="button" id="cm-sky" class="cm3d">☁ ' + T4("Cielo", "Sky", "Ciel", "Cielo") + '</button><canvas id="aw-sky"></canvas><div id="aw-skyc"><button type="button" data-s="l">◀</button><button type="button" data-s="rw">🛬 ' + T4("Pista", "Runway", "Piste", "Pista") + '</button><button type="button" data-s="sun">☀</button><button type="button" data-s="r">▶</button><button type="button" data-s="pp">⏯</button><button type="button" data-s="fly" class="on">✈ ' + T4("Volo", "Fly", "Vol", "Vuelo") + '</button></div><div id="aw-pill"></div></div><div class="cm-use" id="cm-use"></div><div class="cm-use" id="sk-info"></div><div class="s" id="cm-note">'
               + T4("Circuiti indicativi ~1000 ft AGL, non carta ufficiale. La pista in uso è quella con il miglior vento in prua.", "Indicative circuits ~1000 ft AGL, not an official chart. The runway in use is the one with the best headwind.", "Circuits indicatifs ~1000 ft AGL, pas une carte officielle. La piste en service est celle avec le meilleur vent de face.", "Circuitos indicativos ~1000 ft AGL, no es una carta oficial. La pista en uso es la de mejor viento en cara.") + '</div></div>')
    sigblk = ""
    try:
        sigblk = "<h3>" + T4("SIGMET FIR Roma (LIRR)", "SIGMET Rome FIR (LIRR)", "SIGMET FIR de Rome (LIRR)", "SIGMET FIR de Roma (LIRR)") + "</h3>" + sigmet_html(sgs, sts, now)
        sigblk += "<h3>" + T4("AIRMET FIR Roma (LIRR)", "AIRMET Rome FIR (LIRR)", "AIRMET FIR de Rome (LIRR)", "AIRMET FIR de Roma (LIRR)") + "</h3>" + sigmet_html(ars, ats, now, "AIRMET")
    except Exception as e:  # noqa: BLE001
        print("SIGMET:", str(e)[:100])
    office = office_html(points, center, _hall, MM.get("trend"), now, risks, ft, charts, False, sigblk, swll_html(swl, now), [(sc_, sector_card(sc_, by, now, True)) for sc_ in order])
    off_taf = ap.get("LIRU", {}).get("taf", "")
    liru_tafs = ([("TAF", off_taf, True)] if off_taf else []) + [(T("TAF oggi", "TAF today"), taf_today, False), (T(f"TAF domani {tom:%d/%m}", f"TAF tomorrow {tom:%d/%m}"), taf_tom, False)]
    liru_note = "" if off_taf else ('<div class="s tip">' + T("LIRU pubblica il TAF solo in alcune fasce orarie e non sempre: se quello ufficiale manca, al momento non ce n'è uno valido.",
                                                              "LIRU issues a TAF only at some times and not always: if the official one is missing, there is no valid one at the moment.") + "</div>")
    stations = (f'<div class="stw" data-ap="LIRU">' + station_card("LIRU", liru_m, "LIRU" in mm, liru_tafs, liru_note) + "</div>")
    chip_data = [("LIRU", "LIRU" in mm, bool(off_taf))]
    for k_ in sorted(AIRPORT_MENU):
        a_ = ap.get(k_, {})
        om_, ot_ = a_.get("metar") or mm.get(k_, ""), a_.get("taf", "")
        hd = (adays or {}).get(k_)
        ht, hm = (day_hrs(hd, ref, d0), day_hrs(hd, d0, d1)) if hd else ([], [])
        metar_show = om_ or (metar_text(k_, ht[0], ht[0]["ph"], now) if ht else "")
        if ot_:
            tafs = [("TAF", ot_, True)]
        else:
            tafs = ([(T("TAF oggi", "TAF today"), _taf(k_, pz(ht), pz(ht), now, True), False)] if ht else []) \
                + ([(T(f"TAF domani {tom:%d/%m}", f"TAF tomorrow {tom:%d/%m}"), _taf(k_, pz(hm), pz(hm), now, True), False)] if hm else []) or [("TAF", "", True)]
        stations += f'<div class="stw" data-ap="{k_}" hidden>' + station_card(k_, metar_show, bool(om_), tafs) + "</div>"
        chip_data.append((k_, bool(om_), bool(ot_)))
    ap_chips = "".join(f'<button class="chip{" on" if k_ == "LIRU" else ""}" data-ap="{k_}"><b>{k_}</b><small>M {"●" if m_ else "○"} · T {"●" if t_ else "○"}</small></button>'
                       for k_, m_, t_ in chip_data)
    chip_key = T("● ufficiale · ○ non disponibile: al suo posto compare quello fittizio generato dal modello. M = METAR, T = TAF.",
                 "● official · ○ not available: a model-generated fictitious one is shown instead. M = METAR, T = TAF.")
    legend = T("Severità crescente: -RA, -DZ, RA, DZ, +RA, -SHRA, SHRA, +SHRA, -TSRA, TSRA, +TSRA, TSGR (neve: -SN, SN, +SN, SHSN). "
               "La freccia indica la direzione di spostamento (vento a 700 hPa). «Su LIRU» è l'ora stimata di arrivo in linea retta (±30'). "
               "Le tipologie di nubi, il ghiaccio e la turbolenza sono stimati dal modello. Un METAR o un TAF «fittizio» è generato dal modello: non è ufficiale.",
               "Increasing severity: -RA, -DZ, RA, DZ, +RA, -SHRA, SHRA, +SHRA, -TSRA, TSRA, +TSRA, TSGR (snow: -SN, SN, +SN, SHSN). "
               "The arrow shows the direction of movement (700 hPa wind). “At LIRU” is the estimated straight-line arrival time (±30'). "
               "Cloud types, icing and turbulence are estimated by the model. A “fictitious” METAR or TAF is generated by the model: it is not official.")
    credits = T("Radar: RainViewer. Nuvole: dati Meteosat EUMETSAT modificati (GeoColour: EUMETSAT e NASA). Modello: DWD ICON-EU tramite Open-Meteo. METAR e TAF: aviationweather.gov. Sfondo: Natural Earth, Esri (satellite), © OpenStreetMap © CARTO. Spazi aerei (se attivi): OpenAIP, uso non commerciale.",
                "Radar: RainViewer. Clouds: modified Meteosat EUMETSAT data (GeoColour: EUMETSAT and NASA). Model: DWD ICON-EU via Open-Meteo. METAR and TAF: aviationweather.gov. Background: Natural Earth, Esri (satellite), © OpenStreetMap © CARTO. Airspaces (if enabled): OpenAIP, non-commercial use.")
    status = (T(f"Pagina generata alle {now:%H:%M}Z del {now:%d/%m}. Se i dati restano vecchi, controlla che l'ultimo calcolo (aggiorna-cruscotto) sia riuscito e recente.",
                f"Page generated at {now:%H:%M}Z on {now:%d/%m}. If the data stays old, check that the latest run (aggiorna-cruscotto) succeeded and is recent."))
    foot = footer_html()
    office = office.replace("@@MTAF@@", '<div class="s">' + chip_key + '</div><div class="chips2">' + ap_chips + '</div>' + stations)
    foot_s = footer_html(True)
    of_extra = '<div id="spot-src" hidden>' + _SPOT_BLK + '</div><div id="bh-sel"></div>'
    of_right = ""
    bul_sec = '<section id="t-bul" class="tab"><div id="of-wrap"><div id="of-spot"></div>' + office + '</div>' + foot_s + '</section>'
    panel_js = PANEL_JS.replace("__INFO__", json.dumps(info_dict(), ensure_ascii=False))
    tabs = [("map", "🗺️", "Radar", "Radar"), ("office", "🧭", "Briefing", "Briefing"), ("bul", "📰", "Meteo Chart", "Meteo Chart"), ("util", "🧰", "Utility", "Utility"), ("res", "📚", "Risorse", "Resources"), ("info", "ℹ️", "Info", "Info")]
    on = ' class="on"'
    SUBS = [("office", "📋", "Meteo", "Weather"), ("risk", "⚠️", "Rischio", "Risk"), ("radar", "📡", "Radar", "Radar")]
    def subbar(cur):
        return '<div class="subbar">' + "".join(f'<button data-go="{k}"{on if k == cur else ""}><span class="ic">{ic}</span>{T(a, b)}</button>' for k, ic, a, b in SUBS) + '</div>'
    nav = "".join(f'<button data-t="{k}"{on if k == "map" else ""}><span class="ic">{ic}</span>{T(a, b)}</button>' for k, ic, a, b in tabs)
    return f"""<!doctype html><html lang="it"><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'self'; script-src 'self' 'unsafe-inline' https://cdnjs.cloudflare.com; style-src 'self' 'unsafe-inline' https://cdnjs.cloudflare.com; font-src 'self' data:; img-src 'self' data: blob: https:; connect-src 'self' https://api.open-meteo.com https://api.rainviewer.com https://tilecache.rainviewer.com https://server.arcgisonline.com https://s3.amazonaws.com; worker-src 'self' blob:; object-src 'none'; base-uri 'none'; form-action 'none'">
<meta name="referrer" content="no-referrer">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>Briefing meteo LIRU</title><link rel="icon" type="image/png" href="favicon.png"><link rel="apple-touch-icon" href="icon-180.png"><link rel="manifest" href="manifest.webmanifest"><meta name="apple-mobile-web-app-title" content="Meteo LIRU"><meta name="application-name" content="Meteo LIRU"><meta name="apple-mobile-web-app-capable" content="yes"><meta name="apple-mobile-web-app-status-bar-style" content="black-translucent"><meta name="mobile-web-app-capable" content="yes"><meta name="theme-color" content="#b00d26"><style>{FONT_CSS}</style><style>{CSS}</style></head><body data-wx="{wx}">
{GUARD_JS}{OMC_JS}{LANG_JS}{THEME_JS}
{gate_html()}{tour_html()}
<header class="appbar"><div class="ttl"><span class="sweep"></span><div><h1>Briefing meteo LIRU</h1><div class="mut sub">100 NM · {MODEL} · {now:%H:%M}Z · v0.11.95 alpha</div><div class="mut sub" id="eph-top"></div><div class="sub hnote">⚠ {T4("Solo indicativo · decide l'istruttore","Indicative only · instructor decides","Indicatif · décide l'instructeur","Indicativo · decide el instructor")}</div></div></div>
<div class="rt">{age_js}<button id="rf" class="rf" aria-label="Aggiorna / Refresh" title="Aggiorna / Refresh">⟳</button><button id="thm" class="rf" type="button" aria-label="Schermo / Screen" title="Schermo / Screen">◐</button><div class="lang"><button data-l="it">IT</button><button data-l="en">EN</button><button data-l="fr">FR</button><button data-l="es">ES</button></div></div></header><button type="button" id="mnb" aria-label="Menu" title="Menu">☰</button>
{banner_html(points, now)}
<main>
<section id="t-map" class="tab on"><div class="fsn">⚠ {T4("Solo indicativo · decide l'istruttore","Indicative only · instructor decides","Indicatif · décide l'instructeur","Indicativo · decide el instructor")}</div>{map_card}<div id="dock" class="dock"><button type="button" class="dk-h" id="dk-h"><span class="dk-j c{jl_}">{jl_w}</span><span class="dk-w">{jl_t}</span><span class="dk-a" id="dk-a">LIRU</span><span class="dk-r">▲</span></button><div class="dk-b" id="dk-b"><div class="dk-p" id="dk-pm"><div class="card" id="aptop"><div class="s" id="aptiles-s" hidden>{liru_ph} · {T("Regime", "Regime")}: {regime(points)}<br>{top}</div><div id="aptiles-m">{missing_note(missing)}</div></div>
<div class="card" id="aptiles"><h2 id="aptl">LIRU</h2><div class="tiles" id="aptiles-b">{tiles}</div>
<div class="s tip">{T("Tocca una tessera per capire cosa significa e vedere la prospettiva oraria.", "Tap a tile to see what it means and its hourly outlook.")}</div></div>{eph_card()}

<div class="card" id="notam-card" hidden><h2>NOTAM · <span id="nt-ap">LIRU</span></h2><div id="nt-b"></div><div class="s">{T("Indicativi, da servizio esterno: fa fede solo il NOTAM ufficiale.", "Indicative, from an external service: only the official NOTAM is authoritative.")}</div></div>
<div class="mut hint">{T("Tocca un settore sulla mappa per METAR/TAF fittizi e immagine prevista.", "Tap a sector on the map for fictitious METAR/TAF and the forecast image.")}</div>{foot}</div><div class="dk-p" id="dk-ps" hidden><button type="button" class="dk-back" id="dk-back">← {T("Indietro", "Back")}</button>{zone_table_card()}{cards}</div></div></div></section>
<section id="t-office" class="tab">{subbar("office")}<div class="brtop">{briefing_html(of_extra + cm_card, of_right)}</div><div id="rw-wrap" hidden>{rwblk}</div>{foot_s}</section>
{bul_sec}

<section id="t-aw" class="tab"><div class="card" id="aw-head"><div class="aw-top"><button type="button" id="aw-back" class="awb">← Radar</button><h2 id="aw-h">{T4("Ufficio meteo", "Weather office", "Bureau météo", "Oficina meteorológica")}</h2></div><div class="s" id="aw-sub"></div></div>
<div class="card" id="aw-met"></div>
<div class="card" id="aw-rk"><h3>{T4("Rischio VFR · prossime ore", "VFR risk · next hours", "Risque VFR · prochaines heures", "Riesgo VFR · próximas horas")}</h3><div id="aw-strip"></div></div>
<div class="card" id="aw-sc"><h3>{T4("Vista visiva: settori, circuiti, 3D e cielo", "Visual view: sectors, circuits, 3D and sky", "Vue visuelle : secteurs, circuits, 3D et ciel", "Vista visual: sectores, circuitos, 3D y cielo")}</h3><div class="aw-modes"><button type="button" data-m="sec" class="on">{T4("Settori", "Sectors", "Secteurs", "Sectores")}</button><button type="button" data-m="cir">{T4("Circuiti", "Circuits", "Circuits", "Circuitos")}</button><button type="button" data-m="d3">3D</button><button type="button" data-m="sky">{T4("Cielo simulato", "Simulated sky", "Ciel simulé", "Cielo simulado")}</button></div><div class="aw-hrs" id="aw-hrs"></div><div class="aw-secs" id="aw-secs"></div><div class="s" id="aw-sd"></div><div class="cm-wrap"><div id="aw-map"></div><div id="aw-3d"></div><canvas id="aw2-sky"></canvas><div id="aw-z"><button type="button" data-z="s">{T4("Settori", "Sectors", "Secteurs", "Sectores")}</button><button type="button" data-z="c">{T4("Circuiti", "Circuits", "Circuits", "Circuitos")}</button></div><div id="aw2-skyc"><button type="button" data-s="l">◀</button><button type="button" data-s="rw">🛬 {T4("Pista", "Runway", "Piste", "Pista")}</button><button type="button" data-s="sun">☀</button><button type="button" data-s="r">▶</button></div><button type="button" id="aw-rb" class="on">📡 Radar</button><div id="aw2-pill"></div></div><div class="cm-use" id="aw-use"></div><div class="s">{T4("Settori e circuiti indicativi, non carta ufficiale. Stima del modello: decide l'istruttore.", "Indicative sectors and circuits, not an official chart. Model estimate: the instructor decides.", "Secteurs et circuits indicatifs, pas une carte officielle. Estimation du modèle : l'instructeur décide.", "Sectores y circuitos indicativos, no es una carta oficial. Estimación del modelo: decide el instructor.")}</div></div>{foot_s}</section>
<section id="t-risk" class="tab">{subbar("risk")}{risk_html()}{foot_s}</section>
<section id="t-util" class="tab">{util_html()}{foot_s}</section>
<section id="t-res" class="tab">{res_html()}{foot_s}</section>
<section id="t-info" class="tab"><div class="card"><button type="button" id="tour-re" class="rreset">🧭 {T4("Rivedi la guida", "Replay the guide", "Revoir le guide", "Ver la guía otra vez")}</button></div><div class="card" id="privacy"><h2>🔒 {T4("Privacy", "Privacy", "Confidentialité", "Privacidad")}</h2><div class="s">{T4("Questo sito non ha account, cookie, statistiche e non usa la tua posizione. Sul telefono salva solo le tue preferenze (lingua, tema, mappa, ultima scheda). Per mostrarti meteo, radar e mappe il tuo browser contatta direttamente i servizi indicati nei crediti (Open-Meteo, RainViewer, Esri, EUMETSAT, NOAA Aviation Weather, Met Office): possono vedere il tuo indirizzo IP, come per qualsiasi sito.", "This site has no accounts, cookies or statistics and does not use your location. It only saves your preferences on your phone (language, theme, map, last tab). To show weather, radar and maps your browser contacts the services listed in the credits directly (Open-Meteo, RainViewer, Esri, EUMETSAT, NOAA Aviation Weather, Met Office): they can see your IP address, as with any website.", "Ce site n'a ni compte, ni cookie, ni statistiques et n'utilise pas votre position. Il enregistre seulement vos préférences sur le téléphone (langue, thème, carte, dernier onglet). Pour afficher météo, radar et cartes, votre navigateur contacte directement les services cités dans les crédits (Open-Meteo, RainViewer, Esri, EUMETSAT, NOAA Aviation Weather, Met Office) : ils peuvent voir votre adresse IP, comme tout site.", "Este sitio no tiene cuentas, cookies ni estadísticas y no usa tu ubicación. Solo guarda tus preferencias en el teléfono (idioma, tema, mapa, última pestaña). Para mostrar tiempo, radar y mapas tu navegador contacta directamente con los servicios citados en los créditos (Open-Meteo, RainViewer, Esri, EUMETSAT, NOAA Aviation Weather, Met Office): pueden ver tu dirección IP, como en cualquier sitio.")}</div></div>{PAL_HTML}{models_card()}<div class="card"><h2>{T4("Come funziona il modello", "How the model works", "Comment fonctionne le modèle", "Cómo funciona el modelo")}</h2><div class="s">{T4("Le tessere sono calcolate dal modello meteorologico indicato nell'intestazione (ICON-2I, Italia, 2 km) per l'ora scelta. Ghiaccio, turbolenza e carburatore sono stime semplificate. Il regime (convettivo o no) deriva dal CAPE: sopra 500 J/kg convettivo, 200–500 convezione debole, sotto poco convettivo (contano vento e forzanti dinamiche come fronti e rilievi).", "Tiles are computed by the weather model shown in the header (ICON-2I, Italy, 2 km) for the chosen hour. Icing, turbulence and carburettor ice are simplified estimates. The regime (convective or not) comes from CAPE: above 500 J/kg convective, 200–500 weak convection, below weakly convective (wind and dynamic forcing such as fronts and terrain matter most).", "Les tuiles sont calculées par le modèle indiqué dans l'en-tête (ICON-2I, Italie, 2 km) pour l'heure choisie. Givrage, turbulence et givrage carburateur sont des estimations simplifiées. Le régime (convectif ou non) dépend du CAPE : au-dessus de 500 J/kg convectif, 200–500 convection faible, en dessous peu convectif.", "Las teselas las calcula el modelo indicado en la cabecera (ICON-2I, Italia, 2 km) para la hora elegida. Hielo, turbulencia y hielo de carburador son estimaciones simplificadas. El régimen (convectivo o no) depende del CAPE: más de 500 J/kg convectivo, 200–500 convección débil, menos poco convectivo.")}</div>
<h2>{T4("Colori delle celle orarie", "Colours of the hourly cells", "Couleurs des cases horaires", "Colores de las celdas horarias")}</h2><div class="s">{T4("Colore = rischio dell'ora: verde nessun problema (OK), giallo moderato, arancio alto, rosso molto alto. Nel riquadro c'è il fattore peggiore (es. TSRA = temporale, Nubi 1500 = base nubi stimata in ft, Raff. 30 = raffiche in kt). Tocca un riquadro per vedere le tessere meteo di quel punto e di quell'ora.", "Colour = hourly risk: green no issue (OK), yellow moderate, orange high, red very high. The box shows the worst factor (e.g. TSRA = thunderstorm, Cloud 1500 = estimated cloud base in ft, Gust 30 = gusts in kt). Tap a box to see the weather tiles for that point and hour.", "Couleur = risque de l'heure : vert aucun problème (OK), jaune modéré, orange élevé, rouge très élevé. La case indique le facteur le plus défavorable (ex. TSRA = orage, Nubi 1500 = base des nuages estimée en ft, Raff. 30 = rafales en kt). Touchez une case pour voir les tuiles météo de ce point et de cette heure.", "Color = riesgo de la hora: verde sin problema (OK), amarillo moderado, naranja alto, rojo muy alto. La casilla muestra el factor peor (p. ej. TSRA = tormenta, Nubi 1500 = base de nubes estimada en ft, Raff. 30 = rachas en kt). Toque una casilla para ver las teselas meteo de ese punto y de esa hora.")}</div>
<h2>{T4("Radar e mappa", "Radar and map", "Radar et carte", "Radar y mapa")}</h2><div class="s">{T4("La prospettiva radar a 0–60 minuti vale solo per l'ora attuale («Adesso»). La mappa di base può essere satellite, cartina VFR Roma (ENAV ENR 6.3, non aggiornata in tempo reale: per la navigazione usare sempre la carta ufficiale vigente) o semplice. Lo schermo può essere automatico, notte o giorno con il pulsante ◐ in alto. I settori sulla mappa coprono 100 NM e sono divisi in tre fasce da attivare in Livelli: Touch And Go (0–12 NM), Consolidation (12–25 NM) e Navigation (25–100 NM); ognuna ha 8 direzioni e il suo rischio ora per ora, stimato dalla griglia del modello (celle di circa 8 NM). In alto scegli il tipo di training (Touch And Go, Consolidation, Navigation): la mappa si centra su Urbe e accende i settori e i punti corrispondenti; «Apri nel Briefing» porta alla scheda Briefing con il training già scelto. Se in Livelli attivi i punti Consolidation o Navigazione, i settori si spengono e il vento (se acceso) si estende a tutta l'Italia. Da Livelli puoi anche nascondere spazi aerei e Genesi Fenomeni (con Intensità, Permanenza e direzione di spostamento) e accendere il vento a 10 m, che segue l'orario scelto con il cursore.", "The 0–60 minute radar outlook only applies to the current time (“Now”). The base map can be satellite, the Roma VFR chart (ENAV ENR 6.3, not updated in real time: always use the current official chart for navigation) or simple. The screen can be automatic, night or day with the ◐ button at the top. The map sectors cover 100 NM and are split into three bands you can switch on in Layers: Touch And Go (0–12 NM), Consolidation (12–25 NM) and Navigation (25–100 NM); each has 8 directions and its own hour-by-hour risk, estimated from the model grid (cells of about 8 NM). At the top choose the training type (Touch And Go, Consolidation, Navigation): the map centres on Urbe and lights up the matching sectors and points; “Open in Briefing” takes you to the Briefing tab with the training already chosen. If you switch on the Consolidation or Navigation points in Layers, the sectors switch off and the wind (if on) extends over all of Italy. In Layers you can also hide airspaces and Phenomena genesis (with Intensity, Persistence and movement direction) and turn on the 10 m wind, which follows the time chosen with the slider.", "La perspective radar à 0–60 minutes ne vaut que pour l'heure actuelle (« Maintenant »). Le fond de carte peut être satellite, la carte VFR Roma (ENAV ENR 6.3, non mise à jour en temps réel : utiliser toujours la carte officielle en vigueur) ou simple. L'écran peut être automatique, nuit ou jour avec le bouton ◐ en haut. Les secteurs de la carte couvrent 100 NM en trois bandes à activer dans Couches : Touch And Go (0–12 NM), Consolidation (12–25 NM) et Navigation (25–100 NM) ; chacune a 8 directions et son risque heure par heure, estimé à partir de la grille du modèle (cellules d'environ 8 NM). En haut, choisissez le type d'entraînement (Touch And Go, Consolidation, Navigation) : la carte se centre sur Urbe et allume les secteurs et les points correspondants ; « Ouvrir dans le Briefing » mène à l'onglet Briefing avec l'entraînement déjà choisi. Si vous activez les points Consolidation ou Navigation dans Couches, les secteurs s'éteignent et le vent (s'il est activé) s'étend à toute l'Italie. Dans Couches, vous pouvez aussi masquer les espaces aériens et la Genèse des phénomènes (avec Intensité, Persistance et direction de déplacement) et activer le vent à 10 m, qui suit l'heure choisie avec le curseur.", "La perspectiva radar a 0–60 minutos solo vale para la hora actual («Ahora»). El mapa base puede ser satélite, la carta VFR Roma (ENAV ENR 6.3, no actualizada en tiempo real: usar siempre la carta oficial vigente) o simple. La pantalla puede ser automática, noche o día con el botón ◐ arriba. Los sectores del mapa cubren 100 NM en tres bandas que se activan en Capas: Touch And Go (0–12 NM), Consolidation (12–25 NM) y Navigation (25–100 NM); cada una tiene 8 direcciones y su riesgo hora a hora, estimado con la rejilla del modelo (celdas de unos 8 NM). Arriba elija el tipo de entrenamiento (Touch And Go, Consolidation, Navigation): el mapa se centra en Urbe y enciende los sectores y puntos correspondientes; «Abrir en el Briefing» lleva a la pestaña Briefing con el entrenamiento ya elegido. Si activa en Capas los puntos Consolidation o Navigation, los sectores se apagan y el viento (si está activo) se extiende por toda Italia. En Capas también puede ocultar espacios aéreos y la Génesis de fenómenos (con Intensidad, Persistencia y dirección de movimiento) y activar el viento a 10 m, que sigue la hora elegida con el cursor.")}</div></div>{tutorial_html()}<div class="card"><h2>{T4("Come si leggono i valori", "How values are shown", "Comment lire les valeurs", "Cómo se leen los valores")}</h2><div class="s">
<p>{T4("<b>Colori:</b> verde = rischio basso, giallo = moderato, arancio = alto, rosso = molto alto. Sono stime automatiche del modello: la decisione finale resta dell'istruttore.", "<b>Colours:</b> green = low risk, yellow = moderate, orange = high, red = very high. They are automatic model estimates: the final decision rests with the instructor.", "<b>Couleurs :</b> vert = risque faible, jaune = modéré, orange = élevé, rouge = très élevé. Ce sont des estimations automatiques du modèle : la décision finale revient à l'instructeur.", "<b>Colores:</b> verde = riesgo bajo, amarillo = moderado, naranja = alto, rojo = muy alto. Son estimaciones automáticas del modelo: la decisión final corresponde al instructor.")}</p>
<p>{T4("<b>Orario e ore migliori:</b> sono considerate solo le ore di luce, tra alba e tramonto di LIRU (orari Z). Ogni casella è un'ora: toccala per aprire il briefing a quell'orario.", "<b>Time and best hours:</b> only daylight hours between sunrise and sunset at LIRU (Z) are considered. Each box is one hour: tap it to open the briefing at that time.", "<b>Heure et meilleures heures :</b> seules les heures de jour, entre lever et coucher du soleil à LIRU (Z), sont prises en compte. Chaque case est une heure : touchez-la pour ouvrir le briefing à cette heure.", "<b>Hora y mejores horas:</b> solo se consideran las horas de luz, entre amanecer y atardecer en LIRU (Z). Cada casilla es una hora: tóquela para abrir el briefing a esa hora.")}</p>
<p>{T4("<b>Touch and go:</b> fenomeni calcolati entro 5 NM da LIRU (8 settori, punti a 2,5 e 5 NM), visibili nella mappa. Circuito: pista 34 mano sinistra, pista 16 mano destra.", "<b>Touch and go:</b> phenomena computed within 5 NM of LIRU (8 sectors, points at 2.5 and 5 NM), shown on the map. Circuit: runway 34 left-hand, runway 16 right-hand.", "<b>Touch and go :</b> phénomènes calculés à moins de 5 NM de LIRU (8 secteurs, points à 2,5 et 5 NM), visibles sur la carte. Circuit : piste 34 main gauche, piste 16 main droite.", "<b>Touch and go:</b> fenómenos calculados a menos de 5 NM de LIRU (8 sectores, puntos a 2,5 y 5 NM), visibles en el mapa. Circuito: pista 34 mano izquierda, pista 16 mano derecha.")}</p>
<p><b>{T4("Spot di pioggia:", "Rain spots:", "Averses isolées :", "Chubascos aislados:")}</b> {T("<30% improbabile · PROB30 possibile · PROB40 altamente possibile · ≥50% stima. Calcolo del cruscotto da rovesci a 25 e 50 NM, vento a 700 hPa e tempo di arrivo; non ufficiale: guarda il radar.", "<30% unlikely · PROB30 possible · PROB40 highly possible · ≥50% estimate. Dashboard estimate from showers at 25 and 50 NM, 700 hPa wind and arrival time; unofficial: check the radar.")}</p>
<p>{T4("<b>Tessere meteo:</b> toccane una per vedere cosa significa e la prospettiva oraria.", "<b>Weather tiles:</b> tap one to see what it means and its hourly outlook.", "<b>Tuiles météo :</b> touchez-en une pour voir sa signification et la perspective horaire.", "<b>Teselas meteo:</b> toque una para ver su significado y la perspectiva horaria.")}</p></div></div>
<div class="card"><h2>{T("Come leggere", "How to read")}</h2><div class="s">{legend}</div></div>
<div class="card"><h2>{T("Stato dei dati", "Data status")}</h2><div class="s">{status}</div></div>
<div class="card"><h2>{T("Crediti", "Credits")}</h2><div class="s">{credits}</div></div>{foot}</section>
</main>
<nav class="tabbar">{nav}</nav>
<div id="sheet" class="sheet" hidden><div class="sheet-bg"></div><div class="sheet-card"><button class="sheet-x" aria-label="Chiudi / Close">✕</button><h3 id="sh-t"></h3><div id="sh-b"></div></div></div>
{panel_js}{UTIL_JS}{CHART_JS}</body></html>"""


# ---------------------------------------------------------------- main
def main():
    now = dt.datetime.now(dt.timezone.utc)
    points = build_points()
    series = cached("model", 40, lambda: fetch_all(points), now)
    if len(series) != len(points):
        raise RuntimeError(f"Attesi {len(points)} punti, ricevuti {len(series)}")
    trim_past(series, now)
    try:
        found = cached("models", 7 * 1440, discover_models, now)
        ids = [m["id"] for m in found]
        multi = cached("multi2", 60, lambda: fetch_multi(points, ids), now)
        try:
            skill = cached("skill", 180, lambda: verify_models(ids), now)
        except Exception as e:  # noqa: BLE001
            print("verifica dei modelli non disponibile:", e)
            skill = None
        weights = model_weights(ids, skill)
        full = [m["id"] for m in found if m["full"]]
        best = max(full, key=lambda m: weights.get(m, 0)) if full else MODEL
        globals()["GRID_MODEL"] = best
        blend_series(series, multi, weights)
        MM.update({"ids": ids, "weights": weights, "skill": skill, "grid": best, "used": bool(multi), "trend": trend_data(points, multi, weights, now)})
        print("modelli:", {m: round(w, 2) for m, w in weights.items()}, "| griglia:", best)
    except Exception as e:  # noqa: BLE001
        print("piu' modelli non disponibili, uso solo", MODEL, ":", e)
    analyse(points, series)
    missing = missing_vars(series)
    metars = fetch_metar()
    sat = cached("sat", 9, sat_times, now)
    grid = fetch_grid(now)
    if os.environ.get("NOTAMIFY_API_KEY"):
        try:
            cached("notam", 60, fetch_notams, now, public=True)
        except Exception as e:  # noqa: BLE001
            print("NOTAM non disponibili:", e)
    if os.environ.get("OPENAIP_API_KEY"):
        try:
            cached("airspace", 1440, fetch_airspace, now, public=True)
        except Exception as e:  # noqa: BLE001
            print("spazi aerei non disponibili:", e)
    try:
        cached("italia2", 525600 * 10, fetch_italy, now, public=True)       # una volta sola
    except Exception as e:  # noqa: BLE001
        print("confini d'Italia non disponibili:", e)
    apdata = fetch_airports()
    try:
        day = cached("day", 60, fetch_day, now)
    except Exception as e:  # noqa: BLE001
        print("serie del giorno dopo non disponibile:", e)
        day = None
    try:
        lev = cached("levels2", 30, lambda: fetch_levels(points), now)
    except Exception as e:  # noqa: BLE001
        print("livelli in quota non disponibili:", e)
        lev = None
    try:
        adays = cached("aday", 60, fetch_airports_day, now)
    except Exception as e:  # noqa: BLE001
        print("serie degli aeroporti non disponibili:", e)
        adays = None
    charts = None
    try:
        mp = _chart_dir() / "meta.json"
        meta, fresh = {}, False
        if mp.exists():
            meta = json.loads(mp.read_text())
            fresh = (now.timestamp() - mp.stat().st_mtime) < 15 * 60
        if not fresh:
            meta = fetch_charts(meta)
            if meta.get("gafor_f", {}).get("gv") != 2:
                meta.pop("gafor_f", None)
            old_f = {k: dict(meta[k]) for k in ("sfc_f", "sw_f", "gafor_f") if k in meta}
            for k in ("sfc_f", "sw_f", "gafor_f"):
                meta.pop(k, None) if k in meta and (now.timestamp() - float(meta[k].get("ep", 0))) > 3600 else None
            miss = [k for k, o in (("sfc_f", "sfc"), ("sw_f", None), ("gafor_f", None)) if k not in meta and not (o and o in meta and (_chart_dir() / meta[o]["f"]).exists())]
            if miss:
                try:
                    fm = fetch_fictitious(now, miss)
                    for v in fm.values():
                        v["ep"] = now.timestamp()
                    if "gafor_f" in fm:
                        fm["gafor_f"]["gv"] = 2
                    meta.update(fm)
                except Exception as e:  # noqa: BLE001
                    print("carte fittizie non create:", str(e)[:120])
            for k, v in old_f.items():  # se la rigenerazione fallisce resta l'ultima carta valida
                if k not in meta and (_chart_dir() / v.get("f", "x")).exists():
                    meta[k] = v
            mp.parent.mkdir(parents=True, exist_ok=True)
            mp.write_text(json.dumps(meta))
        charts = publish_charts(meta)
    except Exception as e:  # noqa: BLE001
        print("carte ufficiali non disponibili:", str(e)[:100])
    ga = grid_analysis(grid, now)
    apply_grid(points, ga)
    global ZONE_GA
    ZONE_GA = ga

    DOCS.mkdir(exist_ok=True)
    DATA.mkdir(exist_ok=True)
    (DOCS / "index.html").write_text(i18n_html(render(points, metars, now, missing, sat, ga, apdata, day, lev, adays, charts)), encoding="utf-8")

    keep = ("name", "cape", "cin", "li", "gust", "wind", "precip", "frz", "conv", "windlvl", "ph", "ph_i", "mdeg", "mkt", "eta")
    row = {"ts": now.isoformat(timespec="seconds"), "model": MODEL, "missing": missing,
           "points": [{k: p[k] for k in keep} for p in points],
           "metar": dict(metars)}
    if now.minute % 30 < 5:                          # lo storico si aggiorna ogni mezz'ora (non a ogni giro)
        with open(DATA / "history.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    print("OK", now.isoformat(timespec="seconds"), "regime:", re.sub(r"<[^>]+>", "", re.sub(r'<span class="en">.*?</span>', "", regime(points))))


# Costa e Lago di Bracciano (Natural Earth, semplificati): [lon, lat]
GEO = {"coast":[[[13.849,43.092],[13.865,43.007],[13.945,42.798],[14.001,42.698],[14.063,42.625],[14.075,42.599]],[[14.096,40.834],[14.083,40.831],[14.076,40.822],[14.077,40.81]],[[14.052,40.838],[14.044,40.874],[14.021,40.922],[13.965,40.996],[13.918,41.024],[13.911,41.065],[13.852,41.147],[13.79,41.206],[13.722,41.252],[13.709,41.256],[13.663,41.251],[13.657,41.26],[13.594,41.253],[13.564,41.238],[13.575,41.208],[13.544,41.207],[13.534,41.208],[13.514,41.23],[13.5,41.222],[13.48,41.239],[13.324,41.295],[13.286,41.296],[13.187,41.278],[13.151,41.26],[13.115,41.251],[13.091,41.227],[13.068,41.222],[13.045,41.228],[13.024,41.274],[12.98,41.331],[12.894,41.399],[12.842,41.418],[12.749,41.424],[12.654,41.466],[12.635,41.447],[12.546,41.544],[12.448,41.631],[12.327,41.711],[12.239,41.736],[12.223,41.751],[12.215,41.768],[12.206,41.827],[12.147,41.903],[12.039,41.965],[12.02,41.993],[11.982,42.0],[11.935,42.031],[11.917,42.038],[11.827,42.034],[11.809,42.066],[11.75,42.128],[11.736,42.169],[11.658,42.279],[11.539,42.349],[11.489,42.359],[11.396,42.393],[11.396,42.4],[11.377,42.407],[11.355,42.407],[11.362,42.4],[11.333,42.401],[11.259,42.421],[11.211,42.419],[11.184,42.366],[11.156,42.366],[11.135,42.384],[11.107,42.391],[11.094,42.403],[11.087,42.429],[11.099,42.443],[11.113,42.446],[11.164,42.44],[11.18,42.456],[11.188,42.48],[11.187,42.521],[11.158,42.564],[11.129,42.558],[11.097,42.607],[11.081,42.613],[11.078,42.632],[11.006,42.668],[10.99,42.71],[10.944,42.743]],[[10.909,42.325],[10.923,42.319],[10.94,42.331],[10.913,42.375]],[[13.432,40.801],[13.424,40.8]]],"lakes":[[[11.977,42.64],[12.0,42.62],[12.0,42.613],[11.993,42.6],[11.995,42.561],[11.985,42.544],[11.964,42.536],[11.941,42.537],[11.92,42.546],[11.87,42.579],[11.859,42.593],[11.862,42.613],[11.875,42.632],[11.894,42.643],[11.945,42.653],[11.977,42.64]]]}


if __name__ == "__main__":
    main()
