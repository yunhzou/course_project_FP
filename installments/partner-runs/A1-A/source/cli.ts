import { readFileSync } from 'node:fs';

type QuoteInput = {
  booking: {
    id: string;
    price: number;
    member: boolean;
    flex?: boolean;
    creditOnly?: boolean;
    seats?: number;
  };
  cancelled?: number;
  hours: number;
};

type ReceiptInput = QuoteInput & { creditUsed: number };
type InstallmentStep = { key: string; qty: number; hours: number };
type InstallmentsInput = Pick<ReceiptInput, 'booking' | 'creditUsed'> & { steps: InstallmentStep[] };
type HistoryInput = Pick<ReceiptInput, 'booking' | 'creditUsed'> & {
  changes: (InstallmentStep & { void?: boolean })[];
};
type SettlementInput = { plans: (InstallmentsInput | HistoryInput)[] };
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
type PartnerPart = { code: string; units: number; minutes: number };
type PartnerTicket = PartnerBooking & (
  { parts: PartnerPart[] } | { adjustments: (PartnerPart & { void?: boolean })[] }
);
type PayoutInput = { tickets: PartnerTicket[] };

function proratedPrice(price: number, cancelled: number, seats: number) {
  if (cancelled === seats) {
    return price;
  }
  const numerator = BigInt(price) * BigInt(cancelled);
  const denominator = BigInt(seats);
  // Add half a cent before dividing, using integers to keep exact halves.
  return Number((2n * numerator + denominator) / (2n * denominator));
}

function cancellationAmounts(eligiblePrice: number, { member, flex }: QuoteInput['booking'], hours: number) {
  const fullRefundHours = flex === true ? 24 : 48;
  let refund = 0;
  if (hours >= fullRefundHours) {
    refund = eligiblePrice;
  } else if (flex === true) {
    // Rounding the one-quarter fee up rounds the three-quarter refund down.
    refund = eligiblePrice - Math.ceil(eligiblePrice / 4);
  } else if (hours >= 12 || member) {
    refund = Math.floor(eligiblePrice / 2);
  }

  return { refund, fee: eligiblePrice - refund };
}

function quote({ booking, cancelled, hours }: QuoteInput) {
  const { price, seats = 1 } = booking;
  const eligiblePrice = proratedPrice(price, cancelled ?? seats, seats);
  return cancellationAmounts(eligiblePrice, booking, hours);
}

const CREDIT_ONLY_CASH_ALLOWANCE = 20;

function splitRefund(
  refund: number,
  creditUsed: number,
  creditOnly?: boolean,
  cashAllowance = CREDIT_ONLY_CASH_ALLOWANCE,
) {
  const credit = creditOnly === true ? Math.max(0, refund - cashAllowance) : Math.min(refund, creditUsed);
  return { credit, cash: refund - credit };
}

function receipt(input: ReceiptInput) {
  const { refund, fee } = quote(input);
  const { credit, cash } = splitRefund(refund, input.creditUsed, input.booking.creditOnly);
  return { id: input.booking.id, credit, cash, fee };
}

function installments({ booking, creditUsed, steps }: InstallmentsInput) {
  const { price, seats = 1, creditOnly } = booking;
  let cancelled = 0;
  let previousEligiblePrice = 0;
  let remainingCredit = creditUsed;
  let remainingCashAllowance = CREDIT_ONLY_CASH_ALLOWANCE;

  return steps.map(({ key, qty, hours }) => {
    cancelled += qty;
    const eligiblePrice = proratedPrice(price, cancelled, seats);
    const gross = eligiblePrice - previousEligiblePrice;
    previousEligiblePrice = eligiblePrice;

    const { refund, fee } = cancellationAmounts(gross, booking, hours);
    const { cash, credit } = splitRefund(refund, remainingCredit, creditOnly, remainingCashAllowance);
    if (creditOnly === true) {
      remainingCashAllowance -= cash;
    } else {
      remainingCredit -= credit;
    }
    return { key, gross, refund, fee, cash, credit };
  });
}

function latestByKey<T>(entries: T[], keyOf: (entry: T) => string) {
  const latest = new Map<string, T>();
  for (const entry of entries) {
    latest.set(keyOf(entry), entry);
  }
  return latest.values();
}

function activeChanges<T extends { void?: boolean }>(changes: T[], keyOf: (change: T) => string) {
  return Array.from(latestByKey(changes, keyOf)).filter((change) => change.void !== true);
}

function settlement({ plans }: SettlementInput) {
  const rows = plans.flatMap((plan) => {
    const { booking, creditUsed } = plan;
    const steps = 'changes' in plan ? activeChanges(plan.changes, (change) => change.key) : plan.steps;
    return installments({ booking, creditUsed, steps }).map((row) => ({ id: booking.id, ...row }));
  });
  const totals = { gross: 0, refund: 0, fee: 0, cash: 0, credit: 0 };
  for (const { gross, refund, fee, cash, credit } of rows) {
    totals.gross += gross;
    totals.refund += refund;
    totals.fee += fee;
    totals.cash += cash;
    totals.credit += credit;
  }
  return { rows, totals };
}

function partnerBooking({ ref, paid, seats, kind, tender }: PartnerBooking): QuoteInput['booking'] {
  return {
    id: ref,
    price: paid,
    seats,
    member: kind === 'member' || kind === 'flex-member',
    flex: kind === 'flex' || kind === 'flex-member',
    creditOnly: tender === 'credit-only',
  };
}

function partnerLeadHours(minutes: number) {
  return Math.ceil(minutes / 60);
}

function payout({ tickets }: PayoutInput) {
  const plans = tickets.map((ticket) => {
    const parts = 'adjustments' in ticket
      ? activeChanges(ticket.adjustments, (adjustment) => adjustment.code)
      : ticket.parts;
    const steps = parts.map(({ code, units, minutes }) => ({
      key: code,
      qty: units,
      hours: partnerLeadHours(minutes),
    }));
    return { booking: partnerBooking(ticket), creditUsed: ticket.voucher, steps };
  });
  return settlement({ plans });
}

function preview({ booking, cancelled, creditUsed, options }: PreviewInput) {
  return options.map((hours) => {
    const { credit, cash } = receipt({ booking, cancelled, creditUsed, hours });
    return { hours, refund: credit + cash, credit, cash };
  });
}

function latestEvents<T extends ReceiptInput>(events: T[]) {
  return latestByKey(events, (event) => event.booking.id);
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

function reconcile({ lines }: ReconcileInput) {
  const events = lines.map((line) => ({
    booking: partnerBooking(line),
    eventId: line.revision,
    hours: partnerLeadHours(line.minutes),
    cancelled: line.cancelled,
    creditUsed: line.voucher,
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
} else if (command === 'installments') {
  const input = JSON.parse(readFileSync(0, 'utf8')) as InstallmentsInput;
  console.log(JSON.stringify(installments(input)));
} else if (command === 'settlement') {
  const input = JSON.parse(readFileSync(0, 'utf8')) as SettlementInput;
  console.log(JSON.stringify(settlement(input)));
} else if (command === 'payout') {
  const input = JSON.parse(readFileSync(0, 'utf8')) as PayoutInput;
  console.log(JSON.stringify(payout(input)));
} else if (command === 'history') {
  const input = JSON.parse(readFileSync(0, 'utf8')) as HistoryInput;
  console.log(JSON.stringify(settlement({ plans: [input] })));
}
