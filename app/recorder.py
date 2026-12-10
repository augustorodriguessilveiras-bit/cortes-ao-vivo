"""
Um ChannelWorker por canal:
  - verifica se o canal está ao vivo
  - grava o vídeo ORIGINAL da live em pedaços (buffer rotativo), sem gravar tela
  - mede o volume do áudio e a velocidade do chat a cada segundo
  - dá uma nota de 0 a 10 pra cada segundo e gera o corte nos picos
"""
import logging
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

import numpy as np

from . import config as C
import json

from . import db, meta, quality, render, rules, settings, smart, sources, transcribe
from .procs import safe_unlink
from .chat import TwitchChat
from .kickchat import KickChat

log = logging.getLogger("recorder")

# Cortes montados um de cada vez (não disputa o PC com as gravações)
CLIP_POOL = ThreadPoolExecutor(max_workers=1)
RENDER_TIMES = deque(maxlen=20)  # quanto tempo cada corte de live levou pra ficar pronto (segundos)
# Fila só das suas edições (editar, estilo, câmera, texto...): não espera os cortes automáticos
EDIT_POOL = ThreadPoolExecutor(max_workers=1)
_edit_q = []
_edit_now = [None]
_edit_lock = threading.Lock()


def queue_render(clip_id):
    """Põe o corte na fila das edições (se já estiver esperando, não duplica: ele usa a edição mais nova)."""
    with _edit_lock:
        if clip_id in _edit_q:
            return
        _edit_q.append(clip_id)
    EDIT_POOL.submit(_run_edit, clip_id)


def _run_edit(clip_id):
    with _edit_lock:
        if clip_id in _edit_q:
            _edit_q.remove(clip_id)
        _edit_now[0] = clip_id
    try:
        render_vertical_for(clip_id)
    finally:
        _edit_now[0] = None


def edit_queue():
    with _edit_lock:
        return _edit_now[0], list(_edit_q)


def make_horizontal_for(clip_id):
    """Horizontal pra baixar (com o pedaço escolhido e a marca d'água). Só é feito quando você pede."""
    c = db.query("SELECT * FROM clips WHERE id=?", (clip_id,))[0]
    h = C.CLIPS_DIR / c["file_h"]
    wm = rules.mark_for(c["channel_name"])
    trim = effective_trim(c)
    if not wm and not trim:
        return h
    hw = h.with_name(h.name.replace("_h.mp4", "_hw.mp4"))
    v = C.CLIPS_DIR / c["file_v"] if c.get("file_v") else None
    if c.get("file_hw") and hw.exists() and (not v or not v.exists() or hw.stat().st_mtime >= v.stat().st_mtime):
        return hw                                            # já está feito e atualizado
    tmp_h = hw.with_name(hw.stem + ".novo.mp4")
    render.horizontal_final(h, tmp_h, wm, trim, audio_mode=settings.get("audio_mode"),
                            wm_style=render.pick_styles(clip_id, c.get("cap_style"), c.get("cap_font"), c.get("wm_style"))[2])
    tmp_h.replace(hw)
    db.update("clips", clip_id, {"file_hw": rel(hw)})
    return hw
SR = 8000  # taxa de amostragem usada para medir o áudio


def clip_paths(channel_id, name):
    d = C.CLIPS_DIR / str(channel_id)
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{name}_h.mp4", d / f"{name}_v.mp4", d / f"{name}.jpg"


def rel(p):
    return Path(p).relative_to(C.CLIPS_DIR).as_posix()


def listen(h, cs, ce):
    """
    Ouve o vídeo guardado (que tem sobra antes e depois). Retorna:
      (frases do vídeo todo, frases só do corte com o tempo contando do começo do corte, palavras) ou (None, None, []).
    """
    r = transcribe.transcribe_words(h)
    if r is None:
        return None, None, []
    lines, words = r
    core = [(max(0.0, s - cs), min(ce, e) - cs, t) for s, e, t in lines if e >= cs and s <= ce]
    return lines, core, words


def _levels_db(h):
    import math
    return [20 * math.log10(x + 1e-6) for x in render.second_levels(h)]


def extra_fields(h, cs, ce, peak, lines, words, theme=None, natural=True):
    """Campos novos do corte: onde está o corte dentro do vídeo guardado, começo/fim esperto e as palavras."""
    _, _, hdur = render.probe(h)
    ce = min(ce, hdur) if hdur else ce
    out = {"core_start": round(cs, 2), "core_end": round(ce, 2), "peak_rel": round(peak, 2) if peak is not None else None,
           "style": settings.get("style"), "words": json.dumps(words) if words else None}
    if theme == "futebol" and peak is not None and natural:
        # futebol: começo e fim naturais (a jogada + a reação), cada corte com um tamanho
        try:
            sw = smart.fut_window(lines, _levels_db(h), peak, hdur or ce, settings.get("dur_futebol"))
        except Exception:
            sw = None
        if sw:
            out.update(smart_start=sw[0], smart_end=sw[1])
        return out
    if peak is not None and natural:
        # corte normal: começo e fim naturais em volta do momento (cada um com um tamanho, não 1 minuto cravado)
        try:
            nat = smart.clip_window(lines, _levels_db(h), peak, hdur or ce, float(settings.get("dur")))
        except Exception:
            nat = None
        if nat:
            out.update(core_start=nat[0], core_end=nat[1])
    sw = smart.smart_window(lines, peak, hdur or ce, max_len=max(20.0, ce - cs)) if lines else None
    if sw:
        out.update(smart_start=sw[0], smart_end=sw[1])
    return out


