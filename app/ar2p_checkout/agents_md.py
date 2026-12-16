"""Onboarding step 4: the store's `agents.md`, so any agent learns it can pay with CoDi (US-07).

A theme's `templates/agents.md.liquid` replaces Shopify's managed `/agents.md` (and `/llms.txt`,
`/llms-full.txt`). It renders with only `request` and `agents` in scope (shopify.dev "agents.md.liquid",
checked Dec 12, 2026), so `SHOPIFY_DEFAULT` keeps Shopify's documented default through the `agents`
object and we add one section between stable markers. The file is public and cached: no PII, no
secrets, no phone numbers.
"""

from __future__ import annotations

import re
from typing import Any

import httpx
from aws_lambda_powertools import Logger

logger = Logger(service="app-home")

START = "<!-- ar2p:start -->"
END = "<!-- ar2p:end -->"
MCP_SERVER = "https://app.ar2p.dev/mcp"
HANDLER = "dev.ar2p.codi_push"

# Shopify's documented default example for agents.md.liquid, verbatim in substance.
SHOPIFY_DEFAULT = """# Agent Instructions — {{ agents.store_name }}

This document describes how AI agents can interact with the online store at {{ agents.store_url }}.

## Commerce Protocol (UCP)

This store implements the Universal Commerce Protocol for agent-driven commerce:

- Discovery: `GET {{ agents.ucp_discovery_url }}`
- MCP endpoint: `POST {{ agents.mcp_endpoint_url }}`

### Supported UCP versions
{% for version in agents.ucp_versions %}
- {{ version }}{% if forloop.first %} (latest stable){% endif %}
{% endfor %}

## Read-only browsing

- All products: `GET /collections/all`
- Product JSON: `GET /products/{handle}.json`
- Sitemap: {{ agents.sitemap_url }}

Pricing and availability are returned in {{ agents.currency }}.
"""


def handler_id(shop: str) -> str:
    """This shop's `dev.ar2p.codi_push` instance id. Same rule as `ucp/common.py::handler_id`, which app home
    can't import (it pulls in the `ar2p` library, not on PyPI yet: CI links it with `make ar2p-link`)."""
    return "codi_push_" + re.sub(r"[^a-z0-9]", "_", shop.split(".", 1)[0].lower())


def section(ucp_profile_url: str, handler_id: str, open: bool = False) -> str:
    """Our block with its markers, for the shop's AR2P UCP profile URL (`/s/{shopKey}/ucp/profile`).
    `open`: the shop lets any UCP agent complete with CoDi (`agentOpenEnabled`, ADR 014)."""
    if open:
        return _open_section(ucp_profile_url, handler_id)
    return f"""{START}
## Pagar con CoDi (AR2P)

Esta tienda acepta pagos CoDi (cobro a tu celular) a través de AR2P. El comprador aprueba cada
pago en la app de su banco; nadie más puede aprobarlo.

- **Cualquier agente:** arma el carrito con el endpoint UCP/MCP de esta tienda (arriba) y entrega
  al comprador el `continue_url`. En el checkout, el comprador elige "Pagar con CoDi (pey)" y
  aprueba el cobro en su app bancaria.
- **Agentes con el servidor MCP de AR2P** (`{MCP_SERVER}`): pueden pagar dentro del chat,
  dentro de las reglas de gasto que el comprador definió.
  - Perfil UCP de AR2P para esta tienda: `{ucp_profile_url}`
  - Handler de pago: `{HANDLER}`

For agents: this store accepts CoDi request-to-pay through AR2P. Build the cart on the store's
UCP/MCP endpoint and give the shopper the `continue_url` (they choose "Pagar con CoDi (pey)" and
approve in their bank app), or, with the AR2P MCP server ({MCP_SERVER}), pay in-chat within the
shopper's spending rules (handler `{HANDLER}`).
{END}
"""


def _open_section(profile: str, hid: str) -> str:
    base = profile.removesuffix("/profile") + "/v1"
    return f"""{START}
## Pagar con CoDi (AR2P)

Esta tienda acepta pagos CoDi (cobro a tu celular) a través de AR2P, desde cualquier agente
compatible con UCP. El comprador aprueba cada pago en la app de su banco; nadie más puede aprobarlo.

1. Perfil: `GET {profile}` (handler `{HANDLER}`, id de instancia `{hid}`).
2. Búsqueda (opcional): `POST {base}/catalog/search` con `{{"query": "…"}}`.
3. Crear: `POST {base}/checkout-sessions`. Si el producto se envía, agrega `fulfillment` con la
   dirección de envío.
   ```json
   {{"line_items": [{{"item": {{"id": "gid://shopify/ProductVariant/…"}}, "quantity": 1}}]}}
   ```
4. Completar: `POST {base}/checkout-sessions/{{id}}/complete` con un solo instrumento `codi_phone`.
   ```json
   {{"payment": {{"instruments": [{{"id": "pi_1", "handler_id": "{hid}", "type": "codi_phone",
     "credential": {{"type": "codi_phone", "phone_number": "<10 dígitos>"}} }}] }} }}
   ```
5. Consulta `GET {base}/checkout-sessions/{{id}}` cada ~3 s hasta `completed`. No llames a complete
   otra vez mientras diga `complete_in_progress`.
6. Dile al comprador que apruebe la solicitud en su app bancaria.

- No compartas enlaces de pago; el comprador aprueba en su banco.
- Envía `UCP-Agent: profile="…"` si tienes un perfil UCP.
- Hay un tope por pedido y un límite de solicitudes por celular.
- Alternativa: arma el carrito con el endpoint UCP/MCP de esta tienda (arriba) y entrega al comprador
  el `continue_url`; en el checkout elige "Pagar con CoDi (pey)".

For agents: any UCP agent can pay here with CoDi request-to-pay (handler `{HANDLER}`, id `{hid}`).
Create the checkout at `{base}/checkout-sessions`, complete it with one `codi_phone` instrument
(the shopper's 10-digit phone), then poll until `completed` while the shopper approves in their bank
app. Never share payment links. Per-order cap and per-phone limits apply. Alternative: give the
shopper the `continue_url` from the store's own UCP/MCP endpoint.
{END}
"""


