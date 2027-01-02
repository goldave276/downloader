import { useCallback, useEffect, useRef, useState } from 'react';
import {
  ApiError,
  checkServerHealth,
  createDownloadJob,
  downloadJobFile,
  extractUrlFromText,
  fetchJobStatus,
  triggerYtDlpUpdate,
} from './api';
import { ensurePushSubscription } from './push';
import type { ActiveJobStorage, HistoryItem, JobRecord, PushSubscriptionPayload } from './types';

const STORAGE_API_KEY = 'down_api_key';
const STORAGE_BACKEND_URL = 'down_backend_url';
const STORAGE_HISTORY = 'down_history';
const STORAGE_ACTIVE_JOB = 'down_active_job';
const ACTIVE_JOB_MAX_AGE_MS = 24 * 60 * 60 * 1000;

function saveActiveJob(job: JobRecord): void {
  try {
    const payload: ActiveJobStorage = {
      job_id: job.job_id,
      url: job.url,
      platform: job.platform,
      updatedAt: Date.now(),
    };
    localStorage.setItem(STORAGE_ACTIVE_JOB, JSON.stringify(payload));
  } catch {
    // ignore storage quota/privacy errors
  }
}

function loadActiveJob(): ActiveJobStorage | null {
  try {
    const raw = localStorage.getItem(STORAGE_ACTIVE_JOB);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as Partial<ActiveJobStorage> | null;
    if (
      !parsed ||
      typeof parsed.job_id !== 'string' ||
      typeof parsed.url !== 'string' ||
      typeof parsed.platform !== 'string' ||
      typeof parsed.updatedAt !== 'number'
    ) {
      return null;
    }
    return {
      job_id: parsed.job_id,
      url: parsed.url,
      platform: parsed.platform,
      updatedAt: parsed.updatedAt,
    };
  } catch {
    return null;
  }
}

function clearActiveJob(): void {
  try {
    localStorage.removeItem(STORAGE_ACTIVE_JOB);
  } catch {
    // ignore storage errors
  }
}

function isNonTerminalStatus(status: JobRecord['status']): boolean {
  return status === 'queued' || status === 'downloading' || status === 'merging';
}

function loadHistory(): HistoryItem[] {
  try {
    const raw = localStorage.getItem(STORAGE_HISTORY);
    if (!raw) return [];
    const parsed = JSON.parse(raw) as unknown;
    return Array.isArray(parsed) ? (parsed as HistoryItem[]) : [];
  } catch {
    return [];
  }
}

