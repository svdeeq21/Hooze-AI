import { cx } from "../lib/util";

// The supplied Hooze logo, cropped losslessly (ui/public/brand). Width/height are always set from the file's own proportions so the
// mark is never stretched. It is white + bronze on transparent, so it always sits on the dark brand plate (light theme included).
const MARK = { src: "/brand/hooze-mark.png", w: 115, h: 204 };
const LOGO = { src: "/brand/hooze-logo.png", w: 284, h: 286 };
const WORD = { src: "/brand/hooze-wordmark.png", w: 280, h: 70 };

/** The monogram on a rounded dark plate: sidebar, mobile header, app icon. `size` is the plate's edge in px. */
export function BrandMark({ size = 36, className }: { size?: number; className?: string }) {
  const h = Math.round(size * 0.72);
  return (
    <span className={cx("brand-plate inline-grid shrink-0 place-items-center rounded-[22%] ring-1 ring-white/10", className)} style={{ width: size, height: size }}>
      <img src={MARK.src} alt="" aria-hidden="true" width={Math.round((MARK.w * h) / MARK.h)} height={h} draggable={false} />
    </span>
  );
}

/** Mark + wordmark (login, loading screen). Must be placed on a dark surface. */
export function BrandLogo({ height = 120, className }: { height?: number; className?: string }) {
  return <img src={LOGO.src} alt="Hooze" width={Math.round((LOGO.w * height) / LOGO.h)} height={height} className={className} draggable={false} />;
}

/** The HOOZE wordmark alone. Must be placed on a dark surface. */
export function BrandWordmark({ height = 18, className }: { height?: number; className?: string }) {
  return <img src={WORD.src} alt="Hooze" width={Math.round((WORD.w * height) / WORD.h)} height={height} className={className} draggable={false} />;
}

/** Sidebar / header lockup: mark plate + "HOOZE AI" set in the display face (reads on light and dark). */
export function BrandLockup({ sub, compact }: { sub?: string; compact?: boolean }) {
  return (
    <span className="flex items-center gap-3">
      <BrandMark size={compact ? 32 : 38} />
      <span className="leading-tight">
        <span className="block font-display text-[15px] font-bold tracking-[0.18em]">HOOZE <span className="text-amber">AI</span></span>
        {sub && <span className="block max-w-[150px] truncate text-[11px] text-muted">{sub}</span>}
      </span>
    </span>
  );
}

/**
 * Full-screen loading state. Shown ONLY while real work is pending (session check, first data load): no artificial delay.
 * Always dark (the logo needs it). Motion is a soft sheen bar, switched off for people who ask for reduced motion.
 */
export function LoadingScreen({ message = "Preparing your workspace…" }: { message?: string }) {
  return (
    <div role="status" aria-live="polite" className="brand-plate fixed inset-0 z-[100] grid place-items-center px-6 text-[#ece8e1]">
      <div className="flex flex-col items-center text-center">
        <BrandLogo height={132} className="brand-rise" />
        <div className="brand-rise mt-6 font-display text-2xl font-bold tracking-[0.32em]" style={{ animationDelay: "80ms" }}>HOOZE <span className="text-[#c9a066]">AI</span></div>
        <div className="brand-rise mt-2 text-sm tracking-wide text-[#a29d95]" style={{ animationDelay: "140ms" }}>Builders of the 1%.</div>
        <div className="mt-9 h-[2px] w-44 overflow-hidden rounded-full bg-white/10" aria-hidden="true"><div className="brand-sheen h-full w-full" /></div>
        <div className="mt-3 text-xs text-[#8d8a85]">{message}</div>
      </div>
    </div>
  );
}
