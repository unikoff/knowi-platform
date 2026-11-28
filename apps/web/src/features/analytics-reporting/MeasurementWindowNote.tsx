import { readMeasurementWindow, type MeasurementWindow } from "./measurement-window";

const moscowTime = new Intl.DateTimeFormat("ru-RU", {
  timeZone: "Europe/Moscow", dateStyle: "short", timeStyle: "short",
});
const moscowCutoff = new Intl.DateTimeFormat("ru-RU", {
  timeZone: "Europe/Moscow", dateStyle: "short", timeStyle: "medium",
});

export function MeasurementWindowNote({ report, className }: { report?: Partial<MeasurementWindow> | null; className?: string }) {
  const window = report && readMeasurementWindow(report);
  if (!window) return null;
  const { effective_from_time: from, effective_to_time: to, current_slot_partial: partial } = window;
  const end = new Date(to);
  if (Date.parse(from) === end.getTime()) {
    return <p className={className}>В выбранном периоде пока нет подтверждённых четвертей часа.</p>;
  }
  const endFormat = partial ? moscowCutoff : moscowTime;
  const millis = end.getUTCMilliseconds();
  const endLabel = endFormat.format(end) + (partial && millis ? `,${String(millis).padStart(3, "0")}` : "");
  return <p className={className}><span>
    Период измерений по 15-минутным интервалам с <time dateTime={from}>{moscowTime.format(new Date(from))}</time>
    {" до "}<time dateTime={to}>{endLabel}</time> МСК. Правая граница исключена.
    {partial && " Текущая четверть часа неполная. Для неё учтено время, подтверждённое к этому срезу."}
  </span></p>;
}
