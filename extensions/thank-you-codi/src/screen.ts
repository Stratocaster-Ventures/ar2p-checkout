// What the block shows for a GET /ext/charges answer. Pure, so each UI state has a unit test (screen.test.ts).

export type Status = 'none' | 'pending' | 'requested' | 'paid' | 'checking' | 'expired' | 'failed' | 'refunded';

/** The `GET /ext/charges` body (ext_api.view): no phone, no Pey ids. `loading` = no answer yet. */
export interface ChargeView {
  status: Status | 'loading';
  amountCentavos?: number;
  expiresAt?: string;
}

/** Plain text, or a bold run (the shop name, the amount). */
export type Part = string | {strong: string};

export type Screen =
  | {kind: 'quiet'; text: string}
  | {
      kind: 'banner';
      tone: 'info' | 'success' | 'warning' | 'critical';
      heading: string;
      body: Part[];
      countdown?: string;
      help?: boolean; // show the "¿Qué es CoDi?" disclosure
    };

export const HELP_SUMMARY = '¿Qué es CoDi?';
export const HELP_TEXT = 'Pagos digitales de Banco de México, sin comisión, desde tu app bancaria.';

export function money(centavos: number): string {
  return new Intl.NumberFormat('es-MX', {style: 'currency', currency: 'MXN'}).format(centavos / 100);
}

/** "m:ss" left until `expiresAt`, floored at 0:00; null without a parseable expiry. */
export function countdown(expiresAt: string | undefined, now: number): string | null {
  const end = expiresAt ? Date.parse(expiresAt) : NaN;
  if (Number.isNaN(end)) return null;
  const left = Math.max(0, Math.round((end - now) / 1000));
  return `${Math.floor(left / 60)}:${String(left % 60).padStart(2, '0')}`;
}

export function screen(
  view: ChargeView,
  {shopName, now, unreachable}: {shopName: string; now: number; unreachable: boolean},
): Screen | null {
  // `loading` and `none` can't tell a CoDi order from a card order, so they show nothing: a card buyer must
  // never see CoDi copy. Errors before we've seen this order's CoDi state stay silent for the same reason.
  if (view.status === 'loading' || view.status === 'none') return null;
  if (unreachable && view.status !== 'paid') {
    return {
      kind: 'banner',
      tone: 'warning',
      heading: 'No pudimos consultar tu pago',
      body: ['Revisa tu app bancaria o contacta a la tienda.'],
    };
  }
  const amount = view.amountCentavos ? money(view.amountCentavos) : '';
  const forAmount: Part[] = amount ? [' por ', {strong: amount}] : [];
  const fromShop: Part[] = shopName ? [' de ', {strong: shopName}] : [];
  switch (view.status) {
    case 'pending': // CREATED: not sent yet, so never ask the buyer to approve anything
      return {kind: 'quiet', text: 'Preparando tu solicitud CoDi…'};
    case 'requested': {
      const left = countdown(view.expiresAt, now);
      return {
        kind: 'banner',
        tone: 'info',
        heading: 'Revisa tu celular',
        body: [
          'Abre tu app bancaria y autoriza la solicitud de pago CoDi',
          ...fromShop,
          ...forAmount,
          '. Nadie mueve tu dinero sin tu aprobación.',
        ],
        ...(left === null ? {} : {countdown: `Vence en ${left}`}),
        help: true,
      };
    }
    case 'paid':
      return {
        kind: 'banner',
        tone: 'success',
        heading: 'Pagado',
        body: ['Recibimos tu pago CoDi', ...forAmount, '. Tu pedido ya está pagado.'],
      };
    case 'checking': // money may or may not have moved: neutral, never "paid" or "failed"
      return {
        kind: 'banner',
        tone: 'info',
        heading: 'Estamos verificando tu pago',
        body: ['La tienda revisará el estado de tu solicitud CoDi y te contactará si hace falta algo.'],
      };
    case 'expired':
      return {
        kind: 'banner',
        tone: 'warning',
        heading: 'La solicitud venció',
        body: ['No se realizó ningún cargo. Contacta a la tienda para recibir una nueva solicitud.'],
      };
    case 'failed':
      return {
        kind: 'banner',
        tone: 'critical',
        heading: 'No pudimos enviar la solicitud CoDi',
        body: ['Verifica tu número o activa CoDi en tu app bancaria, y contacta a la tienda.'],
        help: true,
      };
    case 'refunded':
      return {
        kind: 'banner',
        tone: 'info',
        heading: 'Pago devuelto',
        body: ['La tienda registró la devolución de tu pago CoDi', ...forAmount, '. Si tienes dudas, contáctala.'],
      };
    default:
      return null; // a status this build doesn't know: show nothing rather than a wrong state
  }
}
