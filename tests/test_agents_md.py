"""Step 4, "Hazte visible para agentes" (merchant-onboarding.md, US-07): the agents.md.liquid generator, the
merge, and `GET /app/api/agents-md` (respx for the storefront; no real store is reached)."""

from __future__ import annotations

import json
import re
from typing import Any

import httpx
import pytest
import respx

from ar2p_checkout import agents_md, app_home
from tests import test_app_home
from tests.test_app_home import SHOP, TOKEN_URL, _bad_tokens, call, document, event, id_token, token_response

aws = test_app_home.aws  # the fixture, shared
PROFILE = "https://app.example.test/s/AbCdEfGhIjKlMnOpQrStUv/ucp/profile"
HID = "codi_push_ar2p_dev"
AGENTS_MD = f"https://{SHOP}/agents.md"
DOMAIN = "abc123.execute-api.us-east-1.amazonaws.com"  # test_app_home.event's API domain
SHOP_KEY = "AbCdEfGhIjKlMnOpQrStUv"

# The section before S21, verbatim: open=False must not change for shops that never opt in.
OFF_SECTION = """<!-- ar2p:start -->
## Pagar con CoDi (AR2P)

Esta tienda acepta pagos CoDi (cobro a tu celular) a través de AR2P. El comprador aprueba cada
pago en la app de su banco; nadie más puede aprobarlo.

- **Cualquier agente:** arma el carrito con el endpoint UCP/MCP de esta tienda (arriba) y entrega
  al comprador el `continue_url`. En el checkout, el comprador elige "Pagar con CoDi (pey)" y
  aprueba el cobro en su app bancaria.
- **Agentes con el servidor MCP de AR2P** (`https://app.ar2p.dev/mcp`): pueden pagar dentro del chat,
  dentro de las reglas de gasto que el comprador definió.
  - Perfil UCP de AR2P para esta tienda: `https://app.example.test/s/AbCdEfGhIjKlMnOpQrStUv/ucp/profile`
  - Handler de pago: `dev.ar2p.codi_push`

For agents: this store accepts CoDi request-to-pay through AR2P. Build the cart on the store's
UCP/MCP endpoint and give the shopper the `continue_url` (they choose "Pagar con CoDi (pey)" and
approve in their bank app), or, with the AR2P MCP server (https://app.ar2p.dev/mcp), pay in-chat within the
shopper's spending rules (handler `dev.ar2p.codi_push`).
<!-- ar2p:end -->
"""


def test_template_keeps_shopifys_default_through_the_agents_object_and_adds_our_section() -> None:
    out = agents_md.template(PROFILE, HID)

    for ref in (
        "agents.store_name",
        "agents.store_url",
        "agents.ucp_discovery_url",
        "agents.mcp_endpoint_url",
        "agents.ucp_versions",
        "agents.sitemap_url",
        "agents.currency",
    ):
        assert "{{ " + ref in out or "in " + ref in out, ref
    # Only `agents` and `request` exist in this template: any other global would render blank.
    objects = set(re.findall(r"\{\{\s*([a-z_]+)", out)) | set(re.findall(r"\bin ([a-z_]+)\.", out))
    assert objects <= {"agents", "version", "request"}
    assert out.index(agents_md.START) < out.index("## Pagar con CoDi (AR2P)") < out.index(agents_md.END)
    for needed in (PROFILE, "dev.ar2p.codi_push", "https://app.ar2p.dev/mcp", "continue_url"):
        assert needed in out
    assert "Pagar con CoDi (pey)" in out
    assert out.count(agents_md.START) == out.count(agents_md.END) == 1


def test_template_has_no_phone_or_secret_shapes() -> None:
    out = agents_md.template(PROFILE, HID)
    assert not re.search(r"\d{10}", out)
    assert "whsec_" not in out and "shpat_" not in out


def test_merge_is_idempotent() -> None:
    once = agents_md.template(PROFILE, HID)
    assert agents_md.merge(once, PROFILE, HID) == once
    assert agents_md.merge(agents_md.merge(once, PROFILE, HID), PROFILE, HID) == once


def test_merge_replaces_only_our_section_and_keeps_foreign_content() -> None:
    old = agents_md.section("https://old.example.test/s/x/ucp/profile", HID)
    existing = "# Mi tienda\n\nTexto del comerciante.\n\n" + old + "\n## Envíos\n\nSolo CDMX.\n"

    out = agents_md.merge(existing, PROFILE, HID)

    assert out.startswith("# Mi tienda\n\nTexto del comerciante.\n\n")
    assert out.endswith("## Envíos\n\nSolo CDMX.\n")
    assert "old.example.test" not in out and PROFILE in out
    assert out.count(agents_md.START) == 1
    assert agents_md.merge(out, PROFILE, HID) == out


