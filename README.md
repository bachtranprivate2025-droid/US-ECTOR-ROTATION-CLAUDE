# US Sector Rotation (Claude)

Dashboard xoay vòng ngành Mỹ: 11 ETF sector chính + 39 ETF sub-section (gồm 5 ETF bitcoin/crypto; đã bỏ các mã trùng chức năng hoặc thanh khoản thấp 08/12/2026), có chế độ **Pre-market** và **Phiên chính**.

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
