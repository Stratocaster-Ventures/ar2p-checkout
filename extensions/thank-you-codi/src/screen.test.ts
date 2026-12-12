import {describe, expect, it} from 'vitest';

import {countdown, money, screen, type ChargeView, type Part, type Status} from './screen';

const NOW = Date.parse('2026-12-08T12:00:00Z');
const opts = {shopName: 'Tienda Demo', now: NOW, unreachable: false};
const text = (parts: Part[]) => parts.map((p) => (typeof p === 'string' ? p : p.strong)).join('');
const shown = (view: ChargeView, o = opts) => {
  const s = screen(view, o);
  if (s === null) throw new Error(`expected a banner for ${JSON.stringify(view)}`);
  return s;
};

describe('screen', () => {
  // The UI standard: every charge state maps to one shared label and tone (docs/features/thank-you-extension.md).
  it.each<[Status, string, string, boolean]>([
    ['pending', 'Esperando aprobación', 'info', true],
    ['requested', 'Esperando aprobación', 'info', true],
    ['checking', 'Esperando aprobación', 'info', false],
    ['paid', 'Pagado', 'success', false],
    ['expired', 'Expiró', 'warning', false],
    ['failed', 'No se pudo cobrar', 'critical', false],
    ['refunded', 'Pago devuelto', 'info', false],
  ])('%s → "%s" (%s), spinner %s', (status, heading, tone, spinner) => {
    const s = shown({status, amountCentavos: 123456});
    expect([s.heading, s.tone, Boolean(s.spinner)]).toEqual([heading, tone, spinner]);
    expect(s.amount).toBe('$1,234.56 MXN');
  });

  it.each(['loading', 'none'] as const)('%s shows nothing: it could be a card order', (status) => {
    expect(screen({status}, opts)).toBeNull();
    expect(screen({status}, {...opts, unreachable: true})).toBeNull();
  });

  it('pending is never an ask to approve', () => {
    const s = shown({status: 'pending', amountCentavos: 1});
    expect(text(s.body)).toBe('Preparando tu solicitud CoDi…');
    expect(s.steps).toBeUndefined();
  });

  it('requested names the shop in bold, with the steps, a countdown and the CoDi help', () => {
    const s = shown({status: 'requested', amountCentavos: 12345, expiresAt: '2026-12-08T12:05:42Z'});
    expect(text(s.body)).toBe(
      'Abre tu app bancaria y autoriza la solicitud de pago CoDi de Tienda Demo. ' +
        'Nadie mueve tu dinero sin tu aprobación.',
    );
    expect(s.body).toContainEqual({strong: 'Tienda Demo'});
    expect(s.amount).toBe('$123.45 MXN');
    expect([s.steps, s.countdown, s.help]).toEqual([true, 'Vence en 5:42', true]);
  });

  it('requested without an expiry has no countdown; a past expiry reads 0:00', () => {
    expect(shown({status: 'requested', amountCentavos: 1}).countdown).toBeUndefined();
    expect(countdown('2026-12-08T11:00:00Z', NOW)).toBe('0:00');
  });

  it('money is "$X MXN" with thousands separators', () => {
    expect(money(1)).toBe('$0.01 MXN');
    expect(money(123456789)).toBe('$1,234,567.89 MXN');
  });

  it('no amount means no amount line', () => {
    expect(shown({status: 'failed'}).amount).toBeUndefined();
  });

  it('paid, expired and failed keep their detail', () => {
    expect(text(shown({status: 'paid', amountCentavos: 1}).body)).toBe(
      'Recibimos tu pago CoDi. Tu pedido ya está pagado.',
    );
    expect(text(shown({status: 'expired', amountCentavos: 1}).body)).toContain('No se realizó ningún cargo.');
    expect(text(shown({status: 'failed'}).body)).toContain('No pudimos enviar la solicitud CoDi.');
  });

  it('repeated errors on a CoDi order show the fallback banner', () => {
    const s = shown({status: 'requested', amountCentavos: 1}, {...opts, unreachable: true});
    expect([s.heading, s.tone]).toEqual(['No pudimos consultar tu pago', 'warning']);
    expect(text(s.body)).toBe('Revisa tu app bancaria o contacta a la tienda.');
  });

  it('paid stays paid even if a later poll fails', () => {
    expect(shown({status: 'paid', amountCentavos: 1}, {...opts, unreachable: true}).heading).toBe('Pagado');
  });

  it('an unknown status shows nothing', () => {
    expect(screen({status: 'later' as never}, opts)).toBeNull();
  });
});
