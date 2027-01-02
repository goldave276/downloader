self.addEventListener('push', (event) => {
  let data = {};
  if (event.data) {
    try {
      data = event.data.json();
    } catch {
      data = { body: event.data.text() };
    }
  }

  const title = data.title || 'Down';
  const options = {
    body: data.body || 'Téléchargement terminé',
    icon: '/icon-192.png',
    badge: '/icon-192.png',
    tag: data.jobId ? 'down-job-' + data.jobId : 'down-job',
    data: {
      url: data.url || '/',
      jobId: data.jobId || null,
    },
  };

  event.waitUntil(self.registration.showNotification(title, options));
});

self.addEventListener('notificationclick', (event) => {
  event.notification.close();
  const data = event.notification.data || {};
  const targetUrl = data.url || '/';
  const jobId = data.jobId || null;

  event.waitUntil(
    self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then(async (windowClients) => {
      if (windowClients.length > 0) {
        const client = windowClients.find((c) => c.focused) || windowClients[0];
        if (typeof client.focus === 'function') {
          try {
            await client.focus();
          } catch {
            // Ignore focus error on platforms that restrict programmatic focus
          }
        }
        client.postMessage({ type: 'OPEN_JOB', jobId });
        return;
      }
      if (self.clients.openWindow) {
        await self.clients.openWindow(targetUrl);
      }
    }),
  );
});
