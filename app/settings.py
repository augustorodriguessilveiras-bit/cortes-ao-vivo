"""Ajustes que dá pra mudar pelo painel (salvos em dados/ajustes.json)."""
import json
import threading

from . import config as C

DEFAULTS = {
    "min_score": C.MIN_SCORE,          # nota mínima pra cortar sozinho
    "dur": 60,                         # duração total do corte (segundos); 2/3 antes do pico, 1/3 depois
    "gap": 40,                         # intervalo mínimo entre um momento e outro da mesma live (segundos)
    "live_speech": True,               # ouve a fala das lives o tempo todo pra achar reação sem grito
    "vod_listen_all": True,
    "auto_clean_days": 5,              # apaga sozinho cortes novos que você não olhou depois de X dias (0 = nunca)
    "max_gb": 40,                      # espaço máximo dos cortes; passando, apaga os novos mais antigos (0 = sem limite)            # ouve a fala do VOD inteiro (mais preciso, demora mais)
    "ov_on": True,                     # faixa branca com título dentro do vídeo
    "ov_secs": 10,                     # por quantos segundos (41 = vídeo todo)
    "tags": "#gta6 #gtavi #gta #gta6brasil #cortes #cortesdelive #fyp #viral",
    "vod_max": 15,                     # máximo de cortes por VOD
    "discard_below": 5.0,              # descarta sozinho cortes com nota final abaixo disso (0 = nunca)
    "posted_cleanup": True,            # ao marcar "postado", apaga os vídeos pra liberar espaço
    "audio_mode": "auto",              # auto: só mexe se estiver muito baixo ou estourando · off: nunca mexe
    "pad": 30,                         # sobra guardada antes e depois do corte (pra puxar mais no editor)
    "vod_parallel": 2,                 # quantos VODs são processados ao mesmo tempo (1 a 3)
    "fut_parts": True,                 # futebol: corta o react inteiro em partes (Parte 1, Parte 2...)
    "fut_part_len": 150,               # tamanho de cada parte (segundos)
    "dur_futebol": 120,                # cortes de futebol (streamer reagindo a jogo) são mais longos
    "cap_style": "branco",             # estilo do título nos cortes novos (padrão: faixa branca; "auto" = varia sozinho)
    "cap_font": "classica",            # letra do título
    "pausado": False,                  # montagem pausada (a live continua gravando e achando os momentos)
    "leve": True,                      # modo leve: 1 vídeo montado por vez, menos threads, fala descarregada quando parada
    "wm_kind": "texto",                # marca d'água: "texto" (estilos) ou "imagem" (faixa/Lower do campeonato)
    "wm_style": "escuro",              # estilo da marca d'água
    "sty_v": 2,
    "style": "padrao",                 # estilo dos cortes novos: padrao · dinamico (zoom e começo/fim esperto)
}
_lock = threading.Lock()


def get_all():
    data = dict(DEFAULTS)
    try:
        saved = json.loads(C.SETTINGS_PATH.read_text(encoding="utf-8"))
        if saved.get("sty_v") != DEFAULTS["sty_v"]:      # versão que variava sozinho: volta pro estilo padrão
            for k in ("cap_style", "cap_font", "wm_style"):
                saved.pop(k, None)
        data.update({k: v for k, v in saved.items() if k in DEFAULTS})
    except Exception:
        pass
    dur = max(20, min(90, int(data["dur"])))
    data["dur"] = dur
    data["before"] = round(dur * 2 / 3)        # mais tempo antes: o corte mostra o que levou ao momento
    data["after"] = dur - data["before"]
    data["gap"] = max(15, min(180, int(data["gap"])))
    data["dur_futebol"] = max(45, min(180, int(data["dur_futebol"])))
    data["fut_part_len"] = max(120, min(240, int(data["fut_part_len"])))
    data["cooldown"] = data["gap"]             # nome antigo, usado em alguns lugares
    return data


def window(theme):
    """(segundos antes do momento, segundos depois, intervalo mínimo) pra esse tema."""
    d = get_all()
    if theme == "futebol":
        dur = d["dur_futebol"]
        before = round(dur * 0.6)        # a jogada inteira antes do lance + a reação depois
        return before, dur - before, max(d["gap"], round(dur * 0.6))
    return d["before"], d["after"], d["gap"]


def get(key):
    return get_all()[key]


def update(changes: dict):
    with _lock:
        data = {k: v for k, v in get_all().items() if k in DEFAULTS}
        for k, v in changes.items():
            if k in DEFAULTS:
                data[k] = type(DEFAULTS[k])(v) if not isinstance(DEFAULTS[k], bool) else bool(v)
        if data.get("style") not in ("padrao", "dinamico"):
            data["style"] = "padrao"
        data["pad"] = max(0, min(60, int(data.get("pad", 30))))
        data["vod_parallel"] = max(1, min(3, int(data.get("vod_parallel", 2))))
        if data.get("audio_mode") not in ("auto", "off"):
            data["audio_mode"] = "auto"
        C.SETTINGS_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        return get_all()
