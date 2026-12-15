"""Paylaşılan kart ekstresi / hesap dökümü "dekont" önerilmez (14.12 olayı): dökümün FAST satırları
"GÖNDEREN:…,ALICI:…" yazar, başlığında IBAN durur; sınıflandırıcı bunu havale dekontu sayıyor, istemci belgeyi
/api/dekont/parse'a yolluyor, o da okuyamıyordu. Gerçek dekontlar dekont kalır. Bütün ad, IBAN ve tutarlar uydurmadır."""
import pytest

from tests.conftest import FIXTURES
from tests.test_dekont import DEKONT
from tests.test_dekont_parse import _gemini, _no_ai, _pdf, _pdf_text
from tests.test_doc_read_incident import _clean, _places  # noqa: F401 - _clean fixture
from tests.test_doc_reads import _reads
from tests.test_plans import _user, hosted  # noqa: F401 - fixture

# hesap dökümü: başlıkta IBAN, hareket açıklamalarında gönderen / alıcı (katılım bankası düzeni)
DOKUM = """ÖRNEK KATILIM BANKASI A.Ş.
IBAN: TR11 0020 5000 0000 0000 0000 01
AYŞE ÖRNEK
DÖNEM: 01.11.2026 - 30.11.2026
HESAP ÖZETİ
İŞLEM REFERANS
AÇIKLAMA TUTAR BAKİYE
TARİHİ NO
DEVREDEN BAKİYE 12.500,00
03.11.2026 AB1C2 -1.250,00 11.250,00
GİDEN FAST-GÖNDEREN:AYŞE ÖRNEK,ALICI:ALİ ÖRNEK
05.11.2026 AB1C3 4.000,00 15.250,00
GELEN FAST-GÖNDEREN:MEHMET DENEME,ALICI:AYŞE ÖRNEK
09.11.2026 AB1C4 -320,50 14.929,50
GİDEN EFT-GÖNDEREN:AYŞE ÖRNEK,ALICI:ÖRNEK APARTMAN YÖNETİMİ
14.11.2026 AB1C5 -2.000,00 12.929,50
GİDEN HAVALE-GÖNDEREN:AYŞE ÖRNEK,ALICI:ZEYNEP DENEME
21.11.2026 AB1C6 750,00 13.679,50
GELEN FAST-GÖNDEREN:ALİ ÖRNEK,ALICI:AYŞE ÖRNEK
"""
# başlığı tanınmayan döküm: yalnız hareket tablosu ele verir (tarihle başlayan satırlar)
DOKUM_BASLIKSIZ = DOKUM.replace("HESAP ÖZETİ\n", "VADESİZ CARİ HESAP\n")
# tek hareketli döküm: tablo kısa, başlık ele verir
DOKUM_KISA = DOKUM.split("05.11.2026")[0]
# ilk 400 karakterde "DEKONT NO" sütunu olan, başlığı tanınmayan döküm (dekont.is_dekont başlığı dekont sanar)
DOKUM_DEKONT_NO = """ÖRNEK BANKASI A.Ş. VADESİZ MEVDUAT
IBAN TR22 0001 2000 0000 0000 0000 02
İŞLEM TARİHİ İŞLEM TUTARI BAKİYE AÇIKLAMA DEKONT NO
02.11.2026 -500,00 9.500,00 GİDEN FAST - ALİ ÖRNEK 00012345
04.11.2026 1.200,00 10.700,00 GELEN EFT - MEHMET DENEME 00012346
07.11.2026 -75,90 10.624,10 HAVALE - ZEYNEP DENEME 00012347
11.11.2026 -1.000,00 9.624,10 GİDEN FAST - ALİ ÖRNEK 00012348
18.11.2026 300,00 9.924,10 GELEN FAST - MEHMET DENEME 00012349
"""
# başlıksız gerçek dekont: gönderen + alıcı + IBAN, satır başında yalnız iki tarih
DEKONT_BASLIKSIZ = """ÖRNEK BANKASI A.Ş.
24.10.2026 15:22
GÖNDEREN : AYŞE ÖRNEK
GÖNDEREN IBAN : TR12 0001 2009 9990 0001 2345 67
ALICI : ALİ ÖRNEK
ALICI IBAN : TR99 0006 4000 0000 0000 0000 01
HESAP TÜRÜ : VADESİZ TL
İŞLEM TÜRÜ : GİDEN FAST
24.10.2026 VALÖR
TUTAR : 4.850,00 TL
"""


