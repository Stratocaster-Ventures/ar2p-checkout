---
name: writing-valuable-tests
description: Use when writing unit, contract or integration tests, or reviewing test quality. Use when you see heavy mocking, low-value tests, or need to decide what and how to test. Triggers on test files, pytest fixtures, monkeypatch/mock.patch, respx, moto, hypothesis, or testing discussions.
---

# Writing Valuable Tests

Tests that catch real bugs, survive refactoring, and prove the money rules hold. A test that mocks everything tests
nothing.

**Core principle:** test behavior at boundaries, not wiring. Mock only what you don't own, and mock it at the network
or AWS-API layer, not by patching your own functions.

## Decision: what kind of test?

| You're testing | Test type | Mock strategy |
|---|---|---|
| Pure logic (money, phone, concept sanitizer, mandate evaluation, FSM transition table) | Unit | None |
| Pydantic model / JSON Schema validation | Unit | None |
| Code that calls Pey over httpx | Unit/contract | `respx` at the HTTP layer; validate the request against `pey-openapi.json` |
| Code that reads/writes DynamoDB, SQS, Scheduler | Integration | `moto` (`mock_aws`) or DynamoDB Local; real `boto3` calls |
| A Lambda handler | Integration | Real API Gateway v2 event dict in, assert status/body and table state out |
| Webhook verification | Unit | Sign real payloads with a test secret via `standardwebhooks` |
| Tool descriptions / prompts | Snapshot or string assertions | None |
| End-to-end flow | Agentic test (see `agentic-testing`) | Pey simulator / Prism, never live |

## Pattern 1: Extract pure functions (highest ROI)

Pull the decision out of the I/O. The handler becomes a thin shell; the rule gets zero-mock tests.

```python
# Pure: trivially testable
def next_state(current: ChargeState, event: ChargeEvent) -> ChargeState:
    try:
        return TRANSITIONS[(current, event)]
    except KeyError:
        raise ForbiddenTransition(current, event) from None

# Thin shell: conditional update on state + version
def apply_event(table: Table, charge: Charge, event: ChargeEvent) -> Charge:
    new = next_state(charge.state, event)
    table.update_item(..., ConditionExpression="#s = :cur AND #v = :ver", ...)
```

Apply to: money conversion, phone normalization/masking, mandate evaluation table, charge FSM, UCP status mapping,
`numRef` wraparound.

## Pattern 2: Mock only what you don't own

| Dependency | Mock it? | How |
|---|---|---|
| Your own modules | **No** | Use the real thing |
| DynamoDB / SQS / Scheduler | Not with `MagicMock` | `moto` or DynamoDB Local: catches wrong keys, bad `ConditionExpression`, missing GSIs |
| Pey API | Yes, at HTTP | `respx`, or Prism / the simulator for integration |
| Shopify Admin GraphQL | Yes, at HTTP | `respx` with responses shaped from the pinned API version |
| Secrets Manager | Yes | `moto`, with a fake value like `test-key-not-real` |
| Clock | Yes | Inject `now`, or freeze time; never `sleep` in tests |

Rule of thumb: if you wrote it and it doesn't cross the network, don't mock it.

## Pattern 3: Contract tests against the OpenAPI spec

```python
import respx, httpx
from openapi_core import OpenAPI
from openapi_core.contrib.requests import RequestsOpenAPIRequest  # or a small httpx adapter

SPEC = OpenAPI.from_file_path("spec/pey-openapi.json")


@respx.mock
def test_create_push_request_matches_spec() -> None:
    route = respx.post("https://pey.test/codi/pn").mock(
        return_value=httpx.Response(200, json=load_example("codi_pn_200"))
    )
    PeyClient(base_url="https://pey.test", api_key="test-key-not-real").create_push(
        amount=Decimal("0.01"), phone="0000000000", concept="Tienda Pedido 1001", num_ref=1
    )
    SPEC.validate_request(to_openapi_request(route.calls.last.request))  # fails on invented fields
```

