-- =============================================================================
-- Bot de vendas Telegram + n8n + GladePay (PIX)
-- Script de inicialização do PostgreSQL (13+; testado em 16).
--
-- Execute em um banco LIMPO:
--   psql "postgresql://USUARIO@HOST:5432/BANCO" -v ON_ERROR_STOP=1 -f database.sql
--
-- O script inteiro roda em uma única transação: ou tudo é criado, ou nada.
-- Não contém credenciais. Os planos ficam para cadastro posterior (ver README).
-- =============================================================================

BEGIN;

-- gen_random_uuid() é nativo a partir do PostgreSQL 13.

-- -----------------------------------------------------------------------------
-- Utilitário: manter updated_at
-- -----------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION set_updated_at() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  NEW.updated_at := now();
  RETURN NEW;
END;
$$;

-- -----------------------------------------------------------------------------
-- app_settings: configuração não sensível editável sem mexer no workflow.
-- NUNCA coloque tokens, senhas ou API keys aqui.
-- -----------------------------------------------------------------------------
CREATE TABLE app_settings (
  key         text PRIMARY KEY,
  value       text,
  description text NOT NULL DEFAULT '',
  updated_at  timestamptz NOT NULL DEFAULT now()
);
CREATE TRIGGER trg_app_settings_updated BEFORE UPDATE ON app_settings
  FOR EACH ROW EXECUTE FUNCTION set_updated_at();

-- -----------------------------------------------------------------------------
-- plans
-- -----------------------------------------------------------------------------
CREATE TABLE plans (
  id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  code               text NOT NULL UNIQUE CHECK (code ~ '^[a-z0-9_-]{2,32}$'),
  name               text NOT NULL CHECK (length(btrim(name)) > 0),
  description        text NOT NULL DEFAULT '',
  benefits           jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(benefits) = 'array'),
  price_cents        integer NOT NULL CHECK (price_cents > 0),
  promo_price_cents  integer CHECK (promo_price_cents IS NULL OR (promo_price_cents > 0 AND promo_price_cents < price_cents)),
  group_invite_link  text CHECK (group_invite_link IS NULL OR group_invite_link ~ '^https://t\.me/\S+$'),
  sort_order         integer NOT NULL DEFAULT 0,
  is_active          boolean NOT NULL DEFAULT true,
  created_at         timestamptz NOT NULL DEFAULT now(),
  updated_at         timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX idx_plans_active_sort ON plans (sort_order, created_at) WHERE is_active;
CREATE TRIGGER trg_plans_updated BEFORE UPDATE ON plans
  FOR EACH ROW EXECUTE FUNCTION set_updated_at();

