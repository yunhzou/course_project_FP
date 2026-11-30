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

const [, , command, flag] = process.argv;

function run<Input, Result>(handle: (input: Input) => Result) {
  const input = JSON.parse(readFileSync(0, 'utf8'));
  if (flag === '--ticket') {
    const { ticket, payload } = input as { ticket: unknown; payload: Input };
    console.log(JSON.stringify({ ticket, result: handle(payload) }));
  } else {
    console.log(JSON.stringify(handle(input as Input)));
  }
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
