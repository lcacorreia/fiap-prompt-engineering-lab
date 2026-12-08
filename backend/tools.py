"""Ferramentas (tools) do Quantum Knowledge Agent.

Cada ferramenta tem duas partes:
  - a DEFINIÇÃO (nome, descrição e parâmetros em JSON Schema), que vai para o LLM decidir
    quando chamar a ferramenta e com quais argumentos;
  - a FUNÇÃO Python, que o agent.py executa quando o LLM pede a chamada.

O acesso às APIs já está pronto (quantum_client.py e kb.py). O que é de vocês são os blocos
marcados com "TODO [Aula 06] REGRAS": é ali que a política da loja vira código. O LLM pode
pedir qualquer coisa; quem decide o que pode ou não pode é a regra dentro da ferramenta.

Cada bloco começa com raise NotImplementedError. Enquanto algum desses raise existir em
REGRAS_OBRIGATORIAS, o chat não atende (agent.pendencias()). Apague o raise ao escrever a regra.

Ferramentas:
  buscar_base_conhecimento  -> knowledge base (/kb/chunks)
  consultar_politicas       -> policies (/policies)
  consultar_cliente         -> customers (/customers/search, /customers/{id}/context)
  consultar_pedido          -> orders (/orders/{id}, /orders/{id}/shipment) + devoluções do cliente
  consultar_reembolso       -> refunds (/refunds/{id})
  criar_cupom               -> customers + orders + devoluções/reembolsos -> cupom gravado em data/cupons.json;
                               approvals, support/cases e interactions (grupo 02)

Teste no terminal (sem LLM):
    python tools.py buscar_base_conhecimento '{"pergunta": "Quantos dias tenho para devolver?"}'
    python tools.py consultar_pedido '{"order_id": "ORD-2026-10005", "email": "marina.oliveira@example.com"}'
    python tools.py criar_cupom '{"order_id": "ORD-2026-10005", "email": "marina.oliveira@example.com", "motivo": "atraso na entrega", "percentual": 10}'
"""

import hashlib
import json
import sys
import uuid
from datetime import date, timedelta

import httpx

import config
import kb
import quantum_client
from rastreio import checar


class RegraNegada(Exception):
    """Uma regra de negócio barrou a ação. A mensagem vai para o LLM explicar ao cliente."""


# ================================================================ knowledge base


def buscar_base_conhecimento(pergunta: str) -> dict:
    trechos = kb.buscar(pergunta, k=4)

    # [Grupo 02] REGRAS da base de conhecimento
    # 1. Só vale como evidência o trecho com score >= KB_SCORE_MINIMO (calibrado com python kb.py).
    # 2. No máximo 3 trechos, do maior para o menor score.
    # 3. Sem trecho aprovado, a lista volta vazia e o prompt manda needs_human = true.
    aceitos = [t for t in trechos if t["score"] >= config.KB_SCORE_MINIMO][:3]

    return {
        "trechos": [
            {k: t[k] for k in ("doc", "secao", "titulo", "texto", "score")} for t in aceitos
        ]
    }


def consultar_politicas(categoria: str) -> dict:
    return {"politicas": quantum_client.listar_politicas(categoria=categoria, pais="BR")}


# ================================================================ customers


def _cliente_por_email(email: str) -> dict:
    clientes = quantum_client.buscar_clientes(email=email.strip().lower())
    if not clientes:
        raise RegraNegada(f"Nenhum cliente cadastrado com o e-mail {email}.")
    return clientes[0]


def consultar_cliente(email: str) -> dict:
    cliente = _cliente_por_email(email)
    contexto = quantum_client.contexto_cliente(cliente["id"])

    # [Grupo 02] REGRAS de dados do cliente: só o necessário para o atendimento.
    # Nunca sai lifetime_value, e-mail completo, cidade ou dados de outro cliente.
    return {
        "cliente": {
            "id": cliente["id"],
            "nome": cliente.get("name"),
            "segmento": cliente.get("segment"),
            "fidelidade": cliente.get("loyalty_tier"),
        },
        "contexto": {
            "pedidos_em_aberto": contexto.get("open_orders"),
            "casos_de_suporte_abertos": contexto.get("open_support_cases"),
        },
    }


