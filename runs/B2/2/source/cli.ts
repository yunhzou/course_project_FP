import { readFileSync } from "node:fs";

type QuoteInput = {
  booking: { id: string | number; price: number; member: boolean };
  hours: number;
};

type Quote = { refund: number; fee: number };

type ReceiptInput = QuoteInput & { creditUsed: number };

function quote({ booking: { price, member }, hours }: QuoteInput): Quote {
  const halfPrice = Math.floor(price / 2);
  const refund = hours >= 48 ? price : hours >= 12 || member ? halfPrice : 0;
  return { refund, fee: price - refund };
}

function receipt(input: ReceiptInput) {
  const { refund, fee } = quote(input);
  const credit = Math.min(refund, input.creditUsed);
  return { id: input.booking.id, credit, cash: refund - credit, fee };
}

const command = process.argv[2];
if (command === "quote" || command === "receipt") {
  const input = JSON.parse(readFileSync(0, "utf8"));
  const output = command === "quote" ? quote(input) : receipt(input);
  process.stdout.write(JSON.stringify(output) + "\n");
}
