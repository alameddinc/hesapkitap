"""Aylık özet, birleşik işlem listesi, ileriye dönük plan ve uyarılar.

Ay kavramı:
- Kart işlemleri ekstrenin kesim ayına yazılır (o ay ödenen ekstre).
- Elle girilen kalemler kendi tarihinin ayına yazılır.
"""
import re
from collections import defaultdict
from datetime import date, timedelta
from statistics import median

from app import db, money, rawnote, store_subs, sub_catalog, terms, workdays
from app.parsers.base import FEE, PAYMENT, PURCHASE, REFUND

import copy as _copy
import logging
import os
import threading
from collections import OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar

# Hesap önbelleği: aynı veritabanı durumu için ağır hesaplar (tüm işlemler, plan, ödemeler) bir kez yapılır.
# Anahtar veritabanı dosyasının değişim zamanı + boyutu: her yazmada kendiliğinden geçersiz olur; yazandan kalan eski
# kayıtlar bir daha okunmaz, en eski olarak düşer. Süreç geneli, tüm defterler ortak: dolunca en uzun süredir
# kullanılmayan kayıt atılır (LRU; önce hepsi siliniyordu: bir kişinin açılışı ötekinin önbelleğini boşaltıyordu).
# Ölçü (uydurma ~2.200 hareketli defter): bir Özet açılışı ~23 kayıt, ~3,4 MB (en büyüğü tüm satırlar ~2,3 MB);
# 512 kayıt ≈ 22 kişinin açılışı, en kötü ~75 MB. HESAPKITAP_CALC_CACHE ile değiştirilir.
_CACHE_MAX = max(16, int(os.environ.get("HESAPKITAP_CALC_CACHE", "512")))
_CACHE: OrderedDict = OrderedDict()
_LOCKS: dict = {}
_LOCKS_GUARD = threading.Lock()
_MISS = object()


def _db_stamp() -> tuple:
    return db.stamp()


def _memo(fn=None, *, zakat: bool = True, extra=None):
    """zakat=False: sonuç zekât ayrımına (zakat_split, ?zakat=1) bağlı değil; anahtarda yer almaz. Özet zakat=1 ile,
    Net durum / Ödemeler / Borç planı zakat'sız ister: plan, ödemeler ve satırlar iki kez hesaplanmasın (Özet açılışı).
    Yalnız kategori kırılımına (report_category / _group "category") hiç dokunmayan hesaplarda kullanılır
    (tests/test_ozet_hiz.py iki kipte aynı sonucu dener).
    extra: defter dosyası DIŞINDAKİ girdilerin değeri (ör. _outside: piyasa fiyatıyla altın/döviz toplamı). Defter
    damgası bunlar değişince değişmez; değer anahtara girer. Hesap sürerken değiştiyse (anahtar eski değerle kuruldu,
    sonuç yenisiyle hesaplandı) sonuç saklanmaz: eski anahtarın altına yeni değerle hesaplanmış rakam yazılmaz."""
    if fn is None:
        return lambda f: _memo(f, zakat=zakat, extra=extra)

    def wrap(*args, **kwargs):
        u = db.current_user()  # ortak defter üyesi süzülmüş veri görür: sonuç sahibininkiyle karışmasın
        viewer = u["id"] if u and u.get("member_of") else None
        if viewer is not None and _owner_view():
            # üyenin isteğinde sahip görünümü (book.owner_view; doğruluk / finans denetimi): süzülmemiş hesap üyenin
            # anahtarına yazılmaz (yoksa üyenin sonraki okuması gizli kartı / hesabı içeren sonucu alırdı)
            viewer = (viewer, "sahip-gorunumu")
        out = extra() if extra else None
        key = (fn.__name__, _db_stamp(), viewer, date.today(), _ZAKAT_SPLIT.get() if zakat else None, repr(args),
               repr(sorted(kwargs.items())), out)
        # Sonuç yerel değişkende tutulur: başka bir iş parçacığı arada kaydı atsa da KeyError olmaz.
        hit = _CACHE.get(key, _MISS)
        if hit is not _MISS:
            with _LOCKS_GUARD:
                if key in _CACHE:
                    _CACHE.move_to_end(key)  # yeni kullanıldı: en son atılır
        else:
            # aynı anda gelen istekler (Özet + ay özeti) aynı ağır hesabı ikişer kez yapmasın: ikincisi birinciyi bekler
            with _LOCKS_GUARD:
                lock = _LOCKS.setdefault(key, threading.Lock())
            with lock:
                hit = _CACHE.get(key, _MISS)
                if hit is _MISS:
                    hit = fn(*args, **kwargs)
                    keep = not extra or extra() == out  # defter dışı girdi hesap sürerken değiştiyse saklama
                    with _LOCKS_GUARD:  # atma ve ekleme tek kilit altında (eşzamanlı yazımlar yarışmasın)
                        if keep:
                            _CACHE[key] = hit
                            _CACHE.move_to_end(key)
                            while len(_CACHE) > _CACHE_MAX:
                                _CACHE.popitem(last=False)
                        # tek uçuş kilidi artık gereksiz (sonraki okumalar önbellekten); bekleyenler kendi kopyasını tutar
                        _LOCKS.pop(key, None)
        # çağıran sonucu değiştirse de önbellek bozulmasın
        if isinstance(hit, list) and all(isinstance(x, dict) for x in hit):
            return [dict(x) for x in hit]
        return _copy.deepcopy(hit)
    wrap.__name__, wrap.__doc__, wrap.__wrapped__ = fn.__name__, fn.__doc__, fn
    return wrap


def _owner_view() -> bool:
    from app import book

    return book.in_owner_view()


def _outside() -> tuple:
    """Net durumun defter dosyası DIŞINDAKİ girdileri (_memo extra): altın/döviz toplamı piyasa fiyatıyla hesaplanır
    (zakat.holdings; fiyat system.db'de, saatte bir yenilenir) ve zekât borcunun sayılıp sayılmayacağı kurulum kipine
    de bağlıdır (prefs.enabled: barındırılan sürümde açık rıza). İkisi de defter damgasını değiştirmez; net_worth ve
    ondan türeyen önbellekli hesaplar (cards_summary, upcoming.upcoming) bu değeri anahtarda taşır. Her çağrıda
    okunur: fiyatın süresi dolduysa arka plan yenilemesini eskisi gibi bu okuma başlatır."""
    from app import prefs, zakat

    hold = zakat.holdings()
    return hold["self_total"], hold["family_total"], prefs.enabled("zekat")
from app.textnorm import legal_key, merchant_name

INCOME = "gelir"
EXPENSE = "gider"
DEBT = "borc"  # borç hareketi: gelir/gider toplamına girmez, "Kalan"ı etkiler

_DEBT_STEP = {"verildi": "borç verildi", "alindi": "borç alındı", "tahsil": "tahsil edildi", "odendi": "borç ödendi"}


def _debt_row(d: dict) -> dict:
    base = {"uid": d["uid"], "source": "debt", "id": d["debt_id"], "date": d["date"], "month": d["month"],
            "merchant": d["person"], "card": None, "account": None, "bank": None, "installment": None, "fx": None,
            "note": None, "deleted": False, "debt_id": d["debt_id"], "counterparty": d["person"]}
    if d["step"] == "vazgecildi":  # tahsil edilemeyen alacak gider, silinen borç gelir; para el değiştirmedi
        kind = EXPENSE if d["direction"] == "alacak" else INCOME
        return {**base, "kind": kind, "amount": d["amount"], "category": "Borç / Alacak",
                "description": f"{d['person']} · " + ("tahsil edilemedi" if kind == EXPENSE else "borç silindi"),
                "debt_flow": d["amount"] if kind == EXPENSE else -d["amount"]}
    return {**base, "kind": DEBT, "flow": d["flow"], "amount": d["amount"], "category": "Borç / Alacak",
            "description": f"{d['person']} · {_DEBT_STEP[d['step']]}"}
CARD_SPEND = (PURCHASE, REFUND)
SAVINGS_CATEGORY = db.JAR_BUY_CATEGORY  # kumbaraya altın/döviz alımı: para harcanmadı, birikime gitti → gider sayılmaz


def _saving(r: dict) -> bool:
    return r.get("category") == SAVINGS_CATEGORY and r["kind"] in (*CARD_SPEND, EXPENSE)


def _spends(r: dict, kinds: tuple = ()) -> bool:
    """Gider sayılan satır (birikim hariç)."""
    return r["kind"] in (kinds or (*CARD_SPEND, FEE, EXPENSE)) and not _saving(r)
SUBSCRIPTION_CATEGORIES = {"Dijital Abonelik", "AI & Yazılım Abonelik"}
VARIABLE_LOOKBACK = 6  # değişken harcama geçmişi: son kaç dönem okunur (tahmin variable_estimate)
VARIABLE_WEIGHTS = (3, 2, 1)  # variable_estimate(method="weighted"): backtest seçeneği (app/card_backtest.py)


def is_variable_spend(t: dict) -> bool:
    """Kart satırı "her zamanki harcama" (değişken) mı: taksitsiz alışveriş/iade + O DÖNEMDE AÇILAN taksitli alışverişin
    ilk taksiti (1/N; U3 16.11: yeni taksitlerin ilk taksiti hiçbir yerde yoktu, tahmin sistematik düşüktü). Sonraki
    taksitler (2/N…) son ekstreden bilinir (installments), abonelikler ayrı."""
    return t["txn_type"] in CARD_SPEND and t["category"] not in SUBSCRIPTION_CATEGORIES \
        and (t["installment_no"] is None or t["installment_no"] == 1)


def variable_estimate(history: list[float], method: str = "median") -> float:
    """Geçmiş dönemlerin değişken harcamasından (eskiden yeniye) sıradaki dönemin tahmini.
    median (varsayılan; lead 16.11): son VARIABLE_LOOKBACK dönemin medyanı — ilk taksitler değişkene dahil olunca
    (is_variable_spend) canlı kopyada sistematik düşüklük kalktı (bias ≈ 0) ve tek uç aya dayanıklı. weighted: son 3
    dönem 3:2:1 (backtest seçeneği; trendi hızlı izler ama uç aya duyarlı). Karşılaştırma app/card_backtest.py."""
    if not history:
        return 0.0
    if method == "median":
        return median(history[-VARIABLE_LOOKBACK:])
    w = VARIABLE_WEIGHTS[:len(history)]
    last = history[-len(w):][::-1]  # en yeni önce
    return sum(a * b for a, b in zip(w, last)) / sum(w)


# ---------------------------------------------------------------- helpers

def ym(d: date | str) -> str:
    return str(d)[:7]


def current_period(today: date | None = None) -> str:
    """İçinde bulunulan dönem (ay dönümü ayarına göre)."""
    return db.period_of(today or date.today())


def add_months(month: str, n: int) -> str:
    y, m = map(int, month.split("-"))
    y, m = divmod((y * 12 + m - 1) + n, 12)
    return f"{y:04d}-{m + 1:02d}"


def month_range(start: str, end: str) -> list[str]:
    out, m = [], start
    while m <= end:
        out.append(m)
        m = add_months(m, 1)
    return out


def card_label(t: dict) -> str:
    holder = (t.get("card_holder") or "").title()
    return f"{t['card']} {holder}".strip()


def is_active(r: dict, month: str) -> bool:
    return r["start_month"] <= month and (not r["end_month"] or month <= r["end_month"])


def _round(x: float) -> float:
    return money.money(x) + 0.0  # tek kural: yarım yukarı (app/money.py); + 0.0: -0,00 görünmesin


# ---------------------------------------------------------------- unified rows

def _display_merchant(desc: str, aliases: dict | None) -> str:
    """Ekstredeki ad; fişten öğrenilmiş takma ad varsa marka (NEW TASTE GIDA → ESPRESSOLAB)."""
    m = merchant_name(desc)
    if aliases:
        return aliases.get(legal_key(desc)) or aliases.get(m) or m
    return m


def _sub_state(t: dict, states: dict) -> str | None:
    m = merchant_name(t["description"])
    if m in states:
        return states[m]["status"]
    return "aktif" if t["category"] in SUBSCRIPTION_CATEGORIES and t["txn_type"] == PURCHASE else None


def _card_row(t: dict, states: dict | None = None, aliases: dict | None = None) -> dict:
    inst = None
    if t["installment_no"] is not None and t["installments_left"] is not None:
        inst = f"{t['installment_no']}/{t['installment_no'] + t['installments_left']}"
    return {
        "uid": f"c{t['id']}", "source": "card", "id": t["id"],
        "date": t["txn_date"], "month": t["period"],
        "description": t["description"],
        "merchant": _display_merchant(t["description"], aliases),
        "amount": t["amount"], "kind": t["txn_type"], "category": t["category"], "subcategory": t.get("subcategory"),
        "card": card_label(t), "account": t["account"], "bank": t["bank"], "hidden": bool(t.get("hidden")),
        "installment": inst,
        "fx": f"{t['orig_amount']:g} {t['orig_currency']}" if t["orig_currency"] else None,
        "note": t["note"], "deleted": bool(t["is_deleted"]),
        "subscription": _sub_state(t, states) if states is not None else None,
    }


def _raw(e: dict) -> str | None:
    m = e.get("match")
    if m and m.get("source") == "dokum" and m.get("description"):
        return m["description"]
    return rawnote.raw_of(e.get("note"))


def _vat_lines(v) -> list[dict]:
    if not v:
        return []
    from app import vat

    return vat.lines_of(v)


def _entry_row(e: dict) -> dict:
    if e.get("debt_id"):  # borç verildi/alındı/ödendi: gelir-gider değil, sadece eldeki para
        return {**_entry_row({**e, "debt_id": None}), "kind": DEBT, "flow": 1 if e["kind"] == INCOME else -1,
                "category": "Borç / Alacak", "subcategory": None, "debt_id": e["debt_id"]}
    return {
        "uid": f"m{e['id']}", "source": "manual", "id": e["id"],
        "date": e["entry_date"], "month": e["month"],
        "description": e["description"], "merchant": e["description"],
        "amount": e["amount"], "kind": e["kind"], "category": e["category"] or "Diğer",
        # alt kategori (ana kategoriye bağlı; boş olabilir): istemci "Market › Temizlik" gösterir
        "subcategory": e.get("subcategory") if e["category"] else None,
        "card": None, "account": None, "bank": None, "installment": None, "fx": None,
        "note": e["note"], "recurring_id": e["recurring_id"], "skipped": bool(e["skipped"]), "deleted": False,
        # banka açıklaması (ham metin) ve kullanıcının kendi notu: app/rawnote.py (eşleşmiş elle kayıtta dökümün metni)
        "raw": _raw(e), "note_user": rawnote.user_note(e["note"]),
        "payment": e["payment"], "linked_txn_id": e["linked_txn_id"], "counterparty": e.get("counterparty"), "location": e.get("location"),
        "wallet_id": e.get("wallet_id"), "account_id": e.get("account_id"), "installments": e.get("installments") or 1,
        "card_last4": e.get("card_last4"), "hidden": bool(e.get("hidden")), "created_by": e.get("created_by"),
        # fiş fotoğrafı (GET /api/entries/{id}/receipt) ve hesap dökümü (GET /api/bank-import/documents/{id}/file)
        "receipt_file": e.get("receipt_file"), "bank_doc_id": e.get("bank_doc_id"),
        # fişin vergi bilgisi (app/vat.py): unvan, VKN, vergi dairesi, KDV toplamı ve oran oran dökümü
        "legal_name": e.get("legal_name"), "tax_no": e.get("tax_no"), "tax_office": e.get("tax_office"),
        "vat_total": e.get("vat_total"), "vat_lines": _vat_lines(e.get("vat_lines")),
        # eşitleme (app/sync.py): dökümdeki/ekstredeki karşılığı — "Dökümle eşleşti · Garanti · 28 Eki", geri alınabilir
        "match": e.get("match"),
        # kredi kartıyla ödendi ve ekstredeki karşılığı bulundu → kart satırı sayılır, bu satır sayılmaz
        "linked": e["linked_txn_id"] is not None,
        "awaiting_statement": e["payment"] == "kredi_karti" and e["linked_txn_id"] is None and e["kind"] == EXPENSE,
    }


CARD_ESTIMATE_CATEGORY = "Kart harcaması (ekstresiz)"


def _expected_period(p: dict, cut_days: dict[str, int]) -> str:
    """Bu ödemenin karşılığı olan (beklenen) ekstrenin dönemi (kesim ayı, YYYY-MM).
    Kartın yüklü ekstresi varsa kesim gününden: ödeme gününden önceki son kesim; yoksa ödemeden ~10 gün önce."""
    d = date.fromisoformat(p["pay_date"][:10])
    day = cut_days.get(p.get("card_last4") or "")
    if day:
        y, m = d.year, d.month
        for _ in range(3):
            last = (date(y + (m == 12), m % 12 + 1, 1) - timedelta(days=1)).day
            cut = date(y, m, min(day, last))
            if cut <= d:
                return ym(cut)
            y, m = (y - 1, 12) if m == 1 else (y, m - 1)
    return ym(d - timedelta(days=10))


def _card_payment_estimate_row(p: dict, month: str, cut_days: dict[str, int] | None = None) -> dict:
    bank = re.sub(r"\s+(KATILIM\s+)?BANKASI.*$", "", p.get("account") or "", flags=re.I).strip()
    card = f"{bank} …{p['card_last4']}".strip() if p.get("card_last4") else (bank or "Kredi kartı")
    return {"uid": f"cp{p['id']}", "source": "estimate", "id": p["id"], "date": p["pay_date"], "month": month,
            "description": f"{card} ödemesi (ekstre yok, tahmini harcama)", "merchant": card, "amount": p["amount"],
            "kind": EXPENSE, "category": CARD_ESTIMATE_CATEGORY, "card": card, "account": None, "bank": bank or None,
            "installment": None, "fx": None, "note": None, "recurring_id": None, "skipped": False, "deleted": False,
            "estimated": True, "estimate_kind": "card_payment", "card_last4": p.get("card_last4"),
            "expected_period": _expected_period(p, cut_days or {})}


def _installment_row(e: dict, k: int, month: str, amount: float) -> dict:
    n = int(e["installments"])
    row = _entry_row(e)
    if k == 0:
        return {**row, "amount": amount, "installment": f"1/{n}", "original_amount": e["amount"]}
    return {**row, "uid": f"m{e['id']}-{k}", "month": month, "amount": amount, "installment": f"{k + 1}/{n}",
            "original_amount": e["amount"], "date": db.occurrence_date(month, int(e["entry_date"][8:10])),
            "installment_of": e["id"]}


def _pending_row(r: dict, month: str, overrides: dict | None = None) -> dict:
    return {
        "uid": f"r{r['id']}-{month}", "source": "recurring", "id": r["id"],
        "date": db.recurring_due(r, month), "month": month,
        "description": r["description"], "merchant": r["description"],
        "amount": db.planned_amount(r, month, overrides), "template_amount": r["amount"], "kind": r["kind"], "category": r["category"] or "Diğer",
        "card": None, "account": None, "bank": None, "installment": None, "fx": None,
        "note": r["note"], "recurring_id": r["id"], "pending": True, "deleted": False,
        # kalemin hesabı (Maaş → banka): onayda (POST /api/recurring/{id}/confirm) istemci çapa sorusunu bununla sorar
        "account_id": r.get("account_id"),
    }


# banka dökümündeki maaş satırı ("MAAS 2026 OCAK ÖDEMESI", "ISÇI UCRET 2026 TEMMUZ ÜCRET ÖDEM…"): kategorisi
# "Diğer Gelir" kalsa da o ayın maaşı yatmış sayılır, üstüne tahmini maaş eklenmez (çift sayım)
SALARY_TEXT = re.compile(r"MAAS|UCRETODEM|PERSONELODEM|BORDRO")  # _fold boşlukları atar


def _is_salary(r: dict) -> bool:
    return (r["category"] or "") == "Maaş" or bool(r.get("gross_amount")) or "MAAS" in _fold(r["description"])


def _salary_entry(e: dict, salary_ids: set) -> bool:
    return (e["category"] == "Maaş" or (e.get("recurring_id") in salary_ids)
            or bool(SALARY_TEXT.search(_fold(e["description"] or ""))))


SALARY_GRACE_DAYS = 5  # geçmiş dönemin yatmamış maaşı beklenen günden bu kadar İŞ GÜNÜ "bekliyor" kalır (hafta sonu ve
# resmi/dini bayram app/workdays.py; 15'i Cumartesi → Pazartesi + 5 iş günü)


def salary_awaited(expected: str, today: date) -> bool:
    """Beklenen günü geçmiş maaş hâlâ beklenir mi (SALARY_GRACE_DAYS iş günü içinde)."""
    return workdays.add_business_days(expected, SALARY_GRACE_DAYS) >= today


def _salary_decision_entries(month: str, entries: list[dict] | None) -> list[dict]:
    """"Maaş yattı mı" kararı için kayıtlar. Ortak defter üyesi süzülmüş veri görür (gizli hesaba yatan maaş yok);
    karar süzülmemiş kayıtlarla verilir (book.owner_view): sahip ve üye aynı ufku ve beklenen geliri görür. Gösterilen
    tutarlar yine süzülü kaynaklardan. Üye değilse verilen kayıtlar (yoksa dönemin kayıtları)."""
    from app import book

    if book.member():
        with book.owner_view():
            return db.list_entries(month)
    return db.list_entries(month) if entries is None else entries


def salary_realized(month: str, recurring: list[dict], entries: list[dict],
                    overrides: dict | None = None) -> dict[int, dict]:
    """O dönemin maaşı KALEM BAŞINA yattı mı: {maaş kalemi id: o dönemin maaşı sayılan kayıt}. Yalnız etkin, gelir türü
    maaş kalemleri (_is_salary). Kalemin kendisine bağlı (recurring_id) atlanmamış gelir kaydı varsa o. Bağsız maaş
    satırları (dökümden "MAAS …", kategori Maaş; recurring_id BOŞ — silinmiş/pasif başka bir kaleme bağlı kayıt o
    kalemindir, kalan kalemi yatmış yapmaz) — fark/ikramiye/prim/açık sözcüklü ya da planlananın %50'sinden küçük satır
    hiçbir zaman maaş sayılmaz (db.is_salary_extra, SALARY_MIN_SHARE):
      - tek maaş kalemi: kalan herhangi biri o kalemin maaşıdır (banka metni kalemin adını taşımaz)
      - birden çok maaş kalemi (iki iş, 1'i ve 15'i; ailede iki kişi): her satır EN İYİ eşleşen kaleme, bir kez
        (db.salary_entry_fit: işveren/kalem adı > hesap > gün ≤3 iş günü > tutar ±%20). İkinci tur: ilk turda kimseye
        uymayan satır kalan kaleme gün yakınlığıyla (≤3 iş günü, tutar ≥ planlananın %50'si; zamlı maaş). Uymayan satır
        hiçbir kalemi "yattı" yapmaz: biri yatınca ötekinin beklenen geliri silinmez.
    Birden çok kayıt varsa en erken tarihlisi döner (salary_arrived "bugüne kadar yattı mı" ona bakar)."""
    sal = [r for r in recurring if r["kind"] == INCOME and _is_salary(r) and is_active(r, month)]
    if not sal:
        return {}
    ids = {r["id"] for r in sal}
    inc = [e for e in entries if e["kind"] == INCOME and e["month"] == month and not e["skipped"]]
    got: dict[int, dict] = {}
    for e in sorted(inc, key=lambda x: (x["entry_date"], x["id"] or 0)):
        if e["recurring_id"] in ids:
            got.setdefault(e["recurring_id"], e)
    free = [e for e in inc if not e["recurring_id"] and not e.get("former_recurring_id") and _salary_entry(e, ids)
            and not db.is_salary_extra(e["description"])]
    open_ = [r for r in sal if r["id"] not in got]
    if not open_ or not free:
        return got
    ov = db.recurring_overrides() if overrides is None else overrides
    planned = {r["id"]: db.planned_amount(r, month, ov) for r in open_}
    free = [e for e in free if any((e["amount"] or 0) >= planned[r["id"]] * db.SALARY_MIN_SHARE for r in open_)]
    if len(sal) == 1:
        free = [e for e in free if (e["amount"] or 0) >= planned[open_[0]["id"]] * db.SALARY_MIN_SHARE]
        if db.salary_lead(open_[0], month):
            # maaş sonraki dönemi fonluyor (15 Kas maaşı Kasım dönemi 17 Kas – 16 Ara): bağsız satır tarihinin
            # takvim dönemine değil kalemin en yakın dönemine sayılır; başka döneminki bu dönemi "yattı" yapmaz
            free = [e for e in free if db._nearest_recurring_month(open_[0], e["entry_date"]) == month]
        if free:
            got[open_[0]["id"]] = min(free, key=lambda x: (x["entry_date"], x["id"] or 0))
        return got
    used: set = set()
    for loose in (False, True):
        pairs = []
        for r in (r for r in open_ if r["id"] not in got):
            due = db.recurring_due(r, month)
            emp = [_fold(x["employer"]) for x in db.salary_changes(r["id"]) if x.get("employer")]
            for e in (e for e in free if (e["id"] or 0) not in used):
                fit = db.salary_entry_fit(r, e, due, planned[r["id"]], emp, loose)
                if fit is not None:
                    pairs.append((fit, r["id"], e["entry_date"], e["id"] or 0, e))
        for _fit, rid, _d, eid, e in sorted(pairs, key=lambda x: x[:4]):
            if rid in got or eid in used:
                continue
            got[rid] = e
            used.add(eid)
    return got


def primary_salary(month: str, recurring: list[dict], overrides: dict | None = None) -> dict | None:
    """Birincil maaş: o dönem etkin maaş kalemlerinden beklenen tutarı en büyük olan (eşitse önce açılan)."""
    sal = [r for r in recurring if r["kind"] == INCOME and _is_salary(r) and is_active(r, month)]
    if not sal:
        return None
    ov = db.recurring_overrides() if overrides is None else overrides
    return max(sal, key=lambda r: (db.planned_amount(r, month, ov), -r["id"]))


# Gecikmiş maaş (lead 16.11, P6): cari dönemin maaşı beklenen günden SALARY_GRACE_DAYS iş günü sonra hâlâ yatmadıysa
# "bekliyor" değil "Gecikti — maaş yattı mı?" (push "… yatmadı mı?" bildirimiyle aynı dil). Satır görünür ama hiçbir
# beklenen gelir toplamına (Özet pending.income, plan gelir/kümülatif/parts, Maaş gelince, Dönem sonu) girmez.
# actions: istemcinin satırda sunacağı seçenekler (kod → mevcut uç):
#   yatti_dokum  → döküm yükle (içe aktarma maaşı bağlar)
#   yatti_elle   → POST /api/recurring/{id}/confirm {month} (elle "yattı")
#   bu_ay_yok    → POST /api/recurring/{id}/skip {month} ("bu ay yok")
LATE_STATUS = "gecikti"
LATE_TITLE = "Gecikti — maaş yattı mı?"
LATE_ACTIONS = ("yatti_dokum", "yatti_elle", "bu_ay_yok")


def is_late(r: dict) -> bool:
    """Gecikmiş maaş satırı mı (beklenen gelire sayılmaz)."""
    return r.get("status") == LATE_STATUS


def pending_recurring(month: str, recurring: list[dict], entries: list[dict], today: date | None = None) -> list[dict]:
    """Dönemin girilmemiş sabit kalemleri. today: hesabın günü (geçmiş tarihli hesapta o gün; verilmezse bugün) —
    "geçmiş dönem mi" ve maaş toleransı (salary_awaited) ona göre."""
    today = today or date.today()
    done = {e["recurring_id"] for e in entries if e["recurring_id"] and e["month"] == month}
    ov = db.recurring_overrides()
    # maaş kalem başına: o kalemin bu dönemki maaşı (bağlı ya da en iyi eşleşen bağsız maaş satırı) yattıysa "bekliyor"
    # gösterilmez; yatmadıysa (ikinci iş, ailede öbür kişi) beklenen gelirde kalır
    realized = salary_realized(month, recurring, _salary_decision_entries(month, entries), ov)
    past = month < current_period(today)
    out = []
    for r in recurring:
        if not is_active(r, month):
            continue
        if db.FREQ_DAYS.get(r.get("frequency") or ""):  # haftalık / 2 haftalık: dönemin oluşumlarından girilmeyenler
            n_done = sum(1 for e in entries if e["recurring_id"] == r["id"] and e["month"] == month)
            for i, d in enumerate(db.recurring_dates(r, month)[n_done:], start=n_done):
                out.append({**_pending_row(r, month, ov), "uid": f"r{r['id']}-{month}-{i}", "date": d})
            continue
        if r["id"] in done:
            continue
        row = _pending_row(r, month, ov)
        is_salary = r["kind"] == INCOME and _is_salary(r)
        if is_salary and r["id"] in realized:  # o kalemin bu dönemki maaşı dökümden gelmiş: "bekliyor" gösterme
            continue
        if past and is_salary and salary_awaited(row["date"], today):
            # beklenen gün hafta sonu/bayrama denk gelmiş olabilir (15'i Cumartesi → Pazartesi yatar): dönem bitse de
            # tolerans içinde maaş "bekliyor" kalır (Maaş gelince'ye girer; lead 16.11 kayma A)
            out.append(row)
            continue
        if not past and is_salary and row["date"] < today.isoformat() and not salary_awaited(row["date"], today):
            row = {**row, "status": LATE_STATUS, "status_label": LATE_TITLE, "actions": list(LATE_ACTIONS)}
            out.append(row)
            continue
        if past and is_salary:
            # maaş tahmini GERÇEK gelire sayılır (ayrılmaz): dökümü yüklenmemiş/elle giren kullanıcıda geçmiş aylar
            # gelirsiz görünmesin. Ayrılan yalnız ekstresiz kart ödemesi tahmini (gider şişmesin). Kullanıcı kararı 30.10.
            row = {**row, "pending": False, "estimated": False, "salary_estimate": True, "source": "estimate",
                   "description": f"{r['description']} (tahmini, döküm yok)"}
        out.append(row)
    return out


def _rows_at(month: str | None, include_deleted: bool, today: date | None) -> list[dict]:
    """_all_rows; today bugünse (ya da verilmemişse) kwarg'sız çağrılır: önbellek anahtarı ikiye bölünmesin."""
    if today is None or today == date.today():
        return _all_rows(month, include_deleted)
    return _all_rows(month, include_deleted, today=today)


def transactions(month: str | None, include_deleted: bool = False, include_estimates: bool = False,
                 today: date | None = None) -> list[dict]:
    """Birleşik işlem listesi. TAHMİNİ satırlar (estimated: ekstresiz kart ödemesi) gerçek değildir: varsayılan listede
    ve hiçbir gerçek toplamda (özet, bütçe, istatistik, kıyas, dönem özeti) yer almaz; ayrı gösterilmek için
    include_estimates=True ya da estimates().
    Değişmez I9'un bilinçli istisnası (kullanıcı kararı 30.10): dökümü olmayan GEÇMİŞ ayın maaş tahmini estimated
    DEĞİLDİR (salary_estimate=True); gerçek gelire sayılır, aksi hâlde döküm yüklemeyen kullanıcıda geçmiş aylar
    gelirsiz görünür. O ayın gerçek maaşı (döküm ya da elle kayıt) gelince tahmin kendiliğinden kalkar.
    today: hesabın günü (geçmiş tarihli hesapta; "geçmiş dönem" ve maaş toleransı pending_recurring'de ona göre).
    Test: tests/test_card_estimate.py::test_salary_estimated_for_months_without_statement."""
    rows = _rows_at(month, include_deleted, today)
    return rows if include_estimates else [r for r in rows if not r.get("estimated")]


def estimates(month: str | None, today: date | None = None) -> list[dict]:
    """Sadece tahmini satırlar (en yeni önce)."""
    return [r for r in _rows_at(month, False, today) if r.get("estimated")]


def estimate_item(r: dict) -> dict:
    """Özet/istatistik yanıtındaki tahmini kalem: ne, ne kadar, hangi ekstre bekleniyor."""
    card = r.get("estimate_kind") == "card_payment"
    return {"uid": r["uid"], "source": "card_payment" if card else "recurring", "kind": r["kind"],
            "title": r["card"] if card else r["merchant"], "amount": r["amount"], "date": r["date"], "month": r["month"],
            "card": r.get("card") if card else None, "card_last4": r.get("card_last4"), "bank": r.get("bank"),
            "expected_period": r.get("expected_period"), "recurring_id": r.get("recurring_id")}


def _estimate_totals(rows: list[dict]) -> dict:
    return {"estimated_expense": _round(sum(r["amount"] for r in rows if r["kind"] == EXPENSE)),
            "estimated_income": _round(sum(r["amount"] for r in rows if r["kind"] == INCOME))}


@_memo(zakat=False)
def _all_rows(month: str | None, include_deleted: bool = False, today: date | None = None) -> list[dict]:
    states, aliases = db.subscription_states(), db.merchant_aliases()
    card = [_card_row(t, states, aliases) for t in db.card_transactions(include_deleted, period=month)]
    entries = db.list_entries(month)
    rows = []
    for e in entries:
        if int(e.get("installments") or 1) <= 1:
            rows.append(_entry_row(e))
    # taksitli kart harcamaları: her taksit kendi döneminde (önceki aylarda yapılanların bu aya düşen taksiti dahil)
    for e in db.installment_entries():
        for k, m, amt in db.installment_parts(e):
            if month and m != month:
                continue
            if e["linked_txn_id"] and k > 0:  # ekstreyle eşleşti: sonraki taksitler ekstrelerden gelir
                continue
            rows.append(_installment_row(e, k, m, amt))
    # ekstresi olmayan dönemlerin kart ödemesi: o dönemin kart harcaması bilinmiyor, ödeme tutarı TAHMİNİ satır olur
    # (gerçek toplamlara girmez, ayrı gösterilir); ekstre yüklenince kendiliğinden kalkar.
    # Kartın yüklenen ilk ekstresinden eski ödemeler (before_first: bankanın arşivi, çoğunlukla 12 aydan eski) hiç gösterilmez.
    cut_days: dict[str, int] = {}
    for st in db.list_statements():  # en yeni önce: kartın son kesim günü
        cut_days.setdefault(st["card_no"][-4:], int(st["period_end"][8:10]))
    for p in db.card_payments_without_statement():
        if p.get("before_first"):
            continue
        pm = db.period_of(p["pay_date"])
        if not month or pm == month:
            rows.append(_card_payment_estimate_row(p, pm, cut_days))
    out = _apply_splits(card + rows) + [_debt_row(d) for d in db.debt_rows(month)]
    if month:
        out += pending_recurring(month, db.list_recurring(), entries, today)
    else:  # tüm aylar (trend, devreden): dökümü olmayan geçmiş aylardaki maaş tahminleri de girsin
        cur = current_period(today)
        recs = db.list_recurring()
        by_m: dict[str, list] = defaultdict(list)
        for e in entries:
            by_m[e["month"]].append(e)
        starts = [r["start_month"] for r in recs if r["kind"] == INCOME]
        m = min(starts) if starts else cur
        while m < cur:
            out += [r for r in pending_recurring(m, recs, by_m.get(m, []), today)
                    if r.get("estimated") or r.get("salary_estimate")]
            m = add_months(m, 1)
    # güvenlik ağı: alt kategori yalnız kendi ana kategorisinin listesindeyse gösterilir (kategori başka yoldan
    # değiştiyse — kişiye kategori, eşleşmeyi geri alma — eski alt kategori yeni ana kategoriye taşınmaz)
    valid = {(c, n) for c, names in db.subcategories_map().items() for n in names}
    for r in out:
        if r.get("subcategory") and (r["category"], r["subcategory"]) not in valid:
            r["subcategory"] = None
    _mark_zakat(out)
    return sorted(out, key=lambda r: (r["date"], r["uid"]), reverse=True)


# ---------------------------------------------------------------- zekât ayrı grup (yetenek zakat_category)

ZAKAT_GROUP = "Zekât"  # raporlama grubu: DB'de kategori yok, satırın kategorisi "Bağış & Sadaka" kalır
# Kırılımda ayrı "Zekât" grubu yalnız isteyen istemciye (?zakat=1; eski istemci süzgeci category ile karşılaştırır,
# grup dokununca boş kalırdı). Bütçe her zaman ayrı (budgets). Önbellek anahtarında (_memo) yer alır.
_ZAKAT_SPLIT: ContextVar[bool] = ContextVar("zakat_split", default=False)
DONATION_CATEGORY = "Bağış & Sadaka"  # app/donations.CATEGORY (döngüsel içe aktarma olmasın diye burada da)


def _zakat_links() -> tuple[set[int], set[int]]:
    """Zekât ödemesine bağlı (elle kayıt id'leri, kart işlemi id'leri): zakat_payments.entry_id / txn_id, eşleşmenin iki
    yanı dahil (elle kayıt ↔ ekstre satırı: entries.linked_txn_id). Tablo/sütun yoksa (eski ya da boş defter) boş."""
    import sqlite3

    with db.connect() as c:
        try:
            pays = c.execute("SELECT entry_id, txn_id FROM zakat_payments "
                             "WHERE entry_id IS NOT NULL OR txn_id IS NOT NULL").fetchall()
        except sqlite3.OperationalError:  # zakat_payments ya da entry_id/txn_id sütunu henüz yok
            return set(), set()
        if not pays:
            return set(), set()
        links = c.execute("SELECT id, linked_txn_id FROM entries WHERE linked_txn_id IS NOT NULL").fetchall()
    ents = {e for e, _ in pays if e is not None}
    txns = {t for _, t in pays if t is not None}
    txns |= {t for e, t in links if e in ents}   # zekât kaydı ekstreyle eşleşti: sayılan kart satırı
    ents |= {e for e, t in links if t in txns}   # zekât diye işaretlenen kart satırının eşleşmiş elle kaydı
    return ents, txns


