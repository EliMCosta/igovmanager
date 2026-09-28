const fs = require('node:fs');
const { chromium, expect } = require('@playwright/test');

(async () => {
  const setup = JSON.parse(fs.readFileSync('/fixtures/setup.json', 'utf8'));
  const phase = process.argv[2];
  const out = '/screenshots';
  const steps = phase === 'internal' ? [] : JSON.parse(fs.readFileSync(`${out}/steps.json`, 'utf8'));
  const browser = await chromium.launch();
  const context = await browser.newContext({ baseURL: setup.baseURL, locale: 'pt-BR', reducedMotion: 'reduce', viewport: { width: 1440, height: 1080 } });
  const page = await context.newPage();
  page.setDefaultTimeout(15000);
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  let persona;
  async function as(name) {
    persona = { bruno: 'bruno.governanca', diego: 'diego.arquiteto', carla: 'carla.conformidade', hugo: 'hugo.auditor' }[name];
    await context.addCookies([{ name: 'sessionid', value: setup.sessions[name], url: setup.baseURL }]);
  }
  async function fields(values, scope = page) {
    for (const [name, value] of Object.entries(values)) {
      const field = scope.locator(`[name="${name}"]`);
      if (await field.first().getAttribute('type') === 'radio') await field.and(scope.locator(`[value="${value}"]`)).check();
      else if (await field.evaluate(el => el.tagName === 'SELECT')) await field.selectOption(value);
      else await field.fill(value);
    }
  }
  const button = name => page.getByRole('button', { name, exact: true });
  const link = name => page.getByRole('link', { name, exact: true });
  async function shot(title, text) {
    await page.evaluate(() => document.fonts.ready);
    await page.evaluate(() => { document.activeElement?.blur(); window.scrollTo(0, 0); });
    await expect.poll(() => page.evaluate(() => window.scrollY)).toBe(0);
    const image = `${String(steps.length + 1).padStart(2, '0')}.png`;
    await page.screenshot({ path: `${out}/${image}`, fullPage: true, animations: 'disabled' });
    steps.push({ title, text, persona, image });
    fs.writeFileSync(`${out}/steps.json`, JSON.stringify(steps, null, 2));
    console.log(`${steps.length}. ${title}`);
  }
  async function file(name, text, scope = page) {
    await scope.locator(`[name="${name}"]`).setInputFiles({ name: 'evidencia-didatica.txt', mimeType: 'text/plain', buffer: Buffer.from(text) });
  }
  async function evaluate(passed) {
    await link('Executar avaliação').click();
    await fields({ result: passed ? 'CONFORME' : 'PARCIAL', actual_maturity: passed ? '3' : '2',
      justification: passed ? 'Nova amostra: dez contas autorizadas, sem permissões excedentes.' : 'Duas das dez contas da amostra possuem permissões excedentes.',
      'tests-0-result': passed ? 'PASS' : 'FAIL', 'tests-0-notes': passed ? '10/10 contas autorizadas.' : '8/10 contas autorizadas; duas exigem correção.' });
    if (!passed) await fields({ risks: setup.risk });
    await page.getByText('Adicionar evidência', { exact: true }).click();
    await fields({ 'evidence-title': passed ? 'Nova amostra após correção' : 'Amostra inicial de acessos' });
    await file('evidence-file', passed ? 'DADOS FICTÍCIOS: dez contas autorizadas após a correção.' : 'DADOS FICTÍCIOS: duas contas com permissões excedentes.');
  }
  try {
    if (phase === 'internal') {
      await as('bruno');
      await page.goto(setup.campaignCreate);
      await fields({ name: 'Tutorial — avaliação inicial', starts_on: setup.today, due_date: setup.due, reviewer: setup.carla });
      await expect(page.locator('[data-control-picker]')).toContainText('DEMO-ACESSO');
      await shot('Crie a campanha e confira os responsáveis', 'Em Conformidade → Programas, abra o programa e inicie uma campanha. Para um único controle, use “Avaliar este controle” na lista de controles efetivos. Confira o controle selecionado, o Dono / executor inicial, as datas e Carla como revisora. Clique em Criar campanha. A campanha gera as avaliações com as atribuições correspondentes.');
      await button('Criar campanha').click();
      await expect(page).toHaveURL(/\/campaigns\/[\w-]+\/(\?.*)?$/);
      await page.locator('tbody a').filter({ hasText: 'DEMO-ACESSO' }).click();
      const assessmentURL = page.url();
      await as('diego');
      await page.reload();
      await evaluate(false);
      await shot('Avalie, anexe a evidência e submeta na mesma tela', 'Como Diego, abra Executar avaliação. Registre a conclusão geral, maturidade, justificativa e Passar ou Falhar em cada teste. Neste exemplo, escolha Parcialmente conforme e Falhar; selecione DEMO-RISCO-01 em Riscos vinculados. Abra Adicionar evidência, informe título e arquivo. Clique em Salvar e submeter. Qualquer teste com falha exige ao menos um risco vinculado.');
      await button('Salvar e submeter').click();
      await expect(page).toHaveURL(assessmentURL);
      await as('carla');
      await page.reload();
      await page.getByText('Encaminhar correção nesta revisão', { exact: true }).click();
      await fields({ severity: 'HIGH', remediation_due_date: setup.due, action_title: 'Remover permissões excedentes', action_description: 'Revisar as duas contas identificadas e registrar comprovação.', action_owner: setup.diego, action_due_date: setup.due });
      await page.locator('[name="create_action"]').check();
      await shot('Revise e encaminhe a correção ao aprovar', 'Carla confere testes, riscos e evidência. Em Encaminhar correção nesta revisão, define severidade e prazo, marca a criação da providência e informa descrição, executor e prazo da ação. Clique em Aprovar. A revisão continua independente; o resultado parcial é preservado. Quando autorizados e preenchidos, o encaminhamento e a primeira providência são gravados junto com a aprovação.');
      await button('Aprovar').click();
      await expect(page).toHaveURL(/\/findings\/[\w-]+\/(\?.*)?$/);
      const findingURL = page.url();
      await expect(link('DEMO-RISCO-01 — Unauthorized access to systems and data')).toBeVisible();
      await shot('Confira o achado já atribuído e a providência criada', 'O achado recebe o Dono do controle e os riscos vinculados na avaliação. Confira Diego, DEMO-RISCO-01 e a providência com seu prazo. O Dono é notificado para ciência e solução. A campanha conclui automaticamente quando todas as avaliações são aprovadas; isso não torna o controle conforme. Bruno acompanha a exposição e o tratamento em Gestão → Riscos.');
      await as('diego');
      await page.reload();
      const completion = page.locator('form[action*="/move/COMPLETED/"]');
      await fields({ title: 'Comprovação da regularização', completion_notes: 'Permissões excedentes removidas das duas contas.' }, completion);
      await file('file', 'DADOS FICTÍCIOS: permissões corrigidas em duas contas.', completion);
      await shot('Comprove e conclua a providência em uma operação', 'Execute a correção fora do sistema. No formulário da providência, informe o título da evidência, anexe a comprovação e descreva a conclusão. Clique em Concluir providência. Iniciar providência é opcional. A constatação original permanece no achado; a eficácia será examinada na reavaliação.');
      await completion.getByRole('button', { name: 'Concluir providência', exact: true }).click();
      await expect(page.locator('form[action*="/move/COMPLETED/"]')).toHaveCount(0);
      await as('bruno');
      await page.reload();
      await link('Reavaliar este controle').click();
      await expect(page.locator('[data-control-picker]')).toContainText('DEMO-ACESSO');
      await fields({ due_date: setup.due });
      await shot('Abra a reavaliação pelo próprio achado', 'Bruno usa Reavaliar este controle. O sistema prepara outra campanha com o controle correspondente na linha de base atual, nome, início e revisora elegível. Confira os dados, defina o prazo e clique em Criar campanha. Os resultados e as evidências anteriores não são copiados.');
      await button('Criar campanha').click();
      await expect(page).toHaveURL(/\/campaigns\/[\w-]+\/(\?.*)?$/);
      const campaignURL = page.url();
      await page.locator('tbody a').filter({ hasText: 'DEMO-ACESSO' }).click();
      await as('diego');
      await page.reload();
      await evaluate(true);
      await shot('Registre novos testes e nova evidência', 'Diego testa uma nova amostra depois da correção. Neste exemplo, todos os testes passam, a conclusão geral é Conforme e a maturidade é 3. Anexe a nova evidência e clique em Salvar e submeter. Se ainda houver falha, registre-a, ajuste a conclusão e vincule os riscos antes de submeter.');
      await button('Salvar e submeter').click();
      await as('carla');
      await page.reload();
      await shot('Aprove a situação posterior, preservando o histórico', 'Carla examina a nova amostra e os novos testes e clica em Aprovar. Essa avaliação registra a situação posterior. A avaliação parcial, seu achado e a comprovação da providência continuam no histórico.');
      await button('Aprovar').click();
      await expect(link('Executar avaliação')).toHaveCount(0);
      await page.goto(campaignURL);
      await link('Exportar resultados').click();
      await fields({ format: 'BOTH' });
      await shot('Solicite PDF e CSV juntos pelo atalho da campanha', 'Na campanha de reavaliação, use Exportar resultados. A campanha já vem selecionada e é identificada pelo nome. Escolha PDF e CSV e clique em Salvar. A aplicação enfileira os dois arquivos e abre a lista, que se atualiza automaticamente durante a geração. O caminho geral continua em Operação → Exportações e relatórios → Conformidade.');
      await button('Salvar').click();
      await expect(page.locator('#report-results tbody tr')).toHaveCount(2);
      fs.writeFileSync(`${out}/state.json`, JSON.stringify({ findingURL }));
    } else if (phase === 'external') {
      await as('carla');
      await page.goto(setup.reports);
      await expect(link('Baixar')).toHaveCount(2);
      for (const downloadLink of await link('Baixar').all()) {
        const response = await context.request.get(await downloadLink.getAttribute('href'));
        expect(response.status()).toBe(200);
        expect((await response.body()).length).toBeGreaterThan(100);
      }
      await shot('Baixe os arquivos e consulte os registros como auditor', 'Quando cada arquivo estiver pronto, clique em Baixar. Os dois relatórios desta reavaliação estão incorporados ao final do guia. Como Hugo, consulte avaliações, achados e evidências com as permissões de leitura; o perfil de auditor não recebe ações de execução, encaminhamento ou aprovação.');
      await as('hugo');
      await page.goto(JSON.parse(fs.readFileSync(`${out}/state.json`, 'utf8')).findingURL);
      await expect(link('Reavaliar este controle')).toHaveCount(0);
      await expect(link('Responsável e prazos')).toHaveCount(0);
      await expect(button('Concluir providência')).toHaveCount(0);
      await as('carla');
      await page.goto(setup.auditCreate);
      await fields({ reference: 'DEMO-AUD-01', title: 'Auditoria externa de acessos', audit_firm: 'Auditoria demonstrativa', scope: 'Controles de autorização e revisão periódica de acessos.', starts_on: setup.today, expected_report_on: setup.due });
      await shot('Registre a auditoria externa', 'Use este roteiro somente quando houver auditoria externa. Como Carla, em Conformidade → Auditoria, registre a auditoria do programa, referência, empresa, escopo, início e previsão do relatório. Clique em Salvar.');
      await button('Salvar').click();
      await expect(page).toHaveURL(/\/external-audits\/[\w-]+\/(\?.*)?$/);
      const auditURL = page.url();
      await link('Registrar diligência').click();
      await fields({ reference: 'DEMO-DIL-01', title: 'Solicitação de amostra de acessos', request_text: 'Apresentar relação de contas e autorizações vigentes.', received_on: setup.today, response_due_date: setup.due, owner: setup.diego });
      await shot('Atribua a diligência à primeira linha', 'Carla registra a solicitação recebida, a data, o prazo e Diego como responsável da primeira linha. Clique em Salvar. A diligência passa a orientar a próxima ação e o próximo responsável; a visão da auditoria reúne as pendências.');
      await button('Salvar').click();
      await expect(page).toHaveURL(/\/diligences\/[\w-]+\/(\?.*)?$/);
      const diligenceURL = page.url();
      await as('diego');
      await page.reload();
      await fields({ title: 'Relação demonstrativa de contas', direction: 'RESPONSE' });
      await file('file', 'DADOS FICTÍCIOS: dez contas com autorizações vigentes.');
      await button('Registrar documento').click();
      await fields({ response_text: 'Apresentamos a relação de contas e as autorizações vigentes, conforme documento registrado.' });
      await shot('Prepare a resposta com os documentos de suporte', 'Diego reúne os documentos, informa título e arquivo em Documentos e evidências e clica em Registrar documento. Depois redige a resposta e usa Submeter à revisão da 2ª linha. A preparação e a revisão continuam atribuídas a pessoas distintas.');
      await button('Submeter à revisão da 2ª linha').click();
      await as('carla');
      await page.goto(auditURL);
      await expect(link('Revisar a resposta')).toBeVisible();
      await shot('Use a lista de pendências para chegar à revisão', 'Na auditoria, Carla encontra Pendências e responsáveis, com o próximo passo, responsável e prazo. Clique em Revisar a resposta para abrir a seção correspondente da diligência. Examine os documentos e a resposta e aprove quando estiverem adequados. Devolução é uma exceção, com motivo registrado.');
      await link('Revisar a resposta').click();
      await button('Aprovar').click();
      await fields({ delivery_reference: 'PROTO-DEMO-DIL-001' });
      await shot('Registre o envio externo da resposta aprovada', 'Após a aprovação, a próxima ação passa a ser registrar o envio externo. Carla realiza o encaminhamento no canal institucional aplicável e registra o protocolo ou referência em Registrar envio externo. Esse botão registra o envio; não transmite automaticamente uma mensagem ao auditor externo. Os protocolos deste guia são fictícios.');
      await button('Registrar envio externo').click();
      await fields({ notes: 'Recebimento confirmado no protocolo demonstrativo; diligência atendida.' });
      await shot('Confirme o recebimento e encerre a diligência', 'Depois do atendimento, Carla registra a confirmação ou o motivo do encerramento e clica em Encerrar diligência. O histórico preserva documento, versão da resposta, revisão e protocolo. Sem confirmação registrada, o roteiro de atendimento ainda não terminou.');
      page.once('dialog', dialog => dialog.accept());
      await button('Encerrar diligência').click();
      await expect(button('Encerrar diligência')).toHaveCount(0);
      await page.goto(auditURL);
      await link('Registrar relatório').first().click();
      await fields({ reference: 'DEMO-REL-01', title: 'Relatório final — revisão periódica de acessos', issued_on: setup.today, received_on: setup.today, response_due_date: setup.due });
      await file('file', 'RELATÓRIO DIDÁTICO. Achado DEMO-ACH-01: formalizar a periodicidade da revisão de acessos.');
      await button('Salvar').click();
      await expect(link('Baixar original')).toBeVisible();
      await shot('Registre e preserve o relatório original recebido', 'Carla usa Registrar relatório na auditoria, informa referência, título, emissão, recebimento e prazo padrão de resposta e anexa o arquivo original. Salve e confira a integridade da fonte e o SHA-256. O documento desta demonstração é fictício; o arquivo original recebido deve ser preservado em uma auditoria real.');
      await link('Registrar achado').click();
      await fields({ reference: 'DEMO-ACH-01', title: 'Formalizar a revisão periódica de acessos', description: 'A periodicidade e a responsabilidade pela revisão precisam de formalização.', recommendation: 'Documentar calendário e responsáveis.', severity: 'MEDIUM', owner: setup.diego, response_due_date: setup.due, remediation_due_date: setup.due });
      await shot('Individualize o achado externo e seus responsáveis', 'Use Registrar achado no relatório. Preserve a constatação e a recomendação da auditoria, informe severidade, Dono e prazos de resposta e providências. Clique em Salvar. Os vínculos de risco deste achado externo precisam ser tratados no próprio registro; não são herdados da avaliação interna do exemplo anterior.');
      await button('Salvar').click();
      const externalFindingURL = page.url();
      await fields({ risks: setup.risk });
      await button('Registrar triagem').click();
      await as('diego');
      await page.goto(externalFindingURL);
      await link('Adicionar providência').click();
      await fields({ title: 'Formalizar calendário de revisão', description: 'Definir periodicidade, responsáveis e evidências esperadas.', owner: setup.diego, due_date: setup.due });
      await shot('Vincule o risco e planeje a providência', 'No achado, Carla seleciona DEMO-RISCO-01 e usa Registrar triagem. Diego, Dono do achado, abre Adicionar providência e descreve a ação, o executor e o prazo, aproveitando os valores iniciais do achado. Salve. O risco segue no registro central; a providência será acompanhada até a conclusão, com evidência.');
      await button('Salvar').click();
      await as('diego');
      await page.goto(externalFindingURL);
      await fields({ response_text: 'A administração reconhece a necessidade e atribuiu a formalização do calendário a Diego, no prazo registrado. A providência permanece em execução e terá comprovação própria.' });
      await shot('Submeta a resposta formal sobre o achado', 'Diego prepara a resposta da administração, descrevendo a posição, a providência, o responsável e o prazo, e clica em Submeter nova versão. A resposta pode registrar um compromisso em andamento; não declare concluída uma correção ainda pendente. A execução pode ser comprovada e concluída como na etapa 5.');
      await button('Submeter nova versão').click();
      await as('carla');
      await page.reload();
      await button('Aprovar resposta').click();
      await fields({ delivery_reference: 'PROTO-DEMO-ACH-001' });
      await shot('Revise a resposta e registre seu protocolo de envio', 'Carla examina a resposta e usa Aprovar resposta. Depois do encaminhamento pelo canal institucional, informa o protocolo e usa Registrar envio. Revisão e registro de envio são decisões separadas e permanecem rastreáveis. O envio não altera a constatação nem conclui a providência.');
      await button('Registrar envio').click();
      await page.goto(auditURL);
      await expect(button('Encerrar auditoria')).toBeEnabled();
      await shot('Confira os requisitos do encerramento administrativo', 'Na auditoria, Carla verifica o relatório recebido, a diligência encerrada e a resposta formal enviada. O botão Encerrar auditoria fica habilitado quando os requisitos são atendidos. Pendências e responsáveis continua mostrando as providências em aberto. Não confunda a ausência de bloqueios administrativos com a eficácia da correção.');
      await button('Encerrar auditoria').click();
      await expect(button('Encerrar auditoria')).toHaveCount(0);
      await expect(page.getByText('Formalizar calendário de revisão', { exact: false })).toBeVisible();
      await shot('Continue acompanhando a correção após encerrar a auditoria', 'A auditoria fica encerrada administrativamente e a providência pendente continua visível. Diego executa e comprova a ação; Carla acompanha o atendimento e Bruno mantém a gestão do risco. Uma avaliação posterior do controle relacionado comprova a eficácia. Hugo consulta o histórico sem executar ações de gestão.');
      await as('hugo');
      await page.goto(diligenceURL);
      await expect(button('Registrar documento')).toHaveCount(0);
      await expect(button('Aprovar')).toHaveCount(0);
    } else if (phase === 'document') {
      const requests = [];
      page.on('request', request => { if (/^https?:/.test(request.url())) requests.push(request.url()); });
      await page.goto('file:///screenshots/index.html');
      await expect(page.locator('article.step')).toHaveCount(23);
      await expect(page.locator('img')).toHaveCount(23);
      await button('Abrir todas as capturas').click();
      await page.locator('img').evaluateAll(images => Promise.all(images.map(image => { image.loading = 'eager'; return image.decode(); })));
      expect(await page.locator('img').evaluateAll(images => images.every(image => image.naturalWidth > 0))).toBeTruthy();
      for (const anchor of await page.locator('a[href^="#"]').all()) {
        expect(await page.locator(await anchor.getAttribute('href')).count()).toBe(1);
      }
      for (const ext of ['csv', 'pdf']) {
        const href = await page.locator(`a[download="resultado-conformidade.${ext}"]`).getAttribute('href');
        expect(Buffer.from(href.split(',')[1], 'base64').equals(fs.readFileSync(`${out}/resultado-conformidade.${ext}`))).toBeTruthy();
      }
      await page.locator('[data-step="1"]').check();
      await page.reload();
      await expect(page.locator('[data-step="1"]')).toBeChecked();
      await button('Limpar marcações').click();
      await expect(page.locator('[data-step="1"]')).not.toBeChecked();
      await page.setViewportSize({ width: 390, height: 844 });
      await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBeTruthy();
      expect(requests).toEqual([]);
      console.log('Tutorial offline: 23 imagens, âncoras, downloads, marcações e largura mobile conferidos.');
    } else {
      throw new Error(`Unknown phase: ${phase}`);
    }
    expect(errors).toEqual([]);
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exit(1); });
