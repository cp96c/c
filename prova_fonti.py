"""Prova una tantum: quali fonti di carte meteo rispondono ai server di GitHub, e quali link contengono.
Scrive il risultato in prova_fonti.md. Non modifica il cruscotto."""
import re
import requests

UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36",
      "Accept-Language": "it-IT,it;q=0.9,en;q=0.8"}
URLS = [
    "https://www.deskaeronautico.it/",
    "https://www.deskaeronautico.it/swll/",
    "https://www.deskaeronautico.it/swll/SWLL_210000_579c.png",
    "https://www.meteoam.it/it/swll",
    "https://www.meteoam.it/it/gafor",
    "https://www.meteoam.it/it/suolo",
    "https://opendata.dwd.de/weather/",
    "https://opendata.dwd.de/weather/charts/",
    "https://www.wetterzentrale.de/en/fax.php",
    "https://www.metoffice.gov.uk/weather/maps-and-charts/surface-pressure",
]
PAT = re.compile(r"""(?:src|href|data-src|content)\s*=\s*["']([^"']+)["']""", re.I)
KEY = re.compile(r"(\.png|\.jpg|\.jpeg|\.gif|\.pdf|\.json|swll|gafor|suolo|chart|fax|surface|analys|map)", re.I)

out = ["# Prova fonti (da server GitHub)\n"]
for u in URLS:
    out.append(f"## {u}")
    try:
        r = requests.get(u, headers=UA, timeout=25)
        ct = r.headers.get("content-type", "")
        out.append(f"- stato: **{r.status_code}** · tipo: {ct} · byte: {len(r.content)} · finale: {r.url}")
        if r.status_code != 200 or "text" in ct or "json" in ct or "html" in ct:
            txt = r.text
            if r.status_code != 200:
                out.append(f"- inizio risposta: `{re.sub(r'\\s+', ' ', txt[:200])}`")
            else:
                links = []
                for m in PAT.findall(txt):
                    if KEY.search(m) and m not in links:
                        links.append(m)
                out.append(f"- link utili trovati: {len(links)}")
                for m in links[:40]:
                    out.append(f"  - {m}")
    except Exception as e:
        out.append(f"- errore: {type(e).__name__}: {str(e)[:200]}")
    out.append("")
open("prova_fonti.md", "w", encoding="utf-8").write("\n".join(out))
print("\n".join(out))
