import json
import sqlite3
import threading
import time

from .config import DB_PATH

_lock = threading.Lock()
_conn = sqlite3.connect(DB_PATH, check_same_thread=False)
_conn.row_factory = sqlite3.Row

with _lock:
    _conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS channels (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            url TEXT UNIQUE NOT NULL,
            name TEXT NOT NULL,
            platform TEXT NOT NULL,
            added_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS clips (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            channel_id INTEGER NOT NULL,
            channel_name TEXT NOT NULL,
            peak_time REAL NOT NULL,
            created_at REAL NOT NULL,
            score REAL NOT NULL,
            reasons TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pendente',
            file_h TEXT,
            file_v TEXT,
            thumb TEXT,
            transcript TEXT
        );
        CREATE TABLE IF NOT EXISTS vods (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            url TEXT NOT NULL,
            name TEXT NOT NULL,
            platform TEXT NOT NULL,
            title TEXT,
            status TEXT NOT NULL DEFAULT 'na fila',
            progress REAL NOT NULL DEFAULT 0,
            error TEXT,
            added_at REAL NOT NULL
        );
        """
    )
    # colunas novas (bancos de versões antigas ganham elas sozinhos)
    NEW = {
        "channels": {"cam": "TEXT", "paused": "INTEGER"},   # paused = você parou de gravar esse canal
        "vods": {"range_start": "REAL", "range_end": "REAL",      # trecho escolhido (de/até) dentro do VOD
                 "theme": "TEXT"},                                # tema escolhido por você (vazio = automático)
        "clips": {"platform": "TEXT", "url": "TEXT", "cam": "TEXT", "cat": "TEXT", "subject": "TEXT",
                  "title": "TEXT", "title_idx": "INTEGER DEFAULT 0", "descr": "TEXT", "tags": "TEXT",
                  "chat_top": "TEXT", "overlay": "TEXT", "warn": "TEXT", "rendering": "INTEGER DEFAULT 0",
                  "source": "TEXT DEFAULT 'live'", "vod_id": "INTEGER",
                  "layout": "TEXT DEFAULT 'auto'", "layout_used": "TEXT", "yt_tags": "TEXT",
                  "overlay_on": "INTEGER DEFAULT 1", "overlay_applied": "TEXT", "file_hw": "TEXT",
                  "trim_start": "REAL", "trim_end": "REAL", "cap_start": "REAL", "cap_end": "REAL",
                  "cap_y": "REAL", "wm_x": "REAL", "wm_y": "REAL", "audio_info": "TEXT",
                  "files_deleted": "INTEGER DEFAULT 0", "status_at": "REAL",
                  "features": "TEXT", "signal_score": "REAL", "content_score": "REAL", "theme": "TEXT DEFAULT 'gta'",
                  # sobra guardada antes/depois · estilo dinâmico · onde postou e quantas views · repetido
                  "core_start": "REAL", "core_end": "REAL", "smart_start": "REAL", "smart_end": "REAL",
                  "peak_rel": "REAL", "words": "TEXT", "style": "TEXT", "subs_on": "INTEGER", "zoom_on": "INTEGER",
                  "sub_y": "REAL", "posted_on": "TEXT", "views": "TEXT", "dup_of": "INTEGER", "style_used": "TEXT",
                  "cap_style": "TEXT", "cap_font": "TEXT", "wm_style": "TEXT",
                  "blurs": "TEXT",
                  "game_x": "REAL", "game_y": "REAL", "game_zoom": "REAL", "game_fit": "INTEGER",
                  "music_file": "TEXT", "music_vol": "REAL", "cap_size": "REAL",
                  "scene": "TEXT", "part_n": "INTEGER", "cuts": "TEXT", "wm_size": "REAL", "wm_kind": "TEXT"},   # pedaços tirados do meio (editor)   # montagem da tela (câmera/imagens) · parte do react   # música de fundo · tamanho da letra   # parte de baixo                                                   # censuras (borrado/pixelado/tarja)     # estilo escolhido (vazio = automático)
    }
    for table, cols in NEW.items():
        have = {r[1] for r in _conn.execute(f"PRAGMA table_info({table})")}
        for col, typ in cols.items():
            if col not in have:
                _conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
    _conn.commit()


def _row(r):
    d = dict(r)
    if d.get("cam"):
        try:
            d["cam"] = json.loads(d["cam"])
        except Exception:
            d["cam"] = None
    return d


def query(sql, params=()):
    with _lock:
        return [_row(r) for r in _conn.execute(sql, params).fetchall()]


def execute(sql, params=()):
    with _lock:
        cur = _conn.execute(sql, params)
        _conn.commit()
        return cur.lastrowid


def insert(table, data: dict):
    data = {k: (json.dumps(v) if isinstance(v, dict) else v) for k, v in data.items()}
    cols = ", ".join(data)
    marks = ", ".join("?" for _ in data)
    return execute(f"INSERT INTO {table} ({cols}) VALUES ({marks})", tuple(data.values()))


def update(table, row_id, data: dict):
    data = {k: (json.dumps(v) if isinstance(v, dict) else v) for k, v in data.items()}
    sets = ", ".join(f"{k}=?" for k in data)
    execute(f"UPDATE {table} SET {sets} WHERE id=?", (*data.values(), row_id))


def add_channel(url, name, platform):
    return insert("channels", {"url": url, "name": name, "platform": platform, "added_at": time.time()})
