# Testbed: demonstração fictícia do iGovManager

Stack Podman para 1–5 testers em uma VM, com PostgreSQL, web, worker, nginx e Caddy. A demo cobre os módulos da aplicação sem LDAP, GLPI, catálogo privado, armazenamento externo ou servidor de e-mail. O [ambiente de aceitação](acceptance.md) continua separado e atende testes automatizados de integrações.

Não carregue dados de produção. Todo o conteúdo padrão é fictício; documentos e catálogo de controles indicam que não têm validade oficial.

Consulte o [relatório de implementação e validação de 10/10/2026](testbed-demo-validation-2026-10-10.md) para resultados dos testes, correções, evidências e backup da substituição da base anterior.

## Preparar a VM

Requisitos: `podman`, `podman-compose`, checkout do repositório e aproximadamente 2 GB de RAM. A instalação inicial e a geração de relatórios podem exigir alguns minutos.

Uma vez, como administrador:

```sh
# Permitir portas 80/443 em Podman rootless.
echo net.ipv4.ip_unprivileged_port_start=80 | sudo tee /etc/sysctl.d/90-govtic-testbed.conf
sudo sysctl --system
sudo firewall-cmd --permanent --add-service=http --add-service=https && sudo firewall-cmd --reload
sudo loginctl enable-linger "$USER"
systemctl --user enable --now podman-restart.service
```

Abra também as portas HTTP/HTTPS no provedor da VM. Inicie com:

```sh
./deploy/testbed/up.sh
```

O script cria `deploy/testbed/testbed.env`, ignorado pelo Git, com segredos aleatórios, senhas individuais e um `TESTBED_HOST` sob `sslip.io` que resolve para o IP público. Se necessário, corrija esse host e execute novamente. Ao atualizar uma configuração existente, o script acrescenta apenas as senhas das personas ausentes, sem substituir os segredos existentes.

Fluxo: Caddy (rede do host, HTTPS) → nginx (`127.0.0.1:8080`, configurável por `TESTBED_PROXY_PORT`) → web. A rede do host preserva o IP dos testers. Cookies são seguros e HSTS permanece habilitado. Para uso local, configure `TESTBED_HOST=localhost`, `TESTBED_HTTP_PORT=18080` e `TESTBED_HTTPS_PORT=8443`; Caddy usa sua CA interna.

## Organização e contas

A organização fictícia tem uma única raiz:

```text
ORG — Organização Pública de Demonstração
├── ADM — Administração e Contratos
├── ASCOM — Assessoria de Comunicação Institucional
├── DIRAU — Diretoria de Auditoria
└── TIC — Diretoria de Tecnologia da Informação e Comunicação
    └── COINT — Coordenação de Integração e Operações de TIC
        ├── DISEG — Divisão de Segurança da Informação
        └── DISID — Divisão de Sistemas e Serviços Digitais
```

As unidades possuem chefias e cargos fictícios. `admin.local` continua restrito à configuração; `testbed.seed` é um operador técnico com senha inutilizável. `tester1`…`tester5` mantêm os papéis globais de gestor de projetos, gestor de contratos e leitor. `TESTBED_TESTERS` aceita 1–5 contas; as personas existem em todas essas configurações.

| Conta | Função principal / escopo |
|---|---|
| `bruno.governanca` | Governança, coordenação do planejamento e portfólio institucional |
| `carla.conformidade` | Programas, avaliações e achados de conformidade |
| `diego.arquiteto` | Arquitetura na TIC e elaboração de governança |
| `elena.contratos` | Gestão contratual |
| `fabio.fiscal` | Fiscalização na ADM e TIC; leitura administrativa |
| `gina.editorial` | Elaboração editorial |
| `hugo.auditor` | Auditoria |
| `iris.leitora` | Consulta, sem alterações |
| `marta.projetos` | Projetos, programas da TIC e colaboração no planejamento |
| `joao.multifuncao` | Publicação independente e gestão de contratos/arquitetura na TIC |
| `katia.tic` | Gestão e leitura limitadas à TIC, colaboração editorial |
| `lucas.orcamento` | Dotações e acompanhamento orçamentário |
| `rafael.execucao` | Execução de tarefas e leitura na TIC |
| `olivia.financeiro` | Execução financeira na ADM e TIC: empenho e liquidação |
| `paulo.pagamentos` | Pagamentos na ADM e TIC |

