#!/usr/bin/env python3
"""Gera os workflows do n8n (pasta workflows/) a partir desta definição.

Uso:  python tools/build_workflows.py

Os JSON gerados são os entregáveis importáveis. Este script existe para manter
IDs fixos (workflows, nodes, webhooks) e conexões consistentes entre os 7
workflows. Se preferir editar no editor do n8n, edite lá e ignore este script.
"""
import json
import pathlib
import uuid

ROOT = pathlib.Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / "workflows"

# IDs fixos: Execute Workflow e settings.errorWorkflow referenciam por ID.
WF = {
    "bot": "vendasWf01BotTg0",
    "pix": "vendasWf02Pix000",
    "webhook": "vendasWf03Webhk0",
    "access": "vendasWf04Acesso",
    "followup": "vendasWf05Follow",
    "reconcile": "vendasWf06Concil",
    "errors": "vendasWf07Errors",
}

# Credenciais: só nome e ID. Os segredos ficam no cofre de credenciais do n8n.
CRED_PG = {"postgres": {"id": "vendasPgCred0001", "name": "Vendas PostgreSQL"}}
CRED_TG = {"telegramApi": {"id": "vendasTgCred0001", "name": "Vendas Telegram Bot"}}
CRED_GP = {"httpHeaderAuth": {"id": "vendasGpCred0001", "name": "GladePay API Key"}}

NS = uuid.UUID("6f1c2b0e-3d4a-4e8b-9a51-2c7d8e9f0a11")

# ---------------------------------------------------------------------------
# Trechos JS reutilizados nos Code nodes
# ---------------------------------------------------------------------------
JS_HELPERS = r"""
const esc = (s) => String(s ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
const brl = (cents) => {
  const n = Math.round(Number(cents));
  if (!Number.isFinite(n)) return '';
  const a = Math.abs(n);
  const reais = Math.floor(a / 100).toString().replace(/\B(?=(\d{3})+(?!\d))/g, '.');
  return `${n < 0 ? '-' : ''}R$ ${reais},${String(a % 100).padStart(2, '0')}`;
};
let TZ = 'America/Sao_Paulo';
try { TZ = $env.GENERIC_TIMEZONE || TZ; } catch (e) { /* acesso a $env bloqueado: usa o padrão */ }
const fmtDate = (iso, tz) => {
  if (!iso) return '';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return '';
  try {
    return d.toLocaleString('pt-BR', { timeZone: tz || TZ, day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit' });
  } catch (e) {
    return d.toISOString().slice(0, 16).replace('T', ' ') + ' UTC';
  }
};
""".strip()


def nid(wf_key, name):
    return str(uuid.uuid5(NS, f"{wf_key}/{name}"))


class Workflow:
    def __init__(self, key, name, error_workflow=True):
        self.key = key
        self.name = name
        self.nodes = []
        self.connections = {}
        self.error_workflow = error_workflow

    def add(self, name, type_, version, params, pos, **extra):
        node = {
            "id": nid(self.key, name),
            "name": name,
            "type": type_,
            "typeVersion": version,
            "position": list(pos),
            "parameters": params,
        }
        node.update(extra)
        assert all(n["name"] != name for n in self.nodes), f"nome duplicado: {name}"
        self.nodes.append(node)
        return name

    def connect(self, src, dst, out=0, inp=0):
        names = {n["name"] for n in self.nodes}
        assert src in names and dst in names, (src, dst)
        outs = self.connections.setdefault(src, {}).setdefault("main", [])
        while len(outs) <= out:
            outs.append([])
        outs[out].append({"node": dst, "type": "main", "index": inp})

    def to_json(self):
        settings = {
            "executionOrder": "v1",
            "timezone": "America/Sao_Paulo",
            "saveManualExecutions": True,
            "saveDataErrorExecution": "all",
            "saveDataSuccessExecution": "all",
            "callerPolicy": "workflowsFromSameOwner",
        }
        if self.error_workflow:
            settings["errorWorkflow"] = WF["errors"]
        return {
            "id": WF[self.key],
            "name": self.name,
            "active": False,
            "nodes": self.nodes,
            "connections": self.connections,
            "settings": settings,
            "pinData": {},
            "meta": {"templateCredsSetupCompleted": False},
            "tags": [],
        }


# ---------------------------------------------------------------------------
# Fábricas de nodes
# ---------------------------------------------------------------------------
def params_expr(*exprs):
    """Query Parameters do Postgres como array: vírgulas nos dados não quebram."""
    return "={{ [ " + ", ".join(f"({e}) ?? null" for e in exprs) + " ] }}"


def pg(wf, name, query, pos, params=None, always=False, on_error=None, independent=False, retry=True):
    options = {}
    if params:
        options["queryReplacement"] = params_expr(*params)
    if independent:
        options["queryBatching"] = "independently"
    extra = {"credentials": CRED_PG}
    if always:
        extra["alwaysOutputData"] = True
    if on_error:
        extra["onError"] = on_error
    if retry:
        extra.update({"retryOnFail": True, "maxTries": 3, "waitBetweenTries": 1000})
    return wf.add(name, "n8n-nodes-base.postgres", 2.6,
                  {"operation": "executeQuery", "query": query.strip(), "options": options}, pos, **extra)


def code(wf, name, js, pos, each=False):
    params = {"jsCode": js.strip()}
    if each:
        params["mode"] = "runOnceForEachItem"
    return wf.add(name, "n8n-nodes-base.code", 2, params, pos)


def if_node(wf, name, left, operator, pos, right=""):
    op_type, op = operator
    cond = {"id": nid(wf.key, name + "/c"), "leftValue": left, "rightValue": right,
            "operator": {"type": op_type, "operation": op}}
    if op in ("true", "false", "exists", "notExists", "empty", "notEmpty"):
        cond["operator"]["singleValue"] = True
    return wf.add(name, "n8n-nodes-base.if", 2.2, {
        "conditions": {
            "options": {"caseSensitive": True, "leftValue": "", "typeValidation": "loose", "version": 2},
            "conditions": [cond],
            "combinator": "and",
        },
        "looseTypeValidation": True,
        "options": {},
    }, pos)


def switch_expr(wf, name, n_outputs, expr, pos):
    return wf.add(name, "n8n-nodes-base.switch", 3.2,
                  {"mode": "expression", "numberOutputs": n_outputs, "output": expr}, pos)


def tg_send(wf, name, chat, text, pos, buttons=None, preview=False, on_error=None):
    """buttons: lista de linhas; cada botão (texto, {"callback_data": ..} ou {"url": ..})."""
    params = {
        "chatId": chat,
        "text": text,
        "additionalFields": {"appendAttribution": False, "parse_mode": "HTML",
                             "disable_web_page_preview": not preview},
    }
    if buttons:
        params["replyMarkup"] = "inlineKeyboard"
        params["inlineKeyboard"] = {"rows": [
            {"row": {"buttons": [{"text": t, "additionalFields": f} for t, f in row]}} for row in buttons
        ]}
    extra = {"credentials": CRED_TG, "retryOnFail": True, "maxTries": 2, "waitBetweenTries": 1500}
    if on_error:
        extra["onError"] = on_error
    return wf.add(name, "n8n-nodes-base.telegram", 1.2, params, pos, **extra)


def tg_photo(wf, name, chat, pos, caption, binary_prop=None, url=None):
    params = {"operation": "sendPhoto", "chatId": chat,
              "additionalFields": {"caption": caption, "parse_mode": "HTML"}}
    if binary_prop:
        params["binaryData"] = True
        params["binaryPropertyName"] = binary_prop
    else:
        params["file"] = url
    return wf.add(name, "n8n-nodes-base.telegram", 1.2, params, pos,
                  credentials=CRED_TG, onError="continueRegularOutput")


