import json
import os
import threading
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

import arayuz
from config import DEFAULTS


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "ev"))  # gerçek İndirilenler'e hiç dokunulmasın
    monkeypatch.setenv("HOME", str(tmp_path / "ev"))
    demos, clips, web = tmp_path / "indirilenler", tmp_path / "klipler", tmp_path / "web"
    for d in (demos, clips, web):
        d.mkdir()
    monkeypatch.setattr(arayuz, "UPLOADS", tmp_path / "demos")
    monkeypatch.setattr(arayuz, "WEB", web)
    (web / "index.html").write_text("<h1>ok</h1>", encoding="utf-8")
    # canli_klasoru: canli.bat açıkken gerçek kayitlar/ klasöründe kayıt olabilir; testler ona bakmasın
    cfg = {**DEFAULTS, "demo_klasorleri": [str(demos)], "cikti_klasoru": str(clips),
           "canli_klasoru": str(tmp_path / "kayitlar")}
    a = arayuz.App(cfg)
    a.out_dir = clips
    a.kilit, a.oto_dosya = tmp_path / "kayit.kilit", tmp_path / "otomatik.json"
    return a, demos, clips


@pytest.fixture
def server(app):
    a = app[0]
    srv = ThreadingHTTPServer(("127.0.0.1", 0), arayuz.make_handler(a))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}", app
    srv.shutdown()


def test_demo_id_strips_archive_suffix():
    assert arayuz.demo_id(arayuz.Path("1-abc-1-1.dem.zst")) == "1-abc-1-1"
    assert arayuz.match_code("1-59cf10f2-9122-1-1") == "59cf10f2"


def test_list_prefers_dem_and_counts_clips(app):
    a, demos, clips = app
    (demos / "1-aaaa1111-x-1-1.dem.zst").write_bytes(b"z")
    (demos / "1-aaaa1111-x-1-1.dem").write_bytes(b"d" * 10)
    (demos / "notlar.txt").write_bytes(b"n")
    (clips / "anubis_aaaa1111_R05_2K.mp4").write_bytes(b"v")
    (clips / "cache_bbbb2222_R01_2K.mp4").write_bytes(b"v")
    rows = a.list_demos()
    assert [(r["id"], r["ad"], r["klip_sayisi"], r["analiz_edildi"]) for r in rows] == [
        ("1-aaaa1111-x-1-1", "1-aaaa1111-x-1-1.dem", 1, False)]


def test_clip_served_with_range(server):
    url, (_, _, clips) = server
    (clips / "a_R01.mp4").write_bytes(bytes(range(100)))
    req = urllib.request.Request(url + "/klip/a_R01.mp4", headers={"Range": "bytes=10-19"})
    with urllib.request.urlopen(req) as r:
        assert r.status == 206
        assert r.headers["Content-Range"] == "bytes 10-19/100"
        assert r.read() == bytes(range(10, 20))


def test_static_and_path_escape(server):
    url, _ = server
    with urllib.request.urlopen(url + "/") as r:
        assert b"ok" in r.read()
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(url + "/klip/..%2F..%2Fsecret.txt")
    assert e.value.code == 404


def test_upload_writes_file(server):
    url, (a, _, _) = server
    req = urllib.request.Request(url + "/api/yukle", data=b"x" * 3000, method="POST",
                                 headers={"X-Dosya-Adi": "mac%201.dem"})
    with urllib.request.urlopen(req) as r:
        assert json.loads(r.read()) == {"id": "mac 1"}
    assert (arayuz.UPLOADS / "mac 1.dem").read_bytes() == b"x" * 3000


def test_upload_rejects_other_files(server):
    url, _ = server
    req = urllib.request.Request(url + "/api/yukle", data=b"x", method="POST", headers={"X-Dosya-Adi": "virus.exe"})
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(req)
    assert e.value.code == 400 and "yüklenebilir" in json.loads(e.value.read())["hata"]


def test_unknown_demo_is_404_json(server):
    url, _ = server
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(url + "/api/demo/yok/klipler")
    assert e.value.code == 404 and "hata" in json.loads(e.value.read())


