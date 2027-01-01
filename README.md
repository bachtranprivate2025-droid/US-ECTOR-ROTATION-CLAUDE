# US Sector Rotation (Claude)

Dashboard xoay vòng ngành Mỹ: 11 ETF sector chính + 47 ETF sub-section chia 20 nhóm ngành, mỗi nhóm ≥ 2 ETF để đối chiếu (gồm 5 ETF bitcoin/crypto), có chế độ **Pre-market** và **Phiên chính**.

- Performance ngày / 3D / 1W / 1M, RS vs SPY, điểm RS đa khung, Sức mạnh /5, nhãn Rotation
- RS vs SPY 10 phiên, Relative RVOL, A/D proxy (price-volume)
- ETF Net Flow 10 phiên (USD thực) từ ETFIQ
- Bản đồ leader kiểu Finbox: ~10 top holdings/ETF ngành, RS Rating 1–99, tab RS Rating / Biến động giá, gắn nhãn BYBIT nếu có Stock Perp
- Ngày BCTC của cổ phiếu đại diện (TradingView), mã perpetual Bybit (Stock / ETF)
- Pre-market: Perf pre, RS pre cùng nến 5 phút với SPY, rotation tạm thời, điểm PRE trên chart

## Trang Intraday (`intraday.html`)

Bản đồ performance ngành **theo từng phút** trong phiên, chọn được ngày:

- Line chart perf % hoặc RS vs SPY, gốc = đóng cửa hôm trước hoặc mở cửa 09:30, có/không pre-market, nến 1′/5′
- Kéo chuột trên chart để chọn khung giờ (perf tính lại từ đầu khung), nút nhanh 30′ đầu / 1h đầu / Sáng / Chiều / 1h cuối
- Bảng xếp hạng tại thời điểm rê chuột (15′ momentum, Δ hạng 30′), Replay cả phiên
- Heatmap rotation 15′/30′/60′, thẻ rotation từng khung (ngưỡng ngày × √(phút/390)), lịch sử đổi ngôi #1
- **Lịch sử nhiều phiên**: heatmap 5/10/20/tất cả phiên theo khung trong ngày (cả ngày, pre-market, 30′ đầu, 1h đầu, sáng, chiều, 1h cuối), số lần #1 / bét, rotation từng phiên — đọc `summary.json` (nến 15′ của mọi phiên đã lưu)

Dữ liệu: `scripts/build_intraday.py` (Yahoo nến 1 phút, 04:00–16:00 ET).

- Live: *Live data loop* build `intraday-live.json` cùng lúc với `rotation.json` (~2 phút/lần, nhánh `live-data`)
- Ngày đã đóng cửa: workflow *Intraday archive* lưu `YYYY-MM-DD.json` + `index.json` vào nhánh `intraday-data` (giữ 90 ngày). Lần đầu chạy tay với `days = 29` để backfill ~1 tháng (Yahoo chỉ giữ nến 1 phút ~30 ngày).

Chạy thử offline: `python scripts/build_intraday.py --mock --now 2026-12-01T13:47 --archive data/intraday --live data/intraday/live.json` rồi mở `http://localhost:8000/intraday.html`.

## Nguồn dữ liệu

