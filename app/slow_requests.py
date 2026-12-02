"""Yavaş istek kaydı (yetenek "slow_requests"): hangi uç ne kadar sürdü — "sunucu zamanında yanıt vermedi" şikâyetinde
hangi sayfanın yavaş olduğunu ölçebilmek için.

Ne kaydedilir: yöntem, UÇ KALIBI ("/api/recurring/{rid}/confirm"), durum kodu, süre (ms), yanıtın başlamasına kadar geçen
süre (first_ms) ve zaman. Yalnız eşiği aşan istekler.
Ne kaydedilmez: ham adres (kimlikler kalıpta "{id}" olarak kalır), sorgu dizgisi, gövde, başlık, kullanıcı, IP. Kalıbı
bulunamayan istek (eşleşen uç yok) "-" olarak yazılır; ham yol hiçbir zaman yazılmaz.

Eşikler (ortam değişkeni, milisaniye):
    HESAPKITAP_SLOW_MS        olağan uçlar (2000; 0 = kayıt kapalı)
    HESAPKITAP_SLOW_LONG_MS   doğası gereği uzun uçlar (30000): belge okuma / yükleme (_heavy ile sarılı uçlar) ve
                              LONG_PREFIXES (yedek, dışa aktarım). Bunlar "long" işaretiyle ayrı görünür.

Süre: isteğin ara katmana girişinden yanıtın son parçasının gönderilmesine kadar (iş parçacığı havuzunda sıra bekleme,
veritabanı kilidi beklemesi ve yanıtın istemciye akması dahil). first_ms ≪ ms ise süre sunucuda değil, yanıt
gönderilirken (büyük dosya, yavaş bağlantı) geçmiştir. status 0: yanıt hiç başlamadı (istemci koptu / iptal).

Yazma isteği yavaşlatmaz: kayıt bellekteki tampona eklenir, arka plan iş parçacığı FLUSH_SEC'te bir toplu yazar
(testlerde iş parçacığı yok; flush() elle, yönetici ucu okumadan önce de boşaltır). Veritabanı kilitliyse kayıt
tamponda kalır, sonraki turda yeniden denenir. Tablo şişmez: son KEEP satır ve KEEP_DAYS gün tutulur.
Ayrıca her yavaş istek "hesapkitap.slow" günlüğüne bir satır basar.

Olay döngüsü takılması (loop_watch): tek işçide olay döngüsü kilitlenirse (ör. oturum katmanı kilitli veritabanını
beklerken) o sırada gelen istekler sunucuya girmeden soket kuyruğunda bekler; ara katman onların beklemesini göremez.
Bu yüzden döngünün kendisi de ölçülür: yarım saniyede bir uyanan görev, eşikten uzun gecikirse yöntem "-", uç
"(olay döngüsü)" satırı yazar (ms = döngünün takıldığı süre). Bu satır varsa yavaşlık tek bir uçta değil, sunucunun
bütününde yaşanmıştır.
"""
import asyncio
import logging
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from statistics import median

from app import system

log = logging.getLogger("hesapkitap.slow")

KEEP = 5000              # tabloda en çok satır
KEEP_DAYS = 30
FLUSH_SEC = 5.0
BUFFER_MAX = 1000        # yazılamazsa (kilit, disk) bellek şişmesin
RECENT = 50              # yönetici ucunda son kayıtlar
METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"})
# _heavy ile sarılı olmayan ama doğası gereği uzun süren uçlar (büyük dosya üretir / indirir)
LOOP_PATH = "(olay döngüsü)"   # loop_watch satırının "ucu"
LONG_PREFIXES = ("/api/settings/backup", "/api/settings/export", "/api/receipts/export")


def _env_ms(name: str, default: int) -> int:
    try:
        return max(0, int(float(os.environ.get(name, default))))
    except ValueError:
        return default


def threshold_ms() -> int:
    return _env_ms("HESAPKITAP_SLOW_MS", 2000)


def long_threshold_ms() -> int:
    return max(_env_ms("HESAPKITAP_SLOW_LONG_MS", 30000), threshold_ms())


