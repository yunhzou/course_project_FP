import {readFileSync} from 'node:fs';
import {renderRows} from '../csv.mjs';

const rows = JSON.parse(readFileSync(0, 'utf8'));
process.stdout.write(renderRows(rows));
