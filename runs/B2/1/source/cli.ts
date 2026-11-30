import { readFileSync } from "node:fs";

type QuoteInput = {
  booking: { id: string | number; price: number; member: boolean };
  hours: number;
};

type Quote = { refund: number; fee: number };

function quote({ booking: { price, member }, hours }: QuoteInput): Quote {
  const halfPrice = Math.floor(price / 2);
  const refund = hours >= 48 ? price : hours >= 12 || member ? halfPrice : 0;
  return { refund, fee: price - refund };
}

switch (process.argv[2]) {
  case "quote": {
    const input: QuoteInput = JSON.parse(readFileSync(0, "utf8"));
    process.stdout.write(JSON.stringify(quote(input)) + "\n");
    break;
  }
}