-- -----------------------------------------------------------------------------
-- customers
-- -----------------------------------------------------------------------------
CREATE TABLE customers (
  id                   uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  telegram_id          bigint NOT NULL UNIQUE,
  chat_id              bigint NOT NULL,
  username             text,
  first_name           text,
  last_name            text,
  language_code        text,
  is_blocked           boolean NOT NULL DEFAULT false,  -- usuário bloqueou o bot
  blocked_at           timestamptz,
  first_contact_at     timestamptz NOT NULL DEFAULT now(),
  last_interaction_at  timestamptz NOT NULL DEFAULT now(),  -- última ação DO USUÁRIO
  last_contacted_at    timestamptz,                         -- último follow-up enviado PELO BOT
  created_at           timestamptz NOT NULL DEFAULT now(),
  updated_at           timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX idx_customers_last_interaction ON customers (last_interaction_at) WHERE NOT is_blocked;
CREATE TRIGGER trg_customers_updated BEFORE UPDATE ON customers
  FOR EACH ROW EXECUTE FUNCTION set_updated_at();

-- -----------------------------------------------------------------------------
-- discounts
--   FIXED      -> discount_value em centavos
--   PERCENTAGE -> discount_value em pontos percentuais inteiros (1..100)
-- current_uses é incrementado quando o desconto é RESERVADO para um pedido.
-- -----------------------------------------------------------------------------
CREATE TABLE discounts (
  id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  code            text NOT NULL UNIQUE CHECK (code ~ '^[a-z0-9_-]{2,32}$'),
  name            text NOT NULL,
  discount_type   text NOT NULL CHECK (discount_type IN ('FIXED', 'PERCENTAGE')),
  discount_value  integer NOT NULL CHECK (discount_value > 0),
  is_active       boolean NOT NULL DEFAULT true,
  valid_from      timestamptz,
  valid_until     timestamptz,
  max_uses        integer CHECK (max_uses IS NULL OR max_uses > 0),
  current_uses    integer NOT NULL DEFAULT 0 CHECK (current_uses >= 0),
  created_at      timestamptz NOT NULL DEFAULT now(),
  updated_at      timestamptz NOT NULL DEFAULT now(),
  CHECK (discount_type <> 'PERCENTAGE' OR discount_value BETWEEN 1 AND 100),
  CHECK (max_uses IS NULL OR current_uses <= max_uses),
  CHECK (valid_from IS NULL OR valid_until IS NULL OR valid_from < valid_until)
);
CREATE TRIGGER trg_discounts_updated BEFORE UPDATE ON discounts
  FOR EACH ROW EXECUTE FUNCTION set_updated_at();

-- -----------------------------------------------------------------------------
-- orders
--   status: PENDING_PAYMENT | PAID | REFUNDED | CANCELLED
--   access_status: NOT_READY | PENDING | SENDING | SENT | FAILED
--   Valores sempre calculados no banco a partir de plans/discounts.
-- -----------------------------------------------------------------------------
CREATE TABLE orders (
  id                      uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  customer_id             uuid NOT NULL REFERENCES customers(id) ON DELETE RESTRICT,
  plan_id                 uuid NOT NULL REFERENCES plans(id) ON DELETE RESTRICT,
  original_amount_cents   integer NOT NULL CHECK (original_amount_cents > 0),
  discount_amount_cents   integer NOT NULL DEFAULT 0 CHECK (discount_amount_cents >= 0),
  final_amount_cents      integer NOT NULL CHECK (final_amount_cents > 0),
  status                  text NOT NULL DEFAULT 'PENDING_PAYMENT'
                          CHECK (status IN ('PENDING_PAYMENT', 'PAID', 'REFUNDED', 'CANCELLED')),
  -- desconto de recuperação (no máximo um por pedido)
  discount_id             uuid REFERENCES discounts(id) ON DELETE RESTRICT,
  discount_offered_at     timestamptz,
  discount_expires_at     timestamptz,
  -- cobrança atual (a mais recente gerada para o pedido)
  payment_transaction_id  text,
  payment_reference       text,
  payment_seq             integer NOT NULL DEFAULT 0,
  -- pagamento / entrega
  paid_payment_id         uuid,
  paid_at                 timestamptz,
  access_status           text NOT NULL DEFAULT 'NOT_READY'
                          CHECK (access_status IN ('NOT_READY', 'PENDING', 'SENDING', 'SENT', 'FAILED')),
  access_claimed_at       timestamptz,
  access_sent_at          timestamptz,
  access_attempts         integer NOT NULL DEFAULT 0,
  access_last_error       text,
  last_activity_at        timestamptz NOT NULL DEFAULT now(),
  created_at              timestamptz NOT NULL DEFAULT now(),
  updated_at              timestamptz NOT NULL DEFAULT now(),
  CHECK (final_amount_cents = original_amount_cents - discount_amount_cents),
  CHECK ((discount_id IS NULL) = (discount_offered_at IS NULL)),
  CHECK (status <> 'PAID' OR (paid_at IS NOT NULL AND paid_payment_id IS NOT NULL))
);
-- Um único pedido pendente por cliente e plano: cliques repetidos reutilizam o pedido.
CREATE UNIQUE INDEX uq_orders_one_pending_per_plan ON orders (customer_id, plan_id) WHERE status = 'PENDING_PAYMENT';
CREATE INDEX idx_orders_customer ON orders (customer_id);
CREATE INDEX idx_orders_plan ON orders (plan_id);
CREATE INDEX idx_orders_pending_activity ON orders (last_activity_at) WHERE status = 'PENDING_PAYMENT';
CREATE INDEX idx_orders_access_retry ON orders (updated_at)
  WHERE status = 'PAID' AND access_status IN ('PENDING', 'SENDING', 'FAILED');
CREATE INDEX idx_orders_customer_paid ON orders (customer_id) WHERE status = 'PAID';
CREATE TRIGGER trg_orders_updated BEFORE UPDATE ON orders
  FOR EACH ROW EXECUTE FUNCTION set_updated_at();

-- -----------------------------------------------------------------------------
-- payments (cobranças PIX na GladePay)
--   status: status oficial da GladePay (CREATED, PAID, SETTLED, EXPIRED,
--           REFUNDED, PARTIALLY_REFUNDED, REJECTED, FAILED) mais dois estados
--           locais: CREATING (chamada em andamento) e ERROR (criação falhou).
--   superseded_at: cobrança substituída localmente (ex.: nova cobrança com
--           desconto). A GladePay não documenta cancelamento de depósito, então
--           uma cobrança substituída AINDA pode ser paga e continua válida.
-- -----------------------------------------------------------------------------
CREATE TABLE payments (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  order_id         uuid NOT NULL REFERENCES orders(id) ON DELETE RESTRICT,
  provider         text NOT NULL DEFAULT 'GLADEPAY',
  reference        text NOT NULL UNIQUE CHECK (length(reference) BETWEEN 1 AND 140),
  transaction_id   text UNIQUE,   -- txId
  public_id        text UNIQUE,   -- publicId (é o "id" do webhook)
  amount_cents     integer NOT NULL CHECK (amount_cents > 0),
  pix_code         text,          -- qrCodeText (copia e cola)
  qr_code_url      text,
  checkout_url     text,
  status           text NOT NULL DEFAULT 'CREATING'
                   CHECK (status IN ('CREATING', 'ERROR', 'CREATED', 'PAID', 'SETTLED', 'EXPIRED',
                                     'REFUNDED', 'PARTIALLY_REFUNDED', 'REJECTED', 'FAILED')),
  superseded_at    timestamptz,
  expires_at       timestamptz,
  settled_at       timestamptz,
  last_checked_at  timestamptz,
  check_count      integer NOT NULL DEFAULT 0,
  http_status      integer,
  error_message    text,
  created_at       timestamptz NOT NULL DEFAULT now(),
  updated_at       timestamptz NOT NULL DEFAULT now()
);
-- No máximo uma criação em andamento por pedido (evita cobrança duplicada em clique duplo).
CREATE UNIQUE INDEX uq_payments_one_creating_per_order ON payments (order_id) WHERE status = 'CREATING';
CREATE INDEX idx_payments_order ON payments (order_id, created_at DESC);
CREATE INDEX idx_payments_reconcile ON payments (last_checked_at NULLS FIRST)
  WHERE status IN ('CREATED', 'PAID', 'ERROR', 'CREATING');
CREATE TRIGGER trg_payments_updated BEFORE UPDATE ON payments
  FOR EACH ROW EXECUTE FUNCTION set_updated_at();

ALTER TABLE orders ADD CONSTRAINT fk_orders_paid_payment
  FOREIGN KEY (paid_payment_id) REFERENCES payments(id) ON DELETE RESTRICT;

-- -----------------------------------------------------------------------------
-- followup_settings (linha única, id = 1)
-- -----------------------------------------------------------------------------
CREATE TABLE followup_settings (
  id                          smallint PRIMARY KEY DEFAULT 1 CHECK (id = 1),
  enabled                     boolean NOT NULL DEFAULT true,
  first_followup_minutes      integer NOT NULL DEFAULT 30 CHECK (first_followup_minutes > 0),
  next_followup_minutes       integer NOT NULL DEFAULT 720 CHECK (next_followup_minutes > 0),
  max_attempts                integer NOT NULL DEFAULT 3 CHECK (max_attempts BETWEEN 0 AND 20),
  enable_lead_followup        boolean NOT NULL DEFAULT true,   -- quem deu /start e não escolheu plano
  enable_discount             boolean NOT NULL DEFAULT false,
  discount_id                 uuid REFERENCES discounts(id) ON DELETE SET NULL,
  discount_from_attempt       integer NOT NULL DEFAULT 2 CHECK (discount_from_attempt >= 1),
  discount_validity_minutes   integer NOT NULL DEFAULT 1440 CHECK (discount_validity_minutes > 0),
  allowed_start_time          time NOT NULL DEFAULT '09:00',
  allowed_end_time            time NOT NULL DEFAULT '21:00',
  timezone                    text NOT NULL DEFAULT 'America/Sao_Paulo',
  batch_size                  integer NOT NULL DEFAULT 50 CHECK (batch_size BETWEEN 1 AND 500),
  created_at                  timestamptz NOT NULL DEFAULT now(),
  updated_at                  timestamptz NOT NULL DEFAULT now(),
  CHECK (allowed_start_time <> allowed_end_time)
);
CREATE TRIGGER trg_followup_settings_updated BEFORE UPDATE ON followup_settings
  FOR EACH ROW EXECUTE FUNCTION set_updated_at();

-- Rejeita fuso horário inválido (ex.: 'America/Sao_Paul').
CREATE OR REPLACE FUNCTION validate_followup_timezone() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_timezone_names WHERE name = NEW.timezone) THEN
    RAISE EXCEPTION 'followup_settings.timezone inválido: %', NEW.timezone;
  END IF;
  RETURN NEW;
