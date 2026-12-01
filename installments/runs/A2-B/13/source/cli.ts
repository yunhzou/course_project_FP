import { readFileSync } from 'node:fs';

type Booking = {
  id: unknown;
  price: number;
  seats?: number;
  member: boolean;
  flex?: boolean;
  creditOnly?: boolean;
};

type QuoteInput = {
  booking: Booking;
  hours: number;
  cancelled?: number;
};

type ReceiptInput = QuoteInput & { creditUsed: number };
type InstallmentStep = { key: string; qty: number; hours: number };
type InstallmentsInput = {
  booking: Booking;
  creditUsed: number;
  steps: InstallmentStep[];
};
type HistoryInput = Omit<InstallmentsInput, 'steps'> & {
  changes: (InstallmentStep & { void?: boolean })[];
};
type SettlementInput = { plans: (InstallmentsInput | HistoryInput)[] };
type PartnerBooking = {
  ref: Booking['id'];
  paid: number;
  seats?: number;
  kind: 'standard' | 'member' | 'flex' | 'flex-member';
  tender: 'mixed' | 'credit-only';
  voucher: number;
};
type PartnerPart = { code: string; units: number; minutes: number };
type PartnerAdjustment = PartnerPart & { void?: boolean };
type PayoutInput = {
  tickets: (PartnerBooking & ({ parts: PartnerPart[] } | { adjustments: PartnerAdjustment[] }))[];
};
type EventListInput = { events: ReceiptInput[] };
type StatementEvent = ReceiptInput & { eventId: string; void?: boolean };
type StatementInput = { events: StatementEvent[] };
type PreviewInput = Omit<ReceiptInput, 'hours'> & { options: number[] };
type ReconcileInput = {
  lines: (PartnerBooking & {
    revision: StatementEvent['eventId'];
    cancelled?: number;
    minutes: number;
    void?: boolean;
  })[];
};

function proratedPrice(price: number, seats: number, cancelled: number) {
  if (cancelled === seats) return price;

  const numerator = BigInt(price) * BigInt(cancelled);
  const divisor = BigInt(seats);
  // Add half a cent before dividing, keeping the calculation exact.
  return Number((2n * numerator + divisor) / (2n * divisor));
}

function cancellationAmounts(gross: number, hours: number, { member, flex }: Pick<Booking, 'member' | 'flex'>) {
  const fullRefundHours = flex === true ? 24 : 48;
  let refund = 0;

  if (hours >= fullRefundHours) {
    refund = gross;
  } else if (flex === true) {
    // Subtracting a quarter rounded up leaves three quarters rounded down.
    refund = gross - Math.ceil(gross / 4);
  } else if (hours >= 12 || member) {
    refund = Math.floor(gross / 2);
  }

  return { refund, fee: gross - refund };
}

type RefundBudget = { kind: 'cash' | 'credit'; remaining: number };

function initialRefundBudget(creditUsed: number, creditOnly: boolean | undefined): RefundBudget {
  return creditOnly === true
    ? { kind: 'cash', remaining: 20 }
    : { kind: 'credit', remaining: creditUsed };
}

function splitRefund(refund: number, budget: RefundBudget) {
  const allocated = Math.min(refund, budget.remaining);
  const credit = budget.kind === 'credit' ? allocated : refund - allocated;
  return { credit, cash: refund - credit, remaining: budget.remaining - allocated };
}

function quote({ booking, hours, cancelled }: QuoteInput) {
  const { price, seats = 1 } = booking;
  return cancellationAmounts(proratedPrice(price, seats, cancelled ?? seats), hours, booking);
}

function receipt(input: ReceiptInput) {
  const { refund, fee } = quote(input);
  const budget = initialRefundBudget(input.creditUsed, input.booking.creditOnly);
  const { credit, cash } = splitRefund(refund, budget);
  return { id: input.booking.id, credit, cash, fee };
}

