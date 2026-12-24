"""Preferências editáveis do ChatInstagram."""

from copy import deepcopy
from datetime import datetime
import json
import re

from draft_provider import load_templates


PERSONALITY_DEFAULTS = {
    "name": "",
    "tone": "carinhoso",
    "emoji": "frequente",
    "length": "curta",
    "examples": [
        "obrigadaaaa 😍",
        "Fiquei Feliz que foiiii!!❤️❤️",
        "O prazer é meu! Muito obrigada por acreditar em mim!❤️",
        "Aah muito obrigada 😍😍",
    ],
}
TEMPLATE_CATEGORIES = ("elogio", "agradecimento", "saudacao")


def default_settings():
    return {
        "personality": deepcopy(PERSONALITY_DEFAULTS),
        "templates": deepcopy(load_templates()),
        "review": {"enabled": True, "time": "15:00"},
        "direct": {"high_hours": 2, "medium_hours": 6},
    }


def load_settings(db):
    row = db.execute("SELECT payload FROM project_settings WHERE id=1").fetchone()
    return json.loads(row["payload"]) if row else default_settings()


def validate_settings(data):
    """Valida a tela antes de salvar as preferências."""
    if not isinstance(data, dict):
        raise ValueError("Configurações inválidas.")
    personality = data.get("personality")
    templates = data.get("templates")
    review = data.get("review")
    direct = data.get("direct")
    if not all(isinstance(part, dict) for part in (personality, templates, review, direct)):
        raise ValueError("Preencha todas as seções da configuração.")
    name = personality.get("name", "")
    if not isinstance(name, str) or len(name.strip()) > 80:
        raise ValueError("O nome deve ter até 80 caracteres.")
    choices = {
        "tone": ("carinhoso", "descontraido", "objetivo"),
        "emoji": ("nenhum", "pouco", "moderado", "frequente"),
        "length": ("curta", "media"),
    }
    for key, values in choices.items():
        if personality.get(key) not in values:
            raise ValueError("Escolha um estilo de resposta válido.")
    examples = personality.get("examples")
    if not isinstance(examples, list) or len(examples) > 8 or any(
        not isinstance(x, str) or not x.strip() or len(x.strip()) > 300 for x in examples
    ):
        raise ValueError("Use até 8 exemplos de voz com até 300 caracteres cada.")
    clean_templates = {}
    for category in TEMPLATE_CATEGORIES:
        entries = templates.get(category)
        if not isinstance(entries, list) or not 1 <= len(entries) <= 30 or any(
            not isinstance(x, str) or not x.strip() or len(x.strip()) > 2000 for x in entries
        ):
            raise ValueError(f"Adicione de 1 a 30 respostas válidas em {category}.")
        clean_templates[category] = [x.strip() for x in entries]
    if type(review.get("enabled")) is not bool or not isinstance(review.get("time"), str) or not re.fullmatch(
        r"(?:[01]\d|2[0-3]):[0-5]\d", review["time"]
    ):
        raise ValueError("Escolha um horário válido para a revisão.")
    high, medium = direct.get("high_hours"), direct.get("medium_hours")
    if type(high) is not int or type(medium) is not int or not 1 <= high < medium <= 24:
        raise ValueError("A prioridade alta deve ser menor que a média, entre 1 e 24 horas.")
    return {
        "personality": {
            "name": name.strip(), **{key: personality[key] for key in choices},
            "examples": [x.strip() for x in examples],
        },
        "templates": clean_templates,
        "review": {"enabled": review["enabled"], "time": review["time"]},
        "direct": {"high_hours": high, "medium_hours": medium},
    }


def save_settings(db, data):
    settings = validate_settings(data)
    db.execute("""INSERT INTO project_settings (id,payload,updated_at) VALUES (1,?,?)
        ON CONFLICT(id) DO UPDATE SET payload=excluded.payload,updated_at=excluded.updated_at""",
        (json.dumps(settings, ensure_ascii=False), datetime.now().astimezone().isoformat()))
    return settings
