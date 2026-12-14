"""Özet açılış hızı, ikinci tur (fix/ozet-hiz-2): yeni önbellekler rakamları değiştirmez.

Önbelleğe alınanlar: finance.net_worth, card_projection, open_cycles, cards_summary, upcoming.upcoming (finance._memo) ve
db.card_holders, sync.questions (db._cached). Her biri için:
  (a) önbellek açık / kapalı sonuç eşit,
  (b) deftere yazınca sonuç güncel,
  (c) ortak defter üyesi ile sahibin sonucu karışmaz (sahip görünümü, book.owner_view, dahil),
  (d) dönen nesne değiştirilince sonraki çağrı bozulmaz;
ayrıca defter dosyası DIŞINDAKİ girdiler (piyasa fiyatı, kurulum kipi; finance._outside) ve gün dönümü.
Veriler uydurma (kurgu banka, kart, kişi adları)."""
import copy
import json
import time
from collections import OrderedDict
from datetime import date, timedelta

import pytest

from app import book, db, finance, sync, system, upcoming, zakat
from app.parsers.base import FEE, PURCHASE, Statement, Transaction
from tests.test_ozet_hiz import _both, _clear, dolu  # noqa: F401 - dolu: fixture

# Sabit gün (kartli fixture'ı uygulamayı da bu güne dondurur). Eskiden date.today() idi: veri bugüne göre kuruluyordu ama
# "Ödemelerden sonra" ufku (finance.spend_horizon) takvim ayının sonuna bakar; kesilecek ekstrelerin son ödemesi (bugün
# + 25 / + 32 gün) aşağı yukarı ayın son iki günü ile ilk altı gününde ufka giriyordu. Öteki günlerde pending_cards 0
# çıktı, test_veri_bos_degil kırmızıya döndü (7.12.2026'dan beri). 2 Aralık 2026: son ödeme 27 Aralık, ufuk 31 Aralık.
TODAY = date(2026, 12, 2)
KART_A, KART_B = "5555***1001", "5555***2002"
GIZLI_IZ = (KART_B, f"••{KART_B[-4:]}")  # gizli kartın yanıtlardaki yazılışları (tam maskeli numara, "••2002")
UYE = {"id": 42, "username": "kurgu-uye", "member_of": 1}  # ortak defter üyesi (app/book.member)


def _ekstre(bank, card, end, lines, prev_total=0.0):
    total = round(sum(t.amount for t in lines), 2)
    nxt = end + timedelta(days=30)
    st = Statement(bank, card, end, end + timedelta(days=10), total, round(total * 0.4, 2), 100000.0,
                   previous_balance=prev_total, period_activity=total, next_period_end=nxt,
                   next_due_date=nxt + timedelta(days=10), available_limit=round(100000.0 - total, 2), transactions=lines)
    return db.save_statement(f"hiz2:{card}:{end}".encode(), f"ornek-{card[-4:]}-{end}.pdf", st)


def _fiyat(gram: float) -> None:
    """Piyasa fiyatı (system.db; defter dosyasının dışında): taze sayılır, ağa çıkılmaz."""
    system.put("market_prices", json.dumps({"prices": {"GRA": gram, "USD": 40.0}, "updated": "test",
                                            "fetched": time.time(), "source": "test"}))


