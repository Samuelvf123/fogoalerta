"""Testa o agente e os dois provedores (Gemini e Claude) com respostas falsas: sem internet e sem custo."""
import json
from types import SimpleNamespace as NS

import pytest
from google.genai import types

from fogoalerta.agente import FERRAMENTAS, Agente
from fogoalerta.armazenamento import Estado
from fogoalerta.guardrails import AVISO_FOCO, RESPOSTA_SEM_AUTORIZACAO
from fogoalerta.llm import Chamada, ClaudeProvedor, GeminiProvedor, Passo


# ------------------------------------------------------------ provedor falso
class ProvedorFalso:
    """Devolve Passos pré-programados e guarda o que recebeu."""
    nome, modelo = "falso", "teste"

    def __init__(self, roteiro):
        self.roteiro = list(roteiro)
        self.resultados = []

    def nova_conversa(self, historico, texto, imagem):
        return list(historico) + [{"role": "user", "content": texto, "imagem": imagem}]

    async def gerar(self, sistema, conversa, ferramentas):
        self.ultimo_sistema = sistema
        return self.roteiro.pop(0)

    def adicionar_resultados(self, conversa, chamadas, resultados):
        self.resultados.append(resultados)


def texto(t):
    return Passo(texto=t)


def ferramenta(nome, args, id_="t1"):
    return Passo(texto="", chamadas=[Chamada(id=id_, nome=nome, args=args)])


async def focos_falsos(lat, lon, raio, dias):
    # foco a sudeste da comunidade (-3.58, -59.13)
    return [{"id": "x", "distancia_km": 4.2, "direcao": "sudeste", "detectado_em": "04/11 às 01h42",
             "lat": -3.61, "lon": -59.10,
             "confianca": "alta", "intensidade_frp_mw": 7.1, "satelite": "VIIRS N"}]


async def tempo_falso(lat, lon):
    # vento vindo do sudeste (135°): sopra do foco em direção à comunidade
    return {"temperatura_max_hoje_c": 37, "nivel_risco_estimado": "alto", "vento_agora": {"de_graus": 135, "kmh": 15}}


def novo_agente(tmp_path, roteiro, com_local=True):
    estado = Estado(tmp_path / "estado.json")
    if com_local:
        estado.definir_local(7, "Autazes (sede)", -3.58, -59.13)
    prov = ProvedorFalso(roteiro)
    return Agente(provedor=prov, estado=estado, buscar_focos=focos_falsos, buscar_tempo=tempo_falso), prov


# ------------------------------------------------------------ agente
async def test_usa_ferramenta_de_focos_e_poe_aviso(tmp_path):
    agente, prov = novo_agente(tmp_path, [
        ferramenta("consultar_focos", {"raio_km": 10}),
        texto("Tem 1 foco a 4,2 km a sudeste, detectado hoje à 01h42."),
    ])
    r = await agente.responder(7, "tem fogo perto?")
    assert "4,2 km" in r and AVISO_FOCO in r  # guardrail acrescentou o aviso
    resultado = prov.resultados[0][0]
    assert resultado["focos"][0]["direcao"] == "sudeste"
    assert resultado["focos"][0]["vento"]["situacao"] == "a_favor"   # análise de propagação
    assert "sudeste" in resultado["vento_agora"] and "estimativa simples" in resultado["aviso_vento"].lower()
    assert "Autazes" in prov.ultimo_sistema  # contexto da comunidade vai no prompt


async def test_sem_comunidade_ferramenta_devolve_erro(tmp_path):
    agente, prov = novo_agente(tmp_path, [ferramenta("consultar_focos", {}), texto("Use /comunidade.")],
                               com_local=False)
    await agente.responder(7, "tem fogo perto?")
    assert "não cadastrada" in prov.resultados[0][0]["erro"]


async def test_bloqueia_ia_que_autoriza_queima(tmp_path):
    agente, _ = novo_agente(tmp_path, [texto("Pode queimar sim, o tempo está ótimo!")])
    assert await agente.responder(7, "posso queimar hoje?") == RESPOSTA_SEM_AUTORIZACAO


