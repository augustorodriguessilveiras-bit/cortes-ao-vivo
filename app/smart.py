"""
Partes "espertas" dos cortes, todas baseadas no que o streamer fala:
  - começo e fim esperto: começa no início de uma frase e termina quando a reação acaba
  - momentos de zoom: onde ele reage forte (grito, "meu deus", bug...)
  - corte repetido: o mesmo momento cortado duas vezes (ex: da live e do VOD da mesma live)
"""
import json

from . import db
from .quality import BUG, DISCOVERY, FUNNY, REACTION, _hits, _norm

MIN_LEN = 15.0


def smart_window(lines, peak, h_dur, max_len=60.0):
    """
    lines: [(início, fim, texto)] do vídeo guardado · peak: segundo do momento forte nesse vídeo.
    Retorna (início, fim) ou None quando não tem fala suficiente pra decidir.
    """
    if not lines or peak is None:
        return None
    lines = sorted(lines)
    max_len = max(MIN_LEN + 5, float(max_len))
    # começo: início de uma frase de 4 a 25 s antes do momento, de preferência depois de uma pausa
    best, best_cost = None, 1e9
    for i, (s, e, _) in enumerate(lines):
        if not (peak - 25 <= s <= peak - 3):
            continue
        gap = s - lines[i - 1][1] if i else 9.0
        cost = abs((peak - s) - 11) - (4 if gap >= 0.6 else 0)
        if cost < best_cost:
            best, best_cost = s, cost
    start = best - 0.35 if best is not None else peak - 10
    # fim: a primeira pausa de verdade (1,2 s sem fala) depois que a reação acabou
    end = None
    for i, (s, e, _) in enumerate(lines):
        if e < peak + 3:
            continue
        nxt = lines[i + 1][0] if i + 1 < len(lines) else h_dur
        if nxt - e >= 1.2 or e - peak >= 25:
            end = e + 0.7
            break
    if end is None:
        end = peak + 8
    start, end = max(0.0, start), min(h_dur, end)
    if end - start > max_len:
        end = start + max_len
    if end - start < MIN_LEN:                       # curto demais: completa dos dois lados
        falta = MIN_LEN - (end - start)
        start = max(0.0, start - falta * 0.6)
        end = min(h_dur, start + MIN_LEN)
    return round(start, 2), round(end, 2)


def natural_window(lines, levels, peak, h_dur, target, b_rng, a_rng, min_len, max_len):
    """
    Começo e fim naturais (não um tempo cravado):
      - começo: início de uma frase (ou um momento mais calmo) entre b_rng segundos antes do momento forte
      - fim: quando a reação acaba (pausa na fala ou o som volta ao normal), entre a_rng segundos depois
    lines: [(início, fim, frase)] · levels: volume (dB) de cada segundo do vídeo guardado · tudo no tempo do vídeo.
    """
    if peak is None:
        return None
    lines = sorted(lines or [])
    lo_b, hi_b = b_rng
    want_b = min(hi_b, max(lo_b, target * 0.6))
    start, best = None, 1e9
    for i, (s, e, _) in enumerate(lines):           # início de frase depois de uma pausa
        if peak - hi_b <= s <= peak - lo_b:
            gap = s - lines[i - 1][1] if i else 9.0
            cost = abs((peak - s) - want_b) - (8 if gap >= 0.8 else 0)
            if cost < best:
                start, best = s - 0.3, cost
    if start is None and levels:                     # sem fala: o segundo mais calmo antes do momento
        a, b = int(max(0, peak - hi_b)), int(max(0, peak - lo_b))
        if b > a:
            seg = list(levels[a:b])
            start = a + seg.index(min(seg))
    if start is None:
        start = peak - want_b
    end = None
    lo_a, hi_a = a_rng
    for i, (s, e, _) in enumerate(lines):            # a reação acabou: pausa depois de falar
        if e < peak + lo_a or e > peak + hi_a:
            continue
        nxt = lines[i + 1][0] if i + 1 < len(lines) else h_dur
        if nxt - e >= 1.5:
            end = e + 0.8
            break
    if end is None and levels:                       # sem fala: quando o som volta ao normal depois do momento
        import statistics
        base = statistics.median(levels)
        for t in range(int(peak + lo_a), int(min(len(levels) - 2, peak + hi_a))):
            if levels[t] <= base and levels[t + 1] <= base:
                end = t + 1.5
                break
    if end is None:
        end = peak + (target - want_b)
    start, end = max(0.0, start), min(h_dur, end)
    if end - start < min_len:                        # curto demais: completa dos dois lados
        falta = min_len - (end - start)
        start, end = max(0.0, start - falta / 2), min(h_dur, end + falta / 2)
    if end - start > max_len:
        end = start + max_len
    return round(start, 2), round(end, 2)


