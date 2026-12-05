import io
import sys
import threading

import pytest

import oyunsesi
from oyunsesi import KARE, SesHatti

HIZ = 1000  # okunaklı sayılar: 1 ms = 1 örnek


def pcm(n: int, deger: int = 1) -> bytes:
    return bytes([deger]) * (n * KARE)


def test_ses_hatti_ardisik_paketler_boslugsuz():
    h = SesHatti(100.0, hiz=HIZ)
    assert h.paket(100.0, pcm(10)) == pcm(10)
    assert h.paket(100.010, pcm(10)) == pcm(10) and h.yazilan == 20


def test_ses_hatti_bosluga_sessizlik():
    h = SesHatti(100.0, hiz=HIZ)
    h.paket(100.0, pcm(10))
    out = h.paket(100.5, pcm(10))  # 490 ms boşluk (CS2 sessizdi)
    assert out == bytes(490 * KARE) + pcm(10) and h.yazilan == 510


def test_ses_hatti_kucuk_kayma_yok_sayilir():
    h = SesHatti(100.0, hiz=HIZ)
    h.paket(100.0, pcm(10))
    assert h.paket(100.015, pcm(10)) == pcm(10)  # 5 ms geç: tolerans içinde, ses kesilmez
    assert h.paket(100.015, pcm(10)) == pcm(10)  # 5 ms erken: yine olduğu gibi


def test_ses_hatti_yazilmis_ana_dusen_kisim_atilir():
    h = SesHatti(100.0, hiz=HIZ)
    h.doldur(101.1)  # paket gelmedi: 1 sn sessizlik yazıldı
    assert h.yazilan == 1000
    assert h.paket(100.95, pcm(100, 7)) == pcm(50, 7)  # ilk 50 ms zaten sessizlik olarak yazıldı
    assert h.paket(100.0, pcm(10)) == b""  # tamamen geçmişte


def test_ses_hatti_doldur_gercek_zamanin_gerisinde_kalir():
    h = SesHatti(100.0, hiz=HIZ)
    assert h.doldur(100.05) == b""  # gecikme payı (100 ms) dolmadı
    assert h.doldur(100.6) == bytes(500 * KARE)
    assert h.doldur(100.6) == b""


def test_oyun_pid(monkeypatch):
    cikti = '"cs2.exe","4242","Console","1","2.100.000 K"\n'
    monkeypatch.setattr(oyunsesi.subprocess, "run", lambda *a, **k: type("R", (), {"stdout": cikti})())
    assert oyunsesi.oyun_pid() == 4242
    monkeypatch.setattr(oyunsesi.subprocess, "run",
                        lambda *a, **k: type("R", (), {"stdout": "BİLGİ: Belirtilen ölçütlerle eşleşen görev yok.\n"})())
    assert oyunsesi.oyun_pid() is None


def test_oyun_sesini_ac_oyun_yoksa_hata(monkeypatch):
    monkeypatch.setattr(oyunsesi, "oyun_pid", lambda: None)
    with pytest.raises(OSError, match="cs2.exe çalışmıyor"):
        oyunsesi.oyun_sesini_ac()


class Akis(io.BytesIO):
    def close(self):
        self.kapandi = True


def test_yaz_sirayi_akisa_aktarir_ve_kapatir(monkeypatch):
    """Yakalama ile yazma ayrı: yakalanan sıraya, yazıcı akışa; durdur ikisini de bitirir, akış kapanır."""
    s = oyunsesi.OyunSesi(1)
    s.baslangic = 0.0
    paketler = iter([[(0.0, pcm(48))], [(0.001, pcm(48))]])
    monkeypatch.setattr(s, "_paketler", lambda: next(paketler, []))
    monkeypatch.setattr(s, "_kapat", lambda: None)
    beklendi = threading.Event()

    class Kernel:
        @staticmethod
        def WaitForSingleObject(olay, ms):
            beklendi.set()

    class Ole:
        @staticmethod
        def CoInitializeEx(*a):
            return 0

    monkeypatch.setattr(oyunsesi.ctypes, "windll", type("W", (), {"kernel32": Kernel, "ole32": Ole})(), raising=False)
    monkeypatch.setattr(oyunsesi.time, "time", lambda: 0.0)
    akis = Akis()
    s.yaz(akis)
    assert beklendi.wait(5)
    s.durdur()
    assert getattr(akis, "kapandi", False) and akis.getvalue().startswith(pcm(48) + pcm(48))


@pytest.mark.skipif(sys.platform != "win32", reason="WASAPI yalnız Windows'ta")
def test_gercek_yakalama_acilir_ve_kapanir():
    import os

    s = oyunsesi.OyunSesi(os.getpid()).ac()  # bu süreç ses çalmıyor: yakalama yine açılmalı
    assert s.baslangic and s.boru.ad.startswith("\\\\.\\pipe\\")
    s.yaz()
    s.durdur()  # ffmpeg hiç bağlanmadı: beklemeden kapanır
    assert not any(t.is_alive() for t in s.is_parcaciklari)
