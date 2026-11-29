/* Cello Trading - logika UI (Alpine.js + lightweight-charts). */

function formatRp(v) {
  const n = Number(v || 0);
  return new Intl.NumberFormat('id-ID', {
    style: 'currency', currency: 'IDR', maximumFractionDigits: 0,
  }).format(n);
}

function wsUrl() {
  const proto = location.protocol === 'https:' ? 'wss://' : 'ws://';
  return proto + location.host + '/ws';
}

/* ------------------------------------------------------------------ */
/* Dashboard                                                           */
/* ------------------------------------------------------------------ */

function dashboard() {
  return {
    state: {
      profit_today: 0, balance: 0, payout_pct: 0, state: 'IDLE',
      server_status: '-', runtime_seconds: 0, current_bid: null,
      trades: [], last_error: null, last_decision: null, asset_ric: '',
      interval_seconds: 5, mode: 'mock',
    },
    chart: null,
    candleSeries: null,
    ws: null,

    async init() {
      this.initChart();
      try {
        const r = await fetch('/state');
        const snap = await r.json();
        this.state = Object.assign(this.state, snap);
        this.pushCandles();
        // Konfigurasi belum lengkap -> langsung layar pengaturan.
        if (snap.config_complete === false) {
          location.href = '/settings';
          return;
        }
      } catch (e) { /* server belum siap */ }
      this.connectWs();
      // Fallback: bila WS putus, poll /state tiap 2 detik supaya dashboard
      // tetap update (mis. lewat proxy yang memblokir WebSocket).
      setInterval(async () => {
        if (!this.ws || this.ws.readyState !== 1) {
          try {
            const r = await fetch('/state');
            const snap = await r.json();
            this.state = Object.assign(this.state, snap);
            this.pushCandles();
          } catch (e) { /* abaikan */ }
        }
      }, 2000);
    },

    initChart() {
      const el = document.getElementById('chart');
      if (!el || typeof LightweightCharts === 'undefined') return;
      this.chart = LightweightCharts.createChart(el, {
        layout: { background: { color: '#0f172a' }, textColor: '#94a3b8' },
        grid: {
          vertLines: { color: 'rgba(51,65,85,.35)' },
          horzLines: { color: 'rgba(51,65,85,.35)' },
        },
        crosshair: { mode: LightweightCharts.CrosshairMode.Normal },
        rightPriceScale: { borderColor: '#1e293b' },
        timeScale: { borderColor: '#1e293b', timeVisible: true, secondsVisible: true },
        width: el.clientWidth, height: 460,
      });
      this.candleSeries = this.chart.addCandlestickSeries({
        upColor: '#34d399', downColor: '#f43f5e',
        borderVisible: false,
        wickUpColor: '#34d399', wickDownColor: '#f43f5e',
      });
    },

    pushCandles() {
      if (!this.candleSeries || !this.state.candles) return;
      const data = this.state.candles
        .filter(c => c && typeof c.start === 'number')
        .map(c => ({
          time: Math.floor(c.start),
          open: c.open, high: c.high, low: c.low, close: c.close,
        }));
      // gabungkan candle berjalan (duplikat waktu akan menimpa)
      if (data.length) this.candleSeries.setData(data);
    },

    connectWs() {
      try {
        this.ws = new WebSocket(wsUrl());
      } catch (e) {
        setTimeout(() => this.connectWs(), 2000);
        return;
      }
      this.ws.onmessage = (ev) => {
        try {
          const snap = JSON.parse(ev.data);
          this.state = Object.assign(this.state, snap);
          this.pushCandles();
        } catch (e) { /* abaikan */ }
      };
      this.ws.onclose = () => setTimeout(() => this.connectWs(), 2000);
      this.ws.onerror = () => { try { this.ws.close(); } catch (e) {} };
    },

    async stopSession() {
      try {
        await fetch('/stop', { method: 'POST' });
      } catch (e) { /* abaikan */ }
    },

    formatRp,
    formatRuntime(s) {
      s = Math.floor(Number(s || 0));
      const h = String(Math.floor(s / 3600)).padStart(2, '0');
      const m = String(Math.floor((s % 3600) / 60)).padStart(2, '0');
      const ss = String(s % 60).padStart(2, '0');
      return h + ':' + m + ':' + ss;
    },
    formatTime(ts) {
      if (!ts) return '-';
      return new Date(ts * 1000).toLocaleTimeString('id-ID', { hour12: false });
    },
    decisionText() {
      const d = this.state.last_decision;
      if (!d) return '-';
      return (d.direction ? d.direction.toUpperCase() : 'REJECT') +
        ' (' + Number(d.confidence || 0).toFixed(2) + ')';
    },
    resultClass(r) {
      return {
        win: 'text-emerald-400', loss: 'text-rose-400',
        draw: 'text-amber-300', pending: 'text-slate-400',
        unknown: 'text-slate-500', rejected: 'text-orange-400',
      }[r] || 'text-slate-400';
    },
    stateBadgeClass() {
      const s = this.state.state;
      if (s === 'STOPPED') return 'text-rose-400';
      if (s === 'IN_TRADE' || s === 'SETTLE') return 'text-amber-300';
      if (s === 'ARMED') return 'text-emerald-400';
      return 'text-slate-200';
    },
  };
}