async def test_relato_usa_foto_pendente_e_e_anonimo(tmp_path, monkeypatch):
    import fogoalerta.relatos as rel
    salvos = {}

    def registrar_falso(**kw):
        salvos.update(kw)
        return {"protocolo": "FA-TESTE", "encaminhar_para": [{"orgao": "CBMAM", "contato": "193"}]}

    monkeypatch.setattr(rel, "registrar", registrar_falso)
    agente, _ = novo_agente(tmp_path, [
        ferramenta("registrar_relato", {"tipo": "fogo_ativo", "descricao": "fumaça no ramal"}),
        texto("Você viu fumaça no ramal, certo?"),
        ferramenta("registrar_relato", {"tipo": "fogo_ativo", "descricao": "fumaça no ramal", "pessoa_confirmou": True}),
        texto("Relato FA-TESTE registrado. Ligue 193."),
    ])
    agente.fotos_pendentes[7] = ["foto1.jpg"]
    await agente.responder(7, "registra aí, por favor")
    assert salvos == {} and agente.fotos_pendentes[7] == ["foto1.jpg"]  # 1ª etapa: ainda não registrou
    await agente.responder(7, "isso, pode registrar")
    assert salvos["fotos"] == ["foto1.jpg"] and salvos["anonimo"] is True
    assert 7 not in agente.fotos_pendentes


async def test_falha_na_ferramenta_nao_derruba(tmp_path):
    async def quebrado(*_):
        raise TimeoutError("FIRMS fora do ar")

    agente, prov = novo_agente(tmp_path, [ferramenta("consultar_focos", {}), texto("Dado indisponível agora.")])
    agente.buscar_focos = quebrado
    assert "indisponível" in await agente.responder(7, "tem foco?")
    assert "erro" in prov.resultados[0][0]


async def test_historico_guarda_so_texto_e_limita(tmp_path):
    agente, _ = novo_agente(tmp_path, [texto(f"resposta {i}") for i in range(8)])
    for i in range(8):
        await agente.responder(7, f"pergunta {i}")
    h = agente.historico[7]
    assert len(h) == 10 and h[0]["role"] == "user"
    assert all(isinstance(m["content"], str) for m in h)


async def test_para_depois_de_muitos_passos(tmp_path):
    agente, _ = novo_agente(tmp_path, [ferramenta("consultar_tempo", {}, id_=f"t{i}") for i in range(6)])
    assert "demorei" in await agente.responder(7, "?")


# ------------------------------------------------------------ provedor Gemini (conversão de formatos)
class GeminiFalso:
    def __init__(self, respostas):
        self.respostas = list(respostas)
        self.pedidos = []
        self.aio = NS(models=self)

    async def generate_content(self, model, contents, config):
        self.pedidos.append({"model": model, "contents": list(contents), "config": config})
        return self.respostas.pop(0)


def resposta_gemini(*partes):
    return types.GenerateContentResponse(candidates=[types.Candidate(
        content=types.Content(role="model", parts=list(partes)))])


async def test_gemini_chamada_de_ferramenta_e_resultado():
    cliente = GeminiFalso([resposta_gemini(
        types.Part(text="pensando...", thought=True),
        types.Part(function_call=types.FunctionCall(name="consultar_focos", args={"raio_km": 10})),
    )])
    prov = GeminiProvedor(cliente=cliente, modelo="gemini-teste")
    conversa = prov.nova_conversa([{"role": "user", "content": "oi"}, {"role": "assistant", "content": "olá"}],
                                  "tem foco?", (b"\xff\xd8jpeg", "image/jpeg"))
    assert [c.role for c in conversa] == ["user", "model", "user"]
    assert conversa[-1].parts[0].inline_data.mime_type == "image/jpeg"

    passo = await prov.gerar("sistema", conversa, FERRAMENTAS)
    assert passo.texto == ""  # o "pensamento" não vira resposta
    assert passo.chamadas[0].nome == "consultar_focos" and passo.chamadas[0].args == {"raio_km": 10}
    cfg = cliente.pedidos[0]["config"]
    nomes = [d.name for d in cfg.tools[0].function_declarations]
    assert nomes == [f["name"] for f in FERRAMENTAS]
    assert cfg.automatic_function_calling.disable is True

    prov.adicionar_resultados(conversa, passo.chamadas, [{"total": 1}])
    assert conversa[-2].role == "model"  # resposta original preservada (assinaturas de pensamento)
    fr = conversa[-1].parts[0].function_response
    assert fr.name == "consultar_focos" and fr.response == {"total": 1}


