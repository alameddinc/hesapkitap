"""Vadesinden ÖNCE onaylanan sabit kalem (maaş erken yattı, kira erken ödendi): onay kaydının tarihi vade günü değil
onayın yapıldığı gün olmalı (min(vade, bugün)); dönemi (month) onaylanan dönem kalır.

Hata: kayıt vade gününe (gelecek) yazılıyordu. Kullanıcı sonra — yine vadeden önce — hesap bakiyesini elle güncelleyince
kaydın günü yeni çapa gününden SONRA kaldığı için tutar yeni bakiyenin üstüne yeniden ekleniyordu (çift sayım).
Tutarlar ve adlar uydurmadır."""
from datetime import date

import pytest

from app import finance
from tests.test_gercek_gun_tekrari import freeze

ONAY = date(2026, 11, 10)   # maaş 15'i vadeli, 10'unda yattı ve işaretlendi
SONRA = date(2026, 11, 12)  # bakiye elle güncellendi (hâlâ vadeden önce)
START = 50000.0
MAAS = 33000.0
KIRA = 9000.0


@pytest.fixture()
def book(client, tmpdb, monkeypatch):
    freeze(monkeypatch, ONAY)
    r = client.post("/api/accounts", json={"name": "Örnek Banka", "kind": "banka", "balance": START,
                                           "as_of": "2026-11-08"})
    assert r.status_code == 200, r.text
    with tmpdb.connect() as c:
        aid = c.execute("SELECT id FROM accounts WHERE name = 'Örnek Banka'").fetchone()[0]
    r = client.post("/api/recurring", json={"description": "Maaş", "amount": MAAS, "kind": "gelir", "category": "Maaş",
                                            "day_of_month": 15, "start_month": "2026-10", "account_id": aid})
    assert r.status_code == 200, r.text
    return {"a": aid, "rid": r.json()["id"]}


def _cur(aid, today):
    return next(a["current"] for a in finance.net_worth(today)["accounts"] if a["id"] == aid)


def _entry(tmpdb, eid):
    with tmpdb.connect() as c:
        return dict(c.execute("SELECT * FROM entries WHERE id = ?", (eid,)).fetchone())


def _rows(client, month):
    rows = client.get("/api/transactions", params={"month": month}).json()
    return rows["rows"] if isinstance(rows, dict) else rows


def test_early_salary_then_manual_balance_not_double_counted(client, book, tmpdb, monkeypatch):
    """Asıl hata: erken yatan maaş işaretlendi, sonra bakiye elle (maaş dahil) güncellendi → maaş bir kez sayılır."""
    r = client.post(f"/api/recurring/{book['rid']}/confirm", json={"month": "2026-11"})
    assert r.status_code == 200, r.text
    assert _cur(book["a"], ONAY) == START + MAAS  # onay bakiyeye yansır (çapa 8 Kas, onay 10 Kas)
    freeze(monkeypatch, SONRA)
    assert client.patch(f"/api/accounts/{book['a']}", json={"balance": START + MAAS}).status_code == 200
    assert _cur(book["a"], SONRA) == START + MAAS  # hata: 116.000 (maaş yeni bakiyenin üstüne yeniden eklenir)
    freeze(monkeypatch, date(2026, 11, 16))  # vade geçince de yeniden eklenmez
    assert _cur(book["a"], date(2026, 11, 16)) == START + MAAS


def test_early_rent_then_manual_balance_not_double_deducted(client, book, tmpdb, monkeypatch):
    """Ters yön: erken ödenen kira, sonra elle girilen (kira düşülmüş) bakiyeden yeniden düşülmez."""
    r = client.post("/api/recurring", json={"description": "Kira", "amount": KIRA, "kind": "gider", "category": "Kira",
                                            "day_of_month": 20, "start_month": "2026-10", "account_id": book["a"]})
    rid = r.json()["id"]
    assert client.post(f"/api/recurring/{rid}/confirm", json={"month": "2026-11"}).status_code == 200
    assert _cur(book["a"], ONAY) == START - KIRA
    freeze(monkeypatch, SONRA)
    assert client.patch(f"/api/accounts/{book['a']}", json={"balance": START - KIRA}).status_code == 200
    assert _cur(book["a"], SONRA) == START - KIRA


def test_early_confirm_dated_today_period_kept(client, book, tmpdb):
    """Kayıt günü bugün, dönemi onaylanan dönem; dönemin bekleyen satırı kalkar, kayıt o dönemde listelenir."""
    eid = client.post(f"/api/recurring/{book['rid']}/confirm", json={"month": "2026-11"}).json()["id"]
    e = _entry(tmpdb, eid)
    assert (e["entry_date"], e["month"], e["recurring_id"]) == (ONAY.isoformat(), "2026-11", book["rid"])
    mine = [x for x in _rows(client, "2026-11") if x.get("recurring_id") == book["rid"]]
    assert [(x["date"], bool(x.get("pending"))) for x in mine] == [(ONAY.isoformat(), False)]


def test_due_today_or_past_keeps_due_date(client, book, tmpdb, monkeypatch):
    """Vade bugün ya da geçmişte: davranış değişmez (kayıt vade gününe yazılır)."""
    past = client.post(f"/api/recurring/{book['rid']}/confirm", json={"month": "2026-10"}).json()["id"]
    assert _entry(tmpdb, past)["entry_date"] == "2026-10-15"
    freeze(monkeypatch, date(2026, 11, 15))
    today = client.post(f"/api/recurring/{book['rid']}/confirm", json={"month": "2026-11"}).json()["id"]
    assert _entry(tmpdb, today)["entry_date"] == "2026-11-15"


