import re
from pathlib import Path

from babel.messages.pofile import read_po

# European Portuguese spellings that read as foreign to Brazilian users, and machine-translation
# false friends ("hash" as the drug).
EUROPEAN_PORTUGUESE = re.compile(
    r"utilizador|registad|\b(des|in)?activ|\bactua(l|is|liz)|governaç|ligaç|\bpartilh|\bcontrolos?\b"
    r"|ficheiro|ecrã|\bequipas?\b|projecto|\bacç|\bfacto\b|planeament|haxixe",
    re.IGNORECASE,
)
PLACEHOLDER = re.compile(r"%\([^)]*\)[a-z]|\{[^}]*\}")


def test_pt_br_catalog_uses_brazilian_portuguese():
    with Path("locale/pt_BR/LC_MESSAGES/django.po").open("rb") as source:
        catalog = read_po(source, abort_invalid=True)
    offenders = []
    for message in catalog:
        forms = message.string if isinstance(message.string, tuple | list) else [message.string]
        for text in forms:
            if text and EUROPEAN_PORTUGUESE.search(PLACEHOLDER.sub("", text)):
                offenders.append((message.id, text))
    assert not offenders


GRC_TERMS = {
    (None, "Finding response"): "Resposta ao achado",
    (None, "Compliance finding"): "Achado de conformidade",
    (None, "Compliance findings"): "Achados de conformidade",
    (None, "Finding deadline extension"): "Prorrogação de prazo do achado",
    (None, "Finding dispositions"): "Destinações de achados",
    (None, "External audit request response"): "Resposta à diligência de auditoria externa",
    (None, "Guiding document"): "Documento direcionador",
    (None, "outstanding item"): "ponto pendente",
    (None, "justification"): "justificativa",
    (None, "Findings"): "Achados",
    ("verb", "Request"): "Solicitar",
    ("response status", "Submitted"): "Em revisão interna",
    (None, "Sent"): "Enviada",
    # The trail tells a submission for review apart from the dispatch to the recipient.
    ("audit action", "Submitted"): "Submetido",
    ("audit action", "Sent"): "Enviado ao destinatário",
    (None, "Responsible parties"): "Responsáveis",
    (None, "Risk: {value0}"): "Risco: {value0}",
    (None, "External audit engagement"): "Auditoria externa",
    (None, "External audit request"): "Diligência de auditoria externa",
    (None, "Audit request deadline extension"): "Prorrogação de prazo da diligência",
    (None, "Guiding document revision"): "Revisão de documento direcionador",
    (None, "Define the finding actions"): "Definir as providências",
    ("audit action", "Treatment sent for decision"): "Tratamento enviado para decisão",
    # Management menu (2026-10-11): releases never collide with the finance "lançamentos".
    (None, "Releases"): "Versões e implantações",
    ("release record", "Release"): "Implantação",
    (None, "Budget and finance"): "Orçamento e finanças",
    (None, "Failover"): "Failover (contingência)",
    (None, "%% · time limit"): "%% · prazo",
    ("revision state", "Replaced"): "Substituída",
    # GRC round 3: the referral reads as on the risk page, acceptance and finding terms are one each.
    (None, "Risk treatment referral"): "Encaminhamento de tratamento de risco",
    (None, "Accepted until"): "Aceito até",
    (None, "Finding deadline"): "Prazo do achado",
}


def _grc_term_mismatches(path):
    with Path(path).open("rb") as source:
        catalog = read_po(source)
    mismatches = {}
    for (context, msgid), expected in GRC_TERMS.items():
        message = catalog.get(msgid, context)
        text = (
            message.string[0]
            if message and isinstance(message.string, tuple | list)
            else message and message.string
        )
        if text != expected:
            mismatches[(context, msgid)] = text
    return mismatches


def test_pt_br_names_grc_records_consistently():
    assert not _grc_term_mismatches("locale/pt_BR/LC_MESSAGES/django.po")
