"""GET /api/accounts bakiyenin girildiği günü (as_of) döndürür.

İstemci "Bu para hangi hesaba girdi?" ve "o bakiyede zaten var mı?" sorularını yalnız bakiye günü bilinen hesaplar
için sorar. Alan yanıtta yokken sorular canlıda hiç çıkmıyordu (istemci testleri alanı sahte yanıtla veriyordu).
Tutarlar uydurmadır."""


def test_accounts_list_has_as_of(client):
    r = client.post("/api/accounts", json={"name": "Örnek Vadesiz", "kind": "banka", "balance": 12500.0, "as_of": "2026-11-05"})
    assert r.status_code == 200, r.text
    accs = client.get("/api/accounts").json()["accounts"]
    a = next(x for x in accs if x["name"] == "Örnek Vadesiz")
    assert a["as_of"] == "2026-11-05"
    assert a["current"] == 12500.0


def test_accounts_as_of_follows_balance_update(client):
    client.post("/api/accounts", json={"name": "Örnek Cüzdan", "kind": "nakit", "balance": 300.0, "as_of": "2026-11-05"})
    aid = next(x for x in client.get("/api/accounts").json()["accounts"] if x["name"] == "Örnek Cüzdan")["id"]
    assert client.patch(f"/api/accounts/{aid}", json={"balance": 450.0, "as_of": "2026-11-20"}).status_code == 200
    a = next(x for x in client.get("/api/accounts").json()["accounts"] if x["id"] == aid)
    assert a["as_of"] == "2026-11-20"