def exec_wf(wf, name, target, pos, each=True, wait=True):
    return wf.add(name, "n8n-nodes-base.executeWorkflow", 1.2, {
        "source": "database",
        "workflowId": {"__rl": True, "mode": "id", "value": WF[target]},
        "workflowInputs": {"mappingMode": "defineBelow", "value": {}, "matchingColumns": [], "schema": [],
                           "attemptToConvertTypes": False, "convertFieldsToString": True},
        "mode": "each" if each else "once",
        "options": {"waitForSubWorkflow": wait},
    }, pos)


def sub_trigger(wf, name, pos):
    return wf.add(name, "n8n-nodes-base.executeWorkflowTrigger", 1.1, {"inputSource": "passthrough"}, pos)


def schedule(wf, name, minutes, pos):
    return wf.add(name, "n8n-nodes-base.scheduleTrigger", 1.2,
                  {"rule": {"interval": [{"field": "minutes", "minutesInterval": minutes}]}}, pos)


def alert_code(wf, name, pos, severity_js, source, message_js, context_js):
    """Monta um item de alerta para o Workflow 07."""
    js = f"""
const j = $json;
return {{ json: {{
  severity: {severity_js},
  source: '{source}',
  workflow_name: $workflow.name,
  execution_id: String($execution.id),
  message: {message_js},
  context: {context_js},
}} }};
"""
    return code(wf, name, js, pos, each=True)


# ===========================================================================
# Workflow 01 — Bot Telegram
# ===========================================================================
def build_bot():
    w = Workflow("bot", "01 - Bot Telegram (vendas)")
    w.add("Telegram Trigger", "n8n-nodes-base.telegramTrigger", 1.2,
          {"updates": ["message", "callback_query"], "additionalFields": {}}, (0, 300),
          webhookId=nid("bot", "telegram-webhook"), credentials=CRED_TG)
    # O n8n deriva o secret_token do webhook do Telegram de "<workflowId>_<nodeId>".
    # ID aleatório a cada geração: rode este script antes de importar para ter um segredo só seu.
    w.nodes[-1]["id"] = str(uuid.uuid4())

    code(w, "Parse update", r"""
// Normaliza a atualização do Telegram. Só conversas privadas são atendidas.
const u = $input.first().json;
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
let kind = 'ignore', from = null, chat = null, cbId = null, planId = null, orderId = null;

if (u.callback_query) {
  const q = u.callback_query;
  from = q.from; chat = q.message ? q.message.chat : null; cbId = q.id;
  const data = String(q.data || '');
  if (data === 'plans') kind = 'plans';
  else if (data.startsWith('plan:') && UUID.test(data.slice(5))) { kind = 'select_plan'; planId = data.slice(5).toLowerCase(); }
  else if (data.startsWith('pay:') && UUID.test(data.slice(4))) { kind = 'pay'; orderId = data.slice(4).toLowerCase(); }
  else kind = 'help';
} else if (u.message) {
  from = u.message.from; chat = u.message.chat;
  const text = String(u.message.text || '').trim();
  if (/^\/start(@\w+)?(\s|$)/i.test(text)) kind = 'start';
  else if (/^\/planos(@\w+)?$/i.test(text)) kind = 'plans';
  else kind = 'help';
}
if (!from || from.is_bot || !chat || chat.type !== 'private' || String(from.id) !== String(chat.id)) {
  // Em chat privado chat.id == from.id; qualquer outra coisa é ignorada.
  kind = cbId && from && !from.is_bot ? 'ack_only' : 'ignore';
}
return [{ json: {
  kind,
  is_callback: Boolean(cbId),
  callback_query_id: cbId,
  telegram_id: from ? String(from.id) : null,
  chat_id: chat ? String(chat.id) : null,
  username: from && from.username ? String(from.username).slice(0, 64) : null,
  first_name: from && from.first_name ? String(from.first_name).slice(0, 128) : null,
  last_name: from && from.last_name ? String(from.last_name).slice(0, 128) : null,
  language_code: from && from.language_code ? String(from.language_code).slice(0, 16) : null,
  plan_id: planId,
  order_id: orderId,
} }];
""", (220, 300))
    w.connect("Telegram Trigger", "Parse update")

    if_node(w, "Is callback?", "={{ $json.is_callback }}", ("boolean", "true"), (440, 300))
    w.connect("Parse update", "Is callback?")
    w.add("Answer callback", "n8n-nodes-base.telegram", 1.2,
          {"resource": "callback", "operation": "answerQuery",
           "queryId": "={{ $('Parse update').item.json.callback_query_id }}", "additionalFields": {}},
          (660, 200), credentials=CRED_TG, onError="continueRegularOutput")
    w.connect("Is callback?", "Answer callback", 0)

    if_node(w, "Is actionable?", "={{ ['start','plans','select_plan','pay','help'].includes($('Parse update').item.json.kind) }}",
            ("boolean", "true"), (880, 300))
    w.connect("Answer callback", "Is actionable?")
    w.connect("Is callback?", "Is actionable?", 1)

    pg(w, "Upsert customer", """
INSERT INTO customers (telegram_id, chat_id, username, first_name, last_name, language_code)
VALUES ($1::bigint, $2::bigint, $3, $4, $5, $6)
ON CONFLICT (telegram_id) DO UPDATE
   SET chat_id = EXCLUDED.chat_id,
       username = EXCLUDED.username,
       first_name = EXCLUDED.first_name,
       last_name = EXCLUDED.last_name,
       language_code = EXCLUDED.language_code,
       last_interaction_at = now(),
       is_blocked = false,
       blocked_at = NULL
RETURNING id AS customer_id, (xmax = 0) AS is_new_customer, first_contact_at;
""", (1100, 300), params=[
        "$('Parse update').item.json.telegram_id", "$('Parse update').item.json.chat_id",
        "$('Parse update').item.json.username", "$('Parse update').item.json.first_name",
        "$('Parse update').item.json.last_name", "$('Parse update').item.json.language_code"])
    w.connect("Is actionable?", "Upsert customer", 0)

    switch_expr(w, "Route by action", 3,
                "={{ ({ start: 0, plans: 0, select_plan: 1, pay: 1, help: 2 })[$('Parse update').item.json.kind] ?? 2 }}",
                (1320, 300))
    w.connect("Upsert customer", "Route by action")

    # --- planos
    pg(w, "Load active plans", """
SELECT id, code, name, description, benefits, price_cents, promo_price_cents
  FROM plans
 WHERE is_active
 ORDER BY sort_order, created_at;
""", (1540, 100), always=True)
    w.connect("Route by action", "Load active plans", 0)

    code(w, "Build plan messages", JS_HELPERS + r"""

const p = $('Parse update').first().json;
const plans = $input.all().map((i) => i.json).filter((x) => x && x.id && x.name);
const out = [];
const name = p.first_name ? ` <b>${esc(p.first_name)}</b>` : '';

let header;
if (p.kind === 'start') {
  header = `Olá${name}! 👋\n\nSeja bem-vindo(a)! Por aqui você escolhe o seu plano, paga via <b>PIX</b> em poucos segundos ` +
    `e recebe o acesso ao grupo exclusivo <b>automaticamente</b>, logo após a confirmação do pagamento.`;
} else {
  header = '📋 <b>Nossos planos</b>';
}
if (plans.length === 0) {
  header += '\n\nNo momento não há planos disponíveis. Volte em breve!';
} else {
  header += '\n\nConfira as opções abaixo e toque em <b>Quero este plano</b> para continuar 👇';
}
out.push({ json: { chat_id: p.chat_id, text: header, is_card: false, callback_data: null } });

for (const pl of plans) {
  let benefits = pl.benefits;
  if (typeof benefits === 'string') { try { benefits = JSON.parse(benefits); } catch (e) { benefits = []; } }
  if (!Array.isArray(benefits)) benefits = [];
  const lines = [`⭐ <b>${esc(pl.name)}</b>`];
  if (pl.description) lines.push('', esc(pl.description));
  if (benefits.length) {
    lines.push('');
    for (const b of benefits.slice(0, 20)) lines.push(`✅ ${esc(typeof b === 'string' ? b : JSON.stringify(b))}`);
  }
  lines.push('');
  if (pl.promo_price_cents && pl.promo_price_cents < pl.price_cents) {
    lines.push(`💰 De <s>${brl(pl.price_cents)}</s> por <b>${brl(pl.promo_price_cents)}</b>`);
  } else {
    lines.push(`💰 <b>${brl(pl.price_cents)}</b>`);
  }
  out.push({ json: { chat_id: p.chat_id, text: lines.join('\n').slice(0, 4000), is_card: true, callback_data: `plan:${pl.id}` } });
}
return out;
""", (1760, 100))
    w.connect("Load active plans", "Build plan messages")

    if_node(w, "Is plan card?", "={{ $json.is_card }}", ("boolean", "true"), (1980, 100))
    w.connect("Build plan messages", "Is plan card?")
    # Ordem v1: o ramo mais alto no canvas roda primeiro -> boas-vindas antes dos cartões.
    tg_send(w, "Send welcome", "={{ $json.chat_id }}", "={{ $json.text }}", (2200, 0))
    tg_send(w, "Send plan card", "={{ $json.chat_id }}", "={{ $json.text }}", (2200, 200),
            buttons=[[("✅ Quero este plano", {"callback_data": "={{ $json.callback_data }}"})]])
    w.connect("Is plan card?", "Send plan card", 0)
    w.connect("Is plan card?", "Send welcome", 1)

    # --- checkout
    code(w, "Build checkout request", r"""
const p = $('Parse update').item.json;
return { json: {
  telegram_id: p.telegram_id,
  chat_id: p.chat_id,
  plan_id: p.kind === 'select_plan' ? p.plan_id : null,
  order_id: p.kind === 'pay' ? p.order_id : null,
} };
""", (1540, 300), each=True)
    w.connect("Route by action", "Build checkout request", 1)
    exec_wf(w, "Run 02 - Criar cobrança PIX", "pix", (1760, 300))
    w.connect("Build checkout request", "Run 02 - Criar cobrança PIX")

    # --- ajuda
    tg_send(w, "Send help", "={{ $('Parse update').item.json.chat_id }}",
            "Não entendi sua mensagem 🙂\n\nToque no botão abaixo para ver os planos disponíveis ou envie /start.",
            (1540, 500), buttons=[[("📋 Ver planos", {"callback_data": "plans"})]])
    w.connect("Route by action", "Send help", 2)
    return w


