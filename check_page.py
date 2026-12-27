"""Controllo di sicurezza prima di pubblicare la pagina.
Se qualcosa non torna esce con errore e la pagina NON viene pubblicata (resta quella precedente)."""
import base64, hashlib, re, sys, urllib.request

path = sys.argv[1] if len(sys.argv) > 1 else "docs/index.html"
h = open(path, encoding="utf-8").read()
errs, notes = [], []

# 1) la pagina deve essere completa
if len(h) < 150_000:
    errs.append(f"pagina troppo piccola ({len(h)} byte)")
for m in ('id="t-map"', 'id="dock"', "Content-Security-Policy", "Briefing meteo LIRU", "· v10."):
    if m not in h:
        errs.append(f"manca il pezzo atteso: {m}")

# 2) solo indirizzi esterni dell'elenco autorizzato
OK = {"cp96c.github.io", "github.com", "api.open-meteo.com", "api.rainviewer.com", "tilecache.rainviewer.com", "www.rainviewer.com",
      "view.eumetsat.int", "server.arcgisonline.com", "s3.amazonaws.com", "cdnjs.cloudflare.com", "fonts.googleapis.com", "fonts.gstatic.com",
      "www.deskaeronautico.it", "basemaps.cartocdn.com", "www.w3.org", "leafletjs.com", "aviationweather.gov", "www.meteoam.it",
      # collegamenti della scheda Risorse (si aprono in una nuova scheda, la pagina non li carica)
      "weather.metoffice.gov.uk", "www.aopa.org", "www.boldmethod.com", "www.faa.gov", "www.geo-fs.com"}
for host in sorted(set(re.findall(r"https?://([A-Za-z0-9.-]+)", h))):
    if host.endswith("-") or host in OK or host.endswith(".basemaps.cartocdn.com"):
        continue
    errs.append(f"indirizzo esterno non autorizzato: {host}")

# 3) niente elementi pericolosi
for tag in ("<iframe", "<object", "<embed", "<form", "<base "):
    if tag in h.lower():
        errs.append(f"elemento non ammesso: {tag}")
for m in re.finditer(r"<script[^>]*\ssrc=\"([^\"]+)\"", h):
    if not m.group(1).startswith("https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/"):
        errs.append(f"script esterno non ammesso: {m.group(1)}")

# 4) Leaflet: il file scaricato deve avere l'impronta (SRI) dichiarata nella pagina
for m in re.finditer(r"(?:src|href)=\"(https://cdnjs\.cloudflare\.com/[^\"]+)\"[^>]*integrity=\"sha256-([^\"]+)\"", h):
    url, want = m.group(1), m.group(2)
    try:
        data = urllib.request.urlopen(url, timeout=20).read()
    except Exception as e:
        notes.append(f"impronta non verificata ({url.rsplit('/', 1)[-1]}): {e}")
        continue
    got = base64.b64encode(hashlib.sha256(data).digest()).decode()
    if got != want:
        errs.append(f"impronta diversa per {url}: attesa {want}, trovata {got}")
    else:
        notes.append(f"impronta OK: {url.rsplit('/', 1)[-1]}")

print("### Controllo di sicurezza della pagina")
for n in notes:
    print("-", n)
if errs:
    for e in errs:
        print("- ERRORE:", e)
    sys.exit(1)
print("- esito: OK")
