# Agente de IA da Maria Brasileira no Aspa (protótipo)

Protótipo do agente que atende os clientes no WhatsApp pelo step "Agente de IA" do Aspa.
Ainda **não está ligado a nenhum número**: só roda em teste, com conversas simuladas.

## Como funciona

1. O cliente escreve no WhatsApp. O Aspa chama `POST /aspa?token=...` com a mensagem, o telefone e o `context`.
2. O agente monta a conversa a partir do `context`, lê o `contexto.md` (regras, serviços, área, preços) e pede ao Claude uma decisão em JSON: mensagens para o cliente, destino e dados do pedido.
3. Responde ao Aspa na mesma requisição: `context` atualizado, `messages` e, quando precisa de uma pessoa, `variable`.

Destinos (`variable`): `orcamento`, `reclamacao`, `cancelamento`, `financeiro`, `rh`, `humano`, `fora_area`.
Cada um precisa de um caminho na automação do Aspa, depois do step do agente.

Proteções:
- Qualquer falha (Claude fora do ar, demora, resposta estranha) devolve um aviso educado e `variable: humano`, para ninguém ficar sem resposta.
- Áudio ainda não é transcrito: o agente pede para o cliente escrever.
- Máximo de 3 mensagens por vez; histórico guardado de até 30 mensagens.
- `AGENTE_LIGADO=0` desliga o agente na hora: tudo vai direto para a equipe.
- A URL exige um token (`AGENTE_TOKEN`), enviado pelo Aspa no header `Authorization: Bearer <token>`.
- `AGENTE_MODO=eco` liga um modo de teste sem IA (responde "Teste N: recebi ..." e transfere se o cliente escrever "humano"), para validar a integração com o Aspa antes de ter a chave da Anthropic.

## Arquivos

| Arquivo | O que é |
|---|---|
| `agente.py` | Lógica do agente e regras de transferência |
| `servidor.py` | Servidor HTTP que o Aspa chama |
| `contexto.md` | O que o agente sabe. Atualizar quando a Parte B do documento de contexto for preenchida |
| `simular.py` | Conversa de teste no terminal, imitando o Aspa |
| `tests/` | Testes do contrato com o Aspa (não chamam o Claude) |

## Rodar

```bash
pip install -r requirements.txt
pytest -q tests                        # testes, sem custo
ant auth login   # ou defina ANTHROPIC_API_KEY
python simular.py                      # conversa de teste (usa a API, tem custo pequeno)
AGENTE_TOKEN=um-segredo uvicorn servidor:app --port 8080
```

Configurações (variáveis de ambiente): `AGENTE_MODELO` (padrão `claude-sonnet-5-5`; `claude-opus-5-5` como alternativa), `AGENTE_ESFORCO` (padrão `medium`), `AGENTE_TEMPO_MAXIMO_S` (padrão 25), `AGENTE_CONTEXTO` (caminho do contexto), `AGENTE_TOKEN`, `AGENTE_LIGADO`.

O agente usa o recurso de fallback do servidor da Anthropic (`fallbacks: "default"`): se o modelo principal recusar uma resposta, outro modelo responde na mesma chamada.

## Publicar (Railway)

1. Conta no Railway, plano Hobby (US$ 5/mês com US$ 5 de uso incluso; o serviço fica sempre ligado).
2. New Project > Deploy from GitHub repo > escolher o repositório do agente. O `Procfile` já diz como iniciar.
3. Em Variables: `AGENTE_TOKEN` (um segredo longo e aleatório), `AGENTE_MODO=eco` para o primeiro teste. Depois `AGENTE_MODO=ia` e `ANTHROPIC_API_KEY`.
4. Settings > Networking > Generate Domain. A URL para o Aspa é `https://<domínio>/aspa`, com header `Authorization: Bearer <AGENTE_TOKEN>`.
5. Conferir `https://<domínio>/saude`.

## Área de atendimento pelo CEP

