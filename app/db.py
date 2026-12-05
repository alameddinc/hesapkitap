"""SQLite katmanı. Tek dosya: data/ekstre.db"""
import hashlib
import os
import re
import sqlite3
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict
from datetime import date, timedelta

from app import money
from app.categorize import DEFAULT_RULES, RULES_VERSION, categorize, categorize_sub
from app.parsers.base import Statement

DB_PATH = os.environ.get("EKSTRE_DB", os.path.join(os.path.dirname(__file__), "..", "data", "ekstre.db"))
UPLOAD_DIR = os.path.join(os.path.dirname(os.path.abspath(DB_PATH)), "uploads")
BILL_DIR = os.path.join(os.path.dirname(os.path.abspath(DB_PATH)), "bills")

SCHEMA = """
CREATE TABLE IF NOT EXISTS statements (
    id INTEGER PRIMARY KEY,
    file_hash TEXT UNIQUE NOT NULL,
    filename TEXT,
    bank TEXT NOT NULL,
    card_no TEXT NOT NULL,
    period_end DATE NOT NULL,
    due_date DATE,
    total_debt REAL,
    min_payment REAL,
    credit_limit REAL,
    previous_balance REAL,
    period_activity REAL,
    interest_fees REAL,
    payments REAL,
    next_period_end DATE,
    next_due_date DATE,
    uploaded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (bank, card_no, period_end)
);
CREATE TABLE IF NOT EXISTS transactions (
    id INTEGER PRIMARY KEY,
    statement_id INTEGER NOT NULL REFERENCES statements(id) ON DELETE CASCADE,
    txn_date DATE NOT NULL,
    description TEXT NOT NULL,
    amount REAL NOT NULL,
    txn_type TEXT NOT NULL,
    card TEXT,
    card_holder TEXT,
    orig_amount REAL,
    orig_currency TEXT,
    installment_no INTEGER,
    installments_left INTEGER,
    installment_left_amount REAL,
    points INTEGER,
    category TEXT,
    category_manual INTEGER DEFAULT 0,
    note TEXT,
    is_deleted INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_txn_stmt ON transactions(statement_id);
-- Faturalar (elektrik, internet, telefon...). Ödenince entries'e gider olarak düşer.
CREATE TABLE IF NOT EXISTS bills (
    id INTEGER PRIMARY KEY,
    provider TEXT NOT NULL,          -- kurum: Enerjisa, Türk Telekom...
    description TEXT,                -- dönem / abone no
    amount REAL NOT NULL CHECK (amount >= 0),
    due_date DATE NOT NULL,
    category TEXT,
    note TEXT,
    file_name TEXT,                  -- data/bills/ altındaki dosya
    paid_at DATE,
    paid_amount REAL,
    entry_id INTEGER REFERENCES entries(id) ON DELETE SET NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
-- Abonelik durumu (işyeri adına göre; merchant_name() çıktısı)
CREATE TABLE IF NOT EXISTS subscription_state (
    merchant TEXT PRIMARY KEY,
    status TEXT NOT NULL CHECK (status IN ('aktif', 'iptal', 'dusuruldu')),
    changed_at DATE NOT NULL,
    new_amount REAL,               -- paket düşürüldüyse yeni aylık tutar
    note TEXT
);
-- Kısma hedefleri: bir kategori ya da işyeri için aylık hedef
CREATE TABLE IF NOT EXISTS savings_goals (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('category', 'merchant')),
    name TEXT NOT NULL,
    baseline REAL NOT NULL,        -- hedef konduğundaki aylık harcama
    target REAL NOT NULL CHECK (target >= 0),
    start_month TEXT NOT NULL,     -- YYYY-MM
    note TEXT,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
-- Sabit kalemin belirli bir ay için planlanan tutarı (ör. brüt maaşta her ay değişen net)
CREATE TABLE IF NOT EXISTS recurring_overrides (
    recurring_id INTEGER NOT NULL REFERENCES recurring(id) ON DELETE CASCADE,
    month TEXT NOT NULL,
    amount REAL NOT NULL CHECK (amount >= 0),
    PRIMARY KEY (recurring_id, month)
);
-- Maaş değişiklikleri (zam, iş değişikliği): o dönemden itibaren geçerli brüt. Eski aylar eski brütle kalır.
-- Sabit kalemin tutar değişikliği (kira artışı, aidat zammı): o aydan itibaren yeni tutar; geçmiş aylar eskisiyle kalır
CREATE TABLE IF NOT EXISTS recurring_changes (
    id INTEGER PRIMARY KEY,
    recurring_id INTEGER NOT NULL REFERENCES recurring(id) ON DELETE CASCADE,
    from_month TEXT NOT NULL,
    amount REAL NOT NULL CHECK (amount >= 0),
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS salary_changes (
    id INTEGER PRIMARY KEY,
    recurring_id INTEGER NOT NULL REFERENCES recurring(id) ON DELETE CASCADE,
    from_month TEXT NOT NULL,          -- dönem (YYYY-MM), uygulamadaki ay seçicisiyle aynı
    gross REAL NOT NULL CHECK (gross >= 0),
    reason TEXT NOT NULL DEFAULT 'zam' CHECK (reason IN ('zam', 'is_degisikligi')),
    reset_cum INTEGER NOT NULL DEFAULT 0,   -- yeni işveren vergi matrahını sıfırdan başlattı
    pay_day INTEGER,                   -- yeni maaş günü (iş değişikliği)
    employer TEXT,                     -- banka açıklamasında geçen yeni işveren adı (eşleştirme için)
    note TEXT,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
-- İşyeri takma adları: ekstredeki resmi unvan → marka (ör. NEW TASTE GIDA → ESPRESSOLAB). Fişten öğrenilir.
CREATE TABLE IF NOT EXISTS merchant_aliases (
    source TEXT PRIMARY KEY,   -- merchant_name(resmi unvan)
    display TEXT NOT NULL      -- merchant_name(marka)
);
-- Kendi hesapları arası aktarımlar (gelir/gider sayılmaz; Transferler panelinde görünür)
CREATE TABLE IF NOT EXISTS own_transfers (
    id INTEGER PRIMARY KEY,
    transfer_date DATE NOT NULL,
    amount REAL NOT NULL,            -- giren +, çıkan −
    account TEXT,                    -- dökümün bankası
    description TEXT,
    import_hash TEXT UNIQUE
);
-- Hesaptan yapılan kart ödemeleri (gider sayılmaz; ekstresi yüklenmemiş kartı fark etmek için tutulur)
CREATE TABLE IF NOT EXISTS card_payments (
    id INTEGER PRIMARY KEY,
    pay_date DATE NOT NULL,
    amount REAL NOT NULL,
    card_last4 TEXT,
    account TEXT,
    description TEXT,
    import_hash TEXT UNIQUE
);
-- Borç / alacak defteri: gelir/gider toplamlarını etkilemez, sadece kim kime ne borçlu takibi.
-- Birim TL, döviz, altın ya da serbest metin olabilir (ör. TRY, USD, GRAM_ALTIN, CEYREK_ALTIN, "22 ayar bilezik").
CREATE TABLE IF NOT EXISTS debts (
    id INTEGER PRIMARY KEY,
    person TEXT NOT NULL,
    direction TEXT NOT NULL CHECK (direction IN ('borc', 'alacak')),  -- borc: ben ona borçluyum
    asset TEXT NOT NULL DEFAULT 'TRY',
    amount REAL NOT NULL CHECK (amount > 0),
    paid_amount REAL NOT NULL DEFAULT 0,
    debt_date DATE NOT NULL,
    due_date DATE,
    note TEXT,
    settled_at DATE,
    settled_entry_id INTEGER,          -- (eski) kapatan hareket; artık debt_payments.entry_id
    given_entry_id INTEGER,            -- parayı verdiğim/aldığım banka hareketi (varsa)
    written_off_at DATE,               -- "vazgeçtim": kalan o gün gider (alacak) / gelir (borç) olur
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
-- Borç ödemeleri / tahsilatları (kısmi olabilir). entry_id: bunu karşılayan banka hareketi ya da elle kayıt
CREATE TABLE IF NOT EXISTS debt_payments (
    id INTEGER PRIMARY KEY,
    debt_id INTEGER NOT NULL REFERENCES debts(id) ON DELETE CASCADE,
    amount REAL NOT NULL CHECK (amount > 0),
    paid_at DATE NOT NULL,
    entry_id INTEGER
);
-- E-posta otomasyonu günlüğü: her mail bir kez işlenir (Message-ID)
CREATE TABLE IF NOT EXISTS mail_log (
    message_id TEXT PRIMARY KEY,
    received_at TEXT,
    sender TEXT,
    subject TEXT,
    kind TEXT,            -- pdf | bildirim | diger | -
    status TEXT,          -- ok | skip | error
    detail TEXT,
    processed_at TEXT DEFAULT CURRENT_TIMESTAMP
);
-- Alt kalemler: bir harcamanın bir kısmı başka kategoride (ör. market fişindeki sigara). Ana kayıt kalan tutarla sayılır.
CREATE TABLE IF NOT EXISTS splits (
    id INTEGER PRIMARY KEY,
    entry_id INTEGER REFERENCES entries(id) ON DELETE CASCADE,
    txn_id INTEGER REFERENCES transactions(id) ON DELETE CASCADE,
    amount REAL NOT NULL CHECK (amount > 0),
    category TEXT NOT NULL,
    description TEXT,
    origin TEXT NOT NULL DEFAULT 'manual',   -- manual | kural | ai
    CHECK ((entry_id IS NULL) <> (txn_id IS NULL))
);
-- Fiş satırları: ürün fiyat takibi (kişisel enflasyon). Kayıt silinince satırları da gider.
CREATE TABLE IF NOT EXISTS receipt_items (
    id INTEGER PRIMARY KEY,
    entry_id INTEGER REFERENCES entries(id) ON DELETE CASCADE,
    purchased_at DATE NOT NULL,
    merchant TEXT,
    name TEXT NOT NULL,
    product_key TEXT NOT NULL,         -- normalize edilmiş ad: aynı ürün farklı fişlerde eşleşsin
    qty REAL NOT NULL DEFAULT 1,
    amount REAL NOT NULL,
    unit_price REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_receipt_items_key ON receipt_items(product_key);
-- Birikim hedefleri: "Haziran'a kadar 100 bin". İlerleme = hedef konduğu dönemden beri eldeki paradaki artış.
CREATE TABLE IF NOT EXISTS saving_targets (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    amount REAL NOT NULL CHECK (amount > 0),
    deadline DATE NOT NULL,
    start_month TEXT NOT NULL,
    already REAL NOT NULL DEFAULT 0,        -- hedefe başlarken zaten ayrılmış tutar
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
-- Kumbara: bir hedef için ayrılan para. Para hesapta/cepte durmaya devam eder (toplam servet değişmez) ama
-- "serbest" bakiyeden düşer; böylece harcanabilecek gerçek tutar görünür.
CREATE TABLE IF NOT EXISTS jars (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    goal REAL CHECK (goal IS NULL OR goal > 0),
    deadline DATE,
    account_id INTEGER REFERENCES accounts(id) ON DELETE SET NULL,  -- paranın durduğu hesap (bilgi)
    monthly REAL CHECK (monthly IS NULL OR monthly > 0),            -- her ay otomatik ayrılan
    auto_day INTEGER CHECK (auto_day IS NULL OR auto_day BETWEEN 1 AND 28),
    last_auto TEXT,                                                 -- son otomatik ayrılan ay (YYYY-MM)
    note TEXT,
    closed_at DATE,                                                 -- hedefe ulaşıldı / harcandı: ayrılan serbest kalır
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS jar_moves (
    id INTEGER PRIMARY KEY,
    jar_id INTEGER NOT NULL REFERENCES jars(id) ON DELETE CASCADE,
    move_date DATE NOT NULL,
    amount REAL NOT NULL CHECK (amount <> 0),   -- + yatır, − çek
    note TEXT,
    auto INTEGER NOT NULL DEFAULT 0
);
-- Kumbara katılımcıları (yetenek kumbara_shares): bir kumbaraya birden çok kişi düzenli para atar (ör. kardeşler annesi
-- için). Kişi defterdeki bir kullanıcı (user_id; ad o anki adın kopyası) ya da uygulamayı kullanmayan biri (yalnız ad).
-- Aylık pay: share elle verilmişse o, yoksa kalan aylık tutar eşit bölünür (app/jar_shares.py). Çıkarılan kişinin
-- geçmişi kalır (removed_at); katkıları jar_moves.person_id ile bağlıdır.
CREATE TABLE IF NOT EXISTS jar_people (
    id INTEGER PRIMARY KEY,
    jar_id INTEGER NOT NULL REFERENCES jars(id) ON DELETE CASCADE,
    user_id INTEGER,
    name TEXT NOT NULL,
    share REAL CHECK (share IS NULL OR share > 0),
    sort INTEGER NOT NULL DEFAULT 0,
    removed_at DATE,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
-- Tarihli pay (kumbara_shares_v2): kişinin elle payı (person_id) ya da kumbaranın ayda toplamı (person_id NULL)
-- "from_month'tan itibaren"; geçmiş aylar o ayki payla hesaplanır. from_month '0000-00': ilk değişiklikten önceki değer.
-- share NULL: kişide eşit böl, toplamda hedeften.
CREATE TABLE IF NOT EXISTS jar_share_changes (
    id INTEGER PRIMARY KEY,
    jar_id INTEGER NOT NULL REFERENCES jars(id) ON DELETE CASCADE,
    person_id INTEGER REFERENCES jar_people(id) ON DELETE CASCADE,
    from_month TEXT NOT NULL,
    share REAL,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
-- "Bu ay yok" (muaf): kişinin o ayki payı 0; geçmişte tam sayılır, eksiği devretmez
CREATE TABLE IF NOT EXISTS jar_exempt (
    id INTEGER PRIMARY KEY,
    jar_id INTEGER NOT NULL REFERENCES jars(id) ON DELETE CASCADE,
    person_id INTEGER NOT NULL REFERENCES jar_people(id) ON DELETE CASCADE,
    month TEXT NOT NULL,
    UNIQUE (person_id, month)
);
-- Kalem kuralları: fişteki satırda bu kelimelerden biri geçerse o satır bu kategoriye ayrılır
CREATE TABLE IF NOT EXISTS item_rules (
    id INTEGER PRIMARY KEY,
    keywords TEXT NOT NULL,                  -- virgülle: "sigara, marlboro, parliament"
    category TEXT NOT NULL,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
-- Hesaplar (tampon): her hesabın son bilinen bakiyesi. Döküm yüklenince kendiliğinden güncellenir; nakit/diğer elle.
CREATE TABLE IF NOT EXISTS accounts (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL DEFAULT 'banka',      -- banka | nakit | diger
    balance REAL NOT NULL DEFAULT 0,
    as_of DATE,
    source TEXT NOT NULL DEFAULT 'elle',     -- dokum | elle
    updated_at TEXT DEFAULT CURRENT_TIMESTAMP
);
-- Kişi bazında ayar: kategori ve borç takibi
CREATE TABLE IF NOT EXISTS counterparties (
    name TEXT PRIMARY KEY,
    category TEXT,
    track_debt INTEGER NOT NULL DEFAULT 0,
    note TEXT
);
-- Alt kategoriler (kullanıcı tanımlı, defter başına): ana kategoriye bağlı ad listesi. İşlem/kayıt/kural `category`
-- sütununda ana kategori kalır (bütçe, istatistik, eski istemci bozulmaz); alt kategori ayrı `subcategory` sütununda.
-- Aynı ad farklı ana kategorilerin altında (ana kategoriyle aynı adla da) olabilir.
CREATE TABLE IF NOT EXISTS subcategories (
    id INTEGER PRIMARY KEY,
    category TEXT NOT NULL,
    name TEXT NOT NULL,
    position INTEGER NOT NULL DEFAULT 0,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (category, name)
);
-- Kategori bazında aylık harcama limiti
CREATE TABLE IF NOT EXISTS budgets (
    category TEXT PRIMARY KEY,
    monthly_limit REAL NOT NULL CHECK (monthly_limit > 0)
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT
);
-- Idempotency-Key: aynı yazma isteği (ağ zaman aşımı sonrası tekrar) ikinci kez işlenmez, ilk yanıt döner (24 saat)
CREATE TABLE IF NOT EXISTS idempotency (
    key TEXT PRIMARY KEY,          -- "<kullanıcı id>:<istemci anahtarı>"
    fingerprint TEXT NOT NULL,     -- sha256(yöntem + yol + sorgu + gövde)
    state TEXT NOT NULL,           -- running | done
    status INTEGER,
    body BLOB,
    content_type TEXT,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS rules (
    id INTEGER PRIMARY KEY,
    pattern TEXT NOT NULL,
    category TEXT NOT NULL,
    priority INTEGER NOT NULL DEFAULT 100
);
-- Elle girilen gelir/giderler (maaş, kira, psikolog...). Gelecek tarihli olanlar planlamaya girer.
CREATE TABLE IF NOT EXISTS entries (
    id INTEGER PRIMARY KEY,
    entry_date DATE NOT NULL,
    month TEXT NOT NULL,            -- YYYY-MM
    description TEXT NOT NULL,
    amount REAL NOT NULL CHECK (amount >= 0),
    kind TEXT NOT NULL CHECK (kind IN ('gelir', 'gider')),
    category TEXT,
    note TEXT,
    recurring_id INTEGER REFERENCES recurring(id) ON DELETE SET NULL,
    skipped INTEGER NOT NULL DEFAULT 0,  -- tekrarlayan kalem bu ay olmadı
    payment TEXT,                        -- kredi_karti | nakit | havale
    import_hash TEXT,                    -- banka hesap hareketinden geldiyse parmak izi (tekrarı önler)
    counterparty TEXT,                   -- havale/FAST karşı tarafı (kişi)
    linked_txn_id INTEGER REFERENCES transactions(id) ON DELETE SET NULL,  -- ekstredeki karşılığı
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS ix_entries_month ON entries(month);
-- Her ay tekrarlayan kalemler (maaş, kira, aidat...)
-- Saklanan dosyaların dizini (alan sınırı, temizlik, dışa aktarma). legacy=1: bu dizinden önce yazılmış, kendiliğinden silinmez
CREATE TABLE IF NOT EXISTS stored_files (
    kind TEXT NOT NULL,              -- uploads | bills | receipts | statements-bank (app/storage.py)
    name TEXT NOT NULL,              -- <hash>.<uzantı>
    size INTEGER NOT NULL,
    legacy INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (kind, name)
);
-- İçe aktarılan hesap dökümü dosyaları (entries.bank_doc_id bunu gösterir)
CREATE TABLE IF NOT EXISTS bank_documents (
    id INTEGER PRIMARY KEY,
    file_name TEXT NOT NULL,         -- statements-bank/<sha256>.<uzantı>; alan sınırı aşıldıysa dosya yok (stored = 0)
    filename TEXT,                   -- kullanıcının yüklediği dosyanın adı
    bank TEXT,
    account_id INTEGER,
    size INTEGER,
    stored INTEGER NOT NULL DEFAULT 1,
    uploaded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
-- Eşitleme (app/sync.py): elle girilen kayıt ↔ dökümdeki/ekstredeki satır. Elle girilen kayıt kalır, banka satırının
-- bilgisi ona bağlanır; geri almak için önceki hali (prev) ve dökümden gelen kaydın kendisi (other) saklanır.
CREATE TABLE IF NOT EXISTS entry_matches (
    entry_id INTEGER PRIMARY KEY REFERENCES entries(id) ON DELETE CASCADE,
    source TEXT NOT NULL,            -- dokum | ekstre
    how TEXT NOT NULL,               -- otomatik | onay | kural | elle
    import_hash TEXT,                -- dökümdeki satırın parmak izi (source = dokum)
    txn_id INTEGER,                  -- ekstredeki satır (source = ekstre)
    bank_date DATE,
    bank_desc TEXT,
    bank_amount REAL,
    balance REAL,                    -- satırdan sonraki hesap bakiyesi (biliniyorsa)
    account_id INTEGER,
    rule_id INTEGER,
    prev TEXT,                       -- JSON: elle girilen kaydın eşleşmeden önceki alanları
    other TEXT,                      -- JSON: dökümden gelen kayıt / kart satırının eski alanları
    created_by INTEGER,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
-- Kullanıcının elle girdiği kart limiti (ekstreden okunamayan bankalar, limit artışı): ekstredeki limitin önüne geçer
CREATE TABLE IF NOT EXISTS card_limits (
    card_no TEXT PRIMARY KEY,        -- ekstrenin ana kart numarası (statements.card_no)
    credit_limit REAL NOT NULL,
    updated_at TEXT DEFAULT CURRENT_TIMESTAMP
);
-- Ortak defter (Aile, "Kim ne harcadı"): kartı kullanan kişi. Bu kartın ekstre satırları o kişinin harcaması sayılır
CREATE TABLE IF NOT EXISTS card_spenders (
    card_no TEXT PRIMARY KEY,        -- ekstrenin ana kart numarası (statements.card_no)
    user_id INTEGER NOT NULL,        -- defterdeki kişi (defterden ayrılırsa satırlar yine Ortak'a düşer)
    updated_at TEXT DEFAULT CURRENT_TIMESTAMP
);
-- Kayıtta "kim harcadı" elle seçimi: otomatik kuralın (ekleyen, kart sahibi) önüne geçer. user_id NULL = açıkça Ortak.
-- source: manual (entries.id) | card (transactions.id) | recurring (recurring.id: sabit kalemin her ayı)
CREATE TABLE IF NOT EXISTS spender_overrides (
    source TEXT NOT NULL,
    ref_id INTEGER NOT NULL,
    user_id INTEGER,
    updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (source, ref_id)
);
-- "Bunlar farklı": bir daha sorulmaz, kendiliğinden de birleşmez. other: h:<import_hash> | t:<txn_id>
CREATE TABLE IF NOT EXISTS match_rejects (
    entry_id INTEGER NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
    other TEXT NOT NULL,
    created_by INTEGER,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (entry_id, other)
);
-- Öğrenilen eşleşme kuralları: dökümdeki kalıp ↔ elle yazılan açıklama; RULE_HITS onaydan sonra kendiliğinden birleşir
CREATE TABLE IF NOT EXISTS match_rules (
    id INTEGER PRIMARY KEY,
    source TEXT NOT NULL DEFAULT 'dokum',   -- dokum | ekstre
    pattern TEXT NOT NULL,                  -- işyeri adı (merchant_name) ya da "KISI:<ad>"
    entry_key TEXT NOT NULL,                -- elle girilen açıklama (normalize)
    bank_label TEXT,                        -- gösterim: dökümdeki yazılış
    entry_label TEXT,                       -- gösterim: elle yazılan açıklama
    category TEXT,
    hits INTEGER NOT NULL DEFAULT 1,
    used INTEGER NOT NULL DEFAULT 0,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (source, pattern, entry_key)
);
-- "Bu döküm X hesabına mı ait?" sorusuna "ayrı hesap" cevabı (a: dökümden açılan, b: elle açılan)
CREATE TABLE IF NOT EXISTS account_separate (
    a INTEGER NOT NULL,
    b INTEGER NOT NULL,
    PRIMARY KEY (a, b)
);
CREATE TABLE IF NOT EXISTS recurring (
    id INTEGER PRIMARY KEY,
    description TEXT NOT NULL,
    amount REAL NOT NULL CHECK (amount >= 0),
    kind TEXT NOT NULL CHECK (kind IN ('gelir', 'gider')),
    category TEXT,
    day_of_month INTEGER NOT NULL DEFAULT 1,
    start_month TEXT NOT NULL,      -- YYYY-MM
    end_month TEXT,                 -- YYYY-MM, NULL = süresiz
    note TEXT,
    gross_amount REAL               -- brüt maaş: net her ay vergi dilimine göre hesaplanır
);
-- Alışveriş listesi (app/shopping.py): ortak defterde herkes aynı listeyi görür
CREATE TABLE IF NOT EXISTS shopping_list (
    id INTEGER PRIMARY KEY,
    text TEXT NOT NULL,
    group_key TEXT,                 -- ürün grubu (app/product_groups.py), çözülemezse NULL
    qty REAL NOT NULL DEFAULT 1 CHECK (qty > 0),
    done INTEGER NOT NULL DEFAULT 0,
    added_by INTEGER,               -- ekleyen kullanıcı (ortak defter)
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    done_at TIMESTAMP,
    pinned_key TEXT                 -- kişinin seçtiği boy ("sut|500ml"); boşsa metinden / en yaygın boy
);
-- Kaydedilen plan ("Bu planla git"; app/shopping_trips.py): tek satır, liste tamamlanınca silinir
CREATE TABLE IF NOT EXISTS shopping_plan (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    data TEXT NOT NULL,             -- JSON: {k, total, chains [{chain, total, item_ids}], items [{id, text, chain, unit_price, line_total}]}
    created_by INTEGER,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
-- Geçmiş alışverişler (app/shopping_trips.py): tamamlanan liste, plan ve fişten gelen gerçek fiyatlar
CREATE TABLE IF NOT EXISTS shopping_trips (
    id INTEGER PRIMARY KEY,
    day DATE NOT NULL,              -- tamamlandığı gün (yerel)
    completed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    planned_total REAL,             -- alınanların planlanan (ya da tamamlarken en ucuz) toplamı
    actual_total REAL,              -- fişle eşleşen satırların ödenen toplamı
    market_total REAL,              -- aynı satırların o günkü piyasa ortancasıyla toplamı
    saving REAL,                    -- market_total − actual_total (yalnız piyasa fiyatı bilinen satırlar)
    chains TEXT NOT NULL DEFAULT '[]',   -- JSON: plan zincirleri, yoksa fişlerin zincirleri
    items TEXT NOT NULL DEFAULT '[]',    -- JSON satırlar (shopping_trips.ITEM_FIELDS)
    plan TEXT,                      -- JSON: kaydedilen planın kopyası | NULL
    entry_ids TEXT NOT NULL DEFAULT '[]',
    created_by INTEGER
);
-- Garanti arşivi (app/warranty.py): ürün, alış tarihi, garanti süresi (ay) ve belgeleri. Bitiş = alış + months +
-- extra_months (takvim ayı). Fiş / harcamadan eklendiyse entry_id / txn_id (kayıt silinse de ürün kalır).
CREATE TABLE IF NOT EXISTS warranties (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    brand TEXT,
    model TEXT,
    store TEXT,
    purchase_date DATE NOT NULL,
    price REAL CHECK (price IS NULL OR price >= 0),
    months INTEGER NOT NULL DEFAULT 24,      -- yasal / üretici garantisi (Türkiye'de tüketici ürününde en az 2 yıl)
    extra_months INTEGER NOT NULL DEFAULT 0, -- ek (uzatılmış) garanti
    serial_no TEXT,
    note TEXT,
    entry_id INTEGER REFERENCES entries(id) ON DELETE SET NULL,
    txn_id INTEGER REFERENCES transactions(id) ON DELETE SET NULL,
    created_by INTEGER,
    client_key TEXT,                         -- istemcinin işlem kimliği (çevrimdışı kuyruğun tekrarı çift ürün açmasın)
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP
);
-- Garantinin belgeleri: kind "warranty" (bu ürüne yüklenen fotoğraf/PDF) ya da "receipts" (bağlı fişin fotoğrafı,
-- kayıtla ortak dosya: kayıt silinse de bu bağ dosyayı tutar)
CREATE TABLE IF NOT EXISTS warranty_files (
    id INTEGER PRIMARY KEY,
    warranty_id INTEGER NOT NULL REFERENCES warranties(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    name TEXT NOT NULL,
    doc_type TEXT NOT NULL DEFAULT 'diger',  -- fatura | garanti | diger
    filename TEXT,
    size INTEGER,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS ix_warranty_files_w ON warranty_files(warranty_id);
-- Varlıklarım (app/assets.py): araç / konut / işyeri, yükümlülük kuralları ve kuraldan üretilen vadeler. Silme
-- yumuşak (deleted_at); disposed_on = elden çıktı. Gizli varlık yok (ortak defterde herkes görür).
CREATE TABLE IF NOT EXISTS assets (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('arac','konut','isyeri')),
    name TEXT NOT NULL,
    plate TEXT,                              -- normalize ("06ABC123"); yalnız araç, bildirimde gösterilmez
    vehicle_class TEXT,                      -- otomobil | kamyonet | motosiklet | diger (muayene kuralı)
    model_year INTEGER,
    commercial INTEGER NOT NULL DEFAULT 0,
    fuel TEXT,
    tenure TEXT,                             -- konut/işyeri: sahibi | kiraci | kiraya_verdim
    province TEXT,
    acquired_on DATE,
    disposed_on DATE,
    note TEXT,
    created_by INTEGER,
    client_key TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP,
    deleted_at TIMESTAMP
);
CREATE TABLE IF NOT EXISTS asset_obligations (
    id INTEGER PRIMARY KEY,
    asset_id INTEGER NOT NULL REFERENCES assets(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,                      -- mtv | trafik | kasko | muayene | bakim | emlak | dask | konut_sig | aidat | kira_artis | kira_beyan | diger
    label TEXT,
    rule TEXT NOT NULL DEFAULT '{}',         -- JSON {from, start?, months?}
    amount REAL CHECK (amount IS NULL OR amount >= 0),  -- sabit tarihli türde yıllık, diğerlerinde dönem başı
    estimated INTEGER NOT NULL DEFAULT 0,    -- tarih tahmin (muayene ruhsattan girilmedi)
    recurring_id INTEGER REFERENCES recurring(id) ON DELETE SET NULL,  -- aidat: mevcut sabit kalem
    active INTEGER NOT NULL DEFAULT 1,
    created_by INTEGER
);
CREATE TABLE IF NOT EXISTS asset_dues (
    id INTEGER PRIMARY KEY,
    obligation_id INTEGER NOT NULL REFERENCES asset_obligations(id) ON DELETE CASCADE,
    due_date DATE NOT NULL,
    amount REAL CHECK (amount IS NULL OR amount >= 0),
    seq TEXT NOT NULL,                       -- "2027-1" (MTV 1. taksit) ya da tarih: tekillik
    label TEXT,
    estimated INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'bekliyor' CHECK (status IN ('bekliyor','odendi','atlandi')),
    skip_reason TEXT,                        -- user | dispose
    paid_on DATE,
    paid_amount REAL,
    paid_by INTEGER,
    UNIQUE (obligation_id, seq)
);
CREATE INDEX IF NOT EXISTS ix_asset_dues_date ON asset_dues(due_date, status);
CREATE TABLE IF NOT EXISTS asset_files (    -- ruhsat / poliçe: yalnız saklanır, okunmaz (okuma hakkı düşmez)
    id INTEGER PRIMARY KEY,
    asset_id INTEGER NOT NULL REFERENCES assets(id) ON DELETE CASCADE,
    kind TEXT NOT NULL DEFAULT 'assets',
    name TEXT NOT NULL,
    doc_type TEXT NOT NULL DEFAULT 'diger',
    filename TEXT,
    size INTEGER,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
-- Varlıklarım Aşama 2 (app/asset_costs.py): harcama ↔ araç bağı ve öğrenilen kural. asset_id NULL = "araçla ilgisi
-- yok" (kullanıcı yanıtı; tekrar sorulmaz). source: user | plate | rule | auto | bulk. card_last4 '' = kartsız.
CREATE TABLE IF NOT EXISTS asset_links (
    id INTEGER PRIMARY KEY,
    asset_id INTEGER REFERENCES assets(id) ON DELETE CASCADE,
    txn_id INTEGER,
    entry_id INTEGER,
    cost_kind TEXT NOT NULL,                 -- yakit | yol | otopark | servis | diger
    source TEXT NOT NULL,
    created_by INTEGER,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (txn_id),
    UNIQUE (entry_id)
);
CREATE TABLE IF NOT EXISTS asset_rules (     -- "işyeri X, kart 1234 = Aile arabası"; asset_id NULL: araçla ilgisi yok
    id INTEGER PRIMARY KEY,
    asset_id INTEGER REFERENCES assets(id) ON DELETE CASCADE,
    merchant_key TEXT NOT NULL,
    card_last4 TEXT NOT NULL DEFAULT '',
    hits INTEGER NOT NULL DEFAULT 1,
    UNIQUE (merchant_key, card_last4)
);
-- Uygulama mağazası abonelikleri (app/store_subs.py): kullanıcının adaya verdiği karar. Aday her istekte tahsilatlardan
-- yeniden kurulur; karar adayın tahsilat parmak izlerine (fps: "mağaza:tarih:kuruş" JSON listesi) bağlıdır, yeni
-- ekstre yüklenip adayın kimliği değişse de karar onu bulur.
CREATE TABLE IF NOT EXISTS store_sub_labels (
    id TEXT PRIMARY KEY,           -- karar anındaki aday kimliği
    fps TEXT NOT NULL DEFAULT '[]',
    status TEXT CHECK (status IN ('abonelik', 'degil', 'iptal')),  -- NULL: yalnız ad / "Bilmiyorum"
    catalog_id TEXT,
    name TEXT,
    cycle TEXT CHECK (cycle IN ('aylik', 'yillik')),
    unknown INTEGER NOT NULL DEFAULT 0,  -- "Bilmiyorum": fiyattan tahmin önerilmez
    changed_at DATE NOT NULL,
    created_by INTEGER
);
-- Abonelik bilgisi gelen kaynaklar: abonelik listesi ekran görüntüsü (ekran), mağaza makbuzu e-postası (makbuz),
-- elle eklenen (elle). Ekstredeki adayla tutar + gün + mağazadan eşleşir; eşleşmeyen "henüz ekstreye düşmemiş" olur.
CREATE TABLE IF NOT EXISTS store_sub_sources (
    id INTEGER PRIMARY KEY,
    source TEXT NOT NULL CHECK (source IN ('ekran', 'makbuz', 'elle')),
    store TEXT,                    -- apple | google | diger | NULL (bilinmiyor)
    name TEXT NOT NULL,
    plan TEXT,
    catalog_id TEXT,
    amount REAL,
    cycle TEXT,                    -- aylik | yillik | haftalik | NULL
    renews DATE,                   -- sonraki yenileme (ekran/makbuz/elle); iptalde bitiş günü
    seen_date DATE NOT NULL,       -- ekran görüntüsünün / makbuzun günü
    status TEXT NOT NULL DEFAULT 'aktif' CHECK (status IN ('aktif', 'iptal')),
    ref TEXT,                      -- makbuz sipariş numarası
    dedupe TEXT UNIQUE,
    created_by INTEGER,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
"""

# Eski şemaya sonradan eklenen kolonlar: (tablo, kolon, tanım)
DEFAULT_ITEM_RULE = ("sigara, marlboro, parliament, camel, winston, kent, lucky strike, chesterfield, l&m, "
                     "tekel, samsun, maltepe, viceroy, west, davidoff, muratti, iqos, heets, terea, tütün, puro, sarmalık")

MIGRATIONS = [
    ("entries", "card_last4", "TEXT"),
    ("entries", "plate", "TEXT"),                              # fişte okunan plaka (normalize; Varlıklarım araç bağı)
    ("assets", "costs_since", "DATE"),                         # bu günden sonraki araç harcamaları kendiliğinden bağlanır
    ("assets", "review_since", "DATE"),                        # "Tek tek bakayım": bu günden sonrası soruya düşer
    ("asset_dues", "txn_id", "INTEGER"),                       # H9: ödendi önerisi onaylanan işlem (app/asset_pay.py)
    ("asset_dues", "entry_id", "INTEGER"),
    ("asset_dues", "installment", "TEXT"),                     # taksitli poliçe: JSON {key, m, per, total, start}
    ("recurring", "match_key", "TEXT"),
    # sıklık (16.11 "düzenli mi?"): NULL / 'monthly' = ayda bir (day_of_month); 'biweekly' / 'weekly' = anchor_date'ten
    # 14 / 7 günde bir (dönem içinde birden çok oluşum)
    ("recurring", "frequency", "TEXT"),
    ("recurring", "anchor_date", "TEXT"),
    ("entries", "hidden", "INTEGER NOT NULL DEFAULT 0"),       # ortak defterde üyeye görünmez
    ("transactions", "hidden", "INTEGER NOT NULL DEFAULT 0"),
    ("entries", "created_by", "INTEGER"),                      # ekleyen kullanıcı (ortak defter)
    ("jars", "unit", "TEXT NOT NULL DEFAULT 'TRY'"),           # TRY: para ayırma · ALTIN_24/CEYREK/USD…: her ay alım
    ("jar_moves", "cost", "REAL"),                             # birimli kumbara: ödenen TL
    ("jar_moves", "asset_id", "INTEGER"),                      # birimli kumbara: eklenen varlık (Altın ve döviz)
    ("jar_moves", "created_by", "INTEGER"),                    # ortak kumbara: kim koydu / çekti
    ("jars", "debt_id", "INTEGER"),                            # borca bağlı kumbara (borç planı birikimi; yetenek debt_jar)
    ("jars", "debt_title", "TEXT"),                            # bağlı borcun adı (borç silinse de etiket kalır)
    ("jars", "closed_payment_id", "INTEGER"),                  # "Kumbaradan öde" bu ödemeyle kapattı (geri alınca açılır)
    ("jar_moves", "debt_payment_id", "INTEGER"),               # kumbaradan borç ödemesi (geri alınınca hareket de silinir)
    ("jar_moves", "person_id", "INTEGER"),                     # kumbara katılımcısı: kim attı (jar_people; boş: ekleyen/sahip)
    ("jar_moves", "outside", "INTEGER NOT NULL DEFAULT 0"),    # para hesaplarda değil (elden / kişide): harcanabilirden düşmez
    ("jars", "remind_day", "INTEGER"),                         # katılımcıya pay hatırlatması günü (1–28; boş: 25)
    ("jars", "share_monthly", "REAL"),
    ("jars", "carry_over", "INTEGER NOT NULL DEFAULT 0"),      # fazla atılan sonraki ayların payına sayılsın                         # katılımcılı kumbarada ayda toplam pay (boş: hedeften)
    ("jar_moves", "entry_id", "INTEGER"),                      # birimli kumbara: ödemenin gider kaydı  # hareketlerden önerildiyse: karşı taraf/işyeri anahtarı (yeni hareketler buna bağlanır)  # kredi kartıyla ödendiyse kartın son 4 hanesi (fişten ya da elle)
    ("statements", "next_period_end", "DATE"),
    ("statements", "next_due_date", "DATE"),
    ("transactions", "is_deleted", "INTEGER NOT NULL DEFAULT 0"),
    ("recurring", "gross_amount", "REAL"),
    ("entries", "installments", "INTEGER NOT NULL DEFAULT 1"),  # kredi kartı taksit sayısı
    ("recurring", "advance_pay", "INTEGER NOT NULL DEFAULT 0"),  # maaş peşin (memur): zam farkı ilk zamlı maaşta
    ("statements", "paid_amount", "REAL"),
    ("statements", "paid_at", "DATE"),
    ("entries", "payment", "TEXT"),
    ("entries", "import_hash", "TEXT"),
    ("entries", "counterparty", "TEXT"),
    ("entries", "debt_id", "INTEGER"),  # borç hareketi: gelir/gider sayılmaz, sadece eldeki parayı etkiler
    ("debts", "given_entry_id", "INTEGER"),
    ("debts", "written_off_at", "DATE"),
    ("splits", "debt_id", "INTEGER"),
    ("entries", "location", "TEXT"),            # fişteki işyeri adresi (opsiyonel)
    ("receipt_items", "unit", "TEXT NOT NULL DEFAULT 'adet'"),   # adet | kg | lt
    ("receipt_items", "product", "TEXT"),       # standart ürün adı (marketler arası eşleşme)
    ("receipt_items", "price_known", "INTEGER NOT NULL DEFAULT 1"),  # 1 okundu · 2 toplamdan çıkarıldı · 0 okunamadı
    ("receipt_items", "branch", "TEXT"),        # şube/semt (Fıstıkağacı)
    ("entries", "wallet_id", "INTEGER"),        # ön ödemeli kart (yemek/hediye/giyim): gider = harcama, gelir = yükleme
    ("recurring", "wallet_id", "INTEGER"),      # karta aylık yükleme (kendiliğinden gerçekleşir)
    ("accounts", "card_type", "TEXT"),          # kart: yemek | hediye | giyim | diger
    ("accounts", "expires_at", "DATE"),         # hediye kartı son kullanma
    ("accounts", "anchor_entry_id", "INTEGER NOT NULL DEFAULT 0"),  # kart bakiyesi bu kayıttan sonrakilerle güncellenir
    # çapa anındaki en büyük kart ödemesi / aktarım id'si: çapa günü girilen hareket bundan büyükse çapadan sonra (aynı
    # saniye sorunu yok; H7). NULL (eski çapa, göç): created_at > updated_at yedek kuralı
    ("accounts", "anchor_card_payment_id", "INTEGER"),
    ("accounts", "anchor_transfer_id", "INTEGER"),
    # kullanıcının cevabı (yetenek anchor_conflict): ödeme / aktarım hesabın çapa gününde ya da öncesinde girildiyse
    # "bu ödeme o bakiyede zaten var mı?" — 1: çapanın içinde (bakiyeden düşmez), 0: çapadan sonra (düşer), NULL: tarih +
    # anchor_*_id kuralı (eski istemci)
    ("card_payments", "in_anchor", "INTEGER"),
    ("own_transfers", "in_anchor", "INTEGER"),
    ("entries", "account_id", "INTEGER"),       # gelirin girdiği / giderin çıktığı hesap (banka, nakit)
    ("recurring", "account_id", "INTEGER"),     # sabit kalemin hesabı (Maaş → Halkbank)
    ("debts", "account_id", "INTEGER"),         # borcun verildiği/alındığı hesap
    ("debt_payments", "account_id", "INTEGER"), # ödeme/tahsilatın hesabı
    ("receipt_items", "brand", "TEXT"),         # ürün markası (Ülker) ya da kafenin kendisi           # ortak harcamada kişinin payı → alacak
    ("debts", "split_id", "INTEGER"),           # alacak bir harcamanın payından doğduysa (veriliş = o harcama)
    ("entries", "linked_txn_id", "INTEGER REFERENCES transactions(id) ON DELETE SET NULL"),
    ("entries", "receipt_file", "TEXT"),        # saklanan fiş fotoğrafı: receipts/<sha256>.jpg (app/storage.py)
    ("entries", "bank_doc_id", "INTEGER"),      # hangi hesap dökümünden geldi (bank_documents)
    ("accounts", "iban", "TEXT"),               # dökümde okunan IBAN: sonraki dökümler doğrudan bu hesaba gider
    ("accounts", "alias", "TEXT"),              # dökümlerin geldiği banka adı (short_bank), hesabın adı farklıysa
    ("accounts", "origin", "TEXT"),             # elle | dokum: hesabı kim açtı (eski hesaplarda boş)
    ("entries", "bill_provider", "TEXT"),       # dökümdeki fatura tahsilatı: kurum (Vodafone, İGDAŞ…) — Faturalar özeti
    ("own_transfers", "raw", "TEXT"),           # ham banka metni (description temiz: 'Kendi hesabına · Halkbank → VakıfBank')
    ("own_transfers", "note", "TEXT"),          # kullanıcının notu
    ("own_transfers", "account_id", "INTEGER"),
    ("own_transfers", "pair_id", "INTEGER"),          # elle / dekonttan girilen aktarımın iki bacağı (çıkışın id'si): tek transfer
    ("own_transfers", "source", "TEXT"),              # elle | dekont (boş: döküm / e-posta bildirimi)
    ("own_transfers", "ref", "TEXT"),                 # dekontun sorgu / referans no (ikinci dekont aynı aktarıma bağlanır)
    ("own_transfers", "receipt_file", "TEXT"),        # bu bacağın dekontu (receipts/<sha256>.jpg|pdf)
    ("own_transfers", "created_at", "TEXT"),          # elle girildiği an (aynı gün bakiye çapasıyla sıralama)
    ("own_transfers", "created_by", "INTEGER"),
    # gelir/gider kaydından çevrildiyse (POST /api/finance-audit/entry-to-transfer) kaydın anlık görüntüsü (JSON
    # {"entry": {...entries satırı}, "counter_id": öbür bacak | null}): geri alma (transfer-to-entry) kaydı aynen döndürür
    ("own_transfers", "from_entry", "TEXT"),
    ("statements", "source", "TEXT"),           # 'excel': kart işlem dökümünden üretilmiş (borç alanı kurgu; borca girmez); PDF: parser | sablon | yapay_zeka (nasıl okundu)
    ("entries", "not_virman", "INTEGER NOT NULL DEFAULT 0"),  # kullanıcı "virman değil" dedi: onarım/eşleme taşımaz
    ("card_payments", "account_id", "INTEGER"),   # ödemenin çıktığı hesap (banka/nakit)
    ("card_payments", "statement_id", "INTEGER"), # elle "ödendi" denen ekstre (POST /api/statements/{id}/pay)
    ("card_payments", "created_at", "TEXT"),      # elle girildiği an (aynı gün bakiye çapasıyla sıralama)
    ("statements", "paid_source", "TEXT"),        # auto (ödemelerden eşleşti) | elle (kullanıcı işaretledi/geri aldı)
    ("statements", "paid_marked_at", "TEXT"),     # elle "ödendi"nin işaretlendiği an (aynı gün çapa karşılaştırması)
    ("statements", "paid_via", "TEXT"),           # elle ödendi ama hesaptan değil (nakit / takip edilmeyen hesap): 'disarida';
                                                  # boş + bağlı kart ödemesi yok = hesabı belirsiz (unknown_statement_payments)
    ("statements", "confirmed_at", "TIMESTAMP"),  # kullanıcı "denklem tutmasa da rakamlar doğru" dedi
    ("statements", "available_limit", "REAL"),    # ekstrede yazan kullanılabilir limit (kesim günü itibarıyla)
    ("bank_documents", "verified", "INTEGER"),    # bakiye zinciri: 1 tuttu, 0 tutmadı, 2 kullanıcı onayladı (app/verification.py)
    # fişin vergi bilgisi (app/vat.py): muhasebeci listesi (GET /api/receipts/export) ve kaydın fiş bölümü
    ("entries", "legal_name", "TEXT"),            # fişteki resmi unvan
    ("entries", "tax_no", "TEXT"),                # satıcının VKN'si (10 hane) ya da şahıs firmasının TCKN'si (11 hane); kontrol haneleri tutan
    ("entries", "tax_office", "TEXT"),            # vergi dairesi
    ("entries", "vat_total", "REAL"),             # fişteki toplam KDV
    ("entries", "vat_lines", "TEXT"),             # KDV dökümü JSON: [{"rate": 1, "amount": 18.25}]
    ("transactions", "subcategory", "TEXT"),      # alt kategori (subcategories; ana kategori category'de kalır)
    ("entries", "subcategory", "TEXT"),
    ("rules", "subcategory", "TEXT"),             # kural eşleşince atanan alt kategori (isteğe bağlı)
    ("shopping_list", "pinned_key", "TEXT"),
    ("shopping_list", "unit", "TEXT NOT NULL DEFAULT 'adet'"),   # adet | kg | g | L | ml (miktar birimi)
    ("shopping_list", "actual_unit", "REAL"),   # bağlanan fişteki birim fiyat
    ("shopping_list", "actual_line", "REAL"),   # bağlanan fişteki satır tutarı
    ("shopping_list", "entry_id", "INTEGER"),   # bağlanan fiş kaydı
    ("shopping_list", "receipt_key", "TEXT"),   # fiş satırının grubu (piyasa karşılaştırması)
    ("shopping_list", "receipt_qty", "REAL"),   # fiş satırının miktarı
    ("shopping_list", "store", "TEXT"),         # kişinin bağladığı mağaza ("Bu ürünü Migros'tan alacağım"; app/shopping.py)
    ("shopping_list", "brand", "TEXT"),         # seçilen marka ("Sütaş"); boşsa marka fark etmez
    ("shopping_list", "brand_line", "TEXT"),    # adda yazılan ürün serisi ("Turist": "Çaykur Turist çay"); markayla gelir
    ("shopping_list", "brand_auto", "INTEGER"),  # marka addan mı (1), kişi mi seçti / yok (0), henüz bakılmadı (NULL)
    ("salary_changes", "pct", "REAL"),          # "%15 zam" diye girildiyse yüzde (gösterim ve beklenen/gelen karşılaştırması)
    ("salary_changes", "pct_basis", "TEXT"),    # yüzde neye göre: brut | net
    # ödeme planı olan borç (app/debt_schedule.py): başka yerde anlaşılmış sabit taksitler; yalnız kayıt
    ("debts", "plan_installment", "REAL"),      # aylık taksit
    ("debts", "plan_count", "INTEGER"),         # taksit sayısı
    ("debts", "plan_start", "TEXT"),            # ilk taksit ayı (YYYY-MM)
    ("debts", "plan_day", "INTEGER"),           # ayın kaçında (ay kısaysa son günü)
    ("debts", "creditor_type", "TEXT"),         # borçta vergi_sgk | banka | magaza | kisi | diger; alacakta kisi | kurum | diger
    ("debts", "plan_interest", "TEXT"),         # bilgi: yok | var | bilmiyorum
    # kaydın koşulları (borçta ve alacakta; boşsa eski davranış; app/debt_schedule.py terms_of / strict_of)
    ("debts", "pay_terms", "TEXT"),             # taksitli | parca | tek | bilinmiyor
    ("debts", "due_strict", "INTEGER"),         # 1 kesin (tarihinde ödenmesi şart) | 0 söz (esnek)
    # faizli ödeme planında erken kapatma (isteğe bağlı; app/debt_schedule.py payoff_*)
    ("debts", "payoff_amount", "REAL"),         # bankadan öğrenilen "bugün kapatma tutarı"
    ("debts", "payoff_date", "TEXT"),           # tutarın öğrenildiği gün (YYYY-MM-DD)
    ("debts", "plan_rate", "REAL"),             # aylık faiz oranı, yüzde (ör. 2.89)
    # istemcinin işlem kimliği ("<kullanıcı>:<Idempotency-Key>"): çevrimdışı kuyruktan günler sonra gelen tekrar da çift
    # kayıt açmasın (Idempotency-Key kaydı 24 saat tutulur; bu sütun kalıcıdır)
    ("debt_payments", "client_key", "TEXT"),
    ("shopping_list", "client_key", "TEXT"),
    # borç ödemesi / tahsilatın notu (yetenek debt_payment_note): "Ödendi" sayfasında yazılır ("eşim nakit verdi")
    ("debt_payments", "note", "TEXT"),
    # çapa günü cevabı (yetenek debt_anchor_conflict; card_payments.in_anchor ile aynı anlam): 1 çapanın içinde (bakiyeden
    # düşmez), 0 çapadan sonra (düşer), NULL eski kural (ödeme günü çapa gününden sonraysa)
    ("debt_payments", "in_anchor", "INTEGER"),
    # hesaplı borç/alacak AÇILIŞININ (verildi/alındı adımı) çapa günü cevabı (S5; debt_payments.in_anchor ile aynı anlam).
    # NULL: çapa gününde açılan, çapadan SONRA girilmiş (id > accounts.anchor_debt_id) açılış bakiyeye eklenir
    ("debts", "in_anchor", "INTEGER"),
    # çapa anındaki en büyük borç id'si (anchor_card_payment_id gibi; NULL: eski çapa → çapa günündeki açılış içinde)
    ("accounts", "anchor_debt_id", "INTEGER"),
    # silinen sabit kalemin eski id'si (kalem silinince recurring_id NULL olur; FK SET NULL): o kaydın maaşı silinen
    # kaleme aitti — kalan maaş kalemini "yattı" yapmaz, ona bağlanmaz (finance.salary_realized, link_salary_entries)
    ("entries", "former_recurring_id", "INTEGER"),
    # fatura Ödendi'nin hesabı (yetenek bill_pay_account): 'disarida' = kullanıcı "Hesabımdan değil" dedi (nakit / takip
    # edilmeyen hesap; denetim hesapsiz_hareket sormaz). NULL: hesaplı ya da hesabı belirsiz (eski istemci)
    ("bills", "paid_via", "TEXT"),
    # elle kaydın çapa günü cevabı (card_payments.in_anchor ile aynı anlam; şimdilik fatura Ödendi): 1 çapanın içinde
    # (bakiyeden düşmez), 0 çapadan sonra (düşer). Yalnız kayıt hesabın son bakiye güncellemesinden SONRA girildiyse
    # (id > anchor_entry_id) geçerli; daha yeni bakiye girilince eski kural (o bakiye kaydı zaten içerir)
    ("entries", "in_anchor", "INTEGER"),
]

# Göçlerden SONRA kurulan indeksler: kolonların bir kısmı (entries.account_id, card_payments.statement_id) eski
# defterlere ALTER ile ekleniyor, SCHEMA içinde olsalar eski dosyada "no such column" verirdi. Sorgu sonucu değişmez,
# yalnız plan: hesap bakiyesi (accounts, net-worth, reminders) ve içe aktarmada satır başı tekrar/dekont kontrolü
# tam tarama yerine indeksten okur.
INDEXES = [
    "CREATE INDEX IF NOT EXISTS ix_entries_import_hash ON entries(import_hash)",
    "CREATE INDEX IF NOT EXISTS ix_entries_account_date ON entries(account_id, entry_date)",
    "CREATE INDEX IF NOT EXISTS ix_card_payments_stmt ON card_payments(statement_id)",
    "CREATE INDEX IF NOT EXISTS ix_debt_payments_client ON debt_payments(client_key) WHERE client_key IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS ix_shopping_list_client ON shopping_list(client_key) WHERE client_key IS NOT NULL",
]


_IMPORT_LOCKS: dict[str, threading.RLock] = {}
_IMPORT_LOCKS_GUARD = threading.Lock()


@contextmanager
def import_lock():
    """Defter başına hesap dökümü içe aktarma kilidi (C1): 'zaten var' (import_hash) denetimi ile ekleme aynı kilitte;
    aynı dökümün eşzamanlı ikinci yüklemesi birincinin bitmesini bekler, satırlarını "tekrar" görür. Yeniden girilir
    (uç ve db.import_bank_rows ikisi de alır). Sunucu tek süreç (uvicorn, işçisiz): süreç içi kilit yeter. entries.
    import_hash'e UNIQUE dizin KONMADI: eşleştirme (sync._merge_bank_entry) izi elle kayda yazıp banka kaydını sonra
    siler, aynı işlemde kısa süre iki kayıt aynı izi taşır (dizin bunu kırar)."""
    path = os.path.abspath(db_path())
    with _IMPORT_LOCKS_GUARD:
        lock = _IMPORT_LOCKS.setdefault(path, threading.RLock())
    with lock:
        yield


# ---------------------------------------------------------------- aktif kullanıcının alanı
# Her istek (ve zamanlanmış iş) giriş yapan kullanıcının veritabanında çalışır. Bağlam boşsa ana veritabanı
# (DB_PATH: yönetici / tek kullanıcılı kurulum / testler).
_space: ContextVar[dict | None] = ContextVar("hesapkitap_space", default=None)
_ready_dbs: set[str] = set()  # bu süreçte şeması/göçleri uygulanmış kullanıcı veritabanları


def db_path() -> str:
    s = _space.get()
    return s["db"] if s else DB_PATH


def upload_dir() -> str:
    s = _space.get()
    return s["uploads"] if s else UPLOAD_DIR


def bill_dir() -> str:
    s = _space.get()
    return s["bills"] if s else BILL_DIR


def current_user() -> dict | None:
    s = _space.get()
    return s.get("user") if s else None


def _files_scope(db_file: str | None) -> tuple[str | None, str | None]:
    """(depolama öneki, yerel kök). Ana veritabanı → "main/"; data/users/<klasör>/ altındaki defter → "users/<klasör>/";
    başka yerdeki defter (demo kopyası, testler) → (None, kendi klasörü): her zaman yerel diskte, yanında."""
    if not db_file:
        return "main/", None
    from app import system

    base = os.path.dirname(os.path.abspath(db_file))
    root = os.path.abspath(system.data_root())
    if base.startswith(root + os.sep):
        rel = os.path.relpath(base, root).replace(os.sep, "/")
        if rel.split("/")[0] != system.DELETED_DIR and re.fullmatch(r"[0-9A-Za-z_-]{1,64}(?:/[0-9A-Za-z_-]{1,64})*", rel):
            return f"users/{rel}/", None
    return None, base


def files_scope() -> tuple[str | None, str | None]:
    """Açık defterin dosya alanı (app/storage.py). Bağlam yoksa ana veritabanı."""
    s = _space.get()
    if not s:
        return "main/", None
    if "files" not in s:
        s["files"] = _files_scope(None if s["db"] == DB_PATH and s.get("main") else s["db"])
    return s["files"]


@contextmanager
def use_space(db_file: str | None, user: dict | None = None):
    """db_file None: ana veritabanı (açılışta init_db). Kullanıcı veritabanı bu süreçte ilk kullanıldığında şema kurulur
    ve göçler uygulanır: yeni sürümdeki kolonlar eski kullanıcı dosyalarına da eklenir."""
    if db_file:
        base = os.path.dirname(os.path.abspath(db_file))
        space = {"db": db_file, "uploads": os.path.join(base, "uploads"), "bills": os.path.join(base, "bills"), "user": user}
    else:
        space = {"db": DB_PATH, "uploads": UPLOAD_DIR, "bills": BILL_DIR, "user": user, "main": True}
    token = _space.set(space)
    try:
        key = os.path.abspath(db_file) if db_file else None
        if key and key not in _ready_dbs:
            init_db()
            _ready_dbs.add(key)
        yield
    finally:
        _space.reset(token)


# Okuma önbelleği: veritabanı dosyası değişmediyse aynı sorgu tekrar çalışmaz. Anahtar = dosyanın zamanı + boyutu +
# bu süreçteki yazma sayacı (dosya zamanı birkaç ms hassasiyette; art arda iki yazma aynı zamanı taşıyabilir).
# İstekler iş parçacığı havuzunda eşzamanlı çalışır: sayaç artırımı (oku-artır-yaz) ve önbellek temizliği kilitli.
_WRITES: dict[str, int] = {}
_READ_CACHE: dict = {}
_CACHE_LOCK = threading.Lock()


def stamp() -> tuple:
    path = db_path()
    try:
        st = os.stat(path)
        return path, st.st_mtime_ns, st.st_size, _WRITES.get(path, 0)
    except OSError:
        return path, 0, 0, _WRITES.get(path, 0)


_FLIGHTS: dict = {}  # anahtar → kilit: aynı okuma aynı anda bir kez yapılır (tek uçuş)


def _cached(name: str, fn, *key):
    """Defter dosyasının damgası (yol, mtime, boyut, yazma sayacı) değişmedikçe sonucu sakla. Tek uçuş: aynı anahtarı
    aynı anda isteyen iş parçacıkları sorguyu bir kez çalıştırır, diğerleri sonucunu bekler (Özet açılışında 14 istek
    aynı tabloları aynı anda okuyordu). Sorgu genel kilit dışında: başka defterlerin okuması beklemesin."""
    k = (name, stamp(), *key)
    with _CACHE_LOCK:
        hit = _READ_CACHE.get(k, _MISS)
        if hit is not _MISS:
            return hit
        lock = _FLIGHTS.setdefault(k, threading.Lock())
    with lock:
        with _CACHE_LOCK:
            hit = _READ_CACHE.get(k, _MISS)
        if hit is not _MISS:
            return hit
        val = fn()
        with _CACHE_LOCK:
            if len(_READ_CACHE) > 256:
                _READ_CACHE.clear()
            _READ_CACHE[k] = val
            _FLIGHTS.pop(k, None)
    return val


def _viewer() -> int | None:
    """Önbellek anahtarı: ortak defter üyesi süzülmüş veri görür, sahibinkiyle karışmasın. Süzmeyle aynı kaynak
    (book.member): sahip görünümünde (book.owner_view, doğruluk denetimi) üyenin süzülmüş kopyası kullanılmaz ve
    süzülmemiş veri üyenin anahtarına yazılmaz."""
    from app import book

    m = book.member()
    return m["id"] if m else None


_MISS = object()


@contextmanager
def connect():
    path = db_path()
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        changed = conn.total_changes
        conn.commit()
        if changed:
            # önbellekler bu dosya için geçersiz. Sayaç işlemeden (commit) SONRA artar: önce artsaydı, arada okuyan
            # başka bir iş parçacığı eski veriyi yeni damgayla önbelleğe yazabilirdi
            with _CACHE_LOCK:
                _WRITES[path] = _WRITES.get(path, 0) + 1
    finally:
        conn.close()


def rows(cur) -> list[dict]:
    return [dict(r) for r in cur.fetchall()]


def init_db() -> None:
    with connect() as c:
        c.executescript(SCHEMA)
        for table, col, ddl in MIGRATIONS:
            cols = {r["name"] for r in c.execute(f"PRAGMA table_info({table})")}
            if col not in cols:
                try:
                    c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
                except sqlite3.OperationalError as e:  # aynı yeni defteri iki istek aynı anda açtı: öteki ekledi
                    if "duplicate column name" not in str(e):
                        raise
        for sql in INDEXES:
            c.execute(sql)
        _migrate_subscription_state(c)
        _targets_to_jars(c)  # tek seferlik taşıma açılışta: ilk Özet isteği yazıp okuma önbelleğini düşürmesin
        c.execute("UPDATE statements SET source = 'excel' WHERE source IS NULL AND (lower(filename) LIKE '%.xlsx' "
                  "OR lower(filename) LIKE '%.xls' OR lower(filename) LIKE '%.csv')")  # eski kart Excel'i ekstreleri
        _backfill_statements(c)
        index_local_files(c)
        if not c.execute("SELECT 1 FROM settings WHERE key = 'item_rules_seeded'").fetchone():
            # hazır örnek: kullanıcı silebilir/değiştirebilir, bir kez eklenir
            c.execute("INSERT INTO item_rules (keywords, category) VALUES (?, ?)", (DEFAULT_ITEM_RULE, "Sigara"))
            c.execute("INSERT INTO settings (key, value) VALUES ('item_rules_seeded', '1')")
        # eski borç kayıtları: ödenen tutar tek bir ödeme satırına
        c.execute("""INSERT INTO debt_payments (debt_id, amount, paid_at, entry_id)
                     SELECT id, paid_amount, COALESCE(settled_at, date('now')), settled_entry_id FROM debts
                     WHERE paid_amount > 0 AND id NOT IN (SELECT debt_id FROM debt_payments)""")
        c.execute("""UPDATE entries SET debt_id = (SELECT debt_id FROM debt_payments p WHERE p.entry_id = entries.id)
                     WHERE debt_id IS NULL AND id IN (SELECT entry_id FROM debt_payments WHERE entry_id IS NOT NULL)""")
        _sync_default_rules(c)
        try:  # işyeri adı kuralı sürümü: boş defter işaretlenir, eski defter arka plan taşımasına (app/merchant_rekey.py)
            from app import merchant_rekey

            merchant_rekey.mark_book(c)
        except sqlite3.OperationalError:
            pass
    # maaş dönem ataması (17.11): eski (önceki döneme bağlı) maaş verisi bir dönem ileri. Ay dönümü güncellemesinden ve
    # maaş bağlamadan ÖNCE: ikisi de yeni kuralla yazar, göç eski kuralla yazılmış veriyi bekler
    _once("salary_funding_v1", salary_funding_periods)
    auto_update_cycle()
    _ensure_imported_bank_accounts()
    _once("salary_linked_v2", link_salary_entries)
    _once("cancel_pairs_v1", pair_cancelled_entries)
    try:  # ödeme aracısı listesi (sabit + yöneticinin onayladıkları) değiştiyse işyeri adına bağlı ayarlar yeni ada
        sync_gateway_keys()
    except sqlite3.OperationalError:  # çok eski şema
        pass


def _once(key: str, fn) -> None:
    """Eski veride bir kez çalışan onarım (sonraki içe aktarmalar zaten doğru yazar)."""
    if get_setting(key):
        return
    try:
        fn()
    except sqlite3.OperationalError:  # çok eski şema (kolon yok): onarılacak veri de yok
        return
    set_setting(key, "1")


# 12.11.2026 öncesi sabit liste (gateway_keys_v1 göçü bununla yapıldı; benzer yazım yoktu)
LEGACY_GATEWAYS_V1 = (
    "MOKAUNITED", "MOKA UNITED", "MOKA", "IYZICO", "IYZ", "IYZI", "TKPAY", "ODEAL", "PAYTR", "SIPAY", "PARAM",
    "PARAMPOS", "PARAM POS", "CRAFTGATE", "PAPARA", "HEPSIPAY", "ESNEKPOS", "PAYCELL", "HALKODE OD", "NKOLAY",
    "PAYCO", "ELEKSE", "TOSLA", "PAYU", "LIDIO", "PAYNET", "IPARA", "PARATIKA", "BIRLESIK ODEME", "PAYGURU",
)
GATEWAY_KEYS_SETTING = "gateway_keys_set"


def _gateway_descriptions(c) -> set[str]:
    """İşyeri adı hesaplanan açıklamalar: kart işlemleri + hesap hareketlerinin bankadaki metni (yalnız '/' ya da '*'
    içerenler; aracı öneki başka biçimde olmaz)."""
    out = {r[0] for r in c.execute("SELECT DISTINCT description FROM transactions WHERE description LIKE '%/%' "
                                   "OR description LIKE '%*%'") if r[0]}
    for r in c.execute("SELECT description, note FROM entries WHERE import_hash IS NOT NULL"):
        note = r[1] or ""
        d = note.partition("\n")[0][len("Hesap hareketi · "):] if note.startswith("Hesap hareketi · ") else r[0]
        if d and ("/" in d or "*" in d):
            out.add(d)
    return out


def _name_descriptions(c) -> set[str]:
    """İşyeri adı hesaplanan bütün açıklamalar (ad kuralı sürümü değişince; app/merchant_rekey.py): kart işlemleri,
    kayıtlar ve hesap hareketlerinin bankadaki metni."""
    out = {r[0] for r in c.execute("SELECT DISTINCT description FROM transactions") if r[0]}
    for r in c.execute("SELECT DISTINCT description, note FROM entries"):
        note = r[1] or ""
        d = note.partition("\n")[0][len("Hesap hareketi · "):] if note.startswith("Hesap hareketi · ") else ""
        out.update(x for x in (r[0], d) if x)
    return out


def migrate_gateway_keys(old=None, new=None) -> dict:
    """Ödeme aracısı önekleri işyeri adından atılıyor: 'PAYCO/ORNEK BILISIM' eskiden 'PAYCO' adıyla, şimdi 'ORNEK
    BILISIM' adıyla görünür. old / new: textnorm.GatewaySet (varsayılan: aracısız → geçerli liste). Taşıma kuralı
    migrate_name_keys'te. Rapor settings'te (gateway_keys_v1_report) ve günlükte."""
    from app.textnorm import GatewaySet, current_gateways, merchant_name_with

    old = old or GatewaySet((), fuzzy=False)
    new = new or current_gateways()
    return migrate_name_keys(lambda d: merchant_name_with(d, old), lambda d: merchant_name_with(d, new),
                             _gateway_descriptions, "gateway_keys_v1_report", "ödeme aracısı göçü")


def migrate_name_keys(old_name, new_name, descriptions=_name_descriptions, report_key: str = "merchant_names_report",
                      label: str = "işyeri adı göçü") -> dict:
    """İşyeri adı kuralı değişti (ödeme aracısı listesi, ad kuralı sürümü): old_name(açıklama) → new_name(açıklama).
    İşyeri adı saklanmaz (açıklamadan hesaplanır); yalnız işyeri ADINA bağlı kullanıcı ayarları yeni ada taşınır, rakam
    ve kategori değişmez:
    - abonelik durumu (subscription_state, anahtar = eski ad): yeni adlara kopyalanır (eski satır kalır); birkaç eski
      ad aynı yeni ada inerse ya da yeni adda zaten durum varsa en son değiştirilen (changed_at) geçerli,
    - işyeri kısma hedefi (savings_goals kind='merchant'): eski ad tek bir yeni ada gidiyorsa adı güncellenir,
    - öğrenilmiş eşleşme kuralı (match_rules.pattern = işyeri adı): yeni adlara kopyalanır (eski kural kalır),
    - sabit kalemin eşleşme anahtarı (recurring.match_key 'm:<ad>'): tek yeni ada gidiyorsa güncellenir.
    Ters yönde de aynı kural çalışır. Tekrar çalışması bir şey değiştirmez. Rapor settings'te (report_key) ve günlükte;
    rules / recurring yalnız sıfır değilse rapora girer. descriptions(c): adı hesaplanacak açıklamalar."""
    import json
    import logging

    from app.categorize import fold_key

    report = {"subscriptions": 0, "goals": 0, "ambiguous_goals": 0}
    extra = {"rules": 0, "recurring": 0}

    def rkey(name: str) -> str:
        return "m:" + fold_key(" ".join(re.sub(r"[\d/.:*-]+", " ", name).split()[:3]))

    with connect() as c:
        subs = {r["merchant"]: dict(r) for r in c.execute("SELECT * FROM subscription_state")}
        goals = [dict(r) for r in c.execute("SELECT id, name FROM savings_goals WHERE kind = 'merchant'")]
        rules = [dict(r) for r in c.execute("SELECT * FROM match_rules")]
        recs = [dict(r) for r in c.execute("SELECT id, match_key FROM recurring WHERE match_key LIKE 'm:%'")]
        if not (subs or goals or rules or recs):
            return report
        moved: dict[str, set] = {}
        for d in descriptions(c):
            a, b = old_name(d), new_name(d)
            if a != b:
                moved.setdefault(a, set()).add(b)
        if not moved:
            return report
        # birden çok eski ad tek yeni ada inebilir ('SPOTIFY.COM ISTANBUL TR' ve 'SPOTIFY.COM/ISTANBUL' → 'SPOTIFY'):
        # en son değiştirilen durum geçerli; yeni adda daha yeni (ya da aynı tarihli) durum varsa o kalır
        best: dict[str, dict] = {}
        for name, st in subs.items():
            for nm in moved.get(name, ()):
                if nm not in best or str(st["changed_at"] or "") > str(best[nm]["changed_at"] or ""):
                    best[nm] = st
        for nm, st in sorted(best.items()):
            cur = subs.get(nm)
            if cur is not None and str(cur["changed_at"] or "") >= str(st["changed_at"] or ""):
                continue
            report["subscriptions"] += c.execute(
                "INSERT OR REPLACE INTO subscription_state (merchant, status, changed_at, new_amount, note) "
                "VALUES (?, ?, ?, ?, ?)", (nm, st["status"], st["changed_at"], st.get("new_amount"), st.get("note"))).rowcount
        from app.textnorm import normalize

        for gl in goals:
            names = moved.get(gl["name"]) or moved.get(normalize(gl["name"])) or set()
            if len(names) == 1:
                c.execute("UPDATE savings_goals SET name = ? WHERE id = ?", (next(iter(names)), gl["id"]))
                report["goals"] += 1
            elif names:
                report["ambiguous_goals"] += 1
        for r in rules:
            for nm in sorted(moved.get(r["pattern"], ())):
                extra["rules"] += c.execute(
                    "INSERT OR IGNORE INTO match_rules (source, pattern, entry_key, bank_label, entry_label, category, "
                    "hits, used, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (r["source"], nm, r["entry_key"], r["bank_label"], r["entry_label"], r["category"], r["hits"],
                     r["used"], r["created_at"], r["updated_at"])).rowcount
        rmoved: dict[str, set] = {}
        for a, bs in moved.items():
            rmoved.setdefault(rkey(a), set()).update(rkey(b) for b in bs)
        for r in recs:
            ks = rmoved.get(r["match_key"]) or set()
            if len(ks) == 1 and r["match_key"] not in ks:
                c.execute("UPDATE recurring SET match_key = ? WHERE id = ?", (next(iter(ks)), r["id"]))
                extra["recurring"] += 1
        report.update({k: v for k, v in extra.items() if v})
        c.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (report_key, json.dumps(report)))
    logging.getLogger(__name__).info("%s: %s", label, report)
    return report


def sync_gateway_keys() -> dict | None:
    """Geçerli aracı listesi bu defterin son taşındığı listeden farklıysa migrate_gateway_keys(eski, yeni) ve yeni
    listenin özetini kaydet (defterde yalnız özet; adlar system.db'de: gateways.remember_set). Açılışta (init_db), liste
    değişince (app/gateways.py sync_all) ve gece (gateways.nightly) çalışır; liste aynıysa tek ayar okuması. Dönen:
    rapor ya da None (değişiklik yok)."""
    from app import gateways
    from app.textnorm import GatewaySet, current_gateways

    new = current_gateways()
    data, sig = new.data(), new.sig
    raw = get_setting(GATEWAY_KEYS_SETTING)
    if raw == sig:
        return None
    d = gateways.recall_set(raw) if raw else None
    if d:
        old = GatewaySet(d.get("names") or (), d.get("blocked") or (), fuzzy=bool(d.get("fuzzy", True)))
    else:  # ilk kez (ya da başka sunucudan gelen defter): v1 göçü yapıldıysa o günkü liste, yapılmadıysa aracısız
        old = GatewaySet(LEGACY_GATEWAYS_V1 if get_setting("gateway_keys_v1") else (), fuzzy=False)
    gateways.remember_set(sig, data)
    report = migrate_gateway_keys(old, new) if old.key != new.key else None
    set_setting(GATEWAY_KEYS_SETTING, sig)
    set_setting("gateway_keys_v1", "1")
    return report


# dökümdeki maaş satırı: "MAAS 2026 OCAK ÖDEMESI", "ISÇI UCRET 2026 TEMMUZ ÜCRET ÖDEM…" (fold_key boşlukları atar);
# banka metni her ay biraz farklı kısaltıldığı için açıklama eşleşmesi tutmaz
SALARY_TEXT = re.compile(r"MAAS|UCRETODEM|PERSONELODEM|BORDRO")
_GENERIC_INCOME = {None, "", "Diğer", "Diğer Gelir", "Kategorisiz"}


def is_salary_text(text: str | None) -> bool:
    from app.categorize import fold_key

    return bool(SALARY_TEXT.search(fold_key(text or "")))


def _is_salary_recurring(r: dict) -> bool:
    from app.categorize import fold_key

    return r["kind"] == "gelir" and ((r.get("category") or "") == "Maaş" or bool(r.get("gross_amount"))
                                     or "MAAS" in fold_key(r["description"]))


SALARY_MATCH_RATIO = 0.20  # birden çok maaş kaleminde ad/işveren tutmuyorsa kayıt tutarı kalemin ±%20'si içinde olmalı
_SALARY_NAME_STOP = {"UCRET", "UCRETI", "ODEME", "ODEMESI", "ODEMES", "AYLIK", "NET", "BRUT", "GELIR", "GELIRI", "ISCI",
                     "PERSONEL", "BORDRO", "HESABI", "HESAP", "ICIN", "OCAK", "SUBAT", "MART", "NISAN", "MAYIS",
                     "HAZIRAN", "TEMMUZ", "AGUSTOS", "EYLUL", "EKIM", "KASIM", "ARALIK"}


def _salary_name_tokens(text: str | None) -> list[str]:
    """Maaş kaleminin adındaki ayırt edici sözcükler (kişi/işveren: "Ayşe maaş" → AYSE); maaş sözcükleri ve ay adları
    hariç (her maaş satırında geçer, ayırt etmez)."""
    from app.categorize import fold_key

    toks = (fold_key(w) for w in re.split(r"[\s\-–·/,.;:()]+", text or ""))
    return [t for t in toks if len(t) >= 3 and not t.isdigit() and not SALARY_TEXT.search(t)
            and t not in _SALARY_NAME_STOP]


SALARY_MATCH_BDAYS = 3     # adsız eşleşmede kaydın günü kalemin gününden en çok bu kadar İŞ GÜNÜ uzak olabilir
SALARY_MIN_SHARE = 0.5     # planlananın bu payından küçük satır o dönemin maaşı sayılmaz (fark/avans/eksik ödeme)
# maaş metinli ama maaşın kendisi olmayan satırlar ("MAAS FARKI", "IKRAMIYE", "PRIM", "MAAS ACIGI"): maaşı yatmış saymaz
_SALARY_EXTRA_WORDS = {"FARK", "FARKI", "FARKLARI", "IKRAMIYE", "IKRAMIYESI", "PRIM", "PRIMI", "PRIMLERI", "ACIK", "ACIGI",
                       "ACIKI", "ODUL", "ODULU", "BONUS"}


def is_salary_extra(text: str | None) -> bool:
    """Maaş satırı ek ödeme mi (fark, ikramiye, prim, açık): sözcük bazında (ACIKLAMA gibi sözcükler tutmaz)."""
    from app.categorize import fold_key

    return any(fold_key(w) in _SALARY_EXTRA_WORDS for w in re.split(r"[\s\-–·/,.;:()]+", text or ""))


def business_day_gap(a, b) -> int:
    """İki gün arasındaki iş günü uzaklığı: (erken, geç] aralığındaki iş günü sayısı (hafta sonu/bayram sayılmaz;
    15'i Cumartesi maaşı Pazartesi 17'sinde: 1)."""
    from app import workdays

    lo, hi = sorted((workdays._d(a), workdays._d(b)))
    n, d = 0, lo
    while d < hi and n <= 31:
        d += timedelta(days=1)
        n += workdays.is_business_day(d)
    return n


def salary_entry_fit(rec, e, due: str, planned: float, employers: list[str], loose: bool = False) -> tuple | None:
    """Gelir kaydı `e` bu maaş kaleminin (`rec`; o dönemki günü `due`, tutarı `planned`) maaşı olabilir mi.
    Tek kaynak: hem bağlama (link_salary_entries) hem finansın "o dönemin maaşı yattı mı" (finance.salary_realized)
    birden çok maaş kalemi olduğunda bunu kullanır. Dönüş: sıralama anahtarı (küçük = daha iyi) ya da None (olamaz).
    Öncelik: açıklamada işveren / kalem adındaki kişi-işveren sözcüğü > aynı hesap > en yakın gün > en yakın tutar.
    Ad tutmuyorsa: gün kalemin gününden en çok SALARY_MATCH_BDAYS iş günü uzak, hesaplar (ikisi de biliniyorsa) aynı ve
    tutar ±SALARY_MATCH_RATIO içinde olmalı; loose (ikinci tur: ilk turda kimseye uymayan satır, kalan kaleme) ise
    tutar yalnız planlananın SALARY_MIN_SHARE'inden küçük olmamalı (zam %20'yi aşsa da o günün maaşı)."""
    from app.categorize import fold_key

    key = fold_key(e["description"] or "")
    named = any(x and x in key for x in employers) or any(t in key for t in _salary_name_tokens(rec["description"]))
    ra, ea = _row_get(rec, "account_id"), _row_get(e, "account_id")
    acct = 0 if ra and ea and ra == ea else 2 if ra and ea else 1
    amt = e["amount"] or 0
    rel = abs(amt - planned) / planned if planned and planned > 0 else 1.0
    gap = business_day_gap(str(e["entry_date"])[:10], due)
    if not named:
        if acct == 2 or gap > SALARY_MATCH_BDAYS:
            return None
        if rel > SALARY_MATCH_RATIO + 1e-9 and not (loose and planned and amt >= planned * SALARY_MIN_SHARE):
            return None
    return (0 if named else 1, acct, gap, rel)


def _row_get(r, k):
    try:
        return r[k]
    except (KeyError, IndexError):
        return None


def _import_income_recurring(recurring: list[dict], raw: str, d, acc_id: int | None, amount: float) -> dict | None:
    """Dökümdeki gelir satırının bağlanacağı sabit gelir kalemi. Aday: adı (ya da işvereni) satırda geçen kalemler; yoksa
    satır maaş metinliyse (MAAS/UCRET/BORDRO) adı "maaş" olan kalemler. Tek aday: o (tek maaş; banka metni kalemin adını
    taşımaz). Birden çok aday (iki iş, ailede iki maaş): link_salary_entries / finance.salary_realized ile AYNI kural —
    salary_entry_fit (ad/işveren > hesap > gün ≤ SALARY_MATCH_BDAYS iş günü > tutar ±%20; ikinci tur zamlı maaş); hiçbiri
    tutmazsa ya da satır maaş farkı/ikramiye ise None (yanlış kalemin elle kaydının üstüne yazılmasın; S1)."""
    from app.categorize import fold_key
    from app.textnorm import normalize

    norm = normalize(raw)
    emp = {x["id"]: [fold_key(ch["employer"]) for ch in salary_changes(x["id"]) if ch["employer"]]
           for x in recurring if x["kind"] == "gelir"}
    # ad: kalemin adı satırda geçiyor — yalnız "Maaş" gibi genel maaş sözcüğü ad sayılmaz (her maaş satırında geçer)
    named = [x for x in recurring if x["kind"] == "gelir" and (
        (normalize(x["description"]) in norm
         and not (_is_salary_recurring(x) and not _salary_name_tokens(x["description"])))
        or any(e and e in fold_key(raw) for e in emp[x["id"]]))]
    cands = named or ([x for x in recurring if x["kind"] == "gelir" and re.search(r"MAAS", normalize(x["description"]))]
                      if re.search(r"MAAS|UCRET|BORDRO", norm) else [])
    if len(cands) <= 1:
        return cands[0] if cands else None
    cands = [x for x in cands if any(x["start_month"] <= m and (not x.get("end_month") or m <= x["end_month"])
                                     for m in {period_of(d), _nearest_recurring_month(x, d)})] or cands
    if len(cands) == 1:
        return cands[0]
    if is_salary_extra(raw):
        return None
    row = {"description": raw, "account_id": acc_id, "amount": amount, "entry_date": d.isoformat()}
    with connect() as c:
        for loose in (False, True):
            best = None
            for x in cands:
                slot = _nearest_recurring_month(x, d)
                fit = salary_entry_fit(x, row, recurring_due(x, slot), _planned_in(c, x, slot),
                                       emp[x["id"]], loose)
                if fit is not None and (best is None or (fit, x["id"]) < best[:2]):
                    best = (fit, x["id"], x)
            if best:
                return best[2]
    return None


def link_salary_entries() -> int:
    """Maaş satırı gibi görünen gelir kayıtları (bağlanmamış, kategorisi genel): kategori 'Maaş'; tek maaş kalemi varsa
    (ya da işveren adı tutuyorsa) o dönemin boş maaş yerine bağlanır. Böylece maaş her dönemde bir kez sayılır, gelir
    kategorilerinde 'Diğer Gelir' görünmez. İdempotent. Dönüş: değişen kayıt sayısı."""
    from app.categorize import fold_key

    n = 0
    with connect() as c:
        recs = [r for r in rows(c.execute("SELECT * FROM recurring")) if _is_salary_recurring(r)]
        employers = {r["id"]: [fold_key(x["employer"]) for x in rows(c.execute(
            "SELECT employer FROM salary_changes WHERE recurring_id = ? AND employer IS NOT NULL", (r["id"],)))]
            for r in recs}
        taken = {r["id"]: {m for (m,) in c.execute("SELECT month FROM entries WHERE recurring_id = ?", (r["id"],))}
                 for r in recs}
        salary_ids = {r["id"] for r in recs}
        # maaş kalemine bağlı ama kategorisi genel kalmış satırlar (öneriden kalem açılınca bağlanan): yalnız kategori
        for r in rows(c.execute("SELECT id, description, category, recurring_id FROM entries WHERE kind = 'gelir' "
                                "AND recurring_id IS NOT NULL AND skipped = 0")):
            if r["recurring_id"] in salary_ids and r["category"] in _GENERIC_INCOME and is_salary_text(r["description"]):
                c.execute("UPDATE entries SET category = 'Maaş' WHERE id = ?", (r["id"],))
                n += 1
        cands = rows(c.execute("SELECT id, entry_date, amount, description, month, category, account_id FROM entries WHERE kind = 'gelir' "
                               "AND recurring_id IS NULL AND former_recurring_id IS NULL AND skipped = 0 AND debt_id IS NULL "
                               "ORDER BY entry_date, amount DESC"))
        for e in cands:
            if not is_salary_text(e["description"]) or e["category"] not in _GENERIC_INCOME and e["category"] != "Maaş":
                continue
            key = fold_key(e["description"])
            # etkinlik kaydın dönemine göre; maaş sonraki dönemi fonluyorsa (salary_lead) o dönem de (15 Kas maaşı
            # 2026-12'nin: kalem 2026-12'de başladıysa da bağlanır)
            active = [r for r in recs if any(r["start_month"] <= m and (not r["end_month"] or m <= r["end_month"])
                                             for m in {e["month"], _nearest_recurring_month(r, e["entry_date"])})]
            by_emp = [r for r in active if any(x and x in key for x in employers[r["id"]])]
            rec = by_emp[0] if len(by_emp) == 1 else active[0] if len(active) == 1 else None
            if rec is None and active and not is_salary_extra(e["description"]):
                # birden çok maaş kalemi (iki iş, ailede iki kişi), işveren tek başına seçmiyor: boş dönemi olan kalemler
                # arasında en iyi eşleşme (salary_entry_fit: ad/işveren > hesap > gün ≤3 iş günü > tutar ±%20); hiçbiri
                # tutmazsa bağlanmaz (yanlış kaleme bağlamaktansa kategori yeter)
                for loose in (False, True):  # ikinci tur: zamlı (±%20 dışı) ama kalemin gününde yatan maaş
                    best = None
                    for r in by_emp or active:
                        slot = _recurring_slot(c, r, e["entry_date"], e["amount"], taken[r["id"]])
                        if not slot:
                            continue
                        fit = salary_entry_fit(r, e, recurring_due(r, slot), _planned_in(c, r, slot),
                                               employers[r["id"]], loose)
                        if fit is not None and (best is None or (fit, r["id"]) < best[:2]):
                            best = (fit, r["id"], r)
                    if best:
                        break
                rec = best[2] if best else None
            sets = {}
            if e["category"] != "Maaş":
                sets["category"] = "Maaş"
            # dönem: kalemin gününe en yakın boş dönem (elle kayıtla aynı kural, _recurring_slot): 15'i maaşı Cumartesi
            # yüzünden 17'sinde (ay dönümü 17) yatsa da kendi döneminin maaşıdır, sonraki dönemin yerini kapmaz
            slot = _recurring_slot(c, rec, e["entry_date"], e["amount"], taken[rec["id"]]) if rec else None
            if slot and (is_salary_extra(e["description"])
                         or (e["amount"] or 0) < _planned_in(c, rec, slot) * SALARY_MIN_SHARE):
                slot = None  # fark/ikramiye ya da maaşın yarısından küçük: o dönemin maaşının yerini kapmasın
            if slot and rec["start_month"] <= slot and (not rec["end_month"] or slot <= rec["end_month"]):
                sets["recurring_id"] = rec["id"]
                if slot != e["month"]:
                    sets["month"] = slot
                taken[rec["id"]].add(slot)
            if sets:
                c.execute(f"UPDATE entries SET {', '.join(f'{k} = ?' for k in sets)} WHERE id = ?", (*sets.values(), e["id"]))
                n += 1
    return n


def pair_cancelled_entries() -> int:
    """Eski dökümlerden kalan iptal çiftleri: bankanın iptal edip geri ödediği giden ödeme ile iadesi (ör. "FAST Anlık
    Ödeme İptali"). İçe aktarma bunları artık hiç kaydetmiyor (bank_import.pair_cancellations); önce yüklenmiş
    dökümlerde ikisi de gider ve gelir sayılıyordu. Eşleşme içe aktarmadakiyle aynı: aynı hesap, aynı tutar, ±2 gün,
    iade satırı iptal diyor, sorgu numarası varsa aynı. Kullanıcının bağladığı (borç, sabit kalem, fiş, bölme, bakiye
    çapası) kayıtlara dokunulmaz. İkisi de silinir (birbirini götürür, bakiye değişmez). Dönüş: silinen çift sayısı."""
    from app.bank_import import is_cancellation
    from app.textnorm import normalize

    def raw(e):
        return _raw_note(e) or e["description"] or ""

    def words(t):
        return {w for w in normalize(t).split() if len(w) > 2 and not w.isdigit()}

    def free(e):
        return (e["import_hash"] and not e["debt_id"] and not e["recurring_id"] and not e["receipt_file"]
                and not e["skipped"] and e["id"] not in anchors and e["id"] not in split_ids)

    with connect() as c:
        anchors = {r[0] for r in c.execute("SELECT anchor_entry_id FROM accounts WHERE anchor_entry_id IS NOT NULL")}
        split_ids = {r[0] for r in c.execute("SELECT entry_id FROM splits WHERE entry_id IS NOT NULL")}
        es = rows(c.execute("SELECT * FROM entries WHERE import_hash IS NOT NULL"))
        out = [e for e in es if e["kind"] == "gider" and free(e)]
        used: set[int] = set()
        pairs = []
        for r in es:
            if r["kind"] != "gelir" or not free(r) or not is_cancellation(raw(r)):
                continue
            refs = set(re.findall(r"\b\d{9,12}\b", raw(r)))
            d = date.fromisoformat(r["entry_date"][:10])
            best = None
            for o in out:
                if o["id"] in used or o["account_id"] != r["account_id"] or not money.eq(o["amount"], r["amount"]):
                    continue
                gap = abs((date.fromisoformat(o["entry_date"][:10]) - d).days)
                if gap > 2:
                    continue
                orefs = set(re.findall(r"\b\d{9,12}\b", raw(o)))
                if refs and orefs and not refs & orefs:
                    continue
                # aynı gün aynı tutarda birden çok giden (ATM'de iki çekim): metni iadeye en çok benzeyen
                score = (0 if refs & orefs else 1, -len(words(raw(r)) & words(raw(o))), gap)
                if best is None or score < best[0]:
                    best = (score, o)
            if best:
                used.add(best[1]["id"])
                pairs.append((best[1]["id"], r["id"]))
        for ids in pairs:
            for t in ("receipt_items", "entry_matches", "match_rejects"):
                c.execute(f"DELETE FROM {t} WHERE entry_id IN (?, ?)", ids)
            c.execute("DELETE FROM entries WHERE id IN (?, ?)", ids)
    return len(pairs)


def _ensure_imported_bank_accounts() -> None:
    """Dökümü yüklenmiş bankalar kayıtlarda seçilebilsin: hesap yoksa bakiyesi bilinmeyen hesap olarak aç."""
    from app.bank_import import short_bank

    with connect() as c:  # başka bir hesaba bağlanmış banka adı (eşitleme: "bu döküm X hesabına ait") yeniden açılmaz
        aliases = {r[0] for r in c.execute("SELECT alias FROM accounts WHERE alias IS NOT NULL")}
    for name in {short_bank(b) for b in imported_bank_names()} - {"Banka hesabı"} - aliases:
        ensure_account(name)


def _migrate_subscription_state(c) -> None:
    """Eski şema 'dusuruldu' durumuna izin vermiyordu (CHECK değişmez): tabloyu veriyle birlikte yeniden kur."""
    sql = c.execute("SELECT sql FROM sqlite_master WHERE name = 'subscription_state'").fetchone()[0]
    if "dusuruldu" in sql:
        return
    c.executescript("""
        ALTER TABLE subscription_state RENAME TO subscription_state_old;
        CREATE TABLE subscription_state (
            merchant TEXT PRIMARY KEY,
            status TEXT NOT NULL CHECK (status IN ('aktif', 'iptal', 'dusuruldu')),
            changed_at DATE NOT NULL,
            new_amount REAL,
            note TEXT
        );
        INSERT INTO subscription_state (merchant, status, changed_at, note)
            SELECT merchant, status, changed_at, note FROM subscription_state_old;
        DROP TABLE subscription_state_old;
    """)


def _sync_default_rules(c) -> None:
    """Varsayılan kuralları yükle/güncelle. Varsayılanlar priority >= 1000; kullanıcı kuralları (<1000) dokunulmaz."""
    row = c.execute("SELECT value FROM settings WHERE key = 'rules_version'").fetchone()
    has_rules = c.execute("SELECT 1 FROM rules LIMIT 1").fetchone() is not None
    current = int(row[0]) if row else (1 if has_rules else 0)
    if current >= RULES_VERSION:
        return
    # Yeni sürümde kaldırılan/değişen varsayılan kurallar kullanıcı kuralı olarak korunur:
    # mevcut kurulumlarda kategoriler sessizce değişmesin
    new = set(DEFAULT_RULES)
    for r in c.execute("SELECT pattern, category FROM rules WHERE priority >= 1000").fetchall():
        if (r["pattern"], r["category"]) not in new:
            c.execute("INSERT INTO rules (pattern, category, priority) VALUES (?, ?, 500)", (r["pattern"], r["category"]))
    c.execute("DELETE FROM rules WHERE priority >= 1000")
    c.executemany("INSERT INTO rules (pattern, category, priority) VALUES (?, ?, ?)",
                  [(p, cat, 1000 + i) for i, (p, cat) in enumerate(DEFAULT_RULES)])
    c.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('rules_version', ?)", (str(RULES_VERSION),))
    if current:  # ilk kurulum değilse mevcut işlemleri yeni kurallarla tazele (elle verilenler hariç)
        _apply_rules(c)


def _backfill_statements(c) -> None:
    """Sonradan eklenen ekstre alanlarını saklanan PDF'ten yeniden okuyup doldur."""
    from app.parsers import parse_statement

    from app import storage

    remote = storage.book()[0].name != "local"
    if remote and c.execute("SELECT 1 FROM settings WHERE key = 'statements_backfilled'").fetchone():
        return  # nesne deposunda her açılışta indirip yeniden okumak pahalı: bir kez denenir
    for r in c.execute("SELECT id, file_hash FROM statements WHERE next_due_date IS NULL").fetchall():
        name = f"{r['file_hash']}.pdf"
        try:
            data = storage.book_get("uploads", name)
            if data is None:
                continue
            st = parse_statement(data, allow_ai=False)  # yalnız tarih alanları: yapay zekâya gitmez (maliyet)
        except Exception:  # noqa: BLE001 - backfill best effort
            continue
        c.execute("UPDATE statements SET next_period_end = ?, next_due_date = ? WHERE id = ?",
                  (_iso(st.next_period_end), _iso(st.next_due_date), r["id"]))
    if remote:
        c.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('statements_backfilled', '1')")


def _all_settings() -> dict[str, str]:
    def load():
        with connect() as c:
            return {r[0]: r[1] for r in c.execute("SELECT key, value FROM settings")}
    return _cached("settings", load)


def get_setting(key: str) -> str | None:
    # tek istekte yüzlerce kez okunuyor (dönem hesabı her tarihte ay dönümü gününe bakar): tek sorgu, önbellekten
    return _all_settings().get(key)


def set_setting(key: str, value: str | None) -> None:
    with connect() as c:
        if value is None:
            c.execute("DELETE FROM settings WHERE key = ?", (key,))
        else:
            c.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (key, value))


def file_hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------- statements

SAME_PERIOD_DAYS = 5  # aynı kartın kesimi bu kadar gün içindeyse aynı dönem (hafta sonuna kayan kesim, farklı banka yazımı)


def same_period(c, card_no: str, period_end: str, days: int = SAME_PERIOD_DAYS) -> list[dict]:
    """Aynı kartın (son 4 hane) aynı dönemi: kesimi ±days gün içindeki ekstreler."""
    return rows(c.execute(
        "SELECT * FROM statements WHERE substr(card_no, -4) = ? AND ABS(julianday(period_end) - julianday(?)) <= ?",
        ((card_no or "")[-4:], period_end, days)))


MONTH_END_CUT_DAY = 25  # kartın kesimlerinin çoğu bu günden sonraysa "ay sonu kesimli" kart


def statement_periods(c) -> dict[int, str]:
    """Ekstre id → dönem (kesim ayı, YYYY-MM). Genelde kesimin takvim ayı; AY SONU kesimli kartta (kesimlerin çoğu
    MONTH_END_CUT_DAY'den sonra) hafta sonu/bayram yüzünden sonraki ayın ilk SAME_PERIOD_DAYS gününe kayan kesim
    (30 Eki 2027 Cumartesi → 1 Kasım) önceki ayın ekstresidir — o ayda kartın başka ekstresi yoksa. Böylece Ekim
    boş, Kasım çift görünmez."""
    by_card: dict[str, list] = {}
    for r in c.execute("SELECT id, card_no, period_end FROM statements ORDER BY period_end, id"):
        by_card.setdefault((r[1] or "")[-4:], []).append((r[0], str(r[2])[:10]))
    out: dict[int, str] = {}
    for sts in by_card.values():
        late = sum(1 for _, pe in sts if int(pe[8:10]) >= MONTH_END_CUT_DAY) * 2 > len(sts)
        natural = [pe[:7] for _, pe in sts]
        for sid, pe in sts:
            p = pe[:7]
            if late and int(pe[8:10]) <= SAME_PERIOD_DAYS:
                y, m = int(p[:4]), int(p[5:7])
                prev = f"{y - (m == 1):04d}-{(m - 2) % 12 + 1:02d}"
                if prev not in natural:
                    p = prev
            out[sid] = p
    return out


def statement_exists(data: bytes, stmt: Statement, source: str | None = None) -> bool:
    """Aynı dosya, aynı (banka, kart, kesim) ya da aynı kartın aynı dönemi (±5 gün) zaten var mı? PDF ekstresi, aynı
    dönemin kart Excel'inden üretilmiş ekstresinin yerini alır (save_statement): o durumda var sayılmaz."""
    with connect() as c:
        if c.execute("SELECT 1 FROM statements WHERE file_hash = ? OR (bank = ? AND card_no = ? AND period_end = ? "
                     "AND (? = 'excel' OR COALESCE(source, '') <> 'excel'))",
                     (file_hash(data), stmt.bank, stmt.card_no, stmt.period_end.isoformat(), source or "")).fetchone():
            return True
        same = same_period(c, stmt.card_no, stmt.period_end.isoformat())
    if source == "excel":
        return bool(same)  # Excel: o dönem (PDF ya da Excel) zaten var
    return any(s.get("source") != "excel" for s in same)  # PDF: başka bir PDF (farklı banka yazımı) varsa tekrar


def _iso(d):
    return d.isoformat() if d else None


def _read_source(stmt: Statement) -> str | None:
    """Ekstrenin nasıl okunduğu (statements.source): parser | sablon | yapay_zeka. Bilinmeyen değer yazılmaz."""
    src = getattr(stmt, "source", None)
    return src if src in ("parser", "sablon", "yapay_zeka") else None


def save_statement(data: bytes, filename: str, stmt: Statement, source: str | None = None) -> int:
    """source='excel': kart işlem dökümünden üretilmiş ekstre (borç alanı kurgu: borç ve ödendi eşleşmesine girmez).
    Verilmezse okumanın kaynağı yazılır (stmt.source: parser | sablon | yapay_zeka).
    PDF ekstresi kaydedilince aynı kartın aynı dönemindeki (±5 gün) Excel ekstresi silinir: harcamalar bir kez sayılır.
    Erken kapanan taksitler (kapama satırı, aynı ekstrede tek tek listelenen kalan taksitler) tek çekim yazılır
    (card_reader.close_installments): sonraki aylara yeniden yayılmaz."""
    from app.card_reader import close_installments

    close_installments(stmt)
    with connect() as c:
        rules = load_rules_sub(c)
        if source != "excel":
            for old in same_period(c, stmt.card_no, stmt.period_end.isoformat()):
                if old.get("source") == "excel":
                    c.execute("DELETE FROM statements WHERE id = ?", (old["id"],))  # işlemleri de (ON DELETE CASCADE)
                    drop_orphan_spenders(c)
        cur = c.execute(
            """INSERT INTO statements (file_hash, filename, bank, card_no, period_end, due_date, total_debt,
               min_payment, credit_limit, previous_balance, period_activity, interest_fees, payments,
               next_period_end, next_due_date, source, available_limit)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (file_hash(data), filename, stmt.bank, stmt.card_no, stmt.period_end.isoformat(),
             _iso(stmt.due_date), stmt.total_debt, stmt.min_payment, stmt.credit_limit, stmt.previous_balance,
             stmt.period_activity, stmt.interest_fees, stmt.payments,
             _iso(stmt.next_period_end), _iso(stmt.next_due_date), source or _read_source(stmt), stmt.available_limit),
        )
        sid = cur.lastrowid
        for t in stmt.transactions:
            row = asdict(t)
            row["txn_date"] = t.txn_date.isoformat()
            row["category"], sub = categorize_sub(t.description, t.txn_type, rules)
            if sub:
                row["subcategory"] = sub
            row["statement_id"] = sid
            cols = ", ".join(row)
            c.execute(f"INSERT INTO transactions ({cols}) VALUES ({', '.join('?' * len(row))})", tuple(row.values()))
    if source != "excel":  # Excel ekstresinin "dosyası" yok (anahtar baytları); asıl Excel saklanmaz
        _store_quietly("uploads", f"{file_hash(data)}.pdf", data, "application/pdf")  # sınır/depo hatası: kayıt var, dosya yok
    from app import push

    push.after_statement()  # telefona faiz / abonelik bildirimi (arka planda; push kapalıysa hiçbir şey yapmaz)
    return sid


# ---------------------------------------------------------------- elle girilen ↔ ekstre eşleştirme

MATCH_DAYS = 3        # otomatik eşleşmede tarih toleransı
CANDIDATE_DAYS = 15   # elle eşleştirme adaylarında tarih toleransı
# Harcama ekstreye geç düşebilir: provizyonda kalan (kesimden 1-2 gün önceki alışveriş o ekstreye girmez, bir sonrakine
# devreder) ya da banka işlem tarihi yerine işleme (posting) tarihini yazar. Bu kadar gün SONRAKİ tek ve tutarı birebir
# satır da kendiliğinden eşleşir; kesimden bu kadar gün önceki eşleşmemiş harcama sonraki ekstreye devretmiş sayılır
# (Kartlar'da açık döneme girer, "ekstrede bulunamadı" sonraki ekstre gelince sorulur: app/reminders.py).
POSTING_DAYS = 7


def _days(a: str, b: str) -> int:
    from datetime import date

    return abs((date.fromisoformat(a[:10]) - date.fromisoformat(b[:10])).days)


def _name_score(a: str, b: str) -> float:
    from app.textnorm import merchant_name

    wa, wb = set(merchant_name(a).split()), set(merchant_name(b).split())
    return len(wa & wb) / max(1, min(len(wa), len(wb)))


def _free_card_txns(c) -> list[dict]:
    return rows(c.execute(
        """SELECT t.id, t.txn_date, t.description, t.amount, t.category, t.category_manual, t.note, s.card_no AS account,
                  t.card
           FROM transactions t JOIN statements s ON s.id = t.statement_id
           WHERE t.txn_type = 'harcama' AND t.is_deleted = 0
             AND t.id NOT IN (SELECT linked_txn_id FROM entries WHERE linked_txn_id IS NOT NULL)"""))


def _apply_link(c, entry: dict, txn: dict, how: str = "otomatik") -> None:
    from app import sync

    old = c.execute("SELECT category, subcategory, category_manual, note FROM transactions WHERE id = ?", (txn["id"],)).fetchone()
    c.execute("UPDATE entries SET linked_txn_id = ? WHERE id = ?", (txn["id"], entry["id"]))
    # geri alınabilsin (app/sync.py unmatch): ekstre satırının eski kategori/notu saklanır
    sync._record(c, entry["id"], "ekstre", how, txn_id=txn["id"], bank_date=txn["txn_date"], bank_desc_=txn["description"],
                 bank_amount=txn["amount"], prev={"amount": entry.get("amount")}, other=dict(old) if old else None)
    # Kullanıcının verdiği bilgi ekstre satırına taşınır
    note = " · ".join(x for x in (txn["note"], entry["description"], entry["note"]) if x)
    if entry["category"] and not txn["category_manual"]:
        c.execute("UPDATE transactions SET category = ?, subcategory = ?, category_manual = 1, note = ? WHERE id = ?",
                  (entry["category"], entry.get("subcategory"), note, txn["id"]))
    else:
        c.execute("UPDATE transactions SET note = ? WHERE id = ?", (note, txn["id"]))


def card_limits() -> dict[str, float]:
    """Elle girilen kart limitleri: kart numarası → limit."""
    with connect() as c:
        return {r["card_no"]: r["credit_limit"] for r in c.execute("SELECT card_no, credit_limit FROM card_limits")}


def set_card_limit(card_no: str, limit: float | None) -> None:
    """Kartın limitini elle yaz; None: elle limiti kaldır (ekstredeki limit geçerli olur)."""
    with connect() as c:
        if limit is None:
            c.execute("DELETE FROM card_limits WHERE card_no = ?", (card_no,))
        else:
            c.execute("INSERT INTO card_limits (card_no, credit_limit, updated_at) VALUES (?, ?, CURRENT_TIMESTAMP) "
                      "ON CONFLICT(card_no) DO UPDATE SET credit_limit = excluded.credit_limit, updated_at = CURRENT_TIMESTAMP",
                      (card_no, money.money(limit)))


SPENDER_SOURCES = ("manual", "card", "recurring")


def card_spenders() -> dict[str, int]:
    """Ortak defterde kartı kullanan kişi: kart numarası → kullanıcı id."""
    with connect() as c:
        return {r["card_no"]: r["user_id"] for r in c.execute("SELECT card_no, user_id FROM card_spenders")}


def set_card_spender(card_no: str, user_id: int | None) -> None:
    """Kartı kişiye bağla; None: bağı kaldır (kartın satırları yine Ortak)."""
    with connect() as c:
        if user_id is None:
            c.execute("DELETE FROM card_spenders WHERE card_no = ?", (card_no,))
        else:
            c.execute("INSERT INTO card_spenders (card_no, user_id, updated_at) VALUES (?, ?, CURRENT_TIMESTAMP) "
                      "ON CONFLICT(card_no) DO UPDATE SET user_id = excluded.user_id, updated_at = CURRENT_TIMESTAMP",
                      (card_no, user_id))


def spender_overrides() -> dict[tuple[str, int], int | None]:
    """Kayıtta elle seçilen harcayan: (source, id) → kullanıcı id; None = açıkça Ortak."""
    with connect() as c:
        return {(r["source"], r["ref_id"]): r["user_id"]
                for r in c.execute("SELECT source, ref_id, user_id FROM spender_overrides")}


def set_spender_override(source: str, ref_id: int, user_id: int | None) -> None:
    """Kaydın harcayanını elle seç (user_id None: Ortak). Kaldırmak için clear_spender_override."""
    if source not in SPENDER_SOURCES:
        raise ValueError(source)
    with connect() as c:
        c.execute("INSERT INTO spender_overrides (source, ref_id, user_id, updated_at) VALUES (?, ?, ?, CURRENT_TIMESTAMP) "
                  "ON CONFLICT(source, ref_id) DO UPDATE SET user_id = excluded.user_id, updated_at = CURRENT_TIMESTAMP",
                  (source, ref_id, user_id))


def clear_spender_override(source: str, ref_id: int) -> None:
    """Elle seçimi kaldır: harcayan yine otomatik kuralla bulunur."""
    with connect() as c:
        c.execute("DELETE FROM spender_overrides WHERE source = ? AND ref_id = ?", (source, ref_id))


def drop_orphan_spenders(c) -> None:
    """Silinen kaydın elle seçilmiş harcayanı da gider: id yeniden kullanılırsa (SQLite en büyük id'yi yeniden verir)
    yeni kayıt eskisinin harcayanını almasın. Silme yollarında çağrılır (tetikleyici yok: şema D7, app/backup.py)."""
    c.execute("DELETE FROM spender_overrides WHERE (source = 'manual' AND ref_id NOT IN (SELECT id FROM entries)) "
              "OR (source = 'card' AND ref_id NOT IN (SELECT id FROM transactions)) "
              "OR (source = 'recurring' AND ref_id NOT IN (SELECT id FROM recurring))")


def card_aliases() -> dict[str, str]:
    """Kartın son 4 hanesi → ekstrenin kart numarası (ek kartlar da ana karta: eşin kartıyla ödenen fiş o ekstreye düşer)."""
    out: dict[str, str] = {}
    with connect() as c:
        for card_no, card in c.execute("SELECT DISTINCT s.card_no, t.card FROM transactions t "
                                       "JOIN statements s ON s.id = t.statement_id"):
            out[card_no[-4:]] = card_no
            if card and re.search(r"\d{4}$", card):
                out.setdefault(card[-4:], card_no)
    return out


def auto_link() -> int:
    """Kredi kartıyla ödenmiş, henüz eşleşmemiş elle girilen giderleri ekstre satırlarıyla eşleştir.
    Kural: tutar birebir (±0,05), tarih ±MATCH_DAYS gün; birden fazla aday varsa en yakın tarih + isim benzerliği.
    Yoksa: harcamadan sonraki POSTING_DAYS gün içinde tutarı kuruşu kuruşuna tutan tek satır (provizyon / işleme tarihi)."""
    linked = 0
    with connect() as c:
        pending = rows(c.execute(
            "SELECT * FROM entries WHERE payment = 'kredi_karti' AND kind = 'gider' AND linked_txn_id IS NULL AND skipped = 0"))
        if not pending:
            return 0
        free = _free_card_txns(c)
        rejected = {(r[0], r[1]) for r in c.execute("SELECT entry_id, other FROM match_rejects WHERE other LIKE 't:%'")}
        for e in sorted(pending, key=lambda e: e["entry_date"]):
            n = int(e.get("installments") or 1)
            target = e["amount"] / n  # taksitli: ekstreye ilk taksit yansır
            tol = max(0.05 if n == 1 else 0.02 * n, target * 0.10 if e.get("category") == JAR_BUY_CATEGORY else 0)
            same = [t for t in free if abs(t["amount"] - target) <= tol
                    and (n == 1 or (t.get("installment_no") or 1) == 1)
                    and (e["id"], f"t:{t['id']}") not in rejected]  # "farklı" denmiş / eşleşmesi geri alınmış
            last4 = e.get("card_last4")
            cands = [t for t in same if _days(t["txn_date"], e["entry_date"]) <= MATCH_DAYS]
            if not cands:
                # geç düşen satır (provizyon / işleme tarihi): harcamadan SONRA, POSTING_DAYS içinde, tutarı birebir, kartı
                # tutan TEK satır. Birden çoksa sorulur (app/sync.py muhtemel eşleşme) ya da elle eşleştirilir.
                late = [t for t in same if money.eq(t["amount"], target) and t["txn_date"][:10] > e["entry_date"][:10]
                        and _days(t["txn_date"], e["entry_date"]) <= POSTING_DAYS
                        and (not last4 or last4 in (t["account"][-4:], (t["card"] or "")[-4:]))]
                cands = late if len(late) == 1 else []
            if not cands:
                continue
            best = min(cands, key=lambda t: (bool(last4) and last4 not in (t["account"][-4:], (t["card"] or "")[-4:]),
                                             _days(t["txn_date"], e["entry_date"]),
                                             -_name_score(t["description"], e["description"])))
            _apply_link(c, e, best)
            if e.get("category") == JAR_BUY_CATEGORY and money.ne(best["amount"], target):
                _sync_jar_purchase(c, e["id"], best["amount"])  # kumbara alımı: ekstredeki gerçek tutar
            free.remove(best)
            linked += 1
    return linked


def link_candidates(entry_id: int) -> list[dict]:
    with connect() as c:
        e = c.execute("SELECT * FROM entries WHERE id = ?", (entry_id,)).fetchone()
        if not e:
            return []
        out = []
        for t in _free_card_txns(c):
            d = _days(t["txn_date"], e["entry_date"])
            if d <= CANDIDATE_DAYS and abs(t["amount"] - e["amount"]) <= max(1.0, e["amount"] * 0.05):
                out.append({**t, "days": d, "diff": round(t["amount"] - e["amount"], 2)})
        return sorted(out, key=lambda t: (abs(t["diff"]), t["days"]))[:10]


def link_entry(entry_id: int, txn_id: int | None) -> None:
    with connect() as c:
        if txn_id is None:
            import json as _json

            m = c.execute("SELECT * FROM entry_matches WHERE entry_id = ? AND source = 'ekstre'", (entry_id,)).fetchone()
            cur = c.execute("SELECT linked_txn_id FROM entries WHERE id = ?", (entry_id,)).fetchone()
            if m and m["other"] and cur and cur[0] == m["txn_id"]:  # ekstre satırı eski kategorisine/notuna döner
                o = _json.loads(m["other"])
                c.execute("UPDATE transactions SET category = ?, subcategory = ?, category_manual = ?, note = ? WHERE id = ?",
                          (o.get("category"), o.get("subcategory"), o.get("category_manual") or 0, o.get("note"), m["txn_id"]))
            c.execute("DELETE FROM entry_matches WHERE entry_id = ? AND source = 'ekstre'", (entry_id,))
            c.execute("UPDATE entries SET linked_txn_id = NULL WHERE id = ?", (entry_id,))
            return
        e = dict(c.execute("SELECT * FROM entries WHERE id = ?", (entry_id,)).fetchone())
        t = next((t for t in _free_card_txns(c) if t["id"] == txn_id), None)
        if not t:
            raise ValueError("Kart işlemi bulunamadı veya başka bir kayda bağlı")
        c.execute("DELETE FROM match_rejects WHERE entry_id = ? AND other = ?", (entry_id, f"t:{txn_id}"))
        _apply_link(c, e, t, "elle")


def list_statements() -> list[dict]:
    """Ekstreler. fees: faiz ve ücret (özet satırı okunduysa interest_fees, yoksa faiz/ücret işlemlerinin toplamı);
    reconciliation_diff: okunan işlemler − ekstre özeti (faiz ve ücret dahil, app/parsers/base.py) — kayıtlı veriden.
    Durum app/statement_fix.evaluate: needs_check (tutmuyor, onay yok), check_kind ("rows": özet doğru, işlem listesi
    tutmuyor | "summary": özet rakamları tutmuyor | null), fix_badge / fix_title (rozet, tek cümle), fix_diff (satırlar −
    beklenen), fix_hint (ne eksik / fazla: {kind, text, suggest, row_id}), rows_diff (önceki + satırlar − yeni borç)."""
    # tek Özet açılışında ~50 kez okunuyordu (her biri işlemlerle birleşik GROUP BY): damga değişmedikçe bir kez.
    # Üye süzgeci ve faiz gizleme kişiye bağlı (_viewer). Çağıran satırı değiştirebilir: kopyası döner.
    import copy

    return [{**s, "fix_hint": copy.deepcopy(s["fix_hint"])} for s in _cached("statements", _load_statements, _viewer())]


def _load_statements() -> list[dict]:
    from app import book, statement_fix

    with connect() as c:
        out = book.filter_statements(rows(c.execute(
            """SELECT s.*, substr(s.period_end, 1, 7) AS period, COUNT(t.id) AS txn_count,
                      (SELECT cp.account_id FROM card_payments cp WHERE cp.statement_id = s.id
                       ORDER BY cp.import_hash IS NULL LIMIT 1) AS paid_account_id,
                      (SELECT CASE WHEN cp.import_hash IS NULL THEN 'elle' ELSE 'dokum' END FROM card_payments cp
                       WHERE cp.statement_id = s.id ORDER BY cp.import_hash IS NULL LIMIT 1) AS paid_link,
                      ROUND(COALESCE(SUM(CASE WHEN t.txn_type = 'faiz_ucret' AND t.is_deleted = 0 THEN t.amount END), 0), 2)
                          AS fee_txns,
                      ROUND(COALESCE(SUM(CASE WHEN t.txn_type <> 'odeme' AND t.is_deleted = 0 THEN t.amount END), 0), 2)
                          AS parsed_total,
                      ROUND(COALESCE(SUM(CASE WHEN t.txn_type = 'iade' AND t.is_deleted = 0 THEN t.amount END), 0), 2)
                          AS refund_txns,
                      ROUND(COALESCE(SUM(CASE WHEN t.is_deleted = 0 THEN t.amount END), 0), 2) AS rows_total,
                      COALESCE(SUM(CASE WHEN t.txn_type = 'odeme' AND t.is_deleted = 0 THEN 1 END), 0) AS payment_rows
               FROM statements s LEFT JOIN transactions t ON t.statement_id = s.id
               GROUP BY s.id ORDER BY s.period_end DESC""")))
        periods = statement_periods(c)
    hide = book.hide_fees()
    for s in out:
        s["period"] = periods.get(s["id"], s["period"])  # ay sonu kesimi sonraki aya kaydıysa önceki ay
        agg = {"parsed": s.pop("parsed_total"), "fee_txns": s.pop("fee_txns"), "refunds": s.pop("refund_txns"),
               "rows_total": s.pop("rows_total"), "payment_rows": s.pop("payment_rows")}
        ev = statement_fix.evaluate(s, agg, hide)
        s["fees"] = ev["fees"]
        s["reconciliation_diff"], s["equation_diff"] = ev["reconciliation_diff"], ev["equation_diff"]
        s["fees_included"], s["refunds_separate"] = ev["fees_included"], ev["refunds_separate"]
        s["refund_total"] = agg["refunds"] if ev["refunds_separate"] else None  # özette ayrı satır: kutuda gösterilir
        s["rows_diff"], s["rows_ok"] = ev["rows_diff"], ev["rows_ok"]
        s["needs_check"] = ev["ok"] is False and not s.get("confirmed_at")
        s["check_kind"] = ev["kind"]
        s["fix_badge"], s["fix_title"] = ev["badge"], ev["title"]
        s["fix_diff"] = ev["diff"] if ev["ok"] is False else None
        s["fix_hint"] = ev["hint"] if ev["ok"] is False else None
    bad = [s for s in out if s["fix_hint"]]
    if bad:  # tutmayan (az) ekstrede öneri tek satırı da arasın: tam o tutarda fazla / işareti ters satır
        with connect() as c:
            for s in bad:
                txns = rows(c.execute("SELECT id, txn_date, amount, txn_type, is_deleted FROM transactions "
                                      "WHERE statement_id = ?", (s["id"],)))
                agg = statement_fix.aggregate(txns)
                s["fix_hint"] = statement_fix.hint(s, agg, s["fix_diff"], via_rows=s["check_kind"] == "summary",
                                                   rows=txns)
    return out


def confirm_statement(statement_id: int, on: bool = True) -> bool:
    """Kullanıcı ekstreyi PDF'le karşılaştırıp doğru dedi (denklem tutmasa da): 'Kontrol et' uyarısı çıkmaz."""
    with connect() as c:
        return c.execute("UPDATE statements SET confirmed_at = " + ("CURRENT_TIMESTAMP" if on else "NULL") + " WHERE id = ?",
                         (statement_id,)).rowcount > 0


def delete_statement(statement_id: int) -> None:
    """Ekstreyi ve (başka ekstre aynı dosyayı kullanmıyorsa) saklanan PDF'ini sil."""
    with connect() as c:
        r = c.execute("SELECT file_hash FROM statements WHERE id = ?", (statement_id,)).fetchone()
        c.execute("DELETE FROM statements WHERE id = ?", (statement_id,))
        drop_orphan_spenders(c)
        still_used = r and c.execute("SELECT 1 FROM statements WHERE file_hash = ?", (r["file_hash"],)).fetchone()
    if r and not still_used and re.fullmatch(r"[0-9a-f]{64}", r["file_hash"] or ""):
        remove_file("uploads", f"{r['file_hash']}.pdf")


# ---------------------------------------------------------------- card transactions

def card_transactions(include_deleted: bool = False, period: str | None = None) -> list[dict]:
    """Tüm kart işlemleri; 'period' = ekstre kesim ayı (YYYY-MM). Ortak defter üyesine gizlenenler süzülür.
    period verilirse yalnız o dönemin satırları (kopyalamadan önce süzülür: Planlama her ay için ayrı ister)."""
    from app import book

    def load():
        with connect() as c:
            out = book.filter_card_txns(rows(c.execute(
                f"""SELECT t.*, s.bank, s.card_no AS account, s.period_end, substr(s.period_end, 1, 7) AS period
                    FROM transactions t JOIN statements s ON s.id = t.statement_id
                    {'' if include_deleted else 'WHERE t.is_deleted = 0'}
                    ORDER BY t.txn_date DESC, t.id DESC""")))
            periods = statement_periods(c)  # ekstre dönemiyle aynı (list_statements)
        for r in out:
            r["period"] = periods.get(r["statement_id"], r["period"])
        return out
    # tek istekte birkaç kez okunuyor; çağıran satırı değiştirebilir: kopyası döner
    return [dict(r) for r in _cached("card_txns", load, include_deleted, _viewer()) if not period or r["period"] == period]


CARD_EDITABLE = {"category", "subcategory", "txn_type", "note", "is_deleted", "description", "hidden"}


def update_card_transaction(txn_id: int, fields: dict) -> None:
    fields = {k: v for k, v in fields.items() if k in CARD_EDITABLE}
    if not fields:
        return
    if "category" in fields or "subcategory" in fields:  # elle verilen alt kategori de kurallarla ezilmesin
        fields["category_manual"] = 1
    sets = ", ".join(f"{k} = ?" for k in fields)
    with connect() as c:
        c.execute(f"UPDATE transactions SET {sets} WHERE id = ?", (*fields.values(), txn_id))


# ---------------------------------------------------------------- manual entries

ENTRY_FIELDS = ("entry_date", "description", "amount", "kind", "category", "subcategory", "note", "recurring_id", "skipped",
                "payment", "linked_txn_id", "month", "import_hash", "counterparty", "debt_id", "location", "wallet_id", "account_id",
                "installments", "card_last4", "hidden", "created_by", "receipt_file", "bill_provider", "not_virman",
                "legal_name", "tax_no", "tax_office", "vat_total", "vat_lines", "plate")


def installment_parts(e: dict) -> list[tuple[int, str, float]]:
    """Taksitli kredi kartı harcaması: (sıra, dönem, tutar). Tek çekimde tek parça.
    Bankaların yöntemi (F1.3): her taksit tutar/n'nin kuruşa AŞAĞI yuvarlanmışı, artan kuruşlar İLK taksitte
    (100/6 → 16,70 + 5×16,66; eskiden 5×16,67 + 16,65). Kuruş tam sayısıyla hesaplanır, toplam her zaman tutara eşit."""
    n = int(e.get("installments") or 1)
    if n <= 1 or e.get("payment") != "kredi_karti" or e.get("kind") != "gider":
        return [(0, e["month"], e["amount"])]
    total = money.kurus(e["amount"])
    sign = -1 if total < 0 else 1
    rest = abs(total) // n
    first = abs(total) - rest * (n - 1)
    y, m = map(int, e["month"].split("-"))
    out = []
    for k in range(n):
        mm = (m - 1 + k) % 12 + 1
        yy = y + (m - 1 + k) // 12
        out.append((k, f"{yy:04d}-{mm:02d}", sign * (first if k == 0 else rest) / 100))
    return out


def installment_entries() -> list[dict]:
    """Taksitli kredi kartı harcamaları (tüm aylar). Ortak defter üyesine list_entries gibi süzülür: gizli kayıt, gizli
    kartın ya da hesabın kaydı taksit dilimleriyle de görünmesin (önbellek anahtarında görüntüleyen)."""
    from app import book

    def load():
        with connect() as c:
            return book.filter_entries(rows(c.execute(
                "SELECT * FROM entries WHERE installments > 1 AND payment = 'kredi_karti' AND kind = 'gider'")))
    return [dict(r) for r in _cached("installment_entries", load, _viewer())]


def list_entries(month: str | None = None) -> list[dict]:
    """Kayıtlar (ortak defter üyesine süzülmüş). Damga başına bir kez okunur; çağıran satırı değiştirebilir: kopyası."""
    from app import book, sync

    def load():
        with connect() as c:
            if month:
                out = book.filter_entries(rows(c.execute("SELECT * FROM entries WHERE month = ? ORDER BY entry_date DESC, id DESC", (month,))))
            else:
                out = book.filter_entries(rows(c.execute("SELECT * FROM entries ORDER BY entry_date DESC, id DESC")))
        info = sync.match_info()  # "Dökümle eşleşti" rozeti (eşleşmeyi geri al)
        from app import doc_footer

        for e in out:
            e["match"] = info.get(e["id"])
            if e.get("import_hash") and e.get("description"):
                # eski dökümlerden açıklamaya taşmış sayfa altbilgisi: yalnız gösterimde ayıklanır (kayıt değişmez)
                e["description"] = doc_footer.clean(e["description"])
        return out
    return [dict(e) for e in _cached("list_entries", load, month, _viewer())]


def cycle_start_day() -> int:
    """Ay dönümü günü: 1 = takvim ayı. Ör. 17 → anahtar 2026-11 = 17 Ekim – 16 Kasım, adı "Ekim dönemi"
    (period_name_month; kart kesimlerine hizalı)."""
    v = get_setting("cycle_start_day")
    return int(v) if v and v.isdigit() and 1 <= int(v) <= 28 else 1


def period_of(d, start_day: int | None = None) -> str:
    """Bir tarihin ait olduğu dönem (YYYY-MM). Ay dönümü gününden itibaren bir sonraki ayın dönemi başlar."""
    from datetime import date as _date

    d = _date.fromisoformat(str(d)[:10])
    start = start_day or cycle_start_day()
    y, m = d.year, d.month
    if start > 1 and d.day >= start:
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return f"{y:04d}-{m:02d}"


def period_name_month(month: str, start_day: int | None = None) -> str:
    """Dönem anahtarının ADI hangi ayınki (YYYY-MM). Anahtar (entries.month, kart dönemi) dönemin BİTTİĞİ aydır ve
    değişmez; ad ise dönemin BAŞLADIĞI aydan verilir: ay dönümü 17 → anahtar 2026-12 = 17 Kas – 16 Ara = "Kasım dönemi".
    Ay dönümü genelde maaş/kesim günüdür: "maaş yattı → bu ayın dönemi". Takvim ayında (1) ad = anahtar."""
    start = start_day or cycle_start_day()
    if start <= 1:
        return month
    y, m = map(int, month.split("-"))
    y, m = (y - 1, 12) if m == 1 else (y, m - 1)
    return f"{y:04d}-{m:02d}"


def occurrence_date(month: str, day: int, start_day: int | None = None) -> str:
    """Bir sabit kalemin (ayın `day`'inde) `month` dönemine denk gelen tarihi.
    Dönem = [önceki ayın ay dönümü günü, bu ayın ay dönümü günü - 1]. Ör. ay dönümü 3, maaş 20 →
    Kasım dönemi (3 Eki – 2 Kas) maaşı 20 Ekim'dir.
    Gün o takvim ayının son gününe kırpılır (31'i maaşı Nisan'da 30, Şubat'ta 28/29); eskiden 28'e yuvarlanıyordu ve
    31'i kirası/maaşı 3 gün erken görünüyordu. Ay dönümü 28'den büyük olamadığından (cycle_start_day) tarih yine dönemin
    içinde kalır: day ≥ start ise önceki ayın day'i ≥ start, değilse day < start ≤ 28."""
    import calendar

    start = start_day or cycle_start_day()
    y, m = map(int, month.split("-"))
    if start > 1 and day >= start:
        y, m = (y - 1, 12) if m == 1 else (y, m - 1)
    return f"{y:04d}-{m:02d}-{max(1, min(day, calendar.monthrange(y, m)[1])):02d}"


SALARY_EARLY_DAYS = 5  # maaş dönüm gününden en çok bu kadar TAKVİM günü önce yatıyorsa SONRAKİ dönemin geliridir


def salary_lead(r, month: str, changes: list[dict] | None = None, start_day: int | None = None) -> bool:
    """Maaş kalemi `month` dönemini bir önceki dönemin sonunda yatan maaşla mı fonluyor (kullanıcı kararı 17.11:
    "Bu ay"da her dönemde o dönemi fonlayan TEK maaş). Kural: maaş günü dönüm gününden en çok SALARY_EARLY_DAYS takvim
    günü önceyse maaş SONRAKİ dönemin gelirdir. Ay dönümü 17, maaş 15 → 15 Kas maaşı Kasım dönemi (17 Kas – 16 Ara;
    anahtar 2026-12); ay dönümü 1, maaş 30/31 → 30 Kas maaşı Aralık'ın. Dönemin içinde yatan maaş (gün = dönüm günü ya
    da daha önce) değişmez. Uzaklık en uzun ayla (31 gün) ölçülür: kalemin günü her ay aynı döneme düşer (ay boyu
    değişince maaş bir ay öbür döneme kaymaz; 26'sı maaşı Kasım'da 5, Ekim'de 6 gün önce → hiç kaymaz). Yalnız ayda bir
    maaş kalemleri (_is_salary_recurring); diğer gelirler ve giderler tarihine göre."""
    r = dict(r)
    # bordro hesabı (app/salary.py) kalemin kısmi kopyasını verebilir: tür yoksa gelir sayılır
    if not _is_salary_recurring({"kind": "gelir", "description": "", **r}) or FREQ_DAYS.get(r.get("frequency") or ""):
        return False
    return salary_day_leads(day_at(r, month, changes), start_day or cycle_start_day())


def salary_day_leads(day: int, start: int) -> bool:
    """salary_lead'in saf kuralı: ayın `day`'inde yatan maaş, ay dönümü `start` iken sonraki dönemi mi fonlar."""
    dist = start - day if day < start else start + 31 - day
    return 1 <= dist <= SALARY_EARLY_DAYS


def recurring_due(r, month: str, changes: list[dict] | None = None) -> str:
    """Sabit kalemin `month` dönemindeki beklenen günü (tek kaynak). Ayda bir kalem: occurrence_date; dönemini önceki
    dönemin sonunda yatan maaşla fonlayan maaş kalemi (salary_lead): önceki dönemin içine düşen günü (ay dönümü 17,
    maaş 15: anahtar 2026-12'nin maaşı 15 Kasım)."""
    day = day_at(r, month, changes)
    if salary_lead(r, month, changes):
        return occurrence_date(_shift_month(month, -1), day)
    return occurrence_date(month, day)


def change_period(r, from_month: str, changes: list[dict] | None = None) -> str:
    """Maaş değişikliğinin (from_month = ödemenin TAKVİM ayı) ilk uygulandığı ödemenin dönemi: ay dönümü 17, maaş 15,
    zam 2027-01 → 15 Oca ödemesi → dönem 2027-02. Dönem kaymasız kalemde from_month'un kendisi."""
    return salary_period_of(r, occurrence_date(from_month, min(day_at(r, from_month, changes), 28)), changes)


def salary_period_of(r, d, changes: list[dict] | None = None) -> str:
    """Kalemin GÜNÜNDE (ya da o güne kırpılmış tarihte; bordro takvimi) `d` tarihinde yatan ödemenin dönemi
    (recurring_due'nun tersi): tarihin dönemi; maaş kalemi sonraki dönemi fonluyorsa (salary_lead) sonraki dönem.
    Rastgele tarih için değil (elle/döküm kaydı: _nearest_recurring_month)."""
    p = period_of(d)
    n = _shift_month(p, 1)
    return n if salary_lead(r, n, changes) else p


def _months_around(period: str) -> list[str]:
    y, m = map(int, period.split("-"))
    out = []
    for d in (-1, 0, 1):
        t = y * 12 + (m - 1) + d
        out.append(f"{t // 12:04d}-{t % 12 + 1:02d}")
    return out


def recurring_key(description: str | None, counterparty: str | None) -> str:
    """Tekrarlayan hareketin kimliği: kişiye gidense kişi, değilse işyeri adı (tarih/referans gibi değişen kısımlar atılır)."""
    from app.categorize import fold_key
    from app.textnorm import merchant_name

    if counterparty:
        return "p:" + fold_key(counterparty)
    words = re.sub(r"[\d/.:*-]+", " ", merchant_name(description or "")).split()[:3]
    return "m:" + fold_key(" ".join(words))


def recurring_for(c, data: dict):
    """Kaydın (açıklama, kişi, yön) ait olduğu sabit kalem: aynı ad ya da aynı eşleştirme anahtarı (kişi/işyeri)."""
    name = (data.get("description") or "").strip().casefold()
    key = recurring_key(data.get("description"), data.get("counterparty"))
    return next((r for r in c.execute("SELECT * FROM recurring").fetchall()
                 if r["kind"] == data.get("kind") and (r["description"].strip().casefold() == name
                                                        or (r["match_key"] and r["match_key"] == key))), None)


# Giden havale/transfer → düzenli ödeme (kira, aidat, okul…): adı ve kişisi kalemden farklı olsa da (kalem elle "Kira"
# diye açılmış, havale "Ayşe Örnek · SOKAK KİRA" diye gelmiş) kategori ya da açıklama, tutar ve vade penceresi tutuyorsa
# o dönemin ödemesidir. Vadeden en çok TRANSFER_EARLY_DAYS gün önce (erken ödeme: ay dönümünden bir gün önce yatan kira
# sonraki dönemin kirasıdır) ya da TRANSFER_LATE_DAYS gün sonra (gecikmeli). Tutar kalemin o dönemki tutarının
# 1/TRANSFER_RATIO – TRANSFER_RATIO katı arası (kira artışı tutsun; "eksik tutar" tamamlaması gibi küçük ek ödeme tutmasın).
TRANSFER_EARLY_DAYS = 10
TRANSFER_LATE_DAYS = 15
TRANSFER_RATIO = 1.6
_GENERIC_CATEGORIES = {None, "", "Diğer", "Kategorisiz", "Diğer Gelir"}


def _is_transfer_expense(data: dict) -> bool:
    """Kişiye/hesaba giden para (havale, EFT, FAST; bankadan): kartla, nakitle, altınla, yemek kartıyla ödenen harcama değil."""
    return (data.get("kind") == "gider" and not data.get("wallet_id") and not data.get("debt_id")
            and (data.get("payment") == "havale" or bool(data.get("counterparty")))
            and (data.get("payment") or "havale") in ("havale", "banka"))


def _planned_in(c, rec, month: str) -> float:
    """Sabit kalemin o dönemki tutarı (planned_amount'un brütsüz hâli; aynı bağlantıdan okur: yazma içinde çağrılır)."""
    ov = c.execute("SELECT amount FROM recurring_overrides WHERE recurring_id = ? AND month = ?", (rec["id"], month)).fetchone()
    if ov:
        return ov[0]
    ch = c.execute("SELECT amount FROM recurring_changes WHERE recurring_id = ? AND from_month <= ? "
                   "ORDER BY from_month DESC, id DESC LIMIT 1", (rec["id"], month)).fetchone()
    return ch[0] if ch else rec["amount"]


def transfer_recurring_candidates(c, data: dict) -> list:
    """Giden transferin kategorisi kalemin kategorisiyle aynı (genel kategori değil) ya da kalemin adının bütün kelimeleri
    açıklamada/notta geçen gider sabit kalemleri (tutar ve tarih bakılmaz; çağıran bakar). Transfer değilse boş."""
    from app.textnorm import normalize

    if not _is_transfer_expense(data):
        return []
    cat = data.get("category")
    words = set(normalize(" ".join(x for x in (data.get("description"), data.get("note")) if x)).split())
    out = []
    for rec in c.execute("SELECT * FROM recurring WHERE kind = 'gider' ORDER BY id").fetchall():
        rw = set(normalize(rec["description"] or "").split())
        if (cat not in _GENERIC_CATEGORIES and cat == rec["category"]) or (rw and rw <= words):
            out.append(rec)
    return out


def _transfer_recurring_slots(c, data: dict, exclude_id: int | None = None,
                              cands: list | None = None) -> list[tuple[int, object, str]]:
    """Kategori/açıklama + tutar + vade penceresi kuralıyla (yukarıda) bu giden transferin olabileceği düzenli ödeme
    oluşumları: [(uzaklık gün, sabit kalem, dönem)], en yakını önce. Dolu (o döneme zaten bağlı kayıt var), etkin
    olmayan ve atlanan dönem dışarıda. Kural yalnız ad/kişi anahtarı tutmayan kayıtlar için (recurring_for önce)."""
    from datetime import date as _date

    if not data.get("entry_date") or not money.gt(data.get("amount") or 0, 0):
        return []
    d = _date.fromisoformat(str(data["entry_date"])[:10])
    out = []
    for rec in (transfer_recurring_candidates(c, data) if cands is None else cands):
        taken = {r[0] for r in c.execute("SELECT month FROM entries WHERE recurring_id = ? AND id IS NOT ?",
                                         (rec["id"], exclude_id))}
        for m in _months_around(period_of(d)):
            if m in taken or rec["start_month"] > m or (rec["end_month"] and m > rec["end_month"]):
                continue
            gap = (d - _date.fromisoformat(recurring_due(rec, m))).days  # eksi: vadeden önce
            if not -TRANSFER_EARLY_DAYS <= gap <= TRANSFER_LATE_DAYS:
                continue
            plan = _planned_in(c, rec, m)
            if plan > 0 and not plan / TRANSFER_RATIO <= data["amount"] <= plan * TRANSFER_RATIO:
                continue
            out.append((abs(gap), abs(data["amount"] - plan) / plan if plan > 0 else 1.0, rec, m))
    return [(g, r, m) for g, _, r, m in sorted(out, key=lambda x: (x[0], x[1], x[2]["id"]))]


def _stem_match(want: set[str], have: set[str]) -> bool:
    """Kalemin her kelimesi metinde ya aynen ya da Türkçe ek farkıyla (biri öbürünün ≥4 harfli ön eki) geçiyor mu:
    'EV KIRASI' ↔ 'EV ... KIRA', 'AIDAT' ↔ 'AIDATI'."""
    def hit(w: str) -> bool:
        return any(w == h or (len(h) >= 4 and w.startswith(h)) or (len(w) >= 4 and h.startswith(w)) for h in have)
    return bool(want) and all(hit(w) for w in want)


def dekont_recurring(c, data: dict) -> None:
    """Dekonttan kaydedilen giden havaleyi düzenli ödemeye bağla (S2): önce elle kayıt kuralı (_attach_recurring: ad,
    kişi anahtarı, kategori/açıklama + tutar + vade penceresi). Tutmazsa dekonta özgü ek adaylar, AYNI tutar/vade
    penceresi/doluluk kuralıyla: (a) kalemin adının kelimeleri açıklamada/kişi adında ek farkıyla geçiyor ('Ev kirası'
    ↔ 'Örnek Ev Sahibi · Kira'); (b) aynı kişiye (alıcı adı) daha önce giden havale bu kaleme bağlı. Kalemin hesabı
    belliyse dekontun hesabı aynı olmalı. Bağlanınca kategori genelse kalemin kategorisi yazılır. data yerinde değişir."""
    from app.categorize import fold_key
    from app.textnorm import normalize

    _attach_recurring(c, data)
    if not data.get("recurring_id") and _is_transfer_expense(data):
        words = set(normalize(" ".join(x for x in (data.get("description"), data.get("counterparty"), data.get("note"))
                                       if x)).split())
        prior = set()
        if data.get("counterparty"):
            key = fold_key(data["counterparty"])
            prior = {r[0] for r in c.execute("SELECT DISTINCT recurring_id, counterparty FROM entries "
                                             "WHERE recurring_id IS NOT NULL AND counterparty IS NOT NULL").fetchall()
                     if fold_key(r[1]) == key}
        cands = [rec for rec in c.execute("SELECT * FROM recurring WHERE kind = 'gider' ORDER BY id").fetchall()
                 if (not rec["account_id"] or not data.get("account_id") or rec["account_id"] == data["account_id"])
                 and (rec["id"] in prior or _stem_match(set(normalize(rec["description"] or "").split()), words))]
        if cands and (slots := _transfer_recurring_slots(c, data, cands=cands)):
            data["recurring_id"], data["month"] = slots[0][1]["id"], slots[0][2]
    if data.get("recurring_id") and data.get("category") in _GENERIC_CATEGORIES:
        r = c.execute("SELECT category FROM recurring WHERE id = ?", (data["recurring_id"],)).fetchone()
        if r and r[0]:
            data["category"] = r[0]


RECURRING_BACKFILL_DAYS = 45


def link_recurring_transfers(today=None) -> int:
    """Son RECURRING_BACKFILL_DAYS gündeki, hiçbir şeye bağlı olmayan giden havaleleri _transfer_recurring_slots
    kuralıyla düzenli ödemeye bağla (kural gelmeden yüklenmiş ya da kalem havaleden SONRA açılmış). Tarih sırasıyla,
    her oluşum bir kez; dönem oluşumun dönemi olur. Bölünmüş, fişli, borca/kumbaraya/ekstreye bağlı kayıt ve bakiye
    çapası hariç. İdempotent; içe aktarma sonunda (kullanıcı eylemi) çalışır. Dönüş: bağlanan kayıt sayısı."""
    from datetime import date as _date

    since = ((today or _date.today()) - timedelta(days=RECURRING_BACKFILL_DAYS)).isoformat()
    n = 0
    with connect() as c:
        if not c.execute("SELECT 1 FROM recurring WHERE kind = 'gider' LIMIT 1").fetchone():
            return 0
        es = rows(c.execute(
            "SELECT * FROM entries WHERE kind = 'gider' AND recurring_id IS NULL AND skipped = 0 AND debt_id IS NULL "
            "AND wallet_id IS NULL AND linked_txn_id IS NULL AND receipt_file IS NULL AND entry_date >= ? "
            "AND id NOT IN (SELECT entry_id FROM splits WHERE entry_id IS NOT NULL) "
            "AND id NOT IN (SELECT anchor_entry_id FROM accounts WHERE anchor_entry_id IS NOT NULL) "
            "ORDER BY entry_date, id", (since,)))
        for e in es:
            slots = _transfer_recurring_slots(c, e, e["id"])
            if slots:
                c.execute("UPDATE entries SET recurring_id = ?, month = ? WHERE id = ?", (slots[0][1]["id"], slots[0][2], e["id"]))
                n += 1
    return n


def _recurring_gap(rec, month: str, d) -> int:
    """Kaydın tarihi ile sabit kalemin `month` dönemindeki gününün arası (gün)."""
    from datetime import date as _date

    return abs((_date.fromisoformat(recurring_due(rec, month)) - d).days)


def _nearest_recurring_month(rec, d, taken=()) -> str | None:
    """Sabit kalem dönem kuralı (tek kaynak): tarihin dönemi ve iki komşusundan, sabit kalemin gününe en yakın ve
    `taken` içinde olmayan dönem. Hepsi doluysa None. `taken` boşsa doluluğa bakılmaz (en yakın dönem).
    Ör. ay dönümü 17, kira 17'si: 16 Ekim'de yatan kira Kasım döneminin (17 Eki) kirasıdır, "erken ödendi"."""
    from datetime import date as _date

    d = _date.fromisoformat(str(d)[:10])
    cands = [m for m in _months_around(period_of(d)) if m not in taken]
    return min(cands, key=lambda m: _recurring_gap(rec, m, d)) if cands else None


def _attach_recurring(c, data: dict, exclude_id: int | None = None) -> None:
    """Elle girilen kayıt bir sabit kalemle aynı adı taşıyorsa (ör. "Maaş"), tarihine en yakın boş dönemin
    o sabit kalemine bağla: maaş bir gün erken/geç yatsa da her dönemde tam bir kez sayılır."""
    if data.get("recurring_id") or data.get("skipped"):
        return
    rec = recurring_for(c, data)
    if rec and FREQ_DAYS.get(rec["frequency"] if "frequency" in rec.keys() else None):
        # haftalık / 2 haftalık: dönemde birden çok ödeme olur, hepsi kendi döneminin kalemine bağlanır
        data["recurring_id"], data["month"] = rec["id"], period_of(data["entry_date"])
        return
    if not rec:
        # adı/kişisi tutmayan giden havale: kategori ya da açıklama + tutar + vade penceresi (_transfer_recurring_slots).
        # Bağlanınca dönemi oluşumun dönemi olur (16'sında yatan, 17'si vadeli kira o dönemin kirası: istatistikte orada)
        slots = _transfer_recurring_slots(c, data, exclude_id)
        if slots:
            data["recurring_id"], data["month"] = slots[0][1]["id"], slots[0][2]
        return
    taken = {r["month"] for r in c.execute(
        "SELECT month FROM entries WHERE recurring_id = ? AND id IS NOT ?", (rec["id"], exclude_id))}
    best = _recurring_slot(c, rec, data["entry_date"], data.get("amount"), taken)
    if best is None:
        return  # komşu dönemlerin hepsi dolu (ya da küçük ek ödeme): bağlama, çift kayıt uyarısı görünsün
    data["recurring_id"], data["month"] = rec["id"], best


def _recurring_slot(c, rec, entry_date, amount, taken) -> str | None:
    """Kaydın bağlanacağı sabit kalem dönemi (elle kayıt ve dökümden gelen maaş aynı kural): tarihine en yakın boş
    dönem (_nearest_recurring_month; hafta sonu/bayram yüzünden ay dönümünü aşan geç maaş kendi dönemine). Kendi dönemi
    dolu, komşu döneme kayacaksa: "eksik tutar" gibi küçük ek ödeme sonraki dönemin yerini kapmasın (o dönemin asıl
    ödemesi gelince bağlanamaz, dönem "ödenmedi" kalırdı) → None, tek seferlik kalır."""
    best = _nearest_recurring_month(rec, entry_date, taken)
    if best is None:
        return None
    if taken and best != _nearest_recurring_month(rec, entry_date) and amount:
        plan = _planned_in(c, rec, best)
        if plan > 0 and amount < plan / TRANSFER_RATIO:
            return None
    return best


def explicit_recurring_month(recurring_id: int, entry_date, amount) -> str | None:
    """Sabit kalemi AÇIKÇA verilen yeni kaydın dönemi (POST /api/entries recurring_id; S7): kalem adıyla bağlanan elle
    kayıtla aynı kural (_recurring_slot: tarihine en yakın boş dönem; 30 Eki'de erken yatan 1'i maaşı Kasım'ın). Kalem
    yoksa ya da komşu dönemlerin hepsi doluysa None (çağıran tarihin dönemini kullanır)."""
    with connect() as c:
        rec = c.execute("SELECT * FROM recurring WHERE id = ?", (recurring_id,)).fetchone()
        if not rec:
            return None
        rec = dict(rec)
        taken = {r["month"] for r in c.execute("SELECT month FROM entries WHERE recurring_id = ?", (recurring_id,))}
        return _recurring_slot(c, rec, entry_date, amount, taken)


def attach_recurring_series(rec, entries: list[dict]) -> dict[int, str]:
    """Geçmiş kayıtları (öneri kabulü) yeni kayıtlarla AYNI kuralla bağla: tarih sırasıyla, sabit kalemin gününe en
    yakın boş dönem, her dönem bir kez. Dönüş {kayıt id: dönem}; yazma çağıranda.

    İki tur (ikisi de tarih sırasıyla): önce her kayıt kendi en yakın dönemine (boşsa). Kalanlar (aynı döneme ikinci
    ödeme, ör. bölünmüş kira) yalnız serinin İÇİNDEKİ boş komşu döneme bağlanır; serinin önüne/arkasına (gelecek
    dönem dahil) taşmaz ve kendisinden sonraki kaydın doğal dönemini kapmaz: tek ekstra ödeme bütün seriyi bir dönem
    kaydırmasın (zincirleme kayma), gelecek dönem "ödendi" görünmesin. Bağlanmayan kayıt tek seferlik kalır."""
    es = sorted(entries, key=lambda e: (e["entry_date"], -e["amount"]))
    out: dict[int, str] = {}
    rest = []
    for e in es:
        m = _nearest_recurring_month(rec, e["entry_date"])
        if m in out.values():
            rest.append(e)
        else:
            out[e["id"]] = m
    if out and rest:
        lo, hi = min(out.values()), max(out.values())
        for e in rest:
            m = _nearest_recurring_month(rec, e["entry_date"], set(out.values()))
            if m and lo <= m <= hi:
                out[e["id"]] = m
    return out


def set_cycle_start_day(day: int) -> int:
    """Ay dönümünü değiştir ve elle girilen kayıtların dönemlerini yeniden hesapla."""
    day = max(1, min(28, int(day)))
    old = cycle_start_day()
    set_setting("cycle_start_day", str(day))
    with connect() as c:
        rs = c.execute("SELECT id, entry_date, recurring_id, month FROM entries").fetchall()
        # sabit kalem onayları hangi aya onaylandıysa orada kalır; diğerleri tarihine göre
        c.executemany("UPDATE entries SET month = ? WHERE id = ?",
                      [(period_of(r["entry_date"], day), r["id"]) for r in rs if not r["recurring_id"]])
    if old != day:
        reslot_salary_entries()
    return day


def reslot_salary_entries() -> int:
    """Maaş kalemlerine bağlı kayıtların dönemi yeni ay dönümüne göre (salary_lead değişebilir: ay dönümü 1 → 17 olunca
    15'i maaşı sonraki dönemi fonlar): tarih sırasıyla kalemin gününe en yakın dönem (_nearest_recurring_month). Yalnız
    sonuç her dönemde bir kayıtsa yazılır (aynı döneme iki kayıt düşecekse o kalem olduğu gibi kalır: elle bölünmüş/ek
    ödeme). Dönüş: dönemi değişen kayıt sayısı."""
    with connect() as c:
        recs = [r for r in rows(c.execute("SELECT * FROM recurring")) if _is_salary_recurring(r)]
        by = {r["id"]: rows(c.execute("SELECT id, entry_date, month FROM entries WHERE recurring_id = ? "
                                      "ORDER BY entry_date, id", (r["id"],))) for r in recs}
    upd = []
    for r in recs:
        new = {e["id"]: _nearest_recurring_month(r, e["entry_date"]) for e in by[r["id"]]}
        if len(set(new.values())) == len(new):
            upd += [(m, eid) for eid, m in new.items() if m != next(e["month"] for e in by[r["id"]] if e["id"] == eid)]
    if upd:
        with connect() as c:
            c.executemany("UPDATE entries SET month = ? WHERE id = ?", upd)
    return len(upd)


def salary_funding_periods() -> int:
    """GÖÇ (bir kez, _once "salary_funding_v1"; kullanıcı kararı 17.11): sonraki dönemi fonlayan maaş kalemlerinin
    (salary_lead: maaş dönüm gününden ≤SALARY_EARLY_DAYS gün önce) dönem anahtarlı verisi bir dönem ileri. Eskiden
    ay dönümü 17, maaş 15 → 15 Kas maaşı 2026-11'e (17 Eki – 16 Kas) bağlıydı; artık fonladığı 2026-12'nin geliri.
    Kalem başına (yalnız o dönemdeki günü kurala giren dönemler, iş değişikliğinde gün değişebilir):
      - bağlı kayıtlar (atlanan "bu ay yok" dahil): tarih sırasıyla yeni kuralın en yakın dönemi (_nearest_recurring_month);
        sonuç her dönemde tek kayıt değilse (bölünmüş/ek ödeme) eski dönem + 1 (aynı yapı korunur)
      - maaş değişikliği (zam/iş değişikliği) ve tutar değişikliği başlangıç dönemi, aya özel tutar, kalemin
        başlangıç/bitiş dönemi: + 1 (aynı fiziksel maaşı göstersin)
    Kart, bakiye, kayıt tarihi değişmez. Dönüş: dönemi değişen kayıt sayısı. Etkisi: scripts/olc_maas_fonlama.py."""
    start = cycle_start_day()
    with connect() as c:
        recs = [r for r in rows(c.execute("SELECT * FROM recurring"))
                if _is_salary_recurring(r) and not FREQ_DAYS.get(r.get("frequency") or "")]
        plan = []
        for r in recs:
            changes = rows(c.execute("SELECT * FROM salary_changes WHERE recurring_id = ? ORDER BY from_month, id",
                                     (r["id"],)))

            def fwd(m, r=r, changes=changes):
                return _shift_month(m, 1) if m and salary_day_leads(day_at(r, m, changes), start) else m

            es = rows(c.execute("SELECT id, entry_date, month FROM entries WHERE recurring_id = ? ORDER BY entry_date, id",
                                (r["id"],)))
            plan.append((r, changes, fwd, es))
    n = 0
    for r, changes, fwd, es in plan:
        if not any(fwd(m) != m for m in {r["start_month"], r["end_month"], *(e["month"] for e in es),
                                          *(ch["from_month"] for ch in changes)} if m):
            continue  # kalem hiçbir döneminde sonraki dönemi fonlamıyor
        # yeni kural (göç sonrası anahtarlarla): kayıtların dönemi tarihten
        moved_changes = [{**ch, "from_month": fwd(ch["from_month"])} for ch in changes]
        rr = {**r, "start_month": fwd(r["start_month"]), "end_month": fwd(r["end_month"])}
        by_date = {e["id"]: _nearest_recurring_month_with(rr, moved_changes, e["entry_date"]) for e in es}
        if len(set(by_date.values())) != len(by_date):
            by_date = {e["id"]: fwd(e["month"]) for e in es}
        with connect() as c:
            upd = [(m, e["id"]) for e in es if (m := by_date[e["id"]]) != e["month"]]
            c.executemany("UPDATE entries SET month = ? WHERE id = ?", upd)
            n += len(upd)
            c.executemany("UPDATE salary_changes SET from_month = ? WHERE id = ?",
                          [(fwd(ch["from_month"]), ch["id"]) for ch in changes if fwd(ch["from_month"]) != ch["from_month"]])
            c.executemany("UPDATE recurring_changes SET from_month = ? WHERE id = ?",
                          [(fwd(x["from_month"]), x["id"]) for x in rows(c.execute(
                              "SELECT id, from_month FROM recurring_changes WHERE recurring_id = ?", (r["id"],)))
                           if fwd(x["from_month"]) != x["from_month"]])
            # aya özel tutar: anahtar (kalem, ay) birincil; sondan başa taşınır (bir sonrakinin yerine çakışmasın)
            for (m,) in c.execute("SELECT month FROM recurring_overrides WHERE recurring_id = ? ORDER BY month DESC",
                                  (r["id"],)).fetchall():
                if fwd(m) != m:
                    c.execute("UPDATE OR IGNORE recurring_overrides SET month = ? WHERE recurring_id = ? AND month = ?",
                              (fwd(m), r["id"], m))
            c.execute("UPDATE recurring SET start_month = ?, end_month = ? WHERE id = ?",
                      (rr["start_month"], rr["end_month"], r["id"]))
    return n


def _nearest_recurring_month_with(rec: dict, changes: list[dict], d) -> str:
    """_nearest_recurring_month, kalemin maaş değişiklikleri verilerek (göç: değişiklikler henüz yazılmadı)."""
    from datetime import date as _date

    d = _date.fromisoformat(str(d)[:10])

    def gap(m):
        return abs((_date.fromisoformat(recurring_due(rec, m, changes)) - d).days)
    return min(_months_around(period_of(d)), key=gap)


def suggested_cycle_day() -> int | None:
    """Her kartın OLAĞAN kesim gününün (son 6 ekstre, workdays.usual_day) en geçinden bir gün sonrası: her ekstre
    kendi dönemine düşer. Hafta sonu/bayram yüzünden bir kez kayan kesim ay dönümünü oynatmaz (salınım: 17 → 19 → 17,
    her seferinde bütün kayıtların dönemi yeniden hesaplanırdı); banka kesim gününü gerçekten değiştirirse ya da yeni
    kart eklenirse öneri değişir."""
    from app import workdays

    by_card: dict[str, list[str]] = {}
    with connect() as c:
        for r in c.execute("SELECT card_no, period_end FROM statements ORDER BY period_end"):
            by_card.setdefault(r[0], []).append(r[1])
    days = [d for d in (workdays.usual_day(v) for v in by_card.values()) if d]
    return min(28, max(days) + 1) if days else None


def cycle_mode() -> str:
    """auto: ay dönümü her ekstre yüklemesinde kesim günlerine göre güncellenir; manual: kullanıcı seçti."""
    return get_setting("cycle_mode") or "auto"


def _card_cut_basis(old: dict[str, int] | None) -> tuple[dict[str, int], bool]:
    """Her kartın TEYİTLİ kesim günü ve bu çağrıda değişti mi. Teyit: son iki ekstre aynı günde kesilmiş (banka günü
    gerçekten değiştirdiyse ikinci ekstrede görünür; tatil kayması tek seferliktir) ya da kart yeni (ilk görülüş:
    olağan günü). Ay sonu kesimleri 28'e sabitlenir (28/30/31 farkı değişiklik sayılmaz)."""
    from app import workdays

    by_card: dict[str, list[str]] = {}
    with connect() as c:
        for r in c.execute("SELECT card_no, period_end FROM statements WHERE period_end IS NOT NULL ORDER BY period_end"):
            by_card.setdefault(r[0], []).append(r[1])
    new: dict[str, int] = {}
    changed = False
    for card, ds in by_card.items():
        days = [min(28, int(str(d)[8:10])) for d in ds]
        prev = (old or {}).get(card)
        if len(days) >= 2 and days[-1] == days[-2]:
            day = days[-1]
        elif prev is not None:
            day = prev
        else:
            day = min(28, workdays.usual_day(ds) or days[-1])
        new[card] = day
        changed = changed or prev != day
    return new, changed and old is not None


def auto_update_cycle(force: bool = False) -> int | None:
    """Otomatik moddaysa ay dönümünü kesim günlerine hizala. Değiştiyse yeni günü döner.

    Histerezis (16.11 canlı: öneri kuralı değişince 17 kendiliğinden 16 oldu, bütün kayıtların dönemi yeniden
    hesaplandı): öneri mevcut günden yalnız 1 gün farklıysa gün DEĞİŞMEZ; ancak yeni kart eklendiyse ya da bir kartın
    kesim günü gerçekten değiştiyse (son iki ekstre aynı yeni günü gösteriyor) değişir. ≥2 gün fark, ilk kurulum
    (ay dönümü hiç ayarlanmamış) ve kullanıcının otomatiğe geçmesi (force) doğrudan uygular. Kural değişikliği tek
    başına günü oynatmaz: teyitli kesim günleri (cycle_basis) değişmeden öneri değişse de mevcut gün kalır.
    Otomatik değişiklik cycle_auto_change'e yazılır (arayüz: "Ay dönümü 17 → 16 oldu · Geri al"; undo_cycle_change)."""
    import json as _json

    if cycle_mode() != "auto":
        return None
    raw = get_setting("cycle_basis")
    try:
        old = {str(k): int(v) for k, v in _json.loads(raw).items()} if raw else None
    except (ValueError, TypeError, AttributeError):
        old = None
    basis, evidence = _card_cut_basis(old)
    if basis != old and (basis or old is not None):
        set_setting("cycle_basis", _json.dumps(basis, sort_keys=True))
    sug = suggested_cycle_day()
    cur = cycle_start_day()
    if not sug or sug == cur:
        return None
    first = get_setting("cycle_start_day") is None
    if not (force or first or abs(sug - cur) >= 2 or evidence):
        return None
    set_cycle_start_day(sug)
    if not (force or first):
        from datetime import date as _date

        set_setting("cycle_auto_change", _json.dumps({"from": cur, "to": sug, "at": _date.today().isoformat()}))
    return sug


def cycle_auto_change() -> dict | None:
    """Son otomatik ay dönümü değişikliği {from, to, at} (kullanıcı geri alana/kapatana kadar)."""
    import json as _json

    raw = get_setting("cycle_auto_change")
    try:
        v = _json.loads(raw) if raw else None
    except ValueError:
        return None
    return v if isinstance(v, dict) and v.get("from") and v.get("to") else None


def undo_cycle_change() -> int | None:
    """Otomatik değişikliği geri al: eski güne dön ve elle seçilmiş say (otomatik bir daha oynatmaz)."""
    ch = cycle_auto_change()
    if not ch:
        return None
    set_setting("cycle_mode", "manual")
    day = set_cycle_start_day(int(ch["from"]))
    set_setting("cycle_auto_change", None)
    return day


def create_entry(data: dict) -> int:
    data = {k: data.get(k) for k in ENTRY_FIELDS if k in data}
    if data.get("amount") is not None:  # kuruş altı tutar saklanmaz (içe aktarma, yapay zekâ, döviz çevirisi)
        data["amount"] = money.money(data["amount"])
    month = data.pop("month", None)
    data["month"] = month or period_of(data["entry_date"])
    with connect() as c:
        _attach_recurring(c, data)
        cols = ", ".join(data)
        return c.execute(f"INSERT INTO entries ({cols}) VALUES ({', '.join('?' * len(data))})",
                         tuple(data.values())).lastrowid


def update_entry(entry_id: int, data: dict) -> None:
    data = {k: v for k, v in data.items() if k in ENTRY_FIELDS}
    data.pop("month", None)
    if data.get("amount") is not None:
        data["amount"] = money.money(data["amount"])
    if not data:
        return
    with connect() as c:
        if "entry_date" in data:
            cur = dict(c.execute("SELECT * FROM entries WHERE id = ?", (entry_id,)).fetchone())
            merged = {**cur, **data, "recurring_id": None}
            merged["month"] = period_of(merged["entry_date"])
            _attach_recurring(c, merged, exclude_id=entry_id)
            data["month"], data["recurring_id"] = merged["month"], merged["recurring_id"]
        c.execute(f"UPDATE entries SET {', '.join(f'{k} = ?' for k in data)} WHERE id = ?", (*data.values(), entry_id))


def delete_entry(entry_id: int) -> None:
    """Kaydı sil; fiş fotoğrafı başka kayıtta ya da bir garantinin belgesi olarak kullanılmıyorsa o da gider."""
    with connect() as c:
        r = c.execute("SELECT receipt_file FROM entries WHERE id = ?", (entry_id,)).fetchone()
        c.execute("DELETE FROM entries WHERE id = ?", (entry_id,))
        drop_orphan_spenders(c)
        name = r[0] if r else None
        used = name and (c.execute("SELECT 1 FROM entries WHERE receipt_file = ?", (name,)).fetchone()
                         or c.execute("SELECT 1 FROM own_transfers WHERE receipt_file = ?", (name,)).fetchone()
                         or c.execute("SELECT 1 FROM warranty_files WHERE kind = 'receipts' AND name = ?", (name,)).fetchone())
    if name and not used:
        remove_file("receipts", name)


# ---------------------------------------------------------------- recurring

RECURRING_FIELDS = ("description", "amount", "kind", "category", "day_of_month", "start_month", "end_month", "note", "wallet_id", "account_id",
                    "gross_amount", "advance_pay", "match_key", "frequency", "anchor_date")
FREQ_DAYS = {"weekly": 7, "biweekly": 14}


def recurring_dates(r: dict, month: str) -> list[str]:
    """Sabit kalemin o dönemdeki oluşum günleri: ayda bir → [occurrence_date]; haftalık / 2 haftalık → anchor_date'ten
    7 / 14 günde bir, dönemin içinde kalanlar (period_bounds)."""
    step = FREQ_DAYS.get(r.get("frequency") or "")
    if not step or not r.get("anchor_date"):
        return [recurring_due(r, month)]
    from datetime import date as _date, timedelta as _td

    from app import finance

    p0, p1 = finance.period_bounds(month)
    a = _date.fromisoformat(r["anchor_date"][:10])
    k = max(0, -(-(p0 - a).days // step)) if a < p0 else 0
    d = a + _td(days=step * k)
    out = []
    while d <= p1:
        if d >= p0:
            out.append(d.isoformat())
        d += _td(days=step)
    return out


def list_recurring() -> list[dict]:
    with connect() as c:
        return rows(c.execute("SELECT * FROM recurring ORDER BY kind DESC, amount DESC"))


def _norm_recurring(data: dict) -> dict:
    if "advance_pay" in data:
        if data["advance_pay"] is None:
            data.pop("advance_pay")
        else:
            data["advance_pay"] = int(bool(data["advance_pay"]))
    return data


def create_recurring(data: dict) -> int:
    data = _norm_recurring({k: data.get(k) for k in RECURRING_FIELDS if k in data})
    with connect() as c:
        rid = c.execute(f"INSERT INTO recurring ({', '.join(data)}) VALUES ({', '.join('?' * len(data))})",
                        tuple(data.values())).lastrowid
    if _is_salary_recurring({"category": None, "gross_amount": None, **data}):
        link_salary_entries()  # dökümden önceden gelmiş maaşlar yeni kaleme bağlansın (tahmini maaş üstüne eklenmesin)
    return rid


def update_recurring(rid: int, data: dict) -> None:
    data = _norm_recurring({k: v for k, v in data.items() if k in RECURRING_FIELDS})
    if not data:
        return
    with connect() as c:
        c.execute(f"UPDATE recurring SET {', '.join(f'{k} = ?' for k in data)} WHERE id = ?", (*data.values(), rid))


def delete_recurring(rid: int) -> None:
    with connect() as c:
        c.execute("UPDATE entries SET former_recurring_id = recurring_id WHERE recurring_id = ?", (rid,))
        c.execute("DELETE FROM recurring WHERE id = ?", (rid,))
        drop_orphan_spenders(c)


# ---------------------------------------------------------------- rules

def load_rules(conn) -> list[tuple[str, str]]:
    # Kullanıcı kuralları (düşük priority) varsayılanlardan önce çalışır
    return [(r["pattern"], r["category"]) for r in conn.execute("SELECT pattern, category FROM rules ORDER BY priority, id")]


def load_rules_sub(conn) -> list[tuple[str, str, str | None]]:
    """load_rules ile aynı sıra; üçüncü öğe kuralın alt kategorisi (yoksa None)."""
    return [(r["pattern"], r["category"], r["subcategory"])
            for r in conn.execute("SELECT pattern, category, subcategory FROM rules ORDER BY priority, id")]


def list_rules() -> list[dict]:
    with connect() as c:
        return rows(c.execute("SELECT id, pattern, category, subcategory, priority FROM rules ORDER BY priority, id"))


def add_rule(pattern: str, category: str, priority: int = 10, subcategory: str | None = None) -> int:
    with connect() as c:
        return c.execute("INSERT INTO rules (pattern, category, priority, subcategory) VALUES (?, ?, ?, ?)",
                         (pattern, category, priority, subcategory or None)).lastrowid


def get_rule(rule_id: int) -> dict | None:
    with connect() as c:
        r = c.execute("SELECT id, pattern, category, subcategory, priority FROM rules WHERE id = ?", (rule_id,)).fetchone()
    return dict(r) if r else None


def update_rule(rule_id: int, data: dict) -> None:
    data = {k: v for k, v in data.items() if k in ("pattern", "category", "subcategory", "priority")}
    if data:
        with connect() as c:
            c.execute(f"UPDATE rules SET {', '.join(f'{k} = ?' for k in data)} WHERE id = ?", (*data.values(), rule_id))


def delete_rule(rule_id: int) -> None:
    with connect() as c:
        c.execute("DELETE FROM rules WHERE id = ?", (rule_id,))


def _apply_rules(c) -> int:
    """Elle atanmamış kart işlemleri: ana kategori ve (kuralda varsa) alt kategori güncel kurallardan."""
    rules = load_rules_sub(c)
    rs = c.execute("SELECT id, description, txn_type FROM transactions WHERE category_manual = 0").fetchall()
    c.executemany("UPDATE transactions SET category = ?, subcategory = ? WHERE id = ?",
                  [(*categorize_sub(r["description"], r["txn_type"], rules), r["id"]) for r in rs])
    return len(rs)


def recategorize_all() -> int:
    """Elle atanmamış tüm işlemleri güncel kurallarla yeniden kategorize et."""
    with connect() as c:
        return _apply_rules(c)


# ---------------------------------------------------------------- alt kategoriler

SUBCATEGORY_TABLES = ("transactions", "entries", "rules")  # subcategory sütunu olan tablolar (yeniden adlandır / sil)


def clean_sub_name(name: str | None) -> str | None:
    """Boşlukları sadeleştir; boş → None."""
    n = re.sub(r"\s+", " ", name or "").strip()
    return n or None


def list_subcategories() -> list[dict]:
    """[{id, category, name, position, count}] (kullanıcının sırasıyla). count: bu alt kategorideki işlem + kayıt."""
    def load():
        with connect() as c:
            items = rows(c.execute("SELECT id, category, name, position FROM subcategories ORDER BY category, position, id"))
            used: dict[tuple, int] = {}
            for sql in ("SELECT category, subcategory, COUNT(*) FROM transactions WHERE subcategory IS NOT NULL "
                        "AND is_deleted = 0 GROUP BY category, subcategory",
                        "SELECT category, subcategory, COUNT(*) FROM entries WHERE subcategory IS NOT NULL "
                        "GROUP BY category, subcategory"):
                for r in c.execute(sql):
                    used[(r[0], r[1])] = used.get((r[0], r[1]), 0) + r[2]
        for i in items:
            i["count"] = used.get((i["category"], i["name"]), 0)
        return items
    return [dict(r) for r in _cached("subcategories", load)]


def subcategories_map() -> dict[str, list[str]]:
    """{ana kategori: [alt1, alt2, …]} (kullanıcının sırasıyla)."""
    out: dict[str, list[str]] = {}
    for r in list_subcategories():
        out.setdefault(r["category"], []).append(r["name"])
    return out


def get_subcategory(sid: int) -> dict | None:
    return next((r for r in list_subcategories() if r["id"] == sid), None)


def find_subcategory(category: str | None, name: str | None) -> dict | None:
    """Ana kategorinin altında bu ad (büyük/küçük harf ve Türkçe karakter farkı gözetmeden) var mı?"""
    from app.categorize import fold_key

    if not category or not name:
        return None
    k = fold_key(name)
    return next((r for r in list_subcategories() if r["category"] == category and fold_key(r["name"]) == k), None)


def add_subcategory(category: str, name: str) -> tuple[dict, bool]:
    """(alt kategori, yeni mi). Aynı ana kategori altında aynı ad varsa yenisi açılmaz, var olan döner."""
    if (hit := find_subcategory(category, name)):
        return hit, False
    with connect() as c:
        pos = c.execute("SELECT COALESCE(MAX(position), -1) + 1 FROM subcategories WHERE category = ?", (category,)).fetchone()[0]
        sid = c.execute("INSERT INTO subcategories (category, name, position) VALUES (?, ?, ?)", (category, name, pos)).lastrowid
    return get_subcategory(sid) or {"id": sid, "category": category, "name": name, "position": pos, "count": 0}, True


def rename_subcategory(sid: int, name: str) -> int:
    """Adı değiştir; işlemlere, kayıtlara ve kurallara yansır. Dönen: güncellenen satır sayısı. Aynı ana kategoride
    bu ad başka bir alt kategorideyse ValueError, alt kategori yoksa KeyError."""
    cur = get_subcategory(sid)
    if not cur:
        raise KeyError(sid)
    other = find_subcategory(cur["category"], name)
    if other and other["id"] != sid:
        raise ValueError(f"“{cur['category']}” altında “{other['name']}” zaten var")
    n = 0
    with connect() as c:
        c.execute("UPDATE subcategories SET name = ? WHERE id = ?", (name, sid))
        for t in SUBCATEGORY_TABLES:
            n += c.execute(f"UPDATE {t} SET subcategory = ? WHERE category = ? AND subcategory = ?",
                           (name, cur["category"], cur["name"])).rowcount
    return n


def delete_subcategory(sid: int) -> int:
    """Sil; işlemlerden, kayıtlardan ve kurallardan kaldırılır (ana kategori kalır). Dönen: temizlenen satır sayısı."""
    cur = get_subcategory(sid)
    if not cur:
        raise KeyError(sid)
    n = 0
    with connect() as c:
        c.execute("DELETE FROM subcategories WHERE id = ?", (sid,))
        for t in SUBCATEGORY_TABLES:
            n += c.execute(f"UPDATE {t} SET subcategory = NULL WHERE category = ? AND subcategory = ?",
                           (cur["category"], cur["name"])).rowcount
    return n


def reorder_subcategories(category: str, ids: list[int]) -> None:
    """Ana kategorinin alt kategorilerini bu sırayla diz (listede olmayanlar sona, eski sıralarıyla)."""
    have = [r["id"] for r in list_subcategories() if r["category"] == category]
    order = [i for i in ids if i in have] + [i for i in have if i not in ids]
    with connect() as c:
        c.executemany("UPDATE subcategories SET position = ? WHERE id = ?", [(p, i) for p, i in enumerate(order)])


def known_categories() -> list[str]:
    with connect() as c:
        found = {r[0] for r in c.execute(
            "SELECT category FROM transactions UNION SELECT category FROM entries "
            "UNION SELECT category FROM recurring UNION SELECT category FROM rules") if r[0]}
    return sorted(found)


def category_usage() -> dict[str, int]:
    """Kategori → kullanım sayısı (seçicide sık kullanılanlar üstte)."""
    with connect() as c:
        return {r[0]: r[1] for r in c.execute(
            """SELECT category, COUNT(*) FROM (
                 SELECT category FROM transactions WHERE is_deleted = 0 UNION ALL SELECT category FROM entries)
               WHERE category IS NOT NULL GROUP BY category""")}


# ---------------------------------------------------------------- ödemeler: ekstre + fatura

def auto_mark_paid() -> int:
    """Ekstrelerin ödendi işaretleri ödemelerden yeniden hesaplanır (reassign_statement_payments). Yeni işaretlenen sayısı."""
    return reassign_statement_payments()["marked"]


PAY_GRACE_DAYS = 25  # son ödeme tarihinden sonra geç ödeme penceresi (sonraki kesimi geçmez)


def _statement_windows(sts: list[dict]) -> dict[int, tuple[str, str]]:
    """Ekstre → ödeme penceresi (kesim, bitiş]: aynı kartın sonraki kesimi ya da son ödeme + PAY_GRACE_DAYS (hangisi
    önceyse). Aynı kartta pencereler örtüşmez: her ödeme en fazla bir ekstreye düşer."""
    from datetime import date as _date, timedelta

    by_card: dict[str, list] = {}
    for s in sts:
        by_card.setdefault((s["card_no"] or "")[-4:], []).append(s)
    out = {}
    for lst in by_card.values():
        lst.sort(key=lambda s: s["period_end"])
        for i, s in enumerate(lst):
            pe = _date.fromisoformat(s["period_end"])
            due = _date.fromisoformat(s["due_date"]) if s["due_date"] else pe + timedelta(days=10)
            end = due + timedelta(days=PAY_GRACE_DAYS)
            if i + 1 < len(lst):
                end = min(end, _date.fromisoformat(lst[i + 1]["period_end"]))
            elif s.get("next_period_end"):  # sonraki ekstre henüz yüklenmedi: onun kesimine kadar
                end = min(end, _date.fromisoformat(s["next_period_end"]))
            out[s["id"]] = (s["period_end"], end.isoformat())
    return out


def _payment_evidence(c) -> list[dict]:
    """Kart borcu ödemeleri: banka dökümü (card_payments) + kart ekstresindeki ödeme satırları. Aynı ödeme iki yerde
    görünür (aynı kart, ±0,01, ±5 gün): bir kez sayılır, banka satırı esas."""
    from datetime import date as _date

    bank = [{"key": f"b{r['id']}", "date": r["pay_date"], "amount": round(r["amount"], 2), "last4": r["card_last4"],
             "statement_id": r["statement_id"]} for r in rows(c.execute(
                 "SELECT id, pay_date, amount, card_last4, statement_id FROM card_payments WHERE amount > 0"))]
    card = [{"key": f"t{r['id']}", "date": r["txn_date"], "amount": round(-r["amount"], 2), "last4": (r["card_no"] or "")[-4:],
             "statement_id": None} for r in rows(c.execute(
                 "SELECT t.id, t.txn_date, t.amount, s.card_no FROM transactions t JOIN statements s ON s.id = t.statement_id "
                 "WHERE t.txn_type = 'odeme' AND t.is_deleted = 0 AND t.amount < 0"))]
    out = list(bank)
    for t in card:
        dup = any(b["last4"] in (t["last4"], None) and money.eq(b["amount"], t["amount"])
                  and abs((_date.fromisoformat(b["date"][:10]) - _date.fromisoformat(t["date"][:10])).days) <= 5 for b in bank)
        if not dup:
            out.append(t)
    return sorted(out, key=lambda p: (p["date"], p["key"]))


def reassign_statement_payments(apply: bool = True) -> dict:
    """Ekstrelerin 'ödendi' işaretini TÜM ödemelerden, yükleme sırasından bağımsız yeniden hesapla.

    Her ödeme en fazla bir ekstreye atanır: kart son 4 hanesi biliniyorsa o kartın, ödeme tarihini içeren penceredeki
    ekstresine; bilinmiyorsa penceresi tutan ekstrelerden tutarı borç ya da asgariyle eşleşene (önce tam borç). Bir
    ekstreye düşen ödemeler toplanır (kısmi ödemeler); toplam asgariyi (yoksa borcu) karşılıyorsa ödendi: paid_amount =
    toplam, paid_at = son ödeme. Kullanıcının elle işaretlediği / geri aldığı ekstreye (paid_source 'elle') dokunulmaz.
    Kaynağı bilinmeyen eski işaret: ödemelerden birine denk geliyorsa yeniden hesaplanır, gelmiyorsa (elle) korunur.
    Dönüş: {marked, cleared, changed: [...]}."""
    with connect() as c:
        # kart Excel'inden üretilen ekstrenin borcu kurgu: ödemeler ona yazılmaz (gerçek ekstre gelince ona gider)
        sts = rows(c.execute("SELECT id, card_no, bank, period_end, due_date, next_period_end, total_debt, min_payment, "
                             "paid_amount, paid_at, paid_source FROM statements WHERE COALESCE(source, '') <> 'excel'"))
        pays = _payment_evidence(c)
    win = _statement_windows(sts)
    manual = {s["id"] for s in sts if s["paid_source"] == "elle"}
    assigned: dict[int, list] = {s["id"]: [] for s in sts}
    for p in pays:
        if p["statement_id"] in manual:  # elle ödenen ekstreye bağlı ödeme: orada kalır
            continue
        cands = [s for s in sts if s["id"] not in manual and win[s["id"]][0] < p["date"][:10] <= win[s["id"]][1]]
        if p["last4"]:
            cands = [s for s in cands if (s["card_no"] or "")[-4:] == p["last4"]]
        else:  # kart bilinmiyor (başka bankanın kartına EFT): tutar borç ya da asgariyle tutmalı
            cands = [s for s in cands if abs((s["total_debt"] or 0) - p["amount"]) <= 1
                     or abs((s["min_payment"] or -9) - p["amount"]) <= 1]
            cands.sort(key=lambda s: (abs((s["total_debt"] or 0) - p["amount"]) > 1, s["period_end"]))
        # borcu kapanmış ekstreye sonraki ödeme yazılmaz (sonraki dönemin ödemesidir; o ekstre yüklenince ona gider)
        cands = [s for s in cands if round(sum(x["amount"] for x in assigned[s["id"]]), 2) < (s["total_debt"] or 0) - 1]
        if cands:
            assigned[cands[0]["id"]].append(p)
    evidence = {(p["amount"], p["date"][:10]) for p in pays}
    changed, marked, cleared = [], 0, 0
    for s in sts:
        if s["id"] in manual:
            continue
        ps = assigned[s["id"]]  # tarih sırasıyla
        total = round(sum(p["amount"] for p in ps), 2)
        need = s["min_payment"] if s["min_payment"] else s["total_debt"]
        new = (None, None)
        if ps and need is not None and total >= need - 1:
            # paid_at: borcun kapandığı ödeme; kapanmadıysa asgarinin karşılandığı ödeme
            target = (s["total_debt"] or 0) - 1 if total >= (s["total_debt"] or 0) - 1 else need - 1
            run = 0.0
            for p in ps:
                run += p["amount"]
                if run >= target:
                    new = (total, p["date"][:10])
                    break
        old = (s["paid_amount"], s["paid_at"])
        if new == (None, None) and old != (None, None) and s["paid_source"] != "auto":
            # kaynağı bilinmeyen eski işaret: bir ödemeye denk gelmiyorsa kullanıcı elle girmiştir, korunur
            if not any(abs(a - (old[0] or 0)) <= 1 and d == old[1] for a, d in evidence):
                continue
        if new != old:
            changed.append({"id": s["id"], "card": s["card_no"], "period_end": s["period_end"], "total_debt": s["total_debt"],
                            "was": old, "now": new, "payments": [(p["date"], p["amount"]) for p in ps]})
            marked += old[1] is None and new[1] is not None
            cleared += old[1] is not None and new[1] is None
    if apply and changed:
        with connect() as c:
            for ch in changed:
                c.execute("UPDATE statements SET paid_amount = ?, paid_at = ?, paid_source = ? WHERE id = ?",
                          (*ch["now"], "auto" if ch["now"][1] else None, ch["id"]))
    return {"marked": marked, "cleared": cleared, "changed": changed}


_KEEP = object()  # mark_statement_paid: account_id hiç verilmedi (mevcut bağlı hesabı koru)


def mark_statement_paid(sid: int, amount: float | None, paid_at: str | None, account_id=_KEEP) -> dict:
    """Kart ekstresi ödendi. Gider eklenmez: kart harcamaları zaten ekstreden sayılıyor.

    account_id (banka/nakit) verilirse ödeme o hesaptan çıkan bir kart ödemesi kaydıdır (card_payments; gider değil,
    hesabın bakiyesi düşer). Aynı hesapta, aynı tutarda (±0,01), ±3 gün içinde dökümden gelmiş bir kart ödemesi zaten
    varsa yeni kayıt açılmaz, o bağlanır; döküm sonradan gelirse elle girilen kayıt dökümün satırı olur (import_bank_rows).

    Zaten ödenmiş ekstrede (düzeltme):
      account_id verilmedi (_KEEP) → bağlı elle kaydın hesabı korunur, tutarı/tarihi yeni değerlere güncellenir;
      account_id None → bağlı elle kayıt silinir (bakiye geri gelir);
      account_id X → elle kayıt X hesabına taşınır ve güncellenir (yoksa açılır).
    Dökümden gelmiş bağlı kayda hiçbir durumda tutar/tarih yazılmaz; tutarı farklıysa 'warning' döner.

    Hesabı belirsiz ödeme (yetenek statement_pay_account): ilk işaretlemede account_id verilmediyse (_KEEP: hızlı Ödendi,
    eski istemci, "Bilmiyorum") dökümden gelmiş bağsız aynı ödeme aranır (_unknown_payment_candidate), bulunursa ona
    bağlanır (linked); bulunmazsa ödeme hiçbir hesaptan düşmedi, unknown_statement_payments'ta
    görünür ve döküm gelince link_unknown_statement_payments bağlar. account_id None ("Hesaptan değil", "Nakit"
    hesabı yok): paid_via = 'disarida', belirsiz sayılmaz. _KEEP ile düzeltmede paid_via korunur.
    amount None: ödeme geri alınır — elle girilmiş bağlı kayıt silinir, dökümden gelmişse yalnız bağ kopar.
    Dönüş: {card_payment_id, linked (dökümden gelen kayda bağlı), link: 'elle'|'dokum'|None, warning?}."""
    amount = money.money(amount)
    with connect() as c:
        if amount is None:
            c.execute("DELETE FROM card_payments WHERE statement_id = ? AND import_hash IS NULL", (sid,))
            c.execute("UPDATE card_payments SET statement_id = NULL WHERE statement_id = ?", (sid,))
            # kullanıcı geri aldı: otomatik eşleme bu ekstreyi yeniden işaretlemez
            c.execute("UPDATE statements SET paid_amount = NULL, paid_at = NULL, paid_source = 'elle', paid_via = NULL "
                      "WHERE id = ?", (sid,))
            return {"card_payment_id": None, "linked": False, "link": None}
        c.execute("UPDATE statements SET paid_amount = ?, paid_at = ?, paid_source = 'elle', paid_marked_at = CURRENT_TIMESTAMP, "
                  "paid_via = CASE ? WHEN 'yok' THEN 'disarida' WHEN 'kalsin' THEN paid_via ELSE NULL END WHERE id = ?",
                  (amount, paid_at, "yok" if account_id is None else "kalsin" if account_id is _KEEP else "hesap", sid))
        manual = c.execute("SELECT * FROM card_payments WHERE statement_id = ? AND import_hash IS NULL", (sid,)).fetchone()
        dokum = c.execute("SELECT * FROM card_payments WHERE statement_id = ? AND import_hash IS NOT NULL", (sid,)).fetchone()
        if dokum:  # dökümün satırı gerçektir: ona yazılmaz; elle kopya varsa (olmamalı) silinir
            c.execute("DELETE FROM card_payments WHERE statement_id = ? AND import_hash IS NULL", (sid,))
            out = {"card_payment_id": dokum["id"], "linked": True, "link": "dokum"}
            if money.ne(dokum["amount"], amount):
                out["warning"] = (f"Dökümdeki ödeme {money.tl(dokum['amount'])} ({dokum['pay_date']}); ekstreye {money.tl(amount)} "
                                  "yazıldı, hesap hareketi değişmedi")
            return out
        if account_id is _KEEP:
            if not manual:
                # hesabı söylenmedi (hızlı "Ödendi", eski istemci, "Bilmiyorum"): dökümden gelmiş, hiçbir ekstreye bağlı
                # olmayan aynı ödeme varsa (herhangi bir hesap) ona bağlanır; yoksa hesabı belirsiz kalır, döküm
                # gelince link_unknown_statement_payments bağlar (o zamana kadar Harcanabilir'den düşülür)
                via = c.execute("SELECT paid_via FROM statements WHERE id = ?", (sid,)).fetchone()["paid_via"]
                found = None if via else _unknown_payment_candidate(c, sid, amount, paid_at)
                if found:
                    c.execute("UPDATE card_payments SET statement_id = ? WHERE id = ?", (sid, found))
                    return {"card_payment_id": found, "linked": True, "link": "dokum"}
                return {"card_payment_id": None, "linked": False, "link": None}  # hesabı belirsiz (via yoksa)
            c.execute("UPDATE card_payments SET amount = ?, pay_date = ? WHERE id = ?", (amount, paid_at, manual["id"]))
            return {"card_payment_id": manual["id"], "linked": False, "link": "elle"}
        if account_id is None:
            c.execute("DELETE FROM card_payments WHERE statement_id = ? AND import_hash IS NULL", (sid,))
            return {"card_payment_id": None, "linked": False, "link": None}
        acc = c.execute("SELECT id, name FROM accounts WHERE id = ? AND kind IN ('banka', 'nakit')", (account_id,)).fetchone()
        if not acc:
            raise ValueError("Hesap bulunamadı (banka ya da nakit olmalı)")
        if manual:
            c.execute("UPDATE card_payments SET amount = ?, pay_date = ?, account_id = ?, account = ? WHERE id = ?",
                      (amount, paid_at, account_id, acc["name"], manual["id"]))
            return {"card_payment_id": manual["id"], "linked": False, "link": "elle"}
        st = c.execute("SELECT bank, card_no FROM statements WHERE id = ?", (sid,)).fetchone()
        found = c.execute(
            "SELECT id FROM card_payments WHERE import_hash IS NOT NULL AND statement_id IS NULL AND account_id = ? "
            "AND ROUND(amount * 100) = ? AND pay_date BETWEEN date(?, '-3 days') AND date(?, '+3 days') "
            "ORDER BY ABS(julianday(pay_date) - julianday(?)) LIMIT 1", (account_id, money.kurus(amount), paid_at, paid_at, paid_at)).fetchone()
        if found:
            c.execute("UPDATE card_payments SET statement_id = ? WHERE id = ?", (sid, found["id"]))
            return {"card_payment_id": found["id"], "linked": True, "link": "dokum"}
        cid = c.execute("INSERT INTO card_payments (pay_date, amount, card_last4, account, description, account_id, "
                        "statement_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)",
                        (paid_at, amount, (st["card_no"] or "")[-4:] or None, acc["name"],
                         f"Kart ödemesi · {st['bank']} •••• {(st['card_no'] or '')[-4:]}", account_id, sid)).lastrowid
        return {"card_payment_id": cid, "linked": False, "link": "elle"}


CYCLE_OUTSIDE = "disarida"  # card_payments.account: "Hesaptan değil / nakit" denmiş döngü ödemesi (belirsiz sayılmaz)


def add_cycle_payment(card_no: str, bank: str, amount: float, paid_at: str, account_id=_KEEP) -> dict:
    """Ekstresi yüklenmemiş döngüye elle kart ödemesi (finance.cycle_payments okur; statement_id boş). Hesap, ekstre
    Ödendi'siyle (mark_statement_paid / B1) aynı üç hâl:
      account_id X     → o hesaptan çıkan ödeme (bakiye düşer); aynı hesapta, aynı tutarda, ±3 gün içinde dökümden
                         gelmiş ekstreye bağlanmamış kart ödemesi varsa yeni kayıt açılmaz (o bağlanır, linked);
      account_id None  → hesaptan değil (nakit / takip edilmeyen hesap): account = CYCLE_OUTSIDE, belirsiz sayılmaz;
      verilmedi (_KEEP)→ HESABI BELİRSİZ: account_id ve account boş. unknown_statement_payments'ta (çapa kuralıyla
                         düşülür) ve döküm gelince link_unknown_statement_payments dökümdeki aynı ödemeyle birleştirir
                         (elle kayıt silinir; çift sayım yok).
    Ekstre yüklenince reassign_statement_payments ödemeyi ona atar. Dönüş: {card_payment_id, linked}."""
    amount = money.money(amount)
    last4 = (card_no or "")[-4:] or None
    with connect() as c:
        acc = None
        outside = account_id is None
        if account_id is _KEEP:
            account_id = None
            found = _unknown_cycle_candidate(c, last4, amount, paid_at) or _dokum_gider_to_card_payment(
                c, last4, amount, paid_at, f"Kart ödemesi · {bank} •••• {last4 or ''}".strip())
            if found:  # döküm zaten gelmiş: belirsiz değil, o ödeme döngüye sayılır (kart hanesi yazılır: H4)
                if last4:
                    c.execute("UPDATE card_payments SET card_last4 = COALESCE(card_last4, ?) WHERE id = ?", (last4, found))
                return {"card_payment_id": found, "linked": True}
        elif account_id is not None:
            acc = c.execute("SELECT id, name FROM accounts WHERE id = ? AND kind IN ('banka', 'nakit')", (account_id,)).fetchone()
            if not acc:
                raise ValueError("Hesap bulunamadı (banka ya da nakit olmalı)")
            found = c.execute(
                "SELECT id FROM card_payments WHERE import_hash IS NOT NULL AND statement_id IS NULL AND account_id = ? "
                "AND ROUND(amount * 100) = ? AND pay_date BETWEEN date(?, '-3 days') AND date(?, '+3 days') LIMIT 1",
                (account_id, money.kurus(amount), paid_at, paid_at)).fetchone()
            if found:
                if last4:
                    c.execute("UPDATE card_payments SET card_last4 = COALESCE(card_last4, ?) WHERE id = ?", (last4, found["id"]))
                return {"card_payment_id": found["id"], "linked": True}
        cid = c.execute("INSERT INTO card_payments (pay_date, amount, card_last4, account, description, account_id, "
                        "created_at) VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)",
                        (paid_at, amount, last4, acc["name"] if acc else (CYCLE_OUTSIDE if outside else None),
                         f"Kart ödemesi · {bank} •••• {last4 or ''}".strip(), account_id)).lastrowid
        return {"card_payment_id": cid, "linked": False}


def _unknown_cycle_candidate(c, last4: str | None, amount: float, paid_at: str) -> int | None:
    """Belirsiz döngü ödemesinin dökümdeki karşılığı: ekstreye bağlı olmayan, dökümden gelmiş kart ödemesi; aynı tutar,
    tarih −20 / +7 gün (_unknown_payment_candidate ile aynı pencere), kart hanesi biliniyorsa aynı. En yakın tarih."""
    r = c.execute(
        "SELECT id FROM card_payments WHERE import_hash IS NOT NULL AND import_hash NOT LIKE 'mail:%' "
        "AND statement_id IS NULL AND ROUND(amount * 100) = ? AND pay_date BETWEEN date(?, '-20 days') AND date(?, '+7 days') "
        "AND (card_last4 IS NULL OR ? IS NULL OR card_last4 = ?) ORDER BY ABS(julianday(pay_date) - julianday(?)) LIMIT 1",
        (money.kurus(amount), paid_at, paid_at, last4, last4, paid_at)).fetchone()
    return r["id"] if r else None


def _dokum_gider_to_card_payment(c, last4: str | None, amount: float, paid_at: str, desc: str) -> int | None:
    """Döngüye hesapsız "Ödendi": dökümde kart ödemesi 'KART' kelimesi olmadan ve hiçbir ekstreyle tutmadan geldiyse
    sıradan GİDER kaydı olmuştur (H2, lead 16.11). Aynı tutar, tarih −20 / +7 gün, banka hesabına bağlı, sabit kaleme /
    kart satırına bağlanmamış dökümden gelen gider → kart ödemesine çevrilir (gider sayılmaz; parmak izi taşınır, döküm
    yeniden yüklenince çift kayıt olmaz). Dönüş: yeni card_payments id ya da None."""
    e = c.execute(
        "SELECT e.id, e.entry_date, e.amount, e.description, e.import_hash, e.account_id, a.name AS acc FROM entries e "
        "JOIN accounts a ON a.id = e.account_id WHERE e.kind = 'gider' AND e.import_hash IS NOT NULL "
        "AND e.import_hash NOT LIKE 'mail:%' AND e.skipped = 0 AND e.recurring_id IS NULL AND e.linked_txn_id IS NULL "
        "AND a.kind IN ('banka', 'nakit') AND ROUND(e.amount * 100) = ? "
        "AND e.entry_date BETWEEN date(?, '-20 days') AND date(?, '+7 days') "
        "ORDER BY ABS(julianday(e.entry_date) - julianday(?)) LIMIT 1",
        (money.kurus(amount), paid_at, paid_at, paid_at)).fetchone()
    if not e:
        return None
    c.execute("DELETE FROM entries WHERE id = ?", (e["id"],))
    return c.execute("INSERT INTO card_payments (pay_date, amount, card_last4, account, description, import_hash, account_id, "
                     "created_at) VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)",
                     (e["entry_date"], e["amount"], last4, e["acc"], (e["description"] or desc)[:300], e["import_hash"],
                      e["account_id"])).lastrowid


def remove_cycle_payments(card_no: str, cut: str) -> int:
    """Kesimden sonraki, ekstreye bağlanmamış ELLE girilmiş döngü ödemelerini sil (dökümdekiler kalır)."""
    with connect() as c:
        return c.execute("DELETE FROM card_payments WHERE import_hash IS NULL AND statement_id IS NULL AND card_last4 = ? "
                         "AND pay_date > ?", ((card_no or "")[-4:], cut)).rowcount


UNKNOWN_PAY_DAYS = 60  # hesabı belirsiz ödeme bu kadar günden eskiyse artık aranmaz (bakiyeler o zamandan beri güncellendi)


def _unknown_payment_candidate(c, sid: int, amount: float, paid_at: str | None) -> int | None:
    """Hesabı belirsiz ödenen ekstrenin dökümdeki karşılığı: hiçbir ekstreye bağlı olmayan, dökümden gelmiş kart ödemesi;
    aynı tutar (kuruşu kuruşuna), ödeme tarihi ekstre kesiminden sonra ve işaretlenen günün en çok 20 gün öncesi ile
    7 gün sonrası arasında (kullanıcı ödemeyi sonradan da işaretler), kart son 4 hanesi biliniyorsa aynı. En yakın tarih."""
    st = c.execute("SELECT card_no, period_end FROM statements WHERE id = ?", (sid,)).fetchone()
    if not st or not paid_at:
        return None
    last4 = (st["card_no"] or "")[-4:] or None
    r = c.execute(
        "SELECT id FROM card_payments WHERE import_hash IS NOT NULL AND import_hash NOT LIKE 'mail:%' "
        "AND statement_id IS NULL AND ROUND(amount * 100) = ? AND pay_date > ? "
        "AND pay_date BETWEEN date(?, '-20 days') AND date(?, '+7 days') "
        "AND (card_last4 IS NULL OR ? IS NULL OR card_last4 = ?) "
        "ORDER BY ABS(julianday(pay_date) - julianday(?)) LIMIT 1",
        (money.kurus(amount), st["period_end"], paid_at, paid_at, last4, last4, paid_at)).fetchone()
    return r["id"] if r else None


def link_unknown_statement_payments() -> int:
    """Hesabı belirsiz ödenmiş (elle, bağlı kart ödemesi yok, 'disarida' değil) ekstreleri dökümden gelen kart
    ödemeleriyle eşle (statement_id yazılır): ödeme artık o hesabın dökümünde, bakiyeye yansımış; "hesabı belirsiz"
    kalemi kapanır, çift düşüm olmaz. Döküm yüklendikten sonra çağrılır. Bağlanan sayısı."""
    n = 0
    with connect() as c:
        sts = c.execute(
            "SELECT s.id, s.paid_amount, s.paid_at FROM statements s WHERE s.paid_source = 'elle' AND s.paid_at IS NOT NULL "
            "AND COALESCE(s.paid_amount, 0) > 0 AND s.paid_via IS NULL AND COALESCE(s.source, '') <> 'excel' "
            "AND s.paid_at >= date('now', ?) "
            "AND NOT EXISTS (SELECT 1 FROM card_payments cp WHERE cp.statement_id = s.id) ORDER BY s.paid_at",
            (f"-{UNKNOWN_PAY_DAYS + 20} days",)).fetchall()
        for s in sts:
            found = _unknown_payment_candidate(c, s["id"], s["paid_amount"], s["paid_at"])
            if found:
                c.execute("UPDATE card_payments SET statement_id = ? WHERE id = ?", (s["id"], found))
                n += 1
        # ekstresi yüklenmemiş döngünün belirsiz elle ödemesi (add_cycle_payment, hesap verilmedi): dökümdeki aynı ödeme
        # gelince elle kayıt silinir; döngüye artık dökümdeki sayılır (tek ödeme, bakiye dökümden)
        for r in c.execute("SELECT id, card_last4, amount, pay_date FROM card_payments WHERE import_hash IS NULL "
                           "AND statement_id IS NULL AND account_id IS NULL AND account IS NULL").fetchall():
            if _unknown_cycle_candidate(c, r["card_last4"], r["amount"], r["pay_date"]):
                c.execute("DELETE FROM card_payments WHERE id = ?", (r["id"],))
                n += 1
    return n


UNKNOWN_FRESH_DAYS = 14  # aday hesabın çapası bundan eskiyse belirsiz ödeme düşülmez (bayat hesap: giriş/çıkış da eksik)
UNKNOWN_PAY_WINDOW = 20  # kesimden son ödeme + bu kadar gün içindeki kart ödemesi o ekstrenin (finance_audit.PAY_WINDOW)


def unknown_statement_payments(today: str | None = None, statements: list[dict] | None = None,
                               accounts: list[dict] | None = None) -> list[dict]:
    """Hesabı belli olmayan kart ekstresi ödemeleri: elle "ödendi" denmiş, hangi hesaptan çıktığı söylenmemiş
    (bağlı kart ödemesi kaydı yok; 'Hesaptan değil / nakit' de denmemiş), son UNKNOWN_PAY_DAYS gün. Hepsi uyarıda
    ("hesabı belli değil — seç"). TUTARI MUHAFAZAKÂR kuralla düşülür (lead 16.11, canlı kopya: şüphede DÜŞME, UYAR) —
    deducted yalnız şunların HEPSİ doğruysa:
      (a) işaretlenme anı biliniyor (paid_marked_at; döngü ödemesinde created_at) — eski kayıt düşülmez;
      (b) aynı ödemenin bağsız karşılığı YOK: ekstreye bağlanmamış dökümden kart ödemesi (son 4 hane tutuyor ya da
          hanesizse tutar ±1) ya da dökümden aynı tutarlı (±1) gider, kesim → son ödeme + UNKNOWN_PAY_WINDOW gün
          (döngüde ödeme günü −20 / +7). Karşılık varsa ödeme bir bakiyede: düşülmez. Okumada eşleştirilir, YAZILMAZ;
      (c) aday hesapların HİÇBİRİNİN çapası (döküm dahil, her kaynak) ödemeden sonra değil: as_of > ödeme günü ya da
          aynı gün updated_at > işaretlenme anı ise ödeme o bakiyenin içinde (döküm kapanış bakiyesi o güne kadarki her
          ödemeyi içerir);
      (d) aday hesaplardan en az birinin çapası GÜNCEL (≤ UNKNOWN_FRESH_DAYS gün): bayat hesapta giriş/çıkış da eksik,
          yalnız ödemeyi düşmek çift sayım olurdu (hesap_guncel_degil uyarısı ayrıca çıkar).
    Adaylar: kartın son ödendiği hesap (last_pay_accounts) + kartla aynı bankadaki banka hesapları; yoksa bütün
    banka/nakit hesapları. Karar defterin TÜM hesaplarıyla (ortak defter üyesi = sahip). `accounts` kullanılmaz (eski
    imza). Dönüş: [{statement_id, title, bank, card_no, amount, paid_at, deducted, reason}] (ödeme tarihine göre);
    reason: düşülmediyse neden (isaretlenme_yok | karsilik_var | capa_sonra | capa_bayat), düşüldüyse None."""
    from datetime import date as _date, timedelta as _td

    from app import book
    from app.bank_import import short_bank

    day = today or _date.today().isoformat()
    d0 = _date.fromisoformat(day)
    since = (d0 - _td(days=UNKNOWN_PAY_DAYS)).isoformat()
    with book.owner_view():  # çapa kararı görünürlükten bağımsız
        accs = [a for a in list_accounts() if a.get("as_of") and (a.get("kind") or "banka") in ("banka", "nakit")]
    if not accs:
        return []
    hints = last_pay_accounts()
    with connect() as c:
        bank_pays = rows(c.execute("SELECT id, pay_date, amount, card_last4 FROM card_payments WHERE import_hash IS NOT NULL "
                                   "AND import_hash NOT LIKE 'mail:%' AND statement_id IS NULL AND amount > 0"))
        bank_gider = rows(c.execute("SELECT entry_date AS pay_date, amount FROM entries WHERE kind = 'gider' "
                                    "AND import_hash IS NOT NULL AND import_hash NOT LIKE 'mail:%' AND skipped = 0 "
                                    "AND recurring_id IS NULL AND linked_txn_id IS NULL AND entry_date >= ?", (since,)))

    def adaylar(bank: str | None, last4: str | None) -> list[dict]:
        sb = short_bank(bank).casefold() if bank else None
        ids = {hints.get(last4)} if last4 else set()
        out = [a for a in accs if a["id"] in ids or (sb and a.get("kind") == "banka"
                                                     and short_bank(a["name"]).casefold() == sb)]
        return out or accs

    def karsilik(lo: str, hi: str, amount: float, last4: str | None) -> bool:
        for p in bank_pays:
            if lo < p["pay_date"][:10] <= hi and (p["card_last4"] == last4 if p["card_last4"] and last4
                                                  else money.le(abs(p["amount"] - amount), 1)):
                return True
        return any(lo < g["pay_date"][:10] <= hi and money.le(abs(g["amount"] - amount), 1) for g in bank_gider)

    def neden(pd: str, marked: str | None, window: tuple[str, str], amount: float, bank: str | None,
              last4: str | None) -> str | None:
        if not marked:
            return "isaretlenme_yok"
        if karsilik(window[0], window[1], amount, last4):
            return "karsilik_var"
        cands = adaylar(bank, last4)
        for a in cands:
            ad = a["as_of"][:10]
            if ad > pd or (ad == pd and (a.get("updated_at") or "") > marked):
                return "capa_sonra"
        if not any((d0 - _date.fromisoformat(a["as_of"][:10])).days <= UNKNOWN_FRESH_DAYS for a in cands):
            return "capa_bayat"
        return None

    def item(base: dict, why: str | None) -> dict:
        return {**base, "deducted": why is None, "reason": why}

    out = []
    for s in list_statements() if statements is None else statements:
        if (s.get("paid_source") != "elle" or not s.get("paid_at") or not (s.get("paid_amount") or 0) > 0
                or s.get("paid_via") or s.get("paid_link") or s.get("source") == "excel"):
            continue
        pd = s["paid_at"][:10]
        if pd < since or pd > day:
            continue
        due = s.get("due_date") or s["period_end"]
        win = (s["period_end"][:10], (_date.fromisoformat(due[:10]) + _td(days=UNKNOWN_PAY_WINDOW)).isoformat())
        l4 = (s.get("card_no") or "")[-4:] or None
        out.append(item({"statement_id": s["id"], "title": f"{s['bank']} {s['card_no']}", "bank": s["bank"],
                         "card_no": s["card_no"], "amount": round(s["paid_amount"], 2), "paid_at": pd},
                        neden(pd, s.get("paid_marked_at"), win, s["paid_amount"], s.get("bank"), l4)))
    # ekstresi yüklenmemiş döngüye hesabı verilmeden girilen ödeme (add_cycle_payment): aynı kavram, aynı kural
    # (işaretlenme anı = created_at; karşılık penceresi ödeme günü −20 / +7). statement_id None, card_payment_id, cycle
    with connect() as c:
        cyc = rows(c.execute("SELECT id, pay_date, amount, card_last4, description, created_at FROM card_payments "
                             "WHERE import_hash IS NULL AND statement_id IS NULL AND account_id IS NULL AND account IS NULL "
                             "AND amount > 0 AND pay_date BETWEEN ? AND ?", (since, day)))
    banks = {(x.get("card_no") or "")[-4:]: x.get("bank") for x in sorted(list_statements(), key=lambda x: x["period_end"])}
    for r in cyc:
        pd = r["pay_date"][:10]
        pdd = _date.fromisoformat(pd)
        win = ((pdd - _td(days=21)).isoformat(), (pdd + _td(days=7)).isoformat())
        out.append(item({"statement_id": None, "card_payment_id": r["id"], "cycle": True,
                         "title": (r["description"] or "Kart ödemesi").replace("Kart ödemesi · ", ""), "bank": None,
                         "card_no": r["card_last4"], "amount": round(r["amount"], 2), "paid_at": pd},
                        neden(pd, r["created_at"], win, r["amount"], banks.get(r["card_last4"]), r["card_last4"])))
    # fatura Ödendi'de hesap söylenmemiş (anahtar yok, eski istemci; yetenek bill_pay_account): aynı kavram, aynı kural.
    # Havale / banka ya da yolu boş gider kaydı, hesabı yok, "Hesabımdan değil" denmemiş. Kartla ödenen ekstrede, nakitle
    # ödenen elde (hesap takibi yok) belirsiz değil. İşaretlenme anı = gider kaydının created_at; karşılık penceresi
    # ödeme günü −20 / +7 (dökümde aynı tutarlı gider). type "fatura"; ötekiler type "kart"
    for b in unknown_bill_payments(since, day):
        pd = b["entry_date"][:10]
        pdd = _date.fromisoformat(pd)
        win = ((pdd - _td(days=21)).isoformat(), (pdd + _td(days=7)).isoformat())
        out.append(item({"statement_id": None, "bill_id": b["id"], "entry_id": b["entry_id"], "type": "fatura",
                         "title": b["provider"], "bank": None, "card_no": None, "amount": round(b["amount"], 2),
                         "paid_at": pd}, neden(pd, b["created_at"], win, b["amount"], None, None)))
    for x in out:
        x.setdefault("type", "kart")
    return sorted(out, key=lambda x: (x["paid_at"], x["statement_id"] or 0, x.get("card_payment_id") or 0,
                                      x.get("bill_id") or 0))


def unknown_bill_payments(since: str, day: str) -> list[dict]:
    """Hesabı belirsiz fatura ödemeleri (unknown_statement_payments'ın fatura kolu): bağlı gider kaydı hesapsız, ödeme
    yolu havale / banka / boş, paid_via boş (Hesabımdan değil denmemiş), dökümden gelmemiş, ödeme günü [since, day]."""
    with connect() as c:
        return rows(c.execute(
            "SELECT b.id, b.provider, e.id AS entry_id, e.entry_date, e.amount, e.created_at FROM bills b "
            "JOIN entries e ON e.id = b.entry_id WHERE b.paid_via IS NULL AND e.account_id IS NULL AND e.wallet_id IS NULL "
            "AND e.import_hash IS NULL AND e.skipped = 0 AND COALESCE(e.payment, 'havale') IN ('havale', 'banka') "
            "AND e.amount > 0 AND e.entry_date BETWEEN ? AND ?", (since, day)))


def last_pay_accounts() -> dict[str, int]:
    """Kart son 4 hanesi → o kartın ekstresinin en son ödendiği banka/nakit hesabı (Ödendi'de varsayılan hesap)."""
    with connect() as c:
        return {r["card_last4"]: r["account_id"] for r in c.execute(
            "SELECT cp.card_last4, cp.account_id FROM card_payments cp JOIN accounts a ON a.id = cp.account_id "
            "WHERE cp.card_last4 IS NOT NULL AND a.kind IN ('banka', 'nakit') ORDER BY cp.pay_date, cp.id")}


def same_bank_accounts() -> dict[str, int]:
    """Banka kısa adı (bank_import.short_bank) → o bankadaki banka hesabı; birden fazlaysa en çok kullanılan (hareket +
    kart ödemesi sayısı, eşitse küçük id). Kartın ekstresi Ödendi'de son hesap yoksa varsayılan (pay_account_hint)."""
    from app.bank_import import short_bank

    with connect() as c:
        accs = rows(c.execute(
            "SELECT a.id, a.name, (SELECT COUNT(*) FROM entries e WHERE e.account_id = a.id) "
            "+ (SELECT COUNT(*) FROM card_payments cp WHERE cp.account_id = a.id) AS n "
            "FROM accounts a WHERE a.kind = 'banka' ORDER BY n DESC, a.id"))
    from app import book

    seen = {a["id"] for a in book.filter_accounts([dict(a, kind="banka") for a in accs])}
    from app.textnorm import normalize

    out: dict[str, int] = {}
    for a in accs:
        if a["id"] in seen:
            out.setdefault(short_bank(a["name"]).casefold(), a["id"])
            out.setdefault("ad:" + normalize(a["name"]), a["id"])  # bilinmeyen banka: hesabın adı bankayla başlıyorsa
    return out


def same_bank_account(bank: str | None, table: dict[str, int]) -> int | None:
    """Kartın bankası → same_bank_accounts tablosundan hesap: kısa ad eşleşmesi, yoksa adı banka adıyla başlayan hesap."""
    from app.bank_import import short_bank
    from app.textnorm import normalize

    if not bank:
        return None
    if (hit := table.get(short_bank(bank).casefold())) is not None:
        return hit
    b = normalize(bank)
    return next((v for k, v in table.items() if k.startswith("ad:") and b and (k[3:] == b or k[3:].startswith(b + " "))), None)


BILL_FIELDS = ("provider", "description", "amount", "due_date", "category", "note", "file_name")


def list_bills() -> list[dict]:
    with connect() as c:
        return rows(c.execute("SELECT * FROM bills ORDER BY due_date DESC, id DESC"))


def get_bill(bid: int) -> dict | None:
    with connect() as c:
        r = c.execute("SELECT * FROM bills WHERE id = ?", (bid,)).fetchone()
        return dict(r) if r else None


def create_bill(data: dict) -> int:
    data = {k: data.get(k) for k in BILL_FIELDS if k in data}
    with connect() as c:
        return c.execute(f"INSERT INTO bills ({', '.join(data)}) VALUES ({', '.join('?' * len(data))})",
                         tuple(data.values())).lastrowid


def update_bill(bid: int, data: dict) -> None:
    data = {k: v for k, v in data.items() if k in BILL_FIELDS}
    if data:
        with connect() as c:
            c.execute(f"UPDATE bills SET {', '.join(f'{k} = ?' for k in data)} WHERE id = ?", (*data.values(), bid))


def delete_bill(bid: int) -> None:
    b = get_bill(bid)
    if not b:
        return
    with connect() as c:
        if b["entry_id"]:
            c.execute("DELETE FROM entries WHERE id = ?", (b["entry_id"],))
        c.execute("DELETE FROM bills WHERE id = ?", (bid,))
    if b["file_name"]:
        with connect() as c:
            used = c.execute("SELECT 1 FROM bills WHERE file_name = ?", (b["file_name"],)).fetchone()
        if not used:  # aynı belge başka faturada da kullanılıyorsa kalır
            remove_file("bills", b["file_name"])


def check_bill_pay_account(account_id, payment: str | None) -> None:
    """Fatura ödemesinin hesabı geçerli mi (ValueError): kartla ödenen fatura banka hesabından seçilmez; hesap banka ya
    da nakit hesabı olmalı. None / _KEEP her zaman geçer."""
    if not isinstance(account_id, int):
        return
    if payment == "kredi_karti":
        raise ValueError("Kartla ödenen fatura banka hesabından seçilmez")
    with connect() as c:
        if not c.execute("SELECT 1 FROM accounts WHERE id = ? AND kind IN ('banka', 'nakit')", (account_id,)).fetchone():
            raise ValueError("Hesap bulunamadı")


def pay_bill(bid: int, amount: float, paid_at: str, payment: str | None, account_id=_KEEP) -> int:
    """Fatura ödendi → gider kaydı oluştur (kredi kartıyla ödendiyse ekstre gelince eşleşir). account_id (yetenek
    bill_pay_account; ekstre Ödendi ile aynı üç hâl): X → o hesaptan (bakiye düşer; ödeme yolu verilmediyse havale);
    None → hesabımdan değil (nakit / takip edilmeyen hesap: paid_via 'disarida', denetim sormaz); _KEEP (anahtar yok) →
    yeniden ödemede önceki kaydın hesabı korunur, ilk ödemede hesabı belirsiz (eski davranış; denetim uyarır)."""
    amount = money.money(amount)
    b = get_bill(bid)
    if not b:
        raise ValueError("Fatura yok")
    check_bill_pay_account(account_id, payment)
    if account_id is _KEEP:  # anahtar yok: önceki ödemenin hesabı / "hesabımdan değil" cevabı korunur
        via = b.get("paid_via") if b["entry_id"] else None
    else:
        via = "disarida" if account_id is None else None
    with connect() as c:
        if b["entry_id"]:
            if account_id is _KEEP:
                old = c.execute("SELECT account_id FROM entries WHERE id = ?", (b["entry_id"],)).fetchone()
                account_id = old[0] if old else None
            c.execute("DELETE FROM entries WHERE id = ?", (b["entry_id"],))
    if account_id is _KEEP:
        account_id = None
    if isinstance(account_id, int):
        payment = payment or "havale"
    eid = create_entry({"entry_date": paid_at, "description": b["provider"], "amount": amount, "kind": "gider",
                        "category": b["category"] or "Faturalar", "payment": payment, "account_id": account_id,
                        "note": " · ".join(x for x in ("Fatura", b["description"]) if x)})
    with connect() as c:
        c.execute("UPDATE bills SET paid_at = ?, paid_amount = ?, entry_id = ?, paid_via = ? WHERE id = ?",
                  (paid_at, amount, eid, via, bid))
    auto_link()
    return eid


def unpay_bill(bid: int) -> None:
    b = get_bill(bid)
    if not b:
        return
    with connect() as c:
        if b["entry_id"]:
            c.execute("DELETE FROM entries WHERE id = ?", (b["entry_id"],))
        c.execute("UPDATE bills SET paid_at = NULL, paid_amount = NULL, entry_id = NULL, paid_via = NULL WHERE id = ?", (bid,))


def save_bill_file(data: bytes, ext: str) -> str | None:
    """Fatura belgesini sakla; adı döner. Hazır sürümde alan sınırı aşıldıysa saklanmaz: None."""
    name = f"{file_hash(data)[:24]}{ext}"
    return name if _store_quietly("bills", name, data) else None


def _store_quietly(kind: str, name: str, data: bytes, ctype: str | None = None) -> bool:
    """store_file; depo geçici olarak yoksa belge yine okunup kaydedilir, yalnız dosyası saklanmaz (günlüğe yazılır)."""
    from app import storage

    try:
        return store_file(kind, name, data, ctype)
    except storage.StorageError:
        import logging

        logging.getLogger("ekstre.storage").error("%s dosyası saklanamadı (depo hatası)", kind)
        return False


# ---------------------------------------------------------------- saklanan dosyalar (app/storage.py)
# Dosyanın kendisi depoda (yerel disk ya da S3), dizini (ad + boyut) defterin veritabanında: alan sınırı, temizlik ve
# dışa aktarma S3'te listelemeye dayanmaz.

STORAGE_FULL_MSG = ("Dosya alanın doldu: belge okundu ve kaydedildi ama dosyası saklanmadı. "
                    "Eski belgeleri silerek ya da paketini yükselterek yer açabilirsin.")


def storage_used() -> int:
    with connect() as c:
        return c.execute("SELECT COALESCE(SUM(size), 0) FROM stored_files").fetchone()[0]


def file_indexed(kind: str, name: str) -> bool:
    with connect() as c:
        return c.execute("SELECT 1 FROM stored_files WHERE kind = ? AND name = ?", (kind, name)).fetchone() is not None


def store_file(kind: str, name: str, data: bytes, ctype: str | None = None) -> bool:
    """Açık defterin dosyasını sakla ve dizine yaz. Hazır sürümde defterin alan sınırı aşılacaksa saklamaz (False) ve
    kullanıcıya bir kez uyarı bırakır (take_storage_warning). Aynı içerik zaten varsa yeniden sayılmaz."""
    from app import plans, storage

    if not storage.valid_name(kind, name):
        raise ValueError("geçersiz dosya adı")
    known = file_indexed(kind, name)
    limit = plans.storage_limit(current_user())
    if not known and limit is not None and storage_used() + len(data) > limit:
        s = _space.get()
        if s is not None and not get_setting("storage:full_warned"):
            set_setting("storage:full_warned", date.today().isoformat())
            s["storage_warning"] = STORAGE_FULL_MSG
        import logging

        logging.getLogger("ekstre.storage").info("alan sınırı: %s saklanmadı (%d bayt)", kind, len(data))
        return False
    storage.book_put(kind, name, data, ctype)
    with connect() as c:
        c.execute("INSERT INTO stored_files (kind, name, size) VALUES (?, ?, ?) "
                  "ON CONFLICT(kind, name) DO UPDATE SET size = excluded.size", (kind, name, len(data)))
    if get_setting("storage:full_warned"):
        set_setting("storage:full_warned", None)  # yer açıldı: bir dahaki dolmada yine uyarılır
    return True


def take_storage_warning() -> str | None:
    """Bu istekte alan sınırı yüzünden saklanmayan dosya olduysa (ve kullanıcı daha önce uyarılmadıysa) mesaj; bir kez."""
    s = _space.get()
    return s.pop("storage_warning", None) if s else None


def read_file(kind: str, name: str | None) -> bytes | None:
    """Açık defterin dosyası; yoksa None. Arka uç hatası: storage.StorageError (genel mesaj)."""
    from app import storage

    return storage.book_get(kind, name) if storage.valid_name(kind, name) else None


def remove_file(kind: str, name: str | None) -> None:
    from app import storage

    if not storage.valid_name(kind, name):
        return
    storage.book_delete(kind, name)
    with connect() as c:
        c.execute("DELETE FROM stored_files WHERE kind = ? AND name = ?", (kind, name))


def list_files(kind: str) -> list[str]:
    """Defterdeki dosya adları: dizindekiler + (yerelde) klasördekiler. Dışa aktarma için."""
    from app import storage

    with connect() as c:
        names = {r[0] for r in c.execute("SELECT name FROM stored_files WHERE kind = ?", (kind,))}
    d = storage.local_dir(kind)
    if storage.book()[0].name == "local" and d and os.path.isdir(d):
        names |= {n for n in os.listdir(d) if os.path.isfile(os.path.join(d, n)) and not n.startswith(".")}
    return sorted(n for n in names if storage.valid_name(kind, n))


def index_local_files(c=None) -> int:
    """Bu dizinden önce yazılmış yerel dosyaları dizine ekle (legacy=1: temizlik dokunmaz). Defter başına bir kez."""
    from app import storage

    if c is None:
        with connect() as conn:
            return index_local_files(conn)
    if c.execute("SELECT 1 FROM settings WHERE key = 'files_indexed'").fetchone():
        return 0
    n = 0
    for kind in storage.KINDS:
        d = storage.local_dir(kind)
        if d and os.path.isdir(d):
            for name in os.listdir(d):
                p = os.path.join(d, name)
                if storage.valid_name(kind, name) and os.path.isfile(p):
                    n += c.execute("INSERT OR IGNORE INTO stored_files (kind, name, size, legacy) VALUES (?, ?, ?, 1)",
                                   (kind, name, os.path.getsize(p))).rowcount
    c.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('files_indexed', '1')")
    return n


def _pending_inbox_docs(c) -> str:
    if not c.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'shared_inbox'").fetchone():
        return ""
    return "\n".join(r[0] for r in c.execute("SELECT doc FROM shared_inbox WHERE status = 'bekliyor'"))


def gc_files(min_age_hours: int = 24) -> list[str]:
    """Hiçbir kayda bağlanmamış dosyaları sil: okunup kaydedilmeyen fiş/fatura (kullanıcı vazgeçti), geri alınan
    döküm. Yalnız bu dizinle yazılmış (legacy=0) ve min_age_hours'tan eski dosyalar; bekleyen paylaşımlar korunur."""
    with connect() as c:
        cands = c.execute("SELECT kind, name FROM stored_files WHERE legacy = 0 AND created_at < datetime('now', ?)",
                          (f"-{int(min_age_hours)} hours",)).fetchall()
        if not cands:
            return []
        refs = {
            "uploads": {r[0] + ".pdf" for r in c.execute("SELECT file_hash FROM statements")},
            "bills": {r[0] for r in c.execute("SELECT file_name FROM bills WHERE file_name IS NOT NULL")},
            "receipts": {r[0] for r in c.execute("SELECT receipt_file FROM entries WHERE receipt_file IS NOT NULL "
                                                 "UNION SELECT receipt_file FROM own_transfers WHERE receipt_file IS NOT NULL")},
            "statements-bank": {r[0] for r in c.execute("SELECT file_name FROM bank_documents WHERE stored = 1")},
            "warranty": set(),
            "assets": {r[0] for r in c.execute("SELECT name FROM asset_files")},
        }
        for kind, name in c.execute("SELECT kind, name FROM warranty_files"):  # garanti belgeleri (bağlı fiş dahil)
            refs.setdefault(kind, set()).add(name)
        pending = _pending_inbox_docs(c)
    removed = []
    for kind, name in cands:
        if name not in refs.get(kind, set()) and name not in pending:
            remove_file(kind, name)
            removed.append(f"{kind}/{name}")
    return removed


# ---------------------------------------------------------------- hesap dökümü dosyaları

BANK_DOC_TYPES = {".pdf": ".pdf", ".xlsx": ".xlsx", ".xls": ".xls", ".csv": ".csv"}


def save_bank_document(data: bytes, filename: str, bank: str | None = None, account_id: int | None = None) -> int | None:
    """İçe aktarılan dökümün dosyası. Döner: bank_documents id (dosya alan sınırı yüzünden saklanmadıysa da kayıt
    oluşur, stored = 0). Uzantı tanınmıyorsa None."""
    ext = BANK_DOC_TYPES.get(os.path.splitext(filename or "")[1].lower())
    if not ext:
        return None
    name = f"{file_hash(data)}{ext}"
    stored = store_file("statements-bank", name, data)
    acc = account_id
    if bank and not acc:
        from app.bank_import import short_bank

        with connect() as c:
            r = c.execute("SELECT id FROM accounts WHERE name = ?", (short_bank(bank),)).fetchone()
            acc = r[0] if r else None
    with connect() as c:
        return c.execute("INSERT INTO bank_documents (file_name, filename, bank, account_id, size, stored) "
                         "VALUES (?, ?, ?, ?, ?, ?)", (name, (filename or "")[:200] or None, bank or None, acc,
                                                     len(data), int(stored))).lastrowid


def link_bank_document(doc_id: int, hashes: list[str]) -> int:
    """Dökümden gelen (yeni ya da eşleşen) kayıtlar dosyayı göstersin."""
    hashes = [h for h in hashes if h]
    n = 0
    with connect() as c:
        for i in range(0, len(hashes), 500):
            part = hashes[i:i + 500]
            n += c.execute(f"UPDATE entries SET bank_doc_id = ? WHERE bank_doc_id IS NULL AND import_hash IN "
                           f"({','.join('?' * len(part))})", (doc_id, *part)).rowcount
    return n


def list_bank_documents() -> list[dict]:
    with connect() as c:
        out = rows(c.execute("SELECT id, filename, bank, account_id, size, stored, uploaded_at, verified FROM bank_documents "
                             "ORDER BY id DESC"))
    from app import verification

    for d in out:  # verification: dogrulandi | dogrulanamadi | onaylandi | null (Excel/CSV, eski yükleme)
        d["verification"] = verification.document_state(d.pop("verified"))
    return out


def get_bank_document(doc_id: int) -> dict | None:
    with connect() as c:
        r = c.execute("SELECT * FROM bank_documents WHERE id = ?", (doc_id,)).fetchone()
        return dict(r) if r else None


# ---------------------------------------------------------------- bütçeler

def list_budgets() -> dict[str, float]:
    with connect() as c:
        return {r[0]: r[1] for r in c.execute("SELECT category, monthly_limit FROM budgets ORDER BY category")}


def set_budget(category: str, limit: float | None) -> None:
    with connect() as c:
        if not limit:
            c.execute("DELETE FROM budgets WHERE category = ?", (category,))
        else:
            c.execute("INSERT OR REPLACE INTO budgets (category, monthly_limit) VALUES (?, ?)", (category, limit))


# ---------------------------------------------------------------- abonelik durumu + kısma hedefleri

def subscription_states() -> dict[str, dict]:
    with connect() as c:
        return {r["merchant"]: dict(r) for r in c.execute("SELECT * FROM subscription_state")}


def set_subscription_state(merchant: str, status: str, changed_at: str, note: str | None = None,
                           new_amount: float | None = None) -> None:
    with connect() as c:
        if status == "aktif":
            c.execute("DELETE FROM subscription_state WHERE merchant = ?", (merchant,))
        else:
            c.execute("INSERT OR REPLACE INTO subscription_state (merchant, status, changed_at, new_amount, note) "
                      "VALUES (?, ?, ?, ?, ?)", (merchant, status, changed_at, new_amount if status == "dusuruldu" else None, note))


GOAL_FIELDS = ("kind", "name", "baseline", "target", "start_month", "note", "active")


def list_goals(active_only: bool = False) -> list[dict]:
    with connect() as c:
        q = "SELECT * FROM savings_goals" + (" WHERE active = 1" if active_only else "") + " ORDER BY active DESC, id DESC"
        return rows(c.execute(q))


def create_goal(data: dict) -> int:
    data = {k: data.get(k) for k in GOAL_FIELDS if k in data}
    with connect() as c:
        return c.execute(f"INSERT INTO savings_goals ({', '.join(data)}) VALUES ({', '.join('?' * len(data))})",
                         tuple(data.values())).lastrowid


def update_goal(gid: int, data: dict) -> None:
    data = {k: v for k, v in data.items() if k in GOAL_FIELDS}
    if data:
        with connect() as c:
            c.execute(f"UPDATE savings_goals SET {', '.join(f'{k} = ?' for k in data)} WHERE id = ?", (*data.values(), gid))


def delete_goal(gid: int) -> None:
    with connect() as c:
        c.execute("DELETE FROM savings_goals WHERE id = ?", (gid,))


# ---------------------------------------------------------------- sabit kalem: aya özel tutar

def recurring_overrides() -> dict[tuple[int, str], float]:
    def load():
        with connect() as c:
            return {(r[0], r[1]): r[2] for r in c.execute("SELECT recurring_id, month, amount FROM recurring_overrides")}
    return dict(_cached("recurring_overrides", load))


def set_recurring_override(rid: int, month: str, amount: float | None) -> None:
    with connect() as c:
        if amount is None:
            c.execute("DELETE FROM recurring_overrides WHERE recurring_id = ? AND month = ?", (rid, month))
        else:
            c.execute("INSERT OR REPLACE INTO recurring_overrides (recurring_id, month, amount) VALUES (?, ?, ?)",
                      (rid, month, amount))


def planned_amount(r: dict, month: str, overrides: dict | None = None, changes: list[dict] | None = None) -> float:
    """Sabit kalemin o ay için beklenen tutarı: aya özel tutar > brüt maaştan hesaplanan net > şablon."""
    r = dict(r)
    ov = overrides if overrides is not None else recurring_overrides()
    if (r["id"], month) in ov:
        return ov[(r["id"], month)]
    changes = salary_changes(r["id"]) if changes is None else changes
    if r.get("gross_amount") or changes:
        paid = recurring_due(r, month, changes)  # maaşın o dönemde yattığı gerçek ay (önceki dönemin sonunda olabilir)
        if gross_at(r, paid[:7], changes) is None:  # brüt bilinmeyen (ilk değişiklikten önceki) ödeme: şablon net
            return r["amount"]
        from app.payroll import net_schedule

        year = int(paid[:4])
        grosses, resets = gross_schedule(r, year, changes)
        return net_schedule(year, grosses, resets)["months"][int(paid[5:7]) - 1]["net"]
    return amount_at(r, month)


def amount_at(r: dict, month: str) -> float:
    """Brütsüz sabit kalemin o aydaki tutarı: o aya kadarki son tutar değişikliği, yoksa şablon."""
    past = [c for c in amount_changes(r["id"]) if c["from_month"] <= month]
    return past[-1]["amount"] if past else r["amount"]


def amount_changes(recurring_id: int) -> list[dict]:
    """Sabit kalemin tutar değişiklikleri; tablo damga başına bir kez okunur (salary_changes gibi)."""
    def load():
        by: dict[int, list] = {}
        with connect() as c:
            for r in c.execute("SELECT recurring_id, id, from_month, amount FROM recurring_changes ORDER BY from_month, id"):
                by.setdefault(r[0], []).append({"id": r[1], "from_month": r[2], "amount": r[3]})
        return by
    return [dict(r) for r in _cached("amount_changes", load).get(recurring_id, [])]


def add_amount_change(recurring_id: int, from_month: str, amount: float) -> int:
    with connect() as c:  # aynı aya ikinci değişiklik: öncekinin yerine geçer
        c.execute("DELETE FROM recurring_changes WHERE recurring_id = ? AND from_month = ?", (recurring_id, from_month))
        return c.execute("INSERT INTO recurring_changes (recurring_id, from_month, amount) VALUES (?, ?, ?)",
                         (recurring_id, from_month, amount)).lastrowid


def delete_amount_change(cid: int) -> None:
    with connect() as c:
        c.execute("DELETE FROM recurring_changes WHERE id = ?", (cid,))


# ---------------------------------------------------------------- maaş değişiklikleri

def salary_changes(recurring_id: int) -> list[dict]:
    """Bir sabit kalemin maaş değişiklikleri. Tablo damga başına bir kez okunur (Özet'te kalem × ay kez çağrılıyordu:
    istek başı ~380 sorgu)."""
    def load():
        by: dict[int, list] = {}
        with connect() as c:
            for r in rows(c.execute("SELECT * FROM salary_changes ORDER BY from_month, id")):
                by.setdefault(r["recurring_id"], []).append(r)
        return by
    return [dict(r) for r in _cached("salary_changes", load).get(recurring_id, [])]


def add_salary_change(recurring_id: int, data: dict) -> int:
    with connect() as c:
        if not c.execute("SELECT 1 FROM recurring WHERE id = ?", (recurring_id,)).fetchone():
            raise KeyError(recurring_id)
        # aynı döneme ikinci değişiklik: öncekinin yerine geçer
        c.execute("DELETE FROM salary_changes WHERE recurring_id = ? AND from_month = ?", (recurring_id, data["from_month"]))
        return c.execute(
            "INSERT INTO salary_changes (recurring_id, from_month, gross, reason, reset_cum, pay_day, employer, note, pct, "
            "pct_basis) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (recurring_id, data["from_month"], data["gross"], data.get("reason") or "zam", int(bool(data.get("reset_cum"))),
             data.get("pay_day"), (data.get("employer") or "").strip() or None, data.get("note"),
             data.get("pct"), data.get("pct_basis") if data.get("pct") is not None else None)).lastrowid


def delete_salary_change(change_id: int) -> bool:
    with connect() as c:
        return c.execute("DELETE FROM salary_changes WHERE id = ?", (change_id,)).rowcount > 0


def gross_at(r: dict, month: str, changes: list[dict]) -> float | None:
    """O dönemde geçerli brüt: son değişiklik, yoksa kalemin brütü."""
    g = dict(r).get("gross_amount")
    for ch in changes:
        if ch["from_month"] <= month:
            g = ch["gross"]
    return g


def day_at(r: dict, month: str, changes: list[dict] | None = None) -> int:
    """O dönemde maaş günü (iş değişikliğinde değişebilir)."""
    r = dict(r)
    d = r.get("day_of_month") or 1
    for ch in changes if changes is not None else salary_changes(r["id"]):
        if ch["from_month"] <= month and ch.get("pay_day"):
            d = ch["pay_day"]
    return d


def gross_schedule(r: dict, year: int, changes: list[dict]) -> tuple[dict[int, float], set[int]]:
    """Takvim yılının her ayında ödenen brüt (peşin maaş farkı dahil) + vergi matrahının sıfırlandığı aylar.
    Kayıttan önceki aylar (yıl başı) bilinen ilk brütle dolu varsayılır: kümülatif matrah gerçekçi kalsın."""
    base, diffs, resets = gross_parts(r, year, changes)
    return {m: round(base[m] + diffs[m], 2) if diffs[m] else base[m] for m in base}, resets


def gross_parts(r: dict, year: int, changes: list[dict]) -> tuple[dict[int, float], dict[int, float], set[int]]:
    """gross_schedule'ın parçaları: ayın maaş brütü, o aya eklenen peşin maaş zam farkı (brüt; yoksa 0) ve matrah
    sıfırlanan aylar. Fark ayrı tutulur: aylık dağılım (recurring_schedule) "maaş + zam farkı" diye gösterebilsin."""
    from app.payroll import gross_for_net

    r = dict(r)
    # ilk brüt: kalemin brütü; netle tanımlıysa netin brüt karşılığı (zammın brütü değil: matrah şişmesin)
    first = r.get("gross_amount") or (gross_for_net(r["amount"], year) if r.get("amount") else 0.0) \
        or (changes[0]["gross"] if changes else 0.0)
    grosses: dict[int, float] = {}
    for m in range(1, 13):
        # zam/brüt değişikliği ÖDEMENİN takvim ayına göre (from_month 2027-01 → 15 Oca ödemesi ilk zamlı): ay dönümü
        # kayması (salary_lead) 15 Ara ödemesini 2027-01 dönemine sayar ama o Aralık maaşıdır, zamı/farkı almaz
        g = gross_at(r, f"{year}-{m:02d}", changes)
        grosses[m] = g if g is not None else first
    # Peşin maaş (memur: ayın 15'inde o günden sonraki ay için): zam ayın 1'inde başlar, 1..(gün-1) arası eski
    # maaşla önceden ödenmiştir → aradaki fark zamlı ilk maaşa eklenir (vergiye tabi brüt olarak)
    diffs = dict.fromkeys(grosses, 0.0)
    if r.get("advance_pay"):
        day = r.get("day_of_month") or 1
        prev_g = gross_at(r, f"{year - 1}-12", changes) or first
        for m in range(1, 13):
            base = grosses[m]
            if base > prev_g and day > 1:
                diffs[m] = round(round(base + (base - prev_g) * (day - 1) / 30, 2) - base, 2)
            prev_g = base
    resets = set()
    for ch in changes:
        if ch["reason"] == "is_degisikligi" and ch["reset_cum"]:
            if int(ch["from_month"][:4]) == year:  # matrah sıfırlaması da ödemenin takvim ayında
                resets.add(int(ch["from_month"][5:7]))
    return grosses, diffs, resets


def _raise_info(r: dict, changes: list[dict], salaried: bool, paid: str, prev_paid: str, lv: float | None,
                prev_lv: float | None) -> dict:
    """Zam bu ödemeyle mi başlıyor ve yüzdesi (Aylık dağılım rozeti "Zam %8"): kullanıcının girdiği yüzde (salary_changes
    pct + pct_basis), yoksa brütten brüte değişim; brütsüz kalemde tutar değişimi (net). Netten nete HESAPLANMAZ: ocakta
    vergi matrahı sıfırlanınca net kendiliğinden artar. İş değişikliği ve düzeltme zam sayılmaz."""
    no = {"raise_start": False, "raise_pct": None, "raise_pct_basis": None}
    if not salaried:
        if lv is None or prev_lv is None or lv <= prev_lv + 0.004:
            return no
        return {"raise_start": True, "raise_pct": round((lv - prev_lv) / prev_lv * 100, 1) if prev_lv else None,
                "raise_pct_basis": "net"}
    # bu ödemeyle (takvim ayı) başlayan son maaş değişikliği; değişiklik ödemenin takvim ayından geçerli (change_period)
    ch = next((c for c in reversed(changes) if prev_paid[:7] < c["from_month"] <= paid[:7]), None)
    if ch is None or lv is None or ch["reason"] == "is_degisikligi" or ch.get("note") == "Düzeltme":
        return no
    if prev_lv is None:  # netle tanımlı kalemin ilk değişikliği: önceki brüt = şablon netin brüt karşılığı
        from app.payroll import gross_for_net

        prev_lv = gross_for_net(r["amount"], int(prev_paid[:4])) if r.get("amount") else None
    if prev_lv is None or lv <= prev_lv + 0.004:
        return no
    if ch.get("pct") is not None:
        return {"raise_start": True, "raise_pct": round(float(ch["pct"]), 1), "raise_pct_basis": ch.get("pct_basis") or "brut"}
    return {"raise_start": True, "raise_pct": round((lv - prev_lv) / prev_lv * 100, 1), "raise_pct_basis": "brut"}


def recurring_schedule(r: dict, start: str, months: int = 12, overrides: dict | None = None,
                       changes: list[dict] | None = None) -> list[dict]:
    """Sabit kalemin `start` döneminden itibaren `months` dönemlik ödeme dağılımı (Maaş › Aylık dağılım). Tutar
    planned_amount'un kendisi (tek kaynak); peşin maaşta zamlı ilk ödemenin neti "maaş + zam farkı" diye ikiye bölünür:
    base_net = aynı yıl, yalnız o ayın farkı çıkarılmış bordronun o ayki neti (önceki ayların matrahı aynı kalır),
    raise_diff = net − base_net. Kalemin başlangıcından önceki / bitişinden sonraki dönemler listede yok.
    Satır: period, pay_date, net, base_net, raise_diff, raise_days, gross, raised (ilk satırdan yüksek maaş),
    raise_start (zam bu ödemeyle başlıyor), raise_pct + raise_pct_basis "net"|"brut" (zammın yüzdesi; _raise_info),
    overridden (aya özel tutar), occurrences (dönemdeki ödeme sayısı)."""
    from app.payroll import net_schedule

    r = dict(r)
    ov = overrides if overrides is not None else recurring_overrides()
    changes = salary_changes(r["id"]) if changes is None else changes
    salaried = bool(r.get("gross_amount") or changes)
    years: dict[int, tuple] = {}

    def parts(year: int):
        if year not in years:
            years[year] = gross_parts(r, year, changes)
        return years[year]

    def level(p: str, paid: str) -> float | None:
        """Ödemenin maaş seviyesi (farksız brüt; brütsüz kalemde tutar): zam karşılaştırması için."""
        if salaried:
            return gross_at(r, paid[:7], changes)
        return amount_at(r, p)

    out: list[dict] = []
    p = start
    first_level = None
    for _ in range(max(1, min(months, 36))):
        cur, p = p, _shift_month(p, 1)
        if cur < (r.get("start_month") or cur) or (r.get("end_month") and cur > r["end_month"]):
            continue
        paid = recurring_due(r, cur, changes)
        net = planned_amount(r, cur, ov, changes)
        row = {"period": cur, "pay_date": paid, "net": net, "base_net": net, "raise_diff": 0.0, "raise_days": 0,
               "gross": None, "raised": False, "raise_start": False, "overridden": (r["id"], cur) in ov,
               "occurrences": len(recurring_dates(r, cur)), "raise_pct": None, "raise_pct_basis": None}
        lv = level(cur, paid)
        prev_paid = recurring_due(r, _shift_month(cur, -1), changes)
        prev_lv = level(_shift_month(cur, -1), prev_paid)
        if salaried and lv is not None:
            year, m = int(paid[:4]), int(paid[5:7])
            base, diffs, resets = parts(year)
            row["gross"] = round(base[m] + diffs[m], 2)
            if diffs[m] and not row["overridden"]:
                plain = dict(base) | {k: round(base[k] + diffs[k], 2) for k in base if diffs[k] and k != m}
                row["base_net"] = net_schedule(year, plain, resets)["months"][m - 1]["net"]
                row["raise_diff"] = round(net - row["base_net"], 2)
                row["raise_days"] = (r.get("day_of_month") or 1) - 1
        if first_level is None:
            first_level = lv
        row.update(_raise_info(r, changes, salaried, paid, prev_paid, lv, prev_lv))
        row["raised"] = lv is not None and first_level is not None and lv > first_level + 0.004
        out.append(row)
    return out


# ---------------------------------------------------------------- işyeri takma adları (fişten öğrenilir)

def merchant_aliases() -> dict[str, str]:
    with connect() as c:
        return {r[0]: r[1] for r in c.execute("SELECT source, display FROM merchant_aliases")}


def learn_from_receipt(legal_name: str, brand: str, category: str | None) -> dict:
    """Fişte marka (Espressolab) ile resmi unvan (NEW TASTE GIDA…) farklıysa:
    1) ekstredeki unvanlı satırlar markayla gruplansın diye takma ad kaydet,
    2) unvan için hiçbir kural yoksa fişin kategorisiyle kural oluştur (ekstre gelince aynı kategoriye düşsün)."""
    import re as _re

    from app.textnorm import legal_key, merchant_name

    src, dst = legal_key(legal_name), merchant_name(brand)
    out = {"alias": None, "rule": None}
    if not src or not dst or src == dst:
        return out
    with connect() as c:
        c.execute("INSERT OR REPLACE INTO merchant_aliases (source, display) VALUES (?, ?)", (src, dst))
        out["alias"] = (src, dst)
        if category and categorize(src, "harcama", load_rules(c)) == "Kategorisiz":
            pattern = _re.escape(src)
            c.execute("INSERT INTO rules (pattern, category, priority) VALUES (?, ?, 10)", (pattern, category))
            out["rule"] = pattern
    if out["rule"]:
        recategorize_all()
    return out


# ---------------------------------------------------------------- PDF şifreleri (kullanıcı "hatırla" derse)

# Şifreler defter ayarında JSON liste; her öğe sunucu anahtarıyla ayrı ayrı AES-GCM ile mühürlü ("pw1:...").
# Anahtar SECRET_KEY'den (auth._secret) HKDF ile ayrı amaçla türetilir; yeni sır gerekmez. Eski düz öğeler ilk
# okumada mühürlenip geri yazılır (tek kısa yazma, kilit yok). Çözülemeyen öğe (ör. anahtar değişmiş) listede
# görünmez ama silinmez: anahtar geri gelirse yine okunur. Şifre hiçbir yerde loglanmaz.
_PDF_PW_PREFIX = "pw1:"
_PDF_PW_AAD = b"hesapkitap/pdf-password"


def _pdf_pw_aead():
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    from app import auth

    key = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=b"hesapkitap/pdf-password/v1").derive(auth._secret())
    return AESGCM(key)


def _seal_pdf_password(pw: str) -> str:
    import base64

    n = os.urandom(12)
    return _PDF_PW_PREFIX + base64.urlsafe_b64encode(n + _pdf_pw_aead().encrypt(n, pw.encode(), _PDF_PW_AAD)).decode()


def _unseal_pdf_password(blob: str) -> str | None:
    import base64

    from cryptography.exceptions import InvalidTag

    try:
        raw = base64.urlsafe_b64decode(blob[len(_PDF_PW_PREFIX):].encode())
        return _pdf_pw_aead().decrypt(raw[:12], raw[12:], _PDF_PW_AAD).decode()
    except (InvalidTag, ValueError, UnicodeDecodeError):
        return None


def _pdf_password_entries() -> list[tuple[str, str | None]]:
    """[(saklanan öğe, çözülmüş şifre | None)]; düz eski öğeler burada mühürlenip ayara geri yazılır."""
    import json

    try:
        raw = json.loads(get_setting("pdf_passwords") or "[]")
    except ValueError:
        return []
    if not isinstance(raw, list):
        return []
    out, migrated = [], False
    for item in raw:
        if not isinstance(item, str) or not item:
            continue
        if item.startswith(_PDF_PW_PREFIX):
            out.append((item, _unseal_pdf_password(item)))
        else:  # eski düz kayıt
            out.append((_seal_pdf_password(item), item))
            migrated = True
    if migrated:
        try:
            set_setting("pdf_passwords", json.dumps([s for s, _ in out]))
        except sqlite3.Error:
            pass  # salt okunur bağlam vb.: bir sonraki okumada yine denenir
    return out


def pdf_passwords() -> list[str]:
    return [p for _, p in _pdf_password_entries() if p is not None]


def remember_pdf_password(pw: str) -> None:
    import json

    entries = _pdf_password_entries()
    if pw and pw not in [p for _, p in entries]:
        set_setting("pdf_passwords", json.dumps([_seal_pdf_password(pw), *[s for s, _ in entries]][:10]))


def forget_pdf_password(index: int) -> None:
    """index: pdf_passwords() listesindeki sıra (çözülemeyen öğeler sayılmaz)."""
    import json

    entries = _pdf_password_entries()
    readable = [i for i, (_, p) in enumerate(entries) if p is not None]
    if 0 <= index < len(readable):
        entries.pop(readable[index])
        set_setting("pdf_passwords", json.dumps([s for s, _ in entries]))


# ---------------------------------------------------------------- banka hesap hareketleri

def match_card_payment(amount: float, on: str, only_unpaid: bool = False):
    """Hesaptan çıkan tutar bir ekstrenin borcu/asgarisi ile aynı ve tarih ödeme penceresindeyse o ekstre.
    Açıklamada "kart" geçmese de (ör. başka bankanın kartına EFT) kart ödemesini yakalar."""
    from datetime import date as _date, timedelta

    d = _date.fromisoformat(on)
    with connect() as c:
        return c.execute(
            f"""SELECT * FROM statements WHERE due_date IS NOT NULL AND COALESCE(source, '') <> 'excel'
                AND (ABS(total_debt - ?) <= 1 OR ABS(COALESCE(min_payment, -1) - ?) <= 1
                     OR ABS(COALESCE(paid_amount, -1) - ?) <= 1)
                AND ? BETWEEN period_end AND date(due_date, '+10 days')
                {'AND paid_amount IS NULL' if only_unpaid else ''}
                ORDER BY due_date LIMIT 1""",
            (amount, amount, amount, (d - timedelta(days=0)).isoformat())).fetchone()


def _names_owner(desc: str, owners: list[str] | None) -> bool:
    from app.bank_import import _squash

    sq = _squash(desc or "")
    return any(len(_squash(o)) >= 6 and _squash(o) in sq for o in owners or [] if o)


def _pairs_own_transfer(amount: float, day: str, desc: str, owners: list[str] | None, account: str) -> bool:
    """Giden transferin karşılığı: aynı tutar, ±1 gün, BAŞKA kendi hesabına giriş (own_transfers). Gönderen adı
    kullanıcının kendisi olmalı; Halkbank gibi bankalar giden açıklamada alıcıyı kesebiliyor, eşleşme bunu tamamlar."""
    if not _names_owner(desc, owners):
        return False
    from app.bank_import import _sender_receiver

    sr = _sender_receiver(desc)
    if sr and len(sr[0]) >= 6 and sr[0] != sr[1]:
        # açıklama alıcıyı açıkça yazıyor ve gönderen değil (Halkbank havale 'X TARAFINDAN GÖNDERILEN,X,TR..,Y,TR..'):
        # başka kişiye ödeme; aynı gün aynı tutarda kendi hesabına giriş tesadüf ya da para geri dönmüş
        return False
    with connect() as c:
        # yalnız GİRİŞ (amount > 0): başka hesaptan aynı gün aynı tutarda çıkış (ör. Halkbank → VakıfBank 35.000, sonra
        # VakıfBank'tan kiraya 35.000) karşılık değildir
        return c.execute("SELECT 1 FROM own_transfers WHERE amount > 0 AND ROUND(amount * 100) = ? AND COALESCE(account, '') <> ? "
                         "AND transfer_date BETWEEN date(?, '-1 day') AND date(?, '+1 day') LIMIT 1",
                         (money.kurus(amount), account or "", day, day)).fetchone() is not None


def _pairs_own_transfer_in(amount: float, day: str, desc: str, owners: list[str] | None, account: str) -> bool:
    """Gelen transferin karşılığı: aynı tutar, ±1 gün, BAŞKA kendi hesabından ÇIKIŞ zaten virman (own_transfers).
    Gönderen kullanıcının kendisi olmalı: adı açıklamada geçiyor ya da kalıp gönderen = alıcı diyor (Halkbank
    "X,X 'DAN GELEN FAST": hesap sahibinin adı bilinmese de). Açıklama gönderenle alıcıyı farklı kişi yazıyorsa olmaz."""
    from app.bank_import import _sender_receiver

    sr = _sender_receiver(desc)
    if sr and len(sr[0]) >= 6 and sr[0] != sr[1]:
        return False
    if not (sr and len(sr[0]) >= 6 and sr[0] == sr[1]) and not _names_owner(desc, owners):
        return False
    with connect() as c:
        return c.execute("SELECT 1 FROM own_transfers WHERE amount < 0 AND ROUND(-amount * 100) = ? "
                         "AND COALESCE(account, '') <> ? AND transfer_date BETWEEN date(?, '-1 day') AND date(?, '+1 day') "
                         "LIMIT 1", (money.kurus(amount), account or "", day, day)).fetchone() is not None


def owner_party_transfer(desc: str, amount: float, owners: list[str] | None) -> bool:
    """Karşı taraf kullanıcının kendisi (karşı bacak henüz yok): kendi hesabına aktarım, gelir/gider değil.
    - gelen: gönderen kalıptan okunuyor ve hesap sahibinin adı ("AYSE ORNEK 'DAN GELEN FAST", "X tarafından ... gelen EFT")
    - giden: açıklamada hesap sahibinin adı geçiyor, havale/FAST/EFT ve alıcı OKUNAMIYOR (Halkbank "GIDEN FAST - X
      TARAFINDAN GONDERILEN" alıcıyı kesiyor). Alıcı başka biri olarak okunuyorsa kendi hesabı değildir.
    Ad: dökümden ÖĞRENİLMİŞ hesap sahibi adı (owner_names); yoksa verilen adlardan kart sahibi olmayanlar. Kart sahibi
    adları (ek kart: eş, çocuk) hiçbir durumda sayılmaz.
    Kurum/şirket adı, kart ödemesi ve para çekme bank_import.classify_reason'da zaten ayrılır. Yanlışsa kullanıcı
    "Kendi hesaplarım arası değil" der (own_transfer_to_entry, not_virman); karşı bacak hiç gelmezse finans denetimi
    7 gün sonra hangi hesaba gittiğini sorar (app/finance_audit.py virman_bekliyor)."""
    import re as _re

    from app.bank_import import _INSTITUTION, _sender_receiver, _squash
    from app.textnorm import normalize

    # dökümden öğrenilen hesap sahibi adı önce: kart sahipleri ek kart sahiplerini de (eş, çocuk) içerir; onlardan gelen
    # para kullanıcının kendi hesabından gelmiş sayılmasın. Öğrenilmiş ad yoksa verilen adlar.
    # kart sahibi adları kullanılmaz (lead 16.11): öğrenilmiş hesap sahibi adı; yoksa çağıranın verdiği adlardan kart
    # sahibi OLMAYANLAR (dökümün hesap sahibi)
    holders = {_squash(h) for h in card_holders()}
    pool = owner_names() or [o for o in owners or [] if o and _squash(o) not in holders]
    names = {_squash(o) for o in pool if o and len(_squash(o)) >= 6}
    if not names or not desc:
        return False
    from app import doc_footer

    desc = doc_footer.clean(desc)  # 'X TARAFI Sayfa No:1 / 1 Türkiye Halk Bankası A.Ş …' → 'X TARAFI'
    if not counterparty_is_owner(desc, names):
        return False
    n = normalize(desc)
    if not _re.search(r"\b(FAST|EFT|HAVALE)\b", n) or _INSTITUTION.search(n):
        return False
    sr = _sender_receiver(desc)
    if amount > 0:
        return bool(sr and sr[0] in names)
    if sr and len(sr[1]) >= 3:
        return sr[1] in names  # alıcı okunuyor: yalnız kendisiyse
    return _names_owner(desc, sorted(names))


def family_names() -> list[str]:
    """Aile paketi / ortak defter: defterdeki kişilerin banka adları (dökümden öğrenilen hesap sahibi adları — ortak
    deftere her üyenin dökümü yüklenir — ve elle verilen 'household_names' ayarı). Tek kişilik defterde boş: ev içi
    aktarım kuralı yalnız ortak defterde."""
    import json

    from app import book

    if not book.shared_people():
        return []
    extra = json.loads(get_setting("household_names") or "[]")
    return [n for n in dict.fromkeys([*owner_names(), *extra]) if n]


def household_transfer(desc: str, amount: float, family: list[str] | None) -> bool:
    """Ev içi aktarım (aile paketi): giden havale/FAST/EFT'nin ALICISI defterdeki bir aile üyesi (ad normalize, Türkçe
    harfler katlanmış: 'ALİ ÖRNEK' = 'ALI ORNEK'). Gider değil: üyenin harcaması kendi kaydından sayılır. Gönderen =
    alıcı (kendi hesapları arası) classify_reason'da zaten virman; alıcı okunamıyorsa ya da aile dışı biriyse gider."""
    if amount >= 0 or not family or not desc:
        return False
    from app.bank_import import _sender_receiver, _squash

    sr = _sender_receiver(desc)
    if not sr or len(sr[1]) < 6:
        return False
    names = {_squash(n) for n in family if n and len(_squash(n)) >= 6}
    return sr[1] in names


def counterparty_is_owner(desc_or_name: str, names: set[str], head_only: bool = True) -> bool:
    """Dökümde karşı tarafın adı açıklamanın başında yazılıysa ("<KİŞİ ADI> · GIDEN FAST - <SAHİP> TARAFI …"; canlı 18.11:
    13 yanlış "kendi hesabına mı" sorusu) ya da kayıtta counterparty doluysa: o ad sahibin adı DEĞİLSE kendi hesabına
    aktarım değildir (False). Ad yoksa ya da sahibinse True (karar öbür kurallara kalır). head_only: " · " öncesine bak."""
    from app.bank_import import _squash
    from app.textnorm import normalize

    s = desc_or_name or ""
    if head_only:
        if " · " not in s:
            return True
        s = s.split(" · ", 1)[0]
    if re.search(r"\b(FAST|EFT|HAVALE|TARAF\w*|GIDEN|GELEN|ODEME)\b", normalize(s)):
        return True  # baş kısım işlem metni, ad değil
    sq = _squash(s)
    if len(sq) < 6:
        return True
    return any(n in sq or sq in n for n in names)


def add_own_transfer(c, day: str, amount: float, account: str | None, raw: str, import_hash: str | None,
                     owners: list[str] | None = None, account_id: int | None = None) -> None:
    """Kendi hesapları arası aktarım kaydı: açıklama temiz (yön, bankalar, gönderenin mesajı), ham metin raw'da."""
    from app.bank_import import own_label

    c.execute("INSERT OR IGNORE INTO own_transfers (transfer_date, amount, account, description, import_hash, raw, account_id) "
              "VALUES (?, ?, ?, ?, ?, ?, ?)", (day, money.money(amount), account,
                                               own_label(raw or "", amount, account, owners)[:500], import_hash,
                                               (raw or "")[:500], account_id))


def update_own_transfer(tid: int, description: str | None = None, note: str | None = None) -> dict | None:
    with connect() as c:
        r = c.execute("SELECT * FROM own_transfers WHERE id = ?", (tid,)).fetchone()
        if not r:
            return None
        sets = {k: v for k, v in (("description", description), ("note", note)) if v is not None}
        if sets:
            c.execute(f"UPDATE own_transfers SET {', '.join(f'{k} = ?' for k in sets)} WHERE id = ?", (*sets.values(), tid))
        return dict(c.execute("SELECT * FROM own_transfers WHERE id = ?", (tid,)).fetchone())


def own_transfer_to_entry(tid: int, owners: list[str] | None = None) -> int | None:
    """'Virman değil': kendi hesapları arası sayılmış aktarımı gelir/gider kaydına geri çevir (giriş + → gelir, çıkış −
    → gider). Açıklama/kişi ham metinden içe aktarmadaki gibi üretilir; parmak izi korunur (tekrar yüklemede kopya
    olmaz) ve kayıt işaretlenir (not_virman): onarım ve eşleme onu bir daha virmana taşımaz. Yeni kayıt id'si."""
    from app.bank_import import describe

    with connect() as c:
        r = c.execute("SELECT * FROM own_transfers WHERE id = ?", (tid,)).fetchone()
        if not r:
            return None
        r = dict(r)
        acc = c.execute("SELECT id FROM accounts WHERE name = ? OR alias = ?", (r["account"], r["account"])).fetchone()
    raw = r.get("raw") or r["description"] or ""
    kind = "gelir" if r["amount"] > 0 else "gider"
    info = describe(raw, r["amount"], owners if owners is not None else owner_names())
    who = _known_counterparty(info["counterparty"]) if info["counterparty"] else None
    desc = info["description"] if not who else who + info["description"][len(info["counterparty"]):]
    note = info["note"] + (f" · {r['note']}" if r.get("note") else "")
    with connect() as c:
        rules = load_rules(c)
    cat = "Diğer Gelir" if kind == "gelir" else categorize(raw, "harcama", rules)
    if who and (cp := get_counterparty(who)) and cp["category"]:
        cat = cp["category"]
    eid = create_entry({"entry_date": r["transfer_date"], "description": desc, "amount": abs(r["amount"]), "kind": kind,
                        "category": cat or "Kategorisiz", "payment": (info["payment"] if not who else "havale") if kind == "gider" else None,
                        "note": note, "import_hash": r["import_hash"], "counterparty": who,
                        "account_id": acc[0] if acc else None, "bill_provider": info["bill_provider"], "not_virman": 1})
    with connect() as c:
        c.execute("DELETE FROM own_transfers WHERE id = ?", (tid,))
    return eid


# ---------------------------------------------------------------- hesaplar arası aktarım (elle / dekonttan)
# Kullanıcının girdiği aktarım iki bacaktır (kaynak hesaptan −, hedef hesaba +), pair_id ikisinde aynı (çıkışın id'si):
# gelir/gider sayılmaz, iki hesabın bakiyesi de değişir (import_hash boş: çapadan sonra sayılır). O hesabın dökümü
# gelince aynı hareket bu bacakla birleşir (import_bank_rows): iki kez sayılmaz.

OWN_ACCOUNT_KINDS = ("banka", "nakit", "diger")


class OwnTransferError(ValueError):
    pass


def _own_account(c, aid: int | None):
    r = c.execute("SELECT id, name, kind FROM accounts WHERE id = ?", (aid,)).fetchone() if aid else None
    if not r or r["kind"] not in OWN_ACCOUNT_KINDS:
        raise OwnTransferError("Hesap bulunamadı")
    return r


def own_pair_legs(tid: int) -> list[dict]:
    """Aktarımın bacakları (çıkış önce). Eşi olmayan (dökümden) tek bacak da döner."""
    with connect() as c:
        r = c.execute("SELECT id, pair_id FROM own_transfers WHERE id = ?", (tid,)).fetchone()
        if not r:
            return []
        if r["pair_id"] is None:
            return rows(c.execute("SELECT * FROM own_transfers WHERE id = ?", (tid,)))
        return rows(c.execute("SELECT * FROM own_transfers WHERE pair_id = ? ORDER BY amount", (r["pair_id"],)))


def add_own_pair(day: str, amount: float, from_id: int, to_id: int, description: str | None = None,
                 note: str | None = None, source: str = "elle", ref: str | None = None, from_file: str | None = None,
                 to_file: str | None = None, created_by: int | None = None) -> int:
    """Kaynak hesaptan hedef hesaba aktarım: iki bacak, aynı pair_id. Dönüş: pair_id (çıkış bacağının id'si)."""
    amount = money.money(abs(amount))
    if not money.gt(amount, 0):
        raise OwnTransferError("Tutar sıfırdan büyük olmalı")
    if from_id == to_id:
        raise OwnTransferError("Nereden ve nereye aynı hesap olamaz")
    with connect() as c:
        fa, ta = _own_account(c, from_id), _own_account(c, to_id)
        label = (description or "").strip() or f"{fa['name']} → {ta['name']}"
        ins = ("INSERT INTO own_transfers (transfer_date, amount, account, description, account_id, pair_id, source, ref, "
               "receipt_file, note, created_at, created_by) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, ?)")
        out_id = c.execute(ins, (day, -amount, fa["name"], label[:500], fa["id"], None, source, ref or None, from_file,
                                 note or None, created_by)).lastrowid
        c.execute("UPDATE own_transfers SET pair_id = ? WHERE id = ?", (out_id, out_id))
        c.execute(ins, (day, amount, ta["name"], label[:500], ta["id"], out_id, source, ref or None, to_file, note or None,
                        created_by))
    return out_id


def add_counter_leg(tid: int, account_id: int, created_by: int | None = None) -> int:
    """Tek bacaklı aktarımın (dökümden, karşı bacağı yok) öbür bacağını kullanıcının seçtiği hesaba ekle: elle bacak
    (source 'elle', import_hash boş: o hesabın çapasından sonraysa bakiyesine girer), pair_id = dökümdeki bacak. O hesabın
    dökümü gelince aynı hareket bu bacağa bağlanır (import_bank_rows ±2 gün): iki kez sayılmaz. Yeni bacağın id'si."""
    with connect() as c:
        t = c.execute("SELECT * FROM own_transfers WHERE id = ?", (tid,)).fetchone()
        if not t:
            raise OwnTransferError("Aktarım bulunamadı")
        acc = _own_account(c, account_id)
        if t["account_id"] == acc["id"]:
            raise OwnTransferError("Nereden ve nereye aynı hesap olamaz")
        if c.execute("SELECT 1 FROM own_transfers WHERE pair_id = ? AND id <> ?", (tid, tid)).fetchone():
            raise OwnTransferError("Bu aktarımın öbür bacağı zaten var")
        c.execute("UPDATE own_transfers SET pair_id = ? WHERE id = ?", (tid, tid))
        return c.execute("INSERT INTO own_transfers (transfer_date, amount, account, description, account_id, pair_id, "
                         "source, created_at, created_by) VALUES (?, ?, ?, ?, ?, ?, 'elle', CURRENT_TIMESTAMP, ?)",
                         (t["transfer_date"], money.money(-t["amount"]), acc["name"], t["description"], acc["id"], tid,
                          created_by)).lastrowid


def _editable_pair(legs: list[dict]) -> bool:
    """Yalnız elle / dekonttan girilmiş, henüz dökümle birleşmemiş aktarım değişir ya da silinir."""
    return bool(legs) and all(x["source"] and x["import_hash"] is None and x["pair_id"] is not None for x in legs)


def update_own_pair(tid: int, day: str, amount: float, from_id: int, to_id: int, description: str | None,
                    note: str | None) -> list[dict]:
    legs = own_pair_legs(tid)
    if not legs:
        raise KeyError(tid)
    if not _editable_pair(legs) or len(legs) != 2:
        raise OwnTransferError("Dökümden gelen aktarımın yalnız açıklaması ve notu değişir")
    amount = money.money(abs(amount))
    if not money.gt(amount, 0):
        raise OwnTransferError("Tutar sıfırdan büyük olmalı")
    if from_id == to_id:
        raise OwnTransferError("Nereden ve nereye aynı hesap olamaz")
    out, inn = legs[0], legs[1]
    with connect() as c:
        fa, ta = _own_account(c, from_id), _own_account(c, to_id)
        label = (description or "").strip() or f"{fa['name']} → {ta['name']}"
        for leg, acc, signed in ((out, fa, -amount), (inn, ta, amount)):
            c.execute("UPDATE own_transfers SET transfer_date = ?, amount = ?, account = ?, account_id = ?, description = ?, "
                      "note = ? WHERE id = ?", (day, signed, acc["name"], acc["id"], label[:500], note or None, leg["id"]))
    return own_pair_legs(tid)


def delete_own_pair(tid: int) -> int:
    legs = own_pair_legs(tid)
    if not legs:
        raise KeyError(tid)
    if not _editable_pair(legs):
        raise OwnTransferError("Dökümden gelen aktarım silinmez; yanlışsa gelir/gider olarak say")
    with connect() as c:
        c.execute(f"DELETE FROM own_transfers WHERE id IN ({','.join('?' * len(legs))})", [x["id"] for x in legs])
    return len(legs)


def own_leg_candidates(day: str, signed_amount: float, account_id: int | None, ref: str | None = None) -> list[dict]:
    """Bu hesapta aynı tutar ve yönde (±1 gün) kayıtlı aktarım bacakları (elle, dekont ya da döküm), en yakın gün önce.
    Başka sorgu numaralı dekontun bacağı sayılmaz (aynı gün aynı tutarda iki ayrı aktarım)."""
    if not account_id:
        return []
    with connect() as c:
        cands = rows(c.execute(
            "SELECT * FROM own_transfers WHERE account_id = ? AND ROUND(amount * 100) = ? "
            "AND transfer_date BETWEEN date(?, '-1 day') AND date(?, '+1 day') "
            "ORDER BY ABS(julianday(transfer_date) - julianday(?)), id", (account_id, money.kurus(signed_amount), day, day, day)))
    return [x for x in cands if not (ref and x.get("ref") and x["ref"] != ref)]


def find_own_leg(day: str, signed_amount: float, account_id: int | None, ref: str | None = None) -> dict | None:
    """Sorgu numarası tutmadan KESİN eşleşen bacak: ±1 gün penceresinde TEK aday ve aynı gün. Birden çok aday ya da
    farklı gün (dün elle girilmiş başka bir aktarım olabilir; S3) kesin değil: own_leg_maybe, kullanıcıya sorulur."""
    cands = own_leg_candidates(day, signed_amount, account_id, ref)
    if len(cands) == 1 and cands[0]["transfer_date"] == day:
        return cands[0]
    return None


def own_leg_maybe(day: str, signed_amount: float, account_id: int | None, ref: str | None = None) -> dict | None:
    """Kesin olmayan aday (find_own_leg tutmadıysa en yakını): "Bu aktarım daha önce eklenmiş olabilir — bağla?"."""
    cands = own_leg_candidates(day, signed_amount, account_id, ref)
    if len(cands) == 1 and cands[0]["transfer_date"] == day:
        return None
    return cands[0] if cands else None


def own_leg_by_ref(ref: str | None) -> dict | None:
    if not ref:
        return None
    with connect() as c:
        r = c.execute("SELECT * FROM own_transfers WHERE ref = ? ORDER BY id LIMIT 1", (ref,)).fetchone()
    return dict(r) if r else None


def _raw_note(e: dict) -> str:
    note = e.get("note") or ""
    return (note.partition("\n")[0][len("Hesap hareketi · "):] if note.startswith("Hesap hareketi · ")
            else (e.get("description") or ""))  # yalnız ilk satır: altında kullanıcı notu olabilir (app/rawnote.py)


def repair_own_transfers(owners: list[str] | None = None) -> list[dict]:
    """Önceden gider sayılmış kendi hesapları arası transferleri düzelt: dökümden gelen (import_hash'li) gider kaydı,
    açıklamasında kullanıcının adı geçiyor ve aynı tutar ±1 gün başka kendi hesabına giriş varsa → virmana taşınır.
    Dökümler farklı sırayla yüklendiğinde (önce giden, sonra gelen) oluşan çift sayımı kapatır. Taşınanları döner."""
    owners = owners if owners is not None else card_holders()
    moved = []
    with connect() as c:
        accounts = {r["id"]: r["name"] for r in c.execute("SELECT id, name FROM accounts")}
        cands = [dict(r) for r in c.execute(
            "SELECT id, entry_date, amount, description, note, account_id, import_hash FROM entries "
            "WHERE kind = 'gider' AND import_hash IS NOT NULL AND import_hash NOT LIKE 'dekont:%' "
            "AND COALESCE(payment, '') <> 'kredi_karti' AND wallet_id IS NULL AND not_virman = 0")]
        # gelen bacak: karşı hesaptan çıkış zaten virman ama giriş gelir sayılmış (eski sınıflama, ad öğrenilmemişti)
        incoming = [dict(r) for r in c.execute(
            "SELECT id, entry_date, amount, description, note, account_id, import_hash, 'gelir' AS kind FROM entries "
            "WHERE kind = 'gelir' AND import_hash IS NOT NULL AND import_hash NOT LIKE 'dekont:%' AND wallet_id IS NULL "
            "AND not_virman = 0 AND debt_id IS NULL AND recurring_id IS NULL AND linked_txn_id IS NULL "
            "AND id NOT IN (SELECT entry_id FROM entry_matches) AND id NOT IN (SELECT entry_id FROM debt_payments "
            "WHERE entry_id IS NOT NULL)")]
    for e in cands:
        acc = accounts.get(e["account_id"], "")
        if not _pairs_own_transfer(e["amount"], e["entry_date"], e["description"], owners, acc):
            continue
        with connect() as c:
            add_own_transfer(c, e["entry_date"], -e["amount"], acc, _raw_note(e), e["import_hash"], owners)
            c.execute("DELETE FROM entries WHERE id = ?", (e["id"],))
        moved.append(e)
    for e in incoming:
        acc = accounts.get(e["account_id"], "")
        raw = _raw_note(e)
        if not _pairs_own_transfer_in(e["amount"], e["entry_date"], raw, owners, acc):
            continue
        with connect() as c:
            add_own_transfer(c, e["entry_date"], e["amount"], acc, raw, e["import_hash"], owners, e["account_id"])
            c.execute("DELETE FROM entries WHERE id = ?", (e["id"],))
        moved.append({**e, "amount": -e["amount"]})  # rapor: imzalı tutar −(−x) = +x (bank_repair 'paired' −amount yazar)
    return moved


def import_overlaps(rows: list[dict], acc_id: int | None, account: str = "", seen: set | None = None,
                    preview: bool = False) -> dict:
    """Aynı hesabın aynı hareketi başka biçimde (PDF ↔ Excel/CSV) zaten yüklenmiş mi? Parmak izi tutmasa da aynı gün,
    aynı tutar ve yönde, dökümden gelmiş kayıt varsa çakışma sayılır (iki kez sayılmasın). Sayım çokluğa göre: o gün o
    tutarda kayıtlı hareket sayısından, bu belgede parmak iziyle zaten tanınanlar düşülür (eş satırlar korunur).
    {"rows": belgedeki çakışan satır sıraları, "count", "from", "to", "message"}."""
    from collections import Counter

    empty = {"rows": set(), "count": 0, "from": None, "to": None, "message": None}
    if not acc_id or not rows:
        return empty
    if seen is None:
        with connect() as c:
            seen = {r[0] for r in c.execute("SELECT import_hash FROM entries WHERE import_hash IS NOT NULL "
                                            "UNION SELECT import_hash FROM own_transfers WHERE import_hash IS NOT NULL "
                                            "UNION SELECT import_hash FROM card_payments WHERE import_hash IS NOT NULL")}
    days = [r["date"] for r in rows if r.get("date")]
    lo, hi = min(days), max(days)
    doc = "import_hash IS NOT NULL AND import_hash NOT LIKE 'mail:%' AND import_hash NOT LIKE 'dekont:%'"
    have: Counter = Counter()
    with connect() as c:
        for d, k, amt in c.execute(f"SELECT entry_date, kind, amount FROM entries WHERE account_id = ? AND {doc} "
                                   "AND entry_date BETWEEN ? AND ?", (acc_id, lo, hi)):
            have[(d, money.kurus(amt if k == "gelir" else -amt))] += 1
        for d, amt in c.execute(f"SELECT pay_date, amount FROM card_payments WHERE account_id = ? AND {doc} "
                                "AND pay_date BETWEEN ? AND ?", (acc_id, lo, hi)):
            have[(d, money.kurus(-amt))] += 1
        for d, amt in c.execute(f"SELECT transfer_date, amount FROM own_transfers WHERE {doc} AND (account_id = ? "
                                "OR (account_id IS NULL AND account = ?)) AND transfer_date BETWEEN ? AND ?",
                                (acc_id, account or "", lo, hi)):
            have[(d, money.kurus(amt))] += 1
    key = lambda r: (r["date"], money.kurus(r["amount"]))  # noqa: E731
    for r in rows:  # bu belgede parmak iziyle tanınanlar (tekrar) o günün kayıtlı hareketlerinden biridir
        if r.get("amount") is not None and (r["hash"] in seen or r.get("alt_hash") in seen):
            have[key(r)] -= 1
    out = set()
    for i, r in enumerate(rows):
        if r.get("amount") is None or r["hash"] in seen or r.get("alt_hash") in seen or str(r["hash"]).startswith("mail:"):
            continue
        if have[key(r)] > 0:
            have[key(r)] -= 1
            out.add(i)
    if not out:
        return empty
    ds = sorted(rows[i]["date"] for i in out)
    msg = (f"Bu hesabın {_tr_day(ds[0])}–{_tr_day(ds[-1])} aralığındaki {len(out)} hareket başka bir belgeden (ör. aynı "
           f"dönemin PDF'i ya da Excel'i) zaten yüklü: aynı gün ve tutarla kayıtlı olduğu için tekrar "
           f"{'eklenmeyecek' if preview else 'eklenmedi'}.")
    return {"rows": out, "count": len(out), "from": ds[0], "to": ds[-1], "message": msg}


def _tr_day(d: str) -> str:
    return f"{d[8:10]}.{d[5:7]}.{d[:4]}"


def import_bank_rows(rows: list[dict], account: str = "", owners: list[str] | None = None, account_id: int | None = None,
                     iban: str | None = None, new_account: bool = False, check_overlap: bool = True) -> dict:
    """Ayrıştırılmış hesap hareketlerini kaydet. Özet sayaçları döner.
    account: dökümün bankası (metin); account_id: kullanıcının seçtiği hesap (yoksa IBAN / banka adıyla bulunur).
    Defter başına tek içe aktarma (import_lock; C1)."""
    with import_lock():
        return _import_bank_rows(rows, account, owners, account_id, iban, new_account, check_overlap)


def _import_bank_rows(rows: list[dict], account: str, owners: list[str] | None, account_id: int | None,
                      iban: str | None, new_account: bool, check_overlap: bool) -> dict:
    import re as _re
    from datetime import date as _date, timedelta

    from app.textnorm import normalize

    stats = {"gelir": 0, "gider": 0, "kart_odemesi": 0, "virman": 0, "tekrar": 0, "eslesen_elle": 0,
             "odendi_isaretlenen": 0, "maas": 0}
    from app.bank_import import short_bank

    from app import sync

    acc_id = sync.account_for_import(account or None, iban, account_id, new_account)
    with connect() as c:
        rules = load_rules_sub(c)
        seen = {r[0] for r in c.execute("SELECT import_hash FROM entries WHERE import_hash IS NOT NULL "
                                        "UNION SELECT import_hash FROM own_transfers WHERE import_hash IS NOT NULL "
                                        "UNION SELECT import_hash FROM card_payments WHERE import_hash IS NOT NULL")}
        recurring = [dict(r) for r in c.execute("SELECT * FROM recurring")]
    from app.bank_import import counterparty

    # bu dökümdeki ve daha önce görülen kişiler: aynı tutarda birden çok havale varsa elle girilen kaydı kişiye göre eşle
    people = {p for p in (counterparty(x["description"], x["amount"], owners) for x in rows
                          if x.get("type") in ("gelir", "gider")) if p}
    with connect() as c:
        people |= {n for (n,) in c.execute("SELECT DISTINCT counterparty FROM entries WHERE counterparty IS NOT NULL")}
    # elle girilenle kesin eşleşme için: bu dökümdeki diğer yeni satırlar (aynı tutarda ikinci satır varsa sorulur)
    for x in rows:  # eski biçim parmak iziyle yüklenmiş hareket: kayıtlı izi kullan (tekrar sayılır, belge bağı korunur)
        if x["hash"] not in seen and x.get("alt_hash") in seen:
            x["hash"] = x["alt_hash"]
    batch = [x for x in rows if x.get("type") in ("gelir", "gider") and x.get("amount") is not None and x["hash"] not in seen]
    overlap = import_overlaps(rows, acc_id, account, seen) if check_overlap else import_overlaps([], None)
    if overlap["count"]:
        stats["cakisma"] = overlap["count"]
        stats["uyari"] = overlap["message"]
    family = family_names()
    for i_row, r in enumerate(rows):
        if i_row in overlap["rows"]:  # başka biçimde (PDF ↔ Excel) zaten yüklenmiş hareket: iki kez sayılmaz
            continue
        # dekontla önceden eklenmiş aynı işlem: dökümdeki satırla birleşir (iki kez sayılmaz). Hesabı seçilmeden
        # kaydedilmiş dekont (Transferler → dekonttan) da birleşir ve bu hesaba bağlanır; kullanıcının notu korunur.
        if acc_id and r["hash"] not in seen and r.get("amount") is not None:
            with connect() as c:
                dk = c.execute("SELECT id, note FROM entries WHERE import_hash LIKE 'dekont:%' AND "
                               "(account_id = ? OR (account_id IS NULL AND wallet_id IS NULL)) AND entry_date = ? "
                               "AND ROUND(amount * 100) = ? AND kind = ? ORDER BY account_id IS NULL LIMIT 1",
                               (acc_id, r["date"], money.kurus(abs(r["amount"])), "gelir" if r["amount"] > 0 else "gider")).fetchone()
                if dk:
                    from app import rawnote

                    mine = rawnote.user_note(dk["note"])
                    keep = mine if mine and not mine.startswith("Dekont (") else "Dekontla eşleşti"
                    c.execute("UPDATE entries SET import_hash = ?, note = ?, account_id = COALESCE(account_id, ?) WHERE id = ?",
                              (r["hash"], f"Hesap hareketi · {r['description']}\n{keep}", acc_id, dk["id"]))
            if dk:
                seen.add(r["hash"])
                stats["tekrar"] += 1
                continue
        # elle / dekonttan girilmiş hesaplar arası aktarımın bu hesaptaki bacağı: dökümdeki satırla birleşir (iki kez sayılmaz;
        # bacak artık çapanın içinde). Bildirim (mail:) satırı bacağı değiştirmez, yalnız tekrar sayılır.
        if acc_id and r["hash"] not in seen and r.get("amount") is not None and r.get("type") in ("gelir", "gider", "virman"):
            with connect() as c:
                leg = c.execute("SELECT id FROM own_transfers WHERE import_hash IS NULL AND source IS NOT NULL "
                                "AND account_id = ? AND ROUND(amount * 100) = ? "
                                "AND transfer_date BETWEEN date(?, '-2 days') AND date(?, '+2 days') "
                                "ORDER BY ABS(julianday(transfer_date) - julianday(?)), id LIMIT 1",
                                (acc_id, money.kurus(r["amount"]), r["date"], r["date"], r["date"])).fetchone()
                if leg and not r["hash"].startswith("mail:"):
                    c.execute("UPDATE own_transfers SET import_hash = ?, raw = ?, transfer_date = ? WHERE id = ?",
                              (r["hash"], (r.get("description") or "")[:500], r["date"], leg["id"]))
            if leg:
                seen.add(r["hash"])
                stats["tekrar" if r["hash"].startswith("mail:") else "virman"] += 1
                continue
        if r["hash"] in seen or (r["hash"].startswith("mail:") and _already_imported(r, people, owners)):
            stats["tekrar"] += 1
            if acc_id:  # eski yükleme hesapsız kaldıysa: tekrar yüklenince hesabına bağlanır
                with connect() as c:
                    c.execute("UPDATE entries SET account_id = ? WHERE import_hash = ? AND account_id IS NULL AND wallet_id IS NULL",
                              (acc_id, r["hash"]))
                    c.execute("UPDATE recurring SET account_id = ? WHERE account_id IS NULL AND id IN "
                              "(SELECT recurring_id FROM entries WHERE import_hash = ? AND recurring_id IS NOT NULL)",
                              (acc_id, r["hash"]))  # maaş bu hesaba yatıyormuş: sabit kalem öğrenir
            continue
        d = _date.fromisoformat(r["date"])
        if r["type"] == "iptal":  # bankanın iptal edip geri ödediği ödeme ve iadesi: birbirini götürür, kayıt açılmaz
            stats["iptal"] = stats.get("iptal", 0) + 1
            continue
        if r["type"] == "virman":
            stats["virman"] += 1
            with connect() as c:
                if not r["hash"].startswith("mail:"):  # PDF geldi: aynı aktarımın bildirimden gelen geçici kaydını sil
                    c.execute("DELETE FROM own_transfers WHERE import_hash LIKE 'mail:%' AND ROUND(amount * 100) = ? "
                              "AND transfer_date BETWEEN date(?, '-2 days') AND date(?, '+2 days')",
                              (money.kurus(r["amount"]), r["date"], r["date"]))
                add_own_transfer(c, r["date"], r["amount"], account, r["description"], r["hash"], owners, acc_id)
            continue
        if (r["type"] == "gider" and _pairs_own_transfer(abs(r["amount"]), r["date"], r["description"], owners, account)
                or r["type"] == "gelir" and _pairs_own_transfer_in(r["amount"], r["date"], r["description"], owners,
                                                                    account)):
            # karşılığı kendi başka hesabına giriş olarak zaten var (ör. Halkbank → VakıfBank): harcama değil, virman
            stats["virman"] += 1
            with connect() as c:
                add_own_transfer(c, r["date"], r["amount"], account, r["description"], r["hash"], owners, acc_id)
            seen.add(r["hash"])
            continue
        if r["type"] in ("gider", "gelir") and owner_party_transfer(r["description"], r["amount"], owners):
            # karşı taraf kullanıcının kendisi, karşı bacak henüz yok: kendi hesabına aktarım (bekleyen bacak); öbür
            # bankanın dökümü gelince _pairs_own_transfer(_in) onu da aktarım yapar → iki bacak tek aktarım
            stats["virman"] += 1
            stats["virman_bekliyor"] = stats.get("virman_bekliyor", 0) + 1
            with connect() as c:
                add_own_transfer(c, r["date"], r["amount"], account, r["description"], r["hash"], owners, acc_id)
            seen.add(r["hash"])
            continue
        if r["type"] == "gider" and household_transfer(r["description"], r["amount"], family):
            # aile paketi: alıcı defterdeki aile üyesi → ev içi aktarım, gider değil (üyenin harcaması kendi kaydından)
            stats["virman"] += 1
            stats["ev_ici"] = stats.get("ev_ici", 0) + 1
            with connect() as c:
                add_own_transfer(c, r["date"], r["amount"], account, r["description"], r["hash"], owners, acc_id)
                c.execute("UPDATE own_transfers SET note = COALESCE(note, ?) WHERE import_hash = ?",
                          ("Ev içi aktarım (aile üyesi)", r["hash"]))
            seen.add(r["hash"])
            continue
        if r["type"] == "gider" and match_card_payment(abs(r["amount"]), r["date"]):
            r["type"] = "kart_odemesi"  # açıklamada "kart" yok ama tutar bir ekstreyle birebir
        if r["type"] == "kart_odemesi":
            stats["kart_odemesi"] += 1
            amt = abs(r["amount"])
            card = _re.search(r"\d{4}\s*\*+\s*(\d{4})", r["description"])
            with connect() as c:
                if not r["hash"].startswith("mail:"):
                    c.execute("DELETE FROM card_payments WHERE import_hash LIKE 'mail:%' AND ROUND(amount * 100) = ? "
                              "AND pay_date BETWEEN date(?, '-2 days') AND date(?, '+2 days')", (money.kurus(amt), r["date"], r["date"]))
                # elle "ekstreyi bu hesaptan ödedim" denmişse (aynı hesap, aynı tutar, ±3 gün): yeni kayıt açılmaz,
                # elle girilen ödeme dökümün satırı olur (parmak izi ve tarih dökümden)
                manual = c.execute(
                    "SELECT id FROM card_payments WHERE import_hash IS NULL AND ROUND(amount * 100) = ? "
                    "AND pay_date BETWEEN date(?, '-3 days') AND date(?, '+3 days') AND account_id IS NOT NULL "
                    "AND account_id = ? ORDER BY ABS(julianday(pay_date) - julianday(?)) LIMIT 1",
                    (money.kurus(amt), r["date"], r["date"], acc_id, r["date"])).fetchone() if acc_id else None
                if manual:
                    c.execute("UPDATE card_payments SET import_hash = ?, pay_date = ?, description = ?, "
                              "card_last4 = COALESCE(card_last4, ?) WHERE id = ?",
                              (r["hash"], r["date"], r["description"][:300], card.group(1) if card else None, manual["id"]))
                    c.execute("UPDATE statements SET paid_at = ? WHERE id = (SELECT statement_id FROM card_payments "
                              "WHERE id = ?)", (r["date"], manual["id"]))
                    stats["eslesen_elle"] += 1
                    seen.add(r["hash"])
                    continue
                c.execute("INSERT OR IGNORE INTO card_payments (pay_date, amount, card_last4, account, description, import_hash, "
                          "account_id) VALUES (?, ?, ?, ?, ?, ?, ?)", (r["date"], amt, card.group(1) if card else None,
                                                                       account, r["description"][:300], r["hash"], acc_id))
            seen.add(r["hash"])
            continue
        kind = "gelir" if r["amount"] > 0 else "gider"
        amount = abs(r["amount"])
        desc = r["description"]
        # daha önce elle girilmiş aynı hareket (ör. havaleyle ödenen psikolog) → yeni kayıt açma, bağla
        with connect() as c:
            # e-posta bildiriminden gelen geçici kayıt (aynı hareket, bankadan) ve kumbaradan altın/döviz alımı (tahmini
            # fiyatla yazılmış olabilir: ±%10 içinde eşleşir, gerçek tutara güncellenir) doğrudan birleşir
            cands = [dict(x) for x in c.execute(
                """SELECT id, entry_date, description, note, counterparty, amount, category FROM entries
                   WHERE ((import_hash LIKE 'mail:%' AND COALESCE(payment, '') <> 'kredi_karti' AND ROUND(amount * 100) = ?)
                          OR (import_hash IS NULL AND category = ? AND ABS(amount - ?) <= ? * 0.10))
                   AND import_hash IS NOT ? AND wallet_id IS NULL AND kind = ?
                   AND entry_date BETWEEN ? AND ?""",
                (money.kurus(amount), JAR_BUY_CATEGORY, amount, amount, r["hash"], kind,
                 (d - timedelta(days=3)).isoformat(), (d + timedelta(days=3)).isoformat()))]
            who_here = counterparty(r["description"], r["amount"], owners) or _who_hint(r, owners)
            dup = _pick_manual(cands, who_here, people, d)
            if dup:
                c.execute("UPDATE entries SET import_hash = ?, counterparty = COALESCE(counterparty, ?), "
                          "account_id = COALESCE(account_id, ?) WHERE id = ?", (r["hash"], who_here, acc_id, dup["id"]))
                if money.ne(dup["amount"], amount):  # kumbara alımı: bankadaki gerçek tutar
                    _sync_jar_purchase(c, dup["id"], amount)
            else:
                # elle girilmiş aynı hareket (ör. havaleyle ödenen psikolog): KESİN eşleşmede yeni kayıt açılmaz, bağlanır.
                # muhtemel eşleşmeler (tarih ±3–5, küçük tutar farkı, birden çok aday) kayıt olarak eklenir ve sorulur
                dup = sync.pick_for_row(c, r, kind, amount, acc_id, who_here, people, batch)
                if dup:
                    sync.attach_row(c, dup, r, kind, amount, acc_id, who_here)
            if dup:
                matched = c.execute("SELECT counterparty FROM entries WHERE id = ?", (dup["id"],)).fetchone()[0]
        if dup:  # bağlantı yazıldıktan sonra (ayrı bağlantı açan borç kapatma kilitlenmesin)
            if link_debt_movement(matched, kind, amount, r["date"], dup["id"]):
                stats["borc_hareketi"] = stats.get("borc_hareketi", 0) + 1
            stats["eslesen_elle"] += 1
            seen.add(r["hash"])
            continue
        norm = normalize(desc)
        category = sub = None
        rec = None
        if kind == "gelir":
            rec = _import_income_recurring(recurring, r["description"], d, acc_id, amount)
            if rec:
                desc, category = rec["description"], rec["category"]  # sabit kaleme bağlansın
                stats["maas"] += 1
                if acc_id and not rec.get("account_id"):  # maaş bu hesaba yatıyor: sabit kalem öğrenir
                    with connect() as c:
                        c.execute("UPDATE recurring SET account_id = ? WHERE id = ? AND account_id IS NULL", (acc_id, rec["id"]))
                    rec["account_id"] = acc_id
                # tarihe en yakın dönemin maaşı zaten elle girildi/onaylandıysa: yeni kayıt açma,
                # bankadaki gerçek tutar ve tarihle güncelle (net maaş elle girilenden birkaç lira farklı olabilir)
                target = _nearest_recurring_month(rec, d)
                with connect() as c:
                    existing = c.execute(
                        "SELECT id FROM entries WHERE recurring_id = ? AND month = ? AND import_hash IS NULL AND skipped = 0",
                        (rec["id"], target)).fetchone()
                    if existing:
                        c.execute("UPDATE entries SET amount = ?, entry_date = ?, import_hash = ?, note = ?, "
                                  "account_id = COALESCE(account_id, ?) WHERE id = ?",
                                  (amount, r["date"], r["hash"], f"Hesap hareketi · {r['description']}", acc_id, existing["id"]))
                        stats["eslesen_elle"] += 1
                        seen.add(r["hash"])
                        continue
            category = category or ("Maaş" if is_salary_text(desc) else "Diğer Gelir")
        else:
            category, sub = categorize_sub(desc, "harcama", rules)
            if category == "Kategorisiz":
                category = None
        from app.bank_import import describe, transfer_note

        # açıklama, kişi, ödeme biçimi, fatura kurumu: app/bank_import.describe (onarım da aynısını kullanır)
        info = describe(r["description"], r["amount"], owners)
        payment, bill_provider = info["payment"], info["bill_provider"]
        who = None if rec else info["counterparty"] or _who_hint(r, owners)  # maaşta işveren kişi değil
        note_text = f"Hesap hareketi · {r['description']}"  # ham metin her zaman notta (app/rawnote.py)
        if who:
            who, payment = _known_counterparty(who), "havale"
            cp = get_counterparty(who)
            if cp and cp["category"]:
                category, sub = cp["category"], None  # kişiye verilmiş kategori
            if desc == r["description"]:  # 'Elif Demir · not' (bilinen kişi adının yazılışıyla)
                note = transfer_note(r["description"], owners, who)
                desc = who + (f" · {note}" if note else "")
                note_text = f"Hesap hareketi · {r['description']}"
        elif not rec:
            desc, note_text = info["description"], info["note"]
        if desc == r["description"] and len(desc) > 120:
            desc = desc[:120]  # uzun banka metni notta tam haliyle kalır
        row = {"entry_date": r["date"], "description": desc, "amount": amount, "kind": kind,
               "category": category or "Kategorisiz", "payment": payment if kind == "gider" else None,
               "note": note_text, "bill_provider": bill_provider,
               "import_hash": r["hash"], "counterparty": who, "account_id": acc_id, "subcategory": sub if category else None}
        # sabit kalem dökümden önce elle onaylandıysa (kira birkaç gün geç, fatura plandan farklı tutarda gelir):
        # o kayıt bu satır olur; yeni kayıt komşu döneme bağlanıp iki kez sayılmaz
        with connect() as c:
            eid = sync.attach_recurring_row(c, row, r)
        if eid:
            stats["eslesen_elle"] += 1
        else:
            eid = create_entry(row)
            stats[kind] += 1
        if link_debt_movement(who, kind, amount, r["date"], eid):
            stats["borc_hareketi"] = stats.get("borc_hareketi", 0) + 1
        seen.add(r["hash"])
    # hesabın son bakiyesi: dökümdeki en son hareketin bakiyesi (kayıtlar yazıldıktan sonra çapalanır; yeniden eskiye
    # sıralı dosyada günün son hareketi üstteki satır: bank_import.last_balance)
    fit_overflowing_splits()  # elle girilen bölünmüş kayıt bankadaki (daha küçük) tutarı aldıysa
    from app.bank_import import last_balance

    lb = last_balance(rows)
    if lb and acc_id:  # (dekontlar bu yola girmez: app/dekont.py, bakiyeye dokunmaz)
        d_, bal = lb
        with connect() as c:
            acc_name = c.execute("SELECT name FROM accounts WHERE id = ?", (acc_id,)).fetchone()[0]
        set_account_balance(acc_name, bal, d_, source="dokum")
    # öğrenilmiş kurallarla eşleşenler birleşir; kalan muhtemeller Yapılacaklar'da sorulur
    # önce yüklenen dökümde gider sayılmış, bu dökümle karşılığı gelen kendi hesapları arası transferler
    # ekstrelerin ödendi işaretleri: bütün kart ödemelerinden, yükleme sırasından bağımsız
    stats["odendi_isaretlenen"] = reassign_statement_payments()["marked"]
    # hesabı söylenmeden "ödendi" denmiş ekstre: dökümdeki aynı ödemeyle eşleşir (hesabı belirsiz kalemi kapanır)
    # (yanıtın alanları değişmesin diye sayı stats'a yazılmaz)
    link_unknown_statement_payments()
    moved = repair_own_transfers(owners)
    if moved:
        stats["virman"] += len(moved)
        stats["gider"] = max(0, stats["gider"] - sum(1 for m in moved if m["import_hash"] in {r["hash"] for r in rows}))
    rec = sync.reconcile()
    if rec["kural"]:
        stats["eslesen_kural"] = rec["kural"]
    asked = sum(1 for p in sync.find_pairs() if not p["auto"] and p["source"] == "dokum")
    if asked:
        stats["eslesme_sorusu"] = asked
    link_salary_entries()  # maaş kalemi sonradan açıldıysa ya da banka metni kalemin adını taşımıyorsa
    link_recurring_transfers()  # adı tutmayan kira/aidat havalesi (kural öncesi yüklenmiş ya da kalem sonradan açılmış)
    return stats


# ---------------------------------------------------------------- kişiler (transferler paneli)

def _mentions(entry: dict, name: str) -> bool:
    """Elle girilen kayıt bu kişiden mi bahsediyor? ('Mehmet'e borç' ↔ 'Mehmet Aydın'). Soyad tek başına yetmez:
    aynı soyadlı iki kişi (aile) karışmasın; ad ya da ad+soyad geçmeli."""
    import re as _re

    from app.textnorm import normalize

    words = set(_re.findall(r"[A-Z]+", normalize(" ".join(str(entry.get(k) or "") for k in ("description", "note", "counterparty")))))
    toks = _re.findall(r"[A-Z]+", normalize(name))
    if not toks:
        return False
    # Türkçe ek: 'HARUNA', 'HARUNUN' gibi yazımlar da ad sayılsın
    return any(w == toks[0] or (w.startswith(toks[0]) and len(w) - len(toks[0]) <= 3) for w in words)


def _pick_manual(cands: list[dict], who: str | None, people: set[str], d) -> dict | None:
    """Aynı tutar ve ±3 gün içindeki elle girilmiş kayıtlardan banka hareketine en uygunu.
    1) Hareketin karşı tarafını anan kayıt  2) Başka bir kişiyi anmayan kayıt  — ikisinde de tarihe en yakın."""
    from datetime import date as _date

    def closest(xs):
        return min(xs, key=lambda x: abs((_date.fromisoformat(x["entry_date"]) - d).days)) if xs else None

    if who:
        named = [x for x in cands if _mentions(x, who)]
        if named:
            return closest(named)
    return closest([x for x in cands if not any(_mentions(x, p) for p in people if p != who)])


def known_counterparty(name: str) -> str:
    return _known_counterparty(name)


def _known_counterparty(name: str) -> str:
    """Aynı kişi farklı bankada farklı yazılabilir ('Elif DEMIR' / 'Elif Demir'): ilk kaydedilen yazılışı kullan."""
    import re as _re

    from app.textnorm import normalize

    key = _re.sub(r"[^A-Z]", "", normalize(name))
    with connect() as c:
        for (n,) in c.execute("SELECT DISTINCT counterparty FROM entries WHERE counterparty IS NOT NULL "
                              "UNION SELECT name FROM counterparties UNION SELECT person FROM debts"):
            if _re.sub(r"[^A-Z]", "", normalize(n)) == key:
                return n
    return name


def get_counterparty(name: str) -> dict | None:
    with connect() as c:
        r = c.execute("SELECT * FROM counterparties WHERE name = ?", (name,)).fetchone()
        return dict(r) if r else None


def set_counterparty(name: str, category: str | None = None, track_debt: bool | None = None, note: str | None = None) -> int:
    """Kişi ayarı; kategori verilirse o kişinin tüm transferlerine uygulanır. Etkilenen kayıt sayısını döner."""
    cur = get_counterparty(name) or {"category": None, "track_debt": 0, "note": None}
    cat = category if category is not None else cur["category"]
    td = int(track_debt) if track_debt is not None else cur["track_debt"]
    with connect() as c:
        c.execute("INSERT OR REPLACE INTO counterparties (name, category, track_debt, note) VALUES (?, ?, ?, ?)",
                  (name, cat, td, note if note is not None else cur["note"]))
        if category:
            return c.execute("UPDATE entries SET category = ?, subcategory = CASE WHEN category = ? THEN subcategory END "
                             "WHERE counterparty = ?", (category, category, name)).rowcount
    return 0


def rename_counterparty(old: str, new: str) -> dict:
    """Kişiyi yeniden adlandır ya da başka kişiyle birleştir ('Zeynep Kaya' → 'Zeynep Yılmaz'): o kişinin bütün
    kayıtları (karşı taraf, 'Ad · not' biçimindeki açıklama), borç defteri ve kişi ayarı yeni ada geçer. Hedef zaten
    varsa birleşir: hedefin kategori/ayarı korunur, boşsa eskininki alınır. Sayıları döner."""
    old, new = (old or "").strip(), (new or "").strip()
    if not old or not new:
        raise ValueError("Ad boş olamaz")
    if old == new:
        return {"entries": 0, "debts": 0, "merged": False, "name": new}
    with connect() as c:
        merged = c.execute("SELECT 1 FROM entries WHERE counterparty = ? UNION SELECT 1 FROM debts WHERE person = ? "
                           "UNION SELECT 1 FROM counterparties WHERE name = ?", (new, new, new)).fetchone() is not None
        n_desc = c.execute("UPDATE entries SET description = ? || substr(description, ?) WHERE counterparty = ? "
                           "AND (description = ? OR description LIKE ? || ' · %')",
                           (new, len(old) + 1, old, old, old)).rowcount
        n = c.execute("UPDATE entries SET counterparty = ? WHERE counterparty = ?", (new, old)).rowcount
        d = c.execute("UPDATE debts SET person = ? WHERE person = ?", (new, old)).rowcount
        src = c.execute("SELECT * FROM counterparties WHERE name = ?", (old,)).fetchone()
        dst = c.execute("SELECT * FROM counterparties WHERE name = ?", (new,)).fetchone()
        if src:
            if dst:
                c.execute("UPDATE counterparties SET category = COALESCE(category, ?), track_debt = MAX(track_debt, ?), "
                          "note = COALESCE(note, ?) WHERE name = ?", (src["category"], src["track_debt"], src["note"], new))
                c.execute("DELETE FROM counterparties WHERE name = ?", (old,))
            else:
                c.execute("UPDATE counterparties SET name = ? WHERE name = ?", (new, old))
    return {"entries": n, "descriptions": n_desc, "debts": d, "merged": merged, "name": new}


def _own_name_keys() -> set[str]:
    """Kullanıcının kendi adı (hesap dökümlerinin sahibi) — boşluksuz, Türkçe harfsiz: 'AY ŞE YILMAZ' = 'Ayşe
    Yılmaz'. Kart sahipleri katılmaz: ek kart sahibi (eş, çocuk) Transferler'de kişi olarak kalır."""
    import re as _re

    from app.textnorm import normalize

    return {k for k in (_re.sub(r"[^A-Z]", "", normalize(o)) for o in owner_names() if o) if len(k) >= 6}


def transfers_overview(month: str | None = None, start: str | None = None, end: str | None = None) -> dict:
    """Kişi kişi transferler. month='2026-10' ya da start/end (dahil) verilirse kişi toplamları ve items o aralıkta;
    her kişinin ve genelin aylık kırılımı (months) her zaman tüm zaman için. Kullanıcının kendi adıyla kayıtlı
    hareketler kişi değildir: self'te döner (kendi hesapları arası aktarım adayı; Hesaplar'da eşleşir)."""
    import re as _re

    from app.textnorm import normalize

    from app import book

    if month:
        start, end = f"{month}-01", f"{month}-31"
    # ortak defter üyesi: gizli hesap/kart ve gizli işaretli kayıtlar toplamlara da girmez (güvenlik denetimi 18.11, O6)
    hide_sql, hide_args = book.entry_sql("e")
    where, args = "e.counterparty IS NOT NULL" + hide_sql, list(hide_args)
    if start:
        where, args = where + " AND e.entry_date >= ?", [*args, start]
    if end:
        where, args = where + " AND e.entry_date <= ?", [*args, end]
    own_keys = _own_name_keys()
    is_self = lambda n: _re.sub(r"[^A-Z]", "", normalize(n or "")) in own_keys  # noqa: E731
    with connect() as c:
        people = rows(c.execute(
            f"""SELECT e.counterparty AS name,
                      ROUND(SUM(CASE WHEN e.kind = 'gider' THEN e.amount ELSE 0 END), 2) AS sent,
                      ROUND(SUM(CASE WHEN e.kind = 'gelir' THEN e.amount ELSE 0 END), 2) AS received,
                      COUNT(*) AS count, MAX(e.entry_date) AS last_date,
                      cp.category AS category, COALESCE(cp.track_debt, 0) AS track_debt
               FROM entries e LEFT JOIN counterparties cp ON cp.name = e.counterparty
               WHERE {where} GROUP BY e.counterparty ORDER BY sent + received DESC""", args))
        own = book.filter_own_transfers(rows(c.execute("SELECT * FROM own_transfers ORDER BY transfer_date DESC")))
        items = rows(c.execute(
            "SELECT id, entry_date, description, amount, kind, category, counterparty, note, account_id FROM entries e "
            f"WHERE {where} ORDER BY entry_date DESC", args))
        monthly = rows(c.execute(
            "SELECT counterparty AS name, substr(entry_date, 1, 7) AS month, "
            "ROUND(SUM(CASE WHEN kind = 'gider' THEN amount ELSE 0 END), 2) AS sent, "
            "ROUND(SUM(CASE WHEN kind = 'gelir' THEN amount ELSE 0 END), 2) AS received, COUNT(*) AS count "
            f"FROM entries e WHERE counterparty IS NOT NULL{hide_sql} GROUP BY 1, 2 ORDER BY 2 DESC", hide_args))
    self_items = [i for i in items if is_self(i["counterparty"])]
    people = [p for p in people if not is_self(p["name"])]
    items = [i for i in items if not is_self(i["counterparty"])]
    debts = list_debts()
    by_name = {p["name"]: p for p in people}
    for p in people:
        p["net"] = round(p["received"] - p["sent"], 2)  # + ise sana gelen fazla
    for d in debts:
        if d["person"] not in by_name and not month and not start and not end:
            # sadece defterde olan kişi (ör. nakit/altın borcu)
            by_name[d["person"]] = {"name": d["person"], "sent": 0.0, "received": 0.0, "net": 0.0, "count": 0,
                                    "last_date": d["debt_date"], "category": None, "track_debt": 1}
            people.append(by_name[d["person"]])
    per: dict[str, list] = {}
    totals: dict[str, dict] = {}
    for m in monthly:
        if is_self(m["name"]):
            continue
        per.setdefault(m["name"], []).append({k: m[k] for k in ("month", "sent", "received", "count")})
        t = totals.setdefault(m["month"], {"month": m["month"], "sent": 0.0, "received": 0.0, "count": 0})
        t["sent"], t["received"], t["count"] = round(t["sent"] + m["sent"], 2), round(t["received"] + m["received"], 2), t["count"] + m["count"]
    for p in people:
        # açık borç/alacak birim birim: {"TRY": -200, "CEYREK_ALTIN": 2} (+ alacak, − borç)
        bal: dict[str, float] = {}
        for d in debts:
            if d["person"] == p["name"] and not d["settled_at"]:
                bal[d["asset"]] = round(bal.get(d["asset"], 0) + (d["remaining"] if d["direction"] == "alacak" else -d["remaining"]), 4)
        p["open"] = {k: v for k, v in bal.items() if v}
        p["months"] = per.get(p["name"], [])
    return {"people": people, "own": own, "items": items, "debts": debts, "self": self_items,
            "months": sorted(totals.values(), key=lambda t: t["month"], reverse=True),
            "range": {"month": month, "start": start, "end": end}}


def interest_charges(period: str) -> list[dict]:
    """Bu dönemin ekstrelerindeki faiz / vade farkı / faize bağlı vergi satırları ve nedeni için önceki ekstre ile
    ona yapılan ödemeler (geç mi, eksik mi). Ortak defter üyesine gizli kartın / gizli işaretli satırın faizi gelmez."""
    from app import book

    with connect() as c:
        rs = book.filter_card_txns(rows(c.execute(
            "SELECT t.id, t.txn_date, t.description, t.amount, t.txn_type, t.hidden, s.id AS statement_id, s.bank, s.card_no, "
            "s.card_no AS account, s.period_end FROM transactions t "
            "JOIN statements s ON s.id = t.statement_id WHERE t.txn_type = 'faiz_ucret' AND t.is_deleted = 0 "
            "AND substr(s.period_end, 1, 7) = ?", (period,))))
        out = []
        for st_id in dict.fromkeys(r["statement_id"] for r in rs):
            lines = [r for r in rs if r["statement_id"] == st_id]
            st = lines[0]
            prev = c.execute("SELECT period_end, due_date, total_debt FROM statements WHERE card_no = ? AND bank = ? "
                             "AND period_end < ? ORDER BY period_end DESC LIMIT 1",
                             (st["card_no"], st["bank"], st["period_end"])).fetchone()
            pays = []
            if prev and prev["due_date"]:
                pays = rows(c.execute("SELECT pay_date, amount FROM card_payments WHERE card_last4 = ? AND pay_date >= ? "
                                      "AND pay_date <= ? ORDER BY pay_date",
                                      (st["card_no"][-4:], prev["period_end"], _shift_days(prev["due_date"], 25))))
            out.append({"bank": st["bank"], "card_no": st["card_no"], "period_end": st["period_end"], "lines": lines,
                        "prev": dict(prev) if prev else None, "payments": pays})
    return out


def statement_paid(st: dict, d: str | None = None, today: str | None = None) -> float | None:
    """Ekstreye d günü itibarıyla ödenmiş sayılan tutar (yoksa None). Tek kural (Ödemeler durumu, Kartlarım, net
    durum, kart borcu hepsi bunu kullanır): kullanıcı "ödendi" işaretlediyse (paid_at dolu) bugün ve sonrası için
    ödenmiş sayılır, ödeme tarihi ileri bir gün seçilmiş olsa da (Ödemeler "ödendi" derken Kartlarım "Ödenecek"
    demesin). Yalnız GEÇMİŞ bir gün (d < bugün) sorulursa o güne kadar yapılmış ödeme sayılır (paid_at ≤ d).
    today: hesabın "bugün"ü (geçmiş tarihli hesapta o gün; verilmezse sistem günü)."""
    if not st.get("paid_at") or st.get("paid_amount") is None:
        return None
    if d is None or st["paid_at"] <= d or d >= (today or date.today().isoformat()):
        return st["paid_amount"]
    return None


def statement_remaining(st: dict, d: str | None = None, today: str | None = None) -> float:
    """Ekstrenin d günü ödenmemiş kısmı (d yoksa bugün itibarıyla bilinen). Kısmi ödeme düşülür; 1 kuruşluk eksik
    ödeme ödendi sayılır (finance._status ile aynı). Ödenmiş sayılma kuralı statement_paid."""
    paid = statement_paid(st, d, today) or 0
    rem = (st["total_debt"] or 0) - paid
    return money.money(rem) if money.diff_k(rem, 0) > 1 else 0.0


def latest_card_statements(d: str, statements: list[dict] | None = None, include_excel: bool = False) -> dict[str, dict]:
    """Kart (kart numarası) başına d gününe kadar kesilmiş EN SON ekstre. Kartın borcu yalnız budur: ödenmeyen eski
    ekstreler yeni ekstrenin devreden borcunda zaten var (iki kez sayılırsa net durum ve zekât yanlış çıkar). Kart
    Excel'inden üretilmiş ekstre (borcu kurgu) sayılmaz; include_excel: kart listesi için."""
    latest: dict[str, dict] = {}
    for st in statements if statements is not None else list_statements():
        if not include_excel and st.get("source") == "excel":
            continue
        if st["period_end"] <= d and (st["card_no"] not in latest or st["period_end"] > latest[st["card_no"]]["period_end"]):
            latest[st["card_no"]] = st
    return latest


def card_debt_at(d: str, statements: list[dict] | None = None) -> float:
    """O gün kartlara borç: her kartın o tarihe kadar kesilmiş EN SON ekstresi, o gün ödenmemiş kısmı (kısmi ödeme
    düşülür). Eski ekstreler sayılmaz: ödenmeyen kısımları zaten yeni ekstrenin toplamında."""
    return money.money(sum(statement_remaining(st, d) for st in latest_card_statements(d, statements).values()))


def card_payments_without_statement() -> list[dict]:
    """Bankadan kart ödemesi yapılmış ama o döneme ait ekstre yüklenmemiş: harcamalar hiç sayılmamış demektir."""
    with connect() as c:
        pays = rows(c.execute("SELECT * FROM card_payments ORDER BY pay_date"))
        sts = rows(c.execute("SELECT card_no, bank, period_end, due_date, total_debt FROM statements WHERE due_date IS NOT NULL"))
    first: dict[str, str] = {}  # kartın yüklenen ilk ekstresi: öncesi bankanın arşivinden eski olabilir
    for s in sts:
        k = s["card_no"][-4:]
        first[k] = min(first.get(k, s["period_end"]), s["period_end"])
    out = []
    for p in pays:
        covered = False
        for s in sts:
            same_card = s["card_no"][-4:] == p["card_last4"] if p["card_last4"] else abs(s["total_debt"] - p["amount"]) <= 1
            if same_card and s["period_end"] <= p["pay_date"] <= _shift_days(s["due_date"], 20):
                covered = True
                break
        if not covered:
            # ilk ekstreden önceki ödeme: bankalar çoğunlukla son 12 ayı verir, o ekstreler yüklenemeyebilir
            out.append({**p, "before_first": bool(p["card_last4"] and p["card_last4"] in first
                                                 and p["pay_date"] < first[p["card_last4"]])})
    from app import book

    return book.filter_card_payments(out)


def _shift_days(d: str, n: int) -> str:
    from datetime import date as _date, timedelta

    return (_date.fromisoformat(d) + timedelta(days=n)).isoformat()


# ---------------------------------------------------------------- borç / alacak

DEBT_FIELDS = ("person", "direction", "asset", "amount", "debt_date", "due_date", "note", "account_id",
               "plan_installment", "plan_count", "plan_start", "plan_day", "creditor_type", "plan_interest",
               "pay_terms", "due_strict", "payoff_amount", "payoff_date", "plan_rate")


def list_debts(open_only: bool = False, today=None) -> list[dict]:
    """today: sıradaki taksit / bu ay ödenecek hangi güne göre (geçmiş tarihli hesapta o gün; verilmezse bugün)."""
    with connect() as c:
        out = rows(c.execute("SELECT * FROM debts" + (" WHERE settled_at IS NULL" if open_only else "")
                             + " ORDER BY settled_at IS NOT NULL, COALESCE(due_date, debt_date), id"))
    pays = debt_payments() if out else []
    from app import debt_schedule

    today = today or date.today()
    for d in out:
        d["remaining"] = 0.0 if d["written_off_at"] else round(d["amount"] - d["paid_amount"], 4)
        d["payments"] = [p for p in pays if p["debt_id"] == d["id"]]
        # ödeme planı olan borç: sıradaki taksit, bu ay ödenecek (istemci kendisi hesaplamasın). İlk taksit ayından önce
        # ödenen plana girmez (plan sonradan eklendiyse taksitler kalan üzerinden)
        if debt_schedule.is_scheduled(d):
            d["plan_paid_before"] = debt_schedule.paid_before(d["payments"], d["plan_start"])
            d["schedule"] = debt_schedule.info(d, today)
        else:
            d["schedule"] = None
        # kaydın koşulları (yetenek debt_terms; alacakta debt_terms_receivable): kayıtlı sütunlar (pay_terms, due_strict;
        # boş olabilir) + geçerli değerler (terms, strict) ve etiketler (alacakta "Parça parça", "Kurum / firma")
        d["due_strict"] = None if d.get("due_strict") is None else bool(d["due_strict"])
        d["terms"] = debt_schedule.terms_of(d)
        d["terms_label"] = debt_schedule.terms_labels(d["direction"])[d["terms"]]
        d["strict"] = debt_schedule.strict_of(d)
        d["creditor_label"] = debt_schedule.CREDITORS.get(d.get("creditor_type") or "") if d.get("creditor_type") \
            else None
    return out


def create_debt(data: dict) -> int:
    data = {k: data.get(k) for k in DEBT_FIELDS}
    data["person"] = _known_counterparty(data["person"].strip())
    data["asset"] = (data.get("asset") or "TRY").strip()
    with connect() as c:
        did = c.execute(f"INSERT INTO debts ({', '.join(data)}) VALUES ({', '.join('?' * len(data))})",
                        tuple(data.values())).lastrowid
    _link_existing_given(did)
    return did


def update_debt(debt_id: int, data: dict) -> bool:
    data = {k: v for k, v in data.items() if k in DEBT_FIELDS}
    if "person" in data and data["person"]:
        data["person"] = _known_counterparty(data["person"].strip())
    if not data:
        return False
    with connect() as c:
        return c.execute(f"UPDATE debts SET {', '.join(f'{k} = ?' for k in data)} WHERE id = ?",
                         (*data.values(), debt_id)).rowcount > 0


def delete_debt(debt_id: int) -> bool:
    with connect() as c:  # bağlı hareketler yeniden normal gelir/gider olur
        c.execute("UPDATE entries SET debt_id = NULL WHERE debt_id = ?", (debt_id,))
        # borca bağlı kumbara silinmez: bağ kopar, ad kalır ("Borç silindi" önerisi); kumbaradan yapılan ödemenin
        # çekim hareketi geçmişte kalır (para kumbaradan çıktı)
        c.execute("UPDATE jars SET debt_id = NULL WHERE debt_id = ?", (debt_id,))
        c.execute("UPDATE jar_moves SET debt_payment_id = NULL WHERE debt_payment_id IN "
                  "(SELECT id FROM debt_payments WHERE debt_id = ?)", (debt_id,))
        c.execute("DELETE FROM splits WHERE debt_id = ?", (debt_id,))  # ortak harcama payı: ana harcamaya geri döner
        c.execute("DELETE FROM debt_payments WHERE debt_id = ?", (debt_id,))
        return c.execute("DELETE FROM debts WHERE id = ?", (debt_id,)).rowcount > 0


class OverpayError(ValueError):
    """Ödeme kalan borçtan fazla (ya da kayıt kapanmış): kullanıcıya gösterilecek Türkçe neden."""


class DebtClosedError(OverpayError):
    """Kayıt zaten kapanmış (tamamı ödenmiş ya da vazgeçilmiş). Çoğunlukla istemcinin listesi bayat: ödeme az önce yazıldı,
    liste tazelenmeden aynı satıra yeniden basıldı (16.11 canlı: aynı gövde, yeni anahtar, 0,6 sn sonra)."""


def pay_debt(debt_id: int, amount: float | None, on: str, entry_id: int | None = None, account_id: int | None = None,
             client_key: str | None = None, note: str | None = None, in_anchor: bool | None = None) -> int:
    """Ödeme/tahsilat işle: kalanın tamamıysa kapanır, azsa kısmi. amount None → kalanın tamamı.
    entry_id verilirse o hareket (havale/elle kayıt) borç hareketi olur: gelir/gider sayılmaz.
    Kalandan fazla ödeme reddedilir (OverpayError): önce borç "kapandı" görünürken fazlası da akışa/bakiyeye giriyordu.
    client_key: istemcinin işlem kimliği; bu borçta aynı kimlikle ödeme varsa yenisi yazılmaz, o ödemenin id'si döner.
    note: ödemenin notu; in_anchor: hesaplı ödemede çapa günü cevabı (debt_after_anchor), None: eski kural."""
    with connect() as c:
        d = c.execute("SELECT * FROM debts WHERE id = ?", (debt_id,)).fetchone()
        if not d:
            raise KeyError(debt_id)
        if client_key:
            dup = c.execute("SELECT id FROM debt_payments WHERE debt_id = ? AND client_key = ?", (debt_id, client_key)).fetchone()
            if dup:
                return dup["id"]
        paid = c.execute("SELECT COALESCE(SUM(amount), 0) FROM debt_payments WHERE debt_id = ?", (debt_id,)).fetchone()[0]
        left = d["amount"] - paid
        try_ = d["asset"] == "TRY"
        unit = "TL" if try_ else d["asset"]
        if d["written_off_at"] or (money.le(left, 0) if try_ else left <= 1e-9):
            raise DebtClosedError("Bu kayıt zaten kapanmış; ödemesi daha önce yazılmış. Liste yenilendi.")
        amt = amount if amount is not None else left
        if amount is None:
            # ödeme planı olan borçta "tamamı" sıradaki taksittir (geçmişte eksik kalan dahil), bütün borç değil: eski
            # istemciler de Ödemeler'deki taksit satırında tutarı boş gönderir
            from app import debt_schedule

            row = {**dict(d), "paid_amount": paid}
            if debt_schedule.is_scheduled(row):
                row["plan_paid_before"] = debt_schedule.paid_before(
                    rows(c.execute("SELECT amount, paid_at FROM debt_payments WHERE debt_id = ?", (debt_id,))),
                    row["plan_start"])
                sch = debt_schedule.info(row, date.fromisoformat(on[:10]))
                if sch["next"]:
                    amt = min(left, max(sch["next"]["left"], sch["due_now"]))
        if try_:  # altın/döviz borcunda tutar miktardır (gram, adet): yuvarlanmaz
            amt = money.money(amt)
        if (money.gt(amt, left) if try_ else amt > left + 1e-9):
            fmt = lambda x: f"{x:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")  # noqa: E731
            raise OverpayError(f"Kalan {fmt(left)} {unit}; {fmt(amt)} {unit} ödeme yazılamaz. Fazlası ayrı bir "
                               f"{'alacak' if d['direction'] == 'borc' else 'borç'} kaydı olarak girilebilir.")
        ia = None if in_anchor is None or account_id is None else int(bool(in_anchor))
        pid = c.execute("INSERT INTO debt_payments (debt_id, amount, paid_at, entry_id, account_id, client_key, note, in_anchor) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (debt_id, amt, on, entry_id, account_id, client_key, (note or "").strip() or None, ia)).lastrowid
        if entry_id:
            c.execute("UPDATE entries SET debt_id = ?, category = 'Borç / Alacak' WHERE id = ?", (debt_id, entry_id))
        _recalc_debt(c, debt_id)
        return pid


def _recalc_debt(c, debt_id: int) -> None:
    d = c.execute("SELECT * FROM debts WHERE id = ?", (debt_id,)).fetchone()
    paid, last = c.execute("SELECT COALESCE(SUM(amount), 0), MAX(paid_at) FROM debt_payments WHERE debt_id = ?",
                           (debt_id,)).fetchone()
    settled = d["written_off_at"] or (last if money.ge(paid, d["amount"]) else None)
    c.execute("UPDATE debts SET paid_amount = ?, settled_at = ? WHERE id = ?", (min(paid, d["amount"]), settled, debt_id))


def close_debt_early(debt_id: int) -> None:
    """Ödeme planlı borç erken kapatıldı: borç tutarı ödenen toplama iner (bankanın almadığı kalan faiz düşer), borç
    kapanır. Kapatma ödemesi geri alınırsa borç o tutar kadar açık kalır."""
    with connect() as c:
        paid = c.execute("SELECT COALESCE(SUM(amount), 0) FROM debt_payments WHERE debt_id = ?", (debt_id,)).fetchone()[0]
        c.execute("UPDATE debts SET amount = ? WHERE id = ? AND amount > ?", (money.money(paid), debt_id, paid))
        _recalc_debt(c, debt_id)


def unpay_debt(debt_id: int) -> None:
    """Ödemeleri ve vazgeçmeyi geri al; bağlı hareketler yeniden normal gelir/gider olur."""
    with connect() as c:
        c.execute("UPDATE entries SET debt_id = NULL WHERE id IN (SELECT entry_id FROM debt_payments WHERE debt_id = ?)",
                  (debt_id,))
        jars: list[int] = []
        for (pid,) in c.execute("SELECT id FROM debt_payments WHERE debt_id = ?", (debt_id,)).fetchall():
            jars += _undo_jar_payment(c, pid)  # kumbaradan yapılan ödeme: çekim hareketi de geri gelir
        c.execute("DELETE FROM debt_payments WHERE debt_id = ?", (debt_id,))
        c.execute("UPDATE debts SET written_off_at = NULL WHERE id = ?", (debt_id,))
        _recalc_debt(c, debt_id)
        _sync_debt_jar_goal(c, jars, debt_id)


def delete_debt_payment(payment_id: int) -> int | None:
    """Tek bir ödemeyi/tahsilatı geri al (Geri al): yalnız o ödeme silinir; bağlı hareket yeniden normal gelir/gider
    olur (aynı borcun başka ödemesi onu kullanmıyorsa), hesaba bağlı ödemenin bakiyeye etkisi kalkar, borç kapanmışsa
    yeniden açılır. Ödeme yoksa None (idempotent: ikinci çağrı da hatasız). Dönüş: borcun id'si."""
    with connect() as c:
        p = c.execute("SELECT * FROM debt_payments WHERE id = ?", (payment_id,)).fetchone()
        if not p:
            return None
        c.execute("DELETE FROM debt_payments WHERE id = ?", (payment_id,))
        jars = _undo_jar_payment(c, payment_id)
        if p["entry_id"] and not c.execute("SELECT 1 FROM debt_payments WHERE debt_id = ? AND entry_id = ?",
                                           (p["debt_id"], p["entry_id"])).fetchone():
            c.execute("UPDATE entries SET debt_id = NULL WHERE id = ? AND debt_id = ?", (p["entry_id"], p["debt_id"]))
        _recalc_debt(c, p["debt_id"])
        _sync_debt_jar_goal(c, jars, p["debt_id"])
        return p["debt_id"]


def write_off_debt(debt_id: int, on: str) -> None:
    """Vazgeçtim: kalan alacak o gün gider, kalan borç (karşı taraf sildi) o gün gelir olur."""
    with connect() as c:
        if not c.execute("UPDATE debts SET written_off_at = ? WHERE id = ?", (on, debt_id)).rowcount:
            raise KeyError(debt_id)
        _recalc_debt(c, debt_id)


# ---------------------------------------------------------------- borca bağlı kumbara (yetenek debt_jar)
# Borç planındaki birikim (tek seferde ödenecek borç ya da faizli kredinin erken kapatılması) bir kumbarada tutulur:
# jars.debt_id. Bir borca en çok bir açık kumbara. Plan bu kumbaranın GERÇEK bakiyesini birikim sayar (app/debt_plan.py).
# "Kumbaradan öde": borç ödemesi + kumbaradan çekim (jar_moves.debt_payment_id); ödeme geri alınınca çekim de silinir,
# kumbarayı bu ödeme kapattıysa yeniden açılır. Borç silinirse kumbara kalır (bağ kopar, ad kalır).

class DebtJarExists(ValueError):
    """Bu borcun zaten açık bir kumbarası var."""


def debt_jar_rows(open_only: bool = True) -> list[dict]:
    """Borca bağlı TL kumbaraları (hareketler ve bakiye ile; list_jars satırı)."""
    return [j for j in list_jars(include_closed=not open_only)
            if j.get("debt_id") and (j.get("unit") or "TRY") == "TRY"]


def create_debt_jar(debt_id: int, name: str, goal: float | None, deadline: str | None, monthly: float | None,
                    account_id: int | None = None) -> int:
    """Borca bağlı kumbara aç (otomatik ayırma yok: ayırma plandaki "Kumbaraya ayır"la, tek dokunuşla)."""
    with connect() as c:
        d = c.execute("SELECT person, direction, settled_at, written_off_at FROM debts WHERE id = ?", (debt_id,)).fetchone()
        if not d:
            raise LookupError("Borç bulunamadı")
        if d["direction"] != "borc" or d["settled_at"] or d["written_off_at"]:
            raise ValueError("Bu borç kapanmış; kumbara açılamaz")
        if c.execute("SELECT 1 FROM jars WHERE debt_id = ? AND closed_at IS NULL", (debt_id,)).fetchone():
            raise DebtJarExists("Bu borcun zaten bir kumbarası var")
        return c.execute("INSERT INTO jars (name, goal, deadline, account_id, monthly, unit, debt_id, debt_title) "
                         "VALUES (?, ?, ?, ?, ?, 'TRY', ?, ?)",
                         (name.strip()[:60], goal, deadline, account_id, monthly, debt_id, d["person"])).lastrowid


def unlink_jar_debt(jid: int) -> bool:
    """"Başka hedefe çevir": kumbaranın borçla bağı kalkar (plan eski davranışa döner); bakiye ve hareketler kalır."""
    with connect() as c:
        return c.execute("UPDATE jars SET debt_id = NULL, debt_title = NULL WHERE id = ?", (jid,)).rowcount > 0


def reopen_conflict(jid: int) -> bool:
    """Kapalı borç kumbarası yeniden açılırsa aynı borcun iki açık kumbarası olur mu?"""
    with connect() as c:
        j = c.execute("SELECT debt_id FROM jars WHERE id = ?", (jid,)).fetchone()
        return bool(j and j["debt_id"] and c.execute(
            "SELECT 1 FROM jars WHERE debt_id = ? AND closed_at IS NULL AND id <> ?", (j["debt_id"], jid)).fetchone())


def _undo_jar_payment(c, payment_id: int) -> list[int]:
    """Kumbaradan yapılan borç ödemesi geri alındı: çekim hareketi silinir, kumbarayı bu ödeme kapattıysa açılır.
    Dönüş: etkilenen kumbaralar."""
    jids = [r["jar_id"] for r in c.execute("SELECT jar_id FROM jar_moves WHERE debt_payment_id = ?", (payment_id,))]
    c.execute("DELETE FROM jar_moves WHERE debt_payment_id = ?", (payment_id,))
    for r in c.execute("SELECT id FROM jars WHERE closed_payment_id = ?", (payment_id,)).fetchall():
        c.execute("UPDATE jars SET closed_at = NULL, closed_payment_id = NULL WHERE id = ?", (r["id"],))
        jids.append(r["id"])
    return list(dict.fromkeys(jids))


def _sync_debt_jar_goal(c, jids: list[int], debt_id: int) -> None:
    """Kısmi ödeme geri alınınca kumbaranın hedefi yeniden borcun kalanı (yalnız ödeme planı olmayan, açık TL borçta)."""
    if not jids:
        return
    d = c.execute("SELECT amount, paid_amount, plan_installment, settled_at FROM debts WHERE id = ?", (debt_id,)).fetchone()
    if not d or d["plan_installment"] or d["settled_at"]:
        return
    left = money.money(d["amount"] - (d["paid_amount"] or 0))
    if left > 0:
        c.execute(f"UPDATE jars SET goal = ? WHERE debt_id = ? AND id IN ({', '.join('?' * len(jids))})",
                  (left, debt_id, *jids))


def pay_debt_from_jar(jid: int, amount: float | None, on: str, account_id: int | None = None,
                      account_given: bool = False) -> dict:
    """"Kumbaradan öde": bağlı borca ödeme + kumbaradan çekim. Ödeme planlı borçta (faizli kredi) erken kapatmadır:
    tutar bankaya ödenen kapatma tutarı (zorunlu), borç bu ödemeyle kapanır (close_debt_early). Diğer borçta tutar boşsa
    kumbaradaki kadar (en çok kalan borç): azsa kısmi ödeme (kumbara boşalır, açık kalır, hedefi kalan borç olur).
    Kumbarada artan kalırsa kumbara açık kalır (ne yapılacağı sorulur); boşalınca kapanır.
    Hesap: verilmezse kumbaranın hesabı (para oradan çıkar; harcanabilir tutar tutarlı kalır).
    Dönüş: {payment_id, move_id, paid, from_jar, leftover, jar_closed, debt_closed, debt_left, close_early}."""
    with connect() as c:
        j = c.execute("SELECT * FROM jars WHERE id = ?", (jid,)).fetchone()
        if not j:
            raise LookupError("Kumbara yok")
        if j["closed_at"]:
            raise ValueError("Kumbara kapalı; önce yeniden aç")
        if (j["unit"] or "TRY") != "TRY":
            raise ValueError("Bu bir altın/döviz kumbarası; borç ödemesi TL kumbarasından yapılır")
        if not j["debt_id"]:
            raise ValueError("Bu kumbara bir borca bağlı değil")
        d = c.execute("SELECT * FROM debts WHERE id = ?", (j["debt_id"],)).fetchone()
        if not d:
            raise LookupError("Borç bulunamadı")
        if d["settled_at"] or d["written_off_at"] or d["direction"] != "borc":
            raise ValueError("Bu borç kapanmış")
        if (d["asset"] or "TRY") != "TRY":
            raise ValueError("Kumbaradan yalnız TL borç ödenir")
        bal = money.money(c.execute("SELECT COALESCE(SUM(amount), 0) FROM jar_moves WHERE jar_id = ?", (jid,)).fetchone()[0])
        paid = c.execute("SELECT COALESCE(SUM(amount), 0) FROM debt_payments WHERE debt_id = ?", (d["id"],)).fetchone()[0]
    if bal <= 0:
        raise ValueError("Kumbarada para yok")
    early = bool(d["plan_installment"])
    left = money.money(d["amount"] - paid)
    if early:
        if amount is None:
            raise ValueError("Kapatırken bankaya ödediğin tutarı yaz")
        pay = money.money(amount)
    else:
        pay = money.money(amount if amount is not None else min(bal, left))
    take = money.money(min(bal, pay))
    acc = account_id if account_given else j["account_id"]
    pid = pay_debt(d["id"], pay, on, account_id=acc)
    try:
        if early:
            close_debt_early(d["id"])
        with connect() as c:
            u = current_user()
            mid = c.execute("INSERT INTO jar_moves (jar_id, move_date, amount, note, created_by, debt_payment_id) "
                            "VALUES (?, ?, ?, ?, ?, ?)", (jid, on, -take, "Borç ödemesi", u.get("id") if u else None,
                                                          pid)).lastrowid
            leftover = money.money(bal - take)
            r = c.execute("SELECT amount, paid_amount, settled_at FROM debts WHERE id = ?", (d["id"],)).fetchone()
            debt_left = money.money(max(0.0, r["amount"] - (r["paid_amount"] or 0)))
            closed = False
            if not r["settled_at"] and debt_left > 0:
                # kısmi: kumbara boşalır ama açık kalır (kalan için ayırmaya devam), hedefi kalan borç
                c.execute("UPDATE jars SET goal = ? WHERE id = ?", (debt_left, jid))
            elif money.is_zero(leftover):
                closed = True
                c.execute("UPDATE jars SET closed_at = ?, closed_payment_id = ? WHERE id = ?", (on, pid, jid))
    except Exception:
        delete_debt_payment(pid)
        raise
    return {"payment_id": pid, "move_id": mid, "paid": pay, "from_jar": take, "leftover": leftover,
            "jar_closed": closed, "debt_closed": bool(r["settled_at"]), "debt_left": debt_left, "close_early": early}


def debt_payments(debt_id: int | None = None) -> list[dict]:
    with connect() as c:
        out = rows(c.execute("SELECT * FROM debt_payments" + (" WHERE debt_id = ?" if debt_id else "") + " ORDER BY paid_at",
                             (debt_id,) if debt_id else ()))
    for p in out:
        p.pop("client_key", None)  # iç kimlik (kullanıcı id + istemci anahtarı): yanıtta yok
    return out


def _entry_is_debt_linked(entry_id: int | None) -> bool:
    if not entry_id:
        return False
    with connect() as c:
        r = c.execute("SELECT debt_id FROM entries WHERE id = ?", (entry_id,)).fetchone()
        return bool(r and r["debt_id"])


DEBT_WORDS = r"\bBORC|\bBORCU|\bBORCUM|\bTAKSIT|\bGERI\s?ODEME|\bGERI\b|\bODUNC|\bALACAK"


def link_debt_movement(person: str | None, kind: str, amount: float, on: str, entry_id: int | None) -> tuple[str, dict] | None:
    """Kişiye/kişiden TL hareketi açık bir borç kaydına ait mi?
    1) Borcun VERİLİŞİ: aynı tutar, borç tarihine ±3 gün (alacak → giden para, borç → gelen para)
    2) ÖDEME/TAHSİLAT: kalan tutar birebir (borcum → giden para, alacağım → gelen para)
    3) KISMİ: yalnız açıkça borç hareketiyse (kayıt "Borç / Alacak" kategorisinde, banka metninde borç/taksit/geri
       ödeme geçiyor ya da borç bölünmüş harcamanın payı) ve kişinin TEK açık kaydı varsa. Aksi hâlde o kişiyle olan her küçük havale borca yazılıyordu;
       şimdi Yapılacaklar'da sorulur (reminders "borc:<kayıt>:<borç>").
    Bağlanan hareket gelir/gider sayılmaz. Döner: ("verildi" | "odeme", borç) ya da None."""
    from datetime import date as _date

    if not person or _entry_is_debt_linked(entry_id):
        return None
    key = _name_key(person)
    d_on = _date.fromisoformat(on)
    debts_ = [d for d in list_debts() if d["asset"] == "TRY" and _name_key(d["person"]) == key]
    given_dir = "alacak" if kind == "gider" else "borc"
    for d in debts_:
        if (d["direction"] == given_dir and not d["given_entry_id"] and not d.get("split_id") and money.eq(d["amount"], amount)
                and abs((_date.fromisoformat(d["debt_date"]) - d_on).days) <= 3):
            with connect() as c:
                c.execute("UPDATE debts SET given_entry_id = ? WHERE id = ?", (entry_id, d["id"]))
                if entry_id:
                    c.execute("UPDATE entries SET debt_id = ?, category = 'Borç / Alacak' WHERE id = ?", (d["id"], entry_id))
            return "verildi", d
    pay_dir = "borc" if kind == "gider" else "alacak"
    open_ = [d for d in debts_ if d["direction"] == pay_dir and not d["settled_at"] and d["debt_date"] <= on]
    for d in open_:
        if money.eq(d["remaining"], amount):
            try:
                pay_debt(d["id"], amount, on, entry_id)
            except OverpayError:
                continue
            return "odeme", d
    # kısmi: kişinin TEK açık kaydı varsa, tutar kalandan azsa ve hareket açıkça borç hareketiyse (300'ün 250'si)
    if len(open_) == 1 and money.lt(amount, open_[0]["remaining"]) and (open_[0].get("split_id") or _says_debt(entry_id)):
        # (bölünmüş harcamanın payı: kişinin borcu belli, ondan gelen havale tahsilattır)
        try:
            pay_debt(open_[0]["id"], amount, on, entry_id)
        except OverpayError:
            return None
        return "odeme", open_[0]
    return None


def _says_debt(entry_id: int | None) -> bool:
    """Kayıt açıkça borç hareketi mi: kategorisi "Borç / Alacak" ya da açıklamasında/banka metninde borç sözcüğü."""
    import re as _re

    from app.textnorm import normalize

    if not entry_id:
        return False
    with connect() as c:
        e = c.execute("SELECT category, description, note FROM entries WHERE id = ?", (entry_id,)).fetchone()
    if not e:
        return False
    return e["category"] == "Borç / Alacak" or bool(_re.search(DEBT_WORDS, normalize(f"{e['description']} {e['note'] or ''}")))


def debt_questions() -> list[dict]:
    """Kısmi ödeme olabilecek ama otomatik bağlanmamış hareketler: kişinin tek açık TL borcu/alacağı, yönü uyuyor,
    tutar kalandan az, borç tarihinden sonra (en fazla 180 gün). Yapılacaklar'da "Bu havale borçtan mı?" diye sorulur."""
    from datetime import date as _date

    out = []
    debts_ = [d for d in list_debts(open_only=True) if d["asset"] == "TRY" and not d["settled_at"]]
    by_person: dict[str, list] = {}
    for d in debts_:
        by_person.setdefault(_name_key(d["person"]), []).append(d)
    if not by_person:
        return out
    with connect() as c:
        ents = rows(c.execute("SELECT * FROM entries WHERE debt_id IS NULL AND counterparty IS NOT NULL AND skipped = 0 "
                              "AND id NOT IN (SELECT entry_id FROM debt_payments WHERE entry_id IS NOT NULL)"))
    for e in ents:
        ds = by_person.get(_name_key(e["counterparty"]))
        if not ds:
            continue
        pay_dir = "borc" if e["kind"] == "gider" else "alacak"
        same = [d for d in ds if d["direction"] == pay_dir]
        if len(same) != 1:
            continue
        d = same[0]
        days = (_date.fromisoformat(e["entry_date"]) - _date.fromisoformat(d["debt_date"])).days
        if (0 <= days <= 180 and money.lt(e["amount"], d["remaining"]) and e["id"] != d.get("given_entry_id")
                and not d.get("split_id")):
            out.append({"entry": e, "debt": d})
    return out


def _link_existing_given(debt_id: int) -> None:
    """Borç sonradan yazıldıysa: o gün civarı o kişiye/kişiden aynı tutarlı hareket zaten varsa verilişe bağla."""
    from datetime import date as _date, timedelta

    with connect() as c:
        d = c.execute("SELECT * FROM debts WHERE id = ?", (debt_id,)).fetchone()
        if d["asset"] != "TRY" or d["given_entry_id"] or d["split_id"]:
            return
        kind = "gider" if d["direction"] == "alacak" else "gelir"
        day = _date.fromisoformat(d["debt_date"])
        key = _name_key(d["person"])
        for e in c.execute("""SELECT id, counterparty FROM entries WHERE debt_id IS NULL AND kind = ? AND ROUND(amount * 100) = ?
                              AND entry_date BETWEEN ? AND ? AND counterparty IS NOT NULL""",
                           (kind, money.kurus(d["amount"]), (day - timedelta(days=3)).isoformat(), (day + timedelta(days=3)).isoformat())):
            if _name_key(e["counterparty"]) == key:
                c.execute("UPDATE debts SET given_entry_id = ? WHERE id = ?", (e["id"], debt_id))
                c.execute("UPDATE entries SET debt_id = ?, category = 'Borç / Alacak' WHERE id = ?", (debt_id, e["id"]))
                return


def debt_rows(month: str | None = None) -> list[dict]:
    """TL borçların kayıtlı hareketi olmayan adımları (nakit verildi/alındı, elle "Ödedim") ve vazgeçmeler:
    finans listesine sentetik satır olarak girer."""
    out = []
    pays = debt_payments()
    for d in list_debts():
        if d["asset"] != "TRY":
            continue
        out_flow = -1 if d["direction"] == "alacak" else 1  # alacak: para benden çıktı
        if not d["given_entry_id"] and not d.get("split_id"):  # harcamanın payıysa veriliş o harcamanın alt kalemi
            out.append({"uid": f"d{d['id']}g", "debt_id": d["id"], "date": d["debt_date"], "flow": out_flow,
                        "amount": d["amount"], "person": d["person"], "account_id": d.get("account_id"),
                        "in_anchor": d.get("in_anchor"), "opening": True,
                        "step": "verildi" if d["direction"] == "alacak" else "alindi"})
        for p in pays:
            if p["debt_id"] == d["id"] and not p["entry_id"]:
                out.append({"uid": f"d{d['id']}p{p['id']}", "debt_id": d["id"], "date": p["paid_at"], "flow": -out_flow,
                            "amount": p["amount"], "person": d["person"], "account_id": p.get("account_id"),
                            "in_anchor": p.get("in_anchor"), "step": "tahsil" if d["direction"] == "alacak" else "odendi"})
        if d["written_off_at"]:
            left = round(d["amount"] - sum(p["amount"] for p in pays if p["debt_id"] == d["id"]), 2)
            if money.gt(left, 0):
                out.append({"uid": f"d{d['id']}w", "debt_id": d["id"], "date": d["written_off_at"], "flow": 0,
                            "amount": left, "person": d["person"], "step": "vazgecildi", "direction": d["direction"]})
    for r in out:
        r["month"] = period_of(r["date"])
    return [r for r in out if not month or r["month"] == month]


def _name_key(name: str) -> str:
    import re as _re

    from app.textnorm import normalize

    return _re.sub(r"[^A-Z]", "", normalize(name))


# ---------------------------------------------------------------- e-posta otomasyonu

def _who_hint(r: dict, owners: list[str] | None) -> str | None:
    """Bildirim mailinde model karşı tarafı ayrıca verir; kendisi değilse kullan."""
    import re as _re

    from app.bank_import import _pretty, _squash

    w = (r.get("who") or "").strip()
    if not w or len(w) < 3:
        return None
    own = {_squash(o) for o in owners or [] if o}
    if _squash(w) in own:
        return None
    return _pretty(_re.sub(r"\s+", " ", w.upper()), w) if w.isupper() else w


def _already_imported(r: dict, people: set[str], owners: list[str] | None) -> bool:
    """Bildirimden gelen hareket, dökümden (PDF) zaten içe aktarılmış mı? (bildirim geç işlendiyse çift olmasın)"""
    from datetime import date as _date

    from app.bank_import import counterparty

    amt, d = abs(r["amount"]), r["date"]
    window = ("date(?, '-3 days')", "date(?, '+3 days')")
    with connect() as c:
        if r["type"] == "virman":
            return c.execute(f"SELECT 1 FROM own_transfers WHERE ROUND(ABS(amount) * 100) = ? AND transfer_date "
                             f"BETWEEN {window[0]} AND {window[1]}", (money.kurus(amt), d, d)).fetchone() is not None
        if r["type"] == "kart_odemesi":
            return c.execute(f"SELECT 1 FROM card_payments WHERE ROUND(amount * 100) = ? AND pay_date "
                             f"BETWEEN {window[0]} AND {window[1]}", (money.kurus(amt), d, d)).fetchone() is not None
        kind = "gelir" if r["amount"] > 0 else "gider"
        cands = [dict(x) for x in c.execute(
            f"""SELECT id, entry_date, description, note, counterparty FROM entries WHERE import_hash IS NOT NULL
                AND import_hash NOT LIKE 'mail:%' AND wallet_id IS NULL AND kind = ? AND ROUND(amount * 100) = ?
                AND entry_date BETWEEN {window[0]} AND {window[1]}""", (kind, money.kurus(amt), d, d))]
    if not cands:
        return False
    who = counterparty(r["description"], r["amount"], owners) or _who_hint(r, owners)
    return _pick_manual(cands, who, people, _date.fromisoformat(d)) is not None


def mail_seen(message_id: str) -> bool:
    with connect() as c:
        return c.execute("SELECT 1 FROM mail_log WHERE message_id = ?", (message_id,)).fetchone() is not None


def log_mail(r: dict) -> None:
    with connect() as c:
        c.execute("INSERT OR REPLACE INTO mail_log (message_id, received_at, sender, subject, kind, status, detail) "
                  "VALUES (?, ?, ?, ?, ?, ?, ?)", (r["message_id"], r.get("received_at"), r.get("sender"),
                                                  r.get("subject"), r.get("kind"), r.get("status"), r.get("detail")))


def mail_count_today() -> int:
    with connect() as c:
        return c.execute("SELECT COUNT(*) FROM mail_log WHERE processed_at >= date('now')").fetchone()[0]


def trim_mail_log(keep: int) -> None:
    with connect() as c:
        c.execute("DELETE FROM mail_log WHERE message_id NOT IN "
                  "(SELECT message_id FROM mail_log ORDER BY processed_at DESC LIMIT ?)", (keep,))


def mail_log(limit: int = 50) -> list[dict]:
    with connect() as c:
        return rows(c.execute("SELECT * FROM mail_log ORDER BY processed_at DESC, received_at DESC LIMIT ?", (limit,)))


def card_holders() -> list[str]:
    """Kart ekstrelerindeki kart sahipleri (kendi hesapları arası virmanı tanımak için). Defter değişmedikçe bir kez
    okunur: owner_party_transfer her satır için çağırıyordu (Özet açılışında yüzlerce bağlantı + tablo taraması).
    Süzme yok (üye de sahip de aynı adları görür); çağırana kopya döner."""
    def load():
        with connect() as c:
            return [r[0] for r in c.execute("SELECT DISTINCT card_holder FROM transactions WHERE card_holder <> ''")]

    return list(_cached("card_holders", load))


def owner_names() -> list[str]:
    import json

    return json.loads(get_setting("bank_owner_names") or "[]")


def remember_owner_name(name: str) -> None:
    import json

    names = owner_names()
    if name and name not in names:
        set_setting("bank_owner_names", json.dumps([*names, name], ensure_ascii=False))


def create_card_notice(on: str, amount: float, merchant: str, import_hash: str) -> bool:
    """Kart harcama bildirimi → "ekstre bekleniyor" kaydı; ekstre gelince karttaki işlemle eşleşir."""
    from app.categorize import categorize

    with connect() as c:
        if c.execute("SELECT 1 FROM entries WHERE import_hash = ?", (import_hash,)).fetchone():
            return False
        rules = load_rules(c)
    create_entry({"entry_date": on, "description": merchant[:120], "amount": amount, "kind": "gider",
                  "category": categorize(merchant, "harcama", rules), "payment": "kredi_karti",
                  "note": "Kart bildirimi (e-posta)", "import_hash": import_hash})
    auto_link()
    return True


# ---------------------------------------------------------------- alt kalemler (bölme) ve kalem kuralları

def list_item_rules() -> list[dict]:
    with connect() as c:
        return rows(c.execute("SELECT * FROM item_rules ORDER BY category, id"))


def save_item_rule(keywords: str, category: str, rule_id: int | None = None) -> int:
    kws = ", ".join(k.strip() for k in keywords.split(",") if k.strip())
    if not kws or not category.strip():
        raise ValueError("Kelime ve kategori gerekli")
    with connect() as c:
        if rule_id:
            c.execute("UPDATE item_rules SET keywords = ?, category = ? WHERE id = ?", (kws, category.strip(), rule_id))
            return rule_id
        return c.execute("INSERT INTO item_rules (keywords, category) VALUES (?, ?)", (kws, category.strip())).lastrowid


def delete_item_rule(rule_id: int) -> bool:
    with connect() as c:
        return c.execute("DELETE FROM item_rules WHERE id = ?", (rule_id,)).rowcount > 0


def match_item_rule(name: str, rules: list[dict] | None = None) -> dict | None:
    """match_item ile aynı kural; eşleşen kural {id, category, keyword} (deneme kutusu için)."""
    import re as _re

    from app.textnorm import normalize

    n = normalize(name)
    for r in rules if rules is not None else list_item_rules():
        for kw in (k.strip() for k in r["keywords"].split(",")):
            k = normalize(kw)
            if k and (_re.search(rf"(?<![A-Z]){_re.escape(k)}(?![A-Z])", n) or (len(k) >= 6 and k in n)):
                return {"id": r["id"], "category": r["category"], "keyword": kw}
    return None


def match_item(name: str, rules: list[dict] | None = None) -> str | None:
    """Fiş satırı hangi kalem kuralına giriyor? Kelime başında eşleşir ('KENT' ✓, 'KENTUCKY' ✗ değil: 'kent' kelime
    sınırıyla aranır; 6+ harfli kelimeler satırın içinde de bulunur, fişteki bitişik yazımlar için)."""
    hit = match_item_rule(name, rules)
    return hit["category"] if hit else None


def splits_map() -> dict[tuple[str, int], list[dict]]:
    """('entry'|'card', id) → alt kalemler. Fişten girilen kayıt ekstredeki kart işlemiyle eşleştiyse
    bölmesi kart işlemine de uygulanır (kart işleminin kendi bölmesi yoksa)."""
    out: dict[tuple[str, int], list[dict]] = {}
    with connect() as c:
        for r in rows(c.execute("SELECT s.*, d.person, d.settled_at AS debt_settled_at, d.amount - d.paid_amount AS debt_remaining "
                                "FROM splits s LEFT JOIN debts d ON d.id = s.debt_id ORDER BY s.id")):
            key = ("entry", r["entry_id"]) if r["entry_id"] else ("card", r["txn_id"])
            out.setdefault(key, []).append(r)
        if any(k[0] == "entry" for k in out):
            for e in c.execute("SELECT id, linked_txn_id FROM entries WHERE linked_txn_id IS NOT NULL"):
                if ("entry", e["id"]) in out and ("card", e["linked_txn_id"]) not in out:
                    out[("card", e["linked_txn_id"])] = out[("entry", e["id"])]
    return out


def _parent_amount(c, target: str, pid: int) -> float:
    if target == "entry":
        r = c.execute("SELECT amount, kind FROM entries WHERE id = ?", (pid,)).fetchone()
        if not r or r["kind"] != "gider":
            raise ValueError("Sadece gider bölünebilir")
    else:
        r = c.execute("SELECT amount, txn_type AS kind FROM transactions WHERE id = ?", (pid,)).fetchone()
        if not r or r["kind"] != "harcama":
            raise ValueError("Sadece harcama bölünebilir")
    return r["amount"]


def fit_splits(target: str, pid: int, total: float) -> bool:
    """Ana tutar alt kalemlerin toplamının altına indiyse (ör. bankadaki gerçek tutar elle girilenden az) alt kalemleri
    orantılı küçült: ana satır eksiye düşmesin (I6). Kişi payı (alacak) da küçülür; tahsil edilmiş paydan aşağı
    inemiyorsa dokunulmaz (False). Bölme yoksa ya da sığıyorsa True."""
    col = "entry_id" if target == "entry" else "txn_id"
    with connect() as c:
        parts = rows(c.execute(f"SELECT s.*, d.person FROM splits s LEFT JOIN debts d ON d.id = s.debt_id "
                               f"WHERE s.{col} = ? ORDER BY s.id", (pid,)))
    used = sum(p["amount"] for p in parts)
    if not parts or money.le(used, total):
        return True
    k = max(0, money.kurus(total))
    shares = [int(money.kurus(p["amount"]) * k // max(1, money.kurus(used))) for p in parts]
    shares[-1] += k - sum(shares)  # kuruş artığı son kaleme
    new = [{"amount": sh / 100, "category": p["category"], "description": p["description"], "person": p.get("person")}
           for p, sh in zip(parts, shares) if sh > 0]
    try:
        set_splits(target, pid, new, origin=parts[0].get("origin") or "manual")
    except ValueError:
        return False
    return True


def fit_overflowing_splits() -> list[tuple[str, int]]:
    """Alt kalem toplamı ana tutarı aşan bütün bölünmüş kayıtlar (ana tutar sonradan düştü: bankadaki gerçek tutarla
    birleşme, kumbara alımının gerçek fiyatı): alt kalemler orantılı küçültülür. Düzeltilenler."""
    with connect() as c:
        over = [("entry", r[0], r[1]) for r in c.execute(
            "SELECT e.id, e.amount FROM entries e JOIN splits s ON s.entry_id = e.id GROUP BY e.id "
            "HAVING ROUND(SUM(s.amount) * 100) > ROUND(e.amount * 100)")]
        over += [("card", r[0], r[1]) for r in c.execute(
            "SELECT t.id, t.amount FROM transactions t JOIN splits s ON s.txn_id = t.id GROUP BY t.id "
            "HAVING ROUND(SUM(s.amount) * 100) > ROUND(t.amount * 100)")]
    return [(t, pid) for t, pid, amt in over if fit_splits(t, pid, amt)]


def set_splits(target: str, pid: int, parts: list[dict], origin: str = "manual") -> list[dict]:
    """Alt kalemleri baştan yaz. Toplam ana tutarı geçemez; eşitse ana kayıt tümüyle bölünmüş olur.
    Kalemde kişi varsa (ortak harcama: "300'ü Ali'nin payı") o kısım gider değil, o kişiye ALACAK olur."""
    col = "entry_id" if target == "entry" else "txn_id"
    parts = [p for p in parts if (p.get("amount") or 0) > 0
             and ((p.get("category") or "").strip() or (p.get("person") or "").strip())]
    for p in parts:
        if (p.get("person") or "").strip():
            p["person"] = _known_counterparty(p["person"].strip())
            p["category"] = "Borç / Alacak"
    with connect() as c:
        total = _parent_amount(c, target, pid)
        if money.gt(sum(p["amount"] for p in parts), total):
            raise ValueError(f"Alt kalemlerin toplamı ({sum(p['amount'] for p in parts):.2f}) harcamayı ({total:.2f}) geçemez")
        pdate = c.execute("SELECT entry_date FROM entries WHERE id = ?" if target == "entry"
                          else "SELECT txn_date FROM transactions WHERE id = ?", (pid,)).fetchone()[0]
        pdesc = c.execute("SELECT description FROM entries WHERE id = ?" if target == "entry"
                          else "SELECT description FROM transactions WHERE id = ?", (pid,)).fetchone()[0]
        old = rows(c.execute(f"SELECT s.*, d.person, d.paid_amount FROM splits s LEFT JOIN debts d ON d.id = s.debt_id "
                             f"WHERE s.{col} = ?", (pid,)))
        old_debts = {_name_key(o["person"]): o for o in old if o["debt_id"]}
        keep: set[int] = set()
        for p in parts:
            if p.get("person"):
                o = old_debts.get(_name_key(p["person"]))
                if o and o["paid_amount"] and money.lt(p["amount"], o["paid_amount"]):
                    raise ValueError(f"{p['person']} payından {money.tl(o['paid_amount'])} tahsil edilmiş; daha az olamaz")
                if o:
                    keep.add(o["debt_id"])
                    p["debt_id"] = o["debt_id"]
                    c.execute("UPDATE debts SET amount = ? WHERE id = ?", (round(p["amount"], 2), o["debt_id"]))
        for o in old:
            if o["debt_id"] and o["debt_id"] not in keep:
                if o["paid_amount"]:
                    raise ValueError(f"{o['person']} payının tahsilatı var; önce Borç / Alacak'tan geri al")
                c.execute("DELETE FROM debts WHERE id = ?", (o["debt_id"],))
        c.execute(f"DELETE FROM splits WHERE {col} = ?", (pid,))
        for p in parts:
            sid = c.execute(f"INSERT INTO splits ({col}, amount, category, description, origin, debt_id) VALUES (?, ?, ?, ?, ?, ?)",
                            (pid, round(p["amount"], 2), p["category"].strip(), (p.get("description") or "").strip()[:80] or None,
                             p.get("origin") or origin, p.get("debt_id"))).lastrowid
            if p.get("person") and not p.get("debt_id"):
                did = c.execute("INSERT INTO debts (person, direction, asset, amount, debt_date, note, split_id) "
                                "VALUES (?, 'alacak', 'TRY', ?, ?, ?, ?)",
                                (p["person"], round(p["amount"], 2), pdate, f"Ortak harcama: {pdesc}"[:120], sid)).lastrowid
                c.execute("UPDATE splits SET debt_id = ? WHERE id = ?", (did, sid))
            elif p.get("debt_id"):
                c.execute("UPDATE debts SET split_id = ? WHERE id = ?", (sid, p["debt_id"]))
        for o in {o["debt_id"] for o in old if o["debt_id"]} & keep:
            _recalc_debt(c, o)
    return splits_map().get((target, pid), [])


def propose_split(items: list[dict], category: str | None, total: float | None) -> dict:
    """Fiş satırlarından bölme ÖNERİSİ (kaydetmez; kullanıcı formda onaylar/düzeltir).
    Döner: {"parts": [{category, amount, description, origin}], "category": tüm fiş tek kategoriyse o kategori}"""
    rules = list_item_rules()
    allowed = {r["category"] for r in rules}
    groups: dict[str, dict] = {}
    for it in items or []:
        amt = it.get("amount")
        if not amt or amt <= 0 or not it.get("name"):
            continue
        cat, origin = match_item(it["name"], rules), "kural"
        if not cat and it.get("split") in allowed:
            cat, origin = it["split"], "ai"
        if not cat or cat == category:
            continue
        g = groups.setdefault(cat, {"amount": 0.0, "names": [], "origin": origin})
        g["amount"] += amt
        g["names"].append(f"{it['qty']}× {it['name']}" if (it.get("qty") or 1) > 1 else it["name"])
    split_total = sum(g["amount"] for g in groups.values())
    if total and len(groups) == 1 and money.diff_k(split_total, total) >= -1:  # fişin tamamı tek kategori (1 kuruş tolerans)
        return {"parts": [], "category": next(iter(groups))}
    if not groups or (total and money.diff_k(split_total, total) > 1):  # satırlar toplamı tutmuyorsa (okuma hatası) önerme
        return {"parts": [], "category": None}
    return {"parts": [{"category": c, "amount": round(g["amount"], 2), "description": ", ".join(g["names"])[:80],
                       "origin": g["origin"]} for c, g in groups.items()], "category": None}


# ---------------------------------------------------------------- hesaplar (bakiye tamponu)

ANCHOR_IDS = ("(SELECT COALESCE(MAX(id), 0) FROM card_payments), (SELECT COALESCE(MAX(id), 0) FROM own_transfers), "
              "(SELECT COALESCE(MAX(id), 0) FROM debts)")
# hesabın bakiyesi elle/dökümle yeniden çapalanınca (UPDATE): çapa anındaki en büyük kart ödemesi / aktarım / borç id'si
ANCHOR_SET = ("anchor_card_payment_id = (SELECT COALESCE(MAX(id), 0) FROM card_payments), "
              "anchor_transfer_id = (SELECT COALESCE(MAX(id), 0) FROM own_transfers), "
              "anchor_debt_id = (SELECT COALESCE(MAX(id), 0) FROM debts)")


def anchor_conflict(account_id: int | None, day: str | None) -> dict | None:
    """Hesaplı ödeme / aktarım kaydı: ödeme günü hesabın çapa gününde ya da öncesindeyse {account_id, name, as_of}
    (istemci "Bu ödeme o bakiyede zaten var mı?" diye sorar, in_balance gönderir); değilse None."""
    if account_id is None or not day:
        return None
    with connect() as c:
        a = c.execute("SELECT id, name, as_of FROM accounts WHERE id = ?", (account_id,)).fetchone()
    if not a or not a["as_of"] or str(day)[:10] > a["as_of"][:10]:
        return None
    return {"account_id": a["id"], "name": a["name"], "as_of": a["as_of"][:10]}


def set_in_anchor(table: str, ids: list[int], in_balance: bool | None) -> None:
    """Kullanıcının cevabını yaz (elle kayıtlar; dökümden gelenlere dokunulmaz: onlar zaten bakiyede). debts: hesaplı
    borç/alacak açılışı (hareketi olmayan verildi/alındı adımı); entries: hesaplı elle gider/gelir (fatura ödemesi)."""
    if in_balance is None or not ids or table not in ("card_payments", "own_transfers", "debts", "entries"):
        return
    with connect() as c:
        if table == "debts":
            c.execute(f"UPDATE debts SET in_anchor = ? WHERE id IN ({','.join('?' * len(ids))}) "
                      "AND given_entry_id IS NULL", (int(bool(in_balance)), *ids))
            return
        c.execute(f"UPDATE {table} SET in_anchor = ? WHERE id IN ({','.join('?' * len(ids))}) "
                  "AND (import_hash IS NULL OR import_hash LIKE 'mail:%')", (int(bool(in_balance)), *ids))


def set_account_balance(name: str, balance: float, as_of: str, source: str = "elle", kind: str = "banka",
                        origin: str | None = None) -> None:
    """Bakiye çapası: o tarihteki bakiye. Sonraki (ve aynı gün sonradan girilen) hareketler bunun üstüne eklenir.
    Döküm daha eski bir tarihe aitse mevcut (daha yeni) bakiyeyi ezmez."""
    with connect() as c:
        cur = c.execute("SELECT as_of FROM accounts WHERE name = ?", (name,)).fetchone()
        if cur and cur["as_of"] and source == "dokum" and cur["as_of"] > as_of:
            return
        anchor = c.execute("SELECT COALESCE(MAX(id), 0) FROM entries").fetchone()[0]
        c.execute(f"""INSERT INTO accounts (name, kind, balance, as_of, source, anchor_entry_id, origin, updated_at,
                     anchor_card_payment_id, anchor_transfer_id, anchor_debt_id)
                     VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, {ANCHOR_IDS})
                     ON CONFLICT(name) DO UPDATE SET balance = excluded.balance, as_of = excluded.as_of,
                     source = excluded.source, anchor_entry_id = excluded.anchor_entry_id, updated_at = CURRENT_TIMESTAMP,
                     anchor_card_payment_id = excluded.anchor_card_payment_id,
                     anchor_transfer_id = excluded.anchor_transfer_id,
                     anchor_debt_id = excluded.anchor_debt_id""",
                  (name, kind, round(balance, 2), as_of, source, anchor, origin or ("elle" if source == "elle" else "dokum")))


def ensure_account(name: str, kind: str = "banka") -> int:
    """Hesap yoksa bakiyesi bilinmeyen (as_of boş) olarak aç; id döner."""
    with connect() as c:
        r = c.execute("SELECT id FROM accounts WHERE name = ?", (name,)).fetchone()
        if r:
            return r["id"]
        return c.execute("INSERT INTO accounts (name, kind, balance, as_of, source, origin) VALUES (?, ?, 0, NULL, 'dokum', 'dokum')",
                         (name, kind)).lastrowid


def debt_after_anchor(r: dict, as_of: str, anchor_debt_id: int | None = None) -> bool:
    """Borç adımı (debt_rows) hesabın çapasından sonra mı (bakiyeye eklenir)? card_payments.in_anchor ile aynı kural:
    çapa gününden sonraysa çapanın içinde denmedikçe (in_anchor 1) sonra; çapa günü ya da öncesindeyse yalnız kullanıcı
    "sonra yaptım" dediyse (in_anchor 0). Cevapsız (NULL, eski istemci): tarih > çapa günü; ancak çapa GÜNÜNDEKİ
    açılış (verildi/alındı adımı) çapadan sonra girildiyse (borç id > anchor_debt_id; elle kayıttaki anchor_entry_id
    kuralı) sonra (S5). anchor_debt_id NULL (eski çapa): çapanın içinde."""
    ia = r.get("in_anchor")
    if r["date"] > as_of:
        return ia != 1
    if ia is not None:
        return ia == 0
    return bool(r.get("opening") and r["date"] == as_of and anchor_debt_id is not None
                and (r.get("debt_id") or 0) > anchor_debt_id)


def _account_balance(c, a: dict, until: str | None = None, debts: list[dict] | None = None) -> float | None:
    """Çapa + çapadan sonraki hareketler (elle girilen, e-posta bildirimi, borç hareketleri). Bakiyesi hiç girilmemiş: None.
    until (YYYY-MM-DD): o günün sonundaki bakiye (çapa tarihinden önce olamaz; geçmiş için zakat.account_balances_at)."""
    if not a["as_of"]:
        return None
    hi = until or "9999-12-31"
    flows = c.execute("""SELECT COALESCE(SUM(CASE WHEN kind = 'gelir' THEN amount ELSE -amount END), 0) FROM entries
                         WHERE account_id = ? AND skipped = 0 AND entry_date >= ?
                         AND (entry_date > ? OR (entry_date = ? AND id > ?)) AND entry_date <= ?""",
                      (a["id"], a["as_of"], a["as_of"], a["as_of"], a["anchor_entry_id"] or 0, hi)).fetchone()[0]
    # "entry_date >= çapa" sonucu değiştirmez (alttaki OR zaten bunu gerektirir); ix_entries_account_date aralığı daralsın
    # elle girilmiş ya da e-posta bildiriminden gelmiş kart ekstresi ödemesi ve virman (gider değil, hesaptan para çıktı
    # ya da girdi); dökümden gelenler çapanın içinde (döküm gelince bildirim kayıtları silinir)
    # çapa günü: çapa anındaki en büyük id'den sonraki kayıt çapadan sonra (anchor_*_id; H7). Eski çapa (NULL): created_at
    cp_id, tr_id = a.get("anchor_card_payment_id"), a.get("anchor_transfer_id")
    cards = c.execute("""SELECT COALESCE(SUM(amount), 0) FROM card_payments WHERE account_id = ?
                         AND (import_hash IS NULL OR import_hash LIKE 'mail:%')
                         AND CASE WHEN pay_date > ? THEN COALESCE(in_anchor, 0) = 0
                              WHEN in_anchor IS NOT NULL THEN in_anchor = 0
                              WHEN pay_date = ? THEN (CASE WHEN ? IS NOT NULL THEN id > ?
                                   ELSE COALESCE(created_at, '') > COALESCE(?, '') END)
                              ELSE 0 END
                         AND pay_date <= ?""",
                      (a["id"], a["as_of"], a["as_of"], cp_id, cp_id, a.get("updated_at"), hi)).fetchone()[0]
    flows -= cards
    # elle kayıt (fatura Ödendi) çapa günü cevabı (entries.in_anchor): yalnız son bakiye güncellemesinden sonra girilmiş,
    # çapa günü ya da öncesindeki kayıtlar. Eski kural bunları yalnız çapa günündeyse sayardı; cevap onun yerine geçer
    for r in c.execute("""SELECT kind, amount, entry_date, in_anchor FROM entries WHERE account_id = ? AND skipped = 0
                          AND in_anchor IS NOT NULL AND id > ? AND entry_date <= ? AND entry_date <= ?""",
                       (a["id"], a["anchor_entry_id"] or 0, a["as_of"], hi)):
        signed = r["amount"] if r["kind"] == "gelir" else -r["amount"]
        flows += signed * ((r["in_anchor"] == 0) - (r["entry_date"] == a["as_of"]))
    # elle / dekonttan girilen aktarım çapa günü girildiyse bakiye güncellemesinden sonra mı (kart ödemesi gibi)
    flows += c.execute("""SELECT COALESCE(SUM(amount), 0) FROM own_transfers WHERE account_id = ?
                          AND (import_hash IS NULL OR import_hash LIKE 'mail:%')
                          AND CASE WHEN transfer_date > ? THEN COALESCE(in_anchor, 0) = 0
                               WHEN in_anchor IS NOT NULL THEN in_anchor = 0
                               WHEN transfer_date = ? THEN (CASE WHEN ? IS NOT NULL THEN id > ?
                                    ELSE created_at IS NOT NULL AND created_at > COALESCE(?, '') END)
                               ELSE 0 END
                          AND transfer_date <= ?""",
                       (a["id"], a["as_of"], a["as_of"], tr_id, tr_id, a.get("updated_at"), hi)).fetchone()[0]
    debt = 0.0
    for d in debt_rows() if debts is None else debts:  # debts: çok hesaplı çağıran bir kez hesaplayıp verir
        if d.get("account_id") == a["id"] and d["date"] <= hi and d["step"] != "vazgecildi" and debt_after_anchor(d, a["as_of"], a.get("anchor_debt_id")):
            debt += d["flow"] * d["amount"]
    return round(a["balance"] + flows + debt, 2)


def list_accounts() -> list[dict]:
    """Banka / nakit / diğer hesaplar (ön ödemeli kartlar ayrı: list_wallets). current: bugünkü tahmini bakiye."""
    with connect() as c:
        accs = rows(c.execute("SELECT * FROM accounts WHERE kind <> 'kart' ORDER BY kind, name"))
        debts = debt_rows() if accs else []  # hesap başına yeniden hesaplanmasın (borç listesi + ödemeler)
        for a in accs:
            a["current"] = _account_balance(c, a, debts=debts)
    from app import book

    return book.filter_accounts(accs)


def update_account(acc_id: int, data: dict) -> bool:
    data = {k: v for k, v in data.items() if k in ("name", "kind", "balance", "as_of")}
    if not data:
        return False
    data["source"] = "elle"
    with connect() as c:
        if "balance" in data:  # yeni çapa: bu andan sonraki hareketler üstüne eklenir
            data["anchor_entry_id"] = c.execute("SELECT COALESCE(MAX(id), 0) FROM entries").fetchone()[0]
        extra = f", {ANCHOR_SET}" if "balance" in data else ""
        return c.execute(f"UPDATE accounts SET {', '.join(f'{k} = ?' for k in data)}, updated_at = CURRENT_TIMESTAMP{extra} "
                         "WHERE id = ?", (*data.values(), acc_id)).rowcount > 0


def delete_account(acc_id: int) -> bool:
    with connect() as c:
        return c.execute("DELETE FROM accounts WHERE id = ?", (acc_id,)).rowcount > 0


# ---------------------------------------------------------------- fiyat takibi (fiş satırları)

def product_key(name: str) -> str:
    """'Latte 16 Oz' / 'LATTE 16OZ' → 'LATTE 16 OZ'. Fiyat/adet ekleri ve noktalama atılır."""
    import re as _re

    from app.textnorm import normalize

    n = normalize(name)
    n = _re.sub(r"(\d)([A-Z])", r"\1 \2", n)
    n = _re.sub(r"[^A-Z0-9 ]", " ", n)
    n = _re.sub(r"\b(ADT|ADET|X\d+|\d+X)\b", " ", n)
    return " ".join(n.split())[:60]


# Fiş satırı türleri: fiyat karşılaştırmasına sadece "ürün" girer.
_GROUP_LINES = {"ICECEK", "ICECEKLER", "SICAK ICECEK", "SICAK ICECEKLER", "SOGUK ICECEK", "SOGUK ICECEKLER", "MESRUBAT",
                "YIYECEK", "YIYECEKLER", "GIDA", "TEMEL GIDA", "GIDA URUNLERI", "TATLI", "TATLILAR", "YEMEK", "YEMEKLER",
                "MUHTELIF", "CESITLI", "DIGER", "URUN", "URUNLER", "MAL", "HIZMET", "REYON", "KDV", "TOPLAM", "ARA TOPLAM",
                "SATIS", "SARKUTERI", "MANAV", "KASAP", "FIRIN", "UNLU MAMUL", "UNLU MAMULLER", "TEMIZLIK", "KOZMETIK"}
# Kasanın departman / reyon / KDV grubu satırı (bakkal yazar kasası: "TEKEL ÜRÜNLERİ ₺655" birkaç paketin toplamı):
# adın BÜTÜN kelimeleri bu sözlükten olmalı ("TEKEL 2000 RAKI" ürün; "TEKEL", "TEKEL ÜRÜNLERİ", "MAL BEDELİ" değil).
_DEPT_WORDS = {"TEKEL", "SIGARA", "TUTUN", "ALKOL", "ALKOLLU", "ICKI", "URUN", "URUNU", "URUNLER", "URUNLERI", "GIDA",
               "GIDALAR", "TEMEL", "MADDE", "MADDESI", "MADDELERI", "MUHTELIF", "CESITLI", "CESIT", "DIGER", "GENEL",
               "REYON", "REYONU", "DEPARTMAN", "DEPARTMANI", "DEPT", "DPT", "DEP", "BOLUM", "BOLUMU", "KISIM", "GRUP",
               "GRUBU", "KDV", "KDVLI", "MAL", "MALI", "MALLAR", "MALLARI", "BEDEL", "BEDELI", "SATIS", "SARKUTERI",
               "MANAV", "KASAP", "FIRIN", "UNLU", "MAMUL", "MAMULU", "MAMULLER", "MAMULLERI", "ICECEK", "ICECEKLER",
               "YIYECEK", "YIYECEKLER", "MESRUBAT", "TEMIZLIK", "KOZMETIK", "PLU", "OKUNAMAYAN", "HIZMET", "PCT"}
# Rakamla birlikte de departman: "REYON 3", "DEPARTMAN 2", "KDV %10", "ÜRÜN 5" (rakam başka adla ürünün parçası olabilir)
_DEPT_NUMBERED = {"REYON", "REYONU", "DEPARTMAN", "DEPARTMANI", "DEPT", "DPT", "DEP", "BOLUM", "BOLUMU", "KISIM",
                  "GRUP", "GRUBU", "KDV", "KDVLI", "URUN", "URUNU", "URUNLER", "PLU", "PCT"}
# "SÜT ÜRÜNLERİ", "TEMİZLİK MALZEMELERİ": çoğul bölüm adıyla biten kısa satır (rakamsız) da departmandır
_DEPT_TAIL = {"URUNLERI", "URUNLER", "MAMULLERI", "MAMULLER", "MADDELERI", "MALZEMELERI", "GRUBU", "REYONU", "BOLUMU",
              "DEPARTMANI"}
_SERVICE = r"OTOPARK|\bPARK\b|PARKING|\bVALE\b|SERVIS UCRETI|HIZMET BEDELI|\bKUVER\b|GARSONIYE|TESLIMAT|KARGO"
_DISCOUNT = r"INDIRIM|ISKONTO|KAMPANYA|KUPON|PUAN KULLAN|HEDIYE CEK|\bPROMOSYON\b"
_FIT_SKIP = {"GR", "GRAM", "KG", "ML", "CL", "LT", "LITRE", "ADET", "ADT", "LI", "LU", "PAKET", "PK", "X", "VE", "ILE"}


def department_line(text: str | None) -> bool:
    """Kasanın departman / reyon / KDV grubu satırı mı (içinde ne olduğu belli değil, ürün değil): "TEKEL ÜRÜNLERİ",
    "TEKEL", "GIDA", "MUHTELİF", "REYON 3", "DEPARTMAN 2", "KDV %10 ÜRÜN", "%20", "MAL BEDELİ", "ŞARKÜTERİ", "MANAV",
    "SÜT ÜRÜNLERİ". Bütün kelimeler departman sözlüğünden olmalı: "TEKEL 2000 RAKI", "KASAP SUCUK" ürün."""
    from app.textnorm import normalize

    n = normalize(text or "")
    n = re.sub(r"%\s*\d+(?:[.,]\d+)?|\d+(?:[.,]\d+)?\s*%", " PCT ", n)
    n = re.sub(r"[^A-Z0-9 ]", " ", n)
    n = re.sub(r"([A-Z])(\d)", r"\1 \2", re.sub(r"(\d)([A-Z])", r"\1 \2", n))
    toks = n.split()
    words = [t for t in toks if not t.isdigit()]
    if not words:
        return False
    nums = len(words) < len(toks)
    if all(t in _DEPT_WORDS for t in words):
        return not nums or any(t in _DEPT_NUMBERED for t in words)
    return not nums and len(words) <= 3 and words[-1] in _DEPT_TAIL


# Fişin tek satırı fişin tamamıysa (zincir değil) bu kelimelerden biri yeter: "TEKEL ÜRN.", "REYON-A", "MUHTELİF SATIŞ"
_DEPT_LOOSE = re.compile(r"^(?:TEKEL|REYON\w*|DEPART\w*|DEPT|DPT|MUHTEL\w*|CESIT\w*|KDV\w*|PLU|GIDA)$")


def whole_receipt_department(name: str | None, amount, entry: dict | None, n_lines: int) -> bool:
    """Zincir olmayan işyerinde fişin TEK satırı fişin tamamına eşit ve adı departmana benziyor (kısaltılmış yazılış
    dahil): kasanın departman tuşudur, birim fiyat değil — "₺655 → ₺133 (−%80)" karşılaştırması doğmasın."""
    from app import money
    from app.receipt_templates import chain_of
    from app.textnorm import normalize

    if n_lines != 1 or not entry or not isinstance(amount, (int, float)) or not entry.get("amount"):
        return False
    if not money.within(abs(entry["amount"]), amount) or chain_of(entry.get("description"), entry.get("legal_name")):
        return False
    if department_line(name):
        return True
    return any(_DEPT_LOOSE.match(t) for t in re.sub(r"[^A-Z0-9 ]", " ", normalize(name or "")).split())


def _fit_tokens(s: str) -> list[str]:
    return [t for t in product_key(s).split() if len(t) >= 2 and not t.isdigit() and t not in _FIT_SKIP]


def _tokens_related(a: str, b: str) -> bool:
    """Aynı kelimenin yazılışı / kısaltması mı: ortak önek (3 harf), kısaltma (PNR ⊂ PEYNIR, ilk harf aynı) ya da tek
    harf farkı (KOLA ~ COLA)."""
    if a[:3] == b[:3]:
        return True
    s, l = sorted((a, b), key=len)
    if len(s) <= 5 and s[0] == l[0]:
        it = iter(l)
        if all(ch in it for ch in s):
            return True
    return len(s) >= 4 and _edit_distance(a, b, cap=2) <= 1


def product_fits(name: str | None, product: str | None) -> bool:
    """Kalemin standart ürün adı (product) fişteki adına (name) ait mi: en az bir kelimesi akraba (_tokens_related).
    Ad sonradan düzeltildiyse (kullanıcı, öneri, birleştirme) eski product kalır: "Örnekmarka İnce Mavi Sigara" adı +
    "tekel ürünleri" product → ait değil, ad esas alınır. Karşılaştıracak kelime yoksa (yalnız rakam) ait sayılır."""
    a, b = _fit_tokens(name or ""), _fit_tokens(product or "")
    if not a or not b:
        return True
    return any(_tokens_related(x, y) for x in a for y in b)


def item_product(name: str | None, product: str | None) -> str | None:
    """Fiyat takibinde kullanılacak standart ad: product ada aitse ve (ad departman değilken) bir departman adı
    değilse product, yoksa None (ad esas). Anahtar her zaman product_key(item_product(...) or name)."""
    p = (product or "").strip() or None
    if not p or not product_fits(name, p):
        return None
    if department_line(p) and not department_line(name) and _fit_tokens(name or ""):
        return None  # "PINAR SÜT" kalemine "Süt Ürünleri" denmiş: ürün adı değil bölüm adı
    return p


def item_key(name: str | None, product: str | None) -> str:
    """Kalemin fiyat takibi anahtarı: product ada aitse ondan, değilse addan (save_receipt_items, receipt_rekey)."""
    return product_key(item_product(name, product) or name or "")


def item_kind(name: str, product: str | None = None, amount: float | None = None) -> str:
    """product | group (kasanın reyon/departman satırı: 'İÇECEK', 'TEKEL ÜRÜNLERİ' — içinde ne olduğu belli değil) |
    service (süreye/kullanıma göre: otopark, vale, servis ücreti) | discount (indirim satırı ya da eksi tutar).
    Grup kararı fişteki addan (department_line); product yalnız ada aitse ya da adda kelime yoksa bakılır — ad
    düzeltilmişken eski product ("tekel ürünleri") gerçek ürünü ("Örnekmarka …") grup yapmasın."""
    keys = [product_key(x) for x in (name, product) if x]
    bare = [re.sub(r"\b\d+\b", " ", k).split() for k in keys]
    texts = [" ".join(b) for b in bare]
    if (isinstance(amount, (int, float)) and amount < 0) or any(re.search(_DISCOUNT, t) for t in texts):
        return "discount"
    if any(re.search(_SERVICE, t) for t in texts):
        return "service"
    own = " ".join(bare[0]) if name and bare else ""
    if own in _GROUP_LINES or department_line(name):
        return "group"
    if product and not _fit_tokens(name or ""):  # adda kelime yok (yalnız rakam/kod): standart ada bakılır
        pk = " ".join(re.sub(r"\b\d+\b", " ", product_key(product)).split())
        if pk in _GROUP_LINES or department_line(product):
            return "group"
    return "product"


def _edited_product(name: str, product: str | None, old: list) -> str | None:
    """Kaydedilecek product: istemci adı düzeltirken eski product'ı geri yollar ({...kalem, name: yeni}). Bu fişin
    önceki satırlarında aynı product başka bir adla duruyorsa ve yeni ad önceki adlardan biri değilse ad değişmiştir:
    product atılır, anahtar yeni addan. Ayrıca ada ait olmayan / bölüm adı product (item_product) atılır."""
    p = (product or "").strip() or None
    if p and old:
        names = {product_key(r[0] or "") for r in old}
        was = {product_key(r[0] or "") for r in old if r[1] and product_key(r[1]) == product_key(p)}
        if was and product_key(name) not in names:
            return None
    return item_product(name, p)


def save_receipt_items(entry_id: int, items: list[dict], merchant: str, on: str, total: float | None = None,
                       branch: str | None = None) -> int:
    """Fiş satırlarını sakla. Tek bir satırın fiyatı okunamadıysa ve toplam belliyse: toplam − diğerleri (tahmini)."""
    named = [it for it in items if (it.get("name") or "").strip() and product_key(it.get("product") or it["name"])]
    # genel indirim satırı (eksi tutar): saklanır ki kalemler fişin toplamını tutsun; fiyat takibine girmez (products)
    discounts = [it for it in named if item_kind(it["name"], it.get("product"), it.get("amount")) == "discount"
                 and isinstance(it.get("amount"), (int, float)) and it["amount"] != 0]
    for it in discounts:
        it["amount"] = -abs(it["amount"])
    good = [it for it in named if item_kind(it["name"], it.get("product"), it.get("amount")) != "discount"] + discounts
    missing = [it for it in good if it not in discounts and (not isinstance(it.get("amount"), (int, float)) or it["amount"] <= 0)]
    known_sum = sum(it["amount"] for it in good if it not in missing)
    inferred = None
    if len(missing) == 1 and total and total - known_sum > 0.009:
        inferred = round(total - known_sum, 2)
    n = 0
    with connect() as c:
        old = c.execute("SELECT name, product FROM receipt_items WHERE entry_id = ?", (entry_id,)).fetchall()
        c.execute("DELETE FROM receipt_items WHERE entry_id = ?", (entry_id,))
        for it in good:
            qty = it.get("qty") or 1
            amt, known = it.get("amount"), 1
            if it in missing:
                amt, known = (inferred, 2) if inferred else (0.0, 0)
            product = _edited_product(it["name"], it.get("product"), old)
            c.execute("INSERT INTO receipt_items (entry_id, purchased_at, merchant, branch, name, product, brand, product_key, qty, "
                      "unit, amount, unit_price, price_known) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                      (entry_id, on, (merchant or "").strip()[:60], (branch or "").strip()[:60] or None, it["name"].strip()[:60],
                       product, (it.get("brand") or "").strip()[:40] or None, product_key(product or it["name"]), qty,
                       it.get("unit") or "adet", round(amt, 2), round(amt / qty, 2) if known else 0.0, known))
            n += 1
    return n


def _store_key(name: str | None) -> str:
    """Mağaza gruplaması tam ada göre: 'KAHVE DÜNYASI' = 'Kahve Dünyası' (ilk kelimeye göre değil)."""
    import re as _re

    from app.textnorm import normalize

    return _re.sub(r"[^A-Z0-9]", "", normalize(name or "")) or "?"


def recent_unit_prices(names: list[str], merchant: str | None = None, days: int = 90,
                       exclude_entry: int | None = None) -> dict[str, list[float]]:
    """Fiş denetimi için ürünlerin son `days` gündeki birim fiyatları (yalnız bu defter; ortak defter üyesi yalnız
    görebildiği kayıtlarınkini görür), product_key → en yeniden eskiye. Aynı mağazada alınmışsa yalnız oradakiler, yoksa
    hepsi. Fiyatı okunmuş (price_known 1) satırlar; exclude_entry (düzenlenen fişin kendisi) hariç."""
    from datetime import date as _date, timedelta

    from app import book

    keys = sorted({k for k in (product_key(n) for n in names if n and item_kind(n) == "product") if k})  # bölüm satırı karşılaştırılmaz
    if not keys:
        return {}
    since = (_date.today() - timedelta(days=days)).isoformat()
    with connect() as c:
        got = rows(c.execute(
            f"SELECT entry_id, merchant, product_key, unit_price FROM receipt_items WHERE product_key IN "
            f"({','.join('?' * len(keys))}) AND purchased_at >= ? AND price_known = 1 AND unit_price > 0 "
            f"AND (entry_id IS NULL OR entry_id != ?) ORDER BY purchased_at DESC, id DESC",
            (*keys, since, exclude_entry or -1)))
        if book.active() and got:
            seen = {e["id"] for e in book.filter_entries(rows(c.execute(
                "SELECT id, hidden, account_id, payment, card_last4 FROM entries")))}
            got = [r for r in got if r["entry_id"] in seen]
    store = _store_key(merchant) if merchant else None
    out: dict[str, list[float]] = {}
    for k in keys:
        mine = [r for r in got if r["product_key"] == k]
        same = [r for r in mine if store and _store_key(r["merchant"]) == store]
        if prices := [r["unit_price"] for r in same or mine]:
            out[k] = prices
    return out


def shop_key(merchant: str | None, legal_name: str | None = None) -> str:
    """Aynı yer mi karşılaştırması: bilinen zincirse zincir ("MIGROS TICARET" = "Migros Jet"), değilse işyeri adı."""
    from app.receipt_templates import chain_of

    return _store_key(chain_of(merchant, legal_name) or merchant)


def last_unit_prices(names: list[str], merchant: str | None, days: int = 60, exclude_entry: int | None = None,
                     today: date | None = None) -> dict[str, dict]:
    """Fiyat artışı uyarısı için: aynı zincirde/işyerinde (shop_key) `today`'den (alım günü; varsayılan bugün) önceki
    `days` günde ürünün son birim fiyatı, product_key → {price, date}. Fiyatı okunmuş satırlar; ortak defter üyesinde
    yalnız görebildiği kayıtlar; exclude_entry (düzenlenen fişin kendisi) hariç."""
    from app import book

    keys = sorted({k for k in (product_key(n) for n in names if n and item_kind(n) == "product") if k})  # bölüm satırı karşılaştırılmaz
    if not keys or not merchant:
        return {}
    upto = today or date.today()
    since = (upto - timedelta(days=days)).isoformat()
    with connect() as c:
        got = rows(c.execute(
            f"SELECT entry_id, merchant, product_key, unit_price, purchased_at FROM receipt_items WHERE product_key IN "
            f"({','.join('?' * len(keys))}) AND purchased_at >= ? AND purchased_at <= ? AND price_known = 1 "
            f"AND unit_price > 0 AND (entry_id IS NULL OR entry_id != ?) ORDER BY purchased_at DESC, id DESC",
            (*keys, since, upto.isoformat(), exclude_entry or -1)))
        if book.active() and got:
            seen = {e["id"] for e in book.filter_entries(rows(c.execute(
                "SELECT id, hidden, account_id, payment, card_last4 FROM entries")))}
            got = [r for r in got if r["entry_id"] in seen]
    shop = shop_key(merchant)
    out: dict[str, dict] = {}
    for r in got:
        if r["product_key"] not in out and shop_key(r["merchant"]) == shop:
            out[r["product_key"]] = {"price": r["unit_price"], "date": r["purchased_at"]}
    return out


# Fiyat listesine girmeyen kayıt kategorileri (alışveriş değil: fatura, kira, banka, bağış, ulaşım bileti …); fişte
# birden çok satır olsa da. normalize() biçiminde, kelime parçası olarak aranır.
_NON_SHOPPING = re.compile(r"KIRA|AIDAT|ELEKTRIK|^SU$|DOGALGAZ|INTERNET|TELEFON|SIGORTA|VERGI|HARC|BANKA|NAKIT CEKIM|"
                           r"BAGIS|SADAKA|EGITIM|SEYAHAT|KONAKLAMA|ABONELIK|YAZILIM|BULUT|REKLAM|MAAS|KREDI")
# Market benzeri kategori: tek satırlık fişi de fiyat listesine sokar (bilinen zincir dışındaki bakkal, manav …).
# Kafe de: tek ürünlü kafe fişi ("Latte") gerçek bir üründür; adı işyeri olan satır yine düşer (same_as_merchant).
_GROCERY = re.compile(r"MARKET|GIDA|TEMIZLIK|KISISEL BAKIM|KOZMETIK|BEBEK|EVCIL|PET SHOP|MANAV|KASAP|FIRIN|SARKUTERI|"
                      r"KAFE|CAFE")
_SHOP_NAME = re.compile(r"ECZANE|PHARMACY|MARKET|BAKKAL|MANAV|KASAP|FIRIN")  # kategori ne olursa olsun dükkân (işyeri adı)


def _letters(s: str | None) -> str:
    from app.textnorm import normalize

    return re.sub(r"[^A-Z0-9]", "", normalize(s or ""))


def same_as_merchant(name: str | None, *merchants: str | None) -> bool:
    """Kalem adı işyerinin adı ya da unvanı mı ("Asya Çiçekçilik" kaleminde "ASYA ÇİÇEKÇİLİK LTD. ŞTİ."): bitişik yazılışı
    eşit / ad unvanın içinde (4+ harf; "MIGROS POŞET" Migros'un adı değil) / %80 benzer, ya da adın bütün kelimeleri (3+ harf) unvanda geçiyor. Kart
    slibinde ve tek satırlık fişte model kalem adı olarak işyerini yazar; ürün değildir."""
    from difflib import SequenceMatcher

    from app.textnorm import normalize

    a = _letters(name)
    if len(a) < 3:
        return False
    words = {w for w in re.sub(r"[^A-Z0-9]", " ", normalize(name or "")).split() if len(w) >= 3}
    for m in merchants:
        b = _letters(m)
        if not b:
            continue
        if a == b or (len(a) >= 4 and a in b):
            return True
        sm = SequenceMatcher(None, a, b)  # hızlı üst sınırlar önce (aynı sonuç; fiş kalemi başına iki kez çağrılır)
        if sm.real_quick_ratio() >= 0.8 and sm.quick_ratio() >= 0.8 and sm.ratio() >= 0.8:
            return True
        mw = set(re.sub(r"[^A-Z0-9]", " ", normalize(m or "")).split())
        if words and words <= mw:
            return True
    return False


def price_eligible(entry: dict | None, n_products: int) -> bool:
    """Bu kaydın fiş kalemleri fiyat listesine girer mi? Alışveriş dışı kategori (fatura, kira, bağış …) hiç girmez;
    kalan: fişte en az 2 ürün satırı var YA DA işyeri bilinen bir zincir (app/receipt_templates.py CHAINS) YA DA market
    benzeri kategori (Market & Gıda, Temizlik, Kişisel Bakım, Bebek, Evcil hayvan, Kafe …) YA DA adı dükkân olan işyeri (Eczane, Bakkal …). Tek satırlık fiş (POS slibi, tutarı
    kaydın tutarı olan tek kalem: "Asya Çiçekçilik ₺1.000") böylece ürün sayılmaz. Kaydı olmayan (eski) satır girer."""
    from app.receipt_templates import chain_of
    from app.textnorm import normalize

    if entry is None:
        return True
    cat = normalize(entry.get("category") or "")
    if cat and _NON_SHOPPING.search(cat):
        return False
    shop = normalize(f"{entry.get('description') or ''} {entry.get('legal_name') or ''}")
    return n_products >= 2 or bool(chain_of(entry.get("description"), entry.get("legal_name"))) or \
        bool(cat and _GROCERY.search(cat)) or bool(_SHOP_NAME.search(shop))


def priced_items(visible_only: bool = True) -> list[dict]:
    """Fiyat takibine giren fiş satırları (eski→yeni): yalnız ürün satırları (grup satırı İÇECEK, hizmet ve indirim
    değil), price_eligible kayıtlardan, adı işyerinin adı olmayanlar. Ortak defter üyesinde yalnız görebildiği kayıtların
    satırları. Her satıra kaydın category ve legal_name'i eklenir."""
    from app import book

    with connect() as c:
        items = rows(c.execute("SELECT * FROM receipt_items ORDER BY purchased_at, id"))
        ents = {e["id"]: e for e in rows(c.execute(
            "SELECT id, hidden, account_id, payment, card_last4, category, description, legal_name, amount FROM entries"))}
    if visible_only and book.active():  # ortak defter üyesi: yalnız görebildiği kayıtların fiş kalemleri (gizli fiş sızmasın)
        seen = {e["id"] for e in book.filter_entries(list(ents.values()))}
        items = [it for it in items if it["entry_id"] in seen]
    # grup satırı (İÇECEK), hizmet (otopark) ve indirim fiyat karşılaştırmasına girmez
    items = [it for it in items if item_kind(it["name"], it["product"], it["amount"]) == "product"]
    per_entry: dict = {}
    for it in items:
        per_entry[it["entry_id"]] = per_entry.get(it["entry_id"], 0) + 1
    out = []
    for it in items:
        e = ents.get(it["entry_id"])
        if not price_eligible(e, per_entry[it["entry_id"]]) or \
                whole_receipt_department(it["name"], it["amount"], e, per_entry[it["entry_id"]]):
            continue
        if e and (same_as_merchant(it["name"], e["description"], e["legal_name"], it["merchant"]) or
                  (it["product"] and same_as_merchant(it["product"], e["description"], e["legal_name"]))):
            continue
        it["category"], it["legal_name"] = (e or {}).get("category"), (e or {}).get("legal_name")
        out.append(it)
    return out


def attach_groups(items: list[dict], learn: bool = True) -> None:
    """Her fiş satırına group ({key, label[, category, subcategory, pending]} | None; app/product_groups.py), aynı
    yazılış bir kez çözülür.
    Kuralın çözemediği ad kuyruğa girer (geçici grup, pending); yapay zekâ gecede bir kez toplu sorar
    (product_groups.classify_pending, jobs.run_global) — fiş eklenince çağrı yapılmaz."""
    from app import product_groups

    sig = lambda it: (it.get("name"), it.get("product"), it.get("brand"), it.get("unit"))  # noqa: E731
    uniq = list({sig(it): it for it in items}.values())
    got = dict(zip((sig(u) for u in uniq), product_groups.groups_for(uniq, learn=learn))) if uniq else {}
    for it in items:
        it["group"] = got.get(sig(it))


def products(since: str | None = None, store: str | None = None, brand: str | None = None) -> dict:
    """Fişlerden: ürünler (tek alınanlar dahil, mağaza mağaza son fiyat, en ucuz işaretli, ilk→son değişim),
    mağazalar (orada alınan ürünler) ve markalar (ürünleri, ortalama değişim). Filtre: tarihten beri / mağaza / marka.
    Hangi satırlar girer: priced_items (tek satırlık POS slibi, işyeri adındaki kalem, alışveriş dışı kategori girmez).
    Her ürünün group'u: markadan bağımsız ürün + boy (app/product_groups.py; "Süt · 1 L")."""
    items = priced_items()
    names: dict[str, str] = {}
    for it in items:  # gösterim adı: küçük harf içeren (fişteki BÜYÜK HARF yerine) son yazılış
        k, n = _store_key(it["merchant"]), (it["merchant"] or "?").strip()
        if k not in names or not n.isupper() or names[k].isupper():
            names[k] = n
        it["store_key"] = k
    brand_names = {}
    for it in items:
        if it["brand"]:
            brand_names[_store_key(it["brand"])] = it["brand"]
    all_stores = sorted({names[k] for k in names})
    all_brands = sorted(set(brand_names.values()))
    items = [it for it in items if (not since or it["purchased_at"] >= since)
             and (not store or it["store_key"] == _store_key(store))
             and (not brand or _store_key(it["brand"]) == _store_key(brand))]
    attach_groups(items)

    def summarize(xs: list[dict]) -> dict:
        priced = [x for x in xs if x["price_known"]]
        last = xs[-1]
        per_store: dict[str, dict] = {}
        for x in priced:
            per_store[x["store_key"]] = {"store": names.get(x["store_key"], x["merchant"]), "branch": x["branch"],
                                         "price": x["unit_price"], "date": x["purchased_at"], "estimated": x["price_known"] == 2}
        st = sorted(per_store.values(), key=lambda s_: s_["price"])
        if len(st) > 1:
            st[0]["cheapest"] = True
        from app import product_groups

        grp = next((x["group"] for x in reversed(xs) if x.get("group")), None)
        for s_ in st:  # grubun boyundan litre / kilo / adet fiyatı ("₺59,00/L")
            s_.update(product_groups.unit_price(s_["price"], grp and grp["key"]))
        change = None
        if len(priced) >= 2 and priced[0]["unit_price"]:
            change = round((priced[-1]["unit_price"] - priced[0]["unit_price"]) / priced[0]["unit_price"] * 100, 1)
        return {"key": last["product_key"], "product": next((x["product"] for x in reversed(xs) if x["product"]), last["name"]),
                "brand": next((x["brand"] for x in reversed(xs) if x["brand"]), None),
                "group": grp, "category": grp.get("category") if grp else None,
                "subcategory": grp.get("subcategory") if grp else None,
                **product_groups.unit_price(priced[-1]["unit_price"] if priced else None, grp and grp["key"]),
                "unit": last["unit"], "count": len(xs), "last_date": last["purchased_at"],
                "last_price": priced[-1]["unit_price"] if priced else None,
                "last_estimated": bool(priced) and priced[-1]["price_known"] == 2,
                "first_price": priced[0]["unit_price"] if priced else None,
                "first_date": priced[0]["purchased_at"] if priced else None, "change_pct": change, "stores": st,
                "history": [{"date": x["purchased_at"], "price": x["unit_price"] if x["price_known"] else None,
                             "store": names.get(x["store_key"], x["merchant"]), "branch": x["branch"], "qty": x["qty"],
                             "name": x["name"], "estimated": x["price_known"] == 2,
                             **({"uid": f"m{x['entry_id']}"} if x["entry_id"] else {})} for x in xs],
                "_entries": [(x.get("category"), x.get("legal_name")) for x in xs]}  # iç alan: price_advice siler

    alias = merge_spellings(items)  # "ZIRVE SLIM MAVI" → "ZIRVE SLIMS MAVI" (aynı grup, neredeyse aynı yazılış)
    for it in items:
        it["product_key"] = alias.get(it["product_key"], it["product_key"])
    by: dict[str, list[dict]] = {}
    for it in items:
        by.setdefault(it["product_key"], []).append(it)
    prods = []
    for xs in by.values():
        p = summarize(xs)
        spell = {}
        for x in xs:
            n = (x["product"] or x["name"] or "").strip()
            spell[n] = spell.get(n, 0) + 1
        if len({product_key(n) for n in spell}) > 1:  # birleşik: en sık yazılış ad, diğerleri aliases
            p["product"] = max(spell, key=lambda n: (spell[n], n))
            p["aliases"] = sorted(n for n in spell if product_key(n) != product_key(p["product"]))
        prods.append(p)
    prods.sort(key=lambda x: x["last_date"], reverse=True)

    stores_out = []
    for sk in {it["store_key"] for it in items}:
        xs = [it for it in items if it["store_key"] == sk]
        per_p: dict[str, list[dict]] = {}
        for x in xs:
            per_p.setdefault(x["product_key"], []).append(x)
        stores_out.append({"store": names.get(sk, sk), "visits": len({x["entry_id"] for x in xs}),
                           "branches": sorted({x["branch"] for x in xs if x["branch"]}),
                           "last_date": max(x["purchased_at"] for x in xs),
                           "products": sorted((summarize(v) for v in per_p.values()), key=lambda x: x["last_date"], reverse=True)})
    stores_out.sort(key=lambda x: x["last_date"], reverse=True)

    brands_out = []
    for bk in {_store_key(it["brand"]) for it in items if it["brand"]}:
        bp = [p for p in prods if p["brand"] and _store_key(p["brand"]) == bk]
        ch = [p["change_pct"] for p in bp if p["change_pct"] is not None]
        brands_out.append({"brand": brand_names.get(bk, bk), "products": bp,
                           "avg_change": round(sum(ch) / len(ch), 1) if ch else None})
    brands_out.sort(key=lambda x: (-len(x["products"]), x["brand"]))
    return {"products": prods, "stores": stores_out, "brands": brands_out, "all_stores": all_stores, "all_brands": all_brands}


def _edit_distance(a: str, b: str, cap: int = 3) -> int:
    """Levenshtein (cap'te keser)."""
    if abs(len(a) - len(b)) >= cap:
        return cap
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        if min(cur) >= cap:
            return cap
        prev = cur
    return min(prev[-1], cap)


def near_same(a: str, b: str) -> bool:
    """İki normalize ad (product_key) aynı ürünün yazılışı mı: rakamlar aynı ve (kelime Jaccard ≥ 0.8 ya da düzenleme
    uzaklığı ≤ 2; kısa adda — 8 harften az — yalnız 1)."""
    if a == b:
        return True
    ta, tb = a.split(), b.split()
    if [t for t in ta if t.isdigit()] != [t for t in tb if t.isdigit()]:
        return False
    sa, sb = set(ta), set(tb)
    if sa and len(sa & sb) / len(sa | sb) >= 0.8:
        return True
    return _edit_distance(a, b) <= (2 if min(len(a), len(b)) >= 8 else 1)


def merge_spellings(items: list[dict]) -> dict[str, str]:
    """Aynı gruptaki (group key; grupsuzlar kendi aralarında) neredeyse aynı yazılışlar (near_same) → en sık
    yazılışın product_key'i. Dönen: birleşen anahtar → temsilci (kendisi temsilciyse yok)."""
    count: dict[str, int] = {}
    grp: dict[str, str | None] = {}
    for it in items:
        k = it["product_key"]
        count[k] = count.get(k, 0) + 1
        if it.get("group") and not it["group"].get("pending"):  # geçici grup yazılışa bağlı: birleşmeyi engellemez
            grp[k] = it["group"]["key"]
        else:
            grp.setdefault(k, None)
    reps: dict[str | None, list[str]] = {}
    out: dict[str, str] = {}
    for k in sorted(count, key=lambda k: (-count[k], k)):
        bucket = reps.setdefault(grp[k], [])
        hit = next((r for r in bucket if near_same(k, r)), None)
        if hit:
            out[k] = hit
        else:
            bucket.append(k)
    return out


def price_history(min_count: int = 2) -> list[dict]:
    """En az iki fiyatı bilinen ürünler, değişime göre (Özet uyarısı için)."""
    out = [p for p in products()["products"] if p["change_pct"] is not None]
    for p in out:
        p.pop("_entries", None)
    return sorted(out, key=lambda x: -abs(x["change_pct"]))


# ---------------------------------------------------------------- birikim hedefleri

def list_targets() -> list[dict]:
    with connect() as c:
        return rows(c.execute("SELECT * FROM saving_targets ORDER BY deadline"))


def create_target(name: str, amount: float, deadline: str, start_month: str, already: float = 0) -> int:
    with connect() as c:
        return c.execute("INSERT INTO saving_targets (name, amount, deadline, start_month, already) VALUES (?, ?, ?, ?, ?)",
                         (name.strip(), amount, deadline, start_month, already)).lastrowid


# ---------------------------------------------------------------- kumbaralar

def _next_month(m: str) -> str:
    y, mo = map(int, m.split("-"))
    return f"{y + 1:04d}-01" if mo == 12 else f"{y:04d}-{mo + 1:02d}"


def _auto_start(today: date, day: int) -> str:
    """İlk otomatik ayırmadan önceki ay: bu ayın günü geçtiyse bu ay, geçmediyse geçen ay (yani bu ay başlar)."""
    if today.day >= day:
        return today.strftime("%Y-%m")
    return (today.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")


def _apply_auto_jar(c, j: dict, today: date) -> None:
    """Otomatik aylık ayırma: günü gelmiş her ay için bir kez (istek anında; zamanlayıcı gerekmez).
    Birimli kumbarada (altın, döviz) otomatik hareket yok: gerçek alım gerekir, Özet'te hatırlatılır."""
    if (j.get("unit") or "TRY") != "TRY" or not j["monthly"] or not j["auto_day"] or j["closed_at"] or not j["last_auto"]:
        return
    m, last = _next_month(j["last_auto"]), None
    while True:
        d = date(*map(int, m.split("-")), j["auto_day"])
        if d > today:
            break
        c.execute("INSERT INTO jar_moves (jar_id, move_date, amount, note, auto) VALUES (?, ?, ?, 'Otomatik', 1)",
                  (j["id"], d.isoformat(), j["monthly"]))
        last, m = m, _next_month(m)
    if last:
        c.execute("UPDATE jars SET last_auto = ? WHERE id = ?", (last, j["id"]))


def _targets_to_jars(c) -> None:
    """Birikim hedefleri kumbaraya taşındı (bir kez): ad, tutar, son tarih; "başta ayrılan" başlangıç ayırması olur.
    Eski tablo yerinde kalır (geri dönüş için)."""
    if c.execute("SELECT 1 FROM settings WHERE key = 'targets_migrated'").fetchone():
        return
    targets = rows(c.execute("SELECT * FROM saving_targets ORDER BY id"))
    if not targets:  # taşınacak yok: yazma yok (her okuma isteği önbelleği düşürmesin), sonra eklenen yine taşınır
        return
    for t in targets:
        jid = c.execute("INSERT INTO jars (name, goal, deadline, created_at) VALUES (?, ?, ?, ?)",
                        (t["name"], t["amount"], t["deadline"], t["created_at"])).lastrowid
        if t["already"]:
            c.execute("INSERT INTO jar_moves (jar_id, move_date, amount, note) VALUES (?, ?, ?, 'Hedeften aktarıldı')",
                      (jid, (t["created_at"] or date.today().isoformat())[:10], t["already"]))
    c.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('targets_migrated', '1')")


def list_jars(today: date | None = None, include_closed: bool = True) -> list[dict]:
    from app import book

    today = today or date.today()
    hidden_accs = book.hidden_account_ids()
    with connect() as c:
        _targets_to_jars(c)
        for j in rows(c.execute("SELECT * FROM jars WHERE closed_at IS NULL")):
            _apply_auto_jar(c, j, today)
        js = rows(c.execute("SELECT j.*, a.name AS account_name FROM jars j LEFT JOIN accounts a ON a.id = j.account_id "
                            "ORDER BY j.closed_at IS NOT NULL, COALESCE(j.deadline, '9999'), j.id"))
        for j in js:
            j["moves"] = rows(c.execute("SELECT * FROM jar_moves WHERE jar_id = ? ORDER BY move_date DESC, id DESC", (j["id"],)))
            j["balance"] = round(sum(m["amount"] for m in j["moves"]), 2)
            # ortak kumbara: kişi başı katkı (kullanıcı id → toplam; None = eski kayıtlar ya da tek kullanıcı)
            contrib: dict = {}
            for m in j["moves"]:
                contrib[m.get("created_by")] = round(contrib.get(m.get("created_by"), 0) + m["amount"], 2)
            j["contributions"] = [{"user_id": k, "amount": v} for k, v in contrib.items()]
            # hesaplarda duran kısım (harcanabilirden düşülen): elden / kişide duran katkılar (outside) hariç
            inside = sum(m["amount"] for m in j["moves"] if not m.get("outside"))
            j["in_accounts"] = round(min(max(0.0, inside), max(0.0, j["balance"])), 2)
            j["people"] = rows(c.execute("SELECT * FROM jar_people WHERE jar_id = ? ORDER BY sort, id", (j["id"],)))
            if j.get("account_id") in hidden_accs:  # ortak defter üyesi: gizli hesabın adı görünmez (O7)
                j["account_name"] = book.HIDDEN_ACCOUNT_LABEL
            if j["people"]:
                j["share_changes"] = rows(c.execute("SELECT person_id, from_month, share FROM jar_share_changes WHERE jar_id = ?",
                                                    (j["id"],)))
                j["exempt"] = rows(c.execute("SELECT person_id, month FROM jar_exempt WHERE jar_id = ?", (j["id"],)))
    return [j for j in js if include_closed or not j["closed_at"]]


def jar_reserved(today: date | None = None) -> dict:
    """Açık kumbaralarda ayrılan toplam, hesap bazında dağılım ve borca bağlı kumbaralarda borç başına bakiye."""
    by_acc: dict[int | None, float] = {}
    by_debt: dict[int, float] = {}
    for j in list_jars(today, include_closed=False):
        if (j.get("unit") or "TRY") != "TRY":  # altın/döviz kumbarası para ayırmaz: alınan varlık net durumda görünür
            continue
        # elden alınan / kişinin kendisinde duran katkı (jar_moves.outside) hesaplarda değil: harcanabilirden düşülmez
        held = j.get("in_accounts", j["balance"])
        by_acc[j["account_id"]] = round(by_acc.get(j["account_id"], 0) + held, 2)
        if j.get("debt_id"):  # borca bağlı kumbara (debt_jar): harcanabilirde borcun kalanıyla iki kez düşülmesin
            by_debt[j["debt_id"]] = round(by_debt.get(j["debt_id"], 0) + held, 2)
    return {"total": round(sum(by_acc.values()), 2), "by_account": by_acc, "by_debt": by_debt}


JAR_FIELDS = ("name", "goal", "deadline", "account_id", "monthly", "auto_day", "note", "closed_at", "unit", "remind_day", "share_monthly",
              "carry_over")


def create_jar(data: dict, initial: float = 0, today: date | None = None) -> int:
    today = today or date.today()
    data = {k: v for k, v in data.items() if k in JAR_FIELDS}
    with connect() as c:
        jid = c.execute(f"INSERT INTO jars ({', '.join(data)}) VALUES ({', '.join('?' * len(data))})",
                        tuple(data.values())).lastrowid
        if initial:
            c.execute("INSERT INTO jar_moves (jar_id, move_date, amount, note) VALUES (?, ?, ?, 'Başlangıç')",
                      (jid, today.isoformat(), initial))
        if data.get("monthly") and data.get("auto_day"):
            c.execute("UPDATE jars SET last_auto = ? WHERE id = ?", (_auto_start(today, data["auto_day"]), jid))
    return jid


def update_jar(jid: int, data: dict) -> bool:
    data = {k: v for k, v in data.items() if k in JAR_FIELDS}
    if not data:
        return False
    if data.get("auto_day"):  # otomatik ayırma yeniden kurulunca geçmiş aylar doldurulmaz
        data["last_auto"] = _auto_start(date.today(), data["auto_day"])
    with connect() as c:
        return c.execute(f"UPDATE jars SET {', '.join(f'{k} = ?' for k in data)} WHERE id = ?",
                         (*data.values(), jid)).rowcount > 0


def delete_jar(jid: int) -> bool:
    with connect() as c:
        return c.execute("DELETE FROM jars WHERE id = ?", (jid,)).rowcount > 0


def add_jar_move(jid: int, amount: float, move_date: str, note: str | None = None, person_id: int | None = None,
                 outside: bool = False) -> int:
    """amount > 0 yatır, < 0 çek. Kumbarada olandan fazlası çekilemez.
    person_id: katılımcılı kumbarada kim attı (yalnız yatırmada; boşsa ekleyen / sahip sayılır, app/jar_shares.py).
    outside: para hesaplarda değil (elden alındı / kişinin kendisinde): harcanabilirden düşülmez."""
    with connect() as c:
        j = c.execute("SELECT closed_at, unit FROM jars WHERE id = ?", (jid,)).fetchone()
        if not j:
            raise LookupError("Kumbara yok")
        if j["closed_at"]:
            raise ValueError("Kumbara kapalı; önce yeniden aç")
        bal = c.execute("SELECT COALESCE(SUM(amount), 0) FROM jar_moves WHERE jar_id = ?", (jid,)).fetchone()[0]
        if amount < 0 and money.lt(bal + amount, 0):
            raise ValueError(f"Kumbarada {bal:.2f} var; daha fazlası çekilemez")
        if amount < 0:
            person_id = None
        if person_id is not None:
            _jar_person_check(c, jid, person_id)
        u = current_user()
        return c.execute("INSERT INTO jar_moves (jar_id, move_date, amount, note, created_by, person_id, outside) "
                         "VALUES (?, ?, ?, ?, ?, ?, ?)",
                         (jid, move_date, amount, (note or "").strip() or None, u.get("id") if u else None, person_id,
                          1 if outside and amount > 0 else 0)).lastrowid


def _jar_person_check(c, jid: int, person_id: int) -> None:
    p = c.execute("SELECT removed_at FROM jar_people WHERE id = ? AND jar_id = ?", (person_id, jid)).fetchone()
    if not p or p["removed_at"]:
        raise ValueError("Bu kişi bu kumbarada değil")


def get_jar_move(mid: int) -> dict | None:
    with connect() as c:
        r = c.execute("SELECT * FROM jar_moves WHERE id = ?", (mid,)).fetchone()
    return dict(r) if r else None


def update_jar_move(mid: int, data: dict) -> bool:
    """TL kumbarası hareketini düzelt (dokun → düzenle): tutar, tarih, not, kim attı, para nerede. Yön değişmez
    (yatırma yatırma kalır); çekim kumbaradakinden fazla olamaz. Alım ve borç ödemesi hareketi buradan değişmez."""
    with connect() as c:
        m = c.execute("SELECT * FROM jar_moves WHERE id = ?", (mid,)).fetchone()
        if not m:
            return False
        if m["cost"] is not None or m["debt_payment_id"] or m["asset_id"]:
            raise ValueError("Bu hareket buradan düzeltilemez")
        sets: dict = {}
        if data.get("amount") is not None:
            amt = abs(float(data["amount"])) * (1 if m["amount"] > 0 else -1)
            bal = c.execute("SELECT COALESCE(SUM(amount), 0) FROM jar_moves WHERE jar_id = ? AND id <> ?",
                            (m["jar_id"], mid)).fetchone()[0]
            if amt < 0 and money.lt(bal + amt, 0):
                raise ValueError(f"Kumbarada {bal:.2f} var; daha fazlası çekilemez")
            sets["amount"] = amt
        if data.get("move_date"):
            sets["move_date"] = data["move_date"]
        if "note" in data:
            sets["note"] = (data["note"] or "").strip() or None
        if "person_id" in data and m["amount"] > 0:
            if data["person_id"] is not None:
                _jar_person_check(c, m["jar_id"], data["person_id"])
            sets["person_id"] = data["person_id"]
        if "outside" in data and data["outside"] is not None and m["amount"] > 0:
            sets["outside"] = 1 if data["outside"] else 0
        if sets:
            c.execute(f"UPDATE jar_moves SET {', '.join(f'{k} = ?' for k in sets)} WHERE id = ?", (*sets.values(), mid))
    return True


# ---------------------------------------------------------------- kumbara katılımcıları (yetenek kumbara_shares)

JAR_PEOPLE_MAX = 12


def jar_people(jid: int) -> list[dict]:
    with connect() as c:
        return rows(c.execute("SELECT * FROM jar_people WHERE jar_id = ? ORDER BY sort, id", (jid,)))


def add_jar_person(jid: int, name: str, user_id: int | None = None, share: float | None = None) -> int:
    """Katılımcı ekle: defterdeki kullanıcı (user_id) ya da uygulamayı kullanmayan biri (yalnız ad). Açık kumbarada
    (TL, altın, döviz: pay kumbaranın biriminde). Aynı kişi iki kez olmaz; çıkarılmış kişi yeniden eklenirse eski satırı (geçmişiyle) geri gelir."""
    name = (name or "").strip()
    with connect() as c:
        j = c.execute("SELECT closed_at, unit FROM jars WHERE id = ?", (jid,)).fetchone()
        if not j:
            raise LookupError("Kumbara yok")
        if j["closed_at"]:
            raise ValueError("Kumbara kapalı; önce yeniden aç")
        ppl = rows(c.execute("SELECT * FROM jar_people WHERE jar_id = ?", (jid,)))
        same = next((p for p in ppl if (user_id is not None and p["user_id"] == user_id)
                     or (user_id is None and p["user_id"] is None and p["name"].casefold() == name.casefold())), None)
        if same and not same["removed_at"]:
            raise JarPersonExists("Bu kişi zaten kumbarada")
        if sum(1 for p in ppl if not p["removed_at"]) >= JAR_PEOPLE_MAX:
            raise ValueError(f"Bir kumbarada en çok {JAR_PEOPLE_MAX} kişi olur")
        sort = max((p["sort"] for p in ppl), default=-1) + 1
        if same:  # geri gelen: geçmişi ve katkıları aynı satırda
            c.execute("UPDATE jar_people SET removed_at = NULL, share = ?, name = ?, sort = ? WHERE id = ?",
                      (share, name or same["name"], sort, same["id"]))
            return same["id"]
        return c.execute("INSERT INTO jar_people (jar_id, user_id, name, share, sort) VALUES (?, ?, ?, ?, ?)",
                         (jid, user_id, name, share, sort)).lastrowid


class JarPersonExists(ValueError):
    pass


def _cur_month() -> str:
    return date.today().strftime("%Y-%m")


def _set_share_change(c, jid: int, pid: int | None, share, from_month: str | None) -> None:
    """Tarihli pay: from_month'tan itibaren share (kişi: elle pay / None eşit; pid None: ayda toplam / None hedeften).
    from_month 'all' ya da None değil ise o aydan; 'all': tüm aylar (geçmiş silinir). Önceki değer, ilk değişiklikte
    '0000-00' satırı olarak saklanır; from_month ve sonrası yeni değerle değişir. Taban sütun (jar_people.share /
    jars.share_monthly) bu ayın değerini tutar (eski istemci ve özetler için)."""
    from app.jar_shares import ALL, effective

    cur = _cur_month()
    fm = from_month or cur
    where, args = ("person_id = ?", (jid, pid)) if pid is not None else ("person_id IS NULL", (jid,))
    base = (c.execute("SELECT share FROM jar_people WHERE id = ?", (pid,)).fetchone()[0] if pid is not None
            else c.execute("SELECT share_monthly FROM jars WHERE id = ?", (jid,)).fetchone()[0])
    if fm == "all":
        c.execute(f"DELETE FROM jar_share_changes WHERE jar_id = ? AND {where}", args)
        now = share
    else:
        if not c.execute(f"SELECT 1 FROM jar_share_changes WHERE jar_id = ? AND {where}", args).fetchone():
            c.execute("INSERT INTO jar_share_changes (jar_id, person_id, from_month, share) VALUES (?, ?, ?, ?)",
                      (jid, pid, ALL, base))
        c.execute(f"DELETE FROM jar_share_changes WHERE jar_id = ? AND {where} AND from_month >= ?", (*args, fm))
        c.execute("INSERT INTO jar_share_changes (jar_id, person_id, from_month, share) VALUES (?, ?, ?, ?)",
                  (jid, pid, fm, share))
        rows_ = rows(c.execute(f"SELECT from_month, share FROM jar_share_changes WHERE jar_id = ? AND {where}", args))
        now = effective(rows_, base, cur)
    if pid is not None:
        c.execute("UPDATE jar_people SET share = ? WHERE id = ?", (now, pid))
    else:
        c.execute("UPDATE jars SET share_monthly = ? WHERE id = ?", (now, jid))


def set_jar_total(jid: int, share: float | None, from_month: str | None = None) -> bool:
    """Ayda toplam pay (tarihli)."""
    with connect() as c:
        if not c.execute("SELECT 1 FROM jars WHERE id = ?", (jid,)).fetchone():
            return False
        _set_share_change(c, jid, None, share, from_month)
    return True


def set_jar_exempt(jid: int, pid: int, month: str, on: bool) -> bool:
    """"Bu ay yok": kişinin o ayki payı 0 (geri alınabilir)."""
    with connect() as c:
        if not c.execute("SELECT 1 FROM jar_people WHERE id = ? AND jar_id = ?", (pid, jid)).fetchone():
            return False
        if on:
            c.execute("INSERT OR IGNORE INTO jar_exempt (jar_id, person_id, month) VALUES (?, ?, ?)", (jid, pid, month))
        else:
            c.execute("DELETE FROM jar_exempt WHERE person_id = ? AND month = ?", (pid, month))
    return True


def update_jar_person(jid: int, pid: int, data: dict) -> bool:
    """Ad (yalnız uygulamayı kullanmayanda), elle pay (None: eşit böl; from_month'tan itibaren) ve sıra."""
    with connect() as c:
        p = c.execute("SELECT * FROM jar_people WHERE id = ? AND jar_id = ?", (pid, jid)).fetchone()
        if not p:
            return False
        sets: dict = {}
        if data.get("name") and p["user_id"] is None:
            name = data["name"].strip()
            if c.execute("SELECT 1 FROM jar_people WHERE jar_id = ? AND id <> ? AND user_id IS NULL AND removed_at IS NULL "
                         "AND lower(name) = lower(?)", (jid, pid, name)).fetchone():
                raise JarPersonExists("Bu adla biri zaten kumbarada")
            sets["name"] = name
        if "share" in data:
            _set_share_change(c, jid, pid, data["share"], data.get("from_month"))
        if data.get("sort") is not None:
            sets["sort"] = data["sort"]
        if sets:
            c.execute(f"UPDATE jar_people SET {', '.join(f'{k} = ?' for k in sets)} WHERE id = ?", (*sets.values(), pid))
    return True


def remove_jar_person(jid: int, pid: int, today: date | None = None) -> str | None:
    """Katılımcıyı çıkar. Katkısı varsa geçmişi kalır (removed_at; bu aydan sonra pay almaz), yoksa satır silinir.
    Dönüş: 'removed' | 'deleted' | None (yok)."""
    today = today or date.today()
    with connect() as c:
        p = c.execute("SELECT 1 FROM jar_people WHERE id = ? AND jar_id = ?", (pid, jid)).fetchone()
        if not p:
            return None
        if c.execute("SELECT 1 FROM jar_moves WHERE person_id = ? LIMIT 1", (pid,)).fetchone():
            c.execute("UPDATE jar_people SET removed_at = ? WHERE id = ?", (today.isoformat(), pid))
            return "removed"
        c.execute("DELETE FROM jar_people WHERE id = ?", (pid,))
        return "deleted"


def delete_jar_move(mid: int) -> bool:
    """Birimli kumbaradaki alım silinirse eklenen varlık ve gider kaydı da silinir."""
    with connect() as c:
        m = c.execute("SELECT asset_id, entry_id FROM jar_moves WHERE id = ?", (mid,)).fetchone()
        if not m:
            return False
        if m["asset_id"]:
            c.execute("DELETE FROM zakat_assets WHERE id = ?", (m["asset_id"],))
        if m["entry_id"]:
            c.execute("DELETE FROM entries WHERE id = ?", (m["entry_id"],))
        return c.execute("DELETE FROM jar_moves WHERE id = ?", (mid,)).rowcount > 0


JAR_BUY_CATEGORY = "Altın & Döviz Birikimi"


def _sync_jar_purchase(c, entry_id: int, cost: float) -> None:
    """Kumbara alımının gerçek tutarı belli oldu (banka/kart/düzeltme): kayıt, kumbara hareketi ve varlığın maliyeti."""
    c.execute("UPDATE entries SET amount = ? WHERE id = ?", (round(cost, 2), entry_id))
    m = c.execute("SELECT id, asset_id FROM jar_moves WHERE entry_id = ?", (entry_id,)).fetchone()
    if m:
        c.execute("UPDATE jar_moves SET cost = ? WHERE id = ?", (round(cost, 2), m["id"]))
        if m["asset_id"]:
            c.execute("UPDATE zakat_assets SET cost = ? WHERE id = ?", (round(cost, 2), m["asset_id"]))


def update_jar_purchase(mid: int, quantity: float | None = None, cost: float | None = None, on: str | None = None) -> bool:
    """Kumbara alımını düzelt: miktar / ödenen / tarih → varlığa ve gider kaydına da yansır."""
    with connect() as c:
        m = c.execute("SELECT * FROM jar_moves WHERE id = ?", (mid,)).fetchone()
        if not m or m["cost"] is None:
            return False
        if quantity is not None:
            c.execute("UPDATE jar_moves SET amount = ? WHERE id = ?", (quantity, mid))
            if m["asset_id"]:
                c.execute("UPDATE zakat_assets SET quantity = ? WHERE id = ?", (quantity, m["asset_id"]))
        if cost is not None and m["entry_id"]:
            _sync_jar_purchase(c, m["entry_id"], cost)
        elif cost is not None:
            c.execute("UPDATE jar_moves SET cost = ? WHERE id = ?", (cost, mid))
        if on:
            c.execute("UPDATE jar_moves SET move_date = ? WHERE id = ?", (on, mid))
            if m["asset_id"]:
                c.execute("UPDATE zakat_assets SET acquired = ? WHERE id = ?", (on, m["asset_id"]))
    if on and m["entry_id"]:
        update_entry(m["entry_id"], {"entry_date": on})
    return True


def buy_into_jar(jid: int, quantity: float, cost: float, on: str, account_id: int | None, payment: str,
                 note: str | None = None, person_id: int | None = None) -> int:
    """Altın/döviz kumbarası: alım = senin adına varlık (alış tarihi + bedeli) + ödemenin gider kaydı + kumbara hareketi.
    Gider kaydı, banka dökümü gelince aynı ödemeyle eşleşir (iki kez sayılmaz)."""
    from app import zakat

    with connect() as c:
        j = c.execute("SELECT * FROM jars WHERE id = ?", (jid,)).fetchone()
    if not j:
        raise LookupError("Kumbara yok")
    if (j["unit"] or "TRY") == "TRY":
        raise ValueError("Bu bir TL kumbarası; para ayır / çek kullan")
    if j["closed_at"]:
        raise ValueError("Kumbara kapalı; önce yeniden aç")
    if payment == "havale" and not account_id:
        account_id = j["account_id"]
        if not account_id and any(a["as_of"] for a in list_accounts()):  # yoksa para hiçbir bankadan düşmez
            raise ValueError("Hangi hesaptan ödediğini seç")
    if person_id is not None:
        with connect() as c:
            _jar_person_check(c, jid, person_id)
    me = next((p for p in zakat.people() if p["is_self"]), None) or {"id": zakat.add_person("Ben")}
    label = zakat.KINDS[j["unit"]][0]
    aid = zakat.add_asset(me["id"], j["unit"], quantity, False, f"Kumbara: {j['name']}", on, cost)
    eid = create_entry({"entry_date": on, "description": f"{label} alımı · {j['name']}", "amount": cost, "kind": "gider",
                        "category": JAR_BUY_CATEGORY, "payment": payment,
                        "account_id": account_id if payment in ("nakit", "havale") else None,
                        "note": "Kumbara alımı (varlık olarak da eklendi)"})
    with connect() as c:
        u = current_user()
        return c.execute("INSERT INTO jar_moves (jar_id, move_date, amount, note, cost, asset_id, entry_id, created_by, person_id) "
                         "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", (jid, on, quantity, (note or "").strip() or None, cost, aid, eid,
                                                                u.get("id") if u else None, person_id)).lastrowid


def delete_target(tid: int) -> bool:
    with connect() as c:
        return c.execute("DELETE FROM saving_targets WHERE id = ?", (tid,)).rowcount > 0


# ---------------------------------------------------------------- ön ödemeli kartlar (yemek / hediye / giyim)

WALLET_INCOME_CATEGORY = "Yan Haklar"


def _wallet_balance(c, w: dict) -> float:
    """Çapa (elle girilen/düzeltilen bakiye; o anki son kayıt no + tarih) + sonrasında kaydedilen yükleme − harcama.
    Çapadan önceki tarihli kayıtlar (ör. bu ayın 1'indeki yükleme, girilen bakiyenin içinde) iki kez sayılmaz."""
    r = c.execute("""SELECT COALESCE(SUM(CASE WHEN kind = 'gelir' THEN amount ELSE -amount END), 0) FROM entries
                     WHERE wallet_id = ? AND skipped = 0 AND entry_date >= ? AND id > ?""",
                  (w["id"], w["as_of"] or "0000", w["anchor_entry_id"] or 0)).fetchone()[0]
    return round(w["balance"] + r, 2)


def list_wallets() -> list[dict]:
    with connect() as c:
        ws = rows(c.execute("SELECT * FROM accounts WHERE kind = 'kart' ORDER BY card_type, name"))
        for w in ws:
            w["current"] = _wallet_balance(c, w)
            rec = c.execute("SELECT * FROM recurring WHERE wallet_id = ? ORDER BY id DESC LIMIT 1", (w["id"],)).fetchone()
            w["schedule"] = dict(rec) if rec else None
            w["recent"] = rows(c.execute("SELECT id, entry_date, description, amount, kind FROM entries WHERE wallet_id = ? "
                                         "ORDER BY entry_date DESC, id DESC LIMIT 8", (w["id"],)))
    return ws


def get_wallet(wid: int) -> dict | None:
    return next((w for w in list_wallets() if w["id"] == wid), None)


def create_wallet(name: str, card_type: str, balance: float, expires_at: str | None = None) -> int:
    from datetime import date as _date

    with connect() as c:
        if c.execute("SELECT 1 FROM accounts WHERE name = ?", (name.strip(),)).fetchone():
            raise ValueError("Bu adla bir hesap/kart zaten var")
        anchor = c.execute("SELECT COALESCE(MAX(id), 0) FROM entries").fetchone()[0]
        return c.execute("INSERT INTO accounts (name, kind, card_type, balance, as_of, source, expires_at, anchor_entry_id) "
                         "VALUES (?, 'kart', ?, ?, ?, 'elle', ?, ?)",
                         (name.strip(), card_type, round(balance, 2), _date.today().isoformat(), expires_at, anchor)).lastrowid


def update_wallet(wid: int, data: dict) -> bool:
    """balance verilirse bugünden itibaren yeni çapa (uygulamadaki gerçek bakiyeyle düzeltme)."""
    from datetime import date as _date

    sets, vals = [], []
    for k in ("name", "card_type", "expires_at"):
        if k in data:
            sets.append(f"{k} = ?")
            vals.append(data[k])
    if not sets and data.get("balance") is None:
        return False
    with connect() as c:
        if data.get("balance") is not None:
            sets += ["balance = ?", "as_of = ?", "updated_at = CURRENT_TIMESTAMP", "anchor_entry_id = ?"]
            vals += [round(data["balance"], 2), _date.today().isoformat(),
                     c.execute("SELECT COALESCE(MAX(id), 0) FROM entries").fetchone()[0]]
        return c.execute(f"UPDATE accounts SET {', '.join(sets)} WHERE id = ? AND kind = 'kart'", (*vals, wid)).rowcount > 0


def delete_wallet(wid: int) -> bool:
    """Kart silinir; geçmiş harcama/yüklemeler kayıtlarda kalır, aylık yükleme biter."""
    with connect() as c:
        c.execute("UPDATE entries SET wallet_id = NULL WHERE wallet_id = ?", (wid,))
        c.execute("UPDATE recurring SET end_month = COALESCE(end_month, start_month), wallet_id = NULL WHERE wallet_id = ?", (wid,))
        return c.execute("DELETE FROM accounts WHERE id = ? AND kind = 'kart'", (wid,)).rowcount > 0


def _shift_month(month: str, n: int) -> str:
    y, m = map(int, month.split("-"))
    m += n
    y += (m - 1) // 12
    m = (m - 1) % 12 + 1
    return f"{y:04d}-{m:02d}"


def set_wallet_schedule(wid: int, amount: float, day: int, from_month: str, wallet_name: str) -> int:
    """Aylık yükleme = karta bağlı gelir sabit kalemi. Tutar değişirse eskisi bir önceki dönem biter, yenisi başlar."""
    with connect() as c:
        cur = c.execute("SELECT * FROM recurring WHERE wallet_id = ? AND (end_month IS NULL OR end_month >= ?) "
                        "ORDER BY id DESC LIMIT 1", (wid, from_month)).fetchone()
        if cur and cur["start_month"] >= from_month:  # aynı dönemden başlayan: güncelle
            c.execute("UPDATE recurring SET amount = ?, day_of_month = ?, end_month = NULL WHERE id = ?", (amount, day, cur["id"]))
            return cur["id"]
        if cur:
            c.execute("UPDATE recurring SET end_month = ? WHERE id = ?", (_shift_month(from_month, -1), cur["id"]))
        return c.execute("INSERT INTO recurring (description, amount, kind, category, day_of_month, start_month, wallet_id) "
                         "VALUES (?, ?, 'gelir', ?, ?, ?, ?)",
                         (f"{wallet_name} yüklemesi", amount, WALLET_INCOME_CATEGORY, day, from_month, wid)).lastrowid


def stop_wallet_schedule(wid: int, last_month: str | None) -> bool:
    """last_month: son yüklemenin dönemi ("bu ay son" = bu dönem, "durdur" = önceki dönem); None = devam ettir."""
    with connect() as c:
        rec = c.execute("SELECT * FROM recurring WHERE wallet_id = ? ORDER BY id DESC LIMIT 1", (wid,)).fetchone()
        if not rec:
            return False
        if last_month is not None and last_month < rec["start_month"]:
            last_month = _shift_month(rec["start_month"], -1)  # hiç yüklenmeden durduruldu
        c.execute("UPDATE recurring SET end_month = ? WHERE id = ?", (last_month, rec["id"]))
        return True


def recurring_done(rid: int, month: str) -> bool:
    with connect() as c:
        return bool(c.execute("SELECT 1 FROM entries WHERE recurring_id = ? AND month = ?", (rid, month)).fetchone())


def auto_load_wallets(today) -> int:
    """Kartlara aylık yükleme günü geldiyse kendiliğinden gerçekleşir (onay beklemez)."""
    n = 0
    with connect() as c:
        recs = rows(c.execute("SELECT * FROM recurring WHERE wallet_id IS NOT NULL"))
    month = period_of(today)
    for r in recs:
        for m in sorted({_shift_month(month, -1), month}):  # bir önceki dönem kaçırılmış olabilir
            if m < r["start_month"] or (r["end_month"] and m > r["end_month"]):
                continue
            when = recurring_due(r, m)
            if when > today.isoformat():
                continue
            with connect() as c:
                if c.execute("SELECT 1 FROM entries WHERE recurring_id = ? AND month = ?", (r["id"], m)).fetchone():
                    continue
            create_entry({"entry_date": when, "month": m, "description": r["description"], "amount": planned_amount(r, m),
                          "kind": "gelir", "category": r["category"], "recurring_id": r["id"], "skipped": 0,
                          "wallet_id": r["wallet_id"], "note": "Otomatik yükleme"})
            n += 1
    return n


def imported_bank_names() -> list[str]:
    """Hesap dökümü yüklenmiş bankalar (bakiyesi kaydedilmemiş olsa da): virman ve kart ödemesi kayıtlarından."""
    with connect() as c:
        return [r[0] for r in c.execute(
            "SELECT DISTINCT account FROM own_transfers WHERE COALESCE(account, '') <> '' "
            "UNION SELECT DISTINCT account FROM card_payments WHERE COALESCE(account, '') <> ''")]


def set_debt_payment_account(payment_id: int, account_id: int | None) -> bool:
    with connect() as c:
        return c.execute("UPDATE debt_payments SET account_id = ? WHERE id = ?", (account_id, payment_id)).rowcount > 0


def entry_to_opening_balance(entry_id: int, account_id: int) -> str:
    """Yanlışlıkla gelir girilmiş başlangıç bakiyesi → hesabın o tarihteki bakiyesi; gelir kaydı silinir.
    Hesabın daha yeni bir çapası (ör. döküm bakiyesi) varsa o doğrudur: kayıt yalnızca silinir."""
    with connect() as c:
        e = c.execute("SELECT * FROM entries WHERE id = ?", (entry_id,)).fetchone()
        a = c.execute("SELECT * FROM accounts WHERE id = ? AND kind <> 'kart'", (account_id,)).fetchone()
        if not e or not a or e["kind"] != "gelir":
            raise ValueError("Gelir kaydı ya da hesap bulunamadı")
        if a["as_of"] and a["as_of"] > e["entry_date"]:
            c.execute("DELETE FROM entries WHERE id = ?", (entry_id,))
            return f"{a['name']} bakiyesi {a['as_of']} tarihli daha yeni bilgiden geliyor; kayıt gelirden çıkarıldı"
        same = a["as_of"] == e["entry_date"]
        c.execute("UPDATE accounts SET balance = ?, as_of = ?, anchor_entry_id = 0, source = 'elle', updated_at = CURRENT_TIMESTAMP, "
                  f"{ANCHOR_SET} WHERE id = ?", (round((a["balance"] if same else 0) + e["amount"], 2), e["entry_date"], account_id))
        c.execute("DELETE FROM entries WHERE id = ?", (entry_id,))
        return f"{a['name']} başlangıç bakiyesi {e['entry_date']} itibarıyla kaydedildi; gelirden çıkarıldı"