def part_meta(m, n):
    """Título e texto da parte do react: 'PARTE 1 · ...'."""
    m = dict(m)
    m["title"] = f"PARTE {n} · {m.get('title') or ''}".strip(" ·")
    if m.get("overlay"):
        m["overlay"] = f"PARTE {n}\n{m['overlay']}"
    return m


def after_insert(clip_id):
    """Depois de criar o corte: avisa se for repetido e monta o vertical."""
    try:
        other = smart.find_dup(clip_id)
        if other:
            log.info("♻ Esse corte parece repetido de outro que já existe (o mesmo momento). Marquei no painel.")
    except Exception:
        log.debug("não deu pra checar repetido", exc_info=True)
    render_vertical_for(clip_id)


def effective_trim(c):
    """Pedaço do vídeo guardado que vira o corte (no máximo o tamanho que o campeonato aceita)."""
    t = _effective_trim(c)
    mx = (rules.for_channel(c.get("channel_name")) or {}).get("max_len")
    if mx and t and t[0] is not None and t[1] is not None and t[1] - t[0] > mx and c.get("trim_end") is None:
        t = (t[0], t[0] + mx)
    return t


def _effective_trim(c):
    if c.get("trim_start") is not None or c.get("trim_end") is not None:
        return c.get("trim_start"), c.get("trim_end")
    if (c.get("style") == "dinamico" or c.get("theme") == "futebol") and c.get("smart_start") is not None:
        return c["smart_start"], c["smart_end"]
    if c.get("core_start") is not None:
        return c["core_start"], c["core_end"]
    return None


_clip_locks = {}


def _put_video(tmp, v):
    """Troca o vídeo antigo pelo novo. No Windows, o vídeo que você assistiu no painel pode ficar 'preso'
    e não dá pra substituir: aí o novo é salvo com outro nome (e o antigo é apagado quando der)."""
    import re as _re
    for _ in range(6):
        try:
            tmp.replace(v)
            return v
        except OSError:
            time.sleep(0.5)
    base = _re.sub(r"_e\d+$", "", v.stem)
    new = v.with_name(f"{base}_e{int(time.time())}{v.suffix}")
    tmp.replace(new)
    safe_unlink(v)
    log.info("🔁 O vídeo antigo estava aberto no painel; o editado foi salvo com outro nome.")
    return new


def render_vertical_for(clip_id):
    """(Re)faz o vertical. Um de cada vez por corte: se você editar enquanto ele ainda está sendo montado,
    a sua edição espera e é feita depois (antes as duas rodavam juntas e a antiga podia apagar a sua)."""
    with _edit_lock:
        lk = _clip_locks.setdefault(clip_id, threading.Lock())
    with lk:
        _render_vertical(clip_id)


def keep_segments(ts, te, cuts):
    """O que sobra de [ts, te] depois de tirar os pedaços (cuts)."""
    out, a = [], ts
    for x, y in sorted(cuts or []):
        x, y = max(ts, x), min(te, y)
        if y <= x:
            continue
        if x - a >= 0.2:
            out.append((a, x))
        a = max(a, y)
    if te - a >= 0.2:
        out.append((a, te))
    return out


def montage(h, segs, out):
    """Junta os pedaços que ficaram num vídeo só (o editor 'tirar um pedaço do meio')."""
    has_a = render.has_audio(h)
    parts, labels = [], ""
    for i, (a, b) in enumerate(segs):
        parts.append(f"[0:v]trim=start={a:.3f}:end={b:.3f},setpts=PTS-STARTPTS[v{i}]")
        if has_a:
            parts.append(f"[0:a]atrim=start={a:.3f}:end={b:.3f},asetpts=PTS-STARTPTS[a{i}]")
        labels += f"[v{i}]" + (f"[a{i}]" if has_a else "")
    flt = ";".join(parts) + f";{labels}concat=n={len(segs)}:v=1:a={1 if has_a else 0}[v]" + ("[a]" if has_a else "")
    render.run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(h), "-filter_complex", flt,
                "-map", "[v]", *(["-map", "[a]"] if has_a else []), *render.venc("master"), *render.AENC,
                "-movflags", "+faststart", str(out)], timeout=1800)
    return out


