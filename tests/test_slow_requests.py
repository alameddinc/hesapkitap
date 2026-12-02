"""Yavaş istek kaydı (app/slow_requests.py, yetenek "slow_requests"): eşik altı kaydedilmez, üstü uç kalıbıyla
kaydedilir (ham adres / sorgu dizgisi sızmaz), uzun uçlar yüksek eşikle, akış ve dosya yanıtı bozulmaz, tablo kırpılır,
yönetici ucu yetki ister; GET /api/admin/official-prices önbelleği ikinci çağrıda hesaplamaz. Veriler uydurma."""
import logging
import time

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.testclient import TestClient

from app import slow_requests, system
from tests.test_book import _member, owner  # noqa: F401 - fixture


@pytest.fixture(autouse=True)
def _clean():
    slow_requests._buf.clear()
    yield
    slow_requests._buf.clear()


def _rows():
    slow_requests.flush()
    with system.connect() as c:
        return [dict(r) for r in c.execute("SELECT * FROM slow_requests ORDER BY id")]


def _mini(tmp_path=None):
    a = FastAPI()

    @a.middleware("http")
    async def gate(request: Request, call_next):  # uca varmadan dönen yanıt (oturum katmanı gibi)
        if request.headers.get("x-kes"):
            time.sleep(0.06)
            return JSONResponse({"detail": "yok"}, status_code=401)
        return await call_next(request)

    a.add_middleware(slow_requests.SlowLog)

    @a.get("/hizli")
    def hizli():
        return {"ok": True}

    @a.post("/kalemler/{kalem_id}/onayla")
    def onayla(kalem_id: int):
        time.sleep(0.06)
        return {"id": kalem_id}

    def oku():
        time.sleep(0.06)
        return {"ok": True}

    oku.heavy = True  # main._heavy'nin koyduğu işaret
    a.post("/belge/oku")(oku)

    @a.get("/akis")
    def akis():
        def parcalar():
            for i in range(5):
                time.sleep(0.02)
                yield f"parça-{i};".encode()
        return StreamingResponse(parcalar(), media_type="text/plain")

    @a.get("/dosya")
    def dosya():
        time.sleep(0.06)
        return FileResponse(str(tmp_path / "ornek.bin"))

    @a.get("/patla")
    def patla():
        time.sleep(0.06)
        raise RuntimeError("uydurma hata")

    return TestClient(a, raise_server_exceptions=False)


def test_below_threshold_not_recorded(monkeypatch):
    monkeypatch.setenv("HESAPKITAP_SLOW_MS", "5000")
    c = _mini()
    assert c.get("/hizli").json() == {"ok": True}
    assert c.post("/kalemler/7/onayla").status_code == 200  # 60 ms < 5 sn
    assert slow_requests.pending() == 0 and _rows() == []


def test_above_threshold_records_template_only(monkeypatch, caplog):
    monkeypatch.setenv("HESAPKITAP_SLOW_MS", "30")
    c = _mini()
    with caplog.at_level(logging.WARNING, logger="hesapkitap.slow"):
        assert c.post("/kalemler/424242/onayla?not=gizli-kelime&kart=9999", json={"aciklama": "gizli-govde"},
                      headers={"X-Ozel": "gizli-baslik"}).json() == {"id": 424242}
        assert c.get("/hizli?x=1").status_code == 200  # hızlı: kayıt yok
    rows = _rows()
    assert len(rows) == 1
    r = rows[0]
    assert (r["method"], r["path"], r["status"], r["long"]) == ("POST", "/kalemler/{kalem_id}/onayla", 200, 0)
    assert r["ms"] >= 30 and r["first_ms"] is not None and r["first_ms"] <= r["ms"] and r["at"][:2] == "20"
    assert set(r) == {"id", "at", "method", "path", "status", "ms", "first_ms", "long"}  # kullanıcı / adres sütunu yok
    blob = repr(rows) + caplog.text
    for sizinti in ("424242", "gizli", "9999", "not="):
        assert sizinti not in blob, sizinti
    assert "yavaş istek: POST /kalemler/{kalem_id}/onayla" in caplog.text


