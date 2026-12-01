/* Interface language for the web pages.
 *
 * Every user-facing string lives in static/locales/<lang>.js; this file picks
 * the language, looks strings up and fills the markup. Portuguese is the
 * default and the fallback for a key a translation lacks. Loaded as a classic
 * script in <head>, after the locale files, so both the classic page scripts
 * and the ES modules find it on window.irisI18n.
 *
 * Markup: data-i18n="key" sets textContent, data-i18n-html="key" sets
 * innerHTML (only for strings we own), data-i18n-attr="title:key;aria-label:key"
 * sets attributes.
 */
(function () {
  const storageKey = 'iris-lang';
  const fallback = 'pt';
  const strings = window.IRIS_STRINGS || {};
  const supported = Object.keys(strings);
  const htmlLang = { pt: 'pt-BR', en: 'en' };

  function savedLanguage() {
    try {
      return localStorage.getItem(storageKey);
    } catch (_error) {
      return null;
    }
  }

  function pickLanguage() {
    const saved = savedLanguage();
    if (saved && strings[saved]) return saved;
    for (const tag of navigator.languages || [navigator.language || '']) {
      const base = String(tag).toLowerCase().split('-')[0];
      if (strings[base]) return base;
    }
    return fallback;
  }

  const lang = pickLanguage();
  const pluralRules = new Intl.PluralRules(htmlLang[lang] || lang);

  function lookup(key) {
    const own = strings[lang] && strings[lang][key];
    if (own !== undefined) return own;
    const base = strings[fallback] && strings[fallback][key];
    if (base !== undefined) return base;
    if (window.console) console.warn('i18n: missing key', key);
    return key;
  }

  function hasKey(key) {
    return (strings[lang] && strings[lang][key] !== undefined)
      || (strings[fallback] && strings[fallback][key] !== undefined);
  }

  function format(template, params) {
    if (!params) return template;
    return template.replace(/\{(\w+)\}/g, function (whole, name) {
      return Object.prototype.hasOwnProperty.call(params, name) ? String(params[name]) : whole;
    });
  }

  /** The string for ``key``, with {name} placeholders filled from ``params``. */
  function t(key, params) {
    return format(lookup(key), params);
  }

  /** Plural-aware lookup: ``key.one`` / ``key.other``, with {count} filled.
   * Zero reads as plural ("0 itens", "0 items"), though CLDR files 0 under
   * "one" in Portuguese; a ``key.zero`` entry can still say it differently. */
  function tn(key, count, params) {
    const zero = Number(count) === 0;
    const category = zero ? (hasKey(key + '.zero') ? 'zero' : 'other') : pluralRules.select(Number(count));
    const own = strings[lang] && strings[lang][key + '.' + category];
    const chosen = own !== undefined ? key + '.' + category : key + '.other';
    return format(lookup(chosen), Object.assign({ count: count }, params || {}));
  }

  /** Fill the marked elements under ``root`` (the whole page by default). */
  function apply(root) {
    const scope = root || document;
    scope.querySelectorAll('[data-i18n]').forEach(function (el) {
      el.textContent = t(el.dataset.i18n);
    });
    scope.querySelectorAll('[data-i18n-html]').forEach(function (el) {
      el.innerHTML = t(el.dataset.i18nHtml);
    });
    scope.querySelectorAll('[data-i18n-attr]').forEach(function (el) {
      el.dataset.i18nAttr.split(';').forEach(function (pair) {
        const at = pair.indexOf(':');
        if (at > 0) el.setAttribute(pair.slice(0, at).trim(), t(pair.slice(at + 1).trim()));
      });
    });
  }

  /** Remember the choice and reload: every view is rebuilt in the new language. */
  function setLanguage(next) {
    if (!strings[next] || next === lang) return;
    try {
      localStorage.setItem(storageKey, next);
    } catch (_error) {
      /* private mode: the choice lasts this page only */
    }
    window.location.reload();
  }

  /** Locale tag for Intl / toLocale* calls. */
  function locale() {
    return htmlLang[lang] || lang;
  }

  // Pages call irisI18n.apply() inline at the end of <body>, before their own
  // scripts run, so nothing a script writes later is overwritten.
  document.documentElement.lang = locale();
  window.irisI18n = { t: t, tn: tn, apply: apply, lang: lang, locale: locale, setLanguage: setLanguage, supported: supported };
})();