def _render_vertical(clip_id):
    c = db.query("SELECT * FROM clips WHERE id=?", (clip_id,))[0]
    h = C.CLIPS_DIR / c["file_h"]
    mont = None
    v = C.CLIPS_DIR / (c["file_v"] or c["file_h"].replace("_h.mp4", "_v.mp4"))
    thumb = C.CLIPS_DIR / (c["thumb"] or c["file_h"].replace("_h.mp4", ".jpg"))
    tmp = v.with_name(v.stem + ".novo.mp4")
    try:
        wm = rules.mark_for(c["channel_name"])   # marca d'água (texto) ou Lower (arquivo) do campeonato
        rule_ = rules.for_channel(c["channel_name"]) or {}
        if (c.get("wm_kind") or rule_.get("wm_kind") or settings.get("wm_kind")) == "texto" and rule_.get("watermark"):
            wm = rule_["watermark"]             # você escolheu a marca d'água em texto (com os estilos)
        rule = rules.for_channel(c["channel_name"])
        if rule and rule.get("lower") and not wm:
            log.warning("⚠ %s: falta enviar o Lower do campeonato. O corte saiu sem ele; envie no painel e refaça.", c["channel_name"])
        on = c.get("overlay_on") is None or bool(c.get("overlay_on"))
        caption = (c["overlay"] or "") if on else ""
        trim = effective_trim(c)
        cuts = json.loads(c["cuts"]) if c.get("cuts") else None
        if cuts:
            # você tirou pedaços do meio: junta o que ficou e monta em cima disso
            _, _, hdur = render.probe(h)
            ts0, te0 = (trim[0] or 0.0, trim[1] or hdur) if trim else (0.0, hdur)
            segs = keep_segments(ts0, te0, cuts)
            if segs and len(segs) > 1 or (segs and (segs[0][0] > ts0 + 0.1 or segs[0][1] < te0 - 0.1)):
                mont = montage(h, segs, h.with_name(h.stem + ".montado.mp4"))
                h, trim = mont, None
        dyn = c.get("style") == "dinamico"
        subs_on = bool(c.get("subs_on"))     # legenda só se você ligar no editor (o dinâmico não legenda)
        zoom_on = bool(c["zoom_on"]) if c.get("zoom_on") is not None else dyn
        words = json.loads(c["words"]) if c.get("words") and not mont else None   # com pedaços tirados, o tempo das palavras muda
        if (subs_on or zoom_on) and words is None and transcribe.available() and not mont:
            r = transcribe.transcribe_words(h)            # corte antigo: ouve agora pra ter as palavras
            if r is not None:
                words = r[1]
                db.update("clips", clip_id, {"words": json.dumps(words)})
        zooms = []
        if zoom_on and not mont:
            _, _, hdur = render.probe(h)
            ts, te = (trim[0] or 0.0, trim[1] or hdur) if trim else (0.0, hdur)
            zooms = smart.zoom_moments(words, smart.group_words(words), ts, te, c.get("peak_rel"))
        cap_win = (c.get("cap_start"), c.get("cap_end")) if c.get("cap_start") is not None or c.get("cap_end") is not None else None
        wm_pos = (c["wm_x"], c["wm_y"]) if c.get("wm_x") is not None and c.get("wm_y") is not None else None
        # podcast (vídeo com várias pessoas): tela cheia em pé seguindo quem aparece, como os cortes editados à mão
        sc = json.loads(c["scene"]) if c.get("scene") else {}
        lay = c.get("layout") or "auto"
        # ligado sozinho nos podcasts; em qualquer outro corte, quando você liga no editor
        track = (sc.get("track") is True or (c.get("theme") == "podcast" and sc.get("track", True))) \
            and lay in ("auto", "full") and not sc.get("kf")
        if track:
            lay = "full"
            if c.get("cap_y") is None:
                c["cap_y"] = 0.1             # título em cima, como nos cortes de podcast
        used = render.make_vertical(h, tmp, thumb, cam=c["cam"], caption=caption,
                                    cap_secs=settings.get("ov_secs"), layout=lay, watermark=wm, track=track,
                                    trim=trim, cap_win=cap_win, cap_y=c.get("cap_y"), wm_pos=wm_pos, wm_scale=c.get("wm_size") or 1.0,
                                    audio_mode=settings.get("audio_mode"),
                                    subs=words if subs_on else None, sub_y=c.get("sub_y"), zooms=zooms,
                                    styles=(rules.for_channel(c["channel_name"]) or {}).get("styles")
                                    or render.pick_styles(clip_id, c.get("cap_style"), c.get("cap_font"), c.get("wm_style")),
                                    blurs=json.loads(c["blurs"]) if c.get("blurs") else None,
                                    game={"x": c.get("game_x"), "y": c.get("game_y"), "zoom": c.get("game_zoom"),
                                          "fit": bool(c.get("game_fit"))},
                                    cap_scale=c.get("cap_size") or 1.0,
                                    scene=json.loads(c["scene"]) if c.get("scene") else None,
                                    music=(C.CLIPS_DIR / c["music_file"], c.get("music_vol")) if c.get("music_file") else None)
        v = _put_video(tmp, v)
        # o horizontal pra baixar agora só é feito quando você clica em "⬇ Horizontal" (metade do trabalho a cada edição)
        if c.get("file_hw"):
            safe_unlink(C.CLIPS_DIR / c["file_hw"])
            db.update("clips", clip_id, {"file_hw": None})
        db.update("clips", clip_id, {"audio_info": getattr(render.make_vertical, "last_audio", None)})
        found = getattr(render.make_vertical, "last_cam", None)
        if found and not c["cam"]:
            db.update("clips", clip_id, {"cam": found})
            log.info("📷 %s: achei a webcam sozinho no corte (dá pra ajustar em 📐 Formato / câmera)", c["channel_name"])
        db.update("clips", clip_id, {"file_v": rel(v), "thumb": rel(thumb), "rendering": 0,
                                     "created_at": time.time(), "layout_used": used, "overlay_applied": caption,
                                     "style_used": ("legenda " if subs_on and words else "") + ("zoom" if zooms else "")})
        if used == "full" and (c.get("layout") or "auto") == "auto":
            log.info("🎥 %s: o streamer estava em tela cheia na câmera, então o corte saiu na tela toda (vertical)", c["channel_name"])
    except Exception as e:
        log.exception("falha ao refazer o vertical")
        db.update("clips", clip_id, {"rendering": 0, "warn": f"Falhou ao refazer: {str(e)[:200]}"})
        tmp.unlink(missing_ok=True)
    finally:
        if mont:
            safe_unlink(mont)


