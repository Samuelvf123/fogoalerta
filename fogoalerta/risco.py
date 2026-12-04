"""Nível de risco da comunidade: baixo, moderado ou alto. Estimativa simples do protótipo.

Junta o que o bot já mede: focos de calor perto (distância e vento), o tempo (calor, vento e
dias sem chuva) e a fumaça no ar (escala do Conama). As regras são fixas, no código, sem IA.
NÃO é índice oficial, e "baixo" nunca quer dizer que pode queimar.

A Defesa Civil avisa quando o risco já é grande. A ideia aqui é mostrar o risco antes,
e avisar a comunidade quando ele sobe.
"""
from __future__ import annotations

import logging
from typing import Awaitable, Callable

from . import propagacao

log = logging.getLogger(__name__)

NIVEIS = ("baixo", "moderado", "alto")
EMOJI = {"baixo": "🟢", "moderado": "🟡", "alto": "🔴"}
KM_MUITO_PERTO = 5
AR_ALTO = {"Muito ruim", "Péssima"}
AR_MODERADO = {"Ruim"}
AVISO = "Nível estimado pelo FogoAlerta, não é índice oficial. Risco baixo não quer dizer que pode queimar."

CONSELHO = {
    "alto": ("Fique de olho na fumaça e no vento. Deixe crianças, idosos e quem tem problema de respiração "
             "longe da fumaça, e combine com os vizinhos o que fazer se o fogo chegar perto."),
    "moderado": "Evite qualquer uso de fogo: com o tempo seco, ele escapa fácil e vira incêndio.",
    "baixo": "As regras do uso do fogo continuam valendo. Se tiver dúvida, pergunte aqui.",
}


def ordem(nivel: str | None) -> int:
    return NIVEIS.index(nivel) if nivel in NIVEIS else -1


def _km(valor: float) -> str:
    return str(round(valor, 1)).replace(".", ",")  # padrão brasileiro: 3,2 km


def avaliar(focos: list[dict] | None, nivel_tempo: str | None = None,
            qualidade_ar: str | None = None) -> dict:
    """focos: já anotados por propagacao.anotar (None = não deu para consultar os focos).
    nivel_tempo: "baixo"/"moderado"/"alto" de clima.resumir. qualidade_ar: "Boa"..."Péssima" de ar.resumir."""
    altos: list[str] = []
    moderados: list[str] = []
    focos_ok = focos is not None
    focos = focos or []

    a_favor_perto = [f for f in focos if f["distancia_km"] < KM_MUITO_PERTO
                     and (f.get("vento") or {}).get("situacao") == "a_favor"]
    if a_favor_perto:
        km = min(f["distancia_km"] for f in a_favor_perto)
        altos.append(f"foco de calor a {_km(km)} km com o vento soprando para a comunidade")
    if focos and nivel_tempo == "alto":
        altos.append("foco de calor perto e tempo muito seco, quente ou com vento forte")
    if qualidade_ar in AR_ALTO:
        altos.append(f"qualidade do ar {qualidade_ar.lower()} por causa da fumaça")

    if focos:
        km = min(f["distancia_km"] for f in focos)
        moderados.append(f"{len(focos)} foco(s) de calor perto, o mais perto a {_km(km)} km")
    if nivel_tempo in ("moderado", "alto"):
        moderados.append("tempo seco e quente, o fogo se espalha mais fácil")
    if qualidade_ar in AR_MODERADO:
        moderados.append("qualidade do ar ruim por causa da fumaça")

    faltou = [nome for nome, ok in (("focos de satélite", focos_ok), ("tempo", nivel_tempo is not None),
                                     ("qualidade do ar", qualidade_ar is not None)) if not ok]
    if altos:
        nivel, motivos = "alto", altos
    elif moderados:
        nivel, motivos = "moderado", moderados
    else:
        nivel = "baixo"
        motivos = [m for m, ok in (("nenhum foco de calor perto nas últimas 24 horas", focos_ok),
                                   ("tempo com risco baixo de o fogo se espalhar", nivel_tempo is not None),
                                   (f"qualidade do ar {str(qualidade_ar).lower()}", qualidade_ar is not None)) if ok]
    return {
        "nivel": nivel,
        "emoji": EMOJI[nivel],
        "motivos": motivos,
        "faltou": faltou,
        "linha": f"{EMOJI[nivel]} Nível de risco: {nivel.upper()}" + (f" ({'; '.join(motivos)})" if motivos else "") + ".",
        "aviso": AVISO,
    }


async def calcular(lat: float, lon: float, raio_km: float,
                   buscar_focos: Callable[..., Awaitable[list[dict]]],
                   buscar_tempo: Callable[..., Awaitable[dict]],
                   buscar_ar: Callable[..., Awaitable[dict]]) -> dict:
    """Consulta focos (24 h), tempo e ar e devolve o nível. Uma consulta que falhar não derruba as outras."""
    focos = tempo = qualidade = None
    try:
        focos = await buscar_focos(lat, lon, raio_km, 1)
    except Exception:  # noqa: BLE001
        log.warning("Nível de risco sem focos (consulta falhou).")
    try:
        tempo = await buscar_tempo(lat, lon)
    except Exception:  # noqa: BLE001
        log.warning("Nível de risco sem dado do tempo.")
    try:
        qualidade = (await buscar_ar(lat, lon)).get("qualidade")
    except Exception:  # noqa: BLE001
        log.warning("Nível de risco sem dado do ar.")
    vento = (tempo or {}).get("vento_agora")
    if focos:
        focos = propagacao.anotar(focos, lat, lon, vento)
    resultado = avaliar(focos, (tempo or {}).get("nivel_risco_estimado"), qualidade)
    resultado["vento"] = vento
    return resultado


def mensagem_consulta(comunidade: str, r: dict) -> str:
    """Resposta fixa (sem IA) do comando /risco."""
    linhas = [f"{r['emoji']} Nível de risco em {comunidade}: {r['nivel'].upper()}"]
    if r["motivos"]:
        linhas.append("Por quê: " + "; ".join(r["motivos"]) + ".")
    if r["faltou"]:
        linhas.append("Sem dado agora de: " + ", ".join(r["faltou"]) + ".")
    linhas += ["", CONSELHO[r["nivel"]], "Se vir fogo ou fumaça perto de casas ou pessoas, ligue 193.", "", AVISO]
    return "\n".join(linhas)


def mensagem_subiu(comunidade: str, r: dict) -> str:
    """Aviso automático quando o nível sobe para ALTO sem foco novo (por exemplo, a fumaça piorou)."""
    return "\n".join([
        f"{r['emoji']} FogoAlerta: o nível de risco em {comunidade} subiu para {r['nivel'].upper()}.",
        "Por quê: " + "; ".join(r["motivos"]) + ".",
        "",
        CONSELHO[r["nivel"]],
        "Se vir fogo ou fumaça perto de casas ou pessoas, ligue 193.",
        "Responda esta mensagem para saber o que fazer. Para ver o risco a qualquer hora, mande /risco.",
        "",
        AVISO,
    ])
