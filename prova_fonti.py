"""Prova una tantum (round 4): scarica gli elementi piu' recenti dalle API di meteoam.it. Non modifica il cruscotto."""
import json
import os
import re
import requests

UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36", "Accept": "*/*"}
API = "https://cm.meteoam.it/content/published/api/v1.1/"
TOK = {"swll": "98b13e8e1bae4b9baf957b0062164421", "swh": "a41b6ce975f141c2859c6202515b13fd", "gafor": "8f518df69fcf4a51962113b025440251",
       "suolo_oss": "107940e81913435895778c08e747ce4b", "suolo_prev": "910b4338aa294dd9803c6ae32891c531"}
os.makedirs("prova_img", exist_ok=True)
out = ["# Prova fonti, round 4\n"]
for name, tk in TOK.items():
    u = f"{API}items?fields=all&limit=8&orderBy=fields.date:desc&channelToken={tk}"
    out.append(f"## {name}")
    try:
        r = requests.get(u, headers=UA, timeout=30)
        out.append(f"- stato {r.status_code}")
        items = r.json().get("items", [])
        for it in items:
            f = it.get("fields", {})
            d = (f.get("date") or {}).get("value")
            fd = (f.get("forecastdate") or {}).get("value")
            out.append(f"  - id {it.get('id')} | {it.get('name')} | data {d} | previsione {fd}")
        if items:
            first = items[0]
            out.append(f"- struttura primo elemento (chiavi): {list(first.keys())}")
            out.append(f"- links nativi: {json.dumps((first.get('fields', {}).get('native') or {}).get('links'))[:400]}")
            au = f"{API}assets/{first['id']}/native?channelToken={tk}"
            g = requests.get(au, headers=UA, timeout=30)
            ct = g.headers.get("content-type", "")
            out.append(f"- scarico {au}: {g.status_code} {ct} {len(g.content)} byte")
            if g.status_code == 200:
                if "text" in ct or first.get("type") == "Integration-Message":
                    out.append("```\n" + g.text[:1500] + "\n```")
                else:
                    ext = ".jpg" if "jpeg" in ct else ".gif" if "gif" in ct else ".png"
                    open(f"prova_img/{name}{ext}", "wb").write(g.content)
    except Exception as e:
        out.append(f"- errore {type(e).__name__}: {str(e)[:200]}")
    out.append("")
# DWD ultima analisi
try:
    base = "https://opendata.dwd.de/weather/charts/analysis/"
    for tag in ("dwdc_O_000000_000000_LATEST_WV12.png", "dwdna_O_000000_000000_LATEST_WV12.png"):
        name = f"Z__C_EDZW_LATEST_tka01%2Cana_bwkman_{tag}"
        g = requests.get(base + name, timeout=30)
        out.append(f"## DWD {tag}: {g.status_code} {len(g.content)} byte")
        if g.status_code == 200:
            open("prova_img/dwd_" + tag.split("_")[0] + ".png", "wb").write(g.content)
except Exception as e:
    out.append(f"DWD errore {e}")
open("prova_fonti.md", "w", encoding="utf-8").write("\n".join(out))
print("\n".join(out))
