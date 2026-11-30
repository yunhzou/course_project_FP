import { readFileSync } from 'node:fs';

type QuoteInput = {
  booking: { id: string; price: number; member: boolean };
  hours: number;
};

if (process.argv[2] === 'quote') {
  const { booking: { price, member }, hours } = JSON.parse(
    readFileSync(0, 'utf8'),
  ) as QuoteInput;

  let refund = 0;
  if (hours >= 48) {
    refund = price;
  } else if (hours >= 12 || member) {
    refund = Math.floor(price / 2);
  }

  console.log(JSON.stringify({ refund, fee: price - refund }));
}
