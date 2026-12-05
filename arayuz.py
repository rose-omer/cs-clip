"""cs-klip arayüzü: demo yükle, istatistikleri ve klipleri tarayıcıda gör.

Kullanım:  python arayuz.py [--port 8765] [--tarayici-acma] [--otomatik]
Yalnız bu bilgisayardan erişilir (127.0.0.1). Sayfa arayuz/ klasöründen sunulur.
"""

import argparse
import contextlib
import json
import mimetypes
import os
import re
import subprocess
import sys
import threading
import time
import webbrowser
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PureWindowsPath
from urllib.parse import parse_qs, unquote, urlparse

import canli
import eniyi
import kariyer
import otomatik
import paylas
import render
from analyze import (TAG_PREFIX, analyze, analyze_all, analyze_player, highlights_path, player_tag, read_player,
                     save_json, save_player)
from config import DEFAULTS, load_config, save_config, validate
from demofile import find_csgo_dir, open_demo
from klip import DEMO_SUFFIXES, clip_prefix, demo_id
from onarim import is_repaired_copy
from kontrol import find_ffmpeg, preflight
from render import clip_seconds, select_clips

ROOT = Path(__file__).resolve().parent
WEB = ROOT / "arayuz"
UPLOADS = ROOT / "demos"
CHUNK = 1 << 20
LOG_LINES = 40


# Highlight listesini üreten kod: biri değişince (puan ölçütü, demodan okunan alanlar) önbellek eskir.
SCORING_CODE = (ROOT / "highlights.py", ROOT / "analyze.py")


def fresh(f: Path, demo: Path) -> bool:
    """Highlight önbelleği demodan ve puanlama kodundan yeni mi (puanlama değişince eski listeler yeniden hesaplanır)."""
    if not f.exists():
        return False
    mtime = f.stat().st_mtime
    return mtime >= demo.stat().st_mtime and all(mtime >= c.stat().st_mtime for c in SCORING_CODE)


def safe_relative(rel: str) -> bool:
    """Sunulacak yol göreli ve sade mi. Ters bölü, sürücü, UNC (//sunucu) ve '..' reddedilir."""
    if not rel or "\\" in rel or ":" in rel or rel.startswith("/"):
        return False
    p = PureWindowsPath(rel)
    return not p.is_absolute() and not p.drive and ".." not in p.parts


def match_code(did: str) -> str:
    """1-59cf10f2-…-1-1 -> 59cf10f2 (klip adlarındaki maç kodu)."""
    return clip_prefix("x", Path(did + ".dem")).split("_", 1)[1]


# Değişince önbellekteki analizler eskir: highlight listesi bu ayarlara, istatistikler oyuncuya bağlı.
HIGHLIGHT_KEYS = ("oyuncu", "once_sn", "sonra_sn")


