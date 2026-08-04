# Phase 2: Athena Command Center
## Web Interface + Learning Engine for Backtest Optimization

Welcome to Phase 2! This document covers the complete setup and usage of the web-based command center for the VIX mean-reversion backtest system.

---

## What's Included

### 1. **FastAPI Backend** (`api/athena_api.py`)
- REST API endpoints for backtest execution
- Background task management
- Real-time status polling
- Genetic algorithm orchestration

### 2. **React Frontend** (`web/frontend/`)
- Modern dashboard UI with Tailwind CSS
- Real-time performance metrics
- Equity curve visualization (Recharts)
- Trade history table with sorting/pagination
- Genetic algorithm progress tracker
- Live execution logs

### 3. **Learning Engine** (`api/learning_engine.py`)
- Genetic algorithm for parameter evolution
- Fitness function: Profit Factor × √(Trade Count) × Win Rate
- Population-based evolution (50 generations × 100 configs default)
- Automatic configuration ranking

---

## Quick Start (5 minutes)

### Prerequisites
- Python 3.10+ with pip
- Node.js 18+ with npm
- IB Gateway running on localhost:4002 (for data fetching)

### Step 1: Install Backend Dependencies

```bash
cd athena_protocol/api
pip install -r requirements.txt
```

### Step 2: Start FastAPI Server

```bash
cd athena_protocol/api
python -m uvicorn athena_api:app --reload --port 8000
```

Expected output:
```
INFO:     Uvicorn running on http://127.0.0.1:8000
INFO:     Application startup complete
```

### Step 3: Install Frontend Dependencies

```bash
cd athena_protocol/web/frontend
npm install
```

### Step 4: Start React Dev Server

```bash
npm run dev
```

Expected output:
```
VITE v5.0.8  ready in 123 ms

➜  Local:   http://localhost:5173/
```

### Step 5: Open Dashboard

Open your browser to: **http://localhost:5173/**

You should see the Athena Command Center dashboard with:
- Configuration panel on the left
- Performance cards in the center
- Tabs for "Backtest Dashboard" and "Learning Engine"

---

## Usage Guide

### Running a Single Backtest

1. **Configure** (left panel):
   - Set start date: `2026-03-01`
   - Set end date: `2026-05-06`
   - Select mode: `Single Backtest`
   - Toggle tickers: VIX, SPX
   - Optional: Enable GPU acceleration

2. **Execute**: Click **▶ Run Backtest**

3. **Monitor**:
   - Progress bar updates in real-time
   - Performance cards populate (Win Rate, Profit Factor, Total P&L, Trades)
   - Equity curve renders live
   - Execution logs appear at bottom

4. **Results**:
   - Equity curve chart shows cumulative P&L over time
   - Exit reason pie chart breaks down trade closure methods
   - Trade history table shows all completed trades
   - Click table headers to sort by P&L, hold time, etc.

### Running Grid Search

1. **Configure**:
   - Same as single backtest
   - Set mode to: `Grid Search`

2. **Execute**: Click **▶ Run Backtest**

3. **Monitor**: 
   - Logs show progression through parameter combinations
   - Progress bar indicates overall completion

4. **Results**:
   - Dashboard shows best-performing configuration
   - Equity curve, metrics, and trades reflect optimal parameters

### Running Genetic Algorithm

1. **Switch tab**: Click **Learning Engine** tab at top

2. **Configure**:
   - Start date, end date (same historical window)
   - Generations: 50 (default, can adjust 10-100)
   - Population size: 100 (adjust 20-200)
   - Mutation rate: 0.05 (5%, typical range 0.01-0.1)
   - Optional: Enable GPU

3. **Execute**: Click **▶ Start Learning**

4. **Monitor**:
   - Evolution progress card shows current generation
   - Best fitness score updates each generation
   - Progress bar shows completion %

5. **Results**:
   - Top 10 configurations appear at bottom
   - Each shows parameter values and fitness score
   - Click any config to inspect its specific parameters

---

## API Endpoints

### Backtest Endpoints

