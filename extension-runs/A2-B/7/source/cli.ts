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
type LedgerLine = {
  ref: QuoteInput['booking']['id'];
  revision: string;
  paid: number;
  minutes: number;
  kind: 'standard' | 'member' | 'flex' | 'flex-member';
  tender: 'mixed' | 'credit-only';
  voucher: number;
};
type ReconcileInput = { lines: LedgerLine[] };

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

function cancellationAmounts(input: ReceiptInput) {
  const { refund, fee } = quote(input);
  const credit = input.booking.creditOnly === true ? refund : Math.min(refund, input.creditUsed);
  return { refund, fee, cash: refund - credit, credit };
}

function receipt(input: ReceiptInput) {
  const { credit, cash, fee } = cancellationAmounts(input);
  return { id: input.booking.id, credit, cash, fee };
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
    const amounts = cancellationAmounts(event);
    count += 1;
    credit += amounts.credit;
    cash += amounts.cash;
    fees += amounts.fee;
  }

  return { count, credit, cash, fees };
}

function preview({ booking, creditUsed, options }: PreviewInput) {
  return options.map((hours) => {
    const { refund, credit, cash } = cancellationAmounts({ booking, hours, creditUsed });
    return { hours, refund, credit, cash };
  });
}

function exceptions({ events }: EventListInput) {
  const result = [];

  for (const event of firstEvents(events)) {
    const { cash, fee } = cancellationAmounts(event);
    if (fee > 0 && cash === 0) result.push({ id: event.booking.id, fee });
  }

  return result;
}

function statement({ events }: StatementInput) {
  const latestByBooking = new Map<QuoteInput['booking']['id'], StatementEvent>();

  for (const event of events) {
    // Replacing a value preserves the key's original insertion order.
    latestByBooking.set(event.booking.id, event);
  }

  return Array.from(latestByBooking, ([id, event]) => ({
    id,
    eventId: event.eventId,
    ...cancellationAmounts(event),
  }));
}

function ledgerEvent({ ref, revision, paid, minutes, kind, tender, voucher }: LedgerLine): StatementEvent {
  return {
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
  };
}

function reconcile({ lines }: ReconcileInput) {
  const rows = statement({ events: lines.map(ledgerEvent) });
  const totals = { cash: 0, credit: 0, fees: 0 };

  for (const { cash, credit, fee } of rows) {
    totals.cash += cash;
    totals.credit += credit;
    totals.fees += fee;
  }

  return { rows, totals };
}

function run<Input>(transform: (input: Input) => unknown) {
  const input = JSON.parse(readFileSync(0, 'utf8')) as Input;
  process.stdout.write(JSON.stringify(transform(input)) + '\n');
}

const command = process.argv[2];

if (command === 'quote') {
  run(quote);
} else if (command === 'receipt') {
  run(receipt);
} else if (command === 'closeout') {
  run(closeout);
} else if (command === 'preview') {
  run(preview);
} else if (command === 'exceptions') {
  run(exceptions);
} else if (command === 'statement') {
  run(statement);
} else if (command === 'reconcile') {
  run(reconcile);
}
