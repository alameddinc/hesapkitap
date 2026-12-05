"""Ortak defter: üye (ör. eş) kendi kullanıcısıyla girer, sahibin defterini görür; yetkisine göre ekler ya da yönetir.

Yetki (users.book_role, davette seçilir): viewer (sadece görür), editor (görür ve ekler), full (yükler, düzenler, siler;
defter ayarları, davetler ve üyeler yine sahibin). Üyenin ayrıca kendine ait özel bir defteri vardır ("Benim"):
o defterde bu kuralların hiçbiri geçmez.

Sahip neyin görünmeyeceğine karar verir; kurallar defterin içinde durur: kişiye özel "book:rules:<üye id>", yoksa
ortak "book:rules":
    hidden_cards     kart numaraları: işlemleri, ekstreleri, ödemeleri, tahminleri görünmez
    hidden_accounts  hesap id'leri: bakiyesi ve hareketleri görünmez
    hide_fees        faiz, gecikme ve kart ücretleri görünmez (faiz alarmı dahil)
    hidden_pages     sayfalar: menüde yoktur, arka uçları da kapalıdır
ve tek tek işlemler "gizli" işaretlenebilir (entries.hidden, transactions.hidden).

Gizleme sunucuda uygulanır: veri okuma fonksiyonları (kart işlemleri, kayıtlar, ekstreler, hesaplar) üye isteğinde
süzülür; özet, grafik, plan ve tahminler bunlardan hesaplandığı için gizli veri hiçbir toplama da girmez.
"""
import json
import re
from contextlib import contextmanager
from contextvars import ContextVar

from app import db, saferegex

_OWNER_VIEW: ContextVar[bool] = ContextVar("book_owner_view", default=False)

PAGES = {  # sayfa → üyeye kapanan API önekleri
    "plan": ("/api/plan", "/api/recurring"),
    "istatistik": ("/api/compare", "/api/year-summary", "/api/interest-history", "/api/book/member-spend"),
    "ekstreler": ("/api/statements",),
    "hesaplar": ("/api/accounts", "/api/jars", "/api/wallets", "/api/net-worth"),
    "transferler": ("/api/transfers", "/api/dekont", "/api/own-transfers"),
    "borclar": ("/api/debts", "/api/debt-payments"),
    "zekat": ("/api/zakat", "/api/donations", "/api/holdings"),
    "tasarruf": ("/api/savings", "/api/goals", "/api/subscriptions", "/api/targets"),
    "fiyatlar": ("/api/prices",),
    "alisveris": ("/api/shopping-list", "/api/shopping-trips"),
    "garantiler": ("/api/warranties",),
    "varliklar": ("/api/assets", "/api/asset-dues"),
}
# kapalı sayfanın önekinde olsa da açık: fiş kalemi adı önerisi (fiyatlar kapalıysa yanıtta fiyat yok; prices_suggest)
PAGE_OPEN = ("/api/prices/suggest",)
PAGE_LABELS = {"plan": "Planlama", "istatistik": "İstatistik", "ekstreler": "Ekstreler", "hesaplar": "Hesaplar",
               "transferler": "Transferler", "borclar": "Borç / Alacak", "zekat": "Zekât ve Sadaka",
               "tasarruf": "Tasarruf", "fiyatlar": "Fiyatlar", "alisveris": "Alışveriş listesi", "garantiler": "Garantiler",
               "varliklar": "Varlıklarım"}
