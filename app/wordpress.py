"""Client per WordPress + The Events Calendar (API REST tribe/events/v1)."""
from __future__ import annotations

import logging
import re
import time
import unicodedata
from difflib import SequenceMatcher

import requests

from .config import Settings
from .store import Store

log = logging.getLogger(__name__)


def norm(s: str | None) -> str:
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def similar(a: str, b: str) -> float:
    return SequenceMatcher(None, norm(a), norm(b)).ratio()


_GENERIC = set("""natale natalizio natalizia natalizi concerto concerti mostra festa feste serata serate evento eventi
letture lettura bambini ragazzi famiglie biblioteca laboratorio laboratori santa lucia mercatino mercatini piazza
teatro spettacolo incontro presentazione libro visita visite guidata guidate presso della delle degli dello nella
nelle negli alla alle agli dalla dalle sulla sulle sotto sopra dopo prima anche questa questo edizione inverno
invernale dicembre gennaio febbraio marzo aprile maggio giugno luglio agosto settembre ottobre novembre
sabato domenica lunedi martedi mercoledi giovedi venerdi comune parrocchiale chiesa centro""".split())


def _words(t: str, city: str | None = None) -> set[str]:
    skip = set(norm(city or "").split())
    return {w for w in norm(t).split() if len(w) > 3 and w not in _GENERIC and w not in skip}


def same_event(a: str, b: str, city: str | None = None) -> bool:
    """Titoli scritti in modo diverso per lo stesso evento (fonti diverse, IA che riformula)."""
    if similar(a, b) > 0.82:
        return True
    wa, wb = _words(a, city), _words(b, city)
    common = wa & wb
    shortest = min(len(wa), len(wb))
    if not shortest:
        return False
    need = 1 if shortest == 1 else 2   # titolo con una sola parola distintiva (es. "Pastorelle")
    return len(common) >= need and len(common) / shortest >= 0.6


def clean_url(v) -> str | None:
    """Sito dell'organizzatore valido per The Events Calendar, oppure None."""
    if not v or not isinstance(v, str):
        return None
    v = v.strip().split()[0].rstrip(".,;)")
    if not re.match(r"^https?://", v, re.I):
        if not re.match(r"^(www\.)?[a-z0-9-]+(\.[a-z0-9-]+)+(/\S*)?$", v, re.I):
            return None
        v = "https://" + v
    return v if re.match(r"^https?://[a-z0-9-]+(\.[a-z0-9-]+)+(:\d+)?(/\S*)?$", v, re.I) else None


class WordPressError(RuntimeError):
    pass


class SiteDownError(WordPressError):
    """Il sito non risponde (timeout / errori 5xx ripetuti): il giro va interrotto per non sovraccaricarlo."""


