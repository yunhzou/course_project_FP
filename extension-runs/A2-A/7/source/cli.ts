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
type EventListInput = { events: ReceiptInput[] };
type StatementEvent = ReceiptInput & { eventId: string };
type StatementInput = { events: StatementEvent[] };
type PreviewInput = Omit<ReceiptInput, 'hours'> & { options: number[] };
type ReconcileInput = {
  lines: {
    ref: QuoteInput['booking']['id'];
    revision: StatementEvent['eventId'];
    paid: number;
    minutes: number;
    kind: 'standard' | 'member' | 'flex' | 'flex-member';
    tender: 'mixed' | 'credit-only';
    voucher: number;
  }[];
};

function quote({ booking: { price, member, flex }, hours }: QuoteInput) {
  const fullRefundHours = flex === true ? 24 : 48;
  let refund = 0;

  if (hours >= fullRefundHours) {
    refund = price;
  } else if (flex === true) {
    // Subtracting a quarter rounded up leaves three quarters rounded down.
    refund = price - Math.ceil(price / 4);
  } else if (hours >= 12 || member) {
    refund = Math.floor(price / 2);
  }

  return { refund, fee: price - refund };
}

function receipt(input: ReceiptInput) {
  const { refund, fee } = quote(input);
  const credit = input.booking.creditOnly === true ? refund : Math.min(refund, input.creditUsed);
  return { id: input.booking.id, credit, cash: refund - credit, fee };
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

function closeout({ events }: EventListInput) {
  let count = 0;
  let credit = 0;
  let cash = 0;
  let fees = 0;

  for (const event of firstEvents(events)) {
    const amounts = receipt(event);
    count += 1;
    credit += amounts.credit;
    cash += amounts.cash;
    fees += amounts.fee;
  }

  return { count, credit, cash, fees };
}

function preview({ booking, creditUsed, options }: PreviewInput) {
  return options.map((hours) => {
    const { credit, cash } = receipt({ booking, hours, creditUsed });
    return { hours, refund: credit + cash, credit, cash };
  });
}

function exceptions({ events }: EventListInput) {
  const result = [];

  for (const event of firstEvents(events)) {
    const { id, cash, fee } = receipt(event);
    if (fee > 0 && cash === 0) result.push({ id, fee });
  }

  return result;
}

function statement({ events }: StatementInput) {
  const latestEvents = new Map<QuoteInput['booking']['id'], StatementEvent>();

  for (const event of events) {
    latestEvents.set(event.booking.id, event);
  }

  return Array.from(latestEvents.values(), (event) => {
    const { id, fee, cash, credit } = receipt(event);
    return { id, eventId: event.eventId, refund: cash + credit, fee, cash, credit };
  });
}

function reconcile({ lines }: ReconcileInput) {
  const events = lines.map(({ ref, revision, paid, minutes, kind, tender, voucher }) => ({
    booking: {
      id: ref,
      price: paid,
      member: kind === 'member' || kind === 'flex-member',
      flex: kind === 'flex' || kind === 'flex-member',
      creditOnly: tender === 'credit-only',
    },
    eventId: revision,
    hours: Math.floor(minutes / 60),
    creditUsed: voucher,
  }));
  const rows = statement({ events });
  const totals = { cash: 0, credit: 0, fees: 0 };

  for (const { cash, credit, fee } of rows) {
    totals.cash += cash;
    totals.credit += credit;
    totals.fees += fee;
  }

  return { rows, totals };
}

const command = process.argv[2];

if (command === 'quote') {
  const input = JSON.parse(readFileSync(0, 'utf8')) as QuoteInput;
  process.stdout.write(JSON.stringify(quote(input)) + '\n');
} else if (command === 'receipt') {
  const input = JSON.parse(readFileSync(0, 'utf8')) as ReceiptInput;
  process.stdout.write(JSON.stringify(receipt(input)) + '\n');
} else if (command === 'closeout') {
  const input = JSON.parse(readFileSync(0, 'utf8')) as EventListInput;
  process.stdout.write(JSON.stringify(closeout(input)) + '\n');
} else if (command === 'preview') {
  const input = JSON.parse(readFileSync(0, 'utf8')) as PreviewInput;
  process.stdout.write(JSON.stringify(preview(input)) + '\n');
} else if (command === 'exceptions') {
  const input = JSON.parse(readFileSync(0, 'utf8')) as EventListInput;
  process.stdout.write(JSON.stringify(exceptions(input)) + '\n');
} else if (command === 'statement') {
  const input = JSON.parse(readFileSync(0, 'utf8')) as StatementInput;
  process.stdout.write(JSON.stringify(statement(input)) + '\n');
} else if (command === 'reconcile') {
  const input = JSON.parse(readFileSync(0, 'utf8')) as ReconcileInput;
  process.stdout.write(JSON.stringify(reconcile(input)) + '\n');
}
