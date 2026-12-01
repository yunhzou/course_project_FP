import { readFileSync } from 'node:fs';

type Booking = {
  id: string;
  price: number;
  member: boolean;
  flex?: boolean;
  creditOnly?: boolean;
  seats?: number;
};

type QuoteInput = {
  booking: Booking;
  hours: number;
  cancelled?: number;
};

type ReceiptInput = QuoteInput & { creditUsed: number };
type InstallmentsInput = {
  booking: Booking;
  creditUsed: number;
  steps: { key: string; qty: number; hours: number }[];
};
type SettlementInput = { plans: InstallmentsInput[] };
type PreviewInput = Omit<ReceiptInput, 'hours'> & { options: number[] };
type EventsInput = { events: ReceiptInput[] };
type StatementEvent = ReceiptInput & { eventId: string; void?: boolean };
type PartnerBooking = {
  ref: string;
  paid: number;
  kind: 'standard' | 'member' | 'flex' | 'flex-member';
  tender: 'mixed' | 'credit-only';
  voucher: number;
  seats?: number;
};
type ReconcileInput = {
  lines: (PartnerBooking & {
    revision: string;
    minutes: number;
    cancelled?: number;
    void?: boolean;
  })[];
};
type PayoutInput = {
  tickets: (PartnerBooking & {
    seats: number;
    parts: { code: string; units: number; minutes: number }[];
  })[];
};

function proratedPrice(price: number, seats: number, cancelled: number) {
  const scaledPrice = BigInt(price) * BigInt(cancelled);
  const seatCount = BigInt(seats);
  // BigInt division truncates toward zero, so round down a negative remainder.
  return Number(scaledPrice / seatCount - (scaledPrice % seatCount < 0n ? 1n : 0n));
}

function cancellationAmounts(gross: number, hours: number, { member, flex }: Pick<Booking, 'member' | 'flex'>) {
  const fullRefundHours = flex === true ? 24 : 48;
  let refund = 0;
  if (hours >= fullRefundHours) {
    refund = gross;
  } else if (flex === true) {
    // Rounding the one-quarter fee up rounds the three-quarter refund down.
    refund = gross - Math.ceil(gross / 4);
  } else if (hours >= 12 || member) {
    refund = Math.floor(gross / 2);
  }

  return { refund, fee: gross - refund };
}

function refundTender(refund: number, availableCredit: number, creditOnly?: boolean) {
  const credit = creditOnly === true
    ? Math.max(0, refund - 20)
    : Math.min(refund, availableCredit);
  return { credit, cash: refund - credit };
}

function quote({ booking, hours, cancelled }: QuoteInput) {
  const { price, seats = 1 } = booking;
  return cancellationAmounts(proratedPrice(price, seats, cancelled ?? seats), hours, booking);
}

function receipt(input: ReceiptInput) {
  const { refund, fee } = quote(input);
  return { id: input.booking.id, ...refundTender(refund, input.creditUsed, input.booking.creditOnly), fee };
}

function installments({ booking, creditUsed, steps }: InstallmentsInput) {
  const { price, seats = 1, creditOnly } = booking;
  let cancelled = 0;
  let previousPrice = 0;
  let remainingCredit = creditUsed;
  const rows = [];

  for (const { key, qty, hours } of steps) {
    cancelled += qty;
    const cumulativePrice = proratedPrice(price, seats, cancelled);
    const gross = cumulativePrice - previousPrice;
    previousPrice = cumulativePrice;

    const { refund, fee } = cancellationAmounts(gross, hours, booking);
    const { cash, credit } = refundTender(refund, remainingCredit, creditOnly);
    if (creditOnly !== true) {
      remainingCredit -= credit;
    }
    rows.push({ key, gross, refund, fee, cash, credit });
  }

  return rows;
}

function installmentReport(plans: InstallmentsInput[]) {
  const rows = [];
  const totals = { gross: 0, refund: 0, fee: 0, cash: 0, credit: 0 };
  for (const plan of plans) {
    for (const row of installments(plan)) {
      rows.push({ id: plan.booking.id, ...row });
      totals.gross += row.gross;
      totals.refund += row.refund;
      totals.fee += row.fee;
      totals.cash += row.cash;
      totals.credit += row.credit;
    }
  }
  return { rows, totals };
}

function preview({ booking, creditUsed, options, cancelled }: PreviewInput) {
  return options.map((hours) => {
    const { credit, cash } = receipt({ booking, creditUsed, hours, cancelled });
    return { hours, refund: credit + cash, credit, cash };
  });
}

function latestEvents<T extends ReceiptInput>(events: T[]) {
  const latestByBooking = new Map<string, T>();
  for (const event of events) {
    latestByBooking.set(event.booking.id, event);
  }
  return latestByBooking.values();
}

function closeout({ events }: EventsInput) {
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

function exceptions({ events }: EventsInput) {
  const result: { id: string; fee: number }[] = [];
  for (const event of latestEvents(events)) {
    const { id, cash, fee } = receipt(event);
    if (fee > 0 && cash === 0) {
      result.push({ id, fee });
    }
  }
  return result;
}

function statement({ events }: { events: StatementEvent[] }) {
  const rows = [];
  for (const event of latestEvents(events)) {
    if (event.void === true) {
      continue;
    }
    const { id, fee, cash, credit } = receipt(event);
    rows.push({ id, eventId: event.eventId, refund: cash + credit, fee, cash, credit });
  }
  return rows;
}

function bookingFromPartner({ ref, paid, kind, tender, voucher, seats }: PartnerBooking) {
  return {
    booking: {
      id: ref,
      price: paid,
      member: kind === 'member' || kind === 'flex-member',
      flex: kind === 'flex' || kind === 'flex-member',
      creditOnly: tender === 'credit-only',
      seats,
    },
    creditUsed: voucher,
  };
}

function completedHours(minutes: number) {
  return Math.floor(minutes / 60);
}

function payout({ tickets }: PayoutInput) {
  const plans = tickets.map((ticket) => ({
    ...bookingFromPartner(ticket),
    steps: ticket.parts.map(({ code, units, minutes }) => ({
      key: code,
      qty: units,
      hours: completedHours(minutes),
    })),
  }));
  return installmentReport(plans);
}

function reconcile({ lines }: ReconcileInput) {
  const events = lines.map((line) => ({
    ...bookingFromPartner(line),
    eventId: line.revision,
    hours: completedHours(line.minutes),
    cancelled: line.cancelled,
    void: line.void,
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
} else if (command === 'installments') {
  const input = JSON.parse(readFileSync(0, 'utf8')) as InstallmentsInput;
  console.log(JSON.stringify(installments(input)));
} else if (command === 'settlement') {
  const { plans } = JSON.parse(readFileSync(0, 'utf8')) as SettlementInput;
  console.log(JSON.stringify(installmentReport(plans)));
} else if (command === 'payout') {
  const input = JSON.parse(readFileSync(0, 'utf8')) as PayoutInput;
  console.log(JSON.stringify(payout(input)));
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
