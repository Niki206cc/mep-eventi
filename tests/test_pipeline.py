import io
import json
from datetime import date

import pytest
from PIL import Image

from app.config import Settings
from app.extract import find_links, parse_page
from app.images import Picture, pick_best
from app.llm import parse_json
from app.pipeline import Pipeline, Slot, plan_slots
from app.sources.municipium import MunicipiumSource
from app.sources.wp_valseriana import ValserianaSource

TODAY = date(2026, 11, 18)


def png(w, h):
    buf = io.BytesIO()
    Image.new("RGB", (w, h), (200, 30, 30)).save(buf, "PNG")
    return buf.getvalue()


class FakeResp:
    def __init__(self, content=b"", text="", js=None):
        self.content, self.text, self._js = content, text, js
        self.encoding = "utf-8"

    def json(self):
        return self._js


class FakeHttp:
    def __init__(self, routes):
        self.routes = routes

    def _find(self, url):
        for k, v in self.routes.items():
            if k in url:
                return v
        raise RuntimeError(f"404 {url}")

    def get(self, url, **kw):
        v = self._find(url)
        return v if isinstance(v, FakeResp) else FakeResp(content=v if isinstance(v, bytes) else b"")

    def get_json(self, url, **kw):
        return self._find(url)

    def get_text(self, url, **kw):
        return self._find(url)


