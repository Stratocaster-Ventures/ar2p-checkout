import '@shopify/ui-extensions/preact';
import {render} from 'preact';
import {useEffect, useState} from 'preact/hooks';

// The app's API (dev stage). Read-only: it reports the order's CoDi state and never sends a request.
const API = 'https://jc03e77qk5.execute-api.us-east-2.amazonaws.com/ext/charges';
const POLL_MS = 3000;
const FIND_FOR_MS = 30000; // orders/create may land a few seconds after this page renders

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
    async function poll() {
      try {
        const token = await shopify.sessionToken.get();
        const res = await fetch(`${API}?order_id=${encodeURIComponent(orderId)}`, {
          headers: {Authorization: `Bearer ${token}`},
        });
        const body = res.ok ? await res.json() : {status: 'unknown', amountCentavos: 0, expiresAt: ''};
        if (stopped) return;
        setView(body);
        const live = body.status === 'requested' || (body.status === 'none' && Date.now() - started < FIND_FOR_MS);
        if (live) timer = setTimeout(poll, POLL_MS);
      } catch (_) {
        if (!stopped) timer = setTimeout(poll, POLL_MS * 2);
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
  if (view.status === 'paid_review') {
    return (
      <s-banner tone="info" heading="Recibimos tu pago">
        <s-text>Estamos confirmándolo con la tienda. No necesitas hacer nada más.</s-text>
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
  return null; // loading, not a CoDi order, or unknown: show nothing rather than a wrong state
}
