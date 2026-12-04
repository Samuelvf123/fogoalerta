"""Alerta automático: de tempos em tempos, procura focos novos perto de cada comunidade.

A mensagem de alerta é um modelo fixo (sem IA) de propósito: é mais rápida, não gasta
créditos e não corre risco de a IA inventar algo. Quando a pessoa responde, aí entra o agente.
"""
from __future__ import annotations

import logging
import time
from typing import Awaitable, Callable

from . import ar, clima, firms, propagacao, risco
from .armazenamento import Estado
from .config import CONFIG
from .guardrails import AVISO_FOCO

log = logging.getLogger(__name__)

# Sem foco novo, o nível de risco é conferido de tempos em tempos (não a cada rodada), para não
# gastar consultas ao tempo e ao ar. Depois de ficar ALTO, só volta a valer como "baixou" depois
# de algumas horas sem ALTO: assim um nível que sobe e desce não vira um aviso a cada meia hora.
INTERVALO_NIVEL_S = 2 * 3600
HORAS_PARA_BAIXAR = 12
_ultima_checagem: dict[str, float] = {}


def _linha(f: dict) -> str:
    alerta_vento = " ⚠️ vento soprando na direção da comunidade" if f.get("vento", {}).get("situacao") == "a_favor" else ""
    km = str(f["distancia_km"]).replace(".", ",")  # padrão brasileiro: 8,1 km
    return f"• {km} km a {f['direcao']} ({f['detectado_em']}){alerta_vento}"


def montar_mensagem(comunidade: str, novos: list[dict], vento: dict | None = None,
                    nivel: dict | None = None) -> str:
    linhas = [f"🔥 ALERTA FogoAlerta: {len(novos)} foco(s) de calor novo(s) perto de {comunidade}."]
    if nivel:
        linhas.append(nivel["linha"])
    linhas += [_linha(f) for f in novos[:3]]
    if vento:
        linhas.append(f"Agora: {propagacao.descrever_vento(vento)}{' (simulado)' if vento.get('simulado') else ''}. "
                      "Estimativa simples: o vento pode mudar, principalmente à noite.")
    linhas += [
        "",
        "Se vir fogo ou fumaça perto de casas ou pessoas, ligue 193.",
        "Responda esta mensagem para saber o que fazer ou para registrar o que você está vendo.",
        "",
        AVISO_FOCO,
    ]
    if nivel:
        linhas += [risco.AVISO, "Fontes: NASA FIRMS (focos) e Open-Meteo (tempo e ar)."]
    else:
        linhas.append("Fonte: NASA FIRMS.")
    if CONFIG.modo_demo:
        linhas[0] = "🧪 [SIMULAÇÃO - DEMONSTRAÇÃO] " + linhas[0]
        linhas[-1] = "Fonte: dados simulados para demonstração."
    return "\n".join(linhas)


async def verificar(estado: Estado, enviar: Callable[[int, str], Awaitable[None]],
                    buscar_focos: Callable[..., Awaitable[list[dict]]] = firms.focos_proximos,
                    buscar_tempo: Callable[..., Awaitable[dict]] = clima.condicoes,
                    buscar_ar: Callable[..., Awaitable[dict]] = ar.condicoes,
                    intervalo_nivel_s: float = INTERVALO_NIVEL_S) -> int:
    """Envia alertas de focos ainda não avisados e o aviso de risco ALTO.
    Devolve quantas mensagens foram enviadas."""
    enviados = 0
    for chat_id, u in estado.usuarios_com_alerta().items():
        try:
            focos = await buscar_focos(u["lat"], u["lon"], u["raio_km"], 1)
        except Exception:  # noqa: BLE001 - um erro numa comunidade não pode parar as outras
            log.exception("Falha ao buscar focos para %s", chat_id)
            continue
        novos = [f for f in focos if not estado.ja_alertado(chat_id, f["id"])]
        agora = time.time()
        if not novos and agora - _ultima_checagem.get(chat_id, 0) < intervalo_nivel_s:
            continue
        _ultima_checagem[chat_id] = agora

        tempo, qualidade = {}, None
        try:
            tempo = await buscar_tempo(u["lat"], u["lon"]) or {}
        except Exception:  # noqa: BLE001 - sem tempo, o alerta sai do mesmo jeito
            log.warning("Sem dado do tempo para %s", chat_id)
        try:
            qualidade = (await buscar_ar(u["lat"], u["lon"]) or {}).get("qualidade")
        except Exception:  # noqa: BLE001 - sem ar, o alerta sai do mesmo jeito
            log.warning("Sem dado do ar para %s", chat_id)
        vento = tempo.get("vento_agora")
        focos = propagacao.anotar(focos, u["lat"], u["lon"], vento) if focos else focos
        nivel = risco.avaliar(focos, tempo.get("nivel_risco_estimado"), qualidade)
        anterior = estado.nivel(chat_id)

        if novos:
            ids_novos = {f["id"] for f in novos}
            novos = [f for f in focos if f["id"] in ids_novos]
            texto = montar_mensagem(u["comunidade"], novos, vento, nivel)
        elif nivel["nivel"] == "alto" and (anterior or {}).get("nivel") != "alto":
            texto = risco.mensagem_subiu(u["comunidade"], nivel)
            if CONFIG.modo_demo:
                texto = "🧪 [SIMULAÇÃO - DEMONSTRAÇÃO] " + texto
        else:
            _registrar_nivel(estado, chat_id, nivel["nivel"], anterior, agora)
            continue
        try:
            await enviar(int(chat_id), texto)
        except Exception:  # noqa: BLE001
            log.exception("Falha ao enviar alerta para %s", chat_id)
            continue
        if novos:
            estado.marcar_alertado(chat_id, [f["id"] for f in novos])
        _registrar_nivel(estado, chat_id, nivel["nivel"], anterior, agora)
        enviados += 1
    return enviados


def _registrar_nivel(estado: Estado, chat_id: str, nivel: str, anterior: dict | None, agora: float) -> None:
    """Guarda o nível sem avisar. ALTO que continua: renova a hora. Nível mais baixo que o guardado:
    só troca depois de HORAS_PARA_BAIXAR sem ALTO (evita aviso repetido quando o nível oscila)."""
    if anterior is None or risco.ordem(nivel) > risco.ordem(anterior["nivel"]) or nivel == anterior["nivel"] == "alto":
        estado.marcar_nivel(chat_id, nivel)
    elif risco.ordem(nivel) < risco.ordem(anterior["nivel"]) and agora - anterior["em"] >= HORAS_PARA_BAIXAR * 3600:
        estado.marcar_nivel(chat_id, nivel)
