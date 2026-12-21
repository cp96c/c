"""Prova round 5: testo GAFOR."""
import json, requests
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/124 Safari/537.36", "Accept": "*/*"}
API = "https://cm.meteoam.it/content/published/api/v1.1/"
tk = "8f518df69fcf4a51962113b025440251"
out = ["# round 5 GAFOR"]
r = requests.get(f"{API}items?fields=all&limit=1&orderBy=fields.date:desc&channelToken={tk}", headers=UA, timeout=30).json()["items"][0]
out.append("ITEM: " + json.dumps(r)[:3000])
iid = r["id"]
for u in [f"{API}items/{iid}?channelToken={tk}", f"{API}items/{iid}?fields=all&channelToken={tk}",
          f"{API}assets/{iid}?channelToken={tk}", f"{API}assets/{iid}/metadata?channelToken={tk}"]:
    try:
        g = requests.get(u, headers=UA, timeout=30)
        out.append(f"## {u}\n{g.status_code} {g.headers.get('content-type')}\n{g.text[:2500]}")
    except Exception as e:
        out.append(f"{u} err {e}")
open("prova_fonti.md", "w", encoding="utf-8").write("\n".join(out))
print("\n".join(out))
