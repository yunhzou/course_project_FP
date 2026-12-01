import { readFileSync } from 'node:fs';

type QuoteInput = {
  booking: {
    id: unknown;
    price: number;
    seats?: number;
    member: boolean;
    flex?: boolean;
    creditOnly?: boolean;
  };
  hours: number;
  cancelled?: number;
};

type ReceiptInput = QuoteInput & { creditUsed: number };
type EventListInput = { events: ReceiptInput[] };
type StatementEvent = ReceiptInput & { eventId: string; void?: boolean };
type StatementInput = { events: StatementEvent[] };
type PreviewInput = Omit<ReceiptInput, 'hours'> & { options: number[] };
type ReconcileInput = {
  lines: {
    ref: QuoteInput['booking']['id'];
    revision: StatementEvent['eventId'];
    paid: number;
    seats?: number;
    cancelled?: number;
    minutes: number;
    kind: 'standard' | 'member' | 'flex' | 'flex-member';
    tender: 'mixed' | 'credit-only';
    voucher: number;
    void?: boolean;
  }[];
};

function quote({ booking: { price, seats = 1, member, flex }, hours, cancelled = seats }: QuoteInput) {
  // Integer division rounds down without losing precision in the product.
  const eligiblePrice = cancelled === seats
    ? price
    : Number(BigInt(price) * BigInt(cancelled) / BigInt(seats));
  const fullRefundHours = flex === true ? 24 : 48;
  let refund = 0;

  if (hours >= fullRefundHours) {
    refund = eligiblePrice;
  } else if (flex === true) {
    // Subtracting a quarter rounded up leaves three quarters rounded down.
    refund = eligiblePrice - Math.ceil(eligiblePrice / 4);
  } else if (hours >= 12 || member) {
    refund = Math.floor(eligiblePrice / 2);
  }

  return { refund, fee: eligiblePrice - refund };
}

function receipt(input: ReceiptInput) {
  const { refund, fee } = quote(input);
  const credit = input.booking.creditOnly === true
    ? refund - Math.min(refund, 20)
    : Math.min(refund, input.creditUsed);
  return { id: input.booking.id, credit, cash: refund - credit, fee };
}

function latestEvents<Event extends ReceiptInput>(events: Event[]) {
  const latest = new Map<QuoteInput['booking']['id'], Event>();

  for (const event of events) {
    latest.set(event.booking.id, event);
  }

  return latest.values();
}

function closeout({ events }: EventListInput) {
  let count = 0;
  let credit = 0;
  let cash = 0;
  let fees = 0;

  for (const event of latestEvents(events)) {
    const amounts = receipt(event);
    count += 1;
    credit += amounts.credit;
    cash += amounts.cash;
    fees += amounts.fee;
  }

  return { count, credit, cash, fees };
}

function preview({ booking, creditUsed, options, cancelled }: PreviewInput) {
  return options.map((hours) => {
    const { credit, cash } = receipt({ booking, hours, creditUsed, cancelled });
    return { hours, refund: credit + cash, credit, cash };
  });
}

function exceptions({ events }: EventListInput) {
  const result = [];

  for (const event of latestEvents(events)) {
    const { id, cash, fee } = receipt(event);
    if (fee > 0 && cash === 0) result.push({ id, fee });
  }

  return result;
}

function statement({ events }: StatementInput) {
  const rows = [];

  for (const event of latestEvents(events)) {
    if (event.void === true) continue;
    const { id, fee, cash, credit } = receipt(event);
    rows.push({ id, eventId: event.eventId, refund: cash + credit, fee, cash, credit });
  }

  return rows;
}

function reconcile({ lines }: ReconcileInput) {
  const events = lines.map(({ ref, revision, paid, seats, cancelled, minutes, kind, tender, voucher, void: isVoid }) => ({
    booking: {
      id: ref,
      price: paid,
      seats,
      member: kind === 'member' || kind === 'flex-member',
      flex: kind === 'flex' || kind === 'flex-member',
      creditOnly: tender === 'credit-only',
    },
    eventId: revision,
    hours: Math.floor(minutes / 60),
    cancelled,
    creditUsed: voucher,
    void: isVoid === true,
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
