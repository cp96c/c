"""Prova una tantum (round 2): approfondisce le fonti raggiungibili. Scrive prova_fonti.md. Non modifica il cruscotto."""
import re
import requests

UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36",
      "Accept-Language": "it-IT,it;q=0.9,en;q=0.8"}
out = ["# Prova fonti, round 2 (da server GitHub)\n"]


def get(u, **kw):
    try:
        r = requests.get(u, headers=UA, timeout=25, **kw)
        out.append(f"## {u}\n- stato: **{r.status_code}** · {r.headers.get('content-type','')} · {len(r.content)} byte")
        return r
    except Exception as e:
        out.append(f"## {u}\n- errore: {type(e).__name__}: {str(e)[:150]}")
        return None


def urls_in(txt, pat):
    seen = []
    for m in re.findall(r"https?://[^\s\"'<>\\)]+|(?<=[\"'(])/[A-Za-z0-9_\-./?=&%]+", txt):
        if re.search(pat, m, re.I) and m not in seen:
            seen.append(m)
    return seen


# 1) deskaeronautico: dove stanno le carte SWLL?
for u in ["https://www.deskaeronautico.it/mappa/", "https://www.deskaeronautico.it/", "https://www.deskaeronautico.it/wp-sitemap.xml",
          "https://www.deskaeronautico.it/wp-json/wp/v2/pages?search=swll&per_page=20",
          "https://www.deskaeronautico.it/wp-json/wp/v2/search?search=swll&per_page=20"]:
    r = get(u)
    if r is not None and r.status_code == 200:
        t = r.text
        hits = sorted(set(re.findall(r"[^\s\"'<>]*SWLL[^\s\"'<>]*", t, re.I)))
        out.append(f"- occorrenze SWLL: {len(hits)}")
        for h in hits[:30]:
            out.append(f"  - {h}")
        for l in urls_in(t, r"swll|meteo|carte|mappa|sitemap")[:25]:
            out.append(f"  - link: {l}")
    out.append("")

# 2) meteoam: da dove prende i dati la pagina?
for u in ["https://www.meteoam.it/it/swll", "https://www.meteoam.it/it/gafor", "https://www.meteoam.it/it/suolo"]:
    r = get(u)
    if r is not None and r.status_code == 200:
        t = r.text
        for l in urls_in(t, r"api|cm\.meteoam|/media/|json|\.js\b|gafor|swll|suolo|chart|carta")[:60]:
            out.append(f"  - {l}")
        for m in re.findall(r"(?:fetch|axios\.get|url:)\s*\(?\s*[\"'`]([^\"'`]+)", t)[:20]:
            out.append(f"  - chiamata: {m}")
    out.append("")

# 3) DWD
for u in ["https://opendata.dwd.de/weather/charts/analysis/", "https://opendata.dwd.de/weather/charts/"]:
    r = get(u)
    if r is not None and r.status_code == 200:
        for l in re.findall(r'href="([^"]+)"', r.text)[:40]:
            out.append(f"  - {l}")
    out.append("")

# 4) Met Office: elenco completo gif della pagina
r = get("https://weather.metoffice.gov.uk/maps-and-charts/surface-pressure")
if r is not None and r.status_code == 200:
    for l in urls_in(r.text, r"surface-pressure/.*\.gif")[:40]:
        out.append(f"  - {l}")
    g = get("https://data.consumer-digital.api.metoffice.gov.uk/v1/surface-pressure/colour/2026-12-21T0000/FSXX00T_00.gif")
out.append("")
open("prova_fonti.md", "w", encoding="utf-8").write("\n".join(out))
print("\n".join(out))
