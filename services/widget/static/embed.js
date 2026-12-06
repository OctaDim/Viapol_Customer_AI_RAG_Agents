(() => {
  const script = document.currentScript;
  if (!script || document.querySelector('[data-viapol-widget]')) return;
  const origin = new URL(script.src).origin;
  const host = document.createElement('div');
  host.dataset.viapolWidget = '';
  const root = host.attachShadow({mode: 'open'});
  const style = document.createElement('style');
  style.textContent = `
    :host{all:initial;color-scheme:light}
    [hidden]{display:none!important}
    button,iframe{position:fixed;z-index:2147483000}
    button{
      bottom:max(1rem,env(safe-area-inset-bottom));right:1rem;
      color:#fff;background:#783237;border:2px solid #fff;border-radius:2rem;
      padding:.7rem 1.05rem;font:650 1rem/1.4 system-ui,sans-serif;cursor:pointer;
      box-shadow:0 3px 14px #0003;
    }
    button:focus-visible{outline:3px solid #d7874e;outline-offset:2px}
    iframe{
      width:min(28rem,calc(100vw - 2rem));height:min(42rem,calc(100dvh - 5.5rem));
      bottom:4.5rem;right:1rem;border:1px solid #a6b6a8;border-radius:.8rem;background:#fbf8f0;
      box-shadow:0 4px 18px #0002;
    }
    @media(max-width:40rem){
      iframe{inset:0;width:100vw;height:100dvh;border:0;border-radius:0}
    }
  `;
  const button = document.createElement('button');
  button.type = 'button';
  button.setAttribute('aria-expanded', 'false');
  button.setAttribute('aria-controls', 'viapol-chat');
  const frame = document.createElement('iframe');
  frame.id = 'viapol-chat';
  frame.referrerPolicy = 'origin';
  frame.hidden = true;
  const incoming = new URLSearchParams(location.hash.slice(1)).get('continue');
  let open = false;
  let lang = /^en\b/i.test(script.dataset.lang || document.documentElement.lang) ? 'en' : 'ru';
  let frameReady = false;
  let previousOverflow;
  let previousScroll;
  const inert = new Set();
  const mobile = matchMedia('(max-width:40rem)');

  function updateTitle() {
    button.textContent = lang === 'en' ? (open ? 'Minimize' : 'Find a trip') : (open ? 'Свернуть' : 'Подобрать поездку');
    frame.title = lang === 'en' ? 'Viapol travel assistant' : 'Помощник Виаполя';
  }

  function lockMobilePage(locked) {
    if (locked && previousScroll === undefined) {
      previousOverflow = document.documentElement.style.overflow;
      previousScroll = [window.scrollX, window.scrollY];
      document.documentElement.style.overflow = 'hidden';
      for (const sibling of document.body.children) {
        if (sibling !== host && sibling instanceof HTMLElement && !sibling.inert) {
          sibling.inert = true;
          inert.add(sibling);
        }
      }
    } else if (!locked && previousScroll !== undefined) {
      for (const sibling of inert) sibling.inert = false;
      inert.clear();
      document.documentElement.style.overflow = previousOverflow;
      window.scrollTo(...previousScroll);
      previousScroll = undefined;
    }
    button.hidden = locked;
  }

  function notifyFrame() {
    if (!frameReady) return;
    frame.contentWindow.postMessage({
      type: 'viapol-embed-state',
      open,
      context: script.dataset.program || location.href,
    }, origin);
  }

  function toggle(value) {
    open = value;
    button.setAttribute('aria-expanded', String(open));
    frame.hidden = !open;
    if (open && !frame.getAttribute('src')) {
      // Use the parent origin separately from any official programme URL. The
      // embedded document accepts UI events only from this particular window.
      const url = new URL('/chat', origin);
      url.searchParams.set('parent', location.origin);
      if (incoming) {
        url.hash = new URLSearchParams({continue: incoming});
        history.replaceState(null, '', location.pathname + location.search);
      }
      frame.src = url.href;
    }
    lockMobilePage(open && mobile.matches);
    updateTitle();
    notifyFrame();
    if (!open) button.focus();
  }

  button.addEventListener('click', () => toggle(!open));
  mobile.addEventListener('change', () => lockMobilePage(open && mobile.matches));
  document.addEventListener('keydown', event => {
    if (open && event.key === 'Escape') toggle(false);
  });
  window.addEventListener('message', event => {
    if (event.origin !== origin || event.source !== frame.contentWindow) return;
    if (event.data?.type === 'viapol-ready') {
      frameReady = true;
      notifyFrame();
    } else if (event.data?.type === 'viapol-close') {
      toggle(false);
    } else if (event.data?.type === 'viapol-language' && ['ru', 'en'].includes(event.data.lang)) {
      lang = event.data.lang;
      updateTitle();
    }
  });
  updateTitle();
  root.append(style, frame, button);
  const install = () => {
    document.body.append(host);
    if (incoming) toggle(true);
  };
  if (document.body) install();
  else document.addEventListener('DOMContentLoaded', install, {once: true});
})();