# üyenin yapabileceği değişiklikler (geri kalan her yazma sahibe ait)
MEMBER_WRITES = [
    ("POST", r"/api/entries"), ("PATCH", r"/api/entries/\d+"), ("PATCH", r"/api/card-transactions/\d+"),
    ("POST", r"/api/entries/\d+/(match|unmatch)"),  # eşitleme: "Bu ikisi aynı mı?" ve eşleşmeyi geri al (görebildiği kayıtta)
    ("POST", r"/api/receipts/parse"), ("POST", r"/api/bills/parse"), ("POST", r"/api/documents/parse"),  # fiş / fatura okut
    ("POST", r"/api/splits/propose"),
    ("POST", r"/api/dekont/(parse|save)"), ("POST", r"/api/documents/classify"),  # havale dekontu → Transferler
    ("PUT", r"/api/entries/\d+/receipt-items"), ("POST", r"/api/entries/\d+/receipt-reread"), ("POST", r"/api/receipts/reread"),
    ("POST", r"/api/share"), ("POST", r"/api/inbox/\d+/\w+"), ("POST", r"/api/digest/dismiss"),
    ("POST", r"/api/jars/\d+/moves"), ("POST", r"/api/jars/\d+/buy"),  # ortak kumbara: aile birlikte biriktirir
    ("PATCH", r"/api/jar-moves/\d+"),  # kumbara hareketini düzelt: yalnız kendi eklediği TL hareketi (uçta denetlenir)
    ("PUT", r"/api/spender"), ("PUT", r"/api/cards/[^/]+/spender"),  # kim harcadı: kayıtta ve kartta (görebildiği)
    ("POST", r"/api/shopping-list"), ("PATCH", r"/api/shopping-list/\d+"),  # ortak alışveriş listesi
    ("DELETE", r"/api/shopping-list/\d+"), ("DELETE", r"/api/shopping-list"),
    ("POST", r"/api/shopping-list/(bulk|complete|link-receipt|receipt-dismiss)"),  # liste v3: doldur, tamamla, fiş bağla
    ("PUT", r"/api/shopping-list/saved-plan"), ("DELETE", r"/api/shopping-list/saved-plan"),
    ("POST", r"/api/shopping-trips/\d+/reuse"),
    ("PUT", r"/api/debt-plan"),  # borç kapatma planı: aylık tutar ve sıralama (Aile birlikte planlar)
    ("POST", r"/api/debt-plan/commit"),  # planı başlat / yeniden oluştur (anlık görüntü)
    # garanti arşivi: görür ve ekler; düzenleme, silme ve belge ekleme/kaldırma yalnız kendi eklediği üründe (uçta denetlenir)
    ("POST", r"/api/warranties"), ("PATCH", r"/api/warranties/\d+"), ("DELETE", r"/api/warranties/\d+"),
    ("POST", r"/api/warranties/\d+/files"), ("DELETE", r"/api/warranties/\d+/files/\d+"),
    # Varlıklarım: görür ve ekler; varlık/kural düzenleme, silme, belge yalnız kendi eklediğinde; vadeyi ödendi / atla /
    # geri al her ortak vadede (kim ödedi kaydı) — app/assets.py uçta denetler
    ("POST", r"/api/assets"), ("PATCH", r"/api/assets/\d+"), ("DELETE", r"/api/assets/\d+"),
    ("POST", r"/api/assets/\d+/(restore|dispose|undispose|obligations|files)"),
    ("PATCH", r"/api/assets/\d+/obligations/\d+"), ("DELETE", r"/api/assets/\d+/obligations/\d+"),
    ("DELETE", r"/api/assets/\d+/files/\d+"),
    ("POST", r"/api/asset-dues/\d+/(pay|skip|unpay)"), ("PATCH", r"/api/asset-dues/\d+"),
    # Aşama 2: harcamayı araca bağlama yalnız görebildiği işlemde (app/asset_costs.py uçta denetler); toplu ekleme
    ("POST", r"/api/assets/links"), ("DELETE", r"/api/assets/links/\d+"), ("POST", r"/api/assets/plates/ignore"),
    ("POST", r"/api/assets/\d+/backfill"),
    ("POST", r"/api/settings/password"), ("PUT", r"/api/me/ui"), ("POST", r"/api/settings/tokens"), ("DELETE", r"/api/settings/tokens/\d+"),
]
MEMBER_CLOSED = ("/api/settings", "/api/admin", "/api/imports", "/api/templates", "/api/book/", "/api/rules",
                 "/api/bank-import", "/api/onboarding", "/api/mail", "/api/match-rules")
