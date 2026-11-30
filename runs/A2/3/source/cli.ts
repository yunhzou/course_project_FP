import { readFileSync } from 'node:fs';

type QuoteInput = {
  booking: { id: unknown; price: number; member: boolean };
  hours: number;
};

type ReceiptInput = QuoteInput & { creditUsed: number };
type CloseoutInput = { events: ReceiptInput[] };

function quote({ booking: { price, member }, hours }: QuoteInput) {
  let refund = 0;

  if (hours >= 48) {
    refund = price;
  } else if (hours >= 12 || member) {
    refund = Math.floor(price / 2);
  }

  return { refund, fee: price - refund };
}

function receipt(input: ReceiptInput) {
  const { refund, fee } = quote(input);
  const credit = Math.min(refund, input.creditUsed);
  return { id: input.booking.id, credit, cash: refund - credit, fee };
}

function closeout({ events }: CloseoutInput) {
  const seen = new Set<QuoteInput['booking']['id']>();
  let credit = 0;
  let cash = 0;
  let fees = 0;

  for (const event of events) {
    const { id } = event.booking;
    if (seen.has(id)) continue;
    seen.add(id);

    const amounts = receipt(event);
    credit += amounts.credit;
    cash += amounts.cash;
    fees += amounts.fee;
  }

  return { count: seen.size, credit, cash, fees };
}

const command = process.argv[2];

if (command === 'quote') {
  const input = JSON.parse(readFileSync(0, 'utf8')) as QuoteInput;
  process.stdout.write(JSON.stringify(quote(input)) + '\n');
} else if (command === 'receipt') {
  const input = JSON.parse(readFileSync(0, 'utf8')) as ReceiptInput;
  process.stdout.write(JSON.stringify(receipt(input)) + '\n');
} else if (command === 'closeout') {
  const input = JSON.parse(readFileSync(0, 'utf8')) as CloseoutInput;
  process.stdout.write(JSON.stringify(closeout(input)) + '\n');
}