def post_json(url, obj):
    req = urllib.request.Request(url, data=json.dumps(obj).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req) as r:
        return r.status, json.loads(r.read())


def post_error(url, obj):
    with pytest.raises(urllib.error.HTTPError) as e:
        post_json(url, obj)
    return e.value.code, json.loads(e.value.read())


@pytest.fixture
def fake_ffmpeg(monkeypatch, tmp_path):
    """ffmpeg yerine: concat listesindeki dosyaları bayt bayt birleştirir."""
    calls = []

    def run(cmd, check=False, **kw):
        lst = arayuz.Path(cmd[cmd.index("-i") + 1])
        files = [ln[len("file '"):-1] for ln in lst.read_text(encoding="utf-8").splitlines()]
        out = arayuz.Path(cmd[-1])
        out.write_bytes(b"".join(arayuz.Path(f).read_bytes() for f in files))
        calls.append({"liste": [arayuz.Path(f).name for f in files], "cikti": out.name})

    exe = tmp_path / "ffmpeg.exe"
    exe.write_bytes(b"")
    monkeypatch.setattr(arayuz, "find_ffmpeg", lambda override="": exe)
    monkeypatch.setattr(arayuz.render.subprocess, "run", run)
    return calls


def test_best_clips_endpoint(server):
    url, (a, demos, clips) = server
    (demos / "1-a95f6ac2-x-1-1.dem").write_bytes(b"d")
    (demos / "1-a95f6ac2-x-1-1.highlights.json").write_text(json.dumps(
        [{"round": 9, "score": 21.0, "labels": ["3K", "3 HS"], "weapons": ["m4a1"]}]), encoding="utf-8")
    (clips / "dust2_a95f6ac2_R09_3K_3-HS_m4a1.mp4").write_bytes(b"a")
    (clips / "anubis_e3c103b2_R11_1v3clutch_4K_hegrenade_m4a1_silencer.mp4").write_bytes(b"b")
    (clips / "montaj.mp4").write_bytes(b"m")
    with urllib.request.urlopen(url + "/api/en-iyi") as r:
        data = json.loads(r.read())
    assert data["montaj"] is None
    assert [(c["ad"], c["skor"], c["tahmini"], c["demo"]) for c in data["klipler"]] == [
        ("dust2_a95f6ac2_R09_3K_3-HS_m4a1.mp4", 21.0, False, "1-a95f6ac2-x-1-1"),
        ("anubis_e3c103b2_R11_1v3clutch_4K_hegrenade_m4a1_silencer.mp4", 17.0, True, None)]
    assert set(data["klipler"][1]) == {"ad", "klip", "harita", "kod", "round", "etiketler", "silahlar", "skor",
                                       "tahmini", "demo", "tarih", "boyut_mb", "oyuncu", "oyuncu_ad"}


def test_best_montage_builds_in_score_order(server, fake_ffmpeg):
    url, (a, _, clips) = server
    (clips / "dust2_a95f6ac2_R05_2K_m4a1.mp4").write_bytes(b"2K|")
    (clips / "dust2_a95f6ac2_R09_3K_3-HS_m4a1.mp4").write_bytes(b"3K|")
    (clips / "anubis_e3c103b2_R11_1v3clutch_4K_hegrenade_m4a1_silencer.mp4").write_bytes(b"clutch|")
    (clips / "en_iyi_montaj.mp4").write_bytes(b"eski")
    status, data = post_json(url + "/api/en-iyi/montaj", {"adet": 2})
    assert status == 200
    assert (data["klip"], data["adet"]) == ("/klip/en_iyi_montaj.mp4", 2)
    assert set(data) == {"klip", "adet", "oyuncu", "boyut_mb", "tarih"}
    assert fake_ffmpeg == [{"liste": ["anubis_e3c103b2_R11_1v3clutch_4K_hegrenade_m4a1_silencer.mp4",
                                      "dust2_a95f6ac2_R09_3K_3-HS_m4a1.mp4"], "cikti": "en_iyi_montaj.part.mp4"}]
    assert (clips / "en_iyi_montaj.mp4").read_bytes() == b"clutch|3K|"
    assert sorted(p.name for p in clips.iterdir() if not p.name.startswith(("dust2", "anubis"))) == [
        "en_iyi_montaj.json", "en_iyi_montaj.mp4"]  # geçici liste ve .part kalmadı
    with urllib.request.urlopen(url + "/api/en-iyi") as r:
        listed = json.loads(r.read())
    assert listed["montaj"]["adet"] == 2 and len(listed["klipler"]) == 3  # montaj listeye girmez
    status, data = post_json(url + "/api/en-iyi/montaj", {})  # varsayılan 10, olan kadar
    assert data["adet"] == 3