MEMBER_OPEN = ("/api/settings/password", "/api/settings/tokens", "/api/book/me", "/api/book/member-spend",
               "/api/book/leave", "/api/book/join/")  # ayrıl / davet önizleme: app/book_join.py
ENTRY_MEMBER_FIELDS = {"category", "subcategory", "note", "description", "counterparty", "location"}  # başkasının kaydında
EMPTY = {"hidden_cards": [], "hidden_accounts": [], "hide_fees": False, "hidden_pages": []}
ROLES = ("viewer", "editor", "full")
ROLE_LABELS = {"viewer": "Sadece görür", "editor": "Görür ve ekler", "full": "Tam yetki"}
# tam yetkili üyeye de kapalı: defterin yönetimi sahibindir
# /api/imports: yükleme geri alma ham satır farkıyla çalışır (gizli kart/hesap satırları dahil); listesi gizli kartın
# numarasını gösterir (güvenlik denetimi 18.11, O4). İstemciler bu ucu kullanmıyor.
FULL_CLOSED = ("/api/settings", "/api/admin", "/api/book/", "/api/imports")
# yetkisi ne olursa olsun kişinin kendi hesabıyla ilgili yazmalar
PERSONAL_WRITES = [("POST", r"/api/settings/password"), ("PUT", r"/api/me/ui"), ("POST", r"/api/settings/tokens"),
                   ("DELETE", r"/api/settings/tokens/\d+"), ("POST", r"/api/me/delete"), ("POST", r"/api/digest/dismiss"),
                   ("POST", r"/api/reminders/[^/]+/(snooze|dismiss)"),  # hatırlatma durumu kişiye özel
                   ("POST", r"/api/insights/(dismiss|restore)"),  # uyarı gizleme de kişiye özel
                   ("DELETE", r"/api/me/sessions/[\w-]+"), ("POST", r"/api/me/sessions/revoke-all"),  # kendi oturumları
                   ("POST", r"/api/push/(devices|test)"), ("DELETE", r"/api/push/devices"),  # kendi telefonu
                   ("PUT", r"/api/push/prefs"), ("PUT", r"/api/me/price-share"),  # fiyat paylaşımı kişinin kararı
                   ("PUT", r"/api/donations/reminder"),  # sadaka hatırlatmasının ritmi kişiye özel
                   ("POST", r"/api/book/leave"), ("POST", r"/api/book/join/[\w-]+"),  # üyelik kişinin kendi kararı
                   ("POST", r"/api/feedback"),  # "Sorun bildir": yöneticiye gider, deftere yazmaz
                   # destek yazışması ve ekstre bildirimi: bekleyen dosya ve tekrar denemesi kişinin KENDİ defterinde
                   # (app/support.own_space), ortak deftere yazmaz
                   ("POST", r"/api/support/(seen|report)"), ("POST", r"/api/support/pending/\d+/retry"),
                   ("DELETE", r"/api/support/pending/\d+")]
PERSONAL_WRITES.append(("POST", r"/api/incidents/client"))  # hata kaydı (app/incidents.py): deftere yazmaz
PERSONAL_WRITES.append(("POST", r"/api/kesif/seen"))  # görülen keşif kutlaması kişiye ait (app/kesif.py), deftere yazmaz


def member() -> dict | None:
    """İsteği yapan, ortak defteri açmış bir üye mi? (sahip, tek kullanıcılı kurulum ve "Benim" defteri: None)"""
    if _OWNER_VIEW.get():
        return None
    u = db.current_user()
    return u if u and u.get("member_of") and not u.get("own_book") else None


