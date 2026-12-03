/**
 * Browser Web Speech API helper for Voice Readouts.
 *
 * Designed for iOS Safari + desktop browsers:
 * - Calls `speechSynthesis.speak()` synchronously inside click handlers so iOS
 *   Safari treats it as a user gesture.
 * - Speaks one utterance per item (avoids Chrome's 15-second pause bug and lets
 *   the UI highlight the currently spoken item).
 * - Detects autoplay rejection (common on iOS Safari page load) so the player
 *   can show a prominent tap-to-speak control.
 */

export interface SpeakCallbacks {
  onStart?: () => void;
  onItem?: (index: number) => void;
  onEnd?: () => void;
  onBlocked?: () => void;
  onError?: (reason: string) => void;
}

export interface SpeechHandle {
  cancel: () => void;
}

let activeRunId = 0;

export function speechSupported(): boolean {
  return (
    typeof window !== 'undefined' &&
    'speechSynthesis' in window &&
    typeof SpeechSynthesisUtterance !== 'undefined'
  );
}

export function stopSpeaking(): void {
  activeRunId++;
  if (speechSupported()) {
    try {
      window.speechSynthesis.cancel();
    } catch {
      // ignore browser quirks
    }
  }
}

/**
 * Speak `items` (one utterance per item) or `fallbackText` when `items` is empty.
 * When `autoStart` is true, if the browser silently blocks speech (iOS Safari
 * autoplay policy), `onBlocked` fires instead of leaving the UI stuck.
 */
export function speakReadout(
  items: string[],
  fallbackText: string,
  callbacks: SpeakCallbacks = {},
  opts?: { autoStart?: boolean; rate?: number },
): SpeechHandle {
  const runId = ++activeRunId;
  if (!speechSupported()) {
    callbacks.onError?.('Speech synthesis is not supported in this browser.');
    return { cancel: () => {} };
  }

  const synth = window.speechSynthesis;
  try {
    synth.cancel();
  } catch {
    // ignore
  }

  const chunks = items.length > 0 ? items.map((s) => s.trim()).filter(Boolean) : [fallbackText.trim()];
  if (chunks.length === 0 || !chunks[0]) {
    callbacks.onEnd?.();
    return { cancel: () => {} };
  }

  let started = false;
  let finished = false;
  let blockTimer: ReturnType<typeof setTimeout> | null = null;

  const clearBlockTimer = () => {
    if (blockTimer !== null) {
      clearTimeout(blockTimer);
      blockTimer = null;
    }
  };

  const finish = () => {
    if (finished || runId !== activeRunId) return;
    finished = true;
    clearBlockTimer();
    callbacks.onEnd?.();
  };

  // Queue every utterance synchronously so iOS Safari accepts the entire readout
  // under a single tap gesture.
  const utterances = chunks.map((chunk, idx) => {
    const utt = new SpeechSynthesisUtterance(chunk);
    if (opts?.rate && Number.isFinite(opts.rate)) {
      utt.rate = opts.rate;
    }
    utt.onstart = () => {
      if (runId !== activeRunId) return;
      clearBlockTimer();
      if (!started) {
        started = true;
        callbacks.onStart?.();
      }
      callbacks.onItem?.(items.length > 0 ? idx : -1);
    };
    utt.onend = () => {
      if (runId !== activeRunId) return;
      if (idx === chunks.length - 1) {
        finish();
      }
    };
    utt.onerror = (ev) => {
      if (runId !== activeRunId) return;
      const err = ev.error || 'error';
      if (err === 'canceled' || err === 'interrupted') {
        finish();
        return;
      }
      clearBlockTimer();
      finished = true;
      if (err === 'not-allowed') {
        callbacks.onBlocked?.();
      } else {
        callbacks.onError?.(err);
      }
    };
    return utt;
  });

  if (opts?.autoStart) {
    // iOS Safari often neither fires onstart nor onerror when autoplay is blocked.
    blockTimer = setTimeout(() => {
      if (runId !== activeRunId || started || finished) return;
      if (!synth.speaking) {
        finished = true;
        try {
          synth.cancel();
        } catch {
          // ignore
        }
        callbacks.onBlocked?.();
      }
    }, 650);
  }

  for (const utt of utterances) {
    synth.speak(utt);
  }

  return {
    cancel: () => {
      if (runId !== activeRunId) return;
      clearBlockTimer();
      finished = true;
      activeRunId++;
      try {
        synth.cancel();
      } catch {
        // ignore
      }
    },
  };
}