@pytest.mark.parametrize("body", [{"adet": 0}, {"adet": 51}, {"adet": "x"}])
def test_best_montage_bad_count(server, fake_ffmpeg, body):
    url, _ = server
    code, data = post_error(url + "/api/en-iyi/montaj", body)
    assert code == 400 and "adet" in data["hata"]


def test_best_montage_without_clips_or_ffmpeg(server, fake_ffmpeg, monkeypatch):
    url, (_, _, clips) = server
    code, data = post_error(url + "/api/en-iyi/montaj", {"adet": 3})
    assert code == 409 and "klip yok" in data["hata"]
    (clips / "dust2_a95f6ac2_R05_2K_m4a1.mp4").write_bytes(b"v")
    monkeypatch.setattr(arayuz, "find_ffmpeg", lambda override="": None)
    code, data = post_error(url + "/api/en-iyi/montaj", {"adet": 3})
    assert code == 409 and "ffmpeg" in data["hata"]
    assert not fake_ffmpeg


def test_best_montage_busy(server, fake_ffmpeg):
    url, (a, _, clips) = server
    (clips / "dust2_a95f6ac2_R05_2K_m4a1.mp4").write_bytes(b"v")
    a.montage_lock.acquire()
    try:
        code, data = post_error(url + "/api/en-iyi/montaj", {"adet": 3})
    finally:
        a.montage_lock.release()
    assert code == 409 and data["hata"] == "Montaj sürüyor."


