import '@shopify/ui-extensions/preact';
import {render} from 'preact';
import {useEffect, useState} from 'preact/hooks';

// The app's API (dev stage). Read-only: it reports the order's CoDi state and never sends a request.
const API = 'https://jc03e77qk5.execute-api.us-east-2.amazonaws.com/ext/charges';
const POLL_MS = 3000;
const FIND_FOR_MS = 60000; // orders/create (and the push) may land a little after this page renders
const MAX_MS = 15 * 60 * 1000; // hard stop when the request has no expiry
const MAX_ERRORS = 5;

export default function extension() {
  render(<CodiStatus />, document.body);
}

function money(centavos) {
  return new Intl.NumberFormat('es-MX', {style: 'currency', currency: 'MXN'}).format(centavos / 100);
}

function CodiStatus() {
  const orderId = shopify.orderConfirmation.value?.order?.id;
  const [view, setView] = useState({status: 'loading', amountCentavos: 0, expiresAt: ''});
  const [now, setNow] = useState(Date.now());

  useEffect(() => {
    if (!orderId) return undefined;
    const started = Date.now();
    let timer = setTimeout(() => {}, 0);
    let stopped = false;
    let errors = 0;
    async function poll() {
      try {
        const token = await shopify.sessionToken.get();
        const res = await fetch(`${API}?order_id=${encodeURIComponent(orderId)}`, {
          headers: {Authorization: `Bearer ${token}`},
        });
        if (!res.ok) throw new Error(String(res.status));
        const body = await res.json();
        if (stopped) return;
        errors = 0;
        setView(body);
        const elapsed = Date.now() - started;
        const until = body.expiresAt ? Date.parse(body.expiresAt) + 60000 : started + MAX_MS;
        const waiting = body.status === 'none' || body.status === 'pending';
        const live = body.status === 'requested' ? Date.now() < until : waiting && elapsed < FIND_FOR_MS;
        if (live) timer = setTimeout(poll, POLL_MS);
      } catch (_) {
        errors += 1;
        if (!stopped && errors < MAX_ERRORS) timer = setTimeout(poll, POLL_MS * 2);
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

  const amount = view.amountCentavos ? money(view.amountCentavos) : '';
  if (view.status === 'requested') {
    const left = view.expiresAt ? Math.max(0, Math.round((Date.parse(view.expiresAt) - now) / 1000)) : null;
    return (
      <s-banner tone="info" heading="Revisa tu celular">
        <s-stack gap="small-200">
          <s-text>
            Abre tu app bancaria y autoriza la solicitud de pago CoDi por {amount}. Nadie mueve tu dinero sin tu
            aprobación.
          </s-text>
          {left !== null && (
            <s-text color="subdued">
              Vence en {Math.floor(left / 60)}:{String(left % 60).padStart(2, '0')}
            </s-text>
          )}
        </s-stack>
      </s-banner>
    );
  }
  if (view.status === 'paid') {
    return (
      <s-banner tone="success" heading="Pagado ✓">
        <s-text>Recibimos tu pago CoDi por {amount}. Tu pedido ya está pagado.</s-text>
      </s-banner>
    );
  }
  if (view.status === 'checking') {
    return (
      <s-banner tone="info" heading="Estamos verificando tu pago">
        <s-text>La tienda revisará el estado de tu solicitud CoDi y te contactará si hace falta algo.</s-text>
      </s-banner>
    );
  }
  if (view.status === 'expired') {
    return (
      <s-banner tone="warning" heading="La solicitud venció">
        <s-text>No se realizó ningún cargo. Contacta a la tienda para recibir una nueva solicitud.</s-text>
      </s-banner>
    );
  }
  if (view.status === 'failed') {
    return (
      <s-banner tone="critical" heading="No pudimos enviar la solicitud CoDi">
        <s-text>Verifica tu número o activa CoDi en tu app bancaria, y contacta a la tienda.</s-text>
      </s-banner>
    );
  }
  return null; // loading, pending (not sent yet), not a CoDi order: show nothing rather than a wrong state
}
