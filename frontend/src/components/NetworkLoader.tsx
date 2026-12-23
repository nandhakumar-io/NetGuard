interface NetworkLoaderProps {
  label?: string;
  sublabel?: string;
  size?: "sm" | "md" | "lg";
  className?: string;
}

/**
 * Crisp animated circular network-themed loader (rotating signal ring,
 * orbiting packet nodes, and pulsing core hub). Zero external image assets,
 * scales cleanly on HiDPI screens, and adapts to light/dark themes.
 */
export default function NetworkLoader({
  label,
  sublabel,
  size = "md",
  className = "",
}: NetworkLoaderProps) {
  const dim = size === "sm" ? 28 : size === "lg" ? 72 : 48;
  const labelCls =
    size === "sm"
      ? "text-xs font-medium text-slate-500 dark:text-slate-400"
      : size === "lg"
      ? "text-sm font-semibold text-navy dark:text-white"
      : "text-xs font-semibold text-slate-600 dark:text-slate-300";

  return (
    <div
      className={`flex flex-col items-center justify-center gap-2.5 select-none ${className}`}
      role="status"
      aria-live="polite"
      aria-label={label || "Loading"}
    >
      <div className="relative" style={{ width: dim, height: dim }}>
        <svg
          viewBox="0 0 80 80"
          width={dim}
          height={dim}
          className="overflow-visible"
          aria-hidden="true"
        >
          {/* Faint outer mesh ring */}
          <circle
            cx="40"
            cy="40"
            r="34"
            fill="none"
            stroke="currentColor"
            strokeWidth="2"
            className="text-slate-200 dark:text-slate-700"
          />
          {/* Dashed rotating signal arc */}
          <circle
            cx="40"
            cy="40"
            r="34"
            fill="none"
            stroke="#2563eb"
            strokeWidth="3"
            strokeLinecap="round"
            strokeDasharray="48 166"
            className="origin-center animate-spin"
            style={{ animationDuration: "1.35s" }}
          />
          {/* Counter-rotating inner link ring with packet nodes */}
          <g
            className="origin-center animate-spin"
            style={{ animationDuration: "2.8s", animationDirection: "reverse" }}
          >
            <circle
              cx="40"
              cy="40"
              r="22"
              fill="none"
              stroke="#0ea5e9"
              strokeWidth="1.5"
              strokeDasharray="4 6"
              opacity="0.7"
            />
            <line x1="40" y1="18" x2="40" y2="40" stroke="#38bdf8" strokeWidth="1.2" opacity="0.55" />
            <line x1="60" y1="50" x2="40" y2="40" stroke="#38bdf8" strokeWidth="1.2" opacity="0.55" />
            <line x1="20" y1="50" x2="40" y2="40" stroke="#38bdf8" strokeWidth="1.2" opacity="0.55" />
            <circle cx="40" cy="18" r="3.2" fill="#2563eb" />
            <circle cx="60" cy="50" r="2.8" fill="#10b981" />
            <circle cx="20" cy="50" r="2.8" fill="#0ea5e9" />
          </g>
          {/* Pulsing core node */}
          <circle
            cx="40"
            cy="40"
            r="10"
            fill="#2563eb"
            opacity="0.18"
            className="origin-center animate-ping"
            style={{ animationDuration: "1.8s" }}
          />
          <circle cx="40" cy="40" r="6" fill="#2563eb" />
          <circle cx="40" cy="40" r="2.4" fill="#ffffff" />
        </svg>
      </div>
      {label && <div className={labelCls}>{label}</div>}
      {sublabel && (
        <div className="text-[11px] text-slate-400 dark:text-slate-500 -mt-1.5">{sublabel}</div>
      )}
    </div>
  );
}
