"""Prioridade estimada para a janela padrão de respostas no Direct."""

from datetime import datetime, timezone
import math
import time


WINDOW_SECONDS = 24 * 60 * 60
HIGH_SECONDS = 2 * 60 * 60
MEDIUM_SECONDS = 6 * 60 * 60

PRIORITY_ORDER = {
    "high": 0,
    "expired": 1,
    "medium": 2,
    "unknown": 3,
    "normal": 4,
}


def message_time(value, *, now=None):
    """Aceita horários Unix em segundos ou milissegundos."""
    now = time.time() if now is None else now
    try:
        if isinstance(value, bool):
            return None
        timestamp = float(value)
        if not math.isfinite(timestamp):
            return None
        if timestamp > 100000000000:
            timestamp /= 1000
        if timestamp < 946684800 or timestamp > now + 300:
            return None
        return min(timestamp, now)
    except (TypeError, ValueError, OverflowError):
        return None


def direct_priority(received_at, time_source, *, now=None, high_hours=2, medium_hours=6):
    """Calcula a janela padrão a partir da última mensagem recebida."""
    if received_at is None:
        return {"level": "unknown", "remaining_seconds": None, "deadline_at": None,
                "last_inbound_at": None, "estimated": True}
    now = time.time() if now is None else now
    deadline = received_at + WINDOW_SECONDS
    remaining = int(deadline - now)
    if remaining <= 0:
        level = "expired"
    elif remaining <= high_hours * 3600:
        level = "high"
    elif remaining <= medium_hours * 3600:
        level = "medium"
    else:
        level = "normal"
    return {
        "level": level,
        "remaining_seconds": remaining,
        "deadline_at": datetime.fromtimestamp(deadline, timezone.utc).isoformat(),
        "last_inbound_at": datetime.fromtimestamp(received_at, timezone.utc).isoformat(),
        "estimated": time_source != "meta",
    }