@pytest.fixture()
def kartli(tmpdb, monkeypatch, dondur):
    """Bugün TODAY (uygulama da o güne dondurulur). İki kart (ikişer ekstre: taksit, abonelik, vade farkı; son ekstreler
    ödenmemiş, açık dönem sürüyor), iki banka hesabı ve döküm (hesap sahibi adına havaleler), kartla girilmiş harcama, ekstre satırıyla eşleşme adayı, fatura,
    borç, maaş, kumbara, altın (fiyat system.db'de; ağ yok). Tarihler TODAY'e göre."""
    dondur(TODAY)
    def offline():
        raise RuntimeError("test: ağ yok")
    monkeypatch.setattr(zakat, "_download_prices", offline)
    _fiyat(4000.0)
    for bank, card, back, holder in (("Örnek Bank A", KART_A, 8, "KURGU KART SAHIBI"),
                                     ("Örnek Bank B", KART_B, 15, "KURGU EK KART")):
        end1 = TODAY - timedelta(days=back)
        end0 = end1 - timedelta(days=30)
        onceki = [Transaction(end0 - timedelta(days=d), f"ORNEK MARKET {d}", 100.0 + d, PURCHASE, card, holder)
                  for d in range(1, 9)]
        onceki.append(Transaction(end0 - timedelta(days=9), "ORNEK TAKSITLI MAGAZA", 500.0, PURCHASE, card, holder,
                                  installment_no=1, installments_left=5, installment_left_amount=500.0))
        sid = _ekstre(bank, card, end0, onceki)
        with db.connect() as c:
            c.execute("UPDATE statements SET paid_amount = total_debt, paid_at = ? WHERE id = ?",
                      ((end0 + timedelta(days=9)).isoformat(), sid))
        son = [Transaction(end1 - timedelta(days=d), f"ORNEK KAFE {d}", 80.0 + d, PURCHASE, card, holder)
               for d in range(1, 9)]
        son += [Transaction(end1 - timedelta(days=9), "ORNEK TAKSITLI MAGAZA", 500.0, PURCHASE, card, holder,
                            installment_no=2, installments_left=4, installment_left_amount=500.0),
                Transaction(end1 - timedelta(days=5), "ORNEK FILM ABONELIK", 199.9, PURCHASE, card, holder),
                Transaction(end1 - timedelta(days=3), "ORNEK ELEKTRONIK", 1234.56, PURCHASE, card, holder),
                Transaction(end1 - timedelta(days=2), "ALISVERIS FAIZI", 45.5, FEE, card)]
        _ekstre(bank, card, end1, son, prev_total=round(sum(t.amount for t in onceki), 2))
    with db.connect() as c:
        c.execute("UPDATE transactions SET category = 'Dijital Abonelik' WHERE description = 'ORNEK FILM ABONELIK'")
    d = TODAY.isoformat()
    db.set_account_balance("Örnek Bank Z", 80000.0, (TODAY - timedelta(days=40)).isoformat(), "elle", "banka")
    db.set_account_balance("Örnek Bank Y", 15000.0, (TODAY - timedelta(days=2)).isoformat(), "elle", "banka")
    db.remember_owner_name("KURGU HESAP SAHIBI")
    aid = next(a["id"] for a in db.list_accounts() if a["name"] == "Örnek Bank Z")
    rows = []
    for i in range(1, 36):
        day = (TODAY - timedelta(days=i)).isoformat()
        rows.append({"date": day, "description": f"POS ALISVERIS ORNEK MARKET {i}", "amount": -50.0 - i, "type": "gider",
                     "hash": f"hiz2-p{i}"})
        if i % 7 == 0:
            rows.append({"date": day, "description": "GIDEN FAST - KURGU HESAP SAHIBI TARAFINDAN GONDERILEN",
                         "amount": -1000.0 - i, "type": "gider", "hash": f"hiz2-v{i}"})
    db.import_bank_rows(rows, account="Örnek Bank Z", owners=["KURGU HESAP SAHIBI"], account_id=aid)
    db.create_recurring({"description": "Maaş", "amount": 90000, "kind": "gelir", "category": "Maaş",
                         "day_of_month": 15, "start_month": "2026-01"})
    db.create_recurring({"description": "Kira", "amount": 20000, "kind": "gider", "category": "Kira & Aidat",
                         "day_of_month": 5, "start_month": "2026-01"})
    # kartla girilmiş, ekstresi henüz gelmemiş harcama (açık dönem) ve ekstre satırıyla eşleşme adayı (tutar yakın)
    db.create_entry({"entry_date": d, "description": "Örnek Mobilya", "amount": 3000, "kind": "gider",
                     "category": "Ev & Yaşam", "payment": "kredi_karti", "card_last4": KART_A[-4:], "installments": 3})
    db.create_entry({"entry_date": (TODAY - timedelta(days=18)).isoformat(), "description": "Elektronik alışverişi",
                     "amount": 1230.0, "kind": "gider", "category": "Elektronik", "payment": "kredi_karti",
                     "card_last4": KART_B[-4:]})
    db.create_bill({"provider": "Örnek Elektrik", "amount": 640.5, "category": "Elektrik",
                    "due_date": (TODAY + timedelta(days=6)).isoformat()})
    db.create_debt({"person": "Kurgu Kişi", "direction": "borc", "amount": 5000, "debt_date": d,
                    "due_date": (TODAY + timedelta(days=20)).isoformat(), "asset": "TRY"})
    db.create_jar({"name": "Tatil", "goal": 20000, "account_id": aid}, initial=2500)
    ben = next(p for p in zakat.people() if p["is_self"])["id"]
    zakat.add_asset(ben, "ALTIN_24", 10, False, None)
    return db