# ===========================================================================
# Workflow 02 — Criar cobrança PIX
# ===========================================================================
def build_pix():
    w = Workflow("pix", "02 - Criar cobrança PIX (GladePay)")
    sub_trigger(w, "When called by bot", (0, 300))

    pg(w, "Start checkout", """
SELECT * FROM start_checkout($1::bigint, $2::uuid, $3::uuid);
""", (220, 300), params=["$json.telegram_id", "$json.plan_id", "$json.order_id"], retry=False)
    w.connect("When called by bot", "Start checkout")

    switch_expr(w, "Route checkout action", 3,
                "={{ $json.action === 'CREATE' ? 0 : ($json.action === 'REUSE' ? 1 : 2) }}", (440, 300))
    w.connect("Start checkout", "Route checkout action")

    # --- criação
    code(w, "Build GladePay request", r"""
const c = $json;
const body = {
  amountCents: Number(c.amount_cents),
  reference: c.reference,
  expiresInSeconds: Number(c.expires_in_seconds) || 3600,
  description: String(c.plan_name || 'Plano').slice(0, 120),
};
if (typeof c.callback_url === 'string' && /^https:\/\/\S+$/.test(c.callback_url)) body.callbackUrl = c.callback_url;
if (!Number.isInteger(body.amountCents) || body.amountCents <= 0) throw new Error('amount_cents inválido vindo do banco');
if (!c.gladepay_base_url || !/^https?:\/\/\S+$/.test(c.gladepay_base_url)) throw new Error('app_settings.gladepay_base_url não configurado');
return { json: {
  payment_id: c.payment_id,
  order_id: c.order_id,
  url: String(c.gladepay_base_url).replace(/\/+$/, '') + '/deposito',
  callback_configured: Boolean(body.callbackUrl),
  body,
} };
""", (660, 100), each=True)
    w.connect("Route checkout action", "Build GladePay request", 0)

    w.add("GladePay: create PIX", "n8n-nodes-base.httpRequest", 4.2, {
        "method": "POST",
        "url": "={{ $('Build GladePay request').first().json.url }}",
        "authentication": "genericCredentialType",
        "genericAuthType": "httpHeaderAuth",
        "sendBody": True,
        "specifyBody": "json",
        "jsonBody": "={{ JSON.stringify($('Build GladePay request').first().json.body) }}",
        "options": {
            "timeout": 20000,
            "response": {"response": {"fullResponse": True, "neverError": True, "responseFormat": "json"}},
        },
    }, (880, 100), credentials=CRED_GP, retryOnFail=True, maxTries=3, waitBetweenTries=2000,
        onError="continueErrorOutput")
    w.connect("Build GladePay request", "GladePay: create PIX")

    code(w, "Interpret GladePay response", r"""
// Mesmo reference = idempotente na GladePay: repetir a chamada nunca cria outra cobrança.
const res = $input.first().json || {};
const req = $('Build GladePay request').first().json;
const statusCode = Number(res.statusCode || 0);
const body = res.body && typeof res.body === 'object' ? res.body : {};
const KNOWN = ['CREATED', 'PAID', 'SETTLED', 'EXPIRED', 'REFUNDED', 'PARTIALLY_REFUNDED', 'REJECTED', 'FAILED'];
const base = { payment_id: req.payment_id, order_id: req.order_id, http_status: statusCode || null, attempt: $runIndex + 1 };
const str = (v) => (typeof v === 'string' && v.length ? v : null);

const hasIds = Boolean(str(body.txId) && str(body.publicId));
const hasCode = Boolean(str(body.qrCodeText));
// Replay após 202 pode trazer txId/publicId com QR ainda nulo: tenta de novo e, se
// continuar sem código, salva os IDs (o próximo clique reenvia a mesma reference).
if ((statusCode === 200 || statusCode === 202) && hasIds && (hasCode || $runIndex >= 2)) {
  const b64 = str(body.qrCodeBase64);
  return [{ json: { ...base, outcome: 'OK',
    tx_id: body.txId, public_id: body.publicId,
    amount_cents: Number.isInteger(body.amountCents) ? body.amountCents : null,
    status: KNOWN.includes(body.status) ? body.status : 'CREATED',
    pix_code: str(body.qrCodeText), qr_code_url: str(body.qrCodeUrl), checkout_url: str(body.checkoutUrl),
    expires_at: str(body.expiresAt),
    qr_code_base64: b64 ? b64.replace(/^data:image\/[a-z]+;base64,/i, '') : null,
  } }];
}
let error = str(body.error);
if (!error && res.error) error = typeof res.error === 'string' ? res.error : String(res.error.message || 'erro de rede');
error = String(error || `HTTP ${statusCode}`).slice(0, 300);
// 200/202 sem QR = resultado ambíguo documentado; 0 = falha de rede; 429/5xx = temporário.
const transient = statusCode === 0 || statusCode === 200 || statusCode === 202 || statusCode === 429 || statusCode >= 500;
if (transient && $runIndex < 2) return [{ json: { ...base, outcome: 'RETRY', error_message: error } }];
return [{ json: { ...base, outcome: 'FAILED', error_message: error } }];
""", (1100, 100))
    w.connect("GladePay: create PIX", "Interpret GladePay response", 0)
    w.connect("GladePay: create PIX", "Interpret GladePay response", 1)

    switch_expr(w, "Route GladePay outcome", 3,
                "={{ $json.outcome === 'OK' ? 0 : ($json.outcome === 'RETRY' ? 1 : 2) }}", (1320, 100))
    w.connect("Interpret GladePay response", "Route GladePay outcome")

    w.add("Wait before retry", "n8n-nodes-base.wait", 1.1, {"amount": 4, "unit": "seconds"}, (1100, -100),
          webhookId=nid("pix", "wait-retry"))
    w.connect("Route GladePay outcome", "Wait before retry", 1)
    w.connect("Wait before retry", "GladePay: create PIX")

    pg(w, "Save payment", """
SELECT * FROM save_created_payment($1::uuid, $2, $3, $4::integer, $5, $6, $7, $8, $9::timestamptz, $10::integer);
""", (1540, 0), params=["$json.payment_id", "$json.tx_id", "$json.public_id", "$json.amount_cents", "$json.status",
                         "$json.pix_code", "$json.qr_code_url", "$json.checkout_url", "$json.expires_at",
                         "$json.http_status"])
    w.connect("Route GladePay outcome", "Save payment", 0)

    switch_expr(w, "Route saved payment", 3,
                "={{ $json.result === 'SAVED' ? ($json.pix_code ? 0 : 1) : 2 }}", (1760, 0))
    w.connect("Save payment", "Route saved payment")
    tg_send(w, "Send PIX pending", "={{ $json.chat_id }}",
            "⏳ Seu PIX está sendo gerado pelo banco. Toque no botão abaixo em alguns segundos para recebê-lo.",
            (1980, 0), buttons=[[("🔄 Receber meu PIX", {"callback_data": "=pay:{{ $json.order_id }}"})]],
            on_error="continueRegularOutput")
    w.connect("Route saved payment", "Send PIX pending", 1)

    code(w, "Build PIX message", JS_HELPERS + r"""

const d = $input.first().json;
let b64 = null;
try {
  const r = $('Interpret GladePay response').last().json;
  if (r && r.payment_id === d.payment_id) b64 = r.qr_code_base64 || null;
} catch (e) { b64 = null; }

const discount = Number(d.discount_amount_cents || 0);
const lines = [
  '🧾 <b>Pedido gerado!</b>',
  '',
  `Plano: <b>${esc(d.plan_name)}</b>`,
  discount > 0
    ? `Valor: <s>${brl(d.original_amount_cents)}</s> <b>${brl(d.amount_cents)}</b> (desconto de ${brl(discount)})`
    : `Valor a pagar: <b>${brl(d.amount_cents)}</b>`,
  '',
  '<b>PIX copia e cola</b> (toque no código para copiar):',
  '',
  `<code>${esc(d.pix_code)}</code>`,
  '',
  '<b>Como pagar:</b>',
  '1. Abra o app do seu banco e escolha <b>PIX copia e cola</b> (ou leia o QR Code acima).',
  '2. Cole o código e confirme o pagamento.',
  '3. Pronto! Assim que o banco confirmar, o link de acesso chega aqui automaticamente.',
];
if (d.expires_at) lines.push('', `⏰ Este PIX vale até <b>${esc(fmtDate(d.expires_at))}</b>.`);
lines.push('', 'Não é necessário enviar comprovante: a confirmação é automática.');

const item = { json: {
  chat_id: d.chat_id,
  order_id: d.order_id,
  text: lines.join('\n'),
  caption: `QR Code PIX • ${esc(d.plan_name)} • <b>${brl(d.amount_cents)}</b>`,
  qr_code_url: d.qr_code_url || null,
  photo_mode: 'none',
} };
if (b64) {
  try {
    item.binary = { qr: await this.helpers.prepareBinaryData(Buffer.from(b64, 'base64'), 'pix-qrcode.png', 'image/png') };
    item.json.photo_mode = 'binary';
  } catch (e) { item.json.photo_mode = 'none'; }
}
if (item.json.photo_mode === 'none' && /^https:\/\/\S+$/.test(item.json.qr_code_url || '')) item.json.photo_mode = 'url';
return [item];
""", (1980, 200))
    w.connect("Route saved payment", "Build PIX message", 0)
    w.connect("Route checkout action", "Build PIX message", 1)

    switch_expr(w, "Route QR image", 3,
                "={{ ({ binary: 0, url: 1, none: 2 })[$json.photo_mode] ?? 2 }}", (2200, 200))
    w.connect("Build PIX message", "Route QR image")
    tg_photo(w, "Send QR image", "={{ $json.chat_id }}", (2420, 100), "={{ $json.caption }}", binary_prop="qr")
    tg_photo(w, "Send QR image (URL)", "={{ $json.chat_id }}", (2420, 300), "={{ $json.caption }}",
             url="={{ $json.qr_code_url }}")
    w.connect("Route QR image", "Send QR image", 0)
    w.connect("Route QR image", "Send QR image (URL)", 1)
    tg_send(w, "Send PIX code", "={{ $('Build PIX message').first().json.chat_id }}",
            "={{ $('Build PIX message').first().json.text }}", (2640, 200),
            buttons=[[("🔄 Gerar novo PIX", {"callback_data": "=pay:{{ $('Build PIX message').first().json.order_id }}"})]])
    w.connect("Send QR image", "Send PIX code")
    w.connect("Send QR image (URL)", "Send PIX code")
    w.connect("Route QR image", "Send PIX code", 2)

    # --- falha na criação
    pg(w, "Mark payment failed", """
UPDATE payments
   SET status = 'ERROR', http_status = $2::integer, error_message = $3
 WHERE id = $1::uuid AND status = 'CREATING'
RETURNING id;
""", (1540, 400), params=["$('Interpret GladePay response').last().json.payment_id",
                           "$('Interpret GladePay response').last().json.http_status",
                           "$('Interpret GladePay response').last().json.error_message"], always=True)
    w.connect("Route GladePay outcome", "Mark payment failed", 2)
    tg_send(w, "Send charge error", "={{ $('Start checkout').first().json.chat_id }}",
            "😕 Não consegui gerar o seu PIX agora. Por favor, tente novamente em alguns instantes tocando no botão abaixo.",
            (1760, 400), buttons=[[("🔄 Tentar novamente",
                                     {"callback_data": "=pay:{{ $('Start checkout').first().json.order_id }}"})]],
            on_error="continueRegularOutput")
    w.connect("Mark payment failed", "Send charge error")
    alert_code(w, "Build charge alert", (1980, 400), "'ERROR'", "gladepay_create_charge",
               "`Falha ao criar cobrança PIX (HTTP ${$('Interpret GladePay response').last().json.http_status ?? 'sem resposta'}): ${$('Interpret GladePay response').last().json.error_message}`",
               "{ order_id: $('Start checkout').first().json.order_id, payment_id: $('Start checkout').first().json.payment_id }")
    w.connect("Send charge error", "Build charge alert")

    # amount mismatch ao salvar
    alert_code(w, "Build save alert", (1980, -200), "'CRITICAL'", "gladepay_create_charge",
               "`Resposta da GladePay não pôde ser gravada: ${j.result}`",
               "{ order_id: $('Start checkout').first().json.order_id, payment_id: $('Start checkout').first().json.payment_id }")
    w.connect("Route saved payment", "Build save alert", 2)
    exec_wf(w, "Run 07 - Alerta", "errors", (2420, -50), wait=False)
    w.connect("Build save alert", "Run 07 - Alerta")
    w.connect("Build charge alert", "Run 07 - Alerta")
    tg_send(w, "Send save error", "={{ $('Start checkout').first().json.chat_id }}",
            "😕 Houve um problema ao registrar o seu PIX. Nossa equipe já foi avisada; tente novamente em alguns minutos.",
            (2200, -250), on_error="continueRegularOutput")
    w.connect("Route saved payment", "Send save error", 2)

    # --- outros estados
    code(w, "Build status message", r"""
const c = $json;
const MSG = {
  BUSY: '⏳ Sua cobrança está sendo gerada. Aguarde alguns segundos.',
  ALREADY_PAID: '✅ Este pedido já está pago! O link de acesso é enviado automaticamente aqui no chat.',
  PLAN_UNAVAILABLE: 'Este plano não está disponível no momento. Envie /start para ver os planos atuais.',
  ORDER_NOT_FOUND: 'Não encontrei esse pedido. Envie /start para recomeçar.',
  CUSTOMER_NOT_FOUND: 'Envie /start para começar.',
  INVALID_STATE: 'Este pedido não pode mais ser pago. Envie /start para fazer um novo pedido.',
};
return { json: {
  chat_id: c.chat_id || $('When called by bot').first().json.chat_id,
  text: MSG[c.action] || 'Não foi possível continuar. Envie /start para recomeçar.',
} };
""", (660, 500), each=True)
    w.connect("Route checkout action", "Build status message", 2)
    tg_send(w, "Send status message", "={{ $json.chat_id }}", "={{ $json.text }}", (880, 500))
    w.connect("Build status message", "Send status message")
    return w


