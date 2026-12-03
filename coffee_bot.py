#!/usr/bin/env python3
"""
Bot theo dõi giá cà phê nội địa (https://giacaphe.com/gia-ca-phe-noi-dia/) -> Telegram.

- Báo cáo hằng ngày lúc 07:00 (giờ Việt Nam).
- Cảnh báo ngay khi giá một thị trường lệch >= ALERT_THRESHOLD_PERCENT (mặc định 5%)
  so với mốc tham chiếu (giá lúc báo cáo sáng hoặc lần cảnh báo gần nhất).
  Từ STRONG_THRESHOLD_PERCENT (mặc định 10%) được gắn nhãn "RẤT MẠNH".

Mỗi lần chạy = 1 lượt kiểm tra rồi thoát (phù hợp GitHub Actions / cron).
Dùng --loop nếu muốn chạy liên tục trên máy cá nhân.
"""

from __future__ import annotations

import argparse
import html
import json
import logging
import os
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import requests
from lxml import html as lhtml

VN_TZ = timezone(timedelta(hours=7))
TARGET_URL = "https://giacaphe.com/gia-ca-phe-noi-dia/"
COFFEE_MARKETS = ("Đắk Lắk", "Lâm Đồng", "Gia Lai", "Đắk Nông")
FAIL_WARN_AFTER = 6  # số lượt lấy dữ liệu lỗi liên tiếp trước khi báo lỗi lên Telegram

BASE_DIR = Path(__file__).resolve().parent
STATE_FILE = BASE_DIR / "state.json"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "vi-VN,vi;q=0.9,en-US;q=0.8,en;q=0.7",
}

log = logging.getLogger("coffee-bot")


# --------------------------------------------------------------------------- #
# Cấu hình
# --------------------------------------------------------------------------- #
@dataclass
class Config:
    token: str
    chat_id: str
    alert_pct: float
    strong_pct: float
    daily_hm: Tuple[int, int]
    interval: int

    @classmethod
    def from_env(cls) -> "Config":
        h, m = os.getenv("DAILY_REPORT_TIME", "07:00").strip().split(":")
        return cls(
            token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
            chat_id=os.getenv("TELEGRAM_CHAT_ID", "").strip(),
            alert_pct=float(os.getenv("ALERT_THRESHOLD_PERCENT") or 5),
            strong_pct=float(os.getenv("STRONG_THRESHOLD_PERCENT") or 10),
            daily_hm=(int(h), int(m)),
            interval=int(os.getenv("CHECK_INTERVAL_SECONDS") or 300),
        )


