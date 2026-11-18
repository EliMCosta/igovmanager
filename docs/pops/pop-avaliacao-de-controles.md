# POP – Avaliação de Controles

**Procedimento Operacional Padrão – [ÓRGÃO]/[UNIDADE]**
Processo de referência: GOVTIC-5.2.2 – Executar e analisar avaliações de controles (catálogo de processos do iGovManager, versão 2.5.9)

## 1. OBJETIVO

1.1. Estabelecer como os controles dos programas de conformidade são avaliados periodicamente: a primeira linha executa a avaliação e registra evidências, e a segunda linha a analisa de forma independente e a aprova ou devolve para correção.

1.2. Garantir que cada resultado deficiente gere achado, vínculo com riscos e acompanhamento, e que a próxima data de avaliação de cada controle seja mantida.

## 2. ESCOPO

2.1. Aplica-se a todos os programas de conformidade com linha de base ativa no iGovManager e abrange:

I - as campanhas de avaliação iniciadas manualmente pelo gestor do programa;

II - as campanhas de recorrência abertas diariamente pelo sistema para os controles com avaliação vencida;

III - a execução, o envio, a retirada, a análise e a aprovação de cada avaliação.

2.2. Não se aplica aos controles sob exceção válida, que seguem o processo GOVTIC-5.2.3 – Decidir exceções de controles. O tratamento dos achados segue o processo GOVTIC-5.3.2 – Coordenar achados e respostas formais.

2.3. Campanhas e recorrências só são executadas em linha de base com cobertura de planejamento, isto é, compromisso da gestão em plano aprovado e vigente ou autorização urgente válida.

## 3. DEFINIÇÕES

3.1. **Programa de conformidade:** conjunto de controles de um referencial (por exemplo, SCF) adotado por uma unidade ou pelo órgão.

3.2. **Linha de base:** revisão aprovada dos controles do programa, com responsáveis, periodicidade e procedimentos de teste.

3.3. **Campanha:** conjunto de avaliações de controles executadas em um período, com executores e revisores definidos.

3.4. **Avaliação:** registro da verificação de um controle, com métodos (exame, entrevista e testes), resultados por objetivo, conclusão geral, maturidade e evidências.

3.5. **Objetivo de avaliação:** item verificável do controle, capturado da edição do catálogo no momento da criação da avaliação. Recebe o resultado Atendido, Não atendido ou Não aplicável.

3.6. **Resultado da avaliação:** Conforme, Parcial, Não conforme ou Não aplicável.

3.7. **Evidência:** arquivo anexado que comprova o resultado, com data de validade opcional. Pode ser reaproveitada de avaliações anteriores do programa.

3.8. **Achado:** deficiência criada automaticamente na aprovação de resultado parcial ou não conforme ou de teste com falha.

3.9. **Triagem de risco:** pedido, com motivo e prazo, para que os coordenadores de achados vinculem riscos à deficiência quando o executor não puder vinculá-los no envio.

3.10. **Ponto de controle (PC):** condição que deve estar cumprida e registrada para que o processo passe à etapa seguinte (Anexo B).

## 4. RESPONSABILIDADES

4.1. Gestor do programa:

I - agendar as avaliações recorrentes da linha de base ativa;

II - iniciar, encerrar e cancelar campanhas;

III - reatribuir executor ou revisor e retirar avaliações de campanhas em andamento, sempre com motivo.

4.2. Executor da primeira linha (responsável pelo controle):

I - executar a avaliação e registrar métodos, resultados e evidências;

II - enviar a avaliação para análise ou retirá-la antes da análise para ajuste.

4.3. Revisor da 2ª linha:

I - analisar a avaliação com independência em relação ao executor e a quem a enviou;

II - aprovar a avaliação ou devolvê-la com o motivo da correção.

4.4. Coordenador de achados: vincular riscos às avaliações com pedido de triagem e coordenar o tratamento dos achados.

