"""Oyun sesi: yalnız CS2'nin çaldığı sesi yakalar (Windows süreç loopback'i, WASAPI).

Discord, müzik, bildirim sesleri girmez; CS2'nin kendi çaldığı her şey (silah, adım, oyun içi sesli sohbet) girer.
Ek program ya da sürücü gerekmez (Windows 10 2004+ / 11). Ses, kaydı yapan ffmpeg'e adlandırılmış boruyla ham
PCM olarak verilir; akışın n. örneği `baslangic + n/HIZ` duvar saatidir (ffmpeg'de asetpts), böylece görüntüyle
aynı saati taşır. CS2 sessizken Windows paket göndermez: aradaki boşluk sessizlikle doldurulur, akış hiç durmaz.
"""

import ctypes
import itertools
import os
import queue
import subprocess
import threading
import time
import uuid
from ctypes import wintypes

HIZ = 48000  # örnek/sn
KANAL = 2
BAYT = 2  # 16 bit
KARE = KANAL * BAYT  # bir örnek karesi (tüm kanallar)
TOLERANS_SN = 0.02  # paket beklenen yerden bu kadar saparsa sessizlik eklenir ya da taşan kısım atılır
GECIKME_SN = 0.1  # paket gelmezse akış gerçek zamanın bu kadar gerisine kadar sessizlikle doldurulur
OYUN = "cs2.exe"
# Windows dışında (CI) modül yine yüklenebilsin; WASAPI yalnız Windows'ta çağrılır.
_FONKSIYON = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)
_HRESULT = getattr(ctypes, "HRESULT", ctypes.c_long)