@pytest.mark.parametrize("text", [DOKUM, DOKUM_BASLIKSIZ, DOKUM_KISA, DOKUM_DEKONT_NO],
                         ids=["dokum", "basliksiz", "kisa", "dekont_no_sutunu"])
def test_statement_is_not_transfer(tmpdb, text):
    from app import dekont_parse

    assert not dekont_parse.is_transfer(text)
    assert dekont_parse.classify_text(text) != "dekont"


def test_statement_suggested_as_ekstre(tmpdb):
    from app import dekont_parse

    assert dekont_parse.classify_text(DOKUM) == "ekstre"
    assert dekont_parse.classify_text(DOKUM_KISA) == "ekstre"


@pytest.mark.parametrize("name", ["vakifbank_a.txt", "vakifbank_b.txt", "kuveytturk.txt"])
def test_card_statement_with_transfer_rows_stays_ekstre(tmpdb, name):
    """Kart ekstresinde havale / EFT ile yapılan ödeme satırları ve IBAN bilgisi de olur."""
    from app import dekont_parse

    text = (FIXTURES / name).read_text(encoding="utf-8")
    text += "\n20.10.2026 HAVALE/EFT İLE ÖDEME - GÖNDEREN: AYŞE ÖRNEK ALICI: ÖRNEK BANKASI IBAN TR00 +1.000,00\n"
    assert not dekont_parse.is_transfer(text)
    assert dekont_parse.classify_text(text) == "ekstre"


@pytest.mark.parametrize("text", [DEKONT, DEKONT_BASLIKSIZ], ids=["baslikli", "basliksiz"])
def test_real_dekont_still_dekont(tmpdb, text):
    from app import dekont_parse

    assert dekont_parse.is_transfer(text)
    assert dekont_parse.classify_text(text) == "dekont"


def test_classify_endpoint_statement(client, monkeypatch):
    _pdf_text(monkeypatch, DOKUM)
    assert _pdf(client, "/api/documents/classify", name="belge.pdf").json() == {"suggest": "ekstre"}
    _pdf_text(monkeypatch, DOKUM_BASLIKSIZ)
    assert _pdf(client, "/api/documents/classify", name="belge.pdf").json()["suggest"] != "dekont"
    _pdf_text(monkeypatch, DEKONT)
    assert _pdf(client, "/api/documents/classify", name="belge.pdf").json() == {"suggest": "dekont"}


# ---------------------------------------------------------------- ikinci savunma hattı: /api/dekont/parse

def test_dekont_parse_statement_points_to_right_path(client, monkeypatch):
    """Dekont diye gönderilen döküm: yapay zekâ yok, "okunamadı" yerine doğru yol; sorun kaydında tür uyuşmazlığı."""
    _pdf_text(monkeypatch, DOKUM)
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaTEST0000")
    _no_ai(monkeypatch)
    d = _pdf(client).json()
    assert d["type"] == "dekont" and d["unreadable"] is True and d["not_transfer"] is True and d["suggest"] == "ekstre"
    assert "hesap dökümü" in d["message"] and "okunamadı" not in d["message"] and "charged" not in d
    assert d["amount"] is None and d["source"] is None
    assert _places() == {"dekont/dekont/type_mismatch:ekstre"}


def test_dekont_parse_statement_not_charged(hosted, monkeypatch):  # noqa: F811
    c, _ = _user(hosted)
    _pdf_text(monkeypatch, DOKUM)
    _no_ai(monkeypatch)
    before = _reads(c)["reads"]["used"]
    d = _pdf(c).json()
    assert d["suggest"] == "ekstre" and "charged" not in d
    assert _reads(c)["reads"]["used"] == before


def test_dekont_parse_real_dekont_unchanged(client, monkeypatch):
    _pdf_text(monkeypatch)
    _no_ai(monkeypatch)
    d = _pdf(client).json()
    assert d["source"] == "metin" and d["amount"] == 4850.0 and "suggest" not in d and not d.get("unreadable")


def test_dekont_parse_unknown_text_still_goes_to_ai(client, monkeypatch):
    """Tanınmayan metin (ekstre olduğu kesin değil): eski davranış, yapay zekâ okur."""
    _pdf_text(monkeypatch, "Ornek Bankasi\nIslem bilgileri")
    calls = _gemini(monkeypatch, {"is_transfer": True, "amount": "1.250,00", "date": "2026-11-04",
                                  "sender_name": "MEHMET DENEME", "receiver_name": "AYŞE ÖRNEK"})
    d = _pdf(client).json()
    assert len(calls) == 1 and d["amount"] == 1250.0 and "suggest" not in d
