import test from 'node:test';
import assert from 'node:assert/strict';
import {execFileSync} from 'node:child_process';
const call = (args,input) => execFileSync(process.execPath,['cli.mjs',...args],{input,encoding:'utf8'});
const csv = 'id,name\n7,Ada\n';
const rows = [{id:'7',name:'Ada'}];
test('download a roster as CSV', () => assert.equal(call(['export','csv'],JSON.stringify(rows)),csv));
test('upload a CSV roster', () => assert.deepEqual(JSON.parse(call(['import','csv'],csv)),rows));
