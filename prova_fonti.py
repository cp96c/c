import json, re, requests
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/124 Safari/537.36"}
out=[]
t=requests.get("https://www.meteoam.it/it/swll",headers=UA,timeout=25).text
for m in re.finditer(r"swll|SWLL",t):
    out.append("CTX: "+re.sub(r"\s+"," ",t[max(0,m.start()-150):m.end()+250])); 
    if len(out)>14: break
out.append("CONT ids: "+str(sorted(set(re.findall(r"CONT[0-9A-F]{32}",t)))))
out.append("api refs: "+str(sorted(set(re.findall(r"https://cm\.meteoam\.it/[^\"'\s<>]+",t)))[:40]))
for js in ["https://www-static.meteoam.it/675/AMcustomJS.bundle.js","https://www-static.meteoam.it/675/AMwebcomponents.bundle.js"]:
    try:
        j=requests.get(js,headers=UA,timeout=40).text
        out.append(f"{js} {len(j)}B tokens: "+str(sorted(set(re.findall(r'[0-9a-f]{32}',j)))[:40]))
        for m in list(re.finditer(r"swll|SWLL",j))[:6]: out.append(" JSCTX: "+re.sub(r"\s+"," ",j[max(0,m.start()-120):m.end()+200]))
    except Exception as e: out.append(f"{js} err {str(e)[:80]}")
open("prova_fonti.md","w").write("\n".join(out)); print(len("\n".join(out)))