END;
$$;
CREATE TRIGGER trg_followup_settings_tz BEFORE INSERT OR UPDATE OF timezone ON followup_settings
  FOR EACH ROW EXECUTE FUNCTION validate_followup_timezone();

-- -----------------------------------------------------------------------------
-- followup_templates: mensagens de recuperação configuráveis.
--   message_type: LEAD (sem pedido), ORDER (pedido sem desconto),
--                 ORDER_DISCOUNT (pedido com desconto reservado)
--   Para a tentativa N usa o template ativo com o maior attempt_number <= N.
--   Placeholders: {first_name} {plan_name} {original_price} {final_price}
--                 {discount_valid_until}
-- -----------------------------------------------------------------------------
CREATE TABLE followup_templates (
  id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  message_type    text NOT NULL CHECK (message_type IN ('LEAD', 'ORDER', 'ORDER_DISCOUNT')),
  attempt_number  integer NOT NULL CHECK (attempt_number >= 1),
  body            text NOT NULL CHECK (length(btrim(body)) > 0),
  button_text     text NOT NULL CHECK (length(btrim(button_text)) > 0),
  is_active       boolean NOT NULL DEFAULT true,
  created_at      timestamptz NOT NULL DEFAULT now(),
  updated_at      timestamptz NOT NULL DEFAULT now(),
  UNIQUE (message_type, attempt_number)
);
CREATE TRIGGER trg_followup_templates_updated BEFORE UPDATE ON followup_templates
  FOR EACH ROW EXECUTE FUNCTION set_updated_at();

