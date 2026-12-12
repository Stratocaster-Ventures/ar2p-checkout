import '@shopify/ui-extensions/preact';
import {render} from 'preact';
import {useEffect, useState} from 'preact/hooks';

import {API_URL} from './config';
import {HELP_SUMMARY, HELP_TEXT, METHOD, STEPS, screen, type ChargeView, type Part} from './screen';

// Read-only: GET /ext/charges reports the order's CoDi state and never sends a request.
const POLL_MS = 3000;
const FIND_FOR_MS = 60000; // orders/create (and the push) may land a little after this page renders
const MAX_MS = 15 * 60 * 1000; // hard stop when the request has no expiry
const MAX_ERRORS = 5;

export default function extension() {
  render(<CodiStatus />, document.body);
}

function Body({parts}: {parts: Part[]}) {
  return (
    <s-text>
      {parts.map((p) => (typeof p === 'string' ? p : <s-text type="strong">{p.strong}</s-text>))}
    </s-text>
  );
}

function CodiStatus() {
  const orderId = shopify.orderConfirmation.value?.order?.id;
  const shopName = shopify.shop.name;
  const [view, setView] = useState<ChargeView>({status: 'loading'});
  const [unreachable, setUnreachable] = useState(false);
  const [now, setNow] = useState(Date.now());

  useEffect(() => {
    if (!orderId) return undefined;
    const started = Date.now();
    let timer: ReturnType<typeof setTimeout> | undefined;
    let stopped = false;
    let errors = 0;
    async function poll() {
      try {
        const token = await shopify.sessionToken.get();
        const res = await fetch(`${API_URL}?order_id=${encodeURIComponent(orderId!)}`, {
          headers: {Authorization: `Bearer ${token}`},
        });
        if (!res.ok) throw new Error(String(res.status));
        const body: ChargeView = await res.json();
        if (stopped) return;
        errors = 0;
        setUnreachable(false);
        setView(body);
        const elapsed = Date.now() - started;
        const until = body.expiresAt ? Date.parse(body.expiresAt) + 60000 : started + MAX_MS;
        const waiting = body.status === 'none' || body.status === 'pending';
        const live = body.status === 'requested' ? Date.now() < until : waiting && elapsed < FIND_FOR_MS;
        if (live) timer = setTimeout(poll, POLL_MS);
      } catch (_) {
        if (stopped) return;
        errors += 1;
        if (errors < MAX_ERRORS) timer = setTimeout(poll, POLL_MS * 2);
        else setUnreachable(true);
      }
    }
    poll();
    return () => {
      stopped = true;
      clearTimeout(timer);
    };
  }, [orderId]);

  useEffect(() => {
    if (view.status !== 'requested') return undefined;
    const t = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(t);
  }, [view.status]);

  const s = screen(view, {shopName, now, unreachable});
  if (s === null) return null;
  return (
    <s-banner tone={s.tone} heading={s.heading}>
      <s-stack gap="small-200">
        {s.amount && (
          <s-text>
            {METHOD} · <s-text type="strong">{s.amount}</s-text>
          </s-text>
        )}
        {s.steps && <s-text type="strong">{STEPS}</s-text>}
        <Body parts={s.body} />
        {(s.spinner || s.countdown) && (
          <s-stack direction="inline" gap="small-200" alignItems="center">
            {s.spinner && <s-spinner size="small" accessibilityLabel={s.heading} />}
            {s.countdown && <s-text color="subdued">{s.countdown}</s-text>}
          </s-stack>
        )}
        {s.help && (
          <s-details>
            <s-summary>{HELP_SUMMARY}</s-summary>
            <s-text>{HELP_TEXT}</s-text>
          </s-details>
        )}
      </s-stack>
    </s-banner>
  );
}
