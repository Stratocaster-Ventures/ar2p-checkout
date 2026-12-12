// What the block shows for a GET /ext/charges answer. Pure, so each UI state has a unit test (screen.test.ts).

export type Status = 'none' | 'pending' | 'requested' | 'paid' | 'checking' | 'expired' | 'failed' | 'refunded';

/** The `GET /ext/charges` body (ext_api.view): no phone, no Pey ids. `loading` = no answer yet. */
export interface ChargeView {
  status: Status | 'loading';
  amountCentavos?: number;
  expiresAt?: string;
}

/** Plain text, or a bold run (the shop name). */
export type Part = string | {strong: string};

export type Tone = 'info' | 'success' | 'warning' | 'critical';

export interface Screen {
  tone: Tone;
  heading: string; // the shared status label (docs/features/thank-you-extension.md, "UI standard")
  amount?: string; // "$1,234.56 MXN", shown after METHOD
  body: Part[];
  steps?: boolean; // show STEPS (the payer flow)
  spinner?: boolean; // live: we're still polling
  countdown?: string;
  help?: boolean; // show the "¿Qué es CoDi?" disclosure
}

// The product-wide status vocabulary: same labels and tones as the AR2P landing, rules pages and pay widget.
export const LABELS = {
  waiting: {heading: 'Esperando aprobación', tone: 'info'},
  paid: {heading: 'Pagado', tone: 'success'},
  expired: {heading: 'Expiró', tone: 'warning'},
  failed: {heading: 'No se pudo cobrar', tone: 'critical'},
} as const satisfies Record<string, {heading: string; tone: Tone}>;

export const METHOD = 'Pagar con CoDi (pey)';
export const STEPS = 'Revisa tu celular → Aprueba en tu banco → Listo';
export const HELP_SUMMARY = '¿Qué es CoDi?';
export const HELP_TEXT = 'Pagos digitales de Banco de México, sin comisión, desde tu app bancaria.';

/** "$1,234.56 MXN". */
export function money(centavos: number): string {
  const n = new Intl.NumberFormat('es-MX', {style: 'currency', currency: 'MXN'}).format(centavos / 100);
  return `${n} MXN`;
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
      tone: 'warning',
      heading: 'No pudimos consultar tu pago',
      body: ['Revisa tu app bancaria o contacta a la tienda.'],
    };
  }
  const amount = view.amountCentavos ? {amount: money(view.amountCentavos)} : {};
  const fromShop: Part[] = shopName ? [' de ', {strong: shopName}] : [];
  switch (view.status) {
    case 'pending': // CREATED: not sent yet, so never ask the buyer to approve anything
      return {...LABELS.waiting, ...amount, body: ['Preparando tu solicitud CoDi…'], spinner: true};
    case 'requested': {
      const left = countdown(view.expiresAt, now);
      return {
        ...LABELS.waiting,
        ...amount,
        body: [
          'Abre tu app bancaria y autoriza la solicitud de pago CoDi',
          ...fromShop,
          '. Nadie mueve tu dinero sin tu aprobación.',
        ],
        steps: true,
        spinner: true,
        ...(left === null ? {} : {countdown: `Vence en ${left}`}),
        help: true,
      };
    }
    case 'paid':
      return {...LABELS.paid, ...amount, body: ['Recibimos tu pago CoDi. Tu pedido ya está pagado.']};
    case 'checking': // money may or may not have moved: neutral, never "paid" or "failed"
      return {
        ...LABELS.waiting,
        ...amount,
        body: ['Estamos verificando tu pago. La tienda te contactará si hace falta algo.'],
      };
    case 'expired':
      return {
        ...LABELS.expired,
        ...amount,
        body: ['No se realizó ningún cargo. Contacta a la tienda para recibir una nueva solicitud.'],
      };
    case 'failed':
      return {
        ...LABELS.failed,
        ...amount,
        body: ['No pudimos enviar la solicitud CoDi. Verifica tu número o activa CoDi en tu app bancaria.'],
        help: true,
      };
    case 'refunded': // outside the four-label vocabulary on purpose: "Pagado" would be false here
      return {
        tone: 'info',
        heading: 'Pago devuelto',
        ...amount,
        body: ['La tienda registró la devolución de tu pago CoDi. Si tienes dudas, contáctala.'],
      };
    default:
      return null; // a status this build doesn't know: show nothing rather than a wrong state
  }
}