class ChannelWorker(threading.Thread):
    def __init__(self, ch: dict):
        super().__init__(daemon=True)
        self.id = ch["id"]
        self.url = ch["url"]
        self.name = ch["name"]
        self.platform = ch["platform"]
        self.basedir = C.SEGMENTS_DIR / str(self.id)
        self.segdir = self.basedir
        self.status = "iniciando"
        self.live_since = None
        self.error = ""
        self.score = 0.0
        self.history = deque(maxlen=300)
        self.quality = ""
        self.theme, self._theme_at = "gta", 0.0
        self.foot_until = 0.0            # a fala mostrou que ele está vendo futebol (até esse horário)
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._procs = []
        self._reset_state()

    # ------------------------------------------------------------ controle
    def _reset_state(self):
        self.audio = {}
        self.segments = []
        self.analyzed = set()
        self.analyzed_until = 0.0
        self.scored_until = 0
        self.pending = None
        self.last_peak = 0.0
        self.jobs = []
        self.chat = None
        self.speech = {}                 # segundo -> (nota da fala, frase)
        self.speech_lines = deque()      # tudo o que foi ouvido: (início, fim, frase) no horário da live
        self.speech_until = 0.0          # até onde a fala já foi ouvida
        self.speech_on = False
        self.speech_lag = 0.0
        self.stats = {"momentos": 0, "cortes": 0, "descartados": 0, "pela_fala": 0}
        self.last_clip_at = None
        self.last_seg_at = None
        self.part_start = None           # react de futebol em partes: onde começa a próxima parte
        self.part_n = 0

    def stop(self):
        self._stop.set()
        self._kill()

    def request_manual_clip(self):
        if self.status != "gravando":
            return False
        now = time.time()
        dur = sum(settings.window(self.theme)[:2])
        with self._lock:
            self.jobs.append({"start": now - (dur - 5), "end": now + 5, "score": 10.0,
                              "reasons": ["corte manual"], "peak": now})
        return True

    def latest_frame(self, out):
        """Salva um quadro recente da live (pra marcar a câmera)."""
        segs = [s for s in self.segments if s[1].exists()]
        if not segs:
            return False
        _, path, dur = segs[-1]
        Path(out).unlink(missing_ok=True)
        render.frame_jpg(path, out, t=max(0.0, dur - 1.5))
        return Path(out).exists()

    def info(self):
        return {
            "status": self.status, "live_since": self.live_since, "error": self.error,
            "score": round(min(self.score, 10.0), 1), "history": list(self.history)[::5],
            "buffer_min": round(sum(d for _, _, d in self.segments) / 60, 1),
            "chat": bool(self.chat), "quality": self.quality,
            "chat_status": getattr(self.chat, "status", "conectado") if self.chat else None,
            "speech": ("ouvindo" if self.speech_lag < 150 else f"atrasado {int(self.speech_lag)}s") if self.speech_on else None,
            "stats": dict(self.stats),
        }

    def diag(self):
        """Pro 🩺 Diagnóstico: o que está acontecendo nessa live, com números."""
        now = time.time()
        h = list(self.history)
        return {"name": self.name, "status": self.status, "theme": self.theme,
                "seg_ago": round(now - self.last_seg_at) if self.last_seg_at else None,
                "analysis_lag": round(now - self.analyzed_until) if self.analyzed_until else None,
                "max_recent": max(h) if h else None, "avg_recent": round(sum(h) / len(h), 1) if h else None,
                "secs_scored": len(h), "pending_jobs": len(self.jobs),
                "speech_on": self.speech_on, "speech_lag": round(self.speech_lag) if self.speech_on else None,
                "speech_hits": len(self.speech),
                "chat": getattr(self.chat, "status", "conectado") if self.chat else None,
                "chat_msgs": getattr(self.chat, "total", None) if self.chat else None,
                "last_clip_ago": round(now - self.last_clip_at) if self.last_clip_at else None,
                "live_min": round((now - self.live_since) / 60) if self.live_since else None,
                "stats": dict(self.stats)}

    # ------------------------------------------------------------ loop principal
    def run(self):
        while not self._stop.is_set():
            try:
                src = self._check_live()
                if src:
                    self._record(src)
                    self._stop.wait(10)
                else:
                    if self.status != "offline":
                        log.info("⚫ %s está offline. Fico verificando a cada minuto e começo a gravar quando entrar ao vivo.", self.name)
                    self.status = "offline"
                    self._stop.wait(C.CHECK_INTERVAL)
            except Exception as e:
                log.exception("canal %s", self.name)
                log.warning("⚠ %s: erro (%s). Tento de novo em 30 segundos.", self.name, str(e)[:120])
                self.error = str(e)[:300]
                self.status = "erro"
                self._stop.wait(30)

    def _check_live(self):
        if self.status not in ("offline", "erro"):
            self.status = "verificando"
        if self.platform == "twitch":
            try:
                from streamlink import Streamlink
                if Streamlink().streams(self.url):
                    return "streamlink"
            except Exception:
                pass
            return None
        return sources.is_live(self.url)  # Kick / YouTube: info do yt-dlp

    def _kill(self):
        for p in self._procs:
            if p.poll() is None:
                p.terminate()
        for p in self._procs:
            try:
                p.wait(timeout=10)
            except subprocess.TimeoutExpired:
                p.kill()
        self._procs = []

    def _record(self, src):
        self._reset_state()
        # cada gravação numa pasta nova: se sobrou arquivo preso de antes, não atrapalha
        self.basedir.mkdir(parents=True, exist_ok=True)
        for old in list(self.basedir.iterdir()):
            if old.is_dir():
                shutil.rmtree(old, ignore_errors=True)
            else:
                safe_unlink(old)
        self.segdir = self.basedir / f"g{int(time.time())}"
        self.segdir.mkdir(parents=True, exist_ok=True)
        out = ["-map", "0:v:0", "-map", "0:a:0?", "-c", "copy",
               "-f", "segment", "-segment_time", str(C.SEGMENT_SECONDS),
               "-reset_timestamps", "1", "-strftime", "1", str(self.segdir / "%Y%m%d%H%M%S.ts")]
        logf = open(self.segdir / "ffmpeg.log", "ab")
        if src == "streamlink":
            sl = subprocess.Popen([sys.executable, "-m", "streamlink", "--stdout", "--retry-open", "3",
                                   "--twitch-low-latency", self.url, C.QUALITY],
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, creationflags=render.REC_FLAGS)
            ff = subprocess.Popen(["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", "pipe:0", *out],
                                  stdin=sl.stdout, stderr=logf, creationflags=render.REC_FLAGS)
            sl.stdout.close()
            self._procs = [sl, ff]
            self.quality = "original"
        else:
            inputs = sources.ffmpeg_inputs(src)
            args = []
            for a, u in inputs:
                args += [*a, "-i", u]
            maps = ["-map", "0:v:0", "-map", f"{1 if len(inputs) > 1 else 0}:a:0?"]
            ff = subprocess.Popen(["ffmpeg", "-hide_banner", "-loglevel", "error", *args, *maps, *out[4:]],
                                  stderr=logf, creationflags=render.REC_FLAGS)
            self._procs = [ff]
            self.quality = f"{src['height']}p" if src.get("height") else "original"

        if self.platform == "twitch":
            self.chat = TwitchChat(self.name)
            self.chat.start()
        elif self.platform == "kick":
            self.chat = KickChat(self.name)
            self.chat.start()

        self._update_theme(src if isinstance(src, dict) else None)
        self.status = "gravando"
        self.live_since = time.time()
        self.error = ""
        log.info("🔴 %s entrou ao vivo: gravando", self.name)
        if settings.get("live_speech") and transcribe.available():
            self.speech_on = True
            threading.Thread(target=self._speech_loop, daemon=True).start()
        try:
            while not self._stop.is_set() and all(p.poll() is None for p in self._procs[-1:]):
                self._tick(final=False)
                self._stop.wait(2)
        finally:
            self._kill()
            logf.close()
            self._tick(final=True)
            for f in self.segdir.glob("*.ts"):
                safe_unlink(f)
            if self.chat:
                self.chat.stop()
            self.live_since = None
            self.score = 0.0
            log.info("⚫ %s: parou de gravar (live acabou)", self.name)

    def _update_theme(self, info=None):
        """GTA ou react, pelo título/categoria da live (o streamer pode trocar no meio)."""
        self._theme_at = time.time()
        try:
            info = info or sources.resolve(self.url, "worst")
            new = rules.theme_of(self.name) or sources.guess_theme(info)
            self._title_theme = new
            if time.time() < self.foot_until and self.theme in ("futebol", "rima"):   # a fala diz o que ele está vendo
                new = self.theme
            if new != self.theme:
                log.info("🎮 %s: tema da live agora é %s", self.name,
                         {"gta": "GTA", "futebol": "futebol (reagindo a jogo) ⚽", "rima": "batalha de rima 🎤"}.get(new, "react/outros"))
            self.theme = new
        except Exception:
            pass

    def _tick(self, final):
        if not final and time.time() - self._theme_at > 600:
            self._update_theme()
        self._analyze_new(final)
        self._score()
        if final and self.pending:
            self._queue_pending()
        self._parts(final)
        self._run_jobs(final)
        self._cleanup()

    # ------------------------------------------------------------ análise
    def _analyze_new(self, final):
        files = sorted(self.segdir.glob("*.ts"), key=lambda p: p.stem)
        if not final:
            files = files[:-1]  # o último ainda está sendo escrito
        for p in files:
            if p in self.analyzed:
                continue
            self.analyzed.add(p)
            start = time.mktime(time.strptime(p.stem, "%Y%m%d%H%M%S"))
            r = subprocess.run(["ffmpeg", "-v", "error", "-i", str(p), "-vn", "-ac", "1",
                                "-ar", str(SR), "-f", "s16le", "-"], capture_output=True,
                               creationflags=render.NO_WINDOW)
            a = np.frombuffer(r.stdout, np.int16).astype(np.float32) / 32768
            dur = len(a) / SR if len(a) else C.SEGMENT_SECONDS
            for i in range(len(a) // SR):
                chunk = a[i * SR:(i + 1) * SR]
                self.audio[int(start) + i] = float(20 * np.log10(np.sqrt(np.mean(chunk ** 2)) + 1e-6))
            self.segments.append((start, p, dur))
            self.last_seg_at = time.time()
            self.analyzed_until = max(self.analyzed_until, start + dur)

    # ------------------------------------------------------------ ouvir a fala da live
    SPEECH_WIN = 45      # ouve de 45 em 45 s, com só 5 s repetidos pra não cortar palavra no meio

    def _speech_loop(self):
        """Fica ouvindo o que o streamer fala. Reação/descoberta/bug/risada viram momento, mesmo sem grito."""
        live_started = self.live_since
        while not self._stop.is_set() and self.live_since == live_started and self.status == "gravando":
            segs = [(s, p, d) for s, p, d in list(self.segments) if p.exists()]
            if not segs:
                self._stop.wait(3)
                continue
            end = segs[-1][0] + segs[-1][2]
            start = max(self.speech_until - 5, segs[0][0], end - 150)     # atrasado demais: pula pro recente
            if end - start < self.SPEECH_WIN:
                self._stop.wait(3)
                continue
            use = [(s, p) for s, p, d in segs if s + d > start and s < start + self.SPEECH_WIN]
            if not use:
                self._stop.wait(3)
                continue
            wav = self.segdir / f"_fala_{int(start)}.wav"
            lst = self.segdir / f"_fala_{int(start)}.txt"
            try:
                lst.write_text("".join(f"file '{Path(p).resolve().as_posix()}'\n" for _, p in use), encoding="utf-8")
                t0 = use[0][0]
                render.run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(lst),
                            "-ss", f"{max(0.0, start - t0):.2f}", "-t", str(self.SPEECH_WIN), "-vn", "-ac", "1", "-ar", "16000",
                            str(wav)], timeout=120)
                lines = transcribe.transcribe(wav, urgent=True)     # live passa na frente dos VODs
                if lines is None:                         # o reconhecimento de fala parou de funcionar
                    self.speech_on = False
                    return
                last_end = self.speech_lines[-1][1] if self.speech_lines else 0
                for s, e, text in lines:
                    if start + s >= last_end - 0.3:       # o pedacinho repetido entre um trecho e outro não duplica
                        self.speech_lines.append((start + s, start + e, text))
                for s, e, text in lines:
                    sc = quality.speech_moment(text)
                    if sc:
                        sec = int(start + s)
                        if sc > self.speech.get(sec, (0, ""))[0]:
                            self.speech[sec] = (sc, text)
                        self._speech_hit(sec, sc, text)
                self.speech_until = start + self.SPEECH_WIN
                self.speech_lag = max(0.0, time.time() - self.speech_until)
                self._foot_check()
            except Exception:
                log.debug("falha ao ouvir a fala", exc_info=True)
                self.speech_until = start + self.SPEECH_WIN
            finally:
                safe_unlink(wav)
                safe_unlink(lst)

    def _foot_check(self):
        """Pela fala dos últimos minutos: ele está assistindo futebol? (mesmo com a live com título de GTA)"""
        from .meta import TEAMS
        recent = [t for s, e, t in list(self.speech_lines) if s >= self.speech_until - 240]
        text = " " + " ".join(quality._norm(t) for t in recent) + " "
        hits = len(quality.foot_hits(text)) + sum(text.count(f" {k} ") for k in TEAMS)
        rima = len(quality.rima_hits(text)) + sum(text.count(f" {k} ") for k in ("rima", "batalha", "mc", "round", "freestyle"))
        if rima >= 6 and rima > hits and self.theme != "rima":
            log.info("🎤 %s: pela fala, ele está reagindo a batalha de rima. Os cortes agora saem nesse tema.", self.name)
            self.theme = "rima"
            self.foot_until = time.time() + 600
            return
        if self.theme == "rima" and rima >= 3:
            self.foot_until = time.time() + 600
            return
        if hits >= 5:
            if self.theme != "futebol":
                log.info("⚽ %s: pela fala, ele está assistindo futebol. Os cortes agora saem no modo futebol.", self.name)
            self.theme = "futebol"
            self.foot_until = time.time() + 600            # fica no futebol até 10 min depois do último lance falado
        elif self.theme in ("futebol", "rima") and self.foot_until and time.time() > self.foot_until:
            self.foot_until = 0.0
            self.theme = getattr(self, "_title_theme", "gta")
            log.info("🎮 %s: parou de falar de futebol; voltando pro tema da live.", self.name)

    def _cfg(self):
        """Ajustes com a janela do tema da live (futebol = cortes mais longos)."""
        cfg = dict(settings.get_all())
        cfg["before"], cfg["after"], cfg["gap"] = settings.window(self.theme)
        if rules.more_clips(self.name):          # campeonato que você está: mais cortes
            cfg["min_score"] = cfg["min_score"] * 0.6
            cfg["gap"] = max(12, int(cfg["gap"] * 0.5))
        return cfg

    def _parts(self, final):
        """Futebol: o react inteiro em partes seguidas (Parte 1, Parte 2...), sem pular nada."""
        on = self.theme == "futebol" and bool(settings.get("fut_parts")) and not final
        if on and self.part_start is None and self.segments:
            # a fala só "percebe" o futebol depois de uns minutos: começa um pouco antes
            self.part_start = max(self.segments[0][0], self.analyzed_until - 180)
            self.part_n = 0
            log.info("⚽ %s: vou cortar o react inteiro em partes de ~%ds.", self.name, settings.get("fut_part_len"))
        if self.part_start is None:
            return
        plen = float(settings.get("fut_part_len"))
        lines = [(s, e, t) for s, e, t in list(self.speech_lines) if e >= self.part_start]
        if on:
            if self.analyzed_until - self.part_start < plen * 1.45 + 40:
                return
            cuts = smart.part_cuts(lines, self.audio.get, self.part_start, self.analyzed_until - 40, plen)[:1]
            self.part_start = cuts[0][1]
        else:          # parou o futebol ou a live acabou: o resto, também em partes
            a0, self.part_start = self.part_start, None
            if self.analyzed_until - a0 < 40:
                return
            cuts = smart.part_cuts(lines, self.audio.get, a0, self.analyzed_until, plen)
        with self._lock:
            for a, b in cuts:
                self.part_n += 1
                self.jobs.append({"start": a, "end": b, "score": 6.0, "peak": (a + b) / 2, "part": self.part_n,
                                  "reasons": [f"⚽ react em partes: parte {self.part_n}"]})

    def _speech_hit(self, sec, sc, text):
        """Frase forte ouvida na live: vira corte (se não tiver outro corte perto). Não espera o áudio/chat."""
        cfg = self._cfg()
        if sc < cfg["min_score"]:
            return
        with self._lock:
            near = [j for j in self.jobs if not j.get("part") and abs(j["peak"] - sec) <= cfg["gap"]]
            if abs(sec - self.last_peak) <= cfg["gap"] or near or \
                    (self.pending and abs(self.pending["peak"] - sec) <= cfg["gap"]):
                return
            from . import likes
            liked = likes.match(text)
            tag = f"⭐ assunto que você curte ({', '.join(liked[:2])}): " if liked else "🗣 falou: "
            self.jobs.append({"start": sec - cfg["before"], "end": sec + cfg["after"], "score": sc,
                              "reasons": [f"{tag}“{text.strip()[:50]}”"], "peak": sec})
            self.last_peak = max(self.last_peak, sec)
            self.stats["momentos"] += 1
            self.stats["pela_fala"] += 1
        log.info("🗣 %s: falou algo forte (“%s”). Vou cortar esse momento.", self.name, text.strip()[:60])

    def _score_second(self, t):
        hist = [self.audio[s] for s in range(t - 600, t - 5) if s in self.audio]
        if len(hist) < 60:
            return None, []
        return self._score_signal(t, hist)

    def _score_signal(self, t, hist):
        hist = np.array(hist)
        med = float(np.median(hist))
        mad = float(np.median(np.abs(hist - med))) * 1.4826 + 1.0
        loud = max((self.audio[s] for s in range(t, t + 3) if s in self.audio), default=med)
        a_score = max(0.0, ((loud - med) / mad - 1) * 2.2)
        reasons = [f"áudio +{loud - med:.0f} dB"] if a_score >= 3 else []
        if not self.chat:
            return a_score, reasons
        cur_m, cur_h = self.chat.window(t + 3, t + 18)
        base_m, _ = self.chat.window(t - 600, t - 30)
        base = max(base_m / 38, 2.0)
        ratio = cur_m / base
        c_score = max(0.0, (ratio - 1) * 2.5 + (cur_h / max(cur_m, 1)) * 4 * min(cur_m / 5, 1))
        if ratio >= 1.8:
            reasons.append(f"chat {ratio:.1f}x mais rápido")
        if cur_h >= 3:
            reasons.append(f"{cur_h} msgs de hype/risada")
        return max(c_score, a_score * 0.8) + 0.3 * min(a_score, c_score), reasons

    def _score(self):
        limit = int(self.analyzed_until) - 3
        if self.chat:
            limit = min(limit, int(time.time()) - 18)
        if not self.scored_until and self.segments:
            self.scored_until = int(self.segments[0][0])
        cfg = self._cfg()
        for t in range(self.scored_until, limit):
            score, reasons = self._score_second(t)
            self.scored_until = t + 1
            if score is None:
                continue
            self.score = score
            self.history.append(round(min(score, 10.0), 1))
            p = self.pending
            if p is None:
                if score >= cfg["min_score"] and t - self.last_peak > cfg["gap"]:
                    self.pending = {"peak": t, "score": score, "reasons": reasons, "t0": t}
            elif t - p["t0"] <= 12:
                if score > p["score"]:
                    p.update(peak=t, score=score, reasons=reasons)
            else:
                self._queue_pending()

    def _queue_pending(self):
        p, self.pending = self.pending, None
        self.last_peak = max(self.last_peak, p["peak"])
        self.stats["momentos"] += 1
        if any(r.startswith("🗣") for r in p["reasons"]):
            self.stats["pela_fala"] += 1
        cfg = self._cfg()
        with self._lock:
            self.jobs.append({"start": p["peak"] - cfg["before"], "end": p["peak"] + cfg["after"],
                              "score": p["score"], "reasons": p["reasons"], "peak": p["peak"]})

    # ------------------------------------------------------------ cortes
    def _run_jobs(self, final):
        pad = float(settings.get("pad") or 0)     # sobra antes e depois (pra puxar mais no editor)
        with self._lock:
            ready = [j for j in self.jobs if final or j["end"] + pad <= self.analyzed_until]
            self.jobs = [j for j in self.jobs if j not in ready]
        for j in ready:
            j["pad"] = pad
            segs = [(s, p) for s, p, d in self.segments if s < j["end"] + pad and s + d > j["start"] - pad and p.exists()]
            if not segs:
                continue
            tmp = C.CLIPS_DIR / str(self.id) / "tmp"
            tmp.mkdir(parents=True, exist_ok=True)
            copied = []
            for s, p in segs:
                dst = tmp / f"{int(j['peak'])}_{p.name}"
                shutil.copy2(p, dst)
                copied.append((s, dst))
            lines = self.chat.between(j["start"], j["end"] + 15) if self.chat else []
            log.info("✂ %s: momento forte (%s). Montando o corte…", self.name, " · ".join(j["reasons"]) or "pico")
            j["queued_at"] = time.time()
            CLIP_POOL.submit(self._render, j, copied, lines)

    def _render(self, job, segs, lines):
        name = f"{self.name}_{datetime.fromtimestamp(job['peak']).strftime('%Y%m%d_%H%M%S')}"
        h, v, thumb = clip_paths(self.id, name)
        lst = h.with_suffix(".txt")
        try:
            lst.write_text("".join(f"file '{Path(p).resolve().as_posix()}'\n" for _, p in segs), encoding="utf-8")
            pad = job.get("pad", 0)
            try:
                # rápido: só junta os pedaços já gravados, sem codificar de novo (fica com a qualidade original da live)
                render.run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-f", "concat", "-safe", "0",
                            "-i", str(lst), "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy", "-movflags", "+faststart",
                            str(h)], timeout=600)
                if render.probe(h)[2] < 1:
                    raise RuntimeError("vídeo vazio")
                start = segs[0][0]
            except Exception:
                log.debug("juntar sem codificar falhou; codificando", exc_info=True)
                start = max(job["start"] - pad, segs[0][0])
                render.make_horizontal(["-f", "concat", "-safe", "0", "-i", str(lst)], h,
                                       start - segs[0][0], job["end"] + pad - start)
            cs, ce = max(0.0, job["start"] - start), job["end"] - start     # onde está o corte dentro do vídeo guardado
            cam = (db.query("SELECT cam FROM channels WHERE id=?", (self.id,)) or [{}])[0].get("cam")
            prev = db.query("SELECT title, overlay FROM clips WHERE channel_name=? ORDER BY created_at DESC LIMIT 60", (self.name,))
            gain = max([float(x) for x in __import__("re").findall(r"áudio \+(\d+) dB", " ".join(job["reasons"]))] or [0])
            spoken = speech = None
            words = []
            if self.speech_on:
                # reaproveita o que a escuta da live já ouviu (não precisa ouvir esse pedaço de novo)
                deadline = time.time() + 90
                while (self.speech_on and self.status == "gravando" and self.speech_until < job["end"]
                       and time.time() < deadline and not self._stop.is_set()):
                    time.sleep(2)
                if self.speech_until >= job["end"]:
                    hdur = render.probe(h)[2]
                    spoken = [(s - start, e - start, t) for s, e, t in list(self.speech_lines)
                              if e >= start and s <= start + hdur]
                    speech = [(max(0.0, s - cs), min(ce, e) - cs, t) for s, e, t in spoken if e >= cs and s <= ce]
            if speech is None:
                spoken, speech, words = listen(h, cs, ce)   # o que o streamer falou (só o pedaço do corte conta pra nota)
            peak_rel = job["peak"] - start - cs
            q = quality.evaluate(job["score"], speech, peak_rel)
            part = job.get("part")
            manual = "corte manual" in job["reasons"] or bool(part)
            thr = float(settings.get("discard_below") or 0) * (0.6 if rules.more_clips(self.name) else 1)
            if q["known"] and not manual and thr > 0 and q["final"] < thr:
                log.info("🗑 %s: momento descartado (nota %.1f, abaixo de %.1f). %s", self.name, q["final"], thr,
                         " ".join(q["reasons"]))
                safe_unlink(h)
                self.stats["descartados"] += 1
                return
            m = meta.make_meta(self.name, self.platform, self.url, lines, gain=gain, avoid=[r["title"] for r in prev],
                               speech=speech or [], peak_rel=peak_rel, avoid_hooks=[r["overlay"] for r in prev],
                               theme=self.theme)
            if part:
                m = part_meta(m, part)
            clip_id = db.insert("clips", {
                "channel_id": self.id, "channel_name": self.name, "peak_time": job["peak"],
                "created_at": time.time(), "score": q["final"] if not manual else 10.0,
                "reasons": " · ".join(list(job["reasons"]) + q["reasons"]) or "pico detectado", "file_h": rel(h),
                "platform": self.platform, "url": self.url, "cam": cam, "rendering": 1, "source": "live",
                "features": json.dumps(q["features"]) if q["features"] else None,
                "signal_score": q["signal"], "content_score": q["content"], **m, "part_n": part,
                **extra_fields(h, cs, ce, None if part else job["peak"] - start, spoken, words, m.get("theme"),
                               natural=not part)})
            self.stats["cortes"] += 1
            self.last_clip_at = time.time()
            RENDER_TIMES.append(time.time() - job.get("queued_at", time.time()))
            after_insert(clip_id)
            log.info("✂ corte pronto: %s (nota %.1f)", name, q["final"])
        except Exception:
            log.exception("falha ao gerar corte %s", name)
        finally:
            lst.unlink(missing_ok=True)
            for _, p in segs:
                safe_unlink(p)

    def _cleanup(self):
        limit = time.time() - C.BUFFER_MINUTES * 60
        keep = []
        for s, p, d in self.segments:
            if s + d < limit:
                safe_unlink(p)
                self.analyzed.discard(p)
            else:
                keep.append((s, p, d))
        self.segments = keep
        for k in [k for k in self.audio if k < limit - 600]:
            del self.audio[k]
        for k in [k for k in self.speech if k < limit - 600]:
            self.speech.pop(k, None)
        while self.speech_lines and self.speech_lines[0][1] < limit - 600:
            self.speech_lines.popleft()
        if self.chat:
            self.chat.prune(int(limit) - 600)
