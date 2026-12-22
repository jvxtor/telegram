# Bot de vendas no Telegram — n8n + PostgreSQL + GladePay (PIX)

Um vendedor automático no Telegram. O cliente vê os planos, escolhe um e paga via PIX. Assim que a GladePay confirma o pagamento como `SETTLED`, ele recebe o link do grupo privado do plano que comprou. Quem para no meio recebe follow-ups automáticos, com desconto opcional.

Toda a lógica roda no **n8n**. O **PostgreSQL** é a única fonte de verdade: planos, preços, descontos, links, pedidos, cobranças, mensagens e configuração. Não há backend externo.

---

## Sumário

1. [Arquivos do projeto](#1-arquivos-do-projeto)
2. [Requisitos](#2-requisitos)
3. [Variáveis de ambiente do n8n](#3-variáveis-de-ambiente-do-n8n-obrigatórias)
4. [Executar o SQL](#4-executar-o-sql)
5. [Credenciais (Telegram, PostgreSQL, GladePay)](#5-credenciais)
6. [Importar os workflows](#6-importar-os-workflows)
7. [Configurar a GladePay e os webhooks](#7-configurar-a-gladepay-e-o-webhook)
8. [Configurar o Telegram](#8-configurar-o-telegram)
9. [Cadastrar os planos e os links dos grupos](#9-cadastrar-os-planos-e-os-links-dos-grupos)
10. [Configurar descontos e follow-ups](#10-configurar-descontos-e-follow-ups)
11. [Testar o fluxo completo](#11-testar-o-fluxo-completo)
12. [Como funciona (arquitetura)](#12-como-funciona)
13. [Limitações conhecidas](#13-limitações-conhecidas)
14. [Operação e consultas úteis](#14-operação-e-consultas-úteis)

---

## 1. Arquivos do projeto

| Arquivo | O que é |
|---|---|
| `database.sql` | Script completo do PostgreSQL: tabelas, constraints, índices, funções e configuração inicial |
| `workflow.json` | Os 7 workflows consolidados em um array (importável pelo CLI do n8n) |
| `workflows/*.json` | Os mesmos 7 workflows, um arquivo por workflow |
| `credentials.example.json` | Modelo das 3 credenciais para importar pelo CLI (sem segredos) |
| `docker-compose.yml`, `.env.example`, `docker/` | Opcional: sobe n8n + PostgreSQL já configurados |
| `tools/build_workflows.py` | Gerador dos JSON. Só é necessário se você for editar os workflows por código |

Os workflows:

| ID | Nome | Gatilho | Função |
|---|---|---|---|
| `vendasWf01BotTg0` | 01 - Bot Telegram | Telegram Trigger | `/start`, lista de planos, botões e ajuda |
| `vendasWf02Pix000` | 02 - Criar cobrança PIX | Chamado pelo 01 | Pedido, preço, desconto, GladePay, envio do PIX |
| `vendasWf03Webhk0` | 03 - Webhook GladePay | Webhook `POST /webhook/gladepay` | Assinatura, idempotência e aprovação |
| `vendasWf04Acesso` | 04 - Liberação de acesso | Chamado pelo 03 e pelo 06 | Envio do link do grupo, uma única vez |
| `vendasWf05Follow` | 05 - Follow-up | A cada 5 minutos | Recuperação de vendas abandonadas |
| `vendasWf06Concil` | 06 - Conciliação | A cada 5 minutos | Consulta status na GladePay e reenvia entregas pendentes |
| `vendasWf07Errors` | 07 - Erros e alertas | Error Trigger e chamadas internas | Registra em `error_logs` e avisa o administrador |

---

## 2. Requisitos

- **n8n 2.x.** Testado no **n8n 2.50.17** (imagem `docker.n8n.io/n8nio/n8n:2.50.17`). Versões anteriores não foram testadas.
- **PostgreSQL 13 ou superior** para os dados de vendas (usa `gen_random_uuid()` nativo). Testado no 16 e no 17. O n8n 2.50 recomenda **PostgreSQL 17+** para o próprio banco interno; o `docker-compose.yml` usa o 17.
- **URL pública HTTPS** para o n8n. O Telegram e a GladePay só entregam webhooks em HTTPS.
- **Um bot do Telegram** criado no [@BotFather](https://t.me/BotFather).
- **Conta GladePay ativa**, com uma API key de escopo **Completo**. Uma key "Somente leitura" não consegue criar cobranças.
- **Dois grupos (ou canais) privados no Telegram**, cada um com um link de convite `https://t.me/...`.

---

## 3. Variáveis de ambiente do n8n (obrigatórias)

| Variável | Valor | Por quê |
|---|---|---|
| `NODE_FUNCTION_ALLOW_BUILTIN` | `crypto` | O Code node calcula o HMAC SHA-256 do webhook com `require('crypto')` |
| `N8N_BLOCK_ENV_ACCESS_IN_NODE` | `false` | Permite ao Code node ler `$env.GLADEPAY_WEBHOOK_SECRET` |
| `GLADEPAY_WEBHOOK_SECRET` | segredo do painel | Segredo que valida a assinatura dos webhooks |
| `WEBHOOK_URL` | `https://seu-n8n/` | URL pública usada no registro do webhook do Telegram |
| `GENERIC_TIMEZONE` | `America/Sao_Paulo` | Horário dos agendamentos e das datas exibidas ao cliente |
| `N8N_ENCRYPTION_KEY` | valor fixo e secreto | Criptografa as credenciais. Não troque depois de criá-las |

Sem as duas primeiras variáveis, **todo webhook da GladePay é rejeitado com 401**, e o motivo fica em `error_logs`. Isso é proposital: o sistema falha fechado.

Com Docker, copie `.env.example` para `.env`, preencha e rode `docker compose up -d`. O compose já define tudo acima. Em um n8n que já existe, adicione as variáveis ao serviço e reinicie.

---

## 4. Executar o SQL

Rode em um banco **limpo**. O script inteiro roda em uma transação: ou cria tudo, ou não cria nada.

```bash
psql "postgresql://USUARIO:SENHA@HOST:5432/BANCO" -v ON_ERROR_STOP=1 -f database.sql
```

Com o `docker-compose.yml`, isso acontece sozinho na primeira subida do volume (`docker-entrypoint-initdb.d`). O compose também cria um banco separado, `n8n`, para os dados internos do n8n.

O script cria:

- **Tabelas:** `plans`, `customers`, `orders`, `payments`, `discounts`, `followup_settings`, `followup_templates`, `followup_messages`, `webhook_events`, `error_logs` e `app_settings`.
- **Funções de transição atômica:** `start_checkout`, `save_created_payment`, `apply_payment_status`, `claim_access_delivery`, `reserve_followup_discount`, `followup_candidates` e `followup_context`.
- **Configuração inicial:** `app_settings`, `followup_settings` e os templates de mensagens. Os planos **não** são inseridos (veja a [seção 9](#9-cadastrar-os-planos-e-os-links-dos-grupos)).

Depois de rodar o script, configure duas linhas de `app_settings`. O sistema não funciona sem elas:

```sql
-- URL pública do webhook do Workflow 03 (precisa ser HTTPS)
UPDATE app_settings SET value = 'https://SEU-N8N/webhook/gladepay' WHERE key = 'gladepay_callback_url';

-- chat_id do administrador, que recebe os alertas (veja a seção 8)
UPDATE app_settings SET value = '123456789' WHERE key = 'admin_telegram_chat_id';

-- opcional
UPDATE app_settings SET value = '1800' WHERE key = 'pix_expires_in_seconds'; -- 300 a 3600 (limite da GladePay)
```

---

## 5. Credenciais

Os workflows referenciam três credenciais por **nome e ID fixos**:

| Nome | Tipo no n8n | ID | Conteúdo |
|---|---|---|---|
| `Vendas PostgreSQL` | Postgres | `vendasPgCred0001` | host, porta, banco, usuário, senha, SSL |
| `Vendas Telegram Bot` | Telegram API | `vendasTgCred0001` | Access Token do BotFather. Base URL: `https://api.telegram.org` |
| `GladePay API Key` | Header Auth | `vendasGpCred0001` | Name: `Authorization`. Value: `Bearer gp_live_...` |

Nenhum segredo fica nos nodes nem nos arquivos versionados. O segredo do webhook fica na variável de ambiente `GLADEPAY_WEBHOOK_SECRET`.

### Opção A: pelo CLI (recomendada, mantém os IDs)

```bash
cp credentials.example.json credentials.local.json   # *.local.json está no .gitignore
# edite credentials.local.json e preencha os valores
docker compose cp credentials.local.json n8n:/tmp/credentials.json
docker compose exec n8n n8n import:credentials --input=/tmp/credentials.json
docker compose exec -u root n8n rm /tmp/credentials.json
shred -u credentials.local.json   # ou apague o arquivo com segurança
```

O n8n criptografa as credenciais com `N8N_ENCRYPTION_KEY` na importação.

### Opção B: pela interface

Em **Credentials → Add credential**, crie as três com **exatamente** os nomes da tabela acima. Depois de importar os workflows, abra cada node que mostre aviso de credencial e selecione a credencial correta. Isso acontece porque, na interface, o ID gerado é outro.

**PostgreSQL:** se o banco estiver em outro servidor, configure `ssl` conforme o provedor (por exemplo, `require`). Use um usuário com permissão de leitura e escrita apenas nesse banco.

---

## 6. Importar os workflows

### Opção A: pelo CLI (recomendada)

O CLI preserva os IDs, e os IDs são o que liga os workflows entre si: nodes "Run 0X" e "Error Workflow".

```bash
# com o docker-compose, a pasta workflows/ já está montada em /import/workflows
docker compose exec n8n n8n import:workflow --separate --input=/import/workflows

# alternativa equivalente, com o arquivo consolidado:
#   n8n import:workflow --input=/caminho/workflow.json

# publique (ative) todos. A ordem importa: sub-workflows primeiro.
for id in vendasWf07Errors vendasWf04Acesso vendasWf02Pix000 vendasWf03Webhk0 vendasWf01BotTg0 vendasWf05Follow vendasWf06Concil; do
  docker compose exec n8n n8n publish:workflow --id=$id
done
docker compose restart n8n
```

Faça isso **depois** de configurar as credenciais, porque o Telegram Trigger registra o webhook do bot no momento da publicação.

### Opção B: pela interface

A importação pela interface (**Import from file**) gera **IDs novos**. Depois de importar os 7 arquivos de `workflows/`, faça três ajustes:

1. Em cada node **"Run 02…", "Run 04…", "Run 07…"** (workflows 01, 02, 03, 04 e 06), selecione o workflow de destino pelo nome.
2. Em **Settings → Error Workflow** dos workflows 01 a 06, selecione **"07 - Tratamento de erros e alertas"**.
3. Selecione as credenciais nos nodes que mostrarem aviso e publique os 7 workflows.

---

## 7. Configurar a GladePay e o webhook

1. No painel da GladePay, em **Desenvolvedor → API**, crie a key de escopo **Completo**. Ela aparece uma única vez. Coloque-a na credencial `GladePay API Key` como `Bearer gp_live_...`.
2. Em **Desenvolvedor → Webhooks → "Enviados pro seu sistema"**, copie o **segredo** para `GLADEPAY_WEBHOOK_SECRET` e reinicie o n8n.
3. Configure `app_settings.gladepay_callback_url = https://SEU-N8N/webhook/gladepay`. Esse valor é enviado como `callbackUrl` em cada cobrança. Ele precisa ser HTTPS público: a GladePay recusa endereço `http`, privado ou com usuário e senha.
4. `app_settings.gladepay_base_url` já vem como `https://app.hubgladepay.com/v1`.

Como o sistema usa a API (conforme a documentação oficial da GladePay):

- **Criação:** `POST /v1/deposito` com `amountCents` (inteiro, em centavos), `reference` (única por cobrança, no formato `ord-<uuid do pedido>-<n>`), `callbackUrl`, `expiresInSeconds` e `description`. Repetir a mesma `reference` devolve a mesma transação. É isso que torna seguras as retentativas, inclusive na resposta ambígua **202**, que é repetida com a mesma referência.
- **Webhook:** `X-GladePay-Signature: t=<unix>,v1=<hex>`. O valor é `HMAC-SHA256(segredo, "<t>.<corpo bruto>")`, comparado em tempo constante e com janela de 300 s contra replay. O campo `amount` do webhook vem em **reais** e é convertido para centavos antes da conferência.
- **Conciliação:** `GET /v1/deposito/status?txId=<txId>`.
- **Limites padrão de uma conta nova:** depósito de R$ 1,00 a R$ 500,00 por operação; validade do PIX de 300 a 3600 s. Planos acima de R$ 500 exigem que a GladePay aumente o seu limite.

---

## 8. Configurar o Telegram

1. No @BotFather: `/newbot`. Copie o token para a credencial `Vendas Telegram Bot`.
2. Publique o Workflow 01. O Telegram Trigger chama `setWebhook` usando `WEBHOOK_URL`. **Um bot só tem um webhook:** não use o mesmo token em outro workflow nem em outra ferramenta que use webhook ou `getUpdates`.
3. **Descobrir o `admin_telegram_chat_id`:** com o workflow publicado, mande `/start` para o seu próprio bot e rode:
   ```sql
   SELECT telegram_id, first_name, username FROM customers ORDER BY created_at DESC LIMIT 5;
   ```
   Coloque o seu `telegram_id` em `app_settings.admin_telegram_chat_id`.
4. **Grupos privados:** crie os dois grupos e gere um link de convite em cada um (**Gerenciar grupo → Links de convite**). Para mais controle, ative "Pedir aprovação de administrador" no link (veja as [limitações](#13-limitações-conhecidas)).
5. Opcional: no BotFather, use `/setcommands` com `start - Ver planos` e `planos - Ver planos`.

---

## 9. Cadastrar os planos e os links dos grupos

Nomes, preços, benefícios e links ficam **somente** na tabela `plans`. Os workflows não têm nenhum valor fixo.

```sql
INSERT INTO plans (code, name, description, benefits, price_cents, promo_price_cents, group_invite_link, sort_order)
VALUES
  ('mensal', 'Plano Mensal',
   'Acesso por 30 dias ao grupo exclusivo.',
   '["Conteúdo diário", "Suporte prioritário"]',
   4990,  NULL,  'https://t.me/+LINK_DO_GRUPO_MENSAL', 1),
  ('anual', 'Plano Anual',
   'Acesso por 12 meses com o melhor custo-benefício.',
   '["Tudo do plano mensal", "2 meses grátis"]',
   49900, 39900, 'https://t.me/+LINK_DO_GRUPO_ANUAL', 2);
```

- `price_cents` é o preço original. `promo_price_cents` (opcional) é o preço promocional e precisa ser **menor** que o original. Quando existe, o bot mostra "De ~~R$ 499,00~~ por **R$ 399,00**" e cobra o promocional.
- `benefits` é um array JSON de textos.
- `group_invite_link` precisa começar com `https://t.me/`. Para trocar o link: `UPDATE plans SET group_invite_link = 'https://t.me/+NOVO' WHERE code = 'mensal';`
- Para desativar um plano: `UPDATE plans SET is_active = false WHERE code = 'anual';`. Ele some da lista, e pedidos pendentes desse plano não geram nova cobrança.
- A estrutura aceita mais planos no futuro: basta inserir uma linha. Cada plano ativo vira um cartão com o próprio botão.

Se um plano pago estiver **sem link**, o pedido fica `PAID` com `access_status = 'FAILED'`. O administrador recebe um alerta crítico, e o cliente recebe "pagamento confirmado, estamos finalizando a liberação". O bot **nunca** diz que o acesso foi liberado sem enviar o link. Quando o link for cadastrado, a conciliação reenvia em até cerca de 5 minutos.

---

## 10. Configurar descontos e follow-ups

### Descontos

```sql
-- 10% de desconto, no máximo 200 usos, válido até o fim do mês
INSERT INTO discounts (code, name, discount_type, discount_value, max_uses, valid_until)
VALUES ('recupera10', 'Recuperação 10%', 'PERCENTAGE', 10, 200, '2027-01-31 23:59:59-03');

-- desconto fixo de R$ 10,00
INSERT INTO discounts (code, name, discount_type, discount_value)
VALUES ('menos10', 'R$ 10 off', 'FIXED', 1000);
```

- `PERCENTAGE`: `discount_value` é um percentual inteiro de 1 a 100. `FIXED`: `discount_value` está em centavos.
- O valor final nunca fica abaixo de `app_settings.min_charge_cents` (padrão: 100, o mínimo da GladePay).
- `current_uses` é incrementado quando o desconto é **reservado** para um pedido, no envio do follow-up com desconto. Para desligar: `UPDATE discounts SET is_active = false WHERE code = 'recupera10';`

### Follow-ups (`followup_settings`, uma linha só)

| Campo | Padrão | Significado |
|---|---|---|
| `enabled` | `true` | Liga ou desliga todos os follow-ups |
| `first_followup_minutes` | 30 | Inatividade antes do 1º contato |
| `next_followup_minutes` | 720 | Intervalo entre as tentativas seguintes |
| `max_attempts` | 3 | Máximo de mensagens por pedido (ou por lead) |
| `enable_lead_followup` | `true` | Também recupera quem deu `/start` e não escolheu plano |
| `enable_discount` / `discount_id` | `false` / NULL | Liga o desconto de recuperação e indica qual desconto usar |
| `discount_from_attempt` | 2 | A partir de qual tentativa o desconto é oferecido |
| `discount_validity_minutes` | 1440 | Validade da oferta, limitada pelo `valid_until` do desconto |
| `allowed_start_time` / `allowed_end_time` | 09:00 / 21:00 | Janela de envio. Aceita janela que cruza a meia-noite (ex.: 20:00 → 02:00) |
| `timezone` | `America/Sao_Paulo` | Fuso da janela. Um fuso inválido é rejeitado |

```sql
UPDATE followup_settings
   SET enable_discount = true,
       discount_id = (SELECT id FROM discounts WHERE code = 'recupera10'),
       discount_from_attempt = 2
 WHERE id = 1;
```

**Mensagens** (`followup_templates`): o tipo `LEAD` é para quem não escolheu plano; `ORDER` é para pedido sem desconto; `ORDER_DISCOUNT` é para pedido com desconto reservado. Para a tentativa N, o sistema usa o template ativo com o maior `attempt_number` ≤ N. Os placeholders disponíveis são `{first_name}`, `{plan_name}`, `{original_price}`, `{final_price}` e `{discount_valid_until}`. O texto é enviado como texto simples: o HTML do template é escapado.

```sql
UPDATE followup_templates SET body = 'Oi, {first_name}! ...' WHERE message_type = 'ORDER' AND attempt_number = 1;
INSERT INTO followup_templates (message_type, attempt_number, body, button_text)
VALUES ('ORDER', 3, 'Última chamada para o plano {plan_name}!', '💳 Finalizar pagamento');
```

**Regras aplicadas pelo sistema:**

- Nunca envia para cliente com qualquer pedido pago ou estornado, nem para quem bloqueou o bot. O bloqueio é detectado automaticamente no envio.
- Respeita o limite de tentativas, o intervalo e a janela de horário.
- Cada tentativa é gravada em `followup_messages` **antes** do envio, com chave única por pedido e tentativa. Duas execuções simultâneas não enviam a mesma mensagem duas vezes.
- O desconto é reservado no máximo uma vez por pedido.
- Uma cobrança existente nunca muda de valor. O botão "🎁 Quero o desconto" gera uma **nova** cobrança com nova `reference`, e a anterior é marcada como substituída (`superseded_at`).
- Um cliente com vários pedidos pendentes recebe follow-up só do mais recente.

---

## 11. Testar o fluxo completo

Antes de testar com dinheiro real, cadastre um plano barato (por exemplo, `price_cents = 100`).

| # | Teste | Como fazer | Resultado esperado |
|---|---|---|---|
| 1–3 | Início e lista | Envie `/start` ao bot | Boas-vindas e um cartão por plano ativo. Uma linha criada em `customers` |
| 4–7 | Seleção e PIX | Toque em "Quero este plano" | Linhas em `orders` (PENDING_PAYMENT) e `payments` (CREATED). O bot envia o QR Code, o código copia-e-cola (toque para copiar) e as instruções |
| — | Clique duplo | Toque de novo no mesmo plano | O mesmo PIX é reenviado. Continua 1 pedido e 1 cobrança |
| 15 | Pendente não libera | Não pague; espere | Nenhum link enviado. `orders.status` continua PENDING_PAYMENT |
| 10–12 | Pagamento | Pague o PIX | Webhook recebido, `orders.status = PAID`, link do grupo **do plano comprado** enviado, `access_status = SENT` |
| 13 | Webhook duplicado | Painel GladePay → Webhooks → reenviar o evento | Resposta 200, nenhum segundo link. `webhook_events` não duplica |
| 16 | Webhook perdido | Pare o Workflow 03, pague outra cobrança e reative-o | Em até cerca de 5 min, o Workflow 06 consulta o status e entrega o link |
| 8 | Follow-up | Gere um PIX e não pague. Para testar rápido: `UPDATE followup_settings SET first_followup_minutes = 1;` | Mensagem de recuperação. Linha em `followup_messages` com status SENT |
| 9 | Desconto | Ative o desconto, com `discount_from_attempt = 1` | Mensagem "De R$ X por R$ Y". O botão gera uma nova cobrança com valor menor |
| 14 | Pedido pago sem follow-up | Depois de pagar, espere o próximo ciclo | Nenhuma mensagem nova para esse cliente |

Teste também a segurança do webhook. Todos estes casos devem responder **401** e gravar um `WARN` em `error_logs`:

```bash
curl -i -X POST https://SEU-N8N/webhook/gladepay -H 'Content-Type: application/json' \
     -H 'X-GladePay-Signature: t=1,v1=00' -d '{"id":"x","status":"SETTLED"}'
```

Consultas para acompanhar o teste:

```sql
SELECT o.status, o.access_status, o.final_amount_cents, p.reference, p.status AS pix_status, p.public_id
  FROM orders o JOIN payments p ON p.order_id = o.id ORDER BY p.created_at DESC LIMIT 10;
SELECT event_id, event_status, process_result, processed_at FROM webhook_events ORDER BY created_at DESC LIMIT 10;
SELECT severity, source, message, created_at FROM error_logs ORDER BY created_at DESC LIMIT 20;
```

---

## 12. Como funciona

### Estados

- **Pedido** (`orders.status`): `PENDING_PAYMENT → PAID`, e depois, opcionalmente, `→ REFUNDED`. O pedido só vira `PAID` com o status oficial **`SETTLED`**. `CREATED`, `PAID` (Pix recebido, ainda não liquidado), `EXPIRED`, `REJECTED`, `FAILED` e `REFUNDED` não liberam acesso.
- **Cobrança** (`payments.status`): o status oficial da GladePay, que só avança e nunca regride, mais dois estados locais: `CREATING` (chamada em andamento) e `ERROR` (falha na criação).
- **Entrega** (`orders.access_status`): `NOT_READY → PENDING → SENDING → SENT`. Em caso de falha, vira `FAILED` e é reenviada pela conciliação até 10 vezes em 7 dias.

### Garantias e onde elas estão

| Garantia | Mecanismo |
|---|---|
| Preço nunca vem do Telegram | O botão carrega só o UUID do plano ou do pedido. `start_checkout` recalcula o preço a partir de `plans` e `discounts` |
| Sem cobrança duplicada | Um pedido pendente por cliente e plano (índice único parcial); no máximo uma cobrança `CREATING` por pedido; reuso da cobrança vigente; `reference` idempotente na GladePay |
| Sem liberação duplicada | `apply_payment_status` e `claim_access_delivery` travam a linha do pedido (`FOR UPDATE`). Só quem vence a transição envia o link |
| Webhook autêntico | HMAC SHA-256 sobre o corpo **bruto**, comparação em tempo constante e janela de 300 s |
| Evento repetido | `UNIQUE (provider, event_id)` com `event_id = X-GladePay-Event`. Evento já processado é ignorado; evento gravado e não processado é reprocessado |
| Valor e referência conferidos | O webhook precisa bater com `payments.amount_cents` e `payments.reference`. Divergência gera alerta crítico e não libera |
| Link certo | O link vem do plano **do pedido pago** (JOIN no banco), nunca de dados da mensagem |
| Webhook perdido | O Workflow 06 consulta `GET /deposito/status` das cobranças abertas a cada 5 minutos |
| Concorrência entre workflows | O bot, o webhook e a conciliação usam as mesmas funções SQL com travas de linha e a mesma ordem de travamento (pedido, depois cobrança) |

As transições críticas ficam em funções PL/pgSQL no próprio PostgreSQL, para serem atômicas sob concorrência. A orquestração (o que enviar, quando chamar a GladePay, retentativas, alertas) fica no n8n.

### Pagamento de uma cobrança substituída

A GladePay não documenta um endpoint para cancelar depósito. Uma cobrança substituída (por exemplo, a de preço cheio, depois que o cliente pediu o desconto) **continua pagável**. Se ela for paga, o pedido é aprovado normalmente com o valor efetivamente pago. Se as duas forem pagas, a segunda gera o alerta `DUPLICATE_PAYMENT` para o administrador tratar o reembolso.

### Retentativas e timeouts

- **GladePay (criação):** timeout de 20 s. Falha de rede é repetida até 3 vezes pelo próprio node. HTTP 202, 429 e 5xx são repetidos até 3 vezes, com 4 s de espera, sempre com a mesma `reference`. Depois disso, o cliente recebe o botão "Tentar novamente" e o administrador recebe um alerta.
- **GladePay (status):** timeout de 15 s, em lotes de 10 por segundo (bem abaixo do limite de 600 por minuto).
- **Telegram:** 2 tentativas por envio.
- **PostgreSQL:** 3 tentativas nas consultas idempotentes.

### Erros e alertas

Os workflows 01 a 06 usam o 07 como Error Workflow. Alertas de negócio também vão para o 07: valor divergente, link ausente, pagamento duplicado, estorno e falha na GladePay. Tudo é gravado em `error_logs`, e severidades `WARN`, `ERROR` e `CRITICAL` são enviadas ao `admin_telegram_chat_id`. Tokens, API keys, `Bearer` e senhas são mascarados antes de gravar ou enviar. Webhooks rejeitados (assinatura inválida) só são gravados, sem notificar, para evitar spam.

---

## 13. Limitações conhecidas

- **Botão "copiar código":** o node Telegram do n8n não oferece o botão `copy_text` da Bot API. O código PIX é enviado como `<code>`, e no Telegram **um toque no código copia o texto**. A alternativa seria chamar a Bot API por HTTP Request com o token na URL, o que exporia o token nos logs de execução, por isso não foi feita.
- **Link de convite estático:** o comprador pode repassar o link. Para restringir, ative "Pedir aprovação" no link do grupo e aprove manualmente, ou evolua para links individuais (`createChatInviteLink` com `member_limit = 1`). O node Telegram nativo não oferece essa operação.
- **Estorno:** um `REFUNDED` marca o pedido como estornado e alerta o administrador. A remoção do usuário do grupo é manual.
- **Segredo do webhook do Telegram:** o n8n deriva o `secret_token` do Telegram Trigger dos IDs do workflow e do node, que estão nestes JSON. Quem tiver os arquivos pode forjar *updates* do Telegram. Isso não libera acesso, porque a liberação só vem da GladePay, mas permitiria fazer o bot enviar mensagens. Mantenha os JSON privados.
- **Webhooks da GladePay são "best effort":** 3 tentativas em cerca de 3 s. A conciliação do Workflow 06 é a rede de segurança.
- **"Última interação":** `customers.last_interaction_at` registra só ações **do usuário**. O envio de follow-up é registrado em `customers.last_contacted_at` e em `followup_messages.sent_at`, para não mascarar a inatividade do cliente.
- **Erro em sub-workflow:** um erro não tratado no Workflow 02 gera dois alertas, um do 02 e outro do 01, que o chamou.

---

## 14. Operação e consultas úteis

```sql
-- vendas pagas hoje
SELECT pl.name, count(*), sum(o.final_amount_cents) / 100.0 AS total_reais
  FROM orders o JOIN plans pl ON pl.id = o.plan_id
 WHERE o.status = 'PAID' AND o.paid_at >= date_trunc('day', now())
 GROUP BY pl.name;

-- pagos sem link entregue (deveria estar vazio)
SELECT o.id, o.access_status, o.access_last_error, o.access_attempts
  FROM orders o WHERE o.status = 'PAID' AND o.access_status <> 'SENT';

-- reenviar o link de um pedido manualmente: volte o estado da entrega
-- e a conciliação reenvia em até ~10 min
UPDATE orders SET access_status = 'PENDING', access_attempts = 0 WHERE id = 'UUID_DO_PEDIDO';

-- conversão dos follow-ups
SELECT f.message_type, count(*) AS enviados,
       count(*) FILTER (WHERE o.status = 'PAID') AS convertidos
  FROM followup_messages f LEFT JOIN orders o ON o.id = f.order_id
 WHERE f.status = 'SENT' GROUP BY 1;
```

### Editar os workflows

Edite direto no n8n ou, se preferir manter por código, altere `tools/build_workflows.py` e rode `python tools/build_workflows.py` para regenerar `workflows/` e `workflow.json`.
