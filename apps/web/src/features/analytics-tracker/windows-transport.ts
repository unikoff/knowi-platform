import type { Clock } from './tracker';
import { ServerClock } from './transport';
import { REQUEST_TIMEOUT, type Writer } from './windows';

type Sample = ReturnType<Clock['now']>;
type ResponseObservation = { status: number; observed_at: string };
export type WindowRequestObservation =
  | (ResponseObservation & { kind: 'ownership_probe'; ready?: boolean; ownership_server_time?: string })
  | (ResponseObservation & { kind: 'presence' });
type RequestObserver = (observation: WindowRequestObservation) => void;
type RequestOptions = {
  rememberUnsupported?: boolean; requireNoContent?: boolean;
  onResponse?: (response: ResponseObservation) => void;
};
export type WriterOwnership = { valid_from: string; valid_until: string; server_epoch: number; current: boolean };
const awareTime = (value: unknown) => typeof value === 'string' &&
  /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$/.test(value) ? Date.parse(value) : NaN;
const media = { Accept: 'application/json', 'Content-Type': 'application/json' };
// This module is recreated when the document reloads. No grant or account identity is retained here.
const unsupportedEndpoints = new Map<string, WindowHttpError>();

function emitObservation(observe: RequestObserver | undefined, observation: WindowRequestObservation) {
  try { observe?.(observation); } catch { /* Optional diagnostics. */ }
}

export class WindowHttpError extends Error {
  constructor(readonly status: number, readonly code: string | undefined, readonly retryAfter: number,
    readonly allow: string | null = null) {
    super('window HTTP ' + status);
  }

  get unsupported() {
    const postAllowed = this.allow?.split(',').some(method => method.trim().toUpperCase() === 'POST');
    return this.status === 404 || (this.status === 405 && !postAllowed) || this.code === 'unsupported_version';
  }
}

export class WindowAccountChanged extends Error {}

export class WindowTransport {
  private readonly clock: ServerClock;
  private readonly ownershipClock: ServerClock;
  private hasOwnershipClock = false;
  private grant?: { token: string; refreshAt: number };

  constructor(
    private readonly source: Clock,
    private readonly expectedSubject: string,
    private readonly fetcher: typeof fetch = fetch,
    private readonly baseUrl = '',
  ) {
    this.clock = new ServerClock(source);
    this.ownershipClock = new ServerClock(source, true);
  }

  get unsupportedCapability(): boolean { return unsupportedEndpoints.has(this.baseUrl); }

  project(sample: Sample) {
    return (this.hasOwnershipClock ? this.ownershipClock : this.clock).projectSample(sample);
  }

  hasGrant() { return Boolean(this.grant && this.clock.isValid()); }

  needsGrant() {
    return !this.grant || this.source.now().mono >= this.grant.refreshAt || !this.clock.isValid();
  }

  clearGrant() { this.grant = undefined; }

  async authorize(writer: Writer, signal: AbortSignal) {
    await this.authorizeWithOwnership(writer, signal);
  }

  async authorizeOwnership(writer: Writer, mode: 'claim' | 'renew', signal: AbortSignal): Promise<{ writer: Writer; ownership: WriterOwnership }> {
    const result = await this.authorizeWithOwnership(writer, signal, mode);
    if (!result?.ownership) throw new Error('ownership capability unavailable');
    return { writer: result.writer, ownership: result.ownership };
  }

  async probeOwnership(writer: Writer, signal: AbortSignal, observe?: RequestObserver): Promise<boolean> {
    const probe: { response?: ResponseObservation; ready?: boolean; ownership_server_time?: string } = {};
    try {
      const result = await this.authorizeWithOwnership(writer, signal, 'probe',
        observe ? response => { probe.response = response; } : undefined);
      if (typeof result?.ready !== 'boolean') throw new Error('ownership capability unavailable');
      probe.ready = result.ready;
      probe.ownership_server_time = result.ownershipServerTime;
      return result.ready;
    } finally {
      if (probe.response) emitObservation(observe, {
        kind: 'ownership_probe', ...probe.response,
        ...(probe.ready === undefined ? {} : { ready: probe.ready }),
        ...(probe.ownership_server_time ? { ownership_server_time: probe.ownership_server_time } : {}),
      });
    }
  }