def fut_window(lines, levels, peak, h_dur, target=120.0):
    """Futebol: a jogada inteira antes do lance + a reação (de ~1min20 a 2min45)."""
    return natural_window(lines, levels, peak, h_dur, target, (max(45.0, target * 0.38), min(90.0, target * 0.75)),
                          (20, 70), 80, 165)


def clip_window(lines, levels, peak, h_dur, target=60.0):
    """Corte normal: começa numa frase antes do momento e termina quando a reação acaba (de ~40s a 1min45)."""
    return natural_window(lines, levels, peak, h_dur, target, (max(15.0, target * 0.3), min(60.0, target * 0.8)),
                          (max(10.0, target * 0.2), max(30.0, target * 0.85)), max(35.0, target * 0.65),
                          min(110.0, max(target * 1.75, target + 20)))


def part_cuts(lines, level, t0, t1, plen=150.0):
    """
    React inteiro em partes: [(início, fim)] cobrindo de t0 a t1 sem pular nada. Cada parte tem ~plen segundos
    e termina numa pausa da fala (ou no segundo mais calmo), pra não cortar no meio da frase.
    lines: [(início, fim, frase)] · level(t): volume (dB) do segundo t ou None.
    """
    lines = sorted(lines or [])
    out, a = [], float(t0)
    while t1 - a > plen * 1.45:
        lo, hi = a + plen - 25, a + plen + 35
        cut, best = None, -1.0
        for i in range(len(lines) - 1):
            e, nxt = lines[i][1], lines[i + 1][0]
            sc = min(nxt - e, 3.0) - abs(e - (a + plen)) * 0.01      # pausa maior e perto do tamanho certo
            if lo <= e <= hi and nxt - e >= 0.5 and sc > best:
                cut, best = e + min(0.4, (nxt - e) / 2), sc
        if cut is None:
            vals = [(level(t), t) for t in range(int(lo), int(hi))]
            vals = [x for x in vals if x[0] is not None]
            cut = min(vals)[1] + 0.5 if vals else a + plen
        out.append((round(a, 2), round(cut, 2)))
        a = cut
    if t1 - a >= plen * 0.5 or not out:          # sobra curta (menos de ~1 min) entra na parte anterior
        out.append((round(a, 2), round(t1, 2)))
    elif out:
        out[-1] = (out[-1][0], round(t1, 2))
    return out


