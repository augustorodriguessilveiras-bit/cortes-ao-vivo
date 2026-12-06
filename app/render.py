"""
Montagem dos cortes com ffmpeg, na qualidade original:
  - horizontal (16:9, igual à live)
  - vertical 9:16: câmera em cima + gameplay embaixo (ou gameplay com fundo desfocado)
  - faixa branca com o título nos primeiros segundos
Usa a placa de vídeo (NVIDIA / Intel / AMD) quando existir.
"""
import json
import logging
import os
import re
import subprocess
import threading
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont
from . import config as C

log = logging.getLogger("render")
W, H = 1080, 1920
NO_WINDOW = 0x08000000 if os.name == "nt" else 0  # não abre janelas pretas no Windows
# gravação das lives: prioridade normal (o resto do programa roda com prioridade baixa pra não pesar o PC)
REC_FLAGS = NO_WINDOW | (0x00000020 if os.name == "nt" else 0)   # NORMAL_PRIORITY_CLASS


_heavy = threading.Semaphore(1)       # modo leve: só 1 vídeo sendo montado (codificado) por vez


def _is_light():
    try:
        from . import settings as _s
        return bool(_s.get("leve"))
    except Exception:
        return False


def paused():
    try:
        from . import settings as _s
        return bool(_s.get("pausado"))
    except Exception:
        return False


def run(cmd, **kw):
    cmd = list(cmd)
    heavy = cmd and cmd[0] == "ffmpeg" and "-c:v" in cmd and cmd[cmd.index("-c:v") + 1] != "copy"
    if heavy:
        import time as _t
        while paused():                     # montagem pausada por você: espera (nada se perde, só fica na fila)
            _t.sleep(2)
    if heavy and _is_light():
        # menos memória: o ffmpeg usa menos "trabalhadores" (cada um guarda quadros na memória) e espera a vez
        cmd = [cmd[0], "-filter_complex_threads", "2", "-filter_threads", "2", *cmd[1:-1], "-threads", "2", cmd[-1]]
        with _heavy:
            r = subprocess.run(cmd, capture_output=True, text=True, creationflags=NO_WINDOW, **kw)
    else:
        r = subprocess.run(cmd, capture_output=True, text=True, creationflags=NO_WINDOW, **kw)
    if r.returncode != 0:
        raise RuntimeError(f"ffmpeg falhou: {r.stderr[-600:]}")
    return r


# ------------------------------------------------------------ codificador
_enc = None
_enc_lock = threading.Lock()
ENCODERS = [
    ("NVIDIA", ["-c:v", "h264_nvenc", "-preset", "p5", "-rc", "vbr", "-cq", "19", "-b:v", "0"]),
    ("Intel", ["-c:v", "h264_qsv", "-global_quality", "20"]),
    ("AMD", ["-c:v", "h264_amf", "-quality", "quality", "-rc", "cqp", "-qp_i", "19", "-qp_p", "21"]),
]
X264 = ("processador", ["-c:v", "libx264", "-preset", "veryfast", "-crf", "19"])


def encoder():
    """Descobre uma vez qual codificador funciona neste PC."""
    global _enc
    with _enc_lock:
        if _enc is None:
            _enc = X264
            for name, args in ENCODERS:
                try:
                    run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                         "color=c=black:s=640x360:d=0.2", *args, "-pix_fmt", "yuv420p", "-f", "null", "-"],
                        timeout=20)
                    _enc = (name, args)
                    break
                except Exception:
                    continue
            log.info("🖥 Os vídeos vão ser montados usando: %s", "placa de vídeo " + _enc[0] if _enc[0] != "processador" else "o processador (sem placa de vídeo compatível)")
        return _enc


# Qualidade: o vídeo final (o que você posta) fica com a MESMA qualidade de sempre. O "original" guardado pra editar
# usa um nível acima (medido: a qualidade do vertical final fica igual, 0,805 contra 0,803).
MASTER_Q = {"NVIDIA": ["-cq", "20"], "Intel": ["-global_quality", "21"], "AMD": ["-qp_i", "20", "-qp_p", "22"],
            "processador": ["-crf", "20"]}
FINAL_Q = {}


def _with(args, over):
    out = list(args)
    for i in range(0, len(over), 2):
        if over[i] in out:
            out[out.index(over[i]) + 1] = over[i + 1]
        else:
            out += over[i:i + 2]
    return out


def venc(kind="final"):
    name, args = encoder()
    args = _with(args, (MASTER_Q if kind == "master" else FINAL_Q).get(name, []))
    return [*args, "-pix_fmt", "yuv420p"]


AENC = ["-c:a", "aac", "-b:a", "192k"]


# ------------------------------------------------------------ volume do áudio
def audio_fix(src, ts=0.0, dur=None, mode="auto"):
    """
    Decide o que fazer com o volume do corte, olhando separado:
      - o volume da FALA (o volume típico de cada segundo; um grito sozinho não muda isso)
      - o PICO (o ponto mais alto, normalmente um grito)
    Regras:
      - fala muito baixa e o grito tem espaço: aumenta só o que cabe (o grito nunca passa de -1,5 dB)
      - grito batendo no limite: abaixa o corte inteiro só o necessário (sem esmagar o grito, que distorce)
      - o resto: não mexe (som original da live)
    Retorna (lista de filtros de áudio do ffmpeg, explicação).
    """
    if mode == "off":
        return [], "áudio original"
    try:
        import numpy as np
        seek = ["-ss", f"{ts:.2f}"] + (["-t", f"{dur:.2f}"] if dur else [])
        r = subprocess.run(["ffmpeg", "-v", "error", *seek, "-i", str(src), "-vn", "-ac", "1", "-ar", "48000",
                            "-f", "f32le", "-"], capture_output=True, creationflags=NO_WINDOW, timeout=300)
        a = np.frombuffer(r.stdout, np.float32)
        if len(a) < 48000:
            return [], "áudio original"
        peak = 20 * np.log10(float(np.max(np.abs(a))) + 1e-9)
        secs = a[: len(a) // 48000 * 48000].reshape(-1, 48000)
        rms = 20 * np.log10(np.sqrt(np.mean(secs ** 2, axis=1)) + 1e-9)
        rms = rms[rms > -60]                          # ignora silêncio
        if len(rms) == 0:
            return [], "áudio original"
        speech = float(np.median(rms))                # volume típico (fala/jogo)
    except Exception:
        return [], "áudio original"
    if speech < -32:                                  # fala muito baixa
        gain = min(10.0, -24.0 - speech, -1.5 - peak)  # nunca deixa o pico passar de -1,5 dB
        if gain >= 2:
            return [f"volume={gain:.1f}dB"], f"fala estava baixa: aumentado {gain:.0f} dB (sem estourar)"
        if peak <= -1.0:
            return [], "áudio original (fala baixa, mas o grito já está alto; não deu pra aumentar sem estourar)"
    if peak > -1.0:                                   # grito batendo no limite
        gain = -1.5 - peak
        return [f"volume={gain:.1f}dB"], f"grito batendo no limite: abaixado {abs(gain):.1f} dB pra não estourar"
    return [], "áudio original"


# ------------------------------------------------------------ utilidades
def probe(path):
    r = run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
             "stream=width,height:format=duration", "-of", "json", str(path)])
    j = json.loads(r.stdout)
    st = (j.get("streams") or [{}])[0]
    return int(st.get("width", 1920)), int(st.get("height", 1080)), float(j.get("format", {}).get("duration", 0) or 0)


def frame_jpg(src, out, t=None, sseof=None, width=None):
    """Salva um quadro como JPG. Se o ponto pedido não tiver imagem, tenta pontos anteriores."""
    vf = ["-vf", f"scale={width}:-2"] if width else []
    tries = [["-sseof", str(sseof)]] if sseof is not None else []
    if t is not None:
        tries += [["-ss", f"{x:.2f}"] for x in (t, t * 0.6, t * 0.3)]
    tries.append([])
    Path(out).unlink(missing_ok=True)
    for pre in tries:
        try:                                     # se um ponto der erro, tenta o próximo (antes desistia no 1º erro)
            run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", *pre, "-i", str(src),
                 "-frames:v", "1", "-update", "1", *vf, "-q:v", "3", str(out)], timeout=60)
        except Exception:
            continue
        if Path(out).exists() and Path(out).stat().st_size > 0:
            return True
    return False


def has_audio(path):
    try:
        r = run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=index", "-of", "csv=p=0", str(path)])
        return bool(r.stdout.strip())
    except Exception:
        return False


def even(n):
    return max(2, int(round(n / 2)) * 2)


def cover_crop(sx, sy, sw, sh, dw, dh):
    """Recorte central de (sx,sy,sw,sh) com a proporção dw:dh."""
    ar = dw / dh
    w, h = sw, sw / ar
    if h > sh:
        h, w = sh, sh * ar
    return sx + (sw - w) / 2, sy + (sh - h) / 2, w, h


# ------------------------------------------------------------ faixa do título
_EMOJI = re.compile("[\U0001F000-\U0001FFFF\u2600-\u27BF\uFE0F\u200d]")
FONTS = [
    "C:/Windows/Fonts/ariblk.ttf", "C:/Windows/Fonts/seguibl.ttf", "C:/Windows/Fonts/arialbd.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", "/Library/Fonts/Arial Black.ttf",
]


def _font(size):
    for f in FONTS:
        if Path(f).exists():
            return ImageFont.truetype(f, size)
    return ImageFont.load_default(size)


# ------------------------------------------------------------ estilos (cores e letras) do título e da marca d'água
FONT_DIR = Path(__file__).parent / "static" / "fonts"
FONT_FILES = {"anton": "Anton-Regular.ttf", "archivo": "ArchivoBlack-Regular.ttf", "bangers": "Bangers-Regular.ttf",
              "luckiest": "LuckiestGuy-Regular.ttf", "bebas": "BebasNeue-Regular.ttf"}
FONT_NAMES = {"classica": "Clássica (grossa)", "anton": "Anton (alta)", "archivo": "Archivo Black (larga)",
              "bangers": "Bangers (quadrinho)", "luckiest": "Luckiest Guy (divertida)", "bebas": "Bebas Neue (fina e alta)"}