class _Tutmaz(OrderedDict):
    """Hiçbir şey saklamayan önbellek: her çağrı baştan hesaplanır ("önbellek kapalı")."""

    def __setitem__(self, k, v):
        pass

    def move_to_end(self, k, last=True):
        pass


def _kapali(monkeypatch, fn):
    """fn() bütün hesap ve okuma önbellekleri kapalıyken (iç çağrılar dahil)."""
    with monkeypatch.context() as m:
        m.setattr(finance, "_CACHE", _Tutmaz())
        m.setattr(db, "_READ_CACHE", _Tutmaz())
        return fn()


def _boz(x):
    """Dönen nesneyi içine kadar boz (çağıran sonucu değiştirirse önbellek etkilenmemeli)."""
    if isinstance(x, dict):
        for v in list(x.values()):
            _boz(v)
        x.clear()
        x["BOZUK"] = True
    elif isinstance(x, list):
        for v in x:
            _boz(v)
        x.clear()
        x.append("BOZUK")
    elif isinstance(x, set):
        x.clear()


def _kart_harcamasi():
    db.create_entry({"entry_date": TODAY.isoformat(), "description": "Örnek Giyim", "amount": 777, "kind": "gider",
                     "category": "Giyim", "payment": "kredi_karti", "card_last4": KART_A[-4:]})


def _abonelik_iptal():
    from app.textnorm import merchant_name

    db.set_subscription_state(merchant_name("ORNEK FILM ABONELIK"), "iptal", TODAY.isoformat())


def _kart_sahibi_degisti():
    with db.connect() as c:
        c.execute("UPDATE transactions SET card_holder = 'KURGU YENI SAHIP' WHERE card_holder = 'KURGU EK KART'")


def _aday_ekle():
    db.create_entry({"entry_date": (TODAY - timedelta(days=12)).isoformat(), "description": "Kafe", "amount": 81.0,
                     "kind": "gider", "category": "Kafe & Restoran", "payment": "kredi_karti"})


# ad, çağrı, sonucu değiştiren yazma
YENI = [
    ("net_worth", lambda: finance.net_worth(), _kart_harcamasi),
    ("card_projection", lambda: finance.card_projection(), _abonelik_iptal),
    ("open_cycles", lambda: finance.open_cycles(), _kart_harcamasi),
    ("cards_summary", lambda: finance.cards_summary(recent=20), _kart_harcamasi),
    ("upcoming", lambda: upcoming.upcoming(TODAY, 45), _kart_harcamasi),
    ("card_holders", lambda: db.card_holders(), _kart_sahibi_degisti),
    ("sync.questions", lambda: sync.questions(), _aday_ekle),
]
ADLAR = [y[0] for y in YENI]


def test_veri_bos_degil(kartli):
    """Ön koşul: bu veride her hesap gerçekten bir şey döndürüyor (yoksa eşitlikler boş sonucu karşılaştırır)."""
    nw = finance.net_worth()
    assert nw["cash"] > 0 and nw["card_debt"] > 0 and nw["holdings"] == 40000.0 and nw["pending_cards"] > 0
    proj = finance.card_projection()
    assert set(proj) == {KART_A, KART_B}
    assert all(p["installments"] and p["subscriptions"] for p in proj.values())
    cyc = finance.open_cycles()
    assert set(cyc) == {KART_A, KART_B}
    assert cyc[KART_A]["spent"] == 1000.0  # 3000 / 3 taksit
    assert len(finance.cards_summary()["cards"]) == 2
    up = upcoming.upcoming(TODAY, 45)
    assert {x["kind"] for x in up["items"]} >= {"card", "bill", "debt"} and up["next_period"]
    assert sorted(db.card_holders()) == ["KURGU EK KART", "KURGU KART SAHIBI"]
    assert sync.questions()