def topic_cuts(lines, t0, t1, min_len=35.0, max_len=110.0, target=70.0):
    """
    Podcast: divide a conversa em vários cortes, cada um com começo e fim de assunto.
    Começa no início de uma frase depois de uma pausa e termina no fim de uma frase antes de uma pausa.
    Corta nas pausas maiores, perto do tamanho 'target' (nunca mais que max_len). Pula trechos quase sem fala.
    """
    ls = sorted(l for l in (lines or []) if l[1] > t0 and l[0] < t1)
    if not ls:
        return []
    out, i = [], 0
    while i < len(ls):
        s0 = ls[i][0]
        best, best_sc, j = None, -1e9, i
        while j < len(ls) - 1:
            e, nxt = ls[j][1], ls[j + 1][0]
            ln = e - s0
            if ln > max_len:
                break
            gap = nxt - e
            if ln >= min_len and gap >= 0.8:
                sc = min(gap, 4.0) * 3 - abs(ln - target) / 25        # a pausa maior pesa mais que o tamanho
                if sc > best_sc:
                    best, best_sc = j, sc
                if gap >= 2.5 and ln >= target * 0.7:                # pausa bem clara: o assunto acabou
                    best = j
                    break
            j += 1
        if best is None:
            best = min(j, len(ls) - 1)
        a, b = max(t0, s0 - 0.3), min(t1, ls[best][1] + 0.6)
        talk = sum(min(e, b) - max(s, a) for s, e, _ in ls[i:best + 1] if e > a and s < b)
        if b - a >= 20 and talk / max(1.0, b - a) >= 0.45:
            out.append((round(a, 2), round(b, 2)))
        i = best + 1
    # sobra curta (pedacinho): junta com o corte de antes se for continuação; se não, deixa de fora
    res = []
    for a, b in out:
        if b - a < min_len * 0.7:
            if res and a - res[-1][1] < 3 and b - res[-1][0] <= max_len:
                res[-1] = (res[-1][0], b)
            continue
        res.append((a, b))
    return res


def group_words(words, gap=0.6):
    """Junta as palavras em frases (quando não tem as frases guardadas)."""
    out, cur = [], []
    for w in (words or []):
        if cur and w[0] - cur[-1][1] > gap:
            out.append((cur[0][0], cur[-1][1], " ".join(x[2] for x in cur)))
            cur = []
        cur.append(w)
    if cur:
        out.append((cur[0][0], cur[-1][1], " ".join(x[2] for x in cur)))
    return out


def zoom_moments(words, lines, ts, te, peak=None, limit=2):
    """Segundos (contando do começo do corte) pra dar o zoom na reação."""
    hits = []
    strong = REACTION + BUG + FUNNY + ["olha isso", "olha so", "descobri"]
    for s, e, t in (lines or []):
        if e < ts or s > te:
            continue
        found = _hits(_norm(t), strong)
        if found:
            w_at = s
            for ws, we, w in (words or []):         # o momento exato da palavra forte, se tiver
                if s <= ws <= e and any(_norm(w) and _norm(w) in f.split() for f in found):
                    w_at = ws
                    break
            hits.append((len(found), w_at - ts))
    if peak is not None and ts <= peak <= te:
        hits.append((1.5, peak - ts))
    out = []
    for _, t in sorted(hits, key=lambda h: -h[0]):
        if 0.5 <= t <= (te - ts) - 1.5 and all(abs(t - o) > 6 for o in out):
            out.append(round(t, 2))
        if len(out) >= limit:
            break
    return sorted(out)


# ------------------------------------------------------------ corte repetido
def _shingles(text, n=3):
    w = _norm(text).split()
    return {" ".join(w[i:i + n]) for i in range(max(0, len(w) - n + 1))}


def similarity(a, b):
    sa, sb = _shingles(a), _shingles(b)
    if len(sa) < 6 or len(sb) < 6:
        return 0.0
    return len(sa & sb) / min(len(sa), len(sb))


def _text_of(c):
    try:
        lines = json.loads(c.get("transcript") or "[]")
        if lines and isinstance(lines[0], (list, tuple)):
            return " ".join(str(x[2]) for x in lines)
        return " ".join(map(str, lines))
    except Exception:
        return c.get("transcript") or ""


def find_dup(clip_id):
    """Procura um corte do mesmo streamer com a mesma fala. Marca e retorna o id do outro (ou None)."""
    c = db.query("SELECT * FROM clips WHERE id=?", (clip_id,))
    if not c:
        return None
    c = c[0]
    me = _text_of(c)
    if len(me.split()) < 12:
        return None
    for o in db.query("SELECT id, transcript FROM clips WHERE channel_name=? AND id<>? ORDER BY created_at DESC LIMIT 300",
                      (c["channel_name"], clip_id)):
        if similarity(me, _text_of(o)) >= 0.45:
            db.update("clips", clip_id, {"dup_of": o["id"]})
            return o["id"]
    return None