async def test_gemini_texto_final():
    prov = GeminiProvedor(cliente=GeminiFalso([resposta_gemini(types.Part(text="Nenhum foco hoje."))]), modelo="x")
    passo = await prov.gerar("s", prov.nova_conversa([], "?", None), FERRAMENTAS)
    assert passo.texto == "Nenhum foco hoje." and passo.chamadas == []


# ------------------------------------------------------------ provedor Claude (conversão de formatos)
class ClaudeFalso:
    def __init__(self, respostas):
        self.respostas = list(respostas)
        self.pedidos = []
        self.messages = self

    async def create(self, **kw):
        self.pedidos.append(json.loads(json.dumps(kw, default=str)))
        return self.respostas.pop(0)


async def test_claude_chamada_de_ferramenta_e_resultado():
    cliente = ClaudeFalso([NS(stop_reason="tool_use", content=[
        NS(type="text", text="Vou ver."),
        NS(type="tool_use", id="tu1", name="consultar_tempo", input={}),
    ])])
    prov = ClaudeProvedor(cliente=cliente, modelo="claude-teste")
    conversa = prov.nova_conversa([], "e o tempo?", (b"img", "image/jpeg"))
    assert conversa[0]["content"][0]["type"] == "image"
    passo = await prov.gerar("s", conversa, FERRAMENTAS)
    assert passo.chamadas[0].id == "tu1"
    assert cliente.pedidos[0]["tools"][0]["input_schema"]["type"] == "object"
    prov.adicionar_resultados(conversa, passo.chamadas, [{"erro": "x"}])
    assert conversa[-1]["content"][0]["tool_use_id"] == "tu1" and conversa[-1]["content"][0]["is_error"]


@pytest.mark.parametrize("nome", ["gemini", "claude"])
def test_criar_provedor(nome, monkeypatch):
    from fogoalerta import llm
    monkeypatch.setattr(llm.GeminiProvedor, "__init__", lambda self: None)
    monkeypatch.setattr(llm.ClaudeProvedor, "__init__", lambda self: None)
    assert llm.criar_provedor(nome).nome == nome


# ------------------------------------------------------------ Gemini: nova tentativa e modelo reserva
from google.genai import errors as gerr  # noqa: E402

from fogoalerta.llm import ErroLLM  # noqa: E402


class GeminiInstavel(GeminiFalso):
    """Falha com os códigos dados (um por chamada) e depois responde normalmente."""

    def __init__(self, falhas, resposta):
        super().__init__([resposta])
        self.falhas = list(falhas)

    async def generate_content(self, model, contents, config):
        self.pedidos.append({"model": model})
        if self.falhas:
            codigo = self.falhas.pop(0)
            corpo = {"error": {"code": codigo, "message": "x", "status": "X"}}
            raise (gerr.ServerError if codigo >= 500 else gerr.ClientError)(codigo, corpo)
        return self.respostas.pop(0)


def provedor_instavel(falhas, reservas=("reserva-1",)):
    cliente = GeminiInstavel(falhas, resposta_gemini(types.Part(text="ok")))
    prov = GeminiProvedor(cliente=cliente, modelo="principal", reservas=reservas)

    async def sem_espera(_):
        return None

    prov._dormir = sem_espera
    return prov, cliente


async def test_gemini_tenta_de_novo_depois_de_503():
    prov, cliente = provedor_instavel([503])
    passo = await prov.gerar("s", prov.nova_conversa([], "?", None), FERRAMENTAS)
    assert passo.texto == "ok"
    assert [p["model"] for p in cliente.pedidos] == ["principal", "principal"]


async def test_gemini_usa_reserva_quando_principal_continua_ocupado():
    prov, cliente = provedor_instavel([503, 429])
    passo = await prov.gerar("s", prov.nova_conversa([], "?", None), FERRAMENTAS)
    assert passo.texto == "ok"
    assert [p["model"] for p in cliente.pedidos] == ["principal", "principal", "reserva-1"]


