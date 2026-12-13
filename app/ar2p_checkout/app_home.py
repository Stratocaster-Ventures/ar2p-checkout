"""App home: the embedded admin page. Verify the ID token, hold an offline token, render the shell.

API Gateway HTTP API (payload v2.0) → this Lambda. Routes:
- `GET /auth/patch-id-token`: the bounce page `shopifyapp` redirects to when a document request has no (or a
  stale) `id_token`; App Bridge gets a fresh one and reloads.
- `GET /app`, `GET /app/{proxy+}`: verify, token-exchange if needed, return HTML with the CSP
  `frame-ancestors` header `verify_app_home_req` builds for this shop and admin.shopify.com.
- `POST /app/api/pey`: save the shop's Pey key and webhook secret (`pey_setup`). A fetch from the page with
  `Authorization: Bearer <shopify.idToken()>`: the same verifier and claim checks; no token exchange.
- `POST`/`GET /app/api/self-test`: start / poll the $0.01 self-test (`self_test`), authenticated the same way.
- `GET /app/api/agents-md`: fetch the store's public `/agents.md` and compare our section with the one for the
  shop's current flags (`agents_md`), same auth. Served by the existing `GET /app/{proxy+}` route.
- `POST /app/api/agent-open`: turn the open tier on or off (`agentOpenEnabled`, ADR 014), same auth.

ID token rules (shopify.dev "ID tokens", checked Dec 1, 2026): HS256 with the client secret; `exp` future,
`nbf` past; `aud` = client id; `iss` and `dest` hostnames match. `shopifyapp` checks the signature
(HS256 only, so `alg: none` fails), exp/nbf (10 s leeway) and aud. We add: iss/dest match, a myshopify
`dest`, exp and nbf required, and the `shop` query parameter matching `dest`.
"""

from __future__ import annotations

import base64
import html
import json
import os
import re
from datetime import UTC, datetime
from string import Template
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
from aws_lambda_powertools import Logger
from botocore.config import Config
from botocore.exceptions import ClientError
from shopify_app.types import RequestInput, Res

from ar2p_checkout import agents_md, pey_setup, self_test, shop_tokens

logger = Logger(service="app-home")

PATCH_ID_TOKEN_PATH = "/auth/patch-id-token"  # noqa: S105 - a URL path, not a secret
PEY_API_PATH = "/app/api/pey"
SELF_TEST_PATH = "/app/api/self-test"
AGENTS_MD_PATH = "/app/api/agents-md"
AGENT_OPEN_PATH = "/app/api/agent-open"
_SHOP_DOMAIN = re.compile(r"^[a-z0-9][a-z0-9-]*\.myshopify\.com$")
_AWS_CONFIG = Config(connect_timeout=1, read_timeout=2, retries={"max_attempts": 2, "mode": "standard"})

