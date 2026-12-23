import type { ExportHistory } from "./api";

export function exportChartData(slots: ExportHistory["slots"]): [number[], (number | null)[]] {
  const times: number[] = [], values: (number | null)[] = [];
  let previousEnd: number | undefined;
  for (const slot of slots) {
    const from = Date.parse(slot.from) / 1000, to = Date.parse(slot.to) / 1000;
    if (previousEnd !== undefined && from > previousEnd) {
      times.push((previousEnd + from) / 2); values.push(null);
    }
    times.push(from, to - 0.001);
    values.push(slot.energy_kwh, slot.energy_kwh);
    previousEnd = to;
  }
  return [times, values];
}