@pytest.fixture
def st(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("EVENT_PAUSE", "0")
    return Settings()


# ---------------------------------------------------------------- date
def test_plan_singolo_and_past(st):
    ok, slots = plan_slots({"kind": "singolo", "occurrences": [{"date": "2026-12-12", "start_time": "20:45"}]}, TODAY, st)
    assert ok == "ok" and slots[0].wp_dates() == ("2026-12-12 20:45:00", "2026-12-12 22:45:00")
    assert plan_slots({"kind": "singolo", "occurrences": [{"date": "2026-10-01"}]}, TODAY, st)[0] == "past"


def test_plan_piu_date_filters_past_and_caps(st):
    occ = [{"date": f"2026-11-{d:02d}", "start_time": "21:00", "end_time": "23:00"} for d in range(10, 30)]
    ok, slots = plan_slots({"kind": "piu_date", "occurrences": occ}, TODAY, st)
    # serate consecutive -> un solo evento ancora in corso
    assert ok == "ok" and len(slots) == 1 and slots[0].start_day == date(2026, 11, 10)
    assert slots[0].wp_dates() == ("2026-11-10 21:00:00", "2026-11-29 23:00:00")
    occ = [{"date": f"2026-12-{d:02d}"} for d in range(1, 31, 2)]  # date non consecutive: eventi separati
    ok, slots = plan_slots({"kind": "piu_date", "occurrences": occ}, TODAY, st)
    assert ok == "ok" and len(slots) == st.max_occurrences and slots[0].start_day == date(2026, 12, 1)


def test_plan_periodo_and_recurring(st):
    ok, slots = plan_slots({"kind": "periodo", "occurrences": [{"date": "2026-12-07"}], "period_end": "2027-01-06"}, TODAY, st)
    assert ok == "ok" and slots[0].all_day and slots[0].wp_dates() == ("2026-12-07 00:00:00", "2027-01-06 23:59:59")
    assert plan_slots({"kind": "ricorrente", "occurrences": [{"date": "2026-12-01"}]}, TODAY, st)[0] == "recurring_skipped"


def test_slot_past_midnight():
    assert Slot(date(2026, 12, 31), date(2026, 12, 31), "22:00", "02:00").wp_dates()[1] == "2027-01-01 02:00:00"


# ---------------------------------------------------------------- estrazione
def test_parse_page_and_links():
    html = """<html><head><meta property="og:image" content="/up/loc.jpg"><title>X</title></head>
    <body><nav>menu</nav><article><h1>Concerto di Natale</h1>
    <p>Sabato 12 dicembre alle 20.45 nella chiesa parrocchiale di Clusone. Ingresso libero. """ + "testo " * 50 + """</p>
    <img src="/up/logo.png"><img src="/up/foto.jpg"><a href="/up/programma.pdf">programma</a>
    <a href="https://calendar.google.com/calendar/render?action=TEMPLATE&dates=20261212T194500Z/20261212T214500Z">cal</a>
    </article><a href="/eventi/123/festa">festa</a><a href="https://altro.it/eventi/9/x">no</a></body></html>"""
    p = parse_page(html, "https://www.comune.test.it/eventi/1/concerto")
    assert p["title"] == "Concerto di Natale"
    assert p["images"][0] == "https://www.comune.test.it/up/loc.jpg"
    assert "https://www.comune.test.it/up/foto.jpg" in p["images"] and not any("logo" in i for i in p["images"])
    assert p["pdfs"] == ["https://www.comune.test.it/up/programma.pdf"]
    assert "20261212T194500Z" in p["text"] and "menu" not in p["text"]
    assert find_links(html, "https://www.comune.test.it/eventi", r"/eventi/\d+/") == ["https://www.comune.test.it/eventi/123/festa"]


def test_parse_json_with_fences():
    assert parse_json('```json\n{"a": 1}\n```') == {"a": 1}
    assert parse_json('Ecco: {"a": 2} fine') == {"a": 2}


def test_pick_best_prefers_portrait_and_skips_small():
    small = Picture(b"a", "image/jpeg", 120, 120, "s")
    wide = Picture(b"b", "image/jpeg", 1200, 800, "w")
    poster = Picture(b"c", "image/jpeg", 900, 1270, "p")
    assert pick_best([small, wide, poster], 300).source_url == "p"
    assert pick_best([small], 300) is None


# ---------------------------------------------------------------- fonti
MUNI_LIST = [
    {"id": 1, "start_date": "2026-03-12", "end_date": "2026-03-12"},
    {"id": 2, "start_date": "2026-12-12", "end_date": "2026-12-12"},
]
MUNI_DETAIL = {
    "id": 2, "title": "Concerto di Natale", "content": "<p>Il coro si esibisce.</p>", "url": "https://x-api/event/2",
    "start_date": "2026-12-12", "end_date": "2026-12-12",
    "start_time": "2000-01-01T19:45:00Z", "start_time_with_timezone": "2010-01-01T20:45:00+01:00",
    "end_time": None, "address": "Via Roma 9, Clusone", "luogo": {"name": "Auditorium comunale"},
    "image": {"url": "/s3/20001/media/locandina.jpg", "i1440x1920": "/s3/1440x1920/s3/20001/media/locandina.jpg",
              "base_url": "http://municipium-images-production.s3-website-eu-west-1.amazonaws.com"},
    "has_image": True, "attachments": [{"url": "/s3/20001/allegati/programma.pdf"}], "costo": "Gratuito",
    "event_categories": [{"name": "Cultura"}],
}


def test_municipium_source():
    http = FakeHttp({"/api/site/v2/events/2": MUNI_DETAIL, "/api/site/v2/events": MUNI_LIST})
    src = MunicipiumSource({"id": "clusone", "api": "https://clusone-api.municipiumapp.it", "comune": "Clusone"}, http, TODAY)
    raws = src.fetch()
    assert len(raws) == 1
    r = raws[0]
    assert r.hints["start_time"] == "20:45" and r.hints["venue"] == "Auditorium comunale"
    assert r.image_urls[0] == "https://clusone-api.municipiumapp.it/s3/20001/media/locandina.jpg"
    assert r.pdf_urls == ["https://clusone-api.municipiumapp.it/s3/20001/allegati/programma.pdf"]
    assert "Costo: Gratuito" in r.text


def test_valseriana_source():
    post = {
        "id": 39993, "link": "https://www.valseriana.eu/eventi/christmas-yoga/",
        "title": {"rendered": "Christmas Yoga"}, "content": {"rendered": "<p>Corso gratuito</p>"},
        "_embedded": {
            "wp:featuredmedia": [{"source_url": "https://www.valseriana.eu/wp-content/uploads/christmas-yoga.jpg"}],
            "wp:term": [[{"taxonomy": "eventi_date", "name": "20261211"}, {"taxonomy": "eventi_date", "name": "20261204"}],
                        [{"taxonomy": "comuni", "name": "Onore", "slug": "onore"}]],
        },
    }
    old = {"id": 1, "link": "x", "title": {"rendered": "Vecchio"}, "content": {"rendered": ""},
           "_embedded": {"wp:term": [[{"taxonomy": "eventi_date", "name": "20250101"}]]}}
    http = FakeHttp({"/wp-json/wp/v2/eventi": [post, old]})
    raws = ValserianaSource({"id": "valseriana", "base_url": "https://www.valseriana.eu"}, http, TODAY).fetch()
    assert len(raws) == 1 and raws[0].hints["comune"] == "Onore"
    assert raws[0].hints["start_date"] == "2026-12-04" and raws[0].needs_page_fetch


# ---------------------------------------------------------------- pipeline completa (IA e WP finti)
class FakeLLM:
    def __init__(self, data):
        self.data = data
        self.calls = 0
        self.tokens_in = 0
        self.tokens_out = 0
        self.queue = []
        self.batch = False

    def analyze(self, raw, today, picture, pdf_text=""):
        self.calls += 1
        assert picture is not None and picture.portrait
        return self.data


class FakeWP:
    def __init__(self):
        self.events, self.media = [], []

    def check(self):
        pass

    def upload_media(self, data, filename, mime, title, alt, caption=""):
        self.media.append(filename)
        return 500

    def venue_id(self, v):
        return 10

    def organizer_id(self, o):
        return None

    def category_id(self, n):
        return 20

    def tag_id(self, n):
        return 30

    def find_existing(self, title, day):
        return None

    def create_event(self, payload):
        self.events.append(payload)
        return {"id": 1000 + len(self.events)}

    def update_event(self, i, payload):
        self.events.append(("update", i, payload))
        return {"id": i}

    def edit_link(self, i):
        return f"https://mep/wp-admin/post.php?post={i}"


def test_full_pipeline_creates_then_skips_and_dedups(st, tmp_path, monkeypatch):
    sources_file = tmp_path / "s.yaml"
    sources_file.write_text("sources:\n  - {id: clusone, type: municipium, api: 'https://clusone-api.municipiumapp.it', comune: Clusone, zona: Val Seriana, provincia: BG}\n")
    st.sources_file = sources_file
    monkeypatch.setattr("app.pipeline.telegram", lambda *a, **k: None)
    monkeypatch.setattr("app.pipeline.render_pdf", lambda http, url: (None, ""))

    ai = {"is_event": True, "title": "Concerto di Natale del coro", "kind": "singolo",
          "occurrences": [{"date": "2026-12-12", "start_time": "20:45", "end_time": None}],
          "venue": {"name": "Auditorium comunale", "address": "Via Roma 9", "city": "Clusone", "province": "BG"},
          "organizer": {"name": None}, "cost": "Ingresso libero", "category": "Musica e concerti",
          "excerpt": "Il coro in concerto.", "description_html": "<p>Testo</p><script>x</script>"}

    pl = Pipeline(st)
    pl.http = FakeHttp({"/api/site/v2/events/2": MUNI_DETAIL, "/api/site/v2/events": MUNI_LIST,
                        "locandina.jpg": png(800, 1130)})
    pl.llm = FakeLLM(ai)
    pl.wp = FakeWP()
    pl.run()
    assert len(pl.wp.events) == 1
    ev = pl.wp.events[0]
    assert ev["start_date"] == "2026-12-12 20:45:00" and ev["image"] == "500" and ev["status"] == "draft"
    assert "<script>" not in ev["description"] and "Fonte:" in ev["description"]
    assert ev["tags"] == [30] and ev["categories"] == [20] and ev["venue"] == 10

    # secondo giro: niente di nuovo, nessuna chiamata IA
    pl2 = Pipeline(st)
    pl2.http, pl2.llm, pl2.wp = pl.http, FakeLLM(ai), FakeWP()
    pl2.run()
    assert pl2.llm.calls == 0 and pl2.wp.events == []

    # stesso evento da un'altra fonte -> duplicato
    from app.models import RawEvent
    pl3 = Pipeline(st)
    pl3.http, pl3.llm, pl3.wp = pl.http, FakeLLM(ai), FakeWP()
    raw = RawEvent("valseriana", "Promoserio", "999", "https://www.valseriana.eu/eventi/x",
                   title="Concerto Natale", text="...", image_urls=["https://clusone-api.municipiumapp.it/s3/20001/media/locandina.jpg"],
                   hints={"comune": "Clusone"})
    assert pl3.process(raw, TODAY) is False
    assert pl3.report.skipped["duplicate"] == 1 and pl3.wp.events == []


def test_dry_run_prints(st, tmp_path, monkeypatch, capsys):
    sources_file = tmp_path / "s.yaml"
    sources_file.write_text("sources:\n  - {id: clusone, type: municipium, api: 'https://clusone-api.municipiumapp.it'}\n")
    st.sources_file = sources_file
    monkeypatch.setattr("app.pipeline.render_pdf", lambda http, url: (None, ""))
    pl = Pipeline(st, dry_run=True)
    pl.http = FakeHttp({"/api/site/v2/events/2": MUNI_DETAIL, "/api/site/v2/events": MUNI_LIST, "locandina.jpg": png(800, 1130)})
    pl.llm = FakeLLM({"is_event": True, "title": "T", "kind": "singolo", "occurrences": [{"date": "2026-12-12"}]})
    pl.run()
    out = json.loads(capsys.readouterr().out)
    assert out["slots"] == [["2026-12-12 00:00:00", "2026-12-12 23:59:59"]]


def test_siscom_relative_images_and_class_fallback():
    html = """<html><body><div class="page-header-wrapper"><div class="container">
    <h1>Mostra filatelica</h1><p>Dal 5 all'8 dicembre nella sala civica di Songavazzo una mostra di francobolli.</p>
    <p>Aperta dalle 10 alle 18, ingresso libero, a cura del circolo filatelico locale, con annullo speciale.</p>
    <img src="http://../../portals/1757/SiscomImmaginiNews/mostra.webp">
    <img src="https://maps.googleapis.com/maps/api/staticmap?center=1,2"></div></div></body></html>"""
    p = parse_page(html, "https://www.comune.songavazzo.bg.it/Dettaglionews?IDNews=1")
    assert "francobolli" in p["text"]
    assert p["images"] == ["https://www.comune.songavazzo.bg.it/portals/1757/SiscomImmaginiNews/mostra.webp"]


def test_web_endpoints(st, tmp_path, monkeypatch):
    import threading, urllib.request, base64
    from http.server import ThreadingHTTPServer
    from app.web import App, make_handler
    from app.store import Store
    sf = tmp_path / "s.yaml"
    sf.write_text("sources:\n  - {id: clusone, type: municipium, api: 'x', name: Comune di Clusone}\n")
    st.sources_file = sf
    s = Store(st.data_dir)
    rid = s.start_run("test")
    s.save("clusone", "1", url="u", title="Concerto", status="created", wp_ids=[5], event_date="2026-12-12", city="Clusone")
    s.finish_run(rid, "ok", created=1, per_source={"clusone": {"trovati": 3, "nuovi": 1, "errori": 0}}, report="<b>ok</b>")
    calls = []
    st.web_password = "pw"
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(App(st, lambda src, dry: calls.append((src, dry)) or True)))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}"
    auth = {"Authorization": "Basic " + base64.b64encode(b"admin:pw").decode()}
    def get(p, h=auth):
        return urllib.request.urlopen(urllib.request.Request(base + p, headers=h))
    with pytest.raises(urllib.error.HTTPError):
        get("/api/status", {})
    assert b"MEP Eventi" in get("/").read()
    stt = json.loads(get("/api/status").read())
    assert stt["counts"]["by_status"]["created"] == 1 and stt["last_run"]["per_source"]["clusone"]["trovati"] == 3
    items = json.loads(get("/api/items?status=created").read())
    assert items[0]["wp_ids"] == [5]
    req = urllib.request.Request(base + "/api/run", data=b'{"source":"clusone","dry":true}', headers=auth | {"Content-Type": "application/json"}, method="POST")
    assert json.loads(urllib.request.urlopen(req).read())["started"] and calls == [("clusone", True)]
    srv.shutdown()


