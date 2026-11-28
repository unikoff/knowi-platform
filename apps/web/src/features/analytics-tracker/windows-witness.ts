import { canonicalJson, sha256, type AckOutcome } from './windows';

// Opt in per document URL only. Never inspect persisted state or emit source identifiers.
export async function emitWindowAckWitness(search: string, subject: string, outcome: AckOutcome,
  settled: boolean, log: (line: string) => void): Promise<void> {
  if (new URLSearchParams(search).get('corp598_witness') !== '1' || !settled || outcome.kind !== 'accepted') return;
  try {
    const observed_at = new Date().toISOString();
    const ack = outcome.ack;
    const confirmed = ack.confirmed;
    if (!confirmed) return;
    const [subject_digest, writer_digest, stats_digest] = await Promise.all([
      sha256('CORP-598/607.V/' + subject.toLowerCase()),
      sha256('CORP-598/writer/' + ack.writer_id.toLowerCase()),
      sha256(canonicalJson(confirmed.stats)),
    ]);
    log('CORP-598 ACK ' + JSON.stringify({
      schema: 'corp598-ack-v1', observed_at, status: ack.status, code: ack.code, activity_date: ack.activity_date, slot_no: ack.slot_no,
      revision: confirmed.revision, server_epoch: ack.server_epoch, seq: ack.seq,
      writer_generation: ack.writer_generation, writer_digest, subject_digest, stats_digest,
      payload_hash: confirmed.payload_hash, client_final: confirmed.client_final,
    }));
  } catch { /* Diagnostics must never affect delivery. */ }
}
