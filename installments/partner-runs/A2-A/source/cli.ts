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
type Step = { key: string; qty: number; hours: number };
type StepChange = Step & { void?: boolean };
type InstallmentsInput = Pick<ReceiptInput, 'booking' | 'creditUsed'> & {
  steps: Step[];
};
type HistoryInput = Omit<InstallmentsInput, 'steps'> & {
  changes: StepChange[];
};
type EventListInput = { events: ReceiptInput[] };
type StatementEvent = ReceiptInput & { eventId: string; void?: boolean };
type StatementInput = { events: StatementEvent[] };
type PreviewInput = Omit<ReceiptInput, 'hours'> & { options: number[] };
type SettlementInput = { plans: (InstallmentsInput | HistoryInput)[] };
type PartnerBooking = {
  ref: QuoteInput['booking']['id'];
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
type ReconcileInput = {
  lines: (PartnerBooking & {
    revision: StatementEvent['eventId'];
    cancelled?: number;
    minutes: number;
    void?: boolean;
  })[];
};

const creditOnlyCashLimit = 20;

function proratedPrice(price: number, seats: number, cancelled: bigint) {
  const seatCount = BigInt(seats);
  const scaledPrice = BigInt(price) * cancelled;
  // Add half a cent before integer division to round exact halves up.
  return (2n * scaledPrice + seatCount) / (2n * seatCount);
}

function cancellationAmounts(
  eligiblePrice: number,
  { member, flex }: Pick<QuoteInput['booking'], 'member' | 'flex'>,
  hours: number,
) {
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

function quote({ booking, hours, cancelled = booking.seats ?? 1 }: QuoteInput) {
  const eligiblePrice = Number(proratedPrice(booking.price, booking.seats ?? 1, BigInt(cancelled)));
  return cancellationAmounts(eligiblePrice, booking, hours);
}

function splitRefund(
  refund: number,
  creditUsed: number,
  creditOnly?: boolean,
  remainingCash = creditOnlyCashLimit,
) {
  const credit = creditOnly === true
    ? refund - Math.min(refund, remainingCash)
    : Math.min(refund, creditUsed);
  return { credit, cash: refund - credit };
}

function receipt(input: ReceiptInput) {
  const { refund, fee } = quote(input);
  const { credit, cash } = splitRefund(refund, input.creditUsed, input.booking.creditOnly);
  return { id: input.booking.id, credit, cash, fee };
}

function installments({ booking, creditUsed, steps }: InstallmentsInput) {
  const { price, seats = 1, creditOnly } = booking;
  let cancelled = 0n;
  let previousEligible = 0n;
  let remainingCredit = creditUsed;
  let remainingCash = creditOnlyCashLimit;

  return steps.map(({ key, qty, hours }) => {
    cancelled += BigInt(qty);
    const eligible = proratedPrice(price, seats, cancelled);
    const gross = Number(eligible - previousEligible);
    previousEligible = eligible;

    const { refund, fee } = cancellationAmounts(gross, booking, hours);
    const { credit, cash } = splitRefund(refund, remainingCredit, creditOnly, remainingCash);
    if (creditOnly === true) {
      remainingCash -= cash;
    } else {
      remainingCredit -= credit;
    }

    return { key, gross, refund, fee, cash, credit };
  });
}

function correctedSteps(changes: StepChange[]) {
  const latest = new Map<string, StepChange>();

  for (const change of changes) {
    latest.set(change.key, change);
  }

  return Array.from(latest.values()).filter((change) => change.void !== true);
}

function settlement({ plans }: SettlementInput) {
  const rows = plans.flatMap((plan) => {
    const { booking, creditUsed } = plan;
    const steps = 'changes' in plan ? correctedSteps(plan.changes) : plan.steps;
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

function bookingFromPartner({ ref, paid, seats, kind, tender }: PartnerBooking): QuoteInput['booking'] {
  return {
    id: ref,
    price: paid,
    seats,
    member: kind === 'member' || kind === 'flex-member',
    flex: kind === 'flex' || kind === 'flex-member',
    creditOnly: tender === 'credit-only',
  };
}

function partnerLeadTimeHours(minutes: number) {
  return Math.ceil(minutes / 60);
}

function stepFromPartner({ code, units, minutes }: PartnerPart): Step {
  return { key: code, qty: units, hours: partnerLeadTimeHours(minutes) };
}

function payout({ tickets }: PayoutInput) {
  const plans = tickets.map((ticket) => {
    const booking = bookingFromPartner(ticket);
    const creditUsed = ticket.voucher;

    if ('adjustments' in ticket) {
      const changes = ticket.adjustments.map((part) => ({ ...stepFromPartner(part), void: part.void }));
      return { booking, creditUsed, changes };
    }

    return { booking, creditUsed, steps: ticket.parts.map(stepFromPartner) };
  });
  return settlement({ plans });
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

function preview({ booking, cancelled, creditUsed, options }: PreviewInput) {
  return options.map((hours) => {
    const { credit, cash } = receipt({ booking, cancelled, hours, creditUsed });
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
    booking: bookingFromPartner(line),
    eventId: line.revision,
    cancelled: line.cancelled,
    hours: partnerLeadTimeHours(line.minutes),
    creditUsed: line.voucher,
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
} else if (command === 'installments') {
  const input = JSON.parse(readFileSync(0, 'utf8')) as InstallmentsInput;
  process.stdout.write(JSON.stringify(installments(input)) + '\n');
} else if (command === 'settlement') {
  const input = JSON.parse(readFileSync(0, 'utf8')) as SettlementInput;
  process.stdout.write(JSON.stringify(settlement(input)) + '\n');
} else if (command === 'payout') {
  const input = JSON.parse(readFileSync(0, 'utf8')) as PayoutInput;
  process.stdout.write(JSON.stringify(payout(input)) + '\n');
} else if (command === 'history') {
  const input = JSON.parse(readFileSync(0, 'utf8')) as HistoryInput;
  process.stdout.write(JSON.stringify(settlement({ plans: [input] })) + '\n');
}
