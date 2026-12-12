"""Onboarding step 4: the store's `agents.md`, so any agent learns it can pay with CoDi (US-07).

A theme's `templates/agents.md.liquid` replaces Shopify's managed `/agents.md` (and `/llms.txt`,
`/llms-full.txt`). It renders with only `request` and `agents` in scope (shopify.dev "agents.md.liquid",
checked Dec 12, 2026), so `SHOPIFY_DEFAULT` keeps Shopify's documented default through the `agents`
object and we add one section between stable markers. The file is public and cached: no PII, no
secrets, no phone numbers.
"""

from __future__ import annotations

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


def section(ucp_profile_url: str) -> str:
    """Our block with its markers, for the shop's AR2P UCP profile URL (`/s/{shopKey}/ucp/profile`)."""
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


def merge(existing: str, ucp_profile_url: str) -> str:
    """Insert or replace only our section; text outside the markers is kept. Twice = same output."""
    ours = section(ucp_profile_url)
    start, end = existing.find(START), existing.find(END)
    if start != -1 and end > start:
        tail = existing[end + len(END) :].removeprefix("\n")
        return existing[:start] + ours + tail
    return existing.rstrip("\n") + "\n\n" + ours


def template(ucp_profile_url: str) -> str:
    """The complete `agents.md.liquid` for a shop: Shopify's default plus our section."""
    return merge(SHOPIFY_DEFAULT, ucp_profile_url)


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


def check(shop: str) -> dict[str, str]:
    """GET `https://{shop}/agents.md` (no credentials, short timeout) and look for our start marker."""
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
        status, message = DONE, MSG_DONE
    else:
        status, message = "missing", MSG_MISSING
    logger.info("agents.md checked", extra={"event": "shop.agents_md_checked", "result": status})
    return {"status": status, "message": message}
