import type { Section } from './types';
export function readSection(account: string, storage?: Storage): Section {
  try { const value = (storage || localStorage).getItem(`email-messenger-section:${account}`); return value === 'dialogs' ? 'dialogs' : 'inbox'; }
  catch { return 'inbox'; }
}
export function writeSection(account: string, section: Section, storage?: Storage): void {
  try { (storage || localStorage).setItem(`email-messenger-section:${account}`,section); } catch { /* preference is optional, no mail content */ }
}