@pytest.mark.parametrize("ad, cagir, yaz", YENI, ids=ADLAR)
def test_onbellek_acik_kapali_ayni(kartli, monkeypatch, ad, cagir, yaz):
    """(a) Önbellek kapalıyken hesaplanan sonuç = boş önbellekle ilk çağrı = önbellekten gelen ikinci çağrı."""
    kapali = _kapali(monkeypatch, cagir)
    _clear()
    ilk = cagir()
    ikinci = cagir()
    assert json.dumps(ilk, sort_keys=True, default=str) == json.dumps(kapali, sort_keys=True, default=str), ad
    assert json.dumps(ikinci, default=str) == json.dumps(kapali, default=str), ad  # anahtar sırası da aynı
    assert ilk == kapali == ikinci, ad
    assert type(ikinci) is type(kapali)


@pytest.mark.parametrize("ad, cagir, yaz", YENI, ids=ADLAR)
def test_yazmadan_sonra_guncel(kartli, monkeypatch, ad, cagir, yaz):
    """(b) Deftere yazınca (damga değişir) eski sonuç dönmez: yeni sonuç önbelleksiz hesapla aynı ve eskisinden farklı."""
    _clear()
    once = cagir()
    assert cagir() == once
    yaz()
    sonra = cagir()
    assert sonra != once, ad
    assert sonra == _kapali(monkeypatch, cagir), ad
    assert cagir() == sonra


@pytest.mark.parametrize("ad, cagir, yaz", YENI, ids=ADLAR)
def test_donen_nesne_degisince_bozulmaz(kartli, ad, cagir, yaz):
    """(d) Çağıran sonucu değiştirse de (uçlar out[...] = …, satıra spender ekliyor) sonraki çağrı aynı sonucu alır."""
    _clear()
    temiz = copy.deepcopy(cagir())
    a = cagir()
    _boz(a)
    b = cagir()
    assert b == temiz, ad
    _boz(b)
    assert cagir() == temiz, ad


def _gizle():
    """Ortak kural: B kartı ve Y hesabı üyeye gizli, faiz gizli."""
    y = next(a["id"] for a in db.list_accounts() if a["name"] == "Örnek Bank Y")
    book.set_rules({"hidden_cards": [KART_B], "hidden_accounts": [y], "hide_fees": True})


def _uye(fn):
    with db.use_space(None, UYE):
        return fn()


SUZULEN = [y for y in YENI if y[0] != "card_holders"]  # card_holders süzülmez (ad listesi; üyeye ve sahibe aynı)
SUZULEN_ADLAR = [y[0] for y in SUZULEN]


@pytest.mark.parametrize("ad, cagir, yaz", SUZULEN, ids=SUZULEN_ADLAR)
@pytest.mark.parametrize("ilk", ["sahip", "uye"])
def test_uye_ve_sahip_karismaz(kartli, monkeypatch, ad, cagir, yaz, ilk):
    """(c) Üye süzülmüş, sahip tam sonucu alır; hangisi önce çağırırsa çağırsın öteki onun önbelleğini almaz."""
    _gizle()
    sahip_k = _kapali(monkeypatch, cagir)
    uye_k = _kapali(monkeypatch, lambda: _uye(cagir))
    assert sahip_k != uye_k, ad  # süzme bu hesapta gerçekten bir şey değiştiriyor
    _clear()
    sira = ["sahip", "uye"] if ilk == "sahip" else ["uye", "sahip"]
    for kim in sira * 2:
        got = cagir() if kim == "sahip" else _uye(cagir)
        assert got == (sahip_k if kim == "sahip" else uye_k), (ad, kim)
    uye_metin = json.dumps(_uye(cagir), default=str, ensure_ascii=False)
    sahip_metin = json.dumps(cagir(), default=str, ensure_ascii=False)
    assert not any(iz in uye_metin for iz in GIZLI_IZ), ad  # gizli kart üyenin sonucunda hiç geçmez
    assert any(iz in sahip_metin for iz in GIZLI_IZ), ad