/* ------------------------------------------------------------------ */
/* Halaman pengaturan                                                  */
/* ------------------------------------------------------------------ */

function settingsPage() {
  return {
    form: {},
    status: '',
    statusKind: '', // ok | err | info
    testing: false,
    testOk: false,

    async init() {
      try {
        const r = await fetch('/state');
        const snap = await r.json();
        this.form = Object.assign({}, snap.settings || {});
        if (this.form.password === '***') this.form.password = '';
      } catch (e) {
        this.status = 'Gagal memuat pengaturan';
        this.statusKind = 'err';
      }
    },

    async save() {
      this.status = 'Menyimpan...';
      this.statusKind = 'info';
      try {
        const payload = Object.assign({}, this.form);
        if (!payload.password) delete payload.password;
        const r = await fetch('/settings', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
        });
        if (!r.ok) throw new Error(await r.text());
        const data = await r.json();
        if (data.session_stopped) {
          this.status = 'Tersimpan — sesi lama dihentikan. Tekan Mulai untuk memakai konfigurasi baru.';
          this.statusKind = 'info';
          this.testOk = false; // tes koneksi ulang dengan konfigurasi baru
        } else {
          this.status = 'Tersimpan';
          this.statusKind = 'ok';
        }
      } catch (e) {
        this.status = 'Gagal menyimpan: ' + e.message;
        this.statusKind = 'err';
      }
    },

    async testConnection() {
      this.testing = true;
      this.status = 'Menguji koneksi (login tanpa order)...';
      this.statusKind = 'info';
      try {
        // simpan dulu supaya tes memakai kredensial terbaru
        await this.save();
        const r = await fetch('/test-connection', { method: 'POST' });
        const data = await r.json();
        if (data.ok) {
          this.testOk = true;
          this.status = 'Koneksi berhasil - tombol Mulai aktif';
          this.statusKind = 'ok';
        } else {
          this.testOk = false;
          this.status = 'Koneksi gagal: ' + (data.detail || 'tidak diketahui');
          this.statusKind = 'err';
        }
      } catch (e) {
        this.testOk = false;
        this.status = 'Koneksi gagal: ' + e.message;
        this.statusKind = 'err';
      }
      this.testing = false;
    },

    async start() {
      if (!this.testOk) return;
      try {
        const r = await fetch('/start', { method: 'POST' });
        const data = await r.json();
        if (data.ok) {
          location.href = '/';
        } else {
          this.status = 'Gagal mulai: ' + (data.detail || '');
          this.statusKind = 'err';
        }
      } catch (e) {
        this.status = 'Gagal mulai: ' + e.message;
        this.statusKind = 'err';
      }
    },

    statusClass() {
      return {
        ok: 'text-emerald-400', err: 'text-rose-400', info: 'text-slate-400',
      }[this.statusKind] || 'text-slate-400';
    },
  };
}