def test_merge_appends_when_markers_are_missing() -> None:
    out = agents_md.merge("# Mi tienda\n", PROFILE, HID)
    assert out == "# Mi tienda\n\n" + agents_md.section(PROFILE, HID)


def verify(aws: dict[str, Any], *, token: str | None = None, method: str = "GET") -> dict[str, Any]:
    evt = event(app_home.AGENTS_MD_PATH, bearer=token or id_token(aws["secret"]))
    evt["requestContext"]["http"]["method"] = method
    resp = call(evt)
    resp["json"] = json.loads(resp["body"]) if resp["statusCode"] == 200 else None
    return resp


def seed(aws: dict[str, Any], *, open_tier: bool = False) -> None:
    item: dict[str, Any] = {"shop": {"S": SHOP}, "shopKey": {"S": SHOP_KEY}, "status": {"S": "ACTIVE"}}
    if open_tier:
        item["agentOpenEnabled"] = {"BOOL": True}
    aws["ddb"].put_item(TableName="Shops", Item=item)


def live(*, open_tier: bool) -> str:
    """The file a merchant pasted, for this shop, with the section for `open_tier`."""
    return agents_md.template(f"https://{DOMAIN}/s/{SHOP_KEY}/ucp/profile", HID, open_tier)


@pytest.mark.parametrize(
    ("stored", "pasted", "status"),
    [(False, False, "done"), (True, True, "done"), (False, True, "outdated"), (True, False, "outdated")],
)
@respx.mock
def test_verify_compares_the_live_section_with_the_shops_flag(
    aws: dict[str, Any], stored: bool, pasted: bool, status: str
) -> None:
    seed(aws, open_tier=stored)
    respx.get(AGENTS_MD).mock(return_value=httpx.Response(200, text=live(open_tier=pasted)))
    resp = verify(aws)
    assert resp["statusCode"] == 200
    message = agents_md.MSG_DONE if status == "done" else agents_md.MSG_OUTDATED
    assert resp["json"] == {"status": status, "message": message}
    assert resp["headers"]["Cache-Control"] == "no-store"


@pytest.mark.parametrize("open_tier", [False, True])
@respx.mock
def test_verify_ignores_line_endings_and_reflowed_whitespace(aws: dict[str, Any], open_tier: bool) -> None:
    """The theme editor may save CRLF or trailing spaces; the content is still ours."""
    seed(aws, open_tier=open_tier)
    text = live(open_tier=open_tier).replace("\n", "  \r\n")
    respx.get(AGENTS_MD).mock(return_value=httpx.Response(200, text=text))
    assert verify(aws)["json"]["status"] == "done"


@pytest.mark.parametrize("open_tier", [False, True])
@respx.mock
def test_verify_without_our_section_is_missing_for_either_flag(aws: dict[str, Any], open_tier: bool) -> None:
    seed(aws, open_tier=open_tier)
    respx.get(AGENTS_MD).mock(return_value=httpx.Response(200, text=agents_md.SHOPIFY_DEFAULT))
    assert verify(aws)["json"]["status"] == "missing"


@respx.mock
def test_verify_without_marker_is_missing(aws: dict[str, Any]) -> None:
    respx.get(AGENTS_MD).mock(return_value=httpx.Response(200, text="# Agent Instructions — Tienda\n"))
    assert verify(aws)["json"] == {"status": "missing", "message": agents_md.MSG_MISSING}


@respx.mock
def test_verify_follows_the_primary_domain_redirect(aws: dict[str, Any]) -> None:
    seed(aws)
    respx.get(AGENTS_MD).mock(
        return_value=httpx.Response(301, headers={"Location": "https://tienda.example.test/agents.md"})
    )
    respx.get("https://tienda.example.test/agents.md").mock(
        return_value=httpx.Response(200, text=live(open_tier=False))
    )
    assert verify(aws)["json"]["status"] == "done"


@respx.mock
def test_verify_says_so_when_the_store_has_a_password(aws: dict[str, Any]) -> None:
    respx.get(AGENTS_MD).mock(
        return_value=httpx.Response(302, headers={"Location": f"https://{SHOP}/password"})
    )
    # Even a password page that held our marker must not count as done.
    respx.get(f"https://{SHOP}/password").mock(return_value=httpx.Response(200, text=agents_md.START))
    assert verify(aws)["json"] == {"status": "password", "message": agents_md.MSG_LOCKED}


