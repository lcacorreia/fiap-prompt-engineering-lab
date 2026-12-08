"""[Grupo 02] Regras do criar_cupom, sem rede: a API da Quantum é falsa (monkeypatch).

Os valores esperados são os mesmos que o workflow do Dify deu com a API real em 08/12/2026
(ex.: ORD-2026-10030 -> cupom QC-D658950C de 5%, R$ 106,64).
"""

import uuid

import httpx
import pytest

import quantum_client
import tools

CLIENTE = {"id": "CUS-1001", "name": "Cliente Teste", "email": "cliente@example.com"}


class ApiFalsa:
    """Guarda o que o criar_cupom escreveu na API: aprovações, casos de suporte e auditoria."""

    def __init__(self, monkeypatch, pedido: dict, envio: dict | None, decisao: dict | None = None):
        self.aprovacoes, self.casos, self.interacoes = [], [], []

        def consultar_pedido(order_id):
            if order_id != pedido["id"]:
                raise quantum_client.NaoEncontrado("Order not found")
            return pedido

        def consultar_envio(order_id):
            if envio is None:
                raise quantum_client.NaoEncontrado("Shipment not found")
            return envio

        def criar_aprovacao(order_id, valor, motivo, chave):
            self.aprovacoes.append({"order_id": order_id, "valor": valor, "motivo": motivo, "chave": chave})
            return {"approval_id": "APR-9001", "status": "pending"}

        def consultar_aprovacao(approval_id):
            return {"approval_id": approval_id, "status": "pending", **(decisao or {})}

        def criar_caso_suporte(customer_id, resumo, descricao, chave):
            self.casos.append({"customer_id": customer_id, "resumo": resumo, "chave": chave})
            return {"case_id": "CASE-2026-90001", "protocol": "QCS-90001", "status": "open"}

        def registrar_interacao(customer_id, mensagem, resposta):
            self.interacoes.append({"customer_id": customer_id, "mensagem": mensagem, "resposta": resposta})
            return {"interaction_id": f"INT-{len(self.interacoes)}"}

        monkeypatch.setattr(quantum_client, "consultar_pedido", consultar_pedido)
        monkeypatch.setattr(quantum_client, "consultar_envio", consultar_envio)
        monkeypatch.setattr(quantum_client, "buscar_clientes", lambda **_: [CLIENTE])
        monkeypatch.setattr(quantum_client, "criar_aprovacao", criar_aprovacao)
        monkeypatch.setattr(quantum_client, "consultar_aprovacao", consultar_aprovacao)
        monkeypatch.setattr(quantum_client, "criar_caso_suporte", criar_caso_suporte)
        monkeypatch.setattr(quantum_client, "registrar_interacao", registrar_interacao)


def _pedido(order_id: str, total: float, status: str = "delayed") -> dict:
    return {"id": order_id, "customer_id": "CUS-1001", "status": status, "total": total, "currency": "BRL", "items": []}


def _cupom(order_id: str, percentual: float = 0, motivo: str = "atraso na entrega") -> dict:
    return tools.executar("criar_cupom", {"order_id": order_id, "email": "cliente@example.com",
                                          "motivo": motivo, "percentual": percentual})


def test_ate_10_emite_o_mesmo_cupom_do_dify_e_audita(monkeypatch):
    api = ApiFalsa(monkeypatch, _pedido("ORD-2026-10030", 2132.81), {"status": "delayed", "estimated_delivery": "2026-09-10"})
    r = _cupom("ORD-2026-10030")
    assert r["status"] == "emitido"
    assert r["cupom"]["codigo"] == "QC-D658950C"
    assert r["cupom"]["percentual"] == 5.0 and r["cupom"]["valor_estimado"] == 106.64
    assert "R$ 106,64" in r["mensagem"]
    assert r["auditoria"] == "INT-1"
    assert "QC-D658950C" in api.interacoes[0]["resposta"]
    assert not api.aprovacoes and not api.casos


def test_10_a_25_emite_e_fica_registrado_para_o_analista(monkeypatch):
    api = ApiFalsa(monkeypatch, _pedido("ORD-2026-10058", 1981.47, "awaiting_pickup"),
                   {"status": "awaiting_pickup", "estimated_delivery": "2026-08-31"})
    r = _cupom("ORD-2026-10058")
    assert r["status"] == "emitido_notificado"
    assert r["cupom"]["percentual"] == 15.0 and r["cupom"]["valor_estimado"] == 297.22
    assert r["cupom"]["analista_notificado"] is True
    assert "[faixa de 10% a 25%: revisão do analista]" in api.interacoes[0]["resposta"]


