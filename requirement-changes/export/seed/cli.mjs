import { readFileSync } from 'node:fs';
import { parseRows, renderRows } from './csv.mjs';

const [command, format] = process.argv.slice(2);
const input = readFileSync(0, 'utf8');
if (command === 'export' && format === 'csv') {
  process.stdout.write(renderRows(JSON.parse(input)));
} else if (command === 'import' && format === 'csv') {
  console.log(JSON.stringify(parseRows(input)));
} else {
  console.error('Unsupported command or format');
  process.exitCode = 2;
}