# App Bridge and Polaris web components from Shopify's CDN (shopify.dev "Versioning for web components",
# checked Dec 1, 2026: `polaris-1.js` is the stable Polaris 1 channel; App Bridge is unversioned).
APP_BRIDGE = "https://cdn.shopify.com/shopifycloud/app-bridge.js"
POLARIS = "https://cdn.shopify.com/shopifycloud/polaris-1.js"
PAGE = Template("""<!doctype html>
<html lang="es">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="shopify-api-key" content="$client_id">
<script src="$app_bridge"></script>
<script src="$polaris"></script>
<title>AR2P Checkout</title>
</head>
<body>
<s-page heading="AR2P Checkout">
<s-section heading="1 · Conecta tu llave">
<s-stack direction="inline" gap="small-200" alignItems="center">
<s-box id="pey-key-done" display="$key_done">
<s-badge tone="success" icon="check-circle">Listo</s-badge></s-box>
<s-text id="pey-key-status" color="subdued" data-none="$key_none">$key_status</s-text>
</s-stack>
<s-box id="pey-key-detail" display="$key_open"><s-stack gap="base">
<s-paragraph>Crea en portal.pey.mx una llave de API solo para esta tienda y pégala aquí.</s-paragraph>
<s-paragraph color="subdued">
pey permite una URL de webhook por llave: no uses la de otra integración.</s-paragraph>
<s-password-field id="pey-key" label="Llave de API de pey" autocomplete="off"></s-password-field>
<s-box><s-button id="pey-key-save" variant="primary">Guardar llave</s-button></s-box>
<s-paragraph id="pey-key-error" tone="critical"></s-paragraph>
</s-stack></s-box>
<s-box id="pey-key-more" display="$key_done">
<s-button id="pey-key-edit" variant="tertiary">Cambiar llave</s-button></s-box>
</s-section>
<s-section heading="2 · Webhook">
<s-stack direction="inline" gap="small-200" alignItems="center">
<s-box id="pey-whsec-done" display="$secret_done">
<s-badge tone="success" icon="check-circle">Listo</s-badge></s-box>
<s-text id="pey-whsec-status" color="subdued" data-none="$secret_none">$secret_status</s-text>
</s-stack>
<s-box id="pey-whsec-detail" display="$secret_open"><s-stack gap="base">
<s-paragraph>Copia esta URL y pégala en
portal.pey.mx → Desarrollador → ⚙ en tu llave → URL del Webhook.</s-paragraph>
<s-stack direction="inline" gap="base" alignItems="center">
<s-text type="strong" id="pey-webhook-url">$webhook_url</s-text>
<s-button id="pey-copy" icon="clipboard" accessibilityLabel="Copiar la URL del webhook">Copiar</s-button>
</s-stack>
<s-paragraph>Luego pega aquí el secreto del webhook que te muestra pey.</s-paragraph>
<s-password-field id="pey-whsec" label="Secreto del webhook (whsec_…)" autocomplete="off"></s-password-field>
<s-box><s-button id="pey-whsec-save" variant="primary">Guardar secreto</s-button></s-box>
<s-paragraph id="pey-whsec-error" tone="critical"></s-paragraph>
</s-stack></s-box>
<s-box id="pey-whsec-more" display="$secret_done">
<s-button id="pey-whsec-edit" variant="tertiary">Ver URL y cambiar secreto</s-button></s-box>
</s-section>
<s-section heading="3 · Prueba de $$0.01">
<s-stack direction="inline" gap="small-200" alignItems="center">
<s-box id="st-badge-box" display="$st_badge_shown">
<s-badge id="st-badge" tone="$st_tone">$st_label</s-badge></s-box>
<s-box id="st-spinner" display="$st_spinner">
<s-spinner accessibilityLabel="Esperando aprobación"></s-spinner></s-box>
<s-text id="st-status" fontVariantNumeric="tabular-nums" data-status="$st_status" data-labels="$st_labels"
aria-live="polite">$st_message</s-text>
</s-stack>
<s-box id="st-detail" display="$st_open"><s-stack gap="base">
<s-paragraph>Te enviamos un cobro de $$0.01 MXN con tu propia llave.
Apruébalo en tu app bancaria.</s-paragraph>
<s-paragraph color="subdued">Las ventas reales se activan cuando la prueba se completa.</s-paragraph>
<s-text-field id="st-phone" label="Tu celular (10 dígitos)" inputmode="tel"></s-text-field>
<s-box><s-button id="st-send" variant="primary">Enviar prueba de $$0.01 MXN</s-button></s-box>
</s-stack></s-box>
<s-box id="st-more" display="$st_done">
<s-button id="st-again" variant="tertiary">Repetir prueba</s-button></s-box>
</s-section>
<s-section heading="4 · Hazte visible para agentes">
<s-stack direction="inline" gap="small-200" alignItems="center">
<s-box id="am-done" display="none">
<s-badge tone="success" icon="check-circle">Listo</s-badge></s-box>
<s-text id="am-status" color="subdued" aria-live="polite"></s-text>
</s-stack>
<s-box id="am-detail" display="auto"><s-stack gap="base">
<s-paragraph>Los agentes de IA leen el archivo agents.md de tu tienda.
Agrega esta plantilla para que sepan que aceptas Pagar con CoDi (pey).</s-paragraph>
<s-paragraph color="subdued">La plantilla conserva lo que Shopify ya publica para agentes y agrega una
sección de CoDi. Si cambias de tema, vuelve a agregarla.</s-paragraph>
<s-text-area id="am-template" label="Plantilla agents.md.liquid" value="$agents_md" rows="12"
readOnly></s-text-area>
<s-box>
<s-button id="am-copy" icon="clipboard" accessibilityLabel="Copiar la plantilla">Copiar</s-button></s-box>
<s-ordered-list>
<s-list-item>En tu admin, abre Tienda online → Temas → ⋯ en tu tema publicado → Editar código.
</s-list-item>
<s-list-item>En Templates, elige Nuevo archivo, escribe agents.md.liquid, pega la plantilla y guarda. Si el
archivo ya existe, reemplaza su contenido.</s-list-item>
<s-list-item>Vuelve aquí y presiona Verificar.</s-list-item>
</s-ordered-list>
<s-box><s-button id="am-verify" variant="primary">Verificar</s-button></s-box>
</s-stack></s-box>
<s-box id="am-more" display="none">
<s-button id="am-edit" variant="tertiary">Ver plantilla</s-button></s-box>
</s-section>
<s-section heading="5 · Cobros CoDi de cualquier agente">
<s-stack gap="base">
<s-switch id="ao-switch"
label="Permitir que cualquier agente compatible con UCP envíe solicitudes de cobro CoDi"
details="$ao_details" $ao_checked></s-switch>
<s-box id="ao-sales-off" display="$ao_sales_off">
<s-paragraph color="subdued">Las ventas con agentes aún no están activas en esta tienda.</s-paragraph></s-box>
</s-stack>
</s-section>
</s-page>
<script>
// Inline is allowed: verify_app_home_req's CSP sets only frame-ancestors.
// Responses go in via textContent only.
// Each section saves its own field; POST /app/api/pey accepts either one.
const vis = (id, on) => { document.getElementById(id).display = on ? "auto" : "none"; };
// A done step shows its success badge and folds its detail behind one tertiary button.
const fold = (step, done) => {
  vis(step + "-done", done);
  vis(step + "-more", done);
  vis(step + "-detail", !done);
};
for (const step of ["pey-key", "pey-whsec", "st", "am"]) {
  document.getElementById(step === "st" ? "st-again" : step + "-edit").addEventListener("click", () => {
    vis(step + "-detail", true);
    vis(step + "-more", false);
  });
}
const saved = (step, text) => {
  const el = document.getElementById(step + "-status");
  el.textContent = text;
  fold(step, text !== el.dataset.none);
};
const saveField = (field, bodyKey) => {
  const btn = document.getElementById(field + "-save");
  btn.addEventListener("click", async () => {
    const input = document.getElementById(field);
    const err = document.getElementById(field + "-error");
    btn.loading = true;
    err.textContent = "";
    try {
      const res = await fetch("/app/api/pey", {
        method: "POST",
        headers: {"Authorization": "Bearer " + (await shopify.idToken()), "Content-Type": "application/json"},
        body: JSON.stringify({[bodyKey]: input.value || ""}),
      });
      const out = await res.json().catch(() => ({}));
      if (!res.ok) {
        err.textContent = out.message || "No pudimos guardar. Intenta de nuevo.";
        return;
      }
      input.value = "";
      saved("pey-key", out.keyStatus);
      saved("pey-whsec", out.secretStatus);
      shopify.toast.show("Guardado");
    } catch (e) {
      err.textContent = "No pudimos guardar. Intenta de nuevo.";
    } finally {
      btn.loading = false;
    }
  });
};
saveField("pey-key", "apiKey");
saveField("pey-whsec", "webhookSecret");
document.getElementById("pey-copy").addEventListener("click", async () => {
  try {
    await navigator.clipboard.writeText(document.getElementById("pey-webhook-url").textContent.trim());
    shopify.toast.show("URL copiada");
  } catch (e) {
    shopify.toast.show("No pudimos copiar. Selecciona la URL y cópiala.", {isError: true});
  }
});
// $$0.01 self-test: start with POST, then GET every 3 s while pending (the server polls Pey).
(() => {
  const btn = document.getElementById("st-send");
  const out = document.getElementById("st-status");
  const badge = document.getElementById("st-badge");
  const labels = JSON.parse(out.dataset.labels);  // SELF_TEST_LABELS: status → [label, tone]
  const auth = async () => ({"Authorization": "Bearer " + (await shopify.idToken())});
  let timer = null;
  const show = (res) => {
    const label = labels[res.status];
    out.textContent = res.message || "";
    out.dataset.status = res.status || "";
    vis("st-badge-box", Boolean(label));
    if (label) [badge.textContent, badge.tone] = label;
    vis("st-spinner", res.status === "pending");
    if (res.status === "passed") { vis("st-detail", false); vis("st-more", true); }
    clearTimeout(timer);
    if (res.status === "pending") timer = setTimeout(poll, 3000);
  };
  const poll = async () => {
    try {
      const res = await fetch("/app/api/self-test", {headers: await auth()});
      show(await res.json());
    } catch (e) {
      timer = setTimeout(poll, 3000);  // a network blip: keep waiting
    }
  };
  btn.addEventListener("click", async () => {
    btn.loading = true;
    try {
      const res = await fetch("/app/api/self-test", {
        method: "POST",
        headers: {...(await auth()), "Content-Type": "application/json"},
        body: JSON.stringify({phone: document.getElementById("st-phone").value || ""}),
      });
      show(await res.json());
    } catch (e) {
      show({status: "", message: "No pudimos enviar la prueba. Intenta de nuevo."});
    } finally {
      btn.loading = false;
    }
  });
  if (out.dataset.status === "pending") poll();
})();
// Step 4: the server reads the store's public /agents.md and looks for our section.
(() => {
  const btn = document.getElementById("am-verify");
  const out = document.getElementById("am-status");
  const verify = async (quiet) => {
    btn.loading = true;
    try {
      const res = await fetch("/app/api/agents-md", {
        headers: {"Authorization": "Bearer " + (await shopify.idToken())},
      });
      const body = await res.json();
      if (["done", "outdated"].includes(body.status) || !quiet) out.textContent = body.message || "";
      fold("am", body.status === "done");
    } catch (e) {
      if (!quiet) out.textContent = "No pudimos revisar tu tienda. Intenta de nuevo.";
    } finally {
      btn.loading = false;
    }
  };
  btn.addEventListener("click", () => verify(false));
  document.getElementById("am-copy").addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(document.getElementById("am-template").value);
      shopify.toast.show("Plantilla copiada");
    } catch (e) {
      shopify.toast.show("No pudimos copiar. Selecciona el texto y cópialo.", {isError: true});
    }
  });
  verify(true);  // on load: a store that already has the section shows Listo without a click
})();
// Step 5: the open-tier switch. The agents.md section depends on it, so step 4 reopens with the new template.
(() => {
  const sw = document.getElementById("ao-switch");
  sw.addEventListener("change", async () => {
    const enabled = sw.checked;
    sw.disabled = true;
    try {
      const res = await fetch("/app/api/agent-open", {
        method: "POST",
        headers: {"Authorization": "Bearer " + (await shopify.idToken()), "Content-Type": "application/json"},
        body: JSON.stringify({enabled}),
      });
      const out = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(out.message || "");
      document.getElementById("am-template").value = out.template;
      document.getElementById("am-status").textContent =
        "Tu plantilla cambió: cópiala de nuevo en agents.md.liquid.";
      fold("am", false);
      shopify.toast.show(out.message);
    } catch (e) {
      sw.checked = !enabled;
      shopify.toast.show(e.message || "No pudimos guardar. Intenta de nuevo.", {isError: true});
    } finally {
      sw.disabled = false;
    }
  });
})();
</script>
</body>
</html>
""")


