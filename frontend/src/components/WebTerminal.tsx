import React, { useEffect, useRef, useState } from 'react';
import { ITheme, Terminal } from 'xterm';
import { FitAddon } from 'xterm-addon-fit';
import 'xterm/css/xterm.css';
import {
  Check,
  ChevronDown,
  ChevronUp,
  Copy,
  Eraser,
  Lock,
  Palette,
  RefreshCw,
  Search,
  X,
} from 'lucide-react';
import { api, getAccessToken, getWebSocketUrl } from '../lib/api';
import { useAuth } from '../lib/auth';
import PasswordInput from './PasswordInput';

interface WebTerminalProps {
  deviceId: string;
  active?: boolean;
}

type ThemeId = 'mocha' | 'tokyo' | 'phosphor' | 'solarized';
type ConnStatus = 'connecting' | 'connected' | 'closed' | 'error';

interface TerminalThemeSpec {
  label: string;
  chromeBg: string;
  chromeBorder: string;
  textMuted: string;
  isLight?: boolean;
  theme: ITheme;
}

const TERMINAL_THEMES: Record<ThemeId, TerminalThemeSpec> = {
  mocha: {
    label: 'Catppuccin Mocha',
    chromeBg: '#11111b',
    chromeBorder: '#313244',
    textMuted: '#a6adc8',
    theme: {
      background: '#181825',
      foreground: '#cdd6f4',
      cursor: '#f5c2e7',
      cursorAccent: '#181825',
      selectionBackground: 'rgba(137, 180, 250, 0.28)',
      black: '#45475a',
      red: '#f38ba8',
      green: '#a6e3a1',
      yellow: '#f9e2af',
      blue: '#89b4fa',
      magenta: '#f5c2e7',
      cyan: '#94e2d5',
      white: '#bac2de',
      brightBlack: '#585b70',
      brightRed: '#f38ba8',
      brightGreen: '#a6e3a1',
      brightYellow: '#f9e2af',
      brightBlue: '#89b4fa',
      brightMagenta: '#f5c2e7',
      brightCyan: '#94e2d5',
      brightWhite: '#cdd6f4',
    },
  },
  tokyo: {
    label: 'Tokyo Night',
    chromeBg: '#16161e',
    chromeBorder: '#292e42',
    textMuted: '#9aa5ce',
    theme: {
      background: '#1a1b26',
      foreground: '#c0caf5',
      cursor: '#7aa2f7',
      cursorAccent: '#1a1b26',
      selectionBackground: 'rgba(122, 162, 247, 0.28)',
      black: '#15161e',
      red: '#f7768e',
      green: '#9ece6a',
      yellow: '#e0af68',
      blue: '#7aa2f7',
      magenta: '#bb9af7',
      cyan: '#7dcfff',
      white: '#a9b1d6',
      brightBlack: '#414868',
      brightRed: '#f7768e',
      brightGreen: '#9ece6a',
      brightYellow: '#e0af68',
      brightBlue: '#7aa2f7',
      brightMagenta: '#bb9af7',
      brightCyan: '#7dcfff',
      brightWhite: '#c0caf5',
    },
  },
  phosphor: {
    label: 'NOC Phosphor',
    chromeBg: '#060b07',
    chromeBorder: '#1a3320',
    textMuted: '#6ee7b7',
    theme: {
      background: '#09110b',
      foreground: '#4ade80',
      cursor: '#86efac',
      cursorAccent: '#09110b',
      selectionBackground: 'rgba(74, 222, 128, 0.25)',
      black: '#14261a',
      red: '#f87171',
      green: '#4ade80',
      yellow: '#facc15',
      blue: '#38bdf8',
      magenta: '#c084fc',
      cyan: '#2dd4bf',
      white: '#bbf7d0',
      brightBlack: '#2e523a',
      brightRed: '#fca5a5',
      brightGreen: '#86efac',
      brightYellow: '#fde047',
      brightBlue: '#7dd3fc',
      brightMagenta: '#d8b4fe',
      brightCyan: '#5eead4',
      brightWhite: '#ecfdf5',
    },
  },
  solarized: {
    label: 'Solarized Light',
    chromeBg: '#eee8d5',
    chromeBorder: '#d3cbb8',
    textMuted: '#657b83',
    isLight: true,
    theme: {
      background: '#fdf6e3',
      foreground: '#586e75',
      cursor: '#268bd2',
      cursorAccent: '#fdf6e3',
      selectionBackground: 'rgba(38, 139, 210, 0.22)',
      black: '#073642',
      red: '#dc322f',
      green: '#859900',
      yellow: '#b58900',
      blue: '#268bd2',
      magenta: '#d33682',
      cyan: '#2aa198',
      white: '#eee8d5',
      brightBlack: '#586e75',
      brightRed: '#cb4b16',
      brightGreen: '#859900',
      brightYellow: '#b58900',
      brightBlue: '#268bd2',
      brightMagenta: '#6c71c4',
      brightCyan: '#2aa198',
      brightWhite: '#fdf6e3',
    },
  },
};

