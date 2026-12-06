"""
Ouve o que o streamer fala no corte (reconhecimento de fala grátis, roda no próprio PC).
Serve pra deixar o texto do vídeo e o título ligados ao que acontece no corte.
Se o componente não estiver instalado, o programa funciona igual, só sem essa parte.
"""
import logging
import threading

log = logging.getLogger("recorder")
_model = None
_failed = False
_error = ""
_lock = threading.Lock()
TIMES = []                       # (segundos de áudio, segundos que levou) dos últimos pedaços ouvidos
_urgent = [0]                    # quantos pedidos das lives estão esperando (eles passam na frente dos VODs)
_ulock = threading.Lock()
MODEL = "base"  # leve (~150 MB). Baixa sozinho na primeira vez.


def status():
    """Pro painel: o reconhecimento de fala está funcionando?"""
    from . import config as C
    if not available():
        log_txt = ""
        try:
            log_txt = (C.DATA_DIR / "fala_instalacao.log").read_text(encoding="utf-8", errors="ignore").strip()[-400:]
        except OSError:
            pass
        return {"state": "nao_instalado", "error": log_txt}
    if _failed:
        return {"state": "erro", "error": _error}
    return {"state": "pronto" if _model is not None else "instalado", "error": ""}


def retry():
    """Tenta de novo depois de um erro (ex: a internet caiu enquanto baixava o modelo)."""
    global _failed, _error
    _failed, _error = False, ""


def available():
    try:
        import faster_whisper  # noqa: F401
        return True
    except Exception:
        return False


def transcribe(path, urgent=False):
    """Retorna [(inicio, fim, texto)] em segundos, [] se ninguém falou, ou None se não deu pra ouvir.
    (sem o tempo de cada palavra: bem mais leve, usado pra ouvir as lives e os VODs)
    urgent=True: pedido da live ao vivo, passa na frente do resto."""
    r = transcribe_words(path, words=False, urgent=urgent)
    return None if r is None else r[0]


def load_audio(path):
    """
    Lê o áudio com o ffmpeg (mono, 16 kHz) e entrega pronto pro reconhecimento de fala.
    O faster-whisper 1.2.1 lê o áudio com a peça "av", e a versão nova dela (19) não aceita mais o jeito que ele usa
    (erro "open() got an unexpected keyword argument 'metadata_errors'"). Lendo aqui, isso não importa mais.
    """
    import subprocess
    import numpy as np
    from .render import NO_WINDOW
    r = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-vn", "-ac", "1", "-ar", "16000", "-f", "f32le", "-"],
                       capture_output=True, creationflags=NO_WINDOW, timeout=600)
    if r.returncode != 0:
        raise RuntimeError("ffmpeg não conseguiu ler o áudio: " + r.stderr.decode("utf-8", "ignore")[:150])
    return np.frombuffer(r.stdout, np.float32).copy()


_last_use = [0.0]


def _unload_loop():
    """Modo leve: se a fala ficar 3 minutos sem uso, tira o modelo da memória (carrega de novo quando precisar)."""
    import gc
    import time as _t
    while True:
        _t.sleep(30)
        global _model
        try:
            from . import settings as _s
            light = bool(_s.get("leve"))
        except Exception:
            light = False
        if light and _model is not None and _t.time() - _last_use[0] > 180 and _lock.acquire(blocking=False):
            try:
                _model = None
                gc.collect()
                log.info("🧹 Modo leve: reconhecimento de fala tirado da memória (volta sozinho quando precisar).")
            finally:
                _lock.release()


threading.Thread(target=_unload_loop, daemon=True).start()


def transcribe_words(path, words=True, urgent=False):
    """Igual ao transcribe, mas também com o tempo de cada palavra: (frases, [(inicio, fim, palavra)]) ou None."""
    global _model, _failed
    if _failed or not available():
        return None
    import time as _t
    if urgent:
        with _ulock:
            _urgent[0] += 1
    else:
        while _urgent[0] > 0:                 # a live está esperando: deixa ela ir primeiro
            _t.sleep(0.2)
    while True:                               # VOD que entrou junto com a live: dá a vez pra ela
        _lock.acquire()
        if urgent or _urgent[0] == 0:
            break
        _lock.release()
        _t.sleep(0.05)
    try:
        if True:
            if urgent:
                with _ulock:
                    _urgent[0] -= 1
                urgent = False
            if _model is None:
                from faster_whisper import WhisperModel
                log.info("🗣 Preparando o reconhecimento de fala (na 1ª vez baixa ~150 MB, pode demorar uns minutos)…")
                import os
                threads = max(2, min(8, (os.cpu_count() or 4) // 2))   # metade do processador: sobra pro resto
                try:
                    from . import settings as _s
                    if _s.get("leve"):
                        threads = 2                      # modo leve: menos memória e processador
                except Exception:
                    pass
                _model = WhisperModel(MODEL, device="cpu", compute_type="int8", cpu_threads=threads)
            _last_use[0] = _t.time()
            audio = load_audio(path)
            if len(audio) < 1600:                       # menos de 0,1 s: nada pra ouvir
                return [], []
            _t0 = _t.time()
            segs, _ = _model.transcribe(audio, language="pt", vad_filter=True, beam_size=1,
                                        condition_on_previous_text=False, word_timestamps=words)
            want_words = words
            lines, words = [], []
            for s in segs:
                if s.text.strip():
                    lines.append((float(s.start), float(s.end), s.text.strip()))
                for w in ((s.words or []) if want_words else []):
                    if w.word.strip():
                        words.append((round(float(w.start), 2), round(float(w.end), 2), w.word.strip()))
            TIMES.append((len(audio) / 16000, _t.time() - _t0))
            del TIMES[:-20]
            return lines, words
    except Exception as e:
        if urgent:
            with _ulock:
                _urgent[0] -= 1
            urgent = False
        global _error
        _failed = True
        _error = str(e)[:300]
        log.warning("⚠ O reconhecimento de fala não funcionou (%s). Os cortes continuam saindo normalmente, só sem ouvir a fala.", str(e)[:120])
        return None
    finally:
        _lock.release()