_app = shop_tokens.shopify_app


def _http(res: Res, extra_headers: dict[str, str] | None = None) -> dict[str, Any]:
    return {"statusCode": res.status, "headers": {**res.headers, **(extra_headers or {})}, "body": res.body}


def _json_body(event: dict[str, Any]) -> dict[str, Any]:
    raw = event.get("body") or ""
    try:
        data = json.loads(base64.b64decode(raw) if event.get("isBase64Encoded") else raw)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _unauthorized() -> dict[str, Any]:
    return {"statusCode": 401, "headers": {}, "body": "Unauthorized"}


def _claims_problem(claims: dict[str, Any], query: str) -> str | None:
    """What `shopifyapp` leaves unchecked. None if the claims are fine, else a log code."""
    if not isinstance(claims.get("exp"), int) or not isinstance(claims.get("nbf"), int):
        return "missing_exp_or_nbf"
    dest = urlparse(str(claims.get("dest", ""))).hostname or ""
    if not _SHOP_DOMAIN.match(dest):
        return "invalid_dest"
    if (urlparse(str(claims.get("iss", ""))).hostname or "") != dest:
        return "iss_dest_mismatch"
    shop_param = parse_qs(query).get("shop", [dest])[0]
    if shop_param != dest:
        return "shop_param_mismatch"
    return None