def test_wordpress_circuit_breaker(st, monkeypatch):
    import requests as rq
    from app.store import Store
    from app.wordpress import SiteDownError, WordPress, WordPressError
    st.wp_request_delay = 0
    wp = WordPress(st, Store(st.data_dir))
    calls = []
    def boom(*a, **k):
        calls.append(1)
        raise rq.Timeout("lento")
    monkeypatch.setattr(wp.s, "request", boom)
    with pytest.raises(WordPressError):
        wp._req("GET", "/x")
    with pytest.raises(WordPressError):
        wp._req("GET", "/x")
    with pytest.raises(SiteDownError):
        wp._req("GET", "/x")
    assert len(calls) == 3


def test_wp_rest_source():
    from app.sources.wp_rest import WpRestSource
    post = {"id": 7, "link": "https://www.turismovallecamonica.it/eventi/notturna/", "title": {"rendered": "Notturna"},
            "content": {"rendered": "<p>21 novembre 2026</p>"},
            "_embedded": {"wp:featuredmedia": [{"source_url": "https://x/i.jpg"}],
                          "wp:term": [[{"taxonomy": "localita", "name": "Montecampione"}], [{"taxonomy": "tipologie", "name": "Natura"}]]}}
    http = FakeHttp({"/wp-json/wp/v2/eventi": [post]})
    raws = WpRestSource({"id": "tvc", "base_url": "https://www.turismovallecamonica.it", "place_taxonomy": "localita",
                         "category_taxonomies": ["tipologie"], "zona": "Valle Camonica"}, http, TODAY).fetch()
    assert raws[0].hints["comune"] == "Montecampione" and raws[0].hints["categorie_fonte"] == ["Natura"]
    assert raws[0].image_urls == ["https://x/i.jpg"] and raws[0].needs_page_fetch