def send_settings(url, data):
    req = urllib.request.Request(url, data=json.dumps(data).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_settings_get_and_save(server, tmp_path):
    url, (a, demos, _) = server
    a.settings_path = tmp_path / "ayarlar.json"
    with urllib.request.urlopen(url + "/api/ayarlar") as r:
        got = json.loads(r.read())
    assert got["ayarlar"]["oyuncu"] == DEFAULTS["oyuncu"] and got["varsayilan"] == DEFAULTS

    # oyuncu değişince o demonun önbellekleri silinir, diğer dosyalar kalır
    (demos / "1-aaaa1111-x-1-1.dem").write_bytes(b"d")
    for ext in (".highlights.json", ".highlights.76561198000000002.json", ".stats.json"):
        (demos / f"1-aaaa1111-x-1-1{ext}").write_text("[]", encoding="utf-8")
    (demos / "1-bbbb-x-1-1.highlights.7656.json").write_text("[]", encoding="utf-8")  # demosu yok: dokunulmaz
    new_out = tmp_path / "yeni_klipler"
    status, body = send_settings(url + "/api/ayarlar", {"oyuncu": "baskasi", "once_sn": 4, "cikti_klasoru": str(new_out)})
    assert status == 200, body
    assert body["ayarlar"]["oyuncu"] == "baskasi" and body["yeniden_analiz"] == 1
    assert json.loads(a.settings_path.read_text(encoding="utf-8"))["once_sn"] == 4
    assert a.cfg["oyuncu"] == "baskasi" and a.out_dir == new_out.resolve()
    assert not (demos / "1-aaaa1111-x-1-1.stats.json").exists()
    assert not (demos / "1-aaaa1111-x-1-1.highlights.76561198000000002.json").exists()  # diğer oyuncunun listesi
    assert (demos / "1-bbbb-x-1-1.highlights.7656.json").exists()
    assert (demos / "1-aaaa1111-x-1-1.dem").exists()

    # yalnız montaj değişince önbelleğe dokunulmaz
    (demos / "1-aaaa1111-x-1-1.highlights.json").write_text("[]", encoding="utf-8")
    status, body = send_settings(url + "/api/ayarlar", {"montaj": False})
    assert status == 200 and body["yeniden_analiz"] == 0
    assert (demos / "1-aaaa1111-x-1-1.highlights.json").exists()


def test_settings_rejects_invalid_without_writing(server, tmp_path):
    url, (a, _, _) = server
    a.settings_path = tmp_path / "ayarlar.json"
    status, body = send_settings(url + "/api/ayarlar", {"oyuncu": "", "min_skor": -1, "yok": 1})
    assert status == 400
    assert set(body["alanlar"]) == {"oyuncu", "min_skor", "yok"}
    assert not a.settings_path.exists()
    assert a.cfg["oyuncu"] == DEFAULTS["oyuncu"]


def test_settings_bad_json(server, tmp_path):
    url, (a, _, _) = server
    a.settings_path = tmp_path / "ayarlar.json"
    req = urllib.request.Request(url + "/api/ayarlar", data=b"{bozuk", method="POST",
                                 headers={"Content-Type": "application/json"})
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(req)
    assert e.value.code == 400


def test_otomatik_kuyruk_ozeti(server):
    url, (a, demos, _) = server
    with urllib.request.urlopen(url + "/api/otomatik") as r:
        assert json.loads(r.read())["calisiyor"] is False
    (demos / "1-aaaa1111-x-1-1.dem").write_bytes(b"d")
    arayuz.otomatik.Kuyruk(a.oto_dosya).ekle(demos / "1-aaaa1111-x-1-1.dem")
    with urllib.request.urlopen(url + "/api/otomatik") as r:
        data = json.loads(r.read())
    assert data["bekleyen"] == 1 and data["kuyruk"][0]["id"] == "1-aaaa1111-x-1-1"


def test_kuyruk_kaydederken_arayuz_kayit_baslatmaz(server, monkeypatch):
    url, (a, demos, _) = server
    (demos / "1-aaaa1111-x-1-1.dem").write_bytes(b"d")
    monkeypatch.setattr(arayuz, "preflight", lambda *a, **k: pytest.fail("ön kontrole gelmemeli"))
    with arayuz.otomatik.kayit_kilidi(a.kilit):
        code, data = post_error(url + "/api/demo/1-aaaa1111-x-1-1/kaydet", {"en_iyi": 3})
    assert code == 409 and "Otomatik kuyruk" in data["hata"]


@pytest.fixture
def fake_share(monkeypatch):
    """paylas.make_share_video yerine: seçenekleri kaydeder, küçük bir dosya yazar."""
    calls = []

    def make(rows, clip_dir, out, ffmpeg, opts, player, stats=None, **kw):
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"x" * 2048)
        calls.append({"klipler": [r["ad"] for r in rows], "cikti": out.name, "opts": opts, "oyuncu": player,
                      "stats": sorted(stats or {})})
        return out

    monkeypatch.setattr(arayuz.paylas, "make_share_video", make)
    return calls


def test_share_montage_uses_new_fields(server, fake_ffmpeg, fake_share):
    url, (a, demos, clips) = server
    (demos / "1-a95f6ac2-x-1-1.dem").write_bytes(b"d")
    (demos / "1-a95f6ac2-x-1-1.stats.json").write_text(json.dumps({"harita": "de_dust2"}), encoding="utf-8")
    (clips / "dust2_a95f6ac2_R05_2K_m4a1.mp4").write_bytes(b"2K|")
    (clips / "dust2_a95f6ac2_R09_3K_3-HS_m4a1.mp4").write_bytes(b"3K|")
    status, data = post_json(url + "/api/en-iyi/montaj", {"adet": 1, "dikey": True, "yerlesim": "kirp",
                                                           "kalite": "1440p", "hedef_mb": 40})
    assert status == 200 and not fake_ffmpeg  # eski hızlı montaj çalışmadı
    assert data["klip"] == "/klip/paylasim/en_iyi_dikey.mp4" and data["adet"] == 1 and data["dikey"] is True
    [call] = fake_share
    assert call["klipler"] == ["dust2_a95f6ac2_R09_3K_3-HS_m4a1.mp4"] and call["stats"] == ["a95f6ac2"]
    o = call["opts"]
    assert (o.dikey, o.yerlesim, o.kalite, o.hedef_mb, o.kart, o.etiket) == (True, "kirp", "1440p", 40, True, True)
    assert json.loads((clips / "paylasim" / "en_iyi_dikey.json").read_text(encoding="utf-8"))["adet"] == 1
    with urllib.request.urlopen(url + "/api/en-iyi") as r:
        listed = json.loads(r.read())
    assert [p["klip"] for p in listed["paylasim"]] == ["/klip/paylasim/en_iyi_dikey.mp4"]
    assert listed["montaj"] is None and len(listed["klipler"]) == 2  # paylaşım videosu listeye girmez
    with urllib.request.urlopen(url + "/klip/paylasim/en_iyi_dikey.mp4") as r:
        assert r.read() == b"x" * 2048