# título: fundo (None = sem faixa, só letra com contorno), cor da letra
CAP_STYLES = {
    "branco": {"name": "Faixa branca, letra preta", "bg": (255, 255, 255), "fg": (0, 0, 0)},
    "preto": {"name": "Faixa preta, letra branca", "bg": (0, 0, 0), "fg": (255, 255, 255)},
    "amarelo": {"name": "Faixa amarela, letra preta", "bg": (255, 212, 0), "fg": (0, 0, 0)},
    "verde": {"name": "Faixa verde, letra preta", "bg": (139, 255, 43), "fg": (0, 0, 0)},
    "rosa": {"name": "Faixa rosa, letra branca", "bg": (255, 46, 136), "fg": (255, 255, 255)},
    "vermelho": {"name": "Faixa vermelha, letra branca", "bg": (225, 29, 46), "fg": (255, 255, 255)},
    "contorno": {"name": "Sem faixa, letra branca com contorno", "bg": None, "fg": (255, 255, 255)},
    "contorno_amarelo": {"name": "Sem faixa, letra amarela com contorno", "bg": None, "fg": (255, 221, 51)},
    "rasgado": {"name": "Papel rasgado vermelho (torto), letra branca", "bg": (214, 16, 22), "fg": (255, 255, 255), "torn": 1},
    "rasgado_preto": {"name": "Papel rasgado preto (torto), letra branca", "bg": (18, 18, 18), "fg": (255, 255, 255), "torn": 1},
    "rasgado_amarelo": {"name": "Papel rasgado amarelo (torto), letra preta", "bg": (255, 212, 0), "fg": (0, 0, 0), "torn": 1},
    "rasgado_largo": {"name": "Papel rasgado largo, com borda branca", "bg": (205, 8, 14), "fg": (255, 255, 255), "torn": 2},
}


def torn_points_v1(x0, y0, x1, y1, seed, step=14, amp=9):
    """Contorno de papel rasgado (bordas de cima e de baixo serrilhadas). Mesmo desenho pro mesmo texto."""
    import random as _r
    rnd = _r.Random(seed)
    top = [(x, y0 + rnd.uniform(-amp, amp * 0.4)) for x in range(int(x0), int(x1), step)] + [(x1, y0 + rnd.uniform(-amp, 0))]
    bot = [(x, y1 + rnd.uniform(-amp * 0.4, amp)) for x in range(int(x1), int(x0), -step)] + [(x0, y1 + rnd.uniform(0, amp))]
    return top + bot


def torn_points(x0, y0, x1, y1, seed, step=7, amp=9, grow=0):
    """Contorno de papel rasgado: ondas grandes + serrilhado fino nas 4 bordas. grow = quanto a borda sai pra fora."""
    import random as _r
    import math
    rnd = _r.Random(seed)
    ph = [rnd.uniform(0, 6.28) for _ in range(4)]
    wave = lambda x, k: math.sin(x / 90 + ph[k]) * amp * 0.6 + math.sin(x / 37 + ph[k] * 2) * amp * 0.3
    jag = lambda: rnd.uniform(-amp * 0.3, amp * 0.3)
    pts = [(x, y0 - grow + wave(x, 0) + jag()) for x in range(int(x0), int(x1), step)]
    pts += [(x1 + grow + wave(y, 1) * 0.5 + jag(), y) for y in range(int(y0), int(y1), step)]
    pts += [(x, y1 + grow + wave(x, 2) + jag()) for x in range(int(x1), int(x0), -step)]
    pts += [(x0 - grow + wave(y, 3) * 0.5 + jag(), y) for y in range(int(y1), int(y0), -step)]
    return pts


WM_STYLES = {
    "escuro": {"name": "Escura transparente, letra branca", "bg": (0, 0, 0, 165), "fg": (255, 255, 255), "font": "classica"},
    "verde": {"name": "Verde, letra preta (maiúscula)", "bg": (139, 255, 43, 255), "fg": (0, 0, 0), "font": "archivo", "upper": True},
    "branco": {"name": "Branca, letra preta", "bg": (255, 255, 255, 255), "fg": (0, 0, 0), "font": "classica"},
    "preto": {"name": "Preta, letra branca", "bg": (0, 0, 0, 255), "fg": (255, 255, 255), "font": "classica"},
    "amarelo": {"name": "Amarela, letra preta (maiúscula)", "bg": (255, 212, 0, 255), "fg": (0, 0, 0), "font": "archivo", "upper": True},
    "contorno": {"name": "Sem fundo, letra branca com contorno", "bg": None, "fg": (255, 255, 255), "font": "classica"},
    "verdecont": {"name": "Sem fundo, letra verde com contorno (maiúscula)", "bg": None, "fg": (139, 255, 43),
                  "font": "archivo", "upper": True},
}


def pick_styles(clip_id, cap_style=None, cap_font=None, wm_style=None):
    """Estilo de cada corte. 'auto' (ou vazio) = varia sozinho, mas sempre o mesmo pra esse corte."""
    import random as _r
    from . import settings as _s
    rnd = _r.Random(int(clip_id or 0) * 7919)
    cs = cap_style if cap_style in CAP_STYLES else _s.get("cap_style")
    cf = cap_font if cap_font in FONT_NAMES else _s.get("cap_font")
    ws = wm_style if wm_style in WM_STYLES else _s.get("wm_style")
    cs = cs if cs in CAP_STYLES else rnd.choice(list(CAP_STYLES))
    cf = cf if cf in FONT_NAMES else rnd.choice(list(FONT_NAMES))
    ws = ws if ws in WM_STYLES else rnd.choice(list(WM_STYLES))
    return cs, cf, ws


def _font_named(key, size):
    f = FONT_FILES.get(key)
    if f and (FONT_DIR / f).exists():
        return ImageFont.truetype(str(FONT_DIR / f), size)
    return _font(size)


_KEEP = re.compile(r"[^\w\s.,!?:;'\"()\-/@#%&+*]")


def clean_text(text):
    """Tira emoji e símbolos que a letra não tem (apareciam como um quadradinho/caractere estranho)."""
    return re.sub(r"\s+", " ", _KEEP.sub("", _EMOJI.sub("", text or ""))).strip()


