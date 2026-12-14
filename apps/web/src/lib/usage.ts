import type { Usage } from '@/types/chat';

/** One model call's tokens, as the brief endpoint sends them. Null when the call reported no count. */
export type CallTokens = { in: number; out: number } | null;

/** The calls' token totals, and how many calls the totals leave out because they reported no count. */
export const sumUsage = (calls: CallTokens[]): Usage => {
  const counted = calls.filter((call) => call !== null);
  const input = counted.reduce((sum, call) => sum + call.in, 0);
  const output = counted.reduce((sum, call) => sum + call.out, 0);
  return {
    input_tokens: input,
    output_tokens: output,
    total_tokens: input + output,
    calls_without_count: calls.length - counted.length,
  };
};