# ===========================================================================
# Workflow 03 — Webhook GladePay
# ===========================================================================
def build_webhook():
    w = Workflow("webhook", "03 - Webhook GladePay")
    w.add("GladePay webhook", "n8n-nodes-base.webhook", 2,
          {"httpMethod": "POST", "path": "gladepay", "responseMode": "responseNode",
           "options": {"rawBody": True}}, (0, 300), webhookId=nid("webhook", "gladepay-webhook"))

    code(w, "Verify signature", r"""
// Assinatura GladePay: X-GladePay-Signature = "t=<unix>,v1=<hex>"
// v1 = HMAC-SHA256(secret, `${t}.${corpo bruto}`), comparação em tempo constante,
// janela anti-replay de 300 s. Requer NODE_FUNCTION_ALLOW_BUILTIN=crypto.
const fail = (reason) => [{ json: { valid: false, reason } }];
let crypto;
try { crypto = require('crypto'); } catch (e) { return fail('CRYPTO_NOT_ALLOWED (defina NODE_FUNCTION_ALLOW_BUILTIN=crypto)'); }
let secret = '';
try { secret = String($env.GLADEPAY_WEBHOOK_SECRET || ''); } catch (e) { return fail('ENV_ACCESS_BLOCKED (defina N8N_BLOCK_ENV_ACCESS_IN_NODE=false)'); }
if (secret.length < 8) return fail('WEBHOOK_SECRET_NOT_CONFIGURED');
const item = $input.first();
const headers = item.json.headers || {};

let raw;
try {
  raw = (await this.helpers.getBinaryDataBuffer(0, 'data')).toString('utf8');
} catch (e) {
  return fail('RAW_BODY_UNAVAILABLE');
}
if (!raw || raw.length > 16384) return fail('INVALID_BODY_SIZE');

const parts = {};
for (const seg of String(headers['x-gladepay-signature'] || '').split(',')) {
  const i = seg.indexOf('=');
  if (i > 0) parts[seg.slice(0, i).trim()] = seg.slice(i + 1).trim();
}
if (!/^\d{9,11}$/.test(parts.t || '') || !/^[0-9a-fA-F]{64}$/.test(parts.v1 || '')) return fail('MALFORMED_SIGNATURE');

const expected = Buffer.from(crypto.createHmac('sha256', secret).update(`${parts.t}.${raw}`).digest('hex'), 'hex');
const given = Buffer.from(parts.v1.toLowerCase(), 'hex');
if (expected.length !== given.length || !crypto.timingSafeEqual(expected, given)) return fail('BAD_SIGNATURE');

const age = Math.abs(Math.floor(Date.now() / 1000) - Number(parts.t));
if (age >= 300) return fail('STALE_TIMESTAMP');

let body;
try { body = JSON.parse(raw); } catch (e) { return fail('INVALID_JSON'); }
if (!body || typeof body !== 'object' || typeof body.id !== 'string' || typeof body.status !== 'string') return fail('MISSING_FIELDS');

const amount = Number(body.amount);           // webhook envia REAIS (decimal), não centavos
const amountCents = Number.isFinite(amount) ? Math.round(amount * 100) : null;
const eventHeader = String(headers['x-gladepay-event'] || '');
const eventId = /^[^:\s]{1,100}:[A-Z_]{2,32}$/.test(eventHeader) ? eventHeader : `${body.id}:${body.status}`;

return [{ json: {
  valid: true,
  event_id: eventId,
  tx_id: eventHeader.includes(':') ? eventHeader.split(':')[0] : null,
  public_id: body.id,
  status: String(body.status).toUpperCase(),
  type: String(body.type || ''),
  reference: typeof body.reference === 'string' ? body.reference : null,
  amount_cents: amountCents,
  payload: body,
} }];
""", (220, 300))
    w.connect("GladePay webhook", "Verify signature")

    if_node(w, "Signature valid?", "={{ $json.valid }}", ("boolean", "true"), (440, 300))
    w.connect("Verify signature", "Signature valid?")

    pg(w, "Store webhook event", """
INSERT INTO webhook_events (provider, event_id, transaction_id, event_status, payload)
VALUES ('GLADEPAY', $1, $2, $3, $4::jsonb)
ON CONFLICT (provider, event_id) DO UPDATE
   SET payload = EXCLUDED.payload
 WHERE webhook_events.processed_at IS NULL   -- reprocessa evento gravado mas não concluído
RETURNING id;
""", (660, 200), params=["$json.event_id", "$json.public_id", "$json.status", "$json.payload"],
       always=True, on_error="continueErrorOutput")
    w.connect("Signature valid?", "Store webhook event", 0)

    w.add("Respond 200", "n8n-nodes-base.respondToWebhook", 1.1,
          {"respondWith": "json", "responseBody": '{"received": true}', "options": {"responseCode": 200}},
          (880, 100))
    w.connect("Store webhook event", "Respond 200", 0)
    w.add("Respond 500", "n8n-nodes-base.respondToWebhook", 1.1,
          {"respondWith": "json", "responseBody": '{"received": false}', "options": {"responseCode": 500}},
          (880, 300))
    w.connect("Store webhook event", "Respond 500", 1)
    w.add("Respond 401", "n8n-nodes-base.respondToWebhook", 1.1,
          {"respondWith": "json", "responseBody": '{"error": "invalid signature"}', "options": {"responseCode": 401}},
          (660, 500))
    w.connect("Signature valid?", "Respond 401", 1)
    pg(w, "Log rejected webhook", """
INSERT INTO error_logs (severity, source, workflow_name, execution_id, message, context)
VALUES ('WARN', 'gladepay_webhook', $1, $2, 'Webhook rejeitado: ' || $3, '{}'::jsonb);
""", (880, 500), params=["$workflow.name", "String($execution.id)", "$('Verify signature').item.json.reason"],
       on_error="continueRegularOutput")
    w.connect("Respond 401", "Log rejected webhook")

    if_node(w, "New deposit event?",
            "={{ Boolean($json.id) && $('Verify signature').first().json.type === 'DEPOSIT' }}",
            ("boolean", "true"), (1100, 100))
    w.connect("Respond 200", "New deposit event?")

    pg(w, "Apply payment status", """
-- identifica só pelo publicId do corpo assinado; o cabeçalho X-GladePay-Event serve apenas para deduplicar
SELECT * FROM apply_payment_status($1, $2, $3, $4::integer, $5);
""", (1320, 0), params=["$('Verify signature').first().json.public_id", "null",
                         "$('Verify signature').first().json.status", "$('Verify signature').first().json.amount_cents",
                         "$('Verify signature').first().json.reference"])
    w.connect("New deposit event?", "Apply payment status", 0)

    pg(w, "Mark event processed", """
UPDATE webhook_events SET processed_at = now(), process_result = $2 WHERE id = $1::uuid
RETURNING $2::text AS result, $3::uuid AS order_id;
""", (1540, 0), params=["$('Store webhook event').first().json.id", "$json.result", "$json.order_id"])
    w.connect("Apply payment status", "Mark event processed")

    switch_expr(w, "Route payment result", 3, """={{ $json.result === 'APPROVED' ? 0 : (['DUPLICATE_PAYMENT','ORDER_NOT_PAYABLE','REFUNDED','PARTIALLY_REFUNDED','UNKNOWN_PAYMENT','REFERENCE_MISMATCH','AMOUNT_MISMATCH','INVALID_STATUS'].includes($json.result) ? 1 : 2) }}""",
                (1760, 0))
    w.connect("Mark event processed", "Route payment result")
    exec_wf(w, "Run 04 - Liberação de acesso", "access", (1980, -100))
    w.connect("Route payment result", "Run 04 - Liberação de acesso", 0)
    alert_code(w, "Build payment alert", (1980, 100),
               "(['UNKNOWN_PAYMENT','PARTIALLY_REFUNDED'].includes(j.result) ? 'WARN' : 'CRITICAL')",
               "gladepay_webhook",
               "`Webhook ${$('Verify signature').first().json.public_id} status ${$('Verify signature').first().json.status}: ${j.result}`",
               "{ order_id: j.order_id, public_id: $('Verify signature').first().json.public_id, reference: $('Verify signature').first().json.reference, amount_cents: $('Verify signature').first().json.amount_cents }")
    w.connect("Route payment result", "Build payment alert", 1)
    exec_wf(w, "Run 07 - Alerta", "errors", (2200, 100), wait=False)
    w.connect("Build payment alert", "Run 07 - Alerta")
    return w