# UI standard (docs/features/merchant-onboarding.md): the product-wide label and badge tone per self-test
# status. "none" has no badge; the specific reason stays in the status text.
SELF_TEST_LABELS = {
    "pending": ("Esperando aprobación", "info"),
    "passed": ("Pagado", "success"),
    "expired": ("Expiró", "warning"),
    "failed": ("No se pudo cobrar", "critical"),
}


# Spanish copy: docs/features/merchant-onboarding.md, section 5.
MSG_AGENT_OPEN_BAD = "Indica si quieres activar o desactivar los cobros de cualquier agente."
MSG_AGENT_OPEN_ON = "Cobros CoDi de cualquier agente activados."
MSG_AGENT_OPEN_OFF = "Cobros CoDi de cualquier agente desactivados."
AGENT_OPEN_DETAILS = (
    "El comprador aprueba cada pago en su banco y aplican límites: un tope por pedido y un máximo de "
    "solicitudes por celular."
)


def agent_open(shop: str, body: dict[str, Any], domain_name: str) -> tuple[int, dict[str, Any]]:
    """(status, JSON body) for `POST /app/api/agent-open`: one conditional write, only while ACTIVE.
    Twice = same state (last write wins)."""
    enabled = body.get("enabled")
    if not isinstance(enabled, bool):
        return 400, {"code": "bad_body", "message": MSG_AGENT_OPEN_BAD}
    try:
        out = shop_tokens._ddb().update_item(
            TableName=os.environ["SHOPS_TABLE_NAME"],
            Key={"shop": {"S": shop}},
            UpdateExpression="SET agentOpenEnabled = :e, agentOpenChangedAt = :at",
            ConditionExpression="#s = :active",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={
                ":e": {"BOOL": enabled},
                ":at": {"S": datetime.now(UTC).isoformat()},
                ":active": {"S": "ACTIVE"},
            },
            ReturnValues="ALL_NEW",
        )
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise
        logger.warning(
            "Agent open refused", extra={"event": "shop.agent_open_refused", "code": "shop_not_active"}
        )
        return 409, {"code": "shop_not_active", "message": pey_setup.MSG_NOT_ACTIVE}
    logger.info("Agent open changed", extra={"event": "shop.agent_open_changed", "enabled": enabled})
    return 200, {
        "enabled": enabled,
        "template": agents_md.shop_template(out["Attributes"], domain_name),
        "message": MSG_AGENT_OPEN_ON if enabled else MSG_AGENT_OPEN_OFF,
    }