O script imprime as credenciais locais. As senhas das personas são individuais e ficam em `TESTBED_PERSONA_PASSWORDS`, na ordem da tabela acima; `up.sh` acrescenta senhas para personas novas sem alterar as existentes. Execução financeira e pagamento ficam com pessoas distintas, conforme a segregação de funções. Nunca versione esse arquivo ou inclua suas senhas em relatórios e screenshots.

## Cenários disponíveis

A carga conecta duas iniciativas: **Desenvolvimento do iGovManager** e **Modernização do Atendimento Digital**.

- Governança: comitê, plano institucional, política aprovada, padrão devolvido, decisões, arquitetura atual e cenário futuro.
- Planejamento: ciclo consolidado com necessidade priorizada, solução avaliada, plano aprovado, orçamento, capacidade, riscos, compromissos de controles/continuidade, monitoramento aprovado com desvios e revisão em elaboração.
- Portfólio: portal, barramento, aplicação de protocolo, cluster, produtos iGovManager e Portal de Serviços Digitais, processos e topologia conectados.
- Trabalho: portfólio institucional vinculado ao plano, programa com os três projetos e relatos executivos com próxima ação; rotina semanal com ocorrência concluída e próxima ocorrência; fluxo sequencial de renovação em execução; melhoria BPM com modelo atual aprovado e desenho futuro em elaboração. Projeto tradicional de modernização, projeto de capacitação com Kanban habilitado e projeto Scrum `GOVTIC-DEV`; EAP, dependências, marcos, custos, riscos, sprints concluída/ativa/futuras, tarefas em estados diferentes e evidências.
- Contratos: seis contratos fictícios importados pelo fluxo CSV real, com dotação do exercício corrente, responsáveis, aditivo, empenho, liquidação, pagamento, renovação, encerramento, planejamento e suspensão. A sanção fictícia de um fornecedor é posterior à formalização e demonstra a necessidade de substituição.
- Aquisições: catálogo publicado, item planejado, fornecimento formalizado, teto contratual, recebimento e aceite. O valor atual do contrato vem do instrumento vigente; não é a soma dos instrumentos históricos.
- Gestão: SLA aprovado, observação com desvio, benefício esperado, capacidade, indicadores, mudanças, continuidade, exercícios e avaliações de fornecedores.
- Conformidade: catálogo pequeno com onze controles fictícios, programas institucional e de TIC, baselines, procedimentos revisados, campanha, avaliações aprovada/devolvida/pendente, evidências privadas, exceção com compensação e auditoria externa com diligências e achados.
- Operação: publicações aprovadas e em revisão, páginas em elaboração/devolvidas, importação concluída, exportação CSV, relatórios, notificações, jobs reais e auditoria.

As páginas dos controles fictícios e os PDFs de conformidade da testbed exibem um aviso próprio de catálogo fictício. As páginas do catálogo oficial builtin mantêm a atribuição ao SCF. Essa apresentação não altera o ambiente de aceitação.

O catálogo fictício é construído exclusivamente por fixtures de teste, com versão demonstrativa `2099.1`; **não é uma distribuição oficial do SCF nem comprova conformidade normativa**. A aplicação também disponibiliza o catálogo oficial builtin por migração e não oferece upload de SCF. A liberação de software fica em preparação, com executor fictício desativado: sua execução depende de configurar um executor real. A demo não simula respostas de sistemas externos. URLs sob `example.invalid` são referências fictícias, sem serviço remoto; os documentos de planejamento, evidências, relatórios e anexos locais permitem exercitar os downloads.

Pendências, atrasos, resultado abaixo do SLA, avaliações devolvidas e bloqueios são cenários intencionais, com orientações e responsáveis. Avisos inesperados de carga ou falhas de reconciliação impedem a conclusão. Duas mensagens da versão fixada do WeasyPrint são conhecidas: seletores opcionais `::note-*` da própria biblioteca e o fallback suportado de HarfBuzz-Subset para fontTools. Elas não afetam os PDFs conferidos; outros avisos não entram nessa exceção. A reprodução histórica usa horários UTC para conservar o hash da auditoria após persistir no PostgreSQL.