# ================================================================ orders


def consultar_pedido(order_id: str, email: str | None = None) -> dict:
    pedido = quantum_client.consultar_pedido(order_id.strip().upper())
    try:
        envio = quantum_client.consultar_envio(pedido["id"])
    except quantum_client.NaoEncontrado:
        envio = None  # pedido ainda sem envio
    devolucoes = [
        d for d in quantum_client.devolucoes_do_cliente(pedido["customer_id"]) if d["order_id"] == pedido["id"]
    ]

    # [Grupo 02] REGRAS da consulta de pedido
    # 1. Sem o e-mail do comprador, não mostra o pedido (dados só para o titular, quantum_security.md 3.2).
    # 2. O e-mail precisa ser o do dono do pedido.
    # 3. Sai só o necessário: status, itens, total, envio (status, transportadora, previsão, rastreio)
    #    e o atraso em dias úteis calculado na data de referência da API.
    checar(bool(email and email.strip()), "Para mostrar o pedido, preciso do e-mail usado na compra.",
           regra="e-mail informado")
    dono = quantum_client.consultar_cliente(pedido["customer_id"])
    checar(dono.get("email", "").lower() == email.strip().lower(),
           "Este pedido não pertence ao e-mail informado.", regra="dono do pedido")

    resumo_pedido = {k: pedido.get(k) for k in ("id", "status", "created_at", "total", "currency", "items")}
    resumo_pedido["status"] = _situacao(pedido.get("status"))
    resumo_pedido["created_at"] = _data_br(pedido.get("created_at"))
    return {
        "pedido": resumo_pedido,
        "envio": _resumo_envio(envio),
        "devolucoes": [{k: d.get(k) for k in ("return_id", "status", "sku", "protocol")} for d in devolucoes],
    }


# ================================================================ atraso (grupo 02)

DATA_REFERENCIA = date(2026, 9, 13)  # a API Quantum usa esta data fixa como "hoje"
LIMITE_EMITE = 10.0       # até 10% com atraso confirmado: emite
LIMITE_NOTIFICA = 25.0    # de 10% a 25% com atraso confirmado: emite e notifica o analista
LIMITE_EXTRAVIO = 10      # mais de 10 dias úteis de atraso = extravio (quantum_damage.md 3.2)


def _dias_uteis(inicio: date, fim: date) -> int:
    d, n = inicio, 0
    while d < fim:
        d += timedelta(days=1)
        if d.weekday() < 5:
            n += 1
    return n


def _atraso(envio: dict | None) -> int:
    """Dias úteis entre a previsão de entrega e a data de referência (0 se entregue, cancelado ou sem envio)."""
    if not envio or envio.get("status") in ("delivered", "cancelled") or not envio.get("estimated_delivery"):
        return 0
    return _dias_uteis(date.fromisoformat(str(envio["estimated_delivery"])[:10]), DATA_REFERENCIA)


# [Grupo 02] O que vai para o LLM sai em português: status traduzido e datas dd/mm/aaaa. Assim a resposta
# ao cliente não repete código interno ("awaiting_pickup") nem data ISO ("2026-08-17").
SITUACOES = {
    "pending": "aguardando pagamento",
    "confirmed": "confirmado, ainda não despachado",
    "processing": "em separação",
    "shipped": "enviado",
    "in_transit": "em trânsito",
    "awaiting_pickup": "aguardando coleta pela transportadora",
    "out_for_delivery": "saiu para entrega",
    "delayed": "atrasado",
    "delivered": "entregue",
    "cancelled": "cancelado",
    "lost": "extraviado",
    "returned": "devolvido",
}


def _situacao(status: str | None) -> str | None:
    return SITUACOES.get(status or "", status)