def test_unmatched_and_early_response(monkeypatch):
    monkeypatch.setenv("HESAPKITAP_SLOW_MS", "30")
    c = _mini()
    assert c.post("/kalemler/55/onayla?a=b", headers={"X-Kes": "1"}).status_code == 401  # uç çalışmadı: kalıp yeniden eşlenir
    assert c.get("/boyle/bir/yol-yok/31337?q=gizli", headers={"X-Kes": "1"}).status_code == 401
    rows = _rows()
    assert [(r["method"], r["path"], r["status"]) for r in rows] == [("POST", "/kalemler/{kalem_id}/onayla", 401),
                                                                     ("GET", "-", 401)]
    assert "31337" not in repr(rows) and "yol-yok" not in repr(rows)


def test_unknown_method_not_written():
    assert slow_requests.describe({"type": "http", "method": "UYDURMA-YONTEM", "path": "/x"})[:2] == ("?", "-")


def test_long_endpoints_use_higher_threshold(monkeypatch):
    monkeypatch.setenv("HESAPKITAP_SLOW_MS", "30")
    c = _mini()
    assert c.post("/belge/oku").status_code == 200  # 60 ms: olağan eşiğin üstünde ama uzun uç eşiğinin (30 sn) altında
    assert _rows() == []
    monkeypatch.setenv("HESAPKITAP_SLOW_LONG_MS", "40")
    assert c.post("/belge/oku").status_code == 200
    rows = _rows()
    assert [(r["path"], r["long"]) for r in rows] == [("/belge/oku", 1)]
    assert slow_requests.describe({"type": "http", "method": "GET", "path": "/y", "route": type(
        "R", (), {"path": "/api/settings/backup/{name}", "endpoint": None})()}) == ("GET", "/api/settings/backup/{name}", True)


def test_real_heavy_endpoints_are_marked(client):
    from app.api.main import app

    by_path = {(r.path, tuple(sorted(r.methods or ()))): r for r in app.routes if hasattr(r, "endpoint")}
    for path in ("/api/statements/upload", "/api/receipts/parse", "/api/documents/parse", "/api/bank-import/preview"):
        assert getattr(by_path[(path, ("POST",))].endpoint, "heavy", False) is True, path
    assert not getattr(by_path[("/api/accounts", ("GET",))].endpoint, "heavy", False)


def test_streaming_and_file_responses_intact(monkeypatch, tmp_path):
    monkeypatch.setenv("HESAPKITAP_SLOW_MS", "30")
    data = bytes(range(256)) * 300
    (tmp_path / "ornek.bin").write_bytes(data)
    c = _mini(tmp_path)
    r = c.get("/akis")
    assert r.status_code == 200 and r.text == "".join(f"parça-{i};" for i in range(5))
    f = c.get("/dosya")
    assert f.status_code == 200 and f.content == data and f.headers["content-length"] == str(len(data))
    rows = {r["path"]: r for r in _rows()}
    assert set(rows) == {"/akis", "/dosya"}
    assert rows["/akis"]["first_ms"] < rows["/akis"]["ms"]  # yanıt erken başladı, akış sürdü


def test_exception_is_recorded_and_propagates(monkeypatch):
    monkeypatch.setenv("HESAPKITAP_SLOW_MS", "30")
    assert _mini().get("/patla").status_code == 500
    assert [(r["path"], r["status"]) for r in _rows()] == [("/patla", 500)]


def test_disabled_with_zero(monkeypatch):
    monkeypatch.setenv("HESAPKITAP_SLOW_MS", "0")
    assert _mini().post("/kalemler/1/onayla").status_code == 200
    assert _rows() == []
    monkeypatch.setenv("HESAPKITAP_SLOW_MS", "bozuk")
    assert slow_requests.threshold_ms() == 2000


def test_table_is_bounded_and_old_rows_dropped(monkeypatch):
    monkeypatch.setattr(slow_requests, "KEEP", 5)
    for i in range(12):
        slow_requests.record("GET", "/api/ornek", 200, 2000 + i)
    rows = _rows()
    assert [r["ms"] for r in rows] == [2007, 2008, 2009, 2010, 2011]
    slow_requests.record("GET", "/api/eski", 200, 2500, at=time.time() - (slow_requests.KEEP_DAYS + 1) * 86400)
    slow_requests.record("GET", "/api/yeni", 200, 2600)
    assert "/api/eski" not in {r["path"] for r in _rows()}