@contextmanager
def owner_view():
    """Bu blokta süzme yok (sahibin gördüğü tüm defter): defterin bütününe ait iç hesaplar için, ör. doğruluk denetimi.
    Sonucu üyeye ancak sayı olarak gidecek işlerde kullanılır; kayıt ayrıntısı üyeye ayrıca süzülür (integrity.details)."""
    token = _OWNER_VIEW.set(True)
    try:
        yield
    finally:
        _OWNER_VIEW.reset(token)


def in_owner_view() -> bool:
    """Şu an owner_view bloğunda mıyız (hesap önbelleği anahtarı: süzülmemiş sonuç üyeninkiyle karışmasın)."""
    return bool(_OWNER_VIEW.get())


def role(u: dict | None = None) -> str:
    u = u or member()
    r = (u or {}).get("book_role")
    return r if r in ROLES else "editor"


def _key(uid: int | None) -> str:
    return f"book:rules:{uid}" if uid else "book:rules"


def rules(uid: int | None = None, inherit: bool = True) -> dict:
    """uid verilirse o üyenin kuralları; kendine ait yoksa (inherit) ortak kurallar."""
    for key in ([_key(uid)] if uid else []) + (["book:rules"] if inherit or not uid else []):
        raw = db.get_setting(key)
        if raw:
            try:
                return {**EMPTY, **json.loads(raw)}
            except ValueError:
                break
    return dict(EMPTY)


def has_own_rules(uid: int) -> bool:
    return db.get_setting(_key(uid)) is not None


def set_rules(data: dict, uid: int | None = None) -> dict:
    r = {**rules(uid), **{k: v for k, v in data.items() if k in EMPTY}}
    r["hidden_pages"] = [p for p in r["hidden_pages"] if p in PAGES]
    db.set_setting(_key(uid), json.dumps(r, ensure_ascii=False))
    return r


def clear_rules(uid: int) -> None:
    """Üyenin kişiye özel kurallarını kaldır: ortak kurallara döner."""
    db.set_setting(_key(uid), None)


def active() -> dict | None:
    """Üye isteğinde uygulanacak kurallar (kişiye özel ya da ortak); sahip için None (her şeyi görür)."""
    m = member()
    return rules(m["id"]) if m else None


# ---------------------------------------------------------------- erişim (middleware)

def denied(method: str, path: str) -> str | None:
    """Üye bu isteği yapabilir mi? Yapamıyorsa nedeni. ("Benim" defterinde çağrılmaz.)"""
    rl = role()
    closed = FULL_CLOSED if rl == "full" else MEMBER_CLOSED
    if any(path.startswith(p) for p in MEMBER_OPEN):
        pass
    elif any(path.startswith(p) for p in closed):
        return "Bu bölüm defter sahibine ait"
    m = member()
    r = rules(m["id"]) if m else rules()
    for page in r["hidden_pages"]:
        if path not in PAGE_OPEN and any(path.startswith(p) for p in PAGES.get(page, ())):
            return "Bu sayfa ortak defterde kapalı"
    if re.fullmatch(r"/api/entries/\d+/candidates", path):  # eşleştirme adayları ham kart işlemlerinden gelir
        return "Bu işlemi defter sahibi yapabilir"
    if path.startswith("/api/net-worth/at") and (r["hidden_accounts"] or r["hidden_cards"]):
        return "Geçmiş net durum ortak defterde kapalı"  # geçmiş bakiyeler tüm hesaplardan hesaplanır
    if method in ("GET", "HEAD", "OPTIONS") or path == "/api/auth/logout":
        return None
    if any(method == mt and re.fullmatch(p, path) for mt, p in PERSONAL_WRITES):
        return None
    if rl == "viewer":
        return "Bu defterde sadece görüntüleme yetkin var"
    if rl == "full":
        return None
    if not any(method == mt and re.fullmatch(p, path) for mt, p in MEMBER_WRITES):
        return "Bu işlemi defter sahibi yapabilir"
    return None


# ---------------------------------------------------------------- süzgeçler (db okuma fonksiyonları çağırır)

