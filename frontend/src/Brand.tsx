/** Original single-colour envelope/dialog mark. No external assets or requests. */
export function BrandMark({size = 30}: {size?: number}) {
  return <svg width={size} height={size} viewBox="0 0 32 32" fill="none" stroke="currentColor" strokeWidth="2.3" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><path d="M5 5h22v18H13l-8 5V5Z"/><path d="m6 7 10 8L26 7"/></svg>;
}
export default function Brand() { return <span className="kuvert-brand"><BrandMark/><span>Куверт</span></span>; }
