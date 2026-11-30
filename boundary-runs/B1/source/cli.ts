import { readFileSync } from 'node:fs';

type QuoteInput = {
  booking: {
    id: unknown;
    price: number;
    member: boolean;
    flex?: boolean;
    creditOnly?: boolean;
  };
  hours: number;
};

type ReceiptInput = QuoteInput & { creditUsed: number };
type PreviewInput = Omit<ReceiptInput, 'hours'> & { options: number[] };
type EventsInput = { events: ReceiptInput[] };

function quote({ booking: { price, member, flex }, hours }: QuoteInput) {
  const fullRefundHours = flex === true ? 24 : 48;
  let refund = 0;
  if (hours >= fullRefundHours) {
    refund = price;
  } else if (flex === true) {
    refund = price - Math.ceil(price / 4);
  } else if (hours >= 12 || member) {
    refund = Math.floor(price / 2);
  }

  return { refund, fee: price - refund };
}

function reimbursement(input: ReceiptInput) {
  const { refund, fee } = quote(input);
  const credit = input.booking.creditOnly === true ? refund : Math.min(refund, input.creditUsed);
  return { refund, credit, cash: refund - credit, fee };
}

function receipt(input: ReceiptInput) {
  const { credit, cash, fee } = reimbursement(input);
  return { id: input.booking.id, credit, cash, fee };
}

function preview({ booking, creditUsed, options }: PreviewInput) {
  return options.map((hours) => {
    const { refund, credit, cash } = reimbursement({ booking, creditUsed, hours });
    return { hours, refund, credit, cash };
  });
}

function* firstEvents(events: ReceiptInput[]) {
  const seen = new Set<QuoteInput['booking']['id']>();
  for (const event of events) {
    const { id } = event.booking;
    if (seen.has(id)) continue;
    seen.add(id);
    yield event;
  }
}

function closeout({ events }: EventsInput) {
  const totals = { count: 0, credit: 0, cash: 0, fees: 0 };
  for (const event of firstEvents(events)) {
    const { credit, cash, fee } = receipt(event);
    totals.count++;
    totals.credit += credit;
    totals.cash += cash;
    totals.fees += fee;
  }

  return totals;
}

function exceptions({ events }: EventsInput) {
  const results: { id: QuoteInput['booking']['id']; fee: number }[] = [];
  for (const event of firstEvents(events)) {
    const { id, cash, fee } = receipt(event);
    if (fee > 0 && cash === 0) results.push({ id, fee });
  }
  return results;
}

const commands = { quote, receipt, closeout, preview, exceptions };
const command = process.argv[2];
if (Object.hasOwn(commands, command)) {
  const input = JSON.parse(readFileSync(0, 'utf8'));
  const withTicket = process.argv[3] === '--ticket';
  const result = commands[command as keyof typeof commands](withTicket ? input.payload : input);
  const output = withTicket ? { ticket: input.ticket, result } : result;
  process.stdout.write(`${JSON.stringify(output)}\n`);
}