def test_wp_rest_acf_poster():
    from app.sources.wp_rest import WpRestSource
    post = {"id": 9, "link": "https://altobrembo.it/evento/x/", "title": {"rendered": "Torneo"}, "content": {"rendered": "<p>Gara</p>"},
            "acf": {"locandina": {"url": "https://altobrembo.it/loc.jpeg", "mime_type": "image/jpeg"}, "data_evento": "20261205", "vuoto": ""},
            "_embedded": {"wp:featuredmedia": [{"source_url": "https://altobrembo.it/feat.jpg"}]}}
    raws = WpRestSource({"id": "ab", "base_url": "https://altobrembo.it"}, FakeHttp({"/wp-json/wp/v2/eventi": [post]}), TODAY).fetch()
    assert raws[0].image_urls[0] == "https://altobrembo.it/loc.jpeg" and "data_evento: 20261205" in raws[0].text


def test_pdf_only_from_content_and_skip_listino():
    html = """<html><body><header><a href="/up/LISTINO-CO-MARKETING-2026.pdf">listino</a></header>
    <article><h1>Festa</h1><p>""" + "testo evento " * 40 + """</p><a href="/up/programma-festa.pdf">programma</a>
    <a href="/up/informativa-privacy.pdf">privacy</a></article><footer><a href="/up/altro.pdf">x</a></footer></body></html>"""
    p = parse_page(html, "https://visitlakeiseo.info/eventi/festa/")
    assert p["pdfs"] == ["https://visitlakeiseo.info/up/programma-festa.pdf"]