@pytest.mark.parametrize("ad, cagir, yaz", SUZULEN, ids=SUZULEN_ADLAR)
def test_sahip_gorunumu_uyenin_onbellegine_yazmaz(kartli, monkeypatch, ad, cagir, yaz):
    """(c) Üyenin isteğinde sahip görünümüyle (book.owner_view: doğruluk / finans denetimi) yapılan süzülmemiş hesap
    üyenin anahtarına yazılmaz: sonraki okuması yine süzülmüş sonucu alır."""
    _gizle()
    sahip_k = _kapali(monkeypatch, cagir)
    uye_k = _kapali(monkeypatch, lambda: _uye(cagir))
    _clear()
    with db.use_space(None, UYE):
        with book.owner_view():
            assert cagir() == sahip_k, ad  # sahip görünümü: süzme yok
        assert cagir() == uye_k, ad  # ardından üyenin kendi okuması: süzülmüş
        with book.owner_view():
            assert cagir() == sahip_k, ad
        assert cagir() == uye_k, ad


def test_sahip_gorunumu_eski_onbellekleri_de_kirletmez(kartli, monkeypatch):
    """Aynı kural önceden önbellekli hesaplarda da (ödemeler, satırlar): üyenin isteğinde çalışan denetim
    (finance_audit.check sahip görünümüyle net durumu hesaplar) üyenin Ödemeler'ine gizli kartı sızdırmaz."""
    from app import finance_audit

    _gizle()
    uye_k = _kapali(monkeypatch, lambda: _uye(finance.payables))
    assert KART_B not in json.dumps(uye_k, default=str)
    _clear()
    with db.use_space(None, UYE):
        finance_audit.check(TODAY)
        with book.owner_view():
            assert KART_B in json.dumps(finance.payables(), default=str)
        assert finance.payables() == uye_k
        assert KART_B not in json.dumps(finance._all_rows(None), default=str)
        assert KART_B not in json.dumps(finance.net_worth(), default=str)


DIS_GIRDILI = [y for y in YENI if y[0] in ("net_worth", "cards_summary", "upcoming")]


def test_fiyat_degisince_net_durum_guncel(kartli, monkeypatch):
    """Defter dışı girdi: altın fiyatı system.db'de (defter damgası değişmez). Fiyat değişince net durum eski rakamı
    döndürmez; fiyat aynıysa önbellekten gelir."""
    _clear()
    a = finance.net_worth()
    assert a["holdings"] == 40000.0
    damga = db.stamp()
    kayit = len(finance._CACHE)
    assert finance.net_worth() == a and len(finance._CACHE) == kayit  # aynı fiyat: yeni hesap yok
    _fiyat(5000.0)
    assert db.stamp() == damga  # defter dosyası değişmedi
    b = finance.net_worth()
    assert b["holdings"] == 50000.0
    assert round(b["net_display"] - a["net_display"], 2) == 10000.0
    assert b == _kapali(monkeypatch, finance.net_worth)
    _fiyat(4000.0)  # eski fiyata dönüş: o fiyatla hesaplanmış kayıt
    assert finance.net_worth() == a


@pytest.mark.parametrize("ad, cagir, yaz", DIS_GIRDILI, ids=[y[0] for y in DIS_GIRDILI])
def test_fiyat_degisince_tureyenler_de_guncel(kartli, monkeypatch, ad, cagir, yaz):
    """net_worth'e dayanan önbellekli hesaplar aynı defter dışı girdiyi anahtarda taşır: fiyat değişince hiçbiri eski
    fiyatla hesaplanmış sonucu döndürmez (önbelleksiz hesapla aynı)."""
    _clear()
    cagir()
    _fiyat(5000.0)
    assert cagir() == _kapali(monkeypatch, cagir), ad
    keys = [k for k in finance._CACHE if k[0] in ("_net_worth", "cards_summary", "_upcoming")]
    assert keys and {k[-1][0] for k in keys} == {40000.0, 50000.0}