class WordPress:
    def __init__(self, st: Settings, store: Store):
        self.st = st
        self.store = store
        self.api = f"{st.wp_url}/wp-json"
        self.s = requests.Session()
        self.s.auth = (st.wp_user, st.wp_app_password.replace(" ", ""))
        self.s.headers["User-Agent"] = "MEP-Eventi/1.0"
        self._last = 0.0
        self.failures = 0

    # ------------------------------------------------------------------ base
    def _req(self, method: str, path: str, **kw):
        """Richiesta a WordPress con pausa minima tra le chiamate e interruttore di sicurezza:
        dopo WP_MAX_FAILURES errori di server consecutivi solleva SiteDownError."""
        url = path if path.startswith("http") else f"{self.api}{path}"
        kw.setdefault("timeout", self.st.wp_timeout)
        wait = self.st.wp_request_delay * (2 if method != "GET" else 1) - (time.monotonic() - self._last)
        if wait > 0:
            time.sleep(wait)
        try:
            r = self.s.request(method, url, **kw)
        except (requests.Timeout, requests.ConnectionError) as e:
            self._failed(f"{method} {path}: {e.__class__.__name__}")
            raise WordPressError(f"{method} {path}: sito non raggiungibile ({e.__class__.__name__})") from e
        finally:
            self._last = time.monotonic()
        if r.status_code >= 500 or r.status_code == 429:
            self._failed(f"{method} {path}: HTTP {r.status_code}")
            raise WordPressError(f"{method} {path} -> {r.status_code}")
        self.failures = 0
        if r.status_code >= 400:
            raise WordPressError(f"{method} {path} -> {r.status_code}: {r.text[:400]}")
        return r.json() if r.content else {}

    def _failed(self, what: str) -> None:
        self.failures += 1
        log.warning("WordPress non risponde (%d/%d): %s", self.failures, self.st.wp_max_failures, what)
        if self.failures >= self.st.wp_max_failures:
            raise SiteDownError(f"il sito non risponde ({what}): giro interrotto per non sovraccaricarlo")

    def check(self) -> None:
        """Verifica credenziali e presenza di The Events Calendar."""
        me = self._req("GET", "/wp/v2/users/me", params={"context": "edit"})
        log.info("WordPress: autenticato come %s", me.get("name"))
        try:
            self._req("GET", "/tribe/events/v1/categories", params={"per_page": 1})
        except SiteDownError:
            raise
        except WordPressError as e:
            raise WordPressError("API di The Events Calendar non trovata: il plugin è attivo?") from e

    # ------------------------------------------------------------------ media
    def upload_media(self, data: bytes, filename: str, mime: str, title: str, alt: str, caption: str = "") -> int:
        media = self._req(
            "POST", "/wp/v2/media", data=data,
            headers={"Content-Disposition": f'attachment; filename="{filename}"', "Content-Type": mime},
        )
        mid = media["id"]
        try:
            self._req("POST", f"/wp/v2/media/{mid}", json={"title": title, "alt_text": alt, "caption": caption})
        except WordPressError as e:
            log.warning("metadati immagine non aggiornati: %s", e)
        return mid

    # ------------------------------------------------------------------ termini
    def category_id(self, name: str) -> int | None:
        if not name:
            return None
        cached = self.store.cache_get("cat", norm(name))
        if cached:
            return cached
        found = self._req("GET", "/tribe/events/v1/categories", params={"search": name, "per_page": 50})
        for c in found.get("categories", []):
            if norm(c.get("name")) == norm(name):
                self.store.cache_set("cat", norm(name), c["id"])
                return c["id"]
        c = self._req("POST", "/tribe/events/v1/categories", json={"name": name})
        self.store.cache_set("cat", norm(name), c["id"])
        return c["id"]

    def tag_id(self, name: str) -> int | None:
        if not name:
            return None
        cached = self.store.cache_get("tag", norm(name))
        if cached:
            return cached
        found = self._req("GET", "/wp/v2/tags", params={"search": name, "per_page": 50})
        for t in found:
            if norm(t.get("name")) == norm(name):
                self.store.cache_set("tag", norm(name), t["id"])
                return t["id"]
        try:
            t = self._req("POST", "/wp/v2/tags", json={"name": name})
        except WordPressError as e:  # term_exists -> id nei dati dell'errore
            m = re.search(r'"term_id":\s*(\d+)', str(e))
            if not m:
                raise
            t = {"id": int(m.group(1))}
        self.store.cache_set("tag", norm(name), t["id"])
        return t["id"]

    # ------------------------------------------------------------------ luoghi e organizzatori
    def venue_id(self, v: dict | None) -> int | None:
        if not v or not (v.get("name") or v.get("address")):
            return None
        name = v.get("name") or v.get("address")
        city = v.get("city") or ""
        key = f"{norm(name)}|{norm(city)}"
        cached = self.store.cache_get("venue", key)
        if cached:
            return cached
        # Niente ricerca via API: su un database grande le ricerche testuali di TEC sono lentissime
        # e hanno bloccato il server. Si usa solo la cache locale (i luoghi creati da noi).
        payload = {
            "venue": name, "address": v.get("address") or "", "city": city,
            "province": v.get("province") or "", "zip": v.get("zip") or "",
            "country": "Italia", "status": "publish",
        }
        x = self._req("POST", "/tribe/events/v1/venues", json=payload)
        self.store.cache_set("venue", key, x["id"])
        return x["id"]

    def organizer_id(self, o: dict | None) -> int | None:
        if not o or not o.get("name"):
            return None
        key = norm(o["name"])
        cached = self.store.cache_get("org", key)
        if cached:
            return cached
        # come per i luoghi: solo cache locale, nessuna ricerca pesante sul sito
        payload = {"organizer": o["name"][:150], "status": "publish"}
        web = clean_url(o.get("website"))
        if web:
            payload["website"] = web
        mail = (o.get("email") or "").strip()
        if re.match(r"^[^@\s]+@[^@\s]+\.[a-z]{2,}$", mail, re.I):
            payload["email"] = mail
        if o.get("phone"):
            payload["phone"] = str(o["phone"])[:40]
        try:
            x = self._req("POST", "/tribe/events/v1/organizers", json=payload)
        except WordPressError as e:
            if "400" not in str(e):
                raise
            # un dato non valido (sito, email...) non deve bloccare l'evento: riprova col solo nome
            log.warning("organizzatore %r rifiutato (%s): riprovo col solo nome", o["name"], str(e)[:120])
            try:
                x = self._req("POST", "/tribe/events/v1/organizers",
                              json={"organizer": payload["organizer"], "status": "publish"})
            except WordPressError:
                return None
        self.store.cache_set("org", key, x["id"])
        return x["id"]

    # ------------------------------------------------------------------ eventi
    def find_existing(self, title: str, day: str) -> int | None:
        """Cerca sul sito un evento con titolo simile nello stesso giorno (anche inserito a mano)."""
        try:
            res = self._req("GET", "/tribe/events/v1/events", params={
                "start_date": f"{day} 00:00:00", "end_date": f"{day} 23:59:59",
                "per_page": 50,
            })
        except WordPressError as e:
            log.debug("ricerca eventi esistenti fallita: %s", e)
            return None
        for ev in res.get("events", []):
            if similar(ev.get("title", ""), title) > 0.8:
                return ev["id"]
        return None

    def create_event(self, payload: dict) -> dict:
        return self._req("POST", "/tribe/events/v1/events", json=payload)

    def update_event(self, event_id: int, payload: dict) -> dict:
        return self._req("POST", f"/tribe/events/v1/events/{event_id}", json=payload)

    def edit_link(self, post_id: int) -> str:
        return f"{self.st.wp_url}/wp-admin/post.php?post={post_id}&action=edit"