-- -----------------------------------------------------------------------------
-- followup_messages: histórico. A linha é criada ANTES do envio (status
-- SENDING) e a unicidade impede mensagens duplicadas em execuções concorrentes.
-- -----------------------------------------------------------------------------
CREATE TABLE followup_messages (
  id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  customer_id     uuid NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
  order_id        uuid REFERENCES orders(id) ON DELETE CASCADE,
  attempt_number  integer NOT NULL CHECK (attempt_number >= 1),
  message         text NOT NULL DEFAULT '',
  message_type    text NOT NULL CHECK (message_type IN ('LEAD', 'ORDER', 'ORDER_DISCOUNT')),
  discount_id     uuid REFERENCES discounts(id) ON DELETE SET NULL,
  sent_at         timestamptz,
  status          text NOT NULL DEFAULT 'SENDING' CHECK (status IN ('SENDING', 'SENT', 'FAILED')),
  error_message   text,
  created_at      timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX uq_followup_order_attempt ON followup_messages (order_id, attempt_number) WHERE order_id IS NOT NULL;
CREATE UNIQUE INDEX uq_followup_lead_attempt ON followup_messages (customer_id, attempt_number) WHERE order_id IS NULL;
CREATE INDEX idx_followup_customer ON followup_messages (customer_id, created_at DESC);

-- -----------------------------------------------------------------------------
-- webhook_events: todo webhook com assinatura válida é gravado antes de
-- responder 200. event_id = cabeçalho X-GladePay-Event ("txId:STATUS").
-- -----------------------------------------------------------------------------
CREATE TABLE webhook_events (
  id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  provider        text NOT NULL DEFAULT 'GLADEPAY',
  event_id        text NOT NULL,
  transaction_id  text,          -- publicId recebido no campo "id"
  event_status    text,
  payload         jsonb NOT NULL,
  processed_at    timestamptz,
  process_result  text,
  created_at      timestamptz NOT NULL DEFAULT now(),
  UNIQUE (provider, event_id)
);
CREATE INDEX idx_webhook_events_tx ON webhook_events (transaction_id);
CREATE INDEX idx_webhook_events_unprocessed ON webhook_events (created_at) WHERE processed_at IS NULL;

-- -----------------------------------------------------------------------------
-- error_logs: falhas de workflow e alertas de negócio para o administrador.
-- -----------------------------------------------------------------------------
CREATE TABLE error_logs (
  id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  severity        text NOT NULL DEFAULT 'ERROR' CHECK (severity IN ('INFO', 'WARN', 'ERROR', 'CRITICAL')),
  source          text NOT NULL,
  workflow_name   text,
  execution_id    text,
  node_name       text,
  message         text NOT NULL,
  context         jsonb NOT NULL DEFAULT '{}'::jsonb,
  notified_at     timestamptz,
  created_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX idx_error_logs_created ON error_logs (created_at DESC);

-- =============================================================================
-- Funções de regra de preço e transições atômicas.
-- O n8n orquestra; estas funções garantem atomicidade e travas de linha
-- (SELECT ... FOR UPDATE) quando webhook, conciliação e bot rodam ao mesmo tempo.
-- =============================================================================

-- Preço efetivo do plano (promocional quando existir).
CREATE OR REPLACE FUNCTION plan_base_price(p plans) RETURNS integer
LANGUAGE sql IMMUTABLE AS $$
  SELECT COALESCE(p.promo_price_cents, p.price_cents);
$$;

-- Valor do desconto para um preço base. Nunca deixa o final abaixo do mínimo.
CREATE OR REPLACE FUNCTION discount_amount_for(p_base integer, p_type text, p_value integer, p_min_final integer)
RETURNS integer
LANGUAGE sql IMMUTABLE AS $$
  SELECT GREATEST(0, LEAST(
           CASE p_type
             WHEN 'FIXED' THEN p_value
             WHEN 'PERCENTAGE' THEN (p_base::bigint * p_value / 100)::integer
             ELSE 0
           END,
           p_base - p_min_final));
$$;

CREATE OR REPLACE FUNCTION setting_int(p_key text, p_default integer) RETURNS integer
LANGUAGE sql STABLE AS $$
  SELECT COALESCE((SELECT NULLIF(btrim(value), '')::integer FROM app_settings WHERE key = p_key), p_default);
$$;

-- Desconto está utilizável agora?
CREATE OR REPLACE FUNCTION discount_is_usable(d discounts) RETURNS boolean
LANGUAGE sql STABLE AS $$
  SELECT d.is_active
     AND (d.valid_from IS NULL OR d.valid_from <= now())
     AND (d.valid_until IS NULL OR d.valid_until > now());
$$;

-- -----------------------------------------------------------------------------
-- start_checkout: abre/reutiliza o pedido e decide o que fazer com a cobrança.
--   Chamada com (telegram_id, plan_id, NULL)  -> seleção de plano
--   Chamada com (telegram_id, NULL, order_id) -> botão "Finalizar pagamento"
-- action:
--   CREATE            -> chamar a GladePay com reference/amount devolvidos
--   REUSE             -> reenviar a cobrança vigente (mesmo valor, não expirada)
--   BUSY              -> outra criação em andamento para o pedido
--   ALREADY_PAID      -> pedido já pago
--   PLAN_UNAVAILABLE  -> plano inexistente ou inativo
--   ORDER_NOT_FOUND   -> pedido não existe ou não é deste usuário
--   CUSTOMER_NOT_FOUND-> usuário não registrado (/start não executado)
--   INVALID_STATE     -> pedido estornado/cancelado
-- -----------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION start_checkout(p_telegram_id bigint, p_plan_id uuid, p_order_id uuid)
RETURNS TABLE (
  action                 text,
  order_id               uuid,
  payment_id             uuid,
  reference              text,
  amount_cents           integer,
  original_amount_cents  integer,
  discount_amount_cents  integer,
  discount_expires_at    timestamptz,
  plan_name              text,
  chat_id                bigint,
  first_name             text,
  pix_code               text,
  qr_code_url            text,
  checkout_url           text,
  expires_at             timestamptz,
  gladepay_base_url      text,
  callback_url           text,
  expires_in_seconds     integer
)
LANGUAGE plpgsql AS $$
DECLARE
  v_customer   customers%ROWTYPE;
  v_order      orders%ROWTYPE;
  v_plan       plans%ROWTYPE;
  v_disc       discounts%ROWTYPE;
  v_pay        payments%ROWTYPE;
  v_base       integer;
  v_discount   integer := 0;
  v_min_final  integer := setting_int('min_charge_cents', 100);
  v_order_id   uuid;
BEGIN
  gladepay_base_url  := (SELECT value FROM app_settings WHERE key = 'gladepay_base_url');
  callback_url       := (SELECT value FROM app_settings WHERE key = 'gladepay_callback_url');
  expires_in_seconds := LEAST(3600, GREATEST(300, setting_int('pix_expires_in_seconds', 3600)));

  SELECT * INTO v_customer FROM customers c WHERE c.telegram_id = p_telegram_id;
  IF NOT FOUND THEN
    action := 'CUSTOMER_NOT_FOUND';
    RETURN NEXT; RETURN;
  END IF;
  chat_id    := v_customer.chat_id;
  first_name := v_customer.first_name;

  IF p_plan_id IS NOT NULL THEN
    SELECT * INTO v_plan FROM plans pl WHERE pl.id = p_plan_id AND pl.is_active;
    IF NOT FOUND THEN
      action := 'PLAN_UNAVAILABLE';
      RETURN NEXT; RETURN;
    END IF;
    v_base := plan_base_price(v_plan);
    INSERT INTO orders AS o (customer_id, plan_id, original_amount_cents, discount_amount_cents, final_amount_cents)
    VALUES (v_customer.id, v_plan.id, v_base, 0, v_base)
    ON CONFLICT (customer_id, plan_id) WHERE status = 'PENDING_PAYMENT'
    DO UPDATE SET last_activity_at = now()
    RETURNING o.id INTO v_order_id;
  ELSE
    v_order_id := p_order_id;
  END IF;

  -- Trava o pedido: serializa cliques, webhook e conciliação sobre o mesmo pedido.
  SELECT * INTO v_order FROM orders o
   WHERE o.id = v_order_id AND o.customer_id = v_customer.id
   FOR UPDATE;
  IF NOT FOUND THEN
    action := 'ORDER_NOT_FOUND';
    RETURN NEXT; RETURN;
  END IF;
  order_id := v_order.id;

  SELECT * INTO v_plan FROM plans pl WHERE pl.id = v_order.plan_id;
  plan_name := v_plan.name;

  IF v_order.status = 'PAID' THEN
    action := 'ALREADY_PAID';
    RETURN NEXT; RETURN;
  ELSIF v_order.status <> 'PENDING_PAYMENT' THEN
    action := 'INVALID_STATE';
    RETURN NEXT; RETURN;
  END IF;

  IF NOT v_plan.is_active THEN
    action := 'PLAN_UNAVAILABLE';
    RETURN NEXT; RETURN;
  END IF;

  -- Preço SEMPRE recalculado do banco.
  v_base := plan_base_price(v_plan);
  IF v_order.discount_id IS NOT NULL AND v_order.discount_expires_at > now() THEN
    SELECT * INTO v_disc FROM discounts d WHERE d.id = v_order.discount_id;
    IF FOUND AND v_disc.is_active THEN
      v_discount := discount_amount_for(v_base, v_disc.discount_type, v_disc.discount_value, v_min_final);
      discount_expires_at := v_order.discount_expires_at;
    END IF;
  END IF;

  UPDATE orders o
     SET original_amount_cents = v_base,
         discount_amount_cents = v_discount,
         final_amount_cents    = v_base - v_discount,
         last_activity_at      = now()
   WHERE o.id = v_order.id;

  original_amount_cents := v_base;
  discount_amount_cents := v_discount;
  amount_cents          := v_base - v_discount;

  -- Criação travada há mais de 2 minutos (n8n caiu no meio): libera.
  -- (updated_at marca a última tentativa; a mesma reference será reenviada abaixo)
  UPDATE payments p
     SET status = 'ERROR', error_message = COALESCE(p.error_message, 'stale CREATING released')
   WHERE p.order_id = v_order.id AND p.status = 'CREATING' AND p.updated_at < now() - interval '2 minutes';

  IF EXISTS (SELECT 1 FROM payments p WHERE p.order_id = v_order.id AND p.status = 'CREATING') THEN
    action := 'BUSY';
    RETURN NEXT; RETURN;
  END IF;

  -- Reutiliza cobrança vigente com o mesmo valor e pelo menos 2 min de validade.
  SELECT * INTO v_pay FROM payments p
   WHERE p.order_id = v_order.id
     AND p.status = 'CREATED'
     AND p.superseded_at IS NULL
     AND p.pix_code IS NOT NULL
     AND p.amount_cents = v_base - v_discount
     AND p.expires_at > now() + interval '2 minutes'
   ORDER BY p.created_at DESC
   LIMIT 1;
  IF FOUND THEN
    action       := 'REUSE';
    payment_id   := v_pay.id;
    reference    := v_pay.reference;
    pix_code     := v_pay.pix_code;
    qr_code_url  := v_pay.qr_code_url;
    checkout_url := v_pay.checkout_url;
    expires_at   := v_pay.expires_at;
    RETURN NEXT; RETURN;
  END IF;

  -- Cobrança mais recente ainda SEM código PIX (resposta ambígua 202, falha de
  -- rede, 5xx, n8n caiu): reenvia a MESMA reference. A GladePay é idempotente
  -- por reference, então isso recupera a transação existente em vez de criar outra.
  SELECT * INTO v_pay FROM payments p
   WHERE p.order_id = v_order.id
   ORDER BY p.created_at DESC
   LIMIT 1;
  IF FOUND
     AND v_pay.pix_code IS NULL
     AND v_pay.superseded_at IS NULL
     AND v_pay.status IN ('CREATED', 'ERROR')
     AND v_pay.amount_cents = v_base - v_discount
     AND v_pay.created_at > now() - interval '55 minutes' THEN
    UPDATE payments p SET status = 'CREATING', error_message = NULL WHERE p.id = v_pay.id;
    action     := 'CREATE';
    payment_id := v_pay.id;
    reference  := v_pay.reference;
    RETURN NEXT; RETURN;
  END IF;

  -- Substitui localmente as cobranças anteriores ainda abertas
  -- (continuam pagáveis na GladePay e serão honradas se pagas).
  UPDATE payments p SET superseded_at = now()
   WHERE p.order_id = v_order.id AND p.status = 'CREATED' AND p.superseded_at IS NULL;

  UPDATE orders o SET payment_seq = o.payment_seq + 1
   WHERE o.id = v_order.id
   RETURNING o.payment_seq INTO v_order.payment_seq;

  INSERT INTO payments AS p (order_id, reference, amount_cents, status)
  VALUES (v_order.id, 'ord-' || v_order.id::text || '-' || v_order.payment_seq, v_base - v_discount, 'CREATING')
  RETURNING p.id, p.reference INTO payment_id, reference;

  UPDATE orders o SET payment_reference = reference WHERE o.id = v_order.id;

  action := 'CREATE';
  RETURN NEXT;
END;
$$;

-- -----------------------------------------------------------------------------
-- save_created_payment: grava a resposta da GladePay de uma cobrança CREATING.
-- -----------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION save_created_payment(
  p_payment_id uuid, p_tx_id text, p_public_id text, p_amount_cents integer,
  p_status text, p_pix_code text, p_qr_code_url text, p_checkout_url text,
  p_expires_at timestamptz, p_http_status integer)
RETURNS TABLE (
  result text, payment_id uuid, order_id uuid, amount_cents integer, original_amount_cents integer,
  discount_amount_cents integer, discount_expires_at timestamptz, plan_name text, chat_id bigint,
  first_name text, pix_code text, qr_code_url text, checkout_url text, expires_at timestamptz)
LANGUAGE plpgsql AS $$
DECLARE
  v_pay payments%ROWTYPE;
BEGIN
  SELECT * INTO v_pay FROM payments p WHERE p.id = p_payment_id FOR UPDATE;
  IF NOT FOUND THEN
    result := 'NOT_FOUND'; RETURN NEXT; RETURN;
  END IF;
  IF p_amount_cents IS NOT NULL AND p_amount_cents <> v_pay.amount_cents THEN
    UPDATE payments p SET status = 'ERROR', http_status = p_http_status,
           transaction_id = COALESCE(p.transaction_id, p_tx_id), public_id = COALESCE(p.public_id, p_public_id),
           error_message = format('amount mismatch: sent %s, provider %s', v_pay.amount_cents, p_amount_cents)
     WHERE p.id = v_pay.id;
    result := 'AMOUNT_MISMATCH'; RETURN NEXT; RETURN;
  END IF;

  UPDATE payments p
     SET transaction_id = COALESCE(p_tx_id, p.transaction_id),
         public_id      = COALESCE(p_public_id, p.public_id),
         pix_code       = COALESCE(p_pix_code, p.pix_code),
         qr_code_url    = COALESCE(p_qr_code_url, p.qr_code_url),
         checkout_url   = COALESCE(p_checkout_url, p.checkout_url),
         expires_at     = COALESCE(p_expires_at, p.expires_at),
         http_status    = p_http_status,
         -- nunca regride status vindo do provedor (ex.: replay devolve estado atual)
         status = CASE WHEN p.status IN ('CREATING', 'ERROR') THEN COALESCE(p_status, 'CREATED') ELSE p.status END,
         error_message  = NULL
   WHERE p.id = v_pay.id;

  UPDATE orders o
     SET payment_transaction_id = COALESCE(p_tx_id, o.payment_transaction_id),
         payment_reference      = v_pay.reference
   WHERE o.id = v_pay.order_id;

  RETURN QUERY
  SELECT 'SAVED'::text, p.id, o.id, p.amount_cents, o.original_amount_cents, o.discount_amount_cents,
         o.discount_expires_at, pl.name, c.chat_id, c.first_name, p.pix_code, p.qr_code_url,
         p.checkout_url, p.expires_at
    FROM payments p
    JOIN orders o    ON o.id = p.order_id
    JOIN plans pl    ON pl.id = o.plan_id
    JOIN customers c ON c.id = o.customer_id
   WHERE p.id = v_pay.id;
END;
$$;

-- Ordem de avanço de status (só avança; terminal não regride).
CREATE OR REPLACE FUNCTION payment_status_rank(p_status text) RETURNS integer
LANGUAGE sql IMMUTABLE AS $$
  SELECT CASE p_status
    WHEN 'CREATING' THEN 0 WHEN 'ERROR' THEN 0
    WHEN 'CREATED' THEN 1
    WHEN 'PAID' THEN 2
    WHEN 'EXPIRED' THEN 3 WHEN 'REJECTED' THEN 3 WHEN 'FAILED' THEN 3
    WHEN 'SETTLED' THEN 4
    WHEN 'PARTIALLY_REFUNDED' THEN 5
    WHEN 'REFUNDED' THEN 6
    ELSE -1 END;
$$;

-- -----------------------------------------------------------------------------
-- apply_payment_status: aplica um status oficial (webhook ou conciliação).
--   Acesso é liberado SOMENTE em SETTLED e SOMENTE uma vez por pedido.
-- result:
--   APPROVED            -> pedido virou PAID agora; disparar liberação de acesso
--   ALREADY_PROCESSED   -> SETTLED repetido do mesmo pagamento (no-op)
--   DUPLICATE_PAYMENT   -> outro pagamento do mesmo pedido já tinha liquidado (alerta)
--   ORDER_NOT_PAYABLE   -> pedido estornado/cancelado recebeu SETTLED (alerta)
--   REFUNDED            -> pagamento liquidado foi estornado (alerta; revogar manualmente)
--   PARTIALLY_REFUNDED  -> estorno parcial (alerta)
--   STATUS_UPDATED      -> status registrado, nada a liberar
--   NO_CHANGE           -> status igual ou regressão ignorada
--   UNKNOWN_PAYMENT / REFERENCE_MISMATCH / AMOUNT_MISMATCH / INVALID_STATUS -> alerta
-- -----------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION apply_payment_status(
  p_public_id text, p_tx_id text, p_status text, p_amount_cents integer, p_reference text)
RETURNS TABLE (result text, order_id uuid, payment_id uuid, previous_status text, new_status text)
LANGUAGE plpgsql AS $$
DECLARE
  v_pay    payments%ROWTYPE;
  v_order  orders%ROWTYPE;
  v_status text := upper(btrim(p_status));
BEGIN
  new_status := v_status;
  IF payment_status_rank(v_status) < 1 THEN
    result := 'INVALID_STATUS'; RETURN NEXT; RETURN;
  END IF;

  SELECT * INTO v_pay FROM payments p
   WHERE (p_public_id IS NOT NULL AND p.public_id = p_public_id)
      OR (p_tx_id IS NOT NULL AND p.transaction_id = p_tx_id)
   LIMIT 1;
  IF NOT FOUND THEN
    result := 'UNKNOWN_PAYMENT'; RETURN NEXT; RETURN;
  END IF;

  -- Ordem de travas igual à do start_checkout: pedido primeiro, depois pagamento.
  SELECT * INTO v_order FROM orders o WHERE o.id = v_pay.order_id FOR UPDATE;
  SELECT * INTO v_pay FROM payments p WHERE p.id = v_pay.id FOR UPDATE;

  order_id        := v_order.id;
  payment_id      := v_pay.id;
  previous_status := v_pay.status;

  IF p_reference IS NOT NULL AND p_reference <> v_pay.reference THEN
    result := 'REFERENCE_MISMATCH'; RETURN NEXT; RETURN;
  END IF;
  IF p_amount_cents IS NOT NULL AND p_amount_cents <> v_pay.amount_cents THEN
    result := 'AMOUNT_MISMATCH'; RETURN NEXT; RETURN;
  END IF;

  IF payment_status_rank(v_status) <= payment_status_rank(v_pay.status) THEN
    IF v_status = 'SETTLED' AND v_pay.status = 'SETTLED'
       AND v_order.status = 'PAID' AND v_order.paid_payment_id = v_pay.id THEN
      result := 'ALREADY_PROCESSED';
    ELSE
      result := 'NO_CHANGE';
    END IF;
    RETURN NEXT; RETURN;
  END IF;

  -- Status terminal de falha só a partir de estados não liquidados.
  IF v_status IN ('EXPIRED', 'REJECTED', 'FAILED') AND payment_status_rank(v_pay.status) > 2 THEN
    result := 'NO_CHANGE'; RETURN NEXT; RETURN;
  END IF;

  UPDATE payments p
     SET status = v_status,
         settled_at = CASE WHEN v_status = 'SETTLED' THEN now() ELSE p.settled_at END,
         transaction_id = COALESCE(p.transaction_id, p_tx_id),
         public_id = COALESCE(p.public_id, p_public_id)
   WHERE p.id = v_pay.id;

  IF v_status = 'SETTLED' THEN
    IF v_order.status = 'PENDING_PAYMENT' THEN
      UPDATE orders o
         SET status = 'PAID', paid_at = now(), paid_payment_id = v_pay.id,
             final_amount_cents = v_pay.amount_cents,
             discount_amount_cents = o.original_amount_cents - v_pay.amount_cents,
             payment_transaction_id = v_pay.transaction_id,
             payment_reference = v_pay.reference,
             access_status = 'PENDING'
       WHERE o.id = v_order.id
         AND o.original_amount_cents >= v_pay.amount_cents;
      IF NOT FOUND THEN
        -- cobrança antiga com valor acima do preço atual: registra o valor original pago
        UPDATE orders o
           SET status = 'PAID', paid_at = now(), paid_payment_id = v_pay.id,
               original_amount_cents = v_pay.amount_cents, discount_amount_cents = 0,
               final_amount_cents = v_pay.amount_cents,
               payment_transaction_id = v_pay.transaction_id,
               payment_reference = v_pay.reference,
               access_status = 'PENDING'
         WHERE o.id = v_order.id;
      END IF;
      result := 'APPROVED';
    ELSIF v_order.status = 'PAID' THEN
      result := 'DUPLICATE_PAYMENT';
    ELSE
      result := 'ORDER_NOT_PAYABLE';
    END IF;
  ELSIF v_status = 'REFUNDED' AND v_order.paid_payment_id = v_pay.id THEN
    UPDATE orders o SET status = 'REFUNDED' WHERE o.id = v_order.id;
    result := 'REFUNDED';
  ELSIF v_status = 'PARTIALLY_REFUNDED' THEN
    result := 'PARTIALLY_REFUNDED';
  ELSE
    result := 'STATUS_UPDATED';
  END IF;
  RETURN NEXT;
END;
$$;

-- -----------------------------------------------------------------------------
-- claim_access_delivery: reivindica a entrega do link (só um chamador vence).
-- result: CLAIMED | ALREADY_SENT | IN_PROGRESS | NOT_PAID | MISSING_LINK | NOT_FOUND
-- -----------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION claim_access_delivery(p_order_id uuid)
RETURNS TABLE (result text, order_id uuid, chat_id bigint, first_name text, plan_name text,
               group_invite_link text, access_attempts integer)
LANGUAGE plpgsql AS $$
DECLARE
  v_order orders%ROWTYPE;
  v_plan  plans%ROWTYPE;
  v_cust  customers%ROWTYPE;
BEGIN
  SELECT * INTO v_order FROM orders o WHERE o.id = p_order_id FOR UPDATE;
  IF NOT FOUND THEN
    result := 'NOT_FOUND'; RETURN NEXT; RETURN;
  END IF;
  SELECT * INTO v_plan FROM plans pl WHERE pl.id = v_order.plan_id;
  SELECT * INTO v_cust FROM customers c WHERE c.id = v_order.customer_id;
  order_id := v_order.id; chat_id := v_cust.chat_id; first_name := v_cust.first_name;
  plan_name := v_plan.name; access_attempts := v_order.access_attempts;

  IF v_order.status <> 'PAID' THEN
    result := 'NOT_PAID'; RETURN NEXT; RETURN;
  END IF;
  IF v_order.access_status = 'SENT' THEN
    result := 'ALREADY_SENT'; RETURN NEXT; RETURN;
  END IF;
  IF v_order.access_status = 'SENDING' AND v_order.access_claimed_at > now() - interval '10 minutes' THEN
    result := 'IN_PROGRESS'; RETURN NEXT; RETURN;
  END IF;

  UPDATE orders o SET access_attempts = o.access_attempts + 1 WHERE o.id = v_order.id
  RETURNING o.access_attempts INTO access_attempts;

  IF v_plan.group_invite_link IS NULL OR btrim(v_plan.group_invite_link) = '' THEN
    UPDATE orders o SET access_status = 'FAILED', access_last_error = 'MISSING_GROUP_LINK'
     WHERE o.id = v_order.id;
    result := 'MISSING_LINK'; RETURN NEXT; RETURN;
  END IF;

  UPDATE orders o SET access_status = 'SENDING', access_claimed_at = now(), access_last_error = NULL
   WHERE o.id = v_order.id;
  group_invite_link := v_plan.group_invite_link;
  result := 'CLAIMED';
  RETURN NEXT;
END;
$$;

-- -----------------------------------------------------------------------------
-- reserve_followup_discount: reserva o desconto configurado para um pedido.
-- Um desconto por pedido; respeita ativo/validade/max_uses de forma atômica.
-- result: RESERVED | ALREADY_HAS_DISCOUNT | DISCOUNT_UNAVAILABLE | ORDER_NOT_PENDING | NO_EFFECT
-- -----------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION reserve_followup_discount(p_order_id uuid)
RETURNS TABLE (result text, discount_id uuid, original_amount_cents integer,
               discount_amount_cents integer, final_amount_cents integer, discount_expires_at timestamptz)
LANGUAGE plpgsql AS $$
DECLARE
  v_set   followup_settings%ROWTYPE;
  v_order orders%ROWTYPE;
  v_plan  plans%ROWTYPE;
  v_disc  discounts%ROWTYPE;
  v_base  integer;
  v_amt   integer;
BEGIN
  SELECT * INTO v_set FROM followup_settings WHERE id = 1;
  SELECT * INTO v_order FROM orders o WHERE o.id = p_order_id FOR UPDATE;
  IF NOT FOUND OR v_order.status <> 'PENDING_PAYMENT' THEN
    result := 'ORDER_NOT_PENDING'; RETURN NEXT; RETURN;
  END IF;
  IF v_order.discount_id IS NOT NULL THEN
    result := 'ALREADY_HAS_DISCOUNT'; RETURN NEXT; RETURN;
  END IF;
  IF NOT v_set.enable_discount OR v_set.discount_id IS NULL THEN
    result := 'DISCOUNT_UNAVAILABLE'; RETURN NEXT; RETURN;
  END IF;

  SELECT * INTO v_disc FROM discounts d WHERE d.id = v_set.discount_id FOR UPDATE;
  IF NOT FOUND OR NOT discount_is_usable(v_disc)
     OR (v_disc.max_uses IS NOT NULL AND v_disc.current_uses >= v_disc.max_uses) THEN
    result := 'DISCOUNT_UNAVAILABLE'; RETURN NEXT; RETURN;
  END IF;

  SELECT * INTO v_plan FROM plans pl WHERE pl.id = v_order.plan_id;
  v_base := plan_base_price(v_plan);
  v_amt  := discount_amount_for(v_base, v_disc.discount_type, v_disc.discount_value, setting_int('min_charge_cents', 100));
  IF v_amt <= 0 THEN
    result := 'NO_EFFECT'; RETURN NEXT; RETURN;
  END IF;

  UPDATE discounts d SET current_uses = d.current_uses + 1 WHERE d.id = v_disc.id;

  discount_expires_at := now() + make_interval(mins => v_set.discount_validity_minutes);
  IF v_disc.valid_until IS NOT NULL AND v_disc.valid_until < discount_expires_at THEN
    discount_expires_at := v_disc.valid_until;
  END IF;

  UPDATE orders o
     SET discount_id = v_disc.id, discount_offered_at = now(), discount_expires_at = reserve_followup_discount.discount_expires_at,
         original_amount_cents = v_base, discount_amount_cents = v_amt, final_amount_cents = v_base - v_amt
   WHERE o.id = v_order.id;

  result := 'RESERVED';
  discount_id := v_disc.id;
  original_amount_cents := v_base;
  discount_amount_cents := v_amt;
  final_amount_cents := v_base - v_amt;
  RETURN NEXT;
END;
$$;

-- -----------------------------------------------------------------------------
-- followup_candidates: quem deve receber follow-up AGORA (já com tentativa,
-- tipo de mensagem e template). Respeita janela de horário, limite de
-- tentativas, intervalo, bloqueio, compras concluídas e duplicidade.
-- -----------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION followup_candidates()
RETURNS TABLE (
  kind text, customer_id uuid, order_id uuid, chat_id bigint, first_name text,
  attempt_number integer, wants_discount boolean, plan_name text,
  original_amount_cents integer, final_amount_cents integer)
LANGUAGE sql STABLE AS $$
WITH s AS (
  SELECT fs.*,
         CASE WHEN fs.allowed_start_time < fs.allowed_end_time
              THEN (now() AT TIME ZONE fs.timezone)::time >= fs.allowed_start_time
                   AND (now() AT TIME ZONE fs.timezone)::time < fs.allowed_end_time
              ELSE (now() AT TIME ZONE fs.timezone)::time >= fs.allowed_start_time
                   OR (now() AT TIME ZONE fs.timezone)::time < fs.allowed_end_time
         END AS in_window
    FROM followup_settings fs WHERE fs.id = 1
),
eligible_customers AS (
  SELECT c.* FROM customers c
   WHERE NOT c.is_blocked
     AND NOT EXISTS (SELECT 1 FROM orders po WHERE po.customer_id = c.id AND po.status IN ('PAID', 'REFUNDED'))
),
order_cands AS (
  SELECT DISTINCT ON (o.customer_id)
         'ORDER'::text AS kind, c.id AS customer_id, o.id AS order_id, c.chat_id, c.first_name,
         COALESCE(fm.cnt, 0) + 1 AS attempt_number,
         (s.enable_discount AND s.discount_id IS NOT NULL AND o.discount_id IS NULL
          AND COALESCE(fm.cnt, 0) + 1 >= s.discount_from_attempt) AS wants_discount,
         pl.name AS plan_name, o.original_amount_cents, o.final_amount_cents,
         GREATEST(o.last_activity_at, c.last_interaction_at, COALESCE(fm.last_at, '-infinity')) AS last_touch
    FROM s
    JOIN orders o ON o.status = 'PENDING_PAYMENT'
    JOIN eligible_customers c ON c.id = o.customer_id
    JOIN plans pl ON pl.id = o.plan_id AND pl.is_active
    LEFT JOIN LATERAL (
      SELECT count(*)::integer AS cnt, max(COALESCE(f.sent_at, f.created_at)) AS last_at
        FROM followup_messages f WHERE f.order_id = o.id
    ) fm ON true
   WHERE s.enabled AND s.in_window
     AND COALESCE(fm.cnt, 0) < s.max_attempts
     -- envio em andamento bloqueia; SENDING com mais de 30 min (n8n caiu) conta como tentativa e libera a próxima
     AND NOT EXISTS (SELECT 1 FROM followup_messages f2 WHERE f2.order_id = o.id AND f2.status = 'SENDING'
                                                         AND f2.created_at > now() - interval '30 minutes')
     AND GREATEST(o.last_activity_at, c.last_interaction_at, COALESCE(fm.last_at, '-infinity'))
         <= now() - make_interval(mins => CASE WHEN COALESCE(fm.cnt, 0) = 0
                                               THEN s.first_followup_minutes ELSE s.next_followup_minutes END)
   ORDER BY o.customer_id, o.last_activity_at DESC
),
lead_cands AS (
  SELECT 'LEAD'::text AS kind, c.id AS customer_id, NULL::uuid AS order_id, c.chat_id, c.first_name,
         COALESCE(fm.cnt, 0) + 1 AS attempt_number, false AS wants_discount,
         NULL::text AS plan_name, NULL::integer AS original_amount_cents, NULL::integer AS final_amount_cents,
         GREATEST(c.last_interaction_at, COALESCE(fm.last_at, '-infinity')) AS last_touch
    FROM s
    JOIN eligible_customers c ON true
    LEFT JOIN LATERAL (
      SELECT count(*)::integer AS cnt, max(COALESCE(f.sent_at, f.created_at)) AS last_at
        FROM followup_messages f WHERE f.customer_id = c.id AND f.order_id IS NULL
    ) fm ON true
   WHERE s.enabled AND s.in_window AND s.enable_lead_followup
     AND NOT EXISTS (SELECT 1 FROM orders o WHERE o.customer_id = c.id)
     AND COALESCE(fm.cnt, 0) < s.max_attempts
     AND GREATEST(c.last_interaction_at, COALESCE(fm.last_at, '-infinity'))
         <= now() - make_interval(mins => CASE WHEN COALESCE(fm.cnt, 0) = 0
                                               THEN s.first_followup_minutes ELSE s.next_followup_minutes END)
)
SELECT kind, customer_id, order_id, chat_id, first_name, attempt_number, wants_discount,
       plan_name, original_amount_cents, final_amount_cents
  FROM (SELECT * FROM order_cands UNION ALL SELECT * FROM lead_cands) x
 ORDER BY last_touch
 LIMIT (SELECT batch_size FROM s);
$$;

-- -----------------------------------------------------------------------------
-- followup_context: dados para montar a mensagem de uma tentativa já reivindicada.
-- message_type: ORDER_DISCOUNT quando o pedido tem desconto reservado e válido.
-- -----------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION followup_context(p_customer_id uuid, p_order_id uuid, p_attempt integer)
RETURNS TABLE (message_type text, body text, button_text text, chat_id bigint, first_name text,
               plan_name text, original_amount_cents integer, final_amount_cents integer,
               discount_id uuid, discount_expires_at timestamptz, timezone text)
LANGUAGE sql STABLE AS $$
WITH base AS (
  SELECT c.chat_id, c.first_name, pl.name AS plan_name,
         plan_base_price(pl) AS base_price,
         o.discount_id, o.discount_expires_at, o.original_amount_cents, o.final_amount_cents,
         CASE WHEN p_order_id IS NULL THEN 'LEAD'
              WHEN o.discount_id IS NOT NULL AND o.discount_expires_at > now() THEN 'ORDER_DISCOUNT'
              ELSE 'ORDER' END AS message_type
    FROM customers c
    LEFT JOIN orders o ON o.id = p_order_id AND o.customer_id = c.id
    LEFT JOIN plans pl ON pl.id = o.plan_id
   WHERE c.id = p_customer_id
)
SELECT b.message_type, t.body, t.button_text, b.chat_id, b.first_name, b.plan_name,
       CASE WHEN b.message_type = 'ORDER_DISCOUNT' THEN b.original_amount_cents ELSE b.base_price END,
       CASE WHEN b.message_type = 'ORDER_DISCOUNT' THEN b.final_amount_cents ELSE b.base_price END,
       CASE WHEN b.message_type = 'ORDER_DISCOUNT' THEN b.discount_id END,
       CASE WHEN b.message_type = 'ORDER_DISCOUNT' THEN b.discount_expires_at END,
       (SELECT fs.timezone FROM followup_settings fs WHERE fs.id = 1)
  FROM base b
  JOIN LATERAL (
    SELECT ft.body, ft.button_text FROM followup_templates ft
     WHERE ft.message_type = b.message_type AND ft.is_active AND ft.attempt_number <= p_attempt
     ORDER BY ft.attempt_number DESC LIMIT 1
  ) t ON true;
$$;

-- =============================================================================
-- Configuração inicial (sem credenciais)
-- =============================================================================
INSERT INTO app_settings (key, value, description) VALUES
  ('gladepay_base_url', 'https://app.hubgladepay.com/v1', 'Base da API GladePay (sem barra final).'),
  ('gladepay_callback_url', NULL, 'URL HTTPS pública do webhook do n8n, ex.: https://SEU-N8N/webhook/gladepay. Obrigatória.'),
  ('pix_expires_in_seconds', '3600', 'Validade do PIX (GladePay aceita 300 a 3600).'),
  ('min_charge_cents', '100', 'Valor mínimo de cobrança após desconto (GladePay padrão: R$ 1,00).'),
  ('admin_telegram_chat_id', NULL, 'chat_id do Telegram do administrador para alertas. Obrigatório para receber alertas.'),
  ('support_contact', NULL, 'Contato de suporte exibido ao cliente (ex.: @seu_suporte). Opcional.');

INSERT INTO followup_settings (id, enabled, first_followup_minutes, next_followup_minutes, max_attempts,
                               enable_lead_followup, enable_discount, discount_id, discount_from_attempt,
                               discount_validity_minutes, allowed_start_time, allowed_end_time, timezone)
VALUES (1, true, 30, 720, 3, true, false, NULL, 2, 1440, '09:00', '21:00', 'America/Sao_Paulo');

INSERT INTO followup_templates (message_type, attempt_number, body, button_text) VALUES
  ('LEAD', 1,
   'Oi, {first_name}! Vi que você conheceu nossos planos mas ainda não escolheu o seu. Ficou com alguma dúvida? É só tocar no botão abaixo para ver as opções novamente.',
   '📋 Ver planos'),
  ('LEAD', 2,
   'Oi, {first_name}! Os planos continuam disponíveis. Se quiser, dê mais uma olhada:',
   '📋 Ver planos'),
  ('ORDER', 1,
   'Oi, {first_name}! Percebi que você ainda não finalizou sua inscrição no plano {plan_name}. Ficou com alguma dúvida sobre o plano?',
   '💳 Finalizar pagamento'),
  ('ORDER', 2,
   'Seu acesso ao plano {plan_name} ainda está disponível. Se precisar de ajuda para concluir o pagamento, estou por aqui!',
   '💳 Finalizar pagamento'),
  ('ORDER_DISCOUNT', 1,
   E'Tenho uma condição especial para você!\n\nConsegui liberar um desconto exclusivo para finalizar sua inscrição no plano {plan_name}.\n\nDe {original_price} por {final_price}.\n\nAproveite enquanto essa condição está disponível (válida até {discount_valid_until})!',
   '🎁 Quero o desconto');

COMMIT;
