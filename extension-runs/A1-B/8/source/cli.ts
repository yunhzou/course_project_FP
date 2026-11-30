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
type StatementEvent = ReceiptInput & { eventId: string; void?: boolean };
type StatementInput = { events: StatementEvent[] };
type PartnerLine = {
  ref: string;
  revision: string;
  paid: number;
  minutes: number;
  kind: 'standard' | 'member' | 'flex' | 'flex-member';
  tender: 'mixed' | 'credit-only';
  voucher: number;
  void?: boolean;
};
type ReconcileInput = { lines: PartnerLine[] };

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

function cancellationAmounts(input: ReceiptInput) {
  const { refund, fee } = quote(input);
  const credit = input.booking.creditOnly === true
    ? Math.max(0, refund - 20)
    : Math.min(refund, input.creditUsed);
  return { refund, fee, cash: refund - credit, credit };
}

function receipt(input: ReceiptInput) {
  const { credit, cash, fee } = cancellationAmounts(input);
  return { id: input.booking.id, credit, cash, fee };
}

function preview({ booking, creditUsed, options }: PreviewInput) {
  return options.map((hours) => {
    const { refund, credit, cash } = cancellationAmounts({ booking, creditUsed, hours });
    return { hours, refund, credit, cash };
  });
}

function latestEvents<Event extends ReceiptInput>(events: Event[]) {
  const latestByBooking = new Map<string, Event>();
  for (const event of events) {
    // Replacing a value keeps the key in its original insertion order.
    latestByBooking.set(event.booking.id, event);
  }
  return Array.from(latestByBooking.values());
}

function summarizeReimbursements(amounts: Iterable<{ credit: number; cash: number; fee: number }>) {
  let count = 0;
  let credit = 0;
  let cash = 0;
  let fees = 0;

  for (const row of amounts) {
    count += 1;
    credit += row.credit;
    cash += row.cash;
    fees += row.fee;
  }

  return { count, credit, cash, fees };
}

function closeout({ events }: EventsInput) {
  return summarizeReimbursements(latestEvents(events).map(cancellationAmounts));
}

function exceptions({ events }: EventsInput) {
  const result: { id: string; fee: number }[] = [];
  for (const event of latestEvents(events)) {
    const { cash, fee } = cancellationAmounts(event);
    if (fee > 0 && cash === 0) {
      result.push({ id: event.booking.id, fee });
    }
  }
  return result;
}

function statement({ events }: StatementInput) {
  return latestEvents(events)
    .filter((event) => event.void !== true)
    .map((event) => ({
      id: event.booking.id,
      eventId: event.eventId,
      ...cancellationAmounts(event),
    }));
}

function reconcile({ lines }: ReconcileInput) {
  const events = lines.map((line): StatementEvent => ({
    booking: {
      id: line.ref,
      price: line.paid,
      member: line.kind === 'member' || line.kind === 'flex-member',
      flex: line.kind === 'flex' || line.kind === 'flex-member',
      creditOnly: line.tender === 'credit-only',
    },
    eventId: line.revision,
    hours: Math.floor(line.minutes / 60),
    creditUsed: line.voucher,
    void: line.void,
  }));

  const rows = statement({ events });
  const { cash, credit, fees } = summarizeReimbursements(rows);
  return { rows, totals: { cash, credit, fees } };
}

const command = process.argv[2];
const input: unknown = JSON.parse(readFileSync(0, 'utf8'));
if (command === 'quote') {
  console.log(JSON.stringify(quote(input as QuoteInput)));
} else if (command === 'receipt') {
  console.log(JSON.stringify(receipt(input as ReceiptInput)));
} else if (command === 'closeout') {
  console.log(JSON.stringify(closeout(input as EventsInput)));
} else if (command === 'preview') {
  console.log(JSON.stringify(preview(input as PreviewInput)));
} else if (command === 'exceptions') {
  console.log(JSON.stringify(exceptions(input as EventsInput)));
} else if (command === 'statement') {
  console.log(JSON.stringify(statement(input as StatementInput)));
} else if (command === 'reconcile') {
  console.log(JSON.stringify(reconcile(input as ReconcileInput)));
}
