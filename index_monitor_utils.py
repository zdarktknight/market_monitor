import html
import json
import logging
import time
from datetime import datetime, time as day_time, timedelta
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from string import Template
from threading import Lock, Thread

from calculate_index_return import build_index_monitor_snapshot

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent
TEMPLATE_PATH = BASE_DIR / "templates" / "index.html"
STATIC_FILES = {
    "/static/monitor.css": ("text/css; charset=utf-8", BASE_DIR / "static" / "monitor.css"),
    "/static/monitor.js": (
        "application/javascript; charset=utf-8",
        BASE_DIR / "static" / "monitor.js",
    ),
}

TRADING_SESSIONS = (
    (day_time(9, 30), day_time(11, 30)),
    (day_time(13, 0), day_time(16, 30)),
)
MARKET_CLOSE_TIME = max(end for _, end in TRADING_SESSIONS)


def parse_sources(value):
    """把逗号分隔的数据源配置解析成行情查询的 fallback 顺序。"""

    return [source.strip() for source in value.split(",") if source.strip()]


def create_monitor_state():
    """创建共享监控状态；刷新线程负责写入，HTTP 请求负责读取。"""

    return {
        "lock": Lock(),
        "snapshot": None,
        "error": None,
        "next_refresh_at": None,
        "market_status": "starting",
        "post_close_history_date": None,
    }


def is_trading_time(now=None):
    """判断指定本地时间是否处在配置好的交易时间段内。"""

    now = now or datetime.now()
    if now.weekday() >= 5:
        return False
    current = now.time()
    return any(start <= current <= end for start, end in TRADING_SESSIONS)


def next_trading_time(now=None):
    """从指定时间开始，找到下一次进入交易时间段的本地时间。"""

    now = now or datetime.now()
    for day_offset in range(8):
        target_date = (now + timedelta(days=day_offset)).date()
        if target_date.weekday() >= 5:
            continue
        for start, _ in TRADING_SESSIONS:
            candidate = datetime.combine(target_date, start)
            if candidate > now:
                return candidate
    raise RuntimeError("can not find next trading time")


def next_refresh_time(now, interval):
    """计算下一次刷新时间；如果跨出交易时段，就顺延到下次开盘。"""

    candidate = now + timedelta(seconds=interval)
    if is_trading_time(candidate):
        return candidate
    return next_trading_time(candidate)


def is_after_market_close(now=None):
    """判断当前是否已经过了当天最后一个交易时间段。"""

    now = now or datetime.now()
    return now.weekday() < 5 and now.time() > MARKET_CLOSE_TIME


def refresh_once(
    state,
    weights,
    sources,
    interval,
    index_sources,
    started_at,
    market_status,
    update_history=False,
):
    """拉取一次行情快照，并用锁把结果原子地写入共享状态。"""

    try:
        snapshot = build_index_monitor_snapshot(
            weights,
            sources,
            index_sources=index_sources,
            update_history=update_history,
        )
        next_at = next_refresh_time(started_at, interval)
        with state["lock"]:
            state["snapshot"] = snapshot
            state["error"] = None
            state["next_refresh_at"] = next_at.timestamp()
            state["market_status"] = market_status
        logger.info(
            "monitor refreshed portfolio_return=%.4f%%",
            snapshot["total_return"] * 100,
        )
        return True
    except Exception as e:  # pylint: disable=broad-exception-caught
        logger.exception("monitor refresh failed")
        next_at = next_refresh_time(started_at, interval)
        with state["lock"]:
            state["error"] = str(e)
            state["next_refresh_at"] = next_at.timestamp()
            state["market_status"] = market_status
        return False