def _utc(ts: float | None = None) -> str:
    return datetime.fromtimestamp(ts if ts is not None else time.time(), timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


# ---------------------------------------------------------------- uç kalıbı

def _route(scope, path: str | None, root_path: str | None):
    """İsteğin eşleştiği uç (route). Yönlendirici eşleşince scope["route"] dolar; istek uca varmadan döndüyse (ara
    katmandaki 401/503 …) uçlar burada yeniden eşlenir (yalnız yavaş istekte çalışır)."""
    route = scope.get("route")
    if route is not None and getattr(route, "path", None):
        return route
    from starlette.routing import Match

    app = scope.get("app")
    routes = getattr(getattr(app, "router", None), "routes", None) or []
    probe = {**scope, "path": path if path is not None else scope.get("path", ""),
             "root_path": root_path if root_path is not None else scope.get("root_path", "")}
    for r in routes:
        try:
            if r.matches(probe)[0] == Match.FULL and getattr(r, "path", None):
                return r
        except Exception:  # noqa: BLE001 - kayıt hiçbir şeyi bozmaz
            continue
    return None


def describe(scope, path: str | None = None, root_path: str | None = None) -> tuple[str, str, bool]:
    """(yöntem, uç kalıbı, uzun mu). Kalıp yoksa "-": ham yol yazılmaz."""
    method = scope.get("method") if scope.get("method") in METHODS else "?"
    route = _route(scope, path, root_path)
    tpl = (getattr(route, "path", None) or "-")[:120]
    long = bool(getattr(getattr(route, "endpoint", None), "heavy", False)) or tpl.startswith(LONG_PREFIXES)
    return method, tpl, long


# ---------------------------------------------------------------- tampon ve toplu yazma

_buf: list[tuple[str, tuple]] = []
_lock = threading.Lock()
_thread: threading.Thread | None = None


def _auto() -> bool:
    return "PYTEST_CURRENT_TEST" not in os.environ


def record(method: str, path: str, status: int, ms: float, first_ms: float | None = None, long: bool = False,
           at: float | None = None) -> None:
    """Bir yavaş isteği günlüğe ve tampona yaz (hızlı; veritabanına arka planda). Hata fırlatmaz."""
    if path == LOOP_PATH:
        log.warning("olay döngüsü %d ms takıldı (bu sürede hiçbir istek işlenmedi)", ms)
    else:
        log.warning("yavaş istek: %s %s → %s, %d ms%s", method, path, status or "-", ms, " (uzun uç)" if long else "")
    row = (_utc(at), method, path, int(status or 0), int(ms), int(first_ms) if first_ms is not None else None, int(long))
    with _lock:
        if len(_buf) >= BUFFER_MAX:
            return
        _buf.append((system._path(), row))
    if _auto():
        _start()


def observe(scope, status: int, ms: float, first_ms: float | None, path: str | None = None,
            root_path: str | None = None) -> None:
    """Ara katman, süresi olağan eşiği aşan istek için çağırır: uzun uçsa yüksek eşiğe bakılır."""
    method, tpl, long = describe(scope, path, root_path)
    if long and ms < long_threshold_ms():
        return
    record(method, tpl, status, ms, first_ms, long)


def _start() -> None:
    global _thread
    if _thread and _thread.is_alive():
        return
    with _lock:
        if _thread and _thread.is_alive():
            return
        _thread = threading.Thread(target=_loop, daemon=True, name="slow-requests-flush")
        _thread.start()


def _loop() -> None:
    while True:
        time.sleep(FLUSH_SEC)
        try:
            flush()
        except Exception:  # noqa: BLE001 - kayıt hatası hiçbir şeyi bozmaz
            log.debug("yavaş istek kaydı yazılamadı", exc_info=True)


def flush() -> int:
    """Tampondakileri yaz (yalnız şu anki sistem veritabanına ait olanlar) ve tabloyu kırp. Yazılan satır sayısı.
    Yazılamazsa (veritabanı kilitli) satırlar tampona geri konur."""
    with _lock:
        items = _buf[:]
        _buf.clear()
    here = system._path()
    rows = [r for p, r in items if p == here]
    if not rows:
        return 0
    try:
        with system.connect(timeout=1.0) as c:
            c.executemany("INSERT INTO slow_requests (at, method, path, status, ms, first_ms, long) "
                          "VALUES (?, ?, ?, ?, ?, ?, ?)", rows)
            c.execute("DELETE FROM slow_requests WHERE id <= (SELECT MAX(id) FROM slow_requests) - ?", (KEEP,))
            c.execute("DELETE FROM slow_requests WHERE at < ?", (_utc(time.time() - KEEP_DAYS * 86400),))
    except Exception:
        with _lock:
            _buf[:0] = [(here, r) for r in rows][: max(0, BUFFER_MAX - len(_buf))]
        raise
    return len(rows)


def pending() -> int:
    with _lock:
        return len(_buf)


# ---------------------------------------------------------------- yönetici özeti

def summary(days: int = 7) -> dict:
    """{threshold_ms, long_threshold_ms, days, total, paths [{method, path, long, count, p50_ms, max_ms, first_p50_ms,
    last_at, last_status}] (çok görülen üstte), recent [{at, method, path, status, ms, first_ms, long}] (en yeni üstte,
    en çok RECENT)}. p50 / max yalnız eşiği aşmış (kaydedilmiş) isteklerin süresidir, uçtaki bütün isteklerin değil."""
    try:
        flush()
    except Exception:  # noqa: BLE001 - kilitliyse eldeki kayıtlar gösterilir
        log.debug("yavaş istek kaydı yazılamadı", exc_info=True)
    since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    with system.connect(timeout=system.READ_BUSY_S) as c:
        rows = [dict(r) for r in c.execute("SELECT at, method, path, status, ms, first_ms, long FROM slow_requests "
                                           "WHERE at >= ? ORDER BY id DESC", (since,))]
    groups: dict[tuple[str, str], list[dict]] = {}
    for r in rows:
        r["long"] = bool(r["long"])
        groups.setdefault((r["method"], r["path"]), []).append(r)
    paths = []
    for (method, path), rs in groups.items():  # rs: en yeni önce
        firsts = [r["first_ms"] for r in rs if r["first_ms"] is not None]
        paths.append({"method": method, "path": path, "long": rs[0]["long"], "count": len(rs),
                      "p50_ms": int(median(r["ms"] for r in rs)), "max_ms": max(r["ms"] for r in rs),
                      "first_p50_ms": int(median(firsts)) if firsts else None,
                      "last_at": rs[0]["at"], "last_status": rs[0]["status"]})
    paths.sort(key=lambda p: (-p["count"], -p["max_ms"], p["path"], p["method"]))
    return {"threshold_ms": threshold_ms(), "long_threshold_ms": long_threshold_ms(), "days": days, "total": len(rows),
            "paths": paths, "recent": rows[:RECENT]}


# ---------------------------------------------------------------- olay döngüsü

async def loop_watch(interval: float = 0.5) -> None:
    """Olay döngüsü gecikmesi: interval'de bir uyanır; geç uyandıysa (eşik: threshold_ms) kayıt düşer. Uygulama
    açılışında görev olarak başlatılır (app/api/main.py lifespan). Yükü saniyede iki uyanma."""
    loop = asyncio.get_running_loop()
    while True:
        t = loop.time()
        await asyncio.sleep(interval)
        lag = (loop.time() - t - interval) * 1000
        limit = threshold_ms()
        if limit and lag >= limit:
            try:
                record("-", LOOP_PATH, 0, lag)
            except Exception:  # noqa: BLE001 - kayıt hiçbir şeyi bozmaz
                log.debug("olay döngüsü kaydı yazılamadı", exc_info=True)


# ---------------------------------------------------------------- ara katman

class SlowLog:
    """Saf ASGI ara katmanı: yalnız süre ölçer ve yanıtın durum kodunu görür; iletileri (akış / dosya yanıtı dahil)
    değiştirmeden geçirir. İstek başına yükü iki saat okuması ve bir kapanış; kalıp araması yalnız yavaş istekte."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        limit = threshold_ms()
        if not limit:
            return await self.app(scope, receive, send)
        path, root_path = scope.get("path"), scope.get("root_path")  # alt uygulama (mount) scope'u değiştirmeden önce
        t0 = time.perf_counter()
        status, first = 0, None

        async def timed(message):
            nonlocal status, first
            if message["type"] == "http.response.start":
                status, first = message.get("status", 0), time.perf_counter()
            await send(message)

        try:
            await self.app(scope, receive, timed)
        except Exception:
            status = status or 500  # işlenmemiş hata: sunucunun en dış hata katmanı 500 döner
            raise
        finally:
            ms = (time.perf_counter() - t0) * 1000
            if ms >= limit:
                try:
                    observe(scope, status, ms, (first - t0) * 1000 if first is not None else None, path, root_path)
                except Exception:  # noqa: BLE001 - kayıt hiçbir zaman isteği bozmaz
                    log.debug("yavaş istek kaydedilemedi", exc_info=True)