  private async authorizeWithOwnership(writer: Writer, signal: AbortSignal, mode?: 'claim' | 'renew' | 'probe',
    onResponse?: RequestOptions['onResponse']):
    Promise<{ writer: Writer; ownership?: WriterOwnership; ready?: boolean; ownershipServerTime?: string } | undefined> {
    const sent = this.source.now();
    const value = await this.request('/api/analytics/windows/grant',
      JSON.stringify({ protocol_version: 1, ...writer, ...(mode ? { ownership: mode } : {}) }), signal,
      undefined, undefined, { onResponse });
    const received = this.source.now();
    signal.throwIfAborted();
    if (!value || typeof value !== 'object') throw new Error('invalid window grant');
    const grant = value as Record<string, unknown>;
    if (typeof grant.subject_ref !== 'string' || grant.subject_ref.toLowerCase() !== this.expectedSubject) {
      throw new WindowAccountChanged();
    }
    const serverTime = awareTime(grant.server_time), expires = awareTime(grant.expires_at);
    const maxAge = expires - serverTime;
    const generation = grant.writer_generation;
    if (grant.protocol_version !== 1 || grant.writer_id !== writer.writer_id ||
      !Number.isSafeInteger(generation) || (generation as number) <= 0 ||
      ((!mode || mode === 'renew' || mode === 'probe') && generation !== writer.writer_generation) ||
      typeof grant.grant !== 'string' || !grant.grant || grant.grant.length > 16 * 1024 ||
      !Number.isFinite(maxAge) || maxAge > 300_000 || maxAge <= 1000 + received.mono - sent.mono)
      throw new Error('untrusted window grant');
    let ownership: WriterOwnership | undefined;
    if (mode === 'probe' && typeof grant.ownership_ready !== 'boolean') throw new Error('ownership capability unavailable');
    let ownershipTime = NaN;
    if (mode && (mode !== 'probe' || grant.ownership_ready === true)) {
      const stamp = grant.ownership_server_time;
      ownershipTime = awareTime(stamp);
      if (typeof stamp !== 'string' || !/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$/.test(stamp) ||
        !Number.isFinite(ownershipTime) || new Date(ownershipTime).toISOString() !== stamp)
        throw new Error('untrusted ownership clock');
    }
    if (mode === 'claim' || mode === 'renew') {
      const raw = grant.ownership as Partial<WriterOwnership> | undefined;
      const from = awareTime(raw?.valid_from), until = awareTime(raw?.valid_until);
      if (!raw || typeof raw.valid_from !== 'string' || typeof raw.valid_until !== 'string' ||
        !/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$/.test(raw.valid_from) ||
        !/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$/.test(raw.valid_until) ||
        !Number.isFinite(from) || !Number.isFinite(until) ||
        new Date(from).toISOString() !== raw.valid_from || new Date(until).toISOString() !== raw.valid_until ||
        until <= from ||
        until - from > 7 * 24 * 60 * 60 * 1000 || typeof raw.current !== 'boolean' ||
        (mode === 'claim' && !raw.current) || (raw.current && until <= ownershipTime) || !Number.isSafeInteger(raw.server_epoch) || (raw.server_epoch as number) <= 0)
        throw new Error('untrusted ownership grant');
      ownership = raw as WriterOwnership;
    }
    if (!this.clock.sync(serverTime, sent, received, expires)) throw new Error('untrusted window grant');
    if (Number.isFinite(ownershipTime)) {
      const rtt = received.mono - sent.mono;
      if (!this.ownershipClock.sync(ownershipTime, sent, received, ownershipTime + maxAge - rtt))
        throw new Error('untrusted ownership clock');
      this.hasOwnershipClock = true;
    }
    this.grant = {
      token: grant.grant,
      refreshAt: received.mono + Math.max(1000, maxAge - 15_000 - (received.mono - sent.mono)),
    };
    return mode ? { writer: { writer_id: writer.writer_id, writer_generation: generation as number },
      ...(ownership ? { ownership } : {}), ...(mode === 'probe' ? {
        ready: grant.ownership_ready as boolean,
        ownershipServerTime: Number.isFinite(ownershipTime) ? new Date(ownershipTime).toISOString() : undefined,
      } : {}) } : undefined;
  }

