// Markets module UI: the "price" card (stock / crypto / currency quotes). No settings section:
// the Modules tab shows the generic "No settings." body.
import { defineModule } from './registry.js';
import { cardKit } from '../cards.js';

const { h, str, num, signed, sparkline, fmtMoney } = cardKit;

function price(d) {
  const pct = num(d.change_pct);
  const up = pct === null ? (num(d.change_abs) || 0) >= 0 : pct >= 0;
  const cls = up ? 'up' : 'down';
  const absDigits = d.asset === 'fx' || Math.abs(num(d.change_abs) || 0) < 0.01 ? 4 : 2;
  const chg = [signed(d.change_abs, absDigits), pct !== null ? `(${signed(pct, 2, '%')})` : ''].filter(Boolean).join(' ');
  return {
    title: d.name ? `${d.name}${d.symbol ? ` (${d.symbol})` : ''}` : str(d.symbol) || 'Quote',
    body: [
      h('div.row', { style: { alignItems: 'baseline', gap: '.8em' } },
        h('span.big', fmtMoney(d.price, d.currency, d.asset)),
        chg && h(`span.${cls}`, `${up ? '▲' : '▼'} ${chg}`)),
      sparkline(d.spark, up),
      h('div.sub', { style: { marginTop: '.4em' } },
        [{ crypto: 'Crypto', stock: 'Stock', fx: 'Currency' }[d.asset] || (d.asset && String(d.asset).toUpperCase()),
          d.spark && d.spark.length ? `${d.spark.length} pts` : null, d.source]
          .filter(Boolean).join(' · ')),
    ],
  };
}

defineModule({
  id: 'markets',
  cards: { price },
  cardOpts: { price: { label: 'quote' } },
});