def caption_png(text, out, style="branco", font_key="classica", scale=1.0):
    """Faixa do título (1080 de largura). Respeita as quebras de linha (Enter). scale = tamanho da letra. Retorna a altura."""
    paras = [clean_text(p).upper() for p in (text or "").replace("\r", "").split("\n")]
    paras = [p for p in paras if p]
    if not paras:
        return 0
    st = CAP_STYLES.get(style, CAP_STYLES["branco"])
    max_w = W * {1: 0.72, 2: 0.86}.get(st.get("torn"), 0.92)
    scale = max(0.5, min(2.0, float(scale or 1.0)))
    size = int(W * (0.066 if font_key in ("anton", "bebas") else 0.056) * scale * {1: 1.45, 2: 1.32}.get(st.get("torn"), 1))
    max_lines = max(3, len(paras)) + (1 if scale > 1.15 else 0)
    dummy = ImageDraw.Draw(Image.new("RGB", (10, 10)))
    while True:
        font = _font_named(font_key, size)
        lines = []
        for para in paras:                      # cada linha que você quebrou com Enter continua separada
            cur = ""
            for word in para.split(" "):
                t = f"{cur} {word}".strip()
                if dummy.textlength(t, font=font) <= max_w or not cur:
                    cur = t
                else:
                    lines.append(cur)
                    cur = word
            if cur:
                lines.append(cur)
        if (len(lines) <= max_lines and all(dummy.textlength(l, font=font) <= max_w for l in lines)) or size <= 28:
            break
        size -= 2
    lh, pad = int(size * 1.18), int(size * 0.55)
    band_h = even(lh * len(lines) + pad * 2)
    bg = st["bg"]
    if st.get("torn") == 1:
        # papel rasgado: faixa mais estreita, bordas serrilhadas, sombra e um pouco torta
        m = int(size * 0.9)
        img = Image.new("RGBA", (W, band_h + m * 2), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        x0, x1 = W * 0.08, W * 0.92
        pts = torn_points_v1(x0, m, x1, m + band_h, seed=sum(map(ord, "".join(lines))), amp=max(6, size // 7))
        d.polygon([(x + 6, y + 8) for x, y in pts], fill=(0, 0, 0, 110))      # sombra
        d.polygon(pts, fill=(*bg, 255))
        for i, l in enumerate(lines):
            d.text((W / 2, m + pad + lh * (i + 0.5)), l, font=font, fill=(*st["fg"], 255), anchor="mm")
        img = img.rotate(2.0, resample=Image.BICUBIC, expand=False)
        bb = img.getchannel("A").getbbox() or (0, 0, W, img.height)
        h2 = (bb[3] - bb[1]) // 2 * 2
        img = img.crop((0, bb[1], W, bb[1] + h2))
        img.save(out)
        return h2
    if st.get("torn") == 2:
        # papel rasgado: faixa quase da largura toda, borda branca de papel, vermelho com variação, quase reta
        m = int(size * 0.7)
        img = Image.new("RGBA", (W, band_h + m * 2), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        x0, x1 = W * 0.035, W * 0.965
        sd = sum(map(ord, "".join(lines)))
        amp = max(5, size // 9)
        d.polygon(torn_points(x0, m, x1, m + band_h, sd + 7, amp=amp * 0.7, grow=max(3, size // 22)), fill=(240, 236, 230, 255))  # fibras brancas
        body = torn_points(x0, m, x1, m + band_h, sd, amp=amp)
        mask = Image.new("L", img.size, 0)
        ImageDraw.Draw(mask).polygon(body, fill=255)
        import random as _r
        rnd = _r.Random(sd)
        grad = Image.new("RGBA", img.size)
        gd = ImageDraw.Draw(grad)
        c1, c2 = (min(255, bg[0] + 18), min(255, bg[1] + 10), min(255, bg[2] + 10)), (max(0, bg[0] - 45), max(0, bg[1] - 8), max(0, bg[2] - 8))
        for y in range(img.height):                               # mais claro em cima, mais escuro embaixo
            k = y / max(1, img.height - 1)
            gd.line([(0, y), (W, y)], fill=tuple(int(c1[n] + (c2[n] - c1[n]) * k) for n in range(3)) + (255,))
        for _ in range(int(W * band_h / 2500)):                    # textura de papel (manchinhas)
            x, y, r = rnd.uniform(x0, x1), rnd.uniform(m, m + band_h), rnd.uniform(2, 9)
            v = rnd.randint(-12, 6)
            gd.ellipse([x - r, y - r, x + r, y + r], fill=(max(0, min(255, bg[0] + v)), max(0, bg[1] + v // 3), max(0, bg[2] + v // 3), 255))
        img.paste(grad, (0, 0), mask)
        for i, l in enumerate(lines):
            d.text((W / 2 + 3, m + pad + lh * (i + 0.5) + 4), l, font=font, fill=(0, 0, 0, 70), anchor="mm")
            d.text((W / 2, m + pad + lh * (i + 0.5)), l, font=font, fill=(*st["fg"], 255), anchor="mm")
        img = img.rotate(0.8, resample=Image.BICUBIC, expand=False)
        bb = img.getchannel("A").getbbox() or (0, 0, W, img.height)
        h2 = (bb[3] - bb[1]) // 2 * 2
        img = img.crop((0, bb[1], W, bb[1] + h2))
        img.save(out)
        return h2
    img = Image.new("RGBA", (W, band_h), (*bg, 255) if bg else (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    stroke = {} if bg else {"stroke_width": max(4, size // 8), "stroke_fill": (0, 0, 0, 255)}
    for i, l in enumerate(lines):
        d.text((W / 2, pad + lh * (i + 0.5)), l, font=font, fill=(*st["fg"], 255), anchor="mm", **stroke)
    img.save(out)
    return band_h


# ------------------------------------------------------------ legenda palavra por palavra
SUB_YELLOW = (255, 221, 51, 255)
_PUNCT = re.compile(r"[\"“”«»(),.;:…]+")


def _clean_word(w):
    w = _PUNCT.sub("", clean_text(w)).strip().upper()
    return w


def sub_chunks(words, ts, te, max_words=3, max_chars=16):
    """Agrupa as palavras em pedacinhos de até 3 palavras (o que cabe na tela de uma vez). Tempos contando do ts."""
    ws = [(max(0.0, a - ts), min(te, b) - ts, _clean_word(w)) for a, b, w in (words or []) if b > ts and a < te]
    ws = [w for w in ws if w[2]]
    chunks, cur = [], []
    for w in ws:
        txt = " ".join(x[2] for x in cur + [w])
        if cur and (len(cur) >= max_words or len(txt) > max_chars or w[0] - cur[-1][1] > 0.5):
            chunks.append(cur)
            cur = []
        cur.append(w)
    if cur:
        chunks.append(cur)
    return chunks


def sub_png(chunk, hi, out):
    """Pedacinho da legenda: letras brancas com contorno preto, a palavra falada agora em amarelo."""
    size = int(W * 0.078)
    font = _font(size)
    d0 = ImageDraw.Draw(Image.new("RGB", (10, 10)))
    words = [w[2] for w in chunk]
    space = d0.textlength(" ", font=font)
    while sum(d0.textlength(w, font=font) for w in words) + space * (len(words) - 1) > W * 0.9 and size > 40:
        size -= 4
        font = _font(size)
        space = d0.textlength(" ", font=font)
    stroke = max(4, size // 9)
    hgt = int(size * 1.6)
    img = Image.new("RGBA", (W, hgt), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    total = sum(d.textlength(w, font=font) for w in words) + space * (len(words) - 1)
    x = (W - total) / 2
    for i, w in enumerate(words):
        d.text((x, hgt / 2), w, font=font, anchor="lm", fill=SUB_YELLOW if i == hi else (255, 255, 255, 255),
               stroke_width=stroke, stroke_fill=(0, 0, 0, 255))
        x += d.textlength(w, font=font) + space
    img.save(out)
    return hgt


def subs_track(words, ts, te, base):
    """
    Monta a legenda inteira como uma sequência de imagens com tempo (entra no ffmpeg como um vídeo transparente).
    Retorna (lista_concat, altura, arquivos criados) ou None se não tiver palavra.
    """
    chunks = sub_chunks(words, ts, te)
    if not chunks:
        return None
    dur = te - ts
    base = Path(base)
    files = []
    blank = base.with_name(base.name + ".sub_vazio.png")
    hgt = None
    events = []          # (início, fim, arquivo)
    n = 0
    for ci, ch in enumerate(chunks):
        nxt = chunks[ci + 1][0][0] if ci + 1 < len(chunks) else dur
        end_chunk = min(nxt, ch[-1][1] + 0.35)
        for wi, w in enumerate(ch):
            f = base.with_name(f"{base.name}.sub{n}.png")
            n += 1
            hgt = sub_png(ch, wi, f)
            files.append(f)
            a = w[0] if wi else min(w[0], ch[0][0])
            b = ch[wi + 1][0] if wi + 1 < len(ch) else end_chunk
            events.append((a, max(b, a + 0.06), f))
    Image.new("RGBA", (W, hgt), (0, 0, 0, 0)).save(blank)
    files.append(blank)
    lines, t = [], 0.0
    for a, b, f in events:
        a = max(a, t)
        if b <= a:
            continue
        if a - t > 0.01:
            lines += [f"file '{blank.resolve().as_posix()}'", f"duration {a - t:.3f}"]
        lines += [f"file '{Path(f).resolve().as_posix()}'", f"duration {b - a:.3f}"]
        t = b
    lines += [f"file '{blank.resolve().as_posix()}'", f"duration {max(0.1, dur - t):.3f}",
              f"file '{blank.resolve().as_posix()}'"]
    lst = base.with_name(base.name + ".subs.txt")
    lst.write_text("\n".join(lines) + "\n", encoding="utf-8")
    files.append(lst)
    return lst, hgt, files


def zoom_expr(zooms, amount=0.16):
    """Expressão do zoom rápido nos momentos de reação (entra em 0,2 s, fica ~1,4 s e sai em 0,4 s)."""
    parts = [f"min(1,max(0,(in_time-{t - 0.15:.2f})/0.2))*min(1,max(0,({t + 1.6:.2f}-in_time)/0.4))" for t in zooms]
    return f"1+{amount}*min(1,{'+'.join(parts)})"


def fps_of(path):
    try:
        r = run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=r_frame_rate",
                 "-of", "csv=p=0", str(path)])
        a, b = (r.stdout.strip().split("/") + ["1"])[:2]
        f = float(a) / float(b)
        return r.stdout.strip() if 10 <= f <= 120 else "30"
    except Exception:
        return "30"


# ------------------------------------------------------------ marca d'água
def watermark_png(text, out, width, frac=0.034, style="escuro"):
    """Selo legível com o texto (ex: kick.com/orenatovicente), no estilo escolhido."""
    st = WM_STYLES.get(style, WM_STYLES["escuro"])
    text = text.upper() if st.get("upper") else text
    size = max(18, int(width * frac))
    font = _font_named(st.get("font", "classica"), size)
    d = ImageDraw.Draw(Image.new("RGB", (10, 10)))
    tw = d.textlength(text, font=font)
    pad_x, pad_y = int(size * 0.7), int(size * 0.38)
    w, h = even(tw + pad_x * 2), even(size * 1.2 + pad_y * 2)
    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    g = ImageDraw.Draw(img)
    if st["bg"]:
        radius = h // 2 if st.get("font", "classica") == "classica" else max(6, h // 5)
        g.rounded_rectangle([0, 0, w - 1, h - 1], radius=radius, fill=st["bg"])
        g.text((w / 2, h / 2), text, font=font, fill=(*st["fg"], 255), anchor="mm",
               stroke_width=max(1, size // 18) if st["fg"] == (255, 255, 255) else 0, stroke_fill=(0, 0, 0, 255))
    else:
        g.text((w / 2, h / 2), text, font=font, fill=(*st["fg"], 255), anchor="mm",
               stroke_width=max(3, size // 7), stroke_fill=(0, 0, 0, 255))
    img.save(out)
    return w, h


VIDEO_EXT = (".mp4", ".mov", ".webm", ".mkv")


def lower_input(path, dur):
    """Entrada do ffmpeg pro Lower (imagem fica parada, vídeo repete) + (largura, altura) dele."""
    path = Path(path)
    if path.suffix.lower() in VIDEO_EXT:
        w, h, _ = probe(path)
        return ["-stream_loop", "-1", "-t", f"{dur:.2f}", "-i", str(path)], (w, h)
    with Image.open(path) as im:
        w, h = im.size
        animated = getattr(im, "is_animated", False)
    if animated:      # GIF animado: fica repetindo a animação o corte inteiro
        return ["-stream_loop", "-1", "-t", f"{dur:.2f}", "-i", str(path)], (w, h)
    return ["-loop", "1", "-t", f"{dur:.2f}", "-i", str(path)], (w, h)


def _gif_frames(path, n=10):
    """Alguns quadros de um GIF/WEBP animado (o 1º quadro pode ser vazio: a animação aparece depois)."""
    from PIL import ImageSequence
    out = []
    with Image.open(path) as im:
        total = getattr(im, "n_frames", 1)
        want = {int(i * total / n) for i in range(n)} if total > 1 else {0}
        for i, fr in enumerate(ImageSequence.Iterator(im)):
            if i in want:
                out.append(fr.convert("RGBA").copy())
    return out


_lower_cache = {}


LOWER_W = 0.6     # tamanho padrão do Lower / marca d'água em imagem (60% da largura); dá pra mudar no editor


def lower_info(path):
    """
    Analisa o Lower: cor de fundo pra tirar (ex: azul/verde de chroma key), a área que tem o desenho de verdade
    e onde ele fica no original. Retorna dict com: size (w,h), key (cor hex ou None), box (x,y,w,h em px),
    cx, cy (centro do desenho, 0 a 1) e wfrac (largura do desenho em relação à largura do quadro).
    """
    import numpy as np
    path = Path(path)
    stamp = (str(path), path.stat().st_mtime)
    if stamp in _lower_cache:
        return _lower_cache[stamp]
    is_vid = path.suffix.lower() in VIDEO_EXT
    frames = []
    if is_vid:
        lw, lh, dur = probe(path)
        for frac in (0.05, 0.25, 0.5, 0.75, 0.95):
            tmp = path.with_name(f"_analise_{int(frac * 100)}.png")
            try:
                run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-ss", f"{max(0.0, dur * frac):.2f}", "-i", str(path),
                     "-frames:v", "1", "-update", "1", str(tmp)], timeout=60)
                if tmp.exists():
                    with Image.open(tmp) as im:
                        frames.append(np.asarray(im.convert("RGBA")).astype(np.int16))
            finally:
                tmp.unlink(missing_ok=True)
    else:
        with Image.open(path) as im:
            lw, lh = im.size
        for fr in _gif_frames(path):
            frames.append(np.asarray(fr).astype(np.int16))
    if not frames:
        info = {"size": (lw, lh), "key": None, "box": (0, 0, lw, lh), "cx": 0.5, "cy": 0.5, "wfrac": 1.0}
        _lower_cache[stamp] = info
        return info
    f0 = frames[0]
    h, w = f0.shape[:2]
    has_alpha = bool((f0[..., 3] < 250).mean() > 0.2)
    key = None
    if not has_alpha:
        k = max(4, min(w, h) // 40)
        corners = np.concatenate([f0[:k, :k, :3].reshape(-1, 3), f0[:k, -k:, :3].reshape(-1, 3),
                                  f0[-k:, :k, :3].reshape(-1, 3), f0[-k:, -k:, :3].reshape(-1, 3)])
        med = np.median(corners, axis=0)
        if np.abs(corners - med).max(axis=1).mean() < 25:      # cantos da mesma cor: é fundo pra tirar
            key = med.astype(int)
    mask = np.zeros((h, w), bool)
    for fr in frames:
        if key is not None:
            mask |= np.abs(fr[..., :3] - key).sum(axis=2) > 90
        else:
            mask |= fr[..., 3] > 20
    ys, xs = np.nonzero(mask)
    if len(xs) == 0:
        x0, y0, x1, y1 = 0, 0, w, h
    else:
        pad = int(min(w, h) * 0.01)
        x0, y0 = max(0, xs.min() - pad), max(0, ys.min() - pad)
        x1, y1 = min(w, xs.max() + pad + 1), min(h, ys.max() + pad + 1)
    bw, bh = even(x1 - x0), even(y1 - y0)
    x0, y0 = min(x0, w - bw), min(y0, h - bh)
    info = {"size": (lw, lh), "key": ("0x%02X%02X%02X" % tuple(int(c) for c in key)) if key is not None else None,
            "box": (int(x0), int(y0), int(bw), int(bh)), "cx": float((x0 + bw / 2) / w), "cy": float((y0 + bh / 2) / h),
            "wfrac": float(bw / w)}
    _lower_cache[stamp] = info
    return info


def cutout_png(src, dst, thr=38):
    """
    Imagem parada com fundo de uma cor só (ex: preto): tira SÓ o fundo de fora do desenho (o que encosta nas bordas),
    mantendo o preto de dentro (ex: o fundo da faixa). O brilho em volta vira meio transparente. Salva PNG recortado.
    """
    import numpy as np
    im = Image.open(src).convert("RGBA")
    a = np.asarray(im).astype(np.int16)
    h, w = a.shape[:2]
    k = max(4, min(w, h) // 40)
    corners = np.concatenate([a[:k, :k, :3].reshape(-1, 3), a[:k, -k:, :3].reshape(-1, 3),
                              a[-k:, :k, :3].reshape(-1, 3), a[-k:, -k:, :3].reshape(-1, 3)])
    bg = np.median(corners, axis=0)
    if np.abs(corners - bg).max(axis=1).mean() >= 25 or (a[..., 3] < 250).mean() > 0.2:
        return False                                  # já tem transparência ou não tem um fundo de uma cor só
    dist = np.abs(a[..., :3] - bg).max(axis=2)
    wall = dist >= 90                                 # o desenho de verdade (sem o brilho fraco em volta)
    # dentro do desenho = entre a primeira e a última parte do desenho, na linha E na coluna (o preto de dentro fica)
    rows = np.zeros((h, w), bool)
    for y in np.nonzero(wall.any(axis=1))[0]:
        xs = np.nonzero(wall[y])[0]
        rows[y, xs.min():xs.max() + 1] = True
    cols = np.zeros((h, w), bool)
    for x in np.nonzero(wall.any(axis=0))[0]:
        ys = np.nonzero(wall[:, x])[0]
        cols[ys.min():ys.max() + 1, x] = True
    inside = (rows & cols) | wall
    out = a.copy()
    glow = np.clip(dist * 255 // thr, 0, 255)          # brilho fraco em volta: meio transparente
    out[..., 3] = np.where(inside, 255, glow)
    keep = np.nonzero(out[..., 3] > 25)
    if not len(keep[0]):
        return False
    y0, y1, x0, x1 = keep[0].min(), keep[0].max() + 1, keep[1].min(), keep[1].max() + 1
    Image.fromarray(out[y0:y1, x0:x1].astype("uint8"), "RGBA").save(dst)
    return True


def lower_filter(info, target_w):
    """Filtro: recorta só o desenho, tira o fundo (se tiver) e deixa na largura certa."""
    x, y, bw, bh = info["box"]
    f = f"crop={bw}:{bh}:{x}:{y},"
    if info["key"]:
        f += f"colorkey={info['key']}:0.30:0.12,"
    return f + f"scale={even(target_w)}:-2,"


def lower_preview_png(path, out):
    """Imagem do Lower já sem fundo e recortada (pra prévia no painel)."""
    info = lower_info(path)
    if Path(path).suffix.lower() not in VIDEO_EXT:
        frames = _gif_frames(path)
        if len(frames) > 1 or not info["key"]:
            best = max(frames, key=lambda f: sum(f.getchannel("A").point(lambda a: 255 if a > 20 else 0).histogram()[255:]))
            x, y, bw, bh = info["box"]
            best.crop((x, y, x + bw, y + bh)).save(out)
            return info
    vid = Path(path).suffix.lower() in VIDEO_EXT
    seek = ["-ss", f"{probe(path)[2] * 0.5:.2f}"] if vid else []
    x, y, bw, bh = info["box"]
    vf = f"crop={bw}:{bh}:{x}:{y}" + (f",colorkey={info['key']}:0.30:0.12" if info["key"] else "") + ",format=rgba"
    run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", *seek, "-i", str(path), "-frames:v", "1", "-update", "1",
         "-vf", vf, str(out)], timeout=60)
    return info


def horizontal_final(src, out, text=None, trim=None, audio_mode="auto", wm_style="escuro"):
    """Horizontal pra baixar: com o corte manual (trim) e a marca d'água, se tiver."""
    vw, vh, full = probe(src)
    ts, te = (trim or (0, full))
    ts, te = max(0.0, ts or 0.0), min(full, te or full)
    if te - ts < 1:
        ts, te = 0.0, full
    dur = te - ts
    png = Path(out).with_suffix(".marca.png")
    try:
        inputs = ["-ss", f"{ts:.2f}", "-t", f"{dur:.2f}", "-i", str(src)]
        if isinstance(text, Path):          # Lower (imagem/vídeo do campeonato), sem fundo e recortado
            args, _ = lower_input(text, dur)
            inputs += args
            info = lower_info(text)
            tw = min(vw * 0.45, vw * info["wfrac"] * 0.6)
            flt = f"[1:v]{lower_filter(info, tw)}format=rgba[lw];[0:v][lw]overlay=(W-w)/2:H-h-H*0.04:shortest=1[v]"
        elif text:
            _, h = watermark_png(text, png, vw, frac=0.026, style=wm_style)
            y = int(vh - h - vh * 0.05)
            inputs += ["-loop", "1", "-t", f"{dur:.2f}", "-i", str(png)]
            flt = f"[0:v][1:v]overlay=(W-w)/2:{y}:shortest=1[v]"
        else:
            flt = "[0:v]null[v]"
        afx, _ = audio_fix(src, ts, dur, audio_mode)
        run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", *inputs, "-filter_complex", flt,
             "-map", "[v]", "-map", "0:a:0?", *venc(), *(["-af", ",".join(afx)] if afx else []), *AENC,
             "-movflags", "+faststart", str(out)], timeout=1800)
    finally:
        png.unlink(missing_ok=True)


# ------------------------------------------------------------ cortes
def make_horizontal(inputs, out, offset, dur):
    """
    inputs: lista de argumentos de entrada do ffmpeg já prontos, ex:
      ["-f", "concat", "-safe", "0", "-i", "lista.txt"]   (gravação ao vivo)
      ["-ss", "120", "-i", url]                           (VOD, busca direto no servidor)
    """
    seek = ["-ss", f"{offset:.2f}"] if offset else []
    run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", *inputs, *seek, "-t", f"{dur:.2f}",
         "-map", "0:v:0", "-map", "0:a:0?", *venc("master"), *AENC, "-movflags", "+faststart", str(out)], timeout=1800)


def second_levels(src, ts=0.0, dur=None):
    """Volume (RMS) de cada segundo do trecho. Lista vazia se não der pra ouvir."""
    try:
        import numpy as np
        seek = ["-ss", f"{ts:.2f}"] + (["-t", f"{dur:.2f}"] if dur else [])
        r = subprocess.run(["ffmpeg", "-v", "error", *seek, "-i", str(src), "-vn", "-ac", "1", "-ar", "8000",
                            "-f", "f32le", "-"], capture_output=True, creationflags=NO_WINDOW, timeout=600)
        a = np.frombuffer(r.stdout, np.float32)
        n = len(a) // 8000
        return [float(x) for x in np.sqrt(np.mean(a[: n * 8000].reshape(n, 8000) ** 2, axis=1))] if n else []
    except Exception:
        return []


def loudest_second(src, ts=0.0, dur=None):
    """Segundo mais alto (grito/reação) do trecho, contando do começo do arquivo. None se não der pra ouvir."""
    try:
        import numpy as np
        seek = ["-ss", f"{ts:.2f}"] + (["-t", f"{dur:.2f}"] if dur else [])
        r = subprocess.run(["ffmpeg", "-v", "error", *seek, "-i", str(src), "-vn", "-ac", "1", "-ar", "8000",
                            "-f", "f32le", "-"], capture_output=True, creationflags=NO_WINDOW, timeout=300)
        a = np.frombuffer(r.stdout, np.float32)
        n = len(a) // 8000
        if n < 2:
            return None
        rms = np.sqrt(np.mean(a[: n * 8000].reshape(n, 8000) ** 2, axis=1))
        return ts + float(np.argmax(rms)) + 0.5
    except Exception:
        return None


# ------------------------------------------------------------ formato do vertical
LAYOUTS = {"cam": "Câmera em cima + gameplay", "full": "Tela cheia", "game": "Só gameplay"}


def _frames_faces(h_path, fracs=(0.15, 0.3, 0.45, 0.6, 0.75, 0.9)):
    """Rostos encontrados em alguns quadros do corte: lista (por quadro) de (cx, cy, w, h) de 0 a 1."""
    import cv2
    _, _, dur = probe(h_path)
    casc = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_frontalface_alt2.xml")
    out = []
    for frac in fracs:
        tmp = Path(h_path).with_suffix(f".det{int(frac * 100)}.jpg")
        try:
            if not frame_jpg(h_path, tmp, t=max(0.5, dur * frac), width=960):
                continue
            img = cv2.imread(str(tmp), cv2.IMREAD_GRAYSCALE)
        finally:
            tmp.unlink(missing_ok=True)
        if img is None:
            continue
        ih, iw = img.shape
        faces = casc.detectMultiScale(img, scaleFactor=1.1, minNeighbors=5, minSize=(int(iw * 0.025), int(iw * 0.025)))
        out.append([((x + w / 2) / iw, (y + h / 2) / ih, w / iw, h / ih) for x, y, w, h in faces])
    return out


def face_track(h_path, ts, dur, step=1.0, fps=5):
    """
    Podcast/vídeo com várias pessoas: foca em QUEM ESTÁ FALANDO (a boca que mais mexe; o resto do rosto não conta).
    Se ninguém está falando claramente, fica na mesma pessoa; se ela sumiu (troca de câmera), vai pro rosto maior.
    Retorna [(início em s contando do começo do corte, centro x de 0 a 1)] — troca de pessoa como num corte editado.
    """
    import cv2
    import numpy as _np
    import shutil as _sh
    import tempfile
    d = Path(tempfile.mkdtemp(prefix="rostos_"))
    try:
        run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-ss", f"{ts:.2f}", "-t", f"{dur:.2f}", "-i", str(h_path),
             "-vf", f"fps={fps},scale=640:-2", "-q:v", "4", str(d / "%05d.jpg")], timeout=900)
        casc = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_frontalface_alt2.xml")
        prof = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_profileface.xml")   # rosto de lado

        def detect(g):
            iw_ = g.shape[1]
            ms = (int(iw_ * 0.045), int(iw_ * 0.045))
            out = list(casc.detectMultiScale(g, scaleFactor=1.1, minNeighbors=5, minSize=ms))
            for flip in (False, True):                      # de lado pros dois lados
                gg = cv2.flip(g, 1) if flip else g
                for x, y, w, h in prof.detectMultiScale(gg, scaleFactor=1.1, minNeighbors=5, minSize=ms):
                    x = iw_ - x - w if flip else x
                    if all(abs((x + w / 2) - (a + c / 2)) > c * 0.6 for a, b, c, e in out):   # não repete o mesmo rosto
                        out.append((x, y, w, h))
            return out
        files = sorted(d.glob("*.jpg"))
        per = max(1, int(round(fps * step)))
        pts, prev, last = [], None, None
        votes, faces_win = {}, []
        for n, f in enumerate(files):
            img = cv2.imread(str(f), cv2.IMREAD_GRAYSCALE)
            if img is not None:
                img = cv2.GaussianBlur(img, (3, 3), 0)
                ih, iw = img.shape
                faces = detect(img)
                for x, y, w, h in faces:
                    cx = (x + w / 2) / iw
                    faces_win.append((cx, w / iw))
                    if last is not None and last.shape == img.shape:
                        mouth = (slice(int(y + h * 0.62), int(y + h * 0.98)), slice(int(x + w * 0.22), int(x + w * 0.78)))
                        eyes = (slice(int(y + h * 0.18), int(y + h * 0.45)), slice(int(x + w * 0.15), int(x + w * 0.85)))
                        dm = float(_np.mean(cv2.absdiff(img[mouth], last[mouth]))) if img[mouth].size else 0.0
                        de = float(_np.mean(cv2.absdiff(img[eyes], last[eyes]))) if img[eyes].size else 0.0
                        if de < 25:                                  # cena trocou / mexeu muito: não vale
                            key = next((k for k in votes if abs(k - cx) < 0.06), cx)
                            votes[key] = votes.get(key, 0.0) + max(0.0, dm - 0.7 * de)
                last = img
            if (n + 1) % per == 0 or n == len(files) - 1:        # fim de cada segundo: decide em quem focar
                vis = faces_win
                if votes:
                    k, v = max(votes.items(), key=lambda kv: kv[1])
                    second = sorted(votes.values())[-2] if len(votes) > 1 else 0.0
                    if v > per * 0.25 and v > second * 1.25:      # boca mexendo bem mais que a dos outros: está falando
                        prev = k
                if vis and (prev is None or not any(abs(c - prev) < 0.08 for c, _ in vis)):
                    prev = max(vis, key=lambda q: q[1])[0]       # a pessoa sumiu: vai pro rosto maior
                pts.append(prev)
                votes, faces_win = {}, []
    except Exception:
        log.debug("não deu pra seguir os rostos", exc_info=True)
        return []
    finally:
        _sh.rmtree(d, ignore_errors=True)
    first = next((p for p in pts if p is not None), None)
    if first is None:
        return []
    segs, cur, cand, cand_n = [(0.0, first)], first, None, 0
    for i, p in enumerate(pts):
        p = cur if p is None else p
        if abs(p - cur) < 0.08:
            cand, cand_n = None, 0
            continue
        if cand is not None and abs(p - cand) < 0.08:
            cand_n += 1
        else:
            cand, cand_n = p, 1
        if cand_n >= 3 and i * step - segs[-1][0] >= 4.0:     # mudou mesmo (3 quadros seguidos, 4s+ na anterior): troca
            t0 = (i - 2) * step
            segs.append((round(t0, 2), cand))
            cur, cand, cand_n = cand, None, 0
    return segs[:60]


def _track_x(segs, vw, w):
    """Expressão do ffmpeg pro x do recorte, trocando de pessoa nos momentos certos."""
    xs = [int(min(max(0.0, cx * vw - w / 2), vw - w)) for _, cx in segs]
    expr = str(xs[-1])
    for (t, _), x in reversed(list(zip(segs[1:], xs[:-1]))):
        expr = f"if(lt(t\\,{t:.2f})\\,{x}\\,{expr})"
    return expr


def find_webcam(frames, vw, vh):
    """
    Acha a webcam do streamer: um rosto pequeno que fica PARADO no mesmo lugar em vários quadros
    (rostos do jogo se mexem). Monta a caixa da webcam ao redor dele. Retorna o retângulo (0 a 1) ou None.
    """
    small = [[f for f in fr if 0.022 <= f[2] <= 0.12] for fr in frames]
    best, best_n = None, 0
    for fr in small:
        for f in fr:
            near = [g for other in small for g in other if abs(g[0] - f[0]) < 0.03 and abs(g[1] - f[1]) < 0.04]
            n = len({id(other) for other in small for g in other if g in near})
            if n > best_n:
                best, best_n = near, n
    if not best or best_n < max(3, len(frames) // 2):
        return None
    cx = sum(g[0] for g in best) / len(best)
    cy = sum(g[1] for g in best) / len(best)
    fw = sum(g[2] for g in best) / len(best) * vw          # tamanho do rosto em pixels
    cam_w = min(vw * 0.5, fw * 3.6)                        # webcam mostra cabeça e ombros
    cam_h = min(vh * 0.6, cam_w * 9 / 16)
    x0 = cx * vw - cam_w / 2
    y0 = cy * vh - cam_h * 0.42                             # o rosto fica um pouco acima do meio da webcam
    x0 = max(0.0, min(vw - cam_w, x0))
    y0 = max(0.0, min(vh - cam_h, y0))
    return {"x": float(x0 / vw), "y": float(y0 / vh), "w": float(cam_w / vw), "h": float(cam_h / vh), "auto": True}


def detect_layout(h_path, cam):
    """
    Olha alguns quadros do corte e decide o formato:
      - 'full': o rosto do streamer aparece grande e fora da caixinha da webcam (full cam / só a câmera)
      - 'cam' : gameplay com a webcam no canto (marcada por você ou achada sozinha)
      - 'game': só gameplay
    Retorna (formato, posição horizontal do rosto de 0 a 1, webcam achada sozinha ou None).
    """
    default = ("cam" if cam else "game"), 0.5, None
    try:
        import cv2  # noqa: F401
        frames = _frames_faces(h_path)
    except Exception:
        return default
    hits, xs = 0, []
    for fr in frames:
        if not fr:
            continue
        fx, fy, w, _ = max(fr, key=lambda f: f[2] * f[3])
        in_cam = bool(cam) and cam["x"] - 0.03 <= fx <= cam["x"] + cam["w"] + 0.03 \
            and cam["y"] - 0.03 <= fy <= cam["y"] + cam["h"] + 0.03
        if w >= 0.08 and not in_cam:
            hits += 1
            xs.append(fx)
    if hits >= max(2, len(frames) // 3):
        return "full", sum(xs) / len(xs), None
    if not cam:
        vw, vh, _ = probe(h_path)
        found = find_webcam(frames, vw, vh)
        if found:
            return "cam", 0.5, found
    return default
    _, _, dur = probe(h_path)
    casc = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_frontalface_alt2.xml")
    hits, xs = 0, []
    for frac in (0.2, 0.45, 0.7, 0.9):
        tmp = Path(h_path).with_suffix(f".det{int(frac * 100)}.jpg")
        try:
            if not frame_jpg(h_path, tmp, t=max(0.5, dur * frac), width=640):
                continue
            img = cv2.imread(str(tmp), cv2.IMREAD_GRAYSCALE)
        finally:
            tmp.unlink(missing_ok=True)
        if img is None:
            continue
        ih, iw = img.shape
        faces = casc.detectMultiScale(img, scaleFactor=1.1, minNeighbors=5, minSize=(int(iw * 0.05), int(iw * 0.05)))
        if len(faces) == 0:
            continue
        x, y, w, h = max(faces, key=lambda f: f[2] * f[3])
        fx, fy = (x + w / 2) / iw, (y + h / 2) / ih
        in_cam = bool(cam) and cam["x"] - 0.03 <= fx <= cam["x"] + cam["w"] + 0.03 \
            and cam["y"] - 0.03 <= fy <= cam["y"] + cam["h"] + 0.03
        if w / iw >= 0.08 and not in_cam:
            hits += 1
            xs.append(fx)
    if hits >= 2:
        return "full", sum(xs) / len(xs)
    return default


BS = "\\"     # vírgula escapada dentro do filtro do ffmpeg


def _kf_expr(pts, trans=0.5):
    """Valor que muda no tempo: fica em cada marcação e desliza pra próxima nos últimos 'trans' segundos."""
    pts = sorted(pts)
    expr = str(pts[-1][1])
    for (t0, v0), (t1, v1) in reversed(list(zip(pts, pts[1:]))):
        a = max(t0, t1 - trans)
        k = f"{v0}+({v1 - v0})*max(0{BS},min(1{BS},(t-{a:.2f})/{max(0.05, t1 - a):.2f}))" if v1 != v0 else str(v0)
        expr = f"if(lt(t{BS},{t1:.2f}){BS},{k}{BS},{expr})"
    return expr


def kf_crop(rect_fn, kfs):
    """Recorte com marcações de posição (keyframes do editor). rect_fn(marcação ou None) -> [x, y, w, h].
    Retorna (w, h, x, y) onde x/y podem ser expressões que mudam com o tempo."""
    r = rect_fn(None)
    pts = [(float(k.get("t") or 0), rect_fn(k)) for k in (kfs or []) if k.get("x") is not None][:40]
    if not pts:
        return even(r[2]), even(r[3]), int(r[0]), int(r[1])
    if pts[0][0] > 0.05:
        pts.insert(0, (0.0, pts[0][1]))
    return (even(r[2]), even(r[3]), _kf_expr([(t, int(q[0])) for t, q in pts]), _kf_expr([(t, int(q[1])) for t, q in pts]))


def game_crop(vw, vh, tw, th, default_cx, game):
    """
    Recorte da parte do jogo/vídeo: tamanho certo pro espaço (tw x th), com zoom e posição escolhidos no editor.
    game: {x, y (centro, 0 a 1 do vídeo original), zoom (1 = normal)} · sem game.x/y: o automático (default_cx, meio).
    """
    _, _, bw, bh = cover_crop(0, 0, vw, vh, tw, th)
    z = max(1.0, min(4.0, float((game or {}).get("zoom") or 1)))
    w, h = bw / z, bh / z
    gx, gy = (game or {}).get("x"), (game or {}).get("y")
    cx = float(gx) * vw if gx is not None else default_cx
    cy = float(gy) * vh if gy is not None else vh / 2
    x = min(max(0.0, cx - w / 2), vw - w)
    y = min(max(0.0, cy - h / 2), vh - h)
    return [x, y, w, h]


def censor_chain(src, blurs, dur):
    """
    Censura (borrado, pixelado ou tarja preta) em partes do vídeo vertical, cada uma no seu tempo.
    blurs: [{x, y, w, h (0 a 1 do vídeo vertical), t0, t1 (segundos do corte), kind}]. Retorna (filtro, rótulo final).
    """
    f, cur = "", src
    for i, b in enumerate(blurs or []):
        try:
            x, y = int(max(0, min(1, float(b["x"]))) * W), int(max(0, min(1, float(b["y"]))) * H)
            w, h = int(max(0.02, min(1, float(b["w"]))) * W), int(max(0.02, min(1, float(b["h"]))) * H)
        except (KeyError, TypeError, ValueError):
            continue
        x, y = even(x) - 2 if even(x) > x else even(x), even(y) - 2 if even(y) > y else even(y)
        w, h = even(min(w, W - x)), even(min(h, H - y))
        if w < 8 or h < 8:
            continue
        t0 = max(0.0, float(b.get("t0") or 0))
        t1 = float(b.get("t1")) if b.get("t1") is not None else 1e9
        t1 = min(t1, dur + 1) if dur else t1
        en = f"enable='between(t,{t0:.2f},{t1:.2f})'"
        kind = b.get("kind") or "blur"
        out = f"cz{i}"
        if kind == "preto":
            f += f";[{cur}]drawbox=x={x}:y={y}:w={w}:h={h}:color=black:t=fill:{en}[{out}]"
        else:
            if kind == "pixel":
                fx = f"scale={max(2, w // 28)}:{max(2, h // 28)},scale={w}:{h}:flags=neighbor"
            else:
                r = max(2, min(40, min(w, h) // 5, min(w, h) // 4 - 1))
                fx = f"boxblur={r}:3"
            f += (f";[{cur}]split=2[cza{i}][czb{i}];[czb{i}]crop={w}:{h}:{x}:{y},{fx}[czc{i}];"
                  f"[cza{i}][czc{i}]overlay={x}:{y}:{en}[{out}]")
        cur = out
    return f, cur


def mid_top(fit_h, scene=None):
    """Onde fica o topo do vídeo do meio (você pode subir/descer no editor: scene.mid_y = centro, 0 a 1)."""
    my = (scene or {}).get("mid_y")
    if my is None:
        return (H - fit_h) // 2
    return int(max(0, min(H - fit_h, float(my) * H - fit_h / 2)))


def mid_left(mws, scene=None):
    """Lado esquerdo do vídeo do meio (scene.mid_x = centro, 0 a 1), quando ele é menor que a tela."""
    mx = (scene or {}).get("mid_x")
    w = W * mws
    return int(max(0, min(W - w, (0.5 if mx is None else float(mx)) * W - w / 2)))


def mid_crop(vw, vh, game):
    """Formato 'só o vídeo' no meio: altura na tela e recorte do vídeo, com o zoom (e a posição) do editor."""
    z = max(1.0, min(4.0, float((game or {}).get("zoom") or 1)))
    base = W * vh / vw
    th = even(min(H, base * z))
    extra = (base * z) / th                         # o que sobra de zoom quando já ocupa a tela toda
    g = dict(game or {}, zoom=extra)
    return th, game_crop(vw, vh, W, th, vw / 2, g)


def cam_top_h(vw, vh, cam, scene=None):
    """Altura (px) da parte da câmera em cima. scene.cam_h = tamanho escolhido no editor (0 a 1 da tela)."""
    ch_ = (scene or {}).get("cam_h")
    if ch_:
        return even(H * max(0.2, min(0.8, float(ch_))))
    cw, ch = cam["w"] * vw, cam["h"] * vh
    return even(min(H * 0.42, max(H * 0.28, W / (cw / ch))))


def cam_crop(vw, vh, cam, th, view=None):
    """Recorte da câmera: o quadro da webcam, com zoom e posição escolhidos no editor (view = {x, y, zoom})."""
    a = cover_crop(cam["x"] * vw, cam["y"] * vh, cam["w"] * vw, cam["h"] * vh, W, th)
    if not view or (view.get("x") is None and not view.get("zoom")):
        return a
    z = max(1.0, min(4.0, float(view.get("zoom") or 1)))
    w, h = a[2] / z, a[3] / z
    if w > vw or h > vh:
        k = min(vw / w, vh / h)
        w, h = w * k, h * k
    cx = float(view["x"]) * vw if view.get("x") is not None else a[0] + a[2] / 2
    cy = float(view["y"]) * vh if view.get("y") is not None else a[1] + a[3] / 2
    return [min(max(0.0, cx - w / 2), vw - w), min(max(0.0, cy - h / 2), vh - h), w, h]


def images_png(imgs, out, tw, th):
    """Parte de baixo com 1 ou 2 imagens suas (lado a lado), cada uma com zoom e posição escolhidos."""
    canvas = Image.new("RGB", (tw, th), (0, 0, 0))
    ok = [i for i in imgs if i.get("path") and Path(i["path"]).exists()][:2]
    gap = 6 if len(ok) > 1 else 0
    sw = (tw - gap) // max(1, len(ok))
    for n, im in enumerate(ok):
        src = Image.open(im["path"]).convert("RGB")
        r = game_crop(src.width, src.height, sw, th, src.width / 2, im)
        piece = src.crop((int(r[0]), int(r[1]), int(r[0] + r[2]), int(r[1] + r[3]))).resize((sw, th), Image.LANCZOS)
        canvas.paste(piece, (n * (sw + gap), 0))
    canvas.save(out)
    return len(ok)


def vertical_filter(vw, vh, layout, cam, focus_x, cap_h, cap_secs, dur=0, wm_idx=None, wm_y=0,
                    cap_win=None, cap_yc=None, wm_xc=None, wm_pre="", zooms=None, fps="30", sub_idx=None, sub_y=None,
                    blurs=None, game=None, scene=None, bot_idx=None, track=None, extra=None, stickers=None):
    """Monta o filtro do ffmpeg pro formato escolhido, com a faixa do título se tiver."""
    zp = lambda w, h: (f",zoompan=z='{zoom_expr(zooms)}':x='iw/2-iw/zoom/2':y='ih/2-ih/zoom/2':d=1:s={w}x{h}:fps={fps}"
                       if zooms else "")
    def build(game, scene, track):
        if layout == "full":
            # tela cheia: recorte vertical da imagem inteira, centrado no streamer
            kfs = (scene or {}).get("kf")
            cw_, ch_, cx, cy = kf_crop(lambda k: game_crop(vw, vh, W, H, focus_x * vw, dict(game or {}, **({"x": k["x"], "y": k["y"]} if k else {}))), kfs)
            if not kfs:
                r = game_crop(vw, vh, W, H, focus_x * vw, game)
                if track and len(track) > 1:
                    cx = _track_x(track, vw, even(r[2]))
                elif track:
                    cx = int(min(max(0.0, track[0][1] * vw - r[2] / 2), vw - r[2]))
            f = f"[0:v]crop={cw_}:{ch_}:{cx}:{cy},scale={W}:{H},setsar=1{zp(W, H)}[base]"
            y = int(H * 0.70) - cap_h // 2
        elif layout == "cam" and cam:
            cx, cy, cw, ch = cam["x"] * vw, cam["y"] * vh, cam["w"] * vw, cam["h"] * vh
            th = cam_top_h(vw, vh, cam, scene)
            bh = H - th
            view = (scene or {}).get("cam") or {}
            aw_, ah_, ax, ay = kf_crop(lambda k: cam_crop(vw, vh, cam, th, dict(view, **({"x": k["x"], "y": k["y"]} if k else {}))),
                                       (scene or {}).get("cam_kf"))
            a = [0, 0, aw_, ah_]
            g = list(cover_crop(0, 0, vw, vh, W, bh))
            # se a câmera estiver num canto e invadir o recorte da gameplay, desloca o recorte pro outro lado
            if cam["w"] < 0.5 and g[0] < cx + cw and g[0] + g[2] > cx:
                if cx + cw / 2 >= vw / 2:
                    g[0] = max(0.0, min(g[0], cx - g[2]))
                else:
                    g[0] = min(vw - g[2], max(g[0], cx + cw))
            crop = lambda r: f"crop={even(r[2])}:{even(r[3])}:{int(r[0])}:{int(r[1])}"
            if bot_idx is not None:
                # suas imagens embaixo (já montadas numa imagem só)
                bot = ""
            elif (game or {}).get("fit"):
                # "mostrar a tela inteira": a imagem toda encaixada embaixo, com fundo borrado nas sobras
                fw = W if vw / vh >= W / bh else even(bh * vw / vh)
                fh = even(fw * vh / vw)
                bot = (f"[b]split=2[b1][b2];[b1]scale={W // 4}:{bh // 4}:force_original_aspect_ratio=increase,crop={W // 4}:{bh // 4},"
                       f"boxblur=6:3,eq=brightness=-0.1,scale={W}:{bh}:flags=bilinear[bbg];[b2]scale={even(fw)}:{fh},setsar=1[bfg];"
                       f"[bbg][bfg]overlay=({W}-w)/2:({bh}-h)/2,setsar=1[bot]")
            else:
                gx0 = g[0] + g[2] / 2
                bw_, bh_, bx, by = kf_crop(lambda k: game_crop(vw, vh, W, bh, gx0, dict(game or {}, **({"x": k["x"], "y": k["y"]} if k else {}))),
                                           (scene or {}).get("kf"))
                bot = f"[b]crop={bw_}:{bh_}:{bx}:{by},scale={W}:{bh},setsar=1[bot]"
            if bot_idx is not None:
                # suas imagens embaixo: a câmera vai em cima numa tela do tamanho todo e as imagens entram por cima
                # (mesmo jeito do título e da marca d'água; o "vstack" com imagem dava erro no ffmpeg novo do Windows)
                f = (f"[0:v]crop={aw_}:{ah_}:{ax}:{ay},scale={W}:{th},setsar=1{zp(W, th)},pad={W}:{H}:0:0:color=black[top];"
                     f"[{bot_idx}:v]format=rgba[bot];"
                     f"[top][bot]overlay=0:{th}:shortest=1,drawbox=x=0:y={th - 3}:w={W}:h=6:color=black:t=fill[base]")
            else:
                f = (f"[0:v]split=2[a][b];[a]crop={aw_}:{ah_}:{ax}:{ay},scale={W}:{th},setsar=1{zp(W, th)}[top];"
                     f"{bot};"
                     f"[top][bot]vstack=2,drawbox=x=0:y={th - 3}:w={W}:h=6:color=black:t=fill[base]")
            y = th - cap_h // 2
        else:
            # vídeo no meio (maior com o zoom do editor) e fundo borrado (mais escuro se você escolher)
            fit_h, r = mid_crop(vw, vh, game)
            mws = max(0.3, min(1.0, float((scene or {}).get("mid_w") or 1.0)))    # tamanho do vídeo na tela
            mw_, mh_, mx_, my_ = kf_crop(lambda k: mid_crop(vw, vh, dict(game or {}, **({"x": k["x"], "y": k["y"]} if k else {})))[1],
                                         (scene or {}).get("kf"))
            dark = max(0.0, min(1.0, float((scene or {}).get("bg_dark") or 0)))
            bri = -0.08 - 0.84 * dark
            f = (f"[0:v]split=2[a][b];[a]scale={W // 4}:{H // 4}:force_original_aspect_ratio=increase,crop={W // 4}:{H // 4},"
                 f"boxblur=6:3,eq=brightness={bri:.3f},scale={W}:{H}:flags=bilinear[bg];"
                 f"[b]crop={mw_}:{mh_}:{mx_}:{my_},scale={even(W * mws)}:{even(fit_h * mws)},setsar=1{zp(even(W * mws), even(fit_h * mws))}[fg];"
                 f"[bg][fg]overlay={mid_left(mws, scene)}:{mid_top(even(fit_h * mws), scene)}[base]")
            y = mid_top(even(fit_h * mws), scene) - cap_h // 2
        return f, y

    segs = sorted((scene or {}).get("segs") or [], key=lambda q: float(q.get("t") or 0))
    if len(segs) > 1:
        # você dividiu o corte em pedaços: cada pedaço com o seu enquadramento (câmera/vídeo/zoom), como num editor
        segs[0] = dict(segs[0], t=0)
        k = len(segs)
        f = f"[0:v]split={k}" + "".join(f"[segsrc_{i}]" for i in range(k))
        if bot_idx is not None:
            f += f";[{bot_idx}:v]split={k}" + "".join(f"[imgs_{i}]" for i in range(k))
        y = None
        for i, sg in enumerate(segs):
            a = float(sg.get("t") or 0)
            b = float(segs[i + 1]["t"]) if i + 1 < k else (dur or 1e6) + 1
            g_i = dict(game or {}, **{q: v for q, v in (sg.get("game") or {}).items() if v is not None})
            sc_i = dict(scene or {}, kf=None, cam_kf=None,
                        cam=dict((scene or {}).get("cam") or {}, **{q: v for q, v in (sg.get("cam") or {}).items() if v is not None}))
            fi, yi = build(g_i, sc_i, None)
            fi = re.sub(r"\[([a-z][a-z0-9_]*)\]", lambda m: f"[{m.group(1)}_{i}]", fi).replace("[0:v]", f"[seg_{i}]")
            if bot_idx is not None:
                fi = fi.replace(f"[{bot_idx}:v]", f"[imgs_{i}]")
            f += f";[segsrc_{i}]trim=start={a:.3f}:end={b:.3f},setpts=PTS-STARTPTS[seg_{i}];{fi}"
            y = yi if y is None else y
        f += ";" + "".join(f"[base_{i}]" for i in range(k)) + f"concat=n={k}:v=1:a=0[base]"
    else:
        f, y = build(game, scene, track)
    # censura: aplicada no vídeo, por baixo do título, da legenda e da marca d'água (eles continuam legíveis)
    f = f.replace("[base]", "[base0]")
    chain, last = censor_chain("base0", blurs, dur)
    f += chain + f";[{last}]null[base]"
    if cap_yc is not None:          # posição escolhida no editor (centro da faixa)
        y = int(cap_yc) - cap_h // 2
    y = max(0, min(H - cap_h, y))
    if cap_h:
        a, b = cap_win if cap_win else (0.0, cap_secs)
        b = min(b, dur) if dur else b
        fades = ""
        if a > 0.05:
            fades += f",fade=t=in:st={a:.2f}:d=0.3:alpha=1"
        if b < 1e5 and (not dur or b < dur - 0.1):
            fades += f",fade=t=out:st={max(a, b - 0.4):.2f}:d=0.4:alpha=1"
        f += (f";[1:v]format=rgba{fades}[cap];"
              f"[base][cap]overlay=0:{y}:shortest=1:enable='between(t,{a:.2f},{b:.2f})'[v0]")
    else:
        f += ";[base]null[v0]"
    cur = "v0"
    for k, (idx, sw, sx, sy, a, b) in enumerate(stickers or []):     # imagens soltas por cima do vídeo
        b = min(b, dur) if dur and b < 1e5 else 1e9
        f += (f";[{idx}:v]scale={even(sw)}:-2,format=rgba[stk{k}];[{cur}][stk{k}]overlay='{int(sx)}-w/2':'{int(sy)}-h/2':shortest=1:"
              f"enable='between(t,{a:.2f},{b:.2f})'[v0s{k}]")
        cur = f"v0s{k}"
    for k, (idx, ey, a, b) in enumerate(extra or []):     # outros textos que você colocou
        b = min(b, dur) if dur and b < 1e5 else 1e9
        f += (f";[{idx}:v]format=rgba[ex{k}];[{cur}][ex{k}]overlay=0:{int(ey)}:shortest=1:"
              f"enable='between(t,{a:.2f},{b:.2f})'[v0x{k}]")
        cur = f"v0x{k}"
    if sub_idx is not None:          # legenda palavra por palavra
        f += f";[{sub_idx}:v]format=rgba[subs];[{cur}][subs]overlay=0:{int(sub_y)}:eof_action=pass[v0s]"
    else:
        f += f";[{cur}]null[v0s]"
    if wm_idx is not None:   # marca d'água por cima de tudo, o corte inteiro
        x = f"{int(wm_xc)}-w/2" if wm_xc is not None else "(W-w)/2"
        f += f";[{wm_idx}:v]{wm_pre}format=rgba[wm];[v0s][wm]overlay='max(0,min(W-w,{x}))':'max(0,min(H-h,{wm_y}))':shortest=1[v1]"
    else:
        f += ";[v0s]null[v1]"
    # escurece suavemente no último meio segundo, pro corte não acabar do nada
    f += f";[v1]fade=t=out:st={max(0.0, dur - 0.6):.2f}:d=0.6[v]" if dur > 3 else ";[v1]null[v]"
    return f


def _above_caption(vw, vh, layout, cam, cap_h, cap_y, item_h, gap=8, scene=None):
    """Centro (em px) pra um selo ficar logo acima da faixa do título (ou no pé da câmera, se não tiver título)."""
    if layout == "cam" and cam:
        center = cam_top_h(vw, vh, cam, scene)
    elif layout == "full":
        center = H * 0.70
    else:
        center = mid_top(mid_crop(vw, vh, None)[0], scene)
    if cap_y is not None:
        center = cap_y * H
    top = center - (cap_h / 2 if cap_h else 0)
    return max(item_h / 2, top - gap - item_h / 2)


def make_vertical(h_path, out, thumb, cam=None, caption="", cap_secs=10, layout="auto", watermark=None,
                  trim=None, cap_win=None, cap_y=None, wm_pos=None, audio_mode="auto", subs=None, sub_y=None, zooms=None,
                  styles=None, blurs=None, game=None, cap_scale=1.0, music=None, scene=None, wm_scale=1.0, track=False):
    """
    Monta o vertical. layout: 'auto' (decide sozinho), 'cam', 'full' ou 'game'. Retorna o formato usado.
    trim: (início, fim) em segundos dentro do corte · cap_win: (aparece, some) do texto, contando do início do corte
    cap_y: centro da faixa (0 a 1 da altura) · wm_pos: (x, y) do centro da marca d'água (0 a 1)
    """
    vw, vh, full = probe(h_path)
    ts, te = (trim or (0, full))
    ts, te = max(0.0, ts or 0.0), min(full, te or full)
    if te - ts < 1:
        ts, te = 0.0, full
    dur = te - ts
    make_vertical.last_cam = None
    if layout == "auto":
        layout, focus_x, auto_cam = detect_layout(h_path, cam)
        if auto_cam:
            cam = auto_cam
            make_vertical.last_cam = auto_cam      # o programa achou a webcam sozinho
    else:
        focus_x = 0.5
        if layout == "full":
            found, fx, _ = detect_layout(h_path, None)
            focus_x = fx if found == "full" else (cam["x"] + cam["w"] / 2 if cam else 0.5)
        if layout == "cam" and not cam:
            found, _, auto_cam = detect_layout(h_path, None)
            if auto_cam:
                cam = auto_cam
                make_vertical.last_cam = auto_cam
            elif (scene or {}).get("bot") == "imgs":
                cam = {"x": 0, "y": 0, "w": 1, "h": 1}      # sem webcam: o vídeo todo em cima, imagens embaixo
            else:
                layout = "game"
    cap_png = Path(out).with_suffix(".faixa.png")
    cap_style, cap_font, wm_style = styles or ("branco", "classica", "escuro")
    cap_h = caption_png(caption, cap_png, cap_style, cap_font, cap_scale) if caption else 0
    cap_secs = 1e9 if cap_secs > 40 else cap_secs
    if cap_win:
        a, b = max(0.0, cap_win[0] or 0.0), cap_win[1] if cap_win[1] is not None else 1e9
        cap_win = (min(a, dur), max(min(b, dur if b < 1e5 else b), min(a, dur) + 0.5))
    wm_png = Path(out).with_suffix(".marca.png")
    wm_idx, wm_y, wm_xc, wm_pre, wm_args = None, 0, None, "", []
    if isinstance(watermark, Path):      # Lower do campeonato (imagem ou vídeo), sem fundo e recortado
        wm_args, (lw, lh) = lower_input(watermark, dur)
        info = lower_info(watermark)
        full_design = lh / lw > 1.2      # feito pra tela inteira em pé: mantém o tamanho do desenho original
        wm_scale = max(0.3, min(1.6, float(wm_scale or 1.0)))
        tw = min(W, (W * info["wfrac"] if full_design else W * LOWER_W) * wm_scale)
        th = tw * info["box"][3] / max(1, info["box"][2])
        if wm_pos:
            wx, wy = wm_pos
        else:     # padrão: logo acima do título (embaixo da câmera); arrastável no editor
            wx, wy = 0.5, _above_caption(vw, vh, layout, cam, cap_h, cap_y, th, scene=scene) / H
        wm_pre, wm_y, wm_xc = lower_filter(info, tw), int(H * wy - th / 2), W * wx
        wm_idx = 2 if cap_h else 1
    elif watermark:
        _, wm_h = watermark_png(watermark, wm_png, W, frac=0.052 * max(0.3, min(1.6, float(wm_scale or 1.0))), style=wm_style)   # grande o bastante pra ler no celular
        wx, wy = wm_pos if wm_pos else (0.5, 0.80)
        wm_idx, wm_y, wm_xc = (2 if cap_h else 1), int(H * wy) - wm_h // 2, W * wx
        wm_args = ["-loop", "1", "-t", f"{dur:.2f}", "-i", str(wm_png)]
    sub_args, sub_files, sub_idx, sub_yc = [], [], None, None
    st = subs_track(subs, ts, te, Path(out).with_suffix("")) if subs else None
    if st:
        lst, sh, sub_files = st
        sub_idx = 1 + (1 if cap_h else 0) + (1 if wm_args else 0)
        sub_args = ["-f", "concat", "-safe", "0", "-i", str(lst)]
        # lugar padrão: no meio da gameplay (sem brigar com a faixa do título nem com a marca d'água)
        yc = sub_y if sub_y is not None else (0.56 if layout == "full" else 0.64)
        sub_yc = max(0, min(H - sh, int(H * yc - sh / 2)))
    bot_png, bot_args, bot_idx = Path(out).with_suffix(".imagens.png"), [], None
    sc_imgs = [dict(i, path=str(Path(C.CLIPS_DIR) / i["file"])) for i in ((scene or {}).get("imgs") or []) if i.get("file")]
    if layout == "cam" and cam and (scene or {}).get("bot") == "imgs" and sc_imgs:
        if images_png(sc_imgs, bot_png, W, H - cam_top_h(vw, vh, cam, scene)):
            bot_idx = 1 + (1 if cap_h else 0) + (1 if wm_args else 0) + (1 if sub_args else 0)
            bot_args = ["-loop", "1", "-t", f"{dur:.2f}", "-i", str(bot_png)]
    ex_args, ex_list, ex_files = [], [], []
    n_in = 1 + (1 if cap_h else 0) + (1 if wm_args else 0) + (1 if sub_args else 0) + (1 if bot_args else 0)
    for k, tx in enumerate(((scene or {}).get("texts") or [])[:6]):
        if not (tx.get("text") or "").strip():
            continue
        png = Path(out).with_suffix(f".texto{k}.png")
        st = tx.get("style") if tx.get("style") in CAP_STYLES else cap_style      # cada texto pode ter a sua cor e letra
        fk = tx.get("font") if tx.get("font") in FONT_NAMES else cap_font
        eh = caption_png(tx["text"], png, st, fk, tx.get("size") or 1.0)
        if not eh:
            continue
        ey = max(0, min(H - eh, int(H * float(tx.get("y") or 0.5) - eh / 2)))
        ex_list.append((n_in, ey, float(tx.get("t0") or 0), float(tx["t1"]) if tx.get("t1") is not None else 1e9))
        ex_args += ["-loop", "1", "-t", f"{dur:.2f}", "-i", str(png)]
        ex_files.append(png)
        n_in += 1
    st_list = []
    for st_ in ((scene or {}).get("stickers") or [])[:8]:
        fp = Path(C.CLIPS_DIR) / (st_.get("file") or "")
        if not st_.get("file") or not fp.exists():
            continue
        st_list.append((n_in, W * max(0.05, min(1.0, float(st_.get("w") or 0.4))), W * float(st_.get("x") if st_.get("x") is not None else 0.5),
                        H * float(st_.get("y") if st_.get("y") is not None else 0.5), float(st_.get("t0") or 0),
                        float(st_["t1"]) if st_.get("t1") is not None else 1e9))
        ex_args += ["-loop", "1", "-t", f"{dur:.2f}", "-i", str(fp)]
        n_in += 1
    flt = vertical_filter(vw, vh, layout, cam, focus_x, cap_h, cap_secs, dur, wm_idx, wm_y,
                          cap_win=cap_win, cap_yc=(cap_y * H if cap_y is not None else None), wm_xc=wm_xc, wm_pre=wm_pre,
                          zooms=[z for z in (zooms or []) if z < dur - 1], fps=fps_of(h_path) if zooms else "30",
                          sub_idx=sub_idx, sub_y=sub_yc, blurs=blurs, game=game, scene=scene, bot_idx=bot_idx,
                          extra=ex_list, stickers=st_list,
                          track=face_track(h_path, ts, dur) if track and layout == "full" and (game or {}).get("x") is None else None)
    afx, ainfo = audio_fix(h_path, ts, dur, audio_mode)
    afx += [f"afade=t=out:st={max(0.0, dur - 0.6):.2f}:d=0.6"] if dur > 3 else []
    afade = ["-af", ",".join(afx)] if afx else []
    inputs = ["-ss", f"{ts:.2f}", "-t", f"{dur:.2f}", "-i", str(h_path)]
    if cap_h:
        inputs += ["-loop", "1", "-t", f"{dur:.2f}", "-i", str(cap_png)]
    inputs += wm_args + sub_args + bot_args + ex_args
    amap = ["-map", "0:a:0?"]
    if music and Path(music[0]).exists():
        # música de fundo: repete até o fim do corte, no volume escolhido, e some devagar no final
        m_idx = sum(1 for a in inputs if a == "-i")
        inputs += ["-stream_loop", "-1", "-i", str(music[0])]
        vol = max(0.0, min(2.0, float(music[1] if music[1] is not None else 0.25)))
        mu = (f"[{m_idx}:a]aresample=48000,aformat=channel_layouts=stereo,volume={vol:.3f},atrim=0:{dur:.2f},asetpts=N/SR/TB"
              f",afade=t=out:st={max(0.0, dur - 1.5):.2f}:d=1.5[mus]")
        if has_audio(h_path):
            orig = ",".join(afx) if afx else "anull"
            flt += (f";[0:a]{orig},aresample=48000,aformat=channel_layouts=stereo[aorig];{mu};"
                    f"[aorig][mus]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[aout]")
        else:
            flt += f";{mu};[mus]anull[aout]"
        amap, afade = ["-map", "[aout]"], []
    try:
        run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", *inputs, "-filter_complex", flt,
             "-map", "[v]", *amap, *venc(), *afade, *AENC, "-movflags", "+faststart", str(out)],
            timeout=1800)
        thumb_t = ((cap_win[0] if cap_win else 0) + 1.0) if cap_h else dur * 0.6
        try:          # a capinha é detalhe: se o Windows travar o arquivo, o vídeo editado vale do mesmo jeito
            frame_jpg(out, thumb, t=min(thumb_t, max(0.5, dur - 0.5)), width=360)
        except Exception:
            log.debug("capinha não atualizada", exc_info=True)
    finally:
        cap_png.unlink(missing_ok=True)
        wm_png.unlink(missing_ok=True)
        bot_png.unlink(missing_ok=True)
        for p_ in ex_files:
            p_.unlink(missing_ok=True)
        for f in sub_files:
            Path(f).unlink(missing_ok=True)
    make_vertical.last_audio = ainfo
    return layout
