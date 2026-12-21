import json, re, requests
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/124 Safari/537.36"}
out=[]
def get(u):
    try:
        g=requests.get(u,headers=UA,timeout=25); out.append(f"## {u} {g.status_code} {g.headers.get('content-type')} {len(g.content)}B"); return g
    except Exception as e: out.append(f"## {u} ERR {str(e)[:120]}")
g=get("https://www.deskaeronautico.it/wp-json/wp/v2/pages?search=swll&per_page=20")
if g is not None: out.append("DESK BODY: "+re.sub(r"\s+"," ",g.text)[:700])
g=get("https://www.deskaeronautico.it/swll/")
if g is not None: out.append("DESK2: "+re.sub(r"\s+"," ",g.text)[:300]+" | png: "+str(re.findall(r"SWLL_\d{6}_[0-9a-f]+\.png",g.text)))
for p in ["swll","gafor","airmet","sigmet","wintem","sigwx","tempo-significativo","carte-aeronautiche"]:
    for base in ["https://www.meteoam.it/it/","https://www.meteoam.it/it/"+"mappe-"]:
        u=base+p
        g=get(u)
        if g is not None and g.status_code==200:
            t=g.text
            out.append("  tokens: "+str(sorted(set(re.findall(r"[0-9a-f]{32}",t)))[:10]))
            out.append("  channel refs: "+str(re.findall(r"[^\"' ]{0,60}channelToken[^\"' ]{0,80}",t))[:500])
            out.append("  scripts: "+str(re.findall(r'src="([^"]+\.js[^"]*)"',t))[:600])
            out.append("  links: "+str(sorted(set(re.findall(r'href="(/it/[^"]+)"',t)))[:60]))
            break
open("prova_fonti.md","w").write("\n".join(out)); print("\n".join(out)[:300])