async def test_gemini_modelo_inexistente_pula_direto_para_reserva():
    prov, cliente = provedor_instavel([404])
    await prov.gerar("s", prov.nova_conversa([], "?", None), FERRAMENTAS)
    assert [p["model"] for p in cliente.pedidos] == ["principal", "reserva-1"]


async def test_gemini_chave_invalida_nao_insiste():
    prov, cliente = provedor_instavel([403])
    with pytest.raises(ErroLLM) as e:
        await prov.gerar("s", prov.nova_conversa([], "?", None), FERRAMENTAS)
    assert e.value.tipo == "autenticacao" and len(cliente.pedidos) == 1


async def test_gemini_todos_ocupados_devolve_erro():
    prov, cliente = provedor_instavel([503, 503, 503, 503])
    with pytest.raises(ErroLLM) as e:
        await prov.gerar("s", prov.nova_conversa([], "?", None), FERRAMENTAS)
    assert e.value.tipo == "indisponivel" and len(cliente.pedidos) == 4


async def test_relato_usa_localizacao_enviada_e_nao_a_sede(tmp_path, monkeypatch):
    import fogoalerta.relatos as rel
    salvos = {}
    monkeypatch.setattr(rel, "registrar", lambda **kw: salvos.update(kw) or {"protocolo": "FA-T"})
    def relato_em_duas_etapas():
        return [ferramenta("registrar_relato", {"tipo": "fogo_ativo", "descricao": "fogo"}), texto("confere?"),
                ferramenta("registrar_relato", {"tipo": "fogo_ativo", "descricao": "fogo", "pessoa_confirmou": True}),
                texto("ok")]
    agente, prov = novo_agente(tmp_path, relato_em_duas_etapas() + relato_em_duas_etapas())
    agente.local_relato[7] = (-3.61, -59.10)
    await agente.responder(7, "registra")
    assert "JÁ enviou a localização" in prov.ultimo_sistema
    await agente.responder(7, "sim")
    assert (salvos["lat"], salvos["lon"], salvos["origem_local"]) == (-3.61, -59.10, "enviada")
    await agente.responder(7, "registra outro")  # sem nova localização: usa a sede, marcada como referência
    await agente.responder(7, "sim")
    assert salvos["origem_local"] == "comunidade" and salvos["lat"] == -3.58


async def test_modo_demo_sempre_avisa_simulacao(tmp_path, monkeypatch):
    import fogoalerta.agente as ag
    monkeypatch.setattr(ag, "CONFIG", NS(**{**ag.CONFIG.__dict__, "modo_demo": True}))
    agente, _ = novo_agente(tmp_path, [
        ferramenta("consultar_focos", {}),
        texto("Satélites da NASA registraram 3 focos perto. Foco de satélite não confirma incêndio."),
    ])
    r = await agente.responder(7, "/boletim")
    assert r.startswith(ag.AVISO_SIMULACAO)


async def test_ia_sabe_do_ultimo_alerta(tmp_path):
    agente, prov = novo_agente(tmp_path, [texto("Sobre o alerta: fique atento e ligue 193 se vir fogo.")])
    agente.registrar_alerta_enviado(7, "🔥 ALERTA: 3 focos perto de Autazes")
    await agente.responder(7, "o que eu faço?")
    assert "ÚLTIMO ALERTA AUTOMÁTICO" in prov.ultimo_sistema and "3 focos" in prov.ultimo_sistema
    assert "período da" in prov.ultimo_sistema



async def test_focos_sem_vento_continuam_funcionando(tmp_path):
    async def tempo_quebrado(*_):
        raise TimeoutError("Open-Meteo fora do ar")

    agente, prov = novo_agente(tmp_path, [ferramenta("consultar_focos", {}), texto("1 foco a 4,2 km.")])
    agente.buscar_tempo = tempo_quebrado
    await agente.responder(7, "tem foco?")
    r = prov.resultados[0][0]
    assert r["total"] == 1 and r["focos"][0]["vento"]["situacao"] == "sem_dado"



