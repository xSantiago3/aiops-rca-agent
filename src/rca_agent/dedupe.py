"""Throttle diário de alertas (spec: dedupe).

Limita N entregas por (serviço afetado + tipo de erro) por dia — evita floodar o Teams quando
o mesmo serviço abre o mesmo tipo de problem repetidas vezes. Chave = dia (UTC) + ids das
entidades afetadas (ordenados) + severidade (event.category). Honra DedupeConfig (alerts.yaml).

Backends: `memory` (dict no processo) | `sqlite` (arquivo em DedupeConfig.path).
ATENÇÃO: no container o store é EFÊMERO (sem volume persistente) — a contagem ZERA em restart do
pod. Suficiente p/ v1 (1 réplica); p/ durabilidade real trocar por Azure Table/Blob no futuro.

E restart NÃO é hipotético: em nós spot, uma eviction reagenda o pod em poucos minutos, e um único
evento de nó move vários pods de uma vez. Ou seja, o throttle diário pode zerar VÁRIAS vezes por dia:
`daily_limit` é teto otimista, e nunca garantia. Quem contar com ele para não floodar o Teams vai se
surpreender.
"""

from __future__ import annotations

import os
import sqlite3
import threading
from datetime import datetime, timezone

from .config import get_config
from .models import DynatraceProblem

_MEM: dict[str, int] = {}          # store em memória (backend=memory)
_LOCK = threading.Lock()           # webhook usa BackgroundTasks -> pode haver concorrência


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _key(problem: DynatraceProblem) -> str:
    """Chave do throttle: dia + entidades afetadas (+ severidade, quando NÃO se correlaciona).

    Com `correlaciona_categorias`, a severidade SAI da chave: CPU saturado, lentidão e taxa de
    falha no mesmo serviço na mesma janela deixam de contar como três alertas distintos e passam
    a dividir o mesmo orçamento diário — são sintomas do mesmo incidente, e o plantão não quer
    três cards para investigar uma coisa.

    Fica atrás de flag porque isto MUDA o que chega no Teams: com ela ligada, o segundo sintoma
    de um incidente pode ser suprimido — e alerta suprimido é indistinguível, para quem está de
    plantão, de alerta que nunca chegou.
    """
    ents = sorted((e.entity_id or e.name) for e in problem.affected_entities)
    ent_key = ",".join(ents) or "-"
    # getattr com default: um `alerts.yaml` antigo (ou um teste que simula a config) nao pode
    # derrubar o throttle por causa de uma flag nova. O default e o comportamento de hoje.
    if getattr(get_config().alerts.dedupe, "correlaciona_categorias", False):
        return f"{_today()}|{ent_key}|incidente"
    sev = (problem.severity or "-").upper()
    return f"{_today()}|{ent_key}|{sev}"


def count_today(problem: DynatraceProblem) -> int:
    """Quantas vezes esse (serviço + tipo de erro) já foi entregue hoje."""
    cfg = get_config().alerts.dedupe
    key = _key(problem)
    if cfg.backend == "memory":
        with _LOCK:
            return _MEM.get(key, 0)
    return _sqlite_count(cfg.path, key)


def record(problem: DynatraceProblem) -> None:
    """Registra uma entrega bem-sucedida (incrementa o contador do dia)."""
    cfg = get_config().alerts.dedupe
    key = _key(problem)
    if cfg.backend == "memory":
        with _LOCK:
            _MEM[key] = _MEM.get(key, 0) + 1
        return
    _sqlite_incr(cfg.path, key)


def _connect(path: str) -> sqlite3.Connection:
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE IF NOT EXISTS dedupe (key TEXT PRIMARY KEY, count INTEGER NOT NULL)")
    return conn


def _sqlite_count(path: str, key: str) -> int:
    with _LOCK:
        conn = _connect(path)
        try:
            row = conn.execute("SELECT count FROM dedupe WHERE key = ?", (key,)).fetchone()
            return int(row[0]) if row else 0
        finally:
            conn.close()


def _sqlite_incr(path: str, key: str) -> None:
    with _LOCK:
        conn = _connect(path)
        try:
            conn.execute(
                "INSERT INTO dedupe (key, count) VALUES (?, 1) "
                "ON CONFLICT(key) DO UPDATE SET count = count + 1",
                (key,),
            )
            conn.commit()
        finally:
            conn.close()