class SesHatti:
    """Duvar saati damgalı paketleri boşluksuz PCM akışına dizer: akışın n. karesi baslangic + n/HIZ anıdır.

    Saat kaymasında küçük sapmalar (TOLERANS_SN) yok sayılır, ses kesintisiz akar; büyüyünce düzeltilir.
    """

    def __init__(self, baslangic: float, hiz: int = HIZ, kare: int = KARE):
        self.baslangic, self.hiz, self.kare = baslangic, hiz, kare
        self.yazilan = 0  # akışa yazılan kare sayısı
        self.tolerans = round(TOLERANS_SN * hiz)

    def _sessizlik(self, n: int) -> bytes:
        self.yazilan += n
        return bytes(n * self.kare)

    def paket(self, zaman: float, veri: bytes) -> bytes:
        """zaman: paketin ilk örneğinin duvar saati. Akışa yazılacak baytları döner."""
        konum = round((zaman - self.baslangic) * self.hiz)
        fark = konum - self.yazilan
        out = b""
        if fark > self.tolerans:  # boşluk: araya sessizlik
            out = self._sessizlik(fark)
        elif fark < -self.tolerans:  # zaten yazılmış ana düşen kısım atılır
            veri = veri[min(-fark, len(veri) // self.kare) * self.kare:]
        self.yazilan += len(veri) // self.kare
        return out + veri

    def doldur(self, simdi: float) -> bytes:
        """Paket gelmiyorsa akışı simdi - GECIKME_SN'ye kadar sessizlikle ilerletir."""
        hedef = round((simdi - GECIKME_SN - self.baslangic) * self.hiz)
        return self._sessizlik(hedef - self.yazilan) if hedef > self.yazilan else b""


def oyun_pid(ad: str = OYUN) -> int | None:
    """Çalışan oyunun süreç numarası; yoksa None."""
    try:
        out = subprocess.run(["tasklist", "/fi", f"imagename eq {ad}", "/fo", "csv", "/nh"], capture_output=True,
                             text=True, errors="replace", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                             timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    for satir in out.splitlines():
        alanlar = [a.strip('"') for a in satir.split('","')]
        if len(alanlar) > 1 and alanlar[0].lower() == ad.lower() and alanlar[1].isdigit():
            return int(alanlar[1])
    return None


# --- WASAPI (ctypes; yalnız Windows) ---

class _GUID(ctypes.Structure):
    # Sabit genişlik: wintypes.DWORD Linux'ta 8 bayttır; GUID her yerde 16 bayt olmalı.
    _fields_ = [("Data1", ctypes.c_uint32), ("Data2", ctypes.c_uint16), ("Data3", ctypes.c_uint16),
                ("Data4", ctypes.c_ubyte * 8)]

    @classmethod
    def al(cls, metin: str) -> "_GUID":
        return cls.from_buffer_copy(uuid.UUID(metin).bytes_le)


IID_IUnknown = _GUID.al("00000000-0000-0000-C000-000000000046")
IID_IAgileObject = _GUID.al("94ea2b94-e9cc-49e0-c0ff-ee64ca8f5b90")
IID_Tamamlayici = _GUID.al("41D949AB-9862-444A-80F6-C261334DA5EB")  # IActivateAudioInterfaceCompletionHandler
IID_IAudioClient = _GUID.al("1CB9AD4C-DBFA-4c32-B178-C2F568A703B2")
IID_IAudioCaptureClient = _GUID.al("C8ADBD64-E71E-48a0-A4DE-185C395CD317")

SUREC_LOOPBACK = "VAD\\Process_Loopback"
VT_BLOB = 65
LOOPBACK, OLAYLA, PCM_CEVIR = 0x00020000, 0x00040000, 0x80000000  # AUDCLNT_STREAMFLAGS_*
SESSIZ_BAYRAK = 0x2  # AUDCLNT_BUFFERFLAGS_SILENT
E_NOINTERFACE = -2147467262


class _LoopbackParametre(ctypes.Structure):  # AUDIOCLIENT_ACTIVATION_PARAMS (süreç loopback'i)
    _fields_ = [("tur", ctypes.c_int), ("pid", wintypes.DWORD), ("kip", ctypes.c_int)]


class _Blob(ctypes.Structure):
    _fields_ = [("boyut", wintypes.ULONG), ("veri", ctypes.c_void_p)]


class _PropVariant(ctypes.Structure):
    _fields_ = [("vt", wintypes.USHORT), ("r1", wintypes.WORD), ("r2", wintypes.WORD), ("r3", wintypes.WORD),
                ("blob", _Blob)]


class _WaveFormat(ctypes.Structure):
    _pack_ = 1
    _fields_ = [("wFormatTag", wintypes.WORD), ("nChannels", wintypes.WORD), ("nSamplesPerSec", wintypes.DWORD),
                ("nAvgBytesPerSec", wintypes.DWORD), ("nBlockAlign", wintypes.WORD),
                ("wBitsPerSample", wintypes.WORD), ("cbSize", wintypes.WORD)]


def _yontem(nesne, sira: int, *argtypes):
    """COM nesnesinin vtable'ındaki sira. yöntemi (HRESULT döner; hata OSError olur)."""
    vtable = ctypes.cast(nesne, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
    return _FONKSIYON(_HRESULT, ctypes.c_void_p, *argtypes)(vtable[sira])


def _birak(nesne) -> None:
    if nesne:
        _FONKSIYON(wintypes.ULONG, ctypes.c_void_p)(
            ctypes.cast(nesne, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0][2])(nesne)


_QI = _FONKSIYON(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p))
_SAYAC = _FONKSIYON(wintypes.ULONG, ctypes.c_void_p)
_TAMAM = _FONKSIYON(ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p)


class _Vtable(ctypes.Structure):
    _fields_ = [("QueryInterface", _QI), ("AddRef", _SAYAC), ("Release", _SAYAC), ("ActivateCompleted", _TAMAM)]


class _Nesne(ctypes.Structure):
    _fields_ = [("vtable", ctypes.POINTER(_Vtable))]


class _Tamamlayici:
    """ActivateAudioInterfaceAsync'in bittiğini bildiren en küçük COM nesnesi (çevik: her iş parçacığından çağrılır)."""

    def __init__(self):
        self.bitti = threading.Event()
        kabul = {bytes(IID_IUnknown), bytes(IID_IAgileObject), bytes(IID_Tamamlayici)}

        def qi(this, iid, cikti):
            if bytes(iid.contents) in kabul:
                cikti[0] = this
                return 0
            cikti[0] = None
            return E_NOINTERFACE

        # Ömür bu Python nesnesine bağlı: sayaç yalnız COM'u memnun eder.
        self.vtable = _Vtable(_QI(qi), _SAYAC(lambda this: 1), _SAYAC(lambda this: 1),
                              _TAMAM(lambda this, islem: (self.bitti.set(), 0)[1]))
        self.nesne = _Nesne(ctypes.pointer(self.vtable))


def _qpc_sn() -> float:
    sayac, frekans = ctypes.c_int64(), ctypes.c_int64()
    ctypes.windll.kernel32.QueryPerformanceCounter(ctypes.byref(sayac))
    ctypes.windll.kernel32.QueryPerformanceFrequency(ctypes.byref(frekans))
    return sayac.value / frekans.value


class Boru:
    """Yazma ucu adlandırılmış boru: ffmpeg onu dosya gibi girdi olarak açar (stdin "q" için boş kalır)."""

    _sayac = itertools.count()

    def __init__(self):
        k32 = ctypes.windll.kernel32
        k32.CreateNamedPipeW.restype = wintypes.HANDLE
        k32.CreateNamedPipeW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                                         wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
        k32.WriteFile.argtypes = [wintypes.HANDLE, ctypes.c_char_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
                                  ctypes.c_void_p]
        k32.ConnectNamedPipe.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CreateFileW.restype = wintypes.HANDLE
        k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                    wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        self.k32 = k32
        self.ad = rf"\\.\pipe\csklip-ses-{os.getpid()}-{next(self._sayac)}"
        # Yalnız yazma, bayt kipi, tek istemci, 1 MB tampon.
        self.tutamac = k32.CreateNamedPipeW(self.ad, 0x2, 0, 1, 1 << 20, 0, 0, None)
        if self.tutamac in (None, wintypes.HANDLE(-1).value):
            raise ctypes.WinError()
        self.bagli = False
        self.kapali = False

    def bagla(self) -> None:
        """ffmpeg boruyu açana kadar bekler."""
        if not self.k32.ConnectNamedPipe(self.tutamac, None) and ctypes.GetLastError() != 535:  # zaten bağlı
            raise ctypes.WinError()
        self.bagli = True

    def uyandir(self) -> None:
        """ffmpeg boruyu hiç açmadıysa bekleyen bagla()'yı bırakır (kendimiz istemci olarak açıp kapatırız)."""
        if not self.bagli and not self.kapali:
            h = self.k32.CreateFileW(self.ad, 0x80000000, 0, None, 3, 0, None)  # GENERIC_READ, OPEN_EXISTING
            if h not in (None, wintypes.HANDLE(-1).value):
                self.k32.CloseHandle(h)

    def write(self, veri: bytes) -> None:
        yazilan = wintypes.DWORD()
        while veri:
            if not self.k32.WriteFile(self.tutamac, veri, len(veri), ctypes.byref(yazilan), None):
                raise ctypes.WinError()  # ffmpeg kapandı: boru kırıldı
            veri = veri[yazilan.value:]

    def close(self) -> None:
        if not self.kapali:
            self.kapali = True
            self.k32.CloseHandle(self.tutamac)  # okuyan için akışın sonu


class OyunSesi:
    """Bir sürecin (ve alt süreçlerinin) sesini yakalayıp ffmpeg'e boruyla verir.

    ac() yakalamayı başlatır, boruyu (`boru.ad`) açar ve `baslangic`ı belirler (hata: OSError). yaz() arka planda
    iki iş parçacığı başlatır: biri sesi yakalayıp sıraya koyar, öteki sıradakini boruya yazar; ffmpeg geç okusa
    da yakalama beklemez, ses kaybolmaz. durdur() ikisini de bitirip boruyu kapatır.
    """

    def __init__(self, pid: int):
        self.pid = pid
        self.istemci = self.yakalayici = None
        self.olay = None
        self.boru: Boru | None = None
        self.baslangic: float | None = None
        self.dur = threading.Event()
        self.sira: queue.Queue = queue.Queue()
        self.is_parcaciklari: list[threading.Thread] = []
        self.hata: str | None = None

    def ac(self) -> "OyunSesi":
        try:
            self._wasapi_ac()
            self.boru = Boru()
        except BaseException:
            self._kapat()
            raise
        self.baslangic = time.time()
        _yontem(self.istemci, 10)(self.istemci)  # Start
        return self

    def _wasapi_ac(self) -> None:
        ole32, mmdevapi, kernel32 = ctypes.windll.ole32, ctypes.windll.mmdevapi, ctypes.windll.kernel32
        ole32.CoInitializeEx(None, 0)  # MTA; zaten başlatılmışsa da sorun değil
        parametre = _LoopbackParametre(1, self.pid, 0)  # PROCESS_LOOPBACK, alt süreçler dahil
        pv = _PropVariant(VT_BLOB, 0, 0, 0, _Blob(ctypes.sizeof(parametre), ctypes.addressof(parametre)))
        tamamlayici = _Tamamlayici()
        islem = ctypes.c_void_p()
        etkinlestir = mmdevapi.ActivateAudioInterfaceAsync
        etkinlestir.restype = _HRESULT
        etkinlestir.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(_GUID), ctypes.POINTER(_PropVariant),
                                ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
        etkinlestir(SUREC_LOOPBACK, ctypes.byref(IID_IAudioClient), ctypes.byref(pv),
                    ctypes.addressof(tamamlayici.nesne), ctypes.byref(islem))
        try:
            if not tamamlayici.bitti.wait(5):
                raise OSError("ses arayüzü 5 sn içinde açılmadı")
            sonuc, istemci = _HRESULT(), ctypes.c_void_p()
            _yontem(islem, 3, ctypes.POINTER(_HRESULT), ctypes.POINTER(ctypes.c_void_p))(
                islem, ctypes.byref(sonuc), ctypes.byref(istemci))
            if sonuc.value < 0:
                raise OSError(f"ses arayüzü açılamadı (HRESULT 0x{sonuc.value & 0xFFFFFFFF:08X})")
        finally:
            _birak(islem)
        self.istemci = istemci
        bicim = _WaveFormat(1, KANAL, HIZ, HIZ * KARE, KARE, BAYT * 8, 0)
        _yontem(istemci, 3, ctypes.c_int, wintypes.DWORD, ctypes.c_int64, ctypes.c_int64,
                ctypes.POINTER(_WaveFormat), ctypes.c_void_p)(
            istemci, 0, LOOPBACK | OLAYLA | PCM_CEVIR, 10_000_000, 0, ctypes.byref(bicim), None)  # 1 sn tampon
        kernel32.CreateEventW.restype = wintypes.HANDLE
        self.olay = kernel32.CreateEventW(None, False, False, None)
        _yontem(istemci, 13, wintypes.HANDLE)(istemci, self.olay)
        yakalayici = ctypes.c_void_p()
        _yontem(istemci, 14, ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p))(
            istemci, ctypes.byref(IID_IAudioCaptureClient), ctypes.byref(yakalayici))
        self.yakalayici = yakalayici

    def _paketler(self):
        """Hazır paketler: (ilk örneğin duvar saati, PCM baytları)."""
        boyut = ctypes.c_uint32()
        veri, kare, bayrak = ctypes.c_void_p(), ctypes.c_uint32(), wintypes.DWORD()
        konum, qpc = ctypes.c_uint64(), ctypes.c_uint64()
        sonraki = _yontem(self.yakalayici, 5, ctypes.POINTER(ctypes.c_uint32))
        al = _yontem(self.yakalayici, 3, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_uint32),
                     ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(ctypes.c_uint64), ctypes.POINTER(ctypes.c_uint64))
        birak = _yontem(self.yakalayici, 4, ctypes.c_uint32)
        while True:
            sonraki(self.yakalayici, ctypes.byref(boyut))
            if not boyut.value:
                return
            al(self.yakalayici, ctypes.byref(veri), ctypes.byref(kare), ctypes.byref(bayrak), ctypes.byref(konum),
               ctypes.byref(qpc))
            n = kare.value
            pcm = bytes(n * KARE) if bayrak.value & SESSIZ_BAYRAK or not veri else ctypes.string_at(veri, n * KARE)
            simdi = time.time()
            # QPC (100 ns) paketin ilk örneğinin yakalandığı an; yoksa geliş anından paket süresi kadar önce.
            zaman = simdi - (_qpc_sn() - qpc.value / 1e7) if qpc.value else simdi - n / HIZ
            birak(self.yakalayici, n)
            yield zaman, pcm

    def yaz(self, akis=None) -> None:
        """Arka planda yakalar ve yazar. akis: yazılacak yer (varsayılan: boru, ffmpeg açınca)."""
        def yakala():
            ctypes.windll.ole32.CoInitializeEx(None, 0)
            hat = SesHatti(self.baslangic)
            bekle = ctypes.windll.kernel32.WaitForSingleObject
            try:
                while not self.dur.is_set():
                    bekle(self.olay, 20)
                    parca = b"".join(hat.paket(z, p) for z, p in self._paketler())
                    self.sira.put(parca + hat.doldur(time.time()))
                self.sira.put(hat.doldur(time.time() + GECIKME_SN))  # son ana kadar
            except OSError as e:  # ses aygıtı gitti (CS2 kapandı…): ses burada biter, görüntü sürer
                self.hata = str(e)
            finally:
                self.sira.put(None)
                self._kapat()

        def yazici():
            hedef = akis if akis is not None else self.boru
            try:
                if akis is None:
                    self.boru.bagla()
                while (parca := self.sira.get()) is not None:
                    if parca:
                        hedef.write(parca)
            except OSError as e:  # ffmpeg kapandı: boru kırıldı
                self.hata = self.hata or str(e)
                self.dur.set()
            finally:
                try:
                    hedef.close()
                except OSError:
                    pass

        self.is_parcaciklari = [threading.Thread(target=f, daemon=True) for f in (yakala, yazici)]
        for t in self.is_parcaciklari:
            t.start()

    def durdur(self, bekle: float = 5) -> None:
        self.dur.set()
        if self.boru is not None:
            self.boru.uyandir()
        for t in self.is_parcaciklari:
            t.join(bekle)
        if not self.is_parcaciklari:
            self._kapat()
            if self.boru is not None:
                self.boru.close()

    def _kapat(self) -> None:
        if self.istemci:
            try:
                _yontem(self.istemci, 11)(self.istemci)  # Stop
            except OSError:
                pass
        _birak(self.yakalayici)
        _birak(self.istemci)
        self.yakalayici = self.istemci = None
        if self.olay:
            ctypes.windll.kernel32.CloseHandle(self.olay)
            self.olay = None


def oyun_sesini_ac(pid: int | None = None) -> OyunSesi:
    """CS2'nin sesini yakalamaya başlar. CS2 çalışmıyorsa ya da Windows izin vermezse OSError."""
    pid = pid or oyun_pid()
    if pid is None:
        raise OSError(f"{OYUN} çalışmıyor")
    return OyunSesi(pid).ac()

