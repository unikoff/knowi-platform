export type MeasurementWindow = {
  effective_from_time: string;
  effective_to_time: string;
  current_slot_partial: boolean;
  confirmed_as_of: string;
};

const timestamp = (value: unknown): value is string =>
  typeof value === "string" && /(?:Z|[+-]\d{2}:\d{2})$/i.test(value) && Number.isFinite(Date.parse(value));

/** Old responses omit the whole group. A partial or inconsistent group is invalid. */
export function readMeasurementWindow(value: Partial<Record<keyof MeasurementWindow, unknown>>): MeasurementWindow | null | undefined {
  const { effective_from_time, effective_to_time, current_slot_partial, confirmed_as_of } = value;
  if ([effective_from_time, effective_to_time, current_slot_partial, confirmed_as_of].every(item => item === undefined)) return undefined;
  if (!timestamp(effective_from_time) || !timestamp(effective_to_time)
    || typeof current_slot_partial !== "boolean" || !timestamp(confirmed_as_of)) return null;
  const from = Date.parse(effective_from_time);
  const to = Date.parse(effective_to_time);
  const confirmed = Date.parse(confirmed_as_of);
  if (from > to || (current_slot_partial && (from === to || to !== confirmed)) || (from < to && to > confirmed)) return null;
  return { effective_from_time, effective_to_time, current_slot_partial, confirmed_as_of };
}