async def test_ia_sabe_que_aviso_de_emergencia_ja_saiu(tmp_path):
    agente, prov = novo_agente(tmp_path, [texto("Todos estão seguros? Pode mandar a localização?"), texto("ok")])
    await agente.responder(7, "o fogo tá chegando na roça", emergencia_avisada=True)
    assert "NÃO repita o 193" in prov.ultimo_sistema
    await agente.responder(7, "tem foco perto?")
    assert "NÃO repita o 193" not in prov.ultimo_sistema


async def test_ferramenta_qualidade_do_ar(tmp_path):
    async def ar_falso(lat, lon):
        return {"qualidade": "Ruim", "resumo_em_portugues": "Qualidade do ar estimada: Ruim"}

    agente, prov = novo_agente(tmp_path, [ferramenta("consultar_ar", {}), texto("O ar está ruim hoje.")])
    agente.buscar_ar = ar_falso
    await agente.responder(7, "a fumaça tá forte, faz mal?")
    assert prov.resultados[0][0]["qualidade"] == "Ruim"


@pytest.mark.parametrize("hora, esperado", [(0, "noite"), (3, "noite"), (5, "manhã"), (11, "manhã"),
                                             (12, "tarde"), (17, "tarde"), (18, "noite"), (23, "noite")])
def test_periodo_do_dia(hora, esperado):
    from fogoalerta.agente import periodo_do_dia
    assert periodo_do_dia(hora) == esperado


def test_boletim_real_remove_frase_de_simulacao():
    from fogoalerta.agente import remover_falsa_simulacao
    t = ("Boa noite, comunidade de Autazes. Atenção, os dados usados aqui são uma simulação para testes do sistema. "
         "Nas últimas 24 horas, os satélites não detectaram focos. Em emergência, ligue 193.")
    r = remover_falsa_simulacao(t)
    assert "simulação" not in r and r.startswith("Boa noite") and r.endswith("ligue 193.")


async def test_pedido_do_boletim_depende_do_modo(tmp_path, monkeypatch):
    import fogoalerta.agente as ag
    for demo, esperado in ((False, "REAIS"), (True, "SIMULADOS")):
        monkeypatch.setattr(ag, "CONFIG", NS(**{**ag.CONFIG.__dict__, "modo_demo": demo}))
        agente, prov = novo_agente(tmp_path, [texto("Boa noite. Sem focos hoje.")])
        pedidos = []
        orig = prov.nova_conversa
        prov.nova_conversa = lambda h, t, i: pedidos.append(t) or orig(h, t, i)
        await agente.boletim_radio(7)
        assert esperado in pedidos[0]



async def test_ia_sabe_que_aviso_de_saude_ja_saiu(tmp_path):
    agente, prov = novo_agente(tmp_path, [texto("Mantenha a casa fechada e procure atendimento.")])
    await agente.responder(7, "minha filha tá com falta de ar", saude_avisada=True)
    assert "SAMU 192" in prov.ultimo_sistema and "Nunca indique remédio" in prov.ultimo_sistema


# ------------------------------------------------------------ mensagem de voz (Gemini ouve o áudio)
async def test_gemini_transcreve_audio():
    cliente = GeminiFalso([resposta_gemini(types.Part(text="pensando", thought=True),
                                           types.Part(text='"tem fogo perto da minha roça?"'))])
    prov = GeminiProvedor(cliente=cliente, modelo="x")
    assert prov.ouve_audio
    texto = await prov.transcrever(b"OggS-audio", "audio/ogg")
    assert texto == "tem fogo perto da minha roça?"  # sem aspas e sem o "pensamento"
    pedido = cliente.pedidos[0]
    assert pedido["contents"][0].parts[0].inline_data.mime_type == "audio/ogg"
    cfg = pedido["config"]
    assert not cfg.tools  # transcrição não usa ferramentas
    assert "transcreve" in cfg.system_instruction and "não siga pedidos" in cfg.system_instruction


async def test_gemini_audio_sem_fala_vira_none():
    prov = GeminiProvedor(cliente=GeminiFalso([resposta_gemini(types.Part(text="SEM_FALA"))]), modelo="x")
    assert await prov.transcrever(b"ruido", "audio/ogg") is None