def test_kurulum_kipi_degisince_zekat_borcu_guncel(kartli, monkeypatch):
    """Defter dışı girdi: zekât modülü barındırılan sürümde açık rıza ister (ortam değişkeni). Kip değişince net durum
    eski zekât borcunu döndürmez."""
    db.set_setting(zakat.DUE_KEY, "1500")
    _clear()
    a = finance.net_worth()
    assert a["zakat_due"] == 1500.0
    monkeypatch.setenv("HESAPKITAP_HOSTED", "1")  # rıza verilmedi: zekât kapalı sayılır
    b = finance.net_worth()
    assert b["zakat_due"] == 0.0 and round(b["spendable"] - a["spendable"], 2) == 1500.0
    monkeypatch.delenv("HESAPKITAP_HOSTED")
    assert finance.net_worth() == a


def test_hesap_surerken_degisen_dis_girdi_saklanmaz(monkeypatch):
    """extra hesap sürerken değişirse (anahtar eski değerle kuruldu, sonuç yenisiyle hesaplandı) sonuç saklanmaz."""
    monkeypatch.setattr(finance, "_CACHE", OrderedDict())
    dis = {"v": 1}
    calls = []

    @finance._memo(extra=lambda: dis["v"])
    def hesap(n):
        calls.append(dis["v"])
        if n == "degis":
            dis["v"] += 1
        return {"n": n, "v": dis["v"]}

    assert hesap("a") == {"n": "a", "v": 1} and hesap("a") == {"n": "a", "v": 1} and calls == [1]
    assert hesap("degis") == {"n": "degis", "v": 2}  # hesap sırasında 1 → 2
    assert not [k for k in finance._CACHE if "degis" in k[5]]  # saklanmadı
    assert hesap("a") == {"n": "a", "v": 2} and calls == [1, 1, 2]  # yeni değerle yeni kayıt
    assert not finance._LOCKS


GUNLU = [y for y in YENI if y[0] in ("net_worth", "open_cycles", "cards_summary")]


@pytest.mark.parametrize("ad, cagir, yaz", GUNLU, ids=[y[0] for y in GUNLU])
def test_gun_donunce_yeniden_hesaplanir(kartli, monkeypatch, dondur, ad, cagir, yaz):
    """Gün dönümü: bugün varsayılanıyla (today=None) çağrılan hesap ertesi gün dünkü sonucu döndürmez."""
    dondur(TODAY)
    _clear()
    bugun = cagir()
    assert cagir() == bugun
    dondur(TODAY + timedelta(days=1))
    yarin = cagir()
    assert yarin == _kapali(monkeypatch, cagir), ad
    assert yarin != bugun, ad  # kesime / vadeye kalan gün değişti


def test_upcoming_gun_ve_pencere_ayri_kayit(kartli, monkeypatch):
    _clear()
    a = upcoming.upcoming(TODAY, 45)
    b = upcoming.upcoming(TODAY + timedelta(days=1), 45)
    assert a["from"] == TODAY.isoformat() and b["from"] == (TODAY + timedelta(days=1)).isoformat()
    assert upcoming.upcoming(TODAY, 45) == a
    assert upcoming.upcoming(TODAY, 30) == _kapali(monkeypatch, lambda: upcoming.upcoming(TODAY, 30))
    assert upcoming.upcoming(TODAY, 45, with_next=False) == _kapali(
        monkeypatch, lambda: upcoming.upcoming(TODAY, 45, with_next=False))
    assert "next_period" not in upcoming.upcoming(TODAY, 45, with_next=False)


