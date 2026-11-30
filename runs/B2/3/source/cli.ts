import { readFileSync } from "node:fs";

type QuoteInput = {
  booking: { id: string | number; price: number; member: boolean };
  hours: number;
};

type Quote = { refund: number; fee: number };

type ReceiptInput = QuoteInput & { creditUsed: number };

type CloseoutInput = { events: ReceiptInput[] };

function quote({ booking: { price, member }, hours }: QuoteInput): Quote {
  const halfPrice = Math.floor(price / 2);
  const refund = hours >= 48 ? price : hours >= 12 || member ? halfPrice : 0;
  return { refund, fee: price - refund };
}

function receipt(input: ReceiptInput) {
  const { refund, fee } = quote(input);
  const credit = Math.min(refund, input.creditUsed);
  return { id: input.booking.id, credit, cash: refund - credit, fee };
}

function closeout({ events }: CloseoutInput) {
  const seen = new Set<QuoteInput["booking"]["id"]>();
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

const commands = { quote, receipt, closeout };
const command = process.argv[2];
if (Object.hasOwn(commands, command)) {
  const run = commands[command as keyof typeof commands];
  const input = JSON.parse(readFileSync(0, "utf8"));
  const output = run(input);
  process.stdout.write(JSON.stringify(output) + "\n");
}