4.5. iGovManager (sistema): abrir as campanhas de recorrência, notificar os responsáveis, preservar a avaliação aprovada, criar achados e atualizar a próxima data de avaliação.

4.6. Os papéis de cada etapa seguem a Matriz RACI do Anexo C.

4.7. No cenário de segurança de infraestrutura, D. Reis é a primeira linha: opera, avalia, vincula o risco e executa as providências. D. Pessoa é a segunda linha: aprova ou devolve a avaliação e confirma ou devolve a correção. Não há revisão adicional obrigatória por F. Tabosa. As atribuições são configuradas no controle/campanha, não fixadas pelo nome da pessoa no código. O executor não pode aprovar a própria avaliação nem confirmar a própria correção.

## 5. PROCEDIMENTOS

5.1. As etapas abaixo seguem o fluxograma do Anexo A. Cada etapa termina em um ponto de controle do Anexo B.

### 5.2. Planejamento das avaliações

Responsável: gestor do programa.

5.2.1. Após a ativação da primeira revisão da linha de base, o gestor usa "Agendar avaliações" para definir a primeira data dos controles recorrentes. Pode distribuí-las por um número de dias e filtrar por domínio, para que nem todos os controles vençam ao mesmo tempo. As revisões seguintes herdam as datas.

5.2.2. Diariamente, o sistema abre uma campanha de recorrência com os controles vencidos que não estejam sob exceção válida nem tenham avaliação aberta, e notifica os responsáveis. Controles de linha de base sem cobertura de planejamento são ignorados, e os responsáveis são informados do motivo.

Ponto de controle PC1: controles da linha de base com próxima data de avaliação definida.

### 5.3. Abertura da campanha

Responsável: gestor do programa (manual) ou sistema (recorrência).

5.3.1. Na campanha manual, o gestor seleciona os controles, o período e, opcionalmente, um revisor padrão.

5.3.2. O sistema:

I - exclui os controles sob exceção válida e deixa de fora, com aviso, os que já estão abertos em outra campanha ativa do programa;

II - define o executor e o revisor de cada controle pela ordem: definição do próprio controle, revisor padrão da linha de base e revisor padrão da campanha;

III - captura os objetivos de avaliação e vincula os procedimentos de teste aprovados vigentes;

IV - cria as tarefas e notifica executores e revisores.

5.3.3. A mesma pessoa não pode executar e revisar a mesma avaliação.

Ponto de controle PC2: campanha aberta com executor e revisor definidos para cada avaliação.

### 5.4. Execução da avaliação

Responsável: executor da primeira linha.

5.4.1. Registrar separadamente o trabalho de exame e de entrevista.

Registrar também escopo, período, população, amostra e método de seleção. Para IAC-10, comparar privilégios efetivos com papéis e autorizações documentadas. Inventário e vínculo funcional, isoladamente, não comprovam autorização.

5.4.2. Para cada teste vinculado, comparar o resultado observado com o esperado no procedimento aprovado e registrar Passou ou Falhou, ou informar o motivo para não executá-lo.

5.4.3. Registrar o resultado de cada objetivo de avaliação com justificativa. Objetivos aplicáveis precisam de exame, entrevista ou teste concluído que os sustente. Um objetivo não atendido impede a conclusão Conforme.

5.4.4. Registrar a conclusão geral e a maturidade atual do controle. Uma conclusão Não aplicável justificada cobre todo o controle e dispensa testes e maturidade.

Justificar a maturidade pelos critérios da edição SCF capturada na avaliação; não converter percentual de sucesso dos testes em nível de maturidade. Uma correção confirmada preserva o resultado original e não promove automaticamente a maturidade.

5.4.5. Anexar evidência nova ou reaproveitar evidência vigente do programa. Os resultados Conforme e Parcial exigem evidência vigente. Os resultados Parcial e Não conforme exigem descrição da deficiência.

5.4.6. Para teste com falha ou resultado Parcial ou Não conforme, vincular ao menos um risco ou pedir triagem de risco com motivo e prazo.

