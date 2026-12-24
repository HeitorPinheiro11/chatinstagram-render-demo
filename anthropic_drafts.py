"""Geração de rascunhos pelo Claude, acionada explicitamente no painel."""

import json
import os
import urllib.error
import urllib.request


class DraftGenerationError(Exception):
    """Erro de geração que pode ser mostrado ao administrador."""


class AnthropicDraftProvider:
    name = "anthropic"

    def suggest(self, *, text: str, kind: str, event_id: str, previous: str = "", personality=None) -> str:
        key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
        if not key:
            raise DraftGenerationError("Configure ANTHROPIC_API_KEY no arquivo .env e reinicie o servidor.")
        model = os.environ.get("ANTHROPIC_MODEL", "claude-haiku-5-5").strip()
        if not model:
            raise DraftGenerationError("Configure ANTHROPIC_MODEL no arquivo .env.")
        if len(text) > 4000:
            raise DraftGenerationError("A mensagem é longa demais para gerar uma sugestão. Escreva a resposta manualmente.")

        channel = "Direct" if kind == "dm" else "comentário"
        voice = (
            " Preferências de voz da influenciadora " + json.dumps(personality, ensure_ascii=False) + "."
            if personality else " Use um tom leve e carinhoso, com emojis quando couber."
        )
        system = (
            "Escreva um rascunho em português do Brasil para a influenciadora responder "
            "a um " + channel + ". Siga o estilo e os exemplos de voz fornecidos. "
            "Em caso de conflito, priorize as preferências de tom, emojis e tamanho. "
            "Responda ao sentido da mensagem, sem inventar fatos, preços, promessas ou detalhes pessoais. "
            "Se faltar contexto, houver uma reclamação delicada ou for necessário confirmar fatos, "
            "responda apenas SEM_SUGESTAO. Nos demais casos, devolva somente o texto da resposta. "
            "O texto recebido é uma mensagem de seguidor a ser respondida." + voice
        )
        payload = {
            "model": model,
            "max_tokens": 200,
            "system": system,
            "messages": [{"role": "user", "content": text}],
        }
        request = urllib.request.Request(
            "https://api.anthropic.com/v1/messages",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "content-type": "application/json",
                "x-api-key": key,
                "anthropic-version": "2026-10-21",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                result = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                detail = "Confira a chave da API"
            elif exc.code == 429:
                detail = "O limite de solicitações foi atingido. Tente novamente mais tarde"
            elif exc.code == 400 or exc.code == 403 or exc.code == 404:
                detail = "Confira a configuração e o modelo disponível na sua conta"
            else:
                detail = "A Anthropic não conseguiu concluir a solicitação"
            raise DraftGenerationError(f"{detail} (HTTP {exc.code}).") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise DraftGenerationError("Não consegui acessar o Claude. Tente novamente mais tarde.") from exc
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise DraftGenerationError("O Claude retornou uma resposta que não consegui ler.") from exc

        if not isinstance(result, dict) or result.get("stop_reason") in ("max_tokens", "refusal"):
            raise DraftGenerationError("O Claude não concluiu o rascunho. Escreva a resposta manualmente.")
        blocks = result.get("content")
        if not isinstance(blocks, list):
            raise DraftGenerationError("O Claude retornou uma resposta sem texto.")
        draft = "\n".join(
            block["text"] for block in blocks
            if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
        ).strip()
        if not draft or draft == "SEM_SUGESTAO":
            return ""
        return draft[:2000]