# ===========================================================================
# Workflow 04 — Liberação de acesso
# ===========================================================================
def build_access():
    w = Workflow("access", "04 - Liberação de acesso")
    sub_trigger(w, "When payment approved", (0, 300))
    pg(w, "Claim access delivery", "SELECT * FROM claim_access_delivery($1::uuid);", (220, 300),
       params=["$json.order_id"], retry=False)
    w.connect("When payment approved", "Claim access delivery")
    switch_expr(w, "Route claim result", 3,
                "={{ $json.result === 'CLAIMED' ? 0 : ($json.result === 'MISSING_LINK' ? 1 : 2) }}", (440, 300))
    w.connect("Claim access delivery", "Route claim result")

    code(w, "Build access message", r"""
const esc = (s) => String(s ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
const d = $json;
const link = String(d.group_invite_link || '');
if (!/^https:\/\/t\.me\/\S+$/.test(link)) throw new Error('group_invite_link inválido para o pedido ' + d.order_id);
return { json: {
  order_id: d.order_id,
  chat_id: d.chat_id,
  link,
  text: [
    '✅ <b>Pagamento confirmado com sucesso!</b>',
    '',
    `Seu acesso ao plano <b>${esc(d.plan_name)}</b> já está liberado.`,
    '',
    'Clique no link abaixo para entrar no grupo exclusivo:',
    '',
    esc(link),
    '',
    'Obrigado pela compra!',
  ].join('\n'),
} };
""", (660, 200), each=True)
    w.connect("Route claim result", "Build access message", 0)
    tg_send(w, "Send access link", "={{ $json.chat_id }}", "={{ $json.text }}", (880, 200),
            buttons=[[("🚪 Entrar no grupo", {"url": "={{ $json.link }}"})]], on_error="continueErrorOutput")
    w.connect("Build access message", "Send access link")
    pg(w, "Mark access sent", """
UPDATE orders SET access_status = 'SENT', access_sent_at = now(), access_last_error = NULL
 WHERE id = $1::uuid AND access_status = 'SENDING'
RETURNING id;
""", (1100, 100), params=["$('Build access message').item.json.order_id"])
    w.connect("Send access link", "Mark access sent", 0)

    pg(w, "Mark access failed", """
WITH o AS (
  UPDATE orders SET access_status = 'FAILED', access_last_error = left($2, 500)
   WHERE id = $1::uuid AND access_status = 'SENDING'
  RETURNING id, customer_id
)
UPDATE customers c SET is_blocked = true, blocked_at = now()
  FROM o
 WHERE c.id = o.customer_id AND $3::boolean
RETURNING c.id;
""", (1100, 300), params=["$('Build access message').item.json.order_id",
                           "String($json.error?.message ?? $json.error ?? 'erro desconhecido')",
                           "/blocked|deactivated|chat not found/i.test(String($json.error?.message ?? $json.error ?? ''))"],
       always=True)
    w.connect("Send access link", "Mark access failed", 1)
    alert_code(w, "Build delivery alert", (1320, 300), "'CRITICAL'", "access_delivery",
               "`Falha ao entregar o link do pedido ${$('Build access message').first().json.order_id}. A conciliação tentará novamente.`",
               "{ order_id: $('Build access message').first().json.order_id }")
    w.connect("Mark access failed", "Build delivery alert")

    alert_code(w, "Build missing link alert", (660, 400), "'CRITICAL'", "access_delivery",
               "`Pedido ${j.order_id} PAGO, mas o plano \"${j.plan_name}\" não tem group_invite_link. Cadastre o link em plans; a conciliação reenviará.`",
               "{ order_id: j.order_id, attempt: j.access_attempts }")
    w.connect("Route claim result", "Build missing link alert", 1)
    exec_wf(w, "Run 07 - Alerta", "errors", (1540, 400), wait=False)
    w.connect("Build delivery alert", "Run 07 - Alerta")
    w.connect("Build missing link alert", "Run 07 - Alerta")

    if_node(w, "First attempt?", "={{ Number($('Claim access delivery').first().json.access_attempts) }}",
            ("number", "equals"), (880, 500), right=1)
    w.connect("Build missing link alert", "First attempt?")
    tg_send(w, "Notify access pending", "={{ $('Claim access delivery').first().json.chat_id }}",
            "=✅ <b>Pagamento confirmado!</b>\n\nEstamos finalizando a liberação do seu acesso ao plano <b>{{ $('Claim access delivery').first().json.plan_name.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;') }}</b>. Você receberá o link aqui neste chat em breve.",
            (1100, 500), on_error="continueRegularOutput")
    w.connect("First attempt?", "Notify access pending", 0)
    return w