  send(body: string, signal: AbortSignal, keepalive: boolean) {
    const grant = this.grant;
    if (!grant || !this.clock.isValid()) throw new Error('window grant unavailable');
    return this.request('/api/analytics/windows/batch', body, signal, grant.token, keepalive);
  }

  sendPresence(body: string, signal: AbortSignal, keepalive: boolean, observe?: RequestObserver) {
    const grant = this.grant;
    if (!grant || !this.clock.isValid()) throw new Error('window grant unavailable');
    return this.request('/api/analytics/windows/presence', body, signal, grant.token, keepalive, {
      rememberUnsupported: false, requireNoContent: true,
      onResponse: observe ? response => emitObservation(observe, { kind: 'presence', ...response }) : undefined,
    });
  }

  private async request(path: string, body: string, lifecycle: AbortSignal, token?: string, keepalive?: boolean,
    { rememberUnsupported = true, requireNoContent = false, onResponse }: RequestOptions = {}) {
    lifecycle.throwIfAborted();
    const unsupported = unsupportedEndpoints.get(this.baseUrl);
    if (unsupported) throw unsupported;
    const abort = new AbortController();
    const cancel = () => abort.abort();
    const fetcher = this.fetcher;
    const timer = setTimeout(cancel, REQUEST_TIMEOUT);
    lifecycle.addEventListener('abort', cancel, { once: true });
    const aborted = new Promise<never>((_resolve, reject) => {
      abort.signal.addEventListener('abort', () => reject(new Error('window request aborted')), { once: true });
    });
    try {
      const response = await Promise.race([fetcher(this.baseUrl + path, {
        method: 'POST', credentials: 'include', cache: 'no-store', signal: abort.signal, keepalive,
        headers: token ? { ...media, Authorization: 'Bearer ' + token } : media, body,
      }), aborted]);
      if (onResponse && response.status >= 100 && response.status <= 599)
        onResponse({ status: response.status, observed_at: new Date().toISOString() });
      const parsed: unknown = await Promise.race([response.json().catch(() => null), aborted]);
      if (!response.ok) {
        const code = parsed && typeof parsed === 'object' && 'code' in parsed && typeof parsed.code === 'string' ? parsed.code : undefined;
        const error = new WindowHttpError(response.status, code, this.retryAfter(response), response.headers.get('Allow'));
        if (error.unsupported && rememberUnsupported) unsupportedEndpoints.set(this.baseUrl, error);
        throw error;
      }
      if (requireNoContent && response.status !== 204) throw new WindowHttpError(response.status, undefined, 0);
      return parsed;
    } finally {
      clearTimeout(timer);
      lifecycle.removeEventListener('abort', cancel);
    }
  }

  private retryAfter(response: Response) {
    const value = response.headers.get('Retry-After')?.trim();
    if (!value) return 0;
    if (/^\d+$/.test(value)) return Math.min(Number(value) * 1000, Number.MAX_SAFE_INTEGER);
    const date = Date.parse(value);
    if (!Number.isFinite(date)) return 0;
    const server = Date.parse(response.headers.get('Date') ?? '');
    const now = Number.isFinite(server) ? server : this.project(this.source.now());
    return now === null ? Number.MAX_SAFE_INTEGER : Math.max(0, date - now);
  }
}