export default function App() {
  const [urlInput, setUrlInput] = useState('');
  const [apiKey, setApiKey] = useState(() => localStorage.getItem(STORAGE_API_KEY) ?? '');
  const [backendUrl, setBackendUrl] = useState(() => localStorage.getItem(STORAGE_BACKEND_URL) ?? '');
  const [showSettings, setShowSettings] = useState(false);

  const [activeJob, setActiveJob] = useState<JobRecord | null>(null);
  const [isBusy, setIsBusy] = useState(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [toastMsg, setToastMsg] = useState<string | null>(null);
  const [isUpdatingEngine, setIsUpdatingEngine] = useState(false);
  const [serverStatus, setServerStatus] = useState<'checking' | 'waking' | 'online' | 'offline'>('checking');
  const [serverError, setServerError] = useState<string | null>(null);
  const [history, setHistory] = useState<HistoryItem[]>(loadHistory);

  const pollTimerRef = useRef<number | null>(null);
  const pollRunIdRef = useRef(0);
  const verifyRunIdRef = useRef(0);
  const wakingTimerRef = useRef<number | null>(null);
  const autoShareHandledRef = useRef(false);
  const activeJobRef = useRef<JobRecord | null>(null);
  const downloadedJobIdsRef = useRef<Set<string>>(new Set());
  const lastResumeRef = useRef<{ jobId: string; at: number }>({ jobId: '', at: 0 });

  useEffect(() => {
    activeJobRef.current = activeJob;
  }, [activeJob]);

  const normalizedBaseUrl = backendUrl.trim().replace(/\/+$/, '');

  const verifyServer = useCallback(async (targetBaseUrl: string) => {
    const runId = ++verifyRunIdRef.current;
    if (wakingTimerRef.current !== null) {
      window.clearTimeout(wakingTimerRef.current);
      wakingTimerRef.current = null;
    }

    setServerStatus('checking');
    setServerError(null);

    // Si Render met plus de 4 s à répondre, c'est probablement un cold start
    wakingTimerRef.current = window.setTimeout(() => {
      if (verifyRunIdRef.current === runId) {
        setServerStatus('waking');
      }
    }, 4000);

    try {
      await checkServerHealth(targetBaseUrl, 60_000);
      if (verifyRunIdRef.current !== runId) return;
      setServerStatus('online');
    } catch (err) {
      if (verifyRunIdRef.current !== runId) return;
      setServerStatus('offline');
      setServerError(err instanceof Error ? err.message : 'Serveur inaccessible.');
    } finally {
      if (verifyRunIdRef.current === runId && wakingTimerRef.current !== null) {
        window.clearTimeout(wakingTimerRef.current);
        wakingTimerRef.current = null;
      }
    }
  }, []);

  const stopPolling = useCallback(() => {
    pollRunIdRef.current += 1;
    if (pollTimerRef.current !== null) {
      window.clearTimeout(pollTimerRef.current);
      pollTimerRef.current = null;
    }
  }, []);

  const pushHistory = useCallback((job: JobRecord) => {
    const entry: HistoryItem = {
      id: job.job_id,
      title: job.title ?? job.filename ?? job.url,
      platform: job.platform,
      url: job.url,
      downloadedAt: Date.now(),
    };
    setHistory((prev) => {
      const next = [entry, ...prev.filter((item) => item.id !== entry.id)].slice(0, 25);
      localStorage.setItem(STORAGE_HISTORY, JSON.stringify(next));
      return next;
    });
  }, []);

  const applyJobResult = useCallback(
    async (latest: JobRecord, runId: number): Promise<boolean> => {
      if (pollRunIdRef.current !== runId) return false;
      setActiveJob(latest);

      if (latest.status === 'ready') {
        stopPolling();
        clearActiveJob();
        setIsBusy(false);

        if (!downloadedJobIdsRef.current.has(latest.job_id)) {
          downloadedJobIdsRef.current.add(latest.job_id);
          await downloadJobFile(
            normalizedBaseUrl,
            apiKey,
            latest.job_id,
            latest.filename ?? 'video.mp4',
            latest.download_token,
          );
          pushHistory(latest);
          const lowerName = (latest.filename ?? '').toLowerCase();
          if (/\.(jpe?g|png|webp)$/.test(lowerName)) {
            setToastMsg('Photo téléchargée (post sans flux vidéo).');
          } else if (/\.(m4a|mp3|ogg)$/.test(lowerName)) {
            setToastMsg('Audio téléchargé.');
          } else {
            setToastMsg('Vidéo téléchargée en qualité maximale.');
          }
        }
        return false;
      }

      if (latest.status === 'error') {
        stopPolling();
        clearActiveJob();
        setIsBusy(false);
        setErrorMsg(latest.error ?? 'Échec du téléchargement.');
        return false;
      }

      saveActiveJob(latest);
      return true;
    },
    [apiKey, normalizedBaseUrl, pushHistory, stopPolling],
  );

  const handlePollError = useCallback(
    (pollErr: unknown, runId: number) => {
      if (pollRunIdRef.current !== runId) return;
      stopPolling();
      setIsBusy(false);
      if (pollErr instanceof ApiError && pollErr.status === 404) {
        clearActiveJob();
        setActiveJob(null);
        setErrorMsg('Tâche expirée ou serveur redémarré.');
        return;
      }
      setErrorMsg(pollErr instanceof Error ? pollErr.message : 'Connexion perdue.');
    },
    [stopPolling],
  );

  const pollOnce = useCallback(
    async (jobId: string, runId: number): Promise<void> => {
      if (pollRunIdRef.current !== runId) return;
      try {
        const latest = await fetchJobStatus(normalizedBaseUrl, apiKey, jobId);
        const shouldContinue = await applyJobResult(latest, runId);
        if (shouldContinue && pollRunIdRef.current === runId) {
          pollTimerRef.current = window.setTimeout(() => {
            void pollOnce(jobId, runId);
          }, 1000);
        }
      } catch (pollErr) {
        handlePollError(pollErr, runId);
      }
    },
    [apiKey, applyJobResult, handlePollError, normalizedBaseUrl],
  );

  const resumeJob = useCallback(
    async (jobId: string) => {
      const trimmedId = jobId.trim();
      if (!trimmedId) return;

      stopPolling();
      const runId = ++pollRunIdRef.current;
      setErrorMsg(null);
      setIsBusy(true);

      try {
        const latest = await fetchJobStatus(normalizedBaseUrl, apiKey, trimmedId);
        if (pollRunIdRef.current !== runId) return;
        setUrlInput((prev) => prev || latest.url);
        const shouldContinue = await applyJobResult(latest, runId);
        if (shouldContinue && pollRunIdRef.current === runId) {
          pollTimerRef.current = window.setTimeout(() => {
            void pollOnce(latest.job_id, runId);
          }, 1000);
        }
      } catch (pollErr) {
        handlePollError(pollErr, runId);
      }
    },
    [apiKey, applyJobResult, handlePollError, normalizedBaseUrl, pollOnce, stopPolling],
  );

  const startDownload = useCallback(
    async (rawText: string) => {
      const cleanUrl = extractUrlFromText(rawText);
      if (!cleanUrl) {
        setErrorMsg('Colle un lien vidéo valide (Instagram, TikTok, X, Threads, Snap, Pinterest...).');
        return;
      }

      stopPolling();
      const runId = ++pollRunIdRef.current;
      setErrorMsg(null);
      setToastMsg(null);
      setIsBusy(true);
      setUrlInput(cleanUrl);

      try {
        let pushSubscription: PushSubscriptionPayload | null = null;
        try {
          pushSubscription = await ensurePushSubscription(normalizedBaseUrl);
        } catch {
          pushSubscription = null;
        }
        if (pollRunIdRef.current !== runId) return;

        const created = await createDownloadJob(
          normalizedBaseUrl,
          apiKey,
          cleanUrl,
          pushSubscription,
        );
        if (pollRunIdRef.current !== runId) return;

        setActiveJob(created);
        saveActiveJob(created);

        const shouldContinue = await applyJobResult(created, runId);
        if (shouldContinue && pollRunIdRef.current === runId) {
          pollTimerRef.current = window.setTimeout(() => {
            void pollOnce(created.job_id, runId);
          }, 1000);
        }
      } catch (err) {
        if (pollRunIdRef.current !== runId) return;
        setIsBusy(false);
        setErrorMsg(err instanceof Error ? err.message : 'Erreur inconnue.');
      }
    },
    [apiKey, applyJobResult, normalizedBaseUrl, pollOnce, stopPolling],
  );

  useEffect(() => {
    if (autoShareHandledRef.current) return;
    autoShareHandledRef.current = true;

    // Configuration automatique via fragment #invite=<cle> (jamais envoyé au serveur)
    const hash = window.location.hash.replace(/^#/, '');
    if (hash) {
      const hashParams = new URLSearchParams(hash);
      const inviteKey = hashParams.get('invite')?.trim();
      if (inviteKey) {
        localStorage.setItem(STORAGE_API_KEY, inviteKey);
        setApiKey(inviteKey);
        setToastMsg('Clé d’accès configurée.');
        window.history.replaceState({}, '', window.location.pathname + window.location.search);
      }
    }

    const params = new URLSearchParams(window.location.search);
    const jobParam = params.get('job')?.trim();
    if (jobParam) {
      window.history.replaceState({}, '', '/');
      void resumeJob(jobParam);
    } else {
      const candidates = [params.get('url'), params.get('text'), params.get('title')]
        .map((v) => v?.trim() ?? '')
        .filter(Boolean);
      const sharedRaw = candidates.find((v) => extractUrlFromText(v) !== null) ?? candidates[0];
      if (sharedRaw) {
        window.history.replaceState({}, '', '/');
        void startDownload(sharedRaw);
      } else {
        const storedJob = loadActiveJob();
        if (storedJob) {
          if (Date.now() - storedJob.updatedAt <= ACTIVE_JOB_MAX_AGE_MS) {
            setUrlInput((prev) => prev || storedJob.url);
            void resumeJob(storedJob.job_id);
          } else {
            clearActiveJob();
          }
        }
      }
    }

    void verifyServer(normalizedBaseUrl);

    return () => {
      stopPolling();
      verifyRunIdRef.current += 1;
      if (wakingTimerRef.current !== null) {
        window.clearTimeout(wakingTimerRef.current);
        wakingTimerRef.current = null;
      }
    };
  }, [normalizedBaseUrl, resumeJob, startDownload, stopPolling, verifyServer]);

  useEffect(() => {
    const tryResumeActive = () => {
      const current = activeJobRef.current;
      if (!current || !isNonTerminalStatus(current.status)) return;
      const now = Date.now();
      if (lastResumeRef.current.jobId === current.job_id && now - lastResumeRef.current.at < 300) {
        return;
      }
      lastResumeRef.current = { jobId: current.job_id, at: now };
      void resumeJob(current.job_id);
    };

    const onVisibilityChange = () => {
      if (document.visibilityState === 'visible') {
        tryResumeActive();
      }
    };

    const onFocus = () => {
      tryResumeActive();
    };

    document.addEventListener('visibilitychange', onVisibilityChange);
    window.addEventListener('focus', onFocus);
    return () => {
      document.removeEventListener('visibilitychange', onVisibilityChange);
      window.removeEventListener('focus', onFocus);
    };
  }, [resumeJob]);

  useEffect(() => {
    if (!('serviceWorker' in navigator)) return;
    const onSwMessage = (event: MessageEvent<unknown>) => {
      const data = event.data as { type?: unknown; jobId?: unknown } | null;
      if (data && data.type === 'OPEN_JOB' && typeof data.jobId === 'string' && data.jobId) {
        void resumeJob(data.jobId);
      }
    };
    navigator.serviceWorker.addEventListener('message', onSwMessage);
    return () => {
      navigator.serviceWorker.removeEventListener('message', onSwMessage);
    };
  }, [resumeJob]);

  const handlePaste = async () => {
    try {
      const text = await navigator.clipboard.readText();
      if (text) {
        setUrlInput(text);
        setErrorMsg(null);
      }
    } catch {
      setErrorMsg('Impossible de lire le presse-papiers. Colle le lien manuellement.');
    }
  };

  const handleSaveSettings = () => {
    const cleanUrl = backendUrl.trim().replace(/\/+$/, '');
    localStorage.setItem(STORAGE_API_KEY, apiKey.trim());
    localStorage.setItem(STORAGE_BACKEND_URL, cleanUrl);
    setBackendUrl(cleanUrl);
    setShowSettings(false);
    setToastMsg('Paramètres enregistrés.');
    void verifyServer(cleanUrl);
  };

  const handleUpdateYtDlp = async () => {
    setIsUpdatingEngine(true);
    setErrorMsg(null);
    setToastMsg(null);
    try {
      await triggerYtDlpUpdate(normalizedBaseUrl, apiKey);
      setToastMsg('Moteur yt-dlp mis à jour.');
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : 'Échec mise à jour yt-dlp.');
    } finally {
      setIsUpdatingEngine(false);
    }
  };

  const cancelDownload = () => {
    stopPolling();
    clearActiveJob();
    setIsBusy(false);
    setActiveJob(null);
    setToastMsg('Suivi annulé.');
  };

  const clearHistory = () => {
    setHistory([]);
    localStorage.removeItem(STORAGE_HISTORY);
  };

  const statusLabel = (job: JobRecord): string => {
    switch (job.status) {
      case 'queued':
        return 'En file d’attente...';
      case 'downloading':
        return `Téléchargement (${job.platform})...`;
      case 'merging':
        return 'Fusion qualité max (MP4)...';
      case 'ready':
        return 'Terminé';
      case 'error':
        return 'Erreur';
    }
  };

  return (
    <main className="app">
      <header className="header">
        <div className="brand">
          <img src="/icon-192.png" alt="Down" className="brand-logo" />
          <h1>Down</h1>
          <span className="badge">MAX HD</span>
        </div>
        <div className="header-actions">
          <button
            type="button"
            className="icon-btn"
            onClick={() => void handleUpdateYtDlp()}
            disabled={isUpdatingEngine}
          >
            {isUpdatingEngine ? 'MAJ...' : 'MAJ yt-dlp'}
          </button>
          <button
            type="button"
            className="icon-btn"
            onClick={() => setShowSettings((prev) => !prev)}
            title="Paramètres"
          >
            ⚙️
          </button>
        </div>
      </header>

      {serverStatus === 'waking' && (
        <div className="info-box">
          Réveil du serveur Render en cours (peut prendre jusqu’à ~45 s)...
        </div>
      )}

      {serverStatus === 'offline' && (
        <div className="error-box" style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: '10px' }}>
          <span>Serveur hors ligne{serverError ? ` : ${serverError}` : '.'}</span>
          <button
            type="button"
            className="link-btn"
            style={{ color: '#fca5a5', textDecoration: 'underline', whiteSpace: 'nowrap' }}
            onClick={() => void verifyServer(normalizedBaseUrl)}
          >
            Réessayer
          </button>
        </div>
      )}

      {showSettings && (
        <section className="card">
          <label className="field-label">
            Clé secrète (X-API-Key)
            <input
              type="password"
              className="input"
              placeholder="Ta clé API_SECRET du serveur"
              value={apiKey}
              onChange={(e) => setApiKey(e.target.value)}
            />
          </label>
          <label className="field-label">
            URL du serveur (laisser vide si même domaine)
            <input
              type="url"
              className="input"
              placeholder="https://mon-serveur.example.com"
              value={backendUrl}
              onChange={(e) => setBackendUrl(e.target.value)}
            />
          </label>
          <button type="button" className="primary-btn" onClick={handleSaveSettings}>
            Enregistrer
          </button>
        </section>
      )}

      <section className="card">
        <form
          onSubmit={(e) => {
            e.preventDefault();
            if (!isBusy && urlInput.trim()) {
              void startDownload(urlInput);
            }
          }}
          style={{ display: 'flex', flexDirection: 'column', gap: '10px' }}
        >
          <div className="input-row">
            <input
              type="url"
              className="input"
              placeholder="Colle un lien Insta, TikTok, X, Threads, Snap..."
              value={urlInput}
              onChange={(e) => setUrlInput(e.target.value)}
              disabled={isBusy}
            />
            <button type="button" className="secondary-btn" onClick={() => void handlePaste()} disabled={isBusy}>
              Coller
            </button>
          </div>
          <button
            type="submit"
            className="primary-btn"
            disabled={isBusy || !urlInput.trim()}
          >
            {isBusy ? 'Téléchargement en cours...' : 'Télécharger (Qualité max)'}
          </button>
        </form>

        {activeJob && (
          <>
            <div className="status-row">
              <span>{statusLabel(activeJob)}</span>
              <span className="status-pct">{Math.round(activeJob.progress)}%</span>
            </div>
            <div className="progress-track">
              <div
                className={`progress-fill${activeJob.status === 'error' ? ' is-error' : ''}`}
                style={{
                  width:
                    activeJob.status === 'error'
                      ? `${Math.min(100, activeJob.progress)}%`
                      : `${Math.max(4, Math.min(100, activeJob.progress))}%`,
                }}
              />
            </div>
            {isBusy && (
              <button type="button" className="link-btn" onClick={cancelDownload} style={{ alignSelf: 'flex-end' }}>
                Annuler
              </button>
            )}
          </>
        )}

        {toastMsg && <div className="info-box">{toastMsg}</div>}
        {errorMsg && <div className="error-box">{errorMsg}</div>}
      </section>

      <section style={{ display: 'flex', flexDirection: 'column', gap: '10px' }}>
        <div className="section-title">
          <span>Historique ({history.length})</span>
          {history.length > 0 && (
            <button type="button" className="link-btn" onClick={clearHistory}>
              Effacer
            </button>
          )}
        </div>

        {history.length === 0 ? (
          <div className="card empty-hint">
            Partage directement une vidéo depuis Instagram, TikTok, Snapchat, X, Threads ou Pinterest vers <strong>Down</strong>.
          </div>
        ) : (
          <div className="history-list">
            {history.map((item) => (
              <article key={item.id} className="history-item">
                <div className="history-top">
                  <span className="history-title">{item.title}</span>
                  <span className="badge">{item.platform}</span>
                </div>
                <span className="history-meta">
                  {new Date(item.downloadedAt).toLocaleString('fr-FR', {
                    day: '2-digit',
                    month: '2-digit',
                    hour: '2-digit',
                    minute: '2-digit',
                  })}
                </span>
              </article>
            ))}
          </div>
        )}
      </section>
    </main>
  );
}
