# Market Monitor

一个本地运行的市场监控小工具，用来跟踪一组指数、ETF 或个股的实时涨跌、组合贡献和最近 10 日走势。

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
python3 index_monitor_server.py --monitor-config monitor_items.default.json
```

配置文件示例：

```json
{
  "sources": ["tencent", "eastmoney"],
  "normalize_weights": false,
  "items": [
    {
      "name": "华安黄金ETF",
      "kind": "etf",
      "code": "518880",
      "weight": 0.0422
    },
    {
      "name": "恒生红利低波ETF",
      "kind": "etf",
      "code": "159545",
      "weight": 0.1371
    },
    {
      "name": "恒生科技",
      "kind": "index",
      "weight": 0.0607,
      "sources": {
        "tencent": "hkHSTECH",
        "eastmoney": "124.HSTECH"
      }
    },
    {
      "name": "中国石油",
      "kind": "stock",
      "code": "601857",
      "weight": 0.05
    }
  ]
}
```

字段说明：

- `items`: 要跟踪的指数、ETF 或个股列表，必填。
- `name`: 页面展示名，也是该条目的唯一名称。
- `kind`: 条目类型，选填，可写 `index`、`etf`、`stock` 或 `fund`。这个字段用于说明配置含义，不影响行情查询逻辑。
- `weight`: 组合权重，`0.1371` 表示 13.71%。
- `code`: 6 位 A 股证券代码。程序会自动推导腾讯和东方财富 symbol。
- `sources`: 特殊品种使用的手动行情配置。配置了 `sources` 时，不需要 `code`。
- `sources` 顶层字段: 行情源 fallback 顺序，默认可用 `["tencent", "eastmoney"]`。
- `normalize_weights`: 是否把权重归一化到总和为 1。

A 股证券代码自动推导规则：

- `5`、`6`、`9` 开头按上交所处理，例如 `518880` -> `sh518880` / `1.518880`，`601857` -> `sh601857` / `1.601857`。
- `0`、`1`、`2`、`3` 开头按深交所处理，例如 `159545` -> `sz159545` / `0.159545`，`300750` -> `sz300750` / `0.300750`。

前十持仓估算 fallback 示例：

```json
{
  "name": "富国红利精选估算",
  "kind": "fund",
  "weight": 0.1157,
  "fallback": {
    "type": "top_holdings",
    "fund_code": "009108"
  }
}
```

可以同时配置 `code` 或 `sources` 和 `fallback`。monitor 会优先使用直接行情，直接行情失败时再用 `fund_holdings.json` 中对应基金的前十持仓估算涨跌。

估算基金在页面上的展示口径：

- `昨收`: 使用 `fund_nav_cache.json` 中最近一个已公布的基金单位净值。
- `当前`: 使用最近已公布净值乘以前十持仓估算涨跌得到的估算净值。
- `计算涨跌` 和 `实时涨跌`: 使用前十持仓估算的当日涨跌。
- `10日走势`: 使用东方财富基金历史净值，并缓存到 `fund_nav_cache.json`。净值公布后，后续刷新会补充缓存。

`top_holdings` fallback 字段说明：

- `type`: 固定写 `top_holdings`。
- `fund_code`: 用于在 `fund_holdings.json` 里查找前十持仓的基金代码。也可以填底层 ETF 代码，只要它出现在 `fund_code`、`candidate_code` 或 `holdings_source_code` 中。
- `fund_holdings`: 可选，指定其他持仓文件路径；不填则默认使用当前目录的 `fund_holdings.json`。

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

`--weights` 只配置名称和权重，名称必须已经存在于代码默认行情配置中。需要自由添加证券时，请使用 `--monitor-config`。

## API

页面数据接口：

```text
GET /api/snapshot
```

返回内容包含：

- `snapshot.total_return`: 组合整体涨跌，按各条目贡献直接相加，不对未配置的现金或资产做归一化。
- `snapshot.rows`: 每个指数、ETF、个股或估算条目的价格、权重、涨跌、贡献、行情源和历史走势。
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
- `monitor_items.default.json`: 当前默认监控配置，包含可直接查询的指数/ETF/个股，以及用前十持仓估算的基金。
- `monitor_items.example.json`: 自定义 monitor 综合示例，包含指数、ETF 和个股。
- `monitor_items.fallback.example.json`: 包含前十持仓估算 fallback 的配置示例。
- `index_recent_closes_cache.json`: 最近收盘价缓存。
- `fund_nav_cache.json`: 基金历史净值缓存，供估算基金展示昨收和 10 日走势。

## 注意事项

- `http://127.0.0.1:6670/` 只代表本机访问。如果要让局域网其他设备访问，请使用本机局域网 IP。
- 默认交易时段配置在 `index_monitor_utils.py` 的 `TRADING_SESSIONS`。
- 行情数据依赖外部接口，网络异常或接口变更会导致页面顶部显示刷新错误。
- `akshare` 只在部分旧计算路径中按需使用；monitor server 默认使用 `tencent,eastmoney`。
