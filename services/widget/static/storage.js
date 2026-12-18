export function browserStore(role) {
  const prefix = `viapol:${role}:`;
  const memory = new Map();
  let persistent = true;

  function read(name, fallback = null) {
    try {
      const raw = persistent ? localStorage.getItem(prefix + name) : memory.get(name);
      return raw == null ? fallback : JSON.parse(raw);
    } catch (error) {
      if (!(error instanceof SyntaxError)) persistent = false;
      return fallback;
    }
  }

  function write(name, value) {
    const raw = JSON.stringify(value);
    memory.set(name, raw);
    if (persistent) {
      try { localStorage.setItem(prefix + name, raw); }
      catch { persistent = false; }
    }
  }

  function patch(name, id, value) {
    const entries = read(name, {});
    if (value === undefined) delete entries[id];
    else entries[id] = value;
    write(name, entries);
  }

  // Preserve the one anonymous session created by the previous web clients.
  try {
    for (const name of ['drafts', 'receipts', 'seen']) localStorage.removeItem(prefix + name);
    if (!localStorage.getItem(prefix + 'session-migrated')) {
      const session = localStorage.getItem('session');
      if (!read('token') && session) write('token', session);
      if (!read('lang') && localStorage.getItem('lang')) write('lang', localStorage.getItem('lang'));
      write('session-migrated', true);
    }
  } catch { persistent = false; }

  return {read, write, patch, get persistent() { return persistent; }};
}