5.4.7. Opcionalmente, registrar uma proposta de providência com descrição, responsável (pessoa, cargo ou papel habilitado) e prazo. A proposta mantém sua autoria. Após a aprovação da avaliação, o responsável operacional pelo achado confirma ou ajusta os dados e registra a decisão e a providência em uma única operação.

A decisão inclui a severidade e sua justificativa, sem criar triagem de risco. A descrição da providência trata o defeito e a causa, recursos, comprovação e prevenção de recorrência. Se ainda não existir prazo para o achado, o sistema usa o maior prazo das ações existentes; prazos já acordados só mudam pelo fluxo próprio. Registros antigos sem severidade permanecem com acompanhamento pendente.

Ponto de controle PC3: métodos, resultados, conclusão e evidências registrados.

### 5.5. Envio para análise

Responsável: executor da primeira linha.

5.5.1. Somente o executor designado envia. O sistema valida as exigências do item 5.4 e informa o que falta. O revisor é notificado.

5.5.2. Antes da análise, o executor pode retirar a avaliação enviada, com motivo, para ajustá-la. O revisor é notificado e a análise sai da fila. Após o ajuste, a avaliação é enviada novamente.

Ponto de controle PC4: avaliação enviada com todas as validações atendidas.

### 5.6. Análise independente

Responsável: revisor da 2ª linha.

5.6.1. Revisor do escopo do programa, diferente do executor e de quem enviou a avaliação, confere resultado, evidências e testes. Quando não houver revisor designado, qualquer revisor autorizado da 2ª linha pode decidir.

5.6.2. O revisor:

I - aprova a avaliação; ou

II - devolve a avaliação com o motivo da correção, e ela retorna ao item 5.4.

Ponto de controle PC5: decisão do revisor registrada.

### 5.7. Encerramento da avaliação e da campanha

Responsável: sistema; gestor do programa nos casos do item 5.7.3.

5.7.1. A aprovação torna a avaliação imutável e move a próxima data do controle conforme sua periodicidade.

5.7.2. Para resultado Parcial ou Não conforme ou teste com falha, a aprovação cria o achado para o responsável pelo controle, com tarefa e disposição pendente, e vincula os riscos da avaliação. Quando houve pedido de triagem, abre tarefa com prazo para os coordenadores de achados. O tratamento segue o processo GOVTIC-5.3.2.

5.7.3. O gestor do programa pode:

I - retirar uma avaliação aberta da campanha, com motivo. O registro fica no histórico e o controle passa para o próximo ciclo;

II - encerrar, com motivo, uma campanha que já tenha avaliação aprovada, retirando as demais avaliações abertas;

III - cancelar uma campanha aberta, com motivo. As tarefas são encerradas e o histórico é mantido.

5.7.4. A campanha é concluída quando não restam avaliações abertas. Se todas forem retiradas sem nenhuma aprovação, a campanha é cancelada automaticamente.

Ponto de controle PC6: avaliações aprovadas ou retiradas, achados criados e próximas datas atualizadas.

## 6. INDICADORES

6.1. O gestor do programa apura os indicadores abaixo:

| Indicador | Fórmula | Periodicidade | Meta |
|---|---|---|---|
| Conclusão das avaliações | Avaliações aprovadas ÷ avaliações da campanha não cancelada × 100 | Mensal | ≥ 90% |
| Avaliações no prazo | Avaliações aprovadas até a data prevista ÷ avaliações aprovadas × 100 | Mensal | ≥ 80% |
| Devolução na análise | Avaliações devolvidas ao menos uma vez ÷ avaliações aprovadas × 100 | Por campanha | ≤ 20% |

6.2. Calcule a conclusão sobre um escopo fixo de campanha. Campanha sem avaliações não tem taxa. Controles obrigatórios não podem ser omitidos por causa de exceção. As metas são sugeridas e devem ser ajustadas pela unidade.

## 7. FERRAMENTAS E RECURSOS

