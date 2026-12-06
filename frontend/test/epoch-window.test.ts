/**
 * parseEpochWindow — shared guard for the `?from=&to=` epoch-seconds window
 * (History page + Stats useRange). A2611-R05: Number.isInteger(1e30) is true
 * and String(1e30) is "1e+30", which the backend (`from: int`) rejects.
 */

import { describe, it, expect } from 'vitest';
import { parseEpochWindow } from '@/lib/epochWindow';

describe('parseEpochWindow', () => {
  it.each([
    ['valid ints', '1700000000', '1700604800', { from: 1700000000, to: 1700604800 }],
    ['zero lower bound', '0', '1', { from: 0, to: 1 }],
    ['negative ints', '-200', '-100', { from: -200, to: -100 }],
    ['negative to positive', '-5', '5', { from: -5, to: 5 }],
    ['surrounding whitespace', ' 10 ', ' 20 ', { from: 10, to: 20 }],
    ['at the backend bound', '-10000000000', '10000000000', { from: -1e10, to: 1e10 }],
  ])('accepts %s', (_n, from, to, expected) => {
    expect(parseEpochWindow(from, to)).toEqual(expected);
  });

  it.each([
    ['fraction', '1.5', '3'],
    ['fraction in to', '1', '3.5'],
    ['1e30', '1e30', '1e31'],
    ['1e+30', '1e+30', '1e+31'],
    ['hex', '0x10', '0x20'],
    ['empty from', '', '100'],
    ['whitespace from', '  ', '100'],
    ['empty to', '100', ''],
    ['non-numeric', 'abc', 'def'],
    ['inverted', '200', '100'],
    ['equal', '100', '100'],
    ['beyond the backend bound', '0', '10000000001'],
    ['beyond the backend bound (negative)', '-10000000001', '0'],
    ['beyond the Date range', '0', '8640000000001'],
    ['unsafe integer', '9007199254740993', '9007199254740994'],
    ['explicit plus sign', '+1', '2'],
  ])('rejects %s', (_n, from, to) => {
    expect(parseEpochWindow(from, to)).toBeNull();
  });

  it.each([
    [null, '100'],
    ['100', null],
    [undefined, undefined],
  ])('treats null/undefined as absent (%s, %s)', (from, to) => {
    expect(parseEpochWindow(from, to)).toBeNull();
  });
});