def _mark_zakat(rows: list[dict]) -> None:
    """Zekât ödemesine bağlı "Bağış & Sadaka" satırlarına donation_kind "zekat" (istemci rozeti; Özet/İstatistik'te ayrı
    "Zekât" grubu: report_category). Kategori değişmez, toplamlar değişmez. Ortak defterde Zekât sayfası üyeye
    kapalıysa işaret yok (sayfanın verisi sızmasın)."""
    from app import book

    rules = book.active()
    if rules and "zekat" in (rules.get("hidden_pages") or []):
        return
    ents, txns = _zakat_links()
    if not (ents or txns):
        return
    for r in rows:
        if r.get("category") != DONATION_CATEGORY:
            continue
        src, rid = r.get("source"), r.get("id")
        if (src == "manual" and rid in ents) or (src == "card" and rid in txns):
            r["donation_kind"] = "zekat"


@contextmanager
def zakat_split(on: bool = True):
    """Bu blokta kategori kırılımları zekâtı ayrı "Zekât" grubunda verir (istemci ?zakat=1)."""
    token = _ZAKAT_SPLIT.set(bool(on))
    try:
        yield
    finally:
        _ZAKAT_SPLIT.reset(token)


def report_category(r: dict, split: bool | None = None) -> str:
    """Raporlardaki kategori grubu: ayrım açıksa (split; verilmezse zakat_split bloğu) zekâta bağlı satır "Zekât",
    diğerleri kendi kategorisi."""
    on = _ZAKAT_SPLIT.get() if split is None else split
    return ZAKAT_GROUP if on and r.get("donation_kind") == "zekat" else r["category"]


def _apply_splits(rows: list[dict]) -> list[dict]:
    """Bölünmüş harcama: ana satır kalan tutarla, her alt kalem kendi kategorisinde ayrı satır.
    Alt kalem ana satırın tarih/kart/eşleşme bilgilerini taşır; toplamlar ve kategoriler doğal olarak doğru çıkar."""
    sm = db.splits_map()
    if not sm:
        return rows
    out = []
    for r in rows:
        key = ("card", r["id"]) if r["source"] == "card" else ("entry", r["id"]) if r["source"] == "manual" else None
        parts = sm.get(key) if key and r["kind"] in (PURCHASE, EXPENSE) else None
        if not parts:
            out.append(r)
            continue
        used = sum(p["amount"] for p in parts)
        # güvenlik ağı (I6): alt kalemler ana tutarı aşıyorsa ana satır eksiye düşmez, alt kalemler oranla gösterilir
        # (veri db.fit_overflowing_splits ile düzeltilir); toplam her zaman ana tutar
        scale = r["amount"] / used if money.gt(used, r["amount"]) and used else 1.0
        out.append({**r, "amount": _round(max(0.0, r["amount"] - used)), "split_total": _round(min(used, r["amount"])),
                    "original_amount": r["amount"]})
        for p in parts:
            child = {**r, "uid": f"{r['uid']}s{p['id']}", "amount": _round(p["amount"] * scale), "category": p["category"],
                     "subcategory": None,  # alt kalem kendi kategorisinde; ana satırın alt kategorisi ona geçmez
                     "description": f"{r['description']} · {p['description'] or p['category']}",
                     "split_of": r["uid"], "split_origin": p["origin"]}
            if p.get("debt_id"):  # ortak harcamada başkasının payı: gider değil, ona alacak (para senden çıktı)
                child.update(kind=DEBT, flow=-1, debt_id=p["debt_id"], counterparty=p.get("person"),
                             description=f"{r['description']} · {p.get('person')} payı")
            out.append(child)
    return out


# ---------------------------------------------------------------- monthly summary

def _totals(rows: list[dict]) -> dict:
    live = [r for r in rows if not r.get("deleted") and not r.get("skipped") and not r.get("pending") and not r.get("linked")]
    income = sum(r["amount"] for r in live if r["kind"] == INCOME)
    savings = sum(r["amount"] for r in live if _saving(r))
    live = [r for r in live if not _saving(r)]
    card_spend = sum(r["amount"] for r in live if r["kind"] in CARD_SPEND)
    fees = sum(r["amount"] for r in live if r["kind"] == FEE)
    manual = sum(r["amount"] for r in live if r["kind"] == EXPENSE)
    # elle girilmiş kart harcaması, ekstresi henüz gelmedi (manual_expense'in içinde; ekstre gelince kart satırıyla eşleşir)
    card_pending = sum(r["amount"] for r in live if r["kind"] == EXPENSE and r.get("awaiting_statement"))
    refunds = -sum(r["amount"] for r in live if r["kind"] == REFUND)
    expense = card_spend + fees + manual
    # borç verip almak gelir/gider değil ama eldeki parayı değiştirir
    debt_flow = sum(r["flow"] * r["amount"] for r in live if r["kind"] == DEBT) + sum(r.get("debt_flow", 0) for r in live)
    out = {k: _round(v) for k, v in dict(income=income, card_spend=card_spend, fees=fees, manual_expense=manual,
                                         refunds=refunds, expense=expense, net=income - expense, debt_flow=debt_flow,
                                         savings=savings, cash_net=income - expense - savings + debt_flow,
                                         card_pending=card_pending).items()}
    # istemci kendisi hesaplamasın (S1): Özet 'Kalan' = net; Sade görünüm 'Kalan' = net − birikime ayrılan;
    # gider kırılımında elle girilmiş ama ekstresi beklenen kart harcaması 'Kart' tarafında
    out["left"] = out["net"]
    out["left_after_savings"] = _round(income - expense - savings)
    out["card_spend_incl_pending"] = _round(card_spend + card_pending)
    out["manual_expense_excl_card_pending"] = _round(manual - card_pending)
    return out


def counts(r: dict) -> tuple[bool, bool]:
    """Satır gerçek gidere / gelire sayılır mı (_totals ile aynı kural, tek yer): silinen, atlanan, bekleyen, eşleşmiş
    (linked) ve tahmini satır hiçbirine girmez; birikim (altın/döviz alımı) gider değil; iade gideri düşürür (eksi tutar);
    kart ödemesi (odeme) ve borç hareketi ikisine de girmez."""
    if r.get("deleted") or r.get("skipped") or r.get("pending") or r.get("linked") or r.get("estimated"):
        return False, False
    return _spends(r), r["kind"] == INCOME


TOTALS_DEFINITIONS = {  # metinler app/terms.py terimleriyle
    "expense": "Gider: kart harcaması + faiz/ücret + elle gider − iadeler. Birikime ayrılan (altın/döviz alımı), kart "
               "ödemesi, borç hareketi ve bekleyen kayıtlar dahil değil.",
    "income": "Gelir: gerçekleşen gelir kayıtları (bekleyenler dahil değil). Hesaba işleyen faiz geliri de dahildir, "
              "ayrıca gösterilir (arındırılacak).",
    "left": f"{terms.LEFT}: gelir − gider.",
    "left_after_savings": f"{terms.LEFT_AFTER_SAVINGS}: gelir − gider − birikime ayrılan (altın/döviz alımı).",
    "cash_net": "Eldeki paraya etkisi: gelir − gider − birikime ayrılan ± borç/alacak hareketleri.",
}


def _group(rows: list[dict], key: str) -> list[dict]:
    """key "category": raporlama grubu (report_category; zekât ayrı "Zekât")."""
    agg: dict[str, dict] = defaultdict(lambda: {"amount": 0.0, "count": 0})
    of = report_category if key == "category" else (lambda r: r[key])
    for r in rows:
        k = of(r)
        agg[k]["amount"] += r["amount"]
        agg[k]["count"] += 1
    out = [{"name": k, "amount": _round(v["amount"]), "count": v["count"]} for k, v in agg.items() if money.gt(v["amount"], 0)]
    return sorted(out, key=lambda x: -x["amount"])


def _group_categories(rows: list[dict]) -> list[dict]:
    """Kategori dağılımı (_group ile aynı) + alt kategori kırılımı: ana kategoride alt kategorili satır varsa
    children [{name, amount, count}] (en büyükten); alt kategorisi olmayan kalan {name: null} ile en sonda.
    Alt kategorisi hiç olmayan ana kategoride children anahtarı yoktur (eski yanıtla aynı)."""
    out = _group(rows, "category")
    subs: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        if r.get("subcategory"):
            subs[report_category(r)].append(r)
    for g in out:
        if not subs.get(g["name"]):
            continue
        mine = [r for r in rows if report_category(r) == g["name"]]
        kids = _group([r for r in mine if r.get("subcategory")], "subcategory")
        rest = [r for r in mine if not r.get("subcategory")]
        left = sum(r["amount"] for r in rest)
        if rest and money.gt(left, 0):
            kids.append({"name": None, "amount": _round(left), "count": len(rest)})
        if kids:
            g["children"] = kids
    return out


def reference_month(today: date | None = None) -> str:
    """Kıyas/öneri için 'son tam ay': en son yüklenen ekstrenin ayı (yoksa geçen ay)."""
    periods = [st["period"] for st in db.list_statements()]
    return max(periods) if periods else add_months(ym(today or date.today()), -1)


@_memo(zakat=False)  # her ekran /api/meta'yı çağırıyor: tüm kart işlemleri ve kayıtlar her istekte okunmasın
def available_months() -> list[str]:
    ms = {t["period"] for t in db.card_transactions()} | {e["month"] for e in db.list_entries()}
    ms.add(current_period())
    return sorted(ms, reverse=True)


@_memo  # veri değişmedikçe (dosya damgası) ve gün dönmedikçe tekrar hesaplanmaz
def summary(month: str, today: date | None = None) -> dict:
    rows = transactions(month, today=today)
    live = [r for r in rows if not r.get("skipped") and not r.get("pending") and not r.get("linked")]
    expenses = [r for r in live if _spends(r)]
    spend = [r for r in live if _spends(r, CARD_SPEND)]

    statements = [s for s in db.list_statements() if s["period"] == month]
    pending = [r for r in rows if r.get("pending")]

    # Son 12 ay trend (gelir vs gider)
    all_rows = transactions(None, today=today)
    by_month: dict[str, list] = defaultdict(list)
    for r in all_rows:
        by_month[r["month"]].append(r)
    # tahmini satırlar (ekstresiz kart ödemesi, dökümsüz maaş) gerçek toplamlara girmez; ayrı katman olarak gelir
    est_by_month: dict[str, list] = defaultdict(list)
    for r in estimates(None, today=today):
        est_by_month[r["month"]].append(r)
    trend_months = sorted(set(by_month) | set(est_by_month))[-12:]
    trend = [{"month": m, **{k: v for k, v in _totals(by_month.get(m, [])).items() if k in ("income", "expense", "net")},
              **_estimate_totals(est_by_month.get(m, []))}
             for m in trend_months]

    # Önceki dönemlerden artan para bu döneme devreder (eksi devretmez: açık, kart borcu olarak zaten görünür)
    carry = 0.0
    for m in sorted(by_month):
        if m >= month:
            break
        carry = max(0.0, carry + _totals(by_month[m])["cash_net"])
    totals = _totals(rows)
    totals["carry_in"] = _round(carry)
    totals["balance"] = _round(carry + totals["cash_net"])
    open_try = [d for d in db.list_debts(open_only=True, today=today) if d["asset"] == "TRY"]
    totals["receivable"] = _round(sum(d["remaining"] for d in open_try if d["direction"] == "alacak"))
    totals["payable"] = _round(sum(d["remaining"] for d in open_try if d["direction"] == "borc"))
    est = estimates(month, today=today)
    totals.update(_estimate_totals(est))

    from app import book

    totals["fees_hidden"] = book.hide_fees()  # ortak defterde faiz gizli: istemci faiz kutusunu göstermesin
    # gelirin içindeki faiz geliri (vadesizde gecelik faiz vb.): gelire DAHİL, Özet'te "içinde faiz geliri ₺X ·
    # arındırılacak" diye ayrıca gösterilir (interest_alarm ile aynı ölçüt). Ortak defterde faiz gizliyse 0.
    totals["interest_income"] = 0.0 if totals["fees_hidden"] else _round(sum(
        r["amount"] for r in rows if is_interest_income(r) and not (r.get("deleted") or r.get("skipped")
                                                                    or r.get("pending") or r.get("linked"))))
    by_category = _group_categories(expenses)
    exp = expected(month, today=today)
    paid = interest_paid(month, rows, statements)
    return {
        "month": month,
        # dönemin adı (başladığı ay; anahtar değil) ve aralığı: istemciler aynı kuralı kullanır (db.period_name_month)
        "period": {"name": period_name(month, year=False), "label": period_name(month), "span": period_span(month),
                   "start": period_bounds(month)[0].isoformat(), "end": period_bounds(month)[1].isoformat()},
        "totals": totals,
        "vs_prev": _vs_prev(month, totals, by_month, today or date.today()),
        # "expected": Beklenen'in (i) metni, yalnız beklenen varken (o dönemde hangi bekleyenler varsa onları sayar)
        "definitions": {**TOTALS_DEFINITIONS, **({"expected": _expected_text(exp["parts"])} if exp else {})},
        # gerçek toplamlara (expense, by_category, budgets, trend.expense) GİRMEYEN tahmini kalemler: ekstre bekleniyor
        "estimated_items": [estimate_item(r) for r in sorted(est, key=lambda r: (r["date"], r["uid"]))],
        "budgets": budgets(month, by_category),
        "pending": {
            "income": _round(sum(r["amount"] for r in pending if r["kind"] == INCOME and not is_late(r))),
            # gecikmiş maaş (is_late): satırı görünür, yukarıdaki beklenen gelire girmez
            "late_income": _round(sum(r["amount"] for r in pending if r["kind"] == INCOME and is_late(r))),
            "late_count": sum(1 for r in pending if is_late(r)),
            "expense": _round(sum(r["amount"] for r in pending if r["kind"] == EXPENSE)),
            "count": len(pending),
        },
        "by_category": by_category,
        "by_merchant": _group(spend + [r for r in live if _spends(r, (EXPENSE,))], "merchant")[:15],
        "by_card": _group(spend, "card"),
        "statements": statements,
        "trend": trend,
        "insights": insights(month, today=today),
        # bu dönemin taksitleri (yetenek "summary_installments"): harcamaya EKLENMEZ, kırılımdır — installments_due
        "installments": {k: v for k, v in installments_due(month, today=today).items() if k != "items"},
        # dönem sonu tahmini (yetenek "summary_expected"; finance.expected = Planlama'nın bu ayki satırı). Toplamlara
        # (totals, by_category, budgets, trend) hiçbir şey EKLEMEZ; geçmiş dönemde null
        "expected": exp,
        # "Bu dönem ödenen faiz ve ücret" kartı (yetenek "summary_interest_paid"; interest_paid). Ortak defterde faiz
        # gizliyse null (kart yok)
        "interest_paid": paid,
        # Özet faiz satırı (yetenek "summary_interest_latest"; first_look.latest_fees): kart başına son ekstredeki faiz ve
        # ücret, dönem adı yerine ekstreye dayalı ("Son ekstrelerinde faiz ve ücret ₺X"). Ortak defterde gizliyse null
        "interest_latest": _latest_fees(today),
        # dönemde ödenen kart ekstreleri (yetenek "summary_card_payments"; card_payments_in): BİLGİ, toplamlara katılmaz
        "card_payments": card_payments_in(month),
    }


def _latest_fees(today: date | None) -> dict | None:
    from app import first_look

    return first_look.latest_fees(today)


def interest_paid(month: str, rows: list[dict] | None = None, statements: list[dict] | None = None) -> dict | None:
    """Özet'teki "Bu dönem ödenen faiz ve ücret ₺X" kartı (istemci toplamasın). total: dönemin faiz/ücret satırları —
    totals.fees ile AYNI sayım (_totals: silinen, atlanan, bekleyen, eşleşmiş satır yok) ve Faiz sayfasının (GET
    /api/interest by_month) o ayı; interest / tax / fee: interest_type ile kırılım (vergi: BSMV/KKDF, ücret: aidat vb.,
    interest: geri kalan faiz ve vade farkı). state: "var" (total > 0) | "yok" (bu dönemin kart ekstresi var, faiz yok) |
    "ekstre_yok" (kart var, bu dönemin ekstresi henüz yüklenmedi: "faiz ödemedin" demek için erken). has_cards: hiç kart
    ekstresi yoksa false (kart gösterilmez). Faiz GELİRİ burada yok (totals.interest_income, ayrı satır).
    last_period: state "ekstre_yok" iken kart ekstresi olan EN SON önceki dönem {month, name ("Ekim"), label, total,
    interest, tax, fee, count, statements, state var|yok} — Özet "Ekim döneminde ödenen faiz ve ücret ₺X" ("Bu dönemin
    ekstresi gelince güncellenir"); öncesinde de ekstre yoksa null. Dönem anahtarı Özet'le aynı (kart satırı ekstrenin
    kesim ayına yazılır; otomatik ay dönümü en geç kesim gününün ertesi olduğundan kesim o dönemin içindedir).
    Ortak defterde faiz gizliyse None."""
    from app import book

    if book.hide_fees():
        return None
    all_st = db.list_statements()
    here = len([s for s in all_st if s["period"] == month]) if statements is None else len(statements)
    out = {**_fee_parts(transactions(month) if rows is None else rows), "statements": here, "has_cards": bool(all_st)}
    out["state"] = "var" if money.gt(out["total"], 0) else "yok" if here else "ekstre_yok"
    out["last_period"] = None
    if out["state"] == "ekstre_yok":
        prev = max((s["period"] for s in all_st if s["period"] < month), default=None)
        if prev:
            lp = _fee_parts(transactions(prev))
            out["last_period"] = {"month": prev, "name": period_name(prev, year=False), "label": period_name(prev), **lp,
                                  "statements": len([s for s in all_st if s["period"] == prev]),
                                  "state": "var" if money.gt(lp["total"], 0) else "yok"}
    return out


def _fee_parts(rows: list[dict]) -> dict:
    """Dönem satırlarından faiz/ücret toplamı ve kırılımı (_totals ile aynı süzgeç): total, interest, tax, fee, count."""
    live = [r for r in rows if r["kind"] == FEE and not (r.get("deleted") or r.get("skipped") or r.get("pending")
                                                         or r.get("linked"))]
    by: dict[str, float] = defaultdict(float)
    for r in live:
        t = interest_type(r.get("description") or "")
        by["tax" if t in TAX_KINDS else "fee" if t in FEE_KINDS else "interest"] += r["amount"]
    return {"total": _round(sum(r["amount"] for r in live)), "interest": _round(by["interest"]), "tax": _round(by["tax"]),
            "fee": _round(by["fee"]), "count": len(live)}


def _vs_prev(month: str, totals: dict, by_month: dict, today: date) -> dict | None:
    """Özet'teki "geçen döneme göre": başlıktaki gider (totals.expense) ile AYNI sayım kuralı (_totals) ve aynı dönem
    tanımı. İçinde bulunulan dönemde geçen dönemin AYNI GÜNÜNE kadarki gider (ör. 5. gün ↔ geçen dönemin 5. günü);
    biten dönemde iki dönemin tamamı. Geçen dönemin satırı tarihine göre süzülür (taksit dilimi gibi eski tarihli satır
    dönemin başında sayılır). incomplete: geçen dönemde kart ekstresi vardı, bu dönemde henüz yok (rakam ekstreyle artar)."""
    prev = add_months(month, -1)
    a, b = period_bounds(month)
    pa, pb = period_bounds(prev)
    if today < a:
        return None  # gelecek dönem
    rows = by_month.get(prev, [])
    if today <= b:
        day = (today - a).days  # 0 = dönemin ilk günü
        cut = min(pb, pa + timedelta(days=day))
        rows = [r for r in rows if str(r["date"])[:10] <= cut.isoformat()]
        basis = "same_day"
    else:
        day, basis = (b - a).days, "full"
    before = _totals(rows)["expense"]
    now = totals["expense"]
    card = lambda rs: any(r.get("source") == "card" for r in rs)  # noqa: E731
    return {"basis": basis, "day": day + 1, "prev_month": prev, "prev_name": period_name(prev, year=False),
            "current": now, "prev": _round(before), "diff": _round(now - before), "change": _change(now, before),
            "incomplete": basis == "same_day" and card(by_month.get(prev, [])) and not card(by_month.get(month, []))}


# ---------------------------------------------------------------- tasarruf: abonelikler + kısma hedefleri

def subscription_groups(states: dict | None = None) -> dict[str, list[dict]]:
    """Abonelik sayılan kart işlemleri işyerine göre (merchant_name; ödeme aracısı ön ekleri atılmış). subscriptions()
    ve abonelik ayrıntısı (app/sub_detail.py) AYNI gruplamayı buradan alır. Ortak defter süzgeci card_transactions'ta."""
    states = db.subscription_states() if states is None else states
    by_m: dict[str, list] = defaultdict(list)
    for t in db.card_transactions():
        if t["txn_type"] == PURCHASE and t["installment_no"] is None and (
                t["category"] in SUBSCRIPTION_CATEGORIES or merchant_name(t["description"]) in states):
            by_m[merchant_name(t["description"])].append(t)
    return by_m


def _after_cancel(m: str, ts: list[dict], st: dict | None, refunds: list[dict]) -> list[dict]:
    """İptal edilmiş kart aboneliğinin iptal gününden sonraki çekimleri, kapanışlarıyla (app/sub_cancel.py: iade
    eşleşti / "bu son çekimdi" / "iade geldi"). İptal değilse boş."""
    from app import sub_cancel

    if not st or st["status"] != "iptal":
        return []
    after = [{"uid": f"c{t['id']}", "date": str(t["txn_date"])[:10], "amount": float(t["amount"]), "fx": t.get("orig_currency")}
             for t in ts if t["txn_date"] > st["changed_at"]]
    return sub_cancel.resolve(after, sub_cancel.get(sub_cancel.ref("card", m), st["changed_at"]), refunds)


def card_after_cancel(merchant: str) -> dict | None:
    """Tek kart aboneliğinin iptal sonrası çekimleri (sub_cancel.act, abonelik ayrıntısı): {status, cancelled_at,
    charges [{uid, date, amount, fx, closed, refund}], state}. Abonelik yoksa None."""
    from app import sub_cancel

    states = db.subscription_states()
    ts = subscription_groups(states).get(merchant)
    if not ts:
        return None
    st = states.get(merchant)
    refunds = sub_cancel.card_refunds({merchant}).get(merchant, []) if st and st["status"] == "iptal" else []
    charges = _after_cancel(merchant, ts, st, refunds)
    cancelled = st["changed_at"] if st and st["status"] == "iptal" else None
    return {"status": st["status"] if st else "aktif", "cancelled_at": cancelled, "charges": charges,
            "state": sub_cancel.get(sub_cancel.ref("card", merchant), cancelled)}


def subscriptions() -> list[dict]:
    """Abonelik kategorisindeki işyerleri: son tutar, görüldüğü aylar, iptal durumu, iptalden sonra çekim var mı.
    charged_after_cancel: iptalden sonra çekilip KAPANMAMIŞ tutar (iadesi eşleşen ya da "bu son çekimdi" denen çekim
    sayılmaz; app/sub_cancel.py). refund_requested_at: açık çekim için iade istendiyse günü."""
    from app import sub_cancel

    states = db.subscription_states()
    by_m = subscription_groups(states)
    refunds = sub_cancel.card_refunds({m for m, st in states.items() if st["status"] == "iptal" and m in by_m})
    out = []
    for m, ts in by_m.items():
        last_period = max(t["period"] for t in ts)
        st = states.get(m)
        after = [t for t in ts if st and t["txn_date"] > st["changed_at"]]
        ac = _after_cancel(m, ts, st, refunds.get(m, []))
        acs = sub_cancel.summary(ac, sub_cancel.get(sub_cancel.ref("card", m), st["changed_at"]) if ac else {})
        monthly = _round(sum(t["amount"] for t in ts if t["period"] == last_period))
        before = [t["period"] for t in ts if t["period"] < last_period]  # bir önceki görüldüğü dönem (zam bildirimi)
        prev_monthly = _round(sum(t["amount"] for t in ts if t["period"] == max(before))) if before else None
        new_amount = st["new_amount"] if st and st["status"] == "dusuruldu" else None
        # paket düşürüldükten sonraki dönemlerde yeni tutarın %15 fazlasından çok çekildiyse: düşürme tutmamış
        over = 0.0
        if new_amount is not None:
            per: dict[str, float] = defaultdict(float)
            for t in after:
                per[t["period"]] += t["amount"]
            over = _round(sum(v - new_amount for v in per.values() if v > new_amount * 1.15))
        out.append({
            "merchant": m, "category": ts[0]["category"],
            # mağaza tahsilatı (APPLE.COM/BILL, GOOGLE *…): yeni istemci bunları "Uygulama mağazası" grubunda gösterir
            # (GET /api/subscriptions/apps); eski istemci bu satırı eskisi gibi görür. logo: katalogdan renkli baş harf
            "store": store_subs.merchant_store(ts[0]["description"]),
            "logo": sub_catalog.view(sub_catalog.match_description(ts[0]["description"])) or sub_catalog.glyph_for(m.title()),
            "monthly": monthly, "new_amount": new_amount, "prev_monthly": prev_monthly, "last_period": last_period,
            "saving": _round(monthly if st and st["status"] == "iptal" else max(0.0, monthly - new_amount) if new_amount is not None else 0),
            "overcharged": over,
            "last_seen": max(t["txn_date"] for t in ts), "months": len({t["period"] for t in ts}),
            "fx": next((f"{t['orig_currency']}" for t in ts if t["orig_currency"]), None),
            "status": st["status"] if st else "aktif", "cancelled_at": st["changed_at"] if st else None,
            "charged_after_cancel": _round(acs["open_amount"]) if acs["open_count"] else 0,
            "refund_requested_at": acs["refund_at"], "refund_waiting": acs["waiting"],
        })
    return sorted(out, key=lambda x: (x["status"] != "aktif", -x["monthly"]))


def _spend_for(kind: str, name: str, month: str) -> float:
    rows = [r for r in transactions(month) if not r.get("pending") and not r.get("skipped") and not r.get("linked")
            and not r.get("deleted") and _spends(r, (*CARD_SPEND, EXPENSE))]
    key = "category" if kind == "category" else "merchant"
    return _round(sum(r["amount"] for r in rows if r[key] == name))


def goals_review(today: date | None = None) -> list[dict]:
    """Her hedef için başlangıçtan bu aya kadar ay ay sonuç. Bu ay 'devam' (henüz bitmedi)."""
    today = today or date.today()
    now = current_period(today)
    out = []
    for g in db.list_goals():
        months = []
        if g["start_month"] <= now:
            for m in month_range(g["start_month"], now):
                spent = _spend_for(g["kind"], g["name"], m)
                status = "devam" if m == now else ("tuttu" if spent <= g["target"] else "tutmadi")
                months.append({"month": m, "spent": spent, "status": status, "saved": _round(g["baseline"] - spent)})
        out.append({**g, "monthly_saving": _round(max(0, g["baseline"] - g["target"])), "months": months})
    return out


# ---------------------------------------------------------------- bütçeler

def budgets_totals(status: list[dict]) -> dict:
    """Bütçe başlığı (istemci toplamasın): limit, harcanan, kalan, yüzde, aşan kategori sayısı."""
    limit = sum(b["limit"] for b in status)
    spent = sum(b["spent"] for b in status)
    return {"limit": _round(limit), "spent": _round(spent), "remaining": _round(limit - spent),
            "pct": round(spent / limit * 100, 1) if limit else 0.0, "over": sum(1 for b in status if b["spent"] > b["limit"]),
            "count": len(status)}


@_memo
def category_spend(month: str) -> list[dict]:
    """Dönemin kategori bazında gideri: summary(month)["by_category"] ile aynı süzgeç ve aynı toplam, ama özetin
    geri kalanı (tüm geçmiş, trend, içgörüler) hesaplanmadan. Bütçe ekranı ve öneriler bunu kullanır."""
    live = [r for r in transactions(month) if not r.get("pending") and not r.get("skipped") and not r.get("linked")]
    return _group_categories([r for r in live if _spends(r)])


def budgets(month: str, by_category: list[dict] | None = None) -> list[dict]:
    limits = db.list_budgets()
    if not limits:
        return []
    if by_category is None or not _ZAKAT_SPLIT.get():  # bütçe her istemcide zekâtsız (zekât sadaka bütçesine girmez)
        with zakat_split():
            by_category = category_spend(month)
    spent = {g["name"]: g["amount"] for g in by_category}
    out = []
    for cat, limit in limits.items():
        s = spent.get(cat, 0.0)
        out.append({"category": cat, "limit": limit, "spent": _round(s), "remaining": _round(limit - s),
                    "pct": round(s / limit * 100, 1)})
    return sorted(out, key=lambda b: -b["pct"])


# ---------------------------------------------------------------- ortak defter: kim ne harcadı (Aile)

SHARED = "ortak"  # harcayanı belli olmayan gider (kart ekstresi, banka dökümü, sabit kalem): tek "Ortak" dilimi


class Spenders:
    """Ortak defterde satırın harcayanı (Kim ne harcadı, ortak bütçe kırılımı, İşlemler ?who=, satırdaki spender):
    tek kural, istek başına bir kez okunur. Öncelik:
      1. kayıtta elle seçilen (spender_overrides; kişi ya da açıkça Ortak) — sabit kalemde (recurring) seçim
         kalemin her ayına geçer: bekleyen satıra da, o kalemden oluşmuş elle kayda da (kaydın kendi seçimi yoksa)
      2. elle kayıt: ekleyen (created_by)
      3. kart işlemi: eşleştiği elle kaydın seçimi, o yoksa o kaydı ekleyen
      4. kart işlemi: kartın kişisi (card_spenders, "kartı kişiye bağla")
      5. Ortak
    Bulunan kişi defterde değilse (ayrılan / çıkarılan üye): kaydı onundur, raporda "Ayşe (ayrıldı)" olarak kalır
    (geçmiş raporlar değişmesin); yalnız kartın kişisi ayrıldıysa kart bağsız sayılır (Ortak). Ayrılan kişiye yeni
    atama yapılmaz (PUT /api/spender yalnız defterdeki kişiler). people: book.shared_people() (boşsa hepsi Ortak)."""

    def __init__(self, people: list[dict]):
        self.ids = {p["id"] for p in people}
        self.names = {f"u{p['id']}": p["name"] for p in people}
        self._left: dict[str, str] = {}  # ayrılan kişinin etiketi (istek başına bir kez okunur)
        self.cards = db.card_spenders()
        self.overrides = db.spender_overrides()
        self.creators: dict[int, int] = {}  # kart işlemi id → eşleşen elle kaydı ekleyen
        self.linked: dict[int, int] = {}    # kart işlemi id → eşleşen elle kayıt id
        with db.connect() as c:
            for t, eid, u in c.execute("SELECT linked_txn_id, id, created_by FROM entries WHERE linked_txn_id IS NOT NULL"):
                self.linked[t] = eid
                if u is not None:
                    self.creators[t] = u

    def _uid(self, r: dict) -> int | None:
        ov, src, rid = self.overrides, r.get("source"), r.get("id")
        if (src, rid) in ov:
            return ov[(src, rid)]
        if src == "manual":
            rec = r.get("recurring_id")
            if rec and ("recurring", rec) in ov:
                return ov[("recurring", rec)]
            return r.get("created_by")
        if src == "card":
            eid = self.linked.get(rid)
            if eid is not None and ("manual", eid) in ov:
                return ov[("manual", eid)]
            if rid in self.creators:
                return self.creators[rid]
            uid = self.cards.get(r.get("account"))
            return uid if uid in self.ids else None  # kartın kişisi ayrıldı: kart bağsız
        return None

    def of(self, r: dict) -> str:
        """Satırın harcayanı: "u<id>" (defterdeki ya da ayrılmış kişi) ya da SHARED."""
        uid = self._uid(r)
        return SHARED if uid is None else f"u{uid}"

    def left(self, key: str) -> bool:
        """Bu kişi defterden ayrılmış mı (raporda adı "(ayrıldı)" ile)."""
        return key != SHARED and key not in self.names

    def name(self, key: str) -> str:
        """Raporda görünen ad: defterdeki kişinin adı, ayrılanın "Ayşe (ayrıldı)", yoksa "Ortak"."""
        if key == SHARED:
            return "Ortak"
        if key in self.names:
            return self.names[key]
        if key not in self._left:
            from app import system

            u = system.user(int(key[1:])) if key[1:].isdigit() else None
            ad = (u.get("username") or "").split("@")[0] if u else ""
            self._left[key] = f"{ad} (ayrıldı)" if ad else "Ayrılan üye"
        return self._left[key]

    def is_set(self, r: dict) -> bool:
        """Bu satırda (kaydın kendisinde) elle seçim var mı? İstemci "otomatik" / "elle seçildi" gösterir."""
        return (r.get("source"), r.get("id")) in self.overrides

    def card(self, card_no: str) -> str | None:
        """Kartın kişisi ("u<id>"); bağlı değilse ya da kişi defterden ayrıldıysa None."""
        uid = self.cards.get(card_no)
        return f"u{uid}" if uid in self.ids else None


def spender_row(source: str, rid: int) -> dict | None:
    """Harcayanı bulmak için yeterli satır (source, id, created_by, recurring_id, account); kayıt yoksa None.
    Görünürlük (ortak defter üyesi) çağıranda denetlenir."""
    with db.connect() as c:
        if source == "manual":
            e = c.execute("SELECT id, created_by, recurring_id FROM entries WHERE id = ?", (rid,)).fetchone()
            return {"source": "manual", **dict(e)} if e else None
        if source == "card":
            t = c.execute("SELECT t.id, s.card_no AS account FROM transactions t JOIN statements s ON s.id = t.statement_id "
                          "WHERE t.id = ?", (rid,)).fetchone()
            return {"source": "card", **dict(t)} if t else None
        if source == "recurring":
            r = c.execute("SELECT id FROM recurring WHERE id = ?", (rid,)).fetchone()
            return {"source": "recurring", "id": r["id"]} if r else None
    return None


def in_spend(r: dict) -> bool:
    """category_spend ile aynı küme: bütçe kırılımı ve kişi başı rapor toplamı Özet'in kategori toplamıyla aynı çıkar."""
    return not r.get("pending") and not r.get("skipped") and not r.get("linked") and _spends(r)


def _spend_rows(month: str) -> list[dict]:
    return [r for r in transactions(month) if in_spend(r)]


def member_spend(month: str, people: list[dict]) -> dict:
    """Dönemin gideri kişi başına (people: book.people()), kategori kırılımıyla; harcayan kuralı Spenders. Veri okuma
    fonksiyonları üye isteğinde süzüldüğü için üyenin göremediği kart/kayıt/faiz hiçbir toplama girmez."""
    sp = Spenders(people)
    by: dict[str, list[dict]] = defaultdict(list)
    for r in _spend_rows(month):
        by[sp.of(r)].append(r)
    total = sum(r["amount"] for rs in by.values() for r in rs)
    names = {f"u{p['id']}": p for p in people}
    out = []
    for key, rs in by.items():
        amt = sum(r["amount"] for r in rs)
        p = names.get(key)
        out.append({"key": key, "user_id": None if key == SHARED else int(key[1:]), "name": sp.name(key),
                    "left": sp.left(key), "owner": bool(p and p.get("owner")), "amount": _round(amt), "count": len(rs),
                    "pct": round(amt / total * 100, 1) if money.gt(total, 0) else 0.0,
                    "categories": _group(rs, "category")})
    out.sort(key=lambda x: (x["key"] == SHARED, -x["amount"]))
    return {"month": month, "total": _round(total), "people": out}


def budget_split(month: str, people: list[dict]) -> dict[str, list[dict]]:
    """Bütçe kategorisi → [{key, user_id, name, amount}] (en büyükten): ortak bütçede kim ne kadar harcadı
    (harcayan kuralı Spenders)."""
    sp = Spenders(people)
    agg: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    for r in _spend_rows(month):
        agg[report_category(r, split=True)][sp.of(r)] += r["amount"]  # bütçe kırılımı: budgets gibi hep ayrı
    return {cat: sorted(({"key": k, "user_id": None if k == SHARED else int(k[1:]), "name": sp.name(k),
                          "left": sp.left(k), "amount": _round(v)} for k, v in d.items() if money.gt(v, 0)), key=lambda x: -x["amount"])
            for cat, d in agg.items()}


# ---------------------------------------------------------------- planning

def _latest_statement_per_account() -> dict[str, dict]:
    latest: dict[str, dict] = {}
    for s in db.list_statements():
        if s["card_no"] not in latest or s["period_end"] > latest[s["card_no"]]["period_end"]:
            latest[s["card_no"]] = s
    return latest