def _shown(on: bool) -> str:
    """An `s-box` `display` value."""
    return "auto" if on else "none"


def render_page(item: dict[str, Any] | None, domain_name: str) -> str:
    """The page for a raw `Shops` item: statuses and last 4 only, never a secret, never a Pey call."""
    key_status, secret_status = pey_setup.statuses(item)
    key_done, secret_done = key_status != pey_setup.KEY_NONE, secret_status != pey_setup.SECRET_NONE
    shop_key = (item or {}).get("shopKey", {}).get("S", "")
    # The stored status only: rendering the page never calls Pey (the page's script polls).
    st = self_test.view_raw(item)
    label, tone = SELF_TEST_LABELS.get(st["status"], ("", "auto"))
    values = {
        "client_id": os.environ["SHOPIFY_CLIENT_ID"],
        "app_bridge": APP_BRIDGE,
        "polaris": POLARIS,
        "webhook_url": f"https://{domain_name}/pey/webhooks/{shop_key}",
        "key_status": key_status,
        "key_none": pey_setup.KEY_NONE,
        "key_done": _shown(key_done),
        "key_open": _shown(not key_done),
        "secret_status": secret_status,
        "secret_none": pey_setup.SECRET_NONE,
        "secret_done": _shown(secret_done),
        "secret_open": _shown(not secret_done),
        "st_status": st["status"],
        "st_message": st["message"],
        "st_label": label,
        "st_tone": tone,
        "st_labels": json.dumps(SELF_TEST_LABELS, ensure_ascii=False),
        "st_badge_shown": _shown(bool(label)),
        "st_spinner": _shown(st["status"] == "pending"),
        "st_done": _shown(st["status"] == "passed"),
        "st_open": _shown(st["status"] != "passed"),
        "agents_md": agents_md.shop_template(item, domain_name),
        "ao_details": AGENT_OPEN_DETAILS,
        "ao_checked": "checked" if (item or {}).get("agentOpenEnabled", {}).get("BOOL") is True else "",
        "ao_sales_off": _shown((item or {}).get("agentSalesEnabled", {}).get("BOOL") is not True),
    }
    return PAGE.substitute({k: html.escape(v, quote=True) for k, v in values.items()})


