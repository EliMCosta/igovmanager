# Histórias de usuário

Este catálogo resume o comportamento implementado, com critérios observáveis e referências para manutenção. Não é um backlog de funcionalidades futuras nem uma declaração de cobertura integral dos testes. Os atores abaixo representam responsabilidades; a autorização efetiva depende de permissões, escopo organizacional e participação no fluxo, conforme a [arquitetura](architecture.md).

## Acesso e transparência

### HU-01 — Consultar informações públicas

Como cidadão, quero consultar informações aprovadas de TIC para acompanhar serviços e governança da organização.

- O acesso ao portal dispensa autenticação.
- Somente snapshots publicados e não retirados são apresentados; editar a origem não altera a versão pública.
- Conteúdo restrito do planejamento não integra a projeção pública.

Referências: [publicação](../governance/services/publication.py), [testes do portal](../tests/test_publication.py), [fluxo 7](fluxos.md#7-publicação-editorial-no-portal).

### HU-02 — Administrar acesso por responsabilidade

Como administrador, quero atribuir papéis e permissões por unidade ou globalmente para limitar as operações de cada usuário.

- A autenticação LDAP sincroniza identidade e atribuições; a conta local de contingência exige o fluxo de TOTP.
- Leitura em uma unidade não amplia a permissão de escrita em outra.
- Papéis padrão são protegidos; papéis personalizados usam o catálogo de permissões. Combinações incompatíveis com a função de auditor são recusadas.

Referências: [controle de acesso](../core/access_control.py), [testes de autenticação](../tests/test_authentication.py), [testes de escopo](../tests/test_unit_scope.py).

## Portfólio, estratégia e execução

### HU-03 — Manter catálogo e dependências

Como responsável pelo portfólio, quero cadastrar processos, serviços e suas dependências para consultar o impacto de indisponibilidades e mudanças.

- Cadastros mantêm nós canônicos de topologia.
- Relações incompatíveis e ciclos são rejeitados; grafo, matriz e impacto consultam a mesma topologia.

Referências: [serviço de topologia](../governance/services/topology.py), [testes](../tests/test_topology.py), [fluxo 1](fluxos.md#1-catálogo-de-serviços-processos-e-topologia).

### HU-04 — Versionar documentos direcionadores e PEI

Como gestor de governança, quero elaborar e submeter revisões de documentos para preservar diretrizes e seu histórico de aprovação.

- O PEI estrutura identidade institucional, temas, OEIs e metas anuais de indicadores.
- A revisão passa por análise; versões aprovadas preservam conteúdo e origem.
- Uma nova revisão institucional não reescreve planos de TIC aprovados que utilizaram a anterior.

Referências: [documentos](../governance/services/guiding_documents.py), [testes do PEI](../tests/test_pei_okr.py), [fluxo 2](fluxos.md#2-ciclo-de-vida-de-documentos-direcionadores).

### HU-05 — Elaborar e aprovar PETI/PDTI

Como equipe de planejamento, quero priorizar necessidades e desdobrar OEIs em OETICs, metas e ações para produzir planos justificáveis.

- O ciclo admite plano consolidado ou PETI e PDTI separados.
- Plano de trabalho, inventário e minuta passam pelas portas formais; no modo separado, o PDTI depende de PETI aprovado.
- O registrador da decisão é diferente do submetente e atende às exigências da instância decisória.
- A aprovação congela conteúdo e hashes e agenda a geração de PDFs; publicação exige revisão editorial própria.

Referências: [planejamento](../governance/services/planning.py), [testes](../tests/test_planning.py), [fluxo 13](fluxos.md#13-planejamento-petipdti).

### HU-06 — Acompanhar planos e projetos

Como responsável pela execução, quero registrar avanços periódicos e vincular projetos às ações para acompanhar o plano aprovado.

- Atualizações de ações, indicadores, orçamento e riscos pertencem ao período de acompanhamento.
- O painel oficial considera o último período aprovado; dados provisórios não substituem esse resultado.
- Vínculos entre ações e projetos são operacionais e não reescrevem o snapshot documental aprovado.

Referências: [planejamento](../governance/services/planning.py), [vínculos com projetos](../work/planning.py), [testes do espaço de planejamento](../tests/test_planning_workspace.py).

### HU-07 — Organizar projetos e tarefas

Como gestor de projeto ou executor, quero distribuir e acompanhar tarefas para organizar o trabalho sob minha responsabilidade.

- Tarefas podem ser pessoais, de projeto ou derivadas de módulos; exigem responsável ou requisito de papel/permissão.
- A tomada de tarefas de uma fila de tarefas respeita elegibilidade e escopo.
- Dentro do mesmo estado, a lista ordena tarefas por prioridade urgente, alta, normal e baixa; prazo e título desempatam.
- Projeto não pode ser encerrado com tarefas abertas. Tarefas possuem comentários, checklist, anexos e histórico.
- Tarefas gerenciadas pela origem acompanham o fluxo do módulo; sua conclusão depende dele.

Referências: [serviços de trabalho](../work/services.py), [testes](../tests/test_work.py), [integração de tarefas](../tests/test_work_integration.py), [consultas e permissões](../tests/test_task_queries.py), [fluxo 14](fluxos.md#14-projetos-e-tarefas).

## Supervisão e conformidade

### HU-08 — Fiscalizar contratos e fornecedores

Como gestor ou fiscal de contrato, quero registrar instrumentos, obrigações, valores e medições para fundamentar a fiscalização periódica.

- Instrumentos determinam valor e vigência atuais do contrato.
- Medições passam por revisão independente; a fiscalização consolida medições aprovadas, glosas e recomendação de aceite.
- Avaliações de fornecedor também passam por revisão e permitem acompanhar ações de melhoria.

Referências: [contratos](../governance/services/contracts.py), [supervisão](../governance/services/oversight.py), [testes](../tests/test_governance_oversight.py), [fluxo 4](fluxos.md#4-indicadores-e-fiscalização-contratual).

### HU-09 — Avaliar riscos, mudanças e continuidade

Como responsável por governança, quero registrar riscos, avaliar impactos e exercitar planos de continuidade para fundamentar decisões de tratamento.

- Avaliações de risco referenciam a política usada e preservam o resultado da análise.
- A mudança referencia o GLPI, captura impacto da topologia e exige decisão segregada de solicitação e avaliação.
- Planos de continuidade e exercícios registram objetivos e resultados de recuperação; alterações em plano aprovado exigem nova revisão.

Referências: [riscos](../governance/services/risks.py), [supervisão](../governance/services/oversight.py), [testes de riscos](../tests/test_risk_governance.py), [fluxo 5](fluxos.md#5-avaliação-e-decisão-de-mudanças), [fluxo 6](fluxos.md#6-continuidade-e-avaliação-de-fornecedores).

### HU-10 — Definir a base de conformidade

Como gestor de conformidade, quero selecionar controles e requisitos normativos para estabelecer uma linha de base versionada do programa.

- O catálogo SCF é importado com validação e confirmação; suas versões preservam os dados importados.
- A linha de base reúne requisitos, controles diretos e herança aplicável, com responsáveis e condições de prontidão.
- A ativação congela a composição; mudanças de composição são feitas em nova revisão.

Referências: [programas](../compliance/services/programs.py), [testes](../tests/test_compliance.py), [fluxo 8](fluxos.md#8-programa-e-baseline-de-conformidade).

### HU-11 — Executar avaliações de controles

Como executor de controle, quero registrar testes e evidências para submeter um resultado verificável ao revisor.

- A campanha usa uma linha de base e produz avaliações dos controles elegíveis.
- O executor não aprova a própria avaliação; devoluções permitem correção antes da aprovação.
- Aprovação de resultado parcial ou não conforme gera achado. Evidências são armazenadas em área privada e exigem autorização para acesso.

Referências: [workflow](../compliance/services/workflow.py), [evidências](../compliance/services/evidence.py), [testes](../tests/test_compliance.py), [fluxo 9](fluxos.md#9-campanha-e-avaliação-de-controles).

### HU-12 — Tratar achados e auditorias externas

Como responsável pelo atendimento à auditoria, quero registrar diligências, achados, ações e respostas para acompanhar prazos e encerramentos.

- Auditorias externas agrupam diligências e relatórios; achados podem vir de avaliação interna ou relatório externo.
- Respostas têm preparação, revisão e registro de envio; prorrogações registram solicitação e decisão.
- O achado preserva uma constatação da avaliação e não possui conclusão ou encerramento. Conclui-se a avaliação do controle na campanha; novas avaliações demonstram sua evolução. Todo achado deve criar ou vincular riscos no registro central; avaliação e tratamento desses riscos pertencem à gestão de riscos.

Referências: [achados](../compliance/services/findings.py), [diligências](../compliance/services/diligences.py), [testes](../tests/test_compliance.py), [fluxo 10](fluxos.md#10-auditoria-externa-diligências-achados-exceções-e-relatórios).

## Publicação e operação

### HU-13 — Publicar com revisão independente

Como editor, quero preparar uma versão para aprovação de outro usuário para divulgar conteúdo autorizado.

- O publicador não aprova a revisão que ele próprio submeteu.
- A aprovação cria snapshot imutável; a retirada interrompe sua exposição pública preservando o histórico.

Referências: [publicação](../governance/services/publication.py), [testes](../tests/test_publication.py), [fluxo 7](fluxos.md#7-publicação-editorial-no-portal).

### HU-14 — Integrar dados com o GLPI

Como administrador de integração, quero sincronizar inventário, fornecedores e contratos para manter os vínculos entre GovTIC e GLPI.

- A conexão define versão da API, direção e intervalo; mapeamentos preservam identidade externa e local.
- Webhooks exigem assinatura e timestamp válidos; entregas repetidas são deduplicadas.
- Conflitos de fornecedor ou contrato preservam linhas de base até conciliação explícita. Tickets permanecem no GLPI.

Referências: [sincronização](../integrations/sync.py), [testes](../tests/test_glpi_sync.py), [webhooks](../tests/test_webhook_glpi.py), [fluxo 12](fluxos.md#12-sincronização-e-webhook-do-glpi).

### HU-15 — Importar, exportar e acompanhar processamento

Como usuário autorizado, quero validar importações e solicitar arquivos de saída para movimentar dados com rastreabilidade.

- Importações exigem validação e confirmação antes da aplicação.
- Exportações e relatórios são gerados pelo worker; estado e erros ficam disponíveis para acompanhamento.
- Trabalhos registram tentativas e falha definitiva; a operação permite reenvio autorizado à fila.

Referências: [importações](../governance/services/imports.py), [fila](../core/jobs.py), [testes](../tests/test_import_export.py), [fluxo 11](fluxos.md#11-importações-exportações-e-fila-persistente).

### HU-16 — Consultar rastros de auditoria

Como auditor autorizado, quero consultar eventos e evidências para verificar autoria e sequência das operações.

- Eventos registram ator, ação e encadeamento de hashes; no PostgreSQL há proteção contra alteração e exclusão.
- A consulta respeita as permissões do recurso; acesso de auditor não autoriza executar a gestão de conformidade.

Referências: [auditoria](../core/audit.py), [permissões](../core/permissions.py), [testes](../tests/test_jobs_audit.py).