def load_env_file(path: Path) -> None:
    """Đọc file .env đơn giản (KEY=VALUE), không cần python-dotenv."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip("'\""))


# --------------------------------------------------------------------------- #
# Lấy dữ liệu từ giacaphe.com
# --------------------------------------------------------------------------- #
@dataclass
class Row:
    market: str
    price: str
    change: str
    value: Optional[int]
    is_coffee: bool


@dataclass
class Snapshot:
    title: str
    fetched_at: str
    rows: List[Row]

    def coffee_prices(self) -> Dict[str, int]:
        return {r.market: r.value for r in self.rows if r.is_coffee and r.value}


def to_int(text: str) -> Optional[int]:
    digits = re.sub(r"[^\d]", "", text)
    return int(digits) if digits else None


def _css_after_map(raw_html: str) -> Dict[str, str]:
    """Trang ẩn giá trị trong CSS `.class::after { content: '...' }`; lấy ánh xạ class -> nội dung."""
    pattern = re.compile(r"\.([A-Za-z0-9_-]+)::after\s*\{\s*content:\s*['\"]([^'\"]*)['\"]")
    return {m.group(1): m.group(2).strip() for m in pattern.finditer(raw_html)}


def _cell_text(cell, css_map: Dict[str, str]) -> str:
    parts: List[str] = []
    direct = " ".join("".join(cell.itertext()).split())
    if direct:
        parts.append(direct)
    for span in cell.xpath(".//span"):
        for cls in (span.get("class") or "").split():
            if css_map.get(cls):
                parts.append(css_map[cls])
    return " ".join(parts).strip()


def parse_snapshot(raw_html: str) -> Snapshot:
    css_map = _css_after_map(raw_html)
    doc = lhtml.fromstring(raw_html)

    title_nodes = doc.xpath("//h1[contains(@class, 'page-title')]")
    title = (
        " ".join("".join(title_nodes[0].itertext()).split())
        if title_nodes
        else "Giá cà phê hôm nay"
    )

    tables = doc.xpath("//table[contains(@class, 'price-table')]")
    if not tables:
        raise ValueError("Không tìm thấy bảng 'table.price-table' (trang có thể đã đổi cấu trúc).")

    rows: List[Row] = []
    for tr in tables[0].xpath(".//tbody/tr"):
        if "tb_tr_credit" in (tr.get("class") or ""):
            continue
        tds = tr.xpath("./td")
        if len(tds) < 3:
            continue
        market, price, change = (_cell_text(td, css_map) for td in tds[:3])
        if not market or market.lower().startswith("theo:"):
            continue
        is_coffee = market in COFFEE_MARKETS
        value = to_int(price)
        if is_coffee and value is None:
            raise ValueError(f"Giá của '{market}' không hợp lệ: '{price}'.")
        rows.append(Row(market, price, change, value, is_coffee))

    missing = [m for m in COFFEE_MARKETS if m not in {r.market for r in rows if r.is_coffee}]
    if missing:
        raise ValueError(f"Thiếu dữ liệu giá cho: {', '.join(missing)}.")

    return Snapshot(title, datetime.now(VN_TZ).strftime("%H:%M:%S %d/%m/%Y"), rows)


def fetch_snapshot(timeout: int = 20, retries: int = 3) -> Snapshot:
    last: Optional[Exception] = None
    for attempt in range(1, retries + 1):
        try:
            resp = requests.get(TARGET_URL, headers=HEADERS, timeout=timeout)
            resp.raise_for_status()
            resp.encoding = "utf-8"
            return parse_snapshot(resp.text)
        except Exception as exc:  # noqa: BLE001
            last = exc
            if attempt < retries:
                time.sleep(3 * attempt)
    raise RuntimeError(f"Lấy dữ liệu thất bại sau {retries} lần: {last}")


# --------------------------------------------------------------------------- #
# Telegram
# --------------------------------------------------------------------------- #
def send_telegram(cfg: Config, text: str, dry_run: bool = False, retries: int = 3) -> None:
    if dry_run:
        log.info("[DRY-RUN] Tin nhắn sẽ gửi:\n%s", text)
        return

    url = f"https://api.telegram.org/bot{cfg.token}/sendMessage"
    payload = {
        "chat_id": cfg.chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    last: object = None
    for attempt in range(1, retries + 1):
        try:
            resp = requests.post(url, json=payload, timeout=15)
        except requests.RequestException as exc:
            last = str(exc).replace(cfg.token, "***")
        else:
            if resp.status_code == 200 and resp.json().get("ok"):
                log.info("Đã gửi tin nhắn Telegram.")
                return
            last = f"HTTP {resp.status_code}: {resp.text}"
            if 400 <= resp.status_code < 500 and resp.status_code != 429:
                break  # lỗi cấu hình (sai token / chat_id...), thử lại cũng vô ích
        if attempt < retries:
            time.sleep(2 * attempt)
    raise RuntimeError(f"Gửi Telegram thất bại: {last}")


def find_chat_ids(token: str) -> None:
    """In ra các chat (nhóm/người) bot vừa nhận được tin nhắn để lấy chat_id."""
    resp = requests.get(f"https://api.telegram.org/bot{token}/getUpdates", timeout=15)
    data = resp.json()
    if not data.get("ok"):
        print("Lỗi:", data)
        return
    seen: Dict[int, str] = {}
    for update in data.get("result", []):
        for value in update.values():
            if isinstance(value, dict) and isinstance(value.get("chat"), dict):
                chat = value["chat"]
                seen[chat["id"]] = f'{chat.get("type")} - {chat.get("title") or chat.get("username") or chat.get("first_name")}'
    if not seen:
        print("Chưa thấy chat nào. Hãy thêm bot vào nhóm, gửi 1 tin nhắn (vd: /start@ten_bot) rồi chạy lại.")
    for chat_id, label in seen.items():
        print(f"chat_id = {chat_id}   ({label})")


# --------------------------------------------------------------------------- #
# Định dạng tin nhắn
# --------------------------------------------------------------------------- #
def fmt_delta(old: int, new: int) -> str:
    diff = new - old
    pct = diff / old * 100 if old else 0.0
    sign = "+" if diff > 0 else ""
    return f"{sign}{diff:,} ({sign}{pct:.1f}%)"


def _coffee_lines(snap: Snapshot, prev: Optional[Dict[str, int]] = None) -> List[str]:
    lines = []
    for r in snap.rows:
        if not r.is_coffee:
            continue
        extra = f" ({html.escape(r.change)})" if r.change else ""
        vs_prev = ""
        if prev and prev.get(r.market) and r.value:
            vs_prev = f"\n   ↳ so với báo cáo trước: {fmt_delta(prev[r.market], r.value)}"
        lines.append(
            f"• <b>{html.escape(r.market)}</b>: <code>{html.escape(r.price)}</code>{extra}{vs_prev}"
        )
    return lines


def build_report(snap: Snapshot, header: str, prev: Optional[Dict[str, int]] = None) -> str:
    lines = [
        f"<b>{html.escape(header)}</b>",
        f"📰 {html.escape(snap.title)}",
        "",
        "<b>☕ Giá cà phê trong nước (VNĐ/kg):</b>",
        *_coffee_lines(snap, prev),
    ]
    others = [r for r in snap.rows if not r.is_coffee]
    if others:
        lines += ["", "<b>📊 Tham khảo thêm:</b>"]
        for r in others:
            extra = f" ({html.escape(r.change)})" if r.change else ""
            lines.append(f"• {html.escape(r.market)}: <code>{html.escape(r.price)}</code>{extra}")
    lines += ["", f"🕒 {html.escape(snap.fetched_at)}", f"🔗 {TARGET_URL}"]
    return "\n".join(lines)


def build_alert(snap: Snapshot, cfg: Config, moves: List[Tuple[str, int, int, float]]) -> str:
    strongest = max(abs(m[3]) for m in moves)
    level = "RẤT MẠNH" if strongest >= cfg.strong_pct else "MẠNH"
    lines = [
        f"<b>🚨 GIÁ CÀ PHÊ BIẾN ĐỘNG {level}</b>",
        "",
        "<b>🔄 Chi tiết (VNĐ/kg):</b>",
    ]
    for market, base, now, pct in moves:
        icon = "📈" if pct > 0 else "📉"
        lines.append(
            f"{icon} <b>{html.escape(market)}</b>: <code>{base:,}</code> → <code>{now:,}</code> "
            f"(<b>{fmt_delta(base, now)}</b>)"
        )
    lines += ["", "<b>☕ Bảng giá hiện tại:</b>", *_coffee_lines(snap)]
    lines += ["", f"🕒 {html.escape(snap.fetched_at)}", f"🔗 {TARGET_URL}"]
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# Trạng thái
# --------------------------------------------------------------------------- #
def load_state() -> Dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except Exception as exc:  # noqa: BLE001
        log.warning("Không đọc được state.json (%s), tạo mới.", exc)
        return {}


def save_state(state: Dict, old: Dict, dry_run: bool) -> None:
    """Chỉ ghi khi có thay đổi (tránh commit thừa trên GitHub Actions)."""
    if dry_run or state == old:
        return
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(STATE_FILE)


# --------------------------------------------------------------------------- #
# Logic chính
# --------------------------------------------------------------------------- #
def detect_moves(
    baseline: Dict[str, int], prices: Dict[str, int], threshold: float
) -> List[Tuple[str, int, int, float]]:
    moves = []
    for market, now in prices.items():
        base = baseline.get(market)
        if not base:
            continue
        pct = (now - base) / base * 100
        if abs(pct) >= threshold:
            moves.append((market, base, now, pct))
    return moves


def run_cycle(cfg: Config, dry_run: bool = False) -> None:
    now = datetime.now(VN_TZ)
    today = now.strftime("%Y-%m-%d")
    past_report_time = (now.hour, now.minute) >= cfg.daily_hm

    old_state = load_state()
    state = json.loads(json.dumps(old_state))  # bản sao sâu

    try:
        snap = fetch_snapshot()
    except Exception as exc:  # noqa: BLE001
        fails = state.get("fail_count", 0) + 1
        state["fail_count"] = fails
        log.error("Lỗi lấy dữ liệu (lần %d liên tiếp): %s", fails, exc)
        if fails == FAIL_WARN_AFTER:
            send_telegram(
                cfg,
                f"⚠️ <b>Bot giá cà phê</b> không lấy được dữ liệu {fails} lần liên tiếp.\n"
                f"<code>{html.escape(str(exc)[:300])}</code>",
                dry_run,
            )
        save_state(state, old_state, dry_run)
        return
    state["fail_count"] = 0

    prices = snap.coffee_prices()
    baseline: Dict[str, int] = state.get("baseline", {})

    # Lần chạy đầu: lưu mốc + gửi tin khởi động
    if not baseline:
        log.info("Lần chạy đầu tiên, lưu mốc giá: %s", prices)
        send_telegram(cfg, build_report(snap, "🤖 BOT GIÁ CÀ PHÊ ĐÃ KHỞI ĐỘNG"), dry_run)
        state.update(
            baseline=prices,
            daily_prices=prices,
            last_daily_date=today if past_report_time else "",
        )
        save_state(state, old_state, dry_run)
        return

    # 1) Cảnh báo biến động mạnh
    moves = detect_moves(baseline, prices, cfg.alert_pct)
    if moves:
        log.info("Biến động >= %.1f%%: %s", cfg.alert_pct, moves)
        send_telegram(cfg, build_alert(snap, cfg, moves), dry_run)
        for market, _, new, _ in moves:
            baseline[market] = new  # đặt lại mốc để lần sau tính từ mức mới
    else:
        log.info("Chưa có biến động đạt ngưỡng: %s", prices)

    # 2) Báo cáo hằng ngày
    if past_report_time and state.get("last_daily_date") != today:
        header = f"☀️ BÁO CÁO GIÁ CÀ PHÊ SÁNG ({now.strftime('%d/%m/%Y')})"
        send_telegram(cfg, build_report(snap, header, state.get("daily_prices")), dry_run)
        state["daily_prices"] = prices
        state["last_daily_date"] = today
        baseline = dict(prices)  # mốc tham chiếu mới mỗi sáng

    state["baseline"] = baseline
    save_state(state, old_state, dry_run)


def run_simulation(cfg: Config, pct: float, dry_run: bool) -> None:
    """Giả lập giá lệch `pct`% so với giá thật để test cảnh báo. Không ghi state."""
    snap = fetch_snapshot()
    real = snap.coffee_prices()
    fake = {m: round(v * (1 + pct / 100)) for m, v in real.items()}
    for row in snap.rows:
        if row.is_coffee:
            row.value = fake[row.market]
            row.price = f"{fake[row.market]:,}"
    moves = [(m, real[m], fake[m], (fake[m] - real[m]) / real[m] * 100) for m in real]
    msg = build_alert(snap, cfg, moves).replace("🚨", "🧪 [TEST GIẢ LẬP] 🚨", 1)
    send_telegram(cfg, msg, dry_run)


# --------------------------------------------------------------------------- #
def main() -> int:
    load_env_file(BASE_DIR / ".env")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
    )

    ap = argparse.ArgumentParser(description="Bot giá cà phê nội địa -> Telegram")
    ap.add_argument("--dry-run", action="store_true", help="Lấy dữ liệu thật, chỉ in ra màn hình; không gửi, không ghi state.")
    ap.add_argument("--test", action="store_true", help="Gửi ngay 1 báo cáo thử tới Telegram.")
    ap.add_argument("--simulate", type=float, metavar="PCT", help="Giả lập giá lệch PCT%% để test cảnh báo (vd: 6 hoặc -6).")
    ap.add_argument("--get-chat-id", action="store_true", help="Liệt kê chat_id của nhóm mà bot đã được thêm vào.")
    ap.add_argument("--loop", action="store_true", help="Chạy liên tục (dùng khi chạy trên máy cá nhân).")
    args = ap.parse_args()

    cfg = Config.from_env()

    if args.get_chat_id:
        if not cfg.token:
            print("Thiếu TELEGRAM_BOT_TOKEN.")
            return 1
        find_chat_ids(cfg.token)
        return 0

    if not args.dry_run and not (cfg.token and cfg.chat_id):
        log.error("Thiếu TELEGRAM_BOT_TOKEN hoặc TELEGRAM_CHAT_ID.")
        return 1

    if args.test:
        snap = fetch_snapshot()
        send_telegram(cfg, build_report(snap, "🧪 TIN NHẮN KIỂM TRA GIÁ CÀ PHÊ"), args.dry_run)
        return 0

    if args.simulate is not None:
        run_simulation(cfg, args.simulate, args.dry_run)
        return 0

    if args.loop:
        log.info("Chạy liên tục, kiểm tra mỗi %ds.", cfg.interval)
        while True:
            try:
                run_cycle(cfg, args.dry_run)
            except Exception:  # noqa: BLE001
                log.exception("Lỗi không mong muốn trong lượt kiểm tra")
            time.sleep(cfg.interval)

    run_cycle(cfg, args.dry_run)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