def _hidden_last4(r: dict) -> set[str]:
    return {c[-4:] for c in r["hidden_cards"]}


def filter_statements(rows: list[dict]) -> list[dict]:
    r = active()
    if not r:
        return rows
    hidden = set(r["hidden_cards"])
    return [s for s in rows if s["card_no"] not in hidden]


def filter_card_txns(rows: list[dict]) -> list[dict]:
    r = active()
    if not r:
        return rows
    hidden = set(r["hidden_cards"])
    return [t for t in rows if t.get("account") not in hidden and not t.get("hidden")
            and not (r["hide_fees"] and t.get("txn_type") == "faiz_ucret")]


def filter_entries(rows: list[dict]) -> list[dict]:
    r = active()
    if not r:
        return rows
    accs, last4 = set(r["hidden_accounts"]), _hidden_last4(r)
    return [e for e in rows if not e.get("hidden") and e.get("account_id") not in accs
            and not (e.get("payment") == "kredi_karti" and e.get("card_last4") in last4)]


def filter_card_payments(rows: list[dict]) -> list[dict]:
    """Hesaptan yapılan kart ödemeleri: gizli kartın ya da gizli hesabın ödemesi görünmez."""
    r = active()
    if not r:
        return rows
    last4 = _hidden_last4(r)
    with db.connect() as c:
        names = {n for (n,) in c.execute(f"SELECT name FROM accounts WHERE id IN ({','.join('?' * len(r['hidden_accounts']))})",
                                         r["hidden_accounts"])} if r["hidden_accounts"] else set()
    from app.bank_import import short_bank

    return [p for p in rows if p.get("card_last4") not in last4 and short_bank(p.get("account") or "") not in names]


def filter_accounts(rows: list[dict]) -> list[dict]:
    r = active()
    if not r:
        return rows
    accs = set(r["hidden_accounts"])
    return [a for a in rows if a["id"] not in accs]


def hide_fees() -> bool:
    r = active()
    return bool(r and r["hide_fees"])


def can_see_entry(entry_id: int) -> bool:
    with db.connect() as c:
        e = c.execute("SELECT * FROM entries WHERE id = ?", (entry_id,)).fetchone()
    return bool(e) and bool(filter_entries([dict(e)]))


def can_see_txn(txn_id: int) -> bool:
    return any(t["id"] == txn_id for t in db.card_transactions(include_deleted=True))


def can_see_statement(sid: int) -> bool:
    with db.connect() as c:
        s = c.execute("SELECT * FROM statements WHERE id = ?", (sid,)).fetchone()
    return bool(s) and bool(filter_statements([dict(s)]))


def can_see_account(aid: int) -> bool:
    r = active()
    return not r or aid not in set(r["hidden_accounts"])


HIDDEN_ACCOUNT_LABEL = "Gizli hesap"  # üyeye gizli hesabın adı yerine (kumbara, net durum)
HIDDEN_TRANSFER_LABEL = "Gizli hesapla aktarım"  # karşı bacağı gizli hesapta olan aktarımın açıklaması yerine


def hidden_account_ids() -> set[int]:
    r = active()
    return set(r["hidden_accounts"]) if r else set()


def hidden_account_names() -> set[str]:
    """Üyeye gizli hesapların adları (sahip için boş): yanıttan ad süzmek için."""
    ids = sorted(hidden_account_ids())
    if not ids:
        return set()
    with db.connect() as c:
        return {n for (n,) in c.execute(f"SELECT name FROM accounts WHERE id IN ({','.join('?' * len(ids))})", ids) if n}


def _own_leg_hidden(o: dict, ids: set[int], names: set[str]) -> bool:
    """Hesabı biliniyorsa (account_id) ona göre; bilinmiyorsa dökümün banka adı gizli hesabın adıysa gizli."""
    from app.bank_import import short_bank

    if o.get("account_id") is not None:
        return o["account_id"] in ids
    acc = (o.get("account") or "").strip()
    return bool(acc) and (acc in names or short_bank(acc) in names)