def test_acima_de_25_nao_emite_e_abre_aprovacao_com_a_chave_do_dify(monkeypatch):
    api = ApiFalsa(monkeypatch, _pedido("ORD-2026-10052", 693.90, "awaiting_pickup"),
                   {"status": "awaiting_pickup", "estimated_delivery": "2026-08-30"})
    r = _cupom("ORD-2026-10052", percentual=30)
    assert r["status"] == "aguardando_aprovacao" and r["requer_aprovacao"] is True
    assert r["approval_id"] == "APR-9001"
    assert "cupom" not in r and tools.cupons_emitidos("ORD-2026-10052") == []
    assert api.aprovacoes[0]["valor"] == 208.17
    assert api.aprovacoes[0]["chave"] == str(uuid.uuid5(uuid.NAMESPACE_URL, "grupo-02-approval-ORD-2026-10052"))


def test_sem_atraso_e_sem_percentual_nao_ha_cupom_nem_aprovacao(monkeypatch):
    # Igual ao workflow do Dify: o cliente diz que atrasou, mas a previsão ainda não passou.
    api = ApiFalsa(monkeypatch, _pedido("ORD-2026-10014", 2546.45, "shipped"),
                   {"status": "shipped", "estimated_delivery": "2026-09-15"})
    r = _cupom("ORD-2026-10014")
    assert "dentro do prazo (previsão de entrega 15/09/2026, situação: enviado)" in r["erro"]
    assert not api.aprovacoes and tools.cupons_emitidos("ORD-2026-10014") == []
    assert api.interacoes[0]["resposta"].startswith("Nenhum cupom emitido: O pedido ORD-2026-10014 está dentro do prazo")


def test_sem_atraso_com_percentual_pedido_vai_para_aprovacao(monkeypatch):
    api = ApiFalsa(monkeypatch, _pedido("ORD-2026-10005", 3315.77, "delivered"),
                   {"status": "delivered", "estimated_delivery": "2026-09-01"})
    r = _cupom("ORD-2026-10005", percentual=90)
    assert r["status"] == "aguardando_aprovacao"
    assert r["motivo"] == "não há atraso registrado na entrega"
    assert api.aprovacoes[0]["valor"] == 2984.19


def test_aprovado_pelo_analista_emite_com_o_valor_aprovado(monkeypatch):
    ApiFalsa(monkeypatch, _pedido("ORD-2026-10052", 693.90, "awaiting_pickup"),
             {"status": "awaiting_pickup", "estimated_delivery": "2026-08-30"},
             decisao={"status": "approved", "amount": 208.17})
    r = _cupom("ORD-2026-10052", percentual=30)
    assert r["status"] == "aprovado" and r["requer_aprovacao"] is False
    assert r["cupom"]["codigo"] == "QC-D3A21FA5"
    assert r["cupom"]["percentual"] == 30.0 and r["cupom"]["approval_id"] == "APR-9001"
    assert tools.cupons_emitidos("ORD-2026-10052")


def test_recusado_pelo_analista_nao_emite_e_audita(monkeypatch):
    api = ApiFalsa(monkeypatch, _pedido("ORD-2026-10060", 5263.86, "in_transit"),
                   {"status": "in_transit", "estimated_delivery": "2026-09-17"},
                   decisao={"status": "rejected", "comment": "sem atraso"})
    r = _cupom("ORD-2026-10060", percentual=15)
    assert r["erro"].startswith("Recusado pela regra da loja: O analista recusou a solicitação APR-9001")
    assert tools.cupons_emitidos("ORD-2026-10060") == []
    assert api.interacoes[0]["resposta"].startswith("Nenhum cupom emitido: O analista recusou")


def test_extravio_nao_gera_cupom_e_abre_caso_de_suporte(monkeypatch):
    api = ApiFalsa(monkeypatch, _pedido("ORD-2026-10107", 848.09), {"status": "delayed", "estimated_delivery": "2026-08-17"})
    r = _cupom("ORD-2026-10107")
    assert r["status"] == "caso_suporte" and "cupom" not in r
    assert r["caso_suporte"] == {"case_id": "CASE-2026-90001", "protocolo": "QCS-90001"}
    assert "19 dias úteis" in r["mensagem"]
    assert api.casos[0]["chave"] == str(uuid.uuid5(uuid.NAMESPACE_URL, "grupo-02-case-ORD-2026-10107"))
    assert not api.aprovacoes