const THEME_STORAGE_KEY = 'netguard.terminal.theme';
const FONTSIZE_STORAGE_KEY = 'netguard.terminal.fontSize';

function readStoredTheme(): ThemeId {
  try {
    const val = localStorage.getItem(THEME_STORAGE_KEY) as ThemeId | null;
    return val && val in TERMINAL_THEMES ? val : 'mocha';
  } catch {
    return 'mocha';
  }
}

function readStoredFontSize(): number {
  try {
    const n = Number(localStorage.getItem(FONTSIZE_STORAGE_KEY));
    return Number.isFinite(n) && n >= 11 && n <= 20 ? n : 14;
  } catch {
    return 14;
  }
}

function formatDuration(secs: number): string {
  const hrs = Math.floor(secs / 3600);
  const mins = Math.floor((secs % 3600) / 60);
  const rem = secs % 60;
  const pad = (n: number) => String(n).padStart(2, '0');
  return hrs > 0 ? `${pad(hrs)}:${pad(mins)}:${pad(rem)}` : `${pad(mins)}:${pad(rem)}`;
}

export const WebTerminal: React.FC<WebTerminalProps> = ({ deviceId, active = true }) => {
  const terminalRef = useRef<HTMLDivElement>(null);
  const termInstanceRef = useRef<Terminal | null>(null);
  const fitAddonRef = useRef<FitAddon | null>(null);
  const { user } = useAuth();

  const [error, setError] = useState<string | null>(null);
  const [status, setStatus] = useState<ConnStatus>('connecting');
  const [connectedAt, setConnectedAt] = useState<number | null>(null);
  const [elapsedSec, setElapsedSec] = useState(0);
  const [reconnectNonce, setReconnectNonce] = useState(0);

  const [themeId, setThemeId] = useState<ThemeId>(readStoredTheme);
  const [fontSize, setFontSize] = useState<number>(readStoredFontSize);
  const [copied, setCopied] = useState(false);

  // Buffer search state
  const [searchOpen, setSearchOpen] = useState(false);
  const [searchText, setSearchText] = useState('');
  const searchCursorRef = useRef<{ line: number; col: number }>({ line: -1, col: -1 });
  const searchInputRef = useRef<HTMLInputElement>(null);

  // Security PIN step-up (see backend app.core.deps.check_pin_step_up_ws).
  const [pinToken, setPinToken] = useState<string | null>(null);
  const [pinInput, setPinInput] = useState('');
  const [pinBusy, setPinBusy] = useState(false);
  const [pinError, setPinError] = useState<string | null>(null);
  const needsPinPrompt = !!user?.pin_required && !pinToken;

  const currentTheme = TERMINAL_THEMES[themeId];

  const verifyPin = async (e: React.FormEvent) => {
    e.preventDefault();
    setPinError(null);
    setPinBusy(true);
    try {
      const res = await api.post('/auth/security-pin/verify', { pin: pinInput });
      setPinToken(res.data.pin_token);
      setPinInput('');
    } catch (err: any) {
      setPinError(err?.response?.data?.detail || 'Incorrect PIN.');
    } finally {
      setPinBusy(false);
    }
  };

  useEffect(() => {
    if (status !== 'connected' || connectedAt === null) {
      return;
    }
    const tick = window.setInterval(() => {
      setElapsedSec(Math.max(0, Math.floor((Date.now() - connectedAt) / 1000)));
    }, 1000);
    return () => window.clearInterval(tick);
  }, [status, connectedAt]);

  useEffect(() => {
    if (!terminalRef.current) return;
    if (needsPinPrompt) return;

    setStatus('connecting');
    setError(null);
    setConnectedAt(null);
    setElapsedSec(0);

    const term = new Terminal({
      cursorBlink: true,
      cursorStyle: 'bar',
      cursorWidth: 2,
      fontFamily: '"JetBrains Mono", "Cascadia Code", "Fira Code", Menlo, Monaco, Consolas, "Courier New", monospace',
      fontSize,
      lineHeight: 1.3,
      letterSpacing: 0.2,
      scrollback: 5000,
      theme: currentTheme.theme,
    });

    const fitAddon = new FitAddon();
    termInstanceRef.current = term;
    fitAddonRef.current = fitAddon;
    term.loadAddon(fitAddon);
    term.open(terminalRef.current);

    const fitTimer = window.setTimeout(() => {
      try {
        fitAddon.fit();
      } catch {
        // ignore if unmounted or hidden
      }
    }, 40);

    const token = getAccessToken() || '';
    const pinParam = pinToken ? `&pin_token=${encodeURIComponent(pinToken)}` : '';
    const wsUrl = getWebSocketUrl(`/devices/${deviceId}/terminal?token=${encodeURIComponent(token)}${pinParam}`);
    const ws = new WebSocket(wsUrl);

    ws.onopen = () => {
      setStatus('connected');
      setConnectedAt(Date.now());
      term.writeln('\x1b[36m╭───────────────────────────────────────────────────────────╮\x1b[0m');
      term.writeln('\x1b[36m│\x1b[0m  \x1b[1;32m●\x1b[0m Secure terminal bridge established via NetGuard Gateway \x1b[36m│\x1b[0m');
      term.writeln('\x1b[36m╰───────────────────────────────────────────────────────────╯\x1b[0m');
      term.focus();
    };

    ws.onmessage = (event) => {
      term.write(event.data);
    };

    ws.onerror = (e) => {
      console.error('WebSocket Error:', e);
    };

    ws.onclose = (event) => {
      if (event.reason === 'Security PIN verification required') {
        setPinToken(null);
        setPinError('PIN verification expired -- enter your PIN again.');
        return;
      }
      if (event.wasClean) {
        setStatus('closed');
        term.writeln('\r\n\x1b[33m─── Session Closed ───\x1b[0m');
      } else {
        setStatus('error');
        const detail = event.reason ? `: ${event.reason}` : ` (code ${event.code})`;
        setError(`Connection dropped by server${detail}.`);
        term.writeln(`\r\n\x1b[31m─── Connection Dropped${detail} ───\x1b[0m`);
      }
    };

    term.onData((data) => {
      if (ws.readyState === WebSocket.OPEN) {
        ws.send(data);
      }
    });

    const handleResize = () => {
      try {
        fitAddon.fit();
      } catch {
        // ignore if hidden
      }
    };
    window.addEventListener('resize', handleResize);

    const observer = new ResizeObserver(() => {
      requestAnimationFrame(handleResize);
    });
    observer.observe(terminalRef.current);

    return () => {
      window.clearTimeout(fitTimer);
      observer.disconnect();
      window.removeEventListener('resize', handleResize);
      ws.close();
      term.dispose();
      fitAddonRef.current = null;
      termInstanceRef.current = null;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [deviceId, needsPinPrompt, pinToken, reconnectNonce]);

  // Apply live theme changes without dropping the active WebSocket session
  useEffect(() => {
    try {
      localStorage.setItem(THEME_STORAGE_KEY, themeId);
    } catch {
      // ignore storage errors
    }
    if (termInstanceRef.current) {
      termInstanceRef.current.options.theme = TERMINAL_THEMES[themeId].theme;
    }
  }, [themeId]);

  // Apply live font-size changes cleanly and re-fit
  useEffect(() => {
    try {
      localStorage.setItem(FONTSIZE_STORAGE_KEY, String(fontSize));
    } catch {
      // ignore storage errors
    }
    if (termInstanceRef.current) {
      termInstanceRef.current.options.fontSize = fontSize;
      requestAnimationFrame(() => {
        try {
          fitAddonRef.current?.fit();
        } catch {
          // ignore if hidden
        }
      });
    }
  }, [fontSize]);

  // Re-fit when tab becomes active or search bar opens/closes
  useEffect(() => {
    if (!active) return;
    const id = requestAnimationFrame(() => {
      try {
        fitAddonRef.current?.fit();
      } catch {
        // ignore if hidden
      }
    });
    return () => cancelAnimationFrame(id);
  }, [active, searchOpen]);

  const runBufferSearch = (direction: 1 | -1) => {
    const term = termInstanceRef.current;
    const needle = searchText.trim().toLowerCase();
    if (!term || !needle) return;
    const buf = term.buffer.active;
    const total = buf.length;
    if (total === 0) return;

    const startLine =
      searchCursorRef.current.line >= 0 && searchCursorRef.current.line < total
        ? searchCursorRef.current.line
        : direction === 1
          ? 0
          : total - 1;

    for (let offset = 0; offset < total; offset++) {
      const idx = (startLine + direction * (offset + 1) + total) % total;
      const lineObj = buf.getLine(idx);
      if (!lineObj) continue;
      const text = lineObj.translateToString(true);
      const col = text.toLowerCase().indexOf(needle);
      if (col !== -1) {
        searchCursorRef.current = { line: idx, col };
        term.select(col, idx, needle.length);
        term.scrollToLine(Math.max(0, idx - Math.floor(term.rows / 2)));
        return;
      }
    }
  };

  const copyBuffer = async () => {
    const term = termInstanceRef.current;
    if (!term) return;
    const selected = term.getSelection();
    let payload = selected;
    if (!payload) {
      const buf = term.buffer.active;
      const lines: string[] = [];
      for (let i = 0; i < buf.length; i++) {
        const l = buf.getLine(i)?.translateToString(true) ?? '';
        lines.push(l);
      }
      while (lines.length > 0 && lines[lines.length - 1] === '') lines.pop();
      payload = lines.join('\n');
    }
    if (!payload) return;
    await navigator.clipboard.writeText(payload);
    setCopied(true);
    window.setTimeout(() => setCopied(false), 1600);
  };

  const clearTerminal = () => {
    termInstanceRef.current?.clear();
    termInstanceRef.current?.focus();
  };

  if (needsPinPrompt) {
    return (
      <div
        className="w-full h-full flex items-center justify-center p-6"
        style={{ backgroundColor: currentTheme.theme.background }}
      >
        <form
          onSubmit={verifyPin}
          className="rounded-2xl p-6 w-full max-w-xs space-y-4 border shadow-2xl"
          style={{
            backgroundColor: currentTheme.chromeBg,
            borderColor: currentTheme.chromeBorder,
          }}
        >
          <div className="flex items-center gap-2.5">
            <div className="w-9 h-9 rounded-xl bg-sky-500/15 border border-sky-400/30 text-sky-400 flex items-center justify-center shrink-0">
              <Lock className="w-4 h-4" />
            </div>
            <div>
              <p className="text-sm font-bold text-slate-100">Security PIN Required</p>
              <p className="text-[11px] text-slate-400">Step-up auth to open device shell</p>
            </div>
          </div>
          {pinError && <p className="text-xs text-rose-400 bg-rose-950/40 border border-rose-500/30 rounded-lg px-2.5 py-1.5">{pinError}</p>}
          <PasswordInput
            autoFocus
            inputMode="numeric"
            maxLength={8}
            value={pinInput}
            onChange={(e) => setPinInput(e.target.value.replace(/\D/g, ''))}
            className="w-full px-3 py-2.5 rounded-lg bg-slate-900/80 border border-slate-600 text-slate-100 text-sm tracking-[0.35em] text-center font-mono focus:border-sky-400 outline-none"
            placeholder="••••"
            required
          />
          <button
            type="submit"
            disabled={pinBusy || pinInput.length < 4}
            className="w-full bg-brandblue text-white rounded-lg px-4 py-2.5 text-xs font-bold uppercase tracking-wider hover:brightness-110 disabled:opacity-50 transition"
          >
            {pinBusy ? 'Verifying…' : 'Verify & Connect'}
          </button>
        </form>
      </div>
    );
  }

  const statusMeta: Record<ConnStatus, { dot: string; text: string; label: string }> = {
    connecting: { dot: 'bg-amber-400 animate-pulse', text: 'text-amber-400', label: 'Connecting' },
    connected: { dot: 'bg-emerald-400', text: 'text-emerald-400', label: `Connected · ${formatDuration(elapsedSec)}` },
    closed: { dot: 'bg-slate-400', text: 'text-slate-400', label: 'Session Closed' },
    error: { dot: 'bg-rose-400', text: 'text-rose-400', label: 'Disconnected' },
  };
  const st = statusMeta[status];
  const controlBtnCls = currentTheme.isLight
    ? 'inline-flex items-center gap-1 px-2 py-1 rounded text-[11px] font-medium text-slate-700 hover:bg-black/10 transition-colors'
    : 'inline-flex items-center gap-1 px-2 py-1 rounded text-[11px] font-medium text-slate-300 hover:bg-white/10 hover:text-white transition-colors';

  return (
    <div
      className="w-full h-full flex flex-col overflow-hidden"
      style={{ backgroundColor: currentTheme.theme.background }}
    >
      {/* Slim session control bar */}
      <div
        className="flex items-center justify-between gap-2 px-3 py-1.5 border-b text-xs shrink-0 flex-wrap"
        style={{
          backgroundColor: currentTheme.chromeBg,
          borderColor: currentTheme.chromeBorder,
        }}
      >
        <div className="flex items-center gap-2.5">
          <span className="inline-flex items-center gap-1.5 font-mono text-[11px] font-semibold">
            <span className={`w-2 h-2 rounded-full ${st.dot}`} />
            <span className={st.text}>{st.label}</span>
          </span>
          {(status === 'closed' || status === 'error') && (
            <button
              type="button"
              onClick={() => setReconnectNonce((n) => n + 1)}
              className="inline-flex items-center gap-1 px-2 py-0.5 rounded bg-sky-500/20 text-sky-400 hover:bg-sky-500/30 border border-sky-400/30 text-[11px] font-semibold transition-colors"
              title="Reconnect SSH/console session"
            >
              <RefreshCw className="w-3 h-3" />
              Reconnect
            </button>
          )}
        </div>

        <div className="flex items-center gap-1">
          {/* Theme picker */}
          <label
            className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[11px]"
            style={{ color: currentTheme.textMuted }}
            title="Terminal color theme"
          >
            <Palette className="w-3.5 h-3.5 opacity-80" />
            <select
              value={themeId}
              onChange={(e) => setThemeId(e.target.value as ThemeId)}
              className="bg-transparent text-[11px] font-medium outline-none cursor-pointer"
              style={{ color: currentTheme.isLight ? '#334155' : '#e2e8f0' }}
            >
              {Object.entries(TERMINAL_THEMES).map(([id, spec]) => (
                <option key={id} value={id} className="bg-slate-900 text-slate-100">
                  {spec.label}
                </option>
              ))}
            </select>
          </label>

          {/* Font size */}
          <div className="inline-flex items-center rounded border px-1 mx-0.5" style={{ borderColor: currentTheme.chromeBorder }}>
            <button
              type="button"
              onClick={() => setFontSize((s) => Math.max(11, s - 1))}
              className={controlBtnCls}
              title="Decrease font size"
            >
              A-
            </button>
            <span className="text-[10px] font-mono px-1 select-none" style={{ color: currentTheme.textMuted }}>
              {fontSize}px
            </span>
            <button
              type="button"
              onClick={() => setFontSize((s) => Math.min(20, s + 1))}
              className={controlBtnCls}
              title="Increase font size"
            >
              A+
            </button>
          </div>

          <button
            type="button"
            onClick={() => {
              setSearchOpen((v) => !v);
              window.setTimeout(() => searchInputRef.current?.focus(), 40);
            }}
            className={controlBtnCls}
            title="Find in terminal output"
          >
            <Search className="w-3.5 h-3.5" />
            <span className="hidden sm:inline">Find</span>
          </button>

          <button type="button" onClick={copyBuffer} className={controlBtnCls} title="Copy selection or visible output">
            {copied ? <Check className="w-3.5 h-3.5 text-emerald-400" /> : <Copy className="w-3.5 h-3.5" />}
            <span className="hidden sm:inline">{copied ? 'Copied' : 'Copy'}</span>
          </button>

          <button type="button" onClick={clearTerminal} className={controlBtnCls} title="Clear terminal screen">
            <Eraser className="w-3.5 h-3.5" />
            <span className="hidden sm:inline">Clear</span>
          </button>
        </div>
      </div>

      {/* Inline search bar */}
      {searchOpen && (
        <div
          className="flex items-center gap-2 px-3 py-1.5 border-b text-xs shrink-0"
          style={{
            backgroundColor: currentTheme.chromeBg,
            borderColor: currentTheme.chromeBorder,
          }}
        >
          <Search className="w-3.5 h-3.5 shrink-0" style={{ color: currentTheme.textMuted }} />
          <input
            ref={searchInputRef}
            value={searchText}
            onChange={(e) => {
              setSearchText(e.target.value);
              searchCursorRef.current = { line: -1, col: -1 };
            }}
            onKeyDown={(e) => {
              if (e.key === 'Enter') {
                e.preventDefault();
                runBufferSearch(e.shiftKey ? -1 : 1);
              } else if (e.key === 'Escape') {
                setSearchOpen(false);
                termInstanceRef.current?.focus();
              }
            }}
            placeholder="Find in terminal scrollback…"
            className="flex-1 bg-transparent text-xs font-mono outline-none"
            style={{ color: currentTheme.isLight ? '#1e293b' : '#f1f5f9' }}
          />
          <button type="button" onClick={() => runBufferSearch(-1)} className={controlBtnCls} title="Previous match">
            <ChevronUp className="w-3.5 h-3.5" />
          </button>
          <button type="button" onClick={() => runBufferSearch(1)} className={controlBtnCls} title="Next match">
            <ChevronDown className="w-3.5 h-3.5" />
          </button>
          <button
            type="button"
            onClick={() => {
              setSearchOpen(false);
              termInstanceRef.current?.focus();
            }}
            className={controlBtnCls}
            title="Close search"
          >
            <X className="w-3.5 h-3.5" />
          </button>
        </div>
      )}

      {error && (
        <div className="mx-3 mt-2 text-xs text-rose-300 bg-rose-950/50 border border-rose-500/30 rounded-lg px-3 py-1.5 shrink-0">
          {error}
        </div>
      )}

      <div
        ref={terminalRef}
        className="netguard-xterm flex-1 min-h-0 px-3 py-2"
        style={{ backgroundColor: currentTheme.theme.background }}
      />
    </div>
  );
};