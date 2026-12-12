"""Récupère en direct les annonces listées dans config/sources.yaml.

Sortie : data/listings.json (état courant), data/history.jsonl (changements),
data/REPORT.md (tableau lisible).
"""
import json, re, sys, time, datetime as dt
from pathlib import Path
import requests, yaml
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parent.parent
UA = "Mozilla/5.0 (compatible; ecolodge-invest-bot/1.0; veille perso)"
PRICE_RE = re.compile(r"(?<![\d/])(\d{1,3}(?:[ \u00a0\u202f.]\d{3})+|\d{4,7})\s*(?:€|eur|euros|\$)", re.I)
import unicodedata
NORM = {i: " " for i in range(0x80, 0x3100) if unicodedata.category(chr(i)) == "Zs"}
NORM.update({0x2019: "'", 0x2018: "'", 0x201C: '"', 0x201D: '"'})
SOLD_RE = re.compile(r"\b(vendu|sold|plus disponible|annonce expir[ée]e)\b", re.I)


def to_int(s: str) -> int:
    return int(re.sub(r"\D", "", s))


def page_text(html: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    for t in soup(["script", "style", "noscript"]):
        t.decompose()
    txt = soup.get_text("\n")
    txt = re.sub(r"[ \t\r\f\v]+", " ", txt)          # garde les \n et les espaces insécables
    return re.sub(r"\n\s*\n+", "\n", txt).strip().translate(NORM)


def analyse(text: str, anchor, side: str = "after", window: int = 300,
            check_sold: bool = True) -> dict:
    """Prix + statut du bien repéré par `anchor`.

    side="after"  : le prix suit le titre (cas le plus courant)
    side="before" : le prix précède le titre (certaines pages Ceraolo)
    Le statut "vendu" n'est cherché qu'entre le titre et le prix (+ une marge côté
    "before" pour le badge), afin de ne pas attraper le bien voisin.
    Limite connue : un badge VENDU placé avant le titre d'un bien en mode "after" est raté.
    """
    anchors = anchor if isinstance(anchor, list) else [anchor]
    idx, used = -1, ""
    for a in anchors:
        a = a.translate(NORM)
        idx = text.lower().find(a.lower())
        if idx != -1:
            used = a
            break
    if idx == -1:
        return {"found": False, "price": None, "status": "introuvable"}
    anchor = used
    a_end = idx + len(anchor)
    if side == "before":
        lo = max(0, idx - window)
        matches = list(PRICE_RE.finditer(text[lo:a_end]))
        m = matches[-1] if matches else None
        if m:
            p_start = lo + m.start()
            sold_zone = text[max(0, p_start - 120): a_end]
        else:
            sold_zone = text[max(0, idx - 120): a_end]
    else:
        zone = text[idx: idx + window]
        m = PRICE_RE.search(zone)
        sold_zone = zone[: m.end()] if m else zone[:120]
    price = None
    if m:
        v = to_int(m.group(1))
        if 20_000 <= v <= 10_000_000:
            price = v
    sold = bool(SOLD_RE.search(sold_zone))
    if not check_sold:
        status = "inconnu (à confirmer)"
    else:
        status = "vendu/expiré" if sold else "actif"
    return {"found": True, "price": price, "status": status}


def decode(r) -> str:
    """requests lit en ISO-8859-1 quand le serveur n'indique pas de charset :
    « € » devient « â\x82¬ » et plus rien ne correspond. On essaie UTF-8 d'abord."""
    try:
        return r.content.decode("utf-8")
    except UnicodeDecodeError:
        return r.text


def fetch(url: str, retries: int = 2):
    err = "?"
    for i in range(retries + 1):
        try:
            r = requests.get(url, headers={"User-Agent": UA}, timeout=30)
            if r.status_code == 200:
                return decode(r), None
            err = f"HTTP {r.status_code}"
        except requests.RequestException as e:
            err = str(e)
        time.sleep(2 * (i + 1))
    return None, err


def write_debug(s: dict, url: str, html: str, txt: str, res: dict) -> None:
    """Écrit data/debug/<id>.txt pour comprendre pourquoi un prix n'a pas été lu."""
    dbg = ROOT / "data" / "debug"
    dbg.mkdir(parents=True, exist_ok=True)
    anchors = s["anchor"] if isinstance(s["anchor"], list) else [s["anchor"]]
    ctx = "(ancre introuvable)"
    for a in anchors:
        i = txt.lower().find(a.translate(NORM).lower())
        if i != -1:
            ctx = f"ancre utilisee: {a!r} a la position {i}\n{txt[i:i + 1500]!r}"
            break
    euros = [txt[max(0, m.start() - 70): m.end() + 10] for m in re.finditer("€", txt)][:8]
    out = [f"url: {url}", f"statut: {res.get('status')} | prix: {res.get('price')}",
           f"longueur html: {len(html)} | longueur texte: {len(txt)}",
           "--- 1500 caracteres apres l'ancre (repr, montre les caracteres speciaux) ---", ctx,
           "--- toutes les occurrences de € (70 caracteres avant) ---"]
    out += [repr(e) for e in euros] or ["(aucun symbole € dans le texte extrait)"]
    if not res.get("found"):
        out += ["--- 700 premiers caracteres du HTML brut ---", html[:700],
                "--- 1200 premiers caracteres du texte ---", txt[:1200]]
    (dbg / f"{s['id']}.txt").write_text("\n".join(out) + "\n")


def main() -> int:
    (ROOT / "data").mkdir(exist_ok=True)
    cfg = yaml.safe_load((ROOT / "config/sources.yaml").read_text())
    state_path = ROOT / "data/listings.json"
    old = json.loads(state_path.read_text()) if state_path.exists() else {}
    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    new, changes, cache = {}, [], {}

    for s in cfg["sources"]:
        if s.get("enabled", True) is False:
            continue
        url = s["url"]
        if url not in cache:
            cache[url] = fetch(url)
            time.sleep(1.5)  # politesse
        html, err = cache[url]
        if html is None:
            prev = old.get(s["id"], {})
            last = prev.get("price") or prev.get("last_known_price")
            new[s["id"]] = {"name": s["name"], "url": url, "units": s.get("units"),
                            "found": False, "price": None, "status": "erreur (page inaccessible)",
                            "last_known_price": last, "expected_price": s.get("expected_price"),
                            "last_error": err, "checked_at": now}
            continue
        txt = page_text(html)
        res = analyse(txt, s["anchor"], s.get("price_side", "after"),
                      s.get("window", 300), s.get("check_sold", True))
        res["expected_price"] = s.get("expected_price")
        if not res["found"] or res["price"] is None:
            write_debug(s, url, html, txt, res)
        rec = {"name": s["name"], "url": url, "units": s.get("units"),
               **res, "last_error": None, "checked_at": now}
        rec["last_known_price"] = rec["price"] or (old.get(s["id"]) or {}).get("last_known_price")
        prev = old.get(s["id"])
        if prev and not str(prev.get("status", "")).startswith("erreur") and (prev.get("price") != rec["price"] or prev.get("status") != rec["status"]):
            changes.append({"id": s["id"], "at": now,
                            "from": {"price": prev.get("price"), "status": prev.get("status")},
                            "to": {"price": rec["price"], "status": rec["status"]}})
        new[s["id"]] = rec

    state_path.write_text(json.dumps(new, ensure_ascii=False, indent=2))
    if changes:
        with (ROOT / "data/history.jsonl").open("a") as f:
            for c in changes:
                f.write(json.dumps(c, ensure_ascii=False) + "\n")
    write_report(new, changes, now)
    print(f"{len(new)} sources, {len(changes)} changement(s)")
    return 0


def write_report(state: dict, changes: list, now: str) -> None:
    lines = [f"# Veille annonces — {now}", "",
             "| Bien | Prix (€) | Statut | Unités | Contrôle | Erreur |", "|---|---|---|---|---|---|"]
    for r in state.values():
        p = f"{r['price']:,}".replace(",", " ") if r.get("price") else "?"
        err_txt = r.get("last_error") or ""
        if err_txt and r.get("last_known_price"):
            err_txt += " (dernier prix connu : " + f"{r['last_known_price']:,}".replace(",", " ") + ")"
        exp = r.get("expected_price")
        ctrl = "" if not exp else ("OK" if r.get("price") == exp else "à vérifier (prix ≠ référence)")
        lines.append(f"| [{r['name']}]({r['url']}) | {p} | {r.get('status','?')} | "
                     f"{r.get('units') or ''} | {ctrl} | {err_txt} |")
    if changes:
        lines += ["", "## Changements depuis le dernier passage"]
        lines += [f"- **{c['id']}** : {c['from']} → {c['to']}" for c in changes]
    (ROOT / "data/REPORT.md").write_text("\n".join(lines) + "\n")


if __name__ == "__main__":
    sys.exit(main())
