import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {NameFilter} from '../web/src/name-filter.mjs';

// The page applies server/name_filter.json as server/names.py does: the same
// cases as tests/test_names.py.
const rules = JSON.parse(readFileSync(new URL('../server/name_filter.json', import.meta.url), 'utf8'));
const cases = JSON.parse(readFileSync(new URL('./name_filter_cases.json', import.meta.url), 'utf8'));
const filter = new NameFilter(rules);

test('offensive names and announcements are found, in Latin, Cyrillic and disguised spellings', () => {
  for (const text of cases.offensive) assert.equal(filter.offensive(text), true, text);
  for (const text of cases.clean) assert.equal(filter.offensive(text), false, text);
  for (let n = 1000; n < 10000; n++) assert.equal(filter.offensive(`Player${n}`), false, `Player${n}`);
});

test('nicknames are Latin letters and digits only, at most 15', () => {
  for (const name of cases.names.valid) assert.equal(filter.valid(name), true, name);
  for (const name of cases.names.invalid) assert.equal(filter.valid(name), false, name);
  for (const [typed, name] of cases.latin) assert.equal(filter.latin(typed), name, typed);
});

test('without rules a name is still held to letters and digits', () => {
  const none = new NameFilter(null);
  assert.equal(none.ready, false);
  assert.equal(none.valid('Player1234'), true);
  assert.equal(none.valid('Ёжик'), false);
  assert.equal(none.latin('Ёжик 12'), '12');
});