# ===========================================================================
# Workflow 05 — Follow-up
# ===========================================================================
def build_followup():
    w = Workflow("followup", "05 - Follow-up de vendas abandonadas")
    schedule(w, "Every 5 minutes", 5, (0, 300))
    pg(w, "Find follow-up candidates", "SELECT * FROM followup_candidates();", (220, 300))
    w.connect("Every 5 minutes", "Find follow-up candidates")

    pg(w, "Claim follow-up attempt", """
INSERT INTO followup_messages (customer_id, order_id, attempt_number, message_type, status)
VALUES ($1::uuid, $2::uuid, $3::integer, CASE WHEN $2::uuid IS NULL THEN 'LEAD' ELSE 'ORDER' END, 'SENDING')
ON CONFLICT DO NOTHING
RETURNING id AS followup_id, customer_id, order_id, attempt_number, $4::boolean AS wants_discount;
""", (440, 300), params=["$json.customer_id", "$json.order_id", "$json.attempt_number", "$json.wants_discount"],
       independent=True)
    w.connect("Find follow-up candidates", "Claim follow-up attempt")

    if_node(w, "Wants discount?", "={{ $json.wants_discount }}", ("boolean", "true"), (660, 300))
    w.connect("Claim follow-up attempt", "Wants discount?")
    pg(w, "Reserve discount", """
SELECT r.result AS discount_result, $2::uuid AS followup_id, $3::uuid AS customer_id,
       $1::uuid AS order_id, $4::integer AS attempt_number
  FROM reserve_followup_discount($1::uuid) r;
""", (880, 200), params=["$json.order_id", "$json.followup_id", "$json.customer_id", "$json.attempt_number"],
       independent=True)
    w.connect("Wants discount?", "Reserve discount", 0)

    pg(w, "Load follow-up context", """
SELECT x.followup_id, x.customer_id, x.order_id, x.attempt_number, fc.*
  FROM (SELECT $1::uuid AS followup_id, $2::uuid AS customer_id, $3::uuid AS order_id, $4::integer AS attempt_number) x
  LEFT JOIN LATERAL followup_context(x.customer_id, x.order_id, x.attempt_number) fc ON true;
""", (1100, 300), params=["$json.followup_id", "$json.customer_id", "$json.order_id", "$json.attempt_number"],
       independent=True)
    w.connect("Reserve discount", "Load follow-up context")
    w.connect("Wants discount?", "Load follow-up context", 1)

    code(w, "Render follow-up message", JS_HELPERS + r"""

const d = $json;
const ids = { followup_id: d.followup_id, customer_id: d.customer_id, order_id: d.order_id };
if (!d.body || !d.chat_id || !d.message_type) {
  return { json: { ...ids, ready: false, error: 'NO_ACTIVE_TEMPLATE_OR_CUSTOMER' } };
}
const vars = {
  first_name: esc(d.first_name || ''),
  plan_name: esc(d.plan_name || ''),
  original_price: brl(d.original_amount_cents),
  final_price: brl(d.final_amount_cents),
  discount_valid_until: esc(fmtDate(d.discount_expires_at, d.timezone)),
};
let text = esc(d.body).replace(/\{(\w+)\}/g, (m, k) => (k in vars ? vars[k] : m));
text = text.replace(/,\s*!/g, '!').replace(/Oi,\s+!/g, 'Oi!');
return { json: {
  ...ids,
  ready: true,
  chat_id: d.chat_id,
  message_type: d.message_type,
  discount_id: d.discount_id || null,
  text: text.slice(0, 4000),
  button_text: String(d.button_text).slice(0, 60),
  callback_data: d.order_id ? `pay:${d.order_id}` : 'plans',
} };
""", (1320, 300), each=True)
    w.connect("Load follow-up context", "Render follow-up message")

    if_node(w, "Message ready?", "={{ $json.ready }}", ("boolean", "true"), (1540, 300))
    w.connect("Render follow-up message", "Message ready?")
    tg_send(w, "Send follow-up", "={{ $json.chat_id }}", "={{ $json.text }}", (1760, 200),
            buttons=[[("={{ $json.button_text }}", {"callback_data": "={{ $json.callback_data }}"})]],
            on_error="continueErrorOutput")
    w.connect("Message ready?", "Send follow-up", 0)

    pg(w, "Mark follow-up sent", """
WITH f AS (
  UPDATE followup_messages
     SET status = 'SENT', sent_at = now(), message = $2, message_type = $3, discount_id = $4::uuid
   WHERE id = $1::uuid
  RETURNING customer_id
)
UPDATE customers c SET last_contacted_at = now() FROM f WHERE c.id = f.customer_id
RETURNING c.id;
""", (1980, 100), params=["$('Render follow-up message').item.json.followup_id",
                           "$('Render follow-up message').item.json.text",
                           "$('Render follow-up message').item.json.message_type",
                           "$('Render follow-up message').item.json.discount_id"], independent=True)
    w.connect("Send follow-up", "Mark follow-up sent", 0)

    pg(w, "Mark follow-up failed", """
WITH f AS (
  UPDATE followup_messages SET status = 'FAILED', error_message = left($2, 500)
   WHERE id = $1::uuid
  RETURNING customer_id
)
UPDATE customers c SET is_blocked = true, blocked_at = now()
  FROM f
 WHERE c.id = f.customer_id AND $3::boolean
RETURNING c.id;
""", (1980, 300), params=["$('Render follow-up message').item.json.followup_id",
                           "String($json.error?.message ?? $json.error ?? 'erro desconhecido')",
                           "/blocked|deactivated|chat not found/i.test(String($json.error?.message ?? $json.error ?? ''))"],
       independent=True)
    w.connect("Send follow-up", "Mark follow-up failed", 1)
    w.connect("Message ready?", "Mark follow-up failed", 1)
    return w


