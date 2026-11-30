import { readFileSync } from 'node:fs';

type QuoteInput = {
  booking: {
    id: string;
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
type StatementEvent = ReceiptInput & { eventId: string };
type ReconcileInput = {
  lines: {
    ref: string;
    revision: string;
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
    // Rounding the one-quarter fee up rounds the three-quarter refund down.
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

function preview({ booking, creditUsed, options }: PreviewInput) {
  return options.map((hours) => {
    const { credit, cash } = receipt({ booking, creditUsed, hours });
    return { hours, refund: credit + cash, credit, cash };
  });
}

function* firstReceipts(events: ReceiptInput[]) {
  const seen = new Set<string>();
  for (const event of events) {
    const { id } = event.booking;
    if (seen.has(id)) {
      continue;
    }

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
  const result: { id: string; fee: number }[] = [];
  for (const { id, cash, fee } of firstReceipts(events)) {
    if (fee > 0 && cash === 0) {
      result.push({ id, fee });
    }
  }
  return result;
}

function statement({ events }: { events: StatementEvent[] }) {
  const latestByBooking = new Map<string, StatementEvent>();
  for (const event of events) {
    latestByBooking.set(event.booking.id, event);
  }

  return Array.from(latestByBooking.values(), (event) => {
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
  console.log(JSON.stringify(quote(input)));
} else if (command === 'receipt') {
  const input = JSON.parse(readFileSync(0, 'utf8')) as ReceiptInput;
  console.log(JSON.stringify(receipt(input)));
} else if (command === 'closeout') {
  const input = JSON.parse(readFileSync(0, 'utf8')) as EventsInput;
  console.log(JSON.stringify(closeout(input)));
} else if (command === 'preview') {
  const input = JSON.parse(readFileSync(0, 'utf8')) as PreviewInput;
  console.log(JSON.stringify(preview(input)));
} else if (command === 'exceptions') {
  const input = JSON.parse(readFileSync(0, 'utf8')) as EventsInput;
  console.log(JSON.stringify(exceptions(input)));
} else if (command === 'statement') {
  const input = JSON.parse(readFileSync(0, 'utf8')) as { events: StatementEvent[] };
  console.log(JSON.stringify(statement(input)));
} else if (command === 'reconcile') {
  const input = JSON.parse(readFileSync(0, 'utf8')) as ReconcileInput;
  console.log(JSON.stringify(reconcile(input)));
}