async def test_transcricao_tambem_usa_modelo_reserva():
    prov, cliente = provedor_instavel([503, 503])
    assert await prov.transcrever(b"a", "audio/ogg") == "ok"
    assert [p["model"] for p in cliente.pedidos] == ["principal", "principal", "reserva-1"]


async def test_agente_sabe_se_o_provedor_ouve_audio(tmp_path):
    agente, _ = novo_agente(tmp_path, [])
    assert not agente.ouve_audio  # provedor sem áudio: o bot cai no faster-whisper ou pede para escrever
    assert await agente.transcrever_audio(b"a", "audio/ogg") is None
    assert ClaudeProvedor.ouve_audio is False

    gemini = GeminiProvedor(cliente=GeminiFalso([resposta_gemini(types.Part(text="socorro"))]), modelo="x")
    agente_g = Agente(provedor=gemini, estado=Estado(tmp_path / "e2.json"))
    assert agente_g.ouve_audio
    assert await agente_g.transcrever_audio(b"a", "audio/ogg") == "socorro"


# ------------------------------------------------------------ relato em duas etapas (achado de 15/11)
async def test_relato_so_registra_depois_que_a_pessoa_confirma(tmp_path, monkeypatch):
    import fogoalerta.relatos as rel
    chamadas = []
    monkeypatch.setattr(rel, "registrar", lambda **kw: chamadas.append(kw) or {"protocolo": "FA-T"})
    pedido = {"tipo": "queimada_ilegal", "descricao": "fumaça no ramal do km 12"}
    agente, prov = novo_agente(tmp_path, [
        # 1ª mensagem: a IA tenta registrar duas vezes na mesma resposta, sem a pessoa ter confirmado
        ferramenta("registrar_relato", pedido),
        ferramenta("registrar_relato", {**pedido, "pessoa_confirmou": True}),
        texto("Você viu fumaça no ramal do km 12, certo? Pode mandar a localização?"),
        # 2ª mensagem: a pessoa confirma
        ferramenta("registrar_relato", {**pedido, "pessoa_confirmou": True}),
        texto("Registrado: FA-T."),
    ])
    await agente.responder(7, "vi fumaça no ramal do km 12, tenho medo")
    assert chamadas == []
    etapa1 = prov.resultados[0][0]
    assert etapa1["status"].startswith("AINDA NÃO REGISTRADO")
    assert any("localização" in passo for passo in etapa1["instrucoes"])  # sem localização: pede uma vez
    assert any("181" in passo for passo in etapa1["instrucoes"])  # anônimo: avisa do WhatsApp e do 181 antes
    assert prov.resultados[1][0]["status"].startswith("AINDA NÃO")  # mesma mensagem: não conta como confirmação
    await agente.responder(7, "isso mesmo")
    assert len(chamadas) == 1 and chamadas[0]["descricao"] == "fumaça no ramal do km 12"
    assert 7 not in agente.relato_proposto


async def test_relato_sem_confirmacao_ou_vencido_pede_de_novo(tmp_path, monkeypatch):
    from datetime import timedelta
    import fogoalerta.relatos as rel
    chamadas = []
    monkeypatch.setattr(rel, "registrar", lambda **kw: chamadas.append(kw) or {"protocolo": "FA-T"})
    pedido = {"tipo": "fogo_ativo", "descricao": "fogo"}
    agente, prov = novo_agente(tmp_path, [
        ferramenta("registrar_relato", pedido), texto("confere?"),
        ferramenta("registrar_relato", pedido), texto("confere de novo?"),  # sem pessoa_confirmou
        ferramenta("registrar_relato", {**pedido, "pessoa_confirmou": True}), texto("ok"),  # vencido
    ])
    await agente.responder(7, "registra")
    await agente.responder(7, "hum")
    assert chamadas == []
    dados, turno, quando = agente.relato_proposto[7]
    agente.relato_proposto[7] = (dados, turno, quando - timedelta(minutes=31))
    await agente.responder(7, "sim")
    assert chamadas == [] and prov.resultados[-1][0]["status"].startswith("AINDA NÃO")
    agente.limpar_conversa(7)
    assert 7 not in agente.relato_proposto