def test_share_montage_bad_option(server, fake_ffmpeg, fake_share):
    url, (_, _, clips) = server
    (clips / "dust2_a95f6ac2_R05_2K_m4a1.mp4").write_bytes(b"v")
    code, data = post_error(url + "/api/en-iyi/montaj", {"adet": 2, "kalite": "8k"})
    assert code == 400 and "kalite" in data["hata"]
    code, data = post_error(url + "/api/en-iyi/montaj", {"adet": 2, "muzik": "yok.mp3"})
    assert code == 400 and "Müzik" in data["hata"]
    assert not fake_share and not fake_ffmpeg


def test_plain_montage_unchanged_without_share_fields(server, fake_ffmpeg, fake_share):
    url, (_, _, clips) = server
    (clips / "dust2_a95f6ac2_R05_2K_m4a1.mp4").write_bytes(b"v")
    status, data = post_json(url + "/api/en-iyi/montaj", {"adet": 2})
    assert data["klip"] == "/klip/en_iyi_montaj.mp4" and fake_ffmpeg and not fake_share


def test_old_stats_json_is_served_and_can_be_recomputed(server, monkeypatch):
    import stats as st

    url, (a, demos, _) = server
    did = "1-cccc3333-x-1-1"
    (demos / f"{did}.dem").write_bytes(b"d")
    old = {"harita": "de_dust2", "takimlar": []}  # derin analizi olmayan eski json
    (demos / f"{did}.stats.json").write_text(json.dumps(old), encoding="utf-8")
    os.utime(demos / f"{did}.dem", (1_000_000, 1_000_000))  # json demodan yeni olsun
    calls = []
    monkeypatch.setattr(st, "match_stats", lambda demo, player: calls.append(demo) or {**old, "derin": {"surum": 1}})
    with urllib.request.urlopen(url + f"/api/demo/{did}") as r:
        assert "derin" not in json.loads(r.read()) and not calls
    status, body = post_json(url + f"/api/demo/{did}/yeniden-hesapla", {})
    assert status == 200 and body["derin"] == {"surum": 1} and len(calls) == 1
    saved = json.loads((demos / f"{did}.stats.json").read_text(encoding="utf-8"))
    assert saved["derin"] == {"surum": 1}


# --- başka siteden gelen istekler ---

@pytest.mark.parametrize("rel,ok", [
    ("a.mp4", True), ("alt/a.mp4", True), ("//saldirgan/pay/x.mp4", False), (r"\\saldirgan\pay\x.mp4", False),
    ("C:/Windows/win.ini", False), ("../gizli.txt", False), ("a/../../b", False), ("", False)])
def test_safe_relative(rel, ok):
    assert arayuz.safe_relative(rel) is ok


@pytest.mark.parametrize("yol", ["/klip///saldirgan/pay/x.mp4", "/klip/%5c%5csaldirgan%5cpay%5cx.mp4",
                                 "/%5c%5csaldirgan%5cpay%5cx.js"])
def test_unc_yolu_diske_dokunmadan_reddedilir(server, monkeypatch, yol):
    url, _ = server
    dokunulan = []
    monkeypatch.setattr(arayuz.Path, "resolve", lambda self, *a: dokunulan.append(self) or self)
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(url + yol)
    assert e.value.code == 404
    assert not any(str(p).startswith(("\\\\", "//")) for p in dokunulan)