`area.py` confere o CEP que o cliente digitar: Contagem é toda nossa; em BH, o CEP
vira coordenada (BrasilAPI) e é testado contra os polígonos do mapa da rede em
`areas.kml` (recorte da Grande BH do mapa oficial da rede "Mapas - Unidades").
"Centro, Belo Horizonte, MG" e "Contagem, MG" = nossos; "Belvedere, Belo Horizonte, MG"
= a equipe confere (aguardando decisão); outro polígono = outra unidade; fora de tudo
= neutro (atendemos). Sem coordenada, usa a lista de bairros; sem nada, a equipe
confere. Para mudar sem mexer no código: variáveis `AGENTE_AREAS_NOSSAS` e
`AGENTE_AREAS_CONFERIR` (nomes separados por "|").

## Reenvio de boleto, Pix e nota fiscal (Asaas)

`asaas.py` lê cobranças e notas fiscais no Asaas (só GET) para o agente reenviar a segunda via
ou o PDF da nota fiscal (últimas 5 notas autorizadas).
O cliente manda o CPF ou CNPJ do cadastro; o agente só mostra cobranças se o
telefone do WhatsApp bater com o celular ou telefone do cliente no Asaas. Se não
bater, ou o Asaas falhar, vai para `financeiro` sem dizer se o CPF é cliente.
O link do boleto, a linha digitável e o Pix copia e cola vêm direto do Asaas e vão
em mensagens separadas (o modelo nunca escreve o código). CPF fica mascarado no histórico.

Variáveis: `ASAAS_API_KEY` (chave só de leitura de Cobranças, Clientes e Notas fiscais;
sem a permissão de notas, as notas vão para o financeiro e o resto funciona) e
`ASAAS_AMBIENTE` (`sandbox`, padrão, ou `producao`). Sem chave, ou com chave de
outro ambiente, fica desligado e boleto vai para o financeiro como antes.

## Registro das conversas (Postgres)

Com `DATABASE_URL` configurada (Railway: botão "+ New" > Database > PostgreSQL, depois
ligar a variável ao serviço), cada mensagem do cliente e do agente fica gravada nas
tabelas `conversas` e `mensagens`, em segundo plano, sem atrasar a resposta.
Painel: `/conversas` no navegador, com a senha da variável `PAINEL_SENHA`.

## Falta para o piloto

1. Respostas do Aspa: tempo limite da chamada, mensagens em sequência, como o atendente vê o resumo.
2. Parte B do contexto (preços, pagamento, cancelamento, notas fiscais).
3. Hospedagem sempre ligada com HTTPS (ex.: Cloud Run, Railway, Render) e chave da API da Anthropic.
4. Transcrição de áudio.
5. Rodada de conversas simuladas com a equipe antes de ligar para clientes reais.

## Áudio (transcrição)
Desligado sem chave. No Railway: `TRANSCRICAO_CHAVE` (Groq `gsk_...` ou OpenAI `sk-...`) e, se for OpenAI, `TRANSCRICAO_PROVEDOR=openai`. Groq usa whisper-large-v3-turbo; OpenAI usa gpt-4o-mini-transcribe. Se a transcrição falhar, o agente pede para o cliente escrever.

## Leitor do Conexão (pasta `leitor/`, serviço separado)

Lê o Conexão **só para consulta**, com travas: toda requisição que não seja GET é cancelada
no próprio navegador (só o POST do login passa, durante o login), service workers bloqueados,
lista fechada de telas e textos de ação (Salvar, Excluir, Ganhei...) recusados.

Fase 1 (atual): **modo descoberta**. Entra, passa por Atendimentos (Programados, Previstos,
Pendentes), Profissionais (ficha + Disponibilidade) e Clientes (ficha + Locais de atendimento)
e grava no Postgres (`conexao_descoberta`) só o FORMATO das respostas da API, sem valores.

No Railway: novo serviço a partir deste repositório, branch `leitor-conexao`, Root Directory
`leitor` (usa o Dockerfile da pasta). Variáveis: `CONEXAO_USUARIO`, `CONEXAO_SENHA`,
`DATABASE_URL` (referência ao Postgres) e `PAINEL_SENHA`. Gere um domínio público e abra
`/descoberta` (qualquer usuário + PAINEL_SENHA) para ver o resultado.

