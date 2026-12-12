# 013: The merchant pastes agents.md.liquid; the app doesn't write theme files

Status: proposed (Dec 12, 2026)

## Context

Onboarding step 4 ([merchant-onboarding](../features/merchant-onboarding.md), US-07) makes a store's `/agents.md`
tell agents it accepts CoDi through AR2P, so an agent with nothing installed can send the shopper to a CoDi checkout
(spike S19 in the `ar2p` repo, options b and d). Shopify serves a managed `/agents.md`; a theme file
`templates/agents.md.liquid` replaces it (and `/llms.txt`, `/llms-full.txt` unless overridden). The template sees
only `request` and `agents`, and theme app extensions can't inject into it (shopify.dev "agents.md.liquid", checked
Dec 12, 2026). So the file has to live in the merchant's theme. Who puts it there?

- **A (chosen):** the app generates the file (`agents_md.template`) and the merchant pastes it in the code editor
  (3 steps), then presses *Verificar*, which reads the public `/agents.md` for our marker.
- **B (assessed, not built):** one click: the app writes `templates/agents.md.liquid` with `themeFilesUpsert`.

## Decision

Ship A. The app never writes theme files and asks for no new scope. `agents_md.merge` already does the
insert-or-replace B would need, so B stays a small change if Shopify grants access.

## Alternatives

| Option | Why not now |
|--------|-------------|
| B: `write_themes` + `themeFilesUpsert` (Admin GraphQL `2026-10`: "The user needs `write_themes` and an exemption from Shopify to modify theme files") | Needs an exemption request Shopify decides case by case; we can't get it before Dec 15. Details below |
| Theme app extension (app block or embed) | Can't render into `agents.md.liquid`: that template has no sections, blocks or app embeds |
| Serve our own agents file from `app.ar2p.dev` | Agents read the store's `/agents.md`, not ours; it doesn't make the store discoverable |

### What B would take

1. **Scope.** Add `read_themes,write_themes` to `[access_scopes]` in `shopify.app.toml` (and every
   `shopify.app.*.toml`). Every installed merchant re-approves; `write_themes` reads to a merchant as "can change my
   storefront", a heavy ask for a payment app.
2. **Exemption.** Without it `themeFilesUpsert` refuses. We'd submit Shopify's exception request explaining a single
   file, one template, merged by markers, never other files. A draft for the maintainer would go to `docs/drafts/`;
   we contact no one.
3. **Which theme.** Write to the published theme (`themes(roles: [MAIN])`), read the existing file first and
   `merge` (keep the merchant's own text), then upsert. Idempotent by construction (merge twice = same file).
4. **Drift.** Publishing another theme drops the file: the new theme has Shopify's default again. We'd need the
   `themes/publish` webhook to re-apply (another write without the merchant watching) or a re-check on app open.
   A theme update from the theme's developer can overwrite it too. A still has the same drift; *Verificar* shows it.
5. **App Store.** We haven't checked what App Store review requires of apps that edit theme code (Q-AGENTS-MD-B).
   Clean uninstall is a problem either way: removing our section needs a token, and by `app/uninstalled` it's
   revoked. So the file outlives the app unless the merchant removes it (true for A too).
6. **What we'd need from Shopify.** The exemption, or better: a documented way for an app to contribute a section to
   `agents.md` (like app embeds for pages), or to list an app's payment handler in the store's UCP profile (S19
   option a), which would make the file unnecessary for agents that read the profile.

## Security note: the `shopKey` becomes public

The generated section names this shop's AR2P UCP profile, `/s/{shopKey}/ucp/profile`, so the random `shopKey` is
published in a broadly cached file. That's acceptable: the same key is in the per-shop UCP endpoint we already hand to
agent platforms, and knowing it grants nothing by itself. `POST /pey/webhooks/{shopKey}` rejects anything without a
valid Standard Webhooks signature from that shop's secret (same 401 for an unknown key), UCP checkout creation needs
a platform-signed request and is throttled per route, and the key never authorizes a charge. Rotating it would mean a
new Pey webhook URL, so treat it as public from here on (stop masking it as a secret in notes; keep masking it in
logs out of habit).

## Consequences

- No new scope, no exemption, no theme writes: nothing to review for storefront safety, and step 4 works today.
- The merchant does 3 manual steps and must redo them after switching themes; *Verificar* (and the check on page load)
  tells them when the section is gone.
- The generated file is public and cached: it carries only the shop's AR2P UCP profile URL, the MCP server URL and the
  handler name. No PII, phones or secrets (tested).
- Revisit B if Shopify grants the exemption or ships an app hook for `agents.md`.
