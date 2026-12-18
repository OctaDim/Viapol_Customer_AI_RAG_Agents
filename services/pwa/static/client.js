export class ApiError extends Error {
  constructor(status) {
    super(`HTTP ${status}`);
    this.status = status;
  }
}

async function response(base, path, token, channel, {data, signal} = {}) {
  const headers = new Headers();
  headers.set('X-Viapol-Channel', channel);
  if (token) headers.set('Authorization', `Bearer ${token}`);
  if (data !== undefined) headers.set('Content-Type', 'application/json');
  const result = await fetch(base + path, {
    method: data === undefined ? 'GET' : 'POST',
    headers,
    body: data === undefined ? undefined : JSON.stringify(data),
    signal,
    cache: 'no-store',
  });
  if (!result.ok) throw new ApiError(result.status);
  return result;
}

export function createClient(base, getToken, channel) {
  return {
    async json(path, data) {
      return (await response(base, path, getToken(), channel, {data})).json();
    },
    async stream(path, signal, eventHandler) {
      const result = await response(base, path, getToken(), channel, {signal});
      const decoder = new TextDecoder();
      let buffer = '';
      for await (const chunk of result.body) {
        buffer += decoder.decode(chunk, {stream: true});
        for (;;) {
          const separator = /\r?\n\r?\n/.exec(buffer);
          if (!separator) break;
          const frame = buffer.slice(0, separator.index);
          buffer = buffer.slice(separator.index + separator[0].length);
          const data = [];
          let event = 'message';
          for (const line of frame.split(/\r?\n/)) {
            if (line.startsWith('event:')) event = line.slice(6).trim();
            if (line.startsWith('data:')) data.push(line.slice(5).replace(/^ /, ''));
          }
          if (data.length) eventHandler(event, JSON.parse(data.join('\n')));
        }
      }
    },
  };
}

export function operationId() {
  const hex = [...crypto.getRandomValues(new Uint8Array(16))]
    .map(x => x.toString(16).padStart(2, '0')).join('');
  return hex.replace(/^(........)(....)(....)(....)(............)$/, '$1-$2-$3-$4-$5');
}

export function pageUrl(value) {
  try {
    const url = new URL(value);
    if (url.protocol === 'https:' && ['viapol.by', 'www.viapol.by'].includes(url.hostname)
        && !url.port && !url.username && !url.password) return url.href;
  } catch {}
  return null;
}

export function formatDate(value, lang) {
  if (!value) return '';
  if (/^\d{4}-\d{2}-\d{2}$/.test(value)) {
    return new Date(`${value}T12:00:00Z`).toLocaleDateString(lang, {timeZone: 'UTC'});
  }
  const date = new Date(value);
  return Number.isNaN(date.valueOf()) ? '' : date.toLocaleString(lang);
}
