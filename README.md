# Market Monitor

一个本地运行的市场监控小工具，用来跟踪一组指数或 ETF 的实时涨跌、组合贡献和最近 10 日走势。

## 快速开始

安装依赖：

```bash
pip install requests
```

启动默认监控：

```bash
python3 index_monitor_server.py
```

打开页面：

```text
http://127.0.0.1:6670/
```

默认端口是 `6670`。不要使用 `6667` 这类浏览器受限端口，否则浏览器可能直接拦截页面。

## 自定义监控列表

推荐使用 `--monitor-config` 指定一个 JSON 配置文件：

```bash
python3 index_monitor_server.py --monitor-config monitor_items.example.json
```

配置文件示例：

```json
{
  "sources": ["tencent", "eastmoney"],
  "normalize_weights": false,
  "items": [
    {
      "name": "华安黄金ETF",
      "code": "518880",
      "weight": 0.0422
    },
    {
      "name": "恒生红利低波ETF",
      "code": "159545",
      "weight": 0.1371
    },
    {
      "name": "恒生科技",
      "weight": 0.0607,
      "sources": {
        "tencent": "hkHSTECH",
        "eastmoney": "124.HSTECH"
      }
    }
  ]
}
```

字段说明：

- `items`: 要跟踪的指数或 ETF 列表，必填。
- `name`: 页面展示名，也是该条目的唯一名称。
- `weight`: 组合权重，`0.1371` 表示 13.71%。
- `code`: 6 位 A 股 ETF 代码。程序会自动推导腾讯和东方财富 symbol。
- `sources`: 特殊品种使用的手动行情配置。配置了 `sources` 时，不需要 `code`。
- `sources` 顶层字段: 行情源 fallback 顺序，默认可用 `["tencent", "eastmoney"]`。
- `normalize_weights`: 是否把权重归一化到总和为 1。

A 股 ETF 代码自动推导规则：

- `51`、`56`、`58` 开头按上交所处理，例如 `518880` -> `sh518880` / `1.518880`。
- `15`、`16`、`18` 开头按深交所处理，例如 `159545` -> `sz159545` / `0.159545`。

## 常用命令

指定端口：

```bash
python3 index_monitor_server.py --port 6671
```

指定刷新间隔，单位秒：

```bash
python3 index_monitor_server.py --interval 300
```

使用旧的权重文件模式：

```bash
python3 index_monitor_server.py --weights weights.json
```

`--weights` 只配置名称和权重，名称必须已经存在于代码默认行情配置中。需要自由添加 ETF 时，请使用 `--monitor-config`。

## API

页面数据接口：

```text
GET /api/snapshot
```

返回内容包含：

- `snapshot.total_return`: 组合整体涨跌。
- `snapshot.rows`: 每个指数或 ETF 的价格、权重、涨跌、贡献、行情源和历史走势。
- `error`: 最近一次刷新错误。
- `next_refresh_at`: 下一次刷新时间戳。
- `market_status`: `open` 或 `closed`。
- `interval`: 后台刷新间隔。

## 文件结构

- `index_monitor_server.py`: server 入口，负责解析参数、加载配置、启动刷新线程和 HTTP server。
- `index_monitor_utils.py`: monitor 运行时工具，包括刷新逻辑、页面渲染、HTTP handler 和静态资源响应。
- `calculate_index_return.py`: 行情抓取、收益率计算和 monitor 快照构建。
- `templates/index.html`: 页面 HTML 模板。
- `static/monitor.css`: 页面样式。
- `static/monitor.js`: 倒计时脚本。
- `monitor_items.example.json`: 自定义 monitor 配置示例。
- `index_recent_closes_cache.json`: 最近收盘价缓存。

## 注意事项

- `http://127.0.0.1:6670/` 只代表本机访问。如果要让局域网其他设备访问，请使用本机局域网 IP。
- 默认交易时段配置在 `index_monitor_utils.py` 的 `TRADING_SESSIONS`。
- 行情数据依赖外部接口，网络异常或接口变更会导致页面顶部显示刷新错误。
- `akshare` 只在部分旧计算路径中按需使用；monitor server 默认使用 `tencent,eastmoney`。