def istek(url, method="GET", headers=None, data=None):
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


def test_baska_host_adi_reddedilir(server):
    url, _ = server
    assert istek(url + "/api/demolar", headers={"Host": "saldirgan.example:80"}) == 403
    port = url.rsplit(":", 1)[1]
    assert istek(url + "/api/demolar", headers={"Host": f"localhost:{port}"}) == 200


def test_baska_siteden_post_reddedilir(server, tmp_path):
    url, (a, _, _) = server
    a.settings_path = tmp_path / "ayarlar.json"
    govde = json.dumps({"montaj": False}).encode()
    json_basligi = {"Content-Type": "application/json"}
    assert istek(url + "/api/ayarlar", "POST", {**json_basligi, "Origin": "https://saldirgan.example"}, govde) == 403
    assert istek(url + "/api/ayarlar", "POST", {"Content-Type": "text/plain"}, govde) == 415
    assert not a.settings_path.exists()
    assert istek(url + "/api/ayarlar", "POST", {**json_basligi, "Origin": url}, govde) == 200


def test_gecersiz_content_length(server):
    url, _ = server
    req = urllib.request.Request(url + "/api/ayarlar", data=b"{}", method="POST",
                                 headers={"Content-Type": "application/json"})
    req.add_unredirected_header("Content-Length", "abc")
    try:
        urllib.request.urlopen(req)
        kod = 200
    except urllib.error.HTTPError as e:
        kod = e.code
    assert kod == 400


# --- kayıt durdurma, önbellekler, yükleme ---

def test_kayit_durdurma(server, monkeypatch):
    url, (a, _, _) = server
    oldurulen = []
    monkeypatch.setattr(arayuz.render, "kill_tree", oldurulen.append)
    assert post_error(url + "/api/demo/d1/durdur", {})[0] == 409  # süren kayıt yok
    a.job = {"durum": "calisiyor", "mesaj": "", "satirlar": [], "demo": "d1"}
    a.proc = type("Surec", (), {"pid": 4242})()
    assert post_error(url + "/api/demo/baska/durdur", {})[0] == 409  # başka demonun kaydı sürüyor
    assert post_json(url + "/api/demo/d1/durdur", {}) == (200, {"durum": "durduruluyor"})
    assert oldurulen == [4242] and a.stop_requested


def test_durdurulan_kayit_mesaji(app, monkeypatch, tmp_path):
    a, demos, _ = app

    class Surec:
        pid, returncode, stdout = 7, 1, iter(["[csdm] kayıt\n"])

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    oldurulen = []
    monkeypatch.setattr(arayuz.subprocess, "Popen", lambda *a, **k: Surec())
    monkeypatch.setattr(arayuz.render, "kill_tree", oldurulen.append)
    a.job = {"durum": "calisiyor", "mesaj": "", "satirlar": [], "demo": "d1"}
    a.stop_requested = True  # durdur, süreç açılmadan geldi
    a._record(tmp_path / "d1.dem", 3)
    assert oldurulen == [7] and a.proc is None
    assert a.job["durum"] == "hata" and "durduruldu" in a.job["mesaj"]


def test_beklenmeyen_hata_isi_takili_birakmaz(app, monkeypatch, tmp_path):
    a, _, _ = app
    monkeypatch.setattr(arayuz.subprocess, "Popen", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("bozuk")))
    a.job = {"durum": "calisiyor", "mesaj": "", "satirlar": [], "demo": "d1"}
    a._record(tmp_path / "d1.dem", 3)
    assert a.job["durum"] == "hata" and "bozuk" in a.job["mesaj"]


def test_demo_klasoru_degismedikce_yeniden_taranmaz(app, monkeypatch):
    a, demos, _ = app
    (demos / "1-aaaa-x-1-1.dem").write_bytes(b"d")
    assert list(a.demos()) == ["1-aaaa-x-1-1"]
    taranan = []
    gercek = arayuz.Path.iterdir
    monkeypatch.setattr(arayuz.Path, "iterdir", lambda self: taranan.append(self) or gercek(self))
    assert list(a.demos()) == ["1-aaaa-x-1-1"] and taranan == []  # önbellekten
    (demos / "1-bbbb-x-1-1.dem").write_bytes(b"d")
    os.utime(demos, (os.path.getmtime(demos) + 5,) * 2)  # klasör zamanı her dosya sisteminde hemen değişmeyebilir
    assert sorted(a.demos()) == ["1-aaaa-x-1-1", "1-bbbb-x-1-1"] and taranan