| Dữ liệu | Nguồn |
|---|---|
| Giá ETF ngày + nến 5 phút pre-market | Yahoo Finance chart API |
| ETF Net Flow | [ETFIQ Open Data](https://etfiq.com/data/) (`/data/flows/funds/<ticker>.json`) |
| Ngày BCTC | TradingView scanner |
| Perpetual | Bybit v5 instruments-info (nếu bị chặn IP thì dùng snapshot trong `config/universe.json`) |

## Cách chạy

Trang tĩnh (`index.html`) đọc `data/rotation.json`. File dữ liệu do **GitHub Actions** tạo (`.github/workflows/update.yml`):

- mỗi 5 phút, thứ 2–6, 04:00 ET → 16:00 ET (lịch của GitHub có thể trễ vài phút)
- 1 lần sau đóng cửa và 1 lần thứ 7

Mỗi lần chạy: `python scripts/build_data.py` → build `_site` → deploy GitHub Pages. Nếu Yahoo lỗi, job dừng và bản cũ vẫn online.

### Bật GitHub Pages (một lần)

Settings → Pages → **Build and deployment → Source: GitHub Actions**. Sau đó vào tab Actions → *Update rotation data* → **Run workflow**.

Trang: `https://bachtranprivate2025-droid.github.io/US-ECTOR-ROTATION-CLAUDE/`

### Chạy thử offline

```bash
python scripts/build_data.py --mock --now 2026-11-16T07:50   # dữ liệu giả, giờ New York
python -m http.server 8000                                    # mở http://localhost:8000
```

## Tuỳ chỉnh

- Danh mục ETF, cổ phiếu đại diện, `leaders` (mã cho bản đồ leader), chủ đề catalyst, mã BCTC: `config/universe.json`
- Ngưỡng rotation, công thức điểm: đầu file `scripts/build_data.py`

Lưu ý: GitHub tự tắt lịch chạy của repo public nếu repo không có commit nào trong 60 ngày — khi đó vào Actions bấm *Enable workflow*.
## Trang Cross-Asset (`cross-asset.html`)

Bảng tracking ETF **Hàng hoá · Crypto · Thế giới** (55 ETF, 23 nhóm, mỗi nhóm ≥ 2 ETF để đối chiếu), cùng engine với dashboard ngành:

- Perf D / 3D / 1W / 1M / 3M / YTD, RS vs SPY từng khung, Score (0,15·D + 0,35·1W + 0,5·1M), Sức mạnh /5, nhãn Rotation, RS 10 phiên, RVOL
- Trend MA20/50/200 (Uptrend / Hồi phục / Điều chỉnh / Downtrend), cách đỉnh 52 tuần, Net flow 10 phiên (ETFIQ)
- Bảng sức mạnh theo nhóm + cột **Đối chiếu** (mọi ETF trong nhóm cùng dấu RS 1W), rotation alert từng lớp tài sản, chart perf/RS 15 hoặc 100 phiên
- Mã Bybit: perp tài sản gốc (BTC, ETH, SOL, XRP, XAUT, PAXG, XAU, XAG) và perp của chính ETF (IBIT, EWJ, EWT, EWY, EWZ — snapshot 09/12/2026 trong config, tự kiểm lại với Bybit mỗi lần build và khi mở trang)
- Có Pre-market như trang chính

Dữ liệu: `scripts/build_cross_asset.py` → `data/cross_asset.json` (bước riêng trong *Update rotation data*, lỗi không làm hỏng deploy) và `cross_asset.json` trên nhánh `live-data` (Live data loop). Danh mục: `config/cross_asset.json`.

Chạy thử offline: `python scripts/build_cross_asset.py --mock --now 2026-12-08T11:00` rồi mở `http://localhost:8000/cross-asset.html`.

## Trang Daily Bias (`daily-bias.html`)

Bias trong ngày của **SPY · QQQ · DIA**: giá dễ quét đỉnh (PDH) hay đáy (PDL) hôm qua, xác suất bao nhiêu.

- **Call tối trước**: vị trí đóng cửa trong range + đóng so với value area 70% (nến 30 phút, 40 bin). **9:30**: mục tiêu = đầu range gần giá mở cửa nhất. **10:00**: nến 30 phút đầu xác nhận hoặc bỏ
- **Xác suất live**: khoảng cách ÷ biên độ kỳ vọng (`RANGE_W`: ATR14 + VIX đóng cửa hôm trước) ÷ √(phần chuyển động còn lại, `LEFT`), đường cong `CURVE` trong `scripts/build_bias.py`, đo trên 64.297 trạng thái nửa giờ (SPY, QQQ 07/2020–12/2026; DIA 01/2023–12/2026)
- **3 khung D · W · M** (`tf_block`): cùng luật call trên tuần và tháng đã đóng → PWH/PWL, PMH/PML; xác suất tới hết tuần/tháng theo `CURVE_HTF`. Backtest: cùng chiều không làm call ngày đúng hơn nên chỉ đặt cạnh nhau, không lọc
- **Nền thị trường** (−4…+4): RSP vs SPY, breadth S&P 500, số ngành có đa số mã trên MA50 (từ `rotation.json`), VIX + VIX3M. Backtest 2007–2026: không làm call PDH/PDL đúng hơn nên không đổi hướng bias; VIX chỉ dùng để tính biên độ
- Tỉ lệ theo trạng thái (hằng số `CAL` trong trang) đo trên 4.160 phiên. Bias không dự đoán hướng đóng cửa (~50/50)
- Chế độ thị trường (QQQ/SPY so với MA200, MA50), tín hiệu swing từ Pullback & Downtrend Playbook, bối cảnh cross-asset (chưa backtest, không cộng vào bias), lịch tin Mỹ (ForexFactory), nhật ký tự chấm ~55 phiên gần nhất

Dữ liệu: `scripts/build_bias.py` → `data/bias.json` (*Update rotation data*) và `bias.json` trên nhánh `live-data` mỗi phút (Live data loop; lịch sử chậm được cache 30 phút). Ngày nghỉ lễ NYSE: hằng `HOLIDAYS`, cần thêm năm mới mỗi năm.