class App:
    def __init__(self, cfg: dict, settings_path: Path | None = None):
        self.settings_path = Path(settings_path) if settings_path else ROOT / "ayarlar.json"
        self.folders: list[Path] = []
        self.apply_config(cfg)
        self.locks: dict[str, threading.Lock] = {}
        self.lock = threading.Lock()
        self.job = {"durum": "bos", "mesaj": "", "satirlar": [], "demo": None}
        self.proc: subprocess.Popen | None = None  # süren kaydın klip.py süreci (durdurmak için)
        self.stop_requested = False
        self._demo_cache: tuple[tuple, dict[str, Path]] | None = None
        self._live_cache: dict[str, tuple[tuple, dict | None]] = {}  # demo id -> (anahtar, eşleşen canlı kayıt)
        self.montage_lock = threading.Lock()
        self.kilit = otomatik.KILIT  # otomatik kuyrukla paylaşılan kayıt kilidi
        self.oto_dosya = otomatik.DURUM_DOSYASI

    def apply_config(self, cfg: dict) -> None:
        self.cfg = cfg
        self.out_dir = (ROOT / cfg["cikti_klasoru"]).resolve()
        uploaded = UPLOADS in self.folders
        self.folders = [Path(f) for f in cfg["demo_klasorleri"]] or [Path.home() / "Downloads", UPLOADS]
        if uploaded and UPLOADS not in self.folders:
            self.folders.append(UPLOADS)

    # --- ayarlar ---
    def settings(self) -> dict:
        return {"ayarlar": self.cfg, "varsayilan": DEFAULTS, "dosya": str(self.settings_path)}

    def save_settings(self, data) -> dict:
        clean, errors = validate(data)
        if errors:
            raise ApiError(HTTPStatus.BAD_REQUEST, "Bazı ayarlar geçersiz: " + ", ".join(errors), alanlar=errors)
        with self.lock:
            old = self.cfg
            try:
                save_config(self.settings_path, clean)
            except (OSError, ValueError, SystemExit) as e:
                raise ApiError(HTTPStatus.INTERNAL_SERVER_ERROR, f"Ayarlar kaydedilemedi: {e}")
            # Çalışan ayarlar üzerine yalnız değişenler: dosyada olmayan alanlar (ör. demo klasörleri) kaybolmasın.
            cfg = {**old, **clean}
            self.apply_config(cfg)
        stale = [k for k in HIGHLIGHT_KEYS if old[k] != cfg[k]]
        cleared = self.clear_caches(stats=old["oyuncu"] != cfg["oyuncu"]) if stale else 0
        return {**self.settings(), "yeniden_analiz": cleared}

    def clear_caches(self, stats: bool) -> int:
        """Eskiyen analiz önbelleklerini siler; demo açılınca yeniden hesaplanır. Silinen demo sayısı."""
        n = 0
        for did, p in self.demos().items():
            # Diğer oyuncuların listeleri (<id>.highlights.<steamid>.json) de aynı ayarlara bağlı.
            players = [f for f in p.parent.glob("*.highlights.*.json") if f.name.startswith(f"{did}.highlights.")]
            files = [p.parent / f"{did}.highlights.json", *players] + ([p.parent / f"{did}.stats.json"] if stats else [])
            hit = False
            with self.demo_lock(did):
                for f in files:
                    if f.is_file():
                        f.unlink(missing_ok=True)
                        hit = True
            n += hit
        return n

    # --- demolar ---
    def demos(self) -> dict[str, Path]:
        """id -> en iyi dosya (.dem varsa o, yoksa arşiv).

        Klasörler yalnız içerikleri değişince yeniden taranır: dosya eklenince, silinince ya da adı değişince
        klasörün değişme zamanı da değişir. Kayıt sürerken arayüz 2 sn'de bir sorar; İndirilenler kalabalık olabilir.
        """
        key = tuple((str(f), f.stat().st_mtime_ns if f.is_dir() else None) for f in self.folders)
        if self._demo_cache is not None and self._demo_cache[0] == key:
            return dict(self._demo_cache[1])
        found: dict[str, Path] = {}
        for folder in self.folders:
            if not folder.is_dir():
                continue
            for p in folder.iterdir():
                if p.is_file() and p.name.lower().endswith(DEMO_SUFFIXES) and not is_repaired_copy(p):
                    did = demo_id(p)
                    if did not in found or p.suffix.lower() == ".dem":
                        found[did] = p
        self._demo_cache = (key, found)
        return dict(found)

    def demo_path(self, did: str) -> Path:
        p = self.demos().get(did)
        if p is None:
            raise ApiError(HTTPStatus.NOT_FOUND, "Demo bulunamadı.")
        return p

    def demo_lock(self, did: str) -> threading.Lock:
        with self.lock:
            return self.locks.setdefault(did, threading.Lock())

    def cached_stats(self, path: Path) -> dict | None:
        """Demonun istatistik önbelleği; yoksa, bozuksa ya da demodan eskiyse (aynı adla yeniden yüklendi) None."""
        f = path.with_name(demo_id(path) + ".stats.json")
        try:
            if f.stat().st_mtime < path.stat().st_mtime:
                return None
            return json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def clip_files(self, did: str) -> list[Path]:
        if not self.out_dir.is_dir():
            return []
        return sorted(self.out_dir.glob(f"*_{match_code(did)}_R*.mp4"))

    def list_demos(self) -> list[dict]:
        rows = []
        for did, p in self.demos().items():
            st = p.stat()
            stats = self.cached_stats(p)
            rows.append({
                "id": did, "ad": p.name, "harita": stats.get("harita") if stats else None,
                "tarih": datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds"),
                "boyut_mb": round(st.st_size / 1024**2, 1), "analiz_edildi": stats is not None,
                "klip_sayisi": len(self.clip_files(did)),
            })
        return sorted(rows, key=lambda r: r["tarih"], reverse=True)

    def stats(self, did: str, refresh: bool = False) -> dict:
        """Maç istatistikleri; refresh=True önbelleği yok sayar (eski json'a derin analiz eklemek için)."""
        import stats as st  # ağır içe aktarma; yalnız gerektiğinde

        with self.demo_lock(did):
            demo = open_demo(self.demo_path(did))
            cached = None if refresh else st.load_stats(demo)
            if cached is not None:
                return cached
            result = st.match_stats(demo, self.cfg["oyuncu"])
            st.save_stats(demo, result)
            return result

    def highlights(self, did: str) -> tuple[Path, list[dict]]:
        with self.demo_lock(did):
            demo = open_demo(self.demo_path(did))
            f = highlights_path(demo)
            if fresh(f, demo):
                return demo, json.loads(f.read_text(encoding="utf-8"))
            _, _, hl = analyze(demo, self.cfg["oyuncu"], self.cfg["once_sn"], self.cfg["sonra_sn"])
            save_json(demo, hl)
            return demo, hl

    # --- oyuncular ---
    def default_player(self, did: str) -> dict:
        """Varsayılan oyuncunun {steamid, ad, varsayilan}; istatistik önbelleği yoksa steamid None."""
        stats = self.cached_stats(self.demo_path(did)) or {}
        sid = stats.get("oyuncu_steamid")
        name = next((p.get("ad") for p in stats.get("oyuncular", []) if str(p.get("steamid")) == str(sid)), None)
        return {"steamid": str(sid) if sid else None, "ad": name or self.cfg["oyuncu"], "varsayilan": True}

    def is_default(self, did: str, who: str | None) -> bool:
        if not who:
            return True
        return who.casefold() == str(self.cfg["oyuncu"]).casefold() or who == self.default_player(did)["steamid"]

    def player_highlights(self, did: str, who: str | None) -> dict:
        """{steamid, ad, varsayilan, highlights}. who: ad ya da SteamID64; boşsa varsayılan oyuncu.

        Diğer oyuncular <demo>.highlights.<steamid>.json'da önbelleklenir; varsayılan oyuncunun dosyası değişmez.
        """
        if self.is_default(did, who):
            return {**self.default_player(did), "highlights": self.highlights(did)[1]}
        with self.demo_lock(did):
            demo = open_demo(self.demo_path(did))
            if re.fullmatch(r"\d+", who) and fresh(f := highlights_path(demo, who), demo):
                data = read_player(f)
                if data and "steamid" in data:
                    return {"steamid": str(data["steamid"]), "ad": data.get("oyuncu") or who, "varsayilan": False,
                            "highlights": data["highlights"]}
            r = analyze_player(demo, who, self.cfg["once_sn"], self.cfg["sonra_sn"], default=self.cfg["oyuncu"])
            if not (r["varsayilan"] and fresh(highlights_path(demo), demo)):
                save_player(demo, r)
            return {k: r[k] for k in ("steamid", "ad", "varsayilan", "highlights")}

    def player_clip_files(self, did: str, tag: str | None) -> dict[int, Path]:
        """round -> klip dosyası; tag None ise varsayılan oyuncunun (etiketsiz) klipleri."""
        out = {}
        for p in self.clip_files(did):
            info = eniyi.parse_name(p.name)
            if info and (info["oyuncu"] or "").casefold() == (tag or "").casefold():
                out.setdefault(info["round"], p)
        return out

    def clip_rows(self, did: str, player: dict) -> list[dict]:
        tag = None if player["varsayilan"] else player_tag(player["ad"], player["steamid"])
        files = self.player_clip_files(did, tag)
        rows = []
        for h in sorted(select_clips(player["highlights"], self.cfg["min_skor"]), key=lambda h: h["score"], reverse=True):
            clip = files.get(int(h["round"]))
            rows.append({"round": h["round"], "score": h["score"], "labels": h["labels"], "weapons": h["weapons"],
                         "ozellikler": h.get("ozellikler", []), "puanlar": h.get("puanlar", []),
                         "saniye": round(clip_seconds(h)), "klip": f"/klip/{clip.name}" if clip else None})
        return rows

    def clips(self, did: str, who: str | None = None) -> dict:
        player = self.player_highlights(did, who)
        rows = self.clip_rows(did, player)
        job = dict(self.job) if self.job["demo"] == did else {"durum": "bos", "mesaj": "", "satirlar": []}
        job.pop("demo", None)
        info = {k: player[k] for k in ("steamid", "ad", "varsayilan")}
        if not player["varsayilan"]:
            info["etiket"] = TAG_PREFIX + player_tag(player["ad"], player["steamid"])
        # Canlı kayıt yalnız kaydı yapanın (varsayılan oyuncu) gözünden: başka oyuncunun anları CS2 ile kaydedilir.
        live = self.live_recording(did) if player["varsayilan"] else None
        return {"highlightlar": rows, "kayit": job, "oyuncu": info, "canli": live}

    def live_recording(self, did: str) -> dict | None:
        """Demoya uyan canlı kayıt (canli.py): {kayit, video, roundlar, fark}; yoksa None.

        Demo ayrıştırması sürdüğü için sonuç önbellekte: demo ya da kayıt klasörü değişince yeniden bakılır.
        """
        folder = Path(self.cfg["canli_klasoru"])
        if not folder.is_absolute():
            folder = ROOT / folder
        try:
            demo = self.demo_path(did)
            key = (str(folder), demo.stat().st_mtime_ns, folder.stat().st_mtime_ns if folder.is_dir() else None)
        except (ApiError, OSError):
            return None
        cached = self._live_cache.get(did)
        if cached is not None and cached[0] == key:
            return cached[1]
        try:
            found = canli.eslesen_kayit(demo, folder)
        except BaseException as e:  # noqa: BLE001 — demoparser bozuk demoda panic atar (BaseException)
            if isinstance(e, KeyboardInterrupt):
                raise
            found = None  # eşleme bozulursa kayıt yine CS2 ile yapılabilsin
        info = None if found is None else {
            "kayit": found["kayit"].name, "video": found["video"], "roundlar": found["roundlar"], "fark": found["fark"],
            "dosya": str(found["kayit"])}
        self._live_cache[did] = (key, info)
        return info

    def everyone(self, did: str) -> dict:
        """Maçtaki her oyuncunun en iyi anı (skor eşiğini geçenlerden), en yüksek puan önce."""
        default = self.default_player(did)
        stats = self.cached_stats(self.demo_path(did)) or {}
        known = [str(p["steamid"]) for p in stats.get("oyuncular", []) if p.get("steamid")]
        with self.demo_lock(did):
            demo = open_demo(self.demo_path(did))
            others = [s for s in known if s != default["steamid"]]
            # Ayarlardaki oyuncu bu demoda yoksa (arkadaşın demosu) herkes kendi dosyasında saklanır.
            has_default = default["steamid"] is not None
            players = None
            if known and (not has_default or fresh(highlights_path(demo), demo)) \
                    and all(fresh(highlights_path(demo, s), demo) for s in others):
                players = [{**default, "highlights": json.loads(highlights_path(demo).read_text(encoding="utf-8"))}] \
                    if has_default else []
                for s in others:
                    data = read_player(highlights_path(demo, s)) or {}
                    players.append({"steamid": s, "ad": data.get("oyuncu") or s, "varsayilan": False,
                                    "highlights": data.get("highlights", [])})
            if players is None:
                res = analyze_all(demo, self.cfg["once_sn"], self.cfg["sonra_sn"], default=self.cfg["oyuncu"])
                players = res["oyuncular"]
                for r in players:
                    if not (r["varsayilan"] and fresh(highlights_path(demo), demo)):
                        save_player(demo, r)
        rows = []
        for p in players:
            shown = self.clip_rows(did, p)
            rows.append({"steamid": p["steamid"], "ad": p["ad"], "varsayilan": p["varsayilan"],
                         "highlight_sayisi": len(shown), "en_iyi": shown[0] if shown else None})
        rows.sort(key=lambda r: (-(r["en_iyi"]["score"] if r["en_iyi"] else -1), str(r["ad"]).casefold()))
        return {"oyuncular": rows}

    # --- en iyi klipler ---
    def best_clips(self) -> list[dict]:
        """Klipler skora göre; demosu ve highlights.json'u duranlar gerçek puanla (analiz başlatılmaz)."""
        by_code = {}
        for did, p in self.demos().items():
            by_code.setdefault(match_code(did), (did, p.parent / f"{did}.highlights.json"))
        return eniyi.best_clips(self.out_dir, by_code)

    def best(self) -> dict:
        return {"klipler": self.best_clips(), "montaj": eniyi.montage_info(self.out_dir),
                "paylasim": paylas.share_info(self.out_dir)}

    def best_montage(self, count: int, share: paylas.Options | None = None, player: str | None = None) -> dict:
        """share verilirse klipler paylaşım videosu olarak yeniden kodlanır (dikey/kart/etiket/müzik/kalite).
        player: None = varsayılan oyuncunun klipleri, eniyi.ALL_PLAYERS = herkes, yoksa oyuncu etiketi."""
        if not self.montage_lock.acquire(blocking=False):
            raise ApiError(HTTPStatus.CONFLICT, "Montaj sürüyor.")
        try:
            clips = eniyi.by_player(self.best_clips(), player)[:count]
            if not clips:
                raise ApiError(HTTPStatus.CONFLICT, "Montaj için klip yok; önce klip kaydedin.")
            ffmpeg = find_ffmpeg(self.cfg["ffmpeg_yolu"])
            if ffmpeg is None:
                raise ApiError(HTTPStatus.CONFLICT,
                               "Montaj için ffmpeg bulunamadı (winget install Gyan.FFmpeg ya da ayarlarda ffmpeg_yolu).")
            if share is not None:
                return self._share_video(clips, ffmpeg, share, player)
            out = self.out_dir / eniyi.MONTAGE_NAME
            part = out.with_name(out.stem + ".part.mp4")  # oynatılan montaj yarım dosyayla bozulmasın
            try:
                render.make_montage([self.out_dir / c["ad"] for c in clips], part, ffmpeg)
                if not part.is_file():
                    raise ApiError(HTTPStatus.INTERNAL_SERVER_ERROR, "Montaj üretilemedi.")
                for attempt in range(10):  # Windows: oynatılırken dosya kısa süre kilitli olabilir
                    try:
                        part.replace(out)
                        break
                    except PermissionError:
                        if attempt == 9:
                            raise ApiError(HTTPStatus.CONFLICT,
                                           "Montaj dosyası kullanımda (oynatılıyor olabilir); videoyu kapatıp tekrar deneyin.")
                        time.sleep(0.3)
            except subprocess.CalledProcessError as e:
                raise ApiError(HTTPStatus.INTERNAL_SERVER_ERROR, f"ffmpeg montajı birleştiremedi (çıkış kodu {e.returncode}).")
            finally:
                part.unlink(missing_ok=True)
            (self.out_dir / eniyi.MONTAGE_META).write_text(
                json.dumps({"adet": len(clips), "oyuncu": player, "klipler": [c["ad"] for c in clips]},
                           ensure_ascii=False, indent=2),
                encoding="utf-8")
            info = eniyi.montage_info(self.out_dir)
            return {"klip": info["klip"], "adet": len(clips), "oyuncu": player, "boyut_mb": info["boyut_mb"],
                    "tarih": info["tarih"]}
        finally:
            self.montage_lock.release()

    def _share_video(self, clips: list[dict], ffmpeg: Path, opts: paylas.Options, player: str | None = None) -> dict:
        stats = {}
        for did, p in self.demos().items():
            if (s := paylas.read_json(p.parent / f"{did}.stats.json")) is not None:
                stats.setdefault(match_code(did), s)
        out = self.out_dir / paylas.SHARE_DIR / paylas.api_output_name(opts)
        try:
            paylas.make_share_video(clips, self.out_dir, out, ffmpeg, opts, self.cfg["oyuncu"], stats)
        except ValueError as e:
            raise ApiError(HTTPStatus.CONFLICT, str(e))
        except PermissionError:
            raise ApiError(HTTPStatus.CONFLICT, "Video dosyası kullanımda (oynatılıyor olabilir); kapatıp tekrar deneyin.")
        except subprocess.CalledProcessError as e:
            raise ApiError(HTTPStatus.INTERNAL_SERVER_ERROR, f"ffmpeg videoyu üretemedi (çıkış kodu {e.returncode}).")
        paylas.write_meta(out, clips, opts, player)
        info = next(i for i in paylas.share_info(self.out_dir) if i["dikey"] == opts.dikey)
        return {"klip": info["klip"], "adet": len(clips), "oyuncu": player, "boyut_mb": info["boyut_mb"],
                "tarih": info["tarih"], "dikey": opts.dikey, "secenekler": info["secenekler"]}

    # --- kariyer ---
    def career(self) -> dict:
        """Analiz edilmiş tüm maçlar (yalnız var olan stats.json'lar okunur; analiz başlatılmaz)."""
        return kariyer.career(self.folders, self.demos())

    # --- kayıt ---
    def start_recording(self, did: str, best: int, player: str | None = None, source: str = "otomatik") -> dict:
        """player: ad ya da SteamID64 (klip.py --oyuncu); boşsa ayarlar.json'daki oyuncu.

        source: "otomatik" (canlı kayıt varsa ondan kes, yoksa CS2 ile kaydet), "canli" ya da "cs2".
        Canlı kayıttan kesmek CS2'yi açmaz: FACEIT açık kalabilir, ön kontrol gerekmez.
        """
        if self.job["durum"] == "calisiyor":
            raise ApiError(HTTPStatus.CONFLICT, "Başka bir kayıt sürüyor.")
        live = self.live_recording(did) if source != "cs2" and not player else None
        if source == "canli" and live is None:
            raise ApiError(HTTPStatus.CONFLICT, "Bu demoya uyan canlı kayıt yok.")
        if live is not None:
            path = self.demo_path(did)
            with self.lock:
                if self.job["durum"] == "calisiyor":
                    raise ApiError(HTTPStatus.CONFLICT, "Başka bir kayıt sürüyor.")
                self.stop_requested = False
                self.job = {"durum": "calisiyor", "mesaj": "Canlı kayıttan kesiliyor", "satirlar": [], "demo": did,
                            "oyuncu": None, "kaynak": "canli"}
            cmd = self.cut_command(path, best, Path(live["dosya"]))
            threading.Thread(target=self._record, args=(path, best, None, cmd), daemon=True).start()
            return {"durum": "calisiyor", "oyuncu": None, "kaynak": "canli"}
        if otomatik.kilit_dolu(self.kilit):
            raise ApiError(HTTPStatus.CONFLICT, "Otomatik kuyruk şu an kayıt yapıyor; bitince tekrar dene.")
        path = self.demo_path(did)
        # Ön kontrol kilit dışında: PostgreSQL'i başlatması saniyeler sürer, bu sırada öteki istekler beklemesin.
        csgo = Path(self.cfg["csgo_klasoru"]) if self.cfg["csgo_klasoru"] else find_csgo_dir()
        _, problems = preflight(self.cfg, csgo)
        if problems:
            raise ApiError(HTTPStatus.CONFLICT, "Kayıt başlayamaz: " + " ".join(problems))
        with self.lock:
            if self.job["durum"] == "calisiyor":
                raise ApiError(HTTPStatus.CONFLICT, "Başka bir kayıt sürüyor.")
            if otomatik.kilit_dolu(self.kilit):
                raise ApiError(HTTPStatus.CONFLICT, "Otomatik kuyruk şu an kayıt yapıyor; bitince tekrar dene.")
            self.stop_requested = False
            self.job = {"durum": "calisiyor", "mesaj": "Kayıt başladı", "satirlar": [], "demo": did, "oyuncu": player,
                        "kaynak": "cs2"}
        threading.Thread(target=self._record, args=(path, best, player), daemon=True).start()
        return {"durum": "calisiyor", "oyuncu": player, "kaynak": "cs2"}

    def stop_recording(self, did: str) -> dict:
        """Süren kaydı durdurur: klip.py ve açtığı her şey (csdm, CS2) kapatılır. Biten klipler kalır."""
        with self.lock:
            if self.job["durum"] != "calisiyor" or self.job["demo"] != did:
                raise ApiError(HTTPStatus.CONFLICT, "Bu demoda süren bir kayıt yok.")
            self.stop_requested = True
            proc = self.proc
        if proc is not None:
            render.kill_tree(proc.pid)
        return {"durum": "durduruluyor"}

    def record_command(self, path: Path, best: int, player: str | None = None) -> list[str]:
        cmd = [sys.executable, str(ROOT / "klip.py"), str(path), "--en-iyi", str(best),
               "--ayarlar", str(self.settings_path)]
        return cmd + [f"--oyuncu={player}"] if player else cmd  # '=' ile: '-' ile başlayan ad bayrak sanılmasın

    def cut_command(self, path: Path, best: int, session: Path) -> list[str]:
        """Canlı kayıttan kesim komutu (CS2 açılmaz)."""
        return [sys.executable, str(ROOT / "canli.py"), "--ayarlar", str(self.settings_path), "kes", str(path),
                "--kayit", str(session), "--en-iyi", str(best)]

    def _record(self, path: Path, best: int, player: str | None = None, cmd: list[str] | None = None) -> None:
        """cmd verilirse (canlı kayıttan kesim) o çalışır; CS2 açılmadığı için kayıt kilidi alınmaz."""
        env = dict(os.environ, PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8", **{otomatik.KILIT_TUTULUYOR: "1"})
        lock = contextlib.nullcontext() if cmd is not None else otomatik.kayit_kilidi(self.kilit)
        cmd = cmd or self.record_command(path, best, player)
        try:
            with lock, subprocess.Popen(
                    cmd, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env,
                    text=True, encoding="utf-8", errors="replace",
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as p:
                self.proc = p
                if self.stop_requested:  # durdur, süreç açılmadan önce geldi
                    render.kill_tree(p.pid)
                for line in p.stdout:
                    if line.strip():
                        self.job["satirlar"] = (self.job["satirlar"] + [line.rstrip()])[-LOG_LINES:]
            ok = p.returncode == 0
            if self.stop_requested:
                self.job.update(durum="hata", mesaj="Kayıt durduruldu. Bitmiş klipler korundu.")
            else:
                self.job.update(durum="bitti" if ok else "hata",
                                mesaj="Kayıt bitti" if ok else (self.job["satirlar"] or ["Kayıt başarısız"])[-1])
        except otomatik.Mesgul:
            self.job.update(durum="hata", mesaj="Otomatik kuyruk şu an kayıt yapıyor; bitince tekrar dene.")
        except Exception as e:  # noqa: BLE001 — ne olursa olsun iş "sürüyor"da kalmasın (sonraki kayıtlar 409 alır)
            self.job.update(durum="hata", mesaj=f"Kayıt başlatılamadı: {e}")
        finally:
            self.proc = None

    # --- yükleme ---
    def upload(self, name: str, length: int, stream) -> dict:
        name = Path(unquote(name)).name
        # Reddederken de gövde okunur: tarayıcı gönderirken bağlantı kapanırsa yanıtı göremez, "bağlantı koptu" der.
        if not name.lower().endswith(DEMO_SUFFIXES):
            read_body(stream, length)
            raise ApiError(HTTPStatus.BAD_REQUEST, "Yalnız .dem, .dem.zst, .dem.gz, .dem.bz2 yüklenebilir.")
        if not re.fullmatch(r'[^<>:"/\\|?*\x00-\x1f]+', name):  # ':' Windows'ta gizli veri akışına yazar
            read_body(stream, length)
            raise ApiError(HTTPStatus.BAD_REQUEST, "Dosya adında izin verilmeyen karakter var.")
        UPLOADS.mkdir(exist_ok=True)
        dst = UPLOADS / name
        if dst.exists():
            if read_body(stream, length, same_as=dst):  # aynı dosya yeniden bırakıldı (bayt bayt aynı)
                return {"id": demo_id(dst), "zaten_var": True}
            raise ApiError(HTTPStatus.CONFLICT, f"{name} adında başka bir demo zaten var; dosyanın adını değiştirip yükleyin.")
        tmp = UPLOADS / f"{name}.{threading.get_ident()}.part"  # aynı anda iki yükleme aynı dosyaya yazmasın
        left = length
        try:
            with open(tmp, "wb") as f:
                while left > 0:
                    chunk = stream.read(min(CHUNK, left))
                    if not chunk:
                        break
                    f.write(chunk)
                    left -= len(chunk)
            if left:
                raise ApiError(HTTPStatus.BAD_REQUEST, "Yükleme yarıda kesildi.")
            tmp.replace(dst)
        except BaseException:  # iptal (bağlantı koptu) dahil: yarım dosya kalmasın
            tmp.unlink(missing_ok=True)
            raise
        if UPLOADS not in self.folders:
            self.folders.append(UPLOADS)
        return {"id": demo_id(dst)}


def read_body(stream, length: int, same_as: Path | None = None) -> bool:
    """Gövdeyi okuyup atar. same_as verilirse gövde o dosyayla bayt bayt aynı mı döner (yoksa True)."""
    left = length
    with (open(same_as, "rb") if same_as else contextlib.nullcontext()) as f:
        same = same_as is None or same_as.stat().st_size == length
        while left > 0:
            chunk = stream.read(min(CHUNK, left))
            if not chunk:
                return False
            if same and f is not None and f.read(len(chunk)) != chunk:
                same = False
            left -= len(chunk)
    return same


class ApiError(Exception):
    def __init__(self, status: HTTPStatus, message: str, **extra):
        super().__init__(message)
        self.status = status
        self.extra = extra


def make_handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):  # sessiz; hatalar yine yazılır
            pass

        def send_json(self, obj, status=HTTPStatus.OK):
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def local_names(self) -> set[str]:
            port = self.server.server_address[1]
            return {f"127.0.0.1:{port}", f"localhost:{port}"}

        def refuse(self, status: HTTPStatus, message: str) -> None:
            self.close_connection = True  # okunmamış gövde sonraki istek sanılmasın
            self.send_json({"hata": message}, status)

        def trusted(self) -> bool:
            """Başka siteden gelen isteği reddeder; reddettiyse False.

            Host: DNS rebinding (başka alan adı 127.0.0.1'e çözülür). Origin: CSRF (başka site POST atar);
            tarayıcı dışı istemciler Origin göndermez, onlar kabul edilir.
            """
            if self.headers.get("Host", "") not in self.local_names():
                self.refuse(HTTPStatus.FORBIDDEN, "Bu sunucuya yalnız 127.0.0.1 ya da localhost adıyla erişilir.")
                return False
            origin = self.headers.get("Origin")
            if origin is not None and origin.removeprefix("http://") not in self.local_names():
                self.refuse(HTTPStatus.FORBIDDEN, "Başka bir siteden gelen istek reddedildi.")
                return False
            return True

        def handle_api(self, fn):
            try:
                self.send_json(fn())
            except ApiError as e:
                self.send_json({"hata": str(e), **e.extra}, e.status)
            except SystemExit as e:  # analyze/stats kullanıcıya dönük hataları SystemExit ile verir
                self.send_json({"hata": str(e)}, HTTPStatus.UNPROCESSABLE_ENTITY)
            except Exception as e:  # sunucu çökmesin, hata sayfada görünsün
                self.send_json({"hata": f"Beklenmeyen hata: {e}"}, HTTPStatus.INTERNAL_SERVER_ERROR)

        def do_GET(self):
            if not self.trusted():
                return
            url = urlparse(self.path)
            path = unquote(url.path)
            who = (parse_qs(url.query).get("oyuncu") or [""])[0].strip() or None
            if path == "/api/kontrol":
                def check():
                    csgo = Path(app.cfg["csgo_klasoru"]) if app.cfg["csgo_klasoru"] else find_csgo_dir()
                    problems = preflight(app.cfg, csgo)[1]
                    return {"hazir": not problems, "sorunlar": problems}
                return self.handle_api(check)
            if path == "/api/demolar":
                return self.handle_api(app.list_demos)
            if path == "/api/ayarlar":
                return self.handle_api(app.settings)
            if path == "/api/en-iyi":
                return self.handle_api(app.best)
            if path == "/api/otomatik":
                return self.handle_api(lambda: otomatik.ozet(app.oto_dosya, app.kilit))
            if path == "/api/kariyer":
                return self.handle_api(app.career)
            if m := re.fullmatch(r"/api/demo/([^/]+)/klipler", path):
                return self.handle_api(lambda: app.clips(m.group(1), who))
            if m := re.fullmatch(r"/api/demo/([^/]+)/herkes", path):
                return self.handle_api(lambda: app.everyone(m.group(1)))
            if m := re.fullmatch(r"/api/demo/([^/]+)", path):
                return self.handle_api(lambda: app.stats(m.group(1)))
            if path.startswith("/klip/"):
                return self.send_file(app.out_dir, path[len("/klip/"):])
            return self.send_file(WEB, path.lstrip("/") or "index.html")

        def do_POST(self):
            if not self.trusted():
                return
            path = unquote(urlparse(self.path).path)
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            if length < 0:
                return self.refuse(HTTPStatus.BAD_REQUEST, "Content-Length geçersiz.")
            if path == "/api/yukle":
                name = self.headers.get("X-Dosya-Adi", "")
                self.close_connection = True  # reddedilen yüklemenin okunmamış gövdesi sonraki istek sanılmasın
                return self.handle_api(lambda: app.upload(name, length, self.rfile))
            if m := re.fullmatch(r"/api/demo/([^/]+)/durdur", path):
                return self.handle_api(lambda: app.stop_recording(m.group(1)))
            # JSON zorunlu: tarayıcı başka siteden application/json POST'u ön denetimsiz gönderemez.
            ctype = self.headers.get("Content-Type", "").split(";")[0].strip().lower()
            if length and ctype != "application/json":
                return self.refuse(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "Gövde application/json olmalı.")
            body = self.rfile.read(length) if length else b"{}"
            if m := re.fullmatch(r"/api/demo/([^/]+)/kaydet", path):
                def start():
                    try:
                        data = json.loads(body or b"{}")
                        best = int(data.get("en_iyi", 3))
                    except (ValueError, TypeError, AttributeError):
                        raise ApiError(HTTPStatus.BAD_REQUEST, "en_iyi sayı olmalı.")
                    player = data.get("oyuncu") or None
                    if player is not None and (not isinstance(player, str) or not player.strip() or len(player) > 64):
                        raise ApiError(HTTPStatus.BAD_REQUEST, "oyuncu bir ad ya da SteamID olmalı.")
                    source = data.get("kaynak") or "otomatik"
                    if source not in ("otomatik", "canli", "cs2"):
                        raise ApiError(HTTPStatus.BAD_REQUEST, "kaynak: otomatik, canli ya da cs2 olmalı.")
                    return app.start_recording(m.group(1), best, player.strip() if player else None, source)
                return self.handle_api(start)
            if path == "/api/ayarlar":
                def save():
                    try:
                        data = json.loads(body or b"{}")
                    except ValueError:
                        raise ApiError(HTTPStatus.BAD_REQUEST, "Geçersiz JSON.")
                    return app.save_settings(data)
                return self.handle_api(save)
            if m := re.fullmatch(r"/api/demo/([^/]+)/yeniden-hesapla", path):
                return self.handle_api(lambda: app.stats(m.group(1), refresh=True))
            if path == "/api/en-iyi/montaj":
                def montage():
                    try:
                        data = json.loads(body or b"{}")
                    except ValueError:
                        data = None
                    count = eniyi.parse_count(data)
                    if count is None:
                        raise ApiError(HTTPStatus.BAD_REQUEST, f"adet 1 ile {eniyi.MAX_COUNT} arasında bir sayı olmalı.")
                    ok, player = eniyi.parse_player(data)
                    if not ok:
                        raise ApiError(HTTPStatus.BAD_REQUEST, "oyuncu geçersiz.")
                    share = None
                    if paylas.wants_share(data):  # yeni alanlar yoksa eski hızlı montaj
                        try:
                            share = paylas.parse_options(data)
                        except ValueError as e:
                            raise ApiError(HTTPStatus.BAD_REQUEST, str(e))
                    return app.best_montage(count, share, player)
                return self.handle_api(montage)
            self.send_json({"hata": "Bulunamadı."}, HTTPStatus.NOT_FOUND)

        def send_file(self, base: Path, rel: str):
            if not safe_relative(rel):  # diske dokunmadan: UNC yolu resolve() ile ağa bağlanır
                return self.send_json({"hata": "Dosya bulunamadı."}, HTTPStatus.NOT_FOUND)
            f = (base / rel).resolve()
            if base.resolve() not in f.parents or not f.is_file():
                return self.send_json({"hata": "Dosya bulunamadı."}, HTTPStatus.NOT_FOUND)
            size = f.stat().st_size
            start, end = 0, size - 1
            rng = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range", ""))
            if rng and (rng.group(1) or rng.group(2)):
                if rng.group(1):
                    start = int(rng.group(1))
                    end = min(int(rng.group(2)), size - 1) if rng.group(2) else size - 1
                else:  # son N bayt
                    start = max(size - int(rng.group(2)), 0)
                if start > end:
                    self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(HTTPStatus.PARTIAL_CONTENT)
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            else:
                self.send_response(HTTPStatus.OK)
            ctype = mimetypes.guess_type(f.name)[0] or "application/octet-stream"
            if ctype.startswith("text/") or ctype.endswith(("javascript", "json")):
                ctype += "; charset=utf-8"
            self.send_header("Content-Type", ctype)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(end - start + 1))
            self.end_headers()
            try:
                with open(f, "rb") as fh:
                    fh.seek(start)
                    left = end - start + 1
                    while left > 0 and (chunk := fh.read(min(CHUNK, left))):
                        self.wfile.write(chunk)
                        left -= len(chunk)
            except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError):
                pass  # tarayıcı videoyu atladı/kapattı

    return Handler


