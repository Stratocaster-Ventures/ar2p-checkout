import {describe, expect, it} from 'vitest';

import {countdown, screen, type ChargeView, type Part} from './screen';

const NOW = Date.parse('2026-12-08T12:00:00Z');
const opts = {shopName: 'Tienda Demo', now: NOW, unreachable: false};
const text = (parts: Part[]) => parts.map((p) => (typeof p === 'string' ? p : p.strong)).join('');
const banner = (view: ChargeView, o = opts) => {
  const s = screen(view, o);
  if (s?.kind !== 'banner') throw new Error(`expected a banner, got ${JSON.stringify(s)}`);
  return s;
};

describe('screen', () => {
  it.each(['loading', 'none'] as const)('%s shows nothing: it could be a card order', (status) => {
    expect(screen({status}, opts)).toBeNull();
    expect(screen({status}, {...opts, unreachable: true})).toBeNull();
  });

  it('pending is a quiet line, never an ask to approve', () => {
    expect(screen({status: 'pending', amountCentavos: 1}, opts)).toEqual({
      kind: 'quiet',
      text: 'Preparando tu solicitud CoDi…',
    });
  });

  it('requested names the shop and the amount in bold, with a countdown and the CoDi help', () => {
    const s = banner({status: 'requested', amountCentavos: 12345, expiresAt: '2026-12-08T12:05:42Z'});
    expect(s.heading).toBe('Revisa tu celular');
    expect(text(s.body)).toBe(
      'Abre tu app bancaria y autoriza la solicitud de pago CoDi de Tienda Demo por $123.45. ' +
        'Nadie mueve tu dinero sin tu aprobación.',
    );
    expect(s.body).toContainEqual({strong: 'Tienda Demo'});
    expect(s.body).toContainEqual({strong: '$123.45'});
    expect(s.countdown).toBe('Vence en 5:42');
    expect(s.help).toBe(true);
  });

  it('requested without an expiry has no countdown; a past expiry reads 0:00', () => {
    expect(banner({status: 'requested', amountCentavos: 1}).countdown).toBeUndefined();
    expect(countdown('2026-12-08T11:00:00Z', NOW)).toBe('0:00');
  });

  it('paid is a success banner without a text glyph', () => {
    const s = banner({status: 'paid', amountCentavos: 1});
    expect([s.tone, s.heading]).toEqual(['success', 'Pagado']);
    expect(text(s.body)).toBe('Recibimos tu pago CoDi por $0.01. Tu pedido ya está pagado.');
  });

  it('checking stays neutral', () => {
    const s = banner({status: 'checking', amountCentavos: 1});
    expect([s.tone, s.heading]).toEqual(['info', 'Estamos verificando tu pago']);
  });

  it('expired says nothing was charged', () => {
    const s = banner({status: 'expired', amountCentavos: 1});
    expect(s.tone).toBe('warning');
    expect(text(s.body)).toContain('No se realizó ningún cargo.');
  });

  it('failed is critical', () => {
    expect(banner({status: 'failed'}).heading).toBe('No pudimos enviar la solicitud CoDi');
  });

  it('refunded has its own message', () => {
    const s = banner({status: 'refunded', amountCentavos: 50000});
    expect(s.heading).toBe('Pago devuelto');
    expect(text(s.body)).toContain('$500.00');
  });

  it('repeated errors on a CoDi order show the fallback banner', () => {
    const s = banner({status: 'requested', amountCentavos: 1}, {...opts, unreachable: true});
    expect(s.heading).toBe('No pudimos consultar tu pago');
    expect(text(s.body)).toBe('Revisa tu app bancaria o contacta a la tienda.');
  });

  it('paid stays paid even if a later poll fails', () => {
    expect(banner({status: 'paid', amountCentavos: 1}, {...opts, unreachable: true}).heading).toBe('Pagado');
  });

  it('an unknown status shows nothing', () => {
    expect(screen({status: 'later' as never}, opts)).toBeNull();
  });
});