@_memo(zakat=False)  # 12 çağıran (plan, ödemeler, kartlar, borç planı…) aynı sonucu paylaşır; kategori kırılımı yok
def card_projection() -> dict:
    """Hesap bazında: kalan taksitler, abonelik tahmini, değişken harcama ortalaması.
    Taksit erken kapama (app/early_close.py): etkin elle kayıtta kalan taksitler seçilen ayda tek satır ("early_close":
    True; vade farkı/vergi dilimleri yok); son ekstrede tek seferde gelmiş (kapanmış) satırlar yeniden yayılmaz.
    early_close: kartın kapama bilgisi (early_close.apply) ya da None."""
    from app import early_close

    txns = db.card_transactions()
    latest = _latest_statement_per_account()
    by_acc_period: dict[tuple, list] = defaultdict(list)
    for t in txns:
        by_acc_period[(t["account"], t["period"])].append(t)
    closes = early_close.records()
    # karttan bağımsız: döngü dışında bir kez (mağaza adayları her kart için yeniden taranıyordu)
    states = db.subscription_states()
    cancelled = {m for m, s in states.items() if s["status"] == "iptal"}
    not_sub = store_subs.excluded_txn_ids()  # mağaza adayında "abonelik değil" / iptal

    out = {}
    for acc, st in latest.items():
        period = st["period"]
        cur = by_acc_period[(acc, period)]
        before = sorted(p for (a, p) in by_acc_period if a == acc and p < period)
        prev = by_acc_period[(acc, before[-1])] if before else []
        detected = early_close.detect(cur, prev) if prev else None
        skip = detected["skip_ids"] if detected else set()

        installments = []  # (ay, tutar, açıklama, taksit)
        for t in cur:
            if t["id"] in skip:
                continue
            if t["installments_left"] and t["installment_left_amount"] and t["txn_type"] in (*CARD_SPEND, FEE):
                sign = -1 if t["txn_type"] == REFUND else 1
                total_n = t["installment_no"] + t["installments_left"]
                for i in range(1, t["installments_left"] + 1):
                    installments.append({
                        "month": add_months(period, i), "amount": sign * t["installment_left_amount"],
                        "description": t["description"], "installment": f"{t['installment_no'] + i}/{total_n}",
                        "card": card_label(t), "fee": t["txn_type"] == FEE, "txn_id": t["id"],
                    })

        subs: dict[str, dict] = {}
        for t in cur:
            if t["category"] in SUBSCRIPTION_CATEGORIES and t["txn_type"] == PURCHASE and t["installment_no"] is None:
                m = merchant_name(t["description"])
                if m in cancelled or t["id"] in not_sub:
                    continue
                subs.setdefault(m, {"description": m, "amount": 0.0, "category": t["category"], "txn_id": t["id"]})
                subs[m]["amount"] += t["amount"]

        # Değişken = taksitsiz harcama + o dönem açılan taksitlerin ilk taksiti − abonelikler (is_variable_spend);
        # tahmin variable_estimate (son dönemlerin medyanı)
        periods = sorted({p for (a, p) in by_acc_period if a == acc})[-VARIABLE_LOOKBACK:]
        variable = [sum(t["amount"] for t in by_acc_period[(acc, p)] if is_variable_spend(t)) for p in periods]

        for m, sub in subs.items():
            if states.get(m, {}).get("status") == "dusuruldu" and states[m]["new_amount"] is not None:
                sub["amount"] = states[m]["new_amount"]
                sub["description"] = f"{m} (yeni paket)"

        # kayıttan sonra açılan yeni taksitli alışveriş: kaydın vade farkı düşürmesi biter (yeni vade farkı gerçek)
        rec = closes.get(acc)
        new_buys = {early_close.installment_base(t["description"]) for t in cur if rec and t["txn_type"] == PURCHASE
                    and t["installments_left"] and t["txn_date"] > rec.get("period_end", "")} - {""}
        installments, close = early_close.apply(acc, st, installments, rec, detected, new_buys)
        out[acc] = {
            "account": acc, "bank": st["bank"], "latest_period": period,
            "next_due_date": st["next_due_date"], "next_period_end": st["next_period_end"],
            "installments": installments, "early_close": close,
            "subscriptions": [{**s, "amount": _round(s["amount"])} for s in subs.values()],
            "variable_avg": _round(variable_estimate(variable)),
            "variable_periods": len(variable),
        }
    return out


@_memo(zakat=False)
def _next_cut(st: dict) -> tuple[date, date | None]:
    """Son ekstreden sonraki kesim ve son ödeme günü (ekstrede yazmıyorsa bir ay sonrası, kartın OLAĞAN kesim gününde:
    hafta sonu yüzünden 15'ine kaymış kesimden sonra yine 13'ü; workdays.usual_day)."""
    pe = date.fromisoformat(st["period_end"])
    if st.get("next_period_end"):
        cut = date.fromisoformat(st["next_period_end"])
    else:
        y, m = divmod(pe.year * 12 + pe.month, 12)
        day = workdays.usual_day([s["period_end"] for s in db.list_statements() if s["card_no"] == st["card_no"]]
                                 or [st["period_end"]])
        cut = date(y, m + 1, min(day, 28))
        if (cut - pe).days > 45:  # ay sonu kesimi tatille sonraki ayın başına kaymıştı (30 Eki → 1 Kas): aynı ay
            cut = date(pe.year, pe.month, min(day, 28))
    due = st.get("next_due_date")
    if due:
        return cut, date.fromisoformat(due)
    if st.get("due_date"):
        return cut, cut + (date.fromisoformat(st["due_date"]) - pe)
    return cut, None


def _cycle_after(st: dict, cut: date, due: date | None) -> tuple[date, date | None]:
    """Kesimi geçmiş (ekstresi yüklenmemiş) döngüden SONRAKİ döngünün kesimi ve son ödeme günü (S4: kesimden sonra
    girilen harcama oraya düşer). Kesim: kartın olağan kesim günü bir ay sonra; son ödeme: kesimden kartın olağan
    (tatille kaymamış: en küçük) kesim→son ödeme farkı kadar sonra, iş gününe ötelenmiş."""
    own = [s for s in db.list_statements() if s["card_no"] == st["card_no"]] or [st]
    day = workdays.usual_day([s["period_end"] for s in own] + [cut.isoformat()]) or cut.day
    y, m = divmod(cut.year * 12 + cut.month, 12)
    cut2 = date(y, m + 1, min(day, 28))
    gaps = [(date.fromisoformat(s["due_date"]) - date.fromisoformat(s["period_end"])).days
            for s in own if s.get("due_date")]
    if due:
        gaps.append((due - cut).days)
    if not gaps:
        return cut2, None
    return cut2, workdays.next_business_day(cut2 + timedelta(days=min(gaps)))


def open_cycles(today: date | None = None, proj: dict | None = None, entries: list[dict] | None = None) -> dict:
    """Kesilmemiş ekstre, kart başına: bugüne kadar ne birikti, kesimde tahminen ne olur.

    Bugüne kadar = son ekstreden devreden taksitler + abonelikler + son kesimden beri elle/fişle girilen kart harcamaları.
    Kesimde = taksit + abonelik + değişken harcama; değişken için geçmişten tahmin (variable_estimate) ile "şu ana
    kadarki + kalan günlerin payı"ndan büyüğü alınır (harcama girilmese de tahmin geçmişin altına düşmez).
    Hangi karttan ödendiği belli olmayan harcamalar en çok kullanılan karta yazılır ve ayrıca gösterilir.
    Kesimden önceki (devreden) eşleşmemiş elle kayıt, kesilmiş son ekstrede bağsız aynı tutarlı/yakın tarihli satır
    varsa sayılmaz: o harcama zaten ekstrede (card_debt), açık dönemde ikinci kez sayılmasın.
    """
    today = today or date.today()
    if proj is None and entries is None:
        return _open_cycles(today)  # varsayılan girdiler (defterin kendi verisi): bir kez hesaplanır
    return _open_cycles_calc(today, card_projection() if proj is None else proj,
                             db.list_entries() if entries is None else entries)


@_memo(zakat=False)
def _open_cycles(today: date) -> dict:
    return _open_cycles_calc(today, card_projection(), db.list_entries())


def _open_cycles_calc(today: date, proj: dict, entries: list[dict]) -> dict:
    latest = _latest_statement_per_account()
    out: dict[str, dict] = {}
    for acc, p in proj.items():
        st = latest[acc]
        start = date.fromisoformat(st["period_end"])
        cut, due = _next_cut(st)
        if (due or cut + timedelta(days=10)) < today:  # son ödemesi de geçmiş: o ekstre yüklenmemiş, tahmin anlamsız
            continue
        nxt = add_months(p["latest_period"], 1)
        inst_items = [i for i in p["installments"] if i["month"] == nxt]
        inst = sum(i["amount"] for i in inst_items)
        subs = sum(x["amount"] for x in p["subscriptions"])
        # "bugüne kadar"ın kalemleri: ekran toplamı bunlarla açıklar (ekstre kesilmeden işlem listesi yok)
        # uid kalıcı: taksit/abonelik → kaynak kart işlemi (c<id>, GET /api/transactions/...'daki uid ile aynı), harcama →
        # kayıt (m<id>); dokununca o satırın düzenlemesi açılır
        # taksit erken kapama satırı (early_close): txn_id kapanan en büyük alışveriş; istemci kapama formunu açar
        items = ([{"type": "taksit", "uid": f"c{i['txn_id']}:{i.get('installment') or 'kapama'}", "txn_id": i.get("txn_id"),
                   "entry_id": None, "description": i["description"], "amount": _round(i["amount"]),
                   "installment": i.get("installment"), **({"early_close": True} if i.get("early_close") else {})}
                  for i in inst_items]
                 + [{"type": "abonelik", "uid": f"c{x['txn_id']}:abonelik", "txn_id": x.get("txn_id"), "entry_id": None,
                     "description": x["description"], "amount": _round(x["amount"])} for x in p["subscriptions"]])
        out[acc] = {"account": acc, "bank": p["bank"], "start": start.isoformat(), "cut": cut.isoformat(),
                    "due": due.isoformat() if due else None, "days_left": max(0, (cut - today).days),
                    "days_total": max(1, (cut - start).days), "installments": _round(inst), "subscriptions": _round(subs),
                    "spent": 0.0, "unassigned": 0.0, "after_cut": 0.0, "after_cut_items": [], "entries": 0, "variable_avg": p["variable_avg"], "items": items}
    if not out:
        return {}
    main = max(out.values(), key=lambda c: c["variable_avg"])["account"]
    aliases = db.card_aliases()
    # kesilmiş son ekstrenin, hiçbir elle kayda bağlanmamış satırları (kart başına): kesimden önceki eşleşmemiş elle kayıt
    # bunlardan biriyse (tutar ±%1 / ₺1, tarih ±POSTING_DAYS) ekstrede ZATEN var (card_debt'te): devreden sayılmaz (çift
    # sayım olurdu). Her ekstre satırı bir kez.
    linked = {e["linked_txn_id"] for e in entries if e.get("linked_txn_id")}
    stmt_rows: dict[str, list[dict]] = defaultdict(list)
    for t in db.card_transactions(period=None):
        p = proj.get(t["account"])
        if p and t["account"] in out and t["period"] == p["latest_period"] and t["id"] not in linked \
                and t["txn_type"] in CARD_SPEND:
            stmt_rows[t["account"]].append(t)

    def in_statement(e: dict, acc: str | None) -> bool:
        d = date.fromisoformat(e["entry_date"])
        for a in [acc] if acc else list(stmt_rows):
            for t in stmt_rows[a]:
                if money.le(abs(t["amount"] - e["amount"]), max(1.0, e["amount"] / 100)) \
                        and abs((date.fromisoformat(t["txn_date"]) - d).days) <= db.POSTING_DAYS:
                    stmt_rows[a].remove(t)
                    return True
        return False

    for e in entries:
        if e["payment"] != "kredi_karti" or e["kind"] != EXPENSE or e["linked_txn_id"] or e["skipped"]:
            continue
        last4 = e.get("card_last4")
        acc = aliases.get(last4) if last4 else None
        acc = acc if acc in out else None
        c = out.get(acc or main)
        if not c or e["entry_date"] > today.isoformat():
            continue
        if e["entry_date"] > c["cut"]:
            # kesimden SONRA girilen harcama (ekstresi henüz yüklenmemiş, kesimi geçmiş döngü): bu döngünün son ödemesine
            # değil SONRAKİ ekstreye girer (S4). so_far/pending_cards'a yazılmaz; limitten düşer (after_cut)
            amt = e["amount"] / max(1, int(e.get("installments") or 1))
            c["after_cut"] += amt
            c["after_cut_items"].append({"type": "harcama", "uid": f"m{e['id']}", "txn_id": None,
                                         "description": e["description"], "amount": _round(amt), "date": e["entry_date"],
                                         "entry_id": e["id"], "unassigned": not acc})
            continue
        # son kesimden önceki ama o ekstreye girmemiş (eşleşmemiş) harcama: kesimden en çok POSTING_DAYS gün önceyse
        # provizyonda kalıp bu ekstreye devretmiştir (carried); daha eskisi "ekstrede bulunamadı" diye sorulur
        carried = e["entry_date"] <= c["start"]
        if carried and e["entry_date"] <= (date.fromisoformat(c["start"]) - timedelta(days=db.POSTING_DAYS)).isoformat():
            continue
        if carried and in_statement(e, acc):  # ekstreye girmiş ama eşleşmemiş: kesilmiş ekstrede sayılı
            continue
        amt = e["amount"] / max(1, int(e.get("installments") or 1))  # taksitliyse bu ekstreye ilk taksit düşer
        c["spent"] += amt
        c["entries"] += 1
        c["items"].append({"type": "harcama", "uid": f"m{e['id']}", "txn_id": None, "description": e["description"],
                           "amount": _round(amt), "date": e["entry_date"], "entry_id": e["id"], "unassigned": not acc,
                           **({"carried": True} if carried else {})})
        if not acc:
            c["unassigned"] += amt
    for c in out.values():
        pace = c["variable_avg"] * c["days_left"] / c["days_total"]
        c["variable_at_cut"] = _round(max(c["variable_avg"], c["spent"] + pace))
        c["spent"], c["unassigned"], c["after_cut"] = _round(c["spent"]), _round(c["unassigned"]), _round(c["after_cut"])
        if c["after_cut_items"]:  # sonraki döngünün kesimi / son ödemesi (kesimden sonraki harcama orada ödenir)
            st = latest[c["account"]]
            cut2, due2 = _cycle_after(st, date.fromisoformat(c["cut"]), date.fromisoformat(c["due"]) if c["due"] else None)
            c["after_cut_cut"], c["after_cut_due"] = cut2.isoformat(), due2.isoformat() if due2 else None
        c["so_far"] = _round(c["installments"] + c["subscriptions"] + c["spent"])
        c["at_cut"] = _round(c["installments"] + c["subscriptions"] + c["variable_at_cut"])
    return out


CARD_ROW_KINDS = (PURCHASE, REFUND, FEE, EXPENSE)


def of_card(r: dict, card_no: str) -> bool:
    """Satır bu kredi kartının mı? Ekstre satırı: ekstrenin ana kart numarası (ek kartlar dahil); elle kayıt: kredi
    kartıyla ödendi ve son 4 hane aynı. Silinen ve ekstreyle eşleşmiş (linked; kart satırı zaten var) elle kayıt hariç."""
    if r.get("deleted") or r.get("linked"):
        return False
    if r["source"] == "card":
        return r.get("account") == card_no
    l4 = "".join(ch for ch in card_no if ch.isdigit())[-4:]
    return r["source"] == "manual" and r.get("payment") == "kredi_karti" and bool(l4) and r.get("card_last4") == l4


def card_limit(card_no: str, statements: list[dict], manual: dict[str, float], unpaid: float, cycle: dict | None) -> dict:
    """Kart limiti ve kalan kullanılabilir limit.

    limit: elle girilen (card_limits) varsa o ("elle"), yoksa kartın limit yazan en son ekstresi ("ekstre").
    Kalan = limit − ödenmemiş ekstre borcu (kesimden sonraki ödemeler düşülmüş; net durumdaki kart borcuyla aynı) −
    açık dönemin bugüne kadarı (Kartlar ekranındaki "Bugüne kadar": devreden taksit + abonelik + girilen harcama).
    Son ekstrede "kullanılabilir limit" yazıyorsa kesim günü için o esas alınır; sonrası tahmin: + kesimden sonraki
    ödemeler − açık dönemde yeni eklenen (taksitler bankanın kullanılabilir limitinden zaten düşülmüş) ± elle limit farkı.
    available eksi olabilir (limit aşıldı); used_pct 0'ın altına inmez."""
    own = sorted((s for s in statements if s["card_no"] == card_no and s.get("source") != "excel"),
                 key=lambda s: s["period_end"], reverse=True)
    st_limit = next((s["credit_limit"] for s in own if s.get("credit_limit")), None)
    if manual.get(card_no):
        limit, src = manual[card_no], "elle"
    elif st_limit:
        limit, src = st_limit, "ekstre"
    else:
        return {"limit": None, "limit_source": None, "statement_limit": None, "available": None,
                "available_source": None, "available_as_of": None, "used": None, "used_pct": None}
    cy = cycle or {}
    so_far = (cy.get("so_far") or 0.0) + (cy.get("after_cut") or 0.0)  # kesimden sonraki harcama da limitten düşer
    last = own[0] if own else None
    if last and last.get("available_limit") is not None:
        paid = max(0.0, (last["total_debt"] or 0) - unpaid)  # kesimden sonra son ekstreye yapılan ödemeler
        new = so_far - (cy.get("installments") or 0.0)
        shift = limit - last["credit_limit"] if last.get("credit_limit") else 0.0
        avail = last["available_limit"] + shift + paid - new
        how = "ekstre" if money.diff_k(paid, 0) <= 1 and money.diff_k(new, 0) <= 1 and money.diff_k(shift, 0) <= 1 else "tahmini"
        as_of = last["period_end"] if how == "ekstre" else None
    else:
        avail, how, as_of = limit - unpaid - so_far, "tahmini", None
    used = limit - avail
    return {"limit": _round(limit), "limit_source": src, "statement_limit": _round(st_limit) if st_limit else None,
            "available": _round(avail), "available_source": how, "available_as_of": as_of, "used": _round(used),
            "used_pct": round(max(0.0, used) / limit * 100, 1) if limit else None}


@_memo(extra=_outside)  # net_worth'e dayanır: aynı defter dışı girdiler anahtarda
def cards_summary(today: date | None = None, recent: int = 20) -> dict:
    """Kartlar ekranının açılışı için kart başına özet (tam işlem geçmişini çekmeden): son ekstre (kalan dahil),
    açık dönem (bugüne kadar / kesimde tahmini, kalemleri), kalan taksitler ve abonelikler, son N işlem.
    Toplamlar net durumla aynı kural (kart başına yalnız son ekstrenin kalanı)."""
    from app import early_close

    today = today or date.today()
    nw = net_worth(today)
    proj = card_projection()
    cyc = open_cycles(today)  # proj = card_projection(): varsayılanla aynı girdi, ortak önbellek
    rows = [r for r in transactions(None, today=today) if r["kind"] in CARD_ROW_KINDS]
    sts = {s["id"]: s for s in db.list_statements()}
    manual = db.card_limits()
    interest = _card_interest_fn(today)
    cards = []
    for c in nw["credit_cards"]:
        card_no = c["card_no"]
        latest = next((s for s in sorted(sts.values(), key=lambda s: s["period_end"], reverse=True)
                       if s["card_no"] == card_no and s["bank"] == c["bank"]), None)
        p = proj.get(card_no) or {}
        inst = p.get("installments") or []
        mine = [r for r in rows if of_card(r, card_no)]
        cards.append({
            "title": c["title"], "bank": c["bank"], "card_no": card_no,
            "last_statement": {k: latest.get(k) for k in ("id", "period_end", "period", "due_date", "total_debt",
                                                         "min_payment", "paid_amount", "paid_at", "needs_check",
                                                         "source", "txn_count")} | {"unpaid": c["unpaid"]}
            if latest else None,
            "unpaid": c["unpaid"], "next_estimate": c["next_estimate"], "next_due": c["next_due"],
            "cycle": cyc.get(card_no),
            "installments_left": {"count": len({i["txn_id"] for i in inst}), "total": _round(sum(i["amount"] for i in inst)),
                                  "next_month": _round(sum(i["amount"] for i in inst
                                                           if i["month"] == add_months(p.get("latest_period") or "", 1)))
                                  if p.get("latest_period") else 0.0},
            "subscriptions": p.get("subscriptions") or [],
            "recent": mine[:recent], "recent_total": len(mine),
            # kart limiti ve kalan kullanılabilir limit (yetenek card_limit): limit, limit_source, available, used_pct
            **card_limit(card_no, list(sts.values()), manual, c["unpaid"], cyc.get(card_no)),
            # son ekstrenin faiz satırı (yetenek card_interest): son ödeme günü geçtiyse bu ay eklenecek faiz ve vergi,
            # kısmi ödemede kalanı ödersen kurtulacağın faiz, yoksa "tamamını ödersen faiz işlemez"
            "interest": interest(card_no, c["unpaid"], latest) if latest else None,
            # taksit erken kapama (yetenek card_early_close, app/early_close.card_info): eylem, kazanç tahmini, kayıt
            "early_close": early_close.card_info(p.get("early_close"), c["bank"]),
        })
    so_far = sum((c["cycle"] or {}).get("so_far", 0) for c in cards)
    at_cut = sum((c["cycle"] or {}).get("at_cut", 0) for c in cards)
    return {"cards": cards, "overdue": nw["card_overdue"],
            "totals": {"so_far": _round(so_far), "at_cut": _round(at_cut), "unpaid": nw["totals"]["card_debt"],
                       "estimated": nw["totals"]["card_estimated"], "overdue": nw["totals"]["card_overdue"]}}


# ---------------------------------------------------------------- bu ayın taksitleri (Özet)

def _card_short(bank: str | None, card_no: str | None) -> str | None:
    """"VakıfBank …9012": listede kısa kart adı (kart numarasının yalnız son 4 hanesi)."""
    l4 = "".join(ch for ch in (card_no or "") if ch.isdigit())[-4:]
    s = f"{bank or ''} …{l4}".strip() if l4 else (bank or "")
    return s or None


def _inst_parts(inst: str | None) -> tuple[int, int] | None:
    try:
        no, of = map(int, (inst or "").split("/"))
        return no, of
    except ValueError:
        return None


@_memo(zakat=False)
def installments_due(month: str, today: date | None = None) -> dict:
    """Dönemin (Özet'te seçili ay) taksitleri: "Bu ay ödenecek taksitler · ₺4.250 · 6 taksit" ve kalan taksit borcu.

    ANLAM (çift sayım yok): dönemin harcaması (summary.totals.expense) bu dönemin taksit dilimlerini ZATEN içerir —
    ekstredeki "3/6 taksit" satırı ekstrenin kesim ayına, elle girilen taksitli kart harcamasının her dilimi kendi ayına
    yazılır (_all_rows). Bu yanıt harcamaya EKLENMEZ; harcamanın taksit kırılımı + henüz ekstresi gelmemiş ama tutarı
    belli olan taksitlerdir:
      in_spend  bu dönemin harcamasına dahil taksitler (ekstre satırı ya da elle girilen dilim; finance.counts kuralı:
                silinen/atlanan/ekstreyle eşleşmiş elle kayıt sayılmaz — eşleşmişte kart satırı sayılır)
      expected  kartın bu döneme ait ekstresi henüz yok: son ekstrenin "kalan taksit" bilgisinden bu döneme düşen
                taksitler (card_projection; Planlama'daki "taksit" satırlarıyla aynı). Harcamaya ekstre gelince girer.
      total     in_spend + expected = "bu ay ödenecek taksitler" (şu anda ne durumdayız: bu dönem taksitlere ne gidiyor)
      remaining bu dönemden SONRAKİ aylara düşen taksitlerin toplamı ("kalan taksit borcu"): son ekstrelerin kalan
                taksitleri + elle girilen taksitlerin sonraki dilimleri (ekstreyle eşleşmişlerin sonraki dilimleri zaten
                ekstrenin kalan taksitinde; ikinci kez sayılmaz)
    count / remaining_count yalnız alışveriş taksitlerini sayar; vade farkı, BSMV, KKDF taksitleri (fee: true) tutara
    girer ama "6 taksit" sayısını şişirmez. İade taksiti eksi tutarla toplamı düşürür, sayıya girmez.
    Ortak defter: kart işlemleri, kayıtlar ve ekstreler okunurken süzüldüğü için gizli kart/kayıt/faiz hiçbir kaleme
    girmez (hide_fees'te vade farkı taksitleri de yok). items[].row: dokununca açılacak gerçek satır (GET /api/transactions
    satırıyla aynı biçim; beklenen taksitte kaynağı olan son ekstredeki kart işlemi)."""
    today = today or date.today()
    statements = db.list_statements()
    due_of = {(s["card_no"], s["period"]): s.get("due_date") for s in statements}
    latest = _latest_statement_per_account()
    aliases = db.card_aliases()

    def due_for(acc: str | None, m: str) -> str | None:
        if not acc:
            return None
        if (acc, m) in due_of:
            return due_of[(acc, m)]
        st = latest.get(acc)
        if st and add_months(st["period"], 1) == m:  # son ekstreden sonraki ekstre: "sonraki son ödeme"
            due = _next_cut(st)[1]
            return due.isoformat() if due else None
        return None

    items: list[dict] = []
    for r in transactions(month, today=today):
        parts = _inst_parts(r.get("installment"))
        if not parts or r["month"] != month or r["kind"] not in (*CARD_SPEND, FEE, EXPENSE):
            continue
        spend, _ = counts(r)
        if not spend:
            continue
        if r["source"] == "card":
            acc, card = r.get("account"), _card_short(r.get("bank"), r.get("account"))
        else:
            acc = aliases.get(r.get("card_last4") or "")
            st = latest.get(acc) if acc else None
            card = _card_short(st["bank"] if st else None, acc) if acc else (
                f"Kart …{r['card_last4']}" if r.get("card_last4") else None)
        items.append({"uid": r["uid"], "source": r["source"], "title": r["merchant"], "description": r["description"],
                      "card": card, "installment": r["installment"], "no": parts[0], "of": parts[1],
                      "amount": _round(r["amount"]), "in_spend": True, "fee": r["kind"] == FEE,
                      "due_date": due_for(acc, month), "row": r})

    proj = card_projection()
    by_id = {t["id"]: t for t in db.card_transactions()}
    states, merchant_aliases = db.subscription_states(), db.merchant_aliases()
    remaining = 0.0
    remaining_keys: set = set()
    for acc, p in proj.items():
        for i in p["installments"]:
            if i["month"] > month:
                remaining += i["amount"]
                if not i["fee"] and i["amount"] > 0:
                    remaining_keys.add(("e", acc) if i.get("early_close") else ("c", i["txn_id"]))
                continue
            if i["month"] != month or p["latest_period"] >= month:
                continue  # bu dönemin ekstresi var (ya da geçmiş dönem): gerçek satırlar yukarıda
            t = by_id.get(i["txn_id"])
            if not t:
                continue
            row = _card_row(t, states, merchant_aliases)
            if i.get("early_close"):
                # erken kapama: kalan taksitler tek satır (row: kapanan en büyük alışveriş; yeni istemci kapama formunu
                # açar, eski istemci o alışverişi). no/of: kapanan alışveriş sayısı ("son taksit" gibi okunmasın diye 1/1)
                items.append({"uid": f"e{acc}:{month}", "source": "projected", "title": i["description"],
                              "description": f"{_card_short(p['bank'], acc)} kalan taksitleri tek seferde",
                              "card": _card_short(p["bank"], acc), "installment": "1/1", "no": 1, "of": 1,
                              "amount": _round(i["amount"]), "in_spend": False, "fee": False, "early_close": True,
                              "card_no": acc, "count": i.get("count") or 1, "due_date": due_for(acc, month), "row": row})
                continue
            no, of = _inst_parts(i["installment"]) or (0, 0)
            items.append({"uid": f"c{i['txn_id']}:{i['installment']}", "source": "projected", "title": row["merchant"],
                          "description": t["description"], "card": _card_short(p["bank"], acc),
                          "installment": i["installment"], "no": no, "of": of, "amount": _round(i["amount"]),
                          "in_spend": False, "fee": i["fee"], "due_date": due_for(acc, month), "row": row})
    # elle girilen taksitlerin sonraki dilimleri (ekstreyle eşleşmemiş; eşleşmişin devamı ekstrenin kalan taksitinde)
    for e in db.installment_entries():
        if e["skipped"] or e["linked_txn_id"]:
            continue
        for k, m, amt in db.installment_parts(e):
            if m > month:
                remaining += amt
                remaining_keys.add(("m", e["id"]))
    # geçmiş dönem seçiliyse: o dönemden sonraki ekstrelerde gerçekleşmiş taksit satırları da "sonrası"dır
    for t in db.card_transactions():
        if t["period"] > month and t["installment_no"] is not None and t["txn_type"] in (*CARD_SPEND, FEE):
            remaining += t["amount"]

    items.sort(key=lambda x: (x["fee"], -x["amount"], x["title"]))
    in_spend = sum(x["amount"] for x in items if x["in_spend"])
    expected = sum(x["amount"] for x in items if not x["in_spend"])
    return {"month": month, "current": month == current_period(today),
            "total": _round(in_spend + expected), "count": sum(1 for x in items if not x["fee"] and x["amount"] > 0),
            "in_spend": _round(in_spend), "expected": _round(expected),
            "remaining": _round(remaining), "remaining_count": len(remaining_keys), "items": items}


