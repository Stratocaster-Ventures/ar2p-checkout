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
AGENTS_MD = f"https://{SHOP}/agents.md"


def test_template_keeps_shopifys_default_through_the_agents_object_and_adds_our_section() -> None:
    out = agents_md.template(PROFILE)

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
    out = agents_md.template(PROFILE)
    assert not re.search(r"\d{10}", out)
    assert "whsec_" not in out and "shpat_" not in out


def test_merge_is_idempotent() -> None:
    once = agents_md.template(PROFILE)
    assert agents_md.merge(once, PROFILE) == once
    assert agents_md.merge(agents_md.merge(once, PROFILE), PROFILE) == once


def test_merge_replaces_only_our_section_and_keeps_foreign_content() -> None:
    old = agents_md.section("https://old.example.test/s/x/ucp/profile")
    existing = "# Mi tienda\n\nTexto del comerciante.\n\n" + old + "\n## Envíos\n\nSolo CDMX.\n"

    out = agents_md.merge(existing, PROFILE)

    assert out.startswith("# Mi tienda\n\nTexto del comerciante.\n\n")
    assert out.endswith("## Envíos\n\nSolo CDMX.\n")
    assert "old.example.test" not in out and PROFILE in out
    assert out.count(agents_md.START) == 1
    assert agents_md.merge(out, PROFILE) == out


def test_merge_appends_when_markers_are_missing() -> None:
    out = agents_md.merge("# Mi tienda\n", PROFILE)
    assert out == "# Mi tienda\n\n" + agents_md.section(PROFILE)


def verify(aws: dict[str, Any], *, token: str | None = None, method: str = "GET") -> dict[str, Any]:
    evt = event(app_home.AGENTS_MD_PATH, bearer=token or id_token(aws["secret"]))
    evt["requestContext"]["http"]["method"] = method
    resp = call(evt)
    resp["json"] = json.loads(resp["body"]) if resp["statusCode"] == 200 else None
    return resp


@respx.mock
def test_verify_finds_our_marker(aws: dict[str, Any]) -> None:
    respx.get(AGENTS_MD).mock(return_value=httpx.Response(200, text=agents_md.template(PROFILE)))
    resp = verify(aws)
    assert resp["statusCode"] == 200
    assert resp["json"] == {"status": "done", "message": agents_md.MSG_DONE}
    assert resp["headers"]["Cache-Control"] == "no-store"


@respx.mock
def test_verify_without_marker_is_missing(aws: dict[str, Any]) -> None:
    respx.get(AGENTS_MD).mock(return_value=httpx.Response(200, text="# Agent Instructions — Tienda\n"))
    assert verify(aws)["json"] == {"status": "missing", "message": agents_md.MSG_MISSING}


@respx.mock
def test_verify_follows_the_primary_domain_redirect(aws: dict[str, Any]) -> None:
    respx.get(AGENTS_MD).mock(
        return_value=httpx.Response(301, headers={"Location": "https://tienda.example.test/agents.md"})
    )
    respx.get("https://tienda.example.test/agents.md").mock(
        return_value=httpx.Response(200, text=agents_md.template(PROFILE))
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