function installments({ booking, creditUsed, steps }: InstallmentsInput) {
  const { price, seats = 1, creditOnly } = booking;
  let cancelled = 0;
  let previousGross = 0;
  const budget = initialRefundBudget(creditUsed, creditOnly);
  const rows = [];

  for (const { key, qty, hours } of steps) {
    cancelled += qty;
    const cumulativeGross = proratedPrice(price, seats, cancelled);
    const gross = cumulativeGross - previousGross;
    previousGross = cumulativeGross;

    const { refund, fee } = cancellationAmounts(gross, hours, booking);
    const { cash, credit, remaining } = splitRefund(refund, budget);
    budget.remaining = remaining;
    rows.push({ key, gross, refund, fee, cash, credit });
  }

  return rows;
}

function latestBy<Item, Key>(items: Item[], keyOf: (item: Item) => Key) {
  const latest = new Map<Key, Item>();

  for (const item of items) {
    // Replacing a value keeps its key in the original insertion position.
    latest.set(keyOf(item), item);
  }

  return latest.values();
}

function settlement({ plans }: SettlementInput) {
  const rows = [];
  const totals = { gross: 0, refund: 0, fee: 0, cash: 0, credit: 0 };

  for (const plan of plans) {
    const { booking, creditUsed } = plan;
    const steps = 'changes' in plan
      ? [...latestBy(plan.changes, (change) => change.key)].filter((change) => change.void !== true)
      : plan.steps;
    for (const row of installments({ booking, creditUsed, steps })) {
      rows.push({ id: booking.id, ...row });
      totals.gross += row.gross;
      totals.refund += row.refund;
      totals.fee += row.fee;
      totals.cash += row.cash;
      totals.credit += row.credit;
    }
  }

  return { rows, totals };
}

function history(input: HistoryInput) {
  return settlement({ plans: [input] });
}

function decodePartnerBooking({ ref, paid, seats, kind, tender, voucher }: PartnerBooking) {
  return {
    booking: {
      id: ref,
      price: paid,
      seats,
      member: kind === 'member' || kind === 'flex-member',
      flex: kind === 'flex' || kind === 'flex-member',
      creditOnly: tender === 'credit-only',
    },
    creditUsed: voucher,
  };
}

function completedHours(minutes: number) {
  return Math.floor(minutes / 60);
}

function decodePartnerStep({ code, units, minutes, void: isVoid }: PartnerAdjustment) {
  return { key: code, qty: units, hours: completedHours(minutes), void: isVoid };
}

function payout({ tickets }: PayoutInput) {
  const plans = tickets.map((ticket) => {
    const bookingDetails = decodePartnerBooking(ticket);
    return 'adjustments' in ticket
      ? { ...bookingDetails, changes: ticket.adjustments.map(decodePartnerStep) }
      : { ...bookingDetails, steps: ticket.parts.map(decodePartnerStep) };
  });

  return settlement({ plans });
}

function latestEvents<Event extends ReceiptInput>(events: Event[]) {
  return latestBy(events, (event) => event.booking.id);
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
  const events = lines.map((line) => ({
    ...decodePartnerBooking(line),
    eventId: line.revision,
    hours: completedHours(line.minutes),
    cancelled: line.cancelled,
    void: line.void === true,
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
} else if (command === 'installments') {
  const input = JSON.parse(readFileSync(0, 'utf8')) as InstallmentsInput;
  process.stdout.write(JSON.stringify(installments(input)) + '\n');
} else if (command === 'history') {
  const input = JSON.parse(readFileSync(0, 'utf8')) as HistoryInput;
  process.stdout.write(JSON.stringify(history(input)) + '\n');
} else if (command === 'settlement') {
  const input = JSON.parse(readFileSync(0, 'utf8')) as SettlementInput;
  process.stdout.write(JSON.stringify(settlement(input)) + '\n');
} else if (command === 'payout') {
  const input = JSON.parse(readFileSync(0, 'utf8')) as PayoutInput;
  process.stdout.write(JSON.stringify(payout(input)) + '\n');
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