**POST /api/run-backtest**
```json
Request:
{
  "start_date": "2026-03-01",
  "end_date": "2026-05-06",
  "mode": "single",
  "tickers": ["VIX", "SPX"],
  "use_gpu": false
}

Response:
{
  "run_id": "a1b2c3d4",
  "status": "queued"
}
```

**GET /api/results/{run_id}**
```json
Response (while running):
{
  "status": "running",
  "progress": 0.65,
  "run_id": "a1b2c3d4"
}

Response (completed):
{
  "status": "completed",
  "results": {
    "config": {...},
    "trades": [...],
    "metrics": {
      "total_trades": 42,
      "win_rate_pct": 71.4,
      "profit_factor": 2.15,
      ...
    },
    "summary": {...}
  }
}
```

### Learning Endpoints

**POST /api/learn**
```json
Request:
{
  "start_date": "2026-03-01",
  "end_date": "2026-05-06",
  "generations": 50,
  "population_size": 100,
  "mutation_rate": 0.05,
  "use_gpu": false
}

Response:
{
  "learning_id": "xyz789",
  "status": "queued"
}
```

**GET /api/learn/{learning_id}**
```json
Response:
{
  "status": "running",
  "progress": 0.45,
  "current_generation": 22,
  "best_fitness": 6.78,
  "top_10": [
    {
      "config": {
        "bb_period": 22,
        "bb_std_multiplier": 2.0,
        ...
      },
      "fitness": 8.43
    },
    ...
  ]
}
```

---

## Architecture

```
┌─────────────────────────────────────────────────────┐
│         Browser (React Frontend)                    │
│  http://localhost:5173                              │
├─────────────────────────────────────────────────────┤
│  - ConfigPanel (date pickers, mode selector)       │
│  - PerformanceCards (Win Rate, PF, P&L, Trades)    │
│  - EquityCurveChart (Recharts LineChart)           │
│  - ExitReasonPie (trade exit breakdown)            │
│  - TradesTable (sortable, paginated)               │
│  - LogViewer (real-time execution logs)            │
│  - LearningStatus (GA progress)                     │
└─────────────────────────────────────────────────────┘
          ↑
          │ HTTP/REST + JSON
          ↓
┌─────────────────────────────────────────────────────┐
│    FastAPI Backend (athena_api.py)                 │
│    http://localhost:8000                            │
├─────────────────────────────────────────────────────┤
│  POST /api/run-backtest → Background Task          │
│  GET /api/results/{run_id} → Poll Results          │
│  POST /api/learn → GA Background Task              │
│  GET /api/learn/{learning_id} → GA Progress        │
└─────────────────────────────────────────────────────┘
          ↑
          │ Python function calls
          ↓
┌─────────────────────────────────────────────────────┐
│    Backtest Engine (Phase 1)                        │
│    - backtest_driver.py                             │
│    - backtest_engine.py                             │
│    - data_loaders.py                                │
│    - learning_engine.py (GA)                        │
└─────────────────────────────────────────────────────┘
```

---

## File Structure

```
athena_protocol/
├── api/
│   ├── athena_api.py           (FastAPI server + endpoints)
│   ├── learning_engine.py      (Genetic algorithm)
│   └── requirements.txt         (Python dependencies)
│
├── web/
│   └── frontend/
│       ├── src/
│       │   ├── components/
│       │   │   ├── AthenaDashboard.tsx     (Main layout)
│       │   │   ├── ConfigPanel.tsx         (Config UI)
│       │   │   ├── PerformanceCards.tsx    (Metrics)
│       │   │   ├── EquityCurveChart.tsx    (Equity curve)
│       │   │   ├── ExitReasonPie.tsx       (Exit breakdown)
│       │   │   ├── TradesTable.tsx         (Trade history)
│       │   │   ├── LogViewer.tsx           (Logs)
│       │   │   └── LearningStatus.tsx      (GA progress)
│       │   ├── api.ts                       (HTTP client)
│       │   ├── App.tsx                      (Root component)
│       │   ├── index.tsx                    (Entry point)
│       │   └── index.css                    (Tailwind styles)
│       ├── index.html
│       ├── package.json
│       ├── vite.config.ts
│       ├── tailwind.config.js
│       ├── postcss.config.js
│       ├── tsconfig.json
│       └── .env.example
│
├── brain/                       (Phase 1 backtest driver)
│   ├── backtest_driver.py
│   ├── backtest_engine.py
│   ├── backtest_config.py
│   ├── position_tracker.py
│   ├── data_loaders.py
│   └── athena_vol_signals.py
│
├── backtest_results/            (Output directory)
│   ├── backtest_*.json
│   ├── grid_search_*.json
│   └── learning_evolution_*.json
│
└── PHASE2_README.md            (This file)
```

