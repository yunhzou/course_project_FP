import {readFileSync} from 'node:fs';
const command = process.argv[2];
const {routes} = JSON.parse(readFileSync(0,'utf8'));

// A route is a list of [source, destination] string pairs.
function destinationKey(route) {
  return JSON.stringify([...new Set(route.map(pair => pair[1]))].sort());
}
const groups = new Map();
for (const route of routes) {
  const key = destinationKey(route);
  if (!groups.has(key)) groups.set(key, route);
}

if (command === 'route-count' || command === 'coverage-count') {
  console.log(JSON.stringify({count:groups.size}));
} else {
  console.error('Unsupported command');
  process.exitCode = 2;
}
