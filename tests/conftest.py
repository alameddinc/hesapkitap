"""Ortak test ayarları. Gerçek ekstre kullanılmaz: tests/fixtures/*.txt sahte ekstre metinleridir.

PDF yerine b"FIXTURE:<dosya>" baytları yüklenir; extract_text bunu fixture metnine çevirir.
"""
from pathlib import Path

import pytest

FIXTURES = Path(__file__).parent / "fixtures"


def pytest_configure(config):
    # uzun: zaman hızlandırmalı simülasyon (tests/simulasyon) ve çılgın testçilerin uzun turu (tests/cilgin). Varsayılan
    # koşuda da çalışır; hızlı koşu: -m "not uzun". Gece işi (.github/workflows/nightly.yml) ve scripts/deploy_gate.sh
    # yalnız bunları koşar: -m uzun
    config.addinivalue_line("markers", "uzun: uzun süren simülasyon / çılgın testçi turu (-m 'not uzun' ile atlanır)")


STATEMENTS = ["vakifbank_a.txt", "vakifbank_b.txt", "kuveytturk.txt"]


def fixture_bytes(name: str) -> bytes:
    return f"FIXTURE:{name}".encode()


@pytest.fixture(autouse=True)
def _fixture_pdfs(monkeypatch):
    import app.parsers as parsers

    real = parsers.extract_text

    def fake(data: bytes, password: str | None = None) -> str:
        name = data.removeprefix(b"%PDF-1.4\n")  # gelen posta testleri: PDF başlığıyla sarılmış fixture
        if name.startswith(b"FIXTURE:"):
            return (FIXTURES / name[8:].decode()).read_text(encoding="utf-8")
        return real(data, password)

    monkeypatch.setattr(parsers, "extract_text", fake)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)  # testler dışarıya istek atmaz
    for k in ("APP_PASSWORD", "SECRET_KEY", "TELEGRAM_BOT_TOKEN", "BACKUP_PASSPHRASE", "GEMINI_MODEL", "GEMINI_FALLBACK_MODEL",
              "MAIL_USER", "MAIL_PASSWORD", "MAIL_IMAP_HOST", "MAIL_SENDERS", "SMTP_HOST", "MAIL_FROM"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("JOBS_ENABLED", "0")
    monkeypatch.setenv("HESAPKITAP_GEMINI_SAME_RETRY_S", "0")  # aynı modelle tekrar kapalı (beklemesiz; ayrı testte açılır)
    # sosyal giriş nonce'u varsayılan zorunlu; eski testlerin sahte belgeleri nonce'suz: geçiş kipiyle koşar (zorunlu
    # davranış test_social.py'de ortam silinerek ayrıca denenir)
    monkeypatch.setenv("HESAPKITAP_SOCIAL_NONCE", "optional")
    monkeypatch.delenv("HESAPKITAP_CSP", raising=False)
    monkeypatch.delenv("WEB_CONCURRENCY", raising=False)
    monkeypatch.delenv("HESAPKITAP_IS_HUB", raising=False)
    from app import templates

    # şablon paylaşımı / topluluktan çekme ağa çıkmasın (ilgili testler kendi sahtesini kurar)
    monkeypatch.setattr(templates, "sync_community", lambda force=False: 0)
    monkeypatch.setattr(templates, "share_async", lambda spec: None)
    monkeypatch.setenv("HESAPKITAP_NO_AUTH", "1")  # test_auth bunu kendisi kaldırır
    from app import auth

    auth._account_fails.clear()  # hesap başı giriş sayacı süreç geneli; testler birbirini kilitlemesin
    auth._attempts.clear()  # IP başı deneme sayacı (S18) da
    from app import zakat

    # fiyat kaynağının negatif önbelleği süreç geneli (C5): bir testin "kaynak çöktü"sü ötekine geçmesin
    zakat._price_fail_until = 0.0
    zakat._yahoo_down_until = 0.0
    zakat._HIST_FAIL.clear()


@pytest.fixture(autouse=True)
def _isolated_db(tmp_path, monkeypatch):
    """Güvenlik ağı: hiçbir test geliştiricinin gerçek data/ekstre.db'sine dokunmasın; tmpdb kullanmayan test de
    boş, şeması kurulmuş geçici bir veritabanı görür (CI'daki temiz ortamla aynı)."""
    from app import db

    from app import system

    monkeypatch.setattr(system, "SYSTEM_DB", str(tmp_path / "system.db"))
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "isolated.db"))
    monkeypatch.setattr(db, "UPLOAD_DIR", str(tmp_path / "uploads"))
    monkeypatch.setattr(db, "BILL_DIR", str(tmp_path / "bills"))
    from app import textnorm

    textnorm.reload_gateways()  # onaylı ödeme aracısı listesi (system.db) önceki testten kalmasın
    db.init_db()


@pytest.fixture()
def dondur(monkeypatch):
    """dondur(gün): app.* modüllerinde date.today() o gün (tests/test_gercek_gun_tekrari.freeze). Sabit takvim tarihiyle
    kurulan test bununla koşar; yoksa ay / yıl dönünce kırılır (1 Aralık 2026: 19 test). Dondurmadan önce uygulama
    modülleri yüklenir (sonradan yüklenen modül gerçek saati görürdü). SQL'in CURRENT_TIMESTAMP'i dondurulmaz."""
    def _dondur(d):
        import app.api.main  # noqa: F401 - bütün app.* modülleri yüklensin
        from tests.test_gercek_gun_tekrari import freeze

        freeze(monkeypatch, d)
    return _dondur


@pytest.fixture()
def bugun_2026(dondur):
    """Bugün 1 Aralık 2026. Sabit 2026 tarihleriyle kurulmuş, saati hiç dondurmayan testler için: gerçek saatle
    ileride kırılırlardı (zekât yılı 21 Aralık 2026'da doluyor, 12 aylık pencereler Ocak / Şubat 2027'de kayıyor)."""
    from datetime import date

    dondur(date(2026, 12, 1))


@pytest.fixture()
def tmpdb(tmp_path, monkeypatch):
    from app import db

    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "t.db"))
    monkeypatch.setattr(db, "UPLOAD_DIR", str(tmp_path / "uploads"))
    monkeypatch.setattr(db, "BILL_DIR", str(tmp_path / "bills"))
    db.init_db()
    return db


@pytest.fixture()
def client(tmpdb):
    from fastapi.testclient import TestClient

    from app.api.main import app

    return TestClient(app)


@pytest.fixture()
def upload(client):
    """Sahte ekstreleri API üzerinden yükle."""
    def _upload(names=STATEMENTS):
        files = [("files", (n.replace(".txt", ".pdf"), fixture_bytes(n), "application/pdf")) for n in names]
        return client.post("/api/statements/upload", files=files).json()
    return _upload
