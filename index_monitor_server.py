import argparse
import errno
import json
import logging
from http.server import ThreadingHTTPServer

from calculate_index_return import (
    DEFAULT_MONITOR_SOURCES,
    DEFAULT_MONITOR_WEIGHTS,
    configure_logging,
    load_weights,
)
from index_monitor_utils import (
    create_monitor_handler,
    create_monitor_state,
    parse_sources,
    start_refresh_thread,
)

logger = logging.getLogger(__name__)

SHANGHAI_PREFIXES = ("5", "6", "9")
SHENZHEN_PREFIXES = ("0", "1", "2", "3")
MONITOR_ITEM_KINDS = {"index", "etf", "stock", "fund"}


class ServerBindError(RuntimeError):
    """HTTP 服务绑定 host/port 失败时抛出的异常。"""

    pass


def load_monitor_weights(weights_path, normalize=False):
    """加载组合权重；如果没有传文件，就使用代码里的默认权重。"""

    if weights_path:
        return load_weights(weights_path, normalize=normalize)

    weights = DEFAULT_MONITOR_WEIGHTS.copy()
    if not normalize:
        return weights

    total = sum(weights.values())
    if total == 0:
        raise ValueError("weights total must not be 0")
    return {key: value / total for key, value in weights.items()}


def normalize_security_code(code):
    """把用户输入的证券代码规范成 6 位数字，方便后续推导行情 symbol。"""

    code = str(code).strip()
    if not code.isdigit() or len(code) != 6:
        raise ValueError(f"security code must be a 6-digit number: {code}")
    return code


def infer_a_share_sources(code):
    """根据 A 股证券代码推导腾讯和东方财富的行情 symbol。"""

    code = normalize_security_code(code)
    if code.startswith(SHANGHAI_PREFIXES):
        return {
            "tencent": f"sh{code}",
            "eastmoney": f"1.{code}",
        }
    if code.startswith(SHENZHEN_PREFIXES):
        return {
            "tencent": f"sz{code}",
            "eastmoney": f"0.{code}",
        }
    raise ValueError(f"can not infer exchange for security code: {code}")


def load_monitor_config(config_path, normalize=False):
    """读取轻量 monitor 配置文件，生成运行时需要的 weights 和 index_sources。"""

    with open(config_path, "r", encoding="utf-8") as f:
        config = json.load(f)

    items = config.get("items")
    if not isinstance(items, list) or not items:
        raise ValueError("monitor config must contain a non-empty items list")

    weights = {}
    index_sources = {}
    for item in items:
        name = str(item.get("name") or "").strip()
        if not name:
            raise ValueError(f"monitor item must contain name: {item}")
        if name in weights:
            raise ValueError(f"duplicated monitor item name: {name}")
        if "weight" not in item:
            raise ValueError(f"monitor item must contain weight: {name}")
        kind = str(item.get("kind") or "").strip()
        if kind and kind not in MONITOR_ITEM_KINDS:
            raise ValueError(
                f"monitor item kind must be one of {sorted(MONITOR_ITEM_KINDS)}: {name}"
            )

        weights[name] = float(item["weight"])
        source_config = {}
        item_sources = item.get("sources")
        if item_sources:
            source_config.update(item_sources)
        elif item.get("code"):
            source_config.update(infer_a_share_sources(item["code"]))

        fallback = item.get("fallback")
        if fallback:
            if fallback.get("type") != "top_holdings":
                raise ValueError(f"unsupported fallback type for {name}: {fallback}")
            if not fallback.get("fund_code"):
                raise ValueError(f"top_holdings fallback must contain fund_code: {name}")
            source_config["fallback"] = fallback

        if not source_config:
            raise ValueError(f"monitor item must contain code, sources, or fallback: {name}")
        index_sources[name] = source_config

    if normalize or config.get("normalize_weights"):
        total = sum(weights.values())
        if total == 0:
            raise ValueError("weights total must not be 0")
        weights = {key: value / total for key, value in weights.items()}

    sources = config.get("sources")
    if sources is None:
        sources = None
    elif isinstance(sources, str):
        sources = parse_sources(sources)
    elif isinstance(sources, list):
        sources = [str(source).strip() for source in sources if str(source).strip()]
    else:
        raise ValueError("monitor config sources must be a list or comma-separated string")

    return weights, index_sources, sources


def load_monitor_inputs(args):
    """根据命令行参数加载 monitor 所需的 weights、行情配置和 fallback 数据源。"""

    sources = parse_sources(args.sources)
    if not args.monitor_config:
        weights = load_monitor_weights(args.weights, normalize=args.normalize_weights)
        return weights, DEFAULT_MONITOR_SOURCES, sources

    if args.weights:
        raise ValueError("--weights can not be used together with --monitor-config")
    weights, index_sources, config_sources = load_monitor_config(
        args.monitor_config,
        normalize=args.normalize_weights,
    )
    return weights, index_sources, config_sources or sources


def create_http_server(host, port, handler_class):
    """创建多线程 HTTP 服务，并把端口绑定错误转换成更清楚的提示。"""

    try:
        return ThreadingHTTPServer((host, port), handler_class)
    except OSError as e:
        if e.errno == errno.EADDRINUSE:
            raise ServerBindError(f"port {port} is already in use on {host}") from e
        if e.errno in {errno.EPERM, errno.EACCES}:
            raise ServerBindError(f"can not bind to {host}:{port}: permission denied") from e
        raise ServerBindError(f"can not bind to {host}:{port}: {e}") from e


def run_server(weights, sources, host, port, interval, index_sources=None):
    """串起监控状态、后台刷新线程、HTTP handler 和 server 主循环。"""

    state = create_monitor_state()
    start_refresh_thread(state, weights, sources, interval, index_sources=index_sources)

    handler_class = create_monitor_handler(state, interval)
    server = create_http_server(host, port, handler_class)

    logger.info("monitor server started: http://%s:%s", host, port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logger.info("monitor server stopped")


def build_parser():
    """定义命令行参数，让启动时可以配置权重、端口、刷新间隔等选项。"""

    parser = argparse.ArgumentParser(description="Start the live index monitor server.")
    parser.add_argument(
        "--monitor-config",
        help="JSON file with monitor items. Each item needs name, weight, and code or sources.",
    )
    parser.add_argument("--weights", help="JSON file like {'沪深300': 0.2, '科创50': 0.09}")
    parser.add_argument(
        "--normalize-weights",
        action="store_true",
        help="normalize weights to sum to 1. Default uses weights as total-asset exposure.",
    )
    parser.add_argument(
        "--sources",
        default="tencent,eastmoney",
        help="comma-separated data sources in fallback order",
    )
    parser.add_argument("--host", default="0.0.0.0", help="monitor server host")
    parser.add_argument("--port", type=int, default=6670, help="monitor server port")
    parser.add_argument(
        "--interval",
        type=int,
        default=1200,
        help="monitor refresh interval in seconds. Default 1200.",
    )
    return parser


def main():
    """程序入口：解析参数、准备监控输入，然后启动 server。"""

    configure_logging()
    args = build_parser().parse_args()

    weights, index_sources, sources = load_monitor_inputs(args)

    run_server(
        weights,
        sources,
        args.host,
        args.port,
        args.interval,
        index_sources=index_sources,
    )


if __name__ == "__main__":
    try:
        main()
    except ServerBindError as e:
        logger.error("index monitor server failed: %s", e)
        raise SystemExit(1)
    except Exception:
        logger.exception("index monitor server failed")
        raise SystemExit(1)
