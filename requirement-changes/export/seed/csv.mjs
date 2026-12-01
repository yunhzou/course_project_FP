export function renderRows(rows) {
  return 'id,name\n' + rows.map(({id, name}) => id + ',' + name + '\n').join('');
}

export function parseRows(text) {
  return text.trimEnd().split('\n').slice(1).map(line => {
    const [id, name] = line.split(',');
    return {id, name};
  });
}
