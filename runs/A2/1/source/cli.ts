import { readFileSync } from 'node:fs';

type QuoteInput = {
  booking: { id: unknown; price: number; member: boolean };
  hours: number;
};

if (process.argv[2] === 'quote') {
  const { booking: { price, member }, hours } = JSON.parse(readFileSync(0, 'utf8')) as QuoteInput;
  const half = Math.floor(price / 2);
  let refund = 0;

  if (hours >= 48) {
    refund = price;
  } else if (hours >= 12 || member) {
    refund = half;
  }

  process.stdout.write(JSON.stringify({ refund, fee: price - refund }) + '\n');
}
