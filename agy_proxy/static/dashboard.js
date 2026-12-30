
// === Performance Helpers: Lazy Partial Fetching & Main-Thread Yielding ===
const _yieldToMain = () => (typeof scheduler !== 'undefined' && typeof scheduler.yield === 'function')
  ? scheduler.yield()
  : new Promise(r => setTimeout(r, 0));

const _LAZY_MODAL_IDS = new Set([
  'modelPickerModal', 'addAccountModal', 'testResultModal', 'renameModal',
  'addModelModal', 'manageApiKeysModal', 'activateSessionModal',
  'modelsQuotaModal', 'updateModal', 'trafficDetailModal', 'addFallbackRuleModal'
]);

const _origGetElById = document.getElementById.bind(document);
let _skipLazyMount = false;
let _modalsPartialPromise = null;
let _modalsPartialLoaded = false;
const _tabPartialPromises = new Map();

function _ensureModalsLoaded() {
  if (_modalsPartialLoaded) return Promise.resolve(true);
  if (_modalsPartialPromise) return _modalsPartialPromise;
  _modalsPartialPromise = fetch('/static/partials/modals.html?v=4')
    .then(r => (r.ok ? r.text() : ''))
    .then(html => {
      if (!html) return false;
      const tmp = document.createElement('div');
      tmp.innerHTML = html;
      const tpls = Array.from(tmp.querySelectorAll('template'));
      for (const tpl of tpls) {
        const modalId = tpl.id.replace(/^tpl-modal-/, '');
        if (!_origGetElById(modalId) && tpl.content) {
          document.body.appendChild(tpl.content.cloneNode(true));
        }
      }
      _modalsPartialLoaded = true;
      return true;
    })
    .catch(() => false);
  return _modalsPartialPromise;
}

function mountLazyModal(id) {
  let el = _origGetElById(id);
  if (el) return el;
  const tpl = _origGetElById('tpl-modal-' + id);
  if (!tpl || !tpl.content) return null;
  document.body.appendChild(tpl.content.cloneNode(true));
  tpl.remove();
  return _origGetElById(id);
}

async function mountLazyTab(tabId) {
  if (tabId === 'accounts') return _origGetElById('tabContent-accounts');
  let el = _origGetElById('tabContent-' + tabId);
  if (el) {
    el.dataset.mounted = '1';
    return el;
  }
  const tpl = _origGetElById('tpl-tab-' + tabId);
  if (tpl && tpl.content) {
    tpl.replaceWith(tpl.content.cloneNode(true));
    el = _origGetElById('tabContent-' + tabId);
    if (el) el.dataset.mounted = '1';
    return el;
  }
  if (!_tabPartialPromises.has(tabId)) {
    _tabPartialPromises.set(
      tabId,
      fetch('/static/partials/tab-' + encodeURIComponent(tabId) + '.html?v=7')
        .then(r => (r.ok ? r.text() : ''))
        .catch(() => '')
    );
  }
  const html = await _tabPartialPromises.get(tabId);
  el = _origGetElById('tabContent-' + tabId);
  if (el) return el;
  if (!html) return null;
  const host = _origGetElById('lazyTabsHost') || document.querySelector('main');
  if (!host) return null;
  const wrap = document.createElement('div');
  wrap.innerHTML = html;
  while (wrap.firstChild) host.appendChild(wrap.firstChild);
  el = _origGetElById('tabContent-' + tabId);
  if (el) el.dataset.mounted = '1';
  return el;
}

// Intercept getElementById only for unmounted lazy modals
document.getElementById = function(id) {
  const el = _origGetElById(id);
  if (el || _skipLazyMount) return el;
  if (_LAZY_MODAL_IDS.has(id)) {
    return mountLazyModal(id);
  }
  return null;
};

// Local SVG-mask icons (/static/icons.css) completely replace Font Awesome CDN (0 external font downloads)
function ensureFontAwesomeLoaded() { /* no-op: local icons.css active */ }

    let messagesHistory = [];
    let isGenerating = false;
    let currentOAuthState = null;
    let currentOAuthVerifier = null;
    let currentOAuthUrl = null;
    let currentOAuthStartedAt = 0;
    let currentOAuthGcpTos = false;
    let rawAccountsData = [];
    let rawProvidersData = [];
    let rawRoutingSettings = { enable_external_failover: false, fallback_model: null, enable_model_fallback: false, model_fallback_target: 'gemini-4-hydrogen-high', model_fallbacks: {} };
    let currentAccountView = 'grid';
    let currentCompanyFilter = 'all';
    let currentMethodFilter = 'all';
    let currentAccountFilter = 'all'; // kept in sync for backwards compatibility
    let currentModelCompanyFilter = 'all';
    let currentModelPickerCompany = 'all';
    let collapsedSections = new Set(); // tracks which company section IDs are collapsed
    const selectedBatchAccountIds = new Set();
    let cliActiveAccountId = null;           // account_id currently active in AGY CLI
    let standaloneActiveAccountId = null;    // account_id currently active in AGY Hub (Standalone)
    let ideActiveAccountId = null;           // account_id currently active in AGY IDE
    let cliActiveInfo = { cli: null, ide: null, standalone: null };
    let targetActivateAccountId = null;

    function escapeHtml(value) {
      return String(value ?? '')
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
    }

    function debounce(fn, delayMs = 120) {
      let timerId = null;
      return (...args) => {
        if (timerId) clearTimeout(timerId);
        timerId = setTimeout(() => {
          timerId = null;
          fn(...args);
        }, delayMs);
      };
    }

    async function safeReadJsonResponse(res) {
      const rawText = await res.text();
      if (!rawText) return {};
      try {
        return JSON.parse(rawText);
      } catch (_) {
        return { detail: rawText };
      }
    }

    document.addEventListener('keydown', (e) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
        e.preventDefault();
        if (typeof currentActiveTab !== 'undefined' && currentActiveTab !== 'accounts') {
          switchTab('accounts');
        }
        const searchEl = document.getElementById('accountSearchInput');
        if (searchEl) {
          searchEl.focus();
          searchEl.select();
        }
        return;
      }
      if (e.key === 'Escape') {
        if (typeof closeCompanyModeMenu === 'function') closeCompanyModeMenu();
        const modalClosers = [
          ['modelPickerModal', () => closeModelPickerModal()],
          ['addAccountModal', () => closeAddAccountModal()],
          ['testResultModal', () => closeTestResultModal()],
          ['renameModal', () => closeRenameModal()],
          ['activateSessionModal', () => closeActivateSessionModal()],
          ['modelsQuotaModal', () => closeQuotaModal()],
          ['updateModal', () => closeUpdateModal()],
          ['trafficDetailModal', () => closeTrafficDetailModal()],
        ];
        for (const [id, closeFn] of modalClosers) {
          const el = _origGetElById(id);
          if (el && !el.classList.contains('hidden')) {
            closeFn();
          }
        }
      }
    });

    function classifyProviderCompany(p) {
      const id = (p?.id || '').toLowerCase();
      const ptype = (p?.provider_type || '').toLowerCase();
      if (id.includes('gemini') || ptype.includes('gemini')) return 'google';
      if (id.includes('anthropic') || ptype.includes('anthropic') || id.includes('claude-web') || ptype.includes('claude_web')) return 'anthropic';
      if ((id.includes('openai') && !id.includes('openrouter')) || id.includes('chatgpt') || ptype.includes('chatgpt_web')) return 'openai';
      if (id.includes('deepseek') || ptype.includes('deepseek')) return 'deepseek';
      if (id.includes('mistral') || ptype.includes('mistral')) return 'mistral';
      if (id.includes('ollama') || id.includes('lmstudio') || id.includes('local') || ptype === 'ollama') return 'local';
      return 'gateways';
    }

    function classifyProviderMethod(p) {
      const id = (p?.id || '').toLowerCase();
      const ptype = (p?.provider_type || '').toLowerCase();
      if (ptype.includes('web') || ptype.includes('guest') || id.includes('deepseek-web') || id.includes('chatgpt-web') || id.includes('gemini-web') || id.includes('claude-web')) return 'web';
      const company = classifyProviderCompany(p);
      if (company === 'local') return 'local';
      return 'apikey';
    }

    function setAccountView(mode) {
      currentAccountView = mode;
      const activeCls = 'px-2.5 py-1 rounded-lg font-semibold text-white bg-indigo-600 shadow transition flex items-center space-x-1';
      const inactiveCls = 'px-2.5 py-1 rounded-lg font-medium text-slate-400 hover:text-white transition flex items-center space-x-1';
      const pairs = [
        [document.getElementById('viewBtnGrid'), document.getElementById('viewBtnTable')],
        [document.getElementById('mViewBtnGrid'), document.getElementById('mViewBtnTable')],
      ];
      pairs.forEach(([gridBtn, tableBtn]) => {
        if (gridBtn) gridBtn.className = mode === 'grid' ? activeCls : inactiveCls;
        if (tableBtn) tableBtn.className = mode === 'table' ? activeCls : inactiveCls;
      });
      renderAccounts();
    }

    const debouncedRenderAccounts = debounce(() => renderAccounts(), 120);

    function onAccountSearchInput(val) {
      const clearBtn = document.getElementById('clearAccountSearchBtn');
      if (clearBtn) {
        if (val && val.trim().length > 0) clearBtn.classList.remove('hidden');
        else clearBtn.classList.add('hidden');
      }
      debouncedRenderAccounts();
    }

    function clearAccountSearch() {
      const input = document.getElementById('accountSearchInput');
      if (input) input.value = '';
      const clearBtn = document.getElementById('clearAccountSearchBtn');
      if (clearBtn) clearBtn.classList.add('hidden');
      renderAccounts();
    }

    let openModeMenuCompany = null;

    const MODE_META = {
      all: { label: 'All', short: 'All', icon: 'fa-solid fa-border-all text-slate-300' },
      oauth: { label: 'OAuth', short: 'OAuth', icon: 'fa-solid fa-shield-halved text-indigo-400' },
      web: { label: 'Web', short: 'Web', icon: 'fa-solid fa-globe text-teal-400' },
      apikey: { label: 'API Keys', short: 'API Keys', icon: 'fa-solid fa-key text-amber-400' },
      local: { label: 'Local Server', short: 'Local', icon: 'fa-solid fa-server text-emerald-400' },
      exhausted: { label: '0% Quota', short: '0% Quota', icon: 'fa-solid fa-battery-empty text-rose-400' },
    };

    function computeCompanyModeCounts(company) {
      const counts = { all: 0, oauth: 0, web: 0, apikey: 0, local: 0, exhausted: 0 };
      if (company === 'all' || company === 'google') {
        (rawAccountsData || []).forEach(acc => {
          counts.all++;
          if (acc.auth_method === 'gemini_web') counts.web++;
          else if (acc.auth_method === 'api_key') counts.apikey++;
          else {
            counts.oauth++;
            const q = acc.quota_details || {};
            const gQ = q.gemini || { percent: 100, fraction: 1.0 };
            const cQ = q['3p'] || q.claude || { percent: 100, fraction: 1.0 };
            const gPct = Math.round(gQ.percent ?? (gQ.fraction * 100));
            const cPct = Math.round(cQ.percent ?? (cQ.fraction * 100));
            if (gPct <= 0 && cPct <= 0) counts.exhausted++;
          }
        });
      }
      (rawProvidersData || []).forEach(p => {
        const comp = classifyProviderCompany(p);
        if (company !== 'all' && comp !== company) return;
        const m = classifyProviderMethod(p);
        counts.all++;
        if (m === 'web') counts.web++;
        else if (m === 'local') counts.local++;
        else counts.apikey++;
      });
      return counts;
    }

    function getAllowedModesForCompany(company, counts = null) {
      const c = counts || computeCompanyModeCounts(company);
      const modesByCompany = {
        all: ['all', 'oauth', 'web', 'apikey', 'local'],
        google: ['all', 'oauth', 'web', 'apikey'],
        openai: ['all', 'web', 'apikey'],
        anthropic: c.web > 0 ? ['all', 'web', 'apikey'] : ['all', 'apikey'],
        deepseek: ['all', 'web', 'apikey'],
        local: ['all', 'local'],
        gateways: ['all', 'apikey'],
      };
      const allowed = [...(modesByCompany[company] || ['all'])];
      if ((company === 'all' || company === 'google') && c.exhausted > 0) {
        allowed.push('exhausted');
      }
      return allowed;
    }

    function updateCompanyPillStyles() {
      const activeStyles = {
        all: 'bg-indigo-600/30 text-indigo-200 border-indigo-500/50 shadow-[0_0_12px_rgba(99,102,241,0.25)]',
        google: 'bg-blue-600/30 text-blue-200 border-blue-500/50 shadow-[0_0_12px_rgba(59,130,246,0.3)]',
        openai: 'bg-emerald-600/30 text-emerald-200 border-emerald-500/50 shadow-[0_0_12px_rgba(16,185,129,0.3)]',
        anthropic: 'bg-amber-600/30 text-amber-200 border-amber-500/50 shadow-[0_0_12px_rgba(245,158,11,0.3)]',
        deepseek: 'bg-cyan-600/30 text-cyan-200 border-cyan-500/50 shadow-[0_0_12px_rgba(6,182,212,0.3)]',
        local: 'bg-teal-600/30 text-teal-200 border-teal-500/50 shadow-[0_0_12px_rgba(20,184,166,0.3)]',
        gateways: 'bg-purple-600/30 text-purple-200 border-purple-500/50 shadow-[0_0_12px_rgba(168,85,247,0.3)]',
      };
      const hoverStyles = {
        all: 'hover:text-white',
        google: 'hover:text-blue-400',
        openai: 'hover:text-emerald-400',
        anthropic: 'hover:text-amber-400',
        deepseek: 'hover:text-cyan-400',
        local: 'hover:text-teal-400',
        gateways: 'hover:text-purple-400',
      };
      document.querySelectorAll('#companyFilterTrack .company-filter-btn').forEach(btn => {
        const comp = btn.dataset.company || 'all';
        const isActive = comp === currentCompanyFilter;
        const countBadge = btn.querySelector('.company-count');

        btn.className = isActive
          ? `company-filter-btn px-3 py-1.5 rounded-full text-xs font-medium ${activeStyles[comp] || activeStyles.all} border transition-all flex items-center gap-1.5 shrink-0 active:scale-95`
          : `company-filter-btn px-3 py-1.5 rounded-full text-xs font-medium text-slate-400 bg-white/[0.03] border border-white/[0.06] ${hoverStyles[comp] || 'hover:text-white'} hover:bg-white/[0.06] hover:border-white/[0.12] transition-all flex items-center gap-1.5 shrink-0 active:scale-95`;

        if (countBadge) {
          countBadge.className = isActive
            ? 'company-count px-1.5 py-0.5 bg-white/20 rounded-full text-[10px] font-mono text-white font-bold'
            : 'company-count px-1.5 py-0.5 bg-white/[0.06] rounded-full text-[10px] font-mono text-slate-300 font-bold';
        }
      });
    }

    function renderMethodFilterPills() {
      const track = document.getElementById('availableModeFilterTrack');
      if (!track) return;
      const counts = computeCompanyModeCounts(currentCompanyFilter);
      const allowed = getAllowedModesForCompany(currentCompanyFilter, counts);
      if (!allowed.includes(currentMethodFilter)) {
        currentMethodFilter = 'all';
      }

      const modeDefs = {
        all: { label: 'All', icon: 'fa-solid fa-table-cells-large text-[10px]' },
        oauth: { label: 'OAuth', icon: 'fa-solid fa-shield-halved text-indigo-400 text-[10px]' },
        web: { label: 'Web', icon: 'fa-solid fa-globe text-teal-400 text-[10px]' },
        apikey: { label: 'API Keys', icon: 'fa-solid fa-key text-amber-400 text-[10px]' },
        local: { label: 'Local Server', icon: 'fa-solid fa-server text-teal-400 text-[10px]' },
        exhausted: { label: '0% Quota', icon: 'fa-solid fa-battery-empty text-rose-400 text-[10px]' },
      };

      let html = `<span class="text-[10px] font-mono uppercase tracking-wider text-slate-500 mr-1 shrink-0 font-semibold hidden sm:inline">AVAILABLE</span>`;
      allowed.forEach(m => {
        const def = modeDefs[m] || { label: m, icon: '' };
        const cnt = counts[m] !== undefined ? counts[m] : 0;
        const isActive = currentMethodFilter === m;
        let activeCls = isActive
          ? 'bg-slate-700/80 text-white border-slate-400 shadow-[0_0_10px_rgba(255,255,255,0.15)] ring-1 ring-white/20'
          : 'text-slate-400 bg-white/[0.03] border-white/[0.06] hover:text-white hover:bg-white/[0.06] hover:border-white/[0.12]';

        if (m === 'exhausted') {
          activeCls = isActive
            ? 'bg-rose-600/30 text-rose-200 border-rose-500/60 shadow-[0_0_10px_rgba(244,63,94,0.25)] ring-1 ring-rose-500/30'
            : 'text-rose-400/80 bg-rose-500/[0.05] border-rose-500/20 hover:text-rose-300 hover:bg-rose-500/[0.1]';
        }

        html += `
          <button type="button" onclick="setMethodFilter('${m}')" data-method="${m}" class="method-filter-btn px-2.5 py-1 rounded-full text-xs font-medium border transition-all flex items-center gap-1.5 shrink-0 active:scale-95 ${activeCls}">
            <i class="${def.icon}"></i>
            <span>${def.label}</span>
            <span class="px-1.5 py-0.5 rounded-full text-[10px] font-mono font-bold ${isActive ? (m === 'exhausted' ? 'bg-rose-500/30 text-white' : 'bg-white/25 text-white') : (m === 'exhausted' ? 'bg-rose-500/15 text-rose-300' : 'bg-white/[0.06] text-slate-300')}">${cnt}</span>
          </button>
        `;
      });

      track.innerHTML = html;
      updateCompanyPillStyles();
    }

    function closeCompanyModeMenu() {
      const menu = document.getElementById('companyModeDropdown');
      if (menu) menu.classList.add('hidden');
      openModeMenuCompany = null;
    }

    function onCompanyPillClick(company, event) {
      if (event) event.stopPropagation();
      setCompanyFilter(company);
    }

    function toggleCompanyModeMenu(company, event) {
      if (event) event.stopPropagation();
      const menu = document.getElementById('companyModeDropdown');
      if (!menu) return;

      if (openModeMenuCompany === company && !menu.classList.contains('hidden')) {
        closeCompanyModeMenu();
        return;
      }

      const pill = document.querySelector(`.company-filter-btn[data-company="${company}"]`);
      if (!pill) return;

      const counts = computeCompanyModeCounts(company);
      const allowed = getAllowedModesForCompany(company, counts);
      const companyNames = {
        google: 'Google',
        openai: 'OpenAI & ChatGPT',
        anthropic: 'Anthropic Claude',
        deepseek: 'DeepSeek',
        local: 'Local AI',
        gateways: 'Cloud Gateways',
      };

      let html = `<div class="px-2.5 py-1.5 text-[10px] font-mono uppercase tracking-wider text-slate-400 border-b border-white/[0.07] mb-1 flex items-center justify-between">
        <span>${escapeHtml(companyNames[company] || company)}</span>
        <span class="text-slate-500">${counts.all}</span>
      </div>`;

      allowed.forEach(m => {
        const meta = MODE_META[m] || MODE_META.all;
        const cnt = counts[m] || 0;
        const isSelected = currentCompanyFilter === company && currentMethodFilter === m;
        html += `<button type="button" onclick="selectCompanyMode('${escapeHtml(company)}', '${escapeHtml(m)}')" class="w-full px-2.5 py-1.5 rounded-xl text-xs flex items-center justify-between gap-3 transition ${isSelected ? 'bg-indigo-600/25 text-white font-semibold border border-indigo-500/40' : 'text-slate-300 hover:text-white hover:bg-white/[0.06] border border-transparent'}">
          <span class="flex items-center gap-2">
            <i class="${meta.icon} text-[10px] w-3.5 text-center"></i>
            <span>${meta.label}</span>
          </span>
          <span class="flex items-center gap-1.5">
            <span class="px-1.5 py-0.5 rounded-full bg-white/[0.07] text-[10px] font-mono text-slate-300">${cnt}</span>
            ${isSelected ? '<i class="fa-solid fa-check text-[10px] text-indigo-400"></i>' : ''}
          </span>
        </button>`;
      });

      const rect = pill.getBoundingClientRect();
      menu.innerHTML = html;
      openModeMenuCompany = company;

      const menuWidth = 215;
      const left = Math.min(Math.max(8, rect.left), window.innerWidth - menuWidth - 8);
      const top = rect.bottom + 6;
      menu.style.left = `${left}px`;
      menu.style.top = `${top}px`;
      menu.classList.remove('hidden');

      updateCompanyPillStyles();
    }

    function selectCompanyMode(company, mode) {
      currentCompanyFilter = company || 'all';
      currentMethodFilter = mode || 'all';
      currentAccountFilter = currentMethodFilter === 'all' ? currentCompanyFilter : currentMethodFilter;
      closeCompanyModeMenu();
      renderAccounts();
    }

    function setCompanyFilter(company) {
      currentCompanyFilter = company || 'all';
      currentMethodFilter = 'all'; // Always default to All inside company as requested
      currentAccountFilter = currentCompanyFilter;
      closeCompanyModeMenu();
      renderAccounts();
    }

    function setMethodFilter(method) {
      currentMethodFilter = method || 'all';
      currentAccountFilter = currentMethodFilter === 'all' ? currentCompanyFilter : currentMethodFilter;
      closeCompanyModeMenu();
      renderAccounts();
    }

    function setAccountFilter(filter) {
      const companies = ['google', 'openai', 'anthropic', 'deepseek', 'local', 'gateways'];
      if (filter === 'all') {
        setCompanyFilter('all');
      } else if (companies.includes(filter)) {
        setCompanyFilter(filter);
      } else if (filter === 'external') {
        setCompanyFilter('gateways');
      } else {
        setMethodFilter(filter);
      }
    }

    document.addEventListener('click', (e) => {
      if (!openModeMenuCompany) return;
      const menu = document.getElementById('companyModeDropdown');
      const track = document.getElementById('companyFilterTrack');
      if (menu && !menu.contains(e.target) && (!track || !track.contains(e.target))) {
        closeCompanyModeMenu();
      }
    });
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && openModeMenuCompany) closeCompanyModeMenu();
    });
    window.addEventListener('resize', () => {
      if (openModeMenuCompany) closeCompanyModeMenu();
    });

    function getAccountInitials(acc) {
      const name = (acc.name || acc.email || 'User').trim();
      const parts = name.split(/\s+/).filter(Boolean);
      if (parts.length >= 2) {
        return (parts[0][0] + parts[1][0]).toUpperCase();
      }
      return (name.slice(0, 2) || 'U').toUpperCase();
    }

    function getAccountGradient(acc) {
      const gradients = [
        'from-indigo-600 to-purple-600',
        'from-blue-600 to-cyan-600',
        'from-emerald-600 to-teal-600',
        'from-violet-600 to-fuchsia-600',
        'from-amber-600 to-orange-600',
        'from-rose-600 to-pink-600',
      ];
      const str = acc.name || acc.email || acc.account_id || '';
      let hash = 0;
      for (let i = 0; i < str.length; i++) {
        hash = (hash << 5) - hash + str.charCodeAt(i);
        hash |= 0;
      }
      return gradients[Math.abs(hash) % gradients.length];
    }

    function renderAvatar(acc, sizeClass = 'w-8 h-8 sm:w-9 sm:h-9', textClass = 'text-xs') {
      if (acc.auth_method === 'gemini_web') {
        const isGuest = acc.is_guest || (acc.account_id && acc.account_id.startsWith('gw_guest'));
        if (isGuest) {
          return `
            <div class="${sizeClass} rounded-xl bg-blue-500/15 border border-blue-500/30 flex items-center justify-center text-blue-400 shrink-0 shadow-sm" title="Gemini Web (Zero-Auth Guest · Flash-Lite)">
              <i class="fa-solid fa-bolt ${textClass}"></i>
            </div>
          `;
        }
        return `
          <div class="${sizeClass} rounded-xl bg-teal-500/15 border border-teal-500/30 flex items-center justify-center text-teal-400 shrink-0 shadow-sm" title="Gemini Web (Browser Session)">
            <i class="fa-solid fa-globe ${textClass}"></i>
          </div>
        `;
      }
      if (acc.auth_method === 'api_key') {
        return `
          <div class="${sizeClass} rounded-xl bg-amber-500/15 border border-amber-500/30 flex items-center justify-center text-amber-400 shrink-0 shadow-sm" title="Google AI Studio Key">
            <i class="fa-solid fa-key ${textClass}"></i>
          </div>
        `;
      }
      const initials = getAccountInitials(acc);
      const gradient = getAccountGradient(acc);
      if (acc.picture) {
        return `
          <div class="relative ${sizeClass} rounded-full overflow-hidden shrink-0 flex items-center justify-center bg-gradient-to-br ${gradient} text-white font-bold ${textClass} border border-white/10 shadow-sm">
            <span>${initials}</span>
            <img src="${acc.picture}" alt="" width="36" height="36" loading="lazy" decoding="async" referrerpolicy="no-referrer" class="absolute inset-0 w-full h-full object-cover rounded-full" onerror="this.remove()">
          </div>
        `;
      }
      return `
        <div class="${sizeClass} rounded-full bg-gradient-to-br ${gradient} text-white font-bold ${textClass} flex items-center justify-center border border-white/10 shrink-0 shadow-sm">
          ${initials}
        </div>
      `;
    }

    function onAvatarLoad(img) {
      if (!img) return;
      img.classList.remove('opacity-0');
      img.classList.add('opacity-100');
    }

    let _markdownLibsPromise = null;
    function ensureMarkdownLibs() {
      if (typeof marked !== 'undefined' && typeof katex !== 'undefined') {
        return Promise.resolve();
      }
      if (_markdownLibsPromise) return _markdownLibsPromise;
      const loadScript = (src) => new Promise((res) => {
        const s = document.createElement('script');
        s.src = src;
        s.async = true;
        s.onload = () => res();
        s.onerror = () => res();
        document.head.appendChild(s);
      });
      const loadCss = (href) => {
        const l = document.createElement('link');
        l.rel = 'stylesheet';
        l.href = href;
        document.head.appendChild(l);
      };
      loadCss('https://cdn.jsdelivr.net/npm/katex@0.16.9/dist/katex.min.css');
      _markdownLibsPromise = Promise.all([
        loadScript('https://cdn.jsdelivr.net/npm/marked/marked.min.js'),
        loadScript('https://cdn.jsdelivr.net/npm/katex@0.16.9/dist/katex.min.js'),
      ]);
      return _markdownLibsPromise;
    }

    function formatMarkdownAndMath(text) {
      if (!text) return '';
      if (typeof marked === 'undefined') {
        ensureMarkdownLibs();
        return String(text)
          .replace(/&/g, '&amp;')
          .replace(/</g, '&lt;')
          .replace(/>/g, '&gt;')
          .replace(/\n/g, '<br>');
      }
      let rendered = marked.parse(text);
      if (typeof katex !== 'undefined') {
        rendered = rendered.replace(/\$\$([\s\S]+?)\$\$/g, (match, expr) => {
          try {
            return `<div class="my-2 overflow-x-auto text-indigo-300 font-mono py-1">${katex.renderToString(expr.trim(), { displayMode: true, throwOnError: false })}</div>`;
          } catch (e) { return match; }
        });
        rendered = rendered.replace(/\$([^\$\n]+?)\$/g, (match, expr) => {
          if (/^\s*[\d,.]+\s*$/.test(expr)) return match;
          try {
            return katex.renderToString(expr.trim(), { displayMode: false, throwOnError: false });
          } catch (e) { return match; }
        });
      } else {
        rendered = rendered.replace(/\$([^\$\n]+?)\$/g, (match, expr) => {
          if (/^\s*[\d,.]+\s*$/.test(expr)) return match;
          let clean = expr.replace(/\\times/g, '×').replace(/\\cdot/g, '·').replace(/_([0-9a-zA-Z]+)/g, '<sub>$1</sub>');
          return `<code class="bg-slate-800 text-indigo-300 px-1 py-0.5 rounded font-mono text-[11px]">${clean}</code>`;
        });
      }
      return rendered;
    }

    function formatResetTime(isoStr) {
      if (!isoStr) return '';
      try {
        const resetDate = new Date(isoStr);
        const now = new Date();
        const diffMs = resetDate - now;
        if (diffMs <= 0) return 'Ready';

        const diffMins = Math.floor(diffMs / 60000);
        const diffHours = Math.floor(diffMins / 60);
        const diffDays = Math.floor(diffHours / 24);

        if (diffDays > 0) {
          const remHours = diffHours % 24;
          return remHours > 0 ? `${diffDays}d ${remHours}h` : `${diffDays}d`;
        } else if (diffHours > 0) {
          const remMins = diffMins % 60;
          return remMins > 0 ? `${diffHours}h ${remMins}m` : `${diffHours}h`;
        } else {
          return `${Math.max(1, diffMins)}m`;
        }
      } catch (e) {
        return '';
      }
    }

    function formatResetBadge(isoStr, pct, windowPrefix = '') {
      if (!isoStr) {
        return (pct !== undefined && pct >= 99) ? '100% available' : 'Active';
      }
      try {
        const resetDate = new Date(isoStr);
        const now = new Date();
        const diffMs = resetDate - now;
        if (diffMs <= 0) return 'Ready';

        const timeStr = formatResetTime(isoStr);
        if (pct !== undefined && pct <= 0) {
          return `⚠️ ${windowPrefix ? windowPrefix + ' in ' : ''}${timeStr}`;
        }
        return `${windowPrefix ? windowPrefix + ' in ' : ''}${timeStr}`;
      } catch (e) {
        return (pct !== undefined && pct >= 99) ? '100% available' : 'Active';
      }
    }

    // Floating Toast Notification System
    function showToast(message, type = 'info') {
      const container = document.getElementById('toastContainer');
      if (!container) return;
      const toast = document.createElement('div');
      toast.className = `pointer-events-auto px-4 py-2.5 rounded-xl text-xs font-semibold shadow-xl border  transition-all duration-300 transform translate-y-2 opacity-0 flex items-center space-x-2 ${
        type === 'success' ? 'bg-emerald-950/90 text-emerald-300 border-emerald-500/40' :
        type === 'error' ? 'bg-red-950/90 text-red-300 border-red-500/40' :
        'bg-slate-900/95 text-slate-200 border-slate-700/80'
      }`;
      const icon = type === 'success' ? 'fa-circle-check text-emerald-400' :
                   type === 'error' ? 'fa-circle-xmark text-red-400' :
                   'fa-circle-info text-indigo-400';
      toast.innerHTML = `<i class="fa-solid ${icon}"></i><span>${message}</span>`;
      container.appendChild(toast);
      requestAnimationFrame(() => {
        toast.classList.remove('translate-y-2', 'opacity-0');
      });
      setTimeout(() => {
        toast.classList.add('opacity-0', 'translate-y-2');
        setTimeout(() => toast.remove(), 300);
      }, 2800);
    }

    // Robust, foolproof clipboard copying (works over HTTP, HTTPS, localhost, LAN)
    function fallbackCopyText(text) {
      return new Promise((resolve, reject) => {
        try {
          const textArea = document.createElement('textarea');
          textArea.value = text;
          textArea.style.position = 'fixed';
          textArea.style.left = '-9999px';
          textArea.style.top = '0';
          textArea.style.opacity = '0';
          document.body.appendChild(textArea);
          textArea.focus();
          textArea.select();
          const successful = document.execCommand('copy');
          document.body.removeChild(textArea);
          if (successful) {
            resolve();
          } else {
            reject(new Error('execCommand copy returned false'));
          }
        } catch (err) {
          reject(err);
        }
      });
    }

    async function copyToClipboard(text) {
      if (navigator.clipboard && window.isSecureContext) {
        try {
          await navigator.clipboard.writeText(text);
          return true;
        } catch (err) {
          // Modern clipboard failed, fall back
        }
      }
      return fallbackCopyText(text);
    }

    // Unified Snippet & Command Copying
    async function copySnippet(param, btn) {
      let text = '';
      let name = 'Snippet';

      const origin = window.location.origin;
      if (param === 'claude') {
        text = `export ANTHROPIC_BASE_URL="${origin}" && claude --settings '{"availableModels": ["anthropic.gemini-helium-high", "anthropic.gemini-4-neon-high", "anthropic.gemini-helium-tiered-high"]}'`;
        name = 'Claude Code launcher';
      } else if (param === 'agy') {
        text = `agy-proxy agy --mode auto`;
        name = 'Antigravity CLI launcher';
      } else if (param === 'acp') {
        text = `agy-proxy acp`;
        name = 'ACP Stdio Server launcher';
      } else if (param === 'codex') {
        text = `OPENAI_API_KEY="dummy" codex -c 'openai_base_url="${origin}/v1"' -m "gemini-helium-high"`;
        name = 'Codex CLI launcher';
      } else if (param === 'agyweb') {
        text = `agy-proxy web`;
        name = 'Antigravity Web launcher';
      } else if (param === 'litels') {
        text = `agy-proxy --lite-ls`;
        name = 'Lite LS launcher';
      } else if (param === 'baseurl') {
        text = `${origin}/v1`;
        name = 'Base URL';
      } else if (document.getElementById(param)) {
        const textElem = document.getElementById(param);
        text = (textElem.innerText || textElem.textContent || '').trim();
        name = 'Code snippet';
      } else {
        text = param;
        name = 'Command';
      }

      try {
        await copyToClipboard(text);
        showToast(`${name} copied to clipboard!`, 'success');
        if (btn) {
          const originalHtml = btn.innerHTML;
          btn.innerHTML = '<i class="fa-solid fa-check text-emerald-400"></i> <span class="text-emerald-300">Copied!</span>';
          btn.classList.add('bg-emerald-600/30', 'border-emerald-500/50');
          setTimeout(() => {
            btn.innerHTML = originalHtml;
            btn.classList.remove('bg-emerald-600/30', 'border-emerald-500/50');
          }, 1600);
        }
      } catch (e) {
        prompt('Copy command manually:', text);
      }
    }

    // Real-time Antigravity Web Mode Status Checker
    async function checkAntigravityWebStatus() {
      try {
        const res = await fetch('/api/web/status');
        if (!res.ok) {
          if (res.status >= 500) _bgPollFailures++;
          return;
        }
        _bgPollFailures = 0;
        const data = await res.json();
        const dot = document.getElementById('agyWebNavDot');
        const btn = document.getElementById('antigravityWebNavBtn');
        const cardStatus = document.getElementById('webModeLiveStatus');
        const quickWebOpenBtn = document.getElementById('webModeQuickOpenBtn');

        // Settings tab elements
        const sDot = document.getElementById('settingsWebDot');
        const sText = document.getElementById('settingsWebStatusText');
        const sUrl = document.getElementById('settingsWebUrl');
        const sPid = document.getElementById('settingsWebPid');
        const sRam = document.getElementById('settingsWebRam');
        const sOpenBtn = document.getElementById('settingsWebOpenBtn');

        if (data.status === 'running') {
          const webUrl = data.url || 'http://127.0.0.1:44741/';
          try { window._activeWebPort = parseInt(new URL(webUrl).port, 10) || 44741; } catch (e) { window._activeWebPort = 44741; }
          const psWebPort = document.getElementById('procStripWebPort');
          if (psWebPort) psWebPort.textContent = `:${window._activeWebPort}`;
          const safeWebUrl = escapeHtml(webUrl);
          if (dot) dot.className = 'w-2 h-2 rounded-full bg-emerald-400 animate-pulse shrink-0';
          if (btn) {
            btn.href = webUrl;
            btn.onclick = null;
            btn.title = `Antigravity Web is RUNNING on ${webUrl} (PID: ${data.pid || 'N/A'}, ~${data.estimated_ram_saved_mb || 1600}MB RAM saved)`;
            btn.classList.remove('bg-cyan-500/10', 'hover:bg-cyan-500/20', 'text-cyan-300', 'border-cyan-500/30', 'opacity-70');
            btn.classList.add('bg-emerald-500/15', 'hover:bg-emerald-500/25', 'text-emerald-300', 'border-emerald-500/40');
          }
          if (cardStatus) {
            cardStatus.innerHTML = `<span class="text-emerald-400 flex items-center space-x-1.5"><span class="w-2 h-2 rounded-full bg-emerald-400 animate-pulse"></span><span>Online (${safeWebUrl})</span></span>`;
          }
          if (quickWebOpenBtn) {
            quickWebOpenBtn.href = webUrl;
            quickWebOpenBtn.classList.remove('pointer-events-none', 'opacity-50');
          }
          if (sDot) sDot.className = 'w-2 h-2 rounded-full bg-emerald-400 animate-pulse';
          const psDot = document.getElementById('procStripWebDot');
          const psMeta = document.getElementById('procStripWebMeta');
          if (psDot) psDot.className = 'w-2 h-2 rounded-full bg-emerald-400 animate-pulse shrink-0';
          if (psMeta) psMeta.innerText = data.pid ? `Running · PID ${data.pid}` : 'Running';
          if (sText) {
            sText.innerText = 'Online (Running)';
            sText.className = 'text-emerald-400 font-bold';
          }
          if (sUrl) sUrl.innerText = webUrl;
          if (sPid) sPid.innerText = data.pid ? `PID ${data.pid}` : 'Active';
          if (sRam) sRam.innerText = `~${data.estimated_ram_saved_mb || 1600} MB RAM Saved`;
          if (sOpenBtn) {
            sOpenBtn.href = webUrl;
            sOpenBtn.classList.remove('pointer-events-none', 'opacity-50');
          }
        } else {
          if (dot) dot.className = 'w-2 h-2 rounded-full bg-slate-500 shrink-0';
          if (btn) {
            btn.removeAttribute('href');
            btn.title = `Antigravity Web is stopped. Click to launch browser mode.`;
            btn.classList.remove('bg-emerald-500/15', 'hover:bg-emerald-500/25', 'text-emerald-300', 'border-emerald-500/40');
            btn.classList.add('bg-cyan-500/10', 'hover:bg-cyan-500/20', 'text-cyan-300', 'border-cyan-500/30');
            btn.onclick = (e) => {
              e.preventDefault();
              triggerWebLaunch(false);
            };
          }
          if (cardStatus) {
            cardStatus.innerHTML = `<span class="text-slate-400">Offline (Launch via 'agy-proxy web')</span>`;
          }
          if (quickWebOpenBtn) {
            quickWebOpenBtn.classList.add('pointer-events-none', 'opacity-50');
          }
          if (sDot) sDot.className = 'w-2 h-2 rounded-full bg-slate-500';
          if (sText) {
            sText.innerText = 'Offline (Stopped)';
            sText.className = 'text-slate-400';
          }
          if (sPid) sPid.innerText = 'Stopped';
          const psDot = document.getElementById('procStripWebDot');
          const psMeta = document.getElementById('procStripWebMeta');
          if (psDot) psDot.className = 'w-2 h-2 rounded-full bg-slate-500 shrink-0';
          if (psMeta) psMeta.innerText = 'Stopped';
          if (sOpenBtn) {
            sOpenBtn.removeAttribute('href');
            sOpenBtn.classList.add('pointer-events-none', 'opacity-50');
          }
        }
      } catch (e) { _bgPollFailures++; }
    }

    // Launch or restart Antigravity in browser-based Web Mode
    async function triggerWebLaunch(restart = false) {
      try {
        const endpoint = restart ? '/api/web/restart' : '/api/web/launch';
        const useHub = Boolean(document.getElementById('useHubModeCheckbox')?.checked);
        showToast(restart ? 'Restarting Antigravity Web Mode...' : 'Starting Antigravity Web Mode...', 'info');
        const res = await fetch(endpoint, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ restart: restart, kill_electron: false, use_hub: useHub })
        });
        const data = await res.json();
        if (res.ok && data.status === 'ok') {
          showToast(restart ? 'Antigravity Web restarted successfully!' : 'Antigravity Web launched!', 'success');
          setTimeout(checkAntigravityWebStatus, 1500);
        } else {
          showToast(data.detail || data.error || 'Failed to start Web Mode', 'error');
        }
      } catch (err) {
        showToast(`Error: ${err.message}`, 'error');
      }
    }

    // Stop Antigravity Web Mode (standalone language_server)
    async function triggerWebStop() {
      try {
        showToast('Stopping Antigravity Web Mode...', 'info');
        const stopPort = window._activeWebPort || 44741;
        const res = await fetch('/api/web/stop', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ port: stopPort })
        });
        const data = await res.json();
        if (res.ok && data.status === 'ok') {
          const n = data.count || 0;
          showToast(n > 0 ? `Stopped Antigravity Web (${n} process${n === 1 ? '' : 'es'})` : 'No running Antigravity Web process found', 'success');
          setTimeout(checkAntigravityWebStatus, 800);
        } else {
          showToast(data.detail || data.error || 'Failed to stop Web Mode', 'error');
        }
      } catch (err) {
        showToast(`Error: ${err.message}`, 'error');
      }
    }

    // Real-time Lite LS Status Checker & Controls
    let _liteLsPromptLoaded = false;
    function getLiteLsPort() {
      let raw = null;
      const el = document.getElementById('liteLsPortInput');
      if (el && el.value) raw = el.value;
      else { try { raw = localStorage.getItem('agy.liteLsPort'); } catch (e) {} }
      const n = parseInt(raw, 10);
      return (Number.isFinite(n) && n >= 1024 && n <= 65535) ? n : 45901;
    }

    function getLiteLsBackend() {
      const el = document.getElementById('liteLsBackendSelect');
      if (el && el.value) return el.value;
      try { return localStorage.getItem('agy.liteLsBackend') || 'auto'; } catch (e) { return 'auto'; }
    }

    function onLiteLsPortChange(val) {
      const n = parseInt(val, 10);
      if (!Number.isFinite(n) || n < 1024 || n > 65535) {
        showToast('Port must be between 1024 and 65535', 'error');
        return;
      }
      try { localStorage.setItem('agy.liteLsPort', String(n)); } catch (e) {}
      _liteLsPromptLoaded = false;
      const urlEl = document.getElementById('liteLsUrl');
      if (urlEl) urlEl.textContent = `http://127.0.0.1:${n}/`;
      const psLitePort = document.getElementById('procStripLitePort');
      if (psLitePort) psLitePort.textContent = `:${n}`;
      if (typeof syncIntegrationSnippets === 'function') syncIntegrationSnippets();
      checkLiteLsStatus();
    }

    function getLiteLsHistoryMode() {
      const sel = document.getElementById('liteLsHistoryModeSelect');
      let v = sel ? sel.value : null;
      if (!v) {
        try { v = localStorage.getItem('agy.liteLsHistoryMode'); } catch (e) {}
      }
      return v === 'fresh' ? 'fresh' : 'shared';
    }

    function onLiteLsHistoryModeChange(val) {
      const mode = val === 'fresh' ? 'fresh' : 'shared';
      try { localStorage.setItem('agy.liteLsHistoryMode', mode); } catch (e) {}
      const statusText = document.getElementById('liteLsStatusText');
      if (statusText && statusText.innerText.includes('Online')) {
        showToast(`History mode set to ${mode === 'fresh' ? 'Fresh (Isolated)' : 'Shared (Antigravity)'} — click Restart to apply.`, 'info');
      }
    }

    (function _initLiteLsPrefs() {
      try {
        const savedPort = localStorage.getItem('agy.liteLsPort');
        const portEl = document.getElementById('liteLsPortInput');
        if (savedPort && portEl) {
          portEl.value = savedPort;
          const psLitePort = document.getElementById('procStripLitePort');
          if (psLitePort) psLitePort.textContent = `:${savedPort}`;
        }
        const savedBackend = localStorage.getItem('agy.liteLsBackend');
        const bEl = document.getElementById('liteLsBackendSelect');
        if (savedBackend && bEl) bEl.value = savedBackend;
        const savedHistoryMode = localStorage.getItem('agy.liteLsHistoryMode');
        const hEl = document.getElementById('liteLsHistoryModeSelect');
        if (savedHistoryMode && hEl) hEl.value = savedHistoryMode === 'fresh' ? 'fresh' : 'shared';
      } catch (e) {}
    })();

    async function checkLiteLsStatus() {
      try {
        const port = getLiteLsPort();
        const res = await fetch(`/api/lite-ls/status?port=${encodeURIComponent(port)}`);
        if (!res.ok) {
          if (res.status >= 500) _bgPollFailures++;
          return;
        }
        _bgPollFailures = 0;
        const data = await res.json();
        const dot = document.getElementById('liteLsDot');
        const text = document.getElementById('liteLsStatusText');
        const urlEl = document.getElementById('liteLsUrl');
        const pidEl = document.getElementById('liteLsPid');
        const metaEl = document.getElementById('liteLsMeta');
        const openBtn = document.getElementById('liteLsOpenBtn');
        const navBtn = document.getElementById('liteLsNavBtn');
        const navDot = document.getElementById('liteLsNavDot');
        const quickStatus = document.getElementById('liteLsQuickStatus');
        const quickOpenBtn = document.getElementById('liteLsQuickOpenBtn');

        const url = data.url || 'http://127.0.0.1:45901/';
        if (urlEl) urlEl.innerText = url;
        if (navBtn) navBtn.href = url;

        if (data.running) {
          if (dot) dot.className = 'w-2 h-2 rounded-full bg-emerald-400 animate-pulse';
          if (navDot) navDot.className = 'w-2 h-2 rounded-full bg-emerald-400 animate-pulse shrink-0';
          const plDot = document.getElementById('procStripLiteDot');
          const plMeta = document.getElementById('procStripLiteMeta');
          if (plDot) plDot.className = 'w-2 h-2 rounded-full bg-emerald-400 animate-pulse shrink-0';
          if (plMeta) plMeta.innerText = data.pid ? `Running · PID ${data.pid}` : 'Running';
          if (navBtn) navBtn.title = `Lite LS is RUNNING on ${url} (PID: ${data.pid || 'N/A'}) · Zero Telemetry`;
          if (quickStatus) {
            quickStatus.innerText = data.pid ? `Online (PID ${data.pid})` : 'Online';
            quickStatus.className = 'font-mono text-emerald-400 font-semibold';
          }
          if (quickOpenBtn) {
            quickOpenBtn.href = url;
            quickOpenBtn.classList.remove('pointer-events-none', 'opacity-50');
          }
          if (text) {
            text.innerText = 'Online (Running)';
            text.className = 'text-emerald-400 font-bold';
          }
          if (pidEl) pidEl.innerText = data.pid ? `PID ${data.pid}` : 'Active';
          if (metaEl) {
            const ver = data.version ? `v${data.version}` : '—';
            const traj = (data.trajectories !== null && data.trajectories !== undefined) ? `${data.trajectories} traj` : '—';
            const hMode = data.fresh_history === true ? ' · Fresh' : (data.fresh_history === false ? ' · Shared' : '');
            metaEl.innerText = `${ver} · ${traj}${hMode}`;
          }
          if (openBtn) {
            openBtn.href = url;
            openBtn.classList.remove('pointer-events-none', 'opacity-50');
          }
          if (!_liteLsPromptLoaded) {
            _liteLsPromptLoaded = true;
            loadLiteLsSystemPrompt();
          }
        } else {
          _liteLsPromptLoaded = false;
          if (dot) dot.className = 'w-2 h-2 rounded-full bg-slate-500';
          if (navDot) navDot.className = 'w-2 h-2 rounded-full bg-slate-500 shrink-0';
          const plDot = document.getElementById('procStripLiteDot');
          const plMeta = document.getElementById('procStripLiteMeta');
          if (plDot) plDot.className = 'w-2 h-2 rounded-full bg-slate-500 shrink-0';
          if (plMeta) plMeta.innerText = 'Stopped';
          if (navBtn) navBtn.title = 'Lite LS is stopped (run: agy-proxy --lite-ls)';
          if (quickStatus) {
            quickStatus.innerText = 'Stopped';
            quickStatus.className = 'font-mono text-slate-400 font-semibold';
          }
          if (quickOpenBtn) quickOpenBtn.classList.add('pointer-events-none', 'opacity-50');
          if (text) {
            text.innerText = 'Offline (Stopped)';
            text.className = 'text-slate-400';
          }
          if (pidEl) pidEl.innerText = 'Stopped';
          if (metaEl) metaEl.innerText = '—';
          if (openBtn) openBtn.classList.add('pointer-events-none', 'opacity-50');
        }
      } catch (e) { _bgPollFailures++; }
    }

    async function triggerLiteLsStart(restart = false) {
      try {
        const backend = getLiteLsBackend();
        const port = getLiteLsPort();
        const historyMode = getLiteLsHistoryMode();
        const freshHistory = historyMode === 'fresh';
        try {
          localStorage.setItem('agy.liteLsPort', String(port));
          localStorage.setItem('agy.liteLsBackend', backend);
          localStorage.setItem('agy.liteLsHistoryMode', historyMode);
        } catch (e) {}
        showToast(restart ? `Restarting Lite LS (:${port}, ${historyMode})...` : `Starting Lite LS (:${port}, ${historyMode})...`, 'info');
        const res = await fetch('/api/lite-ls/start', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ restart: restart, port: port, backend: backend, fresh_history: freshHistory })
        });
        const data = await res.json();
        if (res.ok && data.running) {
          showToast(restart ? 'Lite LS restarted!' : 'Lite LS is online!', 'success');
          _liteLsPromptLoaded = false;
          checkLiteLsStatus();
        } else {
          showToast(data.detail || data.error || 'Failed to start Lite LS', 'error');
        }
      } catch (err) {
        showToast(`Error: ${err.message}`, 'error');
      }
    }

    async function triggerLiteLsFetchUi() {
      const btn = document.getElementById('liteLsFetchUiBtn');
      if (btn) btn.disabled = true;
      try {
        showToast('Fetching Antigravity Web UI (~16 MB)...', 'info');
        const res = await fetch('/api/lite-ls/fetch-ui', { method: 'POST' });
        const data = await res.json();
        if (res.ok && data.ok) {
          showToast(data.already_exists ? 'Web UI bundle already present.' : 'Web UI fetched successfully!', 'success');
          checkLiteLsStatus();
          if (typeof loadSystemOverview === 'function') loadSystemOverview();
        } else {
          showToast(data.detail || data.error || 'Failed to fetch Web UI', 'error');
        }
      } catch (err) {
        showToast(`Error: ${err.message}`, 'error');
      } finally {
        if (btn) btn.disabled = false;
      }
    }

    async function triggerLiteLsStop() {
      try {
        const port = getLiteLsPort();
        showToast(`Stopping Lite LS (:${port})...`, 'info');
        const res = await fetch('/api/lite-ls/stop', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ port: port })
        });
        const data = await res.json();
        if (res.ok && data.ok) {
          showToast('Lite LS stopped.', 'success');
          _liteLsPromptLoaded = false;
          checkLiteLsStatus();
        } else {
          showToast(data.detail || data.error || 'Failed to stop Lite LS', 'error');
        }
      } catch (err) {
        showToast(`Error: ${err.message}`, 'error');
      }
    }

    async function loadLiteLsSystemPrompt() {
      const statusEl = document.getElementById('liteLsPromptStatus');
      try {
        const port = getLiteLsPort();
        const res = await fetch(`/api/lite-ls/system-prompt?port=${encodeURIComponent(port)}`);
        if (!res.ok) return;
        const data = await res.json();
        const modeEl = document.getElementById('liteLsPromptMode');
        const rulesEl = document.getElementById('liteLsIncludeRules');
        const textEl = document.getElementById('liteLsPromptText');
        if (data.available) {
          if (modeEl && data.mode) modeEl.value = data.mode;
          if (rulesEl) rulesEl.checked = data.includeWorkspaceRules !== false;
          if (textEl) textEl.value = data.text || '';
          if (statusEl) statusEl.innerText = 'Synced';
        } else if (statusEl) {
          statusEl.innerText = data.message || 'Offline';
        }
      } catch (e) {
        if (statusEl) statusEl.innerText = 'Unavailable';
      }
    }

    async function saveLiteLsSystemPrompt() {
      const modeEl = document.getElementById('liteLsPromptMode');
      const rulesEl = document.getElementById('liteLsIncludeRules');
      const textEl = document.getElementById('liteLsPromptText');
      const statusEl = document.getElementById('liteLsPromptStatus');
      try {
        const port = getLiteLsPort();
        const res = await fetch('/api/lite-ls/system-prompt', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            port: port,
            mode: modeEl ? modeEl.value : 'default',
            includeWorkspaceRules: rulesEl ? Boolean(rulesEl.checked) : true,
            text: textEl ? textEl.value : ''
          })
        });
        const data = await res.json();
        if (res.ok) {
          if (statusEl) statusEl.innerText = `Saved (${data.mode})`;
          showToast(`Lite LS system prompt saved (${data.mode})`, 'success');
        } else {
          showToast(data.detail || 'Failed to save system prompt', 'error');
        }
      } catch (err) {
        showToast(`Error: ${err.message}`, 'error');
      }
    }

    // Promote Account to Primary
    async function setPrimaryAccount(accountId) {
      try {
        const res = await fetch(`/api/accounts/${encodeURIComponent(accountId)}/primary`, { method: 'POST' });
        const data = await safeReadJsonResponse(res);
        if (res.ok) {
          showToast('Account set as primary!', 'success');
          await loadAccounts();
        } else {
          showToast(data.detail || data.error || `Failed to set primary account (HTTP ${res.status})`, 'error');
        }
      } catch (err) {
        showToast(`Error: ${err.message}`, 'error');
      }
    }

    // Activate Account for Google Antigravity CLI / Standalone - Opens Selection Modal
    function activateCliAccount(accountId) {
      openActivateSessionModal(accountId);
    }

    async function openActivateSessionModal(accountId) {
      await _ensureModalsLoaded();
      // Guard: reject clearly invalid account IDs
      if (!accountId || accountId === 'null' || accountId === 'undefined') {
        console.warn('openActivateSessionModal called with invalid accountId:', accountId);
        return;
      }
      targetActivateAccountId = accountId;
      const acc = rawAccountsData.find(a => a.account_id === accountId);

      const previewContainer = document.getElementById('activateModalAccountPreview');
      if (previewContainer) {
        if (acc) {
          previewContainer.innerHTML = `
            ${renderAvatar(acc, 'w-9 h-9', 'text-sm')}
            <div class="min-w-0 flex-1">
              <div class="font-bold text-white text-xs sm:text-sm truncate">${escapeHtml(acc.name || acc.email)}</div>
              <div class="text-[11px] text-slate-400 font-mono truncate">${escapeHtml(acc.email)}</div>
            </div>
          `;
        } else {
          previewContainer.innerHTML = `
            <div class="min-w-0 flex-1">
              <div class="font-bold text-white text-xs sm:text-sm truncate">${accountId}</div>
              <div class="text-[11px] text-slate-400 font-mono truncate">Loading account info...</div>
            </div>
          `;
        }
      }

      // Populate current sessions
      const cliName = cliActiveInfo?.cli?.name || cliActiveInfo?.cli?.email || 'None';
      const ideName = cliActiveInfo?.ide?.name || cliActiveInfo?.ide?.email || 'None';
      const curCli = document.getElementById('modalCurrentCli');
      const curIde = document.getElementById('modalCurrentIdeStatus');
      const standaloneName = cliActiveInfo?.standalone?.name || cliActiveInfo?.standalone?.email || 'None';
      const curStandalone = document.getElementById('modalCurrentStandaloneStatus');
      if (curCli) curCli.innerText = cliName;
      if (curIde) curIde.innerText = ideName;
      if (curStandalone) curStandalone.innerText = standaloneName;

      // Reset radio to all
      const radios = document.getElementsByName('agyTargetEnv');
      for (const r of radios) {
        if (r.value === 'all') r.checked = true;
      }

      // Default primary checkbox to true so switching session aligns primary proxy routing
      const setPrimaryCheckbox = document.getElementById('modalSetPrimaryToggle');
      if (setPrimaryCheckbox) setPrimaryCheckbox.checked = true;

      document.getElementById('activateSessionModal').classList.remove('hidden');
    }

    function closeActivateSessionModal() {
      document.getElementById('activateSessionModal').classList.add('hidden');
      targetActivateAccountId = null;
    }

    async function submitActivateSessionModal() {
      // Guard: never send request if accountId is null, undefined, or the literal string 'null'
      if (!targetActivateAccountId || targetActivateAccountId === 'null' || targetActivateAccountId === 'undefined') {
        console.warn('submitActivateSessionModal: targetActivateAccountId is invalid:', targetActivateAccountId);
        closeActivateSessionModal();
        showToast('No account selected. Please click the session button on an account card.', 'error');
        return;
      }
      const accountIdToActivate = targetActivateAccountId;
      const radios = document.getElementsByName('agyTargetEnv');
      let target = "all";
      for (const r of radios) {
        if (r.checked) {
          target = r.value;
          break;
        }
      }
      const setPrimary = document.getElementById('modalSetPrimaryToggle')?.checked ?? false;
      const acc = rawAccountsData.find(a => a.account_id === accountIdToActivate);
      const accName = acc ? (acc.name || acc.email) : accountIdToActivate;

      const targetLabel = target === 'cli' ? 'CLI' : (target === 'standalone' ? 'Hub' : (target === 'ide' ? 'IDE' : 'All'));
      showToast(`Activating ${accName} in ${targetLabel}...`, 'info');
      closeActivateSessionModal();

      try {
        const res = await fetch(`/api/accounts/${encodeURIComponent(accountIdToActivate)}/activate-cli?target=${encodeURIComponent(target)}&set_primary=${setPrimary}`, {
          method: 'POST'
        });
        const data = await safeReadJsonResponse(res);
        if (res.ok && data.status === 'activated') {
          showToast(`Active in ${targetLabel}: ${data.email || accName}!`, 'success');
          await loadAccounts();
        } else {
          showToast(data.detail || data.error || `Failed to activate session (HTTP ${res.status})`, 'error');
        }
      } catch (err) {
        showToast(`Error: ${err.message}`, 'error');
      }
    }

    let currentQuotaModalAccountId = null;

    async function openQuotaModal(accountId) {
      await _ensureModalsLoaded();
      currentQuotaModalAccountId = accountId;
      const modal = document.getElementById('modelsQuotaModal');
      const content = document.getElementById('quotaModalContent');
      const emailElem = document.getElementById('quotaModalAccountEmail');
      const acc = rawAccountsData ? rawAccountsData.find(a => a.account_id === accountId) : null;
      if (emailElem) {
        emailElem.textContent = acc ? (acc.name ? `${acc.name} (${acc.email})` : acc.email) : accountId;
      }
      if (modal) modal.classList.remove('hidden');
      if (content) content.textContent = 'Loading models and quota statistics...';

      try {
        const res = await fetch(`/api/accounts/${encodeURIComponent(accountId)}/quota-display`);
        const data = await res.json();
        if (data.quota_display) {
          if (content) content.textContent = data.quota_display;
        } else if (data.error) {
          if (content) content.textContent = `Error: ${data.error}`;
        } else {
          if (content) content.textContent = 'No quota statistics available for this account.';
        }
      } catch (err) {
        if (content) content.textContent = `Failed to fetch quota: ${err.message}`;
      }
    }

    function closeQuotaModal() {
      const modal = document.getElementById('modelsQuotaModal');
      if (modal) modal.classList.add('hidden');
      currentQuotaModalAccountId = null;
    }

    async function refreshQuotaModalContent() {
      if (!currentQuotaModalAccountId) return;
      const refreshBtn = document.getElementById('quotaModalRefreshBtn');
      const content = document.getElementById('quotaModalContent');
      let origHtml = '';
      if (refreshBtn) {
        origHtml = refreshBtn.innerHTML;
        refreshBtn.innerHTML = '<i class="fa-solid fa-spinner fa-spin text-xs"></i><span>Refreshing...</span>';
        refreshBtn.disabled = true;
      }
      try {
        await fetch(`/api/accounts/${encodeURIComponent(currentQuotaModalAccountId)}/refresh-quota`, { method: 'POST' });
        const res = await fetch(`/api/accounts/${encodeURIComponent(currentQuotaModalAccountId)}/quota-display`);
        const data = await res.json();
        if (data.quota_display && content) {
          content.textContent = data.quota_display;
        }
        loadAccounts();
      } catch (err) {
        console.error('Error refreshing quota modal:', err);
      } finally {
        if (refreshBtn) {
          refreshBtn.innerHTML = origHtml;
          refreshBtn.disabled = false;
        }
      }
    }

    async function copyQuotaModalContent() {
      const content = document.getElementById('quotaModalContent');
      const copyBtn = document.getElementById('quotaModalCopyBtn');
      if (!content) return;
      try {
        await copyToClipboard(content.textContent);
        if (copyBtn) {
          const origText = copyBtn.innerHTML;
          copyBtn.innerHTML = '<i class="fa-solid fa-check text-xs"></i><span>Copied!</span>';
          setTimeout(() => {
            copyBtn.innerHTML = origText;
          }, 2000);
        }
        showToast('Models & Quota copied to clipboard', 'success');
      } catch (err) {
        showToast('Failed to copy to clipboard', 'error');
      }
    }

    // Rotate to Next Available CLI Account
    async function switchNextCliAccount() {
      if (!confirm('Rotate active Google Antigravity CLI / Standalone session to the next account with highest remaining quota?')) {
        return;
      }
      try {
        showToast('Rotating CLI session to next available account...', 'info');
        const res = await fetch('/api/accounts/switch-next-cli', { method: 'POST' });
        const data = await res.json();
        if (res.ok && data.status === 'switched') {
          showToast(`Switched Antigravity CLI session to ${data.email || data.account_id}!`, 'success');
          loadAccounts();
        } else {
          showToast(data.detail || data.error || 'Failed to switch CLI session', 'error');
        }
      } catch (err) {
        showToast(`Error: ${err.message}`, 'error');
      }
    }

    // Settings Sub-Navigation System
    const SETTINGS_SUB_META = {
      routing:   { label: 'Routing & Fallback', active: 'border-indigo-500/35 bg-indigo-500/15 text-white' },
      runtime:   { label: 'Web IDE & Lite LS',  active: 'border-cyan-500/35 bg-cyan-500/15 text-white' },
      prompt:    { label: 'System Prompt',      active: 'border-emerald-500/35 bg-emerald-500/15 text-white' },
      processes: { label: 'Local Processes',    active: 'border-teal-500/35 bg-teal-500/15 text-white' },
      guards:    { label: 'Guards & Safety',    active: 'border-amber-500/35 bg-amber-500/15 text-white' },
      compactor: { label: 'Context Compactor',  active: 'border-purple-500/35 bg-purple-500/15 text-white' },
      system:    { label: 'System & UI Bundle', active: 'border-sky-500/35 bg-sky-500/15 text-white' },
      all:       { label: 'All Settings',       active: 'border-slate-500/35 bg-slate-500/15 text-white' },
    };

    function filterSettingsNav(query) {
      const q = String(query || '').trim().toLowerCase();
      document.querySelectorAll('.settings-sub-btn').forEach(btn => {
        const txt = (btn.textContent || '').toLowerCase();
        btn.style.display = (!q || txt.includes(q)) ? '' : 'none';
      });
    }

    async function loadSystemOverview() {
      try {
        const res = await fetch('/api/system/overview');
        if (!res.ok) return;
        const d = await res.json();
        const setTxt = (id, v) => { const el = document.getElementById(id); if (el) el.textContent = v; };
        setTxt('sysAppVersion', d.app_version ? 'v' + d.app_version : '—');
        setTxt('sysTestedAgyVersion', d.tested_antigravity_version || '—');
        const p = d.proxy || {};
        setTxt('sysAccountsCount', `${p.active_accounts ?? 0} / ${p.total_accounts ?? 0} active`);
        const ls = d.lite_ls || {};
        setTxt('sysGoBinaryStatus', ls.go_binary_exists ? 'Go binary ready' : (ls.python_fallback_exists ? 'Python fallback' : 'Missing'));

        const applyBundle = (info, badgeId, patchId, sizeId) => {
          const b = document.getElementById(badgeId);
          if (b) {
            if (!info || !info.exists) {
              b.textContent = 'Missing';
              b.className = 'px-2.5 py-0.5 rounded-full text-[10px] font-mono bg-rose-500/20 text-rose-300 border border-rose-500/30';
            } else if (info.patched) {
              b.textContent = 'Patched';
              b.className = 'px-2.5 py-0.5 rounded-full text-[10px] font-mono bg-emerald-500/20 text-emerald-300 border border-emerald-500/30';
            } else {
              b.textContent = 'Needs Repatch';
              b.className = 'px-2.5 py-0.5 rounded-full text-[10px] font-mono bg-amber-500/20 text-amber-300 border border-amber-500/30';
            }
          }
          setTxt(patchId, info?.patch_version || 'none');
          setTxt(sizeId, info?.exists ? `${info.main_js_mb} MB` : 'not found');
        };
        applyBundle(d.web_ui, 'sysBundleWebBadge', 'sysBundleWebPatch', 'sysBundleWebSize');
        applyBundle(d.web_ui_lite_ls, 'sysBundleLiteBadge', 'sysBundleLitePatch', 'sysBundleLiteSize');
      } catch (e) {}
    }

    async function repatchUiBundle(target) {
      try {
        showToast(`Repatching ${target}...`, 'info');
        const res = await fetch('/api/system/repatch-ui', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ target: target }),
        });
        const data = await res.json();
        if (res.ok && data.ok) {
          showToast(`${target} repatched (${data.patch_version})!`, 'success');
          loadSystemOverview();
        } else {
          showToast(data.detail || `Failed to repatch ${target}`, 'error');
        }
      } catch (err) {
        showToast(`Error: ${err.message}`, 'error');
      }
    }

    async function refreshProxyModelsCache() {
      try {
        showToast('Refreshing models cache...', 'info');
        const res = await fetch('/api/models/refresh', { method: 'POST' });
        const data = await res.json();
        if (res.ok && data.ok) {
          showToast(`Models cache refreshed (${data.count} models)`, 'success');
        } else {
          showToast(data.error || 'Failed to refresh models cache', 'error');
        }
      } catch (err) {
        showToast(`Error: ${err.message}`, 'error');
      }
    }

    function switchSettingsSubTab(subTabId) {
      const panels = ['routing', 'runtime', 'prompt', 'processes', 'guards', 'compactor', 'system'];
      const valid = [...panels, 'all'];
      if (!valid.includes(subTabId)) subTabId = 'routing';
      try { localStorage.setItem('agy.settingsSubTab', subTabId); } catch (e) {}
      if (subTabId === 'system' || subTabId === 'all') { loadSystemOverview(); }

      const baseCls = 'settings-sub-btn shrink-0 lg:w-full text-left px-3 py-2.5 rounded-2xl transition flex items-start gap-3 border ';
      const idleCls = baseCls + 'border-transparent text-slate-300 hover:text-white hover:bg-white/[0.04]';

      panels.forEach(p => {
        const panel = document.getElementById(`settingsPanel-${p}`);
        if (panel) {
          if (subTabId === 'all' || subTabId === p) panel.classList.remove('hidden');
          else panel.classList.add('hidden');
        }
        const btn = document.getElementById(`settingsSubBtn-${p}`);
        if (btn) {
          btn.className = (subTabId === p) ? (baseCls + SETTINGS_SUB_META[p].active) : idleCls;
        }
      });

      const allBtn = document.getElementById('settingsSubBtn-all');
      if (allBtn) {
        allBtn.className = (subTabId === 'all')
          ? 'px-3 py-1.5 rounded-xl bg-indigo-600/30 text-indigo-200 border border-indigo-400/40 text-[11px] font-semibold transition flex items-center gap-1.5'
          : 'px-3 py-1.5 rounded-xl glass-pill text-[11px] font-semibold text-slate-300 hover:text-white border border-white/[0.08] transition flex items-center gap-1.5';
      }

      const lbl = document.getElementById('settingsActiveSubLabel');
      if (lbl && SETTINGS_SUB_META[subTabId]) {
        lbl.textContent = SETTINGS_SUB_META[subTabId].label;
      }
    }

    function initSettingsSubTab() {
      let saved = 'routing';
      try { saved = localStorage.getItem('agy.settingsSubTab') || 'routing'; } catch (e) {}
      switchSettingsSubTab(saved);
    }

    // Tab Navigation System
    let currentActiveTab = 'accounts';

    async function switchTab(tabId) {
      const tabs = ['accounts', 'analytics', 'traffic', 'playground', 'integrations', 'settings'];
      if (!tabs.includes(tabId)) tabId = 'accounts';
      currentActiveTab = tabId;
      if (tabId !== 'accounts') {
        await mountLazyTab(tabId);
        ensureFontAwesomeLoaded();
      }

      const tabLabels = {
        accounts: 'Dashboard',
        analytics: 'Analytics',
        traffic: 'Live Traffic',
        playground: 'Playground',
        integrations: 'API & Integrations',
        settings: 'Settings',
      };
      const breadcrumbEl = document.getElementById('topbarBreadcrumb');
      if (breadcrumbEl && tabLabels[tabId]) {
        breadcrumbEl.textContent = tabLabels[tabId];
      }

      // 1. Toggle tab content panels
      tabs.forEach(t => {
        const el = document.getElementById(`tabContent-${t}`);
        if (el) {
          if (t === tabId) {
            el.classList.remove('hidden');
          } else {
            el.classList.add('hidden');
          }
        }

        // 2. Desktop sidebar nav buttons
        const btn = document.getElementById(`tabBtn-${t}`);
        if (btn) {
          if (t === tabId) {
            btn.className = 'nav-tab-btn cortex-nav-item is-active';
          } else {
            btn.className = 'nav-tab-btn cortex-nav-item';
          }
        }

        // 3. Mobile navbar / bottom dock buttons
        const mBtn = document.getElementById(`mTabBtn-${t}`);
        if (mBtn) {
          if (t === tabId) {
            mBtn.className = 'flex-1 py-1 flex flex-col items-center justify-center text-[10px] font-bold cortex-violet-text transition';
          } else {
            mBtn.className = 'flex-1 py-1 flex flex-col items-center justify-center text-[10px] font-medium text-slate-400 hover:text-slate-200 transition';
          }
        }
      });

      // 4. Tab specific lazy data loading
      if (tabId === 'analytics') {
        renderAnalytics();
      } else if (tabId === 'traffic') {
        if (!_trafficStarted) { _trafficStarted = true; initTrafficInspector(); }
        if (trafficTableDirty) renderTrafficTable();
      } else if (tabId === 'playground') {
        ensureMarkdownLibs();
        populatePlaygroundAccounts(true);
        if (!Array.isArray(rawAccountsData) || rawAccountsData.length === 0) {
          ensurePlaygroundAccountsLoaded();
        }
        if (!_modelsLoaded) { _modelsLoaded = true; loadModels(); }
        renderModelCatalog(document.getElementById('modelSearchInput')?.value || '');
      } else if (tabId === 'integrations') {
        if (!_integrationsSynced) { _integrationsSynced = true; syncIntegrationSnippets(); }
      } else if (tabId === 'settings') {
        initSettingsSubTab();
        pollProcessStatus();
        loadSuiteStatus();
        checkAntigravityWebStatus();
        checkLiteLsStatus();
        if (!_settingsLoaded) {
          _settingsLoaded = true;
          loadCompactorSettings();
          loadSafetySettings();
          updateCacheStats();
        }
      }

      // 5. Update browser history / hash seamlessly without reload
      if (window.location.hash !== '#' + tabId) {
        history.replaceState(null, '', '#' + tabId);
      }
    }

    function initTabFromHash() {
      const path = window.location.pathname.replace(/^\/+|\/+$/g, '');
      const hash = window.location.hash.replace(/^#/, '');

      const validTabs = ['accounts', 'analytics', 'traffic', 'playground', 'integrations', 'settings'];
      if (validTabs.includes(path)) {
        switchTab(path);
      } else if (validTabs.includes(hash)) {
        switchTab(hash);
      } else {
        switchTab('accounts');
      }
    }

    window.addEventListener('hashchange', () => {
      const hash = window.location.hash.replace(/^#/, '');
      if (['accounts', 'analytics', 'traffic', 'playground', 'integrations', 'settings'].includes(hash)) {
        switchTab(hash);
      }
    });

    // Privacy Mode (Hide Emails & Account Names)
    let privacyModeEnabled = localStorage.getItem('agy_privacy_mode') === 'true';

    function maskEmailText(val) {
      if (!val || typeof val !== 'string') return val || '';
      const text = val.trim();
      const atIdx = text.indexOf('@');
      if (atIdx === -1) return text;
      const local = text.slice(0, atIdx);
      const domain = text.slice(atIdx + 1);
      let maskedLocal = '*';
      if (local.length === 2) maskedLocal = local[0] + '*';
      else if (local.length <= 4) maskedLocal = local[0] + '***' + local[local.length - 1];
      else if (local.length > 4) maskedLocal = local.slice(0, 2) + '***' + local[local.length - 1];
      return `${maskedLocal}@${domain}`;
    }

    function formatDisplayEmail(email) {
      if (!email) return '';
      return privacyModeEnabled ? maskEmailText(String(email)) : String(email);
    }

    function formatDisplayName(acc) {
      const raw = (acc && (acc.name || acc.email)) ? String(acc.name || acc.email) : '';
      if (!privacyModeEnabled) return raw;
      if (raw.includes('@')) return maskEmailText(raw);
      const parts = raw.trim().split(/\s+/).filter(Boolean);
      if (parts.length === 0) return 'Hidden';
      return parts.map(p => (p.length <= 1 ? '*' : p[0] + '***')).join(' ');
    }

    function updatePrivacyModeButton() {
      const btn = document.getElementById('privacyModeBtn');
      const icon = document.getElementById('privacyModeIcon');
      const label = document.getElementById('privacyModeLabel');
      if (!btn) return;
      if (privacyModeEnabled) {
        btn.classList.remove('text-slate-400');
        btn.classList.add('text-amber-300', 'border-amber-500/40', 'bg-amber-500/10');
        if (icon) icon.setAttribute('class', 'w-3.5 h-3.5 text-amber-300 shrink-0');
        if (label) label.textContent = 'Hidden';
      } else {
        btn.classList.remove('text-amber-300', 'border-amber-500/40', 'bg-amber-500/10');
        btn.classList.add('text-slate-400');
        if (icon) icon.setAttribute('class', 'w-3.5 h-3.5 text-slate-400 shrink-0');
        if (label) label.textContent = 'Privacy';
      }
    }

    async function initPrivacyMode() {
      updatePrivacyModeButton();
      try {
        const res = await fetch('/api/privacy-mode');
        if (res.ok) {
          const data = await res.json();
          if (typeof data.enabled === 'boolean' && data.enabled !== privacyModeEnabled) {
            privacyModeEnabled = data.enabled;
            localStorage.setItem('agy_privacy_mode', String(privacyModeEnabled));
            updatePrivacyModeButton();
            if (typeof renderAccounts === 'function' && Array.isArray(rawAccountsData) && rawAccountsData.length > 0) {
              renderAccounts();
            }
          }
        }
      } catch (e) {}
    }

    async function togglePrivacyMode() {
      privacyModeEnabled = !privacyModeEnabled;
      localStorage.setItem('agy_privacy_mode', String(privacyModeEnabled));
      updatePrivacyModeButton();
      if (typeof renderAccounts === 'function') renderAccounts();
      try {
        await fetch('/api/privacy-mode', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ enabled: privacyModeEnabled })
        });
      } catch (e) {}
      if (typeof showToast === 'function') {
        showToast(privacyModeEnabled ? 'Privacy Mode ON — emails hidden' : 'Privacy Mode OFF — emails visible', 'info');
      }
    }

    // Auto-Refresh (Disabled by default per user request)
    let autoRefreshIntervalId = null;
    function initAutoRefresh() {
      const saved = localStorage.getItem('agy_auto_refresh');
      const isEnabled = saved === 'true'; // Defaults to false
      setAutoRefreshState(isEnabled, false);
    }

    function toggleAutoRefresh() {
      const isCurrentlyEnabled = autoRefreshIntervalId !== null;
      setAutoRefreshState(!isCurrentlyEnabled, true);
    }

    function setAutoRefreshState(enable, showNotify = false) {
      const btn = document.getElementById('autoRefreshBtn');
      const label = document.getElementById('autoRefreshLabel');
      const dot = document.getElementById('autoRefreshDot');

      if (autoRefreshIntervalId) {
        clearInterval(autoRefreshIntervalId);
        autoRefreshIntervalId = null;
      }

      if (enable) {
        localStorage.setItem('agy_auto_refresh', 'true');
        if (label) label.innerText = 'Auto: 15s';
        if (dot) dot.className = 'w-1.5 h-1.5 rounded-full bg-emerald-400 animate-pulse shrink-0';
        if (btn) btn.className = 'corp-btn bg-emerald-500/10 border border-emerald-500/30 text-emerald-300';
        autoRefreshIntervalId = setInterval(() => {
          if (!document.hidden && currentActiveTab !== 'playground') loadAccounts(true);
        }, 15000);
        if (showNotify) showToast('Auto-refresh enabled (every 15s)', 'success');
      } else {
        localStorage.setItem('agy_auto_refresh', 'false');
        if (label) label.innerText = 'Auto: OFF';
        if (dot) dot.className = 'w-1.5 h-1.5 rounded-full bg-zinc-500 shrink-0';
        if (btn) btn.className = 'corp-btn corp-btn-secondary';
        if (showNotify) showToast('Auto-refresh disabled', 'info');
      }
    }

    document.addEventListener('change', (e) => {
      if (!e.target || e.target.id !== 'modelSelect') return;
      const badge = document.getElementById('activeModelBadge');
      if (badge) badge.innerText = e.target.value;
      renderModelCatalog(document.getElementById('modelSearchInput')?.value || '');
    });

    let currentRoutingStrategy = 'primary';

    function updateRoutingStrategyUI(strat) {
      currentRoutingStrategy = strat || 'primary';
      const badge = document.getElementById('settingsCurrentStratBadge');
      if (badge) {
        badge.innerText = strat === 'round_robin' ? 'Round-Robin' : (strat === 'balanced' ? 'Balanced (LRU)' : 'Primary');
        badge.className = `text-xs font-mono font-semibold px-2.5 py-1 rounded-full ${
          strat === 'round_robin' ? 'bg-emerald-500/20 text-emerald-300 border border-emerald-500/30' :
          (strat === 'balanced' ? 'bg-cyan-500/20 text-cyan-300 border border-cyan-500/30' : 'bg-indigo-500/20 text-indigo-300 border border-indigo-500/30')
        }`;
      }
      ['primary', 'round_robin', 'balanced'].forEach(s => {
        const card = document.getElementById(`stratCard-${s}`);
        if (card) {
          const isSel = s === currentRoutingStrategy;
          card.className = `p-4 rounded-2xl glass-well border transition cursor-pointer space-y-2 flex flex-col justify-between group ${
            isSel ? 'border-indigo-500/60 shadow-[0_0_20px_rgba(99,102,241,0.18)] ring-1 ring-indigo-500/30' : 'border-white/[0.08] hover:border-white/[0.16]'
          }`;
          const radio = card.querySelector('.strat-radio');
          if (radio) {
            radio.innerHTML = isSel ? '<span class="w-2 h-2 rounded-full bg-indigo-400"></span>' : '';
          }
        }
      });
    }

    async function setRoutingStrategy(strat) {
      try {
        const res = await fetch('/api/routing/strategy', {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({strategy: strat})
        });
        if (res.ok) {
          const data = await res.json();
          currentRoutingStrategy = data.strategy;
          updateRoutingStrategyUI(currentRoutingStrategy);
          const stratName = data.strategy === 'round_robin' ? 'Round-Robin (Rotation)' : (data.strategy === 'balanced' ? 'Balanced (LRU / Least Used)' : 'Primary Priority');
          showToast(`Routing strategy set to: ${stratName}`, 'success');
          await loadAccounts(true);
        }
      } catch (err) {
        showToast('Failed to update routing strategy: ' + err.message, 'error');
      }
    }

    function renderFallbackRulesList() {
      const container = document.getElementById('fallbackRulesTableContainer');
      if (!container) return;
      const rules = rawRoutingSettings?.fallback_rules || [];
      if (rules.length === 0) {
        container.innerHTML = `
          <div class="p-6 rounded-2xl glass-well text-center space-y-2 border border-dashed border-white/[0.1] text-xs text-slate-400">
            <i class="fa-solid fa-route text-slate-500 text-xl block mb-1"></i>
            <p class="font-medium text-slate-300">No explicit fallback rules configured.</p>
            <p class="text-[11px] text-slate-400">In Strict Mode, any model hitting 429 quota will return an honest error without silent unexpected downgrades.</p>
            <button type="button" onclick="openAddFallbackRuleModal()" class="mt-2 px-3 py-1.5 rounded-xl glass-pill hover:bg-white/[0.08] text-indigo-300 hover:text-white border border-indigo-500/30 text-xs font-semibold inline-flex items-center space-x-1.5 transition">
              <i class="fa-solid fa-plus text-[10px]"></i>
              <span>Add Your First Fallback Rule</span>
            </button>
          </div>
        `;
        return;
      }

      container.innerHTML = rules.map(rule => `
        <div class="p-3 sm:p-3.5 rounded-2xl glass-card border border-white/[0.08] flex items-center justify-between gap-3 hover:border-indigo-500/30 transition ${!rule.enabled ? 'opacity-50' : ''}">
          <div class="flex items-center space-x-2.5 min-w-0 flex-1">
            <div class="w-7 h-7 rounded-lg bg-indigo-500/15 border border-indigo-500/30 flex items-center justify-center text-indigo-400 text-xs shrink-0">
              <i class="fa-solid fa-shuffle"></i>
            </div>
            <div class="flex items-center space-x-2 flex-wrap min-w-0 gap-y-1">
              <span class="px-2.5 py-1 rounded-lg glass-well font-mono text-xs font-semibold text-white border border-white/[0.08] truncate max-w-[160px] sm:max-w-none" title="Source: ${escapeHtml(rule.source_model)}">${escapeHtml(rule.source_model)}</span>
              <i class="fa-solid fa-arrow-right text-[10px] text-indigo-400"></i>
              <span class="px-2.5 py-1 rounded-lg bg-indigo-500/20 text-indigo-200 font-mono text-xs font-semibold border border-indigo-500/30 truncate max-w-[160px] sm:max-w-none" title="Target: ${escapeHtml(rule.target_model)}">${escapeHtml(rule.target_model)}</span>
            </div>
          </div>
          <div class="flex items-center space-x-2 shrink-0">
            <label class="relative inline-flex items-center cursor-pointer" title="${rule.enabled ? 'Disable Rule' : 'Enable Rule'}">
              <input type="checkbox" aria-label="Enable fallback rule" onchange="toggleFallbackRule('${escapeHtml(rule.id)}', this.checked)" ${rule.enabled ? 'checked' : ''} class="sr-only peer">
              <div class="w-8 h-4 bg-slate-700 peer-focus:outline-none rounded-full peer peer-checked:after:translate-x-full peer-checked:after:border-white after:content-[''] after:absolute after:top-[2px] after:left-[2px] after:bg-white after:border-gray-300 after:border after:rounded-full after:h-3 after:w-3 after:transition-all peer-checked:bg-indigo-600"></div>
            </label>
            <button onclick="deleteFallbackRule('${escapeHtml(rule.id)}')" class="text-slate-400 hover:text-rose-400 p-1.5 transition rounded-lg hover:bg-rose-500/10" title="Delete Rule">
              <i class="fa-solid fa-trash-can text-xs"></i>
            </button>
          </div>
        </div>
      `).join('');
    }

    function updateModelFallbackUI(routing) {
      const isEnabled = Boolean(routing?.enable_model_fallback);
      const toggle = document.getElementById('settingsToggleModelFallback');
      if (toggle) toggle.checked = isEnabled;
      const rules = routing?.fallback_rules || [];
      const activeCount = rules.filter(r => r.enabled).length;
      const badge = document.getElementById('settingsModelFallbackBadge');
      if (badge) {
        if (!isEnabled) {
          badge.innerText = 'Strict Mode (No Silent Downgrade)';
          badge.className = 'text-xs font-mono font-semibold px-3 py-1 rounded-full bg-emerald-500/20 text-emerald-300 border border-emerald-500/30';
        } else {
          badge.innerText = `${activeCount} Active Fallback Rule${activeCount === 1 ? '' : 's'}`;
          badge.className = 'text-xs font-mono font-semibold px-3 py-1 rounded-full bg-amber-500/20 text-amber-300 border border-amber-500/30';
        }
      }
      renderFallbackRulesList();
      updateAiStudioGuardUI(routing);
    }

    function updateAiStudioGuardUI(routing) {
      const r = routing || {};
      const guardEnabled = r.aistudio_thinking_guard_enabled !== false;
      const setVal = (id, val) => { const el = document.getElementById(id); if (el) el.value = val; };
      const setChk = (id, val) => { const el = document.getElementById(id); if (el) el.checked = Boolean(val); };
      setChk('toggleAiStudioGuard', guardEnabled);
      setVal('aiStudioMinLow', r.aistudio_min_tokens_low ?? 2048);
      setVal('aiStudioMinMed', r.aistudio_min_tokens_medium ?? 4096);
      setVal('aiStudioMinHigh', r.aistudio_min_tokens_high ?? 8192);
      setVal('aiStudioMinXHigh', r.aistudio_min_tokens_xhigh ?? 16384);
      setChk('toggleAiStudioAutoDowngrade', r.aistudio_auto_downgrade_thinking !== false);
      setVal('aiStudioDowngradeThreshold', r.aistudio_auto_downgrade_threshold ?? 128);
      setVal('aiStudioMax503Retries', r.aistudio_max_503_retries ?? 1);
      const badge = document.getElementById('settingsAiStudioGuardBadge');
      if (badge) {
        badge.innerText = guardEnabled ? 'GUARD ON' : 'OFF';
        badge.className = guardEnabled
          ? 'text-xs font-mono font-semibold px-3 py-1 rounded-full bg-emerald-500/20 text-emerald-300 border border-emerald-500/30'
          : 'text-xs font-mono font-semibold px-3 py-1 rounded-full bg-slate-800 text-slate-400 border border-slate-700';
      }
    }

    async function handleModelFallbackSettingsChange() {
      const isEnabled = document.getElementById('settingsToggleModelFallback')?.checked ?? false;
      try {
        const payload = {
          ...(rawRoutingSettings || {}),
          enable_model_fallback: isEnabled,
        };
        const res = await fetch('/api/providers/routing', {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify(payload)
        });
        if (!res.ok) throw new Error(await res.text());
        const data = await res.json();
        rawRoutingSettings = data.routing || payload;
        updateModelFallbackUI(rawRoutingSettings);
        showToast(`Fallback rules ${isEnabled ? 'enabled' : 'disabled (Strict Mode Active)'}`, 'success');
      } catch (err) {
        showToast('Failed to update fallback settings: ' + err.message, 'error');
      }
    }

    async function openAddFallbackRuleModal() {
      await _ensureModalsLoaded();
      const srcSel = document.getElementById('ruleSourceModelSelect');
      const tgtSel = document.getElementById('ruleTargetModelSelect');
      if (!srcSel || !tgtSel) return;

      const googleModels = [
        { id: 'claude-sonnet-5-5-high', name: 'Claude 5.5 Sonnet (High)' },
        { id: 'claude-opus-4-6', name: 'Claude 4.6 Opus (Thinking)' },
        { id: 'claude-sonnet-5-5-high', name: 'Claude 5.5 Sonnet' },
        { id: 'gemini-4-hydrogen-high', name: 'Gemini 4 Hydrogen' },
        { id: 'gemini-4-neon-high', name: 'Gemini 4 Neon' },
        { id: 'gemini-4-hydrogen-high', name: 'Gemini 4 Hydrogen' },
        { id: 'gemini-4-neon-high', name: 'Gemini 4 Neon (High)' },
        { id: 'gemini-2.0-flash-lite', name: 'Gemini 2.0 Flash Lite' },
      ];

      let extModels = [];
      (rawProvidersData || []).forEach(p => {
        if (p.models && p.models.length > 0) {
          p.models.forEach(m => {
            const fullId = m.id.includes('/') ? m.id : `${p.id}/${m.id}`;
            extModels.push({
              id: fullId,
              name: `${p.name}: ${m.name || m.display_name || m.id}`
            });
          });
        }
      });

      let srcHtml = '<optgroup label="Google Antigravity Models">';
      googleModels.forEach(m => {
        srcHtml += `<option value="${escapeHtml(m.id)}">${escapeHtml(m.name)}</option>`;
      });
      srcHtml += '</optgroup>';
      if (extModels.length > 0) {
        srcHtml += '<optgroup label="External Provider Models">';
        extModels.forEach(m => {
          srcHtml += `<option value="${escapeHtml(m.id)}">${escapeHtml(m.name)}</option>`;
        });
        srcHtml += '</optgroup>';
      }
      srcSel.innerHTML = srcHtml;

      let tgtHtml = '';
      if (extModels.length > 0) {
        tgtHtml += '<optgroup label="External Provider Models (Recommended Backups)">';
        extModels.forEach(m => {
          tgtHtml += `<option value="${escapeHtml(m.id)}">${escapeHtml(m.name)}</option>`;
        });
        tgtHtml += '</optgroup>';
      }
      tgtHtml += '<optgroup label="Google Models">';
      googleModels.forEach(m => {
        tgtHtml += `<option value="${escapeHtml(m.id)}">${escapeHtml(m.name)}</option>`;
      });
      tgtHtml += '</optgroup>';
      tgtSel.innerHTML = tgtHtml;

      document.getElementById('addFallbackRuleModal')?.classList.remove('hidden');
    }

    function closeAddFallbackRuleModal() {
      document.getElementById('addFallbackRuleModal')?.classList.add('hidden');
    }

    async function saveNewFallbackRule() {
      const src = document.getElementById('ruleSourceModelSelect')?.value;
      const tgt = document.getElementById('ruleTargetModelSelect')?.value;
      if (!src || !tgt) {
        showToast('Please select both source and target models', 'error');
        return;
      }
      if (src === tgt) {
        showToast('Source and backup model cannot be identical', 'error');
        return;
      }

      const existingRules = rawRoutingSettings?.fallback_rules || [];
      const newRule = {
        id: 'rule_' + Math.random().toString(36).slice(2, 10),
        source_model: src,
        target_model: tgt,
        enabled: true
      };
      const updatedRules = [...existingRules, newRule];

      try {
        const payload = {
          ...(rawRoutingSettings || {}),
          enable_model_fallback: true,
          fallback_rules: updatedRules
        };
        const res = await fetch('/api/providers/routing', {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify(payload)
        });
        if (!res.ok) throw new Error(await res.text());
        const data = await res.json();
        rawRoutingSettings = data.routing || payload;
        updateModelFallbackUI(rawRoutingSettings);
        closeAddFallbackRuleModal();
        showToast(`Added fallback rule: ${src} ➔ ${tgt}`, 'success');
      } catch (err) {
        showToast('Failed to save fallback rule: ' + err.message, 'error');
      }
    }

    async function toggleFallbackRule(ruleId, isChecked) {
      const rules = (rawRoutingSettings?.fallback_rules || []).map(r => {
        if (r.id === ruleId) return { ...r, enabled: isChecked };
        return r;
      });
      try {
        const payload = { ...(rawRoutingSettings || {}), fallback_rules: rules };
        const res = await fetch('/api/providers/routing', {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify(payload)
        });
        if (!res.ok) throw new Error(await res.text());
        const data = await res.json();
        rawRoutingSettings = data.routing || payload;
        updateModelFallbackUI(rawRoutingSettings);
        showToast(`Rule ${isChecked ? 'enabled' : 'disabled'}`, 'info');
      } catch (err) {
        showToast('Failed to toggle rule: ' + err.message, 'error');
      }
    }

    async function deleteFallbackRule(ruleId) {
      const rules = (rawRoutingSettings?.fallback_rules || []).filter(r => r.id !== ruleId);
      try {
        const payload = { ...(rawRoutingSettings || {}), fallback_rules: rules };
        const res = await fetch('/api/providers/routing', {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify(payload)
        });
        if (!res.ok) throw new Error(await res.text());
        const data = await res.json();
        rawRoutingSettings = data.routing || payload;
        updateModelFallbackUI(rawRoutingSettings);
        showToast('Fallback rule deleted', 'success');
      } catch (err) {
        showToast('Failed to delete rule: ' + err.message, 'error');
      }
    }

    let loadAccountsInFlight = null;

    async function loadAccounts(isSilent = false) {
      if (loadAccountsInFlight) {
        return loadAccountsInFlight;
      }
      const dot = document.getElementById('autoRefreshDot');
      if (isSilent && dot && autoRefreshIntervalId) {
        dot.className = 'w-2 h-2 rounded-full bg-amber-400 animate-ping';
      }
      loadAccountsInFlight = (async () => {
        try {
          const pAcc = window.__initAccountsP; window.__initAccountsP = null;
          const pCli = window.__initCliActiveP; window.__initCliActiveP = null;
          const pProv = window.__initProvidersP; window.__initProvidersP = null;
          const [res, cliRes, provRes] = await Promise.all([
            pAcc || fetch('/api/accounts'),
            pCli || fetch('/api/accounts/cli-active').catch(() => null),
            pProv || fetch('/api/providers').catch(() => null),
          ]);
          if (!res.ok) {
            throw new Error(`HTTP ${res.status}`);
          }
          const data = await res.json();
          currentRoutingStrategy = data.routing_strategy || 'primary';
          updateRoutingStrategyUI(currentRoutingStrategy);
          rawAccountsData = data.accounts || [];
          const validAccountIds = new Set(rawAccountsData.map(a => a.account_id));
          for (const selId of Array.from(selectedBatchAccountIds)) {
            if (!validAccountIds.has(selId)) selectedBatchAccountIds.delete(selId);
          }
          if (cliRes && cliRes.ok) {
            const cliData = await cliRes.json();
            cliActiveInfo = cliData || { cli: null, ide: null };
            cliActiveAccountId = cliData?.cli?.account_id || null;
            standaloneActiveAccountId = cliData?.standalone?.account_id || null;
            ideActiveAccountId = cliData?.ide?.account_id || null;
          }
          if (provRes && provRes.ok) {
            const provData = await provRes.json();
            rawProvidersData = sortProvidersByEcosystem(provData.providers || []);
            rawRoutingSettings = provData.routing || { enable_external_failover: false, fallback_model: null, enable_model_fallback: false, model_fallback_target: 'gemini-4-hydrogen-high', model_fallbacks: {} };
            updateModelFallbackUI(rawRoutingSettings);
          }
          renderAccounts();
          if (currentActiveTab === 'playground') {
            renderModelCatalog(document.getElementById('modelSearchInput')?.value || '');
          }
          if (currentActiveTab === 'analytics') {
            renderAnalytics();
          }
        } catch (err) {
          console.error("Accounts load failed", err);
        } finally {
          loadAccountsInFlight = null;
          if (isSilent && dot && autoRefreshIntervalId) {
            setTimeout(() => {
              if (autoRefreshIntervalId) {
                dot.className = 'w-2 h-2 rounded-full bg-emerald-400 animate-pulse';
              }
            }, 400);
          }
        }
      })();
      return loadAccountsInFlight;
    }

    // Render Analytics Dashboard Tab
    function renderAnalytics() {
      const container = document.getElementById('analyticsContent');
      if (!container) return;

      if (!rawAccountsData || rawAccountsData.length === 0) {
        container.innerHTML = `
          <div class="p-8 rounded-2xl bg-dark-card border border-dark-border text-center text-slate-500 text-sm">
            <i class="fa-solid fa-circle-notch fa-spin text-indigo-400 text-2xl mb-3 block"></i>
            Loading pool telemetry and quota analytics...
          </div>
        `;
        return;
      }

      let totalReqs = 0;
      let totalActive = 0;
      let totalPaused = 0;
      let totalExhausted = 0;
      let sumGemini = 0;
      let countGemini = 0;
      let sumClaude = 0;
      let countClaude = 0;

      rawAccountsData.forEach(acc => {
        const isEnabled = acc.enabled !== false;
        const isApiKey = acc.auth_method === 'api_key';
        if (isEnabled) totalActive++; else totalPaused++;
        const reqs = acc.total_requests || 0;
        totalReqs += reqs;

        if (!isApiKey) {
          const q = acc.quota_details || {};
          const g = q.gemini ? Math.round(q.gemini.percent ?? (q.gemini.fraction * 100)) : 100;
          const c = (q['3p'] || q.claude) ? Math.round((q['3p']||q.claude).percent ?? ((q['3p']||q.claude).fraction * 100)) : 100;
          const isRateLimited = Boolean(acc.rate_limited || (acc.rate_limited_models && Object.keys(acc.rate_limited_models).length > 0));
          const isModelExhausted = (g <= 0 && c <= 0);

          if (isRateLimited || isModelExhausted) {
            totalExhausted++;
          }

          if (isEnabled) {
            sumGemini += g;
            countGemini++;
            sumClaude += c;
            countClaude++;
          }
        }
      });

      const avgGemini = countGemini > 0 ? Math.round(sumGemini / countGemini) : 100;
      const avgClaude = countClaude > 0 ? Math.round(sumClaude / countClaude) : 100;
      const readyAccounts = Math.max(0, totalActive - totalExhausted);

      let html = `
        <!-- Top Analytics KPI Grid -->
        <div class="grid grid-cols-2 lg:grid-cols-4 gap-4">
          <div class="glass-card p-5 space-y-1">
            <div class="text-[11px] font-mono text-slate-400 uppercase tracking-wider flex items-center justify-between">
              <span>Total Requests</span>
              <div class="w-7 h-7 rounded-lg bg-indigo-500/10 border border-indigo-500/20 flex items-center justify-center">
                <i class="fa-solid fa-bolt text-indigo-400 text-xs"></i>
              </div>
            </div>
            <div class="text-2xl font-bold font-mono text-white">${totalReqs.toLocaleString()}</div>
            <div class="text-[11px] text-slate-400">Processed across ${rawAccountsData.length} accounts</div>
          </div>

          <div class="glass-card p-5 space-y-1">
            <div class="text-[11px] font-mono text-slate-400 uppercase tracking-wider flex items-center justify-between">
              <span>Gemini Pool Quota</span>
              <div class="w-7 h-7 rounded-lg bg-blue-500/10 border border-blue-500/20 flex items-center justify-center">
                <i class="fa-brands fa-google text-blue-400 text-xs"></i>
              </div>
            </div>
            <div class="text-2xl font-bold font-mono ${avgGemini > 50 ? 'text-emerald-400' : (avgGemini > 20 ? 'text-amber-400' : 'text-red-400')}">${avgGemini}%</div>
            <div class="text-[11px] text-slate-400">Active pool capacity</div>
          </div>

          <div class="glass-card p-5 space-y-1">
            <div class="text-[11px] font-mono text-slate-400 uppercase tracking-wider flex items-center justify-between">
              <span>Claude & GPT (3P) Quota</span>
              <div class="w-7 h-7 rounded-lg bg-purple-500/10 border border-purple-500/20 flex items-center justify-center">
                <i class="fa-solid fa-brain text-purple-400 text-xs"></i>
              </div>
            </div>
            <div class="text-2xl font-bold font-mono ${avgClaude > 50 ? 'text-emerald-400' : (avgClaude > 20 ? 'text-amber-400' : 'text-red-400')}">${avgClaude}%</div>
            <div class="text-[11px] text-slate-400">Active pool capacity</div>
          </div>

          <div class="glass-card p-5 space-y-1">
            <div class="text-[11px] font-mono text-slate-400 uppercase tracking-wider flex items-center justify-between">
              <span>Pool Availability</span>
              <div class="w-7 h-7 rounded-lg bg-emerald-500/10 border border-emerald-500/20 flex items-center justify-center">
                <i class="fa-solid fa-shield-check text-emerald-400 text-xs"></i>
              </div>
            </div>
            <div class="text-2xl font-bold font-mono text-emerald-400">${readyAccounts} / ${totalActive} Ready</div>
            <div class="text-[11px] text-slate-400">${totalExhausted} limited, ${totalPaused} paused (${rawAccountsData.length} total)</div>
          </div>
        </div>

        <!-- Request Distribution Across Accounts -->
        <div class="glass-card p-6 space-y-4">
          <div class="flex flex-col sm:flex-row sm:items-center justify-between gap-3 border-b border-white/[0.06] pb-3.5">
            <div>
              <h3 class="text-base font-bold text-white flex items-center">
                <i class="fa-solid fa-chart-pie mr-2 text-indigo-400"></i> Traffic Distribution & Load Balancing
              </h3>
              <p class="text-xs text-slate-400 mt-0.5">
                Live telemetry of how incoming requests are distributed across active pool accounts via intelligent round-robin and quota prioritization.
              </p>
            </div>
            <div class="flex items-center space-x-2 shrink-0">
              <div class="flex items-center glass-well p-0.5 text-xs rounded-xl">
                <button onclick="setRoutingStrategy('primary')" class="px-2.5 py-1 rounded-lg font-medium text-xs transition flex items-center space-x-1 ${currentRoutingStrategy === 'primary' ? 'bg-indigo-600 text-white shadow-sm' : 'text-slate-400 hover:text-white'}" title="Primary Account Priority (Failover to pool on 429)">
                  <i class="fa-solid fa-star text-[10px] text-amber-400"></i>
                  <span>Primary</span>
                </button>
                <button onclick="setRoutingStrategy('round_robin')" class="px-2.5 py-1 rounded-lg font-medium text-xs transition flex items-center space-x-1 ${currentRoutingStrategy === 'round_robin' ? 'bg-emerald-700 text-white shadow-sm' : 'text-slate-400 hover:text-white'}" title="Rotate requests across all active pool accounts in round-robin fashion">
                  <i class="fa-solid fa-rotate text-[10px]"></i>
                  <span>Round-Robin</span>
                </button>
                <button onclick="setRoutingStrategy('balanced')" class="px-2.5 py-1 rounded-lg font-medium text-xs transition flex items-center space-x-1 ${currentRoutingStrategy === 'balanced' ? 'bg-cyan-700 text-white shadow-sm' : 'text-slate-400 hover:text-white'}" title="Balanced / Least Recently Used (Spreads load across accounts with lowest request count)">
                  <i class="fa-solid fa-scale-balanced text-[10px]"></i>
                  <span>Balanced</span>
                </button>
              </div>
              <span class="text-xs font-mono px-2.5 py-1 rounded-xl glass-well text-slate-300">
                <b class="text-indigo-400 font-bold">${totalReqs}</b> total requests
              </span>
            </div>
          </div>

          ${totalReqs === 0 ? `
            <!-- Informational Pool Readiness State -->
            <div class="p-3.5 rounded-xl glass-well text-xs flex flex-col sm:flex-row sm:items-center justify-between gap-3 shadow-sm border border-indigo-500/20">
              <div class="flex items-center space-x-2.5 min-w-0">
                <span class="w-2.5 h-2.5 rounded-full bg-emerald-400 animate-pulse shrink-0"></span>
                <span class="text-slate-300 font-medium">Pool Standby: <b class="text-white">${totalActive} active accounts</b> ready for ${currentRoutingStrategy === 'round_robin' ? 'automatic round-robin rotation' : 'primary priority routing'}</span>
              </div>
              <button onclick="switchTab('playground')" class="self-start sm:self-auto text-[11px] px-3 py-1.5 rounded-lg bg-indigo-600 hover:bg-indigo-500 text-white font-semibold transition flex items-center space-x-1.5 shadow-sm">
                <i class="fa-solid fa-terminal text-[10px]"></i>
                <span>Test in Playground</span>
              </button>
            </div>
          ` : ''}

          <div class="space-y-3 pt-1">
      `;

      rawAccountsData.forEach(acc => {
        const reqs = acc.total_requests || 0;
        const pct = totalReqs > 0 ? Math.round((reqs / totalReqs) * 100) : 0;
        const isApiKey = acc.auth_method === 'api_key';
        const isEnabled = acc.enabled !== false;
        const qDetails = acc.quota_details || {};
        const geminiQ = qDetails.gemini || { percent: 100, fraction: 1.0 };
        const geminiPct = Math.round(geminiQ.percent ?? (geminiQ.fraction * 100));

        // Robust Avatar / Initial Badge
        const avatarHtml = renderAvatar(acc, 'w-7 h-7', 'text-xs');

        // Role & Routing Label
        let roleBadge = '';
        if (!isEnabled) {
          roleBadge = '<span class="text-[10px] px-2 py-0.5 rounded-full bg-slate-800 text-slate-400 border border-slate-700 font-mono">Paused</span>';
        } else if (currentRoutingStrategy === 'round_robin') {
          roleBadge = acc.is_primary 
            ? '<span class="text-[10px] px-2 py-0.5 rounded-full bg-emerald-500/20 text-emerald-300 font-semibold border border-emerald-500/30 flex items-center space-x-1 font-mono"><i class="fa-solid fa-rotate text-emerald-400 text-[9px]"></i><span>Round-Robin (Primary)</span></span>'
            : '<span class="text-[10px] px-2 py-0.5 rounded-full bg-emerald-500/10 text-emerald-400 font-medium border border-emerald-500/20 flex items-center space-x-1 font-mono"><i class="fa-solid fa-rotate text-emerald-400 text-[9px]"></i><span>Round-Robin Active</span></span>';
        } else if (acc.is_primary) {
          roleBadge = '<span class="text-[10px] px-2 py-0.5 rounded-full bg-indigo-500/20 text-indigo-300 font-semibold border border-indigo-500/30 flex items-center space-x-1 font-mono"><i class="fa-solid fa-star text-amber-400 text-[9px]"></i><span>Primary (Priority 1)</span></span>';
        } else if (isApiKey) {
          roleBadge = '<span class="text-[10px] px-2 py-0.5 rounded-full bg-amber-500/10 text-amber-300 font-medium border border-amber-500/20 font-mono">PayG Fallback</span>';
        } else {
          roleBadge = '<span class="text-[10px] px-2 py-0.5 rounded-full bg-slate-700/60 text-slate-300 font-medium border border-slate-600 font-mono">Failover Backup</span>';
        }

        html += `
          <div class="p-3.5 rounded-xl glass-well space-y-2 hover:border-white/[0.15] transition">
            <div class="flex flex-col sm:flex-row sm:items-center justify-between gap-2 text-xs">
              <div class="flex items-center space-x-2.5 min-w-0">
                ${avatarHtml}
                <div class="min-w-0">
                  <div class="flex items-center flex-wrap gap-1.5">
                    <span class="font-bold text-slate-200 truncate max-w-[180px] sm:max-w-[240px]">${acc.name || acc.email}</span>
                    ${roleBadge}
                  </div>
                  <div class="text-[11px] text-slate-400 font-mono truncate">${acc.email}</div>
                </div>
              </div>
              <div class="flex items-center space-x-3 font-mono text-xs self-end sm:self-auto shrink-0">
                <span class="text-slate-400">${reqs.toLocaleString()} reqs</span>
                <span class="font-bold ${totalReqs > 0 ? 'text-indigo-400' : 'text-slate-500'}">${totalReqs > 0 ? pct + '%' : 'Standby'}</span>
              </div>
            </div>
            <div class="w-full h-2 bg-black/40 rounded-full overflow-hidden border border-white/[0.05]">
              <div class="h-full bg-gradient-to-r from-indigo-500 via-purple-500 to-pink-500 rounded-full transition-all duration-500" style="width: ${totalReqs > 0 ? pct : (isEnabled ? Math.max(geminiPct, 15) : 0)}%; opacity: ${totalReqs > 0 ? 1 : 0.4}"></div>
            </div>
          </div>
        `;
      });

      html += `
          </div>
        </div>

        <!-- Dual Quota Telemetry Matrix -->
        <div class="glass-card p-6 space-y-4">
          <div class="flex items-center justify-between border-b border-white/[0.06] pb-3">
            <h3 class="text-base font-bold text-white flex items-center">
              <i class="fa-solid fa-gauge-high mr-2 text-purple-400"></i> Dual Quota & Rolling Window Status
            </h3>
            <span class="text-xs text-slate-400 font-mono">Real-time Google CloudCode sync</span>
          </div>
          <p class="text-xs text-slate-400 leading-relaxed">
            Antigravity enforces dual limits: a 5-hour rolling request window and a 7-day weekly reset cap. When an account depletes its 5h window, the proxy seamlessly fails over to other accounts.
          </p>

          <div class="grid grid-cols-1 md:grid-cols-2 gap-4 pt-2">
      `;

      rawAccountsData.forEach(acc => {
        const isApiKey = acc.auth_method === 'api_key';
        if (isApiKey) return;
        const isEnabled = acc.enabled !== false;
        const qDetails = acc.quota_details || {};
        const geminiQ = qDetails.gemini || { percent: 100, fraction: 1.0 };
        const claudeQ = qDetails['3p'] || qDetails.claude || { percent: 100, fraction: 1.0 };
        const claudeAvailable = claudeQ.available !== false && claudeQ.window !== 'n/a';

        const geminiPct = Math.round(geminiQ.percent ?? (geminiQ.fraction * 100));
        const claudePct = claudeAvailable ? Math.round(claudeQ.percent ?? (claudeQ.fraction * 100)) : 0;

        const geminiWindow = geminiQ.window || '5h';
        const claudeWindow = claudeQ.window || 'weekly';

        const gemini5h = geminiQ['5h'];
        const geminiWk = geminiQ['weekly'];
        const hasGemini5h = !gemini5h || gemini5h.available !== false;
        const gemini5hPct = gemini5h ? Math.round(gemini5h.percent ?? (gemini5h.fraction * 100)) : geminiPct;
        const geminiWkPct = geminiWk ? Math.round(geminiWk.percent ?? (geminiWk.fraction * 100)) : geminiPct;

        const claude5h = claudeQ['5h'];
        const claudeWk = claudeQ['weekly'];
        const claude5hPct = claude5h ? Math.round(claude5h.percent ?? (claude5h.fraction * 100)) : claudePct;
        const claudeWkPct = claudeWk ? Math.round(claudeWk.percent ?? (claudeWk.fraction * 100)) : claudePct;

        const gemini5hReset = gemini5h?.reset_time || (geminiWindow === '5h' ? geminiQ.reset_time : null);
        const geminiWkReset = geminiWk?.reset_time || (geminiWindow === 'weekly' ? geminiQ.reset_time : null);

        const claude5hReset = claude5h?.reset_time || (claudeWindow === '5h' ? claudeQ.reset_time : null);
        const claudeWkReset = claudeWk?.reset_time || (claudeWindow === 'weekly' ? claudeQ.reset_time : null);

        const geminiCooldown = (acc.rate_limited_models && acc.rate_limited_models.gemini) ? acc.rate_limited_models.gemini : (geminiQ.cooldown_seconds || 0);
        const claudeCooldown = claudeAvailable ? ((acc.rate_limited_models && (acc.rate_limited_models['3p'] || acc.rate_limited_models.claude)) ? (acc.rate_limited_models['3p'] || acc.rate_limited_models.claude) : (claudeQ.cooldown_seconds || 0)) : 0;
        const maxCooldown = Math.max(
          acc.rate_limited_models && Object.keys(acc.rate_limited_models).length > 0
            ? Math.max(0, ...Object.values(acc.rate_limited_models))
            : 0,
          geminiCooldown,
          claudeCooldown
        );
        const formatCooldown = (s) => {
          if (!s || s <= 0) return '0s';
          if (s < 60) return `${Math.round(s)}s`;
          if (s < 3600) {
            const m = Math.floor(s / 60);
            const sec = Math.round(s % 60);
            return sec > 0 ? `${m}m ${sec}s` : `${m}m`;
          }
          const h = Math.floor(s / 3600);
          const m = Math.round((s % 3600) / 60);
          return m > 0 ? `${h}h ${m}m` : `${h}h`;
        };
        const isRateLimited = (geminiCooldown > 0 && (!claudeAvailable || claudeCooldown > 0)) || (Boolean(acc.rate_limited) && geminiPct <= 0 && (!claudeAvailable || claudePct <= 0));
        const isExhausted = (geminiPct <= 0 && (!claudeAvailable || claudePct <= 0));

        let statusBadge = '';
        if (isExhausted) {
          statusBadge = '<span class="text-[10px] font-mono px-2 py-0.5 rounded-full bg-red-500/10 text-red-400 border border-red-500/20">Exhausted</span>';
        } else if (isRateLimited) {
          statusBadge = `<span class="text-[10px] font-mono px-2 py-0.5 rounded-full bg-amber-500/10 text-amber-400 border border-amber-500/20 flex items-center gap-1"><i class="fa-solid fa-clock-rotate-left text-[9px]"></i>Cooldown (${formatCooldown(maxCooldown)})</span>`;
        } else if (geminiPct > 20 && (!claudeAvailable || claudePct > 20)) {
          statusBadge = '<span class="text-[10px] font-mono px-2 py-0.5 rounded-full bg-emerald-500/10 text-emerald-400 border border-emerald-500/20">Ready</span>';
        } else if (geminiPct > 0 || (claudeAvailable && claudePct > 0)) {
          statusBadge = '<span class="text-[10px] font-mono px-2 py-0.5 rounded-full bg-indigo-500/10 text-indigo-400 border border-indigo-500/20">Active (Partial)</span>';
        } else {
          statusBadge = '<span class="text-[10px] font-mono px-2 py-0.5 rounded-full bg-amber-500/10 text-amber-400 border border-amber-500/20">Constrained</span>';
        }

        html += `
          <div class="p-4 rounded-xl glass-well space-y-3.5 ${!isEnabled ? 'opacity-60' : ''}">
            <div class="flex items-center justify-between text-xs border-b border-white/[0.06] pb-2">
              <div class="flex items-center space-x-2 min-w-0">
                ${renderAvatar(acc, 'w-6 h-6', 'text-[10px]')}
                <div class="min-w-0">
                  <div class="font-bold text-slate-200 truncate">${acc.name || acc.email}</div>
                  <div class="text-[10px] text-slate-500 font-mono truncate">${acc.email}</div>
                </div>
              </div>
              <div class="flex items-center space-x-1 shrink-0">
                ${!isEnabled ? '<span class="text-[10px] font-mono px-2 py-0.5 rounded-full bg-slate-800 text-slate-400 border border-slate-700">Paused</span>' : statusBadge}
              </div>
            </div>

            <!-- Gemini Dual Window Quota -->
            <div class="space-y-1.5">
              <div class="flex justify-between text-xs text-slate-400">
                <span class="flex items-center space-x-1.5">
                  <i class="fa-brands fa-google text-blue-400 text-[11px]"></i>
                  <span class="font-medium text-slate-300">Gemini</span>
                  <span class="text-[9px] px-1.5 py-0.5 rounded-md bg-white/[0.05] border border-white/[0.08] text-indigo-300 font-mono">${geminiWindow === 'weekly' ? 'Weekly Limit' : '5h Window'}</span>
                </span>
                <span class="font-bold font-mono ${geminiPct <= 0 ? 'text-red-400' : (geminiPct > 20 ? 'text-slate-200' : 'text-amber-400')}">${geminiPct}%</span>
              </div>
              <div class="w-full h-2 bg-black/40 rounded-full overflow-hidden mt-1 border border-white/[0.06] shadow-inner">
                <div class="h-full ${geminiPct <= 0 ? 'bg-red-500' : (geminiPct > 30 ? 'bg-indigo-500' : 'bg-amber-500')} rounded-full transition-all" style="width: ${Math.max(0, Math.min(100, geminiPct))}%"></div>
              </div>
              ${hasGemini5h ? `
                <div class="grid grid-cols-2 gap-2 text-[10px] font-mono text-slate-400 pt-0.5">
                  <div class="bg-black/30 px-2 py-1 rounded-lg border border-white/[0.05] flex justify-between items-center">
                    <span class="text-slate-500">5h: <b class="${gemini5hPct <= 0 ? 'text-red-400' : 'text-slate-300'}">${gemini5hPct}%</b></span>
                    <span class="text-[9px] text-slate-400">${formatResetBadge(gemini5hReset, gemini5hPct, '5h')}</span>
                  </div>
                  <div class="bg-black/30 px-2 py-1 rounded-lg border border-white/[0.05] flex justify-between items-center">
                    <span class="text-slate-500">Wk: <b class="${geminiWkPct <= 0 ? 'text-red-400' : 'text-slate-300'}">${geminiWkPct}%</b></span>
                    <span class="text-[9px] text-slate-400">${formatResetBadge(geminiWkReset, geminiWkPct, 'Wk')}</span>
                  </div>
                </div>
              ` : `
                <div class="bg-black/30 px-2 py-1 rounded-lg border border-white/[0.05] flex justify-between items-center text-[10px] font-mono text-slate-400">
                  <span class="text-slate-500">Weekly: <b class="${geminiWkPct <= 0 ? 'text-red-400' : 'text-slate-300'}">${geminiWkPct}%</b></span>
                  <span class="text-[9px] text-slate-400">${formatResetBadge(geminiWkReset, geminiWkPct, 'Wk')}</span>
                </div>
              `}
            </div>

            <!-- Claude & GPT 3P Dual Window Quota -->
            ${claudeAvailable ? `
              <div class="space-y-1.5 pt-1">
                <div class="flex justify-between text-xs text-slate-400">
                  <span class="flex items-center space-x-1.5">
                    <i class="fa-solid fa-brain text-purple-400 text-[11px]"></i>
                    <span class="font-medium text-slate-300">Claude & GPT</span>
                    <span class="text-[9px] px-1.5 py-0.5 rounded-md bg-white/[0.05] border border-white/[0.08] text-purple-300 font-mono">${claudeWindow === '5h' ? '5h Window' : 'Weekly Cap'}</span>
                  </span>
                  <span class="font-bold font-mono ${claudePct <= 0 ? 'text-red-400' : (claudePct > 20 ? 'text-slate-200' : 'text-amber-400')}">${claudePct}%</span>
                </div>
                <div class="w-full h-2 bg-black/40 rounded-full overflow-hidden mt-1 border border-white/[0.06] shadow-inner">
                  <div class="h-full ${claudePct <= 0 ? 'bg-red-500' : (claudePct > 30 ? 'bg-purple-500' : 'bg-amber-500')} rounded-full transition-all" style="width: ${Math.max(0, Math.min(100, claudePct))}%"></div>
                </div>
                <div class="grid grid-cols-2 gap-2 text-[10px] font-mono text-slate-400 pt-0.5">
                  <div class="bg-black/30 px-2 py-1 rounded-lg border border-white/[0.05] flex justify-between items-center">
                    <span class="text-slate-500">5h: <b class="${claude5hPct <= 0 ? 'text-red-400' : 'text-slate-300'}">${claude5hPct}%</b></span>
                    <span class="text-[9px] text-slate-400">${formatResetBadge(claude5hReset, claude5hPct, '5h')}</span>
                  </div>
                  <div class="bg-black/30 px-2 py-1 rounded-lg border border-white/[0.05] flex justify-between items-center">
                    <span class="text-slate-500">Wk: <b class="${claudeWkPct <= 0 ? 'text-red-400' : 'text-slate-300'}">${claudeWkPct}%</b></span>
                    <span class="text-[9px] text-slate-400">${formatResetBadge(claudeWkReset, claudeWkPct, 'Wk')}</span>
                  </div>
                </div>
              </div>
            ` : `
              <div class="pt-1 flex items-center justify-between text-[11px] text-slate-500 bg-black/20 px-2.5 py-1.5 rounded-lg border border-white/[0.04]">
                <span class="flex items-center gap-1.5"><i class="fa-solid fa-brain text-slate-500 text-[10px]"></i><span>Claude & GPT</span></span>
                <span class="font-mono text-[10px]">Not on Free Tier</span>
              </div>
            `}
          </div>
        `;
      });

      html += `
          </div>
        </div>
      `;

      container.innerHTML = html;
    }

    function renderAccounts() {
      const container = document.getElementById('accountsContainer');
      const searchQ = (document.getElementById('accountSearchInput')?.value || '').toLowerCase().trim();
      const sortMode = document.getElementById('accountSortSelect')?.value || 'default';

      updateCompanyPillStyles();

      // Calculate KPI stats & global per-company totals (unaffected by active filters)
      let totalAll = rawAccountsData.length;
      let totalOAuth = 0;
      let totalApiKey = 0;
      let totalWeb = 0;
      let totalExhausted = 0;
      let totalRequests = 0;
      let sumGeminiPct = 0;
      let sumClaudePct = 0;
      let oauthWithQuotaCount = 0;
      let oauthWithClaudeCount = 0;

      rawAccountsData.forEach(acc => {
        const isEnabled = acc.enabled !== false;
        const isApiKey = acc.auth_method === 'api_key';
        const isWeb = acc.auth_method === 'gemini_web';
        totalRequests += (acc.total_requests || 0);

        const qDetails = acc.quota_details || {};
        const geminiQ = qDetails.gemini || { percent: 100, fraction: 1.0 };
        const claudeQ = qDetails['3p'] || qDetails.claude || { percent: 100, fraction: 1.0 };
        const claudeAvailable = claudeQ.available !== false && claudeQ.window !== 'n/a';
        const geminiPct = Math.round(geminiQ.percent ?? (geminiQ.fraction * 100));
        const claudePct = claudeAvailable ? Math.round(claudeQ.percent ?? (claudeQ.fraction * 100)) : 0;

        if (isWeb) totalWeb++;
        else if (isApiKey) totalApiKey++;
        else {
          totalOAuth++;
          if (isEnabled) {
            sumGeminiPct += geminiPct;
            oauthWithQuotaCount++;
            if (claudeAvailable) {
              sumClaudePct += claudePct;
              oauthWithClaudeCount++;
            }
          }
        }

        if (!isApiKey && !isWeb && (geminiPct <= 0 && (!claudeAvailable || claudePct <= 0))) {
          totalExhausted++;
        }
      });

      // Update KPI overview stats
      const avgGeminiQuota = oauthWithQuotaCount > 0 ? Math.round(sumGeminiPct / oauthWithQuotaCount) : 100;
      const avgClaudeQuota = oauthWithClaudeCount > 0 ? Math.round(sumClaudePct / oauthWithClaudeCount) : null;
      const kpiTotalReqs = document.getElementById('kpiTotalRequests');
      const kpiGeminiPool = document.getElementById('kpiPoolHealth');
      const kpiClaudePool = document.getElementById('kpiClaudePoolHealth');
      if (kpiTotalReqs) kpiTotalReqs.innerText = totalRequests.toLocaleString();
      if (kpiGeminiPool) {
        kpiGeminiPool.innerText = `${avgGeminiQuota}%`;
        kpiGeminiPool.className = `cortex-kpi-value font-mono tabular-nums truncate ${avgGeminiQuota > 50 ? 'text-emerald-400' : (avgGeminiQuota > 20 ? 'text-amber-400' : 'text-red-400')}`;
      }
      const sidebarPct = document.getElementById('sidebarPoolHealthPct');
      const sidebarBar = document.getElementById('sidebarPoolHealthBar');
      if (sidebarPct) sidebarPct.innerText = `${avgGeminiQuota}%`;
      if (sidebarBar) sidebarBar.style.width = `${Math.max(0, Math.min(100, avgGeminiQuota))}%`;
      if (kpiClaudePool) {
        if (avgClaudeQuota === null) {
          kpiClaudePool.innerText = 'N/A';
          kpiClaudePool.className = 'cortex-kpi-value font-mono tabular-nums truncate text-zinc-400';
        } else {
          kpiClaudePool.innerText = `${avgClaudeQuota}%`;
          kpiClaudePool.className = `cortex-kpi-value font-mono tabular-nums truncate ${avgClaudeQuota > 50 ? 'text-emerald-400' : (avgClaudeQuota > 20 ? 'text-amber-400' : 'text-red-400')}`;
        }
      }

      // Partition external providers by company
      const extByCompany = {
        openai: [],
        anthropic: [],
        deepseek: [],
        mistral: [],
        local: [],
        gateways: [],
      };
      (rawProvidersData || []).forEach(p => {
        const comp = classifyProviderCompany(p);
        if (extByCompany[comp]) extByCompany[comp].push(p);
      });

      const totalExternal = rawProvidersData.length;
      if (document.getElementById('countAll')) document.getElementById('countAll').innerText = totalAll + totalExternal;
      if (document.getElementById('navActivePoolCounter')) document.getElementById('navActivePoolCounter').innerText = totalAll;
      if (document.getElementById('countGoogle')) document.getElementById('countGoogle').innerText = totalAll;
      if (document.getElementById('countOpenAI')) document.getElementById('countOpenAI').innerText = extByCompany.openai.length;
      if (document.getElementById('countAnthropic')) document.getElementById('countAnthropic').innerText = extByCompany.anthropic.length;
      if (document.getElementById('countDeepSeek')) document.getElementById('countDeepSeek').innerText = extByCompany.deepseek.length;
      if (document.getElementById('countMistral')) document.getElementById('countMistral').innerText = extByCompany.mistral.length;
      if (document.getElementById('countLocal')) document.getElementById('countLocal').innerText = extByCompany.local.length;
      if (document.getElementById('countGateways')) document.getElementById('countGateways').innerText = extByCompany.gateways.length;

      document.getElementById('accountPoolCount').innerText = `${totalAll + totalExternal} source${(totalAll + totalExternal) === 1 ? '' : 's'}`;

      // Render dynamic Level-2 method filter pills based on selected company
      renderMethodFilterPills();

      // Always sync Playground account dropdown
      populatePlaygroundAccounts();

      // Filter Google accounts by currentMethodFilter & searchQ
      const filteredGoogle = rawAccountsData.filter(acc => {
        if (currentCompanyFilter !== 'all' && currentCompanyFilter !== 'google') return false;
        const isApiKey = acc.auth_method === 'api_key';
        const isWeb = acc.auth_method === 'gemini_web';
        if (currentMethodFilter === 'oauth' && (isApiKey || isWeb)) return false;
        if (currentMethodFilter === 'apikey' && !isApiKey) return false;
        if (currentMethodFilter === 'web' && !isWeb) return false;
        if (currentMethodFilter === 'local') return false;

        if (currentMethodFilter === 'exhausted') {
          if (isApiKey || isWeb) return false;
          const qDetails = acc.quota_details || {};
          const geminiQ = qDetails.gemini || { percent: 100, fraction: 1.0 };
          const claudeQ = qDetails['3p'] || qDetails.claude || { percent: 100, fraction: 1.0 };
          const claudeAvailable = claudeQ.available !== false && claudeQ.window !== 'n/a';
          const geminiPct = Math.round(geminiQ.percent ?? (geminiQ.fraction * 100));
          const claudePct = claudeAvailable ? Math.round(claudeQ.percent ?? (claudeQ.fraction * 100)) : 0;
          if (geminiPct > 0 || (claudeAvailable && claudePct > 0)) return false;
        }

        if (searchQ) {
          const name = (acc.name || '').toLowerCase();
          const email = (acc.email || '').toLowerCase();
          const proj = (acc.project_id || '').toLowerCase();
          const authStr = isWeb ? 'web' : (isApiKey ? 'api key' : 'oauth');
          if (!name.includes(searchQ) && !email.includes(searchQ) && !proj.includes(searchQ) && !authStr.includes(searchQ)) {
            return false;
          }
        }
        return true;
      });

      // Sort Google accounts cleanly
      filteredGoogle.sort((a, b) => {
        if (sortMode === 'quota-desc' || sortMode === 'quota-asc') {
          const getAvgQuota = (acc) => {
            if (acc.auth_method === 'api_key' || acc.auth_method === 'gemini_web') return 100;
            const q = acc.quota_details || {};
            const gQ = q.gemini || {};
            const cQ = q['3p'] || q.claude || {};
            const cAvail = cQ.available !== false && cQ.window !== 'n/a';
            const g5h = gQ['5h'] != null ? Math.round(gQ['5h'].percent ?? (gQ['5h'].fraction * 100)) : (gQ.percent ?? 100);
            const gWk = gQ['weekly'] != null ? Math.round(gQ['weekly'].percent ?? (gQ['weekly'].fraction * 100)) : (gQ.percent ?? 100);
            if (!cAvail) return Math.min(g5h, gWk);
            const c5h = cQ['5h'] != null ? Math.round(cQ['5h'].percent ?? (cQ['5h'].fraction * 100)) : (cQ.percent ?? 100);
            const cWk = cQ['weekly'] != null ? Math.round(cQ['weekly'].percent ?? (cQ['weekly'].fraction * 100)) : (cQ.percent ?? 100);
            return (Math.min(g5h, gWk) + Math.min(c5h, cWk)) / 2;
          };
          const diff = getAvgQuota(b) - getAvgQuota(a);
          return sortMode === 'quota-desc' ? diff : -diff;
        }
        if (sortMode === 'reqs-desc') return (b.total_requests || 0) - (a.total_requests || 0);
        if (sortMode === 'name-asc') return (a.name || a.email || '').localeCompare(b.name || b.email || '');

        if (a.is_primary && !b.is_primary) return -1;
        if (!a.is_primary && b.is_primary) return 1;
        const rankAuth = (x) => (x.auth_method === 'gemini_web' ? 1 : (x.auth_method === 'api_key' ? 2 : 0));
        return rankAuth(a) - rankAuth(b);
      });

      const filterAndSortProviders = (list) => {
        const out = list.filter(p => {
          const m = classifyProviderMethod(p);
          if (currentMethodFilter === 'oauth' || currentMethodFilter === 'exhausted') return false;
          if (currentMethodFilter === 'web' && m !== 'web') return false;
          if (currentMethodFilter === 'apikey' && m !== 'apikey') return false;
          if (currentMethodFilter === 'local' && m !== 'local') return false;
          if (searchQ) {
            const pName = (p.name || '').toLowerCase();
            const pId = (p.id || '').toLowerCase();
            const pUrl = (p.base_url || '').toLowerCase();
            const pModels = (p.models || []).map(md => (md.name || md.id || '').toLowerCase()).join(' ');
            if (!pName.includes(searchQ) && !pId.includes(searchQ) && !pUrl.includes(searchQ) && !pModels.includes(searchQ)) {
              return false;
            }
          }
          return true;
        });
        out.sort((a, b) => {
          if (sortMode === 'name-asc') return (a.name || a.id || '').localeCompare(b.name || b.id || '');
          const aEn = a.enabled !== false ? 0 : 1;
          const bEn = b.enabled !== false ? 0 : 1;
          if (aEn !== bEn) return aEn - bEn;
          const aWeb = classifyProviderMethod(a) === 'web' ? 0 : 1;
          const bWeb = classifyProviderMethod(b) === 'web' ? 0 : 1;
          if (aWeb !== bWeb) return aWeb - bWeb;
          return (a.name || a.id || '').localeCompare(b.name || b.id || '');
        });
        return out;
      };

      const matchedOpenAI = (currentCompanyFilter === 'all' || currentCompanyFilter === 'openai') ? filterAndSortProviders(extByCompany.openai) : [];
      const matchedAnthropic = (currentCompanyFilter === 'all' || currentCompanyFilter === 'anthropic') ? filterAndSortProviders(extByCompany.anthropic) : [];
      const matchedDeepSeek = (currentCompanyFilter === 'all' || currentCompanyFilter === 'deepseek') ? filterAndSortProviders(extByCompany.deepseek) : [];
      const matchedMistral = (currentCompanyFilter === 'all' || currentCompanyFilter === 'mistral') ? filterAndSortProviders(extByCompany.mistral || []) : [];
      const matchedLocal = (currentCompanyFilter === 'all' || currentCompanyFilter === 'local') ? filterAndSortProviders(extByCompany.local) : [];
      const matchedGateways = (currentCompanyFilter === 'all' || currentCompanyFilter === 'gateways') ? filterAndSortProviders(extByCompany.gateways) : [];

      if (totalAll === 0 && totalExternal === 0) {
        container.innerHTML = '<div class="p-8 rounded-2xl glass-card text-center text-slate-400 text-sm">No accounts or external providers found. Click "Add Account" to connect one.</div>';
        return;
      }

      const sectionsHtml = [];
      const isGrid = currentAccountView === 'grid';
      const isSpecificCompany = currentCompanyFilter !== 'all';
      const shouldCapInitial = (
        typeof _accountsFullyExpanded !== 'undefined' &&
        !_accountsFullyExpanded &&
        !searchQ &&
        currentCompanyFilter === 'all' &&
        currentMethodFilter === 'all' &&
        sortMode === 'default' &&
        (filteredGoogle.length > 3 || totalExternal > 0)
      );

      if (shouldCapInitial) {
        const googleSlice = filteredGoogle.slice(0, 3);
        const totalItems = totalAll + totalExternal;
        const shownCount = googleSlice.length;
        const remainingCount = Math.max(0, totalItems - shownCount);
        const staticGrid = document.getElementById('accountsGrid');
        const staticHeader = document.getElementById('googleStaticHeader');
        if (staticGrid && staticHeader && isGrid) {
          const countEl = document.getElementById('googleStaticCount');
          if (countEl) {
            countEl.textContent = String(filteredGoogle.length);
            countEl.classList.remove('hidden');
          }
          // Preserve static #googleStaticHeader & LCP <p> node (never destroy & recreate!)
          staticGrid.innerHTML = googleSlice.map(acc => renderAccountCard(acc)).join('');
          const sentinel = document.getElementById('accountsLoadMoreSentinel');
          if (sentinel) {
            if (remainingCount > 0) {
              sentinel.classList.remove('hidden');
              sentinel.innerHTML = `<button type="button" onclick="expandAllAccountsNow()" class="corp-btn corp-btn-secondary px-4 h-10 text-xs font-medium"><span>Showing ${shownCount} of ${totalItems} accounts &amp; providers — Scroll or click to show ${remainingCount} more</span></button>`;
            } else {
              sentinel.classList.add('hidden');
              sentinel.innerHTML = '';
            }
          }
          updateBatchButtons();
          return;
        }
        sectionsHtml.push(renderUnifiedGoogleSection(googleSlice, isGrid));
        if (remainingCount > 0) {
          sectionsHtml.push(`
            <div id="accountsLoadMoreSentinel" class="flex items-center justify-center py-6" style="min-height:96px">
              <button type="button" onclick="expandAllAccountsNow()" class="corp-btn corp-btn-secondary px-4 h-10 text-xs font-medium">
                <span>Showing ${shownCount} of ${totalItems} accounts &amp; providers — Scroll or click to show ${remainingCount} more</span>
              </button>
            </div>
          `);
        }
        container.innerHTML = `<div class="space-y-6">${sectionsHtml.join('')}</div>`;
        updateBatchButtons();
        return;
      }

      // 1. Google (Unified: OAuth + Gemini Web + AI Studio Key)
      if ((currentCompanyFilter === 'all' || currentCompanyFilter === 'google') &&
          (filteredGoogle.length > 0 || (isSpecificCompany && currentMethodFilter === 'all') || (!searchQ && currentMethodFilter === 'all' && totalAll > 0) || (isSpecificCompany && filteredGoogle.length === 0))) {
        sectionsHtml.push(renderUnifiedGoogleSection(filteredGoogle, isGrid));
      }

      // 2. OpenAI (Unified: ChatGPT Web + OpenAI Direct API)
      if ((currentCompanyFilter === 'all' || currentCompanyFilter === 'openai') &&
          (matchedOpenAI.length > 0 || isSpecificCompany)) {
        sectionsHtml.push(renderProviderEcosystemSection({
          sectionId: 'openai',
          title: 'OpenAI & ChatGPT',
          icon: 'fa-solid fa-brain',
          iconColor: { bg: 'bg-emerald-500/15', border: 'border-emerald-500/30', text: 'text-emerald-400', pillBg: 'bg-emerald-500/20', pillText: 'text-emerald-300', pillBorder: 'border-emerald-500/30', addBtnBg: 'bg-emerald-700 hover:bg-emerald-600' },
          count: matchedOpenAI.length,
          desc: 'ChatGPT Web Sessions (Zero-Auth / Sentinel PoW) & OpenAI Direct API Keys',
          addTab: 'openai',
          providers: matchedOpenAI,
          showFailoverBanner: false,
          isGrid
        }));
      }

      // 3. Anthropic (Claude API & Web)
      if ((currentCompanyFilter === 'all' || currentCompanyFilter === 'anthropic') &&
          (matchedAnthropic.length > 0 || isSpecificCompany)) {
        sectionsHtml.push(renderProviderEcosystemSection({
          sectionId: 'anthropic',
          title: 'Anthropic Claude',
          icon: 'fa-solid fa-cube',
          iconColor: { bg: 'bg-amber-500/15', border: 'border-amber-500/30', text: 'text-amber-400', pillBg: 'bg-amber-500/20', pillText: 'text-amber-300', pillBorder: 'border-amber-500/30', addBtnBg: 'bg-amber-600 hover:bg-amber-500' },
          count: matchedAnthropic.length,
          desc: 'Direct Anthropic Messages API (Claude 3.7 Sonnet, 3.5 Haiku, Opus) & Web Sessions',
          addTab: 'anthropic',
          providers: matchedAnthropic,
          showFailoverBanner: false,
          isGrid
        }));
      }

      // 4. DeepSeek (Unified: DeepSeek Web + Direct API)
      if ((currentCompanyFilter === 'all' || currentCompanyFilter === 'deepseek') &&
          (matchedDeepSeek.length > 0 || isSpecificCompany)) {
        sectionsHtml.push(renderProviderEcosystemSection({
          sectionId: 'deepseek',
          title: 'DeepSeek AI',
          icon: 'fa-solid fa-atom',
          iconColor: { bg: 'bg-cyan-500/15', border: 'border-cyan-500/30', text: 'text-cyan-400', pillBg: 'bg-cyan-500/20', pillText: 'text-cyan-300', pillBorder: 'border-cyan-500/30', addBtnBg: 'bg-cyan-700 hover:bg-cyan-600' },
          count: matchedDeepSeek.length,
          desc: 'DeepSeek Web Sessions (WASM PoW) & Direct API Keys (V3 / R1)',
          addTab: 'deepseek',
          providers: matchedDeepSeek,
          showFailoverBanner: false,
          isGrid
        }));
      }

      // 4b. Mistral AI (Unified: Mistral Web + Direct API)
      if ((currentCompanyFilter === 'all' || currentCompanyFilter === 'mistral') &&
          (matchedMistral.length > 0 || isSpecificCompany)) {
        sectionsHtml.push(renderProviderEcosystemSection({
          sectionId: 'mistral',
          title: 'Mistral AI',
          icon: 'fa-solid fa-wind',
          iconColor: { bg: 'bg-orange-500/15', border: 'border-orange-500/30', text: 'text-orange-400', pillBg: 'bg-orange-500/20', pillText: 'text-orange-300', pillBorder: 'border-orange-500/30', addBtnBg: 'bg-orange-700 hover:bg-orange-600' },
          count: matchedMistral.length,
          desc: 'Mistral Web Sessions (Work / Code) & Direct Mistral API Keys',
          addTab: 'mistral',
          providers: matchedMistral,
          showFailoverBanner: false,
          isGrid
        }));
      }

      // 5. Local AI (Ollama, LM Studio)
      if ((currentCompanyFilter === 'all' || currentCompanyFilter === 'local') &&
          (matchedLocal.length > 0 || isSpecificCompany)) {
        sectionsHtml.push(renderProviderEcosystemSection({
          sectionId: 'local',
          title: 'Local AI Servers',
          icon: 'fa-solid fa-server',
          iconColor: { bg: 'bg-teal-500/15', border: 'border-teal-500/30', text: 'text-teal-400', pillBg: 'bg-teal-500/20', pillText: 'text-teal-300', pillBorder: 'border-teal-500/30', addBtnBg: 'bg-teal-600 hover:bg-teal-500' },
          count: matchedLocal.length,
          desc: 'Local offline LLMs (Ollama on localhost:11434, LM Studio) — zero latency & private',
          addTab: 'ollama',
          providers: matchedLocal,
          showFailoverBanner: false,
          isGrid
        }));
      }

      // 6. Cloud Gateways & Auto-Failover
      if ((currentCompanyFilter === 'all' || currentCompanyFilter === 'gateways') &&
          (matchedGateways.length > 0 || isSpecificCompany)) {
        sectionsHtml.push(renderProviderEcosystemSection({
          sectionId: 'gateways',
          title: 'Cloud Gateways & Failover Hubs',
          icon: 'fa-solid fa-cloud-bolt',
          iconColor: { bg: 'bg-purple-500/15', border: 'border-purple-500/30', text: 'text-purple-400', pillBg: 'bg-purple-500/20', pillText: 'text-purple-300', pillBorder: 'border-purple-500/30', addBtnBg: 'bg-purple-600 hover:bg-purple-500' },
          count: matchedGateways.length,
          desc: 'OpenRouter, Groq, NVIDIA NIM & 429 automatic failover hubs',
          addTab: 'external',
          providers: matchedGateways,
          showFailoverBanner: true,
          isGrid
        }));
      }

      if (sectionsHtml.length === 0) {
        container.innerHTML = `
          <div class="p-8 rounded-2xl glass-card text-center space-y-2.5 text-slate-400 text-xs sm:text-sm">
            <i class="fa-solid fa-filter-circle-xmark text-2xl text-slate-500 block"></i>
            <p>No providers match the active filter${searchQ ? ` "<span class="text-white font-semibold">${escapeHtml(searchQ)}</span>"` : ''}.</p>
            <button type="button" onclick="setCompanyFilter('all'); clearAccountSearch();" class="px-3 py-1.5 rounded-xl glass-pill text-indigo-300 hover:text-white text-xs font-semibold transition">
              Reset Filters
            </button>
          </div>
        `;
        updateBatchButtons();
        return;
      }

      container.innerHTML = `<div class="space-y-8">${sectionsHtml.join('')}</div>`;
      updateBatchButtons();
    }

    // Section collapse/expand
    function toggleSection(sectionKey, event) {
      if (event && event.target && event.target.closest('[onclick]') && event.target.closest('[onclick]') !== event.currentTarget) return;
      if (collapsedSections.has(sectionKey)) {
        collapsedSections.delete(sectionKey);
      } else {
        collapsedSections.add(sectionKey);
      }
      renderAccounts();
    }

    function collapseAllSections() {
      ['google', 'openai', 'anthropic', 'deepseek', 'local', 'gateways', 'oauth', 'web', 'apikey', 'external'].forEach(t => collapsedSections.add(t));
      renderAccounts();
    }

    function expandAllSections() {
      collapsedSections.clear();
      renderAccounts();
    }

    async function toggleSectionAccounts(sectionKey, enable) {
      if (['openai', 'anthropic', 'deepseek', 'local', 'gateways', 'external'].includes(sectionKey)) {
        return toggleProviderGroup(sectionKey, enable);
      }
      let targets = rawAccountsData;
      if (sectionKey === 'oauth') {
        targets = rawAccountsData.filter(a => a.auth_method === 'consumer' || (!a.auth_method && !a.api_key));
      } else if (sectionKey === 'web') {
        targets = rawAccountsData.filter(a => a.auth_method === 'gemini_web');
      } else if (sectionKey === 'apikey') {
        targets = rawAccountsData.filter(a => a.auth_method === 'api_key');
      } else if (sectionKey === 'google') {
        if (currentMethodFilter === 'oauth') targets = rawAccountsData.filter(a => a.auth_method === 'consumer' || (!a.auth_method && !a.api_key));
        else if (currentMethodFilter === 'web') targets = rawAccountsData.filter(a => a.auth_method === 'gemini_web');
        else if (currentMethodFilter === 'apikey') targets = rawAccountsData.filter(a => a.auth_method === 'api_key');
        else targets = rawAccountsData;
      }
      if (targets.length === 0) return;
      const action = enable ? 'enable' : 'disable';
      showToast(`${enable ? 'Enabling' : 'Disabling'} ${targets.length} Google account(s)...`, 'info');
      try {
        await Promise.all(targets.map(acc =>
          fetch(`/api/accounts/${encodeURIComponent(acc.account_id)}/toggle`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ enabled: enable })
          })
        ));
        showToast(`Google accounts ${action}d!`, 'success');
        await loadAccounts();
        await loadModels();
      } catch (err) {
        showToast(`Error: ${err.message}`, 'error');
      }
    }

    function renderSubGroupHeader({ id, providerSection, providerMethod, title, icon, iconColor, badgeColor, desc, addTab, addLabel, count }) {
      const enableClick = id
        ? `toggleSectionAccounts('${id}', true)`
        : (providerSection ? `toggleProviderGroup('${providerSection}', true${providerMethod ? `, '${providerMethod}'` : ''})` : '');
      const disableClick = id
        ? `toggleSectionAccounts('${id}', false)`
        : (providerSection ? `toggleProviderGroup('${providerSection}', false${providerMethod ? `, '${providerMethod}'` : ''})` : '');
      return `
        <div class="flex items-center justify-between gap-3 pt-3 pb-1.5 border-b border-white/[0.06] mb-3">
          <div class="flex items-center space-x-2.5 min-w-0">
            <div class="w-6 h-6 rounded-lg ${iconColor || 'bg-slate-500/15 border-slate-500/30 text-slate-300'} flex items-center justify-center text-xs shrink-0 border shadow-xs">
              <i class="${icon}"></i>
            </div>
            <span class="text-xs font-bold text-slate-200 tracking-wide font-sans">${title}</span>
            <span class="text-[10px] font-mono font-bold px-2 py-0.5 rounded-full ${badgeColor || 'bg-white/[0.08] text-slate-300 border-white/[0.06]'} border shrink-0">${count}</span>
            ${desc ? `<span class="text-[10px] text-slate-400 font-mono hidden md:inline truncate">· ${desc}</span>` : ''}
          </div>
          <div class="flex items-center gap-1.5 shrink-0">
            ${enableClick ? `
            <button type="button" onclick="${enableClick}" class="text-[10px] px-2 py-1 rounded-xl glass-pill hover:bg-emerald-500/20 hover:text-emerald-300 text-slate-300 font-medium transition flex items-center space-x-1" title="Enable all ${title}">
              <i class="fa-solid fa-play text-emerald-400 text-[8px]"></i>
              <span>Enable</span>
            </button>
            <button type="button" onclick="${disableClick}" class="text-[10px] px-2 py-1 rounded-xl glass-pill hover:bg-amber-500/20 hover:text-amber-300 text-slate-300 font-medium transition flex items-center space-x-1" title="Disable all ${title}">
              <i class="fa-solid fa-pause text-amber-400 text-[8px]"></i>
              <span>Disable</span>
            </button>
            ` : ''}
            ${addTab ? `
            <button type="button" onclick="openAddAccountModal('${addTab}')" class="text-[10px] font-semibold px-2.5 py-1 rounded-xl glass-pill hover:bg-white/[0.08] text-slate-300 border border-white/[0.08] transition flex items-center space-x-1 shrink-0 active:scale-95 shadow-sm">
              <i class="fa-solid fa-plus text-[9px] text-slate-400"></i>
              <span>${addLabel || 'Add'}</span>
            </button>
            ` : ''}
          </div>
        </div>
      `;
    }

    function renderUnifiedGoogleSection(items, isGrid) {
      const sectionKey = 'google';
      const isCollapsed = collapsedSections.has(sectionKey);
      const addTargetTab = currentMethodFilter === 'web' ? 'web' : (currentMethodFilter === 'apikey' ? 'apikey' : 'oauth');
      const addBtnLabel = currentMethodFilter === 'web' ? 'Add Web Session' : (currentMethodFilter === 'apikey' ? 'Add API Key' : 'Add Google');

      const oauthCnt = items.filter(a => a.auth_method !== 'gemini_web' && a.auth_method !== 'api_key').length;
      const webCnt = items.filter(a => a.auth_method === 'gemini_web').length;
      const keyCnt = items.filter(a => a.auth_method === 'api_key').length;
      const enabledCount = items.filter(a => a.enabled !== false).length;
      const disabledCount = items.length - enabledCount;

      const breakdownParts = [];
      if (oauthCnt > 0) breakdownParts.push(`${oauthCnt} OAuth`);
      if (webCnt > 0) breakdownParts.push(`${webCnt} Web`);
      if (keyCnt > 0) breakdownParts.push(`${keyCnt} Key${keyCnt === 1 ? '' : 's'}`);
      const breakdownBadge = breakdownParts.length > 0
        ? `<span class="text-[10px] text-slate-400 font-mono hidden sm:inline">${breakdownParts.join(' · ')}</span>`
        : '';
      const summaryBadge = `<span class="text-[10px] text-slate-400 font-mono">${enabledCount} enabled${disabledCount > 0 ? `, ${disabledCount} paused` : ''}</span>`;

      let agyActivePills = '';
      const cliAcc = items.find(a => a.account_id === cliActiveAccountId);
      const ideAcc = items.find(a => a.account_id === ((typeof ideActiveAccountId !== 'undefined') ? ideActiveAccountId : window.ideActiveAccountId));
      const hubAcc = items.find(a => a.account_id === standaloneActiveAccountId);
      const accountTargets = new Map();
      if (cliAcc) {
        if (!accountTargets.has(cliAcc.account_id)) accountTargets.set(cliAcc.account_id, { acc: cliAcc, targets: [] });
        accountTargets.get(cliAcc.account_id).targets.push('CLI');
      }
      if (hubAcc) {
        if (!accountTargets.has(hubAcc.account_id)) accountTargets.set(hubAcc.account_id, { acc: hubAcc, targets: [] });
        accountTargets.get(hubAcc.account_id).targets.push('Hub');
      }
      if (ideAcc) {
        if (!accountTargets.has(ideAcc.account_id)) accountTargets.set(ideAcc.account_id, { acc: ideAcc, targets: [] });
        accountTargets.get(ideAcc.account_id).targets.push('IDE');
      }
      accountTargets.forEach(({ acc, targets }) => {
        const isCli = targets.includes('CLI');
        const isHub = targets.includes('Hub');
        const pillColor = isCli
          ? 'bg-emerald-500/15 text-emerald-400 border-emerald-500/30'
          : (isHub ? 'bg-cyan-500/15 text-cyan-400 border-cyan-500/30' : 'bg-purple-500/15 text-purple-400 border-purple-500/30');
        const dotColor = isCli ? 'bg-emerald-400' : (isHub ? 'bg-cyan-400' : 'bg-purple-400');
        const label = targets.join('+');
        agyActivePills += `<span class="text-[10px] font-mono px-2 py-0.5 rounded-full ${pillColor} border flex items-center space-x-1 shrink-0" title="Active session in ${targets.join(', ')}"><span class="w-1.5 h-1.5 rounded-full ${dotColor} animate-pulse"></span><span>${label}: <b class="text-white">${acc.name || acc.email}</b></span></span>`;
      });

      let html = `
        <div class="space-y-0 pt-1" id="acc-section-google">
          <div class="flex flex-col sm:flex-row sm:items-center justify-between gap-2 pb-2.5 border-b border-white/[0.08] cursor-pointer group" onclick="toggleSection('google', event)">
            <div class="flex items-center space-x-2.5 min-w-0 flex-1">
              <div class="w-9 h-9 rounded-xl bg-blue-500/15 border border-blue-500/30 flex items-center justify-center text-blue-400 text-sm shrink-0 shadow-sm">
                <i class="fa-brands fa-google"></i>
              </div>
              <div class="min-w-0 flex-1">
                <div class="flex items-center space-x-2 flex-wrap gap-y-1">
                  <h3 class="text-sm sm:text-base font-bold text-white tracking-tight truncate">Google</h3>
                  <span class="text-[10px] font-mono px-2 py-0.5 rounded-full bg-blue-500/20 text-blue-300 border border-blue-500/30 font-bold shrink-0">${items.length}</span>
                  ${breakdownBadge}
                  ${agyActivePills}
                  ${isCollapsed ? summaryBadge : ''}
                </div>
                <p class="text-[11px] text-slate-400 mt-0.5 truncate">Antigravity OAuth 2.0 (Claude & Gemini), Gemini Web Sessions & AI Studio API Keys</p>
              </div>
            </div>
            <div class="flex items-center gap-1.5 shrink-0" onclick="event.stopPropagation()">
              <button onclick="toggleSectionAccounts('google', true)" class="text-[10px] px-2.5 py-1 rounded-xl glass-pill hover:bg-emerald-500/20 hover:text-emerald-300 text-slate-300 font-medium transition flex items-center space-x-1" title="Enable all visible Google accounts">
                <i class="fa-solid fa-play text-emerald-400 text-[9px]"></i>
                <span>Enable</span>
              </button>
              <button onclick="toggleSectionAccounts('google', false)" class="text-[10px] px-2.5 py-1 rounded-xl glass-pill hover:bg-amber-500/20 hover:text-amber-300 text-slate-300 font-medium transition flex items-center space-x-1" title="Disable all visible Google accounts">
                <i class="fa-solid fa-pause text-amber-400 text-[9px]"></i>
                <span>Disable</span>
              </button>
              <button onclick="openAddAccountModal('${addTargetTab}')" class="text-xs px-3 py-1.5 rounded-xl bg-blue-600 hover:bg-blue-500 text-white font-semibold transition flex items-center space-x-1.5 shadow-md active:scale-95">
                <i class="fa-solid fa-plus text-[10px]"></i>
                <span>${addBtnLabel}</span>
              </button>
              <button class="text-slate-500 hover:text-white p-1 transition group-hover:text-slate-300" title="${isCollapsed ? 'Expand' : 'Collapse'}">
                <i class="fa-solid ${isCollapsed ? 'fa-chevron-down' : 'fa-chevron-up'} text-[11px]"></i>
              </button>
            </div>
          </div>
      `;

      if (isCollapsed) {
        html += '</div>';
        return html;
      }

      html += '<div class="space-y-3.5 pt-3.5">';
      if (items.length === 0) {
        html += `
          <div class="p-6 rounded-2xl glass-card text-center space-y-2 text-xs text-slate-400 border-dashed border-white/[0.1]">
            <p>No Google accounts match the selected filter.</p>
            <button onclick="openAddAccountModal('${addTargetTab}')" class="text-xs px-3 py-1.5 rounded-xl glass-pill hover:bg-white/[0.08] text-slate-200 border border-white/[0.1] font-medium inline-flex items-center space-x-1.5 transition">
              <i class="fa-solid fa-plus text-[10px]"></i>
              <span>${addBtnLabel}</span>
            </button>
          </div>
        </div></div>`;
        return html;
      }

      const oauthItems = items.filter(a => a.auth_method !== 'gemini_web' && a.auth_method !== 'api_key');
      const webItems = items.filter(a => a.auth_method === 'gemini_web');
      const keyItems = items.filter(a => a.auth_method === 'api_key');

      const googleGroups = [
        {
          id: 'oauth',
          title: 'OAuth Accounts',
          icon: 'fa-solid fa-shield-halved',
          iconColor: 'bg-indigo-500/15 border-indigo-500/30 text-indigo-400',
          badgeColor: 'bg-indigo-500/20 text-indigo-300 border-indigo-500/30',
          desc: 'Antigravity OAuth 2.0 · Claude & Gemini Quotas',
          addTab: 'google_oauth',
          addLabel: 'Add OAuth',
          items: oauthItems,
        },
        {
          id: 'web',
          title: 'Gemini Web Sessions',
          icon: 'fa-solid fa-globe',
          iconColor: 'bg-teal-500/15 border-teal-500/30 text-teal-400',
          badgeColor: 'bg-teal-500/20 text-teal-300 border-teal-500/30',
          desc: 'Gemini Advanced Web · Cookie Auth',
          addTab: 'google_web',
          addLabel: 'Add Web Session',
          items: webItems,
        },
        {
          id: 'apikey',
          title: 'Google AI Studio Keys',
          icon: 'fa-solid fa-key',
          iconColor: 'bg-amber-500/15 border-amber-500/30 text-amber-400',
          badgeColor: 'bg-amber-500/20 text-amber-300 border-amber-500/30',
          desc: 'Google AI Studio Direct API Keys · PayG / Tier 1',
          addTab: 'google_apikey',
          addLabel: 'Add API Key',
          items: keyItems,
        },
      ].filter(g => g.items.length > 0);

      const hasMultipleGroups = googleGroups.length > 1;

      if (isGrid) {
        if (hasMultipleGroups) {
          html += '<div class="space-y-6">';
          googleGroups.forEach(grp => {
            html += `
              <div class="space-y-3">
                ${renderSubGroupHeader({ ...grp, count: grp.items.length })}
                <div class="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4">
                  ${grp.items.map(acc => renderAccountCard(acc)).join('')}
                </div>
              </div>
            `;
          });
          html += '</div></div></div>';
        } else {
          html += '<div class="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4">';
          items.forEach(acc => { html += renderAccountCard(acc); });
          html += '</div></div></div>';
        }
      } else {
        if (hasMultipleGroups) {
          html += '<div class="space-y-6">';
          googleGroups.forEach(grp => {
            html += `
              <div class="space-y-3">
                ${renderSubGroupHeader({ ...grp, count: grp.items.length })}
                <div class="overflow-x-auto rounded-2xl border border-dark-border bg-dark-card shadow-sm custom-scrollbar">
                  <table class="w-full text-left text-xs">
                    <thead class="bg-slate-900/80 text-slate-400 border-b border-dark-border uppercase font-mono text-[10px]">
                      <tr>
                        <th class="w-8 px-3 py-3 text-center"><input type="checkbox" onchange="toggleSelectAllBatch(this)" class="w-3.5 h-3.5 rounded bg-slate-900 border-slate-700 text-indigo-600 focus:ring-0 cursor-pointer" title="Select All"></th>
                        <th class="px-4 py-3">Account / Identity</th>
                        <th class="px-3 py-3">Auth / Tier</th>
                        <th class="px-3 py-3">Last Active Model</th>
                        <th class="px-4 py-3">Status / Quota</th>
                        <th class="px-4 py-3">Claude & 3P Quota</th>
                        <th class="px-3 py-3 text-center">Reqs</th>
                        <th class="px-4 py-3 text-right">Actions</th>
                      </tr>
                    </thead>
                    <tbody class="divide-y divide-slate-800/80 text-slate-300 font-sans">
                      ${grp.items.map(acc => renderAccountTableRow(acc)).join('')}
                    </tbody>
                  </table>
                </div>
              </div>
            `;
          });
          html += '</div></div></div>';
        } else {
          html += `
            <div class="overflow-x-auto rounded-2xl border border-dark-border bg-dark-card shadow-sm custom-scrollbar">
              <table class="w-full text-left text-xs">
                <thead class="bg-slate-900/80 text-slate-400 border-b border-dark-border uppercase font-mono text-[10px]">
                  <tr>
                    <th class="w-8 px-3 py-3 text-center"><input type="checkbox" onchange="toggleSelectAllBatch(this)" class="w-3.5 h-3.5 rounded bg-slate-900 border-slate-700 text-indigo-600 focus:ring-0 cursor-pointer" title="Select All"></th>
                    <th class="px-4 py-3">Account / Identity</th>
                    <th class="px-3 py-3">Auth / Tier</th>
                    <th class="px-3 py-3">Last Active Model</th>
                    <th class="px-4 py-3">Status / Quota</th>
                    <th class="px-4 py-3">Claude & 3P Quota</th>
                    <th class="px-3 py-3 text-center">Reqs</th>
                    <th class="px-4 py-3 text-right">Actions</th>
                  </tr>
                </thead>
                <tbody class="divide-y divide-slate-800/80 text-slate-300 font-sans">
                  ${items.map(acc => renderAccountTableRow(acc)).join('')}
                </tbody>
              </table>
            </div></div></div>
          `;
        }
      }
      return html;
    }

    function renderSection(title, icon, iconColor, count, desc, addType, items, isGrid) {
      const esc = typeof escapeHtml === 'function'
        ? escapeHtml
        : (v => String(v ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&#39;'));
      let addBtnText = addType === 'web' ? '+ Add Web Session' : (addType === 'apikey' ? '+ Add API Key' : '+ Add OAuth');
      let addBtnColor = addType === 'web' ? 'bg-teal-600 hover:bg-teal-500' : (addType === 'apikey' ? 'bg-amber-600 hover:bg-amber-500' : 'bg-indigo-600 hover:bg-indigo-500');
      const sectionId = 'acc-section-' + addType;
      const isCollapsed = collapsedSections.has(addType);

      // Collapsed summary: show enabled/disabled counts
      const enabledCount = items.filter(a => a.enabled !== false).length;
      const disabledCount = items.length - enabledCount;
      const summaryBadge = `<span class="text-[10px] text-slate-400 font-mono">${enabledCount} enabled${disabledCount > 0 ? `, ${disabledCount} paused` : ''}</span>`;

      // Find active AGY accounts for oauth section
      let agyActivePills = '';
      if (addType === 'oauth') {
        const cliAcc = items.find(a => a.account_id === cliActiveAccountId);
        const ideAcc = items.find(a => a.account_id === ((typeof ideActiveAccountId !== 'undefined') ? ideActiveAccountId : window.ideActiveAccountId));
        const hubAcc = items.find(a => a.account_id === standaloneActiveAccountId);

        const accountTargets = new Map();
        if (cliAcc) {
          if (!accountTargets.has(cliAcc.account_id)) accountTargets.set(cliAcc.account_id, { acc: cliAcc, targets: [] });
          accountTargets.get(cliAcc.account_id).targets.push('CLI');
        }
        if (hubAcc) {
          if (!accountTargets.has(hubAcc.account_id)) accountTargets.set(hubAcc.account_id, { acc: hubAcc, targets: [] });
          accountTargets.get(hubAcc.account_id).targets.push('Hub');
        }
        if (ideAcc) {
          if (!accountTargets.has(ideAcc.account_id)) accountTargets.set(ideAcc.account_id, { acc: ideAcc, targets: [] });
          accountTargets.get(ideAcc.account_id).targets.push('IDE');
        }

        accountTargets.forEach(({ acc, targets }) => {
          const isCli = targets.includes('CLI');
          const isHub = targets.includes('Hub');
          const pillColor = isCli
            ? 'bg-emerald-500/15 text-emerald-400 border-emerald-500/30'
            : (isHub ? 'bg-cyan-500/15 text-cyan-400 border-cyan-500/30' : 'bg-purple-500/15 text-purple-400 border-purple-500/30');
          const dotColor = isCli ? 'bg-emerald-400' : (isHub ? 'bg-cyan-400' : 'bg-purple-400');
          const label = targets.join('+');
          agyActivePills += `<span class="text-[10px] font-mono px-2 py-0.5 rounded-full ${pillColor} border flex items-center space-x-1 shrink-0" title="Active session in ${targets.join(', ')}"><span class="w-1.5 h-1.5 rounded-full ${dotColor} animate-pulse"></span><span>${label}: <b class="text-white">${escapeHtml(acc.name || acc.email)}</b></span></span>`;
        });
      }

      let html = `
        <div class="space-y-0 pt-1" id="${sectionId}">
          <div class="flex flex-col sm:flex-row sm:items-center justify-between gap-2 pb-2.5 border-b border-white/[0.08] cursor-pointer group" onclick="toggleSection('${addType}', event)">
            <div class="flex items-center space-x-2.5 min-w-0 flex-1">
              <div class="w-9 h-9 rounded-xl ${iconColor.bg} border ${iconColor.border} flex items-center justify-center ${iconColor.text} text-sm shrink-0 shadow-sm">
                <i class="${icon}"></i>
              </div>
              <div class="min-w-0 flex-1">
                <div class="flex items-center space-x-2 flex-wrap gap-y-1">
                  <h3 class="text-sm sm:text-base font-bold text-white tracking-tight truncate">${title}</h3>
                  <span class="text-[10px] font-mono px-2 py-0.5 rounded-full ${iconColor.pillBg} ${iconColor.pillText} border ${iconColor.pillBorder} font-bold shrink-0">${count}</span>
                  ${agyActivePills}
                  ${isCollapsed ? summaryBadge : ''}
                </div>
                ${desc ? `<p class="text-[11px] text-slate-400 mt-0.5 truncate">${desc}</p>` : ''}
              </div>
            </div>
            <div class="flex items-center gap-1.5 shrink-0" onclick="event.stopPropagation()">
              <button onclick="toggleSectionAccounts('${addType}', true)" class="text-[10px] px-2.5 py-1 rounded-xl glass-pill hover:bg-emerald-500/20 hover:text-emerald-300 text-slate-300 font-medium transition flex items-center space-x-1" title="Enable all in this section">
                <i class="fa-solid fa-play text-emerald-400 text-[9px]"></i>
                <span>Enable</span>
              </button>
              <button onclick="toggleSectionAccounts('${addType}', false)" class="text-[10px] px-2.5 py-1 rounded-xl glass-pill hover:bg-amber-500/20 hover:text-amber-300 text-slate-300 font-medium transition flex items-center space-x-1" title="Disable all in this section">
                <i class="fa-solid fa-pause text-amber-400 text-[9px]"></i>
                <span>Disable</span>
              </button>
              <button onclick="openAddAccountModal('${addType}')" class="text-xs px-3 py-1.5 rounded-xl ${addBtnColor} text-white font-semibold transition flex items-center space-x-1.5 shadow-md active:scale-95">
                <i class="fa-solid fa-plus text-[10px]"></i>
                <span>${addBtnText}</span>
              </button>
              <button class="text-slate-500 hover:text-white p-1 transition group-hover:text-slate-300" title="${isCollapsed ? 'Expand' : 'Collapse'}">
                <i class="fa-solid ${isCollapsed ? 'fa-chevron-down' : 'fa-chevron-up'} text-[11px]"></i>
              </button>
            </div>
          </div>
      `;

      if (isCollapsed) {
        html += '</div>';
        return html;
      }

      html += '<div class="space-y-3.5 pt-3.5">';

      if (items.length === 0) {
        html += `
          <div class="p-6 rounded-2xl glass-card text-center space-y-2 text-xs text-slate-400 border-dashed border-white/[0.1]">
            <p>No ${title.toLowerCase()} currently configured.</p>
            <button onclick="openAddAccountModal('${addType}')" class="text-xs px-3 py-1.5 rounded-xl glass-pill hover:bg-white/[0.08] text-slate-200 border border-white/[0.1] font-medium inline-flex items-center space-x-1.5 transition">
              <i class="fa-solid fa-plus text-[10px]"></i>
              <span>${addBtnText}</span>
            </button>
          </div>
        </div></div>
        `;
        return html;
      }

      if (isGrid) {
        html += '<div class="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4">';
        items.forEach(acc => {
          html += renderAccountCard(acc);
        });
        html += '</div></div>';
      } else {
        html += `
          <div class="overflow-x-auto rounded-2xl border border-dark-border bg-dark-card shadow-sm custom-scrollbar">
            <table class="w-full text-left text-xs">
              <thead class="bg-slate-900/80 text-slate-400 border-b border-dark-border uppercase font-mono text-[10px]">
                <tr>
                  <th class="w-8 px-3 py-3 text-center"><input type="checkbox" onchange="toggleSelectAllBatch(this)" class="w-3.5 h-3.5 rounded bg-slate-900 border-slate-700 text-indigo-600 focus:ring-0 cursor-pointer" title="Select All"></th>
                  <th class="px-4 py-3">Account / Identity</th>
                  <th class="px-3 py-3">Type</th>
                  <th class="px-3 py-3">Last Active Model</th>
                  <th class="px-4 py-3">Status / Quota</th>
                  <th class="px-4 py-3">Claude & 3P Quota</th>
                  <th class="px-3 py-3 text-center">Reqs</th>
                  <th class="px-4 py-3 text-right">Actions</th>
                </tr>
              </thead>
              <tbody class="divide-y divide-slate-800/80 text-slate-300 font-sans">
        `;
        items.forEach(acc => {
          html += renderAccountTableRow(acc);
        });
        html += '</tbody></table></div></div>';
      }
      return html;
    }

    // ==========================================
    // External LLM Providers & Routing
    // ==========================================
    function applyProviderPreset(presetKey) {
      const presets = {
        ollama: {
          name: 'Ollama Local',
          id: 'ollama',
          url: 'http://localhost:11434/v1',
          key: '',
          models: 'qwen2.5-coder:latest, deepseek-r1:latest, llama3.2:latest',
          showDiscover: true
        },
        lmstudio: {
          name: 'LM Studio Local',
          id: 'lmstudio',
          url: 'http://localhost:1234/v1',
          key: '',
          models: '',
          showDiscover: true
        },
        openrouter: {
          name: 'OpenRouter',
          id: 'openrouter',
          url: 'https://openrouter.ai/api/v1',
          key: '',
          models: 'anthropic/claude-3.5-sonnet, openai/gpt-4o, deepseek/deepseek-r1',
          showDiscover: false
        },
        deepseek: {
          name: 'DeepSeek Direct',
          id: 'deepseek',
          url: 'https://api.deepseek.com',
          key: '',
          models: 'deepseek-flash, deepseek-v4-pro',
          showDiscover: false
        },
        groq: {
          name: 'Groq Cloud',
          id: 'groq',
          url: 'https://api.groq.com/openai/v1',
          key: '',
          models: 'llama-3.3-70b-versatile, deepseek-r1-distill-llama-70b',
          showDiscover: false
        },
        nvidia: {
          name: 'NVIDIA NIM',
          id: 'nvidia',
          url: 'https://integrate.api.nvidia.com/v1',
          key: '',
          models: 'meta/llama-3.3-70b-instruct, deepseek-ai/deepseek-r1',
          showDiscover: false
        },
        anthropic: {
          name: 'Anthropic Claude',
          id: 'anthropic',
          url: 'https://api.anthropic.com/v1',
          key: '',
          models: 'claude-3-7-sonnet-20250219, claude-3-5-sonnet-20241022, claude-3-5-haiku-20241022',
          showDiscover: false
        },
        openai: {
          name: 'OpenAI Direct',
          id: 'openai',
          url: 'https://api.openai.com/v1',
          key: '',
          models: 'gpt-4o, gpt-4o-mini, o3-mini',
          showDiscover: false
        },
        mistral: {
          name: 'Mistral AI',
          id: 'mistral',
          url: 'https://api.mistral.ai/v1',
          key: '',
          models: 'mistral-medium-latest, mistral-small-latest, magistral-medium-latest, codestral-latest, mistral-vibe-cli-latest',
          showDiscover: true
        },
        mistral_web: {
          name: 'Mistral (Web)',
          id: 'mistral-web',
          url: 'https://chat.mistral.ai',
          key: '',
          models: 'glm-5.3-flash, glm-5.3-flash-thinking, glm-5.3-flash-code, glm-5.3, mistral-large-4',
          showDiscover: false
        },
        custom: {
          name: 'Custom Provider',
          id: '',
          url: 'http://localhost:8080/v1',
          key: '',
          models: '',
          showDiscover: false
        }
      };

      const p = presets[presetKey];
      if (!p) return;
      const elName = document.getElementById('provNameInput');
      const elId = document.getElementById('provIdInput');
      const elUrl = document.getElementById('provUrlInput');
      const elKey = document.getElementById('provKeyInput');
      const elModels = document.getElementById('provModelsInput');
      const btnDiscover = document.getElementById('btnDiscoverModal');

      if (elName) elName.value = p.name;
      if (elId) elId.value = p.id;
      if (elUrl) elUrl.value = p.url;
      if (elKey) elKey.value = p.key;
      if (elModels) elModels.value = p.models;
      if (btnDiscover) {
        if (p.showDiscover) btnDiscover.classList.remove('hidden');
        else btnDiscover.classList.add('hidden');
      }
    }

    function resolveExternalProviderType(id, method) {
      const idLow = (id || '').toLowerCase();
      if (idLow.includes('ollama') || method === 'ollama_local') return 'ollama';
      if (idLow.includes('anthropic') || method === 'anthropic_api') return 'anthropic';
      if ((idLow.includes('openai') && !idLow.includes('openrouter')) || method === 'openai_api') return 'openai';
      if (idLow.includes('deepseek') || method === 'deepseek_api') return 'deepseek';
      if (idLow.includes('openrouter') || method === 'openrouter') return 'openrouter';
      if (idLow.includes('groq') || method === 'groq') return 'groq';
      if (idLow.includes('nvidia') || method === 'nvidia') return 'nvidia';
      if (idLow.includes('mistral') || method === 'mistral') return 'mistral';
      return 'openai_compatible';
    }

    async function discoverModelsFromModal() {
      const url = document.getElementById('provUrlInput')?.value?.trim();
      const id = document.getElementById('provIdInput')?.value?.trim() || 'ollama';
      const name = document.getElementById('provNameInput')?.value?.trim() || id;
      const key = document.getElementById('provKeyInput')?.value?.trim() || null;
      if (!url) {
        showToast('Please enter Base URL first.', 'error');
        return;
      }
      const btn = document.getElementById('btnDiscoverModal');
      const oldHtml = btn ? btn.innerHTML : '';
      if (btn) btn.innerHTML = '<i class="fa-solid fa-spinner fa-spin mr-1"></i>Discovering...';
      try {
        const method = typeof currentAuthMethod !== 'undefined' ? currentAuthMethod : '';
        const provType = resolveExternalProviderType(id, method);
        const saveRes = await fetch('/api/providers', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            id: id,
            name: name,
            provider_type: provType,
            base_url: url,
            api_key: key,
            enabled: true,
            models: [],
            create_new: true
          })
        });
        if (!saveRes.ok) {
          const saveErr = await safeReadJsonResponse(saveRes);
          throw new Error(saveErr.detail || saveErr.error || `Failed to save provider (HTTP ${saveRes.status})`);
        }
        const saveData = await safeReadJsonResponse(saveRes);
        const resolvedId = (saveData && saveData.provider && saveData.provider.id) ? saveData.provider.id : id;
        const idInputEl = document.getElementById('provIdInput');
        if (idInputEl && resolvedId !== id) idInputEl.value = resolvedId;
        const discRes = await fetch(`/api/providers/${encodeURIComponent(resolvedId)}/discover`, { method: 'POST' });
        const data = await safeReadJsonResponse(discRes);
        if (!discRes.ok) {
          throw new Error(data.detail || data.error || `Discovery failed (HTTP ${discRes.status})`);
        }
        if (data.models && data.models.length > 0) {
          const mList = data.models.map(m => m.id).join(', ');
          const inputEl = document.getElementById('provModelsInput');
          if (inputEl) inputEl.value = mList;
          showToast(`Discovered ${data.models.length} model(s): ` + data.models.map(m => m.id).slice(0, 5).join(', '), 'success');
        } else {
          showToast('No models found at ' + url, 'info');
        }
      } catch (err) {
        showToast('Failed to discover models: ' + err.message, 'error');
      } finally {
        if (btn) btn.innerHTML = oldHtml;
      }
    }

    async function toggleProvider(providerId, enable) {
      try {
        const res = await fetch(`/api/providers/${encodeURIComponent(providerId)}/toggle`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ enabled: enable })
        });
        if (!res.ok) throw new Error(await res.text());
        showToast(`Provider "${providerId}" ${enable ? 'enabled' : 'disabled'}`, 'success');
        await loadAccounts(true);
        await loadModels();
      } catch (err) {
        showToast('Failed to toggle provider: ' + err.message, 'error');
      }
    }

    async function deleteProvider(providerId) {
      if (!confirm(`Are you sure you want to remove external provider "${providerId}"?`)) return;
      try {
        const res = await fetch(`/api/providers/${encodeURIComponent(providerId)}`, {
          method: 'DELETE'
        });
        if (!res.ok) throw new Error(await res.text());
        showToast(`Provider "${providerId}" deleted`, 'success');
        await loadAccounts();
        await loadModels();
      } catch (err) {
        showToast('Failed to delete provider: ' + err.message, 'error');
      }
    }

    async function testProvider(providerId) {
      const badge = document.getElementById(`prov-ping-${providerId}`);
      if (badge) {
        badge.innerHTML = '<i class="fa-solid fa-spinner fa-spin text-purple-400 mr-1"></i>Testing...';
        badge.className = 'text-[10px] font-mono text-purple-300 bg-purple-500/10 border border-purple-500/20 px-2 py-0.5 rounded-full';
      }
      try {
        const res = await fetch(`/api/providers/${encodeURIComponent(providerId)}/test`, {
          method: 'POST'
        });
        const data = await res.json();
        if (badge) {
          if (data.success) {
            badge.innerHTML = `<i class="fa-solid fa-circle-check text-emerald-400 mr-1"></i>${Math.round(data.latency_ms)}ms`;
            badge.className = 'text-[10px] font-mono text-emerald-300 bg-emerald-500/10 border border-emerald-500/20 px-2 py-0.5 rounded-full';
            showToast(`Provider "${providerId}" connected in ${Math.round(data.latency_ms)}ms`, 'success');
          } else {
            badge.innerHTML = `<i class="fa-solid fa-circle-xmark text-red-400 mr-1"></i>Offline`;
            badge.className = 'text-[10px] font-mono text-red-300 bg-red-500/10 border border-red-500/20 px-2 py-0.5 rounded-full';
            showToast(`Connection error for "${providerId}": ${data.error || 'Failed'}`, 'error');
          }
        }
      } catch (err) {
        if (badge) {
          badge.innerHTML = `<i class="fa-solid fa-circle-xmark text-red-400 mr-1"></i>Error`;
          badge.className = 'text-[10px] font-mono text-red-300 bg-red-500/10 border border-red-500/20 px-2 py-0.5 rounded-full';
        }
        showToast(`Test failed: ${err.message}`, 'error');
      }
    }

    let _addModelTarget = null; // { type: 'account' | 'provider', id: string }

    function onAddModelThinkingModeChange() {
      const mode = document.getElementById('addModelThinkingMode')?.value || 'auto';
      const grp = document.getElementById('addModelSuffixesGroup');
      const offLbl = document.getElementById('addModelSuffixOffLabel');
      if (grp) grp.classList.toggle('hidden', mode !== 'yes');
      if (offLbl) offLbl.classList.toggle('hidden', _addModelTarget?.type === 'provider');
    }

    async function openAddModelModal(type, targetId) {
      await _ensureModalsLoaded();
      _addModelTarget = { type, id: targetId };
      const title = document.getElementById('addModelModalTitle');
      if (title) title.innerHTML = `<i class="fa-solid fa-plus-circle mr-2 text-indigo-400"></i> ${type === 'provider' ? 'Add Provider Model' : 'Add Account Model'}`;
      const idEl = document.getElementById('addModelIdInput');
      const nameEl = document.getElementById('addModelDisplayNameInput');
      const modeEl = document.getElementById('addModelThinkingMode');
      if (idEl) idEl.value = '';
      if (nameEl) nameEl.value = '';
      if (modeEl) modeEl.value = 'auto';
      document.querySelectorAll('.add-model-suffix-cb').forEach(cb => {
        cb.checked = cb.value !== 'off';
      });
      onAddModelThinkingModeChange();
      document.getElementById('addModelModal')?.classList.remove('hidden');
      setTimeout(() => idEl?.focus(), 50);
    }

    function closeAddModelModal() {
      document.getElementById('addModelModal')?.classList.add('hidden');
      _addModelTarget = null;
    }

    async function submitAddModelModal() {
      if (!_addModelTarget) return;
      const id = (document.getElementById('addModelIdInput')?.value || '').trim();
      if (!id) {
        showToast('Model ID cannot be empty', 'error');
        return;
      }
      const displayName = (document.getElementById('addModelDisplayNameInput')?.value || '').trim() || undefined;
      const mode = document.getElementById('addModelThinkingMode')?.value || 'auto';
      const payload = { id };
      if (displayName) payload.display_name = displayName;
      if (mode === 'yes') payload.supports_thinking = true;
      else if (mode === 'no') payload.supports_thinking = false;

      if (_addModelTarget.type === 'account' && mode === 'yes') {
        const suffixes = Array.from(document.querySelectorAll('.add-model-suffix-cb:checked')).map(cb => cb.value);
        if (suffixes.length > 0) payload.thinking_suffixes = suffixes;
      }

      const url = _addModelTarget.type === 'provider'
        ? `/api/providers/${encodeURIComponent(_addModelTarget.id)}/models`
        : `/api/accounts/${encodeURIComponent(_addModelTarget.id)}/models`;
      try {
        const res = await fetch(url, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
        });
        if (!res.ok) throw new Error(await res.text());
        closeAddModelModal();
        showToast(`Added model "${id}"`, 'success');
        await loadAccounts();
        await loadModels();
      } catch (err) {
        showToast(`Failed to add model: ${err.message}`, 'error');
      }
    }

    async function addProviderModel(providerId) {
      openAddModelModal('provider', providerId);
    }

    async function toggleProviderModelThinking(providerId, modelId, nextVal) {
      try {
        const res = await fetch(`/api/providers/${encodeURIComponent(providerId)}/models`, {
          method: 'PATCH',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ id: modelId, supports_thinking: Boolean(nextVal) }),
        });
        if (!res.ok) throw new Error(await res.text());
        showToast(`${modelId}: thinking ${nextVal ? 'enabled' : 'disabled'}`, 'success');
        await loadAccounts();
        await loadModels();
      } catch (err) {
        showToast(`Failed to update thinking flag: ${err.message}`, 'error');
      }
    }

    async function removeProviderModel(providerId, modelId) {
      if (!confirm(`Remove model "${modelId}"?`)) return;
      try {
        const res = await fetch(`/api/providers/${encodeURIComponent(providerId)}/models?model_id=${encodeURIComponent(modelId)}`, { method: 'DELETE' });
        if (!res.ok) throw new Error(await res.text());
        showToast(`Removed model "${modelId}"`, 'success');
        await loadAccounts();
        await loadModels();
      } catch (err) {
        showToast(`Failed to remove model: ${err.message}`, 'error');
      }
    }

    async function discoverProvider(providerId) {
      showToast(`Auto-discovering models for "${providerId}"...`, 'info');
      try {
        const res = await fetch(`/api/providers/${encodeURIComponent(providerId)}/discover`, {
          method: 'POST'
        });
        if (!res.ok) throw new Error(await res.text());
        const data = await res.json();
        showToast(`Discovered ${data.discovered_count} model(s) for "${providerId}"!`, 'success');
        await loadAccounts();
        await loadModels();
      } catch (err) {
        showToast(`Failed to discover models: ${err.message}`, 'error');
      }
    }

    async function addAccountModel(accountId) {
      openAddModelModal('account', accountId);
    }

    async function toggleAccountModelThinking(accountId, modelId, nextVal) {
      try {
        const res = await fetch(`/api/accounts/${encodeURIComponent(accountId)}/models`, {
          method: 'PATCH',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ id: modelId, supports_thinking: Boolean(nextVal) }),
        });
        if (!res.ok) throw new Error(await res.text());
        showToast(`${modelId}: thinking ${nextVal ? 'enabled' : 'disabled'}`, 'success');
        await loadAccounts();
        await loadModels();
      } catch (err) {
        showToast(`Failed to update thinking flag: ${err.message}`, 'error');
      }
    }

    async function verifyAccountModels(accountId) {
      showToast('Live-testing all models & pruning unavailable ones...', 'info');
      try {
        const res = await fetch(`/api/accounts/${encodeURIComponent(accountId)}/verify-models`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ prune: true }),
        });
        if (!res.ok) throw new Error(await res.text());
        const data = await res.json();
        showToast(`Verified: ${data.working_count} working, ${data.removed_count} removed`, 'success');
        await loadAccounts();
        await loadModels();
      } catch (err) {
        showToast(`Verification failed: ${err.message}`, 'error');
      }
    }

    let _manageApiKeysAccountId = null;

    async function openManageApiKeysModal(accountId) {
      await _ensureModalsLoaded();
      mountLazyModal('manageApiKeysModal');
      _manageApiKeysAccountId = accountId;
      const modal = document.getElementById('manageApiKeysModal');
      const title = document.getElementById('manageApiKeysModalTitle');
      const ta = document.getElementById('addMoreApiKeysTextarea');
      if (ta) ta.value = '';
      if (modal) modal.classList.remove('hidden');
      await refreshManageApiKeysList();
      if (title) {
        const acc = (rawAccountsData || []).find(a => a.account_id === accountId);
        title.innerHTML = `<i class="fa-solid fa-key mr-2 text-amber-400"></i> Keys · ${escapeHtml(acc?.name || acc?.email || accountId)}`;
      }
    }

    function closeManageApiKeysModal() {
      document.getElementById('manageApiKeysModal')?.classList.add('hidden');
      _manageApiKeysAccountId = null;
    }

    async function refreshManageApiKeysList() {
      const container = document.getElementById('manageApiKeysList');
      if (!container || !_manageApiKeysAccountId) return;
      try {
        const res = await fetch(`/api/accounts/${encodeURIComponent(_manageApiKeysAccountId)}/api-keys`);
        if (!res.ok) throw new Error(await res.text());
        const data = await res.json();
        const keys = data.api_keys_masked || [];
        if (keys.length === 0) {
          container.innerHTML = '<div class="text-[11px] text-slate-500 italic">No API keys attached.</div>';
          return;
        }
        const safeAccJs = escapeHtml(String(_manageApiKeysAccountId).replace(/\\/g, '\\\\').replace(/'/g, "\\'"));
        container.innerHTML = keys.map(k => `
          <div class="flex items-center justify-between gap-2 px-3 py-2 rounded-xl glass-well border border-white/[0.08] text-xs font-mono">
            <div class="flex items-center gap-2 min-w-0">
              <span class="text-amber-300 font-semibold">${escapeHtml(k.masked)}</span>
              ${k.active ? '<span class="text-[9px] px-1.5 py-0.5 rounded bg-emerald-500/15 text-emerald-300 border border-emerald-500/30">Active</span>' : ''}
            </div>
            <div class="flex items-center gap-1.5 shrink-0">
              <button type="button" onclick="testSingleAccountApiKey('${safeAccJs}', ${k.index})" class="px-2 py-1 rounded-lg bg-amber-500/10 hover:bg-amber-500/20 text-amber-300 text-[10px] border border-amber-500/25 transition" title="Test this key">Test</button>
              <button type="button" onclick="removeSingleAccountApiKey('${safeAccJs}', ${k.index})" ${keys.length <= 1 ? 'disabled' : ''} class="px-2 py-1 rounded-lg bg-rose-500/10 hover:bg-rose-500/20 disabled:opacity-30 disabled:cursor-not-allowed text-rose-300 text-[10px] border border-rose-500/25 transition" title="${keys.length <= 1 ? 'Cannot remove the last key' : 'Remove this key'}"><i class="fa-solid fa-trash text-[9px]"></i></button>
            </div>
          </div>
        `).join('');
      } catch (err) {
        container.innerHTML = `<div class="text-[11px] text-rose-400">Error: ${escapeHtml(err.message)}</div>`;
      }
    }

    async function submitAddMoreApiKeys() {
      if (!_manageApiKeysAccountId) return;
      const raw = (document.getElementById('addMoreApiKeysTextarea')?.value || '').trim();
      if (!raw) {
        showToast('Paste at least one API key', 'error');
        return;
      }
      try {
        const res = await fetch(`/api/accounts/${encodeURIComponent(_manageApiKeysAccountId)}/api-keys`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ api_keys: raw }),
        });
        if (!res.ok) throw new Error(await res.text());
        const data = await res.json();
        const ta = document.getElementById('addMoreApiKeysTextarea');
        if (ta) ta.value = '';
        showToast(`Added ${data.added_count} new key(s) (total: ${data.api_keys_count})`, 'success');
        await refreshManageApiKeysList();
        await loadAccounts();
      } catch (err) {
        showToast(`Failed to add keys: ${err.message}`, 'error');
      }
    }

    async function removeSingleAccountApiKey(accountId, keyIndex) {
      if (!confirm('Remove this project API key from the account?')) return;
      try {
        const res = await fetch(`/api/accounts/${encodeURIComponent(accountId)}/api-keys/${keyIndex}`, { method: 'DELETE' });
        if (!res.ok) throw new Error(await res.text());
        showToast('API key removed', 'success');
        await refreshManageApiKeysList();
        await loadAccounts();
      } catch (err) {
        showToast(`Failed to remove key: ${err.message}`, 'error');
      }
    }

    async function testSingleAccountApiKey(accountId, keyIndex) {
      showToast('Testing key...', 'info');
      try {
        const res = await fetch(`/api/accounts/${encodeURIComponent(accountId)}/api-keys/${keyIndex}/test`, { method: 'POST' });
        const data = await res.json();
        if (data.ok) showToast(`Key ${data.masked} OK (${data.latency_ms}ms)`, 'success');
        else showToast(`Key ${data.masked} failed: ${data.error || data.status_code}`, 'error');
      } catch (err) {
        showToast(`Key test error: ${err.message}`, 'error');
      }
    }

    async function removeAccountModel(accountId, modelId) {
      if (!confirm(`Remove model "${modelId}"?`)) return;
      try {
        const res = await fetch(`/api/accounts/${encodeURIComponent(accountId)}/models?model_id=${encodeURIComponent(modelId)}`, { method: 'DELETE' });
        if (!res.ok) throw new Error(await res.text());
        showToast(`Removed model "${modelId}"`, 'success');
        await loadAccounts();
        await loadModels();
      } catch (err) {
        showToast(`Failed to remove model: ${err.message}`, 'error');
      }
    }

    async function discoverAccountModels(accountId) {
      showToast(`Auto-discovering AI Studio models...`, 'info');
      try {
        const res = await fetch(`/api/accounts/${encodeURIComponent(accountId)}/discover-models`, {
          method: 'POST'
        });
        if (!res.ok) throw new Error(await res.text());
        const data = await res.json();
        showToast(`Discovered ${data.discovered_count} model(s)!`, 'success');
        await loadAccounts();
        await loadModels();
      } catch (err) {
        showToast(`Failed to discover models: ${err.message}`, 'error');
      }
    }

    async function handleFailoverChange() {
      const isEnabled = document.getElementById('toggleFailoverCheckbox')?.checked ?? false;
      const fallbackModel = document.getElementById('selectFailoverModel')?.value || null;
      try {
        const res = await fetch('/api/providers/routing', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            enable_external_failover: isEnabled,
            fallback_model: fallbackModel
          })
        });
        if (!res.ok) throw new Error(await res.text());
        rawRoutingSettings.enable_external_failover = isEnabled;
        rawRoutingSettings.fallback_model = fallbackModel;
        showToast(`Auto-failover ${isEnabled ? 'enabled (' + (fallbackModel || 'default') + ')' : 'disabled'}`, 'success');
        renderAccounts();
      } catch (err) {
        showToast('Failed to update failover settings: ' + err.message, 'error');
      }
    }

    async function saveAiStudioGuardSettings() {
      const payload = {
        aistudio_thinking_guard_enabled: Boolean(document.getElementById('toggleAiStudioGuard')?.checked),
        aistudio_min_tokens_low: parseInt(document.getElementById('aiStudioMinLow')?.value, 10) || 2048,
        aistudio_min_tokens_medium: parseInt(document.getElementById('aiStudioMinMed')?.value, 10) || 4096,
        aistudio_min_tokens_high: parseInt(document.getElementById('aiStudioMinHigh')?.value, 10) || 8192,
        aistudio_min_tokens_xhigh: parseInt(document.getElementById('aiStudioMinXHigh')?.value, 10) || 16384,
        aistudio_auto_downgrade_thinking: Boolean(document.getElementById('toggleAiStudioAutoDowngrade')?.checked),
        aistudio_auto_downgrade_threshold: parseInt(document.getElementById('aiStudioDowngradeThreshold')?.value, 10) || 128,
        aistudio_max_503_retries: Math.max(0, parseInt(document.getElementById('aiStudioMax503Retries')?.value, 10) || 0),
      };
      try {
        const res = await fetch('/api/providers/routing', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
        });
        if (!res.ok) throw new Error(await res.text());
        const data = await res.json();
        rawRoutingSettings = data.routing || Object.assign({}, rawRoutingSettings, payload);
        updateAiStudioGuardUI(rawRoutingSettings);
        showToast('AI Studio Thinking & 503 Guard saved!', 'success');
      } catch (err) {
        showToast('Failed to save AI Studio Guard settings: ' + err.message, 'error');
      }
    }

    // Provider ordering: Anthropic → OpenAI → DeepSeek → Local → Gateways → Custom (matches Add Account modal)
    const PROVIDER_ECOSYSTEM_ORDER = [
      ['anthropic', 'claude'], ['openai', 'gpt'], ['deepseek'], ['ollama', 'lmstudio', 'localai', 'local'],
      ['openrouter'], ['groq'], ['nvidia']
    ];
    function providerRank(p) {
      const key = ((p && (p.id || p.name)) || '').toLowerCase();
      const idx = PROVIDER_ECOSYSTEM_ORDER.findIndex(group => group.some(k => key.includes(k)));
      return idx === -1 ? PROVIDER_ECOSYSTEM_ORDER.length : idx;
    }
    function sortProvidersByEcosystem(list) {
      return [...list].sort((a, b) => {
        const d = providerRank(a) - providerRank(b);
        if (d !== 0) return d;
        if ((a.enabled !== false) !== (b.enabled !== false)) return a.enabled !== false ? -1 : 1;
        return String(a.name || a.id).localeCompare(String(b.name || b.id));
      });
    }

    function renderFailoverBannerHtml() {
      let fallbackOptions = '';
      rawProvidersData.forEach(p => {
        if (p.enabled !== false && p.models) {
          p.models.forEach(m => {
            const mFullId = `${p.id}/${m.id}`;
            const isSel = (rawRoutingSettings?.fallback_model === mFullId || rawRoutingSettings?.fallback_model === m.id) ? 'selected' : '';
            fallbackOptions += `<option value="${mFullId}" ${isSel}>${p.name}: ${m.name || m.id}</option>`;
          });
        }
      });

      const isFailoverActive = Boolean(rawRoutingSettings?.enable_external_failover);
      return `
        <div class="p-3.5 sm:p-4 rounded-2xl glass-panel border border-purple-500/30 flex flex-col md:flex-row md:items-center justify-between gap-3 shadow-md mb-4 relative overflow-hidden">
          <div class="absolute inset-x-0 top-0 h-[1px] bg-gradient-to-r from-transparent via-purple-400/25 to-transparent pointer-events-none"></div>
          <div class="flex items-center space-x-3 min-w-0">
            <div class="w-9 h-9 rounded-xl bg-purple-500/20 border border-purple-500/30 flex items-center justify-center text-purple-400 shrink-0 shadow-sm">
              <i class="fa-solid fa-shuffle text-sm"></i>
            </div>
            <div class="min-w-0 flex-1">
              <div class="flex items-center space-x-2">
                <h4 class="text-xs sm:text-sm font-bold text-white tracking-tight">Google 429 Quota Auto-Failover</h4>
                <span class="text-[9px] px-2 py-0.5 rounded-full font-bold ${isFailoverActive ? 'bg-emerald-500/20 text-emerald-300 border border-emerald-500/30' : 'bg-slate-800 text-slate-400 border border-slate-700'}">${isFailoverActive ? 'ACTIVE' : 'OFF'}</span>
              </div>
              <p class="text-[11px] text-slate-400 mt-0.5">When all Google accounts in your pool hit rate limits (429), automatically failover to this external model without breaking IDE sessions.</p>
            </div>
          </div>
          <div class="flex items-center space-x-2 shrink-0 self-end md:self-auto">
            <select id="selectFailoverModel" aria-label="Auto-failover fallback model" onchange="handleFailoverChange()" class="bg-slate-900/60  border border-purple-500/30 rounded-xl px-3 py-1.5 text-xs text-purple-200 focus:outline-none focus:border-purple-400 font-mono">
              <option value="">-- No Fallback Model --</option>
              ${fallbackOptions}
            </select>
            <label class="relative inline-flex items-center cursor-pointer" title="Toggle Auto-Failover">
              <input type="checkbox" id="toggleFailoverCheckbox" aria-label="Enable external auto-failover" onchange="handleFailoverChange()" ${isFailoverActive ? 'checked' : ''} class="sr-only peer">
              <div class="w-9 h-5 bg-slate-700 peer-focus:outline-none rounded-full peer peer-checked:after:translate-x-full peer-checked:after:border-white after:content-[''] after:absolute after:top-[2px] after:left-[2px] after:bg-white after:border-gray-300 after:border after:rounded-full after:h-4 after:w-4 after:transition-all peer-checked:bg-purple-600"></div>
            </label>
          </div>
        </div>
      `;
    }

    function renderSingleProviderCard(p) {
      const esc = typeof escapeHtml === 'function'
        ? escapeHtml
        : (v => String(v ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&#39;'));
      const escJs = (v) => esc(String(v ?? '').replace(/\\/g, '\\\\').replace(/'/g, "\\'").replace(/\r?\n/g, ' '));
      let iconClass = 'fa-solid fa-brain text-purple-400';
      let bgIcon = 'bg-purple-500/15 border-purple-500/30';
      let categoryBadge = '';
      const idLower = (p.id || '').toLowerCase();
      if (idLower.includes('gemini') || (p.provider_type || '').toLowerCase().includes('gemini_guest')) {
        iconClass = 'fa-solid fa-sparkles text-blue-400';
        bgIcon = 'bg-blue-500/15 border-blue-500/30';
        categoryBadge = '<span class="text-[9px] font-mono px-2 py-0.5 rounded-full bg-blue-500/20 text-blue-300 border border-blue-500/40"><i class="fa-solid fa-bolt text-[8px] mr-1"></i>Zero-Auth Guest</span>';
      } else if (idLower.includes('anthropic') || (p.provider_type || '').toLowerCase().includes('anthropic')) {
        iconClass = 'fa-solid fa-cube text-amber-400';
        bgIcon = 'bg-amber-500/15 border-amber-500/30';
        categoryBadge = '<span class="text-[9px] font-mono px-2 py-0.5 rounded-full bg-amber-500/10 text-amber-300 border border-amber-500/20"><i class="fa-solid fa-cube text-[8px] mr-1"></i>Direct Anthropic</span>';
      } else if (idLower.includes('chatgpt') || (p.provider_type || '').toLowerCase().includes('chatgpt_web')) {
        const isGuest = (!p.api_key || p.api_key === 'zero-auth' || p.api_key === 'guest' || idLower.includes('guest'));
        iconClass = isGuest ? 'fa-solid fa-bolt text-teal-400' : 'fa-solid fa-globe text-emerald-400';
        bgIcon = isGuest ? 'bg-teal-500/15 border-teal-500/30' : 'bg-emerald-500/15 border-emerald-500/30';
        categoryBadge = isGuest
          ? '<span class="text-[9px] font-mono px-2 py-0.5 rounded-full bg-teal-500/20 text-teal-300 border border-teal-500/40"><i class="fa-solid fa-bolt text-[8px] mr-1"></i>Zero-Auth Guest</span>'
          : '<span class="text-[9px] font-mono px-2 py-0.5 rounded-full bg-emerald-500/20 text-emerald-300 border border-emerald-500/40"><i class="fa-solid fa-globe text-[8px] mr-1"></i>Web Session (PoW)</span>';
      } else if (idLower.includes('openai') && !idLower.includes('openrouter')) {
        iconClass = 'fa-solid fa-brain text-emerald-400';
        bgIcon = 'bg-emerald-500/15 border-emerald-500/30';
        categoryBadge = '<span class="text-[9px] font-mono px-2 py-0.5 rounded-full bg-emerald-500/10 text-emerald-300 border border-emerald-500/20"><i class="fa-solid fa-brain text-[8px] mr-1"></i>Direct OpenAI</span>';
      } else if (idLower.includes('ollama') || idLower.includes('lmstudio') || idLower.includes('local')) {
        iconClass = 'fa-solid fa-server text-emerald-400';
        bgIcon = 'bg-emerald-500/15 border-emerald-500/30';
        categoryBadge = '<span class="text-[9px] font-mono px-2 py-0.5 rounded-full bg-emerald-500/10 text-emerald-300 border border-emerald-500/20"><i class="fa-solid fa-server text-[8px] mr-1"></i>Local AI</span>';
      } else if (idLower.includes('deepseek-web') || (p.provider_type || '').toLowerCase().includes('deepseek_web')) {
        iconClass = 'fa-solid fa-globe text-cyan-400';
        bgIcon = 'bg-cyan-500/15 border-cyan-500/30';
        categoryBadge = '<span class="text-[9px] font-mono px-2 py-0.5 rounded-full bg-cyan-500/20 text-cyan-300 border border-cyan-500/40"><i class="fa-solid fa-globe text-[8px] mr-1"></i>Web Session (PoW)</span>';
      } else if (idLower.includes('deepseek')) {
        iconClass = 'fa-solid fa-atom text-cyan-400';
        bgIcon = 'bg-cyan-500/15 border-cyan-500/30';
        categoryBadge = '<span class="text-[9px] font-mono px-2 py-0.5 rounded-full bg-cyan-500/10 text-cyan-300 border border-cyan-500/20"><i class="fa-solid fa-atom text-[8px] mr-1"></i>Direct API</span>';
      } else if (idLower.includes('openrouter')) {
        iconClass = 'fa-solid fa-route text-indigo-400';
        bgIcon = 'bg-indigo-500/15 border-indigo-500/30';
        categoryBadge = '<span class="text-[9px] font-mono px-2 py-0.5 rounded-full bg-indigo-500/10 text-indigo-300 border border-indigo-500/20"><i class="fa-solid fa-route text-[8px] mr-1"></i>Gateway</span>';
      } else if (idLower.includes('groq')) {
        iconClass = 'fa-solid fa-bolt text-amber-400';
        bgIcon = 'bg-amber-500/15 border-amber-500/30';
        categoryBadge = '<span class="text-[9px] font-mono px-2 py-0.5 rounded-full bg-amber-500/10 text-amber-300 border border-amber-500/20"><i class="fa-solid fa-bolt text-[8px] mr-1"></i>Gateway</span>';
      } else if (idLower.includes('nvidia')) {
        iconClass = 'fa-solid fa-microchip text-green-400';
        bgIcon = 'bg-green-500/15 border-green-500/30';
        categoryBadge = '<span class="text-[9px] font-mono px-2 py-0.5 rounded-full bg-green-500/10 text-green-300 border border-green-500/20"><i class="fa-solid fa-microchip text-[8px] mr-1"></i>Gateway</span>';
      } else if (idLower.includes('mistral')) {
        iconClass = 'fa-solid fa-wind text-orange-400';
        bgIcon = 'bg-orange-500/15 border-orange-500/30';
        categoryBadge = '<span class="text-[9px] font-mono px-2 py-0.5 rounded-full bg-orange-500/10 text-orange-300 border border-orange-500/20"><i class="fa-solid fa-wind text-[8px] mr-1"></i>Mistral API</span>';
      } else {
        categoryBadge = '<span class="text-[9px] font-mono px-2 py-0.5 rounded-full bg-purple-500/10 text-purple-300 border border-purple-500/20">External AI</span>';
      }

      const isEnabled = p.enabled !== false;
      const modelsCount = (p.models || []).length;

      let modelsBadgesHtml = '';
      if (p.models && p.models.length > 0) {
        modelsBadgesHtml = p.models.map(m => `
          <span class="inline-flex items-center gap-1.5 text-[10px] font-mono px-2 py-0.5 rounded-lg glass-well border border-white/[0.06] text-slate-300 hover:border-white/[0.15] transition" title="Model: ${esc(p.id)}/${esc(m.id)}">
            <button type="button" aria-label="${m.supports_thinking ? 'Disable thinking' : 'Enable thinking'} for ${esc(m.name || m.id)}" onclick="toggleProviderModelThinking('${escJs(p.id)}','${escJs(m.id)}',${m.supports_thinking ? 'false' : 'true'})" class="min-w-[24px] min-h-[24px] inline-flex items-center justify-center rounded ${m.supports_thinking ? 'text-purple-400 hover:text-purple-300' : 'text-slate-500 hover:text-purple-400'} transition" title="${m.supports_thinking ? 'Thinking enabled — click to disable' : 'Click to enable Thinking suffixes'}"><i class="fa-solid fa-brain text-[10px]"></i></button>
            <span class="whitespace-normal leading-tight font-medium">${esc(m.name || m.id)}</span>
            <button type="button" aria-label="Remove model ${esc(m.name || m.id)}" onclick="removeProviderModel('${escJs(p.id)}','${escJs(m.id)}')" class="min-w-[24px] min-h-[24px] inline-flex items-center justify-center rounded text-slate-500 hover:text-red-400 transition" title="Remove model"><i class="fa-solid fa-xmark text-[10px]"></i></button>
          </span>
        `).join('');
      } else {
        modelsBadgesHtml = '<span class="text-[10px] text-slate-500 italic">No models listed. Click Discover or Add.</span>';
      }

      const safePidHtml = esc(p.id);
      const safePidJs = escJs(p.id);
      const safePName = esc(p.name || p.id);
      const safeBaseUrl = esc(p.base_url);

      return `
        <div class="p-4 sm:p-5 rounded-2xl glass-card flex flex-col justify-between transition shadow-sm space-y-3.5 relative overflow-hidden group ${isEnabled ? 'border-white/[0.08] hover:border-indigo-500/30' : 'border-white/[0.04] opacity-60'}">
          <div class="absolute inset-x-0 top-0 h-[1px] bg-gradient-to-r from-transparent via-white/[0.12] to-transparent pointer-events-none"></div>
          <div>
            <div class="flex items-center justify-between gap-2 pb-2.5 border-b border-white/[0.07]">
              <div class="flex items-center space-x-2.5 min-w-0">
                <div class="w-9 h-9 rounded-xl ${bgIcon} border flex items-center justify-center text-sm shrink-0 shadow-sm">
                  <i class="${iconClass}"></i>
                </div>
                <div class="min-w-0">
                  <div class="flex items-center space-x-1.5 flex-wrap gap-y-0.5">
                    <h4 class="text-xs sm:text-sm font-bold text-white tracking-tight truncate">${safePName}</h4>
                    <button onclick="openEditProviderModal('${safePidJs}')" class="text-slate-400 hover:text-indigo-400 p-0.5 transition shrink-0" title="Edit provider name / URL / key">
                      <i class="fa-solid fa-pen-to-square text-[10px] sm:text-[11px]"></i>
                    </button>
                    <span class="text-[9px] font-mono px-1.5 py-0.5 rounded-full bg-white/[0.05] text-slate-300 border border-white/[0.08]">${safePidHtml}</span>
                    ${categoryBadge}
                    ${!isEnabled ? '<span class="text-[9px] sm:text-[10px] px-2 py-0.5 rounded-full glass-pill text-slate-400 font-medium font-mono shrink-0">Paused</span>' : ''}
                  </div>
                  <span class="text-[10px] text-slate-400 font-mono block truncate mt-0.5" title="${safeBaseUrl}">${safeBaseUrl}</span>
                </div>
              </div>
              <div class="flex items-center space-x-2 shrink-0">
                <label class="relative inline-flex items-center cursor-pointer">
                  <input type="checkbox" aria-label="Toggle provider ${safePName}" onchange="toggleProvider('${safePidJs}', this.checked)" ${isEnabled ? 'checked' : ''} class="sr-only peer">
                  <div class="w-8 h-4 bg-slate-700 peer-focus:outline-none rounded-full peer peer-checked:after:translate-x-full peer-checked:after:border-white after:content-[''] after:absolute after:top-[2px] after:left-[2px] after:bg-white after:border-gray-300 after:border after:rounded-full after:h-3 after:w-3 after:transition-all peer-checked:bg-purple-600"></div>
                </label>
              </div>
            </div>

            <!-- Auth & Latency Info -->
            <div class="flex items-center justify-between text-[11px] pt-2.5 text-slate-400">
              <span class="flex items-center gap-1 font-mono text-[10px]">
                <i class="fa-solid ${(p.provider_type === 'gemini_guest' || p.id === 'gemini-web-guest') ? 'fa-bolt text-blue-400' : ((p.provider_type === 'deepseek_web' || p.id === 'deepseek-web') ? 'fa-shield-halved text-cyan-400' : ((p.provider_type === 'chatgpt_web' || idLower.includes('chatgpt')) ? ((!p.api_key || p.api_key === 'zero-auth' || p.api_key === 'guest' || idLower.includes('guest')) ? 'fa-bolt text-teal-400' : 'fa-shield-halved text-emerald-400') : (p.api_key ? 'fa-key text-slate-500' : 'fa-cube text-slate-500')))} text-[9px]"></i>
                ${(p.provider_type === 'gemini_guest' || p.id === 'gemini-web-guest') ? 'Zero-Auth Guest (Flash-Lite)' : ((p.provider_type === 'deepseek_web' || p.id === 'deepseek-web') ? 'Web Session (PoW Verified)' : ((p.provider_type === 'chatgpt_web' || idLower.includes('chatgpt')) ? ((!p.api_key || p.api_key === 'zero-auth' || p.api_key === 'guest' || idLower.includes('guest')) ? 'Zero-Auth Guest (No Login)' : 'Web Session (Sentinel PoW)') : (p.api_key ? 'API Key Set' : 'No Key (Local)')))}
              </span>
              <span id="prov-ping-${safePidHtml}" class="text-[10px] font-mono ${isEnabled ? 'text-slate-300' : 'text-slate-400'} glass-pill px-2.5 py-0.5 rounded-full flex items-center gap-1.5">
                <span class="w-1.5 h-1.5 rounded-full ${isEnabled ? 'bg-emerald-400 animate-pulse' : 'bg-slate-500'}"></span>${isEnabled ? 'Ready' : 'Paused'}
              </span>
            </div>

            <!-- Models List -->
            <div class="pt-2.5">
              <div class="flex items-center justify-between mb-1.5">
                <span class="text-[10px] font-semibold tracking-wider uppercase text-slate-400 font-mono">Active Models (${modelsCount})</span>
                <button onclick="addProviderModel('${safePidJs}')" class="text-[10px] text-indigo-300 hover:text-white flex items-center gap-1" title="Add model"><i class="fa-solid fa-plus text-[9px]"></i> Add</button>
              </div>
              <div class="flex flex-wrap gap-1 max-h-24 overflow-y-auto custom-scrollbar">
                ${modelsBadgesHtml}
              </div>
            </div>
          </div>

          <!-- Card Actions -->
          <div class="flex items-center justify-between pt-2.5 border-t border-white/[0.07]">
            <div class="flex items-center gap-1.5 flex-wrap">
              <button onclick="openPlaygroundForProvider('${safePidJs}')" class="px-2.5 py-1 rounded-xl bg-indigo-500/15 hover:bg-indigo-500/25 text-indigo-300 hover:text-white border border-indigo-500/30 font-medium text-[11px] flex items-center gap-1 transition shadow-sm" title="Test in Live Playground">
                <i class="fa-solid fa-terminal text-indigo-400 text-[10px]"></i>
                <span>Playground</span>
              </button>
              <button onclick="testProvider('${safePidJs}')" class="px-2.5 py-1 rounded-xl glass-pill hover:bg-amber-500/15 hover:text-amber-300 hover:border-amber-500/30 text-slate-300 font-medium text-[11px] flex items-center gap-1 transition shadow-sm" title="Test Connection & Latency">
                <i class="fa-solid fa-bolt text-amber-400 text-[10px]"></i>
                <span>Ping</span>
              </button>
              ${classifyProviderMethod(p) === 'web' && !idLower.includes('guest') ? `
              <button onclick="refreshProviderCdp('${safePidJs}')" class="px-2.5 py-1 rounded-xl glass-pill hover:bg-teal-500/15 hover:text-teal-300 hover:border-teal-500/30 text-slate-300 font-medium text-[11px] flex items-center gap-1 transition shadow-sm" title="Sync session token / cookies from Chrome Browser or CDP">
                <i class="fa-solid fa-rotate text-teal-400 text-[10px]"></i>
                <span>Sync</span>
              </button>
              ` : `
              <button onclick="discoverProvider('${safePidJs}')" class="px-2.5 py-1 rounded-xl glass-pill hover:bg-purple-500/15 hover:text-purple-300 hover:border-purple-500/30 text-slate-300 font-medium text-[11px] flex items-center gap-1 transition shadow-sm" title="Auto-discover models from this provider">
                <i class="fa-solid fa-arrows-rotate text-purple-400 text-[10px]"></i>
                <span>Discover</span>
              </button>
              `}
            </div>
            <button onclick="deleteProvider('${safePidJs}')" class="p-1.5 rounded-xl hover:bg-rose-500/15 text-slate-400 hover:text-rose-400 transition" title="Delete Provider">
              <i class="fa-solid fa-trash text-xs"></i>
            </button>
          </div>
        </div>
      `;
    }

    function renderProviderTableRow(p) {
      const isEnabled = p.enabled !== false;
      const comp = classifyProviderCompany(p);
      const method = classifyProviderMethod(p);
      const modelsCount = (p.models || []).length;
      const modelPreview = (p.models || []).slice(0, 3).map(m => m.id).join(', ') + (modelsCount > 3 ? ` +${modelsCount - 3}` : '');
      const safePidHtml = escapeHtml(p.id);
      const safePidJs = escapeHtml(String(p.id ?? '').replace(/\\/g, '\\\\').replace(/'/g, "\\'"));
      const isGuestWeb = method === 'web' && (!p.api_key || p.api_key === 'zero-auth' || p.api_key === 'guest' || (p.id || '').toLowerCase().includes('guest'));
      const methodBadge = isGuestWeb
        ? '<span class="inline-flex items-center text-[10px] px-2 py-0.5 rounded-full bg-teal-500/20 text-teal-300 border border-teal-500/40"><i class="fa-solid fa-bolt mr-1 text-[9px]"></i>Zero-Auth</span>'
        : (method === 'web'
          ? '<span class="inline-flex items-center text-[10px] px-2 py-0.5 rounded-full bg-teal-500/15 text-teal-300 border border-teal-500/30"><i class="fa-solid fa-globe mr-1 text-[9px]"></i>Web Session</span>'
          : (method === 'local'
            ? '<span class="inline-flex items-center text-[10px] px-2 py-0.5 rounded-full bg-emerald-500/15 text-emerald-300 border border-emerald-500/30"><i class="fa-solid fa-server mr-1 text-[9px]"></i>Local Server</span>'
            : '<span class="inline-flex items-center text-[10px] px-2 py-0.5 rounded-full bg-amber-500/15 text-amber-300 border border-amber-500/30"><i class="fa-solid fa-key mr-1 text-[9px]"></i>API Key</span>'));

      return `
        <tr class="hover:bg-white/[0.03] transition border-b border-white/[0.05] ${!isEnabled ? 'opacity-50' : ''}">
          <td class="px-4 py-3.5">
            <div class="font-bold text-white flex items-center gap-1.5">
              <span class="truncate max-w-[180px]">${escapeHtml(p.name || p.id)}</span>
              <button onclick="openEditProviderModal('${safePidJs}')" class="text-slate-400 hover:text-indigo-400 transition shrink-0" title="Edit provider"><i class="fa-solid fa-pen-to-square text-[10px]"></i></button>
              <span class="text-[9px] font-mono px-1.5 py-0.5 rounded-full bg-white/[0.05] text-slate-300 border border-white/[0.08]">${safePidHtml}</span>
            </div>
            <div class="text-[10px] text-slate-400 font-mono truncate max-w-[260px] mt-0.5">${escapeHtml(p.base_url)}</div>
          </td>
          <td class="px-3 py-3.5">
            <div class="flex items-center flex-wrap gap-1">${methodBadge}</div>
          </td>
          <td class="px-3 py-3.5">
            <span class="text-[11px] font-mono text-slate-300">${modelsCount} model${modelsCount === 1 ? '' : 's'}</span>
            <div class="text-[10px] font-mono text-slate-500 truncate max-w-[220px]">${escapeHtml(modelPreview || '—')}</div>
          </td>
          <td class="px-3 py-3.5">
            <span id="prov-ping-${safePidHtml}" class="text-[10px] font-mono text-slate-300 glass-pill px-2.5 py-0.5 rounded-full inline-flex items-center gap-1.5">
              <span class="w-1.5 h-1.5 rounded-full ${isEnabled ? 'bg-emerald-400' : 'bg-slate-500'}"></span>${isEnabled ? 'Ready' : 'Paused'}
            </span>
          </td>
          <td class="px-4 py-3.5 text-right">
            <div class="flex items-center justify-end space-x-1.5">
              <button onclick="openPlaygroundForProvider('${safePidJs}')" class="text-slate-400 hover:text-indigo-400 p-1 transition" title="Test in Live Playground"><i class="fa-solid fa-terminal text-xs"></i></button>
              <button onclick="testProvider('${safePidJs}')" class="text-slate-400 hover:text-amber-400 p-1 transition" title="Ping / Test Connection"><i class="fa-solid fa-bolt text-xs"></i></button>
              ${method === 'web' ? `<button onclick="refreshProviderCdp('${safePidJs}')" class="text-slate-400 hover:text-teal-400 p-1 transition" title="Sync session from Chrome CDP port 9222"><i class="fa-solid fa-rotate text-xs text-teal-400"></i></button>` : `<button onclick="discoverProvider('${safePidJs}')" class="text-slate-400 hover:text-purple-400 p-1 transition" title="Discover Models"><i class="fa-solid fa-arrows-rotate text-xs"></i></button>`}
              <button onclick="toggleProvider('${safePidJs}', ${!isEnabled})" class="relative inline-flex h-4 w-7 flex-shrink-0 cursor-pointer rounded-full border border-transparent transition-colors duration-200 ease-in-out focus:outline-none ${isEnabled ? 'bg-purple-600' : 'bg-slate-700'}" title="${isEnabled ? 'Disable' : 'Enable'}">
                <span class="pointer-events-none inline-block h-3 w-3 transform rounded-full bg-white shadow transition duration-200 ease-in-out ${isEnabled ? 'translate-x-3' : 'translate-x-0'}"></span>
              </button>
              <button onclick="deleteProvider('${safePidJs}')" class="text-slate-500 hover:text-rose-400 p-1 transition" title="Delete Provider"><i class="fa-solid fa-trash-can text-xs"></i></button>
            </div>
          </td>
        </tr>
      `;
    }

    function renderProviderEcosystemSection({ sectionId, title, icon, iconColor, count, desc, addTab, providers, showFailoverBanner = false, isGrid = true }) {
      const isCollapsed = collapsedSections.has(sectionId);
      let totalActiveModels = 0;
      let enabledCount = 0;
      let webCnt = 0;
      let apiCnt = 0;
      providers.forEach(p => {
        if (classifyProviderMethod(p) === 'web') webCnt++;
        else apiCnt++;
        if (p.enabled !== false) {
          enabledCount++;
          totalActiveModels += (p.models ? p.models.length : 0);
        }
      });
      const disabledCount = count - enabledCount;
      const summaryBadge = `<span class="text-[10px] text-slate-400 font-mono">${enabledCount} active (${totalActiveModels} models)${disabledCount > 0 ? `, ${disabledCount} paused` : ''}</span>`;
      const modeParts = [];
      if (webCnt > 0 && apiCnt > 0) {
        modeParts.push(`${webCnt} Web`);
        modeParts.push(`${apiCnt} API`);
      }
      const modeBreakdown = modeParts.length > 0
        ? `<span class="text-[10px] text-slate-400 font-mono hidden sm:inline">${modeParts.join(' · ')}</span>`
        : '';

      let html = `
        <div class="space-y-0 pt-1" id="acc-section-${sectionId}">
          <div class="flex flex-col sm:flex-row sm:items-center justify-between gap-2 pb-2.5 border-b border-white/[0.08] cursor-pointer group" onclick="toggleSection('${sectionId}', event)">
            <div class="flex items-center space-x-2.5 min-w-0 flex-1">
              <div class="w-9 h-9 rounded-xl ${iconColor.bg} border ${iconColor.border} flex items-center justify-center ${iconColor.text} text-sm shrink-0 shadow-sm">
                <i class="${icon}"></i>
              </div>
              <div class="min-w-0 flex-1">
                <div class="flex items-center space-x-2 flex-wrap gap-y-1">
                  <h3 class="text-sm sm:text-base font-bold text-white tracking-tight truncate">${title}</h3>
                  <span class="text-[10px] font-mono px-2 py-0.5 rounded-full ${iconColor.pillBg} ${iconColor.pillText} border ${iconColor.pillBorder} font-bold shrink-0">${count}</span>
                  ${modeBreakdown}
                  ${isCollapsed ? summaryBadge : ''}
                </div>
                ${desc ? `<p class="text-[11px] text-slate-400 mt-0.5 truncate">${desc}</p>` : ''}
              </div>
            </div>
            <div class="flex items-center gap-1.5 shrink-0" onclick="event.stopPropagation()">
              <button onclick="toggleProviderGroup('${sectionId}', true)" class="text-[10px] px-2.5 py-1 rounded-xl glass-pill hover:bg-emerald-500/20 hover:text-emerald-300 text-slate-300 font-medium transition flex items-center space-x-1" title="Enable all in this section">
                <i class="fa-solid fa-play text-emerald-400 text-[9px]"></i>
                <span>Enable</span>
              </button>
              <button onclick="toggleProviderGroup('${sectionId}', false)" class="text-[10px] px-2.5 py-1 rounded-xl glass-pill hover:bg-amber-500/20 hover:text-amber-300 text-slate-300 font-medium transition flex items-center space-x-1" title="Disable all in this section">
                <i class="fa-solid fa-pause text-amber-400 text-[9px]"></i>
                <span>Disable</span>
              </button>
              <button onclick="openAddAccountModal('${addTab || 'external'}')" class="text-xs px-3 py-1.5 rounded-xl ${iconColor.addBtnBg || 'bg-indigo-600 hover:bg-indigo-500'} text-white font-semibold transition flex items-center space-x-1.5 shadow-md active:scale-95">
                <i class="fa-solid fa-plus text-[10px]"></i>
                <span>Add ${title.split(' ')[0]}</span>
              </button>
              <button class="text-slate-500 hover:text-white p-1 transition group-hover:text-slate-300" title="${isCollapsed ? 'Expand' : 'Collapse'}">
                <i class="fa-solid ${isCollapsed ? 'fa-chevron-down' : 'fa-chevron-up'} text-[11px]"></i>
              </button>
            </div>
          </div>
      `;

      if (isCollapsed) {
        html += '</div>';
        return html;
      }

      html += '<div class="space-y-4 pt-3.5">';
      if (showFailoverBanner) {
        html += renderFailoverBannerHtml();
      }

      if (providers.length === 0) {
        html += `
          <div class="p-6 rounded-2xl glass-card text-center space-y-2 text-xs text-slate-400 border-dashed border-white/[0.1]">
            <p>No ${title} providers match the selected filter.</p>
            <button onclick="openAddAccountModal('${addTab || 'external'}')" class="text-xs px-3 py-1.5 rounded-xl glass-pill hover:bg-white/[0.08] text-slate-200 border border-white/[0.1] font-medium inline-flex items-center space-x-1.5 transition">
              <i class="fa-solid fa-plus text-[10px]"></i>
              <span>Add ${title.split(' ')[0]}</span>
            </button>
          </div>
        </div></div>`;
        return html;
      }

      const webProviders = providers.filter(p => classifyProviderMethod(p) === 'web');
      const apiProviders = providers.filter(p => classifyProviderMethod(p) !== 'web');

      let providerGroups = [];
      if (webProviders.length > 0 && apiProviders.length > 0) {
        if (sectionId === 'openai') {
          providerGroups = [
            {
              providerSection: sectionId,
              providerMethod: 'web',
              title: 'ChatGPT Web Sessions',
              icon: 'fa-solid fa-globe',
              iconColor: 'bg-teal-500/15 border-teal-500/30 text-teal-400',
              badgeColor: 'bg-teal-500/20 text-teal-300 border-teal-500/30',
              desc: 'ChatGPT Web · Zero-Auth Guest & Sentinel PoW',
              addTab: 'openai_web',
              addLabel: 'Add Web Session',
              providers: webProviders,
            },
            {
              providerSection: sectionId,
              providerMethod: 'api',
              title: 'OpenAI Direct API Keys',
              icon: 'fa-solid fa-key',
              iconColor: 'bg-emerald-500/15 border-emerald-500/30 text-emerald-400',
              badgeColor: 'bg-emerald-500/20 text-emerald-300 border-emerald-500/30',
              desc: 'OpenAI Platform API (GPT-4o, o1, o3-mini)',
              addTab: 'openai_api',
              addLabel: 'Add API Key',
              providers: apiProviders,
            },
          ];
        } else if (sectionId === 'deepseek') {
          providerGroups = [
            {
              providerSection: sectionId,
              providerMethod: 'web',
              title: 'DeepSeek Web Sessions',
              icon: 'fa-solid fa-globe',
              iconColor: 'bg-teal-500/15 border-teal-500/30 text-teal-400',
              badgeColor: 'bg-teal-500/20 text-teal-300 border-teal-500/30',
              desc: 'DeepSeek Web · Client-side PoW Solver (V3 & R1)',
              addTab: 'deepseek_web',
              addLabel: 'Add Web Session',
              providers: webProviders,
            },
            {
              providerSection: sectionId,
              providerMethod: 'api',
              title: 'DeepSeek Direct API Keys',
              icon: 'fa-solid fa-key',
              iconColor: 'bg-cyan-500/15 border-cyan-500/30 text-cyan-400',
              badgeColor: 'bg-cyan-500/20 text-cyan-300 border-cyan-500/30',
              desc: 'DeepSeek Platform API (api.deepseek.com)',
              addTab: 'deepseek_api',
              addLabel: 'Add API Key',
              providers: apiProviders,
            },
          ];
        } else if (sectionId === 'anthropic') {
          providerGroups = [
            {
              providerSection: sectionId,
              providerMethod: 'web',
              title: 'Claude Web Sessions',
              icon: 'fa-solid fa-globe',
              iconColor: 'bg-teal-500/15 border-teal-500/30 text-teal-400',
              badgeColor: 'bg-teal-500/20 text-teal-300 border-teal-500/30',
              desc: 'Claude Web Browser Sessions',
              addTab: addTab,
              addLabel: 'Add Web Session',
              providers: webProviders,
            },
            {
              providerSection: sectionId,
              providerMethod: 'api',
              title: 'Anthropic Direct API Keys',
              icon: 'fa-solid fa-key',
              iconColor: 'bg-amber-500/15 border-amber-500/30 text-amber-400',
              badgeColor: 'bg-amber-500/20 text-amber-300 border-amber-500/30',
              desc: 'Direct Messages API (Claude 3.7 Sonnet, 3.5 Haiku)',
              addTab: 'anthropic_api',
              addLabel: 'Add API Key',
              providers: apiProviders,
            },
          ];
        } else {
          providerGroups = [
            {
              providerSection: sectionId,
              providerMethod: 'web',
              title: 'Web Sessions',
              icon: 'fa-solid fa-globe',
              iconColor: 'bg-teal-500/15 border-teal-500/30 text-teal-400',
              badgeColor: 'bg-teal-500/20 text-teal-300 border-teal-500/30',
              desc: '',
              addTab: addTab,
              addLabel: 'Add Web',
              providers: webProviders,
            },
            {
              providerSection: sectionId,
              providerMethod: 'api',
              title: 'API Keys',
              icon: 'fa-solid fa-key',
              iconColor: 'bg-indigo-500/15 border-indigo-500/30 text-indigo-400',
              badgeColor: 'bg-indigo-500/20 text-indigo-300 border-indigo-500/30',
              desc: '',
              addTab: addTab,
              addLabel: 'Add Key',
              providers: apiProviders,
            },
          ];
        }
      }

      const hasMultipleGroups = providerGroups.length > 1;

      if (isGrid) {
        if (hasMultipleGroups) {
          html += '<div class="space-y-6">';
          providerGroups.forEach(grp => {
            html += `
              <div class="space-y-3">
                ${renderSubGroupHeader({ ...grp, count: grp.providers.length })}
                <div class="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4">
                  ${grp.providers.map(p => renderSingleProviderCard(p)).join('')}
                </div>
              </div>
            `;
          });
          html += '</div></div></div>';
        } else {
          html += '<div class="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4">';
          html += providers.map(p => renderSingleProviderCard(p)).join('');
          html += '</div></div></div>';
        }
      } else {
        if (hasMultipleGroups) {
          html += '<div class="space-y-6">';
          providerGroups.forEach(grp => {
            html += `
              <div class="space-y-3">
                ${renderSubGroupHeader({ ...grp, count: grp.providers.length })}
                <div class="overflow-x-auto rounded-2xl border border-dark-border bg-dark-card shadow-sm custom-scrollbar">
                  <table class="w-full text-left text-xs">
                    <thead class="bg-slate-900/80 text-slate-400 border-b border-dark-border uppercase font-mono text-[10px]">
                      <tr>
                        <th class="px-4 py-3">Provider / Endpoint</th>
                        <th class="px-3 py-3">Connection Mode</th>
                        <th class="px-3 py-3">Models</th>
                        <th class="px-3 py-3">Status</th>
                        <th class="px-4 py-3 text-right">Actions</th>
                      </tr>
                    </thead>
                    <tbody class="divide-y divide-slate-800/80 text-slate-300 font-sans">
                      ${grp.providers.map(p => renderProviderTableRow(p)).join('')}
                    </tbody>
                  </table>
                </div>
              </div>
            `;
          });
          html += '</div></div></div>';
        } else {
          html += `
            <div class="overflow-x-auto rounded-2xl border border-dark-border bg-dark-card shadow-sm custom-scrollbar">
              <table class="w-full text-left text-xs">
                <thead class="bg-slate-900/80 text-slate-400 border-b border-dark-border uppercase font-mono text-[10px]">
                  <tr>
                    <th class="px-4 py-3">Provider / Endpoint</th>
                    <th class="px-3 py-3">Connection Mode</th>
                    <th class="px-3 py-3">Models</th>
                    <th class="px-3 py-3">Status</th>
                    <th class="px-4 py-3 text-right">Actions</th>
                  </tr>
                </thead>
                <tbody class="divide-y divide-slate-800/80 text-slate-300 font-sans">
                  ${providers.map(p => renderProviderTableRow(p)).join('')}
                </tbody>
              </table>
            </div></div></div>
          `;
        }
      }
      return html;
    }

    async function toggleProviderGroup(groupName, enable, methodFilter = null) {
      let targets = [];
      if (['openai', 'anthropic', 'deepseek', 'mistral', 'local', 'gateways'].includes(groupName)) {
        targets = (rawProvidersData || []).filter(p => classifyProviderCompany(p) === groupName);
      } else {
        targets = rawProvidersData || [];
      }

      if (methodFilter === 'web') {
        targets = targets.filter(p => classifyProviderMethod(p) === 'web');
      } else if (methodFilter === 'api') {
        targets = targets.filter(p => classifyProviderMethod(p) !== 'web');
      }

      if (targets.length === 0) return;
      const action = enable ? 'enable' : 'disable';
      const label = methodFilter ? `${groupName} (${methodFilter.toUpperCase()})` : groupName;
      showToast(`${enable ? 'Enabling' : 'Disabling'} ${label} providers...`, 'info');
      try {
        await Promise.all(targets.map(p =>
          fetch(`/api/providers/${encodeURIComponent(p.id)}/toggle`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ enabled: enable })
          })
        ));
        showToast(`All ${label} providers ${action}d!`, 'success');
        await loadAccounts(true);
        await loadModels();
      } catch (err) {
        showToast(`Error: ${err.message}`, 'error');
      }
    }

    function renderExternalProvidersSection(isGrid = true) {
      const sectionId = 'acc-section-external';
      const isCollapsed = collapsedSections.has('external');
      const count = rawProvidersData.length;
      let totalActiveModels = 0;
      let enabledCount = 0;
      rawProvidersData.forEach(p => {
        if (p.enabled !== false) {
          enabledCount++;
          totalActiveModels += (p.models ? p.models.length : 0);
        }
      });
      const disabledCount = count - enabledCount;
      const summaryBadge = `<span class="text-[10px] text-slate-400 font-mono">${enabledCount} active (${totalActiveModels} models)${disabledCount > 0 ? `, ${disabledCount} paused` : ''}</span>`;

      let html = `
        <div class="space-y-0 pt-1" id="${sectionId}">
          <div class="flex flex-col sm:flex-row sm:items-center justify-between gap-2 pb-2.5 border-b border-slate-800/80 cursor-pointer group" onclick="toggleSection('external', event)">
            <div class="flex items-center space-x-2.5 min-w-0 flex-1">
              <div class="w-8 h-8 rounded-xl bg-purple-500/15 border border-purple-500/30 flex items-center justify-center text-purple-400 text-sm shrink-0">
                <i class="fa-solid fa-brain"></i>
              </div>
              <div class="min-w-0 flex-1">
                <div class="flex items-center space-x-2 flex-wrap gap-y-1">
                  <h3 class="text-sm sm:text-base font-bold text-white truncate">External LLM Providers & Local Models</h3>
                  <span class="text-[10px] font-mono px-2 py-0.5 rounded-full bg-purple-500/20 text-purple-300 border border-purple-500/30 font-bold shrink-0">${count}</span>
                  ${isCollapsed ? summaryBadge : ''}
                </div>
                <p class="text-[11px] text-slate-400 mt-0.5 truncate">Two-way gateway: Local Ollama, OpenRouter, DeepSeek, Groq, NVIDIA NIM in Antigravity IDE & 429 auto-failover</p>
              </div>
            </div>
            <div class="flex items-center gap-1.5 shrink-0" onclick="event.stopPropagation()">
              <button onclick="toggleSectionAccounts('external', true)" class="text-[10px] px-2 py-1 rounded-lg bg-slate-900 hover:bg-emerald-600 hover:text-white text-slate-400 border border-slate-800 font-medium transition flex items-center space-x-1" title="Enable all external providers">
                <i class="fa-solid fa-play text-emerald-400 text-[9px]"></i>
                <span>Enable</span>
              </button>
              <button onclick="toggleSectionAccounts('external', false)" class="text-[10px] px-2 py-1 rounded-lg bg-slate-900 hover:bg-amber-600 hover:text-white text-slate-400 border border-slate-800 font-medium transition flex items-center space-x-1" title="Disable all external providers">
                <i class="fa-solid fa-pause text-amber-400 text-[9px]"></i>
                <span>Disable</span>
              </button>
              <button onclick="openAddAccountModal('external')" class="text-xs px-3 py-1.5 rounded-xl bg-purple-600 hover:bg-purple-500 text-white font-semibold transition flex items-center space-x-1.5 shadow-sm">
                <i class="fa-solid fa-plus text-[10px]"></i>
                <span>+ Add External AI</span>
              </button>
              <button class="text-slate-500 hover:text-white p-1 transition group-hover:text-slate-300" title="${isCollapsed ? 'Expand' : 'Collapse'}">
                <i class="fa-solid ${isCollapsed ? 'fa-chevron-down' : 'fa-chevron-up'} text-[11px]"></i>
              </button>
            </div>
          </div>
      `;

      if (isCollapsed) {
        html += '</div>';
        return html;
      }

      html += '<div class="space-y-4 pt-3.5">';
      html += renderFailoverBannerHtml();

      if (rawProvidersData.length === 0) {
        html += `
          <div class="p-6 rounded-2xl bg-dark-card/50 border border-dark-border border-dashed text-center space-y-2 text-xs text-slate-400">
            <p>No external LLM providers configured yet.</p>
            <button onclick="openAddAccountModal('external')" class="text-xs px-3 py-1.5 rounded-lg bg-purple-600 hover:bg-purple-500 text-white font-medium inline-flex items-center space-x-1.5 transition shadow">
              <i class="fa-solid fa-plus text-[10px]"></i>
              <span>Connect Ollama / OpenRouter / DeepSeek</span>
            </button>
          </div>
        </div></div>
        `;
        return html;
      }

      html += '<div class="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4">';
      html += rawProvidersData.map(p => renderSingleProviderCard(p)).join('');
      html += '</div></div></div>';
      return html;
    }

    function renderAccountCard(acc) {
      const esc = typeof escapeHtml === 'function'
        ? escapeHtml
        : (v => String(v ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&#39;'));
      const escJs = (v) => esc(String(v ?? '').replace(/\\/g, '\\\\').replace(/'/g, "\\'").replace(/\r?\n/g, ' '));
      const isBatchChecked = (typeof selectedBatchAccountIds !== 'undefined' && selectedBatchAccountIds.has(acc.account_id)) ? 'checked' : '';
      const safeAccIdHtml = esc(acc.account_id);
      const safeAccIdJs = escJs(acc.account_id);
      const safeNameHtml = esc(formatDisplayName(acc));
      const safeEmailHtml = esc(formatDisplayEmail(acc.email));
      const isEnabled = acc.enabled !== false;
      const isApiKey = acc.auth_method === 'api_key';
      const isWeb = acc.auth_method === 'gemini_web';
      const qDetails = acc.quota_details || {};
      const geminiQ = qDetails.gemini || { percent: 100, fraction: 1.0 };
      const claudeQ = qDetails['3p'] || qDetails.claude || { percent: 100, fraction: 1.0 };
      const claudeAvailable = claudeQ.available !== false && claudeQ.window !== 'n/a';
      const geminiPct = Math.round(geminiQ.percent ?? (geminiQ.fraction * 100));
      const claudePct = claudeAvailable ? Math.round(claudeQ.percent ?? (claudeQ.fraction * 100)) : 0;

      const geminiWindow = geminiQ.window || '5h';
      const claudeWindow = claudeQ.window || 'weekly';

      const geminiWk = geminiQ['weekly'];
      const gemini5h = geminiQ['5h'];
      const hasGemini5h = !gemini5h || gemini5h.available !== false;
      const claude5h = claudeQ['5h'];
      const claudeWk = claudeQ['weekly'];

      const gemini5hPct = gemini5h ? Math.round(gemini5h.percent ?? (gemini5h.fraction * 100)) : (geminiWindow === '5h' ? geminiPct : 100);
      const geminiWkPct = geminiWk ? Math.round(geminiWk.percent ?? (geminiWk.fraction * 100)) : (geminiWindow === 'weekly' ? geminiPct : 100);
      const claude5hPct = claude5h ? Math.round(claude5h.percent ?? (claude5h.fraction * 100)) : (claudeWindow === '5h' ? claudePct : 100);
      const claudeWkPct = claudeWk ? Math.round(claudeWk.percent ?? (claudeWk.fraction * 100)) : (claudeWindow === 'weekly' ? claudePct : 100);

      const geminiResetBadge = formatResetBadge(geminiQ.reset_time, geminiPct, geminiWindow === 'weekly' ? 'Wk' : '5h');
      const claudeResetBadge = formatResetBadge(claudeQ.reset_time, claudePct, claudeWindow === '5h' ? '5h' : 'Wk');

      const geminiIsExhausted = hasGemini5h ? (geminiWkPct <= 0 || gemini5hPct <= 0) : (geminiWkPct <= 0);
      const geminiCooldown = (acc.rate_limited_models && acc.rate_limited_models.gemini) ? acc.rate_limited_models.gemini : (geminiQ.cooldown_seconds || 0);
      const geminiIsRateLimited = geminiCooldown > 0 || (Boolean(geminiQ.is_rate_limited) && !geminiIsExhausted);

      const claudeIsExhausted = claudeAvailable ? (claudeWkPct <= 0 || claude5hPct <= 0) : false;
      const claudeCooldown = claudeAvailable ? ((acc.rate_limited_models && (acc.rate_limited_models['3p'] || acc.rate_limited_models.claude)) ? (acc.rate_limited_models['3p'] || acc.rate_limited_models.claude) : (claudeQ.cooldown_seconds || 0)) : 0;
      const claudeIsRateLimited = claudeAvailable ? (claudeCooldown > 0 || (Boolean(claudeQ.is_rate_limited) && !claudeIsExhausted)) : false;

      const maxAccountCooldown = Math.max(
        acc.rate_limited_models && Object.keys(acc.rate_limited_models).length > 0 ? Math.max(0, ...Object.values(acc.rate_limited_models)) : 0,
        geminiCooldown,
        claudeCooldown
      );
      const formatCooldown = (s) => {
        if (!s || s <= 0) return '0s';
        if (s <= 60) return s + 's';
        if (s < 3600) return Math.round(s / 60) + 'm';
        if (s < 86400) return (s / 3600).toFixed(1) + 'h';
        return (s / 86400).toFixed(1) + 'd';
      };

      let quotaSectionHtml = '';
      if (isWeb) {
        const isGuest = acc.is_guest || (acc.account_id && acc.account_id.startsWith('gw_guest'));
        if (isGuest) {
          quotaSectionHtml = `
            <div class="p-3 rounded-xl glass-well space-y-2 text-xs">
              <div class="flex items-center justify-between">
                <span class="text-slate-300 flex items-center font-medium">
                  <i class="fa-solid fa-bolt text-blue-400 mr-2 text-xs"></i> Zero-Auth Guest Session
                </span>
                ${!isEnabled
                  ? '<span class="px-2 py-0.5 rounded-full text-[10px] glass-pill text-slate-400 font-semibold font-mono">Paused</span>'
                  : '<span class="px-2 py-0.5 rounded-full text-[10px] bg-blue-500/15 text-blue-300 font-semibold border border-blue-500/30 flex items-center gap-1.5"><span class="w-1.5 h-1.5 rounded-full bg-blue-400 animate-pulse"></span>Ready</span>'}
              </div>
              <div class="grid grid-cols-2 gap-2 text-[11px] pt-1">
                <div class="p-2 rounded-lg bg-white/[0.02] border border-white/[0.05]">
                  <div class="text-[10px] text-slate-400">Target Model</div>
                  <div class="font-mono font-semibold text-blue-300 mt-0.5">Flash-Lite</div>
                </div>
                <div class="p-2 rounded-lg bg-white/[0.02] border border-white/[0.05]">
                  <div class="text-[10px] text-slate-400">Authorization</div>
                  <div class="font-mono font-semibold text-emerald-400 mt-0.5">Zero-Auth Guest</div>
                </div>
              </div>
              <div class="flex items-center gap-1.5 pt-1">
                <button onclick="openPlaygroundForAccount('${safeAccIdJs}')" class="flex-1 py-1.5 px-2 rounded-xl bg-indigo-500/10 hover:bg-indigo-500/20 text-indigo-300 hover:text-white text-[11px] font-medium border border-indigo-500/25 transition flex items-center justify-center gap-1 shadow-sm" title="Test in Live Playground">
                  <i class="fa-solid fa-terminal text-[10px]"></i> Playground
                </button>
                <button onclick="testAccount('${safeAccIdJs}')" class="flex-1 py-1.5 px-2 rounded-xl bg-blue-500/10 hover:bg-blue-500/20 text-blue-300 hover:text-white text-[11px] font-medium border border-blue-500/25 transition flex items-center justify-center gap-1 shadow-sm" title="Test session connectivity">
                  <i class="fa-solid fa-vial-circle-check text-[10px]"></i> Test
                </button>
              </div>
            </div>
          `;
        } else {
          quotaSectionHtml = `
            <div class="p-3 rounded-xl glass-well space-y-2 text-xs">
              <div class="flex items-center justify-between">
                <span class="text-slate-300 flex items-center font-medium">
                  <i class="fa-solid fa-globe text-teal-400 mr-2 text-xs"></i> Browser Session
                </span>
                ${!isEnabled
                  ? '<span class="px-2 py-0.5 rounded-full text-[10px] glass-pill text-slate-400 font-semibold font-mono">Paused</span>'
                  : (acc.has_cookies
                    ? '<span class="px-2 py-0.5 rounded-full text-[10px] bg-emerald-500/15 text-emerald-300 font-semibold border border-emerald-500/30 flex items-center gap-1.5"><span class="w-1.5 h-1.5 rounded-full bg-emerald-400 animate-pulse"></span>Ready</span>'
                    : '<span class="px-2 py-0.5 rounded-full text-[10px] bg-amber-500/15 text-amber-300 font-semibold border border-amber-500/30 flex items-center gap-1.5"><span class="w-1.5 h-1.5 rounded-full bg-amber-400"></span>No Cookies</span>')}
              </div>
              <div class="grid grid-cols-2 gap-2 text-[11px] pt-1">
                <div class="p-2 rounded-lg bg-white/[0.02] border border-white/[0.05]">
                  <div class="text-[10px] text-slate-400">Cookies</div>
                  <div class="font-mono font-semibold text-slate-200 mt-0.5">${esc(acc.cookies_count || 0)} active</div>
                </div>
                <div class="p-2 rounded-lg bg-white/[0.02] border border-white/[0.05]">
                  <div class="text-[10px] text-slate-400">CSRF / AT Token</div>
                  <div class="font-mono font-semibold ${acc.has_at_token ? 'text-teal-300' : 'text-slate-400'} mt-0.5">${acc.has_at_token ? 'Verified' : 'Ready'}</div>
                </div>
              </div>
              <div class="flex items-center gap-1.5 pt-1">
                <button onclick="openPlaygroundForAccount('${safeAccIdJs}')" class="flex-1 py-1.5 px-2 rounded-xl bg-indigo-500/10 hover:bg-indigo-500/20 text-indigo-300 hover:text-white text-[11px] font-medium border border-indigo-500/25 transition flex items-center justify-center gap-1 shadow-sm" title="Test in Live Playground">
                  <i class="fa-solid fa-terminal text-[10px]"></i> Playground
                </button>
                <button onclick="testAccount('${safeAccIdJs}')" class="flex-1 py-1.5 px-2 rounded-xl bg-teal-500/10 hover:bg-teal-500/20 text-teal-300 hover:text-white text-[11px] font-medium border border-teal-500/25 transition flex items-center justify-center gap-1 shadow-sm" title="Test session connectivity">
                  <i class="fa-solid fa-vial-circle-check text-[10px]"></i> Test
                </button>
                <button onclick="refreshWebCookies('${safeAccIdJs}')" class="py-1.5 px-2.5 rounded-xl glass-pill text-slate-300 hover:text-white text-[11px] font-medium transition flex items-center justify-center gap-1 shadow-sm" title="Sync cookies from Chrome CDP port ${esc(acc.cdp_port || 9222)}">
                  <i class="fa-solid fa-rotate text-teal-400 text-[10px]"></i> CDP
                </button>
              </div>
            </div>
          `;
        }
      } else if (isApiKey) {
        if (acc.error_message) {
          quotaSectionHtml = `
            <div class="p-3 rounded-xl bg-rose-500/10 border border-rose-500/30 text-xs space-y-1">
              <div class="text-rose-400 font-semibold flex items-center">
                <i class="fa-solid fa-triangle-exclamation mr-1.5"></i> Key Expired / Invalid
              </div>
              <p class="text-[10px] text-rose-300/90 leading-tight">
                Get a permanent key at <a href="https://aistudio.google.com/app/apikey" target="_blank" class="underline text-indigo-300">aistudio.google.com</a>
              </p>
            </div>
          `;
        } else {
          const accModels = Array.isArray(acc.available_models)
            ? acc.available_models
            : Object.keys(acc.available_models || {});
          const accModelsCount = accModels.length;
          const accModelsMeta = acc.available_models_meta || {};
          const accModelsHtml = accModelsCount > 0
            ? accModels.map(mId => {
                const rawMid = String(mId).replace(/^models\//i, '').replace(/^aistudio\//i, '');
                const isoMid = `aistudio/${rawMid}`;
                const meta = accModelsMeta[rawMid] || accModelsMeta[mId] || {};
                const explicitThink = typeof meta.supports_thinking === 'boolean' ? meta.supports_thinking : null;
                const heuristicThink = /helium|hydrogen|neon|carbon|2\.5-pro|2\.5-flash|3-flash|3-pro|3\.1-pro|3\.1-flash|3\.5-flash|3\.6-|3\.7-|3\.8-|gemini-4-|thinking/i.test(rawMid)
                  && !/-(low|medium|med|high|xhigh|extra-high|minimal|off|none|disabled)$/i.test(rawMid)
                  && !/embedding|imagen|veo|tts|audio|image|aqa|1\.0|1\.5|2\.0-flash-lite/i.test(rawMid);
                const isThinkCapable = explicitThink !== null ? explicitThink : heuristicThink;
                const safeIsoJs = esc(isoMid.replace(/\\/g, '\\\\').replace(/'/g, "\\'"));
                const safeRawJs = esc(String(mId).replace(/\\/g, '\\\\').replace(/'/g, "\\'"));
                const thinkSuffixList = Array.isArray(meta.thinking_suffixes) && meta.thinking_suffixes.length > 0
                  ? meta.thinking_suffixes.join(', -')
                  : 'low, -medium, -high, -xhigh';
                const thinkHint = explicitThink === true
                  ? `<span class="inline-flex items-center justify-center text-[9px] px-1.5 py-0.5 rounded bg-amber-500/15 text-amber-300 border border-amber-500/25" title="Verified thinking support (-${esc(thinkSuffixList)})">think</span>`
                  : (explicitThink === false
                    ? ''
                    : (heuristicThink
                      ? `<span class="inline-flex items-center justify-center text-[9px] px-1.5 py-0.5 rounded bg-white/[0.04] text-slate-400 border border-white/[0.08]" title="Thinking not verified yet — click Verify to probe AI Studio API">think?</span>`
                      : ''));
                return `
                <span class="inline-flex items-center gap-1.5 text-[10px] font-mono px-2 py-0.5 rounded-lg glass-well border border-amber-500/20 text-amber-200 hover:border-amber-400/40 transition" title="Isolated AI Studio ID: ${esc(isoMid)}${isThinkCapable ? ' (supports -' + esc(thinkSuffixList) + ')' : ''} — click to copy">
                  <span onclick="navigator.clipboard?.writeText('${safeIsoJs}'); showToast('Copied ${safeIsoJs}', 'success')" class="whitespace-normal leading-tight font-medium cursor-pointer">${esc(isoMid)}</span>
                  ${thinkHint}
                  <button type="button" aria-label="Remove model ${esc(isoMid)}" onclick="removeAccountModel('${safeAccIdJs}','${safeRawJs}')" class="min-w-[24px] min-h-[24px] inline-flex items-center justify-center rounded text-slate-400 hover:text-red-400 transition" title="Remove model"><i class="fa-solid fa-xmark text-[10px]"></i></button>
                </span>
              `;
              }).join('')
            : '<span class="text-[10px] text-slate-500 italic">No models listed. Click Discover or Add.</span>';

          const keyCount = acc.api_keys_count || 1;
          quotaSectionHtml = `
            <div class="p-3 rounded-xl glass-well space-y-2.5 text-xs">
              <div class="flex items-center justify-between gap-2">
                <span class="text-slate-300 flex items-center font-medium">
                  <i class="fa-solid fa-key text-amber-400 mr-2 text-xs"></i> Google AI Studio
                  <button type="button" onclick="openManageApiKeysModal('${safeAccIdJs}')" class="ml-2 text-[9px] px-2 py-0.5 rounded bg-amber-500/15 hover:bg-amber-500/25 text-amber-300 border border-amber-500/30 font-mono transition flex items-center gap-1" title="Manage / add multiple project API keys to this account">
                    <span>${keyCount} ${keyCount === 1 ? 'key' : 'keys'} · + Add</span>
                  </button>
                </span>
                <span class="text-emerald-400 font-semibold font-mono text-[11px] flex items-center gap-1"><span class="w-1.5 h-1.5 rounded-full bg-emerald-400"></span>Active · Free/PayG</span>
              </div>
              <div class="pt-1 border-t border-white/[0.06]">
                <div class="flex items-center justify-between mb-1.5">
                  <span class="text-[10px] font-semibold tracking-wider uppercase text-slate-400 font-mono">Active Models (${accModelsCount})</span>
                  <button onclick="addAccountModel('${safeAccIdJs}')" class="text-[10px] text-indigo-300 hover:text-white flex items-center gap-1" title="Add model with thinking toggle"><i class="fa-solid fa-plus text-[9px]"></i> Add</button>
                </div>
                <div class="flex flex-wrap gap-1 max-h-24 overflow-y-auto custom-scrollbar">
                  ${accModelsHtml}
                </div>
              </div>
              <div class="grid grid-cols-4 gap-1.5 pt-1">
                <button onclick="openPlaygroundForAccount('${safeAccIdJs}')" class="py-1.5 px-1.5 rounded-xl bg-indigo-500/10 hover:bg-indigo-500/20 text-indigo-300 hover:text-white text-[10px] font-medium border border-indigo-500/25 transition flex items-center justify-center gap-1 shadow-sm" title="Test in Live Playground">
                  <i class="fa-solid fa-terminal text-[9px]"></i> Play
                </button>
                <button onclick="testAccount('${safeAccIdJs}')" class="py-1.5 px-1.5 rounded-xl bg-amber-500/10 hover:bg-amber-500/20 text-amber-300 hover:text-white text-[10px] font-medium border border-amber-500/25 transition flex items-center justify-center gap-1 shadow-sm" title="Test API Key">
                  <i class="fa-solid fa-vial-circle-check text-[9px]"></i> Test
                </button>
                <button onclick="verifyAccountModels('${safeAccIdJs}')" class="py-1.5 px-1.5 rounded-xl bg-emerald-500/10 hover:bg-emerald-500/20 text-emerald-300 hover:text-white text-[10px] font-medium border border-emerald-500/25 transition flex items-center justify-center gap-1 shadow-sm" title="Live-test all models & remove non-working / paid-only ones">
                  <i class="fa-solid fa-shield-halved text-[9px]"></i> Verify
                </button>
                <button onclick="discoverAccountModels('${safeAccIdJs}')" class="py-1.5 px-1.5 rounded-xl glass-pill hover:bg-purple-500/15 hover:text-purple-300 hover:border-purple-500/30 text-slate-300 text-[10px] font-medium transition flex items-center justify-center gap-1 shadow-sm" title="Auto-discover chat models from Google AI Studio">
                  <i class="fa-solid fa-arrows-rotate text-purple-400 text-[9px]"></i> Sync
                </button>
              </div>
            </div>
          `;
        }
      } else {
        quotaSectionHtml = `
          <div class="grid ${claudeAvailable ? 'grid-cols-2' : 'grid-cols-1'} gap-2 text-xs pt-1">
            <!-- Gemini Models Box -->
            <div class="p-3 rounded-xl glass-well space-y-2 flex flex-col justify-between" title="${esc(geminiQ.description || 'Gemini Models (Neon, Carbon, Hydrogen, Orchestrator, 3.8 Flash): Weekly / 5-Hour Limits')}">
              <div class="space-y-1.5">
                <div class="flex justify-between text-[11px] items-center border-b border-white/[0.06] pb-1.5">
                  <span class="text-slate-200 font-semibold flex items-center gap-1.5">
                    <i class="fa-brands fa-google text-blue-400 text-[10px]"></i>
                    <span>Gemini</span>
                    ${!claudeAvailable ? '<span class="text-[9px] px-1.5 py-0.5 rounded bg-slate-800/80 text-slate-400 border border-white/[0.06] font-mono">Free Tier · Gemini Only</span>' : ''}
                  </span>
                  <button onclick="openQuotaModal('${safeAccIdJs}')" class="text-[10px] text-blue-400 hover:text-blue-300 font-medium flex items-center gap-1 transition" title="View official agy Models & Quota">
                    <i class="fa-solid fa-chart-pie text-[9px]"></i><span>Quota</span>
                  </button>
                </div>
                <div>
                  <div class="flex justify-between text-[11px] items-center text-slate-400">
                    <span class="truncate">Weekly Limit</span>
                    <span class="font-bold font-mono ${geminiWkPct <= 0 ? 'text-red-400' : 'text-slate-100'}">${geminiWkPct}%</span>
                  </div>
                  <div class="w-full h-1.5 sm:h-2 bg-slate-950/80 rounded-full overflow-hidden mt-1 border border-white/[0.06] shadow-inner">
                    <div class="h-full rounded-full transition-all duration-300 ${geminiWkPct <= 0 ? 'bg-red-500' : (geminiWkPct > 30 ? 'bg-gradient-to-r from-blue-500 to-indigo-500 shadow-[0_0_8px_rgba(59,130,246,0.35)]' : 'bg-gradient-to-r from-amber-500 to-yellow-400')}" style="width: ${Math.max(0, Math.min(100, geminiWkPct))}%"></div>
                  </div>
                </div>
                ${hasGemini5h ? `
                <div>
                  <div class="flex justify-between text-[11px] items-center text-slate-400">
                    <span class="truncate">5-Hour Limit</span>
                    <span class="font-bold font-mono ${gemini5hPct <= 0 ? 'text-red-400' : 'text-slate-100'}">${gemini5hPct}%</span>
                  </div>
                  <div class="w-full h-1.5 sm:h-2 bg-slate-950/80 rounded-full overflow-hidden mt-1 border border-white/[0.06] shadow-inner">
                    <div class="h-full rounded-full transition-all duration-300 ${gemini5hPct <= 0 ? 'bg-red-500' : (gemini5hPct > 30 ? 'bg-gradient-to-r from-cyan-400 to-teal-400 shadow-[0_0_8px_rgba(6,182,212,0.35)]' : 'bg-gradient-to-r from-amber-500 to-yellow-400')}" style="width: ${Math.max(0, Math.min(100, gemini5hPct))}%"></div>
                  </div>
                </div>
                ` : ''}
              </div>
              <div class="text-[10px] flex justify-between items-center text-slate-400 pt-1.5 border-t border-white/[0.06]">
                <span class="text-[10px] text-slate-400 truncate">${
                  geminiIsExhausted
                    ? '<span class="text-red-400 font-semibold">Exhausted</span>'
                    : (geminiCooldown > 0
                        ? `<span class="text-amber-400 font-semibold flex items-center gap-1"><i class="fa-solid fa-clock-rotate-left text-[8px]"></i>Cooldown (${formatCooldown(geminiCooldown)})</span>`
                        : 'Quota available')
                }</span>
                <span class="${geminiIsExhausted ? 'text-red-400 font-semibold' : (geminiCooldown > 0 ? 'text-amber-400' : 'text-slate-400')}">${esc(geminiResetBadge)}</span>
              </div>
            </div>

            ${claudeAvailable ? `
            <!-- Claude & GPT Models Box -->
            <div class="p-3 rounded-xl glass-well space-y-2 flex flex-col justify-between" title="${esc(claudeQ.description || 'Claude & GPT Models (Opus 5.5, Sonnet 5.5, GPT-OSS 120B): Weekly + 5-Hour Limits')}">
              <div class="space-y-1.5">
                <div class="flex justify-between text-[11px] items-center border-b border-white/[0.06] pb-1.5">
                  <span class="text-slate-200 font-semibold flex items-center gap-1.5">
                    <i class="fa-solid fa-brain text-purple-400 text-[10px]"></i>
                    <span class="truncate">Claude & GPT</span>
                  </span>
                  <button onclick="openQuotaModal('${safeAccIdJs}')" class="text-[10px] text-purple-400 hover:text-purple-300 font-medium flex items-center gap-1 transition" title="View official agy Models & Quota">
                    <i class="fa-solid fa-chart-pie text-[8px]"></i><span>Quota</span>
                  </button>
                </div>
                <div>
                  <div class="flex justify-between text-[11px] items-center text-slate-400">
                    <span class="truncate">Weekly Limit</span>
                    <span class="font-bold font-mono ${claudeWkPct <= 0 ? 'text-red-400' : 'text-slate-100'}">${claudeWkPct}%</span>
                  </div>
                  <div class="w-full h-1.5 sm:h-2 bg-slate-950/80 rounded-full overflow-hidden mt-1 border border-white/[0.06] shadow-inner">
                    <div class="h-full rounded-full transition-all duration-300 ${claudeWkPct <= 0 ? 'bg-red-500' : (claudeWkPct > 30 ? 'bg-gradient-to-r from-purple-500 to-indigo-500 shadow-[0_0_8px_rgba(168,85,247,0.35)]' : 'bg-gradient-to-r from-amber-500 to-yellow-400')}" style="width: ${Math.max(0, Math.min(100, claudeWkPct))}%"></div>
                  </div>
                </div>
                <div>
                  <div class="flex justify-between text-[11px] items-center text-slate-400">
                    <span class="truncate">5-Hour Limit</span>
                    <span class="font-bold font-mono ${claude5hPct <= 0 ? 'text-red-400' : 'text-slate-100'}">${claude5hPct}%</span>
                  </div>
                  <div class="w-full h-1.5 sm:h-2 bg-slate-950/80 rounded-full overflow-hidden mt-1 border border-white/[0.06] shadow-inner">
                    <div class="h-full rounded-full transition-all duration-300 ${claude5hPct <= 0 ? 'bg-red-500' : (claude5hPct > 30 ? 'bg-gradient-to-r from-fuchsia-400 to-pink-500 shadow-[0_0_8px_rgba(232,121,249,0.35)]' : 'bg-gradient-to-r from-amber-500 to-yellow-400')}" style="width: ${Math.max(0, Math.min(100, claude5hPct))}%"></div>
                  </div>
                </div>
              </div>
              <div class="text-[10px] flex justify-between items-center text-slate-400 pt-1.5 border-t border-white/[0.06]">
                <span class="text-[10px] text-slate-400 truncate">${
                  claudeIsExhausted
                    ? '<span class="text-red-400 font-semibold">Exhausted</span>'
                    : (claudeCooldown > 0
                        ? `<span class="text-amber-400 font-semibold flex items-center gap-1"><i class="fa-solid fa-clock-rotate-left text-[8px]"></i>Cooldown (${formatCooldown(claudeCooldown)})</span>`
                        : 'Quota available')
                }</span>
                <span class="${claudeIsExhausted ? 'text-red-400 font-semibold' : (claudeCooldown > 0 ? 'text-amber-400' : 'text-slate-400')}">${esc(claudeResetBadge)}</span>
              </div>
            </div>
            ` : ''}
          </div>
        `;
      }

      const isCliActive = !isWeb && !isApiKey && (acc.account_id === cliActiveAccountId);
      const isHubActive = !isWeb && !isApiKey && (acc.account_id === (typeof standaloneActiveAccountId !== 'undefined' ? standaloneActiveAccountId : null));
      const isIdeActive = !isWeb && !isApiKey && (acc.account_id === (typeof ideActiveAccountId !== 'undefined' ? ideActiveAccountId : null));
      const isStandaloneActive = isHubActive;
      const isBothActive = isCliActive && isHubActive;

      let agyActiveBadges = [];
      if (isCliActive) agyActiveBadges.push('CLI');
      if (isHubActive) agyActiveBadges.push('Hub');
      if (isIdeActive) agyActiveBadges.push('IDE');

      let agyActiveCardBadge = '';
      if (agyActiveBadges.length > 0) {
        const badgeText = agyActiveBadges.join(' + ') + ' Active';
        const badgeColor = isCliActive
          ? 'bg-emerald-500/20 text-emerald-300 border-emerald-500/30'
          : (isHubActive ? 'bg-cyan-500/20 text-cyan-300 border-cyan-500/30' : 'bg-purple-500/20 text-purple-300 border-purple-500/30');
        const dotColor = isCliActive ? 'bg-emerald-400' : (isHubActive ? 'bg-cyan-400' : 'bg-purple-400');
        agyActiveCardBadge = `<span class="text-[9px] sm:text-[10px] px-2 py-0.5 rounded-full ${badgeColor} font-semibold border flex items-center space-x-1 shrink-0 shadow-sm" title="Active session in ${agyActiveBadges.join(' and ')}"><span class="w-1.5 h-1.5 rounded-full ${dotColor} animate-pulse"></span><span>${badgeText}</span></span>`;
      }

      // Tier / Subscription Badge
      const tierDisplay = (acc.licenses && acc.licenses[0] && acc.licenses[0].tierDisplayName) || acc.tier_badge || acc.tier_name || '';
      let tid = acc.tier_id || (acc.tier_info ? acc.tier_info.id : (isApiKey ? 'api-key' : (isWeb ? 'gemini-web' : 'free-tier')));
      if (tid === 'free-tier' && !isApiKey && !isWeb) {
        if (tierDisplay.toLowerCase().includes('ultra')) tid = 'g1-ultra-tier';
        else if (tierDisplay.toLowerCase().includes('pro')) tid = 'g1-pro-tier';
        else if (tierDisplay.toLowerCase().includes('enterprise')) tid = 'standard-tier';
      }

      let authBadgeHtml = '';
      let tierBadgeHtml = '';
      if (tid === 'g1-ultra-tier') {
        authBadgeHtml = '<span class="text-[9px] sm:text-[10px] px-2 py-0.5 rounded-full bg-indigo-500/15 text-indigo-300 font-semibold border border-indigo-500/30 flex items-center gap-1 shrink-0 shadow-sm" title="Google OAuth 2.0 Account"><i class="fa-solid fa-shield-halved text-indigo-400 text-[9px]"></i><span>OAuth</span></span>';
        tierBadgeHtml = '<span class="text-[9px] sm:text-[10px] px-2 py-0.5 rounded-full bg-fuchsia-500/20 text-fuchsia-300 font-semibold border border-fuchsia-500/30 flex items-center gap-1 shrink-0 shadow-sm" title="Google AI Ultra Plan"><i class="fa-solid fa-gem text-fuchsia-400 text-[9px]"></i><span>AI Ultra</span></span>';
      } else if (tid === 'g1-pro-tier') {
        authBadgeHtml = '<span class="text-[9px] sm:text-[10px] px-2 py-0.5 rounded-full bg-indigo-500/15 text-indigo-300 font-semibold border border-indigo-500/30 flex items-center gap-1 shrink-0 shadow-sm" title="Google OAuth 2.0 Account"><i class="fa-solid fa-shield-halved text-indigo-400 text-[9px]"></i><span>OAuth</span></span>';
        tierBadgeHtml = '<span class="text-[9px] sm:text-[10px] px-2 py-0.5 rounded-full bg-cyan-500/20 text-cyan-300 font-semibold border border-cyan-500/30 flex items-center gap-1 shrink-0 shadow-sm" title="Google AI Pro Plan"><i class="fa-solid fa-crown text-cyan-400 text-[9px]"></i><span>AI Pro</span></span>';
      } else if (tid === 'standard-tier') {
        authBadgeHtml = '<span class="text-[9px] sm:text-[10px] px-2 py-0.5 rounded-full bg-indigo-500/15 text-indigo-300 font-semibold border border-indigo-500/30 flex items-center gap-1 shrink-0 shadow-sm" title="Google OAuth 2.0 Account"><i class="fa-solid fa-shield-halved text-indigo-400 text-[9px]"></i><span>OAuth</span></span>';
        tierBadgeHtml = '<span class="text-[9px] sm:text-[10px] px-2 py-0.5 rounded-full bg-blue-500/20 text-blue-300 font-semibold border border-blue-500/30 flex items-center gap-1 shrink-0 shadow-sm" title="GCP Enterprise Assistant"><i class="fa-solid fa-building text-blue-400 text-[9px]"></i><span>Enterprise</span></span>';
      } else if (isApiKey) {
        tierBadgeHtml = '<span class="text-[9px] sm:text-[10px] px-2 py-0.5 rounded-full bg-amber-500/15 text-amber-300 font-semibold border border-amber-500/30 flex items-center gap-1 shrink-0 shadow-sm" title="Google AI Studio PayG API Key"><i class="fa-solid fa-key text-amber-400 text-[9px]"></i><span>AI Studio</span></span>';
      } else if (isWeb) {
        if (acc.is_guest || (acc.account_id && acc.account_id.startsWith('gw_guest'))) {
          tierBadgeHtml = '<span class="text-[9px] sm:text-[10px] px-2 py-0.5 rounded-full bg-blue-500/20 text-blue-300 font-semibold border border-blue-500/30 flex items-center gap-1 shrink-0 shadow-sm" title="Gemini Web Zero-Auth Guest (Flash-Lite)"><i class="fa-solid fa-bolt text-blue-400 text-[9px]"></i><span>Zero-Auth</span></span>';
        } else {
          tierBadgeHtml = '<span class="text-[9px] sm:text-[10px] px-2 py-0.5 rounded-full bg-teal-500/15 text-teal-300 font-semibold border border-teal-500/30 flex items-center gap-1 shrink-0 shadow-sm" title="Gemini Web Browser Session"><i class="fa-solid fa-globe text-teal-400 text-[9px]"></i><span>Web</span></span>';
        }
      } else {
        tierBadgeHtml = '<span class="text-[9px] sm:text-[10px] px-2 py-0.5 rounded-full bg-indigo-500/15 text-indigo-300 font-semibold border border-indigo-500/30 flex items-center gap-1 shrink-0 shadow-sm" title="Google OAuth 2.0 Account"><i class="fa-solid fa-shield-halved text-indigo-400 text-[9px]"></i><span>OAuth</span></span>';
      }

      const upgradeSub = acc.upgrade_subscription || (acc.licenses && acc.licenses[0] && acc.licenses[0].upgradeSubscription) || null;
      let upgradeLinkHtml = '';
      if (upgradeSub && upgradeSub.url) {
        upgradeLinkHtml = `<a href="${esc(upgradeSub.url)}" target="_blank" rel="noopener noreferrer" class="text-[9px] sm:text-[10px] px-2 py-0.5 rounded-full bg-purple-500/15 hover:bg-purple-500/25 text-purple-300 hover:text-purple-200 font-semibold border border-purple-500/30 flex items-center gap-1 shrink-0 shadow-sm transition" title="${esc(upgradeSub.text || 'Upgrade plan')}"><i class="fa-solid fa-arrow-up-right-from-square text-[8px]"></i><span>Upgrade</span></a>`;
      }

      const gcpTosBadgeHtml = (Boolean(acc.is_gcp_tos) && !isApiKey && !isWeb)
        ? '<span class="text-[9px] sm:text-[10px] px-2 py-0.5 rounded-full bg-blue-500/15 text-blue-300 font-semibold border border-blue-500/30 flex items-center gap-1 shrink-0 shadow-sm" title="Unified OAuth client 884354919052 (Antigravity v2.42+)"><i class="fa-solid fa-shield-halved text-blue-400 text-[9px]"></i><span>Unified</span></span>'
        : '';
      const aiCreditsTotal = (acc.ai_credits && Number(acc.ai_credits.total) > 0) ? Number(acc.ai_credits.total) : 0;
      const aiCreditsBadgeHtml = (aiCreditsTotal > 0 && !isApiKey && !isWeb)
        ? `<span class="text-[9px] sm:text-[10px] px-2 py-0.5 rounded-full bg-emerald-500/15 text-emerald-300 font-semibold border border-emerald-500/30 flex items-center gap-1 shrink-0 shadow-sm" title="Available Google One / CloudCode AI Credits"><i class="fa-solid fa-coins text-emerald-400 text-[9px]"></i><span>${aiCreditsTotal} cr</span></span>`
        : '';

      const cardBorderClass = !isEnabled
        ? 'border-white/[0.04] opacity-60'
        : (isBothActive
          ? 'border-emerald-500/50 ring-1 ring-emerald-500/30 shadow-[0_8px_30px_rgba(16,185,129,0.15)]'
          : (isCliActive
              ? 'border-emerald-500/40 ring-1 ring-emerald-500/25 shadow-[0_8px_30px_rgba(16,185,129,0.12)]'
              : (isStandaloneActive
                  ? 'border-cyan-500/40 ring-1 ring-cyan-500/25 shadow-[0_8px_30px_rgba(6,182,212,0.12)]'
                  : 'border-white/[0.08] hover:border-indigo-500/35')));

      return `
        <div class="p-4 sm:p-5 rounded-2xl glass-card space-y-3.5 relative overflow-hidden min-w-0 ${cardBorderClass}">
          <div class="absolute inset-x-0 top-0 h-[1px] bg-gradient-to-r from-transparent via-white/[0.12] to-transparent pointer-events-none"></div>
          <div class="flex items-start justify-between gap-2">
            <div class="flex items-center space-x-2 sm:space-x-2.5 min-w-0 flex-1">
              <input type="checkbox" aria-label="Select account ${safeAccIdHtml}" class="account-batch-checkbox w-3.5 h-3.5 rounded bg-slate-900 border-white/[0.15] text-indigo-500 focus:ring-0 cursor-pointer shrink-0" value="${safeAccIdHtml}" ${isBatchChecked} onchange="if(typeof handleBatchCheckboxChange==='function') handleBatchCheckboxChange(this); else if(typeof updateBatchButtons==='function') updateBatchButtons();">
              ${renderAvatar(acc, 'w-8 h-8 sm:w-9 sm:h-9', 'text-xs sm:text-sm')}
              <div class="min-w-0 flex-1">
                <div class="font-bold text-white text-xs sm:text-sm flex items-center flex-wrap gap-1.5">
                  <span class="truncate max-w-[120px] sm:max-w-[170px]" title="${safeNameHtml}">${safeNameHtml}</span>
                  <button onclick="openRenameModal('${safeAccIdJs}', '${escJs(acc.name || acc.email)}')" class="text-slate-400 hover:text-indigo-400 p-0.5 transition shrink-0" title="Rename account / key">
                    <i class="fa-solid fa-pen-to-square text-[10px] sm:text-[11px]"></i>
                  </button>
                  ${acc.is_primary 
                    ? '<span class="text-[9px] sm:text-[10px] px-2 py-0.5 rounded-full bg-amber-500/15 text-amber-300 font-semibold border border-amber-500/30 flex items-center space-x-1 shrink-0 shadow-sm"><i class="fa-solid fa-star text-amber-400 text-[8px]"></i><span>Primary</span></span>' 
                    : `<button onclick="setPrimaryAccount('${safeAccIdJs}')" class="text-[9px] sm:text-[10px] px-2 py-0.5 rounded-full glass-pill text-slate-300 hover:text-white transition flex items-center space-x-1 shrink-0" title="Set as primary active account"><i class="fa-regular fa-star text-[8px]"></i><span>Set Primary</span></button>`}
                  ${authBadgeHtml}
                  ${tierBadgeHtml}
                  ${upgradeLinkHtml}
                  ${gcpTosBadgeHtml}
                  ${aiCreditsBadgeHtml}
                  ${agyActiveCardBadge}
                  ${(!isApiKey && !isWeb && geminiIsExhausted && (!claudeAvailable || claudeIsExhausted)) ? '<span class="text-[9px] sm:text-[10px] px-2 py-0.5 rounded-full bg-red-500/20 text-red-400 font-semibold border border-red-500/30 shrink-0">Exhausted</span>' : ''}
                  ${!isEnabled ? '<span class="text-[9px] sm:text-[10px] px-2 py-0.5 rounded-full glass-pill text-slate-400 font-medium font-mono shrink-0">Paused</span>' : ''}
                </div>
                ${isApiKey ? '' : `<div class="text-[11px] sm:text-xs text-slate-400 font-mono truncate flex items-center space-x-1.5 mt-0.5 cursor-pointer hover:text-slate-200" onclick="copySnippetText('${escJs(acc.email)}', 'Email copied!')" title="Click to copy email">
                  <i class="fa-regular fa-envelope text-slate-500 text-[10px] sm:text-[11px] shrink-0"></i>
                  <span class="truncate select-all">${safeEmailHtml}</span>
                </div>`}
              </div>
            </div>
            <div class="flex items-center space-x-1 sm:space-x-1.5 shrink-0 pt-0.5">
              <button onclick="toggleAccount('${safeAccIdJs}', ${!isEnabled})" class="relative inline-flex h-5 w-9 shrink-0 cursor-pointer rounded-full border-2 border-transparent transition-colors duration-200 ease-in-out focus:outline-none ${isEnabled ? 'bg-indigo-600 shadow-[0_0_10px_rgba(99,102,241,0.4)]' : 'bg-slate-700/80'}" title="${isEnabled ? 'Pause account' : 'Enable account'}">
                <span class="pointer-events-none inline-block h-4 w-4 transform rounded-full bg-white shadow ring-0 transition duration-200 ease-in-out ${isEnabled ? 'translate-x-4' : 'translate-x-0'}"></span>
              </button>
              <button onclick="deleteAccount('${safeAccIdJs}')" class="text-slate-400 hover:text-rose-400 text-xs p-1 sm:p-1.5 rounded-lg hover:bg-rose-500/10 transition" title="Remove account"><i class="fa-solid fa-trash-can text-[11px] sm:text-xs"></i></button>
            </div>
          </div>

          ${quotaSectionHtml}

          ${!isWeb && !isApiKey ? `
            <div class="flex flex-wrap gap-1.5 pt-1">
              <button onclick="openQuotaModal('${safeAccIdJs}')" class="flex-1 min-w-fit whitespace-nowrap py-1.5 px-2.5 rounded-xl bg-purple-500/10 hover:bg-purple-500/20 text-purple-300 font-medium text-[11px] transition border border-purple-500/25 flex items-center justify-center gap-1.5 shadow-sm" title="View official agy Models & Quota format">
                <i class="fa-solid fa-chart-pie text-[10px] shrink-0"></i><span>Quota</span>
              </button>
              <button onclick="openPlaygroundForAccount('${safeAccIdJs}')" class="flex-1 min-w-fit whitespace-nowrap py-1.5 px-2.5 rounded-xl bg-indigo-500/10 hover:bg-indigo-500/20 text-indigo-300 font-medium text-[11px] transition border border-indigo-500/25 flex items-center justify-center gap-1.5 shadow-sm" title="Test in Playground">
                <i class="fa-solid fa-terminal text-[10px] shrink-0"></i><span>Playground</span>
              </button>
              <button onclick="testAccount('${safeAccIdJs}')" class="flex-1 min-w-fit whitespace-nowrap py-1.5 px-2.5 rounded-xl bg-teal-500/10 hover:bg-teal-500/20 text-teal-300 font-medium text-[11px] transition border border-teal-500/25 flex items-center justify-center gap-1.5 shadow-sm" title="Test connection">
                <i class="fa-solid fa-vial-circle-check text-[10px] shrink-0"></i><span>Test</span>
              </button>
              <button onclick="openActivateSessionModal('${safeAccIdJs}')" class="flex-1 min-w-fit whitespace-nowrap py-1.5 px-2.5 rounded-xl ${isCliActive ? 'bg-emerald-500/20 text-emerald-300 border-emerald-500/40 shadow-[0_0_12px_rgba(16,185,129,0.2)]' : (isHubActive ? 'bg-cyan-500/20 text-cyan-300 border-cyan-500/40 shadow-[0_0_12px_rgba(6,182,212,0.2)]' : (isIdeActive ? 'bg-purple-500/20 text-purple-300 border-purple-500/40 shadow-[0_0_12px_rgba(168,85,247,0.2)]' : 'bg-white/[0.03] hover:bg-emerald-500/20 text-slate-300 hover:text-emerald-300 border-white/[0.08] hover:border-emerald-500/30'))} font-medium text-[11px] transition border flex items-center justify-center gap-1.5 shadow-sm" title="Activate this account in Antigravity (CLI / Hub / IDE)">
                <i class="fa-solid shrink-0 ${isCliActive ? 'fa-terminal text-emerald-400' : (isHubActive ? 'fa-globe text-cyan-400' : (isIdeActive ? 'fa-code text-purple-400' : 'fa-user-check text-[10px]'))}"></i><span>${agyActiveBadges.length > 0 ? ('In ' + agyActiveBadges.join('+')) : 'Activate'}</span>
              </button>
            </div>
          ` : ''}

          <div class="flex items-center justify-between text-[11px] text-slate-400 pt-2 border-t border-white/[0.05]">
            <div class="flex items-center space-x-1.5">
              <span class="truncate max-w-[150px] sm:max-w-[200px]">Model: <code class="text-indigo-400 font-mono text-[10px]">${esc(acc.last_used_model || 'standby')}</code></span>
            </div>
            <div class="flex items-center space-x-1.5 shrink-0">
              <span>Reqs: <b class="text-slate-200 font-mono">${acc.total_requests || 0}</b></span>
              ${(acc.total_requests > 0 || (acc.last_used_model && acc.last_used_model !== 'standby')) ? `
                <button onclick="resetAccountStats('${safeAccIdJs}')" class="text-slate-400 hover:text-slate-200 p-0.5 rounded transition" title="Reset session stats to 0 / standby">
                  <i class="fa-solid fa-rotate-left text-[9px]"></i>
                </button>
              ` : ''}
            </div>
          </div>
        </div>
      `;
    }

    function renderAccountTableRow(acc) {
      const isEnabled = acc.enabled !== false;
      const isApiKey = acc.auth_method === 'api_key';
      const isWeb = acc.auth_method === 'gemini_web';
      const qDetails = acc.quota_details || {};
      const geminiQ = qDetails.gemini || { percent: 100, fraction: 1.0 };
      const claudeQ = qDetails['3p'] || qDetails.claude || { percent: 100, fraction: 1.0 };
      const claudeAvailable = claudeQ.available !== false && claudeQ.window !== 'n/a';
      const geminiPct = Math.round(geminiQ.percent ?? (geminiQ.fraction * 100));
      const claudePct = claudeAvailable ? Math.round(claudeQ.percent ?? (claudeQ.fraction * 100)) : 0;

      const geminiWindow = geminiQ.window || '5h';
      const claudeWindow = claudeQ.window || 'weekly';

      const geminiWk = geminiQ['weekly'];
      const gemini5h = geminiQ['5h'];
      const hasGemini5h = !gemini5h || gemini5h.available !== false;
      const claude5h = claudeQ['5h'];
      const claudeWk = claudeQ['weekly'];

      const gemini5hPct = gemini5h ? Math.round(gemini5h.percent ?? (gemini5h.fraction * 100)) : (geminiWindow === '5h' ? geminiPct : 100);
      const geminiWkPct = geminiWk ? Math.round(geminiWk.percent ?? (geminiWk.fraction * 100)) : (geminiWindow === 'weekly' ? geminiPct : 100);
      const claude5hPct = claude5h ? Math.round(claude5h.percent ?? (claude5h.fraction * 100)) : (claudeWindow === '5h' ? claudePct : 100);
      const claudeWkPct = claudeWk ? Math.round(claudeWk.percent ?? (claudeWk.fraction * 100)) : (claudeWindow === 'weekly' ? claudePct : 100);

      const geminiResetBadge = formatResetBadge(geminiQ.reset_time, geminiPct, geminiWindow === 'weekly' ? 'Wk' : '5h');
      const claudeResetBadge = formatResetBadge(claudeQ.reset_time, claudePct, claudeWindow === '5h' ? '5h' : 'Wk');

      const geminiIsExhausted = hasGemini5h ? (geminiWkPct <= 0 || gemini5hPct <= 0) : (geminiWkPct <= 0);
      const geminiCooldown = (acc.rate_limited_models && acc.rate_limited_models.gemini) ? acc.rate_limited_models.gemini : (geminiQ.cooldown_seconds || 0);
      const claudeIsExhausted = claudeAvailable ? (claudeWkPct <= 0 || claude5hPct <= 0) : false;
      const claudeCooldown = claudeAvailable ? ((acc.rate_limited_models && (acc.rate_limited_models['3p'] || acc.rate_limited_models.claude)) ? (acc.rate_limited_models['3p'] || acc.rate_limited_models.claude) : (claudeQ.cooldown_seconds || 0)) : 0;
      const maxAccountCooldown = Math.max(
        acc.rate_limited_models && Object.keys(acc.rate_limited_models).length > 0 ? Math.max(0, ...Object.values(acc.rate_limited_models)) : 0,
        geminiCooldown,
        claudeCooldown
      );
      const formatCooldown = (s) => {
        if (!s || s <= 0) return '0s';
        if (s <= 60) return s + 's';
        if (s < 3600) return Math.round(s / 60) + 'm';
        if (s < 86400) return (s / 3600).toFixed(1) + 'h';
        return (s / 86400).toFixed(1) + 'd';
      };

      const isCliActive = !isWeb && !isApiKey && (acc.account_id === cliActiveAccountId);
      const isHubActive = !isWeb && !isApiKey && (acc.account_id === (typeof standaloneActiveAccountId !== 'undefined' ? standaloneActiveAccountId : null));
      const isIdeActive = !isWeb && !isApiKey && (acc.account_id === (typeof ideActiveAccountId !== 'undefined' ? ideActiveAccountId : null));
      const isStandaloneActive = isHubActive;
      const isBothActive = isCliActive && isHubActive;

      let agyActiveBadges = [];
      if (isCliActive) agyActiveBadges.push('CLI');
      if (isHubActive) agyActiveBadges.push('Hub');
      if (isIdeActive) agyActiveBadges.push('IDE');

      let agyActiveTableBadge = '';
      if (agyActiveBadges.length > 0) {
        const badgeText = agyActiveBadges.join(' + ');
        const badgeColor = isCliActive
          ? 'bg-emerald-500/20 text-emerald-300 border-emerald-500/30'
          : (isHubActive ? 'bg-cyan-500/20 text-cyan-300 border-cyan-500/30' : 'bg-purple-500/20 text-purple-300 border-purple-500/30');
        const dotColor = isCliActive ? 'bg-emerald-400' : (isHubActive ? 'bg-cyan-400' : 'bg-purple-400');
        agyActiveTableBadge = `<span class="text-[9px] px-2 py-0.5 rounded-full ${badgeColor} font-semibold border inline-flex items-center space-x-1" title="Active session in ${agyActiveBadges.join(' and ')}"><span class="w-1.5 h-1.5 rounded-full ${dotColor} animate-pulse mr-1"></span>${badgeText}</span>`;
      }

      // Subscription Plan Badge (Google AI Pro, Ultra, Enterprise, Free Starter)
      const rowTid = acc.tier_id || (acc.tier_info ? acc.tier_info.id : (isApiKey ? 'api-key' : (isWeb ? 'gemini-web' : 'free-tier')));
      const rowTierDisplay = (acc.licenses && acc.licenses[0] && acc.licenses[0].tierDisplayName) || acc.tier_badge || acc.tier_name || '';
      const rowIsUltra = rowTid === 'g1-ultra-tier' || rowTierDisplay.toLowerCase().includes('ultra');
      const rowIsPro = rowTid === 'g1-pro-tier' || rowTierDisplay.toLowerCase().includes('pro');
      const rowIsEnterprise = rowTid === 'standard-tier' || rowTierDisplay.toLowerCase().includes('enterprise');

      let tierBadgeHtml = '';
      if (rowIsUltra) {
        tierBadgeHtml = '<span class="text-[9px] px-2 py-0.5 rounded-full bg-fuchsia-500/20 text-fuchsia-300 font-semibold border border-fuchsia-500/30 inline-flex items-center gap-1 shadow-sm" title="Google AI Ultra Plan"><i class="fa-solid fa-gem text-fuchsia-400 text-[8px]"></i><span>AI Ultra</span></span>';
      } else if (rowIsPro) {
        tierBadgeHtml = '<span class="text-[9px] px-2 py-0.5 rounded-full bg-cyan-500/20 text-cyan-300 font-semibold border border-cyan-500/30 inline-flex items-center gap-1 shadow-sm" title="Google AI Pro Plan"><i class="fa-solid fa-crown text-cyan-400 text-[8px]"></i><span>AI Pro</span></span>';
      } else if (rowIsEnterprise) {
        tierBadgeHtml = '<span class="text-[9px] px-2 py-0.5 rounded-full bg-blue-500/20 text-blue-300 font-semibold border border-blue-500/30 inline-flex items-center gap-1 shadow-sm" title="GCP Enterprise Assistant"><i class="fa-solid fa-building text-blue-400 text-[8px]"></i><span>Enterprise</span></span>';
      } else if (isApiKey) {
        tierBadgeHtml = '<span class="text-[9px] px-2 py-0.5 rounded-full bg-amber-500/15 text-amber-300 font-semibold border border-amber-500/30 inline-flex items-center gap-1 shadow-sm" title="Google AI Studio PayG API Key"><i class="fa-solid fa-key text-amber-400 text-[8px]"></i><span>AI Studio</span></span>';
      } else if (isWeb) {
        tierBadgeHtml = '<span class="text-[9px] px-2 py-0.5 rounded-full bg-teal-500/15 text-teal-300 font-semibold border border-teal-500/30 inline-flex items-center gap-1 shadow-sm" title="Gemini Web Browser Session"><i class="fa-solid fa-globe text-teal-400 text-[8px]"></i><span>Web</span></span>';
      } else {
        tierBadgeHtml = '';
      }

      const gcpTosBadgeHtml = (Boolean(acc.is_gcp_tos) && !isApiKey && !isWeb)
        ? '<span class="text-[9px] px-2 py-0.5 rounded-full bg-blue-500/15 text-blue-300 font-semibold border border-blue-500/30 inline-flex items-center gap-1 shadow-sm" title="Unified OAuth client 884354919052 (Antigravity v2.42+)"><i class="fa-solid fa-shield-halved text-blue-400 text-[8px]"></i><span>Unified</span></span>'
        : '';
      const aiCreditsTotal = (acc.ai_credits && Number(acc.ai_credits.total) > 0) ? Number(acc.ai_credits.total) : 0;
      const aiCreditsBadgeHtml = (aiCreditsTotal > 0 && !isApiKey && !isWeb)
        ? `<span class="text-[9px] px-2 py-0.5 rounded-full bg-emerald-500/15 text-emerald-300 font-semibold border border-emerald-500/30 inline-flex items-center gap-1 shadow-sm" title="Available Google One / CloudCode AI Credits"><i class="fa-solid fa-coins text-emerald-400 text-[8px]"></i><span>${aiCreditsTotal} cr</span></span>`
        : '';

      const safeRowAccIdHtml = escapeHtml(acc.account_id);
      const safeRowAccIdJs = escapeHtml(String(acc.account_id ?? '').replace(/\\/g, '\\\\').replace(/'/g, "\\'"));
      const safeRowNameHtml = escapeHtml(formatDisplayName(acc));
      const safeRowNameJs = escapeHtml(String(acc.name || acc.email || '').replace(/\\/g, '\\\\').replace(/'/g, "\\'"));
      const safeRowEmailHtml = escapeHtml(formatDisplayEmail(acc.email));
      const isRowChecked = selectedBatchAccountIds.has(acc.account_id) ? 'checked' : '';

      return `
        <tr class="hover:bg-white/[0.03] transition border-b border-white/[0.05] ${!isEnabled ? 'opacity-50' : ''} ${isCliActive ? 'bg-emerald-500/[0.04]' : (isHubActive ? 'bg-cyan-500/[0.04]' : (isIdeActive ? 'bg-purple-500/[0.04]' : ''))}">
          <td class="w-8 px-3 py-3.5 text-center">
            <input type="checkbox" aria-label="Select account ${safeRowAccIdHtml}" class="account-batch-checkbox w-3.5 h-3.5 rounded bg-slate-900 border-white/[0.15] text-indigo-500 focus:ring-0 cursor-pointer" value="${safeRowAccIdHtml}" ${isRowChecked} onchange="handleBatchCheckboxChange(this)">
          </td>
          <td class="px-4 py-3.5">
            <div class="flex items-center space-x-2.5">
              ${renderAvatar(acc, 'w-7 h-7', 'text-xs')}
              <div class="min-w-0">
                <div class="font-bold text-white flex items-center space-x-1.5">
                  <span class="truncate max-w-[180px]" title="${safeRowNameHtml}">${safeRowNameHtml}</span>
                  <button onclick="openRenameModal('${safeRowAccIdJs}', '${safeRowNameJs}')" class="text-slate-400 hover:text-indigo-400 transition" title="Rename"><i class="fa-solid fa-pen-to-square text-[10px]"></i></button>
                  ${acc.is_primary
                    ? '<span class="text-[9px] px-2 py-0.5 rounded-full bg-amber-500/15 text-amber-300 font-semibold border border-amber-500/30"><i class="fa-solid fa-star text-amber-400 mr-1 text-[8px]"></i>Primary</span>'
                    : `<button onclick="setPrimaryAccount('${safeRowAccIdJs}')" class="text-[9px] px-2 py-0.5 rounded-full glass-pill text-slate-400 hover:text-white transition" title="Set as primary"><i class="fa-regular fa-star mr-1 text-[8px]"></i>Set Primary</button>`}
                  ${agyActiveTableBadge}
                </div>
                ${isApiKey ? '' : `<div class="text-[11px] text-slate-400 font-mono truncate max-w-[220px] flex items-center space-x-1 mt-0.5" title="${safeRowEmailHtml}">
                  <i class="fa-regular fa-envelope text-slate-500 text-[10px] shrink-0"></i>
                  <span class="truncate select-all">${safeRowEmailHtml}</span>
                </div>`}
              </div>
            </div>
          </td>

          <td class="px-3 py-3.5">
            <div class="flex items-center flex-wrap gap-1">
              ${isWeb
                ? '<span class="inline-flex items-center text-[10px] px-2 py-0.5 rounded-full bg-teal-500/10 text-teal-300 border border-teal-500/20"><i class="fa-solid fa-globe mr-1"></i> Web</span>'
                : (isApiKey
                  ? '<span class="inline-flex items-center text-[10px] px-2 py-0.5 rounded-full bg-amber-500/10 text-amber-300 border border-amber-500/20"><i class="fa-solid fa-key mr-1"></i> API Key</span>'
                  : '<span class="inline-flex items-center text-[10px] px-2 py-0.5 rounded-full bg-indigo-500/10 text-indigo-300 border border-indigo-500/20"><i class="fa-brands fa-google mr-1"></i> OAuth</span>')}
              ${tierBadgeHtml}
              ${gcpTosBadgeHtml}
              ${aiCreditsBadgeHtml}
              ${maxAccountCooldown > 0 ? `<span class="inline-flex items-center text-[10px] px-2 py-0.5 rounded-full bg-amber-500/20 text-amber-300 border border-amber-500/30 font-mono"><i class="fa-solid fa-clock-rotate-left mr-1 text-[8px]"></i>Cooldown (${formatCooldown(maxAccountCooldown)})</span>` : ((!isApiKey && !isWeb && geminiIsExhausted && (!claudeAvailable || claudeIsExhausted)) ? '<span class="inline-flex items-center text-[10px] px-2 py-0.5 rounded-full bg-red-500/20 text-red-400 border border-red-500/30 font-mono">Exhausted</span>' : '')}
              ${!isEnabled ? '<span class="inline-flex items-center text-[10px] px-2 py-0.5 rounded-full glass-pill text-slate-400 font-mono">Paused</span>' : ''}
            </div>
          </td>

          <td class="px-3 py-3.5">
            <code class="text-[11px] font-mono ${acc.last_used_model ? 'text-indigo-400 font-semibold' : 'text-slate-500'}">${escapeHtml(acc.last_used_model || '—')}</code>
          </td>

          <td class="px-4 py-3.5 min-w-[150px]" title="${escapeHtml(geminiQ.description || 'Gemini Models: Weekly + 5-Hour Limits')}">
            ${isWeb ? `
              <div class="flex items-center space-x-1.5">
                ${!isEnabled 
                  ? '<span class="px-2 py-0.5 rounded-full text-[10px] glass-pill text-slate-400 font-semibold font-mono">Paused</span>'
                  : (acc.has_cookies ? '<span class="w-1.5 h-1.5 rounded-full bg-emerald-400 animate-pulse"></span><span class="text-emerald-400 font-semibold text-[11px]">Ready (' + (acc.cookies_count||0) + ' cookies)</span>' : '<span class="w-1.5 h-1.5 rounded-full bg-amber-400"></span><span class="text-amber-400 font-semibold text-[11px]">No Cookies</span>')}
              </div>
            ` : (isApiKey ? (!isEnabled ? '<span class="px-2 py-0.5 rounded-full text-[10px] glass-pill text-slate-400 font-semibold font-mono">Paused</span>' : '<span class="text-emerald-400 font-semibold text-[11px]">PayG Active</span>') : `
              <div class="space-y-1 cursor-pointer hover:opacity-90" onclick="openQuotaModal('${safeRowAccIdJs}')" title="Click to view official agy Models & Quota">
                <div>
                  <div class="flex justify-between items-center text-[10px]">
                    <span class="text-slate-400">Wk: <span class="font-bold font-mono ${geminiWkPct <= 0 ? 'text-red-400' : 'text-slate-200'}">${geminiWkPct}%</span></span>
                    <span class="text-[9px] ${geminiIsExhausted ? 'text-red-400 font-semibold' : (geminiCooldown > 0 ? 'text-amber-400 font-semibold' : 'text-slate-400')}">${geminiIsExhausted ? escapeHtml(geminiResetBadge) : (geminiCooldown > 0 ? 'Cooldown (' + formatCooldown(geminiCooldown) + ')' : escapeHtml(geminiResetBadge))}</span>
                  </div>
                  <div class="w-full h-1.5 bg-slate-950/80 rounded-full overflow-hidden mt-0.5 border border-white/[0.05]">
                    <div class="h-full rounded-full ${geminiWkPct <= 0 ? 'bg-red-500' : (geminiWkPct > 30 ? 'bg-gradient-to-r from-blue-500 to-indigo-500' : 'bg-gradient-to-r from-amber-500 to-yellow-400')}" style="width: ${Math.max(0, Math.min(100, geminiWkPct))}%"></div>
                  </div>
                </div>
                ${hasGemini5h ? `
                <div>
                  <div class="flex justify-between items-center text-[10px]">
                    <span class="text-slate-400">5h: <span class="font-bold font-mono ${gemini5hPct <= 0 ? 'text-red-400' : 'text-slate-300'}">${gemini5hPct}%</span></span>
                  </div>
                  <div class="w-full h-1.5 bg-slate-800 rounded-full overflow-hidden mt-0.5">
                    <div class="h-full ${gemini5hPct <= 0 ? 'bg-red-500' : (gemini5hPct > 30 ? 'bg-cyan-500' : 'bg-amber-500')}" style="width: ${Math.max(0, Math.min(100, gemini5hPct))}%"></div>
                  </div>
                </div>
                ` : ''}
              </div>
            `)}
          </td>

          <td class="px-4 py-3 min-w-[150px]" title="${escapeHtml(claudeQ.description || 'Claude & GPT Models: Weekly + 5-Hour Limits')}">
            ${(isApiKey || isWeb) ? '<span class="text-slate-500 text-[11px]">—</span>' : (!claudeAvailable ? '<span class="text-slate-500 text-[11px] font-mono">N/A (Free Tier)</span>' : `
              <div class="space-y-1 cursor-pointer hover:opacity-90" onclick="openQuotaModal('${safeRowAccIdJs}')" title="Click to view official agy Models & Quota">
                <div>
                  <div class="flex justify-between items-center text-[10px]">
                    <span class="text-slate-400">Wk: <span class="font-bold font-mono ${claudeWkPct <= 0 ? 'text-red-400' : 'text-slate-300'}">${claudeWkPct}%</span></span>
                    <span class="text-[9px] ${claudeIsExhausted ? 'text-red-400 font-semibold' : (claudeCooldown > 0 ? 'text-amber-400 font-semibold' : 'text-slate-500')}">${claudeIsExhausted ? escapeHtml(claudeResetBadge) : (claudeCooldown > 0 ? 'Cooldown (' + formatCooldown(claudeCooldown) + ')' : escapeHtml(claudeResetBadge))}</span>
                  </div>
                  <div class="w-full h-1.5 bg-slate-800 rounded-full overflow-hidden mt-0.5">
                    <div class="h-full ${claudeWkPct <= 0 ? 'bg-red-500' : (claudeWkPct > 30 ? 'bg-purple-500' : 'bg-amber-500')}" style="width: ${Math.max(0, Math.min(100, claudeWkPct))}%"></div>
                  </div>
                </div>
                <div>
                  <div class="flex justify-between items-center text-[10px]">
                    <span class="text-slate-400">5h: <span class="font-bold font-mono ${claude5hPct <= 0 ? 'text-red-400' : 'text-slate-300'}">${claude5hPct}%</span></span>
                  </div>
                  <div class="w-full h-1.5 bg-slate-800 rounded-full overflow-hidden mt-0.5">
                    <div class="h-full ${claude5hPct <= 0 ? 'bg-red-500' : (claude5hPct > 30 ? 'bg-fuchsia-500' : 'bg-amber-500')}" style="width: ${Math.max(0, Math.min(100, claude5hPct))}%"></div>
                  </div>
                </div>
              </div>
            `)}
          </td>

          <td class="px-3 py-3 text-center">
            <div class="inline-flex items-center space-x-1 font-mono font-bold text-slate-300">
              <span>${acc.total_requests || 0}</span>
              ${(acc.total_requests > 0 || (acc.last_used_model && acc.last_used_model !== 'standby')) ? `
                <button onclick="resetAccountStats('${safeRowAccIdJs}')" class="text-slate-500 hover:text-slate-300 p-0.5 rounded transition" title="Reset session stats to 0 / standby">
                  <i class="fa-solid fa-rotate-left text-[8px]"></i>
                </button>
              ` : ''}
            </div>
          </td>

          <td class="px-4 py-3 text-right">
            <div class="flex items-center justify-end space-x-1.5">
              ${!isWeb && !isApiKey ? `<button onclick="openQuotaModal('${safeRowAccIdJs}')" class="text-slate-400 hover:text-purple-400 p-1 transition" title="View official agy Models & Quota"><i class="fa-solid fa-chart-pie text-xs"></i></button>` : ''}
              <button onclick="openPlaygroundForAccount('${safeRowAccIdJs}')" class="text-slate-400 hover:text-indigo-400 p-1 transition" title="Test in Live Playground"><i class="fa-solid fa-terminal text-xs"></i></button>
              <button onclick="testAccount('${safeRowAccIdJs}')" class="text-slate-400 hover:text-teal-400 p-1 transition" title="Test connection"><i class="fa-solid fa-vial-circle-check text-xs"></i></button>
              ${!isWeb && !isApiKey ? `<button onclick="openActivateSessionModal('${safeRowAccIdJs}')" class="${isCliActive ? 'text-emerald-400 hover:text-emerald-300' : (isHubActive ? 'text-cyan-400 hover:text-cyan-300' : (isIdeActive ? 'text-purple-400 hover:text-purple-300' : 'text-slate-400 hover:text-emerald-400'))} p-1 transition" title="${agyActiveBadges.length > 0 ? `Active in ${escapeHtml(agyActiveBadges.join(' + '))} (click to switch)` : 'Configure or switch AGY session'}"><i class="fa-solid ${isCliActive ? 'fa-terminal' : (isHubActive ? 'fa-globe' : (isIdeActive ? 'fa-code' : 'fa-user-check'))} text-xs"></i></button>` : ''}
              ${isWeb ? `<button onclick="refreshWebCookies('${safeRowAccIdJs}')" class="text-slate-400 hover:text-teal-400 p-1 transition" title="Sync cookies from CDP port ${escapeHtml(acc.cdp_port || 9222)}"><i class="fa-solid fa-rotate text-xs"></i></button>` : ''}
              <button onclick="toggleAccount('${safeRowAccIdJs}', ${!isEnabled})" class="relative inline-flex h-4 w-7 flex-shrink-0 cursor-pointer rounded-full border border-transparent transition-colors duration-200 ease-in-out focus:outline-none ${isEnabled ? 'bg-indigo-600' : 'bg-slate-700'}" title="${isEnabled ? 'Pause' : 'Enable'}">
                <span class="pointer-events-none inline-block h-3 w-3 transform rounded-full bg-white shadow transition duration-200 ease-in-out ${isEnabled ? 'translate-x-3' : 'translate-x-0'}"></span>
              </button>
              <button onclick="deleteAccount('${safeRowAccIdJs}')" class="text-slate-500 hover:text-red-400 p-1 transition" title="Delete"><i class="fa-solid fa-trash-can text-xs"></i></button>
            </div>
          </td>
        </tr>
      `;
    }

    let currentRenameAccountId = null;
    let currentRenameProviderId = null;

    async function openRenameModal(accountId, currentName) {
      await _ensureModalsLoaded();
      mountLazyModal('renameModal');
      currentRenameAccountId = accountId;
      currentRenameProviderId = null;
      const acc = (rawAccountsData || []).find(a => a.account_id === accountId);
      const method = acc ? acc.auth_method : '';
      const isApiKey = method === 'api_key';
      const isWeb = method === 'gemini_web';
      const titleEl = document.getElementById('renameModalTitle');
      if (titleEl) {
        const label = isApiKey ? 'Edit AI Studio Key' : (isWeb ? 'Edit Gemini Web Session' : 'Edit Google OAuth Account');
        titleEl.innerHTML = `<i class="fa-solid fa-pen-to-square mr-2 text-indigo-400"></i> ${label}`;
      }
      const inp = document.getElementById('renameInput');
      const emailGroup = document.getElementById('renameEmailGroup');
      const emailInp = document.getElementById('renameEmailInput');
      const baseUrlGroup = document.getElementById('renameBaseUrlGroup');
      const apiKeyGroup = document.getElementById('renameApiKeyGroup');
      const apiKeyInp = document.getElementById('renameApiKeyInput');
      const manageKeysBtn = document.getElementById('renameManageKeysBtn');
      const proxyInp = document.getElementById('renameProxyUrlInput');

      if (inp) inp.value = currentName || (acc ? (acc.name || acc.email) : '');
      if (emailGroup) emailGroup.classList.toggle('hidden', isApiKey);
      if (emailInp) emailInp.value = (!isApiKey && acc && acc.email) ? acc.email : '';
      if (baseUrlGroup) baseUrlGroup.classList.add('hidden');
      if (apiKeyGroup) apiKeyGroup.classList.toggle('hidden', !isApiKey);
      if (apiKeyInp) apiKeyInp.value = '';
      if (manageKeysBtn) manageKeysBtn.classList.toggle('hidden', !isApiKey);
      if (proxyInp) proxyInp.value = (acc && acc.proxy_url) ? acc.proxy_url : '';

      document.getElementById('renameModal')?.classList.remove('hidden');
      setTimeout(() => {
        inp?.focus();
        inp?.select();
      }, 50);
    }

    async function openEditProviderModal(providerId) {
      await _ensureModalsLoaded();
      mountLazyModal('renameModal');
      currentRenameProviderId = providerId;
      currentRenameAccountId = null;
      const p = (rawProvidersData || []).find(item => item.id === providerId);
      const titleEl = document.getElementById('renameModalTitle');
      if (titleEl) {
        titleEl.innerHTML = '<i class="fa-solid fa-pen-to-square mr-2 text-indigo-400"></i> Edit Provider';
      }
      const inp = document.getElementById('renameInput');
      const emailGroup = document.getElementById('renameEmailGroup');
      const baseUrlGroup = document.getElementById('renameBaseUrlGroup');
      const baseUrlInp = document.getElementById('renameBaseUrlInput');
      const apiKeyGroup = document.getElementById('renameApiKeyGroup');
      const apiKeyInp = document.getElementById('renameApiKeyInput');
      const manageKeysBtn = document.getElementById('renameManageKeysBtn');
      const proxyInp = document.getElementById('renameProxyUrlInput');

      if (inp) inp.value = (p && (p.name || p.id)) || providerId;
      if (emailGroup) emailGroup.classList.add('hidden');
      if (baseUrlGroup) baseUrlGroup.classList.remove('hidden');
      if (baseUrlInp) baseUrlInp.value = (p && p.base_url) ? p.base_url : '';
      if (apiKeyGroup) apiKeyGroup.classList.remove('hidden');
      if (apiKeyInp) apiKeyInp.value = '';
      if (manageKeysBtn) manageKeysBtn.classList.add('hidden');
      if (proxyInp) proxyInp.value = (p && p.proxy_url) ? p.proxy_url : '';

      document.getElementById('renameModal')?.classList.remove('hidden');
      setTimeout(() => {
        inp?.focus();
        inp?.select();
      }, 50);
    }

    function closeRenameModal() {
      currentRenameAccountId = null;
      currentRenameProviderId = null;
      document.getElementById('renameModal')?.classList.add('hidden');
    }

    async function submitRenameModal() {
      const newName = document.getElementById('renameInput')?.value?.trim();
      if (!newName) return;
      const proxyUrlVal = document.getElementById('renameProxyUrlInput')?.value?.trim();
      const apiKeyVal = document.getElementById('renameApiKeyInput')?.value?.trim();

      if (currentRenameProviderId) {
        const baseUrlVal = document.getElementById('renameBaseUrlInput')?.value?.trim();
        const payload = {
          name: newName,
          proxy_url: proxyUrlVal || '',
        };
        if (baseUrlVal) payload.base_url = baseUrlVal;
        if (apiKeyVal) payload.api_key = apiKeyVal;
        try {
          const res = await fetch(`/api/providers/${encodeURIComponent(currentRenameProviderId)}/update`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload)
          });
          if (res.ok) {
            closeRenameModal();
            showToast(`Provider updated: "${newName}"`, 'success');
            await loadAccounts();
          } else {
            showToast('Failed to update provider', 'error');
          }
        } catch (err) {
          showToast('Update error: ' + err.message, 'error');
        }
        return;
      }

      if (!currentRenameAccountId) return;
      const emailVal = document.getElementById('renameEmailInput')?.value?.trim();
      const payload = {
        name: newName,
        proxy_url: proxyUrlVal || '',
      };
      if (emailVal) payload.email = emailVal;
      if (apiKeyVal) payload.api_key = apiKeyVal;

      try {
        const res = await fetch(`/api/accounts/${encodeURIComponent(currentRenameAccountId)}/rename`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload)
        });
        if (res.ok) {
          closeRenameModal();
          showToast(`Account updated: "${newName}"`, 'success');
          await loadAccounts();
        } else {
          let detail = 'Failed to update account';
          try { const d = await res.json(); if (d && d.detail) detail = d.detail; } catch (e) {}
          showToast(detail, 'error');
        }
      } catch (err) {
        showToast('Update error: ' + err.message, 'error');
      }
    }

    let allModelsData = {};

    const MODEL_COMPANY_META = {
      all: { label: 'All', icon: 'fa-solid fa-layer-group text-slate-300', badge: 'bg-indigo-500/20 text-indigo-300 border-indigo-500/30', activePill: 'bg-indigo-600/30 text-indigo-200 border-indigo-500/50' },
      google: { label: 'Google OAuth', icon: 'fa-brands fa-google text-blue-400', badge: 'bg-blue-500/15 text-blue-300 border-blue-500/30', activePill: 'bg-blue-600/30 text-blue-200 border-blue-500/50' },
      aistudio: { label: 'AI Studio Keys', icon: 'fa-solid fa-key text-amber-400', badge: 'bg-amber-500/15 text-amber-300 border-amber-500/30', activePill: 'bg-amber-600/30 text-amber-200 border-amber-500/50' },
      gemini_web: { label: 'Gemini Web', icon: 'fa-solid fa-globe text-sky-400', badge: 'bg-sky-500/15 text-sky-300 border-sky-500/30', activePill: 'bg-sky-600/30 text-sky-200 border-sky-500/50' },
      openai: { label: 'OpenAI', icon: 'fa-solid fa-brain text-emerald-400', badge: 'bg-emerald-500/15 text-emerald-300 border-emerald-500/30', activePill: 'bg-emerald-600/30 text-emerald-200 border-emerald-500/50' },
      anthropic: { label: 'Claude', icon: 'fa-solid fa-cube text-amber-400', badge: 'bg-amber-500/15 text-amber-300 border-amber-500/30', activePill: 'bg-amber-600/30 text-amber-200 border-amber-500/50' },
      deepseek: { label: 'DeepSeek', icon: 'fa-solid fa-atom text-cyan-400', badge: 'bg-cyan-500/15 text-cyan-300 border-cyan-500/30', activePill: 'bg-cyan-600/30 text-cyan-200 border-cyan-500/50' },
      mistral: { label: 'Mistral', icon: 'fa-solid fa-wind text-orange-400', badge: 'bg-orange-500/15 text-orange-300 border-orange-500/30', activePill: 'bg-orange-600/30 text-orange-200 border-orange-500/50' },
      local: { label: 'Local', icon: 'fa-solid fa-server text-teal-400', badge: 'bg-teal-500/15 text-teal-300 border-teal-500/30', activePill: 'bg-teal-600/30 text-teal-200 border-teal-500/50' },
      gateways: { label: 'Gateways', icon: 'fa-solid fa-cloud-bolt text-purple-400', badge: 'bg-purple-500/15 text-purple-300 border-purple-500/30', activePill: 'bg-purple-600/30 text-purple-200 border-purple-500/50' },
    };

    function buildUnifiedModelCatalogEntries() {
      const entries = [];
      const extProviderIds = new Set((rawProvidersData || []).map(p => p.id));
      const activeExtProviders = (rawProvidersData || []).filter(p => p.enabled !== false);
      const hasWebAccs = (rawAccountsData || []).some(a => a.auth_method === 'gemini_web' && a.enabled !== false);

      // 1. Google / Antigravity Pool models from /api/models (skip external-only entries since we add them cleanly below)
      const seenPoolKeys = new Set();
      Object.entries(allModelsData || {}).forEach(([key, info]) => {
        if (
          key.startsWith('tab_') ||
          key.startsWith('chat_') ||
          key.endsWith('-disabled') ||
          info?.disabled === true ||
          key === 'gemini-flash-worker-agy' ||
          key === 'claude-haiku-4-5' ||
          key === 'claude-haiku-4-5-thinking'
        ) return;
        const accKeys = info?.accounts ? Object.keys(info.accounts) : [];
        const isOnlyExtFromServer = accKeys.length > 0 && accKeys.every(k => extProviderIds.has(k));
        if (isOnlyExtFromServer) return;

        seenPoolKeys.add(key);
        const keyLower = key.toLowerCase();
        const isAiStudioEntry = keyLower.startsWith('aistudio/') || info.source === 'aistudio' || info.auth_method === 'api_key';
        const isWebEntry = !isAiStudioEntry && (info.source === 'gemini_web' || info.auth_method === 'gemini_web' || (info.displayName && info.displayName.includes('(Web')) || keyLower.includes('-web') || keyLower.startsWith('web-'));
        let company = 'google';
        let sourceLabel = 'Google OAuth Pool';
        if (isAiStudioEntry) {
          company = 'aistudio';
          sourceLabel = 'Google AI Studio Key';
        } else if (isWebEntry) {
          company = 'gemini_web';
          sourceLabel = 'Gemini Web Session';
        } else if (keyLower.startsWith('claude-')) {
          company = 'anthropic';
          sourceLabel = 'Claude via Google OAuth';
        } else if (keyLower.startsWith('gpt-')) {
          company = 'openai';
          sourceLabel = 'GPT via Google OAuth';
        }

        const poolQuota = info.pool_remaining_fraction !== undefined
          ? Math.round(info.pool_remaining_fraction * 100)
          : (info.quotaInfo && info.quotaInfo.remainingFraction !== undefined ? Math.round(info.quotaInfo.remainingFraction * 100) : 100);

        entries.push({
          uid: `pool|${key}`,
          id: key,
          displayName: info.displayName || key,
          company,
          sourceLabel,
          targetValue: '',
          isExternal: false,
          isWeb: isWebEntry,
          poolQuota,
          readyAccs: info.available_accounts !== undefined ? info.available_accounts : 0,
          totalAccs: info.total_accounts || 1,
          resetStr: formatResetTime(info.quotaInfo?.resetTime),
          maxTokens: info.maxTokens || 0,
          accounts: info.accounts || null,
          supportsThinking: Boolean(info.thinking_effort) || keyLower.includes('thinking') || keyLower.includes('helium') || keyLower.includes('neon') || keyLower.includes('carbon') || keyLower.includes('hydrogen') || keyLower.includes('high') || keyLower.includes('medium') || keyLower.includes('low') || keyLower.includes('deepagent') || keyLower.includes('claude-') || keyLower.includes('5-5') || keyLower.includes('5.5'),
        });
      });

      // Sort pool entries by authentic Google CloudCode flagship priority
      const poolPriority = [
        'gemini-4-neon-medium', 'gemini-4-neon-high', 'gemini-4-neon-xhigh', 'gemini-4-neon-low', 'gemini-4-neon',
        'gemini-4-carbon-medium', 'gemini-4-carbon-high', 'gemini-4-carbon-low',
        'gemini-4-hydrogen-medium', 'gemini-4-hydrogen-high', 'gemini-4-hydrogen-xhigh', 'gemini-4-hydrogen-low', 'gemini-4-hydrogen-sonar', 'gemini-4-hydrogen',
        'gemini-pro-orchestrator-neon', 'gemini-pro-orchestrator', 'gemini-pro-orchestrator-g1-pro',
        'gemini-3.8-flash-medium', 'gemini-3.8-flash-high', 'gemini-3.8-flash-low',
        'claude-opus-5-5-medium', 'claude-opus-5-5-high', 'claude-opus-5-5-low', 'claude-opus-5-5-max',
        'claude-sonnet-5-5-medium', 'claude-sonnet-5-5-high', 'claude-sonnet-5-5-low', 'claude-sonnet-5-5-max',
        'gpt-oss-120b-medium',
        'gemini-4-carbon'
      ];
      const pRankMap = Object.fromEntries(poolPriority.map((id, idx) => [id, idx]));
      entries.sort((a, b) => (pRankMap[a.id] !== undefined ? pRankMap[a.id] : 999) - (pRankMap[b.id] !== undefined ? pRankMap[b.id] : 999));

      // Fallback/extra Gemini Web models when a Gemini Web session is active
      if (hasWebAccs) {
        GEMINI_WEB_MODELS.forEach(m => {
          if (seenPoolKeys.has(m.id)) return;
          seenPoolKeys.add(m.id);
          entries.push({
            uid: `gweb|${m.id}`,
            id: m.id,
            displayName: m.name,
            company: 'gemini_web',
            sourceLabel: 'Gemini Web Session',
            targetValue: '',
            isExternal: false,
            isWeb: true,
            poolQuota: 100,
            readyAccs: 1,
            totalAccs: 1,
            resetStr: '',
            maxTokens: 1048576,
            accounts: null,
            supportsThinking: m.id.includes('high') || m.id.includes('neon') || m.id.includes('carbon') || m.id.includes('pro'),
          });
        });
      }

      // 2. Enabled External Providers (ChatGPT Web, OpenAI, Anthropic, DeepSeek Web/API, Ollama, Gateways)
      // Always use isolated composite ID `${p.id}/${modelId}` so external models never collide with Google OAuth / AI Studio / Web.
      const extEntriesMap = new Map();
      const thinkingSuffixRe = /-(low|medium|med|high|xhigh|extra-high|minimal|off|none)$/i;
      activeExtProviders.forEach(p => {
        const comp = classifyProviderCompany(p);
        const isWeb = classifyProviderMethod(p) === 'web';
        const isGuest = isWeb && (!p.api_key || p.api_key === 'zero-auth' || p.api_key === 'guest' || (p.id || '').toLowerCase().includes('guest'));
        const pModels = (p.models || []).filter(m => m.enabled !== false);
        pModels.forEach(m => {
          const rawModelId = String(m.id || '').trim();
          if (!rawModelId) return;
          const compositeId = rawModelId.startsWith(`${p.id}/`) ? rawModelId : `${p.id}/${rawModelId}`;
          const dedupeKey = `${comp}|${compositeId.toLowerCase()}`;
          if (extEntriesMap.has(dedupeKey)) return;
          const srcName = p.name || p.id;
          const baseDisp = m.name || m.display_name || rawModelId;
          const entry = {
            uid: `provider:${p.id}|${compositeId}`,
            id: compositeId,
            displayName: baseDisp,
            company: comp,
            sourceLabel: srcName,
            firstSourceLabel: srcName,
            sourceCount: 1,
            targetValue: `provider:${p.id}`,
            isExternal: true,
            isWeb,
            isGuest,
            poolQuota: 100,
            readyAccs: 1,
            totalAccs: 1,
            resetStr: '',
            maxTokens: m.context_window || m.max_output_tokens || 131072,
            accounts: null,
            supportsThinking: Boolean(m.supports_thinking),
          };
          extEntriesMap.set(dedupeKey, entry);
          entries.push(entry);

          if (m.supports_thinking && !thinkingSuffixRe.test(rawModelId)) {
            [
              { s: 'low', l: 'Low' },
              { s: 'medium', l: 'Medium' },
              { s: 'high', l: 'High' },
              { s: 'xhigh', l: 'XHigh' },
            ].forEach(({ s, l }) => {
              const vId = `${compositeId}-${s}`;
              const vKey = `${comp}|${vId.toLowerCase()}`;
              if (extEntriesMap.has(vKey)) return;
              const vEntry = {
                ...entry,
                uid: `provider:${p.id}|${vId}`,
                id: vId,
                displayName: `${baseDisp} — Thinking ${l}`,
                supportsThinking: true,
              };
              extEntriesMap.set(vKey, vEntry);
              entries.push(vEntry);
            });
          }
        });
      });

      return entries;
    }

    function selectPlaygroundModel(modelId, preferredTarget = '') {
      const accSel = document.getElementById('playgroundAccountSelect');
      const select = document.getElementById('modelSelect');

      if (accSel) {
        if (preferredTarget && preferredTarget.startsWith('provider:')) {
          if (accSel.value !== preferredTarget && Array.from(accSel.options).some(o => o.value === preferredTarget)) {
            accSel.value = preferredTarget;
            onPlaygroundAccountChange();
          }
        } else if (accSel.value && accSel.value.startsWith('provider:')) {
          // Switching back from external provider lock to pool/google model
          accSel.value = '';
          onPlaygroundAccountChange();
        }
      }

      if (select) {
        if (!Array.from(select.options).some(o => o.value === modelId) && accSel && accSel.value) {
          accSel.value = '';
          onPlaygroundAccountChange();
        }
        if (Array.from(select.options).some(o => o.value === modelId)) {
          select.value = modelId;
        } else {
          const opt = document.createElement('option');
          opt.value = modelId;
          opt.innerText = modelId;
          select.appendChild(opt);
          select.value = modelId;
        }
      }

      const badge = document.getElementById('activeModelBadge');
      if (badge) badge.innerText = modelId;
      renderModelCatalog(document.getElementById('modelSearchInput')?.value || '');
    }

    function setModelCompanyFilter(comp) {
      currentModelCompanyFilter = comp || 'all';
      renderModelCatalog(document.getElementById('modelSearchInput')?.value || '');
    }

    function renderModelCompanyPills(containerId, activeComp, entries, onClickFnName) {
      const track = document.getElementById(containerId);
      if (!track) return;
      const order = ['all', 'google', 'aistudio', 'gemini_web', 'openai', 'anthropic', 'deepseek', 'mistral', 'local', 'gateways'];
      const counts = { all: entries.length };
      entries.forEach(e => { counts[e.company] = (counts[e.company] || 0) + 1; });

      let html = '';
      order.forEach(comp => {
        const cnt = counts[comp] || 0;
        if (comp !== 'all' && cnt === 0) return;
        const meta = MODEL_COMPANY_META[comp];
        const isActive = activeComp === comp;
        const cls = isActive
          ? `px-2.5 py-1 rounded-full text-[11px] font-semibold ${meta.activePill} border transition flex items-center gap-1 shrink-0`
          : 'px-2.5 py-1 rounded-full text-[11px] font-medium text-slate-400 bg-white/[0.03] border border-white/[0.06] hover:text-white hover:bg-white/[0.06] transition flex items-center gap-1 shrink-0';
        html += `<button type="button" onclick="${onClickFnName}('${comp}')" class="${cls}">
          <i class="${meta.icon} text-[9px]"></i>
          <span>${meta.label}</span>
          <span class="text-[9px] font-mono opacity-80">${cnt}</span>
        </button>`;
      });
      track.innerHTML = html;
    }

    function renderModelCatalog(filterQuery = '') {
      const container = document.getElementById('modelList');
      if (!container) return;
      const q = filterQuery.trim().toLowerCase();
      const allEntries = buildUnifiedModelCatalogEntries();

      renderModelCompanyPills('modelCompanyFilterTrack', currentModelCompanyFilter, allEntries, 'setModelCompanyFilter');

      if (allEntries.length === 0) {
        document.getElementById('modelCount').innerText = '0 active models';
        container.innerHTML = `<div class="text-center py-8 text-slate-500 text-xs leading-relaxed">
          <i class="fa-solid fa-circle-pause text-amber-400/80 text-xl mb-2 block"></i>
          All accounts and external providers are paused.<br>
          <span class="text-slate-400">Enable at least one account or provider to activate models.</span>
        </div>`;
        return;
      }

      const filteredEntries = allEntries.filter(e => {
        if (currentModelCompanyFilter !== 'all' && e.company !== currentModelCompanyFilter) return false;
        if (!q) return true;
        return e.id.toLowerCase().includes(q) || e.displayName.toLowerCase().includes(q) || e.sourceLabel.toLowerCase().includes(q);
      });

      document.getElementById('modelCount').innerText = (q || currentModelCompanyFilter !== 'all')
        ? `${filteredEntries.length} / ${allEntries.length} active`
        : `${allEntries.length} active model${allEntries.length === 1 ? '' : 's'}`;

      if (filteredEntries.length === 0) {
        container.innerHTML = `<div class="text-center py-8 text-slate-500 text-xs">No active models match your filter.</div>`;
        return;
      }

      container.innerHTML = '';
      const activeModelId = document.getElementById('modelSelect')?.value || '';
      const companyOrder = ['google', 'openai', 'anthropic', 'deepseek', 'mistral', 'local', 'gateways'];
      const grouped = new Map();
      companyOrder.forEach(c => grouped.set(c, []));
      filteredEntries.forEach(e => {
        if (!grouped.has(e.company)) grouped.set(e.company, []);
        grouped.get(e.company).push(e);
      });

      for (const [comp, list] of grouped.entries()) {
        if (list.length === 0) continue;
        const meta = MODEL_COMPANY_META[comp] || MODEL_COMPANY_META.gateways;
        if (currentModelCompanyFilter === 'all') {
          const hdr = document.createElement('div');
          hdr.className = 'flex items-center justify-between pt-2.5 pb-1 px-1 border-b border-white/[0.06]';
          hdr.innerHTML = `<span class="text-[10px] font-mono uppercase tracking-wider font-bold text-slate-300 flex items-center gap-1.5"><i class="${meta.icon} text-[10px]"></i><span>${meta.label}</span></span><span class="text-[10px] font-mono text-slate-400">${list.length}</span>`;
          container.appendChild(hdr);
        }

        for (const e of list) {
          const isSelected = activeModelId === e.id;
          const quotaColor = e.poolQuota > 50 ? 'bg-emerald-500' : (e.poolQuota > 10 ? 'bg-amber-500' : 'bg-red-500');
          const item = document.createElement('button');
          item.type = 'button';
          item.className = `w-full text-left px-3 py-2 rounded-xl border transition cursor-pointer text-xs space-y-1 ${isSelected ? 'bg-indigo-600/20 border-indigo-500/60' : 'bg-black/30 border-white/[0.07] hover:border-indigo-400/40 hover:bg-white/[0.03]'}`;
          item.onclick = () => selectPlaygroundModel(e.id, e.targetValue);

          let accountSummaryTitle = '';
          if (e.accounts && Object.keys(e.accounts).length > 0) {
            accountSummaryTitle = Object.entries(e.accounts).map(([email, accData]) => {
              const accPct = Math.round(accData.remainingFraction * 100);
              const accReset = formatResetTime(accData.resetTime);
              return `${email.split('@')[0]}: ${accPct}%${accReset ? ' (reset ' + accReset + ')' : ''}`;
            }).join(' · ');
          }
          if (accountSummaryTitle) item.title = accountSummaryTitle;

          item.innerHTML = `
            <div class="flex items-center justify-between gap-2 font-semibold text-slate-200 pointer-events-none">
              <span class="truncate flex items-center gap-1.5 min-w-0">
                ${e.supportsThinking ? '<i class="fa-solid fa-brain cortex-violet-text text-[10px] shrink-0"></i>' : ''}
                <span class="truncate">${escapeHtml(e.displayName)}</span>
              </span>
              ${isSelected ? '<span class="text-[9px] font-mono px-1.5 py-0.5 rounded-full bg-indigo-500/25 text-indigo-200 border border-indigo-400/40 shrink-0">ACTIVE</span>' : `<span class="text-[9px] font-mono px-1.5 py-0.5 rounded-full border shrink-0 ${meta.badge}">${escapeHtml(e.sourceLabel)}</span>`}
            </div>
            <div class="flex items-center justify-between gap-2 text-[10px] text-slate-400 pointer-events-none">
              <span class="font-mono truncate">${escapeHtml(e.id)}</span>
              ${e.isExternal ? `
                <span class="text-emerald-400 font-mono shrink-0">${Math.round((e.maxTokens || 131072) / 1024)}k ctx</span>
              ` : `
                <span class="flex items-center gap-1.5 shrink-0 font-mono">
                  <span class="font-semibold ${e.poolQuota > 0 ? 'text-indigo-300' : 'text-red-400'}">${e.poolQuota}%</span>
                  <span class="${e.readyAccs > 0 ? 'text-slate-400' : 'text-red-400'}">(${e.readyAccs}/${e.totalAccs})</span>
                  ${e.resetStr ? `<span class="text-amber-400/90">${e.resetStr}</span>` : ''}
                </span>
              `}
            </div>
            ${!e.isExternal ? `
              <div class="w-full h-1 bg-slate-950/90 rounded-full overflow-hidden pointer-events-none">
                <div class="h-full ${quotaColor}" style="width: ${e.poolQuota}%"></div>
              </div>
            ` : ''}
          `;
          container.appendChild(item);
        }
      }
    }

    async function openModelPickerModal() {
      await _ensureModalsLoaded();
      const modal = document.getElementById('modelPickerModal');
      if (!modal) return;
      modal.classList.remove('hidden');
      const inp = document.getElementById('modelPickerSearchInput');
      if (inp) {
        inp.value = '';
        setTimeout(() => inp.focus(), 40);
      }
      renderModelPickerModalList();
    }

    function closeModelPickerModal() {
      document.getElementById('modelPickerModal')?.classList.add('hidden');
    }

    function setModelPickerCompany(comp) {
      currentModelPickerCompany = comp || 'all';
      renderModelPickerModalList();
    }

    function renderModelPickerModalList() {
      const listEl = document.getElementById('modelPickerList');
      if (!listEl) return;
      const q = (document.getElementById('modelPickerSearchInput')?.value || '').trim().toLowerCase();
      const allEntries = buildUnifiedModelCatalogEntries();

      renderModelCompanyPills('modelPickerCompanyTrack', currentModelPickerCompany, allEntries, 'setModelPickerCompany');

      const filtered = allEntries.filter(e => {
        if (currentModelPickerCompany !== 'all' && e.company !== currentModelPickerCompany) return false;
        if (!q) return true;
        return e.id.toLowerCase().includes(q) || e.displayName.toLowerCase().includes(q) || e.sourceLabel.toLowerCase().includes(q);
      });

      if (filtered.length === 0) {
        listEl.innerHTML = `<div class="text-center py-10 text-slate-400 text-xs">No active models found matching "${escapeHtml(q || currentModelPickerCompany)}".</div>`;
        return;
      }

      const activeModelId = document.getElementById('modelSelect')?.value || '';
      const companyOrder = ['google', 'openai', 'anthropic', 'deepseek', 'mistral', 'local', 'gateways'];
      const grouped = new Map();
      companyOrder.forEach(c => grouped.set(c, []));
      filtered.forEach(e => {
        if (!grouped.has(e.company)) grouped.set(e.company, []);
        grouped.get(e.company).push(e);
      });

      let html = '';
      for (const [comp, items] of grouped.entries()) {
        if (items.length === 0) continue;
        const meta = MODEL_COMPANY_META[comp] || MODEL_COMPANY_META.gateways;
        html += `
          <div class="space-y-2">
            <div class="flex items-center justify-between pb-1 border-b border-white/[0.06]">
              <span class="text-xs font-bold text-white flex items-center gap-2"><i class="${meta.icon}"></i><span>${meta.label}</span></span>
              <span class="text-[10px] font-mono text-slate-400">${items.length} model${items.length === 1 ? '' : 's'}</span>
            </div>
            <div class="grid grid-cols-1 sm:grid-cols-2 gap-2">
        `;
        items.forEach(e => {
          const isActive = activeModelId === e.id;
          const safeId = escapeHtml(String(e.id ?? '').replace(/\\/g, '\\\\').replace(/'/g, "\\'"));
          const safeTarget = escapeHtml(String(e.targetValue || '').replace(/\\/g, '\\\\').replace(/'/g, "\\'"));
          html += `
            <button type="button" onclick="selectPlaygroundModel('${safeId}', '${safeTarget}'); closeModelPickerModal();" class="text-left p-3 rounded-xl border transition flex flex-col justify-between gap-1.5 ${isActive ? 'bg-indigo-600/20 border-indigo-500/60 ring-1 ring-indigo-500/30' : 'bg-white/[0.025] border-white/[0.07] hover:bg-white/[0.06] hover:border-white/[0.18]'}">
              <div class="flex items-center justify-between gap-2 w-full">
                <span class="text-xs font-bold text-white truncate flex items-center gap-1.5">
                  ${e.supportsThinking ? '<i class="fa-solid fa-brain text-purple-400 text-[10px]"></i>' : ''}
                  <span class="truncate">${escapeHtml(e.displayName)}</span>
                </span>
                ${isActive ? '<span class="text-[9px] font-mono px-1.5 py-0.5 rounded bg-indigo-500/30 text-indigo-200 border border-indigo-400/40 shrink-0">ACTIVE</span>' : `<span class="text-[9px] font-mono px-1.5 py-0.5 rounded-full border shrink-0 ${meta.badge}">${escapeHtml(e.sourceLabel)}</span>`}
              </div>
              <div class="flex items-center justify-between text-[10px] font-mono text-slate-400 w-full">
                <span class="truncate">${escapeHtml(e.id)}</span>
                <span class="shrink-0 ml-2">${e.isExternal ? `${Math.round((e.maxTokens || 131072) / 1024)}k` : `${e.poolQuota}% quota`}</span>
              </div>
            </button>
          `;
        });
        html += '</div></div>';
      }
      listEl.innerHTML = html;
    }

    const debouncedRenderModelCatalog = debounce((q) => renderModelCatalog(q), 120);

    function filterModelCatalog() {
      const q = document.getElementById('modelSearchInput')?.value || '';
      debouncedRenderModelCatalog(q);
    }

    const GEMINI_WEB_MODELS = [
      { id: 'gemini-auto-web', name: 'gemini-auto-web (Auto · Adapts to your needs)' },
      { id: 'gemini-4-hydrogen-web-high', name: 'gemini-4-hydrogen-web-high (4 Hydrogen · Thinking High · 256k)' },
      { id: 'gemini-4-hydrogen-web-medium', name: 'gemini-4-hydrogen-web-medium (4 Hydrogen · Standard)' },
      { id: 'gemini-4-hydrogen-web-low', name: 'gemini-4-hydrogen-web-low (4 Hydrogen · Fast)' },
      { id: 'gemini-4-hydrogen-web-xhigh', name: 'gemini-4-hydrogen-web-xhigh (4 Hydrogen · XHigh Thinking)' },
      { id: 'gemini-4-hydrogen-web-spark', name: 'gemini-4-hydrogen-web-spark [Autonomous Spark Agent]' },
      { id: 'gemini-4-neon-web-high', name: 'gemini-4-neon-web-high (4 Neon · Thinking High)' },
      { id: 'gemini-4-neon-web-medium', name: 'gemini-4-neon-web-medium (4 Neon · Thinking Medium)' },
      { id: 'gemini-4-neon-web-low', name: 'gemini-4-neon-web-low (4 Neon · Low · Fast & efficient)' },
      { id: 'gemini-4-neon-web-xhigh', name: 'gemini-4-neon-web-xhigh (4 Neon · XHigh Thinking)' },
      { id: 'gemini-4-neon-web-spark', name: 'gemini-4-neon-web-spark [Autonomous Spark Agent]' },
      { id: 'gemini-4-carbon-web-high', name: 'gemini-4-carbon-web-high (4 Carbon · Code & complex work)' },
      { id: 'gemini-4-carbon-web-medium', name: 'gemini-4-carbon-web-medium (4 Carbon · Standard)' },
      { id: 'gemini-4-carbon-web-low', name: 'gemini-4-carbon-web-low (4 Carbon · Fast)' },
      { id: 'gemini-4-carbon-web-spark', name: 'gemini-4-carbon-web-spark [Autonomous Spark Agent]' },
    ];

    const API_KEY_MODELS = [
      { id: 'aistudio/gemini-helium-medium', name: 'Gemini Helium — Thinking Medium (AI Studio Free)' },
      { id: 'aistudio/gemini-helium-high', name: 'Gemini Helium — Thinking High (AI Studio Free)' },
      { id: 'aistudio/gemini-helium-xhigh', name: 'Gemini Helium — Thinking XHigh (AI Studio Free)' },
      { id: 'aistudio/gemini-helium-low', name: 'Gemini Helium — Thinking Low (AI Studio Free)' },
      { id: 'aistudio/gemini-4-hydrogen-medium', name: 'Gemini 4 Hydrogen — Thinking Medium (AI Studio Free)' },
      { id: 'aistudio/gemini-4-hydrogen-high', name: 'Gemini 4 Hydrogen — Thinking High (AI Studio Free)' },
      { id: 'aistudio/gemini-4-hydrogen-low', name: 'Gemini 4 Hydrogen — Thinking Low (AI Studio Free)' },
      { id: 'aistudio/gemini-3.6-flash-low', name: 'Gemini 3.6 Flash — Thinking Low (AI Studio Free)' },
      { id: 'aistudio/gemini-3.6-flash-medium', name: 'Gemini 3.6 Flash — Thinking Medium (AI Studio Free)' },
      { id: 'aistudio/gemini-3.6-flash-high', name: 'Gemini 3.6 Flash — Thinking High (AI Studio Free)' },
      { id: 'aistudio/gemini-3.6-flash-off', name: 'Gemini 3.6 Flash — No Thinking (AI Studio Free)' },
      { id: 'aistudio/gemini-3.5-flash-low', name: 'Gemini 3.5 Flash — Thinking Low (AI Studio Free)' },
      { id: 'aistudio/gemini-3.5-flash-high', name: 'Gemini 3.5 Flash — Thinking High (AI Studio Free)' },
      { id: 'aistudio/gemini-3.5-flash-off', name: 'Gemini 3.5 Flash — No Thinking (AI Studio Free)' },
      { id: 'aistudio/gemini-3.1-flash-lite-low', name: 'Gemini 3.1 Flash-Lite — Thinking Low (AI Studio Free)' },
      { id: 'aistudio/gemini-3.1-flash-lite-high', name: 'Gemini 3.1 Flash-Lite — Thinking High (AI Studio Free)' },
      { id: 'aistudio/gemini-3.1-flash-lite-off', name: 'Gemini 3.1 Flash-Lite — No Thinking (AI Studio Free)' },
      { id: 'aistudio/gemma-4-31b-it', name: 'Gemma 4 31B IT (AI Studio Free)' },
      { id: 'aistudio/gemma-4-26b-a4b-it', name: 'Gemma 4 26B A4B IT (AI Studio Free)' },
    ];

    const ANTIGRAVITY_MODELS = [
      { id: 'gemini-4-neon-medium', name: 'gemini-4-neon-medium (Flagship Medium · New)' },
      { id: 'gemini-4-neon-high', name: 'gemini-4-neon-high (Thinking High · New)' },
      { id: 'gemini-4-neon-xhigh', name: 'gemini-4-neon-xhigh (Extra High · New)' },
      { id: 'gemini-4-neon-low', name: 'gemini-4-neon-low (Fast · New)' },
      { id: 'gemini-4-carbon-medium', name: 'gemini-4-carbon-medium (Flagship Medium · New)' },
      { id: 'gemini-4-carbon-high', name: 'gemini-4-carbon-high (Thinking High · New)' },
      { id: 'gemini-4-carbon-low', name: 'gemini-4-carbon-low (Fast · New)' },
      { id: 'gemini-4-hydrogen-medium', name: 'gemini-4-hydrogen-medium (Flagship Medium · 256k · New)' },
      { id: 'gemini-4-hydrogen-high', name: 'gemini-4-hydrogen-high (Thinking High · 256k · New)' },
      { id: 'gemini-4-hydrogen-xhigh', name: 'gemini-4-hydrogen-xhigh (Thinking XHigh · 256k · New)' },
      { id: 'gemini-4-hydrogen-low', name: 'gemini-4-hydrogen-low (Fast · 256k · New)' },
      { id: 'gemini-4-hydrogen-sonar', name: 'gemini-4-hydrogen-sonar (Sonar · New)' },
      { id: 'gemini-4-hydrogen-tiered-high', name: 'gemini-4-hydrogen-tiered-high (Tiered High)' },
      { id: 'gemini-4-hydrogen-tiered-xhigh', name: 'gemini-4-hydrogen-tiered-xhigh (Tiered XHigh)' },
      { id: 'gemini-pro-orchestrator-neon', name: 'gemini-pro-orchestrator-neon (Orchestrator Neon · New)' },
      { id: 'gemini-pro-orchestrator', name: 'gemini-pro-orchestrator (Orchestrator Carbon · New)' },
      { id: 'gemini-3.8-flash-tiered', name: 'gemini-3.8-flash-tiered (Tiered)' },
      { id: 'claude-opus-5-5-medium', name: 'claude-opus-5-5-medium (Anthropic 3P Medium · New)' },
      { id: 'claude-opus-5-5-high', name: 'claude-opus-5-5-high (Anthropic 3P High · New)' },
      { id: 'claude-opus-5-5-low', name: 'claude-opus-5-5-low (Anthropic 3P Fast · New)' },
      { id: 'claude-sonnet-5-5-medium', name: 'claude-sonnet-5-5-medium (Anthropic 3P Medium · New)' },
      { id: 'claude-sonnet-5-5-high', name: 'claude-sonnet-5-5-high (Anthropic 3P High · New)' },
      { id: 'claude-sonnet-5-5-low', name: 'claude-sonnet-5-5-low (Anthropic 3P Fast · New)' },
      { id: 'gemini-3.5-flash-lite', name: 'gemini-3.5-flash-lite' },
      { id: 'gemini-3.1-flash-lite', name: 'gemini-3.1-flash-lite (Ultra Fast)' },
      { id: 'gemini-3.1-flash-image', name: 'gemini-3.1-flash-image' },
      { id: 'gemini-3-flash', name: 'gemini-3-flash' },
      { id: 'gemini-2.5-flash', name: 'gemini-2.5-flash' },
      { id: 'gemini-2.5-flash-lite', name: 'gemini-2.5-flash-lite' },
      { id: 'gemini-2.5-flash-thinking', name: 'gemini-2.5-flash-thinking' },
    ];

    function updatePlaygroundModelsForAccount(acc, extProvider = null) {
      const select = document.getElementById('modelSelect');
      if (!select) return;
      const prevVal = select.value;
      select.innerHTML = '';

      if (extProvider) {
        // STRICT: Dedicated external provider models
        const activeModels = (extProvider.models || []).filter(m => m.enabled !== false);
        if (activeModels.length === 0) {
          const opt = document.createElement('option');
          opt.value = extProvider.id;
          opt.innerText = `${extProvider.name || extProvider.id} (Default)`;
          select.appendChild(opt);
        } else {
          const thinkingSuffixRe = /-(low|medium|med|high|xhigh|extra-high|minimal|off|none)$/i;
          activeModels.forEach(m => {
            const opt = document.createElement('option');
            opt.value = m.id;
            const thinkBadge = m.supports_thinking ? ' 🧠' : '';
            opt.innerText = `${m.name || m.id} (${m.id})${thinkBadge}`;
            select.appendChild(opt);
            if (m.supports_thinking && !thinkingSuffixRe.test(String(m.id || ''))) {
              ['low', 'medium', 'high', 'xhigh'].forEach(eff => {
                const vOpt = document.createElement('option');
                vOpt.value = `${m.id}-${eff}`;
                vOpt.innerText = `${m.name || m.id} — Thinking ${eff.toUpperCase()} (${m.id}-${eff}) 🧠`;
                select.appendChild(vOpt);
              });
            }
          });
        }
        const allExtVals = Array.from(select.options).map(o => o.value);
        if (allExtVals.includes(prevVal)) {
          select.value = prevVal;
        } else {
          select.value = activeModels[0]?.id || '';
        }
        const activeBadge = document.getElementById('activeModelBadge');
        if (activeBadge) activeBadge.innerText = select.value || 'None';
        return;
      }

      if (acc && acc.auth_method === 'gemini_web') {
        const isGuest = acc.is_guest || (acc.account_id && acc.account_id.startsWith('gw_guest'));
        if (isGuest) {
          const guestModels = [
            { id: 'gemini-2.0-flash-lite', name: 'Gemini 2.0 Flash-Lite (Zero-Auth Guest)' },
            { id: 'gemini-flash-lite', name: 'Gemini Flash-Lite (Web)' },
          ];
          guestModels.forEach(m => {
            const opt = document.createElement('option');
            opt.value = m.id;
            opt.innerText = `${m.id} — ${m.name}`;
            select.appendChild(opt);
          });
          select.value = guestModels.some(m => m.id === prevVal) ? prevVal : 'gemini-2.0-flash-lite';
        } else {
          GEMINI_WEB_MODELS.forEach(m => {
            const opt = document.createElement('option');
            opt.value = m.id;
            opt.innerText = `${m.id} — ${m.name}`;
            select.appendChild(opt);
          });
          select.value = GEMINI_WEB_MODELS.some(m => m.id === prevVal) ? prevVal : 'gemini-4-neon-web-high';
        }
      } else if (acc && acc.auth_method === 'api_key') {
        let list = API_KEY_MODELS;
        if (acc.available_models) {
          const rawArr = Array.isArray(acc.available_models) ? acc.available_models : Object.keys(acc.available_models);
          const gOnly = rawArr.filter(m => !m.toLowerCase().includes('claude') && !m.toLowerCase().includes('gpt'));
          if (gOnly.length > 0) {
            list = [];
            const accMeta = acc.available_models_meta || {};
            gOnly.forEach(m => {
              const rawMid = String(m).replace(/^models\//i, '').replace(/^aistudio\//i, '');
              const isoMid = `aistudio/${rawMid}`;
              list.push({ id: isoMid, name: `${isoMid} (AI Studio)` });
              const meta = accMeta[rawMid] || accMeta[m] || {};
              const explicitThink = typeof meta.supports_thinking === 'boolean' ? meta.supports_thinking : null;
              const heuristicThink = /helium|hydrogen|neon|carbon|2\.5-pro|2\.5-flash|3-flash|3-pro|3\.1-pro|3\.1-flash|3\.5-flash|3\.6-|3\.7-|3\.8-|gemini-4-|thinking/i.test(rawMid)
                && !/-(low|medium|med|high|xhigh|extra-high|minimal|off|none|disabled)$/i.test(rawMid)
                && !/embedding|imagen|veo|tts|audio|image|aqa|1\.0|1\.5|2\.0-flash-lite/i.test(rawMid);
              const isThinkCapable = explicitThink !== null ? explicitThink : heuristicThink;
              if (isThinkCapable) {
                const suffixes = Array.isArray(meta.thinking_suffixes) && meta.thinking_suffixes.length > 0
                  ? meta.thinking_suffixes
                  : (/flash|lite/i.test(rawMid) ? ['low', 'medium', 'high', 'xhigh', 'off'] : ['low', 'medium', 'high', 'xhigh']);
                suffixes.forEach(s => {
                  list.push({ id: `${isoMid}-${s}`, name: `${isoMid}-${s} (Thinking ${s.toUpperCase()} 🧠)` });
                });
              }
            });
          }
        }
        list.forEach(m => {
          const opt = document.createElement('option');
          opt.value = m.id;
          opt.innerText = m.name && m.name !== m.id ? `${m.id} — ${m.name}` : m.id;
          select.appendChild(opt);
        });
        select.value = list.some(m => m.id === prevVal) ? prevVal : (list[0]?.id || 'aistudio/gemini-helium-medium');
      } else if (acc && (acc.auth_method === 'consumer' || acc.auth_method === 'oauth')) {
        let list = ANTIGRAVITY_MODELS;
        if (acc.available_models) {
          const rawList = Array.isArray(acc.available_models) ? acc.available_models : Object.keys(acc.available_models);
          const valid = rawList.filter(m =>
            !m.startsWith('tab_') &&
            !m.startsWith('chat_') &&
            !m.endsWith('-disabled') &&
            m !== 'gemini-flash-worker-agy' &&
            m !== 'claude-haiku-4-5' &&
            m !== 'claude-haiku-4-5-thinking'
          );
          if (valid.length > 0) {
            const priorityOrder = [
              'gemini-helium-medium', 'gemini-helium-high', 'gemini-helium-low', 'gemini-helium-xhigh', 'gemini-helium',
              'gemini-4-neon-medium', 'gemini-4-neon-high', 'gemini-4-neon-xhigh', 'gemini-4-neon-low', 'gemini-4-neon',
              'gemini-4-carbon-medium', 'gemini-4-carbon-high', 'gemini-4-carbon-low',
              'gemini-4-hydrogen-medium', 'gemini-4-hydrogen-high', 'gemini-4-hydrogen-xhigh', 'gemini-4-hydrogen-low', 'gemini-4-hydrogen-sonar', 'gemini-4-hydrogen',
              'gemini-pro-orchestrator-neon', 'gemini-pro-orchestrator', 'gemini-pro-orchestrator-g1-pro',
              'gemini-3.8-flash-medium', 'gemini-3.8-flash-high', 'gemini-3.8-flash-low',
              'claude-opus-5-5-medium', 'claude-opus-5-5-high', 'claude-opus-5-5-low', 'claude-opus-5-5-max',
              'claude-sonnet-5-5-medium', 'claude-sonnet-5-5-high', 'claude-sonnet-5-5-low', 'claude-sonnet-5-5-max',
              'gpt-oss-120b-medium',
              'gemini-4-carbon'
            ];
            const pRank = Object.fromEntries(priorityOrder.map((id, idx) => [id, idx]));
            valid.sort((a, b) => (pRank[a] !== undefined ? pRank[a] : 999) - (pRank[b] !== undefined ? pRank[b] : 999));
            list = valid.map(m => ANTIGRAVITY_MODELS.find(d => d.id === m) || { id: m, name: m });
          }
        }
        list.forEach(m => {
          const opt = document.createElement('option');
          opt.value = m.id;
          opt.innerText = m.name && m.name !== m.id ? `${m.id} — ${m.name}` : m.id;
          select.appendChild(opt);
        });
        const defaultTarget = list.some(m => m.id === 'gemini-helium-medium')
          ? 'gemini-helium-medium'
          : (list.some(m => m.id === 'gemini-helium-high')
            ? 'gemini-helium-high'
            : (list.some(m => m.id === 'gemini-4-hydrogen-medium') ? 'gemini-4-hydrogen-medium' : (list[0]?.id || 'gemini-helium-medium')));
        select.value = list.some(m => m.id === prevVal) ? prevVal : defaultTarget;
      } else {
        // Auto Pool mode: clean company-grouped options (no duplicates or misclassifications)
        const allEntries = buildUnifiedModelCatalogEntries();
        if (allEntries.length > 0) {
          const groupMeta = [
            { key: 'google', label: 'Google OAuth Pool (Antigravity)' },
            { key: 'aistudio', label: 'Google AI Studio Keys (aistudio/*)' },
            { key: 'gemini_web', label: 'Gemini Web Sessions (*-web)' },
            { key: 'openai', label: 'OpenAI & ChatGPT (Web & Direct API)' },
            { key: 'anthropic', label: 'Anthropic Claude (OAuth Pool & Direct API)' },
            { key: 'deepseek', label: 'DeepSeek (Web & Direct API)' },
            { key: 'mistral', label: 'Mistral (Direct API)' },
            { key: 'local', label: 'Local AI (Ollama / Offline)' },
            { key: 'gateways', label: 'Cloud Gateways (OpenRouter / Groq / NVIDIA)' },
          ];
          groupMeta.forEach(({ key, label }) => {
            const list = allEntries.filter(e => e.company === key);
            if (list.length === 0) return;
            const grp = document.createElement('optgroup');
            grp.label = label;
            const seenInGroup = new Set();
            list.forEach(e => {
              if (seenInGroup.has(e.id)) return;
              seenInGroup.add(e.id);
              const opt = document.createElement('option');
              opt.value = e.id;
              const thinkBadge = e.supportsThinking ? ' · Think' : '';
              opt.innerText = `${e.displayName} (${e.id})${thinkBadge}`;
              grp.appendChild(opt);
            });
            select.appendChild(grp);
          });

          const allKeys = Array.from(select.options).map(o => o.value);
          const defaultTarget = allKeys.includes('gemini-helium-medium')
            ? 'gemini-helium-medium'
            : (allKeys.includes('gemini-helium-high')
              ? 'gemini-helium-high'
              : (allKeys.includes('gemini-4-hydrogen-medium') ? 'gemini-4-hydrogen-medium' : (allKeys[0] || 'gemini-helium-medium')));
          if (allKeys.includes(prevVal)) {
            select.value = prevVal;
          } else {
            select.value = defaultTarget;
          }
        } else {
          ANTIGRAVITY_MODELS.forEach(m => {
            const opt = document.createElement('option');
            opt.value = m.id;
            opt.innerText = m.name ? `${m.id} — ${m.name}` : m.id;
            select.appendChild(opt);
          });
          select.value = 'gemini-helium-medium';
        }
      }

      const activeBadge = document.getElementById('activeModelBadge');
      if (activeBadge) activeBadge.innerText = select.value || 'None';
    }

    async function loadModels() {
      try {
        const res = await fetch('/api/models');
        const data = await res.json();
        allModelsData = data.models || {};

        const sel = document.getElementById('playgroundAccountSelect');
        const currentAccId = sel?.value;
        let currentAcc = null;
        let currentExtProv = null;
        if (currentAccId && currentAccId.startsWith('provider:')) {
          const pId = currentAccId.replace('provider:', '');
          currentExtProv = (rawProvidersData || []).find(p => p.id === pId);
        } else if (currentAccId) {
          currentAcc = (rawAccountsData || []).find(a => a.account_id === currentAccId);
        }
        updatePlaygroundModelsForAccount(currentAcc, currentExtProv);

        const currentFilter = document.getElementById('modelSearchInput')?.value || '';
        renderModelCatalog(currentFilter);
      } catch (err) {
        console.error("Models load failed", err);
      }
    }

    function onPlaygroundModelChange() {
      const sel = document.getElementById('modelSelect');
      if (!sel) return;
      const modelId = sel.value || '';
      const badge = document.getElementById('activeModelBadge');
      if (badge) badge.innerText = modelId || 'None';
      renderModelCatalog(document.getElementById('modelSearchInput')?.value || '');
    }

    let _pgAccFetchPromise = null;
    async function ensurePlaygroundAccountsLoaded() {
      if (_pgAccFetchPromise) return _pgAccFetchPromise;
      _pgAccFetchPromise = (async () => {
        try {
          const [accRes, provRes] = await Promise.all([
            fetch('/api/accounts').catch(() => null),
            fetch('/api/providers').catch(() => null),
          ]);
          if (accRes && accRes.ok) {
            const ad = await accRes.json();
            if (Array.isArray(ad.accounts)) rawAccountsData = ad.accounts;
          }
          if (provRes && provRes.ok) {
            const pd = await provRes.json();
            if (Array.isArray(pd.providers)) rawProvidersData = pd.providers;
          }
          syncSidebarMetrics();
          populatePlaygroundAccounts(true);
          renderModelCatalog(document.getElementById('modelSearchInput')?.value || '');
        } catch (e) {
          console.error('Failed to load accounts for Playground:', e);
        } finally {
          _pgAccFetchPromise = null;
        }
      })();
      return _pgAccFetchPromise;
    }

    function syncSidebarMetrics() {
      const accs = Array.isArray(rawAccountsData) ? rawAccountsData : [];
      const counter = document.getElementById('navActivePoolCounter');
      if (counter) counter.innerText = String(accs.length);
      let sumG = 0, cntG = 0;
      accs.forEach(a => {
        if (a.auth_method !== 'api_key' && a.auth_method !== 'gemini_web' && a.enabled !== false) {
          const gQ = (a.quota_details || {}).gemini;
          if (gQ) {
            sumG += Math.round(gQ.percent ?? ((gQ.fraction ?? 1) * 100));
            cntG++;
          }
        }
      });
      const avgG = cntG > 0 ? Math.round(sumG / cntG) : 100;
      const pctEl = document.getElementById('sidebarPoolHealthPct');
      const barEl = document.getElementById('sidebarPoolHealthBar');
      if (pctEl) pctEl.innerText = `${avgG}%`;
      if (barEl) barEl.style.width = `${Math.max(0, Math.min(100, avgG))}%`;
    }

    // --- Playground Account Targeting & Diagnostic Helpers ---
    let _lastPlaygroundAccountsHtml = '';

    function populatePlaygroundAccounts(force = false) {
      const sel = document.getElementById('playgroundAccountSelect');
      if (!sel) return;
      if (!force && document.activeElement === sel) return;
      if (force || sel.options.length <= 1) {
        _lastPlaygroundAccountsHtml = '';
      }
      const currentVal = sel.value;

      const oauthAccs = (rawAccountsData || []).filter(a => a.auth_method !== 'api_key' && a.auth_method !== 'gemini_web');
      const webAccs = (rawAccountsData || []).filter(a => a.auth_method === 'gemini_web');
      const apiAccs = (rawAccountsData || []).filter(a => a.auth_method === 'api_key');

      let html = `<option value="">⚡ Auto (Intelligent Pool Rotation)</option>`;

      if (oauthAccs.length > 0) {
        html += `<optgroup label="Google Antigravity Accounts (OAuth)">`;
        oauthAccs.forEach(acc => {
          const q = acc.quota_details || {};
          const g = q.gemini ? Math.round(q.gemini.percent ?? (q.gemini.fraction * 100)) : 100;
          const c = (q['3p'] || q.claude) ? Math.round((q['3p']||q.claude).percent ?? ((q['3p']||q.claude).fraction * 100)) : 100;
          const label = (acc.name && acc.name !== acc.email) ? `${acc.name} (${acc.email})` : (acc.email || acc.account_id);
          const status = acc.enabled === false ? ' [PAUSED]' : ` (G:${g}% | C:${c}%)`;
          html += `<option value="${acc.account_id}">🛡️ ${label}${status}</option>`;
        });
        html += `</optgroup>`;
      }

      if (webAccs.length > 0) {
        html += `<optgroup label="Gemini Web Browser Sessions">`;
        webAccs.forEach(acc => {
          const isGuest = acc.is_guest || (acc.account_id && acc.account_id.startsWith('gw_guest'));
          const label = acc.name || (isGuest ? 'Gemini Web (Zero-Auth Guest)' : 'Gemini Web');
          const cdp = acc.cdp_port ? ` :${acc.cdp_port}` : '';
          const cookies = isGuest ? ' [Flash-Lite Guest]' : (acc.cookies_count ? ` (${acc.cookies_count} cks)` : '');
          const status = acc.enabled === false ? ' [PAUSED]' : '';
          const icon = isGuest ? '⚡' : '🌐';
          html += `<option value="${acc.account_id}">${icon} ${label}${isGuest ? '' : cdp}${cookies}${status}</option>`;
        });
        html += `</optgroup>`;
      }

      if (apiAccs.length > 0) {
        html += `<optgroup label="Google AI Studio API Keys">`;
        apiAccs.forEach(acc => {
          const label = acc.name || acc.email || 'API Key';
          const status = acc.enabled === false ? ' [PAUSED]' : '';
          html += `<option value="${acc.account_id}">🔑 ${label}${status}</option>`;
        });
        html += `</optgroup>`;
      }

      // Enabled external providers ONLY (cleanly grouped once per company)
      const activeProviders = (rawProvidersData || []).filter(p => p.enabled !== false);
      if (activeProviders.length > 0) {
        const dsProv = activeProviders.filter(p => classifyProviderCompany(p) === 'deepseek');
        const misProv = activeProviders.filter(p => classifyProviderCompany(p) === 'mistral');
        const antProv = activeProviders.filter(p => classifyProviderCompany(p) === 'anthropic');
        const oaiProv = activeProviders.filter(p => classifyProviderCompany(p) === 'openai');
        const locProv = activeProviders.filter(p => classifyProviderCompany(p) === 'local');
        const gwProv = activeProviders.filter(p => classifyProviderCompany(p) === 'gateways');

        const renderProvGroup = (label, list) => {
          if (!list || list.length === 0) return '';
          let grpHtml = `<optgroup label="${label}">`;
          list.forEach(p => {
            const mCount = (p.models || []).length;
            const isWeb = classifyProviderMethod(p) === 'web';
            const badge = isWeb ? '⚡' : (p.api_key ? '🔑' : '💻');
            grpHtml += `<option value="provider:${p.id}">${badge} ${p.name || p.id} (${mCount} models)</option>`;
          });
          grpHtml += `</optgroup>`;
          return grpHtml;
        };

        html += renderProvGroup('OpenAI & ChatGPT (Web & Direct API)', oaiProv);
        html += renderProvGroup('Anthropic Claude (Direct API)', antProv);
        html += renderProvGroup('DeepSeek AI (Web PoW & Direct API)', dsProv);
        html += renderProvGroup('Mistral AI (Web & Direct API)', misProv);
        html += renderProvGroup('Local AI (Ollama Localhost)', locProv);
        html += renderProvGroup('Cloud Gateways (OpenRouter, Groq, NVIDIA NIM)', gwProv);
      }

      if (html === _lastPlaygroundAccountsHtml) return;
      _lastPlaygroundAccountsHtml = html;
      sel.innerHTML = html;

      if (currentVal && Array.from(sel.options).some(o => o.value === currentVal)) {
        sel.value = currentVal;
      }
      onPlaygroundAccountChange();
    }

    function onPlaygroundAccountChange() {
      const sel = document.getElementById('playgroundAccountSelect');
      const typeBadge = document.getElementById('selectedAccountTypeBadge');
      const hintBox = document.getElementById('accountHintBox');
      const chatAccountBadge = document.getElementById('activeAccountBadge');
      if (!sel) return;

      const accId = sel.value;
      if (!accId) {
        if (typeBadge) {
          typeBadge.innerText = 'Auto Pool';
          typeBadge.className = 'text-[10px] text-indigo-400 font-mono';
        }
        if (hintBox) hintBox.classList.add('hidden');
        if (chatAccountBadge) chatAccountBadge.innerText = 'Route: Auto Pool';
        updatePlaygroundModelsForAccount(null);
        return;
      }

      if (accId.startsWith('provider:')) {
        const pId = accId.replace('provider:', '');
        const p = (rawProvidersData || []).find(x => x.id === pId);
        if (!p) return;

        updatePlaygroundModelsForAccount(null, p);

        const isWeb = classifyProviderMethod(p) === 'web';
        const comp = classifyProviderCompany(p);
        const isAnthropic = comp === 'anthropic';
        const isOpenAI = comp === 'openai';
        const isLocal = comp === 'local';

        if (typeBadge) {
          typeBadge.innerText = p.name || p.id;
          typeBadge.className = isWeb ? 'text-[10px] text-teal-400 font-mono font-bold' :
                                (isAnthropic ? 'text-[10px] text-amber-400 font-mono font-bold' :
                                (isOpenAI ? 'text-[10px] text-emerald-400 font-mono font-bold' : 'text-[10px] text-purple-400 font-mono font-bold'));
        }
        if (chatAccountBadge) {
          chatAccountBadge.innerText = `${p.name || p.id} (External)`;
        }
        if (hintBox) {
          const authTypeLabel = isWeb ? 'Web Session (Browser Cookies)' : (p.api_key ? 'Direct API Key Configured' : 'Local Host / No Key');
          hintBox.innerHTML = `
            <div class="flex items-center space-x-1.5 ${isWeb ? 'text-teal-400' : (isAnthropic ? 'text-amber-400' : (isOpenAI ? 'text-emerald-400' : 'text-purple-400'))} font-semibold mb-1">
              <i class="fa-solid ${isWeb ? 'fa-globe' : (isLocal ? 'fa-server' : 'fa-network-wired')}"></i>
              <span>${p.name || p.id} — ${authTypeLabel}</span>
            </div>
            <div class="text-[10px] text-slate-400 leading-relaxed font-mono flex items-center justify-between flex-wrap gap-1">
              <span>Endpoint: <code class="text-slate-200">${p.base_url}</code></span>
              <span class="text-emerald-400">● Active (${(p.models || []).length} models)</span>
            </div>
          `;
          hintBox.classList.remove('hidden');
        }
        return;
      }

      const acc = (rawAccountsData || []).find(a => a.account_id === accId);
      if (!acc) return;

      // Dynamically filter models specifically for this account type
      updatePlaygroundModelsForAccount(acc);

      if (acc.auth_method === 'gemini_web') {
        const isGuest = acc.is_guest || (acc.account_id && acc.account_id.startsWith('gw_guest'));
        if (isGuest) {
          if (typeBadge) {
            typeBadge.innerText = 'Zero-Auth Guest';
            typeBadge.className = 'text-[10px] text-blue-400 font-mono font-bold';
          }
          if (chatAccountBadge) {
            chatAccountBadge.innerText = `${acc.name || 'Gemini Web'} (Zero-Auth)`;
          }
          if (hintBox) {
            hintBox.innerHTML = `
              <div class="flex items-center space-x-1.5 text-blue-400 font-semibold mb-1">
                <i class="fa-solid fa-bolt"></i>
                <span>Gemini Web Zero-Auth Guest (Flash-Lite)</span>
              </div>
              <div class="text-[10px] text-slate-400 leading-relaxed">
                Direct zero-auth access via <code class="text-blue-300 font-mono">WebChannel / processSession</code> envelope.
                Zero-Auth Guest · No Google account, cookies, or API key required. Model: <b class="text-white">gemini-2.0-flash-lite</b>.
              </div>
            `;
            hintBox.classList.remove('hidden');
          }
        } else {
          if (typeBadge) {
            typeBadge.innerText = 'Gemini Web';
            typeBadge.className = 'text-[10px] text-teal-400 font-mono font-bold';
          }
          if (chatAccountBadge) {
            chatAccountBadge.innerText = `${acc.name || 'Web Session'} (Web)`;
          }
          if (hintBox) {
            hintBox.innerHTML = `
              <div class="flex items-center space-x-1.5 text-teal-400 font-semibold mb-1">
                <i class="fa-solid fa-globe"></i>
                <span>Gemini Web Browser Session</span>
              </div>
              <div class="text-[10px] text-slate-400 leading-relaxed">
                Direct reverse-engineered stream via <code class="text-teal-300 font-mono">StreamGenerate</code>.
                Cookies: <span class="font-mono text-slate-200">${acc.cookies_count || 0}</span>, AT Token: <span class="font-mono text-slate-200">${acc.has_at_token ? 'Verified' : 'Ready'}</span>.
              </div>
            `;
            hintBox.classList.remove('hidden');
          }
        }
      } else if (acc.auth_method === 'api_key') {
        if (typeBadge) {
          typeBadge.innerText = 'AI Studio Key';
          typeBadge.className = 'text-[10px] text-amber-400 font-mono font-bold';
        }
        if (chatAccountBadge) {
          chatAccountBadge.innerText = `${acc.name || 'API Key'} (AI Studio)`;
        }
        if (hintBox) {
          hintBox.innerHTML = `
            <div class="flex items-center space-x-1.5 text-amber-400 font-semibold mb-1">
              <i class="fa-solid fa-key"></i>
              <span>Google AI Studio API Key</span>
            </div>
            <div class="text-[10px] text-slate-400 leading-relaxed">
              Direct REST testing via <code class="text-amber-300 font-mono">generativelanguage.googleapis.com</code>.
              Supports Gemini models (<code class="text-amber-300 font-mono">gemini-4-neon-high</code>, <code class="text-amber-300 font-mono">gemini-2.5-flash</code>, etc.).
            </div>
          `;
          hintBox.classList.remove('hidden');
        }
      } else {
        // OAuth Antigravity
        if (typeBadge) {
          typeBadge.innerText = 'Antigravity OAuth';
          typeBadge.className = 'text-[10px] text-indigo-400 font-mono font-bold';
        }
        if (chatAccountBadge) {
          chatAccountBadge.innerText = `${acc.name || acc.email} (OAuth)`;
        }
        const q = acc.quota_details || {};
        const g = q.gemini ? Math.round(q.gemini.percent ?? (q.gemini.fraction * 100)) : 100;
        const c = (q['3p'] || q.claude) ? Math.round((q['3p']||q.claude).percent ?? ((q['3p']||q.claude).fraction * 100)) : 100;
        if (hintBox) {
          hintBox.innerHTML = `
            <div class="flex items-center space-x-1.5 text-indigo-400 font-semibold mb-1">
              <i class="fa-solid fa-shield-halved"></i>
              <span>Antigravity Account</span>
            </div>
            <div class="text-[10px] text-slate-400 leading-relaxed">
              Remaining Quota: Gemini <span class="font-mono text-indigo-300 font-bold">${g}%</span> | Claude/3P <span class="font-mono text-purple-300 font-bold">${c}%</span>.
            </div>
          `;
          hintBox.classList.remove('hidden');
        }
      }
    }

    function openPlaygroundForAccount(accountId) {
      switchTab('playground');
      const sel = document.getElementById('playgroundAccountSelect');
      if (sel) {
        sel.value = accountId;
        onPlaygroundAccountChange();
      }
      const acc = (rawAccountsData || []).find(a => a.account_id === accountId);
      if (acc && acc.auth_method === 'gemini_web') {
        const isGuest = acc.is_guest || (acc.account_id && acc.account_id.startsWith('gw_guest'));
        const modelSel = document.getElementById('modelSelect');
        const targetM = isGuest ? 'gemini-2.0-flash-lite' : 'gemini-4-neon-web-high';
        if (modelSel) {
          modelSel.value = targetM;
          const activeM = document.getElementById('activeModelBadge');
          if (activeM) activeM.innerText = targetM;
        }
      }
      setTimeout(() => {
        document.getElementById('userInput')?.focus();
      }, 50);
    }

    function openPlaygroundForProvider(providerId) {
      switchTab('playground');
      const sel = document.getElementById('playgroundAccountSelect');
      if (sel) {
        sel.value = 'provider:' + providerId;
        onPlaygroundAccountChange();
      }
      setTimeout(() => {
        document.getElementById('userInput')?.focus();
      }, 50);
    }

    function closeTestResultModal() {
      document.getElementById('testResultModal')?.classList.add('hidden');
    }

    let activeEcosystem = 'google';
    let currentAuthMethod = 'google_oauth';
    let currentAddTab = 'oauth';
    let isStartingOAuth = false;

    const ECOSYSTEM_CONFIG = {
      google: {
        name: 'Google Ecosystem',
        badge: 'Google',
        badgeClass: 'text-indigo-300 bg-indigo-500/15 border-indigo-500/30',
        methods: [
          { id: 'google_oauth', name: 'Antigravity OAuth', icon: 'fa-solid fa-shield-halved', color: 'text-indigo-400' },
          { id: 'google_web', name: 'Gemini Web (HAR / Cookies)', icon: 'fa-solid fa-globe', color: 'text-teal-400' },
          { id: 'google_apikey', name: 'AI Studio Key', icon: 'fa-solid fa-key', color: 'text-amber-400' }
        ]
      },
      anthropic: {
        name: 'Anthropic Claude',
        badge: 'Claude',
        badgeClass: 'text-amber-300 bg-amber-500/15 border-amber-500/30',
        methods: [
          { id: 'anthropic_api', name: 'Anthropic API Key', icon: 'fa-solid fa-key', color: 'text-amber-400' }
        ]
      },
      openai: {
        name: 'OpenAI ChatGPT',
        badge: 'OpenAI',
        badgeClass: 'text-emerald-300 bg-emerald-500/15 border-emerald-500/30',
        methods: [
          { id: 'openai_api', name: 'OpenAI API Key', icon: 'fa-solid fa-key', color: 'text-emerald-400' },
          { id: 'openai_web', name: 'ChatGPT Web Session', icon: 'fa-solid fa-globe', color: 'text-teal-400' }
        ]
      },
      deepseek: {
        name: 'DeepSeek AI',
        badge: 'DeepSeek',
        badgeClass: 'text-cyan-300 bg-cyan-500/15 border-cyan-500/30',
        methods: [
          { id: 'deepseek_api', name: 'DeepSeek Direct API', icon: 'fa-solid fa-key', color: 'text-cyan-400' },
          { id: 'deepseek_web', name: 'DeepSeek Web Session', icon: 'fa-solid fa-globe', color: 'text-teal-400' }
        ]
      },
      ollama: {
        name: 'Local AI / Ollama',
        badge: 'Local AI',
        badgeClass: 'text-teal-300 bg-teal-500/15 border-teal-500/30',
        methods: [
          { id: 'ollama_local', name: 'Ollama (Localhost 11434)', icon: 'fa-solid fa-server', color: 'text-emerald-400' },
          { id: 'custom_local', name: 'LM Studio / LocalAI', icon: 'fa-solid fa-laptop-code', color: 'text-teal-400' }
        ]
      },
      gateways: {
        name: 'Cloud Gateways & Multi-Provider',
        badge: 'Gateways',
        badgeClass: 'text-purple-300 bg-purple-500/15 border-purple-500/30',
        methods: [
          { id: 'openrouter', name: 'OpenRouter', icon: 'fa-solid fa-route', color: 'text-indigo-400' },
          { id: 'groq', name: 'Groq Cloud', icon: 'fa-solid fa-bolt', color: 'text-amber-400' },
          { id: 'nvidia', name: 'NVIDIA NIM', icon: 'fa-solid fa-microchip', color: 'text-green-400' },
          { id: 'custom', name: 'Custom OpenAI-Compat', icon: 'fa-solid fa-sliders', color: 'text-cyan-400' }
        ]
      }
    };

    function selectEcosystem(ecoId, preferredMethod = null) {
      if (!ECOSYSTEM_CONFIG[ecoId]) ecoId = 'google';
      activeEcosystem = ecoId;

      // Update ecosystem buttons highlight
      const ecoKeys = ['google', 'anthropic', 'openai', 'deepseek', 'ollama', 'gateways'];
      const ecoBrandStyles = {
        google: 'bg-blue-600/25 border-blue-500/50 ring-blue-500/30 text-white',
        anthropic: 'bg-amber-600/25 border-amber-500/50 ring-amber-500/30 text-white',
        openai: 'bg-emerald-600/25 border-emerald-500/50 ring-emerald-500/30 text-white',
        deepseek: 'bg-cyan-600/25 border-cyan-500/50 ring-cyan-500/30 text-white',
        ollama: 'bg-teal-600/25 border-teal-500/50 ring-teal-500/30 text-white',
        gateways: 'bg-purple-600/25 border-purple-500/50 ring-purple-500/30 text-white'
      };

      ecoKeys.forEach(k => {
        const btn = document.getElementById(`ecoBtn-${k}`);
        if (!btn) return;
        if (k === ecoId) {
          const brandStyle = ecoBrandStyles[k] || 'bg-indigo-600/25 border-indigo-500/50 ring-indigo-500/30 text-white';
          btn.className = `eco-btn p-2 sm:p-2.5 rounded-2xl border flex flex-col items-center justify-center gap-1.5 transition text-center shadow-sm ring-1 ${brandStyle} active:scale-95`;
        } else {
          btn.className = 'eco-btn p-2 sm:p-2.5 rounded-2xl border flex flex-col items-center justify-center gap-1.5 transition text-center glass-well border-white/[0.08] text-slate-400 hover:text-white hover:border-white/[0.2] active:scale-95';
        }
      });

      // Update badge
      const badge = document.getElementById('activeEcosystemBadge');
      if (badge) {
        badge.innerText = ECOSYSTEM_CONFIG[ecoId].name;
        badge.className = `text-[10px] font-mono px-2 py-0.5 rounded border ${ECOSYSTEM_CONFIG[ecoId].badgeClass}`;
      }

      // Populate subMethodSelector
      const selector = document.getElementById('subMethodSelector');
      if (selector) {
        selector.innerHTML = '';
        const methods = ECOSYSTEM_CONFIG[ecoId].methods;
        methods.forEach(m => {
          const btn = document.createElement('button');
          btn.type = 'button';
          btn.id = `subBtn-${m.id}`;
          btn.className = 'sub-method-btn flex-1 py-1.5 px-2 rounded-lg font-semibold transition text-slate-400 hover:text-white flex items-center justify-center gap-1.5 whitespace-nowrap text-xs';
          btn.innerHTML = `<i class="${m.icon} ${m.color} text-[11px]"></i><span>${m.name}</span>`;
          btn.onclick = () => selectAuthMethod(m.id);
          selector.appendChild(btn);
        });
      }

      // Choose method
      const available = ECOSYSTEM_CONFIG[ecoId].methods.map(m => m.id);
      const targetMethod = (preferredMethod && available.includes(preferredMethod)) ? preferredMethod : available[0];
      selectAuthMethod(targetMethod);
    }

    function selectAuthMethod(methodId) {
      currentAuthMethod = methodId;

      // Update styling on sub-method buttons
      document.querySelectorAll('.sub-method-btn').forEach(btn => {
        btn.className = 'sub-method-btn flex-1 py-1.5 px-2 rounded-lg font-semibold transition text-slate-400 hover:text-white flex items-center justify-center gap-1.5 whitespace-nowrap text-xs';
      });
      const activeBtn = document.getElementById(`subBtn-${methodId}`);
      if (activeBtn) {
        let activeClass = 'bg-indigo-600 text-white shadow-sm';
        if (methodId.includes('web')) activeClass = 'bg-teal-600 text-white shadow-sm';
        else if (methodId.includes('apikey') || methodId.includes('groq') || methodId.includes('anthropic_api')) activeClass = 'bg-amber-600 text-white shadow-sm';
        else if (methodId.includes('openai') || methodId.includes('ollama')) activeClass = 'bg-emerald-600 text-white shadow-sm';
        else if (methodId.includes('deepseek') || methodId.includes('nvidia')) activeClass = 'bg-cyan-600 text-white shadow-sm';
        else if (methodId.includes('gateways') || methodId === 'custom') activeClass = 'bg-purple-600 text-white shadow-sm';
        activeBtn.className = `sub-method-btn flex-1 py-1.5 px-2 rounded-lg font-semibold transition ${activeClass} flex items-center justify-center gap-1.5 whitespace-nowrap text-xs`;
      }

      // Hide all forms
      const contentOAuth = document.getElementById('tabContentOAuth');
      const contentApiKey = document.getElementById('tabContentApiKey');
      const contentWeb = document.getElementById('tabContentWeb');
      const contentExternal = document.getElementById('tabContentExternal');
      [contentOAuth, contentApiKey, contentWeb, contentExternal].forEach(c => {
        if (c) c.classList.add('hidden');
      });

      const submitBtn = document.getElementById('submitAuthBtn');

      if (methodId === 'google_oauth') {
        currentAddTab = 'oauth';
        if (contentOAuth) contentOAuth.classList.remove('hidden');
        if (submitBtn) submitBtn.innerHTML = '<i class="fa-solid fa-check"></i><span>Add to Pool</span>';
        initOAuthFlow(false);
      } else if (methodId === 'google_apikey') {
        currentAddTab = 'apikey';
        if (contentApiKey) contentApiKey.classList.remove('hidden');
        if (submitBtn) submitBtn.innerHTML = '<i class="fa-solid fa-check"></i><span>Add to Pool</span>';
      } else if (methodId.includes('web')) {
        currentAddTab = 'web';
        if (contentWeb) contentWeb.classList.remove('hidden');
        if (submitBtn) submitBtn.innerHTML = '<i class="fa-solid fa-globe"></i><span>Connect Session</span>';

        const webTitle = document.getElementById('webModalTitle');
        const webBadge = document.getElementById('webModalBadge');
        const webDesc = document.getElementById('webModalDesc');
        const webExtra = document.getElementById('webBrowserExtraFields');
        const webName = document.getElementById('webNameInput');
        const webCookies = document.getElementById('webCookiesInput');
        const webHint = document.getElementById('webCookiesHint');

        if (methodId === 'google_web') {
          if (webTitle) webTitle.innerHTML = '<i class="fa-solid fa-globe mr-2 text-teal-400"></i> Gemini Web Session';
          if (webBadge) webBadge.innerText = 'Google Web';
          if (webDesc) webDesc.innerHTML = 'Connect an active browser session from <a href="https://gemini.google.com" target="_blank" class="text-teal-400 underline">gemini.google.com</a>, or choose <b>Zero-Auth Guest mode</b>:';
          if (webExtra) webExtra.classList.remove('hidden');
          if (webName) webName.placeholder = 'e.g. Gemini Web Personal or Gemini Guest';
          if (webCookies) webCookies.placeholder = 'Paste .har export JSON, or Cookie header (__Secure-1PSID=...; __Secure-1PSIDTS=...), or curl command here...';
          if (webHint) webHint.innerText = 'paste HAR JSON or Cookie: header';
          const geminiZeroAuth = document.getElementById('geminiZeroAuthHelperContainer');
          if (geminiZeroAuth) geminiZeroAuth.classList.remove('hidden');
        } else if (methodId === 'openai_web') {
          const geminiZeroAuth = document.getElementById('geminiZeroAuthHelperContainer');
          if (geminiZeroAuth) geminiZeroAuth.classList.add('hidden');
          if (webTitle) webTitle.innerHTML = '<i class="fa-solid fa-brain mr-2 text-emerald-400"></i> ChatGPT Web Session';
          if (webBadge) webBadge.innerText = 'ChatGPT Web';
          if (webDesc) webDesc.innerHTML = 'Connect an active browser session from <a href="https://chatgpt.com" target="_blank" class="text-emerald-400 underline">chatgpt.com</a>, or choose <b>Zero-Auth Guest mode</b>:';
          if (webExtra) webExtra.classList.add('hidden');
          if (webName) webName.placeholder = 'e.g. ChatGPT Web (Personal) or ChatGPT Zero-Auth';
          if (webCookies) webCookies.placeholder = 'Paste accessToken, session token, or chatgpt.com.har JSON here (or click Zero-Auth Guest)...';
          if (webHint) webHint.innerText = 'accessToken, .har, or zero-auth';
          const zeroAuthContainer = document.getElementById('chatgptZeroAuthHelperContainer');
          if (zeroAuthContainer) zeroAuthContainer.classList.remove('hidden');
          checkAndShowLocalHarOption('openai_web');
        } else if (methodId === 'deepseek_web') {
          const geminiZeroAuth = document.getElementById('geminiZeroAuthHelperContainer');
          if (geminiZeroAuth) geminiZeroAuth.classList.add('hidden');
          const zeroAuthContainer = document.getElementById('chatgptZeroAuthHelperContainer');
          if (zeroAuthContainer) zeroAuthContainer.classList.add('hidden');
          if (webTitle) webTitle.innerHTML = '<i class="fa-solid fa-atom mr-2 text-cyan-400"></i> DeepSeek Web Session';
          if (webBadge) webBadge.innerText = 'DeepSeek Web';
          if (webDesc) webDesc.innerHTML = 'Connect an active web session from <a href="https://chat.deepseek.com" target="_blank" class="text-cyan-400 underline">chat.deepseek.com</a>. Paste your <code class="font-mono text-cyan-300">userToken</code> or raw <code class="font-mono text-cyan-300">.har</code> export JSON:';
          if (webExtra) webExtra.classList.add('hidden');
          if (webName) webName.placeholder = 'e.g. DeepSeek Web (Personal)';
          if (webCookies) webCookies.placeholder = 'Paste userToken (BDW/...) or chat.deepseek.com.har export JSON here...';
          if (webHint) webHint.innerText = 'paste userToken or .har JSON';
          checkAndShowLocalHarOption('deepseek_web');
        }
        if (methodId !== 'deepseek_web' && methodId !== 'openai_web') {
          const harContainer = document.getElementById('localHarHelperContainer');
          if (harContainer) harContainer.classList.add('hidden');
          const zeroAuthContainer = document.getElementById('chatgptZeroAuthHelperContainer');
          if (zeroAuthContainer) zeroAuthContainer.classList.add('hidden');
        }
        if (methodId !== 'google_web') {
          const geminiZeroAuth = document.getElementById('geminiZeroAuthHelperContainer');
          if (geminiZeroAuth) geminiZeroAuth.classList.add('hidden');
        }
      } else {
        // API / Local / Gateway provider
        currentAddTab = 'external';
        if (contentExternal) contentExternal.classList.remove('hidden');
        if (submitBtn) submitBtn.innerHTML = '<i class="fa-solid fa-check"></i><span>Add to Pool</span>';

        let presetToApply = 'custom';
        if (methodId === 'anthropic_api') presetToApply = 'anthropic';
        else if (methodId === 'openai_api') presetToApply = 'openai';
        else if (methodId === 'deepseek_api') presetToApply = 'deepseek';
        else if (methodId === 'ollama_local') presetToApply = 'ollama';
        else if (methodId === 'custom_local') presetToApply = 'lmstudio';
        else if (methodId === 'openrouter') presetToApply = 'openrouter';
        else if (methodId === 'groq') presetToApply = 'groq';
        else if (methodId === 'nvidia') presetToApply = 'nvidia';
        applyProviderPreset(presetToApply);
      }
    }

    function clearOAuthFlowState() {
      currentOAuthState = null;
      currentOAuthVerifier = null;
      currentOAuthUrl = null;
      currentOAuthStartedAt = 0;
      currentOAuthGcpTos = false;
      try { sessionStorage.removeItem('agy_oauth_flow'); } catch (e) {}
    }

    function restoreOAuthFlowState() {
      if (currentOAuthState && currentOAuthVerifier && currentOAuthUrl) {
        if (Date.now() - currentOAuthStartedAt < 540000) return true;
        clearOAuthFlowState();
        return false;
      }
      try {
        const raw = sessionStorage.getItem('agy_oauth_flow');
        if (!raw) return false;
        const saved = JSON.parse(raw);
        if (saved && saved.state && saved.verifier && saved.url && (Date.now() - (saved.startedAt || 0) < 540000)) {
          currentOAuthState = saved.state;
          currentOAuthVerifier = saved.verifier;
          currentOAuthUrl = saved.url;
          currentOAuthStartedAt = saved.startedAt;
          currentOAuthGcpTos = Boolean(saved.isGcpTos);
          return true;
        }
        sessionStorage.removeItem('agy_oauth_flow');
      } catch (e) {}
      return false;
    }

    async function initOAuthFlow(forceNew = false) {
      if (isStartingOAuth) return;
      const isGcpTos = Boolean(document.getElementById('oauthGcpTosCheckbox')?.checked);
      const link = document.getElementById('oauthLoginLink');

      if (!forceNew && restoreOAuthFlowState() && currentOAuthGcpTos === isGcpTos) {
        if (link && currentOAuthUrl) {
          link.onclick = null;
          link.href = currentOAuthUrl;
          link.dataset.ready = 'true';
          link.innerHTML = '<i class="fa-solid fa-arrow-up-right-from-square mr-1.5"></i><span>Open Google OAuth Sign-In</span>';
          link.classList.remove('opacity-75', 'pointer-events-none');
        }
        return;
      }

      isStartingOAuth = true;
      if (link) {
        link.onclick = null;
        link.href = '#';
        link.dataset.ready = 'false';
        link.innerHTML = '<i class="fa-solid fa-spinner fa-spin mr-1.5"></i><span>Preparing OAuth link...</span>';
        link.classList.add('opacity-75', 'pointer-events-none');
      }
      try {
        const res = await fetch('/api/accounts/oauth/start?is_gcp_tos=' + (isGcpTos ? 'true' : 'false'), { method: 'POST' });
        if (!res.ok) throw new Error('HTTP ' + res.status);
        const data = await res.json();
        currentOAuthState = data.state;
        currentOAuthVerifier = data.code_verifier;
        currentOAuthUrl = data.auth_url;
        currentOAuthStartedAt = Date.now();
        currentOAuthGcpTos = isGcpTos;
        try {
          sessionStorage.setItem('agy_oauth_flow', JSON.stringify({
            state: currentOAuthState,
            verifier: currentOAuthVerifier,
            url: currentOAuthUrl,
            startedAt: currentOAuthStartedAt,
            isGcpTos: currentOAuthGcpTos,
          }));
        } catch (e) {}
        if (link) {
          link.href = data.auth_url;
          link.dataset.ready = 'true';
          link.innerHTML = '<i class="fa-solid fa-arrow-up-right-from-square mr-1.5"></i><span>Open Google OAuth Sign-In</span>';
          link.classList.remove('opacity-75', 'pointer-events-none');
        }
      } catch (e) {
        console.error('Failed to start OAuth:', e);
        clearOAuthFlowState();
        if (link) {
          link.href = '#';
          link.innerHTML = '<i class="fa-solid fa-triangle-exclamation mr-1.5 text-amber-400"></i><span>Retry Generating Link</span>';
          link.classList.remove('opacity-75', 'pointer-events-none');
          link.onclick = (ev) => { ev.preventDefault(); link.onclick = null; initOAuthFlow(true); };
        }
      } finally {
        isStartingOAuth = false;
      }
    }

    function switchAddTab(tab) {
      if (tab === 'oauth' || tab === 'google_oauth') {
        selectEcosystem('google', 'google_oauth');
      } else if (tab === 'apikey' || tab === 'google_apikey') {
        selectEcosystem('google', 'google_apikey');
      } else if (tab === 'web' || tab === 'google_web') {
        selectEcosystem('google', 'google_web');
      } else if (tab === 'openai_web' || tab === 'chatgpt_web') {
        selectEcosystem('openai', 'openai_web');
      } else if (tab === 'openai_api' || tab === 'openai' || tab === 'chatgpt') {
        selectEcosystem('openai', 'openai_api');
      } else if (tab === 'deepseek_web') {
        selectEcosystem('deepseek', 'deepseek_web');
      } else if (tab === 'deepseek_api' || tab === 'deepseek') {
        selectEcosystem('deepseek', 'deepseek_api');
      } else if (tab === 'anthropic_api' || tab === 'anthropic' || tab === 'claude') {
        selectEcosystem('anthropic', 'anthropic_api');
      } else if (tab === 'external' || tab === 'gateways') {
        selectEcosystem('gateways', 'openrouter');
      } else if (tab === 'ollama' || tab === 'local') {
        selectEcosystem('ollama', 'ollama_local');
      } else {
        selectEcosystem('google', 'google_oauth');
      }
    }

    function autoDetectAuthUser(val) {
      if (!val) return;
      const m = val.match(/\/u\/(\d+)(?:\/|$|\?)/) || val.match(/x-goog-authuser[\s:=]+(\d+)/i) || val.match(/authuser=(\d+)/i);
      if (m) {
        const idx = m[1];
        const uInput = document.getElementById('webAuthUserInput');
        if (uInput && uInput.value === '0') uInput.value = idx;
        const nameInput = document.getElementById('webNameInput');
        if (nameInput && (!nameInput.value || nameInput.value === 'Gemini Web')) {
          nameInput.value = `Gemini Web (u/${idx})`;
        }
      }
    }

    async function checkAndShowLocalHarOption(method = currentAuthMethod) {
      const container = document.getElementById('localHarHelperContainer');
      if (!container) return;
      const endpoint = method === 'openai_web' 
        ? '/api/accounts/chatgpt-web/detect-har' 
        : '/api/accounts/deepseek-web/detect-har';
      try {
        const res = await fetch(endpoint);
        if (res.ok) {
          const data = await res.json();
          if (data.found) {
            container.classList.remove('hidden');
            const previewEl = document.getElementById('localHarPathPreview');
            if (previewEl) previewEl.innerText = `${data.path} (${data.email || 'Token found'})`;
            window._detectedLocalHar = { ...data, method: method };
          } else {
            container.classList.add('hidden');
          }
        }
      } catch (e) {
        container.classList.add('hidden');
      }
    }

    function applyDetectedLocalHar() {
      if (window._detectedLocalHar) {
        const cookiesInput = document.getElementById('webCookiesInput');
        const nameInput = document.getElementById('webNameInput');
        if (cookiesInput) cookiesInput.value = window._detectedLocalHar.token;
        const isCgpt = window._detectedLocalHar.method === 'openai_web';
        if (nameInput) {
          nameInput.value = isCgpt 
            ? `ChatGPT Web (${window._detectedLocalHar.email || 'HAR'})`
            : `DeepSeek Web (${window._detectedLocalHar.email || 'HAR'})`;
        }
        showToast(`Auto-loaded ${isCgpt ? 'ChatGPT' : 'DeepSeek'} session from local HAR!`, 'success');
      }
    }

    async function enableGeminiZeroAuth() {
      const btn = document.getElementById('submitAuthBtn');
      if (btn) {
        btn.disabled = true;
        btn.innerHTML = '<i class="fa-solid fa-spinner fa-spin"></i> Connecting Guest...';
      }
      try {
        const res = await fetch('/api/accounts/gemini-web/add-guest', { method: 'POST' });
        if (!res.ok) {
          const errText = await res.text();
          throw new Error(errText);
        }
        const data = await res.json();
        showToast(data.message || 'Gemini Web Zero-Auth Guest session added to pool!', 'success');
        closeAddAccountModal();
        await loadAccounts();
        await loadModels();
      } catch (err) {
        showToast('Failed to add Gemini Web guest session: ' + err.message, 'error');
      } finally {
        if (btn) {
          btn.disabled = false;
          btn.innerHTML = '<i class="fa-solid fa-globe"></i><span>Connect Session</span>';
        }
      }
    }

    async function enableChatGPTZeroAuth() {
      const btn = document.getElementById('submitAuthBtn');
      if (btn) {
        btn.disabled = true;
        btn.innerHTML = '<i class="fa-solid fa-spinner fa-spin"></i> Connecting Guest...';
      }
      try {
        const res = await fetch('/api/accounts/chatgpt-web/add-guest', { method: 'POST' });
        if (!res.ok) {
          const errText = await res.text();
          let msg = errText;
          try { msg = JSON.parse(errText).detail || errText; } catch (_) {}
          throw new Error(msg);
        }
        const data = await res.json();
        showToast(data.message || 'ChatGPT Web Zero-Auth Guest session added to pool!', 'success');
        closeAddAccountModal();
        await loadAccounts();
        await loadModels();
      } catch (err) {
        showToast('Failed to add ChatGPT Web guest session: ' + err.message, 'error');
      } finally {
        if (btn) {
          btn.disabled = false;
          btn.innerHTML = '<i class="fa-solid fa-globe"></i><span>Connect Session</span>';
        }
      }
    }

    function handleHarFileUpload(input) {
      const file = input?.files?.[0];
      if (!file) return;
      const reader = new FileReader();
      reader.onload = function(e) {
        const content = e.target?.result;
        if (typeof content === 'string') {
          const cookiesInput = document.getElementById('webCookiesInput');
          if (cookiesInput) {
            cookiesInput.value = content;
            if (typeof autoDetectAuthUser === 'function') autoDetectAuthUser(content);
          }
          showToast(`Loaded ${file.name}. Click "Connect Session" to save.`, 'success');
        }
      };
      reader.readAsText(file);
      input.value = '';
    }

    async function openAddAccountModal(initialTab = 'oauth') {
      await _ensureModalsLoaded();
      const tab = initialTab || 'oauth';
      const hasValidOAuth = restoreOAuthFlowState();
      document.getElementById('authCodeInput').value = '';
      document.getElementById('apiKeyValueInput').value = '';
      document.getElementById('apiKeyLabelInput').value = '';
      if (document.getElementById('webNameInput')) document.getElementById('webNameInput').value = '';
      if (document.getElementById('webCookiesInput')) document.getElementById('webCookiesInput').value = '';
      if (document.getElementById('webAuthUserInput')) document.getElementById('webAuthUserInput').value = '0';
      if (document.getElementById('webForceNewCheckbox')) document.getElementById('webForceNewCheckbox').checked = false;
      if (document.getElementById('webCdpPortInput')) document.getElementById('webCdpPortInput').value = '9222';
      if (document.getElementById('oauthGcpTosCheckbox')) {
        document.getElementById('oauthGcpTosCheckbox').checked = hasValidOAuth ? currentOAuthGcpTos : false;
      }
      if (document.getElementById('provNameInput')) document.getElementById('provNameInput').value = '';
      if (document.getElementById('provIdInput')) document.getElementById('provIdInput').value = '';
      if (document.getElementById('provUrlInput')) document.getElementById('provUrlInput').value = '';
      if (document.getElementById('provKeyInput')) document.getElementById('provKeyInput').value = '';
      if (document.getElementById('provModelsInput')) document.getElementById('provModelsInput').value = '';

      switchAddTab(tab);
      document.getElementById('addAccountModal').classList.remove('hidden');
    }

    function closeAddAccountModal() {
      document.getElementById('addAccountModal').classList.add('hidden');
    }

    async function submitAddAccountModal() {
      if (currentAuthMethod === 'google_oauth') {
        // OAuth flow
        const rawCodeOrUrl = document.getElementById('authCodeInput').value.trim();
        if (!rawCodeOrUrl) {
          showToast('Please paste the authorization code or redirect URL.', 'error');
          return;
        }

        const btn = document.getElementById('submitAuthBtn');
        btn.disabled = true;
        btn.innerHTML = '<i class="fa-solid fa-spinner fa-spin"></i> Adding...';

        restoreOAuthFlowState();
        let codeToSend = rawCodeOrUrl;
        let stateToSend = currentOAuthState;
        try {
          if (rawCodeOrUrl.includes('?') || rawCodeOrUrl.includes('#') || rawCodeOrUrl.startsWith('http')) {
            const parsedUrl = new URL(rawCodeOrUrl.startsWith('http') ? rawCodeOrUrl : 'https://dummy.local/' + (rawCodeOrUrl.startsWith('?') ? '' : '?') + rawCodeOrUrl);
            const p = parsedUrl.searchParams;
            if (p.get('code')) codeToSend = p.get('code');
            if (p.get('state')) stateToSend = p.get('state');
          }
        } catch (e) {}

        try {
          const isGcpTos = Boolean(document.getElementById('oauthGcpTosCheckbox')?.checked);
          const res = await fetch('/api/accounts/oauth/callback', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              code: codeToSend,
              state: stateToSend,
              code_verifier: currentOAuthVerifier,
              is_gcp_tos: isGcpTos,
              proxy_url: document.getElementById("addProxyUrlInput").value.trim() || undefined,
            })
          });
          if (!res.ok) {
            let errText = await res.text();
            let msg = errText;
            try {
              const errObj = JSON.parse(errText);
              if (errObj.detail) {
                msg = typeof errObj.detail === 'string' ? errObj.detail : JSON.stringify(errObj.detail);
              }
            } catch (e) {}
            throw new Error(msg);
          }
          const data = await res.json();
          clearOAuthFlowState();
          showToast('Successfully added Google Account: ' + (data.email || data.account_id), 'success');
          closeAddAccountModal();
          await loadAccounts();
          await loadModels();
        } catch (err) {
          let displayErr = err.message;
          if (displayErr.includes('invalid_grant')) {
            let reason = '';
            try {
              const jsonMatch = displayErr.match(/\{[\s\S]*\}/);
              if (jsonMatch) {
                const parsed = JSON.parse(jsonMatch[0]);
                if (parsed.error_description) reason = ': ' + parsed.error_description;
              }
            } catch (e) {}
            displayErr = `Invalid or expired authorization grant (invalid_grant${reason}). Google authorization codes are single-use. A fresh sign-in link has been generated — please sign in again and paste the new code.`;
            initOAuthFlow(true);
          }
          showToast('Failed to add account: ' + displayErr, 'error');
        } finally {
          btn.disabled = false;
          btn.innerHTML = '<i class="fa-solid fa-check"></i> Add to Pool';
        }
        return;
      }

      if (currentAuthMethod === 'google_apikey') {
        const apiKey = document.getElementById('apiKeyValueInput').value.trim();
        const label = document.getElementById('apiKeyLabelInput').value.trim() || 'Gemini API Key';
        if (!apiKey) {
          showToast('Please enter your Gemini API Key.', 'error');
          return;
        }

        const btn = document.getElementById('submitAuthBtn');
        btn.disabled = true;
        btn.innerHTML = '<i class="fa-solid fa-spinner fa-spin"></i> Adding...';

        try {
          const res = await fetch('/api/accounts/apikey', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ api_key: apiKey, name: label, proxy_url: document.getElementById("addProxyUrlInput").value.trim() || undefined })
          });
          if (!res.ok) {
            const errText = await res.text();
            throw new Error(errText);
          }
          const data = await res.json();
          showToast('Successfully added API Key: ' + (data.name || data.email), 'success');
          closeAddAccountModal();
          await loadAccounts();
          await loadModels();
        } catch (err) {
          showToast('Failed to add API key: ' + err.message, 'error');
        } finally {
          btn.disabled = false;
          btn.innerHTML = '<i class="fa-solid fa-check"></i> Add to Pool';
        }
        return;
      }

      if (currentAuthMethod === 'google_web') {
        const name = document.getElementById('webNameInput').value.trim() || 'Gemini Web';
        const rawCookies = document.getElementById('webCookiesInput').value.trim();
        const cdpPort = parseInt(document.getElementById('webCdpPortInput').value, 10) || 9222;
        const authUser = parseInt(document.getElementById('webAuthUserInput')?.value || '0', 10) || 0;
        const forceNew = !!document.getElementById('webForceNewCheckbox')?.checked;

        const btn = document.getElementById('submitAuthBtn');
        btn.disabled = true;
        btn.innerHTML = '<i class="fa-solid fa-spinner fa-spin"></i> Connecting...';

        try {
          const res = await fetch('/api/accounts/gemini-web', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              name: name,
              cdp_port: cdpPort,
              raw_cookies: rawCookies || null,
              auth_user: authUser,
              force_new: forceNew,
              proxy_url: document.getElementById("addProxyUrlInput").value.trim() || undefined,
            })
          });
          if (!res.ok) {
            const errText = await res.text();
            throw new Error(errText);
          }
          const data = await res.json();
          showToast(data.message || 'Gemini Web session added to pool!', 'success');
          closeAddAccountModal();
          await loadAccounts();
          await loadModels();
        } catch (err) {
          showToast('Failed to add Gemini Web session: ' + err.message, 'error');
        } finally {
          btn.disabled = false;
          btn.innerHTML = '<i class="fa-solid fa-check"></i> Add to Pool';
        }
        return;
      }

      if (currentAuthMethod === 'deepseek_web') {
        const name = document.getElementById('webNameInput').value.trim() || 'DeepSeek Web';
        const rawData = document.getElementById('webCookiesInput').value.trim();
        const proxyUrl = document.getElementById('addProxyUrlInput')?.value.trim() || null;

        const btn = document.getElementById('submitAuthBtn');
        btn.disabled = true;
        btn.innerHTML = '<i class="fa-solid fa-spinner fa-spin"></i> Authenticating & Solving PoW...';

        try {
          const res = await fetch('/api/accounts/deepseek-web', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              name: name,
              user_token: rawData && !rawData.includes('{') ? rawData : null,
              raw_har: rawData && rawData.includes('{') ? rawData : (rawData ? rawData : null),
              proxy_url: proxyUrl,
            })
          });
          if (!res.ok) {
            const errText = await res.text();
            let msg = errText;
            try { msg = JSON.parse(errText).detail || errText; } catch(e){}
            throw new Error(msg);
          }
          const data = await res.json();
          showToast(data.message || 'DeepSeek Web session verified and added to pool!', 'success');
          closeAddAccountModal();
          await loadAccounts();
          await loadModels();
        } catch (err) {
          showToast('Failed to add DeepSeek Web session: ' + err.message, 'error');
        } finally {
          btn.disabled = false;
          btn.innerHTML = '<i class="fa-solid fa-check"></i> Add to Pool';
        }
        return;
      }

      if (currentAuthMethod === 'openai_web') {
        const name = document.getElementById('webNameInput').value.trim() || 'ChatGPT Web';
        const rawData = document.getElementById('webCookiesInput').value.trim();
        const proxyUrl = document.getElementById('addProxyUrlInput')?.value.trim() || null;

        const btn = document.getElementById('submitAuthBtn');
        btn.disabled = true;
        btn.innerHTML = '<i class="fa-solid fa-spinner fa-spin"></i> Authenticating & Solving Sentinel PoW...';

        try {
          const isGuest = !rawData || rawData.toLowerCase() === 'zero-auth' || rawData.toLowerCase() === 'guest';
          const res = await fetch('/api/accounts/chatgpt-web', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              name: name,
              access_token: isGuest ? null : (rawData && !rawData.includes('{') ? rawData : null),
              raw_har: isGuest ? null : (rawData && rawData.includes('{') ? rawData : (rawData ? rawData : null)),
              proxy_url: proxyUrl,
              is_guest: isGuest,
            })
          });
          if (!res.ok) {
            const errText = await res.text();
            let msg = errText;
            try { msg = JSON.parse(errText).detail || errText; } catch(e){}
            throw new Error(msg);
          }
          const data = await res.json();
          showToast(data.message || 'ChatGPT Web session verified and added to pool!', 'success');
          closeAddAccountModal();
          await loadAccounts();
          await loadModels();
        } catch (err) {
          showToast('Failed to add ChatGPT Web session: ' + err.message, 'error');
        } finally {
          btn.disabled = false;
          btn.innerHTML = '<i class="fa-solid fa-check"></i> Add to Pool';
        }
        return;
      }

      if (currentAuthMethod.endsWith('_web')) {
        const name = document.getElementById('webNameInput').value.trim() || 'Web Session';
        const rawCookies = document.getElementById('webCookiesInput').value.trim();
        if (!rawCookies) {
          showToast('Please paste your session cookies or token.', 'error');
          return;
        }
        showToast(`Web session credentials for "${name}" registered! Direct web adapter integration in progress.`, 'success');
        closeAddAccountModal();
        return;
      }

      // External LLM Providers & Gateways
      const id = document.getElementById('provIdInput').value.trim();
      const name = document.getElementById('provNameInput').value.trim() || id;
      const baseUrl = document.getElementById('provUrlInput').value.trim();
      const apiKey = document.getElementById('provKeyInput').value.trim() || null;
      const modelsStr = document.getElementById('provModelsInput').value.trim();
      const proxyUrl = document.getElementById('addProxyUrlInput').value.trim() || null;

      if (!id) {
        showToast('Please enter a Provider ID (e.g. "ollama", "openrouter", "deepseek", "anthropic").', 'error');
        return;
      }
      if (!baseUrl) {
        showToast('Please enter a Base URL (e.g. "http://localhost:11434/v1").', 'error');
        return;
      }

      const modelsList = modelsStr ? modelsStr.split(',').map(m => m.trim()).filter(Boolean).map(m => {
        return { id: m, name: m, supports_thinking: m.includes('r1') || m.includes('reason') || m.includes('o3') };
      }) : [];

      const btn = document.getElementById('submitAuthBtn');
      btn.disabled = true;
      btn.innerHTML = '<i class="fa-solid fa-spinner fa-spin"></i> Saving...';

      try {
        const providerType = resolveExternalProviderType(id, currentAuthMethod);
        const res = await fetch('/api/providers', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            id: id,
            name: name,
            provider_type: providerType,
            base_url: baseUrl,
            api_key: apiKey,
            proxy_url: proxyUrl,
            enabled: true,
            models: modelsList,
            create_new: true
          })
        });
        if (!res.ok) {
          const errData = await safeReadJsonResponse(res);
          throw new Error(errData.detail || errData.error || `HTTP ${res.status}`);
        }
        showToast(`Successfully configured provider "${name}"!`, 'success');
        closeAddAccountModal();
        await loadAccounts();
        await loadModels();
      } catch (err) {
        showToast('Failed to save provider: ' + err.message, 'error');
      } finally {
        btn.disabled = false;
        btn.innerHTML = '<i class="fa-solid fa-check"></i><span>Add to Pool</span>';
      }
    }

    async function testAccount(accountId) {
      const modal = document.getElementById('testResultModal');
      const body = document.getElementById('testModalBody');
      const pgBtn = document.getElementById('testModalPlaygroundBtn');
      if (!modal || !body) {
        showToast('Diagnostic modal element not found', 'error');
        return;
      }

      modal.classList.remove('hidden');
      body.innerHTML = `
        <div class="p-6 text-center space-y-3">
          <i class="fa-solid fa-circle-notch fa-spin text-teal-400 text-2xl"></i>
          <p class="text-slate-300 font-medium">Testing connectivity & credentials...</p>
          <p class="text-slate-500 text-[11px] font-mono">Target: ${escapeHtml(accountId)}</p>
        </div>
      `;

      if (pgBtn) {
        pgBtn.onclick = () => {
          closeTestResultModal();
          openPlaygroundForAccount(accountId);
        };
      }

      try {
        const res = await fetch(`/api/accounts/${encodeURIComponent(accountId)}/test`, { method: 'POST' });
        const data = await safeReadJsonResponse(res);
        const acc = (rawAccountsData || []).find(a => a.account_id === accountId) || {};
        const authMethod = data.auth_method || acc.auth_method || 'oauth';
        const latency = data.latency_ms !== undefined ? `${data.latency_ms} ms` : 'N/A';
        const accName = data.name || acc.name || data.email || acc.email || accountId;

        if (res.ok && data.ok) {
          let extraHtml = '';
          if (authMethod === 'gemini_web') {
            const cookiesCount = data.details?.cookies_count ?? acc.cookies_count ?? 0;
            const hasAtToken = data.details?.has_at_token ?? acc.has_at_token ?? false;
            extraHtml = `
              <div class="grid grid-cols-2 gap-2 text-slate-300 pt-1">
                <div class="p-2 rounded-xl bg-slate-900 border border-slate-800">
                  <span class="text-[10px] text-slate-500 uppercase font-mono block">Cookies Detected</span>
                  <span class="font-mono text-emerald-400 font-bold text-sm">${escapeHtml(cookiesCount)} active</span>
                </div>
                <div class="p-2 rounded-xl bg-slate-900 border border-slate-800">
                  <span class="text-[10px] text-slate-500 uppercase font-mono block">AT Security Token</span>
                  <span class="font-mono ${hasAtToken ? 'text-teal-300' : 'text-slate-400'} font-bold text-sm">${hasAtToken ? 'Verified' : 'Ready'}</span>
                </div>
              </div>
              <p class="text-[11px] text-teal-300/90 bg-teal-500/10 border border-teal-500/20 p-2.5 rounded-xl">
                ✨ Gemini Web session is healthy and verified!
              </p>
            `;
          } else if (authMethod === 'api_key') {
            extraHtml = `
              <p class="text-[11px] text-amber-300/90 bg-amber-500/10 border border-amber-500/20 p-2.5 rounded-xl">
                🔑 API Key verified with Google AI Studio. Model list successfully queried.
              </p>
            `;
          } else {
            extraHtml = `
              <p class="text-[11px] text-indigo-300/90 bg-indigo-500/10 border border-indigo-500/20 p-2.5 rounded-xl">
                🛡️ Antigravity token verified. Service usage and quotas ready.
              </p>
            `;
          }

          body.innerHTML = `
            <div class="p-3 rounded-xl bg-emerald-500/15 border border-emerald-500/30 flex items-start space-x-2.5">
              <i class="fa-solid fa-circle-check text-emerald-400 text-base mt-0.5 shrink-0"></i>
              <div>
                <h4 class="text-xs font-bold text-emerald-300">Connection Successful</h4>
                <p class="text-[11px] text-slate-300 mt-0.5">${escapeHtml(data.message || 'Account is valid and responsive.')}</p>
              </div>
            </div>

            <div class="space-y-1.5 p-3 rounded-xl bg-slate-900 border border-slate-800 text-[11px]">
              <div class="flex justify-between items-center text-slate-400">
                <span>Account:</span>
                <span class="font-mono text-white font-semibold truncate max-w-[200px]">${escapeHtml(accName)}</span>
              </div>
              <div class="flex justify-between items-center text-slate-400">
                <span>Type:</span>
                <span class="font-mono text-slate-200 uppercase text-[10px] px-1.5 py-0.5 rounded bg-slate-800">${escapeHtml(authMethod)}</span>
              </div>
              <div class="flex justify-between items-center text-slate-400">
                <span>Response Latency:</span>
                <span class="font-mono text-emerald-400 font-bold">${escapeHtml(latency)}</span>
              </div>
            </div>

            ${extraHtml}
          `;
        } else {
          let helpText = 'Check network connectivity and credentials.';
          if (authMethod === 'gemini_web') {
            helpText = 'Ensure Chrome is running with <code class="font-mono text-teal-300">--remote-debugging-port=' + escapeHtml(acc.cdp_port || 9222) + '</code> and signed in to <a href="https://gemini.google.com" target="_blank" class="underline text-teal-400">gemini.google.com</a>, or paste fresh cookies in the Edit modal.';
          } else if (authMethod === 'api_key') {
            helpText = 'Your AI Studio API Key may be disabled, deleted, or quota exhausted. Generate a fresh key at <a href="https://aistudio.google.com/app/apikey" target="_blank" class="underline text-amber-400">aistudio.google.com</a>.';
          } else {
            helpText = 'Try re-authenticating with Google via OAuth, or verify your Google Cloud project permissions.';
          }

          body.innerHTML = `
            <div class="p-3 rounded-xl bg-red-500/15 border border-red-500/30 flex items-start space-x-2.5">
              <i class="fa-solid fa-circle-xmark text-red-400 text-base mt-0.5 shrink-0"></i>
              <div>
                <h4 class="text-xs font-bold text-red-300">Connection Test Failed</h4>
                <p class="text-[11px] text-red-200 mt-0.5">${escapeHtml(data.error || data.detail || res.statusText || 'Unknown error occurred during test.')}</p>
              </div>
            </div>

            <div class="p-3 rounded-xl bg-slate-900 border border-slate-800 text-[11px] space-y-1.5">
              <div class="flex justify-between items-center text-slate-400">
                <span>Account:</span>
                <span class="font-mono text-white font-semibold truncate max-w-[200px]">${escapeHtml(accName)}</span>
              </div>
              <div class="flex justify-between items-center text-slate-400">
                <span>Type:</span>
                <span class="font-mono text-slate-200 uppercase text-[10px] px-1.5 py-0.5 rounded bg-slate-800">${escapeHtml(authMethod)}</span>
              </div>
              <div class="flex justify-between items-center text-slate-400">
                <span>Latency:</span>
                <span class="font-mono text-red-400">${escapeHtml(latency)}</span>
              </div>
            </div>

            <div class="text-[11px] text-slate-400 bg-slate-900/60 border border-slate-800 p-2.5 rounded-xl space-y-1">
              <div class="text-slate-300 font-semibold flex items-center gap-1">
                <i class="fa-solid fa-wrench text-amber-400 text-[10px]"></i> Suggested Solution:
              </div>
              <div class="text-slate-400 text-[11px] leading-relaxed">${helpText}</div>
            </div>
          `;
        }
        await loadAccounts(true);
      } catch (err) {
        body.innerHTML = `
          <div class="p-3 rounded-xl bg-red-500/15 border border-red-500/30 text-red-300 text-xs space-y-1">
            <h4 class="font-bold">Client / Network Error</h4>
            <p>${escapeHtml(err.message || err)}</p>
          </div>
        `;
      }
    }

    async function refreshWebCookies(accountId) {
      try {
        const res = await fetch(`/api/accounts/${encodeURIComponent(accountId)}/gemini-web/refresh-cookies`, { method: 'POST' });
        const data = await res.json();
        if (data.status === 'ok') {
          showToast(`Cookies refreshed via CDP! Found ${data.cookies_count || 0} cookies. AT Token: ${data.has_at_token ? 'Active' : 'Ready'}`, 'success');
        } else {
          showToast(`Could not extract cookies from CDP at port ${data.cdp_port || 9222}. Ensure Chrome is running with --remote-debugging-port=${data.cdp_port || 9222}.`, 'error');
        }
        await loadAccounts();
      } catch (err) {
        showToast('Error syncing CDP cookies: ' + (err.message || err), 'error');
      }
    }

    async function refreshProviderCdp(providerId, cdpPort = 9222) {
      showToast(`Syncing session for ${providerId} from Browser/CDP...`, 'info');
      try {
        const res = await fetch(`/api/providers/${encodeURIComponent(providerId)}/refresh-cdp?cdp_port=${cdpPort}`, { method: 'POST' });
        const data = await res.json();
        if (data.status === 'ok') {
          showToast(`Synced ${data.provider_name || providerId}! ${data.email ? 'Account: ' + data.email : ''}`, 'success');
          await loadAccounts(true);
          await loadModels();
        } else {
          showToast(`Sync error: ${data.detail || data.error || 'Failed to extract session from Browser or CDP'}`, 'error');
        }
      } catch (err) {
        showToast('Error syncing session: ' + (err.message || err), 'error');
      }
    }

    async function autoDetectFromCdpModal() {
      const cdpPort = parseInt(document.getElementById('webCdpPortInput')?.value || '9222', 10);
      showToast(`Detecting session from Browser / CDP port ${cdpPort}...`, 'info');
      try {
        if (currentAuthMethod === 'openai_web') {
          const res = await fetch(`/api/providers/chatgpt-web/refresh-cdp?cdp_port=${cdpPort}`, { method: 'POST' });
          const data = await res.json();
          if (data.status === 'ok') {
            showToast(`Auto-detected ChatGPT session from browser! ${data.email || ''}`, 'success');
            const tok = data.details?.token || '';
            if (tok) document.getElementById('webCookiesInput').value = tok;
            if (data.email) document.getElementById('webNameInput').value = `ChatGPT Web (${data.email})`;
          } else {
            showToast(`Sync error: ${data.detail || data.error}`, 'error');
          }
        } else if (currentAuthMethod === 'deepseek_web') {
          const res = await fetch(`/api/providers/deepseek-web/refresh-cdp?cdp_port=${cdpPort}`, { method: 'POST' });
          const data = await res.json();
          if (data.status === 'ok') {
            showToast(`Auto-detected DeepSeek token from browser! ${data.email || ''}`, 'success');
            const tok = data.details?.token || '';
            if (tok) document.getElementById('webCookiesInput').value = tok;
            const ident = data.email || data.details?.username;
            if (ident) document.getElementById('webNameInput').value = `DeepSeek Web (${ident})`;
          } else {
            showToast(`Sync error: ${data.detail || data.error}`, 'error');
          }
        } else {
          showToast(`Submitting auto-extracts session from active Browser profile!`, 'info');
        }
      } catch (err) {
        showToast('Auto-detect failed: ' + err.message, 'error');
      }
    }

    async function toggleAccount(accId, newState) {
      try {
        const res = await fetch(`/api/accounts/${encodeURIComponent(accId)}/toggle`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ enabled: newState })
        });
        if (!res.ok) throw new Error(await res.text());
        showToast(`Account ${newState ? 'enabled' : 'paused'}`, 'success');
        await loadAccounts();
        await loadModels();
      } catch (err) {
        showToast('Toggle failed: ' + err.message, 'error');
      }
    }

    async function toggleAllAccounts(newState) {
      try {
        const res = await fetch('/api/accounts/toggle_all', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ enabled: newState })
        });
        if (!res.ok) throw new Error(await res.text());
        showToast(`All accounts ${newState ? 'enabled' : 'paused'}`, 'success');
        await loadAccounts();
        await loadModels();
      } catch (err) {
        showToast('Toggle all failed: ' + err.message, 'error');
      }
    }

    async function resetAccountStats(accId) {
      try {
        const res = await fetch(`/api/accounts/${encodeURIComponent(accId)}/reset-stats`, {
          method: 'POST'
        });
        if (!res.ok) throw new Error(await res.text());
        showToast('Session stats reset to 0 / standby', 'info');
        await loadAccounts();
      } catch (err) {
        showToast('Reset stats failed: ' + (err.message || err), 'error');
      }
    }

    async function resetAllStats() {
      try {
        const res = await fetch('/api/accounts/reset_all_stats', {
          method: 'POST'
        });
        if (!res.ok) throw new Error(await res.text());
        showToast('All session stats reset to 0 / standby', 'info');
        await loadAccounts();
      } catch (err) {
        showToast('Reset stats failed: ' + (err.message || err), 'error');
      }
    }

    async function deleteAccount(accId) {
      if (!confirm('Remove this account from the pool?')) return;
      try {
        const res = await fetch(`/api/accounts/${encodeURIComponent(accId)}`, { method: 'DELETE' });
        if (res.ok) {
          selectedBatchAccountIds.delete(accId);
          showToast('Account removed from pool', 'success');
        } else {
          const err = await safeReadJsonResponse(res);
          showToast(err.detail || err.error || 'Failed to remove account', 'error');
        }
        await loadAccounts();
        await loadModels();
      } catch (e) {
        showToast('Failed to remove account: ' + e.message, 'error');
      }
    }

    async function refreshAllAccounts() {
      const icon = document.getElementById('refreshIcon');
      if (icon) icon.classList.add('animate-spin');
      try {
        const res = await fetch('/api/accounts/refresh_all', { method: 'POST' });
        if (!res.ok) {
          const err = await safeReadJsonResponse(res);
          throw new Error(err.detail || err.error || `HTTP ${res.status}`);
        }
        await loadAccounts();
        await loadModels();
        showToast('All accounts and models refreshed', 'success');
      } catch (err) {
        showToast('Refresh failed: ' + err.message, 'error');
      } finally {
        if (icon) icon.classList.remove('animate-spin');
      }
    }

    function clearChat() {
      messagesHistory = [];
      document.getElementById('chatContainer').innerHTML = `
        <div class="text-center py-16 text-slate-500">
          <div class="w-12 h-12 mx-auto rounded-full bg-slate-800 flex items-center justify-center text-slate-400 mb-3">
            <i class="fa-solid fa-wand-magic-sparkles text-xl"></i>
          </div>
          <p class="text-sm font-medium">Chat cleared. Ready for new questions.</p>
        </div>
      `;
      document.getElementById('tokenUsageBadge').innerText = '';
    }

    let playgroundMode = 'text';
    let playgroundAttachedImageDataUrl = null;
    let playgroundAttachedImageName = '';
    let _pgAbortController = null;
    let _pgFocusMode = false;

    const PG_SYSTEM_PRESETS = {
      coding: 'You are an expert software engineer. Provide clean, minimal, production-ready code with brief explanations.',
      concise: 'Respond concisely and directly. Prefer bullet points and skip filler.',
      clear: '',
    };

    function applySystemPreset(key) {
      const el = document.getElementById('systemPrompt');
      if (!el || !(key in PG_SYSTEM_PRESETS)) return;
      el.value = PG_SYSTEM_PRESETS[key];
      savePlaygroundPrefs();
    }

    function savePlaygroundPrefs() {
      try {
        const sp = document.getElementById('systemPrompt')?.value ?? '';
        const t = document.getElementById('tempSlider')?.value ?? '0.7';
        const m = document.getElementById('maxTokens')?.value ?? '2048';
        const s = Boolean(document.getElementById('streamToggle')?.checked);
        localStorage.setItem('agy.pgPrefs', JSON.stringify({ sp, t, m, s }));
        const st = document.getElementById('pgStreamStatus');
        if (st) st.textContent = s ? 'SSE enabled' : 'Single JSON';
      } catch (e) {}
    }

    (function _loadPlaygroundPrefs() {
      try {
        const raw = localStorage.getItem('agy.pgPrefs');
        if (!raw) return;
        const p = JSON.parse(raw);
        if (typeof p.sp === 'string') { const el = document.getElementById('systemPrompt'); if (el) el.value = p.sp; }
        if (p.t !== undefined) {
          const sl = document.getElementById('tempSlider'); if (sl) sl.value = p.t;
          const tv = document.getElementById('tempVal'); if (tv) tv.innerText = p.t;
        }
        if (p.m !== undefined) { const mt = document.getElementById('maxTokens'); if (mt) mt.value = p.m; }
        if (typeof p.s === 'boolean') {
          const sc = document.getElementById('streamToggle'); if (sc) sc.checked = p.s;
          const st = document.getElementById('pgStreamStatus'); if (st) st.textContent = p.s ? 'SSE enabled' : 'Single JSON';
        }
      } catch (e) {}
    })();

    function togglePlaygroundFocus() {
      _pgFocusMode = !_pgFocusMode;
      const ctrl = document.getElementById('playgroundControlsCol');
      const chat = document.getElementById('playgroundChatCol');
      const icon = document.getElementById('pgFocusIcon');
      if (ctrl && chat) {
        if (_pgFocusMode) {
          ctrl.classList.add('lg:hidden');
          chat.classList.remove('lg:col-span-2');
          chat.classList.add('lg:col-span-3');
          if (icon) icon.className = 'fa-solid fa-compress text-[10px]';
        } else {
          ctrl.classList.remove('lg:hidden');
          chat.classList.remove('lg:col-span-3');
          chat.classList.add('lg:col-span-2');
          if (icon) icon.className = 'fa-solid fa-expand text-[10px]';
        }
      }
    }

    function useStarterPrompt(text) {
      const el = document.getElementById('userInput');
      if (!el) return;
      el.value = text;
      el.focus();
    }

    function copyLastAssistantMessage() {
      for (let i = messagesHistory.length - 1; i >= 0; i--) {
        if (messagesHistory[i].role === 'assistant') {
          const content = messagesHistory[i].content;
          if (typeof content === 'string' && content) {
            copyToClipboard(content);
            showToast('Last response copied!', 'success');
            return;
          }
        }
      }
      showToast('No assistant response to copy yet.', 'info');
    }

    function exportChatMarkdown() {
      if (!messagesHistory.length) {
        showToast('Chat is empty.', 'info');
        return;
      }
      const model = document.getElementById('modelSelect')?.value || 'unknown';
      const lines = [`# Antigravity Playground Chat`, ``, `- **Model:** \`${model}\``, `- **Exported:** ${new Date().toISOString()}`, ``];
      messagesHistory.forEach((m) => {
        const title = m.role === 'user' ? '## User' : '## Assistant';
        const body = Array.isArray(m.content)
          ? m.content.map(c => c.type === 'text' ? c.text : `[Image attached]`).join('\n\n')
          : String(m.content || '');
        lines.push(title, '', body, '');
      });
      const blob = new Blob([lines.join('\n')], { type: 'text/markdown;charset=utf-8' });
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = `agy-chat-${Date.now()}.md`;
      a.click();
      URL.revokeObjectURL(url);
      showToast('Exported chat to Markdown.', 'success');
    }

    function _attachPlaygroundImageFile(file) {
      if (!file || !file.type || !file.type.startsWith('image/')) return;
      const reader = new FileReader();
      reader.onload = () => {
        playgroundAttachedImageDataUrl = reader.result;
        playgroundAttachedImageName = file.name || 'pasted-image.png';
        const bar = document.getElementById('playgroundImagePreviewBar');
        const thumb = document.getElementById('playgroundImagePreviewThumb');
        const nameEl = document.getElementById('playgroundImagePreviewName');
        if (thumb) thumb.src = reader.result;
        if (nameEl) nameEl.textContent = playgroundAttachedImageName;
        if (bar) bar.classList.remove('hidden');
        if (playgroundMode === 'text') setPlaygroundMode('vision');
        showToast(`Attached ${playgroundAttachedImageName}`, 'info');
      };
      reader.readAsDataURL(file);
    }

    function handlePlaygroundPaste(event) {
      const items = event.clipboardData?.items || [];
      for (const item of items) {
        if (item.type && item.type.startsWith('image/')) {
          const f = item.getAsFile();
          if (f) {
            event.preventDefault();
            _attachPlaygroundImageFile(f);
            return;
          }
        }
      }
    }

    function handlePlaygroundDrop(event) {
      event.preventDefault();
      event.currentTarget?.classList.remove('border-indigo-400');
      const f = event.dataTransfer?.files?.[0];
      if (f && f.type && f.type.startsWith('image/')) {
        _attachPlaygroundImageFile(f);
      }
    }

    function stopPlaygroundGeneration() {
      if (_pgAbortController) {
        try { _pgAbortController.abort(); } catch (e) {}
      }
    }

    function setPlaygroundMode(mode) {
      playgroundMode = mode;
      const modes = {
        text: document.getElementById('pgModeText'),
        vision: document.getElementById('pgModeVision'),
        image: document.getElementById('pgModeImage'),
      };
      Object.entries(modes).forEach(([k, btn]) => {
        if (!btn) return;
        if (k === mode) {
          btn.className = 'px-2.5 py-1 rounded-lg bg-indigo-500/30 text-indigo-200 font-medium transition flex items-center gap-1.5';
        } else {
          btn.className = 'px-2.5 py-1 rounded-lg text-slate-400 hover:text-slate-200 font-medium transition flex items-center gap-1.5';
        }
      });
      const input = document.getElementById('userInput');
      if (input) {
        if (mode === 'vision') {
          input.placeholder = 'Attach an image and ask what is on it (Enter to send)...';
          if (!playgroundAttachedImageDataUrl) {
            document.getElementById('playgroundImageInput')?.click();
          }
        } else if (mode === 'image') {
          input.placeholder = 'Describe the image or animated GIF to generate (e.g. "Generate a neon cyberpunk cat")...';
        } else {
          input.placeholder = 'Ask anything or request code (Enter to send, Shift+Enter for newline)...';
        }
      }
    }

    function handlePlaygroundImageSelect(event) {
      const file = event?.target?.files?.[0];
      if (!file) return;
      const reader = new FileReader();
      reader.onload = () => {
        playgroundAttachedImageDataUrl = reader.result;
        playgroundAttachedImageName = file.name || 'image';
        const bar = document.getElementById('playgroundImagePreviewBar');
        const thumb = document.getElementById('playgroundImagePreviewThumb');
        const nameEl = document.getElementById('playgroundImagePreviewName');
        if (thumb) thumb.src = playgroundAttachedImageDataUrl;
        if (nameEl) nameEl.innerText = `${playgroundAttachedImageName} (${Math.round(file.size / 1024)} KB)`;
        if (bar) bar.classList.remove('hidden');
        if (playgroundMode === 'text') setPlaygroundMode('vision');
      };
      reader.readAsDataURL(file);
    }

    function clearPlaygroundImage() {
      playgroundAttachedImageDataUrl = null;
      playgroundAttachedImageName = '';
      const bar = document.getElementById('playgroundImagePreviewBar');
      const input = document.getElementById('playgroundImageInput');
      if (bar) bar.classList.add('hidden');
      if (input) input.value = '';
    }

    function enhancePlaygroundImages(container) {
      if (!container) return;
      const imgs = container.querySelectorAll('img');
      imgs.forEach((img, idx) => {
        if (img.dataset.agyDownloadBound) return;
        img.dataset.agyDownloadBound = '1';
        img.classList.add('max-w-full', 'max-h-[420px]', 'rounded-xl', 'border', 'border-white/10', 'my-2', 'shadow-lg');
        const src = img.getAttribute('src') || '';
        let ext = 'png';
        if (src.startsWith('data:image/gif') || src.toLowerCase().includes('.gif')) ext = 'gif';
        else if (src.startsWith('data:image/jpeg') || src.toLowerCase().includes('.jpg')) ext = 'jpg';
        else if (src.startsWith('data:image/webp') || src.toLowerCase().includes('.webp')) ext = 'webp';
        const dlBtn = document.createElement('a');
        dlBtn.href = src;
        dlBtn.download = `generated_${Date.now()}_${idx + 1}.${ext}`;
        dlBtn.target = '_blank';
        dlBtn.rel = 'noopener noreferrer';
        dlBtn.className = 'inline-flex items-center gap-1.5 mt-1 mb-2 px-3 py-1.5 rounded-lg bg-emerald-500/20 hover:bg-emerald-500/30 border border-emerald-500/40 text-emerald-200 text-xs font-medium transition';
        dlBtn.innerHTML = `<i class="fa-solid fa-download text-[11px]"></i><span>Download ${ext.toUpperCase()}</span>`;
        img.insertAdjacentElement('afterend', dlBtn);
      });
    }

    async function sendMessage(e) {
      if (e) e.preventDefault();
      if (isGenerating) return;

      const input = document.getElementById('userInput');
      const text = input.value.trim();
      if (!text && !playgroundAttachedImageDataUrl) return;

      input.value = '';

      const chatContainerEl = document.getElementById('chatContainer');
      if (messagesHistory.length === 0 && chatContainerEl) {
        chatContainerEl.innerHTML = '';
      }

      // Add user message (tracked for rollback on request failure)
      const userTurnIndex = messagesHistory.length;
      const attachedImg = playgroundAttachedImageDataUrl;
      const attachedName = playgroundAttachedImageName;
      if (attachedImg) {
        const promptText = text || 'Describe this image.';
        messagesHistory.push({
          role: 'user',
          content: [
            { type: 'text', text: promptText },
            { type: 'image_url', image_url: { url: attachedImg } }
          ]
        });
        appendMessageUI('user', `${promptText}\n\n![${attachedName}](${attachedImg})`);
        clearPlaygroundImage();
      } else {
        messagesHistory.push({ role: 'user', content: text });
        appendMessageUI('user', text);
      }

      const rollbackUserTurn = () => {
        if (messagesHistory.length > userTurnIndex) {
          messagesHistory.splice(userTurnIndex);
        }
      };

      // Prepare assistant bubble
      const model = document.getElementById('modelSelect').value;
      const assistantBubble = appendMessageUI('assistant', '', model);
      const contentElem = assistantBubble.querySelector('.msg-content');
      const thoughtElem = assistantBubble.querySelector('.msg-thought');
      const thoughtContentElem = assistantBubble.querySelector('.thought-content');
      const thoughtTimeElem = assistantBubble.querySelector('.thought-time');
      const thoughtIconElem = assistantBubble.querySelector('.thought-icon');
      const msgStatsElem = assistantBubble.querySelector('.msg-stats');

      const system = document.getElementById('systemPrompt').value.trim();
      const parsedTemp = parseFloat(document.getElementById('tempSlider')?.value ?? '0.7');
      const temperature = Number.isFinite(parsedTemp) ? parsedTemp : 0.7;
      const parsedMaxTokens = parseInt(document.getElementById('maxTokens')?.value ?? '', 10);
      const maxTokens = Number.isFinite(parsedMaxTokens) && parsedMaxTokens > 0 ? parsedMaxTokens : 4096;
      const stream = document.getElementById('streamToggle').checked;

      const reqMessages = [];
      if (system) {
        reqMessages.push({ role: 'system', content: system });
      }
      reqMessages.push(...messagesHistory);

      isGenerating = true;
      _pgAbortController = new AbortController();
      document.getElementById('sendBtn').classList.add('hidden');
      document.getElementById('stopGenBtn')?.classList.remove('hidden');

      let fullText = '';
      let fullThought = '';
      let reqStartTime = Date.now();
      let thinkStartTime = reqStartTime;
      let hasFinishedThinking = false;
      let renderRafId = null;

      const targetAcc = document.getElementById('playgroundAccountSelect')?.value || '';
      const reqHeaders = { 'Content-Type': 'application/json' };
      const savedApiKey = (localStorage.getItem('agy_proxy_api_key') || '').trim();
      if (savedApiKey) {
        reqHeaders['Authorization'] = `Bearer ${savedApiKey}`;
      }
      if (targetAcc) {
        reqHeaders['x-account-id'] = targetAcc;
      }
      const reqPayload = {
        model: model,
        messages: reqMessages,
        temperature: temperature,
        max_tokens: maxTokens,
        stream: stream,
        ...(targetAcc ? { account_id: targetAcc } : {})
      };

      const renderErrorBox = (statusCode, errMsg) => {
        const displayMsg = statusCode === 401
          ? `${errMsg} (Proxy requires an API key — configure agy_proxy_api_key or disable API key auth)`
          : errMsg;
        contentElem.innerHTML = `
          <div class="p-3 rounded-xl bg-red-500/15 border border-red-500/30 text-red-300 text-xs space-y-1">
            <div class="font-bold flex items-center gap-1.5 text-red-400">
              <i class="fa-solid fa-triangle-exclamation"></i>
              <span>Request Failed (${escapeHtml(statusCode)})</span>
            </div>
            <p class="font-mono text-[11px] leading-relaxed">${escapeHtml(displayMsg)}</p>
          </div>
        `;
      };

      const flushStreamDom = () => {
        if (fullThought) {
          thoughtElem.classList.remove('hidden');
          thoughtContentElem.innerText = fullThought;
          const elapsed = ((Date.now() - thinkStartTime) / 1000).toFixed(1);
          thoughtTimeElem.innerText = hasFinishedThinking
            ? `Thought for ${elapsed}s (~${Math.round(fullThought.length / 4)} tokens)`
            : `Thinking (${elapsed}s)...`;
        }
        if (fullText) {
          contentElem.innerHTML = formatMarkdownAndMath(fullText);
          enhancePlaygroundImages(contentElem);
        }
        if (chatContainerEl) {
          chatContainerEl.scrollTop = chatContainerEl.scrollHeight;
        }
      };

      const scheduleStreamRender = () => {
        if (renderRafId !== null) return;
        renderRafId = requestAnimationFrame(() => {
          renderRafId = null;
          flushStreamDom();
        });
      };

      try {
        const resp = await fetch('/v1/chat/completions', {
          method: 'POST',
          headers: reqHeaders,
          body: JSON.stringify(reqPayload),
          signal: _pgAbortController ? _pgAbortController.signal : undefined
        });

        if (!resp.ok) {
          const errData = await safeReadJsonResponse(resp);
          const errMsg = errData.error?.message || errData.detail || errData.error || resp.statusText || 'Request failed';
          rollbackUserTurn();
          renderErrorBox(resp.status, errMsg);
          return;
        }

        if (stream && resp.body) {
          const reader = resp.body.getReader();
          const decoder = new TextDecoder();
          let buffer = '';
          let streamDone = false;

          const processSseLine = (rawLine) => {
            const trimmed = rawLine.trim();
            if (!trimmed.startsWith('data:')) return;
            const dataStr = trimmed.slice(5).trim();
            if (dataStr === '[DONE]') {
              streamDone = true;
              return;
            }
            let chunk = null;
            try {
              chunk = JSON.parse(dataStr);
            } catch (pe) {
              return;
            }
            if (chunk && chunk.error) {
              const streamErrMsg = chunk.error?.message || (typeof chunk.error === 'string' ? chunk.error : JSON.stringify(chunk.error));
              throw new Error(streamErrMsg);
            }
            const delta = chunk?.choices?.[0]?.delta || {};

            // 1. Thinking / Reasoning Process Delta
            if (delta.reasoning_content) {
              fullThought += delta.reasoning_content;
              scheduleStreamRender();
            }

            // 2. Main Content Delta
            if (delta.content) {
              // When main response starts after thinking, collapse the thought box and stop pulse
              if (fullThought && !hasFinishedThinking) {
                hasFinishedThinking = true;
                const dur = ((Date.now() - thinkStartTime) / 1000).toFixed(1);
                thoughtTimeElem.innerText = `Thought for ${dur}s (~${Math.round(fullThought.length / 4)} tokens)`;
                if (thoughtIconElem) thoughtIconElem.classList.remove('animate-pulse');
                thoughtElem.removeAttribute('open'); // Auto-collapse for clean view
              }
              fullText += delta.content;
              scheduleStreamRender();
            }
          };

          while (!streamDone) {
            const { done, value } = await reader.read();
            if (done) {
              if (buffer.trim()) {
                processSseLine(buffer);
                buffer = '';
              }
              break;
            }

            buffer += decoder.decode(value, { stream: true });
            const lines = buffer.split('\n');
            buffer = lines.pop() ?? '';

            for (const line of lines) {
              processSseLine(line);
              if (streamDone) break;
            }
          }

          if (renderRafId !== null) {
            cancelAnimationFrame(renderRafId);
            renderRafId = null;
          }
          flushStreamDom();
        } else {
          const resJson = await safeReadJsonResponse(resp);
          if (resJson.error) {
            const errDetail = resJson.error?.message || (typeof resJson.error === 'string' ? resJson.error : JSON.stringify(resJson.error));
            throw new Error(errDetail);
          }
          const msg = resJson.choices?.[0]?.message || {};
          if (msg.reasoning_content) {
            fullThought = msg.reasoning_content;
            thoughtElem.classList.remove('hidden');
            thoughtContentElem.innerText = fullThought;
            const dur = ((Date.now() - thinkStartTime) / 1000).toFixed(1);
            thoughtTimeElem.innerText = `Thought for ${dur}s (~${Math.round(fullThought.length / 4)} tokens)`;
            if (thoughtIconElem) thoughtIconElem.classList.remove('animate-pulse');
            thoughtElem.removeAttribute('open');
          }
          fullText = msg.content || '';
          contentElem.innerHTML = formatMarkdownAndMath(fullText);
        }

        // Finalize assistant message
        assistantBubble.setAttribute('data-raw-content', fullText);
        if (fullThought && !hasFinishedThinking) {
          const dur = ((Date.now() - thinkStartTime) / 1000).toFixed(1);
          thoughtTimeElem.innerText = `Thought for ${dur}s (~${Math.round(fullThought.length / 4)} tokens)`;
          if (thoughtIconElem) thoughtIconElem.classList.remove('animate-pulse');
          thoughtElem.removeAttribute('open');
        }
        const totalSec = Math.max(0.05, (Date.now() - reqStartTime) / 1000);
        const estTok = Math.round(fullText.length / 4);
        const tps = estTok > 0 ? Math.round(estTok / totalSec) : 0;
        const statsText = `~${estTok} tok · ${totalSec.toFixed(1)}s${tps ? ` · ${tps} tok/s` : ''}`;
        if (msgStatsElem) {
          msgStatsElem.innerText = statsText;
        }
        const tuBadge = document.getElementById('tokenUsageBadge');
        if (tuBadge) {
          tuBadge.innerText = statsText;
        }
        setupCodeCopyButtons(contentElem);

        messagesHistory.push({ role: 'assistant', content: fullText });
        await loadAccounts(); // Update live quota and request counts
      } catch (err) {
        if (renderRafId !== null) {
          cancelAnimationFrame(renderRafId);
          renderRafId = null;
        }
        if (err && err.name === 'AbortError') {
          if (fullText) {
            flushStreamDom();
            setupCodeCopyButtons(contentElem);
            assistantBubble.setAttribute('data-raw-content', fullText);
            messagesHistory.push({ role: 'assistant', content: fullText });
            if (msgStatsElem) msgStatsElem.innerText = `Stopped · ~${Math.round(fullText.length / 4)} tok`;
          } else {
            rollbackUserTurn();
            contentElem.innerHTML = `<span class="text-slate-400 text-xs italic">Generation stopped by user.</span>`;
          }
          showToast('Generation stopped', 'info');
        } else {
          rollbackUserTurn();
          contentElem.innerHTML = `<span class="text-red-400"><i class="fa-solid fa-triangle-exclamation mr-1.5"></i>Error: ${escapeHtml(err.message || err)}</span>`;
        }
      } finally {
        isGenerating = false;
        _pgAbortController = null;
        document.getElementById('sendBtn').classList.remove('hidden');
        document.getElementById('stopGenBtn')?.classList.add('hidden');
      }
    }

    function copyThoughtText(btn, event) {
      if (event) event.stopPropagation();
      const card = btn.closest('.msg-thought');
      const text = card?.querySelector('.thought-content')?.innerText || '';
      if (!text) return;
      copyToClipboard(text);
      const icon = btn.querySelector('i');
      if (icon) {
        icon.className = 'fa-solid fa-check text-emerald-400 text-xs';
        setTimeout(() => { icon.className = 'fa-regular fa-copy text-xs'; }, 1500);
      }
      showToast('Thinking process copied to clipboard!', 'success');
    }

    function copyMessageText(btn) {
      const parent = btn.closest('.msg-assistant-wrapper');
      const text = parent?.getAttribute('data-raw-content') || parent?.querySelector('.msg-content')?.innerText || '';
      if (!text) return;
      copyToClipboard(text);
      const original = btn.innerHTML;
      btn.innerHTML = '<i class="fa-solid fa-check text-emerald-400"></i> <span class="text-emerald-300">Copied</span>';
      setTimeout(() => { btn.innerHTML = original; }, 1500);
      showToast('Answer copied to clipboard!', 'success');
    }

    function setupCodeCopyButtons(container) {
      if (!container) return;
      container.querySelectorAll('pre').forEach(pre => {
        if (pre.querySelector('.code-copy-btn')) return;
        pre.classList.add('relative', 'group');
        const copyBtn = document.createElement('button');
        copyBtn.type = 'button';
        copyBtn.className = 'code-copy-btn absolute top-2 right-2 px-2 py-0.5 rounded bg-slate-800/90 hover:bg-indigo-600 text-slate-400 hover:text-white text-[10px] transition opacity-0 group-hover:opacity-100 flex items-center space-x-1 shadow border border-slate-700/60';
        copyBtn.innerHTML = '<i class="fa-regular fa-copy"></i><span>Copy</span>';
        copyBtn.onclick = async (e) => {
          e.stopPropagation();
          const code = pre.querySelector('code')?.innerText || pre.innerText;
          await copyToClipboard(code);
          copyBtn.innerHTML = '<i class="fa-solid fa-check text-emerald-400"></i><span>Copied!</span>';
          setTimeout(() => { copyBtn.innerHTML = '<i class="fa-regular fa-copy"></i><span>Copy</span>'; }, 1500);
        };
        pre.appendChild(copyBtn);
      });
    }

    function appendMessageUI(role, text = '', currentModel = '') {
      const container = document.getElementById('chatContainer');
      const msgDiv = document.createElement('div');
      msgDiv.className = `flex ${role === 'user' ? 'justify-end' : 'justify-start'} w-full`;

      if (role === 'user') {
        msgDiv.innerHTML = `
          <div class="flex items-start space-x-2.5 max-w-2xl justify-end">
            <div class="px-4 sm:px-5 py-2.5 sm:py-3 rounded-2xl bg-indigo-600 text-white text-xs sm:text-sm shadow-md">
              <p class="whitespace-pre-wrap">${text.replace(/</g, '&lt;').replace(/>/g, '&gt;')}</p>
            </div>
            <div class="w-7 h-7 rounded-full bg-slate-800 border border-slate-700 text-slate-300 flex items-center justify-center text-xs shrink-0 mt-1 shadow-sm">
              <i class="fa-solid fa-user"></i>
            </div>
          </div>
        `;
      } else {
        msgDiv.innerHTML = `
          <div class="flex items-start space-x-3 max-w-4xl w-full msg-assistant-wrapper" data-raw-content="">
            <div class="w-8 h-8 rounded-xl bg-gradient-to-br from-indigo-500 via-purple-600 to-indigo-700 text-white flex items-center justify-center shadow-md shrink-0 mt-1 border border-indigo-400/30">
              <svg class="w-4 h-4 text-white" viewBox="0 0 24 24" fill="currentColor">
                <path d="M12 2l2.4 7.2L21.6 12l-7.2 2.4L12 21.6l-2.4-7.2L2.4 12l7.2-2.4L12 2z"/>
              </svg>
            </div>
            <div class="flex-1 min-w-0 space-y-2">
              <!-- Thinking Process Collapsible Accordion -->
              <details class="msg-thought hidden rounded-xl border border-purple-500/30 bg-slate-950/70 overflow-hidden text-xs transition group shadow-sm open:shadow-md" open>
                <summary class="flex items-center justify-between px-3.5 py-2 cursor-pointer select-none bg-purple-950/30 hover:bg-purple-900/40 transition text-purple-300 font-medium list-none">
                  <div class="flex items-center space-x-2">
                    <i class="fa-solid fa-brain text-purple-400 thought-icon animate-pulse text-xs"></i>
                    <span class="font-bold text-purple-200">Thinking Process</span>
                    <span class="thought-time text-[10px] px-2 py-0.5 rounded-full bg-purple-500/20 text-purple-300 font-mono border border-purple-500/30">Thinking...</span>
                  </div>
                  <div class="flex items-center space-x-2">
                    <button type="button" onclick="copyThoughtText(this, event)" class="text-purple-400/80 hover:text-purple-200 p-1 transition" title="Copy reasoning">
                      <i class="fa-regular fa-copy text-xs"></i>
                    </button>
                    <i class="fa-solid fa-chevron-down text-[10px] text-purple-400 transition-transform group-open:rotate-180"></i>
                  </div>
                </summary>
                <div class="p-3.5 bg-slate-950/90 text-purple-200/90 font-mono text-[11px] leading-relaxed max-h-64 overflow-y-auto custom-scrollbar border-t border-purple-500/20 thought-content whitespace-pre-wrap select-text"></div>
              </details>

              <!-- Main Assistant Message Card -->
              <div class="p-4 sm:p-5 rounded-2xl bg-slate-900 border border-slate-800 text-slate-100 text-xs sm:text-sm shadow-md">
                <div class="msg-content prose prose-invert max-w-none">${text ? formatMarkdownAndMath(text) : '<span class="text-slate-500 animate-pulse flex items-center"><i class="fa-solid fa-circle-notch fa-spin mr-2 text-indigo-400"></i> Generating response...</span>'}</div>
              </div>

              <!-- Message Action Bar -->
              <div class="flex items-center justify-between text-[11px] text-slate-500 px-1 pt-0.5">
                <div class="flex items-center space-x-2 font-mono">
                  <span class="msg-model-tag text-indigo-400 bg-indigo-500/10 px-2 py-0.5 rounded border border-indigo-500/20 text-[10px] font-semibold">${currentModel || 'gemini'}</span>
                  <span class="msg-stats text-slate-400 text-[10px]"></span>
                </div>
                <div class="flex items-center space-x-1">
                  <button type="button" onclick="copyMessageText(this)" class="px-2.5 py-1 rounded-lg bg-slate-800 hover:bg-slate-700 text-slate-400 hover:text-slate-200 transition flex items-center space-x-1 text-[10px] border border-slate-700/60" title="Copy answer">
                    <i class="fa-regular fa-copy"></i>
                    <span>Copy</span>
                  </button>
                </div>
              </div>
            </div>
          </div>
        `;
      }

      container.appendChild(msgDiv);
      container.scrollTop = container.scrollHeight;
      return msgDiv;
    }

    // Update Checker
    let cachedUpdateData = null;

    async function checkForSoftwareUpdates(force = false) {
      try {
        const res = await fetch(`/api/version${force ? '?force=true' : ''}`);
        const data = await res.json();
        cachedUpdateData = data;

        if (data && data.current_version) {
          const hVer = document.getElementById('headerAppVersion');
          if (hVer) hVer.innerText = `v${data.current_version}`;
          const fVer = document.getElementById('footerAppVersion');
          if (fVer) fVer.innerText = `v${data.current_version}`;
        }

        if (data.has_update) {
          const badgeCont = document.getElementById('updateBadgeContainer');
          const badgeText = document.getElementById('updateBadgeText');
          const banner = document.getElementById('updateBanner');
          const bannerNewVer = document.getElementById('bannerNewVer');
          const bannerName = document.getElementById('bannerReleaseName');

          if (badgeCont && badgeText) {
            badgeText.innerText = `Update v${data.latest_version}`;
            badgeCont.classList.remove('hidden');
          }

          if (banner && !sessionStorage.getItem('agy_update_banner_dismissed')) {
            bannerNewVer.innerText = `v${data.latest_version}`;
            bannerName.innerText = data.release_name || 'A new release is available on GitHub.';
            banner.classList.remove('hidden');
          }
        }
      } catch (err) {
        console.debug('Update check failed:', err);
      }
    }

    function dismissUpdateBanner() {
      document.getElementById('updateBanner')?.classList.add('hidden');
      sessionStorage.setItem('agy_update_banner_dismissed', 'true');
    }

    async function openUpdateModal() {
      if (!cachedUpdateData) return;
      await _ensureModalsLoaded();
      const sub = document.getElementById('updateModalSub');
      const title = document.getElementById('modalReleaseTitle');
      const body = document.getElementById('modalReleaseBody');
      const link = document.getElementById('modalGitHubLink');
      const gitSection = document.getElementById('updateActionGit');

      if (sub) sub.innerText = `v${cachedUpdateData.current_version} → v${cachedUpdateData.latest_version}`;
      if (title) title.innerText = cachedUpdateData.release_name || `Release v${cachedUpdateData.latest_version}`;
      if (body) body.innerText = cachedUpdateData.release_notes || 'No release description provided.';
      if (link) link.href = cachedUpdateData.release_url || 'https://github.com/kqlio67/agy-proxy/releases';

      if (gitSection) {
        if (cachedUpdateData.is_git_repo) {
          gitSection.classList.remove('hidden');
        } else {
          gitSection.classList.add('hidden');
        }
      }

      document.getElementById('updateModal')?.classList.remove('hidden');
    }

    function closeUpdateModal() {
      document.getElementById('updateModal')?.classList.add('hidden');
    }

    async function executeGitPull() {
      const btn = document.getElementById('btnGitPull');
      const out = document.getElementById('gitPullOutput');
      if (!btn || !out) return;

      btn.disabled = true;
      btn.innerHTML = '<i class="fa-solid fa-spinner fa-spin"></i> Pulling latest changes...';
      out.classList.remove('hidden');
      out.innerText = 'Running: git pull --ff-only...';

      try {
        const res = await fetch('/api/update/pull', { method: 'POST' });
        const data = await safeReadJsonResponse(res);
        if (res.ok && data.success) {
          out.innerText = `Successfully updated!
${data.stdout || 'Already up to date.'}

Please restart the proxy server if python files changed.`;
          btn.innerHTML = '<i class="fa-solid fa-check"></i> Updated';
          setTimeout(() => {
            checkForSoftwareUpdates(true);
          }, 2000);
        } else {
          out.innerText = `Update failed (code ${data.returncode ?? 'err'}):
${data.stderr || data.stdout || data.error || data.detail || res.statusText}`;
          btn.innerHTML = '<i class="fa-solid fa-triangle-exclamation"></i> Retry';
          btn.disabled = false;
        }
      } catch (err) {
        out.innerText = `Network/Server error: ${err.message}`;
        btn.innerHTML = '<i class="fa-solid fa-triangle-exclamation"></i> Retry';
        btn.disabled = false;
      }
    }

    async function updateCacheStats() {
      try {
        const res = await fetch('/api/cache/stats');
        if (!res.ok) {
          if (res.status >= 500) _bgPollFailures++;
          return;
        }
        _bgPollFailures = 0;
        const data = await res.json();
        const kpiVal = document.getElementById('kpiCacheVal');
        if (kpiVal) {
          if (data.tokens_saved > 0) {
            const kTokens = (data.tokens_saved / 1000).toFixed(1);
            kpiVal.innerText = `~${kTokens}k saved`;
            kpiVal.className = 'cortex-kpi-value font-mono tabular-nums text-emerald-400 truncate';
            const cardEl = kpiVal.closest('.cortex-kpi-card') || kpiVal.closest('.glass-card');
            if (cardEl) cardEl.title = `Google Context Cache: ${data.tokens_saved.toLocaleString()} tokens saved · ${data.cache_hits || 0} hits · ${data.active_sessions || 0} active sessions`;
          } else if (data.active_sessions > 0) {
            kpiVal.innerText = `75% Off (${data.active_sessions} sess)`;
            kpiVal.className = 'cortex-kpi-value font-mono tabular-nums text-amber-200 truncate';
            const cardEl = kpiVal.closest('.cortex-kpi-card') || kpiVal.closest('.glass-card');
            if (cardEl) cardEl.title = `Google KV-Cache & Session Affinity active · ${data.active_sessions} session(s) pinned (75% token discount)`;
          } else {
            kpiVal.innerText = '75% Off';
            kpiVal.className = 'cortex-kpi-value font-mono tabular-nums text-amber-200 truncate';
            const cardEl = kpiVal.closest('.cortex-kpi-card') || kpiVal.closest('.glass-card');
            if (cardEl) cardEl.title = 'Google KV-Cache & Session Affinity (75% token discount)';
          }
        }
      } catch (e) { _bgPollFailures++; }
    }

    async function loadSafetySettings() {
      const select = document.getElementById('safetySettingsMode');
      const status = document.getElementById('safetySettingsStatus');
      try {
        const res = await fetch('/api/safety/settings');
        if (!res.ok) throw new Error('Could not load safety settings');
        const data = await res.json();
        if (select) select.value = data.mode || 'BLOCK_NONE';
        if (status) status.textContent = 'Saved: ' + (data.mode || 'BLOCK_NONE');
      } catch (e) {
        if (status) status.textContent = 'Failed to load setting';
      }
    }

    async function updateSafetySettings() {
      const select = document.getElementById('safetySettingsMode');
      const status = document.getElementById('safetySettingsStatus');
      const mode = select ? select.value : 'BLOCK_NONE';
      if (status) status.textContent = 'Saving...';
      try {
        const res = await fetch('/api/safety/settings', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ mode })
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.detail || 'Could not save safety settings');
        if (status) status.textContent = 'Saved: ' + data.mode;
        showToast('Gemini safety threshold set to ' + data.mode, 'success');
      } catch (e) {
        if (status) status.textContent = 'Save failed';
        showToast('Failed to save safety setting: ' + e.message, 'error');
        await loadSafetySettings();
      }
    }

    let currentCompactorModel = 'gemini-4-hydrogen-low';

    async function loadCompactorSettings() {
      try {
        const res = await fetch('/api/context/settings');
        if (!res.ok) return;
        const data = await res.json();
        const toggle = document.getElementById('compactorEnabledToggle');
        const pruneToggle = document.getElementById('pruningEnabledToggle');
        const slider = document.getElementById('compactThresholdSlider');
        const display = document.getElementById('compactThresholdDisplay');
        const select = document.getElementById('compactKeepLastSelect');
        const pruneKeepSelect = document.getElementById('pruneKeepToolsSelect');
        const pruneCharsSelect = document.getElementById('pruneMaxCharsSelect');

        if (toggle) toggle.checked = !!data.enabled;
        if (pruneToggle) pruneToggle.checked = !!data.pruning_enabled;
        if (slider) slider.value = data.threshold_tokens || 130000;
        if (display) display.innerText = (data.threshold_tokens || 130000).toLocaleString() + ' tokens';
        if (select) select.value = data.keep_last_n || 24;
        if (pruneKeepSelect && data.prune_keep_tools) pruneKeepSelect.value = data.prune_keep_tools;
        if (pruneCharsSelect && data.prune_max_chars) pruneCharsSelect.value = data.prune_max_chars;
        if (data.model) currentCompactorModel = data.model;
      } catch(e) {
        console.debug('Failed to load compactor settings', e);
      }
    }

    function onCompactSliderInput(val) {
      const display = document.getElementById('compactThresholdDisplay');
      if (display) display.innerText = Number(val).toLocaleString() + ' tokens';
    }

    async function updateCompactorSettings() {
      const toggle = document.getElementById('compactorEnabledToggle');
      const pruneToggle = document.getElementById('pruningEnabledToggle');
      const slider = document.getElementById('compactThresholdSlider');
      const select = document.getElementById('compactKeepLastSelect');
      const pruneKeepSelect = document.getElementById('pruneKeepToolsSelect');
      const pruneCharsSelect = document.getElementById('pruneMaxCharsSelect');
      try {
        const res = await fetch('/api/context/settings', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            enabled: toggle ? toggle.checked : false,
            pruning_enabled: pruneToggle ? pruneToggle.checked : false,
            threshold_tokens: slider ? parseInt(slider.value, 10) : 130000,
            keep_last_n: select ? parseInt(select.value, 10) : 24,
            prune_keep_tools: pruneKeepSelect ? parseInt(pruneKeepSelect.value, 10) : 15,
            prune_max_chars: pruneCharsSelect ? parseInt(pruneCharsSelect.value, 10) : 15000,
            model: currentCompactorModel || 'gemini-4-hydrogen-low'
          })
        });
        if (res.ok) {
          showToast('Context settings updated', 'success');
        }
      } catch(e) {
        console.error('Failed to save compactor settings', e);
        showToast('Failed to save context settings: ' + e.message, 'error');
      }
    }

    
    // === SHARD 2 FUNCTIONS ===

    // Export Accounts
    async function exportAccounts() {
      try {
        const res = await fetch('/api/accounts/export');
        if (!res.ok) throw new Error('Failed to export');
        const data = await res.json();
        const blob = new Blob([JSON.stringify(data, null, 2)], { type: 'application/json' });
        const url = URL.createObjectURL(blob);
        const a = document.createElement('a');
        const now = new Date();
        const pad = n => String(n).padStart(2, '0');
        const ts = `${pad(now.getDate())}-${pad(now.getMonth() + 1)}-${now.getFullYear()}_${pad(now.getHours())}-${pad(now.getMinutes())}`;
        a.href = url;
        a.download = `agy_proxy_backup_${ts}.json`;
        document.body.appendChild(a);
        a.click();
        document.body.removeChild(a);
        URL.revokeObjectURL(url);
        const cfgCount = data.configs ? Object.keys(data.configs).length : 0;
        showToast(`Full backup exported (${(data.accounts || []).length} accounts, ${cfgCount} configs)`, 'success');
      } catch (err) {
        showToast('Export failed: ' + err.message, 'error');
      }
    }

    // Import Accounts & Settings
    async function importAccounts(event) {
      const file = event.target.files[0];
      if (!file) return;
      const reader = new FileReader();
      reader.onload = async (e) => {
        try {
          const json = JSON.parse(e.target.result);
          const res = await fetch('/api/accounts/import', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(json)
          });
          if (!res.ok) throw new Error('Failed to import');
          const data = await res.json();
          const count = data.imported_count ?? data.imported ?? 0;
          const cfgs = Array.isArray(data.restored_configs) ? data.restored_configs.length : 0;
          const summary = cfgs > 0 ? `${count} account(s) + ${cfgs} config(s)` : `${count} account(s)`;
          showToast(`Imported ${summary} successfully`, 'success');
          loadAccounts();
        } catch (err) {
          showToast('Import failed: ' + err.message, 'error');
        } finally {
          event.target.value = ''; // Reset file input
        }
      };
      reader.readAsText(file);
    }

    // Process Control
    let processPollInFlight = false;
    async function pollProcessStatus() {
      if (processPollInFlight) return;
      processPollInFlight = true;
      try {
        const res = await fetch('/api/processes/status');
        if (res.ok) {
          const data = await safeReadJsonResponse(res);
          const pAgy = document.getElementById('processStatus-agy');
          const pLs = document.getElementById('processStatus-ls');
          
          if (pAgy && data.agy) {
            const isUp = typeof data.agy === 'object' ? data.agy.status === 'running' : data.agy === 'running';
            const pid = typeof data.agy === 'object' ? data.agy.pid : null;
            pAgy.innerHTML = `<span class="w-2 h-2 rounded-full ${isUp ? 'bg-emerald-500' : 'bg-red-500'}"></span> <span>${isUp ? 'Running' : 'Stopped'}</span> <span class="ml-2 text-[10px]">PID: ${escapeHtml(pid || 'N/A')}</span>`;
          }
          if (pLs && data.language_server) {
            const isUp = typeof data.language_server === 'object' ? data.language_server.status === 'running' : data.language_server === 'running';
            const pid = typeof data.language_server === 'object' ? data.language_server.pid : null;
            pLs.innerHTML = `<span class="w-2 h-2 rounded-full ${isUp ? 'bg-emerald-500' : 'bg-red-500'}"></span> <span>${isUp ? 'Running' : 'Stopped'}</span> <span class="ml-2 text-[10px]">PID: ${escapeHtml(pid || 'N/A')}</span>`;
          }
        }
      } catch (err) {
        console.error('Failed to poll process status:', err);
      } finally {
        processPollInFlight = false;
      }
    }
    
    // Poll heavy process status only when Settings tab is active and page is visible
    setInterval(() => {
      if (!document.hidden && currentActiveTab === 'settings') {
        pollProcessStatus();
      }
    }, 8000);

    async function controlProcess(procName, action) {
      try {
        const res = await fetch(`/api/processes/${encodeURIComponent(action)}`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ process: procName, process_name: procName })
        });
        if (!res.ok) {
          const errData = await safeReadJsonResponse(res);
          throw new Error(errData.detail || errData.error || `Failed to ${action} ${procName}`);
        }
        showToast(`Process ${procName} ${action} command sent`, 'success');
        pollProcessStatus();
      } catch (err) {
        showToast(`Process control error: ${err.message}`, 'error');
      }
    }

    // Batch Operations
    function handleBatchCheckboxChange(cb) {
      if (!cb || !cb.value) return;
      if (cb.checked) {
        selectedBatchAccountIds.add(cb.value);
      } else {
        selectedBatchAccountIds.delete(cb.value);
      }
      document.querySelectorAll('.account-batch-checkbox').forEach(other => {
        if (other !== cb && other.value === cb.value) {
          other.checked = cb.checked;
        }
      });
      updateBatchButtons();
    }

    function getSelectedBatchAccounts() {
      return Array.from(selectedBatchAccountIds);
    }

    function toggleSelectAllBatch(master) {
      const scope = master?.closest('table') || document;
      const isChecked = !!master?.checked;
      scope.querySelectorAll('.account-batch-checkbox').forEach(cb => {
        cb.checked = isChecked;
        if (cb.value) {
          if (isChecked) selectedBatchAccountIds.add(cb.value);
          else selectedBatchAccountIds.delete(cb.value);
        }
      });
      updateBatchButtons();
    }

    function updateBatchButtons() {
      const count = selectedBatchAccountIds.size;
      const delBtn = document.getElementById('batchDeleteBtn');
      const refBtn = document.getElementById('batchRefreshBtn');
      const mBatchSec = document.getElementById('mobileBatchActionsSection');
      const mDelBtn = document.getElementById('mBatchDeleteBtn');
      const mRefBtn = document.getElementById('mBatchRefreshBtn');

      const syncBtn = (btn, labelBase) => {
        if (!btn) return;
        btn.classList.toggle('hidden', count === 0);
        const label = btn.querySelector('span');
        if (label) label.textContent = count > 0 ? `${labelBase} (${count})` : labelBase;
      };

      syncBtn(delBtn, 'Delete Selected');
      syncBtn(refBtn, 'Refresh Selected');
      if (mBatchSec) mBatchSec.classList.toggle('hidden', count === 0);
      if (mDelBtn) {
        const label = mDelBtn.querySelector('span');
        if (label) label.textContent = count > 0 ? `Delete Selected (${count})` : 'Delete Selected';
      }
      if (mRefBtn) {
        const label = mRefBtn.querySelector('span');
        if (label) label.textContent = count > 0 ? `Refresh Selected (${count})` : 'Refresh Selected';
      }
    }

    async function batchDeleteAccounts() {
      const selected = getSelectedBatchAccounts();
      if (selected.length === 0) return;
      if (!confirm(`Are you sure you want to delete ${selected.length} account(s)?`)) return;

      try {
        const res = await fetch('/api/accounts/batch-delete', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ account_ids: selected })
        });
        if (!res.ok) {
          const errData = await safeReadJsonResponse(res);
          throw new Error(errData.detail || errData.error || 'Batch delete failed');
        }
        selected.forEach(id => selectedBatchAccountIds.delete(id));
        showToast(`Deleted ${selected.length} accounts`, 'success');
        updateBatchButtons();
        await loadAccounts();
      } catch (err) {
        showToast(err.message, 'error');
      }
    }

    async function batchRefreshAccounts() {
      const selected = getSelectedBatchAccounts();
      if (selected.length === 0) return;

      try {
        const res = await fetch('/api/accounts/batch-refresh', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ account_ids: selected })
        });
        if (!res.ok) {
          const errData = await safeReadJsonResponse(res);
          throw new Error(errData.detail || errData.error || 'Batch refresh failed');
        }
        showToast(`Refreshing ${selected.length} accounts...`, 'success');
        setTimeout(() => loadAccounts(true), 2000);
      } catch (err) {
        showToast(err.message, 'error');
      }
    }

    // Live Traffic Inspector State & SSE Stream Manager
    let trafficRecords = [];
    let trafficEventSource = null;
    let trafficInitialized = false;
    let trafficTableDirty = true;

    async function initTrafficInspector() {
      if (trafficInitialized) return;
      trafficInitialized = true;
      await fetchTrafficHistory();
      connectTrafficSSE();
    }

    async function fetchTrafficHistory() {
      try {
        const res = await fetch('/api/traffic?limit=100');
        if (!res.ok) return;
        const data = await safeReadJsonResponse(res);
        trafficRecords = data.records || [];
        trafficTableDirty = true;
        if (currentActiveTab === 'traffic') {
          renderTrafficTable();
        }
        updateTrafficBadge();
      } catch (e) {
        console.warn('Failed to load traffic history:', e);
      }
    }

    function connectTrafficSSE() {
      if (trafficEventSource) {
        trafficEventSource.close();
      }
      const stPill = document.getElementById('trafficConnectionStatus');
      try {
        trafficEventSource = new EventSource('/api/traffic/stream');
        trafficEventSource.onopen = () => {
          if (stPill) {
            stPill.className = 'inline-flex items-center space-x-1.5 px-2 py-0.5 rounded-full text-[11px] font-mono font-medium bg-emerald-500/15 text-emerald-400 border border-emerald-500/30';
            stPill.innerHTML = '<span class="w-2 h-2 rounded-full bg-emerald-400 animate-pulse"></span><span>Connected (SSE)</span>';
          }
        };
        trafficEventSource.onmessage = (event) => {
          try {
            const record = JSON.parse(event.data);
            trafficRecords.unshift(record);
            if (trafficRecords.length > 200) trafficRecords.pop();
            trafficTableDirty = true;
            if (currentActiveTab === 'traffic') {
              renderTrafficTable();
            }
            updateTrafficBadge();
          } catch (err) {
            console.debug('SSE parse err:', err);
          }
        };
        trafficEventSource.onerror = () => {
          if (stPill) {
            stPill.className = 'inline-flex items-center space-x-1.5 px-2 py-0.5 rounded-full text-[11px] font-mono font-medium bg-amber-500/15 text-amber-400 border border-amber-500/30';
            stPill.innerHTML = '<span class="w-2 h-2 rounded-full bg-amber-400 animate-pulse"></span><span>Reconnecting...</span>';
          }
        };
      } catch (err) {
        console.warn('EventSource failed:', err);
      }
    }

    function updateTrafficBadge() {
      const count = trafficRecords.length;
      const badge = document.getElementById('trafficBadge');
      if (badge) {
        if (count > 0) {
          badge.textContent = count > 99 ? '99+' : count;
          badge.classList.remove('hidden');
        } else {
          badge.classList.add('hidden');
        }
      }
      const mBadge = document.getElementById('mTrafficBadge');
      if (mBadge) {
        if (count > 0) {
          mBadge.classList.remove('hidden');
        } else {
          mBadge.classList.add('hidden');
        }
      }
    }

    const debouncedRenderTrafficTable = debounce(() => renderTrafficTable(), 120);
    function filterTrafficTable() {
      debouncedRenderTrafficTable();
    }

    function renderTrafficTable() {
      trafficTableDirty = false;
      const tbody = document.getElementById('trafficTableBody');
      const cardsContainer = document.getElementById('trafficCardsContainer');
      if (!tbody && !cardsContainer) return;

      const total = trafficRecords.length;
      let successCount = 0;
      let totalDuration = 0;
      let totalTokens = 0;

      const filterQuery = (document.getElementById('trafficSearchInput')?.value || '').trim().toLowerCase();
      const filteredEntries = [];
      for (let rawIdx = 0; rawIdx < total; rawIdx++) {
        const r = trafficRecords[rawIdx];
        if (r.status_code >= 200 && r.status_code < 400) successCount++;
        totalDuration += (r.duration_ms || 0);
        totalTokens += (r.total_tokens || ((r.prompt_tokens || 0) + (r.completion_tokens || 0)));

        if (filterQuery) {
          const haystack = `${r.path || ''} ${r.client_model || ''} ${r.backend_model || ''} ${r.account_email || ''} ${r.status_code ?? ''} ${r.method || ''}`.toLowerCase();
          if (!haystack.includes(filterQuery)) continue;
        }
        filteredEntries.push({ rec: r, rawIdx });
      }

      const successRate = total > 0 ? Math.round((successCount / total) * 100) + '%' : '100%';
      const avgLatency = total > 0 ? Math.round(totalDuration / total) + ' ms' : '0 ms';

      const elTotal = document.getElementById('trafficStatTotal');
      if (elTotal) elTotal.innerText = total;
      const elSuccess = document.getElementById('trafficStatSuccess');
      if (elSuccess) elSuccess.innerText = successRate;
      const elLatency = document.getElementById('trafficStatLatency');
      if (elLatency) elLatency.innerText = avgLatency;
      const elTokens = document.getElementById('trafficStatTokens');
      if (elTokens) elTokens.innerText = totalTokens.toLocaleString();

      if (filteredEntries.length === 0) {
        if (tbody) {
          tbody.innerHTML = `
            <tr>
              <td colspan="10" class="py-12 text-center text-slate-500">
                <i class="fa-solid fa-network-wired text-3xl mb-3 text-slate-600 block"></i>
                <div class="text-sm font-semibold text-slate-400">${filterQuery ? 'No matching requests' : 'Waiting for requests...'}</div>
                <div class="text-xs text-slate-500 mt-1 font-sans">${filterQuery ? 'Try another search term.' : 'Send requests via Claude Code, Codex, Aider, or curl to see live traffic streaming here.'}</div>
              </td>
            </tr>
          `;
        }
        if (cardsContainer) {
          cardsContainer.innerHTML = `
            <div class="p-8 rounded-2xl bg-dark-card border border-dark-border text-center text-slate-500">
              <i class="fa-solid fa-network-wired text-3xl mb-2 text-slate-600 block"></i>
              <div class="text-sm font-semibold text-slate-400">${filterQuery ? 'No matching requests' : 'Waiting for requests...'}</div>
              <div class="text-xs text-slate-500 mt-1">${filterQuery ? 'Try another search term.' : 'Live requests will appear here automatically.'}</div>
            </div>
          `;
        }
        return;
      }

      const tableParts = [];
      const cardParts = [];
      for (let i = 0; i < filteredEntries.length; i++) {
        const { rec, rawIdx } = filteredEntries[i];
        const safeTimestamp = escapeHtml(rec.timestamp || '');
        const safeMethod = escapeHtml(rec.method || '');
        const safePath = escapeHtml(rec.path || '');
        const safeClientModel = escapeHtml(rec.client_model || '-');
        const safeBackendModel = escapeHtml(rec.backend_model || '-');
        const safeAccountEmail = escapeHtml(rec.account_email || '-');
        const safeStatus = escapeHtml(rec.status_code ?? '');
        const safeDuration = escapeHtml(rec.duration_ms ?? 0);

        let statusBadge = '';
        if (rec.status_code >= 200 && rec.status_code < 300) {
          statusBadge = `<span class="px-2 py-0.5 rounded text-[10px] font-bold bg-emerald-500/15 text-emerald-400 border border-emerald-500/30">${safeStatus}</span>`;
        } else if (rec.status_code === 429) {
          statusBadge = `<span class="px-2 py-0.5 rounded text-[10px] font-bold bg-amber-500/20 text-amber-300 border border-amber-500/40 animate-pulse">${safeStatus}</span>`;
        } else {
          statusBadge = `<span class="px-2 py-0.5 rounded text-[10px] font-bold bg-rose-500/20 text-rose-300 border border-rose-500/40">${safeStatus}</span>`;
        }

        const streamBadge = rec.stream
          ? `<span class="px-1.5 py-0.5 rounded text-[10px] bg-cyan-500/15 text-cyan-300 border border-cyan-500/30">STREAM</span>`
          : `<span class="px-1.5 py-0.5 rounded text-[10px] bg-slate-800 text-slate-400 border border-slate-700">UNARY</span>`;

        let tokenDisplay = '-';
        if (rec.total_tokens || rec.prompt_tokens || rec.completion_tokens || rec.thoughts_tokens) {
          const totalTok = escapeHtml(rec.total_tokens || ((rec.prompt_tokens || 0) + (rec.completion_tokens || 0)));
          const promptTok = escapeHtml(rec.prompt_tokens || 0);
          const compTok = escapeHtml(rec.completion_tokens || 0);
          const thoughtsTok = rec.thoughts_tokens ? ` <span class="text-purple-400 font-semibold" title="Reasoning / Thoughts tokens">${escapeHtml(rec.thoughts_tokens)}🧠</span>` : '';
          tokenDisplay = `<span class="text-white font-semibold">${totalTok}</span> <span class="text-[10px] text-slate-400">(${promptTok}↑ ${compTok}↓${thoughtsTok})</span>`;
        }

        tableParts.push(`
          <tr onclick="openTrafficDetail(${rawIdx})" class="hover:bg-slate-900/60 transition cursor-pointer">
            <td class="py-2.5 px-3.5 text-slate-400 whitespace-nowrap">${safeTimestamp}</td>
            <td class="py-2.5 px-3 whitespace-nowrap">${statusBadge}</td>
            <td class="py-2.5 px-3 font-bold text-slate-300 whitespace-nowrap">${safeMethod}</td>
            <td class="py-2.5 px-3 text-cyan-300 font-semibold whitespace-nowrap">${safePath}</td>
            <td class="py-2.5 px-3 text-indigo-300 whitespace-nowrap">${safeClientModel}</td>
            <td class="py-2.5 px-3 text-slate-400 whitespace-nowrap">${safeBackendModel}</td>
            <td class="py-2.5 px-3 text-slate-300 max-w-[150px] truncate" title="${escapeHtml(rec.account_email || '')}">${safeAccountEmail}</td>
            <td class="py-2.5 px-3 text-amber-300 whitespace-nowrap">${safeDuration} ms</td>
            <td class="py-2.5 px-3 whitespace-nowrap">${tokenDisplay}</td>
            <td class="py-2.5 px-3.5 whitespace-nowrap">${streamBadge}</td>
          </tr>
        `);

        cardParts.push(`
          <div onclick="openTrafficDetail(${rawIdx})" class="p-3.5 rounded-2xl bg-dark-card border border-dark-border hover:border-indigo-500/50 transition cursor-pointer shadow-sm space-y-2.5">
            <div class="flex items-center justify-between gap-2">
              <div class="flex items-center space-x-2">
                <span class="font-bold text-xs text-white">${safeMethod}</span>
                ${statusBadge}
                ${streamBadge}
              </div>
              <span class="text-[10px] text-slate-400 font-mono">${safeTimestamp}</span>
            </div>

            <div class="flex items-center justify-between text-xs">
              <span class="text-cyan-300 font-mono font-semibold truncate max-w-[200px]">${safePath}</span>
              <span class="text-amber-300 font-mono text-[11px] font-semibold">${safeDuration} ms</span>
            </div>

            <div class="flex items-center justify-between pt-1 border-t border-slate-800/80 text-[11px]">
              <div class="flex items-center space-x-1.5 text-indigo-300 truncate max-w-[180px]">
                <i class="fa-solid fa-microchip text-[10px] text-indigo-400 shrink-0"></i>
                <span class="truncate">${safeClientModel}</span>
              </div>
              <div class="font-mono text-slate-300">
                ${tokenDisplay}
              </div>
            </div>
          </div>
        `);
      }

      if (tbody) tbody.innerHTML = tableParts.join('');
      if (cardsContainer) cardsContainer.innerHTML = cardParts.join('');
    }

    let selectedTrafficRecord = null;
    function openTrafficDetail(index) {
      const rec = trafficRecords[index];
      if (!rec) return;
      selectedTrafficRecord = rec;
      const modal = document.getElementById('trafficDetailModal');
      const body = document.getElementById('trafficDetailModalBody');
      if (!modal || !body) return;

      const statusColor = rec.status_code >= 200 && rec.status_code < 300 
        ? 'text-emerald-400 bg-emerald-500/10 border-emerald-500/30' 
        : (rec.status_code === 429 ? 'text-amber-400 bg-amber-500/10 border-amber-500/30' : 'text-rose-400 bg-rose-500/10 border-rose-500/30');

      const totalTok = escapeHtml(rec.total_tokens || ((rec.prompt_tokens || 0) + (rec.completion_tokens || 0)));
      body.innerHTML = `
        <div class="space-y-4">
          <div class="flex items-center justify-between pb-3 border-b border-slate-800">
            <div class="flex items-center space-x-2">
              <span class="font-bold text-sm text-white font-mono">${escapeHtml(rec.method || '')}</span>
              <span class="px-2 py-0.5 rounded text-xs font-mono font-bold border ${statusColor}">${escapeHtml(rec.status_code ?? '')}</span>
              ${rec.stream ? '<span class="px-2 py-0.5 rounded text-[10px] font-mono bg-cyan-500/15 text-cyan-300 border border-cyan-500/30">STREAM</span>' : '<span class="px-2 py-0.5 rounded text-[10px] font-mono bg-slate-800 text-slate-400 border border-slate-700">UNARY</span>'}
            </div>
            <span class="text-xs text-slate-400 font-mono">${escapeHtml(rec.timestamp || '')}</span>
          </div>

          <div class="space-y-2.5 text-xs">
            <div>
              <div class="text-slate-400 text-[11px] mb-1">Path</div>
              <div class="p-2.5 rounded-xl bg-slate-950 font-mono text-cyan-300 border border-slate-800 break-all select-all">${escapeHtml(rec.path || '')}</div>
            </div>

            <div class="grid grid-cols-2 gap-2">
              <div>
                <div class="text-slate-400 text-[11px] mb-1">Client Model</div>
                <div class="p-2 rounded-lg bg-slate-950 font-mono text-indigo-300 border border-slate-800 truncate">${escapeHtml(rec.client_model || '-')}</div>
              </div>
              <div>
                <div class="text-slate-400 text-[11px] mb-1">Backend Model</div>
                <div class="p-2 rounded-lg bg-slate-950 font-mono text-slate-300 border border-slate-800 truncate">${escapeHtml(rec.backend_model || '-')}</div>
              </div>
            </div>

            <div class="grid grid-cols-2 gap-2">
              <div>
                <div class="text-slate-400 text-[11px] mb-1">Account</div>
                <div class="p-2 rounded-lg bg-slate-950 font-mono text-slate-300 border border-slate-800 truncate" title="${escapeHtml(rec.account_email || '')}">${escapeHtml(rec.account_email || '-')}</div>
              </div>
              <div>
                <div class="text-slate-400 text-[11px] mb-1">Duration</div>
                <div class="p-2 rounded-lg bg-slate-950 font-mono text-amber-300 border border-slate-800 font-semibold">${escapeHtml(rec.duration_ms ?? 0)} ms</div>
              </div>
            </div>

            <div>
              <div class="text-slate-400 text-[11px] mb-1">Token Usage</div>
              <div class="p-2.5 rounded-xl bg-slate-950 font-mono border border-slate-800 flex items-center justify-around text-center">
                <div>
                  <div class="text-[10px] text-slate-500">TOTAL</div>
                  <div class="font-bold text-white text-sm">${totalTok}</div>
                </div>
                <div class="h-6 w-px bg-slate-800"></div>
                <div>
                  <div class="text-[10px] text-slate-500">PROMPT (↑)</div>
                  <div class="font-bold text-indigo-300 text-sm">${escapeHtml(rec.prompt_tokens || 0)}</div>
                </div>
                <div class="h-6 w-px bg-slate-800"></div>
                <div>
                  <div class="text-[10px] text-slate-500">COMPLETION (↓)</div>
                  <div class="font-bold text-emerald-300 text-sm">${escapeHtml(rec.completion_tokens || 0)}</div>
                </div>
                ${rec.thoughts_tokens ? `
                <div class="h-6 w-px bg-slate-800"></div>
                <div>
                  <div class="text-[10px] text-purple-400">THOUGHTS (🧠)</div>
                  <div class="font-bold text-purple-300 text-sm">${escapeHtml(rec.thoughts_tokens)}</div>
                </div>` : ''}
              </div>
            </div>
          </div>
        </div>
      `;

      modal.classList.remove('hidden');
    }

    function closeTrafficDetailModal() {
      const modal = document.getElementById('trafficDetailModal');
      if (modal) modal.classList.add('hidden');
      selectedTrafficRecord = null;
    }

    function copySelectedTrafficCurl() {
      if (!selectedTrafficRecord) return;
      const rec = selectedTrafficRecord;
      const origin = window.location.origin;
      const safePath = String(rec.path || '/v1/chat/completions');
      const payloadJson = JSON.stringify({
        model: rec.client_model || 'gemini-2.5-flash',
        messages: [{ role: 'user', content: 'Hello' }]
      }).replace(/'/g, "'\\''");
      const curlCmd = `curl -X ${rec.method || 'POST'} "${origin}${safePath}" \\\n  -H "Content-Type: application/json" \\\n  -H "Authorization: Bearer your-api-key" \\\n  -d '${payloadJson}'`;
      copySnippetText(curlCmd, 'cURL command copied!');
    }

    async function clearTrafficLog() {
      try {
        const res = await fetch('/api/traffic/clear', { method: 'POST' });
        if (res.ok) {
          trafficRecords = [];
          trafficTableDirty = true;
          if (currentActiveTab === 'traffic') {
            renderTrafficTable();
          }
          updateTrafficBadge();
          showToast('Traffic history cleared', 'success');
        }
      } catch (e) {
        showToast('Failed to clear traffic: ' + e.message, 'error');
      }
    }

    // UI helpers: Mobile pool actions, playground mobile switch, copy helper
    function toggleMobilePoolActionsMenu() {
      const menu = document.getElementById('mobilePoolActionsMenu');
      if (menu) {
        menu.classList.toggle('hidden');
      }
    }

    document.addEventListener('click', (e) => {
      const menu = document.getElementById('mobilePoolActionsMenu');
      const trigger = document.getElementById('mobilePoolActionsTrigger');
      if (menu && !menu.classList.contains('hidden')) {
        if (!menu.contains(e.target) && !trigger?.contains(e.target)) {
          menu.classList.add('hidden');
        }
      }
    });

    function setPlaygroundMobileView(view) {
      const controlsCol = document.getElementById('playgroundControlsCol');
      const chatCol = document.getElementById('playgroundChatCol');
      const btnChat = document.getElementById('pgmViewChatBtn');
      const btnSettings = document.getElementById('pgmViewSettingsBtn');
      const activeBtnCls = 'flex-1 py-1.5 rounded-xl bg-indigo-600/40 text-indigo-200 border border-indigo-500/40 shadow-sm flex items-center justify-center space-x-1.5 transition font-semibold';
      const inactiveBtnCls = 'flex-1 py-1.5 rounded-xl text-slate-400 hover:text-white flex items-center justify-center space-x-1.5 transition font-medium';

      if (view === 'settings') {
        if (controlsCol) {
          controlsCol.classList.remove('hidden');
          controlsCol.classList.add('flex', 'lg:flex');
        }
        if (chatCol) {
          chatCol.classList.add('hidden', 'lg:flex');
          chatCol.classList.remove('flex');
        }
        if (btnSettings) btnSettings.className = activeBtnCls;
        if (btnChat) btnChat.className = inactiveBtnCls;
      } else {
        if (controlsCol) {
          controlsCol.classList.add('hidden', 'lg:flex');
          controlsCol.classList.remove('flex');
        }
        if (chatCol) {
          chatCol.classList.remove('hidden');
          chatCol.classList.add('flex', 'lg:flex');
        }
        if (btnChat) btnChat.className = activeBtnCls;
        if (btnSettings) btnSettings.className = inactiveBtnCls;
      }
    }

    function copySnippetText(text, msg = 'Copied to clipboard!') {
      copyToClipboard(text)
        .then(() => showToast(msg, 'success'))
        .catch(() => showToast('Failed to copy', 'error'));
    }

    function formatBytesHuman(bytes) {
      const b = Number(bytes) || 0;
      if (b < 1024) return `${b} B`;
      if (b < 1024 * 1024) return `${(b / 1024).toFixed(1)} KB`;
      if (b < 1024 * 1024 * 1024) return `${(b / (1024 * 1024)).toFixed(1)} MB`;
      return `${(b / (1024 * 1024 * 1024)).toFixed(2)} GB`;
    }

    function syncIntegrationSnippets() {
      const origin = window.location.origin;
      const portLabel = window.location.port ? `:${window.location.port}` : '';
      const qLabel = document.getElementById('quickConnectBaseUrlLabel');
      if (qLabel) qLabel.textContent = `Base URL (${portLabel || origin}/v1)`;

      ['codeOpenAiEndpoint', 'endpointUrlText'].forEach((id) => {
        const el = document.getElementById(id);
        if (el) el.textContent = `${origin}/v1`;
      });
      const anthEl = document.getElementById('codeAnthropicEndpoint');
      if (anthEl) anthEl.textContent = origin;

      ['codeCursor', 'codeCodexCli', 'codeRooCode', 'codeContinue', 'codeAider', 'codePython', 'codeGeminiNative', 'codeCloudflare'].forEach((id) => {
        const el = document.getElementById(id);
        if (!el) return;
        const tpl = el.dataset.originTemplate || el.textContent;
        el.dataset.originTemplate = tpl;
        el.textContent = tpl.replaceAll('http://localhost:8000', origin);
      });

      const liteLsEl = document.getElementById('codeLiteLs');
      if (liteLsEl && typeof getLiteLsPort === 'function') {
        const lp = getLiteLsPort();
        const tpl = liteLsEl.dataset.portTemplate || liteLsEl.textContent;
        liteLsEl.dataset.portTemplate = tpl;
        liteLsEl.textContent = tpl.replaceAll('45901', String(lp));
      }
    }

    async function loadSuiteStatus() {
      // 1. Cache Summary (show cleanable bytes matching cleaner.py default categories)
      try {
        const r = await fetch('/api/cache/summary');
        if (r.ok) {
          const d = await r.json();
          const badge = document.getElementById('ideCacheBloatBadge');
          if (badge) {
            const cats = d.categories || {};
            const cleanableKeys = ['electron_cache', 'crashes', 'presence', 'daemon', 'sidecar_data'];
            const cleanableBytes = cleanableKeys.reduce((acc, k) => acc + (cats[k]?.bytes || 0), 0);
            badge.textContent = formatBytesHuman(cleanableBytes);
            badge.title = `Cleanable: ${formatBytesHuman(cleanableBytes)} (excludes Brain ${cats.brain?.formatted || '0 B'} & Conversations ${cats.conversations?.formatted || '0 B'}; Total ${d.total_formatted || '0 B'})`;
          }
        }
      } catch (e) {
        console.debug('Failed to fetch cache summary', e);
      }

      // 2. AutoGuard & Launcher Status
      try {
        const r = await fetch('/api/patch/autoguard');
        if (r.ok) {
          const d = await r.json();
          const badge = document.getElementById('autoGuardStatusBadge');
          if (badge) {
            if (d.running) {
              badge.textContent = 'Guarded';
              badge.className = 'text-[10px] px-2 py-0.5 rounded-full bg-emerald-500/15 text-emerald-400 border border-emerald-500/30 font-mono font-semibold';
            } else {
              badge.textContent = 'Ready';
              badge.className = 'text-[10px] px-2 py-0.5 rounded-full bg-cyan-500/15 text-cyan-400 border border-cyan-500/30 font-mono font-semibold';
            }
          }
        }
      } catch (e) {
        console.debug('Failed to fetch autoguard status', e);
      }

      // 3. Zero-Patch IDE v2.6 Settings Status
      try {
        const r = await fetch('/api/patch/ide-settings');
        if (r.ok) {
          const d = await r.json();
          const badge = document.getElementById('ideSettingsStatusBadge');
          if (badge) {
            if (d.configured) {
              badge.textContent = 'Configured';
              badge.className = 'text-[10px] px-2 py-0.5 rounded-full bg-emerald-500/15 text-emerald-400 border border-emerald-500/30 font-mono font-semibold';
            } else if (d.exists) {
              badge.textContent = 'Unlinked';
              badge.className = 'text-[10px] px-2 py-0.5 rounded-full bg-amber-500/15 text-amber-400 border border-amber-500/30 font-mono font-semibold';
            } else {
              badge.textContent = 'Ready';
              badge.className = 'text-[10px] px-2 py-0.5 rounded-full bg-slate-800 text-slate-400 border border-slate-700 font-mono font-semibold';
            }
          }
        }
      } catch (e) {
        console.debug('Failed to fetch IDE settings status', e);
      }
    }

    async function triggerIdeSettingsApply() {
      try {
        const r = await fetch('/api/patch/ide-settings', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({}) });
        const d = await r.json();
        if (r.ok && d.success) {
          showToast(`IDE settings updated (${d.settings_file})`, 'success');
          loadSuiteStatus();
        } else {
          showToast(d.detail || d.error || 'Failed to update IDE settings', 'error');
        }
      } catch (e) {
        showToast('Failed to update IDE settings: ' + e.message, 'error');
      }
    }

    async function triggerIdeSettingsRestore() {
      try {
        const r = await fetch('/api/patch/ide-settings/restore', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({}) });
        const d = await r.json();
        if (r.ok && d.success) {
          showToast(`IDE settings restored (${d.status || 'ok'})`, 'info');
          loadSuiteStatus();
        } else {
          showToast(d.detail || d.error || 'Failed to restore IDE settings', 'error');
        }
      } catch (e) {
        showToast('Failed to restore IDE settings: ' + e.message, 'error');
      }
    }

    async function triggerCacheClean() {
      const btn = document.getElementById('cacheCleanBtn');
      if (btn) {
        btn.disabled = true;
        btn.innerHTML = '<i class="fa-solid fa-spinner fa-spin text-[10px]"></i><span>Purging...</span>';
      }
      try {
        const r = await fetch('/api/cache/clean', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({}) });
        const d = await r.json();
        if (d.success) {
          showToast(`Cleaned ${d.freed_formatted || '0 B'} (${d.deleted_files || 0} files removed)!`, 'success');
          loadSuiteStatus();
        } else {
          showToast('Failed to clean cache', 'error');
        }
      } catch (e) {
        showToast('Error cleaning cache: ' + e.message, 'error');
      } finally {
        if (btn) {
          btn.disabled = false;
          btn.innerHTML = '<i class="fa-solid fa-broom text-[10px]"></i><span>Purge Cache Now</span>';
        }
      }
    }

    async function triggerAutoGuardCheck() {
      try {
        const r = await fetch('/api/patch/autoguard/check', { method: 'POST' });
        const d = await safeReadJsonResponse(r);
        if (!r.ok || d.error) {
          showToast(d.detail || d.error || `AutoGuard check failed (${r.status})`, 'error');
          return;
        }
        if (d.repaired) {
          showToast(`AutoGuard repaired patch: ${d.reason}`, 'success');
        } else {
          showToast(`AutoGuard check complete: ${d.status || 'healthy'}`, 'info');
        }
        loadSuiteStatus();
      } catch (e) {
        showToast('AutoGuard check failed: ' + e.message, 'error');
      }
    }

    async function triggerLauncherInstall() {
      try {
        const r = await fetch('/api/patch/launcher/install', { method: 'POST' });
        const d = await safeReadJsonResponse(r);
        if (r.ok && d.success) {
          showToast('Non-destructive desktop launcher override installed!', 'success');
        } else {
          showToast(d.detail || d.error || 'Failed to install launcher', 'error');
        }
      } catch (e) {
        showToast('Failed to install launcher: ' + e.message, 'error');
      }
    }

    async function copyTunnelSnippet() {
      try {
        const r = await fetch('/api/tunnel/snippet');
        if (r.ok) {
          const d = await safeReadJsonResponse(r);
          copySnippetText(d.snippet, 'Copied Remote SSH Environment script to clipboard!');
        } else {
          showToast('Failed to generate snippet', 'error');
        }
      } catch (e) {
        showToast('Failed: ' + e.message, 'error');
      }
    }

    // Lazy tab/background state flags
    let _modelsLoaded = false;
    let _settingsLoaded = false;
    let _integrationsSynced = false;
    let _trafficStarted = false;
    let _bgStatusStarted = false;
    let _bgPollFailures = 0;

    function startBackgroundStatusChecks() {
      if (_bgStatusStarted) return;
      _bgStatusStarted = true;
      checkForSoftwareUpdates();
      updateCacheStats();
      checkAntigravityWebStatus();
      checkLiteLsStatus();
      setInterval(() => {
        if (!document.hidden && _bgPollFailures < 3) updateCacheStats();
      }, 15000);
      setInterval(() => {
        if (!document.hidden && _bgPollFailures < 3) {
          checkAntigravityWebStatus();
          checkLiteLsStatus();
        }
      }, 20000);
      setInterval(() => {
        if (!document.hidden && _bgPollFailures < 3 && currentActiveTab === 'settings') {
          loadSuiteStatus();
        }
      }, 15000);
      document.addEventListener('visibilitychange', () => {
        if (!document.hidden) {
          _bgPollFailures = 0;
          updateCacheStats();
          checkAntigravityWebStatus();
          checkLiteLsStatus();
          if (currentActiveTab === 'settings') {
            pollProcessStatus();
            loadSuiteStatus();
          } else if (currentActiveTab === 'traffic' && trafficTableDirty) {
            renderTrafficTable();
          }
        }
      });
    }

    // Progressive above-the-fold expansion: keep initial DOM tiny & never dump 9000px on 1px scroll
    let _accountsFullyExpanded = false;
    let _accountsExpanding = false;
    async function expandAllAccountsNow() {
      if (_accountsFullyExpanded || _accountsExpanding) return;
      _accountsExpanding = true;
      _accountsFullyExpanded = true;
      const c = document.getElementById('accountsContainer');
      if (c) c.classList.add('is-expanded');
      try {
        await _yieldToMain();
        if (rawAccountsData.length > 0 || rawProvidersData.length > 0) {
          renderAccounts();
        }
      } finally {
        _accountsExpanding = false;
      }
    }

    // Only auto-expand when the user genuinely scrolls down to the sentinel (not on 1px Lighthouse scroll)
    function _observeAccountsSentinel() {
      if (_accountsFullyExpanded || typeof IntersectionObserver === 'undefined') return;
      const sentinel = document.getElementById('accountsLoadMoreSentinel');
      if (!sentinel) return;
      if (sentinel.dataset.observed === '1') return;
      sentinel.dataset.observed = '1';
      const io = new IntersectionObserver((entries) => {
        for (const entry of entries) {
          if (entry.isIntersecting) {
            io.disconnect();
            expandAllAccountsNow();
            break;
          }
        }
      }, { rootMargin: '120px 0px', threshold: 0.01 });
      io.observe(sentinel);
    }

    // Init: consume preloaded parallel promises immediately (zero waterfall!)
    async function bootstrapDashboard() {
      initTabFromHash();
      initAutoRefresh();
      const view = currentActiveTab || 'accounts';
      // Start accounts loading immediately in parallel with bootstrap
      if (view === 'accounts') {
        loadAccounts();
      }
      const pBoot = window.__initBootstrapP; window.__initBootstrapP = null;
      try {
        const res = await (pBoot || fetch('/api/bootstrap?view=' + encodeURIComponent(view)));
        if (res && res.ok) {
          const data = await res.json();
          if (typeof data.privacy_mode === 'boolean') {
            privacyModeEnabled = data.privacy_mode;
            localStorage.setItem('agy_privacy_mode', String(privacyModeEnabled));
          }
        }
      } catch (e) {}
      updatePrivacyModeButton();
      // Defer background polls strictly to first user interaction or 15s idle (prevents mid-audit CPU spikes)
      setTimeout(startBackgroundStatusChecks, 15000);
    }

    // Reuse pre-fetched initial data if dashboard.js was lazy-loaded by dashboard-core.min.js
    if (window.__coreData && Array.isArray(window.__coreData.accounts) && window.__coreData.accounts.length > 0) {
      rawAccountsData = window.__coreData.accounts;
      rawProvidersData = window.__coreData.providers || rawProvidersData;
      cliActiveInfo = window.__coreData.cliActiveInfo || cliActiveInfo;
      cliActiveAccountId = window.__coreData.cliActiveAccountId ?? cliActiveAccountId;
      standaloneActiveAccountId = window.__coreData.standaloneActiveAccountId ?? standaloneActiveAccountId;
      ideActiveAccountId = window.__coreData.ideActiveAccountId ?? ideActiveAccountId;
      currentRoutingStrategy = window.__coreData.routingStrategy || currentRoutingStrategy;
      if (window.__coreData.routing) rawRoutingSettings = window.__coreData.routing;
      if (typeof window.__coreData.privacyMode === 'boolean') privacyModeEnabled = window.__coreData.privacyMode;
    }
    bootstrapDashboard();
    window.addEventListener('pointerdown', () => { _ensureModalsLoaded(); startBackgroundStatusChecks(); }, { once: true, passive: true });
    window.addEventListener('keydown', () => { _ensureModalsLoaded(); startBackgroundStatusChecks(); }, { once: true, passive: true });