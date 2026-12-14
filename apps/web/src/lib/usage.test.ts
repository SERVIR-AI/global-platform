import { describe, expect, it } from 'vitest';

import { toStepFields } from '@/lib/trace/fields';
import { MISSING } from '@/lib/trace/labels';
import { parseEnvelope } from '@/lib/trace/parse';
import { summarizeEnvelope } from '@/lib/trace/selectors';
import { sumUsage } from '@/lib/usage';

describe('a model call that reports no token count', () => {
  it('is left out of the total and counted', () => {
    expect(sumUsage([{ in: 575, out: 137 }, null])).toEqual({
      input_tokens: 575,
      output_tokens: 137,
      total_tokens: 712,
      calls_without_count: 1,
    });
  });

  const step = (node: string, rest: object) => ({
    node,
    summary: 's',
    why: 'w',
    duration_ms: 1,
    ...rest,
  });
  const steps = [
    step('router', { llm_provider: 'gemini', tokens: { in: 10, out: 5, total: 15, cost: null } }),
    step('finalize', { kind: 'llm_phrase', llm_provider: 'gemini', tokens: null }),
    step('finalize', { kind: 'error_echo', llm_provider: null, tokens: null }),
  ];

  it.each([
    ['from the header', { in: 10, out: 5, total: 15, cost: null, calls_without_count: 1 }],
    ['from the steps, without a header', undefined],
  ])('marks the trace total incomplete, %s', (_, total_tokens) => {
    const envelope = parseEnvelope({ steps, total_tokens });
    const summary = summarizeEnvelope(envelope!);
    expect([summary.tokensTotal, summary.callsWithoutCount]).toEqual([15, 1]);
  });

  it('is not shown as a step where no model ran', () => {
    const [, uncounted, noModel] = parseEnvelope({ steps })!.steps;
    const reason = (s: typeof uncounted) => JSON.stringify(toStepFields(s, 'developer'));
    expect(reason(uncounted)).toContain(MISSING.noTokenCount);
    expect(reason(noModel)).not.toContain(MISSING.noTokenCount);
  });
});