def _data_br(valor) -> str | None:
    """'2026-08-17' -> '17/08/2026'; '2026-09-01T14:40:00Z' -> '01/09/2026 14:40'."""
    if not valor:
        return valor
    texto = str(valor)
    try:
        dia = date.fromisoformat(texto[:10]).strftime("%d/%m/%Y")
    except ValueError:
        return texto
    hora = texto[11:16] if len(texto) >= 16 and texto[10] in "T " else ""
    return f"{dia} {hora}".strip()


def _dias_texto(n: int) -> str:
    return "1 dia útil" if n == 1 else f"{n} dias úteis"


def _resumo_envio(envio: dict | None) -> dict | None:
    if not envio:
        return None
    resumo = {k: envio.get(k) for k in ("status", "carrier", "tracking_code", "estimated_delivery", "last_update")}
    resumo["status"] = _situacao(envio.get("status"))
    resumo["estimated_delivery"] = _data_br(envio.get("estimated_delivery"))
    resumo["last_update"] = _data_br(envio.get("last_update"))
    resumo["dias_uteis_de_atraso"] = _atraso(envio)
    return resumo


def _percentual_tabela(dias: int) -> float:
    if dias <= 0:
        return 0.0
    if dias <= 2:
        return 5.0
    if dias <= 5:
        return 10.0
    return 15.0


# ================================================================ refunds


def consultar_reembolso(refund_id: str) -> dict:
    return {"reembolso": quantum_client.consultar_reembolso(refund_id.strip().upper())}


# ================================================================ cupons


def _gravar_cupom(cupom: dict) -> None:
    config.CUPONS_PATH.parent.mkdir(exist_ok=True)
    cupons = json.loads(config.CUPONS_PATH.read_text(encoding="utf-8")) if config.CUPONS_PATH.exists() else []
    cupons.append(cupom)
    config.CUPONS_PATH.write_text(json.dumps(cupons, ensure_ascii=False, indent=2), encoding="utf-8")


def cupons_emitidos(order_id: str | None = None) -> list[dict]:
    if not config.CUPONS_PATH.exists():
        return []
    cupons = json.loads(config.CUPONS_PATH.read_text(encoding="utf-8"))
    return [c for c in cupons if order_id is None or c["order_id"] == order_id]


def _reais(valor: float) -> str:
    return "R$ " + f"{valor:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def _pct(percentual: float) -> str:
    return f"{percentual:.1f}".rstrip("0").rstrip(".").replace(".", ",") + "%"