def refresh_loop(state, weights, sources, interval, index_sources=None):
    """后台刷新主循环：交易时定期刷新，休市时等待下一次开盘。"""

    while True:
        started_at = datetime.now()
        if not is_trading_time(started_at):
            next_at = next_trading_time(started_at)
            update_history = is_after_market_close(started_at)
            today = started_at.date().isoformat()
            with state["lock"]:
                has_snapshot = state.get("snapshot") is not None
                post_close_history_done = state.get("post_close_history_date") == today
            if not has_snapshot or (update_history and not post_close_history_done):
                refreshed = refresh_once(
                    state,
                    weights,
                    sources,
                    interval,
                    index_sources,
                    started_at,
                    "closed",
                    update_history=update_history,
                )
                if refreshed and update_history:
                    with state["lock"]:
                        state["post_close_history_date"] = today
            with state["lock"]:
                state["market_status"] = "closed"
                state["next_refresh_at"] = next_at.timestamp()
            logger.info(
                "market closed; next refresh at %s",
                next_at.isoformat(timespec="seconds"),
            )
            time.sleep(max(1, (next_at - datetime.now()).total_seconds()))
            continue

        refresh_once(
            state,
            weights,
            sources,
            interval,
            index_sources,
            started_at,
            "open",
            update_history=False,
        )
        next_refresh_at = state["next_refresh_at"]
        next_refresh = datetime.fromtimestamp(next_refresh_at)
        if next_refresh.date() != started_at.date():
            market_close = datetime.combine(started_at.date(), MARKET_CLOSE_TIME)
            wake_after_close = market_close + timedelta(seconds=1)
            sleep_seconds = max(1, (wake_after_close - datetime.now()).total_seconds())
            time.sleep(sleep_seconds)
            continue

        sleep_seconds = max(1, state["next_refresh_at"] - time.time())
        time.sleep(sleep_seconds)


def start_refresh_thread(state, weights, sources, interval, index_sources=None):
    """启动守护线程，让监控状态在后台持续更新。"""

    thread = Thread(
        target=refresh_loop,
        args=(state, weights, sources, interval, index_sources),
        daemon=True,
    )
    thread.start()
    return thread


def format_percent(value):
    """把小数形式的收益率或权重格式化成百分比文本。"""

    return f"{value * 100:.4f}%"


def format_close(value):
    """把指数或基金的价格格式化成页面展示用的文本。"""

    return f"{value:.2f}"


def render_line_svg(history, line_return=None):
    """根据最近收盘价历史渲染小折线图，颜色优先使用当前实时涨跌。"""

    if not history:
        return '<span class="muted">N/A</span>'

    width = 150
    height = 54
    pad_x = 8
    pad_y = 7
    values = [row["close"] for row in history]
    low = min(values)
    high = max(values)
    span = high - low or max(high, 1) * 0.01

    def y_of(value):
        return pad_y + (high - value) / span * (height - pad_y * 2)

    if len(history) == 1:
        points = [(width / 2, y_of(history[0]["close"]), history[0])]
    else:
        gap = (width - pad_x * 2) / (len(history) - 1)
        points = [
            (pad_x + gap * index, y_of(row["close"]), row)
            for index, row in enumerate(history)
        ]

    path = " ".join(
        f"{'M' if index == 0 else 'L'} {x:.1f} {y:.1f}"
        for index, (x, y, _) in enumerate(points)
    )
    if line_return is None:
        start_close = history[0]["close"]
        end_close = history[-1]["close"]
        line_return = end_close / start_close - 1 if start_close else 0
    css_class = "line-up" if line_return >= 0 else "line-down"
    items = [f'<path class="{css_class}" d="{path}" />']
    for x, y, row in points:
        title = html.escape(f"{row['date']} 收:{row['close']:.2f}")
        items.append(
            f"""
            <g>
              <title>{title}</title>
              <circle class="{css_class}" cx="{x:.1f}" cy="{y:.1f}" r="2.4" />
            </g>
            """
        )

    return (
        f'<svg class="sparkline" viewBox="0 0 {width} {height}" '
        f'role="img" aria-label="最近10天收盘价走势">{"".join(items)}</svg>'
    )


def render_monitor_row(row):
    """把一条行情快照数据渲染成表格中的一行 HTML。"""

    row_class = "direct-row" if row.get("category") == "direct" else "estimated-row"
    return f"""
        <tr class="{row_class}">
          <td>{html.escape(row['name'])}</td>
          <td class="num">{format_close(row['yesterday_close'])}</td>
          <td class="num">{format_close(row['today_close'])}</td>
          <td class="num">{format_percent(row['weight'])}</td>
          <td class="num {'up' if row['return'] >= 0 else 'down'}">{format_percent(row['return'])}</td>
          <td class="num {'up' if row['realtime_return'] >= 0 else 'down'}">{format_percent(row['realtime_return'])}</td>
          <td class="num {'up' if row['contribution'] >= 0 else 'down'}">{format_percent(row['contribution'])}</td>
          <td>{render_line_svg(row.get('history') or [], row.get('realtime_return'))}</td>
          <td>{html.escape(row['source'])}</td>
          <td>{html.escape(row['symbol'])}</td>
        </tr>
        """


def render_error(error):
    """如果上次刷新失败，把错误信息渲染成页面顶部的提示条。"""

    if not error:
        return ""
    return f'<div class="error">{html.escape(error)}</div>'