def filter_own_transfers(rows: list[dict]) -> list[dict]:
    """Kendi hesapları arası aktarım bacakları: gizli hesabın bacağı üyeye görünmez (güvenlik denetimi 18.11, O6).
    Karşı bacağı gizli olan görünür bacak kalır (görünen hesabın parası) ama açıklaması, dekontu ve banka metni
    gizli hesabı anlatabileceğinden maskelenir."""
    ids = hidden_account_ids()
    if not ids:
        return rows
    names = hidden_account_names()
    hidden_pairs = {o.get("pair_id") for o in rows if o.get("pair_id") is not None and _own_leg_hidden(o, ids, names)}
    out = []
    for o in rows:
        if _own_leg_hidden(o, ids, names):
            continue
        if o.get("pair_id") in hidden_pairs:
            o = {**o, "description": HIDDEN_TRANSFER_LABEL, "receipt_file": None, "raw": None, "ref": None, "note": None}
        out.append(o)
    return out


def can_see_own_transfer(tid: int) -> bool:
    """Aktarımın iki bacağı da görünürse (dekont iki bacağa ortak: biri gizliyse dekont da gizli, O5)."""
    with db.connect() as c:
        r = c.execute("SELECT * FROM own_transfers WHERE id = ?", (tid,)).fetchone()
        if not r:
            return True  # yok: uç kendi 404'ünü verir
        legs = [dict(x) for x in c.execute("SELECT * FROM own_transfers WHERE pair_id = ?", (r["pair_id"],))] \
            if r["pair_id"] is not None else [dict(r)]
    return len(filter_own_transfers(legs)) == len(legs)


def entry_sql(alias: str = "e") -> tuple[str, list]:
    """filter_entries'in SQL karşılığı (toplama sorguları için): " AND …" ve argümanları; sahipte ("", [])."""
    r = active()
    if not r:
        return "", []
    parts, args = [f"COALESCE({alias}.hidden, 0) = 0"], []
    if r["hidden_accounts"]:
        parts.append(f"({alias}.account_id IS NULL OR {alias}.account_id NOT IN ({','.join('?' * len(r['hidden_accounts']))}))")
        args += list(r["hidden_accounts"])
    last4 = sorted(_hidden_last4(r))
    if last4:
        parts.append(f"NOT (COALESCE({alias}.payment, '') = 'kredi_karti' AND COALESCE({alias}.card_last4, '') "
                     f"IN ({','.join('?' * len(last4))}))")
        args += last4
    return " AND " + " AND ".join(parts), args


CAN_SEE = {"entry": can_see_entry, "txn": can_see_txn, "card": can_see_txn, "statement": can_see_statement,
           "account": can_see_account, "own_transfer": can_see_own_transfer}
# yoldaki id → nesne türü. Bu uçlardaki her istek (okuma ve yazma) üyenin göremediği nesnede 404 alır; uç kendi
# kontrolünü unutsa da (ör. gizli kaydı id ile silmek) middleware'de durur.
PATH_TARGETS = [
    (re.compile(r"/api/entries/(\d+)(?:/.*)?"), "entry"),
    (re.compile(r"/api/card-transactions/(\d+)(?:/.*)?"), "txn"),
    (re.compile(r"/api/statements/(\d+)(?:/.*)?"), "statement"),
    (re.compile(r"/api/accounts/(\d+)(?:/.*)?"), "account"),
    (re.compile(r"/api/own-transfers/(\d+)(?:/.*)?"), "own_transfer"),
    (re.compile(r"/api/(?:splits|donations/mark)/(entry|card)/(\d+)"), None),  # tür yolda
]


def visible(kind: str, oid: int | None) -> bool:
    """Üye bu nesneyi görebilir mi? (sahip ve "Benim" defteri: her zaman; id yoksa denetlenecek bir şey yok)"""
    if oid is None or not member():
        return True
    return CAN_SEE[kind](int(oid))