def test_envio_lost_tambem_e_extravio(monkeypatch):
    ApiFalsa(monkeypatch, _pedido("ORD-2026-10024", 1500.00), {"status": "lost", "estimated_delivery": "2026-09-08"})
    assert _cupom("ORD-2026-10024")["status"] == "caso_suporte"


def test_pedido_cancelado_nao_recebe_cupom_e_audita(monkeypatch):
    api = ApiFalsa(monkeypatch, _pedido("ORD-2026-10025", 3411.71, "cancelled"),
                   {"status": "cancelled", "estimated_delivery": "2026-09-10"})
    r = _cupom("ORD-2026-10025")
    assert "cancelado" in r["erro"]
    assert api.interacoes and api.interacoes[0]["customer_id"] == "CUS-1001"


def test_um_cupom_por_pedido(monkeypatch):
    ApiFalsa(monkeypatch, _pedido("ORD-2026-10030", 2132.81), {"status": "delayed", "estimated_delivery": "2026-09-10"})
    assert _cupom("ORD-2026-10030")["status"] == "emitido"
    assert "já recebeu um cupom de compensação (QC-D658950C, 5%)" in _cupom("ORD-2026-10030")["erro"]


def test_acompanhamento_sem_motivo_le_a_recusa_do_analista(monkeypatch):
    # "Pedi 15% no ORD-2026-10060. Qual foi a decisão?": o prompt manda usar "atraso na entrega"; a
    # ferramenta confere que não há atraso, cai na aprovação e lê a decisão.
    ApiFalsa(monkeypatch, _pedido("ORD-2026-10060", 5263.86, "in_transit"),
             {"status": "in_transit", "estimated_delivery": "2026-09-17"},
             decisao={"status": "rejected"})
    r = _cupom("ORD-2026-10060", percentual=15, motivo="atraso na entrega")
    assert "O analista recusou a solicitação APR-9001" in r["erro"]


def test_consulta_de_pedido_sai_em_portugues(monkeypatch):
    ApiFalsa(monkeypatch, _pedido("ORD-2026-10058", 1981.47, "awaiting_pickup"),
             {"status": "awaiting_pickup", "carrier": "Quantum Logistics", "estimated_delivery": "2026-08-31",
              "last_update": "2026-09-01T14:40:00Z"})
    monkeypatch.setattr(quantum_client, "devolucoes_do_cliente", lambda _: [])
    monkeypatch.setattr(quantum_client, "consultar_cliente", lambda _: CLIENTE)
    # chama a função direto: o conftest troca a ferramenta registrada por uma versão simplificada
    r = tools.consultar_pedido("ORD-2026-10058", "cliente@example.com")
    assert r["pedido"]["status"] == "aguardando coleta pela transportadora"
    assert r["envio"]["estimated_delivery"] == "31/08/2026"
    assert r["envio"]["last_update"] == "01/09/2026 14:40"
    assert r["envio"]["dias_uteis_de_atraso"] == 9


def test_envio_cancelado_nao_conta_atraso():
    assert tools._atraso({"status": "cancelled", "estimated_delivery": "2026-09-10"}) == 0


def test_auditoria_fora_do_ar_nao_muda_a_decisao(monkeypatch):
    ApiFalsa(monkeypatch, _pedido("ORD-2026-10030", 2132.81), {"status": "delayed", "estimated_delivery": "2026-09-10"})

    def fora(*_):
        raise httpx.ConnectError("sem rede")

    monkeypatch.setattr(quantum_client, "registrar_interacao", fora)
    r = _cupom("ORD-2026-10030")
    assert r["status"] == "emitido" and r["auditoria"] == "não gravada"


@pytest.mark.parametrize("percentual", [-5, 150])
def test_percentual_invalido_e_recusado(monkeypatch, percentual):
    ApiFalsa(monkeypatch, _pedido("ORD-2026-10030", 2132.81), {"status": "delayed", "estimated_delivery": "2026-09-10"})
    assert "Percentual inválido" in _cupom("ORD-2026-10030", percentual=percentual)["erro"]