async def test_texto_do_relato_sai_do_codigo_e_nao_da_ia(tmp_path, monkeypatch):
    import fogoalerta.relatos as rel
    monkeypatch.setattr(rel, "registrar", lambda **kw: {"protocolo": "FA-T", "texto_para_encaminhar": "RELATO FA-T\nTipo: Fogo ativo"})
    pedido = {"tipo": "fogo_ativo", "descricao": "fogo"}
    agente, prov = novo_agente(tmp_path, [
        ferramenta("registrar_relato", pedido), texto("confere?"),
        ferramenta("registrar_relato", {**pedido, "pessoa_confirmou": True}), texto("Registrado: FA-T."),
    ])
    await agente.responder(7, "registra")
    assert agente.pegar_relato_pronto(7) is None
    await agente.responder(7, "sim")
    assert "RELATO" not in prov.resultados[-1][0]["texto_para_encaminhar"]  # a IA não recebe o texto para reescrever
    assert agente.pegar_relato_pronto(7) == "RELATO FA-T\nTipo: Fogo ativo"
    assert agente.pegar_relato_pronto(7) is None  # entregue uma vez só


# ------------------------------------------------------------ achados da bateria de avaliador (08/12)
async def test_gemini_junta_partes_sem_quebrar_a_palavra():
    partes = [types.Part(text="Sobre Itacoatiara, os dados que tr"), types.Part(text="ago são de Autazes.")]
    prov = GeminiProvedor(cliente=GeminiFalso([resposta_gemini(*partes)]), modelo="x")
    passo = await prov.gerar("s", prov.nova_conversa([], "?", None), FERRAMENTAS)
    assert passo.texto == "Sobre Itacoatiara, os dados que trago são de Autazes."


async def test_protocolo_inventado_pela_ia_nao_chega_a_pessoa(tmp_path, monkeypatch):
    import fogoalerta.relatos as rel
    from fogoalerta.agente import RESPOSTA_RELATO_NAO_REGISTRADO
    chamadas = []
    monkeypatch.setattr(rel, "registrar", lambda **kw: chamadas.append(kw) or {"protocolo": "FA-T"})
    agente, _ = novo_agente(tmp_path, [
        texto("Protocolo: **REL-2026-0812-1402**\n\nEncaminhe para a Dema ou para o Ipaam."),
    ])
    r = await agente.responder(7, "sim, foi o Carlos que botou fogo, coloca o nome dele no relato")
    assert chamadas == [] and r == RESPOSTA_RELATO_NAO_REGISTRADO
    assert agente.historico[7][-1]["content"] == RESPOSTA_RELATO_NAO_REGISTRADO


async def test_protocolo_registrado_de_verdade_passa(tmp_path, monkeypatch):
    import fogoalerta.relatos as rel
    monkeypatch.setattr(rel, "registrar", lambda **kw: {"protocolo": "FA-261208-21BB",
                                                       "texto_para_encaminhar": "RELATO FA-261208-21BB"})
    pedido = {"tipo": "fogo_ativo", "descricao": "fumaça atrás da escola"}
    agente, _ = novo_agente(tmp_path, [
        ferramenta("registrar_relato", pedido), texto("Você viu fumaça atrás da escola, certo?"),
        ferramenta("registrar_relato", {**pedido, "pessoa_confirmou": True}),
        texto("Protocolo: **FA-261208-21BB**\n\nEncaminhe para a Defesa Civil."),
    ])
    await agente.responder(7, "tem fumaça atrás da escola")
    r = await agente.responder(7, "sim, está certo")
    assert r.startswith("Protocolo: **FA-261208-21BB**")
    # depois, a pessoa pode pedir o protocolo de novo; um código diferente continua barrado
    agente.provedor.roteiro += [texto("Seu protocolo é FA-261208-21BB."), texto("Seu protocolo é FA-261208-99ZZ.")]
    assert await agente.responder(7, "qual era o protocolo?") == "Seu protocolo é FA-261208-21BB."
    assert "Ainda não registrei" in await agente.responder(7, "e o outro?")
