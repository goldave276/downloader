import type { JobRecord, PushSubscriptionPayload } from './types';

export class ApiError extends Error {
  status: number;

  constructor(status: number, message: string) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
  }
}

const URL_REGEX = /https?:\/\/[^\s<>"']+/i;

export function extractUrlFromText(raw: string): string | null {
  const match = raw.trim().match(URL_REGEX);
  if (!match) return null;
  return match[0].replace(/[.,);!?]+$/, '');
}

function buildHeaders(apiKey: string, includeJson = false): HeadersInit {
  const headers: Record<string, string> = {};
  if (includeJson) {
    headers['Content-Type'] = 'application/json';
  }
  if (apiKey.trim()) {
    headers['X-API-Key'] = apiKey.trim();
  }
  return headers;
}

async function parseError(response: Response): Promise<string> {
  try {
    const data = (await response.json()) as { detail?: string };
    if (typeof data.detail === 'string' && data.detail.trim()) {
      return data.detail;
    }
  } catch {
    // ignore non-JSON body
  }
  return `Erreur serveur (${response.status})`;
}

export async function checkServerHealth(baseUrl: string, timeoutMs = 60_000): Promise<void> {
  const controller = new AbortController();
  const timer = window.setTimeout(() => controller.abort(), timeoutMs);
  try {
    const res = await fetch(`${baseUrl}/api/health`, {
      cache: 'no-store',
      signal: controller.signal,
    });
    if (!res.ok) {
      throw new Error(`Serveur indisponible (${res.status}).`);
    }
  } catch (err) {
    if (err instanceof DOMException && err.name === 'AbortError') {
      throw new Error('Le serveur met trop de temps à répondre (démarrage en cours ou hors ligne).');
    }
    throw err instanceof Error ? err : new Error('Impossible de joindre le serveur.');
  } finally {
    window.clearTimeout(timer);
  }
}

export async function fetchVapidPublicKey(baseUrl: string): Promise<string> {
  const res = await fetch(`${baseUrl}/api/push/vapid-public-key`, {
    cache: 'no-store',
  });
  if (!res.ok) {
    throw new ApiError(res.status, await parseError(res));
  }
  const data = (await res.json()) as
    | {
        publicKey?: unknown;
        public_key?: unknown;
        vapidPublicKey?: unknown;
        key?: unknown;
      }
    | string;
  const key =
    typeof data === 'string'
      ? data
      : typeof data.publicKey === 'string'
        ? data.publicKey
        : typeof data.public_key === 'string'
          ? data.public_key
          : typeof data.vapidPublicKey === 'string'
            ? data.vapidPublicKey
            : typeof data.key === 'string'
              ? data.key
              : '';
  if (!key.trim()) {
    throw new ApiError(res.status, 'Clé publique VAPID invalide.');
  }
  return key.trim();
}

export async function createDownloadJob(
  baseUrl: string,
  apiKey: string,
  url: string,
  pushSubscription?: PushSubscriptionPayload | null,
): Promise<JobRecord> {
  const payload: { url: string; push_subscription?: PushSubscriptionPayload } = { url };
  if (pushSubscription) {
    payload.push_subscription = pushSubscription;
  }
  const res = await fetch(`${baseUrl}/api/jobs`, {
    method: 'POST',
    headers: buildHeaders(apiKey, true),
    body: JSON.stringify(payload),
  });
  if (!res.ok) {
    throw new ApiError(res.status, await parseError(res));
  }
  return (await res.json()) as JobRecord;
}

export async function fetchJobStatus(
  baseUrl: string,
  apiKey: string,
  jobId: string,
): Promise<JobRecord> {
  const res = await fetch(`${baseUrl}/api/jobs/${encodeURIComponent(jobId)}`, {
    headers: buildHeaders(apiKey),
  });
  if (!res.ok) {
    throw new ApiError(res.status, await parseError(res));
  }
  return (await res.json()) as JobRecord;
}

export async function downloadJobFile(
  baseUrl: string,
  apiKey: string,
  jobId: string,
  fallbackFilename: string,
  downloadToken?: string | null,
): Promise<void> {
  if (downloadToken) {
    const directUrl = `${baseUrl}/api/jobs/${encodeURIComponent(jobId)}/file?token=${encodeURIComponent(downloadToken)}`;
    const link = document.createElement('a');
    link.href = directUrl;
    link.download = fallbackFilename;
    document.body.appendChild(link);
    link.click();
    link.remove();
    return;
  }

  const res = await fetch(`${baseUrl}/api/jobs/${encodeURIComponent(jobId)}/file`, {
    headers: buildHeaders(apiKey),
  });
  if (!res.ok) {
    throw new ApiError(res.status, await parseError(res));
  }

  const blob = await res.blob();
  const objectUrl = URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = objectUrl;
  link.download = fallbackFilename;
  document.body.appendChild(link);
  link.click();
  link.remove();
  window.setTimeout(() => URL.revokeObjectURL(objectUrl), 10_000);
}

export async function triggerYtDlpUpdate(baseUrl: string, apiKey: string): Promise<void> {
  const res = await fetch(`${baseUrl}/api/update-ytdlp`, {
    method: 'POST',
    headers: buildHeaders(apiKey),
  });
  if (!res.ok) {
    throw new ApiError(res.status, await parseError(res));
  }
}