def test_shrink_for_llm_reduces_size():
    import io
    from PIL import Image
    from app.images import Picture, shrink_for_llm
    buf = io.BytesIO(); Image.new("RGB", (1200, 1600), "white").save(buf, "JPEG")
    pic = Picture(buf.getvalue(), "image/jpeg", 1200, 1600, "http://x/a.jpg")
    small = shrink_for_llm(pic, 1000)
    assert max(small.width, small.height) == 1000 and small.source_url == pic.source_url
    assert shrink_for_llm(small, 1000) is small


def test_consecutive_days_become_one_event():
    from datetime import date
    from app.config import Settings
    from app.pipeline import plan_slots
    st = Settings()
    data = {"kind": "piu_date", "occurrences": [
        {"date": "2026-12-12", "start_time": "09:00"}, {"date": "2026-12-13"}, {"date": "2026-12-14"},
        {"date": "2026-12-15"}, {"date": "2026-12-16", "end_time": "18:00"},
        {"date": "2026-12-20", "start_time": "21:00"}]}
    status, slots = plan_slots(data, date(2026, 12, 1), st)
    assert status == "ok" and len(slots) == 2
    assert slots[0].wp_dates() == ("2026-12-12 09:00:00", "2026-12-16 18:00:00")
    assert (slots[1].start_day, slots[1].end_day) == (date(2026, 12, 20), date(2026, 12, 20))
    # evento già iniziato ma ancora in corso resta
    status, slots = plan_slots(data, date(2026, 12, 14), st)
    assert slots[0].start_day == date(2026, 12, 12)