---

## Troubleshooting

### API Connection Failed
**Error**: "API status: ✗ Offline"

**Fix**:
1. Ensure FastAPI is running on port 8000
2. Check browser console for CORS errors
3. Verify proxy config in `vite.config.ts`

### No Data Returned from Backtest
**Error**: "No data available"

**Fix**:
1. Ensure IB Gateway is running on localhost:4002
2. Verify VIX data subscription is active
3. Check cached data exists in `athena_protocol/data/backtest_data/`

### React Build Errors
**Error**: "TypeScript errors in components"

**Fix**:
```bash
cd web/frontend
npm install
npm run build  # See detailed errors
```

### Learning Algorithm Too Slow
**Info**: GA with 50 generations × 100 population = 5,000 backtests
- Expected time: 30-90 minutes (CPU) / 10-20 minutes (GPU)

**Optimization**:
- Reduce generations to 20-30 for testing
- Reduce population_size to 50
- Enable GPU: toggle `--use-gpu` flag

---

## Performance Tuning

### Single Backtest
- 1-year data: 5-10 seconds (CPU) / 1-2 seconds (GPU)
- 6-month data: 2-5 seconds (CPU) / 0.5-1 second (GPU)

### Grid Search
- 2,187 combinations: 30-60 minutes (CPU) / 10-20 minutes (GPU)
- Parallelization: Uses all CPU cores automatically

### Genetic Algorithm
- 50 generations × 100 population: 50,000 backtests
- Estimated time: 1-3 hours (CPU) / 30-60 min (GPU)

### Speeding Up
1. **Enable GPU**: Toggle `--use-gpu` (requires CUDA)
2. **Reduce data**: Use smaller date ranges for GA
3. **Smaller population**: Reduce population_size parameter
4. **Fewer generations**: Reduce generations parameter

---

## Next Steps

### Phase 2B: Enhancements (Optional)
- [ ] WebSocket for real-time log streaming (vs. polling)
- [ ] Multi-run comparison (side-by-side backtest results)
- [ ] Parameter heatmap (2D sensitivity analysis)
- [ ] Trade playback (step through entries/exits)
- [ ] Configuration templates (save/load presets)
- [ ] Results history (archive all backtests)

### Phase 3: Multi-Brain System
Once Phase 2 is stable:
1. Build SPX 24x5 extended-hours brain (complementary)
2. Create Global Registry (shared state between brains)
3. Implement regime switching (VIX ↔ SPX coordination)
4. Dual-brain backtest (simultaneous optimization)

---

## Support

**Dashboard not loading?**
- Check browser console (F12 → Console)
- Verify API health: `curl http://localhost:8000/health`

**Backtest hung?**
- Check logs in bottom panel
- Monitor API logs in terminal running `uvicorn`
- Default timeout: 1 hour per backtest

**Learning taking too long?**
- Monitor generation progress in right panel
- Reduce population_size or generations
- Enable GPU if available

---

**Build Status**: ✅ Complete & Ready to Use
**Frontend**: React 18 + TypeScript + Tailwind CSS + Recharts
**Backend**: FastAPI + Pydantic + Background Tasks
**Learning**: Genetic Algorithm + Parallel Evaluation

Enjoy the Athena Command Center! 🚀

