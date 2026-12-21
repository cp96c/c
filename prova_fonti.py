import os, requests
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/124 Safari/537.36"}
os.makedirs("prova_img", exist_ok=True)
out=[]
for u in ["https://www.deskaeronautico.it/swll/SWLL_210000_579c.png","https://www.deskaeronautico.it/swll/SWLL_211800_214b.png"]:
    g=requests.get(u,headers=UA,timeout=30); out.append(f"{u} {g.status_code} {len(g.content)}")
    if g.ok: open("prova_img/"+u.split("/")[-1],"wb").write(g.content)
open("prova_fonti.md","w").write("\n".join(out))