Use a fake base URL (`https://pey.test`) so a missing mock can never fall through to `api.pey.mx`. Set
`respx.mock(assert_all_called=True)` and let unmatched requests raise.

## Pattern 4: Idempotency and duplicate delivery

Every handler with a side effect gets a "runs twice" test that asserts **one** effect.

```python
@mock_aws
def test_duplicate_webhook_marks_paid_once(tables, shopify_mock) -> None:
    event = signed_pey_webhook(webhook_id="msg_1", charge_id="ch_1", amount="10.00")
    assert handler(event, ctx)["statusCode"] == 200
    assert handler(event, ctx)["statusCode"] == 200  # replay
    assert get_charge("ch_1").state is ChargeState.PAID
    assert shopify_mock["orderMarkAsPaid"].call_count == 1  # observable side effect, not wiring
```

Also: out-of-order webhooks, late payment after `EXPIRED` → `PAID`, paid twice → `NEEDS_ATTENTION`, amount mismatch →
`NEEDS_ATTENTION`, Pey timeout then success → no second push.

## Pattern 5: Property tests with hypothesis

For money and phone code, examples aren't enough.

```python
from hypothesis import given, strategies as st


@given(st.integers(min_value=1, max_value=100_000_000))
def test_centavos_roundtrip(centavos: int) -> None:
    assert to_centavos(from_centavos(centavos)) == centavos


@given(st.floats(allow_nan=False))
def test_floats_rejected(x: float) -> None:
    with pytest.raises(TypeError):
        to_centavos(x)  # type: ignore[arg-type]
```

Concurrency (spend reservation, `numRef`): run N threads against moto/DynamoDB Local and assert the cap holds and no
duplicates appear.

## Pattern 6: Parametrize and test boundaries

```python
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("0000000000", "0000000000"),
        ("+52 000 000 0000", "0000000000"),
        ("52 1 000 000 0000", "0000000000"),
    ],
)
def test_phone_normalizes(raw: str, expected: str) -> None:
    assert normalize_phone(raw) == expected


@pytest.mark.parametrize(("amount", "ok"), [("0.01", True), ("0.02", False), ("0.00", False)])
def test_live_cap_boundary(amount: str, ok: bool, monkeypatch) -> None:
    monkeypatch.setenv("PEY_MAX_LIVE_AMOUNT", "0.01")
    ...
```

Every `>`, `>=`, `<`, `<=` gets exact boundary, one above, one below: caps, period rollover at midnight
America/Mexico_City, webhook timestamp tolerance, expiry at `expires_at + 30 s`, resend cooldown.

## Pattern 7: AAA and factories

Arrange / Act / Assert, each short. For types with 3+ required fields use a `make_<type>(**overrides)` factory with
obviously fake defaults (`phone="0000000000"`, `shop="test-shop.myshopify.com"`, `api_key="test-key-not-real"`).
Never a real phone, key, CLABE or `whsec_` value in a fixture.

## Anti-patterns

- **The Mockery:** asserting `mock.assert_called_with(...)` on your own code instead of the resulting state.
- **The Liar:** `assert result is not None`. Assert the exact value.
- **The Inspector:** asserting private attributes. Go through the public API.
- **Over-mocking:** 5+ `patch` decorators for one assertion → extract the pure function.
- **The Live Wire:** any test that could reach `https://api.pey.mx` or real AWS. Fake base URLs, moto, and a
  conftest guard that fails if `PEY_API_KEY` is set during tests.

## Pre-flight checklist

- [ ] No mocks on code you own.
- [ ] Every assertion is specific.
- [ ] Survives a refactor that keeps behavior.
- [ ] Boundaries covered.
- [ ] Side-effecting handlers have a "runs twice" test.
- [ ] Pey requests validated against `pey-openapi.json`.
- [ ] Fixtures use placeholders only; no network beyond respx/moto/localhost.
- [ ] One concept per test (an "and" in the name means split it).