## Carga, verificação e atualização

`load_testbed_data` executa no início da stack. Não exige planilha de `refs/`, e `TESTBED_CONTRACTS_CSV` deixou de ser utilizado. A carga é transacional, registra versão e data de referência, remove arquivos novos em caso de falha e só grava o marcador de conclusão após verificar a integridade. Init, web e worker compartilham o volume de mídia privada.

```sh
podman exec govtic-testbed_web_1 python manage.py load_testbed_data --verify-only
podman exec govtic-testbed_web_1 python manage.py verify_audit
podman-compose --env-file deploy/testbed/testbed.env -f compose.testbed.yml logs -f init web worker
```

A verificação não altera dados. Reexecuções preservam senhas, estados e alterações dos testers. Uma mudança de escopo pode exigir reconfirmação no planejamento pelo fluxo normal; reiniciar não aprova essa mudança automaticamente. O comando recusa uma base antiga sem marcador ou uma versão incompatível, para não misturar dados privados com a demo. Também recusa o ambiente de aceitação. Para importar exemplos adicionais, use a interface de importação da aplicação.

As ocorrências de atividades dos processos observados são projeções reconstruídas quando os eventos avançam. Após a carga inicial, a verificação compara seu conteúdo com a reprodução dos eventos, sem exigir os identificadores originais dessas ocorrências. Nos processos BPMN executáveis, as ocorrências são conferidas pelos eventos de entrada e saída registrados pelo motor. Eventos, execuções, demais objetos registrados e a cadeia de auditoria continuam sujeitos às verificações de integridade.

Após atualizar código de produção, reconstrua a imagem antes de iniciar:

```sh
podman-compose --env-file deploy/testbed/testbed.env -f compose.testbed.yml build
./deploy/testbed/up.sh
```

## Backup e substituição da base antiga

Antes de substituir a base, valide a carga em PostgreSQL descartável com banco e mídia próprios. Pare web e worker para o backup consistente, mantenha PostgreSQL ativo, salve o dump em formato customizado, os arquivos privados e uma cópia protegida do `.env`. Os backups podem conter dados e credenciais anteriores; mantenha seu diretório com permissão `0700`.

```sh
podman stop govtic-testbed_web_1 govtic-testbed_worker_1
mkdir -p backups/testbed-before-demo
chmod 700 backups/testbed-before-demo
podman exec govtic-testbed_postgres_1 pg_dump -U govtic -d govtic -Fc > backups/testbed-before-demo/database.dump
podman cp govtic-testbed_web_1:/app/private-media backups/testbed-before-demo/media
cp deploy/testbed/testbed.env backups/testbed-before-demo/testbed.env
find backups/testbed-before-demo -type f -exec chmod 600 {} +
```

Verifique a restauração em outro banco PostgreSQL antes de apagar qualquer dado. Compare as contagens de todas as tabelas, as credenciais e os hashes dos arquivos. Guarde os hashes atuais de senha do administrador e testers para reaplicá-los aos mesmos logins depois da nova carga; o `.env` pode conter apenas a senha inicial, anterior a uma troca feita pelo usuário.

Depois da verificação, recrie **somente** o banco de aplicação e a mídia privada da testbed. Preserve volumes de certificados/configuração do Caddy, arquivo `.env` e ambiente de aceitação. Não use `down -v` para essa atualização. Inicie a nova carga, reaplique as credenciais preservadas e confira novamente `--verify-only`, `verify_audit`, login, downloads e jobs. Se a substituição falhar, restaure o dump e a mídia do backup antes de reabrir o acesso.

Para restaurar um dump em um banco vazio, use `pg_restore --no-owner --no-privileges -U govtic -d govtic`, alimentado pelo arquivo via `podman exec -i`. Restaure também a mídia privada correspondente antes de iniciar web/worker.

## Operação

```sh
# Parar sem apagar dados, mídia ou certificados.
podman-compose --env-file deploy/testbed/testbed.env -f compose.testbed.yml down
```

E-mails saem apenas nos logs. Reserve `down -v` ao descarte completo deliberado da stack: ele também apaga os certificados e pode provocar limites de reemissão do Let's Encrypt.
