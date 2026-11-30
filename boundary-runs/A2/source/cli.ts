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
type PreviewInput = Omit<ReceiptInput, 'hours'> & { options: number[] };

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

const [, , command, flag] = process.argv;

function run<Input>(handler: (input: Input) => unknown) {
  const input = JSON.parse(readFileSync(0, 'utf8'));
  let output: unknown;

  if (flag === '--ticket') {
    const { ticket, payload } = input as { ticket: unknown; payload: Input };
    output = { ticket, result: handler(payload) };
  } else {
    output = handler(input as Input);
  }

  process.stdout.write(JSON.stringify(output) + '\n');
}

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
}