def render_monitor_page(state, interval):
    """读取最新共享状态，并套用模板生成完整监控页面 HTML。"""

    with state["lock"]:
        snapshot = state.get("snapshot")
        error = state.get("error")
        next_refresh_at = state.get("next_refresh_at")
        market_status = state.get("market_status")

    updated_at = snapshot.get("updated_at", "N/A") if snapshot else "N/A"
    total_return = snapshot.get("total_return", 0.0) if snapshot else 0.0
    summary = snapshot.get("summary", {}) if snapshot else {}
    direct_return = summary.get("direct_return", 0.0)
    estimated_return = summary.get("estimated_return", 0.0)
    rows = snapshot.get("rows", []) if snapshot else []
    total_class = "up" if total_return >= 0 else "down"
    direct_class = "up" if direct_return >= 0 else "down"
    estimated_class = "up" if estimated_return >= 0 else "down"
    status_text = "开盘" if market_status == "open" else "休市，等待下次开盘"
    row_html = "\n".join(render_monitor_row(row) for row in rows)
    next_refresh_value = f"{next_refresh_at:.3f}" if next_refresh_at else "0"
    template = Template(TEMPLATE_PATH.read_text(encoding="utf-8"))
    return template.safe_substitute(
        interval=interval,
        error_html=render_error(error),
        total_class=total_class,
        total_return=format_percent(total_return),
        direct_class=direct_class,
        direct_return=format_percent(direct_return),
        direct_weight=format_percent(summary.get("direct_weight", 0.0)),
        estimated_class=estimated_class,
        estimated_return=format_percent(estimated_return),
        estimated_weight=format_percent(summary.get("estimated_weight", 0.0)),
        updated_at=html.escape(updated_at),
        status_text=html.escape(status_text),
        next_refresh_value=next_refresh_value,
        row_html=row_html,
    )


def read_static_file(request_path):
    """按请求路径读取白名单内的静态资源，避免任意文件访问。"""

    static_file = STATIC_FILES.get(request_path)
    if static_file is None:
        return None
    content_type, path = static_file
    return content_type, path.read_bytes()


class MonitorHandler(BaseHTTPRequestHandler):
    """处理监控页面、JSON API 和静态资源请求的 HTTP handler。"""

    monitor_state = None
    interval = None

    def send_bytes(self, body, content_type, status=200, include_body=True):
        """发送统一格式的 HTTP 响应；HEAD 请求时可以只发 header。"""

        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if include_body:
            self.wfile.write(body)

    def handle_request(self, include_body=True):
        """把 GET/HEAD 请求路由到 API、静态资源或 HTML 页面。"""

        request_path = self.path.split("?", 1)[0]

        if request_path == "/api/snapshot":
            with self.monitor_state["lock"]:
                payload = {
                    "snapshot": self.monitor_state.get("snapshot"),
                    "error": self.monitor_state.get("error"),
                    "next_refresh_at": self.monitor_state.get("next_refresh_at"),
                    "market_status": self.monitor_state.get("market_status"),
                    "interval": self.interval,
                }
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_bytes(
                body,
                "application/json; charset=utf-8",
                include_body=include_body,
            )
            return

        static_response = read_static_file(request_path)
        if static_response is not None:
            content_type, body = static_response
            self.send_bytes(body, content_type, include_body=include_body)
            return

        if request_path not in {"/", "/index.html"}:
            self.send_response(404)
            self.end_headers()
            return

        body = render_monitor_page(self.monitor_state, self.interval).encode("utf-8")
        self.send_bytes(body, "text/html; charset=utf-8", include_body=include_body)

    def do_GET(self):  # pylint: disable=invalid-name
        """处理浏览器页面、静态资源和 API 的 GET 请求。"""

        self.handle_request()

    def do_HEAD(self):  # pylint: disable=invalid-name
        """处理只需要响应头、不需要响应体的 HEAD 请求。"""

        self.handle_request(include_body=False)

    def log_message(self, format_, *args):
        """把 BaseHTTPRequestHandler 的访问日志转交给项目 logger。"""

        logger.info("http %s - " + format_, self.address_string(), *args)


def create_monitor_handler(state, interval):
    """把当前 state 和 interval 绑定到 handler class，供 HTTP server 使用。"""

    return type(
        "ConfiguredMonitorHandler",
        (MonitorHandler,),
        {
            "monitor_state": state,
            "interval": interval,
        },
    )
