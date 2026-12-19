import React, { useCallback, useEffect, useRef, useState } from "react";
import { Maximize2, Minimize2, Minus, Terminal as TerminalIcon, X } from "lucide-react";
import { WebTerminal } from "./WebTerminal";
import { useTerminalSessions } from "../lib/terminalSessions";

const DEFAULT_SIZE = { width: 920, height: 580 };
const MIN_SIZE = { width: 520, height: 340 };

function clampToViewport(pos: { x: number; y: number }, size: { width: number; height: number }) {
  const maxX = Math.max(0, window.innerWidth - 100);
  const maxY = Math.max(0, window.innerHeight - 44);
  return {
    x: Math.min(Math.max(pos.x, -size.width + 140), maxX),
    y: Math.min(Math.max(pos.y, 0), maxY),
  };
}

/** Single floating window holding every open terminal session as a tab.
 * Sessions stay mounted (just hidden) while inactive so switching tabs
 * doesn't drop the WebSocket -- only closing a tab tears its session down. */
export function TerminalWindowManager() {
  const { sessions, activeId, closeTerminal, setActive } = useTerminalSessions();
  const [pos, setPos] = useState(() => ({
    x: Math.max(40, window.innerWidth - DEFAULT_SIZE.width - 48),
    y: 76,
  }));
  const [size, setSize] = useState(DEFAULT_SIZE);
  const [minimized, setMinimized] = useState(false);
  const [maximized, setMaximized] = useState(false);
  const dragState = useRef<{ startX: number; startY: number; origX: number; origY: number } | null>(null);
  const resizeState = useRef<{ startX: number; startY: number; origW: number; origH: number } | null>(null);

  const onDragMove = useCallback((e: MouseEvent) => {
    if (!dragState.current) return;
    const { startX, startY, origX, origY } = dragState.current;
    setPos(clampToViewport({ x: origX + (e.clientX - startX), y: origY + (e.clientY - startY) }, size));
  }, [size]);

  const onDragEnd = useCallback(() => {
    dragState.current = null;
    window.removeEventListener("mousemove", onDragMove);
    window.removeEventListener("mouseup", onDragEnd);
  }, [onDragMove]);

  const startDrag = (e: React.MouseEvent) => {
    if (maximized) return;
    if ((e.target as HTMLElement).closest("[data-no-drag]")) return;
    dragState.current = { startX: e.clientX, startY: e.clientY, origX: pos.x, origY: pos.y };
    window.addEventListener("mousemove", onDragMove);
    window.addEventListener("mouseup", onDragEnd);
  };

  const onResizeMove = useCallback((e: MouseEvent) => {
    if (!resizeState.current) return;
    const { startX, startY, origW, origH } = resizeState.current;
    setSize({
      width: Math.max(MIN_SIZE.width, origW + (e.clientX - startX)),
      height: Math.max(MIN_SIZE.height, origH + (e.clientY - startY)),
    });
  }, []);

  const onResizeEnd = useCallback(() => {
    resizeState.current = null;
    window.removeEventListener("mousemove", onResizeMove);
    window.removeEventListener("mouseup", onResizeEnd);
  }, [onResizeMove]);

  const startResize = (e: React.MouseEvent) => {
    if (maximized) return;
    e.stopPropagation();
    resizeState.current = { startX: e.clientX, startY: e.clientY, origW: size.width, origH: size.height };
    window.addEventListener("mousemove", onResizeMove);
    window.addEventListener("mouseup", onResizeEnd);
  };

  useEffect(() => {
    const onResize = () => setPos((p) => clampToViewport(p, size));
    window.addEventListener("resize", onResize);
    return () => window.removeEventListener("resize", onResize);
  }, [size]);

  useEffect(() => {
    window.dispatchEvent(new Event("resize"));
  }, [size.width, size.height, minimized, maximized]);

  useEffect(() => {
    return () => {
      window.removeEventListener("mousemove", onDragMove);
      window.removeEventListener("mouseup", onDragEnd);
      window.removeEventListener("mousemove", onResizeMove);
      window.removeEventListener("mouseup", onResizeEnd);
    };
  }, [onDragMove, onDragEnd, onResizeMove, onResizeEnd]);

  if (sessions.length === 0) return null;

  const boxStyle: React.CSSProperties = maximized
    ? {
        left: 16,
        top: 16,
        width: "calc(100vw - 32px)",
        height: minimized ? "auto" : "calc(100vh - 32px)",
      }
    : {
        left: pos.x,
        top: pos.y,
        width: size.width,
        height: minimized ? "auto" : size.height,
      };

  return (
    <div
      className="fixed z-[100] bg-[#0d1017] border border-slate-700/80 ring-1 ring-white/5 rounded-xl shadow-[0_24px_64px_rgba(0,0,0,0.65)] flex flex-col overflow-hidden select-none transition-[border-radius] duration-150"
      style={boxStyle}
    >
      {/* Title bar: brand badge + session tabs + window controls */}
      <div
        onMouseDown={startDrag}
        onDoubleClick={(e) => {
          if ((e.target as HTMLElement).closest("[data-no-drag]")) return;
          setMinimized(false);
          setMaximized((v) => !v);
        }}
        className={`flex items-stretch bg-[#141925] border-b border-slate-800 ${maximized ? "cursor-default" : "cursor-move"}`}
      >
        <div className="flex items-center gap-2 pl-3 pr-2 py-2 border-r border-slate-800/80 shrink-0">
          <div className="w-6 h-6 rounded-md bg-sky-500/15 border border-sky-400/30 text-sky-400 flex items-center justify-center">
            <TerminalIcon className="w-3.5 h-3.5" />
          </div>
          <span className="text-[11px] font-bold tracking-wide text-slate-300 uppercase hidden sm:inline">
            Shell
          </span>
        </div>

        <div className="flex items-end gap-1 px-2 pt-1.5 overflow-x-auto flex-1 min-w-0">
          {sessions.map((s) => {
            const isActive = s.id === activeId;
            return (
              <div
                key={s.id}
                data-no-drag
                onMouseDown={(e) => e.stopPropagation()}
                onClick={() => {
                  setActive(s.id);
                  if (minimized) setMinimized(false);
                }}
                className={`group flex items-center gap-2 px-3 py-1.5 rounded-t-lg text-xs font-mono cursor-pointer whitespace-nowrap border border-b-0 transition-colors ${
                  isActive
                    ? "bg-[#181825] text-slate-100 border-slate-700/80 shadow-[inset_0_2px_0_#38bdf8]"
                    : "bg-transparent text-slate-400 hover:text-slate-200 hover:bg-white/5 border-transparent"
                }`}
                title={s.hostname}
              >
                <span
                  className={`w-1.5 h-1.5 rounded-full shrink-0 ${
                    isActive ? "bg-emerald-400 shadow-[0_0_6px_#34d399]" : "bg-slate-500"
                  }`}
                />
                <span>{s.hostname}</span>
                <button
                  data-no-drag
                  type="button"
                  onClick={(e) => {
                    e.stopPropagation();
                    closeTerminal(s.id);
                  }}
                  className="text-slate-500 hover:text-rose-400 hover:bg-rose-500/15 rounded p-0.5 leading-none transition-colors"
                  aria-label={`Close terminal for ${s.hostname}`}
                  title="Close tab"
                >
                  <X className="w-3 h-3" />
                </button>
              </div>
            );
          })}
        </div>

        <div
          className="flex items-center gap-1 px-2.5 shrink-0"
          data-no-drag
          onMouseDown={(e) => e.stopPropagation()}
        >
          <button
            type="button"
            onClick={() => setMinimized((m) => !m)}
            className="text-slate-400 hover:text-white hover:bg-white/10 rounded-md p-1.5 transition-colors"
            title={minimized ? "Restore window" : "Minimize window"}
          >
            <Minus className="w-3.5 h-3.5" />
          </button>
          <button
            type="button"
            onClick={() => {
              setMinimized(false);
              setMaximized((v) => !v);
            }}
            className="text-slate-400 hover:text-white hover:bg-white/10 rounded-md p-1.5 transition-colors"
            title={maximized ? "Exit full view" : "Maximize terminal"}
          >
            {maximized ? <Minimize2 className="w-3.5 h-3.5" /> : <Maximize2 className="w-3.5 h-3.5" />}
          </button>
          <button
            type="button"
            onClick={() => sessions.forEach((s) => closeTerminal(s.id))}
            className="text-slate-400 hover:text-rose-400 hover:bg-rose-500/15 rounded-md p-1.5 transition-colors"
            title="Close all terminal sessions"
          >
            <X className="w-3.5 h-3.5" />
          </button>
        </div>
      </div>

      {!minimized && (
        <div className="relative flex-grow overflow-hidden">
          {sessions.map((s) => (
            <div
              key={s.id}
              style={{ display: s.id === activeId ? "block" : "none", width: "100%", height: "100%" }}
            >
              <WebTerminal deviceId={s.deviceId} active={s.id === activeId} />
            </div>
          ))}
          {!maximized && (
            <div
              onMouseDown={startResize}
              className="absolute bottom-0 right-0 w-4 h-4 cursor-nwse-resize opacity-60 hover:opacity-100 transition-opacity"
              title="Drag to resize"
            >
              <svg viewBox="0 0 16 16" className="w-full h-full text-slate-500">
                <path d="M14 4 L4 14 M14 9 L9 14" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" fill="none" />
              </svg>
            </div>
          )}
        </div>
      )}
    </div>
  );
}