@logger.inject_lambda_context(clear_state=True)
def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    path = event.get("rawPath", "")
    query = event.get("rawQueryString", "")
    request: RequestInput = {
        "method": event["requestContext"]["http"]["method"],
        "headers": headers,
        "url": f"https://{event['requestContext']['domainName']}{path}" + (f"?{query}" if query else ""),
        "body": "",
    }
    app = _app()

    if path == PATCH_ID_TOKEN_PATH:
        patch = app.app_home_patch_id_token(request)
        return _http(patch.response)

    result = app.verify_app_home_req(request, PATCH_ID_TOKEN_PATH)
    if not result.ok or result.id_token is None:
        # 302 to the bounce page for a document request, 401 for a fetch. Never log the request.
        logger.warning(
            "App home request not verified", extra={"event": "app_home.unverified", "code": result.log.code}
        )
        return _http(result.response)

    problem = _claims_problem(result.id_token.claims, query)
    if problem:
        logger.warning("ID token claims rejected", extra={"event": "app_home.unverified", "code": problem})
        return _unauthorized()

    shop = shop_tokens.domain(str(result.shop))
    logger.append_keys(shop=shop)
    if path == PEY_API_PATH:
        # Bearer only: a document request (id_token in the query) must not write. CSRF: the bearer ID token.
        if request["method"] != "POST" or not headers.get("authorization", "").startswith("Bearer "):
            return {"statusCode": 405, "headers": {}, "body": ""}
        status, out = pey_setup.handle(shop, _json_body(event))
        return {
            "statusCode": status,
            "headers": {"Content-Type": "application/json"},
            "body": json.dumps(out),
        }
    if path == SELF_TEST_PATH:
        # Bearer only, like the Pey save: a link can't send a push or make us poll Pey.
        bearer = headers.get("authorization", "").startswith("Bearer ")
        if request["method"] not in ("GET", "POST") or not bearer:
            return {"statusCode": 405, "headers": {}, "body": ""}
        if request["method"] == "POST":
            status, st_out = self_test.start(shop, _json_body(event))
        else:
            status, st_out = self_test.status(shop)
        return {
            "statusCode": status,
            "headers": {"Content-Type": "application/json", "Cache-Control": "no-store"},
            "body": json.dumps(st_out, ensure_ascii=False),
        }

    if path == AGENTS_MD_PATH:
        # Bearer only, like the other actions: a link can't make us fetch.
        if request["method"] != "GET" or not headers.get("authorization", "").startswith("Bearer "):
            return {"statusCode": 405, "headers": {}, "body": ""}
        expected = agents_md.expected_section(shop_tokens.get(shop), event["requestContext"]["domainName"])
        return {
            "statusCode": 200,
            "headers": {"Content-Type": "application/json", "Cache-Control": "no-store"},
            "body": json.dumps(agents_md.check(shop, expected), ensure_ascii=False),
        }
    if path == AGENT_OPEN_PATH:
        # Bearer only, like the Pey save: a link can't change who may send pushes.
        if request["method"] != "POST" or not headers.get("authorization", "").startswith("Bearer "):
            return {"statusCode": 405, "headers": {}, "body": ""}
        status, ao_out = agent_open(shop, _json_body(event), event["requestContext"]["domainName"])
        return {
            "statusCode": status,
            "headers": {"Content-Type": "application/json", "Cache-Control": "no-store"},
            "body": json.dumps(ao_out, ensure_ascii=False),
        }

    item = shop_tokens.get(shop)
    if not shop_tokens.has_fresh_token(item):
        started_at = datetime.now(UTC)
        with httpx.Client(timeout=5) as client:
            exchange = app.exchange_using_token_exchange(
                "offline",
                id_token=result.id_token,
                invalid_token_response=result.invalid_token_response,
                expiring=True,
                http_client=client,
            )
        if not exchange.ok or exchange.access_token is None:
            logger.error(
                "Token exchange failed",
                extra={"event": "shop.token_exchange_failed", "code": exchange.log.code},
            )
            return _http(exchange.response)
        client_id = os.environ["SHOPIFY_CLIENT_ID"]
        if not shop_tokens.save_install(shop, exchange.access_token, client_id, started_at):
            # An uninstall landed while we exchanged; the token is already revoked. A reload starts over.
            logger.warning("Token from before an uninstall not stored", extra={"event": "shop.install_stale"})
            return {"statusCode": 503, "headers": {}, "body": ""}
        logger.info(
            "Offline token stored",
            extra={"event": "shop.installed", "expiring": exchange.access_token.expires is not None},
        )
        item = shop_tokens.get(shop)

    body = render_page(item, event["requestContext"]["domainName"])
    return {
        "statusCode": 200,
        "headers": {
            **result.response.headers,  # CSP frame-ancestors for this shop + admin.shopify.com
            # The library preloads `polaris.js`; preload what PAGE actually loads.
            "Link": f'<{APP_BRIDGE}>; rel="preload"; as="script", <{POLARIS}>; rel="preload"; as="script"',
            "Content-Type": "text/html; charset=utf-8",
            "Cache-Control": "no-store",
        },
        "body": body,
    }
