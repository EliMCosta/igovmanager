"""Regenerate the illustrated tutorial with GOVTIC_COMPLIANCE_TUTORIAL=1."""

import base64
import json
import os
import subprocess
from datetime import timedelta
from html import escape

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from compliance.models import ComplianceProgram, ComplianceReport, ConformityResult, ControlTest, SCFControl
from compliance.services.programs import activate_baseline
from compliance.services.reports import generate_report
from core.models import AccessRole, Capability, Role, RoleAssignment
from tests.support.compliance import catalog_factory as catalog_factory
from tests.support.compliance import configured_baseline as configured_baseline
from tests.support.paths import REPO_ROOT
from tests.support.planning_helpers import plan_execution as plan_execution
from tests.support.risk_governance import create_risk as create_risk


@pytest.mark.browser
@pytest.mark.django_db(transaction=True, serialized_rollback=True)
def test_regenerate_compliance_tutorial(request, tmp_path, settings):
    live_server = request.getfixturevalue("live_server")
    factory = request.getfixturevalue("user_factory")
    catalog = request.getfixturevalue("catalog_factory")
    unit = request.getfixturevalue("unit")
    settings.MEDIA_ROOT = tmp_path / "media"
    settings.SESSION_COOKIE_SECURE = False
    settings.CSRF_COOKIE_SECURE = False
    settings.SECURE_SSL_REDIRECT = False
    roles = {
        "bruno": (Role.GOVERNANCE_MANAGER, "bruno.governanca"),
        "diego": (Role.SERVICE_ARCHITECT, "diego.arquiteto"),
        "carla": (Role.COMPLIANCE_MANAGER, "carla.conformidade"),
        "hugo": (Role.AUDITOR, "hugo.auditor"),
    }
    users = {key: factory(role=role, unit=unit, username=name) for key, (role, name) in roles.items()}
    RoleAssignment.objects.create(user=users["diego"], role=Role.GOVERNANCE_MANAGER, unit=unit)
    risk_reader = AccessRole.objects.create(code="TUTORIAL_RISK_READER", name="Read risks for audit triage")
    risk_reader.capabilities.add(Capability.objects.get(code="governance.strategy.read"))
    RoleAssignment.objects.create(user=users["carla"], role=risk_reader, unit=unit)
    sessions = {}
    for key, user in users.items():
        client = Client()
        client.force_login(user)
        sessions[key] = client.cookies["sessionid"].value
    release, sample_control, _ = catalog(version="tutorial")
    control = SCFControl.objects.create(
        release=release,
        domain=sample_control.domain,
        code="DEMO-ACESSO",
        title="Revisão de acessos (controle didático)",
        description="Revisar autorizações e remover permissões indevidas.",
        question="Os acessos estão autorizados?",
        cadence=sample_control.cadence,
        weight=5,
        maturity_criteria=sample_control.maturity_criteria,
        content_hash="d" * 64,
    )
    program = ComplianceProgram.objects.create(
        code="DEMO-TIC", name="Conformidade de TIC — tutorial", unit=unit
    )
    baseline, item = configured_baseline(program, release, control, users["diego"])
    plan_execution(baseline=baseline)
    activate_baseline(baseline, users["bruno"])
    procedure = ControlTest.objects.create(
        program_control=item,
        name="Verificar acessos autorizados",
        objective="Confirmar a autorização de cada conta da amostra",
        procedure="Conferir dez contas com a relação de autorizações vigentes",
        expected_result="Dez contas autorizadas, sem permissões excedentes",
    )
    from tests.support.procedure_helpers import approve_test

    approve_test(procedure)
    risk = create_risk(
        unit,
        users["bruno"],
        code="DEMO-RISCO-01",
        title="Unauthorized access to systems and data",
        description="Permissões excedentes permitem acesso indevido.",
        treatment_plan="Revisar permissões e acompanhar a exposição residual.",
    )
    root = REPO_ROOT
    output = tmp_path / "tutorial"
    output.mkdir()
    setup = {
        "baseURL": live_server.url,
        "sessions": sessions,
        "diego": str(users["diego"].pk),
        "carla": str(users["carla"].pk),
        "today": timezone.localdate().isoformat(),
        "due": (timezone.localdate() + timedelta(days=10)).isoformat(),
        "risk": str(risk.pk),
        "campaignCreate": reverse("compliance:campaign-create", args=[program.pk]) + f"?control={item.pk}",
        "auditCreate": reverse("compliance:external-audit-engagement-create", args=[program.pk]),
        "reports": reverse("compliance:report-list"),
    }
    (tmp_path / "setup.json").write_text(json.dumps(setup))

    def record(phase):
        result = subprocess.run(
            [
                "podman",
                "run",
                "--rm",
                "--security-opt",
                "label=disable",
                "--network",
                "host",
                "-v",
                f"{root}:/app:ro",
                "-v",
                f"{tmp_path}:/fixtures:ro",
                "-v",
                f"{output}:/screenshots",
                "-w",
                "/app",
                "-e",
                "NODE_PATH=/work/node_modules",
                os.environ.get("GOVTIC_PLAYWRIGHT_IMAGE", "localhost/govtic-playwright:1.62.1"),
                "node",
                "tests/acceptance/compliance-tutorial.browser.cjs",
                phase,
            ],
            capture_output=True,
            text=True,
            timeout=240,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        print(result.stdout)

    record("internal")
    assert ComplianceReport.objects.count() == 2
    for report in ComplianceReport.objects.all():
        report = generate_report(report)
        assert report.snapshot["results"][0]["result"] == ConformityResult.CONFORMS
        (output / f"resultado-conformidade.{report.format.lower()}").write_bytes(report.file.read())
    record("external")
    render_tutorial(output, setup["today"])
    record("document")
    # Publish only after every browser step and both exports have succeeded.
    destination = root / "artifacts" / "tests" / "tutorial-conformidade"
    destination.mkdir(parents=True, exist_ok=True)
    for file in output.iterdir():
        if file.suffix in {".html", ".png", ".csv", ".pdf"}:
            (destination / file.name).write_bytes(file.read_bytes())
    for file in destination.glob("[0-9][0-9].png"):
        if not (output / file.name).exists():
            file.unlink()


def render_tutorial(output, date):
    steps = json.loads((output / "steps.json").read_text())
    assert len(steps) == 23

    def data_uri(path, mime):
        return f"data:{mime};base64," + base64.b64encode(path.read_bytes()).decode()

    body = []
    for index, step in enumerate(steps, 1):
        if index in {1, 11}:
            title = (
                "Avaliação, correção e reavaliação" if index == 1 else "Auditoria externa — quando aplicável"
            )
            body.append(f'<h2 id="{"interno" if index == 1 else "externo"}">{title}</h2>')
        src = data_uri(output / step["image"], "image/png")
        body.append(f'''<article id="passo-{index}" class="step">
<div class="step-head"><span class="number">{index:02}</span><div><span class="persona">{escape(step["persona"])}</span><h3>{escape(step["title"])}</h3></div>
<label><input type="checkbox" data-step="{index}"> Conferido</label></div>
<p>{escape(step["text"])}</p><details><summary>Ver captura da aplicação</summary>
<figure><img loading="lazy" src="{src}" alt="{escape(step["title"])}"><figcaption>Captura real · {escape(step["persona"])} · {date}</figcaption></figure></details></article>''')
    downloads = " ".join(
        f'<a class="button" download="resultado-conformidade.{ext}" href="{data_uri(output / f"resultado-conformidade.{ext}", mime)}">Baixar {ext.upper()}</a>'
        for ext, mime in [("csv", "text/csv"), ("pdf", "application/pdf")]
    )
    html = """<!doctype html><html lang="pt-BR"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>GovTIC — tutorial de conformidade simplificado</title><style>
:root{font-family:system-ui,sans-serif;color:#182c3f;background:#f1f5f8;line-height:1.65}*{box-sizing:border-box}body{margin:0}header{background:#123c50;color:white;padding:48px max(24px,calc((100% - 1120px)/2))}h1{font-size:clamp(28px,4vw,44px);line-height:1.2}h2{margin-top:40px}h3{margin:0;font-size:21px}main,nav{max-width:1120px;margin:auto;padding:24px}nav{display:flex;gap:20px;flex-wrap:wrap}a{color:#075d78}header p{max-width:850px}.notice,.step{background:white;border:1px solid #d5e1e7;border-radius:12px;padding:24px;margin-bottom:22px}.notice{border-left:5px solid #087f8c}.step-head{display:flex;gap:16px;align-items:center}.step-head label{margin-left:auto;white-space:nowrap;font-size:14px}.number{background:#e4f3f4;color:#096579;font-size:25px;font-weight:700;padding:8px 14px;border-radius:10px}.persona{font-size:13px;font-weight:700;color:#4a6875}figure{margin:16px 0 0}img{width:100%;height:auto;border:1px solid #c8d5db}figcaption{font-size:13px;color:#526875}summary{cursor:pointer;color:#075d78;font-weight:600}table{width:100%;border-collapse:collapse}th,td{text-align:left;padding:12px;border-bottom:1px solid #d5e1e7;vertical-align:top}.ui-table{overflow:auto}.button,button{display:inline-block;border:0;background:#075d78;color:white;padding:10px 18px;border-radius:6px;cursor:pointer;font:inherit;text-decoration:none;margin:6px 6px 6px 0}footer{padding:24px;text-align:center;color:#526875}.flow{display:flex;flex-wrap:wrap;gap:10px;list-style:none;padding:0}.flow li{background:#e4f3f4;padding:10px 16px;border-radius:6px}.flow li+li:before{content:'→ ';color:#087f8c}@media(max-width:600px){main,nav{padding:16px}.step,.notice{padding:16px}.step-head{flex-wrap:wrap}.step-head label{margin-left:0}th,td{padding:8px}}@media print{header{background:white;color:#182c3f;padding:0}nav,button,.step-head label{display:none}body{background:white}.step{break-inside:avoid}main{padding:0}details{display:block}h2{break-before:page}}
</style></head><body><header><p>GOVTIC · GUIA ILUSTRADO</p><h1>Gestão de conformidade, com menos idas e voltas</h1>
<p>10 etapas para avaliar, corrigir, reavaliar e consultar resultados. A auditoria externa tem um roteiro próprio de 13 etapas, usado quando houver demanda externa.</p>
<p>Atualizado em DATE · 23 capturas novas · mesmas responsabilidades e revisão independente</p></header>
<nav aria-label="Conteúdo"><a href="#preparacao">Preparação e papéis</a><a href="#interno">Fluxo principal</a><a href="#externo">Auditoria externa</a><a href="#exceptions">Situações opcionais</a><a href="#arquivos">Relatórios</a></nav><main>
<section id="preparacao" class="notice"><h2 style="margin-top:0">Antes de começar</h2><p>Use um programa com baseline ativa, planejamento de execução e responsáveis definidos. Cadastre os testes aplicáveis antes da campanha. Este guia começa com esses pré-requisitos preparados.</p>
<p>As capturas foram refeitas em uma aplicação real com banco isolado de demonstração. O programa DEMO-TIC, o controle didático DEMO-ACESSO e o risco DEMO-RISCO-01 são fictícios. Os perfis reproduzem as funções do tutorial anterior. Entre no seu ambiente com a conta correspondente; os registros temporários das capturas não são links para produção nem para a stack de aceite.</p>
<p>Todas as imagens e os relatórios estão incorporados neste HTML, para consulta offline. Abra “Ver captura da aplicação” em cada etapa. As marcações “Conferido” são pessoais, salvas apenas neste navegador.</p></section>
<div class="ui-table"><table><thead><tr><th>Perfil ilustrado</th><th>Responsabilidade mantida</th></tr></thead><tbody>
<tr><td>bruno.governanca</td><td>Organizar campanhas e reavaliações; acompanhar o registro e o tratamento de riscos.</td></tr>
<tr><td>diego.arquiteto</td><td>Executar testes e preparar evidências e respostas. Neste exemplo, também é Dono do controle e executor das providências. Atribuir uma providência a outra pessoa não transfere a responsabilidade do Dono.</td></tr>
<tr><td>carla.conformidade</td><td>Revisar de forma independente, encaminhar correções e coordenar diligências, prazos e registros de envio externo.</td></tr>
<tr><td>hugo.auditor</td><td>Consultar registros e evidências em modo de leitura, sem executar ou aprovar ações de gestão.</td></tr></tbody></table></div>
<ol class="flow" aria-label="Fluxo principal"><li>Planejar</li><li>Avaliar e evidenciar</li><li>Revisar e encaminhar</li><li>Corrigir</li><li>Reavaliar</li><li>Exportar e consultar</li></ol>
<section class="notice"><strong>O que ficou mais simples</strong><p>O roteiro anterior tinha 45 etapas e incluía devoluções e prorrogações no percurso normal. Este tem 23 etapas ilustradas, com essas situações separadas abaixo. A contagem organiza o aprendizado; não representa uma medição de cliques ou de tempo economizado.</p><p>As operações combinadas são reais: salvar a avaliação com evidência e submeter; aprovar com encaminhamento da primeira providência; anexar comprovação e concluir; abrir reavaliação com o controle selecionado; solicitar PDF e CSV juntos. As decisões de revisão continuam humanas e independentes.</p></section>
BODY
<section id="exceptions" class="notice"><h2 style="margin-top:0">Situações opcionais — use somente quando necessário</h2>
<p><strong>Interromper a avaliação:</strong> use “Salvar rascunho” para continuar depois. Se faltarem requisitos para submissão, complete as pendências exibidas. Um arquivo inválido precisa ser corrigido antes de salvar.</p>
<p><strong>Teste ainda não vinculado:</strong> no detalhe da avaliação, adicione um teste existente ou cadastre-o com perfil autorizado e depois o vincule. Todos os testes executados precisam de Passar ou Falhar.</p>
<p><strong>Risco inexistente:</strong> salve o rascunho e solicite o cadastro ao gestor de riscos. Quem tiver permissão pode usar “Cadastrar novo risco”. Volte à avaliação e selecione o registro: escrever o nome na justificativa não cria o vínculo.</p>
<p><strong>Devolução:</strong> Carla informa o motivo e devolve apenas se houver problema. Diego complementa a avaliação ou prepara uma nova versão da resposta e submete novamente. Não faça uma devolução apenas para completar o roteiro.</p>
<p><strong>Prazo insuficiente:</strong> no achado ou na diligência, use “Solicitar prorrogação”, indique novo prazo e justificativa. A decisão cabe à segunda linha, por pessoa diferente de quem solicitou. O prazo vigente só muda após aprovação. Decida uma prorrogação pendente da diligência antes de registrar o envio externo.</p>
<p><strong>Correção planejada depois:</strong> os campos de encaminhamento na revisão são opcionais e dependem da permissão de coordenação. É possível aprovar a avaliação e depois usar “Responsável e prazos” e “Adicionar providência” no achado. Outras providências continuam disponíveis; os prazos devem respeitar o limite vigente do achado.</p>
<p><strong>Trabalho em andamento:</strong> “Iniciar providência” permite acompanhar a execução, mas é opcional. Ao terminar, anexe a comprovação e conclua. A conclusão exige evidência e texto de conclusão.</p>
<p><strong>Exportação com falha:</strong> a lista atualiza automaticamente enquanto houver geração pendente. Consulte a situação e o erro apresentados; solicite novamente após resolver a causa.</p></section>
<section class="notice"><h2 style="margin-top:0">Como interpretar o resultado</h2><p>Aprovar uma avaliação confirma a análise registrada: uma avaliação parcialmente conforme continua parcialmente conforme. A campanha termina quando suas avaliações são aprovadas. Concluir a providência não transforma o resultado anterior em Conforme.</p><p>O achado preserva a constatação original e não tem etapas de encerramento ou reabertura. A situação posterior é comprovada por nova avaliação e nova revisão. O risco continua sob acompanhamento no registro central de riscos.</p><p>O encerramento da auditoria é administrativo: exige relatório recebido, diligências encerradas e respostas formais enviadas. As providências e o acompanhamento dos riscos podem continuar após esse encerramento. O atalho “Reavaliar este controle” é demonstrado no achado interno, que possui avaliação de origem.</p></section>
<section id="arquivos" class="notice"><h2 style="margin-top:0">Relatórios desta execução</h2><p>PDF e CSV da campanha de reavaliação, após aprovação do resultado Conforme. Foram gerados pelo serviço de relatórios da aplicação e os downloads foram conferidos no navegador.</p>DOWNLOADS</section>
<button id="expand" type="button">Abrir todas as capturas</button><button id="print" type="button">Imprimir / salvar guia em PDF</button><button id="reset" type="button">Limpar marcações</button>
</main><footer>GovTIC · Tutorial atualizado · DATE</footer><script>
const key='govtic-tutorial-conformidade-v2';let saved={};try{saved=JSON.parse(localStorage.getItem(key)||'{}')}catch{};document.querySelectorAll('[data-step]').forEach(input=>{input.checked=!!saved[input.dataset.step];input.addEventListener('change',()=>{saved[input.dataset.step]=input.checked;try{localStorage.setItem(key,JSON.stringify(saved))}catch{}})});document.querySelector('#reset').onclick=()=>{saved={};try{localStorage.removeItem(key)}catch{};document.querySelectorAll('[data-step]').forEach(input=>input.checked=false)};const expand=()=>document.querySelectorAll('details').forEach(item=>item.open=true);document.querySelector('#expand').onclick=expand;document.querySelector('#print').onclick=()=>{expand();window.print()};window.addEventListener('beforeprint',expand);
</script></body></html>"""
    (output / "index.html").write_text(
        html.replace("DATE", date).replace("BODY", "\n".join(body)).replace("DOWNLOADS", downloads)
    )