def test_eski_istatistik_onbellegi_kullanilmaz(app):
    a, demos, _ = app
    demo = demos / "1-aaaa-x-1-1.dem"
    demo.write_bytes(b"d")
    st = demos / "1-aaaa-x-1-1.stats.json"
    st.write_text(json.dumps({"harita": "de_x"}), encoding="utf-8")
    t = os.path.getmtime(demo)
    os.utime(st, (t + 5, t + 5))
    assert a.cached_stats(demo) == {"harita": "de_x"}
    os.utime(st, (t - 5, t - 5))  # demo aynı adla yeniden yüklendi
    assert a.cached_stats(demo) is None


def test_herkes_onbellegi_varsayilan_oyuncu_yokken_de_kullanilir(app, monkeypatch):
    a, demos, _ = app
    did = "1-aaaa-x-1-1"
    demo = demos / f"{did}.dem"
    demo.write_bytes(b"d")
    t = os.path.getmtime(demo) + 5
    files = {demos / f"{did}.stats.json": {"oyuncular": [{"steamid": "11", "ad": "a"}, {"steamid": "22", "ad": "b"}]}}
    for sid, ad in (("11", "a"), ("22", "b")):
        files[demos / f"{did}.highlights.{sid}.json"] = {"oyuncu": ad, "steamid": sid, "highlights": []}
    for f, data in files.items():
        f.write_text(json.dumps(data), encoding="utf-8")
        os.utime(f, (t, t))
    monkeypatch.setattr(arayuz, "analyze_all", lambda *a, **k: pytest.fail("önbellek kullanılmalıydı"))
    res = a.everyone(did)
    assert sorted(r["steamid"] for r in res["oyuncular"]) == ["11", "22"]


def yukle(url, ad, govde):
    req = urllib.request.Request(url + "/api/yukle", data=govde, method="POST", headers={"X-Dosya-Adi": ad})
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_ayni_adla_yukleme(server):
    url, _ = server
    assert yukle(url, "m.dem", b"x" * 10)[0] == 200
    assert yukle(url, "m.dem", b"x" * 10) == (200, {"id": "m", "zaten_var": True})  # aynı dosya yeniden
    for govde in (b"y" * 10, b"z" * 20):  # aynı boyutta ya da farklı boyutta başka içerik
        kod, yanit = yukle(url, "m.dem", govde)
        assert kod == 409 and "zaten var" in yanit["hata"]
    assert (arayuz.UPLOADS / "m.dem").read_bytes() == b"x" * 10
    assert not list(arayuz.UPLOADS.glob("*.part"))


def test_reddedilen_buyuk_yuklemenin_govdesi_okunur(server):
    url, _ = server
    kod, yanit = yukle(url, "virus.exe", b"x" * (3 * 1024 * 1024))
    assert kod == 400 and "yüklenebilir" in yanit["hata"]


def test_kopan_yukleme_yarim_dosya_birakmaz(app):
    a, _, _ = app

    class Kopan:
        def __init__(self):
            self.n = 0

        def read(self, k):
            self.n += 1
            if self.n > 1:
                raise ConnectionResetError("tarayıcı iptal etti")
            return b"x" * k

    with pytest.raises(ConnectionResetError):
        a.upload("b.dem", 5 * arayuz.CHUNK, Kopan())
    assert not list(arayuz.UPLOADS.glob("*.part")) and not (arayuz.UPLOADS / "b.dem").exists()


def test_yukleme_adinda_iki_nokta_reddedilir(server):
    url, _ = server
    assert yukle(url, "a.dem%3Ab.dem", b"x")[0] == 400


