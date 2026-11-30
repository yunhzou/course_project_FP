import { readFileSync } from "node:fs";

type QuoteInput = {
  booking: {
    id: string | number;
    price: number;
    member: boolean;
    flex?: boolean;
    creditOnly?: boolean;
  };
  hours: number;
};

type Quote = { refund: number; fee: number };

type ReceiptInput = QuoteInput & { creditUsed: number };

type EventsInput = { events: ReceiptInput[] };

type PreviewInput = Omit<ReceiptInput, "hours"> & { options: number[] };

function quote({ booking: { price, member, flex }, hours }: QuoteInput): Quote {
  const fullRefundHours = flex === true ? 24 : 48;
  const standardPartialRefund = hours >= 12 || member ? Math.floor(price / 2) : 0;
  const partialRefund = flex === true ? price - Math.ceil(price / 4) : standardPartialRefund;
  const refund = hours >= fullRefundHours ? price : partialRefund;
  return { refund, fee: price - refund };
}

function reimbursement(input: ReceiptInput) {
  const { refund, fee } = quote(input);
  const credit = input.booking.creditOnly === true ? refund : Math.min(refund, input.creditUsed);
  return { refund, fee, credit, cash: refund - credit };
}

function receipt(input: ReceiptInput) {
  const { credit, cash, fee } = reimbursement(input);
  return { id: input.booking.id, credit, cash, fee };
}

function preview({ booking, creditUsed, options }: PreviewInput) {
  return options.map((hours) => {
    const { refund, credit, cash } = reimbursement({ booking, hours, creditUsed });
    return { hours, refund, credit, cash };
  });
}

function* firstReceipts(events: ReceiptInput[]) {
  const seen = new Set<QuoteInput["booking"]["id"]>();
  for (const event of events) {
    const { id } = event.booking;
    if (seen.has(id)) continue;
    seen.add(id);
    yield receipt(event);
  }
}

function closeout({ events }: EventsInput) {
  let count = 0;
  let credit = 0;
  let cash = 0;
  let fees = 0;

  for (const amounts of firstReceipts(events)) {
    count += 1;
    credit += amounts.credit;
    cash += amounts.cash;
    fees += amounts.fee;
  }

  return { count, credit, cash, fees };
}

function exceptions({ events }: EventsInput) {
  const results: { id: QuoteInput["booking"]["id"]; fee: number }[] = [];
  for (const { id, fee, cash } of firstReceipts(events)) {
    if (fee > 0 && cash === 0) results.push({ id, fee });
  }
  return results;
}

const commands = { quote, receipt, closeout, preview, exceptions };
const command = process.argv[2];
if (Object.hasOwn(commands, command)) {
  const run = commands[command as keyof typeof commands];
  const input = JSON.parse(readFileSync(0, "utf8"));
  const output = process.argv[3] === "--ticket"
    ? { ticket: input.ticket, result: run(input.payload) }
    : run(input);
  process.stdout.write(JSON.stringify(output) + "\n");
}