def test_flush_failure_keeps_buffer(monkeypatch):
    slow_requests.record("GET", "/api/ornek", 200, 2100)
    real = system.connect

    def kilitli(*a, **kw):
        import sqlite3

        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(system, "connect", kilitli)
    with pytest.raises(Exception):
        slow_requests.flush()
    assert slow_requests.pending() == 1  # kaybolmadı
    monkeypatch.setattr(system, "connect", real)
    assert len(_rows()) == 1 and slow_requests.pending() == 0


def test_summary_groups_by_path():
    now = time.time()
    for ms, st, ago in ((2100, 200, 30), (9000, 200, 20), (3000, 503, 10)):
        slow_requests.record("GET", "/api/ornek/{id}", st, ms, first_ms=ms - 5, at=now - ago)
    slow_requests.record("POST", "/api/belge/oku", 200, 45000, first_ms=44000, long=True, at=now - 5)
    slow_requests.record("GET", "/api/cok-eski", 200, 4000, at=now - 10 * 86400)
    s = slow_requests.summary(7)
    assert (s["threshold_ms"], s["long_threshold_ms"], s["days"], s["total"]) == (2000, 30000, 7, 4)
    a, b = s["paths"]
    assert a == {"method": "GET", "path": "/api/ornek/{id}", "long": False, "count": 3, "p50_ms": 3000, "max_ms": 9000,
                 "first_p50_ms": 2995, "last_at": a["last_at"], "last_status": 503}
    assert (b["path"], b["long"], b["count"], b["max_ms"]) == ("/api/belge/oku", True, 1, 45000)
    assert s["recent"][0]["path"] == "/api/belge/oku" and s["recent"][0]["long"] is True
    assert slow_requests.summary(30)["total"] == 5


def test_loop_watch_records_stalled_event_loop(monkeypatch, caplog):
    import asyncio

    monkeypatch.setenv("HESAPKITAP_SLOW_MS", "40")

    async def senaryo():
        watch = asyncio.create_task(slow_requests.loop_watch(interval=0.02))
        await asyncio.sleep(0.07)           # döngü boşta: kayıt yok
        assert slow_requests.pending() == 0
        time.sleep(0.12)                    # döngüyü kilitleyen eşzamanlı iş (kilitli veritabanını beklemek gibi)
        await asyncio.sleep(0.05)
        watch.cancel()

    with caplog.at_level(logging.WARNING, logger="hesapkitap.slow"):
        asyncio.run(senaryo())
    rows = _rows()
    assert [(r["method"], r["path"], r["status"]) for r in rows] == [("-", slow_requests.LOOP_PATH, 0)]
    assert 40 <= rows[0]["ms"] < 1000 and "olay döngüsü" in caplog.text


def test_lifespan_starts_and_stops_loop_watch(client, monkeypatch):
    started = []

    async def sahte(interval: float = 0.5):
        import asyncio

        started.append(1)
        await asyncio.sleep(3600)

    monkeypatch.setattr(slow_requests, "loop_watch", sahte)
    with client:
        assert client.get("/api/auth/status").status_code == 200
    assert started == [1]


# ---------------------------------------------------------------- gerçek uygulama

def test_real_app_records_route_template(client, monkeypatch):
    monkeypatch.setattr(slow_requests, "threshold_ms", lambda: 0.0001)  # her istek "yavaş"
    assert client.post("/api/accounts", json={"name": "Örnek Banka", "kind": "banka", "balance": 1500}).status_code == 200
    got = client.get("/api/accounts?ara=gizli-kelime")
    assert got.status_code == 200
    assert client.delete("/api/accounts/987654?neden=gizli-kelime").status_code in (200, 204, 404)
    assert client.get("/api/boyle-bir-uc-yok/987654").status_code == 404
    rows = _rows()
    seen = {(r["method"], r["path"]) for r in rows}
    assert ("POST", "/api/accounts") in seen and ("GET", "/api/accounts") in seen
    assert ("DELETE", "/api/accounts/{aid}") in seen and ("GET", "-") in seen
    blob = repr(rows)
    assert "gizli" not in blob and "987654" not in blob and "?" not in "".join(r["path"] for r in rows)
    assert "Örnek" not in blob