def test_ornek_veri_gomulu_kopyayla_ayni():
    """js/ornek.js'teki gömülü kopya (index.html çift tıklanınca kullanılır) ornek.json'la aynı kalmalı."""
    web = arayuz.ROOT / "arayuz"
    satir = (web / "js" / "ornek.js").read_text(encoding="utf-8").split("/*ORNEK_BASLA*/", 1)[1].split("/*ORNEK_BITIR*/", 1)[0]
    assert json.loads(satir) == json.loads((web / "ornek.json").read_text(encoding="utf-8"))


# --- canlı kayıttan kesim (CS2 açılmadan) ---

DID = "1-aaaa1111-x-1-1"


@pytest.fixture
def live(app, monkeypatch, tmp_path):
    """Demoya uyan sahte canlı kayıt; eşleme kaç kez çağrıldı sayılır."""
    a, demos, _ = app
    (demos / f"{DID}.dem").write_bytes(b"d")
    folder = tmp_path / "kayitlar"
    folder.mkdir()
    a.cfg["canli_klasoru"] = str(folder)
    calls = []

    def eslesen(demo, klasor):
        calls.append(demo)
        return {"kayit": folder / "20261127-210000_de_inferno.json", "video": "20261127-210000_de_inferno.mkv",
                "harita": "de_inferno", "roundlar": 19, "fark": 0.12}

    monkeypatch.setattr(arayuz.canli, "eslesen_kayit", eslesen)
    monkeypatch.setattr(a, "player_highlights", lambda did, who=None: {
        "steamid": "765", "ad": "ben", "varsayilan": who is None, "highlights": []})
    return a, calls


def test_klipler_canli_kaydi_gosterir_ve_onbellekte_tutar(live):
    a, calls = live
    info = a.clips(DID)["canli"]
    assert info["video"] == "20261127-210000_de_inferno.mkv" and info["roundlar"] == 19
    a.clips(DID)
    assert len(calls) == 1  # yoklama her 2 sn'de bir sorar: demo yeniden ayrıştırılmaz
    assert a.clips(DID, "baskasi")["canli"] is None  # kayıt yalnız kaydedenin gözünden


def test_canli_kayit_varsa_cs2_acmadan_keser(server, live, monkeypatch):
    url, _ = server
    a, _ = live
    monkeypatch.setattr(arayuz, "preflight", lambda *x, **k: pytest.fail("CS2 açılmayacak: ön kontrol gerekmez"))
    started = threading.Event()
    got = {}
    monkeypatch.setattr(a, "_record", lambda path, best, player=None, cmd=None: (got.update(cmd=cmd), started.set()))
    status, data = post_json(f"{url}/api/demo/{DID}/kaydet", {"en_iyi": 3})
    assert status == 200 and data["kaynak"] == "canli" and a.job["kaynak"] == "canli"
    assert started.wait(5)
    cmd = got["cmd"]
    assert cmd[1].endswith("canli.py") and cmd[cmd.index("kes") + 1].endswith(f"{DID}.dem")
    assert cmd[cmd.index("--kayit") + 1].endswith("20261127-210000_de_inferno.json") and cmd[-2:] == ["--en-iyi", "3"]


def test_cs2_secilirse_canli_kayit_kullanilmaz(server, live, monkeypatch):
    url, _ = server
    a, _ = live
    monkeypatch.setattr(arayuz, "find_csgo_dir", lambda: None)
    monkeypatch.setattr(arayuz, "preflight", lambda *x, **k: ({}, ["FACEIT açık."]))
    code, data = post_error(f"{url}/api/demo/{DID}/kaydet", {"en_iyi": 3, "kaynak": "cs2"})
    assert code == 409 and "başlayamaz" in data["hata"]


def test_canli_istenip_kayit_yoksa_409(server, app, monkeypatch):
    url, (a, demos, _) = server
    (demos / f"{DID}.dem").write_bytes(b"d")
    monkeypatch.setattr(arayuz.canli, "eslesen_kayit", lambda demo, klasor: None)
    code, data = post_error(f"{url}/api/demo/{DID}/kaydet", {"en_iyi": 3, "kaynak": "canli"})
    assert code == 409 and "canlı kayıt yok" in data["hata"]
    code, _ = post_error(f"{url}/api/demo/{DID}/kaydet", {"en_iyi": 3, "kaynak": "bilinmez"})
    assert code == 400
