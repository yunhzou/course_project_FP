import { readFileSync } from 'node:fs';

type QuoteInput = {
  booking: { id: unknown; price: number; member: boolean };
  hours: number;
};

function quote({ booking: { price, member }, hours }: QuoteInput) {
  let refund = 0;
  if (hours >= 48) {
    refund = price;
  } else if (hours >= 12 || member) {
    refund = Math.floor(price / 2);
  }

  return { refund, fee: price - refund };
}

if (process.argv[2] === 'quote') {
  const input: QuoteInput = JSON.parse(readFileSync(0, 'utf8'));
  process.stdout.write(`${JSON.stringify(quote(input))}\n`);
}