def hidden_target(path: str) -> bool:
    """Yol, üyenin göremediği (gizli kart/hesap, gizli işaretli) bir nesneyi mi gösteriyor?"""
    for rx, kind in PATH_TARGETS:
        m = rx.fullmatch(path)
        if m:
            k, oid = (m.group(1), m.group(2)) if kind is None else (kind, m.group(1))
            return not visible(k, int(oid))
    return False


def filter_rules(rules_: list[dict]) -> list[dict]:
    """Kategori kuralları satıcı adından öğrenilir (ör. gizli kartta sık geçen mağaza). Üyeye, yalnız göremediği
    işlemlerle eşleşen kural gösterilmez: hem gizli kartta hem görünen yerde geçen kural kalır."""
    if not active():
        return rules_
    from app.textnorm import normalize

    with db.connect() as c:
        txns = [dict(r) for r in c.execute(
            "SELECT t.id, t.description, t.hidden, t.txn_type, s.card_no AS account FROM transactions t "
            "JOIN statements s ON s.id = t.statement_id")]
        ents = [dict(r) for r in c.execute("SELECT * FROM entries")]
    seen_t = {t["id"] for t in filter_card_txns(txns)}
    seen_e = {e["id"] for e in filter_entries(ents)}
    shown = [normalize(t["description"] or "") for t in txns if t["id"] in seen_t]
    shown += [normalize(e["description"] or "") for e in ents if e["id"] in seen_e]
    secret = [normalize(t["description"] or "") for t in txns if t["id"] not in seen_t]
    secret += [normalize(e["description"] or "") for e in ents if e["id"] not in seen_e]
    if not secret:
        return rules_

    def hits(pattern, texts):  # kullanıcı deseni: süre sınırlı, güvensizse eşleşmez (app/saferegex.py)
        return any(saferegex.search(pattern, t) for t in texts)

    out = []
    for r in rules_:
        if hits(r["pattern"], secret) and not hits(r["pattern"], shown):
            continue
        out.append(r)
    return out


def people() -> list[dict]:
    """Defterdeki kişiler (sahip + üyeler): kayıtlarda "kim ekledi" baş harfi için."""
    from app import system

    u = db.current_user()
    if not u:
        return []
    owner_id = u.get("member_of") or u["id"]
    owner = system.user(owner_id)
    out = [owner] if owner else []
    out += system.members(owner_id)
    return [{"id": p["id"], "name": p["username"].split("@")[0], "owner": p["id"] == owner_id,
             "role": None if p["id"] == owner_id else role(p)} for p in out]


def shared_people() -> list[dict]:
    """Ortak defterdeki kişiler (sahip + üyeler, en az iki kişi); tek kişilik defterde ya da üyenin "Benim" defterinde
    boş liste: kişi başı kırılım (Kim ne harcadı, ortak bütçe) yalnız ortak defterde."""
    u = db.current_user()
    if not u or u.get("own_book"):
        return []
    ppl = people()
    return ppl if len(ppl) > 1 else []


def info() -> dict:
    """Arayüz için: bu kullanıcı üye mi, hangi defter açık, yetkisi, neler kapalı, defterdeki kişiler."""
    u = db.current_user()
    if not u or not u.get("member_of"):
        ppl = people() if u else []
        return {"member": False, "me": u["id"] if u else None, "people": ppl if len(ppl) > 1 else []}
    from app import system

    owner = system.user(u["member_of"]) or {}
    base = {"member": True, "me": u["id"], "owner": owner.get("username"), "role": role(u), "role_label": ROLE_LABELS[role(u)],
            "book": "kendi" if u.get("own_book") else "ortak", "can_switch": True, "people": people()}
    if u.get("own_book"):
        return {**base, "hidden_pages": [], "hide_fees": False}
    r = rules(u["id"])
    return {**base, "hidden_pages": r["hidden_pages"], "hide_fees": r["hide_fees"]}