7.1. iGovManager: menu Conformidade, Campanhas e avaliações de controles.

7.2. Procedimentos de teste aprovados dos controles (processo GOVTIC-5.2.5).

7.3. Repositório de evidências do programa, no próprio iGovManager.

7.4. Notificações e tarefas do iGovManager para executores, revisores e coordenadores de achados.

## 8. REVISÃO E ATUALIZAÇÃO

8.1. Este POP deve ser revisado anualmente, ou quando houver alteração do processo no catálogo do iGovManager, do referencial de controles ou da estrutura organizacional. A revisão considera os indicadores da seção 6.

## 9. ANEXOS

### ANEXO A – Fluxograma da Avaliação de Controles (BPMN)

Diagrama oficial: `governance/process_reference/diagrams/control-assessment.bpmn`, visível no iGovManager em Catálogo de processos, GOVTIC-5.2.2.

```mermaid
flowchart LR
  S(("Avaliação criada<br/>(campanha manual ou recorrência)")) --> E["Executar a avaliação<br/>(PC3)"]
  E --> V["Validar e enviar<br/>(PC4)"]
  V --> G1{"Retirada antes<br/>da análise?"}
  G1 -->|Sim| R["Retirar avaliação<br/>enviada"] --> E
  G1 -->|Não| A["Analisar de forma<br/>independente"]
  A --> G2{"Aprovar ou<br/>devolver? (PC5)"}
  G2 -->|Devolver com motivo| E
  G2 -->|Aprovar| P["Preservar avaliação, criar achado<br/>e atualizar campanha (PC6)"]
  P --> F(("Avaliação aprovada"))
```

Raias: executor da primeira linha (execução, envio e retirada), revisor da 2ª linha (análise) e iGovManager (preservação). A gestão de campanhas (itens 5.2, 5.3 e 5.7.3) é um fluxo paralelo do gestor do programa.

### ANEXO B – Checklist de Pontos de Controle

| PC | Etapa | Condição para avançar | Evidência | Responsável | Cumprido |
|---|---|---|---|---|---|
| PC1 | 5.2 Planejamento | Controles recorrentes com próxima data | Agenda da linha de base | Gestor do programa | ( ) Sim ( ) Não ( ) N/A |
| PC2 | 5.3 Abertura da campanha | Executor e revisor definidos por avaliação | Campanha no iGovManager | Gestor do programa / Sistema | ( ) Sim ( ) Não ( ) N/A |
| PC3 | 5.4 Execução | Métodos, resultados, conclusão e evidências registrados | Avaliação e evidências | Executor | ( ) Sim ( ) Não ( ) N/A |
| PC4 | 5.5 Envio | Validações do sistema atendidas | Avaliação enviada | Executor | ( ) Sim ( ) Não ( ) N/A |
| PC5 | 5.6 Análise | Aprovação ou devolução com motivo | Histórico da avaliação | Revisor da 2ª linha | ( ) Sim ( ) Não ( ) N/A |
| PC6 | 5.7 Encerramento | Avaliações aprovadas ou retiradas; achados e próximas datas atualizados | Campanha concluída; achados | Sistema / Gestor do programa | ( ) Sim ( ) Não ( ) N/A |

### ANEXO C – Matriz de Responsabilidades (RACI)

| Etapa | Gestor do programa | Executor (1ª linha) | Revisor (2ª linha) | Coordenador de achados |
|---|---|---|---|---|
| 5.2 Planejamento | A/R | I | I | – |
| 5.3 Abertura da campanha | A/R | I | I | – |
| 5.4 Execução | I | A/R | – | – |
| 5.5 Envio | – | A/R | I | – |
| 5.6 Análise | I | I | A/R | – |
| 5.7 Encerramento | A | I | C | R (achados e triagem) |

R = executa; A = aprova e responde; C = é consultado; I = é informado.

## 10. ASSINATURAS

| Elaborado por | Revisado por | Aprovado por |
|---|---|---|
| | | |
