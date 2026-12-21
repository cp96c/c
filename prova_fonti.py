"""Prova una tantum (round 3): interroga le API di contenuti di meteoam.it. Scrive prova_fonti.md. Non modifica il cruscotto."""
import json
import re
import requests

UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36", "Accept": "application/json,*/*"}
out = ["# Prova fonti, round 3\n"]
BASE = "https://cm.meteoam.it/content/published/api/v1.1/items?fields=all&limit=6&channelToken="
TOK = {"swll-pagina-1": "98b13e8e1bae4b9baf957b0062164421", "swll-pagina-2": "a41b6ce975f141c2859c6202515b13fd", "gafor": "8f518df69fcf4a51962113b025440251",
       "suolo-1": "107940e81913435895778c08e747ce4b", "suolo-2": "910b4338aa294dd9803c6ae32891c531", "news": "76057f5ddfc0483d899635d5b60152d7"}
for name, tk in TOK.items():
    u = BASE + tk
    out.append(f"## {name}: {u}")
    try:
        r = requests.get(u, headers=UA, timeout=25)
        out.append(f"- stato **{r.status_code}** · {len(r.content)} byte")
        if r.status_code == 200:
            j = r.json()
            items = j.get("items", [])
            out.append(f"- elementi: {len(items)} (totale {j.get('totalResults')})")
            for it in items[:6]:
                f = it.get("fields", {})
                small = {k: (str(v)[:90] if not isinstance(v, (dict, list)) else (list(v.keys())[:6] if isinstance(v, dict) else str(v)[:90])) for k, v in f.items() if k not in ("body",)}
                out.append(f"  - {it.get('name')} | tipo {it.get('type')} | {json.dumps(small, ensure_ascii=False)[:420]}")
        else:
            out.append(f"- risposta: {r.text[:150]}")
    except Exception as e:
        out.append(f"- errore: {type(e).__name__}: {str(e)[:150]}")
    out.append("")

# DWD: elenco completo e prova scarico
try:
    r = requests.get("https://opendata.dwd.de/weather/charts/analysis/", headers=UA, timeout=25)
    names = re.findall(r'href="([^"]+)"', r.text)
    out.append(f"## DWD analysis: {len(names)} file")
    kinds = sorted(set(re.sub(r"\d{8,14}", "#", n) for n in names))
    for k in kinds[:30]:
        out.append(f"  - {k}")
    sample = [n for n in names if "bwkman_dwdna" in n and n.endswith("WV12.png")]
    if sample:
        g = requests.get("https://opendata.dwd.de/weather/charts/analysis/" + sample[-1], timeout=25)
        out.append(f"- prova scarico {sample[-1]}: {g.status_code} {len(g.content)} byte")
except Exception as e:
    out.append(f"- DWD errore: {e}")

# Met Office: prova scarico gif
try:
    g = requests.get("https://data.consumer-digital.api.metoffice.gov.uk/v1/surface-pressure/colour/2026-12-21T0000/FSXX00T_00.gif", headers=UA, timeout=25)
    out.append(f"## Met Office gif: {g.status_code} {g.headers.get('content-type')} {len(g.content)} byte")
except Exception as e:
    out.append(f"## Met Office gif errore: {e}")
open("prova_fonti.md", "w", encoding="utf-8").write("\n".join(out))
print("\n".join(out))
