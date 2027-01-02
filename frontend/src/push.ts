import { fetchVapidPublicKey } from './api';
import type { PushSubscriptionPayload } from './types';

function urlBase64ToUint8Array(base64String: string): Uint8Array<ArrayBuffer> {
  const padding = '='.repeat((4 - (base64String.length % 4)) % 4);
  const base64 = (base64String + padding).replace(/-/g, '+').replace(/_/g, '/');
  const rawData = window.atob(base64);
  const buffer = new ArrayBuffer(rawData.length);
  const outputArray = new Uint8Array(buffer);
  for (let i = 0; i < rawData.length; i += 1) {
    outputArray[i] = rawData.charCodeAt(i);
  }
  return outputArray;
}

function withTimeout<T>(promise: Promise<T>, timeoutMs: number): Promise<T | null> {
  return new Promise((resolve) => {
    const timer = window.setTimeout(() => resolve(null), timeoutMs);
    promise
      .then((value) => {
        window.clearTimeout(timer);
        resolve(value);
      })
      .catch(() => {
        window.clearTimeout(timer);
        resolve(null);
      });
  });
}

function toSubscriptionPayload(subscription: PushSubscription): PushSubscriptionPayload | null {
  const json = subscription.toJSON();
  const endpoint = json.endpoint;
  const p256dh = json.keys?.p256dh;
  const auth = json.keys?.auth;
  if (!endpoint || !p256dh || !auth) {
    return null;
  }
  return {
    endpoint,
    keys: { p256dh, auth },
  };
}

export async function ensurePushSubscription(
  baseUrl: string,
): Promise<PushSubscriptionPayload | null> {
  if (
    typeof window === 'undefined' ||
    !('serviceWorker' in navigator) ||
    !('PushManager' in window) ||
    !('Notification' in window)
  ) {
    return null;
  }

  try {
    if (Notification.permission === 'default') {
      const permission = await Notification.requestPermission();
      if (permission !== 'granted') {
        return null;
      }
    } else if (Notification.permission !== 'granted') {
      return null;
    }

    const registration = await withTimeout(navigator.serviceWorker.ready, 3_000);
    if (!registration || !registration.pushManager) {
      return null;
    }

    let subscription = await registration.pushManager.getSubscription();
    if (!subscription) {
      const publicKey = await withTimeout(fetchVapidPublicKey(baseUrl), 4_000);
      if (!publicKey) {
        return null;
      }
      const applicationServerKey = urlBase64ToUint8Array(publicKey);
      subscription = await withTimeout(
        registration.pushManager.subscribe({
          userVisibleOnly: true,
          applicationServerKey,
        }),
        5_000,
      );
    }

    if (!subscription) {
      return null;
    }

    return toSubscriptionPayload(subscription);
  } catch {
    return null;
  }
}
