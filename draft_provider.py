"""Classificação e sugestões locais para a fila de respostas."""

from __future__ import annotations

import json
import os
import re
import unicodedata
from functools import lru_cache
from pathlib import Path
from typing import Protocol

from anthropic_drafts import AnthropicDraftProvider, DraftGenerationError


TEMPLATES_PATH = Path(__file__).resolve().parent / "reply_templates.json"
SUGGESTION_CATEGORIES = frozenset(("elogio", "agradecimento", "saudacao"))


def normalize_text(text: str) -> str:
    """Remove acentos e diferenças de caixa para aplicar as regras."""
    normalized = unicodedata.normalize("NFKD", text.casefold())
    return "".join(char for char in normalized if not unicodedata.combining(char))


def classify_message(text: str) -> str:
    """Classifica por regras locais. Casos ambíguos ficam para revisão manual."""
    value = normalize_text(text).strip()
    if not value:
        return "outro"

    # Críticas e negações têm prioridade sobre palavras positivas.
    if re.search(
        r"\b(?:nao\s+(?:gostei+|gosto+|curti+|amei+|concordo|recomendo)|"
        r"odiei|horrivel|pessim[oa]s?|ridicul[oa]s?|ruim|ruins|"
        r"decepcion\w*|reclam\w*|mentira|vergonha|errad[oa]s?)\b", value
    ):
        return "critica"
    if "?" in value or re.search(
        r"^(?:oi+[!,. ]+)?(?:onde|qual|quais|quanto|quantos|quantas|quando|"
        r"quem|como|por que|porque|sera que|tem como|voce sabe|vc sabe)\b|"
        r"\b(?:me diz|me fala|sabe me dizer)\s+(?:onde|qual|quanto|quando|como)\b|"
        r"\b(?:me passa|manda o link|quero saber|me ajuda)\b", value
    ):
        return "pergunta"
    if re.search(r"\bnao\b|\bnunca\b|\bnem\b|\bmas\b", value):
        return "outro"
    if re.fullmatch(
        r"(?:oi+|oie+|ola+|bom dia|boa tarde|boa noite)[\s!.,💕❤️😍😊🥰]*", value
    ):
        return "saudacao"
    if re.search(r"\b(?:obrigad[oa]+s?|agradeco|agradecida|agradecido|gratidao|valeu+)\b", value):
        return "agradecimento"
    if re.search(
        r"\b(?:amei+|ador[oei]+|lind[oa]+s?|perfeit[oa]+s?|maravilhos[oa]+s?|"
        r"incrivel|incriveis|inspira|inspirador[ae]?|arrasou+|belissima)\b", value
    ) or any(emoji in value for emoji in ("😍", "🥰", "❤️")):
        return "elogio"
    return "outro"


@lru_cache(maxsize=1)
def load_templates() -> dict[str, list[str]]:
    """Lê o banco local uma vez por inicialização."""
    try:
        templates = json.loads(TEMPLATES_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError("Não foi possível ler reply_templates.json.") from exc
    if not isinstance(templates, dict):
        raise ValueError("reply_templates.json deve conter um objeto JSON.")
    for category in SUGGESTION_CATEGORIES:
        entries = templates.get(category)
        if not isinstance(entries, list) or not entries or any(
            not isinstance(entry, str) or not entry.strip() or len(entry) > 2000
            for entry in entries
        ):
            raise ValueError(f"O banco deve ter uma lista de respostas válidas em {category}.")
    return templates


class DraftProvider(Protocol):
    """Interface comum para gerar rascunhos."""

    name: str

    def suggest(self, *, text: str, kind: str, event_id: str, previous: str = "", personality=None) -> str:
        """Devolve um rascunho ou string vazia para revisão manual."""


class LocalTemplateProvider:
    """Seleciona uma resposta do banco local conforme a categoria."""

    name = "local"

    def suggest(self, *, text: str, kind: str, event_id: str, previous: str = "", templates=None, personality=None) -> str:
        category = classify_message(text)
        if category not in SUGGESTION_CATEGORIES:
            return ""
        entries = (templates if templates is not None else load_templates())[category]
        index = sum(event_id.encode("utf-8")) % len(entries)
        for position, template in enumerate(entries):
            if template.strip() == previous.strip():
                index = (position + 1) % len(entries)
                break
        return entries[index].strip()


def get_draft_provider() -> DraftProvider:
    name = os.environ.get("AI_PROVIDER", "local").strip().lower() or "local"
    if name == "local":
        return LocalTemplateProvider()
    if name == "anthropic":
        return AnthropicDraftProvider()
    raise ValueError(
        f"AI_PROVIDER={name!r} não é reconhecido. Use local ou anthropic."
    )


def suggest_local_reply(*, text: str, kind: str, event_id: str, previous: str = "", templates=None) -> str:
    """O banco local nunca chama o Claude, mesmo quando ele está selecionado."""
    return LocalTemplateProvider().suggest(text=text, kind=kind, event_id=event_id, previous=previous, templates=templates)


def ai_available() -> bool:
    return active_provider_name() == "anthropic" and bool(os.environ.get("ANTHROPIC_API_KEY", "").strip())


def generate_ai_reply(*, text: str, kind: str, event_id: str, personality=None) -> str:
    provider = get_draft_provider()
    if provider.name != "anthropic":
        raise DraftGenerationError("Selecione Claude no arquivo .env para gerar um rascunho com IA.")
    return provider.suggest(text=text, kind=kind, event_id=event_id, personality=personality)


def active_provider_name() -> str:
    return get_draft_provider().name