# ===========================================================================
# Workflow 06 — Conciliação
# ===========================================================================
def build_reconcile():
    w = Workflow("reconcile", "06 - Conciliação de pagamentos")
    schedule(w, "Every 5 minutes", 5, (0, 300))

    pg(w, "Find payments to reconcile", """
UPDATE payments p
   SET last_checked_at = now(), check_count = p.check_count + 1
 WHERE p.id IN (
   SELECT id FROM payments
    WHERE status IN ('CREATED', 'PAID')
      AND (transaction_id IS NOT NULL OR public_id IS NOT NULL)
      AND created_at < now() - interval '2 minutes'
      AND created_at > now() - interval '3 days'
      AND (last_checked_at IS NULL OR last_checked_at < now() - interval '4 minutes')
      AND (status = 'PAID' OR expires_at IS NULL OR expires_at > now() - interval '1 day')
    ORDER BY last_checked_at NULLS FIRST, created_at
    LIMIT 100
    FOR UPDATE SKIP LOCKED)
RETURNING p.id, p.transaction_id, p.public_id, p.status,
          rtrim((SELECT value FROM app_settings WHERE key = 'gladepay_base_url'), '/') AS gladepay_base_url;
""", (220, 200))
    w.connect("Every 5 minutes", "Find payments to reconcile")

    w.add("GladePay: deposit status", "n8n-nodes-base.httpRequest", 4.2, {
        "method": "GET",
        "url": "={{ $json.gladepay_base_url }}/deposito/status",
        "authentication": "genericCredentialType",
        "genericAuthType": "httpHeaderAuth",
        "sendQuery": True,
        "queryParameters": {"parameters": [{"name": "txId", "value": "={{ $json.transaction_id || $json.public_id }}"}]},
        "options": {
            "timeout": 15000,
            "batching": {"batch": {"batchSize": 10, "batchInterval": 1000}},
            "response": {"response": {"fullResponse": True, "neverError": True, "responseFormat": "json"}},
        },
    }, (440, 200), credentials=CRED_GP, retryOnFail=True, maxTries=2, waitBetweenTries=2000,
        onError="continueRegularOutput")
    w.connect("Find payments to reconcile", "GladePay: deposit status")

    code(w, "Interpret status", r"""
const KNOWN = ['CREATED', 'PAID', 'SETTLED', 'EXPIRED', 'REFUNDED', 'PARTIALLY_REFUNDED', 'REJECTED', 'FAILED'];
const p = $('Find payments to reconcile').item.json;
const body = $json.body && typeof $json.body === 'object' ? $json.body : {};
const status = typeof body.status === 'string' ? body.status.toUpperCase() : null;
const ok = Number($json.statusCode) === 200 && KNOWN.includes(status);
return { json: {
  ok,
  changed: ok && status !== p.status,
  payment_id: p.id,
  public_id: p.public_id,
  transaction_id: p.transaction_id,
  status,
  http_status: Number($json.statusCode) || null,
} };
""", (660, 200), each=True)
    w.connect("GladePay: deposit status", "Interpret status")

    if_node(w, "Status changed?", "={{ $json.changed }}", ("boolean", "true"), (880, 200))
    w.connect("Interpret status", "Status changed?")
    code(w, "Summarize API failures", r"""
// Um alerta por execução quando a consulta de status falha (ex.: API key inválida = 401).
const failed = $input.all().map((i) => i.json).filter((j) => !j.ok);
if (failed.length === 0) return [];
const byStatus = {};
for (const f of failed) byStatus[f.http_status ?? 'sem resposta'] = (byStatus[f.http_status ?? 'sem resposta'] || 0) + 1;
const auth = failed.some((f) => f.http_status === 401 || f.http_status === 403);
return [{ json: {
  severity: auth ? 'CRITICAL' : 'WARN',
  source: 'reconciliation',
  workflow_name: $workflow.name,
  execution_id: String($execution.id),
  message: `Consulta de status GladePay falhou para ${failed.length} cobrança(s): ` +
    Object.entries(byStatus).map(([k, v]) => `HTTP ${k} x${v}`).join(', ') +
    (auth ? '. Verifique a credencial "GladePay API Key".' : ''),
  context: { payment_ids: failed.slice(0, 20).map((f) => f.payment_id) },
} }];
""", (880, 400))
    w.connect("Interpret status", "Summarize API failures")
    pg(w, "Apply payment status", """
SELECT * FROM apply_payment_status($1, $2, $3, NULL, NULL);
""", (1100, 100), params=["$json.public_id", "$json.transaction_id", "$json.status"], independent=True)
    w.connect("Status changed?", "Apply payment status", 0)

    switch_expr(w, "Route payment result", 3, """={{ $json.result === 'APPROVED' ? 0 : (['DUPLICATE_PAYMENT','ORDER_NOT_PAYABLE','REFUNDED','PARTIALLY_REFUNDED','UNKNOWN_PAYMENT','REFERENCE_MISMATCH','AMOUNT_MISMATCH','INVALID_STATUS'].includes($json.result) ? 1 : 2) }}""",
                (1320, 100))
    w.connect("Apply payment status", "Route payment result")
    code(w, "Pick order id", "return { json: { order_id: $json.order_id } };", (1540, 0), each=True)
    w.connect("Route payment result", "Pick order id", 0)
    exec_wf(w, "Run 04 - Liberação de acesso", "access", (1760, 0))
    w.connect("Pick order id", "Run 04 - Liberação de acesso")
    alert_code(w, "Build payment alert", (1540, 200),
               "(['UNKNOWN_PAYMENT','PARTIALLY_REFUNDED'].includes(j.result) ? 'WARN' : 'CRITICAL')",
               "reconciliation", "`Conciliação: pagamento ${j.payment_id} -> ${j.new_status}: ${j.result}`",
               "{ order_id: j.order_id, payment_id: j.payment_id }")
    w.connect("Route payment result", "Build payment alert", 1)
    exec_wf(w, "Run 07 - Alerta", "errors", (1760, 200), wait=False)
    w.connect("Build payment alert", "Run 07 - Alerta")
    w.connect("Summarize API failures", "Run 07 - Alerta")

    # Entregas pendentes (webhook processado mas envio falhou, link ausente, crash no meio)
    pg(w, "Find undelivered accesses", """
SELECT id AS order_id
  FROM orders
 WHERE status = 'PAID'
   AND access_status IN ('PENDING', 'FAILED', 'SENDING')
   AND access_attempts < 10
   AND paid_at > now() - interval '7 days'
   AND updated_at < now() - interval '4 minutes'
   AND (access_status <> 'SENDING' OR access_claimed_at < now() - interval '10 minutes')
 ORDER BY paid_at
 LIMIT 50;
""", (220, 500))
    w.connect("Every 5 minutes", "Find undelivered accesses")
    exec_wf(w, "Run 04 - Retry delivery", "access", (440, 500))
    w.connect("Find undelivered accesses", "Run 04 - Retry delivery")
    return w


