export const MAX_LOAN_EXTENSIONS = 3;

export function localDate(value = new Date()): string {
  const pad = (part: number) => String(part).padStart(2, "0");
  return `${value.getFullYear()}-${pad(value.getMonth() + 1)}-${pad(value.getDate())}`;
}

export function oneMonthAfter(value: string): string {
  const [year, month, day] = value.split("-").map(Number);
  const lastDay = new Date(year, month + 1, 0).getDate();
  return localDate(new Date(year, month, Math.min(day, lastDay)));
}

export function nextExtensionDate(due: string, today = localDate()): string {
  const next = new Date(`${due}T00:00:00`);
  next.setDate(next.getDate() + 1);
  const value = localDate(next);
  return value > today ? value : today;
}
