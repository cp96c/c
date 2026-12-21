import json, re, requests
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/124 Safari/537.36"}
out=[]
g=requests.get("https://www.deskaeronautico.it/wp-json/wp/v2/pages?search=swll&per_page=20",headers=UA,timeout=25)
try:
    for pg in g.json():
        c=pg["content"]["rendered"]
        out.append(f"PAGE {pg['id']} {pg['link']} len={len(c)}")
        out.append(" headings: "+str(re.findall(r"<h[2-6][^>]*>(.*?)</h[2-6]>",c)[:40]))
        out.append(" imgs: "+str(sorted(set(re.findall(r'(?:src|href)=\\?"(https?:[^"\\]+\.(?:png|jpg|jpeg|gif))',c)))[:60]))
        out.append(" links: "+str(sorted(set(re.findall(r'href=\\?"(https?:[^"\\]+)',c)))[:40]))
except Exception as e: out.append("err "+str(e)[:200])
A="https://cm.meteoam.it/content/published/api/v1.1/"
for name,tk in {"airmet_page":"f2e045c739f841179a0c9601efd7903c","sigmet_page":"751e525e64c445389043bc1cf6bc0b74","generic90":"90a0cce26af74a33bdbde897168893ea"}.items():
    try:
        r=requests.get(f"{A}items?fields=all&limit=6&orderBy=fields.date:desc&channelToken={tk}",headers=UA,timeout=25)
        out.append(f"## {name} {r.status_code}")
        for it in r.json().get("items",[]):
            f=it.get("fields",{}); out.append(f"  {it.get('name')} | {(f.get('date') or {}).get('value')} | keys={list(f.keys())[:8]}")
        if r.json().get("items"): out.append("  first: "+json.dumps(r.json()["items"][0])[:1200])
    except Exception as e: out.append(f"## {name} err {str(e)[:100]}")
open("prova_fonti.md","w").write("\n".join(out)); print(len("\n".join(out)))