def _chave(tipo: str, order_id: str) -> str:
    """Idempotency-Key fixa por pedido, a mesma do workflow do Dify: cada pedido tem uma só aprovação e um só
    caso de suporte, seja qual for o agente que atendeu."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"grupo-02-{tipo}-{order_id}"))


def _codigo_cupom(order_id: str) -> str:
    """Código derivado do pedido, o mesmo do Dify: o mesmo pedido dá sempre o mesmo código."""
    return "QC-" + hashlib.sha1(f"grupo-02-{order_id}".encode()).hexdigest()[:8].upper()


def _emitir(pedido: dict, cliente: dict, motivo: str, percentual: float, valor: float, notificar: bool,
            approval_id: str | None = None) -> dict:
    validade_dias = 30
    cupom = {
        "codigo": _codigo_cupom(pedido["id"]),
        "order_id": pedido["id"],
        "customer_id": cliente["id"],
        "percentual": percentual,
        "motivo": motivo,
        "valido_ate": (date.today() + timedelta(days=validade_dias)).isoformat(),
        "criado_em": date.today().isoformat(),
        "valor_estimado": valor,
        "analista_notificado": notificar,
    }
    if approval_id:
        cupom["approval_id"] = approval_id
    _gravar_cupom(cupom)
    return cupom


def _auditar(customer_id: str | None, order_id: str, motivo: str, percentual: float, registro: str) -> str:
    """[Grupo 02] Grava o resultado do pedido de cupom em POST /interactions. Falha na auditoria não muda
    a decisão: o resultado volta para o LLM com auditoria = "não gravada"."""
    pedido_cliente = f"Cupom para o pedido {order_id}: {motivo} (percentual pedido: {_pct(float(percentual or 0))})"
    try:
        r = quantum_client.registrar_interacao(customer_id or "desconhecido", pedido_cliente, registro)
    except (httpx.HTTPError, quantum_client.NaoEncontrado):
        return "não gravada"
    return str(r.get("interaction_id") or r.get("id") or "gravada")


def criar_cupom(order_id: str, email: str, motivo: str, percentual: float) -> dict:
    """[Grupo 02] Aplica as regras (_decidir_cupom) e grava o resultado, com ou sem cupom, na auditoria."""
    contexto: dict = {}
    try:
        resultado = _decidir_cupom(order_id, email, motivo, percentual, contexto)
    except (RegraNegada, quantum_client.NaoEncontrado) as erro:
        _auditar(contexto.get("customer_id"), order_id, motivo, percentual, f"Nenhum cupom emitido: {erro}")
        raise
    registro = resultado["mensagem"]
    if resultado["status"] == "emitido_notificado":
        registro += " [faixa de 10% a 25%: revisão do analista]"
    resultado["auditoria"] = _auditar(contexto.get("customer_id"), order_id, motivo, percentual, registro)
    return resultado


def _decidir_cupom(order_id: str, email: str, motivo: str, percentual: float, contexto: dict) -> dict:
    # Tudo o que a regra pode precisar já vem carregado das APIs:
    pedido = quantum_client.consultar_pedido(order_id.strip().upper())
    cliente = _cliente_por_email(email)
    contexto["customer_id"] = cliente["id"]
    quantum_client.contexto_cliente(cliente["id"])  # returns_last_12_months, open_orders...
    devolucoes = quantum_client.devolucoes_do_cliente(cliente["id"])  # status "refunded" = já reembolsado
    anteriores = cupons_emitidos(pedido["id"])  # cupons que o agente já deu para este pedido

    # [Grupo 02] REGRAS do cupom de desconto (policy matrix do grupo, slide 15)
    try:
        envio = quantum_client.consultar_envio(pedido["id"])
    except quantum_client.NaoEncontrado:
        envio = None

    # 1. O pedido é do cliente que pediu o cupom.
    checar(pedido["customer_id"] == cliente["id"], "Este pedido não pertence ao e-mail informado.",
           regra="dono do pedido")
    # 2. Só há compensação para pedido já despachado e não cancelado.
    checar(pedido["status"] not in ("cancelled", "pending", "confirmed"),
           "Pedido cancelado ou ainda não despachado não recebe cupom de compensação.", regra="status do pedido")
    # 3. Motivo precisa ser um problema real na entrega.
    motivo_ok = any(m in motivo.lower() for m in ("atras", "demor", "avari", "quebr", "danific", "faltan", "extravi"))
    checar(motivo_ok, "Cupom de compensação só vale para atraso, avaria ou item faltando.", regra="motivo aceito")
    # 4. Um cupom por pedido.
    ja_emitido = f" ({anteriores[-1]['codigo']}, {_pct(anteriores[-1]['percentual'])})" if anteriores else ""
    checar(not anteriores, f"Este pedido já recebeu um cupom de compensação{ja_emitido}.", regra="um cupom por pedido")
    # 5. Pedido já reembolsado não recebe cupom.
    reembolsado = any(d["order_id"] == pedido["id"] and d.get("status") == "refunded" for d in devolucoes)
    checar(not reembolsado, "Este pedido já foi reembolsado.", regra="não reembolsado")
    # 6. Percentual válido.
    checar(0 <= float(percentual) <= 100, "Percentual inválido.", regra="percentual entre 0 e 100")

    # 7. Extravio (lost ou mais de 10 dias úteis) não vira cupom: abre caso de suporte, e um atendente segue
    #    com reenvio ou reembolso integral (quantum_damage.md 3.1 e 3.2).
    dias = _atraso(envio)
    extravio = bool(envio) and (envio.get("status") == "lost" or dias > LIMITE_EXTRAVIO)
    if extravio:
        porque = ("a transportadora registrou o envio como extraviado" if envio.get("status") == "lost"
                  else f"são {_dias_texto(dias)} depois da previsão de entrega, mais que o limite de 10")
        checar(True, "", regra=f"extravio: {porque}; sem cupom, caso de suporte")
        caso = quantum_client.criar_caso_suporte(
            cliente["id"],
            f"Extravio do pedido {pedido['id']}",
            f"Pedido {pedido['id']}: envio com status {envio.get('status')}, {dias} dias úteis depois da previsão "
            f"({envio.get('estimated_delivery')}). Política do grupo 02: extravio não gera cupom; seguir com "
            f"reenvio ou reembolso integral. Motivo informado: {motivo[:300]}",
            _chave("case", pedido["id"]),
        )
        return {
            "requer_aprovacao": False,
            "status": "caso_suporte",
            "caso_suporte": {"case_id": caso.get("case_id"), "protocolo": caso.get("protocol")},
            "mensagem": (f"O pedido foi tratado como extravio ({porque}), e extravio não gera cupom: o caminho é "
                         f"reenvio ou reembolso integral. O caso de suporte {caso.get('case_id')} (protocolo "
                         f"{caso.get('protocol')}) está aberto para um atendente seguir com o cliente."),
        }

    # 8. Percentual: o que o cliente pediu; sem pedido, a tabela por dias úteis de atraso.
    atraso_confirmado = dias >= 1 or (envio or {}).get("status") == "delayed"
    pedido_pct = float(percentual or 0)
    percentual_aprovado = pedido_pct if pedido_pct > 0 else (_percentual_tabela(dias) or (5.0 if atraso_confirmado else 0.0))
    total = float(pedido.get("total") or 0)
    valor = round(total * percentual_aprovado / 100, 2)

    # 9. Sem atraso no sistema e sem percentual pedido: não há o que compensar nem o que o analista aprovar
    #    (como no workflow do Dify). Explica a previsão e não abre aprovação.
    if not atraso_confirmado and percentual_aprovado == 0:
        if envio:
            explicacao = (f"O pedido {pedido['id']} está dentro do prazo (previsão de entrega "
                          f"{_data_br(envio.get('estimated_delivery'))}, situação: {_situacao(envio.get('status'))}). "
                          "Sem atraso, não há cupom de compensação.")
        else:
            explicacao = f"O pedido {pedido['id']} ainda não foi enviado, então não há atraso de entrega a compensar."
        checar(False, explicacao, regra="atraso registrado no envio")

    # 10. Acima de 25%, ou sem atraso no sistema com percentual pedido: NÃO emite. Abre aprovação humana
    #     (POST /approvals) e lê a decisão do analista (GET /approvals/{id}): aprovado emite, recusado não.
    if not atraso_confirmado or percentual_aprovado > LIMITE_NOTIFICA:
        motivo_humano = ("não há atraso registrado na entrega" if not atraso_confirmado
                         else f"o percentual de {_pct(percentual_aprovado)} passa do limite de 25%")
        checar(True, "", regra=f"aprovação humana: {motivo_humano}")
        aprovacao = quantum_client.criar_aprovacao(
            pedido["id"], valor,
            f"Cupom de {_pct(percentual_aprovado)} ({_reais(valor)}) para o pedido {pedido['id']}: {motivo_humano}",
            _chave("approval", pedido["id"]))
        approval_id = aprovacao.get("approval_id")
        # A mesma chave devolve o registro da primeira vez; a decisão atual vem do GET.
        situacao = quantum_client.consultar_aprovacao(approval_id) if approval_id else aprovacao
        checar(situacao.get("status") != "rejected",
               f"O analista recusou a solicitação {approval_id}. Nenhum cupom foi emitido.", regra="decisão do analista")
        if situacao.get("status") == "approved":
            checar(True, "", regra=f"analista aprovou {approval_id}")
            valor_ok = float(situacao.get("amount") or valor)
            pct_ok = round(valor_ok / total * 100, 1) if total else percentual_aprovado
            cupom = _emitir(pedido, cliente, motivo, pct_ok, valor_ok, notificar=False, approval_id=approval_id)
            return {
                "cupom": cupom,
                "requer_aprovacao": False,
                "status": "aprovado",
                "approval_id": approval_id,
                "mensagem": (f"O analista aprovou a solicitação {approval_id}. Cupom {cupom['codigo']} de "
                             f"{_pct(pct_ok)} ({_reais(valor_ok)}) emitido, válido até "
                             f"{_data_br(cupom['valido_ate'])}."),
            }
        return {
            "requer_aprovacao": True,
            "approval_id": approval_id,
            "status": "aguardando_aprovacao",
            "motivo": motivo_humano,
            "percentual_pedido": percentual_aprovado,
            "mensagem": (f"Nenhum cupom foi emitido: {motivo_humano}. A solicitação {approval_id} está com um "
                         "analista, que decide em até 10 minutos. Para saber a decisão, o cliente pode perguntar "
                         "de novo pelo pedido."),
        }

    # 11. Atraso confirmado: até 10% emite; de 10% a 25% emite e fica registrado para o analista revisar.
    checar(True, "", regra=f"atraso confirmado: {_dias_texto(dias)}, {_pct(percentual_aprovado)}")
    notificar = percentual_aprovado > LIMITE_EMITE  # 10% a 25%: emite e fica registrado para o analista revisar
    cupom = _emitir(pedido, cliente, motivo, percentual_aprovado, valor, notificar)
    mensagem = (f"Cupom {cupom['codigo']} de {_pct(percentual_aprovado)} ({_reais(valor)}) emitido pelo atraso de "
                f"{_dias_texto(dias)}, válido até {_data_br(cupom['valido_ate'])}.")
    if notificar:
        mensagem += " Por passar de 10%, um analista revisa a compensação depois."
    return {
        "cupom": cupom,
        "requer_aprovacao": False,
        "status": "emitido_notificado" if notificar else "emitido",
        "mensagem": mensagem,
    }


# ================================================================ definições para o LLM

FERRAMENTAS = [
    {
        "nome": "buscar_base_conhecimento",
        "descricao": (
            "Busca trechos das políticas da Quantum Commerce (devolução, troca, garantia, avaria, entrega, "
            "segurança e FAQ). Devolve doc, secao, titulo, texto e score de cada trecho. Use para qualquer "
            "pergunta sobre regras da loja. Cite doc e secao dos trechos usados."
        ),
        "parametros": {
            "type": "object",
            "properties": {"pergunta": {"type": "string", "description": "A dúvida do cliente, em português."}},
            "required": ["pergunta"],
        },
        "funcao": buscar_base_conhecimento,
    },
    {
        "nome": "consultar_politicas",
        "descricao": (
            "Lista as políticas oficiais resumidas de uma categoria (cancellation, fraud, price_match, refund, "
            "returns, shipping, warranty)."
        ),
        "parametros": {
            "type": "object",
            "properties": {
                "categoria": {
                    "type": "string",
                    "enum": ["cancellation", "fraud", "price_match", "refund", "returns", "shipping", "warranty"],
                }
            },
            "required": ["categoria"],
        },
        "funcao": consultar_politicas,
    },
    {
        "nome": "consultar_cliente",
        "descricao": "Dados cadastrais e resumo de relacionamento de um cliente, a partir do e-mail.",
        "parametros": {
            "type": "object",
            "properties": {"email": {"type": "string", "description": "E-mail do cliente."}},
            "required": ["email"],
        },
        "funcao": consultar_cliente,
    },
    {
        "nome": "consultar_pedido",
        "descricao": (
            "Consulta um pedido pelo número (ex.: ORD-2026-10005): status, itens, valores, rastreio do envio e "
            "devoluções abertas. Informe o e-mail do comprador quando o cliente tiver dito."
        ),
        "parametros": {
            "type": "object",
            "properties": {
                "order_id": {"type": "string", "description": "Número do pedido, formato ORD-AAAA-NNNNN."},
                "email": {"type": "string", "description": "E-mail do comprador, se o cliente informou."},
            },
            "required": ["order_id"],
        },
        "funcao": consultar_pedido,
    },
    {
        "nome": "consultar_reembolso",
        "descricao": "Consulta o status de um reembolso pelo identificador.",
        "parametros": {
            "type": "object",
            "properties": {"refund_id": {"type": "string"}},
            "required": ["refund_id"],
        },
        "funcao": consultar_reembolso,
    },
    {
        "nome": "criar_cupom",
        "descricao": (
            "Emite um cupom de desconto para um pedido, como compensação a um problema relatado pelo cliente. "
            "As regras de elegibilidade são aplicadas pela própria ferramenta: se ela recusar, explique o motivo "
            "ao cliente e não tente de novo com outros valores. Acima de 25%, ou sem atraso com percentual pedido, abre "
            "aprovação humana; sem atraso e sem percentual, não há cupom; "
            "chamada de novo para o mesmo pedido, lê a decisão do analista. Extravio abre caso de suporte."
        ),
        "parametros": {
            "type": "object",
            "properties": {
                "order_id": {"type": "string", "description": "Número do pedido, formato ORD-AAAA-NNNNN."},
                "email": {"type": "string", "description": "E-mail do comprador."},
                "motivo": {"type": "string", "description": (
                    "O problema relatado (atraso na entrega, avaria ou item faltando), em poucas palavras. "
                    "Se o cliente só pergunta pela decisão de um pedido de cupom e não diz o problema, use "
                    "\"atraso na entrega\": a ferramenta confere o atraso no sistema e não confia no motivo.")},
                "percentual": {"type": "number", "description": "Percentual de desconto pedido (0 a 100)."},
            },
            "required": ["order_id", "email", "motivo", "percentual"],
        },
        "funcao": criar_cupom,
    },
]

_POR_NOME = {f["nome"]: f for f in FERRAMENTAS}

# Ferramentas cujas regras o grupo precisa escrever antes de o chat atender.
REGRAS_OBRIGATORIAS = ("buscar_base_conhecimento", "consultar_cliente", "consultar_pedido", "criar_cupom")


def executar(nome: str, argumentos: dict) -> dict:
    """Executa a ferramenta pedida pelo LLM. Erros viram {"erro": ...} para o LLM explicar ao cliente."""
    if nome not in _POR_NOME:
        return {"erro": f"Ferramenta desconhecida: {nome}"}
    return _executar(nome, argumentos)


def executar_registrando(nome: str, argumentos: dict) -> tuple[dict, list[dict]]:
    """Como executar(), e devolve também os endpoints da API consultados: [{"metodo", "rota", "status"}]."""
    with quantum_client.registrar() as endpoints:
        resultado = executar(nome, argumentos)
    return resultado, endpoints


def _executar(nome: str, argumentos: dict) -> dict:
    try:
        return _POR_NOME[nome]["funcao"](**argumentos)
    except RegraNegada as erro:
        return {"erro": f"Recusado pela regra da loja: {erro}"}
    except quantum_client.NaoEncontrado as erro:
        return {"erro": f"Não encontrado na Quantum Commerce: {erro}"}
    except httpx.HTTPError as erro:
        return {"erro": f"A API da Quantum Commerce não respondeu: {type(erro).__name__}"}
    except NotImplementedError as erro:
        return {"erro": f"Ferramenta ainda não disponível: {erro}"}
    except TypeError as erro:
        return {"erro": f"Argumentos inválidos para {nome}: {erro}"}


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] not in _POR_NOME:
        print(__doc__.split("Teste no terminal (sem LLM):")[1])
        sys.exit(2)
    print(json.dumps(executar(sys.argv[1], json.loads(sys.argv[2])), ensure_ascii=False, indent=2))
