import {useEffect, useState} from 'react';

export type Theme = 'light' | 'dark';
export const themeKey = 'kuvert-appearance';
const eventName = 'kuvert-appearance-changed';
const valid = (value: string | null): Theme => value === 'dark' ? 'dark' : 'light';
export function applyTheme(theme: Theme) {
  document.documentElement.dataset.theme = theme;
  document.documentElement.style.colorScheme = theme;
}
export function initializeAppearance() {
  try { applyTheme(valid(localStorage.getItem(themeKey))); } catch { applyTheme('light'); }
  window.addEventListener('storage', event => {
    if (event.key === themeKey || event.key === null) {
      applyTheme(valid(event.newValue));
      window.dispatchEvent(new Event(eventName));
    }
  });
}
export function useTheme() {
  const [theme, setTheme] = useState<Theme>(() => valid(typeof document === 'undefined' ? null : document.documentElement.dataset.theme || null));
  useEffect(() => {
    const update = () => setTheme(valid(typeof document === 'undefined' ? null : document.documentElement.dataset.theme || null));
    window.addEventListener(eventName, update);
    return () => window.removeEventListener(eventName, update);
  }, []);
  function choose(value: Theme) {
    applyTheme(value);
    try { localStorage.setItem(themeKey, value); } catch { /* appearance works without storage */ }
    window.dispatchEvent(new Event(eventName));
  }
  return {theme, choose};
}
export function ThemeButton() {
  const {theme, choose} = useTheme();
  return <button className="icon-button theme-toggle" aria-label={theme === 'light' ? 'Включить тёмную тему' : 'Включить светлую тему'} title={theme === 'light' ? 'Тёмная тема' : 'Светлая тема'} onClick={() => choose(theme === 'light' ? 'dark' : 'light')}>
    <svg viewBox="0 0 24 24" width="21" height="21" fill="none" stroke="currentColor" strokeWidth="1.7" aria-hidden="true">{theme === 'light' ? <path d="M20 14A8 8 0 0 1 10 4 8 8 0 1 0 20 14Z"/> : <><circle cx="12" cy="12" r="4"/><path d="M12 2v3m0 14v3M2 12h3m14 0h3M5 5l2 2m10 10 2 2M5 19l2-2M17 7l2-2"/></>}</svg>
  </button>;
}
export function AppearanceSettings() {
  const {theme, choose} = useTheme();
  return <section className="appearance-settings"><h3>Внешний вид</h3><p>Тема применяется к этому браузеру или приложению. Письма и данные профиля в этой настройке не сохраняются.</p><fieldset><legend>Тема интерфейса</legend>{(['light','dark'] as const).map(value => <label className={`theme-option ${value}`} key={value}><input type="radio" name="kuvert-theme" checked={theme === value} onChange={() => choose(value)}/><span className="theme-swatch" aria-hidden="true"/><span>{value === 'light' ? 'Светлая' : 'Тёмная'}</span></label>)}</fieldset></section>;
}