Fase 2 (padrão, `CONEXAO_MODO=sincronizar`): copia para o Postgres, só com GET na API do Conexão:
- `conexao_agenda`: atendimentos de hoje até +30 dias das abas Programados, Previstos e Pendentes.
  De hora em hora das 7h às 20h (Brasília), todos os dias; nada de 20h às 7h (pedido do Dé).
- `conexao_profissionais` (disponibilidade semanal, ausências, preferência, habilidades, fumante,
  medo de animais, bairro/cidade, observações) e `conexao_clientes` (telefones, tipo, aceita
  fumante, animais, locais de atendimento): carga completa toda madrugada às 3h (e logo ao subir,
  se não houver carga do dia).
- `conexao_turnos` (id → Manhã/Tarde/...) e `conexao_execucoes` (histórico das rotinas).
- Nunca grava CPF/CNPJ, e-mail, nascimento, dados bancários, telefone/CSAT da profissional,
  alergias, remuneração nem coordenadas.
- `GET /cliente?telefone=...` com `Authorization: Bearer LEITOR_TOKEN`: consulta pontual de um
  cliente novo do dia (até 10 s); responde só `encontrado` e grava em `conexao_clientes`.
- `/saude` e `/resumo` mostram só contagens e horários das rotinas.
Variáveis opcionais: `CONEXAO_HORA_CARGA` (3), `CONEXAO_MIN_AGENDA` (60), `CONEXAO_MIN_AGENDA_FORA` (60),
`CONEXAO_DIAS_AGENDA` (30), `LEITOR_TOKEN`.

## Reativação de clientes (11/12)

Lembrete para quem não tem atendimento há X dias, no estilo "seu último atendimento foi em ...".

- **Leitor** (`leitor/reativacao.py`): com `REATIVACAO=1`, 1x por dia a partir das `REATIVACAO_HORA` (21h) lê só os
  atendimentos do dia de `REATIVACAO_DIAS` atrás (45) e, para cada cliente, 1 consulta: tem algo depois? Também
  volta `REATIVACAO_RETRO_POR_NOITE` (5) dias por noite até `REATIVACAO_JANELA` (180). `REATIVACAO_STATUS` (vazio)
  limita os status do atendimento. Teste de 1 dia: `/tentar-reativacao?data=AAAA-MM-DD` (PAINEL_SENHA).
- **Agente**: painel `/reativacao` (PAINEL_SENHA) para aprovar/descartar; `/reativacao.csv` com os aprovados
  (telefone; nome; data; unidade) para a campanha do Aspa; "Marcar como enviados" (volta à lista após 90 dias).
  Botão "Não quero receber" do modelo tira o cliente para sempre (`reativacao_optout`), sem chamar a IA.
- Nada é enviado pelo código: o disparo é feito no Aspa com o modelo aprovado.

## Instagram pela API oficial do Meta

`instagram.py` lê das contas da Maria Brasileira posts, comentários com respostas, métricas por post e por dia e o público
(cidade, idade, gênero), e guarda no Postgres (tabelas `ig_*`), com histórico além dos 30 dias do Windsor. Única escrita: `POST /instagram/responder` (Bearer PAINEL_SENHA,
JSON `{conta, comentario_id, mensagem}`) responde um comentário de 1º nível, uma vez só. `GET /instagram/pendentes`
(sem senha, só comentários públicos sem resposta; `?atualizar=1` coleta antes, no máximo a cada 5 min) serve a rotina das 21h57.

- Variáveis: `IG_TOKEN_CONTAGEM`, `IG_TOKEN_BH` (token de 60 dias do app do Meta, Instagram > Configuração da API, com
  `instagram_business_basic`, `instagram_business_manage_comments`, `instagram_business_manage_insights`).
  O serviço renova o token a cada 7 dias e guarda o renovado em `ig_tokens`; colar um token novo na variável passa a valer.
  `IG_MIN_COLETA` (60; 0 desliga), `IG_API_VERSAO` (v26.0).
- Telas: `/instagram` (senha do painel) e linha "Instagram (API do Meta)" no `/status`.
- Rotinas: `GET /instagram/dados?dias=30[&conta=contagem|bh][&atualizar=1]` com `Authorization: Bearer <PAINEL_SENHA>`.
  Comentário pendente = `pai_id` nulo, `nosso` falso e `respondido` falso.