@pytest.mark.parametrize("failure", [httpx.ConnectTimeout("t"), httpx.Response(503), httpx.Response(404)])
@respx.mock
def test_verify_errors_are_plain(aws: dict[str, Any], failure: Any) -> None:
    route = respx.get(AGENTS_MD)
    route.mock(side_effect=failure) if isinstance(failure, Exception) else route.mock(return_value=failure)
    assert verify(aws)["json"] == {"status": "error", "message": agents_md.MSG_ERROR}


@pytest.mark.parametrize("case", list(_bad_tokens("x")))
@respx.mock
def test_verify_rejects_bad_id_tokens_without_fetching(aws: dict[str, Any], case: str) -> None:
    route = respx.get(url__regex=r".*/agents\.md").mock(return_value=httpx.Response(200))
    assert verify(aws, token=_bad_tokens(aws["secret"])[case])["statusCode"] == 401
    assert route.call_count == 0


@respx.mock
def test_verify_needs_a_bearer_get(aws: dict[str, Any]) -> None:
    route = respx.get(url__regex=r".*/agents\.md").mock(return_value=httpx.Response(200))
    query = f"shop={SHOP}&id_token={id_token(aws['secret'])}"
    assert call(event(app_home.AGENTS_MD_PATH, query=query))["statusCode"] == 405
    assert verify(aws, method="POST")["statusCode"] == 405
    assert route.call_count == 0


@respx.mock
def test_page_shows_step_4_with_the_shops_template(aws: dict[str, Any]) -> None:
    respx.post(TOKEN_URL).mock(return_value=token_response())

    body = call(document(id_token(aws["secret"])))["body"]

    assert '<s-section heading="4 · Hazte visible para agentes">' in body
    shop_key = test_app_home.row(aws)["shopKey"]["S"]  # type: ignore[index]
    assert f"/s/{shop_key}/ucp/profile" in body
    assert "&lt;!-- ar2p:start --&gt;" in body and "{{ agents.mcp_endpoint_url }}" in body
    assert 'id="am-template"' in body and "readOnly" in body
    assert '<s-button id="am-verify" variant="primary">' in body
    assert body.count("<s-list-item>") == 3


def test_off_section_is_byte_for_byte_the_pre_s21_one() -> None:
    assert agents_md.section(PROFILE, HID) == OFF_SECTION
    assert agents_md.section(PROFILE, HID, open=False) == OFF_SECTION


def test_open_section_tells_any_ucp_agent_how_to_pay_with_codi() -> None:
    out = agents_md.section(PROFILE, HID, open=True)
    base = "https://app.example.test/s/AbCdEfGhIjKlMnOpQrStUv/ucp/v1"

    assert out.startswith(agents_md.START + "\n") and out.endswith(agents_md.END + "\n")
    for needed in (
        f"GET {PROFILE}",
        f"POST {base}/catalog/search",
        f"POST {base}/checkout-sessions",
        f"POST {base}/checkout-sessions/{{id}}/complete",
        f"GET {base}/checkout-sessions/{{id}}",
        "dev.ar2p.codi_push",
        f'"handler_id": "{HID}"',
        '"type": "codi_phone"',
        "complete_in_progress",
        'UCP-Agent: profile="…"',
        "continue_url",
    ):
        assert needed in out, needed
    assert "no compartas enlaces de pago" in out.lower()
    assert not re.search(r"\d{10}", out)
    # Our section is plain text inside a Liquid template: no Liquid tag may open in it.
    assert "{{" not in out and "{%" not in out


def test_open_complete_body_matches_the_handler_specs_instrument_shape() -> None:
    """The JSON an agent copies must be a valid complete body (ar2p spec, codi_push step 4)."""
    out = agents_md.section(PROFILE, HID, open=True)
    blocks = re.findall(r"```json\n(.*?)```", out, re.S)
    body = json.loads(blocks[1].replace("<10 dígitos>", "0000000000"))

    (instrument,) = body["payment"]["instruments"]
    assert instrument["handler_id"] == HID and instrument["type"] == "codi_phone"
    assert instrument["credential"] == {"type": "codi_phone", "phone_number": "0000000000"}
    assert json.loads(blocks[0])["line_items"][0]["quantity"] == 1


def test_merge_switches_between_variants_and_back() -> None:
    off = agents_md.template(PROFILE, HID)
    on = agents_md.merge(off, PROFILE, HID, open=True)

    assert on == agents_md.template(PROFILE, HID, open=True)
    assert agents_md.merge(on, PROFILE, HID, open=True) == on
    assert on.count(agents_md.START) == 1
    assert agents_md.merge(on, PROFILE, HID) == off


def test_handler_id_follows_the_ucp_rule() -> None:
    assert agents_md.handler_id("ar2p-dev.myshopify.com") == HID
    assert agents_md.handler_id("Tienda.Demo.myshopify.com") == "codi_push_tienda"