def test_open_cycles_verilen_girdiyle_onbelleksiz(kartli):
    """Çağıran kendi proj / entries'ini verirse ortak önbellek kullanılmaz; varsayılan girdilerle (card_projection(),
    db.list_entries()) açıkça verilen aynı girdiler aynı sonucu verir (plan ve kartlar özeti artık varsayılanı çağırıyor)."""
    _clear()
    proj, entries = finance.card_projection(), db.list_entries()
    a = finance.open_cycles()
    assert finance.open_cycles(TODAY, proj, entries) == a == finance.open_cycles(TODAY, proj)
    bos = finance.open_cycles(TODAY, proj, [])  # farklı girdi: farklı sonuç, önbelleğe yazılmaz
    assert bos[KART_A]["spent"] == 0.0 and a[KART_A]["spent"] == 1000.0
    assert finance.open_cycles() == a


@pytest.mark.parametrize("ad, cagir", [
    ("net_worth", lambda: finance.net_worth()),
    ("card_projection", lambda: finance.card_projection()),
    ("open_cycles", lambda: finance.open_cycles()),
])
def test_zekatsiz_onbellek_iki_kipte_ayni(dolu, ad, cagir):  # noqa: F811
    off, on = _both(cagir)
    assert off == on, ad


def test_zekatsiz_isaretliler_kirilima_dokunmuyor():
    """net_worth, card_projection ve open_cycles zakat=False ile önbellekli: kategori kırılımına ulaşmamalılar
    (tests/test_ozet_hiz.py test_zekatsiz_isaretli_hesaplar_kirilima_dokunmuyor ile aynı denetim)."""
    import ast
    import inspect

    zekatli = {"report_category", "_group", "_group_categories", "summary", "category_spend", "insights", "budgets",
               "month_digest", "member_spend", "year_summary", "day_detail", "budget_split"}
    funcs = {n.name: n for n in ast.parse(inspect.getsource(finance)).body if isinstance(n, ast.FunctionDef)}

    def cagrilar(name, seen):
        if name in seen or name not in funcs:
            return set()
        seen.add(name)
        out = set()
        for c in ast.walk(funcs[name]):
            if isinstance(c, ast.Name):
                out.add(c.id)
                out |= cagrilar(c.id, seen)
        return out

    for name in ("net_worth", "_net_worth", "card_projection", "open_cycles", "_open_cycles", "_open_cycles_calc"):
        assert name in funcs
        assert not (cagrilar(name, set()) & zekatli), name


def test_acilista_agir_hesaplar_bir_kez(kartli, client):
    """Bir ekran açılışının uçları art arda: net durum, kart projeksiyonu, açık dönem, kartlar özeti ve yaklaşanlar birer
    kez hesaplanır; her ucun yanıtı tek başına (boş önbellekle) verdiğiyle aynı."""
    urls = ["/api/summary?zakat=1", "/api/net-worth", "/api/upcoming", "/api/cards/summary?recent=20", "/api/payables",
            "/api/debt-plan", "/api/reminders", "/api/summary", "/api/plan?months=3", "/api/installments", "/api/digest",
            "/api/upcoming", "/api/net-worth", "/api/cards/summary?recent=20"]
    tek = {}
    for u in urls:
        _clear()
        r = client.get(u)
        assert r.status_code == 200, (u, r.text)
        tek[u] = r.json()
    _clear()
    misses = []

    class Say(OrderedDict):
        def __setitem__(self, k, v):
            misses.append(k[0])
            super().__setitem__(k, v)
    orig, finance._CACHE = finance._CACHE, Say()
    try:
        for u in urls:
            assert client.get(u).json() == tek[u], u
    finally:
        finance._CACHE = orig
    for name in ("_net_worth", "card_projection", "_open_cycles", "_upcoming", "cards_summary"):
        assert misses.count(name) == 1, (name, misses)


def test_card_holders_tek_okuma(kartli, monkeypatch):
    """owner_party_transfer her satır için kart sahiplerini soruyordu: defter değişmedikçe tek sorgu."""
    _clear()
    n = []
    gercek = db.connect

    def say():
        n.append(1)
        return gercek()
    monkeypatch.setattr(db, "connect", say)
    ilk = db.card_holders()
    for _ in range(50):
        assert db.card_holders() == ilk
    assert len(n) == 1
