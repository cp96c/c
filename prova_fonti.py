import json, requests
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/124 Safari/537.36"}
out=[]
for u in ["https://aviationweather.gov/api/data/isigmet?format=json&loc=eur","https://aviationweather.gov/api/data/isigmet?format=json","https://aviationweather.gov/api/data/airsigmet?format=json"]:
    try:
        g=requests.get(u,headers=UA,timeout=25); out.append(f"## {u} {g.status_code} {len(g.text)}")
        try:
            j=g.json(); out.append(f"n={len(j)}")
            for x in j:
                if "LIRR" in json.dumps(x) or x.get("firId")=="LIRR": out.append("LIRR: "+json.dumps(x)[:1500])
            out.append("sample: "+json.dumps(j[0])[:800] if j else "empty")
        except Exception as e: out.append(g.text[:300])
    except Exception as e: out.append(f"{u} err {e}")
for tk in ["98b13e8e1bae4b9baf957b0062164421"]:
    try:
        r=requests.get(f"https://cm.meteoam.it/content/published/api/v1.1/items?fields=all&limit=3&orderBy=fields.date:desc&channelToken={tk}",headers=UA,timeout=25).json()["items"]
        out.append("MM ITEM: "+json.dumps(r[0])[:3000])
    except Exception as e: out.append(f"mm err {e}")
open("prova_fonti.md","w").write("\n".join(out)); print("\n".join(out))