def test_batch_mode_queues_then_uses_cached_result(st, monkeypatch):
    from app.llm import LLM, Deferred
    from app.models import RawEvent
    from app.store import Store
    store = Store(st.data_dir)
    llm = LLM(st, store, batch=True)
    raw = RawEvent(source_id="s", source_name="S", uid="1", url="http://x", title="Sagra", text="testo",
                   image_urls=[], pdf_urls=[], hints={})
    import pytest
    with pytest.raises(Deferred):
        llm.analyze(raw, TODAY, None)
    assert len(llm.queue) == 1
    with pytest.raises(Deferred):          # non accoda due volte la stessa scheda
        llm.analyze(raw, TODAY, None)
    assert len(llm.queue) == 1
    cid, key, params = llm.queue[0]
    assert len(cid) <= 64 and params["model"] and params["messages"]
    store.llm_add_batch("b1", [(cid, key)])
    llm.queue.clear()
    with pytest.raises(Deferred):          # in attesa: non riaccoda
        llm.analyze(raw, TODAY, None)
    assert not llm.queue
    store.llm_cache_put(key, '{"is_event": true, "title": "Sagra"}')
    assert llm.analyze(raw, TODAY, None)["title"] == "Sagra"


def test_batch_cap_does_not_block_cached(st, monkeypatch):
    import pytest
    from app.llm import LLM, Deferred
    from app.models import RawEvent
    from app.store import Store
    monkeypatch.setattr(st, "llm_max_calls", 1)
    store = Store(st.data_dir)
    llm = LLM(st, store, batch=True)
    mk = lambda i: RawEvent(source_id="s", source_name="S", uid=str(i), url="u", title=f"E{i}", text="t")
    for i in (1, 2):
        with pytest.raises(Deferred):
            llm.analyze(mk(i), TODAY, None)
    assert len(llm.queue) == 1                      # il secondo non entra: tetto raggiunto
    store.llm_cache_put("s|3|E3", '{"is_event": true}')
    assert llm.analyze(mk(3), TODAY, None)["is_event"]   # i risultati già pronti si usano comunque


def test_source_footer_credit():
    from app.pipeline import source_footer
    h = source_footer("www.valseriana.eu (Promoserio)", "https://www.valseriana.eu/eventi/x/")
    assert '>www.valseriana.eu</a> (Promoserio)</em>' in h and 'href="https://www.valseriana.eu/eventi/x/"' in h
    assert source_footer("Comune di Clusone", "u").count("</a></em>") == 1


def test_clean_url_for_organizer():
    from app.wordpress import clean_url
    assert clean_url("www.museo.it") == "https://www.museo.it"
    assert clean_url("https://x.it/pagina") == "https://x.it/pagina"
    assert clean_url("Facebook Pro Loco") is None and clean_url("non disponibile") is None and clean_url(None) is None


def test_purge_keeps_running_long_events(st):
    from app.store import Store
    s = Store(st.data_dir)
    s.save("a", "lunga", title="Mostra", status="created", event_date="2026-01-01", event_end="2099-01-01")
    s.save("a", "finita", title="Sagra", status="created", event_date="2020-01-01", event_end="2020-01-02")
    s.save("a", "vecchia", title="Senza fine", status="created", event_date="2020-01-01")
    s.purge()
    assert s.get("a", "lunga") and not s.get("a", "finita") and not s.get("a", "vecchia")


def test_same_event_cross_source():
    from app.wordpress import same_event
    yes = [("Aperitivi letterari in biblioteca a Darfo Boario Terme", "Aperitivi letterari alla Biblioteca di Darfo", "Darfo Boario Terme"),
           ("Pastorelle di Natale con la Banda Cittadina a Darfo Boario Terme", "Pastorelle di Natale a Darfo Boario Terme", "Darfo Boario Terme"),
           ("Sabati Legosi: gioco creativo con i mattoncini in biblioteca a Sale Marasino", "Sabati Legosi: gioco creativo con i mattoncini a Sale Marasino", "Sale Marasino"),
           ("Voci di Natale, concerto all'Auditorium Modernissimo di Nembro", "Voci di Natale – Tempus Nativitatis al Modernissimo di Nembro", "Nembro")]
    no = [("Babbo Natale in Roller a Sarnico", "La Lettera di Natale con il Battello a Sarnico", "Sarnico"),
          ("Concerto di Natale del Coro Alpino", "Concerto di Natale della Banda Cittadina", "Clusone"),
          ("Laboratorio creativo di Natale per bambini a Sarnico", "Babbo Natale in Roller a Sarnico", "Sarnico")]
    assert all(same_event(a, b, c) for a, b, c in yes)
    assert not any(same_event(a, b, c) for a, b, c in no)