def already_running(url: str) -> bool:
    """Bu portta bir cs-klip arayüzü yanıt veriyor mu."""
    import urllib.request

    try:
        with urllib.request.urlopen(url + "api/kontrol", timeout=2) as r:
            return "hazir" in json.loads(r.read())
    except (OSError, ValueError):
        return False


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="cs-klip arayüzü")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--ayarlar", type=Path, default=ROOT / "ayarlar.json")
    ap.add_argument("--tarayici-acma", action="store_true", help="tarayıcıyı otomatik açma")
    ap.add_argument("--otomatik", action="store_true",
                    help="yeni demoları izle ve CS2/FACEIT kapalıyken sırayla kaydet (otomatik.py izle ile aynı)")
    args = ap.parse_args()

    mimetypes.add_type("video/mp4", ".mp4")
    mimetypes.add_type("text/javascript", ".js")
    url = f"http://127.0.0.1:{args.port}/"
    if already_running(url):  # kısayola ikinci kez tıklanınca: açık arayüzü göster, yenisini başlatma
        print(f"Arayüz zaten açık: {url}")
        if not args.tarayici_acma:
            webbrowser.open(url)
        return
    app = App(load_config(args.ayarlar), args.ayarlar)
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(app))
    print(f"Arayüz: {url}  (kapatmak için Ctrl+C)")
    if args.otomatik:
        threading.Thread(target=otomatik.calistir, args=(app.cfg, args.ayarlar), daemon=True).start()
    if not args.tarayici_acma:
        threading.Timer(0.5, webbrowser.open, args=(url,)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