# ===========================================================================
# Workflow 07 — Tratamento de erros e alertas
# ===========================================================================
def build_errors():
    w = Workflow("errors", "07 - Tratamento de erros e alertas", error_workflow=False)
    w.add("Error Trigger", "n8n-nodes-base.errorTrigger", 1, {}, (0, 200))
    sub_trigger(w, "When alert raised", (0, 400))

    code(w, "Normalize error", r"""
// Remove segredos antes de gravar/enviar (token do bot, API key, Bearer, senhas).
const scrub = (s) => String(s ?? '')
  .replace(/bot\d{5,}:[A-Za-z0-9_-]{20,}/g, 'bot***')
  .replace(/gp_(live|test)_[A-Za-z0-9]+/gi, 'gp_***')
  .replace(/Bearer\s+[A-Za-z0-9._~+\/=-]+/gi, 'Bearer ***')
  .replace(/("?(password|senha|secret|token|apikey|api_key)"?\s*[:=]\s*)"?[^"\s,}]+"?/gi, '$1***');
const SEV = ['INFO', 'WARN', 'ERROR', 'CRITICAL'];
const out = [];
for (const item of $input.all()) {
  const j = item.json || {};
  let rec;
  if (j.execution || j.trigger) {
    const ex = j.execution || {};
    const err = ex.error || (j.trigger && j.trigger.error) || {};
    rec = {
      severity: 'ERROR',
      source: 'n8n_error_trigger',
      workflow_name: j.workflow?.name ?? null,
      execution_id: ex.id != null ? String(ex.id) : null,
      node_name: err.node?.name ?? ex.lastNodeExecuted ?? null,
      message: err.message || err.description || 'Erro desconhecido',
      context: { workflow_id: j.workflow?.id ?? null, mode: ex.mode ?? null, url: ex.url ?? null },
    };
  } else {
    rec = {
      severity: SEV.includes(j.severity) ? j.severity : 'ERROR',
      source: String(j.source || 'business_alert').slice(0, 100),
      workflow_name: j.workflow_name ?? null,
      execution_id: j.execution_id ?? null,
      node_name: null,
      message: j.message || 'Alerta sem mensagem',
      context: j.context && typeof j.context === 'object' ? j.context : {},
    };
  }
  rec.message = scrub(rec.message).slice(0, 2000);
  rec.context = JSON.parse(scrub(JSON.stringify(rec.context)));
  out.push({ json: rec });
}
return out;
""", (220, 300))
    w.connect("Error Trigger", "Normalize error")
    w.connect("When alert raised", "Normalize error")

    pg(w, "Insert error log", """
INSERT INTO error_logs (severity, source, workflow_name, execution_id, node_name, message, context)
VALUES ($1, $2, $3, $4, $5, $6, $7::jsonb)
RETURNING id, severity, source, workflow_name, execution_id, node_name, message,
          NULLIF(btrim((SELECT value FROM app_settings WHERE key = 'admin_telegram_chat_id')), '') AS admin_chat_id;
""", (440, 300), params=["$json.severity", "$json.source", "$json.workflow_name", "$json.execution_id",
                          "$json.node_name", "$json.message", "$json.context"], independent=True)
    w.connect("Normalize error", "Insert error log")

    if_node(w, "Notify admin?",
            "={{ Boolean($json.admin_chat_id) && ['WARN','ERROR','CRITICAL'].includes($json.severity) }}",
            ("boolean", "true"), (660, 300))
    w.connect("Insert error log", "Notify admin?")
    code(w, "Build admin message", r"""
const esc = (s) => String(s ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
const j = $json;
const icon = { WARN: '⚠️', ERROR: '❌', CRITICAL: '🚨' }[j.severity] || 'ℹ️';
const lines = [`${icon} <b>${esc(j.severity)}</b> — ${esc(j.source)}`];
if (j.workflow_name) lines.push(`Workflow: ${esc(j.workflow_name)}`);
if (j.node_name) lines.push(`Node: ${esc(j.node_name)}`);
if (j.execution_id) lines.push(`Execução: ${esc(j.execution_id)}`);
lines.push('', esc(j.message).slice(0, 3000));
return { json: { log_id: j.id, chat_id: j.admin_chat_id, text: lines.join('\n') } };
""", (880, 200), each=True)
    w.connect("Notify admin?", "Build admin message", 0)
    tg_send(w, "Send admin alert", "={{ $json.chat_id }}", "={{ $json.text }}", (1100, 200),
            on_error="continueRegularOutput")
    w.connect("Build admin message", "Send admin alert")
    pg(w, "Mark notified", "UPDATE error_logs SET notified_at = now() WHERE id = $1::uuid;", (1320, 200),
       params=["$('Build admin message').item.json.log_id"], independent=True, retry=False)
    w.connect("Send admin alert", "Mark notified")
    return w


def main():
    OUT_DIR.mkdir(exist_ok=True)
    builders = [("01-bot-telegram", build_bot), ("02-criar-cobranca-pix", build_pix),
                ("03-webhook-gladepay", build_webhook), ("04-liberacao-acesso", build_access),
                ("05-followup", build_followup), ("06-conciliacao", build_reconcile),
                ("07-erros-alertas", build_errors)]
    all_wf = []
    for fname, fn in builders:
        wf = fn().to_json()
        all_wf.append(wf)
        (OUT_DIR / f"{fname}.json").write_text(json.dumps(wf, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    # Consolidado: array aceito por `n8n import:workflow --input=workflow.json`
    (ROOT / "workflow.json").write_text(json.dumps(all_wf, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"{len(all_wf)} workflows gerados em {OUT_DIR} e workflow.json")


if __name__ == "__main__":
    main()