def recurring_suggestions(today: date | None = None) -> list[dict]:
    """Hareketlerde her ay tekrarlayan ama sabit kalem olmayan ödemeler (kira, aidat, kreş, kira geliri…).

    Kural: son verili aya kadar son 4 ayın en az 3'ünde var, son 3 ayın aylık toplamları birbirine %25'ten yakın.
    Tutar = son ayın toplamı (kira artışı ve ikiye bölünmüş ödeme doğru çıkar), gün = ödeme günlerinin medyanı.
    """
    today = today or date.today()
    entries = [e for e in db.list_entries() if not e["skipped"] and e["amount"] > 0 and not e.get("debt_id")
               and e["payment"] not in ("kredi_karti", "kart", "altin_bozdurma", "altin") and e["entry_date"] <= today.isoformat()
               and e["category"] not in ("Nakit Çekim", "Transfer")]  # ATM'den çekilen para sabit kalem değil
    recs = db.list_recurring()
    taken = {r["match_key"] for r in recs if r.get("match_key")}
    names = {(r["kind"], r["description"].strip().casefold()) for r in recs}
    dismissed = set(_json_setting("recurring_dismissed", []))
    groups: dict[tuple, list] = defaultdict(list)
    for e in entries:
        groups[(e["kind"], db.recurring_key(e["description"], e["counterparty"]))].append(e)
    out = []
    for (kind, key), es in groups.items():
        if key in ("p:", "m:") or key in taken or f"{kind}:{key}" in dismissed or any(e["recurring_id"] for e in es):
            continue
        if any((kind, e["description"].strip().casefold()) in names for e in es):
            continue
        by_month: dict[str, float] = defaultdict(float)
        for e in es:
            by_month[e["entry_date"][:7]] += e["amount"]
        last = max(by_month)
        if last < add_months(ym(today), -2):  # artık ödenmiyor
            continue
        window = [add_months(last, -i) for i in range(4)]
        if sum(m in by_month for m in window) < 3:
            continue
        recent = [by_month[m] for m in window[:3] if m in by_month]
        if min(recent) < 100 or max(recent) > min(recent) * 1.25:
            continue
        days = sorted(int(e["entry_date"][8:10]) for e in es if e["entry_date"][:7] in window)
        cats = [e["category"] for e in es if e["category"] and e["category"] != "Kategorisiz"]
        cat = max(set(cats), key=cats.count) if cats else None
        accs = [e["account_id"] for e in es if e["account_id"]]
        who = next((e["counterparty"] for e in reversed(es) if e["counterparty"]), None)
        label = (f"{cat.split(' & ')[0]} ({who})" if cat and who else who or cat or es[-1]["description"])[:60]
        out.append({"key": f"{kind}:{key}", "kind": kind, "description": label, "category": cat,
                    "amount": _round(by_month[last]), "day_of_month": days[len(days) // 2], "months": len(by_month),
                    "first_month": min(by_month), "last_month": last, "account_id": max(set(accs), key=accs.count) if accs else None,
                    "history": [{"month": m, "amount": _round(by_month[m])} for m in sorted(by_month)[-6:]]})
    return sorted(out, key=lambda x: -x["amount"])


def recurring_drift(today: date | None = None, salary: bool = False) -> list[dict]:
    """Sabit kalemin son iki gerçekleşen ayı aynı yeni tutarla geldiyse (kira artışı): "güncelleyeyim mi?" önerisi.
    salary=True: maaş kalemleri app/salary.py kuralıyla (yatan maaş, zam ayı, ikramiye, peşin maaş farkı) eklenir."""
    from app import salary as sal

    today = today or date.today()
    entries = db.list_entries()
    out = []
    for r in db.list_recurring():
        if r.get("gross_amount") or (r["end_month"] and r["end_month"] < ym(today)):
            continue
        if salary and sal.is_salary(r):
            continue
        by_month: dict[str, float] = defaultdict(float)
        for e in entries:
            if e["recurring_id"] == r["id"] and not e["skipped"]:
                by_month[e["month"]] += e["amount"]
        last2 = sorted(by_month)[-2:]
        if len(last2) < 2 or add_months(last2[0], 1) != last2[1]:
            continue
        a, b = by_month[last2[0]], by_month[last2[1]]
        if abs(a - b) > max(1.0, b * 0.01):
            continue
        planned = db.amount_at(r, add_months(last2[1], 1))
        if abs(b - planned) <= planned * 0.03:
            continue
        prev = [m for m in sorted(by_month) if abs(by_month[m] - b) > max(1.0, b * 0.01)]
        start = next((m for m in sorted(by_month) if m > (prev[-1] if prev else "")), last2[0])
        out.append({"recurring_id": r["id"], "description": r["description"], "kind": r["kind"], "old": _round(planned),
                    "new": _round(b), "from_month": start})
    if salary:
        out += sal.drift(today)
    return out


def accept_recurring_suggestion(key: str, description: str | None = None, amount: float | None = None) -> int:
    """Öneriyi sabit kaleme çevir; geçmiş hareketleri ona bağla (her ay bir kayıt), yenileri match_key ile bağlanır."""
    s = next((x for x in recurring_suggestions() if x["key"] == key), None)
    if not s:
        raise KeyError(key)
    kind, mkey = key.split(":", 1)
    rec = {"description": (description or s["description"]).strip(), "amount": amount or s["amount"],
           "kind": kind, "category": s["category"], "day_of_month": s["day_of_month"],
           "start_month": s["first_month"], "account_id": s["account_id"], "match_key": mkey}
    cands = [e for e in db.list_entries()
             if e["kind"] == kind and not e["recurring_id"] and not e["skipped"]
             and e["payment"] not in ("kredi_karti", "kart", "altin_bozdurma", "altin")
             and db.recurring_key(e["description"], e["counterparty"]) == mkey]
    # dönem kuralı yeni kayıtlarla aynı (db._nearest_recurring_month): gününe en yakın boş dönem. Başlangıç ayı da
    # takvim ayı değil ilk bağlanan kaydın DÖNEMİ (ay dönümü 17'de 17 Ağustos kirası Eylül dönemidir)
    plan = db.attach_recurring_series({**rec, "id": None}, cands)
    if plan:
        rec["start_month"] = min(plan.values())
    rid = db.create_recurring(rec)
    with db.connect() as c:
        c.executemany("UPDATE entries SET recurring_id = ?, month = ? WHERE id = ? AND recurring_id IS NULL",
                      [(rid, m, eid) for eid, m in plan.items()])
    return rid


def dismiss_recurring_suggestion(key: str) -> None:
    keys = _json_setting("recurring_dismissed", [])
    if key not in keys:
        db.set_setting("recurring_dismissed", __import__("json").dumps([*keys, key]))


def _json_setting(key: str, default):
    import json

    v = db.get_setting(key)
    return json.loads(v) if v else default


def _plan_parts(lines: list[dict]) -> dict:
    """Planlama ayının dökümü (months[].parts = Özet summary.expected.parts): gerçekleşen gelir/gider ve bekleyenler
    (ekstresi gelmemiş taksit ve abonelik, girilmemiş sabit kalem, ödenmemiş fatura, bekleyen gelir). Değişken kart
    tahmini burada yok (satırın "estimated" alanı)."""
    by: dict[str, float] = defaultdict(float)
    for ln in lines:
        if ln["kind"] not in (EXPENSE, INCOME) or ln["type"] == "degisken" or is_late(ln):
            continue
        pending = ln["type"] in ("taksit", "abonelik", "fatura", "varlik") or (ln["type"] == "sabit" and not ln.get("confirmed"))
        key = {"taksit": "pending_installments", "abonelik": "pending_subscriptions", "fatura": "pending_bills",
               "sabit": "pending_recurring_expense", "varlik": "pending_assets"}.get(ln["type"]) if pending else "recorded_expense"
        if ln["kind"] == INCOME:
            key = "pending_income" if pending else "recorded_income"
        by[key] += ln["amount"]
    parts = {k: _round(by.get(k, 0.0)) for k in ("recorded_expense", "pending_installments", "pending_subscriptions",
                                                  "pending_recurring_expense", "pending_bills", "recorded_income",
                                                  "pending_income", "pending_assets")}
    parts["pending_expense"] = _round(parts["pending_installments"] + parts["pending_subscriptions"]
                                      + parts["pending_recurring_expense"] + parts["pending_bills"]
                                      + parts["pending_assets"])
    return parts


PLAN_BASE = 6  # bundan kısa plan 6 aylığın ilk ayları (aynı hesap): Özet plan(6), Net durum / Ödemeler plan(3) ister


def plan(months: int = 6, today: date | None = None) -> dict:
    """İleriye dönük aylık plan. Her ay yalnız kendinden öncekilere bağlı (cumulative), dues / projection / recurring
    aydan bağımsız: kısa plan uzun planın ilk ayları. Tek hesap paylaşılır (bugün açıkça anahtarda)."""
    today = today or date.today()
    if months >= PLAN_BASE:
        return _plan(months, today)
    p = _plan(PLAN_BASE, today)
    return {**p, "months": p["months"][:max(months, 0)]}


@_memo(zakat=False)  # yalnız defter verisine ve güne bağlı; Planlama, Özet (summary/insights) ve hatırlatmalar aynı sonucu paylaşır
def _plan(months: int, today: date) -> dict:
    start = current_period(today)
    span = [add_months(start, i) for i in range(months)]
    proj = card_projection()
    statements = db.list_statements()
    recurring = [{**r, "amount_now": db.planned_amount(r, start)} for r in db.list_recurring()]
    entries = db.list_entries()
    cycles = open_cycles(today)  # proj ve entries varsayılanla aynı (card_projection(), db.list_entries()): ortak önbellek
    bills = db.list_bills()
    from app import assets as _assets

    # Varlıklarım: tutarı girilmiş bekleyen vadeler (ödenen çıkar: ödeme zaten gerçekleşen gider; çift sayım yok).
    # Önceki dönemde kalmış (gecikmiş) vade bu döneme taşınır. Tutarsız vade düşmez (asset_unknown uyarısı).
    asset_rows = _assets.plan_dues(today)
    goals = db.list_goals(active_only=True)
    raw_recurring = db.list_recurring()
    # ay döngüsünde her ay tüm kayıtları taramamak için bir kez: sabit kalemin o ayki kaydı (ilk eşleşen)
    rec_entry: dict[tuple, dict] = {}
    entries_by_m: dict[str, list] = defaultdict(list)
    for e in entries:
        entries_by_m[e["month"]].append(e)
        if e["recurring_id"]:
            rec_entry.setdefault((e["recurring_id"], e["month"]), e)

    result = []
    cumulative = cumulative_est = 0.0
    for m in span:
        lines = []
        # GERÇEKLEŞEN kısım Özet'in sayım kuralıyla (counts / _totals): dönemin satırlarından sayılanlar — iade gideri
        # düşürür, birikime ayrılan (altın/döviz alımı) ve ortak harcamada başkasının payı gider değil, ekstreyle
        # eşleşmiş elle kayıt bir kez (kart satırı) sayılır. Böylece dönemin "kesin" gelir/gideri = Özet'in gelir/gideri +
        # bekleyenler; Özet'in "Beklenen"i (summary.expected) bu ayın satırıdır, iki ekran hiç ayrışmaz.
        # Kart satırları kartına, sabit kaleme bağlı elle kayıtlar sabit kalemine, kalanlar tek seferlik satırlara.
        card_got: dict[str, list] = defaultdict(list)
        rec_got: dict[int, list] = defaultdict(list)
        other_got: list[dict] = []
        for r in transactions(m, today=today):
            if r["month"] != m or not any(counts(r)):
                continue
            if r["source"] == "card":
                card_got[r["account"]].append(r)
            elif r["source"] == "manual" and r.get("recurring_id"):
                rec_got[r["recurring_id"]].append(r)
            else:
                other_got.append(r)
        # henüz girilmemiş sabit kalemler: Özet'in "bekliyor"u ile aynı kaynak (pending_recurring; ör. o ayın maaşı
        # dökümden gelmişse maaş ikinci kez eklenmez)
        pend: dict[int, dict] = {}
        for x in pending_recurring(m, raw_recurring, entries_by_m.get(m, []), today):
            if x.get("pending"):  # haftalık / 2 haftalık kalemde dönemin birden çok oluşumu: tutarlar toplanır
                pend[x["recurring_id"]] = {**x, "amount": _round(pend[x["recurring_id"]]["amount"] + x["amount"])} \
                    if x["recurring_id"] in pend else x
        # --- kart
        for acc, p in proj.items():
            st = next((s for s in statements if s["card_no"] == acc and s["period"] == m), None)
            if st:
                actual = sum(r["amount"] for r in card_got.pop(acc, []))
                lines.append({"type": "kart_gercek", "kind": EXPENSE, "amount": _round(actual),
                              "description": f"{p['bank']} {acc} ekstresi (gerçek)", "due_date": st["due_date"]})
                continue
            if m <= p["latest_period"]:
                continue  # geçmiş ay, ekstresi yüklenmemiş
            for i in p["installments"]:
                if i["month"] == m:
                    lines.append({"type": "taksit", "kind": EXPENSE, "amount": _round(i["amount"]),
                                  "description": f"{i['description']} ({i['installment']})" if i["installment"] else
                                  f"{i['description']} ({p['bank']} …{acc[-4:]}, kalan taksitler tek seferde)",
                                  "account": acc, **({"early_close": True} if i.get("early_close") else {})})
            for s in p["subscriptions"]:
                lines.append({"type": "abonelik", "kind": EXPENSE, "amount": s["amount"],
                              "description": s["description"], "account": acc})
            cyc = cycles.get(acc)
            if cyc and ym(cyc["cut"]) == m:
                # açık dönem: elle/fişle girilenler zaten tek seferlik satır; burada sadece kalan tahmini pay
                rest = _round(max(0.0, cyc["variable_at_cut"] - cyc["spent"]))
                if rest > 0:
                    lines.append({"type": "degisken", "kind": EXPENSE, "amount": rest, "account": acc,
                                  "description": f"{acc} kesime kadar tahmini kart harcaması"
                                                 + (f" (girilen {money.tl(cyc['spent'], decimals=0)} hariç)" if cyc["spent"] else "")})
            elif p["variable_avg"] > 0:
                lines.append({"type": "degisken", "kind": EXPENSE, "amount": p["variable_avg"],
                              "description": f"{acc} tahmini kart harcaması (son {p['variable_periods']} dönem medyanı)",
                              "account": acc})
        # --- kısma hedefleri: ekstresi olmayan aylarda değişken kart tahmini hedef kadar azalır
        saving = sum(g["baseline"] - g["target"] for g in goals if g["start_month"] <= m and g["baseline"] > g["target"])
        var_lines = [l for l in lines if l["type"] == "degisken"]
        var_total = sum(l["amount"] for l in var_lines)
        if saving and var_total:
            cut = min(saving, var_total)
            for l in var_lines:
                l["amount"] = _round(l["amount"] * (var_total - cut) / var_total)
                l["description"] += f" − kısma hedefleri"
            lines.append({"type": "tasarruf_notu", "kind": "bilgi", "amount": _round(cut),
                          "description": f"Kısma hedefleriyle {money.tl(cut, decimals=0)} daha az harcama varsayıldı"})

        # ekstresi Planlama'nın kart listesinde olmayan kart satırları (ör. Excel'den gelen ekstre): yine sayılır
        for acc, got in card_got.items():
            st = next((s for s in statements if s["card_no"] == acc and s["period"] == m), None)
            lines.append({"type": "kart_gercek", "kind": EXPENSE, "amount": _round(sum(r["amount"] for r in got)),
                          "description": f"{got[0].get('bank') or 'Kart'} {acc} ekstresi (gerçek)",
                          "due_date": st["due_date"] if st else None})

        # --- tekrarlayan
        for r in recurring:
            if not is_active(r, m):
                continue
            e = rec_entry.get((r["id"], m))
            if e and e["skipped"]:
                continue
            got = rec_got.pop(r["id"], None)
            if e or got:  # girildi: Özet'te sayılan tutarı (kartla ödenip ekstreyle eşleştiyse kart satırında sayılır)
                if got:
                    lines.append({"type": "sabit", "kind": r["kind"], "amount": _round(sum(x["amount"] for x in got)),
                                  "description": r["description"], "recurring_id": r["id"], "confirmed": True,
                                  "custom": False, "template_amount": r["amount"], "month": m})
                continue
            if r["id"] not in pend:
                continue
            planned = pend[r["id"]]["amount"]
            # gecikmiş satırda beklenen gün (date): "Yattı" onayında istemci çapa sorusunu bununla sorar (entry_anchor_conflict)
            late = {k: pend[r["id"]][k] for k in ("status", "status_label", "actions", "date")} if is_late(pend[r["id"]]) else {}
            lines.append({"type": "sabit", "kind": r["kind"], "amount": planned,
                          "description": r["description"], "recurring_id": r["id"], "confirmed": False,
                          "custom": planned != r["amount"], "template_amount": r["amount"], "month": m, **late})
        # --- tek seferlik elle girilenler (taksitliyse her taksit kendi ayında; bölünmüşse her kalem ayrı) ve
        # sayılan borç kapanışları (tahsil edilemeyen alacak gider, silinen borç gelir)
        for x in [*other_got, *(y for ys in rec_got.values() for y in ys)]:
            line = {"type": "tek_seferlik", "kind": INCOME if counts(x)[1] else EXPENSE, "amount": x["amount"],
                    "description": x["description"] + (f" ({x['installment']} taksit)" if x.get("installment") else "")}
            if x["source"] == "manual":
                line["entry_id"] = x.get("installment_of") or x["id"]
            lines.append(line)

        # --- ödenmemiş faturalar (ödenenler zaten tek seferlik gider olarak girdi)
        for b in bills:
            if db.period_of(b["due_date"]) == m and b["paid_at"] is None:
                lines.append({"type": "fatura", "kind": EXPENSE, "amount": b["amount"],
                              "description": f"{b['provider']} faturası (son {date.fromisoformat(b['due_date']):%d.%m})"})
        for a in asset_rows:
            if a["amount"] is None or not money.gt(a["amount"], 0):
                continue
            per = db.period_of(a["due_date"])
            if per == m or (m == start and per < start):
                lines.append({"type": "varlik", "kind": EXPENSE, "amount": _round(a["amount"]), "due_id": a["id"],
                              "asset_id": a["asset_id"], "due_date": a["due_date"], "overdue": per < start,
                              "description": f"{a['title']} (son {date.fromisoformat(a['due_date']):%d.%m})"})

        # Kesin: gelir, taksit, abonelik, sabit, fatura, gerçek ekstre. Tahmini: değişken kart harcaması (bilgi amaçlı)
        income = sum(l["amount"] for l in lines if l["kind"] == INCOME and not is_late(l))  # gecikmiş maaş sayılmaz
        estimated = sum(l["amount"] for l in lines if l["kind"] == EXPENSE and l["type"] == "degisken")
        expense = sum(l["amount"] for l in lines if l["kind"] == EXPENSE and l["type"] != "degisken")
        cumulative += income - expense
        cumulative_est += income - expense - estimated
        groups = defaultdict(float)
        for l in lines:
            if l["kind"] in (EXPENSE, INCOME) and not is_late(l):
                groups[l["type"] if l["kind"] == EXPENSE else "gelir"] += l["amount"]
        result.append({
            "month": m, "income": _round(income), "expense": _round(expense), "estimated": _round(estimated),
            "net": _round(income - expense), "net_with_estimate": _round(income - expense - estimated),
            "cumulative": _round(cumulative), "cumulative_with_estimate": _round(cumulative_est),
            "groups": {k: _round(v) for k, v in groups.items()},
            # gerçekleşen / bekleyen dökümü (yetenek summary_forecast): Özet "Dönem sonu" ile Planlama ayı aynı kaynak
            "parts": _plan_parts(lines),
            "lines": sorted(lines, key=lambda l: (l["kind"] != INCOME, l["kind"] == "bilgi", -l["amount"])),
        })

    dues = []
    for s in statements:
        if s.get("source") == "excel":
            continue
        if s["due_date"] and s["due_date"] >= today.isoformat() and not (
                s["paid_amount"] is not None and money.diff_k(s["paid_amount"], s["total_debt"]) >= -1):
            # kısmi ödenmiş ekstre: takvimde kalanı (ödenen düşülür); total_debt ve paid_amount bilgi
            paid = s["paid_amount"] or 0
            dues.append({"date": s["due_date"], "account": s["card_no"], "bank": s["bank"],
                         "amount": _round(max(0.0, (s["total_debt"] or 0) - paid)) if paid else s["total_debt"],
                         "total_debt": s["total_debt"], "paid_amount": s["paid_amount"],
                         "min_payment": s["min_payment"] if not paid or (s["min_payment"] or 0) > paid else None,
                         "estimated": False})
    for acc, c in cycles.items():
        if c["due"] and c["due"] >= today.isoformat():
            dues.append({"date": c["due"], "account": acc, "bank": c["bank"], "amount": c["at_cut"],
                         "min_payment": None, "estimated": True, "cycle": c})

    end_m = span[-1] if span else start
    unknown = [{"due_id": a["id"], "title": a["title"], "due_date": a["due_date"], "month": db.period_of(a["due_date"])}
               for a in asset_rows if a["amount"] is None and db.period_of(a["due_date"]) <= end_m]
    return {"months": result, "dues": sorted(dues, key=lambda d: d["date"]),
            "projection": list(proj.values()), "recurring": recurring, "asset_unknown": unknown}


EXPECTED_MAX_MONTHS = 24  # Planlama'nın en uzak ufku (/api/plan months ≤ 24): daha ilerisi için beklenen yok


def _expected_text(parts: dict) -> str:
    """(i) metni: yalnız o dönemde gerçekten olan bekleyenler sayılır (sahibin istediği temel cümle: taksit + gelir)."""
    what = []
    if parts["pending_installments"] or parts["pending_subscriptions"]:
        what.append("ekstresi gelmemiş kart taksitleri" + (" ve abonelikleri" if parts["pending_subscriptions"] else ""))
    if parts["pending_recurring_expense"]:
        what.append("girilmemiş sabit giderler")
    if parts["pending_bills"]:
        what.append("ödenmemiş faturalar")
    if parts["pending_income"]:
        what.append("beklenen gelirler")
    if not what:
        what = ["ekstresi gelmemiş kart taksitleri", "beklenen gelirler"]
    s = what[0] if len(what) == 1 else ", ".join(what[:-1]) + " ve " + what[-1]
    # baştaki "Ad:" yok: mobil (i) metni olduğu gibi gösterir (web baştaki adı atar); iki istemcide aynı cümle
    return f"{s[:1].upper()}{s[1:]} dahil tahmin; yeni harcamalar eklenmez."


def expected(month: str, today: date | None = None) -> dict | None:
    """Özet → "Beklenen" (yetenek summary_expected): dönem sonunda gelir/gider/artan ne olur — Planlama'nın o ayki
    satırının ("kesin" gelir/gider; değişken kart tahmini HARİÇ) kendisi. Ayrı hesap yok: iki ekran aynı rakamı gösterir.

    Planlama'nın gerçekleşen kısmı Özet'in sayım kuralıyla kurulduğu için (plan → counts) her zaman
      expense = totals.expense + pending_installments + pending_subscriptions + pending_recurring_expense + pending_bills
      income  = totals.income  + pending_income        (pending_income = summary.pending.income, Gelir'in "bekliyor"u)
    pending_installments = installments.expected (ekstresi gelmemiş kartın son ekstreden bilinen taksitleri; "harcamana
    dahil" taksitler zaten totals.expense'te — iki kez sayılmaz), pending_subscriptions = aynı kartların abonelikleri,
    pending_recurring_expense = summary.pending.expense (girilmemiş sabit giderler), pending_bills = ödenmemiş faturalar.
    Yeni (değişken) harcama tahmini eklenmez. Geçmiş dönem (kapandı) ve Planlama ufku dışı: None."""
    today = today or date.today()
    cur = current_period(today)
    if month < cur:
        return None
    y0, m0 = map(int, cur.split("-"))
    y1, m1 = map(int, month.split("-"))
    n = (y1 - y0) * 12 + (m1 - m0) + 1
    if n > EXPECTED_MAX_MONTHS:
        return None
    row = next((x for x in plan(max(6, n), today=today)["months"] if x["month"] == month), None)
    if row is None:
        return None
    # variable_estimate / forecast_net (yetenek summary_forecast): Planlama'nın "her zamanki harcamanla" rakamı (değişken
    # kart tahmini dahil = months[].net_with_estimate). Satırın kendisinden; ayrı hesap yok
    return {"month": month, "source": "plan", "expense": row["expense"], "income": row["income"], "net": row["net"],
            "variable_estimate": row["estimated"], "forecast_net": row["net_with_estimate"], "parts": row["parts"]}


# ---------------------------------------------------------------- ödemeler (ekstre + fatura)

PAYABLE_WINDOW = 35  # ödenmiş kalemler kaç gün listede kalsın


def _status(amount: float, paid: float | None, due: str, today: date) -> str:
    if paid is not None and money.diff_k(paid, amount) >= -1:  # 1 kuruş eksik ödeme de ödendi
        return "odendi"
    if paid:
        return "kismi"
    # son ödeme hafta sonu/bayrama denk geldiyse ilk iş günü sayılır (app/workdays.py)
    return "gecikti" if workdays.past_due(due, today) else "bekliyor"


def _card_interest_fn(today: date):
    """Kart başına faiz satırı (debt_plan.card_interest; oran ekstreden, yoksa genel; ortak defterde faiz gizliyse tutar
    yok). Dönen: (card_no, kalan, ekstre) → dict | None."""
    from app import book, debt_plan

    rates = debt_plan._learned_rates()
    hidden = book.hide_fees()

    def f(card_no: str, remaining: float, st: dict) -> dict | None:
        if st.get("source") == "excel":
            return None
        paid = (st.get("paid_amount") or 0.0) if st.get("paid_at") else 0.0
        return debt_plan.card_interest(remaining, st.get("due_date"), paid, rates.get(card_no), today, hidden)
    return f


def payables(today: date | None = None) -> list[dict]:
    """Ödenecekler: kart ekstreleri, faturalar ve henüz kesilmemiş ekstrelerin tahmini. payables() ile
    payables(bugün) aynı önbellek kaydı (bugün açıkça anahtarda)."""
    return _payables(today or date.today())


@_memo(zakat=False)
def _payables(today: date) -> list[dict]:
    out = []
    h_end = spend_horizon(today)["end"].isoformat()
    interest = None
    statements = db.list_statements()
    latest = {st["id"] for st in db.latest_card_statements(today.isoformat(), statements).values()}
    by_card = {st["card_no"]: st["id"] for st in db.latest_card_statements(today.isoformat(), statements).values()}
    hints = banks = None
    unknown_all = db.unknown_statement_payments(today.isoformat(), statements)
    unknown_ids = {u["statement_id"] for u in unknown_all if u["statement_id"]}
    unknown_bills = {u["bill_id"] for u in unknown_all if u.get("bill_id")}
    for st in statements:
        if not st["due_date"] or st.get("source") == "excel":  # kart Excel'inden üretilen ekstre: borç ve son ödeme kurgu
            continue
        status = _status(st["total_debt"], db.statement_paid(st), st["due_date"], today)
        age = (today - date.fromisoformat(st["due_date"])).days
        is_latest = st["id"] in latest
        if status == "odendi" and age > PAYABLE_WINDOW:
            continue
        if status != "odendi" and age > 120 and not is_latest:  # çok eski, işaretlenmemiş ve devredilmiş: listeyi kirletmesin
            continue
        item = {"type": "statement", "id": st["id"], "title": f"{st['bank']} {st['card_no']}",
                "subtitle": f"Ekstre · kesim {date.fromisoformat(st['period_end']):%d.%m}",
                "amount": st["total_debt"], "min_payment": st["min_payment"], "due_date": st["due_date"],
                "days_left": -age, "paid_amount": st["paid_amount"], "paid_at": st["paid_at"], "status": status,
                "in_total": is_latest and status != "odendi"}
        if not is_latest and status != "odendi" and by_card.get(st["card_no"]):
            # ödenmemiş eski ekstre: kalanı kartın son ekstresine devretti; gecikmiş bilgisi, toplama girmez
            item["rolled_into"] = by_card[st["card_no"]]
        # yetenek statement_pay_account: Ödendi'de varsayılan hesap (bu kartın son ödendiği hesap) ve hesabı belirsiz mi
        # önce kartın son ödendiği hesap ("son"), yoksa kartla aynı bankadaki banka hesabı ("ayni_banka"), yoksa boş
        if hints is None:
            hints, banks = db.last_pay_accounts(), db.same_bank_accounts()
        last = hints.get((st["card_no"] or "")[-4:])
        same = None if last else db.same_bank_account(st["bank"], banks)
        item["pay_account_hint"] = last or same
        item["pay_account_hint_source"] = "son" if last else "ayni_banka" if same else None
        item["account_unknown"] = st["id"] in unknown_ids
        if item["in_total"]:  # kartın faiz satırı (Kartlar ile aynı; yetenek card_interest)
            interest = interest or _card_interest_fn(today)
            item["interest"] = interest(st["card_no"], db.statement_remaining(st), st)
        out.append(item)
    for b in db.list_bills():
        status = _status(b["amount"], b["paid_amount"], b["due_date"], today)
        if status == "odendi" and b["paid_at"] and (today - date.fromisoformat(b["paid_at"])).days > PAYABLE_WINDOW:
            continue
        out.append({"type": "bill", "id": b["id"], "title": b["provider"],
                    "subtitle": " · ".join(x for x in ("Fatura", b["category"], b["description"]) if x),
                    "amount": b["amount"], "min_payment": None, "due_date": b["due_date"],
                    "days_left": (date.fromisoformat(b["due_date"]) - today).days,
                    "paid_amount": b["paid_amount"], "paid_at": b["paid_at"], "status": status,
                    "in_total": status != "odendi", "has_file": bool(b["file_name"]), "category": b["category"], "note": b["note"],
                    "description": b["description"], "account_unknown": b["id"] in unknown_bills})
    # Vadeli borçlarım (kişilere): TL ise tutar, değilse birimiyle (ortak defterde Borç sayfası kapalıysa gösterilmez)
    from app import book

    rules = book.active()
    for d in [] if rules and "borclar" in rules["hidden_pages"] else db.list_debts(today=today):
        sch = d.get("schedule")
        if sch and d["direction"] == "borc" and not d["settled_at"] and sch["next"]:
            # ödeme planı olan borç: sıradaki taksit (geçmişte eksik kalan dahil); ödeme borcun kendisine düşer
            nx = sch["next"]
            paid = d["paid_amount"] or 0.0
            amount = _round(paid + max(nx["left"], sch["due_now"]))
            status = _status(amount, paid or None, nx["date"], today)
            out.append({"type": "debt", "id": d["id"], "title": f"{d['person']} ({nx['no']}. taksit)",
                        "subtitle": " · ".join(x for x in ("Ödeme planı", sch["creditor_label"], d["note"]) if x),
                        "amount": amount, "min_payment": None, "due_date": nx["date"],
                        "days_left": (date.fromisoformat(nx["date"]) - today).days,
                        "paid_amount": paid or None, "paid_at": None, "status": status, "in_total": True})
            continue
        if sch or d["direction"] != "borc" or not d["due_date"] or d["asset"] != "TRY":  # döviz/altın: Transferler + hatırlatma
            continue
        if d["settled_at"] and (today - date.fromisoformat(d["settled_at"])).days > PAYABLE_WINDOW:
            continue
        status = "odendi" if d["settled_at"] else _status(d["amount"], d["paid_amount"] or None, d["due_date"], today)
        out.append({"type": "debt", "id": d["id"], "title": f"{d['person']} (borç)",
                    "subtitle": " · ".join(x for x in ("Borç", d["note"]) if x),
                    "amount": d["amount"], "min_payment": None, "due_date": d["due_date"],
                    "days_left": (date.fromisoformat(d["due_date"]) - today).days,
                    "paid_amount": d["paid_amount"] or None, "paid_at": d["settled_at"], "status": status,
                    "in_total": status != "odendi"})
    # Kesilmemiş (ya da kesilmiş ama ekstresi yüklenmemiş) ekstreler: tahmini tutar. Ekstre yüklenmeden o döngüye kart
    # ödemesi geldiyse (dökümden ya da POST /api/cards/cycle-pay) cycle_paid (yetenek cycle_paid): status yine "tahmini"
    est_dues = [d for d in plan(3, today=today)["dues"]
                if d["estimated"] and (date.fromisoformat(d["date"]) - today).days <= 45]
    cyc_paid = cycle_payments(today, [d["cycle"] for d in est_dues if d.get("cycle")])
    for d in est_dues:
        item = {"type": "estimate", "id": None, "title": f"{d['bank']} {d['account']}",
                "subtitle": "Sonraki ekstre (tahmini)", "amount": d["amount"] or 0, "min_payment": None,
                "due_date": d["date"], "days_left": (date.fromisoformat(d["date"]) - today).days,
                "paid_amount": None, "paid_at": None, "status": "tahmini", "cycle": d.get("cycle"),
                "in_total": False, "card_no": d["account"]}
        if d["account"] in cyc_paid:
            item["cycle_paid"] = cyc_paid[d["account"]]
        # döngü Ödendi'sinde varsayılan hesap: ekstre satırıyla aynı kural (son ödendiği → aynı banka → boş)
        if hints is None:
            hints, banks = db.last_pay_accounts(), db.same_bank_accounts()
        last = hints.get((d["account"] or "")[-4:])
        same = None if last else db.same_bank_account(d["bank"], banks)
        item["pay_account_hint"], item["pay_account_hint_source"] = last or same, "son" if last else "ayni_banka" if same else None
        out.append(item)
    # key: kalemin kararlı, benzersiz kimliği (yetenek payables_key). Tahminin id'si yok (None): iki kartın tahmini aynı
    # günde düşünce istemcinin "tür-id-tarih" anahtarı çakışıyordu ve React çakışan satırı silmeden bırakıp her yeniden
    # sıralamada (Ödendi / Geri al) bir kopya biriktiriyordu. Aynı anahtar ikinci kez gelirse (olmamalı) ilki kalır.
    seen: set[str] = set()
    uniq = []
    for x in out:
        x["key"] = f"{x['type']}:{x['id']}" if x["id"] is not None else f"{x['type']}:{x['title']}:{x['due_date']}"
        # yetenek payables_in_horizon: vadesi Ödemelerden sonra'nın tek ufkunda mı (spend_horizon; gecikmiş dahil).
        # Yön A Ödemeler ufuk dışı TAHMİNİ kart satırını göstermez; kesin kalemler ufuk dışında da listede
        x["in_horizon"] = not x["due_date"] or x["due_date"] <= h_end
        if x["key"] not in seen:
            seen.add(x["key"])
            uniq.append(x)
    order = {"gecikti": 0, "kismi": 1, "bekliyor": 2, "tahmini": 3, "odendi": 4}
    return sorted(uniq, key=lambda x: (order[x["status"]], x["due_date"] if x["status"] != "odendi" else "~" + (x["paid_at"] or "")))


CYCLE_PAID_SHARE = 0.8  # tahminin bu payı kadar ödendiyse döngü ödendi sayılır (tahmin kesin değil)


def _paid_need(cy: dict) -> float:
    """Döngü ödendi sayılmak için gereken: kesin kısım (so_far) ile tahminin %80'inden küçüğü (kesin kısım yoksa %80)."""
    share = CYCLE_PAID_SHARE * (cy.get("at_cut") or 0.0)
    return min(cy["so_far"], share) if money.gt(cy.get("so_far") or 0, 0) else share


def cycle_payments(today: date, cycles: list[dict]) -> dict[str, dict]:
    """Ekstresi henüz yüklenmemiş döngüye gelen kart ödemeleri (U2, 16.11): kesimi GEÇMİŞ (cut < bugün) tahmini döngü
    için card_payments'ta (dökümden "kart ödemesi" ya da elle POST /api/cards/cycle-pay) kesimden sonra, son ödeme
    günü + PAY_GRACE_DAYS'e kadar, henüz bir ekstreye bağlanmamış ödemeler. Kart son 4 hanesi tutuyorsa o kartın;
    hanesi yoksa (başka bankanın kartına EFT) tutarı tek bir döngünün kesin kısmını ya da tahminin %80'ini karşılıyorsa
    o döngünün. Son yüklenmiş ekstrenin ödeme penceresi bu döngünün kesimiyle biter (db._statement_windows): aynı ödeme
    iki yerde sayılmaz. Ekstre yüklenince ödeme ona atanır (db.reassign_statement_payments), döngü tahmini düşer.
    Dönüş: {kart no: {amount, date (son ödeme), covered (ödendi sayılır: ≥ kesin kısım ya da ≥ tahminin %80'i),
    manual (elle girilmiş kayıt var), payment_ids}}."""
    cyc = [c for c in cycles if c and c.get("cut") and c["cut"] < today.isoformat()]
    if not cyc:
        return {}
    with db.connect() as c:
        pays = [dict(r) for r in c.execute(
            "SELECT id, pay_date, amount, card_last4, import_hash FROM card_payments WHERE amount > 0 "
            "AND statement_id IS NULL AND pay_date <= ? ORDER BY pay_date, id", (today.isoformat(),))]

    def window(cy: dict) -> tuple[str, str]:
        due = date.fromisoformat(cy["due"]) if cy.get("due") else date.fromisoformat(cy["cut"]) + timedelta(days=10)
        return cy["cut"], (due + timedelta(days=db.PAY_GRACE_DAYS)).isoformat()

    got: dict[str, list] = defaultdict(list)
    for p in pays:
        d = p["pay_date"][:10]
        inw = [cy for cy in cyc if window(cy)[0] < d <= window(cy)[1]]
        if p["card_last4"]:
            inw = [cy for cy in inw if cy["account"][-4:] == p["card_last4"]]
        else:  # tutar o döngünün ödeme eşiği ile tahminin 1,5 katı arasında olmalı (başka kartın ödemesi sayılmasın)
            inw = [cy for cy in inw if money.gt(_paid_need(cy), 0) and money.ge(p["amount"], _paid_need(cy))
                   and money.le(p["amount"], 1.5 * (cy.get("at_cut") or 0))]
            if len(inw) != 1:  # kartı belli değil, birden çok döngüye uyuyor: hiçbirine yazılmaz
                continue
        if inw:
            got[inw[0]["account"]].append(p)
    out = {}
    latest = db.latest_card_statements(today.isoformat())
    for cy in cyc:
        ps = got.get(cy["account"])
        if not ps:
            continue
        # son yüklenmiş ekstrenin kalanı varsa (geç ödendi, kesimden sonra) ödeme önce onu kapatır: döngüye fazlası
        st = latest.get(cy["account"])
        owed = db.statement_remaining(st, today.isoformat(), today.isoformat()) if st else 0.0
        total = _round(max(0.0, sum(p["amount"] for p in ps) - owed))
        if not money.gt(total, 0):
            continue
        need = _paid_need(cy)
        out[cy["account"]] = {"amount": total, "date": ps[-1]["pay_date"][:10],
                              "covered": money.ge(total, need) if money.gt(need, 0) else True,
                              "manual": any(p["import_hash"] is None for p in ps), "payment_ids": [p["id"] for p in ps]}
    return out


def paid_recurring(today: date | None = None) -> list[dict]:
    """Ödenmiş düzenli giderler (kira, aidat…) Ödemeler'in "Bu ay ödendi" listesi için (yetenek payables_recurring;
    GET /api/payables?recurring=1). Kalem = sabit kaleme bağlı gider kaydı (dökümden gelen havale ya da elle onay), ödeme
    tarihi son PAYABLE_WINDOW gün içinde; "bu ay yok" (atlanan) hariç. status hep "odendi", in_total False: açık
    toplamlara (open, this_period) girmez; paid_this_month'a girer. due_date: o dönemin vadesi; early: vadeden önce
    ödendi (16'sında yatan, 17'si vadeli kira). entry_uid ("m<id>"): istemci dokununca hareketi (transfer) açar.
    Bekleyen düzenli giderler burada yok (Ödemelerden sonra'nın recurring kalemi)."""
    today = today or date.today()
    since = (today - timedelta(days=PAYABLE_WINDOW)).isoformat()
    recs = {r["id"]: r for r in db.list_recurring() if r["kind"] == EXPENSE}
    ov = db.recurring_overrides()
    out = []
    for e in db.list_entries():
        r = recs.get(e.get("recurring_id"))
        if not r or e["skipped"] or e["kind"] != EXPENSE or not (since <= e["entry_date"] <= today.isoformat()):
            continue
        due = db.recurring_due(r, e["month"])
        out.append({"type": "recurring", "id": e["id"], "recurring_id": r["id"], "title": r["description"],
                    "subtitle": " · ".join(x for x in ("Düzenli ödeme", e.get("counterparty")) if x),
                    "amount": _round(db.planned_amount(r, e["month"], ov)), "min_payment": None, "due_date": due,
                    "days_left": (date.fromisoformat(due) - today).days, "paid_amount": _round(e["amount"]),
                    "paid_at": e["entry_date"], "status": "odendi", "in_total": False, "category": r["category"],
                    "month": e["month"], "early": e["entry_date"] < due, "entry_uid": f"m{e['id']}",
                    "key": f"recurring:{e['id']}"})
    return sorted(out, key=lambda x: x["paid_at"], reverse=True)


def payables_totals(today: date | None = None, items: list[dict] | None = None, days: int | None = None) -> dict:
    """Ödemeler toplamı (istemci kendisi toplamasın). open: toplama giren kalemlerin (in_total) kalanı; card_debt:
    kart başına son ekstrenin kalanı (net durumla aynı kural); overdue: kalanı yeni ekstreye devretmiş, ödenmemiş eski
    ekstreler (bilgi; toplamda yok); estimated: kesilmemiş ekstrelerin tahmini."""
    today = today or date.today()
    items = payables(today) if items is None else items
    rem = lambda p: max(0.0, p["amount"] - (p["paid_amount"] or 0))  # noqa: E731
    inc = [p for p in items if p.get("in_total")]
    by = {t: _round(sum(rem(p) for p in inc if p["type"] == t)) for t in ("statement", "bill", "debt")}
    rolled = [p for p in items if p.get("rolled_into")]
    out_window = None
    if days is not None:  # başlık toplamı (mobil 'önümüzdeki N gün'): toplama giren kalemlerden vadesi N gün içinde ya da geçmiş
        win = [p for p in inc if p["days_left"] <= days]
        out_window = {"days": days, "total": _round(sum(rem(p) for p in win)), "count": len(win),
                      "overdue": _round(sum(rem(p) for p in win if p["days_left"] < 0)),
                      "estimated": _round(sum(p["amount"] for p in items if p["type"] == "estimate" and p["days_left"] <= days))}
    this_month = today.isoformat()[:7]  # takvim ayı (mobil 'Bu ay ödenen'): ödendi işaretli, ödeme tarihi bu ay
    paid_m = [p for p in items if p["status"] == "odendi" and (p.get("paid_at") or "")[:7] == this_month]
    out_paid = {"month": this_month, "total": _round(sum(p["paid_amount"] or p["amount"] for p in paid_m)),
                "count": len(paid_m)}
    # Özet "Bu ay ödenecek" (yetenek "payables_this_period"): içinde bulunulan dönemin sonuna kadar vadesi gelen (ya da
    # geçmiş) ve toplama giren kalemlerin kalanı — ekstreler (taksitler içinde), faturalar, borç taksitleri. Kesilmemiş
    # ekstrenin tahmini toplama girmez, ayrı: estimated
    p_end = period_bounds(current_period(today))[1].isoformat()
    in_p = [p for p in inc if p["due_date"] <= p_end and money.gt(rem(p), 0)]
    out_period = {"month": current_period(today), "end": p_end, "total": _round(sum(rem(p) for p in in_p)),
                  "count": len(in_p), "overdue": _round(sum(rem(p) for p in in_p if p["days_left"] < 0)),
                  "overdue_count": len([p for p in in_p if p["days_left"] < 0]),
                  "next_due": min((p["due_date"] for p in in_p if p["days_left"] >= 0), default=None),
                  "estimated": _round(sum(p["amount"] for p in items if p["type"] == "estimate" and p["due_date"] <= p_end))}
    return {"open": _round(sum(rem(p) for p in inc)), "open_count": len(inc), "window": out_window,
            "paid_this_month": out_paid, "this_period": out_period,
            "card_debt": db.card_debt_at(today.isoformat()), "statements": by["statement"], "bills": by["bill"],
            "debts": by["debt"], "overdue": _round(sum(rem(p) for p in rolled)), "overdue_count": len(rolled),
            "estimated": _round(sum(p["amount"] for p in items if p["type"] == "estimate"))}


# ---------------------------------------------------------------- birimler (borç/alacak: TL, döviz, altın)

ASSETS = {"TRY": "TL", "USD": "Dolar", "EUR": "Euro", "GBP": "Sterlin", "GRAM_ALTIN": "gram altın",
          "CEYREK_ALTIN": "çeyrek altın", "YARIM_ALTIN": "yarım altın", "TAM_ALTIN": "tam altın",
          "CUMHURIYET_ALTIN": "Cumhuriyet altını"}


def asset_label(asset: str) -> str:
    return ASSETS.get(asset, asset)


def fmt_asset(x: float, asset: str) -> str:
    if asset == "TRY":
        return _tl(x)
    n = f"{x:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".").removesuffix(",00")
    return f"{n} {asset_label(asset)}"


# ---------------------------------------------------------------- insights

def _tl(x: float) -> str:
    return money.tl(x)


def _fold(s: str) -> str:
    from app.categorize import fold_key

    return fold_key(s)


def is_interest_income(r: dict) -> bool:
    """Faiz geliri satırı mı (vadesizde gecelik faiz, nema…)? Gelire dahildir; Özet'te ayrıca gösterilir, Faiz alarmı
    arındırmayı hatırlatır (interest_alarm, interest_history ile tek ölçüt)."""
    return r["kind"] == INCOME and any(k in _fold(r["description"] or "") for k in ("FAIZ", "NEMA"))


def _slug(x: str) -> str:
    """Uyarı anahtarında ad: küçük harf, boşluk yerine tire (kararlı; görünen metinden bağımsız)."""
    return re.sub(r"[\s/:]+", "-", (x or "").strip().casefold())[:60] or "-"


def _fp(*parts) -> str:
    """Uyarının kapsamındaki kayıtların parmak izi: kayıtlar ya da tutarlar değişince anahtar da değişir."""
    import hashlib

    return hashlib.sha1("|".join(map(str, parts)).encode()).hexdigest()[:10]


def _tx(month: str | None, title: str, **f) -> dict:
    """İşlemler hedefi (mobil: #/islemler/suz/…): month None ise tüm aylar; f: kind, category, merchant, uids, fx, pending, awaiting."""
    return {"screen": "islemler", "month": month, "title": title, **{k: v for k, v in f.items() if v not in (None, False, [], "")}}


# uyarının "link"i (web sayfası) → platformdan bağımsız hedef ekranı (target.screen)
LINK_TARGET = {"plan": "planlama", "zekat": "zekat", "hesaplar": "hesaplar", "tasarruf": "tasarruf", "borclar": "borclar",
               "fiyatlar": "fiyatlar", "ekstreler": "ekstreler", "transferler": "transferler", "istatistik": "istatistik"}
# hedef ekranı → özellik (prefs.MODULES): özellik kapalıysa o hedefe gidilmez
TARGET_MODULE = {"planlama": "plan", "taksitler": "plan", "oneriler": "plan", "zekat": "zekat", "hesaplar": "hesaplar",
                 "kumbara": "hesaplar", "tasarruf": "tasarruf", "abonelikler": "tasarruf", "borclar": "borclar",
                 "fiyatlar": "fiyatlar", "transferler": "transferler", "istatistik": "istatistik"}


def _pay_reason(st: dict) -> dict | None:
    """Faizin ödeme kaynaklı nedeni (db.interest_charges satırı): önceki ekstre geç mi, eksik mi ödendi, hiç mi ödenmedi.
    {"kind": "gec" | "eksik" | "odenmedi", "text", "days"?, "due_date", "paid", "debt"}; önceki ekstre yoksa None."""
    prev, pays = st["prev"], st["payments"]
    if not (prev and prev["due_date"]):
        return None
    debt = prev["total_debt"] or 0
    paid = round(sum(p["amount"] for p in pays), 2)
    on_time = round(sum(p["amount"] for p in pays if p["pay_date"] <= prev["due_date"]), 2)
    due = date.fromisoformat(prev["due_date"])
    base = {"due_date": prev["due_date"], "paid": paid, "debt": debt}
    if pays and on_time < debt - 1:
        first_late = next((p for p in pays if p["pay_date"] > prev["due_date"]), None)
        if first_late:
            days = (date.fromisoformat(first_late["pay_date"]) - due).days
            return {**base, "kind": "gec", "days": days, "pay_date": first_late["pay_date"],
                    "text": f"önceki ekstrenin son ödemesi {due:%d.%m}, ödeme {date.fromisoformat(first_late['pay_date']):%d.%m}: "
                            f"{days} gün geç. Bir gün geç ödemek bile dönem borcunun tamamına faiz işletir"}
        if paid < debt - 1:
            return {**base, "kind": "eksik",
                    "text": f"önceki dönem borcundan {_tl(paid)} ödendi, kalan {_tl(debt - paid)} için faiz işledi"}
    elif not pays:
        return {**base, "kind": "odenmedi",
                "text": f"önceki ekstreye ({_tl(debt)}, son ödeme {due:%d.%m}) ödeme görünmüyor"}
    return None


def statement_settled(sid: int, today: date | None = None, statements: list[dict] | None = None) -> bool:
    """Ekstre "geçmiş" mi: ödenmiş (Ödemeler ile aynı ölçü: _status odendi) ya da kartın daha yeni bir ekstresi kesilmiş
    (borcu yeni ekstreye devretti). Faiz alarmı yalnız açık ekstre için uyarıdır; geçmişte Faiz sayfasında bilgi kalır."""
    today = today or date.today()
    sts = statements if statements is not None else db.list_statements()
    st = next((x for x in sts if x["id"] == sid), None)
    if not st:
        return False
    if any(x["card_no"] == st["card_no"] and x["period_end"] > st["period_end"] and x["period_end"] <= today.isoformat()
           and x.get("source") != "excel" for x in sts):
        return True
    paid = db.statement_paid(st, today=today.isoformat())
    return paid is not None and money.diff_k(paid, st["total_debt"] or 0) >= -1


def interest_alarm(month: str, today: date | None = None, open_only: bool = False) -> list[dict]:
    """Faiz alarmı: bu dönem ödenen faiz / vade farkı ve NEDENİ (geç ödeme, eksik ödeme, taksit vade farkı).
    open_only (Özet uyarısı ve bildirim): yalnız henüz ödenmemiş, kartın son ekstresi (statement_settled değil); ödenmiş
    ya da devretmiş ekstrenin faizi "geçmiş" bilgidir (Faiz sayfası, interest_history), uyarı olmaz."""
    from app import book

    if book.hide_fees():  # ortak defterde faiz gizli
        return []
    out = []
    sts = db.list_statements() if open_only else None
    for st in db.interest_charges(month):
        if open_only and statement_settled(st["lines"][0]["statement_id"], today, sts):
            continue
        card = f"{st['bank']} …{st['card_no'][-4:]}"
        total = round(sum(x["amount"] for x in st["lines"]), 2)
        if total <= 0:
            continue
        keys = [(x, _fold(x["description"])) for x in st["lines"]]
        late = sum(x["amount"] for x, k in keys if "GECIKME" in k)
        shop = sum(x["amount"] for x, k in keys if "ALISVERIS" in k or "AKDI" in k)
        vade = [(x["description"].split("-", 1)[-1].strip(), x["amount"]) for x, k in keys if "VADEFARK" in k]
        reasons = []
        pr = _pay_reason(st) if late or shop else None
        if pr:
            reasons.append(pr["text"])
        if vade:
            reasons.append("taksitli işlemlere vade farkı eklendi: " + ", ".join(f"{m} {_tl(a)}" for m, a in vade[:5])
                           + ". Taksit yerine tek çekim seçersen vade farkı ödemezsin")
        out.append({"level": "kritik", "title": f"Faiz alarmı: {card} bu dönem {_tl(total)} faiz ve vergi",
                    "detail": ("Neden: " + "; ".join(reasons) + "." if reasons else
                               "Ekstrede faiz, vade farkı ya da faize bağlı vergi var.")
                              + (f" (gecikme faizi {_tl(late)}, alışveriş faizi {_tl(shop)})" if late or shop else "")
                              + " Önlem: bankada son ödeme gününde dönem borcunun tamamı için otomatik ödeme talimatı ver.",
                    "filter": {"kind": FEE}, "key": f"faiz:{_slug(card)}:{month}"})
    # istemeden gelen faiz geliri (vadesizde gecelik faiz vb.): arındır
    inc = [r for r in transactions(month) if is_interest_income(r) and not r.get("pending")]
    if inc:
        out.append({"level": "uyari", "title": f"Faiz geliri: {_tl(sum(r['amount'] for r in inc))} (arındırılacak)",
                    "detail": "Hesabına faiz işlemiş görünüyor. Faizden uzak durmak istiyorsan bu tutarı sevap beklemeden "
                              "ihtiyaç sahibine vererek arındırabilirsin; hesap türünü (ör. katılım ya da faizsiz vadesiz) kontrol et.",
                    "filter": {"kind": INCOME}, "key": f"faiz_geliri:{month}:{_fp(*sorted(r['uid'] for r in inc))}",
                    "target": _tx(month, "Faiz geliri", kind=INCOME, uids=[r["uid"] for r in inc])})
    return out


def interest_history(months: int = 24) -> dict:
    """Ekstrelerdeki faiz / vade farkı / faize bağlı vergi, dönem dönem (İstatistik → Faiz alarmı)."""
    from app import book

    if book.hide_fees():
        return {"months": [], "total": 0.0, "checked": 0, "hidden": True}
    periods = sorted({st["period_end"][:7] for st in db.list_statements()}, reverse=True)[:months]
    out = []
    for m in periods:
        alarms = interest_alarm(m)
        total = round(sum(sum(x["amount"] for x in st["lines"]) for st in db.interest_charges(m)), 2)
        if total > 0 or alarms:
            out.append({"month": m, "total": total, "alarms": alarms})
    return {"months": out, "total": round(sum(x["total"] for x in out), 2), "checked": len(periods)}


# faiz / ücret satırının türü (açıklamadan; fold_key: büyük harf, Türkçe karaktersiz, boşluksuz). Sıra önemli: "BSMV - ..."
# vergidir, "NAKIT AVANS FAIZI" nakit avanstır.
INTEREST_TYPES = (
    ("vergi", "Vergi (BSMV / KKDF)", ("BSMV", "KKDF", "VERGI")),
    ("nakit_avans", "Nakit avans faizi", ("NAKITAVANS", "AVANSFAIZ", "NAKITCEKIM")),
    ("gecikme", "Gecikme faizi", ("GECIKME",)),
    ("vade_farki", "Taksit vade farkı", ("VADEFARK",)),
    ("akdi", "Alışveriş (akdi) faizi", ("ALISVERIS", "AKDI")),
    ("kar_payi", "Kâr payı", ("KARPAYI",)),
    ("ucret", "Kart aidatı / ücret", ("AIDAT", "UCRET", "MASRAF", "KOMISYON")),
)
INTEREST_LABELS = {k: label for k, label, _ in INTEREST_TYPES} | {"faiz": "Faiz"}
TAX_KINDS = ("vergi",)
FEE_KINDS = ("ucret",)


def interest_type(desc: str) -> str:
    k = _fold(desc)
    return next((key for key, _, words in INTEREST_TYPES if any(w in k for w in words)), "faiz")


def _cap(s: str) -> str:
    return s[:1].upper() + s[1:]


def _interest_reason(kind: str, desc: str, pr: dict | None) -> str:
    """Satırın kısa nedeni: ödeme kaynaklı (geç / eksik / ödenmedi) bilgi varsa o, yoksa türün genel açıklaması."""
    if kind in ("gecikme", "akdi", "faiz", "kar_payi") and pr:
        return _cap(pr["text"]) + "."
    if kind == "gecikme":
        return "Son ödeme gününden sonra ödendiği için gecikme faizi işledi."
    if kind in ("akdi", "faiz", "kar_payi"):
        return "Dönem borcunun tamamı son ödeme gününe kadar ödenmediğinde (asgari ya da eksik ödeme) kalan borca faiz işler."
    if kind == "vade_farki":
        m = desc.split("-", 1)[-1].strip() if "-" in desc else ""
        return f"Taksitli alışverişe eklenen vade farkı{f' ({m})' if m else ''}. Tek çekimde vade farkı olmaz."
    if kind == "vergi":
        return "Faize ve vade farkına eklenen vergi (BSMV, KKDF): faiz olmazsa vergi de olmaz."
    if kind == "nakit_avans":
        return "Nakit avansta faiz çekildiği gün işlemeye başlar."
    if kind == "ucret":
        return "Bankanın kart aidatı ya da hizmet ücreti."
    return "Ekstrede faiz ya da ücret olarak görünüyor."


def interest_report(months: int = 12, today: date | None = None) -> dict:
    """Faiz ve ücretler sayfası (GET /api/interest): son `months` dönemde (0: tüm geçmiş) kart ekstrelerindeki faiz, vade
    farkı, faize bağlı vergi ve kart ücretleri; ay ay, kart kart, kalem kalem ve NEDENİ (interest_alarm ile aynı mantık:
    _pay_reason), veride karşılığı olan önleme önerileri ve hesaba işleyen faiz geliri. Ortak defterde faiz gizliyse
    (book.hide_fees) boş döner: hidden=True. Gizli kart ve gizli işaretli satır üyeye zaten gelmez (db süzgeçleri)."""
    from app import book

    today = today or date.today()
    cur = current_period(today)
    empty = {"hidden": False, "months": months, "from": None, "to": cur, "total": 0.0, "interest": 0.0, "tax": 0.0,
             "fee": 0.0, "count": 0, "by_month": [], "by_card": [], "by_type": [], "statements": [], "items": [],
             "tips": [], "income": {"total": 0.0, "items": []}, "early_close": []}
    if book.hide_fees():
        return {**empty, "hidden": True}
    start = add_months(cur, -(months - 1)) if months > 0 else None
    fees = [t for t in db.card_transactions() if t["txn_type"] == FEE and (not start or t["period"] >= start)]
    # nedeni için önceki ekstre ve ona yapılan ödemeler (dönem başına bir sorgu)
    charges = {st["lines"][0]["statement_id"]: st for p in sorted({t["period"] for t in fees}) for st in db.interest_charges(p)}
    reasons = {sid: _pay_reason(st) for sid, st in charges.items()}
    stmts = {s["id"]: s for s in db.list_statements()}
    items = []
    for t in fees:
        kind = interest_type(t["description"])
        sid = t["statement_id"]
        s = stmts.get(sid) or {}
        items.append({
            "uid": f"c{t['id']}", "id": t["id"], "date": t["txn_date"], "month": t["period"], "statement_id": sid,
            "period_end": t["period_end"], "due_date": s.get("due_date"), "bank": t["bank"], "card_no": t["account"],
            "last4": t["account"][-4:], "card": f"{t['bank']} …{t['account'][-4:]}", "description": t["description"],
            "type": kind, "type_label": INTEREST_LABELS[kind], "amount": _round(t["amount"]),
            "reason": _interest_reason(kind, t["description"], reasons.get(sid)),
        })
    start = start or (min(i["month"] for i in items) if items else cur)
    by_m: dict[str, float] = defaultdict(float)
    by_t: dict[str, float] = defaultdict(float)
    by_c: dict[str, dict] = {}
    by_s: dict[int, dict] = {}
    for i in items:
        by_m[i["month"]] += i["amount"]
        by_t[i["type"]] += i["amount"]
        c = by_c.setdefault(i["card_no"], {"card_no": i["card_no"], "last4": i["last4"], "bank": i["bank"], "card": i["card"],
                                           "total": 0.0, "count": 0, "last_date": i["date"]})
        c["total"] += i["amount"]
        c["count"] += 1
        c["last_date"] = max(c["last_date"], i["date"])
        st = by_s.setdefault(i["statement_id"], {"statement_id": i["statement_id"], "card": i["card"], "card_no": i["card_no"],
                                                 "period_end": i["period_end"], "due_date": i["due_date"], "month": i["month"],
                                                 "total": 0.0})
        st["total"] += i["amount"]
    for sid, st in by_s.items():
        pr = reasons.get(sid)
        st["total"] = _round(st["total"])
        st["reason"] = _cap(pr["text"]) if pr else None
        st["reason_kind"] = pr["kind"] if pr else None  # gec | eksik | odenmedi | None
    total = _round(sum(i["amount"] for i in items))
    tax = _round(sum(i["amount"] for i in items if i["type"] in TAX_KINDS))
    fee = _round(sum(i["amount"] for i in items if i["type"] in FEE_KINDS))
    # istemeden gelen faiz geliri (vadesizde gecelik faiz vb.): interest_alarm ile aynı ölçüt
    inc = [r for r in transactions(None, today=today) if is_interest_income(r) and not r.get("pending") and r["month"] >= start]
    ec = early_close_cards()
    return {
        **empty, "from": start, "total": total, "interest": _round(total - tax - fee), "tax": tax, "fee": fee,
        "count": len(items),
        "by_month": [{"month": m, "total": _round(by_m.get(m, 0))} for m in month_range(start, max(cur, start))],
        "by_card": sorted(({**c, "total": _round(c["total"])} for c in by_c.values()), key=lambda c: -c["total"]),
        "by_type": sorted(({"type": k, "label": INTEREST_LABELS[k], "total": _round(v)} for k, v in by_t.items()),
                          key=lambda x: -x["total"]),
        "statements": sorted(by_s.values(), key=lambda x: x["period_end"], reverse=True),
        "items": items,
        "tips": _interest_tips(items, list(by_s.values()), stmts, f"Son {months} ayda" if months > 0 else "Şimdiye dek", ec),
        # kalan taksitlerinde vade farkı olan (ya da erken kapatılmış) kartlar: "Erken kapattım" eylemi ve kazanç
        "early_close": ec,
        "income": {"total": _round(sum(r["amount"] for r in inc)),
                   "items": [{"uid": r["uid"], "date": r["date"], "description": r["description"], "amount": _round(r["amount"])}
                             for r in sorted(inc, key=lambda r: r["date"], reverse=True)]},
    }


def early_close_cards() -> list[dict]:
    """Faiz sayfası: kalan taksitlerinde vade farkı/vergi olan kartlar (yalnız taksitlendirme kaynaklı; gecikme faizi
    olan kartta bu eylem yok) ve erken kapama kaydı ya da ekstreden tanınmış kapaması olanlar. Kart başına
    {card_no, bank, last4, card, **early_close.card_info}; vade farkı en büyük önce. Faiz gizliyse boş."""
    from app import book, early_close

    if book.hide_fees():
        return []
    out = []
    for acc, p in card_projection().items():
        raw = p.get("early_close")
        info = early_close.card_info(raw, p["bank"])
        if not info or not (money.gt(raw["fee_left"], 0) or info["record"] or info["detected"]):
            continue
        out.append({"card_no": acc, "bank": p["bank"], "last4": acc[-4:], "card": f"{p['bank']} …{acc[-4:]}", **info})
    return sorted(out, key=lambda c: -(c["fee_left"] or 0))


def _interest_tips(items: list[dict], stmts: list[dict], all_stmts: dict[int, dict], span: str,
                   early: list[dict] | None = None) -> list[dict]:
    """Faizi önleme önerileri: yalnız kullanıcının verisinde karşılığı olanlar (ör. vade farkı yoksa "tek çekim" yok).
    span: cümlenin zaman öbeği ("Son 12 ayda"). early: early_close_cards (kalan vade farkı varsa "erken kapat")."""
    def total(*kinds):
        return _round(sum(i["amount"] for i in items if i["type"] in kinds))

    out = []
    late = [s for s in stmts if s.get("reason_kind") in ("gec", "odenmedi")]
    if total("gecikme") or late:
        # kartın bilinen sıradaki son ödeme günü (en yeni ekstrenin "sonraki son ödeme"si, yoksa son ödemesi)
        days = []
        for card in sorted({s["card_no"] for s in late} | {i["card_no"] for i in items if i["type"] == "gecikme"}):
            st = max((x for x in all_stmts.values() if x["card_no"] == card), key=lambda x: x["period_end"], default=None)
            d = st and (st.get("next_due_date") or st.get("due_date"))
            if d:
                days.append(f"{st['bank']} …{card[-4:]} {date.fromisoformat(d):%d.%m}")
        out.append({"key": "otomatik_odeme", "title": "Son ödeme gününü kaçırma",
                    "detail": ("Sıradaki son ödeme: " + ", ".join(days) + ". " if days else "")
                              + "Bankada dönem borcunun tamamı için otomatik ödeme talimatı ver; bir gün gecikme bile "
                                "gecikme faizi ve vergisi doğurur."})
    shop = total("akdi", "faiz", "kar_payi")
    if shop or any(s.get("reason_kind") == "eksik" for s in stmts):
        out.append({"key": "tamamini_ode", "title": "Asgari değil, borcun tamamını öde",
                    "detail": (f"{span} {_tl(shop)} faiz ödedin. " if shop else "")
                              + "Asgari ya da eksik ödeme kalan borca faiz işletir; ekstre borcunun tamamını son ödeme "
                                "gününe kadar öde."})
    if total("vade_farki"):
        n = len({i["description"].split("-", 1)[-1].strip() for i in items if i["type"] == "vade_farki"})
        out.append({"key": "tek_cekim", "title": "Taksit yerine tek çekim",
                    "detail": f"{span} {n} taksitli alışverişe {_tl(total('vade_farki'))} vade farkı eklendi. Tek çekim yaparsan "
                              "ya da biriktirip peşin alırsan bu tutarı ve vergisini ödemezsin."})
    left = sum(c["fee_left"] or 0 for c in early or [])
    if money.gt(left, 0):
        out.append({"key": "erken_kapat", "title": "Kalan taksitleri erken kapat",
                    "detail": f"Kalan taksitlerinde {_tl(left)} vade farkı ve vergi var; taksitleri erken kapatırsan en "
                              "çok bu kadarını ödemezsin. Kesin tutarı bankandan öğren; kapattıysan aşağıda kartın "
                              "satırında \"Erken kapattım\" de."})
    if total("nakit_avans"):
        out.append({"key": "nakit_avans", "title": "Karttan nakit çekme",
                    "detail": f"{span} nakit avans için {_tl(total('nakit_avans'))} faiz ödedin. Nakit avansta faiz ilk günden "
                              "işler; nakit ihtiyacını vadesiz hesaptan karşıla."})
    if total("ucret"):
        cards = ", ".join(sorted({i["card"] for i in items if i["type"] == "ucret"}))
        out.append({"key": "aidat", "title": "Kart aidatı ve ücretler",
                    "detail": f"{cards}: {_tl(total('ucret'))} ücret. Bankadan aidat iadesi iste ya da aidatsız bir "
                              "karta geç."})
    return out


def insights(month: str, today: date | None = None) -> list[dict]:
    """Seçili ay + önümüzdeki aylar için dikkat edilmesi gerekenler. level: kritik | uyari | bilgi | iyi"""
    today = today or date.today()
    out = []
    rows = transactions(month, today=today)
    live = [r for r in rows if not r.get("pending") and not r.get("skipped")]
    t = _totals(rows)
    statements = db.list_statements()
    p = plan(6, today=today)

    # 1) Faiz: yalnız açık (ödenmemiş, kartın son) ekstrenin faizi uyarıdır; ödenmiş/devretmiş ekstrenin faizi geçmiş
    # bilgi (Faiz sayfası), uyarı da bildirim de olmaz (18.11: ödenmiş Ekim ekstresinin faizi hâlâ uyarıydı)
    fee_rows = [r for r in live if r["kind"] == FEE]
    charged = {st["lines"][0]["statement_id"] for st in db.interest_charges(month)} if fee_rows else set()
    settled = bool(charged) and all(statement_settled(sid, today, statements) for sid in charged)
    if fee_rows and not settled:
        out += interest_alarm(month, today, open_only=True) or [{
            "level": "kritik", "title": f"{_tl(t['fees'])} faiz ve vergi ödedin",
            "detail": "Ekstre borcunun tamamı son ödeme tarihine kadar ödenmediğinde alışveriş faizi, geç "
                      "ödendiğinde gecikme faizi işler; üstüne BSMV ve KKDF eklenir. Asgari değil, toplam borcu öde.",
            "filter": {"kind": FEE}, "key": f"faiz:{month}"}]

    # 2) Gecikmiş veya kısmi ödenmiş (yaklaşanlar "Ödemeler" kartında)
    for x in payables(today):
        if x["status"] == "gecikti":
            out.append({"level": "kritik", "title": f"{x['title']}: son ödeme {abs(x['days_left'])} gün geçti",
                        "detail": f"{_tl(x['amount'])} ödenmedi olarak görünüyor. Ödediysen \"Ödedim\" ile işaretle; "
                                  "ödemediysen gecikme faizi işliyor.",
                        "pay": {"type": x["type"], "id": x["id"]}, "key": f"gecikti:{x['type']}:{x['id']}:{x.get('due_date') or ''}",
                        "target": {"screen": "odemeler", "type": x["type"], "id": x["id"]}})
        elif x["status"] == "kismi":
            out.append({"level": "uyari", "title": f"{x['title']}: {_tl(x['amount'] - x['paid_amount'])} kaldı",
                        "detail": "Kısmi ödeme yaptın; kalan borca faiz işler.",
                        "pay": {"type": x["type"], "id": x["id"]},
                        "key": f"kismi:{x['type']}:{x['id']}:{_round(x['amount'] - x['paid_amount']):g}",
                        "target": {"screen": "odemeler", "type": x["type"], "id": x["id"]}})

    # 2+) Kart ekstresi "ödendi" ama hangi hesaptan çıktığı belli değil: Harcanabilir'den ayrı kalem olarak düşülüyor
    try:
        accs = db.list_accounts()
        for u in db.unknown_statement_payments(today.isoformat(), statements, accs):
            fatura = u.get("type") == "fatura"  # fatura Ödendi'de hesap söylenmemiş (db.unknown_bill_payments)
            out.append({"level": "uyari", "title": f"{_tl(u['amount'])} ödemenin hesabı belli değil — seç",
                        "detail": f"{u['title']} {'faturasını' if fatura else 'ekstresini'} ödendi olarak işaretledin ama hangi hesaptan ödediğin belli "
                                  "değil. Hesabı seçersen bakiyesi düşer; seçmezsen banka dökümü gelince aynı ödemeyle "
                                  "eşleşir. " + ("O zamana kadar bu tutar Harcanabilir'den ayrıca düşülüyor."
                                                 if u["deducted"] else
                                                 "Bir hesabının bakiyesi ödemeden sonra güncellendiği için ödeme o "
                                                 "bakiyenin içinde sayılıyor, ayrıca düşülmüyor."),
                        **({"pay": {"type": "bill", "id": u["bill_id"]},
                            "target": {"screen": "odemeler", "type": "bill", "id": u["bill_id"]}} if fatura else
                           {"pay": {"type": "statement", "id": u["statement_id"]},
                            "target": {"screen": "odemeler", "type": "statement", "id": u["statement_id"]}}
                           if u["statement_id"] else {"target": {"screen": "kartlar"}}),
                        "key": f"belirsiz_odeme:{'f' + str(u['bill_id']) if fatura else u['statement_id'] or 'c' + str(u.get('card_payment_id'))}:{u['paid_at']}:"
                               f"{_round(u['amount']):g}"})
        # 2++) Bakiyesi eksi ya da uzun süredir güncellenmemiş hesap (sessiz kalmasın)
        for a in account_alerts(accs, today).values():
            out.append({"level": "uyari", "title": a["text"].split(" — ")[0],
                        "detail": "Döküm yükle ya da Hesaplar'dan bakiyeyi düzelt; Harcanabilir ve Net durum bu hesabın "
                                  "bakiyesiyle hesaplanıyor." if a["kind"] == "guncel_degil" else
                                  "Banka hesabı genelde eksiye düşmez: bir ödeme iki kez düşülmüş ya da bakiye eski olabilir. "
                                  "Döküm yükle ya da Hesaplar'dan bakiyeyi düzelt.",
                        "key": f"hesap_{a['kind']}:{a['account_id']}:{a['as_of']}",
                        "target": {"screen": "hesaplar", "id": a["account_id"]}})
    except Exception:  # noqa: BLE001 - uyarı hesabı özeti bozmasın
        logging.getLogger("hesapkitap.finance").warning("hesap uyarıları hesaplanamadı", exc_info=True)

    # 2-) Altın/döviz kumbarası: bu ayın alım günü geldi, henüz alınmadı
    for j in db.list_jars(today, include_closed=False):
        if (j.get("unit") or "TRY") == "TRY" or not j["monthly"] or not j["auto_day"] or today.day < j["auto_day"]:
            continue
        if sum(m["amount"] for m in j["moves"] if m["move_date"][:7] == today.strftime("%Y-%m") and m["cost"]) >= j["monthly"] - 1e-9:
            continue
        from app import zakat

        label, _, sym = zakat.KINDS[j["unit"]]
        try:
            approx = zakat._value_at(j["unit"], j["monthly"], zakat.prices()["prices"])
        except Exception:  # noqa: BLE001
            approx = None
        qty = f"{j['monthly']:g} {sym}" if sym in ("gr", "adet") else f"{sym}{j['monthly']:g}"
        out.append({"level": "bilgi", "title": f"{j['name']}: bu ay {qty} {label.lower()} alma günü"
                    + (f" (≈ {_tl(approx)})" if approx else ""),
                    "detail": "Aldıktan sonra Hesaplar → Kumbaralar'da \"Aldım\" de; altın varlıklarına alış tarihiyle eklenir.",
                    "link": "hesaplar", "key": f"kumbara:{j['id']}:{today:%Y-%m}", "target": {"screen": "kumbara", "id": j["id"]}})

    # 2a) Ramazan / fitre / Kurban yaklaşıyor
    try:
        from app import zakat as _z

        out += _z.holy_insights(today)
    except Exception:  # noqa: BLE001
        pass

    # 2b) Her ay tekrarlayan ama sabit kalem olmayan ödemeler: planlama gelecek ayları bilmiyor
    try:
        sug = recurring_suggestions(today)
    except Exception:  # noqa: BLE001 - öneri hesabı özet sayfasını bozmasın
        sug = []
    if sug:
        top = ", ".join(f"{(s['category'] or 'ödeme').split(' & ')[0]} {_tl(s['amount'])}" for s in sug[:2])  # kişi adı yok
        out.append({"level": "bilgi", "title": f"Her ay tekrarlayan {len(sug)} ödeme sabit kalem değil",
                    "detail": f"{top}{' …' if len(sug) > 2 else ''}. Sabit kalem yaparsan gelecek aylar planlamaya girer.",
                    "link": "plan", "key": f"sabit_oneri:{_fp(*sorted(s['key'] for s in sug))}", "target": {"screen": "oneriler"}})

    # 1z) Zekât günü / ek kontrol günü yaklaşıyor
    try:
        from app import zakat

        for z in zakat.upcoming_checks():
            when = "bugün" if z["days_left"] == 0 else f"{z['days_left']} gün sonra" if z["days_left"] > 0 else f"{-z['days_left']} gün önceydi"
            if z["kind"] == "zekat":
                out.append({"level": "uyari", "title": f"🌙 {z['name']}: zekât günü {when} ({_tl(z['amount'])})",
                            "detail": f"{z['date'][8:10]}.{z['date'][5:7]}.{z['date'][:4]} · {z['hijri']}. Verince Zekât sayfasında \"Ödeme ekle\".",
                            "link": "zekat", "key": f"zekat:{_fp(z['name'])}:{z['date']}"})
            else:
                out.append({"level": "uyari", "title": f"🌙 {z['name']}: zekât kontrolü {when}",
                            "detail": f"{z['date'][8:10]}.{z['date'][5:7]}.{z['date'][:4]} · {z['hijri']}. Bugünkü toplamla yeniden hesapla; "
                                      f"fark {_tl(z['amount'])}" + (" — tamamla." if z["amount"] > 0 else " — ek ödeme gerekmiyor."),
                            "link": "zekat", "key": f"zekat_kontrol:{_fp(z['name'])}:{z['date']}"})
    except Exception:  # noqa: BLE001 - zekât (fiyat servisi) özeti bozmasın
        pass

    # 2a) Maaş görünmeyen aylar: ilk ve son maaş arasında boşluk → o aylara ait döküm eksik
    sal_ids = {r["id"] for r in db.list_recurring() if _is_salary(r)}
    sal = sorted({e["month"] for e in db.list_entries() if e["kind"] == INCOME and not e["skipped"] and _salary_entry(e, sal_ids)})
    if len(sal) >= 2:
        gaps, m = [], sal[0]
        while m < sal[-1]:
            if m not in sal:
                gaps.append(m)
            m = add_months(m, 1)
        if gaps:
            out.append({"level": "uyari", "title": f"{len(gaps)} ayda maaş dökümü yok",
                        "detail": f"{period_name(gaps[0])} – {period_name(gaps[-1])} dönemleri arasında dökümde maaş yok. "
                                  "Maaş kalemin varsa o aylarda tahmini tutar gelire yazılır; kesin tutar için maaşın yattığı hesabın bu aylara "
                                  "ait dökümünü yükle.",
                        "link": "ekstreler", "key": f"maas_yok:{gaps[0]}:{gaps[-1]}:{len(gaps)}", "target": {"screen": "ekstreler"}})

    # 2b) Hesaptan kart ödemesi var ama ekstresi yok → o dönemin harcamaları hiç sayılmamış
    # (kartın yüklenen ilk ekstresinden eski ödemeler — bankanın arşivi — hiç gösterilmez)
    missing: dict[str, list] = defaultdict(list)
    for x in db.card_payments_without_statement():
        if not x["before_first"]:
            missing[x["card_last4"] or "?"].append(x)
    for last4, ps in missing.items():
        bank = next((x["account"] for x in ps if x["account"]), "")
        bank = re.sub(r"\s+(KATILIM\s+)?BANKASI.*$", "", bank, flags=re.I).strip()
        card = f"{bank} …{last4}" if last4 != "?" else "Bir kart"
        out.append({"level": "uyari",
                    "title": f"{card}: {len(ps)} ödemenin ekstresi yüklenmemiş ({_tl(sum(x['amount'] for x in ps))})",
                    "detail": "Hesabından bu karta ödeme yapılmış ama o döneme ait kart ekstresi yok; o dönemin kart harcaması "
                              "bilinmiyor. Ödenen tutar harcamana katılmadı, \"tahmini\" olarak ayrı gösteriliyor. Ödemeler: "
                              + ", ".join(f"{x['pay_date'][8:10]}.{x['pay_date'][5:7]} {_tl(x['amount'])}" for x in ps)
                              + ". Ekstreler sayfasından o ayların kart ekstresini yükle.",
                    "link": "ekstreler", "key": f"ekstre_yok:{last4}:{_fp(*sorted(x['pay_date'] for x in ps))}"})

    # 2c) Ödemeler kartında görünmeyen açık borçlar (vadesiz ya da döviz/altın)
    open_debt = [d for d in db.list_debts(open_only=True, today=today) if d["direction"] == "borc" and d["remaining"] > 0
                 and (d["asset"] != "TRY" or not d["due_date"])]
    if open_debt:
        out.append({"level": "bilgi", "title": f"{len(open_debt)} açık borcun var",
                    "detail": " · ".join(f"{d['person']}: {fmt_asset(d['remaining'], d['asset'])}"
                                         + (f" (vade {date.fromisoformat(d['due_date']):%d.%m})" if d["due_date"] else "")
                                         for d in open_debt) + ". Borç / Alacak sayfasından takip et.", "link": "borclar",
                    "key": f"borc:{_fp(*sorted((d['id'], d['remaining']) for d in open_debt))}",
                    "target": {"screen": "borclar", **({"person": open_debt[0]["person"]} if len(open_debt) == 1 else {})}})

    # 2e) Fiyatı belirgin artan ürünler (fişlerden; son 120 gün içinde alınmış olanlar)
    recent = (today - timedelta(days=120)).isoformat()
    up = [p for p in db.price_history() if p["change_pct"] >= 10 and p["last_date"] >= recent][:4]
    if up:
        out.append({"level": "bilgi", "title": f"{len(up)} üründe zam var (fişlerinden)",
                    "detail": " · ".join(f"{p['product']}: {_tl(p['first_price'])} → {_tl(p['last_price'])} (+%{p['change_pct']:g})"
                                         for p in up) + ".", "link": "fiyatlar",
                    "key": f"zam:{_fp(*((p['product'], p['last_price']) for p in up))}"})

    # 2d) Bekleyen alacaklar (sana borçlu olanlar)
    # kapanmış (settled_at) ya da kalanı sıfır olan (tamamı tahsil edilmiş / vazgeçilmiş) alacak sayılmaz
    open_rec = [d for d in db.list_debts(open_only=True, today=today) if d["direction"] == "alacak" and d["remaining"] > 0]
    if open_rec:
        parts = [f"{d['person']}: {fmt_asset(d['remaining'], d['asset'])}"
                 + (f" (vade {date.fromisoformat(d['due_date']):%d.%m})" if d["due_date"] else
                    f" ({(today - date.fromisoformat(d['debt_date'])).days} gündür)") for d in open_rec]
        overdue = any(d["due_date"] and d["due_date"] < today.isoformat() for d in open_rec)
        out.append({"level": "uyari" if overdue else "bilgi",
                    "title": f"{len(open_rec)} alacağın var" + (" — vadesi geçen var" if overdue else ""),
                    "detail": " · ".join(parts) + ". Borç / Alacak sayfasından takip et; havale gelince TL alacaklar "
                              "kendiliğinden kapanır.", "link": "borclar",
                    "key": f"alacak:{_fp(*sorted((d['id'], d['remaining']) for d in open_rec))}:{int(overdue)}",
                    "target": {"screen": "borclar", **({"person": open_rec[0]["person"]} if len(open_rec) == 1 else {})}})

    # 3) Açık veren aylar
    has_income = any(r["kind"] == INCOME for r in p["recurring"]) or any(
        l["kind"] == INCOME for mm in p["months"] for l in mm["lines"])
    if has_income:
        # Sadece kesin kalemler: tahmini kart harcaması "açık" sayılmaz
        neg = [mm for mm in p["months"] if mm["net"] < 0]
        if neg:
            worst = min(neg, key=lambda mm: mm["net"])
            out.append({"level": "kritik",
                        "title": f"Önümüzdeki {len(p['months'])} aydan {len(neg)} tanesinde kesin giderler geliri aşıyor",
                        "detail": f"Toplam açık {_tl(-sum(mm['net'] for mm in neg))}; en kötü ay {worst['month']} "
                                  f"({_tl(-worst['net'])}). Taksit, abonelik, sabit gider ve faturalar dahil.",
                        "link": "plan", "key": f"acik:{current_period(today)}:{len(neg)}"})
        else:
            tight = [mm for mm in p["months"] if mm["net_with_estimate"] < 0 and mm["estimated"]]
            if tight:
                out.append({"level": "bilgi",
                            "title": f"Harcamalar son aylardaki gibi giderse {len(tight)} ayda sıkışabilirsin",
                            "detail": f"Kesin giderler gelirin altında; ama tahmini kart harcamasıyla {tight[0]['month']} "
                                      f"için net {_tl(tight[0]['net_with_estimate'])}. Bütçe veya kısma hedefi koymayı düşün.",
                            "link": "plan", "key": f"sikisma:{current_period(today)}:{len(tight)}"})
    else:
        out.append({"level": "bilgi", "title": "Gelirin tanımlı değil",
                    "detail": "Maaşını Planlama → Sabit kalemler'e eklersen her ay ne kadar artı/eksi verdiğini görürsün.",
                    "link": "plan", "soft_link": True, "key": "gelir_yok"})

    # 4) Taksit yükü
    next_m = add_months(current_period(today), 1)
    nxt = next((mm for mm in p["months"] if mm["month"] == next_m), None)
    if nxt and nxt["groups"].get("taksit"):
        inst = nxt["groups"]["taksit"]
        msg = f"{next_m} ayına {_tl(inst)} taksit devrediyor."
        if nxt["income"]:
            msg += f" Gelirine oranı: %{inst / nxt['income'] * 100:.0f}."
        out.append({"level": "uyari" if nxt["income"] and inst / nxt["income"] > 0.3 else "bilgi",
                    "title": "Gelecek ayın taksit yükü", "detail": msg, "link": "plan", "soft_link": True,
                    "key": f"taksit_yuku:{next_m}", "target": {"screen": "taksitler"}})

    # 5a) Taksitlendirme maliyeti (vade farkı/kâr payı + BSMV + KKDF taksitleri)
    fee_inst = [i for acc in p["projection"] for i in acc["installments"] if i.get("fee")]
    if fee_inst:
        total = sum(i["amount"] for i in fee_inst)
        months_left = len({i["month"] for i in fee_inst})
        # kart başına kalan vade farkı: istemci uyarıda "Bunu kapattım" der (yetenek insight_early_close → Faiz sayfasında
        # o kartın erken kapama sayfası; PUT /api/cards/early-close). Kapama kaydı / ekstreden tanıma projeksiyonu düzeltir,
        # uyarı kendiliğinden kalkar
        per: dict[str, dict] = {}
        for acc in p["projection"]:
            left = sum(i["amount"] for i in acc["installments"] if i.get("fee"))
            if money.gt(left, 0):
                per[acc["account"]] = {"card_no": acc["account"], "card": f"{acc['bank']} …{acc['account'][-4:]}",
                                       "fee_left": _round(left)}
        out.append({"level": "uyari", "title": f"Taksitlendirme sana {_tl(total)} daha vade farkı ve vergi ödetecek",
                    "detail": f"Önümüzdeki {months_left} ay boyunca. Taksitli alışverişte vade farkı tutarın ~%25-35'ine "
                              f"çıkabiliyor; mümkünse tek çekim yap. Taksitleri erken kapatırsan en çok {_tl(total)} vade "
                              "farkı ve vergi ödemezsin; kesin tutarı bankandan öğren. Kapattıysan \"Bunu kapattım\" de; "
                              "sonraki ekstre doğrular.",
                    "filter": {"kind": FEE}, "key": f"vade_farki:{current_period(today)}:{_round(total):g}",
                    "target": {"screen": "taksitler"}, "early_close": sorted(per.values(), key=lambda c: -c["fee_left"]),
                    "cta_closed": "Bunu kapattım"})

    # 5) Biten taksitler (rahatlama)
    ending: dict[str, list] = defaultdict(list)
    for acc in p["projection"]:
        for i in acc["installments"]:
            if i.get("early_close"):
                continue  # erken kapama: taksit bitişi değil, tek seferlik ödeme
            n, total = map(int, i["installment"].split("/"))
            if n == total and i["amount"] > 0 and not i.get("fee"):
                ending[i["month"]].append(i)
    for m, items in sorted(ending.items())[:2]:
        top = ", ".join(i["description"] for i in sorted(items, key=lambda i: -i["amount"])[:3])
        out.append({"level": "iyi", "title": f"{m} ekstresinden sonra aylık {_tl(sum(i['amount'] for i in items))} taksit bitiyor",
                    "detail": f"Son taksitler: {top}", "link": "plan", "soft_link": True,
                    "key": f"taksit_bitiyor:{m}", "target": {"screen": "taksitler"}})

    # 5b) Bütçe
    for b in budgets(month):
        if b["pct"] >= 100:
            out.append({"level": "kritik", "title": f"{b['category']} bütçesi aşıldı (%{b['pct']:.0f})",
                        "detail": f"{_tl(b['spent'])} / {_tl(b['limit'])} · {_tl(-b['remaining'])} fazla",
                        "filter": {"category": b["category"]}, "key": f"butce:{_slug(b['category'])}:{month}"})
        elif b["pct"] >= 80:
            out.append({"level": "uyari", "title": f"{b['category']}: bütçenin %{b['pct']:.0f} kadarı harcandı",
                        "detail": f"Kalan {_tl(b['remaining'])} (limit {_tl(b['limit'])})", "filter": {"category": b["category"]},
                        "key": f"butce_yakin:{_slug(b['category'])}:{month}"})

    # 6) Kategori artışı
    prev = add_months(month, -1)
    prev_rows = [r for r in transactions(prev, today=today) if not r.get("pending") and not r.get("skipped")]
    accounts_now = {st["card_no"] for st in statements if st["period"] == month}
    accounts_prev = {st["card_no"] for st in statements if st["period"] == prev}
    # Ekstre kapsamı farklıysa (ör. önceki ayın ekstresi yüklenmemiş) kıyas yanıltıcı olur
    if prev_rows and accounts_now == accounts_prev:
        cur_c = {g["name"]: g["amount"] for g in _group([r for r in live if _spends(r, (*CARD_SPEND, EXPENSE))], "category")}
        prev_c = {g["name"]: g["amount"] for g in _group([r for r in prev_rows if _spends(r, (*CARD_SPEND, EXPENSE))], "category")}
        for cat, amt in sorted(cur_c.items(), key=lambda x: -x[1]):
            base = prev_c.get(cat, 0)
            if base > 500 and amt > base * 1.3 and amt - base > 1000:
                out.append({"level": "uyari", "title": f"{cat} harcaması %{(amt / base - 1) * 100:.0f} arttı",
                            "detail": f"{prev}: {_tl(base)} → {month}: {_tl(amt)}", "filter": {"category": cat},
                            "key": f"artis:{_slug(cat)}:{month}"})

    # 7) Abonelikler
    for sub in subscriptions():
        if sub["status"] == "iptal" and sub["charged_after_cancel"] and sub.get("refund_waiting"):
            # iade istendi, o günden sonra yeni çekim yok: durum notu (push yok: anahtar iptal_cekim değil)
            out.append({"level": "uyari", "title": f"{sub['merchant'].title()}: iade bekleniyor",
                        "detail": f"{_tl(sub['charged_after_cancel'])} iadesini {date.fromisoformat(sub['refund_requested_at']):%d.%m} "
                                  "tarihinde istedin. İade ekstreye düşünce bu uyarı kendiliğinden kapanır.", "link": "tasarruf",
                        "key": f"iade_bekle:{_slug(sub['merchant'])}:{_round(sub['charged_after_cancel']):g}",
                        "target": {"screen": "abonelikler", "merchant": sub["merchant"]}})
        elif sub["status"] == "iptal" and sub["charged_after_cancel"]:
            out.append({"level": "kritik", "title": f"{sub['merchant'].title()} iptal edilmişti ama yine çekildi",
                        "detail": f"{date.fromisoformat(sub['cancelled_at']):%d.%m} iptalinden sonra {_tl(sub['charged_after_cancel'])} "
                                  "çekim var. İptal tamamlanmamış olabilir; hesabını kontrol et, iade iste.", "link": "tasarruf",
                        "key": f"iptal_cekim:{_slug(sub['merchant'])}:{_round(sub['charged_after_cancel']):g}",
                        "target": {"screen": "abonelikler", "merchant": sub["merchant"]}})
        if sub["status"] == "dusuruldu" and sub["overcharged"]:
            out.append({"level": "uyari", "title": f"{sub['merchant'].title()} paketi düşmemiş görünüyor",
                        "detail": f"Yeni paket {_tl(sub['new_amount'])} olmalıydı; {_tl(sub['overcharged'])} fazla çekildi.",
                        "link": "tasarruf", "key": f"paket:{_slug(sub['merchant'])}:{_round(sub['overcharged']):g}",
                        "target": {"screen": "abonelikler"}})
    out += store_subs.cancel_alerts(today)  # mağaza aboneliği (App Store / Google Play) iptalden sonra yine çekildi
    # 7a) Aynı abonelik satıcısına kısa sürede benzer tutarlı birden çok ödeme: çift üyelik / çift çekim olabilir
    out += duplicate_charges(today)
    subs = [s for acc in p["projection"] for s in acc["subscriptions"]]
    if subs:
        total = sum(s["amount"] for s in subs)
        names = ", ".join(s["description"].title() for s in sorted(subs, key=lambda s: -s["amount"])[:5])
        out.append({"level": "bilgi", "title": f"Aylık abonelik yükü ≈ {_tl(total)}",
                    "detail": f"{len(subs)} abonelik: {names}… Tasarruf sayfasından kullanmadıklarını iptal edildi diye işaretle.",
                    "link": "tasarruf", "key": f"abonelik_yuku:{_round(total):g}", "target": {"screen": "abonelikler"}})

    # 7b) Kısma hedefleri: bu ay hedefi aştıysa
    for g in goals_review(today):
        cur = next((m for m in g["months"] if m["month"] == month), None)
        if g["active"] and cur and cur["spent"] > g["target"]:
            out.append({"level": "uyari", "title": f"{g['name']} hedefini aştın: {_tl(cur['spent'])} / {_tl(g['target'])}",
                        "detail": g["note"] or "Kısma hedefi", "link": "tasarruf",
                        "key": f"hedef:{g.get('id') or _slug(g['name'])}:{month}"})

    # 8) Döviz
    fx = [r for r in live if r.get("fx")]
    if fx:
        out.append({"level": "bilgi", "title": f"{_tl(sum(r['amount'] for r in fx))} dövizli harcama",
                    "detail": f"{len(fx)} işlem dolar/euro bazlı; kur artınca bu kalemler kendiliğinden pahalanır.",
                    "filter": {"fx": True}, "key": f"doviz:{month}"})

    # 9) Limit kullanımı
    for s in statements:
        if s["period"] == month and s["credit_limit"]:
            unpaid = max(0.0, s["total_debt"] - (s["paid_amount"] or 0))
            ratio = unpaid / s["credit_limit"]
            if ratio > 0.5:
                out.append({"level": "uyari", "title": f"{s['card_no']} limit doluluğu: %{ratio * 100:.0f}",
                            "detail": "Ödenmemiş ekstre borcu limite göre yüksek; tamamı son ödeme gününe kadar "
                                      "ödenmezse kalan borca faiz işler.",
                            "link": "ekstreler", "key": f"limit:{_slug(s['card_no'])}:{month}"})

    # 9b) Aynı gelir bu dönemde birden fazla (ör. ay dönümü kayınca ya da yanlış tarihle girilince)
    incomes = defaultdict(list)
    for r in live:
        if r["kind"] == INCOME:
            incomes[r["description"].strip().casefold()].append(r)
    for rs in incomes.values():
        if len(rs) > 1:
            dates = ", ".join(f"{date.fromisoformat(r['date'][:10]):%d.%m.%Y}" for r in sorted(rs, key=lambda r: r["date"]))
            out.append({"level": "uyari", "title": f"\"{rs[0]['description']}\" bu dönemde {len(rs)} kez görünüyor",
                        "detail": f"Tarihler: {dates}. Biri yanlış tarihle girilmiş olabilir; İşlemler → Gelir'den düzelt.",
                        "filter": {"kind": INCOME}, "key": f"gelir_tekrar:{_fp(*sorted(r['uid'] for r in rs))}",
                        "target": _tx(month, rs[0]["description"], kind=INCOME, uids=[r["uid"] for r in rs])})

    # 10) Kategorisiz
    unc = [r for r in live if r["category"] == "Kategorisiz"]
    if unc:
        out.append({"level": "bilgi", "title": f"{len(unc)} işlem kategorisiz",
                    "detail": "Dokun: aynı işyerindekilere tek seferde kategori ver; bundan sonrası için kural oluşur.",
                    "filter": {"category": "Kategorisiz"}, "key": f"kategorisiz:{month}:{_fp(*sorted(r['uid'] for r in unc))}"})

    # 11) Ekstre bekleyen kredi kartı girişleri (eski olanlar eşleşmemiş demektir)
    waiting = [r for r in rows if r.get("awaiting_statement")]
    stale = [r for r in waiting if (today - date.fromisoformat(r["date"][:10])).days > 45]
    if stale:
        out.append({"level": "uyari", "title": f"{len(stale)} kredi kartı gideri ekstreyle eşleşmedi",
                    "detail": "45 günden eski ama ekstrede karşılığı bulunamadı. Kayda dokunup elle eşleştir "
                              "ya da ödeme şeklini düzelt; yoksa iki kez sayılabilir.",
                    "filter": {"awaiting": True}, "key": f"eslesmedi:{_fp(*sorted(r['uid'] for r in stale))}",
                    "target": _tx(month, "Ekstreyle eşleşmeyenler", awaiting=True, uids=[r["uid"] for r in stale])})

    # 12) Bekleyen sabit kalemler
    pend = [r for r in rows if r.get("pending")]
    if pend and month <= current_period(today):
        out.append({"level": "bilgi", "title": f"{len(pend)} sabit kalem onay bekliyor",
                    "detail": ", ".join(r["description"] for r in pend[:4]) + " — gerçekleştiyse İşlemler'den onayla.",
                    "filter": {"pending": True}, "key": f"onay:{month}:{_fp(*sorted(r['uid'] for r in pend))}",
                    "target": _tx(month, "Onay bekleyen sabit kalemler", pending=True)})

    order = {"kritik": 0, "uyari": 1, "bilgi": 2, "iyi": 3}
    from app import prefs

    mods = prefs.modules()  # kapatılan özelliğin uyarıları gösterilmez
    from app import book

    mem = book.member()  # ortak defter üyesine kapalı sayfaya hedef verilmez
    hidden_pages = set(book.rules(mem["id"])["hidden_pages"]) if mem else set()
    # kapatılan özelliğin uyarıları gösterilmez; "soft_link": uyarı kendi başına anlamlı, yalnız bağlantı düşer
    kept = []
    for i in out:
        soft = i.pop("soft_link", False)
        if not mods.get(prefs.LINK_MODULE.get(i.get("link") or "", ""), True):
            if not soft:
                continue
            i.pop("link", None)
            i.pop("target", None)
        _target(i, month, mods, hidden_pages)
        kept.append(i)
    return sorted(kept, key=lambda i: order[i["level"]])


def _target(i: dict, month: str, mods: dict[str, bool], hidden_pages: set[str] = frozenset()) -> None:
    """Her uyarıya dokununca gidilecek yer (target): {"screen": <ekran>, ...parametreler}. Ekranlar platformdan
    bağımsızdır (mobil kendi yoluna çevirir): islemler (süzgeç: month, kind, category, merchant, uids, fx, pending,
    awaiting; month None = tüm aylar), odemeler (type, id), kumbara (id), borclar (person), planlama, taksitler,
    oneriler (sabit kalem önerileri), abonelikler, tasarruf, zekat, ekstreler, hesaplar, fiyatlar, transferler, istatistik.
    Açıkça verilmemişse süzgeçten (işlemler) ya da bağlantıdan türer; özelliği kapalı hedef düşer, süzgeç varsa ona döner.
    Anahtarı (key) olmayan uyarıya başlıktan kararlı bir anahtar verilir (kapatılabilsin)."""
    def ok(t: dict | None) -> bool:
        page = TARGET_MODULE.get(t["screen"], t["screen"]) if t else ""
        return bool(t) and mods.get(page, True) and page not in hidden_pages

    t = i.get("target")
    if not ok(t):
        t = None
    if not t and i.get("filter"):
        f = i["filter"]
        t = _tx(month, i["title"], kind=f.get("kind"), category=f.get("category"), fx=f.get("fx"),
                pending=f.get("pending"), awaiting=f.get("awaiting"))
    if not t and i.get("link") in LINK_TARGET:
        t = {"screen": LINK_TARGET[i["link"]]}
    if t and not ok(t):
        t = None
    if t:
        i["target"] = t
    else:
        i.pop("target", None)
    i.setdefault("key", f"x:{_fp(i['title'])}")


# ---------------------------------------------------------------- "Alırsam ne olur?" simülasyonu

TAX_ON_INTEREST = 0.30  # BSMV %15 + KKDF %15 (taksitli alışveriş / kredi kartı vade farkına)


def installment_schedule(amount: float, n: int, monthly_rate: float) -> list[dict]:
    """Eşit taksit. Vade farkı varsa üstüne BSMV+KKDF eklenir (efektif oran = oran × 1,30). Kuruş yuvarlama farkı son
    taksite yansır (bankalar gibi): vade farksız 500 TL / 3 taksit = 166,67 + 166,67 + 166,66; toplam tam 500, "vade
    farkı ₺0,01" görünmez (11.11 hata)."""
    r = monthly_rate * (1 + TAX_ON_INTEREST)
    pay = amount / n if r == 0 else amount * r / (1 - (1 + r) ** -n)
    total = amount if r == 0 else pay * n
    out, rem, paid = [], amount, 0.0
    for i in range(n):
        interest = rem * r
        principal = pay - interest
        rem -= principal
        p = _round(pay) if i < n - 1 else _round(total - paid)
        paid += p
        out.append({"no": i + 1, "payment": p, "principal": _round(principal), "cost": _round(interest)})
    return out


def simulate_purchase(amount: float, installments: int, monthly_rate: float = 0.0,
                      start_month: str | None = None, today: date | None = None) -> dict:
    today = today or date.today()
    start = start_month or current_period(today)
    sched = installment_schedule(amount, installments, monthly_rate)
    horizon = max(6, installments + 1)
    base = plan(horizon + 1, today=today)["months"]
    by_m = {m["month"]: m for m in base}
    months, cum_b, cum_a, extra_by_month = [], 0.0, 0.0, {}
    for i, sch in enumerate(sched):
        extra_by_month[add_months(start, i)] = sch["payment"]
    for m in base:
        add = extra_by_month.get(m["month"], 0.0)
        cum_b += m["net"]
        cum_a += m["net"] - add
        months.append({"month": m["month"], "income": m["income"], "payment": _round(add),
                       "net_before": m["net"], "net_after": _round(m["net"] - add),
                       "with_estimate_after": _round(m["net_with_estimate"] - add),
                       "cumulative_before": _round(cum_b), "cumulative_after": _round(cum_a)})
    total = sum(s["payment"] for s in sched)
    tight = [m for m in months if m["net_after"] < 0]
    est_tight = [m for m in months if m["net_after"] >= 0 and m["with_estimate_after"] < 0]
    return {
        "amount": amount, "installments": installments, "monthly_rate": monthly_rate,
        "monthly_payment": sched[0]["payment"], "total_cost": _round(total), "extra_cost": _round(total - amount),
        "schedule": [{**s, "month": add_months(start, i)} for i, s in enumerate(sched)],
        "months": [m for m in months if m["month"] in by_m],
        "negative_months": [m["month"] for m in tight],
        "tight_with_estimate": [m["month"] for m in est_tight],
        "single_payment_month": start,
    }


# ---------------------------------------------------------------- net varlık (hesaplar tamponu)

def net_worth(today: date | None = None) -> dict:
    """Bankada/nakitte ne var, kartlara ne borçlusun, alacak/borç → bugünkü net durum.

    Net durum alanları:
    - net_display (yetenek "net_display"; totals.net_display aynı): ekranda gösterilen Net durum. = nakit + yemek/hediye
      kartı + altın/döviz ("Ben") − kart ekstresi (kesilmiş, ödenmemiş) − kesilecek kart ekstresi (tahmini, card_estimated)
      + alacak − TL borç − ödenmemiş zekât. Yeni istemci bunu gösterir, alt metni "kesilecek kart ekstresi dahil".
      net_after_estimates ile aynı rakam (o eski adıyla da kalır).
    - net (ve totals.net): eski tanım, kesilecek ekstre DÜŞÜLMEZ. Eski istemciler bunu "Net durum" diye gösteriyor;
      anlamı değişmez (kırılmasın).
    Ödemelerden sonra (spendable; yetenekler "spendable_pending_cards", "spendable_all_due"): nakit − kumbara − bu dönemin
    (dönem sonuna kadar) KESİN ödemelerinin hepsi: kesilmiş ödenmemiş ekstre (card_debt) − kesilecek kart ekstrelerinin
    KESİN kısmı (pending_cards, _pending_cards) − kesilecek ekstre listesinde olmayan kartların bu dönemki bilinen taksit ve
    abonelikleri (pending_other) − son ödeme günü geçmiş kalana işleyecek faiz ve vergi tahmini (card_interest /
    card_late_interest) − bu dönem vadeli ödenmemiş faturalar (bills) − girilmemiş düzenli giderler (recurring) − TL borç −
    zekât borcu. Kalemlerin ayrıntısı _due_this_period. Kesin kısım "her zamanki harcama" (değişken) tahminini ve yeni
    gelirleri içermez; onlar Ay sonunda kalacak'ta (expected.forecast_net). net_display'deki card_estimated pending_cards'ın
    üst kümesidir (kesim tahmini = kesin kısım + kalan değişken pay), iki formül ayrı: çift düşüm yok.
    spendable_after_income: spendable + bu dönem beklenen gelirler (bilgi; spendable'ı değiştirmez).
    TEK UFUK (U1, lead 16.11; yetenek spendable_horizon): yukarıdaki kalemlerin hepsi vade ≤ spend_horizon (dönem sonu;
    dönemin bitmesine ≤1 gün kaldıysa sonraki dönem sonu) ise düşülür (gecikmiş ve vadesiz dahil). Ufuk sonrası, sonraki
    dönem sonuna kadar vadeliler spendable_later (düşülmez; sonraki dönemin düzenli ödemeleri yok). Ekstresi yüklenmemiş
    döngüye kart ödemesi geldiyse (U2, cycle_payments) o döngünün kesin kısmı ve net_display tahmini ödenen kadar azalır."""
    return _net_worth(today or date.today())


# Özet açılışında 3+ çağıran (Özet, Net durum, Kartlar, Yaklaşan, ay özeti): bir kez hesaplanır. Bugün verilse de
# verilmese de aynı kayıt. Altın/döviz toplamı ve zekât kipi defter dosyasının dışında: anahtarda (_outside).
@_memo(zakat=False, extra=_outside)
def _net_worth(today: date) -> dict:
    accounts = db.list_accounts()
    cash = sum(a["current"] for a in accounts if a["current"] is not None)
    statements = db.list_statements()
    cards, overdue = [], []
    # kart borcu: kart başına yalnız SON ekstrenin kalanı (db.card_debt_at ile aynı kural; Ödemeler toplamı da bu)
    for st in sorted(db.latest_card_statements(today.isoformat(), statements).values(), key=lambda x: x["period_end"]):
        left = db.statement_remaining(st, today.isoformat(), today.isoformat())
        if left:
            cards.append({"title": f"{st['bank']} {st['card_no']}", "amount": left, "due_date": st["due_date"],
                          "estimated": False, "statement_id": st["id"]})
    for p in payables(today):
        if p["type"] == "estimate":
            amt, paid = p["amount"], p.get("cycle_paid")
            if paid:  # ekstresi yüklenmemiş döngü ödendi: para hesaptan çıktı, tahmin ikinci kez düşülmez
                amt = 0.0 if paid["covered"] else _round(max(0.0, amt - paid["amount"]))
            if money.gt(amt, 0):
                cards.append({"title": p["title"], "amount": amt, "due_date": p["due_date"], "estimated": True})
        elif p.get("rolled_into"):  # gecikmiş eski ekstre: bilgi, toplamda yok (kalanı son ekstrede)
            overdue.append({"title": p["title"], "amount": _round(p["amount"] - (p["paid_amount"] or 0)),
                            "due_date": p["due_date"], "statement_id": p["id"], "rolled_into": p["rolled_into"]})
    card_debt = sum(c["amount"] for c in cards if not c["estimated"])
    card_est = sum(c["amount"] for c in cards if c["estimated"])
    # Ödemelerden sonra'nın TEK ufku (spend_horizon): vadesi ufka kadar olan (geçmiş ve vadesiz dahil) kalemler düşülür,
    # ufuktan sonraki dönemin sonuna kadar vadeli olanlar spendable_later'da (bilgi; düşülmez)
    hz = spend_horizon(today)
    l_end = hz["later_end"].isoformat()
    # düşülen son vade: ufuk; bir sonraki birincil maaş ufuktan sonraysa maaştan önce vadeli kesin ödemeler de (_deduct_end)
    d_end, pre_salary = _deduct_end(today, hz)
    h_end = d_end.isoformat()
    # MAAŞ GÜNÜ KURALI (yetenek ozet_sade): vadesi tam maaş günü olan kesin fatura / düzenli ödeme / TL borç maaştan
    # ödenir: düşülmez, spendable_later'a geçer. Kart ekstresi ve varlık ödemesi bu kuralın dışında (eskisi gibi düşülür)
    sal_day = salary_day_rule(today, pre_salary)
    later: list[dict] = []

    def in_h(due: str | None) -> bool:
        return not due or due <= h_end

    def to_later(title: str, amount: float, due: str | None, kind: str, any_date: bool = False, **extra) -> None:
        if due and (h_end < due or due == sal_day) and (any_date or due <= l_end) and money.gt(amount, 0):
            later.append({"title": title, "amount": _round(amount), "due_date": due, "type": kind, **extra})

    card_debt_now = 0.0
    for c in cards:
        if c["estimated"]:
            continue
        if in_h(c["due_date"]):
            card_debt_now += c["amount"]
        else:
            to_later(c["title"], c["amount"], c["due_date"], "card", statement_id=c.get("statement_id"))
    pending_all = _pending_cards(today)
    pending_items = [x for x in pending_all if in_h(x["due_date"])]
    for x in pending_all:
        if not in_h(x["due_date"]):
            to_later(x["title"], x["amount"], x["due_date"], "card_estimate", account=x["account"])
    pending_cards = sum(x["amount"] for x in pending_items)
    open_try = [d for d in db.list_debts(open_only=True, today=today) if d["asset"] == "TRY"]
    receivable = sum(d["remaining"] for d in open_try if d["direction"] == "alacak")
    payable = sum(d["remaining"] for d in open_try if d["direction"] == "borc")
    stale = [a["name"] for a in accounts if a["as_of"] and a["source"] == "dokum" and (today - date.fromisoformat(a["as_of"])).days > 35]
    # hesabı belli olmayan kart ekstresi ödemeleri: kart borcu kapandı ama para hiçbir hesaptan düşmedi (db docstring)
    unknown_items = db.unknown_statement_payments(today.isoformat(), statements, accounts)
    # yalnız hiçbir bakiyeye yansımamış olanlar düşülür (deducted); ötekiler yalnız uyarı
    unknown = _round(sum(x["amount"] for x in unknown_items if x["deducted"]))
    alerts = account_alerts(accounts, today)
    for a in accounts:
        a["alert"] = alerts.get(a["id"])
    accounts = [a for a in accounts if a["as_of"]]  # bakiyesi bilinmeyenler unknown_banks'ta
    wallets = [{"id": w["id"], "name": w["name"], "card_type": w["card_type"], "balance": w["current"]} for w in db.list_wallets()]
    # ekstresi olan her kredi kartı (hepsi ödenmiş olsa da): son ekstre + sonraki tahmini
    latest = db.latest_card_statements(today.isoformat(), statements, include_excel=True)
    est = {p["title"]: p for p in payables(today) if p["type"] == "estimate"}
    credit_cards = []
    for card_no, st in sorted(latest.items(), key=lambda kv: kv[1]["period_end"], reverse=True):
        title = f"{st['bank']} {card_no}"
        unpaid = 0.0 if st.get("source") == "excel" else db.statement_remaining(st, today.isoformat(), today.isoformat())
        nxt = est.get(title)
        credit_cards.append({"title": title, "bank": st["bank"], "card_no": card_no, "last_period_end": st["period_end"],
                             "last_total": st["total_debt"], "last_due": st["due_date"], "paid_at": st["paid_at"],
                             "unpaid": unpaid, "next_estimate": nxt["amount"] if nxt else None,
                             "next_due": nxt["due_date"] if nxt else None, "cycle": nxt.get("cycle") if nxt else None,
                             "next_paid": nxt.get("cycle_paid") if nxt else None})
    # dökümü daha önce yüklenmiş ama bakiyesi bilinmeyen bankalar (tampon özelliğinden önceki yüklemeler)
    from app.bank_import import short_bank

    have = {a["name"] for a in accounts if a["as_of"]}
    from app import book

    # ortak defter üyesi: gizli hesabın adı "bakiyesi bilinmeyen banka" olarak da görünmez (O7)
    seen_banks = sorted(({short_bank(b) for b in db.imported_bank_names()} | {a["name"] for a in accounts if not a["as_of"]})
                        - have - {"Banka hesabı"} - book.hidden_account_names())
    in_wallets = sum(w["balance"] for w in wallets)
    from app import zakat

    hold = zakat.holdings()  # altın/döviz: sadece "Ben"inkiler net duruma girer
    from app import prefs

    zakat_due = zakat.self_due() if prefs.enabled("zekat") else 0.0  # ödenmemiş geçmiş yıl zekâtı: borç
    jars = db.jar_reserved(today)
    for a in accounts:
        a["reserved"] = jars["by_account"].get(a["id"], 0.0)
    # harcanabilir TL: bankadaki/nakit para − ödenecek kart ekstresi − TL borçlar − kumbaraya ayrılan − zekât borcu.
    # altın/döviz (varlık, hemen harcanmaz), alacak (henüz elde değil) ve yemek/hediye kartı (sadece o işte harcanır)
    # dahil değil; net durumda hepsi var.
    # borca bağlı kumbara (debt_jar): kumbaradaki para o borcun kalanından düşülmüş sayılır; borç için
    # max(kalan − kumbara, 0) + kumbara düşülür (kalan ve kumbara ikisi birden değil)
    rem_by = {d["id"]: d["remaining"] for d in open_try if d["direction"] == "borc"}
    in_jar = _round(sum(min(max(0.0, b), max(0.0, rem_by[i])) for i, b in jars.get("by_debt", {}).items() if i in rem_by))
    # TL borç ufukla: vadesi ufka kadar (vadesiz, gecikmiş dahil) olan kısım düşülür; ödeme planlı borçta ufka kadar vadesi
    # gelen taksitler. Kumbaranın karşıladığı kısım önce düşer (kumbara zaten "reserved"da: iki kez sayılmaz)
    payable_sp = 0.0
    for d in open_try:
        if d["direction"] != "borc" or not money.gt(d["remaining"], 0):
            continue
        now, nxt, nxt_due = _debt_due_split(d, h_end, l_end, sal_day)
        covered = min(max(0.0, jars.get("by_debt", {}).get(d["id"], 0.0)), d["remaining"])
        c_now = min(covered, now)
        payable_sp += now - c_now
        # TL borç: vadesi ne kadar ileride olursa olsun (bilinen tüm borçlar; lead 16.11), kumbaranın karşılamadığı kısım.
        # steps: ödeme planlı borcun ufuktan sonraki ödenmemiş taksitleri [(vade, tutar)]; Ay sonunda kalacak (funded)
        # yalnız until'e kadar vadesi gelen TAKSİTLERİ düşer, kalanın tamamını değil (S9)
        to_later(d["person"], nxt - min(covered - c_now, nxt), nxt_due, "borc", any_date=True, debt_id=d["id"],
                 **({"steps": st} if (st := _debt_steps_after(d, h_end, sal_day)) else {}))
    due = _due_this_period(today, pending_all, {**hz, "end": d_end, "salary_day": sal_day})
    for b in due.pop("_later_bills"):
        to_later(b["title"], b["amount"], b["date"], "bill", bill_id=b["id"])
    for r in due.pop("_later_recurring"):  # yalnız maaş günü vadeli düzenli ödeme (sonraki dönemin öbürleri yok)
        to_later(r["title"], r["amount"], r["date"], "recurring", recurring_id=r["recurring_id"])
    extra = sum(due[k]["amount"] for k in DUE_KEYS)
    spendable = cash - unknown - card_debt_now - pending_cards - payable_sp - jars["total"] - zakat_due - extra
    # eski satırlar (cash … zakat_due) her zaman, sırası aynı; yeni satırlar (DUE_KEYS, unknown_payments) yalnız sıfırdan büyükse
    rows = [("cash", "Bankadaki ve nakit para", cash, "+"),
            ("unknown_payments", "Hesabı belli olmayan ödeme", unknown, "−"),
            ("card_debt", "Ödenecek kart ekstresi", card_debt_now, "−"),
            ("pending_cards", "Kesilecek kart ekstreleri (harcadıkların)", pending_cards, "−")]
    rows += [(k, DUE_LABELS[k], due[k]["amount"], "−") for k in ("pending_other", "card_interest", "card_late_interest")]
    rows += [("payable", "TL borçların" + (" (kumbarada ayrılan kısmı hariç)" if in_jar else ""), payable_sp, "−")]
    rows += [(k, DUE_LABELS[k], due[k]["amount"], "−") for k in ("bills", "recurring", "assets")]
    rows += [("reserved", "Kumbaraya ayrılan", jars["total"], "−"), ("zakat_due", "Ödenmemiş zekât", zakat_due, "−")]
    spendable_parts = [{"key": k, "label": lbl, "amount": _round(v), "sign": sg} for k, lbl, v, sg in rows
                       if (k not in DUE_KEYS and k != "unknown_payments") or money.gt(v, 0)]
    card_items = [{"title": c["title"], "amount": c["amount"], "date": c["due_date"],
                   "overdue": workdays.past_due(c["due_date"], today)}
                  for c in cards if not c["estimated"] and in_h(c["due_date"])]
    later.sort(key=lambda x: (x["due_date"], x["title"]))
    # "Kartları bugün kapatsaydın" (yetenek upcoming_v2): Harcanabilir − kartlarda biriken. Biriken = Harcanabilir'den
    # DÜŞÜLMEYEN kart kalemleri (vadesi düşülen son günden sonra): kesilmiş ekstre kalanı ve kesilecek ekstrenin kesin
    # kısmı (so_far; sonraki döngü dahil). Düşülenler zaten spendable'da: iki kez sayılmaz
    acc_items = [{"title": c["title"], "account": None, "amount": _round(c["amount"]), "due_date": c["due_date"],
                  "state": "kesildi"} for c in cards if not c["estimated"] and not in_h(c["due_date"])
                 and money.gt(c["amount"], 0)]
    acc_items += [{"title": x["title"], "account": x["account"], "amount": _round(x["amount"]), "due_date": x["due_date"],
                   "state": "yeni_donem" if x.get("next_cycle") else "bekleniyor"}
                  for x in pending_all if not in_h(x["due_date"]) and money.gt(x["amount"], 0)]
    acc_items.sort(key=lambda x: (x["due_date"] or "", x["title"]))
    cards_acc = _round(sum(x["amount"] for x in acc_items))
    spendable_later = {"total": _round(sum(x["amount"] for x in later)), "items": later,
                       "from": h_end, "until": l_end}
    # ekranda gösterilen Net durum: kesilecek kart ekstresi (tahmini) de düşülür (docstring)
    # hesabı belirsiz ödeme (unknown): cash'ten değil (hesap bakiyeleri gerçek kalır), serbest / Harcanabilir / net'ten düşülür
    net_disp = _round(cash - unknown + in_wallets + hold["self_total"] - card_debt - card_est + receivable - payable - zakat_due)
    net_old = _round(cash - unknown + in_wallets + hold["self_total"] - card_debt + receivable - payable - zakat_due)
    return {"reserved": jars["total"], "free": _round(cash - unknown - jars["total"]), "spendable": _round(spendable), "accounts": accounts, "cash": _round(cash), "cards": cards, "card_debt": _round(card_debt),
            "card_estimated": _round(card_est), "receivable": _round(receivable), "payable": _round(payable),
            "wallets": wallets, "in_wallets": _round(in_wallets), "credit_cards": credit_cards, "unknown_banks": seen_banks,
            "holdings": hold["self_total"], "family_holdings": hold["family_total"], "zakat_due": zakat_due,
            "net": net_old,
            "net_after_estimates": net_disp,
            # yetenek statement_pay_account: hesabı belli olmayan kart ekstresi ödemeleri (toplam ve kalemler
            # [{statement_id, title, bank, card_no, amount, paid_at}]); free/spendable/net bundan düşülmüş
            "unknown_payments": unknown, "unknown_payments_items": unknown_items,
            # yetenek account_alerts: hesap uyarıları [{account_id, name, kind eksi|guncel_degil, text, ...}]
            "account_alerts": list(alerts.values()),
            "net_display": net_disp,
            "card_overdue": overdue,  # ödenmemiş eski ekstreler (kalanı son ekstrede; toplamlara girmez)
            "totals": {"card_debt": _round(card_debt), "card_estimated": _round(card_est),
                       "pending_cards": _round(pending_cards),
                       "card_overdue": _round(sum(o["amount"] for o in overdue)), "cash": _round(cash),
                       "spendable": _round(spendable), "net": net_old, "unknown_payments": unknown,
                       "net_display": net_disp},
            "spendable_parts": spendable_parts,  # formülün kalemleri (sign '+'/'−'); istemci yalnız gösterir
            # kesilecek kart ekstrelerinin kesin kısmı (kart başına; Harcanabilir'den düşülen) ve maaş gelince ne olur
            "pending_cards": _round(pending_cards), "pending_cards_items": pending_items,
            # yetenek spendable_all_due: kesilmiş ekstre kart başına (overdue: son ödeme günü geçti) ve yeni satırların
            # dökümü [{title, amount, date, …}] (satır yoksa boş liste)
            "card_debt_items": card_items,
            **{f"{k}_items": due[k]["items"] for k in DUE_KEYS},
            "spendable_after_income": (sai := _spendable_after_income(spendable, today, hz["periods"])),
            # yetenek forecast_balance: bakiye tabanlı "Ay sonunda kalacak" (aynı ufuk)
            "forecast_balance": _forecast_balance(_round(cash - unknown - jars["total"]), spendable, sai, hz, today,
                                                  spendable_later["items"]),
            # yetenek spendable_horizon: ufuk (bu tarihe kadar vadeli olanlar düşüldü) ve ufuktan sonra, bir sonraki dönem
            # sonuna kadar vadeli kesin ödemeler ("Maaştan sonra ödenecek"; spendable'dan DÜŞÜLMEZ)
            "spendable_horizon": hz["end"].isoformat(), "spendable_later": spendable_later,
            # maaştan önce vadeli kesin ödemeler de düşüldüyse son vadeleri (ufuktan sonra; yoksa None) ve maaş günü
            "spendable_pre_salary": ({"until": h_end, "salary_date": pre_salary.isoformat()}
                                     if d_end != hz["end"] and pre_salary else None),
            "cards_accumulated": {"total": cards_acc, "items": acc_items},
            "cards_close_today": _round(spendable - cards_acc),
            "spendable_explain": SPENDABLE_EXPLAIN + (SPENDABLE_JAR_NOTE if in_jar else ""),
            "stale": stale}


ACCOUNT_STALE_DAYS = 14  # banka hesabının bakiyesi bu kadar günden eskiyse uyarı (döküm yükle / bakiyeyi düzelt)


def account_alerts(accounts: list[dict], today: date | None = None) -> dict[int, dict]:
    """Sessiz kalmaması gereken hesaplar (yetenek account_alerts): bakiyesi eksi olan banka/nakit hesabı (kind "eksi")
    ya da bakiyesi ACCOUNT_STALE_DAYS+ gündür güncellenmemiş banka hesabı (çapadan beri döküm yok: "guncel_degil").
    Hesap id → {account_id, name, kind, text, balance, as_of, days}. İkisi birden: eksi öne çıkar (metin ikisini söyler)."""
    today = today or date.today()
    out = {}
    for a in accounts:
        if not a.get("as_of") or (a.get("kind") or "banka") not in ("banka", "nakit"):
            continue
        days = (today - date.fromisoformat(a["as_of"][:10])).days
        cur = a.get("current")
        neg = cur is not None and money.lt(cur, 0)
        old = (a.get("kind") or "banka") == "banka" and days >= ACCOUNT_STALE_DAYS
        if not (neg or old):
            continue
        if neg:
            text = (f"{a['name']} hesabının bakiyesi eksi ({_tl(cur)})" + (f", {days} gündür güncel değil" if old else "")
                    + " — döküm yükle ya da bakiyeyi düzelt")
        else:
            text = f"{a['name']} hesabının bakiyesi {days} gündür güncel değil — döküm yükle ya da bakiyeyi düzelt"
        out[a["id"]] = {"account_id": a["id"], "name": a["name"], "kind": "eksi" if neg else "guncel_degil",
                        "negative": neg, "stale": old, "text": text, "balance": cur, "as_of": a["as_of"][:10], "days": days}
    return out


def _pending_cards(today: date) -> list[dict]:
    """Kesilecek kart ekstrelerinin KESİN kısmı, kart başına (Harcanabilir'den düşülür; yetenek spendable_pending_cards).

    Kaynak, net durumdaki card_estimated ile aynı kalemler: payables "estimate" (= plan dues, kesimi ve son ödemesi
    önümüzdeki 45 gün içinde, son ödemesi geçmemiş açık dönem) → open_cycles. Kesin kısım = open_cycles "so_far":
    - son ekstreden bilinen, sıradaki döneme düşen taksitler (installments.expected / Planlama "taksit" ile aynı kural),
    - son ekstredeki abonelikler (pending_subscriptions kuralı; iptal / "abonelik değil" hariç),
    - kartla girilmiş, ekstreyle eşleşmemiş harcamalar (awaiting_statement; son kesimden beri ya da provizyonda devreden;
      bugünden ileri tarihli, atlanan, eşleşmiş hariç; taksitliyse bu ekstreye düşen ilk taksit).
    Değişken "her zamanki harcama" tahmini (variable_at_cut − spent) dahil DEĞİL. Kesilmiş ekstredeki satır (kart_debt
    içinde) ve ekstreyle eşleşmiş elle kayıt burada yok: çift sayım olmaz. Kesim tahmininden (at_cut) büyük olamaz."""
    out = []
    for p in payables(today):
        cyc = p.get("cycle") if p["type"] == "estimate" else None
        if not cyc:
            continue
        amt = _round(min(max(0.0, cyc.get("so_far") or 0.0), max(0.0, p["amount"] or 0.0)))
        paid = p.get("cycle_paid")
        if paid:  # ekstresi yüklenmemiş döngüye kart ödemesi geldi: ödendiyse düşülmez, eksikse kalan
            amt = 0.0 if paid["covered"] else _round(max(0.0, amt - paid["amount"]))
        if not money.gt(amt, 0):
            continue
        out.append({"title": p["title"], "account": cyc["account"], "amount": amt, "installments": cyc["installments"],
                    "subscriptions": cyc["subscriptions"], "spent": cyc["spent"], "cut": cyc["cut"], "due_date": p["due_date"],
                    **({"paid_amount": paid["amount"]} if paid else {})})
    return out + _after_cut_items(today, out)


def _after_cut_items(today: date, seen: list[dict]) -> list[dict]:
    """Kesimi geçmiş, ekstresi yüklenmemiş döngüden SONRA kartla girilen harcamalar (S4): kapanmış döngünün son ödemesine
    değil SONRAKİ döngünün son ödemesine (after_cut_due) yazılır; kart başına bir kalem (installments/subscriptions 0;
    next_cycle: true). Vadesi ufka kadarsa Harcanabilir'den, sonraysa spendable_later / Ay sonunda kalacak'tan düşer."""
    out = []
    for c in open_cycles(today).values():
        if not money.gt(c.get("after_cut") or 0, 0) or not c.get("after_cut_due"):
            continue
        title = next((x["title"] for x in seen if x["account"] == c["account"]), f"{c['bank']} {c['account']}")
        out.append({"title": title, "account": c["account"], "amount": c["after_cut"], "installments": 0.0,
                    "subscriptions": 0.0, "spent": c["after_cut"], "cut": c["after_cut_cut"],
                    "due_date": c["after_cut_due"], "next_cycle": True})
    return out


def spend_horizon(today: date) -> dict:
    """Ödemelerden sonra'nın (spendable) TEK ufku (lead 16.11): içinde bulunulan dönemin son günü. Dönemin sonuna en çok
    1 gün kaldıysa (son gün ya da bir önceki gün; maaş genelde dönüm gününden hemen önce yatar, ertesi dönemin ödemeleri
    artık bu paradan çıkar) ya da en çok SALARY_HORIZON_DAYS gün kaldı ve bu dönemin maaşı YATTIYSA (salary_arrived;
    kullanıcı kararı 16.11: maaş girince sonraki dönemin kartları ana sayıya geçer) bir sonraki dönemin son günü. Kesilmiş ekstre kalanı, kesilecek ekstrenin kesin kısmı, TL borç,
    fatura, düzenli ödeme, kart dışı taksit/abonelik: vadesi ufka kadar olan (geçmiş ve vadesiz dahil) düşülür.
    Dönüş: {end, periods (ufkun kapsadığı dönemler, cur ilk), later_end (spendable_later'ın sonu: ufuktan sonraki dönemin
    son günü)}."""
    cur = current_period(today)
    end = period_bounds(cur)[1]
    periods = [cur]
    left = (end - today).days
    if left <= 1 or (left <= SALARY_HORIZON_DAYS and salary_arrived(_horizon_salary_period(cur), today)):
        periods.append(add_months(cur, 1))
        end = period_bounds(periods[-1])[1]
    return {"end": end, "periods": periods, "later_end": period_bounds(add_months(periods[-1], 1))[1]}


SALARY_HORIZON_DAYS = 7  # dönem sonuna bu kadar gün kala bu dönemin maaşı yattıysa ufuk sonraki dönem sonuna geçer


def _horizon_salary_period(cur: str) -> str:
    """Ufku kaydıran maaşın dönemi: birincil maaş sonraki dönemi fonluyorsa (db.salary_lead; ay dönümü 17, maaş 15 →
    15 Kas maaşı Kasım dönemi 17 Kas – 16 Ara'nın) bu dönemin sonunda yatan SONRAKİ dönemin maaşı; değilse bu dönemin
    maaşı (dönemin içinde yatar). Para hesaba aynı günde girer: ufuk eskisi gibi maaş yatınca kayar."""
    nxt = add_months(cur, 1)
    main = primary_salary(nxt, db.list_recurring())
    return nxt if main and db.salary_lead(main, nxt) else cur


def salary_arrived(period: str, today: date) -> bool:
    """Bu dönemin BİRİNCİL maaşı yattı mı (primary_salary: beklenen tutarı en büyük maaş kalemi; iki maaşta ikincinin
    yatması ufku kaydırmaz). salary_realized'ın o kaleme saydığı kayıt bugüne kadar tarihliyse True (kaleme bağlı ya da
    maaş metni/kategorisi; bayram öncesi erken yatan da dönemine bağlanır). Maaş kalemi yoksa False (ufuk eski kural)."""
    rec = db.list_recurring()
    ov = db.recurring_overrides()
    main = primary_salary(period, rec, ov)
    if not main:
        return False
    e = salary_realized(period, rec, _salary_decision_entries(period, None), ov).get(main["id"])
    return bool(e) and str(e["entry_date"])[:10] <= today.isoformat()


PRE_SALARY_MARGIN_BDAYS = 1  # maaştan önce vadeli ödeme: maaş bu kadar iş günü gecikebilir (güvenlik payı)


def next_salary_date(today: date) -> date | None:
    """Bir sonraki beklenen BİRİNCİL maaşın günü (yatmamış ilk oluşum): önceki dönemin tolerans içinde hâlâ beklenen
    maaşı, bu dönemin ya da sonraki iki dönemin maaşı. Günü geçmiş ama hâlâ beklenen maaş için bugün. Maaş kalemi
    yoksa ya da bulunamazsa None."""
    rec = db.list_recurring()
    ov = db.recurring_overrides()
    cur = current_period(today)
    for per in (add_months(cur, k) for k in (-1, 0, 1, 2)):
        main = primary_salary(per, rec, ov)
        if not main or main["id"] in salary_realized(per, rec, _salary_decision_entries(per, None), ov):
            continue
        d = date.fromisoformat(db.recurring_due(main, per))
        if d < today:
            if not salary_awaited(d.isoformat(), today):  # çok gecikti: tahmini gerçek gelir sayılır, beklenmez
                continue
            d = today
        return d
    return None


def salary_day_rule(today: date, sal: date | None) -> str | None:
    """Maaş günü kuralının (yetenek ozet_sade) geçerli olduğu gün: sıradaki maaşın BEKLENEN günü (sal =
    next_salary_date). Günü geçmiş, hâlâ beklenen maaş "bugün" sayılırken (gecikmiş maaş) kural YOK: maaş ne zaman
    yatacağı belli değilken bugün vadeli ödeme eldeki paradan çıkar, düşülmeye devam eder. Kural yoksa None."""
    if not sal:
        return None
    if sal == today:  # bugün: gerçekten bugün mü bekleniyor, yoksa gecikmiş maaş mı bugüne çekildi
        rec, ov = db.list_recurring(), db.recurring_overrides()
        cur = current_period(today)
        nominal = {db.recurring_due(m, per) for per in (add_months(cur, k) for k in (-1, 0, 1, 2))
                   if (m := primary_salary(per, rec, ov))}
        if today.isoformat() not in nominal:
            return None
    return sal.isoformat()


def _deduct_end(today: date, hz: dict) -> tuple[date, date | None]:
    """Ödemelerden sonra'dan DÜŞÜLEN ödemelerin son vadesi: ufkun sonu; ama bir sonraki birincil maaş ufuktan sonraysa ve
    arada vadesi gelen kesin ödeme varsa (kart ekstresi, kesilecek ekstrenin kesin kısmı, fatura, borç taksidi) o para
    maaşı beklemeden ELDEKİ paradan çıkar: maaş günü + PRE_SALARY_MARGIN_BDAYS iş gününden ÖNCE vadeli olanlar da
    düşülür (P0 H5; eskiden "Maaştan sonra ödenecek"te kalıp ana sayıyı iyimser gösteriyordu). Sonraki dönemin düzenli
    ödemeleri (kira…) bu yamada yok: dönem modeli (faz) işi. Dönüş: (son vade, maaş günü ya da None).
    İstisna (maaş günü kuralı, yetenek ozet_sade; net_worth uygular): vadesi TAM maaş günü olan fatura, düzenli ödeme
    ve TL borç maaştan ödenir sayılır, düşülmez; kart ekstresi için kural değişmedi (maaş gecikebilir payı sürer)."""
    end = hz["end"]
    sal = next_salary_date(today)
    if not sal:
        return end, None
    cutoff = workdays.add_business_days(sal, PRE_SALARY_MARGIN_BDAYS) - timedelta(days=1)
    return (cutoff, sal) if cutoff > end else (end, sal)


def _debt_due_split(d: dict, h_end: str, l_end: str, sal_day: str | None = None) -> tuple[float, float, str | None]:
    """TL borcun kalanı ufka göre: (ufka kadar vadeli, ufuk sonrası l_end'e kadar vadeli, o kısmın vadesi).
    Vadesiz ya da vadesi geçmiş/ufuk içinde: tamamı şimdi. Ödeme planlı borç: ufka kadar vadesi gelen taksitlerden
    ödenmemiş kısım şimdi, kalan taksitlerin hepsi sonra (vadesi: ufuktan sonraki ilk taksit). l_end kullanılmaz:
    borçta spendable_later bilinen tüm borcu gösterir (lead 16.11). sal_day (maaş günü kuralı, yetenek ozet_sade):
    vadesi tam o gün olan borç / taksit ufuk içinde olsa da "sonra" sayılır (maaştan ödenir)."""
    from app import debt_schedule

    rem = max(0.0, d["remaining"] or 0.0)
    if debt_schedule.is_scheduled(d) and not d.get("settled_at"):
        rows = debt_schedule.installments(d)
        paid = debt_schedule.plan_paid(d)
        thru_h = sum(r["amount"] for r in rows if r["date"] <= h_end and r["date"] != sal_day)
        now = min(rem, max(0.0, thru_h - paid))
        nxt = max(0.0, rem - now)
        nd = next((r["date"] for r in rows if h_end < r["date"] or r["date"] == sal_day), None)
        return _round(now), _round(nxt), nd
    due = d.get("due_date")
    if not due or (due <= h_end and due != sal_day):
        return _round(rem), 0.0, None
    return 0.0, _round(rem), due


def _debt_steps_after(d: dict, h_end: str, sal_day: str | None = None) -> list[dict]:
    """Ödeme planlı borcun ufuktan (h_end) SONRA vadesi gelen, henüz ödenmemiş taksitleri [{date, amount}] (tarih
    sırasıyla). Plana sayılan ödeme önce ufka kadar vadeli taksitleri, artanı sıradaki taksitleri kapatır (erken
    ödenen taksit iki kez düşülmez). Planlı değilse (ya da kapanmışsa) boş: tek vadeli borç tek kalemdir. sal_day: maaş
    günü vadeli taksit ufuk içinde olsa da "sonra"dadır (_debt_due_split ile aynı kural)."""
    from app import debt_schedule

    if not debt_schedule.is_scheduled(d) or d.get("settled_at"):
        return []
    rows = debt_schedule.installments(d)

    def now(r: dict) -> bool:
        return r["date"] <= h_end and r["date"] != sal_day

    ahead = max(0.0, debt_schedule.plan_paid(d) - sum(r["amount"] for r in rows if now(r)))
    out = []
    for r in rows:
        if now(r):
            continue
        take = min(ahead, r["amount"])
        ahead -= take
        if money.gt(r["amount"] - take, 0):
            out.append({"date": r["date"], "amount": _round(r["amount"] - take)})
    return out


DUE_KEYS = ("pending_other", "card_interest", "card_late_interest", "bills", "recurring", "assets")
DUE_LABELS = {"pending_other": "Bekleyen taksit ve abonelikler (kart dışı)",
              "card_interest": "Tahmini faiz ve vergi (devreden kalana)",
              "card_late_interest": "Tahmini gecikme faizi ve vergi",
              "bills": "Ödenmemiş faturalar", "recurring": "Düzenli ödemeler (kira, aidat…)",
              "assets": "Varlık ödemeleri (vergi, sigorta…)"}


def _due_this_period(today: date, pending_items: list[dict], hz: dict | None = None) -> dict[str, dict]:
    """Ödemelerden sonra'nın (spendable) yeni kalemleri (yetenek spendable_all_due): {key: {amount, items}}.

    Kaynak Ay sonunda kalacak ile aynı (plan → içinde bulunulan dönemin satırları; expected.parts), böylece bir kalem
    iki ekranda farklı sayılmaz:
    - bills: dönem içinde vadesi gelen ödenmemiş faturalar (plan "fatura" = parts.pending_bills; ödenen fatura zaten
      bakiyeden/karttan düşmüştür, sonraki dönemin faturası düşülmez) + vadesi önceki dönemde geçmiş, hâlâ ödenmemiş
      faturalar (hâlâ borç; lead 15.11). Bu ikinciler Ay sonunda kalacak'ta YOK (plan yalnız o dönemin faturası): iki rakam
      arasındaki bilinçli fark. items[].overdue: son ödeme günü geçti. Düzenli ödemede geçmiş dönem düşülmez (tahmin).
    - recurring: bu dönemin girilmemiş düzenli giderleri (pending_recurring = summary.pending.expense =
      parts.pending_recurring_expense). Girilince (bankadan ya da kartla) bekleyen olmaktan çıkar: bir kez sayılır.
    - pending_other: plan'ın bu dönemki taksit/abonelik satırlarından, kesilecek kart ekstreleri (pending_cards) içinde
      kartı OLMAYANLAR (ör. son ödeme günü geçmiş, sonraki ekstresi yüklenmemiş kart). pending_cards'taki kartın taksit
      ve abonelikleri orada sayılır: ÇİFT SAYIM YOK.
    - card_interest / card_late_interest: kartın son ekstresinin son ödeme günü geçti ve kalan var: kalana bu ay
      işleyecek faiz ve vergi tahmini (debt_plan.card_interest "after_due"; Kartlar ekranının faiz satırıyla aynı hesap,
      oran ekstreden, yoksa genel oran). En az asgari ödenmişse "devreden kalana", hiç ödenmemiş ya da asgarinin altında
      ödenmişse "gecikme". Son ödeme günü gelmemişse yok (kalanın tamamı zaten card_debt'te düşülüyor). Sonraki ekstre
      gelince o kartın son ekstresi odur (eskisi rolled_into): kalan ve faiz yeni ekstrenin toplamında, bir kez. Ortak
      defterde faiz gizliyse tutar yok → satır yok.
    Yeni gelir ve değişken "her zamanki harcama" tahmini dahil değil (Ay sonunda kalacak'ta).
    Ufuk (hz = spend_horizon; verilmezse bugünden): "bu dönem" = ufkun kapsadığı dönemler (dönemin son günü ya da bir
    önceki günü ise bir sonraki dönem de), faturada vade ≤ ufuk. Ufuk sonrası, sonraki dönem sonuna kadar vadeli ödenmemiş
    faturalar "_later_bills"te (çağıran spendable_later'a taşır). Sonraki dönemin düzenli ödemeleri/taksitleri ufukta
    değilse hiçbir yerde yok (o dönem başlayınca bekleyen olur).
    Maaş günü kuralı (hz["salary_day"]; yetenek ozet_sade): vadesi tam o gün olan fatura ve düzenli ödeme maaştan
    ödenir: bills / recurring'e girmez, "_later_bills" / "_later_recurring"e geçer."""
    out = {k: {"amount": 0.0, "items": []} for k in DUE_KEYS}
    hz = hz or spend_horizon(today)
    h_end, l_end = hz["end"].isoformat(), hz["later_end"].isoformat()
    sal_day = hz.get("salary_day")  # maaş günü kuralı (net_worth verir): o gün vadeli fatura / düzenli ödeme düşülmez
    later_bills: list[dict] = []
    later_recurring: list[dict] = []

    def add(key: str, item: dict) -> None:
        out[key]["items"].append(item)
        out[key]["amount"] = _round(out[key]["amount"] + item["amount"])

    for b in db.list_bills():  # vade ≤ ufuk: plan'ın "fatura" satırı ile aynı kural; önceki dönemden kalan ödenmemiş de (gecikti)
        if b["paid_at"] is None and b["due_date"] and money.gt(b["amount"] or 0, 0):
            item = {"title": b["provider"], "amount": _round(b["amount"]), "date": b["due_date"], "id": b["id"],
                    "overdue": workdays.past_due(b["due_date"], today)}
            if b["due_date"] <= h_end and b["due_date"] != sal_day:
                add("bills", item)
            elif b["due_date"] <= l_end:
                later_bills.append(item)
    from app import assets as _assets

    for a in _assets.plan_dues(today):  # Varlıklarım: bekleyen, tutarlı vade ≤ ufuk (gecikmiş dahil); plan "varlik" ile aynı
        if a["amount"] is not None and money.gt(a["amount"], 0) and a["due_date"] <= h_end:
            add("assets", {"title": a["title"], "amount": _round(a["amount"]), "date": a["due_date"], "due_id": a["id"],
                           "overdue": workdays.past_due(a["due_date"], today)})
    recurring, rows = db.list_recurring(), plan(len(hz["periods"]), today=today)["months"]
    # önceki dönemin girilmemiş düzenli gideri vadesinden TRANSFER_LATE_DAYS gün sonrasına kadar hâlâ ödenecek (gecikti;
    # ör. 16'sı Cumartesi vadeli kira Pazartesi ödenir, dönem 17'sinde başladı; lead 16.11 kayma B). Daha eskisi düşülmez
    late_from = (today - timedelta(days=db.TRANSFER_LATE_DAYS)).isoformat()
    prev = add_months(hz["periods"][0], -1)
    for per in [prev, *hz["periods"]]:
        for r in pending_recurring(per, recurring, db.list_entries(per), today):
            if per == prev and not (late_from <= r["date"] <= today.isoformat()):
                continue
            if r.get("pending") and r["kind"] == EXPENSE and money.gt(r["amount"] or 0, 0):
                item = {"title": r["description"], "amount": _round(r["amount"]), "date": r["date"],
                        "recurring_id": r["recurring_id"], **({"overdue": True} if per == prev else {})}
                if sal_day and r["date"] == sal_day:
                    later_recurring.append(item)
                else:
                    add("recurring", item)
    covered = {x["account"] for x in pending_items}
    covered |= {p["cycle"]["account"] for p in payables(today) if p["type"] == "estimate" and p.get("cycle")}
    for row in (m for m in rows if m["month"] in hz["periods"]):
        for ln in row.get("lines", []):
            if ln["type"] in ("taksit", "abonelik") and ln["kind"] == EXPENSE and ln.get("account") not in covered \
                    and money.gt(ln["amount"] or 0, 0):
                add("pending_other", {"title": ln["description"], "amount": _round(ln["amount"]), "date": None,
                                      "account": ln.get("account"), "type": ln["type"]})
    interest = None
    for st in db.latest_card_statements(today.isoformat()).values():
        left = db.statement_remaining(st, today.isoformat(), today.isoformat())
        if not left or not workdays.past_due(st["due_date"], today):
            continue
        interest = interest or _card_interest_fn(today)
        ci = interest(st["card_no"], left, st)
        if not ci or ci.get("state") != "after_due" or not money.gt(ci.get("amount") or 0, 0):
            continue
        paid = (st["paid_amount"] or 0.0) if st["paid_at"] else 0.0
        late = not money.gt(paid, 0) or (st["min_payment"] is not None and money.gt(st["min_payment"], paid))
        add("card_late_interest" if late else "card_interest",
            {"title": f"{st['bank']} {st['card_no']}", "amount": _round(ci["amount"]), "date": st["due_date"],
             "remaining": _round(left), "statement_id": st["id"]})
    out["_later_bills"] = later_bills
    out["_later_recurring"] = later_recurring
    return out


CASH_VARIABLE_LOOKBACK = 6  # kart dışı değişken gider tahmini: son kaç TAMAMLANMIŞ dönem (kategori başına medyan)
CASH_MIN_PERIODS = 3        # bu kadar dönemden az veri varsa olan dönemlerle (kategori medyanı = dönem ortalaması)
CASH_OUTLIER_X = 3          # tek kayıt, dönemin kayıt medyanının bu katından büyükse o kata kırpılır (tek seferlik aykırı)
FORECAST_EXCLUDE_KEY = "forecast_exclude"  # ayar: {kategori: until (YYYY-MM-DD) | null (kalıcı)}


def forecast_excludes(today: date | None = None) -> dict[str, str | None]:
    """Kullanıcının tahmine katmadığı kategoriler (POST /api/forecast/exclude): {kategori: until | None}. Süresi geçen
    ("Bu ay olmayacak", until < bugün) dönmez."""
    import json

    day = (today or date.today()).isoformat()
    try:
        raw = json.loads(db.get_setting(FORECAST_EXCLUDE_KEY) or "{}")
    except ValueError:
        raw = {}
    return {k: v for k, v in raw.items() if isinstance(k, str) and (v is None or str(v) >= day)}


def set_forecast_exclude(category: str, until: str | None, on: bool = True) -> dict[str, str | None]:
    import json

    try:
        raw = json.loads(db.get_setting(FORECAST_EXCLUDE_KEY) or "{}")
    except ValueError:
        raw = {}
    if on:
        raw[category] = until
    else:
        raw.pop(category, None)
    db.set_setting(FORECAST_EXCLUDE_KEY, json.dumps(raw, ensure_ascii=False))
    return raw


FORECAST_TEMP_KEY = "forecast_temporary"  # ayar: {grup anahtarı: {until, pattern}} — "Hayır, geçici" denmiş tekrarlar
REGULAR_TEMP_DAYS = 90                      # "geçici" cevabı bu kadar gün geçerli (kalıp değişirse beklemeden sorulur)
REGULAR_MIN = 3                             # düzenli sayılmak için en az tekrar
PATTERNS = {"weekly": (7, 2), "biweekly": (14, 3), "monthly": (30, 3)}  # (aralık, ±tolerans gün); aylıkta 27–33
PATTERN_LABELS = {"weekly": "haftada bir", "biweekly": "2 haftada bir", "monthly": "ayda bir"}


def _cash_row_filter():
    """Kart dışı "her zamanki" değişken gider satırı mı (tahmin ve "düzenli mi?" ile aynı kural; _cash_variable_items)."""
    owners = db.owner_names()
    with db.connect() as c:  # kullanıcı "Başkasına / kendi hesabım değil" dedi: gider, sayılır
        not_virman = {r[0] for r in c.execute("SELECT id FROM entries WHERE not_virman = 1")}
        bill_ids = {r[0] for r in c.execute("SELECT id FROM entries WHERE bill_provider IS NOT NULL AND bill_provider <> ''")}

    def keep(r: dict) -> bool:
        return (r["source"] == "manual" and r["kind"] == EXPENSE and not r.get("pending") and not r.get("recurring_id")
                and (r.get("payment") or "") != "kredi_karti" and counts(r)[0]
                and not (r.get("category") or "").startswith("Bağış") and not r.get("debt_id")
                and r.get("id") not in bill_ids
                and not (owners and r.get("id") not in not_virman
                         and db.owner_party_transfer(r.get("description") or "", -r["amount"], owners)))
    return keep


def _regular_key(r: dict) -> str:
    """Tekrar grubunun kimliği: kişi ya da işyeri (db.recurring_key) + kategori."""
    return f"{db.recurring_key(r.get('description'), r.get('counterparty'))}|{r.get('category') or ''}"


def forecast_temporary(today: date | None = None) -> dict[str, dict]:
    """"Hayır, geçici" denmiş tekrar grupları (süresi geçmeyenler): {anahtar: {until, pattern}}."""
    import json

    day = (today or date.today()).isoformat()
    try:
        raw = json.loads(db.get_setting(FORECAST_TEMP_KEY) or "{}")
    except ValueError:
        raw = {}
    return {k: v for k, v in raw.items() if isinstance(v, dict) and str(v.get("until") or "") >= day}


def set_forecast_temporary(key: str, pattern: str | None, today: date | None = None, on: bool = True) -> None:
    import json

    try:
        raw = json.loads(db.get_setting(FORECAST_TEMP_KEY) or "{}")
    except ValueError:
        raw = {}
    if on:
        raw[key] = {"until": ((today or date.today()) + timedelta(days=REGULAR_TEMP_DAYS)).isoformat(), "pattern": pattern}
    else:
        raw.pop(key, None)
    db.set_setting(FORECAST_TEMP_KEY, json.dumps(raw, ensure_ascii=False))


def _pattern(dates: list[date]) -> str | None:
    """Ardışık tekrar günlerinden sıklık: aralıkların hepsi (en az REGULAR_MIN tekrar) bir kalıbın toleransı içindeyse
    o kalıp (haftalık 7±2, 2 haftalık 14±3, aylık 27–33 ya da ayın aynı günü ±3); aralıklar tutarsızsa None."""
    if len(dates) < REGULAR_MIN:
        return None
    gaps = [(b - a).days for a, b in zip(dates, dates[1:])]
    for name, (step, tol) in PATTERNS.items():
        if all(abs(g - step) <= tol for g in gaps):
            return name
    days = [d.day for d in dates]
    if all(25 <= g <= 35 for g in gaps) and max(days) - min(days) <= 6:  # aylık: ayın aynı günü ±3
        return "monthly"
    return None


def regular_candidates(today: date | None = None) -> list[dict]:
    """"Bu düzenli mi?" adayları (kullanıcı kararı 16.11): sabit kaleme bağlı olmayan kart dışı giderlerden aynı kişi /
    işyeri + kategori (_regular_key), tutarı grubun medyanına ±%25 yakın tekrarlar; son REGULAR_MIN tekrarın aralıkları bir
    sıklık kalıbına uyuyorsa (_pattern: haftalık / 2 haftalık / aylık) aday. Aralıklar tutarsızsa sorulmaz.
    "Hayır, geçici" denmiş grup REGULAR_TEMP_DAYS gün sorulmaz; ama son tekrarlar o cevaptaki kalıptan FARKLI yeni bir
    kalıp oluşturduysa beklemeden yeniden sorulur (changed true). Dönüş: [{key, description, category, amount, frequency,
    anchor_date (son tekrar), day_of_month, count, changed}]."""
    today = today or date.today()
    keep = _cash_row_filter()
    cur = current_period(today)
    rows = [r for i in range(0, CASH_VARIABLE_LOOKBACK + 1) for r in transactions(add_months(cur, -i), today=today)
            if keep(r) and r["date"][:10] <= today.isoformat()]
    groups: dict[str, list] = defaultdict(list)
    for r in rows:
        groups[_regular_key(r)].append(r)
    temp = forecast_temporary(today)
    names = {(x["description"] or "").strip().casefold() for x in db.list_recurring()}
    out = []
    for key, rs in groups.items():
        if key.startswith(("p:|", "m:|")) or len(rs) < REGULAR_MIN:
            continue
        all_dates = sorted(date.fromisoformat(r["date"][:10]) for r in rs)
        med = median(r["amount"] for r in rs)
        rs = sorted((r for r in rs if abs(r["amount"] - med) <= 0.25 * med), key=lambda r: r["date"])
        dates = sorted({date.fromisoformat(r["date"][:10]) for r in rs})
        pat = _pattern(dates[-REGULAR_MIN:])
        if not pat or any((r["description"] or "").strip().casefold() in names for r in rs):
            continue
        # aynı grupta kalıbın arasına düşen başka ödemeler varsa (her gün pazar alışverişi gibi) düzenli değil: tutarı
        # benzer üç kayıt tesadüfen kalıba uymuş olabilir
        span0 = dates[-REGULAR_MIN]
        if sum(1 for d in all_dates if d >= span0) > REGULAR_MIN + 1:
            continue
        t = temp.get(key)
        if t and t.get("pattern") == pat:
            continue
        last = rs[-1]
        out.append({"key": key, "description": (last.get("counterparty") or last["description"] or "")[:60],
                    "category": last.get("category"), "amount": _round(median(r["amount"] for r in rs[-REGULAR_MIN:])),
                    "frequency": pat, "frequency_label": PATTERN_LABELS[pat], "anchor_date": dates[-1].isoformat(),
                    "day_of_month": dates[-1].day, "count": len(dates), "changed": bool(t)})
    return sorted(out, key=lambda x: -x["amount"])


def link_regular_group(key: str, rid: int, today: date | None = None) -> int:
    """"Evet, düzenli": grubun bağsız geçmiş kayıtları yeni sabit kaleme bağlanır (dönemi kaydın dönemi). Sayı."""
    today = today or date.today()
    keep = _cash_row_filter()
    cur = current_period(today)
    ids = [r["id"] for i in range(0, CASH_VARIABLE_LOOKBACK + 1) for r in transactions(add_months(cur, -i), today=today)
           if keep(r) and _regular_key(r) == key]
    with db.connect() as c:
        for i in ids:
            c.execute("UPDATE entries SET recurring_id = ? WHERE id = ? AND recurring_id IS NULL", (rid, i))
    return len(ids)


def _cash_variable_items(today: date) -> list[dict]:
    """Kart dışı (nakit / banka kartı / havale) "her zamanki" değişken gider, KATEGORİ BAŞINA GÜNLÜK tahmin (kullanıcı
    kararı 16.11: geçici patlama — ör. 2–3 aylık sağlık harcaması — tahmini şişirmesin):
      her kategori için son CASH_VARIABLE_LOOKBACK tamamlanmış dönemin günlük harcaması; verinin başladığı dönemden
      itibaren o kategoride harcama olmayan dönem 0 sayılır; kategori günlüğü = bu dönemlerin MEDYANI. 6 dönemin 2–3'ünde
      olan geçici harcama 0'a iner, 4+ dönemdir süren sayılır. CASH_MIN_PERIODS'dan az dönem verisi varsa olan dönemlerle.
    Sayılan: elle ya da dökümden gelen, gider sayılan (counts), kredi kartıyla ödenmemiş kayıt. SAYILMAYAN: sabit kaleme
    bağlı (kira, abonelik) ve faturaya bağlı (bill_provider) kayıtlar, bekleyen, Bağış* / zekât, kendi adına havale
    (owner_party_transfer; kullanıcı "Başkasına" dediyse — not_virman — sayılır), borç ve kumbara hareketleri, kart ve
    hesaplar arası aktarım. Tek seferlik büyük kayıt dönemin kayıt medyanının CASH_OUTLIER_X katına kırpılır.
    Dönüş: [{category, daily, excluded, until, months, window}] (günlüğe göre büyükten küçüğe; günlüğü 0 olanlar yok);
    months: son `window` (= CASH_VARIABLE_LOOKBACK) tamamlanmış dönemden o kategoride harcama olan dönem sayısı."""
    cur = current_period(today)
    keep = _cash_row_filter()
    temp = {k for k, v in forecast_temporary(today).items()}  # "geçici" denmiş tekrar grupları tahmine girmez
    per: list[dict[str, float]] = []  # en yeniden eskiye: {kategori: günlük}
    for i in range(1, CASH_VARIABLE_LOOKBACK + 1):
        m = add_months(cur, -i)
        rows = [r for r in transactions(m, today=today) if keep(r) and _regular_key(r) not in temp]
        amts = [r["amount"] for r in rows]
        cap = CASH_OUTLIER_X * median(amts) if len(amts) >= 3 else None
        p0, p1 = period_bounds(m)
        n = (p1 - p0).days + 1
        by: dict[str, float] = defaultdict(float)
        for r in rows:
            by[r.get("category") or "Diğer"] += (min(r["amount"], cap) if cap else r["amount"]) / n
        per.append(dict(by))
    # veri penceresi: en eski verili dönemden en yeniye (öncesi "henüz kullanmıyordu", 0 sayılmaz)
    while per and not per[-1]:
        per.pop()
    if not per:
        return []
    ex = forecast_excludes(today)
    cats = sorted({k for d in per for k in d})
    out = []
    for k in cats:
        daily = round(median([d.get(k, 0.0) for d in per]), 4)  # × gün sonra yuvarlanır (kuruş kaybı birikmesin)
        if money.gt(daily, 0):
            out.append({"category": k, "daily": daily, "excluded": k in ex, "until": ex.get(k),
                        "months": sum(1 for d in per if money.gt(d.get(k, 0.0), 0)), "window": CASH_VARIABLE_LOOKBACK})
    return sorted(out, key=lambda x: -x["daily"])


def _cash_variable_estimate(today: date) -> float:
    """Tahmine katılan (dışlanmamış) kategorilerin günlük toplamı (_cash_variable_items)."""
    return sum(x["daily"] for x in _cash_variable_items(today) if not x["excluded"])


def _forecast_balance(free: float, spendable: float, sai: dict | None, hz: dict, today: date,
                      later_items: list[dict] | None = None) -> dict:
    """Bakiye tabanlı ana sayı (yetenek forecast_balance; KULLANICI KARARI 16.11): "MAAŞA KADAR kalacak".
      until: bir sonraki beklenen birincil maaşın (next_salary_date; tolerans kuralları onda) bir gün öncesi
             (label_kind "maasa_kadar"); maaş kalemi yoksa ufkun sonu (label_kind "donem_sonu").
      no_new_spend = spendable (Ödemelerden sonra: maaştan önce vadeli kesin ödemeler zaten orada, _deduct_end).
      amount = spendable − until'e kadar NAKİTTEN çıkacak tahmini harcama:
               • kart dışı: günlük _cash_variable_estimate × until'e kalan gün
               • kart: açık döngünün kalan değişken payı YALNIZ son ödemesi until'e kadarsa (para o güne kadar çıkar);
                 değilse "variable_card_later" bilgi satırı ("Kartla tahmini harcama — maaştan sonra ödenecek")
      Maaş EKLENMEZ; maaşın fonladıkları da bu sayıda yok ("Maaştan sonra ödenecek"te). İkincil bilgi after_salary
      {date (maaş günü), income (beklenen gelir), variable_card (sonraki ödemeye kalan kart tahmini)} | None.
    Değişmez: amount ≤ no_new_spend == spendable. parts: free +, payments −, income (0) +, funded (0) −, variable −;
    kırılımlar sign "bilgi" (eski istemciyle aynı anahtarlar)."""
    sal = next_salary_date(today)
    until_d = max(today, sal - timedelta(days=1)) if sal else hz["end"]
    until = until_d.isoformat()
    days = max(0, (until_d - today).days)
    card_now = card_later = 0.0
    for c in open_cycles(today).values():
        rest = max(0.0, (c.get("variable_at_cut") or 0.0) - (c.get("spent") or 0.0))
        part = min(rest, (c.get("variable_avg") or 0.0) * days / max(1, c.get("days_total") or 1))
        due = c.get("due")
        if due and c.get("cut") and c["cut"] < today.isoformat():  # kesimi geçmiş: bundan sonraki harcama SONRAKİ ekstrede
            d = date.fromisoformat(due)
            due = date(d.year + (d.month == 12), d.month % 12 + 1, min(d.day, 28)).isoformat()
        if due and due > until:
            card_later += part
        else:
            card_now += part
    cash_items = [{**x, "amount": _round(x["daily"] * days)} for x in _cash_variable_items(today)]
    cash = sum(x["amount"] for x in cash_items if not x["excluded"])
    card_now, card_later, cash = _round(card_now), _round(card_later), _round(cash)
    var = _round(card_now + cash)
    base = _round(spendable)
    parts = [{"key": "free", "label": "Elinde şu an", "amount": _round(free), "sign": "+"},
             {"key": "payments", "label": "Ödemeler" + (" (maaşa kadar)" if sal else " (dönem sonuna kadar)"),
              "amount": _round(free - spendable), "sign": "−"},
             {"key": "income", "label": "Beklenen gelir", "amount": 0.0, "sign": "+"},
             {"key": "funded", "label": "Gelirden sonra ödenecekler", "amount": 0.0, "sign": "−"},
             {"key": "variable", "label": "Tahmini harcama" + (" (maaşa kadar)" if sal else ""), "amount": var, "sign": "−"},
             {"key": "variable_card", "label": "Kartla (ekstresi o güne kadar ödenecek)", "amount": card_now, "sign": "bilgi"},
             {"key": "variable_cash", "label": "Nakit / banka kartıyla", "amount": cash, "sign": "bilgi",
              # yetenek forecast_cash_items: kategori dökümü [{category, daily, amount, excluded, until}]
              "items": cash_items},
             {"key": "variable_card_later", "label": "Kartla tahmini harcama — maaştan sonra ödenecek",
              "amount": card_later, "sign": "bilgi"}]
    income = (sai or {}).get("income") or 0.0
    return {"amount": _round(base - var), "no_new_spend": base, "horizon": hz["end"].isoformat(), "until": until,
            "label_kind": "maasa_kadar" if sal else "donem_sonu", "parts": parts, "funded_items": [],
            "variable_cash_items": cash_items,
            "after_salary": {"date": sal.isoformat(), "income": _round(income), "variable_card": card_later} if sal else None}


def _spendable_after_income(spendable: float, today: date, periods: list[str] | None = None) -> dict | None:
    """Harcanabilir + bu dönem beklenen gelirler (bilgi alanı; istemci "Maaş gelince (16 Kas): +₺X" satırı).
    Beklenen gelir = Özet summary.pending.income ile aynı kaynak (pending_recurring: bu dönemin girilmemiş sabit gelir
    kalemleri; o ayın maaşı dökümden gelmişse yok) = Dönem sonu'nun pending_income'u. Gelir yoksa None.
    label: tek gelirse adı, birden çoksa "Beklenen gelirler"; date: en geç beklenen gelirin tarihi; main: en büyük gelir.
    periods: Ödemelerden sonra'nın ufkundaki dönemler (spend_horizon; ödemeleri düşülen dönemlerin gelirleri)."""
    rec = db.list_recurring()
    periods = periods or [current_period(today)]
    # önceki dönemin hâlâ beklenen (SALARY_GRACE_DAYS içinde yatmamış) maaşı da (pending_recurring yalnız onu bekletir)
    prev, salary_ids = add_months(periods[0], -1), {r["id"] for r in rec if _is_salary(r)}
    # sonraki dönemi fonlayan maaş (db.salary_lead) ufkun son döneminin sonunda yatar: ufuk içinde yatacaksa o da
    # beklenen gelir (para hesaba o gün girer; dönemi sonraki dönem olsa da "Maaş gelince" onu gösterir)
    nxt, h_end = add_months(periods[-1], 1), period_bounds(periods[-1])[1].isoformat()
    rows = [r for per in [prev, *periods, nxt] for r in pending_recurring(per, rec, db.list_entries(per), today)
            if r.get("pending") and r["kind"] == INCOME and money.gt(r["amount"] or 0, 0) and not is_late(r)
            and (per not in (prev, nxt) or r["recurring_id"] in salary_ids)
            and (per != nxt or r["date"] <= h_end)
            # günü geçmiş maaş: next_salary_date ile AYNI kural (salary_awaited) — tolerans bittiyse beklenen gelir
            # değil (cari dönemde de; Özet'in "bekliyor"u dönem bitene kadar kalır, bu rakam eldeki paraya bakar)
            and (r["recurring_id"] not in salary_ids or r["date"] >= today.isoformat()
                 or salary_awaited(r["date"], today))]
    if not rows:
        return None
    income = _round(sum(r["amount"] for r in rows))
    main = max(rows, key=lambda r: r["amount"])
    return {"amount": _round(spendable + income), "income": income, "count": len(rows),
            "label": main["description"] if len(rows) == 1 else "Beklenen gelirler",
            "date": max(r["date"] for r in rows),
            "main": {"label": main["description"], "amount": _round(main["amount"]), "date": main["date"]}}


SPENDABLE_EXPLAIN = (f"{terms.SPENDABLE}: bankadaki ve nakit para − kumbaraya ayrılan − bu dönemin kesin ödemelerinin "
                     "hepsi: ödenecek kart ekstresi, kesilecek kart ekstrelerinin kesinleşen kısmı (kartla yaptığın, "
                     "ekstresi henüz kesilmemiş harcamalar, ekstresi gelecek taksitler ve abonelikler), dönem içinde "
                     "vadesi gelen ödenmemiş faturalar, girilmemiş düzenli ödemeler (kira, aidat gibi), TL borçların ve "
                     "ödenmemiş zekât. Son ödeme günü geçmiş kart borcu varsa ona işleyecek faiz ve vergi tahmini de "
                     "düşülür; tamamını ödersen faiz durur. Henüz yapmadığın \"her zamanki harcama\" tahmini ve "
                     "beklenen gelirler dahil değil; onlar Dönem sonu'nda (Ay sonunda kalacak). Altın/döviz, "
                     "alacakların ve yemek/hediye kartları dahil değil; eksiye düştüyse ödenecekler eldeki parayı aşıyor "
                     "demektir. Bugünün rakamıdır: Dönem sonu dönem bitene kadar beklenen gelirleri (maaş gibi) de "
                     "katar; bu yüzden bu rakam eksiyken Dönem sonu artı olabilir. Tek ufuk: vadesi dönem sonuna "
                     "kadar olanlar (dönemin son günündeysen bir sonraki dönemin sonuna kadar) düşülür; daha sonra "
                     "vadeli olanlar \"Maaştan sonra ödenecek\" diye ayrıca gösterilir, düşülmez. Ama vadesi bir "
                     "sonraki maaşından önce gelen kesin ödemeler (kart ekstresi, fatura, borç taksidi) maaşı beklemeden "
                     "elindeki paradan çıkacağı için onlar da düşülür. Vadesi tam maaş gününe denk gelen fatura, "
                     "düzenli ödeme ve borç ise maaşından ödenir sayılır: düşülmez, \"Maaştan sonra ödenecek\"te görünür.")


SPENDABLE_JAR_NOTE = (" Bir borç için kumbarada biriktirdiğin para o borcun kalanından düşülmüş sayılır: borç ve kumbara "
                      "iki kez düşülmez.")


def net_worth_at(day: date) -> dict:
    """Geçmiş bir günün net durumu (yaklaşık): o günkü banka bakiyeleri (bugünkü çapadan geriye hareketlerle),
    o gün ödenmemiş kart ekstreleri, açık borç/alacak, o günün fiyatıyla altın/döviz ("Ben"). Yemek kartları dahil değil.
    Tanım: o güne kadar KESİLMİŞ ekstreler düşülür; o gün henüz kesilmemiş kart harcaması (bugünkü net_display'deki
    "kesilecek kart ekstresi (tahmini)") düşülmez — geçmiş günün tahmini yok. İstemci alt metni "kesilmiş ekstreler
    dahil" yazar."""
    from app import zakat

    d = day.isoformat()
    bank, unknown = zakat._bank_at(day)
    card = db.card_debt_at(d)
    try:
        px = zakat.historical_prices(day, offline=False)
    except Exception:  # noqa: BLE001 - fiyat yoksa altın/döviz sayılmaz
        px = {}
    recv = pay = 0.0
    for x in db.list_debts():
        if x["debt_date"] > d or (x["settled_at"] and x["settled_at"] <= d) or (x["written_off_at"] and x["written_off_at"] <= d):
            continue
        left = max(0.0, x["amount"] - sum(p["amount"] for p in x["payments"] if p["paid_at"] <= d))
        rate = 1.0 if x["asset"] == "TRY" else px.get(zakat.DEBT_ASSET_KEYS.get(x["asset"], ""), 0)
        if x["direction"] == "alacak":
            recv += left * rate
        else:
            pay += left * rate
    hold = 0.0
    if px:
        for p in zakat.people():
            if not p["is_self"]:
                continue
            for a in p["assets"]:
                if not a["acquired"] or a["acquired"] <= d:
                    hold += zakat._value_at(a["kind"], a["quantity"], px) or 0
    net = bank + hold - card + recv - pay
    return {"as_of": d, "cash": _round(bank), "holdings": _round(hold), "card_debt": _round(card), "receivable": _round(recv),
            "payable": _round(pay), "net": _round(net), "unknown_accounts": unknown, "prices": bool(px)}


# ---------------------------------------------------------------- dönem sonu raporu (Telegram)

_AY = ["Ocak", "Şubat", "Mart", "Nisan", "Mayıs", "Haziran", "Temmuz", "Ağustos", "Eylül", "Ekim", "Kasım", "Aralık"]


def _pct(now: float, before: float) -> str:
    if before <= 0:
        return ""
    p = round((now - before) / before * 100)
    return f" ({'+' if p > 0 else ''}{p}%)" if p else " (aynı)"


def duplicate_charges(today: date | None = None, days: int = 7, lookback: int = 180) -> list[dict]:
    """Abonelik kategorisinde aynı satıcıya `days` gün içinde benzer tutarlı (±%5) 2+ çekim (son `lookback` gün)."""
    today = today or date.today()
    since = (today - timedelta(days=lookback)).isoformat()
    rows = [t for t in db.card_transactions() if t["txn_type"] == PURCHASE and t["category"] in SUBSCRIPTION_CATEGORIES
            and t["txn_date"] >= since and t["amount"] >= 50]
    by: dict[str, list] = defaultdict(list)
    for t in rows:
        by[merchant_name(t["description"])].append(t)
    out = []
    for m, ts in by.items():
        ts.sort(key=lambda t: t["txn_date"])
        for i, a in enumerate(ts):
            near = [b for b in ts[i + 1:] if (date.fromisoformat(b["txn_date"]) - date.fromisoformat(a["txn_date"])).days <= days
                    and abs(b["amount"] - a["amount"]) <= a["amount"] * 0.05]
            if near:
                group = [a, *near]
                cards = sorted({f"··{(t.get('card') or t['account'])[-4:]}" for t in group})
                out.append({"level": "uyari", "title": f"{m.title()}: {len(group)} benzer çekim {days} gün içinde",
                            "detail": f"{date.fromisoformat(a['txn_date']):%d.%m.%Y} itibarıyla "
                                      + ", ".join(_tl(t['amount']) for t in group)
                                      + (f" ({', '.join(cards)} kartlarından)" if len(cards) > 1 else "")
                                      + ". Aynı üyelik iki kez alınmış ya da iki hesap açılmış olabilir; satıcıdan kontrol et, "
                                        "gerekirse iade iste.", "link": "tasarruf",
                            "key": f"dup:{_slug(m)}:{a['txn_date'][:7]}",
                            "target": _tx(a["period"] if len({t["period"] for t in group}) == 1 else None, m.title(),
                                          uids=[f"c{t['id']}" for t in group])})
                break
    return out


def year_summary(year: int) -> dict:
    """Yıllık özet (İstatistik): toplamlar, aylık ortalama, en yüksek/düşük ay, kategoriler, işyerleri, faiz,
    zekât ve sadaka, geçen yıla göre değişim. Dönemler ay dönümüne göredir."""
    cur = current_period()
    all_rows = transactions(None)
    live = [r for r in all_rows if not r.get("skipped") and not r.get("pending") and not r.get("linked")
            and r["month"] <= cur]  # gelecek dönemlere düşen taksit parçaları yıllık özete girmez
    years = sorted({int(r["month"][:4]) for r in live}, reverse=True)

    def of(y: int) -> list[dict]:
        return [r for r in live if r["month"].startswith(f"{y}-")]

    rows = of(year)
    real_months = {r["month"] for r in rows}
    t = _totals(rows)
    est = [r for r in estimates(None) if r["month"].startswith(f"{year}-") and r["month"] <= cur]
    est_m: dict[str, list] = defaultdict(list)
    for r in est:
        est_m[r["month"]].append(r)
    months = sorted(real_months | set(est_m))  # yalnız tahmini olan ay da grafikte (gerçek 0 + tahmin katmanı)
    per = [{"month": m, **{k: v for k, v in _totals([r for r in rows if r["month"] == m]).items() if k in ("income", "expense", "net")},
            **_estimate_totals(est_m.get(m, []))}
           for m in months]
    # ortalama / en yüksek / en düşük: gerçek verisi olan tamamlanmış dönemler
    done = [m for m in per if m["month"] < cur and m["month"] in real_months]
    expenses = [r for r in rows if _spends(r)]
    cats = _group_categories(expenses)
    total_exp = sum(c["amount"] for c in cats) or 1
    prev = _totals(of(year - 1)) if of(year - 1) else None
    from app import donations

    dn = next((y for y in donations.summary()["years"] if y["year"] == str(year)), {"sadaka": 0.0, "zekat": 0.0})
    subs = [x for x in subscriptions() if x["status"] == "aktif"]
    return {
        "year": year, "years": years, "months": len(real_months),
        "income": _round(t["income"]), "expense": _round(t["expense"]), "net": _round(t["net"]), "fees": _round(t["fees"]),
        # ortalama ve en yüksek/düşük ay: sadece tamamlanmış dönemler (içinde bulunulan yarım dönem yanıltır)
        "avg_expense": _round(sum(m["expense"] for m in done) / len(done)) if done else _round(t["expense"]),
        "savings_rate": round(t["net"] / t["income"] * 100) if t["income"] > 0 else None,
        "highest": max(done, key=lambda m: m["expense"]) if done else None,
        "lowest": min(done, key=lambda m: m["expense"]) if done else None,
        "per_month": per,
        "categories": [{**c, "share": round(c["amount"] / total_exp * 100)} for c in cats[:8]],
        "merchants": _group([r for r in rows if _spends(r, (*CARD_SPEND, EXPENSE))], "merchant")[:5],
        "expense_change": _change(t["expense"], prev["expense"]) if prev else None,
        "income_change": _change(t["income"], prev["income"]) if prev else None,
        "zakat": dn["zekat"], "sadaka": dn["sadaka"],
        "subscriptions_yearly": _round(sum(x["monthly"] for x in subs) * 12),
        # tahmini (ekstre bekleniyor): giderde, kategorilerde, ortalamada yok; ayrı katman
        **_estimate_totals(est), "estimated_items": [estimate_item(r) for r in sorted(est, key=lambda r: r["date"])],
    }


def _change(now: float, before: float) -> int | None:
    return round((now - before) / before * 100) if before > 0 else None


@_memo  # veri değişmedikçe (dosya damgası) ve gün dönmedikçe tekrar hesaplanmaz
def month_digest(month: str, today: date | None = None) -> dict:
    """Biten dönemin özeti (veri): Özet'teki kart ve Telegram mesajı aynı rakamları kullanır."""
    today = today or date.today()
    s, prev = summary(month, today=today), summary(add_months(month, -1), today=today)
    t, pt = s["totals"], prev["totals"]
    before = {c["name"]: c["amount"] for c in prev["by_category"]}
    top = [{"name": c["name"], "amount": c["amount"], "change": _change(c["amount"], before.get(c["name"], 0))}
           for c in s["by_category"][:5]]
    rising = [c["name"] for c in s["by_category"] if before.get(c["name"], 0) > 500 and c["amount"] > before[c["name"]] * 1.3][:3]
    upcoming = [p for p in payables(today) if p["status"] in ("bekliyor", "gecikti", "kismi", "tahmini") and p["days_left"] <= 30]
    try:
        from app import zakat

        zk = zakat.upcoming_checks(today, window=30)
    except Exception:  # noqa: BLE001 - fiyat servisine ulaşılamazsa özet yine çıksın
        zk = []
    try:
        sug = len(recurring_suggestions(today)) + len(recurring_drift(today, salary=True))
    except Exception:  # noqa: BLE001
        sug = 0
    a, b = period_bounds(month)
    return {
        # label: dönemin ADI (başladığı ay, db.period_name_month); anahtar month değişmez. start/end/span: tarih aralığı
        "month": month, "label": period_name(month), "start": a.isoformat(), "end": b.isoformat(), "span": period_span(month),
        "prev_label": period_name(add_months(month, -1)),
        "income": _round(t["income"]), "expense": _round(t["expense"]), "net": _round(t["net"]),
        # gider gerçek harcama; ekstresi beklenen kart ödemeleri ayrı (giderde değil)
        "estimated_expense": t["estimated_expense"], "estimated_count": sum(1 for i in s["estimated_items"] if i["kind"] == EXPENSE),
        "expense_change": _change(t["expense"], pt["expense"]),
        "savings_rate": round(t["net"] / t["income"] * 100) if t["income"] > 0 else None,
        "fees": _round(t["fees"]), "top": top, "rising": rising,
        "budgets_over": [{"category": b["category"], "spent": b["spent"], "limit": b["limit"]} for b in s["budgets"] if b["spent"] > b["limit"]],
        "upcoming": {"count": len(upcoming), "total": _round(sum(p["amount"] - (p["paid_amount"] or 0) for p in upcoming)),
                     "items": [{"title": p["title"], "amount": p["amount"], "due_date": p["due_date"], "estimated": p["status"] == "tahmini"}
                               for p in sorted(upcoming, key=lambda p: p["due_date"])[:5]]},
        "zakat": [{"name": z["name"], "kind": z["kind"], "date": z["date"], "days_left": z["days_left"], "amount": z["amount"]} for z in zk],
        "suggestions": sug, "net_worth": net_worth(today)["net"] if db.list_accounts() else None,
    }


def period_report(month: str) -> str:
    """Biten dönemin kısa özeti (HTML, Telegram için)."""
    import html

    s = summary(month)
    prev = summary(add_months(month, -1))
    t, pt = s["totals"], prev["totals"]
    lines = [f"📊 <b>{period_name(month)} dönemi bitti</b>" + (f" ({period_span(month)})" if db.cycle_start_day() > 1 else ""),
             f"Gelir {_tl(t['income'])} · Gider {_tl(t['expense'])}{_pct(t['expense'], pt['expense'])}",
             f"Net <b>{_tl(t['net'])}</b>" + (f" · borç hareketi {_tl(t['debt_flow'])}" if t.get("debt_flow") else "")]
    if t.get("estimated_expense"):
        n = sum(1 for i in s["estimated_items"] if i["kind"] == EXPENSE)
        lines.append(f"🧾 {n} kart ödemesinin ekstresi yok · tahmini ~{_tl(t['estimated_expense'])} (gidere katılmadı)")
    before = {c["name"]: c["amount"] for c in prev["by_category"]}
    top = s["by_category"][:5]
    if top:
        lines.append("\n<b>En çok</b>")
        lines += [f"• {html.escape(c['name'])}: {_tl(c['amount'])}{_pct(c['amount'], before.get(c['name'], 0))}" for c in top]
    rising = [c for c in s["by_category"] if before.get(c["name"], 0) > 500 and c["amount"] > before[c["name"]] * 1.3][:3]
    if rising:
        lines.append("📈 Artanlar: " + ", ".join(f"{html.escape(c['name'])} {_pct(c['amount'], before[c['name']]).strip(' ()')}"
                                                 for c in rising))
    over = [b for b in s["budgets"] if b["spent"] > b["limit"]]
    if over:
        lines.append("⚠️ Bütçe aşıldı: " + ", ".join(f"{html.escape(b['category'])} ({_tl(b['spent'])} / {_tl(b['limit'])})" for b in over))
    subs = [x for x in subscriptions() if x["status"] == "aktif"]
    if subs:
        lines.append(f"🔁 Aktif abonelikler: {len(subs)} · aylık ~{_tl(sum(x['monthly'] for x in subs))}")
    if t.get("receivable") or t.get("payable"):
        lines.append(f"🤝 Alacakta {_tl(t.get('receivable', 0))} · borçta {_tl(t.get('payable', 0))}")
    nw = net_worth()
    if nw["accounts"]:
        lines.append(f"🏦 Net durum {_tl(nw['net'])} (bankada {_tl(nw['cash'])})")
    d = month_digest(month)
    lines.append(f"⚠️ Faiz ve ücret: <b>{_tl(d['fees'])}</b>" if d["fees"] else "✅ Faiz ödemedin")
    if d["savings_rate"] is not None:
        lines.append(f"💰 Gelirinin %{d['savings_rate']}'i kaldı" if d["savings_rate"] > 0 else "💸 Gider geliri aştı")
    if d["upcoming"]["count"]:
        lines.append(f"\n<b>Önümüzdeki 30 gün</b>: {d['upcoming']['count']} ödeme · {_tl(d['upcoming']['total'])}")
        lines += [f"• {html.escape(i['title'])} {'~' if i['estimated'] else ''}{_tl(i['amount'])} · {i['due_date'][8:10]}.{i['due_date'][5:7]}"
                  for i in d["upcoming"]["items"]]
    for z in d["zakat"]:
        lines.append(f"🌙 {html.escape(z['name'])}: {'zekât günü' if z['kind'] == 'zekat' else 'ek kontrol'} "
                     f"{z['date'][8:10]}.{z['date'][5:7]} ({z['days_left']} gün)")
    if d["suggestions"]:
        lines.append(f"🔁 Planlama'da {d['suggestions']} sabit kalem önerisi bekliyor")
    return "\n".join(lines)


# ---------------------------------------------------------------- birikim hedefleri

def targets(today: date | None = None) -> list[dict]:
    """Her hedef için: biriken (başlangıç dönemi dahil, dönemlerin eldeki para artışı + başta ayrılan), kalan,
    ayda gereken ve son 3 tamamlanmış dönemin ortalamasıyla tahmini ulaşma ayı."""
    today = today or date.today()
    cur = current_period(today)
    all_rows = transactions(None, today=today)
    by_month: dict[str, list] = defaultdict(list)
    for r in all_rows:
        by_month[r["month"]].append(r)
    net_of = {m: _totals(rs)["cash_net"] for m, rs in by_month.items()}
    done = [m for m in sorted(net_of) if m < cur][-3:]
    pace = _round(sum(net_of[m] for m in done) / len(done)) if done else 0.0
    out = []
    for t in db.list_targets():
        saved = _round(t["already"] + sum(v for m, v in net_of.items() if t["start_month"] <= m <= cur))
        left = _round(max(0.0, t["amount"] - saved))
        dl = date.fromisoformat(t["deadline"])
        months_left = max(1, (dl.year - today.year) * 12 + dl.month - today.month)
        need = _round(left / months_left)
        eta = None
        if left <= 0:
            eta = cur
        elif pace > 0:
            eta = add_months(cur, int(-(-left // pace)))
        out.append({**t, "saved": saved, "left": left, "pct": min(100.0, round(saved / t["amount"] * 100, 1)) if t["amount"] else 0,
                    "months_left": months_left, "need_per_month": need, "pace": pace, "eta": eta,
                    "on_track": left <= 0 or (pace > 0 and pace >= need)})
    return out


# ---------------------------------------------------------------- dönem karşılaştırması (gün / hafta günü / hafta)

_WD = ["Pazartesi", "Salı", "Çarşamba", "Perşembe", "Cuma", "Cumartesi", "Pazar"]
_FIXED_CATEGORIES = {"Kira & Aidat", "Faturalar", "Elektrik", "Su", "Doğalgaz", "İnternet & TV", "Telefon", "Vergi & Harç",
                     "Sigorta", "Banka Faiz & Ücret"}


def period_name(month: str, year: bool = True) -> str:
    """Dönemin adı (anahtar değil): dönemin başladığı ay — db.period_name_month. "Kasım 2026" / year=False: "Kasım"."""
    ym_ = db.period_name_month(month)
    y, m = map(int, ym_.split("-"))
    return f"{_AY[m - 1]} {y}" if year else _AY[m - 1]


def period_span(month: str) -> str:
    """Dönemin tarih aralığı: "17 Kas – 16 Ara" (takvim ayında "1 Kas – 30 Kas")."""
    a, b = period_bounds(month)
    return f"{a.day} {_AY[a.month - 1][:3]} – {b.day} {_AY[b.month - 1][:3]}"


def period_title(month: str, rest: str = "") -> str:
    """Bildirim/mesaj başlığı: "Kasım 2026" + rest + ay dönümü varsa aralık " (17 Kas – 16 Ara)" (takvim ayında gereksiz).
    period_title(m, " dönemi bitti") → "Kasım 2026 dönemi bitti (17 Kas – 16 Ara)"."""
    return period_name(month) + rest + (f" ({period_span(month)})" if db.cycle_start_day() > 1 else "")


def period_bounds(month: str) -> tuple[date, date]:
    """Dönemin ilk ve son günü (ay dönümüne göre): 2026-11, dönüm 20 → 20 Eki – 19 Kas."""
    start_day = db.cycle_start_day()
    y, m = map(int, month.split("-"))
    if start_day > 1:
        py, pm = (y - 1, 12) if m == 1 else (y, m - 1)
        start = date(py, pm, min(start_day, 28))
        end = date(y, m, min(start_day, 28)) - timedelta(days=1)
    else:
        start = date(y, m, 1)
        end = (date(y + (m == 12), m % 12 + 1, 1)) - timedelta(days=1)
    return start, end


def compare(month: str | None = None, variable_only: bool = True, today: date | None = None) -> dict:
    """Bu dönemi aynı güne kadar geçen dönem ve son 3 dönem ortalamasıyla kıyasla. Harcama GERÇEK tarihine göre
    (kart işlemi de harcandığı gün; ekstre dönemine göre değil). variable_only: sabit giderler (kira, fatura, sabit kalem)
    hariç — alışkanlığı ölçer."""
    today = today or date.today()
    month = month or current_period(today)
    months = [add_months(month, -i) for i in range(4)]  # bu, geçen, 2 ve 3 önceki
    bounds = {m: period_bounds(m) for m in months}
    lo, hi = bounds[months[-1]][0], bounds[month][1]
    daily: dict[str, dict[int, float]] = {m: defaultdict(float) for m in months}
    for r in transactions(None, today=today):
        if r.get("deleted") or r.get("skipped") or r.get("pending") or r.get("linked"):
            continue
        if not _spends(r):
            continue
        if variable_only and (r.get("recurring_id") or r["category"] in _FIXED_CATEGORIES or r.get("installment")):
            continue
        d = date.fromisoformat(str(r["date"])[:10])
        if not lo <= d <= hi:
            continue
        for m in months:
            st, en = bounds[m]
            if st <= d <= en:
                daily[m][(d - st).days] += r["amount"]
                break
    st, en = bounds[month]
    length = (en - st).days + 1
    upto = min(length, max(0, (today - st).days + 1)) if st <= today else 0
    if today > en:
        upto = length

    def cum(m: str, n: int) -> list[float]:
        out, t = [], 0.0
        for i in range(n):
            t += daily[m].get(i, 0.0)
            out.append(_round(t))
        return out

    prev = months[1]
    prev_len = (bounds[prev][1] - bounds[prev][0]).days + 1
    lens = {m: (bounds[m][1] - bounds[m][0]).days + 1 for m in months}
    cur_c, prev_c = cum(month, upto), cum(prev, prev_len)
    avg_c = [_round(sum(cum(m, length)[i] if i < lens[m] else cum(m, lens[m])[-1] for m in months[1:]) / 3) for i in range(length)]
    same = upto - 1
    def at(series: list[float], i: int) -> float:
        return series[min(i, len(series) - 1)] if series and i >= 0 else 0.0
    cur_v, prev_v, avg_v = at(cur_c, same), at(prev_c, same), at(avg_c, same)

    def pct(a: float, b: float) -> float | None:
        return round((a - b) / b * 100, 1) if b > 0 else None

    # hafta günleri: gün başına ortalama (o güne kadar kaç pazartesi geçtiyse)
    def by_wd(m: str, n: int) -> list[float]:
        tot, cnt = [0.0] * 7, [0] * 7
        for i in range(n):
            wd = (bounds[m][0] + timedelta(days=i)).weekday()
            tot[wd] += daily[m].get(i, 0.0)
            cnt[wd] += 1
        return [tot[k] / cnt[k] if cnt[k] else 0.0 for k in range(7)]
    wd_cur = by_wd(month, upto)
    span = lambda m: min(upto, lens[m]) if upto >= 7 else lens[m]  # noqa: E731 - aynı gün aralığı (elma-elma)
    wd_avg = [sum(by_wd(m, span(m))[k] for m in months[1:]) / 3 for k in range(7)]
    weekdays = [{"day": _WD[k], "current": _round(wd_cur[k]), "avg3": _round(wd_avg[k]), "pct": pct(wd_cur[k], wd_avg[k])}
                for k in range(7)]
    # dönemin haftaları (1–7. gün = 1. hafta …)
    def by_week(m: str, n: int) -> list[float]:
        w = [0.0] * 5
        for i in range(n):
            w[min(i // 7, 4)] += daily[m].get(i, 0.0)
        return w
    wk_cur, wk_avg = by_week(month, upto), [sum(by_week(m, lens[m])[k] for m in months[1:]) / 3 for k in range(5)]
    weeks = [{"week": k + 1, "current": _round(wk_cur[k]), "avg3": _round(wk_avg[k]),
              "done": upto >= min((k + 1) * 7, length), "pct": pct(wk_cur[k], wk_avg[k])} for k in range(5)]

    notes = []
    done_wd = [w for w in weekdays if w["pct"] is not None and w["avg3"] >= 20]
    if done_wd and upto >= 7:
        lo_w = min(done_wd, key=lambda w: w["pct"])
        hi_w = max(done_wd, key=lambda w: w["pct"])
        if lo_w["pct"] <= -15:
            notes.append(f"{lo_w['day']} günleri son 3 döneme göre %{abs(round(lo_w['pct']))} daha az harcıyorsun")
        if hi_w["pct"] >= 15:
            notes.append(f"{hi_w['day']} günleri %{round(hi_w['pct'])} daha fazla")
    def daily_list(m: str, n: int) -> list[dict]:
        return [{"date": (bounds[m][0] + timedelta(days=i)).isoformat(), "amount": _round(daily[m].get(i, 0.0))} for i in range(n)]

    cur_days, prev_days = daily_list(month, upto), daily_list(prev, prev_len)
    # tahmini satırlar (ekstresiz kart ödemesi) kıyasa girmez; ödeme gününe göre ayrı toplam
    def est_in(m: str, n: int) -> float:
        a_, b_ = bounds[m][0], bounds[m][0] + timedelta(days=n - 1)
        return _round(sum(r["amount"] for r in estimates(None, today=today) if r["kind"] == EXPENSE
                          and a_ <= date.fromisoformat(str(r["date"])[:10]) <= b_))
    # olağandışı gün: son 3 dönemin günlük ortalamasının 2,5 katından fazla
    base = sum(sum(daily[m].values()) for m in months[1:]) / max(1, sum(lens[m] for m in months[1:]))
    for dd in cur_days + prev_days:
        dd["spike"] = base > 0 and dd["amount"] > base * 2.5
    top = sorted([{**x, "period": "bu"} for x in cur_days] + [{**x, "period": "gecen"} for x in prev_days],
                 key=lambda x: -x["amount"])[:4]
    return {"month": month, "start": st.isoformat(), "end": en.isoformat(), "length": length, "day": upto,
            "daily": {"current": cur_days, "prev": prev_days, "avg_per_day": _round(base)},
            "top_days": [t for t in top if t["amount"] > 0],
            "variable_only": variable_only,
            "estimated_expense": {"current": est_in(month, upto) if upto else 0.0, "prev": est_in(prev, prev_len)},
            "current": cur_c, "prev": prev_c[:length], "avg3": avg_c,
            "at_day": {"current": cur_v, "prev": prev_v, "avg3": avg_v,
                       "vs_prev": pct(cur_v, prev_v), "vs_avg3": pct(cur_v, avg_v)},
            "weekdays": weekdays, "weeks": [w for w in weeks if w["week"] <= (length + 6) // 7], "notes": notes}



def _paid_in_window(s: dict) -> bool:
    """Ekstrenin ödendi işareti gerçek bir ödeme mi: tutarı var ve ödeme günü kesim ile son ödeme + 10 gün arasında. Geç
    yüklenen eski ekstreler "yükleme günü ödendi" diye işaretlenmiş olabilir (day_detail, card_payments_in)."""
    d = s.get("paid_at")
    if not d or not s.get("paid_amount"):
        return False
    d = str(d)[:10]
    son = (date.fromisoformat(s["due_date"]) + timedelta(days=10)).isoformat() if s.get("due_date") else d
    return s["period_end"] <= d <= son


def card_payments_in(month: str) -> dict:
    """Dönemde ödenen kart ekstreleri (yetenek "summary_card_payments"; Özet ve Hareketler "Bu ay"daki "Kart ödemeleri"
    bilgi satırı). Ödeme günü dönemin içinde olan, ödendi işaretli ekstreler (otomatik eşleşen döküm ödemesi ya da elle
    "Ödendi"; _paid_in_window). BİLGİDİR: harcamaya da gelire de katılmaz — kartla yapılan alışveriş yapıldığı dönemde
    harcama sayılır, ekstre ödemesi yalnız borcu kapatır. items: ödeme gününe göre (yeniden eskiye)."""
    start, end = (x.isoformat() for x in period_bounds(month))
    items = [{"statement_id": s["id"], "title": f"{s['bank']} {s['card_no']}", "bank": s["bank"], "card_no": s["card_no"],
              "amount": _round(s["paid_amount"]), "paid_at": str(s["paid_at"])[:10], "period_end": s["period_end"],
              "due_date": s.get("due_date"), "total_debt": s.get("total_debt")}
             for s in db.list_statements() if _paid_in_window(s) and start <= str(s["paid_at"])[:10] <= end]
    items.sort(key=lambda x: (x["paid_at"], x["statement_id"]), reverse=True)
    return {"total": _round(sum(x["amount"] for x in items)), "count": len(items), "items": items}


def day_detail(d: str, variable_only: bool = False) -> dict:
    """Bir günün harcamaları (gerçek tarihe göre; kart işlemi harcandığı gün)."""
    rows = []
    for r in transactions(None):
        if str(r["date"])[:10] != d or r.get("deleted") or r.get("skipped") or r.get("pending") or r.get("linked"):
            continue
        if not _spends(r):
            continue
        fixed = bool(r.get("recurring_id") or r["category"] in _FIXED_CATEGORIES or r.get("installment"))
        if variable_only and fixed:
            continue
        rows.append({**r, "fixed": fixed})
    rows.sort(key=lambda r: -r["amount"])
    # o gün ödenen kart ekstreleri: bankadan para çıkar ama harcama değildir (harcamalar kendi günlerinde sayılır)
    # ödeme tarihi ödeme penceresinde olmalı: geç yüklenen eski ekstreler "yükleme günü ödendi" diye işaretlenmiş olabilir
    paid = [{"title": f"{s_['bank']} {s_['card_no']}", "amount": s_["paid_amount"], "period_end": s_["period_end"]}
            for s_ in db.list_statements() if s_["paid_at"] == d and _paid_in_window(s_)]
    return {"date": d, "total": _round(sum(r["amount"] for r in rows)), "rows": rows,
            "by_category": _group(rows, "category"), "card_payments": paid}