def test_admin_endpoint_requires_admin(owner, monkeypatch):  # noqa: F811
    from app.api.main import app

    assert TestClient(app).get("/api/admin/slow-requests").status_code == 401   # oturumsuz
    uye = _member(owner, "uye")
    assert uye.get("/api/admin/slow-requests").status_code == 403               # yönetici değil
    slow_requests.record("GET", "/api/net-worth", 200, 4200, first_ms=4190)
    r = owner.get("/api/admin/slow-requests?days=3")
    assert r.status_code == 200
    out = r.json()
    assert out["days"] == 3 and out["total"] == 1
    assert out["paths"][0] | {"last_at": None} == {"method": "GET", "path": "/api/net-worth", "long": False, "count": 1,
                                                    "p50_ms": 4200, "max_ms": 4200, "first_p50_ms": 4190,
                                                    "last_at": None, "last_status": 200}
    assert owner.get("/api/admin/slow-requests?days=999").status_code == 422
    assert "slow_requests" in owner.get("/api/meta").json()["capabilities"]


def test_slowlog_is_outermost_on_app():
    from app.api.main import app

    assert app.user_middleware[0].cls is slow_requests.SlowLog  # isteğin bütün süresini (CORS dahil) ölçer


# ---------------------------------------------------------------- /api/admin/official-prices önbelleği

def test_official_prices_cached(owner, monkeypatch):  # noqa: F811
    from app import community_prices, product_groups
    from app.api import main

    main._admin_prices_cache.clear()
    calls = {"q": 0, "d": 0}
    real_q, real_d = product_groups.quality, community_prices.disagreements

    def q():
        calls["q"] += 1
        return real_q()

    def d(*a, **kw):
        calls["d"] += 1
        return real_d(*a, **kw)

    monkeypatch.setattr(product_groups, "quality", q)
    monkeypatch.setattr(community_prices, "disagreements", d)
    a = owner.get("/api/admin/official-prices").json()
    b = owner.get("/api/admin/official-prices").json()
    assert calls == {"q": 1, "d": 1}                                   # ikinci çağrı hesaplamadı
    assert a["cached_at"] == b["cached_at"] and a["cache_ttl_s"] == 600
    assert a["grouping_quality"] == b["grouping_quality"] and a["disagreements"] == b["disagreements"] == []
    assert {"configured", "last_day", "rows", "grouping_quality", "disagreements"} <= set(a)  # eski alanlar yerinde
    owner.get("/api/admin/official-prices?fresh=1")
    assert calls == {"q": 2, "d": 2}                                   # istenirse yeniden
    monkeypatch.setattr(main, "ADMIN_PRICES_TTL", 0.0)
    owner.get("/api/admin/official-prices")
    assert calls == {"q": 3, "d": 3}                                   # süresi dolunca yeniden


def test_disagreements_reads_only_candidate_pairs(client):
    """Resmî fiyat yalnız yeterli katkısı olan (zincir, grup) için okunur; sonuç aynı."""
    from datetime import date, timedelta

    from app import community_prices as cp

    today = date.today()
    with system.connect() as c:
        for back in (0, 1, 2, 3):
            day = (today - timedelta(days=back)).isoformat()
            for who in ("k1", "k2", "k3"):
                c.execute("INSERT INTO community_prices (chain, group_key, name_norm, unit_price, day, contributor) "
                          "VALUES ('Örnek Market', 'sut|1l', 'sut 1 l', 60, ?, ?)", (day, who))
            c.execute("INSERT INTO community_prices (chain, group_key, name_norm, unit_price, day, contributor) "
                      "VALUES ('Örnek Market', 'un|1kg', 'un 1 kg', 90, ?, 'k1')", (day,))  # tek kişi: aday değil
            for i, (g, p) in enumerate((("sut|1l", 40.0), ("sut|1l", 40.0), ("un|1kg", 30.0), ("cay|1kg", 200.0))):
                c.execute("INSERT INTO official_prices (chain, group_key, title, price, day, depot_id) "
                          "VALUES ('Örnek Market', ?, ?, ?, ?, ?)", (g, f"Örnek ürün {i}", p, day, str(i)))
    got = cp.disagreements()
    assert [(x["chain"], x["group_key"], x["days"], x["community"], x["official"], x["pct"]) for x in got] == [
        ("Örnek Market", "sut|1l", 4, 60.0, 40.0, 50.0)]
