import json, re, time, requests
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/124 Safari/537.36"}
out=[]
for k in range(5):
    g=requests.get("https://www.deskaeronautico.it/wp-json/wp/v2/pages?search=swll&per_page=20",headers=UA,timeout=25)
    out.append(f"try {k}: {g.status_code} {g.headers.get('content-type')} {len(g.content)}")
    try:
        js=g.json()
    except Exception: time.sleep(8); continue
    for pg in js:
        c=pg["content"]["rendered"].replace("\\/","/")
        out.append(f"PAGE {pg['id']} {pg['link']} len={len(c)}")
        out.append(" headings: "+str([re.sub('<[^>]+>','',x) for x in re.findall(r"<h[2-6][^>]*>(.*?)</h[2-6]>",c,re.S)][:50]))
        out.append(" imgs: "+str(sorted(set(re.findall(r'https?://[^"\'\s\\]+\.(?:png|jpg|jpeg|gif)',c)))[:80]))
        out.append(" links: "+str(sorted(set(re.findall(r'href="(https?://[^"]+)',c)))[:50]))
        out.append(" snippet: "+re.sub(r"\s+"," ",re.sub(r"<style.*?</style>","",c,flags=re.S))[:1500])
    break
open("prova_fonti.md","w").write("\n".join(out)); print(len("\n".join(out)))
