import { readFileSync } from 'node:fs';

type QuoteInput = {
  booking: { id: unknown; price: number; member: boolean };
  hours: number;
};

type ReceiptInput = QuoteInput & { creditUsed: number };

function quote({ booking: { price, member }, hours }: QuoteInput) {
  let refund = 0;

  if (hours >= 48) {
    refund = price;
  } else if (hours >= 12 || member) {
    refund = Math.floor(price / 2);
  }

  return { refund, fee: price - refund };
}

const command = process.argv[2];

if (command === 'quote') {
  const input = JSON.parse(readFileSync(0, 'utf8')) as QuoteInput;
  process.stdout.write(JSON.stringify(quote(input)) + '\n');
} else if (command === 'receipt') {
  const input = JSON.parse(readFileSync(0, 'utf8')) as ReceiptInput;
  const { refund, fee } = quote(input);
  const credit = Math.min(refund, input.creditUsed);
  const cash = refund - credit;

  process.stdout.write(JSON.stringify({ id: input.booking.id, credit, cash, fee }) + '\n');
}