def test_early_confirm_previous_calendar_month_stays_in_its_period(client, book, tmpdb, monkeypatch):
    """Ayın 1'i vadeli maaş 30 Kasım'da yattı: kayıt 30 Kas tarihli ama Aralık döneminin; Kasım'a sayılmaz."""
    r = client.post("/api/recurring", json={"description": "Ek iş", "amount": 4000.0, "kind": "gelir",
                                            "category": "Ek Gelir", "day_of_month": 1, "start_month": "2026-10"})
    rid = r.json()["id"]
    freeze(monkeypatch, date(2026, 11, 30))
    eid = client.post(f"/api/recurring/{rid}/confirm", json={"month": "2026-12"}).json()["id"]
    e = _entry(tmpdb, eid)
    assert (e["entry_date"], e["month"]) == ("2026-11-30", "2026-12")
    assert not [x for x in _rows(client, "2026-11") if x.get("recurring_id") == rid and not x.get("pending")
                and x["date"] == "2026-11-30"]
    dec = [x for x in _rows(client, "2026-12") if x.get("recurring_id") == rid]
    assert [(x["date"], bool(x.get("pending"))) for x in dec] == [("2026-11-30", False)]


def test_early_confirm_with_cycle_start_17_keeps_funded_period(client, book, tmpdb):
    """Ay dönümü 17, maaş 15: Aralık dönemini fonlayan maaşın vadesi 15 Kas; 10 Kas'ta onay → 10 Kas, dönem 2026-12.
    Ay dönümü yeniden hesaplanınca (reslot) dönem yerinde kalır."""
    tmpdb.set_cycle_start_day(17)
    eid = client.post(f"/api/recurring/{book['rid']}/confirm", json={"month": "2026-12"}).json()["id"]
    e = _entry(tmpdb, eid)
    assert (e["entry_date"], e["month"]) == (ONAY.isoformat(), "2026-12")
    tmpdb.reslot_salary_entries()
    assert _entry(tmpdb, eid)["month"] == "2026-12"


@pytest.mark.parametrize("in_balance,expect", [(True, START), (False, START + MAAS), (None, START + MAAS)])
def test_early_confirm_on_anchor_day_asks(client, book, in_balance, expect):
    """Bakiye bugün girildi, erken maaş bugün işaretlendi: kayıt günü = çapa günü → soru sorulur (eskiden gelecek tarihli
    olduğu için sorulmaz, hep eklenirdi). Cevapsız: çapadan sonra girilen aynı gün kaydı eklenir (eski kural)."""
    assert client.patch(f"/api/accounts/{book['a']}", json={"balance": START}).status_code == 200
    body = {"month": "2026-11"} | ({} if in_balance is None else {"in_balance": in_balance})
    r = client.post(f"/api/recurring/{book['rid']}/confirm", json=body)
    assert r.status_code == 200, r.text
    assert r.json()["anchor_conflict"] == {"account_id": book["a"], "name": "Örnek Banka", "as_of": ONAY.isoformat()}
    assert _cur(book["a"], ONAY) == expect


def test_undo_and_reconfirm(client, book, tmpdb, monkeypatch):
    """Onayı geri al (kaydı sil) → dönem yeniden bekliyor, bakiye eski hâline; sonra yeniden onay o günün tarihiyle."""
    eid = client.post(f"/api/recurring/{book['rid']}/confirm", json={"month": "2026-11"}).json()["id"]
    assert client.delete(f"/api/entries/{eid}").status_code == 200
    assert _cur(book["a"], ONAY) == START
    mine = [x for x in _rows(client, "2026-11") if x.get("recurring_id") == book["rid"]]
    assert [(x["date"], bool(x.get("pending"))) for x in mine] == [("2026-11-15", True)]
    freeze(monkeypatch, SONRA)
    eid2 = client.post(f"/api/recurring/{book['rid']}/confirm", json={"month": "2026-11"}).json()["id"]
    assert _entry(tmpdb, eid2)["entry_date"] == SONRA.isoformat()
    assert _cur(book["a"], SONRA) == START + MAAS


def test_early_confirm_counts_as_salary_arrived(client, book):
    """Erken onaylanan maaş 'yattı' sayılır (kayıt bugüne kadar tarihli); eskiden vade gününe kadar yatmamış görünürdü."""
    assert finance.salary_arrived("2026-11", ONAY) is False
    client.post(f"/api/recurring/{book['rid']}/confirm", json={"month": "2026-11"})
    assert finance.salary_arrived("2026-11", ONAY) is True


def test_early_confirm_merges_with_statement_row_near_due(client, book, tmpdb, monkeypatch):
    """Kira vadeden 15 gün önce 'ödendi' işaretlendi (kayıt 5 Kas tarihli), havale dökümde vade günü (20 Kas) göründü:
    aynı ödeme, tek kayıt (eşleştirme kaydın gününe ya da dönemin vadesine yakınlığa bakar); dönem değişmez."""
    from tests.test_recurring_transfer_bill import ACC, _rent

    freeze(monkeypatch, date(2026, 11, 5))
    rid = client.post("/api/recurring", json={"description": "Kira", "amount": 15000.0, "kind": "gider",
                                              "category": "Kira", "day_of_month": 20, "start_month": "2026-10"}).json()["id"]
    eid = client.post(f"/api/recurring/{rid}/confirm", json={"month": "2026-11"}).json()["id"]
    assert _entry(tmpdb, eid)["entry_date"] == "2026-11-05"
    freeze(monkeypatch, date(2026, 11, 22))
    st = tmpdb.import_bank_rows([_rent("2026-11-20", "k1")], account=ACC)
    assert st["eslesen_elle"] == 1 and st["gider"] == 0, st
    mine = [e for e in tmpdb.list_entries() if e["recurring_id"] == rid]
    assert [(e["id"], e["month"], e["import_hash"]) for e in mine] == [(eid, "2026-11", "k1")]
