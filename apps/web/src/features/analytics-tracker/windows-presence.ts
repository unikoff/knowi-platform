import {
  MAX_ATTEMPTS, MAX_KEYS, OUTBOX_AGE, REQUEST_TIMEOUT, backoff, windowAt, windowEnd,
  type Position, type WindowContext, type WindowKey,
} from './windows';

type Observation = WindowKey & Omit<Position, 'tool_id'> & {
  protocol_version: 1;
  tool_id: Position['tool_id'] | null;
  catalog_version: string | null;
};
type PresenceLoss = 'expired' | 'overflow' | 'retry_exhausted' | 'rejected';
type Pending = {
  observation: Observation;
  body: string;
  attempt: number;
  nextAt: number;
  refreshed?: true;
  rejected?: true;
};
export type PresenceQueue = {
  entries: Record<string, Pending>;
  confirmed: Record<string, number>;
  flight?: { key: string; deadline: number };
  losses: PresenceLoss[];
};
type Partition = { presence?: PresenceQueue };
export type PresenceClaim = { key: string; body: string; attempt: number };
export type PresenceResult = { kind: 'confirmed' | 'terminal' | 'unauthorized' | 'retry'; retryAfter?: number };

const presenceKey = (item: Observation) => JSON.stringify([item.activity_date, item.slot_no, item.course_id, item.lesson_id]);

function loss(queue: PresenceQueue, reason: PresenceLoss) {
  if (!queue.losses.includes(reason)) queue.losses.push(reason);
}

function prune(queue: PresenceQueue, now: number) {
  for (const [key, until] of Object.entries(queue.confirmed)) {
    if (now > until) delete queue.confirmed[key];
  }
  for (const [key, item] of Object.entries(queue.entries)) {
    if (now <= windowEnd(item.observation) + OUTBOX_AGE) continue;
    if (!item.rejected) loss(queue, 'expired');
    delete queue.entries[key];
  }
  if (queue.flight && !queue.entries[queue.flight.key]) delete queue.flight;
}

function observe(state: Partition, position: Omit<Observation, keyof WindowKey | 'protocol_version'>, now: number) {
  if (!Number.isFinite(now)) return;
  const queue = state.presence ??= { entries: {}, confirmed: {}, losses: [] };
  prune(queue, now);
  const item: Observation = { protocol_version: 1, ...windowAt(now), ...position };
  const coordinate = presenceKey(item);
  const key = JSON.stringify([coordinate, item.tool_id, item.catalog_version]);
  if (queue.confirmed[coordinate] || queue.entries[key]) return;
  const entries = Object.keys(queue.entries);
  if (entries.length >= MAX_KEYS) {
    const replaceable = entries.find(entry => queue.entries[entry].rejected);
    if (!replaceable) { loss(queue, 'overflow'); return; }
    delete queue.entries[replaceable];
  }
  queue.entries[key] = { observation: item, body: JSON.stringify(item), attempt: 0, nextAt: now };
}

/** An authorized visible context can be observed before any window lease or time attribution. */
export function observeContext(state: Partition, context: WindowContext, now: number) {
  observe(state, { ...context.position, catalog_version: context.catalogVersion ?? null }, now);
}

/** Caller observed a visible workspace for a real, published course. */
export function observeCourse(state: Partition, courseId: string, catalogVersion: string, now: number) {
  if (!courseId || courseId === 'platform-tools' || !catalogVersion) return;
  observe(state, { course_id: courseId, lesson_id: null, tool_id: null, catalog_version: catalogVersion }, now);
}

/** Claim one immutable request in the same durable, lifecycle-bound partition as activity windows. */
export function claimPresence(state: Partition, now: number): PresenceClaim | undefined {
  const queue = state.presence;
  if (!queue) return;
  prune(queue, now);
  if (queue.flight && now < queue.flight.deadline) return;
  delete queue.flight;
  for (const [key, item] of Object.entries(queue.entries)) {
    if (item.rejected || item.nextAt > now) continue;
    if (item.attempt >= MAX_ATTEMPTS) {
      item.rejected = true;
      loss(queue, 'retry_exhausted');
      continue;
    }
    item.attempt += 1;
    queue.flight = { key, deadline: now + REQUEST_TIMEOUT };
    return { key, body: item.body, attempt: item.attempt };
  }
}

export function settlePresence(
  state: Partition, claim: PresenceClaim, result: PresenceResult, now: number, random: number,
): 'refresh' | undefined {
  const queue = state.presence;
  const item = queue?.entries[claim.key];
  if (!queue || queue.flight?.key !== claim.key || !item || item.body !== claim.body || item.attempt !== claim.attempt) return;
  delete queue.flight;
  if (result.kind === 'confirmed') {
    const coordinate = presenceKey(item.observation);
    queue.confirmed[coordinate] = windowEnd(item.observation) + OUTBOX_AGE;
    for (const [key, pending] of Object.entries(queue.entries)) {
      if (presenceKey(pending.observation) === coordinate) delete queue.entries[key];
    }
    const confirmed = Object.keys(queue.confirmed);
    if (confirmed.length > MAX_KEYS) delete queue.confirmed[confirmed[0]];
    return;
  }
  if (result.kind === 'terminal' || (result.kind === 'unauthorized' && item.refreshed)) {
    item.rejected = true;
    loss(queue, 'rejected');
    return;
  }
  if (item.attempt >= MAX_ATTEMPTS) {
    item.rejected = true;
    loss(queue, 'retry_exhausted');
    return;
  }
  if (result.kind === 'unauthorized') {
    item.refreshed = true;
    item.nextAt = now;
    return 'refresh';
  }
  item.nextAt = now + backoff(item.attempt, random, result.retryAfter ?? 0);
}
