import json, re, requests
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/124 Safari/537.36"}
out=[]
def get(u,n=1500):
    try:
        g=requests.get(u,headers=UA,timeout=25); out.append(f"## {u}\n{g.status_code} {g.headers.get('content-type')} {len(g.content)}B\n{g.text[:n] if 'image' not in (g.headers.get('content-type') or '') else ''}")
        return g
    except Exception as e: out.append(f"## {u} ERR {str(e)[:150]}")
g=get("https://www.deskaeronautico.it/wp-json/wp/v2/pages?search=swll&per_page=20",0)
if g is not None and g.ok:
    t=g.text.replace("\\/","/"); out.append("SWLL urls: "+str(sorted(set(re.findall(r"https://www\.deskaeronautico\.it/swll/SWLL_\d{6}_[0-9a-f]+\.png",t)))))
    out.append("titles: "+str(re.findall(r'"title":\{"rendered":"([^"]+)"',g.text))[:600])
A="https://cm.meteoam.it/content/published/api/v1.1/"
get(A+"channels?limit=100",6000)
get(A+"taxonomies?limit=50",1500)
for u in ["https://aviationweather.gov/api/data/gairmet?format=json","https://aviationweather.gov/api/data/windtemp?region=eur&level=low&fcst=06","https://aviationweather.gov/api/data/metar?ids=LIRE&format=raw",
          "https://weather.uwyo.edu/cgi-bin/sounding?region=europe&TYPE=TEXT%3ALIST&YEAR=2026&MONTH=12&FROM=2112&TO=2112&STNM=16245",
          "https://www.meteoam.it/it/meteo-aeronautica"]:
    get(u,800)
open("prova_fonti.md","w").write("\n".join(out)); print("\n".join(out)[:200])
