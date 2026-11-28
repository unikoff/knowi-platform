import { canonicalJson, sha256, type AckOutcome } from './windows';
import type { WindowRequestObservation } from './windows-transport';

const CAPACITY = 32;
type PublicReceipt = {
  schema: 'corp598-commit-v2'; ordinal: number; observed_at: string; status: string; code: string;
  activity_date: string; slot_no: number; seq: number; revision: number; server_epoch: number;
  writer_generation: number; total_active_ms: number; client_final: boolean; commitment: string | null;
  commitment_status: 'pending' | 'ready' | 'error';
};

export function createWindowReceipt(win: Window & typeof globalThis) {
  if (new URLSearchParams(win.location.search).get('corp598_witness') !== '1') return undefined;
  const details = win.document.createElement('details');
  details.setAttribute('aria-label', 'Техническая квитанция активности');
  details.style.cssText = 'position:fixed;z-index:2147480000;right:12px;bottom:12px;max-width:min(440px,calc(100vw - 24px));max-height:50vh;overflow:auto;background:#fff;color:#171717;border:1px solid #777;border-radius:8px;padding:8px 12px;font:14px/1.5 system-ui;box-shadow:0 3px 12px #0003;overflow-wrap:anywhere';
  const summary = win.document.createElement('summary');
  summary.textContent = 'Техническая квитанция активности';
  summary.style.cursor = 'pointer';
  const content = win.document.createElement('pre');
  content.style.cssText = 'white-space:pre-wrap;overflow-wrap:anywhere;font:12px/1.5 monospace';
  content.setAttribute('aria-live', 'polite');
  details.append(summary, content);
  win.document.body.append(details);
  let active = true, lastOrdinal = 0, evicted = 0;
  const records: PublicReceipt[] = [];
  const requests: Partial<Record<WindowRequestObservation['kind'], Omit<WindowRequestObservation, 'kind'> &
    { ready?: boolean; ownership_server_time?: string }>> = {};
  const render = () => {
    content.textContent = JSON.stringify({
      schema: 'corp598-ui-log-v2', evicted, last_ordinal: lastOrdinal, records,
      ...(Object.keys(requests).length ? { requests } : {}),
    }, null, 2);
  };
  render();
  return {
    observeRequest(observation: WindowRequestObservation) {
      if (!active) return;
      const { kind, status, observed_at } = observation;
      requests[kind] = kind === 'ownership_probe' ? {
        status, observed_at,
        ...(typeof observation.ready === 'boolean' ? { ready: observation.ready } : {}),
        ...(observation.ownership_server_time ? { ownership_server_time: observation.ownership_server_time } : {}),
      } : { status, observed_at };
      render();
    },
    async show(outcome: AckOutcome, subject: string) {
      if (!active || outcome.kind !== 'accepted') return;
      const ack = outcome.ack;
      const confirmed = ack.confirmed;
      if (!confirmed) return;
      const total = confirmed.stats.reduce((sum, stat) => sum + stat.active_ms, 0);
      const record: PublicReceipt = {
        schema: 'corp598-commit-v2', ordinal: ++lastOrdinal, observed_at: new Date().toISOString(),
        status: ack.status, code: ack.code, activity_date: ack.activity_date, slot_no: ack.slot_no,
        seq: ack.seq, revision: confirmed.revision, server_epoch: ack.server_epoch,
        writer_generation: ack.writer_generation, total_active_ms: total, client_final: confirmed.client_final,
        commitment: null, commitment_status: 'pending',
      };
      records.push(record);
      if (records.length > CAPACITY) { records.shift(); evicted += 1; }
      render();
      try {
        const [subject_digest, writer_digest, stats_digest] = await Promise.all([
          sha256('CORP-598/607.V/' + subject.toLowerCase()),
          sha256('CORP-598/writer/' + ack.writer_id.toLowerCase()),
          sha256(canonicalJson(confirmed.stats)),
        ]);
        const commitment = {
          activity_date: ack.activity_date, client_final: confirmed.client_final, payload_hash: confirmed.payload_hash,
          revision: confirmed.revision, seq: ack.seq, server_epoch: ack.server_epoch, slot_no: ack.slot_no,
          stats_digest, subject_digest, total_active_ms: total, writer_digest, writer_generation: ack.writer_generation,
        };
        const digest = await sha256('CORP-598/receipt/v2/' + canonicalJson(commitment));
        if (active && records.includes(record)) { record.commitment = digest; record.commitment_status = 'ready'; render(); }
      } catch {
        if (active && records.includes(record)) { record.commitment_status = 'error'; render(); }
      }
    },
    close() {
      active = false;
      records.length = 0;
      delete requests.ownership_probe;
      delete requests.presence;
      content.textContent = '';
      details.remove();
    },
  };
}