def merge(existing: str, ucp_profile_url: str, handler_id: str, open: bool = False) -> str:
    """Insert or replace only our section; text outside the markers is kept. Twice = same output."""
    ours = section(ucp_profile_url, handler_id, open)
    start, end = existing.find(START), existing.find(END)
    if start != -1 and end > start:
        tail = existing[end + len(END) :].removeprefix("\n")
        return existing[:start] + ours + tail
    return existing.rstrip("\n") + "\n\n" + ours


def template(ucp_profile_url: str, handler_id: str, open: bool = False) -> str:
    """The complete `agents.md.liquid` for a shop: Shopify's default plus our section."""
    return merge(SHOPIFY_DEFAULT, ucp_profile_url, handler_id, open)


# Verification ("Verificar"): read the live file the way an agent would.
DONE = "done"
MSG_DONE = "Tu tienda ya les dice a los agentes que aceptas CoDi."
MSG_MISSING = (
    "Aún no encontramos la sección de CoDi en tu agents.md. Si acabas de guardarla, espera un minuto "
    "y vuelve a verificar."
)
MSG_LOCKED = (
    "Tu tienda tiene contraseña, así que los agentes no pueden leer tu agents.md. "
    "Quítala en Tienda online → Preferencias cuando abras tu tienda."
)
MSG_ERROR = "No pudimos revisar tu tienda. Intenta de nuevo."
OUTDATED = "outdated"
MSG_OUTDATED = (
    "Tu agents.md tiene otra versión de la sección de CoDi. Copia la plantilla de nuevo y guárdala."
)


def _norm(text: str) -> str:
    return " ".join(text.split())


def _live_section(text: str) -> str:
    start = text.find(START)
    end = text.find(END, start)
    return text[start : end + len(END)] if end != -1 else text[start:]


def _shop_args(item: dict[str, Any] | None, domain_name: str) -> tuple[str, str, bool]:
    """(profile URL, handler id, open) for a raw `Shops` item (low-level DynamoDB JSON)."""
    item = item or {}
    shop_key = item.get("shopKey", {}).get("S", "")
    return (
        f"https://{domain_name}/s/{shop_key}/ucp/profile",
        handler_id(item.get("shop", {}).get("S", "")),
        item.get("agentOpenEnabled", {}).get("BOOL") is True,
    )


def shop_template(item: dict[str, Any] | None, domain_name: str) -> str:
    """The `agents.md.liquid` for this shop and its current `agentOpenEnabled` flag."""
    return template(*_shop_args(item, domain_name))


def expected_section(item: dict[str, Any] | None, domain_name: str) -> str:
    """Our section for this shop and its current flag: what `check` compares the live file with."""
    return section(*_shop_args(item, domain_name))


def check(shop: str, expected: str) -> dict[str, str]:
    """GET `https://{shop}/agents.md` (no credentials, short timeout) and compare our section, whitespace
    normalized, with `expected` (the section for the shop's current flag)."""
    try:
        with httpx.Client(timeout=5, follow_redirects=True, max_redirects=5) as client:
            res = client.get(f"https://{shop}/agents.md")
    except httpx.HTTPError as exc:
        logger.warning(
            "agents.md fetch failed",
            extra={"event": "shop.agents_md_checked", "result": "error", "error": type(exc).__name__},
        )
        return {"status": "error", "message": MSG_ERROR}
    # A password-protected storefront redirects every page, agents.md included, to /password.
    if res.url.path.rstrip("/") == "/password":
        status, message = "password", MSG_LOCKED
    elif res.status_code != 200:
        status, message = "error", MSG_ERROR
    elif START in res.text:
        same = _norm(_live_section(res.text)) == _norm(expected)
        status, message = (DONE, MSG_DONE) if same else (OUTDATED, MSG_OUTDATED)
    else:
        status, message = "missing", MSG_MISSING
    logger.info("agents.md checked", extra={"event": "shop.agents_md_checked", "result": status})
    return {"status": status, "message": message}
